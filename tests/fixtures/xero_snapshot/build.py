# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""A fictitious company's books, three financial years long, and the Xero snapshot a
fetch through the relay stores from them.

The books are kept here the way Xero keeps them: every invoice, bill, payment,
journal and transfer posts its own lines, foreign records at their own rate. `serve`
answers a read the way Xero's API does, paging included, and `snapshot` is the file
the fetch writes once every resource is read. Nothing here is random: the same call
gives the same bytes.
"""

from __future__ import annotations

import json
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

COMPANY = "Harbour Lane Supplies Ltd"
BASE = "GBP"
YEARS = (2023, 2024, 2025)
END = date(2025, 12, 31)
CENT = Decimal("0.01")
ZERO = Decimal(0)

# code, name, Xero type, tax code
CHART = [
    ("090", "Business Bank Account", "Bank", "No VAT"),
    ("091", "USD Account", "Bank", "No VAT"),
    ("092", "Savings Account", "Bank", "No VAT"),
    ("200", "Sales", "Revenue", "20% (VAT on Income)"),
    ("260", "Other Revenue", "Revenue", "20% (VAT on Income)"),
    ("270", "Interest Income", "Revenue", "No VAT"),
    ("310", "Cost of Goods Sold", "Direct Costs", "20% (VAT on Expenses)"),
    ("400", "Advertising", "Overhead", "20% (VAT on Expenses)"),
    ("404", "Bank Fees", "Overhead", "No VAT"),
    ("416", "Depreciation", "Depreciation", "No VAT"),
    ("429", "General Expenses", "Overhead", "20% (VAT on Expenses)"),
    ("430", "Entertainment", "Overhead", "No VAT"),
    ("469", "Rent", "Overhead", "20% (VAT on Expenses)"),
    ("477", "Wages and Salaries", "Overhead", "No VAT"),
    ("497", "Bank Revaluations", "Overhead", "No VAT"),
    ("498", "Loss on Disposal", "Overhead", "No VAT"),
    ("499", "Realised Currency Gains", "Overhead", "No VAT"),
    ("610", "Accounts Receivable", "Accounts Receivable", "No VAT"),
    ("620", "Prepayments", "Current Asset", "No VAT"),
    ("720", "Computer Equipment", "Fixed Asset", "20% (VAT on Capital Purchases)"),
    ("721", "Less Accumulated Depreciation on Computer Equipment", "Fixed Asset", "No VAT"),
    ("800", "Accounts Payable", "Accounts Payable", "No VAT"),
    ("820", "VAT", "VAT", "No VAT"),
    ("825", "Accruals", "Current Liability", "No VAT"),
    ("960", "Retained Earnings", "Retained Earnings", "No VAT"),
    ("970", "Owner A Funds Introduced", "Equity", "No VAT"),
]
PROFIT_AND_LOSS = {code for code, _, kind, _ in CHART
                   if kind in ("Revenue", "Direct Costs", "Overhead", "Depreciation", "Expense", "Other Income")}
TAXES = {"20% (VAT on Income)": Decimal(20), "20% (VAT on Expenses)": Decimal(20), "Zero Rated Income": ZERO,
         "No VAT": ZERO}

# name, currency, region, project
CUSTOMERS = [
    ("Abbott Joinery", BASE, "North", "Alpha"), ("Birch Interiors", BASE, "South", "Beta"),
    ("Coastal Builders", BASE, "North", "Alpha"), ("Dunmore Fittings", BASE, "South", "Alpha"),
    ("Elm Street Studio", BASE, "North", "Beta"), ("Fernside Homes", BASE, "South", "Beta"),
    ("Granary Works", BASE, "North", "Alpha"), ("Hollins Contractors", BASE, "South", "Alpha"),
    ("Ivy Lane Design", BASE, "North", "Beta"), ("Juniper Retail", BASE, "South", "Alpha"),
    ("Keystone Imports Inc", "USD", "North", "Beta"), ("Lakeshore Trading Co", "USD", "South", "Alpha"),
]
SUPPLIERS = [("Mill Timber Supply", "429"), ("Northgate Properties", "469"), ("Oakfield Print", "400"),
             ("Pinewood Hardware", "310"), ("Quayside Tech", "720"), ("Redbank Utilities", "429")]
BANK_CONTACT = "Harbourside Bank"
ITEMS = [("WID-01", "Oak shelf bracket", Decimal("12.50")), ("WID-02", "Brass hinge set", Decimal("8.40")),
         ("WID-03", "Cabinet handle", Decimal("4.75")), ("SRV-01", "Fitting service hour", Decimal("45.00")),
         ("SRV-02", "Design consultation", Decimal("80.00"))]
# USD per GBP, by month, as Xero states a rate.
RATES = {(y, m): Decimal("1.25") + Decimal("0.01") * ((y - 2023) * 12 + m) % Decimal("0.20")
         for y in YEARS for m in range(1, 13)}


def money(value) -> Decimal:
    return Decimal(value).quantize(CENT, rounding=ROUND_HALF_UP)


def to_base(foreign: Decimal, currency: str, on: date) -> Decimal:
    return foreign if currency == BASE else money(foreign / RATES[(on.year, on.month)])


@dataclass
class Line:
    item: str | None
    description: str
    quantity: Decimal
    unit: Decimal
    account: str
    tax_type: str
    region: str
    project: str

    @property
    def net(self) -> Decimal:
        return money(self.quantity * self.unit)

    @property
    def tax(self) -> Decimal:
        return money(self.net * TAXES[self.tax_type] / 100)


@dataclass
class Document:
    number: str
    kind: str                       # Sales invoice, Sales credit note, Bill, Bill credit note
    contact: str
    currency: str
    issued: date
    due: date
    lines: list[Line]
    status: str = "Awaiting Payment"
    reference: str = ""
    paid: Decimal = ZERO
    owed: Decimal = ZERO            # base: what the document put on receivables or payables, less what settled it

    @property
    def total(self) -> Decimal:
        return sum((ln.net + ln.tax for ln in self.lines), ZERO)

    @property
    def tax_total(self) -> Decimal:
        return sum((ln.tax for ln in self.lines), ZERO)

    @property
    def sales(self) -> bool:
        return self.kind.startswith("Sales")

    @property
    def credit(self) -> bool:
        return "credit" in self.kind


@dataclass
class Posting:
    account: str
    amount: Decimal                  # base, debit positive
    description: str = ""
    foreign: Decimal | None = None   # signed, in the record's currency
    region: str = ""
    project: str = ""


@dataclass
class Journal:
    number: int
    on: date
    source: str
    reference: str
    contact: str
    currency: str
    invoice: str
    postings: list[Posting] = field(default_factory=list)
    applied: dict[str, Decimal] = field(default_factory=dict)   # invoice -> amount, a payment applied to several
    credit: int = 0             # a refund: the number of the overpayment or prepayment journal it refunds


class Books:
    def __init__(self) -> None:
        self.documents: list[Document] = []
        self.journals: list[Journal] = []
        # (overpayment or prepayment journal number, document number, amount, date)
        self.allocations: list[tuple[int, str, Decimal, date]] = []

    def post(self, on: date, source: str, postings: list[Posting], *, reference: str = "", contact: str = "",
             currency: str = BASE, invoice: str = "", credit: int = 0) -> Journal:
        assert sum((p.amount for p in postings), ZERO) == 0, (source, reference)
        journal = Journal(len(self.journals) + 1, on, source, reference, contact, currency, invoice, postings,
                          credit=credit)
        self.journals.append(journal)
        return journal

    def prepay(self, contact: str, sales: bool, amount: Decimal, on: date, bank: str) -> Journal:
        """A prepayment received from a customer or paid to a supplier, in the base currency."""
        sign = 1 if sales else -1
        return self.post(on, "Receivable Prepayment" if sales else "Payable Prepayment",
                         [Posting(bank, sign * amount, "Prepayment"),
                          Posting("610" if sales else "800", -sign * amount, "Prepayment")],
                         reference=f"{contact} prepaid", contact=contact)

    def refund(self, credit: Journal, amount: Decimal, on: date, bank: str) -> None:
        """`amount` of an overpayment or prepayment paid back, in its currency: the bank line at
        the refund's rate, the customer or supplier line at the credit's."""
        sales = credit.source.startswith("Receivable")
        sign, party = (1, "610") if sales else (-1, "800")
        foreign = amount if credit.currency != BASE else None
        postings = [Posting(bank, -sign * to_base(amount, credit.currency, on), "Refund",
                            None if foreign is None else -sign * foreign),
                    Posting(party, sign * to_base(amount, credit.currency, credit.on), "Refund",
                            None if foreign is None else sign * foreign)]
        gain = -sum((p.amount for p in postings), ZERO)
        if gain:
            postings.append(Posting("499", gain, "Currency gain"))
        self.post(on, f"{credit.source} Refund", postings, reference="Refund", contact=credit.contact,
                  currency=credit.currency, credit=credit.number)

    def _clears(self, doc: Document, amount: Decimal) -> Decimal:
        """What `amount` settled of `doc` clears of what the document posted: the amount at the
        document's rate, or for the part that settles a foreign document what is left of it, as
        Xero does, so nothing stays on receivables or payables."""
        doc.paid += amount
        doc.status = "Paid" if doc.paid == doc.total else "Awaiting Payment"
        settles = doc.status == "Paid" and doc.currency != BASE
        clears = doc.owed if settles else to_base(amount, doc.currency, doc.issued)
        doc.owed -= clears
        return clears

    def allocate(self, credit: Journal | Document, doc: Document, amount: Decimal, on: date) -> None:
        """`amount` of a credit note, overpayment or prepayment applied to an open document of its
        contact: the document's amount due and the credit left both fall. In the base currency
        Xero posts nothing. In a foreign one each side leaves receivables or payables at its own
        rate, and the difference is a realised currency gain or loss."""
        assert credit.currency == doc.currency and credit.contact == doc.contact
        cleared = self._clears(doc, amount)
        if isinstance(credit, Document):
            credited, reference = self._clears(credit, amount), credit.number
        else:
            credited, reference = to_base(amount, credit.currency, credit.on), credit.reference
            self.allocations.append((credit.number, doc.number, amount, on))
        if credited == cleared:
            return
        sign, party = (1, "610") if doc.sales else (-1, "800")
        self.post(on, f"{'Receivable' if doc.sales else 'Payable'} Allocation",
                  [Posting(party, sign * credited, reference, sign * amount),
                   Posting(party, -sign * cleared, doc.number, -sign * amount),
                   Posting("499", sign * (cleared - credited), "Currency gain")],
                  reference=reference, contact=doc.contact, currency=doc.currency)

    def issue(self, doc: Document) -> None:
        self.documents.append(doc)
        if doc.status in ("Voided", "Deleted", "Draft"):
            return
        sign = (1 if doc.sales else -1) * (-1 if doc.credit else 1)
        lines = []
        for ln in doc.lines:
            lines.append(Posting(ln.account, -sign * to_base(ln.net, doc.currency, doc.issued), ln.description,
                                 -sign * ln.net, ln.region, ln.project))
            if ln.tax:
                lines.append(Posting("820", -sign * to_base(ln.tax, doc.currency, doc.issued), ln.description,
                                     -sign * ln.tax, ln.region, ln.project))
        party = "610" if doc.sales else "800"
        lines.append(Posting(party, -sum((p.amount for p in lines), ZERO), doc.number, sign * doc.total))
        doc.owed = sign * lines[-1].amount
        source = {"Sales invoice": "Receivable Invoice", "Sales credit note": "Receivable Credit Note",
                  "Bill": "Payable Invoice", "Bill credit note": "Payable Credit Note"}[doc.kind]
        self.post(doc.issued, source, lines, reference=doc.reference, contact=doc.contact, currency=doc.currency,
                  invoice=doc.number)

    def pay(self, doc: Document, amount: Decimal, on: date, bank: str, extra: Decimal = ZERO) -> None:
        """A receipt or payment of `amount` on `doc`, plus `extra` paid over, in the document's currency.
        Each clears its part of the document (_clears); the difference between that and what
        the bank moves is a currency gain."""
        sign = 1 if doc.sales else -1
        party = "610" if doc.sales else "800"
        clears = self._clears(doc, amount)
        postings = [Posting(bank, sign * to_base(amount, doc.currency, on), doc.number, sign * amount),
                    Posting(party, -sign * clears, doc.number, -sign * amount)]
        gain = -sum((p.amount for p in postings), ZERO)
        if gain:
            postings.append(Posting("499", gain, "Currency gain"))
        self.post(on, "Receivable Payment" if doc.sales else "Payable Payment", postings, reference=doc.number,
                  contact=doc.contact, currency=doc.currency, invoice=doc.number)
        if extra:
            over = to_base(extra, doc.currency, on)
            self.post(on, "Receivable Overpayment" if doc.sales else "Payable Overpayment",
                      [Posting(bank, sign * over, "Overpayment", sign * extra),
                       Posting(party, -sign * over, "Overpayment", -sign * extra)],
                      reference=f"{doc.number} overpaid", contact=doc.contact, currency=doc.currency)

    def credit_left(self, credit: Journal) -> Decimal:
        """What an overpayment or prepayment still leaves its contact, in its currency."""
        def native(p: Posting) -> Decimal:
            return abs(p.foreign if p.foreign is not None else p.amount)
        total = native(next(p for p in credit.postings if p.account in BANKS))
        refunded = sum((native(next(p for p in j.postings if p.account in BANKS)) for j in self.journals
                        if j.credit == credit.number), ZERO)
        return total - refunded - sum((a for n, _, a, _ in self.allocations if n == credit.number), ZERO)

    def balances(self, on: date) -> dict[str, Decimal]:
        out: dict[str, Decimal] = defaultdict(lambda: ZERO)
        for j in self.journals:
            if j.on <= on:
                for p in j.postings:
                    out[p.account] += p.amount
        return out


def month_ends(year: int) -> list[date]:
    return [(date(year, m, 28) + timedelta(days=4)).replace(day=1) - timedelta(days=1) for m in range(1, 13)]


def simulate(transfers: bool = True) -> Books:
    """Three years of trading, every day's records in order. Without `transfers` no money
    moves between the bank accounts, so every line the books hold comes from a record
    Xero's API lists."""
    books = Books()
    books.post(date(2023, 1, 2), "Receive Money",
               [Posting("090", Decimal("25000.00"), "Capital"), Posting("970", Decimal("-25000.00"), "Capital")],
               reference="Owner capital", contact="Owner A")
    sales = purchases = credits = 0
    for year in YEARS:
        for month in range(1, 13):
            first = date(year, month, 1)
            for n in range(18):
                cust = CUSTOMERS[(n + month + year) % len(CUSTOMERS)]
                name, currency, region, project = cust
                lines = []
                for i in range(1 + (n % 3)):
                    code, desc, price = ITEMS[(n + i + month) % len(ITEMS)]
                    tax = "Zero Rated Income" if currency != BASE else "20% (VAT on Income)"
                    unit = price if currency == BASE else money(price * Decimal("1.3"))
                    lines.append(Line(code, desc, Decimal(1 + (n + i) % 4), unit, "200", tax, region, project))
                sales += 1
                issued = first + timedelta(days=n)
                doc = Document(f"INV-{sales:04d}", "Sales invoice", name, currency, issued,
                               issued + timedelta(days=30), lines)
                if n == 7 and month in (3, 9):
                    doc.status = "Voided"
                elif n == 11 and month == 6:
                    doc.status = "Deleted"
                elif n == 13 and month == 12 and year == 2025:
                    doc.status = "Draft"
                books.issue(doc)
                if doc.status != "Awaiting Payment":
                    continue
                paid_on = issued + timedelta(days=20)
                bank = "091" if currency != BASE else "090"
                if paid_on > END:
                    continue
                if n == 5:
                    half = money(doc.total / 2)
                    books.pay(doc, half, paid_on, bank)
                    if paid_on + timedelta(days=25) <= END:
                        books.pay(doc, doc.total - half, paid_on + timedelta(days=25), bank)
                elif n == 9 and month in (4, 10):
                    books.pay(doc, doc.total, paid_on, bank, extra=Decimal("15.00"))
                elif n == 15 and month == 8:
                    credits += 1
                    note = Document(f"CN-{credits:04d}", "Sales credit note", name, currency, paid_on,
                                    paid_on, [Line(None, "Damaged on delivery", Decimal(1), lines[0].unit, "200",
                                                   lines[0].tax_type, region, project)], reference=doc.number)
                    books.issue(note)
                    books.allocate(note, doc, note.total, paid_on)
                    books.pay(doc, doc.total - doc.paid, paid_on + timedelta(days=2), bank)
                elif n != 17:
                    books.pay(doc, doc.total, paid_on, bank)
            for s, (supplier, account) in enumerate(SUPPLIERS):
                if account == "720" and month not in (2, 8):
                    continue
                purchases += 1
                issued = first + timedelta(days=3 + s)
                amount = Decimal(120 + 35 * s + month) if account != "720" else Decimal("1800.00")
                tax = "No VAT" if account == "429" and s == 5 else "20% (VAT on Expenses)"
                bill = Document(f"BILL-{purchases:04d}", "Bill", supplier, BASE, issued, issued + timedelta(days=30),
                                [Line(None, f"{supplier} {month:02d}/{year}", Decimal(1), amount, account, tax,
                                      "North" if s % 2 else "South", "Alpha")], reference=f"S{year}{month:02d}{s}")
                books.issue(bill)
                if issued + timedelta(days=14) <= END and not (year == 2025 and month == 12):
                    if s == 2 and month == 5:
                        # The supplier credits part of the bill and the rest is paid.
                        credits += 1
                        note = Document(f"CN-{credits:04d}", "Bill credit note", supplier, BASE,
                                        issued + timedelta(days=7), issued + timedelta(days=7),
                                        [Line(None, "Short delivery", Decimal(1), Decimal("40.00"), account, tax,
                                              "South", "Alpha")], reference=bill.number)
                        books.issue(note)
                        books.allocate(note, bill, note.total, note.issued)
                    books.pay(bill, bill.total - bill.paid, issued + timedelta(days=14), "090")
            end = month_ends(year)[month - 1]
            books.post(end, "Spend Money", [Posting("404", Decimal("12.50"), "Monthly fee"),
                                            Posting("090", Decimal("-12.50"), "Monthly fee")],
                       reference=f"Fee {month:02d}/{year}", contact=BANK_CONTACT)
            books.post(end, "Manual Journal", [Posting("416", Decimal("150.00"), "Depreciation"),
                                               Posting("721", Decimal("-150.00"), "Depreciation")],
                       reference=f"Depreciation {month:02d}/{year}")
            if month % 3 == 0:
                books.post(end, "Bank Transfer", [Posting("092", Decimal("2000.00"), "To savings"),
                                                  Posting("090", Decimal("-2000.00"), "To savings")],
                           reference=f"Savings {month:02d}/{year}")
                books.post(end, "Receive Money", [Posting("092", Decimal("6.10"), "Interest"),
                                                  Posting("270", Decimal("-6.10"), "Interest")],
                           reference=f"Interest {month:02d}/{year}", contact=BANK_CONTACT)
        books.post(date(year, 12, 31), "Manual Journal", [Posting("429", Decimal("300.00"), "Year end accrual"),
                                                         Posting("825", Decimal("-300.00"), "Year end accrual")],
                   reference=f"Accrual {year}")
        books.post(date(year + 1, 1, 1) if year < YEARS[-1] else date(year, 12, 31), "Manual Journal",
                   [Posting("825", Decimal("300.00"), "Reverse accrual"),
                    Posting("429", Decimal("-300.00"), "Reverse accrual")], reference=f"Accrual {year} reversed")
    usd = sum((p.foreign or ZERO for j in books.journals for p in j.postings if p.account == "091"), ZERO)
    on = date(2025, 11, 28)
    moved = money(usd / 2)
    books.post(on, "Bank Transfer", [Posting("090", to_base(moved, "USD", on), "From USD"),
                                     Posting("091", -to_base(moved, "USD", on), "From USD", -moved)],
               reference="USD to GBP", currency="USD")
    books.post(date(2025, 10, 31), "Manual Journal",
               [Posting("721", Decimal("1500.00"), "Laptop disposed"), Posting("498", Decimal("300.00"), "Laptop disposed"),
                Posting("720", Decimal("-1800.00"), "Laptop disposed")], reference="Fixed asset disposal")
    if not transfers:
        books.journals = [j for j in books.journals if j.source != "Bank Transfer"]
    books.journals.sort(key=lambda j: (j.on, j.number))
    return books




