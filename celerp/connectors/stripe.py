# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""
Stripe connector.

Stripe sync uses the Stripe account already connected for card payments: the relay holds
that account's connection and answers read-only calls over its billing objects
(subscriptions, invoices, customers, credit notes, payouts and the balance) at the relay's
pinned Stripe API version. Celerp never holds a Stripe key.

Stripe lists page by ``has_more`` and ``starting_after``; ``created[gte]`` keeps a pull to
objects created on or after a moment.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

import celerp.connectors.upsert as _upsert
from celerp.accounting_roles import KeyedRefusal, Refused, catalog_refusal, refusal, refusal_detail
from celerp.connectors.base import (
    ConnectorBase,
    ConnectorCategory,
    ConnectorContext,
    EntityFlow,
    FirstSync,
    RemoteOrder,
    SyncEntity,
    SyncResult,
    follow_pages,
    store_holds_records,
)
from celerp.connectors.execution import stored_line
from celerp.connectors.http import RateLimitedClient
from celerp.modules.boundary import ModuleOff, needs_modules
from celerp.services.payments import CHECKOUT_PAUSED_CODES, CheckoutPaused, checkout_generation, CREATED_FIELD, STRIPE
from celerp.services.journal_accounts import CHART_MODULE
from celerp.services.money import CURRENCY

log = logging.getLogger(__name__)

_PAGE_SIZE = 100

# Longer than the relay's own timeout for Stripe, so the relay normally settles the
# outcome of a call before the desktop gives up on it.
_RELAY_TIMEOUT_S = 45.0

# How long one ask for a past Stripe balance reads before it answers; under the 20 s the
# settings page waits for it.
_BALANCE_READ_S = 12.0


# Events older than this may be gone from Stripe (it keeps them 30 days).
_EVENT_RETENTION = timedelta(days=29)
_EVENT_OVERLAP = timedelta(minutes=10)

# resource -> the change events whose objects its sync reads again (the relay's allowlist).
# invoice_payment.paid names the invoice it pays; credit notes are read with their invoice.
_EVENTS: dict[str, tuple[str, ...]] = {
    "invoices": ("invoice.finalized", "invoice.paid", "invoice.updated", "invoice.voided",
                 "invoice.marked_uncollectible", "invoice_payment.paid",
                 "credit_note.created", "credit_note.voided", "customer.updated"),
    "subscriptions": ("customer.subscription.updated", "customer.subscription.deleted"),
    "payouts": ("payout.created", "payout.paid", "payout.failed", "payout.canceled", "payout.updated"),
}
_RESOURCE_OF = {"invoice": "invoices", "credit_note": "credit_notes", "customer": "customers",
                "subscription": "subscriptions", "payout": "payouts"}

# The reasons a sync lists a record for are catalog keys, stored as keyed refusals
# (catalog_refusal) so the card reads each in its reader's language.
_GONE = "connectors.stripe_gone"
LIST_IN_PART = "connectors.stripe_list_in_part"
# The subscriptions module's name (billing.MODULE): core names it, never importing the module.
_SUBSCRIPTIONS = "celerp-subscriptions"
# The part of a Stripe balance that is already available.
_AVAILABLE = "available"
# The Stripe objects whose lines are paged.
_PAGED_KINDS = ("invoice", "credit_note")
# What a step lists with while the module it needs is off, by that module.
_MODULE_OFF = {_SUBSCRIPTIONS: "connectors.stripe_subscriptions_off",
               CHART_MODULE: "connectors.stripe_accounting_off"}
# The resource a listed Stripe object is read again from, by its id's prefix.
_RESOURCE_BY_PREFIX = {"in_": "invoices", "cn_": "credit_notes", "cus_": "customers", "sub_": "subscriptions",
                       "po_": "payouts"}
_UNCOLLECTIBLE = "connectors.stripe_uncollectible"
_PAID_OUTSIDE = "connectors.stripe_paid_outside"
_BALANCE_UNHELD = "connectors.stripe_balance_unheld"
_BALANCE_UNPOSTED = "connectors.stripe_balance_unposted"
_BALANCE_AFTER_MARK = "connectors.stripe_balance_posted_after_mark"
# A listed move's fee and the rest of its missing amount, each a line with its amount and
# what to do: record it, or (a fee a notice asked for) record it once, from the notice.
_BALANCE_FEE = "connectors.stripe_balance_fee_record"
_BALANCE_FEE_NOTICED = "connectors.stripe_balance_fee_noticed"
_BALANCE_REST = "connectors.stripe_balance_rest_record"
_BALANCE_THEN_MARK = "connectors.stripe_balance_then_mark"

# Holds Stripe reports with a net of 0: the reported balance does not move, so there is
# nothing to post or list (their release is a move and is listed).
_NO_BALANCE_EFFECT = frozenset({"payout_minimum_balance_hold", "payment_network_reserve_hold"})
# What a listed or refused balance move keeps of Stripe's record, so a retry needs no Stripe
# read (a balance transaction never changes once created).
_MOVE_FIELDS = ("id", "type", "amount", "net", "fee", CURRENCY, CREATED_FIELD, "source", "payment_intent")


