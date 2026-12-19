# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: MIT
"""Bill from Celerp when the confirm's own world moves under it: Stripe now bills the agreement on
terms Celerp cannot schedule, Stripe's terms change between the confirm's read and its write, or
the final commit lands while both its answer and the look-up of it are lost, or Stripe does not
apply the confirm's change. Each case states what Stripe was asked (the relay stand-in's writes), what
Stripe holds, the agreement's owner and the recorded change of who bills."""
from __future__ import annotations

import asyncio
import json
import re
import uuid
from datetime import date, timedelta

import httpx
import pytest

from migration_support import maker, real_client, real_engine  # noqa: F401
from stripe_connector_support import agreement_of, epoch, stripe_company, stripe_relay, subscription, sync  # noqa: F401
from test_stripe_subscriptions import (  # noqa: F401
    _owner_of, _until, _code, _imported, _on_day, _owner, _preview, _reprice, subscriptions_running,
    _cut_off_after_stripe, _hand_back, _left_as, _left_for_a_person, _settle, _shown, _take_over,
)

pytestmark = pytest.mark.asyncio


def _asked(co) -> list[bool]:
    """Whether each write made to Stripe asked it to end the subscription at its period end, in order."""
    return [w["cancel"] for w in co.relay.writes()]


async def test_stripe_terms_celerp_cannot_schedule_refuse_the_takeover_before_stripe_is_asked(
        stripe_company, subscriptions_running, monkeypatch):
    """The subscription's price is metered in Stripe since the import: Celerp has no schedule for
    it, so the preview refuses with the schedule's way out (409), never a server error, and
    nothing is asked of Stripe."""
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    eid = (await _imported(co))["entity_id"]
    co.relay.objects["sub_1"]["items"]["data"][0]["price"]["recurring"]["usage_type"] = "metered"
    co.relay.change("customer.subscription.updated", co.relay.objects["sub_1"])

    r = await _owner(co, eid, dry_run=True, owner="celerp", mode="manual_due")

    assert r.status_code == 409, r.text
    assert _code(r) == "subscriptions.err_takeover_schedule_differs"
    assert _asked(co) == []
    assert _owner_of(await agreement_of(co, "sub_1")) == "stripe"


async def test_terms_stripe_changed_between_the_confirms_read_and_its_write_refuse_and_wait_for_a_person(
        stripe_company, subscriptions_running, monkeypatch):
    """Stripe's quantity changes after the confirm read it and before its write lands: the write's
    answer carries the new terms, so the confirm refuses (409) and writes nothing more to Stripe.
    Stripe holds the write, so the change stays moving until a person, having checked Stripe,
    says Stripe bills it."""
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    eid = (await _imported(co))["entity_id"]
    shown = await _preview(co, eid, owner="celerp", mode="manual_due")
    real = co.relay._cancel

    def cancel(request, sub_id):
        body = json.loads(request.content)
        if not body["preview"]:
            _reprice(co, quantity=3)
        return real(request, sub_id)
    monkeypatch.setattr(co.relay, "_cancel", cancel)

    r = await _owner(co, eid, owner="celerp", mode="manual_due", binding=shown["binding"])

    assert r.status_code == 409, r.text
    assert _code(r) == "subscriptions.err_takeover_terms_differ"
    assert _asked(co) == [True]
    assert co.relay.objects["sub_1"]["cancel_at_period_end"] is True
    co.relay.objects["sub_1"].update(cancel_at_period_end=False, cancel_at=None)  # the person's fix in Stripe
    ag = await _left_for_a_person(co, eid, "stripe")
    assert not _until(ag) and _owner_of(ag) == "stripe" and _asked(co) == [True]


@pytest.mark.parametrize("edit, refused", [({"notes": "edited meanwhile"}, False), ({"shipping": 5.0}, True)])
async def test_an_agreement_changed_by_someone_else_while_stripe_wrote_is_checked_against_the_approved_preview(
        stripe_company, subscriptions_running, monkeypatch, edit, refused):
    """Someone else edits the agreement while Stripe applies the confirm's write: Stripe's terms
    still match, so the move settles on the preview it approved. An edit that changes the first
    bill Celerp would send refuses the confirm (409) and writes nothing more to Stripe, the change
    moving until a person says who bills it; one that does not (its notes) is kept and the
    takeover is made."""
    from celerp_subscriptions import billing, takeover
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    eid = (await _imported(co))["entity_id"]
    shown = await _preview(co, eid, owner="celerp", mode="manual_due")
    real = takeover._stripe

    async def stripe(*args, preview, **kwargs):
        answer = await real(*args, preview=preview, **kwargs)
        if not preview:
            async with maker(co.engine)() as s:
                await billing.write_agreement(s, uuid.UUID(co.cid), eid, edit, None)
                await s.commit()
        return answer
    monkeypatch.setattr(takeover, "_stripe", stripe)

    r = await _owner(co, eid, owner="celerp", mode="manual_due", binding=shown["binding"])

    ag = await agreement_of(co, "sub_1")
    assert all(ag[k] == v for k, v in edit.items())
    if not refused:
        assert r.status_code == 200 and _owner_of(ag) == "celerp" and _asked(co) == [True], r.text
        return
    assert r.status_code == 409, r.text
    assert _code(r) == "subscriptions.err_takeover_preview_differs"
    assert _asked(co) == [True] and co.relay.objects["sub_1"]["cancel_at_period_end"] is True
    co.relay.objects["sub_1"].update(cancel_at_period_end=False, cancel_at=None)  # the person's fix in Stripe
    ag = await _left_for_a_person(co, eid, "stripe")
    assert not _until(ag) and _owner_of(ag) == "stripe" and _asked(co) == [True]


async def test_a_landed_commit_whose_answer_and_look_up_are_both_lost_is_kept_and_answered_on_retry(
        stripe_company, subscriptions_running, monkeypatch):
    """The final commit lands, its answer is lost, and the look-up of it fails too: Stripe is not
    written to again, the change stands as done, and the retry under the same key answers the takeover
    without asking Stripe again."""
    from sqlalchemy.ext.asyncio import AsyncSession
    from celerp_subscriptions import takeover
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    eid = (await _imported(co))["entity_id"]
    shown = await _preview(co, eid, owner="celerp", mode="manual_due")
    real_commit, real_find, real_final = AsyncSession.commit, takeover.find_event_by_idempotency, takeover._write_made

    async def lost(self):
        await real_commit(self)
        if co.relay.writes():
            monkeypatch.setattr(AsyncSession, "commit", real_commit)
            raise ConnectionResetError("the commit's answer was lost")

    async def find_fails(*a, **k):
        monkeypatch.setattr(takeover, "find_event_by_idempotency", real_find)
        raise ConnectionResetError("the database went away")

    async def final(*a, **k):
        monkeypatch.setattr(takeover, "find_event_by_idempotency", find_fails)
        return await real_final(*a, **k)
    monkeypatch.setattr(AsyncSession, "commit", lost)
    monkeypatch.setattr(takeover, "_write_made", final)
    key = str(uuid.uuid4())

    with pytest.raises(ConnectionResetError):
        await _owner(co, eid, owner="celerp", mode="manual_due", binding=shown["binding"], request_key=key)
    monkeypatch.setattr(takeover, "_write_made", real_final)

    assert _asked(co) == [True]
    assert co.relay.objects["sub_1"]["cancel_at_period_end"] is True
    ag = await agreement_of(co, "sub_1")
    assert _until(ag) and _owner_of(ag) == "celerp"

    again = await _owner(co, eid, owner="celerp", mode="manual_due", binding=shown["binding"], request_key=key)

    assert again.status_code == 200, again.text
    assert again.json()["stripe_until"] == _until(ag) and again.json()["owner"] == "celerp"
    assert _asked(co) == [True]


