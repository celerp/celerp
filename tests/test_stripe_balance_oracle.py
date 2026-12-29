# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""The Stripe balance bank in the books follows Stripe's balance, whatever order Stripe's
moves and Celerp Connect's reports come in. A seeded run of random steps drives the real
imports: payments, refunds and their fee reports, dispute steps and fee reports delivered by
the relay, payouts and every other balance move read by the journals sync, cross-currency
payments refunded or disputed at another rate, charges whose fee comes in a currency the
payment's books cannot take or that are older than the import-from day, payouts turned off and
on, the first sync back to not completed and completed again, re-syncs, a ledger rebuild, and a
person who records a listed move by hand and marks it reconciled, and records every fee notice
by hand as it asks. Between every two steps one journals
sync fails: the Stripe balance bank setting is cleared, Accounting is off, or recording a move
raises.

After every step that ends in a journals sync (deliveries that arrived before it included),
Stripe's balance less what the books hold on the Stripe balance bank is exactly the sum of
what the sync lists as missing, over the moves no one marked reconciled. A move fully in the
books is not listed, and a listed move posts nothing of what it lists. A failed sync keeps
what each listed move's entry holds of its watch (recorded, the reconciled mark, the missing
amount and its signature), so the next sync judges it as if the failure never happened. While
no sync runs, every fee the books cannot take was told or posted; a told fee is never posted."""

from __future__ import annotations

import random
import uuid
from datetime import timedelta
from decimal import Decimal

import pytest

from company_backup_support import token
from connector_test_support import connected
from migration_support import auth, code_config, maker, real_client, real_engine  # noqa: F401
from stripe_connector_support import IMPORT_FROM, StripeRelay, epoch, sync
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


# What a person reads in a listed balance move's reason: a line naming an amount to record,
# a reason asking for the amount the move is listed with, and lines with no amount to record.
RECORD_LINE = frozenset({"connectors.stripe_balance_fee_record", "connectors.stripe_balance_rest_record"})
RECORD_LISTED = frozenset({"connectors.stripe_balance_unposted", "connectors.stripe_balance_posted_after_mark"})
NO_AMOUNT = frozenset({"connectors.stripe_balance_fee_noticed", "connectors.stripe_balance_then_mark"})
# The lines that ask about a move's fee: to record it, or that a notice asked for it.
FEE_LINE = frozenset({"connectors.stripe_balance_fee_record", "connectors.stripe_balance_fee_noticed"})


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
        self.payouts_on = True  # the connection's payouts direction (the balance sync with it)
        self.first_sync_done = True
        self.fee_of: dict[str, int] = {}  # charge balance transaction: its fee, minor units
        self.foreign: list[tuple[str, dict]] = []  # fee reports in a currency the books cannot take
        self.by_hand: set[str] = set()  # transactions whose fee notice a person recorded by hand
        self.fee_asked: dict[str, set[str]] = {}  # transaction: the listing lines that named its fee

    def _id(self, prefix: str) -> str:
        self.n += 1
        return f"{prefix}{self.n}"

    def _txn(self, kind: str, source: str, amount: int, fee: int, created: int | None = None, **extra) -> str:
        import time
        tid = self._id("txn_")
        self.relay.balance_transactions.append({
            "id": tid, "object": "balance_transaction", "type": kind, "source": source, "amount": amount,
            "fee": fee, "net": amount - fee, "currency": "usd", "created": created or int(time.time()), **extra})
        return tid

    def _report(self, *, later: bool) -> None:
        """The report the cloud just queued arrives now, or later."""
        d = self.cloud.deliveries.pop()
        (self.held if later else self.cloud.deliveries).append(d)

    def _when(self):
        self.day += 1
        return _at(self.day)

    async def charge(self, *, currency: str = "USD", stripe_rate: str = "1.1", later: bool = False,
                     fee_later: bool = False, inv: str | None = None, pi: str | None = None,
                     foreign_fee: bool = False, before_import: bool = False) -> None:
        """A customer pays an invoice; Stripe settles it into the USD balance at its rate. Its
        fee report may come in a currency the payment's books cannot take (*foreign_fee*), and
        the charge may be older than the connection's import-from day, so the balance sync
        never reads it (*before_import*)."""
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
        created = epoch(f"{IMPORT_FROM - timedelta(days=10)}T12:00:00") if before_import else None
        tid = self._txn("charge", self._id("ch_"), settled, fee, created=created, payment_intent=pi)
        self.fee_of[tid] = fee
        self.cloud.fees(self.a, inv, tid, self._when(), processor_minor=fee, platform_minor=0, reference=pi)
        if foreign_fee:
            self.cloud.deliveries[-1]["fees"]["currency"] = "gbp"
            self.foreign.append((tid, self.cloud.deliveries[-1]))
        self._report(later=fee_later)
        self.paid.append({"inv": inv, "pi": pi, "currency": currency, "rate": Decimal(rate), "left": 107000,
                          "refunds": [], "disputed": None})
        self.log.append(f"charge {currency} @{stripe_rate} later={later} fee_later={fee_later} "
                        f"foreign_fee={foreign_fee} before_import={before_import} {tid}")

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
        tid = self._txn("payout_failure" if status == "failed" else "payout_cancel", obj["id"], obj["amount"], 0)
        returned = next(t for t in self.relay.balance_transactions if t["id"] == tid)
        self.relay.change(f"payout.{status}", {**obj, "status": status, "failure_balance_transaction": returned})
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

    async def _by_hand(self, missing: int, memo: str) -> None:
        """A person records *missing* (minor units, signed as the bank moves) by hand between
        the Stripe balance bank and Online payment fees."""
        amount = float(Decimal(abs(missing)) / 100)
        other = await _fees(self.engine, self.a)
        lines = [{"account": BANK, "debit": amount, "credit": 0}, {"account": other, "debit": 0, "credit": amount}]
        if missing < 0:
            lines = [{**line, "debit": line["credit"], "credit": line["debit"]} for line in lines]
        r = await self.client.post("/accounting/journal-entries", headers=self.headers, json={
            "ts": "2026-12-01", "memo": memo, "idempotency_token": uuid.uuid4().hex, "entries": lines})
        assert r.status_code == 200, r.text

    def _to_record(self, entry: dict) -> int:
        """What a person records by hand for a listed move, doing exactly what its reason
        says and nothing it does not: each line naming an amount to record, that amount; a
        line naming a fee told by a notice, nothing (the notice asked for it); a reason with
        no line of its own, the amount the move is listed with. A reason the person cannot
        follow fails the run."""
        reasons = entry["reason"] if isinstance(entry["reason"], list) else [entry["reason"]]
        total = 0
        for reason in reasons:
            key, params = reason.get("message_key"), reason.get("params") or {}
            if key in RECORD_LINE:
                total += round(Decimal(params["amount"]) * 100)
            elif key in RECORD_LISTED:
                total += int(entry["missing"])
            else:
                assert key in NO_AMOUNT, (key, self.log)
            if key in FEE_LINE:
                self.fee_asked.setdefault(entry["id"], set()).add(key)
        return total

    async def mark(self, entry: dict) -> None:
        """A person records by hand on the Stripe balance bank what a listed move's reason
        asks them to record, then marks it."""
        missing = self._to_record(entry)
        if missing:
            await self._by_hand(missing, f"Stripe {entry['id']}")
        r = await self.client.post(f"/connectors/stripe/balance-moves/{entry['id']}/reconciled",
                                   headers=self.headers, json={"signature": entry["signature"]})
        assert r.status_code == 200, r.text
        reasons = entry["reason"] if isinstance(entry["reason"], list) else [entry["reason"]]
        if entry["move"].get("fee"):
            # A whole listed amount holds the move's fee: marking it recorded answers that ask.
            self.fee_asked.setdefault(entry["id"], set()).update(
                line["message_key"] for line in reasons if line.get("message_key") in RECORD_LISTED)
        self.log.append(f"mark {entry['id']} {missing}")

    @property
    def sync_runs(self) -> bool:
        """Whether a journals sync runs: payouts on and the first sync completed."""
        return self.payouts_on and self.first_sync_done

    async def follow_notices(self) -> None:
        """A person records every fee notice by hand, once, from the Stripe balance bank to
        Online payment fees, as the notice asks."""
        from sqlalchemy import select

        from celerp.models.notification import Notification
        async with maker(self.engine)() as s:
            told = [(n.i18n or {}).get("params", {}).get("transaction") for n in (await s.execute(
                select(Notification).where(Notification.company_id == self.a))).scalars()
                if (n.i18n or {}).get("title") == "notice.online_fee_failed.title"]
        for tid in told:
            if tid not in self.by_hand:
                assert tid in self.fee_of, (tid, self.log)
                assert "connectors.stripe_balance_fee_record" not in self.fee_asked.get(tid, ()), "\n".join(
                    [f"fee of {tid} asked by a notice after a listing asked to record it", *self.log])
                await self._by_hand(-self.fee_of[tid], f"Stripe fee {tid}")
                self.by_hand.add(tid)
                self.log.append(f"fee notice {tid} recorded by hand")

    async def _posted(self, tid: str) -> bool:
        from celerp.events.engine import find_event_by_idempotency
        from celerp.services.auto_je import stripe_balance_key
        async with maker(self.engine)() as s:
            return await find_event_by_idempotency(s, self.a, stripe_balance_key(tid)) is not None

    async def set_payouts(self, on: bool) -> None:
        from celerp.models.connector_config import ConnectorConfig
        from sqlalchemy import select
        async with maker(self.engine)() as s:
            cfg = await s.scalar(select(ConnectorConfig).where(ConnectorConfig.company_id == self.cid,
                                                               ConnectorConfig.connector == "stripe"))
            cfg.entity_directions = {**(cfg.entity_directions or {}), "payouts": "inbound" if on else "off"}
            await s.commit()
        self.payouts_on = on
        self.log.append(f"payouts {'on' if on else 'off'}")

    async def set_first_sync(self, done: bool) -> None:
        """The connection's first sync is completed, or back to not completed."""
        from sqlalchemy import delete, select

        from celerp.models.connector_config import ConnectorConfig
        from celerp.models.connector_first_sync import ConnectorFirstSync
        from connector_test_support import record_first_sync
        async with maker(self.engine)() as s:
            await s.execute(delete(ConnectorFirstSync).where(ConnectorFirstSync.company_id == self.cid,
                                                             ConnectorFirstSync.connector == "stripe"))
            cfg = await s.scalar(select(ConnectorConfig).where(ConnectorConfig.company_id == self.cid,
                                                               ConnectorConfig.connector == "stripe"))
            await record_first_sync(s, cfg, "completed" if done else "pending")
            await s.commit()
        self.first_sync_done = done
        self.log.append(f"first sync {'completed' if done else 'not completed'}")

    async def check(self) -> list[dict]:
        """Deliver what has arrived, run the journals sync and hold the books to Stripe. A fee
        the payment's books cannot take is booked once or reaches a person with its exact
        amount, whatever the payouts and first sync settings were when it arrived: told by a
        notice (then the sync, when it judges the charge, names it as the notice's and never
        posts it), listed by the sync with its own amount (then no notice asks for it again)
        or, delivered after the sync posted it, already in the books. The person follows what
        each notice and listing says, literally."""
        await self.cloud.deliver()
        await self.follow_notices()
        for tid, report in self.foreign:
            if report["acked"]:
                assert tid in self.by_hand or tid in self.fee_asked or await self._posted(tid), "\n".join(
                    [f"fee of {tid} neither told nor posted", *self.log])
        if not self.sync_runs:
            return []
        result = await sync(self, "journals")
        assert result.ok, (result.errors, self.log)
        listed = [e for e in result.attention or [] if str(e.get("id", "")).startswith("txn_")]
        self.listed = listed
        open_ = [e for e in listed if not e.get("reconciled")]
        books = await _balance(self.client, self.headers, BANK)
        missing = sum(self._to_record(e) for e in open_)
        for tid, lines in self.fee_asked.items():
            assert not (tid in self.by_hand and "connectors.stripe_balance_fee_record" in lines), "\n".join(
                [f"fee of {tid} told by a notice and listed to record again", *self.log])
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

        if not self.sync_runs:
            return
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
    monkeypatch.setattr("celerp.gateway.state.relay_session_headers", lambda: {"X-Session-Token": "test-session-token"})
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
    choices += ["charge_foreign_fee", "charge_eur_foreign_fee", "charge_before_import", "payouts", "first_sync"]
    act = rng.choice(choices)
    if act == "charge":
        await w.charge(later=later, fee_later=fee_later)
    elif act == "charge_foreign_fee":
        await w.charge(later=later, fee_later=fee_later, foreign_fee=True)
    elif act == "charge_before_import":
        # No sync reads a move older than the import-from day, so nothing lists it while one
        # of its reports is held back: they arrive with it.
        await w.charge(foreign_fee=rng.random() < 0.7, before_import=True)
    elif act == "payouts":
        await w.set_payouts(not w.payouts_on)
    elif act == "first_sync":
        await w.set_first_sync(not w.first_sync_done)
    elif act in ("charge_eur", "charge_eur_foreign_fee"):
        await w.charge(currency="EUR", stripe_rate=rng.choice(["1.1", "1.12"]), later=later, fee_later=fee_later,
                       foreign_fee=act == "charge_eur_foreign_fee")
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
        await w.set_payouts(True)
        await w.set_first_sync(True)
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


