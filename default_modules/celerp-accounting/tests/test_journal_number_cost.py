# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: MIT
"""ACC-012: a journal entry's readable number comes from what the page needs, not from every
entry the company ever made, and it is exactly the number the whole-ledger reading gives.

The ledger here is seeded straight into the tables (posting 20,000 entries one by one would
take minutes): manual entries, documents with several entries each, lists, 2.8.0 write-off
cost corrections (read back to their List), entries voided in place and out of a locked
period, a second created event for one entry, and dates that do not follow the order the
entries were made in."""

from __future__ import annotations

import time
import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy import event, insert

from test_journal_gl_soa import _h, _ids, _journal, _reg

_CREATED = "acc.journal_entry.created"


def _entry(i: int) -> tuple[str, dict]:
    """The i-th seeded entry: its id and ledger metadata."""
    kind = i % 10
    if kind < 6:
        return f"je:manual:{uuid.UUID(int=i)}", {}
    if kind < 8:
        doc = f"doc:SEED-{i // 7}"
        return f"je:auto:{doc}:{i}", {"doc_id": doc}
    lst = f"list:SEED-{i // 40}"
    if kind == 8:
        return f"je:auto:{lst}:{i}", {"list_id": lst}
    scope = f"{lst}:cost:{i:024x}:lot{i}"
    return f"je:auto:{scope}:writeoff_cost:0", {"list_id": scope}


async def _seed(session, company_id, n: int) -> list[str]:
    now = datetime.now(timezone.utc)
    ledger, projections, ids = [], [], []
    for i in range(n):
        eid, meta = _entry(i)
        ids.append(eid)
        # Made in one order, dated in another: entry i is dated by a stride through the year.
        day = f"2026-{(i * 7) % 12 + 1:02d}-{(i * 13) % 28 + 1:02d}"
        state = {"ts": day, "memo": f"seed {i}", "status": "posted",
                 "entries": [{"account": "1120", "debit": 1.0, "credit": 0.0},
                             {"account": "4100", "debit": 0.0, "credit": 1.0}]}
        if i % 17 == 0:
            state["status"] = "void"
        if i % 29 == 0:
            state.update(status="void", reversed_on="2026-12-31")
        ledger.append({"company_id": company_id, "entity_id": eid, "entity_type": "journal_entry",
                       "event_type": _CREATED, "data": {}, "source": "test",
                       "idempotency_key": f"seed:{company_id}:{i}", "metadata_": meta})
        projections.append({"company_id": company_id, "entity_id": eid, "entity_type": "journal_entry",
                            "state": state, "version": 1, "updated_at": now})
    # A second created event for one entry, naming another record: the first one made counts.
    ledger.append({**ledger[3], "idempotency_key": f"seed:{company_id}:again",
                   "metadata_": {"doc_id": "doc:SEED-0"}})
    for start in range(0, len(projections), 2000):
        await session.execute(insert(_projection_model()), projections[start:start + 2000])
    for start in range(0, len(ledger), 2000):
        await session.execute(insert(_ledger_model()), ledger[start:start + 2000])
    await session.commit()
    return ids


def _ledger_model():
    from celerp.models.ledger import LedgerEntry
    return LedgerEntry


def _projection_model():
    from celerp.models.projections import Projection
    return Projection


class _Reads:
    """What one request reads to number its entries: the ledger rows the numbering turns into
    a source (each passes through source_meta) and the statements it sends, both counted only
    while the numbering (_je_ordinals) runs. The source-doc refs read beside it are not counted."""

    def __init__(self, monkeypatch, session):
        import celerp_accounting.routes as routes
        self.rows = 0
        self.statements = 0
        self.seconds = 0.0
        self._numbering = False
        real_meta, real_ordinals = routes.source_meta, routes._je_ordinals

        def counted(entity_id, meta):
            self.rows += self._numbering
            return real_meta(entity_id, meta)

        async def numbering(*args, **kwargs):
            self._numbering = True
            started = time.perf_counter()
            try:
                return await real_ordinals(*args, **kwargs)
            finally:
                self._numbering = False
                self.seconds += time.perf_counter() - started

        monkeypatch.setattr(routes, "source_meta", counted)
        monkeypatch.setattr(routes, "_je_ordinals", numbering)
        self._engine = session.bind.sync_engine if hasattr(session.bind, "sync_engine") else session.bind

        def before(conn, cursor, statement, params, context, many):
            self.statements += self._numbering

        self._before = before
        event.listen(self._engine, "before_cursor_execute", before)

    def close(self):
        event.remove(self._engine, "before_cursor_execute", self._before)


@pytest.mark.asyncio
async def test_one_page_numbers_only_what_it_shows_on_a_20000_entry_ledger(client, session, monkeypatch):
    tok = await _reg(client)
    company_id, _ = _ids(tok)
    await _seed(session, company_id, 20_000)
    reads = _Reads(monkeypatch, session)
    try:
        started = time.perf_counter()
        r = await client.get("/accounting/journal", headers=_h(tok), params={"limit": 50})
        elapsed = time.perf_counter() - started
    finally:
        reads.close()
    assert r.status_code == 200, r.text
    assert len(r.json()["entries"]) == 50
    print(f"\nACC-012 one page of 50 on 20,000 entries: {reads.rows} ledger rows read for numbers, "
          f"{reads.statements} statements, numbering {reads.seconds:.3f}s, request {elapsed:.2f}s")
    # The page's own entries plus the other entries of the records they were posted for.
    assert reads.rows <= 1_000, reads.rows


@pytest.mark.asyncio
async def test_every_page_numbers_its_entries_exactly_as_the_whole_ledger_does(client, session):
    tok = await _reg(client)
    company_id, _ = _ids(tok)
    await _seed(session, company_id, 700)
    whole = {e["je_id"]: e["entry_no"] for e in (await _journal(client, tok))["entries"]}
    assert len(whole) > 700  # the reversal rows of entries voided out of a locked period
    assert any(n.startswith("JE-") for n in whole.values())
    paged: dict[str, str] = {}
    for offset in range(0, len(whole), 50):
        page = await _journal(client, tok, limit=50, offset=offset)
        paged.update({e["je_id"]: e["entry_no"] for e in page["entries"]})
    assert paged == whole
    # A window, a filter and a page asked for by one of its entries number alike.
    window = await _journal(client, tok, date_from="2026-03-01", date_to="2026-03-31", limit=40)
    voided = await _journal(client, tok, status="voided", limit=30, offset=30)
    one = next(iter(whole))
    around = await _journal(client, tok, limit=25, entry=one)
    for page in (window, voided, around):
        assert page["entries"] and all(whole[e["je_id"]] == e["entry_no"] for e in page["entries"])
    # A search by number finds the entry under the same number.
    number = whole[one]
    found = await _journal(client, tok, q=number, limit=50)
    assert one in [e["je_id"] for e in found["entries"]]