async def test_a_takeover_stripe_already_held_whose_commit_was_cut_off_is_answered_as_made_on_retry(
        stripe_company, subscriptions_running, monkeypatch):
    """Stripe already ends the subscription at the period end when the takeover is previewed: the
    confirm reads Stripe instead of writing it again, and the request is cut off before its
    commit. The retry under the same key finds Stripe holding what was asked and answers the
    takeover as made, never that Stripe did not apply it, and Stripe is never written."""
    import asyncio
    from sqlalchemy.ext.asyncio import AsyncSession
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    eid = (await _imported(co))["entity_id"]
    co.relay.objects["sub_1"]["cancel_at_period_end"] = True
    shown = await _preview(co, eid, owner="celerp", mode="manual_due")
    real_commit = AsyncSession.commit
    asked = len(co.relay.cancels)

    async def cut_off(self):
        if len(co.relay.cancels) >= asked + 2:  # the confirm's preview, then its read for the write
            monkeypatch.setattr(AsyncSession, "commit", real_commit)
            raise asyncio.CancelledError("the request was cut off before its commit")
        await real_commit(self)
    monkeypatch.setattr(AsyncSession, "commit", cut_off)
    key = str(uuid.uuid4())

    with pytest.raises(asyncio.CancelledError):
        await _owner(co, eid, owner="celerp", mode="manual_due", binding=shown["binding"], request_key=key)
    assert _asked(co) == []
    assert _owner_of(await agreement_of(co, "sub_1")) == "moving"

    again = await _owner(co, eid, owner="celerp", mode="manual_due", binding=shown["binding"], request_key=key)

    assert again.status_code == 200, again.text
    assert again.json()["owner"] == "celerp" and again.json()["stripe_until"]
    assert _asked(co) == []
    assert co.relay.objects["sub_1"]["cancel_at_period_end"] is True
    ag = await agreement_of(co, "sub_1")
    assert _until(ag) == again.json()["stripe_until"] and _owner_of(ag) == "celerp"


async def test_a_takeover_stripe_already_held_whose_read_answer_was_lost_is_made_from_stripe(
        stripe_company, subscriptions_running, monkeypatch):
    """Stripe already ends the subscription at the period end, so the confirm reads Stripe instead
    of writing it, and that read's answer is lost. Stripe is read again and holds what the preview
    approved, so the takeover is made (never answered that Stripe did not apply it), a retry under
    the same key answers the same, and Stripe is never written."""
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    eid = (await _imported(co))["entity_id"]
    co.relay.objects["sub_1"]["cancel_at_period_end"] = True
    shown = await _preview(co, eid, owner="celerp", mode="manual_due")
    real = co.relay._cancel
    asked = len(co.relay.cancels)

    def answer_lost(request, sub_id):
        made = real(request, sub_id)
        if len(co.relay.cancels) == asked + 2:  # the confirm's preview, then its read for the write
            monkeypatch.setattr(co.relay, "_cancel", real)
            return httpx.Response(502, json={"detail": "Stripe did not answer in time."})
        return made
    monkeypatch.setattr(co.relay, "_cancel", answer_lost)
    key = str(uuid.uuid4())

    r = await _owner(co, eid, owner="celerp", mode="manual_due", binding=shown["binding"], request_key=key)
    assert r.status_code == 200, r.text
    assert r.json()["owner"] == "celerp" and r.json()["stripe_until"]
    again = await _owner(co, eid, owner="celerp", mode="manual_due", binding=shown["binding"], request_key=key)
    assert again.status_code == 200 and again.json() == r.json(), again.text
    assert _asked(co) == []
    assert co.relay.objects["sub_1"]["cancel_at_period_end"] is True
    ag = await agreement_of(co, "sub_1")
    assert _until(ag) == r.json()["stripe_until"] and _owner_of(ag) == "celerp"


def _write_not_applied_once(co, monkeypatch) -> None:
    """The relay answers the confirm's first write that Stripe does not hold the change (502
    change_not_applied, read after Stripe was asked: mutation_outcome unknown); every later
    request reaches the relay stand-in as it is."""
    real = co.relay._cancel

    def cancel(request, sub_id):
        body = json.loads(request.content)
        if not body["preview"]:
            monkeypatch.setattr(co.relay, "_cancel", real)
            co.relay.cancels.append({"sub_id": sub_id, **body})
            return httpx.Response(502, json={"detail": {
                "code": "change_not_applied", "mutation_outcome": "unknown",
                "message": "Stripe does not hold the change. Try again with a new request."}})
        return real(request, sub_id)
    monkeypatch.setattr(co.relay, "_cancel", cancel)


async def test_a_change_stripe_did_not_apply_is_refused_with_its_own_way_out(
        stripe_company, subscriptions_running, monkeypatch):
    """The relay says Stripe does not hold the confirm's change once Stripe was asked: Stripe may
    still come to hold it, so the confirm answers 409 asking a person to check Stripe and say who
    bills it (never that nothing changed, nor the generic 502), writes nothing more to Stripe, and
    the agreement stays moving with that why until the person says."""
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    eid = (await _imported(co))["entity_id"]
    shown = await _preview(co, eid, owner="celerp", mode="manual_due")
    _write_not_applied_once(co, monkeypatch)

    r = await _owner(co, eid, owner="celerp", mode="manual_due", binding=shown["binding"])

    assert r.status_code == 409, r.text
    assert _code(r) == "subscriptions.err_stripe_change_unsettled"
    assert _asked(co) == [True]
    assert co.relay.objects["sub_1"]["cancel_at_period_end"] is False
    ag = await _left_for_a_person(co, eid, "stripe")
    assert not _until(ag) and _owner_of(ag) == "stripe" and _asked(co) == [True]


async def test_the_page_offers_a_new_preview_after_a_change_stripe_did_not_apply(
        stripe_company, subscriptions_running, monkeypatch):
    """From the page, a change Stripe did not hold once asked answers asking a person to check
    Stripe, and stays moving; once a person says Stripe bills it, a new preview confirmed under a
    new request key takes the agreement over."""
    from ui.i18n import t
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    eid = (await _imported(co))["entity_id"]

    def binding_of(html: str) -> str:
        return re.search(r'name="binding" value="([^"]+)"', html).group(1)

    panel = await co.ui.get(f"/subscriptions/{eid}/billing-owner/panel?owner=celerp")
    form = {"owner": "celerp", "mode": "manual_due"}
    _write_not_applied_once(co, monkeypatch)

    again = await co.ui.post(f"/subscriptions/{eid}/billing-owner",
                             data={**form, "idempotency_key": str(uuid.uuid4()), "binding": binding_of(panel.text)})

    assert again.status_code == 200, again.text
    assert json.loads(again.headers["HX-Trigger"])["celerpToast"]["message"] == t(
        "subscriptions.err_stripe_change_unsettled")
    await _left_for_a_person(co, eid, "stripe")
    panel = await co.ui.get(f"/subscriptions/{eid}/billing-owner/panel?owner=celerp")
    assert "1 Apr 2026" in panel.text
    done = await co.ui.post(f"/subscriptions/{eid}/billing-owner",
                            data={**form, "idempotency_key": str(uuid.uuid4()), "binding": binding_of(panel.text)})
    assert done.status_code == 204 and done.headers["HX-Redirect"] == f"/subscriptions/{eid}"
    assert _until(await agreement_of(co, "sub_1")) == "2026-04-01"


# -- A change of who bills left moving ---------------------------------------------------------


async def _left_moving(co, monkeypatch, eid: str, *, applied: bool, **body) -> tuple[str, str]:
    """Confirm ``body``'s change and cut it off while Stripe is asked (after Stripe applied it, or
    before it reached Stripe): the agreement is left moving. Returns the confirm's request key and binding, which its retry
    sends again."""
    shown = await _preview(co, eid, **body)
    real = _cut_off_after_stripe(co, monkeypatch, applied=applied)
    key = str(uuid.uuid4())
    with pytest.raises(asyncio.CancelledError):
        await _owner(co, eid, binding=shown["binding"], request_key=key, **body)
    monkeypatch.setattr(co.relay, "_cancel", real)
    assert _owner_of(await agreement_of(co, "sub_1")) == "moving"
    return key, shown["binding"]


async def _run_due(co, day: str):
    from celerp_subscriptions import billing
    async with maker(co.engine)() as s:
        await billing.run_due(session=s, company_id=uuid.UUID(co.cid), today=date.fromisoformat(day), budget=10)
        await s.commit()


