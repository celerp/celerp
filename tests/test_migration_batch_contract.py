# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""The runner's batch contract: a batch commits only when every record in it
imported, a sink must report exactly one outcome per record, and a run reaches
reconciliation only when every manifest record has a durable entity mapping."""

from __future__ import annotations

import uuid
from dataclasses import replace

import pytest
from sqlalchemy import text

from celerp.importers.sinks import SinkBatchResult, SinkEntityMapping, SinkError
from migration_support import (
    auth,
    count,
    fake_spec,
    load_run,
    migrate_as_owner,
    migration_env,  # noqa: F401 - fixture
    real_client,  # noqa: F401 - fixture
    real_engine,  # noqa: F401 - fixture
    resume_run,
    staged_run,
)
from test_helpers import register_admin

PHASE = "contacts_locations"


def _spec(locations: int) -> dict:
    base = fake_spec()["coverage"]
    return fake_spec(locations=locations, coverage=[
        base[0], {"source_type": "Location", "count": locations, "coverage_class": "mapped", "target": "location"},
        base[2]])


def _tamper(sink, change) -> None:
    """Rewrite what the sink reports for location batches, after it has written them."""
    real = type(sink).import_batch

    async def import_batch(context, records):
        result = await real(sink, context, records)
        if any(r.source_type == "Location" for r in records):
            result = change(result, records)
        return result

    sink.import_batch = import_batch


def _heal(sink) -> None:
    sink.__dict__.pop("import_batch", None)


def _reject(external_id: str):
    def change(result: SinkBatchResult, records) -> SinkBatchResult:
        kept = [m for m in result.mappings if m.source_external_id != external_id]
        return SinkBatchResult(created=len(kept), skipped=result.skipped, mappings=kept, errors=[
            *result.errors, SinkError("Location", external_id, "A location with this name already exists.")])
    return change


def _location_batches(sink) -> list[list[str]]:
    return [ids for kind, ids in sink.events if kind == "import_batch" and ids[0].startswith("loc-")]


async def _location_maps(engine, run_id) -> int:
    return await count(engine, "migration_entity_maps", "migration_run_id = :r AND source_type = 'Location'",
                       r=run_id)


@pytest.mark.asyncio
async def test_one_rejected_record_rolls_back_its_whole_batch_and_resume_imports_each_once(
        real_engine, migration_env):
    from celerp.services import migrations

    sink = migration_env["sink"]
    sink.batch_size = 10
    _tamper(sink, _reject("loc-5"))
    run_id, company_id, _ = await staged_run(real_engine, spec=_spec(10))

    await migrations.run_migration(run_id)

    run = await load_run(real_engine, run_id)
    assert run.status == "failed"
    assert run.current_phase == PHASE
    assert run.phase_state[PHASE]["status"] == "failed"
    assert run.phase_state[PHASE]["cursor"] == 0
    assert run.phase_state[PHASE]["created"] == 0
    assert run.phase_state[PHASE]["errors"] == 1
    assert run.error_summary["error_class"] == "MigrationBatchError"
    assert "loc-5" in run.error_summary["message"]
    assert await count(real_engine, "locations", "company_id = :c", c=company_id) == 0
    assert await _location_maps(real_engine, run_id) == 0
    assert run.phase_state["company_settings"]["status"] == "done"

    _heal(sink)
    await resume_run(real_engine, run_id)

    run = await load_run(real_engine, run_id)
    assert run.status == "ready_to_finalize", run.error_summary
    assert run.phase_state[PHASE]["cursor"] == 10
    assert run.phase_state[PHASE]["errors"] == 0
    assert await count(real_engine, "locations", "company_id = :c", c=company_id) == 10
    assert await _location_maps(real_engine, run_id) == 10
    batches = _location_batches(sink)
    assert len(batches) == 2 and batches[0] == batches[1] == [f"loc-{i}" for i in range(1, 11)]


def _drop(result, records):
    return replace(result, mappings=[m for m in result.mappings if m.source_external_id != "loc-2"])


def _duplicate(result, records):
    return replace(result, mappings=[*result.mappings, result.mappings[0]])


def _unexpected(result, records):
    extra = SinkEntityMapping("Location", "loc-99", "location", str(uuid.uuid4()), "created")
    return replace(result, mappings=[*result.mappings, extra])


def _conflicting(result, records):
    return replace(result, errors=[SinkError("Location", "loc-1", "Also failed.")])


def _empty_skip(result, records):
    first = replace(result.mappings[0], status="skipped", target_entity_id="")
    return replace(result, mappings=[first, *result.mappings[1:]])


@pytest.mark.asyncio
@pytest.mark.parametrize("change, needle", [
    (_drop, "no outcome for Location loc-2"),
    (_duplicate, "more than one outcome for Location loc-1"),
    (_unexpected, "an outcome for Location loc-99, which was not in the batch"),
    (_conflicting, "more than one outcome for Location loc-1"),
    (_empty_skip, "no Celerp record for Location loc-1"),
], ids=["missing", "duplicate", "unexpected", "conflicting", "skipped-without-target"])
async def test_sink_outcomes_must_match_the_batch_one_to_one(real_engine, migration_env, change, needle):
    from celerp.services import migrations

    sink = migration_env["sink"]
    sink.batch_size = 10
    _tamper(sink, change)
    run_id, company_id, _ = await staged_run(real_engine, spec=_spec(3))

    await migrations.run_migration(run_id)

    run = await load_run(real_engine, run_id)
    assert run.status == "failed"
    assert run.error_summary["error_class"] == "SinkContractError"
    assert needle in run.error_summary["message"]
    assert run.phase_state[PHASE]["cursor"] == 0
    assert await count(real_engine, "locations", "company_id = :c", c=company_id) == 0
    assert await _location_maps(real_engine, run_id) == 0


@pytest.mark.asyncio
async def test_a_batch_of_idempotent_replays_succeeds(real_engine, migration_env):
    from celerp.services import migrations

    run_id, company_id, _ = await staged_run(real_engine)
    await migrations.run_migration(run_id)
    assert (await load_run(real_engine, run_id)).status == "ready_to_finalize"

    await resume_run(real_engine, run_id)  # a re-run replays every phase; every record already exists

    run = await load_run(real_engine, run_id)
    assert run.status == "ready_to_finalize", run.error_summary
    assert (run.phase_state[PHASE]["created"], run.phase_state[PHASE]["skipped"]) == (0, 3)
    assert await count(real_engine, "locations", "company_id = :c", c=company_id) == 3
    assert await count(real_engine, "migration_entity_maps", "migration_run_id = :r", r=run_id) == 5


@pytest.mark.asyncio
async def test_a_missing_mapping_fails_the_run_before_reconciliation(real_engine, migration_env, monkeypatch):
    """Financial reconciliation passes here (every location is written); only the
    completeness gate can see that one source record has no durable mapping."""
    from celerp.services import migrations

    real_record = migrations._record_mappings

    async def lose_one(session, run_id, group, mappings, targets):
        await real_record(session, run_id, group, [m for m in mappings if m.source_external_id != "loc-2"],
                          targets)

    monkeypatch.setattr(migrations, "_record_mappings", lose_one)
    sink = migration_env["sink"]
    reconciled = []
    real_reconcile = type(sink).reconcile

    async def reconcile(context, expectations):
        reconciled.append(True)
        return await real_reconcile(sink, context, expectations)

    sink.reconcile = reconcile
    run_id, company_id, _ = await staged_run(real_engine)

    await migrations.run_migration(run_id)

    run = await load_run(real_engine, run_id)
    assert run.status == "failed"
    assert run.current_phase == "reconciliation"
    assert run.phase_state["reconciliation"]["status"] == "failed"
    assert run.phase_state.get("ready_to_finalize", {}).get("status") != "done"
    assert run.error_summary["error_class"] == "IncompleteMigrationError"
    assert run.error_summary["message"] == "1 source record has no imported Celerp record: Location (1)."
    assert run.error_summary["missing"] == "Location loc-2"
    assert "Store 2" not in str(run.error_summary)
    assert reconciled == []
    assert run.reconciliation == {}
    assert await count(real_engine, "locations", "company_id = :c", c=company_id) == 3


@pytest.mark.asyncio
async def test_journey_interrupted_migration_is_retry_safe(real_client, real_engine, migration_env):
    """Journey 6: a sink failure mid-batch fails the run at its previous cursor, the
    owner's live company keeps working, and a resume imports everything once."""
    from celerp.services import migrations

    sink = migration_env["sink"]
    owner_token = await register_admin(real_client)
    run_id = await migrate_as_owner(real_client, owner_token)
    rid = uuid.UUID(run_id)
    company_id = (await load_run(real_engine, rid)).company_id
    _tamper(sink, _reject("loc-2"))

    await migrations.run_migration(rid)

    run = await load_run(real_engine, rid)
    assert run.status == "failed" and run.phase_state[PHASE]["cursor"] == 0
    assert await count(real_engine, "locations", "company_id = :c", c=company_id) == 0

    r = await real_client.get("/companies/me", headers=auth(owner_token))
    assert r.status_code == 200 and r.json()["name"] == "Perm Co"
    r = await real_client.post("/companies/me/locations", headers=auth(owner_token),
                               json={"name": "Back room", "type": "warehouse"})
    assert r.status_code == 200, r.text

    _heal(sink)
    r = await real_client.post(f"/migrations/{run_id}/start", headers=auth(owner_token))
    assert r.status_code == 202, r.text
    await migrations.run_migration(rid)

    run = await load_run(real_engine, rid)
    assert run.status == "ready_to_finalize", run.error_summary
    assert [row["result"] for row in run.reconciliation["rows"]] == ["pass"]
    assert await count(real_engine, "locations", "company_id = :c", c=company_id) == 3
    async with real_engine.connect() as conn:
        dupes = (await conn.execute(text(
            "SELECT count(*) FROM (SELECT source_type, source_external_id FROM migration_entity_maps "
            "WHERE migration_run_id = :r GROUP BY 1, 2 HAVING count(*) > 1) d"), {"r": rid})).scalar_one()
    assert dupes == 0
    assert await count(real_engine, "migration_entity_maps", "migration_run_id = :r", r=rid) == 5