# ── Xero's API over these books ──────────────────────────────────────────────

ORGANISATION_ID = "6f1c0d2e-0000-4000-8000-00000000d3e0"
FETCHED_AT = "2026-01-05T09:00:00+00:00"
KIND = "xero-snapshot"
PAGE_SIZE = 100  # Xero's paged lists give at most this many records a read
YEAR_ENDS = [date(y, 12, 31) for y in YEARS]


def every_kind(books: Books) -> Books:
    """Adds a record of every payment and bank transaction kind Xero lists that the simulation
    leaves out: an overpayment to a supplier, a prepayment each way, part of each prepayment
    applied to an open document of its contact and part refunded, and part of an overpayment
    each way refunded."""
    for sales in (True, False):
        party = "Receivable" if sales else "Payable"
        open_docs = [d for d in books.documents if d.sales == sales and not d.credit and d.currency == BASE
                     and d.status == "Awaiting Payment" and d.total - d.paid >= Decimal("40.00")]
        if not any(j.source == f"{party} Overpayment" for j in books.journals):
            doc = open_docs.pop()
            books.pay(doc, doc.total - doc.paid, doc.issued + timedelta(days=1), "090", extra=Decimal("12.00"))
        doc = open_docs[0]
        on = doc.issued + timedelta(days=3)
        credit = books.prepay(doc.contact, sales, Decimal("100.00"), on, "090")
        books.allocate(credit, doc, Decimal("40.00"), on)
        books.refund(credit, Decimal("25.00"), on + timedelta(days=2), "090")
        over = next(j for j in books.journals if j.source == f"{party} Overpayment")
        books.refund(over, Decimal("5.00"), over.on + timedelta(days=5), "091" if over.currency != BASE else "090")
    return books


