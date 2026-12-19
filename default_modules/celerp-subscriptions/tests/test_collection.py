# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: MIT
"""Automatic card collection on a sales agreement (Celerp Connect collection protocol 2).

Initial conditions per test: a newly registered company (its owner holds every permission)
and a payer contact with an email address. Celerp Connect is a stand-in (``cloud``) that records
each request the app sends it and answers what the test sets, after refusing every attempt
Celerp Connect refuses (_Cloud.refusal); its deliveries (collection.binding,
collection.attempt, invoice.payment) are handed to the app's delivery handlers directly, whose
own sessions join the test's transaction. The collection protocol flag is 1 unless a test
withdraws it. The business day is frozen per test.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import select

from celerp.models.ledger import LedgerEntry
from celerp.models.projections import Projection

from agreement_kit import (
    agreement, billed_docs, company_id, contact, freeze_day, h, member, register, revoke, schedule, template, tick,
)

pytestmark = pytest.mark.asyncio

LINK = "https://cloud.test/consent/tok-1"


# Celerp Connect's states for an attempt that may still charge the card.
_CLOUD_OPEN = frozenset({"prepared", "submitted", "processing", "requires_action", "unknown"})
_CLOUD_ENDED = frozenset({"succeeded", "failed", "canceled", "unverifiable"})
MAX_ATTEMPTS = 4  # Cloud's: the first attempt and three retries


class _Cloud:
    """Celerp Connect as the app sees it: ``calls`` holds (route, payload) per request; ``answers``
    maps a route's last segment to the (status, body) it answers, None for no readable answer,
    or a callable of the payload.

    Whatever a test answers, a new attempt is first refused as Cloud refuses it, from the
    invoice's attempts the stand-in holds (``attempts``: (company id, entity) -> number -> request
    and state; Cloud keeps each company's invoices apart): a number used with another request key
    (attempt_number_used) or another amount or currency (request_key_reused); an attempt that may
    still charge (attempt_in_progress); a request key any invoice of the installation already used
    (request_key_reused, as Cloud holds request keys unique per installation); an earlier one
    that succeeded (invoice_paid) or could not be verified (outcome_unverifiable); a retry before
    the last failure's retry time (before_retry_time); the attempt cap, cancelled attempts
    included (retry_limit); another currency (currency_changed) or more than the first attempt
    asked (amount_above_first_attempt). Cloud's answers, the app's cancels Cloud accepts and its
    deliveries (``settle``) move each attempt's state.

    A cancel names its attempt by number and request key, as Cloud requires: another key for the
    number is refused (attempt_number_used); an attempt Cloud has not seen is kept as cancelled
    (``cancels``: (company id, entity) -> number -> request key), answered canceled, and that attempt is answered
    canceled when it arrives, charging nothing; an attempt that already ended is answered as it
    ended, whatever the test answers; otherwise the test's answer stands, and a cancel it accepts
    cancels that attempt only."""

    current: "_Cloud | None" = None

    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.attempts: dict[tuple[str, str], dict[int, dict]] = {}
        self.cancels: dict[tuple[str, str], dict[int, str]] = {}
        self.hold: set[str] = set()  # routes whose requests are held on the way (arrive)
        self.held: list[tuple[str, dict]] = []
        self.answers: dict = {
            "setup-link": (200, {"link": LINK, "emailed": True}),
            "attempt": lambda p: (200, {"state": "submitted", "attempt_number": p["attempt_number"],
                                        "failure_code": None, "retry_eligible_at": None}),
            "cancel": lambda p: (200, _answer(p["attempt_number"], "canceled")),
            "revoke": (200, {"state": "revoked"}),
        }
        _Cloud.current = self

    def refusal(self, p: dict) -> str | None:
        """Cloud's refusal of the attempt request ``p``, None when it takes it."""
        from celerp_subscriptions import billing
        made = self.attempts.get(_invoice(p), {})
        row = made.get(p["attempt_number"])
        if row is not None:
            if row["request_key"] != p["request_key"]:
                return "attempt_number_used"
            if (row["amount_minor"], row["currency"]) != (p["amount_minor"], p["currency"].lower()):
                return "request_key_reused"
            return None
        earlier = [made[n] for n in sorted(made)]
        if any(r["state"] in _CLOUD_OPEN for r in earlier):
            return "attempt_in_progress"
        if any(r["request_key"] == p["request_key"] for rows in self.attempts.values() for r in rows.values()):
            return "request_key_reused"
        if not earlier:
            return None
        if any(r["state"] == "succeeded" for r in earlier):
            return "invoice_paid"
        if any(r["state"] == "unverifiable" for r in earlier):
            return "outcome_unverifiable"
        retry_at = earlier[-1].get("retry_at")
        if retry_at is not None and datetime.fromisoformat(retry_at) > billing.now():
            return "before_retry_time"
        if len(earlier) >= MAX_ATTEMPTS:
            return "retry_limit"
        if earlier[0]["currency"] != p["currency"].lower():
            return "currency_changed"
        if p["amount_minor"] > earlier[0]["amount_minor"]:
            return "amount_above_first_attempt"
        return None

    def settle(self, invoice: tuple[str, str], n: int, state: str, retry_eligible_at: str | None = None) -> None:
        """Attempt ``n`` of the invoice (company id, entity) reached ``state`` at Cloud."""
        row = self.attempts.get(invoice, {}).get(n)
        if row is not None:
            row["state"] = state
            if state == "failed":
                row["retry_at"] = retry_eligible_at

    def _attempt(self, p: dict, answer):
        held = self.cancels.get(_invoice(p), {}).get(p["attempt_number"])
        if held is not None:
            return (200, _answer(p["attempt_number"], "canceled")) if held == p["request_key"] \
                else (409, {"detail": "attempt_number_used"})
        if refused := self.refusal(p):
            return 409, {"detail": refused}
        made = self.attempts.setdefault(_invoice(p), {})
        fresh = p["attempt_number"] not in made
        row = made.setdefault(p["attempt_number"], {
            "request_key": p["request_key"], "amount_minor": p["amount_minor"],
            "currency": p["currency"].lower(), "state": "prepared", "retry_at": None})
        result = answer(p) if callable(answer) else answer
        if result is not None and result[0] == 200:
            self.settle(_invoice(p), p["attempt_number"], result[1].get("state"),
                        result[1].get("retry_eligible_at"))
        elif result is not None and fresh:
            del made[p["attempt_number"]]  # refused by the test's answer: Cloud made nothing
        return result

    def _cancel(self, p: dict, answer):
        n, key = p.get("attempt_number"), p.get("request_key")
        if type(n) is not int or n < 1 or not isinstance(key, str) or not key:
            return 422, {"detail": "attempt_number and request_key are required"}
        row = self.attempts.get(_invoice(p), {}).get(n)
        if row is None:
            held = self.cancels.setdefault(_invoice(p), {}).setdefault(n, key)
            result = (200, _answer(n, "canceled")) if held == key else (409, {"detail": "attempt_number_used"})
        elif row["request_key"] != key:
            result = 409, {"detail": "attempt_number_used"}
        elif row["state"] in _CLOUD_ENDED:
            result = 200, _answer(n, row["state"])
        else:
            result = answer(p) if callable(answer) else answer
            if result is not None and result[0] == 200 and result[1].get("state") == "canceled":
                self.settle(_invoice(p), n, "canceled")
            return result
        return None if answer is None else result  # Cloud took it; the test lost its answer

    def charged(self, invoice: tuple[str, str]) -> int:
        """What Cloud charged the card of the invoice (company id, entity), in minor units."""
        return sum(r["amount_minor"] for r in self.attempts.get(invoice, {}).values() if r["state"] == "succeeded")

    async def __call__(self, path: str, payload: dict):
        self.calls.append((path, payload))
        route = path.rsplit("/", 1)[-1]
        if route in self.hold:
            self.held.append((route, payload))
            return None  # delayed on the way: the app reads no answer
        return self._take(route, payload)

    def arrive(self) -> list[tuple[dict, tuple[int, dict] | None]]:
        """The requests held on the way reach Cloud, oldest first: each with Cloud's answer."""
        held, self.held = self.held, []
        return [(payload, self._take(route, payload)) for route, payload in held]

    def _take(self, route: str, payload: dict):
        answer = self.answers[route]
        if route == "attempt":
            return self._attempt(payload, answer)
        if route == "cancel":
            return self._cancel(payload, answer)
        return answer(payload) if callable(answer) else answer

    def sent(self, route: str) -> list[dict]:
        return [p for path, p in self.calls if path == f"/billing/connect/collection/{route}"]


def _invoice(p: dict) -> tuple[str, str]:
    """The invoice a request names, as Cloud keys it: (company id, entity)."""
    return str(p.get("company_id")), p["entity_id"]


_DOC = ("co-1", "doc-1")


def _answer(n: int, state: str) -> dict:
    """Cloud's answer naming attempt ``n`` and its state."""
    return {"state": state, "attempt_number": n, "failure_code": None, "retry_eligible_at": None}


def _request(n: int, amount: int = 3000, currency: str = "USD", key: str | None = None) -> dict:
    return {"company_id": "co-1", "entity_id": "doc-1", "attempt_number": n, "request_key": key or f"collect:doc-1:{n}",
            "amount_minor": amount, "currency": currency}


# Each refusal of Cloud's attempt check: the attempts the invoice had at Cloud (number, state,
# retry time), then the request refused, by Cloud's key.
_REFUSALS = {
    "attempt_number_used": ([(1, "failed", None)], _request(1, key="collect:doc-1:9")),
    "request_key_reused": ([(1, "failed", None)], _request(1, amount=2000)),
    "attempt_in_progress": ([(1, "processing", None)], _request(2)),
    "invoice_paid": ([(1, "succeeded", None)], _request(2, amount=1000)),
    "outcome_unverifiable": ([(1, "unverifiable", None)], _request(2)),
    "before_retry_time": ([(1, "failed", "2026-07-04T00:00:00+00:00")], _request(2)),
    "retry_limit": ([(1, "failed", None), (2, "canceled", None), (3, "failed", None), (4, "canceled", None)],
                    _request(5)),
    "currency_changed": ([(1, "failed", None)], _request(2, currency="EUR")),
    "amount_above_first_attempt": ([(1, "canceled", None)], _request(2, amount=3001)),
}


