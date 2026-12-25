# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""The payments on a foreign-currency Xero invoice or bill together clear exactly what the
document put on receivables or payables. Each payment converts at the document's rate and
rounds on its own, so the payment that settles the document clears what is left of it, and the
difference to the bank is a realised currency gain or loss, as Xero books it."""

from __future__ import annotations

import copy
import json
from collections import defaultdict
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

import pytest

from celerp.importers.adapters.base import MigrationDecisions
from celerp.importers.adapters.exports.ledger import build_ledger
from celerp.importers.adapters.exports.xero import read_xero
from celerp.importers.schema import CIFMode
from fixtures.manager_io.support import artifact
from fixtures.xero_snapshot import build
from fixtures.xero_snapshot.build import Books, Document, Line, Posting

ZERO = Decimal(0)


def _read(tmp_path, books, name="xero-snapshot.json"):
    path = tmp_path / name
    path.write_bytes(json.dumps(build.snapshot(books)).encode())
    return read_xero([artifact(path)])


def _line(amount: str) -> Line:
    return Line(None, "Goods", Decimal(1), Decimal(amount), "200", "Zero Rated Income", "North", "Beta")


def _on(book, account: str) -> Decimal:
    return sum((ln.amount for j in book.journals for ln in j.lines if ln.account == account), ZERO)


def test_xero_foreign_invoice_paid_in_two_halves_leaves_nothing_on_receivables(tmp_path):
    """100.00 USD at 1.26 puts 79.37 on receivables; each half of 50.00 converts to 39.68. Xero's
    second payment clears the 39.69 left and books 0.01 as a realised currency loss, so its trial
    balance shows receivables at the other customer's open 10.00 alone."""
    books = Books()
    doc = Document("INV-0001", "Sales invoice", "Keystone Imports Inc", "USD", date(2023, 1, 5), date(2023, 2, 5),
                   [_line("100.00")])
    books.issue(doc)
    assert books.journals[0].postings[-1].amount == Decimal("79.37")
    books.pay(doc, Decimal("50.00"), date(2023, 1, 10), "091")
    doc.paid += Decimal("50.00")
    doc.status = "Paid"
    # Xero's own postings for the settling payment, written out rather than taken from Books.pay.
    books.post(date(2023, 1, 20), "Receivable Payment",
               [Posting("091", Decimal("39.68"), doc.number, Decimal("50.00")),
                Posting("610", Decimal("-39.69"), doc.number, Decimal("-50.00")),
                Posting("499", Decimal("0.01"), "Currency gain")],
               reference=doc.number, contact=doc.contact, currency="USD", invoice=doc.number)
    books.issue(Document("INV-0002", "Sales invoice", "Abbott Joinery", "GBP", date(2023, 2, 1), date(2023, 3, 1),
                         [_line("10.00")]))
    assert books.balances(date(2023, 12, 31))["610"] == Decimal("10.00")

    book = _read(tmp_path, books)

    assert _on(book, "610") == Decimal("10.00")
    assert _on(book, "499") == Decimal("0.01")
    assert not book.unstated and not book.unexplained
    assert not [j for j in book.journals if j.source == "Xero balance adjustment"]


def test_xero_fixture_settling_payment_books_what_xero_books():
    """The fixture's own payments follow the same rule, so its trial balances are Xero's."""
    books = Books()
    doc = Document("INV-0001", "Sales invoice", "Keystone Imports Inc", "USD", date(2023, 1, 5), date(2023, 2, 5),
                   [_line("100.00")])
    books.issue(doc)
    books.pay(doc, Decimal("50.00"), date(2023, 1, 10), "091")
    books.pay(doc, Decimal("50.00"), date(2023, 1, 20), "091")
    assert [(p.account, p.amount) for p in books.journals[-1].postings] == [
        ("091", Decimal("39.68")), ("610", Decimal("-39.69")), ("499", Decimal("0.01"))]
    assert not books.balances(date(2023, 12, 31))["610"]


def _split(held: dict) -> tuple[dict, Decimal, Decimal]:
    """A fully paid foreign invoice's one payment and two parts of it that, converted one by one
    at the invoice's rate, clear a cent more or less than the whole does, yet bank the same."""
    def cents(value: Decimal) -> Decimal:
        return value.quantize(Decimal("0.01"), ROUND_HALF_UP)

    invoices = {i["InvoiceID"]: i for i in held["Invoices"]}
    for payment in held["Payments"]:
        invoice = invoices.get((payment.get("Invoice") or {}).get("InvoiceID"))
        if not invoice or invoice["CurrencyCode"] == build.BASE or invoice["Status"] != "PAID":
            continue
        total = Decimal(repr(payment["Amount"]))
        if total != Decimal(repr(invoice["Total"])):
            continue
        issued, paid = Decimal(repr(invoice["CurrencyRate"])), Decimal(repr(payment["CurrencyRate"]))
        for n in range(1, int(total * 100)):
            first = Decimal(n) / 100
            rest = total - first
            if (cents(first / issued) + cents(rest / issued) != cents(total / issued)
                    and cents(first / paid) + cents(rest / paid) == cents(total / paid)):
                return payment, first, rest
    raise AssertionError("the fixture has no fully paid foreign invoice to split")


