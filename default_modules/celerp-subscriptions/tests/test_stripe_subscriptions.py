# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: MIT
"""Stripe subscriptions as agreements. A single-interval Stripe subscription imports as an
agreement Stripe bills: its invoices are placed on the agreement's periods (anything that does
not fit one open period waits in history review), Celerp never bills a period Stripe owns, and
every agreement write that could bill or change it answers err_billed_by_stripe. Bill from
Celerp instead takes billing over from the period after Stripe's current one: the preview is
bound with the shared preview_binding digest, Stripe is told to cancel at period end only after
the mode's checks pass, a write refused after that waits for a person to say who bills it, and hand-back is
refused once Celerp holds a bill in a period Stripe gave up.

The relay and the Stripe account behind it are stand-ins (stripe_connector_support); the
agreement, its periods and its bills run for real on the database."""
from __future__ import annotations

import asyncio
import html
import json
import re
import sys
import uuid
from datetime import date, datetime, timezone
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from agreement_kit import bill_early, freeze_instant, generate_due, revoke, schedule  # noqa: E402

from migration_support import maker, real_client, real_engine  # noqa: E402,F401
from stripe_connector_support import (  # noqa: E402,F401  (fixtures)
    agreement_of, doc_of, epoch, invoice, reason_text, reasons, renewal, stripe_company, stripe_relay, subscription, sync,
    turned_on,
)

pytestmark = pytest.mark.asyncio

MARCH = ("2026-03-01T00:00:00", "2026-04-01T00:00:00")
APRIL = ("2026-04-01T00:00:00", "2026-05-01T00:00:00")
BILLED_BY_STRIPE = "Stripe bills this agreement. Use Bill from Celerp instead to take billing over."
MISSING = "Open the preview first, then confirm."
DIFFERS = ("The agreement or what Stripe holds for it changed after the preview. Check the new preview, "
           "then confirm again.")


def _on_day(monkeypatch, day: str) -> None:
    """The company's business day (UTC+7) is ``day``."""
    freeze_instant(monkeypatch, datetime.fromisoformat(day).replace(hour=5, tzinfo=timezone.utc))


@pytest.fixture
def subscriptions_running(monkeypatch):
    from test_helpers import mark_running
    mark_running(monkeypatch, "celerp-subscriptions", "celerp-accounting")


async def _imported(co, sub: dict | None = None, *invoices: dict) -> dict:
    """``sub`` (monthly, March) and its invoices, synced from Stripe: the agreement."""
    sub = sub or subscription()
    await turned_on(co)
    co.relay.add(sub, *(invoices or (invoice("in_mar", subscription=sub["id"], period=MARCH,
                                             finalized="2026-03-01T01:00:00"),)))
    result = await sync(co, "subscriptions")
    assert result.ok, reasons(result)
    assert (await sync(co, "orders")).ok
    ag = await agreement_of(co, sub["id"])
    assert ag is not None
    return ag


async def _owner(co, eid: str, **body):
    return await co.api.post(f"/subscriptions/{eid}/billing-owner", headers=co.headers,
                             json={"request_key": str(uuid.uuid4()), **body})


async def _preview(co, eid: str, **body) -> dict:
    r = await _owner(co, eid, dry_run=True, **body)
    assert r.status_code == 200, r.text
    return r.json()


async def _take_over(co, eid: str, mode: str = "manual_due", key: str | None = None):
    shown = await _preview(co, eid, owner="celerp", mode=mode)
    return await _owner(co, eid, owner="celerp", mode=mode, binding=shown["binding"],
                        request_key=key or str(uuid.uuid4()))


async def _hand_back(co, eid: str):
    shown = await _preview(co, eid, owner="stripe")
    return await _owner(co, eid, owner="stripe", binding=shown["binding"])


def _code(r) -> str:
    detail = r.json().get("detail")
    return detail.get("message_key") or detail.get("code") if isinstance(detail, dict) else str(detail)


def _text(r) -> str:
    detail = r.json().get("detail")
    return detail.get("message") if isinstance(detail, dict) else str(detail)


# -- Import and placement ------------------------------------------------------------

async def test_subscription_imports_as_stripe_agreement(stripe_company, subscriptions_running, monkeypatch):
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    await turned_on(co)
    co.relay.add(subscription(), invoice("in_mar", subscription="sub_1", period=MARCH, finalized="2026-03-01T01:00:00"))
    result = await sync(co, "subscriptions")
    assert result.ok and result.created == 1 and not result.attention, reasons(result)
    assert (await sync(co, "orders")).ok
    ag = await agreement_of(co, "sub_1")

    assert ag["frequency"] == "monthly" and not _until(ag)
    bill = await doc_of(co, "in_mar")
    assert bill["source_agreement"] == ag["entity_id"]
    assert ag["contact_id"] and ag["contact_id"] == bill["contact_id"]
    k = str(bill["period_index"])
    assert ag["periods"][k]["state"] == "billed" and ag["periods"][k]["doc_id"] == bill["entity_id"]
    assert (bill["service_start"], bill["service_end"]) == ("2026-03-01", "2026-03-31")
    # The books defer revenue from a bill's lines by their service dates.
    assert all((li.get("service_start"), li.get("service_end")) == ("2026-03-01", "2026-03-31")
               for li in bill["line_items"])

    page = await co.ui.get(f"/subscriptions/{ag['entity_id']}")
    assert "Billed by Stripe" in page.text and "Bill from Celerp instead" in page.text


async def test_sync_now_imports_the_agreement_onto_its_earlier_invoice(stripe_company, subscriptions_running,
                                                                     monkeypatch):
    """A person presses Sync now for subscriptions after the invoices came in: the request
    imports the agreement and places the invoice imported before it on its period."""
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    await turned_on(co)
    co.relay.add(subscription(), invoice("in_mar", subscription="sub_1", period=MARCH, finalized="2026-03-01T01:00:00"))
    assert (await sync(co, "orders")).ok
    assert not (await doc_of(co, "in_mar")).get("source_agreement")

    r = await co.api.post("/connectors/stripe/sync", headers=co.headers, json={"entity": "subscriptions"})
    assert r.status_code == 200 and r.json()["ok"] and r.json()["created"] == 1, r.text
    ag = await agreement_of(co, "sub_1")
    bill = await doc_of(co, "in_mar")
    k = str(bill["period_index"])
    assert bill["source_agreement"] == ag["entity_id"] and ag["periods"][k]["doc_id"] == bill["entity_id"]
    assert (bill["service_start"], bill["service_end"]) == ("2026-03-01", "2026-03-31")


async def test_unplaceable_stripe_invoice_goes_to_review(stripe_company, subscriptions_running, monkeypatch):
    co = stripe_company
    _on_day(monkeypatch, "2026-03-20")
    sub = subscription()
    proration = invoice("in_pro", subscription=sub["id"], period=("2026-03-10T00:00:00", "2026-04-01T00:00:00"),
                        finalized="2026-03-10T01:00:00", number="EX-0002")
    twice = invoice("in_twice", subscription=sub["id"], period=MARCH, finalized="2026-03-02T01:00:00",
                    number="EX-0003")
    ag = await _imported(co, sub, invoice("in_mar", subscription=sub["id"], period=MARCH,
                                          finalized="2026-03-01T01:00:00"), proration, twice)

    placed = {p["doc_id"] for p in ag["periods"].values() if p.get("state") == "billed"}
    assert placed == {(await doc_of(co, "in_mar"))["entity_id"]}
    review = {r["doc_id"] for r in ag.get("history_review") or []}
    assert review == {(await doc_of(co, "in_pro"))["entity_id"], (await doc_of(co, "in_twice"))["entity_id"]}
    assert not (await doc_of(co, "in_pro")).get("source_agreement")


async def test_a_stripe_invoice_for_part_of_a_period_leaves_the_period_to_the_whole_one(
        stripe_company, subscriptions_running, monkeypatch):
    """An invoice for 1 to 15 March starts the March period without covering it: it waits for
    review with the days Stripe billed, and the invoice for all of March takes the period."""
    co = stripe_company
    _on_day(monkeypatch, "2026-03-20")
    sub = subscription()
    part = invoice("in_part", subscription=sub["id"], period=("2026-03-01T00:00:00", "2026-03-16T00:00:00"),
                   amount=5000, finalized="2026-03-01T01:00:00", number="EX-0002")
    ag = await _imported(co, sub, part, invoice("in_mar", subscription=sub["id"], period=MARCH,
                                                finalized="2026-03-02T01:00:00"))
    short, whole = await doc_of(co, "in_part"), await doc_of(co, "in_mar")
    assert {k: p["doc_id"] for k, p in ag["periods"].items()} == {"0": whole["entity_id"]}
    assert ag["history_review"] == [{"doc_id": short["entity_id"], "candidates": [0]}]
    assert not short.get("source_agreement") and not short.get("service_end")
    assert [(li["service_start"], li["service_end"]) for li in short["line_items"]] == [("2026-03-01", "2026-03-15")]


async def test_placing_leaves_celerp_invoices_and_agreements_alone(stripe_company, subscriptions_running,
                                                                  monkeypatch):
    """Placing an invoice with no Stripe subscription, or placing Stripe invoices on agreements
    Celerp bills itself, writes nothing: an invoice Celerp issued is never pulled onto an
    agreement, however many agreements the company has."""
    from agreement_kit import LINE, agreement
    from celerp_subscriptions.stripe_link import place_stripe_invoice, place_stripe_invoices
    from migration_support import count
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    manual = [await agreement(co.api, co.headers, start="2026-03-01") for _ in range(2)]
    r = await co.api.post("/docs", headers=co.headers, json={
        "doc_type": "invoice", "contact_id": "contact:test-001", "line_items": [dict(LINE)]})
    assert r.status_code in (200, 201), r.text
    plain = r.json()["id"]
    where = "company_id = :c AND entity_id = :i"
    before = {e: await count(co.engine, "ledger", where, c=co.cid, i=e) for e in (*manual, plain)}
    async with maker(co.engine)() as s:
        await place_stripe_invoice(s, uuid.UUID(co.cid), plain)
        for eid in manual:
            await place_stripe_invoices(s, uuid.UUID(co.cid), eid)
        await s.commit()
    assert {e: await count(co.engine, "ledger", where, c=co.cid, i=e) for e in before} == before


