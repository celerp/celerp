# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""What an export set's general ledger becomes in Celerp, and what a migration imports.

The ledger is the source's own: every posting here is a line of its General Ledger
export, so the books Celerp ends with are the books the source printed. Each journal
is carried as the native Celerp record it describes, where one fits:

- a journal posting an invoice, bill or credit note found in the invoices and bills
  export is that document, a note applied to the documents its source applied it to;
- a receipt or payment journal settling such documents from one bank account is a
  receipt or payment allocated to them, what it did not apply staying on the contact;
- a transfer journal between two bank accounts is a bank transfer;
- every other journal (spend and receive money, overpayments, manual journals) is a
  journal entry.

Celerp books a document and its settlement by its own rules: lines converted at the
document's rate, the customer or supplier balance relieved at the document's rate,
the bank moved at the settlement's, the difference on the exchange account. Where the
source booked a cent or an exchange difference differently, the difference between
the source's lines and what Celerp books is carried as a journal fallback on the same
record, so every account and contact ends at the source's figure.

Cutover partitions the records at the cutover date as the Manager adapter does: the
documents still open then or settled later are carried with their notes and
settlements, and one opening journal carries the rest.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from celerp.importers.adapters.base import MigrationDecisions, ScanError
from celerp.importers.adapters.exports import steps
from celerp.importers.adapters.exports.book import (
    MONEY_CONTROLS, NOTE_TARGETS, PARTY_SIGN, ZERO, Book, Document, GLJournal, GLLine,
)
from celerp.importers.schema import CIFMode
from celerp.services.money import implied_rate, money_text, money_total, round_money, split_to_base
from ui.i18n import t

# Journal kinds, as each source reader names them on `GLJournal.kind`.
DOCUMENT_KIND_TYPES = {"receivable invoice": "invoice", "receivable credit note": "credit_note",
                       "payable invoice": "bill", "payable credit note": "debit_note"}
DOCUMENT_KINDS = tuple(DOCUMENT_KIND_TYPES)
SETTLEMENT_KINDS = {"receivable payment": "receipt", "payable payment": "payment",
                    "receivable allocation": "receipt", "payable allocation": "payment"}
TRANSFER_KINDS = ("bank transfer",)
GENERAL_JOURNAL = "general journal"            # posts accounts directly, through no document


@dataclass(frozen=True)
class Posting:
    record: str
    part: str                                  # document, settlement, fx, fallback, transfer, journal, opening
    date: date
    account: str
    amount: Decimal                            # base, debit positive
    contact: str | None = None
    description: str | None = None
    document: str | None = None                # the document the posting books, settles or applies to
    native: Decimal = ZERO                     # the amount in `currency`
    currency: str | None = None                # the currency `native` is stated in; None: not stated


@dataclass(frozen=True)
class Settlement:
    key: str
    kind: str                                  # receipt or payment
    date: date
    contact: str
    bank: str                                  # the account that pays: a bank, or the contact's own for a credit they hold
    currency: str
    rate: Decimal                              # base per settlement unit
    allocations: tuple[tuple[str, Decimal], ...]   # document key, amount in the documents' currency
    reference: str
    source: str

    @property
    def amount(self) -> Decimal:
        return money_total(a for _, a in self.allocations)

    @property
    def documents(self) -> list[str]:
        return [k for k, _ in self.allocations]


@dataclass(frozen=True)
class Transfer:
    key: str
    date: date
    from_bank: str
    to_bank: str
    amount: Decimal                            # leaving, in the paying account's currency
    to_amount: Decimal                         # arriving, in the receiving account's currency
    base: Decimal
    reference: str
    description: str


@dataclass(frozen=True)
class DocumentState:
    amount_paid: Decimal
    amount_outstanding: Decimal
    status: str


