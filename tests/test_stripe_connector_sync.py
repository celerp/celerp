# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""The Stripe connector: turning Stripe sync on for the Stripe account already connected
for card payments, importing its invoices with their own numbers and dates, their
customers and payments, and keeping them in step through Stripe's event list (later
payments, voids, uncollectible, credit notes, customer changes). Anything a person must
resolve is listed with its reason and retried by the next sync; nothing is half-written.

The relay and the Stripe account behind it are stand-ins (stripe_connector_support);
everything on the Celerp side runs for real on the database."""
from __future__ import annotations

import html
import json
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import httpx
import pytest

from celerp.services.money import round_money
from migration_support import real_client, real_engine  # noqa: F401
from stripe_connector_support import (  # noqa: F401  (fixtures)
    ACCOUNT, ACCOUNT_NAME, IMPORT_FROM, adopted_books, balance_txn, config_of, connected, customer, doc_of, docs_of, epoch,
    invoice,
    ledger_count, reason_text, reasons, runs_earlier, stripe_company, stripe_relay, subscription, sync, turned_on,
)

pytestmark = pytest.mark.asyncio


# -- Connect and the card --------------------------------------------------------

async def test_stripe_connect_refuses_without_connect(stripe_company, real_engine):
    co, relay = stripe_company, stripe_company.relay

    for status in (402, 404):
        relay.answer = {"/tokens/stripe/context": httpx.Response(status)}
        r = await co.api.post("/connectors/stripe/connect", headers=co.headers)
        assert r.status_code == status, r.text
        assert r.json()["detail"]
        assert await config_of(co) is None
        refusal = r.json()["detail"]["message"]
        r = await co.ui.post("/settings/connectors/stripe/connect", headers={"HX-Request": "true"})
        assert refusal in html.unescape(r.text), r.text
        assert r.headers.get("HX-Retarget") == "#connector-connect-result-stripe"  # beside the button
        assert await config_of(co) is None

    relay.answer = {}
    from unittest.mock import patch
    from test_helpers import invite_user, ui_signed_in
    from migration_support import maker
    with patch("ui.routes.settings_connectors._token", return_value=None):  # cookie gone past the auth guard
        r = await co.ui.post("/settings/connectors/stripe/connect", headers={"HX-Request": "true"})
    from ui.i18n import t
    assert str(t("error.session_expired")) in html.unescape(r.text)
    async with maker(co.engine)() as s:
        viewer_tok = await invite_user(co.api, s, co.headers, f"v-{uuid.uuid4().hex[:6]}@test.test", "viewer")
    async with ui_signed_in(viewer_tok) as viewer_ui:
        r = await viewer_ui.post("/settings/connectors/stripe/connect", headers={"HX-Request": "true"})
    assert r.headers.get("HX-Redirect") == "/dashboard"  # the dashboard says why
    assert await config_of(co) is None
    page = await co.ui.get("/settings/connectors/stripe")
    assert "Turn on Stripe sync" in page.text
    r = await co.ui.post("/settings/connectors/stripe/connect", headers={"HX-Request": "true"})
    assert r.status_code == 200, r.text
    assert (await config_of(co)).first_sync_state == "pending"  # nothing imports before the review

    # Another company of the installation cannot claim the same Stripe sync.
    from company_backup_support import company, token
    other = await company(real_engine, co.user, "Other Co", "other-marker")
    r = await co.api.post("/connectors/stripe/connect",
                          headers={"Authorization": f"Bearer {await token(real_engine, co.user, other)}"})
    assert r.status_code == 409 and r.json()["detail"]["message_key"] == "error.connector_other_company", r.text


async def test_stripe_connect_refuses_while_another_company_takes_card_payments_there(stripe_company, real_engine):
    """While card payments for another company of the installation go to the account, the card
    says why before Turn on, and Turn on is refused naming that company, from the API and the
    page alike, claiming nothing. With card payments for this company only, it turns on."""
    from company_backup_support import company

    co = stripe_company
    other = await company(real_engine, co.user, "Harbour Studio", "harbour-marker")
    co.relay.context["payment_companies"] = sorted([co.cid, str(other)])
    page = html.unescape((await co.ui.get("/settings/connectors/stripe")).text)
    assert "Harbour Studio" in page and "Turn on Stripe sync" in page
    r = await co.api.post("/connectors/stripe/connect", headers=co.headers)
    assert r.status_code == 409, r.text
    detail = r.json()["detail"]
    assert detail["message_key"] == "connectors.account_shared" and detail["params"]["companies"] == "Harbour Studio"
    r = await co.ui.post("/settings/connectors/stripe/connect", headers={"HX-Request": "true"})
    assert detail["message"] in html.unescape(r.text), r.text
    assert await config_of(co) is None

    co.relay.context["payment_companies"] = [co.cid]
    assert (await co.api.post("/connectors/stripe/connect", headers=co.headers)).status_code == 200
    assert (await config_of(co)).first_sync_state == "pending"


async def test_stripe_card_names_connected_account(stripe_company):
    co = stripe_company
    page = await co.ui.get("/settings/connectors/stripe")
    assert f"Uses your connected Stripe account {ACCOUNT_NAME} ({ACCOUNT})" in page.text
    assert "To use another Stripe account, switch the account in Settings &gt; Payments" in page.text \
        or "To use another Stripe account, switch the account in Settings > Payments" in page.text


async def test_stripe_context_without_name_when_stripe_down(stripe_company):
    co = stripe_company
    co.relay.context = {"platform": "stripe", "store_handle": ACCOUNT, "display_name": None}
    page = await co.ui.get("/settings/connectors/stripe")
    assert ACCOUNT in page.text and "Name not available right now" in page.text


async def test_stripe_relay_404_during_sync_shows_connect_card(stripe_company):
    """BC3: the relay answers 404 (no connected account) during a sync: the card shows
    J1b with its Connect Stripe link, nothing is imported."""
    co = stripe_company
    await turned_on(co)
    co.relay.add(invoice())
    co.relay.answer = {"/connectors/stripe/api": httpx.Response(404)}
    result = await sync(co)
    assert not result.ok
    assert await doc_of(co, "in_1") is None
    co.relay.answer = {"/tokens/stripe/context": httpx.Response(404)}
    page = await co.ui.get("/settings/connectors/stripe")
    assert "Connect Stripe" in page.text and 'href="/settings/payments' in page.text


# -- Transport failures and the watermark -------------------------------------

async def test_stripe_sync_pauses_on_402(stripe_company):
    co = stripe_company
    await turned_on(co)
    co.relay.add(invoice())
    co.relay.answer = {"/tokens/stripe/context": httpx.Response(402)}
    # Connect ended: the execution refuses before any Stripe read, and the refusal reaches
    # the caller so the scheduler and webhooks drop the run rather than retry it.
    from celerp.connectors.relay_token import ConnectRequired
    with pytest.raises(ConnectRequired):
        await sync(co)
    assert not co.relay.asked("/connectors/stripe/api")
    assert await doc_of(co, "in_1") is None
    assert (await config_of(co)).connect_lapsed_at is not None
    page = await co.ui.get("/settings/connectors/stripe")
    assert "Celerp Connect" in page.text


async def test_stripe_sync_keeps_watermark_on_5xx(stripe_company):
    co = stripe_company
    await turned_on(co)
    first = await sync(co)
    assert first.ok
    await runs_earlier(co, timedelta(hours=1))
    co.relay.add(invoice(created="2026-03-01T09:00:00"))
    co.relay.change("invoice.finalized", co.relay.objects["in_1"])
    co.relay.answer = {"/api/events": httpx.Response(503)}
    failed = await sync(co)
    assert not failed.ok and await doc_of(co, "in_1") is None
    assert failed.errors[0].startswith("Stripe API error"), failed.errors
    co.relay.answer = {}
    again = await sync(co)
    assert again.ok and (await doc_of(co, "in_1")) is not None
    # The retry read from where the failed run started, not past it.
    since = co.relay.event_since()
    assert since[-1] == since[-2]


async def test_stripe_object_gone_listed_watermark_moves(stripe_company):
    co = stripe_company
    await turned_on(co)
    assert (await sync(co)).ok
    await runs_earlier(co, timedelta(hours=1))
    gone = invoice("in_gone", created="2026-03-01T09:00:00")
    co.relay.change("invoice.finalized", gone)
    co.relay.gone("in_gone")
    result = await sync(co)
    assert result.ok and "No longer in Stripe" in reasons(result)
    assert (await sync(co)).ok
    assert co.relay.event_since()[-1] > co.relay.event_since()[-2]


# -- First sync of invoices ---------------------------------------------------

async def test_stripe_list_read_page_by_page(stripe_company):
    co = stripe_company
    await turned_on(co)
    co.relay.page_size = 1
    co.relay.add(invoice("in_1", number="EX-0001", finalized="2026-03-01T10:00:00"),
                 invoice("in_2", number="EX-0002", finalized="2026-03-02T10:00:00"))
    first = await sync(co)
    assert first.ok and first.created == 2
    assert {(await doc_of(co, i))["ref_id"] for i in ("in_1", "in_2")} == {"EX-0001", "EX-0002"}


async def test_a_stripe_page_saying_more_follow_with_nothing_to_follow_from_fails_the_run(stripe_company):
    """A list page that says more follow but holds nothing to follow from is never taken as the
    end of the list: the run fails with its keyed reason and the next run reads it whole."""
    co = stripe_company
    await turned_on(co)
    co.relay.add(invoice("in_1", number="EX-0001", finalized="2026-03-01T10:00:00"))
    co.relay.answer["/api/invoices"] = httpx.Response(200, json={"object": "list", "data": [], "has_more": True})
    refused = await sync(co)
    assert not refused.ok and refused.created == 0
    assert any("connectors.stripe_list_in_part" in line for line in refused.errors), refused.errors
    del co.relay.answer["/api/invoices"]
    again = await sync(co)
    assert again.ok and (await doc_of(co, "in_1"))["ref_id"] == "EX-0001"


async def test_stripe_invoice_import_posts_once(stripe_company):
    co = stripe_company
    await turned_on(co)
    co.relay.add(invoice(number="EX-0042", amount=12500, finalized="2026-03-01T10:00:00",
                         due="2026-03-31T10:00:00"))
    first = await sync(co)
    await co.relay.deliver()
    assert first.ok and first.created == 1
    doc = await doc_of(co, "in_1")
    assert doc["ref_id"] == "EX-0042" and doc["doc_type"] == "invoice"
    assert str(doc["issue_date"])[:10] == "2026-03-01" and str(doc["due_date"])[:10] == "2026-03-31"
    assert float(doc["total"]) == 125.0 and doc["status"] == "paid"
    assert await ledger_count(co, "doc.finalized", doc["entity_id"]) == 1
    assert await ledger_count(co, "doc.payment.received", doc["entity_id"]) == 1

    again = await sync(co)
    await co.relay.deliver()
    assert again.created == 0 and again.updated == 0
    assert await ledger_count(co, "doc.finalized", doc["entity_id"]) == 1
    assert await ledger_count(co, "doc.payment.received", doc["entity_id"]) == 1
    page = await co.ui.get("/settings/connectors/stripe/first-sync", params={"fragment": "1"})
    assert "Nothing to import since" in page.text or (await sync(co)).created == 0


async def test_stripe_customer_import_and_match(stripe_company):
    co = stripe_company
    await turned_on(co)
    r = await co.api.post("/crm/contacts", headers=co.headers,
                          json={"name": "Known Buyer", "email": "known@example.com", "contact_type": "customer"})
    known_id = r.json()["id"]
    co.relay.add(
        invoice("in_k", number="EX-1", cust=customer("cus_k", name="Known Buyer Ltd", email="known@example.com")),
        invoice("in_n", number="EX-2", cust=customer("cus_n", name="New Buyer", email="new@example.com")),
        invoice("in_x", number="EX-3", cust=customer("cus_x", name=None, email=None)),
        invoice("in_d", number="EX-4", cust=customer("cus_d", deleted=True)),
    )
    co.relay.objects["in_d"]["customer_name"] = "Former Buyer"
    co.relay.objects["in_d"]["customer_email"] = "former@example.com"
    assert (await sync(co)).ok
    assert (await doc_of(co, "in_k"))["contact_id"] == known_id
    names = {(await doc_of(co, i))["contact_name"] for i in ("in_n", "in_x", "in_d")}
    assert names == {"New Buyer", "stripe:cus_x", "Former Buyer"}
    contacts = (await co.api.get("/crm/contacts", headers=co.headers, params={"limit": 100})).json()
    count = len(contacts["items"])
    assert (await sync(co)).created == 0
    contacts = (await co.api.get("/crm/contacts", headers=co.headers, params={"limit": 100})).json()
    assert len(contacts["items"]) == count


async def test_stripe_number_held_listed_not_imported(stripe_company):
    co = stripe_company
    await turned_on(co)
    r = await co.api.post("/docs", headers=co.headers, json={
        "doc_type": "invoice", "ref_id": "EX-0007", "contact_name": "Walk-in",
        "line_items": [{"description": "Item", "quantity": 1, "unit_price": 5.0}], "total": 5.0})
    assert r.status_code in (200, 201), r.text
    co.relay.add(invoice("in_held", number="EX-0007"), invoice("in_nul", number="EX\x000008"))
    result = await sync(co)
    assert any(x.startswith("Number EX-0007 is already used by ") for x in reasons(result)), reasons(result)
    assert await doc_of(co, "in_held") is None and await doc_of(co, "in_nul") is None
    assert len(reasons(result)) == 2


async def test_stripe_invoice_total_mismatch_listed(stripe_company):
    co = stripe_company
    await turned_on(co)
    co.relay.add(invoice("in_bad", amount=10000, total=10500))
    result = await sync(co)
    assert reasons(result) == ["Does not match the Stripe total"]
    assert await doc_of(co, "in_bad") is None
    await _waits_unmatched(co, "in_bad")


async def _waits_unmatched(co, stripe_id: str) -> None:
    """Money Stripe took with no document to hold it is asked for once, on books with no rate,
    and waits as one unmatched payment, naming the invoice it was for when there is one."""
    adopted = [(a["object_id"], a["entity_id"], a["context"]["rate"]) for a in co.relay.adopted]
    assert len(adopted) == 1 and adopted[0][0] == stripe_id and adopted[0][2] is None, adopted
    await co.relay.deliver()
    rows = (await co.api.get("/payments/unmatched", headers=co.headers)).json()
    assert [r["document_id"] for r in rows.get("items", rows)] == [adopted[0][1]], rows


async def test_stripe_reason_reads_in_the_readers_language(stripe_company, monkeypatch):
    """A listed reason is stored with its catalog key, so the card shows it in the reader's
    language, not the language the sync ran in."""
    from fasthtml.common import to_xml

    from ui.i18n import _cached_load, _current_lang
    from ui.routes.settings_connectors import _attention_item

    co = stripe_company
    await turned_on(co)
    co.relay.add(invoice("in_bad", amount=10000, total=10500))
    result = await sync(co)
    entry = next(e for e in result.attention if e.get("id") == "in_bad")
    assert entry["reason"]["message_key"] == "connectors.stripe_total_mismatch"
    monkeypatch.setitem(_cached_load("th"), "connectors.stripe_total_mismatch", "ยอดไม่ตรงกับ Stripe")
    token = _current_lang.set("th")  # as the request middleware sets it for a Thai reader
    try:
        html_th = to_xml(_attention_item("stripe", entry, "th"))
    finally:
        _current_lang.reset(token)
    assert "ยอดไม่ตรงกับ Stripe" in html_th and "Does not match the Stripe total" not in html_th


async def test_every_connector_record_kind_has_a_label():
    from celerp.connectors.registry import all_connectors
    from ui.routes.settings_connectors import _ENTITY_LABELS, _entity_label

    assert not sorted({(c.name, k) for c in all_connectors() for k in c.entity_flows if k not in _ENTITY_LABELS})
    assert _entity_label("stripe", "payouts", "en") == "Payouts"


@pytest.mark.parametrize("lang", ["en", "th"])
async def test_a_card_names_each_incoming_sync_as_its_direction_picker_does(lang):
    """Each sync that comes in is labelled on the card and its status table by the kind of
    record its connector sets a direction for: Stripe's journals sync reads as Payouts,
    never as journal entries from an accountant."""
    from types import SimpleNamespace

    from fasthtml.common import to_xml
    from celerp.connectors.base import INBOUND_ENTITIES, entity_flow_label, flow_of
    from celerp.connectors.registry import all_connectors
    from ui.i18n import t
    from ui.routes.settings_connectors import _entity_label, _entity_status_table

    for c in all_connectors():
        for entity in INBOUND_ENTITIES:
            if (flow := flow_of(c, entity)) is not None:
                assert _entity_label(c.name, entity, lang) == entity_flow_label(flow, lang), (c.name, entity)
    run = SimpleNamespace(finished_at=datetime.now(timezone.utc), status="success",
                          created_count=1, updated_count=0, errors=[])
    table = to_xml(_entity_status_table("stripe", {"journals": run, "orders": run}, lang))
    assert t("connectors.flow_payouts", lang) in table and t("connectors.flow_invoices", lang) in table
    assert t("connectors.entity_journals", lang) not in table


async def test_stripe_invoice_bad_currency_listed(stripe_company):
    co = stripe_company
    await turned_on(co)
    co.relay.add(invoice("in_cur", currency="zzz"))
    result = await sync(co)
    assert len(reasons(result)) == 1 and await doc_of(co, "in_cur") is None


async def test_stripe_dates_in_company_timezone(stripe_company):
    co = stripe_company
    await turned_on(co)
    co.relay.add(invoice("in_tz", finalized="2026-03-01T23:30:00", due="2026-03-15T23:30:00"))
    co.relay.add(invoice("in_noepoch", number="EX-9"))
    co.relay.objects["in_noepoch"]["status_transitions"]["finalized_at"] = "yesterday"
    result = await sync(co)
    doc = await doc_of(co, "in_tz")
    assert str(doc["issue_date"])[:10] == "2026-03-02" and str(doc["due_date"])[:10] == "2026-03-16"
    assert await doc_of(co, "in_noepoch") is None and len(reasons(result)) == 1


async def test_stripe_invoice_in_locked_period_is_listed_not_posted(stripe_company):
    co = stripe_company
    await turned_on(co)
    r = await co.api.post("/accounting/period-lock", headers=co.headers, json={"lock_date": "2026-03-31"})
    assert r.status_code in (200, 201), r.text
    co.relay.add(invoice("in_locked", finalized="2026-03-10T10:00:00"))
    result = await sync(co)
    assert len(reasons(result)) == 1
    assert await doc_of(co, "in_locked") is None
    await _waits_unmatched(co, "in_locked")


async def test_stripe_attention_record_retried_next_sync(stripe_company):
    co = stripe_company
    await turned_on(co)
    r = await co.api.post("/accounting/period-lock", headers=co.headers, json={"lock_date": "2026-03-31"})
    assert r.status_code in (200, 201), r.text
    co.relay.add(invoice("in_retry", finalized="2026-03-10T10:00:00"))
    first = await sync(co)
    assert first.ok and len(reasons(first)) == 1
    r = await co.api.post("/accounting/period-lock", headers=co.headers, json={"lock_date": None})
    assert r.status_code in (200, 201), r.text
    second = await sync(co)
    await co.relay.deliver()
    assert second.created == 1 and reasons(second) == []
    assert (await sync(co)).created == 0


def _credit_note(invoice_id: str) -> dict:
    """A post-payment credit note of 40.00 on ``invoice_id``, refunded in full to the card."""
    return {"id": "cn_1", "object": "credit_note", "invoice": invoice_id, "amount": 4000, "total": 4000,
            "currency": "usd", "status": "issued", "created": epoch("2026-03-05T10:00:00"),
            "number": "EX-0001-CN-01", "type": "post_payment", "pre_payment_amount": 0,
            "post_payment_amount": 4000, "out_of_band_amount": 0,
            "refunds": [{"refund": "re_1", "amount_refunded": 4000}],
            "lines": {"object": "list", "data": [{"description": "Refund", "quantity": 1, "amount": 4000}]}}


def _balance_note(invoice_id: str, note_id: str = "cn_bal", amount: int = 4000) -> dict:
    """A post-payment credit note Stripe puts on the customer's credit balance."""
    return {**_credit_note(invoice_id), "id": note_id, "number": f"EX-{note_id}", "amount": amount,
            "total": amount, "post_payment_amount": amount, "refunds": [],
            "lines": {"object": "list", "data": [{"description": "Credit", "quantity": 1, "amount": amount}]}}


