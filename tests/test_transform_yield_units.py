"""A transform's weight record compares like with like.

The mother's weight before is her net weight as her item page shows it (a lot sold by a
weight unit weighs its quantity), and the yield difference is recorded only between the
mother's weight and a child weight measured in the same unit: Celerp holds no conversion
between weight units, so a child weighed in another unit records no difference rather
than a wrong one."""
from __future__ import annotations

import pytest

from test_split_measured_mother import _demo_parcel

ROUGH = "DEMO-RGH-001"   # gemstones demo: a 64 ct rough ruby parcel sold by the carat


async def _transform(client, session, **child) -> dict:
    auth, mother = await _demo_parcel(session, ROUGH)
    r = await client.post(f"/items/{mother}/transform", headers=auth["headers"], json={
        "child_sku": f"{ROUGH}-CUT", "child_category": "cut_gemstone", **child})
    assert r.status_code == 200, r.text
    r = await client.get("/ledger", headers=auth["headers"],
                         params={"entity_id": mother, "event_type": "item.transform", "limit": 10})
    assert r.status_code == 200, r.text
    return r.json()["items"][0]["data"]


async def test_a_child_weighed_in_another_unit_records_no_difference(client, session):
    """64 ct of rough cut into a child sold by the gram and weighed at 12.8 g: no -
    a 51.2 "ct" loss would compare carats with grams."""
    d = await _transform(client, session, child_sell_by="gram", child_quantity=12.8,
                         child_weight=12.8, child_weight_unit="gram")
    assert (d["weight_before"], d["weight_unit"], d["delta"]) == (64.0, "carat", None), d


async def test_a_child_weighed_in_the_mothers_unit_records_the_loss(client, session):
    """64 ct of rough cut into 60 ct sold by the carat: a 4 ct loss, against the mother's
    64 ct net weight."""
    d = await _transform(client, session, child_sell_by="carat", child_quantity=60.0,
                         child_weight=60.0, child_weight_unit="carat")
    assert (d["weight_before"], d["weight_after"], d["weight_unit"], d["delta"]) == (64.0, 0, "carat", 4.0), d


async def test_a_yield_weighed_without_a_unit_is_in_the_mothers_unit(client, session):
    """A child weight with no unit measures the yield in the mother's unit: 64 ct into
    pieces whose yield weighs 50 ct is a 14 ct loss."""
    d = await _transform(client, session, child_sell_by="piece", child_quantity=3, child_weight=50.0)
    assert (d["weight_before"], d["weight_unit"], d["delta"]) == (64.0, "carat", 14.0), d
