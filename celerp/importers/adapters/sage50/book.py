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
from celerp.importers.adapters.base import Artifact, ScanError
from celerp.importers.adapters.exports import steps
from celerp.importers.adapters.exports.ledger import GENERAL_JOURNAL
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
    TaxCode,
)
from celerp.importers.adapters.sage50 import btrieve, ddf
from celerp.services.money import money_display, money_total
from ui.i18n import t

SOURCE_SYSTEM = "sage50"
SOURCE_NAME = "Sage 50 / Peachtree"
DAMAGED = "migration.err_ptb_damaged"
# The largest backup accepted. What its files unpack to is bounded by tabular.BoundedZip.
MAX_BACKUP_BYTES = 512 * 1024 * 1024
DICTIONARY = (ddf.FILE_DDF, ddf.FIELD_DDF)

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


# ── The zip ──────────────────────────────────────────────────────────────────

def _members(artifact: Artifact, holding: tabular.Holding) -> dict[str, bytes]:
    """The dictionary and each table file the reader uses, by table name (the dictionary by its
    file name). Every file is charged to the shared unpack limits (tabular.BoundedZip), and kept on
    `holding`, before it is opened."""
    name = artifact.original_name
    with open(artifact.path, "rb") as file:
        if not tabular.zip_directory_fits(file):
            raise ScanError(t("migration.err_file_too_large"))
        try:
            with zipfile.ZipFile(file) as archive:
                infos: dict[str, zipfile.ZipInfo] = {}
                repeated: set[str] = set()
                for i in archive.infolist():  # found by name, letter case and folder aside
                    if not i.is_dir() and infos.setdefault(PurePosixPath(i.filename).name.upper(), i) is not i:
                        repeated.add(PurePosixPath(i.filename).name.upper())

                def entry(file_name: str) -> zipfile.ZipInfo | None:
                    """The one file of that name, or None; a name the reader uses held twice is refused,
                    never read with one of the two dropped."""
                    if file_name in repeated:
                        raise tabular.DuplicateMember(file_name)
                    return infos.get(file_name)

                found = {d: entry(d) for d in DICTIONARY}
                if not all(found.values()):
                    raise ScanError(t("migration.err_ptb_no_dictionary", name=name))
                reader = tabular.BoundedZip(archive, holding)
                dictionary = reader.read_all(found.values())
                out = {d: dictionary[info.filename] for d, info in found.items()}
                tables = ddf.read_dictionary(out["FILE.DDF"], out["FIELD.DDF"], holding)
                located = {}
                for table in TABLES:
                    info = entry(tables[table].location.upper()) if table in tables else None
                    if info is None:
                        raise ScanError(t("migration.err_ptb_page", table=table, page=0))
                    located[table] = info
                read = reader.read_all(located.values())
                out.update((table, read[info.filename]) for table, info in located.items())
        except tabular.MemberTooLarge as exc:
            raise ScanError(t("migration.err_file_too_large")) from exc
        except tabular.DuplicateMember as exc:
            repeat = PurePosixPath(str(exc).replace("\\", "/")).name
            raise ScanError(t("migration.err_ptb_repeated_file", name=name, file=repeat)) from exc
        except tabular.ZIP_ERRORS as exc:
            raise ScanError(t("migration.err_ptb_unreadable", name=name)) from exc
    out["tables"] = tables
    return out


# ── The books ────────────────────────────────────────────────────────────────

