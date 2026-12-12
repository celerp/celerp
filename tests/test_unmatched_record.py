# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Recording an unmatched online payment on an invoice the person chooses, from
Settings > Payments, and putting it back by deleting it from the invoice."""

from __future__ import annotations

import datetime

import pytest

from celerp.services.permissions import missing_permission_text
from test_payments_stripe import BOOKS, PAID, _company_id, _doc_state, _h, _payable_invoice, _register
from ui.i18n import refusal_text
from test_payments_stripe import payments_on  # noqa: F401  (fixture)


REFUSED = {
    "currency": "This invoice is in another currency than the payment.",
    "too_small": "This invoice owes less than the payment.",
    "paid": "This invoice is already paid.",
}


def _refused(reason: str) -> dict:
    """The detail a refused unmatched payment answers with: the reason's keyed refusal."""
    from celerp.accounting_roles import catalog_refusal
    return {**catalog_refusal(f"pay.unmatched_refused_{reason}"), "reason": reason}


async def _park(cid: str, reference: str = "pi_lost", amount_minor: int = 107000, currency: str = "usd",
                *, refund: bool = False) -> None:
    """An online payment for an invoice that no longer exists, kept among the
    unmatched payments, with a refund of 100.00 kept with it when *refund*."""
    from celerp.services.payments import receive_payment, receive_refund
    assert await receive_payment({"company_id": cid, "entity_id": "doc:deleted", "reference": reference,
                                  "amount_minor": amount_minor, "currency": currency,
                                  "paid_at": PAID.isoformat(), "context": BOOKS, "managed": True}) is True
    if refund:
        assert await receive_refund({
            "company_id": cid, "entity_id": "doc:deleted", "reference": reference, "refund_id": "re_lost",
            "transition": "applied", "cycle": 1, "amount_minor": 10000, "currency": currency,
            "occurred_at": (PAID + datetime.timedelta(days=1)).isoformat(), "context": BOOKS}) is True


async def _listed(client, tok) -> list[str]:
    return [p["reference"] for p in (await client.get("/payments/unmatched", headers=_h(tok))).json()["items"]]


def _record(client, tok, eid, reference="pi_lost"):
    return client.post("/payments/unmatched/record", headers=_h(tok),
                       json={"reference": reference, "entity_id": eid})


@pytest.mark.asyncio
async def test_an_unmatched_payment_recorded_on_an_invoice_leaves_the_list_and_pays_it(client, session, payments_on):
    tok = await _register(client)
    cid = _company_id(tok)
    eid, _ = await _payable_invoice(client, tok)
    await _park(cid, refund=True)
    assert await _listed(client, tok) == ["pi_lost"]

    r = await _record(client, tok, eid)

    assert r.status_code == 200, r.text
    assert await _listed(client, tok) == []
    doc = await _doc_state(client, tok, eid)
    [payment] = doc["payments"]
    assert (payment["reference"], payment["method"], payment["amount"]) == ("pi_lost", "stripe", 1070.0)
    assert payment["payment_date"] == PAID.date().isoformat()
    # The refund kept with it is applied in the same transaction.
    assert payment.get("refunded")
    assert (await client.get("/payments/unmatched", headers=_h(tok))).json()["refunds"] == []
    assert doc["amount_outstanding"] == 100.0


@pytest.mark.asyncio
async def test_recording_it_twice_changes_nothing(client, session, payments_on):
    tok = await _register(client)
    eid, _ = await _payable_invoice(client, tok)
    await _park(_company_id(tok))
    assert (await _record(client, tok, eid)).status_code == 200
    before = await _doc_state(client, tok, eid)

    r = await _record(client, tok, eid)

    assert r.status_code == 200, r.text
    after = await _doc_state(client, tok, eid)
    assert after["payments"] == before["payments"] and after["version"] == before["version"]