async def test_stripe_period_advanced_before_a_moving_takeover_is_settled_waits_for_a_person(
        stripe_company, subscriptions_running, monkeypatch):
    """Stripe applied the cut-off takeover, then renewed into its next period before the change was
    settled: Stripe no longer holds the boundary the preview approved, so the retry refuses (409)
    and writes nothing to Stripe. The change stays moving until a person, having set Stripe back,
    says Stripe bills it, and Stripe bills it as before."""
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    eid = (await _imported(co))["entity_id"]
    before = await agreement_of(co, "sub_1")
    body = {"owner": "celerp", "mode": "manual_due"}
    key, binding = await _left_moving(co, monkeypatch, eid, applied=True, **body)
    co.relay.subscription_period_end["sub_1"] = epoch("2026-05-01T00:00:00")

    r = await _owner(co, eid, binding=binding, request_key=key, **body)

    assert r.status_code == 409, r.text
    assert _asked(co) == [True] and co.relay.objects["sub_1"]["cancel_at_period_end"] is True
    co.relay.objects["sub_1"].update(cancel_at_period_end=False, cancel_at=None)  # the person's fix in Stripe
    _left_as(before, await _left_for_a_person(co, eid, "stripe"), "stripe")


async def test_a_hand_back_moving_on_celerps_billing_day_bills_nothing_until_it_is_settled(
        stripe_company, subscriptions_running, monkeypatch):
    """A hand-back asked the day before Celerp's first billing day is cut off before it reaches
    Stripe: on the billing day the agreement bills nothing (no periods billed, no billing allowed)
    while it is moving. Stripe still holding the takeover is no proof the cut-off write cannot land,
    so the sync leaves it moving for a person; once they say Celerp bills it, Celerp bills its first
    period."""
    from celerp_subscriptions import billing
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    eid = (await _imported(co))["entity_id"]
    assert (await _take_over(co, eid, "auto_invoice")).status_code == 200
    _on_day(monkeypatch, "2026-03-31")
    await _left_moving(co, monkeypatch, eid, applied=False, owner="stripe")
    _on_day(monkeypatch, "2026-04-01")
    moving = await agreement_of(co, "sub_1")
    assert not billing.billable(moving) and billing.unattended_due(moving, date(2026, 4, 1)) is None

    await _run_due(co, "2026-04-01")
    assert (await agreement_of(co, "sub_1")).get("periods") == moving.get("periods")

    assert (await sync(co, "subscriptions")).ok
    await _run_due(co, "2026-04-01")
    assert (await agreement_of(co, "sub_1")).get("periods") == moving.get("periods")
    settled = await _left_for_a_person(co, eid, "celerp")
    assert _owner_of(settled) == "celerp" and _until(settled) == "2026-04-01"
    await _run_due(co, "2026-04-01")
    assert (await agreement_of(co, "sub_1")).get("periods") != moving.get("periods")


async def test_a_hand_back_recovered_on_celerps_billing_day_finds_no_bill_made_by_celerp(
        stripe_company, subscriptions_running, monkeypatch):
    """Stripe applied a cut-off hand-back; on Celerp's first billing day a person asks to bill the
    due period and the unattended biller runs: both bill nothing while it is moving (409 naming
    it). The retry settles it from Stripe as handed back, with no Celerp bill in Stripe's period."""
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    eid = (await _imported(co))["entity_id"]
    assert (await _take_over(co, eid, "auto_invoice")).status_code == 200
    _on_day(monkeypatch, "2026-03-31")
    taken = await agreement_of(co, "sub_1")
    key, binding = await _left_moving(co, monkeypatch, eid, applied=True, owner="stripe")
    _on_day(monkeypatch, "2026-04-01")

    r = await co.api.post(f"/subscriptions/{eid}/generate-due", headers=co.headers,
                          json={"request_key": str(uuid.uuid4())})
    assert r.status_code == 409 and _code(r) == "subscriptions.err_billing_owner_moving", r.text
    await _run_due(co, "2026-04-01")

    r = await _owner(co, eid, owner="stripe", binding=binding, request_key=key)
    assert r.status_code == 200, r.text
    ag = await agreement_of(co, "sub_1")
    assert _owner_of(ag) == "stripe" and ag.get("periods") == taken.get("periods")
    assert co.relay.objects["sub_1"]["cancel_at_period_end"] is False


@pytest.mark.parametrize("applied", [False, True])
async def test_a_moving_change_nobody_retries_is_settled_by_an_incremental_sync_that_does_not_list_it(
        stripe_company, subscriptions_running, monkeypatch, applied):
    """Nobody retries a cut-off takeover, and Stripe reports no change to its subscription (a write
    that never reached Stripe changes nothing there): the next incremental subscriptions sync,
    which does not list the subscription, reads Stripe all the same: made when Stripe applied it
    (in the unattended mode its approver consented to, with no person signed in to the sync).
    Otherwise Stripe holds what it held before while a try of the write may still land, so
    nothing is written to Stripe and it stays moving until a person says Stripe bills it."""
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    eid = (await _imported(co))["entity_id"]
    before = await agreement_of(co, "sub_1")
    await _left_moving(co, monkeypatch, eid, applied=applied, owner="celerp", mode="auto_invoice")
    listed = len(co.relay.asked("/subscriptions"))

    assert (await sync(co, "subscriptions")).ok

    assert co.relay.event_since() and co.relay.event_since()[-1] > 0
    assert not [e for e in co.relay.events if e["data"]["object"].get("id") == "sub_1"
                and e["type"] != "customer.subscription.created"]
    assert len(co.relay.asked("/subscriptions")) >= listed
    ag = await agreement_of(co, "sub_1")
    if applied:
        assert _owner_of(ag) == "celerp" and _asked(co) == [True]
        assert ag["generation_mode"] == "auto_invoice" and "generation" in ag["consents"]
        return
    assert _asked(co) == [True] and co.relay.objects["sub_1"]["cancel_at_period_end"] is False
    _left_as(before, await _left_for_a_person(co, eid, "stripe"), "stripe")


@pytest.mark.parametrize("rolled_over", [False, True])
async def test_a_change_moving_past_stripes_key_window_is_never_written_to_stripe_again(
        stripe_company, subscriptions_running, monkeypatch, rolled_over):
    """Stripe keeps a request key at least 24 hours, then runs a reused one as a new request. A
    takeover cut off and recovered a day later is never written to Stripe again: whether it never
    reached Stripe or Stripe applied it and its period rolled over since, it stays moving, its
    reason recorded, until a person says who bills it, Stripe not asked."""
    from celerp_subscriptions import billing, takeover
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    eid = (await _imported(co))["entity_id"]
    before = await agreement_of(co, "sub_1")
    await _left_moving(co, monkeypatch, eid, applied=rolled_over, owner="celerp", mode="manual_due")
    if rolled_over:
        co.relay.subscription_period_end["sub_1"] = epoch("2026-05-01T00:00:00")
    wall = billing.now
    monkeypatch.setattr(billing, "now", lambda: wall() + timedelta(hours=25))
    co.relay.cancel_keys.clear()  # Stripe removed the keys: a reused one is a new request

    await takeover.settle_moving(uuid.UUID(co.cid))
    await takeover.settle_moving(uuid.UUID(co.cid))

    assert _asked(co) == [True]
    assert co.relay.objects["sub_1"]["cancel_at_period_end"] is rolled_over
    co.relay.objects["sub_1"].update(cancel_at_period_end=False, cancel_at=None)  # the person's fix in Stripe
    _left_as(before, await _left_for_a_person(co, eid, "stripe"), "stripe")
    assert _asked(co) == [True]


@pytest.mark.parametrize("hours", [1, 25])
@pytest.mark.parametrize("direction", ["takeover", "hand_back"])
async def test_a_cancellation_date_set_in_stripe_during_a_takeover_is_never_overwritten(
        stripe_company, subscriptions_running, monkeypatch, direction, hours):
    """After a takeover's or a hand-back's write landed someone set the subscription in Stripe to
    end on a date of its own. Stripe cannot say who, and a write would clear the date: an hour or
    a day later nothing is written, the change stays moving with why, and a person says who
    bills it."""
    from celerp_subscriptions import billing, takeover
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    eid = (await _imported(co))["entity_id"]
    if direction == "hand_back":
        assert (await _take_over(co, eid)).status_code == 200
        await _left_moving(co, monkeypatch, eid, applied=True, owner="stripe")
    else:
        await _left_moving(co, monkeypatch, eid, applied=True, owner="celerp", mode="manual_due")
    custom = {"cancel_at": epoch("2026-03-25T00:00:00"), "cancel_at_period_end": False}
    co.relay.objects["sub_1"].update(custom)
    wall = billing.now
    monkeypatch.setattr(billing, "now", lambda: wall() + timedelta(hours=hours))
    sent = len(co.relay.writes())

    await takeover.settle_moving(uuid.UUID(co.cid))
    await takeover.settle_moving(uuid.UUID(co.cid))

    ag = await agreement_of(co, "sub_1")
    assert _owner_of(ag) == "moving" and ag["billing_owner"]["refused"]["key"] == "subscriptions.err_stripe_changed_outside"
    assert len(co.relay.writes()) == sent and custom.items() <= co.relay.objects["sub_1"].items()
    r = await _settle(co, eid, decided="stripe")
    assert r.status_code == 200 and _owner_of(await agreement_of(co, "sub_1")) == "stripe", r.text
    assert len(co.relay.writes()) == sent