@pytest.mark.parametrize("refusal", sorted(_REFUSALS))
async def test_the_stand_in_cloud_refuses_each_attempt_cloud_refuses(monkeypatch, refusal):
    """Every collection test's Cloud refuses what Celerp Connect refuses, whatever the test answers,
    so no test can pass on an attempt the real service would not take; the same history with an
    attempt Cloud takes is answered as the test says."""
    _at(monkeypatch, datetime(2026, 7, 3, tzinfo=timezone.utc))
    fake = _Cloud()
    history, asked = _REFUSALS[refusal]
    for n, state, retry_at in history:
        fake.attempts.setdefault(_DOC, {})[n] = {
            "request_key": f"collect:doc-1:{n}", "amount_minor": 3000, "currency": "usd", "state": state,
            "retry_at": retry_at}
    assert await fake("/billing/connect/collection/attempt", asked) == (409, {"detail": refusal})
    fresh = _Cloud()
    status, body = await fresh("/billing/connect/collection/attempt", _request(1))
    assert status == 200 and fresh.attempts[_DOC][1]["state"] == "submitted"


def stand_in(monkeypatch, session) -> _Cloud:
    """Celerp Connect replaced for one test: payments on, the app's collection protocol, the app's own
    delivery sessions joining the test's transaction, each request answered by a _Cloud."""
    from sqlalchemy.ext.asyncio import AsyncSession
    from celerp.gateway import state
    from celerp.services import collection

    monkeypatch.setattr(state, "_feature_flags",
                        {**state.get_feature_flags(), "payments_enabled": True,
                         "collection_protocol": collection.PROTOCOL})
    monkeypatch.setattr("celerp.services.payments._own_session", lambda: AsyncSession(
        bind=session.bind, expire_on_commit=False, join_transaction_mode="create_savepoint"))
    fake = _Cloud()
    monkeypatch.setattr(collection, "_ask", fake)
    return fake


@pytest.fixture
def cloud(monkeypatch, session):
    return stand_in(monkeypatch, session)


def _flag(value) -> None:
    from celerp.gateway import state
    flags = {k: v for k, v in state.get_feature_flags().items() if k != "collection_protocol"}
    state.set_feature_flags({**flags, **({} if value is None else {"collection_protocol": value})})


def _says(r, key: str, **params) -> bool:
    detail = r.json().get("detail")
    return isinstance(detail, dict) and detail.get("message_key") == key and (
        not params or detail.get("params") == params)


async def _bind(cid: str, payer: str, state: str = "active", **fields) -> bool:
    """Cloud's collection.binding delivery (X5) for ``payer``."""
    from celerp.services import collection
    return await collection.receive_binding({
        "delivery_id": uuid.uuid4().hex, "company_id": cid, "payer_contact_id": payer, "state": state,
        "card_brand": "visa", "card_last4": "4242", "receipt_sent": True, **fields})


async def _attempt_outcome(cid: str, doc_id: str, n: int, state: str, **fields) -> bool:
    """Cloud's collection.attempt delivery (X4) for attempt ``n`` of ``doc_id``, which the stand-in
    Cloud holds as the attempt's state."""
    from celerp.services import collection
    if _Cloud.current is not None:
        _Cloud.current.settle((cid, doc_id), n, state, fields.get("retry_eligible_at"))
    return await collection.receive_attempt({
        "delivery_id": uuid.uuid4().hex, "company_id": cid, "entity_id": doc_id, "attempt_number": n,
        "state": state, "definitive": state in ("failed", "canceled"), "failure_code": None,
        "retry_eligible_at": None, "action_url": None, **fields})


async def _payer(client, hd, email: str | None = "payer@example.test") -> str:
    r = await client.post("/crm/contacts", json={"name": "Payer", **({"email": email} if email else {})}, headers=hd)
    assert r.status_code in (200, 201), r.text
    return r.json()["id"]


async def _collecting(client, hd, *, start: str = "2026-07-01") -> tuple[str, str, str]:
    """An agreement on Bill and collect automatically whose payer has a card on file:
    (company id, agreement id, payer id)."""
    cid = await company_id(client, hd)
    payer = await _payer(client, hd)
    eid = await agreement(client, hd, start=start, contact_id=payer)
    assert await _bind(cid, payer)
    r = await schedule(client, hd, eid, generation_mode="auto_invoice_collect")
    assert r.status_code == 200, r.text
    return cid, eid, payer


async def _collection(session, eid: str) -> list[dict]:
    return [d.get("collection") or {} for d in await billed_docs(session, eid)]


async def _outstanding_minor(session, doc: dict) -> int:
    from celerp.services.doc_balance import outstanding_balance
    from celerp.services.payments import to_stripe_amount
    return to_stripe_amount(outstanding_balance(doc), doc.get("currency") or "USD")


def _at(monkeypatch, instant: datetime) -> None:
    from celerp_subscriptions import billing
    monkeypatch.setattr(billing, "now", lambda: instant)


async def _pay(client, hd, doc_id: str, amount: float):
    r = await client.post(f"/docs/{doc_id}/payment", headers=hd, json={
        "amount": amount, "method": "bank_transfer", "payment_date": "2026-07-02", "bank_account": "1111"})
    assert r.status_code in (200, 201), r.text


# ── capability ───────────────────────────────────────────────────────────────

async def test_hello_declares_the_collection_delivery_types():
    """Cloud offers collection only to an installation that declared every type it delivers."""
    from celerp.gateway.client import GatewayClient
    hello = GatewayClient("tok", "inst", "wss://relay.test")._build_hello_payload("1", "1.0")
    assert {"collection.attempt", "collection.binding", "invoice.dispute",
            "invoice.refund", "invoice.payment_release"} <= set(hello["delivery_types"])


@pytest.mark.parametrize("flag", [None, 1, 3, True, "2", 2.0])
async def test_collection_protocol_version_mismatch_fails_closed(client, session, monkeypatch, cloud, flag):
    freeze_day(monkeypatch, "2026-06-15")
    hd = await register(client)
    cid = await company_id(client, hd)
    payer = await _payer(client, hd)
    eid = await agreement(client, hd, start="2026-07-01", contact_id=payer)
    assert await _bind(cid, payer)
    _flag(flag)
    from celerp.services import collection
    assert collection.offered() is False
    r = await schedule(client, hd, eid, generation_mode="auto_invoice_collect")
    assert r.status_code == 409 and _says(r, "subscriptions.err_collection_off"), r.text
    r = await client.post(f"/subscriptions/{eid}/collection/setup-link", headers=hd, json={"delivery": "copy"})
    assert r.status_code == 409 and _says(r, "subscriptions.err_collection_off"), r.text
    assert (await client.get(f"/subscriptions/{eid}/collection", headers=hd)).json()["offered"] is False
    assert cloud.calls == []
    _flag(collection.PROTOCOL)
    assert (await schedule(client, hd, eid, generation_mode="auto_invoice_collect")).status_code == 200


async def test_collect_mode_needs_its_permission_its_consent_and_a_card_on_file(client, session, monkeypatch, cloud):
    """Bill and collect automatically needs automate_collection (an admin's by default) and records
    its own consent beside billing's; a payer without an active card on file is refused naming it."""
    freeze_day(monkeypatch, "2026-06-15")
    hd = await register(client)
    cid = await company_id(client, hd)
    payer = await _payer(client, hd)
    eid = await agreement(client, hd, start="2026-07-01", contact_id=payer)
    r = await schedule(client, hd, eid, generation_mode="auto_invoice_collect")
    assert r.status_code == 409 and _says(r, "subscriptions.err_no_card_on_file"), r.text
    assert await _bind(cid, payer)
    manager, _ = await member(client, session, hd, "manager")
    assert (await schedule(client, manager, eid, generation_mode="auto_invoice_collect")).status_code == 403
    admin, admin_id = await member(client, session, hd, "admin")
    assert (await schedule(client, admin, eid, generation_mode="auto_invoice_collect")).status_code == 200
    consents = (await template(client, hd, eid))["consents"]
    assert consents["collection"]["by"] == admin_id and consents["generation"]["by"] == admin_id
    assert (await schedule(client, hd, eid, generation_mode="auto_invoice")).status_code == 200
    assert "collection" not in (await template(client, hd, eid))["consents"]



async def test_collection_is_for_sales_agreements_only(client, session, monkeypatch, cloud):
    """A purchasing agreement bills what the company owes its supplier, so it cannot collect from a
    card: Bill and collect automatically and every card on file action are refused naming it, with
    nothing asked of Cloud, even when the supplier has a card on file as a customer."""
    freeze_day(monkeypatch, "2026-06-15")
    hd = await register(client)
    cid = await company_id(client, hd)
    r = await client.post("/crm/contacts", headers=hd, json={"name": "Supplier", "email": "supplier@example.test",
                                                             "contact_type": "both"})
    assert r.status_code in (200, 201), r.text
    supplier = r.json()["id"]
    assert await _bind(cid, supplier)
    eid = await agreement(client, hd, start="2026-07-01", doc_type="subscription_po", contact_id=supplier)
    r = await schedule(client, hd, eid, generation_mode="auto_invoice_collect")
    assert r.status_code == 409 and _says(r, "subscriptions.err_collection_sales_only"), r.text
    for path, body in (("setup-link", {"delivery": "copy"}), ("revoke", None)):
        r = await client.post(f"/subscriptions/{eid}/collection/{path}", headers=hd, json=body)
        assert r.status_code == 409 and _says(r, "subscriptions.err_collection_sales_only"), (path, r.text)
    r = await client.get(f"/subscriptions/{eid}/collection", headers=hd)
    assert r.status_code == 409 and _says(r, "subscriptions.err_collection_sales_only"), r.text
    assert cloud.calls == []


