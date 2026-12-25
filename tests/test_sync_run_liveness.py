"""A sync run is shown running only while a live holder owns its connector's execution
lease. A process killed mid-sync (power loss, crash, forced quit) runs no Python after
the kill: the database keeps the lease it took and the run row _begin_run wrote. Once
that lease lapses, the run ends as interrupted with its own reason and next step, both
when the app starts again with no new sync (the sweeper) and when the next sync of that
connector takes the lease over, and no other company's or resource's run is touched."""
from __future__ import annotations

import ast
import json
from datetime import datetime, timezone

import pytest

from celerp.connectors.base import SyncDirection, SyncResult
from migration_support import real_client, real_engine  # noqa: F401
from shipped_sources import APP_ROOTS, REPO
from test_sync_plan_history import shop  # noqa: F401
from ui.i18n import t



async def _killed_holder(cid: str, entity: str, connector: str = "woocommerce") -> int:
    """What a killed process leaves: its lease taken, its run row begun, nothing after."""
    from celerp import connectors
    from celerp.connectors import execution
    from celerp.connectors.sync_runner import _begin_run, _resource_of

    ex = execution.Execution(company_id=cid, connector=connector, purpose="schedule",
                             resources=[_resource_of(entity)])
    with execution._internal():
        await execution._acquire(ex, connectors.get(connector))
    return await _begin_run(cid, connector, entity, "inbound", datetime.now(timezone.utc))


async def _lapse(cid: str) -> None:
    """The lease TTL passes with no renewal: the killed holder is gone."""
    import sqlalchemy as sa

    from celerp.db import get_session_ctx

    async with get_session_ctx() as session:
        await session.execute(sa.text(
            "UPDATE connector_execution_heartbeats SET expires_at = now() - interval '1 second' "
            "WHERE company_id = :c AND holder IS NOT NULL"), {"c": cid})
        await session.commit()


async def _run(run_id: int):
    from celerp.db import get_session_ctx
    from celerp.models.sync_run import SyncRun

    async with get_session_ctx() as session:
        return await session.get(SyncRun, run_id)


def _view(entity: str, run) -> str:
    from fasthtml.common import to_xml

    from ui.routes.settings_connectors import _connector_status_view

    return to_xml(_connector_status_view("woocommerce", {entity: run}))


def _assert_interrupted(run) -> None:
    assert run.finished_at is not None and run.status == "failed", (run.status, run.finished_at)
    assert json.loads(run.errors_json) == [t("connectors.sync_app_stopped", service="WooCommerce")]
    html = _view(run.entity, run)
    assert "Syncing" not in html and "delay:2s" not in html, html


async def _assert_running(run_id: int) -> None:
    run = await _run(run_id)
    assert run.finished_at is None and run.status == "running", (run.status, run.errors_json)


async def _second_shop(real_engine, monkeypatch) -> tuple[str, str]:
    """Another company, on a connection of its own."""
    from company_backup_support import company, owner
    from connector_test_support import connected, stand_in_connector

    name = stand_in_connector(monkeypatch, "liveness", like="woocommerce")
    user = await owner(real_engine, email="second@example.com")
    cid = str(await company(real_engine, user, "Second Trading", "second-marker"))
    await connected(cid, name, {"products": "inbound", "orders": "inbound"})
    return cid, name


async def test_a_killed_sync_ends_interrupted_when_the_app_starts_again(shop, real_engine, monkeypatch):
    from celerp.connectors.execution import sweep_reruns

    cid, _ = shop
    other, name = await _second_shop(real_engine, monkeypatch)
    killed = await _killed_holder(cid, "products")
    live = await _killed_holder(other, "products", name)   # another company's lease still held
    await sweep_reruns()
    await _assert_running(killed)   # its lease has not lapsed: by the lease it is still live
    await _lapse(cid)
    await sweep_reruns()            # the app is back: the sweeper runs at start and every tick
    _assert_interrupted(await _run(killed))
    await _assert_running(live)


async def test_the_next_sync_ends_a_killed_run_it_takes_over(shop, real_engine, monkeypatch):
    from celerp import connectors
    from celerp.connectors.sync_runner import run_sync
    from celerp.connectors.woocommerce import WooCommerceConnector

    cid, _ = shop
    other, name = await _second_shop(real_engine, monkeypatch)
    killed = await _killed_holder(cid, "products")
    orders = await _killed_holder(cid, "orders")      # another resource of the same connection
    elsewhere = await _killed_holder(other, "products", name)
    await _lapse(cid)
    await _lapse(other)

    async def products(self, ctx, **_kw):
        return SyncResult(entity="products", direction=SyncDirection.INBOUND, created=1)

    monkeypatch.setattr(WooCommerceConnector, "sync_products", products)
    result = await run_sync(connectors.get("woocommerce"), cid, "products", purpose="schedule")
    assert result.created == 1 and not result.errors, result
    _assert_interrupted(await _run(killed))
    await _assert_running(orders)       # its lease was not taken over: the sweeper ends it
    await _assert_running(elsewhere)