async def test_marking_a_whole_listed_charge_records_its_fee_as_asked_by_the_listing(real_engine, real_client,
                                                                                     monkeypatch):
    # The payment and its fee report (in a currency the books cannot take) both arrive late:
    # the sync lists the charge's whole amount, fee inside it. Marking it through the mark
    # route records the fee as asked by the listing, once, so when the reports arrive no notice
    # asks for the fee again and the books still end equal to Stripe.
    from sqlalchemy import text

    from celerp.services.auto_je import fee_asked, online_fee_notice_key
    w = await _world(0, real_client, real_engine, monkeypatch)
    try:
        await w.check()
        await w.charge(later=True, fee_later=True, foreign_fee=True)
        tid = list(w.fee_of)[-1]
        open_ = await w.check()
        assert [(e["id"], e["move"]["fee"], e["reason"]["message_key"]) for e in open_] == [
            (tid, 3133, "connectors.stripe_balance_unposted")], w.log
        async with maker(real_engine)() as s:
            assert await fee_asked(s, w.a, tid) is None
        await w.mark(open_[0])
        await w.arrive()
        for entry in await w.check():
            await w.mark(entry)
        assert await w.check() == []
        async with maker(real_engine)() as s:
            facts = (await s.execute(text(
                "SELECT event_type, data FROM ledger WHERE company_id = :c AND idempotency_key = :k"),
                {"c": str(w.a), "k": online_fee_notice_key(tid)})).all()
            notices = (await s.execute(text(
                "SELECT count(*) FROM notifications WHERE company_id = :c "
                "AND i18n->>'title' = 'notice.online_fee_failed.title'"), {"c": str(w.a)})).scalar()
        assert [(f[0], f[1]) for f in facts] == [("sys.online_fee.noticed", {"transaction_id": tid, "by": "listing"})]
        assert notices == 0 and tid not in w.by_hand, w.log
    finally:
        w.relay.__exit__(None, None, None)


