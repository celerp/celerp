# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Rebuilding records a released Celerp built never changes an amount its books carry.

``fixtures/released_ledgers/v2.10.0.json`` holds a company exactly as v2.10.0 left it
(captured by ``capture.py`` there): lot BIG, 3 at a unit cost of 100,000,000,000,000.10,
which that release worked out as 300,000,000,000,000.25 and booked at that figure. This
build's arithmetic makes the same lot 300,000,000,000,000.30; the amount the ledger booked
stays the one authority, through the upgrade, any later rebuild and the stock moving on."""
from __future__ import annotations

import uuid
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import select

import pre366
from migration_support import real_client, real_engine  # noqa: F401
from celerp.models.projections import Projection
from stock_books import assert_books_carry_stock
from test_helpers import sell_item

pytestmark = pytest.mark.asyncio

FIXTURE = Path(__file__).parent / "fixtures" / "released_ledgers" / "v2.10.0.json"
BOOKED = Decimal("300000000000000.25")


async def _value(session, old, sku: str) -> Decimal:
    session.expire_all()
    row = await session.get(Projection, {"company_id": old["company_id"], "entity_id": old["items"][sku]})
    return Decimal(repr(row.state["cost_total"]))


async def _upgraded(session, company: str = "booked"):
    """The released ``company`` stored as v2.10.0 left it, then started on this build."""
    old = await pre366.load(session, company, fixture=FIXTURE)
    await pre366.last_started_on_older_release(session, "2.10.0", semantics=3)
    await pre366.start()
    return old


async def test_an_upgrade_and_every_rebuild_keep_the_value_the_release_booked(client, session):
    from celerp.projections.engine import ProjectionEngine
    from celerp.services.company_lock import lock_company

    old = await _upgraded(session)
    assert await _value(session, old, "BIG") == BOOKED
    assert await _value(session, old, "SMALL") == Decimal("30.3")
    await assert_books_carry_stock(session, old["company_id"])
    for _ in range(2):  # a rebuild, and another: the kept value is on the ledger, not a one-off
        await lock_company(session, old["company_id"])
        await ProjectionEngine.rebuild(session, old["company_id"])
        await session.commit()
        assert await _value(session, old, "BIG") == BOOKED
        await assert_books_carry_stock(session, old["company_id"])


async def test_stock_moving_after_the_upgrade_books_from_the_kept_value(client, session):
    """BIG sold, then 1 back from the customer: each step books from the kept value and a
    rebuild after them gives the same records."""
    from celerp.projections.engine import ProjectionEngine
    from celerp.services.company_lock import lock_company
    from test_consignment_in_sale import _customer_return

    old = await _upgraded(session)
    cid, big = old["company_id"], old["items"]["BIG"]
    invoice = await sell_item(client, old["headers"], big)
    await assert_books_carry_stock(session, cid)
    back = await _customer_return(client, session, {"headers": old["headers"], "company_id": cid}, invoice, big, 1)
    await assert_books_carry_stock(session, cid)

    async def states() -> dict:
        session.expire_all()
        return {e: (await session.get(Projection, {"company_id": cid, "entity_id": e})).state for e in {big, back}}

    before = await states()
    await lock_company(session, cid)
    await ProjectionEngine.rebuild(session, cid)
    await session.commit()
    assert await states() == before
    await assert_books_carry_stock(session, cid)



@pytest.mark.parametrize("upgraded_first", [False, True], ids=["older-rules-backup", "upgraded-backup"])
async def test_a_restore_keeps_the_value_the_release_booked(real_engine, real_client, tmp_path, monkeypatch,
                                                           upgraded_first):
    """A backup of the released company restores at the booked value: one an installation
    still on the older rules made (its records rebuilt on restore, as an upgrade rebuilds
    them), and one made after the upgrade (checked strictly against a replay)."""
    from celerp.projections.engine import ProjectionEngine
    from celerp.services.company_lock import lock_company
    from celerp.services.dev_release_guard import PROJECTION_SEMANTICS
    from company_backup_support import download, member, restore, token
    from migration_support import maker
    from test_company_backup import _r_created, _r_env, _r_source
    from test_company_backup_integrity import _rules_of

    _r_env(tmp_path, monkeypatch)
    user, _, tok = await _r_source(real_engine)
    async with maker(real_engine)() as s:
        old = await pre366.load(s, "booked", fixture=FIXTURE)
        if upgraded_first:  # as run_upgrade_guard rebuilds on the first start of this release
            await lock_company(s, old["company_id"])
            await ProjectionEngine.rebuild(s, old["company_id"], keep_booked=True)
            await s.commit()
    await member(real_engine, user, old["company_id"], "owner")
    data = await download(real_client, await token(real_engine, user, old["company_id"]))
    if not upgraded_first:
        data = _rules_of(data, PROJECTION_SEMANTICS - 1)
    new = _r_created(await restore(real_client, tok, data, mode="new_company"))["company_id"]
    async with maker(real_engine)() as s:
        sku = {row.state.get("sku"): row for row in (await s.execute(
            select(Projection).where(Projection.company_id == uuid.UUID(new),
                                     Projection.entity_type == "item"))).scalars()}
        assert Decimal(repr(sku["BIG"].state["cost_total"])) == BOOKED
        await assert_books_carry_stock(s, uuid.UUID(new))


async def test_an_open_run_from_the_release_settles_at_what_its_issue_booked(client, session):
    """v2.10.0 issued 0.333 of a lot at 100,000,000,000,000.10 to a run left open, booking
    33,300,000,000,000.04 (this build's exact share would round to .03). After the upgrade the
    run holds the booked figure, the lot what is left of it, and returning the issue restores
    the lot to the cent."""
    from stock_books import assert_wip_carried

    old = await _upgraded(session, "open_run")
    session.expire_all()
    run = (await session.get(Projection, {"company_id": old["company_id"], "entity_id": old["runs"]["open"]})).state
    assert Decimal(run["wip_issued"]) == Decimal("33300000000000.04"), run
    assert not run.get("wip_unresolved") and not run.get("wip_untracked"), run
    from celerp.projections.engine import ProjectionEngine
    from celerp.services.company_lock import lock_company

    for _ in range(2):  # the upgrade's own start, then a rebuild: both keep the booked figures
        assert await _value(session, old, "BIG") == Decimal("66700000000000.06")
        await assert_books_carry_stock(session, old["company_id"])
        await assert_wip_carried(session, old["company_id"])
        await lock_company(session, old["company_id"])
        await ProjectionEngine.rebuild(session, old["company_id"])
        await session.commit()
    run = (await session.get(Projection, {"company_id": old["company_id"], "entity_id": old["runs"]["open"]})).state
    assert Decimal(run["wip_issued"]) == Decimal("33300000000000.04"), run
    r = await client.post(f"/manufacturing/{old['runs']['open']}/return", json={}, headers=old["headers"])
    assert r.status_code == 200, r.text
    assert await _value(session, old, "BIG") == Decimal("100000000000000.1")
    await assert_books_carry_stock(session, old["company_id"])
    await assert_wip_carried(session, old["company_id"])


async def _many_items(session, cid, items: int) -> dict[str, dict]:
    """``items`` lots of company ``cid``, each created and renamed, every other one booked at
    a figure this build's arithmetic does not give; their stored state by id."""
    from celerp.events.engine import emit_event

    for n in range(items):
        for event_type, data in (("item.created", {"sku": f"M-{n}", "name": "Part", "quantity": 1, "cost_price": 5}),
                                 ("item.updated", {"fields_changed": {"name": {"old": "Part", "new": f"Part {n}"}}})):
            await emit_event(session, company_id=cid, entity_id=f"item:many-{n}", entity_type="item",
                             event_type=event_type, data=data, actor_id=None, location_id=None, source="test",
                             idempotency_key=f"{event_type}:{n}", metadata_={})
    rows = (await session.scalars(select(Projection).where(
        Projection.company_id == cid, Projection.entity_id.startswith("item:many-")))).all()
    for row in rows[::2]:
        row.state = {**row.state, "cost_total": 5.25}
    await session.commit()
    return {r.entity_id: r.state for r in rows}


async def test_a_rebuild_of_any_size_reads_and_asks_in_batches(session, monkeypatch):
    """A company's size never sets how much a rebuild holds or asks for at once: at most two
    batches of ledger entries are in memory, and no query names more records than a batch,
    since a database driver refuses a query with too many. Every record still keeps what it
    held, noted on its last ledger entry only."""
    from weakref import WeakSet

    from sqlalchemy import event

    from celerp.models.company import Company
    from celerp.models.ledger import LedgerEntry
    from celerp.projections.engine import BOOKED_KEY, ProjectionEngine
    from celerp.services.company_lock import lock_company

    batch, items = 10, 60
    monkeypatch.setattr("celerp.projections.engine.REPLAY_BATCH", batch, raising=False)
    cid = uuid.uuid4()
    session.add(Company(id=cid, name="Many items", slug=f"many-{cid.hex[:8]}"))
    await session.flush()
    before = await _many_items(session, cid, items)
    rows = select(Projection).where(Projection.company_id == cid)
    session.expunge_all()
    await lock_company(session, cid)

    held, most, asked = WeakSet(), 0, 0

    def loaded(entry, _context):
        nonlocal most
        held.add(entry)
        most = max(most, len(held))

    def executed(_conn, _cursor, _statement, parameters, _context, executemany):
        nonlocal asked
        asked = max(asked, *map(len, parameters)) if executemany else max(asked, len(parameters))

    connection = (await session.connection()).sync_connection
    event.listen(LedgerEntry, "load", loaded)
    event.listen(connection, "before_cursor_execute", executed)
    try:
        await ProjectionEngine.rebuild(session, cid, keep_booked=True)
    finally:
        event.remove(LedgerEntry, "load", loaded)
        event.remove(connection, "before_cursor_execute", executed)

    assert most <= 2 * batch + 1, f"{most} of {2 * items} ledger entries held at once"
    assert asked < items, f"one query carried {asked} values for {items} records"
    session.expunge_all()
    assert {r.entity_id: r.state for r in await session.scalars(rows)} == before
    noted = [(e.entity_id, e.event_type) for e in await session.scalars(
        select(LedgerEntry).where(LedgerEntry.company_id == cid)) if BOOKED_KEY in (e.metadata_ or {})]
    assert sorted(noted) == sorted((k, "item.updated") for k, s in before.items() if s["cost_total"] == 5.25)
    assert len(noted) == items // 2


async def test_a_rebuild_reads_and_writes_its_records_a_batch_at_a_time(session, monkeypatch):
    """How many statements a rebuild sends grows with the batches it reads, never with the
    ledger entries in them, each of which would wait for the database several times over."""
    from sqlalchemy import event

    from celerp.models.company import Company
    from celerp.projections.engine import ProjectionEngine
    from celerp.services.company_lock import lock_company

    batch, items = 20, 60
    monkeypatch.setattr("celerp.projections.engine.REPLAY_BATCH", batch)
    cid = uuid.uuid4()
    session.add(Company(id=cid, name="Many items", slug=f"many-{cid.hex[:8]}"))
    await session.flush()
    await _many_items(session, cid, items)
    session.expunge_all()
    await lock_company(session, cid)
    sent = []

    def executed(_conn, _cursor, statement, *_):
        sent.append(statement)

    connection = (await session.connection()).sync_connection
    event.listen(connection, "before_cursor_execute", executed)
    try:
        await ProjectionEngine.rebuild(session, cid)
    finally:
        event.remove(connection, "before_cursor_execute", executed)

    batches = 2 * items // batch
    assert len(sent) <= 6 * batches + 6, f"{len(sent)} statements for {batches} batches"


async def test_a_rebuild_follows_a_code_from_one_item_to_another(session):
    """A database that still holds an earlier release's unique index on barcodes: a code one
    item gave up and another took is replayed as it happened, and a code two items hold is
    refused as the same conflict a live write reports."""
    from sqlalchemy import text

    from celerp.events.engine import emit_event
    from celerp.inventory_codes import BARCODE_UNIQUE_INDEX, BarcodeConflictError
    from celerp.models.company import Company
    from celerp.projections.engine import ProjectionEngine
    from celerp.services.company_lock import lock_company

    cid = uuid.uuid4()
    session.add(Company(id=cid, name="Codes", slug=f"codes-{cid.hex[:8]}"))
    await session.flush()

    async def wrote(name: str, event_type: str, data: dict) -> None:
        await emit_event(session, company_id=cid, entity_id=f"item:code-{name}", entity_type="item",
                         event_type=event_type, data=data, actor_id=None, location_id=None, source="test",
                         idempotency_key=str(uuid.uuid4()), metadata_={})

    def item(name: str, barcode: str) -> dict:
        return {"sku": f"C-{name}", "name": "Part", "quantity": 1, "cost_price": 5, "barcode": barcode}

    def recoded(old, new) -> dict:
        return {"fields_changed": {"barcode": {"old": old, "new": new}}}

    async def codes() -> dict:
        session.expire_all()
        return {r.entity_id: r.state.get("barcode") for r in await session.scalars(
            select(Projection).where(Projection.company_id == cid))}

    await wrote("a", "item.created", item("a", "111"))
    await wrote("b", "item.created", item("b", "222"))
    await wrote("a", "item.updated", recoded("111", "333"))
    await wrote("b", "item.updated", recoded("222", "111"))
    await wrote("c", "item.created", item("c", "222"))
    before = await codes()
    assert before == {"item:code-a": "333", "item:code-b": "111", "item:code-c": "222"}
    await session.execute(text(f"CREATE UNIQUE INDEX {BARCODE_UNIQUE_INDEX} ON projections "
                               "(company_id, (state ->> 'barcode')) WHERE entity_type = 'item'"))
    await lock_company(session, cid)
    await ProjectionEngine.rebuild(session, cid)
    assert await codes() == before

    await session.execute(text(f"DROP INDEX {BARCODE_UNIQUE_INDEX}"))
    await wrote("d", "item.created", item("d", "444"))
    await session.execute(text("UPDATE ledger SET data = jsonb_set(data::jsonb, '{barcode}', '\"111\"') "
                               "WHERE entity_id = 'item:code-d'"))
    await session.execute(text(f"CREATE UNIQUE INDEX {BARCODE_UNIQUE_INDEX} ON projections "
                               "(company_id, (state ->> 'barcode')) WHERE entity_type = 'item'"))
    await session.commit()
    await lock_company(session, cid)
    with pytest.raises(BarcodeConflictError):
        await ProjectionEngine.rebuild(session, cid)


async def test_an_interrupted_first_start_of_a_large_company_finishes_on_the_next(client, session, monkeypatch):
    """The first start after an update stops half way through rebuilding the records: nothing
    of it is kept, the update is not marked done and changes are refused. The next start does
    the whole update, although the company holds more records than one query may name (the
    driver's limit, lowered here), and changes are accepted again."""
    from sqlalchemy import event

    from celerp import __version__
    from celerp.main import app
    from celerp.projections.engine import ProjectionEngine
    from celerp.services.dev_release_guard import PROJECTION_SEMANTICS
    from test_projection_semantics_upgrade import _meta

    async def markers() -> tuple:
        session.expire_all()
        return await _meta(session, "projection_version"), await _meta(session, "projection_semantics")

    async def states() -> dict:
        session.expire_all()
        return {r.entity_id: r.state for r in await session.scalars(
            select(Projection).where(Projection.company_id == old["company_id"]))}

    async def adjusted():
        return await client.post(f"/items/{old['items']['A']}/adjust", json={"new_qty": 1}, headers=old["headers"])

    items, most_values = 120, 100
    monkeypatch.setattr("celerp.projections.engine.REPLAY_BATCH", 10, raising=False)
    old = await pre366.load(session)
    booked = await _many_items(session, old["company_id"], items)
    await pre366.last_started_on_older_release(session)
    before, older = await states(), await markers()

    replay, replayed = ProjectionEngine.replay, 0

    def stops_half_way(state, entry):
        nonlocal replayed
        replayed += 1
        if replayed > items:
            raise ConnectionError("the computer went off")
        return replay(state, entry)

    with monkeypatch.context() as interrupted:
        interrupted.setattr(ProjectionEngine, "replay", staticmethod(stops_half_way))
        await pre366.start()
    assert replayed > items, "the start must have been stopped inside the rebuild"
    assert app.state.data_current is False
    assert await states() == before
    assert await markers() == older
    assert (await adjusted()).status_code == 503

    def limited(_conn, _cursor, statement, parameters, _context, executemany):
        if not executemany and statement.startswith("SELECT") and len(parameters) > most_values:
            raise ValueError(f"the number of query arguments cannot exceed {most_values}")

    connection = (await session.connection()).sync_connection
    event.listen(connection, "before_cursor_execute", limited)
    try:
        await pre366.start()
    finally:
        event.remove(connection, "before_cursor_execute", limited)
    assert app.state.data_current is True
    assert await markers() == (__version__, str(PROJECTION_SEMANTICS))
    after = await states()
    assert {k: after[k]["cost_total"] for k in booked} == {k: s["cost_total"] for k, s in booked.items()}
    assert {k: after[k]["name"] for k in booked} == {k: s["name"] for k, s in booked.items()}
    response = await adjusted()
    assert response.status_code == 200, response.text