async def test_subscription_unmappable_interval_listed(stripe_company, subscriptions_running, monkeypatch):
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    await turned_on(co)
    two = subscription("sub_two")
    two["items"]["data"].append({**two["items"]["data"][0], "id": "si_two_b",
                                 "price": {**two["items"]["data"][0]["price"],
                                           "recurring": {"interval": "year", "interval_count": 1,
                                                         "usage_type": "licensed"}}})
    co.relay.add(two, subscription("sub_ok"))
    result = await sync(co, "subscriptions")
    assert "Can't import this subscription's billing interval" in reasons(result)
    assert any("sub_two" in str(a) for a in result.attention)
    assert await agreement_of(co, "sub_two") is None and await agreement_of(co, "sub_ok") is not None


async def test_subscription_with_items_past_the_embedded_page_is_listed(stripe_company, subscriptions_running,
                                                                        monkeypatch):
    """A subscription body embeds only the first page of its items: one that says more follow
    is never imported as billing just those."""
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    await turned_on(co)
    more = subscription("sub_more")
    more["items"]["has_more"] = True
    co.relay.add(more, subscription("sub_ok"))
    result = await sync(co, "subscriptions")
    assert "Stripe gives this list only in part" in reasons(result)
    assert await agreement_of(co, "sub_more") is None and await agreement_of(co, "sub_ok") is not None


async def test_subscription_interval_maps_or_is_listed(stripe_company, subscriptions_running, monkeypatch):
    """A day count imports as a custom interval; a metered price or a count of weeks with no
    frequency of its own is listed, never imported as the nearest frequency."""
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    await turned_on(co)
    metered = subscription("sub_metered")
    metered["items"]["data"][0]["price"]["recurring"]["usage_type"] = "metered"
    co.relay.add(metered, subscription("sub_weeks", interval="week", count=3),
                 subscription("sub_days", interval="day", count=10))
    result = await sync(co, "subscriptions")
    listed = {a["id"] for a in result.attention
              if reason_text(a) == "Can't import this subscription's billing interval"}
    assert listed == {"sub_metered", "sub_weeks"}, result.attention
    assert await agreement_of(co, "sub_metered") is None and await agreement_of(co, "sub_weeks") is None
    days = await agreement_of(co, "sub_days")
    assert (days["frequency"], days["custom_interval_days"]) == ("custom", 10)


async def test_failed_subscription_read_ends_the_run(stripe_company, subscriptions_running, monkeypatch):
    """When Stripe's subscription list fails, the run stops there: a subscription the last run
    listed is not read again, and stays listed, until a run can read the list. When reading
    that listed subscription fails, nothing the run read is imported until a run can read it."""
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    await turned_on(co)
    metered = subscription("sub_metered")
    metered["items"]["data"][0]["price"]["recurring"]["usage_type"] = "metered"
    co.relay.add(metered)
    assert [a["id"] for a in (await sync(co, "subscriptions")).attention] == ["sub_metered"]
    asked = len(co.relay.asked("/subscriptions/sub_metered"))
    co.relay.answer = {"/api/subscriptions": httpx.Response(503)}
    failed = await sync(co, "subscriptions")
    assert not failed.ok and failed.errors[0].startswith("Stripe API error"), failed.errors
    assert len(co.relay.asked("/subscriptions/sub_metered")) == asked
    fresh = subscription("sub_fresh")
    co.relay.add(fresh)
    co.relay.change("customer.subscription.updated", fresh)
    co.relay.answer = {"/subscriptions/sub_metered": httpx.Response(503)}
    failed = await sync(co, "subscriptions")
    assert not failed.ok and failed.errors[0].startswith("Stripe API error"), failed.errors
    assert await agreement_of(co, "sub_fresh") is None
    co.relay.answer = {}
    again = await sync(co, "subscriptions")
    assert again.ok and [a["id"] for a in again.attention] == ["sub_metered"], again.attention
    assert await agreement_of(co, "sub_fresh") is not None


async def test_subscriptions_off_keeps_stripe_links(stripe_company, subscriptions_running, monkeypatch):
    import sqlalchemy as sa
    from celerp.models.company import Company
    from celerp.modules.registry import enable_for_company, disable_for_company
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")

    async def module(on: bool):
        async with maker(co.engine)() as s:
            settings = await s.scalar(sa.select(Company.settings).where(Company.id == uuid.UUID(co.cid)))
            # A chosen list (Subscriptions and what it needs), so turning it off keeps the rest on.
            changed = enable_for_company(settings, "celerp-subscriptions")[0]
            if not on:
                changed = disable_for_company(changed, "celerp-subscriptions")
            await s.execute(sa.update(Company).where(Company.id == uuid.UUID(co.cid)).values(settings=changed))
            await s.commit()

    await turned_on(co)
    await module(False)
    sub = subscription()
    co.relay.add(sub, invoice("in_mar", subscription=sub["id"], period=MARCH, finalized="2026-03-01T01:00:00"))
    result = await sync(co, "subscriptions")
    assert "Subscriptions is off. Turn it on to import subscriptions." in reasons(result)
    assert result.skipped == 1
    assert (await sync(co, "orders")).ok
    bill = await doc_of(co, "in_mar")
    assert bill["stripe_subscription_id"] == sub["id"] and not bill.get("source_agreement")

    await module(True)
    assert (await sync(co, "subscriptions")).ok
    ag = await agreement_of(co, sub["id"])
    assert (await doc_of(co, "in_mar"))["source_agreement"] == ag["entity_id"]


# -- Celerp never bills what Stripe bills ----------------------------------------------

async def test_stripe_agreement_never_billed_by_celerp(stripe_company, subscriptions_running, monkeypatch):
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    eid = (await _imported(co))["entity_id"]
    before = await agreement_of(co, "sub_1")

    refused = [
        await bill_early(co.api, co.headers, eid, str(uuid.uuid4())),
        await generate_due(co.api, co.headers, eid),
        await co.api.post(f"/subscriptions/{eid}/amend", headers=co.headers,
                          json={"effective": "2026-04-01", "quantities": {before["line_items"][0]["line_id"]: 2},
                                "request_key": str(uuid.uuid4())}),
        await co.api.post(f"/subscriptions/{eid}/periods/1/skip", headers=co.headers, json={"reason": "x"}),
        await co.api.post(f"/subscriptions/{eid}/periods/0/unskip", headers=co.headers),
        await co.api.post(f"/subscriptions/{eid}/periods/0/reopen", headers=co.headers),
        await schedule(co.api, co.headers, eid, anchor_date="2026-04-05"),
        await co.api.post(f"/subscriptions/{eid}/pause", headers=co.headers),
        await co.api.post(f"/subscriptions/{eid}/resume", headers=co.headers),
        await co.api.post(f"/subscriptions/{eid}/cancel", headers=co.headers),
    ]
    for r in refused:
        assert r.status_code == 409, (r.request.url, r.text)
        assert _code(r) == "subscriptions.err_billed_by_stripe", (r.request.url, r.text)
    assert _text(refused[-1]) == BILLED_BY_STRIPE
    # Catch-up answers per item: the item is refused with the same reason.
    caught = await co.api.post("/subscriptions/catch-up/run", headers=co.headers,
                               json={"items": [{"entity_id": eid, "period_index": 1, "request_key": str(uuid.uuid4())}]})
    assert caught.status_code == 200, caught.text
    row = caught.json()["results"][0]
    assert row["ok"] is False and row["error"] == BILLED_BY_STRIPE, row

    # The unattended pass skips it too.
    from agreement_kit import tick
    async with maker(co.engine)() as s:
        await tick(s, co.cid, "2026-04-02")
        await s.commit()
    after = await agreement_of(co, "sub_1")
    assert after["periods"] == before["periods"] and after["version"] == before["version"]


async def test_stripe_cancel_at_period_end_mirrored(stripe_company, subscriptions_running, monkeypatch):
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    sub, other = subscription(), subscription("sub_2")
    co.relay.add(other, invoice("in_two", number="EX-0002", subscription="sub_2", period=MARCH,
                                finalized="2026-03-01T01:00:00"))
    await _imported(co, sub)

    co.relay.change("customer.subscription.updated", {**sub, "cancel_at_period_end": True})
    _on_day(monkeypatch, "2026-03-16")
    assert (await sync(co, "subscriptions")).ok
    ag = await agreement_of(co, "sub_1")
    assert ag["cancel_at_period_end"] is not None and _until(ag) is None

    # After takeover nothing is mirrored; a Stripe end before the day it bills until is only a notice.
    eid = (await agreement_of(co, "sub_2"))["entity_id"]
    assert (await _take_over(co, eid)).status_code == 200
    taken = await agreement_of(co, "sub_2")
    co.relay.change("customer.subscription.updated", {**other, "status": "paused"})
    _on_day(monkeypatch, "2026-03-18")
    quiet = await sync(co, "subscriptions")
    # sub_1's Stripe end with nothing billing after it stays listed; sub_2 is quiet.
    assert quiet.ok and not [a for a in quiet.attention if a["id"] == "sub_2"], reasons(quiet)
    assert (await agreement_of(co, "sub_2"))["status"] == taken["status"]
    co.relay.change("customer.subscription.deleted", {**other, "status": "canceled"})
    _on_day(monkeypatch, "2026-03-20")
    result = await sync(co, "subscriptions")
    assert result.attention and any(eid in str(a) or taken.get("ref_id", eid) in str(a) for a in result.attention)
    assert (await agreement_of(co, "sub_2"))["status"] == taken["status"]



@pytest.mark.parametrize("held,status,active", [
    # Every status Stripe lists for a subscription (docs.stripe.com/api/subscriptions/object).
    ("active", "active", True), ("past_due", "active", True), ("trialing", "active", True),
    ("canceled", "cancelled", False), ("incomplete_expired", "cancelled", False),
    ("incomplete", "paused", False), ("unpaid", "paused", False), ("paused", "paused", False)])
