# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""The DDF dictionary of a Sage 50 backup and the typed values of a table's records.

FILE.DDF names each table and the file that holds it; FIELD.DDF lists each table's fields with
their type, offset, size and decimals. Both are Btrieve files of their own with fixed layouts.
A field type the reader does not know is left unread and reported, so the caller can list it;
a value that cannot be what its type says (an impossible date, a BCD nibble that is no digit or
sign, text with a byte Windows-1252 does not define) refuses the table, naming the record and
field.

Field types: 0 string (space padded) and 11 zstring (NUL padded), both Windows-1252; 1 signed
and 15 autoincrement integer; 14 unsigned, 7 logical and 20 integer, read unsigned; 3 date (day
u8, month u8, year u16; all zero: no date); 5 packed BCD (two digits a byte, the last nibble the
sign: 0xD or 0xB negative, 0xC or 0xF positive; decimals from Xe$Dec); 2 IEEE float.
"""

from __future__ import annotations

import struct
import sys
from dataclasses import dataclass, field, fields
from datetime import date
from decimal import Decimal

from celerp.importers.adapters.base import ScanError
from celerp.importers.adapters.sage50 import btrieve
from celerp.importers.tabular import Holding
from celerp.services.money import to_decimal
from ui.i18n import t

FILE_DDF, FIELD_DDF = "FILE.DDF", "FIELD.DDF"
STRING, INTEGER, FLOAT, DATE, BCD, LOGICAL, ZSTRING, UNSIGNED, AUTOINC, INT20 = 0, 1, 2, 3, 5, 7, 11, 14, 15, 20
TEXT = (STRING, ZSTRING)
SIGNED = (INTEGER, AUTOINC)
WHOLE = (UNSIGNED, LOGICAL, INT20)
NEGATIVE, POSITIVE = (0xD, 0xB), (0xC, 0xF)
FLOAT_SIZES = {4: "<f", 8: "<d"}
INTEGER_SIZES = (1, 2, 4, 8)
# FILE.DDF: Xf$Id u16, Xf$Name char 20, Xf$Loc char 64, Xf$Flags u8, 10 reserved
FILE_RECORD = struct.Struct("<H20s64sB10x")
# FIELD.DDF: Xe$Id u16, Xe$File u16, Xe$Name char 20, Xe$DataType u8, Xe$Offset u16, Xe$Size u16,
# Xe$Dec u8, Xe$Flags u16
FIELD_RECORD = struct.Struct("<HH20sBHHBH")


@dataclass(frozen=True, slots=True)
class Field:
    name: str
    type: int
    offset: int
    size: int
    dec: int

    @property
    def known(self) -> bool:
        return (self.type in TEXT or (self.type in SIGNED + WHOLE and self.size in INTEGER_SIZES)
                or (self.type == DATE and self.size == 4) or self.type == BCD
                or (self.type == FLOAT and self.size in FLOAT_SIZES))


@dataclass(slots=True)
class Table:
    name: str
    location: str                                      # the member holding it, as FILE.DDF names it
    fields: list[Field] = field(default_factory=list)  # by offset

    @property
    def unknown(self) -> list[Field]:
        return [f for f in self.fields if not f.known]


def _name(raw: bytes) -> str:
    return raw.decode("cp1252", errors="replace").rstrip(" \0")


def _keep(holding: Holding, into: list | dict, item: Field | Table, key: int | None = None) -> None:
    """Puts `item` into `into` (appended to a list, or under `key` in a dict) and charges the item,
    its attributes and what `into` grew by to take it. The item holds its attributes in slots, so
    what it is charged depends on it alone, never on the reads before it."""
    before = sys.getsizeof(into)
    if key is None:
        into.append(item)
    else:
        into[key] = item
    sizes = (sys.getsizeof(getattr(item, f.name)) for f in fields(item))
    holding.hold(sys.getsizeof(item) + sum(sizes) + sys.getsizeof(into) - before)


def read_dictionary(file_ddf: bytes, field_ddf: bytes, holding: Holding) -> dict[str, Table]:
    """Table name -> its file and fields, from the two dictionary files, their records charged to
    `holding`, and each table and field charged as it is kept."""
    files: dict[int, Table] = {}
    for raw in btrieve.records(file_ddf, FILE_DDF, holding):
        if len(raw) < FILE_RECORD.size:
            raise ScanError(t("migration.err_ptb_page", table=FILE_DDF, page=0))
        ident, name, location, _ = FILE_RECORD.unpack_from(raw)
        _keep(holding, files, Table(_name(name), _name(location).replace("\\", "/").split("/")[-1]), ident)
    for raw in btrieve.records(field_ddf, FIELD_DDF, holding):
        if len(raw) < FIELD_RECORD.size:
            raise ScanError(t("migration.err_ptb_page", table=FIELD_DDF, page=0))
        _, owner, name, kind, offset, size, dec, _ = FIELD_RECORD.unpack_from(raw)
        if owner in files:
            _keep(holding, files[owner].fields, Field(_name(name), kind, offset, size, dec))
    for table in files.values():
        table.fields.sort(key=lambda f: f.offset)
    tables = {table.name: table for table in files.values()}
    holding.hold(sys.getsizeof(tables))
    return tables


def _bcd(raw: bytes, dec: int) -> Decimal | None:
    nibbles = [n for b in raw for n in (b >> 4, b & 0xF)]
    digits, sign = nibbles[:-1], nibbles[-1]
    if any(d > 9 for d in digits) or sign not in NEGATIVE + POSITIVE:
        return None
    return to_decimal(f"{'-' if sign in NEGATIVE else ''}{''.join(map(str, digits))}E-{dec}")


def record_values(table: Table, raw: bytes, number: int) -> dict[str, object]:
    """One record's known fields by name; `number` (1-based) names it in a refusal."""
    out: dict[str, object] = {}
    for f in table.fields:
        if not f.known:
            continue
        if f.offset + f.size > len(raw):
            raise ScanError(t("migration.err_ptb_page", table=table.name, page=0))
        part = raw[f.offset:f.offset + f.size]
        if f.type in TEXT:
            if f.type == ZSTRING:
                part = part.split(b"\0", 1)[0]
            try:
                out[f.name] = part.decode("cp1252").rstrip(" \0")
            except UnicodeDecodeError:
                raise ScanError(t("migration.err_ptb_text", table=table.name, record=number, field=f.name)) from None
        elif f.type in SIGNED:
            out[f.name] = int.from_bytes(part, "little", signed=True)
        elif f.type in WHOLE:
            out[f.name] = int.from_bytes(part, "little")
        elif f.type == DATE:
            out[f.name] = _date(part, table.name, number, f.name)
        elif f.type == BCD:
            value = _bcd(part, f.dec)
            if value is None:
                raise ScanError(t("migration.err_ptb_bcd", table=table.name, record=number, field=f.name))
            out[f.name] = value
        else:
            out[f.name] = struct.unpack(FLOAT_SIZES[f.size], part)[0]
    return out


def _date(part: bytes, table: str, number: int, name: str) -> date | None:
    if not any(part):
        return None
    day, month, year = part[0], part[1], struct.unpack_from("<H", part, 2)[0]
    try:
        return date(year, month, day)
    except ValueError:
        raise ScanError(t("migration.err_ptb_date", table=table, record=number, field=name)) from None
