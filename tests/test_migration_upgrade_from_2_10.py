"""Work Celerp 2.10.0 left in progress meets this version.

2.10.0 stamped every run with the adapter_version of the adapter that built it. The
QuickBooks Online adapter now builds a different step list from the same file (a number an
invoice and a credit memo share is two documents), so its version moved on, and a 2.10.0 run
resumed here is refused with what to do next before anything more is written: its cursors
index the old step list. A fetch of a run's Xero files left waiting for the owner keeps
its operation, so it is confirmed or stopped as before.
"""
from __future__ import annotations

import json

import pytest
from sqlalchemy import text

from fixtures.qbo_export import build as qbo
from migration_support import Interrupted, count, load_run, real_client, real_engine, resume_run, zipped  # noqa: F401
from test_migration_e2e import migrate_set
from test_migration_xero_attachments import DEMO_TENANT, _advance, _imported, relay  # noqa: F401
from ui.i18n import t

RESTART = t("migration.err_older_importer", "en")
# What 2.10.0 stamped on a QuickBooks Online run (git show v2.10.0:celerp/importers/adapters/exports/adapter.py).
RELEASED_QBO_VERSION = "1"


@pytest.mark.asyncio
@pytest.mark.timeout(180)
async def test_a_quickbooks_online_run_interrupted_under_2_10_is_refused_with_a_next_step(
        real_engine, monkeypatch, tmp_path):
    from celerp.importers import sinks
    from celerp.importers.adapters.registry import get_adapter

    assert get_adapter("quickbooks_online").adapter_version != RELEASED_QBO_VERSION
    batches = []
    for sink in set(sinks._SINKS.values()):
        async def stop_at_the_fifth(context, records, _import=sink.import_batch):
            batches.append(1)
            if len(batches) == 5:  # four batches committed, the process stops in the fifth
                raise Interrupted
            return await _import(context, records)
        monkeypatch.setattr(sink, "import_batch", stop_at_the_fifth)
    with pytest.raises(Interrupted):
        await migrate_set(real_engine, [("export.zip", zipped(list(qbo.files().items())))],
                          {"mode": "full_history", "mappings": qbo.MAPPINGS}, monkeypatch, tmp_path)

    async with real_engine.begin() as conn:
        run_id = (await conn.execute(text(
            "UPDATE migration_runs SET status = 'interrupted', adapter_version = :v "
            "WHERE source_system = 'quickbooks_online' RETURNING id"), {"v": RELEASED_QBO_VERSION})).scalar_one()
    written = await count(real_engine, "migration_entity_maps", "migration_run_id = :r", r=run_id)
    assert written > 0

    await resume_run(real_engine, run_id)

    run = await load_run(real_engine, run_id)
    assert run.status == "failed"
    assert run.error_summary["message"] == RESTART
    assert await count(real_engine, "migration_entity_maps", "migration_run_id = :r", r=run_id) == written


# The columns 2.10.0 wrote for a fetch of a run's Xero files; the job, scan owner and scan
# token columns came later and default to an attachments job.
RELEASED_FETCH_COLUMNS = ("id", "migration_run_id", "started_by_user_id", "operation_id", "cloud_id", "status",
                          "organisation", "tenant_id", "bound_tenant_id", "bound_organisation", "error", "progress",
                          "next_attempt_at", "created_at")


async def _as_released(engine, run_id) -> None:
    """Rewrite the run's fetch as 2.10.0 left it: only its columns, and its progress keys."""
    columns = ", ".join(RELEASED_FETCH_COLUMNS)
    async with engine.begin() as conn:
        row = (await conn.execute(text(f"SELECT {columns} FROM migration_attachment_fetches "
                                       "WHERE migration_run_id = :r"), {"r": run_id})).mappings().one()
        await conn.execute(text("DELETE FROM migration_attachment_fetches WHERE id = :i"), {"i": row["id"]})
        values = {**row, "progress": json.dumps({k: v for k, v in (row["progress"] or {}).items()
                                                 if k in ("kind", "page", "attached", "total", "unmatched")})}
        await conn.execute(text(f"INSERT INTO migration_attachment_fetches ({columns}) VALUES "
                                f"({', '.join(':' + c for c in RELEASED_FETCH_COLUMNS)})"), values)


@pytest.mark.asyncio
@pytest.mark.timeout(240)
@pytest.mark.parametrize("action", ["confirm", "stop"])
async def test_a_xero_files_fetch_left_waiting_by_2_10_is_confirmed_or_stopped_by_its_own_operation(
        real_engine, real_client, relay, monkeypatch, tmp_path, action):
    """A fetch 2.10.0 left waiting for the owner to confirm the organisation shows its
    operation after the upgrade, and confirming or stopping it with that operation works."""
    run, headers = await _imported(real_engine, monkeypatch, tmp_path)
    base = f"/migrations/{run.id}/xero-attachments"
    started = (await real_client.post(base, headers=headers)).json()
    relay.connect(started["authorize_url"].rsplit("=", 1)[1], "Demo Trading Ltd", DEMO_TENANT)
    await _advance(run)
    await _as_released(real_engine, run.id)

    seen = (await real_client.get(base, headers=headers)).json()
    assert (seen["status"], seen["operation_id"]) == ("confirming", started["operation_id"])
    done = await real_client.post(f"{base}/{action}", headers=headers, json={"operation_id": seen["operation_id"]})
    assert done.status_code == 200, done.text
    await _advance(run)
    now = (await real_client.get(base, headers=headers)).json()
    assert now["status"] == ("done" if action == "confirm" else "stopped"), now
