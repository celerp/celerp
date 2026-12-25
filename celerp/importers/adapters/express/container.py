# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""The Express backup (.5): a header, then one entry per file of the company folder, back to back
to the end of the file. The header starts "111\\0", then three big-endian u16 (3, 1, the offset of
the first entry), a backup stamp at 0x0E and the company name from 0x12. Each entry is a 355-byte
header and `stored + 2` bytes of payload; the header holds the file name (ASCII, 50 bytes), its
size unpacked at +0x46, the stored size at +0x56 and the method at +0x5A: "Y" a whole compress
stream, "N" the file as it is."""

from __future__ import annotations

import struct

from celerp.importers.adapters.base import ScanError
from celerp.importers.adapters.express import lzw
from celerp.importers.tabular import Holding, MemberTooLarge, Unpacking
from ui.i18n import t

MAGIC = b"111\0"
HEAD = 0x12
ENTRY_HEAD = 355
NAME_BYTES = 50
SIZE_AT, STORED_AT, METHOD_AT = 0x46, 0x56, 0x5A
PACKED, STORED = b"Y", b"N"


def _name(raw: bytes) -> str:
    return raw[:NAME_BYTES].split(b"\0")[0].decode("ascii", "replace")


def walk(data: bytes, holding: Holding) -> dict[str, bytes]:
    """Every file of the backup `data`, by name in file order, each unpacked to its declared size.
    Refuses a file that is not a backup; names the entry that runs past the end of the file, has an
    unknown method, a name met before (letter case aside, as DOS reads names) or a stream that cannot
    be unpacked to its size; and refuses as too large a size past what one upload may unpack to."""
    if len(data) < HEAD or data[:4] != MAGIC:
        raise ScanError(t("migration.err_express_not_backup"))
    at = struct.unpack_from(">H", data, 8)[0]
    if not HEAD <= at <= len(data):
        raise ScanError(t("migration.err_express_not_backup"))
    files: dict[str, bytes] = {}
    seen: set[str] = set()
    unpacking = Unpacking(holding)
    while at < len(data):
        name = _name(data[at:])
        if at + ENTRY_HEAD > len(data):
            raise ScanError(t("migration.err_express_entry", name=name))
        size, stored = (struct.unpack_from("<I", data, at + off)[0] for off in (SIZE_AT, STORED_AT))
        method = data[at + METHOD_AT:at + METHOD_AT + 1]
        start = at + ENTRY_HEAD
        at = start + stored + 2
        try:
            unpacking.admit(name, size, stored + 2)
        except MemberTooLarge:
            raise ScanError(t("migration.err_file_too_large")) from None
        if at > len(data) or name.upper() in seen:
            raise ScanError(t("migration.err_express_entry", name=name))
        seen.add(name.upper())
        if method == STORED:
            if size != stored:
                raise ScanError(t("migration.err_express_entry", name=name))
            files[name] = data[start:start + stored]
        elif method == PACKED:
            try:
                files[name] = lzw.decode(data[start:at], size)
            except ValueError as exc:
                raise ScanError(t("migration.err_express_entry", name=name)) from exc
        else:
            raise ScanError(t("migration.err_express_method", name=name,
                              method=method.decode("latin-1")))
    return files


VERSION = (3, 1)
FIRST_ENTRY = 0x53
STAMP_AT, ENTRY_STAMP_AT, MODE_AT, MTIME_AT = 0x0E, 0x32, 0x3C, 0x4E
FILE_MODE = 0o100666
CODEPAGE = "cp874"


def write(path, company: str, files: dict[str, bytes], *, stamp: int) -> None:
    """Write `files` (name to content, in order) to `path` as a backup `walk` reads back, with
    the company name (cp874, cut to the bytes the header holds) and `stamp` (Unix seconds) as the
    time of the backup and of each file. Each file is packed by `lzw.encode`, or kept as it is
    when packing does not make it smaller. Raises ValueError for a name that is not ASCII or
    longer than 49 bytes, or a company name outside cp874."""
    head = bytearray(FIRST_ENTRY)
    head[:4] = MAGIC
    struct.pack_into(">HHH", head, 4, *VERSION, FIRST_ENTRY)
    struct.pack_into("<I", head, STAMP_AT, stamp)
    name = company.encode(CODEPAGE)[:FIRST_ENTRY - HEAD - 1]
    head[HEAD:HEAD + len(name)] = name
    entries = [bytes(head)]
    for member, data in files.items():
        raw = member.encode("ascii")
        if not 0 < len(raw) < NAME_BYTES:
            raise ValueError(f"file name {member!r} cannot be written")
        packed = lzw.encode(data)
        method, payload = (PACKED, packed) if len(packed) < len(data) else (STORED, data + b"\0\0")
        entry = bytearray(ENTRY_HEAD)
        entry[:len(raw)] = raw
        struct.pack_into("<I", entry, ENTRY_STAMP_AT, stamp)
        struct.pack_into("<I", entry, MODE_AT, FILE_MODE)
        struct.pack_into("<I", entry, SIZE_AT, len(data))
        struct.pack_into("<I", entry, MTIME_AT, stamp)
        struct.pack_into("<I", entry, STORED_AT, len(payload) - 2)
        entry[METHOD_AT:METHOD_AT + 1] = method
        entries += [bytes(entry), payload]
    with open(path, "wb") as out:
        out.writelines(entries)
