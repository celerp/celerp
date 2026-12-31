# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: MIT
"""Stripe payouts and the Stripe balance in the books. Each payout Stripe has taken off its
balance (pending, in transit or paid) posts one transfer from the Stripe balance bank to the
bank payouts go to, on the company's day Stripe created it, keyed on the payout so a re-sync
never posts it twice; one created on or before the opening balance date posts nothing; a
payout that fails after posting is reversed once.
Every other Stripe balance move after the opening date: a fee posts once against Online payment
fees on its day; one another import carries (payments, refunds, payouts, dispute steps) or a
hold that leaves the balance as it is is neither posted nor listed; any other is listed with
its type, amount and day for a person to record, and stays listed until they mark it reconciled.
Payouts wait, listed, while accounting is off, a bank is missing or neither bank holds the
payout's currency; a foreign currency with no rate refuses with the books' FX reason.

The Stripe balance at the import-from date is offered as the Stripe bank's opening figure and
posted only when the person selects Set as opening balance. The figure and date come from the
invariant (the books balance of the Stripe bank equals the balance Stripe reports, counting the
card payments the bank already holds once), never from the request as sent; every refusal of
the opening route shows on the card; Undo restores the old figure. Settings > Payments edits
both accounts in place.

The relay and the Stripe account behind it are stand-ins (stripe_connector_support); the
banks, transfers and opening entries run for real on the database."""
from __future__ import annotations

import html
import json
import re
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "celerp-subscriptions" / "tests"))
from agreement_kit import freeze_instant  # noqa: E402

from migration_support import maker, real_client, real_engine  # noqa: E402,F401
from stripe_connector_support import (  # noqa: E402,F401  (fixtures)
    balance_txn, epoch, payout, reasons, runs_earlier, stripe_company, stripe_relay, sync, turned_on,
)

pytestmark = pytest.mark.asyncio

IMPORT_FROM = "2026-03-01"
TODAY = "2026-03-20"
CHOOSE_BANKS = "Choose bank accounts for Stripe payouts"
ACCOUNTING_OFF = "Accounting is off. Turn it on to post Stripe payouts."
SET_OPENING = "Set as opening balance"
UNAVAILABLE = "not available right now"
STALE = "The Stripe balance changed since this page opened. Check the new figure, then try again."
DEFAULT_DEPOSIT = "Default deposit account"


def _on_day(monkeypatch, day: str) -> None:
    """The company's business day (UTC+7) is ``day``."""
    freeze_instant(monkeypatch, datetime.fromisoformat(day).replace(hour=5, tzinfo=timezone.utc))


def _text(key: str, **params) -> str:
    from ui.i18n import t
    return str(t(key, **params))


def _message(r) -> str:
    detail = r.json()["detail"]
    return detail.get("message", "") if isinstance(detail, dict) else str(detail)


@pytest.fixture
def accounting_running(monkeypatch):
    from test_helpers import mark_running
    mark_running(monkeypatch, "celerp-accounting", "celerp-subscriptions")


async def _chart(co) -> None:
    """The chart and posting accounts a new company gets (a migration-staged company starts
    without them)."""
    from celerp_accounting.routes import seed_chart_of_accounts_hook
    async with maker(co.engine)() as s:
        await seed_chart_of_accounts_hook(session=s, company_id=uuid.UUID(co.cid))
        await s.commit()


async def _bank(co, name: str, number: str, currency: str = "USD") -> dict:
    r = await co.api.post("/accounting/bank-accounts", headers=co.headers, json={
        "bank_name": name, "account_number": number, "bank_type": "checking",
        "currency": currency, "opening_balance": 0})
    assert r.status_code == 200, r.text
    return r.json()


async def _books(co, **values):
    return await co.api.patch("/companies/me/books", headers=co.headers, json=values)


async def _setup(co, monkeypatch, *, currency: str = "USD", payout_bank: bool = True):
    """A Stripe balance bank (the deposit account) and an operating bank payouts go to;
    Stripe turned on with import-from on IMPORT_FROM, the day moved on to TODAY."""
    _on_day(monkeypatch, IMPORT_FROM)
    await _chart(co)
    stripe_bank = await _bank(co, "Stripe balance", "STRIPE", currency)
    operating = await _bank(co, "Operating", "0001", currency)
    values = {"stripe_deposit_account": stripe_bank["chart_account_code"], "opening_balance_date": IMPORT_FROM}
    if payout_bank:
        values["stripe_payout_bank"] = operating["chart_account_code"]
    r = await _books(co, **values)
    assert r.status_code == 200, r.text
    await turned_on(co)
    _on_day(monkeypatch, TODAY)
    return stripe_bank, operating


async def _balance(co, bank: dict, on: str = TODAY) -> float:
    r = await co.api.get(f"/accounting/ledger/{bank['chart_account_code']}", headers=co.headers,
                         params={"date_to": on})
    assert r.status_code == 200, r.text
    return float(r.json()["closing_balance"])


# ── Payouts ──────────────────────────────────────────────────────────────────

async def test_payout_posts_transfer(stripe_company, accounting_running, monkeypatch):
    # Created at 20:00 UTC on 03-10, the company's 03-11 (UTC+7); arriving 03-13. Stripe's
    # balance drops at creation, so the Stripe bank's books drop on 03-11.
    co = stripe_company
    stripe_bank, operating = await _setup(co, monkeypatch)
    co.relay.add(payout("po_1", amount=5000, created="2026-03-10T20:00:00", arrival="2026-03-13T00:00:00"))

    result = await sync(co, "journals")

    assert result.ok, reasons(result)
    assert await _balance(co, stripe_bank, "2026-03-10") == 0
    assert await _balance(co, stripe_bank, "2026-03-11") == -50.0
    assert await _balance(co, operating, "2026-03-11") == 50.0
    assert await _balance(co, stripe_bank, "2026-03-13") == -50.0


async def test_payout_deposit_on_arrival_matches_the_transfer(stripe_company, accounting_running, monkeypatch):
    # The bank statement shows the deposit days after Stripe created the payout; the
    # reconciliation matcher still pairs it with the payout's transfer.
    from celerp_accounting import matcher
    from celerp_accounting.models import BankAccount
    from celerp_accounting.routes import _je_entries_for_account

    co = stripe_company
    _stripe_bank, operating = await _setup(co, monkeypatch)
    co.relay.add(payout("po_1", amount=5000, created="2026-03-05T03:00:00", arrival="2026-03-12T00:00:00"))
    assert (await sync(co, "journals")).ok
    async with maker(co.engine)() as s:
        bank = await s.get(BankAccount, uuid.UUID(operating["id"]))
        entries = await _je_entries_for_account(s, uuid.UUID(co.cid), bank)
    assert len(entries) == 1 and str(entries[0]["ts"])[:10] == "2026-03-05"
    line = {"id": "l1", "line_date": "2026-03-12", "description": "STRIPE PAYOUT", "amount": 50.0}
    assert [(m[0], m[1]) for m in matcher.auto_match([line], entries)] == [("l1", entries[0]["je_id"])]


@pytest.mark.parametrize("created", ["2026-02-28T10:00:00", "2026-03-01T10:00:00"],
                         ids=["day-before-opening", "on-the-opening-date"])
async def test_payout_in_transit_crossing_the_opening_date_keeps_books_equal_to_stripe(
        stripe_company, accounting_running, monkeypatch, created):
    # Stripe holds 250.00 at the end of the opening date (03-01). A 50.00 payout created 02-28
    # or on 03-01 itself (the company's day, UTC+7) is off the balance by then, so already
    # outside the opening figure; it arrives 03-03 and posts nothing.
    co = stripe_company
    stripe_bank, operating = await _setup(co, monkeypatch)
    co.relay.balance = {"object": "balance", "available": [{"amount": 25000, "currency": "usd"}], "pending": []}
    co.relay.balance_transactions = []
    co.relay.add(payout("po_t", amount=5000, created=created, arrival="2026-03-03T00:00:00"))
    result = await sync(co, "journals")
    assert result.ok, reasons(result)

    url, vals = _action(await _card(co), SET_OPENING)
    answer = await co.ui.post(url, data=vals, headers={"HX-Request": "true"})
    assert answer.status_code == 200, answer.text
    for day in ("2026-03-01", "2026-03-02", "2026-03-03", "2026-03-05"):
        assert await _balance(co, stripe_bank, day) == 250.0, day
    assert await _balance(co, operating) == 0