@pytest.mark.asyncio
async def test_a_later_delivery_of_it_and_of_its_refund_go_to_the_chosen_invoice(client, session, payments_on):
    """Cloud delivers again after a System Recovery, and Stripe reports refunds: they
    go to the invoice a person chose, never back on the list or onto a second invoice."""
    from celerp.services.payments import receive_payment, receive_refund
    tok = await _register(client)
    cid = _company_id(tok)
    eid, _ = await _payable_invoice(client, tok)
    other, _ = await _payable_invoice(client, tok)
    await _park(cid)
    assert (await _record(client, tok, eid)).status_code == 200

    assert await receive_payment({"company_id": cid, "entity_id": other, "reference": "pi_lost",
                                  "amount_minor": 107000, "currency": "usd", "paid_at": PAID.isoformat(),
                                  "context": BOOKS, "managed": True}) is True
    assert await receive_refund({
        "company_id": cid, "entity_id": "doc:deleted", "reference": "pi_lost", "refund_id": "re_later",
        "transition": "applied", "cycle": 1, "amount_minor": 5000, "currency": "usd",
        "occurred_at": (PAID + datetime.timedelta(days=2)).isoformat(), "context": BOOKS}) is True

    assert not (await _doc_state(client, tok, other)).get("payments")
    assert (await _doc_state(client, tok, eid))["amount_outstanding"] == 50.0
    body = (await client.get("/payments/unmatched", headers=_h(tok))).json()
    assert body == {"items": [], "refunds": []}


@pytest.mark.asyncio
async def test_a_dispute_of_it_is_recorded_on_the_chosen_invoice(client, session, payments_on):
    """Stripe reports a dispute of the payment for the invoice it was made for: it is
    recorded on the payment on the invoice a person chose."""
    from celerp.services.payments import receive_dispute
    tok = await _register(client)
    cid = _company_id(tok)
    eid, _ = await _payable_invoice(client, tok)
    await _park(cid)
    assert (await _record(client, tok, eid)).status_code == 200
    assert await receive_dispute({
        "company_id": cid, "entity_id": "doc:deleted", "reference": "pi_lost", "dispute_id": "dp_lost",
        "state": "created", "outcome": None, "amount_minor": 5000, "currency": "usd",
        "occurred_at": (PAID + datetime.timedelta(days=2)).isoformat()}) is True
    [payment] = (await _doc_state(client, tok, eid))["payments"]
    assert [(k, v["amount_minor"]) for k, v in payment["disputes"].items()] == [("dp_lost", 5000)]


@pytest.mark.asyncio
async def test_a_refund_of_it_gives_the_money_back_on_the_books_it_was_recorded_on(client, session, payments_on):
    """The company's Stripe deposit account changed after the payment: a refund delivered
    with the payment page's books of the day still gives the money back on the account
    the payment was recorded on."""
    from celerp.services.payments import receive_refund
    tok = await _register(client)
    cid = _company_id(tok)
    eid, _ = await _payable_invoice(client, tok)
    await _park(cid)
    assert (await _record(client, tok, eid)).status_code == 200
    assert await receive_refund({
        "company_id": cid, "entity_id": "doc:deleted", "reference": "pi_lost", "refund_id": "re_books",
        "transition": "applied", "cycle": 1, "amount_minor": 5000, "currency": "usd",
        "occurred_at": (PAID + datetime.timedelta(days=2)).isoformat(),
        "context": {**BOOKS, "deposit_account": "1110"}}) is True
    assert (await _doc_state(client, tok, eid))["amount_outstanding"] == 50.0
    assert (await client.get("/payments/unmatched", headers=_h(tok))).json() == {"items": [], "refunds": []}


@pytest.mark.parametrize("reason", ["currency", "too_small", "paid"])
@pytest.mark.asyncio
async def test_an_invoice_that_cannot_take_it_is_refused_with_the_reason_and_the_row_stays(
        client, session, payments_on, reason):
    tok = await _register(client)
    eid, _ = await _payable_invoice(client, tok)
    if reason == "paid":
        assert (await client.post(f"/docs/{eid}/payment", headers=_h(tok), json={
            "amount": 1070.0, "payment_date": "2026-07-13", "bank_account": "1111"})).status_code == 200
    await _park(_company_id(tok), amount_minor=200000 if reason == "too_small" else 107000,
                currency="eur" if reason == "currency" else "usd")
    before = await _doc_state(client, tok, eid)

    r = await _record(client, tok, eid)

    assert r.status_code == 409
    assert r.json()["detail"] == _refused(reason)
    assert r.json()["detail"]["message"] == REFUSED[reason]
    assert await _listed(client, tok) == ["pi_lost"]
    assert (await _doc_state(client, tok, eid)).get("payments") == before.get("payments")