def year_ends(last: date) -> list[date]:
    """Each financial year end from the books' first year through `last`, as a fetch on or
    after it reads them: a read in a later year also asks for the year ends since the books."""
    return [end for end in (date(y, 12, 31) for y in range(YEARS[0], last.year + 1)) if end <= last]
PAGED = ("Contacts", "Invoices", "CreditNotes", "Payments", "BankTransactions", "ManualJournals", "Overpayments",
         "Prepayments")
# The order a fetch reads them in.
RESOURCES = ("Organisation", "Accounts", "TaxRates", "Contacts", "Items", "Invoices", "CreditNotes", "Payments",
             "BankTransactions", "ManualJournals", "Overpayments", "Prepayments", "Reports/TrialBalance")
BANKS = {code for code, _, kind, _ in CHART if kind == "Bank"}
FOREIGN_BANKS = {"091": "USD"}  # each bank account kept in a currency other than the books'
ACCOUNT_TYPES = {"Bank": "BANK", "Revenue": "REVENUE", "Direct Costs": "DIRECTCOSTS", "Overhead": "OVERHEADS",
                 "Depreciation": "DEPRECIATN", "Accounts Receivable": "CURRENT", "Current Asset": "CURRENT",
                 "Fixed Asset": "FIXED", "Accounts Payable": "CURRLIAB", "VAT": "CURRLIAB",
                 "Current Liability": "CURRLIAB", "Retained Earnings": "EQUITY", "Equity": "EQUITY"}