_RESULT_NAMES = {"RecordOutcome", "ImportOutcome", "OutcomeStatus", "ROUTE_ERROR_LIMIT"}


def _stale_result_names() -> list[str]:
    """Every file of the app or its tests, the modules' own included, that imports a result name
    from the migration sink helpers, and the sink helpers file if it defines one."""
    import ast
    import shipped_sources

    stale = []
    for path in [*(p for _rel, p in shipped_sources.shipped_sources()), *shipped_sources.suite_sources()]:
        rel = path.relative_to(shipped_sources.REPO).as_posix()
        for node in ast.walk(ast.parse(path.read_text())):
            if (isinstance(node, ast.ImportFrom) and node.module == "celerp.services.migration_core_sink"
                    and _RESULT_NAMES & {a.name for a in node.names}):
                stale.append(rel)
            if path.name == "migration_core_sink.py" and isinstance(node, (ast.ClassDef, ast.Assign)) and (
                    getattr(node, "name", None) in _RESULT_NAMES
                    or any(getattr(t, "id", None) in _RESULT_NAMES for t in getattr(node, "targets", []))):
                stale.append(f"{rel} defines {getattr(node, 'name', 'a result name')}")
    return stale


def test_import_outcomes_live_in_a_neutral_module():
    """Every importer, standalone or migration, reports through one results module;
    the migration sink helpers neither define nor re-export it."""
    import importlib

    results = importlib.import_module("celerp.importers.results")
    assert results.RecordOutcome.__module__ == results.ImportOutcome.__module__ == "celerp.importers.results"
    assert _stale_result_names() == []


