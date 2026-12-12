# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""The cash-basis cut-off catch-up as real concurrent requests: a confirm and a payment of the
same document come out serial, because the confirm takes the company lock every payment takes
before it reads what is pending. The pending output tax never moves past zero.

Initial conditions: a fresh company on the zzES test pack with a 21% cash-basis sales code; an
invoice of 1000 + 210 issued 2024-03-01 (cut-off 2025-12-31) and paid 605 on 2024-06-01, so
105 of its tax is pending."""
from __future__ import annotations

import asyncio
import uuid

import pytest

from company_backup_support import company, owner, token
from migration_support import auth as hdr, maker, real_client, real_engine  # noqa: F401
from tax_money_support import code, codes, doc, finalized, line, ok, pay, post, roles
from test_funds_serializes_pg import _blocked, _held

pytestmark = pytest.mark.asyncio


async def _books(engine, client) -> tuple[dict, str]:
    from test_helpers import provision_company_books
    from test_l10n_country_update import _apply_country
    user = await owner(engine)
    cid = await company(engine, user, "Cash Race", f"cash-race-{uuid.uuid4().hex[:6]}", settings={"currency": "USD"})
    async with maker(engine)() as s:
        await provision_company_books(s, cid)
        await s.commit()
    a = {"headers": hdr(await token(engine, user, cid)), "company_id": cid}
    await _apply_country(client, a, "zzES")
    listed = ok(await client.get("/companies/me/taxes", headers=a["headers"]))
    saved = await codes(client, a, [*listed, code("IVA caja", 21, "sales", cash_basis=True)], "sales")
    inv = await finalized(client, a, await doc(client, a, "invoice", [line(1000.0, saved["IVA caja"]["id"])],
                                                issue_date="2024-03-01"))
    ok(await pay(client, a, inv["id"], 605.0, date="2024-06-01"))
    return a, inv["id"]


async def _pending(engine, a) -> float:
    async with maker(engine)() as s:
        return (await roles(s, a)).get("tax_output_pending", 0.0)


async def test_cutoff_confirm_waits_for_a_payment_holding_the_company(real_engine, real_client):
    """A payment queued first on the company lock runs first; the confirm queued behind it reads
    the pending tax the payment left, so its preview is stale (409) and nothing moves twice. The
    pending tax ends at the 21/121 share of what is still outstanding (84), never past zero."""
    a, inv = await _books(real_engine, real_client)
    assert await _pending(real_engine, a) == pytest.approx(-105.0, abs=0.01)
    fingerprint = ok(await post(real_client, a, "/settings/taxes/cash-basis/preview"))["fingerprint"]
    conn, tx = await _held(real_engine, a["company_id"])
    try:
        paid = asyncio.create_task(pay(real_client, a, inv, 121.0, date="2025-06-01"))
        await _blocked(real_engine, 1)
        confirmed = asyncio.create_task(post(real_client, a, "/settings/taxes/cash-basis/confirm",
                                             {"binding": fingerprint, "idempotency_key": uuid.uuid4().hex}))
        await _blocked(real_engine, 2)
    finally:
        await tx.rollback()
        await conn.close()
    paid_r, confirm_r = await asyncio.wait_for(asyncio.gather(paid, confirmed), timeout=60)
    assert paid_r.status_code == 200, paid_r.text
    assert confirm_r.status_code == 409, confirm_r.text
    assert await _pending(real_engine, a) == pytest.approx(-84.0, abs=0.01)
