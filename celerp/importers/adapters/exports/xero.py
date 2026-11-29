# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Read a Xero snapshot into a `Book`.

The snapshot is the one file Celerp writes when it has read an organisation through
the Xero relay: the organisation, chart of accounts, tax rates, contacts, items,
invoices, bills and credit notes, payments, manual journals, the journal list (the
ledger) and a trial balance at each financial year end. Every read is stored with its
parameters and body, as Xero gave it. Every field is checked as it is read; a field
that is missing or of the wrong type refuses the file naming the resource and the
record's position.
"""

from __future__ import annotations

import json
import math
import re
from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal, InvalidOperation

from celerp.connectors.xero import xero_when
from celerp.importers.adapters.base import ArtifactSet, ScanError, single
from celerp.importers.adapters.exports import steps
from celerp.importers.adapters.exports.book import (
    PARTY_SIGN, ZERO, Account, Book, Contact, DocLine, Document, GLJournal, GLLine, Item, TaxCode, one_tax,
)
from celerp.importers.adapters.exports.files import money
from celerp.services.money import round_money
from ui.i18n import t

SOURCE_SYSTEM = "xero"

SOURCE_NAME = "Xero"

KIND = "xero-snapshot"
SNAPSHOT = "migration.err_xero_snapshot_unreadable"
FIELD = "migration.err_xero_snapshot_field"
PAGES = "migration.err_xero_snapshot_pages"
TOTAL = "migration.err_xero_snapshot_total"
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
DOCUMENT_TYPES = {"ACCREC": "invoice", "ACCPAY": "bill", "ACCRECCREDIT": "credit_note", "ACCPAYCREDIT": "debit_note"}
DOCUMENT_STATUS = {"AUTHORISED": "posted", "PAID": "posted", "VOIDED": "void", "DRAFT": "draft",
                   "SUBMITTED": "draft", "DELETED": None}
# Xero's journal source type -> the name Xero shows for it; the kind is its lower case.
SOURCE_TYPES = {
    "ACCREC": "Receivable Invoice", "ACCRECCREDIT": "Receivable Credit Note", "ACCPAY": "Payable Invoice",
    "ACCPAYCREDIT": "Payable Credit Note", "ACCRECPAYMENT": "Receivable Payment", "ACCPAYPAYMENT": "Payable Payment",
    "ARCREDITPAYMENT": "Receivable Credit Note Payment", "APCREDITPAYMENT": "Payable Credit Note Payment",
    "AROVERPAYMENT": "Receivable Overpayment", "APOVERPAYMENT": "Payable Overpayment",
    "AROVERPAYMENTPAYMENT": "Receivable Overpayment Payment", "APOVERPAYMENTPAYMENT": "Payable Overpayment Payment",
    "ARPREPAYMENT": "Receivable Prepayment", "APPREPAYMENT": "Payable Prepayment",
    "ARPREPAYMENTPAYMENT": "Receivable Prepayment Payment", "APPREPAYMENTPAYMENT": "Payable Prepayment Payment",
    "CASHREC": "Receive Money", "CASHPAID": "Spend Money", "TRANSFER": "Bank Transfer",
    "EXPCLAIM": "Expense Claim", "EXPPAYMENT": "Expense Claim Payment", "MANJOURNAL": "Manual Journal",
    "PAYSLIP": "Payslip", "WAGEPAYABLE": "Wage Payable", "INTEGRATEDPAYROLLPE": "Payroll Expense",
    "INTEGRATEDPAYROLLPT": "Payroll Payment", "INTEGRATEDPAYROLLEPT": "Payroll Employee Payment",
    "INTEGRATEDPAYROLLT": "Payroll Tax Payment", "EXTERNALSPENDMONEY": "External Spend Money",
    "INTEGRATEDPAYROLLRP": "Payroll Remittance Payment", "INTEGRATEDPAYROLLDC": "Payroll Deduction",
    "FIXEDASSET": "Fixed Asset", "CREDITNOTE": "Credit Note",
}
DOCUMENT_SOURCES = frozenset({"ACCREC", "ACCRECCREDIT", "ACCPAY", "ACCPAYCREDIT"})
PAYMENT_SOURCES = frozenset({"ACCRECPAYMENT", "ACCPAYPAYMENT"})
_CODE = re.compile(r"\(([^()]*)\)\s*$")


class _Records:
    """One resource's records across its stored reads, each read by a typed accessor that refuses
    a missing or mistyped field naming the resource and the record's 1-based position."""

    def __init__(self, snapshot: dict, resource: str, body_key: str | None = None) -> None:
        self.resource = resource
        key = body_key or resource
        self.rows: list[dict] = []
        for page in snapshot["pages"].get(resource, []):
            body = page.get("body") if isinstance(page, dict) else None
            rows = body.get(key, []) if isinstance(body, dict) else None
            if not isinstance(rows, list):
                raise ScanError(t(FIELD, resource=resource, index=len(self.rows) + 1, field=key))
            self.rows += rows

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
            return money(format(Decimal(repr(value)), "f"))
        except (ScanError, InvalidOperation) as exc:
            raise self.fail(field) from exc

    def date(self, field: str, *, optional: bool = False) -> date | None:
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


