# CLASS monetary representation: a figure Celerp works out from amounts it accepted is rounded
# exactly at any size those amounts can reach, and one the books cannot hold is refused by the
# storage check naming what it is, never a decimal InvalidOperation.
"""Two of the largest amounts the books take, multiplied, at each writer that works one out.

The decimal context rounds to 28 digits, so quantizing the product of two amounts near the bound
(about 1e30) to a currency's places raised InvalidOperation: a server error. Rounding widens to
the digits the result needs; storing it is refused by the storage check like any amount past the
bound, named by its label; reading it (valuation) shows it."""
from __future__ import annotations

import uuid
from decimal import Decimal, InvalidOperation

import pytest
from fastapi import HTTPException

from celerp.services.money import (EXCHANGE_RATE_DP, document_line_amount, round_exchange_rate, round_money, round_rate,
                                   to_base)
from celerp.services.pricing import inject_derived_prices

M = Decimal("999999999999999")   # the largest whole amount below MAX_AMOUNT
PRODUCT = M * M


def _refusal(call) -> dict:
    with pytest.raises(HTTPException) as refused:
        call()
    assert refused.value.status_code == 422, refused.value.detail
    return refused.value.detail


def test_rounding_a_product_of_two_amounts_at_the_bound_is_exact():
    assert round_money(PRODUCT, "USD") == PRODUCT
    half = Decimal("123456789012345678901234567890.005")   # 33 digits: a literal, never context-rounded
    assert round_money(half, "USD") == Decimal("123456789012345678901234567890.01")
    assert round_rate(PRODUCT, "USD") == PRODUCT
    assert round_exchange_rate(PRODUCT) == PRODUCT and round_exchange_rate(PRODUCT).as_tuple().exponent == -EXCHANGE_RATE_DP


def test_a_figure_past_every_stored_float_reads_as_not_a_number_never_spelled_out():
    # Every finite figure a stored float holds rounds (an older release stored any of them); only
    # text past the largest float, never a stored amount, is no number to the readers that round
    # it (a line amount, a derived price), which count InvalidOperation as not a number.
    with pytest.raises(InvalidOperation) as unread:
        round_money(Decimal("1e400"), "USD")
    assert len(str(unread.value)) <= 80, unread.value
    assert round_money(Decimal("1e200"), "USD") == Decimal("1e200")
    assert document_line_amount({"line_total": 1e200}, "USD") == Decimal("1e200")
    assert document_line_amount({"line_total": "1e400"}, "USD") is None
    flat = {"retail_price": 10}
    inject_derived_prices(flat, [{"name": "Retail"}, {"name": "VIP", "multiplier": 1e300}], "Retail", "USD")
    assert "vip_price" not in flat  # a price past what the books store is refused, so unpriced


def test_a_figure_that_is_not_finite_is_never_rounded_into_a_number():
    # Rounding keeps the decimal rule for a stored rate or price that is not a number: NaN
    # comes back as NaN, which readers count as not a number, and an infinity is refused.
    assert round_rate(Decimal("NaN"), "USD").is_nan()
    assert round_exchange_rate(Decimal("NaN")).is_nan()
    for figure in ("Infinity", "-Infinity", "sNaN"):
        with pytest.raises(InvalidOperation):
            round_rate(Decimal(figure), "USD")
        with pytest.raises(InvalidOperation):
            round_exchange_rate(Decimal(figure))


def test_fx_conversion_of_two_bounded_operands_is_refused_naming_the_converted_amount():
    detail = _refusal(lambda: to_base(M, M, "USD"))
    assert detail["message_key"] == "money.err_total_too_large", detail
    assert detail["params"]["what"]["params"] == {"currency": "USD"}, detail


def test_manufacturing_costing_of_two_bounded_operands_is_refused_naming_the_cost():
    from celerp_manufacturing.costing import roll_up_cost

    part = {"sku": "P", "cost_price": float(M), "cost_total": float(M), "quantity": 1}
    recipe = {"output_qty": 1, "components": [{"item_id": "item:p", "quantity": float(M)}], "labor": [], "overhead": []}
    detail = _refusal(lambda: roll_up_cost(recipe, {"item:p": part}.get))
    assert detail["message_key"] == "money.err_total_too_large", detail
    assert detail["params"]["what"]["message_key"] == "field.cost_total", detail