async def test_payout_created_after_the_opening_date_drops_books_that_day(
        stripe_company, accounting_running, monkeypatch):
    co = stripe_company
    stripe_bank, _operating = await _setup(co, monkeypatch)
    co.relay.balance = {"object": "balance", "available": [{"amount": 20000, "currency": "usd"}], "pending": []}
    co.relay.balance_transactions = [balance_txn("txn_po", -5000, "2026-03-04T03:00:00", kind="payout")]
    co.relay.add(payout("po_a", amount=5000, created="2026-03-04T03:00:00", arrival="2026-03-07T00:00:00"))
    assert (await sync(co, "journals")).ok
    url, vals = _action(await _card(co), SET_OPENING)
    assert (await co.ui.post(url, data=vals, headers={"HX-Request": "true"})).status_code == 200
    assert await _balance(co, stripe_bank, "2026-03-03") == 250.0
    assert await _balance(co, stripe_bank, "2026-03-04") == 200.0
    assert await _balance(co, stripe_bank, "2026-03-07") == 200.0


async def test_payout_resync_posts_once(stripe_company, accounting_running, monkeypatch):
    co = stripe_company
    _stripe_bank, operating = await _setup(co, monkeypatch)
    co.relay.add(payout("po_1", amount=5000))

    assert (await sync(co, "journals")).ok
    co.relay.change("payout.paid", co.relay.objects["po_1"])
    assert (await sync(co, "journals")).ok
    assert (await sync(co, "journals")).ok

    assert await _balance(co, operating) == 50.0


async def test_payout_failed_after_post_reverses(stripe_company, accounting_running, monkeypatch):
    co = stripe_company
    stripe_bank, operating = await _setup(co, monkeypatch)
    co.relay.add(payout("po_1", amount=5000))
    assert (await sync(co, "journals")).ok
    assert await _balance(co, operating) == 50.0

    co.relay.change("payout.failed", payout("po_1", amount=5000, status="failed"))
    assert (await sync(co, "journals")).ok
    assert (await sync(co, "journals")).ok

    assert await _balance(co, operating) == 0
    assert await _balance(co, stripe_bank) == 0

    # Stripe sending the failure again moves nothing back a second time.
    co.relay.change("payout.failed", co.relay.objects["po_1"])
    again = await sync(co, "journals")
    assert again.ok and (again.created, again.skipped, again.attention) == (0, 1, [])
    assert await _balance(co, operating) == 0


async def test_payout_in_transit_posts(stripe_company, accounting_running, monkeypatch):
    # Stripe took it off the balance when it created it; it is not paid out yet.
    co = stripe_company
    stripe_bank, operating = await _setup(co, monkeypatch)
    co.relay.add(payout("po_1", amount=5000, status="in_transit"))

    result = await sync(co, "journals")

    assert result.ok and (result.created, result.attention) == (1, [])
    assert await _balance(co, operating) == 50.0
    assert await _balance(co, stripe_bank) == -50.0
    co.relay.change("payout.paid", payout("po_1", amount=5000))
    assert (await sync(co, "journals")).ok
    assert await _balance(co, operating) == 50.0


async def _turn_accounting(co, on: bool) -> None:
    """Turn Accounting on or off for the company."""
    import sqlalchemy as sa
    from celerp.models.company import Company
    from celerp.modules.registry import disable_for_company, enable_for_company
    async with maker(co.engine)() as s:
        settings = await s.scalar(sa.select(Company.settings).where(Company.id == uuid.UUID(co.cid)))
        settings = enable_for_company(settings, "celerp-accounting")[0] if on \
            else disable_for_company(settings, "celerp-accounting")
        await s.execute(sa.update(Company).where(Company.id == uuid.UUID(co.cid)).values(settings=settings))
        await s.commit()


async def test_payouts_wait_while_accounting_off(stripe_company, accounting_running, monkeypatch):
    co = stripe_company
    _stripe_bank, operating = await _setup(co, monkeypatch)
    co.relay.add(payout("po_1", amount=5000))

    await _turn_accounting(co, False)
    first = await sync(co, "journals")
    again = await sync(co, "journals")
    assert ACCOUNTING_OFF in " ".join(reasons(first))
    assert ACCOUNTING_OFF in " ".join(reasons(again))

    await _turn_accounting(co, True)
    assert (await sync(co, "journals")).ok
    assert (await sync(co, "journals")).ok
    assert await _balance(co, operating) == 50.0


async def test_payout_accounts_validated(stripe_company, accounting_running, monkeypatch):
    co = stripe_company
    stripe_bank, operating = await _setup(co, monkeypatch, payout_bank=False)

    r = await _books(co, stripe_payout_bank="4100")
    assert r.status_code == 422, r.text
    co.relay.add(payout("po_1", amount=5000))
    missing = await sync(co, "journals")
    assert CHOOSE_BANKS in " ".join(reasons(missing))
    assert await _balance(co, stripe_bank) == 0

    assert (await _books(co, stripe_payout_bank=operating["chart_account_code"])).status_code == 200
    co.relay.gone("po_1")
    co.relay.change("payout.paid", payout("po_2", amount=4000, currency="eur"))
    other = await sync(co, "journals")
    assert "Payout in EUR, bank holds USD" in " ".join(reasons(other))
    assert await _balance(co, operating) == 0
    assert await _balance(co, stripe_bank) == 0


async def test_a_failed_re_read_of_a_listed_payout_fails_the_run_and_applies_nothing(
        stripe_company, accounting_running, monkeypatch):
    """When Stripe cannot be read for a payout the last run listed, the run fails: the stored
    list stands as it was and no other payout is applied as if the listed one were gone.
    The next run that reads Stripe posts both."""
    import httpx
    from celerp.connectors.sync_runner import attention_entries
    co = stripe_company
    stripe_bank, operating = await _setup(co, monkeypatch, payout_bank=False)
    co.relay.add(payout("po_1", amount=5000))
    assert CHOOSE_BANKS in " ".join(reasons(await sync(co, "journals")))
    stored = await attention_entries(co.cid, "stripe", "journals")
    assert [e["id"] for e in stored] == ["po_1"]

    assert (await _books(co, stripe_payout_bank=operating["chart_account_code"])).status_code == 200
    await runs_earlier(co, timedelta(hours=1))
    co.relay.change("payout.paid", payout("po_2", amount=4000))
    co.relay.answer = {"/po_1": httpx.Response(503)}
    failed = await sync(co, "journals")
    assert not failed.ok and failed.errors[0].startswith("Stripe API error"), failed.errors
    assert await attention_entries(co.cid, "stripe", "journals") == stored
    assert await _balance(co, operating) == 0

    co.relay.answer = {}
    again = await sync(co, "journals")
    assert again.ok and reasons(again) == []
    assert await _balance(co, operating) == 90.0


async def test_payout_foreign_currency_without_rate_refused(stripe_company, accounting_running, monkeypatch):
    co = stripe_company
    stripe_bank, operating = await _setup(co, monkeypatch, currency="EUR")
    co.relay.add(payout("po_1", amount=5000, currency="eur"))

    result = await sync(co, "journals")

    fx = _text("acct.err_bank_rate_required", currency="EUR", base="USD")
    assert fx in " ".join(reasons(result))
    assert await _balance(co, operating) == 0
    assert await _balance(co, stripe_bank) == 0


async def test_manual_transfer_unchanged(stripe_company, accounting_running, monkeypatch):
    co = stripe_company
    _on_day(monkeypatch, TODAY)
    await _chart(co)
    stripe_bank, operating = await _bank(co, "Stripe balance", "STRIPE"), await _bank(co, "Operating", "0001")
    body = {"from_bank_id": stripe_bank["id"], "to_bank_id": operating["id"], "amount": 50.0,
            "date": TODAY, "idempotency_key": uuid.uuid4().hex}

    first = await co.api.post("/accounting/transfers", headers=co.headers, json=body)
    again = await co.api.post("/accounting/transfers", headers=co.headers, json=body)

    assert first.status_code == 200, first.text
    assert again.status_code == 200 and again.json() == first.json()
    assert await _balance(co, operating) == 50.0


# ── The Stripe balance as the opening figure ─────────────────────────────────