# When Stripe's billing stopped, against the takeover's approved day 2026-04-01 (UTC company).
ENDED_AT = {"mid_period": epoch("2026-03-20"), "at_boundary": epoch("2026-04-01"),
            "after_renewal": epoch("2026-04-20"), "not_named": None}

@pytest.mark.parametrize("ended", list(ENDED_AT))
@pytest.mark.parametrize("way", ["take_over", "hand_back"])
async def test_a_subscription_ended_in_stripe_before_a_moving_change_is_settled_ends_honestly(
        stripe_company, subscriptions_running, monkeypatch, way, ended):
    """Stripe ended the subscription after a cut-off change and before it was settled: Stripe bills
    no more, so a takeover is made from its boundary day (Celerp bills from there) and a hand-back
    is refused naming the ended subscription, Celerp keeping it. Nothing is undone in Stripe."""
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    eid = (await _imported(co))["entity_id"]
    if way == "hand_back":
        assert (await _take_over(co, eid)).status_code == 200
    body = {"owner": "celerp", "mode": "manual_due"} if way == "take_over" else {"owner": "stripe"}
    key, binding = await _left_moving(co, monkeypatch, eid, applied=True, **body)
    writes = len(co.relay.writes())
    co.relay.objects["sub_1"]["status"] = "canceled"
    co.relay.cancel_answer = httpx.Response(409, json={"detail": {
        "code": "subscription_ended", "message": "The subscription has ended in Stripe.",
        "ended_at": ENDED_AT[ended]}})

    r = await _owner(co, eid, binding=binding, request_key=key, **body)
    co.relay.cancel_answer = None

    assert co.relay.writes()[writes:] == []
    ag = await agreement_of(co, "sub_1")
    if way == "take_over" and ended in ("mid_period", "at_boundary"):
        assert r.status_code == 200, r.text
        assert _owner_of(ag) == "celerp" and _until(ag) == "2026-04-01"
        return
    # A hand-back stays with Celerp. A takeover is made from the approved day only when Stripe's
    # billing stopped by then: Stripe renewed past it and ended later (or named no end), so it
    # goes back to Stripe, never billing a period Stripe billed.
    assert r.status_code == 409 and _code(r) == "subscriptions.err_stripe_subscription_ended", r.text
    assert _owner_of(ag) == ("celerp" if way == "hand_back" else "stripe")


async def test_a_new_preview_or_confirm_while_a_change_is_moving_is_refused_by_name(
        stripe_company, subscriptions_running, monkeypatch):
    """While a cut-off takeover is moving, a new preview, a confirm under another key and a
    hand-back preview are each refused (409 naming the change being settled) and nothing more is
    asked of Stripe; the retry under the first key settles it."""
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    eid = (await _imported(co))["entity_id"]
    body = {"owner": "celerp", "mode": "manual_due"}
    key, binding = await _left_moving(co, monkeypatch, eid, applied=True, **body)
    asked = len(co.relay.cancels)

    for r in (await _owner(co, eid, dry_run=True, **body), await _owner(co, eid, binding=binding, **body),
              await _owner(co, eid, dry_run=True, owner="stripe")):
        assert r.status_code == 409 and _code(r) == "subscriptions.err_billing_owner_moving", r.text
    assert len(co.relay.cancels) == asked

    r = await _owner(co, eid, binding=binding, request_key=key, **body)
    assert r.status_code == 200 and _owner_of(await agreement_of(co, "sub_1")) == "celerp", r.text


async def test_takeover_refuses_a_stripe_period_ending_off_the_agreements_period_start(
        stripe_company, subscriptions_running, monkeypatch):
    """Stripe moved the subscription's billing date: its current period ends on April 15 while the
    agreement's next period starts on May 1. Taking over from May 1 would leave April 15 to 30
    unbilled, so the preview refuses (409) naming both days, and nothing is asked of Stripe."""
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    eid = (await _imported(co))["entity_id"]
    co.relay.subscription_period_end["sub_1"] = epoch("2026-04-15T00:00:00")

    r = await _owner(co, eid, dry_run=True, owner="celerp", mode="manual_due")

    assert r.status_code == 409, r.text
    assert _code(r) == "subscriptions.err_takeover_anchor_differs"
    assert "2026-04-15" in r.text and "2026-05-01" in r.text
    assert _asked(co) == []
    assert _owner_of(await agreement_of(co, "sub_1")) == "stripe"


async def test_takeover_from_the_day_stripes_period_ends_shows_and_binds_that_period(
        stripe_company, subscriptions_running, monkeypatch):
    """Stripe's period (March 1 to April 1) ends on the day the agreement's next period starts:
    the preview proceeds and shows Stripe's period it was checked against."""
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    eid = (await _imported(co))["entity_id"]

    shown = await _preview(co, eid, owner="celerp", mode="manual_due")

    assert shown["terms"]["period"] == {"start": "2026-03-01", "end": "2026-04-01"}
    assert shown["first_period"]["start"] == "2026-04-01"


@pytest.mark.parametrize(("held", "key"), [
    ({"discounts": ["di_1"]}, "discount"),
    ({"discount": {"id": "di_1", "coupon": {"id": "SAVE10"}}}, "discount"),
    ({"items": "discounts"}, "discount"),
    ({"customer": {"id": "di_cus", "coupon": {"id": "co_25", "percent_off": 25}}}, "discount"),
    ({"default_tax_rates": [{"id": "txr_1"}]}, "tax"),
    ({"automatic_tax": {"enabled": True}}, "tax"),
    ({"items": "tax_rates"}, "tax"),
    ({"trial_end": "2026-04-10T00:00:00"}, "trial"),
    ({"pending_update": {"expires_at": 1}}, "pending_update"),
    ({"schedule": "sub_sched_1"}, "stripe_schedule"),
])
async def test_takeover_refuses_every_commercial_modifier_stripe_applies(
        stripe_company, subscriptions_running, monkeypatch, held, key):
    """Stripe applies something Celerp does not mirror (a coupon, tax, a trial still running, an
    update waiting for payment, a subscription schedule): Celerp would not charge what Stripe
    does, so the preview refuses it by name (409) and nothing is asked of Stripe."""
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    eid = (await _imported(co))["entity_id"]
    sub = co.relay.objects["sub_1"]
    if "items" in held:
        sub["items"]["data"][0][held["items"]] = [{"id": "x_1"}]
    elif "trial_end" in held:
        sub["trial_end"] = epoch(held["trial_end"])
    elif "customer" in held:  # a coupon on the customer discounts every invoice of the subscription
        sub["customer"]["discount"] = held["customer"]
    else:
        sub.update(held)

    r = await _owner(co, eid, dry_run=True, owner="celerp", mode="manual_due")

    assert r.status_code == 409, r.text
    assert _code(r) == f"subscriptions.err_takeover_{key}"
    if key == "trial":
        assert "2026-04-10" in r.text
    assert _asked(co) == []