SYSTEM_ACCOUNTS = {"610": "DEBTORS", "800": "CREDITORS", "820": "GST", "960": "RETAINEDEARNINGS",
                   "497": "BANKCURRENCYGAIN", "499": "REALISEDCURRENCYGAIN"}
TAX_TYPES = {"20% (VAT on Income)": ("OUTPUT2", Decimal(20)), "20% (VAT on Expenses)": ("INPUT2", Decimal(20)),
             "20% (VAT on Capital Purchases)": ("CAPEXINPUT2", Decimal(20)),
             "Zero Rated Income": ("ZERORATEDOUTPUT", ZERO), "No VAT": ("NONE", ZERO)}
DOC_TYPES = {"Sales invoice": "ACCREC", "Bill": "ACCPAY", "Sales credit note": "ACCRECCREDIT",
             "Bill credit note": "ACCPAYCREDIT"}
STATUSES = {"Awaiting Payment": "AUTHORISED", "Paid": "PAID", "Voided": "VOIDED", "Deleted": "DELETED",
            "Draft": "DRAFT"}


_NAMESPACE = uuid.UUID(ORGANISATION_ID)


def xero_id(kind: str, key) -> str:
    return str(uuid.uuid5(_NAMESPACE, f"{kind}:{key}"))


def xero_date(on: date) -> str:
    """Xero's JSON date, /Date(ms+0000)/ at midnight UTC."""
    return f"/Date({(on - date(1970, 1, 1)).days * 86_400_000}+0000)/"