def _adjustments(book) -> dict:
    return {j.date: sorted((ln.account, ln.amount) for ln in j.lines) for j in book.journals
            if j.source == "Xero balance adjustment"}


def test_xero_foreign_payment_split_in_two_changes_nothing_but_the_payment(tmp_path, monkeypatch):
    """One payment recorded as two on the same day at the same rate leaves Xero's trial balance as
    it was. The read adjusts nothing more for it, and every settled foreign document's payments
    clear exactly what the document posted."""
    books = build.simulate()
    before = _read(tmp_path, books, "whole.json")
    held = build.records(books)
    payment, first, rest = _split(held)
    second = copy.deepcopy(payment)
    payment["Amount"], second["Amount"] = float(first), float(rest)
    second["PaymentID"] = payment["PaymentID"][:-4] + "ffff"
    held["Payments"].append(second)
    monkeypatch.setattr(build, "records", lambda books=None: held)

    after = _read(tmp_path, books, "split.json")

    assert _adjustments(after) == _adjustments(before)
    assert not after.unexplained and dict(after.unstated) == dict(before.unstated)
    noted = {key for doc in after.documents.values() for key in doc.applied} | {
        doc.key for doc in after.documents.values() if doc.applied}
    settled = {doc.key: doc for doc in after.documents.values()
               if doc.status == "posted" and doc.currency != after.base and not doc.amount_due
               and doc.key not in noted}
    posted = {j.document: sum(ln.amount for ln in j.lines if ln.account == after.party_account(settled[j.document].doc_type))
              for j in after.journals if j.document in settled}
    cleared: dict[str, list[Decimal]] = {}
    for j in after.journals:
        for key in j.settles or {}:
            if key in settled:
                cleared.setdefault(key, []).append(
                    sum(ln.amount for ln in j.lines if ln.account == after.party_account(settled[key].doc_type)))
    assert len(cleared) > 5 and max(len(parts) for parts in cleared.values()) >= 2
    assert {key: -sum(parts) for key, parts in cleared.items()} == {key: posted[key] for key in cleared}


def _prepaid_and_allocated(books: Books) -> tuple[Document, Decimal, Decimal]:
    """A 100.00 USD invoice issued in January at 1.26 (79.37) and a 100.00 USD prepayment received
    in March at 1.28 (78.13), allocated to it in full on the 15th. Xero's own postings for the
    allocation are written out rather than taken from Books.allocate: each side clears at its
    own rate and the 1.24 between them is a realised currency gain."""
    doc = Document("INV-0001", "Sales invoice", "Keystone Imports Inc", "USD", date(2023, 1, 5), date(2023, 2, 5),
                   [_line("100.00")])
    books.issue(doc)
    owed, received = Decimal("79.37"), Decimal("78.13")
    assert books.journals[-1].postings[-1].amount == owed
    pre = books.post(date(2023, 3, 10), "Receivable Prepayment",
                     [Posting("091", received, "Prepayment", Decimal("100.00")),
                      Posting("610", -received, "Prepayment", Decimal("-100.00"))],
                     reference="prepaid", contact=doc.contact, currency="USD")
    books.allocations.append((pre.number, doc.number, Decimal("100.00"), date(2023, 3, 15)))
    doc.paid = doc.total
    doc.status = "Paid"
    books.post(date(2023, 3, 15), "Receivable Allocation",
               [Posting("610", received - owed, "Currency gain"), Posting("499", owed - received, "Currency gain")],
               contact=doc.contact)
    return doc, owed, received


def _nothing_left_to_the_trial_balance(book) -> None:
    assert not book.unstated and not book.unexplained
    assert not [j for j in book.journals if j.source == "Xero balance adjustment"]


def test_xero_foreign_prepayment_allocated_at_another_rate_leaves_nothing_on_receivables(tmp_path):
    books = Books()
    _, owed, received = _prepaid_and_allocated(books)
    assert books.balances(date(2023, 12, 31))["610"] == 0

    book = _read(tmp_path, books)

    assert _on(book, "610") == 0
    assert _on(book, "499") == owed - received
    _nothing_left_to_the_trial_balance(book)


