# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""QuickBooks Online is read from the one zip Settings > Export data downloads: the zip
scans straight into a scan, a zip short of a report the import needs is refused naming
the report, and loose report files are refused with where to get the zip."""

from __future__ import annotations

import uuid
from functools import cache

import pytest

from celerp.importers.adapters.base import MigrationDecisions, ScanError
from celerp.importers.schema import CIFMode
from fixtures.manager_io.support import artifact
from fixtures.qbo_export import build as qbo
from migration_support import (  # noqa: F401 - fixtures
    assert_rebuilds_from_ledger,
    migration_env,
    real_client,
    real_engine,
    scan_upload,
    upload_parts,
)
from test_migration_e2e import _passing, migrate
from ui.i18n import refusal_text, t

FULL = MigrationDecisions(mode=CIFMode.FULL_HISTORY)
ZIP_NAME = "Harbour Trading export.zip"
LOOSE = "Upload the one zip from Settings > Export data"


@cache
def _zip() -> bytes:
    return qbo.export_zip()


def _adapter():
    from celerp.importers.adapters.exports import QuickBooksOnlineAdapter

    return QuickBooksOnlineAdapter()


def _one(tmp_path, name: str, data: bytes) -> list:
    folder = tmp_path / "upload"
    folder.mkdir(exist_ok=True)
    (folder / name).write_bytes(data)
    return [artifact(folder / name)]


def _with_qbo(monkeypatch) -> None:
    from celerp.importers.adapters import registry

    monkeypatch.setattr(registry, "_ADAPTERS", (*registry._ADAPTERS, _adapter()))


# ── The one zip ───────────────────────────────────────────────────────────────

def test_qbo_adapter_takes_one_zip():
    specs = type(_adapter()).artifact_specs
    assert len(specs) == 1 and specs[0].extensions == (".zip",)
    accepts = t("migration.qbo_accepts")
    assert "Settings > Export data" in accepts and "zip" in accepts
    assert "Journal report" not in accepts and "Trial Balance as of" not in accepts


@pytest.mark.asyncio
async def test_qbo_export_zip_reads_one_file(migration_env, monkeypatch, tmp_path):
    """The zip is recognised by its contents and opens a scan, not a checklist, with the
    company's books read from its members."""
    from celerp.importers.adapters.registry import detect_adapter
    from celerp.services import migration_scan_store as store

    _with_qbo(monkeypatch)
    files = _one(tmp_path, "export.zip", _zip())
    assert detect_adapter(files).key == "quickbooks_online"
    scan = _adapter().inspect(files)
    assert scan.company_name == qbo.COMPANY
    assert scan.base_currency == "GBP"
    assert scan.object_counts["Account"] == len(qbo.CHART)
    assert scan.object_counts["Journal"] > 0 and scan.object_counts["Invoice or bill"] > 0

    session = await store.create_scan(upload_parts((ZIP_NAME, _zip())), owner=store.company_owner(uuid.uuid4(), uuid.uuid4()))
    assert type(session) is store.ScanSession
    assert session.adapter_key == "quickbooks_online" and len(session.artifacts) == 1
    assert not hasattr(store, "DraftSession")


@pytest.mark.asyncio
async def test_qbo_zip_scans_through_bootstrap(client, migration_env, monkeypatch):
    _with_qbo(monkeypatch)
    r = await scan_upload(client, _zip(), name=ZIP_NAME)
    assert r.status_code == 200, r.text
    scan = r.json()["scan"]
    assert (scan["source_system"], scan["file_name"], scan["company_name"]) == (
        "quickbooks_online", ZIP_NAME, qbo.COMPANY)


