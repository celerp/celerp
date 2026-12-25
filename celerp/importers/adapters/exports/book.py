# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""One company's books as an export set states them, in a form shared by every source.

A source reader fills a `Book` from its files: the chart, contacts, items, tax codes,
the invoices and bills, the general ledger's journals, the trial balance at each
month end and the aged balances per contact. The ledger, the bundle and the
reconciliation read only this model, so a second source differs only in how it
reads its own files.

Amounts are Decimal. Ledger amounts are base currency, debit positive; `foreign` is
the same line in the journal's currency when the source states one.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import ClassVar
from celerp.services.money import money_total

ZERO = Decimal(0)
SALES = frozenset({"invoice", "credit_note"})
# Sign of the customer or supplier balance posting: an invoice and a debit note raise a debit there.
# The document type each kind of note applies to.
NOTE_TARGETS = {"credit_note": "invoice", "debit_note": "bill"}
PARTY_SIGN = {"invoice": 1, "credit_note": -1, "bill": -1, "debit_note": 1}
CREDIT_TYPES = frozenset({"liability", "equity", "revenue"})
PROFIT_AND_LOSS = frozenset({"revenue", "expense", "cogs"})
# Accounts a payment can move money through: a bank, or a clearing account it waits in.
MONEY_CONTROLS = frozenset({"bank", "clearing"})
# How the verification names a trial balance day with no evidence of the balances (Book.unevidenced).
UNEVIDENCED_DAY = "Trial balance with no evidence on"
# How it names a day whose currency gains lines no record read explains (Book.unexplained).
UNEXPLAINED_DAY = "Currency gain or loss no record explains on"


@dataclass
class Account:
    code: str                                   # the account's key: sources key ledger lines by code
    name: str
    account_type: str
    control: str | None = None
    currency: str | None = None                 # the account's currency, as the source's account list states it
    active: bool = True
    # Each account built, or its control changed, anywhere: Book.control rebuilds its index after one.
    edits: ClassVar[int] = 0

    def __setattr__(self, name: str, value: object) -> None:
        if name == "control":
            Account.edits += 1
        super().__setattr__(name, value)

    @property
    def label(self) -> str:
        return f"{self.code} {self.name}"


@dataclass
class Contact:
    name: str                                   # the contact's key: the ledger and documents name it
    roles: set[str] = field(default_factory=set)
    email: str | None = None
    phone: str | None = None
    address: str | None = None
    tax_id: str | None = None
    currency: str | None = None
    listed: bool = True                         # False: named by a record, absent from the contact list
    identity: tuple[str, str] | None = None     # as Document.identity


@dataclass
class Item:
    code: str
    name: str
    description: str | None = None
    price: Decimal | None = None
    active: bool = True
    identity: tuple[str, str] | None = None     # as Document.identity


@dataclass(frozen=True)
class StockHolding:
    """An item's stock kept apart from the item itself: one lot, or the stock at another location."""
    key: str
    item: str                                   # the item's code
    location: str
    lot: str | None = None


@dataclass
class TaxCode:
    """A source tax code. ``rate`` is below zero for a tax withheld, as the source keeps it;
    ``source_type`` is the source's type of the code (celerp.importers.tax_types), None when its
    name is its type."""
    name: str
    rate: Decimal
    account: str | None = None
    source_type: str | None = None


@dataclass
class LineTax:
    code: str | None
    amount: Decimal                             # document currency


def one_tax(code: str | None, amount: Decimal) -> list[LineTax]:
    """The taxes of a line the source gives one tax code and amount."""
    return [LineTax(code, amount)] if code or amount else []


@dataclass
class DocLine:
    item: str | None
    description: str
    quantity: Decimal
    unit_price: Decimal
    discount: Decimal | None
    net: Decimal                                # tax exclusive, document currency
    taxes: list[LineTax]
    account: str
    tracking: dict[str, str] = field(default_factory=dict)

    @property
    def tax(self) -> Decimal:
        return money_total(x.amount for x in self.taxes)