def _action(page_html: str, label: str) -> tuple[str, dict]:
    """The hx-post target and hx-vals of the button labelled ``label``."""
    for tag in re.findall(r"<button[^>]*>.*?</button>", page_html, flags=re.S):
        if label in html.unescape(tag):
            post = re.search(r'hx-post="([^"]+)"', tag)
            vals = re.search(r"hx-vals='([^']+)'", tag) or re.search(r'hx-vals="([^"]+)"', tag)
            assert post and vals, tag
            return html.unescape(post.group(1)), json.loads(html.unescape(vals.group(1)))
    raise AssertionError(f"no {label!r} button")


async def _held_balance(co, monkeypatch, *, currency: str = "USD"):
    """Stripe reports 250.00 (available plus pending) today; one card payment of 40.00 net came
    in after import-from and the Stripe bank already holds it. At import-from Stripe held 210.00."""
    stripe_bank, operating = await _setup(co, monkeypatch, currency=currency)
    cur = currency.lower()
    co.relay.balance = {"object": "balance", "available": [{"amount": 20000, "currency": cur}],
                        "pending": [{"amount": 5000, "currency": cur}]}
    # Stripe lists only movements made on or after created[gte]: the one before import-from
    # is part of the 210.00 and is not taken off again.
    co.relay.balance_transactions = [balance_txn("txn_0", 9900, "2026-02-20T03:00:00", currency=cur),
                                     balance_txn("txn_1", 4000, "2026-03-10T03:00:00", currency=cur)]
    if currency == "USD":
        r = await co.api.post("/accounting/journal-entries", headers=co.headers, json={
            "ts": "2026-03-10", "memo": "Card payment", "idempotency_token": uuid.uuid4().hex,
            "entries": [{"account": stripe_bank["chart_account_code"], "debit": 40.0, "credit": 0.0},
                        {"account": "4100", "debit": 0.0, "credit": 40.0}]})
        assert r.status_code == 200, r.text
    return stripe_bank, operating


async def _by_hand(co, bank, amount: float, ts: str = "2026-03-05") -> None:
    """A person records a Stripe balance move by hand: one journal entry moving the Stripe
    balance bank by *amount*, the entry a mark then names (stripe_payouts.mark_balance_move)."""
    r = await co.api.post("/accounting/journal-entries", headers=co.headers, json={
        "ts": ts, "memo": "Stripe balance move by hand", "idempotency_token": uuid.uuid4().hex,
        "entries": [{"account": bank["chart_account_code"], "debit": max(amount, 0.0), "credit": max(-amount, 0.0)},
                    {"account": "4100", "debit": max(-amount, 0.0), "credit": max(amount, 0.0)}]})
    assert r.status_code == 200, r.text


async def _card(co) -> str:
    page = await co.ui.get("/settings/connectors/stripe")
    assert page.status_code == 200, page.text
    return page.text


async def test_stripe_opening_balance_offered_not_posted(stripe_company, accounting_running, monkeypatch):
    co = stripe_company
    stripe_bank, _operating = await _held_balance(co, monkeypatch)

    card = await _card(co)
    assert "210.00" in card and SET_OPENING in card
    assert await _balance(co, stripe_bank) == 40.0

    url, vals = _action(card, SET_OPENING)
    assert url == "/settings/connectors/stripe/opening-balance"
    assert set(vals) >= {"bank_id", "amount", "date", "key"} and vals["bank_id"] == stripe_bank["id"]
    answer = await co.ui.post(url, data=vals, headers={"HX-Request": "true"})
    assert answer.status_code == 200, answer.text
    assert "210.00" in answer.text and "0.00" in answer.text
    # The answer redraws the card's figures: the books now agree, so nothing is offered.
    assert "In the books: 210.00." in html.unescape(answer.text) and SET_OPENING not in answer.text
    # The invariant: from the opening date on, the books equal what Stripe reports.
    assert await _balance(co, stripe_bank, IMPORT_FROM) == 210.0
    assert await _balance(co, stripe_bank) == 250.0

    # A double click replays the first answer.
    again = await co.ui.post(url, data=vals, headers={"HX-Request": "true"})
    assert again.status_code == 200
    assert await _balance(co, stripe_bank) == 250.0

    undo_url, undo_vals = _action(answer.text, "Undo")
    assert undo_vals["key"] != vals["key"]
    undone = await co.ui.post(undo_url, data=undo_vals, headers={"HX-Request": "true"})
    assert undone.status_code == 200, undone.text
    assert "In the books: 0.00." in html.unescape(undone.text) and SET_OPENING in undone.text
    assert await _balance(co, stripe_bank) == 40.0
    assert await _balance(co, stripe_bank, IMPORT_FROM) == 0


async def test_opening_balance_figure_and_date_from_stripe_not_body(stripe_company, accounting_running,
                                                                    monkeypatch):
    co = stripe_company
    stripe_bank, _operating = await _held_balance(co, monkeypatch)
    url, vals = _action(await _card(co), SET_OPENING)

    tampered = await co.ui.post(url, data={**vals, "amount": "999.00"}, headers={"HX-Request": "true"})
    assert STALE in html.unescape(tampered.text)
    assert await _balance(co, stripe_bank) == 40.0

    # Stripe's balance moves after the card was shown: the shown figure is stale.
    co.relay.balance["available"][0]["amount"] = 21000
    moved = await co.ui.post(url, data=vals, headers={"HX-Request": "true"})
    assert STALE in html.unescape(moved.text)
    assert await _balance(co, stripe_bank) == 40.0
    co.relay.balance["available"][0]["amount"] = 20000

    # A date other than the company's opening date is not used.
    dated = await co.ui.post(url, data={**vals, "date": "2026-03-15"}, headers={"HX-Request": "true"})
    assert dated.status_code == 200, dated.text
    assert await _balance(co, stripe_bank, IMPORT_FROM) == 210.0
    assert await _balance(co, stripe_bank) == 250.0


async def test_opening_balance_refusals_named_on_card(stripe_company, accounting_running, monkeypatch):
    co = stripe_company
    stripe_bank, _operating = await _held_balance(co, monkeypatch)
    url, vals = _action(await _card(co), SET_OPENING)

    async def route_says(bank_id: str, amount: float, key: str) -> str:
        r = await co.api.put(f"/accounting/bank-accounts/{bank_id}/opening", headers=co.headers,
                             json={"amount": amount, "date": IMPORT_FROM, "idempotency_key": key})
        assert r.status_code >= 400, r.text
        return _message(r)

    # Another company's (or no) bank: the route's own refusal, on the card.
    stranger = str(uuid.uuid4())
    shown = await co.ui.post(url, data={**vals, "bank_id": stranger}, headers={"HX-Request": "true"})
    assert await route_says(stranger, 210.0, uuid.uuid4().hex) in html.unescape(shown.text)

    # A locked period.
    assert (await co.api.post("/accounting/period-lock", headers=co.headers,
                              json={"lock_date": "2026-03-31"})).status_code == 200
    locked = await co.ui.post(url, data=vals, headers={"HX-Request": "true"})
    assert await route_says(stripe_bank["id"], 210.0, uuid.uuid4().hex) in html.unescape(locked.text)
    assert await _balance(co, stripe_bank) == 40.0
    assert (await co.api.post("/accounting/period-lock", headers=co.headers,
                              json={"lock_date": None})).status_code == 200

    # The key reused with another figure: Stripe's balance moved and the old key is sent again.
    assert (await co.ui.post(url, data=vals, headers={"HX-Request": "true"})).status_code == 200
    co.relay.balance["available"][0]["amount"] = 25000
    _url, fresh = _action(await _card(co), SET_OPENING)
    reused = await co.ui.post(url, data={**fresh, "key": vals["key"]}, headers={"HX-Request": "true"})
    assert _text("request.key_reused") in html.unescape(reused.text)
    assert await _balance(co, stripe_bank) == 250.0


