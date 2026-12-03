# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Express tables: Visual FoxPro (0x30) and dBASE III (0x03) DBF files with fields of type C, N, D,
L and B, text in the Thai code page cp874. Dates are YYYYMMDD text, years in the Buddhist era
above 2400."""

from __future__ import annotations

import math
import struct
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import NamedTuple

from celerp.importers.adapters.base import ScanError
from celerp.importers.adapters.exports.files import money
from celerp.importers.tabular import Holding
from ui.i18n import t

VERSIONS = (0x30, 0x03)
HEAD, FIELD = 32, 32
END_OF_FIELDS = 0x0D
TYPES = "CNDLB"
CODEPAGE = "cp874"
CODEPAGE_MARK = 0x7C  # Windows-874, as the header names it
BUDDHIST_ERA = 543
LIVE, DELETED = 0x20, 0x2A
TRUE, FALSE, UNSET = b"TtYy", b"FfNn", b"? "


def _fields(data: bytes, table: str, header_len: int, record_len: int) -> list[tuple[str, str, int, int]]:
    """(name, type, offset in the record, length) of each field the header lists."""
    fields, offset, at = [], 1, HEAD
    while at < header_len and data[at] != END_OF_FIELDS:
        if at + FIELD > header_len:
            raise ScanError(t("migration.err_express_dbf_length", table=table))
        raw = data[at:at + FIELD]
        name = raw[:11].split(b"\0")[0].decode("ascii", "replace")
        kind = chr(raw[11])
        if kind not in TYPES:
            raise ScanError(t("migration.err_express_dbf_type", table=table, field=name, type=kind))
        fields.append((name, kind, offset, raw[16]))
        offset += raw[16]
        at += FIELD
    if at >= header_len or offset != record_len:
        raise ScanError(t("migration.err_express_dbf_length", table=table))
    return fields


def _date(raw: bytes) -> date | None:
    """None for an empty date; raises ValueError for one that is not a day."""
    if raw.strip(b" 0") == b"":
        return None
    if not raw.isdigit():
        raise ValueError(raw)
    year = int(raw[:4])
    return date(year - BUDDHIST_ERA if year > 2400 else year, int(raw[4:6]), int(raw[6:8]))


def _value(kind: str, raw: bytes, where: str):
    if kind == "C":
        return raw.decode(CODEPAGE).rstrip(" ")
    if kind == "N":
        text = raw.decode("ascii").strip()
        return money(text, where) if text else None
    if kind == "D":
        return _date(raw)
    if kind == "L":
        if raw in UNSET:
            return None
        if raw not in TRUE + FALSE:
            raise ValueError(raw)
        return raw in TRUE
    number = struct.unpack("<d", raw)[0]
    if not math.isfinite(number):
        raise ValueError(raw)
    return _double(number, where)


def _double(number: float, where: str) -> Decimal:
    """A double as money, from its shortest decimal text written as places: 1e-13 left over from
    a float sum is 0.0000000000001 (then read at money's noise places), never an exponent."""
    return money(format(Decimal(repr(number)), "f"), where)


def read(data: bytes, table: str, holding: Holding) -> list[dict]:
    """The live records of the DBF `data`, each a dict of field name to value: C a string, N a
    Decimal (None when blank), D a date (None when blank or all zero), L True, False or None, B a
    Decimal read from the double's shortest decimal text. Refuses a file whose size its header
    does not account for, a field of another type, and names the record (counted from 1 in the
    file) and field of a value that cannot be read. Each record read is charged to `holding`."""
    if len(data) < HEAD or data[0] not in VERSIONS:
        raise ScanError(t("migration.err_express_dbf_length", table=table))
    count, header_len, record_len = struct.unpack_from("<IHH", data, 4)
    if header_len + count * record_len + 1 != len(data):
        raise ScanError(t("migration.err_express_dbf_length", table=table))
    fields = _fields(data, table, header_len, record_len)
    rows = []
    for n in range(count):
        record = data[header_len + n * record_len:header_len + (n + 1) * record_len]
        if record[0] == DELETED:
            continue
        if record[0] != LIVE:
            raise ScanError(t("migration.err_express_dbf_length", table=table))
        row = {}
        for name, kind, offset, length in fields:
            raw = record[offset:offset + length]
            try:
                row[name] = _value(kind, raw, f"{table} {n + 1} {name}")
            except ValueError as exc:
                key = "migration.err_express_dbf_date" if kind == "D" else "migration.err_express_dbf_text"
                raise ScanError(t(key, table=table, record=n + 1, field=name)) from exc
        holding.charge(row)
        rows.append(row)
    return rows


class Field(NamedTuple):
    """One field of a table as written: DBF type (one of TYPES), width in bytes, decimals."""
    name: str
    type: str
    width: int
    decimals: int = 0


FIRST_YEAR, LAST_YEAR = 1900, 2399
BACKLINK = 263  # the bytes after a Visual FoxPro header that name its database container
END_OF_FILE = b"\x1a"


def encode(f: Field, value) -> bytes:
    """`value` as the bytes of field `f`. Raises ValueError saying why for a value the field
    cannot hold as it is: text outside cp874 or longer than the width, an amount wider than the
    width or with more decimals than the field (never rounded), a date outside 1900-2399, a
    logical that is not a boolean, a double that is not finite or not exact at the decimals."""
    if f.type == "C":
        try:
            raw = (value or "").encode(CODEPAGE)
        except UnicodeEncodeError as exc:
            raise ValueError("has a character outside cp874") from exc
        if len(raw) > f.width:
            raise ValueError(f"is too long for {f.width} characters")
        return raw.ljust(f.width, b" ")
    if f.type == "L":
        if value is None:
            return b"?"
        if value is not True and value is not False:
            raise ValueError("is not a boolean")
        return b"T" if value else b"F"
    if f.type == "D":
        if value is None:
            return b" " * f.width
        if not FIRST_YEAR <= value.year <= LAST_YEAR:
            raise ValueError(f"is a date outside {FIRST_YEAR}-{LAST_YEAR}")
        return f"{value.year + BUDDHIST_ERA:04d}{value.month:02d}{value.day:02d}".encode("ascii")
    if f.type == "N" and value is None:
        return b" " * f.width
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ValueError("is not a finite number")
    step = Decimal(1).scaleb(-f.decimals)
    try:
        exact = value.quantize(step) == value
    except InvalidOperation as exc:  # more digits than any field holds
        raise ValueError(f"is too wide for {f.width} digits") from exc
    if not exact:
        raise ValueError(f"has more than {f.decimals} decimals")
    if f.type == "B":
        number = float(value)
        try:
            back = _double(number, f.name)
        except ScanError:  # past the digits money reads
            back = None
        if back != value:
            raise ValueError("has more digits than a double holds")
        return struct.pack("<d", number)
    text = format(value.quantize(step), "f").encode("ascii")
    if len(text) > f.width:
        raise ValueError(f"is too wide for {f.width} digits")
    return text.rjust(f.width, b" ")


def write(path, fields: list[Field], rows: list[dict], *, updated: date) -> None:
    """Write `rows` (dicts of field name to value) to `path` as a Visual FoxPro table in cp874
    that `read` reads back to the same values. Raises ValueError naming the record (from 1) and
    field of a value `encode` refuses, before anything is written."""
    for f in fields:
        if f.type not in TYPES or not 0 < len(f.name.encode("ascii")) <= 10:
            raise ValueError(f"field {f.name!r} of type {f.type!r} cannot be written")
    records = []
    for n, row in enumerate(rows, 1):
        parts = [b" "]
        for f in fields:
            try:
                parts.append(encode(f, row.get(f.name)))
            except ValueError as exc:
                raise ValueError(f"record {n} field {f.name}: {exc}") from exc
        records.append(b"".join(parts))
    descriptors, offset = [], 1
    for f in fields:
        descriptors.append(struct.pack("<11sc I BB 14x", f.name.encode("ascii"), f.type.encode("ascii"),
                                       offset, f.width, f.decimals))
        offset += f.width
    header_len = HEAD + FIELD * len(fields) + 1 + BACKLINK
    head = struct.pack("<B3B I HH 16x B B 2x", VERSIONS[0], updated.year - 1900, updated.month, updated.day,
                       len(records), header_len, offset, 0, CODEPAGE_MARK)
    with open(path, "wb") as out:
        out.write(head + b"".join(descriptors) + bytes([END_OF_FIELDS]) + b"\0" * BACKLINK)
        out.writelines(records)
        out.write(END_OF_FILE)
