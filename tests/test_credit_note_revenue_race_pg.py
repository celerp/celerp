# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Two credit notes on one invoice issued at the same moment take its revenue back as if one
came after the other: the second reads what the first took, so no income account is taken
past the revenue the invoice booked on it.

Initial conditions: a fresh company with the seeded chart; an invoice selling a 4200 item for
100.00 and a 4300 item for 100.00; one draft note crediting 100.00 with no line link and one
draft note linked to the 4200 line for 100.00. The two are finalized over two connections on
real PostgreSQL, the first held at its commit while the second is sent, in both orders; and
through the posting itself, with no route around it (as an earlier note is posted on upgrade).
"""
from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import select

from income_books import _draft, _issued, _item, _line
from migration_support import auth as bearer, maker
from test_posting_roles_race_pg import _until_blocked
from test_posting_roles_race_pg_draft import _company, _race, race  # noqa: F401  (race is a fixture)

pytestmark = pytest.mark.asyncio


async def _revenue(engine, cid) -> dict[str, float]:
    """Credit less debit on 4200 and 4300 over every posted entry."""
    from celerp.models.projections import Projection

    totals = {"4200": 0.0, "4300": 0.0}
    async with maker(engine)() as s:
        rows = (await s.execute(select(Projection).where(
            Projection.company_id == cid, Projection.entity_type == "journal_entry"))).scalars()
        for row in rows:
            if row.state.get("status") != "posted":
                continue
            for e in row.state.get("entries") or []:
                if e.get("account") in totals:
                    totals[e["account"]] += float(e.get("credit") or 0) - float(e.get("debit") or 0)
    return {code: round(v, 2) for code, v in totals.items()}


async def _invoice_and_notes(client, engine, *, served: bool = False):
    """The invoice and its two draft notes; returns (company, auth, unlinked note, linked note).
    With ``served``, 4200 and 4300 have both served sales revenue before (a company that moved
    its sales account), so every revenue line of the invoice is posted for that role."""
    cid, tok = await _company(engine)
    if served:
        from celerp.services.account_roles import SCOPES_KEY
        from celerp.services.company_lock import locked_company

        async with maker(engine)() as s:
            company = await locked_company(s, cid)
            scopes = dict((company.settings or {}).get(SCOPES_KEY) or {})
            scopes["sales_revenue"] = [*scopes.get("sales_revenue", []), "4200", "4300"]
            company.settings = {**(company.settings or {}), SCOPES_KEY: scopes}
            await s.commit()
    auth = {"headers": bearer(tok), "company_id": str(cid)}
    a = await _item(client, auth, "Workshop", income_account="4200")
    b = await _item(client, auth, "Room hire", income_account="4300")
    doc = await _issued(client, auth, "invoice", [_line(a, "Workshop", 100.0), _line(b, "Room hire", 100.0)])
    r = await client.get(f"/docs/{doc}", headers=auth["headers"])
    a_line = r.json()["line_items"][0]["line_id"]
    unlinked = await _draft(client, auth, "credit_note", [_line(None, "Goodwill", 100.0)], original_doc_id=doc)
    linked = await _draft(client, auth, "credit_note", [_line(a, "Workshop", 100.0, source_line_id=a_line)],
                          original_doc_id=doc)
    assert await _revenue(engine, cid) == {"4200": 100.0, "4300": 100.0}
    return cid, auth, unlinked, linked


@pytest.mark.parametrize("linked_first", [False, True])
async def test_two_notes_issued_at_once_never_take_an_account_past_its_revenue(committed_engine, race, linked_first):  # noqa: F811
    client, hold = race
    cid, auth, unlinked, linked = await _invoice_and_notes(client, committed_engine)

    def finalize(note):
        return lambda: client.post(f"/docs/{note}/finalize", headers=auth["headers"], json={})

    order = (linked, unlinked) if linked_first else (unlinked, linked)
    one, two = await _race(committed_engine, client, hold, finalize(order[0]), finalize(order[1]))

    assert one.status_code == 200, one.text
    assert two.status_code == 200, two.text
    assert await _revenue(committed_engine, cid) == {"4200": 0.0, "4300": 0.0}


@pytest.mark.parametrize("linked_first", [False, True])
async def test_two_notes_posted_at_once_read_each_others_take(committed_engine, race, linked_first):  # noqa: F811
    """The posting itself waits for a note on the same invoice that has not committed yet, so
    a caller that holds no lock of its own still reads what that note took, also when no line
    of the invoice needs the chart read to tell its revenue."""
    from celerp.models.projections import Projection
    from celerp.services import auto_je

    client, _ = race
    cid, _, unlinked, linked = await _invoice_and_notes(client, committed_engine, served=True)
    order = (linked, unlinked) if linked_first else (unlinked, linked)

    async def post(s, note):
        doc = (await s.get(Projection, {"company_id": cid, "entity_id": note})).state
        await auto_je.create_for_credit_note_finalized(s, company_id=cid, user_id=None, doc_id=note,
                                                       doc={**doc, "status": "final"})

    async with maker(committed_engine)() as first, maker(committed_engine)() as second:
        await post(first, order[0])
        later = asyncio.create_task(post(second, order[1]))
        await _until_blocked(committed_engine, later)
        await first.commit()
        await asyncio.wait_for(later, timeout=30)
        await second.commit()
    assert await _revenue(committed_engine, cid) == {"4200": 0.0, "4300": 0.0}