async def test_opening_balance_body_invalid(stripe_company, accounting_running, monkeypatch):
    co = stripe_company
    stripe_bank, _operating = await _held_balance(co, monkeypatch)
    url, vals = _action(await _card(co), SET_OPENING)

    for bad in ({"amount": "abc"}, {"amount": "NaN"}, {"date": "2026-13-40"}, {"bank_id": "not-a-bank"},
                {"key": ""}):
        r = await co.ui.post(url, data={**vals, **bad}, headers={"HX-Request": "true"})
        assert r.status_code == 422, (bad, r.status_code)
    r = await co.ui.post(url, data={k: v for k, v in vals.items() if k != "key"}, headers={"HX-Request": "true"})
    assert r.status_code == 422
    assert await _balance(co, stripe_bank) == 40.0


async def test_opening_balance_stripe_down_and_permission(stripe_company, accounting_running, monkeypatch):
    from test_helpers import invite_user, ui_signed_in
    co = stripe_company
    stripe_bank, _operating = await _held_balance(co, monkeypatch)
    url, vals = _action(await _card(co), SET_OPENING)

    async with maker(co.engine)() as s:
        viewer_tok = await invite_user(co.api, s, co.headers, f"v-{uuid.uuid4().hex[:6]}@test.test", "viewer")
    async with ui_signed_in(viewer_tok) as viewer_ui:
        r = await viewer_ui.post(url, data=vals, headers={"HX-Request": "true"})
    assert "permission" in html.unescape(r.text)
    assert await _balance(co, stripe_bank) == 40.0
    from unittest.mock import patch
    with patch("ui.routes.settings_connectors._token", return_value=None):  # cookie gone past the auth guard
        r = await co.ui.post(url, data=vals, headers={"HX-Request": "true"})
    assert _text("error.session_expired") in html.unescape(r.text)
    assert await _balance(co, stripe_bank) == 40.0

    co.relay.balance = None
    card = await _card(co)
    assert "Stripe balance on" in card and UNAVAILABLE in card
    assert SET_OPENING not in card
    assert await _balance(co, stripe_bank) == 40.0


async def test_opening_balance_still_reading_says_so_and_sets_nothing(stripe_company, accounting_running,
                                                                      monkeypatch):
    """While Stripe's history back to the opening date is still being read, the card and a
    press of Set as opening balance both say so, with how far the read got, and the opening
    balance stays as it is."""
    from celerp.connectors.stripe import BalanceReadUnfinished
    co = stripe_company
    stripe_bank, _operating = await _held_balance(co, monkeypatch)
    url, vals = _action(await _card(co), SET_OPENING)

    async def reading(_instant, _account):
        raise BalanceReadUnfinished(4200)
    monkeypatch.setattr("celerp.connectors.stripe.balance_at", reading)
    from celerp.accounting_roles import catalog_refusal
    from ui.i18n import refusal_text
    still = refusal_text(catalog_refusal("connectors.stripe_balance_reading", date=vals["date"], count=4200))
    assert "4200" in still

    card = html.unescape(await _card(co))
    assert still in card and SET_OPENING not in card
    r = await co.ui.post(url, data=vals, headers={"HX-Request": "true"})
    assert still in html.unescape(r.text)
    answer = (await co.api.get("/connectors/stripe/opening-balance", headers=co.headers)).json()
    assert answer["balances"] is None and answer["reason"]["message_key"] == "connectors.stripe_balance_reading"
    assert await _balance(co, stripe_bank) == 40.0


async def test_opening_balance_refused_while_accounting_off(stripe_company, accounting_running, monkeypatch):
    co = stripe_company
    stripe_bank, _operating = await _held_balance(co, monkeypatch)
    await _turn_accounting(co, False)
    r = await co.api.get("/connectors/stripe/opening-balance", headers=co.headers)
    assert r.status_code == 403 and "Accounting" in r.json()["detail"]["message"]
    assert SET_OPENING not in await _card(co)
    assert await _balance(co, stripe_bank) == 40.0


async def test_opening_balance_foreign_currency_without_rate_refused(stripe_company, accounting_running,
                                                                     monkeypatch):
    co = stripe_company
    stripe_bank, _operating = await _held_balance(co, monkeypatch, currency="EUR")
    url, vals = _action(await _card(co), SET_OPENING)

    r = await co.ui.post(url, data=vals, headers={"HX-Request": "true"})

    assert _text("acct.err_bank_rate_required", currency="EUR", base="USD") in html.unescape(r.text)
    assert await _balance(co, stripe_bank) == 0


# ── Settings > Payments ──────────────────────────────────────────────────────

async def test_payments_accounts_save_inline(stripe_company, accounting_running, monkeypatch):
    from test_helpers import invite_user, ui_signed_in
    co = stripe_company
    _on_day(monkeypatch, TODAY)
    await _chart(co)
    stripe_bank = await _bank(co, "Stripe balance", "STRIPE")
    operating = await _bank(co, "Operating", "0001")
    base = "/settings/payments/books"

    from unittest.mock import AsyncMock, patch
    paid = AsyncMock(return_value={"entitlement_known": True, "entitled": True})
    with patch("ui.api_client.get_relay_status", new=paid):
        page = await co.ui.get("/settings/payments")
    assert DEFAULT_DEPOSIT in page.text
    shown = await co.ui.get(f"{base}/stripe_payout_bank/display")
    assert shown.status_code == 200 and "--" in shown.text

    edit = await co.ui.get(f"{base}/stripe_payout_bank/edit")
    assert edit.status_code == 200 and "search" in edit.text.lower()
    assert operating["chart_account_code"] in edit.text and "4100" not in edit.text

    for key, bank, name in (("stripe_payout_bank", operating, "Operating"),
                            ("stripe_deposit_account", stripe_bank, "Stripe balance")):
        r = await co.ui.patch(f"{base}/{key}", data={"value": bank["chart_account_code"]},
                              headers={"HX-Request": "true"})
        assert r.status_code == 200, r.text
        assert name in html.unescape(r.text)
        assert "HX-Redirect" not in r.headers and "location" not in r.headers
    books = (await co.api.get("/companies/me", headers=co.headers)).json()["settings"]
    assert books["stripe_payout_bank"] == operating["chart_account_code"]
    assert books["stripe_deposit_account"] == stripe_bank["chart_account_code"]

    refused = await co.ui.patch(f"{base}/stripe_payout_bank", data={"value": "4100"},
                                headers={"HX-Request": "true"})
    assert refused.status_code in (200, 422)
    books = (await co.api.get("/companies/me", headers=co.headers)).json()["settings"]
    assert books["stripe_payout_bank"] == operating["chart_account_code"]

    assert (await co.ui.get(f"{base}/not_a_key/edit")).status_code == 404
    assert (await co.ui.post("/settings/payments", data={})).status_code == 405

    async with maker(co.engine)() as s:
        viewer_tok = await invite_user(co.api, s, co.headers, f"v-{uuid.uuid4().hex[:6]}@test.test", "viewer")
    async with ui_signed_in(viewer_tok) as viewer_ui:
        r = await viewer_ui.patch(f"{base}/stripe_payout_bank", data={"value": stripe_bank["chart_account_code"]},
                                  headers={"HX-Request": "true"})
    assert "permission" in html.unescape(r.text)
    books = (await co.api.get("/companies/me", headers=co.headers)).json()["settings"]
    assert books["stripe_payout_bank"] == operating["chart_account_code"]


async def test_payments_accounts_session_ended_or_api_down(stripe_company, accounting_running, monkeypatch):
    co = stripe_company
    _on_day(monkeypatch, TODAY)
    await _chart(co)
    operating = await _bank(co, "Operating", "0001")
    base = "/settings/payments/books/stripe_payout_bank"
    from unittest.mock import AsyncMock, patch
    from ui.api_client import APIError

    with patch("ui.routes.settings_payments._token", return_value=None):  # cookie gone past the auth guard
        for r in (await co.ui.get(f"{base}/edit"), await co.ui.get(f"{base}/display"),
                  await co.ui.patch(base, data={"value": operating["chart_account_code"]},
                                    headers={"HX-Request": "true"})):
            assert _text("error.session_expired") in html.unescape(r.text)
    books = (await co.api.get("/companies/me", headers=co.headers)).json()["settings"]
    assert not books.get("stripe_payout_bank")

    with patch("ui.api_client.get_company", new=AsyncMock(side_effect=APIError(503, "Books unavailable"))):
        for path in ("edit", "display"):
            r = await co.ui.get(f"{base}/{path}")
            assert "Books unavailable" in html.unescape(r.text), path


