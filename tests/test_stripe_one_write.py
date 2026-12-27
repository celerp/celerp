"""The app writes to Stripe in one place: a change of who bills an agreement asks Stripe to cancel
it at period end (takeover, gated by the period lock before the call). With Stripe connected and
online payments on, every other operation that writes the books sends Stripe no write: the
import, the payments the relay delivers with their refunds, fee, disputes and release, a payout,
a person's balance-move mark and its Undo, money recorded by hand on an invoice, goods sent back
on a consignment, a memo line that splits a lot and the invoice drawn from it, and a WooCommerce
order with its reconciled mark. Each cell also proves it reached the functions it names, so a
cell that stops reaching its code fails instead of passing on nothing."""
from __future__ import annotations

import sys
import uuid
from pathlib import Path

import pytest

_M = Path(__file__).resolve().parents[1] / "default_modules"
for _d in ("celerp-accounting", "celerp-subscriptions"):
    sys.path.insert(0, str(_M / _d / "tests"))
from memo_draw_support import drawn, ok, state  # noqa: E402
from migration_support import real_client, real_engine  # noqa: E402,F401
from stripe_connector_support import (  # noqa: E402,F401  (fixtures)
    balance_txn, invoice, payout, stripe_company, stripe_relay, subscription, sync, turned_on)
from test_split_payment_import import _apply, _dispute, _refund, _reversal, _split, _two_open_invoices  # noqa: E402
from test_stripe_ledger_rebuild import accounting_running  # noqa: E402,F401
from test_stripe_payouts import FEE, _by_hand, _setup  # noqa: E402
from test_stripe_subscriptions import MARCH, _on_day  # noqa: E402

pytestmark = pytest.mark.asyncio

DOCS = "celerp_docs.routes"
# The functions each cell reaches beside the routes it calls. A route's own handler
# (void_payment for /void-payment, return_consignment_items for /return-items) is the
# endpoint the router holds, so the cell's 200 from that route is its reach.
REACHED = {
    "import": [("celerp_docs.doc_service", "link_stripe_invoice"), ("celerp.events.engine", "connector_upsert"),
               ("celerp.events.engine", "emit_event"),
               ("celerp_subscriptions.stripe_link", "upsert_agreement_from_stripe"),
               ("celerp_subscriptions.billing", "write_agreement")],
    "delivered": [(DOCS, "apply_doc_payment"), (DOCS, "apply_payment_refund"), (DOCS, "reverse_payment_refund"),
                  ("celerp_docs.routes_payments", "record_stripe_dispute"),
                  ("celerp_docs.routes_payments", "record_stripe_release")],
    "payout_and_mark": [("celerp_accounting.routes", "post_transfer"), ("celerp.services.auto_je", "ask_about_fee"),
                        ("celerp.services.auto_je", "withdraw_fee_ask")],
    "hand_invoice": [(DOCS, "finalize_document"), (DOCS, "apply_doc_payment"), (DOCS, "apply_payment_refund"),
                     (DOCS, "remove_doc_payment"), (DOCS, "void_document")],
    "goods": [(DOCS, "_apply_split_plan"), (DOCS, "_write_draw")],
    "woocommerce": [("celerp_docs.doc_service", "upsert_order_from_woocommerce"),
                    ("celerp_docs.doc_service", "set_woocommerce_order_reconciled")],
}


def _counted(monkeypatch, module: str, name: str) -> list:
    """Count calls of module.name wherever it is bound (a caller's `from module import name`
    holds the same function object), and return the counter."""
    import importlib
    real = getattr(importlib.import_module(module), name)
    calls: list = []

    async def counted(*a, **k):
        calls.append(1)
        return await real(*a, **k)
    for mod in list(sys.modules.values()):
        for attr, value in list(getattr(mod, "__dict__", {}).items()):
            if value is real:
                monkeypatch.setattr(mod, attr, counted)
    return calls


async def _import(co, monkeypatch):
    _on_day(monkeypatch, "2026-03-15")
    await turned_on(co)
    co.relay.add(subscription(), invoice("in_mar", subscription="sub_1", period=MARCH, finalized="2026-03-01T01:00:00"),
                 invoice("in_1", number="EX-1", status="open", amount=60000))
    assert (await sync(co, "subscriptions")).ok
    assert (await sync(co)).ok


async def _delivered(co, _monkeypatch):
    from celerp.services.payments import receive_dispute, receive_payment, receive_refund, receive_release
    await _two_open_invoices(co)
    assert await receive_payment(_split(co)) is True
    assert await receive_refund(_refund(co, "re_b", "in_b")) is True
    assert await receive_refund(_refund(co, "re_open", None)) is True
    assert (await _apply(co, "re_open", "doc:stripe:invoice:in_a")).status_code == 200
    assert (await _apply(co, "re_open", None)).status_code == 200
    assert await receive_refund(_reversal(co, "re_b")) is True
    for step, outcome in (("created", None), ("funds_withdrawn", None), ("funds_reinstated", None),
                          ("closed", "won")):
        assert await receive_dispute(_dispute(co, step, outcome=outcome)) is True
    assert await receive_release({**_split(co), "released_at": "2026-03-07T10:00:00+00:00"}) is True