# ── setup link (X1), card on file (X5), revoke (X9) ─────────────────────────

async def test_setup_link_validation_and_rate_limit(client, session, monkeypatch, cloud):
    freeze_day(monkeypatch, "2026-06-15")
    hd = await register(client)
    cid = await company_id(client, hd)
    no_email = await agreement(client, hd, start="2026-07-01", contact_id=await _payer(client, hd, None))
    r = await client.post(f"/subscriptions/{no_email}/collection/setup-link", headers=hd, json={"delivery": "email"})
    assert r.status_code == 409 and _says(r, "subscriptions.err_payer_no_email"), r.text
    stranger = await agreement(client, hd, start="2026-07-01")  # contact:test-001 is no contact of the company
    r = await client.post(f"/subscriptions/{stranger}/collection/setup-link", headers=hd, json={"delivery": "copy"})
    assert r.status_code == 409 and _says(r, "subscriptions.err_payer_not_contact"), r.text
    payer = await _payer(client, hd)
    eid = await agreement(client, hd, start="2026-07-01", contact_id=payer)
    manager, _ = await member(client, session, hd, "manager")
    r = await client.post(f"/subscriptions/{eid}/collection/setup-link", headers=manager, json={"delivery": "copy"})
    assert r.status_code == 403, r.text
    r = await client.post(f"/subscriptions/{eid}/collection/setup-link", headers=hd, json={"delivery": "fax"})
    assert r.status_code == 422, r.text
    assert cloud.calls == []
    r = await client.post(f"/subscriptions/{eid}/collection/setup-link", headers=hd, json={"delivery": "copy"})
    assert r.status_code == 200 and r.json() == {"link": LINK, "emailed": True}, r.text
    [sent] = cloud.sent("setup-link")
    assert {k: sent[k] for k in ("protocol", "company_id", "payer_contact_id", "payer_email", "delivery")} == {
        "protocol": 2, "company_id": cid, "payer_contact_id": payer, "payer_email": "payer@example.test",
        "delivery": "copy"}
    assert sent["consent_text_version"] and sent["request_key"] and sent.get("resend_receipt") is False
    cloud.answers["setup-link"] = (429, {"detail": "setup_link_daily_limit"})
    r = await client.post(f"/subscriptions/{eid}/collection/setup-link", headers=hd, json={"delivery": "copy"})
    assert r.status_code == 429 and _says(r, "subscriptions.err_setup_link_daily_limit"), r.text
    cloud.answers["setup-link"] = (429, {"detail": "setup_email_daily_limit"})
    r = await client.post(f"/subscriptions/{eid}/collection/setup-link", headers=hd, json={"delivery": "email"})
    assert r.status_code == 429 and _says(r, "subscriptions.err_setup_email_daily_limit"), r.text


async def test_setup_link_cloud_unreachable_refuses_cleanly(client, session, monkeypatch, cloud):
    freeze_day(monkeypatch, "2026-06-15")
    hd = await register(client)
    eid = await agreement(client, hd, start="2026-07-01", contact_id=await _payer(client, hd))
    before = (await session.execute(select(LedgerEntry.id))).scalars().all()
    cloud.answers["setup-link"] = None
    r = await client.post(f"/subscriptions/{eid}/collection/setup-link", headers=hd, json={"delivery": "email"})
    assert r.status_code == 502 and _says(r, "subscriptions.err_cloud_unreachable"), r.text
    assert (await session.execute(select(LedgerEntry.id))).scalars().all() == before


async def test_setup_link_email_failure_returns_copyable_link(client, session, monkeypatch, cloud):
    freeze_day(monkeypatch, "2026-06-15")
    hd = await register(client)
    eid = await agreement(client, hd, start="2026-07-01", contact_id=await _payer(client, hd))
    cloud.answers["setup-link"] = (200, {"link": LINK, "emailed": False})
    r = await client.post(f"/subscriptions/{eid}/collection/setup-link", headers=hd, json={"delivery": "email"})
    assert r.status_code == 200 and r.json() == {"link": LINK, "emailed": False}, r.text


async def test_consent_receipt_email_failure_keeps_removal_link_reachable(client, session, monkeypatch, cloud):
    """A binding whose receipt was not delivered reads so on the agreement, and Resend receipt asks
    Cloud to send it again (X1 with resend_receipt)."""
    freeze_day(monkeypatch, "2026-06-15")
    hd = await register(client)
    cid = await company_id(client, hd)
    payer = await _payer(client, hd)
    eid = await agreement(client, hd, start="2026-07-01", contact_id=payer)
    assert await _bind(cid, payer, receipt_sent=False)
    view = (await client.get(f"/subscriptions/{eid}/collection", headers=hd)).json()
    assert view["binding"] == {"state": "active", "card_brand": "visa", "card_last4": "4242", "receipt_sent": False}
    cloud.answers["setup-link"] = (200, {"receipt_sent": True})
    r = await client.post(f"/subscriptions/{eid}/collection/setup-link", headers=hd,
                          json={"delivery": "email", "resend_receipt": True})
    assert r.status_code == 200 and r.json() == {"receipt_sent": True}, r.text
    assert cloud.sent("setup-link")[-1]["resend_receipt"] is True
    # The later delivery that says the receipt went out is the one kept.
    assert await _bind(cid, payer, receipt_sent=True)
    assert (await client.get(f"/subscriptions/{eid}/collection", headers=hd)).json()["binding"]["receipt_sent"] is True


async def test_payer_removes_card_revokes_binding(client, session, monkeypatch, cloud):
    freeze_day(monkeypatch, "2026-07-01")
    hd = await register(client)
    cid, eid, payer = await _collecting(client, hd)
    assert await _bind(cid, payer, "revoked", card_brand=None, card_last4=None)
    assert (await client.get(f"/subscriptions/{eid}/collection", headers=hd)).json()["binding"]["state"] == "revoked"
    await tick(session, cid, "2026-07-01")
    [doc] = await billed_docs(session, eid)
    assert doc["status"] == "final" and cloud.sent("attempt") == []
    assert doc["collection"]["state"] == "stopped" and doc["collection"]["reason"] == "no_card_on_file"


async def test_operator_revokes_consent_binding_revoked(client, session, monkeypatch, cloud):
    freeze_day(monkeypatch, "2026-06-15")
    hd = await register(client)
    cid, eid, payer = await _collecting(client, hd)
    manager, _ = await member(client, session, hd, "manager")
    assert (await client.post(f"/subscriptions/{eid}/collection/revoke", headers=manager)).status_code == 403
    cloud.answers["revoke"] = None
    r = await client.post(f"/subscriptions/{eid}/collection/revoke", headers=hd)
    assert r.status_code == 502 and _says(r, "subscriptions.err_cloud_unreachable"), r.text
    assert (await client.get(f"/subscriptions/{eid}/collection", headers=hd)).json()["binding"]["state"] == "active"
    cloud.answers["revoke"] = (200, {"state": "revoked"})
    r = await client.post(f"/subscriptions/{eid}/collection/revoke", headers=hd)
    assert r.status_code == 200, r.text
    assert cloud.sent("revoke")[-1]["payer_contact_id"] == payer
    assert (await client.get(f"/subscriptions/{eid}/collection", headers=hd)).json()["binding"]["state"] == "revoked"
    r = await client.post(f"/subscriptions/{eid}/collection/revoke", headers=hd)
    assert r.status_code == 409 and _says(r, "subscriptions.err_no_active_binding"), r.text


async def test_account_deauthorized_stops_attempts_and_fails_closed(client, session, monkeypatch, cloud):
    freeze_day(monkeypatch, "2026-07-01")
    hd = await register(client)
    cid, eid, payer = await _collecting(client, hd)
    assert await _bind(cid, payer, "access_removed")
    _flag(None)  # Cloud withdraws the flag with the access
    notes = (await client.get("/notifications", headers=hd)).json()
    assert "Automatic collection stopped: Stripe access was removed" in str(notes)
    await tick(session, cid, "2026-07-01")
    assert cloud.sent("attempt") == []
    other = await agreement(client, hd, start="2026-07-01", contact_id=payer)
    r = await schedule(client, hd, other, generation_mode="auto_invoice_collect")
    assert r.status_code == 409, r.text


# ── attempts (X2), outcomes (X4), retries and cancels (X3) ───────────────────

async def test_collection_request_after_commit_only(client, session, monkeypatch, cloud):
    """The attempt is asked for after the bill commits, with the live outstanding as the amount;
    a bill that fails asks for nothing."""
    freeze_day(monkeypatch, "2026-07-01")
    hd = await register(client)
    cid, eid, payer = await _collecting(client, hd)
    from datetime import date
    from celerp_subscriptions import billing
    report = await billing.run_due(session=session, company_id=uuid.UUID(cid), today=date(2026, 7, 1), budget=10)
    assert cloud.sent("attempt") == []  # nothing leaves inside the billing transaction
    [doc] = await billed_docs(session, eid)
    assert doc["collection"]["state"] == "pending"
    for step in report.after_commit:
        await step(lambda: _same(session))
    [sent] = cloud.sent("attempt")
    assert sent["protocol"] == 2 and sent["company_id"] == cid and sent["entity_id"] == doc["entity_id"]
    assert sent["attempt_number"] == 1 and sent["request_key"] == f"collect:{cid}:{doc['entity_id']}:1"
    assert sent["amount_minor"] == await _outstanding_minor(session, doc) and sent["currency"] == doc["currency"]
    assert sent["payer_contact_id"] == payer and isinstance(sent["generation"], int)
    assert sent["context"]["deposit_account"]
    [doc] = await billed_docs(session, eid)
    assert doc["collection"]["state"] == "submitted"


