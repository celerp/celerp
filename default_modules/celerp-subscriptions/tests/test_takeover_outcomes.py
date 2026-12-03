# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: MIT
"""Bill from Celerp when the confirm's own world moves under it: Stripe now bills the agreement on
terms Celerp cannot schedule, Stripe's terms change between the confirm's read and its write, or
the final commit lands while both its answer and the look-up of it are lost. Each case states what Stripe was asked (the relay stand-in's writes), what
Stripe holds, the agreement's owner and the recorded change of who bills."""
from __future__ import annotations

import json
import uuid

import pytest

from migration_support import real_client, real_engine  # noqa: F401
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
