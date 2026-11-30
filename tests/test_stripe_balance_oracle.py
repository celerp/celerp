# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""The Stripe balance bank in the books follows Stripe's balance, whatever order Stripe's
moves and Celerp Connect's reports come in. A seeded run of random steps drives the real
imports: payments, refunds and their fee reports, dispute steps and fee reports delivered by
the relay, payouts and every other balance move read by the journals sync, cross-currency
payments refunded or disputed at another rate, re-syncs, a ledger rebuild, and a person who
records a listed move by hand and marks it reconciled. Between every two steps one journals
sync fails: the Stripe balance bank setting is cleared, Accounting is off, or recording a move
raises.

After every step that ends in a journals sync (deliveries that arrived before it included),
Stripe's balance less what the books hold on the Stripe balance bank is exactly the sum of
what the sync lists as missing, over the moves no one marked reconciled. A move fully in the
books is not listed, and a listed move posts nothing of what it lists. A failed sync keeps
what each listed move's entry holds of its watch (recorded, the reconciled mark, the missing
amount and its signature), so the next sync judges it as if the failure never happened."""

from __future__ import annotations

import random
import uuid
from decimal import Decimal

import pytest

from company_backup_support import token
from connector_test_support import connected
from migration_support import auth, code_config, maker, real_client, real_engine  # noqa: F401
from stripe_connector_support import IMPORT_FROM, StripeRelay, sync
from test_company_reset_payments import BOOKS, _add_account, _company_settings, _harbor, _invoice, _paid
from test_helpers import mark_not_running, mark_running
from test_payment_disputes import BANK, _at, _DisputeCloud
from test_stripe_balance_carried import PAYOUT_BANK, _balance, _fees
from test_system_recovery_exact import _migration_history  # noqa: F401

pytestmark = pytest.mark.asyncio

EUR_BOOKS = {**BOOKS, "rate": "1.1"}
# How a journals sync can fail for a balance move.
FAILURES = ("bank_cleared", "accounting_off", "raises")
# What a balance move's entry keeps of its watch through any sync.
WATCH = ("recorded", "reconciled", "missing", "signature")


def _watch(attention) -> dict[str, tuple]:
    return {e["id"]: tuple(e.get(k) for k in WATCH)
            for e in attention or [] if str(e.get("id", "")).startswith("txn_")}


class World:
    """One company with a Stripe balance bank, the Stripe account behind the relay fake, and
    Celerp Connect's reports, some held back to arrive later."""

    def __init__(self, rng, client, engine, boss, a, headers, cloud, relay, monkeypatch):
        self.rng, self.client, self.engine, self.boss, self.a = rng, client, engine, boss, a
        self.headers, self.cloud, self.relay, self.mp = headers, cloud, relay, monkeypatch
        self.listed: list[dict] = []  # every balance move entry of the last journals sync
        self.n = 0
        self.day = 1
        self.held: list[dict] = []  # reports Celerp Connect has not delivered yet
        self.paid: list[dict] = []  # {inv, pi, currency, minor, rate, refunded, disputed}
        self.payouts: list[dict] = []
        self.log: list[str] = []

    def _id(self, prefix: str) -> str:
        self.n += 1
        return f"{prefix}{self.n}"

    def _txn(self, kind: str, source: str, amount: int, fee: int, **extra) -> str:
        import time
        tid = self._id("txn_")
        self.relay.balance_transactions.append({
            "id": tid, "object": "balance_transaction", "type": kind, "source": source, "amount": amount,
            "fee": fee, "net": amount - fee, "currency": "usd", "created": int(time.time()), **extra})
        return tid

    def _report(self, *, later: bool) -> None:
        """The report the cloud just queued arrives now, or later."""
        d = self.cloud.deliveries.pop()
        (self.held if later else self.cloud.deliveries).append(d)

    def _when(self):
        self.day += 1
        return _at(self.day)

    async def charge(self, *, currency: str = "USD", stripe_rate: str = "1.1", later: bool = False,
                     fee_later: bool = False, inv: str | None = None, pi: str | None = None) -> None:
        """A customer pays an invoice; Stripe settles it into the USD balance at its rate."""
        rate = "1.1" if currency == "EUR" else "1"
        if inv is None:
            inv = await _invoice(self.client, self.engine, self.boss, self.a, currency=currency,
                                 **({"conversion_rate": 1.1} if currency == "EUR" else {}))
            pi = self._id("pi_")
            self.cloud.pay(self.a, inv, pi, paid_at=self._when(), books=EUR_BOOKS if currency == "EUR" else BOOKS)
            if currency == "EUR":
                self.cloud.deliveries[-1]["currency"] = "eur"
            self._report(later=later)
        settled = round(107000 * Decimal(stripe_rate if currency == "EUR" else "1"))
        fee = 3133
        tid = self._txn("charge", self._id("ch_"), settled, fee, payment_intent=pi)
        self.cloud.fees(self.a, inv, tid, self._when(), processor_minor=fee, platform_minor=0, reference=pi)
        self._report(later=fee_later)
        self.paid.append({"inv": inv, "pi": pi, "currency": currency, "rate": Decimal(rate), "left": 107000,
                          "refunds": [], "disputed": None})
        self.log.append(f"charge {currency} @{stripe_rate} later={later} fee_later={fee_later}")

    async def refund(self, p: dict, *, minor: int, fee: int, stripe_rate: str = "1.1", later: bool = False,
                     fee_later: bool = False, refund_id: str | None = None) -> None:
        refund_id = refund_id or self._id("re_")
        settled = round(minor * Decimal(stripe_rate if p["currency"] == "EUR" else "1"))
        self.cloud.refund(self.a, p["inv"], refund_id, minor, self._when(), reference=p["pi"],
                          books=EUR_BOOKS if p["currency"] == "EUR" else BOOKS)
        if p["currency"] == "EUR":
            self.cloud.deliveries[-1]["currency"] = "eur"
        self._report(later=later)
        tid = self._txn("refund", refund_id, -settled, fee)
        if fee:
            # The relay reports a refund's own fee against its balance transaction.
            self.cloud.fees(self.a, p["inv"], tid, self._when(), processor_minor=fee, platform_minor=0,
                            reference=p["pi"])
            self._report(later=fee_later)
        p["left"] -= minor
        p["refunds"].append({"id": refund_id, "minor": minor, "settled": settled, "failed": False})
        self.log.append(f"refund {minor} fee={fee} @{stripe_rate} later={later} fee_later={fee_later}")

    async def refund_failure(self, p: dict, r: dict, *, later: bool = False) -> None:
        self.cloud.refund(self.a, p["inv"], r["id"], r["minor"], self._when(), reference=p["pi"],
                          transition="reversed", books=EUR_BOOKS if p["currency"] == "EUR" else BOOKS)
        if p["currency"] == "EUR":
            self.cloud.deliveries[-1]["currency"] = "eur"
        self._report(later=later)
        self._txn("refund_failure", r["id"], r["settled"], 0)
        r["failed"] = True
        p["left"] += r["minor"]
        self.log.append(f"refund_failure later={later}")

    async def dispute(self, p: dict, state: str, *, stripe_rate: str = "1.1", outcome: str | None = None,
                      later: bool = False) -> None:
        dp = p["disputed"] or {"id": self._id("dp_"), "steps": []}
        p["disputed"] = dp
        self.cloud.dispute(self.a, p["inv"], state, self._when(), outcome=outcome, dispute_id=dp["id"],
                           reference=p["pi"], amount_minor=107000,
                           currency="eur" if p["currency"] == "EUR" else "usd")
        if p["currency"] == "EUR":
            self.cloud.deliveries[-1]["context"] = EUR_BOOKS
        self._report(later=later)
        settled = round(107000 * Decimal(stripe_rate if p["currency"] == "EUR" else "1"))
        if state == "funds_withdrawn":
            self._txn("adjustment", dp["id"], -settled, 1500)
        elif state == "funds_reinstated":
            self._txn("adjustment", dp["id"], settled, 0)
        dp["steps"].append(state)
        self.log.append(f"dispute {state} {outcome or ''} later={later}")

    def stripe_balance(self) -> int:
        return sum(int(t["net"]) for t in self.relay.balance_transactions)

    async def payout(self, *, minor: int, instant_fee: int) -> None:
        import time
        po = self._id("po_")
        now = int(time.time())
        obj = {"id": po, "object": "payout", "amount": minor, "currency": "usd", "status": "paid",
               "arrival_date": now, "created": now}
        self.relay.add(obj)
        self._txn("payout", po, -minor, instant_fee)
        self.payouts.append(obj)
        self.log.append(f"payout {minor} fee={instant_fee}")

    async def payout_back(self, obj: dict, status: str) -> None:
        self.relay.change(f"payout.{status}", {**obj, "status": status})
        self._txn("payout_failure" if status == "failed" else "payout_cancel", obj["id"], obj["amount"], 0)
        obj["status"] = status
        self.log.append(f"payout {status}")

    async def stripe_fee(self) -> None:
        self._txn("stripe_fee", "", -999, 0)
        self.log.append("stripe_fee")

    async def arrive(self, some: bool = False) -> None:
        """Held reports arrive: all, or a random part of them."""
        arriving = [d for d in self.held if not some or self.rng.random() < 0.5]
        self.held = [d for d in self.held if d not in arriving]
        self.cloud.deliveries.extend(arriving)
        self.log.append(f"arrive {len(arriving)}")

    async def rebuild(self) -> None:
        from celerp.projections.engine import ProjectionEngine
        from celerp.services.company_lock import lock_company
        async with maker(self.engine)() as s:
            await lock_company(s, self.a)
            await ProjectionEngine.rebuild(s, company_id=self.a)
            await s.commit()
        self.log.append("rebuild")

    async def mark(self, entry: dict) -> None:
        """A person records a listed move by hand on the Stripe balance bank, then marks it."""
        missing = int(entry["missing"])
        amount = float(Decimal(abs(missing)) / 100)
        other = await _fees(self.engine, self.a)
        lines = [{"account": BANK, "debit": amount, "credit": 0}, {"account": other, "debit": 0, "credit": amount}]
        if missing < 0:
            lines = [{**line, "debit": line["credit"], "credit": line["debit"]} for line in lines]
        r = await self.client.post("/accounting/journal-entries", headers=self.headers, json={
            "ts": "2026-12-01", "memo": f"Stripe {entry['id']}", "idempotency_token": uuid.uuid4().hex,
            "entries": lines})
        assert r.status_code == 200, r.text
        r = await self.client.post(f"/connectors/stripe/balance-moves/{entry['id']}/reconciled",
                                   headers=self.headers, json={"signature": entry["signature"]})
        assert r.status_code == 200, r.text
        self.log.append(f"mark {entry['id']} {missing}")

    async def check(self) -> list[dict]:
        """Deliver what has arrived, run the journals sync and hold the books to Stripe."""
        await self.cloud.deliver()
        result = await sync(self, "journals")
        assert result.ok, (result.errors, self.log)
        listed = [e for e in result.attention or [] if str(e.get("id", "")).startswith("txn_")]
        self.listed = listed
        open_ = [e for e in listed if not e.get("reconciled")]
        books = await _balance(self.client, self.headers, BANK)
        missing = sum(int(e["missing"]) for e in open_)
        assert Decimal(self.stripe_balance() - missing) / 100 == books, "\n".join([
            f"stripe {self.stripe_balance()} books {books}",
            *(f"listed {e['id']} missing={e.get('missing')} reason={e.get('reason')} move={e['move']}"
              for e in open_), *self.log])
        return open_

    async def fail(self, kind: str) -> None:
        """One journals sync fails for every balance move, then the failure clears. Each move
        listed before keeps its watch through it."""
        from celerp.connectors import upsert
        from test_company_reset_payments import _company_settings

        before = _watch(self.listed)
        with self.mp.context() as mp:
            if kind == "bank_cleared":
                await _company_settings(self.engine, self.a, stripe_deposit_account="")
            elif kind == "accounting_off":
                mark_not_running(mp, "celerp-accounting")
            else:
                async def raises(*_a, **_k):
                    raise RuntimeError("injected")
                mp.setattr(upsert, "record_stripe_balance_move", raises)
            result = await sync(self, "journals")
            if kind == "bank_cleared":
                await _company_settings(self.engine, self.a, stripe_deposit_account=BANK)
        assert result.ok, (result.errors, self.log)
        after = _watch(result.attention)
        self.log.append(f"failed sync {kind}")
        assert {k: after.get(k) for k in before} == before, "\n".join([f"before {before}", f"after {after}", *self.log])

    @property
    def cid(self) -> str:
        return str(self.a)