def _amount(value: Decimal) -> float:
    return float(value)


def _rate(currency: str, on: date) -> float:
    return _amount(RATES[(on.year, on.month)] if currency != BASE else Decimal(1))


def _organisation() -> list[dict]:
    return [{"OrganisationID": ORGANISATION_ID, "Name": COMPANY, "BaseCurrency": BASE,
             "FinancialYearEndDay": 31, "FinancialYearEndMonth": 12}]


def _accounts() -> list[dict]:
    out = []
    for code, name, kind, tax in CHART:
        row = {"AccountID": xero_id("account", code), "Code": code, "Name": name, "Type": ACCOUNT_TYPES[kind],
               "TaxType": TAX_TYPES[tax][0], "Status": "ACTIVE"}
        if code in SYSTEM_ACCOUNTS:
            row["SystemAccount"] = SYSTEM_ACCOUNTS[code]
        if code in FOREIGN_BANKS:
            row["CurrencyCode"] = FOREIGN_BANKS[code]
        out.append(row)
    return out


def _tax_rates() -> list[dict]:
    return [{"Name": name, "TaxType": code, "EffectiveRate": _amount(rate), "Status": "ACTIVE"}
            for name, (code, rate) in TAX_TYPES.items()]


def _contacts() -> list[dict]:
    rows = [(name, currency, True, False) for name, currency, _, _ in CUSTOMERS]
    rows += [(name, BASE, False, True) for name, _ in SUPPLIERS]
    rows += [(BANK_CONTACT, BASE, False, False), ("Owner A", BASE, False, False)]
    return [{"ContactID": xero_id("contact", name), "Name": name, "ContactStatus": "ACTIVE", "DefaultCurrency": currency,
             "IsCustomer": customer, "IsSupplier": supplier} for name, currency, customer, supplier in rows]


def _items() -> list[dict]:
    return [{"ItemID": xero_id("item", code), "Code": code, "Name": name, "Description": name, "IsSold": True,
             "SalesDetails": {"UnitPrice": _amount(price), "AccountCode": "200", "TaxType": "OUTPUT2"}}
            for code, name, price in ITEMS]


