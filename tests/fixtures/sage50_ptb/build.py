# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""A synthetic Sage 50 (Peachtree) company backup, the `.ptb` File > Back Up writes: a zip
of Btrieve data files, one `.DAT` per table, and the DDF dictionary (FILE.DDF, FIELD.DDF,
INDEX.DDF) that names each table's file and fields.

A fictitious trading company keeps two months of books in it, January and February 2025:
beginning balances, sales and purchases on account, a receipt, a payment and a general
journal. Every figure is stated here by hand; the trial balance each period end closes at
is summed from the journals by `close`, the way Sage 50 keeps it per account.

The Btrieve layout written (page size 4096, little-endian):

- Physical pages 0 and 1 are the two shadow copies of the file control record (FCR); the one
  with the higher usage count is current, the other a stale copy holding no records. FCR:
  b"FC" at +0x00, u32 usage count at +0x04, u16 file flags at +0x10 (0x0008: compressed
  records), u16 key count at +0x14, u16 logical record length at +0x16, u16 physical record
  length at +0x18, u32 record count at +0x1C, u16 page size at +0x2A, the 8-byte owner key at
  +0x2E (all zero: none).
- Physical pages 2 and 3 are the shadow pair of the page allocation table (PAT): b"PP" at
  +0x00, u32 usage count at +0x04, u32 physical page of the next PAT (0: the last) at +0x08,
  then 680 entries from +0x10, one per logical page: u32 physical page, u16 page type
  (ord "D" data, "V" variable, "I" index, "E" extra; 0: unused). Entry 0 is never used.