@dataclass
class Ledger:
    book: Book
    cutover: date | None                                           # None: full history
    postings: list[Posting] = field(default_factory=list)          # every posting in the ledger export
    settlements: dict[str, Settlement] = field(default_factory=dict)
    transfers: dict[str, Transfer] = field(default_factory=dict)
    journals: dict[str, GLJournal] = field(default_factory=dict)   # journals carried as journal entries
    states: dict[str, DocumentState] = field(default_factory=dict)
    documents: list[str] = field(default_factory=list)             # imported document keys
    opening: list[Posting] = field(default_factory=list)

    @property
    def opening_key(self) -> str:
        return f"opening:{self.cutover.isoformat()}" if self.cutover else "opening"

    def balances(self, postings: list[Posting] | None = None) -> dict[str, Decimal]:
        out: dict[str, Decimal] = defaultdict(lambda: ZERO)
        for p in self.postings if postings is None else postings:
            out[p.account] += p.amount
        return dict(out)

    def imported_postings(self) -> list[Posting]:
        """Postings the imported records carry, excluding the opening journal."""
        if self.cutover is None:
            return list(self.postings)
        docs = set(self.documents)
        return [p for p in self.postings if p.date > self.cutover or p.document in docs]

    def imported_settlements(self) -> list[Settlement]:
        docs = set(self.documents)
        return [s for s in self.settlements.values() if docs.issuperset(s.documents)]


def find_document(book: Book, sales: bool, number: str, contact: str,
                  types: frozenset[str] | None = None) -> Document | None:
    """The document of `number` on one side of the books that is `contact`'s: keyed by number
    and contact where numbers repeat, by number and type where the same number and contact
    carries more than one document type, else by number alone. Never another contact's
    document; never, when `types` is given, a document of a type not in it."""
    side = "S" if sales else "P"
    candidates = [f"{side}:{number}|{contact}|{dt}" for dt in types] if types else []
    candidates += [f"{side}:{number}|{contact}"]
    candidates += [f"{side}:{number}|{dt}" for dt in types] if types else []
    candidates += [f"{side}:{number}"]
    for key in candidates:
        doc = book.documents.get(key)
        if doc is not None and (not contact or doc.contact == contact) and (not types or doc.doc_type in types):
            return doc
    return None


def _party(book: Book, doc_type: str) -> frozenset[str]:
    return book.controlled("receivable" if doc_type in ("invoice", "credit_note") else "payable")


def _actual(book: Book, j: GLJournal, record: str, part: str, document: str | None = None) -> list[Posting]:
    """A journal's own lines; a customer or supplier balance line names its own contact, else the journal's.
    A line's amount in its own currency is the one the source states; a line in the books' currency
    states it by its base amount, and a foreign line stating none states no currency."""
    parties = book.controlled("receivable", "payable")

    def native(ln: GLLine) -> tuple[Decimal, str | None]:
        currency = ln.currency if book.is_foreign(ln.currency) else book.base
        if ln.foreign is not None:
            return ln.foreign, currency
        return (ln.amount, currency) if currency == book.base else (ZERO, None)

    return [Posting(record, part, j.date, ln.account, ln.amount,
                    (ln.contact or j.contact) if ln.account in parties else None, ln.description or None, document,
                    *native(ln))
            for ln in j.lines]


def _net(record: str, part: str, on: date, plus: list[Posting], minus: list[Posting],
         document: str | None = None) -> list[Posting]:
    """`plus` less `minus`, per account and contact. Identical postings on both sides cancel first, so
    a cancelled posting never judges the rest. The amount in a record's currency carries over only when
    every netted posting states it in one and the same currency; else none is stated, and the balance in
    it is unknown. A balance is dropped only when both amounts are known to be zero: an unknown amount is
    never read as zero."""
    def same(p: Posting) -> tuple:
        return p.account, p.contact, p.amount, p.native, p.currency

    cancelled = Counter(map(same, plus)) & Counter(map(same, minus))

    def left(postings: list[Posting]) -> list[Posting]:
        pending, out = cancelled.copy(), []
        for p in postings:
            if pending[same(p)]:
                pending[same(p)] -= 1
            else:
                out.append(p)
        return out

    plus, minus = left(plus), left(minus)
    net: dict[tuple[str, str | None], Decimal] = defaultdict(lambda: ZERO)
    native: dict[tuple[str, str | None], Decimal] = defaultdict(lambda: ZERO)
    currencies: dict[tuple[str, str | None], set[str | None]] = defaultdict(set)
    for sign, postings in ((1, plus), (-1, minus)):
        for p in postings:
            net[(p.account, p.contact)] += sign * p.amount
            native[(p.account, p.contact)] += sign * p.native
            currencies[(p.account, p.contact)].add(p.currency)
    out = []
    for (account, contact), amount in sorted(net.items(), key=lambda kv: (kv[0][0], kv[0][1] or "")):
        stated = currencies[(account, contact)]
        currency = next(iter(stated)) if len(stated) == 1 else None
        if amount or currency is None or native[(account, contact)]:
            out.append(Posting(record, part, on, account, amount, contact, document=document,
                               native=native[(account, contact)] if currency else ZERO, currency=currency))
    return out