@pytest.mark.asyncio
async def test_a_document_line_of_two_bounded_operands_is_refused_never_a_server_error(client, auth):
    r = await client.post("/docs", headers=auth["headers"], json={
        "doc_type": "invoice", "line_items": [{"name": "S", "quantity": float(M), "unit_price": float(M)}]})
    assert r.status_code == 422, r.text
    assert len(r.text) < 4000, r.text


@pytest.mark.asyncio
async def test_valuation_of_two_bounded_operands_is_read_never_a_server_error(client, auth):
    sku = f"V{uuid.uuid4().hex[:8]}"
    r = await client.post("/items", headers=auth["headers"], json={
        "sku": sku, "name": "big", "quantity": float(M), "sell_by": "piece", "retail_price": float(M)})
    assert r.status_code == 200, r.text
    r = await client.get("/items/valuation", headers=auth["headers"])
    assert r.status_code == 200, r.text
    r = await client.get(f"/items?q={sku}", headers=auth["headers"])
    assert r.status_code == 200, r.text


def _scaled(value, small: float, big: float):
    """``value`` with every figure equal to ``small`` (a number, or its text) made ``big``."""
    if isinstance(value, dict):
        return {k: _scaled(v, small, big) for k, v in value.items()}
    if isinstance(value, list):
        return [_scaled(v, small, big) for v in value]
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value == small:
        return big
    if isinstance(value, str) and to_decimal_or_none(value) == Decimal(str(small)):
        return format(Decimal(str(big)), "f")
    return value


def to_decimal_or_none(text: str):
    try:
        return Decimal(text)
    except InvalidOperation:
        return None


async def _carried(session, cid, small: float, big: float) -> None:
    """The company's ledger and records as an older release with no ceiling stored them: every
    figure equal to ``small`` made ``big``. Then the upgrade start, which rebuilds them."""
    from sqlalchemy import select
    from sqlalchemy.orm.attributes import flag_modified

    from celerp.migrations._data_reconcile import PROJECTION_VERSION_KEY, set_meta
    from celerp.models.ledger import LedgerEntry
    from celerp.models.projections import Projection
    from celerp.services.dev_release_guard import PROJECTION_SEMANTICS_KEY, run_upgrade_guard

    for model, field in ((Projection, "state"), (LedgerEntry, "data")):
        for row in (await session.execute(select(model).where(model.company_id == cid))).scalars():
            setattr(row, field, _scaled(getattr(row, field), small, big))
            flag_modified(row, field)
    conn = await session.connection()
    await conn.run_sync(lambda c: set_meta(c, PROJECTION_SEMANTICS_KEY, "2"))
    await conn.run_sync(lambda c: set_meta(c, PROJECTION_VERSION_KEY, "0.0.1"))
    await session.commit()
    summary = await run_upgrade_guard(session)
    await session.commit()
    assert summary["rebuilt"] is True, summary
    session.expire_all()


async def _stored(session, cid) -> dict:
    from sqlalchemy import select

    from celerp.models.projections import Projection

    session.expire_all()
    rows = (await session.execute(select(Projection).where(Projection.company_id == cid))).scalars()
    return {p.entity_id: dict(p.state) for p in rows}


async def _rebuilt_equals_stored(session, cid) -> None:
    from celerp.projections.engine import ProjectionEngine
    from celerp.services.company_lock import lock_company

    stored = await _stored(session, cid)
    session.expunge_all()
    await lock_company(session, cid)
    await ProjectionEngine.rebuild(session, cid)
    await session.commit()
    assert await _stored(session, cid) == stored


def _journals_net(stored: dict) -> Decimal:
    """Debits less credits over every standing journal entry: zero when the books balance."""
    return sum((Decimal(str(e.get("debit") or 0)) - Decimal(str(e.get("credit") or 0))
                for s in stored.values() if s.get("entries") is not None and s.get("status") not in ("void", "voided")
                for e in s["entries"]), Decimal(0))


async def _paid_invoice(client, h, amount: float) -> str:
    r = await client.post("/docs", headers=h, json={"doc_type": "invoice", "contact_id": "customer:1",
                                                    "line_items": [{"name": "S", "quantity": 1, "unit_price": amount}]})
    assert r.status_code == 200, r.text
    doc = r.json()["id"]
    assert (await client.post(f"/docs/{doc}/finalize", headers=h, json={})).status_code == 200
    r = await client.post(f"/docs/{doc}/payment", headers=h,
                          json={"amount": amount, "payment_date": "2026-01-15", "bank_account": "1111"})
    assert r.status_code == 200, r.text
    return doc