@pytest.mark.asyncio
async def test_one_kept_without_the_time_it_was_paid_is_refused_not_dated_when_it_arrived(
        client, session, payments_on):
    """The day a payment counts from is when Stripe reported it paid; when that was never
    reported, recording it is refused with the reason, never dated the day it arrived."""
    from celerp.services.payments import receive_payment
    tok = await _register(client)
    eid, _ = await _payable_invoice(client, tok)
    assert await receive_payment({"company_id": _company_id(tok), "entity_id": "doc:deleted",
                                  "reference": "pi_lost", "amount_minor": 107000, "currency": "usd",
                                  "context": BOOKS, "managed": True}) is True
    before = await _doc_state(client, tok, eid)

    r = await _record(client, tok, eid)

    assert r.status_code == 409
    assert r.json()["detail"] == _refused("no_paid_time")
    assert await _listed(client, tok) == ["pi_lost"]
    assert (await _doc_state(client, tok, eid)).get("payments") == before.get("payments")


@pytest.mark.asyncio
async def test_one_kept_before_its_settlement_is_dated_when_a_later_delivery_names_it(
        client, session, payments_on):
    """A payment kept with no settlement time stays listed as pending; a later delivery that
    names when Stripe settled it dates it, and only then can a person record it, on that day."""
    from celerp.services.payments import receive_payment
    tok = await _register(client)
    eid, _ = await _payable_invoice(client, tok)
    delivery = {"company_id": _company_id(tok), "entity_id": "doc:deleted", "reference": "pi_lost",
                "amount_minor": 107000, "currency": "usd", "context": BOOKS, "managed": True}
    assert await receive_payment(delivery) is True
    assert (await _record(client, tok, eid)).status_code == 409
    assert await receive_payment({**delivery, "paid_at": PAID.isoformat()}) is True
    assert await receive_payment(delivery) is True  # a copy without the time keeps the date
    assert await _listed(client, tok) == ["pi_lost"]

    r = await _record(client, tok, eid)

    assert r.status_code == 200, r.text
    (payment,) = (await _doc_state(client, tok, eid))["payments"]
    assert (payment["reference"], payment["payment_date"]) == ("pi_lost", PAID.date().isoformat())


def _set_paid_on(client, tok, paid_on, reference="pi_lost"):
    return client.post("/payments/unmatched/paid-date", headers=_h(tok),
                       json={"reference": reference, "paid_on": paid_on})


async def _undated(client, tok) -> tuple[str, dict]:
    """A payable invoice and the delivery of a payment kept with no time it was paid
    (an earlier release kept one when Stripe had not settled it yet), listed with the
    next step: set the day it was paid."""
    from celerp.services.payments import receive_payment
    eid, _ = await _payable_invoice(client, tok)
    delivery = {"company_id": _company_id(tok), "entity_id": "doc:deleted", "reference": "pi_lost",
                "amount_minor": 107000, "currency": "usd", "paid_at": None, "context": BOOKS, "managed": True}
    assert await receive_payment(delivery) is True
    (item,) = (await client.get("/payments/unmatched", headers=_h(tok))).json()["items"]
    assert (item["paid_on"], item["action"], item["paid_on_set_by_person"]) == (None, "set_paid_date", False)
    return eid, delivery


@pytest.mark.asyncio
async def test_a_person_dates_one_stripe_never_dated_and_then_records_it_on_that_day(client, session, payments_on):
    tok = await _register(client)
    eid, _ = await _undated(client, tok)

    r = await _set_paid_on(client, tok, "2026-07-10")
    assert r.status_code == 200, r.text
    (item,) = (await client.get("/payments/unmatched", headers=_h(tok))).json()["items"]
    assert (item["paid_on"], item["action"], item["paid_on_set_by_person"]) == ("2026-07-10", None, True)

    assert (await _record(client, tok, eid)).status_code == 200
    (payment,) = (await _doc_state(client, tok, eid))["payments"]
    assert (payment["reference"], payment["payment_date"]) == ("pi_lost", "2026-07-10")