def _document(doc: Document) -> dict:
    credit = doc.credit
    key, number = ("CreditNoteID", "CreditNoteNumber") if credit else ("InvoiceID", "InvoiceNumber")
    out = {key: xero_id("document", doc.number), number: doc.number, "Type": DOC_TYPES[doc.kind],
           "Status": STATUSES[doc.status], "Reference": doc.reference,
           "Contact": {"ContactID": xero_id("contact", doc.contact), "Name": doc.contact},
           "Date": xero_date(doc.issued), "DueDate": xero_date(doc.due), "CurrencyCode": doc.currency,
           "CurrencyRate": _rate(doc.currency, doc.issued),
           "LineAmountTypes": "Exclusive", "SubTotal": _amount(doc.total - doc.tax_total),
           "TotalTax": _amount(doc.tax_total), "Total": _amount(doc.total), "HasAttachments": False,
           "LineItems": [{"ItemCode": ln.item, "Description": ln.description, "Quantity": _amount(ln.quantity),
                          "UnitAmount": _amount(ln.unit), "LineAmount": _amount(ln.net), "AccountCode": ln.account,
                          "TaxType": TAX_TYPES[ln.tax_type][0], "TaxAmount": _amount(ln.tax),
                          "Tracking": [{"Name": "Region", "Option": ln.region}, {"Name": "Project", "Option": ln.project}]}
                         for ln in doc.lines]}
    if credit:
        # Every note the simulation applies goes wholly to the document its reference names.
        out["RemainingCredit"] = _amount(doc.total - doc.paid)
        out["Allocations"] = [{"Amount": _amount(doc.paid), "Date": xero_date(doc.issued),
                               "Invoice": {"InvoiceID": xero_id("document", doc.reference),
                                           "InvoiceNumber": doc.reference}}] if doc.paid else []
    else:
        out.update(AmountPaid=_amount(doc.paid), AmountDue=_amount(doc.total - doc.paid))
    return out


def _payments(books: Books) -> list[dict]:
    docs = {d.number: d for d in books.documents}
    out = []
    for j in books.journals:
        if not j.source.endswith(" Payment"):
            continue
        doc, bank = docs[j.invoice], j.postings[0]
        out.append({"PaymentID": xero_id("payment", j.number), "Date": xero_date(j.on), "Status": "AUTHORISED",
                    "PaymentType": "ACCRECPAYMENT" if doc.sales else "ACCPAYPAYMENT", "Reference": j.reference,
                    "Amount": _amount(abs(bank.foreign if bank.foreign is not None else bank.amount)),
                    "CurrencyRate": _rate(doc.currency, j.on),
                    "Invoice": {"InvoiceID": xero_id("document", doc.number), "InvoiceNumber": doc.number,
                                "Type": DOC_TYPES[doc.kind]},
                    "Account": {"AccountID": xero_id("account", bank.account), "Code": bank.account}})
    credits = {j.number: j for j in books.journals}
    for j in books.journals:
        if not j.credit:
            continue
        credit, bank = credits[j.credit], next(p for p in j.postings if p.account in BANKS)
        name = credit.source.rsplit(" ", 1)[-1]
        out.append({"PaymentID": xero_id("payment", j.number), "Date": xero_date(j.on), "Status": "AUTHORISED",
                    "PaymentType": REFUND_TYPES[credit.source], "Reference": j.reference,
                    "Amount": _amount(abs(bank.foreign if bank.foreign is not None else bank.amount)),
                    "CurrencyRate": _rate(j.currency, j.on),
                    name: {f"{name}ID": xero_id(name.lower(), credit.number)},
                    "Account": {"AccountID": xero_id("account", bank.account), "Code": bank.account}})
    return out


def _manual_journals(books: Books) -> list[dict]:
    return [{"ManualJournalID": xero_id("manual", j.number), "Date": xero_date(j.on), "Status": "POSTED",
             "Narration": j.reference, "JournalLines": [
                 {"AccountCode": p.account, "LineAmount": _amount(p.amount), "Description": p.description,
                  "TaxType": "NONE"} for p in j.postings]}
            for j in books.journals if j.source == "Manual Journal"]


# Bank records by journal source: the type Xero gives the bank transaction.
BANK_TYPES = {"Receive Money": "RECEIVE", "Spend Money": "SPEND", "Receivable Overpayment": "RECEIVE-OVERPAYMENT",
              "Payable Overpayment": "SPEND-OVERPAYMENT", "Receivable Prepayment": "RECEIVE-PREPAYMENT",
              "Payable Prepayment": "SPEND-PREPAYMENT"}
# The payment type Xero gives the refund of each kind of credit.
REFUND_TYPES = {"Receivable Overpayment": "AROVERPAYMENTPAYMENT", "Payable Overpayment": "APOVERPAYMENTPAYMENT",
                "Receivable Prepayment": "ARPREPAYMENTPAYMENT", "Payable Prepayment": "APPREPAYMENTPAYMENT"}


