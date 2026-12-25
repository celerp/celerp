# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Read a Xero snapshot into a `Book`.

The snapshot is the one file Celerp writes when it has read an organisation through
the Xero relay: the organisation, chart of accounts, tax rates, contacts, items,
invoices, bills and credit notes, payments, bank transactions, manual journals,
overpayments, prepayments and a trial balance at each financial year end and at the date
of the read. Every read is
stored with its parameters and body, as Xero gave it. Every field is checked as it is
read; a field that is missing or of the wrong type refuses the file naming the resource
and the record's position.

Xero does not share its ledger through the API, so the ledger is rebuilt: each document,
payment, bank transaction and manual journal posts its own journal, converted at the rate
Xero gives the record, as Xero posts it, and so does a foreign credit applied to a document
at another rate. What Xero keeps but does not list (a revaluation,
a transfer between bank accounts, a conversion balance) is carried by one adjustment at
each trial balance date, account by account, so the rebuilt ledger equals Xero's trial
balance there.
"""

from __future__ import annotations

import calendar
import json
import math
import re
from collections import defaultdict
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import NamedTuple

from celerp.importers.adapters.base import Artifact, ArtifactSet, ScanError, SourceRevisionError, single
from celerp.importers.adapters.exports import steps
from celerp.importers.adapters.exports.book import (
    NOTE_TARGETS, ZERO, Account, Book, Contact, DocLine, Document, GLJournal, GLLine, Item, TaxCode, one_tax,
)
from celerp.importers.adapters.exports.files import LIMITS, double_money, money, too_long
from celerp.importers.tabular import MAX_HELD, Holding
from celerp.services.money import money_net, money_total, round_money, to_decimal
from celerp.services.periods import fiscal_year_start_month
from ui.i18n import t

SOURCE_SYSTEM = "xero"

SOURCE_NAME = "Xero"
DAMAGED = "migration.err_xero_damaged"
ACCOUNT_MISSING = "migration.err_xero_account_missing"

KIND = "xero-snapshot"
# How a snapshot starts, as the fetch writes it: an object whose first member is its kind, after
# any byte order mark and white space. A file is recognised by these leading bytes alone, so
# detection asks nothing more of a file from another source, and only the read applies the limits.
HEAD = re.compile(rb'(?:\xef\xbb\xbf)?\s*\{\s*"kind"\s*:\s*' + re.escape(json.dumps(KIND, ensure_ascii=False).encode()))
HEAD_BYTES = 1024
SNAPSHOT = "migration.err_xero_snapshot_unreadable"
FIELD = "migration.err_xero_snapshot_field"
CHANGED = "migration.err_xero_snapshot_changed"
PAGES = "migration.err_xero_snapshot_pages"
TOTAL = "migration.err_xero_snapshot_total"
BALANCES = "migration.err_xero_snapshot_balances"
CONTACT_BALANCE = "migration.err_xero_snapshot_contact_balance"
CONTROL_BALANCE = "migration.err_xero_snapshot_control_balance"
TOO_LARGE = "migration.err_xero_snapshot_too_large"
# What reading a snapshot holds is charged to MAX_HELD as Python holds it, by the larger of two
# measures taken before it is parsed:
# - its bytes: the parsed document and the book built from it take about nine bytes for each byte
#   of a snapshot as Xero's records make it (measured on the fixture snapshot with its invoices
#   repeated, 10 to 102 MB), and no more than nine for any text however it is spelled (the file,
#   its decoded text and the strings parsed from it, four bytes a character at most). So the
#   snapshot's limit, the per-file limit its file declares and the fetch stops at, is MAX_HELD
#   over HELD_PER_BYTE;
# - the values it builds: each object, list, member and item, counted by the characters that open
#   or separate them (`{`, `[`, `,`, `:`, also counted inside strings, which only charges more),
#   holds at most HELD_PER_VALUE bytes with the file and its text (measured at 40 to 70 on files
#   made of nothing but empty objects, nested lists, short strings, numbers or one-member objects).
#   A snapshot as Xero's records make it has one per 11 bytes, so only a file made by hand reaches
#   MAX_HELD this way before it reaches the byte limit.
HELD_PER_BYTE = 10
HELD_PER_VALUE = 80
VALUE_MARKS = (b"{", b"[", b",", b":")
MAX_SNAPSHOT_BYTES = min(LIMITS.file_bytes, MAX_HELD // HELD_PER_BYTE)
# What the snapshot file adds to the pages it is written from (snapshot_bytes): its head (the
# organisation, the time, each resource's page count and the parts Xero refused) and each
# resource's name, and ", " between two pages.
FRAME_BYTES, PAGE_SEPARATOR_BYTES = 4096, 2
TRIAL_BALANCE = "Reports/TrialBalance"
# What a snapshot holds, in the order the fetch reads it: the trial balance dates come from the
# records before it. The fetch (services/migration_xero_attachments.py) reads these and no others.
SNAPSHOT_RESOURCES = ("Organisation", "Accounts", "TaxRates", "Contacts", "Items", "Invoices", "CreditNotes",
                      "Payments", "BankTransactions", "ManualJournals", "Overpayments", "Prepayments",
                      TRIAL_BALANCE)
PAGED = ("Contacts", "Invoices", "CreditNotes", "Payments", "BankTransactions", "ManualJournals", "Overpayments",
         "Prepayments")
PAGE_SIZE = 100  # Xero's page size for its paged lists: a read short of it is the list's last
# Each record's Xero id. Should a record still come back on two pages, read twice unchanged it is
# one record; changed between the reads the snapshot is refused.
RECORD_IDS = {"Organisation": "OrganisationID", "Accounts": "AccountID", "TaxRates": "TaxType",
              "Contacts": "ContactID", "Items": "ItemID", "Invoices": "InvoiceID", "CreditNotes": "CreditNoteID",
              "Payments": "PaymentID", "BankTransactions": "BankTransactionID", "ManualJournals": "ManualJournalID",
              "Overpayments": "OverpaymentID", "Prepayments": "PrepaymentID"}
# What each read of a paged list adds to its page number. The list comes in the order of its
# records' ids, which never change, so a record edited in Xero during the read keeps its place and
# moves no other across pages. Xero leaves archived contacts out of GET Contacts unless asked; its
# other lists document no such default filter.
READ_PARAMS = {resource: {"order": f"{RECORD_IDS[resource]} ASC", **({"includeArchived": "true"} if resource == "Contacts"
                                                                      else {})} for resource in PAGED}
# Xero may refuse these under the granted access; the trial balance adjustment then covers them.
REFUSABLE = ("Overpayments", "Prepayments")
# A trial balance that lists no account on a day the records have activity up to: no evidence of
# the balances that day, so nothing is adjusted then and the person reviews it.
UNEVIDENCED = "Trial balance listing no account"
UNEVIDENCED_NOTE = "migration.coverage_xero_unevidenced_note"
# Record statuses that move no balance: a record in one is no activity.
NO_ACTIVITY = frozenset({"DRAFT", "SUBMITTED", "DELETED", "VOIDED"})
# Xero writes a report's date as "31 December 2024", in English.
MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
          "November", "December")
REFUSED_NOTE = "migration.coverage_xero_refused_note"
# The name a part's records go by in the coverage and the counts.
RECORD_NAMES = {"Overpayments": "Overpayment", "Prepayments": "Prepayment"}
# The field a payment names a refunded overpayment or prepayment by, and that record's id field.
CREDIT_FIELDS = {"Overpayment": ("Overpayments", "OverpaymentID"), "Prepayment": ("Prepayments", "PrepaymentID")}
DELETED = "Deleted invoice or bill"

# Xero account type -> account type
ACCOUNT_TYPES = {
    "BANK": "asset", "CURRENT": "asset", "FIXED": "asset", "NONCURRENT": "asset", "PREPAYMENT": "asset",
    "INVENTORY": "asset", "CURRLIAB": "liability", "LIABILITY": "liability", "TERMLIAB": "liability",
    "NONCURRENTLIABILITY": "liability", "EQUITY": "equity", "REVENUE": "revenue", "SALES": "revenue",
    "OTHERINCOME": "revenue", "DIRECTCOSTS": "cogs", "EXPENSE": "expense", "OVERHEADS": "expense",
    "DEPRECIATN": "expense",
}
# The control a Xero account type or system account names.
TYPE_CONTROLS = {"BANK": "bank", "INVENTORY": "inventory"}
SYSTEM_CONTROLS = {"DEBTORS": "receivable", "CREDITORS": "payable", "GST": "tax",
                   "RETAINEDEARNINGS": "retained_earnings", "REALISEDCURRENCYGAIN": "exchange_difference"}
# The system accounts a revaluation of foreign balances moves in Xero (_check_controls).
CURRENCY_GAINS = frozenset({"REALISEDCURRENCYGAIN", "UNREALISEDCURRENCYGAIN"})
DOCUMENT_TYPES = {"ACCREC": "invoice", "ACCPAY": "bill", "ACCRECCREDIT": "credit_note", "ACCPAYCREDIT": "debit_note"}
DOCUMENT_STATUS = {"AUTHORISED": "posted", "PAID": "posted", "VOIDED": "void", "DRAFT": "draft",
                   "SUBMITTED": "draft", "DELETED": None}
# The name Xero shows for the journal each kind of record posts; the journal's kind is its lower case.
DOCUMENT_SOURCES = {"ACCREC": "Receivable Invoice", "ACCRECCREDIT": "Receivable Credit Note",
                    "ACCPAY": "Payable Invoice", "ACCPAYCREDIT": "Payable Credit Note"}
BANK_SOURCES = {"RECEIVE": "Receive Money", "SPEND": "Spend Money", "RECEIVE-OVERPAYMENT": "Receivable Overpayment",
                "SPEND-OVERPAYMENT": "Payable Overpayment", "RECEIVE-PREPAYMENT": "Receivable Prepayment",
                "SPEND-PREPAYMENT": "Payable Prepayment"}
# Each half of a transfer names only its own bank account, so the transfer is carried by the adjustment;
# on a bank account kept in another currency the half gives that adjustment its amount there.
TRANSFERS = frozenset({"RECEIVE-TRANSFER", "SPEND-TRANSFER"})
TRANSFER = "Bank transfer"
ADJUSTMENT = "Xero balance adjustment"
UNSTATED = "Account left out of Xero's trial balance"
UNSTATED_NOTE = "migration.coverage_xero_unstated_note"
UNEXPLAINED = "Currency gain or loss no record explains"
UNEXPLAINED_NOTE = "migration.coverage_xero_unexplained_note"
YEAR_END = "Financial year end"
YEAR_END_NOTE = "migration.coverage_xero_year_end_note"
_CODE = re.compile(r"\(([^()]*)\)\s*$")


def _body_key(resource: str) -> str:
    return {"Organisation": "Organisations", TRIAL_BALANCE: "Reports"}.get(resource, resource)


def collection(resource: str, body) -> list | None:
    """The records one read of *resource* gave: its list, empty when Xero sent the list as null
    (Xero's way of giving none), and None when the body holds no such list. None is missing
    evidence, never no records: the fetch ends the read naming the part, and the reader refuses it."""
    key = _body_key(resource)
    if not isinstance(body, dict) or key not in body:
        return None
    value = body[key]
    if value is None:
        return []
    return value if isinstance(value, list) else None


def year_ends(ends: tuple[int, int], first: date, last: date) -> list[date]:
    """Each financial year end (month, day) from *first* through *last*; a day past the month's
    end means its last day."""
    month, day = ends
    dates = (date(y, month, min(day, calendar.monthrange(y, month)[1])) for y in range(first.year, last.year + 1))
    return [on for on in dates if first <= on <= last]


class _Records:
    """One resource's records across its stored reads, each Xero id once (RECORD_IDS), each read by
    a typed accessor that refuses a missing or mistyped field naming the resource and the record's
    1-based position among them. A record read twice with different content changed during the
    read: refused naming its position."""

    def __init__(self, snapshot: dict, resource: str) -> None:
        self.resource = resource
        self.rows: list[dict] = []
        id_field, seen = RECORD_IDS[resource], {}
        for page in snapshot["pages"].get(resource, []):
            rows = collection(resource, page.get("body") if isinstance(page, dict) else None)
            if rows is None:
                raise ScanError(t(FIELD, resource=resource, index=len(self.rows) + 1, field=_body_key(resource)))
            for row in rows:
                record_id = row.get(id_field) if isinstance(row, dict) else None
                if not isinstance(record_id, str):
                    self.rows.append(row)
                elif record_id not in seen:
                    self.rows.append(row)
                    seen[record_id] = len(self.rows)
                elif self.rows[seen[record_id] - 1] != row:
                    raise ScanError(t(CHANGED, resource=resource, index=seen[record_id]))

    def __iter__(self):
        for index, row in enumerate(self.rows, 1):
            if not isinstance(row, dict):
                raise ScanError(t(FIELD, resource=self.resource, index=index, field="record"))
            yield _Row(self.resource, index, row)


class _Row:
    def __init__(self, resource: str, index: int, row: dict) -> None:
        self.resource, self.index, self.row = resource, index, row

    def fail(self, field: str) -> ScanError:
        return ScanError(t(FIELD, resource=self.resource, index=self.index, field=field))

    def get(self, field: str):
        return self.row.get(field)

    def id(self, field: str) -> str:
        value = self.row.get(field)
        if not isinstance(value, str) or not value.strip():
            raise self.fail(field)
        return value

    def text(self, field: str) -> str:
        value = self.row.get(field)
        if value is None:
            return ""
        if not isinstance(value, str):
            raise self.fail(field)
        return value.strip()

    def amount(self, field: str, *, optional: bool = False) -> Decimal:
        value = self.row.get(field)
        if value is None and optional:
            return ZERO
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise self.fail(field)
        try:
            return double_money(value)
        except (ScanError, InvalidOperation) as exc:
            raise self.fail(field) from exc

    def in_base(self, native: Decimal, currency: str, base: str, field: str = "CurrencyRate") -> Decimal:
        """`native` in the base currency at the record's rate (record currency per base unit),
        rounded as Xero rounds it; a base currency record is its own amount."""
        if currency == base:
            return native
        value = self.row.get(field)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
            raise self.fail(field)
        try:
            converted = round_money(native / to_decimal(value), base)
        except (ArithmeticError, ValueError) as exc:
            raise self.fail(field) from exc
        if too_long(converted):
            raise self.fail(field)
        return converted

    def date(self, field: str, *, optional: bool = False) -> date | None:
        from celerp.connectors.xero import xero_when
        value = self.row.get(field)
        if value is None and optional:
            return None
        when = xero_when(value) if isinstance(value, str) else None
        if when is None:
            raise self.fail(field)
        return when.date()

    def enum(self, field: str, allowed) -> str:
        value = self.row.get(field)
        if not isinstance(value, str) or value not in allowed:
            raise self.fail(field)
        return value

    def child(self, field: str) -> _Row:
        value = self.row.get(field)
        if not isinstance(value, dict):
            raise self.fail(field)
        return _Row(self.resource, self.index, value)

    def children(self, field: str) -> list[_Row]:
        value = self.row.get(field) or []
        if not isinstance(value, list) or not all(isinstance(v, dict) for v in value):
            raise self.fail(field)
        return [_Row(self.resource, self.index, v) for v in value]


def too_large() -> SourceRevisionError:
    """The refusal of a snapshot past MAX_SNAPSHOT_BYTES."""
    return SourceRevisionError(t(TOO_LARGE, limit=f"{MAX_SNAPSHOT_BYTES / 10 ** 6:.3g}"))


def snapshot_bytes(pages_bytes: int, pages: int) -> int:
    """The most the snapshot file written from `pages` stored pages of `pages_bytes` bytes in all
    comes to: the measure the fetch stops at is the one the reader refuses by."""
    return pages_bytes + pages * PAGE_SEPARATOR_BYTES + FRAME_BYTES


def _load(artifacts: ArtifactSet) -> dict | None:
    """The snapshot's content, or None when the file is not a Xero snapshot. A file past
    MAX_SNAPSHOT_BYTES is refused by its size, and one whose parse would take the read past
    MAX_HELD is refused as too large, both before it is parsed: the read's Holding starts from the
    bytes it holds the file in and fits what parsing them builds, by the larger of the two measures
    above. Only the read applies these limits: detection recognises a snapshot by its leading bytes
    (_is_snapshot)."""
    artifact = single(artifacts, SNAPSHOT)
    if artifact.size_bytes > MAX_SNAPSHOT_BYTES:
        raise too_large()
    try:
        raw = artifact.path.read_bytes()
    except OSError:
        return None
    Holding(len(raw), SourceRevisionError(t("migration.err_file_too_large"))).fits(
        max(len(raw) * HELD_PER_BYTE, sum(map(raw.count, VALUE_MARKS)) * HELD_PER_VALUE) - len(raw))
    try:
        data = json.loads(raw, parse_constant=lambda c: None)
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict) or data.get("kind") != KIND or not isinstance(data.get("pages"), dict) \
            or not isinstance(data.get("progress"), dict):
        return None
    return data


def unreadable(snapshot: dict) -> list[str]:
    """The parts Xero refused to share, as the fetch recorded them."""
    refused = snapshot.get("unreadable") or []
    return [r for r in SNAPSHOT_RESOURCES if r in refused] if isinstance(refused, list) else list(SNAPSHOT_RESOURCES)


def _check_pages(snapshot: dict) -> None:
    """Every part of a snapshot was read, one stored page per read its progress counted, in the
    order the fetch reads them, unless Xero refused one it may refuse and nothing of it is stored.
    A paged list holds pages 1 to n, each asked with READ_PARAMS, each full but the
    last, none the same as another; the trial balance one read per date, the dates rising; any
    other part one read. A part never read,
    read out of order or twice, or refused when Xero must share it, is not evidence of its
    records: the snapshot is refused naming it."""
    refused = unreadable(snapshot)
    for resource in SNAPSHOT_RESOURCES:
        stored, reads = snapshot["pages"].get(resource), snapshot["progress"].get(resource)
        if resource in refused and resource in REFUSABLE and not stored and not reads:
            continue
        if resource in refused or not isinstance(stored, list) or not stored or isinstance(reads, bool) \
                or len(stored) != reads or not _in_sequence(resource, stored):
            raise ScanError(t(PAGES, resource=resource))


def _in_sequence(resource: str, stored: list) -> bool:
    """*stored* are the reads the fetch makes of *resource*, in its order (_check_pages)."""
    params = [page.get("params") if isinstance(page, dict) else None for page in stored]
    if resource in PAGED:
        bodies = [page.get("body") for page in stored]
        # A page without its list is refused by the read naming it (_Records), so it counts here as any size.
        sizes = [len(rows) if (rows := collection(resource, body)) is not None else None for body in bodies]
        return params == [{"page": str(n), **READ_PARAMS[resource]} for n in range(1, len(stored) + 1)] \
            and all(size is None or size >= PAGE_SIZE for size in sizes[:-1]) \
            and (sizes[-1] is None or sizes[-1] < PAGE_SIZE) \
            and not any(body in bodies[:n] for n, body in enumerate(bodies))
    if resource == TRIAL_BALANCE:
        dates = [p.get("date") if isinstance(p, dict) and len(p) == 1 else None for p in params]
        return all(isinstance(d, str) for d in dates) and all(a < b for a, b in zip(dates, dates[1:]))
    return params == [{}]


def _accounts(book: Book, snapshot: dict) -> dict[str, str]:
    """The chart; returns account code by AccountID."""
    codes = {}
    for row in _Records(snapshot, "Accounts"):
        code = row.text("Code") or row.id("AccountID")
        kind = row.enum("Type", ACCOUNT_TYPES)
        system = row.text("SystemAccount")
        control = SYSTEM_CONTROLS.get(system) or TYPE_CONTROLS.get(kind)
        book.accounts[code] = Account(code, row.text("Name") or code, ACCOUNT_TYPES[kind], control,
                                      row.text("CurrencyCode").upper() or None, row.text("Status") != "ARCHIVED")
        codes[row.id("AccountID")] = code
    return codes


def _tax_rates(book: Book, snapshot: dict) -> dict[str, str]:
    """Tax rates by name, each at its effective rate; returns the name by Xero tax type."""
    names = {}
    for row in _Records(snapshot, "TaxRates"):
        name = row.text("Name") or row.id("TaxType")
        book.tax_codes[name] = TaxCode(name, row.amount("EffectiveRate", optional=True))
        names[row.id("TaxType")] = name
    return names


def _contacts(book: Book, snapshot: dict) -> dict[str, str]:
    """Contacts; returns the name by ContactID. Each carries the identity the Xero connector
    knows it by, so a later sync updates it and adds no second contact."""
    from celerp.connectors.xero import contact_identity  # the connectors load the importers
    names = {}
    for row in _Records(snapshot, "Contacts"):
        name = row.text("Name") or row.id("ContactID")
        contact = Contact(name, email=row.text("EmailAddress") or None, tax_id=row.text("TaxNumber") or None,
                          currency=row.text("DefaultCurrency").upper() or None,
                          identity=contact_identity(row.id("ContactID")))
        if row.get("IsCustomer") is True:
            contact.roles.add("customer")
        if row.get("IsSupplier") is True:
            contact.roles.add("supplier")
        book.contacts[name] = contact
        names[row.id("ContactID")] = name
    return names


def _items(book: Book, snapshot: dict) -> None:
    """Items. Each carries the identity the Xero connector knows it by, so a later product
    sync updates it and adds no second item of its code."""
    from celerp.connectors.xero import item_identity  # the connectors load the importers
    for row in _Records(snapshot, "Items"):
        code = row.text("Code") or row.id("ItemID")
        sales = row.child("SalesDetails") if row.get("SalesDetails") is not None else None
        price = sales.amount("UnitPrice") if sales is not None and sales.get("UnitPrice") is not None else None
        book.items[code] = Item(code, row.text("Name") or code, row.text("Description") or None, price,
                                identity=item_identity(row.id("ItemID")))


def _contact(book: Book, contacts: dict[str, str], row: _Row) -> str:
    """The name of the contact *row* names, by its ContactID among the contacts read. Xero lists
    every contact, archived ones too (READ_PARAMS), so one the read lacks moved between pages
    while the list was read: refused naming *row*, never carried under the name *row* quotes."""
    name = contacts.get(row.child("Contact").id("ContactID"))
    if name is None:
        raise row.fail("Contact")
    book.contact(name)
    return name


class _Credit(NamedTuple):
    """An overpayment or prepayment: whose it is, on which side, and the credit Xero says it still leaves."""
    row: _Row
    name: str
    sales: bool
    contact: str
    currency: str
    remaining: Decimal


def _credits(book: Book, snapshot: dict, contacts: dict[str, str]) -> dict[str, _Credit]:
    """Each live overpayment and prepayment Xero listed, by its Xero id."""
    out = {}
    for name, (resource, id_field) in CREDIT_FIELDS.items():
        for row in _Records(snapshot, resource):
            kind = row.enum("Type", BANK_SOURCES)
            if row.text("Status") in ("VOIDED", "DELETED"):
                continue
            out[row.id(id_field)] = _Credit(row, name, kind.startswith("RECEIVE"), _contact(book, contacts, row),
                                            row.text("CurrencyCode").upper() or book.base,
                                            row.amount("RemainingCredit"))
    return out


def document_key(resource: str, xero_id: str) -> str:
    """The source id a Xero invoice, bill or credit note is imported under: its resource and its
    Xero id. The attachment fetch finds the imported document by the same key."""
    return f"{resource}:{xero_id}"


def _documents(book: Book, snapshot: dict, contacts: dict[str, str],
               taxes: dict[str, str]) -> dict[str, tuple[Document, _Row]]:
    """Invoices, bills and credit notes; returns each carried document, with the record it was
    read from, by its Xero id. Each is keyed by its typed Xero id (document_key), never by its
    number, which Xero lets two documents share or leave out. An invoice or bill also carries
    the identity the Xero connector knows it by, so a later sync finds it and books nothing twice."""
    from celerp.connectors.xero import invoice_identity  # the connectors load the importers
    rows = []
    for resource, id_field, number_field in (("Invoices", "InvoiceID", "InvoiceNumber"),
                                             ("CreditNotes", "CreditNoteID", "CreditNoteNumber")):
        for row in _Records(snapshot, resource):
            doc_type = DOCUMENT_TYPES[row.enum("Type", DOCUMENT_TYPES)]
            status = DOCUMENT_STATUS[row.enum("Status", DOCUMENT_STATUS)]
            rows.append((row, row.id(id_field), row.text(number_field), doc_type, status,
                         _contact(book, contacts, row), resource))
    by_id: dict[str, tuple[Document, _Row]] = {}
    for row, xero_id, number, doc_type, status, contact, resource in rows:
        if status is None:
            book.skipped[DELETED] += 1
            continue
        sales = doc_type in ("invoice", "credit_note")
        number = number or xero_id
        inclusive = row.text("LineAmountTypes") == "Inclusive"
        lines = []
        for ln in row.children("LineItems"):
            item = ln.text("ItemCode") or None
            if item and item not in book.items:
                book.items[item] = Item(item, ln.text("Description") or item)
            tax_type = ln.text("TaxType")
            tax_code = taxes.get(tax_type, tax_type) or None
            if tax_code:
                book.tax_codes.setdefault(tax_code, TaxCode(tax_code, ZERO))
            tax = ln.amount("TaxAmount", optional=True)
            net = ln.amount("LineAmount") - (tax if inclusive else ZERO)
            tracking = {tr.text("Name"): tr.text("Option") for tr in ln.children("Tracking")
                        if tr.text("Name") and tr.text("Option")}
            book.tracking |= set(tracking)
            lines.append(DocLine(item, ln.text("Description"), ln.amount("Quantity", optional=True),
                                 ln.amount("UnitAmount", optional=True),
                                 ln.amount("DiscountRate", optional=True) or None, net, one_tax(tax_code, tax),
                                 ln.text("AccountCode"), tracking))
        total = row.amount("Total")
        if money_total(ln.net + ln.tax for ln in lines) != total:
            raise ScanError(t(TOTAL, resource=resource, number=number))
        if resource == "CreditNotes":
            due = row.amount("RemainingCredit", optional=status != "posted")
        else:
            due = row.amount("AmountDue")
        key = document_key(resource, xero_id)
        doc = Document(
            key=key, number=number, doc_type=doc_type, source_type=row.text("Type"), contact=contact,
            reference=row.text("Reference"), date=row.date("Date"), due=row.date("DueDate", optional=True),
            currency=row.text("CurrencyCode").upper() or book.base, status=status, lines=lines, total=total,
            tax_total=row.amount("TotalTax", optional=True), paid=total - due, amount_due=due, file=resource,
            identity=invoice_identity(xero_id) if resource == "Invoices" else None)
        book.documents[key] = doc
        book.contact(contact).roles.add("customer" if sales else "supplier")
        by_id[xero_id] = doc, row
    return by_id


def _allocated_to(docs: dict[str, tuple[Document, _Row]], row: _Row, part: _Row, doc_type: str, contact: str,
                  currency: str) -> tuple[Document, _Row]:
    """The document one allocation of the credit `row` applies to, by its Xero id, with its
    record: a posted invoice or bill (`doc_type`) of the credit's contact and currency. Any
    other allocation is refused, never dropped or read from the credit's reference."""
    target, record = docs.get(part.child("Invoice").text("InvoiceID"), (None, None))
    if (target is None or target.status != "posted" or target.doc_type != doc_type or target.contact != contact
            or target.currency != currency):
        raise row.fail("Allocations")
    return target, record


def _allocations(book: Book, docs: dict[str, tuple[Document, _Row]], refunds: dict[str, Decimal]) -> None:
    """Each posted credit note applies what Xero's allocations state, to each document by its Xero
    id (_allocated_to). Allocated and refunded together they are the credit Xero says was used."""
    book.notes_applied_as_stated = True
    for note, row in docs.values():
        if note.file != "CreditNotes" or note.status != "posted":
            continue
        if row.get("Allocations") is None and note.paid:
            raise row.fail("Allocations")
        for part in row.children("Allocations"):
            target, _ = _allocated_to(docs, row, part, NOTE_TARGETS[note.doc_type], note.contact, note.currency)
            note.applied[target.key] = money_total((note.applied.get(target.key, ZERO), part.amount("Amount")))
        if money_total((*note.applied.values(), refunds.get(note.key, ZERO))) != note.paid:
            raise row.fail("Allocations")


class _Allocation(NamedTuple):
    """Part of an overpayment, prepayment or foreign credit note applied to an invoice or bill."""
    part: tuple                 # which part it is: the credit's resource, its Xero id and the allocation's place
    on: date
    amount: Decimal             # in the credit's and the document's currency
    credit: _Row                # the credit's record, whose rate its side clears at
    note: str | None            # the credit's key where it is a credit note, which then settles as a document does
    reference: str
    target: Document
    record: _Row                # the document's record, whose rate its side clears at


def _credit_allocations(book: Book, docs: dict[str, tuple[Document, _Row]],
                        credits: dict[str, _Credit]) -> list[_Allocation]:
    """Every allocation Xero states of a live overpayment or prepayment or of a posted foreign
    credit note, each to its document (_allocated_to). A base currency credit note applies as a
    document does (_allocations) and books nothing more."""
    held = [(note.file, row.id("CreditNoteID"), row, note.key, note.number, NOTE_TARGETS[note.doc_type], note.contact,
             note.currency) for note, row in docs.values() if note.file == "CreditNotes" and note.status == "posted"]
    held += [(CREDIT_FIELDS[credit.name][0], xero_id, credit.row, None, credit.row.text("Reference"),
              "invoice" if credit.sales else "bill", credit.contact, credit.currency)
             for xero_id, credit in credits.items()]
    out = []
    for resource, xero_id, row, note, reference, doc_type, contact, currency in held:
        if note is not None and not book.is_foreign(currency):
            continue
        for place, part in enumerate(row.children("Allocations")):
            target, record = _allocated_to(docs, row, part, doc_type, contact, currency)
            out.append(_Allocation((resource, xero_id, place), part.date("Date"), part.amount("Amount"), row, note,
                                   reference, target, record))
    return out


def _code(accounts: dict[str, str], ref: _Row) -> str:
    """The account code a reference names by AccountID or Code."""
    return accounts.get(ref.text("AccountID")) or ref.text("Code") or ref.id("AccountID")


def _journal(book: Book, key: str, on: date, source: str, lines: list[GLLine], *, reference: str = "",
             invoice: str = "", contact: str = "", currency: str | None = None) -> GLJournal:
    journal = GLJournal(key, "", on, source, source.lower(), reference, invoice, contact, currency or book.base,
                        [ln for ln in lines if ln.amount])
    book.journals.append(journal)
    return journal


def _document_journals(book: Book, docs: dict[str, tuple[Document, _Row]]) -> dict[str, Decimal]:
    """Each posted invoice, bill and credit note posts as Xero posts it: every line's net and tax
    at the document's rate, the customer or supplier line their sum. Returns that sum by the
    document's key: what it put on receivables or payables, for its payments to clear."""
    posted = {}
    for doc, row in docs.values():
        if doc.status != "posted":
            continue
        sign = (1 if doc.sales else -1) * (-1 if doc.doc_type in ("credit_note", "debit_note") else 1)
        lines = []
        for ln in doc.lines:
            lines.append(GLLine(ln.account, -sign * row.in_base(ln.net, doc.currency, book.base), None, ln.description,
                                ln.tracking, currency=doc.currency))
            lines += [GLLine(book.tax_account_for(tax.code) or "", -sign * row.in_base(tax.amount, doc.currency, book.base),
                             None, ln.description, ln.tracking, currency=doc.currency) for tax in ln.taxes if tax.amount]
        foreign = sign * doc.total if book.is_foreign(doc.currency) else None
        posted[doc.key] = -sign * money_total(ln.amount for ln in lines)
        lines.append(GLLine(book.party_account(doc.doc_type), sign * posted[doc.key], foreign, doc.number,
                            currency=doc.currency))
        journal = _journal(book, f"J:{doc.file}:{row.id('CreditNoteID' if doc.file == 'CreditNotes' else 'InvoiceID')}",
                           doc.date, DOCUMENT_SOURCES[doc.source_type], lines, reference=doc.reference,
                           invoice=doc.number, contact=doc.contact, currency=doc.currency)
        journal.document = doc.key
    return posted


def _paid(docs: dict[str, tuple[Document, _Row]], row: _Row, field: str) -> tuple[Document, _Row]:
    """The invoice, bill or credit note a payment names, with its record. One the read lacks is
    refused naming the payment, never dropped with its money."""
    paid = docs.get(row.child(field).text(f"{field}ID"))
    if paid is None:
        raise row.fail(field)
    return paid


def _settling(book: Book, snapshot: dict, docs: dict[str, tuple[Document, _Row]], posted: dict[str, Decimal],
              allocations: list[_Allocation]) -> dict[tuple[str, tuple], Decimal]:
    """What the last part of each settled foreign document clears, by the document's key and the
    part: a payment, by its place in Xero's list, or an allocation, of a credit to an invoice or
    bill or of a credit note to the documents it went to. Every part converts at the document's
    rate and rounds on its own, so together they can come to a little more or less than the
    document posted. Xero leaves nothing behind: the part that settles the document clears what
    is left of it, less any part the read does not list, and for a payment the difference to the
    bank is a realised currency gain or loss."""
    parts: dict[str, list[tuple[date, tuple, Decimal]]] = defaultdict(list)
    records = {}
    for row in _Records(snapshot, "Payments"):
        field = next((f for f in ("Invoice", "CreditNote") if row.get(f) is not None), None)
        if field is None or row.text("Status") == "DELETED":
            continue
        doc, record = _paid(docs, row, field)
        parts[doc.key].append((row.date("Date"), ("Payments", row.index), row.amount("Amount")))
        records[doc.key] = doc, record
    for a in allocations:
        parts[a.target.key].append((a.on, a.part, a.amount))
        records[a.target.key] = a.target, a.record
        if a.note is not None:
            parts[a.note].append((a.on, a.part, a.amount))
            records[a.note] = book.documents[a.note], a.credit
    last = {}
    for key, settled in parts.items():
        doc, record = records[key]
        if doc.status != "posted" or doc.amount_due or not book.is_foreign(doc.currency):
            continue
        *earlier, (_, part, _) = sorted(settled)
        unlisted = money_net(doc.total, money_total(amount for _, _, amount in settled))
        if unlisted >= 0:
            last[key, part] = money_net(posted[key], money_total(record.in_base(amount, doc.currency, book.base)
                                                                for amount in (unlisted, *(e[2] for e in earlier))))
    return last


def _clears(book: Book, settling: dict[tuple[str, tuple], Decimal], key: str | None, part: tuple, record: _Row,
            amount: Decimal, currency: str) -> Decimal:
    """What one part clears of the record it settles: its amount at the record's rate, or what
    is left of the document it settles (_settling)."""
    if (key, part) in settling:
        return settling[key, part]
    return record.in_base(amount, currency, book.base)


def _with_gain(book: Book, lines: list[GLLine]) -> list[GLLine]:
    """The lines with what they leave unbalanced as a realised currency gain or loss."""
    gain = -money_total(ln.amount for ln in lines)
    return lines + [GLLine(book.fx_account or "REALISEDCURRENCYGAIN", gain, None, "Currency gain",
                            currency=book.base)] if gain else lines


def _allocation_journals(book: Book, allocations: list[_Allocation],
                         settling: dict[tuple[str, tuple], Decimal]) -> None:
    """Each allocation of a credit to a document, on the allocation's date. The credit's side
    leaves receivables or payables at the credit's rate and the document's at the document's
    (_clears); in a foreign currency the difference is a realised currency gain or loss, as
    Xero books it. An overpayment or prepayment settles the document from the contact's own
    account, so the document is as open as Xero shows it. A credit note applies as a document
    does (_allocations): only its currency gain or loss is booked here, and at one rate nothing."""
    for a in allocations:
        doc = a.target
        sign = 1 if doc.sales else -1
        party = book.party_account(doc.doc_type)
        foreign = sign * a.amount if book.is_foreign(doc.currency) else None
        lines = _with_gain(book, [
            GLLine(party, sign * _clears(book, settling, a.note, a.part, a.credit, a.amount, doc.currency),
                   foreign, a.reference, currency=doc.currency),
            GLLine(party, -sign * _clears(book, settling, doc.key, a.part, a.record, a.amount, doc.currency),
                   foreign and -foreign, doc.number, currency=doc.currency)])
        if a.note is None or len(lines) == 3:
            journal = _journal(book, f"J:Allocations:{':'.join(map(str, a.part))}", a.on,
                               f"{'Receivable' if doc.sales else 'Payable'} Allocation", lines,
                               reference=a.reference, invoice=doc.number, contact=doc.contact, currency=doc.currency)
            if a.note is None:
                journal.settles = {doc.key: a.amount}


def _credit(book: Book, credits: dict[str, _Credit], row: _Row, field: str) -> _Credit | None:
    """The overpayment or prepayment a payment refunds. None when Xero would not share that part:
    the refund is left to the trial balance with it (_left_refund), as its contact is
    (_check_contacts). One the part was read without is refused naming the payment."""
    if field in book.unreadable:
        return None
    credit = credits.get(row.child(field).text(CREDIT_FIELDS[field][1]))
    if credit is None:
        raise row.fail(field)
    return credit


# The payment types that refund an overpayment or prepayment, and whether a customer's.
REFUND_SALES = {"AROVERPAYMENTPAYMENT": True, "ARPREPAYMENTPAYMENT": True,
                "APOVERPAYMENTPAYMENT": False, "APPREPAYMENTPAYMENT": False}


def _left_refund(book: Book, accounts: dict[str, str], row: _Row) -> tuple[date, str, str, Decimal, Decimal]:
    """What a refund left to the trial balance moves, dated: the receivable or payable account,
    the bank account the payment names, and the payment's amount at the payment's own rate, which
    the first moves by and the second by its opposite; last, what the bank account moves in the
    payment's own currency, the one a bank account kept in another currency pays in. The adjustment
    carries exactly this (_check_controls); what the overpayment's or prepayment's own rate adds is
    a currency gain."""
    sign = -1 if REFUND_SALES[row.enum("PaymentType", REFUND_SALES)] else 1
    amount = own = row.amount("Amount")
    if row.get("CurrencyRate") is not None:
        amount = row.in_base(amount, "", book.base)
    party = book.party_account("invoice" if sign < 0 else "bill")
    return row.date("Date"), party, _code(accounts, row.child("Account")), -sign * amount, sign * own


def _payment_journals(book: Book, snapshot: dict, accounts: dict[str, str], docs: dict[str, tuple[Document, _Row]],
                      credits: dict[str, _Credit], settling: dict[tuple[str, tuple], Decimal]) -> dict[str, Decimal]:
    """Each payment of a posted invoice or bill, or refund of a credit note, overpayment or
    prepayment: the bank line at the payment's rate, the customer or supplier line at the
    record's (_clears), the
    difference a realised currency gain or loss. A refund of an overpayment or prepayment is read
    as _credit says, and a payment of a document the read lacks is refused (_paid). Returns what
    was refunded of each credit note, by its key, and what the refunds left to the trial balance
    move there (_left_refund)."""
    refunds: dict[str, Decimal] = {}
    left: list[tuple[date, str, str, Decimal, Decimal]] = []
    for row in _Records(snapshot, "Payments"):
        if row.text("Status") == "DELETED":
            continue
        field = next((f for f in ("Invoice", "CreditNote", *CREDIT_FIELDS) if row.get(f) is not None), None)
        if field is None:
            continue
        doc = None
        if field in CREDIT_FIELDS:
            credit = _credit(book, credits, row, field)
            if credit is None:
                left.append(_left_refund(book, accounts, row))
                continue
            sales, refund, currency, contact, number = (credit.sales, True, credit.currency, credit.contact,
                                                        credit.row.text("Reference"))
            party, record, kind = book.party_account("invoice" if sales else "bill"), credit.row, f"{field} Refund"
        else:
            doc, record = _paid(docs, row, field)
            if doc.status != "posted":
                continue
            sales, refund, currency, contact, number = (doc.sales, doc.doc_type in ("credit_note", "debit_note"),
                                                        doc.currency, doc.contact, doc.number)
            party, kind = book.party_account(doc.doc_type), "Credit Note Payment" if refund else "Payment"
        sign = (1 if sales else -1) * (-1 if refund else 1)
        amount = row.amount("Amount")
        bank = _code(accounts, row.child("Account"))
        foreign = book.is_foreign(currency)
        same = bank in book.accounts and book.accounts[bank].currency == currency
        clears = _clears(book, settling, doc and doc.key, ("Payments", row.index), record, amount, currency)
        # A bank account in another currency than the payment's moves by its base amount.
        lines = [GLLine(bank, sign * row.in_base(amount, currency, book.base), sign * amount if foreign and same else None,
                        number, currency=currency if same else book.base),
                 GLLine(party, -sign * clears, -sign * amount if foreign else None, number, currency=currency)]
        journal = _journal(book, f"J:Payments:{row.id('PaymentID')}", row.date("Date"),
                           f"{'Receivable' if sales else 'Payable'} {kind}", _with_gain(book, lines),
                           reference=row.text("Reference"),
                           invoice=number if doc else "", contact=contact, currency=currency)
        if doc is None:
            continue
        if refund:
            refunds[doc.key] = money_total((refunds.get(doc.key, ZERO), amount))
        else:
            journal.settles = {doc.key: amount}
    return refunds, left


def _check_contacts(book: Book, docs: dict[str, tuple[Document, _Row]], credits: dict[str, _Credit]) -> None:
    """Every customer's and supplier's balance, in each currency, equals Xero's own: what Xero
    says is still open on their invoices, bills, credit notes, overpayments and prepayments.
    The trial balance adjustment carries no contact, so a record Celerp does not read would
    otherwise move a contact's balance unseen; the read is refused naming the contact. A
    contact with overpayments or prepayments Xero would not share has no stated credit to
    check against, and is left to the trial balance."""
    stated: dict[tuple[str, bool, str], Decimal] = defaultdict(lambda: ZERO)
    for doc, _ in docs.values():
        if doc.status == "posted":
            sign = (1 if doc.sales else -1) * (-1 if doc.doc_type in ("credit_note", "debit_note") else 1)
            stated[(doc.contact, doc.sales, doc.currency)] += sign * doc.amount_due
    for credit in credits.values():
        stated[(credit.contact, credit.sales, credit.currency)] -= (1 if credit.sales else -1) * credit.remaining
    receivable, payable = book.controlled("receivable"), book.controlled("payable")
    read: dict[tuple[str, bool, str], Decimal] = defaultdict(lambda: ZERO)
    unstated = set()
    for j in book.journals:
        # A bank record's source ends in the name of the record kind it is (Receivable Overpayment).
        if j.source.rsplit(" ", 1)[-1] in book.unreadable:
            unstated.add((j.contact, j.source.startswith("Receivable")))
        for ln in j.lines:
            contact = ln.contact or j.contact
            if contact and (ln.account in receivable or ln.account in payable):
                read[(contact, ln.account in receivable, j.currency)] += (
                    ln.foreign if book.is_foreign(j.currency) else ln.amount)
    for key in sorted(stated.keys() | read.keys()):
        contact, sales, currency = key
        if stated[key] != read[key] and (contact, sales) not in unstated:
            side = 1 if sales else -1
            raise ScanError(t(CONTACT_BALANCE, contact=contact, currency=currency, xero=side * stated[key],
                              read=side * read[key]))


def _bank_journals(book: Book, snapshot: dict, accounts: dict[str, str], taxes: dict[str, str],
                   contacts: dict[str, str]) -> list[tuple[date, str, Decimal]]:
    """Money received and spent, overpayments and prepayments included: every line's net and
    tax at the record's rate, the bank line their sum. A transfer half is counted, not posted.
    Returns what the transfer halves move on each bank account kept in another currency than
    the books', dated, in that currency: the adjustment that carries them states it (_adjust).
    A half in a currency other than its bank account's is refused, since that amount is all the
    adjustment would have."""
    parties = book.controlled("receivable", "payable")
    moves: list[tuple[date, str, Decimal]] = []
    for row in _Records(snapshot, "BankTransactions"):
        kind = row.enum("Type", BANK_SOURCES.keys() | TRANSFERS)
        if row.text("Status") != "AUTHORISED":
            continue
        bank = _code(accounts, row.child("BankAccount"))
        currency = row.text("CurrencyCode").upper() or book.base
        if kind in TRANSFERS:
            book.skipped[TRANSFER] += 1
            kept = _kept_in(book, bank)
            if kept and currency != kept:
                raise row.fail("CurrencyCode")
            if kept:
                moves.append((row.date("Date"), bank, (1 if kind.startswith("RECEIVE") else -1) * row.amount("Total")))
            continue
        foreign = book.is_foreign(currency)
        sign = 1 if kind.startswith("RECEIVE") else -1
        inclusive = row.text("LineAmountTypes") == "Inclusive"
        lines, stated = [], ZERO
        for ln in row.children("LineItems"):
            tax = ln.amount("TaxAmount", optional=True)
            net = ln.amount("LineAmount") - (tax if inclusive else ZERO)
            stated = money_total((stated, net, tax))
            code = ln.text("AccountCode")
            tracking = {tr.text("Name"): tr.text("Option") for tr in ln.children("Tracking")
                        if tr.text("Name") and tr.text("Option")}
            book.tracking |= set(tracking)
            lines.append(GLLine(code, -sign * row.in_base(net, currency, book.base),
                                -sign * net if foreign and code in parties else None, ln.text("Description"), tracking,
                                currency=currency))
            if tax:
                tax_type = ln.text("TaxType")
                lines.append(GLLine(book.tax_account_for(taxes.get(tax_type, tax_type)) or "",
                                    -sign * row.in_base(tax, currency, book.base), None, ln.text("Description"), tracking,
                                    currency=currency))
        total, reference = row.amount("Total"), row.text("Reference")
        if stated != total:
            raise ScanError(t(TOTAL, resource="BankTransactions", number=reference or row.id("BankTransactionID")))
        same = bank in book.accounts and book.accounts[bank].currency == currency
        lines.append(GLLine(bank, -money_total(ln.amount for ln in lines), sign * total if foreign and same else None,
                            reference, currency=currency if same else book.base))
        _journal(book, f"J:BankTransactions:{row.id('BankTransactionID')}", row.date("Date"), BANK_SOURCES[kind],
                 lines, reference=reference, contact=_contact(book, contacts, row) if row.get("Contact") else "",
                 currency=currency)
    return moves


def _kept_in(book: Book, code: str) -> str | None:
    """The currency a bank account is kept in, when it is not the books'."""
    account = book.accounts.get(code)
    currency = account and account.control == "bank" and (account.currency or "").upper()
    return currency if book.is_foreign(currency) else None


def _manual_journals(book: Book, snapshot: dict, accounts: dict[str, str]) -> None:
    """Each posted manual journal, in the base currency, debits positive."""
    for row in _Records(snapshot, "ManualJournals"):
        if row.text("Status") != "POSTED":
            continue
        lines = []
        for ln in row.children("JournalLines"):
            tracking = {tr.text("Name"): tr.text("Option") for tr in ln.children("Tracking")
                        if tr.text("Name") and tr.text("Option")}
            book.tracking |= set(tracking)
            lines.append(GLLine(ln.text("AccountCode") or _code(accounts, ln), ln.amount("LineAmount"), None,
                                ln.text("Description"), tracking, currency=book.base))
        if money_total(ln.amount for ln in lines):
            raise row.fail("JournalLines")
        _journal(book, f"J:ManualJournals:{row.id('ManualJournalID')}", row.date("Date"), "Manual Journal", lines,
                 reference=row.text("Narration"))


def _check_accounts(book: Book) -> None:
    """Every journal line names an account in the chart."""
    missing = sorted({ln.account for j in book.journals for ln in j.lines if ln.account not in book.accounts})
    if missing:
        raise ScanError(t(ACCOUNT_MISSING, accounts=", ".join(c or "?" for c in missing)))


def year_end(organisation: dict, fiscal_year_start) -> tuple[tuple[int, int], int | None]:
    """The financial year end (month, day) a Xero read groups its trial balances by, and the start
    month it was taken from when Xero gave none. Xero's FinancialYearEndMonth and FinancialYearEndDay
    win when valid; otherwise the year ends on the last day of the month before *fiscal_year_start*,
    the company's setting (January when unset). A day past the month's end means its last day."""
    month, day = organisation.get("FinancialYearEndMonth"), organisation.get("FinancialYearEndDay")
    if type(month) is int and type(day) is int and 1 <= month <= 12 and 1 <= day <= 31:
        return (month, day), None
    start = fiscal_year_start_month(fiscal_year_start)
    return ((start - 2) % 12 + 1, 31), start


def _report_date(text: str) -> date | None:
    """A report's date as Xero writes it ("31 December 2024"), or None."""
    day, month, year = (text.split(" ") + ["", "", ""])[:3]
    try:
        return date(int(year), MONTHS.index(month) + 1, int(day))
    except ValueError:
        return None


def _activity(snapshot: dict) -> date | None:
    """The first day the records have activity: a record dated then in a status that moves a
    balance. Records Xero would not share may have activity any day (date.min)."""
    if unreadable(snapshot):
        return date.min
    from celerp.connectors.xero import xero_when
    days = [when.date() for resource in PAGED for page in snapshot["pages"].get(resource, [])
            for row in collection(resource, page.get("body")) or [] if isinstance(row, dict)
            and row.get("Status") not in NO_ACTIVITY and isinstance(row.get("Date"), str)
            and (when := xero_when(row["Date"]))]
    return min(days, default=None)


def _report_balances(read: _Row, on: date, accounts: dict[str, str], book: Book,
                     missing: dict[str, str]) -> dict[str, Decimal]:
    """The year to date balance of each account one trial balance read lists. The read holds one
    Trial Balance report, dated the day it was asked for, its header first; where it gives a
    total row, the rows add up to it, so no row was left out. Any other shape is refused naming
    the field."""
    if collection(TRIAL_BALANCE, read.get("body")) is None:
        raise read.fail(_body_key(TRIAL_BALANCE))
    reports = read.child("body").children("Reports")
    if len(reports) != 1:
        raise read.fail("Reports")
    report = reports[0]
    if report.text("ReportID") != "TrialBalance":
        raise report.fail("ReportID")
    if _report_date(report.text("ReportDate")) != on:
        raise report.fail("ReportDate")
    sections = report.children("Rows")
    if not sections or sections[0].text("RowType") != "Header" or len(sections[0].children("Cells")) < 5:
        raise report.fail("Rows")
    balances: dict[str, Decimal] = {}
    listed, totals = [ZERO, ZERO], None
    for section in sections[1:]:
        for cells_row in section.children("Rows"):
            kind = cells_row.text("RowType")
            if kind not in ("Row", "SummaryRow"):
                continue
            cells = cells_row.children("Cells")
            if len(cells) < 5:
                raise cells_row.fail("Cells")
            label = cells[0].text("Value")
            debit, credit = (money(c.text("Value"), label) for c in cells[3:5])
            if kind == "SummaryRow":
                if totals is not None:
                    raise cells_row.fail("RowType")
                totals = [debit, credit]
                continue
            listed = [money_total((listed[0], debit)), money_total((listed[1], credit))]
            account_id = next((a.text("Value") for a in cells[0].children("Attributes")
                               if a.text("Id") == "account"), "")
            found = _CODE.search(label)
            code = accounts.get(account_id) or (found.group(1) if found else label)
            if code not in book.accounts:
                missing[code] = label
                continue
            balances[code] = money_total((balances.get(code, ZERO), money_net(debit, credit)))
    if totals is not None and totals != listed:
        raise report.fail("Rows")
    return balances


def _trial_balances(book: Book, snapshot: dict, accounts: dict[str, str], organisation: _Row) -> None:
    """One trial balance at each financial year end, at the read's date and at the latest
    record's date: profit and loss for the financial year so far (the organisation's year
    end sets which year a date falls in, else the company's fiscal year start the read used),
    earlier years' profit carried in retained earnings. Each balance is evidence the records are
    checked against: a snapshot without one at or after the latest record, or at a financial year
    end the records span, is refused naming the day. A report listing no account is a zero only
    where the records have no activity up to its day; otherwise it is no evidence of that day's
    balances, kept in book.unevidenced with every later year's day that carries its profit
    (steps.roll_up_trial_balances): each fails the verification until the person accepts the
    history as incomplete."""
    pages = snapshot["pages"][TRIAL_BALANCE]
    ends, assumed = year_end(organisation.row, snapshot.get("fiscal_year_start"))
    book.year_start_assumed = assumed
    years: dict[int, dict[date, dict[str, Decimal]]] = defaultdict(dict)
    missing: dict[str, str] = {}
    for index, page in enumerate(pages, 1):
        read = _Row(TRIAL_BALANCE, index, page if isinstance(page, dict) else {})
        on = _Row(read.resource, index, read.child("params").row).date("date")
        years[on.year + ((on.month, on.day) > ends)][on] = _report_balances(read, on, accounts, book, missing)
    held = sorted(on for year in years.values() for on in year)
    dated = [j.date for j in book.journals]
    if dated:
        if held[-1] < max(dated):
            raise ScanError(t(BALANCES, date=max(dated).isoformat()))
        for on in year_ends(ends, min(dated), held[-1]):
            if on not in held:
                raise ScanError(t(BALANCES, date=on.isoformat()))
    if missing:
        listed = ", ".join(f"{code} {name}".strip() for code, name in sorted(missing.items()))
        raise ScanError(t(ACCOUNT_MISSING, accounts=listed))
    first = min([*dated, *filter(None, [_activity(snapshot)])], default=None)
    book.unevidenced = sorted(on for year in years.values() for on, balances in year.items()
                              if not balances and first is not None and first <= on)
    steps.roll_up_trial_balances(book, list(years.values()))


def _adjust(book: Book, gains: frozenset[str], left: list[tuple[date, str, str, Decimal, Decimal]],
            moves: list[tuple[date, str, Decimal]]) -> None:
    """At each trial balance date, one journal brings every account of the rebuilt ledger to
    Xero's balance: a line per account that differs, never one plug. Both sides balance, so
    the journal does. Xero's report lists only the accounts with a balance, so one that leaves
    out an account the ledger carries a balance in (steps.stated_balances, book.unstated) gets
    no journal that day: any adjustment then would move that account or plug another, so every
    difference of the day stays in the verification for the person to review. So does a day
    whose report is no evidence (book.unevidenced). A day whose currency gains lines no record
    explains (book.unexplained) gets only the journal _check_controls allows it, what the records
    explain: the refunds left to the trial balance and a revaluation of the customers' and
    suppliers' balances. Every other difference of that day is held for review: a trial balance
    is cumulative, so every later one still carries what is held, and each later day is judged
    and adjusted on what it adds to that, never on it again. *gains* are the currency gains
    accounts and *left* what the refunds left to the trial balance move (_left_refund). A line on
    a bank account kept in another currency states what the transfer halves it carries (*moves*,
    _bank_journals) and the refunds left there move it by in that currency: the rest of its amount
    is the account's revaluation. What is not yet adjusted there stays for its next line."""
    left, moves = sorted(left), sorted(moves)
    held: dict[str, Decimal] = defaultdict(lambda: ZERO)
    unadjusted: dict[str, Decimal] = defaultdict(lambda: ZERO)
    for index, (on, stated, running) in enumerate(steps.held_trial_balances(book), 1):
        if on in book.unstated or on in book.unevidenced:
            continue
        explained: dict[str, Decimal] = defaultdict(lambda: ZERO)
        while left and left[0][0] <= on:
            _, party, bank, amount, own = left.pop(0)
            explained[party] += amount
            explained[bank] -= amount
            if _kept_in(book, bank):
                unadjusted[bank] += own
        while moves and moves[0][0] <= on:
            _, bank, amount = moves.pop(0)
            unadjusted[bank] += amount
        lines = [GLLine(code, stated[code] - running[code] - held[code], None, ADJUSTMENT, currency=book.base)
                 for code in sorted(stated) if stated[code] - running[code] != held[code]]
        if not lines:
            continue
        if money_total(ln.amount for ln in lines):
            raise ScanError(t(FIELD, resource=TRIAL_BALANCE, index=index, field="Rows"))
        unexplained, adjusted = _check_controls(book, on, stated, running, lines, gains, explained)
        if unexplained:
            book.unexplained[on] = unexplained
            for ln, sign in [(ln, 1) for ln in lines] + [(ln, -1) for ln in adjusted]:
                held[ln.account] = money_total((held[ln.account], sign * ln.amount))
        for ln in adjusted:
            running[ln.account] = money_total((running[ln.account], ln.amount))
            if kept := _kept_in(book, ln.account):
                ln.foreign, ln.currency = unadjusted.pop(ln.account, ZERO), kept
        if adjusted:
            _journal(book, f"J:adjust:{on.isoformat()}", on, ADJUSTMENT, adjusted, reference=ADJUSTMENT)


def _check_controls(book: Book, on: date, stated: dict[str, Decimal], running: dict[str, Decimal],
                    lines: list[GLLine], gains: frozenset[str],
                    explained: dict[str, Decimal]) -> tuple[dict[str, Decimal], list[GLLine]]:
    """Every customer's and supplier's balance ties to Xero's (_check_contacts) and the adjustment
    carries no contact, so what it moves on a receivable or payable account is judged cause by
    cause, never as the account's net: each cause is an amount Xero keeps there but does not list,
    and has its own limit. The refunds of overpayments or prepayments Xero would not share move
    exactly *explained* there and its opposite on their bank accounts (_left_refund). A revaluation of foreign balances moves only the accounts
    that hold a foreign balance that day, against a currency gains account (*gains*), so on a day
    the gains accounts moved, those accounts move beyond the refunds by, in total, no more than
    the gains accounts that moved the other way carry against them: Xero keeps unrealised gains
    apart from realised ones, so a gains account that moved the same way, a realised loss beside
    a revaluation gain, neither carries the revaluation nor cancels the one that does. On any other day they do not move at all, and an account
    with no foreign balance never does. No bank account takes part: a bank account is revalued
    against an account of its own, and a record the read missed moves one too. An account that
    moved beyond its causes holds such a record, one added or changed in Xero while the list was
    read: the read is refused naming the account and what the records read come to there, so no
    customer or supplier is left owing less than Xero says, unseen. Gains lines left over once
    the accounts' movement is taken from them name no account to refuse: a gain Xero booked
    elsewhere, or a missed record that a revaluation hides, and the records cannot tell which.
    Returns what is left over, by gains account, for the person to review (book.unexplained),
    and the lines the day's journal carries: every line of *lines* when nothing is left over,
    else the refunds' own lines, and the accounts' movement beyond the refunds against the gains
    lines that carry it, taken from the gains accounts in order of code. With two accounts holding foreign balances
    or two gains accounts, the total is tied and the split between them is not: that needs the
    day's rate, which Xero does not state."""
    moved: dict[str, Decimal] = defaultdict(lambda: ZERO)
    for ln in lines:
        moved[ln.account] += ln.amount
    for account, amount in explained.items():
        moved[account] -= amount
    control = book.controlled("receivable", "payable")
    foreign = {a for a in control if _holds_foreign(book, a, on)} if any(moved[a] for a in gains) else set()
    revalued = money_total(moved[a] for a in foreign)
    left = money_total((revalued, *(moved[a] for a in gains))) if foreign else ZERO
    short = money_total((revalued, *(moved[a] for a in gains if moved[a] * revalued < 0)))
    payable = book.controlled("payable")
    for account in sorted(control, key=lambda a: (a in foreign, a)):
        if moved[account] and (account not in foreign or short * revalued > 0):
            side = -1 if account in payable else 1
            raise ScanError(t(CONTROL_BALANCE, date=on.isoformat(), account=book.accounts[account].label,
                              xero=side * stated[account], read=side * running[account]))
    if not left:
        return {}, lines
    carried: dict[str, Decimal] = defaultdict(lambda: ZERO, explained)
    for account in foreign:
        carried[account] = money_total((carried[account], moved[account]))
    unexplained = {}
    for account in sorted(gains):
        carries = moved[account] if moved[account] * revalued < 0 else ZERO
        carries = max(carries, -revalued) if revalued > 0 else min(carries, -revalued)
        carried[account] = money_total((carried[account], carries))
        revalued = money_total((revalued, carries))
        if moved[account] != carries:
            unexplained[account] = moved[account] - carries
    return unexplained, [GLLine(account, amount, None, ADJUSTMENT, currency=book.base)
                         for account, amount in sorted(carried.items())
                         if amount]


def _holds_foreign(book: Book, account: str, on: date) -> bool:
    """Whether the records read leave *account* a balance in a foreign currency on *on*."""
    held: dict[str, Decimal] = defaultdict(lambda: ZERO)
    for j in book.journals:
        if j.date <= on and book.is_foreign(j.currency):
            for ln in j.lines:
                if ln.account == account:
                    held[j.currency] += ln.foreign or ZERO
    return any(held.values())


def _aged(book: Book) -> None:
    """What each customer and supplier owes as at the last journal: their lines on the
    receivable and payable accounts, posted at each record's own rate (debit positive, as the
    ledger carries them)."""
    if not book.journals:
        return
    on = book.journals[-1].date
    owed: dict[str, dict[str, Decimal]] = {"receivable": defaultdict(lambda: ZERO),
                                           "payable": defaultdict(lambda: ZERO)}
    receivable, payable = book.controlled("receivable"), book.controlled("payable")
    for j in book.journals:
        for ln in j.lines:
            contact = ln.contact or j.contact
            side = "receivable" if ln.account in receivable else "payable" if ln.account in payable else ""
            if contact and side:
                owed[side][contact] += ln.amount
    for side, values in owed.items():
        book.aged[side] = (on, dict(values))


def read_xero(artifacts: ArtifactSet) -> Book:
    snapshot = _load(artifacts)
    if snapshot is None:
        raise ScanError(t(SNAPSHOT))
    _check_pages(snapshot)
    book = Book(SOURCE_SYSTEM, unreadable=[RECORD_NAMES.get(r, r) for r in unreadable(snapshot)],
                unstated_balance=None)
    organisation = next(iter(_Records(snapshot, "Organisation")), None)
    if organisation is None:
        raise ScanError(t(FIELD, resource="Organisation", index=1, field="Organisations"))
    book.company_name = organisation.text("Name")
    book.base = organisation.id("BaseCurrency").upper()
    accounts = _accounts(book, snapshot)
    taxes = _tax_rates(book, snapshot)
    for code in book.tax_codes.values():  # Xero names no account per rate: tax posts to the tax control account
        if code.rate:
            code.account = book.tax_account
            if code.account is None:
                raise ScanError(t(steps.SOURCE_TAX_ACCOUNT, tax=code.name))
    contacts = _contacts(book, snapshot)
    _items(book, snapshot)
    docs = _documents(book, snapshot, contacts, taxes)
    posted = _document_journals(book, docs)
    credits = _credits(book, snapshot, contacts)
    allocations = _credit_allocations(book, docs, credits)
    settling = _settling(book, snapshot, docs, posted, allocations)
    refunds, left = _payment_journals(book, snapshot, accounts, docs, credits, settling)
    _allocations(book, docs, refunds)
    _allocation_journals(book, allocations, settling)
    moves = _bank_journals(book, snapshot, accounts, taxes, contacts)
    _manual_journals(book, snapshot, accounts)
    _check_contacts(book, docs, credits)
    _check_accounts(book)
    _trial_balances(book, snapshot, accounts, organisation)
    _adjust(book, frozenset(accounts[row.id("AccountID")] for row in _Records(snapshot, "Accounts")
                            if row.text("SystemAccount") in CURRENCY_GAINS), left, moves)
    book.journals.sort(key=lambda j: j.date)
    for number, journal in enumerate(book.journals, 1):
        journal.number = str(number)
    _aged(book)
    steps.roles_from_ledger(book)
    book.object_counts.update({"Account": len(book.accounts), "Contact": len(book.contacts), "Item": len(book.items),
                               "Invoice or bill": len(book.documents) + book.skipped[DELETED],
                               "Journal": len(book.journals),
                               **{name: len(_Records(snapshot, resource).rows) for resource, name in RECORD_NAMES.items()
                                  if name not in book.unreadable}})
    return book


def _is_snapshot(artifact: Artifact) -> bool:
    """Whether the file starts as a Xero snapshot (HEAD), judged from its first bytes."""
    try:
        with open(artifact.path, "rb") as file:
            return HEAD.match(file.read(HEAD_BYTES)) is not None
    except OSError:
        return False


def matches(artifacts: ArtifactSet) -> bool:
    """Whether the upload is one Xero snapshot, by its leading bytes: a file from any other source
    is answered no whatever its size, and a snapshot's limits apply when it is read."""
    return len(artifacts) == 1 and _is_snapshot(artifacts[0])
