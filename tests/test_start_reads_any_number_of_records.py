# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""The reads a start makes over a company's records work however many records it holds. The
database driver refuses a query carrying more than 32,767 values, and a start whose step
fails holds the company back, so none of these reads may send one value per record."""
from __future__ import annotations

import uuid

import pytest

from celerp.accounting_roles import AccountRole
from celerp.services import auto_je, lot_origin
from celerp.services.account_roles import with_role

pytestmark = pytest.mark.asyncio

MANY = [f"item:{n}" for n in range(33_000)]


async def _historical_lots(session, cid):
    from celerp_docs.historical_lots import link_historical_lots

    return await link_historical_lots(session, cid, MANY)


async def _uncertain_entries(session, cid):
    entries = [(je, {"account": "1130", "debit": 1}) for je in MANY]
    settings = with_role(with_role({}, AccountRole.INVENTORY_PURCHASED.value, "1130"), AccountRole.COGS.value, "1130")
    assert lot_origin.uncertain_stock_line(settings, entries[0][1]), "the lines must need the read"
    return len(await lot_origin.evidence_entries(session, cid, settings, entries)) - len(entries)


READS = {
    "migrated delivery lots": (_historical_lots, {"linked": 0, "unlinked": 0}),
    "uncertain stock lines": (_uncertain_entries, 0),
    "lots already placed": (lambda s, c: lot_origin._recorded(s, c, MANY), set()),
    "accounts recorded": (lambda s, c: lot_origin.placed_automatically(s, c, MANY), {}),
    "entry metadata": (lambda s, c: auto_je._created_metadata(s, c, MANY), {}),
    "records by id": (lambda s, c: auto_je._load_rows(s, c, MANY), {}),
    "shipments": (lambda s, c: auto_je._shipments(s, c, MANY), auto_je._Shipments()),
    "credited quantities": (lambda s, c: auto_je.credited_quantities(s, c, MANY), {}),
    "cost moves": (lambda s, c: auto_je._cost_moves(s, c, from_jes=set(MANY)), []),
    "recognized costs": (lambda s, c: auto_je._recognitions(s, c, MANY), {}),
}


@pytest.mark.parametrize("read", READS)
async def test_a_start_reads_any_number_of_records(session, read):
    call, nothing = READS[read]
    assert await call(session, uuid.uuid4()) == nothing


async def test_a_start_reads_any_number_of_earlier_shared_documents(session):
    """The step that moves documents shared by another company into Received asks which of
    them something else of the company still names; here one later entry names them all."""
    from sqlalchemy import func, insert, select

    from celerp.models.company import Company
    from celerp.models.ledger import LedgerEntry
    from celerp_docs.received_legacy import move_legacy_imports

    cid = uuid.uuid4()
    session.add(Company(id=cid, name="Shared Co", slug=f"shared-{cid.hex[:8]}"))
    await session.flush()
    shared = [f"doc:shared:{n}" for n in range(len(MANY))]
    entry = {"company_id": cid, "entity_type": "doc", "source": "share", "metadata_": {}}
    await session.execute(insert(LedgerEntry), [
        {**entry, "entity_id": doc, "event_type": "doc.shared_import", "data": {}, "idempotency_key": doc}
        for doc in shared])
    await session.execute(insert(LedgerEntry), [
        {**entry, "entity_id": "doc:1", "event_type": "doc.created", "data": {"names": shared}, "idempotency_key": "doc:1"}])

    assert (await move_legacy_imports(session))["moved"] == 0
    assert await session.scalar(select(func.count()).select_from(LedgerEntry).where(
        LedgerEntry.company_id == cid, LedgerEntry.event_type == "doc.shared_import")) == len(shared)
