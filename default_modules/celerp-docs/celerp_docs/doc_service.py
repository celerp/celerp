# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: MIT

from datetime import date

from celerp.accounting_roles import Refused, catalog_refusal
from celerp.events.types import EventType
from celerp.services.money import (
    CURRENCY, allocate_pro_rata, books_currency, document_discount_amount, document_line_amount, money_net, money_text,
    money_total, require_line_amount, round_money, round_places, to_decimal, to_float, to_stored_float,
    unit_price_from_total,
)
from celerp.services.doc_balance import doc_tax
from celerp.services.payments import CREATED_FIELD, STRIPE, VOIDED
from celerp_docs.doc_projections import UNISSUED_STATUSES


def _amt(v, currency: str | None) -> float:
    """Quantize a money AMOUNT to currency dp via Decimal — never raw float arithmetic.
    Blank/missing/non-numeric coerces to 0.0 (a bad total must not poison the whole
    run: a raised InvalidOperation would error the record forever and pin the watermark)."""
    from celerp.services.money import round_money, to_stored_float
    try:
        return to_stored_float(round_money(v, currency or ""))
    except (ArithmeticError, ValueError, TypeError):
        return 0.0


def _line_total(li_total, qty: float, unit_price: float, currency: str | None) -> float:
    """Line total from the platform value, else qty*unit_price computed in Decimal."""
    base = li_total if li_total not in (None, "") else to_decimal(qty) * to_decimal(unit_price)
    return _amt(base, currency)


def _net_of_tax(line: dict, net, currency: str | None) -> None:
    """Restate a mapped line whose platform price holds its tax at ``net``, without it."""
    from celerp.services.money import round_rate

    line["line_total"] = to_stored_float(net)
    if line["quantity"]:
        line["unit_price"] = to_stored_float(round_rate(net / to_decimal(line["quantity"]), currency or ""))


def _quickbooks_lines_net_of_tax(invoice: dict, lines: list[dict], total: float, tax: float, currency):
    """Take ``tax`` out of a QuickBooks invoice's ``lines`` when they hold it: tax-inclusive, and
    lines less discounts already come to ``total``. QuickBooks states no tax per line, so each
    keeps the untaxed share of the total; the shares add up to the lines' net exactly. Returns
    the invoice's discount rows as one amount, net of tax like the lines."""
    from celerp.services.money import Booked, booked_shares, document_line_amount, money_net

    discounts = money_total(to_decimal(line.get("Amount"), tolerant=True) or 0 for line in invoice.get("Line", [])
                            if line.get("DetailType") == "DiscountLineDetail")
    parts = [*(document_line_amount(line, currency or "") for line in lines), -discounts]
    charged = money_total(parts)
    if not (tax and total) or invoice.get("GlobalTaxCalculation") != "TaxInclusive" or charged != to_decimal(total):
        return discounts
    *nets, discount = booked_shares([Booked(part, 1) for part in parts], money_net(total, tax), currency or "")
    for line, net in zip(lines, nets):
        _net_of_tax(line, net, currency)
    return -discount


def _figure(value, service: str, name: str, **named):
    """``value``, a figure of an invoice of the accounting system ``service``. None is one it
    neither gives nor settles by its others: the invoice is then refused by the figure's
    ``name``, for the sync to list, never written with a zero."""
    if value is None:
        raise Refused("connectors.attention_figure_missing", service=service, figure=catalog_refusal(name, **named))
    return value


def _stated_line(name, qty, price, amount, currency: str | None, service: str, *, discount_rate=None,
                 discount=None) -> dict:
    """One line of an accounting system's invoice, ``discount_rate`` percent or ``discount`` off
    its price. A figure it leaves out is worked out where the others settle it. An amount whose
    quantity or price they do not settle is one unit at that amount, and a line with no figure
    at all is a description, which charges nothing."""
    silent = all(value in (None, "") for value in (qty, price, amount))
    qty, price, amount, rate, off = (
        to_decimal(value, tolerant=True) for value in (qty, price, amount, discount_rate, discount))
    share = 1 - (rate or 0) / to_decimal(100)
    off = 0 if rate else off or 0

    def charged(units):
        return units * price * share - off

    if amount is None and (silent or 0 in (qty, price)):
        amount = to_decimal(0)
    elif amount is None and None not in (qty, price):
        amount = charged(qty)
    if amount is not None and None in (qty, price) and not qty == amount == 0:
        if price and share:
            near = round_places((amount + off) / share / price, 0)
            fits = [units for units in (near - 1, near, near + 1)
                    if _amt(charged(units), currency) == _amt(amount, currency)]
            qty = fits[0] if len(fits) == 1 else None
        elif qty and share:
            price = unit_price_from_total((amount + off) / share, qty, currency or "")
        if None in (qty, price):
            qty, price = 1, amount
    elif price is None and amount is not None:
        price = amount
    for value in (qty, price, amount):
        _figure(value, service, "connectors.figure_line", line=name or "--")
    return {"name": name or "", "quantity": to_stored_float(qty), "unit_price": to_stored_float(price),
            "line_total": _amt(amount, currency)}


def _source_rate(value, *, invert: bool = False):
    if value in (None, ""):
        return None
    from celerp.services.money import checked_exchange_rate, to_decimal, to_stored_float
    try:
        raw = checked_exchange_rate(value)
        rate = checked_exchange_rate(to_decimal(1) / raw) if invert else raw
    except (ArithmeticError, TypeError, ValueError):
        return None
    return float(rate)


# WooCommerce order statuses whose import issues the invoice, posting revenue and
# drawing stock.
WOOCOMMERCE_ISSUED_STATUSES = frozenset({"processing", "completed"})


def synced_invoice_key(connector: str) -> str:
    """The identity an invoice a sync imports is keyed on, by connector: the prefix, then
    the platform's own id of the record."""
    from celerp.connectors.shopify import order_key

    return {"shopify": order_key(""), "quickbooks": "quickbooks:invoice:", "xero": "xero:invoice:"}[connector]


async def upsert_order_from_shopify(company_id: str, order: dict, operation: str | None = None) -> str:
    """
    Create/update a doc (invoice) from a Shopify order dict.
    Returns "created", "updated", or "noop".

    Idempotency key: shopify:order:{order_id}

    Under a tax authority obligation the order arrives as a draft and is issued the way
    Issue on the document does it; a refused issue keeps the draft and raises IssueRefused.

    Mapping:
      order.name (#1001)      → ref_id
      order.financial_status  → status (paid → closed, else open)
      order.line_items        → line_items, each after its discounts (_shopify_charges), with
                                duties and fees; a part of the total not itemized is one line
      order.shipping_lines    → shipping, after its discounts
      order.total_tax         → tax (lines and shipping net of it when taxes_included)
      order.total_price       → total
      order.total_outstanding → amount_outstanding (the status's form when the record states none)
      order.id                → idempotency_key

    Without an obligation the invoice is a snapshot that books nothing. Under one, what the
    shop received is recorded as payment only when _shopify_settlement proves it.

    An imported order takes its goods out of Celerp's stock (draw_shopify_order_stock): each
    line of a linked variant is bound to its stock (_bind_shopify_lines) and the invoice is
    marked ``shopify_stock_draw``. Goods the item's starting count left out (_left_before_count)
    are not bound. Orders imported before stock was drawn never draw. An invoice voided here stays void,
    and one a person issued, settled or put back to draft stays as they left it: what the order
    changed since raises GovernedChange (_issued_invoice_change).
    """
    import uuid

    from celerp.connectors.shopify import order_key
    from celerp.db import SessionLocal
    from celerp.models.projections import Projection
    from celerp.services.doc_balance import amount_due

    idem_key = order_key(order["id"])

    async with SessionLocal() as session:
        cid = uuid.UUID(str(company_id))
        existing = await session.get(Projection, {"company_id": cid, "entity_id": f"doc:{idem_key}"})
        if existing and existing.state.get("status") == "void" and not existing.state.get("legal_facts"):
            return "noop"  # voided here by a person: the order read again never reopens it
        draws = bool(existing.state.get("shopify_stock_draw")) if existing else True
        ref_id = order.get("name") or f"shopify-{order['id']}"
        financial_status = order.get("financial_status", "pending")
        status = "closed" if financial_status == "paid" else "open"
        currency = order.get("currency")

        line_items, shipping, tax = _shopify_charges(order, currency)
        if draws:
            await _bind_shopify_lines(session, cid, order, line_items, existing)
        total = _amt(order.get("total_price"), currency)
        if unitemized := _amt(money_net(total, money_total(
                [*(require_line_amount(li, currency or "") for li in line_items), shipping, tax])), currency):
            # The store's total holds a part its record does not itemize: carried, saying so.
            line_items.append({"name": "Difference not itemized by Shopify", "quantity": 1,
                               "unit_price": unitemized, "line_total": unitemized})

        data = {
            "doc_type": "invoice",
            "ref_id": ref_id,
            "status": status,
            "line_items": line_items,
            "subtotal": _amt(money_total(require_line_amount(li, currency or "") for li in line_items), currency),
            "shipping": shipping,
            "tax": tax,
            "total": total,
            "currency": currency,
            "shopify_order_id": str(order["id"]),
            **({"shopify_stock_draw": True} if draws else {}),
        }
        paid, owing, changed = _shopify_settlement(order, amount_due(data))
        refunds = [r.get("id") for r in order.get("refunds") or []]
        refunded = [financial_status, refunds] if (
            financial_status in ("refunded", "partially_refunded") or refunds) else None
        if refunded or changed:
            data["shop_reversal"] = [refunded, changed]  # what a later reading is compared with
        if unitemized:
            changed = [*(changed or []), "unitemized", str(unitemized)]
        data["amount_outstanding"] = to_stored_float(owing) if owing is not None else (
            0.0 if status == "closed" else to_stored_float(amount_due(data)))
        return await _emit_doc(
            session, company_id, data, idem_key, operation=operation, origin=None, issue="Shopify",
            paid=paid, paid_on=order.get("paid_on"), changed=changed,
            refunded=refunded)


# The restock types with which a Shopify refund or cancel puts a line's goods back on the
# store's shelf; any other (no_restock) leaves them sold.
_SHOPIFY_RESTOCKS = frozenset({"return", "cancel", "legacy_restock"})


async def _left_before_count(session, linked, platform: str, quantity: float, taken, shipped: list[tuple]) -> float:
    """How many of the ``quantity`` an order line sells were out of the count ``linked``'s stock
    started from, and so are not drawn from it. Celerp's own count is what lay on the shelf when
    it started (count_started_at): the goods ``shipped`` ([(when, how many)]) by then are out of
    it. The store's figure leaves out every order the store had taken when it was read
    (``taken``, None when not stated); a product whose stock the store does not manage has no
    such figure."""
    from celerp.connectors.product_links import external_link_for_state
    from celerp_inventory.services import count_started_at

    started, own = await count_started_at(session, linked, platform)
    if own:
        return min(sum(count for when, count in shipped if when and when <= started), quantity)
    if external_link_for_state(linked.state or {}, platform).get("manage_stock") in (False, "parent"):
        return 0
    return quantity if started is None or taken is None or taken <= started else 0


def _shopify_shipped(order: dict, line_id: str, quantity: float) -> list[tuple]:
    """When goods of a line of a Shopify ``order`` left, as [(when, how many)]: its fulfillments,
    and what a fulfilled order states no fulfillment for at its last change."""
    from datetime import datetime

    changed = order.get("updated_at") or order.get("created_at")
    shipped = [(f.get("created_at") or changed, float(fl.get("quantity") or 0))
               for f in order.get("fulfillments") or [] for fl in f["line_items"] if fl.get("id") == line_id]
    if order.get("fulfillment_status") == "fulfilled":
        shipped.append((changed, max(quantity - sum(count for _, count in shipped), 0)))
    return [(datetime.fromisoformat(when) if when else None, count) for when, count in shipped]


async def _bind_shopify_lines(session, cid, order: dict, line_items: list[dict], existing) -> None:
    """Bind each line of ``order`` (the first lines of ``line_items``, _shopify_charges's) whose
    variant is linked to a Celerp stock item to the stock it draws, in place: the lot the stored
    line with the same Shopify line id is bound to, else the product itself when it has free
    stock, else a free lot of its family, else the product (whose free lots a later draw takes).
    Each bound line names its product (``catalog_item_id``), its Shopify line id and how many of
    it Shopify restocked. A variant is resolved by its linked identity only, never by SKU: an
    unlinked or unknown variant's line stays a plain charge line. How many of a line the item's
    starting count left out (_left_before_count) is kept on it (``shopify_left_before``), so
    neither this draw nor a later reading's takes them (stock_quantity); a line left out whole
    is not bound."""
    from datetime import datetime

    from celerp.services.units import is_non_stock_line
    from celerp_inventory.projections import is_item_available
    from celerp_inventory.services import (
        load_catalog_family_rows,
        resolve_catalog_anchor_for_item,
        resolve_external_product,
    )

    stored = {li.get("shopify_line_id"): li for li in (existing.state if existing else {}).get("line_items") or []
              if li.get("shopify_line_id")}
    restocked: dict[str, float] = {}
    for refund in order.get("refunds") or []:
        for rl in refund.get("refund_line_items") or []:
            if rl.get("restock_type") in _SHOPIFY_RESTOCKS and rl.get("line_item_id"):
                restocked[rl["line_item_id"]] = restocked.get(rl["line_item_id"], 0) + float(rl.get("quantity") or 0)

    def free(state: dict) -> bool:
        return is_item_available(state) and float(state.get("quantity") or 0) > 0

    placed = datetime.fromisoformat(order["created_at"]) if order.get("created_at") else None

    for li, line in zip(order.get("line_items") or [], line_items):
        if not li.get("id") or not li.get("product_id"):
            continue
        anchor = await resolve_external_product(
            session, cid, "shopify", str(li["product_id"]), str(li["variant_id"]) if li.get("variant_id") else None)
        if anchor is None:
            continue
        linked = anchor
        anchor = await resolve_catalog_anchor_for_item(session, cid, anchor.entity_id)
        st = anchor.state or {}
        if is_non_stock_line(st.get("inventory_type"), st.get("sell_by")):
            continue
        prior = stored.get(li["id"]) or {}
        quantity = float(line["quantity"])
        left = min(prior.get("shopify_left_before") or 0, quantity)
        if not prior.get("item_id") and left < quantity:
            left = max(left, await _left_before_count(
                session, linked, "shopify", quantity, placed, _shopify_shipped(order, li["id"], quantity)))
        if left:
            line["shopify_left_before"] = left
        if not prior.get("item_id") and left >= quantity:
            line["shopify_line_id"] = li["id"]
            continue
        if prior.get("item_id"):
            # The stock the line holds as the draw left it (a carved lot rebinds the line), which
            # a line holding stock never changes.
            binding = {k: prior[k] for k in ("item_id", "entity_id", "sku") if k in prior}
        else:
            lots = [] if free(st) else [r for r in await load_catalog_family_rows(session, cid, anchor)
                                        if r.entity_id != anchor.entity_id and free(r.state or {})]
            binding = {"item_id": lots[0].entity_id if lots else anchor.entity_id, "sku": st.get("sku")}
        line.update({**binding, "catalog_item_id": anchor.entity_id,
                     "shopify_line_id": li["id"], "shopify_restocked": restocked.get(li["id"], 0)})


async def _lines_drawn(session, cid, doc_id: str, lot_ids: list[str]) -> set[str]:
    """The ids of the lines document ``doc_id`` held or shipped any of ``lot_ids`` for since it
    was last voided or sent back to draft, which gives every hold back itself."""
    from sqlalchemy import func, select

    from celerp.models.ledger import LedgerEntry
    from celerp.services.auto_je import recorded_line
    from celerp_docs.doc_constants import NO_LONGER_STANDS_EVENTS

    since = (await session.execute(select(func.max(LedgerEntry.id)).where(
        LedgerEntry.company_id == cid, LedgerEntry.entity_id == doc_id,
        LedgerEntry.event_type.in_(NO_LONGER_STANDS_EVENTS)))).scalar() or 0
    events = (await session.execute(select(LedgerEntry).where(
        LedgerEntry.company_id == cid, LedgerEntry.entity_id.in_(lot_ids), LedgerEntry.id > since,
        LedgerEntry.data["source_doc_id"].as_string() == doc_id))).scalars()
    return {line for e in events
            if (line := (e.data or {}).get("source_line_entity_id") or recorded_line(e)[0])}