- A data page: u32 logical page, u16 slot count, u16 reserved, then the slots, each of the
  FCR's physical record length. A plain slot is u16 usage (0: free), 8 bytes of system data
  (the record's number) and the record, so physical = logical + 10. A compressed slot is
  u16 usage, u32 logical V page and u16 fragment index: physical 8.
- A V page: u32 logical page, u16 fragment count, u16 reserved, a u16 offset table of count + 1
  entries (the last marks the end of the last fragment), then the fragments. A fragment is
  u32 next V page (0xFFFFFFFF: the chain ends), u16 next fragment index, then its share of the
  compressed record. Compressed records alternate blocks, starting with a literal block:
  u16 count plus that many bytes, then a run block: u16 count plus the one byte repeated.
  The decoded record is the FCR's logical record length.
- With an owner key, every page except the FCR and PAT pages is XORed byte for byte with
  key[offset % 8].

The DDF files are Btrieve files of their own, never owner-keyed: FILE.DDF records are
Xf$Id u16, Xf$Name char 20, Xf$Loc char 64, Xf$Flags u8 and 10 reserved bytes; FIELD.DDF records
Xe$Id u16, Xe$File u16, Xe$Name char 20, Xe$DataType u8, Xe$Offset u16, Xe$Size u16, Xe$Dec u8,
Xe$Flags u16; INDEX.DDF records Xi$File, Xi$Field, Xi$Number, Xi$Part and Xi$Flags, u16 each.
Field types: 0 string (space padded) and 11 zstring (NUL padded), both Windows-1252; 1 signed
and 15 autoincrement integer; 14 unsigned binary; 7 logical and 20 integer, read unsigned; 3
date (day u8, month u8, year u16; all zero: no date); 5 packed BCD money (two digits a byte,
the last nibble the sign: 0xD or 0xB negative, 0xC or 0xF positive; decimals from Xe$Dec);
2 IEEE float.

What the tables mean (the reader's contract): Chart rows are accounts keyed by GLAcntNumber,
AccountType Sage 50's account type number, BeginningBalance the balance the books opened with
on the day before General.FirstPeriodStart, Balance01..12 the account's closing balance at
General.PeriodEnd01..12 (a zero date: a period not used). JrnlHdr is one row per transaction
(JournalEx 1 general, 3 sales, 4 receipts, 6 payments, 7 purchases; CustVendId the record
number of the customer, or vendor for 6 and 7; VoidedBy the PostOrder of the transaction
that voids it). JrnlRow holds its lines, Amount debit positive, RowType 0 a line, 1 tax,
2 the customer or vendor's receivable or payable, 3 cash, 11 retainage withheld.
"""

from __future__ import annotations

import copy
import io
import struct
import zipfile
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal

PAGE = 4096
FCR_PAGES = (0, 1)
PAT_PAGES = (2, 3)
FIRST_DATA = 4
PAT_ENTRIES = 680
PAT_HEAD = 16
COMPRESSED = 0x0008
END = 0xFFFFFFFF
PLAIN_SLOT = 10                 # u16 usage + 8 bytes of system data
PAGE_HEAD = 8                   # u32 logical page, u16 slot or fragment count, u16 reserved
FRAGMENT_HEAD = 6               # u32 next V page, u16 next fragment
SPLIT_FRAGMENTS_PER_PAGE = 3    # with frag_split, so one record's chain crosses V pages

# FCR offsets
FCR_USAGE, FCR_FLAGS, FCR_KEYS, FCR_LOGICAL, FCR_PHYSICAL, FCR_COUNT, FCR_PAGE_SIZE, FCR_OWNER = (
    0x04, 0x10, 0x14, 0x16, 0x18, 0x1C, 0x2A, 0x2E)

# DDF field types
STRING, INTEGER, FLOAT, DATE, BCD, LOGICAL, ZSTRING, UNSIGNED, AUTOINC, INT20 = 0, 1, 2, 3, 5, 7, 11, 14, 15, 20

# JrnlHdr.JournalEx
GENERAL, SALES, RECEIPTS, PAYMENTS, PURCHASES = 1, 3, 4, 6, 7
# JrnlRow.RowType
LINE, TAX, PARTY, CASH, RETAINAGE = 0, 1, 2, 3, 11

COMPANY_NAME = "Highland Paper Trading"
FIRST_PERIOD = date(2025, 1, 1)
OPENED = FIRST_PERIOD - timedelta(days=1)
PERIOD_ENDS = (date(2025, 1, 31), date(2025, 2, 28))


@dataclass(frozen=True)
class Field:
    name: str
    type: int
    size: int
    dec: int = 0


@dataclass
class Table:
    name: str
    fields: list[Field]
    records: list[dict] = field(default_factory=list)
    file: str = ""

    @property
    def location(self) -> str:
        return self.file or f"{self.name.upper()}.DAT"

    def offsets(self) -> dict[str, int]:
        out, at = {}, 0
        for f in self.fields:
            out[f.name] = at
            at += f.size
        return out

    @property
    def length(self) -> int:
        return sum(f.size for f in self.fields)


# ── Values ────────────────────────────────────────────────────────────────────

def bcd(value: Decimal | int | str, size: int, dec: int, sign: int | None = None) -> bytes:
    """`value` packed as Btrieve's decimal type: 2 * size - 1 digits, then the sign nibble."""
    value = Decimal(value)
    scaled = value.scaleb(dec)
    assert scaled == scaled.to_integral_value(), (value, dec)
    digits = str(abs(int(scaled))).zfill(2 * size - 1)
    assert len(digits) == 2 * size - 1, (value, size)
    nibbles = [int(c) for c in digits] + [sign if sign is not None else (0xD if value < 0 else 0xC)]
    return bytes(nibbles[i] << 4 | nibbles[i + 1] for i in range(0, len(nibbles), 2))


def ddate(value: date | None) -> bytes:
    return bytes(4) if value is None else bytes((value.day, value.month)) + struct.pack("<H", value.year)


def encode(f: Field, value) -> bytes:
    """One field's bytes. Bytes are written as given, so a test can write any value."""
    if isinstance(value, bytes):
        assert len(value) == f.size, (f.name, value)
        return value
    if value is None:
        return bytes(f.size)
    if f.type in (STRING, ZSTRING):
        raw = value.encode("cp1252")
        assert len(raw) <= f.size, (f.name, value)
        return raw.ljust(f.size, b" " if f.type == STRING else b"\0")
    if f.type in (INTEGER, AUTOINC):
        return int(value).to_bytes(f.size, "little", signed=True)
    if f.type in (UNSIGNED, LOGICAL, INT20):
        return int(value).to_bytes(f.size, "little")
    if f.type == DATE:
        return ddate(value)
    if f.type == BCD:
        return bcd(value, f.size, f.dec)
    if f.type == FLOAT:
        return struct.pack("<f" if f.size == 4 else "<d", value)
    raise AssertionError(f"no encoding for type {f.type} of {f.name}")


def record(table: Table, values: dict) -> bytes:
    unknown = set(values) - {f.name for f in table.fields}
    assert not unknown, (table.name, unknown)
    return b"".join(encode(f, values.get(f.name)) for f in table.fields)


# ── Record compression ───────────────────────────────────────────────────────

def compress(data: bytes) -> bytes:
    """Literal and run blocks, alternating, a literal block first; runs of four or more."""
    out, literal, i = bytearray(), bytearray(), 0
    while i < len(data):
        run = 1
        while i + run < len(data) and data[i + run] == data[i] and run < 0xFFFF:
            run += 1
        if run >= 4:
            out += struct.pack("<H", len(literal)) + literal + struct.pack("<H", run) + bytes((data[i],))
            literal = bytearray()
            i += run
        else:
            literal += data[i:i + run]
            i += run
    if literal or not out:
        out += struct.pack("<H", len(literal)) + literal
    return bytes(out)


# ── Btrieve files ─────────────────────────────────────────────────────────────

def _page(logical: int, count: int, body: bytes) -> bytes:
    page = struct.pack("<IHH", logical, count, 0) + body
    assert len(page) <= PAGE
    return page.ljust(PAGE, b"\0")


def _v_pages(streams: list[bytes], first_logical: int, frag_split: int | None) -> tuple[list[bytes], list[tuple[int, int]]]:
    """V pages holding each stream as a chain of fragments, and where each chain starts."""
    chunks = [[s[i:i + frag_split] for i in range(0, len(s), frag_split)] or [b""] if frag_split else [s]
              for s in streams]
    cap = SPLIT_FRAGMENTS_PER_PAGE if frag_split else None
    pages: list[list[bytes]] = [[]]                      # fragment data per page, without heads
    places: list[list[tuple[int, int]]] = []             # (page index, fragment index) per chunk
    for parts in chunks:
        where = []
        for part in parts:
            used = sum(FRAGMENT_HEAD + len(p) for p in pages[-1]) + 2 * (len(pages[-1]) + 2)
            if (cap and len(pages[-1]) >= cap) or PAGE_HEAD + used + FRAGMENT_HEAD + len(part) > PAGE:
                pages.append([])
            pages[-1].append(part)
            where.append((len(pages) - 1, len(pages[-1]) - 1))
        places.append(where)
    links: dict[tuple[int, int], tuple[int, int]] = {}
    for where in places:
        for here, after in zip(where, where[1:] + [None]):
            links[here] = (first_logical + after[0], after[1]) if after else (END, 0xFFFF)
    out = []
    for n, parts in enumerate(pages):
        frags = [struct.pack("<IH", *links[(n, k)]) + p for k, p in enumerate(parts)]
        at = PAGE_HEAD + 2 * (len(frags) + 1)
        offsets = []
        for frag in frags:
            offsets.append(at)
            at += len(frag)
        offsets.append(at)
        out.append(_page(first_logical + n, len(frags),
                         struct.pack(f"<{len(offsets)}H", *offsets) + b"".join(frags)))
    return out, [(first_logical + w[0][0], w[0][1]) for w in places]


def _fcr(usage: int, flags: int, keys: int, logical: int, physical: int, count: int, owner: bytes) -> bytes:
    page = bytearray(PAGE)
    page[0:2] = b"FC"
    struct.pack_into("<I", page, FCR_USAGE, usage)
    struct.pack_into("<H", page, FCR_FLAGS, flags)
    struct.pack_into("<H", page, FCR_KEYS, keys)
    struct.pack_into("<H", page, FCR_LOGICAL, logical)
    struct.pack_into("<H", page, FCR_PHYSICAL, physical)
    struct.pack_into("<I", page, FCR_COUNT, count)
    struct.pack_into("<H", page, FCR_PAGE_SIZE, PAGE)
    page[FCR_OWNER:FCR_OWNER + 8] = owner
    return bytes(page)


def _pat(usage: int, entries: list[tuple[int, int]]) -> bytes:
    page = bytearray(PAGE)
    page[0:2] = b"PP"
    struct.pack_into("<II", page, 4, usage, 0)
    for logical, (physical, kind) in enumerate(entries):
        struct.pack_into("<IH", page, PAT_HEAD + 6 * logical, physical, kind)
    return bytes(page)


def _xor(page: bytes, key: bytes) -> bytes:
    return bytes(b ^ key[i % 8] for i, b in enumerate(page))


def dat(table: Table, *, owner_key: bytes | None = None, compressed: bool = False,
        frag_split: int | None = None) -> bytes:
    """One table as a Btrieve file."""
    records = [record(table, r) for r in table.records]
    logical = table.length
    physical = 8 if compressed else logical + PLAIN_SLOT
    per_page = (PAGE - PAGE_HEAD) // physical
    batches = [list(range(i, min(i + per_page, len(records)))) for i in range(0, len(records), per_page)] or [[]]
    v_pages, starts = (_v_pages([compress(r) for r in records], len(batches) + 1, frag_split)
                       if compressed else ([], []))
    data_pages = []
    for n, batch in enumerate(batches):
        if compressed:
            body = b"".join(struct.pack("<HIH", 1, *starts[i]) for i in batch)
        else:
            body = b"".join(struct.pack("<HQ", 1, i + 1) + records[i] for i in batch)
        data_pages.append(_page(n + 1, len(batch), body))
    pages = data_pages + v_pages
    assert len(pages) < PAT_ENTRIES, table.name
    entries = [(0, 0)] + [(FIRST_DATA + i, ord("D" if i < len(data_pages) else "V")) for i in range(len(pages))]
    key = owner_key or bytes(8)
    assert len(key) == 8
    if owner_key:
        pages = [_xor(p, owner_key) for p in pages]
    flags = COMPRESSED if compressed else 0
    head = [_fcr(1, flags, 1, logical, physical, 0, key), _fcr(2, flags, 1, logical, physical, len(records), key),
            _pat(1, [(0, 0)]), _pat(2, entries)]
    return b"".join(head + pages)


# ── Damage, as a disk fault or a hostile hand would leave a file ─────────────

def set_fcr(data: bytes, offset: int, fmt: str, value) -> bytes:
    out = bytearray(data)
    for p in FCR_PAGES:
        struct.pack_into(fmt, out, p * PAGE + offset, value)
    return bytes(out)


def set_pat(data: bytes, logical: int, physical: int | None = None, kind: int | None = None) -> bytes:
    out = bytearray(data)
    for p in PAT_PAGES:
        at = p * PAGE + PAT_HEAD + 6 * logical
        old_physical, old_kind = struct.unpack_from("<IH", out, at)
        struct.pack_into("<IH", out, at, old_physical if physical is None else physical,
                         old_kind if kind is None else kind)
    return bytes(out)


def set_slot_count(data: bytes, physical_page: int, n: int) -> bytes:
    out = bytearray(data)
    struct.pack_into("<H", out, physical_page * PAGE + 4, n)
    return bytes(out)


def page_kinds(data: bytes) -> list[str]:
    """The type of each used logical page, from the current PAT."""
    page = data[PAT_PAGES[1] * PAGE:(PAT_PAGES[1] + 1) * PAGE]
    out = []
    for logical in range(1, PAT_ENTRIES):
        physical, kind = struct.unpack_from("<IH", page, PAT_HEAD + 6 * logical)
        if not physical:
            break
        out.append(chr(kind))
    return out


# ── The dictionary ────────────────────────────────────────────────────────────

FILE_DDF = Table("X$File", [Field("Xf$Id", UNSIGNED, 2), Field("Xf$Name", STRING, 20), Field("Xf$Loc", STRING, 64),
                            Field("Xf$Flags", UNSIGNED, 1), Field("Xf$Reserved", STRING, 10)], file="FILE.DDF")
FIELD_DDF = Table("X$Field", [Field("Xe$Id", UNSIGNED, 2), Field("Xe$File", UNSIGNED, 2), Field("Xe$Name", STRING, 20),
                              Field("Xe$DataType", UNSIGNED, 1), Field("Xe$Offset", UNSIGNED, 2),
                              Field("Xe$Size", UNSIGNED, 2), Field("Xe$Dec", UNSIGNED, 1),
                              Field("Xe$Flags", UNSIGNED, 2)], file="FIELD.DDF")
INDEX_DDF = Table("X$Index", [Field("Xi$File", UNSIGNED, 2), Field("Xi$Field", UNSIGNED, 2),
                              Field("Xi$Number", UNSIGNED, 2), Field("Xi$Part", UNSIGNED, 2),
                              Field("Xi$Flags", UNSIGNED, 2)], file="INDEX.DDF")
DICTIONARY = (FILE_DDF, FIELD_DDF, INDEX_DDF)
FIRST_FILE_ID = 10


def ddf(tables: dict[str, Table]) -> dict[str, bytes]:
    """FILE.DDF, FIELD.DDF and INDEX.DDF describing the dictionary and `tables`."""
    files, fields, indexes = copy.deepcopy(DICTIONARY)
    ids = [*range(1, len(DICTIONARY) + 1), *range(FIRST_FILE_ID, FIRST_FILE_ID + len(tables))]
    field_id = 1
    for file_id, table in zip(ids, (*DICTIONARY, *tables.values())):
        files.records.append({"Xf$Id": file_id, "Xf$Name": table.name, "Xf$Loc": table.location, "Xf$Flags": 0})
        offsets = table.offsets()
        first = field_id
        for f in table.fields:
            fields.records.append({"Xe$Id": field_id, "Xe$File": file_id, "Xe$Name": f.name, "Xe$DataType": f.type,
                                   "Xe$Offset": offsets[f.name], "Xe$Size": f.size, "Xe$Dec": f.dec, "Xe$Flags": 0})
            field_id += 1
        indexes.records.append({"Xi$File": file_id, "Xi$Field": first, "Xi$Number": 0, "Xi$Part": 0, "Xi$Flags": 0})
    return {t.location: dat(t) for t in (files, fields, indexes)}


# ── The company ───────────────────────────────────────────────────────────────

PERIOD_FIELDS = [f"PeriodEnd{n:02d}" for n in range(1, 13)]
BALANCE_FIELDS = [f"Balance{n:02d}" for n in range(1, 13)]


def _tables() -> dict[str, Table]:
    party = [Field("RecordNumber", UNSIGNED, 4), Field("ID", STRING, 20), Field("Name", STRING, 40),
             Field("Inactive", LOGICAL, 1)]
    return {t.name: t for t in (
        Table("Company", [Field("CompanyName", STRING, 40)]),
        Table("General", [Field("FirstPeriodStart", DATE, 4), *(Field(n, DATE, 4) for n in PERIOD_FIELDS)]),
        Table("Chart", [Field("GLAcntNumber", UNSIGNED, 4), Field("AccountID", STRING, 15),
                        Field("AccountDescription", STRING, 30), Field("AccountType", INTEGER, 2),
                        Field("Inactive", LOGICAL, 1), Field("BeginningBalance", BCD, 8, 2),
                        *(Field(n, BCD, 8, 2) for n in BALANCE_FIELDS)]),
        Table("Customers", list(party)),
        Table("Vendors", list(party)),
        Table("LineItem", [Field("RecordNumber", UNSIGNED, 4), Field("ItemID", STRING, 20),
                           Field("Description", STRING, 40), Field("SalesPrice", BCD, 8, 4)]),
        Table("JrnlHdr", [Field("PostOrder", UNSIGNED, 4), Field("TransactionDate", DATE, 4),
                          Field("JournalEx", INTEGER, 2), Field("Reference", STRING, 20),
                          Field("CustVendId", UNSIGNED, 4), Field("DateDue", DATE, 4),
                          Field("CreditMemo", LOGICAL, 1), Field("Quote", LOGICAL, 1),
                          Field("BeginningBalance", LOGICAL, 1), Field("Prepayment", LOGICAL, 1),
                          Field("VoidedBy", UNSIGNED, 4), Field("ApplyToInvoice", STRING, 20),
                          Field("Description", ZSTRING, 40)]),
        Table("JrnlRow", [Field("PostOrder", UNSIGNED, 4), Field("RowNumber", UNSIGNED, 2),
                          Field("GLAcntNumber", UNSIGNED, 4), Field("Amount", BCD, 8, 2),
                          Field("RowDescription", STRING, 40), Field("RowType", INTEGER, 2),
                          Field("ItemRecordNumber", UNSIGNED, 4), Field("Quantity", BCD, 8, 4),
                          Field("TaxType", LOGICAL, 1)]),
    )}


# AccountID -> (record number, description, Sage 50 account type, inactive, beginning balance)
CHART = {
    "10200": (1, "Operating Cash", 0, 0, Decimal("5000.00")),
    "11000": (2, "Accounts Receivable", 1, 0, Decimal("0.00")),
    "12000": (3, "Inventory", 2, 0, Decimal("1000.00")),
    "20000": (4, "Accounts Payable", 10, 0, Decimal("0.00")),
    "23100": (5, "Sales Tax Payable", 12, 0, Decimal("0.00")),
    "39005": (6, "Owner Capital", 16, 0, Decimal("-6000.00")),
    "40000": (7, "Sales", 21, 0, Decimal("0.00")),
    "50000": (8, "Cost of Sales", 23, 0, Decimal("0.00")),
    "64000": (9, "Office Supplies", 24, 1, Decimal("0.00")),
}
CUSTOMERS = {1: ("ABEBE", "Abebe Books"), 2: ("BOLE", "Bole Cafe")}
VENDORS = {1: ("PAPER", "Paper Supply Ltd")}
ITEMS = {1: ("PAPER-A4", "A4 paper, ream", Decimal("5.0000")), 2: ("PEN-BLUE", "Blue pen", Decimal("1.5000"))}

# PostOrder -> header fields, then rows (account, amount, row type, item record, quantity, description)
JOURNALS = {
    1: (dict(TransactionDate=date(2025, 1, 5), JournalEx=SALES, Reference="1001", CustVendId=1,
             DateDue=date(2025, 2, 4), Description="Paper"),
        [("11000", "115.00", PARTY, 0, "0", "Abebe Books"),
         ("40000", "-100.00", LINE, 1, "20", "A4 paper, ream"),
         ("23100", "-15.00", TAX, 0, "0", "Sales tax")]),
    2: (dict(TransactionDate=date(2025, 1, 12), JournalEx=SALES, Reference="1002", CustVendId=2,
             DateDue=date(2025, 2, 11), Description="Paper and pens"),
        [("11000", "230.00", PARTY, 0, "0", "Bole Cafe"),
         ("40000", "-150.00", LINE, 1, "30", "A4 paper, ream"),
         ("40000", "-50.00", LINE, 2, "40", "Blue pen"),
         ("23100", "-30.00", TAX, 0, "0", "Sales tax")]),
    3: (dict(TransactionDate=date(2025, 1, 20), JournalEx=RECEIPTS, Reference="R1", CustVendId=1,
             ApplyToInvoice="1001", Description="Payment"),
        [("10200", "115.00", CASH, 0, "0", "Payment"),
         ("11000", "-115.00", PARTY, 0, "0", "Abebe Books")]),
    4: (dict(TransactionDate=date(2025, 1, 25), JournalEx=PURCHASES, Reference="B501", CustVendId=1,
             DateDue=date(2025, 2, 24), Description="Paper stock"),
        [("12000", "300.00", LINE, 1, "100", "A4 paper, ream"),
         ("20000", "-300.00", PARTY, 0, "0", "Paper Supply Ltd")]),
    5: (dict(TransactionDate=date(2025, 2, 3), JournalEx=PAYMENTS, Reference="C101", CustVendId=1,
             ApplyToInvoice="B501", Description="Paper stock"),
        [("20000", "300.00", PARTY, 0, "0", "Paper Supply Ltd"),
         ("10200", "-300.00", CASH, 0, "0", "Check C101")]),
    6: (dict(TransactionDate=date(2025, 2, 10), JournalEx=GENERAL, Reference="GJ1", Description="Cost of paper sold"),
        [("50000", "250.00", LINE, 0, "0", "Cost of paper sold"),
         ("12000", "-250.00", LINE, 0, "0", "Cost of paper sold")]),
    7: (dict(TransactionDate=date(2025, 2, 15), JournalEx=SALES, Reference="1003", CustVendId=1,
             DateDue=date(2025, 3, 17), Description="Paper"),
        [("11000", "57.50", PARTY, 0, "0", "Abebe Books"),
         ("40000", "-50.00", LINE, 1, "10", "A4 paper, ream"),
         ("23100", "-7.50", TAX, 0, "0", "Sales tax")]),
}
HEADER_DEFAULTS = dict(CustVendId=0, DateDue=None, CreditMemo=0, Quote=0, BeginningBalance=0, Prepayment=0,
                       VoidedBy=0, ApplyToInvoice="", Description="")


def _header(post_order: int, fields: dict) -> dict:
    return {"PostOrder": post_order, **HEADER_DEFAULTS, **fields}


def _rows(tables: dict[str, Table], post_order: int, rows) -> list[dict]:
    numbers = {a: n for a, (n, *_) in CHART.items()} | {
        r["AccountID"]: r["GLAcntNumber"] for r in tables["Chart"].records}
    return [{"PostOrder": post_order, "RowNumber": i, "GLAcntNumber": numbers[account], "Amount": Decimal(amount),
             "RowDescription": description, "RowType": row_type, "ItemRecordNumber": item,
             "Quantity": Decimal(quantity), "TaxType": 1 if row_type == TAX else 0}
            for i, (account, amount, row_type, item, quantity, description) in enumerate(rows, start=1)]


def company() -> dict[str, Table]:
    """The company's tables, closed: every Balance field summed from the journals."""
    tables = _tables()
    tables["Company"].records = [{"CompanyName": COMPANY_NAME}]
    tables["General"].records = [{"FirstPeriodStart": FIRST_PERIOD,
                                  **dict(zip(PERIOD_FIELDS, PERIOD_ENDS))}]
    tables["Chart"].records = [{"GLAcntNumber": n, "AccountID": code, "AccountDescription": name, "AccountType": kind,
                                "Inactive": inactive, "BeginningBalance": opening}
                               for code, (n, name, kind, inactive, opening) in CHART.items()]
    for name, people in (("Customers", CUSTOMERS), ("Vendors", VENDORS)):
        tables[name].records = [{"RecordNumber": n, "ID": i, "Name": nm, "Inactive": 0} for n, (i, nm) in people.items()]
    tables["LineItem"].records = [{"RecordNumber": n, "ItemID": i, "Description": d, "SalesPrice": p}
                                  for n, (i, d, p) in ITEMS.items()]
    for post_order, (fields, rows) in JOURNALS.items():
        add_journal(tables, fields, rows, post_order=post_order, close_after=False)
    return close(tables)


def add_journal(tables: dict[str, Table], fields: dict, rows, *, post_order: int | None = None,
                close_after: bool = True) -> int:
    """One more transaction; returns its PostOrder."""
    if post_order is None:
        post_order = max(h["PostOrder"] for h in tables["JrnlHdr"].records) + 1
    tables["JrnlHdr"].records.append(_header(post_order, fields))
    tables["JrnlRow"].records.extend(_rows(tables, post_order, rows))
    if close_after:
        close(tables)
    return post_order


def close(tables: dict[str, Table]) -> dict[str, Table]:
    """Each account's Balance fields: its closing balance at each period end in use, the
    beginning balance plus every posted row dated on or before it. A customer or vendor
    beginning-balance transaction posts nothing: the beginning balances carry it, and a quote
    posts nothing at all."""
    [general] = tables["General"].records
    ends = [(n, general.get(f)) for n, f in enumerate(PERIOD_FIELDS)]
    posted = {h["PostOrder"]: h["TransactionDate"] for h in tables["JrnlHdr"].records if not (h["BeginningBalance"] or h["Quote"])}
    for account in tables["Chart"].records:
        rows = [(posted[r["PostOrder"]], r["Amount"]) for r in tables["JrnlRow"].records
                if r["GLAcntNumber"] == account["GLAcntNumber"] and r["PostOrder"] in posted]
        for n, end in ends:
            account[BALANCE_FIELDS[n]] = (account["BeginningBalance"] + sum(
                (a for d, a in rows if d <= end), Decimal(0))) if end else Decimal(0)
    return tables


def header(tables: dict[str, Table], reference: str) -> dict:
    [found] = [h for h in tables["JrnlHdr"].records if h["Reference"] == reference]
    return found


def voided(tables: dict[str, Table], reference: str) -> dict[str, Table]:
    """The transaction `reference` voided two days later, as Sage 50 voids one: a reversing
    transaction, the original's VoidedBy naming it."""
    original = header(tables, reference)
    rows = [r for r in tables["JrnlRow"].records if r["PostOrder"] == original["PostOrder"]]
    fields = {k: v for k, v in original.items() if k not in ("PostOrder", "VoidedBy")}
    fields.update(TransactionDate=original["TransactionDate"] + timedelta(days=2), Reference=f"V{reference}")
    number = add_journal(tables, fields, [], close_after=False)
    tables["JrnlRow"].records.extend({**r, "PostOrder": number, "Amount": -r["Amount"]} for r in rows)
    original["VoidedBy"] = number
    return close(tables)


def retained(tables: dict[str, Table], reference: str, percent: int = 10) -> dict[str, Table]:
    """`percent` of the transaction's receivable or payable withheld as retainage."""
    number = header(tables, reference)["PostOrder"]
    [party] = [r for r in tables["JrnlRow"].records if r["PostOrder"] == number and r["RowType"] == PARTY]
    held = (party["Amount"] * percent / 100).quantize(Decimal("0.01"))
    party["Amount"] -= held
    rows = tables["JrnlRow"].records
    rows.insert(rows.index(party) + 1, {**party, "Amount": held, "RowType": RETAINAGE,
                                        "RowNumber": max(r["RowNumber"] for r in rows if r["PostOrder"] == number) + 1})
    return close(tables)


def prepayment(tables: dict[str, Table]) -> dict[str, Table]:
    """A 150.00 advance from Abebe Books on 21 January, applied to nothing."""
    add_journal(tables, dict(TransactionDate=date(2025, 1, 21), JournalEx=RECEIPTS, Reference="R4", CustVendId=1,
                             Prepayment=1, Description="Advance"),
                [("10200", "150.00", CASH, 0, "0", "Advance"), ("11000", "-150.00", PARTY, 0, "0", "Abebe Books")])
    return tables


def quote(tables: dict[str, Table]) -> dict[str, Table]:
    """Quote Q1 for Bole Cafe on 18 February: its rows are a sale's, and it posts nothing."""
    add_journal(tables, dict(TransactionDate=date(2025, 2, 18), JournalEx=SALES, Reference="Q1", CustVendId=2,
                             Quote=1, DateDue=date(2025, 3, 20), Description="Pens"),
                [("11000", "23.00", PARTY, 0, "0", "Bole Cafe"), ("40000", "-20.00", LINE, 2, "16", "Blue pen"),
                 ("23100", "-3.00", TAX, 0, "0", "Sales tax")])
    return tables


def credit_memo(tables: dict[str, Table]) -> dict[str, Table]:
    """Credit memo CM1 for Bole Cafe on 18 February, 23.00 for returned pens, applied to 1002."""
    add_journal(tables, dict(TransactionDate=date(2025, 2, 18), JournalEx=SALES, Reference="CM1", CustVendId=2,
                             CreditMemo=1, ApplyToInvoice="1002", Description="Returned pens"),
                [("11000", "-23.00", PARTY, 0, "0", "Bole Cafe"), ("40000", "20.00", LINE, 2, "16", "Blue pen"),
                 ("23100", "3.00", TAX, 0, "0", "Sales tax")])
    return tables


def beginning(tables: dict[str, Table], reference: str) -> dict[str, Table]:
    """The sale `reference` entered as a customer beginning balance, dated before the first
    period: the beginning balances move its receivable from capital, and it posts nothing."""
    entry = header(tables, reference)
    entry.update(BeginningBalance=1, TransactionDate=OPENED - timedelta(days=10))
    [party] = [r for r in tables["JrnlRow"].records if r["PostOrder"] == entry["PostOrder"] and r["RowType"] == PARTY]
    chart = {a["GLAcntNumber"]: a for a in tables["Chart"].records}
    chart[party["GLAcntNumber"]]["BeginningBalance"] += party["Amount"]
    chart[CHART["39005"][0]]["BeginningBalance"] -= party["Amount"]
    return close(tables)


# ── The backup ───────────────────────────────────────────────────────────────

def ptb(tables: dict[str, Table] | None = None, *, owner_key: bytes | None = None, compressed: tuple[str, ...] = (),
        frag_split: int | None = None, omit: tuple[str, ...] = (), members: dict[str, bytes | None] | None = None) -> bytes:
    """The backup zip: the dictionary, then each table's file. `omit` leaves members out by
    name; `members` adds or replaces members (None removes one)."""
    tables = company() if tables is None else tables
    files = ddf(tables)
    for t in tables.values():
        files[t.location] = dat(t, owner_key=owner_key, compressed=t.name in compressed, frag_split=frag_split)
    for name, data in (members or {}).items():
        files[name] = data
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in files.items():
            if data is not None and name not in omit:
                z.writestr(name, data)
    return out.getvalue()


def table_file(tables: dict[str, Table], name: str, **kwargs) -> tuple[str, bytes]:
    """One table's member name and Btrieve file, to damage and put back through `members`."""
    return tables[name].location, dat(tables[name], **kwargs)