def _card_line(card: str, label: str) -> tuple[str, str]:
    """The link target and text of the card line that names ``label``."""
    found = re.search(rf"{re.escape(label)}: </span><a href=\"([^\"]+)\"[^>]*>([^<]*)</a>", html.unescape(card))
    assert found, label
    return found.group(1), found.group(2)


async def test_stripe_card_lists_its_accounts(stripe_company, accounting_running, monkeypatch):
    co = stripe_company
    stripe_bank, operating = await _setup(co, monkeypatch, payout_bank=False)
    payments, posting = "/settings/payments", "/settings/accounting?tab=posting-accounts"

    card = await _card(co)
    assert _card_line(card, "Deposit online payments to") == (
        payments, f"{stripe_bank['chart_account_code']} - Stripe balance")
    assert _card_line(card, "Payouts go to") == (payments, "--")
    target, fees = _card_line(card, "Online payment fees")
    assert target == posting and fees != "--" and fees.startswith("6940")

    r = await _books(co, stripe_payout_bank=operating["chart_account_code"], stripe_deposit_account="")
    assert r.status_code == 200, r.text
    card = await _card(co)
    assert _card_line(card, "Payouts go to") == (payments, f"{operating['chart_account_code']} - Operating")
    assert _card_line(card, "Deposit online payments to") == (payments, DEFAULT_DEPOSIT)

    from unittest.mock import AsyncMock, patch
    from ui.api_client import APIError
    with patch("ui.api_client.get_posting_accounts", new=AsyncMock(side_effect=APIError(503, "unavailable"))):
        card = await _card(co)
    assert _card_line(card, "Online payment fees") == (posting, "--")
    assert _card_line(card, "Payouts go to") == (payments, f"{operating['chart_account_code']} - Operating")


async def test_opening_balance_route_takes_the_stripe_figure_for_the_stripe_bank(stripe_company, accounting_running,
                                                                                monkeypatch):
    # The bank route an agent can call holds the same rule as the card: the Stripe bank's
    # opening figure is the one Stripe's balance gives, on the opening date; Undo can still
    # put back the figure it replaced.
    co = stripe_company
    stripe_bank, _operating = await _held_balance(co, monkeypatch)

    async def put(amount: float, day: str = "2026-03-15"):
        return await co.api.put(f"/accounting/bank-accounts/{stripe_bank['id']}/opening", headers=co.headers,
                                json={"amount": amount, "date": day, "idempotency_key": uuid.uuid4().hex})

    typed = await put(999.0)
    assert typed.status_code == 409 and "210.00" in _message(typed), typed.text
    assert await _balance(co, stripe_bank) == 40.0
    r = await put(210.0)
    assert r.status_code == 200, r.text
    assert await _balance(co, stripe_bank, IMPORT_FROM) == 210.0 and await _balance(co, stripe_bank) == 250.0
    undone = await put(float(r.json()["previous_opening"]))
    assert undone.status_code == 200, undone.text
    assert await _balance(co, stripe_bank, IMPORT_FROM) == 0 and await _balance(co, stripe_bank) == 40.0
    co.relay.balance = None
    down = await put(210.0)
    assert down.status_code == 409 and await _balance(co, stripe_bank) == 40.0


# ── Other balance moves ──────────────────────────────────────────────────────

FEE = "2026-03-05T03:00:00"


async def _fees_account(co) -> dict:
    from celerp.accounting_roles import R
    from celerp.services.account_roles import resolve
    async with maker(co.engine)() as s:
        return {"chart_account_code": await resolve(s, uuid.UUID(co.cid), R.ONLINE_PAYMENT_FEES)}


@pytest.mark.parametrize("kind", ["stripe_fee", "stripe_fx_fee", "tax_fee", "application_fee",
                                  "application_fee_refund"])
@pytest.mark.parametrize("net", [-300, 120])
async def test_balance_fee_posts_once_on_its_day(stripe_company, accounting_running, monkeypatch, kind, net):
    co = stripe_company
    stripe_bank, _operating = await _setup(co, monkeypatch)
    co.relay.balance_transactions = [balance_txn("txn_f", net, FEE, kind=kind)]

    first = await sync(co, "journals")
    await runs_earlier(co, timedelta(days=20))
    again = await sync(co, "journals")

    assert first.ok and first.created == 1 and not first.attention, reasons(first)
    assert again.ok and again.created == 0 and not again.attention, reasons(again)
    assert await _balance(co, stripe_bank, "2026-03-04") == 0
    assert await _balance(co, stripe_bank, "2026-03-05") == net / 100
    assert await _balance(co, await _fees_account(co)) == -net / 100


async def test_balance_moves_inside_the_opening_figure_post_and_list_nothing(
        stripe_company, accounting_running, monkeypatch):
    co = stripe_company
    stripe_bank, _operating = await _setup(co, monkeypatch)
    co.relay.balance_transactions = [balance_txn("txn_f", -300, "2026-02-28T03:00:00", kind="stripe_fee"),
                                     balance_txn("txn_t", 9000, "2026-03-01T03:00:00", kind="topup")]
    result = await sync(co, "journals")
    assert result.ok and not result.attention and result.created == 0, reasons(result)
    assert await _balance(co, stripe_bank) == 0


async def _posted(co, je_id: str) -> bool:
    import sqlalchemy as sa
    from celerp.models.projections import Projection

    async with maker(co.engine)() as s:
        return await s.scalar(sa.select(Projection.entity_id).where(
            Projection.company_id == co.cid, Projection.entity_id == je_id)) is not None


# Each settled amount is a distinct power of two, so the opening figure names the ones it holds.
_SETTLED = {"2026-02-20T03:00:00": 1, "2026-03-01T10:00:00": 2, "2026-03-10T03:00:00": 4, "2026-03-16T03:00:00": 8}


# A company of the installation that took card payments on the account was retired at 09:00 UTC on
# 12 March (16:00 in the company's UTC+7), so the account's history up to then is no import's.
_RETIRED = "2026-03-12T09:00:00+00:00"


@pytest.mark.parametrize("import_from,imported,retired", [
    ("2026-02-15", False, None), (IMPORT_FROM, False, None), ("2026-03-15", False, None),
    ("2026-02-15", True, None), ("2026-02-15", False, _RETIRED), ("2026-02-15", True, _RETIRED)])
async def test_each_settled_stripe_amount_is_counted_once_whatever_import_from(
        stripe_company, accounting_running, monkeypatch, import_from, imported, retired):
    # The opening balance date is IMPORT_FROM; import-from falls before it, on it or after it,
    # saved as the first sync's Start saves it (never on or before the opening date). Or the
    # connection already imported from 15 February when the opening balance date was set
    # (in Settings, or held by an upgraded install), so it keeps importing from there.
    # A top-up (a balance move) and a card payment without an invoice settle on each of: before
    # the opening date, on it (17:00 in the company's UTC+7), between it and the later
    # import-from, and after both. Each is counted exactly once: in the opening figure, or
    # taken up by the sync (a move posted or listed to record, a payment asked to be recorded
    # and delivered into the Stripe balance bank); never both, never neither. With a company
    # retired on the account (import_not_before), every import starts on the first whole day
    # after it, so what settled before reaches this company only in the opening figure.
    import sqlalchemy as sa
    from celerp.models.connector_config import ConnectorConfig

    co = stripe_company
    await _setup(co, monkeypatch)
    picked = datetime.fromisoformat(import_from).date()
    opening = datetime.fromisoformat(IMPORT_FROM).date()
    start = picked if imported else max(picked, opening + timedelta(days=1))
    co.relay.context["import_not_before"] = retired
    floor = datetime.fromisoformat(retired).astimezone(timezone(timedelta(hours=7))).date() + timedelta(days=1) \
        if retired else None
    async with maker(co.engine)() as s:
        await s.execute(sa.update(ConnectorConfig).where(ConnectorConfig.company_id == str(co.cid))
                        .values(orders_from=start))
        await s.commit()
    for at, n in _SETTLED.items():
        pay = {"id": f"pi_{n}", "object": "payment_intent", "amount_received": 100 * n * 16,
               "currency": "usd", "created": epoch(at)}
        co.relay.unlinked.append(pay)
        co.relay.add(pay)
        co.relay.balance_transactions += [balance_txn(f"txn_t{n}", 100 * n, at, kind="topup"),
                                          {**balance_txn(f"txn_c{n}", 100 * n * 16, at), "source": f"pi_{n}"}]
    held = sum(1700 * n for n in _SETTLED.values())
    co.relay.balance = {"object": "balance", "available": [{"amount": held, "currency": "usd"}], "pending": []}

    assert (await sync(co, "orders")).ok
    await co.relay.deliver()
    moves = await sync(co, "journals")
    assert moves.ok, reasons(moves)
    answer = (await co.api.get("/connectors/stripe/opening-balance", headers=co.headers)).json()
    # The opening figure to set: Stripe's balance less what the books already hold on its day.
    # A payment of 16 * n dollars and a top-up of n dollars settle each time.
    cents = round(float(answer["balances"][0]["amount"]) * 100)
    paid_units, rest = divmod(cents, 1600)
    topup_units, rest = divmod(rest, 100)
    assert rest == 0, answer
    every = set(_SETTLED.values())
    paid_in, topups_in = {n for n in every if paid_units & n}, {n for n in every if topup_units & n}

    # A top-up is posted, or listed for a person to record.
    listed = {e["id"] for e in moves.attention}
    recorded_moves = {n for n in every
                      if f"txn_t{n}" in listed or await _posted(co, f"je:auto:stripe-balance:txn_t{n}")}
    asked = {int(str(b["object_id"])[3:]) for b in co.relay.adopted if str(b["object_id"]).startswith("pi_")}
    assert topups_in.isdisjoint(recorded_moves) and topups_in | recorded_moves == every, (topups_in, recorded_moves)
    assert paid_in.isdisjoint(asked) and paid_in | asked == every, (paid_in, asked)
    # The figure is Stripe's balance at the end of the day before the connection imports from,
    # or of the opening balance date when that is later.
    assert answer["date"] == max(d for d in (start - timedelta(days=1), opening,
                                             floor and floor - timedelta(days=1)) if d).isoformat()
    if floor:
        assert paid_in == topups_in == {1, 2, 4}


