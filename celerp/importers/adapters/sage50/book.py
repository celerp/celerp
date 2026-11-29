# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""A Sage 50 / Peachtree backup (.ptb) read into a Book.

The backup is a zip of the company's Btrieve files and the DDF dictionary that names them. The
reader takes the chart, customers, vendors, items, every transaction (JrnlHdr with its JrnlRow
lines) and each account's balances at the start of the first period and at every period end in
use. A sale or purchase becomes a document with the journal that posts it; a receipt or payment
settles the document its header applies it to.

Some transactions are carried only as the journal they posted, and listed in the coverage: one a
later transaction voided (and that reversal), one holding back retainage, and a prepayment, which
settles nothing. A customer or vendor beginning balance posts nothing: Sage 50 keeps it outside
the general ledger, whose beginning balances carry it.
"""

from __future__ import annotations

import zipfile
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal
from pathlib import PurePosixPath

from celerp.importers import tabular
from celerp.importers.adapters.base import Artifact, MappingQuestion, MigrationDecisions, ScanError
from celerp.importers.adapters.exports import steps
from celerp.importers.adapters.exports.reconcile import OPEN_SIGN
from celerp.importers.adapters.exports.book import (
    PARTY_SIGN,
    ZERO,
    Account,
    Book,
    Contact,
    DocLine,
    Document,
    GLJournal,
    GLLine,
    Item,
    LineTax,
    TaxCode,
)
from celerp.importers.adapters.sage50 import btrieve, ddf
from celerp.services import currencies
from celerp.services.money import allocate_pro_rata
from ui.i18n import t

SOURCE_SYSTEM = "sage50"
SOURCE_NAME = "Sage 50 / Peachtree"
CURRENCY_QUESTION = "currency"
# The largest table file read from a backup, checked against its declared size before it is
# opened and against what it inflates to while it is read.
MAX_MEMBER_BYTES = 512 * 1024 * 1024
DICTIONARY = ("FILE.DDF", "FIELD.DDF")

# Coverage labels of what the backup holds but no migration carries as itself.
QUOTE = "Quote"
BEGINNING = "Customer or vendor beginning balance"
VOIDED = "Voided transaction"
RETAINAGE = "Invoice or purchase with retainage"
PREPAYMENT = "Prepayment"
UNMATCHED = "Receipt or payment applied to a record not in the backup"
CARRIED = "{} (journal)"
UNREAD = "{} field {} (type {})"

# JrnlHdr.JournalEx and JrnlRow.RowType values the reader tells apart.
GENERAL, SALES, RECEIPTS, PAYMENTS, PURCHASES = 1, 3, 4, 6, 7
LINE, TAX, PARTY = 0, 1, 2
RETAINAGE_ROW = 11

# Chart.AccountType -> (account type, control)
ACCOUNT_TYPES = {
    0: ("asset", "bank"), 1: ("asset", "receivable"), 2: ("asset", "inventory"), 4: ("asset", None),
    5: ("asset", None), 6: ("asset", None), 8: ("asset", None), 10: ("liability", "payable"),
    12: ("liability", None), 14: ("liability", None), 16: ("equity", None),
    18: ("equity", "retained_earnings"), 19: ("equity", None), 21: ("revenue", None), 23: ("cogs", None),
    24: ("expense", None),
}
PERIOD_FIELDS = tuple(f"PeriodEnd{n:02d}" for n in range(1, 13))
BALANCE_FIELDS = tuple(f"Balance{n:02d}" for n in range(1, 13))
TABLES = ("Company", "General", "Chart", "Customers", "Vendors", "LineItem", "JrnlHdr", "JrnlRow")


@dataclass
class PtbBook(Book):
    # coverage label -> records holding a field of a type the reader does not know
    unread: dict[str, int] = field(default_factory=dict)


def chosen_currency(decisions: MigrationDecisions) -> str:
    """The currency the user chose for the books: an import is built only in a chosen one."""
    currency = decisions.mappings.get(CURRENCY_QUESTION)
    if not currency:
        raise ScanError(t("migration.err_answer_missing", question=t("migration.sage50_currency_question")))
    return currency


def question(suggested: str | None) -> MappingQuestion:
    return MappingQuestion(CURRENCY_QUESTION, t("migration.sage50_currency_source"), "",
                           t("migration.sage50_currency_question"), currencies.CURRENCIES, suggested)


def opening_journal(book: Book) -> GLJournal | None:
    """The beginning balances, as a journal dated the day before the first period."""
    opened = min(book.trial_balances, default=None)
    lines = [GLLine(code, value, None, "") for code, value in book.trial_balances.get(opened, {}).items() if value]
    if not lines:
        return None
    return GLJournal("J:opening", "0", opened, "Beginning balances", "beginning balances", "", "", "", book.base, lines)


# ── The zip ──────────────────────────────────────────────────────────────────

def _members(artifact: Artifact) -> dict[str, bytes]:
    """The dictionary and each table file the reader uses, by table name (the dictionary by its
    file name). Each member's declared size is checked before it is opened."""
    name = artifact.original_name
    with open(artifact.path, "rb") as file:
        if not tabular.zip_directory_fits(file):
            raise ScanError(t("migration.err_export_archive_too_large", name=name))
        try:
            with zipfile.ZipFile(file) as archive:
                infos = {PurePosixPath(i.filename).name.upper(): i for i in archive.infolist() if not i.is_dir()}
                if not all(d in infos for d in DICTIONARY):
                    raise ScanError(t("migration.err_ptb_no_dictionary", name=name))
                out = {d: _read(archive, infos[d]) for d in DICTIONARY}
                tables = ddf.dictionary(out["FILE.DDF"], out["FIELD.DDF"])
                for table in TABLES:
                    info = infos.get(tables[table].location.upper()) if table in tables else None
                    if info is None:
                        raise ScanError(t("migration.err_ptb_page", table=table, page=0))
                    out[table] = _read(archive, info)
        except tabular.ZIP_ERRORS as exc:
            raise ScanError(t("migration.err_ptb_no_dictionary", name=name)) from exc
    out["tables"] = tables
    return out