async def test_a_run_ended_by_its_holder_keeps_its_own_outcome(shop):
    """The sweeper ends only rows still running: a finished run is never rewritten."""
    from celerp.connectors.execution import sweep_reruns
    from celerp.connectors.sync_runner import _finish_run

    cid, _ = shop
    run_id = await _killed_holder(cid, "products")
    now = datetime.now(timezone.utc)
    await _finish_run(run_id, cid, SyncResult(entity="products", direction=SyncDirection.INBOUND, created=2),
                      now, "success")
    await _lapse(cid)
    await sweep_reruns()
    run = await _run(run_id)
    assert (run.status, run.created_count, run.errors_json) == ("success", 2, None)


# -- one ending writer -----------------------------------------------------------------

# Where a SyncRun row may get its status or finished_at: _begin_run inserts a run (running,
# or finished in one write when refused); _end_runs is the one writer that ends one;
# record_connector_reset inserts the reset marker, a row that is never a run.
_INSERTERS = {"_begin_run", "record_connector_reset"}
_ENDER = "_end_runs"


def _product_files():
    for top in APP_ROOTS:
        for path in sorted((REPO / top).rglob("*.py")):
            rel = path.relative_to(REPO).as_posix()
            if "/tests/" in rel or "/migrations/" in rel or "/alembic/" in rel:
                continue
            yield rel, path


def run_row_writers(files) -> list[str]:
    """Every place outside the allowed writers that writes a run row's status or end."""
    bad: list[str] = []
    for rel, path in files:
        source = path.read_text(encoding="utf-8")
        if "SyncRun" not in source and "sync_runs" not in source and "finished_at" not in source:
            continue
        tree = ast.parse(source)
        for func in ast.walk(tree):
            if not isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for node in ast.walk(func):
                where = f"{rel}:{getattr(node, 'lineno', 0)} {func.name}"
                if isinstance(node, ast.Call):
                    name = getattr(node.func, "id", getattr(node.func, "attr", ""))
                    args = [getattr(a, "id", getattr(a, "attr", "")) for a in node.args]
                    if name == "SyncRun" and func.name not in _INSERTERS:
                        bad.append(f"{where}: SyncRun(...)")
                    if name in ("update", "insert", "delete") and "SyncRun" in args and func.name != _ENDER:
                        bad.append(f"{where}: {name}(SyncRun)")
                elif isinstance(node, (ast.Assign, ast.AugAssign, ast.AnnAssign)):
                    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                    for target in targets:
                        if isinstance(target, ast.Attribute) and target.attr == "finished_at" \
                                and not rel.startswith("ui/handoff"):
                            bad.append(f"{where}: .finished_at =")
                elif isinstance(node, ast.Constant) and isinstance(node.value, str) \
                        and "sync_runs" in node.value.lower() and any(
                            verb in node.value.upper() for verb in ("UPDATE ", "INSERT ", "DELETE ")):
                    bad.append(f"{where}: SQL on sync_runs")
    return bad


def test_every_run_row_end_goes_through_the_one_ending_writer():
    assert run_row_writers(_product_files()) == []


def test_the_guard_flags_a_second_ending_writer(tmp_path):
    mutant = tmp_path / "mutant.py"
    mutant.write_text(
        "import sqlalchemy as sa\nfrom celerp.models.sync_run import SyncRun\n"
        "async def recover(session):\n"
        "    await session.execute(sa.update(SyncRun).values(status='failed'))\n"
        "    session.add(SyncRun(status='failed'))\n"
        "    await session.execute(sa.text('UPDATE sync_runs SET finished_at = now()'))\n")
    assert len(run_row_writers([("celerp/mutant.py", mutant)])) == 3


def test_a_refused_execution_says_the_refusal_not_the_generic_stop():
    """A refusal is kept as its own keyed reason, or the keyed refusal it carries; any other
    stop of the execution reads as the generic one."""
    from types import SimpleNamespace

    from celerp.accounting_roles import catalog_refusal
    from celerp.connectors.execution import ExecutionError, ExecutionRefused
    from celerp.connectors.sync_runner import stop_reason

    shop_ = SimpleNamespace(display_name="Shop", name="shopify")
    assert json.loads(stop_reason(shop_, ExecutionRefused("not_connected")))["message_key"] == "connectors.fail_not_connected"
    carried = catalog_refusal("connectors.fail_store_changed", service="Shop")
    assert json.loads(stop_reason(shop_, ExecutionRefused("store_changed", carried))) == carried
    assert stop_reason(shop_, ExecutionError("boom")) == t("connectors.sync_stopped", service="Shop", detail="boom")