async def test_a_payment_settled_after_import_from_for_an_invoice_from_before_it_is_listed_whole(
        real_engine, real_client, monkeypatch):
    # The invoice is older than import-from, so it is never imported and its payment never
    # posts; the payment settles after import-from, so its money is not in the opening figure
    # either. The sync lists the whole settled amount for a person to record, on every run
    # until they do, and the books then equal Stripe.
    w = await _world(0, real_client, real_engine, monkeypatch)
    try:
        await w.check()
        tid = w._txn("charge", w._id("ch_"), 107000, 3133, payment_intent=w._id("pi_"))
        for _ in range(2):
            open_ = await w.check()
            assert [(e["id"], e["missing"], e["reason"]["message_key"]) for e in open_] == [
                (tid, 107000 - 3133, "connectors.stripe_balance_unposted")], w.log
        assert not await w._posted(tid)
        await w.mark(open_[0])
        assert await w.check() == []
    finally:
        w.relay.__exit__(None, None, None)


async def _foreign_fee_charge(w: World, **kw) -> str:
    """A charge whose fee report, in a currency the payment's books cannot take, is held back."""
    await w.charge(fee_later=True, foreign_fee=True, **kw)
    return w.foreign[-1][0]


async def test_a_fee_told_while_payouts_are_off_is_listed_not_posted_when_they_come_back(
        real_engine, real_client, monkeypatch):
    # Told while payouts are off and recorded by hand from the notice; when payouts come
    # back the sync judges the charge from its last good run and lists the fee, never
    # posting it a second time.
    w = await _world(0, real_client, real_engine, monkeypatch)
    try:
        await w.check()
        await w.set_payouts(False)
        tid = await _foreign_fee_charge(w)
        await w.arrive()
        assert await w.check() == []
        assert tid in w.by_hand
        await w.set_payouts(True)
        open_ = await w.check()
        assert [(e["id"], int(e["missing"])) for e in open_] == [(tid, -3133)]
        assert not await w._posted(tid)
        await w.mark(open_[0])
        assert await w.check() == []
    finally:
        w.relay.__exit__(None, None, None)


