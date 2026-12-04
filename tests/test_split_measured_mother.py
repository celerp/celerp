"""A split that re-weighs what is left of a weight-sold lot keeps the measurement.

On a lot sold by a weight unit the quantity IS the net weight, so a measured mother weight
that differs from what the split leaves is a stock count: it is recorded as the same
quantity and value change, journal and event as POST /items/{id}/adjust, and the mother
holds the measured amount, never the calculated one."""
from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select

from celerp.models.ledger import LedgerEntry
from celerp.models.projections import Projection
from gl_support import gl_totals
from test_helpers import company_auth

SKU = "DEMO-COL-002"   # gemstones demo: a 38.60 ct tourmaline parcel sold by the carat


async def _demo_parcel(session) -> tuple[dict, str]:
    from celerp.services.demo import seed_demo_items

    auth = await company_auth(session, uuid.uuid4(), uuid.uuid4())
    await seed_demo_items(session, auth["company_id"], auth["user_id"], vertical="gemstones")
    await session.commit()
    rows = (await session.execute(select(Projection).where(
        Projection.company_id == auth["company_id"], Projection.entity_type == "item"))).scalars().all()
    return auth, next(r.entity_id for r in rows if r.state.get("sku") == SKU)


async def _item(client, auth, item_id) -> dict:
    r = await client.get(f"/items/{item_id}", headers=auth["headers"])
    assert r.status_code == 200, r.text
    return r.json()


def _without_split_children(gl: dict[str, float]) -> dict[str, float]:
    return {k: v for k, v in gl.items() if v}


async def test_a_measured_mother_weight_is_kept_as_a_stock_count(client, session):
    """Split 4 ct off the 38.60 ct parcel and re-weigh the rest at 33 ct: the mother holds
    33 ct (quantity and net weight), recorded exactly as a count of the 34.60 ct the split
    leaves to 33 ct through POST /adjust on a twin parcel."""
    measured, twin = await _demo_parcel(session), await _demo_parcel(session)
    (auth, parcel), (twin_auth, twin_parcel) = measured, twin
    child = {"sku": f"{SKU}.1", "quantity": 4.0, "weight": 4.0}

    r = await client.post(f"/items/{parcel}/split", headers=auth["headers"],
                          json={"children": [child], "mother_weight": 33.0})
    assert r.status_code == 200, r.text
    state = await _item(client, auth, parcel)
    assert (state["quantity"], state.get("weight")) == (33.0, 33.0), state

    r = await client.post(f"/items/{twin_parcel}/split", headers=twin_auth["headers"], json={"children": [child]})
    assert r.status_code == 200, r.text
    r = await client.post(f"/items/{twin_parcel}/adjust", headers=twin_auth["headers"], json={"new_qty": 33.0})
    assert r.status_code == 200, r.text
    assert (await _item(client, twin_auth, twin_parcel))["quantity"] == 33.0

    counts = (await session.execute(select(LedgerEntry.data).where(
        LedgerEntry.company_id == auth["company_id"], LedgerEntry.entity_id == parcel,
        LedgerEntry.event_type == "item.quantity.adjusted"))).scalars().all()
    assert any(float(d.get("new_qty")) == 33.0 for d in counts), counts
    assert (await gl_totals(session, auth["company_id"])) == (await gl_totals(session, twin_auth["company_id"]))


async def test_a_measured_mother_weight_and_a_different_mother_quantity_are_refused(client, session):
    """Sold by the carat, the mother's quantity and weight are one measurement: two
    different values are refused naming the field, and nothing changes."""
    auth, parcel = await _demo_parcel(session)
    r = await client.post(f"/items/{parcel}/split", headers=auth["headers"],
                          json={"children": [{"sku": f"{SKU}.1", "quantity": 4.0}],
                                "mother_qty": 34.0, "mother_weight": 33.0})
    assert r.status_code == 422, r.text
    assert (await _item(client, auth, parcel))["quantity"] == 38.6


async def test_the_split_preview_and_the_split_read_one_mother_weight(client, session):
    """The remaining weight the preview leads to is the split's own: confirming it needs
    no amount permission, and the mother ends at exactly that weight."""
    auth, parcel = await _demo_parcel(session)
    preview = (await client.get(f"/items/{parcel}/split-preview", headers=auth["headers"])).json()
    remaining = round(preview["parent_weight"] - 4.0, preview["weight_decimals"])
    r = await client.post(f"/items/{parcel}/split", headers=auth["headers"],
                          json={"children": [{"sku": f"{SKU}.1", "quantity": 4.0, "weight": 4.0}],
                                "mother_weight": remaining})
    assert r.status_code == 200, r.text
    state = await _item(client, auth, parcel)
    assert (state["quantity"], state.get("weight")) == (remaining, remaining), state
