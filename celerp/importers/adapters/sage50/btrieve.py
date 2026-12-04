# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Read one Btrieve data file, a table of a Sage 50 backup, into its records.

The file is a sequence of pages of one size. Physical pages 0 and 1 are the shadow pair of the
file control record (FCR) and pages 2 and 3 the shadow pair of the page allocation table (PAT);
of each pair the copy with the higher usage count is current. The PAT maps each logical page to
its physical page and type: data pages hold the record slots, variable (V) pages hold the
fragments of compressed records, index and extra pages hold nothing a record needs.

Every count and offset the file states is checked against the file before it is used: a page
outside the file, a page cut short, a slot count past what the page holds, an unknown page type,
a record length the slots cannot hold or a fragment chain that loops or runs past the record
refuses the table, naming the logical page (page 0: the FCR), never read on a guess.

The FCR fields read, little-endian: b"FC" at +0x00, u32 usage at +0x04, u16 flags at +0x10
(0x0008: compressed records), u16 logical record length at +0x16, u16 physical record length at
+0x18, u32 record count at +0x1C, u16 page size at +0x2A and the 8-byte owner key at +0x2E. A
file with an owner key has every page but the FCR and PAT pages XORed with key[offset % 8].
"""

from __future__ import annotations

import struct
import sys

from celerp.importers.adapters.base import ScanError
from celerp.importers.tabular import Holding
from ui.i18n import t

FCR_PAGES = (0, 1)
PAT_PAGES = (2, 3)
FCR_USAGE, FCR_FLAGS, FCR_LOGICAL, FCR_PHYSICAL, FCR_COUNT, FCR_PAGE_SIZE, FCR_OWNER = (
    0x04, 0x10, 0x16, 0x18, 0x1C, 0x2A, 0x2E)
PAGE_SIZES = frozenset(range(512, 16384 + 1, 512))
COMPRESSED = 0x0008
PLAIN_SLOT = 10                 # u16 usage + 8 bytes of system data, then the record
COMPRESSED_SLOT = 8             # u16 usage, u32 logical V page, u16 fragment index
PAGE_HEAD = 8                   # u32 logical page, u16 slot or fragment count, u16 reserved
PAT_HEAD = 16                   # b"PP", u16, u32 usage, u32 next PAT page, u32 reserved
PAT_ENTRY = 6                   # u32 physical page, u16 page type
FRAGMENT_HEAD = 6               # u32 next V page, u16 next fragment
END = 0xFFFFFFFF
DATA, VARIABLE = ord("D"), ord("V")
KINDS = frozenset((0, DATA, VARIABLE, ord("I"), ord("E")))


class _File:
    """One table's file, its current FCR and PAT read and checked; the page map it keeps is
    charged to `holding` as it is built."""

    def __init__(self, data: bytes, table: str, holding: Holding) -> None:
        self.data, self.table, self.holding = data, table, holding
        if len(data) < len(FCR_PAGES) * 512:
            raise self.fault(0)
        size = struct.unpack_from("<H", data, FCR_PAGE_SIZE)[0]
        if size not in PAGE_SIZES or len(data) < (max(PAT_PAGES) + 1) * size:
            raise self.fault(0)
        self.size = size
        fcr = self._current(FCR_PAGES, b"FC", 0)
        flags, self.logical, self.physical = (struct.unpack_from("<H", fcr, at)[0]
                                              for at in (FCR_FLAGS, FCR_LOGICAL, FCR_PHYSICAL))
        self.count = struct.unpack_from("<I", fcr, FCR_COUNT)[0]
        self.compressed = bool(flags & COMPRESSED)
        if struct.unpack_from("<H", fcr, FCR_PAGE_SIZE)[0] != size or not self.logical or self.physical != (
                COMPRESSED_SLOT if self.compressed else self.logical + PLAIN_SLOT) or self.physical > size - PAGE_HEAD:
            raise self.fault(0)
        key = fcr[FCR_OWNER:FCR_OWNER + 8]
        self.key = key if any(key) else None
        self.pages = self._allocation()

    def fault(self, logical: int) -> ScanError:
        return ScanError(t("migration.err_ptb_page", table=self.table, page=logical))

    def _current(self, pair: tuple[int, int], signature: bytes, logical: int) -> bytes:
        """The copy of a shadow pair with the higher usage count."""
        copies = [self.data[p * self.size:(p + 1) * self.size] for p in pair]
        copies = [c for c in copies if c[:2] == signature]
        if not copies:
            raise self.fault(logical)
        return max(copies, key=lambda c: struct.unpack_from("<I", c, FCR_USAGE)[0])

    def _allocation(self) -> dict[int, tuple[int, int]]:
        """Logical page -> (physical page, type) for every page in use, across the PAT chain. Each
        entry, and what the map grows by to take it, is charged before the next is read: a chain of
        tables listing every entry maps to many times the file's bytes."""
        pages: dict[int, tuple[int, int]] = {}
        reserved = sys.getsizeof(pages)
        total = len(self.data) // self.size
        per = (self.size - PAT_HEAD) // PAT_ENTRY
        pat, seen, base = self._current(PAT_PAGES, b"PP", 0), set(), 0
        while True:
            for i in range(1 if base == 0 else 0, per):
                physical, kind = struct.unpack_from("<IH", pat, PAT_HEAD + PAT_ENTRY * i)
                logical = base + i
                if kind not in KINDS:
                    raise self.fault(logical)
                if not kind:
                    continue
                if physical < max(PAT_PAGES) + 1:
                    raise self.fault(logical)
                pages[logical] = entry = (physical, kind)
                grown = sys.getsizeof(pages) - reserved
                self.holding.charge(entry)
                self.holding.hold(grown + sys.getsizeof(logical))
                reserved += grown
            following = struct.unpack_from("<I", pat, 8)[0]
            if not following:
                return pages
            if following in seen or not max(PAT_PAGES) < following < total:
                raise self.fault(0)
            seen.add(following)
            pat, base = self.page(following, 0, keyed=False), base + per

    def page(self, physical: int, logical: int, keyed: bool = True) -> bytes:
        """One page whole, unkeyed; a page past or across the end of the file refuses."""
        start = physical * self.size
        if start + self.size > len(self.data):
            raise self.fault(logical)
        page = self.data[start:start + self.size]
        if keyed and self.key:
            key = self.key * (self.size // 8)
            page = bytes(b ^ k for b, k in zip(page, key))
        return page

    def _typed(self, logical: int, kind: int) -> bytes:
        place = self.pages.get(logical)
        if place is None or place[1] != kind:
            raise self.fault(logical)
        page = self.page(place[0], logical)
        if struct.unpack_from("<I", page, 0)[0] != logical:
            raise self.fault(logical)
        return page

    def _fragment(self, logical: int, index: int) -> tuple[int, int, bytes]:
        """(next V page, next fragment, data) of one fragment of a V page."""
        page = self._typed(logical, VARIABLE)
        count = struct.unpack_from("<H", page, 4)[0]
        if index >= count or PAGE_HEAD + 2 * (count + 1) > self.size:
            raise self.fault(logical)
        start, end = struct.unpack_from("<HH", page, PAGE_HEAD + 2 * index)
        if not PAGE_HEAD + 2 * (count + 1) <= start <= end - FRAGMENT_HEAD or end > self.size:
            raise self.fault(logical)
        following, after = struct.unpack_from("<IH", page, start)
        return following, after, page[start + FRAGMENT_HEAD:end]

    def _compressed(self, logical: int, index: int) -> bytes:
        """A compressed record: its fragment chain joined, then decoded to the logical length. The
        chain never visits a fragment twice, a page's fragments do not overlap and each logical page
        is its own physical page, so the joined stream is always shorter than the file."""
        stream, seen, page = bytearray(), set(), logical
        while page != END:
            if (page, index) in seen:
                raise self.fault(page)
            seen.add((page, index))
            following, after, part = self._fragment(page, index)
            stream += part
            page, index = following, after
        return self._decoded(bytes(stream), logical)

    def _decoded(self, stream: bytes, logical: int) -> bytes:
        """Literal and run blocks, alternating from a literal one, to exactly the logical length."""
        out, at, literal = bytearray(), 0, True
        while at < len(stream):
            if at + 2 > len(stream):
                raise self.fault(logical)
            n = struct.unpack_from("<H", stream, at)[0]
            at += 2
            if literal:
                if at + n > len(stream):
                    raise self.fault(logical)
                out += stream[at:at + n]
                at += n
            else:
                if at + 1 > len(stream):
                    raise self.fault(logical)
                out += stream[at:at + 1] * n
                at += 1
            if len(out) > self.logical:
                raise self.fault(logical)
            literal = not literal
        if len(out) != self.logical:
            raise self.fault(logical)
        return bytes(out)

    def records(self) -> list[bytes]:
        out: list[bytes] = []
        per_page = (self.size - PAGE_HEAD) // self.physical
        for logical in sorted(n for n, (_, kind) in self.pages.items() if kind == DATA):
            page = self._typed(logical, DATA)
            slots = struct.unpack_from("<H", page, 4)[0]
            if slots > per_page:
                raise self.fault(logical)
            for n in range(slots):
                slot = page[PAGE_HEAD + n * self.physical:PAGE_HEAD + (n + 1) * self.physical]
                if not struct.unpack_from("<H", slot, 0)[0]:
                    continue
                if self.compressed:
                    v_page, index = struct.unpack_from("<IH", slot, 2)
                    out.append(self._compressed(v_page, index))
                else:
                    out.append(slot[PLAIN_SLOT:])
                self.holding.hold(sys.getsizeof(out[-1]) + 8)  # the record and its place in the list
                if len(out) > self.count:
                    raise self.fault(logical)
        if len(out) != self.count:
            raise self.fault(0)
        return out


def records(data: bytes, table: str, holding: Holding) -> list[bytes]:
    """Every record of the Btrieve file `data`, each its logical record length, in page and slot
    order, each charged to `holding` as it is read. `table` names the table in a refusal."""
    return _File(data, table, holding).records()