@pytest.mark.parametrize("back_on", [False, True])
async def test_a_fee_delivered_while_payouts_are_on_is_told_when_they_then_go_off(
        back_on, real_engine, real_client, monkeypatch):
    # Delivered while the balance sync runs, then payouts go off before it judges the
    # charge: the fee is told all the same, and listed once payouts come back.
    w = await _world(0, real_client, real_engine, monkeypatch)
    try:
        await w.check()
        tid = await _foreign_fee_charge(w)
        await w.arrive()
        await w.cloud.deliver()
        await w.set_payouts(False)
        assert await w.check() == []
        assert tid in w.by_hand
        if back_on:
            await w.set_payouts(True)
            assert [(e["id"], int(e["missing"])) for e in await w.check()] == [(tid, -3133)]
    finally:
        w.relay.__exit__(None, None, None)


async def test_a_fee_on_a_charge_before_the_import_from_day_is_told(real_engine, real_client, monkeypatch):
    # The balance sync never reads a move older than the import-from day, so it never judges
    # the charge: its fee is told, and the books follow Stripe once it is recorded by hand.
    w = await _world(0, real_client, real_engine, monkeypatch)
    try:
        await w.check()
        tid = await _foreign_fee_charge(w, before_import=True)
        await w.arrive()
        assert await w.check() == []
        assert tid in w.by_hand and not await w._posted(tid)
    finally:
        w.relay.__exit__(None, None, None)