@dataclass
class Document:
    key: str                                    # S:number or P:number, |contact when numbers collide
    number: str
    doc_type: str                               # invoice, credit_note, bill, debit_note
    source_type: str                            # the source's name for the kind of record
    contact: str
    reference: str
    date: date
    due: date | None
    currency: str
    status: str                                 # posted, void or draft
    lines: list[DocLine]
    total: Decimal
    tax_total: Decimal
    paid: Decimal                               # as the export states it
    amount_due: Decimal                         # as the export states it
    file: str = ""
    rate: Decimal | None = None                 # base per document unit, from its ledger journal
    # A note's applications as the source states them: document key -> amount in the note's
    # currency. Empty when the source names the document only by the note's reference.
    applied: dict[str, Decimal] = field(default_factory=dict)
    applications: dict[str, Decimal] = field(default_factory=dict)  # those the ledger carries
    journal: str | None = None                  # the ledger journal that posts it
    # Tax account -> amount (document currency) the customer kept back as tax withheld:
    # part of the total, settled from that account.
    withheld: dict[str, Decimal] = field(default_factory=dict)
    # The state field and value a connector of the source finds this record by, when the
    # source gave its own id for it.
    identity: tuple[str, str] | None = None

    @property
    def withheld_total(self) -> Decimal:
        return money_total(self.withheld.values())

    @property
    def sales(self) -> bool:
        return self.doc_type in SALES


@dataclass
class GLLine:
    account: str
    amount: Decimal                             # base, debit positive
    foreign: Decimal | None                     # the same line in `currency`, when stated
    description: str
    tracking: dict[str, str] = field(default_factory=dict)
    contact: str | None = None                  # the line's own contact, where it names one other than its journal's
    # The currency the source states the line in. A reader whose source states none per line (Sage 50,
    # whose lines are all in the books' currency) gives the journal's.
    currency: str = field(kw_only=True)


@dataclass
class GLJournal:
    key: str                                    # J:<journal number>
    number: str
    date: date
    source: str                                 # the source's own name for the kind of journal
    kind: str                                   # receivable invoice, receivable payment, bank transfer, ...
    reference: str
    invoice: str                                # the document number the source names on the journal
    contact: str
    currency: str
    lines: list[GLLine]
    # A receipt or payment journal's allocations: document key -> amount in that document's
    # currency, or None for the journal's whole customer or supplier line (one document only).
    settles: dict[str, Decimal | None] = field(default_factory=dict)
    # The base amount those allocations applied, when the source states it.
    settled_base: Decimal | None = None
    # The key of the document the journal books, when the source links them itself rather than by number.
    document: str | None = None