def _document_postings(book: Book, doc: Document) -> list[Posting]:
    """What Celerp books for a posted document: each net and tax converted from the running
    total at the document's rate, the converted total on the customer or supplier."""
    sign = PARTY_SIGN[doc.doc_type]
    parts = iter(split_to_base([x for ln in doc.lines for x in (ln.net, *(t.amount for t in ln.taxes))],
                               doc.rate, book.base))
    out: list[Posting] = []
    for ln in doc.lines:
        out.append(Posting(doc.key, "document", doc.date, ln.account, -sign * next(parts),
                           description=ln.description, document=doc.key, native=-sign * ln.net, currency=doc.currency))
        for x in ln.taxes:
            if tax := next(parts):
                out.append(Posting(doc.key, "document", doc.date, book.tax_account_for(x.code), -sign * tax,
                                   document=doc.key, native=-sign * x.amount, currency=doc.currency))
    party = book.party_account(doc.doc_type)
    out.append(Posting(doc.key, "document", doc.date, party, -money_total(p.amount for p in out), doc.contact,
                       document=doc.key, native=sign * doc.total, currency=doc.currency))
    difference = _note_difference(book, doc)
    # Tax the customer withheld settles the document from its account at the document's rate.
    for account, amount in doc.withheld.items():
        held = round_money(amount * (doc.rate or 1), book.base)
        out += [Posting(doc.key, "document", doc.date, account, sign * held, document=doc.key, native=sign * amount,
                        currency=doc.currency),
                Posting(doc.key, "document", doc.date, party, -sign * held, doc.contact, document=doc.key,
                        native=-sign * amount, currency=doc.currency)]
    return out + difference


def _note_difference(book: Book, note: Document) -> list[Posting]:
    """A note relieves each document it applies to at that document's rate; the difference
    from the note's own converted amount is an exchange difference on the customer balance."""
    sign = PARTY_SIGN[note.doc_type]
    out: list[Posting] = []
    for key, amount in note.applications.items():
        target = book.documents[key]
        difference = sign * (round_money(amount * note.rate, book.base) - round_money(amount * target.rate, book.base))
        if difference:
            out += [Posting(note.key, "fx", note.date, book.party_account(note.doc_type), -difference, note.contact,
                            document=key, currency=note.currency),
                    Posting(note.key, "fx", note.date, book.fx_account, difference, document=key, currency=note.currency)]
    return out


def _settlement_postings(book: Book, s: Settlement) -> list[Posting]:
    """Per allocation, the paying account moves at the settlement's rate and the document is
    relieved at its own. A credit the contact holds pays from their own balance."""
    bank_sign = 1 if s.kind == "receipt" else -1
    out: list[Posting] = []
    for key, amount in s.allocations:
        doc = book.documents[key]
        relieved = round_money(amount * doc.rate, book.base)
        moved = round_money(amount * s.rate, book.base)
        payer = s.contact if s.bank in _party(book, doc.doc_type) else None
        out += [Posting(s.key, "settlement", s.date, book.party_account(doc.doc_type), -bank_sign * relieved,
                        s.contact, document=key, native=-bank_sign * amount, currency=s.currency),
                Posting(s.key, "settlement", s.date, s.bank, bank_sign * moved, payer, document=key,
                        native=bank_sign * amount, currency=s.currency)]
        if moved != relieved:
            out.append(Posting(s.key, "fx", s.date, book.fx_account, -bank_sign * (moved - relieved), document=key,
                               currency=s.currency))
    return out


def _rate(base: Decimal, foreign: Decimal | None) -> Decimal | None:
    if not foreign or not base:
        return None
    return implied_rate(base, foreign)