async def test_a_fee_delivered_before_the_first_sync_completes_is_told(real_engine, real_client, monkeypatch):
    # No sync runs before the first sync is completed: the fee is told, and listed when the
    # first sync completes and the sync judges the charge.
    w = await _world(0, real_client, real_engine, monkeypatch)
    try:
        await w.check()
        await w.set_first_sync(False)
        tid = await _foreign_fee_charge(w)
        await w.arrive()
        assert await w.check() == []
        assert tid in w.by_hand
        await w.set_first_sync(True)
        assert [(e["id"], int(e["missing"])) for e in await w.check()] == [(tid, -3133)]
    finally:
        w.relay.__exit__(None, None, None)


async def _fee_booked(w: World, tid: str) -> bool:
    from celerp.events.engine import find_event_by_idempotency
    from celerp.services.auto_je import online_fees_key
    async with maker(w.engine)() as s:
        return await find_event_by_idempotency(s, w.a, online_fees_key(tid)) is not None


@pytest.mark.parametrize("fee_currency", ["usd", "gbp"])
@pytest.mark.parametrize("payouts_at_arrival", [True, False])
@pytest.mark.parametrize("fee_first", [True, False])
async def test_a_charge_fee_is_recorded_once_whatever_its_currency_payouts_and_order(
        fee_currency, payouts_at_arrival, fee_first, real_engine, real_client, monkeypatch):
    # Each fee currency, with payouts on or off when the fee report arrives, the report
    # arriving before the balance sync judges the charge or after it posted the fee: the fee
    # is recorded exactly one way. A fee the books take is booked by its report, or posted by
    # the sync that judged the charge first; a fee they cannot take is told and then listed,
    # never posted, unless the sync had already posted it.
    w = await _world(0, real_client, real_engine, monkeypatch)
    try:
        await w.check()
        await w.charge(fee_later=True, foreign_fee=fee_currency == "gbp")
        tid = list(w.fee_of)[-1]
        if not fee_first:
            assert await w.check() == []
        await w.set_payouts(payouts_at_arrival)
        await w.arrive()
        await w.cloud.deliver()
        await w.follow_notices()
        await w.set_payouts(True)
        open_ = await w.check()
        ways = {"booked": await _fee_booked(w, tid), "posted": await w._posted(tid), "told": tid in w.by_hand}
        expected = "posted" if not fee_first else ("told" if fee_currency == "gbp" else "booked")
        assert [way for way, done in ways.items() if done] == [expected], (ways, w.log)
        assert [(e["id"], int(e["missing"])) for e in open_] == ([(tid, -3133)] if expected == "told" else [])
        # the listing names the fee as the notice's, so a person who recorded it from there only marks it
        assert [[r["message_key"] for r in e["reason"]] for e in open_] == (
            [["connectors.stripe_balance_fee_noticed", "connectors.stripe_balance_then_mark"]]
            if expected == "told" else [])
        for entry in open_:
            await w.mark(entry)
        assert await w.check() == []
    finally:
        w.relay.__exit__(None, None, None)