def _move_entry(was: dict[str, Any], move: dict[str, Any], *, mark: dict | None = None,
                failed: dict | str | None = None, listed: tuple[int, str, int] | None = None,
                told: bool = False) -> dict[str, Any] | None:
    """The one builder of a balance move's attention entry, from the entry the last run listed
    it with (*was*, {} for none), the person's marks on it (*mark*, stripe_payouts.balance_marks:
    company data, so it is the same after a reconnect or a restore of the books) and this run's
    outcome. What the entry watches (recorded, the reconciled mark, the missing amount, what is
    left to record by hand and the signature a mark needs) changes only here:
    - *failed* (the reason it could not be judged): the watch stays as it was, so the next run
      judges it as if this run had not happened;
    - *listed* (missing, day, fee): the books miss *missing*; what the person's live marks
      recorded by hand becomes recorded and the entry shows unmarked, offering the Undo of the
      newest mark that counts while one does (marked). Of *missing*, *fee* is
      the move's fee: the reason then names the fee and the rest each with its amount and next
      step, the fee as a notice's to record from there when *told* (a notice asked for it
      first), and only the rest is left to record by hand here (to_record). The signature names
      both amounts, so a mark made on a listing that has changed since is refused;
    - neither (the books hold it): while a mark is live (its hand entry stays posted) the
      entry shows the newest live one reconciled, so a source posting after the mark is judged with what the
      person recorded, and holds what that mark's listing asked to be recorded (to_record), so the
      entry is the same whether or not an earlier run listed the move here; otherwise it drops
      off (None)."""
    from celerp.services.payments import signed_stripe_amount

    tid, kind = str(move["id"]), str(move["type"])
    mark = mark or {}
    if listed is not None:
        missing, day, fee = listed
        recorded, currency = int(mark.get("recorded") or 0), str(move[CURRENCY]).upper()
        to_record = missing - fee if fee and told and not recorded else missing

        was = {**was, "signature": f"{tid}:{missing}:{to_record}", "reconciled": False,
               "marked": mark.get("latest") is not None,
               "missing": missing, "recorded": recorded, "to_record": to_record,
               "label": f"{kind} {signed_stripe_amount(missing, currency)} {currency} {day}"}
    elif failed is None:
        latest = mark.get("latest")
        if latest is None:
            return None
        shown = latest["entry"]
        was = {**was, "signature": shown["signature"], "label": shown["label"], "missing": latest["missing"],
               "to_record": shown["to_record"],
               "recorded": int(mark["recorded"]) - int(latest["missing"]), "reconciled": True,
               "marked": True}
    if failed:
        reason = failed
    elif listed is not None and fee and not was.get("recorded"):
        reason = [catalog_refusal(_BALANCE_FEE_NOTICED if told else _BALANCE_FEE,
                                  amount=str(signed_stripe_amount(fee, currency)), currency=currency),
                  *([catalog_refusal(_BALANCE_REST, kind=kind, currency=currency,
                                     amount=str(signed_stripe_amount(missing - fee, currency)))]
                    if missing != fee else []),
                  catalog_refusal(_BALANCE_THEN_MARK)]
    else:
        reason = catalog_refusal(_BALANCE_AFTER_MARK if was.get("recorded") else _BALANCE_UNPOSTED, kind=kind)
    return {"label": tid, **was, "id": tid, "move": {k: move.get(k) for k in _MOVE_FIELDS}, "reason": reason}


def balance_move_skipped(move: dict[str, Any]) -> bool:
    """Whether a Stripe balance move does not change the reported balance, so the sync
    neither posts nor lists it."""
    kind = move.get("type")
    return kind in _NO_BALANCE_EFFECT


# The relay's refusals to adopt a payment that a person must act on, in plain words; any other
# refusal reads as the relay's own message. celerp_payment: Celerp recorded it already.
# adopted_for_another_destination: this installation imported it for another company or
# document; it stays there and moves only by allocating it in the books.
# Relay refusals a person reads, by code, each worded in their language: a payment record
# (adopt) or a Stripe subscription change (celerp_subscriptions.takeover) refused.
RELAY_REFUSED = {"adopted_elsewhere": "connectors.stripe_adopted_elsewhere",
                 "adopted_for_another_destination": "connectors.stripe_adopted_for_another_destination",
                 "payment_not_admitted": "connectors.stripe_not_admitted"}
# Refusals of a payment that pays no invoice which hold for good: another installation or
# another destination has it, or it pays a Stripe invoice. No Celerp action clears one, so the
# listing says so and offers the reconciled mark (it carries a signature); a marked payment is
# not asked for again until the mark is undone (sync_orders).
_HELD_FOR_GOOD = frozenset({"adopted_elsewhere", "adopted_for_another_destination", "pays_an_invoice"})
_NO_CELERP_ACTION = "connectors.stripe_no_celerp_action"
_ADOPT_DONE = frozenset({"celerp_payment"})
# Stripe invoice states that are a Celerp invoice (a draft is not one yet): each is listed
# and imports, and each has the payments Stripe holds for it recorded, so an uncollectible
# invoice keeps what the customer paid and only its unpaid rest is left to write off. This is
# the one set in the app and the authority; Celerp Connect records payments for the same
# states, so a change here is made there in the same release.
ISSUED_INVOICE_STATES = frozenset({"open", "paid", "uncollectible"})
_RELISTED = "connectors.stripe_relisted"
_RELISTED_ALL = "connectors.stripe_relisted_all"
_NOT_RECORDED = "connectors.stripe_not_recorded"
# A payment that has succeeded but that Stripe has not settled yet: the relay refuses to
# record it (settlement_pending) until Stripe makes its balance transaction, so it is never
# dated by another clock.
_SETTLEMENT_PENDING = "connectors.stripe_settlement_pending"
_ADOPT_REFUSED = {**RELAY_REFUSED, "settlement_pending": _SETTLEMENT_PENDING}

# How the next run knows a carried attention entry is still true, by the reason it was listed
# with (_kind): _still_true judges each before Stripe is asked about any of them.
# - SETTLED: on an invoice, it asks a person to settle it in Celerp (record its payment, write
#   it off, apply a credit memo, allocate a payment imported elsewhere), so it drops once the
#   Celerp invoice needs nothing more, with no Stripe read;
# - BOOKS: a balance move, judged again from what the books hold (_balance_moves);
# - RETRIED: asked for again on the next run (an object read from Stripe again and retried, a
#   payment that pays no invoice adopted again), as Stripe, the relay, the books or a module
#   must change first; a reason of the books or of an import refused (refusal_detail), one no
#   rule names, and a SETTLED reason on anything but an invoice are retried too;
# - RUN: the run's line about itself, never carried.
_SETTLED, _BOOKS, _RETRIED, _RUN = "settled", "books", "retried", "run"
_LIVENESS = {
    **dict.fromkeys((_PAID_OUTSIDE, _UNCOLLECTIBLE, _BALANCE_UNHELD, _NOT_RECORDED,
                     *RELAY_REFUSED.values()), _SETTLED),
    **dict.fromkeys((_BALANCE_UNPOSTED, _BALANCE_AFTER_MARK, _BALANCE_FEE, _BALANCE_FEE_NOTICED,
                     _BALANCE_REST, _BALANCE_THEN_MARK), _BOOKS),
    **dict.fromkeys((_GONE, *_MODULE_OFF.values()), _RETRIED),
    _SETTLEMENT_PENDING: _RETRIED,
    **dict.fromkeys((_RELISTED, _RELISTED_ALL), _RUN),
}


def _kind(entry: dict[str, Any]) -> str:
    """The liveness rule of an attention entry (_LIVENESS), by its reason's catalog key (the
    first line of a reason of several) and the object it names: only an invoice can be settled
    in Celerp, so anything else is retried, as is a reason no rule names."""
    reason = entry.get("reason")
    first = reason[0] if isinstance(reason, list) and reason else reason
    kind = _LIVENESS.get(first.get("message_key") if isinstance(first, dict) else None, _RETRIED)
    return _RETRIED if kind == _SETTLED and not str(entry.get("id") or "").startswith("in_") else kind


def _event_object(event: dict[str, Any]) -> tuple[str, str] | None:
    """(resource, id) of the object an event asks to read again, or None."""
    obj = (event.get("data") or {}).get("object") or {}
    kind, object_id = obj.get("object"), obj.get("id")
    if kind == "invoice_payment":
        kind, object_id = "invoice", obj.get("invoice")
    resource = _RESOURCE_OF.get(kind)
    return (resource, object_id) if resource and isinstance(object_id, str) else None