def _document_journal(book: Book, j: GLJournal) -> Document | None:
    """The posted document a document journal books, with its rate set from the journal's
    customer or supplier line. None when the journal books no document the export lists."""
    if j.kind not in DOCUMENT_KINDS:
        return None
    doc = book.documents.get(j.document) if j.document else \
        find_document(book, j.kind.startswith("receivable"), j.invoice, j.contact,
                      frozenset({DOCUMENT_KIND_TYPES[j.kind]}))
    if doc is None or doc.status != "posted" or doc.journal is not None:
        return None
    party = [ln for ln in j.lines if ln.account in _party(book, doc.doc_type)]
    if len(party) != 1:
        return None
    if not book.is_foreign(doc.currency):
        rate = Decimal(1)
    else:
        rate = _rate(party[0].amount, party[0].foreign) if party[0].currency == doc.currency else None
    if rate is None:
        return None
    doc.rate, doc.journal = rate, j.key
    return doc


def _settlement(book: Book, j: GLJournal, owing: dict[str, Decimal]) -> Settlement | None:
    """A receipt or payment journal settling carried invoices or bills of one contact and
    currency from one bank account in that currency or the base currency, or from a credit
    the contact holds on their own account, each within what is still owed on it, its foreign
    amounts stated in the journal's own currency. What the journal did not apply stays on the
    contact."""
    kind = SETTLEMENT_KINDS.get(j.kind)
    if kind is None or not j.settles:
        return None
    doc_type = "invoice" if kind == "receipt" else "bill"
    docs = [book.documents.get(k) for k in j.settles]
    if any(d is None or d.journal is None or d.doc_type != doc_type for d in docs):
        return None
    contact, currency = docs[0].contact, docs[0].currency
    if any(d.contact != contact or d.currency != currency for d in docs):
        return None
    banks = [ln for ln in j.lines if book.accounts[ln.account].control in MONEY_CONTROLS]
    party = [ln for ln in j.lines if ln.account in _party(book, doc_type)]
    if not banks and len(party) == 2:
        # A credit the contact holds pays the document: the paying line is on their own account.
        sign = 1 if kind == "receipt" else -1
        banks, party = [ln for ln in party if sign * ln.amount > 0], [ln for ln in party if sign * ln.amount < 0]
    if len(banks) != 1 or len(party) != 1:
        return None
    bank: GLLine = banks[0]
    bank_currency = book.accounts[bank.account].currency or book.base
    if bank_currency not in (book.base, currency):
        return None
    foreign = book.is_foreign(currency)
    # A line's foreign amount is read only in the currency the line states. A foreign bank moves only by
    # the amount the source states on it in its own currency, never one derived from the allocation;
    # else the journal is carried as the journal it is.
    bank_stated = bank.currency == bank_currency and bank.foreign is not None
    party_stated = foreign and party[0].currency == currency and party[0].foreign is not None
    if book.is_foreign(bank_currency) and not bank_stated:
        return None
    allocations = []
    for doc, amount in zip(docs, j.settles.values()):
        if amount is None:
            # The whole customer or supplier line, which then settles one document only.
            if len(docs) != 1 or (foreign and not party_stated):
                return None
            amount = abs(party[0].foreign if foreign else party[0].amount)
        if not 0 < amount <= owing[doc.key]:
            return None
        allocations.append((doc.key, amount))
    total = money_total(a for _, a in allocations)
    if not foreign:
        rate = Decimal(1)
    elif bank.currency == currency and bank.foreign is not None:
        rate = _rate(bank.amount, bank.foreign)
    elif j.settled_base is not None:
        # A base currency bank line can differ from what the source applied: an amount left on the
        # contact or a write-off line, which the journal's fallback carries.
        rate = _rate(j.settled_base, total)
    else:
        rate = _rate(bank.amount, total)
    if rate is None or (foreign and book.fx_account is None):
        return None
    for key, amount in allocations:
        owing[key] -= amount
    return Settlement(j.key, kind, j.date, contact, bank.account, currency, rate, tuple(allocations),
                      j.reference, j.source)


