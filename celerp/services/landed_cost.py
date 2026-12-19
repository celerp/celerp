# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Landed-cost allocation (P3): spread a bill's capitalisable charges (freight/insurance/duty +
non-recoverable import VAT) across its stocked goods lines by value, returning each line's landed cost
per kind as the exact amount it takes. Its receipts draw what is left of each charge in parts
(landed_received). Pure and deterministic.
"""
from __future__ import annotations

from collections.abc import Hashable
from decimal import Decimal

from celerp.services.money import Booked, allocate_pro_rata, booked_shares, money_text, money_total, round_money, to_decimal


def allocate_landed_cost(
    goods: list[dict],
    components: list[dict],
    currency: str,
) -> dict[Hashable, dict[str, Decimal]]:
    """Allocate landed-cost components across goods lines by value.

    goods:      [{"key": hashable line key, "value": float (extended base-currency cost), "qty": float}]
    components: [{"kind": str, "amount": float (base-currency, capitalisable only)}]

    Returns {goods_key: {kind: landed amount}}. Per kind, the shares, rounded to the minor unit of
    `currency` (the base currency), sum exactly to the component pool (allocate_pro_rata, largest
    remainder, so no line takes less than nothing); falls back to a quantity basis when the total
    goods value is zero. Each share is the absolute amount the line takes, never a figure per
    unit, so what its receipts capitalise adds up to it exactly.
    """
    result: dict[Hashable, dict[str, Decimal]] = {g["key"]: {} for g in goods}
    if not goods:
        return result

    total_value = money_total(g["value"] for g in goods)
    total_qty = sum(float(g["qty"]) for g in goods)

    by_kind: dict[str, Decimal] = {}
    for c in components:
        amt = to_decimal(c.get("amount"))
        if amt:
            by_kind[c["kind"]] = money_total((by_kind.get(c["kind"], Decimal(0)), amt))

    use_value = total_value > 0
    if not use_value and total_qty <= 0:
        return result  # nothing to allocate against

    def _basis(g: dict) -> Decimal:
        return to_decimal(g["value"] if use_value else g["qty"])

    for kind, pool in by_kind.items():
        if pool <= 0:
            continue
        shares = dict(zip((g["key"] for g in goods),
                          allocate_pro_rata(pool, [_basis(g) for g in goods], currency)))
        for g in goods:
            if float(g["qty"]) and shares[g["key"]]:
                result[g["key"]][kind] = shares[g["key"]]
    return result


async def compute_bill_landed_allocation(session, company_id, doc_state: dict) -> dict[int, dict[str, Decimal]]:
    """Allocate a bill's capitalisable charges across the lines it brings in as stock.

    Returns {line index: {kind: the landed amount the line takes}}. Every stock line
    takes its share, whether or not it names an item or SKU. The charges are its charge lines,
    each at what the bill's entry books for it after its share of any discount
    (bill_line_charges), and the shipping it charged, which is freight. Recoverable import VAT
    is excluded (it does not capitalise); landed amounts are converted to base currency by the
    bill conversion rate. Reuses the same account-routing logic as the bill JE so cost
    allocation and GL postings stay consistent.
    """
    from celerp.models.company import Company
    from celerp.models.projections import Projection
    from celerp.accounting_roles import LANDED_KIND_BY_ROLE, AccountRole
    from celerp.services.auto_je import bill_line_charges, bill_line_kind, landed_role_for_line
    from celerp.services.money import require_doc_rate, to_base
    from celerp.services.units import is_non_stock_line

    company = await session.get(Company, company_id)
    base_currency = (company.settings.get("currency", "USD") if company else "USD")
    rate = require_doc_rate(doc_state, base_currency)
    shipping = to_base(doc_state.get("shipping") or 0, rate, base_currency)
    components: list[dict] = [{"kind": LANDED_KIND_BY_ROLE[AccountRole.LANDED_FREIGHT], "amount": shipping}]
    goods: list[dict] = []
    lines = doc_state.get("line_items", [])
    for index, (li, (gross, discount, _tax)) in enumerate(zip(lines, bill_line_charges(doc_state))):
        base_amt = to_base(gross, rate, base_currency)
        role = await landed_role_for_line(session, company_id, li)
        if role in LANDED_KIND_BY_ROLE:
            charged = to_base(gross - discount, rate, base_currency)
            if charged:
                components.append({"kind": LANDED_KIND_BY_ROLE[role], "amount": charged})
            continue
        if role == AccountRole.TAX_INPUT:
            continue  # recoverable import VAT: not capitalised
        # Goods line: include if the bill brings it in as stock (skip service/non-stock lines).
        if bill_line_kind(li) != "stock":
            continue
        inv_type = None
        item_id = li.get("item_id") or li.get("entity_id")
        if item_id:
            proj = await session.get(Projection, {"company_id": company_id, "entity_id": str(item_id)})
            if proj:
                inv_type = proj.state.get("inventory_type")
        if not is_non_stock_line(inv_type, li.get("sell_by")) and base_amt > 0:
            goods.append({"key": index, "value": base_amt, "qty": float(li.get("quantity") or 0)})
    return allocate_landed_cost(goods, components, base_currency)


def landed_received(allocation: dict[int, dict[str, Decimal]], lines: list[dict], before: dict[int, Decimal],
                    received: list[tuple[int | None, Decimal, bool]], left: dict[str, Decimal],
                    currency: str) -> list[dict[str, Decimal]]:
    """Per entry of a receipt (its line index, its purchase units, whether its goods take landed
    cost), the landed cost of each kind it takes of what is ``left`` of the bill's charge (the
    persisted remainder, auto_je.landed_left), ``before`` of each line's units received ahead
    of the receipt. Each line takes from its own landed cost (``allocation``) by its units
    (money.booked_shares), so what one line's receipts take never depends on when another
    line's goods arrive, and the line's last units take exactly what is left of it. The receipt
    never takes more than is left of the charge, and the receipt that brings the last of the
    bill's goods takes the whole remainder, whatever the receipts before it took under any
    release. Units whose goods take none (received as an expense) use up their line's share. A
    remainder below zero is refused by name (landed.err_clearing_overdrawn) with what the
    receipt's units take."""
    out: list[dict[str, Decimal]] = [{} for _ in received]
    ordered = {i: to_decimal(line.get("quantity") or 0) for i, line in enumerate(lines)}
    for kind in sorted({k for kinds in allocation.values() for k in kinds}):
        booked = {i: to_decimal(kinds.get(kind) or 0) for i, kinds in allocation.items()
                  if i is not None and kinds.get(kind) and ordered.get(i, Decimal(0)) > 0}
        had = {i: min(before.get(i, Decimal(0)), ordered[i]) for i in booked}
        given = {i: round_money(booked[i] * had[i] / ordered[i], currency) for i in booked}
        shares: list[Decimal] = []
        for index, units, takes in received:
            if index not in booked:
                shares.append(Decimal(0))
                continue
            share = booked_shares([Booked(booked[index], ordered[index], given[index], had[index])], [units], currency)[0]
            had[index] += units
            given[index] += share
            shares.append(share if takes else Decimal(0))
        now = money_total(shares)
        if now <= 0:
            continue
        remainder = to_decimal(left.get(kind) or 0)
        if remainder < 0:
            from celerp.accounting_roles import catalog_refusal, refused  # imports ui.i18n, which reads prices
            raise refused(422, "landed.err_clearing_overdrawn", kind=catalog_refusal(f"posting.role.landed_{kind}"),
                          amount=money_text(now, currency), left=money_text(remainder, currency))
        last = all(had[i] >= ordered[i] for i in booked)
        take = remainder if last else min(now, remainder)
        for part, entry in zip(booked_shares([Booked(share, 1) for share in shares], take, currency), out):
            if part:
                entry[kind] = part
    return out