@pytest.mark.asyncio
async def test_an_upgrade_carries_amounts_an_older_release_stored_past_the_bound(client, session, auth):
    """An older release took amounts up to its own bound: an invoice of 2e15, paid in full. The
    upgrade start rebuilds it as stored, its payment still voids, and a rebuild equals what is
    stored; only a new amount is judged by the bound, where it comes in."""
    small, big, h, cid = 4321.0, 2e15, auth["headers"], auth["company_id"]
    doc = await _paid_invoice(client, h, small)
    await _carried(session, cid, small, big)
    state = (await _stored(session, cid))[doc]
    assert (state["total"], state["amount_paid"], state["amount_outstanding"]) == (big, big, 0.0)

    r = await client.post(f"/docs/{doc}/void-payment", headers=h, json={"payment_index": 0})
    assert r.status_code == 200, r.text
    stored = await _stored(session, cid)
    assert (stored[doc]["amount_paid"], stored[doc]["amount_outstanding"]) == (0.0, big)
    await _rebuilt_equals_stored(session, cid)


# Undoing what an older release stored past today's bound: each operation copies a stored figure
# into the event it is keyed by, so it goes through (2xx), writes that event, the books still
# balance and a rebuild equals what is stored.
async def _void_payment(client, session, h, cid, small, big):
    doc = await _paid_invoice(client, h, small)
    await _carried(session, cid, small, big)
    return await client.post(f"/docs/{doc}/void-payment", headers=h, json={"payment_index": 0})


async def _delete_payment(client, session, h, cid, small, big):
    doc = await _paid_invoice(client, h, small)
    await _carried(session, cid, small, big)
    return await client.request("DELETE", f"/docs/{doc}/payments/0", headers=h, json={})


async def _reverse_refund(client, session, h, cid, small, big):
    """A refund the payment provider later reports failed: no route takes it, so the one
    operation both of its callers (the provider's report, a connected company) use is run."""
    from celerp_docs.routes import posted_books, reverse_payment_refund

    from celerp.models.projections import Projection

    doc = await _paid_invoice(client, h, small)
    r = await client.post(f"/docs/{doc}/refund", headers=h,
                          json={"payment_index": 0, "amount": small, "payment_date": "2026-01-16"})
    assert r.status_code == 200, r.text
    await _carried(session, cid, small, big)
    row = await session.get(Projection, (cid, doc))
    payment = row.state["payments"][0]
    refund = {"refund_number": 0, "amount": big}
    await reverse_payment_refund(session, cid, doc, row, payment, refund, reversal_date="2026-01-17",
                                 books=await posted_books(session, cid, doc, row, payment), actor_id=None,
                                 source="api", idempotency_key=f"rr-{uuid.uuid4()}")
    await session.commit()
    return type("Done", (), {"status_code": 200, "text": ""})


async def _undo_supplier_return(client, session, h, cid, small, big):
    from test_receipt_accounting import _doc, _finalize, _receive, _return
    from test_supplier_return_settles_bill import supplier_credits

    auth = {"headers": h, "company_id": cid}
    sku = f"PC-{uuid.uuid4().hex[:6]}"
    doc = await _doc(client, auth, "bill", [{"sku": sku, "name": "Beads", "quantity": 1, "unit_price": small}])
    await _finalize(client, auth, doc)
    r = await _receive(client, auth, doc, {"po_line_index": 0, "sku": sku, "name": "Beads", "quantity_received": 1})
    assert r.status_code == 200, r.text
    r = await client.post(f"/docs/{doc}/payment", headers=h,
                          json={"amount": small, "payment_date": "2026-01-15", "bank_account": "1111"})
    assert r.status_code == 200, r.text
    [lot] = (await _stored(session, cid))[doc]["received_item_ids"]
    assert (r := await _return(client, auth, doc, lot, 1)).status_code == 200, r.text
    [note] = await supplier_credits(session, auth, doc)
    await _carried(session, cid, small, big)
    return await client.post(f"/docs/{note['id']}/void", headers=h, json={})