async def test_two_companies_with_the_same_invoice_number_both_collect(client, session, monkeypatch, cloud):
    """Invoice numbers are each company's own, so two companies of one installation both issue
    their first July invoice under one number; Cloud holds request keys unique per installation,
    and both invoices' first attempts are taken and charged."""
    freeze_day(monkeypatch, "2026-07-01")
    cloud.answers["attempt"] = lambda p: (200, _answer(p["attempt_number"], "succeeded"))
    first = await register(client)
    r = await client.post("/companies", headers=first, json={"name": "Second company"})
    assert r.status_code == 200, r.text
    invoices = []
    for hd in (first, h(r.json()["access_token"])):
        cid, eid, _ = await _collecting(client, hd)
        await tick(session, cid, "2026-07-01")
        [row] = (await session.execute(select(Projection).where(
            Projection.company_id == uuid.UUID(cid), Projection.entity_type == "doc",
            Projection.state["source_agreement"].as_string() == eid))).scalars().all()
        invoices.append((cid, dict(row.state, entity_id=row.entity_id)))
    (a, doc_a), (b, doc_b) = invoices
    assert a != b and doc_a["entity_id"] == doc_b["entity_id"]
    for cid, doc in invoices:
        assert cloud.charged((cid, doc["entity_id"])) == doc["collection"]["amount_minor"] > 0
    assert len({p["request_key"] for p in cloud.sent("attempt")}) == 2


async def test_an_attempt_kept_under_the_earlier_key_form_is_replayed_and_cancelled_with_it(
        client, session, monkeypatch, cloud):
    """An attempt asked for before request keys named the company keeps the key it was sent with:
    after the update its retry sends the request first sent and its cancel names that key, which
    Cloud matches to the attempt it holds."""
    from celerp.services import collection
    freeze_day(monkeypatch, "2026-07-01")
    hd = await register(client)
    cid, eid, _ = await _collecting(client, hd)
    current = collection.request_key
    monkeypatch.setattr(collection, "request_key", lambda company_id, doc_id, n: f"collect:{doc_id}:{n}")
    cloud.answers["attempt"] = None
    await tick(session, cid, "2026-07-01")
    monkeypatch.setattr(collection, "request_key", current)
    [doc] = await billed_docs(session, eid)
    earlier = f"collect:{doc['entity_id']}:1"
    assert doc["collection"]["request_key"] == earlier
    cloud.answers["attempt"] = lambda p: (200, {"state": "submitted", "attempt_number": p["attempt_number"]})
    await tick(session, cid, "2026-07-02")
    assert [p["request_key"] for p in cloud.sent("attempt")] == [earlier, earlier]
    assert (await schedule(client, hd, eid, generation_mode="manual_due")).status_code == 200
    await tick(session, cid, "2026-07-03")
    assert [p["request_key"] for p in cloud.sent("cancel")] == [earlier]
    assert cloud.attempts[cid, doc["entity_id"]][1]["state"] == "canceled"
    [c] = await _collection(session, eid)
    assert c["state"] == "canceled" and c["request_key"] == earlier


@pytest.mark.parametrize("route", ["generate-due", "bulk", "bill-early"])
async def test_collection_requested_when_a_period_is_billed_by_hand(client, session, monkeypatch, cloud, route):
    """A period billed from the page or the API is charged as soon as the bill commits, as an
    unattended bill is, not at the dispatcher's next pass."""
    freeze_day(monkeypatch, "2026-07-01" if route != "bill-early" else "2026-06-20")
    hd = await register(client)
    cid, eid, payer = await _collecting(client, hd)
    key = uuid.uuid4().hex
    if route == "bulk":
        r = await client.post("/subscriptions/generate-due", headers=hd,
                              json={"items": [{"entity_id": eid, "period_index": 0, "request_key": key}]})
    else:
        r = await client.post(f"/subscriptions/{eid}/{route}", headers=hd, json={"request_key": key})
    assert r.status_code == 200, r.text
    [doc] = await billed_docs(session, eid)
    [sent] = cloud.sent("attempt")
    assert (sent["entity_id"], sent["attempt_number"], sent["payer_contact_id"]) == (doc["entity_id"], 1, payer)
    assert sent["amount_minor"] == await _outstanding_minor(session, doc)
    assert doc["collection"]["state"] == "submitted"


async def test_every_route_that_bills_a_period_asks_for_its_collection():
    """Each route that claims a period by hand asks for the charge after it commits."""
    import ast
    import inspect
    from celerp_subscriptions import routes
    tree = ast.parse(inspect.getsource(routes))
    claimers = {fn.name: {f"{c.func.value.id}.{c.func.attr}" for c in ast.walk(fn) if isinstance(c, ast.Call)
                          and isinstance(c.func, ast.Attribute) and isinstance(c.func.value, ast.Name)}
                for fn in ast.walk(tree) if isinstance(fn, ast.AsyncFunctionDef)}
    billing = sorted(name for name, called in claimers.items() if "billing.claim_period" in called)
    assert billing == ["bill_early", "catch_up_run", "generate_all_due", "generate_due"]
    assert [name for name in billing if "collect.ask_after_bill" not in claimers[name]] == []


def _same(session):
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def _cm():
        yield session
    return _cm()


async def test_protocol_attempt_request_idempotent_by_attempt_number(client, session, monkeypatch, cloud):
    freeze_day(monkeypatch, "2026-07-01")
    hd = await register(client)
    cid, eid, _ = await _collecting(client, hd)
    cloud.answers["attempt"] = None
    await tick(session, cid, "2026-07-01")
    [c] = await _collection(session, eid)
    assert c["state"] == "pending"
    cloud.answers["attempt"] = lambda p: (200, {"state": "submitted", "attempt_number": p["attempt_number"]})
    await tick(session, cid, "2026-07-02")
    first, again = cloud.sent("attempt")
    assert {k: again[k] for k in ("attempt_number", "request_key", "amount_minor")} == {
        k: first[k] for k in ("attempt_number", "request_key", "amount_minor")}
    await tick(session, cid, "2026-07-03")
    assert len(cloud.sent("attempt")) == 2
    [c] = await _collection(session, eid)
    assert c["state"] == "submitted"


async def test_requires_action_not_failure(client, session, monkeypatch, cloud):
    freeze_day(monkeypatch, "2026-07-01")
    hd = await register(client)
    cid, eid, _ = await _collecting(client, hd)
    await tick(session, cid, "2026-07-01")
    [doc] = await billed_docs(session, eid)
    assert await _attempt_outcome(cid, doc["entity_id"], 1, "requires_action", action_url="https://bank.test/3ds")
    [c] = await _collection(session, eid)
    assert c["state"] == "requires_action" and c["action_url"] == "https://bank.test/3ds"
    _at(monkeypatch, datetime(2026, 7, 20, tzinfo=timezone.utc))
    await tick(session, cid, "2026-07-20")
    assert len(cloud.sent("attempt")) == 1


async def test_retry_requested_by_app_with_live_outstanding_only_after_eligible(client, session, monkeypatch, cloud):
    freeze_day(monkeypatch, "2026-07-01")
    hd = await register(client)
    cid, eid, _ = await _collecting(client, hd)
    await tick(session, cid, "2026-07-01")
    [doc] = await billed_docs(session, eid)
    eligible = datetime(2026, 7, 4, 12, tzinfo=timezone.utc)
    assert await _attempt_outcome(cid, doc["entity_id"], 1, "failed", failure_code="card_declined",
                                  retry_eligible_at=eligible.isoformat())
    [c] = await _collection(session, eid)
    assert c["state"] == "failed" and c["retry_eligible_at"] == eligible.isoformat()
    await _pay(client, hd, doc["entity_id"], 10.0)
    _at(monkeypatch, eligible - timedelta(hours=1))
    await tick(session, cid, "2026-07-04")
    assert len(cloud.sent("attempt")) == 1
    _at(monkeypatch, eligible)
    await tick(session, cid, "2026-07-04")
    first, retry = cloud.sent("attempt")
    [doc] = await billed_docs(session, eid)
    assert retry["attempt_number"] == 2 and retry["request_key"] == f"collect:{cid}:{doc['entity_id']}:2"
    assert retry["amount_minor"] == await _outstanding_minor(session, doc) == first["amount_minor"] - 1000


async def test_no_retry_once_settled_or_back_to_manual(client, session, monkeypatch, cloud):
    """A retry is asked for only while the invoice is open and the mode still collects; otherwise
    the document records why the retry stopped."""
    freeze_day(monkeypatch, "2026-07-01")
    hd = await register(client)
    cid, eid, _ = await _collecting(client, hd)
    await tick(session, cid, "2026-07-01")
    [doc] = await billed_docs(session, eid)
    eligible = datetime(2026, 7, 4, tzinfo=timezone.utc)
    assert await _attempt_outcome(cid, doc["entity_id"], 1, "failed", retry_eligible_at=eligible.isoformat())
    assert (await schedule(client, hd, eid, generation_mode="auto_invoice")).status_code == 200
    _at(monkeypatch, eligible)
    await tick(session, cid, "2026-07-04")
    assert len(cloud.sent("attempt")) == 1
    [c] = await _collection(session, eid)
    assert c["state"] == "stopped" and c["reason"] == "mode_manual"