async def draw_shopify_order_stock(company_id: str, order_id: str) -> list[str]:
    """Take the goods of the Shopify order ``order_id``, as its invoice binds them
    (_bind_shopify_lines), out of Celerp's sellable stock: each line not restocked holds exactly
    what it draws (stock_quantity), a line Shopify restocked whole gives back what it holds, and a line restocked
    in part keeps its hold for a person. Idempotent: an order drawn already changes nothing.
    What a person did with the invoice stands: a void one draws nothing, goods that were shipped
    stay shipped, and a line whose goods were given back is not drawn again.
    The figure both sides last agreed for a product (the link's ``stock_agreed``) moves by what
    the draw changed of its sellable stock, so the next stock push sees the sale as explained.

    Returns one short line per line that could not be drawn (no free stock, or restocked in
    part) or whose shipped goods Shopify now counts otherwise, naming the order and the SKU,
    for the sync's attention list; an invoice that does
    not draw stock returns none. Each line is drawn on its own, so one short line never holds
    back the others."""
    import uuid

    from fastapi import HTTPException

    from celerp.connectors.product_links import external_link_for_state
    from celerp.connectors.shopify import order_key
    from celerp.db import SessionLocal
    from celerp.events.engine import emit_event
    from celerp.models.projections import Projection
    from celerp.services.document_lines import stock_quantity
    from celerp.services.fulfill import returned_from
    from celerp.services.units import sum_quantities
    from celerp_docs.routes import _get_doc, _line_stock, _lots_out, _reserve_lines_impl
    from celerp_inventory.services import (
        aggregate_sellable_quantity_for_anchor,
        lock_external_identity_namespace,
        set_external_link_state,
    )

    cid = uuid.UUID(str(company_id))
    entity_id = f"doc:{order_key(order_id)}"
    async with SessionLocal() as session:
        doc = await session.get(Projection, {"company_id": cid, "entity_id": entity_id})
        if doc is None or not doc.state.get("shopify_stock_draw") or doc.state.get("status") == "void":
            return []
        lines = doc.state.get("line_items") or []
        bound = [i for i, li in enumerate(lines) if li.get("shopify_line_id") and li.get("item_id")]
        if not bound:
            return []
        actor = await _owner_actor(session, cid, "Shopify")
        ref = doc.state.get("ref_id") or order_id
        doc_outstanding = doc.state.get("amount_outstanding")
        anchors = sorted({lines[i]["catalog_item_id"] for i in bound})

        async def sellable() -> dict[str, float]:
            out = {}
            for anchor_id in anchors:
                anchor = await session.get(Projection, {"company_id": cid, "entity_id": anchor_id},
                                           populate_existing=True)
                out[anchor_id] = float(await aggregate_sellable_quantity_for_anchor(session, cid, anchor))
            return out

        # The agreed figure is written under the link namespace, which comes before item rows.
        await lock_external_identity_namespace(session, cid, "shopify")
        before = await sellable()
        short: list[str] = []
        locked, holding = await _line_stock(session, cid, entity_id, lines, bound)
        out, line_of = await _lots_out(session, cid, entity_id, doc.state, locked.values())
        returned = await returned_from(session, cid, list(out))
        drawn = await _lines_drawn(session, cid, entity_id, list(locked))
        for i in bound:
            li = lines[i]
            restocked_qty = float(li.get("shopify_restocked") or 0)
            quantity, draws = float(li.get("quantity") or 0), stock_quantity(li)
            if sent := [eid for eid, line in line_of.items() if line == i]:
                # Shipped: the stock is a person's to change, and theirs to settle when Shopify
                # restocked or changed what was sent and the goods still out do not match it.
                shipped = float(sum_quantities(out[eid].state.get("quantity") or 0 for eid in sent))
                still_out = shipped - float(sum_quantities(returned[eid][0] for eid in sent if eid in returned))
                wanted = max(draws - restocked_qty, 0)
                if (restocked_qty or draws != shipped) and still_out != wanted:
                    short.append(f"{ref}: {li.get('sku')} {still_out:g} shipped, {wanted:g} on the Shopify order")
                continue
            if not holding.get(i) and li.get("line_id") in drawn:
                continue  # drawn before and holding nothing now: the goods were given back
            if 0 < restocked_qty < quantity:
                short.append(f"{ref}: {li.get('sku')} {restocked_qty:g} of {quantity:g} restocked")
                continue
            if restocked_qty >= quantity and not holding.get(i):
                continue
            row = await _get_doc(session, cid, entity_id, for_update=True)
            try:
                async with session.begin_nested():
                    await _reserve_lines_impl(row, entity_id, "available" if restocked_qty else "reserved", [i],
                                              actor, session, may_acquire=True, commit=False)
            except HTTPException as refused:
                detail = refused.detail
                short.append(f"{ref}: {detail.get('message') if isinstance(detail, dict) else detail}")
        row = await session.get(Projection, {"company_id": cid, "entity_id": entity_id}, populate_existing=True)
        if row.state.get("amount_outstanding") != doc_outstanding:
            # A lot carved for a line rebinds the line, and a line change makes the document
            # projection count what is owed from payments recorded here, which a Shopify
            # invoice has none of: it keeps the figure the store stated.
            await emit_event(
                session, company_id=cid, entity_id=entity_id, entity_type="doc", event_type="doc.updated",
                data={"fields_changed": {"amount_outstanding": {
                    "old": row.state.get("amount_outstanding"), "new": doc_outstanding}}},
                actor_id=actor.id, location_id=None, source="connector",
                idempotency_key=str(uuid.uuid4()), metadata_={})
        after = await sellable()
        for anchor_id in anchors:
            if not (delta := after[anchor_id] - before[anchor_id]):
                continue
            anchor = await session.get(Projection, {"company_id": cid, "entity_id": anchor_id})
            agreed = external_link_for_state(anchor.state or {}, "shopify").get("stock_agreed")
            if agreed:
                await set_external_link_state(session, cid, anchor_id, "shopify", link_updates={
                    "stock_agreed": {**agreed, "available": float(agreed["available"]) + delta}}, source="connector")
        await session.commit()
        return short


def _shopify_charges(order: dict, currency: str | None) -> tuple[list[dict], float, float]:
    """What a Shopify order record charged, part by part: (lines, shipping, tax). Each line is
    after every discount allocated to it, duties and other fees are lines of their own, shipping
    is after its discounts, and when the shop's prices include tax (``taxes_included``) each line
    and shipping line is net of the taxes it states, so lines, shipping and tax add up to what
    the order charged. A record stating no discount, shipping or tax charges none."""
    def net(gross, part: dict):
        taxes = money_total(t.get("price") or 0 for t in part.get("tax_lines") or [])
        return money_net(gross, taxes) if order.get("taxes_included") else to_decimal(gross)

    lines = []
    for li in order.get("line_items", []):
        qty = (q if (q := to_float(li.get("quantity"), tolerant=True)) is not None else 1)
        price = (to_float(li.get("price"), tolerant=True) or 0.0)
        discounts = money_total(d.get("amount") or 0 for d in li.get("discount_allocations") or [])
        line_total = _amt(net(money_net(_line_total(None, qty, price, currency), discounts), li), currency)
        lines.append({
            "name": li.get("title", ""),
            "quantity": qty,
            "unit_price": to_stored_float(unit_price_from_total(line_total, qty, currency or "")) if qty else price,
            "line_total": line_total,
        })
    for name, key in (("Duties", "total_duties"), ("Additional fees", "total_additional_fees")):
        if amount := _amt(order.get(key) or 0, currency):
            lines.append({"name": name, "quantity": 1, "unit_price": amount, "line_total": amount})
    shipping = _amt(money_total(net(sl.get("discounted_price") or 0, sl)
                                for sl in order.get("shipping_lines") or []), currency)
    return lines, shipping, _amt(order.get("total_tax") or 0, currency)


def _shopify_settlement(order: dict, total) -> tuple:
    """What a Shopify order record proves of its settlement against the invoice ``total``:
    (paid, owing, changed). ``paid`` is what the shop received (the outstanding figure is never
    read as cash, since a refund, a credit or an edit moves it too), recorded only on a plain sale:
    not cancelled, no edit (current total is the total), nothing refunded, and total less received
    is exactly what is owing. ``changed``: the stated figures when they are not such a sale,
    else None. A record stating no figures proves no payment (paid 0) and no change. ``owing``
    is the store's outstanding figure, None when the record states none."""
    from decimal import Decimal

    from celerp.services.money import to_decimal

    def figure(key):
        value = order.get(key)
        return None if value in (None, "") else to_decimal(value)

    owing, received = figure("total_outstanding"), figure("total_received")
    if owing is None or received is None:
        return Decimal(0), owing, None
    current, refunded = figure("current_total_price"), figure("total_refunded")
    plain = (not order.get("cancelled_at") and current == total and refunded == 0
             and Decimal(0) <= received <= total and total - received == owing)
    if plain:
        return received, owing, None
    return Decimal(0), owing, [str(x) for x in (owing, received, current, refunded, order.get("cancelled_at"))]


async def _owner_actor(session, cid, shop: str):
    """The company's owner, in whose name a sale ``shop`` made is issued and posted."""
    from types import SimpleNamespace

    from sqlalchemy import select

    from celerp.accounting_roles import Refused
    from celerp.models.accounting import UserCompany

    owner_id = (await session.execute(
        select(UserCompany.user_id).where(
            UserCompany.company_id == cid,
            UserCompany.role == "owner",
        ).order_by(UserCompany.id).limit(1)
    )).scalar_one_or_none()
    if owner_id is None:
        raise Refused("connectors.sale_needs_owner", shop=shop)
    return SimpleNamespace(id=owner_id)


async def invoices_awaiting_issue(company_id: str, connector: str, refused: dict | None = None) -> list[dict]:
    """The attention list of ``connector``'s orders sync: each invoice it imported that is a
    draft nobody issued in a company under a tax authority obligation, or one the accounting
    system issued that nobody has yet recorded as reported or reported. ``refused`` holds, by
    platform id, the refusal an issue tried in this run met."""
    import uuid

    from sqlalchemy import or_, select

    from celerp import connectors as _connectors
    from celerp.accounting_roles import catalog_refusal
    from celerp.compliance import obligation
    from celerp.db import SessionLocal
    from celerp.models.company import Company
    from celerp.models.projections import Projection

    prefix = f"doc:{synced_invoice_key(connector)}"
    cid = uuid.UUID(str(company_id))
    async with SessionLocal() as session:
        company = await session.get(Company, cid)
        if company is None or obligation.named(company.settings or {}) is None:
            return []
        rows = (await session.execute(
            select(Projection.entity_id, Projection.state["ref_id"].as_string(),
                   Projection.state["issued_in"].as_string()).where(
                Projection.company_id == cid,
                Projection.entity_type == "doc",
                Projection.entity_id.startswith(prefix, autoescape=True),
                Projection.state["status"].as_string() == "draft",
                # An accounting system's own draft is nobody's to issue here yet.
                or_(Projection.state["origin"].as_string().is_distinct_from("accounting_system"),
                    Projection.state["issued_in"].as_string().is_not(None)),
                # An issue the authority has yet to answer keeps the status, with its legal facts.
                Projection.state["legal_facts"].as_string().is_(None),
            ).order_by(Projection.entity_id)
        )).all()
    return [{
        "id": entity_id[len(prefix):], "label": ref_id or entity_id[len(prefix):], "doc_id": entity_id,
        "reason": (refused or {}).get(entity_id[len(prefix):]) or (
            catalog_refusal("connectors.attention_issued_elsewhere",
                            platform=_connectors.get(issued_in).display_name)
            if issued_in else catalog_refusal("connectors.attention_awaits_issue")),
    } for entity_id, ref_id, issued_in in rows]


def _issued_on(day: str) -> dict:
    """The day an accounting system issued the invoice, as the document's own date; nothing
    when the record states none."""
    return {"issue_date": day} if day else {}


def _as_ordered(state: dict) -> tuple:
    """What an order sells, as a platform's mapping and the invoice both state it."""
    from celerp.services.money import to_decimal

    return (state.get("currency"), to_decimal(state.get("total") or 0), [
        (li.get("name") or "", to_decimal(li.get("quantity") or 0), to_decimal(li.get("unit_price") or 0))
        for li in state.get("line_items") or []])


def _left_by_a_person(state: dict) -> bool:
    """Whether a person issued a shop order's invoice, recorded a payment or credit on it, or
    put it back to draft: from then on it is theirs, and the import never rewrites it."""
    return bool(state.get("finalized") or state.get("revert_count") or state.get("payments")
                or state.get("credited"))


async def _last_imported(session, cid, entity_id: str) -> tuple[dict, bool]:
    """(the order as the import last wrote it on the invoice, whether a person corrected its
    lines since). Choosing the customer prices the lines anew, which is no correction."""
    from sqlalchemy import select

    from celerp.models.ledger import LedgerEntry

    mine = (LedgerEntry.company_id == cid, LedgerEntry.entity_id == entity_id)
    last = (await session.execute(select(LedgerEntry.id, LedgerEntry.data).where(
        *mine, LedgerEntry.event_type == "doc.created", LedgerEntry.source == "connector",
    ).order_by(LedgerEntry.id.desc()).limit(1))).first()
    if last is None:
        return {}, False
    edits = [data.get("fields_changed") or {} for data in await session.scalars(select(LedgerEntry.data).where(
        *mine, LedgerEntry.event_type == "doc.updated", LedgerEntry.id > last.id))]
    return last.data, any(
        "contact_id" not in edit and "line_items" in edit
        and _as_ordered({"line_items": edit["line_items"].get("old")})
        != _as_ordered({"line_items": edit["line_items"].get("new")}) for edit in edits)


def _lines_changed(was: dict, now: dict) -> str:
    """The quantities and the total an order changed, as "Tee: 2 → 3, 150.00 → 200.00 USD"."""
    from celerp.services.money import money_display, to_decimal
    from celerp.services.units import plain_number

    def counted(state: dict) -> dict:
        out: dict = {}
        for li in state.get("line_items") or []:
            out[li.get("name") or ""] = out.get(li.get("name") or "", 0) + to_decimal(li.get("quantity") or 0)
        return out

    old, new, currency = counted(was), counted(now), now.get("currency")
    parts = [f"{name}: {plain_number(old.get(name, 0))} → {plain_number(new.get(name, 0))}"
             for name in {**old, **new} if old.get(name, 0) != new.get(name, 0)]
    totals = [money_display(state.get("total") or 0, currency) for state in (was, now)]
    return ", ".join([*parts, f"{totals[0]} → {totals[1]} {currency or ''}".strip()])


def _shop_order_change(state: dict, was: dict, data: dict, source: str) -> dict | None:
    """What a shop order (``data``) changed since the import last wrote it (``was``) on an
    invoice that is a person's now (``state``), as the line that asks them to settle it; None
    when nothing did, or when the invoice already owes what the shop says is left to pay."""
    from celerp.accounting_roles import catalog_refusal
    from celerp.services.money import money_display, to_decimal

    def owing(record: dict):
        return to_decimal(record.get("amount_outstanding") or 0)

    if data.get("shop_reversal") != was.get("shop_reversal"):
        return catalog_refusal("connectors.attention_order_reversed", service=source)
    if _as_ordered(data) != _as_ordered(was):
        return catalog_refusal("connectors.attention_order_lines_changed", service=source,
                               change=_lines_changed(was, data))
    if owing(data) in (owing(was), owing(state)):
        return None
    if owing(data) > owing(was):  # a payment taken back
        return catalog_refusal("connectors.attention_order_reversed", service=source)
    return catalog_refusal("connectors.attention_order_paid", service=source,
                           owing=f"{money_display(owing(data), data.get('currency'))} {data.get('currency') or ''}".strip())


