# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: MIT
"""Who bills an agreement after Celerp takes its billing over from Stripe (the day Stripe bills until),
on every day: each state Stripe can be in (stopping first, stopping on that day, still billing
past it before or after it, or having billed past it and stopped) is run through the sync's
notice and the real hand-back admission. A notice is true on the day it is read, names Keep
billing in Stripe only when the hand-back is admitted, and the Stripe step it names leads to
the state it promises. Stripe billing past the day and then stopping is said once, and
recorded on the agreement."""
from __future__ import annotations

import sys
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from agreement_kit import bill_early  # noqa: E402

from migration_support import maker, real_client, real_engine  # noqa: E402,F401
from stripe_connector_support import (  # noqa: E402,F401  (fixtures)
    agreement_of, epoch, reason_text, stripe_company, stripe_relay, subscription, sync,
)
from test_stripe_subscriptions import (  # noqa: E402,F401
    APRIL, _imported, _on_day, _owner, _take_over, _until, subscriptions_running,
)

pytestmark = pytest.mark.asyncio

UNTIL = "2026-04-01"
UNTIL_READ = "1 Apr 2026"  # the day as a notice says it to an English reader
HAND_BACK = "Keep billing in Stripe"


async def _notices(co, ref: str) -> list[str]:
    result = await sync(co, "subscriptions")
    assert result.ok
    return [reason_text(a) for a in result.attention if ref in reason_text(a)]


async def _hand_back_admitted(co, eid: str) -> bool:
    return (await _owner(co, eid, owner="stripe", dry_run=True)).status_code == 200


def _stripe(co, **changes) -> None:
    """The subscription changes in Stripe now (as its dashboard or the API would)."""
    co.relay.change("customer.subscription.updated", {**co.relay.objects["sub_1"], **changes})


async def _taken_over(co, monkeypatch) -> tuple[str, str]:
    _on_day(monkeypatch, "2026-03-15")
    ag = await _imported(co)
    assert (await _take_over(co, ag["entity_id"])).status_code == 200
    assert _until(await agreement_of(co, "sub_1")) == UNTIL
    return ag["entity_id"], ag["ref_id"]


async def _check(co, eid: str, notices: list[str]) -> None:
    """Every notice names Keep billing in Stripe exactly when the real admission admits it."""
    admitted = await _hand_back_admitted(co, eid)
    for n in notices:
        assert (HAND_BACK in n) == admitted, (admitted, n)


async def test_stripe_ending_on_the_day_says_nothing(stripe_company, subscriptions_running, monkeypatch):
    co = stripe_company
    eid, ref = await _taken_over(co, monkeypatch)
    for day in ("2026-03-16", "2026-04-10"):
        _on_day(monkeypatch, day)
        assert await _notices(co, ref) == []


async def test_stripe_ending_first_names_the_gap_and_no_step(stripe_company, subscriptions_running, monkeypatch):
    co = stripe_company
    eid, ref = await _taken_over(co, monkeypatch)
    _on_day(monkeypatch, "2026-03-16")
    _stripe(co, cancel_at_period_end=False, cancel_at=epoch("2026-03-20T12:00:00"))
    for day in ("2026-03-16", "2026-04-10"):
        _on_day(monkeypatch, day)
        [n] = await _notices(co, ref)
        assert "20 Mar 2026" in n and UNTIL_READ in n and "nobody bills it" in n, n
        assert HAND_BACK not in n and "in Stripe" not in n, n