async def test_every_stripe_status_counts_as_revenue_only_while_stripe_charges(
        stripe_company, subscriptions_running, monkeypatch, held, status, active):
    from celerp_subscriptions.metrics import is_active

    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    sub = {**subscription(status=held), "ended_at": epoch("2026-03-02T00:00:00") if status == "cancelled" else None}
    ag = await _imported(co, sub)
    assert ag["status"] == status and ag.get("cancel_at_period_end") is None
    assert is_active(ag, date(2026, 3, 31)) is active


async def test_subscription_contact_from_a_customer_id_or_none(stripe_company, subscriptions_running, monkeypatch):
    """Stripe may name a subscription's customer by id only: it is the contact imported for
    that customer. A subscription with no customer imports with no contact."""
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    by_id, nobody = subscription(), subscription("sub_2")
    by_id["customer"], nobody["customer"] = "cus_1", None
    co.relay.add(nobody)
    ag = await _imported(co, by_id)
    assert ag["contact_id"] and ag["contact_id"] == (await doc_of(co, "in_mar"))["contact_id"]
    alone = await agreement_of(co, "sub_2")
    assert alone is not None and alone.get("contact_id") is None


async def test_stripe_cancel_date_inside_a_period_keeps_that_period(stripe_company, subscriptions_running, monkeypatch):
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    sub = subscription()
    ag = await _imported(co, sub)

    co.relay.change("customer.subscription.updated", {**sub, "cancel_at": epoch("2026-04-15T00:00:00")})
    _on_day(monkeypatch, "2026-03-16")
    result = await sync(co, "subscriptions")
    assert result.ok, reasons(result)
    assert f"Stripe cancels agreement {ag['ref_id']} on 15 Apr 2026, inside a billing period." in reasons(result)
    assert (await agreement_of(co, "sub_1"))["cancel_at_period_end"] is not None


# -- Taking billing over -------------------------------------------------------------

async def test_takeover_bills_from_next_period(stripe_company, subscriptions_running, monkeypatch):
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    eid = (await _imported(co))["entity_id"]
    # The refusal names Bill from Celerp instead, the agreement's page offers it, and it accepts.
    refused = await co.api.post(f"/subscriptions/{eid}/periods/1/skip", headers=co.headers, json={"reason": "x"})
    assert _code(refused) == "subscriptions.err_billed_by_stripe", refused.text
    from ui.i18n import t
    assert t("subscriptions.btn_bill_from_celerp") in (await co.ui.get(f"/subscriptions/{eid}")).text

    r = await _take_over(co, eid)
    assert r.status_code == 200, r.text
    ag = await agreement_of(co, "sub_1")
    assert _until(ag) == "2026-04-01" and ag["generation_mode"] == "manual_due"
    assert [c["cancel"] for c in co.relay.writes()] == [True]
    page = await co.ui.get(f"/subscriptions/{eid}")
    assert "Billed by Stripe until" in page.text and "then Celerp" in page.text

    assert (await generate_due(co.api, co.headers, eid)).json().get("billed") in (None, [], 0)
    _on_day(monkeypatch, "2026-04-02")
    r = await generate_due(co.api, co.headers, eid)
    assert r.status_code == 200, r.text
    from agreement_kit import billed_docs
    async with maker(co.engine)() as s:
        celerp_bills = [d for d in await billed_docs(s, eid) if not d.get("stripe_invoice_id")]
    assert celerp_bills and min(d["service_start"] for d in celerp_bills) >= "2026-04-01"


async def test_takeover_next_bill_date_is_celerps_first_period(stripe_company, subscriptions_running, monkeypatch):
    """With the March invoice not yet in from Stripe, March is still Stripe's to bill after the
    takeover: the agreement and the due list both name April as the next bill date."""
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    await turned_on(co)
    co.relay.add(subscription())
    assert (await sync(co, "subscriptions")).ok
    eid = (await agreement_of(co, "sub_1"))["entity_id"]

    assert (await _take_over(co, eid)).status_code == 200
    rows = (await co.api.get("/subscriptions", headers=co.headers)).json()["items"]
    assert [r["next_bill_date"] for r in rows if r.get("id") == eid] == ["2026-04-01"]
    due = (await co.api.get("/subscriptions/due", headers=co.headers)).json()
    assert due["total"] == 0 and due["next_bill_date"] == "2026-04-01"


async def test_takeover_from_the_page_shows_a_moved_preview_before_it_confirms(stripe_company, subscriptions_running, monkeypatch):
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    eid = (await _imported(co))["entity_id"]

    def binding_of(html: str) -> str:
        return re.search(r'name="binding" value="([^"]+)"', html).group(1)

    panel = await co.ui.get(f"/subscriptions/{eid}/billing-owner/panel?owner=celerp")
    assert panel.status_code == 200 and "1 Apr 2026" in panel.text
    form = {"owner": "celerp", "mode": "manual_due", "idempotency_key": str(uuid.uuid4())}

    co.relay.subscription_period_end["sub_1"] = epoch("2026-05-01T00:00:00")
    moved = await co.ui.post(f"/subscriptions/{eid}/billing-owner", data={**form, "binding": binding_of(panel.text)})
    assert moved.status_code == 200 and "1 May 2026" in moved.text
    assert DIFFERS in json.loads(moved.headers["HX-Trigger"])["celerpToast"]["message"]
    assert co.relay.writes() == []

    done = await co.ui.post(f"/subscriptions/{eid}/billing-owner",
                            data={**form, "idempotency_key": str(uuid.uuid4()), "binding": binding_of(moved.text)})
    assert done.status_code == 204 and done.headers["HX-Redirect"] == f"/subscriptions/{eid}"
    assert _until(await agreement_of(co, "sub_1")) == "2026-05-01"
    assert [c["cancel"] for c in co.relay.writes()] == [True]


async def test_takeover_preview_shows_what_the_first_bill_charges(stripe_company, subscriptions_running, monkeypatch):
    """Before confirming, a person sees each line's price and amount and the bill's total."""
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    sub = subscription()
    sub["items"]["data"][0] |= {"quantity": 2}
    sub["items"]["data"][0]["price"]["unit_amount"] = 2500
    eid = (await _imported(co, sub, invoice("in_mar", subscription="sub_1", period=MARCH,
                                            finalized="2026-03-01T01:00:00")))["entity_id"]
    panel = await co.ui.get(f"/subscriptions/{eid}/billing-owner/panel?owner=celerp")
    assert panel.status_code == 200, panel.text
    text = html.unescape(panel.text)
    assert "Unit Price" in text and "25.00" in text
    assert re.search(r"Total of that bill: [^<]*50\.00", text), text


async def test_takeover_page_of_a_subscription_stripe_already_ends_says_so_and_the_hand_back_keeps_it(
        stripe_company, subscriptions_running, monkeypatch):
    """A period-end cancellation held in Stripe: the takeover panel names the day the agreement
    ends and offers no first bill; once taken over, the hand-back panel says Stripe keeps it."""
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    eid = (await _imported(co))["entity_id"]
    co.relay.objects["sub_1"]["cancel_at_period_end"] = True
    panel = await co.ui.get(f"/subscriptions/{eid}/billing-owner/panel?owner=celerp")
    assert panel.status_code == 200, panel.text
    text = html.unescape(panel.text)
    assert "Stripe already ends this subscription on 1 Apr 2026" in text, text
    assert "Total of that bill" not in text
    assert (await _take_over(co, eid)).status_code == 200
    back = html.unescape((await co.ui.get(f"/subscriptions/{eid}/billing-owner/panel?owner=stripe")).text)
    assert "keeps the cancellation it held before" in back, back


async def test_billing_owner_page_routes_answer_every_case(stripe_company, subscriptions_running, monkeypatch):
    # The panel, its preview and the confirm each show a refusal in place, take a hand back
    # through to the agreement; a signed-out person is sent to sign in.
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    eid = (await _imported(co))["entity_id"]
    base = f"/subscriptions/{eid}/billing-owner"

    def binding_of(html: str) -> str:
        return re.search(r'name="binding" value="([^"]+)"', html).group(1)

    def said(r) -> str:
        return r.text + r.headers.get("HX-Trigger", "")

    shown = await co.ui.get(f"{base}/preview?owner=celerp&mode=manual_due")
    assert shown.status_code == 200 and "1 Apr 2026" in shown.text and 'name="binding"' in shown.text
    for path in ("panel", "preview"):
        refused = await co.ui.get(f"{base}/{path}?owner=celerp&mode=whenever")
        assert "HX-Trigger" in refused.headers, (path, refused.text)
    form = {"owner": "celerp", "mode": "manual_due", "idempotency_key": str(uuid.uuid4())}
    unopened = await co.ui.post(base, data=form)
    assert MISSING in said(unopened), said(unopened)
    wrong = await co.ui.post(base, data={**form, "mode": "whenever", "binding": binding_of(shown.text)})
    assert "HX-Trigger" in wrong.headers and "HX-Redirect" not in wrong.headers, wrong.text
    assert co.relay.writes() == []

    assert (await _take_over(co, eid, "manual_due")).status_code == 200
    panel = await co.ui.get(f"{base}/panel?owner=stripe")
    back = await co.ui.post(base, data={"owner": "stripe", "idempotency_key": str(uuid.uuid4()),
                                        "binding": binding_of(panel.text)})
    assert back.status_code == 204 and back.headers["HX-Redirect"] == f"/subscriptions/{eid}", back.text
    assert not _until(await agreement_of(co, "sub_1"))

    co.ui.cookies.clear()
    for r in (await co.ui.get(f"{base}/panel"), await co.ui.get(f"{base}/preview"),
              await co.ui.post(base, data=form)):
        assert r.status_code == 302 and "/login" in r.headers["location"], r.text