def _read(archive: zipfile.ZipFile, info: zipfile.ZipInfo) -> bytes:
    limit = MAX_MEMBER_BYTES
    refused = ScanError(t("migration.err_ptb_member_too_large", name=info.filename, limit=limit))
    if info.file_size > limit:
        raise refused
    with tabular.open_zip_member(archive, info) as member:
        data = member.read(limit + 1)
    if len(data) > limit:
        raise refused
    return data


# ── The books ────────────────────────────────────────────────────────────────

class _Reader:
    def __init__(self, members: dict, base: str) -> None:
        self.dictionary: dict[str, ddf.Table] = members.pop("tables")
        self.members = members
        self.book = PtbBook(SOURCE_SYSTEM, base=base)
        self.codes: dict[int, str] = {}                  # GLAcntNumber -> AccountID
        self.people: dict[bool, dict[int, str]] = {}      # sales side -> RecordNumber -> contact
        self.item_codes: dict[int, str] = {}
        self.documents: dict[str, str] = {}               # S:/P: and Reference -> document key
        self.carried: set[str] = set()                    # S:/P: and Reference of a sale or purchase not a document

    def rows(self, name: str) -> list[dict]:
        table = self.dictionary[name]
        records = btrieve.records(self.members[name], name)
        for f in table.unknown:
            self.book.unread[UNREAD.format(name, f.name, f.type)] = len(records)
        return [ddf.values(table, raw, n) for n, raw in enumerate(records, start=1)]

    def read_lists(self) -> None:
        book = self.book
        book.company_name = next((r["CompanyName"] for r in self.rows("Company")), "")
        self.chart = self.rows("Chart")
        for r in self.chart:
            kind = r["AccountType"]
            if kind not in ACCOUNT_TYPES:
                raise ScanError(t("migration.err_export_account_type", account=f"{r['AccountID']} {r['AccountDescription']}",
                                  type=kind))
            account_type, control = ACCOUNT_TYPES[kind]
            book.accounts[r["AccountID"]] = Account(r["AccountID"], r["AccountDescription"] or r["AccountID"],
                                                    account_type, control, active=not r["Inactive"])
            self.codes[r["GLAcntNumber"]] = r["AccountID"]
        for sales, name, role in ((True, "Customers", "customer"), (False, "Vendors", "supplier")):
            people = self.rows(name)
            names = defaultdict(int)
            for r in people:
                names[r["Name"] or r["ID"]] += 1
            self.people[sales] = {}
            for r in people:
                shown = r["Name"] or r["ID"]
                key = shown if names[shown] == 1 else f"{shown} ({r['ID']})"
                self.people[sales][r["RecordNumber"]] = key
                book.contacts.setdefault(key, Contact(key)).roles.add(role)
        for r in self.rows("LineItem"):
            book.items[r["ItemID"]] = Item(r["ItemID"], r["Description"] or r["ItemID"], None, r["SalesPrice"])
            self.item_codes[r["RecordNumber"]] = r["ItemID"]

    def read_balances(self) -> None:
        chart = self.chart
        [general] = self.rows("General")
        opened = general["FirstPeriodStart"] - timedelta(days=1)
        self.book.trial_balances[opened] = {r["AccountID"]: r["BeginningBalance"] for r in chart}
        for period, balance in zip(PERIOD_FIELDS, BALANCE_FIELDS):
            if general[period] is not None:
                self.book.trial_balances[general[period]] = {r["AccountID"]: r[balance] for r in chart}

    def read_journals(self) -> None:
        lines: dict[int, list[dict]] = defaultdict(list)
        for r in self.rows("JrnlRow"):
            lines[r["PostOrder"]].append(r)
        headers = sorted(self.rows("JrnlHdr"), key=lambda h: (h["TransactionDate"], h["PostOrder"]))
        reversals = {h["VoidedBy"] for h in headers if h["VoidedBy"]}
        # Sales and purchases first, so a receipt or payment finds the document it applies to.
        for h in sorted(headers, key=lambda h: h["JournalEx"] not in (SALES, PURCHASES)):
            rows = sorted(lines[h["PostOrder"]], key=lambda r: r["RowNumber"])
            self.transaction(h, rows, voided=bool(h["VoidedBy"]) or h["PostOrder"] in reversals)
        self.book.journals.sort(key=lambda j: (j.date, int(j.number)))
        self.residuals()

    def residuals(self) -> None:
        """What each document still owes at the end: the backup states no open amount, so it is the
        total less the receipts or payments that settle it and the credit memos applied to it (a
        memo applied to a document in the backup is itself used up)."""
        settled: dict[str, Decimal] = defaultdict(lambda: ZERO)
        for j in self.book.journals:
            for key, amount in j.settles.items():
                settled[key] += amount or ZERO
        for doc in self.book.documents.values():
            target = self.documents.get(f"{doc.key[0]}:{doc.reference}") if doc.reference else None
            if target is not None:
                settled[target] += doc.total
                settled[doc.key] += doc.total
        owed: dict[str, dict[str, Decimal]] = {"receivable": defaultdict(lambda: ZERO),
                                                "payable": defaultdict(lambda: ZERO)}
        for doc in self.book.documents.values():
            doc.paid = min(settled[doc.key], doc.total)
            doc.amount_due = doc.total - doc.paid
            owed["receivable" if doc.sales else "payable"][doc.contact] += OPEN_SIGN[doc.doc_type] * doc.amount_due
        # The backup has no aged report either: each contact's balance is what its documents owe.
        last = max((j.date for j in self.book.journals), default=None)
        if last is not None:
            self.book.aged = {side: (last, dict(amounts)) for side, amounts in owed.items()}

    def transaction(self, h: dict, rows: list[dict], voided: bool) -> None:
        book, ex = self.book, h["JournalEx"]
        sales = ex in (SALES, RECEIPTS)
        contact = self.people[sales][h["CustVendId"]] if h["CustVendId"] else ""
        posted = [GLLine(self.codes[r["GLAcntNumber"]], r["Amount"], None, r["RowDescription"],
                         contact=contact if r["RowType"] in (PARTY, RETAINAGE_ROW) and contact else None)
                  for r in rows]
        if difference := sum((ln.amount for ln in posted), ZERO):
            raise ScanError(t("migration.err_ptb_unbalanced", reference=h["Reference"],
                              date=h["TransactionDate"].isoformat(), difference=f"{abs(difference):,.2f}"))
        letter = "S" if sales else "P"
        if h["Quote"]:
            book.skipped[QUOTE] += 1
            return
        if h["BeginningBalance"]:
            book.skipped[BEGINNING] += 1
            self.carried.add(f"{letter}:{h['Reference']}")
            return
        if h["VoidedBy"]:
            book.skipped[VOIDED] += 1
        if ex in (SALES, PURCHASES):
            retained = any(r["RowType"] == RETAINAGE_ROW for r in rows)
            if retained:
                book.skipped[RETAINAGE] += 1
            if voided or retained:
                self.carried.add(f"{letter}:{h['Reference']}")
                self.journal(h, CARRIED.format(VOIDED if voided else RETAINAGE), "general journal", contact, posted)
            else:
                self.document(h, rows, posted, contact, sales)
        elif ex in (RECEIPTS, PAYMENTS):
            self.cash(h, rows, posted, contact, sales, voided)
        else:
            banks = len(posted) == 2 and all(book.accounts[ln.account].control == "bank" for ln in posted)
            self.journal(h, "General journal entry", "bank transfer" if banks else "general journal", "", posted)

    def journal(self, h: dict, source: str, kind: str, contact: str, lines: list[GLLine], **extra) -> GLJournal:
        number = str(h["PostOrder"])
        j = GLJournal(f"J:{number}", number, h["TransactionDate"], source, kind, h["Reference"],
                      extra.pop("invoice", ""), contact, self.book.base, [ln for ln in lines if ln.amount], **extra)
        self.book.journals.append(j)
        return j

    def document(self, h: dict, rows: list[dict], posted: list[GLLine], contact: str, sales: bool) -> None:
        book, letter, number = self.book, "S" if sales else "P", h["Reference"]
        credit = bool(h["CreditMemo"])
        doc_type = ("credit_note" if credit else "invoice") if sales else ("debit_note" if credit else "bill")
        sign = PARTY_SIGN[doc_type]
        lines: list[DocLine] = []
        taxes: dict[str, Decimal] = defaultdict(lambda: ZERO)
        party = ZERO
        for r, ln in zip(rows, posted):
            if r["RowType"] == PARTY:
                party += ln.amount
            elif r["RowType"] == TAX:
                agency = ln.description or "--"
                taxes[agency] += -sign * ln.amount
                tax = book.tax_codes.setdefault(agency, TaxCode(agency, ZERO, ln.account))
                if book.accounts[ln.account].control is None:
                    book.accounts[ln.account].control = "tax"
                tax.account = tax.account or ln.account
            else:
                net = -sign * ln.amount
                quantity = abs(r["Quantity"]) or Decimal(1)
                item = self.item_codes[r["ItemRecordNumber"]] if r["ItemRecordNumber"] else None
                lines.append(DocLine(item, ln.description, quantity if net >= 0 else -quantity,
                                     abs(net) / quantity, None, net, [], ln.account))
        _spread_taxes(lines, taxes, book.base)
        key = f"{letter}:{number}"
        for candidate in (key, f"{key}|{contact}", f"{key}|{contact}|{h['PostOrder']}"):
            if candidate not in book.documents:
                key = candidate
                break
        source = {"invoice": "Sales invoice", "credit_note": "Credit memo", "bill": "Purchase",
                  "debit_note": "Vendor credit memo"}[doc_type]
        total = sign * party
        book.documents[key] = Document(
            key=key, number=number, doc_type=doc_type, source_type=source, contact=contact,
            reference=h["ApplyToInvoice"] if credit else "", date=h["TransactionDate"], due=h["DateDue"],
            currency=book.base, status="posted", lines=lines, total=total,
            tax_total=sum((ln.tax for ln in lines), ZERO), paid=ZERO, amount_due=total)
        self.documents.setdefault(f"{letter}:{number}", key)
        side = "receivable" if sales else "payable"
        self.journal(h, source, f"{side} {'credit note' if credit else 'invoice'}", contact, posted,
                     invoice=number, document=key)

    def cash(self, h: dict, rows: list[dict], posted: list[GLLine], contact: str, sales: bool, voided: bool) -> None:
        """A receipt or payment settles the document its header applies it to, by what it moved on
        the customer or vendor; a prepayment, a voided one or one applied to nothing settles nothing."""
        applied = f"{'S' if sales else 'P'}:{h['ApplyToInvoice']}" if h["ApplyToInvoice"] else ""
        doc = self.documents.get(applied)
        settles: dict[str, Decimal | None] = {}
        if h["Prepayment"]:
            self.book.skipped[PREPAYMENT] += 1
        elif applied and doc is None and applied not in self.carried:
            self.book.skipped[UNMATCHED] += 1
        elif doc is not None and not voided:
            moved = abs(sum((ln.amount for r, ln in zip(rows, posted) if r["RowType"] == PARTY), ZERO))
            if moved:
                settles[doc] = moved
        kind = ("receivable payment" if sales else "payable payment") if settles else \
            ("cash receipt" if sales else "cash disbursement")
        self.journal(h, "Receipt" if sales else "Payment", kind, contact, posted, settles=settles)