def _watermark(since: datetime | None) -> datetime | None:
    """Where a pull starts reading Stripe's events from, or None when it lists everything
    again: there is no watermark, or Stripe may no longer keep the events since it."""
    if since is None:
        return None
    if since < datetime.now(timezone.utc) - _EVENT_RETENTION:
        return None
    # Clock skew between Stripe and this machine: re-reads are keyed, so reading a few
    # minutes twice changes nothing.
    return since - _EVENT_OVERLAP


# The objects the relay lists as payments that pay no invoice.
_PAYMENTS = frozenset({"payment_intent", "charge"})
# The ids of those objects as Stripe prefixes them (a payment intent; a charge, ch_ or py_).
_PAYMENT_IDS = ("pi_", "ch_", "py_")


def _imports_from(obj: dict[str, Any], orders_from: datetime | None) -> bool:
    """The import boundary: whether an object is one Stripe sync brings in, created on or after
    import-from as the lists read them. A payment counts from when it settled (``settled``, as
    the relay's listing names it), against the instant the opening figure is read at
    (_paid_from): one settled before is in the opening figure already, and one that names no
    settlement is never taken.
    A customer change follows the contact imported for it, so it is never bounded by date."""
    if obj.get("object") == "customer" or orders_from is None:
        return True
    at = obj.get("settled") if obj.get("object") in _PAYMENTS else obj.get(CREATED_FIELD)
    return at is not None and int(at) >= orders_from.timestamp()


async def _paid_from(company_id: str, orders_from: datetime | None) -> datetime | None:
    """The instant from which a settled payment that pays no invoice is recorded: the import
    start, or the end of the opening balance date when that is later (first_sync.settled_from),
    the instant the opening figure holds Stripe's balance at."""
    from celerp.connectors.first_sync import settled_from
    from celerp.db import get_session_ctx

    async with get_session_ctx() as session:
        return await settled_from(session, company_id, orders_from)


# The relay refusals (adopt, the subscription write) that mean the installation's payments are paused for a restore.
def _failed(result: SyncResult, exc: httpx.HTTPError | CheckoutPaused) -> SyncResult:
    """A relay or Stripe failure, or payments paused for a System Recovery restore, fails
    the run. It produced no attention list (None), so the last run's list stands and is
    retried by the next run."""
    result.errors = [stored_line(KeyedRefusal("connectors.stripe_paused"), STRIPE)
                     if isinstance(exc, CheckoutPaused) else f"Stripe API error: {exc}"]
    result.attention = None
    return result


def _object_missing(resp: httpx.Response) -> bool:
    """The relay's answer for an object Stripe does not have (not a relay with no account)."""
    return _detail(resp).get("code") == "object_missing"


def _relay(path: str) -> str:
    from celerp.gateway.state import relay_http_url
    return f"{relay_http_url()}/connectors/stripe/{path}"


def _api_base() -> str:
    return _relay("api")


def _body(resp: httpx.Response) -> dict[str, Any]:
    """A relay answer's JSON object; {} for any other body (not JSON, or a list)."""
    try:
        body = resp.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _needs_attention(obj: dict[str, Any], label: str, exc: Exception, result: SyncResult) -> bool:
    """List the Stripe object *obj* that *exc* refused, for a person to resolve (True), with the
    document the person resolves it on when the import kept one (StripeListed.entity_id)."""
    log.warning("stripe.sync_orders %s %s needs attention: %s", obj.get("object"), obj["id"], exc)
    entry = {"id": str(obj["id"]), "label": label, "reason": refusal_detail(exc)}
    if entity_id := getattr(exc, "entity_id", None):
        entry["entity_id"] = entity_id
    result.attention.append(entry)
    return True


def _detail(resp: httpx.Response) -> dict[str, Any]:
    """The one reader of a relay refusal's detail (its code and message); {} when the answer
    carries none."""
    detail = _body(resp).get("detail")
    return detail if isinstance(detail, dict) else {}


# Names the Stripe account a relay call was admitted for; the relay refuses the call before
# asking Stripe (409 account_changed) while another account is connected.
ACCOUNT_HEADER = "X-Celerp-Stripe-Account"


def _headers(account: str | None = None) -> dict[str, str]:
    """The headers of a relay call made for ``account``, by default the account the running
    connector execution admitted (its context's store_handle)."""
    from celerp.gateway.state import relay_session_headers
    return {**relay_session_headers(), "Accept": "application/json", ACCOUNT_HEADER: account or _admitted()}


def _admitted() -> str:
    from celerp.connectors.execution import current

    ex = current()
    if ex is None or ex.ctx is None or not ex.ctx.store_handle:
        raise RuntimeError("a Stripe call outside a connector execution must name its account")
    return ex.ctx.store_handle


async def bound_account(company_id) -> str | None:
    """The Stripe account a call for the company is made on: inside the company's connector
    execution the account it admitted (its context's store_handle, checked against the binding
    when it was admitted; no second database connection is opened while it holds one), else the
    account the company's connection is bound to (ownership.bound_store). None before one is bound."""
    from celerp.connectors.execution import current
    from celerp.connectors.ownership import bound_store
    from celerp.db import get_session_ctx

    ex = current()
    if ex is not None and ex.ctx is not None and ex.ctx.store_handle and str(ex.ctx.company_id) == str(company_id):
        return ex.ctx.store_handle
    async with get_session_ctx() as session:
        return await bound_store(session, company_id, STRIPE)


async def set_cancel_at_period_end(sub_id: str, *, account: str, company_id: str, cancel: bool, request_key: str,
                                   preview: bool, generation: int,
                                   since: int | None = None, expected: dict | None = None) -> httpx.Response:
    """The relay's answer to setting whether a Stripe subscription ends at its current period
    end, the one write Celerp makes in Stripe (a person taking billing over, or handing it
    back, from the agreement page); a preview reads the same and writes nothing. Stripe applies
    a repeated ``request_key`` once. A preview with ``since`` (epoch seconds, when the move began) also answers who changed
    the subscription since, as Stripe's events name it: ``made_by_key`` when the write of
    ``cancel`` under ``request_key`` changed it, ``changed_by_other`` when any other request
    changed when it ends; a write with ``since`` answers the same for its own write. A write carries the cancellation
    Stripe held when it was ``expected`` (cancel_at_period_end, cancel_at and current_period_end as the relay's
    answer named them), which the relay compares with Stripe's just before writing: another refuses the write
    before Stripe is asked (cancellation_changed). It carries the company and the installation's payment ``generation``
    (checkout_generation), admitted as every payment is, and is asked of ``account`` only."""
    async with RateLimitedClient(timeout=_RELAY_TIMEOUT_S) as client:
        return await client.post(_relay(f"subscriptions/{sub_id}/cancel-at-period-end"), headers=_headers(account),
                                 json={"cancel": cancel, "request_key": request_key, "preview": preview,
                                       "company_id": company_id, "generation": generation, "since": since,
                                       **({"expected": expected} if expected is not None else {})})