def _load(artifacts: ArtifactSet) -> dict | None:
    """The snapshot's content, or None when the file is not a Xero snapshot."""
    artifact = single(artifacts, SNAPSHOT)
    try:
        data = json.loads(artifact.path.read_bytes(), parse_constant=lambda c: None)
    except (ValueError, OSError, RecursionError):
        return None
    if not isinstance(data, dict) or data.get("kind") != KIND or not isinstance(data.get("pages"), dict) \
            or not isinstance(data.get("progress"), dict):
        return None
    return data


def _check_pages(snapshot: dict) -> None:
    """Every resource the fetch read is stored, one page per read its progress counted."""
    for resource, reads in snapshot["progress"].items():
        stored = snapshot["pages"].get(resource)
        if not isinstance(stored, list) or isinstance(reads, bool) or len(stored) != reads:
            raise ScanError(t(PAGES, resource=resource))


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
    """Contacts; returns the name by ContactID."""
    names = {}
    for row in _Records(snapshot, "Contacts"):
        name = row.text("Name") or row.id("ContactID")
        contact = Contact(name, email=row.text("EmailAddress") or None, tax_id=row.text("TaxNumber") or None,
                          currency=row.text("DefaultCurrency").upper() or None)
        if row.get("IsCustomer") is True:
            contact.roles.add("customer")
        if row.get("IsSupplier") is True:
            contact.roles.add("supplier")
        book.contacts[name] = contact
        names[row.id("ContactID")] = name
    return names


def _items(book: Book, snapshot: dict) -> None:
    for row in _Records(snapshot, "Items"):
        code = row.text("Code") or row.id("ItemID")
        sales = row.child("SalesDetails") if row.get("SalesDetails") is not None else None
        price = sales.amount("UnitPrice") if sales is not None and sales.get("UnitPrice") is not None else None
        book.items[code] = Item(code, row.text("Name") or code, row.text("Description") or None, price)


def _contact(book: Book, contacts: dict[str, str], row: _Row) -> str:
    ref = row.child("Contact")
    name = contacts.get(ref.text("ContactID")) or ref.text("Name") or ref.id("ContactID")
    if name not in book.contacts:
        book.contacts[name] = Contact(name, listed=False)
    return name


