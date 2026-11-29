# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Synthetic QuickBooks Desktop files for the tests, built from invented bytes.

`company_file()` is a stand-in company file: whole 4096-byte pages, named as a company file at its
superblock. `backup()` packs any company file the way File > Back Up Company does: a Microsoft
compound file (version 3, 512-byte sectors) whose stream file_COMPANY_FILE is the company file
packed by zlib, and whose small stream Compression_Header (kept in the mini stream) names the
packing."""

from __future__ import annotations

import hashlib
import struct
import zlib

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


def backup(company: bytes, header: bytes = ZLIB + b"Compression_Level=6;") -> bytes:
    """`company` packed into a QuickBooks backup. Sectors, in order: the allocation table, the
    directory, the mini stream, the mini table, then the packed company file."""
    packed = zlib.compress(company, 6)
    assert len(header) < CUTOFF <= len(packed)
    mini = header.ljust(_sectors(header, MINI) * MINI, b"\0")
    minifat = struct.pack(f"<{_sectors(header, MINI)}I", *range(1, _sectors(header, MINI)), END)
    parts = [4 * 128, mini, minifat, packed]  # directory: root, header, company, one unused entry
    body = sum(_sectors(p) if isinstance(p, bytes) else p // SECTOR for p in parts)
    nfat = 1
    while nfat * (SECTOR // 4) < nfat + body:
        nfat += 1
    dir0 = nfat
    mini0 = dir0 + 1
    minifat0 = mini0 + _sectors(mini)
    company0 = minifat0 + 1
    fat = [FREE] * (nfat * SECTOR // 4)
    fat[:nfat] = [FAT_SECTOR] * nfat
    for first, count in ((dir0, 1), (mini0, _sectors(mini)), (minifat0, 1), (company0, _sectors(packed))):
        _chain(fat, first, count)
    directory = (_entry("Root Entry", 5, mini0, len(mini), child=1)
                 + _entry("Compression_Header", 2, 0, len(header), right=2)
                 + _entry("file_COMPANY_FILE", 2, company0, len(packed))
                 + _entry("", 0, 0, 0))
    head = bytearray(SECTOR)
    head[:8] = SIGNATURE
    struct.pack_into("<HHHHH", head, 0x18, 0x3E, 3, 0xFFFE, 9, 6)
    struct.pack_into("<IIIIIIIII", head, 0x28, 0, nfat, dir0, 0, CUTOFF, minifat0, 1, END, 0)
    struct.pack_into("<109I", head, 0x4C, *range(nfat), *[FREE] * (109 - nfat))
    pad = lambda raw: raw.ljust(_sectors(raw) * SECTOR, b"\0")  # noqa: E731
    return b"".join([bytes(head), struct.pack(f"<{len(fat)}I", *fat), directory,
                     pad(mini), pad(minifat), pad(packed)])