def _paid_from_balance(iid: str, number: str, total: int, from_balance: int,
                       finalized: str = "2026-03-06T10:00:00") -> dict:
    """A paid Stripe invoice of ``total`` that took ``from_balance`` from the customer's
    credit balance (starting_balance) and the rest by card."""
    by_card = total - from_balance
    inv = invoice(iid, number=number, amount=total, status="open", finalized=finalized,
                  paid_parts=[(f"pi_{iid[3:]}", by_card, finalized)] if by_card > 0 else [])
    inv.update({"status": "paid", "amount_due": max(by_card, 0), "amount_paid": max(by_card, 0),
                "amount_remaining": 0, "starting_balance": -from_balance,
                "ending_balance": min(by_card, 0), "paid_out_of_band": False})
    inv["status_transitions"]["paid_at"] = inv["status_transitions"]["finalized_at"]
    return inv


async def _card_refund(co, stripe_id: str, refund_id: str, minor: int) -> bool:
    """The relay delivering one Stripe refund of the card payment of ``stripe_id``."""
    from celerp.services.payments import receive_refund

    doc = await doc_of(co, stripe_id)
    return await receive_refund({
        "company_id": co.cid, "entity_id": doc["entity_id"], "reference": f"pi_{stripe_id[3:]}",
        "refund_id": refund_id, "amount_minor": minor, "transition": "applied", "cycle": 1,
        "currency": "USD", "occurred_at": "2026-03-05T10:00:00+00:00",
        "context": adopted_books(co, stripe_id)})


@pytest.mark.parametrize("refund_first", [False, True])
async def test_stripe_credit_note_refunded_to_card_leaves_nothing_owed(stripe_company, refund_first):
    # Stripe's usual refund on a paid invoice: a post-payment credit note refunded to the card.
    # Whichever reaches Celerp first, the invoice owes nothing, the note holds nothing and the
    # refund is recorded once.
    co = stripe_company
    await turned_on(co)
    co.relay.add(invoice("in_cn", amount=10000))
    assert (await sync(co)).ok
    await co.relay.deliver()
    if refund_first:
        assert await _card_refund(co, "in_cn", "re_1", 4000)
    co.relay.change("credit_note.created", _credit_note("in_cn"))
    assert reasons(await sync(co)) == []
    assert reasons(await sync(co)) == []
    if not refund_first:
        assert await _card_refund(co, "in_cn", "re_1", 4000)
    await _card_refund(co, "in_cn", "re_1", 4000)
    notes = [d for d in await docs_of(co, "credit_note") if d.get("original_doc_id")]
    assert len(notes) == 1 and float(notes[0]["total"]) == 40.0
    assert float(notes[0]["amount_outstanding"]) == 0
    doc = await doc_of(co, "in_cn")
    assert float(doc["amount_paid"]) == 60.0 and float(doc["amount_outstanding"]) == 0
    assert doc["status"] == "paid"
    assert await ledger_count(co, "doc.payment.refunded", doc["entity_id"]) == 1


@pytest.mark.parametrize("credit", [4000, 10000])
@pytest.mark.parametrize("order", ["NPR", "NRP", "PNR", "PRN", "RPN", "RNP"])
async def test_stripe_credited_invoice_ends_as_stripe_settled_it_in_any_order(stripe_company, order, credit):
    # An invoice of 100.00 paid by card, then credited with a note Stripe refunded to the card. The
    # note (N), the payment (P) and the refund (R) can reach the books in any order: a company that
    # connects afterwards imports the note with the invoice, before its payment is delivered. Stripe
    # kept 100.00 less the refund and nothing is owed, so that is where every order ends, with
    # nothing left among the unmatched payments and refunds.
    co = stripe_company
    await turned_on(co)
    note = {**_credit_note("in_cn"), "amount": credit, "total": credit, "post_payment_amount": credit,
            "refunds": [{"refund": "re_1", "amount_refunded": credit}],
            "lines": {"object": "list", "data": [{"description": "Refund", "quantity": 1, "amount": credit}]}}
    co.relay.add(invoice("in_cn", amount=10000))
    if order[0] == "N":
        co.relay.add(note)  # the first sync brings the invoice and its note together
    assert (await sync(co)).ok
    for step in order:
        if step == "P":
            await co.relay.deliver()
        elif step == "R":
            assert await _card_refund(co, "in_cn", "re_1", credit)
        elif order[0] != "N":
            co.relay.change("credit_note.created", note)
            assert reasons(await sync(co)) == []
    await co.relay.deliver()
    assert await _card_refund(co, "in_cn", "re_1", credit)
    doc = await doc_of(co, "in_cn")
    kept = float(10000 - credit) / 100
    assert {k: float(doc[k] or 0) for k in ("amount_paid", "amount_outstanding", "credited")} == {
        "amount_paid": kept, "amount_outstanding": 0.0, "credited": credit / 100}
    assert doc["status"] == "paid"
    waiting = (await co.api.get("/payments/unmatched", headers=co.headers)).json()
    assert (waiting.get("items") or [], waiting.get("refunds") or []) == ([], [])
    assert await ledger_count(co, "doc.payment.received", doc["entity_id"]) == 1
    assert await ledger_count(co, "doc.payment.refunded", doc["entity_id"]) == 1
    notes = [d for d in await docs_of(co, "credit_note") if d.get("original_doc_id")]
    assert len(notes) == 1 and float(notes[0]["amount_outstanding"]) == 0


@pytest.mark.parametrize("door", ["person", "stripe"])
@pytest.mark.parametrize("credit", [4000, 10000])
async def test_voiding_a_credit_note_before_its_refund_arrives_leaves_the_paid_invoice_owing_nothing(
        stripe_company, door, credit):
    # An invoice of 100.00 paid in full by card and credited with a note Stripe refunded to the card,
    # the refund not yet delivered. Voiding the note, here or in Stripe, takes its credit off: the
    # payment still covers the whole invoice, so nothing is owed until the refund takes its part back.
    co = stripe_company
    await turned_on(co)
    note = {**_credit_note("in_cn"), "amount": credit, "total": credit, "post_payment_amount": credit,
            "refunds": [{"refund": "re_1", "amount_refunded": credit}],
            "lines": {"object": "list", "data": [{"description": "Refund", "quantity": 1, "amount": credit}]}}
    co.relay.add(invoice("in_cn", amount=10000))
    co.relay.add(note)
    assert (await sync(co)).ok
    await co.relay.deliver()

    async def held() -> dict:
        doc = await doc_of(co, "in_cn")
        return {"status": doc["status"], **{k: float(doc[k] or 0) for k in ("amount_paid", "amount_outstanding", "credited")}}

    assert await held() == {"status": "paid", "amount_paid": 100.0, "amount_outstanding": 0.0, "credited": credit / 100}
    if door == "person":
        (held_note,) = [d for d in await docs_of(co, "credit_note") if d.get("original_doc_id")]
        r = await co.api.post(f"/docs/{held_note['entity_id']}/void", headers=co.headers, json={"reason": "Sent twice"})
        assert r.status_code == 200, r.text[:200]
    else:
        co.relay.change("credit_note.voided", {**note, "status": "void"})
        assert reasons(await sync(co)) == []
    assert await held() == {"status": "paid", "amount_paid": 100.0, "amount_outstanding": 0.0, "credited": 0.0}

    assert await _card_refund(co, "in_cn", "re_1", credit)
    kept = (10000 - credit) / 100
    assert await held() == {"status": "partial" if kept else "final", "amount_paid": kept,
                            "amount_outstanding": credit / 100, "credited": 0.0}


async def test_a_person_records_a_kept_payment_on_the_invoice_its_refund_credited(stripe_company):
    # The payment reaches Celerp naming no invoice, so it is kept among the unmatched payments, and
    # the invoice already holds the credit note Stripe refunded from it. The invoice is offered for
    # it and takes it whole; the refund then leaves 60.00 paid and nothing owed. A second payment
    # of the same size finds no room: only the refunded 40.00 was awaited.
    co = stripe_company
    await turned_on(co)
    co.relay.add(invoice("in_cn", amount=10000))
    co.relay.add(_credit_note("in_cn"))
    assert (await sync(co)).ok
    for delivery in co.relay.pending:
        delivery["entity_id"] = None
    twin = {**co.relay.pending[0], "reference": "pi_twin"}
    await co.relay.deliver()
    doc = await doc_of(co, "in_cn")
    assert float(doc["amount_outstanding"]) == 60.0
    offered = (await co.api.get("/payments/unmatched/invoices", headers=co.headers,
                                params={"reference": "pi_cn"})).json()["items"]
    assert [i["id"] for i in offered] == [doc["entity_id"]]
    r = await co.api.post("/payments/unmatched/record", headers=co.headers,
                          json={"reference": "pi_cn", "entity_id": doc["entity_id"]})
    assert r.status_code == 200, r.text
    co.relay.pending.append(twin)
    await co.relay.deliver()
    r = await co.api.post("/payments/unmatched/record", headers=co.headers,
                          json={"reference": "pi_twin", "entity_id": doc["entity_id"]})
    assert r.status_code == 409 and "pay.unmatched_refused_paid" in r.text
    assert await _card_refund(co, "in_cn", "re_1", 4000)
    doc = await doc_of(co, "in_cn")
    assert (float(doc["amount_paid"]), float(doc["amount_outstanding"]), doc["status"]) == (60.0, 0.0, "paid")
    waiting = (await co.api.get("/payments/unmatched", headers=co.headers)).json()
    assert [i["reference"] for i in waiting["items"]] == ["pi_twin"] and not waiting.get("refunds")


