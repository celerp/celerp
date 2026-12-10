# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

"""The Xero fetch lifecycle, step by step, with three rules checked after every step:

F1  no file is attached to a document after the fetch that downloaded it was stopped,
    replaced, discarded or reset;
F2  every relay fetch no open read holds (a sign-in that could still be completed, or Xero
    access) has a recorded close until the relay confirms it, and an open read never has one;
F3  once a read has ended, Celerp asks Xero nothing more through its relay fetch.

Each step runs through the routes and the fetch round as the app does; "crash" stops the
process right after the step's transaction commits, before the relay is asked to close."""

from __future__ import annotations

import uuid

import httpx
import pytest
from sqlalchemy import select, update

from company_backup_support import owner, token
from migration_support import Interrupted, auth, maker, real_client, real_engine  # noqa: F401
from test_migration_xero_attachments import _advance, _confirmed_bill, _imported, _reviewed, relay  # noqa: F401

pytestmark = pytest.mark.timeout(240)


async def _state(engine, relay) -> tuple[list[tuple[str, str | None]], set[str]]:
    from celerp.models.migration import MigrationAttachmentFetch, MigrationRelayClose
    async with maker(engine)() as s:
        rows = [(r.status, r.cloud_id) for r in (await s.scalars(select(MigrationAttachmentFetch))).all()]
        owed = set((await s.scalars(select(MigrationRelayClose.cloud_id))).all())
    return rows, owed


async def check(engine, relay, reads_after: dict[str, int]) -> None:
    """F2 and F3 as the database and the relay show them now. *reads_after* maps each relay
    fetch already ended to how many Xero reads the relay had seen when it ended."""
    from celerp.services.migration_xero_attachments import OPEN
    rows, owed = await _state(engine, relay)
    held = {cloud_id for status, cloud_id in rows if status in OPEN and cloud_id}
    for cloud_id, fetch in relay.fetches.items():
        if fetch["status"] != "closed" and cloud_id not in held:
            assert cloud_id in owed, f"F2: relay fetch {cloud_id} ({fetch['status']}) has no read and no close owed"
    assert not held & owed, f"F2: an open read has a close owed: {held & owed}"
    for cloud_id in relay.fetches:
        if cloud_id not in held:
            reads_after.setdefault(cloud_id, len(relay.reads()))
    for cloud_id, seen in reads_after.items():
        later = [p for p in relay.reads()[seen:] if p.startswith(f"/xero-attachments/{cloud_id}/")]
        assert not later, f"F3: ended relay fetch {cloud_id} was read again: {later}"


def _crash_before_close(monkeypatch) -> None:
    from celerp.services import migration_xero_attachments as fetching

    async def crash(_cloud_id):
        raise Interrupted
    monkeypatch.setattr(fetching, "closed_at_relay", crash)


async def _second_owner(engine, run) -> dict:
    from celerp.models.accounting import UserCompany
    from celerp.models.company import Company
    second = await owner(engine, f"second-{uuid.uuid4().hex[:6]}@example.com", "Second")
    async with maker(engine)() as s:
        await s.execute(update(Company).where(Company.id == run.company_id).values(is_migration_staged=False))
        s.add(UserCompany(user_id=second, company_id=run.company_id, role="owner", is_active=True))
        await s.commit()
    return auth(await token(engine, second, run.company_id))


async def _reset(client, engine, run, headers) -> None:
    from celerp.models.company import Company
    async with maker(engine)() as s:
        name = await s.scalar(select(Company.name).where(Company.id == run.company_id))
    reset = await client.post("/companies/me/reset", json={"company_name": name}, headers=headers)
    assert reset.status_code == 200, reset.text


@pytest.mark.parametrize("step", ["stop", "stop then start again", "discard", "reset by another owner"])
async def test_no_file_is_attached_after_its_fetch_ended_while_it_downloaded(real_engine, real_client, relay,
                                                                           monkeypatch, tmp_path, step):
    """F1: the fetch ends while its one file is downloading; the file is never attached."""
    run, headers, base, bill = await _confirmed_bill(real_engine, real_client, relay, monkeypatch, tmp_path)
    other = await _second_owner(real_engine, run) if step == "reset by another owner" else None
    real_request, done = relay.request, []

    async def request(method, path, **kw):
        if path.rsplit("/", 2)[-2] == "Attachments" and not done:
            done.append(path)
            downloaded = await real_request(method, path, **kw)  # the file is on its way
            if step.startswith("stop"):
                body = await _reviewed(real_client, base, headers)
                stopped = await real_client.post(f"{base}/stop", headers=headers, json=body)
                assert stopped.status_code == 200, stopped.text
                if step == "stop then start again":
                    assert (await real_client.post(base, headers=headers)).status_code == 200
            elif step == "discard":
                assert (await real_client.post(f"/migrations/{run.id}/discard", headers=headers)).status_code == 200
            else:
                await _reset(real_client, real_engine, run, other)
            return downloaded
        return await real_request(method, path, **kw)
    monkeypatch.setattr(relay, "request", request)
    from celerp.services import cloud_entitlement
    monkeypatch.setattr(cloud_entitlement, "authenticated_request", request)

    await _advance(run)
    assert done, "the file was never downloaded"
    from celerp.models.projections import Projection
    async with maker(real_engine)() as s:
        files = [f for row in (await s.scalars(select(Projection).where(
            Projection.company_id == run.company_id))).all() for f in (row.state.get("files") or [])]
    assert files == [], f"F1 ({step}): a file was attached after its fetch ended: {files}"
    await check(real_engine, relay, {})


