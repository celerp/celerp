# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""QuickBooks Desktop: the company file (.QBW) or a QuickBooks backup of it (.QBB), read
through openqbw as the company's books.

The backup tests run on synthetic files built from invented bytes (fixtures.qbd.support). The
tests marked `real_company` read a company file made in QuickBooks Desktop, its backup and its
Trial Balance report from the folder CELERP_QBD_SAMPLES names; they are skipped when it is not
set. The report, not the reader, states every expected balance."""

from __future__ import annotations

import csv
import os
import pathlib
import types
from datetime import date
from decimal import Decimal

import pytest

from celerp.importers.adapters.base import MigrationDecisions, ScanError
from celerp.importers.schema import CIFMode, CoverageClass
from fixtures.manager_io.support import artifact
from fixtures.qbd.support import PAGE, SUPERBLOCK, ZLIB, backup, company_file
from migration_support import migration_env, scan_upload  # noqa: F401 - fixtures
from ui.i18n import refusal_text, t

SAMPLES = pathlib.Path(os.environ.get("CELERP_QBD_SAMPLES") or "/nonexistent")
QBW, QBB = SAMPLES / "Company.QBW", SAMPLES / "Company.QBB"
real_company = pytest.mark.skipif(not QBW.is_file() or not QBB.is_file(), reason=(
    "local acceptance: CELERP_QBD_SAMPLES names no folder holding Company.QBW and Company.QBB"))
SYNTHETIC_QBW = company_file()
SYNTHETIC_QBB = backup(SYNTHETIC_QBW)
USD = MigrationDecisions(mode=CIFMode.FULL_HISTORY, mappings={"currency": "USD"})
BLOCKER = CoverageClass.UNSUPPORTED_FINANCIAL_BLOCKER
RESTORE = ("This backup uses a compression Celerp cannot read. Restore it in QuickBooks and upload the .QBW "
           "from the company folder.")


# ── Helpers ───────────────────────────────────────────────────────────────────

def _report() -> tuple[date, dict[str, Decimal]]:
    """QuickBooks' own Trial Balance of the fixture company: the date it is as of (in the file
    name, trial-balance-YYYY-MM-DD.csv) and each account's balance by name, debit positive."""
    [path] = SAMPLES.glob("trial-balance-*.csv")
    on = date.fromisoformat(path.stem.removeprefix("trial-balance-"))
    with path.open(newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    balances = {r["account"]: Decimal(r["debit"] or 0) - Decimal(r["credit"] or 0) for r in rows}
    return on, {k: v for k, v in balances.items() if v}


def _copy(tmp_path, source: pathlib.Path, data: bytes | None = None, name: str | None = None):
    """`data` (by default the bytes of `source`) as an uploaded artifact named `name` (by default
    the name of `source`)."""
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

@real_company
def test_qbd_reads_company_file_to_book(tmp_path):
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


@real_company
def test_qbb_zlib_reads_same_book_as_qbw(tmp_path):
    """A QuickBooks backup of the same company (zlib) reads into the same book as its company file."""
    adapter = _adapter()
    assert QBB.read_bytes().count(ZLIB) == 1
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

    found = detect_adapter([_copy(tmp_path, QBW, SYNTHETIC_QBW)])
    assert found is not None and found.key == "qbd"
    assert adapter.detect([_copy(tmp_path, QBB, SYNTHETIC_QBB)]).matched
    assert not adapter.detect([_copy(tmp_path, QBW, b"not a company file" * 300, "Fake.QBW")]).matched
    assert sorted(e for s in adapter.artifact_specs for e in s.extensions) == [".qbb", ".qbw"]


# ── The backup ────────────────────────────────────────────────────────────────
# A .QBB is a compound file (OLE2) whose stream file_COMPANY_FILE is the company file packed by
# zlib; its stream Compression_Header names the packing.

COMPANY_STREAM = "file_COMPANY_FILE".encode("utf-16-le")


def _unpack(tmp_path, data: bytes | None = None) -> bytes:
    from celerp.importers.adapters.qbd import qbb

    source, out = tmp_path / "Company.QBB", tmp_path / "Company.QBW"
    source.write_bytes(SYNTHETIC_QBB if data is None else data)
    qbb.unpack(source, out)
    return out.read_bytes()


def _company_chain(data: bytes) -> tuple[int, int, int]:
    """Where the backup's company stream starts: the sector size, the stream's first sector and
    the byte offset of that sector's allocation-table entry (the synthetic backup keeps its table
    in one run of sectors, so entry n sits n * 4 bytes into it)."""
    size = 1 << int.from_bytes(data[0x1E:0x20], "little")
    entry = data.index(COMPANY_STREAM)
    first = int.from_bytes(data[entry + 116:entry + 120], "little")
    fat0 = int.from_bytes(data[0x4C:0x50], "little")
    return size, first, (fat0 + 1) * size + first * 4


def test_qbb_unpacks_to_company_file(tmp_path):
    """The backup unpacks to a company file: whole pages, named as one at its superblock, like the
    company file it was backed up from."""
    company = _unpack(tmp_path)
    at, magic = SUPERBLOCK
    assert company == SYNTHETIC_QBW
    assert company[at:at + 4] == magic
    assert len(company) % PAGE == 0 and len(company) > PAGE


def test_qbb_not_compound_file_refused(tmp_path):
    with pytest.raises(ScanError) as refused:
        _unpack(tmp_path, b"not a backup" * 1000)
    assert str(refused.value) == t("migration.err_qbb_not_backup")


def test_qbb_non_zlib_unpack_refused_with_restore_message(tmp_path):
    other = SYNTHETIC_QBB.replace(ZLIB, b"Compression_Format=Deflate_LZMA;", 1)
    with pytest.raises(ScanError) as refused:
        _unpack(tmp_path, other)
    assert str(refused.value) == RESTORE == t("migration.qbd_restore_backup")


def _looped(data: bytes) -> bytes:
    _, first, at = _company_chain(data)
    return data[:at] + first.to_bytes(4, "little") + data[at + 4:]


def _garbled(data: bytes) -> bytes:
    size, first, _ = _company_chain(data)
    at = (first + 1) * size + 64
    return data[:at] + bytes(b ^ 0x5A for b in data[at:at + 256]) + data[at + 256:]


@pytest.mark.parametrize("damage", [
    pytest.param(lambda d: d[:len(d) // 2], id="cut-short"),
    pytest.param(lambda d: d.replace(COMPANY_STREAM, "file_COMPANY_FILX".encode("utf-16-le"), 1), id="no-company"),
    pytest.param(_looped, id="chain-loops"),
    pytest.param(_garbled, id="bad-zlib"),
])
def test_qbb_damage_refused(tmp_path, damage):
    """A backup cut short, missing its company file, whose sector chain loops, or whose packed
    company file does not inflate, is refused as damaged."""
    with pytest.raises(ScanError) as refused:
        _unpack(tmp_path, damage(SYNTHETIC_QBB))
    assert str(refused.value) == t("migration.err_qbb_damaged")


def test_qbb_unpack_past_ratio_refused(tmp_path, monkeypatch):
    """A company file that unpacks past MAX_RATIO times its packed size is refused, not written out."""
    from celerp.importers.adapters.qbd import qbb

    monkeypatch.setattr(qbb, "MAX_RATIO", 1)
    with pytest.raises(ScanError) as refused:
        _unpack(tmp_path)
    assert str(refused.value) == t("migration.err_qbb_damaged")


# ── What openqbw could not read ──────────────────────────────────────────────

def test_qbb_non_zlib_refused_with_restore_message(tmp_path):
    """A backup whose compression is not zlib is refused with how to get a file Celerp reads."""
    adapter = _adapter()
    data = SYNTHETIC_QBB
    assert data.count(ZLIB) == 1
    other = data.replace(ZLIB, b"Compression_Format=Deflate_LZMA;", 1)
    with pytest.raises(ScanError) as refused:
        _read(tmp_path, QBB, other)
    assert str(refused.value) == RESTORE
    with pytest.raises(ScanError) as refused:
        adapter.inspect([_copy(tmp_path, QBB, other, "Other.QBB")])
    assert RESTORE in str(refused.value)


@pytest.mark.parametrize("where", ["open", pytest.param("rows", marks=real_company)])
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
        _read(tmp_path, QBW, None if where == "rows" else SYNTHETIC_QBW)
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
    r = await scan_upload(client, SYNTHETIC_QBW, name="Company.QBW", source="qbd")
    assert r.status_code == 422, r.text
    assert "unsupported file version 41" in refusal_text(r.json()["detail"])
    scans = pathlib.Path(settings.data_dir) / "migration_scans"
    assert not scans.exists() or not any(scans.iterdir())


@real_company
def test_qbd_rejected_records_in_coverage(tmp_path, monkeypatch):
    """Records openqbw skipped are listed as blockers with their count, per table."""
    table = _book_module().ACCOUNT_TABLE
    skipped = [types.SimpleNamespace(kind="record", page_number=12, page_offset=n * 40, message="bad row")
               for n in range(3)]
    _wrap(monkeypatch, table, lambda r: _report_of(r.items, [*r.rejected, *skipped], r.warnings))
    rows = [r for r in _coverage(tmp_path).values() if r.coverage_class == BLOCKER]
    assert [(r.source_type, r.count) for r in rows] == [(t("migration.qbd_rejected_label", table=table), 3)]


@real_company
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
