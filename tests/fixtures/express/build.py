# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""A synthetic Express (Thailand) company, in both forms the importer reads: the native backup
Express writes (one `.5` file) and a zip of the company folder (the loose DBF tables).

A fictitious paper trader keeps the first two months of its 2026 fiscal year (Buddhist era 2569)
in it: opening balances, two sales invoices, a receipt, a purchase bill and a general journal.
Every figure is stated here by hand; the GLBAL balances each period closes at are summed from
the journals by `close`, the way Express keeps them per account, department and job.

The `.5` layout written (integers little-endian unless stated):

- File header: b"111\\0", three big-endian u16 (3, 1, 0x0053: the first entry), a 4-byte backup
  stamp at 0x0E, the company name (cp874, NUL padded) from 0x12 to 0x53.
- Entries back to back from 0x53 to the end of the file. Each is a 355-byte header and a payload
  of stored size + 2 bytes: name (ASCII, NUL padded, 50 bytes) at +0x00, the stamp at +0x32,
  u32 Unix mode 0x81B6 at +0x3C, u32 uncompressed size at +0x46, u32 mtime at +0x4E, u32 stored
  size at +0x56, method byte at +0x5A: b"Y" a complete Unix `compress` stream (magic 1F 9D,
  flags 0x8C) whose stored size is its length less 2, b"N" the member itself followed by two
  NUL bytes, stored size = its length.

The DBF tables are Visual FoxPro (0x30, with the 263-byte backlink area) or dBASE III (0x03):
a 32-byte header (version, last update YY MM DD, u32 record count, u16 header length, u16 record
length, code page mark at 29), 32-byte field descriptors (name 11 bytes, type, u32 offset, length,
decimals), 0x0D, then records (a deletion flag byte, b"*" deleted) and a closing 0x1A. C is cp874
text padded with spaces, N right-aligned text, D `YYYYMMDD` in the Buddhist era (blank: spaces),
L b"T" / b"F" / b"?", B an 8-byte double. A value given as bytes is written verbatim.