async def _world(seed, client, engine, monkeypatch) -> World:
    """The company of test_stripe_balance_carried (a 1,070.00 USD invoice paid online into the
    Stripe balance bank) with Stripe sync on, the relay fake answering for its account."""
    from celerp.gateway import state as gw_state
    from celerp_accounting.models import BankAccount
    monkeypatch.setattr("celerp.gateway.state.relay_http_url", lambda: "https://relay.test")
    monkeypatch.setattr("celerp.gateway.state.relay_session_headers", lambda: {})
    monkeypatch.setattr("celerp.services.payments.payments_enabled", lambda: True)
    gw_state.set_session_token("test-session-token")
    mark_running(monkeypatch, "celerp-accounting", "celerp-subscriptions")
    boss, a, _b = await _harbor(engine)
    async with maker(engine)() as s:
        s.add(BankAccount(id=uuid.uuid4(), company_id=a, chart_account_code=BANK, bank_name="Stripe balance",
                          account_number="", bank_type="checking", currency="USD", opening_balance=0.0))
        await s.commit()
    await _add_account(engine, a, PAYOUT_BANK)
    await _company_settings(engine, a, stripe_deposit_account=BANK, stripe_payout_bank=PAYOUT_BANK)
    await connected(str(a), "stripe", {"invoices": "inbound", "subscriptions": "inbound", "payouts": "inbound"},
                    first_sync="completed", orders_from=IMPORT_FROM)
    relay = StripeRelay().__enter__()
    relay.company_id = str(a)
    w = World(random.Random(seed), client, engine, boss, a, auth(await token(engine, boss, a)),
              _DisputeCloud(monkeypatch, engine), relay, monkeypatch)
    inv = await _invoice(client, engine, boss, a)
    w.cloud.pay(a, inv, "pi_1", paid_at=_at(0), books=BOOKS)
    await w.cloud.deliver()
    assert await _paid(engine, inv) == [("pi_1", 1070.0)]
    await w.charge(inv=inv, pi="pi_1")
    return w