async def test_charges_whose_payment_is_not_in_celerp_are_listed_and_holds_skipped(
        stripe_company, accounting_running, monkeypatch):
    # A hold moves nothing, whatever its currency: one in a currency the Stripe bank does not
    # hold is skipped too, not listed as a currency the bank cannot take.
    co = stripe_company
    stripe_bank, _operating = await _setup(co, monkeypatch)
    holds = ("payout_minimum_balance_hold", "payment_network_reserve_hold")
    co.relay.balance_transactions = [balance_txn(f"txn_{kind}", net, FEE, kind=kind) for kind, net in (
        ("charge", 5000), ("payment", 2500), *((kind, 0) for kind in holds))] + [
        balance_txn(f"txn_eur_{kind}", 0, FEE, currency="eur", kind=kind) for kind in holds]
    assert await _listed(co) == ["charge 50.00 USD 2026-03-05", "payment 25.00 USD 2026-03-05"]
    assert await _balance(co, stripe_bank) == 0


def _move(tid: str, net: int, kind: str, source: str, at: str = FEE) -> dict:
    return {**balance_txn(tid, net, at, kind=kind), "source": source}


async def _listed(co) -> list[str]:
    result = await sync(co, "journals")
    assert result.ok, reasons(result)
    return sorted(e["label"] for e in result.attention if not e.get("reconciled"))


async def test_refund_of_a_payment_inside_the_opening_figure_is_listed(stripe_company, accounting_running,
                                                                      monkeypatch):
    # A payment of 02-20 is inside the opening figure; its 03-05 refund leaves Stripe and is
    # in no import, so the books would hold 10.00 more than Stripe unless a person records it.
    co = stripe_company
    stripe_bank, _operating = await _setup(co, monkeypatch)
    co.relay.balance_transactions = [_move("txn_rf", -1000, "refund", "re_old"),
                                     _move("txn_pr", -500, "payment_refund", "pyr_old"),
                                     _move("txn_dp", -2000, "adjustment", "dp_old")]
    assert await _listed(co) == ["adjustment -20.00 USD 2026-03-05", "payment_refund -5.00 USD 2026-03-05",
                                 "refund -10.00 USD 2026-03-05"]
    assert await _balance(co, stripe_bank) == 0


async def test_failure_of_a_payout_made_before_the_opening_date_is_listed(stripe_company, accounting_running,
                                                                         monkeypatch):
    co = stripe_company
    stripe_bank, operating = await _setup(co, monkeypatch)
    co.relay.add(payout("po_old", amount=5000, created="2026-02-27T03:00:00", arrival="2026-03-02T00:00:00",
                        status="failed"))
    co.relay.balance_transactions = [_move("txn_pf", 5000, "payout_failure", "po_old", "2026-03-04T03:00:00")]
    assert await _listed(co) == ["payout_failure 50.00 USD 2026-03-04"]
    assert (await _balance(co, stripe_bank), await _balance(co, operating)) == (0, 0)


async def test_balance_moves_stay_listed_until_their_source_posts_on_the_bank(
        stripe_company, accounting_running, monkeypatch):
    # The moves are listed while their sources are not in Celerp, and the payout's drop off
    # once it posts, never posting twice. A refund or dispute event that put nothing on the
    # Stripe balance bank leaves its moves listed: the books are read, not the event keys.
    from celerp.events.engine import emit_event
    from celerp.services.je_keys import je_idempotency_key
    from celerp.services.payments import receive_refund
    from celerp.db import SessionLocal

    co = stripe_company
    stripe_bank, operating = await _setup(co, monkeypatch)
    co.relay.balance_transactions = [_move("txn_po", -5000, "payout", "po_1"),
                                     _move("txn_pf", 5000, "payout_failure", "po_1"),
                                     _move("txn_rf", -1000, "refund", "re_1"),
                                     _move("txn_rff", 1000, "refund_failure", "re_1"),
                                     _move("txn_dp", -2000, "adjustment", "dp_1")]
    assert len(await _listed(co)) == 5

    co.relay.change("payout.created", payout("po_1", amount=5000, created=FEE))
    assert (await sync(co, "journals")).ok
    co.relay.change("payout.failed", payout("po_1", amount=5000, created=FEE, status="failed"))
    # A refund kept with the unmatched payments is not in the books: still listed.
    assert await receive_refund({"company_id": str(co.cid), "entity_id": "doc:missing", "reference": "pi_1",
                                 "refund_id": "re_1", "transition": "applied", "cycle": 1, "amount_minor": 1000,
                                 "currency": "usd", "occurred_at": "2026-03-05T03:00:00+00:00"})
    assert await _listed(co) == ["adjustment -20.00 USD 2026-03-05", "refund -10.00 USD 2026-03-05",
                                 "refund_failure 10.00 USD 2026-03-05"]
    async with SessionLocal() as session:
        for key in ("stripe-refund:re_1:1:applied", "stripe-refund:re_1:1:reversed",
                    je_idempotency_key("dispute", "dp_1:funds_withdrawn", "c")):
            await emit_event(session, company_id=co.cid, entity_id="doc:missing", entity_type="doc",
                             event_type="doc.updated", data={"fields_changed": {}}, actor_id=None,
                             location_id=None, source="payment", idempotency_key=key)
        await session.commit()
    assert await _listed(co) == ["adjustment -20.00 USD 2026-03-05", "refund -10.00 USD 2026-03-05",
                                 "refund_failure 10.00 USD 2026-03-05"]
    assert (await _balance(co, stripe_bank), await _balance(co, operating)) == (0, 0)


async def test_a_manual_payments_free_text_reference_is_not_the_charges_posting(
        stripe_company, accounting_running, monkeypatch):
    """A cash payment whose free-text reference reads pi_9 is not the Stripe payment pi_9:
    the charge move of pi_9 has no posting here and stays listed for a person."""
    from celerp.db import SessionLocal
    from celerp_accounting.stripe_payouts import _source_entries

    co = stripe_company
    _stripe_bank, operating = await _setup(co, monkeypatch)
    body = {"doc_type": "invoice", "contact_id": "contact:1", "issue_date": "2026-03-05",
            "line_items": [{"name": "Work", "quantity": 1, "unit_price": 10.0, "line_total": 10.0}],
            "subtotal": 10.0, "tax": 0.0, "total": 10.0}
    r = await co.api.post("/docs", json=body, headers=co.headers)
    assert r.status_code == 200, r.text
    doc_id = r.json()["id"]
    assert (await co.api.post(f"/docs/{doc_id}/finalize", json={}, headers=co.headers)).status_code == 200
    r = await co.api.post(f"/docs/{doc_id}/payment", headers=co.headers, json={
        "amount": 10.0, "method": "cash", "payment_date": "2026-03-05",
        "bank_account": operating["chart_account_code"], "reference": "pi_9"})
    assert r.status_code == 200, r.text
    move = {**_move("txn_c", 1000, "charge", "ch_9"), "payment_intent": "pi_9"}
    async with SessionLocal() as session:
        assert await _source_entries(session, co.cid, move) is None
    co.relay.balance_transactions = [move]
    assert len(await _listed(co)) == 1


