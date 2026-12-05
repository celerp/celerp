"""A person's reconciled mark on a Stripe balance move is company data naming the hand journal
entry it rests on: it survives every move of the books (the same connection, a release and
reconnect, a replace from the company's own backup, a restore as a new company), its own Undo
clears it, and a void of the hand entry lists the move again, before or after the move. A mark
with no hand entry for the listed amount is refused with its way out and changes nothing."""
from __future__ import annotations

import sys
import uuid
from pathlib import Path

import pytest

_M = Path(__file__).resolve().parents[1] / "default_modules"
for _d in ("celerp-accounting", "celerp-subscriptions"):
    sys.path.insert(0, str(_M / _d / "tests"))
from company_backup_support import read, released_backup, restore, work_in  # noqa: E402
from migration_support import maker, real_client, real_engine  # noqa: E402,F401
from stripe_connector_support import balance_txn, stripe_company, stripe_relay, sync, turned_on  # noqa: E402,F401
from test_stripe_ledger_rebuild import accounting_running  # noqa: E402,F401
from test_stripe_payouts import FEE, _setup  # noqa: E402

pytestmark = pytest.mark.asyncio
TXN = "txn_mark"
URL = f"/connectors/stripe/balance-moves/{TXN}/reconciled"
MOVES = ("same", "reconnect", "replace", "new_company")
STATES = ("marked", "voided")


async def _entry(co) -> dict | None:
    r = await sync(co, "journals")
    return next((e for e in (r.attention or []) if e["id"] == TXN), None)


async def _hand_entry(co, bank, amount: float = 90.0) -> str:
    r = await co.api.post("/accounting/journal-entries", headers=co.headers, json={
        "ts": "2026-03-05", "memo": "Stripe top-up by hand", "idempotency_token": uuid.uuid4().hex,
        "entries": [{"account": bank["chart_account_code"], "debit": amount, "credit": 0.0},
                    {"account": "4100", "debit": 0.0, "credit": amount}]})
    assert r.status_code == 200, r.text
    body = r.json()
    return body.get("id") or body.get("je_id") or body.get("entity_id")


async def _into(co, cid) -> None:
    await work_in(co, cid)
    co.relay.company_id = co.cid


async def _move(co, move: str) -> None:
    if move == "reconnect":
        from celerp.connectors.ownership import release_connector_ownership
        async with maker(co.engine)() as s:
            await release_connector_ownership(s, co.cid, "stripe")
            await s.commit()
    elif move == "replace":
        body = (await read(co.api, co.tok, await released_backup(co))).json()
        r = await co.api.post("/company-backups/replace", headers=co.headers, json={
            "upload_token": body["upload_token"], "mode": "settings",
            "plan_fingerprint": body.get("plan_fingerprint"), "company_name": "Stripe Studio"})
        assert r.status_code in (200, 201), r.text[:200]
        await _into(co, r.json().get("company_id") or co.cid)
    elif move == "new_company":
        r = await restore(co.api, co.tok, await released_backup(co), mode="new_company")
        assert r.status_code == 201, r.text[:200]
        await _into(co, r.json()["company_id"])
    if move != "same":
        await turned_on(co)


async def _listed_topup(co, monkeypatch):
    bank, _ = await _setup(co, monkeypatch)
    co.relay.balance_transactions = [balance_txn(TXN, 9000, FEE, kind="topup")]
    e = await _entry(co)
    assert e is not None and not e.get("reconciled"), e
    return bank, e


@pytest.mark.parametrize("move", MOVES)
@pytest.mark.parametrize("state", STATES)
async def test_a_mark_moves_with_the_books_and_a_void_of_its_hand_entry_lists_the_move_again(
        stripe_company, accounting_running, monkeypatch, move, state):
    co = stripe_company
    bank, e = await _listed_topup(co, monkeypatch)
    je = await _hand_entry(co, bank)
    r = await co.api.post(URL, headers=co.headers, json={"signature": e["signature"]})
    assert r.status_code == 200, r.text
    assert (await _entry(co) or {}).get("reconciled") is True
    if state == "voided":
        r = await co.api.post(f"/accounting/journal-entries/{je}/void", headers=co.headers, json={"reason": "t"})
        assert r.status_code == 200, r.text[:200]
        e = await _entry(co)
        assert e is not None and not e.get("reconciled") and e["missing"] == 9000, e
    await _move(co, move)
    e = await _entry(co)
    if state == "voided":
        assert e is not None and not e.get("reconciled") and e["missing"] == 9000, e
        return
    assert e is not None and e.get("reconciled") is True and e["missing"] == 9000, e
    r = await co.api.delete(URL, headers=co.headers)
    assert r.status_code == 200, r.text[:200]
    e = await _entry(co)
    assert e is not None and not e.get("reconciled") and e["missing"] == 9000, e


async def test_a_mark_with_no_hand_entry_for_the_listed_amount_is_refused_with_its_way_out(
        stripe_company, accounting_running, monkeypatch):
    co = stripe_company
    bank, e = await _listed_topup(co, monkeypatch)
    await _hand_entry(co, bank, 40.0)  # another amount names nothing
    r = await co.api.post(URL, headers=co.headers, json={"signature": e["signature"]})
    assert r.status_code == 409, r.text[:200]
    detail = r.json().get("detail") or r.json()
    assert "connectors.stripe_balance_no_hand_entry" in str(detail), detail
    assert "90.00" in str(detail), detail
    e = await _entry(co)
    assert e is not None and not e.get("reconciled"), e
    await _hand_entry(co, bank)
    r = await co.api.post(URL, headers=co.headers, json={"signature": e["signature"]})
    assert r.status_code == 200, r.text
    assert (await _entry(co) or {}).get("reconciled") is True


async def test_one_hand_entry_carries_one_mark_only(stripe_company, accounting_running, monkeypatch):
    """Two moves of the same amount need two hand entries: the first mark names the only one."""
    co = stripe_company
    bank, _ = await _setup(co, monkeypatch)
    co.relay.balance_transactions = [balance_txn(TXN, 9000, FEE, kind="topup"),
                                     balance_txn("txn_twin", 9000, FEE, kind="topup")]
    listed = {x["id"]: x for x in (await sync(co, "journals")).attention or []}
    await _hand_entry(co, bank)
    r = await co.api.post(URL, headers=co.headers, json={"signature": listed[TXN]["signature"]})
    assert r.status_code == 200, r.text
    r = await co.api.post("/connectors/stripe/balance-moves/txn_twin/reconciled", headers=co.headers,
                          json={"signature": listed["txn_twin"]["signature"]})
    assert r.status_code == 409 and "stripe_balance_no_hand_entry" in r.text, r.text[:200]