def _bank_transactions(books: Books) -> list[dict]:
    """Money in and out, overpayments included, and each half of a transfer between two
    bank accounts as Xero lists them: a transfer half names only its own bank account."""
    out = []
    for j in books.journals:
        if j.source not in BANK_TYPES and j.source != "Bank Transfer":
            continue
        base = {"Contact": {"ContactID": xero_id("contact", j.contact), "Name": j.contact} if j.contact else {},
                "Date": xero_date(j.on), "Status": "AUTHORISED", "Reference": j.reference,
                "CurrencyCode": j.currency, "CurrencyRate": _rate(j.currency, j.on), "IsReconciled": True}
        if j.source == "Bank Transfer":
            for half, p in (("SPEND-TRANSFER", next(p for p in j.postings if p.amount < 0)),
                            ("RECEIVE-TRANSFER", next(p for p in j.postings if p.amount > 0))):
                total = abs(p.foreign if p.foreign is not None else p.amount)
                out.append({**base, "BankTransactionID": xero_id("bank", f"{j.number}:{half}"), "Type": half,
                            "CurrencyCode": j.currency if p.foreign is not None else BASE,
                            "CurrencyRate": _rate(j.currency if p.foreign is not None else BASE, j.on),
                            "BankAccount": {"AccountID": xero_id("account", p.account), "Code": p.account},
                            "LineAmountTypes": "NoTax", "LineItems": [], "SubTotal": _amount(total),
                            "TotalTax": 0.0, "Total": _amount(total)})
            continue
        kind = BANK_TYPES[j.source]
        bank = next(p for p in j.postings if p.account in BANKS)
        sign = 1 if kind.startswith("RECEIVE") else -1
        lines = [{"Description": p.description, "Quantity": 1.0,
                  "UnitAmount": _amount(-sign * (p.foreign if p.foreign is not None else p.amount)),
                  "LineAmount": _amount(-sign * (p.foreign if p.foreign is not None else p.amount)),
                  "AccountCode": p.account, "TaxType": "NONE", "TaxAmount": 0.0,
                  "Tracking": [{"Name": n, "Option": o} for n, o in (("Region", p.region), ("Project", p.project)) if o]}
                 for p in j.postings if p is not bank]
        total = abs(bank.foreign if bank.foreign is not None else bank.amount)
        out.append({**base, "BankTransactionID": xero_id("bank", f"{j.source}:{j.number}"), "Type": kind,
                    "BankAccount": {"AccountID": xero_id("account", bank.account), "Code": bank.account},
                    "LineAmountTypes": "NoTax", "LineItems": lines, "SubTotal": _amount(total), "TotalTax": 0.0,
                    "Total": _amount(total)})
    return out


def _credits(books: Books, name: str) -> list[dict]:
    """Each overpayment or prepayment as its own record: the documents it was applied to and
    the credit it still leaves the contact."""
    out = []
    for j in books.journals:
        if not j.source.endswith(f" {name}"):
            continue
        bank = next(p for p in j.postings if p.account in BANKS)
        total, left = abs(bank.foreign if bank.foreign is not None else bank.amount), books.credit_left(j)
        out.append({f"{name}ID": xero_id(name.lower(), j.number), "Type": BANK_TYPES[j.source],
                    "Contact": {"ContactID": xero_id("contact", j.contact), "Name": j.contact},
                    "Date": xero_date(j.on), "Status": "AUTHORISED", "LineAmountTypes": "NoTax",
                    "CurrencyCode": j.currency, "CurrencyRate": _rate(j.currency, j.on), "SubTotal": _amount(total),
                    "TotalTax": 0.0, "Total": _amount(total), "RemainingCredit": _amount(left),
                    "Allocations": [{"Amount": _amount(a), "Date": xero_date(on),
                                     "Invoice": {"InvoiceID": xero_id("document", doc), "InvoiceNumber": doc}}
                                    for n, doc, a, on in books.allocations if n == j.number]})
        if not left:
            out[-1]["Status"] = "PAID"
    return out


def trial_balance(books: Books, on: date, year_end: tuple[int, int] = (12, 31)) -> dict[str, Decimal]:
    """Xero's trial balance at `on`, by account code, debit positive: profit and loss for the
    financial year ending on `year_end` (month, day) so far, retained earnings carrying every
    earlier year's profit; zero rows left out."""
    prior = books.balances(date(on.year - ((on.month, on.day) <= year_end), *year_end))
    earlier_profit = sum((prior[c] for c in PROFIT_AND_LOSS), ZERO)
    now = books.balances(on)
    out = {}
    for code, _, _, _ in CHART:
        balance = now[code] - (prior[code] if code in PROFIT_AND_LOSS else ZERO) + (earlier_profit if code == "960" else ZERO)
        if balance:
            out[code] = balance
    return out


def _report(books: Books, on: date, year_end: tuple[int, int] = (12, 31)) -> dict:
    def cell(value: Decimal) -> dict:
        return {"Value": f"{value:.2f}" if value else ""}
    rows = []
    names = {c: n for c, n, _, _ in CHART}
    for code, balance in trial_balance(books, on, year_end).items():
        debit, credit = max(balance, ZERO), max(-balance, ZERO)
        rows.append({"RowType": "Row", "Cells": [
            {"Value": f"{names[code]} ({code})", "Attributes": [{"Value": xero_id("account", code), "Id": "account"}]},
            cell(debit), cell(credit), cell(debit), cell(credit)]})
    return {"Reports": [retotal({"ReportID": "TrialBalance", "ReportName": "Trial Balance",
                         "ReportDate": f"{on.day} {on.strftime('%B %Y')}",
                         "Rows": [{"RowType": "Header", "Cells": [{"Value": v} for v in (
                             "Account", "Debit", "Credit", "YTD Debit", "YTD Credit")]},
                                  {"RowType": "Section", "Title": "", "Rows": rows}]})]}