def _spread_taxes(lines: list[DocLine], taxes: dict[str, Decimal], currency: str) -> None:
    """Each tax agency's amount spread over the document's charged lines in proportion to them."""
    weights = [ln.net if ln.net > 0 else ZERO for ln in lines]
    for agency, tax in taxes.items():
        if not tax:
            continue
        if not any(weights):
            lines.append(DocLine(None, agency, ZERO, ZERO, None, ZERO, [LineTax(agency, tax)], ""))
            continue
        for ln, share in zip(lines, allocate_pro_rata(tax, weights, currency)):
            if share:
                ln.taxes.append(LineTax(agency, share))


def read_ptb(artifact: Artifact, currency: str | None) -> PtbBook:
    """The backup's books in `currency` ("" until one is chosen: the backup names none)."""
    reader = _Reader(_members(artifact), currency or "")
    book = reader.book
    reader.read_lists()
    reader.read_balances()
    reader.read_journals()
    steps.roles_from_ledger(book)
    steps.tax_rates(book)
    book.object_counts.update({"Account": len(book.accounts), "Contact": len(book.contacts), "Item": len(book.items),
                               "Invoice or bill": len(book.documents), "Journal": len(book.journals)})
    return book


def matches(artifact: Artifact) -> bool:
    """Whether the file is a Sage 50 backup: named .ptb (the reader says what such a file lacks),
    or a zip holding the DDF dictionary a backup carries."""
    if artifact.original_name.lower().endswith(".ptb"):
        return True
    try:
        with open(artifact.path, "rb") as file:
            if file.read(2) != b"PK" or not tabular.zip_directory_fits(file):
                return False
            with zipfile.ZipFile(file) as archive:
                names = {PurePosixPath(n).name.upper() for n in archive.namelist()}
    except tabular.ZIP_ERRORS:
        return False
    return all(d in names for d in DICTIONARY)

