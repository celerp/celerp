# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: MIT
"""Bill from Celerp when the confirm's own world moves under it: Stripe now bills the agreement on
terms Celerp cannot schedule, Stripe's terms change between the confirm's read and its write, or
the final commit lands while both its answer and the look-up of it are lost, or Stripe does not
apply the confirm's change. Each case states what Stripe was asked (the relay stand-in's writes), what
Stripe holds, the agreement's owner and the recorded change of who bills."""
from __future__ import annotations

import json
import re
import uuid

import httpx
import pytest

from migration_support import maker, real_client, real_engine  # noqa: F401
from stripe_connector_support import agreement_of, stripe_company, stripe_relay  # noqa: F401
from test_stripe_subscriptions import (  # noqa: F401
    _change_of, _code, _imported, _on_day, _owner, _preview, _reprice, subscriptions_running,
)

pytestmark = pytest.mark.asyncio


def _asked(co) -> list[tuple[bool, bool]]:
    """(cancel, undo) of every write the confirm made to Stripe, in order."""
    return [(w["cancel"], w["undo"]) for w in co.relay.writes()]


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
    assert _change_of(await agreement_of(co, "sub_1")) is None


async def test_terms_stripe_changed_between_the_confirms_read_and_its_write_refuse_and_undo(
        stripe_company, subscriptions_running, monkeypatch):
    """Stripe's quantity changes after the confirm read it and before its write lands: the write's
    answer carries the new terms, so the confirm refuses (409), undoes its Stripe write, and Stripe
    keeps billing the agreement."""
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    eid = (await _imported(co))["entity_id"]
    shown = await _preview(co, eid, owner="celerp", mode="manual_due")
    real = co.relay._cancel

    def cancel(request, sub_id):
        body = json.loads(request.content)
        if not body["preview"] and not body["undo"]:
            _reprice(co, quantity=3)
        return real(request, sub_id)
    monkeypatch.setattr(co.relay, "_cancel", cancel)

    r = await _owner(co, eid, owner="celerp", mode="manual_due", binding=shown["binding"])

    assert r.status_code == 409, r.text
    assert _code(r) == "subscriptions.err_takeover_terms_differ"
    assert _asked(co) == [(True, False), (False, True)]
    assert co.relay.objects["sub_1"]["cancel_at_period_end"] is False
    ag = await agreement_of(co, "sub_1")
    assert not ag.get("stripe_until") and _change_of(ag) == "unchanged"


async def test_an_agreement_changed_by_someone_else_while_stripe_wrote_refuses_and_undoes(
        stripe_company, subscriptions_running, monkeypatch):
    """Someone else edits the agreement's notes while Stripe applies the confirm's write: Stripe's
    terms still match, but the agreement is not the one the preview bound, so the confirm refuses
    (409), undoes its Stripe write, and Stripe keeps billing the agreement."""
    from celerp_subscriptions import billing, takeover
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    eid = (await _imported(co))["entity_id"]
    shown = await _preview(co, eid, owner="celerp", mode="manual_due")
    real = takeover._stripe

    async def stripe(*args, preview, undo=False, **kwargs):
        answer = await real(*args, preview=preview, undo=undo, **kwargs)
        if not preview and not undo:
            async with maker(co.engine)() as s:
                await billing.write_agreement(s, uuid.UUID(co.cid), eid, {"notes": "edited meanwhile"}, None)
                await s.commit()
        return answer
    monkeypatch.setattr(takeover, "_stripe", stripe)

    r = await _owner(co, eid, owner="celerp", mode="manual_due", binding=shown["binding"])

    assert r.status_code == 409, r.text
    assert _code(r) == "subscriptions.err_takeover_preview_differs"
    assert _asked(co) == [(True, False), (False, True)]
    assert co.relay.objects["sub_1"]["cancel_at_period_end"] is False
    ag = await agreement_of(co, "sub_1")
    assert not ag.get("stripe_until") and _change_of(ag) == "unchanged"
    assert ag["notes"] == "edited meanwhile"