@pytest.mark.asyncio
async def test_a_day_a_person_set_is_undone_by_clearing_it_and_never_set_after_today(client, session, payments_on):
    tok = await _register(client)
    eid, _ = await _undated(client, tok)
    future = (datetime.date.today() + datetime.timedelta(days=2)).isoformat()

    r = await _set_paid_on(client, tok, future)
    assert r.status_code == 409 and r.json()["detail"] == _refused("paid_in_future")
    assert (await _set_paid_on(client, tok, "2026-07-10")).status_code == 200
    assert (await _set_paid_on(client, tok, None)).status_code == 200

    (item,) = (await client.get("/payments/unmatched", headers=_h(tok))).json()["items"]
    assert (item["paid_on"], item["action"], item["paid_on_set_by_person"]) == (None, "set_paid_date", False)
    assert (await _record(client, tok, eid)).json()["detail"] == _refused("no_paid_time")


@pytest.mark.asyncio
async def test_a_day_inside_the_opening_balances_is_refused_as_already_held_by_them(client, session, payments_on):
    # The opening balances already hold what was paid on or before their date, as the Stripe
    # balance and payouts count it: recording the payment on such a day would count it twice.
    tok = await _register(client)
    eid, _ = await _undated(client, tok)
    assert (await client.patch("/companies/me/books", headers=_h(tok),
                               json={"opening_balance_date": "2026-07-10"})).status_code == 200

    r = await _set_paid_on(client, tok, "2026-07-10")
    assert r.status_code == 409 and r.json()["detail"] == _refused("paid_in_opening")
    assert (await _set_paid_on(client, tok, "2026-07-11")).status_code == 200


@pytest.mark.asyncio
async def test_a_delivered_payment_paid_inside_the_opening_balances_is_kept_off_the_books(client, session, payments_on):
    # The boundary lives in the one primitive posting a Stripe payment, so a delivery for an
    # invoice is held to it exactly as a person recording the payment is: it is kept among
    # the unmatched payments, and recording it from there is refused for the same reason.
    from celerp.services.payments import receive_payment
    tok = await _register(client)
    eid, _ = await _payable_invoice(client, tok)
    assert (await client.patch("/companies/me/books", headers=_h(tok),
                               json={"opening_balance_date": "2026-07-20"})).status_code == 200
    assert PAID.date() < datetime.date(2026, 7, 20)

    assert await receive_payment({"company_id": _company_id(tok), "entity_id": eid, "reference": "pi_old",
                                  "amount_minor": 107000, "currency": "usd", "paid_at": PAID.isoformat(),
                                  "context": BOOKS, "managed": True}) is True

    assert not (await _doc_state(client, tok, eid)).get("payments")
    assert await _listed(client, tok) == ["pi_old"]
    r = await _record(client, tok, eid, reference="pi_old")
    assert r.status_code == 409 and r.json()["detail"] == _refused("paid_in_opening")


@pytest.mark.asyncio
async def test_a_day_the_opening_balances_came_to_hold_later_is_refused_when_recording(client, session, payments_on):
    tok = await _register(client)
    eid, _ = await _undated(client, tok)
    assert (await _set_paid_on(client, tok, "2026-07-10")).status_code == 200
    assert (await client.patch("/companies/me/books", headers=_h(tok),
                               json={"opening_balance_date": "2026-07-10"})).status_code == 200

    r = await _record(client, tok, eid)

    assert r.status_code == 409 and r.json()["detail"] == _refused("paid_in_opening")
    assert not (await _doc_state(client, tok, eid)).get("payments")


