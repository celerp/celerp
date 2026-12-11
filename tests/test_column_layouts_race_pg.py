# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""GEN-073 (B1 follow-up): two users of one company saving their layout of the same list at the
same time each keep their own. Run on real PostgreSQL across two connections, through the full
HTTP stack: the first save holds its commit until the second has started and is waiting on (or
past) the company lock, so a save that read the settings before the other's commit and wrote
them back after it would lose the other user's layout.

Wave 6 checked this by reading the code; the shared-session test client cannot stage it."""
from __future__ import annotations

import asyncio

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from celerp.models.company import Company
from race_support import _app_client, _http, _ok, _race, _seed

pytestmark = pytest.mark.asyncio

_VIEW = "inventory"
_PATH = f"/companies/me/column-layouts/{_VIEW}"
_MINE = {"visible": {"barcode": False}, "order": ["name", "sku"], "widths": {"name": "180px"}}
_THEIRS = {"visible": {"sku": False}, "order": ["sku", "name"], "widths": {"sku": "90px"}}


def _factory(engine):
    return async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)


async def _stored(factory, company_id) -> dict:
    async with factory() as s:
        return ((await s.get(Company, company_id)).settings or {}).get("column_layouts") or {}


async def _each_reads_only_their_own(client, c, owner_layout: dict, manager_layout: dict) -> None:
    for role, expected in (("owner", owner_layout), ("manager", manager_layout)):
        r = await client.get(_PATH, headers=c["h"][role])
        _ok(r)
        got = r.json()["layout"]
        assert {k: got[k] for k in ("visible", "order", "widths")} == expected, (role, got)
        profile = await client.get("/companies/me", headers=c["h"][role])
        _ok(profile)
        settings = profile.json()["settings"]
        assert "column_layouts" not in settings
        # Nobody's user id, layout or column choice reaches another user through the profile.
        body = profile.text
        for uid in c["ids"].values():
            assert str(uid) not in body
        assert "180px" not in body and "90px" not in body


@pytest.mark.parametrize("first", ["owner", "manager"])
async def test_two_users_saving_the_same_list_at_once_both_keep_their_layout(committed_engine, first):
    factory = _factory(committed_engine)
    c = await _seed(factory)
    second = "manager" if first == "owner" else "owner"
    body = {"owner": _MINE, "manager": _THEIRS}
    async with _app_client(factory) as (client, pending):
        one, two = await _race(
            committed_engine,
            lambda held: _http(pending, held, lambda: client.put(_PATH, headers=c["h"][first], json=body[first])),
            lambda held: _http(pending, held, lambda: client.put(_PATH, headers=c["h"][second], json=body[second])),
        )
        _ok(one)
        _ok(two)
        stored = await _stored(factory, c["company_id"])
        assert set(stored) == {str(c["ids"]["owner"]), str(c["ids"]["manager"])}, stored
        await _each_reads_only_their_own(client, c, _MINE, _THEIRS)


async def test_many_saves_at_once_lose_nobodys_layout(committed_engine):
    """Without a held commit: twenty saves sent together, alternating users and views; each
    user ends with the last layout they saved of each view, and with nothing of the other's."""
    factory = _factory(committed_engine)
    c = await _seed(factory)
    views = ("inventory", "customers", "vendors", "invoices")
    async with _app_client(factory) as (client, _pending):
        sends = []
        for n in range(20):
            role = ("owner", "manager")[n % 2]
            view = views[(n // 2) % len(views)]
            sends.append(client.put(f"/companies/me/column-layouts/{view}", headers=c["h"][role],
                                    json={"visible": {f"col_{role}_{n}": True}}))
        for r in await asyncio.gather(*sends):
            _ok(r)
        stored = await _stored(factory, c["company_id"])
        for role in ("owner", "manager"):
            mine = stored[str(c["ids"][role])]
            assert set(mine) == set(views), (role, mine)
            for view, layout in mine.items():
                (key,) = layout["visible"]
                assert key.startswith(f"col_{role}_"), (role, view, layout)
            for view in views:
                got = (await client.get(f"/companies/me/column-layouts/{view}", headers=c["h"][role])).json()["layout"]
                assert got == mine[view]