class _Reader:
    def __init__(self, members: dict, base: str, holding: tabular.Holding) -> None:
        self.dictionary: dict[str, ddf.Table] = members.pop("tables")
        self.members = members
        self.holding = holding
        self.book = PtbBook(SOURCE_SYSTEM, base=base, unstated_balance="migration.err_ptb_balance_unstated")
        self.codes: dict[int, str] = {}                  # GLAcntNumber -> AccountID
        self.people: dict[bool, dict[int, str]] = {}      # sales side -> RecordNumber -> contact
        self.item_codes: dict[int, str] = {}
        self.documents: dict[tuple[str, str, str], list[str]] = {}  # (S/P, Reference, contact) -> invoice/bill keys
        self.carried: set[str] = set()                    # S:/P: and Reference of a sale or purchase not a document

    def rows(self, name: str) -> list[dict]:
        table = self.dictionary[name]
        records = btrieve.records(self.members[name], name, self.holding)
        for f in table.unknown:
            self.book.unread[UNREAD.format(name, f.name, f.type)] = len(records)
        rows = []
        for n, raw in enumerate(records, start=1):
            rows.append(ddf.record_values(table, raw, n))
            self.holding.charge(rows[-1])
        return rows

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
            target = self.resolve(doc.key[0], doc.reference, doc.contact) if doc.reference else None
            if target is not None:
                doc.applied = {target: doc.total}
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
                         contact=contact if r["RowType"] in (PARTY, RETAINAGE_ROW) and contact else None,
                         currency=book.base)
                  for r in rows]
        if difference := money_total(ln.amount for ln in posted):
            raise ScanError(t("migration.err_ptb_unbalanced", reference=h["Reference"],
                              date=h["TransactionDate"].isoformat(), difference=money_display(abs(difference), book.base)))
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
                self.journal(h, CARRIED.format(VOIDED if voided else RETAINAGE), GENERAL_JOURNAL, contact, posted)
            else:
                self.document(h, rows, posted, contact, sales)
        elif ex in (RECEIPTS, PAYMENTS):
            self.cash(h, rows, posted, contact, sales, voided)
        else:
            banks = len(posted) == 2 and all(book.accounts[ln.account].control == "bank" for ln in posted)
            self.journal(h, "General journal entry", "bank transfer" if banks else GENERAL_JOURNAL, "", posted)

    def journal(self, h: dict, source: str, kind: str, contact: str, lines: list[GLLine], **extra) -> None:
        number = str(h["PostOrder"])
        self.book.journals.append(GLJournal(
            f"J:{number}", number, h["TransactionDate"], source, kind, h["Reference"], extra.pop("invoice", ""),
            contact, self.book.base, [ln for ln in lines if ln.amount], **extra))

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
                book.tax_codes.setdefault(agency, TaxCode(agency, ZERO, ln.account, "Sales Tax Agency"))
                if book.accounts[ln.account].control is None:
                    book.accounts[ln.account].control = "tax"
            else:
                net = -sign * ln.amount
                quantity = abs(r["Quantity"]) or Decimal(1)
                item = self.item_codes[r["ItemRecordNumber"]] if r["ItemRecordNumber"] else None
                lines.append(DocLine(item, ln.description, quantity if net >= 0 else -quantity,
                                     abs(net) / quantity, None, net, [], ln.account))
        steps.spread_taxes(lines, taxes, book.base)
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
            tax_total=money_total(ln.tax for ln in lines), paid=ZERO, amount_due=total)
        if not credit:
            self.documents.setdefault((letter, number, contact), []).append(key)
        side = "receivable" if sales else "payable"
        self.journal(h, source, f"{side} {'credit note' if credit else 'invoice'}", contact, posted,
                     invoice=number, document=key)

    def resolve(self, letter: str, number: str, contact: str) -> str | None:
        """The one invoice or bill `letter`, `number` and `contact` names, or None when there is
        no such document. Refused when more than one matches: nothing in the backup tells them
        apart, so settling or crediting either would be a guess."""
        keys = self.documents.get((letter, number, contact))
        if keys and len(keys) > 1:
            raise ScanError(t("migration.err_source_document_number_repeated", source=SOURCE_NAME,
                              number=number, contact=contact))
        return keys[0] if keys else None

    def cash(self, h: dict, rows: list[dict], posted: list[GLLine], contact: str, sales: bool, voided: bool) -> None:
        """A receipt or payment settles the document its header applies it to, by what it moved on
        the customer or vendor; a prepayment, a voided one or one applied to nothing settles nothing."""
        letter, ref = "S" if sales else "P", h["ApplyToInvoice"]
        doc = self.resolve(letter, ref, contact) if ref else None
        settles: dict[str, Decimal | None] = {}
        if h["Prepayment"]:
            self.book.skipped[PREPAYMENT] += 1
        elif ref and doc is None and f"{letter}:{ref}" not in self.carried:
            self.book.skipped[UNMATCHED] += 1
        elif doc is not None and not voided:
            moved = abs(money_total(ln.amount for r, ln in zip(rows, posted) if r["RowType"] == PARTY))
            if moved:
                settles[doc] = moved
        kind = ("receivable payment" if sales else "payable payment") if settles else \
            ("cash receipt" if sales else "cash disbursement")
        self.journal(h, "Receipt" if sales else "Payment", kind, contact, posted, settles=settles)


def read_ptb(artifact: Artifact, currency: str | None) -> PtbBook:
    """The backup's books in `currency` ("" until one is chosen: the backup names none)."""
    holding = tabular.Holding(0, ScanError(t("migration.err_file_too_large")))
    reader = _Reader(_members(artifact, holding), currency or "", holding)
    book = reader.book
    reader.read_lists()
    reader.read_balances()
    reader.read_journals()
    book.notes_applied_as_stated = True       # residuals() resolves each memo's ApplyToInvoice itself
    steps.roles_from_ledger(book)
    steps.tax_rates(book, steps.SOURCE_TAX_ACCOUNT)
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