class BalanceReadUnfinished(Exception):
    """Stripe's balance history back to the instant asked about is longer than one ask can
    read in time. ``read`` movements are read so far; the read is kept and the next ask for
    the same instant carries on from it."""

    def __init__(self, read: int):
        super().__init__(read)
        self.read = read


@dataclass
class _BalanceRead:
    """One read of Stripe's balance history back to an instant: the balance as read with the
    newest page of movements (_balance_with_page), the net per currency of every movement read
    from that page back, that page (id, currency, net per movement), the query for the next
    page (None once read back to the instant) and how many movements are read."""
    balance: dict[str, int]
    net: dict[str, int]
    head: list[tuple[str, str, int]]
    query: dict[str, Any] | None
    read: int = 0


_BALANCE_READS: dict[tuple[str, int], _BalanceRead] = {}
_BALANCE_LOCK = asyncio.Lock()


def _move_mark(move: dict[str, Any]) -> tuple[str, str, int]:
    return str(move["id"]), str(move[CURRENCY]).upper(), int(move["net"])


def _total(marks: list[tuple[str, str, int]], start: dict[str, int] | None = None) -> dict[str, int]:
    """``start`` per currency plus the amount of each (id, currency, amount)."""
    total = dict(start or {})
    for _id, currency, amount in marks:
        total[currency] = total.get(currency, 0) + amount
    return total


def _less(held: dict[str, int], net: dict[str, int]) -> dict[str, int]:
    return {c: held.get(c, 0) - net.get(c, 0) for c in {**held, **net}}


def _newer_than(head: list[tuple[str, str, int]], page: list[tuple[str, str, int]]) -> list | None:
    """The movements on ``page`` (newest first) made after the read whose newest page was
    ``head``, or None when ``page`` does not carry on into ``head`` (another account, or more
    new movements than a page holds)."""
    if head[0] not in page:
        return None
    start = page.index(head[0])
    rest = page[start:]
    return page[:start] if rest == head[:len(rest)] else None


async def balance_at(instant: datetime, account: str) -> dict[str, int]:
    """What the Stripe balance held at ``instant``, per currency (upper case) in Stripe's minor
    units: the balance now (available plus pending) less the net of every balance movement
    made since. Each ask reads for at most _BALANCE_READ_S; a history longer than that raises
    BalanceReadUnfinished and the next ask carries on where it stopped. A finished read is
    kept per account, so a later ask reads only the movements made since it. Only ``account`` is
    read (the relay refuses while another is connected). Raises httpx.HTTPError when
    the relay or Stripe cannot say (the read so far is dropped)."""
    key = (account, int(instant.timestamp()))
    try:
        async with asyncio.timeout(_BALANCE_READ_S), _BALANCE_LOCK:
            return await _read_balance_at(key)
    except TimeoutError:
        state = _BALANCE_READS.get(key)
        raise BalanceReadUnfinished(state.read if state is not None else 0) from None
    except httpx.HTTPError:
        _BALANCE_READS.pop(key, None)
        raise


async def _balance_with_page(client, first: dict[str, Any], account: str) -> tuple[dict[str, int], dict[str, Any]]:
    """The balance now (available plus pending, per currency) and the newest page of movements
    it holds, read as one: the page is read before and after the balance, and only when both
    carry the same newest movement does the balance hold exactly that page and what came
    before it. A movement made between the reads asks for all three again."""
    async def page() -> dict[str, Any]:
        resp = await client.get(f"{_api_base()}/balance_transactions", headers=_headers(account), params=first)
        resp.raise_for_status()
        return resp.json()

    def newest(listing: dict[str, Any]) -> list[str]:
        return [str(m["id"]) for m in (listing.get("data") or [])[:1]]

    before = await page()
    while True:
        resp = await client.get(f"{_api_base()}/balance", headers=_headers(account))
        resp.raise_for_status()
        balance = resp.json()
        after = await page()
        if newest(after) == newest(before):
            return _total([("", str(p[CURRENCY]).upper(), int(p["amount"]))
                           for p in (*(balance.get(_AVAILABLE) or ()), *(balance.get("pending") or ()))]), after
        before = after


async def _read_balance_at(key: tuple[str, int]) -> dict[str, int]:
    state = _BALANCE_READS.get(key)
    async with RateLimitedClient(timeout=_RELAY_TIMEOUT_S, require_execution=True) as client:
        if state is None or state.query is None:
            first = {"limit": _PAGE_SIZE, "created[gte]": key[1]}
            now, page = await _balance_with_page(client, first, key[0])
            marks = [_move_mark(m) for m in page.get("data") or []]
            if state is not None:
                newer = _newer_than(state.head, marks)
                if newer is not None:
                    return _less(now, _total(newer, state.net))
            state = _BalanceRead(balance=now, net=_total(marks), head=marks, query=_next_query(first, page),
                                 read=len(marks))
            _BALANCE_READS[key] = state
        while state.query is not None:
            resp = await client.get(f"{_api_base()}/balance_transactions", headers=_headers(key[0]), params=state.query)
            resp.raise_for_status()
            page = resp.json()
            marks = [_move_mark(m) for m in page.get("data") or []]
            # One page is taken whole, so a read stopped between pages carries on cleanly.
            state.net = _total(marks, state.net)
            state.read += len(marks)
            state.query = _next_query(state.query, page)
    if not state.head:
        _BALANCE_READS.pop(key, None)  # nothing moved since the instant: nothing worth keeping
    return _less(state.balance, state.net)


def _next_query(query: dict[str, Any], page: dict[str, Any]) -> dict[str, Any] | None:
    """The query for the Stripe list page after ``page``, or None when it was the last. A
    relay listing that names its own ``next_cursor`` is followed by it, and one of its pages
    may be empty while more follow. A page that says more follow but names nothing to
    follow from is refused (connectors.stripe_list_in_part): a list is read to its last
    page or not used at all, never taken as complete after its first."""
    data = page.get("data") or []
    if not page.get("has_more"):
        return None
    if "next_cursor" in page:
        return {**query, "cursor": page["next_cursor"]}
    if data:
        return {**query, "starting_after": data[-1]["id"]}
    raise Refused(LIST_IN_PART)