async def test_balance_move_not_posted_is_listed_until_marked(stripe_company, accounting_running, monkeypatch):
    from datetime import timedelta
    co = stripe_company
    stripe_bank, _operating = await _setup(co, monkeypatch)
    co.relay.balance_transactions = [balance_txn("txn_t", 9000, FEE, kind="topup"),
                                     {**balance_txn("txn_a", -700, FEE, kind="adjustment"), "source": "ch_1"}]

    first = await sync(co, "journals")
    await runs_earlier(co, timedelta(days=20))
    again = await sync(co, "journals")

    for result in (first, again):
        assert result.ok, reasons(result)
        assert sorted(e["label"] for e in result.attention) == [
            "adjustment -7.00 USD 2026-03-05", "topup 90.00 USD 2026-03-05"], result.attention
        assert all(e["signature"] == f"{e['id']}:{e['missing']}:{e['to_record']}" and e["move"]["id"] == e["id"] for e in result.attention)
    assert reasons(first)[0] in {_text("connectors.stripe_balance_unposted", kind=k) for k in ("topup", "adjustment")}
    assert await _balance(co, stripe_bank) == 0


async def test_balance_move_marked_reconciled_stays_marked_until_undone(
        stripe_company, accounting_running, monkeypatch):
    from datetime import timedelta
    co = stripe_company
    bank, _ = await _setup(co, monkeypatch)
    co.relay.balance_transactions = [balance_txn("txn_t", 9000, FEE, kind="topup")]
    assert (await sync(co, "journals")).ok
    await _by_hand(co, bank, 90.0)

    url, vals = _action(await _card(co), _text("connectors.attention_mark_reconciled"))
    assert url == "/settings/connectors/stripe/attention/txn_t/reconciled"
    marked = await co.ui.post(url, data=vals, headers={"HX-Request": "true"})
    assert marked.status_code == 200 and _text("connectors.stripe_balance_reconciled") in marked.text, marked.text

    await runs_earlier(co, timedelta(days=20))
    again = await sync(co, "journals")
    assert again.ok and [(e["id"], e.get("reconciled")) for e in again.attention] == [("txn_t", True)]

    undone = await co.ui.delete(url, headers={"HX-Request": "true"})
    assert undone.status_code == 200 and _text("connectors.attention_mark_reconciled") in undone.text
    after = await sync(co, "journals")
    assert [(e["id"], e.get("reconciled")) for e in after.attention] == [("txn_t", False)]


async def test_card_totals_the_listed_moves_not_yet_recorded_per_currency(
        stripe_company, accounting_running, monkeypatch):
    co = stripe_company
    bank, _ = await _setup(co, monkeypatch)
    co.relay.balance_transactions = [balance_txn("txn_t", 9000, FEE, kind="topup"),
                                     {**balance_txn("txn_a", -700, FEE, kind="adjustment"), "source": "ch_1"}]
    assert (await sync(co, "journals")).ok

    def total(n, amount):
        return _text("connectors.stripe_balance_unrecorded_total", n=n, total=amount, currency="USD")

    card = html.unescape(await _card(co))
    assert total(2, "83.00") in card, card
    await _by_hand(co, bank, 90.0)
    await _by_hand(co, bank, -7.0)
    url, vals = _action(await _card(co), _text("connectors.attention_mark_reconciled"))
    marked = html.unescape((await co.ui.post(url, data=vals, headers={"HX-Request": "true"})).text)
    left = total(1, "-7.00") if url.endswith("txn_t/reconciled") else total(1, "90.00")
    assert 'hx-swap-oob="true"' in marked and left in marked, marked
    assert left in html.unescape(await _card(co))


async def test_balance_move_mark_refused_for_a_move_not_waiting_on_a_person(
        stripe_company, accounting_running, monkeypatch):
    co = stripe_company
    await _setup(co, monkeypatch)
    assert (await _books(co, stripe_deposit_account=None)).status_code == 200
    co.relay.balance_transactions = [balance_txn("txn_f", -300, FEE, kind="stripe_fee")]
    assert (await sync(co, "journals")).ok
    not_listed = _text("connectors.stripe_balance_not_listed")
    for txn_id, status in (("txn_f", 409), ("txn_none", 404)):
        r = await co.api.post(f"/connectors/stripe/balance-moves/{txn_id}/reconciled",
                              headers=co.headers, json={"signature": txn_id})
        assert r.status_code == status and _message(r) == not_listed, r.text


async def test_balance_fee_refused_is_retried_from_what_was_kept(stripe_company, accounting_running, monkeypatch):
    co = stripe_company
    stripe_bank, _operating = await _setup(co, monkeypatch)
    assert (await _books(co, stripe_deposit_account=None)).status_code == 200
    co.relay.balance_transactions = [balance_txn("txn_f", -300, FEE, kind="stripe_fee"),
                                     balance_txn("txn_e", -200, FEE, currency="eur", kind="stripe_fee")]

    refused = await sync(co, "journals")
    assert refused.ok and reasons(refused) == [CHOOSE_BANKS, CHOOSE_BANKS], reasons(refused)
    assert all("signature" not in e and e["move"]["id"] == e["id"] for e in refused.attention)

    assert (await _books(co, stripe_deposit_account=stripe_bank["chart_account_code"])).status_code == 200
    co.relay.balance_transactions = []
    retried = await sync(co, "journals")
    assert retried.ok and retried.created == 1, reasons(retried)
    assert reasons(retried) == ["Fee in EUR, bank holds USD"]
    assert await _balance(co, stripe_bank) == -3.0


async def test_balance_fee_keeps_books_equal_to_stripe(stripe_company, accounting_running, monkeypatch):
    # Stripe holds 250.00 today after a 3.00 fee on 03-05, so 253.00 on the opening date.
    co = stripe_company
    stripe_bank, _operating = await _setup(co, monkeypatch)
    co.relay.balance = {"object": "balance", "available": [{"amount": 25000, "currency": "usd"}], "pending": []}
    co.relay.balance_transactions = [balance_txn("txn_f", -300, FEE, kind="stripe_fee")]
    assert (await sync(co, "journals")).ok
    url, vals = _action(await _card(co), SET_OPENING)
    assert (await co.ui.post(url, data=vals, headers={"HX-Request": "true"})).status_code == 200
    for day, stripe in (("2026-03-01", 253.0), ("2026-03-04", 253.0), ("2026-03-05", 250.0), (TODAY, 250.0)):
        assert await _balance(co, stripe_bank, day) == stripe, day


@pytest.mark.parametrize("notice_first", [False, True])
async def test_undoing_a_balance_move_mark_takes_back_the_fee_ask_it_made(
        stripe_company, accounting_running, monkeypatch, notice_first):
    """A mark asks the person for the move's fee (they recorded it with the move); its Undo takes
    that ask back, so a later fee report books the fee again, and a second mark asks again. A fee a
    notice already asked for stays asked: that notice was sent."""
    from celerp.db import SessionLocal
    from celerp.services.auto_je import ask_about_fee, fee_asked
    co = stripe_company
    bank, _ = await _setup(co, monkeypatch)
    co.relay.balance_transactions = [{**balance_txn("txn_t", 9000, FEE, kind="topup"), "amount": 9150, "fee": 150}]
    assert (await sync(co, "journals")).ok
    if notice_first:
        async with SessionLocal() as session:
            assert await ask_about_fee(session, co.cid, "txn_t", "notice") == "notice"
            await session.commit()
        assert (await sync(co, "journals")).ok  # the listing names the fee as the notice's
    # What the listing leaves to record by hand: the whole move, or all but the notice's fee.
    await _by_hand(co, bank, 91.5 if notice_first else 90.0)
    if notice_first:
        await _by_hand(co, bank, -1.5)

    async def asked():
        async with SessionLocal() as session:
            return await fee_asked(session, co.cid, "txn_t")

    url = "/connectors/stripe/balance-moves/txn_t/reconciled"
    expected = "notice" if notice_first else "listing"
    signature = "txn_t:9000:9150" if notice_first else "txn_t:9000:9000"
    for _ in range(2):
        assert (await co.api.post(url, headers=co.headers, json={"signature": signature})).status_code == 200
        assert await asked() == expected
        assert (await co.api.delete(url, headers=co.headers)).status_code == 200
        assert await asked() == ("notice" if notice_first else None)