@dataclass
class Book:
    source_system: str
    company_name: str = ""
    base: str = ""
    accounts: dict[str, Account] = field(default_factory=dict)
    contacts: dict[str, Contact] = field(default_factory=dict)
    items: dict[str, Item] = field(default_factory=dict)
    tax_codes: dict[str, TaxCode] = field(default_factory=dict)
    documents: dict[str, Document] = field(default_factory=dict)
    journals: list[GLJournal] = field(default_factory=list)
    # Month end -> account code -> balance from the first record, debit positive; None when the
    # source does not state that account's balance (missing evidence, never a zero).
    trial_balances: dict[date, dict[str, Decimal | None]] = field(default_factory=dict)
    # receivable / payable -> (as-at date, contact -> base balance, debit positive)
    aged: dict[str, tuple[date, dict[str, Decimal]]] = field(default_factory=dict)
    skipped: Counter = field(default_factory=Counter)       # coverage label -> count of records not carried
    # True when the source states every note's applications, so a note it states none for applies
    # nothing; False when a note names the document it applies to only by its reference.
    notes_applied_as_stated: bool = False
    # Coverage labels of records the source would not let be read: named without a count, never as 0.
    unreadable: list[str] = field(default_factory=list)
    # What a trial balance that leaves out an account the ledger carries a balance in means
    # (steps.stated_balances), set by every reader: the refusal naming this source's own way out,
    # or None for a source whose report lists only the accounts with a balance (Xero), where the
    # account stands as the report's zero and its difference is left for the person to review.
    unstated_balance: str | None = field(kw_only=True)
    # Trial balance date -> account the report left out -> the ledger's balance in it that day,
    # each a difference the person reviews (only where unstated_balance is None), never adjusted.
    unstated: dict[date, dict[str, Decimal]] = field(default_factory=dict)
    # Trial balance dates with no evidence of the balances then: the report lists no account although
    # the records have activity up to that day, or it carries profit from an earlier year end that has
    # no evidence (steps.roll_up_trial_balances). Nothing is adjusted on them, and each fails the
    # verification as history not read (unread_history) until the person accepts it as incomplete.
    unevidenced: list[date] = field(default_factory=list)
    # Trial balance date -> currency gains account -> what the source's balance carries there that
    # no record read explains while every customer and supplier account equals the source's: a gain
    # the source booked elsewhere, or a record the read missed. Nothing is adjusted on that day, and
    # it fails the verification as history not read until the person accepts it as incomplete.
    unexplained: dict[date, dict[str, Decimal]] = field(default_factory=dict)
    tracking: set[str] = field(default_factory=set)          # tracking category names
    year_start_assumed: int | None = None  # fiscal year start month used because the source gave no year end
    # Bank account code -> the currency its lines suggest (None: none), for a bank whose currency the
    # source's account list does not state: a person chooses it (steps.bank_questions).
    undecided_banks: dict[str, str | None] = field(default_factory=dict)
    # Item code or holding key -> (quantity on hand, inventory value or None when the source values no
    # stock), as the source states it. An item's figures include those of its holdings.
    stock: dict[str, tuple[Decimal, Decimal | None]] = field(default_factory=dict)
    # Where the stock is kept, by name; each item itself is kept at the first.
    locations: list[str] = field(default_factory=list)
    holdings: dict[str, StockHolding] = field(default_factory=dict)
    object_counts: Counter = field(default_factory=Counter)
    # Control -> its accounts' codes, and the accounts of each set of controls looked up, as the chart
    # stood at (its size, Account.edits): every journal, document and settlement asks for one, so it is
    # found without looking through the chart.
    _controls: tuple[tuple[int, int], dict[str | None, tuple[str, ...]], dict[tuple[str, ...], frozenset[str]]] = \
        field(default=((-1, -1), {}, {}), repr=False, compare=False)

    @property
    def currencies(self) -> tuple[str, ...]:
        found = {self.base, *(d.currency for d in self.documents.values()), *(j.currency for j in self.journals),
                 *(a.currency for a in self.accounts.values() if a.currency),
                 *(c.currency for c in self.contacts.values() if c.currency)}
        return tuple(sorted(found - {""}))

    def is_foreign(self, currency: str | None) -> bool:
        return bool(currency) and currency != self.base

    def unread_history(self) -> dict[str, int | None]:
        """What the source would not let be read, by name -> how many (None: not counted): its
        refused records, each trial balance day with no evidence of the balances and each day
        whose currency gains no record explains."""
        return dict.fromkeys([*self.unreadable, *(f"{UNEVIDENCED_DAY} {on.isoformat()}" for on in self.unevidenced),
                              *(f"{UNEXPLAINED_DAY} {on.isoformat()}" for on in sorted(self.unexplained))])

    def stock_item(self, key: str) -> str:
        """The code of the item whose stock `key` is: a holding's item, else the item itself."""
        holding = self.holdings.get(key)
        return holding.item if holding else key

    def _control_index(self) -> tuple[dict[str | None, tuple[str, ...]], dict[tuple[str, ...], frozenset[str]]]:
        if self._controls[0] != (stood := (len(self.accounts), Account.edits)):
            index: dict[str | None, list[str]] = defaultdict(list)
            for a in self.accounts.values():
                index[a.control].append(a.code)
            self._controls = (stood, {k: tuple(codes) for k, codes in index.items()}, {})
        return self._controls[1], self._controls[2]

    def control(self, kind: str) -> tuple[str, ...]:
        """The accounts of one control, in the chart's order."""
        return self._control_index()[0].get(kind, ())

    def controlled(self, *kinds: str) -> frozenset[str]:
        """The accounts of any of `kinds`, to look an account up in."""
        order, found = self._control_index()
        if kinds not in found:
            found[kinds] = frozenset(code for kind in kinds for code in order.get(kind, ()))
        return found[kinds]

    @property
    def fx_account(self) -> str | None:
        return next(iter(self.control("exchange_difference")), None)

    @property
    def tax_account(self) -> str | None:
        return next(iter(self.control("tax")), None)

    def tax_account_for(self, code: str | None) -> str | None:
        """Where a line's tax posts: its tax rate's account, else the tax control account."""
        tax = self.tax_codes.get(code or "")
        return (tax.account if tax else None) or self.tax_account

    def party_account(self, doc_type: str) -> str:
        return self.control("receivable" if doc_type in SALES else "payable")[0]

    def contact(self, name: str) -> Contact:
        """The named contact, added when a record names one the contact list leaves out."""
        if name not in self.contacts:
            self.contacts[name] = Contact(name, listed=False)
        return self.contacts[name]