async def test_stripe_credit_note_to_customer_balance_stays_the_customers_credit(stripe_company):
    # A credit note Stripe puts on the customer's balance leaves the paid invoice paid and
    # the note open for its whole amount: the customer's credit, counted once.
    co = stripe_company
    await turned_on(co)
    co.relay.add(invoice("in_src", amount=10000), _balance_note("in_src"))
    assert reasons(await sync(co)) == []
    await co.relay.deliver()
    note = await doc_of(co, "cn_bal")
    assert float(note["amount_outstanding"]) == 40.0
    doc = await doc_of(co, "in_src")
    assert float(doc["amount_outstanding"]) == 0 and doc["status"] == "paid"


@pytest.mark.parametrize("same_run", [False, True])
async def test_stripe_invoice_paid_partly_from_customer_balance_owes_nothing(stripe_company, same_run):
    # Stripe applies the customer's credit balance (40.00 from a credit note) to the next
    # invoice and takes the other 60.00 by card. In Celerp the credit note pays that 40.00
    # of the invoice, whichever of the two is read first.
    co = stripe_company
    await turned_on(co)
    co.relay.add(invoice("in_src", amount=10000), _balance_note("in_src"))
    if not same_run:
        assert reasons(await sync(co)) == []
    co.relay.change("invoice.paid", _paid_from_balance("in_use", "EX-0002", 10000, 4000))
    assert reasons(await sync(co)) == []
    await co.relay.deliver()
    assert reasons(await sync(co)) == []
    doc = await doc_of(co, "in_use")
    assert float(doc["amount_paid"]) == 100.0 and float(doc["amount_outstanding"]) == 0
    assert doc["status"] == "paid"
    assert float((await doc_of(co, "cn_bal"))["amount_outstanding"]) == 0
    assert float((await doc_of(co, "in_src"))["amount_outstanding"]) == 0


async def test_stripe_invoice_paid_wholly_from_customer_balance_is_not_paid_outside(stripe_company):
    # Nothing due after the credit balance: Stripe marks it paid with no payment. That is not
    # a payment outside Stripe, and Celerp settles it from the customer's credit note.
    co = stripe_company
    await turned_on(co)
    co.relay.add(invoice("in_src", amount=10000), _balance_note("in_src", amount=10000))
    co.relay.add(_paid_from_balance("in_free", "EX-0003", 10000, 10000))
    result = await sync(co)
    await co.relay.deliver()
    assert reasons(result) == []
    doc = await doc_of(co, "in_free")
    assert float(doc["amount_outstanding"]) == 0 and doc["status"] == "paid"
    assert float((await doc_of(co, "cn_bal"))["amount_outstanding"]) == 0


async def test_stripe_customer_balance_celerp_does_not_hold_is_listed_until_it_is(stripe_company):
    # Credit Stripe applied that no Celerp document holds (given before the import date, or
    # set by hand in Stripe) leaves the invoice owing it, listed with what to do; once the
    # credit note is in Celerp the next run settles it and the listing drops.
    co = stripe_company
    await turned_on(co)
    co.relay.add(_paid_from_balance("in_use", "EX-0002", 10000, 4000))
    first = await sync(co)
    await co.relay.deliver()
    listed = [a for a in first.attention if a["id"] == "in_use"]
    assert len(listed) == 1 and "credit balance" in reason_text(listed[0])
    assert float((await doc_of(co, "in_use"))["amount_outstanding"]) == 40.0
    co.relay.change("invoice.paid", invoice("in_src", amount=10000))
    co.relay.change("credit_note.created", _balance_note("in_src"))
    later = await sync(co)
    assert reasons(later) == []
    assert float((await doc_of(co, "in_use"))["amount_outstanding"]) == 0


async def test_stripe_negative_invoice_is_the_customers_credit(stripe_company):
    # An invoice whose total is below zero (a downgrade's unused time) moves the excess to
    # the customer's balance in Stripe: in Celerp it is a credit note for the customer, which
    # a later invoice paid from that balance uses up.
    co = stripe_company
    await turned_on(co)
    neg = invoice("in_neg", number="EX-N", amount=-500, status="open")
    neg.update({"status": "paid", "amount_due": 0, "amount_paid": 0, "amount_remaining": 0,
                "starting_balance": 0, "ending_balance": -500, "paid_out_of_band": False})
    neg["status_transitions"]["paid_at"] = neg["status_transitions"]["finalized_at"]
    co.relay.add(neg)
    assert reasons(await sync(co)) == []
    note = await doc_of(co, "in_neg")
    assert note["doc_type"] == "credit_note" and not note.get("original_doc_id")
    assert float(note["total"]) == 5.0 and float(note["amount_outstanding"]) == 5.0
    co.relay.change("invoice.paid", _paid_from_balance("in_use", "EX-0002", 1000, 500))
    assert reasons(await sync(co)) == []
    await co.relay.deliver()
    assert float((await doc_of(co, "in_use"))["amount_outstanding"]) == 0
    assert float((await doc_of(co, "in_neg"))["amount_outstanding"]) == 0


async def test_stripe_first_sync_imports_credit_notes(stripe_company):
    # A credit note Stripe issued before the first sync is read with its invoice.
    co = stripe_company
    await turned_on(co)
    co.relay.add(invoice("in_cn0", amount=10000), _credit_note("in_cn0"))
    assert (await sync(co)).ok
    await co.relay.deliver()
    notes = [d for d in await docs_of(co, "credit_note") if d.get("original_doc_id")]
    assert len(notes) == 1 and float(notes[0]["total"]) == 40.0


async def test_stripe_credit_note_left_out_or_listed_until_its_invoice_is_in(stripe_company):
    # A credit note voided in Stripe before import is left out; one on an invoice Celerp does
    # not hold is listed; one naming its invoice as an expanded object is imported on it.
    co = stripe_company
    await turned_on(co)
    co.relay.add(invoice("in_cn_x", amount=10000))
    assert (await sync(co)).ok
    await co.relay.deliver()
    co.relay.change("credit_note.voided", {**_credit_note("in_cn_x"), "id": "cn_void", "status": "void"})
    co.relay.change("credit_note.created", {**_credit_note("in_elsewhere"), "id": "cn_away"})
    result = await sync(co)
    assert reasons(result) == ["Its invoice is not in Celerp"], reasons(result)
    assert [d for d in await docs_of(co, "credit_note") if d.get("original_doc_id")] == []
    co.relay.change("credit_note.created", {**_credit_note({"id": "in_cn_x", "object": "invoice"}), "id": "cn_obj"})
    assert (await sync(co)).ok
    notes = [d for d in await docs_of(co, "credit_note") if d.get("original_doc_id")]
    doc = await doc_of(co, "in_cn_x")
    assert [(n["original_doc_id"], float(n["total"])) for n in notes] == [(doc["entity_id"], 40.0)]


async def test_stripe_credit_note_on_open_invoice_applied_once(stripe_company):
    # A credit note on an unpaid invoice takes its amount off what the invoice owes, once.
    co = stripe_company
    await turned_on(co)
    note = {**_credit_note("in_cn_open"), "refunds": [], "pre_payment_amount": 4000, "type": "pre_payment"}
    co.relay.add(invoice("in_cn_open", status="open", amount=10000), note)
    assert (await sync(co)).ok
    await co.relay.deliver()
    assert reasons(await sync(co)) == []
    notes = [d for d in await docs_of(co, "credit_note") if d.get("original_doc_id")]
    assert len(notes) == 1 and float(notes[0]["amount_outstanding"]) == 0
    doc = await doc_of(co, "in_cn_open")
    assert float(doc["amount_outstanding"]) == 60.0 and float(doc["credited"]) == 40.0
    assert await ledger_count(co, "doc.payment.received", doc["entity_id"]) == 0


# -- Change detection after the watermark -------------------------------------

async def _imported(co, inv: dict) -> dict:
    co.relay.add(inv)
    assert (await sync(co)).ok
    await co.relay.deliver()
    return await doc_of(co, inv["id"])


async def test_stripe_invoice_changed_after_finalize_listed(stripe_company):
    co = stripe_company
    await turned_on(co)
    before = await _imported(co, invoice("in_ch", status="open"))
    changed = invoice("in_ch", status="open", amount=20000)
    co.relay.change("invoice.updated", changed)
    result = await sync(co)
    assert "Changed in Stripe after import" in reasons(result)
    assert float((await doc_of(co, "in_ch"))["total"]) == float(before["total"])


async def test_stripe_void_voids_unpaid_import(stripe_company):
    co = stripe_company
    await turned_on(co)
    await _imported(co, invoice("in_v", status="open"))
    co.relay.change("invoice.voided", invoice("in_v", status="void"))
    assert (await sync(co)).ok
    doc = await doc_of(co, "in_v")
    assert doc["status"] == "void" and "Voided in Stripe" in str(doc.get("void_reason") or doc.get("reason"))


async def test_stripe_void_never_imported_is_skipped(stripe_company):
    # An invoice voided (or still a draft) in Stripe before Celerp ever imported it is left
    # out: no document and nothing listed.
    co = stripe_company
    await turned_on(co)
    co.relay.add(invoice("in_void", status="void", cust=customer("cus_void", name="Void Buyer")),
                 invoice("in_draft", status="draft"))
    result = await sync(co)
    assert result.ok and result.created == 0 and reasons(result) == []
    assert await doc_of(co, "in_void") is None and await doc_of(co, "in_draft") is None


async def test_stripe_payment_asked_for_only_while_one_is_waiting(stripe_company):
    # The relay is asked to record an invoice's payments only while Stripe holds a payment
    # Celerp does not: never for an unpaid invoice, never again once the payment is on it.
    co = stripe_company
    await turned_on(co)
    co.relay.add(invoice("in_unpaid", number="EX-1301", status="open"), invoice("in_paid", number="EX-1302"))
    assert (await sync(co)).ok
    await co.relay.deliver()
    assert [a["object_id"] for a in co.relay.adopted] == ["in_paid"]
    assert (await doc_of(co, "in_paid"))["status"] == "paid"
    co.relay.change("invoice.updated", invoice("in_paid", number="EX-1302"))
    co.relay.change("invoice.updated", invoice("in_unpaid", number="EX-1301", status="open"))
    assert (await sync(co)).ok
    assert [a["object_id"] for a in co.relay.adopted] == ["in_paid"]


async def test_stripe_payment_on_an_invoice_voided_in_celerp_waits_unmatched(stripe_company):
    # An imported invoice a person voided in Celerp takes no payment Stripe later collects on it:
    # the payment is still asked for and waits among the unmatched payments, as it does when the
    # void comes after the ask.
    from celerp.services.payments import unmatched_payments
    from migration_support import maker

    co = stripe_company
    await turned_on(co)
    doc = await _imported(co, invoice("in_vd", number="EX-1401", status="open"))
    r = await co.api.post(f"/docs/{doc['entity_id']}/void", headers=co.headers, json={"reason": "Sent twice"})
    assert r.status_code == 200, r.text
    co.relay.change("invoice.paid", invoice("in_vd", number="EX-1401", status="paid"))
    assert (await sync(co)).ok
    await co.relay.deliver()
    assert [a["object_id"] for a in co.relay.adopted] == ["in_vd"]
    doc = await doc_of(co, "in_vd")
    assert doc["status"] == "void" and not doc.get("payments")
    async with maker(co.engine)() as session:
        waiting = [(p.reference, p.amount_minor) for p in await unmatched_payments(session)
                   if p.former_company == co.cid]
    assert waiting == [("pi_vd", 10000)]


async def test_stripe_late_payment_of_open_import_adopted(stripe_company):
    co = stripe_company
    await turned_on(co)
    await _imported(co, invoice("in_late", status="open", amount=10000))
    part = invoice("in_late", status="open", amount=10000, paid_parts=[("pi_a", 4000, "2026-03-05T10:00:00")])
    co.relay.change("invoice_payment.paid", part)
    assert (await sync(co)).ok
    await co.relay.deliver()
    assert (await doc_of(co, "in_late"))["status"] != "paid"
    full = invoice("in_late", status="paid", amount=10000, paid_parts=[
        ("pi_a", 4000, "2026-03-05T10:00:00"), ("pi_b", 6000, "2026-03-06T10:00:00")])
    co.relay.change("invoice.paid", full)
    assert (await sync(co)).ok
    await co.relay.deliver()
    assert (await sync(co)).ok
    await co.relay.deliver()
    doc = await doc_of(co, "in_late")
    assert doc["status"] == "paid"
    assert await ledger_count(co, "doc.payment.received", doc["entity_id"]) == 2


async def test_a_payment_past_the_embedded_page_of_an_invoice_is_recorded(stripe_company):
    """Stripe embeds only the first page of an invoice's payments: when every embedded payment
    is already recorded and a later page holds another, the run still asks for the invoice's
    payments (the relay reads its whole list), so the later payment is recorded."""
    co = stripe_company
    await turned_on(co)
    await _imported(co, invoice("in_late", status="open", amount=10000))
    co.relay.change("invoice_payment.paid", invoice("in_late", status="open", amount=10000,
                                                    paid_parts=[("pi_a", 4000, "2026-03-05T10:00:00")]))
    assert (await sync(co)).ok
    await co.relay.deliver()
    full = invoice("in_late", status="paid", amount=10000, paid_parts=[
        ("pi_a", 4000, "2026-03-05T10:00:00"), ("pi_b", 6000, "2026-03-06T10:00:00")])
    co.relay.payments["in_late"] = full["payments"]["data"]
    full["payments"] = {**full["payments"], "data": full["payments"]["data"][:1], "has_more": True}
    co.relay.change("invoice.paid", full)
    assert (await sync(co)).ok
    await co.relay.deliver()
    doc = await doc_of(co, "in_late")
    assert doc["status"] == "paid"
    assert await ledger_count(co, "doc.payment.received", doc["entity_id"]) == 2


async def test_stripe_uncollectible_stays_open_with_notice(stripe_company):
    co = stripe_company
    await turned_on(co)
    await _imported(co, invoice("in_u", status="open"))
    co.relay.change("invoice.marked_uncollectible", invoice("in_u", status="uncollectible"))
    result = await sync(co)
    assert "Marked uncollectible in Stripe" in reasons(result)
    assert (await doc_of(co, "in_u"))["status"] not in ("void", "paid")


@pytest.mark.parametrize("status", ("open", "uncollectible"))
async def test_the_paid_part_of_an_invoice_is_recorded_whatever_its_stripe_status(stripe_company, status):
    """A partly paid Stripe invoice has what the customer paid recorded, whether it is still
    open or Stripe has marked it uncollectible: only the unpaid rest is left to write off."""
    co = stripe_company
    await turned_on(co)
    co.relay.add(invoice("in_part", status=status, amount=10000,
                         paid_parts=[("pi_part", 4000, "2026-03-02T10:00:00")]))
    result = await sync(co)
    assert result.ok
    await co.relay.deliver()
    doc = await doc_of(co, "in_part")
    assert (float(doc["amount_paid"]), float(doc["amount_outstanding"])) == (40.0, 60.0), co.relay.adopted
    assert await ledger_count(co, "doc.payment.received", doc["entity_id"]) == 1
    assert ("Marked uncollectible in Stripe" in reasons(result)) == (status == "uncollectible")