async def test_after_four_attempts_collection_stops_and_tells_the_company(client, session, monkeypatch, cloud):
    """Cloud takes four attempts per invoice, a cancelled one included (retry_limit). Attempts 1 and
    2 fail; a 5.00 payment by hand gets attempt 2's retry, attempt 3, cancelled and replaced by
    attempt 4 for 95.00, which fails too: no fifth attempt is asked, collection stops and the
    company is told once to collect the 95.00 by hand."""
    freeze_day(monkeypatch, "2026-07-01")
    _at(monkeypatch, datetime(2026, 7, 20, tzinfo=timezone.utc))
    hd = await register(client)
    cid, eid, _ = await _collecting(client, hd)
    await tick(session, cid, "2026-07-01")
    [doc] = await billed_docs(session, eid)
    doc_id, past = doc["entity_id"], "2026-07-02T00:00:00+00:00"
    assert await _attempt_outcome(cid, doc_id, 1, "failed", retry_eligible_at=past)
    await tick(session, cid, "2026-07-02")
    assert await _attempt_outcome(cid, doc_id, 2, "failed", retry_eligible_at=past)
    await tick(session, cid, "2026-07-03")
    await _pay(client, hd, doc_id, 5.0)
    for day in ("2026-07-04", "2026-07-05"):
        await tick(session, cid, day)
    assert await _attempt_outcome(cid, doc_id, 4, "failed", retry_eligible_at=past)
    await tick(session, cid, "2026-07-06")
    assert [(p["attempt_number"], p["amount_minor"]) for p in cloud.sent("attempt")] == [
        (1, 10000), (2, 10000), (3, 10000), (4, 9500)]
    [c] = await _collection(session, eid)
    assert c["state"] == "stopped" and c["reason"] == "attempts_used"
    from test_collection_open_rest import _told
    assert await _told(session, doc["ref_id"])


async def test_cancel_request_retried_until_acknowledged(client, session, monkeypatch, cloud, caplog):
    """A payment by hand while an attempt is open asks Cloud to cancel it, every pass until Cloud
    answers in a way it can read: no answer, or an answer naming no state it knows, is asked
    again."""
    freeze_day(monkeypatch, "2026-07-01")
    hd = await register(client)
    cid, eid, _ = await _collecting(client, hd)
    cloud.answers["attempt"] = lambda p: (200, {"state": "requires_action", "attempt_number": p["attempt_number"]})
    await tick(session, cid, "2026-07-01")
    [doc] = await billed_docs(session, eid)
    await _pay(client, hd, doc["entity_id"], float(doc["total"]))
    cloud.answers["cancel"] = None
    await tick(session, cid, "2026-07-02")
    await tick(session, cid, "2026-07-03")
    cloud.answers["cancel"] = (200, {"state": "voided"})
    await tick(session, cid, "2026-07-04")
    assert not [r for r in caplog.records if r.levelname == "ERROR"]
    [c] = await _collection(session, eid)
    assert (c["state"], c.get("cancel")) == ("requires_action", "queued")
    cloud.answers["cancel"] = (200, {"state": "canceled"})
    await tick(session, cid, "2026-07-05")
    await tick(session, cid, "2026-07-06")
    assert [p["entity_id"] for p in cloud.sent("cancel")] == [doc["entity_id"]] * 4
    assert len(cloud.sent("attempt")) == 1
    [c] = await _collection(session, eid)
    assert c["state"] == "canceled"


async def test_manual_payment_during_pending_attempt_cancels_or_unmatched(client, session, monkeypatch, cloud):
    """A charge Cloud could no longer cancel that succeeds after a payment by hand settled the
    invoice parks among the unmatched payments, whole."""
    freeze_day(monkeypatch, "2026-07-01")
    hd = await register(client)
    cid, eid, _ = await _collecting(client, hd)
    await tick(session, cid, "2026-07-01")
    [doc] = await billed_docs(session, eid)
    [sent] = cloud.sent("attempt")
    await _pay(client, hd, doc["entity_id"], float(doc["total"]))
    cloud.answers["cancel"] = (409, {"detail": "attempt_submitted"})
    await tick(session, cid, "2026-07-02")
    await tick(session, cid, "2026-07-03")
    assert len(cloud.sent("cancel")) == 1  # Cloud said it runs to its outcome: not asked again
    from celerp.services import payments
    assert await payments.receive_payment({
        "company_id": cid, "entity_id": doc["entity_id"], "reference": "pi_late", "amount_minor": sent["amount_minor"],
        "currency": sent["currency"], "paid_at": "2026-07-03T09:00:00+00:00", "managed": True,
        "context": sent["context"], "request_key": sent["request_key"]})
    from celerp.models.payment_closure import UnmatchedPayment
    assert (await session.get(UnmatchedPayment, "pi_late")) is not None


async def test_mode_manual_cancels_unsubmitted_attempts(client, session, monkeypatch, cloud):
    freeze_day(monkeypatch, "2026-07-01")
    hd = await register(client)
    cid, eid, _ = await _collecting(client, hd)
    cloud.answers["attempt"] = None
    await tick(session, cid, "2026-07-01")
    assert (await schedule(client, hd, eid, generation_mode="manual_due")).status_code == 200
    await tick(session, cid, "2026-07-02")
    assert len(cloud.sent("attempt")) == 1  # not asked again once the mode is manual
    [doc] = await billed_docs(session, eid)
    assert [p["entity_id"] for p in cloud.sent("cancel")] == [doc["entity_id"]]
    [c] = await _collection(session, eid)
    assert c["state"] == "canceled"


async def test_the_stand_in_cloud_cancels_by_attempt_number_as_cloud_does(monkeypatch):
    """Every collection test's Cloud takes a cancel as Celerp Connect does: it names the attempt by
    number and request key; one Cloud has not seen is kept and that attempt, when it arrives, is
    answered canceled and charges nothing; another key for the number is refused; an attempt that
    ended answers as it ended; a cancel of attempt 1 leaves attempt 2 alone."""
    _at(monkeypatch, datetime(2026, 7, 3, tzinfo=timezone.utc))
    fake, url = _Cloud(), "/billing/connect/collection/"
    cancel = {"company_id": "co-1", "entity_id": "doc-1", "attempt_number": 1, "request_key": "collect:doc-1:1"}
    assert (await fake(url + "cancel", {"company_id": "co-1", "entity_id": "doc-1"}))[0] == 422
    assert await fake(url + "cancel", cancel) == (200, _answer(1, "canceled"))
    assert await fake(url + "cancel", {**cancel, "request_key": "other"}) == (409, {"detail": "attempt_number_used"})
    assert await fake(url + "attempt", _request(1, key="other")) == (409, {"detail": "attempt_number_used"})
    assert await fake(url + "attempt", _request(1)) == (200, _answer(1, "canceled"))
    assert fake.attempts.get(_DOC, {}) == {} and fake.charged(_DOC) == 0
    fresh = _Cloud()
    fresh.answers["attempt"] = lambda p: (200, _answer(p["attempt_number"], "succeeded"))
    await fresh(url + "attempt", _request(1))
    assert await fresh(url + "cancel", {**cancel, "request_key": "other"}) == (409, {"detail": "attempt_number_used"})
    assert await fresh(url + "cancel", cancel) == (200, _answer(1, "succeeded"))
    assert fresh.charged(_DOC) == 3000
    two = _Cloud()
    two.attempts[_DOC] = {1: {"request_key": "collect:doc-1:1", "amount_minor": 3000, "currency": "usd",
                                 "state": "canceled", "retry_at": None}}
    assert (await two(url + "attempt", _request(2)))[0] == 200
    assert await two(url + "cancel", cancel) == (200, _answer(1, "canceled"))
    assert two.attempts[_DOC][2]["state"] == "submitted"


async def _late_answer(session, cid: str, doc_id: str, kind: str, payload: dict, answer) -> None:
    """A dispatcher's answer from Cloud reaching the app late, recorded as the dispatcher records
    it: under the invoice's lock."""
    from celerp_subscriptions import collect
    row = await collect._locked(session, uuid.UUID(cid), doc_id)
    if kind == "attempt":
        await collect._attempted(session, uuid.UUID(cid), row, payload, answer, retry=False)
    else:
        await collect._cancelled(session, uuid.UUID(cid), row, payload, answer)
    await session.commit()


async def test_a_cancel_that_reaches_cloud_before_its_attempt_holds(client, session, monkeypatch, cloud):
    """Attempt 1 leaves for Cloud and is delayed on the way; a payment by hand lowers what July
    owes and the next pass cancels attempt 1, which Cloud has not seen yet. Cloud keeps the cancel:
    attempt 1 is answered canceled when it arrives and charges nothing, and attempt 2, asked only
    once Cloud's answer for attempt 1 is final, asks what July owes then. The card never pays more
    than July owes."""
    freeze_day(monkeypatch, "2026-07-01")
    hd = await register(client)
    cid, eid, _ = await _collecting(client, hd)
    cloud.answers["attempt"] = lambda p: (200, _answer(p["attempt_number"], "succeeded"))
    cloud.hold = {"attempt"}
    await tick(session, cid, "2026-07-01")
    [doc] = await billed_docs(session, eid)
    doc_id, total = doc["entity_id"], await _outstanding_minor(session, doc)
    await _pay(client, hd, doc_id, 10.0)
    owed = await _outstanding_minor(session, (await billed_docs(session, eid))[0])
    cloud.hold = set()
    await tick(session, cid, "2026-07-02")
    assert (cid, doc_id) not in cloud.attempts  # Cloud has not seen attempt 1
    [cancel] = cloud.sent("cancel")
    assert (cancel["attempt_number"], cancel["request_key"]) == (1, cloud.sent("attempt")[0]["request_key"])
    [c] = await _collection(session, eid)
    assert (c["attempt_number"], c["state"], c["definitive"]) == (1, "canceled", True)
    [(first, answer)] = cloud.arrive()
    assert answer == (200, _answer(1, "canceled")) and cloud.charged((cid, doc_id)) == 0
    await _late_answer(session, cid, doc_id, "attempt", first, answer)
    await tick(session, cid, "2026-07-03")
    await tick(session, cid, "2026-07-04")
    assert [(p["attempt_number"], p["amount_minor"]) for p in cloud.sent("attempt")] == [(1, total), (2, owed)]
    assert cloud.calls.index(("/billing/connect/collection/cancel", cancel)) < [
        i for i, (path, p) in enumerate(cloud.calls) if path.endswith("/attempt") and p["attempt_number"] == 2][0]
    assert cloud.charged((cid, doc_id)) == owed and cloud.charged((cid, doc_id)) + (total - owed) <= total
    [c] = await _collection(session, eid)
    assert (c["attempt_number"], c["state"]) == (2, "succeeded")