async def test_takeover_reverse_before_date(stripe_company, subscriptions_running, monkeypatch):
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    eid = (await _imported(co))["entity_id"]
    assert (await _take_over(co, eid, "auto_invoice")).status_code == 200

    # The page offers the way back, and its panel says what handing back keeps.
    page = await co.ui.get(f"/subscriptions/{eid}")
    assert "Keep billing in Stripe" in page.text and "billing-owner/panel?owner=stripe" in page.text
    panel = await co.ui.get(f"/subscriptions/{eid}/billing-owner/panel?owner=stripe")
    assert panel.status_code == 200 and "Stripe keeps billing this subscription" in panel.text, panel.text

    r = await _hand_back(co, eid)
    assert r.status_code == 200, r.text
    ag = await agreement_of(co, "sub_1")
    assert not _until(ag) and ag["generation_mode"] == "manual_due"
    assert [c["cancel"] for c in co.relay.writes()] == [True, False]


async def test_taking_billing_over_again_bills_what_stripe_bills(stripe_company, subscriptions_running, monkeypatch):
    """Quantities changed while Celerp was to bill end when billing goes back to Stripe, so taking
    it over again bills Stripe's 100, not the 200 of the change; the panel says so first, and the
    page and the recurring revenue read Stripe's quantity too."""
    from celerp_subscriptions.billing import lines_on
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    eid = (await _imported(co))["entity_id"]
    said = "Quantity changes entered here stop applying"
    assert (await _take_over(co, eid)).status_code == 200
    assert said not in (await co.ui.get(f"/subscriptions/{eid}/billing-owner/panel?owner=stripe")).text
    line = (await agreement_of(co, "sub_1"))["line_items"][0]
    for effective in ("2026-03-20", "2026-04-01"):
        r = await co.api.post(f"/subscriptions/{eid}/amend", headers=co.headers, json={
            "effective": effective, "quantities": {line["line_id"]: 2 if effective < "2026-04" else 3},
            "request_key": str(uuid.uuid4())})
        assert r.status_code == 200, r.text
    assert said in (await co.ui.get(f"/subscriptions/{eid}/billing-owner/panel?owner=stripe")).text

    assert (await _hand_back(co, eid)).status_code == 200
    ag = await agreement_of(co, "sub_1")
    kept, = ag["amendments"]
    assert (kept["effective"], kept["ends"]) == ("2026-03-20", "2026-04-01") and kept["invoice_id"]
    assert [lines_on(ag, date(2026, *d))[0]["quantity"] for d in ((3, 15), (3, 31), (4, 1))] == [1, 2, 1]
    assert (await co.ui.get(f"/subscriptions/{eid}")).status_code == 200
    shown = await _preview(co, eid, owner="celerp", mode="manual_due")
    assert (shown["first_period"]["start"], shown["total"]) == ("2026-04-01", 100.0)


async def test_takeover_writes_nothing_when_relay_fails(stripe_company, subscriptions_running, monkeypatch):
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    eid = (await _imported(co))["entity_id"]
    before = await agreement_of(co, "sub_1")
    shown = await _preview(co, eid, owner="celerp", mode="manual_due")

    for answer, status, says in (
            (httpx.Response(502, json={"detail": "Stripe is unavailable"}), 502, "Stripe is unavailable"),
            (httpx.Response(500, text="upstream fault"), 502, "Stripe answered 500"),
            (httpx.Response(409, json=[]), 502, "Stripe answered 409"),
            (httpx.Response(404, json=[]), 409, "Stripe isn't connected through Celerp Connect"),
            (httpx.Response(402, json={"detail": "connect_lapsed"}), 402, "Celerp Connect has ended"),
            (httpx.Response(409, json={"detail": {"code": "subscription_ended"}}), 409,
             "This Stripe subscription has already ended"),
            (httpx.Response(409, json={"detail": {"code": "period_ends_differ"}}), 409,
             "renew on different dates"),
            (httpx.Response(409, json={"detail": {"code": "recovery_pending"}}), 409,
             "paused until Celerp Connect confirms a System Recovery restore"),
            (httpx.Response(409, json={"detail": {"code": "generation_stale"}}), 409,
             "paused until Celerp Connect confirms a System Recovery restore"),
            (httpx.Response(409, json={"detail": {"code": "payment_not_admitted",
                                                  "message": "Online payment is closed for this company"}}), 409,
             "Celerp Connect is not taking Stripe payments or changes for this company")):
        co.relay.cancel_answer = answer
        r = await _owner(co, eid, owner="celerp", mode="manual_due", binding=shown["binding"])
        assert r.status_code == status and says in _text(r), r.text
        assert (await agreement_of(co, "sub_1"))["version"] == before["version"]


async def test_takeover_asks_stripe_as_the_company_under_the_current_generation(stripe_company,
                                                                                subscriptions_running,
                                                                                monkeypatch):
    """The billing change is admitted as every payment of the company is: each request names
    the company and the installation's payment generation, and while a System Recovery
    restore is unconfirmed here nothing is asked of Stripe and nothing changes."""
    from celerp.services import payments
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    eid = (await _imported(co))["entity_id"]
    before = await agreement_of(co, "sub_1")
    shown = await _preview(co, eid, owner="celerp", mode="manual_due")
    assert {(c["company_id"], c["generation"]) for c in co.relay.cancels} == {(str(co.cid), 0)}

    async def paused() -> int:
        raise payments.CheckoutPaused
    monkeypatch.setattr("celerp.services.payments.checkout_generation", paused)
    asked = len(co.relay.cancels)
    r = await _owner(co, eid, owner="celerp", mode="manual_due", binding=shown["binding"])
    assert r.status_code == 409 and "System Recovery restore" in _text(r), r.text
    assert len(co.relay.cancels) == asked and co.relay.writes() == []
    assert (await agreement_of(co, "sub_1"))["version"] == before["version"]


async def test_takeover_refused_before_stripe_without_mode_permission(stripe_company, subscriptions_running,
                                                                       monkeypatch):
    from test_helpers import invite_user
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    eid = (await _imported(co))["entity_id"]
    async with maker(co.engine)() as s:
        manager = {"Authorization": "Bearer " + await invite_user(co.api, s, co.headers,
                                                                  f"m-{uuid.uuid4().hex[:6]}@test.test", "manager")}
    await revoke(co.api, co.headers, "automate_billing", "manager")
    asked = len(co.relay.cancels)

    r = await co.api.post(f"/subscriptions/{eid}/billing-owner", headers=manager,
                          json={"owner": "celerp", "mode": "auto_invoice", "request_key": str(uuid.uuid4()),
                                "dry_run": True})
    assert r.status_code == 403, r.text
    # Card collection needs the payer's consent first.
    r = await _owner(co, eid, owner="celerp", mode="auto_invoice_collect", dry_run=True)
    assert r.status_code == 409, r.text
    assert len(co.relay.cancels) == asked


async def test_takeover_refused_before_stripe_when_its_first_bill_is_refused(stripe_company, subscriptions_running,
                                                                              monkeypatch):
    # An agreement whose line tax is unset: Celerp could not make its first bill, so the
    # takeover is refused with that reason and Stripe is not asked to stop billing.
    from celerp_subscriptions.billing import write_agreement
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    eid = (await _imported(co))["entity_id"]
    lines = [{**line, "taxes": None} for line in (await agreement_of(co, "sub_1"))["line_items"]]
    async with maker(co.engine)() as s:
        await write_agreement(s, uuid.UUID(co.cid), eid, {"line_items": lines}, None)
        await s.commit()
    asked = len(co.relay.cancels)

    r = await _owner(co, eid, owner="celerp", mode="auto_invoice", dry_run=True)
    assert r.status_code == 409 and _code(r) == "subscriptions.err_bill_refused", r.text
    assert r.json()["detail"]["params"]["reason"]["message_key"] == "documents.err_line_tax_unset"
    assert len(co.relay.cancels) == asked
    assert not _until(await agreement_of(co, "sub_1"))


def _owner_of(ag: dict) -> str:
    """Who bills the imported agreement (billing.ownership): stripe, celerp or moving."""
    return (ag.get("billing_owner") or {"owner": "stripe"})["owner"]


def _until(ag: dict) -> str | None:
    """The day Stripe bills until, once Celerp took the agreement's billing over."""
    owner = ag.get("billing_owner") or {}
    return owner.get("until") if owner.get("owner") == "celerp" else None


def _left_as(before: dict, ag: dict, owner: str) -> None:
    """The agreement's mode and periods are as ``before`` and ``owner`` bills it."""
    for field in ("generation_mode", "periods"):
        assert ag.get(field) == before.get(field), field
    assert _owner_of(ag) == owner
    if owner != "moving":
        assert _until(ag) == _until(before)


async def _shown(co) -> str:
    """What the agreement page shows a person saying who bills its moving change."""
    from celerp_subscriptions.billing import decision_shown
    return decision_shown((await agreement_of(co, "sub_1"))["billing_owner"])


async def _settle(co, eid: str, headers=None, **body):
    if body.get("decided") and "shown" not in body:
        body["shown"] = await _shown(co)
    return await co.api.post(f"/subscriptions/{eid}/billing-owner/settle", headers=headers or co.headers, json=body)


async def _left_for_a_person(co, eid: str, decided: str) -> dict:
    """The change stays moving with why recorded (never settled back while Stripe may hold it);
    a person then says who bills it (``decided``), Stripe not asked. Returns the agreement."""
    ag = await agreement_of(co, "sub_1")
    assert _owner_of(ag) == "moving", ag.get("billing_owner")
    assert ag["billing_owner"]["refused"]["key"] == "subscriptions.err_stripe_change_unsettled"
    asked = len(co.relay.cancels)
    r = await _settle(co, eid, decided=decided)
    assert r.status_code == 200, r.text
    assert len(co.relay.cancels) == asked
    return await agreement_of(co, "sub_1")



