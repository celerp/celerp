# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""A QuickBooks Desktop backup (.QBB): a Microsoft compound file (OLE2) whose stream
file_COMPANY_FILE is the company file packed whole by zlib, and whose stream Compression_Header
names the packing ("Compression_Format=Deflate_ZLIB;"). The other streams (print settings, letter
templates, spell checker) are not books.

A compound file is cut into sectors of 512 or 4096 bytes after a 512-byte header. The header
lists the sectors of the allocation table (the first 109 in itself, the rest in a chain of DIFAT
sectors); the table gives each sector's next sector, so every stream is a chain. Streams shorter
than the header's cutoff live in the mini stream, cut into 64-byte sectors chained by the mini
table. Every sector number, chain and size is checked against the file, so a damaged or made-up
file is refused and never read past its end or walked in a loop."""

from __future__ import annotations

import struct
import zlib
from pathlib import Path

from celerp.importers.adapters.base import ScanError
from celerp.importers.tabular import MAX_RATIO, MAX_UNPACKED
from ui.i18n import t

SIGNATURE = bytes.fromhex("d0cf11e0a1b11ae1")
COMPANY, HEADER = "file_COMPANY_FILE", "Compression_Header"
ZLIB = b"Compression_Format=Deflate_ZLIB;"
HEAD = 512
MARKER = 0xFFFFFFFA  # sector numbers from here up mark a chain's end or a sector not in a stream
ENTRY, STREAM, ROOT = 128, 2, 5
CHUNK = 1 << 20


def _damaged() -> ScanError:
    return ScanError(t("migration.err_qbb_damaged"))


def _u32s(raw: bytes) -> tuple[int, ...]:
    return struct.unpack(f"<{len(raw) // 4}I", raw)


class _Compound:
    """The streams of one compound file, by name."""

    def __init__(self, data: bytes) -> None:
        if len(data) < HEAD or data[:8] != SIGNATURE:
            raise ScanError(t("migration.err_qbb_not_backup"))
        shift, mini_shift = struct.unpack_from("<HH", data, 0x1E)
        nfat, dir0, cutoff, mini0, nmini, difat, ndifat = struct.unpack_from("<I I 4x I I I I I", data, 0x2C)
        if shift not in (9, 12) or mini_shift != 6:
            raise _damaged()
        self._data, self._size, self._cutoff = data, 1 << shift, cutoff
        self._count = len(data) // self._size - 1
        per = self._size // 4
        if nfat > self._count or ndifat > self._count:
            raise _damaged()
        where = list(_u32s(data[0x4C:HEAD]))
        for _ in range(ndifat):
            entries = _u32s(self._sector(difat))
            where += entries[:-1]
            difat = entries[-1]
        if len(where) < nfat:
            raise _damaged()
        self._fat = [n for s in where[:nfat] for n in _u32s(self._sector(s))]
        self._entries = self._directory(self._stream_of(dir0, self._fat, self._sector))
        root = self._entries.get(None)
        self._mini = self._stream_of(root[0], self._fat, self._sector, root[1]) if root else b""
        self._minifat = _u32s(self._stream_of(mini0, self._fat, self._sector)) if nmini else ()
        if len(self._minifat) < nmini * per:
            raise _damaged()

    def _sector(self, n: int) -> bytes:
        if n >= self._count:
            raise _damaged()
        return self._data[(n + 1) * self._size:(n + 2) * self._size]

    def _mini_sector(self, n: int) -> bytes:
        if (n + 1) * 64 > len(self._mini):
            raise _damaged()
        return self._mini[n * 64:(n + 1) * 64]

    def _stream_of(self, start: int, table, sector, size: int | None = None) -> bytes:
        """The chain from `start` through `table`, cut to `size` when given. A chain that loops,
        leaves the table or is shorter than `size` is damage."""
        parts, n = [], start
        while n < MARKER:
            if n >= len(table) or len(parts) >= len(table):
                raise _damaged()
            parts.append(sector(n))
            n = table[n]
        out = b"".join(parts)
        if size is None:
            return out
        if size > len(out):
            raise _damaged()
        return out[:size]

    def _directory(self, raw: bytes) -> dict[str | None, tuple[int, int]]:
        """Each stream's first sector and size by name; the root entry (the mini stream) under None."""
        out: dict[str | None, tuple[int, int]] = {}
        for at in range(0, len(raw) - ENTRY + 1, ENTRY):
            length, kind = struct.unpack_from("<HB", raw, at + 64)
            start, size = struct.unpack_from("<IQ", raw, at + 116)
            if self._size == 512:
                size &= 0xFFFFFFFF  # version 3 files leave the high half undefined
            if kind == ROOT and None not in out:
                out[None] = (start, size)
            elif kind == STREAM and 2 <= length <= 64 and not length % 2:
                out.setdefault(raw[at:at + length - 2].decode("utf-16-le", "replace"), (start, size))
        return out

    def read(self, name: str) -> bytes:
        if name not in self._entries:
            raise _damaged()
        start, size = self._entries[name]
        if size > len(self._data):
            raise _damaged()
        if size < self._cutoff:
            return self._stream_of(start, self._minifat, self._mini_sector, size)
        return self._stream_of(start, self._fat, self._sector, size)


def unpack(backup: Path, out: Path) -> None:
    """Write the company file inside the QuickBooks backup `backup` to `out`. Refuses a file that
    is not a compound file, a damaged one, one packed other than by zlib (with how to get a file
    Celerp reads), and, naming the limit, a company file that unpacks past MAX_RATIO times its
    packed size or past MAX_UNPACKED."""
    box = _Compound(backup.read_bytes())
    if ZLIB not in box.read(HEADER):
        raise ScanError(t("migration.qbd_restore_backup"))
    packed = box.read(COMPANY)
    inflate, limit, written = zlib.decompressobj(), min(MAX_RATIO * len(packed), MAX_UNPACKED), 0
    try:
        with out.open("wb") as f:
            pending = packed
            while not inflate.eof:
                chunk = inflate.decompress(pending, CHUNK)
                if not chunk and not pending:
                    break
                pending = inflate.unconsumed_tail
                written += len(chunk)
                if written > limit:
                    raise ScanError(t("migration.err_ptb_member_too_large", name=out.name, limit=limit))
                f.write(chunk)
    except zlib.error:
        raise _damaged() from None
    if not inflate.eof or inflate.unused_data or not written:
        raise _damaged()