async def test_an_uncollectible_invoice_nothing_was_paid_on_asks_for_no_payment(stripe_company):
    co = stripe_company
    await turned_on(co)
    co.relay.add(invoice("in_none", status="uncollectible", amount=10000))
    assert (await sync(co)).ok
    assert co.relay.adopted == []


async def test_the_paid_part_of_an_uncollectible_invoice_the_relay_refuses_is_listed(stripe_company):
    """A relay that does not record the payments of an uncollectible invoice answers that it
    is not paid: the invoice is listed with that answer, to be settled in Celerp by hand."""
    co = stripe_company
    await turned_on(co)
    co.relay.add(invoice("in_part", status="uncollectible", amount=10000,
                         paid_parts=[("pi_part", 4000, "2026-03-02T10:00:00")]))
    co.relay.adopt_answer["in_part"] = httpx.Response(
        409, json={"detail": {"code": "not_paid", "message": "This invoice is not paid."}})
    result = await sync(co)
    assert result.ok
    assert "Stripe payment not recorded: not_paid" in reasons(result), reasons(result)
    assert float((await doc_of(co, "in_part"))["amount_paid"]) == 0.0


async def test_uncollectible_invoice_celerp_already_settled_is_not_listed(stripe_company):
    """Stripe marks an invoice uncollectible after Celerp has settled it: the run that reads the
    change asks nothing of a person about it, as the Celerp invoice needs nothing more."""
    co = stripe_company
    await turned_on(co)
    await _imported(co, invoice("in_u", status="open"))
    doc = await doc_of(co, "in_u")
    r = await co.api.post(f"/docs/{doc.get('entity_id') or doc.get('id')}/payment", headers=co.headers, json={
        "amount": float(doc["amount_outstanding"]), "method": "cash", "bank_account": "1111",
        "payment_date": doc["issue_date"]})
    assert r.status_code < 300, r.text
    co.relay.change("invoice.marked_uncollectible", invoice("in_u", status="uncollectible"))
    result = await sync(co)
    assert result.ok and not [a for a in result.attention if a["id"] == "in_u"], result.attention


async def test_stripe_draft_finalized_after_sync_imported(stripe_company):
    co = stripe_company
    await turned_on(co)
    co.relay.add(invoice("in_dr", status="draft", created="2026-03-01T09:00:00"))
    assert (await sync(co)).ok
    assert await doc_of(co, "in_dr") is None
    co.relay.change("invoice.finalized", invoice("in_dr", status="open", created="2026-03-01T09:00:00",
                                                 finalized="2026-03-08T10:00:00"))
    assert (await sync(co)).created == 1
    assert (await doc_of(co, "in_dr")) is not None


async def test_stripe_customer_change_updates_contact(stripe_company):
    co = stripe_company
    await turned_on(co)
    doc = await _imported(co, invoice("in_c", cust=customer("cus_c", email="old@example.com")))
    co.relay.change("customer.updated", customer("cus_c", email="new@example.com"))
    result = await sync(co)
    # The run counts the contact it changed.
    assert result.ok and (result.created, result.updated) == (0, 1), (result.created, result.updated)
    contact = (await co.api.get(f"/crm/contacts/{doc['contact_id']}", headers=co.headers)).json()
    assert contact["email"] == "new@example.com"



@pytest.mark.parametrize("import_from", [True, False], ids=["customer_older_than_import_from", "no_import_from"])
async def test_stripe_customer_change_reaches_celerp_whatever_its_age(stripe_company, import_from):
    """A customer change follows the contact imported for it, so a customer Stripe created
    before import-from still updates its contact; with no import-from date, every change
    is brought in."""
    co = stripe_company
    if import_from:
        await turned_on(co)
    else:
        await connected(co.cid, "stripe", {"invoices": "inbound"}, first_sync="completed")
    old = customer("cus_o", email="old@example.com", created=epoch("2025-06-01T00:00:00"))
    doc = await _imported(co, invoice("in_o", cust=old))
    co.relay.change("customer.updated", customer("cus_o", email="new@example.com", created=old["created"]))
    result = await sync(co)
    assert result.ok and (result.created, result.updated) == (0, 1), (result.created, result.updated)
    contact = (await co.api.get(f"/crm/contacts/{doc['contact_id']}", headers=co.headers)).json()
    assert contact["email"] == "new@example.com"


@pytest.mark.parametrize("raised", ["Plain words", {"message": "Plain words", "field": "amount"}],
                         ids=["text", "dict_without_key"])
async def test_an_unkeyed_refusal_met_by_a_sync_is_listed_as_written(raised):
    """An HTTPException with no catalog key, met inside a sync's refusal boundary, is listed
    under the generic key with its own words, never a crash while listing it."""
    from fastapi import HTTPException

    from celerp.accounting_roles import Refused, refusals_as

    with pytest.raises(Refused) as caught:
        with refusals_as(Refused):
            raise HTTPException(409, raised)
    detail = caught.value.detail
    assert detail["message_key"] == "error.refusal_as_written", detail
    assert detail["message"] == "Plain words" and str(caught.value) == "Plain words", detail

async def test_stripe_sync_relists_after_event_retention(stripe_company):
    co = stripe_company
    await turned_on(co)
    await _imported(co, invoice("in_old", status="open"))
    await runs_earlier(co, timedelta(days=30))
    co.relay.add(invoice("in_old", status="void"))
    result = await sync(co)
    assert any(x.startswith("Re-read everything since ") and
               x.endswith(": the last sync was over 29 days ago") for x in reasons(result) + (result.errors or []))
    assert (await doc_of(co, "in_old"))["status"] == "void"
    assert result.created == 0



async def test_stripe_sync_relists_from_the_start_without_an_import_date(stripe_company):
    co = stripe_company
    await connected(co.cid, "stripe", {"invoices": "inbound"}, first_sync="completed")
    await _imported(co, invoice("in_old", status="open"))
    await runs_earlier(co, timedelta(days=30))
    result = await sync(co)
    assert "Re-read everything: the last sync was over 29 days ago" in reasons(result), reasons(result)


async def test_stripe_first_sync_preview_shows_issued_invoices_only(stripe_company):
    """The first sync's preview lists the invoices Stripe has issued since the import date;
    a draft is not an invoice yet and is left out."""
    co = stripe_company
    await connected(co.cid, "stripe", {"invoices": "inbound"}, first_sync="pending")
    co.relay.add(invoice("in_paid", number="EX-0401"),
                 invoice("in_open", number="EX-0402", status="open", amount=5000, currency="jpy"),
                 invoice("in_draft", number=None, status="draft"))
    r = await co.api.get("/connectors/stripe/first-sync/preview", headers=co.headers,
                         params={"orders_from": IMPORT_FROM.isoformat()})
    assert r.status_code == 200, r.text
    shown = {o["id"]: (o["total"], o["currency"]) for o in r.json()["orders"]}
    assert shown == {"in_paid": (100.0, "USD"), "in_open": (5000.0, "JPY")}
    # Each row carries the day Stripe created the invoice.
    when = {o["id"]: datetime.fromisoformat(o["created"]).timestamp() for o in r.json()["orders"]}
    assert when["in_paid"] == epoch("2026-03-01T10:00:00")


async def test_stripe_first_sync_preview_shows_the_total_of_an_invoice_for_nothing(stripe_company):
    """An invoice that totals 0 (a trial, a full discount), which the sync imports, shows
    its total in the first sync's preview."""
    co = stripe_company
    await connected(co.cid, "stripe", {"invoices": "inbound"}, first_sync="pending")
    co.relay.add(invoice("in_trial", number="EX-0500", amount=0))
    r = await co.api.get("/connectors/stripe/first-sync/preview", headers=co.headers,
                         params={"orders_from": IMPORT_FROM.isoformat()})
    assert r.status_code == 200, r.text
    assert {o["id"]: o["total"] for o in r.json()["orders"]} == {"in_trial": 0.0}


async def test_stripe_change_to_a_customer_never_imported_is_left_alone(stripe_company):
    """A change to a Stripe customer no imported invoice names creates no contact, even
    when the company keeps a contact with the same email."""
    co = stripe_company
    await turned_on(co)
    await co.api.post("/crm/contacts", headers=co.headers,
                      json={"name": "Known Buyer", "email": "known@example.com", "contact_type": "customer"})
    assert (await sync(co)).ok  # later runs read changes from Stripe's events
    co.relay.change("customer.updated", customer("cus_s", name="Stranger", email="stranger@example.com"))
    co.relay.change("customer.updated", customer("cus_k", name="Known Buyer", email="known@example.com"))
    result = await sync(co)
    assert co.relay.event_since(), "the run read the customer changes"
    assert result.ok and (result.created, result.updated) == (0, 0), (result.created, result.updated)
    contacts = (await co.api.get("/crm/contacts", headers=co.headers, params={"limit": 100})).json()
    assert [c["email"] for c in contacts["items"]] == ["known@example.com"]


async def test_stripe_invoice_listed_when_the_company_has_no_owner(stripe_company):
    """Imported documents are posted as the company's owner; with none, the invoice is
    listed with that reason and nothing of it is written."""
    import sqlalchemy as sa
    from celerp.models.accounting import UserCompany
    from migration_support import maker

    co = stripe_company
    await turned_on(co)
    async with maker(co.engine)() as s:
        await s.execute(sa.update(UserCompany).where(UserCompany.company_id == uuid.UUID(co.cid))
                        .values(role="admin"))
        await s.commit()
    co.relay.add(invoice("in_o", number="EX-0501"))
    result = await sync(co)
    assert reasons(result) == ["This company has no owner to post the Stripe sale."], reasons(result)
    assert await doc_of(co, "in_o") is None


async def test_stripe_lines_past_the_embedded_ones_import(stripe_company):
    """Stripe embeds only an invoice's or credit note's first lines: the rest are read page
    by page, so a 25-line invoice and a 12-line credit note import every line."""
    co = stripe_company
    await turned_on(co)
    seats = [{**invoice()["lines"]["data"][0], "id": f"il_{i}", "description": f"Seat {i}",
              "amount": 1000} for i in range(25)]
    inv = invoice("in_many", number="EX-0610", amount=25000, lines=seats[:10])
    inv["lines"].update({"has_more": True, "total_count": 25})
    credits = [{"id": f"cnli_{i}", "description": f"Seat {i}", "quantity": 1, "amount": 100}
               for i in range(12)]
    note = {**_credit_note("in_many"), "amount": 1200, "total": 1200, "post_payment_amount": 1200,
            "refunds": [{"refund": "re_1", "amount_refunded": 1200}],
            "lines": {"object": "list", "data": credits[:10], "has_more": True, "total_count": 12}}
    co.relay.add(inv, note)
    co.relay.lines.update({"in_many": seats, "cn_1": credits})
    result = await sync(co)
    assert reasons(result) == [], reasons(result)
    doc = await doc_of(co, "in_many")
    assert [li["description"] for li in doc["line_items"]] == [f"Seat {i}" for i in range(25)]
    assert doc["total"] == 250.0
    (cn,) = await docs_of(co, "credit_note")
    assert len(cn["line_items"]) == 12
    assert co.relay.asked("/invoices/in_many/lines") and co.relay.asked("/credit_notes/cn_1/lines")


async def test_stripe_free_line_imported_and_unusable_lines_listed(stripe_company):
    """A line Stripe charges nothing for is imported at zero; an amount Stripe gives as
    anything but whole units, or an invoice Stripe gives no lines for, list the invoice
    with that reason."""
    co = stripe_company
    await turned_on(co)
    free = invoice("in_f", number="EX-0601")
    free["lines"]["data"].append({**free["lines"]["data"][0], "id": "il_f2", "description": "Setup",
                                  "amount": 0, "pricing": {"unit_amount_decimal": "0"}})
    odd = invoice("in_u", number="EX-0602")
    odd["lines"]["data"][0]["amount"] = 100.5
    part = invoice("in_p", number="EX-0603")
    part["lines"]["data"] = []
    co.relay.add(free, odd, part)
    result = await sync(co)
    assert sorted(reasons(result)) == ["Stripe gives no usable amount",
                                       "Stripe gives the invoice lines only in part"], reasons(result)
    assert await doc_of(co, "in_u") is None and await doc_of(co, "in_p") is None
    doc = await doc_of(co, "in_f")
    assert [(li["description"], li["line_total"]) for li in doc["line_items"]] == [("Consulting", 100.0), ("Setup", 0.0)]


async def test_stripe_invoice_tax_imported_and_unusable_quantity_listed(stripe_company):
    """Every tax Stripe charged is the invoice's tax; tax included in a line's amount comes
    off that line. A line of no usable quantity lists the invoice."""
    co = stripe_company
    await turned_on(co)
    taxed = invoice("in_t", number="EX-0701", amount=10000, total=16050)
    base = taxed["lines"]["data"][0]
    taxed["lines"]["data"] = [
        {**base, "taxes": [{"amount": 700, "tax_behavior": "exclusive"}]},
        {**base, "id": "il_t2", "description": "Hosting", "amount": 5350,
         "taxes": [{"amount": 350, "tax_behavior": "inclusive"}]},
    ]
    zero = invoice("in_z", number="EX-0702")
    zero["lines"]["data"][0]["quantity"] = 0
    co.relay.add(taxed, zero)
    result = await sync(co)
    assert reasons(result) == ["Stripe gives a line no usable quantity"], reasons(result)
    assert await doc_of(co, "in_z") is None
    doc = await doc_of(co, "in_t")
    assert (doc["subtotal"], doc["tax"], doc["total"]) == (150.0, 10.5, 160.5)
    assert [li["line_total"] for li in doc["line_items"]] == [100.0, 50.0]


def _uneven(iid: str, amount: int, qty: int, *, currency: str = "usd", tax_included: int = 0) -> dict:
    """An invoice of one line Stripe charges ``amount`` (minor units) for ``qty`` units, an amount
    the quantity does not divide, with ``tax_included`` of it tax included in the price."""
    inv = invoice(iid, number=f"EX-{iid[3:]}", amount=amount, currency=currency,
                  status="paid" if amount > 0 else "open")
    inv["lines"]["data"][0].update({"quantity": qty, "taxes": [{"amount": tax_included, "tax_behavior": "inclusive"}]
                                    if tax_included else []})
    if amount < 0:
        inv.update({"status": "paid", "amount_due": 0, "amount_paid": 0, "amount_remaining": 0,
                    "starting_balance": 0, "ending_balance": amount, "paid_out_of_band": False})
        inv["status_transitions"]["paid_at"] = inv["status_transitions"]["finalized_at"]
    return inv


