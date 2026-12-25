# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""QuickBooks Desktop: the company file (.QBW) or a QuickBooks backup of it (.QBB), read
through openqbw as the company's books.

The tests run on invented data (fixtures.qbd.support): backups built from invented bytes, and
a company's tables served the way openqbw reads them. The tests marked `real_company` read a
company file made in QuickBooks Desktop, its backup and its Trial Balance report from the
folder CELERP_QBD_SAMPLES names; they are skipped when it is not set. There the report, not the
reader, states every expected balance."""

from __future__ import annotations

import csv
import os
import pathlib
import re
import struct
import types
import zlib
from dataclasses import replace
from datetime import date
from decimal import Decimal

import openqbw
import pytest

from celerp.importers.adapters.base import MigrationDecisions, ScanError, SourceRevisionError
from celerp.importers import tabular
from celerp.importers.schema import CIFMode, CoverageClass
from fixtures.manager_io.support import artifact
from fixtures.qbd.support import END, FREE, PAGE, SECTOR, SUPERBLOCK, ZLIB, RowsBook, backup, company_file, company_rows
from migration_support import assert_rebuilds_from_ledger, migration_env, real_engine, scan_upload  # noqa: F401 - fixtures
from test_migration_e2e import _passing, migrate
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

def _book_module():
    from celerp.importers.adapters.qbd import book

    return book


def _adapter():
    from celerp.importers.adapters.qbd.adapter import QbdAdapter

    return QbdAdapter()


def _copy(tmp_path, source: pathlib.Path, data: bytes | None = None, name: str | None = None):
    """`data` (by default the bytes of `source`) as an uploaded artifact named `name` (by default
    the name of `source`)."""
    path = tmp_path / (name or source.name)
    path.write_bytes(source.read_bytes() if data is None else data)
    return artifact(path)


def _serve(monkeypatch, tables: dict | None = None, rejected: dict | None = None,
           unresolved: list[int] | None = None) -> RowsBook:
    """openqbw reads `tables` (by default the invented company's) from any company file."""
    rows = RowsBook(company_rows() if tables is None else tables, rejected, unresolved)
    monkeypatch.setattr(_book_module().openqbw, "open_book", rows.open_book)
    return rows


def _read(tmp_path, source: pathlib.Path = QBW, data: bytes | None = None):
    return _book_module().read_qbd(_copy(tmp_path, source, data), "USD")


def _synthetic(tmp_path, monkeypatch, tables: dict | None = None):
    _serve(monkeypatch, tables)
    return _read(tmp_path, QBW, SYNTHETIC_QBW)


def _refusal(tmp_path, monkeypatch, tables: dict) -> str:
    with pytest.raises(ScanError) as refused:
        _synthetic(tmp_path, monkeypatch, tables)
    return str(refused.value)



def test_rows_holding_past_the_held_limit_refused(tmp_path, monkeypatch):
    """The rows openqbw builds are charged as each table is read, and the read is refused as too
    large once they hold more than the held limit."""
    from celerp.importers import tabular

    monkeypatch.setattr(tabular, "MAX_HELD", 1)
    assert _refusal(tmp_path, monkeypatch, company_rows()) == t("migration.err_file_too_large")


def test_a_single_table_larger_than_the_budget_refuses_before_it_is_held_whole(tmp_path, monkeypatch):
    """openqbw decodes a table one row page at a time and each row is charged as it is decoded: a
    table that alone holds more than the budget is refused part way, never held whole first."""
    from celerp.importers import tabular

    tables = company_rows()
    account = tables["abmc_account_user"][0]
    tables["abmc_account_user"] = [{**account, "account_id": 1000 + n} for n in range(20_000)]
    served = _serve(monkeypatch, tables)
    one_row = tabular.Holding(0, AssertionError())
    one_row.charge(tables["abmc_account_user"][0])
    monkeypatch.setattr(tabular, "MAX_HELD", len(SYNTHETIC_QBW) + 100 * one_row.held)
    with pytest.raises(ScanError) as refused:
        _read(tmp_path, QBW, SYNTHETIC_QBW)
    assert str(refused.value) == t("migration.err_file_too_large")
    assert served.read["abmc_account_user"].served <= 101


def test_the_item_list_reads_in_time_linear_in_its_items():
    """Each item finds its row by id in one map: four times the items read each row's id about
    four times as often in all (a lookup over the whole list per item, about sixteen). Counted, not
    timed, so a busy machine cannot change the answer."""
    from celerp.importers import tabular
    from celerp.importers.adapters.qbd import book

    def id_reads(n: int) -> int:
        reads = [0]

        class Row(dict):
            def __getitem__(self, key):
                reads[0] += key == "item_id"
                return super().__getitem__(key)

        items = [Row(item_id=i, name=f"Item {i}", description=None, sales_price_amt=1.5, parent_id=None,
                     is_deleted_bool=False) for i in range(n)]
        reader = book._Reader(RowsBook({book.ITEMS: items}), tabular.Holding(0, AssertionError()), "Co", "USD")
        reader.read_lists()
        assert len(reader.book.items) == n
        return reads[0]

    assert id_reads(8000) / id_reads(2000) < 6


def test_a_company_file_larger_than_the_budget_refuses_before_it_is_opened(tmp_path, monkeypatch):
    """openqbw holds the company file's decoded pages for the read: a file larger than the budget is
    refused before openqbw opens it."""
    from celerp.importers import tabular

    served = _serve(monkeypatch)
    monkeypatch.setattr(tabular, "MAX_HELD", len(SYNTHETIC_QBW) - 1)
    with pytest.raises(ScanError) as refused:
        _read(tmp_path, QBW, SYNTHETIC_QBW)
    assert str(refused.value) == t("migration.err_file_too_large")
    assert served.opened == []

def _coverage(tmp_path, source: pathlib.Path = QBW, data: bytes | None = None) -> dict:
    manifest = _adapter().build_manifest([_copy(tmp_path, source, data)], USD)
    return {r.source_type: r for r in manifest.coverage}


def _posted(book, on: date | None = None) -> dict[str, Decimal]:
    """Each account's balance as the book's journals post it (to `on`, when given), debit positive."""
    out: dict[str, Decimal] = {}
    for j in book.journals:
        for ln in j.lines:
            if on is None or j.date <= on:
                out[ln.account] = out.get(ln.account, Decimal(0)) + ln.amount
    return {k: v for k, v in out.items() if v}


def _line(tables: dict, table: str, transaction_id: int, account_id: int | None) -> dict:
    [row] = [r for r in tables[table] if r["transaction_id"] == transaction_id and r["account_id"] == account_id]
    return row


# ── Reading the books ─────────────────────────────────────────────────────────

def test_qbd_reads_company_file_to_book(tmp_path, monkeypatch):
    """The company's chart, customers, vendors and items, and one journal per transaction from
    every table of transaction lines: an estimate posts nothing and is counted, and the audit
    trail's copies are not read. Each account's journals come to the balance the file states."""
    book = _synthetic(tmp_path, monkeypatch)
    qbd = _book_module()
    assert book.source_system == "qbd"
    assert {a.code: (a.name, a.account_type, a.control, a.active) for a in book.accounts.values()} == {
        "Checking": ("Checking", "asset", "bank", True),
        "1200": ("Accounts Receivable", "asset", "receivable", True),
        "2000": ("Accounts Payable", "liability", "payable", True),
        "3900": ("Retained Earnings", "equity", "retained_earnings", True),
        "3000": ("Opening Balance Equity", "equity", None, True),
        "4000": ("Sales", "revenue", None, True),
        "Utilities": ("Utilities", "expense", None, True),
        "Utilities:Water": ("Utilities:Water", "expense", None, True),
        "Petty Cash": ("Petty Cash", "asset", "bank", False),
    }
    assert {c.name: c.roles for c in book.contacts.values()} == {"Harbor Cafe": {"customer"},
                                                                 "City Water": {"supplier"}}
    assert {i.code: (i.name, i.description, i.price) for i in book.items.values()} == {
        "Consulting": ("Consulting", "Hourly consulting", Decimal("100.00"))}
    assert [(j.key, j.number, j.date, j.source, [(ln.account, ln.amount, ln.description, ln.contact)
                                                 for ln in j.lines]) for j in book.journals] == [
        ("J:104", "104", date(2025, 12, 31), "General Journal",
         [("Checking", Decimal("1000.00"), "Opening cash", None), ("3000", Decimal("-1000.00"), "", None)]),
        ("J:100", "1001", date(2026, 1, 10), "Invoice",
         [("1200", Decimal("500.00"), "", "Harbor Cafe"), ("4000", Decimal("-500.00"), "Consulting", None)]),
        ("J:101", "1001", date(2026, 1, 20), "Payment",
         [("Checking", Decimal("500.00"), "", None), ("1200", Decimal("-500.00"), "", "Harbor Cafe")]),
        ("J:102", "B-7", date(2026, 2, 5), "Bill",
         [("Utilities:Water", Decimal("120.00"), "Water, January", None),
          ("2000", Decimal("-120.00"), "", "City Water")]),
        ("J:103", "301", date(2026, 2, 15), "Bill Pmt -Check",
         [("2000", Decimal("120.00"), "", "City Water"), ("Checking", Decimal("-120.00"), "", None)]),
    ]
    balances = {"Checking": Decimal("1380.00"), "3000": Decimal("-1000.00"), "4000": Decimal("-500.00"),
                "Utilities:Water": Decimal("120.00")}
    assert _posted(book) == balances
    assert {on: {k: v for k, v in tb.items() if v} for on, tb in book.trial_balances.items()} == {
        date(2026, 2, 15): balances}
    assert book.skipped == {qbd.NON_POSTING: 1}
    coverage = _coverage(tmp_path, QBW, SYNTHETIC_QBW)
    assert not [r for r in coverage.values() if r.coverage_class == BLOCKER]
    assert coverage[qbd.NON_POSTING].coverage_class == CoverageClass.UNSUPPORTED_NONFINANCIAL
    assert coverage[qbd.NON_POSTING].note == t("migration.qbd_non_posting_note")
    assert {r: coverage[r].count for r in ("General Journal", "Invoice", "Payment", "Bill", "Bill Pmt -Check")} == {
        "General Journal": 1, "Invoice": 1, "Payment": 1, "Bill": 1, "Bill Pmt -Check": 1}


@pytest.mark.parametrize(("table", "name"), [
    ("abmc_invoice_lineitem", "Invoice"), ("abmc_invoice_inventory_lineitem", "Invoice"),
    ("abmc_check_header", "Check"), ("abmc_customer_user", "Customer"), ("es_paycheck_lineitem", "Paycheck"),
    ("abmc_tax_exception_lineitem", "Tax exception"),
])
def test_qbd_record_types_named_as_quickbooks_names_them(table, name):
    """Coverage names each kind of record as QuickBooks does; a table it has no name for reads as words."""
    assert _book_module().record_type(table) == name


def test_a_backup_is_charged_with_its_company_file_before_it_is_unpacked(tmp_path, monkeypatch):
    """Unpacking a backup holds the backup itself: it is charged to the read's one Holding before
    it is read, and the company file it unpacks to is charged on top of it, so a budget smaller
    than the backup refuses it before a byte of it is unpacked, and one that holds the backup but
    not both refuses it before the company file is opened."""
    from celerp.importers import tabular
    from celerp.importers.adapters.qbd import qbb

    _serve(monkeypatch)
    unpacked: list[pathlib.Path] = []
    unpack = qbb.unpack
    monkeypatch.setattr(qbb, "unpack", lambda backup, out, holding: (unpacked.append(out), unpack(backup, out, holding))[1])
    monkeypatch.setattr(tabular, "MAX_HELD", len(SYNTHETIC_QBB) - 1)
    with pytest.raises(ScanError) as refused:
        _read(tmp_path, QBB, SYNTHETIC_QBB)
    assert str(refused.value) == t("migration.err_file_too_large")
    assert unpacked == []
    served = _serve(monkeypatch)
    monkeypatch.setattr(tabular, "MAX_HELD", len(SYNTHETIC_QBB) + len(SYNTHETIC_QBW) - 1)
    with pytest.raises(ScanError) as refused:
        _read(tmp_path, QBB, SYNTHETIC_QBB)
    assert str(refused.value) == t("migration.err_file_too_large")
    assert len(unpacked) == 1 and served.opened == []


def test_qbb_reads_same_book_as_qbw(tmp_path, monkeypatch):
    """A QuickBooks backup is unpacked to its company file, which openqbw reads (leniently, so a
    record it cannot decode is reported, not fatal): the same book as from the company file."""
    rows = _serve(monkeypatch)
    seen: list[bytes] = []
    monkeypatch.setattr(_book_module().openqbw, "open_book",
                        lambda path, **kw: (seen.append(pathlib.Path(path).read_bytes()), rows.open_book(path, **kw))[1])
    for d in ("w", "b"):
        (tmp_path / d).mkdir()
    from_qbw = _read(tmp_path / "w", QBW, SYNTHETIC_QBW)
    from_qbb = _read(tmp_path / "b", QBB, SYNTHETIC_QBB)
    assert from_qbb == from_qbw
    assert seen == [SYNTHETIC_QBW, SYNTHETIC_QBW]
    assert [lenient for _, lenient in rows.opened] == [True, True]
    assert pathlib.Path(rows.opened[1][0]).suffix == ".QBW"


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
HEADER_STREAM = "Compression_Header".encode("utf-16-le")


def _holding() -> tabular.Holding:
    """A read's Holding as read_qbd makes it, before the backup is charged."""
    return tabular.Holding(0, ScanError(t("migration.err_file_too_large")))


def _unpack(tmp_path, data: bytes | None = None) -> bytes:
    from celerp.importers.adapters.qbd import qbb

    source, out = tmp_path / "Company.QBB", tmp_path / "Company.QBW"
    source.write_bytes(SYNTHETIC_QBB if data is None else data)
    qbb.unpack(source, out, _holding())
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


def _with(data: bytes, at: int, fmt: str, *values) -> bytes:
    out = bytearray(data)
    struct.pack_into(fmt, out, at, *values)
    return bytes(out)


def _count(data: bytes) -> int:
    return len(data) // SECTOR - 1


def _table_listed_past_header(data: bytes, last: int | None = None) -> bytes:
    """The backup with an allocation table too long for the header's 109 listings: free filler
    sectors take the table to 237 sectors, the header lists the first 109 and two chained DIFAT
    sectors list the rest. `last` replaces the 237th listing."""
    nfat, count, per = int.from_bytes(data[0x2C:0x30], "little"), _count(data), SECTOR // 4
    fillers = 237 - nfat
    listed = [*range(nfat), *range(count, count + fillers)]
    difat = count + fillers
    first = [*listed[109:109 + per - 1], difat + 1]
    second = [listed[236] if last is None else last, *[FREE] * (per - 2), END]
    out = data + b"\xff" * (SECTOR * fillers) + struct.pack(f"<{per}I", *first) + struct.pack(f"<{per}I", *second)
    out = _with(out, 0x2C, "<I", len(listed))
    out = _with(out, 0x44, "<II", difat, 2)
    return _with(out, 0x4C, "<109I", *listed[:109])


def _difat_longer_than_file(data: bytes) -> bytes:
    """One DIFAT sector naming itself as the next, and a DIFAT count past the file's sectors."""
    at = _count(data)
    loop = struct.pack(f"<{SECTOR // 4}I", *[FREE] * (SECTOR // 4 - 1), at)
    return _with(data + loop, 0x44, "<II", at, at + 2)


def _table_longer_than_listed(data: bytes) -> bytes:
    """An allocation table of 110 sectors, every header listing used, and no DIFAT for the 110th."""
    nfat, count = int.from_bytes(data[0x2C:0x30], "little"), _count(data)
    out = data + b"\xff" * (SECTOR * (109 - nfat))
    out = _with(out, 0x4C, "<109I", *range(nfat), *range(count, count + 109 - nfat))
    return _with(out, 0x2C, "<I", 110)


def test_qbb_reads_table_listed_past_the_header(tmp_path):
    """A backup whose allocation table is listed past the header, in a chain of DIFAT sectors,
    unpacks to the same company file."""
    assert _unpack(tmp_path, _table_listed_past_header(SYNTHETIC_QBB)) == SYNTHETIC_QBW


def test_qbb_ignores_undefined_high_half_of_a_stream_size(tmp_path):
    """A backup in 512-byte sectors leaves the high half of each stream size undefined; whatever it
    holds, the company file unpacks whole."""
    at = SYNTHETIC_QBB.index(COMPANY_STREAM) + 124
    assert _unpack(tmp_path, _with(SYNTHETIC_QBB, at, "<I", 1)) == SYNTHETIC_QBW


def test_qbb_unpacks_in_bounded_pieces(tmp_path, monkeypatch):
    """The company file inflates in pieces of at most CHUNK bytes and comes out whole."""
    from celerp.importers.adapters.qbd import qbb

    monkeypatch.setattr(qbb, "CHUNK", 256)
    assert _unpack(tmp_path) == SYNTHETIC_QBW


@pytest.mark.parametrize("damage", [
    pytest.param(lambda d: d[:len(d) // 2], id="cut-short"),
    pytest.param(lambda d: d.replace(COMPANY_STREAM, "file_COMPANY_FILX".encode("utf-16-le"), 1), id="no-company"),
    pytest.param(_looped, id="chain-loops"),
    pytest.param(_garbled, id="bad-zlib"),
    pytest.param(lambda d: _with(d, 0x20, "<H", 7), id="mini-sector-size"),
    pytest.param(_difat_longer_than_file, id="difat-longer-than-file"),
    pytest.param(lambda d: _with(d, 0x44, "<II", _count(d) + 4, 1), id="difat-past-end"),
    pytest.param(lambda d: _table_listed_past_header(d, last=1 << 20), id="table-listing-past-end"),
    pytest.param(_table_longer_than_listed, id="table-longer-than-listed"),
    pytest.param(lambda d: _with(d, 0x40, "<I", 2), id="mini-table-short"),
    pytest.param(lambda d: _with(d, d.index(HEADER_STREAM) + 116, "<I", 100), id="mini-chain-past-mini-stream"),
])
def test_qbb_damage_refused(tmp_path, damage):
    """A backup cut short, missing its company file, whose sector chain loops, whose packed company
    file does not inflate, or whose header, DIFAT, allocation table or mini table names a sector
    size, count or sector the file does not hold, is refused as damaged."""
    with pytest.raises(ScanError) as refused:
        _unpack(tmp_path, damage(SYNTHETIC_QBB))
    assert str(refused.value) == t("migration.err_qbb_damaged")


def test_qbb_stream_longer_than_its_chain_refused():
    """A company file whose stated size runs past the end of its sector chain is damage, never
    a shorter file read as whole."""
    from celerp.importers.adapters.qbd import qbb

    at = SYNTHETIC_QBB.index(COMPANY_STREAM) + 120
    size = struct.unpack_from("<I", SYNTHETIC_QBB, at)[0]
    with pytest.raises(ScanError) as refused:
        qbb._Compound(_with(SYNTHETIC_QBB, at, "<I", size + 2 * SECTOR), _holding()).read(qbb.COMPANY)
    assert str(refused.value) == t("migration.err_qbb_damaged")


BOOKKEEPING = 16 << 10  # the reader's own objects, whatever the file's size


def _table_repeating_one_sector(data: bytes) -> bytes:
    """Every one of the header's 109 listings names the same allocation-table sector, so one
    physical sector stands for 109 table sectors, over a company chain that loops."""
    out = _looped(data)
    out += b"\0" * (SECTOR * max(0, 110 - _count(out)))
    out = _with(out, 0x2C, "<I", 109)
    return _with(out, 0x4C, "<109I", *[int.from_bytes(data[0x4C:0x50], "little")] * 109)


@pytest.mark.parametrize("damage", [
    pytest.param(None, id="sound"),
    pytest.param(_table_repeating_one_sector, id="table-repeats-one-sector"),
    pytest.param(lambda d: _looped(_table_listed_past_header(d)), id="chain-loops-over-a-long-table"),
])
def test_qbb_memory_bounded_by_file_size(damage):
    """A backup is read holding no more than its own size in memory; one whose allocation table
    lists one sector many times, or whose stream chain loops over a long table, is refused as
    damaged within that bound: each physical sector is read at most once, whatever the tables
    claim."""
    import tracemalloc

    from celerp.importers.adapters.qbd import qbb

    def read_once():
        try:
            return qbb._Compound(data, _holding()).read(qbb.COMPANY), None
        except ScanError as error:
            return None, str(error)

    data = SYNTHETIC_QBB if damage is None else damage(SYNTHETIC_QBB)
    # A first read outside the measured window: first-run warm-up (the refusal's catalog, a coverage
    # tracer's bookkeeping) is not the reader's memory; the second read is measured.
    first = read_once()
    tracemalloc.start()
    try:
        read, refused = read_once()
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert (read, refused) == first
    if damage is None:
        assert zlib.decompress(read) == SYNTHETIC_QBW
    else:
        assert refused == t("migration.err_qbb_damaged")
    assert peak <= len(data) + BOOKKEEPING


def test_qbb_directory_of_many_streams_is_held_within_what_is_charged():
    """A backup whose directory lists a great many streams keeps beside the file no more than the
    read's Holding was charged: the names and places decoded from the directory are charged as they
    are built or not kept, so a directory that decodes to more than its own bytes is never held
    past the budget unseen. The two streams the reader needs are still found."""
    import tracemalloc

    from celerp.importers.adapters.qbd import qbb

    data = backup(SYNTHETIC_QBW, streams=40_000)

    def read_once():
        holding = _holding()
        return qbb._Compound(data, holding).read(qbb.COMPANY), holding

    read_once()  # warm-up outside the measured window
    tracemalloc.start()
    try:
        read, holding = read_once()
        held = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert zlib.decompress(read) == SYNTHETIC_QBW
    assert held <= holding.held + BOOKKEEPING


def test_qbb_unpack_holds_the_backup_and_one_piece(tmp_path):
    """Unpacking a backup holds the backup, its allocation tables (a 128th of it in 512-byte
    sectors) and one inflated piece: the packed company file is never copied whole beside it,
    whatever its size."""
    import os
    import tracemalloc

    from celerp.importers.adapters.qbd import qbb

    data = backup(os.urandom(6 << 20))  # packs no smaller, so the packed stream is the backup's size
    source, out = tmp_path / "Company.QBB", tmp_path / "Company.QBW"
    source.write_bytes(data)
    qbb.unpack(source, out, _holding())  # warm-up outside the measured window
    tracemalloc.start()
    try:
        qbb.unpack(source, out, _holding())
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak <= len(data) + len(data) // 32 + qbb.CHUNK + BOOKKEEPING


def test_qbb_unpack_charges_what_it_keeps_beside_the_backup(tmp_path, monkeypatch):
    """What the unpacking keeps beside the backup is charged to the read's Holding: a backup whose
    tables claim a mini stream as large as the backup is refused at a budget that a sound backup
    of the same size unpacks within, never held twice over."""
    from celerp.importers.adapters.qbd import qbb

    sound = backup(company_file(2048))
    swollen = backup(company_file(4), mini_size=len(sound))
    monkeypatch.setattr(tabular, "MAX_HELD", len(swollen) + len(swollen) // 2 + qbb.CHUNK)
    assert len(sound) <= len(swollen)
    (tmp_path / "Company.QBB").write_bytes(sound)
    holding = _holding()
    holding.hold(len(sound))
    qbb.unpack(tmp_path / "Company.QBB", tmp_path / "Company.QBW", holding)
    assert (tmp_path / "Company.QBW").read_bytes() == company_file(2048)
    (tmp_path / "Company.QBB").write_bytes(swollen)
    holding = _holding()
    holding.hold(len(swollen))
    with pytest.raises(ScanError) as refused:
        qbb.unpack(tmp_path / "Company.QBB", tmp_path / "Company.QBW", holding)
    assert str(refused.value) == t("migration.err_file_too_large")


@pytest.mark.parametrize("ratio_bound", [True, False], ids=["past-ratio", "past-disk-cap"])
def test_qbb_unpack_past_limit_refused_naming_it(tmp_path, monkeypatch, ratio_bound):
    """A company file that unpacks past the lower of the shared member_limit of its packed size and the disk
    cap every packed-file reader shares is refused naming that limit; one exactly at it unpacks."""
    from celerp.importers.adapters.qbd import qbb

    size = len(SYNTHETIC_QBW)
    if ratio_bound:
        packed = len(qbb._Compound(SYNTHETIC_QBB, _holding()).read(qbb.COMPANY))
        monkeypatch.setattr(tabular, "RATIO_FLOOR", 0)
        monkeypatch.setattr(tabular, "MAX_RATIO", ratio := (size - 1) // packed)
        limit = ratio * packed
    else:
        monkeypatch.setattr(qbb, "MAX_UNPACKED", size)
        assert _unpack(tmp_path) == SYNTHETIC_QBW
        monkeypatch.setattr(qbb, "MAX_UNPACKED", limit := size - 1)
    with pytest.raises(ScanError) as refused:
        _unpack(tmp_path)
    assert str(refused.value) == t("migration.err_ptb_member_too_large", name="Company.QBW", limit=limit)


def test_qbb_small_company_file_packed_tighter_than_the_ratio_unpacks(tmp_path):
    """The backup's company file is held to the bound every archive reader shares: a file under
    RATIO_FLOOR unpacks however tightly it was packed (mostly empty pages pack far past
    MAX_RATIO); above the floor the ratio still refuses it."""
    company = company_file(3) + bytes(PAGE * 240)
    data = backup(company)
    assert len(company) < tabular.RATIO_FLOOR
    assert len(company) > tabular.MAX_RATIO * len(zlib.compress(company, 6))
    assert _unpack(tmp_path, data) == company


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


def test_qbd_source_named_in_its_list_entry_and_damage_refusal(tmp_path, monkeypatch):
    """The source list names QuickBooks Desktop with what it accepts, and a file whose values do not
    convert is refused as a damaged QuickBooks Desktop file."""
    adapter = _adapter()
    assert (adapter.display_name, adapter.accepts) == ("QuickBooks Desktop", t("migration.qbd_accepts"))

    def broken(artifact, currency):
        raise ValueError("bad amount")
    monkeypatch.setattr(adapter, "read_in", broken)
    with pytest.raises(SourceRevisionError) as refused:
        adapter.build_manifest([_copy(tmp_path, QBW, SYNTHETIC_QBW)], USD)
    assert str(refused.value) == t("migration.err_qbd_damaged")


class PanicException(BaseException):
    """What pyo3 raises when openqbw's Rust code panics: a BaseException, named so."""


@pytest.mark.parametrize("where", ["open", "tables", "rows"])
@pytest.mark.parametrize("raised, shown", [
    pytest.param(lambda r: openqbw.FormatError(r), "reason", id="openqbw-refusal"),
    pytest.param(lambda r: openqbw.ContentError(r), "reason", id="openqbw-content"),
    pytest.param(lambda r: IndexError(r), "damaged", id="other-exception"),
    pytest.param(lambda r: OSError(r), "damaged", id="os-error"),
    pytest.param(lambda r: PanicException(r), "damaged", id="rust-panic"),
])
def test_qbd_openqbw_errors_become_scan_errors(tmp_path, monkeypatch, where, raised, shown):
    """Whatever openqbw raises at any call (opening the file, listing its tables, reading rows) is
    refused: its own error with its reason, anything else, a Rust panic included, as a damaged
    QuickBooks Desktop file."""
    book = _book_module()
    reason = "corrupt page 7: checksum mismatch"
    rows = _serve(monkeypatch)

    def broken(*args, **kwargs):
        raise raised(reason)
    if where == "open":
        monkeypatch.setattr(book.openqbw, "open_book", broken)
    elif where == "tables":
        monkeypatch.setattr(type(rows), "tables", property(broken))
    else:
        monkeypatch.setattr(rows, "rows", broken)
    with pytest.raises(ScanError) as refused:
        _read(tmp_path, QBW, SYNTHETIC_QBW)
    expected = reason if shown == "reason" else t("migration.err_qbd_damaged")
    assert str(refused.value) == expected


def test_qbd_interrupt_during_read_is_not_a_refusal(tmp_path, monkeypatch):
    """Only a panic among BaseExceptions is a refusal: stopping the server mid-read still stops it."""
    rows = _serve(monkeypatch)

    def interrupted(*args, **kwargs):
        raise KeyboardInterrupt
    monkeypatch.setattr(rows, "rows", interrupted)
    with pytest.raises(KeyboardInterrupt):
        _read(tmp_path, QBW, SYNTHETIC_QBW)


def test_qbd_running_out_of_memory_is_not_called_a_damaged_file(tmp_path, monkeypatch):
    """Running short of memory while openqbw reads says nothing about the file: it is never refused
    as a damaged QuickBooks Desktop file (whose way out, Verify Data, would not help)."""
    rows = _serve(monkeypatch)

    def short_of_memory(*args, **kwargs):
        raise MemoryError
    monkeypatch.setattr(rows, "rows", short_of_memory)
    with pytest.raises(MemoryError):
        _read(tmp_path, QBW, SYNTHETIC_QBW)


@pytest.mark.asyncio
async def test_qbd_openqbw_error_leaves_no_scan(client, migration_env, monkeypatch):
    """The refusal reaches the person scanning, and no scan is kept."""
    from celerp.config import settings
    from celerp.importers.adapters import registry

    monkeypatch.setattr(registry, "_ADAPTERS", (*registry._ADAPTERS, _adapter()))
    book = _book_module()

    def broken(path, **kw):
        raise book.openqbw.FormatError("unsupported file version 41")
    monkeypatch.setattr(book.openqbw, "open_book", broken)
    r = await scan_upload(client, SYNTHETIC_QBW, name="Company.QBW", source="qbd")
    assert r.status_code == 422, r.text
    assert "unsupported file version 41" in refusal_text(r.json()["detail"])
    scans = pathlib.Path(settings.data_dir) / "migration_scans"
    assert not scans.exists() or not any(scans.iterdir())


def test_qbd_rejected_records_in_coverage(tmp_path, monkeypatch):
    """Records openqbw skipped are listed as blockers with their count, per table."""
    table = "abmc_customer_user"
    skipped = [types.SimpleNamespace(kind="record", page_number=12, page_offset=n * 40, message="bad row")
               for n in range(3)]
    _serve(monkeypatch, rejected={table: skipped})
    rows = [r for r in _coverage(tmp_path, QBW, SYNTHETIC_QBW).values() if r.coverage_class == BLOCKER]
    assert [(r.source_type, r.count) for r in rows] == [(t("migration.qbd_rejected_label", table="Customer"), 3)]


def test_qbd_undecoded_pages_in_coverage(tmp_path, monkeypatch):
    """Row pages openqbw could not decode may hold records of any table: they are listed as one
    row with the number of pages, as carried with loss (what they held is not proven to post
    nothing), and the books still read when every balance ties."""
    _serve(monkeypatch, unresolved=[7, 9])
    coverage = _coverage(tmp_path, QBW, SYNTHETIC_QBW)
    assert not [r for r in coverage.values() if r.coverage_class == BLOCKER]
    note = coverage[t("migration.qbd_unread_pages_label")]
    assert (note.count, note.coverage_class) == (2, CoverageClass.MAPPED_WITH_LOSS)
    assert note.note == t("migration.qbd_unread_pages_note")


def test_qbd_undecoded_pages_leave_the_history_incomplete_however_balances_tie(tmp_path, monkeypatch):
    """Two offsetting transactions on an undecoded page leave every closing balance right, so
    tying balances cannot show the history complete: the source's expectations name the unread
    pages, and the verification fails them until the history is accepted as incomplete."""
    _serve(monkeypatch, unresolved=[7, 9])
    expectations = _adapter().source_expectations([_copy(tmp_path, QBW, SYNTHETIC_QBW)], USD)
    assert expectations.unread == {"migration.qbd_unread_pages_label": 2}
    assert "every account's balance matches" not in t("migration.qbd_unread_pages_note")
    assert "incomplete" in t("migration.qbd_unread_pages_note")
    _serve(monkeypatch)
    assert _adapter().source_expectations([_copy(tmp_path, QBW, SYNTHETIC_QBW)], USD).unread == {}


def _with_inventory(target_id: int, ending: str) -> dict:
    """The invented company with an inventory asset and cost of goods sold, and the stock an
    invoice line sold (the line `target_id` names) moved between them at 200.00. The invoice's
    income line carries target 500; each account ends at `ending` (signed for the asset)."""
    tables = company_rows()
    tables["abmc_account_user"] += [
        {**tables["abmc_account_user"][1], "account_id": 20, "account_num": "1300", "name": "Inventory Asset",
         "type": 2},
        {**tables["abmc_account_user"][5], "account_id": 21, "account_num": "5000", "name": "Cost of Goods Sold",
         "type": 11}]
    tables["abmc_account_internal"] += [{"account_id": 20, "special_type": 0, "ending_balance_amt": Decimal(ending)},
                                        {"account_id": 21, "special_type": 0, "ending_balance_amt": -Decimal(ending)}]
    _line(tables, "abmc_invoice_lineitem", 100, 15)["target_id"] = 500
    tables["abmc_invoice_inventory_lineitem"] = [
        {"target_id": target_id, "account_id": 20, "amount_amt": Decimal("200.00"), "memo": None},
        {"target_id": target_id, "account_id": 21, "amount_amt": Decimal("-200.00"), "memo": None}]
    return tables


def test_qbd_inventory_posts_into_the_line_it_values(tmp_path, monkeypatch):
    """An inventory posting carries no transaction of its own: it names the invoice line whose
    stock it moves, and posts into that invoice's journal on its date."""
    book = _synthetic(tmp_path, monkeypatch, _with_inventory(500, "200.00"))
    [invoice] = [j for j in book.journals if j.key == "J:100"]
    assert (invoice.number, invoice.date, invoice.source) == ("1001", date(2026, 1, 10), "Invoice")
    assert sorted((ln.account, ln.amount) for ln in invoice.lines) == [
        ("1200", Decimal("500.00")), ("1300", Decimal("-200.00")),
        ("4000", Decimal("-500.00")), ("5000", Decimal("200.00"))]
    assert not book.rejected


def test_qbd_inventory_without_its_line_is_rejected(tmp_path, monkeypatch):
    """An inventory posting whose line is not in the file posts nothing and is counted as a record
    openqbw could not place, so the coverage lists it as a blocker."""
    book = _synthetic(tmp_path, monkeypatch, _with_inventory(999, "0"))
    assert book.rejected == {"abmc_invoice_inventory_lineitem": 2}
    assert "1300" not in _posted(book)


def test_qbd_subtotal_line_posts_nothing(tmp_path, monkeypatch):
    """A subtotal line names no account: it is not a posting, and the invoice reads as without it."""
    tables = company_rows()
    tables["abmc_invoice_lineitem"].append(
        {**_line(tables, "abmc_invoice_lineitem", 100, 15), "account_id": None, "memo": "Subtotal"})
    [invoice] = [j for j in _synthetic(tmp_path, monkeypatch, tables).journals if j.key == "J:100"]
    assert [(ln.account, ln.amount) for ln in invoice.lines] == [("1200", Decimal("500.00")),
                                                                 ("4000", Decimal("-500.00"))]


def _edited_payment(stale_link: int | None = None) -> dict:
    """The invented company with its payment linked as QuickBooks links a transaction's lines
    (the deposit line, then the customer line it names), and an earlier copy of the customer
    line that an edit of the payment left in the file. `stale_link` is a link the copy carries."""
    tables = company_rows()
    deposit = _line(tables, "abmc_received_payment_lineitem", 101, 10)
    customer = _line(tables, "abmc_received_payment_lineitem", 101, 11)
    deposit.update(target_id=601, next_target_id=602, is_source_bool=1)
    customer.update(target_id=602, next_target_id=0, is_source_bool=0)
    tables["abmc_received_payment_lineitem"].append(
        {**customer, "target_id": 590, "next_target_id": stale_link, "memo": "Before the edit"})
    return tables


def test_qbd_superseded_copy_of_an_edited_line_posts_nothing(tmp_path, monkeypatch):
    """A line no other line of its transaction links to is the copy an edit replaced: the payment
    posts only its linked lines, and the books still tie to the file."""
    def payment(tables):
        [journal] = [j for j in _synthetic(tmp_path, monkeypatch, tables).journals if j.key == "J:101"]
        return sorted((ln.account, ln.amount) for ln in journal.lines)

    assert payment(_edited_payment()) == payment(company_rows())
    assert ("1200", Decimal("-500.00")) in payment(company_rows())


def test_qbd_superseded_chain_of_an_edited_payment_posts_nothing(tmp_path, monkeypatch):
    """An edit can leave the payment's earlier lines in the file still linked to one another: only
    the lines reached from the source line post, so the copied chain posts nothing."""
    def payment(tables):
        [journal] = [j for j in _synthetic(tmp_path, monkeypatch, tables).journals if j.key == "J:101"]
        return sorted((ln.account, ln.amount) for ln in journal.lines)

    tables = _edited_payment(stale_link=591)
    copy = tables["abmc_received_payment_lineitem"][-1]
    tables["abmc_received_payment_lineitem"].append({**copy, "target_id": 591, "next_target_id": 0})
    assert payment(tables) == payment(company_rows())


def test_qbd_line_linking_outside_its_transaction_keeps_every_line(tmp_path, monkeypatch):
    """When a link names a line the file does not hold, the transaction is missing lines: nothing
    is set aside as a superseded copy, and the payment is refused for not netting to zero."""
    assert _refusal(tmp_path, monkeypatch, _edited_payment(stale_link=599)) == t(
        "migration.err_qbd_unbalanced", transactions="1001 (2026-01-20, 500.00)")


def test_qbd_linked_lines_without_a_source_line_keep_every_line(tmp_path, monkeypatch):
    """A transaction whose lines link but none is marked as its source has nothing to walk from:
    nothing is set aside, and the payment is refused for not netting to zero."""
    tables = _edited_payment()
    _line(tables, "abmc_received_payment_lineitem", 101, 10)["is_source_bool"] = 0
    assert _refusal(tmp_path, monkeypatch, tables) == t(
        "migration.err_qbd_unbalanced", transactions="1001 (2026-01-20, 500.00)")


def test_qbd_memorized_transaction_posts_nothing(tmp_path, monkeypatch):
    """A memorized transaction is a saved template, flagged on its header: its lines post nothing,
    it counts as a non-posting document, and the books still tie to the file. Only the headers of
    tables whose lines post are read."""
    tables = company_rows()
    tables["abmc_check_header"] = [{"transaction_id": 106, "is_memorized_transaction_bool": 1}]
    tables["abmc_check_lineitem"] = [
        {**_line(tables, "abmc_bill_check_lineitem", 103, account), "transaction_id": 106,
         "transaction_date": date(2026, 3, 1), "account_id": moved, "doc_num": "Template"}
        for account, moved in ((10, 10), (12, 16))]
    tables["abmc_audit_header"] = tables["perf_performance_aggr_header"] = []
    bad = [types.SimpleNamespace(kind="record", page_number=12, page_offset=0, message="bad row")]
    _serve(monkeypatch, tables, rejected={"abmc_audit_header": bad, "perf_performance_aggr_header": bad})
    book = _read(tmp_path, QBW, SYNTHETIC_QBW)
    assert "J:106" not in {j.key for j in book.journals}
    assert book.skipped == {_book_module().NON_POSTING: 2}
    assert book.rejected == {}, "headers of tables that post nothing are not read"


# ── The books must tie to the file ────────────────────────────────────────────

def test_qbd_transaction_not_balancing_refused(tmp_path, monkeypatch):
    """A transaction whose lines do not net to zero (here an invoice missing its income line) is
    refused naming it, and nothing is read."""
    tables = company_rows()
    tables["abmc_invoice_lineitem"].remove(_line(tables, "abmc_invoice_lineitem", 100, 15))
    tables["abmc_account_internal"][5]["ending_balance_amt"] = Decimal(0)
    refusal = _refusal(tmp_path, monkeypatch, tables)
    assert refusal == t("migration.err_qbd_unbalanced", transactions="1001 (2026-01-10, 500.00)")
    assert "https://github.com/celerp/celerp/issues" in refusal, "QuickBooks keeps transactions balanced, so Verify Data may find nothing"


def test_qbd_balance_not_matching_file_refused(tmp_path, monkeypatch):
    """An account whose read postings do not come to the balance the file itself states is refused
    naming the account and both balances: a missed or misread record never imports silently."""
    tables = company_rows()
    _line(tables, "abmc_bill_lineitem", 102, 17)["account_id"] = 16
    refusal = _refusal(tmp_path, monkeypatch, tables)
    assert refusal == t("migration.err_qbd_balance_mismatch",
                        accounts="Utilities (posted 120.00, QuickBooks 0.00); Utilities:Water (posted 0.00, QuickBooks 120.00)")
    assert "https://github.com/celerp/celerp/issues" in refusal, "a misread record is not something Verify Data can fix"


@pytest.mark.parametrize("unstated", ["null balance", "no balance row"])
def test_qbd_account_without_a_stated_balance_blocks_and_fails_its_check(tmp_path, monkeypatch, unstated):
    """An account whose balance the file does not state is never read as a zero balance: the
    coverage names it as a blocker with the next step, and its checks fail without the source's
    figure, so they cannot be accepted on review."""
    from celerp.importers.schema import ReconciliationMeasure as M
    from celerp.services.migrations import _measured, _row

    tables = company_rows()
    if unstated == "null balance":
        tables["abmc_account_internal"][5]["ending_balance_amt"] = None
    else:
        del tables["abmc_account_internal"][5]
    _serve(monkeypatch, tables)
    row = _coverage(tmp_path, QBW, SYNTHETIC_QBW)[t("migration.qbd_unstated_label")]
    assert (row.count, row.coverage_class) == (1, BLOCKER)
    assert row.note == t("migration.qbd_unstated_note", accounts="4000 Sales")
    (tmp_path / "x").mkdir()
    expected = _adapter().source_expectations([_copy(tmp_path / "x", QBW, SYNTHETIC_QBW)], USD).expectations
    unknown = {(e.measure, e.key) for e in expected if e.expected is None}
    assert {(M.TRIAL_BALANCE, "4000"), (M.DEBITS_EQUAL_CREDITS, "")} <= unknown
    assert (M.TRIAL_BALANCE, "1000") not in unknown, "a stated balance keeps its figure"
    check = _row(next(e for e in expected if (e.measure, e.key) == (M.TRIAL_BALANCE, "4000")), Decimal("-500"))
    assert (check["result"], check["source"]) == ("fail", None)
    assert check["rule"].endswith("; the source does not state this figure")
    assert not _measured(check), "a figure the source does not state is never accepted on review"


def test_qbd_accounts_named_alike_keep_separate_codes(tmp_path, monkeypatch):
    """Two unnumbered accounts with one name stay two accounts: the second takes its file id in
    its code, so neither absorbs the other's postings."""
    tables = company_rows()
    tables["abmc_account_user"].append({**tables["abmc_account_user"][6], "account_id": 21})
    tables["abmc_account_internal"].append({"account_id": 21, "special_type": 0, "ending_balance_amt": Decimal("0")})
    book = _synthetic(tmp_path, monkeypatch, tables)
    assert {code: a.name for code, a in book.accounts.items() if a.name == "Utilities"} == {
        "Utilities": "Utilities", "Utilities (21)": "Utilities"}


def test_qbd_unknown_account_type_refused(tmp_path, monkeypatch):
    tables = company_rows()
    tables["abmc_account_user"][0]["type"] = 99
    assert _refusal(tmp_path, monkeypatch, tables) == t(
        "migration.err_export_account_type", account="1000 Checking", type="99")


@pytest.mark.parametrize("account_id, named", [(77, "77"), (18, "Estimates"), (20, "20")],
                         ids=["not-in-chart", "non-posting", "deleted"])
def test_qbd_line_on_account_not_in_chart_refused(tmp_path, monkeypatch, account_id, named):
    """A posting line on an account the chart does not carry (one the file does not list, a
    non-posting account, or a deleted one) is refused naming its transaction and the account."""
    tables = company_rows()
    for row in tables["abmc_received_payment_lineitem"]:
        if row["account_id"] == 10:
            row["account_id"] = account_id
    assert _refusal(tmp_path, monkeypatch, tables) == t(
        "migration.err_qbd_unknown_account", transaction="1001 (2026-01-20)", account=named)


def test_qbd_asks_currency_before_building(tmp_path, monkeypatch):
    """The company file names no currency Celerp can rely on: the scan asks for it, and nothing is
    built until it is answered."""
    _serve(monkeypatch)
    adapter = _adapter()
    upload = _copy(tmp_path, QBW, SYNTHETIC_QBW)
    assert [q.key for q in adapter.inspect([upload]).questions] == ["currency"]
    with pytest.raises(ScanError) as refused:
        adapter.build_manifest([upload], MigrationDecisions(mode=CIFMode.FULL_HISTORY))
    assert str(refused.value) == t("migration.err_books_currency")


@pytest.mark.asyncio
@pytest.mark.parametrize("decisions", [{"mode": "full_history"}, {"mode": "cutover", "cutover_date": "2026-01-31"}])
async def test_qbd_migrates_and_ties(real_engine, monkeypatch, tmp_path, decisions):
    """The company file migrates through the real runner with nothing rejected, the ledger ties
    out to the file's own balances, and replaying the ledger gives back the records stored."""
    _serve(monkeypatch)
    run, rejected = await migrate(real_engine, SYNTHETIC_QBW, "Company.QBW",
                                  {**decisions, "mappings": {"currency": "USD"}}, monkeypatch, tmp_path)
    assert rejected == []
    _passing(run)
    await assert_rebuilds_from_ledger(real_engine, run.company_id)


# ── Local acceptance on a real company file ──────────────────────────────────

def _report() -> tuple[date, dict[str, Decimal]]:
    """QuickBooks' own Trial Balance of the company: the date it is as of (in the file name,
    trial-balance-YYYY-MM-DD.csv) and each account's balance by name, debit positive. QuickBooks
    names an account by its number and name ("1000 · Checking") under its parent's; the book names
    it by name alone."""
    [path] = SAMPLES.glob("trial-balance-*.csv")
    on = date.fromisoformat(path.stem.removeprefix("trial-balance-"))
    with path.open(newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    name = lambda label: ":".join(re.sub(r"^\S+ · ", "", part) for part in label.split(":"))  # noqa: E731
    balances = {name(r["account"]): Decimal(r["debit"] or 0) - Decimal(r["credit"] or 0) for r in rows}
    return on, {k: v for k, v in balances.items() if v}


@real_company
def test_qbd_real_company_ties_to_its_trial_balance(tmp_path):
    """The company file reads (so every account came to the balance the file states) into books
    whose balance sheet accounts match QuickBooks' Trial Balance; QuickBooks closes earlier years'
    income and expenses into retained earnings, so those come to its total together."""
    book = _read(tmp_path)
    on, expected = _report()
    posted = {book.accounts[code].name: v for code, v in _posted(book, on).items()}
    closing = {a.name for a in book.accounts.values()
               if a.account_type in ("revenue", "cogs", "expense") or a.control == "retained_earnings"}
    assert sum(expected.values()) == 0
    assert {k: v for k, v in posted.items() if k not in closing} == \
        {k: v for k, v in expected.items() if k not in closing}
    assert sum(v for k, v in posted.items() if k in closing) == sum(v for k, v in expected.items() if k in closing)
    coverage = _coverage(tmp_path)
    assert not [r for r in coverage.values() if r.coverage_class == BLOCKER]
    note = coverage[t("migration.qbd_unread_pages_label")]
    assert (note.count, note.coverage_class) == (89, CoverageClass.MAPPED_WITH_LOSS)


@real_company
def test_qbd_real_backup_reads_same_book_as_company_file(tmp_path):
    for d in ("w", "b"):
        (tmp_path / d).mkdir()
    assert QBB.read_bytes().count(ZLIB) == 1
    # The backup packs the company file anew, so the pages openqbw cannot decode differ.
    assert replace(_read(tmp_path / "b", QBB), unread_pages=0) == replace(_read(tmp_path / "w"), unread_pages=0)