async def test_a_landed_commit_whose_answer_and_look_up_are_both_lost_is_kept_and_answered_on_retry(
        stripe_company, subscriptions_running, monkeypatch):
    """The final commit lands, its answer is lost, and the look-up of it fails too: Stripe is not
    undone, the change stands as done, and the retry under the same key answers the takeover
    without asking Stripe again."""
    from sqlalchemy.ext.asyncio import AsyncSession
    from celerp_subscriptions import takeover
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    eid = (await _imported(co))["entity_id"]
    shown = await _preview(co, eid, owner="celerp", mode="manual_due")
    real_commit, real_find, real_final = AsyncSession.commit, takeover.find_event_by_idempotency, takeover._write_final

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
    monkeypatch.setattr(takeover, "_write_final", final)
    key = str(uuid.uuid4())

    with pytest.raises(ConnectionResetError):
        await _owner(co, eid, owner="celerp", mode="manual_due", binding=shown["binding"], request_key=key)
    monkeypatch.setattr(takeover, "_write_final", real_final)

    assert _asked(co) == [(True, False)]
    assert co.relay.objects["sub_1"]["cancel_at_period_end"] is True
    ag = await agreement_of(co, "sub_1")
    assert ag["stripe_until"] and _change_of(ag) == "done"

    again = await _owner(co, eid, owner="celerp", mode="manual_due", binding=shown["binding"], request_key=key)

    assert again.status_code == 200, again.text
    assert again.json()["stripe_until"] == ag["stripe_until"] and again.json()["owner"] == "celerp"
    assert _asked(co) == [(True, False)]


async def test_a_takeover_stripe_already_held_whose_commit_was_cut_off_is_answered_as_made_on_retry(
        stripe_company, subscriptions_running, monkeypatch):
    """Stripe already ends the subscription at the period end when the takeover is previewed; the
    confirm's write is made and the request is cut off before its commit. The retry under the same
    key finds Stripe holding what was asked and answers the takeover as made, never that Stripe did
    not apply it, and Stripe is asked nothing more."""
    import asyncio
    from sqlalchemy.ext.asyncio import AsyncSession
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    eid = (await _imported(co))["entity_id"]
    co.relay.objects["sub_1"]["cancel_at_period_end"] = True
    shown = await _preview(co, eid, owner="celerp", mode="manual_due")
    real_commit = AsyncSession.commit

    async def cut_off(self):
        if co.relay.writes():
            monkeypatch.setattr(AsyncSession, "commit", real_commit)
            raise asyncio.CancelledError("the request was cut off before its commit")
        await real_commit(self)
    monkeypatch.setattr(AsyncSession, "commit", cut_off)
    key = str(uuid.uuid4())

    with pytest.raises(asyncio.CancelledError):
        await _owner(co, eid, owner="celerp", mode="manual_due", binding=shown["binding"], request_key=key)
    assert _asked(co) == [(True, False)]
    assert _change_of(await agreement_of(co, "sub_1")) == "started"

    again = await _owner(co, eid, owner="celerp", mode="manual_due", binding=shown["binding"], request_key=key)

    assert again.status_code == 200, again.text
    assert again.json()["owner"] == "celerp" and again.json()["stripe_until"]
    assert _asked(co) == [(True, False)]
    assert co.relay.objects["sub_1"]["cancel_at_period_end"] is True
    ag = await agreement_of(co, "sub_1")
    assert ag["stripe_until"] == again.json()["stripe_until"] and _change_of(ag) == "done"