@pytest.mark.asyncio
async def test_a_time_stripe_reports_replaces_a_persons_day_and_cannot_be_changed(client, session, payments_on):
    from celerp.services.payments import receive_payment
    tok = await _register(client)
    eid, delivery = await _undated(client, tok)
    assert (await _set_paid_on(client, tok, "2026-07-01")).status_code == 200

    assert await receive_payment({**delivery, "paid_at": PAID.isoformat()}) is True
    assert await receive_payment(delivery) is True  # a copy without the time keeps Stripe's

    (item,) = (await client.get("/payments/unmatched", headers=_h(tok))).json()["items"]
    assert (item["paid_on"], item["action"], item["paid_on_set_by_person"]) == (
        PAID.date().isoformat(), None, False)
    r = await _set_paid_on(client, tok, "2026-07-01")
    assert r.status_code == 409 and r.json()["detail"] == _refused("paid_time_reported")


@pytest.mark.asyncio
async def test_a_role_without_record_payments_is_refused(client, session, payments_on):
    from sqlalchemy import update
    from celerp.models.accounting import UserCompany
    tok = await _register(client)
    eid, _ = await _payable_invoice(client, tok)
    await _park(_company_id(tok))
    await session.execute(update(UserCompany).values(role="viewer"))
    await session.commit()

    r = await _record(client, tok, eid)
    listed = await client.get(f"/payments/unmatched/invoices?reference=pi_lost", headers=_h(tok))

    assert r.status_code == 403 and refusal_text(r.json()["detail"]) == missing_permission_text("record_payments")
    assert listed.status_code == 403
    assert await _listed(client, tok) == ["pi_lost"]
    assert not (await _doc_state(client, tok, eid)).get("payments")


@pytest.mark.asyncio
async def test_the_dropdown_offers_only_open_invoices_that_take_the_whole_payment(client, session, payments_on):
    tok = await _register(client)
    fits, _ = await _payable_invoice(client, tok)
    paid, _ = await _payable_invoice(client, tok)
    assert (await client.post(f"/docs/{paid}/payment", headers=_h(tok), json={
        "amount": 1070.0, "payment_date": "2026-07-13", "bank_account": "1111"})).status_code == 200
    small = (await client.post("/docs", headers=_h(tok), json={
        "doc_type": "invoice", "contact_name": "Buyer", "currency": "USD", "total": 500.0, "subtotal": 500.0,
        "line_items": [{"description": "Widget", "quantity": 1, "unit_price": 500.0}]})).json()["id"]
    assert (await client.post(f"/docs/{small}/finalize", headers=_h(tok))).status_code == 200
    draft = (await client.post("/docs", headers=_h(tok), json={
        "doc_type": "invoice", "contact_name": "Buyer", "currency": "USD", "total": 5000.0, "subtotal": 5000.0,
        "line_items": [{"description": "Widget", "quantity": 1, "unit_price": 5000.0}]})).json()["id"]
    await _park(_company_id(tok))

    r = await client.get("/payments/unmatched/invoices?reference=pi_lost", headers=_h(tok))

    assert r.status_code == 200, r.text
    assert [i["id"] for i in r.json()["items"]] == [fits]
    assert draft and small and paid


@pytest.mark.asyncio
async def test_deleting_it_from_the_invoice_puts_it_back_on_the_list(client, session, payments_on):
    tok = await _register(client)
    eid, _ = await _payable_invoice(client, tok)
    await _park(_company_id(tok))
    assert (await _record(client, tok, eid)).status_code == 200
    payment = (await _doc_state(client, tok, eid))["payments"][0]
    assert payment.get("unmatched") is True

    r = await client.delete(f"/docs/{eid}/payments/{payment['index']}", headers=_h(tok))

    assert r.status_code == 200, r.text
    assert await _listed(client, tok) == ["pi_lost"]
    doc = await _doc_state(client, tok, eid)
    assert doc["amount_outstanding"] == 1070.0
    # Back on the list, it can be recorded again.
    assert (await _record(client, tok, eid)).status_code == 200
    assert await _listed(client, tok) == []