# ── Another company's card payments on the account ──────────────────────────

async def test_a_payout_after_a_retired_company_moves_the_balance_carried_to_the_bank_with_no_sale(
        stripe_company, accounting_running, monkeypatch):
    """Company B took a 100.00 card payment on the account (5 March, still pending) and was then
    deleted, its payments closure retired at 12:00 on 8 March in the company's UTC+7. B is no
    longer named, so A syncs, but imports nothing from before 9 March: B's payment is part of
    the opening figure carried on the Stripe balance bank (Stripe's balance at the end of 8 March
    counts pending funds), and the 12 March payout that sweeps it moves that carried balance to
    the operating bank. No sale is booked for it and nothing is listed for a person to record."""
    co = stripe_company
    stripe_bank, operating = await _setup(co, monkeypatch)
    co.relay.context["payment_companies"] = []
    co.relay.context["import_not_before"] = "2026-03-08T05:00:00+00:00"
    co.relay.balance = {"object": "balance", "available": [], "pending": []}
    co.relay.balance_transactions = [
        {**balance_txn("txn_b", 10000, "2026-03-05T03:00:00"), "source": "pi_B", "payment_intent": "pi_B"},
        {**balance_txn("txn_po", -10000, "2026-03-12T03:00:00", kind="payout"), "source": "po_r"}]
    co.relay.add(payout("po_r", amount=10000, created="2026-03-12T03:00:00", arrival="2026-03-14T00:00:00"))

    answer = (await co.api.get("/connectors/stripe/opening-balance", headers=co.headers)).json()
    assert answer["date"] == "2026-03-08" and answer["balances"][0]["figure"] == "100.00", answer
    url, vals = _action(await _card(co), SET_OPENING)
    assert (await co.ui.post(url, data=vals, headers={"HX-Request": "true"})).status_code == 200
    moves = await sync(co, "journals")
    assert moves.ok, reasons(moves)
    assert moves.attention == []
    assert await _balance(co, stripe_bank, "2026-03-08") == 100.0
    assert await _balance(co, stripe_bank, "2026-03-12") == 0
    assert await _balance(co, operating, "2026-03-14") == 100.0
    assert await _balance(co, {"chart_account_code": "4100"}) == 0


async def test_another_companys_card_payments_keep_its_money_out_of_this_companys_books(
        stripe_company, accounting_running, monkeypatch):
    """Card payments for company B of the same installation go to the account company A syncs:
    A's sync of balance moves and payouts refuses with the reason, naming B, and books nothing
    of B's charge or the payout that sweeps it; the opening figure is refused with the same
    reason. With card payments for A only, the same sync books them."""
    from company_backup_support import company
    from celerp.connectors.execution import ExecutionRefused

    co = stripe_company
    stripe_bank, operating = await _setup(co, monkeypatch)
    other = await company(co.engine, co.user, "Harbour Studio", "harbour-marker")
    co.relay.context["payment_companies"] = sorted([co.cid, str(other)])
    co.relay.balance_transactions = [
        {**balance_txn("txn_b", 4000, "2026-03-10T03:00:00"), "source": "pi_B", "payment_intent": "pi_B"}]
    co.relay.add(payout("po_b", amount=4000, created="2026-03-12T03:00:00", arrival="2026-03-14T00:00:00"))

    with pytest.raises(ExecutionRefused) as refused:
        await sync(co, "journals")
    assert refused.value.reason == "account_shared"
    assert refused.value.detail["message_key"] == "connectors.account_shared"
    assert refused.value.detail["params"]["companies"] == "Harbour Studio"
    assert not co.relay.asked("/connectors/stripe/api")
    assert await _balance(co, stripe_bank, TODAY) == 0 and await _balance(co, operating, TODAY) == 0
    page = await co.ui.get("/settings/connectors/stripe")
    assert "Harbour Studio" in html.unescape(page.text)  # on the sync history and the account
    answer = (await co.api.get("/connectors/stripe/opening-balance", headers=co.headers)).json()
    assert answer["balances"] is None and "Harbour Studio" in answer["reason"]["message"]

    co.relay.context["payment_companies"] = [co.cid]
    result = await sync(co, "journals")
    assert result.ok, result.errors
    assert await _balance(co, operating, TODAY) == 40.0


def _stripe_oracle(co, start_day: str) -> str:
    """What Stripe held at the start of ``start_day``: its balance now less every balance move
    it lists from that day on."""
    held = sum(row["amount"] for part in ("available", "pending") for row in co.relay.balance[part])
    later = sum(t["amount"] for t in co.relay.balance_transactions
                if datetime.fromtimestamp(t["created"], timezone.utc) + timedelta(hours=7)
                >= datetime.fromisoformat(start_day).replace(tzinfo=timezone.utc))
    return f"{(held - later) / 100:.2f}"


@pytest.mark.parametrize("case", ["normal", "raised_start", "no_opening_date", "shared", "relay_down",
                                  "balance_down", "reading"])
async def test_opening_figure_answers_each_case_against_the_stripe_oracle(
        stripe_company, accounting_running, monkeypatch, case):
    """The opening figure route, case by case: with no opening balance date there is nothing
    to compare; while another company takes card payments on the account, or Stripe cannot be
    read, or its history is still being read, no figure is offered (with the reason where
    there is one); otherwise the figure is Stripe's balance at the end of the day before the
    import starts (the opening date, or the day a retired company's payments end), equal to
    the balance Stripe reports now less every move it lists from the import start on."""
    import httpx
    from celerp.connectors.stripe import BalanceReadUnfinished

    co = stripe_company
    stripe_bank, _operating = await _held_balance(co, monkeypatch)
    date, start_day = IMPORT_FROM, "2026-03-02"
    if case == "raised_start":
        co.relay.context["import_not_before"] = "2026-03-12T05:00:00+00:00"
        date, start_day = "2026-03-12", "2026-03-13"
    elif case == "no_opening_date":
        assert (await _books(co, opening_balance_date=None)).status_code == 200
    elif case == "shared":
        co.relay.context["payment_companies"] = [str(uuid.uuid4())]
    elif case == "relay_down":
        co.relay.answer = {"/tokens/stripe/context": httpx.Response(503)}
    elif case == "balance_down":
        co.relay.balance = None
    elif case == "reading":
        async def reading(_instant, _account):
            raise BalanceReadUnfinished(7)
        monkeypatch.setattr("celerp.connectors.stripe.balance_at", reading)

    r = await co.api.get("/connectors/stripe/opening-balance", headers=co.headers)
    assert r.status_code == 200, r.text
    answer = r.json()
    if case == "no_opening_date":
        assert answer == {"date": None, "balances": []}
        return
    assert answer["date"] == date, answer
    reason = (answer.get("reason") or {}).get("message_key")
    if case in ("normal", "raised_start"):
        (row,) = answer["balances"]
        assert row["figure"] == _stripe_oracle(co, start_day), answer
        assert row["currency"] == "USD" and row["bank_id"] == stripe_bank["id"]
        # The card payment the bank holds is on 10 March: after the normal start, so nothing
        # is carried; inside the raised start's figure, so the bank carries it and the
        # amount to set is the figure less it.
        carried = 40 if case == "raised_start" else 0
        assert row["books"] == f"{carried:.2f}"
        assert row["amount"] == f"{float(row['figure']) - carried:.2f}", answer
    else:
        assert answer["balances"] is None, answer
        assert reason == {"shared": "connectors.account_shared",
                          "reading": "connectors.stripe_balance_reading"}.get(case), answer