async def test_a_duplicate_cancel_arriving_after_the_next_attempt_leaves_it_alone(client, session, monkeypatch,
                                                                                   cloud):
    """Attempt 1 is with Cloud when a payment by hand lowers what July owes, and its cancel is sent
    twice: the first is delayed on the way, the second is answered canceled and attempt 2 asks what
    July owes then. The delayed cancel names attempt 1: reaching Cloud after attempt 2 exists, and
    its answer reaching the app while attempt 2 has a cancel of its own on the way, it leaves
    attempt 2 as it is."""
    freeze_day(monkeypatch, "2026-07-01")
    hd = await register(client)
    cid, eid, _ = await _collecting(client, hd)
    await tick(session, cid, "2026-07-01")
    [doc] = await billed_docs(session, eid)
    doc_id = doc["entity_id"]
    await _pay(client, hd, doc_id, 10.0)
    owed = await _outstanding_minor(session, (await billed_docs(session, eid))[0])
    cloud.hold = {"cancel"}
    await tick(session, cid, "2026-07-02")
    cloud.hold = set()
    [held] = cloud.held
    cloud.held = []
    await tick(session, cid, "2026-07-03")
    await tick(session, cid, "2026-07-04")
    assert [(p["attempt_number"], p["amount_minor"]) for p in cloud.sent("attempt")][1:] == [(2, owed)]
    cloud.held = [held]
    [(late, answer)] = cloud.arrive()
    assert late["attempt_number"] == 1 and answer == (200, _answer(1, "canceled"))
    assert cloud.attempts[cid, doc_id][2]["state"] == "submitted"
    await _pay(client, hd, doc_id, 5.0)
    cloud.hold = {"cancel"}
    await tick(session, cid, "2026-07-05")
    assert (await _collection(session, eid))[0]["cancel"] == "queued"
    await _late_answer(session, cid, doc_id, "cancel", late, answer)
    [c] = await _collection(session, eid)
    assert (c["attempt_number"], c["state"], c["cancel"]) == (2, "submitted", "queued")
    assert cloud.charged((cid, doc_id)) == 0


@pytest.mark.parametrize("payment", ["after_the_answer", "before_the_answer"])
async def test_a_cancel_crossing_a_charge_that_succeeded_keeps_the_success(client, session, monkeypatch, cloud,
                                                                             payment):
    """Attempt 1 succeeded at Cloud and its payment is still on the way when a payment by hand
    queues its cancel. Cloud answers the cancel with the success: July records it and waits for
    the payment, nothing is charged again, and the payment, arriving after Cloud's answer or
    before it, is taken once."""
    from celerp.models.payment_closure import UnmatchedPayment
    from celerp.services import payments
    freeze_day(monkeypatch, "2026-07-01")
    hd = await register(client)
    cid, eid, _ = await _collecting(client, hd)
    await tick(session, cid, "2026-07-01")
    [doc] = await billed_docs(session, eid)
    doc_id, [sent] = doc["entity_id"], cloud.sent("attempt")
    cloud.settle((cid, doc_id), 1, "succeeded")
    await _pay(client, hd, doc_id, 10.0)
    paid = {"company_id": cid, "entity_id": doc_id, "reference": "pi_1", "amount_minor": sent["amount_minor"],
            "currency": sent["currency"], "paid_at": "2026-07-02T09:00:00+00:00", "managed": True,
            "context": sent["context"], "request_key": sent["request_key"]}
    if payment == "before_the_answer":
        cloud.hold = {"cancel"}
        await tick(session, cid, "2026-07-02")
        assert await payments.receive_payment(paid)
        cloud.hold = set()
        [(late, answer)] = cloud.arrive()
        assert answer == (200, _answer(1, "succeeded"))
        await _late_answer(session, cid, doc_id, "cancel", late, answer)
    else:
        await tick(session, cid, "2026-07-02")
        [c] = await _collection(session, eid)
        assert (c["state"], c["definitive"]) == ("succeeded", True) and "cancel" not in c
        await tick(session, cid, "2026-07-03")
        assert await payments.receive_payment(paid)
    await tick(session, cid, "2026-07-04")
    await tick(session, cid, "2026-07-05")
    [c] = await _collection(session, eid)
    assert (c["state"], c["kept"]) == ("succeeded", "pi_1")
    assert (await session.get(UnmatchedPayment, "pi_1")) is not None
    assert len(cloud.sent("attempt")) == 1 and len(cloud.sent("cancel")) == 1
    assert cloud.charged((cid, doc_id)) == sent["amount_minor"]


async def test_offsession_success_through_apply_doc_payment(client, session, monkeypatch, cloud):
    freeze_day(monkeypatch, "2026-07-01")
    hd = await register(client)
    cid, eid, _ = await _collecting(client, hd)
    await tick(session, cid, "2026-07-01")
    [sent] = cloud.sent("attempt")
    from celerp.services import payments
    assert await payments.receive_payment({
        "company_id": cid, "entity_id": sent["entity_id"], "reference": "pi_1", "amount_minor": sent["amount_minor"],
        "currency": sent["currency"], "paid_at": "2026-07-01T13:00:00+00:00", "managed": True,
        "context": sent["context"], "request_key": sent["request_key"]})
    [doc] = await billed_docs(session, eid)
    assert doc["status"] == "paid"
    assert [(p["method"], p["reference"]) for p in doc["payments"]] == [("stripe", "pi_1")]
    await tick(session, cid, "2026-07-02")
    assert len(cloud.sent("attempt")) == 1 and cloud.sent("cancel") == []


async def test_succeeded_attempt_is_taken_and_settles_with_its_payment(client, session, monkeypatch, cloud):
    """Cloud reports a charge that went through before (or without) its payment reaching the
    invoice: the report is taken, nothing is charged or canceled again, the invoice says where
    the payment is when it could not take it, and the payment once recorded marks it paid."""
    from celerp.services import payments
    from ui.components.encode import to_markup
    from ui.routes.documents import _collection_status
    from ui.i18n import t
    freeze_day(monkeypatch, "2026-07-01")
    hd = await register(client)
    cid, eid, _ = await _collecting(client, hd)
    await tick(session, cid, "2026-07-01")
    [doc] = await billed_docs(session, eid)
    [sent] = cloud.sent("attempt")
    assert await _attempt_outcome(cid, doc["entity_id"], 1, "succeeded") is True
    [c] = await _collection(session, eid)
    assert (c["state"], c["definitive"]) == ("succeeded", True)
    assert t("collection.status_succeeded") in to_markup(_collection_status(c, "UTC"))
    await tick(session, cid, "2026-07-02")
    assert len(cloud.sent("attempt")) == 1 and cloud.sent("cancel") == []
    assert await _attempt_outcome(cid, doc["entity_id"], 1, "processing") is True  # a late, lesser report
    assert (await _collection(session, eid))[0]["state"] == "succeeded"
    assert await payments.receive_payment({
        "company_id": cid, "entity_id": doc["entity_id"], "reference": "pi_1", "amount_minor": sent["amount_minor"],
        "currency": sent["currency"], "paid_at": "2026-07-01T13:00:00+00:00", "managed": True,
        "context": sent["context"], "request_key": sent["request_key"]})
    [doc] = await billed_docs(session, eid)
    assert doc["status"] == "paid"
    assert (await _collection(session, eid))[0]["state"] == "paid"


async def test_collection_deliveries_validated_at_app(client, session, monkeypatch, cloud):
    """Deliveries naming another company, a document that is not there, an attempt the document never
    asked for or a payer who is not a contact write nothing; one without its fields is not taken."""
    freeze_day(monkeypatch, "2026-07-01")
    hd = await register(client)
    cid, eid, payer = await _collecting(client, hd)
    await tick(session, cid, "2026-07-01")
    [doc] = await billed_docs(session, eid)
    before = (await session.execute(select(LedgerEntry.id))).scalars().all()
    other = str(uuid.uuid4())
    assert await _attempt_outcome(other, doc["entity_id"], 1, "failed") is True
    assert await _attempt_outcome(cid, "doc:not-there", 1, "failed") is True
    assert await _attempt_outcome(cid, doc["entity_id"], 7, "failed") is True
    assert await _bind(cid, "contact:not-there") is True
    assert await _bind(other, payer) is True
    from celerp.services import collection
    assert await collection.receive_attempt({"company_id": cid, "entity_id": doc["entity_id"]}) is False
    assert await _bind(cid, payer, state="bogus") is False
    assert (await session.execute(select(LedgerEntry.id))).scalars().all() == before
    [c] = await _collection(session, eid)
    assert c["state"] == "submitted"


# ── page ─────────────────────────────────────────────────────────────────────

async def test_collection_ui_hidden_without_capability(owner_ui, session, monkeypatch, cloud):
    freeze_day(monkeypatch, "2026-06-15")
    api = owner_ui.api
    payer = await _payer(api, {})
    eid = await agreement(api, {}, start="2026-07-01", contact_id=payer)
    _flag(None)
    page = (await owner_ui.get(f"/subscriptions/{eid}")).text
    assert "auto_invoice_collect" not in page and "/collection/setup-link" not in page
    _flag(2)
    page = (await owner_ui.get(f"/subscriptions/{eid}")).text
    assert 'value="auto_invoice_collect"' in page and "/collection/setup-link" in page


