# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""A person's reconciled marks on records a connector listed for them (a Stripe balance move
they recorded by hand, a Stripe payment they checked in the books), kept as company data
(sys.reconciled_mark.marked / unmarked, written only here). They move with the books wherever
the books go: the same connection synced again, a release and reconnect, a replace from the
company's own backup and every restore of a backup. A mark names the hand journal entries it
rests on (hand_entries); it counts while they all stay posted, so a void of one lists the
record again."""

from __future__ import annotations

import uuid
from celerp.services.company_settings import SYSTEM

ENTITY_TYPE = "reconciled_mark"


def mark_key(platform: str, record_id: str) -> str:
    """The entity holding a person's marks on one record of *platform*."""
    return f"{ENTITY_TYPE}:{platform}:{record_id}"


def hand_entries(mark: dict) -> list[str]:
    """The hand journal entries a mark rests on: the one for what the listing asked to be
    recorded and the one for a fee a notice asked for, each where there was one."""
    return [mark[k] for k in ("je_id", "fee_je_id") if mark.get(k)]


async def _states(session, cid: uuid.UUID, platform: str) -> dict[str, dict]:
    from sqlalchemy import select

    from celerp.models.projections import Projection

    rows = (await session.execute(select(Projection.state).where(
        Projection.company_id == cid, Projection.entity_type == ENTITY_TYPE))).scalars().all()
    return {s["record_id"]: s for s in rows if s.get("platform") == platform}


async def marks(session, cid: uuid.UUID, platform: str) -> dict[str, dict]:
    """Every record of *platform* a person marked, as {record id: {"live": the marks that
    count, oldest first, "latest": the newest mark that counts, else None, "newest": its place
    among the record's marks, else None}}. A mark counts while every hand entry it names stays
    posted; one that names none counts only where nothing was missing, as no entry holds the
    amount."""
    from celerp.services.ledger_rows import journal_rows

    states = await _states(session, cid, platform)
    named = sorted({je for s in states.values() for m in s.get("marks", []) for je in hand_entries(m)})
    posted = {je for je, _, _ in await journal_rows(session, cid, entry_ids=named)} if named else set()
    out = {}
    for rid, s in states.items():
        made = s.get("marks", [])
        counting = [i for i, m in enumerate(made)
                    if (posted.issuperset(hand_entries(m)) if hand_entries(m) else not m["missing"])]
        newest = counting[-1] if counting else None
        out[rid] = {"live": [made[i] for i in counting], "newest": newest,
                    "latest": made[newest] if counting else None}
    return out


async def _emit(session, cid: uuid.UUID, platform: str, record_id: str, event_type: str, data: dict) -> None:
    from celerp.events.engine import emit_event

    key = mark_key(platform, record_id)
    seq = (await _states(session, cid, platform)).get(record_id, {}).get("seq", 0)
    await emit_event(session, company_id=cid, entity_id=key, entity_type=ENTITY_TYPE, event_type=event_type,
                     actor_id=None, location_id=None, source=SYSTEM, idempotency_key=f"{key}:{seq}",
                     metadata_={}, data={"platform": platform, "record_id": record_id, **data})


async def mark(session, cid: uuid.UUID, platform: str, record_id: str, *, je_id: str | None,
               missing: int, entry: dict, fee_je_id: str | None = None) -> None:
    """Record a person's mark on one listed record: the hand entries it rests on (hand_entries),
    the amount the listing missed then (minor units, 0 for none) and the attention entry they
    marked, as listed (without their decision on it), so the listing can show it again from the
    books alone. The caller commits."""
    listed = {k: v for k, v in entry.items() if k not in ("reconciled", "import_next")}
    await _emit(session, cid, platform, record_id, "sys.reconciled_mark.marked",
                {"je_id": je_id, "fee_je_id": fee_je_id, "missing": missing, "entry": listed})


async def unmark(session, cid: uuid.UUID, platform: str, record_id: str) -> bool:
    """The mark's own Undo: take back the newest mark on the record that counts (one whose
    hand entry was voided counts for nothing already), so every mark a person made can be
    taken back, and nothing when none counts. Returns whether a mark on the record still
    counts after it, so the record keeps offering Undo while one does. The caller commits."""
    held = (await marks(session, cid, platform)).get(record_id, {})
    if held.get("newest") is not None:
        await _emit(session, cid, platform, record_id, "sys.reconciled_mark.unmarked", {"mark": held["newest"]})
    return len(held.get("live", [])) > 1