def retotal(report: dict) -> dict:
    """Write *report*'s total row from the rows it lists, as Xero ends its trial balance."""
    rows = [r for section in report["Rows"][1:] for r in section.get("Rows", []) if r["RowType"] == "Row"]
    totals = [sum((Decimal(r["Cells"][i]["Value"] or "0") for r in rows), ZERO) for i in range(1, 5)]
    report["Rows"] = [s for s in report["Rows"] if not any(r["RowType"] == "SummaryRow" for r in s.get("Rows", []))]
    report["Rows"].append({"RowType": "Section", "Rows": [{"RowType": "SummaryRow", "Cells": [
        {"Value": "Total"}, *({"Value": f"{v:.2f}" if v else ""} for v in totals)]}]})
    return report


def records(books: Books | None = None) -> dict[str, list[dict]]:
    """Every record each list resource holds, in the order Xero lists them."""
    books = books or simulate()
    docs = [_document(d) for d in books.documents]
    return {"Organisation": _organisation(), "Accounts": _accounts(), "TaxRates": _tax_rates(),
            "Contacts": _contacts(), "Items": _items(),
            "Invoices": [d for d in docs if "InvoiceID" in d], "CreditNotes": [d for d in docs if "CreditNoteID" in d],
            "Payments": _payments(books), "BankTransactions": _bank_transactions(books),
            "ManualJournals": _manual_journals(books), "Overpayments": _credits(books, "Overpayment"),
            "Prepayments": _credits(books, "Prepayment")}


# What a fetch adds to a list's page number: each list in the order of its records' ids, so a
# record edited during the read moves no other across pages, and archived contacts too.
READ_PARAMS = {"Contacts": {"order": "ContactID ASC", "includeArchived": "true"}, "Invoices": {"order": "InvoiceID ASC"},
               "CreditNotes": {"order": "CreditNoteID ASC"}, "Payments": {"order": "PaymentID ASC"},
               "BankTransactions": {"order": "BankTransactionID ASC"},
               "ManualJournals": {"order": "ManualJournalID ASC"}, "Overpayments": {"order": "OverpaymentID ASC"},
               "Prepayments": {"order": "PrepaymentID ASC"}}


def serve(resource: str, params: dict, books: Books | None = None, held: dict | None = None,
          year_end: tuple[int, int] = (12, 31)) -> dict:
    """The body of one read, as Xero gives it: `page` (from 1) on the paged lists (contacts
    archived in Xero only with `includeArchived=true`; `order=<field> ASC` sorts by that field,
    otherwise the list is in `held`'s order, where an edit moves a record to the end: see
    `edit`), `date` on the trial balance, its year
    to date ending on the organisation's `year_end`. `held` is `records(books)`, passed in to
    save rebuilding it on every read."""
    books = books or simulate()
    if resource == "Reports/TrialBalance":
        return _report(books, date.fromisoformat(params["date"]), year_end)
    held = held or records(books)
    rows = held[resource]
    if resource == "Contacts" and params.get("includeArchived") != "true":
        # Xero leaves archived contacts out of the list unless asked for them.
        rows = [r for r in rows if r.get("ContactStatus") != "ARCHIVED"]
    if resource in PAGED:
        if order := params.get("order"):
            field, _, direction = order.partition(" ")
            assert direction == "ASC", order
            rows = sorted(rows, key=lambda r: r[field])
        page = int(params.get("page", 1))
        rows = rows[(page - 1) * PAGE_SIZE:page * PAGE_SIZE]
    key = "Organisations" if resource == "Organisation" else resource
    return {key: rows}


def edit(held: dict, resource: str, index: int) -> None:
    """Edit record *index* of a held list in Xero: its update time moves on, and it moves to
    the end of the list's unordered reads."""
    row = {**held[resource].pop(index), "UpdatedDateUTC": "/Date(4102444800000+0000)/"}
    held[resource].append(row)


def pages(books: Books | None = None, read_on: date | None = None) -> dict[str, list[dict]]:
    """Every read a complete fetch made on `read_on` (the snapshot's fetch date unless given)
    makes and its body. A paged list ends at the first read giving fewer than PAGE_SIZE
    records; the trial balance is read at each financial year end the records reach, at the
    read date and at the latest record's date when that is later."""
    books = books or simulate()
    read_on = read_on or date.fromisoformat(FETCHED_AT[:10])
    last = max(read_on, *(j.on for j in books.journals))
    held = records(books)
    out: dict[str, list[dict]] = {}
    for resource in RESOURCES:
        if resource == "Reports/TrialBalance":
            reads = [{"date": on.isoformat()} for on in sorted({*year_ends(last), read_on, last})]
        elif resource in PAGED:
            reads, page = [], 1
            while True:
                params = {"page": str(page), **READ_PARAMS[resource]}
                reads.append(params)
                if len(serve(resource, params, books, held)[resource]) < PAGE_SIZE:
                    break
                page += 1
        else:
            reads = [{}]
        out[resource] = [{"params": p, "body": serve(resource, p, books, held)} for p in reads]
    return out


def snapshot(books: Books | None = None, *, read: dict[str, list[dict]] | None = None,
             progress: dict[str, int] | None = None, kind: str = KIND) -> dict:
    """The xero-snapshot.json a finished fetch writes."""
    read = read if read is not None else pages(books)
    return {"kind": kind, "organisation_id": ORGANISATION_ID, "fetched_at": FETCHED_AT,
            "progress": progress if progress is not None else {r: len(p) for r, p in read.items()},
            "pages": read}


def snapshot_bytes(books: Books | None = None, **kw) -> bytes:
    return json.dumps(snapshot(books, **kw), indent=1).encode("utf-8")
