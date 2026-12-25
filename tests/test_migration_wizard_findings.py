# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""The wizard and runtime findings of the single-file imports: each source file is
recognised by exactly one reader, the upload takes one file with no extension filter and
says when the scan limit was hit, a mapping error sends the user to Mapping, Review shows
the chosen currency, the finish step proposes posting accounts from the source's own
account types, an inactive account with a balance is kept active and said, a restart that
nobody can perform is asked of the user instead of stopping Celerp, and nothing of the
export-set flow is left in the product or its languages."""
from __future__ import annotations

import asyncio
import json
import re
import uuid
from datetime import date
from decimal import Decimal
from html import unescape
from pathlib import Path

import httpx
import pytest

from fixtures.manager_io.support import artifact
from fixtures.sage50_ptb import build as ptb_build
from migration_support import (  # noqa: F401 - fixtures
    auth,
    code_config,
    load_run,
    maker,
    migration_env,
    real_client,
    real_engine,
)
from shipped_sources import shipped_sources, ui_sources
from test_migration_e2e import migrate
from test_migration_preflight import (  # noqa: F401 - fixtures
    _bootstrap_start,
    _install_accounting,
    module_dir,
    no_journal_sink,
)
from test_setup_migration_ui import (  # noqa: F401 - fixtures
    SCAN_COOKIE,
    _UPLOAD,
    _cookie_value,
    _page,
    _visible,
    fake_api,
    router,
    ui,
)
from fasthtml.common import to_xml
from ui.i18n import date_text, t

ROOT = Path(__file__).resolve().parents[1]
ETB = {"mappings": {"currency": "ETB"}}


# ── One reader per file ──────────────────────────────────────────────────────

def _fixture(kind: str) -> tuple[str, bytes]:
    if kind == "sage50":
        return "Books.ptb", ptb_build.ptb()
    if kind in ("qbw", "qbb"):
        from fixtures.qbd.support import backup, company_file
        return ("Company.QBW", company_file()) if kind == "qbw" else ("Company.QBB", backup(company_file()))
    if kind == "express_backup":
        from fixtures.express import build
        return "Company.5", build.backup()
    if kind == "express_zip":
        from fixtures.express import build
        return "Company.zip", build.folder_zip()
    if kind == "quickbooks_online":
        from fixtures.qbo_export import build
        return "QuickBooks Online export.zip", build.export_zip()
    if kind == "xero":
        from fixtures.xero_snapshot import build
        return "xero-snapshot.json", build.snapshot_bytes()
    if kind == "manager_io":
        return "basic.manager", (Path(__file__).parent / "fixtures" / "manager_io" / "basic.manager").read_bytes()
    if kind == "odoo":
        from fixtures.odoo_backup import build
        return "odoo.zip", build.backup(17)
    raise AssertionError(kind)


@pytest.mark.parametrize("kind, expected", [
    ("sage50", "sage50"), ("qbw", "qbd"), ("qbb", "qbd"), ("express_backup", "express"),
    ("express_zip", "express"), ("quickbooks_online", "quickbooks_online"), ("xero", "xero"),
    ("manager_io", "manager_io"), ("odoo", "odoo"),
])
def test_detect_exactly_one_adapter_per_fixture(tmp_path, kind, expected):
    from celerp.importers.adapters import registry

    name, data = _fixture(kind)
    path = tmp_path / name
    path.write_bytes(data)
    matched = [a.key for a in registry._ADAPTERS if a.detect([artifact(path)]).matched]
    assert matched == [expected]


# ── Upload panel (BC1, G2) ───────────────────────────────────────────────────

async def test_upload_input_has_no_accept_filter(ui, fake_api):
    """The file input takes any file, so an unexpected one reaches the scan and its refusal
    message instead of being hidden by the browser's file picker."""
    page = _page(await ui.get("/setup/migrate"))
    inputs = re.findall(r"<input[^>]*type=\"file\"[^>]*>", page)
    assert inputs, page
    assert all("accept=" not in tag for tag in inputs)
    assert all(" multiple" not in tag for tag in inputs)        # one file outside several mode


