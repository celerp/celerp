# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""The payments on a foreign-currency Xero invoice or bill together clear exactly what the
document put on receivables or payables. Each payment converts at the document's rate and
rounds on its own, so the payment that settles the document clears what is left of it, and the
difference to the bank is a realised currency gain or loss, as Xero books it."""

from __future__ import annotations

import copy
import json
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from celerp.importers.adapters.exports.xero import read_xero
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