async def _reprice(client, session, h, cid, small, big):
    r = await client.post("/items", headers=h, json={"sku": f"RP-{uuid.uuid4().hex[:6]}", "name": "Lot", "quantity": 1,
                                                     "sell_by": "piece", "status": "available", "retail_price": small})
    assert r.status_code == 200, r.text
    await _carried(session, cid, small, big)
    return await client.post(f"/items/{r.json()['id']}/price", headers=h, json={"price_type": "retail_price", "new_price": 5})


async def _undo_audit(client, session, h, cid, small, big):
    """A count an older release took, undone: of a lot holding and costing past the bound, and of
    a lot whose freight pool is past it. Then a recount of a cost-free lot it held past the
    bound, which copies the quantity held."""
    from test_landed_cost_pools import _po_into
    from test_quantity_cost_invariant import _located_item

    auth = {"headers": h, "company_id": cid}
    item, loc = await _located_item(client, session, auth, small, small)

    async def lot(qty, **cost) -> str:
        r = await client.post("/items", headers=h, json={"sku": f"AU-{uuid.uuid4().hex[:6]}", "name": "Lot", "quantity": qty,
                                                         "sell_by": "piece", "status": "available", "location_id": loc, **cost})
        assert r.status_code == 200, r.text
        return r.json()["id"]

    async def count(counts: dict) -> str:
        r = await client.post("/lists/audit", headers=h, json={"location_id": loc})
        assert r.status_code == 200, r.text
        audit = r.json()["id"]
        assert (r := await client.post(f"/lists/{audit}/finalize", headers=h)).status_code == 200, r.text
        for counted_item, counted in counts.items():
            r = await client.patch(f"/lists/{audit}/line/{counted_item}", headers=h, json={"counted_qty": counted})
            assert r.status_code == 200, r.text
        return audit

    pooled = await lot(1, cost_total=0.5)
    await _po_into(client, auth, pooled, 2, 0.25, shipping=small)
    audit = await count({item: 0, pooled: 2})
    assert (r := await client.post(f"/lists/{audit}/adjust", headers=h)).status_code == 200, r.text
    free = await lot(small)
    await _carried(session, cid, small, big)
    assert (r := await client.post(f"/lists/{audit}/undo-adjust", headers=h)).status_code == 200, r.text
    return await client.post(f"/lists/{await count({free: 1})}/adjust", headers=h)


async def _memo_of_lot(client, h, cid, small, cost_price=1.0) -> tuple[str, str]:
    """A memo whose one line is a whole lot of ``small`` units."""
    from test_fulfillment import _create_item, _create_memo

    auth = {"headers": h, "company_id": cid}
    sku = f"RF-{uuid.uuid4().hex[:6]}"
    item = await _create_item(client, auth, sku, small, cost_price=cost_price)
    return await _create_memo(client, auth, [{"sku": sku, "name": sku, "quantity": small, "unit_price": 1.0,
                                              "entity_id": item}]), item


async def _fulfil_whole(client, session, h, cid, small, big):
    """A memo an older release stored for a whole lot counted past the bound (costed under it),
    shipped: the quantity shipped is the line's."""
    doc, item = await _memo_of_lot(client, h, cid, small, cost_price=0.5)
    await _carried(session, cid, small, big)
    return await client.post(f"/docs/{doc}/fulfill-lines", headers=h, json={"line_entity_ids": [item]})


async def _send_statement(client, session, h, cid, small, big):
    """A donor's statement of a gift an older release booked past the bound: its total reports
    the gifts as the books hold them."""
    from income_books import PERIOD, _books, _donor
    from test_donors import _direct_gift

    auth = {"headers": h, "company_id": cid}
    await _books(client, auth)
    await _direct_gift(client, auth, await _donor(client, auth, "Ada Donor", "ada@test.test"), small, "2026-03-12")
    await _carried(session, cid, small, big)
    return await client.post("/donors/statements/send", headers=h, json={**PERIOD, "confirm": True})


async def _revert_fulfilled(client, session, h, cid, small, big):
    doc, item = await _memo_of_lot(client, h, cid, small)
    r = await client.post(f"/docs/{doc}/fulfill-lines", headers=h, json={"line_entity_ids": [item]})
    assert r.status_code == 200, r.text
    await _carried(session, cid, small, big)
    return await client.post(f"/docs/{doc}/revert-lines", headers=h, json={"line_entity_ids": [item]})