async def test_a_package_price_is_taken_over_at_what_stripe_charges_per_package(
        stripe_company, subscriptions_running, monkeypatch):
    """A package price (5.00 per package of 10, rounded up) for 25 units: Stripe charges 3
    packages, 15.00 a period. The agreement reads the same, so Celerp bills 15.00 from the
    boundary, never 25 x 5.00; once the quantity in Stripe changes the preview refuses until a
    sync brings it in."""
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    sub = subscription(amount=500)
    sub["items"]["data"][0].update(quantity=25)
    sub["items"]["data"][0]["price"]["transform_quantity"] = {"divide_by": 10, "round": "up"}
    eid = (await _imported(co, sub))["entity_id"]

    shown = await _preview(co, eid, owner="celerp", mode="manual_due")

    assert shown["terms"]["lines"] == [[3.0, 5.0]]
    co.relay.objects["sub_1"]["items"]["data"][0]["quantity"] = 31  # 4 packages in Stripe now
    r = await _owner(co, eid, dry_run=True, owner="celerp", mode="manual_due")
    assert r.status_code == 409 and _code(r) == "subscriptions.err_takeover_terms_differ", r.text


async def test_takeover_ignores_a_trial_that_ended_before_the_current_period(
        stripe_company, subscriptions_running, monkeypatch):
    """A trial that ended when the current period began changes nothing Celerp would bill."""
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    eid = (await _imported(co))["entity_id"]
    co.relay.objects["sub_1"]["trial_end"] = epoch("2026-03-01T00:00:00")

    assert (await _preview(co, eid, owner="celerp", mode="manual_due"))["first_period"]["start"] == "2026-04-01"


LASTING = {
    "subscriptions.err_stripe_period_ends_differ": httpx.Response(409, json={"detail": {
        "code": "period_ends_differ", "message": "The items of this Stripe subscription run on different periods."}}),
    "connectors.connect_lapsed": httpx.Response(402, json={"detail": "Celerp Connect subscription lapsed"}),
    "connectors.fail_not_connected": httpx.Response(404, json={
        "detail": "No Stripe account is connected. Connect Stripe first."}),
    "error.relay_signed_out": httpx.Response(401, json={"detail": "Not signed in"}),
    # Stripe reconnected as another account, or access to it lost: Stripe has no such subscription.
    "subscriptions.err_stripe_subscription_missing": httpx.Response(404, json={"detail": {
        "code": "object_missing", "message": "Stripe has no such object."}}),
}


async def _refused_moving(co, monkeypatch, way: str, answer: str) -> tuple[str, dict, int]:
    """A cut-off change Stripe applied, then three syncs whose settle read Stripe refuses for
    good (``answer``). Returns the agreement id, the change's body and Stripe's writes so far."""
    from celerp_subscriptions import takeover
    _on_day(monkeypatch, "2026-03-15")
    eid = (await _imported(co))["entity_id"]
    if way == "hand_back":
        assert (await _take_over(co, eid)).status_code == 200
    body = {"owner": "celerp", "mode": "manual_due"} if way == "take_over" else {"owner": "stripe"}
    await _left_moving(co, monkeypatch, eid, applied=True, **body)
    writes = len(co.relay.writes())
    co.relay.cancel_answer = LASTING[answer]
    for _ in range(3):
        await takeover.settle_moving(uuid.UUID(co.cid))
    return eid, body, writes


async def _owner_events(co, eid: str) -> list[dict]:
    """The billing_owner each write of the agreement recorded, oldest first."""
    import sqlalchemy as sa
    from celerp.models.ledger import LedgerEntry
    async with maker(co.engine)() as s:
        rows = (await s.execute(sa.select(LedgerEntry).where(
            LedgerEntry.company_id == uuid.UUID(co.cid), LedgerEntry.entity_id == eid).order_by(LedgerEntry.id))).scalars()
        changed = [((r.data or {}).get("fields_changed") or {}, r.metadata_ or {}, r.actor_id) for r in rows]
        return [{"owner": fields["billing_owner"]["new"], "metadata": metadata, "actor": str(actor)}
                for fields, metadata, actor in changed if "billing_owner" in fields]


@pytest.mark.parametrize("answer", list(LASTING))
@pytest.mark.parametrize("way", ["take_over", "hand_back"])
async def test_a_lasting_refusal_of_the_settle_read_is_recorded_on_the_change_and_check_again_settles_it(
        stripe_company, subscriptions_running, monkeypatch, way, answer):
    """Stripe cannot be asked about a moving change (its items on different periods, Connect
    lapsed, no Stripe account connected, signed out of Connect): every sync leaves it moving,
    writes nothing in Stripe, and records the refusal on the change once, so the agreement names
    it. Once the relay answers again, Check with Stripe again settles it at once (made: Stripe
    holds it), with no sync."""
    co = stripe_company
    eid, body, writes = await _refused_moving(co, monkeypatch, way, answer)

    ag = await agreement_of(co, "sub_1")
    assert _owner_of(ag) == "moving" and ag["billing_owner"]["refused"]["key"] == answer
    assert len(co.relay.writes()) == writes
    assert [e["owner"].get("refused", {}).get("key") for e in await _owner_events(co, eid)].count(answer) == 1

    r = await _settle(co, eid)
    assert r.status_code in (402, 409) and _code(r) == answer, r.text
    co.relay.cancel_answer = None

    r = await _settle(co, eid)
    assert r.status_code == 200 and r.json()["owner"] == body["owner"], r.text
    assert _owner_of(await agreement_of(co, "sub_1")) == body["owner"]
    assert len(co.relay.writes()) == writes


@pytest.mark.parametrize("decided", ["stripe", "celerp"])
@pytest.mark.parametrize("way", ["take_over", "hand_back"])
async def test_while_stripe_refuses_a_person_says_who_bills_it_recorded_as_theirs_and_undone_as_any_change(
        stripe_company, subscriptions_running, monkeypatch, way, decided):
    """While a lasting refusal is recorded on a moving change, Stripe bills it / Celerp bills it
    settles it as the person says, Stripe not asked: written with who decided and the refusal, and
    a later hand-back or takeover changes it as any other. Before Stripe refused, saying who bills
    is refused naming Check with Stripe again; nothing is moving afterwards, so a settle is
    refused by name."""
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    eid = (await _imported(co))["entity_id"]
    if way == "hand_back":
        assert (await _take_over(co, eid)).status_code == 200
    body = {"owner": "celerp", "mode": "manual_due"} if way == "take_over" else {"owner": "stripe"}
    await _left_moving(co, monkeypatch, eid, applied=True, **body)
    r = await _settle(co, eid, decided=decided)
    assert r.status_code == 409 and _code(r) == "subscriptions.err_billing_owner_stripe_answers", r.text

    from celerp_subscriptions import takeover
    co.relay.cancel_answer = LASTING["connectors.connect_lapsed"]
    await takeover.settle_moving(uuid.UUID(co.cid))
    asked = len(co.relay.cancels)

    # Confirmed on the agreement page: the confirm says who bills it from now on.
    from ui.i18n import sentence, t
    r = await co.ui.post(f"/subscriptions/{eid}/billing-owner/settle",
                         data={"decided": decided, "shown": await _shown(co)})
    done = sentence("subscriptions.takeover_done", date="2026-04-01") if decided == "celerp" \
        else t("subscriptions.hand_back_done")
    assert r.status_code == 204 and r.headers["HX-Redirect"] == f"/subscriptions/{eid}", r.text
    assert json.loads(r.headers["HX-Trigger"])["celerpToast"]["message"] == done
    assert len(co.relay.cancels) == asked
    ag = await agreement_of(co, "sub_1")
    assert _owner_of(ag) == decided and (_until(ag) == "2026-04-01") == (decided == "celerp")
    events = await _owner_events(co, eid)
    person = next(e["owner"]["by"] for e in events if e["owner"]["owner"] == "moving")  # the only person here
    assert events[-1]["metadata"]["decided"] == {"owner": decided, "by": person,
                    "refused": {"key": "connectors.connect_lapsed", "params": {"service": "Stripe"}}}

    r = await _settle(co, eid)
    assert r.status_code == 409 and _code(r) == "subscriptions.err_billing_owner_settled", r.text
    co.relay.cancel_answer = None
    r = await (_hand_back(co, eid) if decided == "celerp" else _take_over(co, eid))
    assert r.status_code == 200, r.text
    assert _owner_of(await agreement_of(co, "sub_1")) == ("stripe" if decided == "celerp" else "celerp")


async def _refused_takeover(co, monkeypatch, mode: str) -> str:
    """A takeover in ``mode`` Stripe applied, then a settle read Stripe refuses for good."""
    from celerp_subscriptions import takeover
    _on_day(monkeypatch, "2026-03-15")
    eid = (await _imported(co))["entity_id"]
    await _left_moving(co, monkeypatch, eid, applied=True, owner="celerp", mode=mode)
    co.relay.cancel_answer = LASTING["connectors.connect_lapsed"]
    await takeover.settle_moving(uuid.UUID(co.cid))
    return eid