async def test_upload_429_shows_wait_message(ui, fake_api, monkeypatch):
    handle = fake_api.handle

    async def limited(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path in ("/migrations/bootstrap/scan", "/migrations/scan"):
            await request.aread()
            return httpx.Response(429, json={"detail": "Rate limit exceeded: 5 per 1 minute"})
        return await handle(request)

    monkeypatch.setattr(fake_api, "handle", limited)
    r = await ui.post("/setup/migrate/scan", files=_UPLOAD, data={"source": "manager_io"})
    text = _visible(r)
    assert "Too many scans in a minute; wait a minute and upload again" in text
    assert "Rate limit exceeded" not in text
    assert 'type="file"' in _page(r)                             # still the upload panel


# ── Coverage to Mapping (G5) and Review (G6) ─────────────────────────────────

def _currency_scan(fake_api, token: str) -> None:
    scan = fake_api.scans[token]["scan"]
    scan["questions"] = [{"key": "currency", "source_type": "Company", "source_external_id": "company",
                          "label": "Currency of these books", "options": ["ETB", "USD", "THB"],
                          "suggested": None}]


async def _scanned(ui, fake_api) -> str:
    r = await ui.post("/setup/migrate/scan", files=_UPLOAD, data={"source": "manager_io"})
    token = _cookie_value(r, SCAN_COOKIE)
    ui.cookies.set(SCAN_COOKIE, token)
    _currency_scan(fake_api, token)
    return token


async def test_coverage_question_error_goes_to_mapping(ui, fake_api, monkeypatch):
    await _scanned(ui, fake_api)
    handle = fake_api.handle
    refusal = "Choose the currency these books are kept in."

    async def refuse(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/decisions"):
            await request.aread()
            return httpx.Response(422, json={"detail": {"message": refusal, "errors": [
                {"field": "currency", "message": refusal}]}})
        return await handle(request)

    monkeypatch.setattr(fake_api, "handle", refuse)
    r = await ui.post("/setup/migrate/decisions", data={"mode": "full_history"}, follow_redirects=True)
    page = _page(r)
    assert t("migration.mapping_title") in _visible(r)
    assert 'name="step" value="mapping"' in page
    # The refusal sits under the currency question, not in the page's flash.
    label = page.index("Currency of these books")
    assert page.find(refusal, label) > label


async def test_coverage_other_error_stays_on_coverage(ui, fake_api, monkeypatch):
    await _scanned(ui, fake_api)
    handle = fake_api.handle

    async def refuse(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/decisions"):
            await request.aread()
            return httpx.Response(422, json={"detail": {"message": "Choose a cutover date.", "errors": [
                {"field": "cutover_date", "message": "Choose a cutover date."}]}})
        return await handle(request)

    monkeypatch.setattr(fake_api, "handle", refuse)
    r = await ui.post("/setup/migrate/decisions", data={"mode": "cutover"}, follow_redirects=True)
    assert "Choose a cutover date." in _visible(r)
    assert 'name="step" value="mapping"' not in _page(r)


async def test_review_shows_chosen_currency(ui, fake_api):
    token = await _scanned(ui, fake_api)
    fake_api.scans[token]["scan"]["base_currency"] = None
    fake_api.scans[token]["scan"]["decisions"] = {"mode": "full_history", "cutover_date": None,
                                                 "mappings": {"currency": "THB"}}
    text = re.sub(r"<[^>]+>", " ", _visible(await ui.get("/setup/migrate/review")))
    row = text[text.index(t("migration.base_currency")):]
    assert row.split(t("migration.period"))[0].split() == [*t("migration.base_currency").split(), "THB"]


# ── Several mode ─────────────────────────────────────────────────────────────

async def test_several_mode_offers_no_xero(ui, router, fake_api, monkeypatch):
    from test_setup_migration_ui import _SOURCES, _owner

    sources = [*_SOURCES, {"key": "xero", "display_name": "Xero", "fetched": True,
                           "artifacts": [{"key": "snapshot", "label": "Xero", "extensions": [".json"],
                                          "max_bytes": 1024 ** 3}]}]
    monkeypatch.setattr("test_setup_migration_ui._SOURCES", sources)
    _owner(ui)
    page = _page(await ui.get("/setup/new-company/migrate/several"))
    text = _visible(await ui.get("/setup/new-company/migrate/several"))
    assert "Xero" in text
    assert "Xero is read by signing in, not from a file" in text
    assert not re.search(r"<input[^>]*value=\"xero\"", page)    # no upload choice for it


# ── Posting accounts from the source's account types (G7) ───────────────────

def _roles(rows: list[dict]) -> dict[str, dict]:
    return {r["role"]: r for r in rows}


async def _readiness(engine, company_id) -> dict[str, dict]:
    from celerp.services.posting_readiness import readiness

    async with maker(engine)() as s:
        return _roles(await readiness(s, company_id) or [])


async def test_posting_suggestions_from_source_types(real_engine, monkeypatch, tmp_path):
    """Receivable, payable and retained earnings arrive preselected from the `.ptb` account
    types; sales and general expense are suggested from the one account of their side even
    when its name matches no role; a role the chart cannot serve stays empty."""
    monkeypatch.setitem(ptb_build.CHART, "39000", (10, "Retained Earnings", 18, 0, Decimal("0.00")))
    run, rejected = await migrate(real_engine, ptb_build.ptb(), "Books.ptb", {"mode": "full_history", **ETB},
                                  monkeypatch, tmp_path / "base")
    assert rejected == []
    rows = await _readiness(real_engine, run.company_id)
    assert rows["receivable"]["preselect"] == "11000"
    assert rows["payable"]["preselect"] == "20000"
    assert rows["retained_earnings"]["preselect"] == "39000"
    assert rows["sales_revenue"]["suggested"] == "40000"
    # The only expense account is inactive: nothing fits, the role stays empty.
    assert rows["general_expense"]["suggested"] is None and rows["general_expense"]["preselect"] is None
    assert rows["general_expense"]["candidates"] == []


async def test_posting_suggestion_without_name_match(real_engine, monkeypatch, tmp_path):
    monkeypatch.setitem(ptb_build.CHART, "40000", (7, "Consulting Fees", 21, 0, Decimal("0.00")))
    monkeypatch.setitem(ptb_build.CHART, "64100", (10, "Rent", 24, 0, Decimal("0.00")))
    run, rejected = await migrate(real_engine, ptb_build.ptb(), "Books.ptb", {"mode": "full_history", **ETB},
                                  monkeypatch, tmp_path / "renamed")
    assert rejected == []
    rows = await _readiness(real_engine, run.company_id)
    assert rows["sales_revenue"]["suggested"] == "40000"
    assert rows["general_expense"]["suggested"] == "64100"
    assert rows["sales_revenue"]["current"] is None                # proposed, never set


# ── Inactive account with a balance (G8) ─────────────────────────────────────

def _manifest(tmp_path, data: bytes):
    from celerp.importers.adapters.base import MigrationDecisions
    from celerp.importers.adapters.sage50.adapter import Sage50Adapter
    from celerp.importers.schema import CIFMode

    path = tmp_path / "Books.ptb"
    path.write_bytes(data)
    return Sage50Adapter().build_manifest(
        [artifact(path)], MigrationDecisions(mode=CIFMode.FULL_HISTORY, mappings={"currency": "ETB"}))


def test_inactive_account_with_balance_warns(tmp_path):
    base = _manifest(tmp_path, ptb_build.ptb())
    quiet = next(a for a in base.bundle.accounts if a.code == "64000")
    assert quiet.is_active is False                               # no balance: kept inactive

    tables = ptb_build.company()
    ptb_build.add_journal(tables, dict(TransactionDate=ptb_build.PERIOD_ENDS[1], JournalEx=ptb_build.GENERAL,
                                       Reference="GJ9", Description="Supplies"),
                          [("64000", "20.00", ptb_build.LINE, 0, "0", "Supplies"),
                           ("10200", "-20.00", ptb_build.LINE, 0, "0", "Supplies")])
    moved = _manifest(tmp_path, ptb_build.ptb(tables))
    account = next(a for a in moved.bundle.accounts if a.code == "64000")
    assert account.is_active is True
    # The added journal changes its own row's count; the warning is the one new kind of row.
    added = [r for r in moved.coverage if r.source_type not in {b.source_type for b in base.coverage}]
    assert len(added) == 1
    assert "Office Supplies" in f"{added[0].source_type} {added[0].note}"


# ── Restart with nobody to perform it (G4, BC5) ──────────────────────────────

@pytest.fixture
def sigterms(tmp_path, monkeypatch):
    from celerp.routers import system

    sent: list[int] = []
    sentinel = tmp_path / "cfg" / ".restart_requested"
    monkeypatch.setattr(system, "_restart_sentinel_path", lambda: sentinel)
    monkeypatch.setattr(system, "_send_sigterm", lambda: sent.append(1))
    return sent, sentinel


async def test_restart_without_supervisor_asks_for_start(
        real_engine, real_client, code_config, no_journal_sink, module_dir, sigterms, monkeypatch, tmp_path):
    from celerp.config import is_supervised
    from celerp.modules import requirements
    from celerp.routers import system
    from ui.routes.migrations import _progress_fragment

    sent, sentinel = sigterms
    monkeypatch.delenv("CELERP_SUPERVISED", raising=False)
    assert is_supervised() is False
    assert requirements.schedule_restart() is False
    await asyncio.sleep(0.7)
    assert sent == [] and not sentinel.exists()

    # Supervised but the sentinel cannot be written: not scheduled, nothing stopped.
    monkeypatch.setenv("CELERP_SUPERVISED", "1")
    blocked = tmp_path / "file"
    blocked.write_text("")
    monkeypatch.setattr(system, "_restart_sentinel_path", lambda: blocked / ".restart_requested")
    assert requirements.schedule_restart() is False
    await asyncio.sleep(0.7)
    assert sent == []

    # The run that waits for its modules tells the user to start Celerp by hand.
    monkeypatch.delenv("CELERP_SUPERVISED", raising=False)
    _install_accounting(module_dir, monkeypatch)
    r, _ = await _bootstrap_start(real_client)
    assert r.status_code == 201, r.text
    body = r.json()
    run = await load_run(real_engine, uuid.UUID(body["run_id"]))
    assert run.source_summary["restart_by_hand"] is True
    view = (await real_client.get(f"/migrations/{body['run_id']}", headers=auth(body["access_token"]))).json()
    assert view["preparing"] is True and view["restart_by_hand"] is True
    await asyncio.sleep(0.7)
    assert sent == []
    html = to_xml(_progress_fragment(view))
    shown = unescape(html)
    assert t("migration.restart_by_hand") in shown and "celerp start" in t("migration.restart_by_hand")
    assert t("migration.preparing_notice") not in shown
    assert 'hx-trigger="every 2s"' in html and 'data-quiet-error="1"' in html


async def test_restart_with_supervisor_stops_for_respawn(sigterms, monkeypatch):
    from celerp.modules import requirements

    sent, sentinel = sigterms
    monkeypatch.setenv("CELERP_SUPERVISED", "1")
    assert requirements.schedule_restart() is True
    await asyncio.sleep(0.7)
    assert sent == [1] and sentinel.exists()


async def test_backup_restart_under_supervisor(sigterms, monkeypatch):
    """Restoring a company backup that changes the module set restarts Celerp under every
    launcher that respawns it, as before the supervisor check."""
    from celerp import config
    from celerp.services import backup_import

    sent, sentinel = sigterms
    monkeypatch.setenv("CELERP_SUPERVISED", "1")
    monkeypatch.setattr(config, "replace_enabled_modules", lambda modules: True)
    assert config.is_supervised() is True
    assert backup_import._apply_modules(["celerp-accounting"]) is True
    await asyncio.sleep(0.7)
    assert sent == [1] and sentinel.exists()


def test_supervisor_read_in_one_place():
    """`CELERP_SUPERVISED` is read only by `is_supervised`; `celerp start` sets it."""
    readers = [rel for rel, p in shipped_sources()
               if 'environ.get("CELERP_SUPERVISED")' in p.read_text(encoding="utf-8")]
    assert readers == ["celerp/config.py"]
    source = (ROOT / "celerp" / "config.py").read_text(encoding="utf-8")
    assert "def is_supervised()" in source


# ── Nothing of the export-set flow is left (P8, BC6) ─────────────────────────

_SAGE50_ERRORS = ("agency_accounts", "contact_missing", "currency", "distributions", "due", "flag", "id_twice",
                  "inconsistent", "retain_column", "row_type", "tax_type", "tb_last", "total_paid", "unbalanced",
                  "unmatched_account")
DELETED_KEYS = tuple(f"migration.{k}" for k in (
    *(f"err_sage50_{e}" for e in _SAGE50_ERRORS),
    "err_export_doc_status", "err_export_doc_total", "err_export_doc_type", "err_export_missing_from",
    "err_export_overlap", "err_export_tb_missing", "export_checklist_hint", "export_checklist_title",
    "export_col_file", "export_col_menu", "export_col_range", "export_col_received", "export_col_status",
    "export_complete", "export_no_checklist", "export_print", "export_range_all_documents", "export_range_ledger",
    "export_range_sage50_trial_balance", "export_range_tb_months", "export_remove", "export_remove_hint",
    "export_uploaded", "export_warning_sage50", "export_warning_xero", "sage50_absent_general",
    "sage50_absent_payments", "sage50_absent_purchases", "sage50_absent_receipts", "sage50_absent_sales",
    "err_no_export_set", "err_finish_export_set", "several_export_set", "export_not_ready",
))
DELETED_NAMES = ("X-Export-Draft-Kept",)
_LOCALES = [p for p in sorted((ROOT / "ui" / "locales").glob("*.json")) if p.stem != "i18n_source_identical_allowlist"]


def test_check_no_export_set_keys():
    assert len(_LOCALES) == 12
    assert len(DELETED_KEYS) == 49
    in_locales = {p.stem: sorted(set(DELETED_KEYS) & set(json.loads(p.read_text(encoding="utf-8"))))
                  for p in _LOCALES}
    assert {k: v for k, v in in_locales.items() if v} == {}
    named = []
    for path in [p for _, p in shipped_sources()] + ui_sources():
        text = path.read_text(encoding="utf-8")
        named += [f"{path.relative_to(ROOT)}: {n}" for n in (*DELETED_KEYS, *DELETED_NAMES) if n in text]
    assert named == []


# ── Xero by one sign-in (J4) ─────────────────────────────────────────────────

_XERO_SOURCE = {"key": "xero", "display_name": "Xero", "fetched": True,
                "artifacts": [{"key": "snapshot", "label": "Xero snapshot", "extensions": [".json"],
                               "max_bytes": 1024 ** 3}]}


def _with_xero(monkeypatch) -> None:
    from test_setup_migration_ui import _SOURCES
    monkeypatch.setattr("test_setup_migration_ui._SOURCES", [*_SOURCES, _XERO_SOURCE])


def _answer(body: dict, seen: list | None = None):
    def hook(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        return httpx.Response(200, json=body)
    return hook


async def test_bootstrap_source_page_says_xero_needs_a_login(ui, router, fake_api, monkeypatch):
    _with_xero(monkeypatch)
    page = _page(await ui.get("/setup/migrate"))
    assert t("migration.xero_snapshot_bootstrap") in page
    assert "/setup/migrate/xero" not in page
    assert "Xero snapshot (.json)" not in page          # no file to upload for it
    assert (await ui.get("/setup/migrate/xero")).status_code in (404, 405)


async def test_company_source_page_links_the_xero_sign_in(ui, router, fake_api, monkeypatch):
    from test_setup_migration_ui import _owner
    _with_xero(monkeypatch)
    _owner(ui)
    page = _page(await ui.get("/setup/new-company/migrate?source=xero"))
    assert re.search(r'<a[^>]*href="/setup/new-company/migrate/xero"[^>]*>Connect to Xero</a>', page)
    panel = _page(await ui.get("/setup/new-company/migrate/xero"))
    assert 'hx-post="/setup/new-company/migrate/xero"' in panel and "Connect to Xero" in panel


async def test_company_xero_read_signs_in_confirms_and_opens_coverage(ui, router, fake_api, monkeypatch):
    from test_setup_migration_ui import _owner
    _owner(ui)
    fid = str(uuid.uuid4())
    router.overrides[("POST", "/migrations/xero-snapshot")] = _answer(
        {"fetch_id": fid, "status": "signing_in", "authorize_url": "https://login.xero.com/x", "pages": {}})
    panel = _page(await ui.post("/setup/new-company/migrate/xero"))
    assert 'href="https://login.xero.com/x"' in panel
    assert f'hx-get="/setup/new-company/migrate/xero/{fid}"' in panel          # polls the read
    assert f'hx-post="/setup/new-company/migrate/xero/{fid}/stop"' in panel

    router.overrides[("POST", f"/migrations/xero-snapshot/{fid}/confirm")] = _answer(
        {"fetch_id": fid, "status": "fetching", "organisation": "Demo Org", "pages": {"Accounts": 2}})
    panel = _page(await ui.post(f"/setup/new-company/migrate/xero/{fid}/confirm"))
    assert t("migration.xero_snapshot_pages", resource="Accounts", pages=2) in panel

    stops: list[httpx.Request] = []
    router.overrides[("POST", f"/migrations/xero-snapshot/{fid}/stop")] = _answer(
        {"fetch_id": fid, "status": "stopped", "organisation": "Demo Org", "pages": {"Accounts": 2}}, stops)
    panel = _page(await ui.post(f"/setup/new-company/migrate/xero/{fid}/stop"))
    assert len(stops) == 1
    assert t("migration.xero_snapshot_stopped", attached=0, total=0, organisation="Demo Org") in panel

    router.overrides[("GET", f"/migrations/xero-snapshot/{fid}")] = _answer(
        {"fetch_id": fid, "status": "done", "scan_token": "tok-xero", "pages": {"Accounts": 2}})
    r = await ui.get(f"/setup/new-company/migrate/xero/{fid}", headers={"HX-Request": "true"})  # the panel's poll
    assert r.headers["HX-Redirect"] == "/setup/new-company/migrate/coverage"
    assert _cookie_value(r, SCAN_COOKIE) == "tok-xero"


async def test_company_xero_finished_read_offers_continue_and_discard_from_its_notice_and_from_a_start(
        ui, router, fake_api, monkeypatch):
    """The finished read's notice opens its page, and starting again returns it: both show it
    with Continue and Discard, and nothing reads Xero again until the owner discards it."""
    from test_setup_migration_ui import _owner
    _with_xero(monkeypatch)
    _owner(ui)
    fid, op = str(uuid.uuid4()), str(uuid.uuid4())
    done = {"fetch_id": fid, "operation_id": op, "status": "done", "organisation": "Demo Org",
            "scan_token": "tok-xero", "kept_until": "2027-01-04", "pages": {"Accounts": 2}}
    router.overrides[("GET", f"/migrations/xero-snapshot/{fid}")] = _answer(done)
    router.overrides[("POST", "/migrations/xero-snapshot")] = _answer(done)
    finished = t("migration.xero_snapshot_done", organisation="Demo Org", date=date_text(date(2027, 1, 4)))
    r = await ui.get(f"/setup/new-company/migrate/xero/{fid}")          # the notice's action_url
    assert r.status_code == 200 and "HX-Redirect" not in r.headers
    for page in (_page(r), _page(await ui.post("/setup/new-company/migrate/xero", headers={"HX-Request": "true"}))):
        assert unescape(finished) in unescape(page)
        assert re.search(rf'<button[^>]*hx-post="/setup/new-company/migrate/xero/{fid}"[^>]*>{t("btn.continue")}</button>', page)
        assert re.search(rf'<button[^>]*hx-post="/setup/new-company/migrate/xero/{fid}/stop"[^>]*>'
                         rf'{re.escape(t("migration.xero_snapshot_discard"))}</button>', page)
        assert op in page                                                 # Discard acts on this read only
    r = await ui.post(f"/setup/new-company/migrate/xero/{fid}", headers={"HX-Request": "true"})  # Continue
    assert r.headers["HX-Redirect"] == "/setup/new-company/migrate/coverage"
    assert _cookie_value(r, SCAN_COOKIE) == "tok-xero"

    # A finished read already moved in is not offered: the page starts a new read.
    router.overrides[("GET", f"/migrations/xero-snapshot/{fid}")] = _answer({**done, "scan_token": None})
    page = _page(await ui.get(f"/setup/new-company/migrate/xero/{fid}"))
    assert t("migration.xero_snapshot_discard") not in page
    assert unescape(t("migration.xero_snapshot_gone")) in unescape(page)            # says why it is gone
    assert 'hx-post="/setup/new-company/migrate/xero"' in page and "Connect to Xero" in page


async def test_company_xero_read_needing_an_account_shows_the_sign_in(ui, router, fake_api, monkeypatch):
    from test_setup_migration_ui import _owner
    _owner(ui)
    router.overrides[("POST", "/migrations/xero-snapshot")] = lambda request: httpx.Response(
        428, json={"detail": "A Celerp account is needed."})
    panel = _page(await ui.post("/setup/new-company/migrate/xero"))
    assert 'id="celerp-account-panel"' in panel
    assert t("account.gate_xero_snapshot_benefit") in panel


async def test_company_xero_confirm_refused_shows_the_refusal_over_the_read_as_it_stands(ui, router, fake_api):
    """A refused confirm or stop keeps the read on screen: the panel shows the refusal and the
    read's current state, read again from the server. A refused first look shows only the
    refusal, without asking the server twice."""
    from test_setup_migration_ui import _owner
    _owner(ui)
    fid = str(uuid.uuid4())
    looks: list[httpx.Request] = []
    router.overrides[("POST", f"/migrations/xero-snapshot/{fid}/confirm")] = lambda request: httpx.Response(
        409, json={"detail": "This read is already under way."})
    router.overrides[("GET", f"/migrations/xero-snapshot/{fid}")] = _answer(
        {"fetch_id": fid, "status": "fetching", "organisation": "Demo Org", "pages": {"Accounts": 2}}, looks)
    panel = _page(await ui.post(f"/setup/new-company/migrate/xero/{fid}/confirm"))
    assert "This read is already under way." in panel
    assert t("migration.xero_snapshot_pages", resource="Accounts", pages=2) in panel
    assert f'hx-post="/setup/new-company/migrate/xero/{fid}/stop"' in panel
    assert len(looks) == 1

    router.overrides[("GET", f"/migrations/xero-snapshot/{fid}")] = lambda request: (
        looks.append(request), httpx.Response(404, json={"detail": "No such read."}))[1]
    panel = _page(await ui.get(f"/setup/new-company/migrate/xero/{fid}"))
    assert "No such read." in panel and 'hx-post="/setup/new-company/migrate/xero"' in panel
    assert len(looks) == 2


async def test_company_xero_read_failed_for_the_sign_in_shows_the_account_panel(ui, router, fake_api, monkeypatch):
    from test_setup_migration_ui import _owner
    _owner(ui)
    fid = str(uuid.uuid4())
    for next_action, shown in (("sign_in", True), ("connect", False)):
        router.overrides[("GET", f"/migrations/xero-snapshot/{fid}")] = _answer(
            {"fetch_id": fid, "status": "failed", "error": "Xero access ended", "next_action": next_action,
             "pages": {}})
        panel = _page(await ui.get(f"/setup/new-company/migrate/xero/{fid}"))
        assert ('id="celerp-account-panel"' in panel) is shown, next_action


async def test_start_company_xero_read_sends_a_signed_in_user_home(ui, router, fake_api):
    from test_setup_migration_ui import _owner
    _owner(ui)
    seen: list[httpx.Request] = []
    router.overrides[("POST", "/migrations/start-company/xero-snapshot")] = _answer({"fetch_id": "x"}, seen)
    for r in (await ui.get("/setup/start-company/migrate/xero"),
              await ui.post("/setup/start-company/migrate/xero",
                            data={"email": "owner@example.com", "password": "secret-pass"})):
        assert (r.status_code, r.headers["location"]) == (302, "/")
    assert seen == []


async def test_start_company_xero_read_carries_the_sign_in_and_never_echoes_it(ui, router, fake_api):
    fid = str(uuid.uuid4())
    seen: list[httpx.Request] = []
    page = _page(await ui.get("/setup/start-company/migrate/xero"))
    assert 'id="xero-sign-in"' in page and 'hx-include="#xero-sign-in"' in page

    missing = _page(await ui.post("/setup/start-company/migrate/xero"))
    assert t("auth.email_password_required") in missing

    router.overrides[("POST", "/migrations/start-company/xero-snapshot")] = _answer(
        {"fetch_id": fid, "status": "fetching", "organisation": "Demo Org", "pages": {}}, seen)
    form = {"email": "owner@example.com", "password": "secret-pass"}
    panel = _page(await ui.post("/setup/start-company/migrate/xero", data=form))
    assert seen[0].headers["Authorization"].startswith("Basic ")
    assert "secret-pass" not in panel
    # The poll is a POST carrying the sign-in, never a GET with it in the query string.
    assert f'hx-post="/setup/start-company/migrate/xero/{fid}"' in panel and "hx-get" not in panel

    router.overrides[("GET", f"/migrations/start-company/xero-snapshot/{fid}")] = _answer(
        {"fetch_id": fid, "status": "done", "scan_token": "tok-sc"})
    r = await ui.post(f"/setup/start-company/migrate/xero/{fid}", data=form, headers={"HX-Request": "true"})
    assert r.headers["HX-Redirect"] == "/setup/start-company/migrate/coverage"
    assert _cookie_value(r, SCAN_COOKIE) == "tok-sc"
