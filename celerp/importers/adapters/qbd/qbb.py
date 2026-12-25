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
table. Every sector number, chain and size is checked against the file, and every sector is read
at most once, so a damaged or made-up file is refused, never read past its end or walked in a
loop. What the read keeps beside the file (its tables, which part holds each sector, the
directory's bytes, the mini stream) is charged to the read's one Holding before it is kept, and of
the directory only the entries the reader takes are decoded and kept, so a file
whose tables claim a mini stream as large as itself is refused at the budget, not held twice."""

from __future__ import annotations

import struct
import sys
import zlib
from array import array
from collections.abc import Iterator
from pathlib import Path

from celerp.importers.adapters.base import ScanError
from celerp.importers.tabular import MAX_UNPACKED, Holding, member_limit
from ui.i18n import t

SIGNATURE = bytes.fromhex("d0cf11e0a1b11ae1")
COMPANY, HEADER = "file_COMPANY_FILE", "Compression_Header"
# The only streams the reader takes, by their name as the directory stores it (UTF-16-LE).
_NEEDED = {name.encode("utf-16-le"): name for name in (COMPANY, HEADER)}
ZLIB = b"Compression_Format=Deflate_ZLIB;"
HEAD = 512
MARKER = 0xFFFFFFFA  # sector numbers from here up mark a chain's end or a sector not in a stream
ENTRY, STREAM, ROOT = 128, 2, 5
CHUNK = 1 << 20


def _damaged() -> ScanError:
    return ScanError(t("migration.err_qbb_damaged"))


def _u32s(raw: bytes) -> array:
    """Little-endian 32-bit numbers, four bytes each in memory."""
    out = array("I", raw[:len(raw) // 4 * 4])
    if sys.byteorder == "big":
        out.byteswap()
    return out


class _Compound:
    """The streams of one compound file, by name. Every physical sector serves at most one part of
    the file (a DIFAT or allocation-table sector, the directory, the mini stream, the mini table or
    one stream) and is read once, so what is held beside the file never exceeds the file's own
    size, whatever its tables claim; a sector claimed twice is damage. Everything kept is charged
    to `holding` first."""

    def __init__(self, data: bytes, holding: Holding) -> None:
        if len(data) < HEAD or data[:8] != SIGNATURE:
            raise ScanError(t("migration.err_qbb_not_backup"))
        shift, mini_shift = struct.unpack_from("<HH", data, 0x1E)
        nfat, dir0, cutoff, mini0, nmini, difat, ndifat = struct.unpack_from("<I I 4x I I I I I", data, 0x2C)
        if shift not in (9, 12) or mini_shift != 6:
            raise _damaged()
        self._data, self._size, self._cutoff, self._holding = data, 1 << shift, cutoff, holding
        self._count = len(data) // self._size - 1
        if nfat > self._count or ndifat > self._count:
            raise _damaged()
        holding.hold(4 * self._count)
        self._owner = array("I", bytes(4 * self._count))  # 0: unclaimed, else the part that holds it
        self._parts: dict[str, int] = {}
        where = _u32s(data[0x4C:HEAD])
        for _ in range(ndifat):
            where.extend(self._numbers(self._claim(difat, "difat")))
            difat = where.pop()
        if len(where) < nfat:
            raise _damaged()
        self._fat = array("I")
        for s in where[:nfat]:
            self._fat.extend(self._numbers(self._claim(s, "fat")))
        del self._fat[self._count:]  # entries past the file's last sector name nothing it holds
        self._entries = self._directory(self._chain("directory", dir0))
        root = self._entries.get(None)
        self._mini = self._chain("mini", *root) if root else b""
        holding.hold(4 * (len(self._mini) // 64))
        self._mini_owner = array("I", bytes(4 * (len(self._mini) // 64)))
        minifat = self._chain("minifat", mini0) if nmini else b""
        if len(minifat) < nmini * self._size:
            raise _damaged()
        self._minifat = self._numbers(minifat[:4 * len(self._mini_owner)])

    def _numbers(self, raw: bytes) -> array:
        """_u32s of `raw`, charged before it is kept."""
        self._holding.hold(len(raw))
        return _u32s(raw)

    def _whole(self, pieces: Iterator[bytes]) -> bytearray:
        """`pieces` joined, each charged before it is kept, and what the join reserves beyond them
        (a bytearray grows ahead of its length) charged as it is reserved."""
        out = bytearray()
        reserved = sys.getsizeof(out)
        for piece in pieces:
            self._holding.hold(len(piece))
            out += piece
            grown = sys.getsizeof(out) - reserved - len(piece)
            if grown > 0:
                self._holding.hold(grown)
            reserved += len(piece) + max(grown, 0)
        return out

    def _claim(self, n: int, part: str, owner: array | None = None, read=None) -> bytes:
        """Sector `n` read for `part`; a sector outside the file or already claimed is damage."""
        owner = self._owner if owner is None else owner
        if n >= len(owner) or owner[n]:
            raise _damaged()
        owner[n] = self._parts.setdefault(part, len(self._parts) + 1)
        return (read or self._sector)(n)

    def _sector(self, n: int) -> bytes:
        return self._data[(n + 1) * self._size:(n + 2) * self._size]

    def _mini_sector(self, n: int) -> bytes:
        return self._mini[n * 64:(n + 1) * 64]

    def _pieces(self, part: str, start: int, size: int | None = None, mini: bool = False) -> Iterator[bytes]:
        """The sectors of `part`'s chain from `start`, in order, the last cut to `size` when given,
        each claimed as it is reached. A chain that leaves its table, meets a sector already read,
        or is shorter than `size` is damage."""
        table, owner, read = ((self._minifat, self._mini_owner, self._mini_sector) if mini
                              else (self._fat, self._owner, self._sector))
        n, length = start, 0
        while n < MARKER and (size is None or length < size):
            if n >= len(table):
                raise _damaged()
            piece = self._claim(n, part, owner, read)
            if size is not None and length + len(piece) > size:
                piece = piece[:size - length]
            length += len(piece)
            yield piece
            n = table[n]
        if size is not None and size > length:
            raise _damaged()

    def _chain(self, part: str, start: int, size: int | None = None, mini: bool = False) -> bytearray:
        """The chain of `part` from `start` (_pieces), whole."""
        return self._whole(self._pieces(part, start, size, mini))

    def _directory(self, raw: bytes) -> dict[str | None, tuple[int, int]]:
        """The first sector and size of each stream the reader takes (_NEEDED) by name, and of the
        root entry (the mini stream) under None. No other entry is kept, so what the directory
        decodes to stays a few entries however many it lists; its bytes were charged as read."""
        out: dict[str | None, tuple[int, int]] = {}
        for at in range(0, len(raw) - ENTRY + 1, ENTRY):
            length, kind = struct.unpack_from("<HB", raw, at + 64)
            start, size = struct.unpack_from("<IQ", raw, at + 116)
            if self._size == 512:
                size &= 0xFFFFFFFF  # version 3 files leave the high half undefined
            if kind == ROOT and None not in out:
                out[None] = (start, size)
            elif kind == STREAM and (name := _NEEDED.get(bytes(raw[at:at + length - 2]))):
                out.setdefault(name, (start, size))
        return out

    def stream(self, name: str) -> tuple[int, Iterator[bytes]]:
        """The size of the stream `name` and its sectors in order (_pieces), read as they are
        taken, so the stream is never held whole beside the file."""
        if name not in self._entries:
            raise _damaged()
        start, size = self._entries[name]
        if size > len(self._data):
            raise _damaged()
        return size, self._pieces(f"stream {name}", start, size, mini=size < self._cutoff)

    def read(self, name: str) -> bytearray:
        """The stream `name`, whole."""
        return self._whole(self.stream(name)[1])


def unpack(backup: Path, out: Path, holding: Holding) -> None:
    """Write the company file inside the QuickBooks backup `backup` to `out`. Refuses a file that
    is not a compound file, a damaged one, one packed other than by zlib (with how to get a file
    Celerp reads), and, naming the limit, a company file that unpacks past the shared member_limit of
    its packed size or past MAX_UNPACKED. `holding` is the read's one Holding, already charged the
    backup itself; what the read keeps beside it, one inflated piece included, is charged to it."""
    box = _Compound(backup.read_bytes(), holding)
    if ZLIB not in box.read(HEADER):
        raise ScanError(t("migration.qbd_restore_backup"))
    # The packed company file is inflated sector by sector as its chain is walked, CHUNK bytes out
    # at a time, so the read holds the backup, its tables and one piece: never a second copy.
    packed, pieces = box.stream(COMPANY)
    holding.hold(CHUNK)
    inflate, limit, written = zlib.decompressobj(), min(member_limit(packed), MAX_UNPACKED), 0
    try:
        with out.open("wb") as f:
            def put(chunk: bytes) -> bytes:
                nonlocal written
                written += len(chunk)
                if written > limit:
                    raise ScanError(t("migration.err_ptb_member_too_large", name=out.name, limit=limit))
                f.write(chunk)
                return chunk

            for pending in pieces:
                while pending:
                    put(inflate.decompress(pending, CHUNK))
                    pending = inflate.unconsumed_tail
            while not inflate.eof and put(inflate.decompress(b"", CHUNK)):
                pass
    except zlib.error:
        raise _damaged() from None
    if not inflate.eof or inflate.unused_data or not written:
        raise _damaged()