Codes this fixture uses (generator-defined): GLACC.GROUP 1 asset, 2 liability, 3 equity,
4 revenue, 5 expense; GLACC.STATUS "I" inactive, " " active; GLJNLIT.TRNTYP "D" / "C";
ARTRN.RECTYP / APTRN.RECTYP "3" invoice or bill; ISTAB.TABTYP "DP" department.
"""

from __future__ import annotations

import io
import struct
import zipfile
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

BE = 543
COMPANY_THAI = "บริษัท สยามเปเปอร์เทรดดิ้ง จำกัด"
COMPANY_ENGLISH = "Siam Paper Trading Co., Ltd."
TAX_ID = "0105569000017"
OPENED = date(2025, 12, 31)
PERIOD_ENDS = (date(2026, 1, 31), date(2026, 2, 28))
STAMP = b"\x11\x22\x33\x44"
MTIME = 1767225600
MODE = 0x81B6
ENTRY_HEAD = 355
FIRST_ENTRY = 0x53
FOLDER = "SIAMPAPER/"
# The members Express writes beside the tables: a report form and the database version.
EXTRAS = {"GLJNL00.RF1": b"report form " * 40, "DB_VER.REF": b"1.94"}
STORED = ("DB_VER.REF",)

# Balances brought forward a year before the fiscal year opened, and what last year moved.
BEGLY = {"1110": Decimal("10000.00"), "1120": Decimal("50000.00"), "1140": Decimal("20000.00"),
         "3100": Decimal("-80000.00")}
LAST_YEAR = {"1110": Decimal("5000.00"), "3100": Decimal("-5000.00")}   # posted in period 12 last year


# ── Unix compress (.Z), the codec of the backup's members ─────────────────────

class _Bits:
    """Codes written least significant bit first, in groups of eight codes as compress(1) writes
    them: when the code width changes or the table is cleared, the open group is padded out."""

    def __init__(self) -> None:
        self.out = bytearray(b"\x1f\x9d\x8c")
        self.group = 0
        self.used = 0
        self.width = 9

    def put(self, code: int) -> None:
        self.group |= code << self.used
        self.used += self.width
        if self.used == self.width * 8:
            self._flush()

    def _flush(self, whole: bool = True) -> None:
        if self.used:
            n = self.width if whole else (self.used + 7) // 8
            self.out += self.group.to_bytes(self.width, "little")[:n]
        self.group = self.used = 0

    def regroup(self, width: int) -> None:
        self._flush()
        self.width = width

    def end(self) -> bytes:
        self._flush(whole=False)
        return bytes(self.out)


def compress(data: bytes, *, clear_after: int | None = None) -> bytes:
    """`data` as compress -b12 writes it (block mode). With `clear_after`, the table is cleared
    after that many codes, the way compress clears it when the ratio falls."""
    bits = _Bits()
    table: dict[tuple[int, int], int] = {}
    free, codes = 257, 0
    if not data:
        return bits.end()
    ent = data[0]
    for c in data[1:]:
        if (ent, c) in table:
            ent = table[ent, c]
            continue
        bits.put(ent)
        codes += 1
        if free > (1 << bits.width) - 1 and bits.width < 12:
            bits.regroup(bits.width + 1)
        if clear_after and codes % clear_after == 0:
            table.clear()
            free = 257
            bits.put(256)
            bits.regroup(9)
        elif free < 4096:
            table[ent, c] = free
            free += 1
        ent = c
    bits.put(ent)
    return bits.end()


def pack(codes: list[int]) -> bytes:
    """A stream of the 9-bit codes given, as they stand: for streams no encoder writes."""
    bits = _Bits()
    for code in codes:
        bits.put(code)
    return bits.end()


# ── DBF tables ────────────────────────────────────────────────────────────────

@dataclass
class Field:
    name: str
    type: str
    length: int
    dec: int = 0


@dataclass
class Table:
    name: str
    fields: list[Field]
    records: list[dict] = field(default_factory=list)
    version: int = 0x30
    codepage: int = 0x7C
    deleted: set[int] = field(default_factory=set)     # 0-based positions written with b"*"


def F(spec: str) -> Field:
    """A field from its schema text, e.g. "ACCNUM:C15" or "AMOUNT:N13.2"."""
    name, kind = spec.split(":")
    size, _, dec = kind[1:].partition(".")
    return Field(name, kind[0], int(size), int(dec or 0))


def _value(f: Field, value) -> bytes:
    if isinstance(value, bytes):
        return value.ljust(f.length, b" ")[:f.length]
    if f.type == "C":
        return (value or "").encode("cp874").ljust(f.length, b" ")[:f.length]
    if f.type == "N":
        return (b" " * f.length if value is None else
                format(Decimal(value), f".{f.dec}f").encode().rjust(f.length, b" "))
    if f.type == "D":
        return b" " * 8 if value is None else f"{value.year + BE:04d}{value.month:02d}{value.day:02d}".encode()
    if f.type == "L":
        return b"?" if value is None else (b"T" if value else b"F")
    if f.type == "B":
        return struct.pack("<d", float(value or 0))
    raise ValueError(f.type)


def dbf(table: Table) -> bytes:
    fields = b""
    offset = 1
    for f in table.fields:
        fields += struct.pack("<11sc I BB 14x", f.name.encode("ascii"), f.type.encode("ascii"),
                              offset, f.length, f.dec)
        offset += f.length
    backlink = 263 if table.version == 0x30 else 0
    header_len = 32 + len(fields) + 1 + backlink
    head = struct.pack("<B3B I HH 16x B B 2x", table.version, 126, 2, 28, len(table.records), header_len,
                       offset, 0, table.codepage)
    rows = b"".join((b"*" if i in table.deleted else b" ") + b"".join(_value(f, r.get(f.name)) for f in table.fields)
                    for i, r in enumerate(table.records))
    return head + fields + b"\r" + b"\0" * backlink + rows + b"\x1a"


# ── The company ───────────────────────────────────────────────────────────────

def _t(name: str, specs: str, records: list[dict], **kw) -> Table:
    return Table(name, [F(s) for s in specs.split()], records, **kw)


def _lines(voucher: str, *rows) -> list[dict]:
    return [{"VOUCHER": voucher, "ACCNUM": a, "TRNTYP": "D" if amt > 0 else "C", "AMOUNT": abs(Decimal(amt)),
             "DEPCOD": dep, "JOBCOD": job, "DESCRP": ""} for a, amt, dep, job in rows]


def _isprd() -> dict:
    out = {}
    for n in range(1, 13):
        first = date(2026, n, 1)
        last = date(2026 + n // 12, n % 12 + 1, 1).toordinal() - 1
        out[f"BEG{n}"], out[f"END{n}"] = first, date.fromordinal(last)
        out[f"BEG{n}NY"], out[f"END{n}NY"] = first.replace(year=2027), date.fromordinal(last).replace(year=2027)
    return out


GLBAL_FIELDS = ("ACCNUM:C15 DEPCOD:C4 JOBCOD:C6 BEGLY:B8.2 "
                + " ".join(f"DEBIT{n}LY:B8.2 CREDIT{n}LY:B8.2" for n in range(1, 13))
                + " DEBITCLS:B8.2 CREDITCLS:B8.2 "
                + " ".join(f"DEBIT{n}:B8.2 CREDIT{n}:B8.2" for n in range(1, 13)))


def company() -> dict[str, Table]:
    """The company's tables, fresh each call (mutate freely, then `close` after changing amounts)."""
    tables = [
        _t("ISINFO", "THINAM:C60 ENGNAM:C60 TAXID:C15 VATRAT:N5.2",
           [{"THINAM": COMPANY_THAI, "ENGNAM": COMPANY_ENGLISH, "TAXID": TAX_ID, "VATRAT": Decimal("7.00")}]),
        _t("ISPRD", " ".join(f"BEG{n}:D8 END{n}:D8 BEG{n}NY:D8 END{n}NY:D8" for n in range(1, 13)), [_isprd()],
           version=0x03, codepage=0),
        _t("GLACC", "ACCNUM:C15 ACCNAM:C50 LEVEL:N1 PARENT:C15 GROUP:C1 ACCTYP:C1 NATURE:C1 STATUS:C1", [
            {"ACCNUM": c, "ACCNAM": n, "LEVEL": Decimal(2), "PARENT": c[0] + "000", "GROUP": g, "ACCTYP": "1",
             "NATURE": "D" if g in "15" else "C", "STATUS": s}
            for c, n, g, s in [("1110", "เงินสด", "1", " "), ("1120", "Bank current account", "1", " "),
                               ("1130", "Accounts receivable", "1", " "), ("1140", "Inventory", "1", " "),
                               ("1150", "Input VAT", "1", " "), ("2110", "Accounts payable", "2", " "),
                               ("2120", "Output VAT", "2", " "), ("3100", "Share capital", "3", " "),
                               ("4100", "Sales", "4", " "), ("5100", "Cost of sales", "5", " "),
                               ("5200", "Office expense", "5", "I")]], version=0x03),
        _t("GLJNL", "JNLTYP:C2 VOUDAT:D8 VOUCHER:C12 DESCRP:C50 DOCSTAT:C1", [
            {"JNLTYP": t, "VOUDAT": d, "VOUCHER": v, "DESCRP": s, "DOCSTAT": " "}
            for t, d, v, s in [("SJ", date(2026, 1, 10), "IV6901", "Sales"), ("PJ", date(2026, 1, 15), "RR6901", "Purchase"),
                               ("RV", date(2026, 1, 25), "RE6901", "Receipt"), ("JV", date(2026, 2, 5), "JV6902", "Cost of sales"),
                               ("SJ", date(2026, 2, 14), "IV6902", "Sales")]], codepage=0),
        _t("GLJNLIT", "VOUCHER:C12 ACCNUM:C15 DEPCOD:C4 JOBCOD:C6 DESCRP:C50 TRNTYP:C1 AMOUNT:N13.2",
           _lines("IV6901", ("1130", 10700, "", ""), ("4100", -10000, "01", ""), ("2120", -700, "", ""))
           + _lines("RR6901", ("1140", 5000, "", ""), ("1150", 350, "", ""), ("2110", -5350, "", ""))
           + _lines("RE6901", ("1120", 10700, "", ""), ("1130", -10700, "", ""))
           + _lines("JV6902", ("5100", 3000, "02", "J0001"), ("1140", -3000, "", ""))
           + _lines("IV6902", ("1130", 2140, "", ""), ("4100", -2000, "02", ""), ("2120", -140, "", "")),
           codepage=0),
        _t("GLBAL", GLBAL_FIELDS, []),
        _t("ARMAS", "CUSCOD:C10 PRENAM:C15 CUSNAM:C60 ADDR01:C50 ADDR02:C50 ADDR03:C30 TELNUM:C50 TAXID:C15 ORGNUM:N5 STATUS:C1", [
            {"CUSCOD": "C001", "PRENAM": "บริษัท", "CUSNAM": "ก้าวหน้าการพิมพ์", "ADDR01": "12 Rama IV Road",
             "ADDR02": "Bangkok", "ADDR03": "10500", "TELNUM": "02-111-2222", "TAXID": "0105560000011",
             "ORGNUM": Decimal(0), "STATUS": " "},
            {"CUSCOD": "C002", "PRENAM": "", "CUSNAM": "Bangkok Office Supply", "ADDR01": "", "ADDR02": "",
             "ADDR03": "", "TELNUM": "", "TAXID": "", "ORGNUM": Decimal(0), "STATUS": " "}]),
        _t("APMAS", "SUPCOD:C10 PRENAM:C15 SUPNAM:C60 ADDR01:C50 ADDR02:C50 ADDR03:C20 TELNUM:C50 TAXID:C15 ORGNUM:N5 STATUS:C1", [
            {"SUPCOD": "S001", "PRENAM": "", "SUPNAM": "Chiang Mai Paper Mill", "ADDR01": "", "ADDR02": "",
             "ADDR03": "", "TELNUM": "053-222-333", "TAXID": "0505550000022", "ORGNUM": Decimal(1), "STATUS": " "}]),
        _t("ARTRN", "RECTYP:C1 DOCNUM:C12 DOCDAT:D8 CUSCOD:C10 YOUREF:C30 DUEDAT:D8 TOTAL:B8.2 VATAMT:B8.2 NETAMT:B8.2 REMAMT:B8.2 DOCSTAT:C1", [
            {"RECTYP": "3", "DOCNUM": "IV6901", "DOCDAT": date(2026, 1, 10), "CUSCOD": "C001", "YOUREF": "PO-77",
             "DUEDAT": date(2026, 2, 9), "TOTAL": Decimal(10000), "VATAMT": Decimal(700), "NETAMT": Decimal(10700),
             "REMAMT": Decimal(0), "DOCSTAT": " "},
            {"RECTYP": "3", "DOCNUM": "IV6902", "DOCDAT": date(2026, 2, 14), "CUSCOD": "C002", "YOUREF": "",
             "DUEDAT": date(2026, 3, 16), "TOTAL": Decimal(2000), "VATAMT": Decimal(140), "NETAMT": Decimal(2140),
             "REMAMT": Decimal(2140), "DOCSTAT": " "}]),
        _t("APTRN", "RECTYP:C1 DOCNUM:C12 DOCDAT:D8 SUPCOD:C10 YOUREF:C30 DUEDAT:D8 TOTAL:B8.2 VATAMT:B8.2 NETAMT:B8.2 REMAMT:B8.2 DOCSTAT:C1", [
            {"RECTYP": "3", "DOCNUM": "RR6901", "DOCDAT": date(2026, 1, 15), "SUPCOD": "S001", "YOUREF": "INV-5501",
             "DUEDAT": None, "TOTAL": Decimal(5000), "VATAMT": Decimal(350), "NETAMT": Decimal(5350),
             "REMAMT": Decimal(5350), "DOCSTAT": " "}]),
        _t("ARRCPIT", "RCPNUM:C12 DOCNUM:C12 RECTYP:C1 RCVAMT:B8.2", [
            {"RCPNUM": "RE6901", "DOCNUM": "IV6901", "RECTYP": "3", "RCVAMT": Decimal(10700)}]),
        _t("APRCPIT", "RCPNUM:C12 DOCNUM:C12 RECTYP:C1 PAYAMT:B8.2", []),
        _t("STCRD", "STKCOD:C20 LOCCOD:C4 DOCNUM:C12 SEQNUM:C3 TRNQTY:B8.4 UNITPR:B8.4 DISCAMT:B8.2 TRNVAL:B8.2 STKDES:C50", [
            {"STKCOD": s, "LOCCOD": "MAIN", "DOCNUM": d, "SEQNUM": q, "TRNQTY": Decimal(n), "UNITPR": Decimal(p),
             "DISCAMT": Decimal(disc), "TRNVAL": Decimal(val), "STKDES": desc}
            for d, q, s, n, p, disc, val, desc in [
                ("IV6901", "1", "A4-80G", 100, 80, 0, 8000, "A4 paper 80 gsm"),
                ("IV6901", "2", "PEN-BL", 400, 5, 0, 2000, "Blue pen"),
                ("RR6901", "1", "A4-80G", 100, 50, 0, 5000, "A4 paper 80 gsm"),
                ("IV6902", "1", "PEN-BL", 500, 5, 500, 2000, "Blue pen")]]),
        _t("STMAS", "STKCOD:C20 STKDES:C50 SELLPR1:B8.4 STATUS:C1", [
            {"STKCOD": "A4-80G", "STKDES": "A4 paper 80 gsm", "SELLPR1": Decimal(80), "STATUS": " "},
            {"STKCOD": "PEN-BL", "STKDES": "Blue pen", "SELLPR1": Decimal(5), "STATUS": " "}]),
        _t("STLOC", "STKCOD:C20 LOCCOD:C4 LOCBAL:B8.4 LOCVAL:B8.2", [
            {"STKCOD": "A4-80G", "LOCCOD": "MAIN", "LOCBAL": Decimal(300), "LOCVAL": Decimal(15000)},
            {"STKCOD": "PEN-BL", "LOCCOD": "MAIN", "LOCBAL": Decimal(1200), "LOCVAL": Decimal(6000)},
            {"STKCOD": "PEN-BL", "LOCCOD": "WH2", "LOCBAL": Decimal(200), "LOCVAL": Decimal(1000)}]),
        _t("ISVAT", "VATTYP:C1 DOCDAT:D8 DOCNUM:C12 AMT01:B8.2 VAT01:B8.2 DOCSTAT:C1", [
            {"VATTYP": k, "DOCDAT": d, "DOCNUM": n, "AMT01": Decimal(a), "VAT01": Decimal(v), "DOCSTAT": " "}
            for k, d, n, a, v in [("1", date(2026, 1, 10), "IV6901", 10000, 700), ("2", date(2026, 1, 15), "RR6901", 5000, 350),
                                  ("1", date(2026, 2, 14), "IV6902", 2000, 140)]]),
        _t("BKMAS", "BNKACC:C2 BNKNAM:C50 ACCNUM:C15", [{"BNKACC": "01", "BNKNAM": "Bank current account", "ACCNUM": "1120"}]),
        _t("ISTAB", "TABTYP:C2 TYPCOD:C4 SHORTNAM:C15 TYPDES:C50", [
            {"TABTYP": "DP", "TYPCOD": "01", "SHORTNAM": "Retail", "TYPDES": "Retail"},
            {"TABTYP": "DP", "TYPCOD": "02", "SHORTNAM": "Wholesale", "TYPDES": "Wholesale"}]),
        # Not in the mapping: the fixed asset register.
        _t("FAMAS", "FACOD:C15 FADES:C50 ACQDAT:D8 COST:B8.2", [
            {"FACOD": "FA001", "FADES": "Delivery van", "ACQDAT": date(2024, 6, 1), "COST": Decimal(0)}]),
    ]
    out = {t.name: t for t in tables}
    close(out)
    return out


