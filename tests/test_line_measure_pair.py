"""A document line's weight and its unit are one measurement.

A weight recorded on the line keeps its own unit wherever the line is read (the print and
the Lists weight total alike); only a line with no weight of its own derives one, from its
quantity when it is sold by weight or from its whole lot. Built on the gemstones demo."""
from __future__ import annotations

import copy

import pytest

from celerp.models.projections import Projection
from test_list_weight_print_rule import _items, _table_row
from test_tax_acceptance_matrix import _demo_company


async def _carat_lot(client, session) -> tuple[dict, dict]:
    from celerp.services.demo import seed_demo_items

    auth, _ = await _demo_company(client, session, "USD")
    await seed_demo_items(session, auth["company_id"], auth["user_id"], vertical="gemstones")
    await session.flush()
    items = _items((await client.get("/items?limit=200", headers=auth["headers"])).json())
    return auth, next(i for i in items if i["sku"] == "DEMO-COL-002")


async def _quotation(client, auth, lot, **line) -> str:
    r = await client.post("/lists", headers=auth["headers"], json={"list_type": "quotation", "line_items": [
        {"item_id": lot.get("entity_id") or lot.get("id"), "sku": lot["sku"], "name": lot["name"],
         "quantity": 10.0, "unit": "carat", "unit_price": 10, **line}]})
    assert r.status_code == 200, r.text
    return r.json()["id"]


async def _printed_line(session, auth, list_id: str) -> dict:
    from celerp_docs.routes_share import _enrich_share_lines

    session.expire_all()
    row = await session.get(Projection, (auth["company_id"], list_id))
    state = {"doc_type": "list", **copy.deepcopy(row.state)}
    await _enrich_share_lines(session, auth["company_id"], state)
    return state["line_items"][0]


async def test_a_recorded_weight_keeps_its_own_unit(client, session):
    """10 ct of a carat-sold parcel whose line records 2 g prints and totals 2 g, never 2 ct."""
    auth, lot = await _carat_lot(client, session)
    list_id = await _quotation(client, auth, lot, weight=2.0, weight_unit="gram")
    line = await _printed_line(session, auth, list_id)
    assert (line["weight"], line["weight_unit"]) == (2.0, "gram"), line
    row = await _table_row(client, auth["headers"], list_id)
    assert (row["total_weight"], row["weight_unit"]) == (pytest.approx(2.0), "gram"), row


async def test_a_line_without_a_weight_weighs_its_quantity(client, session):
    """With no weight of its own, the carat-sold line weighs its 10 ct."""
    auth, lot = await _carat_lot(client, session)
    list_id = await _quotation(client, auth, lot)
    line = await _printed_line(session, auth, list_id)
    assert (line["weight"], line["weight_unit"]) == (10.0, "carat"), line
    row = await _table_row(client, auth["headers"], list_id)
    assert (row["total_weight"], row["weight_unit"]) == (pytest.approx(10.0), "carat"), row
