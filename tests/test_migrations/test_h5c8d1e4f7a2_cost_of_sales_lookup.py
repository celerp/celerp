# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""What a document's cost of sales is read from (its own entries, the notes issued on it, the cost
moves that took cost from it, and the entries that recorded a change of it) is found by index."""
from __future__ import annotations

import asyncio

from sqlalchemy import create_engine, event
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from celerp.json_text import SYNC_TEXT

from .conftest import throwaway_db, upgrade_to

BELOW, REVISION = "v3q7c9s1o2p4", "h5c8d1e4f7a2"
INDEXES = {"ix_projections_original_doc", "ix_projections_id_prefix", "ix_projections_cost_moves",
           "ix_ledger_cogs_taken"}


def _run(sync_url: str, *statements: str) -> list:
    engine = create_engine(sync_url, **SYNC_TEXT)
    try:
        with engine.begin() as conn:
            for statement in statements:
                result = conn.exec_driver_sql(statement)
            return list(result.scalars()) if result.returns_rows else []
    finally:
        engine.dispose()


def _built(sync_url: str) -> set[str]:
    return INDEXES & set(_run(sync_url, "SELECT indexrelid::regclass::text FROM pg_index WHERE indisvalid"))


async def _cost_of_sales(async_url: str, company_id) -> tuple[list[dict], str]:
    """The cost of sales lines of INV-7, and the plans of the reads that found them."""
    from celerp.services.auto_je import cogs_legs

    engine, sent = create_async_engine(async_url), []
    event.listen(engine.sync_engine, "before_cursor_execute",
                 lambda _conn, _cur, statement, params, _ctx, _many: sent.append((statement, params)))
    try:
        async with AsyncSession(engine) as session:
            legs = await cogs_legs(session, company_id, ["doc:INV-7"])
        async with engine.connect() as conn:
            reads = list(sent)
            plans = [row for statement, params in reads if statement.startswith("SELECT")
                     for row in (await conn.exec_driver_sql("EXPLAIN " + statement, params)).scalars()]
        return legs, "\n".join(plans)
    finally:
        await engine.dispose()


def test_a_large_company_finds_a_documents_cost_of_sales_by_index():
    entry = ("json_build_object('status', 'posted', 'entries', json_build_array("
             "json_build_object('account', '5100', 'debit', {}, 'credit', {})))")
    record = ("INSERT INTO projections (company_id, entity_id, entity_type, state, version, updated_at) "
              "SELECT id, {}, '{}', {}, 1, now() FROM companies")
    with throwaway_db("cogslookup") as (async_url, sync_url):
        upgrade_to(sync_url, BELOW)
        assert _built(sync_url) == set()
        _run(sync_url,
             "INSERT INTO companies (id, name, slug, settings, created_at) "
             "VALUES (gen_random_uuid(), 'Demo', 'demo', '{}', now())",
             record.format("'doc:INV-' || n", "doc", "json_build_object('doc_type', 'invoice')")
             + ", generate_series(1, 5000) n",
             record.format("'je:auto:doc:INV-' || n || ':fin'", "journal_entry", entry.format("n", 0))
             + ", generate_series(1, 5000) n",
             record.format("'doc:CN-1'", "doc", "json_build_object('doc_type', 'credit_note', "
                                                "'original_doc_id', 'doc:INV-7')"),
             record.format("'je:auto:doc:CN-1:return:1'", "journal_entry", entry.format(0, 2)),
             record.format("'je:auto:doc:INV-9:cost-move:doc:INV-7'", "journal_entry", entry.format(0, 3)),
             record.format("'je:auto:doc:PO-1:landed-left:1'", "journal_entry", entry.format(0, 1)),
             "INSERT INTO ledger (company_id, entity_id, entity_type, event_type, data, source, idempotency_key, metadata) "
             "SELECT id, 'je:auto:doc:INV-' || n || ':fin', 'journal_entry', 'acc.journal_entry.created', '{}', 'test', "
             "'k' || n, '{}' FROM companies, generate_series(1, 5000) n",
             "INSERT INTO ledger (company_id, entity_id, entity_type, event_type, data, source, idempotency_key, metadata) "
             "SELECT id, 'je:auto:doc:PO-1:landed-left:1', 'journal_entry', 'acc.journal_entry.created', '{}', 'test', "
             "'taken', json_build_object('cogs_taken', json_build_object('doc:INV-7', "
             "json_build_object('5100', -1))) FROM companies",
             "ANALYZE projections", "ANALYZE ledger")
        company_id = _run(sync_url, "SELECT id FROM companies")[0]
        before, scanned = asyncio.run(_cost_of_sales(async_url, company_id))
        assert "Seq Scan" in scanned

        upgrade_to(sync_url, REVISION)
        assert _built(sync_url) == INDEXES
        after, plans = asyncio.run(_cost_of_sales(async_url, company_id))

    assert "Seq Scan" not in plans, plans
    assert {name for name in INDEXES if name in plans} == INDEXES, plans
    assert after == before
    assert [(float(e.get("debit") or 0), float(e.get("credit") or 0)) for e in after] == [(7, 0), (0, 3), (0, 2), (0, 1)]