def close(tables: dict[str, Table]) -> None:
    """GLBAL summed from the journals: one row per account, department and job, the period of each
    voucher found from ISPRD; balances brought forward from BEGLY and LAST_YEAR."""
    dates = {j["VOUCHER"]: j["VOUDAT"] for j in tables["GLJNL"].records}
    periods = tables["ISPRD"].records[0]
    rows: dict[tuple[str, str, str], dict] = {}

    def row(acc: str, dep: str = "", job: str = "") -> dict:
        return rows.setdefault((acc, dep, job), {"ACCNUM": acc, "DEPCOD": dep, "JOBCOD": job})

    for acc, amount in BEGLY.items():
        row(acc)["BEGLY"] = amount
    for acc, amount in LAST_YEAR.items():
        row(acc)["DEBIT12LY" if amount > 0 else "CREDIT12LY"] = abs(amount)
    for ln in tables["GLJNLIT"].records:
        day = dates[ln["VOUCHER"]]
        [n] = [n for n in range(1, 13) if periods[f"BEG{n}"] <= day <= periods[f"END{n}"]]
        side = f"{'DEBIT' if ln['TRNTYP'] == 'D' else 'CREDIT'}{n}"
        r = row(ln["ACCNUM"], ln["DEPCOD"], ln["JOBCOD"])
        r[side] = r.get(side, Decimal(0)) + ln["AMOUNT"]
    tables["GLBAL"].records = list(rows.values())