async def test_stripe_line_amount_its_quantity_does_not_divide_imports_at_stripes_amount(stripe_company):
    """Stripe states a line's amount for its whole quantity: 3 units for 90.00 with 5.89 tax
    included, 15 units on a graduated price for 140.00 and the same 3 units on an invoice below
    zero (kept as a credit note) each import with Stripe's quantity, each line at Stripe's amount
    net of included tax, and lines plus tax at Stripe's total; the unit price is worked out from
    them and never keeps the document out. Lines that do not come to Stripe's total are still
    listed."""
    co = stripe_company
    await turned_on(co)
    mismatch = _uneven("in_qm", 9000, 3)
    mismatch["total"] = 9100
    co.relay.add(_uneven("in_q3", 9000, 3, tax_included=589), _uneven("in_q15", 14000, 15),
                 _uneven("in_qn", -9000, 3, tax_included=-589), mismatch)
    result = await sync(co)
    assert reasons(result) == ["Does not match the Stripe total"], reasons(result)
    assert await doc_of(co, "in_qm") is None
    expected = {"in_q3": ("invoice", 3, 84.11, 5.89, 90.0), "in_q15": ("invoice", 15, 140.0, 0.0, 140.0),
                "in_qn": ("credit_note", 3, 84.11, 5.89, 90.0)}
    for iid, (doc_type, qty, line_total, tax, total) in expected.items():
        doc = await doc_of(co, iid)
        assert doc is not None, (iid, reasons(result))
        (line,) = doc["line_items"]
        assert (doc["doc_type"], line["quantity"], line["line_total"]) == (doc_type, qty, line_total), (iid, line)
        assert (doc["subtotal"], doc["tax"], doc["total"]) == (line_total, tax, total), (iid, doc["total"])
        # The printed rate times the quantity comes back to the line total on the document.
        assert round_money(Decimal(str(line["unit_price"])) * qty, "USD") == Decimal(str(line_total)), (iid, line)


async def test_stripe_lines_keep_stripes_amounts_whatever_the_quantity_and_currency():
    """For any line amount, quantity, included tax and sign, in a currency of 2, 0 or 3 decimals,
    each line keeps Stripe's quantity and its amount net of included tax, the lines plus tax come
    to Stripe's total, and the unit price worked out from them is a stored amount, never a
    refusal (seeded draws plus the decisive cases: 1000 yen and 10.000 dinar for 3 units)."""
    import random
    from zoneinfo import ZoneInfo

    from celerp_docs.doc_service import _stripe_invoice_lines

    places = {"usd": 2, "jpy": 0, "kwd": 3}
    draws = random.Random(55)
    # Stripe takes a three-decimal amount only in tens (its last digit 0).
    step = {"usd": 1, "jpy": 1, "kwd": 10}
    cases = [("jpy", 1000, 3, 0, 1), ("kwd", 10000, 3, 0, 1), ("usd", 9000, 3, 589, -1)] + [
        (c, a * step[c], draws.randint(1, 999), draws.randint(0, a) * step[c], draws.choice((1, -1)))
        for c, a in ((draws.choice(list(places)), draws.randint(1, 10 ** 8)) for _ in range(300))]
    for currency, amount, qty, included, sign in cases:
        inv = _uneven("in_p", sign * amount, qty, currency=currency, tax_included=sign * included)
        lines, subtotal, tax = _stripe_invoice_lines(inv, currency.upper(), ZoneInfo("Asia/Bangkok"), sign)
        net = Decimal(amount - included).scaleb(-places[currency])
        (line,) = lines
        assert (line["quantity"], Decimal(str(line["line_total"])), subtotal, tax) == (
            qty, net, net, Decimal(included).scaleb(-places[currency])), (currency, amount, qty, included, sign)
        assert isinstance(line["unit_price"], float)
        assert round_money(Decimal(str(line["unit_price"])) * qty, currency.upper()) == net, (currency, amount, qty)


def _stripe_line(amount: int, qty: int = 1, *, discounts: tuple[int, ...] = (),
                 inclusive: tuple[int, ...] = (), exclusive: tuple[int, ...] = ()) -> dict:
    """A Stripe line item as Stripe sends it: ``amount`` for the whole quantity before
    discounts (minor units), its discount amounts and its taxes by behaviour."""
    return {"object": "line_item", "description": "Item", "quantity": qty, "amount": amount,
            "discount_amounts": [{"amount": d, "discount": "di_1"} for d in discounts],
            "taxes": [{"amount": t, "tax_behavior": "inclusive"} for t in inclusive]
            + [{"amount": t, "tax_behavior": "exclusive"} for t in exclusive]}


# (case, currency, sign, Stripe lines, Stripe total, expected (quantity, line_total) per line, tax).
# Every expected amount is read off the Stripe fixture by hand, never worked out by the code under test.
_STRIPE_LINE_GRID = [
    ("discount", "usd", 1, [_stripe_line(5000, 2, discounts=(1000,))], 4000, [(2, "40.00")], "0.00"),
    ("exclusive tax", "usd", 1, [_stripe_line(3000, 3, exclusive=(210,))], 3210, [(3, "30.00")], "2.10"),
    ("discount with inclusive tax", "usd", 1, [_stripe_line(10000, 4, discounts=(2000,), inclusive=(727,))],
     8000, [(4, "72.73")], "7.27"),
    # Package price: 25 units bought in packages of 10 at 5.00, three packages.
    ("package price", "usd", 1, [_stripe_line(1500, 25)], 1500, [(25, "15.00")], "0.00"),
    # Graduated: first 10 units at 10.00, the next 5 at 8.00.
    ("graduated price", "usd", 1, [_stripe_line(14000, 15)], 14000, [(15, "140.00")], "0.00"),
    ("mixed lines and taxes", "usd", 1,
     [_stripe_line(2000, 2, exclusive=(140,)), _stripe_line(3300, 1, inclusive=(300,)),
      _stripe_line(999, 7, discounts=(99,))], 6340, [(2, "20.00"), (1, "30.00"), (7, "9.00")], "4.40"),
    ("yen discount and exclusive tax", "jpy", 1, [_stripe_line(1000, 7, discounts=(100,), exclusive=(90,))],
     990, [(7, "900")], "90"),
    ("dinar discount and exclusive tax", "kwd", 1, [_stripe_line(10000, 3, discounts=(1000,), exclusive=(450,))],
     9450, [(3, "9.000")], "0.450"),
    ("dinar inclusive tax", "kwd", 1, [_stripe_line(10000, 3, inclusive=(480,))], 10000, [(3, "9.520")], "0.480"),
    # An invoice below zero, kept as a credit note: every Stripe amount comes in negative.
    ("below zero with discount and exclusive tax", "usd", -1,
     [_stripe_line(-5000, 2, discounts=(-1000,), exclusive=(-200,))], -4200, [(2, "40.00")], "2.00"),
    ("below zero yen inclusive tax", "jpy", -1, [_stripe_line(-1100, 3, inclusive=(-100,))], -1100,
     [(3, "1000")], "100"),
]


@pytest.mark.parametrize("case,currency,sign,stripe_lines,total,expected,tax",
                         _STRIPE_LINE_GRID, ids=[c[0] for c in _STRIPE_LINE_GRID])
async def test_stripe_line_grid_keeps_stripes_line_totals_and_quantities(case, currency, sign, stripe_lines,
                                                                          total, expected, tax):
    """Each Stripe line imports with Stripe's quantity and its amount less its discounts and any
    tax included in it, the lines plus every tax come to Stripe's total, and the unit price is a
    stored amount worked out from them: discounts, inclusive and exclusive tax, package and
    graduated prices, several lines, currencies of 0, 2 and 3 decimals and an invoice below zero."""
    from zoneinfo import ZoneInfo

    from celerp_docs.doc_service import _stripe_invoice_lines

    inv = {"total": total, "lines": {"object": "list", "data": stripe_lines, "has_more": False}}
    lines, subtotal, got_tax = _stripe_invoice_lines(inv, currency.upper(), ZoneInfo("Asia/Bangkok"), sign)
    assert [(li["quantity"], Decimal(str(li["line_total"]))) for li in lines] == [
        (q, Decimal(t)) for q, t in expected], case
    assert (subtotal, got_tax) == (sum(Decimal(t) for _, t in expected), Decimal(tax)), case
    for li in lines:
        assert isinstance(li["unit_price"], float), (case, li)
        assert round_money(Decimal(str(li["unit_price"])) * li["quantity"], currency.upper()) == Decimal(
            str(li["line_total"])), (case, li)


@pytest.mark.parametrize("case,stripe_lines,total,key", [
    ("discount left out of the total", [_stripe_line(5000, 2, discounts=(1000,))], 5000,
     "connectors.stripe_total_mismatch"),
    ("exclusive tax left out of the total", [_stripe_line(3000, 3, exclusive=(210,))], 3000,
     "connectors.stripe_total_mismatch"),
    ("no quantity", [_stripe_line(3000, 0)], 3000, "connectors.stripe_line_quantity"),
])
async def test_stripe_lines_off_stripes_total_are_listed(case, stripe_lines, total, key):
    """Lines that do not come to Stripe's total, or a line with no usable quantity, are still
    listed for a person, never imported."""
    from zoneinfo import ZoneInfo

    from celerp_docs.doc_service import StripeListed, _stripe_invoice_lines

    inv = {"total": total, "lines": {"object": "list", "data": stripe_lines, "has_more": False}}
    with pytest.raises(StripeListed) as listed:
        _stripe_invoice_lines(inv, "USD", ZoneInfo("Asia/Bangkok"))
    assert listed.value.detail["message_key"] == key, case


async def test_stripe_discounted_taxed_invoice_and_credit_note_import_at_stripes_amounts(stripe_company):
    """Through the sync: an invoice of 2 units for 50.00 less a 10.00 discount with 2.80 tax on
    top, and a credit note of 35.00 less 5.00 with 3.00 tax on top, each import with Stripe's
    quantity, line total, tax and total."""
    co = stripe_company
    await turned_on(co)
    co.relay.add(invoice("in_dx", amount=4280, lines=[_stripe_line(5000, 2, discounts=(1000,), exclusive=(280,))]))
    assert reasons(await sync(co)) == []
    note = _balance_note("in_dx", "cn_dx", 3300)
    note["lines"]["data"] = [_stripe_line(3500, 1, discounts=(500,), exclusive=(300,))]
    co.relay.change("credit_note.created", note)
    assert reasons(await sync(co)) == []
    doc = await doc_of(co, "in_dx")
    (line,) = doc["line_items"]
    assert (line["quantity"], line["line_total"], doc["subtotal"], doc["tax"], doc["total"]) == (
        2, 40.0, 40.0, 2.8, 42.8), doc
    (cn,) = [d for d in await docs_of(co, "credit_note") if d.get("original_doc_id")]
    (cline,) = cn["line_items"]
    assert (cline["quantity"], cline["line_total"], cn["subtotal"], cn["tax"], cn["total"]) == (
        1, 30.0, 30.0, 3.0, 33.0), cn


async def test_stripe_invoice_without_currency_or_number_listed(stripe_company):
    co = stripe_company
    await turned_on(co)
    nocode = invoice("in_nc", number="EX-0801")
    nocode["currency"] = None
    co.relay.add(nocode, invoice("in_nn", number=None))
    result = await sync(co)
    assert sorted(reasons(result)) == ["Invoice has no currency in Stripe",
                                       "Invoice has no number in Stripe"], reasons(result)
    assert await doc_of(co, "in_nc") is None and await doc_of(co, "in_nn") is None


async def test_stripe_void_counted_once(stripe_company):
    """An imported invoice voided in Stripe is voided once: the run that voids it counts one
    update, and reading the void again changes nothing."""
    co = stripe_company
    await turned_on(co)
    await _imported(co, invoice("in_v", status="open"))
    co.relay.change("invoice.voided", invoice("in_v", status="void"))
    first = await sync(co)
    assert (first.created, first.updated, reasons(first)) == (0, 1, []), (first.created, first.updated)
    assert (await doc_of(co, "in_v"))["status"] == "void"
    co.relay.change("invoice.voided", invoice("in_v", status="void"))
    again = await sync(co)
    assert (again.created, again.updated, reasons(again)) == (0, 0, []), (again.updated, reasons(again))


async def test_stripe_invoice_without_customer_imported_without_contact(stripe_company):
    co = stripe_company
    await turned_on(co)
    inv = invoice("in_w", number="EX-0901")
    inv.update(customer=None, customer_name=None, customer_email=None)
    co.relay.add(inv)
    result = await sync(co)
    assert result.ok and result.created == 1 and not reasons(result), reasons(result)
    assert (await doc_of(co, "in_w"))["contact_id"] is None


async def test_stripe_invoice_takes_its_contacts_email(stripe_company):
    # An invoice that kept no customer email shows the email of the contact it goes to.
    co = stripe_company
    await turned_on(co)
    inv = invoice("in_e1", number="EX-1201", cust=customer("cus_e", email="billing@buyer.test"))
    inv["customer_email"] = None
    assert (await _imported(co, inv))["contact_email"] == "billing@buyer.test"


async def test_stripe_invoice_naming_its_customer_by_id(stripe_company):
    """Stripe may name an invoice's customer by id only: the invoice goes to the contact
    imported for that customer, which keeps its name and email."""
    co = stripe_company
    await turned_on(co)
    first = await _imported(co, invoice("in_i1", number="EX-1001", cust=customer("cus_i", name="Id Buyer")))
    later = invoice("in_i2", number="EX-1002", cust=customer("cus_i", name="Id Buyer"))
    later["customer"] = "cus_i"
    co.relay.change("invoice.finalized", later)
    result = await sync(co)
    assert (result.created, reasons(result)) == (1, []), (result.created, reasons(result))
    assert (await doc_of(co, "in_i2"))["contact_id"] == first["contact_id"]
    contact = (await co.api.get(f"/crm/contacts/{first['contact_id']}", headers=co.headers)).json()
    assert (contact["name"], contact["email"]) == ("Id Buyer", "buyer@example.com")


async def test_stripe_unchanged_invoice_read_again_changes_nothing(stripe_company):
    co = stripe_company
    await turned_on(co)
    before = await _imported(co, invoice("in_u1", number="EX-1101"))
    co.relay.change("invoice.updated", invoice("in_u1", number="EX-1101"))
    result = await sync(co)
    assert (result.created, result.updated, reasons(result)) == (0, 0, []), (result.updated, reasons(result))
    assert await doc_of(co, "in_u1") == before


async def test_stripe_object_of_another_kind_is_left_alone(stripe_company):
    """The order sync imports invoices, credit notes and customer changes only; any other
    Stripe object handed to it records nothing and lists nothing."""
    from celerp.connectors.base import ConnectorContext, SyncEntity, SyncResult
    from celerp.connectors.stripe import StripeConnector

    co = stripe_company
    await turned_on(co)
    result = SyncResult(SyncEntity.ORDERS, attention=[])
    ctx = ConnectorContext(company_id=co.cid, access_token="")
    await StripeConnector()._import(ctx, invoice("sub_1", number=None) | {"object": "subscription"},
                                    None, result)
    assert (result.created, result.updated, result.attention) == (0, 0, [])