async def _followed_on(cid: str, follow: str) -> None:
    """What follows on the recorded payment pi_lost: a step of Stripe's dispute of it that
    moved money, or its online fee."""
    from celerp.services.payments import receive_dispute, receive_fees
    if follow == "dispute":
        for state in ("created", "funds_withdrawn"):
            assert await receive_dispute({
                "company_id": cid, "entity_id": "doc:deleted", "reference": "pi_lost", "dispute_id": "dp_lost",
                "state": state, "outcome": None, "amount_minor": 107000, "currency": "usd",
                "occurred_at": (PAID + datetime.timedelta(days=2)).isoformat()}) is True
    else:
        assert await receive_fees({
            "company_id": cid, "entity_id": "doc:deleted", "reference": "pi_lost",
            "occurred_at": PAID.isoformat(),
            "fees": {"version": 1, "currency": "usd", "transaction_id": "txn_lost", "total_minor": 520,
                     "processor_minor": 520, "platform_minor": 0, "other_minor": 0}}) is True


@pytest.mark.asyncio
@pytest.mark.parametrize("follow", ["dispute", "fee"])
async def test_a_recorded_payment_something_followed_on_stays_on_the_invoice(client, session, payments_on, follow):
    # The dispute's money or the fee is on this invoice's books; deleting the payment back to
    # the unmatched list would leave it there with no payment under it.
    from test_payments_stripe import STRIPE_HELD_DOCUMENT
    tok = await _register(client)
    eid, _ = await _payable_invoice(client, tok)
    await _park(_company_id(tok))
    assert (await _record(client, tok, eid)).status_code == 200
    await _followed_on(_company_id(tok), follow)
    payment = (await _doc_state(client, tok, eid))["payments"][0]
    assert "unmatched" not in payment

    r = await client.delete(f"/docs/{eid}/payments/{payment['index']}", headers=_h(tok))

    assert r.status_code == 422, r.text
    assert await _listed(client, tok) == []
    assert (await _doc_state(client, tok, eid))["payments"][0]["status"] == "active"
    r = await client.post(f"/docs/{eid}/void", headers=_h(tok), json={})
    assert r.status_code == 409 and r.json()["detail"]["message"] == STRIPE_HELD_DOCUMENT


@pytest.mark.asyncio
async def test_voiding_an_invoice_whose_recorded_payment_can_go_back_names_its_payments(client, session, payments_on):
    # Deleting that payment puts it back with the unmatched payments, so it is one of the
    # payments to void first, not one only a refund in Stripe takes off.
    tok = await _register(client)
    eid, _ = await _payable_invoice(client, tok)
    await _park(_company_id(tok))
    assert (await _record(client, tok, eid)).status_code == 200

    r = await client.post(f"/docs/{eid}/void", headers=_h(tok), json={})

    assert r.status_code == 409
    assert r.json()["detail"]["message_key"] == "documents.err_cannot_void_document_with_payments_void"


@pytest.mark.asyncio
async def test_a_payment_stripe_delivered_on_its_own_invoice_still_cannot_be_deleted(client, session, payments_on):
    from celerp.services.payments import receive_payment
    tok = await _register(client)
    eid, _ = await _payable_invoice(client, tok)
    assert await receive_payment({"company_id": _company_id(tok), "entity_id": eid, "reference": "pi_card",
                                  "amount_minor": 107000, "currency": "usd", "paid_at": PAID.isoformat(),
                                  "context": BOOKS, "managed": True}) is True
    assert "unmatched" not in (await _doc_state(client, tok, eid))["payments"][0]

    r = await client.delete(f"/docs/{eid}/payments/0", headers=_h(tok))

    assert r.status_code == 422


def test_the_refusal_is_shown_in_the_users_language():
    from ui.api_client import APIError
    from ui.i18n import set_lang
    from ui.routes.settings_payments import _refusal
    error = APIError(409, REFUSED["too_small"], _refused("too_small"))
    set_lang("de")
    try:
        assert _refusal(error) == "Auf dieser Rechnung ist weniger offen als die Zahlung."
    finally:
        set_lang("en")
    assert _refusal(error) == REFUSED["too_small"]