async def test_takeover_whose_write_fails_after_stripe_applied_it_waits_for_a_person(
        stripe_company, subscriptions_running, monkeypatch):
    """Stripe applies the takeover and the agreement then refuses its write: the confirm answers
    the write's own refusal and writes nothing more to Stripe; the change stays moving until a
    person, having set Stripe back, says Stripe bills it."""
    from celerp_subscriptions import billing
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    eid = (await _imported(co))["entity_id"]
    before = await agreement_of(co, "sub_1")
    shown = await _preview(co, eid, owner="celerp", mode="manual_due")

    write = billing.write_agreement

    async def refused(session, company_id, entity_id, changes, *a, **k):
        # Only the takeover's own write fails; the dry run of its first bill writes as usual.
        if (changes.get("billing_owner") or {}).get("owner") != "celerp":
            return await write(session, company_id, entity_id, changes, *a, **k)
        from fastapi import HTTPException
        from ui.i18n import t
        raise HTTPException(status_code=409, detail=t("subscriptions.err_ended_cancelled"))
    monkeypatch.setattr(billing, "write_agreement", refused)
    key = str(uuid.uuid4())
    r = await _owner(co, eid, owner="celerp", mode="manual_due", binding=shown["binding"], request_key=key)
    assert r.status_code == 409 and _code(r) == "subscriptions.err_ended_cancelled", r.text
    assert [(w["cancel"], w["request_key"]) for w in co.relay.writes()] == [(True, key)]
    monkeypatch.undo()
    assert co.relay.objects["sub_1"]["cancel_at_period_end"] is True
    co.relay.objects["sub_1"].update(cancel_at_period_end=False, cancel_at=None)  # the person's fix in Stripe
    _left_as(before, await _left_for_a_person(co, eid, "stripe"), "stripe")
    assert len(co.relay.writes()) == 1


async def test_takeover_whose_commit_fails_stays_moving_until_stripe_settles_it(
        stripe_company, subscriptions_running, monkeypatch):
    """Stripe holds the takeover but the database refuses the commit that makes it: the agreement
    stays moving (nothing bills it, Stripe is not written again), and the retry settles it as made from
    what Stripe holds."""
    from sqlalchemy.ext.asyncio import AsyncSession
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    eid = (await _imported(co))["entity_id"]
    before = await agreement_of(co, "sub_1")
    shown = await _preview(co, eid, owner="celerp", mode="manual_due")

    real_commit = AsyncSession.commit

    async def refused(self):
        if co.relay.writes():
            monkeypatch.setattr(AsyncSession, "commit", real_commit)
            raise RuntimeError("the database refused the commit")
        return await real_commit(self)
    monkeypatch.setattr(AsyncSession, "commit", refused)
    key = str(uuid.uuid4())
    with pytest.raises(RuntimeError):
        await _owner(co, eid, owner="celerp", mode="manual_due", binding=shown["binding"], request_key=key)
    monkeypatch.setattr(AsyncSession, "commit", real_commit)
    assert [(w["cancel"], w["request_key"]) for w in co.relay.writes()] == [(True, key)]
    _left_as(before, await agreement_of(co, "sub_1"), "moving")
    r = await _owner(co, eid, owner="celerp", mode="manual_due", binding=shown["binding"], request_key=key)
    assert r.status_code == 200 and _until(await agreement_of(co, "sub_1")) == r.json()["stripe_until"], r.text
    assert len(co.relay.writes()) == 1


async def test_takeover_whose_write_answer_is_lost_is_made_from_what_stripe_holds(
        stripe_company, subscriptions_running, monkeypatch):
    """Stripe applies the takeover's write and its answer never arrives: Stripe is read again, and
    as it holds what the preview approved the takeover is made, never undone."""
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    eid = (await _imported(co))["entity_id"]
    shown = await _preview(co, eid, owner="celerp", mode="manual_due")
    real = co.relay._cancel

    def lost(request, sub_id):
        answer = real(request, sub_id)
        sent = json.loads(request.content)
        if not sent["preview"] and sent["request_key"] == key:
            return httpx.Response(502, json={"detail": "Stripe could not be read. Try again shortly."})
        return answer
    monkeypatch.setattr(co.relay, "_cancel", lost)
    key = str(uuid.uuid4())
    r = await _owner(co, eid, owner="celerp", mode="manual_due", binding=shown["binding"], request_key=key)
    assert r.status_code == 200, r.text
    assert [(w["cancel"], w["request_key"]) for w in co.relay.writes()] == [(True, key)]
    assert co.relay.objects["sub_1"]["cancel_at_period_end"] is True
    assert _owner_of(await agreement_of(co, "sub_1")) == "celerp"


async def test_takeover_keeps_a_commit_whose_answer_is_lost(stripe_company, subscriptions_running, monkeypatch):
    """The takeover commits but the database's answer is lost: the change stands, Stripe is not
    undone, and the same request answers as the first try did without asking Stripe again."""
    from sqlalchemy.ext.asyncio import AsyncSession
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    eid = (await _imported(co))["entity_id"]
    shown = await _preview(co, eid, owner="celerp", mode="manual_due")
    real_commit = AsyncSession.commit

    async def lost(self):
        await real_commit(self)
        if co.relay.writes():
            monkeypatch.setattr(AsyncSession, "commit", real_commit)
            raise ConnectionResetError("the commit's answer was lost")
    monkeypatch.setattr(AsyncSession, "commit", lost)
    key = str(uuid.uuid4())
    r = await _owner(co, eid, owner="celerp", mode="manual_due", binding=shown["binding"], request_key=key)
    monkeypatch.setattr(AsyncSession, "commit", real_commit)
    assert r.status_code == 200, r.text
    assert [w["cancel"] for w in co.relay.writes()] == [True]
    assert co.relay.objects["sub_1"]["cancel_at_period_end"] is True
    ag = await agreement_of(co, "sub_1")
    assert _until(ag) == r.json()["stripe_until"] and _owner_of(ag) == "celerp"
    again = await _owner(co, eid, owner="celerp", mode="manual_due", binding=shown["binding"], request_key=key)
    assert again.status_code == 200 and again.json() == r.json() and len(co.relay.writes()) == 1


def _cut_off_after_stripe(co, monkeypatch, *, applied: bool):
    """The relay's cancel route where the confirm's write is cut off (the request cancelled, or the
    process ended): after Stripe applied it, or before it reached Stripe. Returns the route as it was."""
    real = co.relay._cancel

    def cancel(request, sub_id):
        body = json.loads(request.content)
        if body["preview"]:
            return real(request, sub_id)
        if applied:
            real(request, sub_id)
        else:
            co.relay.cancels.append({"sub_id": sub_id, **body})
        raise asyncio.CancelledError
    monkeypatch.setattr(co.relay, "_cancel", cancel)
    return real


@pytest.mark.parametrize("applied", [True, False])
async def test_takeover_cut_off_mid_call_is_settled_from_stripe_at_the_next_turn(
        stripe_company, subscriptions_running, monkeypatch, applied):
    """A confirm cancelled while Stripe is asked leaves its change recorded as asked; the next turn
    reads Stripe (never writes it) and records what Stripe holds: the takeover when Stripe applied
    it, under the first confirm's key, so its retry answers as the first try would. Otherwise
    Stripe holds what it held while a try of the write may still land: the retry is refused as
    Stripe not holding it and writes nothing to Stripe, the change stays moving until a person
    says Stripe bills it, and a new preview and confirm then asks Stripe once more."""
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    eid = (await _imported(co))["entity_id"]
    shown = await _preview(co, eid, owner="celerp", mode="manual_due")
    real = _cut_off_after_stripe(co, monkeypatch, applied=applied)
    key = str(uuid.uuid4())
    with pytest.raises(asyncio.CancelledError):
        await _owner(co, eid, owner="celerp", mode="manual_due", binding=shown["binding"], request_key=key)
    monkeypatch.setattr(co.relay, "_cancel", real)
    ag = await agreement_of(co, "sub_1")
    assert _owner_of(ag) == "moving" and not _until(ag)
    assert co.relay.objects["sub_1"]["cancel_at_period_end"] is applied

    r = await _owner(co, eid, owner="celerp", mode="manual_due", binding=shown["binding"], request_key=key)
    if not applied:
        assert r.status_code == 409 and _code(r) == "subscriptions.err_stripe_change_not_applied", r.text
        assert _owner_of(await _left_for_a_person(co, eid, "stripe")) == "stripe"
        assert [w["cancel"] for w in co.relay.writes()] == [True]
        shown = await _preview(co, eid, owner="celerp", mode="manual_due")
        r = await _owner(co, eid, owner="celerp", mode="manual_due", binding=shown["binding"])
    assert r.status_code == 200, r.text
    assert [w["cancel"] for w in co.relay.writes()] == ([True] if applied else [True, True])
    ag = await agreement_of(co, "sub_1")
    assert _until(ag) == r.json()["stripe_until"] and _owner_of(ag) == "celerp"


async def test_takeover_cut_off_then_stripe_unreadable_refuses_the_next_turn(stripe_company, subscriptions_running,
                                                                            monkeypatch):
    """The next turn after a cut-off confirm cannot read Stripe: it is refused and the change stays
    recorded as asked, with no second change asked of Stripe."""
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    eid = (await _imported(co))["entity_id"]
    shown = await _preview(co, eid, owner="celerp", mode="manual_due")
    real = _cut_off_after_stripe(co, monkeypatch, applied=True)
    key = str(uuid.uuid4())
    with pytest.raises(asyncio.CancelledError):
        await _owner(co, eid, owner="celerp", mode="manual_due", binding=shown["binding"], request_key=key)
    monkeypatch.setattr(co.relay, "_cancel", real)
    co.relay.cancel_answer = httpx.Response(502, json={"detail": "Stripe could not be read. Try again shortly."})
    r = await _owner(co, eid, owner="celerp", mode="manual_due", binding=shown["binding"], request_key=key)
    co.relay.cancel_answer = None
    assert r.status_code == 502, r.text
    assert len(co.relay.writes()) == 1 and _owner_of(await agreement_of(co, "sub_1")) == "moving"


