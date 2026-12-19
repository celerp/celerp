# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: MIT
"""A Stripe customer's contact as a person left it: live, merged into another contact, or deleted,
met again by a new Stripe invoice and by a Stripe subscription linked as an agreement. The record
names the live contact (the one the person kept after a merge), never writes onto the merged or
deleted one, and a deleted one with no contact like it is listed with its way out: add a contact
for the customer and sync again."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
from sqlalchemy import text

_M = Path(__file__).resolve().parents[1] / "default_modules"
sys.path.insert(0, str(_M / "celerp-accounting" / "tests"))
from migration_support import real_client, real_engine  # noqa: E402,F401
from stripe_connector_support import (  # noqa: E402,F401  (fixtures)
    agreement_of, customer, doc_of, invoice, reasons, stripe_company, stripe_relay, subscription, sync, turned_on,
)

pytestmark = pytest.mark.asyncio
CID = "contact:stripe:customer:cus_1"
NEW = "new@example.com"


async def _contacts(co) -> dict:
    async with co.engine.connect() as c:
        rows = (await c.execute(text("SELECT entity_id, state FROM projections WHERE company_id = :c "
                                     "AND entity_type = 'contact'"), {"c": co.cid})).all()
    return {r[0]: dict(r[1] or {}) for r in rows}


async def _events(co, eid) -> int:
    async with co.engine.connect() as c:
        return (await c.execute(text("SELECT count(*) FROM ledger WHERE company_id = :c AND entity_id = :e"),
                                {"c": co.cid, "e": eid})).scalar_one()


async def _bill(co, door: str):
    """The customer, now with a new email, met again through ``door``: (sync result, contact it names)."""
    cust = customer(email=NEW)
    if door == "invoice":
        co.relay.change("invoice.finalized", invoice("in_c2", number="EX-0102",
                                                     finalized="2026-03-06T10:00:00", cust=cust))
        result = await sync(co, "orders")
        return result, ((await doc_of(co, "in_c2")) or {}).get("contact_id")
    co.relay.change("customer.subscription.created", subscription(cust=cust))
    result = await sync(co, "subscriptions")
    return result, ((await agreement_of(co, "sub_1")) or {}).get("contact_id")


@pytest.fixture
def subscriptions_running(monkeypatch):
    from test_helpers import mark_running
    mark_running(monkeypatch, "celerp-subscriptions", "celerp-accounting")


@pytest.mark.parametrize("door", ["invoice", "agreement"])
@pytest.mark.parametrize("state", ["live", "merged", "deleted"])
async def test_a_stripe_record_names_the_live_contact_and_never_writes_onto_a_merged_or_deleted_one(
        stripe_company, subscriptions_running, state, door):
    from celerp_contacts.services import upsert_contact_from_stripe

    co = stripe_company
    await turned_on(co)
    assert (await sync(co, "orders")).ok  # binds the company to its Stripe account
    await upsert_contact_from_stripe(co.cid, customer(), {})
    assert CID in await _contacts(co)
    mine = None
    if state == "merged":
        r = await co.api.post("/crm/contacts", headers=co.headers,
                              json={"name": "Buyer Company Ltd", "contact_type": "customer"})
        assert r.status_code in (200, 201), r.text[:200]
        mine = r.json().get("id") or r.json().get("entity_id")
        r = await co.api.post("/crm/contacts/merge", headers=co.headers,
                              json={"target_contact_id": mine, "source_contact_ids": [CID]})
        assert r.status_code == 200, r.text[:200]
    elif state == "deleted":
        r = await co.api.post("/crm/contacts/bulk/delete", headers=co.headers, json={"contact_ids": [CID]})
        assert r.status_code == 200, r.text[:200]
    before, n_src = await _contacts(co), await _events(co, CID)

    result, named = await _bill(co, door)
    after = await _contacts(co)

    if state == "live":
        assert named == CID and after[CID]["email"] == NEW and set(after) == set(before), reasons(result)
        return
    assert await _events(co, CID) == n_src and after[CID] == before[CID], "wrote onto the tombstone"
    assert set(after) == set(before), f"made a new contact {sorted(set(after) - set(before))}"
    if state == "merged":
        assert named == mine, (named, reasons(result))
        assert after[mine]["email"] == NEW and after[mine]["attributes"]["stripe_id"] == "cus_1"
        assert after[mine]["name"] == "Buyer Co"
        return
    assert named is None
    why = " ".join(reasons(result))
    assert "was deleted" in why and "Add a contact with the customer's email or name" in why, why
    # The way out: a contact for the customer, then the next sync names it.
    r = await co.api.post("/crm/contacts", headers=co.headers,
                          json={"name": "Buyer Co", "email": NEW, "contact_type": "customer"})
    assert r.status_code in (200, 201), r.text[:200]
    added = r.json().get("id") or r.json().get("entity_id")
    result, named = await _bill(co, door)
    assert named == added, (named, reasons(result))
    assert (await _contacts(co))[CID] == before[CID]


@pytest.mark.parametrize("named", [True, False], ids=["named", "id-only"])
async def test_a_stripe_customer_met_again_unchanged_writes_nothing(stripe_company, named):
    """The second time Stripe gives the same customer the contact is as it was and the ledger
    holds no new event, for a customer with a name and for one Stripe knows by id only."""
    from celerp_contacts.services import upsert_contact_from_stripe

    co = stripe_company
    await turned_on(co)
    assert (await sync(co, "orders")).ok  # binds the company to its Stripe account
    cust = customer() if named else {"id": "cus_1", "object": "customer"}
    assert await upsert_contact_from_stripe(co.cid, cust, {}) == ("created", CID)
    first, n = (await _contacts(co))[CID], await _events(co, CID)
    assert first["contact_type"] == "customer" and first["name"] == ("Buyer Co" if named else "stripe:cus_1")

    assert await upsert_contact_from_stripe(co.cid, cust, {}) == ("noop", CID)
    assert (await _contacts(co))[CID] == first and await _events(co, CID) == n