@pytest.mark.asyncio
@pytest.mark.timeout(180)  # three years of trading through the real runner
async def test_qbo_zip_migrates_and_reconciles(real_engine, monkeypatch, tmp_path):
    """The zip migrates through the real runner with nothing rejected and every
    reconciliation check passing; replaying the ledger gives back the records stored."""
    run, rejected = await migrate(real_engine, _zip(), ZIP_NAME, {"mode": "full_history", "mappings": qbo.MAPPINGS}, monkeypatch, tmp_path)
    assert rejected == []
    _passing(run)
    measures = {r["check"] for r in run.reconciliation["rows"]}
    assert {"trial_balance_at", "ar_by_customer", "ap_by_supplier", "bank_cash"} <= measures
    await assert_rebuilds_from_ledger(real_engine, run.company_id)


# ── Refusals ──────────────────────────────────────────────────────────────────

def test_qbo_zip_missing_journal_refused_with_name(tmp_path):
    """A zip without the Journal report is refused naming the report and the Export data
    choice that writes it, not opened as a checklist with the journal marked missing."""
    short = qbo.export_zip(omit=("Journal.xlsx",))
    with pytest.raises(ScanError) as refused:
        _adapter().inspect(_one(tmp_path, "export.zip", short))
    text = str(refused.value)
    assert "Journal" in text and "Export data" in text
    assert "Account List.xlsx" not in text


@pytest.mark.asyncio
async def test_qbo_zip_missing_journal_refused_at_scan(client, migration_env, monkeypatch):
    _with_qbo(monkeypatch)
    r = await scan_upload(client, qbo.export_zip(omit=("Journal.xlsx",)), name=ZIP_NAME,
                          source="quickbooks_online")
    assert r.status_code == 422, r.text
    text = refusal_text(r.json()["detail"])
    assert "Journal" in text and "Export data" in text
    assert "draft" not in r.json() and "draft_token" not in r.text


def test_qbo_zip_report_twice_refused_naming_both(tmp_path):
    """A zip holding the Account List twice is refused naming both files, not read with
    one copy silently dropped."""
    import io
    import zipfile

    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for name, data in qbo.files().items():
            z.writestr(f"{qbo.COMPANY}/{name}", data)
        z.writestr(f"{qbo.COMPANY}/Account List (1).xlsx", qbo.files()["Account List.xlsx"])
    with pytest.raises(ScanError) as refused:
        _adapter().inspect(_one(tmp_path, "export.zip", out.getvalue()))
    text = str(refused.value)
    assert "uploaded twice" in text and "Account List.xlsx" in text and "Account List (1).xlsx" in text


def test_qbo_loose_csv_refused(tmp_path):
    """One report saved as CSV, chosen as QuickBooks Online, is refused with where the zip
    comes from; it is not read as part of an export set."""
    data = qbo.files()["Journal.xlsx"]
    for name in ("Journal.csv", "Journal.xlsx"):
        with pytest.raises(ScanError) as refused:
            _adapter().inspect(_one(tmp_path, name, data))
        assert LOOSE in str(refused.value)


@pytest.mark.asyncio
async def test_qbo_loose_csv_refused_at_scan(client, migration_env, monkeypatch):
    _with_qbo(monkeypatch)
    r = await scan_upload(client, b"Date,Transaction Type,Num\n", name="Journal.csv", source="quickbooks_online")
    assert r.status_code == 422, r.text
    assert LOOSE in refusal_text(r.json()["detail"])


@pytest.mark.asyncio
async def test_qbo_charging_tax_rate_with_no_tax_account_is_refused_by_name(client, migration_env, monkeypatch):
    """An account list with no tax account, for books whose tax rates charge tax, is refused at
    scan naming the rate, so nothing is imported with its tax posted nowhere."""
    _with_qbo(monkeypatch)
    monkeypatch.setitem(qbo.TYPES, "VAT", qbo.TYPES["Current Liability"])
    r = await scan_upload(client, qbo.export_zip(), name=ZIP_NAME)
    assert r.status_code == 422, r.text
    assert refusal_text(r.json()["detail"]) == t("migration.err_qbo_tax_account", tax="20.0% S")