def test_a_result_name_imported_from_the_sink_helpers_is_found_in_every_source_and_test(tmp_path, monkeypatch):
    """The check reads the app's code, the core tests at any depth and each module's own tests:
    a file in any of them that imports a result name from the sink helpers is named."""
    import shipped_sources

    stale = "from celerp.services.migration_core_sink import RecordOutcome\n"
    files = ["celerp/services/importer.py", "default_modules/celerp-sample/celerp_sample/routes.py",
             "default_modules/celerp-sample/tests/test_sample.py", "tests/test_core.py", "tests/deep/test_nested.py"]
    for rel in [*files, "celerp/services/clean.py", "default_modules/celerp-sample/tests/test_clean.py"]:
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(stale if rel in files else "from celerp.importers.results import RecordOutcome\n")
    monkeypatch.setattr(shipped_sources, "REPO", tmp_path)
    assert sorted(_stale_result_names()) == sorted(files)


def test_a_rejected_batch_names_each_record_with_its_keyed_reason_in_the_readers_language():
    """A batch a record refused fails with a keyed refusal: each record (its source type and
    id) with the refusal the write raised, a reason given as text kept as written, ten named
    and the rest counted; the run's error reads in the reader's language."""
    from types import SimpleNamespace

    from celerp.accounting_roles import catalog_refusal
    from celerp.importers.results import RecordOutcome
    from celerp.importers.sinks import MigrationBatchError
    from celerp.services.migration_core_sink import sink_result
    from celerp.services.migrations import _error_view, _failure_details
    from test_helpers import in_language

    keyed = catalog_refusal("import.record.not_found")
    record = SimpleNamespace(source_type="Location", source_external_id="loc-1")
    result = sink_result([record], [RecordOutcome("", "failed", keyed)], "location")
    assert result.errors[0].message == keyed
    assert sink_result([record], [RecordOutcome("", "failed")], "location").errors[0].message["message_key"] \
        == "migration.record_not_imported"

    errors = [SinkError("Location", "loc-1", keyed), SinkError("Item", "sku-2", "Negative quantity.")] \
        + [SinkError("Item", f"x-{n}", "Bad.") for n in range(10)]
    exc = MigrationBatchError(errors)
    refusal = exc.refusal
    assert refusal["message_key"] == "migration.batch_not_saved"
    assert refusal["params"]["n"] == 12
    reasons = refusal["params"]["reasons"]
    assert len(reasons) == 10 and {r["message_key"] for r in reasons} == {"import.record_refused"}
    assert reasons[0]["params"] == {"entity_id": "Location loc-1", "refusal": keyed}
    assert reasons[1]["params"]["refusal"]["message_key"] == "error.refusal_as_written"
    assert refusal["also"] == [catalog_refusal("migration.batch_more", n=2)]
    assert str(exc).startswith("12 records could not be imported, so this batch was not saved.")
    assert "Item sku-2: Negative quantity." in str(exc) and str(exc).endswith("And 2 more.")
    assert MigrationBatchError(errors[:1]).refusal["message_key"] == "migration.batch_not_saved_one"

    count, details = _failure_details(exc)
    assert count == 12
    run = SimpleNamespace(error_summary={"phase": PHASE, "message": str(exc), **details})
    assert _error_view(run)["message"] == str(exc)
    from ui import i18n

    i18n.set_lang("th")
    try:
        thai = _error_view(run)["message"]
    finally:
        i18n.set_lang("en")
    assert thai == in_language("th", {**details, "message": str(exc)}) != str(exc)
    assert "loc-1" in thai


def test_a_refused_batch_reads_its_reasons_as_sentences_and_closes_the_count_of_the_rest():
    """The reasons of a refused batch read as one sentence closed by a full stop when they
    are fragments, so "And n more." starts its own sentence, and that one ends in a full stop too."""
    from celerp.importers.sinks import REPORTED_RECORD_LIMIT, MigrationBatchError

    errors = [SinkError(source_type="Customer", source_external_id=f"c-{i}", message="needs a name")
              for i in range(REPORTED_RECORD_LIMIT + 2)]
    text = str(MigrationBatchError(errors))
    assert text.endswith("Customer c-9: needs a name. And 2 more."), text
    assert "needs a name; Customer c-1: needs a name" in text