def _transfer(book: Book, j: GLJournal) -> Transfer | None:
    """A transfer journal between two bank accounts that Celerp moves at the same base amount:
    one side in the base currency, or both, and each side's amount stated in its account's currency."""
    if j.kind not in TRANSFER_KINDS or len(j.lines) != 2:
        return None
    out, into = sorted(j.lines, key=lambda ln: ln.amount)
    if any(book.accounts[ln.account].control != "bank" for ln in (out, into)) or out.amount != -into.amount:
        return None

    def native(ln: GLLine) -> Decimal:
        currency = book.accounts[ln.account].currency
        if not book.is_foreign(currency):
            return abs(ln.amount)
        return abs(ln.foreign) if currency == ln.currency and ln.foreign is not None else ZERO

    currencies = [book.accounts[ln.account].currency or book.base for ln in (out, into)]
    if book.base not in currencies or not (native(out) and native(into)):
        return None
    if currencies == [book.base, book.base] and native(out) != native(into):
        return None
    return Transfer(j.key, j.date, out.account, into.account, native(out), native(into), into.amount,
                    j.reference, next((ln.description for ln in j.lines if ln.description), ""))


def _states(book: Book, settlements: list[Settlement], keys: set[str]) -> dict[str, DocumentState]:
    """Paid and outstanding per document from the settlements and notes given."""
    paid: dict[str, Decimal] = defaultdict(lambda: ZERO)
    for key in keys:
        paid[key] += book.documents[key].withheld_total
    for s in settlements:
        for key, amount in s.allocations:
            paid[key] += amount
    for key in keys:
        for target, amount in book.documents[key].applications.items():
            paid[target] += amount
            paid[key] += amount
    states = {}
    for key in keys:
        outstanding = book.documents[key].total - paid[key]
        states[key] = DocumentState(paid[key], outstanding, "paid" if outstanding <= 0 else "awaiting_payment")
    return states


def _check_cutover(book: Book, cutover: date | None) -> date:
    if cutover is None:
        raise ScanError(t("migration.err_choose_cutover"))
    if book.journals and cutover < book.journals[0].date:
        raise ScanError(t("migration.err_cutover_before_first"))
    return cutover


def _carried(book: Book, ledger: Ledger, posted: list[str], cutover: date) -> set[str]:
    """Pre-cutover documents imported as themselves: those open at the cutover date, those a
    later settlement or note settles, and the notes applied to them."""
    pre = {k for k in posted if book.documents[k].date <= cutover}
    early = [s for s in ledger.settlements.values() if s.date <= cutover]
    carried = {k for k, state in _states(book, early, pre).items() if state.amount_outstanding != 0}
    carried |= {k for s in ledger.settlements.values() if s.date > cutover for k in s.documents}
    carried |= {k for n in posted if book.documents[n].date > cutover for k in book.documents[n].applications}
    carried &= pre
    # A settlement or a note is imported whole: carrying one of its documents carries the others.
    groups = [set(s.documents) for s in ledger.settlements.values()]
    groups += [{k, *book.documents[k].applications} for k in posted if book.documents[k].applications]
    linked: dict[str, list[int]] = defaultdict(list)
    for i, g in enumerate(groups):
        for k in g:
            linked[k].append(i)
    reached: set[int] = set()
    queue = list(carried)
    while queue:
        for i in linked[queue.pop()]:
            if i not in reached:
                reached.add(i)
                found = (groups[i] & pre) - carried
                carried |= found
                queue += found
    return carried


def _latest_rates(book: Book) -> None:
    """A foreign invoice or bill that posts nothing carries the latest rate the ledger booked
    for its currency on or before its date, else the earliest one booked after."""
    booked = sorted((d.date, d.rate, d.currency) for d in book.documents.values() if d.journal)
    for doc in book.documents.values():
        if doc.journal or not book.is_foreign(doc.currency):
            doc.rate = doc.rate if doc.journal else Decimal(1)
            continue
        same = [(on, rate) for on, rate, currency in booked if currency == doc.currency]
        before = [rate for on, rate in same if on <= doc.date]
        doc.rate = before[-1] if before else (same[0][1] if same else None)


def _link_notes(book: Book) -> None:
    """A note applies what its source says it applied; when the source names the document only by
    the note's reference, its whole total to that document: always an invoice (bill for a
    supplier's note) of its contact and currency."""
    for note in book.documents.values():
        if note.doc_type not in NOTE_TARGETS:
            continue
        applied = dict(note.applied)
        if not applied and note.reference and not book.notes_applied_as_stated:
            target = find_document(book, note.sales, note.reference, note.contact,
                                   frozenset({NOTE_TARGETS[note.doc_type]}))
            applied = {target.key: note.total} if target is not None else {}
        note.applications = {k: a for k, a in applied.items() if a > 0 and k in book.documents
                             and book.documents[k].doc_type == NOTE_TARGETS[note.doc_type]
                             and book.documents[k].contact == note.contact
                             and book.documents[k].currency == note.currency}