def _documents(book: Book, snapshot: dict, contacts: dict[str, str],
               taxes: dict[str, str]) -> tuple[dict[str, Document], dict[str, Decimal]]:
    """Invoices, bills and credit notes; returns each carried document by its Xero id and the
    rate Xero states on each (foreign units per base unit) by key. A number two contacts share
    keys each by its contact."""
    rows = []
    for resource, id_field, number_field in (("Invoices", "InvoiceID", "InvoiceNumber"),
                                             ("CreditNotes", "CreditNoteID", "CreditNoteNumber")):
        for row in _Records(snapshot, resource):
            doc_type = DOCUMENT_TYPES[row.enum("Type", DOCUMENT_TYPES)]
            status = DOCUMENT_STATUS[row.enum("Status", DOCUMENT_STATUS)]
            rows.append((row, row.id(id_field), row.text(number_field), doc_type, status,
                         _contact(book, contacts, row), resource))
    numbers = Counter((doc_type in ("invoice", "credit_note"), number) for _, _, number, doc_type, _, _, _ in rows)
    by_id: dict[str, Document] = {}
    rates: dict[str, Decimal] = {}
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
        if sum((ln.net + ln.tax for ln in lines), ZERO) != total:
            raise ScanError(t(TOTAL, resource=resource, number=number))
        if resource == "CreditNotes":
            due = row.amount("RemainingCredit", optional=True)
        else:
            due = row.amount("AmountDue")
        key = f"{'S' if sales else 'P'}:{number}" + (f"|{contact}" if numbers[(sales, number)] > 1 else "")
        doc = Document(
            key=key, number=number, doc_type=doc_type, source_type=row.text("Type"), contact=contact,
            reference=row.text("Reference"), date=row.date("Date"), due=row.date("DueDate", optional=True),
            currency=row.text("CurrencyCode").upper() or book.base, status=status, lines=lines, total=total,
            tax_total=row.amount("TotalTax", optional=True), paid=total - due, amount_due=due, file=resource)
        book.documents[key] = doc
        book.contact(contact).roles.add("customer" if sales else "supplier")
        by_id[xero_id] = doc
        rates[key] = row.amount("CurrencyRate", optional=True)
    return by_id, rates


def _payments(snapshot: dict, docs: dict[str, Document]) -> dict[str, tuple[Document, Decimal]]:
    """The invoice or bill each payment settles and the amount, in the document's currency, by PaymentID."""
    out = {}
    for row in _Records(snapshot, "Payments"):
        payment_id, amount = row.id("PaymentID"), row.amount("Amount")
        invoice = row.child("Invoice") if row.get("Invoice") is not None else None
        doc = docs.get(invoice.id("InvoiceID")) if invoice is not None else None
        if doc is not None and row.text("Status") != "DELETED":
            out[payment_id] = doc, amount
    return out


def _journals(book: Book, snapshot: dict, accounts: dict[str, str], docs: dict[str, Document],
              payments: dict[str, tuple[Document, Decimal]]) -> None:
    """The journal list is the ledger. Xero states its lines in the base currency only, so a
    foreign document's or payment's own amount is set on its customer or supplier line (and on
    the bank line of an account kept in that currency) from the document or payment."""
    missing: dict[str, str] = {}
    parties = book.controlled("receivable", "payable")
    for row in _Records(snapshot, "Journals"):
        number = str(row.amount("JournalNumber"))
        source_type = row.enum("SourceType", SOURCE_TYPES)
        source = SOURCE_TYPES[source_type]
        source_id = row.text("SourceID")
        doc = docs.get(source_id) if source_type in DOCUMENT_SOURCES else None
        paid = payments.get(source_id) if source_type in PAYMENT_SOURCES else None
        linked = doc or (paid[0] if paid else None)
        lines = []
        for ln in row.children("JournalLines"):
            code = accounts.get(ln.text("AccountID")) or ln.text("AccountCode")
            if code not in book.accounts:
                missing[code] = ln.text("AccountName")
            base = ln.amount("NetAmount")
            tracking = {tr.text("Name"): tr.text("Option") for tr in ln.children("TrackingCategories")
                        if tr.text("Name") and tr.text("Option")}
            book.tracking |= set(tracking)
            foreign = None
            if linked is not None and book.is_foreign(linked.currency) and base:
                stated = linked.total if doc else paid[1]
                bank = code in book.accounts and book.accounts[code].currency == linked.currency
                if code in parties or (paid and bank):
                    foreign = stated if base > 0 else -stated
            if base:
                lines.append(GLLine(code, base, foreign, ln.text("Description"), tracking))
        journal = GLJournal(f"J:{number}", number, row.date("JournalDate"), source, source.lower(),
                            row.text("Reference"), linked.number if linked else "",
                            linked.contact if linked else "", linked.currency if linked else book.base, lines)
        if doc is not None:
            journal.document = doc.key
        if paid is not None:
            journal.settles = {paid[0].key: paid[1]}
        book.journals.append(journal)
    if missing:
        listed = ", ".join(f"{code} {name}".strip() for code, name in sorted(missing.items()))
        raise ScanError(t("migration.err_export_account_missing", accounts=listed))
    book.journals.sort(key=lambda j: (j.date, int(j.number) if j.number.isdigit() else 0, j.number))