async def _write_off_part(client, session, h, cid, small, big):
    """Half of a one-unit lot an older release costed past the bound: the half is under it, the
    lot's unit cost it copies is not."""
    from celerp_accounting.routes import seed_chart_of_accounts

    await seed_chart_of_accounts(session, cid)
    await session.commit()
    r = await client.post("/items", headers=h, json={"sku": f"WO-{uuid.uuid4().hex[:6]}", "name": "Lot", "quantity": 1,
                                                     "sell_by": "carat", "status": "available", "cost_total": small})
    assert r.status_code == 200, r.text
    item = r.json()["id"]
    await _carried(session, cid, small, big)
    r = await client.post("/lists/writeoff", headers=h, json={"entity_ids": [item]})
    assert r.status_code == 200, r.text
    wo = r.json()["id"]
    line = next(l for l in (await client.get(f"/lists/{wo}", headers=h)).json()["line_items"] if l["item_id"] == item)
    r = await client.post(f"/lists/{wo}/writeoff-line", headers=h,
                          json={"line_id": line["line_id"], "qty_out": 0.5, "account": "6950"})
    assert r.status_code == 200, r.text
    assert (r := await client.post(f"/lists/{wo}/finalize", headers=h)).status_code == 200, r.text
    return await client.post(f"/lists/{wo}/write-off", headers=h)


async def _transform_kept_cost(client, session, h, cid, small, big):
    """An older release's lot, held, counted, weighed and costed past the bound, cut into a new
    item that keeps the lot's cost."""
    r = await client.post("/items", headers=h, json={"sku": f"TF-{uuid.uuid4().hex[:6]}", "name": "Rough", "quantity": small,
                                                     "pieces": small, "weight": small, "sell_by": "piece",
                                                     "status": "available", "cost_total": small})
    assert r.status_code == 200, r.text
    await _carried(session, cid, small, big)
    return await client.post(f"/items/{r.json()['id']}/transform", headers=h,
                             json={"child_sku": f"CUT-{uuid.uuid4().hex[:6]}", "child_category": "Cut",
                                   "child_sell_by": "carat", "child_quantity": 8.0, "child_weight": 1.0})


async def _split_weighed(client, session, h, cid, small, big):
    """An older release's lot weighed past the bound, split with the rest re-weighed: the weight
    lost in the split is worked out from the weight the lot holds."""
    r = await client.post("/items", headers=h, json={"sku": f"SP-{uuid.uuid4().hex[:6]}", "name": "Lot", "quantity": 10,
                                                     "sell_by": "piece", "status": "available", "weight": small,
                                                     "allow_splitting": True})
    assert r.status_code == 200, r.text
    await _carried(session, cid, small, big)
    return await client.post(f"/items/{r.json()['id']}/split", headers=h,
                             json={"children": [{"quantity": 3, "weight": 3.0}], "mother_weight": 6.0})


async def _carried_list(client, session, h, cid, small, big, lines=1, line=None, **header) -> str:
    """A quotation list an older release stored past the bound: ``lines`` equal lines at
    ``small / lines`` each, with ``line``'s fields."""
    r = await client.post("/lists", headers=h, json={"list_type": "quotation", **header, "line_items": [
        {"name": "S", "quantity": 1, "unit_price": small / lines, **(line or {})}] * lines})
    assert r.status_code == 200, r.text
    await _carried(session, cid, small, big)
    return r.json()["id"]


async def _edit_list(client, session, h, cid, small, big):
    """A change to none of its money keeps the totals the list holds: a flat discount of ``small``
    off 3 x ``small`` and half of the rest in tax, so the discount and the tax are past the bound."""
    vat = {"code": "VAT 50%", "rate": 50.0, "amount": 0, "order": 0, "is_compound": False, "label": ""}
    lst = await _carried_list(client, session, h, cid, small, big, discount=small, discount_type="flat",
                              line={"quantity": 3, "tax_rate": 50, "taxes": [vat]})
    return await client.patch(f"/lists/{lst}", headers=h, json={"fields_changed": {"notes": {"old": None, "new": "Kept"}}})


async def _duplicate_list(client, session, h, cid, small, big):
    lst = await _carried_list(client, session, h, cid, small, big)
    return await client.post(f"/lists/{lst}/duplicate", headers=h)