# ── The two artifacts ─────────────────────────────────────────────────────────

def members(tables: dict[str, Table] | None = None) -> dict[str, bytes]:
    tables = company() if tables is None else tables
    return {**{f"{t.name}.DBF": dbf(t) for t in tables.values()}, **EXTRAS}


def entry(name: str, data: bytes, *, method: bytes | None = None, size: int | None = None) -> bytes:
    method = method or (b"N" if name in STORED else b"Y")
    payload = data + b"\0\0" if method == b"N" else compress(data)
    stored = len(data) if method == b"N" else len(payload) - 2
    head = bytearray(ENTRY_HEAD)
    head[0:50] = name.encode("ascii").ljust(50, b"\0")
    head[0x32:0x36] = STAMP
    struct.pack_into("<I", head, 0x3C, MODE)
    struct.pack_into("<I", head, 0x46, len(data) if size is None else size)
    struct.pack_into("<I", head, 0x4E, MTIME)
    struct.pack_into("<I", head, 0x56, stored)
    head[0x5A:0x5B] = method
    return bytes(head) + payload


def backup(tables: dict[str, Table] | None = None, *, files: dict[str, bytes | None] | None = None) -> bytes:
    """The `.5` Express writes: every member of `members(tables)`, with `files` adding, replacing
    or (None) leaving out members."""
    found = {**members(tables), **(files or {})}
    head = bytearray(FIRST_ENTRY)
    head[0:4] = b"111\0"
    struct.pack_into(">HHH", head, 4, 3, 1, FIRST_ENTRY)
    head[0x0E:0x12] = STAMP
    head[0x12:FIRST_ENTRY] = COMPANY_THAI.encode("cp874")[:FIRST_ENTRY - 0x12].ljust(FIRST_ENTRY - 0x12, b"\0")
    return bytes(head) + b"".join(entry(n, d) for n, d in found.items() if d is not None)