def test_xero_foreign_prepayment_allocated_at_another_rate_imports_beside_an_open_invoice(tmp_path):
    """Another customer owes a base currency invoice, so Xero's report lists receivables: the
    book is a consistent Xero book and is read, not refused."""
    books = Books()
    _, owed, received = _prepaid_and_allocated(books)
    books.issue(Document("INV-0002", "Sales invoice", "Abbott Joinery", "GBP", date(2023, 2, 1), date(2023, 3, 1),
                         [_line("10.00")]))
    assert books.balances(date(2023, 12, 31))["610"] == Decimal("10.00")

    book = _read(tmp_path, books)

    assert _on(book, "610") == Decimal("10.00")
    assert _on(book, "499") == owed - received
    _nothing_left_to_the_trial_balance(book)


def test_xero_foreign_credit_note_allocated_at_another_rate_leaves_nothing_on_receivables(tmp_path):
    """A 40.00 USD credit note raised in March at 1.28 (31.25) is allocated to the January invoice,
    where 40.00 USD is 31.75: Xero books the 0.50 between them when it allocates. The 60.00 USD
    that settles the invoice then clears the 47.62 left of it and banks 46.88."""
    books = Books()
    doc = Document("INV-0001", "Sales invoice", "Keystone Imports Inc", "USD", date(2023, 1, 5), date(2023, 2, 5),
                   [_line("100.00")])
    books.issue(doc)
    note = Document("CN-0001", "Sales credit note", doc.contact, "USD", date(2023, 3, 10), date(2023, 3, 10),
                    [_line("40.00")], reference=doc.number)
    books.issue(note)
    assert books.journals[-1].postings[-1].amount == Decimal("-31.25")
    note.paid, note.status = note.total, "Paid"
    books.post(date(2023, 3, 10), "Receivable Allocation",
               [Posting("610", Decimal("-0.50"), "Currency gain"), Posting("499", Decimal("0.50"), "Currency gain")],
               contact=doc.contact)
    doc.paid, doc.status = doc.total, "Paid"
    books.post(date(2023, 3, 20), "Receivable Payment",
               [Posting("091", Decimal("46.88"), doc.number, Decimal("60.00")),
                Posting("610", Decimal("-47.62"), doc.number, Decimal("-60.00")),
                Posting("499", Decimal("0.74"), "Currency gain")],
               reference=doc.number, contact=doc.contact, currency="USD", invoice=doc.number)
    assert books.balances(date(2023, 12, 31))["610"] == 0

    book = _read(tmp_path, books)

    assert _on(book, "610") == 0
    assert _on(book, "499") == Decimal("1.24")
    _nothing_left_to_the_trial_balance(book)


def test_xero_fixture_allocation_books_what_xero_books():
    """The fixture's own allocations follow the same rule, so its trial balances are Xero's."""
    books = Books()
    doc = Document("INV-0001", "Sales invoice", "Keystone Imports Inc", "USD", date(2023, 1, 5), date(2023, 2, 5),
                   [_line("100.00")])
    books.issue(doc)
    note = Document("CN-0001", "Sales credit note", doc.contact, "USD", date(2023, 3, 10), date(2023, 3, 10),
                    [_line("40.00")], reference=doc.number)
    books.issue(note)
    books.allocate(note, doc, Decimal("40.00"), date(2023, 3, 10))
    assert [(p.account, p.amount) for p in books.journals[-1].postings] == [
        ("610", Decimal("31.25")), ("610", Decimal("-31.75")), ("499", Decimal("0.50"))]
    pre = books.post(date(2023, 3, 12), "Receivable Prepayment",
                     [Posting("091", Decimal("46.88"), "Prepayment", Decimal("60.00")),
                      Posting("610", Decimal("-46.88"), "Prepayment", Decimal("-60.00"))],
                     reference="prepaid", contact=doc.contact, currency="USD")
    books.allocate(pre, doc, Decimal("60.00"), date(2023, 3, 15))
    assert [(p.account, p.amount) for p in books.journals[-1].postings] == [
        ("610", Decimal("46.88")), ("610", Decimal("-47.62")), ("499", Decimal("0.74"))]
    assert (note.status, doc.status, books.credit_left(pre)) == ("Paid", "Paid", 0)
    assert not books.balances(date(2023, 12, 31))["610"]


def _states(book, mode=CIFMode.FULL_HISTORY, cutover=None):
    ledger = build_ledger(book, MigrationDecisions(mode=mode, cutover_date=cutover))
    return ledger, {book.documents[key].number: state for key, state in ledger.states.items()}