# -- Payments that pay no Celerp invoice, and the migration --------------------

async def test_invoice_payment_not_in_stripe_is_listed_with_its_reason(stripe_company):
    """An invoice Stripe marks paid with no Stripe payment, or one another installation
    imported, is listed with what the person should do; the invoice itself still imports."""
    co = stripe_company
    await turned_on(co)
    outside = invoice("in_outside", number="EX-0301")
    outside["payments"]["data"] = []
    co.relay.add(outside, invoice("in_else", number="EX-0302"), invoice("in_moved", number="EX-0303"),
                 invoice("in_closed", number="EX-0304"))
    co.relay.adopt_answer["in_else"] = httpx.Response(
        409, json={"detail": {"code": "adopted_elsewhere", "message": "adopted elsewhere"}})
    co.relay.adopt_answer["in_moved"] = httpx.Response(
        409, json={"detail": {"code": "adopted_for_another_destination", "message": "elsewhere here"}})
    co.relay.adopt_answer["in_closed"] = httpx.Response(
        409, json={"detail": {"code": "payment_not_admitted", "message": "Online payment is closed for this company"}})
    result = await sync(co)
    assert result.ok, reasons(result)
    why = {a["id"]: reason_text(a) for a in result.attention}
    assert why == {"in_outside": "Paid outside Stripe. Record the payment in Celerp.",
                   "in_else": "Imported by another Celerp installation",
                   "in_moved": "Imported for another company or document in this Celerp",
                   "in_closed": "Celerp Connect is not taking Stripe payments or changes for this company right now. "
                                "Its Stripe account may need reconnecting or may be disconnecting, or the company's "
                                "online payments may be closed. Check Stripe under Connectors."}, result.attention
    assert await doc_of(co, "in_outside") is not None and await doc_of(co, "in_else") is not None


def _settled_kinds():
    from celerp.connectors import stripe as connector
    return sorted(k for k, rule in connector._LIVENESS.items() if rule == connector._SETTLED)


@pytest.mark.parametrize("listed", [True, False], ids=["listed_again", "past_the_watermark"])
@pytest.mark.parametrize("kind", _settled_kinds())
async def test_carried_entry_asking_to_settle_drops_once_celerp_settled_it(stripe_company, kind, listed):
    """Every carried kind that asks a person to settle an invoice in Celerp: once the Celerp
    invoice is paid, the next run drops it without asking the relay anything about it, whether
    Stripe lists the invoice again or the run reads only what changed since its watermark."""
    from celerp.accounting_roles import refusal
    from celerp.connectors.stripe import StripeConnector

    co = stripe_company
    await turned_on(co)
    outside = invoice("in_outside", number="EX-0301")
    outside["payments"]["data"] = []
    outside["paid_out_of_band"] = True
    co.relay.add(outside)
    assert [a for a in (await sync(co)).attention if a["id"] == "in_outside"]
    doc = await doc_of(co, "in_outside")
    r = await co.api.post(f"/docs/{doc.get('entity_id') or doc.get('id')}/payment", headers=co.headers, json={
        "amount": float(doc["amount_outstanding"]), "method": "cash", "bank_account": "1111",
        "payment_date": doc["issue_date"]})
    assert r.status_code < 300, r.text
    co.relay.requests.clear()
    carried = [{"id": "in_outside", "label": "EX-0301", "reason": refusal(kind, "listed")}]
    since = None if listed else datetime.now(timezone.utc)
    from celerp.connectors.execution import connector_execution
    async with connector_execution(co.cid, "stripe", "manual_sync", ["orders"]) as ex:
        result = await StripeConnector().sync_orders(ex.ctx, since=since, attention=carried)
    assert result.ok and not [a for a in result.attention if a["id"] == "in_outside"], result.attention
    assert not [q for q in co.relay.requests if "in_outside" in str(q.url) or q.url.path.endswith("/adopt")]


async def test_every_carried_kind_has_a_liveness_rule():
    """Each reason a Stripe sync lists a record with (a catalog key catalog_refusal or refusal
    is given in the connector) has its rule for the next run (_LIVENESS)."""
    import ast
    import inspect

    from celerp.connectors import stripe as connector

    tree = ast.parse(inspect.getsource(connector))
    keys = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and getattr(node.func, "id", None) in ("catalog_refusal", "refusal"):
            arg = node.args[0]
            if isinstance(arg, ast.Subscript):  # RELAY_REFUSED[code], _MODULE_OFF[off]
                keys |= set(getattr(connector, arg.value.id).values())
            elif isinstance(arg, ast.IfExp):
                keys |= {getattr(connector, arg.body.id), getattr(connector, arg.orelse.id)}
            else:
                keys.add(arg.value if isinstance(arg, ast.Constant) else getattr(connector, arg.id))
    # The no-Celerp-action line follows a held refusal's own line; _kind reads the first line only.
    keys.discard(connector._NO_CELERP_ACTION)
    assert keys and keys <= set(connector._LIVENESS), keys - set(connector._LIVENESS)


async def test_unlinked_payment_lands_unmatched(stripe_company):
    co = stripe_company
    await turned_on(co)
    co.relay.unlinked = [{"id": "pi_link", "object": "payment_intent", "amount_received": 2500,
                          "currency": "usd", "created": epoch("2026-03-10T10:00:00")}]
    co.relay.add(co.relay.unlinked[0])
    assert (await sync(co)).ok
    adopted = next(a for a in co.relay.adopted if a["object_id"] == "pi_link")
    # It is kept on the company's books, fixed when it is adopted, as a payment page fixes them.
    assert adopted["entity_id"] is None and adopted["context"]["base_currency"] == "USD", adopted
    assert set(adopted["context"]) == {"deposit_account", "timezone", "base_currency", "rate"}
    await co.relay.deliver()
    rows = (await co.api.get("/payments/unmatched", headers=co.headers)).json()
    row = next(r for r in rows.get("items", rows) if r["reference"] == "pi_link")
    assert row["document_id"] is None
    from unittest.mock import AsyncMock, patch
    paid = AsyncMock(return_value={"entitlement_known": True, "entitled": True})
    with patch("ui.api_client.get_relay_status", new=paid):
        page = await co.ui.get("/settings/payments")
    assert "No invoice in Celerp" in page.text
    r = await co.api.post("/docs", headers=co.headers, json={
        "doc_type": "invoice", "contact_name": "Buyer",
        "line_items": [{"description": "Item", "quantity": 1, "unit_price": 25.0}], "total": 25.0,
        "currency": "USD"})
    eid = r.json()["id"]
    await co.api.post(f"/docs/{eid}/finalize", headers=co.headers)
    r = await co.api.post("/payments/unmatched/record", headers=co.headers,
                          json={"reference": row["reference"], "entity_id": eid})
    assert r.status_code == 200, r.text


async def test_unlinked_payments_follow_the_relay_cursor_past_empty_pages(stripe_company):
    # The relay lists settled payments one Stripe page at a time; a page whose payments are
    # all Celerp's own comes back empty while more follow, and the sync keeps reading.
    co = stripe_company
    await turned_on(co)
    pays = [{"id": f"pi_late{n}", "object": "payment_intent", "amount_received": 1000 + n,
             "currency": "usd", "created": epoch("2026-03-10T10:00:00")} for n in range(2)]
    for pay in pays:
        co.relay.add(pay)
    co.relay.unlinked_pages = [[], [pays[0]], [], [pays[1]]]
    assert (await sync(co)).ok
    assert {"pi_late0", "pi_late1"} <= {a["object_id"] for a in co.relay.adopted}
    cursors = [r.url.params.get("cursor") for r in co.relay.requests
               if r.url.path.endswith("/unlinked_payments")]
    assert cursors == [None, "charge:1", "charge:2", "charge:3"]


async def test_unlinked_payment_recorded_only_when_it_settled_since_import_from(stripe_company):
    """The import boundary on the adopt path: whatever a listing names, a payment made and
    settled before import-from (in the Stripe opening figure) is not recorded, nor one that
    names no settlement; one made before and settled after it is, as is one made after it."""
    co = stripe_company
    await turned_on(co)  # import-from 2026-01-01, Bangkok
    payments = {"pi_before": ("2025-12-20T10:00:00", "2025-12-25T10:00:00"),
                "pi_unknown": ("2025-12-20T10:00:00", None),
                "pi_across": ("2025-12-20T10:00:00", "2026-01-03T10:00:00"),
                "pi_after": ("2026-01-05T10:00:00", "2026-01-05T10:00:00")}
    listed = [{"id": pid, "object": "payment_intent", "amount": 2500, "currency": "usd",
               "created": epoch(made), "settled": settled and epoch(settled)}
              for pid, (made, settled) in payments.items()]
    for payment in listed:
        co.relay.add(payment)
    co.relay.answer = {"/api/unlinked_payments": httpx.Response(200, json={
        "object": "list", "data": listed, "has_more": False, "next_cursor": None})}
    assert (await sync(co)).ok
    assert sorted(a["object_id"] for a in co.relay.adopted) == ["pi_across", "pi_after"]


async def test_a_payment_stripe_settles_after_a_sync_is_recorded_once_with_its_settlement_date(
        stripe_company):
    """Stripe reports a payment succeeded before its balance transaction exists (an
    asynchronous capture). A sync that runs in between is told of no payment: nothing is
    recorded and nothing listed. Once Stripe settles it the relay lists it from its
    settlement, so the next sync, reading from its watermark, records it once, dated when
    Stripe settled it; the listing never starts before the watermark."""
    co = stripe_company
    await turned_on(co)
    made = epoch("2026-03-10T10:00:00")  # reported succeeded long before the first sync
    co.relay.unlinked = []
    first = await sync(co)
    assert first.ok and co.relay.adopted == [] and first.attention == [], first.attention
    settled = int(datetime.now(timezone.utc).timestamp())  # Stripe settles it after that sync
    pay = {"id": "pi_async", "object": "payment_intent", "amount_received": 2500,
           "currency": "usd", "created": made, "settled": settled}
    co.relay.unlinked = [pay]
    co.relay.add(pay)
    recorded = await sync(co)
    assert recorded.ok and recorded.attention == [], recorded.attention
    assert [a["object_id"] for a in co.relay.adopted] == ["pi_async"]
    (delivered,) = [d for d in co.relay.pending if d["reference"] == "pi_async"]
    assert delivered["paid_at"] == datetime.fromtimestamp(settled, timezone.utc).isoformat()
    co.relay.unlinked = []  # the relay leaves out a payment it has recorded
    assert (await sync(co)).ok
    starts = [int(r.url.params["created[gte]"]) for r in co.relay.requests
              if r.url.path.endswith("/unlinked_payments")]
    assert len(starts) == 3 and all(start > made for start in starts[1:])  # the watermark, never held back
    assert [a["object_id"] for a in co.relay.adopted] == ["pi_async"]  # never twice


async def test_unlinked_payment_in_another_currency_waits_unmatched(stripe_company):
    # A payment with no invoice in a currency the books have no rate for is asked for on books
    # with no rate and waits as one unmatched payment; a person records it on an invoice's books.
    co = stripe_company
    await turned_on(co)
    co.relay.unlinked = [{"id": "pi_eur", "object": "payment_intent", "amount_received": 2500,
                          "currency": "eur", "created": epoch("2026-03-10T10:00:00")}]
    co.relay.add(co.relay.unlinked[0])
    result = await sync(co)
    assert result.ok and not result.attention, reasons(result)
    await _waits_unmatched(co, "pi_eur")


async def test_an_unlinked_payment_the_books_refused_is_imported_once_they_take_it(stripe_company, monkeypatch):
    """A payment with no invoice that the company's books refuse is listed with its reason;
    Stripe lists it only in the run its watermark covers, so each later run tries it again,
    and it imports, and drops off the list, once the books take it."""
    from celerp.accounting_roles import Refused
    from celerp.connectors import upsert
    co = stripe_company
    await turned_on(co)
    pay = {"id": "pi_books", "object": "payment_intent", "amount_received": 2500, "currency": "usd",
           "created": epoch("2026-03-10T10:00:00")}
    co.relay.unlinked = [pay]
    co.relay.add(pay)
    books = upsert.stripe_payment_books

    async def refused(company_id):
        raise Refused("error.rate_required", currency="EUR", base="THB")
    monkeypatch.setattr(upsert, "stripe_payment_books", refused)
    first = await sync(co)
    assert first.ok and [a["id"] for a in first.attention] == ["pi_books"], first.attention
    co.relay.unlinked = []
    still = await sync(co)
    assert still.ok and [a["id"] for a in still.attention] == ["pi_books"], still.attention
    assert not co.relay.adopted
    monkeypatch.setattr(upsert, "stripe_payment_books", books)
    taken = await sync(co)
    assert taken.ok and not taken.attention, taken.attention
    assert [a["object_id"] for a in co.relay.adopted] == ["pi_books"]
    assert co.relay.adopted[0]["context"]["base_currency"] == "USD"


async def test_a_refused_payment_stripe_lists_again_is_offered_once_per_sync(stripe_company, monkeypatch):
    """A payment the books refused stays listed for the next sync to try again. When Stripe
    lists it in that sync as well, the sync offers it to the relay once, not once for the
    listing and again for the line it carried."""
    from celerp.accounting_roles import Refused
    from celerp.connectors import upsert
    co = stripe_company
    await turned_on(co)
    pay = {"id": "pi_twice", "object": "payment_intent", "amount_received": 2500, "currency": "usd",
           "created": epoch("2026-03-10T10:00:00")}
    co.relay.unlinked = [pay]
    co.relay.add(pay)
    books = upsert.stripe_payment_books

    async def refused(company_id):
        raise Refused("error.rate_required", currency="EUR", base="THB")
    monkeypatch.setattr(upsert, "stripe_payment_books", refused)
    first = await sync(co)
    assert first.ok and [a["id"] for a in first.attention] == ["pi_twice"], first.attention
    monkeypatch.setattr(upsert, "stripe_payment_books", books)
    # The relay names it again inside this run's window as well as the line carried over.
    co.relay.unlinked = [{**pay, "settled": int(datetime.now(timezone.utc).timestamp()) + 3600}]
    taken = await sync(co)
    assert taken.ok and not taken.attention, taken.attention
    assert [a["object_id"] for a in co.relay.adopted] == ["pi_twice"]


async def test_unmatched_document_nullable_migration(real_engine):
    import sqlalchemy as sa
    async with real_engine.connect() as conn:
        nullable = (await conn.execute(sa.text(
            "SELECT is_nullable FROM information_schema.columns "
            "WHERE table_name = 'unmatched_payments' AND column_name = 'document'"))).scalar_one()
    assert nullable == "YES"
    from pathlib import Path
    versions = Path(__file__).resolve().parents[1] / "celerp" / "migrations" / "versions"
    revisions = [p for p in versions.glob("*.py") if "unmatched_payments" in p.read_text()
                 and "nullable=True" in p.read_text() and "document" in p.read_text()]
    assert revisions, "a forward revision makes unmatched_payments.document nullable"
    text = revisions[-1].read_text()
    assert "UPDATE" not in text.upper().split("DEF DOWNGRADE")[0]


