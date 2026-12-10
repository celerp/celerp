# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Unix compress (.Z) streams, as Express packs the members of a backup: LZW codes of 9 to 12
bits, least significant bit first, written in groups of eight codes; block mode, where code 256
clears the table. When the code width grows or the table is cleared, the rest of the open group
is padding."""

from __future__ import annotations

MAGIC = b"\x1f\x9d"
BLOCK_MODE = 0x80
MIN_BITS, MAX_BITS = 9, 12
CLEAR = 256
FIRST = 257


def decode(stream: bytes, size: int) -> bytes:
    """The first `size` bytes `stream` unpacks to. Nothing past them is read, so a stream made to
    unpack large costs no more than `size`. Raises ValueError on a stream that is not a block mode
    compress stream of at most 12-bit codes, holds a code the table does not, or ends short."""
    if stream[:2] != MAGIC or len(stream) < 3:
        raise ValueError("not a compress stream")
    flags = stream[2]
    max_bits = flags & 0x1F
    if not flags & BLOCK_MODE or not MIN_BITS <= max_bits <= MAX_BITS:
        raise ValueError(f"unsupported compress flags {flags:#x}")
    limit = 1 << max_bits
    out = bytearray()
    table = [bytes([i]) for i in range(256)] + [b""]
    width, pos, prev = MIN_BITS, 3, None
    while len(out) < size:
        group = stream[pos:pos + width]
        if not group:
            raise ValueError("stream ends short")
        pos += len(group)
        bits = int.from_bytes(group, "little")
        mask = (1 << width) - 1
        for k in range(len(group) * 8 // width):
            code = (bits >> (k * width)) & mask
            if code == CLEAR:
                del table[FIRST:]
                width, prev = MIN_BITS, None
                break
            if code < (len(table) if prev is not None else CLEAR):
                entry = table[code]
                if prev is not None and len(table) < limit:
                    table.append(prev + entry[:1])
            elif prev is not None and code == len(table) < limit:
                entry = prev + prev[:1]
                table.append(entry)
            else:
                raise ValueError(f"invalid code {code}")
            out += entry
            prev = entry
            if len(out) >= size:
                break
            if len(table) > mask and width < max_bits:
                width += 1
                break
    return bytes(out[:size])


def encode(data: bytes) -> bytes:
    """`data` as `compress -b12` writes it: block mode, codes up to 12 bits; once the table is
    full its strings keep being used, never cleared."""
    out = bytearray(MAGIC + bytes([BLOCK_MODE | MAX_BITS]))
    group = used = 0
    width = MIN_BITS

    def flush(whole: bool) -> None:
        nonlocal group, used
        if used:
            out.extend(group.to_bytes(width, "little")[:width if whole else (used + 7) // 8])
        group = used = 0

    def put(code: int) -> None:
        nonlocal group, used
        group |= code << used
        used += width
        if used == width * 8:
            flush(True)

    if not data:
        return bytes(out)
    table: dict[tuple[int, int], int] = {}
    free, ent = FIRST, data[0]
    for c in data[1:]:
        if (ent, c) in table:
            ent = table[ent, c]
            continue
        put(ent)
        if free > (1 << width) - 1 and width < MAX_BITS:
            flush(True)
            width += 1
        if free < 1 << MAX_BITS:
            table[ent, c] = free
            free += 1
        ent = c
    put(ent)
    flush(False)
    return bytes(out)
