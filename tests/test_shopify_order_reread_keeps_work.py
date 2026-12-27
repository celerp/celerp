# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Reading a Shopify order again never undoes what a person did with its invoice in Celerp: goods
shipped stay shipped, a void invoice stays void and holds nothing. Where Shopify now says something
else about goods that left, no stock moves and one line asks a person to decide."""
from __future__ import annotations

import copy
import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy import select, update

import test_l10n_c_issue_entry_points as g
from l10n_c_support import data_dir  # noqa: F401
from l10n_compliance_support import zz_modules  # noqa: F401
from migration_support import maker, real_client, real_engine  # noqa: F401

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("zz_modules", "data_dir")]

LINES = (("gid://shopify/LineItem/61", "701", "TEE-S"), ("gid://shopify/LineItem/62", "702", "CAP-S"))
_plain_node = g._shopify_node


def _order(quantity: int = 2, restocked: int = 0, **fields) -> dict:
    """``quantity`` tees and one cap, 50.00 each."""
    refunded = f"{50 * restocked}.00"
    refund = {"restocked": restocked, "total_refunded": refunded, "total_received": "150.00",
              "total_outstanding": "0.00", "current_total_price": f"{150 - 50 * restocked}.00",
              "financial_status": "partially_refunded"} if restocked else {}
    return {"id": 9001, "name": "#9001", "financial_status": "pending", "currency": "USD",
            "total_price": f"{50 * (quantity + 1)}.00",
            "line_items": [{"title": "Tee", "quantity": quantity, "price": "50.00"},
                           {"title": "Cap", "quantity": 1, "price": "50.00"}], **refund, **fields}


ORDERS = {
    "unchanged": _order(),
    "paid": _order(financial_status="paid"),
    "restocked_whole": _order(restocked=2),
    "restocked_part": _order(restocked=1),
    "quantity_up": _order(3),
    "quantity_down": _order(1),
}
# What a person did before the order is read again. Part shipped: the tees left and the cap is
# still held.
OUT = ("shipped", "part_shipped", "credited", "returned")


# When the order was placed: after the products it sells were linked.
PLACED = "2099-01-01T00:00:00Z"


def _node(order: dict) -> dict:
    node = {**_plain_node(order), "createdAt": PLACED}
    for line, (line_id, product, sku) in zip(node["lineItems"]["nodes"], LINES):
        line.update({"id": line_id, "sku": sku, "variant": {
            "legacyResourceId": f"{product}1", "product": {"legacyResourceId": product}}})
    if order.get("restocked"):
        node["refunds"] = [{"legacyResourceId": "9101", "refundLineItems": {"nodes": [
            {"quantity": order["restocked"], "restockType": "RETURN", "lineItem": {"id": LINES[0][0]}}],
            "pageInfo": {"hasNextPage": False}}}]
    return node


async def _invoiced(client, engine, monkeypatch, governed: bool) -> tuple[dict, dict]:
    """The order imported as an invoice that holds 2 of 5 tees and 1 of 5 caps."""
    from celerp.models.accounting import UserCompany
    from celerp.models.projections import Projection
    from celerp_inventory.services import upsert_external_product
    from tax_money_support import company

    monkeypatch.setattr(g, "_shopify_node", _node)
    monkeypatch.setattr(g, "SHOPIFY_ORDER", ORDERS["unchanged"])
    if governed:
        auth = await g._governed_company(client, engine)
    else:
        async with maker(engine)() as s:
            auth = await company(s, "USD")
            # The draw posts in the owner's name, and every company has one.
            await s.execute(update(UserCompany).where(UserCompany.company_id == auth["company_id"]).values(role="owner"))
            await s.commit()
    cid = uuid.UUID(str(auth["company_id"]))
    now = datetime.now(timezone.utc)
    for _line, product, sku in LINES:
        _, root = await upsert_external_product(
            str(cid), platform="shopify", product_id=product, variation_id=f"{product}1", sku=sku, name=sku,
            link_fields={"sync_enabled": True})
        async with maker(engine)() as s:
            s.add(Projection(
                company_id=cid, entity_id=f"item:lot-{product}", entity_type="item", version=1, created_at=now,
                updated_at=now, state={
                    "sku": sku, "name": sku, "quantity": 5, "status": "available", "sell_by": "piece", "lot": True,
                    "parent_item_id": root, "cost_price": 10.0, "inventory_account_code": "1130-P",
                    "allow_splitting": True}))
            await s.commit()
    if governed:
        await g._shop_order_issued(client, engine, monkeypatch, auth)
        await g._accept()
    else:
        run = await g._sync_orders(monkeypatch, auth, "shopify", [ORDERS["unchanged"]])
        assert run.errors is None and run.attention == [], run
    [invoice] = await g._docs(engine, auth)
    assert ("reserved", 2.0) in _lots(await _records(engine, auth))
    return auth, invoice


async def _post(client, auth, path: str, body: dict) -> dict:
    r = await client.post(path, headers=auth["headers"], json=body)
    assert r.status_code == 200, r.text
    return r.json()


async def _worked(client, engine, auth, invoice: dict, state: str) -> None:
    """What a person did with the invoice before the order is read again."""
    doc, (tee, cap) = invoice["entity_id"], invoice["line_items"]
    if state == "held":
        return
    if state == "void":
        await _post(client, auth, f"/docs/{doc}/void", {"reason": "entered twice"})
        await g._accept()
        return
    if state == "released":
        await _post(client, auth, f"/docs/{doc}/reserve-lines",
                    {"line_ids": [tee["line_id"], cap["line_id"]], "new_status": "available"})
        return
    if not invoice.get("legal_facts"):
        await _post(client, auth, f"/docs/{doc}/finalize", {})
    await _post(client, auth, f"/docs/{doc}/fulfill-lines",
                {"line_ids": [tee["line_id"]] + ([] if state == "part_shipped" else [cap["line_id"]])})
    if state in ("credited", "returned"):
        note = (await _post(client, auth, "/docs", {
            "doc_type": "credit_note", "original_doc_id": doc, "contact_id": invoice.get("contact_id"),
            "ref_id": f"CN-{uuid.uuid4().hex[:6]}", "total": 100.0,
            "line_items": [{"sku": tee["sku"], "name": "Tee", "quantity": 2, "unit_price": 50.0}]}))["id"]
        await _post(client, auth, f"/docs/{note}/finalize", {})
        await g._accept()
    if state == "returned":
        await _post(client, auth, f"/docs/{note}/receive-return", {
            "items": [{"sku": tee["sku"], "item_id": tee["item_id"], "quantity": 2}],
            "idempotency_key": f"ret-{uuid.uuid4()}"})


async def _records(engine, auth) -> dict[str, dict]:
    """Every item and journal entry of the company, by id."""
    from celerp.models.projections import Projection

    async with maker(engine)() as s:
        rows = (await s.execute(select(Projection).where(
            Projection.company_id == auth["company_id"],
            Projection.entity_type.in_(("item", "journal_entry"))))).scalars().all()
    return {r.entity_id: r.state for r in rows}


def _lots(records: dict[str, dict]) -> list[tuple[str, float]]:
    return sorted((s["status"], float(s["quantity"])) for s in records.values() if s.get("lot"))


async def _read_again(engine, auth, monkeypatch, order: str, attention: list[dict] | None = None) -> tuple[dict, dict, list[dict], dict]:
    """(records before, records after, what waits for a person, the invoice) of one more sync."""
    [invoice] = [d for d in await g._docs(engine, auth) if d["doc_type"] == "invoice"]
    before = await _records(engine, auth)
    run = await g._sync_orders(monkeypatch, auth, "shopify", [copy.deepcopy(ORDERS[order])],
                               attention=attention)
    assert run.errors is None, run
    [after] = [d for d in await g._docs(engine, auth) if d["doc_type"] == "invoice"]
    return before, await _records(engine, auth), run.attention or [], {"before": invoice, "after": after}


governed_or_not = pytest.mark.parametrize("governed", [False, True], ids=["ordinary", "tax_authority"])
every_order = pytest.mark.parametrize("order", list(ORDERS))


@governed_or_not
@every_order
@pytest.mark.parametrize("state", OUT)
async def test_goods_that_left_stay_as_a_person_left_them(real_client, real_engine, monkeypatch, state, order, governed):
    auth, invoice = await _invoiced(real_client, real_engine, monkeypatch, governed)
    await _worked(real_client, real_engine, auth, invoice, state)
    before, after, waiting, _doc = await _read_again(real_engine, auth, monkeypatch, order)
    if not (governed and order == "paid"):  # the payment is an entry of its own
        assert after == before
    assert _lots(after) == _lots(before)
    if governed:
        # The issued invoice itself waits for a person whenever the order no longer matches it.
        assert len(waiting) == (order not in ("unchanged", "paid")), waiting
        return
    # The invoice is a person's: whatever the order changed is one line about the order.
    assert len(waiting) == (order != "unchanged"), waiting


@governed_or_not
@every_order
async def test_a_void_invoice_stays_void_and_holds_nothing(real_client, real_engine, monkeypatch, order, governed):
    auth, invoice = await _invoiced(real_client, real_engine, monkeypatch, governed)
    await _worked(real_client, real_engine, auth, invoice, "void")
    before, after, waiting, doc = await _read_again(real_engine, auth, monkeypatch, order)
    assert after == before and doc["after"] == doc["before"] and doc["after"]["status"] == "void"
    if not governed:
        assert waiting == []


@governed_or_not
@every_order
async def test_goods_a_person_released_stay_released(real_client, real_engine, monkeypatch, order, governed):
    auth, invoice = await _invoiced(real_client, real_engine, monkeypatch, governed)
    await _worked(real_client, real_engine, auth, invoice, "released")
    before, after, _waiting, _doc = await _read_again(real_engine, auth, monkeypatch, order)
    assert _lots(after) == _lots(before)


@pytest.mark.parametrize("order, held, waits", [
    ("unchanged", 2, 0), ("paid", 2, 0), ("restocked_whole", 0, 0), ("restocked_part", 2, 1),
    ("quantity_up", 3, 0), ("quantity_down", 1, 0)])
async def test_goods_still_held_follow_the_order(real_client, real_engine, monkeypatch, order, held, waits):
    auth, _invoice = await _invoiced(real_client, real_engine, monkeypatch, False)
    _before, after, waiting, _doc = await _read_again(real_engine, auth, monkeypatch, order)
    lots = _lots(after)
    assert sum(q for status, q in lots if status == "reserved") == held + 1
    assert sum(q for _status, q in lots) == 10
    assert len(waiting) == waits, waiting


@every_order
async def test_goods_held_for_an_issued_invoice_stay_held(real_client, real_engine, monkeypatch, order):
    auth, _invoice = await _invoiced(real_client, real_engine, monkeypatch, True)
    before, after, waiting, _doc = await _read_again(real_engine, auth, monkeypatch, order)
    assert _lots(after) == _lots(before)
    assert len(waiting) == (order not in ("unchanged", "paid")), waiting


# What a person did in Celerp with the invoice of an order, before the order is read again.
PERSON = ["finalized", "shipped", "credited", "paid_part", "paid_whole", "draft", "edited_draft"]


async def _by_a_person(client, engine, auth, invoice: dict, state: str) -> None:
    doc = invoice["entity_id"]
    if state in ("shipped", "credited"):
        await _worked(client, engine, auth, invoice, state)
        return
    await _post(client, auth, f"/docs/{doc}/finalize", {})
    if state in ("paid_part", "paid_whole"):
        await _post(client, auth, f"/docs/{doc}/payment", {
            "amount": 40.0 if state == "paid_part" else 150.0, "payment_date": "2026-12-27", "bank_account": "1111"})
    if state in ("draft", "edited_draft"):
        await _post(client, auth, f"/docs/{doc}/revert-to-draft", {})
    if state == "edited_draft":
        from tax_money_support import patch_doc

        [now] = await g._docs(engine, auth)
        lines = [dict(li) for li in now["line_items"]]
        lines[1].update({"unit_price": 45.0, "line_total": 45.0})
        r = await patch_doc(client, auth, doc, "line_items", lines)
        assert r.status_code == 200, r.text


@pytest.mark.parametrize("order", ["unchanged", "paid", "quantity_up", "restocked_part", "restocked_whole"])
@pytest.mark.parametrize("state", PERSON)
async def test_an_invoice_a_person_worked_on_is_not_rewritten(real_client, real_engine, monkeypatch, state, order):
    """Its fields, journal, credit note and stock stay; what Shopify changed is one line that says
    what changed, kept by later syncs until a person marks it, and gone when nothing differs."""
    auth, invoice = await _invoiced(real_client, real_engine, monkeypatch, False)
    await _by_a_person(real_client, real_engine, auth, invoice, state)
    notes = [d for d in await g._docs(real_engine, auth) if d["doc_type"] == "credit_note"]
    before, after, waiting, doc = await _read_again(real_engine, auth, monkeypatch, order)
    assert doc["after"] == doc["before"]
    assert after == before
    # A payment Celerp holds already is no news.
    listed = order != "unchanged" and (state, order) != ("paid_whole", "paid")
    assert len(waiting) == listed, waiting
    if listed:
        [line] = waiting
        key = {"paid": "order_paid", "quantity_up": "order_lines_changed"}.get(order, "order_reversed")
        assert line["reason"]["message_key"] == f"connectors.attention_{key}", line
        assert (line["label"], line["doc_id"]) == ("#9001", invoice["entity_id"]), line
        if order == "quantity_up":
            assert "Tee: 2 → 3" in line["reason"]["message"] and "150.00 → 200.00 USD" in line["reason"]["message"], line
        if order == "paid":
            assert "0.00 USD" in line["reason"]["message"], line
        marked = line | {"reconciled": True}
        assert (await _read_again(real_engine, auth, monkeypatch, order, waiting))[2] == waiting
        assert (await _read_again(real_engine, auth, monkeypatch, order, [marked]))[2] == [marked]
        assert (await _read_again(real_engine, auth, monkeypatch, "unchanged", waiting))[2] == []
    assert [d for d in await g._docs(real_engine, auth) if d["doc_type"] == "credit_note"] == notes
    [last] = [d for d in await g._docs(real_engine, auth) if d["doc_type"] == "invoice"]
    assert last == doc["before"] and await _records(real_engine, auth) == before


async def test_a_refund_the_invoice_was_issued_with_is_no_change(real_client, real_engine, monkeypatch):
    """The order was refunded and read before a person issued its invoice: only a later refund is news."""
    auth, invoice = await _invoiced(real_client, real_engine, monkeypatch, False)
    await _read_again(real_engine, auth, monkeypatch, "restocked_part")
    await _post(real_client, auth, f"/docs/{invoice['entity_id']}/finalize", {})
    _b, _a, waiting, doc = await _read_again(real_engine, auth, monkeypatch, "restocked_part")
    assert doc["after"] == doc["before"]
    assert [w for w in waiting if not w.get("stock_draw")] == []
    _b, _a, waiting, _doc = await _read_again(real_engine, auth, monkeypatch, "restocked_whole")
    assert [w["reason"]["message_key"] for w in waiting if not w.get("stock_draw")] == ["connectors.attention_order_reversed"]


@pytest.mark.parametrize("order", ["unchanged", "quantity_up"])
async def test_a_draft_awaiting_issue_keeps_a_persons_edit(real_client, real_engine, monkeypatch, order):
    """Under a tax authority obligation: an order whose issue was refused waits as a draft, a
    person corrects a price on it, and the order is read again."""
    from celerp.compliance import credentials
    from tax_money_support import patch_doc

    readable = credentials.readable_handle

    async def unreadable(*args, **kwargs):
        return None

    auth = await g._governed_company(real_client, real_engine)
    monkeypatch.setattr(credentials, "readable_handle", unreadable)
    await g._sync_orders(monkeypatch, auth, "shopify", [copy.deepcopy(ORDERS["unchanged"])])
    [draft] = await g._docs(real_engine, auth)
    assert draft["status"] == "draft"
    lines = [dict(li) for li in draft["line_items"]]
    lines[1].update({"unit_price": 45.0, "line_total": 45.0})
    assert (await patch_doc(real_client, auth, draft["entity_id"], "line_items", lines)).status_code == 200
    [edited] = await g._docs(real_engine, auth)
    run = await g._sync_orders(monkeypatch, auth, "shopify", [copy.deepcopy(ORDERS[order])])
    [after] = await g._docs(real_engine, auth)
    assert after == edited and run.errors is None, run
    changes = [w for w in run.attention if w.get("signature")]
    assert [w["reason"]["message_key"] for w in changes] == (
        ["connectors.attention_order_lines_changed"] if order == "quantity_up" else []), run
    monkeypatch.setattr(credentials, "readable_handle", readable)