async def _recalculate_list(client, session, h, cid, small, big):
    """Two lines the older release stored under the bound and a total past it: the document rule
    gives another total, the one held is kept to restore."""
    lst = await _carried_list(client, session, h, cid, small, big, lines=2)
    return await client.post(f"/lists/{lst}/recalculate-total", headers=h)


async def _restore_list(client, session, h, cid, small, big):
    lst = await _carried_list(client, session, h, cid, small, big, lines=2)
    assert (r := await client.post(f"/lists/{lst}/recalculate-total", headers=h)).status_code == 200, r.text
    return await client.post(f"/lists/{lst}/restore-total", headers=h)


async def _undo_production_receipt(client, session, h, cid, small, big):
    """A lot an older release received from a production run in a quantity past the bound (the
    run, one unit short of done, stays open)."""
    from mfg_runs import issue, product, receive, run, undo_receipt
    from test_cost_restatement import _item

    auth = {"headers": h, "company_id": cid}
    raw = await _item(client, auth, 100.0, qty=small + 1)
    order = await run(client, auth, await product(client, auth, [(raw, 1.0)]), small + 1)
    assert (r := await issue(client, auth, order, key="i")).status_code == 200, r.text
    assert (r := await receive(client, auth, order, small, key="r")).status_code == 200, r.text
    await _carried(session, cid, small, big)
    return await undo_receipt(client, auth, order, r.json()["lot_item_id"], key="u")


async def _older_stock(session, client, h, cid, small, big) -> dict:
    """Two older lots an upgraded release never placed, each worth ``small``, with 1130-OB
    holding one of them: placing moves it, and recognizes the other as opening stock."""
    from test_older_stock_placement import _older_company

    auth = {"headers": h, "company_id": cid, "user_id": None}
    await _older_company(session, client, auth, [small, small], short=small)
    return auth


async def _place_older_stock(client, session, h, cid, small, big):
    """Older stock an older release stored past the bound, placed on its account after upgrade."""
    await _older_stock(session, client, h, cid, small, big)
    await _carried(session, cid, small, big)
    return await client.post("/accounting/older-stock/retry", headers=h)


async def _correct_older_stock(client, session, h, cid, small, big):
    """A placement an older release recognized past the bound, left unresolved and recognized again."""
    from test_posting_roles_rollout import _startup

    await _older_stock(session, client, h, cid, small, big)
    await _startup(session)
    await _carried(session, cid, small, big)
    pid = (await client.get("/accounting/older-stock", headers=h)).json()["placements"][0]["pid"]
    for kind in ("unresolve", "recognize"):
        r = await client.post("/accounting/older-stock/corrections", headers=h,
                              json={"placements": [pid], "kind": kind})
        assert r.status_code == 200, r.text
    return r


CARRIED_REVERSALS = {
    "crm.contact.statement_sent": _send_statement,
    "acc.journal_entry.created": _void_payment,
    "doc.payment.voided": _void_payment,
    "doc.payment.deleted": _delete_payment,
    "doc.payment.refund_reversed": _reverse_refund,
    "doc.supplier_return_undone": _undo_supplier_return,
    "item.fulfilled": _fulfil_whole,
    "item.fulfillment_reversed": _revert_fulfilled,
    "item.pricing.set": _reprice,
    "item.split": _split_weighed,
    "item.quantity.adjusted": _undo_audit,
    "item.transform": _transform_kept_cost,
    "item.written_off": _write_off_part,
    "list.created": _duplicate_list,
    "list.totals_recalculated": _recalculate_list,
    "list.totals_restored": _restore_list,
    "list.updated": _edit_list,
    "mfg.order.receipt_undone": _undo_production_receipt,
    "sys.older_stock.corrected": _correct_older_stock,
    "sys.older_stock.placed": _place_older_stock,
}


def figures(model) -> dict[str, bool]:
    """Every float field of ``model`` at any depth, by its dotted path: True where it is a
    LineFigure (a figure copied out of stored history, numbers.LineFigure)."""
    import typing

    from pydantic import BaseModel
    from pydantic.fields import FieldInfo

    from celerp.schemas.numbers import LineFigure

    line_figure = FieldInfo.from_annotation(LineFigure).metadata

    def walk(annotation, metadata, path) -> dict[str, bool]:
        if typing.get_origin(annotation) is typing.Annotated:
            info = FieldInfo.from_annotation(annotation)
            annotation, metadata = info.annotation, info.metadata
        if annotation is float:
            return {path: list(metadata) == line_figure}
        if isinstance(annotation, type) and issubclass(annotation, BaseModel):
            return {k: v for n, f in annotation.model_fields.items()
                    for k, v in walk(f.annotation, f.metadata, f"{path}.{n}".lstrip(".")).items()}
        return {k: v for a in typing.get_args(annotation) for k, v in walk(a, (), path).items()}
    return walk(model, (), "")


