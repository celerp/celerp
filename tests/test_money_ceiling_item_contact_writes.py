"""A money figure past what the books store (money.MAX_AMOUNT) is refused where an item or a
contact write takes it in, in money's words, and nothing is stored: an item edit of any price
or cost, an item import record, and a contact's credit limit. The figure one unit under the
bound is still taken."""
from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select

from celerp.models.projections import Projection
from celerp.services.money import MAX_AMOUNT

PAST = [5e15, "5000000000000000", float(MAX_AMOUNT)]
UNDER = float(MAX_AMOUNT - 1)
# Every price key form an item write can carry: the named prices, a list's key, a list's own
# name (read directly as a price), the goods cost and a price held in attributes.
PRICE_FIELDS = ["retail_price", "wholesale_price", "vip_price", "Retail", "cost_total"]


async def _headers(client) -> dict:
    r = await client.post("/auth/register", json={
        "company_name": "Ceiling Co", "email": f"ceil-{uuid.uuid4().hex[:8]}@example.com",
        "name": "Owner", "password": "pwvalid1"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


async def _item(client, headers, **extra) -> str:
    r = await client.post("/items", json={"sku": f"C-{uuid.uuid4().hex[:6]}", "name": "Bag", "quantity": 1,
                                          "sell_by": "piece", "retail_price": 10, **extra}, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()["id"]


async def _state(session, eid: str) -> dict | None:
    row = (await session.execute(select(Projection).where(Projection.entity_id == eid))).scalar_one_or_none()
    if row is None:
        return None
    await session.refresh(row)
    return row.state


def _past_ceiling(r) -> None:
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["message_key"] == "money.err_amount_too_large", r.text


@pytest.mark.asyncio
@pytest.mark.parametrize("field", PRICE_FIELDS)
async def test_an_item_edit_past_the_ceiling_is_refused_and_nothing_stored(client, session, field):
    headers = await _headers(client)
    eid = await _item(client, headers)
    before = await _state(session, eid)
    for value in PAST:
        r = await client.patch(f"/items/{eid}", json={"fields_changed": {field: {"old": None, "new": value}}},
                               headers=headers)
        _past_ceiling(r)
        assert await _state(session, eid) == before, value
    r = await client.patch(f"/items/{eid}", json={"fields_changed": {field: {"old": None, "new": UNDER}}},
                           headers=headers)
    assert r.status_code == 200, r.text


@pytest.mark.asyncio
async def test_an_item_edit_of_a_price_in_attributes_past_the_ceiling_is_refused(client, session):
    headers = await _headers(client)
    eid = await _item(client, headers)
    before = await _state(session, eid)
    r = await client.patch(f"/items/{eid}", headers=headers, json={
        "fields_changed": {"attributes": {"old": {}, "new": {"retail_price": 5e15}}}})
    _past_ceiling(r)
    assert await _state(session, eid) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("extra", [{"Retail": 5e15}, {"attributes": {"wholesale_price": 5e15}}])
async def test_a_new_item_with_a_price_past_the_ceiling_is_refused(client, session, extra):
    headers = await _headers(client)
    sku = f"N-{uuid.uuid4().hex[:6]}"
    r = await client.post("/items", json={"sku": sku, "name": "New", "quantity": 1, "sell_by": "piece", **extra},
                          headers=headers)
    _past_ceiling(r)
    rows = (await session.execute(select(Projection).where(Projection.entity_type == "item"))).scalars().all()
    assert not [p for p in rows if (p.state or {}).get("sku") == sku]


def _record(event_type: str, entity_id: str, data: dict) -> dict:
    return {"entity_id": entity_id, "event_type": event_type, "source": "csv",
            "idempotency_key": uuid.uuid4().hex, "data": data}


@pytest.mark.asyncio
@pytest.mark.parametrize("field", PRICE_FIELDS)
async def test_an_item_import_record_past_the_ceiling_is_refused_and_nothing_stored(client, session, field):
    headers = await _headers(client)
    new_id = f"item:{uuid.uuid4()}"
    r = await client.post("/items/import/batch", headers=headers, json={"records": [_record(
        "item.created", new_id, {"name": "Imp", "sku": f"I-{uuid.uuid4().hex[:6]}", "sell_by": "piece",
                                 "quantity": 1, field: "5000000000000000"})]})
    assert r.status_code == 200, r.text
    assert r.json()["created"] == 0 and r.json()["errors"], r.text
    assert await _state(session, new_id) is None

    eid = await _item(client, headers)
    before = await _state(session, eid)
    r = await client.post("/items/import/batch", headers=headers, json={"upsert": True, "records": [_record(
        "item.patched", eid, {field: 5e15})]})
    assert r.status_code == 200, r.text
    assert r.json()["updated"] == 0 and r.json()["errors"], r.text
    assert await _state(session, eid) == before

    under_id = f"item:{uuid.uuid4()}"
    r = await client.post("/items/import/batch", headers=headers, json={"records": [_record(
        "item.created", under_id, {"name": "Imp", "sku": f"U-{uuid.uuid4().hex[:6]}", "sell_by": "piece",
                                   "quantity": 1, field: UNDER})]})
    assert r.status_code == 200 and r.json()["created"] == 1, r.text


@pytest.mark.asyncio
async def test_a_contact_credit_limit_past_the_ceiling_is_refused_and_nothing_stored(client, session):
    headers = await _headers(client)
    r = await client.post("/crm/contacts", json={"name": "Buyer"}, headers=headers)
    assert r.status_code == 200, r.text
    cid = r.json()["id"]
    before = await _state(session, cid)
    for value in PAST:
        r = await client.patch(f"/crm/contacts/{cid}", headers=headers,
                               json={"fields_changed": {"credit_limit": {"old": None, "new": value}}})
        _past_ceiling(r)
        assert await _state(session, cid) == before, value
    r = await client.patch(f"/crm/contacts/{cid}", headers=headers,
                           json={"fields_changed": {"credit_limit": {"old": None, "new": UNDER}}})
    assert r.status_code == 200, r.text


@pytest.mark.asyncio
@pytest.mark.parametrize("line", [{"quantity": 1, "unit_cost": 1e15}, {"quantity": 1, "unit_cost": "5000000000000000"},
                                  {"quantity": 1e20, "unit_cost": 1}])
async def test_a_typed_request_body_past_the_ceiling_is_refused_in_moneys_words(client, line):
    """A body whose schema types the figure (a return received into stock) refuses a figure past
    the bound as every other money door does, naming the figure, not as the validator's field list."""
    headers = await _headers(client)
    r = await client.post("/docs/doc:none/receive-return", headers=headers,
                          json={"items": [{"sku": "S", **line}], "idempotency_key": uuid.uuid4().hex})
    _past_ceiling(r)


@pytest.mark.asyncio
async def test_a_typed_request_body_with_unreadable_text_keeps_its_field_errors(client):
    headers = await _headers(client)
    r = await client.post("/docs/doc:none/receive-return", headers=headers,
                          json={"items": [{"sku": "S", "quantity": 1, "unit_cost": "1,5"}], "idempotency_key": "k"})
    assert r.status_code == 422 and r.json()["detail"][0]["loc"][-1] == "unit_cost", r.text


@pytest.mark.asyncio
@pytest.mark.parametrize("value", PAST)
async def test_a_document_line_price_past_the_ceiling_is_refused_in_moneys_words(client, value):
    """A line's typed field checked before a document is saved (refuse_malformed_input) refuses a
    price past the bound as money does, naming the figure, not as a field of the wrong type."""
    headers = await _headers(client)
    r = await client.post("/docs", headers=headers, json={"doc_type": "invoice", "line_items": [
        {"name": "A", "quantity": 1, "unit_price": value}]})
    _past_ceiling(r)


@pytest.mark.asyncio
@pytest.mark.parametrize("value", PAST)
async def test_a_document_edit_of_a_line_price_past_the_ceiling_is_refused_and_nothing_stored(client, session, value):
    from test_helpers import doc_version

    headers = await _headers(client)
    r = await client.post("/docs", headers=headers, json={"doc_type": "invoice", "line_items": [
        {"name": "A", "quantity": 1, "unit_price": 10}]})
    assert r.status_code == 200, r.text
    d = r.json()["id"]
    before = await _state(session, d)
    lines = [{**before["line_items"][0], "unit_price": value}]
    r = await client.patch(f"/docs/{d}", headers=headers, json={
        "expected_version": await doc_version(client, headers, d), "fields_changed": {"line_items": {"new": lines}}})
    _past_ceiling(r)
    assert await _state(session, d) == before