async def _payout_and_mark(co, monkeypatch):
    bank, _operating = await _setup(co, monkeypatch)
    co.relay.add(payout("po_1", amount=5000, created="2026-03-10T20:00:00", arrival="2026-03-13T00:00:00"))
    co.relay.balance_transactions = [{**balance_txn("txn_t", 9000, FEE, kind="topup"), "amount": 9150, "fee": 150}]
    assert (await sync(co, "journals")).ok
    await _by_hand(co, bank, 90.0)
    url = "/connectors/stripe/balance-moves/txn_t/reconciled"
    assert (await co.api.post(url, headers=co.headers, json={"signature": "txn_t:9000:9000"})).status_code == 200
    assert (await co.api.delete(url, headers=co.headers)).status_code == 200


async def _hand_invoice(co, _monkeypatch):
    h = co.headers
    doc = (await ok(await co.api.post("/docs", headers=h, json={
        "doc_type": "invoice", "contact_name": "Buyer",
        "line_items": [{"description": "Widget", "quantity": 2, "unit_price": 500.0}],
        "subtotal": 1000.0, "tax": 0.0, "total": 1000.0, "currency": "USD"})))["id"]
    await ok(await co.api.post(f"/docs/{doc}/finalize", headers=h))

    async def pay(amount: float) -> int:
        await ok(await co.api.post(f"/docs/{doc}/payment", headers=h, json={
            "amount": amount, "payment_date": "2026-03-05", "bank_account": "1111",
            "idempotency_key": uuid.uuid4().hex}))
        return len((await state(co.api, h, doc))["payments"]) - 1
    first = await pay(400.0)
    await ok(await co.api.post(f"/docs/{doc}/refund", headers=h, json={
        "payment_index": first, "amount": 100.0, "payment_date": "2026-03-06", "idempotency_key": uuid.uuid4().hex}))
    await ok(await co.api.post(f"/docs/{doc}/void-payment", headers=h, json={
        "payment_index": first, "idempotency_key": uuid.uuid4().hex}))
    second = await pay(200.0)
    await ok(await co.api.request("DELETE", f"/docs/{doc}/payments/{second}", headers=h, json={}))
    await ok(await co.api.post(f"/docs/{doc}/void", headers=h, json={"reason": "entered twice"}))


async def _goods(co, _monkeypatch):
    h = co.headers
    sku = f"CS-{uuid.uuid4().hex[:6]}"
    template = (await ok(await co.api.post("/items", headers=h, json={
        "sku": sku, "name": "Lot", "quantity": 0, "sell_by": "piece", "status": "available"})))["id"]
    con = (await ok(await co.api.post("/docs", headers=h, json={
        "doc_type": "consignment_in", "contact_id": "supplier:1", "total": 10.0,
        "line_items": [{"item_id": template, "sku": sku, "name": "Lot", "quantity": 2, "unit_price": 5.0,
                        "line_total": 10.0}]})))["id"]
    await ok(await co.api.post(f"/docs/{con}/finalize", headers=h))
    await ok(await co.api.post(f"/docs/{con}/receive", headers=h, json={"location_id": "", "received_items": [
        {"item_id": template, "sku": sku, "name": "Lot", "quantity_received": 2, "po_line_index": 0,
         "receive_as": "stock", "cost_price": 4.0}]}))
    lot = (await state(co.api, h, con))["received_item_ids"][0]
    await ok(await co.api.post(f"/docs/{con}/return-items", headers=h,
                               json={"items": [{"item_id": lot, "quantity_returned": 2}]}))
    # A memo line of 4 out of a lot of 10 splits the lot; an invoice then draws 2 of them.
    msku = f"MD-{uuid.uuid4().hex[:6]}"
    item = (await ok(await co.api.post("/items", headers=h, json={
        "sku": msku, "name": msku, "quantity": 10, "sell_by": "piece", "status": "available",
        "cost_total": 1000.0, "retail_price": 10.0})))["id"]
    memo = (await ok(await co.api.post("/docs", headers=h, json={"doc_type": "memo", "line_items": [
        {"item_id": item, "sku": msku, "description": msku, "quantity": 4, "unit_price": 10.0,
         "sell_by": "piece"}]})))["id"]
    await ok(await co.api.post(f"/docs/{memo}/finalize", headers=h))
    [line] = (await state(co.api, h, memo))["line_items"]
    await ok(await co.api.post(f"/docs/{memo}/fulfill-lines", headers=h, json={"line_ids": [line["line_id"]]}))
    await drawn(co.api, h, memo, {line["line_id"]: 2})