async def test_stripe_end_nobody_bills_after_is_listed(stripe_company, subscriptions_running, monkeypatch):
    """The takeover's write applies and its answer is lost while Stripe cannot be read: Stripe stops
    billing at the period end while Celerp has no day to bill from, and the next sync lists
    that for a person instead of only mirroring it."""
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    eid = (await _imported(co))["entity_id"]
    shown = await _preview(co, eid, owner="celerp", mode="manual_due")
    sub = co.relay.objects["sub_1"]
    co.relay.change("customer.subscription.updated", {**sub, "cancel_at_period_end": True})
    co.relay.cancel_answer = httpx.Response(502, json={"detail": "Stripe could not be read. Try again shortly."})
    r = await _owner(co, eid, owner="celerp", mode="manual_due", binding=shown["binding"])
    assert r.status_code == 502, r.text
    co.relay.cancel_answer = None
    _on_day(monkeypatch, "2026-03-16")
    result = await sync(co, "subscriptions")
    ag = await agreement_of(co, "sub_1")
    assert result.ok and _until(ag) is None and ag["cancel_at_period_end"] is not None
    assert any(f"Stripe stops billing agreement {ag['ref_id']} on " in str(a)
               and "Bill from Celerp instead" in str(a) for a in result.attention), reasons(result)


def _write_then_lost(co, *, applied: bool):
    """The relay's cancel route where the confirm's write reaches Stripe (applied, and reported as
    an event) or not, and its answer is lost either way."""
    real = co.relay._cancel

    def cancel(request, sub_id):
        body = json.loads(request.content)
        if body["preview"]:
            return real(request, sub_id)
        if applied:
            real(request, sub_id)
            co.relay.change("customer.subscription.updated", dict(co.relay.objects[sub_id]))
        else:
            co.relay.cancels.append({"sub_id": sub_id, **body})
        return httpx.Response(504, json={"detail": "timeout"})
    return cancel


@pytest.mark.parametrize("way", ["take_over", "hand_back"])
async def test_a_lost_answer_is_settled_from_what_stripe_holds(stripe_company, subscriptions_running,
                                                               monkeypatch, way):
    """Whichever way billing moves, a write whose answer is lost is settled from what Stripe holds:
    made when Stripe applied it. Otherwise Stripe holds what it held while a try of the write may
    still land, so nothing is written to Stripe: the agreement stays moving (nothing bills it)
    through the next sync, with why recorded, until a person says who bills it."""
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    eid = (await _imported(co))["entity_id"]
    if way == "hand_back":
        assert (await _take_over(co, eid)).status_code == 200
    body = {"owner": "celerp", "mode": "manual_due"} if way == "take_over" else {"owner": "stripe"}
    relay_cancel = co.relay._cancel
    for applied in (False, True):
        before = await agreement_of(co, "sub_1")
        shown = await _preview(co, eid, **body)
        monkeypatch.setattr(co.relay, "_cancel", _write_then_lost(co, applied=applied))
        r = await _owner(co, eid, binding=shown["binding"], **body)
        monkeypatch.setattr(co.relay, "_cancel", relay_cancel)
        if applied:
            assert r.status_code == 200, r.text
            assert _owner_of(await agreement_of(co, "sub_1")) == body["owner"]
            continue
        assert r.status_code == 502, r.text
        _left_as(before, await agreement_of(co, "sub_1"), "moving")
        assert (await sync(co, "subscriptions")).ok
        _left_as(before, await _left_for_a_person(co, eid, _owner_of(before)), _owner_of(before))
        assert co.relay.objects["sub_1"]["cancel_at_period_end"] is bool(_until(before))


async def test_stripe_billing_resumed_in_stripe_after_a_takeover_is_listed(stripe_company, subscriptions_running,
                                                                         monkeypatch):
    """Celerp bills from the end of Stripe's period, and Stripe's end is removed in Stripe: the
    next sync lists that both would bill the agreement instead of saying nothing."""
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    eid = (await _imported(co))["entity_id"]
    assert (await _take_over(co, eid)).status_code == 200
    assert not [a for a in (await sync(co, "subscriptions")).attention if "both would bill it" in reason_text(a)]
    co.relay.change("customer.subscription.updated", {**co.relay.objects["sub_1"], "cancel_at_period_end": False,
                                                            "cancel_at": None})
    result = await sync(co, "subscriptions")
    ag = await agreement_of(co, "sub_1")
    assert _until(ag) == "2026-04-01"
    assert any(f"Stripe bills agreement {ag['ref_id']} after 1 Apr 2026" in line for line in reasons(result))


async def test_a_retry_after_a_takeover_stripe_did_not_hold_is_refused_and_a_new_preview_follows_a_decision(
        stripe_company, subscriptions_running, monkeypatch):
    """A confirm whose answer was lost before Stripe applied it, sent again under the same key, is
    refused with its reason (Stripe does not hold the change) and writes nothing to Stripe; once a
    person says Stripe bills it, a new preview confirmed as a new request takes billing over."""
    from ui.i18n import t
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    eid = (await _imported(co))["entity_id"]
    before = await agreement_of(co, "sub_1")
    panel = await co.ui.get(f"/subscriptions/{eid}/billing-owner/panel?owner=celerp")
    binding = re.search(r'name="binding" value="([^"]+)"', panel.text).group(1)
    form = {"owner": "celerp", "mode": "manual_due", "idempotency_key": str(uuid.uuid4()), "binding": binding}

    relay_cancel = co.relay._cancel
    monkeypatch.setattr(co.relay, "_cancel", _write_then_lost(co, applied=False))
    lost = await co.ui.post(f"/subscriptions/{eid}/billing-owner", data=form)
    assert lost.status_code == 200 and co.relay.objects["sub_1"]["cancel_at_period_end"] is False
    monkeypatch.setattr(co.relay, "_cancel", relay_cancel)

    again = await co.ui.post(f"/subscriptions/{eid}/billing-owner", data=form)
    assert again.status_code == 200, again.text
    assert t("subscriptions.err_stripe_change_not_applied") in json.loads(
        again.headers["HX-Trigger"])["celerpToast"]["message"]
    assert co.relay.objects["sub_1"]["cancel_at_period_end"] is False and len(co.relay.writes()) == 1
    _left_as(before, await _left_for_a_person(co, eid, "stripe"), "stripe")
    panel = await co.ui.get(f"/subscriptions/{eid}/billing-owner/panel?owner=celerp")
    fresh = re.search(r'name="binding" value="([^"]+)"', panel.text).group(1)

    done = await co.ui.post(f"/subscriptions/{eid}/billing-owner",
                            data={**form, "idempotency_key": str(uuid.uuid4()), "binding": fresh})
    assert done.status_code == 204, done.text
    assert _until(await agreement_of(co, "sub_1")) == "2026-04-01"
    assert co.relay.objects["sub_1"]["cancel_at_period_end"] is True


async def test_takeover_period_end_differs_waits_for_a_person(stripe_company, subscriptions_running, monkeypatch):
    """BC3: Stripe's period rolling over after the confirm read it and before its write refuses
    (409) before Stripe is asked: the relay compares the period end the write was approved
    against with Stripe's, nothing is written and billing stays with Stripe."""
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    sub = subscription()
    eid = (await _imported(co, sub))["entity_id"]
    before = await agreement_of(co, "sub_1")
    shown = await _preview(co, eid, owner="celerp", mode="manual_due")

    co.relay.subscription_period_end["sub_1"] = epoch("2026-05-01T00:00:00")
    real = co.relay._cancel

    def renewed_between(request, sub_id):
        body = __import__("json").loads(request.content)
        if body.get("preview"):
            co.relay.subscription_period_end.pop("sub_1", None)
            try:
                return real(request, sub_id)
            finally:
                co.relay.subscription_period_end["sub_1"] = epoch("2026-05-01T00:00:00")
        return real(request, sub_id)
    monkeypatch.setattr(co.relay, "_cancel", renewed_between)
    key = str(uuid.uuid4())
    r = await _owner(co, eid, owner="celerp", mode="manual_due", binding=shown["binding"], request_key=key)
    assert r.status_code == 409 and _code(r) == "subscriptions.err_takeover_preview_differs", r.text
    held = co.relay.objects["sub_1"]
    assert co.relay.writes() == [] and (held["cancel_at_period_end"], held.get("cancel_at")) == (False, None)
    _left_as(before, await agreement_of(co, "sub_1"), "stripe")


async def test_takeover_repeated_request_key_writes_once(stripe_company, subscriptions_running, monkeypatch):
    """BC3: a repeated request_key answers its first result and writes nothing again."""
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    eid = (await _imported(co))["entity_id"]
    shown = await _preview(co, eid, owner="celerp", mode="manual_due")
    key = str(uuid.uuid4())
    first = await _owner(co, eid, owner="celerp", mode="manual_due", binding=shown["binding"], request_key=key)
    assert first.status_code == 200, first.text
    version = (await agreement_of(co, "sub_1"))["version"]
    again = await _owner(co, eid, owner="celerp", mode="manual_due", binding=shown["binding"], request_key=key)
    assert again.status_code == 200 and again.json() == first.json()
    assert len(co.relay.writes()) == 1 and (await agreement_of(co, "sub_1"))["version"] == version


@pytest.mark.parametrize("settled", [True, False], ids=["settled", "moving"])
@pytest.mark.parametrize("other", [{"owner": "stripe"}, {"owner": "celerp", "mode": "auto_charge"}],
                         ids=["hand-back", "other-mode"])
async def test_takeover_request_key_sent_with_another_request_is_refused(stripe_company, subscriptions_running,
                                                                         monkeypatch, settled, other):
    """A request key is bound to the change it first asked for (who bills, in which mode): sent
    again asking for another, whether that change settled or is still moving under the key, it is
    refused (409 request.key_reused) and nothing is written or asked of Stripe."""
    from sqlalchemy.ext.asyncio import AsyncSession
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    eid = (await _imported(co))["entity_id"]
    key = str(uuid.uuid4())
    if settled:
        assert (await _take_over(co, eid, key=key)).status_code == 200
    else:
        shown = await _preview(co, eid, owner="celerp", mode="manual_due")
        real_commit = AsyncSession.commit

        async def refused(self):
            if co.relay.writes():
                monkeypatch.setattr(AsyncSession, "commit", real_commit)
                raise RuntimeError("the database refused the commit")
            return await real_commit(self)
        monkeypatch.setattr(AsyncSession, "commit", refused)
        with pytest.raises(RuntimeError):
            await _owner(co, eid, owner="celerp", mode="manual_due", binding=shown["binding"], request_key=key)
        monkeypatch.setattr(AsyncSession, "commit", real_commit)
    before, writes = await agreement_of(co, "sub_1"), len(co.relay.writes())
    again = await _owner(co, eid, request_key=key, binding="anything", **other)
    assert again.status_code == 409 and _code(again) == "request.key_reused", again.text
    assert await agreement_of(co, "sub_1") == before and len(co.relay.writes()) == writes


