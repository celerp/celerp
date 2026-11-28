# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""QuickBooks Desktop: the company file (.QBW) or a QuickBooks backup of it (.QBB), read
through openqbw as the company's books.

The fixtures are a trial company built in QuickBooks Desktop on a Windows machine, saved as
its company file, backed up with File > Back Up Company, and its Trial Balance report
exported beside them (tests/fixtures/qbd). They hold no customer data. The report, not the
reader, states every expected balance."""

from __future__ import annotations

import csv
import pathlib
import types
from datetime import date
from decimal import Decimal

import pytest

from celerp.importers.adapters.base import MigrationDecisions, ScanError
from celerp.importers.schema import CIFMode, CoverageClass
from fixtures.manager_io.support import artifact
from migration_support import migration_env, scan_upload  # noqa: F401 - fixtures
from ui.i18n import refusal_text, t

FIXTURES = pathlib.Path(__file__).parent / "fixtures" / "qbd"
QBW = FIXTURES / "Company.QBW"
QBB = FIXTURES / "Company.QBB"
ZLIB = b"Compression_Format=Deflate_ZLIB;"
USD = MigrationDecisions(mode=CIFMode.FULL_HISTORY, mappings={"currency": "USD"})
BLOCKER = CoverageClass.UNSUPPORTED_FINANCIAL_BLOCKER
RESTORE = ("This backup uses a compression Celerp cannot read. Restore it in QuickBooks and upload the .QBW "
           "from the company folder.")


# ── Helpers ───────────────────────────────────────────────────────────────────

def _report() -> tuple[date, dict[str, Decimal]]:
    """QuickBooks' own Trial Balance of the fixture company: the date it is as of (in the file
    name, trial-balance-YYYY-MM-DD.csv) and each account's balance by name, debit positive."""
    [path] = FIXTURES.glob("trial-balance-*.csv")
    on = date.fromisoformat(path.stem.removeprefix("trial-balance-"))
    with path.open(newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    balances = {r["account"]: Decimal(r["debit"] or 0) - Decimal(r["credit"] or 0) for r in rows}
    return on, {k: v for k, v in balances.items() if v}


def _copy(tmp_path, source: pathlib.Path, data: bytes | None = None, name: str | None = None):
    path = tmp_path / (name or source.name)
    path.write_bytes(source.read_bytes() if data is None else data)
    return artifact(path)


def _book_module():
    from celerp.importers.adapters.qbd import book

    return book


def _read(tmp_path, source: pathlib.Path = QBW, data: bytes | None = None):
    return _book_module().read_qbd(_copy(tmp_path, source, data), "USD")


def _adapter():
    from celerp.importers.adapters.qbd.adapter import QbdAdapter

    return QbdAdapter()


def _coverage(tmp_path, source: pathlib.Path = QBW) -> dict:
    manifest = _adapter().build_manifest([_copy(tmp_path, source)], USD)
    return {r.source_type: r for r in manifest.coverage}


def _by_name(book, balances: dict[str, Decimal]) -> dict[str, Decimal]:
    return {book.accounts[code].name: v for code, v in balances.items() if v}


def _posted(book) -> dict[str, Decimal]:
    """Each account's balance as the book's journals post it."""
    out: dict[str, Decimal] = {}
    for j in book.journals:
        for ln in j.lines:
            out[ln.account] = out.get(ln.account, Decimal(0)) + ln.amount
    return out


class _Wrapped:
    """openqbw's reader with one table's rows changed the way `change(report)` says."""

    def __init__(self, reader, table: str, change):
        self._reader, self._table, self._change = reader, table, change

    def __getattr__(self, name):
        return getattr(self._reader, name)

    def rows(self, table, *args, **kwargs):
        report = self._reader.rows(table, *args, **kwargs)
        return self._change(report) if table == self._table else report


def _wrap(monkeypatch, table: str, change) -> None:
    book = _book_module()
    real_open = book.openqbw.open
    monkeypatch.setattr(book.openqbw, "open", lambda path, **kw: _Wrapped(real_open(path, **kw), table, change))


def _report_of(items, rejected, warnings=()):
    return types.SimpleNamespace(items=list(items), rejected=list(rejected), warnings=list(warnings))


# ── Reading the books ─────────────────────────────────────────────────────────

def test_qbd_reads_fixture_to_book(tmp_path):
    """The company file reads into a book whose journals bring every account to QuickBooks'
    own Trial Balance, which nets to zero, with nothing rejected."""
    book = _read(tmp_path)
    on, expected = _report()
    assert book.source_system == "qbd"
    assert book.accounts and book.contacts and book.journals
    assert sum(expected.values()) == 0
    assert _by_name(book, _posted(book)) == expected
    assert _by_name(book, book.trial_balances[on]) == expected
    assert not [r for r in _coverage(tmp_path).values() if r.coverage_class == BLOCKER]


def test_qbb_zlib_reads_same_book_as_qbw(tmp_path):
    """A QuickBooks backup of the same company (zlib) reads into the same book as its company file."""
    adapter = _adapter()
    assert ZLIB in QBB.read_bytes()[:4096]
    for d in ("w", "b"):
        (tmp_path / d).mkdir()
    from_qbw, from_qbb = _read(tmp_path / "w"), _read(tmp_path / "b", QBB)
    assert from_qbb.accounts == from_qbw.accounts
    assert from_qbb.contacts == from_qbw.contacts
    assert from_qbb.items == from_qbw.items
    assert from_qbb.documents == from_qbw.documents
    assert from_qbb.journals == from_qbw.journals
    assert from_qbb.trial_balances == from_qbw.trial_balances
    assert adapter.detect([_copy(tmp_path / "b", QBB)]).matched
    assert adapter.detect([_copy(tmp_path / "w", QBW)]).matched


def test_qbd_detected_by_suffix_and_header(tmp_path):
    adapter = _adapter()
    from celerp.importers.adapters.registry import detect_adapter

    found = detect_adapter([_copy(tmp_path, QBW)])
    assert found is not None and found.key == "qbd"
    assert not adapter.detect([_copy(tmp_path, QBW, b"not a company file" * 300, "Fake.QBW")]).matched
    assert sorted(e for s in adapter.artifact_specs for e in s.extensions) == [".qbb", ".qbw"]


# ── What openqbw could not read ──────────────────────────────────────────────

def test_qbb_non_zlib_refused_with_restore_message(tmp_path):
    """A backup whose compression is not zlib is refused with how to get a file Celerp reads."""
    adapter = _adapter()
    data = QBB.read_bytes()
    assert ZLIB in data[:4096]
    other = data.replace(ZLIB, b"Compression_Format=Deflate_LZMA;", 1)
    with pytest.raises(ScanError) as refused:
        _read(tmp_path, QBB, other)
    assert str(refused.value) == RESTORE
    with pytest.raises(ScanError) as refused:
        adapter.inspect([_copy(tmp_path, QBB, other, "Other.QBB")])
    assert RESTORE in str(refused.value)


@pytest.mark.parametrize("where", ["open", "rows"])
def test_qbd_openqbw_errors_become_scan_errors(tmp_path, monkeypatch, where):
    """Whatever openqbw raises (a corrupt page, a version it does not know, a file it cannot
    decrypt) is refused with openqbw's own reason."""
    book = _book_module()
    reason = "corrupt page 7: checksum mismatch"
    if where == "open":
        def broken(path, **kw):
            raise book.openqbw.FormatError(reason)
        monkeypatch.setattr(book.openqbw, "open", broken)
    else:
        real_open = book.openqbw.open

        class Broken:
            def __init__(self, reader):
                self._reader = reader

            def __getattr__(self, name):
                return getattr(self._reader, name)

            def rows(self, *args, **kwargs):
                raise book.openqbw.ContentError(reason)
        monkeypatch.setattr(book.openqbw, "open", lambda path, **kw: Broken(real_open(path, **kw)))
    with pytest.raises(ScanError) as refused:
        _read(tmp_path)
    assert reason in str(refused.value)


@pytest.mark.asyncio
async def test_qbd_openqbw_error_leaves_no_scan(client, migration_env, monkeypatch):
    """The refusal reaches the person scanning, and no scan is kept."""
    from celerp.config import settings
    from celerp.importers.adapters import registry

    book = _book_module()
    monkeypatch.setattr(registry, "_ADAPTERS", (*registry._ADAPTERS, _adapter()))

    def broken(path, **kw):
        raise book.openqbw.FormatError("unsupported file version 41")
    monkeypatch.setattr(book.openqbw, "open", broken)
    r = await scan_upload(client, QBW.read_bytes(), name="Company.QBW", source="qbd")
    assert r.status_code == 422, r.text
    assert "unsupported file version 41" in refusal_text(r.json()["detail"])
    scans = pathlib.Path(settings.data_dir) / "migration_scans"
    assert not scans.exists() or not any(scans.iterdir())


def test_qbd_rejected_records_in_coverage(tmp_path, monkeypatch):
    """Records openqbw skipped are listed as blockers with their count, per table."""
    table = _book_module().ACCOUNT_TABLE
    skipped = [types.SimpleNamespace(kind="record", page_number=12, page_offset=n * 40, message="bad row")
               for n in range(3)]
    _wrap(monkeypatch, table, lambda r: _report_of(r.items, [*r.rejected, *skipped], r.warnings))
    rows = [r for r in _coverage(tmp_path).values() if r.coverage_class == BLOCKER]
    assert [(r.source_type, r.count) for r in rows] == [(t("migration.qbd_rejected_label", table=table), 3)]


def test_qbd_unbalanced_tb_blocks(tmp_path, monkeypatch):
    """With one transaction line missing, the recomputed trial balance does not net to zero:
    the scan carries a blocker naming the difference."""
    table = _book_module().LINE_TABLE
    for d in ("a", "b"):
        (tmp_path / d).mkdir()
    full = _read(tmp_path / "a")
    _wrap(monkeypatch, table, lambda r: _report_of(r.items[1:], r.rejected, r.warnings))
    short = _read(tmp_path / "b")
    difference = sum(_posted(short).values())
    assert difference and sum(_posted(full).values()) == 0
    row = _coverage(tmp_path / "b")[t("migration.qbd_unbalanced_label")]
    assert (row.count, row.coverage_class) == (1, BLOCKER)
    assert row.note == t("migration.qbd_unbalanced_note", difference=f"{abs(difference):.2f}")