# The Stripe id each kind of document a Stripe sync imports carries, and the Stripe list
# it is read from, in the order a document is proven by: an invoice also names its
# subscription, a subscription agreement and a credit note name only their own object.
_PROOF_IDS = (("stripe_invoice_id", "invoices"), ("stripe_credit_note_id", "credit_notes"),
              ("stripe_subscription_id", "subscriptions"))


def _stripe_object(record: dict) -> tuple[str, str] | None:
    """The Stripe list and id of the object an imported document came from, or None for a
    record no Stripe object stands behind."""
    return next(((resource, str(record[field])) for field, resource in _PROOF_IDS if record.get(field)), None)


class StripeConnector(ConnectorBase):
    name = STRIPE
    display_name = "Stripe"
    imported_doc_marker = "stripe_invoice_id"
    reviewed_first_sync = True
    entity_flows = {
        "subscriptions": EntityFlow(inbound=("subscriptions",)),
        "invoices": EntityFlow(inbound=("orders",)),
        "payouts": EntityFlow(inbound=("journals",)),
    }
    category = ConnectorCategory.ACCOUNTING
    conflict_strategy = {
        SyncEntity.SUBSCRIPTIONS: "platform",
        SyncEntity.ORDERS: "platform",
        SyncEntity.JOURNALS: "platform",
    }

    async def same_store(self, ctx: ConnectorContext, records: list[dict]) -> bool:
        """Stripe ids are unique across all accounts, so a sampled record counts when the
        account still has the Stripe object it was imported from (_stripe_object), asked of the
        account being proven (``ctx``)."""
        async with RateLimitedClient(timeout=_RELAY_TIMEOUT_S, require_execution=True) as client:
            matches = [(found := _stripe_object(r)) is not None
                       and await self._get(client, *found, account=ctx.store_handle) is not None
                       for r in records]
        return store_holds_records(matches)

    # -- Internal helpers ------------------------------------------------------

    async def _list(self, resource: str, since: datetime | None = None,
                    params: dict[str, Any] | None = None, account: str | None = None) -> list[dict[str, Any]]:
        """Every object of a Stripe list created on or after ``since``, page by page
        (_next_query), each page asked of ``account`` (_headers)."""
        query: dict[str, Any] = {"limit": _PAGE_SIZE, **(params or {})}
        if since is not None:
            query["created[gte]"] = int(since.timestamp())
        async with RateLimitedClient(timeout=_RELAY_TIMEOUT_S, require_execution=True) as client:
            async def ask(q: dict[str, Any]) -> tuple[list, dict[str, Any] | None]:
                resp = await client.get(f"{_api_base()}/{resource}", headers=_headers(account), params=q)
                resp.raise_for_status()
                page = resp.json()
                return page.get("data") or [], _next_query(q, page)
            return await follow_pages(ask, query)

    async def _get(self, client: RateLimitedClient, resource: str, object_id: str,
                   account: str | None = None) -> dict[str, Any] | None:
        """One Stripe object's current state on ``account`` (_headers), or None when Stripe no
        longer has it."""
        resp = await client.get(f"{_api_base()}/{resource}/{object_id}", headers=_headers(account))
        if resp.status_code == 404 and _object_missing(resp):
            return None
        resp.raise_for_status()
        return resp.json()

    async def _changed(self, resource: str, since: datetime, result: SyncResult) -> list[dict[str, Any]]:
        """The current state of every object a change event since ``since`` names, each read
        once; an object Stripe no longer has is listed for a person instead."""
        refs: dict[tuple[str, str], None] = {}
        for ev in await self._list("events", since, {"types[]": list(_EVENTS[resource])}):
            ref = _event_object(ev)
            if ref is not None:
                refs[ref] = None
        objects: list[dict[str, Any]] = []
        async with RateLimitedClient(timeout=_RELAY_TIMEOUT_S, require_execution=True) as client:
            for kind, object_id in refs:
                obj = await self._get(client, kind, object_id)
                if obj is None:
                    result.attention.append({"id": object_id, "label": object_id, "reason": catalog_refusal(_GONE)})
                else:
                    objects.append(obj)
        return objects

    async def _pull(self, entity: SyncEntity, resource: str, since: datetime | None,
                    orders_from: datetime | None) -> tuple[SyncResult, list[dict[str, Any]]]:
        """What changed in one Stripe resource since the watermark ``since``: objects created
        since then from the resource's list and changes to older ones from Stripe's event list,
        each inside the import boundary (_imports_from).
        Stripe keeps events for 30 days, so with no watermark, or one too old for the events
        to cover, every object created since ``orders_from`` is read again. A relay or Stripe
        failure fails the run, which keeps the watermark. Returns the run's result and the
        objects read (each Stripe object at most once, its latest read)."""
        result = SyncResult(entity=entity, attention=[])
        start = _watermark(since)
        try:
            if start is None:
                objects = await self._list(resource, orders_from)
                if since is not None:
                    result.attention.append({"id": "relisted", "label": resource, "reason": (
                        catalog_refusal(_RELISTED, date=orders_from.date()) if orders_from
                        else catalog_refusal(_RELISTED_ALL))})
            else:
                # Listed since the watermark or changed since it, each is inside the import boundary.
                objects = [o for o in await self._list(resource, start) + await self._changed(resource, start, result)
                           if _imports_from(o, orders_from)]
        except httpx.HTTPError as exc:
            return _failed(result, exc), []
        return result, list({o["id"]: o for o in objects}.values())

    async def _adopt(self, company_id: str, object_id: str, label: str,
                     entity_id: str | None, books: dict, result: SyncResult, kept: dict | None = None) -> None:
        """Ask the relay to record the payments Stripe holds for one invoice (or one payment
        that pays no invoice); the relay delivers them as it delivers every card payment.
        It carries the installation's payment generation, as every new payment does. A
        refusal a person must act on is listed, with what ``kept`` holds for the next run to ask
        again (_adopt_unlinked); a relay or Stripe failure raises, and so does
        CheckoutPaused while a System Recovery restore is unconfirmed (never listed)."""
        generation = await checkout_generation()
        async with RateLimitedClient(timeout=_RELAY_TIMEOUT_S, require_execution=True) as client:
            resp = await client.post(_relay("adopt"), headers=_headers(), json={
                "object_id": object_id, "company_id": company_id, "entity_id": entity_id,
                "generation": generation, "context": books})
        if resp.status_code == 409:
            detail = _detail(resp)
            code = detail.get("code")
            if code in CHECKOUT_PAUSED_CODES:
                raise CheckoutPaused
            if code not in _ADOPT_DONE:
                reason = (catalog_refusal(_ADOPT_REFUSED[code]) if code in _ADOPT_REFUSED
                          else refusal(_NOT_RECORDED, detail["message"], code=code) if detail.get("message")
                          else catalog_refusal(_NOT_RECORDED, code=code))
                held = code in _HELD_FOR_GOOD and not object_id.startswith("in_")
                result.attention.append({**(kept or {}), "id": object_id, "label": label, **(
                    {"signature": object_id, "reason": [reason, catalog_refusal(_NO_CELERP_ACTION)]}
                    if held else {"reason": reason})})
            return
        resp.raise_for_status()
        if resp.json().get("status") == "paid_outside_stripe":
            result.attention.append({**(kept or {}), "id": object_id, "label": label,
                                     "reason": catalog_refusal(_PAID_OUTSIDE)})

    # -- Syncs -----------------------------------------------------------------

    async def sync_products(self, ctx: ConnectorContext, since: datetime | None = None) -> SyncResult:
        raise NotImplementedError("stripe does not sync products")

    async def _reread(self, client: RateLimitedClient, attention: list[dict] | None, prefixes: tuple[str, ...],
                      seen: set, result: SyncResult) -> list[dict[str, Any]]:
        """The current state of each object the last run listed (ids starting with ``prefixes``)
        that this run has not read: it is retried, so it drops off once it imports. One Stripe
        no longer has stays listed as gone."""
        objects = []
        for entry in attention or []:
            object_id = str(entry.get("id") or "")
            if not object_id.startswith(prefixes) or object_id in seen:
                continue
            seen.add(object_id)
            obj = await self._get(client, _RESOURCE_BY_PREFIX[next(p for p in prefixes if object_id.startswith(p))],
                                  object_id)
            if obj is None:
                result.attention.append({**entry, "reason": catalog_refusal(_GONE)})
            else:
                objects.append(obj)
        return objects

    @needs_modules("celerp-docs")
    async def _still_true(self, ctx: ConnectorContext, entries: list[dict] | None) -> list[dict]:
        """The attention entries still true by their kind's rule (_LIVENESS), judged from Celerp
        alone: one asking a person to settle an invoice drops once its Celerp invoice needs
        nothing more."""
        entries = list(entries or [])
        asks = [str(e["id"]) for e in entries if _kind(e) == _SETTLED]
        settled = await _upsert.stripe_invoices_settled(ctx.company_id, asks) if asks else set()
        return [e for e in entries if not (_kind(e) == _SETTLED and e.get("id") in settled)]

    @staticmethod
    def _carried(result: SyncResult, attention: list[dict] | None, seen: set) -> None:
        """What this run did not read again stays listed, as it was (a refused payment); the
        run's own lines are its own (_RUN)."""
        listed = seen | {e.get("id") for e in result.attention}
        result.attention += [e for e in attention or [] if e.get("id") not in listed and _kind(e) != _RUN]

    async def _sync_each(self, entity: SyncEntity, resource: str, prefix: str, since: datetime | None,
                         orders_from: datetime | None, attention: list[dict] | None, step, off: str) -> SyncResult:
        """Pull one Stripe resource and hand each object to ``step``, which answers (outcome,
        notice): a notice is a line a person should read. One that cannot be imported is
        listed with its reason and retried on the next run; with the module ``step`` needs off
        each is listed with the refusal _MODULE_OFF names for ``off`` until it is on. A Stripe
        failure fails the run."""
        result, objects = await self._pull(entity, resource, since, orders_from)
        if not result.ok:
            return result
        seen = {o["id"] for o in objects} | {e["id"] for e in result.attention}
        try:
            async with RateLimitedClient(timeout=_RELAY_TIMEOUT_S, require_execution=True) as client:
                objects += await self._reread(client, attention, (prefix,), seen, result)
        except httpx.HTTPError as exc:
            return _failed(result, exc)
        await self._apply(result, objects, step, off, resource)
        self._carried(result, attention, seen)
        return result

    @staticmethod
    async def _apply(result: SyncResult, objects: list[dict[str, Any]], step, off: str, resource: str,
                     entry=lambda obj, reason: {"id": str(obj["id"]), "label": str(obj["id"]),
                                                "reason": reason}) -> None:
        """Hand each object to ``step``, which answers (outcome, notice): a notice is a line a
        person should read. One that cannot be imported is listed with its reason, as ``entry``
        builds it, and retried on the next run; with the module ``step`` needs off each is
        listed with the refusal _MODULE_OFF names for ``off`` until it is on."""
        for obj in {o["id"]: o for o in objects}.values():
            try:
                outcome, notice = await step(obj)
            except ModuleOff:
                result.skipped += 1
                result.attention.append(entry(obj, catalog_refusal(_MODULE_OFF[off])))
                continue
            except Exception as exc:
                log.warning("stripe.sync %s %s needs attention: %s", resource, obj["id"], exc)
                result.attention.append(entry(obj, refusal_detail(exc)))
                continue
            result.record(outcome)
            if notice:
                result.attention.append(entry(obj, notice))

    async def sync_subscriptions(self, ctx: ConnectorContext, since: datetime | None = None,
                                 orders_from: datetime | None = None,
                                 attention: list[dict] | None = None) -> SyncResult:
        """Pull Stripe subscriptions -> Celerp agreements Stripe bills
        (``upsert_agreement_from_stripe``), each placing the invoices imported for it, with
        Subscriptions on (_sync_each); then every change of who bills left moving is settled
        from Stripe, listed in this run or not (settle_moving_agreements). One a refusal keeps
        moving (books locked over its write) fails the run with that refusal listed on its
        subscription, so the person sees why and its way out; the next run asks again."""
        result = await self._sync_each(SyncEntity.SUBSCRIPTIONS, "subscriptions", "sub_", since, orders_from,
                                       attention, lambda sub: self._agreement(ctx, sub), _SUBSCRIPTIONS)
        if result.ok:
            try:
                refused = await self._settle_moving(ctx)
            except ModuleOff:
                refused = {}  # Subscriptions off bills nothing; its next sync with it on settles them.
            for sub_id, exc in refused.items():
                result.attention.append({"id": sub_id, "label": sub_id, "reason": refusal_detail(exc)})
            result.errors = [stored_line(exc, self.name, sub_id) for sub_id, exc in refused.items()] or None
        return result

    @needs_modules("celerp-docs", _SUBSCRIPTIONS)
    async def _settle_moving(self, ctx: ConnectorContext) -> dict[str, Exception]:
        return await _upsert.settle_moving_agreements(ctx.company_id)

    @needs_modules("celerp-docs", _SUBSCRIPTIONS)
    async def _agreement(self, ctx: ConnectorContext, sub: dict[str, Any]) -> tuple[str, str | None]:
        return await _upsert.upsert_agreement_from_stripe(ctx.company_id, sub)

    @needs_modules("celerp-docs", _SUBSCRIPTIONS)
    async def _placed_invoice(self, ctx: ConnectorContext, obj: dict[str, Any], first_sync: FirstSync | None) -> str:
        return await _upsert.upsert_invoice_from_stripe(ctx.company_id, obj, first_sync,
                                                        place=_upsert.place_stripe_invoice)

    @needs_modules("celerp-docs")
    async def _invoice(self, ctx: ConnectorContext, obj: dict[str, Any], first_sync: FirstSync | None) -> str:
        """One Stripe invoice, placed on its subscription's agreement while Subscriptions is on,
        else imported plain (placed once the module is on and its subscriptions sync)."""
        try:
            return await self._placed_invoice(ctx, obj, first_sync)
        except ModuleOff:
            return await _upsert.upsert_invoice_from_stripe(ctx.company_id, obj, first_sync)

    @needs_modules("celerp-docs")
    async def sync_orders(self, ctx: ConnectorContext, since: datetime | None = None,
                    orders_from: datetime | None = None, attention: list[dict] | None = None,
                    first_sync: FirstSync | None = None) -> SyncResult:
        """Pull Stripe invoices -> Celerp invoices, with their credit notes, customers and
        payments. Each finalized invoice imports under its own number (``upsert_invoice_from_stripe``),
        each issued credit note on the invoice it credits, and a change to a customer follows
        the contact imported for it. One a person must resolve is listed with its reason, and
        the run still succeeds; an invoice or credit note carried on the list is read again
        and retried, so it drops off once it imports. Then the relay is asked to record the
        payments Stripe holds for each imported invoice not yet on it, and every payment that
        pays no invoice, which land among the unmatched (one the books refused is tried again,
        _adopt_unlinked, unless a person marked it reconciled). A relay or Stripe failure fails
        the run and keeps the watermark."""
        result, objects = await self._pull(SyncEntity.ORDERS, "invoices", since, orders_from)
        if not result.ok:
            return result
        attention = await self._still_true(ctx, attention)
        start = _watermark(since)
        try:
            if start is None:
                objects += await self._list("credit_notes", orders_from)
            seen = {o["id"] for o in objects} | {e["id"] for e in result.attention}
            async with RateLimitedClient(timeout=_RELAY_TIMEOUT_S, require_execution=True) as client:
                objects += await self._reread(client, attention, ("in_", "cn_", "cus_"), seen, result)
            kinds = {"customer": 0, "invoice": 1, "credit_note": 2}
            ordered = sorted({o["id"]: o for o in objects}.values(),
                             key=lambda o: kinds.get(o.get("object"), len(kinds)))
            for obj in ordered:
                await self._import(ctx, obj, first_sync, result)
            for obj in ordered:
                if obj.get("object") == "invoice" and (obj.get("starting_balance") or 0) < 0:
                    await self._settle_credit(ctx, obj, result)
            paid_from = await _paid_from(ctx.company_id, orders_from)
            # A payment a person marked reconciled is not asked for again while the mark stands
            # (company data, the same after a reconnect or a restore of the books): it stays
            # listed as marked, so its Undo is at hand (_marked_payments).
            marked, attention = await self._marked_payments(ctx, attention, result)
            # The relay lists a payment from when it settled (its balance transaction), whenever
            # it was made or reported succeeded, so the listing from the watermark names each once.
            for payment in await self._list("unlinked_payments", start or orders_from):
                if payment["id"] in marked:
                    continue
                seen.add(payment["id"])
                await self._adopt_unlinked(ctx, payment, paid_from, result)
            for entry in attention or []:
                if (entry.get("object") in _PAYMENTS and _kind(entry) == _RETRIED
                        and entry.get("id") not in seen | marked):
                    seen.add(entry["id"])
                    await self._adopt_unlinked(ctx, entry, paid_from, result)
        except (httpx.HTTPError, CheckoutPaused) as exc:
            return _failed(result, exc)
        self._carried(result, attention, seen)
        result.attention = await self._still_true(ctx, result.attention)
        return result

    @staticmethod
    async def _marked_payments(ctx: ConnectorContext, attention: list[dict] | None,
                               result: SyncResult) -> tuple[set[str], list[dict]]:
        """The Stripe payments a person marked reconciled (reconciled_marks), each listed as
        marked (the entry the last run carried when it shows the mark, else the entry the person
        marked), and *attention* with a carried mark the books no longer hold shown unmarked, as
        its Undo would (a restore of a backup from before the mark)."""
        marks = {rid: m for rid, m in (await _upsert.latest_reconciled_marks(ctx.company_id, STRIPE)).items()
                 if rid.startswith(_PAYMENT_IDS)}
        was = {e.get("id"): e for e in attention or [] if e.get("object") in _PAYMENTS and e.get("reconciled")}
        for rid, mark in marks.items():
            result.attention.append(was.get(rid) or {**mark["entry"], "reconciled": True})
        return set(marks), [{**e, "reconciled": False} if e.get("id") in was and e.get("id") not in marks else e
                            for e in attention or []]

    @needs_modules("celerp-docs")
    async def _settle_credit(self, ctx: ConnectorContext, obj: dict[str, Any], result: SyncResult) -> None:
        """Settle what a Stripe invoice took from the customer's credit balance from the credit
        notes that hold it, once every credit note of the run is in; what no credit note in
        Celerp holds is listed, and the listed invoice is settled again on the next run."""
        object_id = str(obj["id"])
        try:
            short = await _upsert.settle_stripe_customer_credit(ctx.company_id, object_id)
        except Exception as exc:
            log.warning("stripe.sync_orders invoice %s needs attention: %s", object_id, exc)
            result.attention.append({"id": object_id, "label": str(obj.get("number") or object_id),
                                     "reason": refusal_detail(exc)})
            return
        if short > 0 and not any(e.get("id") == object_id for e in result.attention):
            result.attention.append({"id": object_id, "label": str(obj.get("number") or object_id),
                                     "reason": catalog_refusal(_BALANCE_UNHELD)})

    @needs_modules("celerp-docs")
    async def _adopt_unlinked(self, ctx: ConnectorContext, payment: dict[str, Any],
                              paid_from: datetime | None, result: SyncResult) -> None:
        """Ask the relay to record a Stripe payment that pays no invoice, kept among the
        unmatched in its own currency, when it settled from ``paid_from`` on (_paid_from,
        _imports_from). One the company's books or the relay refuse is listed with its
        currency and settlement, so each later run asks for it again until it is recorded:
        Stripe lists it once, in the run its watermark covers."""
        company_id = ctx.company_id
        payment_id = str(payment["id"])
        currency = str(payment.get(CURRENCY) or "")
        kept = {CURRENCY: currency, "object": payment.get("object"), "settled": payment.get("settled")}
        if not _imports_from(payment, paid_from):
            log.warning("stripe.sync_orders payment %s settled inside the opening figure: not recorded", payment_id)
            return
        try:
            books = await _upsert.stripe_payment_books(company_id)
        except ValueError as exc:
            result.attention.append({**kept, "id": payment_id, "label": payment_id, "reason": refusal_detail(exc)})
            return
        await self._adopt(company_id, payment_id, payment_id, None, books, result, kept)

    @needs_modules("celerp-docs", "celerp-contacts")
    async def _import(self, ctx: ConnectorContext, obj: dict[str, Any],
                      first_sync: FirstSync | None, result: SyncResult) -> None:
        """Import one Stripe invoice, credit note or customer change; an imported invoice then
        has the payments Stripe holds for it recorded. A record a person must resolve is
        listed; a relay or Stripe failure raises."""
        company_id = ctx.company_id
        kind, object_id = obj.get("object"), str(obj["id"])
        label = str(obj.get("number") or object_id)
        if kind in _PAGED_KINDS and (obj.get("lines") or {}).get("has_more"):
            # Stripe embeds only the first lines; the rest are read page by page.
            obj = {**obj, "lines": {"object": "list", "has_more": False,
                                    "data": await self._list(f"{_RESOURCE_OF[kind]}/{object_id}/lines")}}
        refused = False
        try:
            if kind == "customer":
                result.record(await _upsert.update_contact_from_stripe(company_id, obj))
                return
            if kind == "credit_note":
                result.record(await _upsert.upsert_credit_note_from_stripe(company_id, obj, first_sync))
                return
            if kind != "invoice":
                return
            result.record(await self._invoice(ctx, obj, first_sync))
            if obj.get("status") == "uncollectible":
                result.attention.append({"id": object_id, "label": label, "reason": catalog_refusal(_UNCOLLECTIBLE)})
        except Exception as exc:
            refused = _needs_attention(obj, label, exc, result)
            if kind != "invoice":
                return
        # A refused import is asked about too: money Stripe took on it waits unmatched.
        try:
            adoption = await _upsert.stripe_invoice_adoption(company_id, obj)
        except Exception as exc:
            if not refused:
                _needs_attention(obj, label, exc, result)
            return
        if adoption is not None:
            entity_id, books = adoption
            await self._adopt(company_id, object_id, label, entity_id, books, result)

    @needs_modules("celerp-docs")
    async def preview_orders(self, ctx: ConnectorContext, orders_from: datetime) -> list[RemoteOrder]:
        from fastapi import HTTPException

        from celerp.services.money import to_stored_float
        from celerp.services.payments import signed_stripe_amount

        def total(inv: dict) -> float | None:
            try:
                return to_stored_float(signed_stripe_amount(inv.get("total"), str(inv.get(CURRENCY) or "")))
            except (TypeError, ValueError, HTTPException):
                return None

        def created(inv: dict) -> datetime | None:
            at = inv.get(CREATED_FIELD)
            return datetime.fromtimestamp(at, timezone.utc) if isinstance(at, int) else None

        return [RemoteOrder(
            id=str(inv["id"]), number=str(inv.get("number") or inv["id"]), status=str(inv.get("status")),
            created=created(inv), total=total(inv), currency=str(inv.get(CURRENCY) or "").upper() or None,
            posts=True,
        ) for inv in await self._list("invoices", orders_from, account=ctx.store_handle)
            if inv.get("status") in ISSUED_INVOICE_STATES]

    async def sync_journals(self, ctx: ConnectorContext, since: datetime | None = None,
                            orders_from: datetime | None = None,
                            attention: list[dict] | None = None) -> SyncResult:
        """Pull Stripe payouts -> transfers from the Stripe balance bank to the payout bank
        (``record_stripe_payout``), with Accounting on (_sync_each), then every other balance
        move since the same watermark (_balance_moves): a fee posts, one the connector does
        not post is listed."""
        result = await self._sync_each(SyncEntity.JOURNALS, "payouts", "po_", since, orders_from,
                                       attention, lambda po: self._payout(ctx, po), CHART_MODULE)
        if not result.ok:
            return result
        return await self._balance_moves(ctx, since, orders_from, result)

    @needs_modules(CHART_MODULE)
    async def _payout(self, ctx: ConnectorContext, payout: dict[str, Any]) -> tuple[str, None]:
        return await _upsert.record_stripe_payout(ctx.company_id, payout), None

    @needs_modules(CHART_MODULE)
    async def _balance_marks(self, ctx: ConnectorContext) -> dict[str, dict]:
        return await _upsert.stripe_balance_marks(ctx.company_id)

    @needs_modules(CHART_MODULE)
    async def _balance_move(self, ctx: ConnectorContext, move: dict[str, Any], result: SyncResult,
                            was: dict[str, Any], mark: dict | None) -> tuple[str, None]:
        outcome, day, missing, fee = await _upsert.record_stripe_balance_move(
            ctx.company_id, move, int((mark or {}).get("recorded") or 0))
        listed = outcome in ("listed", "told")
        entry = _move_entry(was, move, mark=mark, listed=(missing, day, fee) if listed else None,
                            told=outcome == "told")
        if entry is not None:
            result.attention.append(entry)
        return ("noop" if listed else outcome), None

    async def _balance_moves(self, ctx: ConnectorContext, since: datetime | None,
                             orders_from: datetime | None, result: SyncResult) -> SyncResult:
        """Every Stripe balance move since the payouts' watermark that moves the balance
        (balance_move_skipped), judged by what the books hold for it: the fee part of one whose
        source posted it posts, a part the books cannot match is listed for a person to record
        (record_stripe_balance_move). Balance transactions have no change events and never
        change, so they are listed directly. Every listed or failed one is judged again from what
        its entry kept, so one whose source has come into Celerp since drops off; one marked
        reconciled is judged with what the person's marks recorded for it (company data, the same
        after a reconnect or a restore of the books) and stays marked while the books
        match, or is listed again with the amount they hold twice when its source posted after the
        mark."""
        start = _watermark(since)
        try:
            moves = await self._list("balance_transactions", start if start is not None else orders_from)
        except httpx.HTTPError as exc:
            return _failed(result, exc)
        carried = [e for e in result.attention if str(e.get("id") or "").startswith("txn_")]
        result.attention = [e for e in result.attention if e not in carried]
        was = {e["id"]: e for e in carried}
        moves = [m for m in [*(e["move"] for e in carried if e.get("move")), *moves]
                 if not balance_move_skipped(m)]
        try:
            marks = await self._balance_marks(ctx) if moves else {}
        except ModuleOff:
            marks = {}
        await self._apply(result, moves, lambda m: self._balance_move(ctx, m, result, was.get(m["id"], {}),
                                                                      marks.get(m["id"])),
                          CHART_MODULE, "balance_transactions",
                          entry=lambda m, reason: _move_entry(was.get(m["id"], {}), m, failed=reason))
        return result