async def test_celerp_bills_it_asks_the_person_deciding_for_the_modes_permission(
        stripe_company, subscriptions_running, monkeypatch):
    """Celerp bills it brings the takeover's mode into force: a role without that mode's
    permission is refused (403) and the change stays moving; a role with it settles it."""
    from test_helpers import invite_user
    from agreement_kit import revoke
    co = stripe_company
    eid = await _refused_takeover(co, monkeypatch, "auto_invoice")
    async with maker(co.engine)() as s:
        manager = {"Authorization": "Bearer " + await invite_user(co.api, s, co.headers,
                                                                  f"m-{uuid.uuid4().hex[:6]}@test.test", "manager")}
    await revoke(co.api, co.headers, "automate_billing", "manager")

    r = await _settle(co, eid, headers=manager, decided="celerp")
    assert r.status_code == 403, r.text
    assert _owner_of(await agreement_of(co, "sub_1")) == "moving"
    r = await _settle(co, eid, decided="celerp")
    assert r.status_code == 200 and r.json()["generation_mode"] == "auto_invoice", r.text


async def test_celerp_bills_it_is_refused_when_its_first_bill_would_be(
        stripe_company, subscriptions_running, monkeypatch):
    """Celerp bills it asks the bill path as every door that makes an agreement bill: a line
    whose tax is unset refuses it by name (409), Stripe not asked, and the change stays moving."""
    from celerp_subscriptions.billing import write_agreement
    co = stripe_company
    eid = await _refused_takeover(co, monkeypatch, "auto_invoice")
    lines = [{**line, "taxes": None} for line in (await agreement_of(co, "sub_1"))["line_items"]]
    async with maker(co.engine)() as s:
        await write_agreement(s, uuid.UUID(co.cid), eid, {"line_items": lines}, None)
        await s.commit()
    asked = len(co.relay.cancels)

    r = await _settle(co, eid, decided="celerp")
    assert r.status_code == 409 and _code(r) == "subscriptions.err_bill_refused", r.text
    assert r.json()["detail"]["params"]["reason"]["message_key"] == "documents.err_line_tax_unset"
    assert _owner_of(await agreement_of(co, "sub_1")) == "moving" and len(co.relay.cancels) == asked


async def test_the_agreement_page_offers_stripe_bills_it_and_celerp_bills_it_only_once_stripe_refused(
        stripe_company, subscriptions_running, monkeypatch):
    """A moving change shows Check with Stripe again; Stripe bills it / Celerp bills it appear only
    once a lasting refusal is recorded, beside that refusal, and each opens a confirm that posts who
    bills to the settle and names what to check in Stripe first."""
    from celerp_subscriptions import takeover
    from ui.i18n import sentence, t
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    eid = (await _imported(co))["entity_id"]
    await _left_moving(co, monkeypatch, eid, applied=True, owner="celerp", mode="manual_due")
    page = (await co.ui.get(f"/subscriptions/{eid}")).text
    assert f'hx-post="/subscriptions/{eid}/billing-owner/settle"' in page
    assert "billing-owner/decide?" not in page

    co.relay.cancel_answer = LASTING["connectors.connect_lapsed"]
    await takeover.settle_moving(uuid.UUID(co.cid))
    page = (await co.ui.get(f"/subscriptions/{eid}")).text
    assert f'hx-post="/subscriptions/{eid}/billing-owner/settle"' in page
    assert t("subscriptions.btn_stripe_bills_it") in page and t("subscriptions.btn_celerp_bills_it") in page
    for owner in ("stripe", "celerp"):
        assert f"/subscriptions/{eid}/billing-owner/decide?owner={owner}&amp;date=2026-04-01" in page
        panel = await co.ui.get(f"/subscriptions/{eid}/billing-owner/decide?owner={owner}&date=2026-04-01")
        assert panel.status_code == 200 and f'name="decided" value="{owner}"' in panel.text
        assert sentence(f"subscriptions.billing_owner_decide_{owner}", date="2026-04-01").split(".")[0] in panel.text


async def test_a_person_who_says_stripe_bills_it_while_stripe_ends_it_is_shown_the_disagreement(
        stripe_company, subscriptions_running, monkeypatch):
    """Stripe applied the takeover (the subscription ends at its period end) and then could not be
    asked; the person says Stripe bills it. Once Stripe can be read again, the sync shows that
    Stripe stops billing it and names Bill from Celerp instead: never a silent flip either way."""
    co = stripe_company
    eid, _, _ = await _refused_moving(co, monkeypatch, "take_over", "connectors.connect_lapsed")
    assert (await _settle(co, eid, decided="stripe")).status_code == 200
    co.relay.cancel_answer = None
    co.relay.change("customer.subscription.updated", dict(co.relay.objects["sub_1"]))

    result = await sync(co, "subscriptions")
    ag = await agreement_of(co, "sub_1")
    assert result.ok and _owner_of(ag) == "stripe"
    assert any(f"Stripe stops billing agreement {ag['ref_id']} on " in str(a)
               and "Bill from Celerp instead" in str(a) for a in result.attention), result.attention


async def test_a_decision_confirmed_for_a_change_no_longer_shown_is_refused(stripe_company, subscriptions_running,
                                                                            monkeypatch):
    """Stripe bills it / Celerp bills it settles only the change and refusal its confirm was shown:
    once Stripe refused differently, or the change was settled and another started, the stale
    confirm is refused by name (Try again) and nothing is written; a fresh one settles it."""
    from celerp_subscriptions import takeover
    co = stripe_company
    eid, _, _ = await _refused_moving(co, monkeypatch, "take_over", "connectors.connect_lapsed")
    stale = await _shown(co)
    co.relay.cancel_answer = LASTING["subscriptions.err_stripe_subscription_missing"]
    await takeover.settle_moving(uuid.UUID(co.cid))
    events = len(await _owner_events(co, eid))
    r = await _settle(co, eid, decided="stripe", shown=stale)
    assert r.status_code == 409 and _code(r) == "subscriptions.err_billing_owner_settled", r.text
    assert _owner_of(await agreement_of(co, "sub_1")) == "moving" and len(await _owner_events(co, eid)) == events
    page = (await co.ui.get(f"/subscriptions/{eid}")).text
    assert "shown=" in page and stale.split("|")[0] in page.replace("%3A", ":").replace("%7C", "|")

    co.relay.cancel_answer = None
    assert (await _settle(co, eid)).status_code == 200  # Check with Stripe again: made
    r = await _settle(co, eid, decided="stripe", shown=stale)
    assert r.status_code == 409 and _code(r) == "subscriptions.err_billing_owner_settled", r.text


async def test_a_decision_is_written_as_the_person_deciding_under_their_permissions_now(
        stripe_company, subscriptions_running, monkeypatch):
    """The person who says who bills it is the one the settlement is written as, and their
    permissions now are the ones asked, whatever the confirming person could do."""
    from test_helpers import invite_user
    co = stripe_company
    eid = await _refused_takeover(co, monkeypatch, "manual_due")
    import sqlalchemy as sa
    from celerp.models.company import User
    email = f"d-{uuid.uuid4().hex[:6]}@test.test"
    async with maker(co.engine)() as s:
        manager = {"Authorization": "Bearer " + await invite_user(co.api, s, co.headers, email, "manager")}
        decider = str(await s.scalar(sa.select(User.id).where(User.email == email)))
    r = await _settle(co, eid, headers=manager, decided="celerp")
    assert r.status_code == 200, r.text
    events = await _owner_events(co, eid)
    assert events[-1]["actor"] == decider == events[-1]["metadata"]["decided"]["by"]
    assert events[-2]["actor"] != decider  # the confirm was another person's