def _settled_by_credit(ledger, book, number: str) -> list[tuple[str, str, Decimal]]:
    """The settlements of the document paid from the contact's own account: kind, account, amount."""
    key = next(d.key for d in book.documents.values() if d.number == number)
    return [(s.kind, s.bank, amount) for s in ledger.imported_settlements() for k, amount in s.allocations
            if k == key and s.bank == book.party_account(book.documents[key].doc_type)]


@pytest.mark.parametrize("kind,account,settles", [("Sales invoice", "610", "receipt"), ("Bill", "800", "payment")])
@pytest.mark.parametrize("allocated", ["100.00", "40.00"])
def test_xero_document_paid_by_a_prepayment_imports_as_open_as_xero_shows_it(tmp_path, kind, account, settles,
                                                                           allocated):
    """A base currency invoice or bill of 100.00 that Xero paid, in full or in part, from the
    contact's prepayment imports with what Xero shows as still due, settled from the contact's
    credit. Coverage has nothing to say about it: nothing is left for the user to apply."""
    books = Books()
    doc = Document("DOC-0001", kind, "Abbott Joinery", "GBP", date(2023, 2, 1), date(2023, 3, 1), [_line("100.00")])
    books.issue(doc)
    pre = books.prepay(doc.contact, doc.sales, Decimal("100.00"), date(2023, 1, 20), "090")
    books.allocate(pre, doc, Decimal(allocated), date(2023, 2, 5))
    due = Decimal("100.00") - Decimal(allocated)

    book = _read(tmp_path, books)
    ledger, states = _states(book)

    assert next(d for d in book.documents.values() if d.number == doc.number).amount_due == due
    assert (states[doc.number].amount_outstanding, states[doc.number].status) == (
        due, "awaiting_payment" if due else "paid")
    assert _settled_by_credit(ledger, book, doc.number) == [(settles, account, Decimal(allocated))]
    assert not [name for name in book.skipped if "allocation" in name.lower()]
    assert _on(book, account) == 0
    _nothing_left_to_the_trial_balance(book)


def test_xero_foreign_document_paid_by_a_prepayment_imports_paid(tmp_path):
    """The foreign prepayment allocated at another rate settles its invoice as well: the invoice
    imports paid, the credit's side at its own rate, the difference a realised currency gain."""
    books = Books()
    doc, owed, received = _prepaid_and_allocated(books)

    book = _read(tmp_path, books)
    ledger, states = _states(book)

    assert (states[doc.number].amount_outstanding, states[doc.number].status) == (0, "paid")
    assert _settled_by_credit(ledger, book, doc.number) == [("receipt", "610", Decimal("100.00"))]
    posted = defaultdict(lambda: ZERO)
    for p in ledger.imported_postings():
        posted[p.account] += p.amount
    assert (posted["610"], posted["499"]) == (0, owed - received)


def test_xero_every_document_imports_as_open_as_xero_shows_it(tmp_path):
    """Across the whole fixture, payments, credit notes, overpayments and prepayments included,
    every posted invoice and bill imports with exactly what Xero shows as still due."""
    books = build.every_kind(build.simulate())
    assert books.allocations

    book = _read(tmp_path, books)
    ledger, _ = _states(book)

    checked = {key: (state.amount_outstanding, book.documents[key].amount_due) for key, state in ledger.states.items()
               if book.documents[key].doc_type in ("invoice", "bill")}
    assert len(checked) > len(books.allocations)
    assert {key: pair for key, pair in checked.items() if pair[0] != pair[1]} == {}


def test_xero_document_paid_before_the_cutover_by_a_prepayment_is_not_carried_open(tmp_path):
    """Importing from a cutover date after the allocation, the invoice the prepayment paid is not
    brought over as an open invoice."""
    books = Books()
    doc = Document("INV-0001", "Sales invoice", "Abbott Joinery", "GBP", date(2023, 2, 1), date(2023, 3, 1),
                   [_line("100.00")])
    books.issue(doc)
    pre = books.prepay(doc.contact, True, Decimal("100.00"), date(2023, 1, 20), "090")
    books.allocate(pre, doc, Decimal("100.00"), date(2023, 2, 5))
    books.issue(Document("INV-0002", "Sales invoice", "Abbott Joinery", "GBP", date(2023, 6, 1), date(2023, 7, 1),
                         [_line("10.00")]))

    book = _read(tmp_path, books)
    ledger, states = _states(book, CIFMode.CUTOVER, date(2023, 3, 31))

    key = next(d.key for d in book.documents.values() if d.number == doc.number)
    assert states[doc.number].status == "paid"
    assert key not in ledger.documents