@pytest.mark.parametrize("step", ["stop", "fail", "finish"])
async def test_an_ended_fetch_owes_its_close_even_if_the_app_stops_right_after(real_engine, real_client, relay,
                                                                             monkeypatch, tmp_path, step):
    """F2: the step that ends the fetch commits, then the process stops before the relay is
    asked; the close is recorded with the step, so the next round still closes the access."""
    from celerp.services import migration_xero_attachments as fetching
    run, headers, base, bill = await _confirmed_bill(real_engine, real_client, relay, monkeypatch, tmp_path)
    cloud_id = next(iter(relay.fetches))
    ended: dict[str, int] = {}
    await check(real_engine, relay, ended)
    _crash_before_close(monkeypatch)
    with pytest.raises(Interrupted):
        if step == "stop":
            await real_client.post(f"{base}/stop", headers=headers, json=await _reviewed(real_client, base, headers))
        else:
            if step == "fail":
                relay.limited = httpx.Response(403, json={"Title": "Forbidden"})
            await _advance(run)
    status = (await real_client.get(base, headers=headers)).json()["status"]
    assert status == {"stop": "stopped", "fail": "failed", "finish": "done"}[step]
    await check(real_engine, relay, ended)
    monkeypatch.undo()
    from celerp.services import cloud_entitlement
    monkeypatch.setattr(cloud_entitlement, "authenticated_request", relay.request)
    async with fetching._maker()() as s:
        assert await fetching._close_at_relay_again(s) == 0
    assert relay.fetches[cloud_id]["status"] == "closed"
    await check(real_engine, relay, ended)


async def test_signing_in_to_another_organisation_keeps_the_first_until_the_second_is_written(
        real_engine, real_client, relay, monkeypatch, tmp_path):
    """F2 across a replace: while the owner signs in again, the read waiting for confirmation
    is either still held or its close is owed, whatever point the process stops at."""
    run, headers = await _imported(real_engine, monkeypatch, tmp_path)
    base = f"/migrations/{run.id}/xero-attachments"
    await real_client.post(base, headers=headers)
    relay.connect(next(iter(relay.fetches)))
    await _advance(run)  # now waiting for the owner to confirm the organisation
    ended: dict[str, int] = {}
    await check(real_engine, relay, ended)
    _crash_before_close(monkeypatch)
    try:
        await real_client.post(base, headers=headers)
    except Interrupted:
        pass
    await check(real_engine, relay, ended)


async def test_a_close_the_relay_could_not_take_stays_owed_and_an_expired_sign_in_owes_nothing(
        real_engine, real_client, relay, monkeypatch, tmp_path):
    """F2 through a relay that does not answer the close, then answers; and a relay fetch that
    ran out on its own (closed at the relay) ends the read with nothing owed."""
    from celerp.services import migration_xero_attachments as fetching
    run, headers, base, bill = await _confirmed_bill(real_engine, real_client, relay, monkeypatch, tmp_path)
    cloud_id = next(iter(relay.fetches))
    ended: dict[str, int] = {}
    real_request = relay.request

    async def down(method, path, **kw):
        if method == "DELETE":
            return httpx.Response(503, json={"detail": "busy"})
        return await real_request(method, path, **kw)
    from celerp.services import cloud_entitlement
    monkeypatch.setattr(cloud_entitlement, "authenticated_request", down)
    await real_client.post(f"{base}/stop", headers=headers, json=await _reviewed(real_client, base, headers))
    await check(real_engine, relay, ended)
    monkeypatch.setattr(cloud_entitlement, "authenticated_request", real_request)
    async with fetching._maker()() as s:
        assert await fetching._close_at_relay_again(s) == 0
    await check(real_engine, relay, ended)

    # A new read whose sign-in ran out at the relay.
    again = (await real_client.post(base, headers=headers)).json()
    expired = again["authorize_url"].rsplit("=", 1)[1]
    relay.fetches[expired].update(status="closed")
    await _advance(run)
    await check(real_engine, relay, ended)
    assert cloud_id in ended
