# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Synthetic QuickBooks Desktop files for the tests, built from invented bytes.

`company_file()` is a stand-in company file: whole 4096-byte pages, named as a company file at its
superblock. `backup()` packs any company file the way File > Back Up Company does: a Microsoft
compound file (version 3, 512-byte sectors) whose stream file_COMPANY_FILE is the company file
packed by zlib, and whose small stream Compression_Header (kept in the mini stream) names the
packing.

`company_rows()` is a company's tables as openqbw reads them (one dict per row, column name to
value), and `RowsBook` serves them the way `openqbw.open_book(...).rows(table)` does, so the
importer runs on invented books without a decoded company file."""

from __future__ import annotations

import copy
import hashlib
import struct
import types
import warnings
import zlib
from datetime import date
from decimal import Decimal

import openqbw

PAGE = 4096
SUPERBLOCK = (20, (0xDA7ABA5E).to_bytes(4, "little"))  # where a company file names itself
ZLIB = b"Compression_Format=Deflate_ZLIB;"
SIGNATURE = bytes.fromhex("d0cf11e0a1b11ae1")
SECTOR, MINI, CUTOFF = 512, 64, 4096
END, FAT_SECTOR, FREE, NONE = 0xFFFFFFFE, 0xFFFFFFFD, 0xFFFFFFFF, 0xFFFFFFFF


def company_file(pages: int = 4) -> bytes:
    """`pages` pages of invented bytes: half noise, half zeros, so zlib packs them to about half."""
    out = bytearray()
    for n in range(pages):
        noise = b"".join(hashlib.sha256(f"{n}:{k}".encode()).digest() for k in range(PAGE // 64))
        out += noise + bytes(PAGE - len(noise))
    at, magic = SUPERBLOCK
    out[at:at + 4] = magic
    return bytes(out)


def _entry(name: str, kind: int, start: int, size: int, child: int = NONE, right: int = NONE) -> bytes:
    raw = name.encode("utf-16-le") + b"\0\0" if name else b""
    return (raw.ljust(64, b"\0") + struct.pack("<HBB3I", len(raw), kind, 1, NONE, right, child)
            + bytes(36) + struct.pack("<IQ", start, size))


def _chain(fat: list[int], first: int, count: int) -> None:
    for k in range(count):
        fat[first + k] = first + k + 1 if k < count - 1 else END


def _sectors(raw: bytes, size: int = SECTOR) -> int:
    return -(-len(raw) // size)


def backup(company: bytes, header: bytes = ZLIB + b"Compression_Level=6;", mini_size: int = 0,
           streams: int = 0) -> bytes:
    """`company` packed into a QuickBooks backup. Sectors, in order: the allocation table, the
    directory (listing `streams` more empty streams when given), the mini stream (padded to
    `mini_size` bytes when given), the mini table, then the packed company file."""
    packed = zlib.compress(company, 6)
    assert len(header) < CUTOFF <= len(packed)
    mini = header.ljust(max(_sectors(header, MINI) * MINI, mini_size), b"\0")
    minifat = struct.pack(f"<{_sectors(header, MINI)}I", *range(1, _sectors(header, MINI)), END)
    entries = -(-(4 + streams) // 4) * 4  # directory: root, header, company, `streams`, unused to a sector
    parts = [entries * 128, mini, minifat, packed]
    body = sum(_sectors(p) if isinstance(p, bytes) else p // SECTOR for p in parts)
    nfat = 1
    while nfat * (SECTOR // 4) < nfat + body:
        nfat += 1
    dir0 = nfat
    mini0 = dir0 + entries // 4
    minifat0 = mini0 + _sectors(mini)
    company0 = minifat0 + 1
    fat = [FREE] * (nfat * SECTOR // 4)
    fat[:nfat] = [FAT_SECTOR] * nfat
    for first, count in ((dir0, entries // 4), (mini0, _sectors(mini)), (minifat0, 1), (company0, _sectors(packed))):
        _chain(fat, first, count)
    directory = (_entry("Root Entry", 5, mini0, len(mini), child=1)
                 + _entry("Compression_Header", 2, 0, len(header), right=2)
                 + _entry("file_COMPANY_FILE", 2, company0, len(packed))
                 + b"".join(_entry(f"s{n}", 2, 0, 0) for n in range(streams))
                 + _entry("", 0, 0, 0) * (entries - 3 - streams))
    head = bytearray(SECTOR)
    head[:8] = SIGNATURE
    struct.pack_into("<HHHHH", head, 0x18, 0x3E, 3, 0xFFFE, 9, 6)
    struct.pack_into("<IIIIIIIII", head, 0x28, 0, nfat, dir0, 0, CUTOFF, minifat0, 1, END, 0)
    struct.pack_into("<109I", head, 0x4C, *range(nfat), *[FREE] * (109 - nfat))
    pad = lambda raw: raw.ljust(_sectors(raw) * SECTOR, b"\0")  # noqa: E731
    return b"".join([bytes(head), struct.pack(f"<{len(fat)}I", *fat), directory,
                     pad(mini), pad(minifat), pad(packed)])


# ── A company's tables as openqbw reads them ─────────────────────────────────
# Amounts are in QuickBooks' own sign: a credit is positive. An account's ending_balance_amt is
# its balance over all its postings, in the same sign.

def _account(account_id, name, kind, num=None, parent=None, **flags):
    return {"account_id": account_id, "account_num": num, "name": name, "parent_id": parent, "type": kind,
            "is_deleted_bool": 0, "is_hidden_bool": 0, "currency_id": None, **flags}


def _line(transaction_id, on, account_id, amount, doc=None, memo=None, no_post=0, **parties):
    return {"transaction_id": transaction_id, "transaction_date": on, "account_id": account_id,
            "amount_amt": None if amount is None else Decimal(amount), "is_no_post_bool": no_post, "memo": memo,
            "customer_id": None, "vendor_id": None, "doc_num": doc, **parties}


ACCOUNTS = [
    _account(10, "Checking", 0, "1000"),
    _account(11, "Accounts Receivable", 1, "1200"),
    _account(12, "Accounts Payable", 5, "2000"),
    _account(13, "Retained Earnings", 9, "3900"),
    _account(14, "Opening Balance Equity", 9, "3000"),
    _account(15, "Sales", 10, "4000"),
    _account(16, "Utilities", 12),
    _account(17, "Water", 12, parent=16),
    _account(18, "Estimates", 15),
    _account(19, "Petty Cash", 0, "1000", is_hidden_bool=1),
    # A deleted account keeps its row, with no name, and the balance it had when it was deleted.
    _account(20, None, 0, is_deleted_bool=1),
]
ENDING = {10: "-1380.00", 11: "0", 12: "0", 13: "0", 14: "1000.00", 15: "500.00", 16: "0", 17: "-120.00",
          18: "0", 19: "0", 20: "-250.00"}
LINES = {
    "abmc_general_journal_lineitem": [
        _line(104, date(2025, 12, 31), 10, "-1000.00", memo="Opening cash"),
        _line(104, date(2025, 12, 31), 14, "1000.00")],
    "abmc_invoice_lineitem": [
        _line(100, date(2026, 1, 10), 11, "-500.00", "1001", customer_id=1),
        _line(100, date(2026, 1, 10), 15, "500.00", "1001", "Consulting", customer_id=1),
        _line(100, date(2026, 1, 10), None, None, "1001", "Thank you for your business")],
    "abmc_received_payment_lineitem": [
        _line(101, date(2026, 1, 20), 10, "-500.00", "1001"),
        _line(101, date(2026, 1, 20), 11, "500.00", "1001", customer_id=1)],
    "abmc_bill_lineitem": [
        _line(102, date(2026, 2, 5), 17, "-120.00", "B-7", "Water, January", vendor_id=2),
        _line(102, date(2026, 2, 5), 12, "120.00", "B-7", vendor_id=2),
        _line(102, date(2026, 2, 5), 15, "0.00", "B-7")],
    "abmc_bill_check_lineitem": [
        _line(103, date(2026, 2, 15), 12, "-120.00", "301", vendor_id=2),
        _line(103, date(2026, 2, 15), 10, "120.00", "301")],
    "abmc_estimate_lineitem": [
        _line(105, date(2026, 2, 20), 11, "-300.00", "E-1", no_post=1),
        _line(105, date(2026, 2, 20), 15, "300.00", "E-1", no_post=1)],
    "abmc_audit_lineitem": [
        _line(100, date(2026, 1, 10), 11, "-500.00", "1001"),
        _line(100, date(2026, 1, 10), 15, "500.00", "1001")],
}


def company_rows() -> dict[str, list[dict]]:
    """A small company's tables: a chart (a sub-account, an account kept off the books, two
    accounts numbered alike), a customer, a vendor, an item, and its transactions (an opening
    journal, an invoice and its payment, a bill and its check, an estimate, and the audit trail's
    copy of the invoice). A fresh copy each call."""
    tables = {
        "abmc_account_user": ACCOUNTS,
        "abmc_account_internal": [{"account_id": a["account_id"], "special_type": 8 if a["account_id"] == 13 else 0,
                                   "ending_balance_amt": Decimal(ENDING[a["account_id"]])} for a in ACCOUNTS],
        "abmc_customer_user": [{"customer_id": 1, "name": "Harbor Cafe", "parent_id": None, "is_deleted_bool": 0},
                               {"customer_id": 4, "name": None, "parent_id": None, "is_deleted_bool": 1}],
        "abmc_vendor_user": [{"vendor_id": 2, "name": "City Water", "parent_id": None, "is_deleted_bool": 0},
                             {"vendor_id": 5, "name": None, "parent_id": None, "is_deleted_bool": 1}],
        "abmc_item_user": [{"item_id": 3, "name": "Consulting", "parent_id": None, "is_deleted_bool": 0,
                            "sales_price_amt": Decimal("100.00"), "description": "Hourly consulting"}],
        **LINES,
    }
    return copy.deepcopy(tables)


class TableRows:
    """`openqbw.TableRows` over a list: rows come as they are iterated (`served` counts them), and
    `rejected` is the lenient read's skipped records once the iteration ends, with an
    `OpenQBWWarning` as openqbw issues."""

    def __init__(self, rows: list[dict], rejected: list, warnings_found: list):
        self._rows, self._rejected = iter(rows), rejected
        self.rejected: list = []
        self.warnings = warnings_found
        self.served = 0

    def __iter__(self):
        return self

    def __next__(self) -> dict:
        row = next(self._rows, None)
        if row is None:
            if self._rejected and not self.rejected:
                self.rejected = self._rejected
                warnings.warn("openqbw: skipped undecodable records", openqbw.OpenQBWWarning, stacklevel=2)
            raise StopIteration
        self.served += 1
        return row


class RowsBook:
    """`openqbw.open_book(path)` over `tables` instead of a company file: `rows(table)` returns the
    table's rows as a `TableRows`, with those listed in `rejected` (table -> skipped records) as the
    lenient read reports them, and `unresolved` row pages that did not decode; like openqbw, a read
    that skipped records or met such pages also issues an `OpenQBWWarning`. `opened` holds every
    path opened, with whether it was opened leniently; `read` each table's `TableRows`."""

    def __init__(self, tables: dict[str, list[dict]], rejected: dict[str, list] | None = None,
                 unresolved: list[int] | None = None):
        self._tables, self._rejected = tables, rejected or {}
        self.unresolved_pages = list(unresolved or [])
        self.opened: list[tuple[str, bool]] = []
        self.read: dict[str, TableRows] = {}

    def open_book(self, path, *, lenient=False):
        self.opened.append((str(path), lenient))
        return self

    @property
    def tables(self) -> list[str]:
        return sorted(self._tables)

    def rows(self, table: str):
        rejected = list(self._rejected.get(table, []))
        found = [types.SimpleNamespace(kind="undecoded_row_pages", message="row pages did not decode")
                 ] if self.unresolved_pages else []
        for w in found:
            warnings.warn(f"openqbw: {w.message}", openqbw.OpenQBWWarning, stacklevel=2)
        self.read[table] = TableRows(list(self._tables.get(table, [])), rejected, found)
        return self.read[table]