def _toast(r) -> dict:
    import json
    return json.loads(r.headers.get("HX-Trigger") or "{}").get("celerpToast") or {}


async def test_agreement_page_shows_the_card_on_file_and_its_actions(owner_ui, session, monkeypatch, cloud):
    """The agreement page names the payer's card on file. Copy setup link shows the link to copy;
    Email setup link says it went, or shows the link to copy when the email did not; Cloud out of
    reach is refused saying so; Remove card revokes the card at Cloud and the page reads No card on file."""
    from ui.i18n import t
    freeze_day(monkeypatch, "2026-06-15")
    api = owner_ui.api
    cid = await company_id(api, {})
    payer = await _payer(api, {})
    eid = await agreement(api, {}, start="2026-07-01", contact_id=payer)
    page = (await owner_ui.get(f"/subscriptions/{eid}")).text
    assert t("subscriptions.no_card_on_file") in page and "/collection/revoke" not in page

    r = await owner_ui.post(f"/subscriptions/{eid}/collection/setup-link", data={"delivery": "copy"})
    assert r.status_code == 200 and LINK in r.text, r.text
    assert cloud.sent("setup-link")[-1]["delivery"] == "copy"
    r = await owner_ui.post(f"/subscriptions/{eid}/collection/setup-link", data={"delivery": "email"})
    assert _toast(r) == {"message": t("subscriptions.done_setup_link_emailed"), "type": "success"}, r.headers
    cloud.answers["setup-link"] = (200, {"link": LINK, "emailed": False})
    r = await owner_ui.post(f"/subscriptions/{eid}/collection/setup-link", data={"delivery": "email"})
    assert LINK in r.text and _toast(r) == {"message": t("subscriptions.setup_link_not_emailed"), "type": "warning"}
    cloud.answers["setup-link"] = None
    r = await owner_ui.post(f"/subscriptions/{eid}/collection/setup-link", data={"delivery": "email"})
    assert t("subscriptions.err_cloud_unreachable") in _toast(r).get("message", ""), r.headers

    assert await _bind(cid, payer, receipt_sent=False)
    page = (await owner_ui.get(f"/subscriptions/{eid}")).text
    assert t("subscriptions.card_on_file", brand="Visa", last4="4242") in page
    assert t("subscriptions.receipt_not_sent") in page and "/collection/revoke" in page
    cloud.answers["setup-link"] = (200, {"receipt_sent": True})
    r = await owner_ui.post(f"/subscriptions/{eid}/collection/setup-link", data={"delivery": "email", "resend_receipt": "true"})
    assert _toast(r) == {"message": t("subscriptions.done_receipt_sent"), "type": "success"}, r.headers
    assert cloud.sent("setup-link")[-1]["resend_receipt"] is True

    r = await owner_ui.post(f"/subscriptions/{eid}/collection/revoke")
    assert _toast(r) == {"message": t("subscriptions.done_card_removed"), "type": "success"}, r.headers
    assert cloud.sent("revoke")[-1]["payer_contact_id"] == payer
    page = (await owner_ui.get(f"/subscriptions/{eid}")).text
    assert t("subscriptions.no_card_on_file") in page and "/collection/revoke" not in page


async def test_agreement_on_collect_keeps_its_mode_shown_when_cloud_withdraws_collection(owner_ui, session, monkeypatch, cloud):
    """An agreement already on Bill and collect automatically still shows that mode (and its badge)
    after Cloud stops offering collection, so it can be set back to manual; the card section is gone."""
    from ui.i18n import t
    freeze_day(monkeypatch, "2026-06-15")
    cid, eid, _ = await _collecting(owner_ui.api, {})
    page = (await owner_ui.get(f"/subscriptions/{eid}")).text
    assert t("subscriptions.bills_and_collects") in page and t("subscriptions.consent_collection", date="").strip() in page
    _flag(None)
    page = (await owner_ui.get(f"/subscriptions/{eid}")).text
    assert 'value="auto_invoice_collect" selected' in page and t("subscriptions.bills_and_collects") in page
    assert "/collection/setup-link" not in page


async def test_invoice_page_says_how_its_collection_stands(owner_ui, session, monkeypatch, cloud):
    """The billed invoice's page reads its collection: pending while with Cloud, the payer's action
    link when Cloud needs it, Charge failed with the retry date, and why collection stopped."""
    from ui.i18n import sentence, t
    freeze_day(monkeypatch, "2026-07-01")
    cid, eid, payer = await _collecting(owner_ui.api, {})
    await tick(session, cid, "2026-07-01")
    [doc] = await billed_docs(session, eid)
    doc_id = doc["entity_id"]
    page = (await owner_ui.get(f"/docs/{doc_id}")).text
    assert t("collection.status_pending") in page
    assert await _attempt_outcome(cid, doc_id, 1, "requires_action", definitive=False,
                                  action_url="https://pay.test/act/1")
    page = (await owner_ui.get(f"/docs/{doc_id}")).text
    assert t("collection.status_requires_action") in page and 'href="https://pay.test/act/1"' in page
    eligible = datetime(2026, 7, 4, 12, tzinfo=timezone.utc)
    assert await _attempt_outcome(cid, doc_id, 1, "failed", failure_code="card_declined",
                                  retry_eligible_at=eligible.isoformat())
    page = (await owner_ui.get(f"/docs/{doc_id}")).text
    assert sentence("collection.status_failed_retry", date="2026-07-04") in page
    assert await _bind(cid, payer, "revoked", card_brand=None, card_last4=None)
    _at(monkeypatch, eligible)
    await tick(session, cid, "2026-07-04")
    page = (await owner_ui.get(f"/docs/{doc_id}")).text
    assert t("collection.status_stopped", reason=t("collection.stopped_no_card_on_file")) in page


async def test_every_reason_collection_stops_for_is_one_the_invoice_page_names():
    """Each reason the app writes on a stopped collection is in STOP_REASONS, which the invoice
    page reads by name (anything else reads as Cloud's refusal), and each has its words."""
    import inspect
    import json
    import re
    from pathlib import Path
    from celerp.services import collection
    from celerp_subscriptions import collect
    root = Path(collection.__file__).resolve().parents[2]
    written = set()
    for module in (collection, collect):
        source = Path(module.__file__).read_text(encoding="utf-8")
        written |= set(re.findall(r'"state": "stopped", "reason": "(\w+)"', source))
        written |= set(re.findall(r'return "off", "(\w+)"', source))  # the off event's reason, which stops a new attempt
        written |= set(re.findall(r'stop_for_hand\([^)]*"(\w+)"\)', source))  # stopped, the company told to collect by hand
    written |= set(re.findall(r'return "(\w+)"$', inspect.getsource(collect.stop_reason), re.M))
    assert written == collection.STOP_REASONS
    words = json.loads((root / "ui" / "locales" / "en.json").read_text(encoding="utf-8"))
    assert [r for r in collection.STOP_REASONS if f"collection.stopped_{r}" not in words] == []


# ── a request key names one request ──────────────────────────────────────────

async def _unanswered(client, session, monkeypatch, cloud) -> tuple[str, str]:
    """An agreement whose first attempt was asked for and never answered: (company id, agreement id)."""
    freeze_day(monkeypatch, "2026-07-01")
    hd = await register(client)
    cid, eid, _ = await _collecting(client, hd)
    cloud.answers["attempt"] = None
    await tick(session, cid, "2026-07-01")
    [c] = await _collection(session, eid)
    assert c["state"] == "pending" and c["asked"]
    return cid, eid


async def test_retry_after_a_lost_answer_sends_the_request_first_sent(client, session, monkeypatch, cloud):
    """An attempt whose answer was lost is asked for again with exactly the request first sent,
    whatever changed in the company's settings or payment generation since."""
    from celerp.services import payments
    from celerp.services.company_lock import locked_company
    cid, eid = await _unanswered(client, session, monkeypatch, cloud)
    company = await locked_company(session, uuid.UUID(cid))
    company.settings = {**(company.settings or {}), "timezone": "Asia/Bangkok"}
    await session.flush()
    generation = await payments.checkout_generation()

    async def _next_generation():
        return generation + 1
    monkeypatch.setattr(payments, "checkout_generation", _next_generation)
    cloud.answers["attempt"] = lambda p: (200, {"state": "submitted", "attempt_number": p["attempt_number"]})
    await tick(session, cid, "2026-07-02")
    first, again = cloud.sent("attempt")
    assert again == first
    [c] = await _collection(session, eid)
    assert c["state"] == "submitted"


async def test_an_attempt_cloud_was_too_busy_to_send_is_asked_again(client, session, monkeypatch, cloud):
    """Cloud answers payment_busy when it never asked Stripe (its payer lanes were full): the
    attempt is not settled, never waits as an unknown outcome, and the next pass asks again with
    the request first sent, which Cloud then takes."""
    from celerp_subscriptions import collect
    freeze_day(monkeypatch, "2026-07-01")
    hd = await register(client)
    cid, eid, _ = await _collecting(client, hd)
    cloud.answers["attempt"] = (503, {"detail": {"code": "payment_busy",
                                                 "message": "Too many payments are starting right now."}})
    await tick(session, cid, "2026-07-01")
    [c] = await _collection(session, eid)
    assert c["state"] == "pending" and c["asked"] and collect.phase_of(c) == "asked"
    assert collect.TABLE[(collect.phase_of(c), "none")] == "ask"
    cloud.answers["attempt"] = lambda p: (200, {"state": "succeeded", "attempt_number": p["attempt_number"],
                                                "failure_code": None, "retry_eligible_at": None})
    await tick(session, cid, "2026-07-01")
    first, again = cloud.sent("attempt")
    assert again == first
    [c] = await _collection(session, eid)
    assert c["state"] == "succeeded"