async def test_stripe_link_fields_not_patchable(stripe_company):
    co = stripe_company
    r = await co.api.post("/docs", headers=co.headers, json={
        "doc_type": "invoice", "contact_name": "Buyer",
        "line_items": [{"description": "Item", "quantity": 1, "unit_price": 5.0}], "total": 5.0})
    eid = r.json()["id"]
    for field, value in (("stripe_subscription_id", "sub_1"),
                         ("billing_owner", {"owner": "celerp", "until": "2026-05-01"})):
        r = await co.api.patch(f"/docs/{eid}", headers=co.headers, json={"fields_changed": {field: {"new": value}}})
        assert r.status_code == 422, (field, r.text)


async def test_stripe_object_read_without_relay_answer_fails_the_run(stripe_company):
    """A plain 404 for one object (no answer from the relay saying Stripe lacks it) fails the
    run with the relay's status: the object is not listed as gone and the next run reads the
    change again."""
    co = stripe_company
    await turned_on(co)
    assert (await sync(co)).ok
    await runs_earlier(co, timedelta(hours=1))
    co.relay.change("invoice.finalized", invoice(created="2026-03-01T09:00:00"))
    co.relay.answer = {"/api/invoices/in_1": httpx.Response(404, text="Not Found")}
    failed = await sync(co)
    assert not failed.ok and "No longer in Stripe" not in reasons(failed)
    assert any("404" in str(e) for e in failed.errors), failed.errors
    co.relay.answer = {}
    assert (await sync(co)).ok and await doc_of(co, "in_1") is not None


async def test_stripe_relay_calls_carry_the_connect_session(stripe_company, monkeypatch):
    co = stripe_company
    monkeypatch.setattr("celerp.gateway.state.relay_session_headers",
                        lambda: {"X-Session-Token": "test-session-token"})
    await turned_on(co)
    co.relay.add(invoice())
    assert (await sync(co)).ok
    stripe_calls = [r for r in co.relay.requests if "/connectors/stripe/" in r.url.path]
    assert stripe_calls
    assert all(r.headers.get("X-Session-Token") == "test-session-token" for r in stripe_calls)


async def test_stripe_balance_at_keeps_each_currency_apart(stripe_relay):
    from celerp.connectors.stripe import balance_at
    stripe_relay.balance = {"object": "balance", "available": [{"amount": 20000, "currency": "usd"},
                                                               {"amount": 5000, "currency": "eur"}],
                            "pending": [{"amount": 1000, "currency": "eur"}]}
    stripe_relay.balance_transactions = [balance_txn("txn_1", 3000, "2026-02-01T00:00:00", currency="usd"),
                                         balance_txn("txn_2", 2000, "2026-02-02T00:00:00", currency="eur"),
                                         balance_txn("txn_0", 700, "2025-12-31T00:00:00", currency="usd")]
    # Only the movements since the instant are taken off (Stripe's created[gte]).
    assert await balance_at(datetime(2026, 1, 1, tzinfo=timezone.utc), ACCOUNT) == {"USD": 17000, "EUR": 4000}


async def test_stripe_balance_at_reads_again_when_a_move_lands_between_the_balance_and_its_page(stripe_relay, monkeypatch):
    """A movement made just after Stripe answers the balance is in the newest page but not in
    that balance: the read is made again, so the figure never takes off what the balance did
    not hold."""
    from celerp.connectors.stripe import balance_at
    monkeypatch.setattr("celerp.connectors.stripe._BALANCE_READS", {})
    stripe_relay.balance = {"object": "balance", "available": [{"amount": 20000, "currency": "usd"}], "pending": []}
    stripe_relay.balance_transactions = [balance_txn("txn_1", 3000, "2026-02-01T00:00:00")]
    answered = stripe_relay._one

    def lands_after_the_first_balance(request, resource, object_id):
        response = answered(request, resource, object_id)
        if resource == "balance" and len(stripe_relay.asked("/api/balance")) - len(
                stripe_relay.asked("/api/balance_transactions")) == 1:
            stripe_relay.balance_transactions.append(balance_txn("txn_new", 500, "2026-03-01T00:00:00"))
            stripe_relay.balance = {"object": "balance", "available": [{"amount": 20500, "currency": "usd"}],
                                    "pending": []}
        return response
    monkeypatch.setattr(stripe_relay, "_one", lands_after_the_first_balance)

    assert await balance_at(datetime(2026, 1, 1, tzinfo=timezone.utc), ACCOUNT) == {"USD": 17000}
    balances = len(stripe_relay.asked("/api/balance")) - len(stripe_relay.asked("/api/balance_transactions"))
    assert balances == 2


def _slow_balance_history(relay, monkeypatch, *, moves: int, page: int = 5) -> None:
    """``moves`` card payments of 1.00 since 2026-02-01 and one before it, listed ``page`` at a
    time by a relay that takes 50 ms a page, while one ask reads for 200 ms (the newest page is
    read twice around the balance, so an ask needs room for both and one more page)."""
    import asyncio
    monkeypatch.setattr("celerp.connectors.stripe._BALANCE_READS", {})
    monkeypatch.setattr("celerp.connectors.stripe._BALANCE_READ_S", 0.2)
    relay.balance = {"object": "balance", "available": [{"amount": 100000, "currency": "usd"}], "pending": []}
    relay.balance_transactions = [balance_txn("txn_old", 700, "2026-01-15T00:00:00"), *(
        balance_txn(f"txn_{i}", 100, (datetime(2026, 2, 1) + timedelta(hours=i)).isoformat()) for i in range(moves))]
    relay.page_size = page
    listed = relay._list

    async def slow(request, resource):
        await asyncio.sleep(0.05)
        return listed(request, resource)
    monkeypatch.setattr(relay, "_list", slow)


async def _ask_until_read(instant: datetime, asks: int = 30) -> tuple[dict, list[int]]:
    """The balance at ``instant`` once read, and the movement count each unfinished ask named."""
    from celerp.connectors.stripe import BalanceReadUnfinished, balance_at
    unfinished = []
    for _ in range(asks):
        try:
            return await balance_at(instant, ACCOUNT), unfinished
        except BalanceReadUnfinished as e:
            unfinished.append(e.read)
    raise AssertionError(f"never finished: {unfinished}")


async def test_stripe_balance_at_reads_a_long_history_across_asks_without_rereading(stripe_relay, monkeypatch):
    """A history longer than one ask can read is refused with how far it got, and each later
    ask carries on from there: every page is read once, and the answer is exact."""
    _slow_balance_history(stripe_relay, monkeypatch, moves=40)
    instant = datetime(2026, 2, 1, tzinfo=timezone.utc)

    held, unfinished = await _ask_until_read(instant)

    assert held == {"USD": 100000 - 40 * 100}
    assert unfinished and unfinished == sorted(unfinished) and 0 < unfinished[0] < 40
    pages = stripe_relay.asked("/api/balance_transactions")
    assert len(pages) == 9  # the newest page before and after the balance, then each page of 5 once
    assert len({r.url.params.get("starting_after") for r in pages}) == 8
    assert len(stripe_relay.asked("/api/balance")) - len(pages) == 1  # the balance once, when the read began


async def test_stripe_balance_at_after_a_finished_read_reads_only_what_moved_since(stripe_relay, monkeypatch):
    """A finished read is kept: a later ask reads the balance now with the newest page, and
    takes off only the movements made since; a page that does not carry on into the kept read
    (another account behind the relay) starts the read again."""
    _slow_balance_history(stripe_relay, monkeypatch, moves=12)
    instant = datetime(2026, 2, 1, tzinfo=timezone.utc)
    assert (await _ask_until_read(instant))[0] == {"USD": 98800}

    stripe_relay.balance_transactions.append(balance_txn("txn_new", 300, "2026-03-01T00:00:00"))
    stripe_relay.balance["available"][0]["amount"] += 300
    before = len(stripe_relay.asked("/api/balance_transactions"))
    assert (await _ask_until_read(instant)) == ({"USD": 98800}, [])
    assert len(stripe_relay.asked("/api/balance_transactions")) == before + 2  # newest page, before and after

    stripe_relay.balance_transactions = [balance_txn(f"txn_b{i}", 50, "2026-02-03T00:00:00") for i in range(3)]
    stripe_relay.balance = {"object": "balance", "available": [{"amount": 5000, "currency": "usd"}], "pending": []}
    assert (await _ask_until_read(instant))[0] == {"USD": 4850}


async def test_stripe_balance_at_drops_a_read_stripe_breaks_off(stripe_relay, monkeypatch):
    """A read the relay breaks off part way is refused as Stripe cannot say, and the next ask
    starts again rather than carrying on from a read it cannot trust."""
    from celerp.connectors import stripe as connector
    from celerp.connectors.stripe import BalanceReadUnfinished, balance_at
    _slow_balance_history(stripe_relay, monkeypatch, moves=40)
    instant = datetime(2026, 2, 1, tzinfo=timezone.utc)
    with pytest.raises(BalanceReadUnfinished):
        await balance_at(instant, ACCOUNT)
    stripe_relay.answer["/api/balance_transactions"] = httpx.Response(400)
    with pytest.raises(httpx.HTTPError):
        await balance_at(instant, ACCOUNT)
    assert connector._BALANCE_READS == {}
    del stripe_relay.answer["/api/balance_transactions"]
    assert (await _ask_until_read(instant))[0] == {"USD": 96000}


async def test_stripe_invoice_not_offered_to_an_accounting_push(stripe_company):
    """An invoice imported from Stripe is already in the books it came from: no accounting
    connection is offered it to push."""
    from celerp_docs.doc_service import invoice_for_push, list_unsynced_invoices
    co = stripe_company
    await turned_on(co)
    co.relay.add(invoice())
    assert (await sync(co)).ok
    doc = await doc_of(co, "in_1")
    assert doc["entity_id"] not in {i["entity_id"] for i in await list_unsynced_invoices(co.cid, "xero")}
    assert (await invoice_for_push(co.cid, doc["entity_id"], "xero"))["imported"] is True


# Every refusal the relay can answer a payment record with (RELAY_REFUSED), one it words itself
# and one it does not word: each is asked for again on the next sync.
_ADOPT_REFUSALS = {
    "adopted_elsewhere": {"code": "adopted_elsewhere", "message": "adopted elsewhere"},
    "adopted_for_another_destination": {"code": "adopted_for_another_destination", "message": "elsewhere here"},
    "payment_not_admitted": {"code": "payment_not_admitted", "message": "Online payment is closed for this company"},
    "worded": {"code": "invoice_held", "message": "The relay says why"},
    "unworded": {"code": "invoice_held"},
}


@pytest.mark.parametrize("paid_as", ["payment_intent", "charge"])
@pytest.mark.parametrize("refused", sorted(_ADOPT_REFUSALS))
async def test_a_refused_unlinked_payment_is_asked_again_until_it_is_recorded(stripe_company, refused, paid_as):
    """A payment that pays no invoice which the relay refuses is listed with the refusal; Stripe
    lists it only in the run its watermark covers, so each later run asks for it again, still
    listed while the refusal holds, and recorded, and off the list, once it no longer does. A
    run that fails reading Stripe in between leaves the list as it was."""
    co = stripe_company
    await turned_on(co)
    pid = ("pi_" if paid_as == "payment_intent" else "ch_") + "refused"
    pay = {"id": pid, "object": paid_as, "amount_received": 2500, "currency": "usd",
           "created": epoch("2026-03-10T10:00:00")}
    co.relay.unlinked = [pay]
    co.relay.add(pay)
    co.relay.adopt_answer[pid] = httpx.Response(409, json={"detail": _ADOPT_REFUSALS[refused]})
    first = await sync(co)
    assert first.ok and [a["id"] for a in first.attention] == [pid] and reasons(first)[0], first.attention
    co.relay.unlinked = []
    co.relay.answer = {"/api/unlinked_payments": httpx.Response(503)}
    failed = await sync(co)
    assert not failed.ok and failed.errors[0].startswith("Stripe API error"), failed.errors
    co.relay.answer = {}
    still = await sync(co)
    assert still.ok and [a["id"] for a in still.attention] == [pid], still.attention
    assert [a["object_id"] for a in co.relay.adopted] == [pid, pid]
    co.relay.adopt_answer.clear()
    recorded = await sync(co)
    assert recorded.ok and not recorded.attention, recorded.attention
    assert [a["object_id"] for a in co.relay.adopted] == [pid, pid, pid]
    assert [d["reference"] for d in co.relay.pending] == [pid]
    assert (await sync(co)).ok and len(co.relay.adopted) == 3


_NO_CELERP_ACTION = ("Celerp can't record this payment in this company. Check it against your books, "
                     "then mark it reconciled so Celerp stops asking for it.")


def _held_for_good():
    from celerp.connectors import stripe as connector
    return sorted(connector._HELD_FOR_GOOD)


@pytest.mark.parametrize("code", _held_for_good())
async def test_a_payment_refused_for_good_can_be_marked_reconciled_and_unmarked(stripe_company, code):
    """A payment that pays no invoice refused for a reason no Celerp action clears says so and
    offers the reconciled mark. Once marked it stays listed as marked and the relay is not asked
    for it again, even while Stripe still lists it; Undo brings the ask back on the next sync."""
    co = stripe_company
    await turned_on(co)
    pid = "pi_held"
    pay = {"id": pid, "object": "payment_intent", "amount_received": 2500, "currency": "usd",
           "created": epoch("2026-03-10T10:00:00")}
    co.relay.unlinked = [pay]
    co.relay.add(pay)
    co.relay.adopt_answer[pid] = httpx.Response(409, json={"detail": {"code": code, "message": "held"}})
    first = await sync(co)
    [entry] = first.attention
    assert entry["signature"] == pid and not entry.get("reconciled"), entry
    assert reason_text(entry).endswith(_NO_CELERP_ACTION), reason_text(entry)
    asks = len(co.relay.adopted)
    url = f"/connectors/stripe/payments/{pid}/reconciled"
    r = await co.api.post(url, headers=co.headers, json={"signature": "pi_other"})
    assert r.status_code == 409, r.text
    # The person marks it on the card.
    r = await co.ui.post(f"/settings/connectors/stripe/attention/{pid}/reconciled", data={"signature": pid},
                         headers={"HX-Request": "true"})
    from ui.i18n import t
    assert r.status_code == 200 and str(t("connectors.stripe_balance_reconciled")) in html.unescape(r.text), r.text
    for _ in range(2):
        marked = await sync(co)
        assert marked.ok and [(a["id"], a.get("reconciled")) for a in marked.attention] == [(pid, True)]
        assert len(co.relay.adopted) == asks, co.relay.adopted
    r = await co.api.delete(url, headers=co.headers)
    assert r.status_code == 200 and r.json()["entry"]["reconciled"] is False, r.text
    co.relay.unlinked = []
    again = await sync(co)
    assert again.ok and [(a["id"], bool(a.get("reconciled"))) for a in again.attention] == [(pid, False)]
    assert len(co.relay.adopted) == asks + 1
    co.relay.adopt_answer.clear()
    recorded = await sync(co)
    assert recorded.ok and not recorded.attention, recorded.attention