async def _step(w: World, open_: list[dict]) -> None:
    rng = w.rng
    later = rng.random() < 0.3
    fee_later = rng.random() < 0.4
    refundable = [p for p in w.paid if p["left"] >= 20000 and not p["disputed"]]
    failable = [(p, r) for p in w.paid for r in p["refunds"] if not r["failed"]]
    # Stripe opens at most one dispute on a charge.
    disputable = [p for p in w.paid if not p["refunds"] and not p["disputed"] and p["left"] == 107000]
    disputes = [p for p in w.paid if p["disputed"] and "closed" not in p["disputed"]["steps"]]
    paid_out = [o for o in w.payouts if o["status"] == "paid"]
    choices = ["charge", "charge_eur", "stripe_fee", "arrive", "arrive_some", "resync", "rebuild"]
    choices += ["refund"] * 2 * bool(refundable) + ["refund_failure"] * bool(failable)
    choices += ["dispute"] * bool(disputable) + ["dispute_next"] * 2 * bool(disputes)
    choices += ["payout"] * (w.stripe_balance() > 60000) + ["payout_back"] * bool(paid_out)
    choices += ["mark"] * bool(open_)
    act = rng.choice(choices)
    if act == "charge":
        await w.charge(later=later, fee_later=fee_later)
    elif act == "charge_eur":
        await w.charge(currency="EUR", stripe_rate=rng.choice(["1.1", "1.12"]), later=later, fee_later=fee_later)
    elif act == "refund":
        await w.refund(rng.choice(refundable), minor=rng.choice([20000, 5000]), fee=rng.choice([0, 150]),
                       stripe_rate=rng.choice(["1.1", "1.08"]), later=later, fee_later=fee_later)
    elif act == "refund_failure":
        await w.refund_failure(*rng.choice(failable), later=later)
    elif act == "dispute":
        p = rng.choice(disputable)
        await w.dispute(p, "created", later=later)
        await w.dispute(p, "funds_withdrawn", stripe_rate=rng.choice(["1.1", "1.08"]), later=later)
    elif act == "dispute_next":
        p = rng.choice(disputes)
        steps = p["disputed"]["steps"]
        if "funds_reinstated" not in steps and rng.random() < 0.5:
            await w.dispute(p, "funds_reinstated", stripe_rate=rng.choice(["1.1", "1.08"]), later=later)
            await w.dispute(p, "closed", outcome="won", later=later)
        else:
            await w.dispute(p, "closed", outcome="lost", later=later)
    elif act == "payout":
        await w.payout(minor=50000, instant_fee=rng.choice([0, 750]))
    elif act == "payout_back":
        await w.payout_back(rng.choice(paid_out), rng.choice(["failed", "canceled"]))
    elif act == "stripe_fee":
        await w.stripe_fee()
    elif act in ("arrive", "arrive_some"):
        await w.arrive(some=act == "arrive_some")
    elif act == "rebuild":
        await w.rebuild()
    elif act == "mark":
        await w.mark(rng.choice(open_))