def test_the_list_hint_says_how_to_record_one_here():
    from fasthtml.common import to_xml
    from ui.i18n import set_lang
    from ui.routes.settings_payments import _unmatched_payments
    row = [{"reference": "pi_1", "received_on": "2026-10-01", "amount": 10, "currency": "USD"}]
    set_lang("de")
    try:
        assert "doppelklicken Sie auf die Zelle Dokument" in to_xml(_unmatched_payments(row))
    finally:
        set_lang("en")
    assert "double-click its Document cell" in to_xml(_unmatched_payments(row))


def test_the_list_shows_a_dispute_the_payment_keeps_before_a_person_records_it():
    from fasthtml.common import to_xml
    from ui.routes.settings_payments import _unmatched_payments
    row = [{"reference": "pi_split:balance", "received_on": "2026-10-01", "amount": 600, "currency": "USD",
            "disputes": {"dp_1": {"state": "funds_withdrawn", "outcome": None}}}]
    html = to_xml(_unmatched_payments(row))
    assert "Dispute: Stripe took the disputed amount from your balance." in html
    assert "Dispute:" not in to_xml(_unmatched_payments([{**row[0], "disputes": {}}]))

# ── Settings > Payments: the invoice cell ────────────────────────────────────

INVOICES = {"items": [{"id": "doc:inv-1", "ref": "INV-0001", "contact_name": "Buyer",
                       "outstanding": 1070.0, "currency": "USD"}]}


@pytest.fixture
async def ui_client():
    from httpx import ASGITransport, AsyncClient
    from ui.app import app as ui_app
    async with AsyncClient(transport=ASGITransport(app=ui_app), base_url="http://ui",
                           follow_redirects=False) as c:
        yield c


def _ui_cookies() -> dict:
    from test_helpers import make_test_token
    return {"celerp_token": make_test_token(role="owner")}


@pytest.mark.asyncio
async def test_the_invoice_cell_opens_the_searchable_list_of_invoices(ui_client):
    from unittest.mock import AsyncMock, patch
    ui_client.cookies.update(_ui_cookies())
    with patch("ui.api_client.get_unmatched_invoices", new=AsyncMock(return_value=INVOICES)):
        r = await ui_client.get("/settings/payments/unmatched/pi_lost/invoice/edit")
    assert r.status_code == 200
    assert "combobox" in r.text and "INV-0001 - Buyer" in r.text and 'value="doc:inv-1"' in r.text
    assert 'hx-patch="/settings/payments/unmatched/pi_lost/invoice"' in r.text


@pytest.mark.asyncio
async def test_choosing_an_invoice_records_it_and_removes_the_row(ui_client):
    from unittest.mock import AsyncMock, patch
    record = AsyncMock(return_value={"ok": True})
    ui_client.cookies.update(_ui_cookies())
    with patch("ui.api_client.record_unmatched_payment", new=record):
        r = await ui_client.patch("/settings/payments/unmatched/pi_lost/invoice",
                                  data={"value": "doc:inv-1"})
    record.assert_awaited_once()
    assert record.await_args.args[1:] == ("pi_lost", "doc:inv-1")
    assert r.headers.get("HX-Retarget") == "closest tr" and r.headers.get("HX-Reswap") == "delete"


@pytest.mark.asyncio
async def test_a_refusal_keeps_the_list_open_with_the_reason_in_the_users_language(ui_client):
    from unittest.mock import AsyncMock, patch
    from ui.api_client import APIError
    error = APIError(409, REFUSED["paid"], _refused("paid"))
    ui_client.cookies.update({**_ui_cookies(), "celerp_lang": "de"})
    with patch("ui.api_client.record_unmatched_payment", new=AsyncMock(side_effect=error)), \
         patch("ui.api_client.get_unmatched_invoices", new=AsyncMock(return_value=INVOICES)):
        r = await ui_client.patch("/settings/payments/unmatched/pi_lost/invoice", data={"value": "doc:inv-1"})
    assert "HX-Reswap" not in r.headers
    assert "Diese Rechnung ist bereits bezahlt." in r.text and "cell-error" in r.text
    assert "combobox" in r.text