async def test_a_refused_retry_of_an_unanswered_attempt_is_reconciled_before_it_ends(client, session, monkeypatch,
                                                                                   cloud):
    """Cloud refusing the retry of an attempt whose first answer was lost does not stop collection
    while that first outcome is unknown: the attempt is cancelled at Cloud, and ends only on its answer."""
    cid, eid = await _unanswered(client, session, monkeypatch, cloud)
    cloud.answers["attempt"] = (409, {"detail": "attempt_number_used"})
    cloud.answers["cancel"] = None
    await tick(session, cid, "2026-07-02")
    [c] = await _collection(session, eid)
    assert c["state"] == "pending" and c["cancel"] == "queued"
    assert len(cloud.sent("cancel")) == 1
    cloud.answers["cancel"] = (409, {"detail": "attempt_settled"})
    await tick(session, cid, "2026-07-03")
    [c] = await _collection(session, eid)
    assert c["state"] == "pending" and c["cancel"] == "refused"
    [doc] = await billed_docs(session, eid)
    assert await _attempt_outcome(cid, doc["entity_id"], 1, "succeeded")
    [c] = await _collection(session, eid)
    assert c["state"] == "succeeded"
    assert len(cloud.sent("attempt")) == 2


async def test_an_amendment_invoice_is_collected_as_a_period_invoice_is(client, session, monkeypatch, cloud):
    """An invoice an amendment issues on an agreement that collects automatically opens its own
    attempt and is charged after the amendment commits, as each period's invoice is."""
    freeze_day(monkeypatch, "2026-07-01")
    hd = await register(client)
    cid, eid, payer = await _collecting(client, hd)
    await tick(session, cid, "2026-07-01")
    [july] = [d["entity_id"] for d in await billed_docs(session, eid)]
    assert await _attempt_outcome(cid, july, 1, "failed") is True
    line = (await template(client, hd, eid))["line_items"][0]["line_id"]
    freeze_day(monkeypatch, "2026-07-15")
    r = await client.post(f"/subscriptions/{eid}/amend", headers=hd, json={
        "effective": "2026-07-15", "quantities": {line: 3}, "request_key": uuid.uuid4().hex})
    assert r.status_code == 200, r.text
    invoice = r.json()["invoice_id"]
    [doc] = [d for d in await billed_docs(session, eid) if d["entity_id"] == invoice]
    assert doc["collection"]["attempt_number"] == 1 and doc["collection"]["state"] == "submitted"
    assert [p["entity_id"] for p in cloud.sent("attempt")][-1] == invoice


async def _edit(client, headers, eid: str, field: str, value):
    """The document's own edit of one field, naming the version it read."""
    version = (await client.get(f"/docs/{eid}", headers=headers)).json()["version"]
    return await client.patch(f"/docs/{eid}", headers=headers, json={
        "expected_version": version, "fields_changed": {field: {"new": value}}})


async def test_payer_change_needs_the_collection_permission(client, session, monkeypatch, cloud):
    """Changing who pays an agreement that collects automatically, through the document's own
    edit, needs automate_collection: a member who may only edit documents is refused and the
    payer stays."""
    freeze_day(monkeypatch, "2026-06-15")
    hd = await register(client)
    cid, eid, payer = await _collecting(client, hd)
    other = await _payer(client, hd, "other@example.test")
    assert await _bind(cid, other)
    manager, _ = await member(client, session, hd, "manager")
    r = await _edit(client, manager, eid, "contact_id", other)
    assert r.status_code == 403, r.text
    assert (await template(client, hd, eid))["contact_id"] == payer


async def test_every_invoice_an_automatic_agreement_issues_opens_its_collection(client, session, monkeypatch, cloud):
    """Guard over every path that issues an agreement's invoice (a period billed by the
    dispatcher, a period billed early by hand, an amendment's invoice): each invoice opens
    attempt 1 for what it owes and is asked for; the amendment's credit note collects nothing."""
    freeze_day(monkeypatch, "2026-07-01")
    hd = await register(client)
    cid, eid, _ = await _collecting(client, hd)
    await tick(session, cid, "2026-07-01")
    r = await client.post(f"/subscriptions/{eid}/bill-early", headers=hd, json={"request_key": uuid.uuid4().hex})
    assert r.status_code == 200, r.text
    for earlier in await billed_docs(session, eid):
        assert await _attempt_outcome(cid, earlier["entity_id"], 1, "failed") is True
    line = (await template(client, hd, eid))["line_items"][0]["line_id"]
    freeze_day(monkeypatch, "2026-08-10")
    r = await client.post(f"/subscriptions/{eid}/amend", headers=hd, json={
        "effective": "2026-08-10", "quantities": {line: 4}, "request_key": uuid.uuid4().hex})
    assert r.status_code == 200, r.text
    docs = await billed_docs(session, eid)
    invoices = [d for d in docs if d["doc_type"] == "invoice"]
    assert len(invoices) == 3
    assert all(d["collection"]["attempt_number"] == 1 and d["collection"]["asked"] for d in invoices), invoices
    assert [d.get("collection") for d in docs if d["doc_type"] == "credit_note"] == [None]
    assert sorted(p["entity_id"] for p in cloud.sent("attempt")) == sorted(d["entity_id"] for d in invoices)


# Every field the document edit still changes on an agreement past draft, with the permission a
# change to it needs on an agreement that collects automatically, beyond edit_documents.
_EDITABLE_AFTER_DRAFT = {
    "description": None, "customer_note": None, "internal_note": None, "shipping_attn": None,
    "contact_shipping_address": None, "ref_id": None, "line_items": None, "contact_id": "automate_collection",
    "contact_name": None, "contact_company_name": None, "contact_billing_address": None, "contact_phone": None,
    "contact_email": None, "contact_tax_id": None, "payment_terms": None, "accounting_sync_excluded": None,
}


async def test_every_field_editable_after_draft_needs_its_permission(client, session, monkeypatch, cloud):
    """Guard over every field the document edit changes on an active agreement that collects
    automatically, driven by a member who may only edit documents: who pays is refused (403)
    and stays, every other field changes. The owner's payer change waits (409) while a charge
    asked of Cloud has no answer, and goes through once it has one."""
    from celerp_docs.routes import _FINALIZED_EDITABLE_FIELDS
    assert set(_EDITABLE_AFTER_DRAFT) == _FINALIZED_EDITABLE_FIELDS
    freeze_day(monkeypatch, "2026-06-15")
    hd = await register(client)
    cid, eid, payer = await _collecting(client, hd)
    other = await _payer(client, hd, "other@example.test")
    assert await _bind(cid, other)
    manager, _ = await member(client, session, hd, "manager")
    doc = await template(client, hd, eid)
    assert doc["status"] == "active"
    values = {"contact_id": other, "accounting_sync_excluded": True, "line_items": [
        {**li, "description": "Changed"} for li in doc["line_items"]]}
    for field, permission in _EDITABLE_AFTER_DRAFT.items():
        r = await _edit(client, manager, eid, field, values.get(field, f"Changed {field}"))
        assert r.status_code == (403 if permission else 200), (field, r.text)
    assert (await template(client, hd, eid))["contact_id"] == payer
    freeze_day(monkeypatch, "2026-07-01")
    cloud.answers["attempt"] = None
    await tick(session, cid, "2026-07-01")
    [c] = await _collection(session, eid)
    assert c["state"] == "pending" and c["asked"]
    [invoice] = await billed_docs(session, eid)
    r = await _edit(client, hd, eid, "contact_id", other)
    assert r.status_code == 409 and _says(r, "subscriptions.err_payer_change_in_flight", ref=invoice["ref_id"]), r.text
    assert await _attempt_outcome(cid, invoice["entity_id"], 1, "succeeded")
    r = await _edit(client, hd, eid, "contact_id", other)
    assert r.status_code == 200, r.text
    assert (await template(client, hd, eid))["contact_id"] == other


def _while_asking(monkeypatch, cloud, step):
    """Cloud stand-in that runs ``step(payload)`` after Cloud answered an attempt and before the
    app records the answer, as a delivery or another writer can between the two."""
    from celerp.services import collection

    async def ask(path, payload):
        answer = await cloud(path, payload)
        if path.endswith("/attempt"):
            await step(payload)
        return answer
    monkeypatch.setattr(collection, "_ask", ask)


async def test_an_outcome_delivered_while_asking_outranks_the_answer(client, session, monkeypatch, cloud):
    """When Cloud's delivery of an attempt's outcome lands while the app still waits on the answer
    to that attempt, the delivered outcome stands: a refusal answered after it ends nothing."""
    freeze_day(monkeypatch, "2026-07-01")
    hd = await register(client)
    cid, eid, _ = await _collecting(client, hd)
    cloud.answers["attempt"] = (409, {"detail": "no_card_on_file"})

    async def delivered(p):
        assert await _attempt_outcome(cid, p["entity_id"], p["attempt_number"], "succeeded")
    _while_asking(monkeypatch, cloud, delivered)
    await tick(session, cid, "2026-07-01")
    [c] = await _collection(session, eid)
    assert c["state"] == "succeeded"


async def test_an_invoice_gone_while_asking_records_nothing(client, session, monkeypatch, cloud):
    """An invoice removed while its attempt was with Cloud leaves the answer unrecorded and the
    pass unbroken."""
    from sqlalchemy import delete
    from celerp.services.company_lock import locked_company
    from celerp_subscriptions import collect
    cid, eid = await _unanswered(client, session, monkeypatch, cloud)
    [doc] = await billed_docs(session, eid)

    async def removed(p):
        await locked_company(session, uuid.UUID(cid))  # the company first, as every writer locks
        await session.execute(delete(Projection).where(
            Projection.company_id == uuid.UUID(cid), Projection.entity_id == p["entity_id"]))
    _while_asking(monkeypatch, cloud, removed)
    await collect.advance(lambda: _same(session), uuid.UUID(cid), doc["entity_id"])
    assert await billed_docs(session, eid) == []
    assert len(cloud.sent("attempt")) == 2