@pytest.mark.parametrize("seed", [1, 2, 3, 4, 5, 6, 14, 31])
async def test_the_stripe_bank_follows_stripe_through_random_steps(seed, real_engine, real_client, monkeypatch):
    w = await _world(seed, real_client, real_engine, monkeypatch)
    try:
        open_ = await w.check()
        failures = random.Random(-seed)  # apart from the steps' own draws, so a seed keeps its steps
        for _ in range(12):
            await w.fail(failures.choice(FAILURES))
            await _step(w, open_)
            open_ = await w.check()
        await w.arrive()
        open_ = await w.check()
        # Every report delivered: nothing in the books' own reach stays listed but a move
        # whose amount the books cannot match.
        await w.rebuild()
        await w.check()
    finally:
        w.relay.__exit__(None, None, None)


async def test_a_refund_whose_fee_the_relay_reports_moves_the_bank_by_its_net_once(real_engine, real_client,
                                                                                   monkeypatch):
    # The relay reports the refund transaction's own fee before the balance sync reads it.
    w = await _world(0, real_client, real_engine, monkeypatch)
    try:
        await w.check()
        await w.refund(w.paid[0], minor=20000, fee=150)
        assert await w.check() == []
    finally:
        w.relay.__exit__(None, None, None)


@pytest.mark.parametrize("failure", FAILURES)
async def test_a_marked_move_stays_watched_through_a_failed_sync(failure, real_engine, real_client, monkeypatch):
    # Listed, recorded by hand and marked; then one journals sync fails for it. When the
    # refund then arrives the books hold it twice, and the sync still says so.
    w = await _world(0, real_client, real_engine, monkeypatch)
    try:
        await w.check()
        await w.refund(w.paid[0], minor=20000, fee=0, later=True)
        open_ = await w.check()
        await w.mark(open_[0])
        assert await w.check() == []
        await w.fail(failure)
        assert await w.check() == []
        await w.arrive()
        again = await w.check()
        assert [int(e["missing"]) for e in again] == [20000]
    finally:
        w.relay.__exit__(None, None, None)


async def test_a_marked_move_whose_source_posts_afterwards_is_listed_again(real_engine, real_client,
                                                                           monkeypatch):
    # The refund leaves Stripe before Celerp Connect reports it: listed, recorded by hand and
    # marked. When the refund then arrives the books hold it twice, and the sync says so.
    w = await _world(0, real_client, real_engine, monkeypatch)
    try:
        await w.check()
        await w.refund(w.paid[0], minor=20000, fee=0, later=True)
        open_ = await w.check()
        assert [e["move"]["source"] for e in open_] == [w.paid[0]["refunds"][0]["id"]]
        await w.mark(open_[0])
        assert await w.check() == []
        await w.arrive()
        again = await w.check()
        assert [int(e["missing"]) for e in again] == [20000]
    finally:
        w.relay.__exit__(None, None, None)