def build_ledger(book: Book, decisions: MigrationDecisions) -> Ledger:
    """The postings and imported records for one migration, from trial balances that state
    every account the ledger carries a balance in (steps.check_trial_balances)."""
    steps.check_trial_balances(book)
    cutover = _check_cutover(book, decisions.cutover_date) if decisions.mode == CIFMode.CUTOVER else None
    for doc in book.documents.values():
        doc.journal, doc.rate, doc.applications = None, None, {}
    _link_notes(book)
    ledger = Ledger(book, cutover)
    booked: dict[str, tuple[Document, list[Posting]]] = {}
    for j in book.journals:
        doc = _document_journal(book, j)
        if doc is not None:
            booked[j.key] = doc, _actual(book, j, doc.key, "document", doc.key)
    for doc in book.documents.values():
        # A note applies only to documents that post.
        doc.applications = {k: a for k, a in doc.applications.items()
                            if doc.journal and book.documents[k].journal}
    # A posted document is carried by the journal that posts it, or not at all: one without a
    # journal it could be matched to would leave the import, its coverage and every check made of
    # it as if the source never held it.
    for doc in sorted(book.documents.values(), key=lambda d: (d.date, d.key)):
        if doc.status == "posted" and not doc.journal:
            raise ScanError(t("migration.err_document_unposted", number=doc.number))
    _latest_rates(book)
    posted = [d.key for d in sorted(book.documents.values(), key=lambda d: (d.date, d.key)) if d.journal]
    owing = {k: book.documents[k].total - book.documents[k].withheld_total for k in posted}
    for k in posted:
        for target, amount in book.documents[k].applications.items():
            owing[target] -= amount
            owing[k] -= amount

    for j in book.journals:
        if j.key in booked:
            doc, actual = booked[j.key]
            predicted = _document_postings(book, doc)
            ledger.postings += predicted + _net(doc.key, "fallback", j.date, actual, predicted, doc.key)
        elif (s := _settlement(book, j, owing)) is not None:
            ledger.settlements[j.key] = s
            predicted = _settlement_postings(book, s)
            ledger.postings += predicted + _net(j.key, "fallback", j.date, _actual(book, j, j.key, "settlement"),
                                                predicted, s.documents[0])
        elif (tr := _transfer(book, j)) is not None:
            ledger.transfers[j.key] = tr
            ledger.postings += _actual(book, j, j.key, "transfer")
        else:
            ledger.journals[j.key] = j
            ledger.postings += _actual(book, j, j.key, "journal")

    ledger.states = _states(book, list(ledger.settlements.values()), set(posted))
    if cutover is None:
        carried = posted
    else:
        before = _carried(book, ledger, posted, cutover)
        carried = [k for k in posted if k in before or book.documents[k].date > cutover]
    unposted = [d.key for d in sorted(book.documents.values(), key=lambda d: (d.date, d.key))
                if not d.journal and d.status != "posted"
                and (cutover is None or d.date > cutover or d.status == "draft")]
    ledger.documents = [*carried, *unposted]

    if cutover is not None:
        ledger.opening = _net(ledger.opening_key, "opening", cutover, ledger.postings, ledger.imported_postings())
    _check_representable(book, ledger.opening + ledger.imported_postings())
    return ledger


def _check_representable(book: Book, postings: list[Posting]) -> None:
    """Celerp keeps a foreign amount only beside its books' amount: a posting on a foreign account
    stating an amount in that currency with none in the books' is refused, never migrated at zero.
    An opening balance on a foreign account whose amount in that currency the source does not state
    is refused by name, never migrated as zero."""
    for p in postings:
        currency = book.accounts[p.account].currency
        if p.part == "opening" and book.is_foreign(currency) and p.currency != currency:
            raise ScanError(t("migration.err_export_foreign_unstated", date=p.date.isoformat(),
                              account=f"{p.account} {book.accounts[p.account].name}", currency=currency))
        if not p.amount and p.native and book.is_foreign(currency) and p.currency == currency:
            raise ScanError(t("migration.err_export_foreign_only", date=p.date.isoformat(),
                              account=f"{p.account} {book.accounts[p.account].name}",
                              amount=money_text(p.native, currency), base=book.base))