async def _woocommerce(co, _monkeypatch):
    import sqlalchemy as sa
    from celerp.models.projections import Projection
    from celerp_docs.doc_service import set_woocommerce_order_reconciled, upsert_order_from_woocommerce
    from migration_support import maker
    order = {"id": 56, "number": "1002", "status": "completed", "date_paid": "2026-03-05T10:00:00",
             "billing": {"first_name": "Buyer", "last_name": "Co", "email": "buyer@example.com"},
             "line_items": [{"name": "Widget", "quantity": 1, "price": "5.00", "total": "5.00"}], "total": "5.00"}
    assert await upsert_order_from_woocommerce(co.cid, order) == "created"
    key = {"company_id": uuid.UUID(co.cid), "entity_id": "doc:woocommerce:order:56"}
    async with maker(co.engine)() as s:  # the import held a later change of the order for a person
        row = await s.get(Projection, key)
        await s.execute(sa.update(Projection).filter_by(**key).values(
            state={**row.state, "woocommerce_reconciliation_signature": "sig-1"}))
        await s.commit()
    async with maker(co.engine)() as s:
        await set_woocommerce_order_reconciled(s, co.cid, "56", signature="sig-1", reconciled=True, reason=None,
                                               actor_id=None)
        await s.commit()


OPERATIONS = {"import": _import, "delivered": _delivered, "payout_and_mark": _payout_and_mark,
              "hand_invoice": _hand_invoice, "goods": _goods, "woocommerce": _woocommerce}


@pytest.mark.parametrize("operation", list(OPERATIONS))
async def test_no_operation_but_a_change_of_who_bills_writes_to_stripe(
        stripe_company, accounting_running, monkeypatch, operation):
    co = stripe_company
    counters = {target: _counted(monkeypatch, *target) for target in REACHED[operation]}
    await OPERATIONS[operation](co, monkeypatch)
    assert [t for t, calls in counters.items() if not calls] == [], "the cell no longer reaches these"
    writes = [f"{r.method} {r.url.path}" for r in co.relay.requests
              if r.method != "GET" and not r.url.path.endswith("/connectors/stripe/adopt")]
    assert (writes, co.relay.cancels) == ([], [])


# The census rows of a contact write: each function emits only on its own record. A contact is
# written by the contact resolve alone (one rule follows a merge to the live contact and refuses
# a deleted one), so no other function on these paths writes onto a contact, merged or not.
RESOLVERS = {"import_contact_records", "_emit_contact"}
ROWS = {
    "import": {"link_stripe_invoice", "upsert_agreement_from_stripe", "write_agreement"},
    "delivered": {"apply_doc_payment", "apply_payment_refund", "reverse_payment_refund", "record_stripe_dispute",
                  "record_stripe_release"},
    "payout_and_mark": {"post_transfer", "ask_about_fee", "withdraw_fee_ask"},
    "hand_invoice": {"finalize_document", "apply_doc_payment", "apply_payment_refund", "void_payment",
                     "remove_doc_payment", "void_document"},
    "goods": {"_apply_split_plan", "_write_draw", "return_consignment_items"},
    "woocommerce": {"set_woocommerce_order_reconciled"},
}


def _emits(monkeypatch) -> list:
    """Record every event the app emits as (entity_id, entity_type, the functions on its call stack)."""
    from celerp.events import engine
    real, seen = engine.emit_event, []

    async def recorded(*a, **k):
        frames, f = [], sys._getframe(1)
        while f is not None:
            frames.append(f.f_code.co_name)
            f = f.f_back
        seen.append((str(k.get("entity_id")), str(k.get("entity_type")), frames))
        return await real(*a, **k)
    for mod in list(sys.modules.values()):
        for attr, value in list(getattr(mod, "__dict__", {}).items()):
            if value is real:
                monkeypatch.setattr(mod, attr, recorded)
    return seen


@pytest.mark.parametrize("operation", list(OPERATIONS))
async def test_no_operation_writes_a_contact_but_the_one_contact_resolve(
        stripe_company, accounting_running, monkeypatch, operation):
    co = stripe_company
    seen = _emits(monkeypatch)
    await OPERATIONS[operation](co, monkeypatch)
    # The innermost census function that emitted each event, and whether a resolve sits under it.
    emitted = [(entity, kind, next((n for n in frames if n in ROWS[operation] | RESOLVERS), None))
               for entity, kind, frames in seen]
    assert ROWS[operation] - {fn for _e, _k, fn in emitted} == set(), "the cell no longer emits from these"
    onto_contact = [(fn, entity) for entity, kind, fn in emitted
                    if (kind == "contact" or entity.startswith("contact:")) and fn not in RESOLVERS]
    assert onto_contact == []
