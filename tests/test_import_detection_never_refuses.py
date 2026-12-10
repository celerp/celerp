# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Detecting the source of an upload never refuses a file the asking adapter does not recognise.

"Detect the source" asks every built-in adapter in turn whether the upload is its file. An adapter
that does not recognise the file answers no, whatever its size or what its rows would hold, so the
adapter that owns the file is reached and only that adapter's limits apply. Each adapter's limits
are cut far below these files here, so a limit applied before recognition would refuse them."""

from __future__ import annotations

import io
import json
import zipfile

import pytest

from celerp.importers import tabular
from celerp.importers.adapters import registry
from celerp.importers.adapters.base import Artifact


def _zip(members: dict[str, bytes]) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_STORED) as z:
        for name, data in members.items():
            z.writestr(name, data)
    return out.getvalue()


SHORT_CELLS = b"1,2,3,4,5,6,7,8,9,0\n" * 5_000

# Files no built-in source owns, each past a limit some adapter applies to its own files.
FOREIGN = {
    "Company.QBW": b"\0" * 300_000,  # no company file superblock
    "General ledger.csv": SHORT_CELLS,
    "export.zip": _zip({"General_ledger.csv": SHORT_CELLS}),
    "shop export.zip": _zip({"manifest.json": json.dumps({"store": "x", "items": list(range(5_000))}).encode()}),
    "snapshot.json": json.dumps({"pages": {"Invoices": [{}] * 5_000}, "kind": "other"}).encode(),
    "padded.json": b"\xef\xbb\xbf  " + json.dumps({"kinds": "xero-snapshot", "pages": [[]] * 5_000}).encode(),
}


@pytest.fixture
def low_limits(monkeypatch):
    from celerp.importers.adapters.exports import xero
    from celerp.importers.adapters.odoo import dump

    monkeypatch.setattr(xero, "MAX_SNAPSHOT_BYTES", 1024)
    monkeypatch.setattr(tabular, "MAX_HELD", 1024)
    monkeypatch.setattr(dump, "MAX_MANIFEST", 64)


@pytest.mark.parametrize("name", list(FOREIGN))
@pytest.mark.parametrize("adapter", registry.list_adapters(), ids=lambda a: a.key)
def test_an_adapter_answers_no_for_a_file_it_does_not_recognise(tmp_path, low_limits, adapter, name):
    path = tmp_path / name
    path.write_bytes(FOREIGN[name])
    assert adapter.detect([Artifact(path, name, path.stat().st_size, "0")]).matched is False


@pytest.mark.parametrize("name", list(FOREIGN))
def test_detection_finds_no_source_for_a_file_none_recognises(tmp_path, low_limits, name):
    path = tmp_path / name
    path.write_bytes(FOREIGN[name])
    assert registry.detect_adapter([Artifact(path, name, path.stat().st_size, "0")]) is None


@pytest.mark.parametrize("lead", [b"", b"\xef\xbb\xbf", b" \r\n\t", b"\xef\xbb\xbf\n "])
@pytest.mark.parametrize("spacing", [(", ", ": "), (",", ":")])
def test_a_xero_snapshot_is_recognised_by_its_leading_bytes_whatever_its_size(tmp_path, low_limits, lead, spacing):
    """The adapter that owns the file still recognises it past its limits; the read refuses it."""
    from celerp.importers.adapters.exports import xero

    path = tmp_path / "xero-snapshot.json"
    body = json.dumps({"kind": xero.KIND, "progress": {}, "pages": {"Invoices": [{}] * 5_000}}, separators=spacing)
    path.write_bytes(lead + body.encode())
    artifacts = [Artifact(path, path.name, path.stat().st_size, "0")]
    assert registry.detect_adapter(artifacts).key == xero.SOURCE_SYSTEM


def test_a_zip_that_runs_memory_out_as_it_opens_is_refused_by_its_size_for_every_source(tmp_path, monkeypatch):
    """No reader opens a zip whose directory is more than the server holds, so the refusal is the
    file's size, the one a directory past the budget gets, never a backup's that it is not known to be."""
    from celerp.importers.adapters.base import SourceRevisionError
    from celerp.importers.adapters.odoo import dump
    from ui.i18n import t

    def exhausted(*_a, **_k):
        raise MemoryError

    path = tmp_path / "export.zip"
    path.write_bytes(FOREIGN["export.zip"])
    monkeypatch.setattr(dump.zipfile, "ZipFile", exhausted)
    with pytest.raises(SourceRevisionError) as refused:
        dump.Backup(path)
    assert str(refused.value) == t("migration.err_file_too_large")