async def test_a_takeover_stripe_already_held_whose_write_answer_was_lost_is_made_on_retry(
        stripe_company, subscriptions_running, monkeypatch):
    """Stripe already ends the subscription at the period end; the confirm's write reaches Stripe
    and its answer is lost, so the confirm fails and nothing is changed here. Stripe holds what was
    asked, so a retry under the same key is never answered that Stripe did not apply it: the
    preview it was bound to is out of date (the failed confirm recorded its change of who bills on
    the agreement), and the new preview confirmed under that key is made."""
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    eid = (await _imported(co))["entity_id"]
    co.relay.objects["sub_1"]["cancel_at_period_end"] = True
    shown = await _preview(co, eid, owner="celerp", mode="manual_due")
    real = co.relay._cancel

    def answer_lost(request, sub_id):
        made = real(request, sub_id)
        if not json.loads(request.content)["preview"]:
            monkeypatch.setattr(co.relay, "_cancel", real)
            return httpx.Response(502, json={"detail": "Stripe did not answer in time."})
        return made
    monkeypatch.setattr(co.relay, "_cancel", answer_lost)
    key = str(uuid.uuid4())

    r = await _owner(co, eid, owner="celerp", mode="manual_due", binding=shown["binding"], request_key=key)
    assert r.status_code == 502, r.text
    ag = await agreement_of(co, "sub_1")
    assert not ag.get("stripe_until") and _change_of(ag) == "unchanged"

    stale = await _owner(co, eid, owner="celerp", mode="manual_due", binding=shown["binding"], request_key=key)
    assert stale.status_code == 409 and _code(stale) == "subscriptions.err_takeover_preview_differs"
    shown = await _preview(co, eid, owner="celerp", mode="manual_due")

    again = await _owner(co, eid, owner="celerp", mode="manual_due", binding=shown["binding"], request_key=key)

    assert again.status_code == 200, again.text
    assert again.json()["owner"] == "celerp" and again.json()["stripe_until"]
    assert [undo for _, undo in _asked(co)] == [False, False]
    assert co.relay.objects["sub_1"]["cancel_at_period_end"] is True
    ag = await agreement_of(co, "sub_1")
    assert ag["stripe_until"] == again.json()["stripe_until"] and _change_of(ag) == "done"


NOT_APPLIED = "Stripe did not apply this change, so nothing was changed. Check the new preview, then confirm it again."


def _write_not_applied_once(co, monkeypatch) -> None:
    """The relay answers the confirm's first write that Stripe does not hold the change (502
    change_not_applied); every later request reaches the relay stand-in as it is."""
    real = co.relay._cancel

    def cancel(request, sub_id):
        body = json.loads(request.content)
        if not body["preview"] and not body["undo"]:
            monkeypatch.setattr(co.relay, "_cancel", real)
            co.relay.cancels.append({"sub_id": sub_id, **body})
            return httpx.Response(502, json={"detail": {
                "code": "change_not_applied",
                "message": "Stripe does not hold the change. Try again with a new request."}})
        return real(request, sub_id)
    monkeypatch.setattr(co.relay, "_cancel", cancel)


async def test_a_change_stripe_did_not_apply_is_refused_with_its_own_way_out(
        stripe_company, subscriptions_running, monkeypatch):
    """The relay says Stripe does not hold the confirm's change: the confirm answers 409 naming it
    (never the generic 502), takes its Stripe write back, and the agreement stays billed by
    Stripe."""
    co = stripe_company
    _on_day(monkeypatch, "2026-03-15")
    eid = (await _imported(co))["entity_id"]
    shown = await _preview(co, eid, owner="celerp", mode="manual_due")
    _write_not_applied_once(co, monkeypatch)

    r = await _owner(co, eid, owner="celerp", mode="manual_due", binding=shown["binding"])

    assert r.status_code == 409, r.text
    assert _code(r) == "subscriptions.err_stripe_change_not_applied"
    assert _asked(co) == [(True, False), (False, True)]
    assert co.relay.objects["sub_1"]["cancel_at_period_end"] is False
    ag = await agreement_of(co, "sub_1")
    assert not ag.get("stripe_until") and _change_of(ag) == "unchanged"


async def test_the_page_offers_a_new_preview_after_a_change_stripe_did_not_apply(
        stripe_company, subscriptions_running, monkeypatch):
    """From the page, a change Stripe did not apply answers with its sentence and the new preview to
    confirm again, and confirming that preview under a new request key takes the agreement over."""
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
    assert json.loads(again.headers["HX-Trigger"])["celerpToast"]["message"] == NOT_APPLIED
    assert 'id="sub-billing-owner"' in again.text and "1 Apr 2026" in again.text
    done = await co.ui.post(f"/subscriptions/{eid}/billing-owner",
                            data={**form, "idempotency_key": str(uuid.uuid4()), "binding": binding_of(again.text)})
    assert done.status_code == 204 and done.headers["HX-Redirect"] == f"/subscriptions/{eid}"
    assert (await agreement_of(co, "sub_1"))["stripe_until"] == "2026-04-01"