async def test_a_relay_refusal_that_is_not_a_json_object_is_listed(stripe_company):
    """A relay refusal whose body is JSON but not an object (a list) names no code: the
    invoice is listed as not recorded and the sync goes on."""
    co = stripe_company
    await turned_on(co)
    co.relay.add(invoice("in_odd", number="EX-0400"))
    co.relay.adopt_answer["in_odd"] = httpx.Response(409, json=[])
    result = await sync(co)
    assert result.ok
    [entry] = result.attention
    assert entry["id"] == "in_odd" and reason_text(entry).startswith("Stripe payment not recorded"), entry


@pytest.mark.parametrize("refused", sorted(set(_ADOPT_REFUSALS) - set(_held_for_good())))
async def test_a_payment_refused_for_now_offers_no_mark(stripe_company, refused):
    """A refusal Stripe, the relay or the books can still lift is asked again on every sync and
    offers no mark: the API refuses one for it, so it is never silenced by hand."""
    co = stripe_company
    await turned_on(co)
    pid = "pi_for_now"
    pay = {"id": pid, "object": "payment_intent", "amount_received": 2500, "currency": "usd",
           "created": epoch("2026-03-10T10:00:00")}
    co.relay.unlinked = [pay]
    co.relay.add(pay)
    co.relay.adopt_answer[pid] = httpx.Response(409, json={"detail": _ADOPT_REFUSALS[refused]})
    [entry] = (await sync(co)).attention
    assert "signature" not in entry and _NO_CELERP_ACTION not in reason_text(entry), entry
    r = await co.api.post(f"/connectors/stripe/payments/{pid}/reconciled", headers=co.headers,
                          json={"signature": pid})
    assert r.status_code == 409, r.text


@pytest.mark.parametrize("code", _held_for_good())
async def test_an_invoice_refused_for_good_still_asks_to_be_settled_in_celerp(stripe_company, code):
    """An invoice is settled in Celerp, so a refusal of its payment offers no mark."""
    co = stripe_company
    await turned_on(co)
    co.relay.add(invoice("in_held", number="EX-0311"))
    co.relay.adopt_answer["in_held"] = httpx.Response(409, json={"detail": {"code": code, "message": "held"}})
    [entry] = (await sync(co)).attention
    assert entry["id"] == "in_held" and "signature" not in entry, entry
    assert _NO_CELERP_ACTION not in reason_text(entry)


@pytest.mark.parametrize("refused", sorted(_ADOPT_REFUSALS))
async def test_a_refused_invoice_payment_is_asked_again_until_it_is_recorded(stripe_company, refused):
    """An imported invoice whose Stripe payment the relay refuses is listed with the refusal,
    read again and asked for again on each later run, and drops off once its payment is in."""
    co = stripe_company
    await turned_on(co)
    co.relay.add(invoice("in_refused", number="EX-0310"))
    co.relay.adopt_answer["in_refused"] = httpx.Response(409, json={"detail": _ADOPT_REFUSALS[refused]})
    first = await sync(co)
    assert first.ok and [a["id"] for a in first.attention] == ["in_refused"], first.attention
    asks = len(co.relay.adopted)
    still = await sync(co)
    assert still.ok and [a["id"] for a in still.attention] == ["in_refused"], still.attention
    assert len(co.relay.adopted) == asks + 1
    co.relay.adopt_answer.clear()
    recorded = await sync(co)
    await co.relay.deliver()
    assert recorded.ok and not recorded.attention, recorded.attention
    doc = await doc_of(co, "in_refused")
    assert float(doc["amount_outstanding"]) == 0, doc


async def test_a_customer_listed_as_gone_is_read_again_until_stripe_has_it(stripe_company):
    """A customer change whose customer Stripe does not return is listed as gone and read again
    on each later run, which no longer lists it once Stripe returns it."""
    co = stripe_company
    await turned_on(co)
    await _imported(co, invoice("in_c", cust=customer("cus_c", email="old@example.com")))
    co.relay.change("customer.updated", customer("cus_c", email="new@example.com"))
    co.relay.gone("cus_c")
    first = await sync(co)
    assert first.ok and [a["id"] for a in first.attention] == ["cus_c"], first.attention
    co.relay.events.clear()  # the watermark has passed the change: only the list names it now
    still = await sync(co)
    assert still.ok and [a["id"] for a in still.attention] == ["cus_c"], still.attention
    co.relay.add(customer("cus_c", email="new@example.com"))
    back = await sync(co)
    assert back.ok and not back.attention and back.updated == 1, (back.attention, back.updated)



@pytest.mark.parametrize("paused_by", ["relay_recovery_pending", "relay_generation_stale", "local_restore"])
async def test_stripe_payment_import_waits_for_a_system_recovery(stripe_company, monkeypatch, paused_by):
    """A payment import carries the installation's payment generation, as every new payment
    does. While a System Recovery restore is unconfirmed (here, or as the relay answers it)
    the run fails and keeps the last list: the payment is never listed for a person, and
    the next run imports it."""
    from celerp.services import payments
    co = stripe_company
    await turned_on(co)
    pay = {"id": "pi_wait", "object": "payment_intent", "amount_received": 2500, "currency": "usd",
           "created": epoch("2026-03-10T10:00:00")}
    co.relay.unlinked = [pay]
    co.relay.add(pay)
    if paused_by == "local_restore":
        async def paused() -> int:
            raise payments.CheckoutPaused
        monkeypatch.setattr("celerp.connectors.stripe.checkout_generation", paused)
    else:
        code = paused_by.removeprefix("relay_")
        co.relay.adopt_answer["pi_wait"] = httpx.Response(409, json={"detail": {"code": code, "message": code}})
    failed = await sync(co)
    assert not failed.ok and failed.attention is None, (failed.errors, failed.attention)
    from ui.i18n import language
    [line] = failed.errors
    assert json.loads(line)["message_key"] == "connectors.stripe_paused", line
    with language("de"):
        assert "System Recovery" in reason_text({"reason": line}) != json.loads(line)["message"]
    assert [a["object_id"] for a in co.relay.adopted] == ([] if paused_by == "local_restore" else ["pi_wait"])
    monkeypatch.setattr("celerp.connectors.stripe.checkout_generation", payments.checkout_generation)
    co.relay.adopt_answer.pop("pi_wait", None)
    done = await sync(co)
    assert done.ok and not done.attention, done.attention
    assert co.relay.adopted[-1]["object_id"] == "pi_wait" and co.relay.adopted[-1]["generation"] == 0


async def test_stripe_change_to_an_invoice_from_before_import_from_imports_nothing(stripe_company):
    # Import-from bounds what Stripe sync brings in: an invoice created before it stays out
    # when Stripe later pays or edits it, and one created after it still follows its changes.
    co = stripe_company
    await turned_on(co)
    old = invoice("in_old", number="EX-0001", status="open", finalized="2025-12-20T10:00:00")
    new = invoice("in_new", number="EX-0002", status="open")
    co.relay.add(old, new)
    assert reasons(await sync(co)) == []
    assert await doc_of(co, "in_old") is None and await doc_of(co, "in_new") is not None
    co.relay.change("invoice.paid", invoice("in_old", number="EX-0001", finalized="2025-12-20T10:00:00"))
    co.relay.change("invoice.paid", invoice("in_new", number="EX-0002"))
    assert reasons(await sync(co)) == []
    await co.relay.deliver()
    assert await doc_of(co, "in_old") is None
    assert (await doc_of(co, "in_new"))["status"] == "paid"


async def test_stripe_listing_since_a_watermark_before_import_from_imports_nothing_before_it(stripe_company,
                                                                                           monkeypatch):
    """A run whose watermark is older than import-from lists from the watermark; what it lists
    is still held to the import boundary, as its changes are."""
    co = stripe_company
    await turned_on(co)
    co.relay.add(invoice("in_new", number="EX-0002", status="open"))
    assert reasons(await sync(co)) == []
    monkeypatch.setattr("celerp.connectors.stripe._watermark",
                        lambda since: datetime(2025, 12, 10, tzinfo=timezone.utc) if since else None)
    co.relay.add(invoice("in_old", number="EX-0001", status="open", finalized="2025-12-20T10:00:00"))
    assert reasons(await sync(co)) == []
    await co.relay.deliver()
    assert await doc_of(co, "in_old") is None and await doc_of(co, "in_new") is not None


async def test_stripe_effective_date_is_the_date_of_issue(stripe_company):
    # Stripe prints effective_at, when set, as the date of issue of an invoice or credit note,
    # so the imported document carries that date, not the day Stripe finalized or created it.
    co = stripe_company
    await turned_on(co)
    co.relay.add({**invoice("in_eff", amount=10000), "effective_at": epoch("2026-02-15T10:00:00")})
    assert reasons(await sync(co)) == []
    await co.relay.deliver()
    assert (await doc_of(co, "in_eff"))["issue_date"] == "2026-02-15"
    co.relay.change("credit_note.created", {**_credit_note("in_eff"), "effective_at": epoch("2026-03-10T10:00:00")})
    assert reasons(await sync(co)) == []
    notes = [d for d in await docs_of(co, "credit_note") if d.get("original_doc_id")]
    assert [n["issue_date"] for n in notes] == ["2026-03-10"]


async def _swap_relay_account(co) -> None:
    """The relay now holds another Stripe account, with an invoice paid in March and no events."""
    co.relay.objects.clear()
    co.relay.events.clear()
    co.relay.context = {"platform": "stripe", "store_handle": "acct_1OtherAccount", "display_name": "Other"}
    co.relay.add(invoice("in_B1", number="B-0001", created="2026-03-01T09:00:00"))


async def test_a_sync_after_the_stripe_account_was_swapped_refuses_naming_the_account_it_came_from(stripe_company):
    """Sync state belongs to the Stripe account it was read from: with the relay connected to
    another account while sync stays on, the next sync imports nothing from it and refuses,
    naming the account the company's records came from and the way out."""
    co = stripe_company
    await turned_on(co)
    co.relay.add(invoice("in_A1", created="2026-02-01T09:00:00"))
    assert (first := await sync(co)).ok, first.errors
    await runs_earlier(co, timedelta(hours=1))
    await _swap_relay_account(co)
    from celerp.connectors.execution import ExecutionRefused

    with pytest.raises(ExecutionRefused) as refused:
        await sync(co)
    assert refused.value.reason == "store_changed" and await doc_of(co, "in_B1") is None
    assert ACCOUNT in refused.value.detail["message"] and "acct_1OtherAccount" in refused.value.detail["message"]


def _imported_doc_kinds() -> list[str]:
    """Every kind of document a Stripe sync imports, read from the importers: the entity id
    ``doc:stripe:<kind>:<id>``, written whole or as ``doc:`` before its ``stripe:<kind>:``
    idempotency key."""
    import ast
    import re

    from shipped_sources import shipped_sources

    def lead(node) -> str | None:
        first = node.values[0] if isinstance(node, ast.JoinedStr) and node.values else None
        return first.value if isinstance(first, ast.Constant) and isinstance(first.value, str) else None

    kinds = set()
    for _, path in shipped_sources():
        for fn in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            keys = {t.id: m.group(1) for a in ast.walk(fn) if isinstance(a, ast.Assign)
                    for t in a.targets if isinstance(t, ast.Name)
                    if (m := re.fullmatch(r"stripe:([a-z_]+):", lead(a.value) or ""))}
            for node in ast.walk(fn):
                if (m := re.fullmatch(r"doc:stripe:([a-z_]+):", lead(node) or "")):
                    kinds.add(m.group(1))
                elif lead(node) == "doc:" and isinstance(node.values[1], ast.FormattedValue) \
                        and isinstance(node.values[1].value, ast.Name) and node.values[1].value.id in keys:
                    kinds.add(keys[node.values[1].value.id])
    return sorted(kinds)


async def _import_invoice(co, monkeypatch) -> None:
    co.relay.add(invoice("in_A1", created="2026-02-01T09:00:00"))
    assert (first := await sync(co)).ok, first.errors


async def _import_credit_note(co, monkeypatch) -> None:
    co.relay.add(invoice("in_A1", amount=10000, created="2026-02-01T09:00:00"), _credit_note("in_A1"))
    assert (first := await sync(co)).ok, first.errors
    await co.relay.deliver()


async def _import_subscription(co, monkeypatch) -> None:
    from test_helpers import mark_running
    mark_running(monkeypatch, "celerp-accounting", "celerp-subscriptions")
    sub = subscription()
    co.relay.add(sub, invoice("in_A1", subscription=sub["id"], amount=10000,
                              period=("2026-03-01T00:00:00", "2026-04-01T00:00:00"), finalized="2026-03-02T01:00:00"))
    assert (await sync(co, "subscriptions")).ok
    assert (await sync(co, "orders")).ok
    await co.relay.deliver()


_IMPORT_ONE = {"invoice": _import_invoice, "credit_note": _import_credit_note, "subscription": _import_subscription}


@pytest.mark.parametrize("kind", _imported_doc_kinds())
async def test_a_stripe_connection_bound_again_to_the_same_account_proves_each_kind_it_imported_and_syncs(
        stripe_company, monkeypatch, kind):
    """A connection that lost its binding (made again for the same account) proves the account
    by every kind of document the company imported from it, each by its own Stripe object,
    and syncs on."""
    import sqlalchemy as sa

    from celerp.connectors.stripe import _stripe_object
    from celerp.models.connector_source import ConnectorSource
    from celerp.models.projections import Projection
    from migration_support import maker

    co = stripe_company
    await turned_on(co)
    await _IMPORT_ONE[kind](co, monkeypatch)
    async with maker(co.engine)() as s:
        assert (await s.scalar(sa.select(ConnectorSource.store_handle).where(
            ConnectorSource.company_id == co.cid, ConnectorSource.connector == "stripe"))) == ACCOUNT
        held = (await s.execute(sa.select(Projection.entity_id, Projection.state).where(
            Projection.company_id == uuid.UUID(co.cid),
            Projection.entity_id.startswith(f"doc:stripe:{kind}:", autoescape=True)))).all()
        assert held, f"no {kind} imported"
        assert all(_stripe_object(state) == (f"{kind}s", entity_id.rsplit(":", 1)[1]) for entity_id, state in held)
        await s.execute(sa.delete(ConnectorSource).where(ConnectorSource.company_id == co.cid))
        await s.commit()
    await runs_earlier(co, timedelta(hours=1))
    co.relay.change("invoice.finalized", invoice("in_A2", number="EX-0002", created="2026-03-06T09:00:00"))
    assert (again := await sync(co)).ok, again.errors
    assert await doc_of(co, "in_A2") is not None
