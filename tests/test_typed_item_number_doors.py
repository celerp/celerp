"""An item number sent as text (a field edit, a split child's pieces, a search term) is read by the
one money reader: 12_50, an exponent, a non-finite word or a full-width digit is refused naming the
field (or matches nothing in a search), never read as another number; 1,250 is 1250."""
from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select

from celerp.models.projections import Projection
from celerp.services.money import money_number
from celerp_inventory.routes import query_match_reasons

HOSTILE = ["12_50", "nan", "inf", "-Infinity", "1e3", "12 50", "abc", "５"]


async def _headers(client) -> dict:
    r = await client.post("/auth/register", json={
        "company_name": "Typed Co", "email": f"typed-{uuid.uuid4().hex[:8]}@example.com",
        "name": "Owner", "password": "pwvalid1"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


async def _item(client, headers, **extra) -> str:
    r = await client.post("/items", json={"sku": f"T-{uuid.uuid4().hex[:6]}", "name": "Bag", "quantity": 10,
                                          "sell_by": "piece", **extra}, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()["id"]


async def _state(session, eid: str) -> dict:
    row = (await session.execute(select(Projection).where(Projection.entity_id == eid))).scalar_one()
    await session.refresh(row)
    return row.state


@pytest.mark.parametrize("text", ["５", "١٢", "๑๒", "12_50", "1e3"])
def test_the_one_reader_refuses_a_digit_it_does_not_print(text):
    assert money_number(text) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["quantity", "weight"])
async def test_an_item_number_edit_sent_as_text_that_is_no_number_is_refused(client, session, field):
    headers = await _headers(client)
    eid = await _item(client, headers)
    for text in HOSTILE:
        r = await client.patch(f"/items/{eid}", json={"fields_changed": {field: {"old": None, "new": text}}},
                               headers=headers)
        assert r.status_code == 422, (text, r.text)
        assert r.json()["detail"]["message_key"] == "inventory.err_price_not_number", (text, r.text)
    assert (await _state(session, eid)).get("quantity") == 10


@pytest.mark.asyncio
async def test_an_item_number_edit_is_read_as_written(client, session):
    headers = await _headers(client)
    eid = await _item(client, headers)
    r = await client.patch(f"/items/{eid}", json={"fields_changed": {"quantity": {"old": 10, "new": "1,250"}}},
                           headers=headers)
    assert r.status_code == 200, r.text
    assert (await _state(session, eid))["quantity"] == 1250


@pytest.mark.asyncio
async def test_a_split_child_pieces_sent_as_text_that_is_no_number_is_refused(client, session):
    headers = await _headers(client)
    eid = await _item(client, headers, status="available", allow_splitting=True, attributes={"pieces": 10})
    for text in HOSTILE:
        r = await client.post(f"/items/{eid}/split", headers=headers,
                              json={"children": [{"quantity": 2, "attributes": {"pieces": text}}]})
        assert r.status_code == 422, (text, r.text)
    assert (await _state(session, eid))["quantity"] == 10


@pytest.mark.parametrize("q", ["12_50", "1e3", "nan", "inf", "１２５０", "１-２０００"])
def test_a_search_number_is_read_by_the_one_reader(q):
    assert query_match_reasons({"sku": "X", "quantity": 1250}, q) is None


@pytest.mark.parametrize("q", ["1250", "1000-2000"])
def test_a_search_number_still_matches_as_written(q):
    assert query_match_reasons({"sku": "X", "quantity": 1250}, q) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("pieces", [2.5, "2.5", 0.5])
async def test_a_split_child_count_that_is_not_whole_is_refused_never_rounded(client, session, pieces):
    # One boundary (_to_int_pieces) for every split: a part of 2.5 pieces is refused, never stored as
    # 2.5 while conservation counts 2, so mother + parts can never exceed the parcel.
    headers = await _headers(client)
    eid = await _item(client, headers, sell_by="carat", status="available", allow_splitting=True,
                      attributes={"pieces": 5})
    r = await client.post(f"/items/{eid}/split", headers=headers,
                          json={"children": [{"quantity": 2, "attributes": {"pieces": pieces}}]})
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["message_key"] == "inventory.split_pieces_not_whole", r.text
    state = await _state(session, eid)
    assert state["quantity"] == 10 and state["attributes"]["pieces"] == 5


@pytest.mark.asyncio
async def test_a_whole_split_keeps_every_piece(client, session):
    headers = await _headers(client)
    eid = await _item(client, headers, sell_by="carat", status="available", allow_splitting=True,
                      attributes={"pieces": 5})
    r = await client.post(f"/items/{eid}/split", headers=headers,
                          json={"children": [{"quantity": 2, "attributes": {"pieces": "2.0"}}]})
    assert r.status_code == 200, r.text
    child = await _state(session, r.json()["children"][0]["id"])
    mother = await _state(session, eid)
    assert child["attributes"]["pieces"] == 2 and isinstance(child["attributes"]["pieces"], int)
    assert mother["attributes"]["pieces"] + child["attributes"]["pieces"] == 5


def _count_models():
    from celerp_docs.routes import RevertLinesRequest
    from celerp_inventory.routes import SplitChild, TransformBody
    base = {"child_sku": "S", "child_category": "C", "child_sell_by": "carat", "child_quantity": 1}
    return [(SplitChild, lambda v: {"quantity": 1, "pieces": v}, lambda m: m.pieces),
            (TransformBody, lambda v: {**base, "child_pieces": v}, lambda m: m.child_pieces),
            (RevertLinesRequest, lambda v: {"pieces": {"line-1": v}}, lambda m: m.pieces["line-1"])]


@pytest.mark.parametrize("text", ["12_50", "1_0.5", "nan", "inf", "1e3", "abc", "５", "2.5", 2.5, "-1"])
def test_a_count_field_refuses_text_that_is_no_whole_count(text):
    # SplitChild.pieces, TransformBody.child_pieces and a revert's pieces are WholeCount: read through
    # money's one reader, so JSON text "12_50" is refused, never read as 1250 as a plain int reads it.
    from pydantic import ValidationError
    for model, body, _pick in _count_models():
        with pytest.raises(ValidationError):
            model(**body(text))


@pytest.mark.parametrize("text,count", [("12", 12), (" 7 ", 7), ("1,250", 1250), (3, 3), ("3.0", 3)])
def test_a_count_field_reads_a_whole_count_as_written(text, count):
    for model, body, pick in _count_models():
        assert pick(model(**body(text))) == count