async def test_takeover_leaves_the_company_free_while_stripe_is_asked(stripe_company, subscriptions_running,
                                                                       monkeypatch):
    """Every relay call of a preview, a confirm and a hand-back runs with the company lock free:
    another writer takes the company row without waiting while Stripe is asked."""
    from sqlalchemy import text

    from celerp_subscriptions import takeover

    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    eid = (await _imported(co))["entity_id"]
    real, asked = takeover._stripe, []

    async def company_free(company_id, sub_id, generation, **kw):
        async with maker(co.engine)() as other:
            await other.execute(text("SELECT id FROM companies WHERE id = :c FOR UPDATE NOWAIT"),
                                {"c": co.cid})
            await other.rollback()
        asked.append(kw["preview"])
        return await real(company_id, sub_id, generation, **kw)
    monkeypatch.setattr(takeover, "_stripe", company_free)
    assert (await _take_over(co, eid)).status_code == 200
    assert (await _hand_back(co, eid)).status_code == 200
    assert asked == [True, True, False, True, True, False]


async def test_billing_owner_reverse_refused_after_celerp_bill(stripe_company, subscriptions_running, monkeypatch):
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    eid = (await _imported(co))["entity_id"]
    assert (await _take_over(co, eid)).status_code == 200
    r = await bill_early(co.api, co.headers, eid, str(uuid.uuid4()))
    assert r.status_code == 200, r.text

    # Refused at the preview already, before Stripe is asked.
    r = await _owner(co, eid, owner="stripe", dry_run=True)
    assert r.status_code == 409 and _code(r) == "subscriptions.err_celerp_billed_stripe_period", r.text
    from agreement_kit import billed_docs
    async with maker(co.engine)() as s:
        bill = next(d for d in await billed_docs(s, eid) if not d.get("stripe_invoice_id"))
    assert (await co.api.post(f"/docs/{bill['entity_id']}/void", headers=co.headers,
                              json={"reason": "taken back"})).status_code == 200
    k = bill["period_index"]
    assert (await co.api.post(f"/subscriptions/{eid}/periods/{k}/reopen", headers=co.headers)).status_code == 200
    r = await _hand_back(co, eid)
    assert r.status_code == 200, r.text


async def test_takeover_preview_binding_refuses_stale(stripe_company, subscriptions_running, monkeypatch):
    from celerp_docs import routes as docs_routes
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    sub = subscription()
    eid = (await _imported(co, sub))["entity_id"]

    # BC4: the binding is the shared preview digest, never a hand-built string.
    digests = []
    real = docs_routes.preview_binding

    def spy(rows, body):
        digests.append(real(rows, body))
        return digests[-1]
    monkeypatch.setattr(docs_routes, "preview_binding", spy)
    shown = await _preview(co, eid, owner="celerp", mode="manual_due")
    assert digests and shown["binding"] == digests[-1]
    assert shown["stop_date"] == "2026-04-01" and shown["lines"]

    r = await _owner(co, eid, owner="celerp", mode="manual_due")
    assert r.status_code == 422 and _code(r) == "subscriptions.err_takeover_preview_missing", r.text
    assert _text(r) == MISSING

    # Stripe renews between the preview and the confirm.
    co.relay.subscription_period_end["sub_1"] = epoch("2026-05-01T00:00:00")
    r = await _owner(co, eid, owner="celerp", mode="manual_due", binding=shown["binding"])
    assert r.status_code == 409 and _code(r) == "subscriptions.err_takeover_preview_differs", r.text
    assert _text(r) == DIFFERS
    assert co.relay.writes() == []

    page = await co.ui.get(f"/subscriptions/{eid}/billing-owner/panel")
    assert page.status_code == 200 and "2026" in page.text and 'name="binding"' in page.text


async def test_billing_owner_validates_mode_and_date(stripe_company, subscriptions_running, monkeypatch):
    from test_helpers import invite_user
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    eid = (await _imported(co))["entity_id"]

    for body in ({"owner": "celerp", "mode": "whenever"}, {"owner": "someone"}, {"owner": ""}):
        r = await _owner(co, eid, **body)
        assert r.status_code == 422, (body, r.text)
    assert co.relay.cancels == [] and not _until(await agreement_of(co, "sub_1"))

    plain = await co.api.post("/docs", headers=co.headers, json={
        "doc_type": "subscription_invoice", "contact_id": "contact:test-001", "frequency": "monthly",
        "start_date": "2026-03-01", "line_items": [{"description": "x", "quantity": 1, "unit_price": 1.0}]})
    r = await _owner(co, plain.json()["id"], owner="celerp", mode="manual_due")
    assert r.status_code == 404, r.text

    async with maker(co.engine)() as s:
        viewer = {"Authorization": "Bearer " + await invite_user(co.api, s, co.headers,
                                                                 f"v-{uuid.uuid4().hex[:6]}@test.test", "viewer")}
    r = await co.api.post(f"/subscriptions/{eid}/billing-owner", headers=viewer,
                          json={"owner": "celerp", "mode": "manual_due", "request_key": str(uuid.uuid4()),
                                "dry_run": True})
    assert r.status_code == 403, r.text

    r = await _owner(co, eid, owner="celerp", mode="auto_invoice_collect", dry_run=True)
    assert r.status_code == 409, r.text

    assert (await _take_over(co, eid)).status_code == 200
    r = await _owner(co, eid, owner="celerp", mode="manual_due", dry_run=True)
    assert r.status_code == 409, r.text
    _on_day(monkeypatch, "2026-04-02")
    r = await _owner(co, eid, owner="stripe", dry_run=True)
    assert r.status_code == 409, r.text
    assert len(co.relay.writes()) == 1


# -- Stripe's terms before a takeover ---------------------------------------------------

TERMS_DIFFER = ("Stripe now charges different prices or quantities for this subscription than this agreement "
                "shows. Use Sync now for Stripe on the Connectors page so the agreement takes them, then open "
                "the preview again.")


def _reprice(co, *, amount: int | None = None, quantity: int | None = None, interval: str | None = None) -> None:
    """Change the subscription's terms in Stripe, as a person editing it in Stripe's dashboard."""
    item = co.relay.objects["sub_1"]["items"]["data"][0]
    if amount is not None:
        item["price"]["unit_amount"] = amount
    if quantity is not None:
        item["quantity"] = quantity
    if interval is not None:
        item["price"]["recurring"]["interval"] = interval
    co.relay.change("customer.subscription.updated", co.relay.objects["sub_1"])


async def test_takeover_refuses_terms_stripe_changed_since_the_import(stripe_company, subscriptions_running, monkeypatch):
    """A price changed in Stripe after the import: the preview refuses by name with the way out,
    nothing is asked of Stripe, and after a sync the agreement shows Stripe's price and the
    takeover bills it."""
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    eid = (await _imported(co))["entity_id"]
    _reprice(co, amount=12500, quantity=2)
    r = await _owner(co, eid, dry_run=True, owner="celerp", mode="manual_due")
    assert r.status_code == 409 and _code(r) == "subscriptions.err_takeover_terms_differ", r.text
    assert _text(r) == TERMS_DIFFER and co.relay.writes() == []
    assert (await sync(co, "subscriptions")).ok
    ag = await agreement_of(co, "sub_1")
    assert [(li["quantity"], li["unit_price"]) for li in ag["line_items"]] == [(2, 125.0)]
    shown = await _preview(co, eid, owner="celerp", mode="manual_due")
    assert shown["terms"]["lines"] == [[2.0, 125.0]] and shown["total"] == 250.0, shown
    assert (await _owner(co, eid, owner="celerp", mode="manual_due", binding=shown["binding"])).status_code == 200


async def test_takeover_confirm_refuses_terms_changed_after_its_preview(stripe_company, subscriptions_running, monkeypatch):
    """Stripe's quantity changed between the preview and the confirm: the confirm refuses by
    name before anything is written in Stripe, and the agreement is left billed by Stripe."""
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    eid = (await _imported(co))["entity_id"]
    shown = await _preview(co, eid, owner="celerp", mode="manual_due")
    _reprice(co, quantity=3)
    r = await _owner(co, eid, owner="celerp", mode="manual_due", binding=shown["binding"])
    assert r.status_code == 409 and _code(r) == "subscriptions.err_takeover_terms_differ", r.text
    assert co.relay.writes() == []
    assert not _until(await agreement_of(co, "sub_1"))


# A value Stripe gives each billing behaviour when it is set (Subscription object: pause_collection,
# billing_thresholds, pending_invoice_item_interval).
_BEHAVIOUR_SET = {"pause_collection": {"behavior": "keep_as_draft", "resumes_at": None},
                  "billing_thresholds": {"amount_gte": 10000, "reset_billing_cycle_anchor": False},
                  "pending_invoice_item_interval": {"interval": "week", "interval_count": 1}}


@pytest.mark.parametrize("field", sorted(_BEHAVIOUR_SET))
async def test_takeover_refuses_a_billing_behaviour_stripe_holds_before_and_after_its_preview(
        stripe_company, subscriptions_running, monkeypatch, field):
    """Stripe pauses collection, invoices at a usage threshold or invoices pending items on an
    interval of its own: billing in Celerp would not do the same, so the preview refuses by name,
    and a confirm after a preview taken before Stripe set it refuses too, nothing asked of Stripe."""
    from celerp_subscriptions.stripe_link import BILLING_BEHAVIOURS
    from celerp_subscriptions.takeover import _TERMS_DIFFER

    assert set(_BEHAVIOUR_SET) == set(BILLING_BEHAVIOURS)
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    eid = (await _imported(co))["entity_id"]
    shown = await _preview(co, eid, owner="celerp", mode="manual_due")
    co.relay.objects["sub_1"][field] = _BEHAVIOUR_SET[field]
    co.relay.change("customer.subscription.updated", co.relay.objects["sub_1"])
    r = await _owner(co, eid, dry_run=True, owner="celerp", mode="manual_due")
    assert r.status_code == 409 and _code(r) == _TERMS_DIFFER[field], r.text
    r = await _owner(co, eid, owner="celerp", mode="manual_due", binding=shown["binding"])
    assert r.status_code == 409 and _code(r) == _TERMS_DIFFER[field], r.text
    assert co.relay.writes() == []
    assert not _until(await agreement_of(co, "sub_1"))


