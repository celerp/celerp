# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""A stand-in Celerp relay for the Stripe connector: the connected account's context,
the read-only proxy over its billing objects (with Stripe's event list), adopt, and
cancel at period end. Objects are Stripe-shaped at the relay's pinned API version;
every request is recorded so a test can assert what the app asked for and what it
never asked for. ``answer`` forces a status for a path (a lapsed Connect, a relay
outage, an object gone from Stripe).

An adopted payment reaches the app the way the relay delivers every card payment:
``deliver()`` hands each pending delivery to ``receive_payment``."""
from __future__ import annotations

import json
import re
import time
import uuid
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest import mock

import httpx
import pytest
import pytest_asyncio
import respx

from company_backup_support import company, owner, token
from connector_test_support import connected
from test_helpers import ui_signed_in

RELAY = "https://relay.test"
API = f"{RELAY}/connectors/stripe/api"
ACCOUNT = "acct_1TestAccount"
ACCOUNT_NAME = "Example Studio"
IMPORT_FROM = date(2026, 1, 1)  # the import-from day the first sync review saved
# The stripe_company fixture's books, as a payment on one of its USD invoices carries them.
BOOKS = {"deposit_account": "1111", "timezone": "Asia/Bangkok", "base_currency": "USD", "rate": "1"}
_PREFIX = {"customers": "cus_", "invoices": "in_", "subscriptions": "sub_", "credit_notes": "cn_",
           "payouts": "po_"}


def epoch(text: str) -> int:
    """A UTC timestamp written as ISO text, as Stripe's integer epoch seconds."""
    return int(datetime.fromisoformat(text).replace(tzinfo=timezone.utc).timestamp())


def customer(cid: str = "cus_1", *, name: str | None = "Buyer Co", email: str | None = "buyer@example.com",
             created: int | None = None, deleted: bool = False) -> dict:
    if deleted:
        return {"id": cid, "object": "customer", "deleted": True}
    return {"id": cid, "object": "customer", "name": name, "email": email,
            "created": created or epoch("2026-01-01T00:00:00")}


def invoice(iid: str = "in_1", *, number: str | None = "EX-0001", status: str = "paid",
            amount: int = 10000, currency: str = "usd", cust: dict | None = None,
            finalized: str = "2026-03-01T10:00:00", created: str | None = None,
            due: str | None = None, paid_parts: list[tuple[str, int, str]] | None = None,
            subscription: str | None = None, period: tuple[str, str] | None = None,
            lines: list[dict] | None = None, total: int | None = None) -> dict:
    """A finalized invoice of one line. ``paid_parts`` are (payment id, amount, paid at)
    InvoicePayments; a paid invoice with none is paid by one payment ``pi_<id>``."""
    cust = cust or customer()
    if paid_parts is None:
        paid_parts = [(f"pi_{iid[3:]}", amount, finalized)] if status == "paid" else []
    start, end = period or (finalized, finalized)
    line = {"id": f"il_{iid[3:]}", "object": "line_item", "description": "Consulting", "quantity": 1,
            "amount": amount, "pricing": {"unit_amount_decimal": str(amount)},
            "discount_amounts": [], "taxes": [],
            "period": {"start": epoch(start), "end": epoch(end)},
            "parent": ({"type": "subscription_item_details",
                        "subscription_item_details": {"subscription": subscription}}
                       if subscription else None)}
    paid = sum(p[1] for p in paid_parts)
    return {
        "id": iid, "object": "invoice", "number": number, "status": status, "currency": currency,
        "total": amount if total is None else total, "amount_due": amount, "amount_paid": paid,
        "amount_remaining": amount - paid, "created": epoch(created or finalized),
        "due_date": epoch(due) if due else None,
        "status_transitions": {"finalized_at": epoch(finalized) if status != "draft" else None,
                               "paid_at": epoch(paid_parts[-1][2]) if status == "paid" else None},
        "customer": cust, "customer_name": cust.get("name"), "customer_email": cust.get("email"),
        "parent": ({"type": "subscription_details",
                    "subscription_details": {"subscription": subscription}} if subscription else None),
        "lines": {"object": "list", "data": lines or [line], "has_more": False},
        "payments": {"object": "list", "has_more": False, "data": [
            {"id": f"inpay_{pid}", "object": "invoice_payment", "amount_paid": part, "currency": currency,
             "status": "paid", "status_transitions": {"paid_at": epoch(at)},
             "payment": {"type": "payment_intent", "payment_intent": pid}}
            for pid, part, at in paid_parts]},
    }


def subscription(sid: str = "sub_1", *, interval: str = "month", count: int = 1, status: str = "active",
                 cust: dict | None = None, amount: int = 10000, currency: str = "usd",
                 period: tuple[str, str] = ("2026-03-01T00:00:00", "2026-04-01T00:00:00"),
                 cancel_at_period_end: bool = False, cancel_at: str | None = None,
                 items: list[dict] | None = None, created: str = "2026-01-01T00:00:00") -> dict:
    """A subscription of one licensed price billed every ``count`` ``interval``; its item
    carries the current period as Stripe's current API version does."""
    cust = cust or customer()
    start, end = period
    item = {"id": f"si_{sid[4:]}", "object": "subscription_item", "quantity": 1,
            "current_period_start": epoch(start), "current_period_end": epoch(end),
            "price": {"id": f"price_{sid[4:]}", "object": "price", "currency": currency, "unit_amount": amount,
                      "product": {"id": "prod_1", "name": "Consulting"},
                      "recurring": {"interval": interval, "interval_count": count, "usage_type": "licensed"}}}
    return {"id": sid, "object": "subscription", "status": status, "currency": currency, "customer": cust,
            "created": epoch(created), "start_date": epoch(created), "billing_cycle_anchor": epoch(start),
            "cancel_at_period_end": cancel_at_period_end, "cancel_at": epoch(cancel_at) if cancel_at else None,
            "items": {"object": "list", "data": items or [item], "has_more": False}}


def renewal(subtotal: int, currency: str = "usd", *, proration: bool = False) -> dict:
    """The relay's answer of Stripe's preview of a subscription's next invoice."""
    return {"currency": currency, "subtotal": subtotal, "proration": proration, "lines_in_part": False}


def _renewal_of(sub: dict) -> dict | None:
    """Stripe's next invoice for ``sub`` when each item has a plain price in its currency: the
    unit amount per unit, or per package of ``transform_quantity``, rounded as the price says.
    None (no preview) for any other shape: a test of one states Stripe's charge (renewals)."""
    subtotal = 0
    for item in sub["items"]["data"]:
        price, qty = item["price"], item.get("quantity") or 1
        if price.get("currency") != sub["currency"] or type(price.get("unit_amount")) is not int:
            return None
        if pack := price.get("transform_quantity"):
            qty = -(-qty // pack["divide_by"]) if pack["round"] == "up" else qty // pack["divide_by"]
        subtotal += price["unit_amount"] * qty
    return renewal(subtotal, sub["currency"])


def payout(pid: str = "po_1", *, amount: int = 5000, currency: str = "usd", arrival: str = "2026-03-12T00:00:00",
           status: str = "paid", created: str | None = None, returned: str | None = None) -> dict:
    """A payout from the Stripe balance to the account's bank, arriving on ``arrival``. One
    failed or canceled carries the balance transaction that returned it, made at ``returned``
    (when it was made, unless given), expanded as the relay serves it."""
    back = {} if status not in ("failed", "canceled") else {"failure_balance_transaction": {
        "id": f"txn_back_{pid}", "object": "balance_transaction", "created": epoch(returned or created or arrival)}}
    return {"id": pid, "object": "payout", "amount": amount, "currency": currency,
            "arrival_date": epoch(arrival), "status": status, "created": epoch(created or arrival), **back}


def balance_txn(tid: str, net: int, at: str, *, currency: str = "usd", kind: str = "charge") -> dict:
    """A movement of the Stripe balance (``net`` after fees) made at ``at``."""
    return {"id": tid, "object": "balance_transaction", "amount": net, "net": net, "currency": currency,
            "created": epoch(at), "type": kind}


def event(etype: str, obj: dict) -> dict:
    """A Stripe event about ``obj``, stamped with the moment it happens, as Stripe stamps it."""
    return {"id": f"evt_{uuid.uuid4().hex[:12]}", "object": "event", "type": etype,
            "created": int(time.time()), "data": {"object": {"id": obj["id"], "object": obj["object"]}}}


async def _no_wait(_delay: float) -> None:
    return None


class _AttributedLater(httpx.SyncByteStream, httpx.AsyncByteStream):
    """The body of a relay answer whose attribution (who changed when the subscription ends) is
    read from Stripe's events when the body is read: the relay reads them after its write."""

    def __init__(self, answer: dict, attribution):
        self._answer, self._attribution = answer, attribution

    def _body(self) -> bytes:
        return json.dumps({**self._answer, **self._attribution()}).encode()

    def __iter__(self):
        yield self._body()

    async def __aiter__(self):
        yield self._body()


class StripeRelay:
    """The relay and the connected Stripe account behind it."""

    def __init__(self):
        self.objects: dict[str, dict] = {}
        self.events: list[dict] = []
        self.balance: dict | None = {"object": "balance", "available": [{"amount": 0, "currency": "usd"}],
                                     "pending": []}
        self.balance_transactions: list[dict] = []
        self.unlinked: list[dict] = []
        self.unlinked_pages: list[list[dict]] | None = None
        self.context: dict | None = {"platform": "stripe", "store_handle": ACCOUNT,
                                     "display_name": ACCOUNT_NAME}
        self.answer: dict[str, httpx.Response] = {}
        self.requests: list[httpx.Request] = []
        self.adopted: list[dict] = []
        self.adopt_answer: dict[str, httpx.Response] = {}
        self.pending: list[dict] = []
        self.cancels: list[dict] = []
        self.cancel_keys: set[tuple] = set()
        # Each keyed write that changed when a subscription ends: (request key, flag, cancel_at).
        self.cancel_changes: dict[str, list[tuple]] = {}
        # Request keys whose changes Stripe's events do not list yet.
        self.unlisted: set[str] = set()
        self.cancel_answer: httpx.Response | None = None
        self.subscription_period_end: dict[str, int] = {}
        # Stripe's preview of a subscription's next invoice (the relay's "renewal"), by id, where a
        # test states it; else _renewal_of works it out as Stripe would for a plain price.
        self.renewals: dict[str, dict | None] = {}
        self.company_id: str | None = None
        self.page_size: int | None = None  # list pages as Stripe does: this many, then has_more
        # An invoice's or credit note's every line, where the object embeds only the first.
        self.lines: dict[str, list[dict]] = {}
        # An invoice's every payment, where the invoice embeds only the first page of them.
        self.payments: dict[str, list[dict]] = {}

    # -- the account's objects ------------------------------------------------
    def add(self, *objs: dict) -> None:
        for obj in objs:
            self.objects[obj["id"]] = obj
            cust = obj.get("customer")
            if isinstance(cust, dict) and not cust.get("deleted"):
                self.objects.setdefault(cust["id"], cust)

    def change(self, etype: str, obj: dict) -> None:
        """``obj`` changes in Stripe now: its new state is what any later read sees."""
        self.add(obj)
        self.events.append(event(etype, obj))

    def gone(self, object_id: str) -> None:
        self.objects.pop(object_id, None)

    # -- recorded requests ----------------------------------------------------
    def asked(self, path_part: str) -> list[httpx.Request]:
        return [r for r in self.requests if path_part in r.url.path]

    def event_since(self) -> list[int]:
        return [int(r.url.params["created[gte]"]) for r in self.asked("/api/events")
                if "created[gte]" in r.url.params]

    # -- the routes -----------------------------------------------------------
    def _admitted(self, request: httpx.Request) -> httpx.Response | None:
        """The relay's account check: a Stripe call names the account it was admitted for, and
        is refused before Stripe is asked while another account is connected."""
        from celerp.connectors.stripe import ACCOUNT_HEADER

        named = request.headers.get(ACCOUNT_HEADER)
        if "/tokens/" in request.url.path or self.context is None:
            return None
        if not named:
            return httpx.Response(400, json={"detail": "Name the Stripe account this call was admitted for."})
        if named != self.context["store_handle"]:
            return httpx.Response(409, json={"detail": {"code": "account_changed",
                                                        "message": "Another Stripe account is connected."}})
        return None

    def _forced(self, request: httpx.Request) -> httpx.Response | None:
        if refused := self._admitted(request):
            return refused
        for part, response in self.answer.items():
            if part in request.url.path:
                return response
        return None

    def _context(self, request):
        self.requests.append(request)
        if forced := self._forced(request):
            return forced
        return httpx.Response(200, json=self.context) if self.context else httpx.Response(404)

    def _list(self, request, resource: str):
        self.requests.append(request)
        if forced := self._forced(request):
            return forced
        since = int(request.url.params.get("created[gte]", 0))
        if resource == "events":
            types = set(request.url.params.get_list("types[]"))
            data = [e for e in self.events if e["created"] >= since and (not types or e["type"] in types)]
        elif resource == "unlinked_payments":
            # The relay's listing: pages named by its own cursor, a page possibly empty
            # while more follow; one page unless the test sets unlinked_pages.
            pages = self.unlinked_pages or [self.unlinked]
            n = int(request.url.params.get("cursor", "charge:0").split(":")[1] or 0)
            # Each names when it settled (a card payment as it is made), and the listing
            # keeps those settled since, whenever they were made.
            data = [{"settled": p["created"], **p} for p in pages[n]]
            data = [p for p in data if p["settled"] >= since]
            more = n + 1 < len(pages)
            return httpx.Response(200, json={"object": "list", "data": data, "has_more": more,
                                             "next_cursor": f"charge:{n + 1}" if more else None})
        elif resource == "balance_transactions":
            # Stripe lists balance movements newest first.
            data = sorted((t for t in self.balance_transactions if t["created"] >= since),
                          key=lambda t: t["created"], reverse=True)
        else:
            prefix = _PREFIX[resource]
            data = [o for o in self.objects.values()
                    if o["id"].startswith(prefix) and o.get("created", 0) >= since]
        if after := request.url.params.get("starting_after"):
            data = data[[o["id"] for o in data].index(after) + 1:]
        more = self.page_size is not None and len(data) > self.page_size
        return httpx.Response(200, json={"object": "list", "data": data[:self.page_size] if more else data,
                                         "has_more": more})

    def _one(self, request, resource: str, object_id: str):
        self.requests.append(request)
        if forced := self._forced(request):
            return forced
        if resource == "balance":
            return httpx.Response(200, json=self.balance) if self.balance else httpx.Response(502)
        obj = self.objects.get(object_id)
        if obj is None:
            return httpx.Response(404, json={"detail": {"code": "object_missing",
                                                        "message": "Stripe has no such object."}})
        return httpx.Response(200, json=obj)

    def _lines(self, request, resource: str, object_id: str):
        """One page of an invoice's or credit note's lines, ``limit`` at a time."""
        self.requests.append(request)
        if forced := self._forced(request):
            return forced
        obj = self.objects.get(object_id)
        if obj is None:
            return httpx.Response(404, json={"detail": {"code": "object_missing",
                                                        "message": "Stripe has no such object."}})
        data = self.lines.get(object_id) or obj["lines"]["data"]
        if after := request.url.params.get("starting_after"):
            data = data[[li["id"] for li in data].index(after) + 1:]
        limit = int(request.url.params.get("limit", 10))
        return httpx.Response(200, json={"object": "list", "data": data[:limit],
                                         "has_more": len(data) > limit})

    def _adopt(self, request):
        self.requests.append(request)
        body = json.loads(request.content)
        self.adopted.append(body)
        if forced := self._forced(request) or self.adopt_answer.get(body["object_id"]):
            return forced
        obj = self.objects.get(body["object_id"])
        if obj is None:
            return httpx.Response(404, json={"detail": "object_missing"})
        parts = ([(p["payment"]["payment_intent"], p["amount_paid"], p["currency"],
                   p["status_transitions"]["paid_at"])
                  for p in self.payments.get(obj["id"]) or obj["payments"]["data"]]
                 if obj["object"] == "invoice"
                 else [(obj["id"], obj.get("amount_received") or obj.get("amount_captured"),
                        obj["currency"], obj.get("settled") or obj["created"])])
        if obj["object"] == "invoice" and not parts and (obj.get("paid_out_of_band") or obj["amount_paid"]):
            return httpx.Response(200, json={"adopted": [], "status": "paid_outside_stripe"})
        delivered = {d["reference"] for d in self.pending} | {a.get("reference") for a in self.adopted}
        for ref, amount, currency, at in parts:
            if ref not in delivered:
                self.pending.append({
                    "company_id": body["company_id"], "entity_id": body.get("entity_id"),
                    "reference": ref, "amount_minor": amount, "currency": currency.upper(),
                    "paid_at": datetime.fromtimestamp(at, timezone.utc).isoformat(),
                    "managed": True, "context": body.get("context")})
        return httpx.Response(200, json={"adopted": [p[0] for p in parts]})

    def _cancel(self, request, sub_id: str):
        self.requests.append(request)
        body = json.loads(request.content)
        # A write refused before Stripe is asked names it (mutation_outcome not_attempted), as
        # the relay does; once Stripe was asked, unknown.
        before = {} if body.get("preview") else {"mutation_outcome": "not_attempted"}
        if refused := self._admitted(request):
            return httpx.Response(refused.status_code, json={"detail": {**refused.json()["detail"], **before}})
        sub = self.objects.get(sub_id)
        if not body.get("preview") and sub is not None and self.cancel_answer is None and body.get("expected") != {
                "cancel_at_period_end": sub["cancel_at_period_end"], "cancel_at": sub.get("cancel_at"),
                "current_period_end": self.subscription_period_end.get(
                    sub_id, sub["items"]["data"][0]["current_period_end"])}:
            # The relay compares the cancellation the write was approved against with Stripe's
            # just before writing: another refuses it before Stripe is asked.
            return httpx.Response(409, json={"detail": {
                "code": "cancellation_changed", "mutation_outcome": "not_attempted",
                "message": "Stripe's cancellation changed since it was approved."}})
        self.cancels.append({"sub_id": sub_id, **body})
        if self.cancel_answer is not None:
            return self.cancel_answer
        sub = self.objects.get(sub_id)
        if sub is None:
            return httpx.Response(404, json={"detail": {"code": "object_missing",
                                                        "message": "Stripe has no such object.", **before}})
        end = self.subscription_period_end.get(sub_id, sub["items"]["data"][0]["current_period_end"])
        if not body.get("preview"):
            # Stripe applies a request key once; the relay reads the outcome afresh.
            cancel, request_key = bool(body["cancel"]), body["request_key"]
            if (sub_id, cancel, request_key) not in self.cancel_keys:
                self.cancel_keys.add((sub_id, cancel, request_key))
                # Stripe holds an end-of-period cancel as cancel_at that end, and clears
                # any cancellation date when told not to cancel at the period's end.
                after = (cancel, end if cancel else None)
                if after != (sub["cancel_at_period_end"], sub.get("cancel_at")):
                    # Stripe's customer.subscription.updated event, naming the request's key.
                    self.cancel_changes.setdefault(sub_id, []).append((request_key, *after))
                sub["cancel_at_period_end"], sub["cancel_at"] = after
            if sub["cancel_at_period_end"] != bool(body["cancel"]):
                return httpx.Response(502, json={"detail": {
                    "code": "change_not_applied", "mutation_outcome": "unknown",
                    "message": "Stripe does not hold the change. Try again with a new request."}})
        start = sub["items"]["data"][0]["current_period_start"]
        cust = sub["customer"] if isinstance(sub.get("customer"), dict) else {"id": sub.get("customer")}
        modifiers = {f: sub.get(f) for f in ("discounts", "discount", "default_tax_rates", "automatic_tax",
                                             "trial_end", "pending_update", "schedule", "pause_collection",
                                             "billing_thresholds", "pending_invoice_item_interval")}
        def attribution() -> dict:
            """Who changed when it ends since the move began, as Stripe's events list it when the
            answer is read (the relay reads them after its write). The changes listed (a key in
            ``unlisted`` not yet), in order: a write's own success names it as made; the changes
            after its own, or every one when its own is not listed, by another key are another
            request's, as is a change to the subscription made outside the keyed writes (a test
            editing it)."""
            if body.get("since") is None:
                return {}
            changes = [c for c in self.cancel_changes.get(sub_id, []) if c[0] not in self.unlisted]
            made = next((i for i, (k, c, _) in enumerate(changes)
                         if k == body["request_key"] and c == bool(body["cancel"])), None)
            written = made is not None or not body.get("preview")
            later = changes[made + 1:] if made is not None else changes
            return {"made_by_key": written, "changed_by_other": written and (
                any(k != body["request_key"] for k, _, _ in later)
                or bool(changes) and (sub["cancel_at_period_end"], sub.get("cancel_at")) != changes[-1][1:])}
        return httpx.Response(200, headers={"content-type": "application/json"}, stream=_AttributedLater({
                                         "current_period_start": start, "current_period_end": end,
                                         "status": sub["status"], "cancel_at": sub.get("cancel_at"), **modifiers,
                                         "customer": {"id": cust.get("id"), "discount": cust.get("discount")},
                                         "currency": sub["currency"], "items": sub["items"]["data"],
                                         "renewal": self.renewals[sub_id] if sub_id in self.renewals else _renewal_of(sub),
                                         "cancel_at_period_end": bool(body["cancel"])
                                         if not body.get("preview") else sub["cancel_at_period_end"]}, attribution))

    def writes(self) -> list[dict]:
        return [c for c in self.cancels if not c.get("preview")]

    async def deliver(self) -> None:
        """The relay delivers every adopted payment it has not delivered yet."""
        from celerp.services.payments import receive_payment
        while self.pending:
            delivery = self.pending.pop(0)
            if delivery["entity_id"] is None:
                delivery = {k: v for k, v in delivery.items() if k != "entity_id"}
            await receive_payment(delivery)

    def __enter__(self):
        # A retried answer comes back at once: the stand-in has no rate to wait out, and the
        # client's 1 + 2 + 4 s backoff would otherwise add seven seconds to every refused read.
        self._no_wait = mock.patch("celerp.connectors.http.asyncio", SimpleNamespace(sleep=_no_wait))
        self._no_wait.start()
        self.mock = respx.mock(assert_all_called=False)
        self.mock.__enter__()
        self.mock.get(f"{RELAY}/tokens/stripe/context").mock(side_effect=self._context)
        self.mock.get(url__regex=rf"^{re.escape(API)}/(?P<resource>[a-z_]+)(\?.*)?$").mock(
            side_effect=lambda r, resource: (self._one(r, resource, "") if resource == "balance"
                                             else self._list(r, resource)))
        self.mock.get(url__regex=rf"^{re.escape(API)}/(?P<resource>[a-z_]+)/(?P<object_id>[A-Za-z0-9_]+)$").mock(
            side_effect=self._one)
        self.mock.get(url__regex=rf"^{re.escape(API)}/(?P<resource>invoices|credit_notes)/"
                                 r"(?P<object_id>[A-Za-z0-9_]+)/lines(\?.*)?$").mock(side_effect=self._lines)
        self.mock.post(f"{RELAY}/connectors/stripe/adopt").mock(side_effect=self._adopt)
        self.mock.post(url__regex=rf"^{re.escape(RELAY)}/connectors/stripe/subscriptions/(?P<sub_id>sub_\w+)"
                                  r"/cancel-at-period-end$").mock(
            # Looked up per call, so a test can stand in for Stripe's answer.
            side_effect=lambda request, sub_id: self._cancel(request, sub_id))
        return self

    def __exit__(self, *exc):
        self._no_wait.stop()
        return self.mock.__exit__(*exc)


@pytest.fixture
def stripe_relay(signed_in_to_cloud, monkeypatch):
    """The relay at relay.test, its session signed in, answering for the connected account."""
    monkeypatch.setattr("celerp.gateway.state.relay_http_url", lambda: RELAY)
    monkeypatch.setattr("celerp.gateway.state.relay_session_headers", lambda: {"X-Session-Token": "test-session-token"})
    monkeypatch.setattr("celerp.services.payments.payments_enabled", lambda: True)
    with StripeRelay() as relay:
        yield relay


@pytest_asyncio.fixture
async def stripe_company(real_engine, real_client, connector_modules_running, stripe_relay):
    """A company whose business day runs at UTC+7, with the chart and posting accounts a new
    company gets (a migration-staged company starts without them), signed in to the API and
    the settings pages."""
    from celerp_accounting.routes import seed_chart_of_accounts_hook
    from migration_support import maker

    user = await owner(real_engine)
    cid = await company(real_engine, user, "Stripe Studio", "stripe-marker",
                        settings={"timezone": "Asia/Bangkok", "currency": "USD"})
    async with maker(real_engine)() as s:
        await seed_chart_of_accounts_hook(session=s, company_id=cid)
        await s.commit()
    tok = await token(real_engine, user, cid)
    stripe_relay.company_id = str(cid)
    async with ui_signed_in(tok) as ui:
        yield SimpleNamespace(cid=str(cid), tok=tok, ui=ui, api=real_client, relay=stripe_relay,
                              engine=real_engine, user=user,
                              headers={"Authorization": f"Bearer {tok}"})


async def turned_on(co, directions: dict | None = None) -> None:
    """Stripe sync is on for the company, importing from IMPORT_FROM, its first sync finished."""
    from celerp import connectors
    from celerp.connectors.base import ConnectorContext
    from celerp.connectors.ownership import ensure_store_bound

    await connected(co.cid, "stripe", directions or {"invoices": "inbound", "subscriptions": "inbound",
                                                     "payouts": "inbound"}, first_sync="completed",
                    orders_from=IMPORT_FROM)
    # A finished first sync bound the connection to the account it imported from.
    await ensure_store_bound(co.cid, connectors.get("stripe"),
                             ConnectorContext(company_id=co.cid, access_token="", store_handle=ACCOUNT))


async def sync(co, entity: str = "orders"):
    """A manual sync of ``entity`` from Stripe."""
    from celerp.connectors.stripe import StripeConnector
    from celerp.connectors.sync_runner import run_sync
    return await run_sync(StripeConnector(), co.cid, entity, purpose="manual_sync")


async def config_of(co):
    """The company's Stripe connection row, or None."""
    import sqlalchemy as sa
    from celerp.models.connector_config import ConnectorConfig
    from migration_support import maker
    async with maker(co.engine)() as s:
        return await s.scalar(sa.select(ConnectorConfig).where(
            ConnectorConfig.company_id == co.cid, ConnectorConfig.connector == "stripe"))


async def runs_earlier(co, delta) -> None:
    """Every sync run so far started ``delta`` earlier than it did."""
    import sqlalchemy as sa
    from celerp.models.sync_run import SyncRun
    from migration_support import maker
    async with maker(co.engine)() as s:
        await s.execute(sa.update(SyncRun).where(SyncRun.company_id == co.cid).values(
            started_at=SyncRun.started_at - delta))
        await s.commit()


def reason_text(entry: dict) -> str:
    """The reason a sync lists ``entry`` for, as an English reader reads it."""
    from ui.i18n import english, refusal_text

    with english():
        return refusal_text(entry["reason"])


def reasons(result) -> list[str]:
    return [reason_text(a) for a in (result.attention or [])]


def adopted_books(co, stripe_id: str) -> dict:
    """The books the relay was asked to record the payments of ``stripe_id`` on, as a refund
    of one of them carries them."""
    return next(a["context"] for a in co.relay.adopted if a["object_id"] == stripe_id)


async def doc_of(co, stripe_id: str) -> dict | None:
    """The imported document of a Stripe invoice or credit note, or None."""
    import sqlalchemy as sa
    from celerp.models.projections import Projection
    from migration_support import maker
    async with maker(co.engine)() as s:
        rows = (await s.execute(sa.select(Projection).where(
            Projection.company_id == uuid.UUID(co.cid), Projection.entity_type == "doc"))).scalars().all()
    found = [dict(r.state, entity_id=r.entity_id) for r in rows
             if stripe_id in ((r.state or {}).get("stripe_invoice_id"), (r.state or {}).get("stripe_credit_note_id"))]
    assert len(found) <= 1, found
    return found[0] if found else None


async def docs_of(co, doc_type: str) -> list[dict]:
    import sqlalchemy as sa
    from celerp.models.projections import Projection
    from migration_support import maker
    async with maker(co.engine)() as s:
        rows = (await s.execute(sa.select(Projection).where(
            Projection.company_id == uuid.UUID(co.cid), Projection.entity_type == "doc"))).scalars().all()
    return [dict(r.state, entity_id=r.entity_id) for r in rows if (r.state or {}).get("doc_type") == doc_type]


async def ledger_count(co, event_type: str, entity_id: str | None = None) -> int:
    from migration_support import count
    where = "company_id = :c AND event_type = :e" + (" AND entity_id = :i" if entity_id else "")
    return await count(co.engine, "ledger", where, c=co.cid, e=event_type,
                       **({"i": entity_id} if entity_id else {}))


async def agreement_of(co, sub_id: str) -> dict | None:
    """The agreement imported from a Stripe subscription, or None."""
    import sqlalchemy as sa
    from celerp.models.projections import Projection
    from migration_support import maker
    async with maker(co.engine)() as s:
        rows = (await s.execute(sa.select(Projection).where(
            Projection.company_id == uuid.UUID(co.cid), Projection.entity_type == "doc"))).scalars().all()
    found = [dict(r.state, entity_id=r.entity_id, version=r.version) for r in rows
             if (r.state or {}).get("stripe_subscription_id") == sub_id
             and str((r.state or {}).get("doc_type", "")).startswith("subscription")]
    assert len(found) <= 1, found
    return found[0] if found else None