@pytest.mark.parametrize("hours", [1, 25])
@pytest.mark.parametrize("own_write_landed", [False, True])
async def test_a_change_stripe_does_not_name_as_the_takeovers_is_never_settled_as_it(
        stripe_company, subscriptions_running, monkeypatch, own_write_landed, hours):
    """A takeover's write is cut off before it reaches Stripe, and the customer then cancels at
    the period end in Stripe: Stripe holds exactly what the write would make, but none of its
    events names the takeover's keyed write. Recovery, inside the key window or past it, keeps
    the agreement moving with the reason recorded and writes nothing to Stripe, so Celerp never
    bills a customer who cancelled. A takeover whose own write landed still settles by itself."""
    from celerp_subscriptions import billing, takeover
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    eid = (await _imported(co))["entity_id"]
    await _left_moving(co, monkeypatch, eid, applied=own_write_landed, owner="celerp", mode="manual_due")
    sub = co.relay.objects["sub_1"]
    if not own_write_landed:
        assert sub["cancel_at_period_end"] is False
        end = co.relay.subscription_period_end.get("sub_1", sub["items"]["data"][0]["current_period_end"])
        sub.update(cancel_at_period_end=True, cancel_at=end)  # the customer's own cancellation
    wall = billing.now
    monkeypatch.setattr(billing, "now", lambda: wall() + timedelta(hours=hours))
    sent = len(co.relay.writes())
    for _ in range(2):
        await takeover.settle_moving(uuid.UUID(co.cid))
    ag = await agreement_of(co, "sub_1")
    if own_write_landed:
        assert _owner_of(ag) == "celerp"
        return
    assert co.relay.writes()[sent:] == [] and sub["cancel_at_period_end"] is True
    assert _owner_of(ag) == "moving" and (ag.get("billing_owner") or {}).get("refused", {}).get(
        "key") == "subscriptions.err_stripe_change_unattributed"


async def test_takeover_never_compensates_automatically(stripe_company, subscriptions_running, monkeypatch):
    """A takeover's own write landed and attribution passed; settlement then needs a compensation
    (the approved change cannot be made), and between that observation and the compensation the
    customer edits the cancellation in Stripe. Nothing is written to Stripe from the earlier
    observation: the move stays moving for a person to decide, and the customer's edit stands."""
    from fastapi import HTTPException
    from celerp_subscriptions import takeover
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    eid = (await _imported(co))["entity_id"]
    await _left_moving(co, monkeypatch, eid, applied=True, owner="celerp", mode="manual_due")
    sub = co.relay.objects["sub_1"]
    edited = 1_900_000_000

    async def differs_then_customer_edits(*a, **k):
        sub.update(cancel_at_period_end=False, cancel_at=edited)  # the customer's own edit, after the read
        return HTTPException(status_code=409, detail="approved change cannot be made")
    monkeypatch.setattr(takeover, "_differs", differs_then_customer_edits)
    sent = len(co.relay.writes())
    try:
        await takeover.settle_moving(uuid.UUID(co.cid))
    except Exception:
        pass
    undos = [w for w in co.relay.writes()[sent:] if w.get("undo")]
    assert not undos, "an automatic compensation was written to Stripe from an earlier observation"
    assert sub.get("cancel_at") == edited, "the customer's edit in Stripe was overwritten"


# The relay's failures of the takeover's cancel write, each as answered before Stripe was asked
# (the relay names it not_attempted) and once Stripe applied the write (unknown, or no answer).
POST_WRITE = {
    "period_ends_differ": lambda outcome: httpx.Response(409, json={"detail": {
        "code": "period_ends_differ", "message": "The items of this Stripe subscription run on different periods.",
        **outcome}}),
    "change_not_applied": lambda outcome: httpx.Response(502, json={"detail": {
        "code": "change_not_applied", "message": "Stripe does not hold the change.", **outcome}}),
    "stripe_unreadable": lambda outcome: httpx.Response(502, json={"detail": {
        "message": "Stripe could not be read. Try again shortly.", **outcome}}),
    "account_changed": lambda outcome: httpx.Response(409, json={"detail": {
        "code": "account_changed", "message": "Another Stripe account is connected now.", **outcome}}),
    "malformed": lambda outcome: httpx.Response(200, content=b"not json"),
    "lost": None,
}


async def _billing_held(co) -> tuple[str, bool, dict]:
    """The step oracle: who bills the agreement locally and whether Stripe ends it at its period
    end, never both billing (Stripe bills on, owner celerp) nor neither (Stripe ends it, owner
    stripe). A moving change carries why it is still moving."""
    ag = await agreement_of(co, "sub_1")
    owner, ends = _owner_of(ag), bool(co.relay.objects["sub_1"]["cancel_at_period_end"])
    assert not (ends and owner == "stripe"), "Stripe ends the subscription while billing was handed back to it"
    assert not (not ends and owner == "celerp"), "Celerp bills while Stripe bills on"
    if owner == "moving":
        assert ag["billing_owner"].get("refused"), ag["billing_owner"]
    return owner, ends, ag


@pytest.mark.parametrize("answer", list(POST_WRITE))
@pytest.mark.parametrize("written", [False, True])
async def test_post_mutation_failure_keeps_moving(stripe_company, subscriptions_running, monkeypatch, answer, written):
    """Only a refusal the relay names as made before Stripe was asked (not_attempted) settles the
    takeover back to Stripe. The same failure once Stripe applied the write, or an answer that is
    lost or unreadable, leaves Stripe's outcome unknown: the confirm never hands billing back, and
    the reconciliation (settle_moving) later settles it on what Stripe holds. Checked after the
    import, the confirm and the reconciliation."""
    from celerp_subscriptions import takeover
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    eid = (await _imported(co))["entity_id"]
    assert (await _billing_held(co))[:2] == ("stripe", False)
    real = co.relay._cancel

    def cancel(request, sub_id):
        body = json.loads(request.content)
        if body["preview"]:
            return real(request, sub_id)
        monkeypatch.setattr(co.relay, "_cancel", real)  # one failure; Stripe answers again afterwards
        if written:
            real(request, sub_id)  # Stripe applied the period-end cancel
        if POST_WRITE[answer] is None:
            raise httpx.ReadTimeout("the relay's answer was lost")
        return POST_WRITE[answer]({"mutation_outcome": "unknown" if written else "not_attempted"})
    monkeypatch.setattr(co.relay, "_cancel", cancel)

    r = await _take_over(co, eid)
    assert r.status_code != 200 or written, r.text
    owner, ends, ag = await _billing_held(co)
    assert ends is written
    definitive = not written and answer not in ("malformed", "lost")
    if definitive:
        assert owner == "stripe" and co.relay.writes() == [], (owner, ag.get("billing_owner"))
    else:
        assert owner != "stripe", (owner, ag.get("billing_owner"))

    await takeover.settle_moving(uuid.UUID(co.cid))
    owner, ends, ag = await _billing_held(co)
    assert ends is written
    if written:
        assert owner == "celerp", ag.get("billing_owner")
    elif definitive:
        assert owner == "stripe"
    else:
        # Stripe was maybe asked and holds nothing: a person says who bills it.
        assert owner == "moving" and ag["billing_owner"]["refused"]["key"] == "subscriptions.err_stripe_change_unsettled"


CUSTOM_END = epoch("2026-03-25T00:00:00")


def _cancellation(sub: dict) -> tuple:
    """Stripe's cancellation fields as it holds them."""
    return sub["cancel_at_period_end"], sub.get("cancel_at")


def _decide_in_stripe(co, sub: dict, change: str) -> None:
    """A decision made in Stripe outside Celerp: a cancellation day of its own ("custom"), or its
    end-of-period cancel turned the other way ("flip"), as Stripe holds each."""
    if change == "custom":
        sub["cancel_at_period_end"], sub["cancel_at"] = False, CUSTOM_END
        return
    end = co.relay.subscription_period_end.get(sub["id"], sub["items"]["data"][0]["current_period_end"])
    on = not sub["cancel_at_period_end"]
    sub["cancel_at_period_end"], sub["cancel_at"] = on, end if on else None


@pytest.mark.parametrize("change, when", [
    ("none", None), ("custom", "before_preview"), ("flip", "before_preview"),
    ("custom", "between_preview_and_confirm"), ("flip", "between_preview_and_confirm"),
    ("custom", "before_the_write"), ("flip", "before_the_write")])