def _copying_events() -> set[str]:
    """Every event whose schema copies a figure out of stored history: a LineFigure field, at
    any depth."""
    from celerp.events.schemas import EVENT_SCHEMA_MAP

    return {event for event, model in EVENT_SCHEMA_MAP.items() if any(figures(model).values())}


def test_every_event_copying_a_stored_figure_is_undone_past_the_bound():
    """A new event that copies a stored figure (a LineFigure field) gets its case below."""
    assert _copying_events() - set(CARRIED_REVERSALS) == set()
    assert "doc.payment.deleted" in _copying_events()


@pytest.mark.asyncio
@pytest.mark.parametrize("event_type", sorted(CARRIED_REVERSALS))
async def test_what_an_older_release_stored_past_the_bound_can_still_be_undone(event_type, client, session, auth):
    from sqlalchemy import func, select

    from celerp.models.ledger import LedgerEntry

    h, cid = auth["headers"], auth["company_id"]
    last = select(func.max(LedgerEntry.id)).where(LedgerEntry.company_id == cid)
    r = await CARRIED_REVERSALS[event_type](client, session, h, cid, 4321.0, 1.1e15)
    assert r.status_code < 300, r.text
    wrote = (await session.execute(select(LedgerEntry.event_type).where(
        LedgerEntry.company_id == cid, LedgerEntry.id > (await session.execute(last)).scalar() - 50))).scalars().all()
    assert event_type in wrote
    assert _journals_net(await _stored(session, cid)) == 0
    await _rebuilt_equals_stored(session, cid)


@pytest.mark.asyncio
async def test_a_new_document_totalling_past_the_bound_is_refused_where_it_comes_in(client, auth):
    """Two lines each below the bound whose total is past it: a new figure, refused with its label."""
    half = float(M)
    r = await client.post("/docs", headers=auth["headers"], json={"doc_type": "invoice", "line_items": [
        {"name": "A", "quantity": 1, "unit_price": half}, {"name": "B", "quantity": 1, "unit_price": half}]})
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["message_key"] == "money.err_total_too_large", r.text


@pytest.mark.asyncio
async def test_a_new_price_past_the_bound_on_a_new_item_is_refused_where_it_comes_in(client, auth):
    """A price on a list of the company's own, sent with a new item: a new figure, judged where it
    comes in (a copied price, as a cut lot's, is kept as stored)."""
    r = await client.post("/items", headers=auth["headers"], json={
        "sku": f"NP-{uuid.uuid4().hex[:6]}", "name": "Lot", "quantity": 1, "sell_by": "piece", "vip_price": 2e15})
    assert r.status_code == 422, r.text
    # an entered figure is named as entered (money.unstorable_refusal)
    assert r.json()["detail"]["message_key"] == "money.err_amount_too_large", r.text


@pytest.mark.asyncio
async def test_a_part_carved_past_the_bound_off_an_older_lot_is_refused_by_name(client, session, auth):
    """A memo an older release stored for part of a lot, both counted past the bound: shipping it
    carves a new lot of that part, a new figure, so it is refused naming the quantity."""
    from test_fulfillment import _create_item, _create_memo

    h, cid = auth["headers"], auth["company_id"]
    sku = f"CP-{uuid.uuid4().hex[:6]}"
    item = await _create_item(client, auth, sku, 8642.0, cost_price=0.5)
    doc = await _create_memo(client, auth, [{"sku": sku, "name": sku, "quantity": 4321.0, "unit_price": 1.0,
                                             "entity_id": item}])
    await _carried(session, cid, 8642.0, 2.2e15)
    await _carried(session, cid, 4321.0, 1.1e15)
    r = await client.post(f"/docs/{doc}/fulfill-lines", headers=h, json={"line_entity_ids": [item]})
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["message_key"] == "money.err_total_too_large", r.text