@pytest.mark.parametrize("payouts_at_arrival", [True, False])
@pytest.mark.parametrize("order", ["fee_first", "listed_first", "listed_and_marked_first", "posted_first"])
async def test_a_fee_the_books_cannot_take_on_a_charge_in_another_currency_is_asked_once_with_its_amount(
        order, payouts_at_arrival, real_engine, real_client, monkeypatch):
    # A EUR payment settled at Stripe's rate, its fee reported in a currency its books cannot
    # take. The fee report arrives before the sync judges the charge, after it listed it (the
    # person recording what the listing asks and marking it, or not yet), or after it posted
    # the fee (Stripe's rate equal to the books'), with payouts on or off when it arrives. The
    # fee is posted, told by a notice or listed with its own amount, exactly one of these, and
    # a person who does what each notice and listing says ends with the books equal to Stripe.
    w = await _world(0, real_client, real_engine, monkeypatch)
    try:
        await w.check()
        await w.charge(currency="EUR", stripe_rate="1.1" if order == "posted_first" else "1.12",
                       fee_later=True, foreign_fee=True)
        tid = list(w.fee_of)[-1]
        if order != "fee_first":
            open_ = await w.check()
            assert [e["id"] for e in open_] == ([] if order == "posted_first" else [tid]), w.log
            if order == "listed_and_marked_first":
                await w.mark(open_[0])
        await w.set_payouts(payouts_at_arrival)
        await w.arrive()
        await w.cloud.deliver()
        await w.follow_notices()
        await w.set_payouts(True)
        for entry in await w.check():
            await w.mark(entry)
        assert await w.check() == []
        ways = {"posted": await w._posted(tid), "told": tid in w.by_hand,
                "listed": "connectors.stripe_balance_fee_record" in w.fee_asked.get(tid, ())}
        assert sum(ways.values()) == 1, (ways, w.log)
    finally:
        w.relay.__exit__(None, None, None)
