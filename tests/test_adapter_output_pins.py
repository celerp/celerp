"""Every source adapter's output is pinned to its adapter_version.

An interrupted migration resumes only under the adapter_version it started with
(services.migrations._require_same_importer): its cursors index the step list that version
built. So any change to what an adapter builds from the same file must raise its
adapter_version, or a run started before the upgrade resumes into a different step list.

Each case builds a manifest from a fixed fixture and hashes it (less the time it was built and
the version itself). The hash must match the pin recorded for the adapter's current version in
fixtures/adapter_output_pins.json. A mismatch means the output changed: raise adapter_version
and pin the new hash under the new version (keep the old pins: they record what each released
version built).
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from celerp.importers.adapters.base import MigrationDecisions
from celerp.importers.adapters.registry import get_adapter, list_adapters
from celerp.importers.schema import CIFMode
from fixtures.manager_io.support import BASIC, artifact

PINS = Path(__file__).parent / "fixtures" / "adapter_output_pins.json"
FULL = MigrationDecisions(mode=CIFMode.FULL_HISTORY)


def _write(tmp_path: Path, name: str, data: bytes):
    path = tmp_path / name
    path.write_bytes(data)
    return [artifact(path)]


def _xero(tmp_path, monkeypatch):
    from fixtures.xero_snapshot import build
    return _write(tmp_path, "xero-snapshot.json", build.snapshot_bytes()), FULL


def _qbo(tmp_path, monkeypatch):
    """The set with an invoice and a credit memo sharing one number for one customer."""
    import io
    import zipfile

    import openpyxl

    from fixtures.qbo_export import build
    edits = {"Sales by Customer Detail.xlsx": {"C1141": "INV-0001"}, "Journal.xlsx": {"C7986": "INV-0001"}}
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as z:
        for name, data in build.files().items():
            if name in edits:
                book = openpyxl.load_workbook(io.BytesIO(data))
                for coordinate, value in edits[name].items():
                    book.active[coordinate] = value
                saved = io.BytesIO()
                book.save(saved)
                data = saved.getvalue()
            z.writestr(name, data)
    return _write(tmp_path, "export.zip", archive.getvalue()), FULL


def _sage50(tmp_path, monkeypatch):
    from fixtures.sage50_ptb import build
    return _write(tmp_path, "Books.ptb", build.ptb()), MigrationDecisions(
        mode=CIFMode.FULL_HISTORY, mappings={"currency": "ETB"})


def _express(tmp_path, monkeypatch):
    from fixtures.express import build
    return _write(tmp_path, "SIAMPAPER.5", build.backup()), FULL


def _qbd(tmp_path, monkeypatch):
    from celerp.importers.adapters.qbd import book
    from fixtures.qbd.support import RowsBook, company_file, company_rows
    monkeypatch.setattr(book.openqbw, "open_book", RowsBook(company_rows()).open_book)
    return _write(tmp_path, "Company.QBW", company_file()), MigrationDecisions(
        mode=CIFMode.FULL_HISTORY, mappings={"currency": "USD"})


def _odoo(tmp_path, monkeypatch):
    from fixtures.odoo_backup import build
    return _write(tmp_path, "harbour.zip", build.backup(17)), FULL


def _manager_io(tmp_path, monkeypatch):
    return _write(tmp_path, BASIC.name, BASIC.read_bytes()), FULL


CASES = {"xero": _xero, "quickbooks_online": _qbo, "sage50": _sage50, "express": _express,
         "qbd": _qbd, "odoo": _odoo, "manager_io": _manager_io}


def output_hash(adapter, artifacts, decisions) -> str:
    manifest = adapter.build_manifest(artifacts, decisions)
    data = manifest.model_dump(mode="json", exclude={"exported_at", "adapter_version"})
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def test_every_registered_adapter_has_a_case():
    assert {a.key for a in list_adapters()} == set(CASES)


@pytest.mark.parametrize("key", sorted(CASES))
def test_adapter_output_matches_its_version_pin(key, tmp_path, monkeypatch):
    adapter = get_adapter(key)
    artifacts, decisions = CASES[key](tmp_path, monkeypatch)
    built = output_hash(adapter, artifacts, decisions)
    assert output_hash(adapter, artifacts, decisions) == built, "the output is not deterministic"
    pins = json.loads(PINS.read_text())[key]
    assert adapter.adapter_version in pins, (
        f"{key} adapter_version {adapter.adapter_version!r} has no pin: add {built}")
    assert pins[adapter.adapter_version] == built, (
        f"{key} output changed under adapter_version {adapter.adapter_version!r}: raise adapter_version "
        f"and pin {built} under the new version")
