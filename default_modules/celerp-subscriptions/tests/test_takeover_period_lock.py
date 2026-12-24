"""A change of who bills under a period lock: the agreement write a Stripe change pairs with is
checked against the lock before Stripe is asked. Books locked over the day that write carries
leave Stripe untouched and the agreement as it was, and the refusal names the lock and its way
out (the confirm's and Settle now's answer, the subscriptions sync's attention line); a lock
that ends before that day changes nothing. Once the books reopen, the change the person
approved is made."""
from __future__ import annotations

import json

import pytest

from company_backup_support import company  # noqa: F401
from migration_support import maker, real_client, real_engine  # noqa: F401
from stripe_connector_support import agreement_of, stripe_company, stripe_relay, sync  # noqa: F401
from test_stripe_subscriptions import _imported, _on_day, _owner, _owner_of, subscriptions_running  # noqa: F401
from test_takeover_outcomes import _left_moving

pytestmark = pytest.mark.asyncio

DAY = "2026-03-15"
LOCKS = {"open": None, "covers": "2026-03-31", "before": "2026-02-28"}
BODY = {"take_over": {"owner": "celerp", "mode": "manual_due"}, "hand_back": {"owner": "stripe"}}
TARGET = {"take_over": "celerp", "hand_back": "stripe"}


def _writes(co) -> int:
    return len(co.relay.writes())


def _held(co) -> bool:
    return bool(co.relay.objects["sub_1"]["cancel_at_period_end"])


def _names_lock(detail: dict) -> bool:
    """The refusal, or one it carries (a bill the preview could not make), is the period lock with its page."""
    said = json.dumps(detail)
    return '"message_key": "error.period_locked"' in said and "/settings/accounting?tab=period-lock" in said


async def _lock(co, day):
    r = await co.api.post("/accounting/period-lock", headers=co.headers, json={"lock_date": day})
    assert r.status_code == 200, r.text


async def _confirm(co, eid, direction):
    shown = await _owner(co, eid, dry_run=True, **BODY[direction])
    if shown.status_code != 200:
        return shown
    return await _owner(co, eid, binding=shown.json()["binding"], **BODY[direction])


async def _settle_now(co, eid, direction):
    return await co.api.post(f"/subscriptions/{eid}/billing-owner/settle", headers=co.headers, json={})


async def _settle_moving(co, eid, direction):
    return await sync(co, "subscriptions")


def _refusal(answer) -> dict | None:
    """The refusal the operation answered with: an HTTP answer's detail, or the sync's attention line."""
    if hasattr(answer, "status_code"):
        return answer.json().get("detail") if 400 <= answer.status_code < 500 else None
    lines = [a for a in answer.attention or [] if a["id"] == "sub_1"]
    return lines[0]["reason"] if lines and not answer.ok else None


async def _summary(co) -> list[dict]:
    r = await co.api.get("/subscriptions/summary", headers=co.headers)
    assert r.status_code == 200, r.text
    return r.json()["rows"]


OPS = {"confirm": (_confirm, False), "settle_now": (_settle_now, True), "settle_moving": (_settle_moving, True)}


@pytest.mark.parametrize("lock", LOCKS)
@pytest.mark.parametrize("direction", BODY)
@pytest.mark.parametrize("op", OPS)
async def test_a_change_of_who_bills_is_checked_against_the_period_lock_before_stripe_is_asked(
        stripe_company, subscriptions_running, monkeypatch, op, direction, lock):
    co = stripe_company
    drive, moving_first = OPS[op]
    _on_day(monkeypatch, DAY)
    eid = (await _imported(co))["entity_id"]
    if direction == "hand_back":
        assert (await _confirm(co, eid, "take_over")).status_code == 200
    if moving_first:
        await _left_moving(co, monkeypatch, eid, applied=True, **BODY[direction])
    if LOCKS[lock]:
        await _lock(co, LOCKS[lock])
    writes, held, before = _writes(co), _held(co), _owner_of(await agreement_of(co, "sub_1"))
    answer = await drive(co, eid, direction)
    owner, target = _owner_of(await agreement_of(co, "sub_1")), TARGET[direction]
    if lock != "covers":
        assert (owner, _held(co)) == (target, target == "celerp")
        assert _refusal(answer) is None
        return
    assert (_writes(co) - writes, _held(co), owner) == (0, held, before)
    refusal = _refusal(answer)
    assert refusal is not None and _names_lock(refusal), refusal
    if moving_first:  # the change the lock holds is shown while it lasts, with the lock's way out
        held = [r for r in await _summary(co) if r["kind"] == "owner_change_held"]
        assert [r["entity_id"] for r in held] == [eid] and _names_lock(held[0]["refusal"]), held
    await _lock(co, None)
    assert [r for r in await _summary(co) if r["kind"] == "owner_change_held"] == []
    again = await drive(co, eid, direction)
    assert _refusal(again) is None
    assert (_owner_of(await agreement_of(co, "sub_1")), _held(co)) == (target, target == "celerp")
