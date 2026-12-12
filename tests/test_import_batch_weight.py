# The raw batch-import door (/items/import/batch: the CIF importer's item.snapshot shape, agents,
# the migration sink) holds an item sold by a weight unit to the same weight answer as the CSV
# door and the item page (units.net_weight_refusal): a weight measured in another weight unit is
# refused naming the field, never stored relabelled (2 gram as 2 carat) or replaced (as 10 carat).
import pytest
from celerp.models.projections import Projection

pytestmark = pytest.mark.asyncio


async def _post(client, auth, eid, event_type, data, key):
    return await client.post("/items/import/batch", headers=auth["headers"], json={"records": [{
        "entity_id": eid, "event_type": event_type, "data": data, "source": "cif", "idempotency_key": key}]})


async def _state(session, auth, eid):
    session.expire_all()
    row = await session.get(Projection, (auth["company_id"], eid))
    return None if row is None else row.state


@pytest.mark.parametrize("event_type", ["item.snapshot", "item.created"])
@pytest.mark.parametrize("qty", [None, 10])
async def test_a_born_gram_weight_on_a_carat_item_is_refused_naming_the_unit(client, auth, session, event_type, qty):
    eid = f"item:cif-{event_type}-{qty}"
    data = {"sku": f"CIF-{event_type}-{qty}", "name": "Ruby", "sell_by": "carat", "weight": "2",
            "weight_unit": "gram", "status": "available", **({"quantity": qty} if qty is not None else {})}
    r = await _post(client, auth, eid, event_type, data, f"cif:{eid}")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["created"] == 0, body
    assert "inventory.err_weight_is_quantity" in r.text, body
    assert await _state(session, auth, eid) is None


async def test_a_born_weight_in_the_sell_unit_is_stored_as_given(client, auth, session):
    eid = "item:cif-same-unit"
    data = {"sku": "CIF-SAME", "name": "Ruby", "sell_by": "carat", "quantity": 4, "weight": "4",
            "weight_unit": "carat", "status": "available"}
    r = await _post(client, auth, eid, "item.snapshot", data, f"cif:{eid}")
    assert r.json()["created"] == 1, r.text
    state = await _state(session, auth, eid)
    assert (float(state["quantity"]), float(state["weight"]), state["weight_unit"]) == (4.0, 4.0, "carat")


async def test_a_patch_giving_a_gram_weight_to_a_carat_item_is_refused_and_the_item_kept(client, auth, session):
    eid = "item:cif-patched"
    born = {"sku": "CIF-P", "name": "Ruby", "sell_by": "carat", "quantity": 10, "status": "available"}
    assert (await _post(client, auth, eid, "item.snapshot", born, f"cif:{eid}")).json()["created"] == 1
    r = await _post(client, auth, eid, "item.patched", {"weight": "2", "weight_unit": "gram"}, f"cif:{eid}:p")
    assert r.status_code == 200, r.text
    assert "inventory.err_weight_is_quantity" in r.text, r.json()
    state = await _state(session, auth, eid)
    assert (float(state["quantity"]), float(state["weight"]), state["weight_unit"]) == (10.0, 10.0, "carat")