async def test_takeover_confirmed_after_another_stripe_account_was_connected_changes_neither_account(
        stripe_company, subscriptions_running, monkeypatch):
    """Another Stripe account is connected between the preview and the confirm: the confirm asks
    only the account the company's connection is bound to, is refused before Stripe changes
    anything, and the agreement stays billed by Stripe."""
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    eid = (await _imported(co))["entity_id"]
    shown = await _preview(co, eid, owner="celerp", mode="manual_due")
    co.relay.context = {**co.relay.context, "store_handle": "acct_1OtherAccount", "display_name": "Other"}
    r = await _owner(co, eid, owner="celerp", mode="manual_due", binding=shown["binding"])
    assert r.status_code == 409 and _code(r) == "connectors.fail_store_changed", r.text
    assert co.relay.writes() == []
    assert not _until(await agreement_of(co, "sub_1"))


async def test_takeover_refuses_a_schedule_stripe_changed(stripe_company, subscriptions_running, monkeypatch):
    """Stripe now bills weekly: the agreement does not follow a schedule change, so the takeover
    refuses by name with the way out and the sync leaves the agreement's schedule as it was."""
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    eid = (await _imported(co))["entity_id"]
    _reprice(co, interval="week")
    assert (await sync(co, "subscriptions")).ok
    assert (await agreement_of(co, "sub_1"))["frequency"] == "monthly"
    r = await _owner(co, eid, dry_run=True, owner="celerp", mode="manual_due")
    assert r.status_code == 409 and _code(r) == "subscriptions.err_takeover_schedule_differs", r.text
    assert co.relay.writes() == []


# -- What a line charges is what Stripe invoiced ------------------------------------------
# A subscription is billed in its own currency (Subscription.currency): a price whose default
# currency is another charges its currency_options entry for it, which no subscription Celerp
# reads carries. Tiered prices (billing_scheme tiered, no unit_amount) charge by tier. The
# oracle is Stripe's own charge for the next period (its preview of the renewal, which the relay
# stand-in answers as each cell states it, never worked out from the price), or a named refusal;
# never an amount Stripe does not charge.

REFUSE = "refuse"
_TIERS = {"billing_scheme": "tiered", "tiers_mode": "graduated", "unit_amount": None,
          "tiers": [{"up_to": 10, "unit_amount": 1000, "flat_amount": None},
                    {"up_to": None, "unit_amount": 800, "flat_amount": None}]}
# shape: (price changes, quantity, Stripe's charge in minor units, the import's answer, the takeover's answer)
_SHAPES = {
    "same": ({}, 1, 10000, {100.0}, {100.0}),
    "package": ({"unit_amount": 5000, "transform_quantity": {"divide_by": 10, "round": "up"}}, 15, 10000,
                {100.0}, {100.0}),
    "option": ({"currency": "eur", "currency_options": {"usd": {"unit_amount": 11000}}}, 1, 11000,
               {REFUSE}, {REFUSE}),
    "no_option": ({"currency": "eur"}, 1, 11000, {REFUSE}, {REFUSE}),
    "tiered": (_TIERS, 15, 14000, {REFUSE}, {REFUSE}),
    # A charge the price alone does not explain (metering, a credit, an axis Celerp does not model):
    # the import mirrors the price; taking over must not bill other than Stripe did.
    "unmodelled": ({}, 1, 11000, {100.0}, {REFUSE}),
}
# Shapes the import refuses reach the takeover by a change in Stripe after the same-currency import.
_EDITED = {"option", "no_option", "tiered"}


def _shaped(name: str) -> dict:
    changes, qty, _, _, _ = _SHAPES[name]
    sub = subscription()
    item = sub["items"]["data"][0]
    item["price"].update(json.loads(json.dumps(changes)))
    item["quantity"] = qty
    return sub


def _total(ag: dict | None):
    if ag is None:
        return REFUSE
    return round(sum(float(li["quantity"]) * float(li["unit_price"]) for li in ag["line_items"]), 2)


def _answer(r):
    """The takeover's answer: the first period's total offered, or REFUSE for a refusal by name
    (any other refusal is no answer the grid accepts)."""
    if r.status_code == 200:
        return r.json().get("total")
    code = _code(r) if r.status_code == 409 else ""
    named = code.startswith("subscriptions.err_takeover_") and code != "subscriptions.err_takeover_preview_differs"
    return REFUSE if named else f"{r.status_code} {code}"


def _edit_to(co, name: str) -> None:
    item = co.relay.objects["sub_1"]["items"]["data"][0]
    item["price"].update(json.loads(json.dumps(_SHAPES[name][0])))
    item["quantity"] = _SHAPES[name][1]
    co.relay.renewals["sub_1"] = renewal(_SHAPES[name][2])
    co.relay.change("customer.subscription.updated", co.relay.objects["sub_1"])


@pytest.mark.parametrize("path", ["import", "preview", "confirm", "recovery"])
@pytest.mark.parametrize("shape", list(_SHAPES))
async def test_line_amount_is_what_stripe_invoiced(stripe_company, subscriptions_running, monkeypatch, shape, path):
    """Import, preview, confirmation and recovery of an interrupted move answer Stripe's charge
    for the period in the subscription's currency, or refuse by name with nothing written and
    Stripe still billing; the same-currency subscription is imported and offered at its amount."""
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    _, _, charge, at_import, at_takeover = _SHAPES[shape]
    edited = shape in _EDITED and path != "import"
    sub = subscription() if edited else _shaped(shape)
    billed = invoice("in_mar", subscription="sub_1", period=MARCH, amount=10000 if edited else charge,
                     finalized="2026-03-01T01:00:00")
    await turned_on(co)
    co.relay.add(sub, billed)
    co.relay.renewals["sub_1"] = renewal(10000 if edited else charge)
    assert (await sync(co, "subscriptions")).ok and (await sync(co, "orders")).ok
    ag = await agreement_of(co, "sub_1")
    if path == "import":
        assert _total(ag) in at_import, f"{shape}: imported at {_total(ag)}, Stripe charges {charge / 100}"
        return
    eid = ag["entity_id"]
    if edited and path == "preview":
        _edit_to(co, shape)
    r = await _owner(co, eid, dry_run=True, owner="celerp", mode="manual_due")
    if path == "preview" or _answer(r) == REFUSE:
        if path != "preview":       # a refused preview leaves nothing a confirm could take
            r = await _owner(co, eid, owner="celerp", mode="manual_due", binding="0" * 64)
        assert _answer(r) in at_takeover, f"{shape}/{path}: answered {_answer(r)}, Stripe charges {charge / 100}"
        assert co.relay.writes() == [] if _answer(r) == REFUSE else True
        return
    assert r.status_code == 200, r.text
    shown, key = r.json(), str(uuid.uuid4())
    if path == "recovery":
        real = _cut_off_after_stripe(co, monkeypatch, applied=True)
        with pytest.raises(asyncio.CancelledError):
            await _owner(co, eid, owner="celerp", mode="manual_due", binding=shown["binding"], request_key=key)
        monkeypatch.setattr(co.relay, "_cancel", real)
    if edited:
        _edit_to(co, shape)
    r = await _owner(co, eid, owner="celerp", mode="manual_due", binding=shown["binding"], request_key=key)
    answer = shown["total"] if r.status_code == 200 else _answer(r)
    assert answer in at_takeover, f"{shape}/{path}: answered {answer}, Stripe charges {charge / 100}"
    ag = await agreement_of(co, "sub_1")
    if answer == REFUSE and path == "recovery":
        # Stripe holds the takeover whose terms it no longer matches: nothing is written back to
        # Stripe; it stays moving until a person, having set Stripe back, says Stripe bills it.
        assert co.relay.objects["sub_1"]["cancel_at_period_end"], (shape, path)
        co.relay.objects["sub_1"]["cancel_at_period_end"] = False
        ag = await _left_for_a_person(co, eid, "stripe")
    if answer == REFUSE:
        assert _owner_of(ag) == "stripe" and not co.relay.objects["sub_1"]["cancel_at_period_end"], (shape, path)
    else:
        assert _owner_of(ag) == "celerp" and _total(ag) == answer, (shape, path, _total(ag))


async def test_resync_of_an_agreement_whose_price_stripe_bills_in_another_currency(stripe_company, subscriptions_running,
                                                                                  monkeypatch):
    """An agreement imported while its price was in the subscription's currency, re-synced once
    Stripe holds the price in another (an agreement imported at that price's amount before Celerp
    read its currency is the same row): the sync lists it by name and leaves the agreement as it
    is, and taking its billing over is refused by name with nothing written in Stripe."""
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    await turned_on(co)
    co.relay.add(subscription(), invoice("in_mar", subscription="sub_1", period=MARCH, finalized="2026-03-01T01:00:00"))
    assert (await sync(co, "subscriptions")).ok
    before = await agreement_of(co, "sub_1")
    co.relay.objects["sub_1"]["items"]["data"][0]["price"]["currency"] = "eur"
    co.relay.change("customer.subscription.updated", co.relay.objects["sub_1"])
    result = await sync(co, "subscriptions")
    assert reasons(result) == ["A price is not in the subscription's currency"], reasons(result)
    ag = await agreement_of(co, "sub_1")
    assert (ag["line_items"], ag["total"], _owner_of(ag)) == (before["line_items"], before["total"], "stripe")
    r = await _owner(co, ag["entity_id"], dry_run=True, owner="celerp", mode="manual_due")
    assert _answer(r) == REFUSE, r.text
    assert co.relay.writes() == []