def _trial_balances(book: Book, snapshot: dict, accounts: dict[str, str]) -> None:
    """One trial balance at each financial year end: profit and loss for the year so far,
    earlier years' profit carried in retained earnings."""
    years = []
    missing: dict[str, str] = {}
    for index, page in enumerate(snapshot["pages"].get("Reports/TrialBalance", []), 1):
        read = _Row("Reports/TrialBalance", index, page if isinstance(page, dict) else {})
        on = _Row(read.resource, index, read.child("params").row).date("date")
        balances: dict[str, Decimal] = {}
        for report in read.child("body").children("Reports"):
            for section in report.children("Rows"):
                for cells_row in section.children("Rows"):
                    if cells_row.text("RowType") != "Row":
                        continue
                    cells = cells_row.children("Cells")
                    if len(cells) < 5:
                        raise cells_row.fail("Cells")
                    account_id = next((a.text("Value") for a in cells[0].children("Attributes")
                                       if a.text("Id") == "account"), "")
                    label = cells[0].text("Value")
                    found = _CODE.search(label)
                    code = accounts.get(account_id) or (found.group(1) if found else label)
                    if code not in book.accounts:
                        missing[code] = label
                        continue
                    debit, credit = (money(c.text("Value"), label) for c in cells[3:5])
                    balances[code] = balances.get(code, ZERO) + debit - credit
        years.append({on: balances})
    if missing:
        listed = ", ".join(f"{code} {name}".strip() for code, name in sorted(missing.items()))
        raise ScanError(t("migration.err_export_account_missing", accounts=listed))
    steps.roll_up_trial_balances(book, years)


def _aged(book: Book, rates: dict[str, Decimal]) -> None:
    """What each customer and supplier owes as at the last journal, from the open documents at
    the rate Xero states on each, each document's base amount rounded to the base currency."""
    if not book.journals:
        return
    on = book.journals[-1].date
    owed: dict[str, dict[str, Decimal]] = {"receivable": defaultdict(lambda: ZERO),
                                           "payable": defaultdict(lambda: ZERO)}
    for doc in book.documents.values():
        if doc.status != "posted" or not doc.amount_due:
            continue
        rate = rates[doc.key] if book.is_foreign(doc.currency) else Decimal(1)
        base = round_money(doc.amount_due / rate, book.base) if rate else doc.amount_due
        side = "receivable" if doc.sales else "payable"
        owed[side][doc.contact] += PARTY_SIGN[doc.doc_type] * base
    for side, values in owed.items():
        book.aged[side] = (on, dict(values))


def read_xero(artifacts: ArtifactSet) -> Book:
    snapshot = _load(artifacts)
    if snapshot is None:
        raise ScanError(t(SNAPSHOT))
    _check_pages(snapshot)
    book = Book(SOURCE_SYSTEM)
    organisation = next(iter(_Records(snapshot, "Organisation", "Organisations")), None)
    if organisation is None:
        raise ScanError(t(FIELD, resource="Organisation", index=1, field="Organisations"))
    book.company_name = organisation.text("Name")
    book.base = organisation.id("BaseCurrency").upper()
    accounts = _accounts(book, snapshot)
    taxes = _tax_rates(book, snapshot)
    contacts = _contacts(book, snapshot)
    _items(book, snapshot)
    docs, rates = _documents(book, snapshot, contacts, taxes)
    _journals(book, snapshot, accounts, docs, _payments(snapshot, docs))
    _trial_balances(book, snapshot, accounts)
    _aged(book, rates)
    steps.roles_from_ledger(book)
    for code in book.tax_codes.values():
        if code.rate:
            code.account = code.account or book.tax_account
            if code.account is None:
                raise ScanError(t("migration.err_export_tax_account", tax=code.name))
    book.object_counts.update({"Account": len(book.accounts), "Contact": len(book.contacts), "Item": len(book.items),
                               "Invoice or bill": len(book.documents) + book.skipped[DELETED],
                               "Journal": len(book.journals)})
    return book


def matches(artifacts: ArtifactSet) -> bool:
    """Whether the upload is one Xero snapshot."""
    return len(artifacts) == 1 and _load(artifacts) is not None