@pytest.mark.parametrize("held", [False, True])
@pytest.mark.parametrize("direction", ["takeover", "hand_back"])
async def test_a_change_of_who_bills_never_replaces_a_cancellation_decided_since_its_preview(
        stripe_company, subscriptions_running, monkeypatch, direction, held, change, when):
    """Taking billing over or handing it back submits to Stripe only the cancellation the person
    confirmed, against the cancellation Stripe held when they confirmed it. Stripe holds an
    end-of-period cancel from before the takeover (``held``) or none; then, outside Celerp, a
    cancellation day of its own is set or the end-of-period cancel is turned the other way:
    before the preview, between the preview and the confirm, or after the confirm read Stripe
    and before its write reaches Stripe. A day of its own refuses in both directions (409); any
    change after the preview refuses the confirm. Each refusal leaves Stripe's cancellation as
    the outside decision made it, writes nothing of the change to Stripe and leaves the
    agreement with who billed it before, never moving. An end-of-period cancel turned before the
    preview is what the person sees and confirms: made, as with no outside change."""
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    sub0 = subscription(cancel_at_period_end=True, cancel_at="2026-04-01T00:00:00") if held else None
    eid = (await _imported(co, sub0))["entity_id"]
    if direction == "hand_back":
        r = await _take_over(co, eid)
        assert r.status_code == 200, r.text
    sub, relay = co.relay.objects["sub_1"], co.relay
    to, body = ("celerp", {"mode": "manual_due"}) if direction == "takeover" else ("stripe", {})
    before = _owner_of(await agreement_of(co, "sub_1"))
    if change != "none" and when == "before_the_write":
        confirm, outside, real = [], [], relay._cancel

        def cancel(request, sub_id):  # the decision lands after the confirm's read, before its write
            if confirm and not confirm.pop():
                _decide_in_stripe(co, sub, change)
                outside.append(_cancellation(sub))
            return real(request, sub_id)
        monkeypatch.setattr(relay, "_cancel", cancel)
    written = len(relay.writes())
    if when == "before_preview":
        _decide_in_stripe(co, sub, change)
    shown = await _owner(co, eid, owner=to, dry_run=True, **body)
    schedule = ("subscriptions.err_takeover_cancel_schedule" if direction == "takeover"
                else "subscriptions.err_hand_back_cancel_schedule")
    if change == "custom" and when == "before_preview":
        assert shown.status_code == 409 and _code(shown) == schedule, shown.text
        assert relay.writes()[written:] == [] and _cancellation(sub) == (False, CUSTOM_END)
        assert _owner_of(await agreement_of(co, "sub_1")) == before
        return
    assert shown.status_code == 200, shown.text
    if when == "between_preview_and_confirm":
        _decide_in_stripe(co, sub, change)
    if when == "before_the_write":
        confirm[:] = [False, True]  # the confirm's read passes, its next call reaches Stripe after the decision
    decided = _cancellation(sub)
    r = await _owner(co, eid, owner=to, binding=shown.json()["binding"], **body)
    owner = _owner_of(await agreement_of(co, "sub_1"))
    if change == "none" or when == "before_preview":
        assert r.status_code == 200 and owner == to, r.text
        if change == "none":
            assert sub["cancel_at_period_end"] is (True if direction == "takeover" else held)
            # Stripe already holding what the change asks (the held end-of-period cancel, which a
            # hand-back keeps) is read, never written again.
            assert (relay.writes()[written:] == []) is held, relay.writes()[written:]
        return
    if when == "before_the_write":
        assert len(outside) == 1, "the confirm made no further call to Stripe"
        decided = outside[0]
    else:
        assert relay.writes()[written:] == [], f"the confirm wrote to Stripe over the decision: {relay.writes()[written:]}"
    assert _cancellation(sub) == decided, f"Stripe's cancellation was replaced: {_cancellation(sub)} != {decided}"
    assert r.status_code == 409 and owner == before, (r.status_code, owner, r.text)
    # The existing refusal: a day of its own names its way out; another cancellation the write
    # was not approved against differs from the preview; a change Stripe was not asked to make
    # (it already held what the change asks) is not applied.
    if change == "custom" and (when == "between_preview_and_confirm" or held):
        refusal = schedule
    elif held and when == "before_the_write":
        refusal = "subscriptions.err_stripe_change_not_applied"
    else:
        refusal = "subscriptions.err_takeover_preview_differs"
    assert _code(r) == refusal, r.text


@pytest.mark.parametrize("direction", ["takeover", "hand_back"])
async def test_an_end_of_period_cancel_stripe_holds_as_its_date_is_not_a_day_of_its_own(
        stripe_company, subscriptions_running, monkeypatch, direction):
    """Stripe may hold an end-of-period cancellation as a cancellation date at the current
    period end with cancel_at_period_end false: the same decision, not a day of its own. The
    takeover is admitted with no write (Stripe already ends it there), and handing back keeps it
    as Stripe holds it: nothing is written to Stripe either way."""
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    end = epoch("2026-04-01T00:00:00")
    eid = (await _imported(co, subscription(cancel_at_period_end=False, cancel_at="2026-04-01T00:00:00")))["entity_id"]
    sub = co.relay.objects["sub_1"]
    r = await _take_over(co, eid)
    assert r.status_code == 200, r.text
    assert _owner_of(await agreement_of(co, "sub_1")) == "celerp"
    if direction == "hand_back":
        r = await _hand_back(co, eid)
        assert r.status_code == 200, r.text
        assert _owner_of(await agreement_of(co, "sub_1")) == "stripe"
    assert co.relay.writes() == [] and _cancellation(sub) == (False, end)


class _EveryKey(set):
    """Stripe's events listing no change yet, whoever's."""

    def __contains__(self, key) -> bool:
        return True


@pytest.mark.parametrize("other", ["none", "unlisted", "toggled"])
async def test_immediate_answer_never_settles_another_requests_end(stripe_company, subscriptions_running,
                                                                  monkeypatch, other):
    """The takeover's keyed write lands; before the relay reads Stripe again for its answer,
    another request resumes the subscription and cancels it at the period end again (the
    customer's own decision, named by Stripe's events after the write). The answer holds what
    the takeover asked, but the change is not the takeover's alone: it is never settled as
    made, and nothing more is written to Stripe. With no other request it is made in one call."""
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    eid = (await _imported(co, None))["entity_id"]
    relay, real = co.relay, co.relay._cancel

    def cancel(request, sub_id):
        answer = real(request, sub_id)
        if other == "toggled" and not json.loads(request.content).get("preview") and answer.status_code == 200:
            end = relay.objects[sub_id]["cancel_at"]
            relay.cancel_changes.setdefault(sub_id, []).extend([("req_other", False, None), ("req_other", True, end)])
        return answer

    monkeypatch.setattr(relay, "_cancel", cancel)
    if other == "unlisted":
        monkeypatch.setattr(relay, "unlisted", _EveryKey())
    r = await _take_over(co, eid)
    owner = _owner_of(await agreement_of(co, "sub_1"))
    assert len(relay.writes()) == 1, relay.writes()
    if other in ("none", "unlisted"):
        assert r.status_code == 200 and owner == "celerp", r.text
        return
    assert owner != "celerp", "settled as made although Stripe's events name another request after the write"


async def test_a_hand_back_never_writes_a_cancellation_it_cannot_clear(stripe_company, subscriptions_running,
                                                                      monkeypatch):
    """Celerp's one write to Stripe sets only whether it cancels at the period end. Handing back
    a subscription Stripe should not end, while Stripe holds a cancellation date at the period
    end without that flag, could never reach what the hand-back asks: it is refused before
    Stripe is asked, preview and confirm, naming the way out, and Celerp keeps billing it."""
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    eid = (await _imported(co, None))["entity_id"]
    r = await _take_over(co, eid)
    assert r.status_code == 200, r.text
    sub, relay = co.relay.objects["sub_1"], co.relay
    sub["cancel_at_period_end"], sub["cancel_at"] = False, epoch("2026-04-01T00:00:00")
    written = len(relay.writes())
    shown = await _owner(co, eid, owner="stripe", dry_run=True)
    assert shown.status_code == 409 and "keep billing it in Celerp" in shown.text, shown.text
    r = await _owner(co, eid, owner="stripe", binding=shown.json().get("binding", "stale"))
    assert r.status_code == 409, r.text
    assert relay.writes()[written:] == [] and _cancellation(sub) == (False, epoch("2026-04-01T00:00:00"))
    assert _owner_of(await agreement_of(co, "sub_1")) == "celerp"