def entries(data: bytes) -> list[tuple[int, str]]:
    """(offset, name) of each entry of a backup, walked by the layout above."""
    out, at = [], FIRST_ENTRY
    while at < len(data):
        out.append((at, data[at:at + 50].split(b"\0")[0].decode("ascii")))
        at += ENTRY_HEAD + 2 + struct.unpack_from("<I", data, at + 0x56)[0]
    return out


def set_entry(data: bytes, name: str, offset: int, value: bytes) -> bytes:
    """`data` with bytes of one entry's header replaced."""
    [at] = [a for a, n in entries(data) if n == name]
    return data[:at + offset] + value + data[at + offset + len(value):]


def folder_zip(tables: dict[str, Table] | None = None, *, files: dict[str, bytes | None] | None = None,
               lower: tuple[str, ...] = ("GLBAL.DBF",)) -> bytes:
    """A zip of the company folder: the loose tables under one folder, each with its .CDX index,
    some names in lower case as Windows keeps them."""
    found = {**{n: d for n, d in members(tables).items() if n.endswith(".DBF")}, **(files or {})}
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in found.items():
            if data is None:
                continue
            z.writestr(FOLDER + (name.lower() if name in lower else name), data)
            if name.endswith(".DBF"):
                z.writestr(FOLDER + name[:-4] + ".CDX", bytes(range(256)) * 2)
    return buf.getvalue()
