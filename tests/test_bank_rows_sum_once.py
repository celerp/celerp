# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
# CLASS sum-of-rounded-parts (bank aggregation).
"""Every reader of a bank account's rows totals them the same way: the stored amounts are
added exactly and rounded once (money.money_total), so the bank list, the reconciliation's
book balance and its matched balance give the same figure for the same rows."""
from __future__ import annotations

import uuid

import pytest
from sqlalchemy.orm.attributes import flag_modified

from test_reconciliation_history import admin, bank, complete, deposit, match, start

pytestmark = pytest.mark.asyncio


async def _stored_at(session, b: dict, je_id: str, amount: float) -> None:
    """``je_id`` as an older release stored it: its two lines moving ``amount`` (USD 0.004
    could be stored before amounts were checked at the journal boundary)."""
    from celerp.models.projections import Projection

    cid = (await session.execute(__import__("sqlalchemy").text(
        "SELECT company_id FROM bank_accounts WHERE id = :b"), {"b": b["id"]})).scalar()
    row = await session.get(Projection, (cid, je_id))
    row.state = {**row.state, "entries": [
        {**e, **{k: amount for k in ("debit", "credit") if e.get(k)}} for e in row.state["entries"]]}
    flag_modified(row, "state")
    await session.commit()


async def _two_sub_cent_deposits(client, h, session, b) -> list[str]:
    ids = [await deposit(client, h, b, "2026-09-10", 0.01), await deposit(client, h, b, "2026-09-11", 0.01)]
    for je in ids:
        await _stored_at(session, b, je, 0.004)
    return ids


async def test_two_sub_cent_rows_read_one_cent_everywhere(client, session):
    _, h = await admin(client)
    b = await bank(client, h, currency="USD", opening=0)
    ids = await _two_sub_cent_deposits(client, h, session, b)
    listed = next(x for x in (await client.get("/accounting/bank-accounts", headers=h)).json()["items"]
                  if x["id"] == b["id"])
    assert listed["balance"] == "0.01"
    sid = (await start(client, h, b["id"], "2026-09-30", 0.01)).json()["id"]
    assert (await match(client, h, sid, ids)).status_code == 200
    recon = (await client.get(f"/accounting/reconciliation/{sid}", headers=h)).json()
    assert recon["book_balance"] == "0.01"
    assert recon["matched_balance"] == "0.01" and recon["difference"] == "0.00", recon
    await complete(client, h, sid)


async def test_a_completed_reconciliation_keeps_its_statement_and_names_the_difference(client, session):
    """A session completed on the rows as they read then keeps its statement balance; when
    the rows now total differently it asks to be checked instead of being rewritten."""
    _, h = await admin(client)
    b = await bank(client, h, currency="USD", opening=0)
    ids = [await deposit(client, h, b, "2026-09-10", 0.01), await deposit(client, h, b, "2026-09-11", 0.01)]
    sid = (await start(client, h, b["id"], "2026-09-30", 0.02)).json()["id"]
    assert (await match(client, h, sid, ids)).status_code == 200
    await complete(client, h, sid)
    for je in ids:
        await _stored_at(session, b, je, 0.004)
    recon = (await client.get(f"/accounting/reconciliation/{sid}", headers=h)).json()
    assert recon["statement_balance"] == "0.02"
    assert recon["matched_balance"] == "0.01" and recon["difference"] == "0.01" and recon["needs_review"], recon