@pytest.mark.parametrize("celerp_billed", [False, True])
async def test_stripe_billing_past_the_day_before_it_names_steps_that_work(
        stripe_company, subscriptions_running, monkeypatch, celerp_billed):
    """Before the day, Stripe billing past it: Keep billing in Stripe is named only while the
    hand-back is admitted (a bill Celerp made in Stripe's period refuses it), and ending the
    subscription on the day in Stripe clears the notice."""
    co = stripe_company
    eid, ref = await _taken_over(co, monkeypatch)
    if celerp_billed:
        assert (await bill_early(co.api, co.headers, eid, str(uuid.uuid4()))).status_code == 200
    _on_day(monkeypatch, "2026-03-16")
    _stripe(co, cancel_at_period_end=False, cancel_at=None)
    [n] = await _notices(co, ref)
    assert f"after {UNTIL_READ}" in n and f"set the subscription to end on {UNTIL_READ} in Stripe" in n, n
    await _check(co, eid, [n])
    assert await _hand_back_admitted(co, eid) is not celerp_billed
    _stripe(co, cancel_at=epoch(f"{UNTIL}T00:00:00"))
    assert await _notices(co, ref) == []


async def test_stripe_still_billing_after_the_day_names_only_cancelling_in_stripe(
        stripe_company, subscriptions_running, monkeypatch):
    co = stripe_company
    eid, ref = await _taken_over(co, monkeypatch)
    _on_day(monkeypatch, "2026-04-10")
    co.relay.change("customer.subscription.updated", subscription(period=APRIL))
    [n] = await _notices(co, ref)
    assert f"since {UNTIL_READ}" in n and "cancel the subscription in Stripe" in n and "double charge" in n, n
    assert "end on" not in n, n
    await _check(co, eid, [n])
    assert not await _hand_back_admitted(co, eid)
    # The step it names: Stripe stops, so the notice says what happened instead.
    t = epoch("2026-04-10T12:00:00")
    _stripe(co, status="canceled", ended_at=t, canceled_at=t)
    [n] = await _notices(co, ref)
    assert "cancel the subscription" not in n and f"from {UNTIL_READ} to 10 Apr 2026" in n, n


async def test_stripe_billing_past_the_day_then_stopping_is_said_once(stripe_company, subscriptions_running,
                                                                     monkeypatch):
    """The probe's shape: Stripe kept billing after the day and is cancelled in Stripe on
    04-10. The next sync says Stripe billed from the day to its end and to check for a double
    charge, names no step (none is admitted then), records the end on the agreement, and later
    syncs say nothing more."""
    co = stripe_company
    eid, ref = await _taken_over(co, monkeypatch)
    _on_day(monkeypatch, "2026-04-10")
    t = epoch("2026-04-10T12:00:00")
    co.relay.change("customer.subscription.deleted", {
        **subscription(period=APRIL), "status": "canceled", "ended_at": t, "canceled_at": t})
    [n] = await _notices(co, ref)
    assert "keeps billing" not in n and f"from {UNTIL_READ} to 10 Apr 2026" in n and "double charge" in n, n
    assert HAND_BACK not in n and "cancel the subscription" not in n and "end on" not in n, n
    await _check(co, eid, [n])
    ag = await agreement_of(co, "sub_1")
    assert ag["stripe_ended"] == "2026-04-10" and _until(ag) == UNTIL
    for day in ("2026-04-10", "2026-04-20"):
        _on_day(monkeypatch, day)
        assert await _notices(co, ref) == []


@pytest.mark.parametrize("lang", ["de", "th"])
async def test_an_overlap_notice_reads_in_the_reader_s_language(stripe_company, subscriptions_running,
                                                               monkeypatch, lang):
    """The notice is kept as a keyed refusal with its agreement and days, so the connector card
    says it, and the step it names, in the reader's language."""
    from ui.i18n import language, refusal_text
    co = stripe_company
    _eid, ref = await _taken_over(co, monkeypatch)
    _on_day(monkeypatch, "2026-04-10")
    co.relay.change("customer.subscription.updated", subscription(period=APRIL))
    result = await sync(co, "subscriptions")
    [reason] = [a["reason"] for a in result.attention if ref in reason_text(a)]
    assert reason["message_key"] == "subscriptions.stripe_notice_both"
    assert reason["params"] == {"label": ref, "until": UNTIL}
    with language(lang):
        said = refusal_text(reason)
    assert ref in said and said != reason_text({"reason": reason}) and "{" not in said, said