async def _issued_invoice_change(session, company_id: str, entity_id: str, data: dict, *, paid, paid_on,
                                 refunded, changed, source: str) -> str:
    """A platform's record of an invoice that is not the import's to rewrite, met again. The
    invoice stays as it is, and what needs a person waits for them as a GovernedChange with the
    signature they reconcile.

    Issued under a tax authority obligation: a refund, or an order that no longer matches the
    invoice (or whose platform figures, ``changed``, are not a plain sale and so are part of the
    signature), waits; a payment is recorded. A shop order's that a person has worked on
    (_left_by_a_person): whatever the order changed since the import last wrote it
    (_shop_order_change) waits."""
    import hashlib
    import json
    import uuid

    from celerp.accounting_roles import catalog_refusal
    from celerp.connectors.base import GovernedChange
    from celerp.models.projections import Projection
    from celerp.services.doc_balance import amount_due
    from celerp.services.money import to_decimal

    row = await session.get(Projection, (uuid.UUID(str(company_id)), entity_id), populate_existing=True)
    if paid is None:
        paid = amount_due(data) - to_decimal(data.get("amount_outstanding") or 0)
    ordered = _as_ordered(data)
    signature = hashlib.sha256(
        json.dumps([ordered, paid, refunded, *([changed] if changed else [])], default=str, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    if not (row.state or {}).get("legal_facts"):
        reason = _shop_order_change(row.state, (await _last_imported(session, row.company_id, entity_id))[0], data, source)
        if reason is None:
            return "noop"
        raise GovernedChange(reason, doc_id=entity_id, signature=signature)
    if refunded:
        raise GovernedChange(catalog_refusal("connectors.attention_issued_refund", service=source),
                             doc_id=entity_id, signature=signature)
    if changed or ordered != _as_ordered(row.state or {}):
        raise GovernedChange(catalog_refusal("connectors.attention_issued_changed", service=source),
                             doc_id=entity_id, signature=signature)
    return await _record_reported_payment(session, company_id, entity_id, paid=paid, paid_on=paid_on,
                                          source=source)


async def _record_reported_payment(session, company_id: str, entity_id: str, *, paid, paid_on: str | None,
                                   source: str) -> str:
    """Bring the payments of an issued invoice up to ``paid``, the amount its platform reports
    paid in all: the difference is one payment through apply_doc_payment, keyed on that amount,
    so a part payment and the rest are two and a record read again is none. A payment that
    cannot be recorded yet (the authority has not answered, no deposit account takes it) raises
    GovernedChange carrying it, for a later run."""
    import uuid

    from fastapi import HTTPException

    from celerp.accounting_roles import catalog_refusal
    from celerp.connectors.base import GovernedChange
    from celerp.models.company import Company
    from celerp.services.business_time import business_date_of
    from celerp.services.doc_balance import amount_due, outstanding_balance
    from celerp.services.money import to_stored_float
    from celerp_docs.routes import _get_doc, apply_doc_payment
    from celerp_docs.routes_payments import deposit_account, require_online_deposit_account

    cid = uuid.UUID(str(company_id))
    doc = await _get_doc(session, cid, entity_id, for_update=True)
    state = doc.state or {}
    balance = outstanding_balance(state)
    owed = paid - (amount_due(state) - balance) if balance is not None else 0
    if owed <= 0:
        await session.rollback()
        return "noop"
    payment = {"paid": str(paid), "paid_on": paid_on}
    # The platform's record and the amount it reports paid in all name the payment.
    key = f"{entity_id.removeprefix('doc:')}:payment:{format(paid.normalize(), 'f')}"
    if (state.get("legal_facts") or {}).get("issuing"):
        await session.rollback()
        raise GovernedChange(catalog_refusal("connectors.attention_payment_waits", service=source),
                             doc_id=entity_id, payment=payment)
    company = await session.get(Company, cid)
    day = business_date_of(paid_on, (company.settings or {}).get("timezone"))
    try:
        bank_code = await deposit_account(session, cid)
        await require_online_deposit_account(session, cid, bank_code)
        actor = await _owner_actor(session, cid, source)
        await apply_doc_payment(
            session, cid, entity_id,
            {"amount": to_stored_float(owed), "payment_date": day, "currency": state.get("currency"),
             "method": source.lower(), "reference": key, "bank_account": bank_code},
            source=source.lower(), actor_id=actor.id, idempotency_key=key, commit=False,
        )
    except HTTPException as refused:
        await session.rollback()
        raise GovernedChange(refused.detail, doc_id=entity_id, payment=payment) from refused
    await session.commit()
    return "updated"


async def record_waiting_payment(company_id: str, source: str, entry: dict) -> None:
    """Record the payment an attention ``entry`` of an orders sync holds (GovernedChange's
    ``payment``), for a run that does not read the order again; raises GovernedChange while it
    still waits."""
    from celerp.db import SessionLocal
    from celerp.services.money import to_decimal

    async with SessionLocal() as session:
        await _record_reported_payment(
            session, company_id, entry["doc_id"], paid=to_decimal(entry["payment"]["paid"]),
            paid_on=entry["payment"].get("paid_on"), source=source)


def _imported_invoice_markers() -> tuple[str, ...]:
    """The state keys naming the platform record an imported invoice came from."""
    from celerp.connectors import all_connectors

    return tuple(c.imported_doc_marker for c in all_connectors() if c.imported_doc_marker)


def _unlinked(state: dict, platform: str) -> bool:
    """Whether an invoice was made in Celerp and ``platform`` holds none known to be it."""
    return not any(state.get(m) for m in (*_imported_invoice_markers(), f"{platform}_invoice_id"))


async def _invoice_for_push(session, row, books: str, platform: str) -> dict:
    """An invoice as the outbound pushes read it. ``issued``: it is owed, so it may be sent;
    a draft or a void one never is. One that names no currency is in the ``books``' own. Its
    customer is its contact here, by the id ``platform`` knows it by (None when it knows none)
    and by ``customer_names``, every name it goes by, the invoice's own first."""
    from celerp.models.projections import Projection

    state = row.state or {}
    contact = await session.get(Projection, (row.company_id, state.get("contact_id") or ""))
    party = (contact.state or {}) if contact is not None else {}
    names = [str(n) for n in (
        state.get("contact_name"), party.get("name"), party.get("company_name"),
        state.get("contact_company_name"), state.get("customer_name")) if n]
    currency = state.get(CURRENCY) or books
    lines = state.get("line_items") or []
    subtotal = money_total(document_line_amount(line, currency) or 0 for line in lines)
    return {
        "entity_id": row.entity_id,
        "ref_id": state.get("ref_id") or state.get("doc_number"),
        "line_items": lines,
        "discount": to_stored_float(document_discount_amount(state, subtotal, currency) or 0, posted=True),
        "shipping": to_float(state.get("shipping") or 0),
        "tax": to_stored_float(doc_tax(state), posted=True),
        "total": state.get("total"),
        CURRENCY: currency,
        "customer_name": next(iter(names), ""),
        "customer_names": {_plain(n) for n in names},
        "customer_external_id": (party.get("attributes") or {}).get(f"{platform}_id")
        or state.get("customer_external_id"),
        "issued": (state.get("status") or "draft") not in UNISSUED_STATUSES,
    }


async def list_unsynced_invoices(company_id: str, platform: str) -> list[dict]:
    """Native CelERP invoices that are candidates to push out to `platform`.

    Returns issued invoices that did NOT originate from an external platform (no
    *_order_id / *_invoice_id marker) and are not yet stamped as pushed to this
    platform ({platform}_invoice_id). The outbound push stamps that id via a
    doc.pushed event (see doc_projections) so a pushed invoice drops off this list
    on the next run and is never created twice.
    """
    import uuid as _uuid
    from celerp.db import SessionLocal
    from celerp.models.company import Company
    from celerp.models.projections import Projection
    from sqlalchemy import select

    cid = _uuid.UUID(str(company_id))
    async with SessionLocal() as session:
        books = books_currency((await session.get(Company, cid)).settings or {})
        rows = (await session.execute(
            select(Projection).where(
                Projection.company_id == cid,
                Projection.entity_type == "doc",
                Projection.state["doc_type"].as_string() == "invoice",
            )
        )).scalars().all()
        return [
            push
            for r in rows
            if _unlinked(st := r.state or {}, platform)
            and not (platform in {"quickbooks", "xero", "celerp"} and st.get("accounting_sync_excluded"))
            and (push := await _invoice_for_push(session, r, books, platform))["issued"]
        ]


async def invoice_for_push(company_id: str, entity_id: str, platform: str) -> dict | None:
    """One invoice as list_unsynced_invoices returns it, plus `pushed_id` (its
    {platform}_invoice_id, if already pushed) and `imported` (it came from a
    platform). None when there is no such invoice."""
    import uuid as _uuid
    from celerp.db import SessionLocal
    from celerp.models.company import Company
    from celerp.models.projections import Projection

    cid = _uuid.UUID(str(company_id))
    async with SessionLocal() as session:
        books = books_currency((await session.get(Company, cid)).settings or {})
        row = await session.get(Projection, {"company_id": cid, "entity_id": entity_id})
        state = (row.state or {}) if row is not None else {}
        if state.get("doc_type") != "invoice":
            return None
        if platform in {"quickbooks", "xero", "celerp"} and state.get("accounting_sync_excluded"):
            return None
        invoice = await _invoice_for_push(session, row, books, platform)
    return {
        **invoice,
        "pushed_id": state.get(f"{platform}_invoice_id"),
        "imported": any(state.get(m) for m in _imported_invoice_markers()),
    }


async def mark_doc_pushed(
    company_id: str, entity_id: str, platform: str, external_id: str, entity: str = "invoice"
) -> None:
    """Outbound write-back: stamp the external id a platform returned onto the doc, so a
    re-run's list_unsynced_invoices skips it and it is never created on the platform twice.
    Idempotent per (platform, entity, external_id)."""
    from celerp.db import SessionLocal
    from celerp.events.engine import emit_event

    async with SessionLocal() as session:
        await emit_event(
            session, company_id=company_id, entity_id=entity_id, entity_type="doc",
            event_type="doc.pushed",
            data={"platform": platform, "external_id": str(external_id), "entity": entity},
            actor_id=None, location_id=None, source="connector",
            idempotency_key=f"{platform}:pushed:{entity}:{external_id}",
            metadata_={},
        )
        await session.commit()


async def _emit_doc(
    session, company_id: str, data: dict, idem_key: str,
    external_identity: tuple[str, str] | None = None, operation: str | None = None, *, origin: str | None,
    platform: str | None = None, issue: str | None = None,
    paid=None, paid_on: str | None = None, refunded=None, changed=None,
) -> str:
    # ``paid``, ``paid_on``, ``refunded``, ``changed``: what the platform reports settled when it
    # says more than the mapped balance does (the amount paid in all, the day, what it refunded
    # or credited, None when nothing; its figures when they are not a plain sale); they matter
    # only under a tax authority obligation: the shop order a sync issues (``issue``) is issued
    # with its payment, or held as a draft when refunded or changed, and an issued invoice
    # meets them in ``_issued_invoice_change``.
    # ``operation``: the first sync importing the document, recorded on its creation only.
    # ``issue``: the shop whose order is a sale made now, so under a tax authority obligation
    # its draft is issued here; None for an invoice another system already issued.
    # ``platform``: the accounting system an ``accounting_system`` document comes from; its
    # standing fund default, when active, is the document's fund choice at first arrival.
    # connector_upsert keys the projection on idem_key (the unique platform id), NOT the
    # human ref_id/DocNumber — two source invoices can share a DocNumber (QB allows it)
    # and would otherwise collapse into one doc. A changed re-import updates the same doc.
    # Returns "created", "updated", or "noop".
    import uuid

    from fastapi import HTTPException

    from celerp import connectors as _connectors
    from celerp.connectors.base import IssueRefused, first_sync_metadata
    from celerp.events.engine import connector_upsert
    from celerp.models.projections import Projection
    from celerp.services.doc_balance import amount_due
    from celerp.services.journal_accounts import hold_fund_ledger
    from celerp.services.money import to_stored_float
    from celerp.services.peer_lines import connection_default
    from celerp_docs.routes import held_issued_in, write_fund_choices

    default = None
    if origin == "accounting_system":
        await hold_fund_ledger(session, company_id)  # before the document row
        default = await connection_default(session, company_id, origin, platform)
    upsert = dict(
        company_id=company_id, entity_type="doc", event_type="doc.created", idem_key=idem_key,
        external_identity=external_identity, metadata_=first_sync_metadata(operation),
    )
    entity_id = f"doc:{idem_key}"
    edited = False
    if issue and (row := await session.get(Projection, (uuid.UUID(str(company_id)), entity_id))):
        state = row.state or {}
        if not state.get("legal_facts"):
            was, corrected = await _last_imported(session, row.company_id, entity_id)
            edited = corrected and state.get("status") == "draft"  # a draft that waits to be issued
            if _left_by_a_person(state) or (edited and _as_ordered(data) != _as_ordered(was)):
                return await _issued_invoice_change(
                    session, company_id, entity_id, data, paid=paid, paid_on=paid_on, refunded=refunded,
                    changed=changed, source=issue)
    try:
        async with session.begin_nested():
            outcome = await connector_upsert(session, data=data, origin=origin, **upsert)
    except HTTPException as refused:
        # The one place a synchronized invoice meets a tax authority obligation; the event
        # engine's refusal decides, so the sync holds no second rule of what is governed.
        key = refused.detail.get("message_key") if isinstance(refused.detail, dict) else None
        if key in ("compliance.issue_issued", "compliance.issue_sending"):
            # Issued here already: that invoice is the legal record, and a later change in
            # the platform never rewrites it. What the platform reports paid is a payment.
            return await _issued_invoice_change(
                session, company_id, entity_id, data, paid=paid, paid_on=paid_on, refunded=refunded,
                changed=changed, source=issue or _connectors.get(platform).display_name)
        if key != "compliance.issue_unchecked":
            raise
        # It would arrive issued without the check before issuing, so it is held as a draft.
        # A shop order is a sale made now, so it is issued. An invoice an accounting system
        # already issued names that system (``issued_in``): it keeps its number and date, and
        # whether the authority has it is a person's to say (finalize_document), since that
        # system may have reported it.
        # A shop's draft owes its total: what the shop received is booked as a payment once
        # it is issued, never carried as a balance the invoice states.
        held = ({**data, "status": "draft", "amount_outstanding": to_stored_float(amount_due(data))}
                if issue else held_issued_in(data, platform))
        # A person's correction of the draft's lines is issued as they made it.
        outcome = "noop" if edited else await connector_upsert(session, data=held, origin=origin, **upsert)
        if issue:
            from celerp.accounting_roles import catalog_refusal
            from celerp_docs.routes import finalize_document

            if refunded or changed:
                # Not a plain sale any more: issuing it would state a sale the shop no longer has.
                await session.commit()
                raise IssueRefused(catalog_refusal("connectors.attention_changed_before_issue", service=issue))
            cid = uuid.UUID(str(company_id))
            actor = await _owner_actor(session, cid, issue)
            try:
                async with session.begin_nested():
                    await finalize_document(entity_id, cid, actor, session, commit=False)
            except HTTPException as unissued:
                await session.commit()
                raise IssueRefused(unissued.detail) from unissued
            outcome = "updated" if outcome == "noop" else outcome
            # What the shop received is recorded on the invoice just issued, in its own step: one
            # that cannot be yet waits on the sync's attention list (GovernedChange) and the issue stands.
            await session.commit()
            if paid:
                await _record_reported_payment(session, company_id, entity_id, paid=paid, paid_on=paid_on,
                                               source=issue)
    if outcome == "created" and default is not None:
        row = await session.get(Projection, (uuid.UUID(str(company_id)), entity_id), populate_existing=True)
        await write_fund_choices(session, company_id, entity_id, row.state or {}, actor_id=default.set_by,
                                 idempotency_key=f"{idem_key}:{default.source}", source=default.source,
                                 lines={}, document=default.fund, every=default.fund)
    await session.commit()
    return outcome


def _hashed_number(v) -> float | int:
    """A number as the stored Woo hashes read it since they were first released: to_float(v), which
    reads like float(), and the int 0 for a missing, blank or unreadable value. Frozen: any change
    gives every stored fingerprint and reconciliation signature a new meaning. Never a money figure."""
    try:
        return 0 if v is None or v == "" else to_float(v)
    except (TypeError, ValueError):
        return 0


def _woocommerce_commercial_fingerprint(order: dict) -> str:
    """Stable financial identity of a Woo order, excluding lifecycle status metadata.

    The hash is stored (woocommerce_source_fingerprint) and compared on every later sync, so its
    input keeps the meaning released builds gave it: every number is read by _hashed_number and
    the lines of one product are summed as floats in line order. This is an identity, never a
    figure: summing them exactly would give an unchanged order a new identity after upgrade."""
    import hashlib
    import json

    lines: dict[tuple[str, str, str], dict] = {}
    for li in order.get("line_items", []):
        key = (
            str(li.get("product_id") or ""),
            str(li.get("variation_id") or ""),
            str(li.get("sku") or "").strip().casefold(),
        )
        entry = lines.setdefault(key, {"quantity": 0.0, "total": 0.0, "total_tax": 0.0})
        for field in entry:
            entry[field] += _hashed_number(li.get(field))
    payload = {
        "currency": order.get("currency"),
        "lines": sorted(((*k, *v.values()) for k, v in lines.items())),
        "shipping": sorted(
            (str(x.get("method_id") or ""), str(x.get("method_title") or ""),
             _hashed_number(x.get("total")), _hashed_number(x.get("total_tax")))
            for x in order.get("shipping_lines", [])
        ),
        "fees": sorted(
            (str(x.get("name") or ""), _hashed_number(x.get("total")), _hashed_number(x.get("total_tax")))
            for x in order.get("fee_lines", [])
        ),
        "total_tax": _hashed_number(order.get("total_tax")),
        "total": _hashed_number(order.get("total")),
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode()).hexdigest()


def woocommerce_reconciliation_signature(order: dict) -> str:
    """Identity of the order state a person reconciles by hand: its commercial
    fingerprint, its status and its refunds. Any later change produces a new
    signature, so the order needs attention again."""
    import hashlib
    import json

    payload = {
        "fingerprint": _woocommerce_commercial_fingerprint(order),
        "status": str(order.get("status") or "").lower(),
        "refunds": sorted(
            (str(r.get("id") or ""), _hashed_number(r.get("total")))
            for r in order.get("refunds") or []
        ),
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


class WooCommerceReconciliationRequired(ValueError):
    """A WooCommerce order change Celerp will not apply on its own. A person
    reconciles it by hand and marks this ``signature`` reconciled."""

    def __init__(self, message: str, signature: str):
        super().__init__(message)
        self.signature = signature


class WooCommerceReconciliationChanged(ValueError):
    """The order changed since the person reviewed it."""


class WooCommerceNumberHeld(ValueError):
    """A new WooCommerce order whose WOO- number another record holds. Celerp never numbers
    an incoming order on its own, since the holder is often this order imported by hand and
    a second import would book the sale and its stock twice. A person either marks this
    ``signature`` reconciled (the holder is this order) or imports it under ``number_held``'s
    next free number. ``detail`` is the refusal naming the holder and both ways out."""

    def __init__(self, detail: dict, signature: str, number_held: dict):
        super().__init__(detail["message"])
        self.detail = detail
        self.signature = signature
        self.number_held = number_held


async def _woocommerce_order_number(session, cid, order: dict, entity_id: str, existing_state: dict,
                                    take_next: bool) -> str:
    """The number a WooCommerce order is to be stored under, which the writer checks like every
    number Celerp issues (require_number_free). An imported order keeps the number it was stored
    under. A new one takes WOO- plus the store's number; while another record holds it, the
    order is refused (WooCommerceNumberHeld) unless a person asked for it to take the next free
    WOO-<n>-<k>, k from 2."""
    from celerp.models.projections import strip_number
    from celerp_docs.sequences import number_holder

    if existing_state.get("ref_id"):
        return existing_state["ref_id"]
    number = strip_number(f"WOO-{order.get('number') or order.get('id')}")
    holder = await number_holder(session, cid, number, exclude_entity_id=entity_id)
    if holder is None:
        return number
    k = 2
    while await number_holder(session, cid, f"{number}-{k}", exclude_entity_id=entity_id):
        k += 1
    next_number = f"{number}-{k}"
    if take_next:
        return next_number
    raise WooCommerceNumberHeld(
        catalog_refusal("documents.err_woo_number_held", number=number, holder=holder.shown, next=next_number),
        woocommerce_reconciliation_signature(order),
        {"number": number, "holder": holder.shown, "holder_id": holder.entity_id, "next_number": next_number},
    )


async def _lock_woocommerce_order(session, cid, order_id: str) -> None:
    """Serialize every change to one external order (webhook, sync, a person).

    Lock order: the company, then this order, then the WooCommerce link namespace, all
    before any doc or item row, because holding or posting the order may change the
    links of the products it touches."""
    from sqlalchemy import text

    from celerp.services.company_lock import lock_company
    from celerp_inventory.services import lock_external_identity_namespace

    await lock_company(session, cid)
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
        {"k": f"woocommerce-order:{cid}:{order_id}"},
    )
    await lock_external_identity_namespace(session, cid, "woocommerce")


# The source state of an imported order WooCommerce no longer returns (deleted,
# or moved to the trash). A person reconciles it by hand like any other change.
WOOCOMMERCE_ORDER_GONE = "gone"


async def _set_woocommerce_order_stock_paused(session, cid, doc, paused: bool) -> None:
    """Pause outbound stock sync for the linked products on one order
    (``paused``), or resume it for those no other open reconciliation still
    touches. Paused while a person reconciles a refund, so Celerp stock never
    overwrites a restock the merchant chose in WooCommerce."""
    from celerp.connectors.product_links import (
        external_link_for_state,
        woocommerce_order_anchor_ids,
        woocommerce_products_awaiting_reconciliation,
    )
    from celerp_inventory.services import set_external_link_state
    from celerp.models.projections import Projection

    anchors = await woocommerce_order_anchor_ids(session, cid, doc)
    held = set(anchors) if paused else await woocommerce_products_awaiting_reconciliation(session, cid)
    for anchor_id in anchors:
        anchor = await session.get(Projection, {"company_id": cid, "entity_id": anchor_id})
        want = anchor_id in held
        link = external_link_for_state((anchor.state or {}) if anchor else {}, "woocommerce")
        if link and (link.get("inventory_sync_paused") is True) != want:
            await set_external_link_state(
                session, cid, anchor_id, "woocommerce",
                link_updates={"inventory_sync_paused": want},
                source="connector",
            )


async def _record_woocommerce_hold(
    session, cid, doc, *, reason: str | None, signature: str | None, wc_status: str,
) -> bool:
    """Record on an imported order the change waiting on a person (``reason``,
    None once nothing waits) and the source state under review (``signature``,
    None once nothing is under review). Only a mark for that same signature
    reconciles it, and a mark on the order as missing ends once it is back."""
    import uuid

    from celerp.events.engine import emit_event

    state = doc.state or {}
    wanted = {
        "woocommerce_status": wc_status,
        "woocommerce_reconciliation_required": reason,
        "woocommerce_reconciliation_signature": signature,
    }
    if (
        signature != WOOCOMMERCE_ORDER_GONE
        and state.get("woocommerce_reconciled_signature") == WOOCOMMERCE_ORDER_GONE
    ):
        wanted["woocommerce_reconciled_signature"] = None
    fields = {
        key: {"old": state.get(key), "new": value}
        for key, value in wanted.items()
        if state.get(key) != value
    }
    if fields:
        await emit_event(
            session, company_id=cid, entity_id=doc.entity_id, entity_type="doc",
            event_type="doc.updated", data={"fields_changed": fields},
            actor_id=None, location_id=None, source="connector",
            idempotency_key=str(uuid.uuid4()), metadata_={},
        )
    return bool(fields)


async def set_woocommerce_order_reconciled(
    session, company_id: str, order_id: str, *,
    signature: str, reconciled: bool, reason: str | None, actor_id,
) -> None:
    """Record (``reconciled``) or withdraw a person's note that they reconciled
    the WooCommerce order change with this ``signature`` by hand. The import
    leaves the order alone while its source still matches the signature, and
    stock sync resumes for its products once no other open order touches them;
    withdrawing puts ``reason`` back as the order's reconciliation note and
    pauses stock again at once. Raises WooCommerceReconciliationChanged when
    the order now waits on a different change. Caller commits."""
    import uuid

    from celerp.events.engine import emit_event
    from celerp.models.projections import Projection

    cid = uuid.UUID(str(company_id))
    await _lock_woocommerce_order(session, cid, order_id)
    entity_id = f"doc:woocommerce:order:{order_id}"
    doc = await session.get(
        Projection, {"company_id": cid, "entity_id": entity_id},
        with_for_update=True, populate_existing=True,
    )
    if doc is None or doc.entity_type != "doc":
        raise Refused("documents.err_woo_order_missing", order_id=order_id)
    state = doc.state or {}
    if state.get("woocommerce_reconciliation_signature") != signature:
        raise WooCommerceReconciliationChanged
    wanted = {
        "woocommerce_reconciled_signature": signature if reconciled else None,
        "woocommerce_reconciliation_required": None if reconciled else reason,
    }
    fields = {
        key: {"old": state.get(key), "new": value}
        for key, value in wanted.items()
        if state.get(key) != value
    }
    if fields:
        await emit_event(
            session, company_id=cid, entity_id=entity_id, entity_type="doc",
            event_type="doc.updated", data={"fields_changed": fields},
            actor_id=actor_id, location_id=None, source="connector_ui",
            idempotency_key=str(uuid.uuid4()), metadata_={},
        )
    await _set_woocommerce_order_stock_paused(
        session, cid, doc, bool(wanted["woocommerce_reconciliation_required"])
    )


def _woocommerce_order_customer(order: dict) -> dict | None:
    customer_id = int(order.get("customer_id") or 0)
    if customer_id <= 0:
        return None
    billing = order.get("billing") or {}
    shipping = order.get("shipping") or {}
    return {
        "id": customer_id,
        "first_name": billing.get("first_name"),
        "last_name": billing.get("last_name"),
        "email": billing.get("email"),
        "phone": billing.get("phone"),
        "billing": billing,
        "shipping": shipping,
    }


async def list_imported_woocommerce_order_ids(company_id: str) -> list[str]:
    """WooCommerce order ids imported as Celerp documents that are not void."""
    import uuid

    from sqlalchemy import func, select

    from celerp.db import SessionLocal
    from celerp.models.projections import Projection

    prefix = "doc:woocommerce:order:"
    async with SessionLocal() as session:
        entity_ids = (await session.execute(
            select(Projection.entity_id).where(
                Projection.company_id == uuid.UUID(str(company_id)),
                Projection.entity_type == "doc",
                Projection.entity_id.startswith(prefix, autoescape=True),
                func.coalesce(Projection.state["status"].as_string(), "") != "void",
            )
        )).scalars().all()
    return [entity_id[len(prefix):] for entity_id in entity_ids]


async def hold_missing_woocommerce_order(company_id: str, order_id: str) -> dict | None:
    """An imported order WooCommerce no longer returns waits on a person:
    Celerp never voids it on its own. Record the hold on the order and pause
    stock sync for its products, unless a person already reconciled the
    missing order. Returns the order's attention entry, or None when the order
    was never imported or is void."""
    import uuid

    from celerp.db import SessionLocal
    from celerp.models.projections import Projection

    cid = uuid.UUID(str(company_id))
    entity_id = f"doc:woocommerce:order:{order_id}"
    async with SessionLocal() as session:
        await _lock_woocommerce_order(session, cid, order_id)
        doc = await session.get(
            Projection, {"company_id": cid, "entity_id": entity_id},
            with_for_update=True, populate_existing=True,
        )
        if doc is None or doc.entity_type != "doc" or (doc.state or {}).get("status") == "void":
            return None
        state = doc.state or {}
        label = f"Order {state.get('woocommerce_order_number') or order_id}"
        entry = {
            "id": str(order_id),
            "label": label,
            "reason": f"WooCommerce {label} no longer exists in the store; reconcile it by hand",
            "signature": WOOCOMMERCE_ORDER_GONE,
        }
        if state.get("woocommerce_reconciled_signature") == WOOCOMMERCE_ORDER_GONE:
            entry["reconciled"] = True
        else:
            await _set_woocommerce_order_stock_paused(session, cid, doc, True)
            await _record_woocommerce_hold(
                session, cid, doc, reason=entry["reason"],
                signature=WOOCOMMERCE_ORDER_GONE,
                wc_status=state.get("woocommerce_status"),
            )
        await session.commit()
    return entry


async def _notify_goods_taken(session, company_id, moved: list[dict]) -> None:
    """A store order shipped goods another invoice named: say whose and how much of them the
    invoice loses, in the words the Ship action shows, as a notice that stays until read,
    since nobody is at the screen when a store order completes."""
    from celerp.notifications import service as notif_service
    from celerp_docs.doc_constants import OUTCOME_SHOWN, lot_taken_message
    from ui.i18n import t

    title = "notice.store_order_shipped_set_aside.title"
    for m in OUTCOME_SHOWN["taken_from"]({"taken_from": moved}):
        body, params = lot_taken_message(m, 1, t("documents.lot_no_sku", "en"))
        await notif_service.create(
            session, company_id, "documents", t(title, "en"), t(body, "en", **params),
            action_url=f"/docs/{m['doc_id']}", priority="high",
            i18n={"title": title, "body": body, "params": params})


# WooCommerce takes the goods of an order paid by one of these when it is placed; paid any other
# way, it takes them on the payment.
_WOOCOMMERCE_PAID_LATER = frozenset({"bacs", "cheque", "cod"})


def _woocommerce_stock_taken_at(order: dict):
    """When WooCommerce took the goods of ``order``, which is in a status that takes them; None
    when the order does not state it."""
    from celerp.connectors.woocommerce import gmt_time

    paid = None if order.get("payment_method") in _WOOCOMMERCE_PAID_LATER else order.get("date_paid_gmt")
    return gmt_time(paid or order.get("date_created_gmt"))


async def upsert_order_from_woocommerce(company_id: str, order: dict, operation: str | None = None, *,
                                        take_next_number: bool = False) -> str:
    """Reconcile one WooCommerce order through Celerp's canonical sales lifecycle.

    Draft source data may be refreshed until issuance. Once finalized, commercial
    fields are immutable: only supported lifecycle progress is applied, and a changed
    source fingerprint fails visibly rather than rewriting posted accounting.
    A product line whose goods the item's starting count left out (_left_before_count) is not
    bound to stock (``woocommerce_stock_counted``). When the store may have put them back, a person sets the stock.
    ``take_next_number`` is a person's choice to import a new order whose number
    another record holds under the next free one (_woocommerce_order_number).
    """

    from datetime import datetime, timezone

    from sqlalchemy import select

    from celerp.db import SessionLocal
    from celerp.connectors.base import first_sync_metadata
    from celerp.connectors.woocommerce import gmt_time
    from celerp.events.engine import connector_upsert, emit_event, find_event_by_idempotency
    from celerp.models.company import Company
    from celerp.models.projections import Projection
    from celerp.services.business_time import business_date_of
    from celerp.services.money import allocate_pro_rata, books_currency, to_decimal, to_stored_float
    from celerp.services.pick import consolidate_sales_lots, in_recorded_order, plan_lot_draws, resolve_pick_method
    from celerp.services.units import is_non_stock_line
    from celerp_inventory.projections import FREE_STOCK, OWN_RESERVED, demand_claim, is_item_available
    from celerp.connectors.product_links import external_link_for_state
    from celerp_inventory.services import (
        external_identity_key,
        load_catalog_family_rows,
        resolve_catalog_anchor_for_item,
        resolve_external_product,
        set_external_link,
        set_external_link_state,
    )

    from fastapi import HTTPException

    from celerp.services.payments import WOOCOMMERCE_DEPOSIT_ACCOUNT_KEY
    from celerp_docs.routes_payments import deposit_account, require_online_deposit_account
    from celerp_docs.sequences import require_number_free
    from celerp_docs.routes import (
        finalize_document,
        _fulfill_lines_impl,
        _held_lots,
        _release_holds,
        _reserve_lines_impl,
        _get_doc,
        apply_doc_payment,
        require_payment_bank_currency,
    )
    from celerp.services.doc_balance import amount_due, outstanding_balance
    from celerp_docs.doc_money import refuse_negative_taxes

    order_id = str(order["id"])
    idem_key = f"woocommerce:order:{order_id}"
    entity_id = f"doc:{idem_key}"
    source_fingerprint = _woocommerce_commercial_fingerprint(order)
    signature = woocommerce_reconciliation_signature(order)
    wc_status = str(order.get("status") or "pending").lower()
    currency = str(order.get("currency") or "").upper() or None
    stock_reduced_statuses = frozenset({"on-hold", "processing", "completed"})
    stock_release_statuses = frozenset({"pending", "cancelled", "failed"})
    manual_reconciliation_statuses = frozenset({"refunded"})
    # A partial refund leaves the status, lines and total unchanged; the
    # refunds list is its only trace. Whether stock came back is the
    # merchant's choice, so any refund is reconciled by a person.
    refund_pending = wc_status not in stock_release_statuses and (
        wc_status in manual_reconciliation_statuses or bool(order.get("refunds"))
    )
    handled_statuses = (
        stock_reduced_statuses
        | stock_release_statuses
        | manual_reconciliation_statuses
    )

    # Registered customers are independent CRM records. Import them first so the
    # document can carry a stable contact link (the contact kept after a merge); guest
    # orders, and a customer whose contact the person deleted, keep snapshots.
    contact_id = None
    customer = _woocommerce_order_customer(order)
    if customer is not None:
        from celerp_contacts.services import ContactGone, upsert_contact_from_woocommerce
        try:
            _, contact_id = await upsert_contact_from_woocommerce(company_id, customer)
        except ContactGone:
            contact_id = None

    billing = order.get("billing") or {}
    shipping = order.get("shipping") or {}
    from celerp_contacts.services import _woocommerce_address_text
    contact_name = " ".join(
        p for p in (billing.get("first_name"), billing.get("last_name")) if p
    ).strip() or billing.get("email") or f"WooCommerce order {order.get('number') or order_id}"

    async with SessionLocal() as session:
        cid = __import__("uuid").UUID(str(company_id))
        # One external order may arrive simultaneously by webhook, manual sync, and
        # scheduled reconciliation. Serialize its full materialize/post transition.
        await _lock_woocommerce_order(session, cid, order_id)

        existing = await session.get(
            Projection, {"company_id": cid, "entity_id": entity_id}, with_for_update=True
        )
        if existing is not None and existing.entity_type != "doc":
            raise ValueError(f"WooCommerce order identity collides with {existing.entity_type}")

        async def hold_for_reconciliation(reason: str):
            """Pause the order's products, record ``reason`` on the order, and
            stop: a person reconciles the change by hand."""
            doc = await _get_doc(session, cid, entity_id, for_update=True)
            await _set_woocommerce_order_stock_paused(session, cid, doc, True)
            doc = await _get_doc(session, cid, entity_id, for_update=True)
            await _record_woocommerce_hold(
                session, cid, doc, reason=reason, signature=signature,
                wc_status=wc_status,
            )
            await session.commit()
            raise WooCommerceReconciliationRequired(reason, signature)

        async def release_resolved_hold() -> bool:
            """Every check passed for the source state a hold was recorded
            for, so it was put right in Celerp (a payment corrected by hand,
            say): clear the hold and resume stock sync for its products."""
            doc = await _get_doc(session, cid, entity_id, for_update=True)
            # An order back in the store (restored from the trash) no longer
            # waits on the missing-order hold either.
            if (doc.state or {}).get("woocommerce_reconciliation_signature") not in (
                signature, WOOCOMMERCE_ORDER_GONE,
            ):
                return False
            await _record_woocommerce_hold(
                session, cid, doc, reason=None, signature=None, wc_status=wc_status,
            )
            doc = await _get_doc(session, cid, entity_id, for_update=True)
            await _set_woocommerce_order_stock_paused(session, cid, doc, False)
            return True

        existing_state = dict(existing.state or {}) if existing is not None else {}
        if existing_state.get("woocommerce_reconciled_signature") == signature:
            # A person reconciled exactly this source state by hand. A hold
            # recorded for a later change the store has since reverted no
            # longer applies: the order is back under the reviewed state.
            if existing_state.get("woocommerce_reconciliation_signature") != signature:
                await _record_woocommerce_hold(
                    session, cid, existing, reason=None, signature=signature,
                    wc_status=wc_status,
                )
                doc = await _get_doc(session, cid, entity_id, for_update=True)
                await _set_woocommerce_order_stock_paused(session, cid, doc, False)
            await session.commit()
            return "noop"
        same_commercial_source = (
            existing is not None
            and existing_state.get("woocommerce_source_fingerprint") == source_fingerprint
        )
        # Any lot the order holds counts, not only the lots its lines bind: a line that
        # holds stock may not be rewritten until the hold is reconciled.
        owns_reserved_stock = (
            existing is not None and not existing_state.get("finalized")
            and bool(await _held_lots(session, cid, entity_id))
        )
        counted = any(li.get("woocommerce_stock_counted") for li in existing_state.get("line_items") or [])
        # Goods the store's figure left out are settled like goods held here, while the store has them out.
        stock_settled = owns_reserved_stock or (
            counted and existing_state.get("woocommerce_status") in stock_reduced_statuses)

        if (
            existing is not None
            and not existing_state.get("finalized")
            and not same_commercial_source
            and stock_settled
            and wc_status not in stock_release_statuses
            and not refund_pending
        ):
            await hold_for_reconciliation(
                f"WooCommerce order {order.get('number') or order_id} changed after "
                "stock was reserved; manual reconciliation is required"
            )

        if existing is not None and existing_state.get("finalized"):
            if (existing.state or {}).get("woocommerce_source_fingerprint") != source_fingerprint:
                await hold_for_reconciliation(
                    f"WooCommerce order {order.get('number') or order_id} changed after "
                    "the Celerp invoice was issued; manual reconciliation is required"
                )
            if wc_status not in handled_statuses:
                await hold_for_reconciliation(
                    f"WooCommerce order {order.get('number') or order_id} moved to "
                    f"{wc_status!r} after issuance; manual reconciliation is required"
                )
            outcome = "noop"
        elif existing is not None and (
            wc_status in stock_release_statuses
            or refund_pending
            or (same_commercial_source and stock_settled)
        ):
            # Preserve the exact physical line bindings already chosen for this draft.
            # Rebuilding them from current availability can orphan this order's
            # reserved split child during a status-only transition.
            outcome = "noop"
        else:
            company = await session.get(Company, cid)
            company_settings = dict(company.settings or {}) if company else {}
            if not currency:
                currency = str(company_settings.get("currency") or "USD").upper()

            # Coalesce repeated source lines for one external product identity. Celerp
            # intentionally forbids binding the same physical item to two invoice lines.
            grouped: dict[tuple[str, str, str], dict] = {}
            for li in order.get("line_items", []):
                key = (
                    str(li.get("product_id") or ""),
                    str(li.get("variation_id") or ""),
                    str(li.get("sku") or "").strip().casefold(),
                )
                entry = grouped.setdefault(key, {
                    "product_id": li.get("product_id"),
                    "variation_id": li.get("variation_id"),
                    "sku": str(li.get("sku") or "").strip(),
                    "name": li.get("name") or "",
                    "quantity": [],
                    "total": [],
                })
                for field in ("quantity", "total"):
                    entry[field].append(to_decimal(li.get(field), tolerant=True) or 0)

            line_items: list[dict] = []
            product_totals: list[float] = []
            # An order met before, or stating no time, is one the store's figure does not count.
            taken = (_woocommerce_stock_taken_at(order) if existing is None else None) or datetime.now(timezone.utc)
            shipped_at = gmt_time(order.get("date_completed_gmt") or order.get("date_modified_gmt")
                                  or order.get("date_created_gmt")) if wc_status == "completed" else None
            resolved_skus: set[str] = set()
            for source_line in grouped.values():
                product_id = str(source_line.get("product_id") or "")
                variation_id = str(source_line.get("variation_id") or "") or None
                source_sku = str(source_line.get("sku") or "").strip()

                # Woo can contain custom/free-text order lines with neither a product
                # identity nor SKU. They are valid non-stock revenue lines. Any line
                # that does claim product/SKU identity must resolve or fail closed.
                if not product_id and not source_sku:
                    qty = to_float(money_total(source_line["quantity"]))
                    if qty <= 0:
                        raise ValueError(
                            f"WooCommerce order line {source_line.get('name')!r} "
                            f"has non-positive quantity {qty}"
                        )
                    line_total = _amt(money_total(source_line["total"]), currency)
                    product_totals.append(line_total)
                    line_items.append({
                        "name": source_line.get("name") or "WooCommerce item",
                        "quantity": qty,
                        "unit_price": line_total / qty,
                        "line_total": line_total,
                    })
                    continue

                anchor = await resolve_external_product(
                    session, cid, "woocommerce", product_id, variation_id,
                    sku=source_sku or None,
                )
                if anchor is None:
                    identity = (
                        f"WooCommerce product {product_id}"
                        + (f" variation {variation_id}" if variation_id else "")
                        if product_id else f"WooCommerce SKU {source_sku!r}"
                    )
                    raise ValueError(
                        f"{identity} does not resolve to a Celerp catalog product"
                    )
                linked = anchor
                anchor = await resolve_catalog_anchor_for_item(
                    session, cid, anchor.entity_id
                )
                anchor_state = dict(anchor.state or {})
                link = external_link_for_state(anchor_state, "woocommerce")
                if product_id and not link:
                    await set_external_link(
                        session, cid, anchor.entity_id, "woocommerce",
                        {
                            "product_id": product_id,
                            **({"variation_id": variation_id} if variation_id else {}),
                            "sync_enabled": True,
                            "remote_deleted": False,
                            "manage_stock": None,
                        },
                        expected_sku=source_sku,
                        require_unlinked=True,
                        source="connector",
                    )
                    linked = await session.get(
                        Projection, {"company_id": cid, "entity_id": anchor.entity_id}, populate_existing=True)

                sku = str(anchor_state.get("sku") or source_sku).strip()
                if not sku:
                    raise ValueError(f"WooCommerce product {product_id} resolves to an item without a SKU")
                sku_key = sku.casefold()
                if sku_key in resolved_skus:
                    raise ValueError(
                        f"Multiple WooCommerce product identities resolve to Celerp SKU {sku!r}; "
                        "manual reconciliation is required"
                    )
                resolved_skus.add(sku_key)
                qty = to_float(money_total(source_line["quantity"]))
                if qty <= 0:
                    raise ValueError(f"WooCommerce order line {sku} has non-positive quantity {qty}")
                line_total = _amt(money_total(source_line["total"]), currency)
                product_totals.append(line_total)

                unit_price = line_total / qty
                line_name = source_line.get("name") or anchor_state.get("name") or sku
                if is_non_stock_line(anchor_state.get("inventory_type"), anchor_state.get("sell_by")):
                    line_items.append({
                        "item_id": anchor.entity_id,
                        "sku": sku,
                        "name": line_name,
                        "quantity": qty,
                        "unit_price": unit_price,
                        "line_total": line_total,
                        "sell_by": anchor_state.get("sell_by"),
                    })
                else:
                    # The store states one moment for the whole order, so a line left whole or not at all.
                    in_figure = wc_status in stock_reduced_statuses and await _left_before_count(
                        session, linked, "woocommerce", qty, taken, [(shipped_at, qty)]) >= qty
                    if in_figure or wc_status not in stock_reduced_statuses:
                        # The starting count left the goods out already, or Woo has not reduced stock for this status. Keep the
                        # commercial line unbound; a later stock-reduced status
                        # rebuilds the draft against then-current sellable stock.
                        # The catalog product is recorded so the order still
                        # names the products it touches without claiming a unit.
                        line_items.append({
                            "catalog_item_id": anchor.entity_id,
                            "sku": sku,
                            "name": line_name,
                            "quantity": qty,
                            "unit_price": unit_price,
                            "line_total": line_total,
                            "sell_by": anchor_state.get("sell_by"),
                            **({"woocommerce_stock_counted": True} if in_figure else {}),
                        })
                        continue
                    family: list[dict] = []
                    for row in await in_recorded_order(
                            session, cid, await load_catalog_family_rows(session, cid, anchor)):
                        st = row.state or {}
                        if not is_item_available(st) or float(st.get("quantity") or 0) <= 0:
                            continue
                        family.append({
                            **st,
                            "entity_id": row.entity_id,
                            "id": row.entity_id,
                            "created_at": row.created_at.isoformat() if row.created_at else "",
                            "updated_at": row.updated_at.isoformat() if row.updated_at else "",
                        })
                    if not family and link.get("manage_stock") in (False, "parent"):
                        line_items.append({
                            "catalog_item_id": anchor.entity_id,
                            "sku": sku,
                            "name": line_name,
                            "quantity": qty,
                            "unit_price": unit_price,
                            "line_total": line_total,
                            "sell_by": anchor_state.get("sell_by"),
                        })
                        continue
                    options = consolidate_sales_lots(family, company_settings) if family else []
                    if len(options) != 1:
                        raise ValueError(
                            f"WooCommerce SKU {sku!r} does not resolve to one automatic "
                            "sellable inventory choice"
                        )
                    representative_id = options[0].get("entity_id") or options[0].get("id")
                    primary = next(
                        (item for item in family
                         if (item.get("entity_id") or item.get("id")) == representative_id),
                        None,
                    )
                    if primary is None:
                        raise ValueError(f"WooCommerce SKU {sku!r} has no sellable inventory")
                    method = resolve_pick_method(primary, company_settings)
                    draws, short_qty = plan_lot_draws(
                        primary,
                        qty,
                        [
                            item for item in family
                            if (item.get("entity_id") or item.get("id")) != representative_id
                        ],
                        method,
                    )
                    if short_qty > 1e-9:
                        available_qty = qty - short_qty
                        raise ValueError(
                            f"WooCommerce SKU {sku!r} requires {qty:g}, but only "
                            f"{available_qty:g} is sellable"
                        )

                    draw_totals = allocate_pro_rata(
                        line_total, [take_qty for _, take_qty, _ in draws], currency)
                    for (lot, take_qty, _is_full), draw_total in zip(draws, draw_totals, strict=True):
                        line_items.append({
                            "item_id": lot.get("entity_id") or lot.get("id"),
                            "sku": sku,
                            "name": line_name,
                            "quantity": float(take_qty),
                            "unit_price": unit_price,
                            "line_total": to_stored_float(draw_total),
                            "sell_by": lot.get("sell_by") or anchor_state.get("sell_by"),
                        })

            fee_totals: list[float] = []
            for fee in order.get("fee_lines", []):
                amount = _amt(fee.get("total"), currency)
                fee_totals.append(amount)
                line_items.append({
                    "name": fee.get("name") or "WooCommerce fee",
                    "quantity": 1,
                    "unit_price": amount,
                    "line_total": amount,
                })

            shipping_total = _amt(
                money_total(x.get("total") for x in order.get("shipping_lines", [])),
                currency,
            )
            tax_total = _amt(order.get("total_tax"), currency)
            subtotal = _amt(money_total([*product_totals, *fee_totals]), currency)
            total = _amt(order.get("total"), currency)
            mapped_total = _amt(money_total((subtotal, shipping_total, tax_total)), currency)
            if mapped_total != total:
                raise ValueError(
                    f"WooCommerce order {order.get('number') or order_id} total {total:g} "
                    f"does not reconcile to mapped subtotal/tax/shipping {mapped_total:g}"
                )

            ref_id = await require_number_free(session, cid, await _woocommerce_order_number(
                session, cid, order, entity_id, existing_state, take_next_number), exclude_entity_id=entity_id)
            data = {
                "doc_type": "invoice",
                "ref_id": ref_id,
                "status": "draft",
                "line_items": line_items,
                "subtotal": subtotal,
                "tax": tax_total,
                "shipping": shipping_total,
                "discount": 0.0,
                "total": total,
                "amount_paid": 0.0,
                "currency": currency,
                "issue_date": str(order.get("date_created") or "")[:10] or business_date_of(None, company_settings.get("timezone")),
                "contact_id": contact_id,
                "contact_name": contact_name,
                "contact_email": billing.get("email"),
                "contact_phone": billing.get("phone"),
                "contact_billing_address": _woocommerce_address_text(billing),
                "contact_shipping_address": _woocommerce_address_text(shipping)
                    or _woocommerce_address_text(billing),
                "woocommerce_order_id": order_id,
                "woocommerce_order_number": str(order.get("number") or order_id),
                "woocommerce_status": wc_status,
                "woocommerce_source_fingerprint": source_fingerprint,
                "woocommerce_transaction_id": order.get("transaction_id"),
            }
            refuse_negative_taxes(data)
            data["amount_outstanding"] = to_stored_float(amount_due(data))
            outcome = await connector_upsert(
                session, company_id=cid, entity_type="doc",
                event_type="doc.created", idem_key=idem_key, data=data,
                metadata_=first_sync_metadata(operation), origin=None,
            )
            existing = await session.get(
                Projection,
                {"company_id": cid, "entity_id": entity_id},
                with_for_update=True,
                populate_existing=True,
            )

        if wc_status not in handled_statuses:
            await session.commit()
            return outcome

        actor = await _owner_actor(session, cid, "WooCommerce")

        doc = await _get_doc(session, cid, entity_id, for_update=True)
        changed = outcome != "noop"
        if refund_pending:
            # WooCommerce does not automatically restore stock merely because an
            # order is refunded. Whether the merchant restocked the refund is an
            # explicit refund choice, so keep Celerp inventory and accounting
            # unchanged and stop outbound stock from overwriting that decision.
            refund_state = "is refunded" if wc_status == "refunded" else "has a refund"
            await hold_for_reconciliation(
                f"WooCommerce order {order.get('number') or order_id} {refund_state}; "
                "manual financial/inventory reconciliation is required"
            )

        if wc_status in WOOCOMMERCE_ISSUED_STATUSES and not doc.state.get("finalized"):
            await finalize_document(entity_id, cid, actor, session, commit=False)
            changed = True
            doc = await _get_doc(session, cid, entity_id, for_update=True)

        stock_lines: list[int] = []
        fulfill_lines: list[int] = []
        for idx, li in enumerate(doc.state.get("line_items", [])):
            item_id = li.get("item_id") or li.get("entity_id")
            if not item_id:
                continue
            item = await session.get(Projection, {"company_id": cid, "entity_id": item_id})
            if item is None:
                raise ValueError(f"Invoice line item {item_id} no longer exists")
            st = item.state or {}
            non_stock = is_non_stock_line(st.get("inventory_type"), st.get("sell_by"))
            if non_stock:
                if wc_status == "completed":
                    fulfill_lines.append(idx)
                continue
            item_status = str(st.get("status") or "")
            owner_doc = st.get("status_doc_id")
            claim = demand_claim(st, entity_id)
            if wc_status in {"on-hold", "processing"}:
                if claim in (FREE_STOCK, OWN_RESERVED):
                    # A line this order already holds is reserved again too, so it holds
                    # exactly its current quantity.
                    stock_lines.append(idx)
                elif item_status == "sold" and owner_doc == entity_id:
                    pass
                else:
                    raise ValueError(
                        f"Cannot reserve WooCommerce SKU {st.get('sku') or item_id}: "
                        f"inventory is {item_status!r}"
                    )
            elif wc_status == "completed":
                if claim is not None:
                    fulfill_lines.append(idx)
                elif item_status == "sold" and owner_doc == entity_id:
                    pass
                else:
                    raise ValueError(
                        f"Cannot fulfill WooCommerce SKU {st.get('sku') or item_id}: "
                        f"inventory is {item_status!r}"
                    )

        if wc_status in {"on-hold", "processing"} and stock_lines:
            doc = await _get_doc(session, cid, entity_id, for_update=True)
            moved = await _reserve_lines_impl(
                doc, entity_id, "reserved", stock_lines, actor, session, may_acquire=True, commit=False
            )
            changed = changed or bool(moved["reserved"] or moved["released"])
        elif wc_status == "completed" and fulfill_lines:
            shipped = await _fulfill_lines_impl(entity_id, fulfill_lines, cid, actor, session, commit=False)
            await _notify_goods_taken(session, cid, shipped["taken_from"])
            changed = True

        if wc_status in stock_release_statuses:
            doc = await _get_doc(session, cid, entity_id, for_update=True)
            sold_items: list[Projection] = []
            for li in doc.state.get("line_items", []):
                item_id = li.get("item_id") or li.get("entity_id")
                if not item_id:
                    continue
                item = await session.get(Projection, {"company_id": cid, "entity_id": item_id})
                if item is None:
                    continue
                st = item.state or {}
                if st.get("status") == "sold" and st.get("status_doc_id") == entity_id:
                    sold_items.append(item)
            if await _release_holds(session, company_id=cid, uid=actor.id, owner=doc):
                changed = True
            for sold in sold_items:
                try:
                    anchor = await resolve_catalog_anchor_for_item(session, cid, sold.entity_id)
                    link = external_link_for_state(
                        anchor.state or {}, "woocommerce"
                    )
                    if link:
                        await set_external_link_state(
                            session, cid, anchor.entity_id, "woocommerce",
                            link_updates={"inventory_sync_paused": True},
                            expected_identity=external_identity_key(
                                "woocommerce", link
                            ),
                            source="connector",
                        )
                except ValueError:
                    pass
            doc = await _get_doc(session, cid, entity_id, for_update=True)
            if counted:
                await _set_woocommerce_order_stock_paused(session, cid, doc, True)
                doc = await _get_doc(session, cid, entity_id, for_update=True)
            needs_manual = bool(
                doc.state.get("finalized")
                or counted
                or sold_items
                or to_float(doc.state.get("amount_paid") or 0) > 0
            )
            reason = (
                f"WooCommerce order {order.get('number') or order_id} is {wc_status}; "
                "manual financial/fulfillment reconciliation is required"
                if needs_manual else None
            )
            if counted:
                reason += (
                    ". WooCommerce took its goods before the products were linked, so Celerp does not "
                    "put them back: set the quantity in Celerp to what the store shows, then mark the "
                    "order reconciled"
                )
            if await _record_woocommerce_hold(
                session, cid, doc, reason=reason,
                signature=signature if reason else None, wc_status=wc_status,
            ):
                changed = True
            await session.commit()
            if needs_manual:
                raise WooCommerceReconciliationRequired(reason, signature)
            if outcome == "created":
                return "created"
            return "updated" if changed else outcome

        doc = await _get_doc(session, cid, entity_id, for_update=True)
        if (
            wc_status in WOOCOMMERCE_ISSUED_STATUSES
            and order.get("date_paid")
            and (outstanding_balance(doc.state) or 0) > 0
        ):
            if await find_event_by_idempotency(session, cid, f"{idem_key}:payment") is not None:
                # WooCommerce's payment was already recorded once; a balance
                # showing again means a person changed the payments since.
                # Posting again would override that, so it goes to a person.
                await hold_for_reconciliation(
                    f"WooCommerce order {order.get('number') or order_id} is paid but its "
                    "invoice has a balance again after a payment change; manual "
                    "financial reconciliation is required"
                )
            # The payment goes to the deposit account only while it can take online
            # payments in the order's currency; otherwise the order stays unpaid and
            # waits for a person.
            bank_code = await deposit_account(session, cid, override_key=WOOCOMMERCE_DEPOSIT_ACCOUNT_KEY)
            try:
                await require_online_deposit_account(session, cid, bank_code)
                company = await session.get(Company, cid)
                await require_payment_bank_currency(
                    session, cid, bank_code, doc.state.get("currency"),
                    books_currency(company.settings or {}))
            except HTTPException as refused:
                await hold_for_reconciliation(
                    f"WooCommerce order {order.get('number') or order_id} is paid but its "
                    f"payment cannot be recorded to account {bank_code}. {refused.detail}"
                )
            payment_date = str(order.get("date_paid"))[:10]
            await apply_doc_payment(
                session, cid, entity_id,
                {
                    "amount": money_text(outstanding_balance(doc.state), doc.state.get("currency")),
                    "payment_date": payment_date,
                    "currency": doc.state.get("currency"),
                    "method": order.get("payment_method") or "woocommerce",
                    "reference": order.get("transaction_id") or f"woocommerce-order-{order_id}",
                    "bank_account": bank_code,
                },
                source="woocommerce",
                actor_id=actor.id,
                idempotency_key=f"{idem_key}:payment",
                commit=False,
            )
            changed = True

        current_status = str((doc.state or {}).get("woocommerce_status") or "")
        if current_status != wc_status:
            fields = {"woocommerce_status": {"old": current_status, "new": wc_status}}
            if order.get("transaction_id") != (doc.state or {}).get("woocommerce_transaction_id"):
                fields["woocommerce_transaction_id"] = {
                    "old": (doc.state or {}).get("woocommerce_transaction_id"),
                    "new": order.get("transaction_id"),
                }
            await emit_event(
                session, company_id=cid, entity_id=entity_id, entity_type="doc",
                event_type="doc.updated", data={"fields_changed": fields},
                actor_id=actor.id, location_id=None, source="connector",
                idempotency_key=f"{idem_key}:status:{wc_status}", metadata_={},
            )
            changed = True

        if await release_resolved_hold():
            changed = True
        await session.commit()
        if outcome == "created":
            return "created"
        return "updated" if changed else "noop"


async def _held_invoice(session, company_id: str, data: dict, platform: str) -> dict | None:
    """The invoice made here under the number of ``platform``'s invoice ``data`` that was held back
    from ``platform`` for a person to enter there (push_hold), as the pushes read it. None
    when no such invoice is here."""
    import uuid

    from sqlalchemy import literal, select

    from celerp.connectors.upsert import push_hold
    from celerp.models.company import Company
    from celerp.models.projections import NUMBER_SHOWN, Projection, canonical_number, strip_number

    cid = uuid.UUID(str(company_id))
    rows = (await session.execute(select(Projection).where(
        Projection.company_id == cid, Projection.entity_type == "doc",
        Projection.state["doc_type"].as_string() == "invoice",
        NUMBER_SHOWN == canonical_number(literal(strip_number(data["ref_id"])))))).scalars().all()
    books = books_currency((await session.get(Company, cid)).settings or {})
    for row in rows:
        held = await _invoice_for_push(session, row, books, platform)
        if held["issued"] and _unlinked(row.state or {}, platform) and push_hold(held, platform):
            return held
    return None


def _plain(name: str) -> str:
    """A customer's name as two systems compare it."""
    return " ".join(name.split()).casefold()


def _is_same_sale(held: dict, data: dict, customer_id: str, customer_name: str) -> bool:
    """Whether an accounting system's invoice ``data`` states the currency, total and tax of the
    ``held`` invoice that has its number, and no other customer: by the id both know, else by name."""
    if customer_id and held["customer_external_id"]:
        same = customer_id == held["customer_external_id"]
    else:
        same = not (customer_name and held["customer_names"]) or _plain(customer_name) in held["customer_names"]
    return (same and (data[CURRENCY] or held[CURRENCY]) == held[CURRENCY]
            and to_decimal(data["total"]) == to_decimal(held["total"] or 0) and _same_tax(held, data))


def _same_tax(held: dict, data: dict) -> bool:
    return round_money(data["tax"], held[CURRENCY]) == round_money(held["tax"], held[CURRENCY])


async def _void_or_tell(session, row, idem_key: str, service: str) -> str:
    """Void the imported invoice ``row`` voided in ``service``. One issued under a tax authority
    obligation, or one that cannot be voided here as it stands, waits for a person (GovernedChange)."""
    import hashlib

    from fastapi import HTTPException

    from celerp.connectors.base import GovernedChange

    doc_id, governed = row.entity_id, bool(row.state.get("legal_facts"))
    told = catalog_refusal("connectors.attention_issued_changed", service=service)
    if not governed:
        try:
            row = await _lock_synced_doc(session, row.company_id, doc_id)
            return await _void_from_platform(session, row.company_id, row, idem_key, service)
        except HTTPException as refused:
            await session.rollback()
            told = catalog_refusal("connectors.attention_voided_there", service=service, detail=refused.detail)
    raise GovernedChange(told, doc_id=doc_id, signature=hashlib.sha256(f"{idem_key} void".encode()).hexdigest())


async def _import_invoice(company_id: str, data: dict, platform: str, customer: tuple, *, void: bool,
                          operation: str | None, refunded=None) -> str:
    """Create or update the document of an accounting system's invoice, ``customer`` its (id, name)
    there. One entered there by hand for an invoice held back here (_held_invoice), with its
    currency, its total and no other customer, is that invoice: it is linked as a pushed one is.
    One that only shares the number is imported, and a person is told of both (GovernedChange).
    An imported invoice voided here stays void: its platform's later changes do not bring it back.
    One voided there (``void``) is voided here, or a person is told why it still stands; one never
    imported is not brought in. One still a draft there is a draft here, and leaves an invoice held
    back here or already issued here alone until it is approved."""
    import hashlib
    import uuid

    from celerp.connectors import get as connector
    from celerp.connectors.base import GovernedChange
    from celerp.db import SessionLocal
    from celerp.events.engine import _connector_entity_id
    from celerp.models.projections import Projection

    field = f"{platform}_invoice_id"
    idem_key = f"{synced_invoice_key(platform)}{data[field]}"
    async with SessionLocal() as session:
        known, own = await _connector_entity_id(session, company_id, "doc", idem_key, (field, data[field]))
        row = await session.get(Projection, (uuid.UUID(str(company_id)), known)) if known and not own else None
        if row is not None and (row.state or {}).get("status") == "void":
            return "noop"
        if void:
            return "noop" if row is None else await _void_or_tell(session, row, idem_key, connector(platform).display_name)
        draft = data["status"] == "draft"
        if draft and row is not None and row.state.get("status") != "draft":
            return "noop"
        held = None if own else await _held_invoice(session, company_id, data, platform)
        if draft and held and not known:
            return "noop"
    customer_id, customer_name = (str(part or "") for part in customer)
    if held and not known and _is_same_sale(held, data, customer_id, customer_name):
        await mark_doc_pushed(company_id, held["entity_id"], platform, data[field])
        return "updated"
    async with SessionLocal() as session:
        # An invoice Celerp pushed carries this id already; the import leaves it as is.
        outcome = await _emit_doc(
            session, company_id, data, idem_key, external_identity=(field, data[field]), operation=operation,
            origin="accounting_system", platform=platform, refunded=refunded,
        )
    if held:
        def told(currency, invoice, name) -> str | dict:
            amount = f"{currency} {money_text(invoice['total'] or 0, currency)}" + (f" ({name})" if name else "")
            return amount if _same_tax(held, data) else catalog_refusal(
                "connectors.attention_with_tax", amount=amount, tax=f"{currency} {money_text(invoice['tax'], currency)}")

        theirs = told(data[CURRENCY] or held[CURRENCY], data, customer_name)
        ours = told(held[CURRENCY], held, held["customer_name"])
        raise GovernedChange(
            catalog_refusal("connectors.attention_same_number", number=data["ref_id"], theirs=theirs, ours=ours,
                            service=connector(platform).display_name),
            doc_id=held["entity_id"], signature=hashlib.sha256(f"{idem_key} {theirs} {ours}".encode()).hexdigest())
    return outcome


def _adds_up(line: dict, sold) -> bool:
    """Whether a QuickBooks invoice's ``line`` leaves its total at what its lines ``sold``."""
    if line.get("DetailType") == "SalesItemLineDetail":
        detail = line.get("SalesItemLineDetail") or {}
        return any(value not in (None, "") for value in (line.get("Amount"), detail.get("Qty"), detail.get("UnitPrice")))
    return line.get("DetailType") == "DescriptionOnly" or (
        line.get("DetailType") == "SubTotalLineDetail" and to_decimal(line.get("Amount"), tolerant=True) in (None, sold))


async def upsert_invoice_from_quickbooks(company_id: str, invoice: dict, operation: str | None = None) -> str:
    """
    Create/update a doc (invoice) from a QuickBooks Invoice dict.
    Returns "created", "updated", or "noop".

    Idempotency key: quickbooks:invoice:{Id}

    Mapping:
      Invoice.DocNumber               -> ref_id
      Invoice.TxnDate                 -> issue_date
      Invoice.Balance (0)             -> closed, else open
      Invoice.Line[SalesItemLineDetail] -> line_items
      Invoice.Line[DiscountLineDetail]  -> discount (one amount off the document)
      Invoice.TxnTaxDetail.TotalTax   -> tax (lines net of it, _quickbooks_lines_net_of_tax)
      Invoice.TotalAmt                -> total
      Invoice.Balance                 -> amount_outstanding
    """
    ref_id = str(invoice.get("DocNumber") or f"quickbooks-{invoice['Id']}")
    currency = (invoice.get("CurrencyRef") or {}).get("value")
    balance = _amt(_figure(
        to_decimal(invoice.get("Balance"), tolerant=True), "QuickBooks", "connectors.figure_balance"), currency)
    status = "closed" if balance == 0 else "open"

    line_items = []
    for line in invoice.get("Line", []):
        if line.get("DetailType") != "SalesItemLineDetail":
            continue  # a subtotal row; a discount row is the document's discount, below
        detail = line.get("SalesItemLineDetail") or {}
        line_items.append(_stated_line(line.get("Description"), detail.get("Qty"), detail.get("UnitPrice"),
                                       line.get("Amount"), currency, "QuickBooks"))
    sold = money_total(require_line_amount(line, currency or "") for line in line_items)
    total = to_decimal(invoice.get("TotalAmt"), tolerant=True)
    tax = to_decimal((invoice.get("TxnTaxDetail") or {}).get("TotalTax"), tolerant=True)
    # Its lines and tax are the total only where no line is a discount or a group, or sells
    # without any figure, the subtotal it states is theirs, and no price holds its tax already.
    if (total is None and tax is not None and line_items
            and invoice.get("GlobalTaxCalculation") in (None, "TaxExcluded", "NotApplicable")
            and all(_adds_up(line, sold) for line in invoice["Line"])):
        total = money_total([tax, sold])
    total = _amt(_figure(total, "QuickBooks", "connectors.figure_total"), currency)
    tax = _amt(tax or 0, currency)
    discount = _amt(_quickbooks_lines_net_of_tax(invoice, line_items, total, tax, currency), currency)

    data = {
        "doc_type": "invoice",
        "ref_id": ref_id,
        **_issued_on(str(invoice.get("TxnDate") or "")[:10]),
        "status": status,
        "line_items": line_items,
        # Stated at 0 too: a field left out keeps what the last sync stored.
        "discount": discount,
        "discount_type": "flat",
        "discount_amount": discount,
        "tax": tax,
        "total": total,
        "amount_outstanding": balance,
        "currency": currency,
        "conversion_rate": _source_rate(invoice.get("ExchangeRate")),
        "quickbooks_invoice_id": str(invoice["Id"]),
    }
    customer = invoice.get("CustomerRef") or {}
    # QuickBooks states a void as amounts and quantities of 0, noted "Voided".
    void = not total and (str(invoice.get("PrivateNote") or "").startswith("Voided")
                          or not any(line["quantity"] for line in line_items))
    return await _import_invoice(company_id, data, "quickbooks", (customer.get("value"), customer.get("name")),
                                 void=void, operation=operation)


async def upsert_invoice_from_xero(company_id: str, invoice: dict, operation: str | None = None) -> str:
    """
    Create/update a doc (invoice) from a Xero Invoice dict (ACCREC).
    Returns "created", "updated", or "noop".

    Idempotency key: xero:invoice:{InvoiceID}

    Mapping:
      Invoice.InvoiceNumber   -> ref_id
      Invoice.Status          -> PAID closed, DRAFT and SUBMITTED draft, VOIDED and DELETED void, else open
      Invoice.LineItems       -> line_items (each net of its TaxAmount when LineAmountTypes is Inclusive)
      Invoice.TotalTax        -> tax
      Invoice.Total           -> total
      Invoice.AmountDue       -> amount_outstanding
    """
    def _xero_day(value) -> str:
        from celerp.connectors.xero import _xero_when

        when = _xero_when(value)
        return when.date().isoformat() if when else ""

    ref_id = str(invoice.get("InvoiceNumber") or f"xero-{invoice['InvoiceID']}")
    currency = invoice.get("CurrencyCode")
    status = {"PAID": "closed", "DRAFT": "draft", "SUBMITTED": "draft"}.get(invoice.get("Status"), "open")

    line_items = []
    for li in invoice.get("LineItems", []):
        line = _stated_line(li.get("Description"), li.get("Quantity"), li.get("UnitAmount"), li.get("LineAmount"),
                            currency, "Xero", discount_rate=li.get("DiscountRate"), discount=li.get("DiscountAmount"))
        line_items.append(line)
        if invoice.get("LineAmountTypes") == "Inclusive" and (held := _amt(li.get("TaxAmount") or 0, currency)):
            _net_of_tax(line, document_line_amount(line, currency or "") - to_decimal(held), currency)
    total, due, subtotal, tax, paid, credited = (
        to_decimal(invoice.get(key), tolerant=True)
        for key in ("Total", "AmountDue", "SubTotal", "TotalTax", "AmountPaid", "AmountCredited"))
    if total is None and None not in (subtotal, tax):
        total = subtotal + tax + (to_decimal(invoice.get("RoundingAmount"), tolerant=True) or 0)
    total = _amt(_figure(total, "Xero", "connectors.figure_total"), currency)
    if due is None and status in ("closed", "draft"):
        due = 0 if status == "closed" else total
    elif due is None and None not in (paid, credited):
        due = to_decimal(total) - paid - credited
    amount_due = _amt(_figure(due, "Xero", "connectors.figure_balance"), currency)

    data = {
        "doc_type": "invoice",
        "ref_id": ref_id,
        **_issued_on(_xero_day(invoice.get("DateString") or invoice.get("Date"))),
        "status": status,
        "line_items": line_items,
        "tax": _amt(tax or 0, currency),
        "total": total,
        "amount_outstanding": amount_due,
        "currency": currency,
        "conversion_rate": _source_rate(invoice.get("CurrencyRate"), invert=True),
        "xero_invoice_id": str(invoice["InvoiceID"]),
    }
    contact = invoice.get("Contact") or {}
    return await _import_invoice(company_id, data, "xero", (contact.get("ContactID"), contact.get("Name")),
                                 void=invoice.get("Status") in ("VOIDED", "DELETED"), operation=operation,
                                 refunded=to_float(invoice.get("AmountCredited"), tolerant=True) or None)


class StripeListed(Refused):
    """A Stripe invoice, credit note or subscription the import leaves for a person, with the
    reason the sync lists as a keyed refusal. Nothing of it was written, except a document
    named by ``entity_id``: the draft the person finishes it on."""

    entity_id: str | None = None


def _stripe_int(value, what: str) -> int:
    """An integer Stripe reports, or the invoice is listed: ``what`` (the stripe_field_ key
    suffix naming the field) is not one. A suffix the catalog does not hold is refused on
    every call, so no refusal can read without the name of its field."""
    field = catalog_refusal(f"connectors.stripe_field_{what}")
    if not field["message"]:
        raise LookupError(f"no catalog text for the Stripe field {what!r}")
    if type(value) is not int:
        raise StripeListed("connectors.stripe_no_usable", field=field)
    return value


def _stripe_money(api_amount, currency: str):
    """The Stripe field ``amount``, a signed integer, as an exact amount of ``currency``."""
    from celerp.services.payments import signed_stripe_amount

    return signed_stripe_amount(_stripe_int(api_amount, "amount"), currency)


def _stripe_note_parts(note: dict, currency: str) -> tuple:
    """(what a Stripe credit note settled on its invoice, what it put on the customer's credit
    balance, the refunds it made by refund id). Settled: its pre-payment part plus what it
    refunded, None, with no refunds, when Stripe gives no pre-payment amount. Credit balance:
    its post-payment part less what it refunded and what was credited outside Stripe."""
    from decimal import Decimal

    if note.get("pre_payment_amount") is None:
        return None, Decimal(0), {}
    parts: dict = {}
    for part in note.get("refunds") or []:
        refund = part.get("refund")
        refund_id = str((refund.get("id") if isinstance(refund, dict) else refund) or "")
        parts.setdefault(refund_id, []).append(_stripe_money(part.get("amount_refunded"), currency))
    refunds = {refund_id: money_total(amounts) for refund_id, amounts in parts.items()}
    refunded = money_total(refunds.values())
    balance = (_stripe_money(note.get("post_payment_amount") or 0, currency)
               - _stripe_money(note.get("out_of_band_amount") or 0, currency) - refunded)
    return _stripe_money(note["pre_payment_amount"], currency) + refunded, max(balance, Decimal(0)), refunds


def _stripe_balance_applied(invoice: dict, currency: str):
    """What a Stripe invoice took from the customer's credit balance (its ending balance less
    its starting balance, both negative while the customer is in credit), or 0."""
    from decimal import Decimal

    start, end = invoice.get("starting_balance"), invoice.get("ending_balance")
    if type(start) is not int or type(end) is not int:
        return Decimal(0)
    return max(_stripe_money(end - start, currency), Decimal(0))


def _stripe_day(epoch, tz, what: str) -> date:
    """The company's day of a moment Stripe reports (payments.stripe_day), or the object is
    listed: ``what`` names the field that is no integer (_stripe_int)."""
    from celerp.services.payments import stripe_day

    return stripe_day(_stripe_int(epoch, what), tz)


def _stripe_issue_day(obj: dict, issued, tz, what: str) -> str:
    """The date of issue of a Stripe invoice or credit note: its ``effective_at`` when set
    (Stripe prints it as the date of issue in place of its own), else ``issued``."""
    return _stripe_day(obj.get("effective_at") or issued, tz, what).isoformat()


def stripe_invoice_doc(invoice_id: str) -> str:
    """The entity id of the Celerp invoice imported from the Stripe invoice *invoice_id*."""
    return f"doc:stripe:invoice:{invoice_id}"


def stripe_invoice_fingerprint(invoice: dict) -> str:
    """The commercial identity of a finalized Stripe invoice: its number, currency, total and
    lines. Stripe keeps these fixed once an invoice is finalized, so a change is listed."""
    import hashlib
    import json

    lines = [(li.get("description"), li.get("quantity"), li.get("amount"),
              [d.get("amount") for d in li.get("discount_amounts") or []],
              [x.get("amount") for x in li.get("taxes") or []])
             for li in (invoice.get("lines") or {}).get("data") or []]
    payload = {"number": invoice.get("number"), CURRENCY: invoice.get(CURRENCY),
               "total": invoice.get("total"), "lines": lines}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()


def _stripe_invoice_lines(invoice: dict, currency: str, tz, sign: int = 1) -> tuple[list[dict], object, object]:
    """(line items, subtotal, tax) of a Stripe invoice or credit note, every Stripe amount
    taken times *sign* (-1 for an invoice below zero, kept as a credit note). A line's total
    is its amount less its discounts and any tax included in it; tax is every tax Stripe
    charged. A line's service period is kept when it spans days. Listed when the lines do
    not come to the Stripe total."""
    from datetime import timedelta

    from celerp.services.money import round_money, round_rate, to_stored_float

    page = invoice.get("lines") or {}
    if page.get("has_more") or not page.get("data"):
        raise StripeListed("connectors.stripe_lines_in_part")
    lines, nets, taxed = [], [], []
    for li in page["data"]:
        qty = li.get("quantity") if li.get("quantity") is not None else 1
        if type(qty) is not int or qty <= 0:
            raise StripeListed("connectors.stripe_line_quantity")
        taxes = [(sign * _stripe_money(x.get("amount"), currency), x.get("tax_behavior"))
                 for x in li.get("taxes") or []]
        net = (sign * _stripe_money(li.get("amount"), currency)
               - sign * money_total(_stripe_money(d.get("amount"), currency) for d in li.get("discount_amounts") or [])
               - money_total(a for a, behavior in taxes if behavior == "inclusive"))
        nets.append(net)
        taxed += [a for a, _ in taxes]
        line = {"name": li.get("description") or "", "description": li.get("description") or "",
                "quantity": qty, "unit_price": to_stored_float(round_rate(net / qty, currency)),
                "line_total": to_stored_float(round_money(net, currency))}
        # Stripe's period ends where the next begins; the line's service ends the day before.
        period = li.get("period")
        start, end = ((_stripe_day(period.get(k), tz, "service_period").isoformat() for k in ("start", "end"))
                      if period is not None else (None, None))
        if start is not None and end > start:
            line["service_start"] = start
            line["service_end"] = (date.fromisoformat(end) - timedelta(days=1)).isoformat()
        lines.append(line)
    subtotal, tax = money_total(nets), money_total(taxed)
    if subtotal + tax != sign * _stripe_money(invoice.get("total"), currency):
        raise StripeListed("connectors.stripe_total_mismatch")
    return lines, subtotal, tax


def _stripe_currency(obj: dict, doc_type: str) -> str:
    """The ISO code of a Stripe object's currency, or it is listed."""
    from celerp.services.currencies import require_currency_code

    code = obj.get(CURRENCY)
    if not isinstance(code, str) or not code:
        raise StripeListed("connectors.stripe_no_currency", doc_type=doc_type)
    require_currency_code(code.upper())
    return code.upper()


async def _stripe_number(session, cid, number, entity_id: str, doc_type: str) -> str:
    """Stripe's number for a document Celerp imports under it, once it is storable and no
    other document of the company holds it; listed otherwise."""
    from fastapi import HTTPException

    from celerp.models.projections import strip_number
    from celerp_docs.sequences import number_holder, require_number_free, require_storable_number

    if not isinstance(number, str) or not strip_number(number):
        raise StripeListed("connectors.stripe_no_number", doc_type=doc_type)
    require_storable_number(strip_number(number))
    try:
        return await require_number_free(session, cid, number, exclude_entity_id=entity_id)
    except HTTPException as exc:
        holder = exc.status_code == 409 and await number_holder(
            session, cid, strip_number(number), exclude_entity_id=entity_id)
        if holder:
            raise StripeListed("connectors.stripe_number_held", number=strip_number(number),
                                  holder=holder.shown) from exc
        raise


def _stripe_refusals_listed():
    """A refusal raised while importing a Stripe document becomes StripeListed with its
    key, so the sync lists it instead of failing."""
    from celerp.accounting_roles import refusals_as

    return refusals_as(StripeListed)


async def _lock_synced_doc(session, cid, entity_id: str):
    """The company, then the imported Stripe document's row (None when not imported yet),
    locked for this transaction: the company lock (with the module settings it holds
    first) comes before any doc row, as every other writer takes them."""
    from celerp.models.projections import Projection
    from celerp.services.company_lock import lock_company

    await lock_company(session, cid)
    return await session.get(Projection, {"company_id": cid, "entity_id": entity_id}, with_for_update=True)


async def _void_from_platform(session, cid, row, idem_key: str, platform: str) -> str:
    """Void an imported document that was voided in ``platform`` (its display name), once; commits."""
    from celerp_docs.routes import DocVoidBody, void_document

    if row.state.get("status") == "void":
        return "noop"
    actor = await _owner_actor(session, cid, platform)
    await void_document(row.entity_id, DocVoidBody(reason=f"Voided in {platform}", idempotency_key=f"{idem_key}:void"),
                        str(cid), actor, session, commit=False)
    await session.commit()
    return "updated"


async def link_stripe_invoice(session, cid, doc_id: str, service: dict) -> None:
    """Link an imported Stripe invoice to the agreement period it bills: ``service`` names the
    agreement, the period and its service dates, as a bill the agreement issues carries them.
    Caller holds the locks and commits. Idempotency: stripe:place:{doc_id}."""
    from celerp.events.engine import emit_event
    from celerp.models.projections import Projection

    doc = (await session.get(Projection, {"company_id": cid, "entity_id": doc_id})).state or {}
    await emit_event(session, company_id=cid, entity_id=doc_id, entity_type="doc", event_type="doc.updated",
                     data={"fields_changed": {f: {"old": doc.get(f), "new": v} for f, v in service.items()}},
                     actor_id=None, location_id=None, source="subscription",
                     idempotency_key=f"stripe:place:{doc_id}")


async def upsert_invoice_from_stripe(company_id: str, invoice: dict, operation: str | None = None,
                                     place=None) -> str:
    """Import one finalized Stripe invoice as a finalized Celerp invoice under Stripe's own
    number, dates (in the company's timezone), lines and customer, or keep an imported one in
    step: voided in Stripe voids it, anything else that changed on a finalized one is listed,
    never rewritten. A draft, or a void never imported, is skipped. Anything a person must
    resolve raises StripeListed with its reason and writes nothing of the invoice, except an
    invoice in a currency the books have no rate for: it is kept as a draft with Stripe's
    lines, listed with that draft (StripeListed.entity_id) for a person to enter the rate on.
    Stripe issued it (``issued_in``), so it keeps Stripe's number; under a tax authority
    obligation it is kept and listed the same way, for a person to say where it stands with
    the authority (finalize_document), never issued anew here.
    Until it is finalized the draft follows Stripe: a change there rewrites it; one a person
    made to what Stripe billed lists it the same way, never finalized with totals Stripe did
    not bill. The sync that finds its rate finalizes it, and the money Stripe took that waited for it (unmatched, named for
    this document) lands on it. ``place(session, cid, entity_id)`` places a new invoice on
    its subscription's agreement before it is finalized, so the books defer it by the
    period it bills.
    Returns "created", "updated", "noop" or "skipped". Idempotency: stripe:invoice:{id}."""
    import uuid

    from celerp.connectors.base import first_sync_metadata
    from celerp.connectors.stripe import ISSUED_INVOICE_STATES
    from celerp.db import SessionLocal
    from celerp.events.engine import connector_upsert
    from celerp.models.projections import Projection
    from celerp.models.company import Company
    from celerp.services.business_time import company_timezone
    from celerp.services.money import books_currency, require_doc_rate, round_money, to_stored_float
    from celerp_docs.routes import held_issued_in

    invoice_id = str(invoice["id"])
    idem_key = f"stripe:invoice:{invoice_id}"
    entity_id = f"doc:{idem_key}"
    status = invoice.get("status")
    cid = uuid.UUID(str(company_id))
    # The customer's contact is its own record, written in its own transaction before the
    # invoice's (one connection at a time), so an invoice listed for a person keeps it.
    contact_id = None
    cust = invoice.get("customer")
    if isinstance(cust, str):
        cust = {"id": cust}
    if status in ISSUED_INVOICE_STATES and isinstance(cust, dict) and cust.get("id"):
        from celerp_contacts.services import upsert_contact_from_stripe
        _, contact_id = await upsert_contact_from_stripe(str(cid), cust, invoice)
    with _stripe_refusals_listed():
        async with SessionLocal() as session:
            existing = await _lock_synced_doc(session, cid, entity_id)
            if existing is not None and status == "void":
                return await _void_from_platform(session, cid, existing, idem_key, "Stripe")
            if existing is not None and existing.state.get("finalized"):
                if stripe_invoice_fingerprint(invoice) != existing.state.get("stripe_fingerprint"):
                    raise StripeListed("connectors.stripe_changed")
                return "noop"
            if status not in ISSUED_INVOICE_STATES:
                return "skipped"

            code = _stripe_currency(invoice, "invoice")
            tz = await company_timezone(session, cid)
            issue = _stripe_issue_day(invoice, (invoice.get("status_transitions") or {}).get("finalized_at"), tz,
                                     "finalize_date")
            due = (_stripe_day(invoice["due_date"], tz, "due_date").isoformat()
                   if invoice.get("due_date") is not None else None)
            # Below zero, Stripe moves the excess to the customer's credit balance: the customer's
            # credit note, which a later invoice paid from that balance uses up.
            doc_type = "credit_note" if _stripe_money(invoice.get("total"), code) < 0 else "invoice"
            lines, subtotal, tax = _stripe_invoice_lines(invoice, code, tz, -1 if doc_type == "credit_note" else 1)
            ref_id = await _stripe_number(session, cid, invoice.get("number"), entity_id, "invoice")

            contact_name, contact_email = None, invoice.get("customer_email")
            if contact_id is not None:
                contact = await session.get(Projection, {"company_id": cid, "entity_id": contact_id})
                contact_state = (contact.state or {}) if contact is not None else {}
                contact_name = contact_state.get("name")
                contact_email = contact_state.get("email") or contact_email
            total = to_stored_float(round_money(subtotal + tax, code))
            subscription = ((invoice.get("parent") or {}).get("subscription_details") or {}).get("subscription")
            balance = ({"stripe_balance_credit": total} if doc_type == "credit_note" else
                       {"stripe_balance_applied": to_stored_float(_stripe_balance_applied(invoice, code))})
            data = held_issued_in({
                "doc_type": doc_type, "ref_id": ref_id, "line_items": lines,
                "subtotal": to_stored_float(round_money(subtotal, code)),
                "tax": to_stored_float(round_money(tax, code)), "discount": 0.0, "total": total,
                "amount_paid": 0.0, "amount_outstanding": total, CURRENCY: code,
                "issue_date": issue, "due_date": due or issue,
                "contact_id": contact_id,
                "contact_name": contact_name or invoice.get("customer_name") or contact_email or ref_id,
                "contact_email": contact_email,
                "stripe_invoice_id": invoice_id, "stripe_subscription_id": subscription,
                "stripe_fingerprint": stripe_invoice_fingerprint(invoice), **balance,
            }, STRIPE)
            # A draft kept for a rate follows Stripe: a change there rewrites it, as a new import writes.
            outcome = await connector_upsert(
                session, company_id=cid, entity_type="doc", event_type=EventType.DOC_CREATED, idem_key=idem_key,
                data=data, external_identity=("stripe_invoice_id", invoice_id),
                metadata_=first_sync_metadata(operation), origin=None)
            if existing is None and place is not None and subscription and doc_type == "invoice":
                await session.flush()
                await place(session, cid, entity_id)
            await session.flush()
            state = (await session.get(Projection, {"company_id": cid, "entity_id": entity_id},
                                       populate_existing=True)).state
            try:
                if _edited_from_stripe(state, data):
                    raise StripeListed("connectors.stripe_draft_edited")
                require_doc_rate(state, books_currency((await session.get(Company, cid)).settings or {}))
            except Refused as exc:
                await session.commit()  # the draft a person finishes it on
                unrated = exc
            else:
                unrated = await _issue_from_stripe(session, cid, entity_id)
    if unrated is not None:
        raise _listed_on(entity_id, unrated) from unrated
    await _land_waiting_payments(cid, entity_id)
    return outcome


async def _issue_from_stripe(session, cid, entity_id: str):
    """Issue the draft a Stripe import wrote (finalize_document) and commit; None when issued.
    Stripe issued the document (``issued_in``), so under a tax authority obligation it is never
    issued anew: the draft is committed and the refusal returned, for the caller to list with
    the draft (_listed_on) once outside _stripe_refusals_listed, for a person to say where it
    stands with the authority. Any other refusal raises and writes nothing."""
    from fastapi import HTTPException

    from celerp_docs.routes import finalize_document

    actor = await _owner_actor(session, cid, "Stripe")
    try:
        async with session.begin_nested():
            await finalize_document(entity_id, cid, actor, session, commit=False)
    except HTTPException as refused:
        if not (isinstance(refused.detail, dict)
                and refused.detail.get("message_key") == "compliance.issue_issued_elsewhere"):
            raise
        await session.commit()  # the draft a person says where it stands on
        return refused
    await session.commit()
    return None


def _listed_on(entity_id: str, refused: Exception) -> StripeListed:
    """The refusal of a Stripe import as StripeListed with the draft it kept (``entity_id``)."""
    listed = StripeListed.of(refused.detail)
    listed.entity_id = entity_id
    return listed


def _edited_from_stripe(state: dict, data: dict) -> bool:
    """Whether a person changed anything of what a Stripe import wrote (``data``) on its draft,
    which is then never finalized as it stands: it would book totals Stripe did not bill."""
    import json

    def held(key: str, value) -> str:
        if key == "line_items":  # each stored line carries the id the store gave it
            value = [{k: v for k, v in line.items() if k != "line_id"} for line in value or ()]
        return json.dumps(value, sort_keys=True, default=str)

    return any(held(k, state.get(k)) != held(k, v) for k, v in data.items())


async def _land_waiting_payments(cid, entity_id: str) -> None:
    """Record on the Stripe invoice ``entity_id``, now finalized, each payment Stripe took on it
    that waited among the unmatched payments while it could not take one (named for it, not
    yet recorded anywhere), each in its own transaction, as a person records one
    (record_unmatched_payment): one it cannot take whole stays waiting, for a person. Only a
    whole payment, which Celerp Connect never delivers again: a share of a split payment is
    recorded when the payment is delivered again for its invoice (payments._receive_split), so
    it follows Stripe's newest allocation and the refunds that allocation routes to it."""
    from sqlalchemy import select

    from celerp.db import SessionLocal
    from celerp.models.payment_closure import UnmatchedPayment
    from celerp.services import payments as pay

    async with SessionLocal() as session:
        waiting = list(await session.scalars(select(UnmatchedPayment.reference).where(
            UnmatchedPayment.former_company == str(cid), UnmatchedPayment.document == entity_id,
            UnmatchedPayment.recorded_company.is_(None)).order_by(UnmatchedPayment.reference)))
    for reference in waiting:
        if reference != pay.receipt_of(reference):
            continue
        async with SessionLocal() as session:
            try:
                await pay.record_unmatched_payment(session, cid, reference, entity_id)
            except pay.UnmatchedRefused:
                continue
            await session.commit()
        await pay.place_kept_disputes(pay.receipt_of(reference))


async def upsert_credit_note_from_stripe(company_id: str, note: dict, operation: str | None = None) -> str:
    """Import one issued Stripe credit note as a finalized Celerp credit note on the invoice
    it credits (credit_note_original), under Stripe's number, date (in the company's timezone)
    and lines, with nothing refunded: Stripe's refunds land on the invoice's payment once, from
    its refund events. Finalizing settles on the invoice what Stripe settled with the note
    (``settles_invoice``: its pre-payment part plus what it refunded), once, so the invoice
    owes nothing more whether the note or its refund comes first; the refunds it made are kept
    by id (``settled_refunds``), so the payment they give back still lands whole on the invoice
    when the note is in first (``refund_credit_awaited``). What Stripe put on the
    customer's credit balance stays open on the note (``stripe_balance_credit``) for
    settle_stripe_customer_credit; what was credited outside Stripe stays open for a person
    to record as refunded.
    Voided in Stripe voids an imported note; anything else on an imported note is left as it is.
    A note on an invoice Celerp has not imported is listed, as is anything a person must
    resolve (StripeListed), and nothing of it is written. Stripe issued it (``issued_in``), so
    it keeps Stripe's number; under a tax authority obligation it is kept as a draft and listed
    with it, for a person to say where it stands with the authority (finalize_document), never
    issued anew here.
    Returns "created", "updated", "noop" or "skipped". Idempotency: stripe:credit_note:{id}."""
    import uuid

    from celerp.connectors.base import first_sync_metadata
    from celerp.db import SessionLocal
    from celerp.events.engine import connector_upsert
    from celerp.models.projections import Projection
    from celerp.services.business_time import company_timezone
    from celerp.services.money import round_money, to_stored_float
    from celerp_docs.routes import held_issued_in

    note_id = str(note["id"])
    idem_key = f"stripe:credit_note:{note_id}"
    entity_id = f"doc:{idem_key}"
    cid = uuid.UUID(str(company_id))
    with _stripe_refusals_listed():
        async with SessionLocal() as session:
            existing = await _lock_synced_doc(session, cid, entity_id)
            if existing is not None and existing.state.get("finalized"):
                return (await _void_from_platform(session, cid, existing, idem_key, "Stripe")
                        if note.get("status") == "void" else "noop")
            if note.get("status") != "issued":
                return "skipped"
            invoice_ref = note.get("invoice")
            invoice_ref = invoice_ref.get("id") if isinstance(invoice_ref, dict) else invoice_ref
            invoice_id = stripe_invoice_doc(invoice_ref)
            invoice = await session.get(Projection, {"company_id": cid, "entity_id": invoice_id})
            if not isinstance(invoice_ref, str) or invoice is None or not invoice.state.get("finalized"):
                raise StripeListed("connectors.stripe_invoice_missing")
            inv = invoice.state
            code = _stripe_currency(note, "credit_note")
            tz = await company_timezone(session, cid)
            issue = _stripe_issue_day(note, note.get(CREATED_FIELD), tz, "credit_note_date")
            lines, subtotal, tax = _stripe_invoice_lines(note, code, tz)
            ref_id = await _stripe_number(session, cid, note.get("number"), entity_id, "credit_note")
            total = to_stored_float(round_money(subtotal + tax, code))
            settles, balance, refunds = _stripe_note_parts(note, code)
            data = held_issued_in({
                "doc_type": "credit_note", "original_doc_id": invoice_id, "ref_id": ref_id,
                "line_items": lines, "subtotal": to_stored_float(round_money(subtotal, code)),
                "tax": to_stored_float(round_money(tax, code)), "discount": 0.0, "total": total,
                "amount_paid": 0.0, "amount_outstanding": total, "refunded": 0.0, CURRENCY: code,
                "conversion_rate": inv.get("conversion_rate"), "issue_date": issue, "due_date": issue,
                "contact_id": inv.get("contact_id"), "contact_name": inv.get("contact_name"),
                "contact_email": inv.get("contact_email"), "stripe_credit_note_id": note_id,
                "settles_invoice": None if settles is None else to_stored_float(round_money(settles, code)),
                "settled_refunds": {k: to_stored_float(round_money(v, code)) for k, v in refunds.items() if k},
                "stripe_balance_credit": to_stored_float(round_money(balance, code)),
            }, STRIPE)
            outcome = await connector_upsert(
                session, company_id=cid, entity_type="doc", event_type=EventType.DOC_CREATED, idem_key=idem_key,
                data=data, external_identity=("stripe_credit_note_id", note_id),
                metadata_=first_sync_metadata(operation), origin=None)
            held = await _issue_from_stripe(session, cid, entity_id)
    if held is not None:
        raise _listed_on(entity_id, held) from held
    return outcome


def _stripe_payments_applied(invoice: dict) -> dict[str, int] | None:
    """What each Stripe payment (payment intent or charge id) that paid a Stripe invoice
    applied to it, in minor units, or None when the invoice embeds only the first page of
    them (has_more): what the later pages hold is never inferred."""
    page = invoice.get("payments") or {}
    if page.get("has_more"):
        return None
    applied: dict[str, int] = {}
    for part in page.get("data") or []:
        payment = part.get("payment") or {}
        ref = payment.get(payment.get("type") or "")
        if part.get("status") == "paid" and isinstance(ref, str):
            applied[ref] = applied.get(ref, 0) + int(part.get("amount_paid") or 0)
    return applied


def _stripe_allocation_unheld(state: dict, invoice_id: str, applied: dict[str, int] | None,
                              recorded: set[str]) -> bool:
    """Whether the imported invoice *state* differs from Stripe's current allocation to
    *invoice_id* (*applied*, _stripe_payments_applied; None while unknown), so the relay is
    asked to deliver it. It differs when an entry Stripe placed on it (a share of a split
    payment, or an adopted payment) is not applied in that amount, and, once *applied* is
    known, when a payment Stripe applies is held by no live Stripe entry of that receipt at
    the amount applied: a deleted entry, a manual payment's free-text reference or an
    earlier amount never holds it (allocation_of). A part a person recorded (*recorded*,
    recorded_homes keys) is theirs and never asked about."""
    from celerp.services.payments import allocation_of, to_stripe_amount

    def minor(p: dict) -> int:
        return to_stripe_amount(p["amount"], p.get(CURRENCY) or "USD")

    entries = [p for p in state.get("payments") or []
               if p.get("method") == STRIPE and p.get("status") == "active"]
    for p in entries:
        key, receipt = allocation_of(p), p.get("reference")
        placed = key == f"{receipt}:{invoice_id}" or (key == receipt and p.get("stripe_managed"))
        if placed and key not in recorded and (applied is None or minor(p) != applied.get(receipt, 0)):
            return True
    return applied is not None and any(
        not ({receipt, f"{receipt}:{invoice_id}"} & recorded)
        and not any(p.get("reference") == receipt and allocation_of(p) in (receipt, f"{receipt}:{invoice_id}")
                    and minor(p) == amount for p in entries)
        for receipt, amount in applied.items())


def _settled_in_celerp(state: dict) -> bool:
    """Whether an imported invoice needs nothing more in Celerp: void, or owing nothing (paid,
    written off, settled by credit), by the rule the payment projection marks it paid by."""
    from celerp.services.doc_balance import is_owed

    return state.get("status") == "void" or not is_owed(state)


async def stripe_invoices_settled(company_id: str, invoice_ids: list[str]) -> set[str]:
    """The Stripe invoice ids among ``invoice_ids`` whose imported Celerp invoice needs nothing
    more (_settled_in_celerp); one not imported is not among them."""
    import uuid

    import sqlalchemy as sa

    from celerp.db import SessionLocal
    from celerp.models.projections import Projection

    entity_ids = {stripe_invoice_doc(i): i for i in invoice_ids}
    if not entity_ids:
        return set()
    async with SessionLocal() as session:
        rows = (await session.execute(sa.select(Projection.entity_id, Projection.state).where(
            Projection.company_id == uuid.UUID(str(company_id)),
            Projection.entity_id.in_(entity_ids)))).all()
    return {entity_ids[entity_id] for entity_id, state in rows if _settled_in_celerp(state or {})}


async def stripe_invoice_adoption(company_id: str, invoice: dict) -> tuple[str, dict] | None:
    """(entity id, books) on which to ask the relay to record the payments Stripe holds for a
    Stripe invoice, or None when there is nothing to record: it is not an issued invoice, or
    Stripe took no money on it (credit settled it, or it is open or uncollectible with nothing
    paid) and its document holds Stripe's allocation to it as it stands
    (_stripe_allocation_unheld), or that document holds what Stripe took: Stripe applies a
    payment to it, or (paid outside Stripe) it needs nothing more in Celerp
    (_settled_in_celerp). Money Stripe took on an invoice whose document cannot take a payment
    (never imported, not finalized, or void) is asked for all the same, named for that document
    on books with no rate (payment_books with no document): it waits as one unmatched payment
    whichever came first, the void or the ask. An invoice that embeds only the first page of
    its payments is always asked about: the relay reads its whole list. The books are
    otherwise the invoice's own (payment_books); a refusal raises StripeListed."""
    import uuid

    from celerp.connectors.stripe import ISSUED_INVOICE_STATES
    from celerp.db import SessionLocal
    from celerp.models.projections import Projection
    from celerp.services.payments import recorded_homes
    from celerp_docs.routes_payments import payment_books

    status = invoice.get("status")
    if status not in ISSUED_INVOICE_STATES:
        return None
    # Paid with nothing paid and not outside Stripe: credit (the customer's balance, a credit
    # note) settled it, which settle_stripe_customer_credit follows.
    pays = ((status == "paid" or (invoice.get("amount_paid") or 0) > 0)
            and not (invoice.get("amount_paid") == 0 and not invoice.get("paid_out_of_band")))
    cid = uuid.UUID(str(company_id))
    entity_id = stripe_invoice_doc(invoice["id"])
    with _stripe_refusals_listed():
        async with SessionLocal() as session:
            row = await session.get(Projection, {"company_id": cid, "entity_id": entity_id})
            state = row.state if row is not None else {}
            if not state.get("finalized") or state.get("status") == "void":
                return (entity_id, await payment_books(session, cid, None)) if pays else None
            applied = _stripe_payments_applied(invoice)
            receipts = set(applied or ()) | {p.get("reference") for p in state.get("payments") or []
                                             if p.get("method") == STRIPE}
            recorded = {key for r in receipts if r for key in await recorded_homes(session, r)}
            if not _stripe_allocation_unheld(state, invoice["id"], applied, recorded):
                if not pays:
                    return None
                if applied is not None and (applied or _settled_in_celerp(state)):
                    return None
            return entity_id, await payment_books(session, cid, state)


async def settle_stripe_customer_credit(company_id: str, invoice_id: str):
    """Settle what an imported Stripe invoice took from the customer's Stripe credit balance
    (``stripe_balance_applied``) from that customer's Stripe credit notes holding balance
    credit (``stripe_balance_credit``), oldest first, through apply_credit_note. Returns what
    is still unsettled because no credit note in Celerp holds it (0 once settled, or once
    the invoice owes nothing). Re-running applies nothing twice: each application counts
    against both sides. A refusal raises StripeListed."""
    import uuid
    from decimal import Decimal

    from sqlalchemy import select

    from celerp.db import SessionLocal
    from celerp.models.projections import Projection
    from celerp.services.money import round_money, to_decimal, to_stored_float
    from celerp_docs.routes import _payable_balance, apply_credit_note

    def stripe_applied(state: dict, side: str) -> Decimal:
        return money_total(p.get("amount") or 0 for p in state.get("payments") or []
                           if p.get("status") != VOIDED and str(p.get(side) or "").startswith("doc:stripe:"))

    cid = uuid.UUID(str(company_id))
    entity_id = stripe_invoice_doc(invoice_id)
    with _stripe_refusals_listed():
        async with SessionLocal() as session:
            row = await session.get(Projection, {"company_id": cid, "entity_id": entity_id})
            inv = (row.state if row is not None else None) or {}
            applied = to_decimal(inv.get("stripe_balance_applied") or 0)
            if applied <= 0 or not inv.get("finalized") or inv.get("status") == "void":
                return Decimal(0)
            currency = str(inv.get(CURRENCY) or "USD").upper()
            need = min(applied - stripe_applied(inv, "source_doc_id"), _payable_balance(inv))
            if need <= 0:
                return Decimal(0)
            notes = (await session.execute(select(Projection).where(
                Projection.company_id == cid, Projection.entity_type == "doc",
                Projection.entity_id.like("doc:stripe:%")))).scalars().all()
            sources = sorted((n for n in notes if (n.state or {}).get("doc_type") == "credit_note"
                              and n.state.get("contact_id") == inv.get("contact_id")
                              and str(n.state.get(CURRENCY) or "USD").upper() == currency
                              and n.state.get("finalized") and n.state.get("status") not in UNISSUED_STATUSES
                              and to_decimal(n.state.get("stripe_balance_credit") or 0) > 0),
                             key=lambda n: (str(n.state.get("issue_date") or ""), n.entity_id))
            actor = await _owner_actor(session, cid, "Stripe")
            for note in sources:
                left = min(_payable_balance(note.state), to_decimal(note.state["stripe_balance_credit"])
                           - stripe_applied(note.state, "target_doc_id"))
                take = round_money(min(left, need), currency)
                if take <= 0:
                    continue
                await apply_credit_note(
                    session, cid, note.entity_id, entity_id, to_stored_float(take), payment_date=inv.get("issue_date"),
                    actor_id=actor.id, source=STRIPE,
                    idempotency_key=f"stripe-balance:{note.entity_id}:{entity_id}:{applied - need}")
                need = money_total([need, -take])
                if need <= 0:
                    break
            await session.commit()
            return max(need, Decimal(0))


async def stripe_payment_books(company_id: str) -> dict:
    """The books a Stripe payment that pays no invoice is kept on: it waits among the
    unmatched payments, so they carry no rate (payment_books with no document); a refusal
    raises StripeListed."""
    import uuid

    from celerp.db import SessionLocal
    from celerp_docs.routes_payments import payment_books

    with _stripe_refusals_listed():
        async with SessionLocal() as session:
            return await payment_books(session, uuid.UUID(str(company_id)), None)
