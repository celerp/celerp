# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1

"""Auto journal entry creation for document lifecycle events.

Uses doc-scoped idempotency keys so the same doc can never produce
duplicate JEs regardless of trigger source (API, import, doctor repair).
"""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass, field
from enum import Enum
from datetime import date, datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING, Callable, Collection, Mapping
from decimal import Decimal as _Dec

from celerp.accounting_roles import (
    CONSIGNOR_FIELD,
    CONSIGNOR_PAYABLE_FIELD,
    INVENTORY_VALUE_ROLES,
    LANDED_ROLE_BY_KIND,
    LOT_ACCOUNT_FIELD,
    ROLE_TYPES,
    AccountRole,
    Refused,
    catalog_refusal,
    refusal,
    refused,
)
from celerp.db import among
from celerp.events.engine import emit_event
from celerp.events.schemas import FEE_ASKERS
from celerp.json_text import dump_json
from celerp.models.projections import Projection
from celerp.services.account_roles import (
    AmbiguousOriginError,
    ConsignmentNoCostError,
    ConsignorUnknownError,
    LotOriginError,
    NotOwnedError,
    consignor_of,
    current_settings,
    is_consigned,
    lineage,
    line_has_role,
    line_roles,
    lot_account,
    merge_survivors,
    resolve,
    resolve_importing,
    resolve_many,
    party_key,
    scope_codes,
    sold_lot_account,
    sold_lot_key,
    split_party_key,
    surviving_key,
)
from celerp.services.business_time import business_date_of, company_today
from celerp.services.record_quantities import sent_out_by
from celerp.services import doc_asset_lines, recognition
from celerp.services.doc_balance import CREDIT_APPLICATION_METHODS, amount_due, credited_amount, is_owed, outstanding_balance, settles_on_invoice
from celerp.services.company_lock import lock_company, lock_projections
from celerp.services.document_lines import line_item_id, stock_quantity
from celerp.services.fulfill import SHIPMENT_EVENTS
from celerp.services.je_keys import je_idempotency_key, je_void_data, unminted_payment_key
from celerp.services.journal_accounts import (
    CONTROL, HEADER, Funded, UnbalancedJournalEntry, bank_currencies, copy_fund_split, fund_legs, fund_open_amounts,
    fund_open_shares, funds_enabled, income_account_of, line_legs, lock_accounts, note_fund_lines, posted_copies,
    posted_fund_shares, require_income_account,
)
from celerp.services.peer_lines import copy_posted_lines, leg_funds, posted_line_funds
from celerp.services.line_measures import splitting_allowed
from celerp.services.line_taxes import amounts_before_line_tax, bare_rate_taxes
from celerp.services.lot_origin import (
    booked_value, held_value, in_stock, is_stock_type, left_since_added, placed_automatically, recorded_not_placed,
    recorded_value, value_moved,
)
from celerp.services.money import AMOUNT_PREFIXES, CURRENCY, LINE_NO, Booked, booked_shares, line_no, numbered, allocate_pro_rata, books_currency, checked_exchange_rate, currency_dp, document_line_amount, line_moves, money_text, money_net, money_total, received_share, require_doc_rate, require_line_amount, round_basis, round_money, settling_rest, SIDE_PAIRS, SIDES, split_to_base, stored_parts, to_base, to_decimal, to_float, to_stored_float
from celerp.services.posting_dates import correction_day, void_reversal
from celerp.services.pick import (
    as_lot, attribute_holds, in_recorded_order, line_draw_sources, plan_line_draws, resolve_pick_method,
)
from celerp.services.units import is_non_stock_line, line_receive_kind
from celerp.services.withholding_correction import FIX as WITHHOLDING_FIX
from celerp.tax_regimes import (NOTE_TYPES, cash_basis_key, charged, doc_side, doc_tax_holders, doc_tax_lists, misplaced_tax,
                                self_assessed, tax_entries, withheld_on_document)
from sqlalchemy import String, and_, func, or_
from sqlalchemy import select as _select
from ui.i18n import t
from celerp.services.company_settings import SYSTEM
from celerp.services.payments import STRIPE

if TYPE_CHECKING:
    from celerp.models.ledger import LedgerEntry

R = AccountRole


def _line(code: str, role, debit=0.0, credit=0.0) -> dict:
    """A journal line posted for ``role``: the role rides on the line as its snapshot."""
    return {"account": code, "account_roles": [str(role)], "debit": debit, "credit": credit}


def swapped(line: dict) -> dict:
    """``line`` posted back: its debit and credit exchanged, everything else (account, roles,
    fund, party) kept, so the pair nets to nothing on every key."""
    return {**line, "debit": line.get("credit") or 0, "credit": line.get("debit") or 0}


def _origin_line(settings: dict, code: str, role, debit=0.0, credit=0.0) -> dict:
    """A line continuing a balance on the account it was recognized on. The role rides
    along when that account has served it; an account recorded before the company had
    posting accounts is left for the books to classify once it does."""
    if code in scope_codes(settings, role):
        return _line(code, role, debit, credit)
    return {"account": code, "debit": debit, "credit": credit}


def _revenue_line(settings: dict, code: str, debit=0.0, credit=0.0) -> dict:
    """A line moving a sale's revenue on ``code``: posted for sales revenue when that
    account has served it, else explicitly unclassified, so an income account another
    role targets (other income as the stock gain account) is never read as that role.
    It reads as revenue by its account's type (_revenue_sold_on)."""
    if code in scope_codes(settings, R.SALES_REVENUE):
        return _line(code, R.SALES_REVENUE, debit, credit)
    return {"account": code, "account_roles": [], "debit": debit, "credit": credit}


def _tax_line(acc: dict, role, code: str, debit=0.0, credit=0.0) -> dict:
    """A tax line on ``code``: posted for ``role`` on that role's account; an account a tax code
    names for itself (a perception's account for the authority) is classified by the books at
    posting, as any line naming only its account, so it is never read as the side's tax role."""
    if code == acc.get(role):
        return _line(code, role, debit, credit)
    return {"account": code, "debit": debit, "credit": credit}


def _lot_line(settings: dict, key: str, debit=0.0, credit=0.0) -> dict:
    """A line moving a lot's value on the account the lot recorded (account_roles.
    sold_lot_key): purchased or opening inventory, whichever that account has served,
    or for consigned goods the consignor payable, naming the consignor it is owed to."""
    code, contact = split_party_key(key)
    if code in scope_codes(settings, R.CONSIGNOR_PAYABLE):
        role = R.CONSIGNOR_PAYABLE
    elif code in scope_codes(settings, R.INVENTORY_PURCHASED):
        role = R.INVENTORY_PURCHASED
    else:
        role = R.INVENTORY_OPENING
    line = _origin_line(settings, code, role, debit, credit)
    if contact:
        line["contact"] = contact
    return line


# Ledger metadata key set on a doc.created written by a raw snapshot import. It is
# the only doc.created that may carry an issued document, so the Doctor reads this
# record rather than the payload's status.
IMPORTED_SNAPSHOT = "imported_snapshot"

# Ledger metadata key set on the doc.created of a purchase order or bill imported into
# books whose opening balances already hold it: the goods received on it are opening
# stock and what is owed on it is an opening payable, so the import posts nothing and
# only what happens on the document afterwards does.
IMPORTED_OPENING = "in_opening_balances"

# Ledger metadata key on the doc.created of a document imported into live books: the
# treatment it was imported with, "opening_balances" (the opening balances hold it) or
# "record_now" (the import booked it through the entries the app posts for it).
IMPORT_TREATMENT = "import_treatment"

# Ledger metadata key on every event the one-time correction of earlier imports wrote.
IMPORTED_CUTOVER = "imported_cutover"


# The statuses an imported document of each type that posts is issued in. Any other
# status (draft, void, converted, expired, or one the type does not take) posts nothing.
IMPORTED_ISSUE_STATUSES: dict[str, frozenset[str]] = {
    "invoice": frozenset({"sent", "final", "partial", "paid", "awaiting_payment"}),
    "credit_note": frozenset({"sent", "final", "partial", "paid", "awaiting_payment"}),
    "purchase_order": frozenset({"received", "partially_received", "final"}),
    "bill": frozenset({"awaiting_payment", "partial", "paid", "final", "received", "partially_received"}),
}

# Document types a supplier numbers: imported, two suppliers' may carry one number.
SUPPLIER_NUMBERED = frozenset({"bill"})


def imported_issue_kind(data: dict) -> str | None:
    """What an imported snapshot was issued as, or None for one not issued.

    How an issued one enters the books is its ``import_treatment``: already in the
    opening balances (nothing posts) or recorded now (it posts as the app posts it). An
    invoice or credit note is recorded now unless it says otherwise; a bill, or a
    purchase order with goods received, must say which. Shared by the import endpoints,
    the import screen (which asks for the treatment) and the Doctor (which only repairs
    an entry the document's own history says should exist)."""
    status = str(data.get("status") or "draft")
    doc_type = str(data.get("doc_type") or "")
    if status in IMPORTED_ISSUE_STATUSES.get(doc_type, ()) and books_entry(data):
        return doc_type
    return None


def _exchange_gap(entries: list[dict]) -> _Dec:
    return (money_total(e.get("debit") for e in entries)
            - money_total(e.get("credit") for e in entries))


def _fx_difference_role(entries: list[dict]) -> AccountRole | None:
    """The role of the exchange difference that balances ``entries``: a gain when the
    credit side is short, a loss when the debit side is, None when they agree."""
    gap = _exchange_gap(entries)
    if gap == 0:
        return None
    return R.FX_GAIN if gap > 0 else R.FX_LOSS


def _balanced_with_fx_difference(entries: list[dict], difference: dict | None) -> list[dict]:
    """The entry, plus the exchange difference line that makes it balance.

    A receivable or payable can only be cleared at the rate it was raised at, and
    cash can only move at the rate it actually converted at. When a document is
    settled at a different rate from the one it was issued at, those two amounts
    differ and the entry is short on one side by exactly that difference. It is a
    realised exchange gain or loss, and this is the line an accountant writes by
    hand for it.

    The side is not decided here, it is read off the entry: whichever side is
    short takes the line. One rule covers a receipt and a payment, a gain and a
    loss, without a sign convention to get backwards. ``difference`` is the line's
    account and roles: the exchange gain or loss account for new recognition, or the
    original entry's own difference line when reversing it.

    Returned untouched when the two rates agree, which is every document in the
    company's own currency. A difference of zero is not a difference, and a line
    for it would put an account with no movement on the statement of every
    document ever settled.
    """
    gap = _exchange_gap(entries)
    if gap == 0:
        return entries
    short_side = "credit" if gap > 0 else "debit"
    return entries + [{**(difference or {}), "debit": 0.0, "credit": 0.0, short_side: to_stored_float(abs(gap))}]


async def _with_fx_difference(session, company_id, entries: list[dict]) -> list[dict]:
    """``entries`` with the exchange gain or loss line that makes them balance, if any
    (_balanced_with_fx_difference)."""
    fx_role = _fx_difference_role(entries)
    if fx_role is None:
        return entries
    return _balanced_with_fx_difference(entries, await _fx_line(session, company_id, fx_role))


async def _fx_line(session, company_id, fx_role) -> dict:
    """The exchange gain or loss line for new recognition, on the role's account or, while
    a migration is still importing, the source books' own (resolve_importing)."""
    account = await resolve_importing(session, company_id, fx_role)
    return _origin_line(await current_settings(session, company_id), account, fx_role)


async def company_currency(session, company_id) -> str:
    """The currency the company keeps its books in."""
    from celerp.models.company import Company
    company = await session.get(Company, company_id)
    return books_currency(company.settings or {}) if company else "USD"


async def entry_day(session, company_id, recorded: object = None) -> str:
    """The date an automatic entry carries, and so the date its period lock is checked
    against: the company's business day of the operation it records, from the date or
    timestamp the operation recorded, or today in the company's timezone when it recorded
    none (business_date_of). Never the server's own date."""
    from fastapi import HTTPException

    try:
        return business_date_of(recorded, (await current_settings(session, company_id)).get("timezone"))
    except Refused as exc:
        raise HTTPException(status_code=422, detail=exc.detail) from exc


async def _emit_auto_posted_je(
    session,
    *,
    company_id,
    user_id,
    je_id: str,
    record_id: str | None,
    idem_create: str,
    idem_posted: str,
    memo: str,
    entries: list[dict],
    metadata_: dict,
    ts: str | None = None,
    currency: str | None = None,
    extra: dict | None = None,
) -> None:
    """Post an automatic JE. The one place its amounts become money: every line is rounded
    to the company currency (*currency* when the producer already holds the books it posts
    on), except a copy of a posted line, which the boundary keeps as posted, and an entry that does not balance after rounding is refused, so producers build
    their lines to balance once rounded. *record_id* names the record the entry posts for
    (a document, a List, an item, an order; None for an entry of no record), so the boundary
    judges the entry by where that record came from; the gift answers on its lines (_stamp_gifts)
    are the ones the boundary keeps. *extra* adds fields the created event records
    with the entry (a module journal's source and request hash). A line that moves nothing
    once rounded (``line_moves``) is not written, so no producer can post one; a copy of a
    posted line is written as posted, so its line numbers and amounts are its source's. Each
    line keeps the number it was given at (money.line_no) whatever parts it is written as."""
    currency = currency or await company_currency(session, company_id)
    # A copy or part of a posted entry is left as posted, as the boundary keeps it
    # (posted_copies); a line naming an entry it does not conserve is left as given for the
    # boundary to judge, which refuses rounding what it carries; any other line is rounded.
    copies = await posted_copies(session, company_id, entries, currency)

    def kept(e: dict, copy: bool) -> list[dict]:
        if copy or e.get("posted_from") or any(e.get(key) for key in SIDE_PAIRS[1]):
            return [{**e, **{side: to_stored_float(to_decimal(e.get(side) or 0) if copy or e.get("posted_from")
                                                   else round_money(e.get(side) or 0, currency), posted=copy)
                             for side in SIDES}}]
        # A computed amount in the books' currency is written as the parts a stored float keeps
        # (money.stored_parts), one line each, so a sum of keepable amounts posts exactly. A line
        # with a foreign amount is one line, as its two currencies must say the same move.
        parts = {side: stored_parts(round_money(e.get(side) or 0, currency)) for side in SIDES}
        if all(len(p) == 1 for p in parts.values()):
            return [{**e, "debit": parts["debit"][0], "credit": parts["credit"][0]}]
        return [{**e, "debit": 0.0, "credit": 0.0, side: part} for side in SIDES for part in parts[side]]

    # Each line keeps its number (money.line_no) through the parts it is written as and the
    # lines not written, so a reference to a line names it as stored (money.line_parts).
    rounded = [(line, copy) for n, (e, copy) in enumerate(zip(entries, copies))
               for line in kept({**e, LINE_NO: line_no(e, n)}, copy)]
    entries = numbered([e for e, copy in rounded if copy or line_moves(e)])
    debits = money_total(e["debit"] for e in entries)
    credits = money_total(e["credit"] for e in entries)
    if debits != credits:
        raise UnbalancedJournalEntry("error.auto_je_unbalanced", memo=memo, debits=str(debits),
                                     credits=str(credits), currency=currency)
    payload = {**(extra or {}), "memo": memo, "entries": entries}
    if record_id:
        payload["record_id"] = record_id
    if ts:
        payload["ts"] = ts

    await emit_event(
        session,
        company_id=company_id,
        entity_id=je_id,
        entity_type="journal_entry",
        event_type="acc.journal_entry.created",
        data=payload,
        actor_id=user_id,
        location_id=None,
        source="auto_je",
        idempotency_key=idem_create,
        metadata_=metadata_,
        keep_gifts=True,
        books_currency=currency,
    )
    await emit_event(
        session,
        company_id=company_id,
        entity_id=je_id,
        entity_type="journal_entry",
        event_type="acc.journal_entry.posted",
        data={"ts": ts} if ts else {},
        actor_id=user_id,
        location_id=None,
        source="auto_je",
        idempotency_key=idem_posted,
        metadata_=metadata_,
    )


@dataclass
class CogsResult:
    """COGS for a document with its per-line lot allocation.

    ``allocations`` is keyed by the line's index in doc["line_items"] as a
    string (JSON metadata round-trips string keys). Each entry carries the lots
    the line prices at (lot_entity_id, qty, unit_cost, and the inventory account the
    lot is valued in), the provisional_qty no lot could cover (costed only once
    it ships), and the line's total amount. ``by_account``
    is the total split by those inventory accounts. ``ambiguous`` is True when at
    least one splittable line exceeds its bound lot, so bound-lot-only pricing is a
    guess rather than an exact cost. ``payables`` names, for each consigned lot sold for
    the first time, the consignor payable account it is costed against and the consignor
    it is owed to, which the poster records on the lot (record_consignor_payables).
    """
    total: float = 0.0
    allocations: dict[str, dict] = field(default_factory=dict)
    by_account: dict[str, _Dec] = field(default_factory=dict)
    ambiguous: bool = False
    payables: dict[str, dict[str, str]] = field(default_factory=dict)



def lot_unit_cost(state: dict) -> _Dec:
    """A lot's per-unit cost, exact: cost_total spread over its own quantity when that
    quantity is positive; otherwise the unit cost a zero-quantity lot keeps
    (cost_price, landed cost included), which is what each unit that arrives will be
    costed at. It stays a Decimal until it is stored (round_basis) or becomes money
    (round_money)."""
    cost_total = state.get("cost_total")
    qty = to_decimal(state.get("quantity"))
    if cost_total is not None and qty > 0:
        return to_decimal(cost_total) / qty
    return to_decimal(state.get("cost_price"))


async def doc_lot_pool(session, company_id, doc_id: str | None, line_items: list[dict]):
    """Every lot a document's lines may draw from, read once: ``(lots, attributed)``.

    ``lots`` maps entity id to a lot dict (pick.as_lot) carrying the document-level
    demand claim; ``attributed`` maps each line index to the holds of ``doc_id`` that
    belong to it (pick.attribute_holds), so one line never draws another line's hold.
    Goods out with the customer on this document (drawn from a memo onto it, or sold on it
    and kept sold through a revert to draft) are its own, as its holds are; goods out on
    any other document are nobody's to cost."""
    from celerp_inventory.projections import OWN_RESERVED, demand_claim

    def claim(state: dict) -> str | None:
        if doc_id and state.get("status") in ("memo_out", "sold") and state.get("status_doc_id") == doc_id:
            return OWN_RESERVED
        return demand_claim(state, doc_id)

    rows = (await session.execute(_select(Projection).where(
        Projection.company_id == company_id, Projection.entity_type == "item"))).scalars().all()
    lots = {r.entity_id: as_lot(r.entity_id, r.created_at, r.state or {}, claim(r.state or {}))
            for r in await in_recorded_order(session, company_id, rows)}
    held = {eid: lot["state"] for eid, lot in lots.items() if lot["claim"] == "reserved"}
    attributed, _orphans, _ambiguous = attribute_holds(line_items, held)
    return lots, attributed


def _span_line_lots(
    lots: dict[str, dict], attributed: dict[int, list[str]], line_items: list[dict], index: int,
    primary_proj, needed: float, method: str, remaining: dict[str, float],
) -> tuple[list[dict], float]:
    """Resolve a spanning line's draws across the SKU's lots with the shared line
    planner: the line's own holds, its bound lot, then free lots of the SKU in pick
    order, never a lot another line holds or binds, and never stock an earlier line of
    the document already drew or another unshipped invoice already costed
    (``remaining``). Returns (lots, provisional_qty); the shortfall no lot covers
    costs nothing until goods for it ship, when fulfillment books their actual cost.
    """
    own, primary, free = line_draw_sources(line_items, index, lots, attributed, method)
    bound = primary_proj.entity_id
    held_elsewhere = any(bound in ids for i, ids in attributed.items() if i != index)
    if primary is None and bound not in {lot["entity_id"] for lot in own} and not held_elsewhere:
        # The bound lot is what the line names: it is costed first whatever its status,
        # as long as no other line holds it.
        primary = lots.get(bound) or as_lot(bound, primary_proj.created_at, primary_proj.state or {}, None)
    draws, short_qty = plan_line_draws(needed, own=own, primary=primary, free=free,
                                       method=method, remaining=remaining)
    units = [lot_unit_cost(lot["state"]) for lot, _take, _is_full in draws]
    out = [{"lot_entity_id": lot["entity_id"], "qty": take, "unit_cost": round_basis(unit, refuse=False),
            "state": lot["state"]} for (lot, take, _is_full), unit in zip(draws, units)]
    return out, short_qty


def _draw_value(state: dict, take: float, currency: str) -> _Dec:
    """What a lot's account gives up when ``take`` units of it are drawn: what it is booked at
    less what the units staying keep, each to the cent (lot_origin.value_moved), so the draws
    of a lot sum to what it is booked at; units past its own quantity at its unit cost."""
    qty, want = to_decimal(state.get("quantity")), to_decimal(take)
    own = min(want, max(qty, _Dec(0)))
    beyond = round_money(lot_unit_cost(state) * (want - own), currency) if want > own else _Dec(0)
    if own <= 0:
        return beyond
    after = None
    if own < qty:
        after = {**state, "quantity": float(qty - own)}
        if state.get("cost_total") is not None:
            after["cost_total"] = round_money(to_decimal(state["cost_total"]) * (qty - own) / qty, currency)
    return value_moved(state, after, currency) + beyond




async def compute_doc_cogs(
    session, company_id, doc: dict, *, span_lots: bool = False, doc_id: str | None = None,
    booked: dict[str, dict] | None = None,
) -> CogsResult:
    """Cost a document's stock lines at posting time, lot by lot.

    Each line prices at the specific lots it draws (specific identification by
    lot). A splittable line whose quantity exceeds its bound lot is flagged
    ambiguous: the remainder physically comes from sibling lots at their own
    costs, so extrapolating the bound lot's unit cost is a guess.

    span_lots=False prices the whole line at the bound lot's unit cost (the
    historical extrapolation) and leaves the ambiguity to the caller - the
    backfill refuses to post a guess. span_lots=True (live finalize) costs only
    goods on hand that no other unshipped invoice has already costed
    (unshipped_claims, in finalize order): a line within its bound lot's free
    units prices there; a splittable line beyond them resolves the remainder
    across the SKU's other lots - available ones plus lots reserved by doc_id -
    in the effective pick order; whatever no lot covers is provisional_qty and
    costs nothing until it ships, when fulfillment books its actual cost.

    Lines are allocated together in document order with the shared line planner, the
    way fulfillment draws them: a lot another line holds or binds is never a sibling,
    and stock an earlier line drew is not drawn again.

    Non-stock lines (service, freight) hold no goods and contribute nothing.
    Per-line amounts are clamped at zero so one mis-costed lot cannot cancel
    correctly costed siblings.

    Consigned goods are costed against the consignor payable: the one the lot recorded
    on its first sale, else the role's account now (in ``payables``). Consigned goods
    with no known cost are refused.

    ``booked`` reads each lot as a past entry booked it (_states_when_booked) in place of
    its projection now; a lot it does not hold is left out, so the result cannot reproduce
    that entry and its caller refuses.
    """
    result = CogsResult()
    payable: list[str] = []  # the consignor payable role's account, resolved once when needed
    currency = await company_currency(session, company_id)

    async def sold_account(lot_id: str, state: dict) -> str:
        if not is_consigned(state) or state.get(CONSIGNOR_PAYABLE_FIELD):
            return sold_lot_account(state)
        consignor = await consignor_of(session, company_id, lot_id, state)
        if not consignor:
            raise ConsignorUnknownError(str(state.get("sku") or ""))
        if not payable:
            payable.append(await resolve(session, company_id, R.CONSIGNOR_PAYABLE))
        result.payables[lot_id] = {CONSIGNOR_PAYABLE_FIELD: payable[0], CONSIGNOR_FIELD: consignor}
        return payable[0]

    line_items = doc.get("line_items", [])
    pool: tuple | None = None
    remaining: dict[str, float] = {}
    settings: dict | None = None
    claimed: dict[str, float] = {}

    async def claims_on(lots) -> dict[str, float]:
        # What other unshipped invoices hold of ``lots`` (every lot when None), per lot.
        held: dict[str, float] = {}
        for claim in await unshipped_claims(session, company_id, exclude=doc_id, costed=False, lots=lots):
            held[claim.lot_id] = held.get(claim.lot_id, 0.0) + claim.qty
        return held

    if span_lots:
        # The lots the lines name decide whether a line spans; a spanning line reads the rest.
        claimed = await claims_on({str(line_item_id(li)) for li in line_items if line_item_id(li)})
    for index, li in enumerate(line_items):
        line_qty = stock_quantity(li)
        if line_qty <= 0:
            continue
        item_id = li.get("item_id") or li.get("entity_id")
        if not item_id:
            continue
        if booked is None:
            proj = await session.get(Projection, {"company_id": company_id, "entity_id": str(item_id)})
            state = proj.state if proj else None
        else:
            state = booked.get(str(item_id))
        if not state:
            continue
        if is_non_stock_line(state.get("inventory_type"), state.get("sell_by")):
            continue
        unit_cost = lot_unit_cost(state)
        bound_qty = float(state.get("quantity") or 0)
        spans = line_qty > bound_qty + 1e-9 and splitting_allowed(state)
        if spans:
            result.ambiguous = True
        free = max(0.0, bound_qty - claimed.get(str(item_id), 0.0))
        if span_lots and line_qty > free + 1e-9 and splitting_allowed(state):
            if pool is None:
                from celerp.models.company import Company
                company = await session.get(Company, company_id)
                settings = (company.settings or {}) if company else {}
                pool = await doc_lot_pool(session, company_id, doc_id, line_items)
                claimed = await claims_on(None)
                # Units other unshipped invoices already costed are not this document's.
                for lot_id, qty in claimed.items():
                    lot = pool[0].get(lot_id)
                    if lot is not None:
                        remaining[lot_id] = max(0.0, float(lot["quantity"]) - qty)
            lots, provisional_qty = _span_line_lots(
                pool[0], pool[1], line_items, index, proj, line_qty,
                resolve_pick_method(state, settings), remaining)
        elif span_lots and line_qty > free + 1e-9:
            lots = [{"lot_entity_id": str(item_id), "qty": free, "unit_cost": round_basis(unit_cost, refuse=False),
                     "state": state}] if free > 1e-9 else []
            provisional_qty = line_qty - free
        else:
            lots = [{"lot_entity_id": str(item_id), "qty": line_qty, "unit_cost": round_basis(unit_cost, refuse=False),
                     "state": state}]
            provisional_qty = 0.0
        # Each lot is booked at what its account gives up, to the cent as the books carry it
        # (_draw_value): the allocation identity every posting, claim, release and reversal of
        # the line reads (_identified), and the line's cost is their sum.
        for lot in lots:
            lot["booked"] = to_stored_float(max(_Dec(0), _draw_value(lot["state"], lot["qty"], currency)))
        amount = to_stored_float(money_total(lot["booked"] for lot in lots))
        states = {lot["lot_entity_id"]: lot.pop("state") for lot in lots}
        states.setdefault(str(item_id), state)
        for lot_id, lot_state in states.items():
            if is_consigned(lot_state) and lot_state.get("cost_total") is None:
                raise ConsignmentNoCostError(str(lot_state.get("sku") or ""))
        # A lot's cost can only move on the account it is valued in, so a costed line
        # names it, and refuses when the lot's account cannot be proven.
        for lot in lots:
            lot["account"] = await sold_account(lot["lot_entity_id"], states[lot["lot_entity_id"]]) if amount > 0 else None
        if amount > 0:
            for lot in lots:
                lot_id, code = lot["lot_entity_id"], lot["account"]
                if is_consigned(states[lot_id]):
                    code = party_key(code, await consignor_of(session, company_id, lot_id, states[lot_id]))
                result.by_account[code] = money_total((result.by_account.get(code, 0), lot["booked"]))
        result.allocations[str(index)] = {
            "lots": lots, "provisional_qty": provisional_qty, "amount": amount}
        result.total = money_total((result.total, amount))
    return result


async def record_consignor_payables(session, company_id, user_id, payables: dict[str, dict[str, str]]) -> None:
    """Record on each consigned lot the consignor payable its first sale was costed
    against and the consignor it is owed to (CogsResult.payables), where every later
    reversal or settlement of that sale moves (account_roles.sold_lot_key)."""
    for lot_id, data in sorted(payables.items()):
        await emit_event(
            session, company_id=company_id, entity_id=lot_id, entity_type="item",
            event_type="item.consignor_payable.recorded", data=data,
            actor_id=user_id, location_id=None, source="auto_je",
            idempotency_key=f"consignor-payable:{lot_id}", metadata_={})


def _identified(allocations: dict, currency: str, *, whole_line: bool = False) -> dict:
    """A finalize allocation snapshot as its allocation identity: every allocated lot with
    ``booked``, the value it holds now, and ``whole`` and ``value``, the units and value it was
    allocated, which every later release reads (_take), so a claim, a cancel, a cost move or a
    partial shipment gives up exactly what that lot was booked at, whatever order or grouping
    they come in. The line's quantity not tied to a lot is ``provisional``, the same way.

    Finalize books each lot (compute_doc_cogs) and nothing on the provisional quantity, which
    is costed when it ships. A snapshot an older release kept with only the line's amount has
    it shared over its lots by their cost (booked_shares, nothing booked apart): the one place
    a line's amount is spread. An imported invoice's amount (``whole_line``) is what its source
    booked for the whole line, so each delivered lot holds its own cost and the quantity not
    yet delivered holds the rest. The line's amount is the sum of what its parts hold."""
    out = {}
    for idx, alloc in allocations.items():
        lots = [dict(lot) for lot in alloc.get("lots") or []]
        held = to_decimal(alloc.get("provisional_booked"))
        if any("booked" not in lot for lot in lots) or (whole_line and "provisional_booked" not in alloc):
            costs = [to_decimal(lot.get("qty")) * to_decimal(lot.get("unit_cost")) for lot in lots]
            parts = ([Booked(round_money(c, currency), to_decimal(lot.get("qty"))) for c, lot in zip(costs, lots)]
                     + [Booked(None, to_decimal(alloc.get("provisional_qty")))] if whole_line
                     else [Booked(None, c) for c in costs])
            shares = booked_shares(parts, alloc.get("amount"), currency) if parts else []
            for lot, share in zip(lots, shares):
                lot["booked"] = share
            held = shares[-1] if whole_line and parts else _Dec(0)
        for lot in lots:
            lot["booked"] = to_decimal(lot["booked"])
            lot.setdefault("whole", lot.get("qty"))
            lot.setdefault("value", lot["booked"])
        provisional = {"qty": float(alloc.get("provisional_qty") or 0), "booked": held}
        provisional.update(whole=provisional["qty"], value=held)
        out[idx] = {**alloc, "lots": lots, "provisional": provisional, "moved_qty": 0.0,
                    "amount": money_total((*(lot["booked"] for lot in lots), held))}
    return out


def _stored(allocations: dict) -> dict:
    """An allocation identity (_identified) as a snapshot is stored: each lot with the value
    it holds as ``booked`` and the provisional quantity with the value it holds, so the
    snapshot read again starts from what is held now."""
    out = {}
    for idx, alloc in allocations.items():
        provisional = alloc["provisional"]
        out[idx] = {**{k: v for k, v in alloc.items() if k not in ("provisional", "moved_qty")},
                    "lots": [{**{k: v for k, v in lot.items() if k not in ("whole", "value")},
                              "booked": to_stored_float(lot["booked"])} for lot in alloc["lots"]],
                    "provisional_qty": alloc["provisional_qty"], "amount": to_stored_float(alloc["amount"]),
                    **({"provisional_booked": to_stored_float(provisional["booked"])} if provisional["booked"] else {})}
    return out


def _take(lot: dict, units, currency: str) -> _Dec:
    """What ``units`` more of an allocated lot (_identified) give up of its booked value
    (booked_shares in units, over what it was allocated): the lot then holds that many units
    and that much value less."""
    units = min(to_decimal(units), to_decimal(lot.get("qty")))
    whole, value = to_decimal(lot["whole"]), to_decimal(lot["value"])
    share = booked_shares([Booked(value, whole, money_net(value, lot["booked"]), whole - to_decimal(lot.get("qty")))],
                          [units], currency)[0]
    lot["qty"] = float(to_decimal(lot.get("qty")) - units)
    lot["booked"] = money_net(lot["booked"], share)
    return share


def _release(alloc: dict, units, currency: str, lots: list[dict] | None = None) -> float:
    """Release ``units`` of a line's allocation (_identified) no lot names: its provisional
    quantity first, then ``lots`` (its lots unless given) from the last allocated, each part
    giving up what it holds for them (_take), and last the units it owes for goods another
    invoice took with their cost (_less_moved), which hold nothing. That order never depends
    on whether a release came before or after a move, so what it released when it was booked
    is what it releases on every later reading. Returns the units no part held."""
    left_units = to_decimal(units)
    for part in (alloc["provisional"], *reversed(alloc["lots"] if lots is None else lots)):
        take = min(left_units, to_decimal(part.get("qty")))
        if take > 0:
            _take(part, take, currency)
            left_units -= take
    if lots is None:
        take = min(left_units, to_decimal(alloc["moved_qty"]))
        alloc["moved_qty"] = float(to_decimal(alloc["moved_qty"]) - take)
        left_units -= take
    _settle(alloc)
    return float(left_units)


def _settle(alloc: dict) -> None:
    """A line's allocation once parts of it were released: lots holding no units dropped, the
    provisional quantity and the line's amount read from what its parts hold."""
    alloc["lots"] = [lot for lot in alloc["lots"] if float(lot.get("qty") or 0) > 1e-9]
    alloc["provisional_qty"] = alloc["provisional"]["qty"] + alloc["moved_qty"]
    alloc["amount"] = money_total((*(lot["booked"] for lot in alloc["lots"]), alloc["provisional"]["booked"]))


def _copy_identity(allocations: dict) -> dict:
    return {idx: {**alloc, "lots": [dict(lot) for lot in alloc["lots"]], "provisional": dict(alloc["provisional"])}
            for idx, alloc in allocations.items()}


async def _allocated_origin(session, company_id, lot_id: str, among) -> str | None:
    """The lot of ``among`` whose goods ``lot_id`` holds: itself, or the lot it was split off,
    or that one's, in turn (the split lineage _held_where follows down). None when none is."""
    seen: set[str] = set()
    while lot_id and lot_id not in seen:
        if lot_id in among:
            return lot_id
        seen.add(lot_id)
        row = await session.get(Projection, {"company_id": company_id, "entity_id": lot_id})
        lot_id = ((row.state or {}) if row is not None else {}).get("split_from")
    return None


def _recognition_metadata(trigger: str, doc_id: str, allocations: dict | None) -> dict:
    """Metadata of a recognition entry: its trigger and document, and the per-line COGS
    allocation snapshot when it recognizes any, which fulfillment, returns and cost
    corrections true up against (see reconcile_doc_cogs)."""
    metadata_ = {"trigger": trigger, "doc_id": doc_id}
    if allocations:
        metadata_["cogs_allocations"] = allocations
    return metadata_


def _sale_totals(doc: dict, base_currency: str) -> tuple[float, float, float]:
    """A sale document's (total, tax, revenue) in the base currency. Revenue is what the
    total leaves after tax, so converting each side separately cannot leave an entry a
    unit of rounding apart."""
    currency = doc.get("currency", "USD")
    rate = require_doc_rate(doc, base_currency)
    total = to_base(to_stored_float(round_money(doc.get("total", 0), currency)), rate, base_currency)
    tax = to_base(to_stored_float(round_money(doc.get("tax", 0), currency)), rate, base_currency)
    return total, tax, to_stored_float(money_net(total, tax))


def _ledger_withheld(doc: dict, base_currency: str) -> _Dec:
    """The tax withheld on a document (its ``withheld``, tax the payer keeps back for the
    authority; its withheld role, tax_roles), in the books' currency: 0 when none was."""
    withheld = role_amount(doc, "withheld")
    if not withheld:
        return _Dec(0)
    return to_decimal(to_base(to_stored_float(withheld), require_doc_rate(doc, base_currency), base_currency))


def _amounts_before_tax(doc: dict, amounts: list[_Dec], currency: str) -> list[_Dec]:
    """Each line's part of ``amounts`` without the tax its own price holds (amounts_before_line_tax):
    the amount itself on a document whose prices do not include tax."""
    if not doc.get("prices_include_tax"):
        return amounts
    untaxed = amounts_before_line_tax(doc.get("line_items") or [], amounts, tax_entries(doc.get("doc_taxes")))
    return [round_money(amount, currency) for amount in untaxed]


def _line_allocations(doc: dict, base_currency: str, revenue) -> dict[str, dict]:
    """Each line's share of a sale's net (its total less tax), in the document's currency
    and in the books', keyed by the line's index as a string. The header discount and
    shipping spread over the lines in proportion to their amounts (document_line_amount) without
    the tax their prices hold (_amounts_before_tax), and allocate_pro_rata makes the shares sum
    to the net and to ``revenue`` exactly."""
    currency = doc.get("currency", "USD")
    lines = doc.get("line_items") or []
    amounts = [(document_line_amount(li, currency) or _Dec(0)) if isinstance(li, dict) else _Dec(0) for li in lines]
    weights = [max(amount, _Dec(0)) for amount in _amounts_before_tax(doc, amounts, currency)]
    if not any(weights):
        weights = [_Dec(1), *[_Dec(0)] * (len(weights) - 1)]
    net = round_money(doc.get("total", 0), currency) - round_money(doc.get("tax", 0), currency)
    shares = zip(lines, allocate_pro_rata(net, weights, currency), allocate_pro_rata(revenue, weights, base_currency))
    return {str(i): {"line_id": li.get("line_id") if isinstance(li, dict) else None,
                     "doc": to_stored_float(share), "base": to_stored_float(base)}
            for i, (li, share, base) in enumerate(shares)}


def asset_line_proceeds(doc: dict, base_currency: str, asset_id: str) -> _Dec:
    """What the document's line for ``asset_id`` would post to sale clearing, in the books'
    currency: its share of the net (_line_allocations). Zero when no line names the asset."""
    _, _, revenue = _sale_totals(doc, base_currency)
    lines = doc.get("line_items") or []
    return next((to_decimal(share["base"]) for index, share in _line_allocations(doc, base_currency, revenue).items()
                 if isinstance(lines[int(index)], dict) and lines[int(index)].get("asset_id") == asset_id), _Dec(0))


async def _asset_split(session, company_id, doc: dict, base_currency: str, revenue, *,
                       debit: bool) -> tuple[dict | None, list[dict], float]:
    """A sale document's asset lines taken out of its revenue: (the line allocations, a
    clearing line per asset line on the account its sale clears through, the revenue the
    other lines leave). Asset lines post their share of the net to clearing (Cr on an
    invoice, Dr on a credit note), tagged with the asset, and their allocations name that
    account; with none the revenue is whole. No allocations without lines."""
    if not doc.get("line_items"):
        return None, [], revenue
    allocations = _line_allocations(doc, base_currency, revenue)
    if not doc_asset_lines.asset_lines(doc):
        return allocations, [], revenue
    code = await resolve(session, company_id, R.ASSET_DISPOSAL_CLEARING)
    clearing, cleared = [], []
    for index, share in allocations.items():
        asset_id = doc["line_items"][int(index)].get("asset_id")
        if asset_id:
            share["account"] = code
        if asset_id and share["base"]:
            amount = to_decimal(share["base"])
            cleared.append(amount)
            on_debit = debit == (amount > 0)
            clearing.append({**_line(code, R.ASSET_DISPOSAL_CLEARING, debit=abs(share["base"]) if on_debit else 0.0,
                                     credit=0.0 if on_debit else abs(share["base"])), "asset_id": asset_id})
    return allocations, clearing, to_stored_float(money_net(revenue, money_total(cleared)))


def _finalize_cycle(doc: dict, kind: str) -> tuple[str, str]:
    """(JE suffix, idempotency type) of a document's finalize cycle: a re-finalize after
    a revert gets a fresh JE rather than hitting the dedup guard on the voided one."""
    cycle = int(doc.get("revert_count", 0))
    return (f"fin:{cycle}", f"{kind}.finalized:{cycle}") if cycle else ("fin", f"{kind}.finalized")


def refuse_misplaced_tax(settings: dict, doc_type: str | None, state: dict, lines: list[dict]) -> None:
    """Refuse (422, naming the tax) a document carrying a tax for the other side: a
    withholding or other purchase tax on a sale, or a sales-only tax on a purchase. Every
    tax line counts: each line's taxes (or its code), the document taxes and the shipping
    taxes."""
    applied = [*tax_entries(state.get("doc_taxes")), *tax_entries(state.get("shipping_taxes"))]
    for line in lines:
        if isinstance(line, dict):
            applied += tax_entries(line.get("taxes")) or [{"code": line.get("tax_code")}]
    name = misplaced_tax(settings, doc_type, applied)
    if name is not None:
        from fastapi import HTTPException

        key = "documents.err_tax_purchase_only" if doc_side(doc_type) == "sales" else "documents.err_tax_sales_only"
        raise HTTPException(status_code=422, detail=catalog_refusal(key, tax=name))


def refuse_unissuable_taxes(settings: dict, doc_type: str | None, doc: dict) -> None:
    """Refuse a document issued as ``doc_type`` with a tax for the other side
    (refuse_misplaced_tax). Every way a document is issued checks it: finalize, import and
    unvoid, and every posting of an issued document's entry."""
    refuse_misplaced_tax(settings, doc_type, doc, doc.get("line_items") or [])


def finalized_entry_day(doc: dict) -> str | None:
    """The date a document's issue entry posts on: its finalize, else its issue date."""
    return doc.get("finalized_at") or doc.get("issue_date")


async def _line_income_accounts(session, company_id, doc: dict, settings: dict) -> dict[str, str]:
    """The income account of each line selling an item that names one, its own or its
    category's (income_account_of), keyed by the line's index as a string. Lines without
    one, and asset lines, are not listed. Each account is checked again
    (require_income_account, naming the item), since it may have changed since it was saved."""
    lines = [li if isinstance(li, dict) and not li.get("asset_id") else {} for li in doc.get("line_items") or []]
    ids = {line_item_id(li) for li in lines} - {None}
    if not ids:
        return {}
    items = {row.entity_id: row.state or {} for row in (await session.execute(_select(Projection).where(
        Projection.company_id == company_id, Projection.entity_type == "item",
        Projection.entity_id.in_(sorted(ids))))).scalars().all()}
    accounts: dict[str, str] = {}
    for index, li in enumerate(lines):
        item = items.get(line_item_id(li))
        code = income_account_of(settings, item)
        if code:
            if code not in accounts.values():
                await require_income_account(session, company_id, code, item=item.get("name") or li.get("name") or code)
            accounts[str(index)] = code
    return accounts


def _income_lines(settings: dict, allocations: dict | None, incomes: dict[str, str], default: str,
                  revenue, deferred: str | None = None) -> list[dict]:
    """A sale's revenue credits: each line's share (``allocations``) on its income account
    (``incomes``, _revenue_line), and what the other lines leave on the sales revenue
    account ``default``. Every allocation without an account is named ``default``. With
    no income account of its own on any line the revenue is one ``default`` line. A line
    whose account is ``deferred`` posts for deferred revenue (celerp.services.recognition)."""
    own: dict[str, _Dec] = {}
    for index, share in (allocations or {}).items():
        code = share.setdefault("account", incomes.get(index, default))
        if index in incomes and code != default:
            own[code] = own.get(code, _Dec(0)) + to_decimal(share["base"])
    rest = to_decimal(revenue) - money_total(own.values())
    lines = [_line(default, R.SALES_REVENUE, credit=rest)] if rest else []
    return lines + [_line(code, R.DEFERRED_REVENUE, credit=amount) if code == deferred
                    else _revenue_line(settings, code, credit=amount) for code, amount in own.items()]


async def _gift_lines(session, company_id, doc: dict, settings: dict) -> set[int]:
    """The document lines (1-based) selling an item of a gift category (recognition.gift_categories)
    as the company classifies it at posting; asset lines are never gifts."""
    lines = [li if isinstance(li, dict) and not li.get("asset_id") else {} for li in doc.get("line_items") or []]
    gifts = recognition.gift_categories(settings)
    ids = {line_item_id(li) for li in lines} - {None}
    if not gifts or not ids:
        return set()
    categories = {eid: (state or {}).get("category") for eid, state in (await session.execute(
        _select(Projection.entity_id, Projection.state).where(
            Projection.company_id == company_id, Projection.entity_type == "item",
            Projection.entity_id.in_(sorted(ids))))).all()}
    return {n for n, li in enumerate(lines, 1) if categories.get(line_item_id(li)) in gifts}


def _stamp_gifts(entries: list[dict], bases: list, gifted: list, currency: str,
                 amounts: list | None = None) -> tuple[list[dict], list]:
    """Each revenue line split by the document lines behind it (``bases``, line -> weight): the
    part its gift lines account for (``gifted``, the same shape, None for none) is stamped
    ``gift`` True on the line, where the books keep it from then on, and every other line or part
    ``gift`` False. Donor history reads gifts by that classification alone, so a later change of
    an item's category, the gift setting or a category's account never moves one already posted.
    The gift part is the gift lines' share of the line, or the amount ``amounts`` names for it
    where the caller reads it from what the books already hold (a credit note's running share
    of its invoice's gifts)."""
    out, out_bases = [], []
    for i, (entry, behind, gift) in enumerate(zip(entries, bases, gifted)):
        weight = money_total(to_decimal(w) for w in (gift or {}).values())
        whole = money_total(to_decimal(w) for w in behind.values()) if isinstance(behind, dict) else _Dec(0)
        if not weight or not whole:
            out.append({**entry, "gift": False})
            out_bases.append(behind)
            continue
        side = "credit" if entry.get("credit") else "debit"
        amount = to_decimal(entry[side])
        exact = amounts[i] if amounts is not None else None
        part, rest = ((min(exact, amount), amount - min(exact, amount)) if exact is not None else
                      allocate_pro_rata(amount, [min(weight, whole), max(whole - weight, _Dec(0))], currency))
        rest_behind = {n: left for n, w in behind.items() if (left := money_net(w, gift.get(n, 0))) > 0}
        for amount, line_bases, stamp in ((part, gift, True), (rest, rest_behind, False)):
            if amount:
                out.append({**entry, side: to_stored_float(amount), "gift": stamp})
                out_bases.append(line_bases or HEADER)
    return out, out_bases


async def _emit_schedules(session, *, company_id, user_id, cycle: str, records: list[dict]) -> None:
    """Write each deferred line's schedule (recognition.schedule_records), once per finalize."""
    for record in records:
        sid = recognition.schedule_id(record["doc_id"], record["line_id"])
        await emit_event(session, company_id=company_id, entity_id=sid, entity_type=recognition.SCHEDULE,
                         event_type="rev_schedule.created", data=record, actor_id=user_id, location_id=None,
                         source="doc.finalized", idempotency_key=f"{sid}:created:{cycle}", metadata_={})


@dataclass(frozen=True)
class Pending:
    """Where a cash-basis code's tax posts at issue: the side's pending tax ``role``, held for its
    ``code`` (cash_basis_key) and the account it is due on once paid, ``due`` (the code's own
    account; None: the side's tax role)."""
    role: AccountRole
    code: str | None
    due: str | None


def held_for(e: dict) -> tuple[str | None, str | None]:
    """On a line of a pending tax role, the code it holds cash-basis tax for and the account that
    tax is due on (due_tags); (None, None) on a line that names neither."""
    return e.get("tax_code"), e.get("tax_account")


def due_tags(held: tuple[str | None, str | None]) -> dict:
    """What a pending tax line holding tax for ``held`` (held_for) carries: ``tax_code`` and
    ``tax_account``, each only when set."""
    code, account = held
    return {**({"tax_code": code} if code else {}), **({"tax_account": account} if account else {})}


DOC_LINE = "doc_line"  # on a tax line taking back a document's tax: the document line (0-based) it is that line's


def takes_back_tax(doc_id: str, je_id: str) -> bool:
    """Whether ``je_id`` is an entry of ``doc_id`` that takes the document's tax back from the
    lines it was charged on (a return to the supplier, create_for_supplier_return) or puts that
    back (the bill going back to its order, reverse_return_charges), restores included. Its tax
    lines name the document line they take tax back from (DOC_LINE); one naming none stands for
    no one line, never for the document's own tax."""
    prefix = _doc_je_prefix(doc_id)
    return je_id.startswith(prefix) and je_id[len(prefix):].split(":")[0] in ("rtn", "rtn-bill")


def doc_line_tag(line: int | None) -> dict:
    """What a tax line taking back the tax of document line ``line`` carries (DOC_LINE); nothing
    for tax no one line stands behind."""
    return {DOC_LINE: line} if line is not None else {}


def _by_doc_line(behind: dict, line: dict, currency: str) -> list[tuple[dict, list[dict]]]:
    """``line``, one account's part of the input tax a supplier return takes back, over the document
    lines ``behind`` it (what each takes back, by line), each piece naming its line (doc_line_tag) so
    the tax return puts it in that line's box: as (the line behind it, [its piece]). The pieces add up
    to ``line``."""
    named = [(n, w) for n, w in behind.items() if w]
    if not named:
        return [(behind, [line])]
    parts = allocate_pro_rata(to_decimal(line["credit"]), [abs(w) for _, w in named], currency)
    return [({n: w}, [{**line, "credit": part, **doc_line_tag(n)}]) for (n, w), part in zip(named, parts) if part]


def _posts_to(tax: dict, target) -> bool:
    """Whether a charged ``tax`` posts where ``target`` says (_tax_by_target): a Pending for a
    cash-basis code, an account a code names for itself, or None for the side's tax role."""
    if isinstance(target, Pending):
        return bool(tax.get("cash_basis")) and cash_basis_key(tax) == (target.code, target.due)
    return not tax.get("cash_basis") and (tax.get("account") or None) == target


def _line_tax_basis(doc: dict, target):
    """Where a document's tax that posts to ``target`` (_posts_to) belongs: each line's share of
    it (bill_line_charges) by line number, or the document's own fund when no line carries any.
    The side's tax role (target None) takes each line's whole tax less what posts elsewhere, so
    tax the document states without itemising it stays on the lines (as _sale_tax_lines' rest)."""
    if target is None:
        elsewhere = bill_line_charges(doc, lambda t: not _posts_to(t, None))
        taxes = [tax - other for (_, _, tax), (_, _, other) in zip(bill_line_charges(doc), elsewhere)]
    else:
        taxes = [tax for _, _, tax in bill_line_charges(doc, lambda t: _posts_to(t, target))]
    basis = {n: tax for n, tax in enumerate(taxes, 1) if tax > 0}
    return basis or HEADER


def pending_line_tax(doc: dict, pending: AccountRole) -> dict[Pending, list[_Dec]]:
    """Per cash-basis target of a document (_tax_by_target on the ``pending`` role), the tax its
    codes charge on each line (bill_line_charges), in the document's currency."""
    return {target: [tax for _, _, tax in bill_line_charges(doc, lambda t, target=target: _posts_to(t, target))]
            for target in _tax_by_target(doc, pending) if isinstance(target, Pending)}


def due_tag(target, due: str) -> dict:
    """What a tax line for ``target`` carries: on a Pending, its code and the account its tax is
    due on (due_tags; the code's own account, else ``due``, the side's tax account)."""
    return due_tags((target.code, target.due or due)) if isinstance(target, Pending) else {}


def _tax_by_target(doc: dict, pending: AccountRole) -> dict[Pending | str, _Dec]:
    """The tax a document charges (charged) that does not post to the side's tax role, in the
    document's currency, by where it posts: a cash-basis code's tax on the ``pending`` role, held
    for its code and the account it is due on (Pending; due as the document is paid,
    cash_basis.settle), and a
    code naming its own account (a snapshot's ``account``, such as a perception credited to the
    authority's account) on that account. Every other tax posts to the side's tax role."""
    out: dict[Pending | str, _Dec] = {}
    for tax in (tax for taxes in doc_tax_lists(doc) for tax in tax_entries(taxes)):
        target = Pending(pending, *cash_basis_key(tax)) if tax.get("cash_basis") else tax.get("account") or None
        if charged(tax) and target:
            out[target] = money_total((out.get(target, _Dec(0)), to_decimal(tax.get("amount") or 0)))
    return {target: amount for target, amount in sorted(out.items(), key=lambda kv: str(kv[0])) if amount}


def cash_basis_charged(tax: dict) -> bool:
    """Whether ``tax`` is charged on a cash-basis code."""
    return charged(tax) and bool(tax.get("cash_basis"))


def has_cash_basis_tax(doc: dict) -> bool:
    """Whether a document charges tax on a cash-basis code."""
    return any(cash_basis_charged(tax) for taxes in doc_tax_lists(doc) for tax in tax_entries(taxes))


def tax_parts(doc: dict, pending: AccountRole, tax: _Dec) -> list[tuple[Pending | str | None, _Dec]]:
    """A document's charged tax ``tax`` (in its own currency) by where it posts: each target of
    _tax_by_target its codes' tax, and the side's tax role (target None) the rest."""
    own = _tax_by_target(doc, pending)
    rest = tax - money_total(own.values())
    return [*([(None, rest)] if rest else []), *own.items()]


@dataclass(frozen=True)
class TaxRole:
    """One tax role a document's entry books (tax_roles): its ``kind`` (charged, self_assessed,
    withheld), where a charged part posts (``target``, as tax_parts; None for the others), its
    ``amount`` in the document's currency, the snapshots behind it (``picks``) and the roles or
    accounts it moves (``books``)."""
    kind: str
    target: Pending | str | None
    amount: _Dec
    picks: Callable[[dict], bool]
    books: tuple[AccountRole | str, ...]


def tax_roles(doc: dict) -> list[TaxRole]:
    """Every tax role a document's entry books, each at its net over every line, the shipping and
    the document taxes, and only those that are not zero: each charged part (tax_parts: the side's
    tax role, a cash-basis code's pending role, an account a code names), on a supplier document
    the self-assessed tax (booked both ways, input and output), and the tax withheld on it
    (``withheld``). Posting books these and nothing else, and a document is admitted only when
    none is below zero (doc_money.negative_tax_role), so the two cannot disagree on which exist."""
    from celerp.services.cash_basis import side_roles

    currency = doc.get("currency")  # its places: a document with none is in two (currency_dp)
    pending, side = side_roles(doc)
    purchase = side == R.TAX_INPUT
    roles = [TaxRole("charged", target, amount, lambda t, target=target: charged(t) and _posts_to(t, target),
                     (target.role if isinstance(target, Pending) else target or side,))
             for target, amount in tax_parts(doc, pending, round_money(to_decimal(doc.get("tax") or 0), currency))]
    if (books := self_assessed_books(purchase)) and (assessed := _tax_by_line(doc, self_assessed)[1]):
        roles.append(TaxRole("self_assessed", None, assessed, self_assessed, books))
    if withheld := round_money(to_decimal(doc.get("withheld") or 0), currency):
        roles.append(TaxRole("withheld", None, withheld, withheld_on_document,
                             (R.TAX_WITHHELD_PAYABLE if purchase else R.TAX_WITHHELD_CREDIT,)))
    return roles


def self_assessed_books(purchase: bool) -> tuple[AccountRole, ...]:
    """The roles a self-assessed tax books on a document of a side: both ways (input and output)
    on a supplier document, none on a sale. The one place this is decided (tax_roles, the return)."""
    return (R.TAX_INPUT, R.TAX_OUTPUT) if purchase else ()


def books_entry(doc: dict) -> bool:
    """Whether an issued document's entry books anything: a total above zero, or any tax role
    (tax_roles), which books at its net whatever the total is (a self-assessed or withheld tax
    never enters it). The one place an entry decides this; a document with neither posts nothing."""
    return round_money(to_decimal(doc.get("total") or 0), doc.get("currency")) > 0 or bool(tax_roles(doc))


def role_amount(doc: dict, kind: str) -> _Dec:
    """What a document's entry books on the tax roles of ``kind`` (tax_roles), in its currency."""
    return money_total(role.amount for role in tax_roles(doc) if role.kind == kind)


def role_codes(doc: dict, role: TaxRole) -> list[str]:
    """The codes behind a tax role of a document (tax_roles), by the name the document shows
    them, each once."""
    return sorted({str(tax.get("code") or tax.get("label")) for taxes in doc_tax_lists(doc) for tax in tax_entries(taxes)
                   if role.picks(tax) and (tax.get("code") or tax.get("label"))})


def tax_in_base(doc: dict, pending: AccountRole, base_currency: str) -> list[tuple[Pending | str | None, _Dec]]:
    """A document's tax by where it posts (tax_parts) in the books' currency: the document's tax
    converted once and split over its parts (split_to_base), so the parts add up to the converted
    tax at any rate, and a cash-basis code is released by exactly the figure its issue booked."""
    parts = tax_parts(doc, pending, round_money(to_decimal(doc.get("tax", 0) or 0), doc.get("currency", "USD")))
    return list(zip([target for target, _ in parts],
                    split_to_base([a for _, a in parts], require_doc_rate(doc, base_currency), base_currency)))


def _sale_tax_lines(doc: dict, acc: dict, base_currency: str) -> list[tuple[dict, object]]:
    """Where a sale's tax is credited, as (credit line, its target), at tax_in_base: the pending
    output tax role for each cash-basis code, each account its codes name, and the output tax
    role's account (target None) the rest. ``acc`` holds the pending role when has_cash_basis_tax."""
    return [({**_tax_line(acc, *((target.role, acc[target.role]) if isinstance(target, Pending) else
                                (R.TAX_OUTPUT, target or acc[R.TAX_OUTPUT])), credit=to_stored_float(a)),
              **due_tag(target, acc[R.TAX_OUTPUT])}, target)
            for target, a in tax_in_base(doc, R.TAX_OUTPUT_PENDING, base_currency)]


def _clearing_bases(doc: dict, allocations: dict | None, clearing: list[dict]) -> list[dict]:
    """The document line behind each asset clearing line (_asset_split), by its asset."""
    lines = doc.get("line_items") or []
    return [{n: allocations[str(n - 1)]["base"] for n, li in enumerate(lines, 1)
             if isinstance(li, dict) and li.get("asset_id") == e["asset_id"]} for e in clearing]


def _document_fund_legs(settings: dict, doc: dict, entries: list[dict], bases: list, base_currency: str) -> list[dict]:
    """``entries`` carried by the funds of the document lines behind them (fund_legs), where
    the company has funds turned on; otherwise as they are."""
    if not funds_enabled(settings):
        return entries
    return fund_legs(entries, bases, *leg_funds(doc), base_currency)


async def create_for_doc_finalized(session, *, company_id, user_id, doc_id: str, doc: dict, base_currency: str = "USD", span_lots: bool = False) -> None:
    settings = await current_settings(session, company_id)
    refuse_unissuable_taxes(settings, "invoice", doc)
    periods = await recognition.deferred_lines(session, company_id, doc, settings)
    incomes = await _line_income_accounts(session, company_id, doc, settings)
    total, tax, revenue = _sale_totals(doc, base_currency)
    cycle_suffix, je_type_key = _finalize_cycle(doc, "invoice")
    # Recognize COGS with revenue: cost of the goods sold posts on the same JE, dated
    # the invoice date, so the P&L matches even when the invoice is never fulfilled.
    # span_lots is set only by the live finalize route, where a line exceeding its
    # bound lot recognizes at the sibling lots that will actually be drawn.
    cogs_result = await compute_doc_cogs(session, company_id, doc, span_lots=span_lots, doc_id=doc_id)
    cogs = cogs_result.total
    kept = _ledger_withheld(doc, base_currency)
    roles = [R.RECEIVABLE, R.SALES_REVENUE]
    if tax:
        roles.append(R.TAX_OUTPUT)
    if tax and has_cash_basis_tax(doc):
        roles.append(R.TAX_OUTPUT_PENDING)
    if kept:
        roles.append(R.TAX_WITHHELD_CREDIT)
    if cogs > 0:
        roles.append(R.COGS)
    if periods:
        roles.append(R.DEFERRED_REVENUE)
    acc = await resolve_many(session, company_id, roles)
    allocations, clearing, revenue = await _asset_split(session, company_id, doc, base_currency, revenue, debit=False)
    revenue_accounts = {index: incomes.get(index, acc[R.SALES_REVENUE]) for index in periods}
    incomes = {**incomes, **{index: acc[R.DEFERRED_REVENUE] for index in periods}}
    gifts = await _gift_lines(session, company_id, doc, settings) - {int(i) + 1 for i in periods}
    for index, share in (allocations or {}).items():
        if int(index) + 1 in gifts:
            share["gift"] = True
    income = _income_lines(settings, allocations, incomes, acc[R.SALES_REVENUE], revenue,
                           deferred=acc.get(R.DEFERRED_REVENUE))
    behind = [{int(i) + 1: share["base"] for i, share in allocations.items() if share["account"] == e["account"]}
              if allocations else HEADER for e in income]
    income, behind = _stamp_gifts(income, behind, [{n: w for n, w in b.items() if n in gifts}
                                                   if isinstance(b, dict) else None for b in behind], base_currency)
    entries = [_line(acc[R.RECEIVABLE], R.RECEIVABLE, debit=to_stored_float(to_decimal(total) - kept)),
               *clearing, *income]
    bases = [CONTROL, *_clearing_bases(doc, allocations, clearing), *behind]
    for line, target in _sale_tax_lines(doc, acc, base_currency) if tax else []:
        entries.append(line)
        bases.append(_line_tax_basis(doc, target))
    if kept:
        # The customer keeps the withheld tax back for the authority: a credit against the
        # company's own tax, not part of what the customer owes.
        entries.append(_line(acc[R.TAX_WITHHELD_CREDIT], R.TAX_WITHHELD_CREDIT, debit=to_stored_float(kept)))
        bases.append(_tax_by_line(doc, withheld_on_document)[0] or HEADER)
    if cogs > 0:
        cost = _cogs_lines(settings, {acc[R.COGS]: _Dec(1)}, cogs_result.by_account, await company_currency(session, company_id))
        entries += cost
        bases += [None] * len(cost)
    entries = _document_fund_legs(settings, doc, entries, bases, base_currency)
    await record_consignor_payables(session, company_id, user_id, cogs_result.payables)
    metadata_ = _recognition_metadata("doc.finalized", doc_id, cogs_result.allocations)
    if allocations:
        metadata_["line_allocations"] = allocations
    await _emit_auto_posted_je(
        session,
        company_id=company_id,
        user_id=user_id,
        je_id=f"je:auto:{doc_id}:{cycle_suffix}", record_id=doc_id,
        idem_create=je_idempotency_key(doc_id, je_type_key, "c"),
        idem_posted=je_idempotency_key(doc_id, je_type_key, "p"),
        memo=f"Auto JE for {doc_id} finalized",
        ts=finalized_entry_day(doc),
        entries=entries,
        metadata_=metadata_,
    )
    if periods:
        await _emit_schedules(session, company_id=company_id, user_id=user_id, cycle=cycle_suffix, records=recognition.schedule_records(
                                  doc_id, doc, periods=periods, allocations=allocations,
                                  revenue_accounts=revenue_accounts, deferred=acc[R.DEFERRED_REVENUE],
                                  funds=leg_funds(doc)[0] if funds_enabled(settings) else {},
                                  books_currency=base_currency, rate=require_doc_rate(doc, base_currency),
                                  source_je=f"je:auto:{doc_id}:{cycle_suffix}"))
    await doc_asset_lines.notify(session, company_id=company_id, user_id=user_id, doc_id=doc_id, doc=doc,
                                 change="finalize")


def _cell(account: str, fund: str | None) -> str:
    """The key of an (account, fund) cell of a sale's revenue: the account alone for no fund."""
    return dump_json([account, fund]) if fund else account


async def _revenue_sold_on(session, company_id, doc_id: str, settings: dict
                           ) -> tuple[list[tuple[str, _Dec]], dict[str, _Dec], dict[str, tuple[str, str | None]]]:
    """Each (account, fund) cell (_cell; the fund only where funds are on) a document's live
    finalize entry moved revenue on, with its net credit (below zero on a discount account the
    sale was debited to), in key order, the part of that net its lines stamped as gifts
    (_stamp_gifts) by cell, and each cell's account and fund. A line names its revenue by its
    role, or one that carries no role (an imported document's own lines) by its account being
    a revenue account in the chart (_revenue_line). Empty when it moved none."""
    lines = [e for suffix, row in (await _doc_recognition_jes(session, company_id, doc_id)).items()
             if _finalize_root(doc_id, f"je:auto:{doc_id}:{suffix}") is not None
             and (row.state or {}).get("status") == "posted"
             for e in (row.state or {}).get("entries") or []]
    roleless = {e["account"] for e in lines if not e.get("account_roles")}
    chart = (await lock_accounts(session, company_id, roleless) if roleless else None) or {}
    net: dict[str, _Dec] = {}
    gift: dict[str, _Dec] = {}
    cells: dict[str, tuple[str, str | None]] = {}
    funds_on = funds_enabled(settings)
    for e in lines:
        typed = not e.get("account_roles") and chart.get(e["account"], {}).get("account_type") in ROLE_TYPES[R.SALES_REVENUE]
        if typed or line_has_role(settings, e, R.SALES_REVENUE):
            fund = (e.get("fund_id") or None) if funds_on else None
            code = _cell(e["account"], fund)
            cells[code] = (e["account"], fund)
            moved = money_net(e.get("credit"), e.get("debit"))
            net[code] = money_total((net.get(code, _Dec(0)), moved))
            if e.get("gift"):
                gift[code] = money_total((gift.get(code, _Dec(0)), moved))
    return (sorted((code, amount) for code, amount in net.items() if amount), gift,
            {code: cells[code] for code, amount in net.items() if amount})


async def credited_cells(session, company_id, note: dict, settings: dict) -> set[tuple[str, str | None]]:
    """The (account, fund) cells (fund None: no fund) a credit note's invoice booked revenue on,
    which the note's revenue takes back (_credit_note_lines lays it on its invoice's cells);
    empty for any other document."""
    original = note.get("original_doc_id") if note.get("doc_type") == "credit_note" else None
    return set((await _revenue_sold_on(session, company_id, original, settings))[2].values()) if original else set()


def _revenue_credit(sold_on: list[tuple[str, _Dec]], given: dict[str, _Dec], linked_before: dict[str, _Dec],
                    linked: dict[str, _Dec], unlinked, currency: str, funds: dict[str, str | None] | None = None,
                    funded: dict[str, _Dec] | None = None) -> dict[str, _Dec]:
    """One credit note's revenue per account (or revenue schedule) a sale moved revenue on:
    its ``linked`` parts (lines linked to the invoice line behind them) and its ``unlinked``
    part, after what the notes before took back on each (``given``, of which ``linked_before``
    was linked). One budget over money.booked_shares: the credited accounts hold every note's
    links so far first (Booked.pinned, each up to its net) and the rest of the running total by
    their net within the room left, so notes in any order or grouping land each account where
    one note of all of them would, never past its net while revenue is left, and a full credit
    returns every account to where it was. A discount account the sale was debited to takes its
    share the other way, read from the running net alone; a link to it joins the unlinked part.
    A sale whose revenue nets to nothing or less is spread over its credited accounts alone.

    Where funds are on, each account is one part per fund it was booked in (_cell; ``funds``
    gives each part's fund) and what every note so far took on lines with a fund chosen
    (``funded``, by fund) is named on that fund's parts like a link, split by their booked
    revenue (the running split of that total), so a chosen fund takes its own cells first
    and the rest spreads by booked proportion."""
    pins = {code: money_total((linked_before.get(code, _Dec(0)), linked.get(code, _Dec(0)))) for code, _ in sold_on}
    for fund, amount in sorted((funded or {}).items()):
        mine = [(code, net) for code, net in sold_on if (funds or {}).get(code) == fund and net > 0]
        if mine and amount:
            for (code, _), share in zip(mine, booked_shares([Booked(net, 1) for _, net in mine], amount, currency)):
                pins[code] = money_total((pins[code], share))
    shares = booked_shares([Booked(amount, 1, given.get(code, _Dec(0)), pinned=pins[code]) for code, amount in sold_on],
                           money_total((*linked.values(), unlinked)), currency)
    return {code: share for (code, _), share in zip(sold_on, shares) if share}


async def _live_finalize_metadata(session, company_id, doc_id: str) -> list[dict]:
    """The metadata a document's live finalize entries were posted with."""
    from celerp.models.ledger import LedgerEntry

    live = [f"je:auto:{doc_id}:{suffix}" for suffix, row in (await _doc_recognition_jes(session, company_id, doc_id)).items()
            if _finalize_root(doc_id, f"je:auto:{doc_id}:{suffix}") is not None
            and (row.state or {}).get("status") == "posted"]
    if not live:
        return []
    return [m or {} for m in (await session.execute(_select(LedgerEntry.metadata_).where(
        LedgerEntry.company_id == company_id, LedgerEntry.entity_id.in_(sorted(live)),
        LedgerEntry.event_type == "acc.journal_entry.created"))).scalars().all()]


async def _posted_line_shares(session, company_id, doc_id: str) -> dict[str, dict]:
    """line_id -> that line's share as a document's live finalize entry posted it (its
    ``account`` and ``base``), read from the entry's line allocations (never from the item's
    account today)."""
    return {share["line_id"]: share for metadata_ in await _live_finalize_metadata(session, company_id, doc_id)
            for share in (metadata_.get("line_allocations") or {}).values()
            if share.get("line_id") and share.get("account")}


# What a credit note's entry spread of the revenue it credited over its invoice's accounts, and
# what of it its lines linked to the invoice's lines named per account (the pins of the budget).
_REVENUE_SPREAD = "revenue_spread"
_REVENUE_LINKED = "revenue_linked"
_REVENUE_GIFT_LINKED = "revenue_gift_linked"  # of the linked part, what its lines linked to gift lines named
_REVENUE_FUNDED = "revenue_funded"  # what of it its lines with a fund chosen named per fund
_REVENUE_RECORD = (_REVENUE_SPREAD, _REVENUE_LINKED, _REVENUE_GIFT_LINKED, _REVENUE_FUNDED)


async def _revenue_credited(session, company_id, original: str, doc_id: str, settings: dict,
                            sold_codes: set[str], schedules: dict[str, dict],
                            weights: list[tuple[str, _Dec]],
                            currency: str) -> tuple[dict[str, _Dec], ...]:
    """What the other credit notes on invoice ``original`` standing now took back of its revenue,
    per account (or revenue schedule), of that what their linked lines named per account (the
    budget's pins, _revenue_credit), of its gifts per account, of the linked part what their lines
    linked to gift lines named per account (_REVENUE_GIFT_LINKED), and what their lines with a fund
    chosen named per fund (_REVENUE_FUNDED): one budget for linked lines,
    unlinked spreads and notes posted before notes recorded their spread. A note that recorded
    no linked parts (_REVENUE_LINKED) counts what it took back on each account as named there,
    its gifts as named on gift lines, so a later note never moves it. An account's revenue
    and gifts are what each note's standing entry moved on it (_revenue_sold_on); a schedule's
    is what the note's entry recorded for it (_REVENUE_SPREAD, its linked and unlinked parts
    together). A note that recorded none is read from its entry alone: the deferred revenue
    each schedule's credit took off it (its amendment naming the note) and, of revenue on a
    schedule's account the invoice sold nothing else on, each schedule's share by its posted
    base (money.booked_shares inside that account)."""
    notes = [note for note in await _notes_on(session, company_id, original, "credit_note") if note != doc_id]
    given: dict[str, _Dec] = {}
    linked_before: dict[str, _Dec] = {}
    gift_given: dict[str, _Dec] = {}
    gift_linked_before: dict[str, _Dec] = {}
    funded_before: dict[str, _Dec] = {}
    weight = dict(weights)
    funds_on = funds_enabled(settings)

    def add(into: dict, code: str, amount) -> None:
        into[code] = money_total((into.get(code, _Dec(0)), to_decimal(amount)))

    by_account: dict[str, list[str]] = {}
    for sid in sorted(schedules):
        fund = schedules[sid].get("fund_id") if funds_on else None
        by_account.setdefault(_cell(schedules[sid]["account"], fund), []).append(sid)
    for note in sorted(notes):
        metadata_ = await _live_finalize_metadata(session, company_id, note)
        if not metadata_:
            continue
        net, gift, _ = await _revenue_sold_on(session, company_id, note, settings)
        spread: dict[str, _Dec] = {}
        for m in metadata_:
            for code, share in (m.get(_REVENUE_SPREAD) or {}).items():
                add(spread, code, share)
        recorded = bool(spread) or any(_REVENUE_SPREAD in m for m in metadata_)
        pinned = any(_REVENUE_LINKED in m for m in metadata_)
        for m in metadata_:
            for code, share in (m.get(_REVENUE_LINKED) or {}).items():
                add(linked_before, code, share)
            for code, share in (m.get(_REVENUE_GIFT_LINKED) or {}).items():
                add(gift_linked_before, code, share)
            for fund, share in (m.get(_REVENUE_FUNDED) or {}).items():
                add(funded_before, fund, share)
        took: dict[str, _Dec] = {}
        deferred = {sid: money_total(to_decimal(c.get("amount")) for c in s.get("amendments") or ()
                                     if c.get("kind") == "credit" and c.get("note_id") == note)
                    for sid, s in schedules.items()}
        on_account = {code: -amount for code, amount in net}
        for code, amount in gift.items():
            add(gift_given, code, -amount)
            if not pinned:
                add(gift_linked_before, code, -amount)
        for account, sids in sorted(by_account.items()):
            if recorded:
                part = {sid: money_net(spread.get(sid), deferred[sid]) for sid in sids}
            elif account in sold_codes or not on_account.get(account):
                part = {}
            else:
                part = dict(zip(sids, booked_shares([Booked(weight[sid], 1, given.get(sid, _Dec(0))) for sid in sids],
                                                    on_account[account], currency)))
            for sid in sids:
                add(took, sid, money_total((part.get(sid, _Dec(0)), deferred[sid])))
            if account in on_account:
                on_account[account] = money_net(on_account[account], money_total(part.values()))
        for code, amount in on_account.items():
            if code in sold_codes:
                add(took, code, amount)
        for code, amount in took.items():
            add(given, code, amount)
            if not pinned:
                add(linked_before, code, amount)
    return given, linked_before, gift_given, gift_linked_before, funded_before


async def _note_with_posted_funds(session, company_id, doc: dict) -> dict:
    """A credit or debit note whose lines linked to its original document's lines carry the
    funds those lines posted with (peer_lines.posted_line_funds, rule V)."""
    original = str(doc.get("original_doc_id") or "")
    if not original or not any(isinstance(li, dict) and li.get("source_line_id") for li in doc.get("line_items") or []):
        return doc
    row = await session.get(Projection, {"company_id": company_id, "entity_id": original})
    return {**doc, "line_items": posted_line_funds(doc.get("line_items"), (row.state or {}) if row is not None else {})}


async def _credit_note_lines(session, company_id, doc: dict, base_currency: str, *, day: date | None = None,
                             releasing: bool = False, settles: bool = False, doc_id: str = "") -> tuple[list[dict], dict | None, dict, dict] | None:
    """A credit note's issue lines (Dr revenue and output tax, Cr receivable, each on the
    account its invoice recognized it on), or with *releasing* the same lines the other
    way round, with its line allocations (_asset_split). Revenue goes back
    on the accounts the invoice sold on, in the proportions it credited them (an imported
    invoice can split its sale over several), except a line linked to an invoice line
    (source_line_id): its share goes back on the revenue account that invoice line was
    credited on (_posted_line_shares), and its allocation names it. A note crediting no invoice
    takes each line back on the account an invoice line of its item credits (_income_lines),
    and every allocation names its account. A line crediting an asset's
    sale goes on sale clearing (_asset_split). Where funds are on, each line is carried by
    the funds of the note lines behind it, a linked line in the fund its invoice line posted
    with (_note_with_posted_funds). None when it carries no amount.

    An invoice line recognized over its service period (a revenue schedule), while the
    invoice's live entry posted it, takes its linked lines and its pro rata share of the
    unlinked ones like an account of its own: the note dated ``day`` takes that share off
    deferred revenue as far as the schedule still plans it (recognition.credited_segments)
    and off the line's revenue account for the rest, and the third value holds each such
    schedule's new segments and credit for the caller to record. A release runs only once
    the invoice is void, when no schedule takes part.

    The note's revenue, linked and unlinked, takes from one budget with what the invoice's other
    notes standing now took back (_revenue_credited, _revenue_credit): a linked line stays on its
    account while that account has revenue left, and notes in any order or parts return each
    account and its gifts exactly what the invoice posted. The fourth value is what its entry
    records: its whole credit per account (_REVENUE_SPREAD) and its linked part per account
    (_REVENUE_LINKED). A release spreads afresh. A note that ``settles`` its invoice as it
    posts takes the last cent of a foreign balance too (_settling_note_rest)."""
    if not books_entry(doc):
        return None
    total, tax, revenue = _sale_totals(doc, base_currency)
    allocations, clearing, revenue = await _asset_split(session, company_id, doc, base_currency, revenue,
                                                        debit=not releasing)
    settings = await current_settings(session, company_id)
    original = str(doc.get("original_doc_id") or "")
    if original:
        # The invoice's row holds its revenue budget: a note on it posted alongside waits here,
        # and its take is read once it commits.
        await lock_projections(session, company_id, [original])
    ar = await party_origin(session, company_id, original, R.RECEIVABLE, settings) if original else None
    sold_on, gift_on, cells = await _revenue_sold_on(session, company_id, original, settings) if original else ([], {}, {})
    carried = await _note_with_posted_funds(session, company_id, doc)
    funds_on = funds_enabled(settings)
    line_funds = leg_funds(carried)[0] if funds_on else {}
    roles = [r for r, have in ((R.RECEIVABLE, ar), (R.SALES_REVENUE, sold_on)) if not have]
    withheld = _ledger_withheld(doc, base_currency)
    acc = await resolve_many(session, company_id, [*roles, *([R.TAX_OUTPUT] if tax else []),
                                                   *([R.TAX_OUTPUT_PENDING] if tax and has_cash_basis_tax(doc) else []),
                                                   *([R.TAX_WITHHELD_CREDIT] if withheld else [])])

    def side(amount: float, debit: bool) -> dict:
        debit = (debit != releasing) != (amount < 0)
        amount = abs(amount)
        return {"debit": amount if debit else 0.0, "credit": 0.0 if debit else amount}

    posted = await _posted_line_shares(session, company_id, original) if original else {}
    schedules = {sid: s for sid, s in (await recognition.doc_schedules(session, company_id, original, lock=True)).items()
                 if s.get("line_id") in posted} if posted and not releasing else {}
    by_line = {s["line_id"]: sid for sid, s in schedules.items()}
    weights = [(sid, to_decimal(posted[s["line_id"]]["base"])) for sid, s in sorted(schedules.items())]
    part_fund = {**{code: fund for code, (_, fund) in cells.items()},
                 **{sid: s.get("fund_id") if funds_on else None for sid, s in schedules.items()}}
    linked: dict[str, _Dec] = {}
    linked_gift: dict[str, _Dec] = {}
    on_code: dict[int, str] = {}
    gift_linked: set[int] = set()
    for index, share in (allocations or {}).items():
        line = doc["line_items"][int(index)]
        source = line.get("source_line_id") if isinstance(line, dict) and not line.get("asset_id") else None
        account = (posted.get(source) or {}).get("account")
        # A linked line names the cell of its invoice line: its account, in the fund it posted with.
        code = by_line.get(source) or (_cell(account, line_funds.get(int(index) + 1)) if account else None)
        if code in cells or code in schedules:
            share["account"] = schedules[code]["account"] if code in schedules else cells[code][0]
            linked[code] = money_total((linked.get(code, _Dec(0)), share["base"]))
            on_code[int(index) + 1] = code
            if (posted.get(source) or {}).get("gift"):
                gift_linked.add(int(index) + 1)
                linked_gift[code] = money_total((linked_gift.get(code, _Dec(0)), share["base"]))
    # The document lines behind each revenue line: a linked line on its own account, every
    # other line (not an asset's) on each account in the proportion that account takes of them.
    spread = {int(i) + 1: to_decimal(share["base"]) for i, share in (allocations or {}).items()
              if int(i) + 1 not in on_code and not doc["line_items"][int(i)].get("asset_id")}
    # What of the unlinked lines a fund chosen on them names, per fund (_revenue_credit).
    funded: dict[str, _Dec] = {}
    for n, base in spread.items():
        if line_funds.get(n):
            funded[line_funds[n]] = money_total((funded.get(line_funds[n], _Dec(0)), base))
    credits: dict[str, tuple[list[dict], dict]] = {}
    record: dict[str, dict[str, str]] = {}
    if sold_on or weights:
        rest = to_decimal(revenue) - money_total(linked.values())
        given, linked_before, gift_given, gift_linked_before, funded_before = (
            ({}, {}, {}, {}, {}) if releasing else await _revenue_credited(
            session, company_id, original, doc_id, settings, set(cells), schedules, weights, base_currency))
        funded_all = {fund: money_total((funded_before.get(fund, _Dec(0)), funded.get(fund, _Dec(0))))
                      for fund in {*funded_before, *funded}}
        shares = _revenue_credit([*sold_on, *weights], given, linked_before, linked, rest, base_currency,
                                 part_fund, funded_all)
        record = {_REVENUE_SPREAD: {code: str(share) for code, share in shares.items()},
                  _REVENUE_LINKED: {code: str(amount) for code, amount in linked.items() if amount},
                  **({_REVENUE_GIFT_LINKED: {code: str(amount) for code, amount in linked_gift.items()}}
                     if linked_gift else {}),
                  **({_REVENUE_FUNDED: {fund: str(amount) for fund, amount in funded.items()}} if funded else {})}
        # Each account keeps the linked lines on it as far as its share holds them (all of them
        # unless its revenue ran out); the rest of every share comes from the unlinked lines and
        # what the linked lines left over, in proportion.
        kept = {code: min(amount, max(shares.get(code, _Dec(0)), _Dec(0))) for code, amount in linked.items()}

        def weighed(weights: dict[int, _Dec], amount: _Dec) -> dict[int, _Dec]:
            """``amount`` over the document lines ``weights`` names, in their proportion: a first
            split of what this note moves on an account, never a take from what those lines gave
            before. An amount the other way (the share of an account the sale debited, a discount)
            splits as its opposite does, negated, so it is not read as a take back past nothing."""
            sign = -1 if amount < 0 else 1
            return dict(zip(weights, (sign * share for share in booked_shares(
                [Booked(w, 1) for w in weights.values()], abs(amount), base_currency))))

        def added(*parts: dict[int, _Dec]) -> dict[int, _Dec]:
            """The document lines' weights of ``parts`` added up per line: a linked line whose
            account kept part of it and spread the rest is behind both parts."""
            return {n: money_total(part.get(n, _Dec(0)) for part in parts) for part in parts for n in part}

        lines_of = {code: {n: to_decimal(allocations[str(n - 1)]["base"]) for n, c in on_code.items() if c == code}
                    for code in linked}
        pool = {**spread}
        for code, amount in linked.items():
            if amount != kept[code]:
                pool.update(weighed(lines_of[code], amount - kept[code]))
        pool_total = money_total(shares.values()) - money_total(kept.values())
        entries, bases, gifted, exact = [], [], [], []
        ledger = await recognition.run_ledger(session, company_id) if schedules else None
        sold_net = dict(sold_on)
        for code, share in shares.items():
            mine = kept.get(code, _Dec(0))
            own = weighed(lines_of[code], mine) if mine else {}
            unlinked = share - mine
            spread_on = weighed(pool, unlinked) if pool and pool_total else {}
            behind = added(own, spread_on) or HEADER
            if code not in schedules:
                # What the invoice posted as gifts comes back as gifts: its gift and the rest of its
                # revenue on the cell are two parts of the cell's budget (booked_shares), each pinned
                # by what every note so far linked to its lines, so notes in any order or grouping
                # never take back more gifts than it booked and return them all with its revenue.
                gift, net_on = gift_on.get(code, _Dec(0)), sold_net.get(code, _Dec(0))
                own_gift = money_total(w for n, w in own.items() if n in gift_linked)
                spread_gift = _Dec(0)
                if gift > 0 and net_on > 0:
                    gift_pin = money_total((gift_linked_before.get(code, _Dec(0)), linked_gift.get(code, _Dec(0))))
                    gift_had = gift_given.get(code, _Dec(0))
                    gift_share = booked_shares([
                        Booked(gift, 1, gift_had, pinned=gift_pin),
                        Booked(net_on - gift, 1, money_net(given.get(code, _Dec(0)), gift_had),
                               pinned=money_net(money_total((linked_before.get(code, _Dec(0)), linked.get(code, _Dec(0)))),
                                                gift_pin))], share, base_currency)[0]
                    spread_gift = max(money_net(gift_share, own_gift), _Dec(0))
                    own_gift = min(own_gift, max(gift_share, _Dec(0)))
                entries.append({**_revenue_line(settings, cells[code][0], **side(to_stored_float(share), True)),
                                "fund_id": part_fund[code]})
                bases.append(behind)
                own_gifted = {n: w for n, w in own.items() if n in gift_linked}
                others = ({n: left for n, w in behind.items() if (left := money_net(w, own_gifted.get(n, _Dec(0)))) > 0}
                          if behind is not HEADER else {})
                gifted.append(added(own_gifted, weighed(others, spread_gift) if spread_gift and others else {}))
                exact.append(own_gift + spread_gift)
                continue
            schedule = schedules[code]
            deferred, segments = recognition.credited_segments(code, schedule, ledger, share, day)
            credits[code] = (segments, to_stored_float(deferred))
            for line, part in ((_line(schedule["deferred_account"], R.DEFERRED_REVENUE, **side(to_stored_float(deferred), True)),
                                deferred),
                               (_revenue_line(settings, schedule["account"], **side(to_stored_float(share - deferred), True)),
                                share - deferred)):
                if part:
                    entries.append({**line, "fund_id": part_fund[code]})
                    bases.append(weighed(behind, part) if behind is not HEADER else HEADER)
                    gifted.append(None)
                    exact.append(None)
        entries, bases = _stamp_gifts(entries, bases, gifted, base_currency, exact)
        # Each revenue line is carried by the fund of the cell it takes back, not by the lines behind it.
        bases = [Funded(e.pop("fund_id"), b if isinstance(b, dict) else {}) for e, b in zip(entries, bases)]
    elif revenue or not clearing:
        incomes = await _line_income_accounts(session, company_id, doc, settings)
        gifts = await _gift_lines(session, company_id, doc, settings)
        entries = [{**e, **side(e["credit"], True)}
                   for e in _income_lines(settings, allocations, incomes, acc[R.SALES_REVENUE], revenue)]
        bases = [{n: base for n, base in spread.items() if allocations[str(n - 1)]["account"] == e["account"]} or HEADER
                 for e in entries]
        entries, bases = _stamp_gifts(entries, bases, [{n: w for n, w in b.items() if n in gifts}
                                                       if isinstance(b, dict) else None for b in bases], base_currency)
    else:
        entries, bases = [], []
    entries += clearing
    bases += _clearing_bases(doc, allocations, clearing)
    if tax:
        # Output tax goes back off the accounts the invoice holds it on; a release, off those the
        # note's own entry took it to. A cash-basis code's tax and a code's own account go back
        # where they post (_sale_tax_lines).
        held = (entry_lines(await _doc_auto_jes(session, company_id, doc_id, posted=True)) if releasing and doc_id
                else await held_legs(session, company_id, original, "credit_note", doc_id) if original else [])
        for line, target in _sale_tax_lines(doc, acc, base_currency):
            if target in (None, acc[R.TAX_OUTPUT]):
                lines = [_origin_line(settings, on, R.TAX_OUTPUT, **side(to_stored_float(part), True))
                         for on, part in split_on_weights(await booked_role_weights(
                             session, company_id, held, R.TAX_OUTPUT, credit=not releasing), line["credit"], base_currency)]
            else:
                lines = [{**line, **side(line["credit"], True)}]
            entries += lines
            bases += [_line_tax_basis(doc, target)] * len(lines)
    if withheld:
        entries.append(_line(acc[R.TAX_WITHHELD_CREDIT], R.TAX_WITHHELD_CREDIT,
                             **side(to_stored_float(withheld), False)))
        bases.append(_tax_by_line(doc, withheld_on_document)[0] or HEADER)
    owed = to_decimal(total) - withheld
    rest = await _settling_note_rest(session, company_id, original, doc_id, doc, owed, base_currency) if ar and settles else 0
    owed = to_stored_float(money_total((owed, rest)))
    receivable = _origin_line(settings, ar, R.RECEIVABLE, **side(owed, False)) if ar \
        else _line(acc[R.RECEIVABLE], R.RECEIVABLE, **side(owed, False))
    if rest:
        *_, fx = await _with_fx_difference(session, company_id, [*entries, receivable])
        entries.append(fx)
        bases.append(HEADER)
    entries.append(receivable)
    entries = _document_fund_legs(settings, carried, entries, [*bases, CONTROL], base_currency)
    return entries, allocations, credits, record



async def _record_schedule_credits(session, company_id, user_id, doc_id: str, credits: Mapping, on: date,
                                   generation: str, source: str) -> None:
    """Record on each schedule the credit the note's entry ``generation`` took off it
    (``credits`` of _credit_note_lines), once per entry."""
    for sid, (segments, amount) in sorted(credits.items()):
        entry = recognition.amendment("credit", on.isoformat(), None, user_id, note_id=doc_id, amount=amount)
        await recognition.record_amendment(session, company_id, user_id, sid, segments, entry,
                                           key=f"{sid}:credit:{doc_id}:{generation}", source=source)


async def withdraw_schedule_credits(session, company_id, user_id, doc_id: str, je_id: str, source: str) -> None:
    """A credit note's entry just voided gives back what it took off its invoice's revenue
    schedules (recognition.withdraw_credits). Every door that voids an automatic entry of a
    document calls this; any other entry is left alone."""
    if _recognition_root(je_id[len(_doc_je_prefix(doc_id)):]) is None:
        return
    row = await session.get(Projection, {"company_id": company_id, "entity_id": doc_id})
    state = (row.state or {}) if row else {}
    if state.get("doc_type") == "credit_note" and state.get("original_doc_id"):
        await recognition.withdraw_credits(session, company_id, user_id, doc_id, str(state["original_doc_id"]),
                                           source=source)


async def create_for_credit_note_finalized(session, *, company_id, user_id, doc_id: str, doc: dict,
                                           base_currency: str = "USD", ts: str | None = None,
                                           memo: str | None = None, settles: bool = False) -> None:
    """Post a credit note issued against an invoice: Dr the revenue the invoice recognized
    the credited lines on and Dr the output tax credited, Cr the receivable on the account
    the invoice recognized it on (party_origin). Cost of goods is not touched here: goods
    still held for the invoice are released by the invoice's own reconcile
    (credited_quantities), and goods that come back are booked by the return. Dated when
    the credit note was issued unless ``ts`` says otherwise, with ``memo`` replacing the
    standard one."""
    refuse_unissuable_taxes(await current_settings(session, company_id), "credit_note", doc)
    day = ts or finalized_entry_day(doc)
    on = date.fromisoformat(str(day)[:10]) if day else await company_today(session, company_id)
    built = await _credit_note_lines(session, company_id, doc, base_currency, day=on, settles=settles, doc_id=doc_id)
    if built:
        entries, allocations, credits, record = built
        cycle_suffix, je_type_key = _finalize_cycle(doc, "credit_note")
        metadata_ = {"trigger": "doc.finalized", "doc_id": doc_id}
        if allocations:
            metadata_["line_allocations"] = allocations
        metadata_.update(record)
        await _emit_auto_posted_je(
            session,
            company_id=company_id,
            user_id=user_id,
            je_id=f"je:auto:{doc_id}:{cycle_suffix}", record_id=doc_id,
            idem_create=je_idempotency_key(doc_id, je_type_key, "c"),
            idem_posted=je_idempotency_key(doc_id, je_type_key, "p"),
            memo=memo or f"Auto JE for credit note {doc_id} finalized",
            ts=day,
            entries=entries,
            metadata_=metadata_,
        )
        await _record_schedule_credits(session, company_id, user_id, doc_id, credits, on, cycle_suffix, "doc.finalized")
    await doc_asset_lines.notify(session, company_id=company_id, user_id=user_id, doc_id=doc_id, doc=doc,
                                 change="credit")


async def create_for_debit_note_finalized(session, *, company_id, user_id, doc_id: str, doc: dict,
                                          base_currency: str = "USD") -> None:
    """Post a supplier credit note issued in Celerp: what a bill with the same lines books,
    the other way round (Dr accounts payable, Cr each line's expense account and the input
    tax), with the payable on the account its bill recognized it on, each line in the fund of
    the bill line it credits (_note_with_posted_funds). A note a return raised posts nothing
    here: the return's own entries already took it off the payable."""
    settings = await current_settings(session, company_id)
    refuse_unissuable_taxes(settings, "debit_note", doc)
    built = await _bill_entries(session, company_id, doc_id, doc, base_currency)
    if built is None:
        return
    original = str(doc.get("original_doc_id") or "")
    ap = await party_origin(session, company_id, original, R.PAYABLE, settings) if original else None
    held = await held_legs(session, company_id, original, "debit_note", doc_id) if original else []
    entries, bases = [], []
    for e, basis in zip(built[0], _bill_bases(doc, built), strict=True):
        back = swapped(e)
        code, roles, _ = _net_key(settings, e)
        if ap and str(R.PAYABLE) in roles:
            parts = [_origin_line(settings, ap, R.PAYABLE, debit=back["debit"])]
        elif held and len(roles) == 1 and code == await resolve(session, company_id, roles[0]):
            # A line booked for a role (tax, expense, an asset) goes back off the accounts the
            # bill holds that role on, never where the role maps to now: a line the bill credited
            # (withheld tax payable, self-assessed output tax) off the accounts it credited. A
            # pending tax line keeps the code it holds tax for (due_tags), as the bill's does.
            role = AccountRole(roles[0])
            credited = bool(to_decimal(back["debit"]))
            side = "debit" if credited else "credit"
            parts = [{**_origin_line(settings, code, role, **{side: to_stored_float(part)}), **due_tags(held_for(e))}
                     for code, part in split_on_weights(
                         await booked_role_weights(session, company_id, held, role, credit=credited),
                         back[side], base_currency)]
        else:
            parts = [back]
        entries += parts
        bases += [basis] * len(parts)
    entries = _document_fund_legs(settings, await _note_with_posted_funds(session, company_id, doc), entries,
                                  bases, base_currency)
    cycle_suffix, je_type_key = _finalize_cycle(doc, "debit_note")
    await _emit_auto_posted_je(
        session,
        company_id=company_id,
        user_id=user_id,
        je_id=f"je:auto:{doc_id}:{cycle_suffix}", record_id=doc_id,
        idem_create=je_idempotency_key(doc_id, je_type_key, "c"),
        idem_posted=je_idempotency_key(doc_id, je_type_key, "p"),
        memo=f"Auto JE for supplier credit note {doc_id} finalized",
        ts=finalized_entry_day(doc),
        entries=entries,
        metadata_={"trigger": "doc.finalized", "doc_id": doc_id},
    )


def _open_share_taxes(doc: dict, amount: _Dec, owed: _Dec, currency: str) -> dict:
    """``doc`` with every tax it charges (doc_tax_holders) cut to the share of it ``amount`` of
    ``owed`` holds (booked_shares), so each code's tax goes back where it posts in that share."""
    def cut(tax):
        if not isinstance(tax, dict) or not tax.get("amount"):
            return tax
        whole = to_decimal(tax["amount"])
        part = booked_shares([Booked(abs(whole), owed)], [amount], currency)[0]
        return {**tax, "amount": to_stored_float(part if whole > 0 else -part)}
    out = {**doc, "line_items": list(doc.get("line_items") or [])}
    for holder, taxes in doc_tax_holders(doc):
        if not isinstance(taxes, list):
            continue
        if isinstance(holder, int):
            out["line_items"][holder] = {**out["line_items"][holder], "taxes": [cut(t) for t in taxes]}
        else:
            out[holder] = [cut(t) for t in taxes]
    return out


async def release_credit_note_open(session, *, company_id, user_id, doc_id: str, doc: dict, amount,
                                   base_currency: str = "USD") -> None:
    """Take back the part of a credit note's issue entry its open balance holds, once its
    invoice is void: the sale it reversed no longer stands, so the credit nobody used is
    released (Dr receivable, Cr revenue, output tax and withheld tax, in the issue entry's
    proportions, each code's tax in its own share: _open_share_taxes) and only what it already
    paid out stays booked, with the cash-basis tax that part holds (moved where it is due as it was
    paid out, or left pending as an import found it). ``amount`` is part of what the note owes
    (its total less the tax withheld on it). Posts nothing when nothing is open."""
    currency = doc.get("currency", "USD")
    total = to_decimal(round_money(doc.get("total", 0), currency))
    owed = total - to_decimal(round_money(doc.get("withheld") or 0, currency))
    amount = to_decimal(round_money(amount or 0, currency))
    if amount <= 0 or owed <= 0:
        return
    part, tax = booked_shares([Booked(total, owed), Booked(to_decimal(round_money(doc.get("tax") or 0, currency)), owed)],
                              [amount, amount], currency)
    share = {**_open_share_taxes(doc, amount, owed, currency), "total": to_stored_float(part), "tax": to_stored_float(tax),
             "withheld": to_stored_float(part - amount)}
    built = await _credit_note_lines(session, company_id, share, base_currency, releasing=True, doc_id=doc_id)
    if not built:
        return
    entries = built[0]
    # It takes back part of the issue entry, so it posts on that entry's day while it is open.
    issued_on = finalized_entry_day(doc)
    await _emit_auto_posted_je(
        session, company_id=company_id, user_id=user_id, je_id=f"je:auto:{doc_id}:release", record_id=doc_id,
        idem_create=je_idempotency_key(doc_id, "credit_note.release", "c"),
        idem_posted=je_idempotency_key(doc_id, "credit_note.release", "p"),
        memo=f"Credit left open on {doc_id} released: its invoice is void",
        ts=await correction_day(session, company_id, issued_on) or issued_on,
        entries=entries,
        metadata_={"trigger": "doc.voided", "doc_id": doc_id},
    )


async def _restate_receivable(session, *, company_id, user_id, doc_id: str, settings: dict, ar: str, gap,
                              je_id: str, op: str, memo: str, ts, metadata_: dict, follows: str) -> None:
    """Move the receivable back by ``gap`` (what the entry ``follows`` took off it less what
    it should have) against exchange gain or loss, split by fund as that entry split its
    receivable. Posts nothing when ``gap`` is 0."""
    if not gap:
        return
    entries = [_origin_line(settings, ar, R.RECEIVABLE, debit=max(gap, _Dec(0)),
                            credit=max(-gap, _Dec(0)))]
    entries = await _with_fx_difference(session, company_id, entries)
    await _emit_auto_posted_je(
        session, company_id=company_id, user_id=user_id, je_id=je_id, record_id=doc_id,
        idem_create=je_idempotency_key(doc_id, op, "c"), idem_posted=je_idempotency_key(doc_id, op, "p"),
        memo=memo, ts=ts, metadata_=metadata_,
        entries=await _split_as_posted(session, company_id, entries, follows, {ar}, await company_currency(
            session, company_id), sources=f"je:auto:{doc_id}:fin"),
    )


async def _credit_note_payment_receivable(session, company_id, doc_id: str, payment: dict, ar: str):
    """What a credit note's refund or application put back on the receivable for the credit
    note, as its posted entry shows (None when it has no posted entry), and that entry."""
    index = payment.get("index")
    if payment.get("method") == "refund":
        je_id = await posted_payment_entry_id(session, company_id, doc_id, index)
    else:
        je_id = f"je:auto:{payment.get('target_doc_id')}:cnapply:{doc_id}:{index}"
    row = await session.get(Projection, {"company_id": company_id, "entity_id": je_id}) if je_id else None
    if row is None or (row.state or {}).get("status") != "posted":
        return None, je_id
    lines = [e for e in (row.state or {}).get("entries") or [] if e.get("account") == ar and to_decimal(e.get("debit"))]
    return (money_total(e.get("debit") for e in lines) if lines else None), je_id


async def true_up_credit_note_rate(session, *, company_id, user_id, doc_id: str, doc: dict,
                                   base_currency: str = "USD", ts: str | None = None,
                                   memo: str | None = None) -> None:
    """Bring a credit note's posted receivable to its invoice's rate. ``doc`` carries the
    invoice's rate; what the credit note's posted entries took off the receivable at its
    own rate, less what that rate makes of its total, moves the receivable back by the
    difference against exchange gain or loss, so the credit note clears the receivable
    at the rate its invoice raised it. Each active refund or application already posted
    at the credit note's own rate has its receivable side restated the same way, on an
    entry of its own (``payrate``) that undoing the refund or application takes back
    (void_credit_note_payment_rate); the cash a refund paid stays what was paid. Posts
    nothing when they agree, and nothing twice."""
    settings = await current_settings(session, company_id)
    original = str(doc.get("original_doc_id") or "")
    ar = await party_origin(session, company_id, original, R.RECEIVABLE, settings) if original else None
    ar = ar or await resolve(session, company_id, R.RECEIVABLE)
    posted = [row for suffix, row in (await _doc_recognition_jes(session, company_id, doc_id)).items()
              if (row.state or {}).get("status") == "posted"]
    if posted:
        taken = money_total(money_net(e.get("credit"), e.get("debit"))
                     for row in posted for e in (row.state or {}).get("entries") or [] if e.get("account") == ar)
        await _restate_receivable(
            session, company_id=company_id, user_id=user_id, doc_id=doc_id, settings=settings, ar=ar,
            gap=taken - to_decimal(_sale_totals(doc, base_currency)[0]), je_id=f"je:auto:{doc_id}:fin:rate",
            op="credit_note.rate", memo=memo or f"Credit note {doc_id} brought to its invoice's rate",
            ts=ts or finalized_entry_day(doc),
            metadata_={"trigger": "doc.finalized", "doc_id": doc_id}, follows=f"je:auto:{doc_id}:fin")
    rate = require_doc_rate(doc, base_currency)
    for payment in doc.get("payments") or []:
        if payment.get("status", "active") != "active" or payment.get("method") not in ("refund", "applied"):
            continue
        put_back, follows = await _credit_note_payment_receivable(session, company_id, doc_id, payment, ar)
        if put_back is None:
            continue
        index = payment.get("index")
        should = to_decimal(to_base(to_float(payment.get("amount") or 0), rate, base_currency))
        await _restate_receivable(
            session, company_id=company_id, user_id=user_id, doc_id=doc_id, settings=settings, ar=ar,
            gap=should - put_back, je_id=f"je:auto:{doc_id}:payrate:{index}", op=f"credit_note.payrate:{index}",
            memo=f"{'Refund' if payment.get('method') == 'refund' else 'Application'} {index} of credit note "
                 f"{doc_id} brought to its invoice's rate",
            ts=ts or payment.get("payment_date"),
            metadata_={"trigger": "doc.payment.received", "doc_id": doc_id, "payment_index": index}, follows=follows)


async def void_credit_note_payment_rate(session, *, company_id, user_id, doc_id: str, payment_index) -> bool:
    """Take back what true_up_credit_note_rate restated of a credit note's refund or
    application, once that refund or application is undone."""
    return await _void_je_if_posted(
        session, company_id=company_id, user_id=user_id, doc_id=doc_id,
        je_id=f"je:auto:{doc_id}:payrate:{payment_index}",
        idem_key=je_idempotency_key(doc_id, f"credit_note.payrate:{payment_index}", "void"),
        reason=f"Refund or application {payment_index} of {doc_id} undone", trigger="doc.payment.voided")


async def _post_opening_settled(session, *, company_id, user_id, doc_id: str, doc: dict, amount, base_currency: str,
                                op: str, suffix: str, memo: str) -> None:
    """Settled before the import, at the document's rate: an invoice's part Cr receivable,
    a credit note's Dr receivable, a bill's or purchase order's Dr payable, against
    retained earnings. The cash it moved is in the opening balances, so only the
    receivable or payable it left behind stands."""
    amount = round_money(amount or 0, doc.get("currency", "USD"))
    if amount <= 0:
        return
    amount = to_base(to_stored_float(amount), require_doc_rate(doc, base_currency), base_currency)
    settings = await current_settings(session, company_id)
    doc_type = str(doc.get("doc_type") or "")
    role = _control_role(doc_type)
    party_debited = doc_type != "invoice"  # an invoice's settlement clears the receivable, Cr
    party_doc = str(doc.get("original_doc_id") or "") if doc_type == "credit_note" else doc_id
    origin = await party_origin(session, company_id, party_doc, role, settings) if party_doc else None
    acc = await resolve_many(session, company_id, [R.RETAINED_EARNINGS, *([] if origin else [role])])
    party = (_origin_line(settings, origin, role) if origin else _line(acc[role], role))
    entries = [{**party, "debit": amount if party_debited else 0.0, "credit": 0.0 if party_debited else amount},
               _line(acc[R.RETAINED_EARNINGS], R.RETAINED_EARNINGS,
                     debit=0.0 if party_debited else amount, credit=amount if party_debited else 0.0)]
    await _emit_auto_posted_je(
        session, company_id=company_id, user_id=user_id, je_id=f"je:auto:{doc_id}:{suffix}", record_id=doc_id,
        idem_create=je_idempotency_key(doc_id, op, "c"),
        idem_posted=je_idempotency_key(doc_id, op, "p"),
        memo=memo,
        ts=finalized_entry_day(doc),
        entries=entries,
        metadata_={"trigger": "doc.imported", "doc_id": doc_id},
    )


async def create_for_imported_paid(session, *, company_id, user_id, doc_id: str, doc: dict,
                                   base_currency: str = "USD") -> None:
    """What an imported document booked now says was already paid on it before the
    import (refunded, on a credit note) comes off the receivable or payable against
    retained earnings, as other value the books first recognize at an import does. Not a payment
    and not recognition: no payment is recorded for it. Posts nothing when nothing was
    paid."""
    await _post_opening_settled(session, company_id=company_id, user_id=user_id, doc_id=doc_id, doc=doc,
                                amount=doc.get("amount_paid"), base_currency=base_currency, op="imported.paid",
                                suffix="opening-paid", memo=f"Paid on {doc_id} before it was imported")


async def create_for_imported_used(session, *, company_id, user_id, doc_id: str, doc: dict, amount,
                                   base_currency: str = "USD") -> None:
    """What an imported credit note says it settled before the import, on an invoice these
    books do not hold issued, comes off its credit against retained earnings, as its
    refunded part does (create_for_imported_paid). Reversed by void_imported_used once its
    invoice is in the books and takes it off its own balance."""
    await _post_opening_settled(session, company_id=company_id, user_id=user_id, doc_id=doc_id, doc=doc,
                                amount=amount, base_currency=base_currency, op="imported.used",
                                suffix="opening-used", memo=f"Used on {doc_id} before it was imported")


async def void_imported_used(session, *, company_id, user_id, doc_id: str) -> bool:
    """Reverse what create_for_imported_used posted for a credit note, once its invoice
    holds that settlement itself."""
    return await _void_je_if_posted(
        session, company_id=company_id, user_id=user_id, doc_id=doc_id, je_id=f"je:auto:{doc_id}:opening-used",
        idem_key=je_idempotency_key(doc_id, "imported.used", "void"),
        reason=f"Settled on its invoice: {doc_id}", trigger="doc.imported")


async def imported_payment_indexes(session, company_id, doc_id: str | None = None) -> dict[str, set[int]]:
    """doc id -> the indexes of the payments an imported snapshot carried. They were made
    before the import: their cash is in the opening balances and the receivable they
    cleared left with the paid-before-import entry (create_for_imported_paid), so they
    post no payment entry and undoing one reverses that entry, never the bank."""
    from celerp.models.ledger import LedgerEntry

    query = _select(LedgerEntry.entity_id, LedgerEntry.data, LedgerEntry.metadata_).where(
        LedgerEntry.company_id == company_id,
        LedgerEntry.entity_type == "doc",
        LedgerEntry.event_type == "doc.created",
    )
    if doc_id is not None:
        query = query.where(LedgerEntry.entity_id == doc_id)
    found: dict[str, set[int]] = {}
    for entity_id, data, meta in (await session.execute(query)).all():
        if not (meta or {}).get(IMPORTED_SNAPSHOT):
            continue
        indexes = {int(p.get("index", i)) for i, p in enumerate((data or {}).get("payments") or [])}
        if indexes:
            found[entity_id] = indexes
    return found


_PURCHASE_TYPES = ("bill", "purchase_order")


def _control_role(doc_type: str) -> AccountRole:
    """The party control role a document's balance sits in: a supplier credit note's is
    accounts payable, as its bill's is."""
    return R.PAYABLE if doc_type in _PURCHASE_TYPES or doc_type == "debit_note" else R.RECEIVABLE


async def party_origin(session, company_id, doc_id: str, role, settings: dict | None = None) -> str | None:
    """The control account a document's receivable or payable was recognized on, read
    off its own recognition entry: the line that snapshots the role, or, for an entry
    from before snapshots, the line whose account served the role then, else the line
    the source system named the party on. None when the document recognized no
    balance. More than one account is reported, never guessed. A supplier credit note a
    return raised posts nothing of its own: the return took it off its bill's payable, so
    its balance sits where the bill's does."""
    if settings is None:
        settings = await current_settings(session, company_id)
    rows = await _doc_bill_recognition_jes(session, company_id, doc_id)
    posted = [row for row in rows if (row.state or {}).get("status") == "posted"]
    posted += await _doc_receipt_jes(session, company_id, doc_id)
    codes: set[str] = set()
    for row in posted or rows:
        entries = (row.state or {}).get("entries") or []
        found = {e["account"] for e in entries if line_has_role(settings, e, role)}
        if not found:
            found = {e["account"] for e in entries if e.get("contact") and e.get("account_roles") is None}
        codes |= found
    if len(codes) > 1:
        raise AmbiguousOriginError(str(role), doc_id, codes)
    if not codes and role == R.PAYABLE:
        note = await session.get(Projection, {"company_id": company_id, "entity_id": doc_id})
        state = (note.state if note is not None else None) or {}
        if state.get("doc_type") == "debit_note" and state.get("original_doc_id"):
            return await party_origin(session, company_id, str(state["original_doc_id"]), role, settings)
    return next(iter(codes), None)


async def _payable_line(session, company_id, doc_id: str, settings: dict, debit=0.0, credit=0.0) -> dict:
    """A purchase document's accounts payable line: on the account its payable was recognized
    on (party_origin, which refuses a document recognized on several), whatever the role maps
    to today, or for a document that recognized none yet, on the account it maps to now."""
    origin = await party_origin(session, company_id, doc_id, R.PAYABLE, settings)
    if origin:
        return _origin_line(settings, origin, R.PAYABLE, debit, credit)
    return _line(await resolve(session, company_id, R.PAYABLE), R.PAYABLE, debit, credit)


async def _settlement_accounts(session, company_id, *, doc_id: str, control: AccountRole, bank: str | None,
                               entries_for) -> list[dict]:
    """A settlement entry: its control line on the document's own origin account, its
    bank line on ``bank`` (the default deposit account when the payment names none),
    and any exchange difference, all resolved from one read of the company's roles.

    ``entries_for(control_line, bank_code)`` returns the entry's two lines."""
    settings = await current_settings(session, company_id)
    origin = await party_origin(session, company_id, doc_id, control, settings)
    roles = [r for r in (None if origin else control, None if bank else R.DEFAULT_DEPOSIT) if r is not None]
    acc = await resolve_many(session, company_id, roles) if roles else {}
    if origin:
        def control_line(debit=0.0, credit=0.0):
            return _origin_line(settings, origin, control, debit, credit)
    else:
        def control_line(debit=0.0, credit=0.0):
            return _line(acc[control], control, debit, credit)
    if bank:
        entries = entries_for(control_line, bank)
    else:
        entries = entries_for(control_line, acc[R.DEFAULT_DEPOSIT])
    return await _with_fx_difference(session, company_id, entries)


def payment_amounts(*, amount: float, base_currency: str, doc_rate: float, settlement_rate: float) -> tuple[float, float]:
    """What *amount* of a payment converts to on its receivable or payable (at *doc_rate*)
    and on its bank (at *settlement_rate*)."""
    return (to_base(amount, checked_exchange_rate(doc_rate), base_currency),
            to_base(amount, checked_exchange_rate(settlement_rate), base_currency))


def bank_fx_fields(bank_fx: tuple[str, float, float] | None, *, outflow: bool) -> dict:
    """The fx fields of a bank line moving *bank_fx* (currency, amount, rate to the books)
    in the bank account's own currency, out of the account with *outflow*; none when the
    account is kept in the books' currency (*bank_fx* None)."""
    if bank_fx is None:
        return {}
    currency, amount, rate = bank_fx
    return {"fx_currency": currency, "fx_rate": rate,
            "fx_debit": None if outflow else amount, "fx_credit": amount if outflow else None}


def payment_lines(doc_type: str, control, bank: dict, ledger_amount: float, bank_amount: float, *,
                  returning: bool = False, bank_fx: tuple[str, float, float] | None = None) -> list[dict]:
    """The two lines a payment posts, or with *returning* the two that give it back:
    the line on *bank* moving *bank_amount* and ``control(debit=, credit=)``, the
    receivable or payable line, moving *ledger_amount*. A bill payment clears AP and a
    credit note's cash refund clears the credit balance it held against AR, so money
    leaves the bank; any other payment brings it in. Giving back moves it the other way.
    *bank_fx* (currency, amount, rate) is the amount the bank line moves in the bank
    account's own currency, when that is not the books' (``payment_bank_fx``)."""
    outflow = (doc_type in _PURCHASE_TYPES or doc_type == "credit_note") != returning
    bank_line = {**bank, "debit": 0.0, "credit": 0.0, **bank_fx_fields(bank_fx, outflow=outflow)}
    if outflow:
        return [control(debit=ledger_amount), {**bank_line, "credit": bank_amount}]
    return [{**bank_line, "debit": bank_amount}, control(credit=ledger_amount)]


async def payment_bank_fx(session, company_id, doc_id: str, base_currency: str, amount: float,
                          settlement_rate: float):
    """``bank_fx`` for a payment of *amount* in its document's currency, as a function of
    the bank line's chart code: the amount and rate when the bank account is kept in the
    document's currency and that is not the books', so a reconciliation reads the line in
    the account's own currency; otherwise None (an account kept in the books' currency
    reads the books-currency amount)."""
    doc = await session.get(Projection, {"company_id": company_id, "entity_id": doc_id})
    currency = str(((doc.state or {}) if doc is not None else {}).get("currency") or base_currency).upper()
    if currency == base_currency.upper():
        return lambda code: None
    currencies = await bank_currencies(session, company_id)
    fx = (currency, to_stored_float(round_money(amount, currency)), float(checked_exchange_rate(settlement_rate)))
    return lambda code: fx if currencies.get(code) == currency else None


# The roles of the line an exchange difference posts (_fx_difference_role).
FX_DIFFERENCE_ROLES = frozenset({str(R.FX_GAIN), str(R.FX_LOSS)})

# The roles of the line a payment posts for tax its payer withheld (withheld_payment_line).
WITHHELD_PAYMENT_ROLES = frozenset({str(R.TAX_WITHHELD_PAYABLE), str(R.TAX_WITHHELD_CREDIT)})


async def withheld_payment_line(session, company_id, doc_type: str, ledger_withheld: float) -> list[dict]:
    """The line a payment posts for the tax its payer withheld, *ledger_withheld* in the
    books' currency: a bill payment credits withheld tax payable (the company owes it to the
    authority), a receipt debits withheld tax credit (the customer paid it to the authority
    for the company). None when nothing was withheld."""
    if not ledger_withheld:
        return []
    if doc_type in _PURCHASE_TYPES:
        role = R.TAX_WITHHELD_PAYABLE
        return [_line((await resolve_many(session, company_id, [role]))[role], role, credit=ledger_withheld)]
    role = R.TAX_WITHHELD_CREDIT
    return [_line((await resolve_many(session, company_id, [role]))[role], role, debit=ledger_withheld)]


async def create_for_doc_payment(session, *, company_id, user_id, doc_id: str, amount: float, payment_index: int, bank_account_code: str | None, doc_type: str = "invoice", payment_date: str, base_currency: str = "USD", doc_rate: float, settlement_rate: float, fund_allocation: list[tuple[str | None, float]] | None = None, withheld: float = 0.0) -> None:
    """Create JE for a payment.

    bank_account_code: chart account the cash moves through. None only for a payment
        recorded without one, which moves through the company's default deposit account.
    doc_type: 'invoice' debits bank/credits AR; 'bill' debits AP/credits bank.
    payment_date: ISO date string (YYYY-MM-DD). Always required.
    payment_index: position of this payment in the payments list (0-based). Used as the
        idempotency key suffix so voiding and re-paying at the same amount never collides.
    base_currency: company base currency for JE conversion.
    doc_rate: the rate the document raised the receivable or payable at. That balance
        can only be cleared at the rate it was raised at, so this converts the AR/AP side.
    settlement_rate: the rate the cash actually converted at, which converts the bank
        side. Equal to doc_rate unless the payer recorded a rate of their own.

    The receivable or payable cleared is the account the document recognized it on,
    whatever the role points at today.

    Both rates are required - no default. A rate silently defaulting to 1 next to a real
    one would post a fabricated exchange difference, so a caller that omits either raises
    TypeError at call time instead.

    With funds in use the payment settles each fund's open share of the document's balance
    (journal_accounts.fund_open_shares), or the shares of ``fund_allocation`` (fund or None,
    withheld: the part of ``amount`` the payer kept back for the tax authority (doc currency).
    The control line still clears ``amount``; the bank moves the rest, and the withheld part
    is debited to withheld tax credit on a receipt or credited to withheld tax payable on a
    bill payment (withheld_payment_line), at the document's rate.
    """
    paid_key = str(payment_index)
    cash = to_stored_float(to_decimal(amount) - to_decimal(withheld))
    ledger_amount = payment_amounts(amount=amount, base_currency=base_currency, doc_rate=doc_rate,
                                    settlement_rate=settlement_rate)[0]
    ledger_cash, bank_amount = payment_amounts(amount=cash, base_currency=base_currency, doc_rate=doc_rate,
                                               settlement_rate=settlement_rate)
    kept = await withheld_payment_line(session, company_id, doc_type,
                                       to_stored_float(to_decimal(ledger_amount) - to_decimal(ledger_cash)))
    rest = await _settling_rest(session, company_id, doc_id, _control_role(doc_type), ledger_amount, base_currency)
    if to_decimal(settlement_rate) == to_decimal(doc_rate):
        bank_amount = to_stored_float(money_total((bank_amount, rest)))
    ledger_amount = to_stored_float(money_total((ledger_amount, rest)))

    bank_fx = await payment_bank_fx(session, company_id, doc_id, base_currency, cash, settlement_rate)
    control_codes: set[str] = set()

    def entries_for(control, bank):
        def control_line(**amounts):
            line = control(**amounts)
            control_codes.add(line["account"])
            return line
        return payment_lines(doc_type, control_line, {"account": bank}, ledger_amount, bank_amount,
                             bank_fx=bank_fx(bank)) + kept

    entries = await _settlement_accounts(
        session, company_id, doc_id=doc_id, control=_control_role(doc_type), bank=bank_account_code,
        entries_for=entries_for)
    entries, split = await fund_open_shares(
        session, company_id, doc_id, control_codes, entries, base_currency.upper(),
        amount=round_money(ledger_amount, base_currency),
        allocation=[(fund, to_decimal(share)) for fund, share in fund_allocation] if fund_allocation else None)
    await _emit_auto_posted_je(
        session,
        company_id=company_id,
        user_id=user_id,
        je_id=f"je:auto:{doc_id}:pay:{paid_key}", record_id=doc_id,
        idem_create=je_idempotency_key(doc_id, f"invoice.paid:{paid_key}", "c"),
        idem_posted=je_idempotency_key(doc_id, f"invoice.paid:{paid_key}", "p"),
        memo=f"Auto JE for {doc_id} {'refund' if doc_type in NOTE_TYPES else 'payment'}",
        ts=payment_date,
        currency=base_currency.upper(),
        entries=entries,
        metadata_={"trigger": "doc.payment.received", "doc_id": doc_id, "payment_index": payment_index},
        extra={"fund_allocation": split} if split else None,
    )
    await settle_cash_basis(session, company_id, user_id, [doc_id], payment_date)


async def settle_cash_basis(session, company_id, user_id, doc_ids: list[str], day: str) -> None:
    """Move the cash-basis tax of documents an allocation changed to where it is due
    (cash_basis.settle), on the allocation's day."""
    from celerp.services import cash_basis
    await cash_basis.settle(session, company_id, user_id, doc_ids, day)


async def _open_by_fund(session, company_id, doc_id: str, role: AccountRole, settings: dict) -> dict[str | None, Decimal]:
    """Each fund's open part of the balance a document holds on its receivable or payable
    account (*role*); everything under None with funds off."""
    code = await party_origin(session, company_id, doc_id, role, settings) \
        or (await resolve_many(session, company_id, [role]))[role]
    return {fund: amount for fund, (amount, _, _) in (await fund_open_amounts(session, company_id, doc_id, {code})).items()}


async def _settling_rest(session, company_id, doc_id: str, role: AccountRole, converted: float,
                         base_currency: str) -> _Dec:
    """What a payment or credit note application of a document (an invoice, a bill, or the note
    itself) clears beyond (or, below 0, short of) its own *converted* amount (money.settling_rest).
    0 for a document in the books' own currency and for one that posted no balance of its own (the
    credit note of a supplier return)."""
    doc = await session.get(Projection, {"company_id": company_id, "entity_id": doc_id})
    state = (doc.state or {}) if doc is not None else {}
    if str(state.get(CURRENCY) or base_currency).upper() == base_currency.upper() or not (
            state.get("payments") or credited_amount(state)):
        return _Dec(0)
    if not (await _doc_bill_recognition_jes(session, company_id, doc_id)
            or await _doc_receipt_jes(session, company_id, doc_id)):
        return _Dec(0)
    open_, parts = await _open_after_notes(session, company_id, doc_id, state, role, base_currency)
    return settling_rest(open_, converted, parts, is_owed(state), base_currency)


async def _open_after_notes(session, company_id, doc_id: str, state: dict, role: AccountRole, base_currency: str,
                            but: str = "") -> tuple[_Dec, int]:
    """What a document still holds on its receivable or payable, in the books' currency, and in
    how many parts it was settled so far. The credit notes issued on an invoice (other than
    ``but``) took theirs off it under entries of their own: all each credited there but what
    the note kept to apply or refund."""
    settings = await current_settings(session, company_id)
    open_ = money_total((await _open_by_fund(session, company_id, doc_id, role, settings)).values())
    parts = len(state.get("payments") or [])
    code = await party_origin(session, company_id, doc_id, role, settings)
    for note_id in await _notes_on(session, company_id, doc_id, "credit_note") if role == R.RECEIVABLE else ():
        note = (await session.get(Projection, {"company_id": company_id, "entity_id": note_id})).state or {}
        if note_id == but or not credited_amount(note):
            continue
        took = money_total(money_net(e.get("credit"), e.get("debit")) for e in entry_lines(
            await _doc_auto_jes(session, company_id, note_id, "fin", posted=True)) if e.get("account") == code)
        open_ = money_net(open_, money_net(took, _note_kept(note, credited_amount(note), base_currency)))
        parts += 1
    return open_, parts


def _note_kept(note: dict, settled, base_currency: str) -> float:
    """What a credit note keeps to apply or refund once ``settled`` of it went to its invoice, in
    the books' currency."""
    return to_base(money_net(amount_due(note), settled), require_doc_rate(note, base_currency), base_currency)


async def _settling_note_rest(session, company_id, invoice_id: str, note_id: str, note: dict, owed: _Dec,
                              base_currency: str) -> _Dec:
    """What a credit note that settles the last of its invoice credits the receivable beyond (or,
    below 0, short of) its own converted ``owed``, as _settling_rest for a payment."""
    row = await session.get(Projection, {"company_id": company_id, "entity_id": invoice_id})
    invoice = (row.state or {}) if row is not None else {}
    currency = str(invoice.get(CURRENCY) or base_currency).upper()
    if currency == base_currency.upper() or not is_owed(invoice):
        return _Dec(0)
    left = round_money(outstanding_balance(invoice), currency)
    settled = settles_on_invoice(note, left, amount_due(note), currency)
    if settled < left:
        return _Dec(0)
    open_, parts = await _open_after_notes(session, company_id, invoice_id, invoice, R.RECEIVABLE, base_currency, note_id)
    return settling_rest(open_, money_net(owed, _note_kept(note, settled, base_currency)), parts + 1, False,
                         base_currency)


async def doc_fund_open(session, company_id, doc_id: str, doc_type: str) -> dict[str | None, Decimal]:
    """Each fund's open part (None: the unrestricted group's), in the books' currency, of the
    receivable or payable a document still holds, as its next payment splits it
    (journal_accounts.fund_open_amounts on the account create_for_doc_payment settles).
    Empty with funds off."""
    settings = await current_settings(session, company_id)
    if not funds_enabled(settings):
        return {}
    return {fund: amount for fund, amount in
            (await _open_by_fund(session, company_id, doc_id, _control_role(doc_type), settings)).items() if amount > 0}


async def _split_as_posted(session, company_id, entries: list[dict], follows: str | None, codes: set[str], base: str,
                           sources: str | None = None) -> list[dict]:
    """With funds in use, ``entries`` split as the posted entry ``follows`` split its lines on
    ``codes`` (attribution rules P and V), each line naming ``sources`` (else ``follows``) as
    the entry it follows."""
    if not funds_enabled(await current_settings(session, company_id)):
        return entries
    row = await session.get(Projection, {"company_id": company_id, "entity_id": follows}) if follows else None
    posted = ((row.state or {}).get("entries") or []) if row is not None else []
    return copy_fund_split(entries, posted_fund_shares(posted, codes), base, sources or follows)


def online_fees_token(transaction_id: str) -> str:
    """The name create_for_online_fees gives the entry of one provider transaction's fees."""
    import hashlib
    return hashlib.sha256(transaction_id.encode("utf-8")).hexdigest()[:24]


def online_fees_key(transaction_id: str, stage: str = "c") -> str:
    """The idempotency key of the entry create_for_online_fees posts for one provider
    transaction's fees, at *stage* (je_idempotency_key)."""
    return je_idempotency_key("online-fees", f"online-fees:{online_fees_token(transaction_id)}", stage)


def stripe_balance_key(transaction_id: str, stage: str = "c") -> str:
    """The idempotency key of the entry the Stripe balance sync posts for one balance
    transaction (record_stripe_balance_move), at *stage* (je_idempotency_key)."""
    return je_idempotency_key("stripe-balance", transaction_id, stage)


def online_fee_notice_key(transaction_id: str) -> str:
    """The entity of the record that a person was asked about one provider transaction's fee
    (sys.online_fee.noticed, written only by ask_about_fee, and sys.online_fee.withdrawn,
    only by withdraw_fee_ask), and the idempotency key of its first ask."""
    return f"online-fee-notice:{online_fees_token(transaction_id)}"


async def _fee_ask(session, company_id, transaction_id: str) -> dict:
    """The record of the asks about one provider transaction's fee: who asks now (``by``, None
    once withdrawn) and how many asks were made (``asks``); empty when none was."""
    from celerp.models.projections import Projection

    row = (await session.execute(_select(Projection.state).where(
        Projection.company_id == uuid.UUID(str(company_id)),
        Projection.entity_id == online_fee_notice_key(transaction_id)))).scalar_one_or_none()
    return row or {}


async def fee_asked(session, company_id, transaction_id: str) -> str | None:
    """Who asks a person about one provider transaction's fee (FEE_ASKERS), None if no one
    does (never asked, or the ask was withdrawn: withdraw_fee_ask)."""
    return (await _fee_ask(session, company_id, transaction_id)).get("by")


async def ask_about_fee(session, company_id, transaction_id: str, by: str) -> str | None:
    """The one place a person is asked about a provider transaction's fee. A fee already in
    the books (its fee report's entry, create_for_online_fees, or the Stripe balance sync's,
    key stripe-balance) is never asked: None. Otherwise the first asker (*by*, one of
    FEE_ASKERS) is recorded, once, and returned on every later call, so a fee is asked by one
    asker only: a notice is sent only while this returns "notice", and a listing names a fee
    a notice asked for as the notice's. The caller commits."""
    from celerp.events.engine import emit_event, find_event_by_idempotency

    if by not in FEE_ASKERS:
        raise ValueError(by)
    for booked in (online_fees_key(transaction_id), stripe_balance_key(transaction_id)):
        if await find_event_by_idempotency(session, company_id, booked) is not None:
            return None
    record = await _fee_ask(session, company_id, transaction_id)
    asked, asks = record.get("by"), record.get("asks", 0)
    if asked is None:
        key = online_fee_notice_key(transaction_id)
        await emit_event(session, company_id=company_id, entity_id=key, entity_type="online_fee_notice",
                         event_type="sys.online_fee.noticed", actor_id=None, location_id=None,
                         source=SYSTEM, idempotency_key=f"{key}:{asks}" if asks else key, metadata_={},
                         data={"transaction_id": transaction_id, "by": by})
    return asked or by


async def withdraw_fee_ask(session, company_id, transaction_id: str) -> None:
    """Take back the ask the Stripe balance sync's listing made about one transaction's fee,
    once a person has undone every mark that recorded the move by hand: the fee is no longer
    theirs, so a later fee report books it and the listing asks again when it shows the fee as
    a line of its own (ask_about_fee). While a mark on the move still counts
    (reconciled_marks.marks) its hand entry may hold the fee, so the ask stays. A notice's
    ask stays: it was sent. The caller commits."""
    from celerp.events.engine import emit_event
    from celerp.services import reconciled_marks

    if (await reconciled_marks.marks(session, company_id, STRIPE)).get(transaction_id, {}).get("live"):
        return
    record = await _fee_ask(session, company_id, transaction_id)
    if record.get("by") == "listing":
        key = online_fee_notice_key(transaction_id)
        await emit_event(session, company_id=company_id, entity_id=key, entity_type="online_fee_notice",
                         event_type="sys.online_fee.withdrawn", actor_id=None, location_id=None,
                         source=SYSTEM, idempotency_key=f"{key}:withdrawn:{record['asks']}", metadata_={},
                         data={"transaction_id": transaction_id})


async def create_for_online_fees(
    session, *, company_id, user_id, doc_id: str, reference: str,
    payment: dict, fees: dict, occurred_at: datetime,
) -> str | None:
    """Book actual settled online fees against the receipt's original deposit account,
    on the account the company chose for online payment fees. Returns that account
    when this call posted the fees, None when they were already posted or net to zero.

    Gross settlement of the invoice remains unchanged. Every provider transaction is
    a separate signed cash movement, including actual fee refunds. No inferred fees.
    With funds in use the fees split by fund as the receipt they were charged on banked.
    """
    import hashlib
    import json
    from celerp.events.engine import find_event_by_idempotency
    from celerp.services.business_time import business_date_at
    from celerp.services.posting_dates import correction_day
    from celerp.models.company import Company

    # The provider identifies each settled fee adjustment independently. The same
    # transaction may be redelivered, but cannot revise its accounting facts.
    tx = fees["transaction_id"]
    token = online_fees_token(tx)
    create_key = online_fees_key(tx)
    digest = hashlib.sha256(json.dumps(
        {"reference": reference, "fees": fees, "paid_bank": payment["bank_account"],
         "rate": payment["conversion_rate"]},
        sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    ).encode("utf-8")).hexdigest()
    previous = await find_event_by_idempotency(session, company_id, create_key)
    if previous is not None:
        if (previous.event_type != "acc.journal_entry.created"
                or (previous.metadata_ or {}).get("fee_hash") != digest):
            raise ValueError("Online fee transaction was previously posted with other details")
        return None
    # The Stripe balance sync posted what this transaction moves beyond its source
    # (record_stripe_balance_move): the bank already moved by its net. Or a person was
    # asked to record the fee by hand (ask_about_fee): it is theirs to record, never booked.
    if (await find_event_by_idempotency(session, company_id, stripe_balance_key(tx)) is not None
            or await fee_asked(session, company_id, tx) is not None):
        return None

    from celerp.services.payments import stripe_amount
    from celerp.services.money import checked_exchange_rate, to_decimal
    from celerp.services.account_roles import resolve
    from celerp_docs.routes import books_currency_still
    bank = payment["bank_account"]
    base = payment["books"]["base_currency"].upper()
    await books_currency_still(session, company_id, base)
    fee_currency = fees["currency"].upper()
    paid_currency = str(payment.get("currency") or "").upper()
    if fee_currency == base:
        rate = _Dec(1)
    elif fee_currency == paid_currency:
        rate = checked_exchange_rate(payment["conversion_rate"])
    else:
        raise ValueError("Provider fee currency cannot be converted from recorded payment books")
    expense = await resolve(session, company_id, R.ONLINE_PAYMENT_FEES)
    parts = (("processor", "processor_minor"), ("platform", "platform_minor"),
             ("other", "other_minor"))
    running = _Dec(0)
    converted = _Dec(0)
    entries: list[dict] = []
    for label, name in parts:
        running = money_total((running, stripe_amount(fees[name], fees["currency"])))
        total = to_decimal(to_base(running, rate, base))
        signed = total - converted
        converted = total
        if signed:
            value = to_stored_float(abs(signed))
            entries.append({
                **_line(expense, R.ONLINE_PAYMENT_FEES,
                        debit=value if signed > 0 else 0.0,
                        credit=value if signed < 0 else 0.0),
                "fee_kind": label,
            })
    if not entries:
        return None
    amount = to_stored_float(abs(converted))
    if converted:
        # The bank line carries the fees in the account's own currency when that is
        # not the books': read off the provider's figure when the fees are in it,
        # else back through the payment's own rate.
        bank_currency = (await bank_currencies(session, company_id)).get(bank)
        bank_fx = None
        if bank_currency == fee_currency != base:
            bank_fx = (fee_currency, to_stored_float(round_money(abs(running), fee_currency)), float(rate))
        elif bank_currency == paid_currency != base:
            paid_rate = checked_exchange_rate(payment["conversion_rate"])
            bank_fx = (paid_currency, to_stored_float(round_money(abs(converted) / paid_rate, paid_currency)),
                       float(paid_rate))
        entries.append({"account": bank,
                        "debit": amount if converted < 0 else 0.0,
                        "credit": amount if converted > 0 else 0.0,
                        **bank_fx_fields(bank_fx, outflow=converted > 0)})
    company = await session.get(Company, company_id)
    original_day = business_date_at(occurred_at, ((company.settings if company else None) or {}).get("timezone"))
    day = await correction_day(session, company_id, original_day) or original_day
    await _emit_auto_posted_je(
        session, company_id=company_id, user_id=user_id,
        je_id=f"je:auto:{doc_id}:online-fees:{token}", record_id=doc_id,
        idem_create=create_key, idem_posted=online_fees_key(tx, "p"),
        memo=f"Online payment processing fees for {doc_id}",
        ts=day, currency=base,
        entries=await _split_as_posted(session, company_id, entries, await posted_payment_entry_id(session, company_id, doc_id, payment["index"]),
                                       {bank}, base),
        metadata_={"trigger": "doc.online_fees", "doc_id": doc_id,
                   "reference": reference, "fee_hash": digest,
                   "transaction_id": tx, "fee_currency": fees["currency"],
                   "fee_components_minor": {key: fees[key] for key in
                                            ("processor_minor", "platform_minor", "other_minor")}},
    )
    return expense


# What each posting step of a card dispute moves: the account debited and the account
# credited, a role or None for the payment's deposit account. "lost" is a closed dispute
# Stripe decided against the company after it took the money.
DISPUTE_STEPS: dict[str, tuple[AccountRole | None, AccountRole | None]] = {
    "funds_withdrawn": (R.DISPUTED_PAYMENTS, None),
    "funds_reinstated": (None, R.DISPUTED_PAYMENTS),
    "lost": (R.PAYMENT_DISPUTE_LOSSES, R.DISPUTED_PAYMENTS),
}


async def post_dispute_adjustment(
    session, *, company_id, user_id, doc_id: str, payment: dict, dispute_id: str, step: str,
    amount_minor: int, currency: str, occurred_at: datetime | None,
) -> bool:
    """Post one step of a card dispute on *payment* (DISPUTE_STEPS): the money Stripe took
    from the deposit account moves to Disputed payments, back when the company wins, and
    on to Payment dispute losses when it loses. Dated the company's business day at
    *occurred_at* (now when Stripe gave no time), moved to the correction day when that
    day is closed. The payment and the invoice are never changed: the customer paid, and
    the dispute is money held or lost after it. Each step posts once; False when it was
    already posted. With funds in use the lines split by fund as the receipt banked."""
    from datetime import timezone
    from celerp.events.engine import find_event_by_idempotency
    from celerp.models.company import Company
    from celerp.services.account_roles import resolve
    from celerp.services.business_time import business_date_at
    from celerp.services.payments import stripe_amount
    from celerp_docs.routes import books_currency_still

    debit_role, credit_role = DISPUTE_STEPS[step]
    suffix = f"{dispute_id}:{step}"
    create_key = je_idempotency_key("dispute", suffix, "c")
    if await find_event_by_idempotency(session, company_id, create_key) is not None:
        return False
    bank = payment["bank_account"]
    base = payment["books"]["base_currency"].upper()
    await books_currency_still(session, company_id, base)
    disputed_currency = currency.upper()
    paid_currency = str(payment.get("currency") or "").upper()
    if disputed_currency == base:
        rate = _Dec(1)
    elif disputed_currency == paid_currency:
        rate = checked_exchange_rate(payment["conversion_rate"])
    else:
        raise ValueError("A dispute's currency cannot be converted from the payment's recorded books")
    disputed = stripe_amount(amount_minor, currency)
    amount = to_base(disputed, rate, base)
    bank_currency = (await bank_currencies(session, company_id)).get(bank)
    bank_fx = ((disputed_currency, to_stored_float(round_money(disputed, disputed_currency)), float(rate))
               if bank_currency == disputed_currency != base else None)

    async def side(role: AccountRole | None, *, debit: bool) -> dict:
        figures = {"debit": amount if debit else 0.0, "credit": 0.0 if debit else amount}
        if role is None:
            return {"account": bank, **figures, **bank_fx_fields(bank_fx, outflow=not debit)}
        return _line(await resolve(session, company_id, role), role, **figures)

    entries = [await side(debit_role, debit=True), await side(credit_role, debit=False)]
    company = await session.get(Company, company_id)
    original_day = business_date_at(occurred_at or datetime.now(timezone.utc),
                                    ((company.settings if company else None) or {}).get("timezone"))
    day = await correction_day(session, company_id, original_day) or original_day
    await _emit_auto_posted_je(
        session, company_id=company_id, user_id=user_id,
        je_id=f"je:auto:{doc_id}:dispute:{suffix}", record_id=doc_id,
        idem_create=create_key, idem_posted=je_idempotency_key("dispute", suffix, "p"),
        memo=f"Card payment dispute {dispute_id} on {doc_id}: {step.replace('_', ' ')}",
        ts=day, currency=base,
        entries=await _split_as_posted(session, company_id, entries, await posted_payment_entry_id(session, company_id, doc_id, payment["index"]),
                                       {bank}, base),
        metadata_={"trigger": "doc.payment_dispute", "doc_id": doc_id, "reference": payment.get("reference"),
                   "dispute_id": dispute_id, "step": step, "amount_minor": amount_minor,
                   "currency": currency.lower()},
    )
    return True


def _reversal_template(entry: dict) -> dict:
    """A line on the same account, with the same role snapshot, as ``entry``."""
    out = {"account": entry.get("account"), "debit": 0.0, "credit": 0.0}
    if entry.get("account_roles") is not None:
        out["account_roles"] = list(entry["account_roles"])
    return out


async def payment_entry_ids(session, company_id, doc: Projection) -> dict[int, str | None] | None:
    """By the index of each payment of the document row ``doc``, the id of the entry that
    payment posted, or None for a payment with no entry of its own.

    An entry keeps the number its payment was recorded under. That is the payment's index,
    except on a document whose payments an older deletion renumbered (one without the tombstone
    flag). There the history is replayed with the entries among it: a number belongs to the
    first payment that posted an entry under it, which is the one on the list under that number
    when the entry was written. The oldest entries are numbered by their amount instead, and
    follow the payment they post. A payment no entry was written for has none: one recorded
    under a number whose entry was another's, a credit note applied, one the created document
    carried.

    None for the whole document when its events do not add up to its list, so no payment's
    entry can be told."""
    from celerp.events.types import EventType
    from celerp.models.ledger import LedgerEntry

    payments = (doc.state or {}).get("payments") or []
    prefix = f"{_doc_je_prefix(doc.entity_id)}pay:"
    events = (await session.execute(
        _select(LedgerEntry.entity_id, LedgerEntry.event_type, LedgerEntry.data).where(
            LedgerEntry.company_id == company_id, or_(
                and_(LedgerEntry.entity_id == doc.entity_id,
                     LedgerEntry.event_type.in_(("doc.created", "doc.payment.received", "doc.payment.deleted"))),
                and_(LedgerEntry.entity_id.startswith(prefix, autoescape=True),
                     LedgerEntry.event_type == EventType.ACC_JOURNAL_ENTRY_CREATED.value)),
        ).order_by(LedgerEntry.id))).all()
    if not any(kind == "doc.payment.deleted" and not data.get("tombstone") for _, kind, data in events):
        return {p.get("index"): None if p.get("method") in CREDIT_APPLICATION_METHODS else f"{prefix}{p.get('index')}"
                for p in payments}
    carried = next((len((data or {}).get("payments") or []) for _, kind, data in events if kind == "doc.created"), 0)
    # A draft an older release stored as paid may have dropped the payments it carried.
    for start in dict.fromkeys((carried, 0)):
        listed = [[number, None] for number in range(start)]  # per payment: its index then, its entry
        for entity_id, kind, data in events:
            if kind == "doc.payment.received":
                listed.append([data.get("index", len(listed)), None])
            elif kind == "doc.payment.deleted":
                if not data.get("tombstone"):
                    del listed[data["payment_index"]:data["payment_index"] + 1]
                    listed = [[number, entry_id] for number, (_, entry_id) in enumerate(listed)]
            elif entity_id != doc.entity_id:
                number = entity_id.removeprefix(prefix)
                payment = next((p for p in listed if str(p[0]) == number), listed[-1] if listed else None)
                if payment is not None and payment[1] is None:
                    payment[1] = entity_id
        if len(listed) == len(payments):
            return {p.get("index"): entry_id for p, (_, entry_id) in zip(payments, listed)}
    return None


async def posted_payment_entry_id(session, company_id, doc_id: str, payment_index: int) -> str | None:
    """The id of the entry the document's payment ``payment_index`` posted (payment_entry_ids)."""
    doc = await session.get(Projection, {"company_id": company_id, "entity_id": doc_id})
    ids = await payment_entry_ids(session, company_id, doc) if doc is not None else {}
    return None if ids is None else ids.get(payment_index, f"{_doc_je_prefix(doc_id)}pay:{payment_index}")


async def payments_given_back_without_entry(session, company_id, doc: Projection, indexes: set[int]) -> set[int]:
    """Of the payments ``indexes`` of the document row ``doc``, those with no posted entry of
    their own (payment_entry_ids): giving one back moved its own amount, which nothing had
    put on the books. A payment an imported snapshot carried is not one of them: what it
    settled has an entry of its own kind (imported_payment_indexes)."""
    if not indexes:
        return set()
    ids = await payment_entry_ids(session, company_id, doc) or {}
    wanted = {index: ids.get(index) for index in indexes}
    posted = {row.entity_id for row in (await session.execute(_select(Projection).where(
        Projection.company_id == company_id,
        Projection.entity_id.in_([i for i in wanted.values() if i])))).scalars()
        if (row.state or {}).get("status") == "posted"} if any(wanted.values()) else set()
    without = {index for index, entry_id in wanted.items() if entry_id not in posted}
    if not without:
        return without
    return without - (await imported_payment_indexes(session, company_id, doc.entity_id)).get(doc.entity_id, set())


async def payment_return_entries(session, company_id, *, doc_id: str, payment_index: int, doc_type: str,
                                 bank_account_code: str | None, amount: float, already_given_back: float,
                                 base_currency: str, doc_rate: float, settlement_rate: float,
                                 final: bool, withheld: bool = False) -> list[dict]:
    """The balanced lines that give back *amount* of a payment's cash after
    *already_given_back* of it was given back, on the accounts the
    payment's own entry posted to - its bank, its receivable or payable, and its exchange
    difference - never on what the company's roles point at today, and never on the entry of
    another payment. A payment with no entry of its own (recorded before automatic entries
    existed, or under a number an older release had used before) gives back its own amount on
    its document's origin account and *bank_account_code*. A restored piece posts these
    lines swapped.

    Each side is what the running total given back comes to, less what *already_given_back*
    came to: its conversion (``payment_amounts``), or with *final* (nothing of the payment is
    left after this piece) all the payment posted. So the pieces add up to exactly what it
    posted, in whatever order they are given back and restored.

    The tax the payer withheld never moved through the bank, so a refund leaves it; with
    *withheld* (a void) its lines are reversed as posted (WITHHELD_PAYMENT_ROLES) and the
    receivable or payable gives that much back too."""
    outflow = doc_type in _PURCHASE_TYPES or doc_type == "credit_note"
    bank_fx = await payment_bank_fx(session, company_id, doc_id, base_currency, amount, settlement_rate)

    paid_id = await posted_payment_entry_id(session, company_id, doc_id, payment_index)
    original = await session.get(Projection, {"company_id": company_id, "entity_id": paid_id}) if paid_id else None
    posted = (original.state or {}).get("entries") or [] if original is not None else []
    kept = [e for e in posted if set(e.get("account_roles") or ()) & WITHHELD_PAYMENT_ROLES]
    posted = [e for e in posted if e not in kept]
    kept_back = [{**_reversal_template(e), "debit": e.get("credit") or 0.0, "credit": e.get("debit") or 0.0}
                 for e in kept] if withheld else []
    ledger_kept = to_stored_float(money_total(side for e in kept_back
                                              for side in (e.get("debit") or 0, e.get("credit") or 0)))
    # One line per account: a payment split by fund wrote each of its lines once per fund.
    distinct = list({(e["account"], tuple(e.get("account_roles") or ())): e for e in posted[::-1]}.values())
    distinct = sorted(distinct, key=posted.index)
    # The payment's entry is [control, bank] for an outflow and [bank, control] for
    # a receipt, then its exchange difference, if any. A line that moved nothing was not
    # written (_emit_auto_posted_je): the one that is there is told by its side, and the other
    # gives nothing back, so it needs no account.
    settings = await current_settings(session, company_id)
    difference_entry = distinct[2] if len(distinct) > 2 else next(
        (e for e in distinct if FX_DIFFERENCE_ROLES.intersection(line_roles(settings, e))), None)
    settling = [e for e in distinct if e is not difference_entry]
    if original is not None and len(settling) < 2:
        debit, credit = SIDES
        control_side = debit if outflow else credit
        control_entry, bank_entry = (
            next((e for e in settling if any(e.get(prefix + control_side) for prefix in AMOUNT_PREFIXES) == is_control),
                 {}) for is_control in (True, False))
    else:
        control_entry, bank_entry = (settling if outflow else settling[::-1]) if settling else (None, None)
    whole, shares = None, []
    if control_entry is not None:
        shares, moved = (posted_fund_shares(posted, {e.get("account")}) for e in (control_entry, bank_entry))
        withheld_posted = money_total(e.get(side) or 0 for e in kept for side in SIDES)
        whole = (money_net(money_total(share for _, share in shares), withheld_posted),
                 money_total(share for _, share in moved))

    def given(total: Decimal, all_of_it: bool = False) -> tuple[Decimal, Decimal]:
        """What giving back *total* of the payment's cash comes to on its two sides."""
        if all_of_it and whole is not None:
            return whole
        converted = tuple(to_decimal(side) for side in payment_amounts(
            amount=to_stored_float(total), base_currency=base_currency, doc_rate=doc_rate, settlement_rate=settlement_rate))
        return converted if whole is None else (min(converted[0], whole[0]), min(converted[1], whole[1]))
    before = given(to_decimal(already_given_back))
    after = given(to_decimal(already_given_back) + to_decimal(amount), final)
    ledger_amount, bank_amount = (to_stored_float(money_net(a, b)) for a, b in zip(after, before))

    def entries_for(control, bank):
        bank_line = bank if isinstance(bank, dict) else {"account": bank}
        return payment_lines(doc_type, control, bank_line,
                             to_stored_float(to_decimal(ledger_amount) + to_decimal(ledger_kept)), bank_amount,
                             returning=True, bank_fx=bank_fx(bank_line["account"])) + kept_back

    if control_entry is None:
        return await _settlement_accounts(
            session, company_id, doc_id=doc_id, control=_control_role(doc_type), bank=bank_account_code,
            entries_for=entries_for)
    control_template = _reversal_template(control_entry)

    def control_line(debit=0.0, credit=0.0):
        return {**control_template, "debit": debit, "credit": credit}
    entries = entries_for(control_line, _reversal_template(bank_entry))
    difference = _reversal_template(difference_entry) if difference_entry is not None else None
    if difference is None:
        entries = await _with_fx_difference(session, company_id, entries)
    else:
        entries = _balanced_with_fx_difference(entries, difference)
    if not funds_enabled(settings):
        return entries
    # Each fund gets back its running share of what the pieces so far and this one take off
    # the control line, less what the earlier pieces took (rule V; booked_shares, so a fund's
    # running share never falls as more is given back), so the pieces add up to each fund's
    # part of the payment exactly and none pays a fund in.
    def taken(ledger: Decimal) -> list:
        return booked_shares([Booked(share, 1) for _, share in shares], ledger, base_currency) if shares else []
    if kept_back:
        # A void gives back each fund's whole part, the withheld share with it.
        pieces = [share - before for (_, share), before in zip(shares, taken(before[0]))]
    else:
        pieces = [now - earlier for now, earlier in zip(taken(after[0]), taken(before[0]))]
    return copy_fund_split(entries, [(fund, piece) for (fund, _), piece in zip(shares, pieces) if piece],
                           base_currency, paid_id)


async def void_for_doc_payment(session, *, company_id, user_id, doc_id: str, payment_index: int, amount: float, bank_account_code: str | None, doc_type: str = "invoice", refund_date: str | None = None, base_currency: str = "USD", doc_rate: float, settlement_rate: float, refund_number: int | None = None, already_given_back: float = 0.0, final: bool = True, withheld: bool = False, source_key: str | None = None) -> None:
    """Reverse a payment JE, or the refunded share of it, by creating a counter-entry.

    The counter-entry posts to the accounts the payment's own entry posted to - its
    bank, its receivable or payable, and its exchange difference - never to what the
    company's roles point at today. A payment with no entry of its own (recorded before
    automatic entries existed) reverses on its document's origin account and
    ``bank_account_code``.

    refund_date: ISO date for the reversal JE and the cash-basis tax it moves (today in the
        company's timezone if None, entry_day). Used when void is actually a refund - the date
        affects bank ledger position.
    base_currency: company base currency for JE conversion.
    doc_rate, settlement_rate: the same two rates the payment posted at, so the counter
        entry is the mirror of it line for line, exchange difference included. Reversing
        at any other rate would leave the difference behind in the accounts the payment
        touched, on a document that is back to unpaid.
    refund_number: set for a refund of part or all of the payment; each refund of the
        payment is its own entry, reversing `amount` of it at the payment's rates.
    already_given_back: how much of the payment earlier refunds reversed. Each piece
        reverses what the payment's total so far converts to, less what the earlier pieces
        did, so the pieces add up to exactly what the payment posted. Both count cash only.
    final: whether nothing of the payment is left after this piece, as after a void.
    withheld: the payment had tax withheld from it, which a void reverses too
        (payment_return_entries).
    source_key: the idempotency key of the refund's event, kept on the entry so a reader
        finds the entry that event posted.
    """
    if refund_number is None:
        kind, key, trigger = "payvoid", f"void_{payment_index}", "doc.payment.voided"
        memo = f"Auto JE for {doc_id} payment void (index {payment_index})"
    else:
        kind, key, trigger = "payrefund", f"refund_{payment_index}_{refund_number}", "doc.payment.refunded"
        memo = f"Auto JE for {doc_id} payment refund (index {payment_index})"
    op = trigger.removeprefix("doc.")
    key = await unminted_payment_key(session, company_id, doc_id, op, key)
    day = await entry_day(session, company_id, refund_date)
    entries = await payment_return_entries(
        session, company_id, doc_id=doc_id, payment_index=payment_index, doc_type=doc_type,
        bank_account_code=bank_account_code, amount=amount, already_given_back=already_given_back,
        base_currency=base_currency, doc_rate=doc_rate, settlement_rate=settlement_rate,
        final=final, withheld=withheld,
    )
    await _emit_auto_posted_je(
        session,
        company_id=company_id,
        user_id=user_id,
        je_id=f"je:auto:{doc_id}:{kind}:{key}", record_id=doc_id,
        idem_create=je_idempotency_key(doc_id, f"{op}:{key}", "c"),
        idem_posted=je_idempotency_key(doc_id, f"{op}:{key}", "p"),
        memo=memo,
        ts=day,
        currency=base_currency.upper(),
        entries=entries,
        metadata_={"trigger": trigger, "doc_id": doc_id, "payment_index": payment_index,
                   **({"source_key": source_key} if source_key else {})},
    )
    await settle_cash_basis(session, company_id, user_id, [doc_id], day)


async def create_for_cn_application(session, *, company_id, user_id, doc_id: str, note_id: str, amount: float, payment_index: int = 0, payment_date: str, base_currency: str = "USD", conversion_rate: float, target_rate: float, currency: str) -> None:
    """Create JE for credit note application: AR-to-AR transfer.

    The invoice's receivable is credited on the account the invoice recognized it on,
    and the credit note's own receivable debited on the account it recognized it on; a
    credit note that recognized nothing of its own (one issued in Celerp) clears against
    the invoice's account, so the application moves nothing between accounts.

    payment_index disambiguates repeated applications (void + re-apply) to the same CN-invoice pair.
    base_currency: company base currency for JE conversion.
    conversion_rate: the note's recognition rate; target_rate: the invoice's rate.
    currency: the currency of the two documents, which ``amount`` is in.
    The control balances clear at their own rates, the last application of each in full
    (_settling_rest), with any difference booked as FX.
    """
    await _create_for_note_application(
        session, company_id=company_id, user_id=user_id, doc_id=doc_id, note_id=note_id, amount=amount,
        payment_index=payment_index, payment_date=payment_date, base_currency=base_currency,
        conversion_rate=conversion_rate, target_rate=target_rate, currency=currency, role=R.RECEIVABLE, kind="cn", label="credit note",
    )


async def create_for_dn_application(session, *, company_id, user_id, doc_id: str, note_id: str, amount: float, payment_index: int = 0, payment_date: str, base_currency: str = "USD", conversion_rate: float, target_rate: float, currency: str) -> None:
    """Create JE for a supplier credit note applied to a bill: AP-to-AP transfer, the
    bill's payable debited and the note's credited, each on the account it sits on."""
    await _create_for_note_application(
        session, company_id=company_id, user_id=user_id, doc_id=doc_id, note_id=note_id, amount=amount,
        payment_index=payment_index, payment_date=payment_date, base_currency=base_currency,
        conversion_rate=conversion_rate, target_rate=target_rate, currency=currency, role=R.PAYABLE, kind="dn", label="supplier credit note",
    )


async def _create_for_note_application(session, *, company_id, user_id, doc_id: str, note_id: str, amount: float, payment_index: int, payment_date: str, base_currency: str, conversion_rate: float, target_rate: float, currency: str, role, kind: str, label: str) -> None:
    """One credit note applied to one document: the document's control balance cleared
    against the note's, on the accounts each recognized it on. A receivable is credited
    on the document's side, a payable debited. With funds in use it settles only what both
    hold open in the same fund (journal_accounts.note_fund_lines), and the entry names the
    note among the records it ``settles``."""
    async def cleared(settled: str, rate: float) -> float:
        converted = to_base(to_float(amount), checked_exchange_rate(rate), base_currency)
        return to_stored_float(money_total((converted, await _settling_rest(
            session, company_id, settled, role, converted, base_currency))))
    note_amount, target_amount = await cleared(note_id, conversion_rate), await cleared(doc_id, target_rate)
    app_key = f"{kind}_apply_{note_id}:{payment_index}"
    settings = await current_settings(session, company_id)
    doc_account = await party_origin(session, company_id, doc_id, role, settings)
    if doc_account is None:
        doc_account = (await resolve_many(session, company_id, [role]))[role]
    note_account = await party_origin(session, company_id, note_id, role, settings) or doc_account
    if role == R.RECEIVABLE:
        doc_side, note_side = {"credit": target_amount}, {"debit": note_amount}
    else:
        doc_side, note_side = {"debit": target_amount}, {"credit": note_amount}
    doc_line, note_line, *fx = await _with_fx_difference(session, company_id, [
        _origin_line(settings, doc_account, role, **doc_side),
        _origin_line(settings, note_account, role, **note_side),
    ])
    entries = await note_fund_lines(
        session, company_id, doc_id=doc_id, doc_codes={doc_line["account"]}, note_id=note_id,
        note_codes={note_line["account"]}, doc_lines=[doc_line, *fx], note_lines=[note_line],
        amount=to_decimal(amount), doc_rate=checked_exchange_rate(target_rate),
        note_rate=checked_exchange_rate(conversion_rate), base=base_currency.upper(), currency=currency)
    await _emit_auto_posted_je(
        session,
        company_id=company_id,
        user_id=user_id,
        # Entity id carries the application's index: the same note can be applied to
        # the same document more than once, and each application must be a distinct
        # entry so voiding one never erases another.
        je_id=f"je:auto:{doc_id}:{kind}apply:{note_id}:{payment_index}", record_id=doc_id,
        idem_create=je_idempotency_key(doc_id, f"{kind}.applied:{app_key}", "c"),
        idem_posted=je_idempotency_key(doc_id, f"{kind}.applied:{app_key}", "p"),
        memo=f"Auto JE for {label} {note_id} applied to {doc_id}",
        ts=payment_date,
        entries=entries,
        metadata_={"trigger": f"{kind}.applied", "doc_id": doc_id, f"{kind}_id": note_id},
        extra={"settles": [note_id]},
    )
    await settle_cash_basis(session, company_id, user_id, [doc_id, note_id], payment_date)


def bill_line_kind(line: dict) -> str:
    """What a bill line brings in: stock, an expense or an asset (see line_receive_kind)."""
    return line_receive_kind(line)


def po_receipt_role(doc: dict, receive_as: str = "stock") -> AccountRole:
    """The role a purchase order receipt debits: stock by the order's purchase kind."""
    if receive_as in ("expense", "asset"):
        return {"expense": R.GENERAL_EXPENSE, "asset": R.FIXED_ASSETS}[receive_as]
    purchase_kind = str(doc.get("purchase_kind") or "inventory").strip().lower()
    return {"expense": R.GENERAL_EXPENSE, "asset": R.FIXED_ASSETS}.get(purchase_kind, R.INVENTORY_PURCHASED)


async def _post_po_receipt(session, *, company_id, user_id, po_id: str, receipt_key: str | None,
                           debits: dict[AccountRole | str, dict[int | None, float]], receive_date: str | None,
                           items: list[dict]) -> None:
    """Dr each receipt debit / Cr AP for the sum of the rounded debits.

    A role key posts to the role's account; an account key is the inventory account
    of the lot the goods were added to. Each debit is given by the order line (1-based,
    None when no line names the goods) its cost came from. AP continues on the account
    the order's earlier receipts recognized it on. Where funds are on, each debit is
    carried by its lines' funds and the AP by each fund's balance (_document_fund_legs), as
    the bill the order becomes carries them, so the two net fund by fund; a stock line with
    no fund of its own carries none, and rule 7 refuses a restricted one. `items` (item, quantity, cost in the books'
    currency) is what this receipt booked; the entry carries it, so the receipt's items
    are read from the receipt and not from the whole order."""
    currency = await company_currency(session, company_id)
    rounded = {key: money_total(by_line.values(), currency) for key, by_line in debits.items()}
    total = money_total(rounded.values())
    if total <= 0:
        return
    settings = await current_settings(session, company_id)
    roles = [k for k, amt in rounded.items() if amt and isinstance(k, AccountRole)]
    acc = await resolve_many(session, company_id, roles) if roles else {}
    entries = [_line(acc[k], k, debit=amt) if isinstance(k, AccountRole) else _lot_line(settings, k, debit=amt)
               for k, amt in rounded.items() if amt]
    entries.append(await _payable_line(session, company_id, po_id, settings, credit=total))
    if funds_enabled(settings):
        order = await session.get(Projection, {"company_id": company_id, "entity_id": po_id})
        bases = [{n: cost for n, cost in by_line.items() if n is not None}
                 for key, by_line in debits.items() if rounded[key]]
        entries = _document_fund_legs(settings, order.state if order is not None else {}, entries,
                                      [*bases, CONTROL], currency)
    suffix = f":{receipt_key}" if receipt_key else ""
    await _emit_auto_posted_je(
        session,
        company_id=company_id,
        user_id=user_id,
        je_id=f"je:auto:{po_id}:rcv{suffix}", record_id=po_id,
        idem_create=je_idempotency_key(po_id, f"po.received{suffix}", "c"),
        idem_posted=je_idempotency_key(po_id, f"po.received{suffix}", "p"),
        memo=f"Auto JE for {po_id} received",
        ts=await entry_day(session, company_id, receive_date),
        entries=entries,
        metadata_={"trigger": "doc.received", "doc_id": po_id, "items": items},
    )


# JE id suffix of an imported document's own entry.
_IMPORTED_DOC_SUFFIX = {"invoice": "fin", "credit_note": "fin", "bill": "bill", "debit_note": "dn"}


async def create_for_imported_document(
    session, *, company_id, user_id, doc_id: str, doc_type: str, contact_id: str | None,
    party_account: str, entries: list[dict], ts: str | None, suffix: str | None = None,
    cogs_allocations: dict | None = None,
) -> None:
    """Post the entry an imported document carries in its source books.

    `entries` are the document's own line postings on the accounts the source used,
    already in base currency; `party_account`, the customer or supplier control account
    the source kept the document's balance on, takes the balancing line, named for the
    contact. The entry takes the id and keys of the
    document's normal recognition entry (`:fin` for the sales side, `:bill` for the
    purchase side), so a document can carry exactly one of the two. No cost of sales
    is computed: the source's own postings are the whole effect, and
    `cogs_allocations`, the per-line snapshot of the cost of sales those postings
    book, lets later deliveries, returns and cost corrections true it up as on an
    invoice finalized in Celerp. A debit note has
    no Celerp document: it posts on the bill it notes, `doc_id`, under its own
    `suffix`.
    """
    suffix = suffix or _IMPORTED_DOC_SUFFIX[doc_type]
    gap = money_total(e.get("debit") for e in entries) - money_total(e.get("credit") for e in entries)
    party = {"account": party_account, "debit": max(-gap, _Dec(0)),
             "credit": max(gap, _Dec(0))}
    if contact_id:
        party["contact"] = contact_id
    je_type = {"fin": "invoice.finalized", "bill": "po.converted_to_bill:0"}.get(suffix, f"imported.{suffix}")
    await _emit_auto_posted_je(
        session,
        company_id=company_id,
        user_id=user_id,
        je_id=f"je:auto:{doc_id}:{suffix}", record_id=doc_id,
        idem_create=je_idempotency_key(doc_id, je_type, "c"),
        idem_posted=je_idempotency_key(doc_id, je_type, "p"),
        memo=f"Imported entry for {doc_id}",
        ts=ts,
        entries=[*entries, party],
        metadata_=_recognition_metadata("doc.imported", doc_id, cogs_allocations),
    )


async def create_for_po_receipt(
    session, *, company_id, user_id, po_id: str, receipt_key: str, debits: dict[AccountRole | str, dict[int | None, float]],
    items: list[dict],
) -> None:
    """Receipt entry for one batch of goods received on a purchase order.

    debits are what the received goods cost per role, or per lot inventory account
    for goods added to stock, by order line, in the books' currency: the same amounts the receipt
    adds to the lots' cost. Dated today in the company's timezone (entry_day)."""
    await _post_po_receipt(
        session, company_id=company_id, user_id=user_id, po_id=po_id, receipt_key=receipt_key,
        debits=debits, receive_date=None, items=items,
    )


def _net_key(settings: dict, entry: dict) -> tuple[str, tuple[str, ...], str | None]:
    """What a line nets against: its account, what it was posted for and its fund."""
    return entry["account"], tuple(sorted(line_roles(settings, entry))), entry.get("fund_id") or None


_LOT_ROLES = (R.INVENTORY_OPENING.value, R.INVENTORY_PURCHASED.value)


def _net_group(roles: tuple[str, ...]) -> tuple[str, ...]:
    """Lines that net together: a lot's value is one thing whether its account holds
    opening or purchased inventory."""
    return _LOT_ROLES if roles and set(roles) <= set(_LOT_ROLES) else roles


async def _doc_receipt_jes(session, company_id, doc_id: str) -> list[Projection]:
    """The posted receipt entries of a document."""
    prefix = f"{_doc_je_prefix(doc_id)}rcv"
    return [row for row in await _doc_auto_jes(session, company_id, doc_id, "rcv", posted=True)
            if row.entity_id == prefix or row.entity_id.startswith(f"{prefix}:")]


async def _doc_receipt_booked(session, company_id, doc_id: str, settings: dict) -> dict[tuple, _Dec]:
    """Net debit per account and role of the posted receipt entries of a document."""
    net: dict[tuple, _Dec] = {}
    for row in await _doc_receipt_jes(session, company_id, doc_id):
        for e in row.state.get("entries") or []:
            key = _net_key(settings, e)
            net[key] = money_total((net.get(key, _Dec(0)), money_net(e.get("debit"), e.get("credit"))))
    return net


async def _posted_line_funds(session, company_id, doc_id: str) -> dict[int, str | None]:
    """The fund each line of a document posted with (rule V): the fund of its posted automatic
    entries' legs that name the line (fund_legs ``source_lines``, 1-based). A copy of those legs
    carries that fund, whatever the document's lines say today. A line's fund is fixed once the
    document posts, so its legs agree; a line they name on two funds (or on one and on none)
    is refused (posting.fund.line_on_several), never settled by whichever entry is read last."""
    funds: dict[int, set[str | None]] = {}
    for row in await _doc_auto_jes(session, company_id, doc_id, posted=True):
        for e in row.state.get("entries") or []:
            for n in e.get("source_lines") or []:
                funds.setdefault(n, set()).add(e.get("fund_id") or None)
    for n, held in sorted(funds.items()):
        if len(held) > 1:
            raise refused(409, "posting.fund.line_on_several", line=n, document=doc_id)
    return {n: next(iter(held)) for n, held in funds.items()}


async def landed_role_for_line(session, company_id, li: dict) -> AccountRole | None:
    """The role a landed-cost bill line posts to, or None if it is not one.

    A line is a landed-cost component if it carries landed_cost_kind, or references a
    freight-typed item. Recoverable import VAT is input tax (not capitalised); every
    other capitalisable kind parks in its clearing role.
    """
    kind = li.get("landed_cost_kind")
    recoverable = li.get("recoverable")
    if not kind:
        item_id = li.get("item_id") or li.get("entity_id")
        if not item_id:
            return None
        proj = await session.get(Projection, {"company_id": company_id, "entity_id": str(item_id)})
        if not proj or (proj.state.get("inventory_type") or "stocked") != "freight":
            return None
        kind = proj.state.get("landed_cost_kind") or "freight"
        if recoverable is None:
            recoverable = proj.state.get("recoverable")
    if kind not in LANDED_ROLE_BY_KIND:
        return None
    if kind == "import_vat":
        # Fall back to the company default when recoverability is unspecified (worldwide: a company in a
        # recoverable-VAT jurisdiction sets import_vat_recoverable_default=True).
        if recoverable is None:
            from celerp.models.company import Company
            company = await session.get(Company, company_id)
            recoverable = bool((company.settings or {}).get("import_vat_recoverable_default")) if company else False
        if recoverable:
            return R.TAX_INPUT
    role = LANDED_ROLE_BY_KIND[kind]
    # A charge the bill posts to an account of its own is landed cost only when that
    # account has served as the kind's clearing account; anywhere else it is that account's.
    code = li.get("account_code")
    if code and code not in scope_codes(await current_settings(session, company_id), role):
        return None
    return role


def _inventory_lines(settings: dict, total: _Dec, by_account: dict, currency: str, *,
                     debit: bool) -> list[dict]:
    """``total`` on the inventory accounts of the lots it belongs to, split in proportion
    to ``by_account`` so the lines sum to ``total`` exactly. A key of ``by_account`` is an
    account or (account, lot): the line of the second names its lot (_took_landed)."""
    keys = sorted(key for key, v in by_account.items() if v > 0)
    shares = allocate_pro_rata(total, [to_decimal(by_account[key]) for key in keys], currency)
    return [{**_lot_line(settings, code, debit=share if debit else 0.0,
                         credit=0.0 if debit else to_stored_float(share)), **_took_landed(None, lot)}
            for (code, lot), share in zip((key if isinstance(key, tuple) else (key, None) for key in keys), shares)
            if share]


def _held_by_fund(lines, on, cell=lambda e: e.get("fund_id") or None) -> dict:
    """What each fund (None for no fund) holds, debit less credit, on the posted ``lines`` that
    ``on`` picks, the funds that hold nothing or less left out. ``cell`` tells the holdings
    apart by something other than the fund alone (_landed_cell)."""
    net: dict = {}
    for e in lines:
        if on(e):
            fund = cell(e)
            net[fund] = money_total((net.get(fund, _Dec(0)), money_net(e.get("debit"), e.get("credit"))))
    return {fund: v for fund, v in sorted(net.items(), key=lambda kv: kv[0] or "") if v > 0}


def _held_by_line(lines, on, gross: Mapping[int, _Dec], currency: str) -> dict[int, _Dec]:
    """What each document line (numbered from 1) holds on the posted ``lines`` that ``on``
    picks and that name their lines: a leg naming several is split over them as Change fund
    would split it (fund_legs, by what the bill charged for each, ``gross``)."""
    named = [e for e in lines if on(e) and e.get("source_lines")]
    apart = fund_legs(named, [{n: gross.get(n, 0) for n in e["source_lines"]} for e in named],
                      {n: str(n) for e in named for n in e["source_lines"]}, None, currency)
    return {int(n): v for n, v in _held_by_fund(apart, lambda e: True).items()}


def _side_by_funds(lines: list[dict], parts: list[tuple[str | None, _Dec, Mapping[int, _Dec] | None]],
                   funds: Mapping[int, str | None], currency: str) -> list[dict]:
    """``lines``, all on one side, written once per part of ``parts`` (fund, amount, the
    document lines the part is for, numbered from 1, each with what it has of the part, 0
    where one line has it all; the amounts adding up to the lines' total): each part's lines
    add up to its amount and each line's parts to the line (split_on_weights, every part
    taking after the ones before it). A part is written once per line it is for that posted
    with its fund (``funds``, _posted_line_funds; line_legs), so Change fund carries each
    line's share with that line and not with another line of the fund; a fund none of
    them posted with (it gave for another fund's line, or the part is for no line) names
    every line that posted with it. A part whose lines are None is one the books hold for
    no line they name (_as_booked): it is written on its fund and names none, so it stays
    where it was booked whatever fund a line of the document takes later. Such a part also
    carries the marks of the cell it is (the goods that took it), written on each of its lines."""
    def carried(line: dict, fund, behind, marks=(), **amount) -> list[dict]:
        leg = {**line, **amount, **({"fund_id": fund} if fund else {}), **dict(marks)}
        if behind is None:
            return [leg]
        of_fund = sorted(n for n, f in funds.items() if f == fund)
        return line_legs(leg, {n: behind[n] for n in of_fund if n in behind} or dict.fromkeys(of_fund, 0), currency)

    side = "debit" if any(line.get("debit") for line in lines) else "credit"
    weights = {i: to_decimal(line[side]) for i, line in enumerate(lines) if line.get(side)}
    out, taken = [], _Dec(0)
    for fund, amount, behind, *marks in parts:
        out += [leg for i, share in split_on_weights(weights, amount, currency, taken) if share
                for leg in carried(lines[i], fund, behind, *marks, **{side: to_stored_float(share)})]
        taken += amount
    return out


def _took_landed(index: int | None, lot: str | None = None) -> dict:
    """The marks on a line that carries landed cost: the bill line ``index`` whose goods took
    it and the ``lot`` its receipt put it on (None for either: no such mark)."""
    return {**({} if index is None else {"goods_lines": [index + 1]}), **({"goods_lot": lot} if lot else {})}


_LANDED_ROLES = frozenset(role.value for role in LANDED_ROLE_BY_KIND.values())


def landed_cap_id(doc_id: str, receipt: str) -> str:
    """The id of the entry that capitalised a bill's landed cost on its receipt ``receipt``
    (the receipt's key)."""
    return f"je:auto:{doc_id}:landed-cap:{receipt}"


async def _posted_landed_caps(session, company_id, doc_id: str) -> list[Projection]:
    """The posted entries that capitalised a bill's landed cost from clearing on its receipts."""
    return await _doc_auto_jes(session, company_id, doc_id, "landed-cap:", posted=True)


def _on_landed_roles(rows, sign: int, settings: dict) -> dict[str, dict[str, _Dec]]:
    """Per landed-cost role, what ``rows`` put on each clearing account (debit less credit,
    times ``sign``)."""
    held: dict[str, dict[str, _Dec]] = {}
    for row in rows:
        for e in row.state.get("entries") or []:
            amount = sign * (money_net(e.get("debit"), e.get("credit")))
            for role in _LANDED_ROLES.intersection(line_roles(settings, e)):
                on_role = held.setdefault(role, {})
                on_role[e["account"]] = money_total((on_role.get(e["account"], _Dec(0)), amount))
    return held


async def _posted_bill_entry(session, company_id, doc_id: str) -> Projection | None:
    """The bill's entry standing now, whichever generation it is (current_entry), if posted."""
    bill = await session.get(Projection, {"company_id": company_id, "entity_id": await current_entry(
        session, company_id, f"je:auto:{doc_id}:bill")})
    return bill if bill is not None and (bill.state or {}).get("status") == "posted" else None


async def landed_clearing(session, company_id, doc_id: str, settings: dict) -> dict[str, dict[str, _Dec]]:
    """Per landed-cost role, the clearing accounts a bill's charges sit in and how much
    is on each, read off the bill's own entry; for a bill received before it was
    finalized, off what its receipts drew from clearing."""
    if (bill := await _posted_bill_entry(session, company_id, doc_id)) is not None:
        return _on_landed_roles([bill], 1, settings)
    return _on_landed_roles(await _posted_landed_caps(session, company_id, doc_id), -1, settings)


async def _held_of_charge(session, company_id, doc_id: str, settings: dict
                          ) -> tuple[Projection | None, dict[str, dict[str, _Dec]]]:
    """The bill's posted entry standing now (None before it is posted) and, per landed-cost
    role, what each clearing account holds of its charge: what that entry parked less what
    the bill's posted receipts drew, under whichever release they were posted. Before the
    entry is posted, what the receipts drew (landed_clearing)."""
    bill = await _posted_bill_entry(session, company_id, doc_id)
    if bill is None:
        return None, await landed_clearing(session, company_id, doc_id, settings)
    held = _on_landed_roles([bill], 1, settings)
    for role, drawn in _on_landed_roles(await _posted_landed_caps(session, company_id, doc_id), 1,
                                        settings).items():
        on_role = held.setdefault(role, {})
        for code, v in drawn.items():
            on_role[code] = money_total((on_role.get(code, _Dec(0)), v))
    return bill, held


async def landed_left(session, company_id, doc_id: str, allocation: dict[int, dict[str, _Dec]]) -> dict[str, _Dec]:
    """Per kind of landed cost, what is left of a bill's charge to capitalise: what its standing
    entry parked on clearing less what its posted receipts drew (_held_of_charge), the persisted
    figures, never a share worked out again. Before the entry is posted, the charge is what
    the bill allocates to its lines (``allocation``) less what its receipts drew."""
    bill, held = await _held_of_charge(session, company_id, doc_id, await current_settings(session, company_id))
    on = {kind: money_total(held.get(role.value, {}).values()) for kind, role in LANDED_ROLE_BY_KIND.items()}
    if bill is not None:
        return on
    return {kind: money_total([*(kinds.get(kind) for kinds in allocation.values()), -on[kind]])
            for kind in LANDED_ROLE_BY_KIND}


async def _clearing_lines(session, company_id, doc_id: str, settings: dict,
                          drawn: Mapping[int | None, Mapping[str, _Dec]], currency: str
                          ) -> list[tuple[int | None, dict]]:
    """Each kind of landed cost in ``drawn`` (bill line index, None for no line -> kind ->
    amount) taken off the clearing account the bill parked it in, each credit with the bill
    line that drew it (None where no one line did). Once the bill is posted, a
    draw is weighed by what each of its clearing accounts still holds of the bill's charge
    (_held_of_charge), and a draw beyond that is refused by name
    (landed.err_clearing_overdrawn): so the receipt that takes the last of a charge empties
    each account exactly, however the goods were split. Where funds are on, each line's draw
    comes off the fund the line posted with (_posted_line_funds), as far as that fund still
    holds the charge (_held_by_fund), never off another line's fund because both parked theirs
    on the same account, and each credit names one line: the line that drew it as far as that
    line parked the charge there and, beyond that, each of the fund's other lines whose parked
    charge it takes, by what that line still holds (_held_by_line), so every line keeps the
    amount its own goods took however many lines one receipt took together, and Change fund
    moves each line's parked charge and what drew it together; what a fund no longer holds
    (a charge part drawn under an earlier
    release, or a rounding unit) comes off the funds that still hold it, by what each has left,
    so the last draw empties each fund too. A charge the bill has not recognized yet draws on
    the kind's current clearing account, with no fund."""
    amounts: dict[str, _Dec] = {}
    for kinds in drawn.values():
        for kind, amt in kinds.items():
            amounts[kind] = money_total((amounts.get(kind, _Dec(0)), amt))
    bill, held = await _held_of_charge(session, company_id, doc_id, settings)
    parked = {kind: {c: v for c, v in held.get(LANDED_ROLE_BY_KIND[kind].value, {}).items() if v > 0}
              for kind, amt in amounts.items() if amt}
    if bill is not None:
        for kind, codes in parked.items():
            if amounts[kind] > (left := money_total(codes.values())):
                raise refused(422, "landed.err_clearing_overdrawn",
                              kind=catalog_refusal(f"posting.role.landed_{kind}"),
                              amount=money_text(amounts[kind], currency), left=money_text(left, currency))
    unheld = [LANDED_ROLE_BY_KIND[kind] for kind, codes in parked.items() if not codes]
    acc = await resolve_many(session, company_id, unheld) if unheld else {}
    funded = funds_enabled(settings) and bill is not None
    posted = entry_lines([bill, *await _posted_landed_caps(session, company_id, doc_id)]) if funded else []
    funds = await _posted_line_funds(session, company_id, doc_id) if funded else {}
    doc = await session.get(Projection, {"company_id": company_id, "entity_id": doc_id}) if funded else None
    gross = line_gross(doc.state) if doc is not None else {}
    lines = []
    for kind, codes in parked.items():
        role = LANDED_ROLE_BY_KIND[kind]
        codes = codes or {acc[role]: _Dec(1)}
        order = sorted(codes)
        if not funded:
            lines += [(None, _line(code, role, credit=to_stored_float(share))) for code, share in
                      zip(order, allocate_pro_rata(amounts[kind], [codes[c] for c in order], currency)) if share]
            continue
        cells = {code: _held_by_fund(posted, lambda e, code=code: _net_key(settings, e)[0] == code) for code in order}
        room: dict[str | None, _Dec] = {}
        for on_code in cells.values():
            for fund, v in on_code.items():
                room[fund] = money_total((room.get(fund, _Dec(0)), v))
        fund_of = {n: funds.get(n + 1) if n is not None else None for n in drawn}
        wants: dict[str | None, _Dec] = {}
        # What each line still has to draw, the lines before no line.
        owed = {n: kinds[kind] for n, kinds in sorted(drawn.items(), key=lambda kv: (kv[0] is None, kv[0] or 0))
                if kinds.get(kind)}
        for n, amount in owed.items():
            wants[fund_of[n]] = money_total((wants.get(fund_of[n], _Dec(0)), amount))
        take = {fund: min(wants.get(fund, _Dec(0)), left) for fund, left in room.items()}
        spare = {fund: left - take[fund] for fund, left in room.items() if left > take[fund]}
        for fund, share in split_on_weights(spare, amounts[kind] - money_total(take.values()), currency):
            take[fund] = money_total((take[fund], share))
        # Per account and fund: what is given there, and what each line still holds of it.
        given = [[code, fund, share, _held_by_line(
                      posted, lambda e, at=(code, fund): _net_key(settings, e)[::2] == at, gross, currency)]
                 for fund, amount in sorted(take.items(), key=lambda kv: kv[0] or "")
                 for code, share in split_on_weights(
                     {code: by[fund] for code, by in cells.items() if fund in by}, amount, currency)]
        credits: dict[tuple, _Dec] = {}

        def credit(cell: list, n: int | None, named: int | None, part: _Dec) -> None:
            """``part`` of ``cell`` drawn by line ``n`` off what line ``named`` parked there."""
            if part > 0:
                key = (n, cell[0], cell[1], named)
                credits[key] = money_total((credits.get(key, _Dec(0)), part))
                owed[n] = money_net(owed[n], part)
                cell[2] = money_net(cell[2], part)
                if named in cell[3]:
                    cell[3][named] = money_net(cell[3][named], part)

        for cell in given:  # each line first takes what it parked itself, in its own fund
            for n in owed:
                if n is not None and fund_of[n] == cell[1]:
                    credit(cell, n, n + 1, min(owed[n], cell[2], cell[3].get(n + 1, _Dec(0))))
        for cell in given:  # then the rest of its fund, then what another fund gives for it
            for n in sorted(owed, key=lambda n: fund_of[n] != cell[1]):
                for named in sorted(cell[3], key=lambda m: (m - 1 in owed, m)):
                    credit(cell, n, named, min(owed[n], cell[2], cell[3][named]))
                credit(cell, n, n + 1 if n is not None and fund_of[n] == cell[1] else None, min(owed[n], cell[2]))
        for (n, code, fund, named), part in credits.items():
            lines += [(n, line) for line in _side_by_funds(
                [_line(code, role, credit=to_stored_float(part))],
                [(fund, part, {} if named is None else {named: 0})], funds, currency)]
    return lines


def _on_lot(settings: dict, e: Mapping) -> bool:
    """Whether a line of an entry that moves a bill's landed cost stands on a lot's inventory
    account: such an entry posts every other line for a role (clearing, shrinkage, cost of
    sales) and a lot's line for inventory or, on an account that never served it, for none
    (_lot_line)."""
    return set(line_roles(settings, e)) <= set(_LOT_ROLES)


def _as_booked(cell: tuple[str, int, str, tuple[int, ...]], amount: _Dec) -> tuple:
    """A part of _side_by_funds for ``amount`` of the landed cost a posted line holds as
    ``cell`` (_landed_cell), written as that cell and no other, so what is read of a cell is
    what is taken off it: in its fund, for the document lines it names, or for none where it
    names none (booked before the lines that paid were recorded), never for lines taken from
    the funds the document's lines carry now, and with the goods that took it (_took_landed)."""
    lot, index, fund, named = cell
    return (fund or None, amount, dict.fromkeys(named, 0) if named else None,
            _took_landed(index - 1 if index else None, lot))


def _landed_cell(e: Mapping) -> tuple[str, int, str, tuple[int, ...]]:
    """Whose landed cost a stock line of a bill's capitalisation holds, as that entry booked
    it: the lot its receipt put it on (``goods_lot``, "" where the entry names none: booked by
    a release that kept no such record), the document line whose goods took it (``goods_lines``,
    0 where the entry names none), the fund that paid for it ("" for no fund) and the lines
    that paid (``source_lines``)."""
    return (e.get("goods_lot") or "", (e.get("goods_lines") or [0])[0], e.get("fund_id") or "",
            tuple(e.get("source_lines") or ()))


async def _landed_on_lots(session, company_id, doc_id: str, settings: dict, **apart) -> dict:
    """What each fund holds on inventory accounts of the landed cost a bill's receipts
    capitalised: what those entries put there less what its goods sent back took off again
    (``cell=_landed_cell``: the same told apart by the goods that took it and who paid)."""
    rows = [*await _posted_landed_caps(session, company_id, doc_id),
            *await _landed_returns(session, company_id, doc_id)]
    return _held_by_fund(entry_lines(rows), lambda e: _on_lot(settings, e), **apart)


async def _landed_returns(session, company_id, doc_id: str) -> list[Projection]:
    """The posted entries by which a bill's goods sent back took landed cost off its lots and
    its standing capitalisation still answers for: those of the returns made since its
    capitalisation was last reversed (void_landed_capitalisation). That reversal took every
    lot's landed cost off stock and brought back what the returns before it had expensed, so
    those are settled and take nothing off what a later receipt capitalises. A return and a
    reversal are placed by when the entry first made for them was entered: an entry written
    again in its place (Change fund, a void undone) is the same return or reversal
    (_without_restores)."""
    from celerp.events.types import EventType
    from celerp.models.ledger import LedgerEntry

    returns = await _doc_auto_jes(session, company_id, doc_id, "landed-rtn:", posted=True)
    reversals = await _doc_auto_jes(session, company_id, doc_id, "landed-left:", posted=True)
    if not (returns and reversals):
        return returns
    first = {row.entity_id: _without_restores(row.entity_id) for row in (*returns, *reversals)}
    entered = dict((await session.execute(_select(LedgerEntry.entity_id, func.min(LedgerEntry.id)).where(
        LedgerEntry.company_id == company_id,
        LedgerEntry.entity_id.in_(sorted(set(first.values()))),
        LedgerEntry.event_type == EventType.ACC_JOURNAL_ENTRY_CREATED,
    ).group_by(LedgerEntry.entity_id))).all())
    reversed_at = max(entered[first[row.entity_id]] for row in reversals)
    return [row for row in returns if entered[first[row.entity_id]] > reversed_at]


async def create_for_landed_capitalisation(
    session, *, company_id, user_id, doc_id: str, landed_by_line: dict[int | None, dict[str, float]],
    kept_by_line: dict[int | None, dict[str, float]], receive_suffix: str,
    expensed: dict[int | None, dict[AccountRole, float]] | None = None,
) -> None:
    """Capitalise received landed cost from the clearing accounts into goods inventory on receipt:
    Dr the receiving lots' inventory accounts (``kept_by_line``: per bill line, by (account,
    lot that took it)) / Cr the clearing account
    the bill parked each kind in (``landed_by_line``). Balances by construction. The share of
    goods already gone when the bill is finalized after they came in is expensed instead, per
    role in ``expensed``. Each of the three is told per bill line (its index, None for no line).

    The bill posting (create_for_bill_conversion) parks freight/insurance/duty/non-recoverable-VAT in
    the clearing accounts; this draws the received portion down into inventory so that COGS, which
    relieves the item's full cost_total (base + landed), reconciles against the same account.
    Dated today in the company's timezone (entry_day). Where funds are on, each line's cost
    keeps the fund the line posted with: the clearing accounts give it up in that fund
    (_clearing_lines) and that line's lots and expense take it on in the same fund; what another
    fund gave for a line (_clearing_lines) that line's debits take on in the fund that gave it
    (_side_by_funds), each naming the line that paid in ``source_lines``, the line whose
    goods took it in ``goods_lines`` and the lot it went onto in ``goods_lot``: the record
    every later movement of that cost reads (_landed_cell).
    """
    currency = await company_currency(session, company_id)
    credits = {n: {kind: round_money(amt or 0, currency) for kind, amt in kinds.items()}
               for n, kinds in landed_by_line.items()}
    if money_total(v for kinds in credits.values() for v in kinds.values()) <= 0:
        return
    settings = await current_settings(session, company_id)
    expensed = expensed or {}
    roles = sorted({role for by in expensed.values() for role, amount in by.items() if amount}, key=lambda r: r.value)
    acc = await resolve_many(session, company_id, roles) if roles else {}

    def landed_debits(lines) -> list[dict]:
        """What the bill lines ``lines`` drew, on their lots' accounts and their expense."""
        def over(by_line: dict) -> dict:
            out: dict = {}
            for n in lines:
                for key, amount in (by_line.get(n) or {}).items():
                    out[key] = money_total((out.get(key, _Dec(0)), amount))
            return out

        total = money_total(over(credits).values())  # the debit is the sum of the rounded credits
        kept = over(kept_by_line)
        spent = {role: share for role, amount in over(expensed).items() if (share := round_money(amount, currency))}
        held = total - money_total(spent.values())
        if spent and not any(v > 0 for v in kept.values()):
            # Nothing left on hand: the unit of rounding goes with what was expensed.
            largest = max(spent, key=lambda r: (spent[r], r.value))
            spent[largest] = money_total((spent[largest], held))
        return [*(_inventory_lines(settings, held, kept, currency, debit=True) if held else []),
                *(_line(acc[role], role, debit=amount) for role, amount in sorted(spent.items()))]

    every = sorted({*credits, *kept_by_line, *expensed}, key=lambda n: (n is None, n or 0))
    drawn = await _clearing_lines(session, company_id, doc_id, settings, credits, currency)
    entries = landed_debits(every)
    if any("source_lines" in line for _, line in drawn):
        funds = await _posted_line_funds(session, company_id, doc_id)
        # Each debit names the line the clearing credit it takes on names.
        gave: dict[int | None, dict[tuple, _Dec]] = {}
        for n, line in drawn:
            source = (line.get("fund_id") or None, tuple(line["source_lines"]))
            gave.setdefault(n, {})[source] = money_total((gave.setdefault(n, {}).get(source, _Dec(0)), line["credit"]))
        parts = {n: [(fund, amount, dict.fromkeys(named, 0)) for (fund, named), amount in
                     sorted(by.items(), key=lambda kv: (kv[0][0] or "", kv[0][1]))] for n, by in gave.items()}
        # Each line's lots and expense take on what that line drew, as its credits name it. A
        # lot's line no line paid for names none, the cell what takes it off again writes
        # (_as_booked): on a stock account an empty list says nothing more (for_no_line).
        entries = [{**{k: v for k, v in line.items() if k != "source_lines" or v or not _on_lot(settings, line)},
                    **_took_landed(n)} for n in every if n in parts
                   for line in _side_by_funds(landed_debits([n]), parts[n], funds, currency)]
    entries += [line for _, line in drawn]
    await _emit_auto_posted_je(
        session,
        company_id=company_id,
        user_id=user_id,
        je_id=landed_cap_id(doc_id, receive_suffix), record_id=doc_id,
        idem_create=je_idempotency_key(doc_id, f"landed.cap:{receive_suffix}", "c"),
        idem_posted=je_idempotency_key(doc_id, f"landed.cap:{receive_suffix}", "p"),
        memo=f"Auto JE for {doc_id} landed-cost capitalisation",
        ts=await entry_day(session, company_id),
        entries=entries,
        metadata_={"trigger": "doc.landed_capitalised", "doc_id": doc_id},
    )


def _bill_debit_parts(doc: dict) -> list[tuple[int | AccountRole | str, _Dec]]:
    """What a bill's entry debits, in the document's currency: each line it charges for (by
    line index) at its amount less its share of the discount, the tax (on the input tax role,
    the pending input tax role for a cash-basis code, or the account a code names for itself),
    and the shipping."""
    currency = doc.get("currency", "USD")
    parts: list[tuple[int | AccountRole | str, _Dec]] = [
        (index, line_total - discount)
        for index, (line_total, discount, _tax) in enumerate(bill_line_charges(doc)) if line_total > 0]
    # Input VAT: debit the EFFECTIVE tax that create_doc rolled into `total` (line `taxes[].amount`
    # + doc_taxes), not a per-line `tax_rate` the structured-tax create path never sets.
    # A cash-basis code's tax waits on the pending input tax role, and a code naming its own
    # account (a perception paid) is debited there (_tax_by_target).
    tax_d = round_money(to_decimal(doc.get("tax", 0) or 0), currency) if doc.get("line_items") else _Dec(0)
    if tax_d > 0:
        parts += [(target or R.TAX_INPUT, a) for target, a in tax_parts(doc, R.TAX_INPUT_PENDING, tax_d)]
    # Doc-level shipping on a bill is inbound freight: debit the freight clearing account.
    shipping_d = round_money(doc.get("shipping", 0) or 0, currency)
    if shipping_d > 0:
        parts.append((R.LANDED_FREIGHT, shipping_d))
    return parts


def _base_debits(doc: dict, parts: list[tuple[object, _Dec]], base_total: float, rate,
                 base_currency: str) -> list[_Dec]:
    """AP is the bill total in base. The tax parts are the bill's tax in base (tax_in_base, as
    its return and a cash-basis release read it); every other debit is converted on its own,
    and the unit of rounding that leaves goes to the largest goods line (a line index) so the
    entry balances. Freight is booked exactly as converted, so freight clearing empties to the
    cent. Only a bill with no goods line puts it on its largest debit."""
    taxes = {target or R.TAX_INPUT: a for target, a in tax_in_base(doc, R.TAX_INPUT_PENDING, base_currency)}
    debits = [taxes[part] if not isinstance(part, int) and part in taxes
              else to_decimal(to_base(to_stored_float(a), rate, base_currency)) for part, a in parts]
    goods = [i for i, (part, _) in enumerate(parts) if isinstance(part, int)] or range(len(debits))
    largest = max(goods, key=lambda i: debits[i])
    debits[largest] = money_total((debits[largest], to_decimal(base_total) - money_total(debits)))
    return debits


def bill_line_base(doc: dict, base_currency: str) -> dict[int, _Dec]:
    """Line index -> what the bill's entry debits for the line in the books' currency: its
    amount less its share of the discount, converted as the entry converts it."""
    parts = _bill_debit_parts(doc)
    if not parts:
        return {}
    rate = require_doc_rate(doc, base_currency)
    total_d = round_money(doc.get("total", 0) or 0, doc.get("currency", "USD"))
    if money_total(a for _, a in parts) == total_d:
        debits = _base_debits(doc, parts, to_base(to_stored_float(total_d), rate, base_currency), rate, base_currency)
    else:  # a bill that does not add up is refused at finalize; each line converts on its own
        debits = [to_decimal(to_base(to_stored_float(a), rate, base_currency)) for _, a in parts]
    return {part: d for (part, _), d in zip(parts, debits) if isinstance(part, int)}


def bill_line_charges(doc: dict, kept: Callable[[dict], bool] | None = None) -> list[tuple[_Dec, _Dec, _Dec]]:
    """Per document line, what a bill charged for it in the document's currency: the line's
    amount without the tax its price holds (_amounts_before_tax), its share of the bill's
    discount and the tax on it. The discount is shared over the lines in proportion to those
    amounts, as the bill's entry books it (create_for_bill_conversion). Each line carries the tax computed on it, and tax the bill
    computed on its total is shared over the lines in proportion to what they cost after
    the discount. A line below 0 (a document allowance stated as its own line, in its VAT group)
    is part of the discount and keeps no tax: what its taxes take off goes to the lines charging
    the same tax (code and rate), in proportion to what that tax charges them, so each tax's sum
    stays and no line's tax goes below 0. With ``kept`` the tax is only what the charged codes it keeps charge (such as
    cash_basis_charged: the part the bill booked as pending, _tax_by_target), shared the same way."""
    currency = doc.get("currency", "USD")
    items = doc.get("line_items") or []
    amounts = _amounts_before_tax(doc, [require_line_amount(li, currency) for li in items], currency)
    gross = [max(amount, _Dec(0)) for amount in amounts]
    goods = money_total(gross)
    tax = round_money(to_decimal(doc.get("tax", 0) or 0), currency) if items else _Dec(0)
    discount = (goods + tax + round_money(doc.get("shipping", 0) or 0, currency)
                - round_money(doc.get("total", 0) or 0, currency))
    discounts = (allocate_pro_rata(discount, gross, currency) if 0 < discount <= goods
                 else [_Dec(0)] * len(items))

    def counted(t: dict) -> bool:
        return charged(t) and (kept is None or kept(t))
    if kept is not None and items:
        tax = round_money(money_total(t.get("amount") or 0 for taxes in doc_tax_lists(doc)
                                      for t in tax_entries(taxes) if counted(t)), currency)
    held: list[dict[tuple, _Dec]] = []
    for li in items:
        by_tax: dict[tuple, _Dec] = {}
        for t in tax_entries(li.get("taxes")):
            if counted(t):
                key = (t.get("code_id") or t.get("code"), to_decimal(t.get("rate") or 0))
                by_tax[key] = money_total((by_tax.get(key, _Dec(0)), to_decimal(t.get("amount") or 0)))
        held.append(by_tax)
    # A tax charged from a bare rate has no snapshot to read: it counts where the document's
    # stated tax holds it, and is never in the part ``kept`` picks.
    bare = bare_rate_taxes(doc, currency) if kept is None else []
    if money_total(bare) <= tax - money_total(amount for by_tax in held for amount in by_tax.values()):
        for by_tax, li, amount in zip(held, items, bare):
            if amount:
                by_tax[(None, to_decimal(li["tax_rate"]))] = amount
    for n, amount in enumerate(amounts):
        for key, tax_off in (held[n].items() if amount < 0 else ()):
            into = [m for m in range(len(items)) if gross[m] > 0 and held[m].get(key)]
            if into:
                for m, share in zip(into, allocate_pro_rata(tax_off, [abs(held[m][key]) for m in into], currency)):
                    held[m][key] = money_total((held[m][key], share))
                held[n][key] = _Dec(0)
    taxes = [round_money(money_total(by_tax.values()), currency) for by_tax in held]
    net = [g - d for g, d in zip(gross, discounts)]
    rest = tax - money_total(taxes)
    if rest and money_total(net) > 0:
        taxes = [t + share for t, share in zip(taxes, allocate_pro_rata(rest, net, currency))]
    return list(zip(gross, discounts, taxes))


def line_gross(doc: dict) -> dict[int, _Dec]:
    """Per document line (numbered from 1), the amount a bill charged for it (bill_line_charges):
    the shares by which Change fund splits a posted leg that several lines stand behind."""
    return {n: amount for n, (amount, _, _) in enumerate(bill_line_charges(doc), 1)}


async def _sum_lines(session, company_id, prefix: str, settings: dict, sides: dict[str, str]) -> dict[str, _Dec]:
    """Per role in ``sides``, what the posted entries whose id starts with ``prefix`` put on
    lines of that role, on the side named (debit or credit)."""
    out = {role: _Dec(0) for role in sides}
    for row in (await session.execute(_select(Projection).where(
            Projection.company_id == company_id,
            Projection.entity_type == "journal_entry",
            Projection.entity_id.startswith(prefix, autoescape=True),
    ))).scalars().all():
        if row.state.get("status") != "posted":
            continue
        for e in row.state.get("entries") or []:
            for role in set(sides).intersection(line_roles(settings, e)):
                out[role] = money_total((out[role], to_decimal(e.get(sides[role]) or 0)))
    return out


async def lot_restatements(session, company_id, lot_id: str) -> tuple[dict[str, _Dec], dict[str, _Dec]]:
    """What corrections to a lot's cost booked while it was on hand (lot_origin.book_value_change),
    per account they were booked on: the increases, booked to stock gains, and the decreases,
    booked to stock shrinkage."""
    settings = await current_settings(session, company_id)
    raised: dict[str, _Dec] = {}
    lowered: dict[str, _Dec] = {}
    for e in entry_lines(await _doc_auto_jes(session, company_id, lot_id, "value-changed:", posted=True)):
        code, roles, _ = _net_key(settings, e)
        for role, amount, booked in ((R.STOCK_GAIN, e.get("credit"), raised), (R.STOCK_SHRINKAGE, e.get("debit"), lowered)):
            if str(role) in roles and to_decimal(amount or 0):
                booked[code] = money_total((booked.get(code, _Dec(0)), to_decimal(amount)))
    return dict(sorted(raised.items())), dict(sorted(lowered.items()))


@dataclass(frozen=True)
class BillOwed:
    """What a bill owes, for taking returns off it. In its own currency: its ``total``, the
    tax ``withheld`` on it, what it owes (``whole``, doc_balance.amount_due) and what earlier
    returns already took off that (``credited``). In the company's: what it put on accounts
    payable (``base``) and on withheld tax payable (``withheld_base``)."""

    currency: str
    total: _Dec
    withheld: _Dec
    whole: _Dec
    base: _Dec
    withheld_base: _Dec
    credited: _Dec

    @classmethod
    def of(cls, state: dict, rate, base_currency: str) -> "BillOwed":
        currency = str(state.get("currency") or base_currency)
        total = round_money(state.get("total", 0) or 0, currency)
        withheld = round_money(state.get("withheld") or 0, currency)
        kept = to_decimal(to_base(withheld, rate, base_currency))
        return cls(currency=currency, total=total, withheld=withheld, whole=total - withheld,
                   base=to_decimal(to_base(total, rate, base_currency)) - kept, withheld_base=kept,
                   credited=to_decimal(state.get("returned_credit") or 0))

    def kept(self, charged: _Dec) -> _Dec:
        """The tax withheld on ``charged`` of the bill's total, in its own currency: the same
        share of what the bill withheld. The bill owes the rest of ``charged``."""
        return booked_shares([Booked(self.withheld, self.total)], [charged], self.currency)[0] if self.withheld else _Dec(0)


@dataclass(frozen=True)
class ReturnCharges:
    """What a supplier return takes off a bill beyond the goods' own cost, in the company's
    currency. ``rate`` and ``currency`` are the document's exchange rate and currency. ``tax`` is
    the tax the bill booked on the goods, per document line (0-based index; None for goods no
    one line stands behind); ``pending`` the part of it on cash-basis codes, which the bill booked
    as pending input tax, per line the same way. ``settles`` is set on the return that sends back the
    last of the bill's goods: what all its returns together take off accounts payable, input
    tax (``tax``, of it ``pending`` pending) and withheld tax payable. ``owed`` is set for a bill (BillOwed)."""

    rate: _Dec
    currency: str
    tax: dict = field(default_factory=dict)
    pending: dict = field(default_factory=dict)
    settles: dict | None = None
    owed: BillOwed | None = None


def _return_difference(gain: _Dec, difference: _Dec, shrinkage: _Dec = _Dec(0)) -> dict[AccountRole, _Dec]:
    """Debits (negative: credits) to stock gains and stock shrinkage for goods sent back to a
    supplier (R09). ``gain`` and ``shrinkage`` are set amounts on each; ``difference`` is what
    the goods gave up beyond what the supplier credits for them: a shortfall (positive) is a
    shrinkage loss, an excess credit (negative) a stock gain."""
    return {R.STOCK_GAIN: gain + min(difference, _Dec(0)), R.STOCK_SHRINKAGE: shrinkage + max(difference, _Dec(0))}


def _return_difference_lines(settings: dict, acc: dict, held: dict[AccountRole, _Dec],
                             back: dict[AccountRole, dict[str, _Dec]] | None = None) -> list[dict]:
    """The stock gain and shrinkage lines of goods sent back: ``held`` (_return_difference) on the
    accounts ``acc`` maps each role to today, and ``back`` (debits per role and account) on the
    accounts a correction to the goods' cost was booked on, one line per role and account."""
    net: dict[tuple[AccountRole, str], _Dec] = {}
    for role, code, amt in [*((role, acc[role], amt) for role, amt in held.items() if amt),
                            *((role, code, amt) for role, by in (back or {}).items() for code, amt in by.items())]:
        net[role, code] = money_total((net.get((role, code), _Dec(0)), amt))
    return [_origin_line(settings, code, role, debit=max(amt, _Dec(0)), credit=max(-amt, _Dec(0)))
            for (role, code), amt in net.items() if amt]


async def create_for_supplier_return(
    session, *, company_id, user_id, doc_id: str, return_key: str, goods: dict[AccountRole | str, float],
    billed: dict[AccountRole | str, float], charges: ReturnCharges, gain: dict[str, _Dec], loss: dict[str, _Dec],
    landed_by_account: dict[str, _Dec],
    landed_lines: Mapping[tuple[int | None, str], Mapping[str, _Dec]],
    landed_counted: Collection[tuple[int | None, str]],
) -> _Dec:
    """Goods sent back to the supplier come off accounts payable at what the document charged
    for them, less the tax a bill withheld on that, which comes back off withheld tax payable.
    Returns what the return takes off what the document owes, in the document's currency.

    ``goods`` is what the goods carried and ``billed`` what the document charged for them after
    its discount, both keyed by the inventory account of the lot the goods leave, or by the role
    goods not held in stock were received to; ``billed`` holds it per document line (0-based
    index; None for goods no one line stands behind). Dr AP / Cr goods at what the document charged
    / Cr input tax for the tax it booked on them (``charges``), AP on
    the account the document recognized its payable on. The return that sends back the last of
    the goods takes what the earlier returns left, so accounts payable and input tax hold
    nothing more for the goods once all of them have gone back, and never moves what the goods
    took off stock. Goods leave stock at what they carried, which may differ from what was
    charged, in an entry of its own that a void or revert of the document leaves standing, as
    the goods it values are gone. A difference that comes from corrections to the lot's cost
    after the goods came in goes back through the accounts the corrections were booked to
    (lot_origin.book_lot_value): ``gain`` off stock gains, ``loss`` back onto stock shrinkage,
    each per account the correction was booked on (lot_restatements), with no fund, as it was booked.
    Any other difference is classified (_return_difference_lines): a supplier credit beyond
    what the goods carried is a stock gain, goods carrying more than the credit a shrinkage
    loss; cost of sales already recognised never moves. Landed
    cost the goods carried (``landed_by_account``: what each inventory account's lots gave up
    beyond the goods cost, to the cent, either sign), the bill's shipping among it, is a cost of
    goods that are gone: it is expensed to stock shrinkage off the lots' inventory accounts,
    each lot's part (``landed_lines``: the same by the line the goods came from and the lot
    their receipt put them on; ``landed_counted``: those of them that are goods named by
    their lot, for a line they count against) on the funds that paid for it and for the lines that paid, as
    the capitalisation onto that lot booked them (_landed_cell), as far as that left so much
    there (_landed_on_lots); the rest, which a release that named no lot put there on no
    fund, on no fund.
    The bill still owes it. All are dated today in the company's timezone (entry_day).

    A bill in another currency owes in that currency, so accounts payable must follow what
    it still owes there. Each return takes off it what the goods charged in the bill's
    currency, to the cent, and off accounts payable that part of what the bill put there
    (received_share, so the parts add up to the whole); where that differs from the goods
    and tax at the company's figures, the difference is an exchange difference. The return
    of the last goods takes exactly what is left and reverses the earlier differences.

    Where funds are on, the entry copies the funds the lines behind it posted with (rule V,
    _posted_line_funds): goods and tax by the lines they come from, any difference by the goods,
    accounts payable balancing each fund (fund_legs); goods no one line stands behind carry none."""
    currency = await company_currency(session, company_id)
    settings = await current_settings(session, company_id)
    day = await entry_day(session, company_id)
    rounded = {key: round_money(money_total(billed[key].values()), currency) for key in goods}
    revalued = {key: round_money(amount or 0, currency) - rounded[key] for key, amount in goods.items()}
    revalued = {key: change for key, change in revalued.items() if change}
    change = money_total(revalued.values())
    back = {R.STOCK_GAIN: {code: round_money(v, currency) for code, v in sorted(gain.items())},
            R.STOCK_SHRINKAGE: {code: -round_money(v, currency) for code, v in sorted(loss.items())}}
    # Debits to stock gains and stock shrinkage that balance the goods leaving at what they carried:
    # the corrections come back where they were booked, any other difference is new.
    held = _return_difference(_Dec(0), change - money_total(v for by in back.values() for v in by.values()))
    if revalued or any(held.values()) or any(v for by in back.values() for v in by.values()):
        acc = await resolve_many(session, company_id, [role for role, amt in held.items() if amt])

        def _goods_line(key, debit=0.0, credit=0.0) -> dict:
            return (_line(acc[key], key, debit=debit, credit=credit) if isinstance(key, AccountRole)
                    else _lot_line(settings, key, debit=debit, credit=credit))

        if any(isinstance(key, AccountRole) for key in revalued):
            acc.update(await resolve_many(session, company_id, [k for k in revalued if isinstance(k, AccountRole)]))
        await _emit_auto_posted_je(
            session,
            company_id=company_id,
            user_id=user_id,
            je_id=f"je:auto:{doc_id}:rtn-value:{return_key}", record_id=doc_id,
            idem_create=je_idempotency_key(doc_id, f"items.returned.value:{return_key}", "c"),
            idem_posted=je_idempotency_key(doc_id, f"items.returned.value:{return_key}", "p"),
            memo=f"Auto JE for {doc_id} corrected cost of goods returned to supplier",
            ts=day,
            entries=[
                *_return_difference_lines(settings, acc, held, back),
                *(_goods_line(key, credit=max(c, _Dec(0)), debit=max(-c, _Dec(0)))
                  for key, c in revalued.items()),
            ],
            metadata_={"trigger": "doc.items_returned", "doc_id": doc_id},
        )
    credits = dict(rounded)
    tax_d = round_money(money_total(charges.tax.values()), currency)
    pending_d = round_money(money_total(charges.pending.values()), currency)
    settled: dict = {}
    if charges.settles is not None:
        # The last goods back take what the earlier returns left, so the bill's goods and
        # their tax come off accounts payable and input tax exactly. The goods still leave
        # stock at what was charged for them: what the bill's whole charge comes to beyond
        # that is classified, never spread over the stock.
        earlier = await _sum_lines(session, company_id, f"je:auto:{doc_id}:rtn:", settings,
                                   {R.PAYABLE.value: "debit", R.TAX_INPUT.value: "credit",
                                    R.TAX_INPUT_PENDING.value: "credit", R.TAX_WITHHELD_PAYABLE.value: "debit",
                                    R.FX_GAIN.value: "credit", R.FX_LOSS.value: "debit"})
        payable = round_money(charges.settles["payable"], currency) - earlier[R.PAYABLE.value]
        pending_d = round_money(charges.settles["pending"], currency) - earlier[R.TAX_INPUT_PENDING.value]
        tax_d = (round_money(charges.settles["tax"], currency) - earlier[R.TAX_INPUT.value]
                 - earlier[R.TAX_INPUT_PENDING.value])
        kept_d = round_money(charges.settles["withheld"], currency) - earlier[R.TAX_WITHHELD_PAYABLE.value]
        exchanged = earlier[R.FX_GAIN.value] - earlier[R.FX_LOSS.value]
        taken_off = payable + kept_d - tax_d + exchanged
        settled = _return_difference(_Dec(0), money_total(credits.values()) - taken_off)
    goods_d = money_total(credits.values()) - money_total(settled.values())
    payable_d = goods_d + tax_d
    taken = round_money(payable_d / charges.rate, charges.currency)
    if charges.settles is not None:
        payable_d = payable
    elif (owed := charges.owed) is not None and owed.whole > 0:
        # The bill owes what it charged less the tax withheld on that: the return takes that
        # part of what the bill put on accounts payable, and the withheld tax at the bill's rate.
        # A bill that charged nothing owes nothing, so there is no share of it to take.
        kept = owed.kept(taken)
        taken -= kept
        kept_d = to_decimal(to_base(kept, charges.rate, currency))
        payable_d = received_share(owed.base, owed.credited, owed.credited + taken, owed.whole, currency)
    else:
        kept_d = _Dec(0)
    if payable_d or goods_d or tax_d:
        roles = [k for k, amt in credits.items() if amt and isinstance(k, AccountRole)]
        acc = await resolve_many(session, company_id, [*roles, *([R.TAX_WITHHELD_PAYABLE] if kept_d else []),
                                                       *(role for role, amt in settled.items() if amt)])
        ap_line = await _payable_line(session, company_id, doc_id, settings, debit=payable_d)
        kept_lines = _return_difference_lines(settings, acc, {R.TAX_WITHHELD_PAYABLE: kept_d})
        goods_lines = [_line(acc[k], k, credit=amt) if isinstance(k, AccountRole)
                       else _lot_line(settings, k, credit=amt)
                       for k, amt in credits.items() if amt]
        difference_lines = _return_difference_lines(settings, acc, settled)
        # The tax of the goods on a cash-basis code comes off where the bill left it pending; the
        # settle after the return then keeps pending the share of what the bill still owes.
        # Each cash-basis code's tax comes off pending for that code and the account it is due on
        # (due_tags).
        legs = await held_legs(session, company_id, doc_id, "debit_note")
        tax_parts: list[tuple[dict, list[dict]]] = []  # (the lines behind it, by line; its lines)
        if round_money(tax_d - pending_d, currency):
            behind = {n: money_net(t, charges.pending.get(n, 0)) for n, t in charges.tax.items()}
            for code, part in split_on_weights(await booked_role_weights(session, company_id, legs, R.TAX_INPUT),
                                               tax_d - pending_d, currency):
                tax_parts += _by_doc_line(behind, _origin_line(settings, code, R.TAX_INPUT, credit=part), currency)
        if round_money(pending_d, currency):
            held_on = await booked_role_weights(session, company_id, legs, R.TAX_INPUT_PENDING)
            for held, (amount, behind) in (await _returned_pending(session, company_id, doc_id, charges, pending_d,
                                                                   currency)).items():
                tax_parts.append((behind, [{**_origin_line(settings, code, R.TAX_INPUT_PENDING, credit=part),
                                            **due_tags(held)}
                                           for code, part in split_on_weights(held_on, amount, currency)]))
        tax_lines = [line for _, lines in tax_parts for line in lines]
        entries = await _with_fx_difference(session, company_id, [ap_line, *kept_lines, *goods_lines, *difference_lines, *tax_lines])
        if funds_enabled(settings):
            def _basis(by_line: dict) -> dict:  # fund_legs numbers lines from 1; 0 names no line
                return {(n + 1 if n is not None else 0): v for n, v in by_line.items()}

            every = _basis({n: money_total(by[n] for by in billed.values() if n in by)
                            for n in {n for by in billed.values() for n in by}})
            bases = [CONTROL, *([every] * len(kept_lines)), *(_basis(billed[k]) for k, amt in credits.items() if amt),
                     *([every] * len(difference_lines)),
                     *(_basis(behind) for behind, lines in tax_parts for _ in lines)]
            entries = fund_legs(entries, [*bases, *([every] * (len(entries) - len(bases)))],
                                await _posted_line_funds(session, company_id, doc_id), None, currency)
        await _emit_auto_posted_je(
            session,
            company_id=company_id,
            user_id=user_id,
            je_id=f"je:auto:{doc_id}:rtn:{return_key}", record_id=doc_id,
            idem_create=je_idempotency_key(doc_id, f"items.returned:{return_key}", "c"),
            idem_posted=je_idempotency_key(doc_id, f"items.returned:{return_key}", "p"),
            memo=f"Auto JE for {doc_id} goods returned to supplier",
            ts=day,
            entries=entries,
            metadata_={"trigger": "doc.items_returned", "doc_id": doc_id},
        )
    landed = {code: round_money(v, currency) for code, v in sorted(landed_by_account.items())}
    landed_total = money_total(landed.values())
    if any(landed.values()):
        acc = await resolve_many(session, company_id, [R.STOCK_SHRINKAGE])

        def leaving(by_account: Mapping[str, _Dec]) -> list[dict]:
            total = money_total(by_account.values())
            return [*([_line(acc[R.STOCK_SHRINKAGE], R.STOCK_SHRINKAGE, debit=max(total, _Dec(0)),
                             credit=max(-total, _Dec(0)))] if total else []),
                    *(_lot_line(settings, code, debit=max(-v, _Dec(0)), credit=max(v, _Dec(0)))
                      for code, v in by_account.items() if v)]

        entries = leaving(landed)
        if funds_enabled(settings):
            cells = await _landed_on_lots(session, company_id, doc_id, settings, cell=_landed_cell)
            funds = await _posted_line_funds(session, company_id, doc_id)
            # Each lot's goods take their landed cost off stock on the funds that paid for it
            # and for the lines that paid, as the capitalisation that put it on that lot booked
            # it (_landed_cell), by what each still holds there: the cells of the line whose
            # goods go back or, named by the lot, count against (document_lines.take_off_lines),
            # every cell of the lot only where its goods can be told from no line. What the
            # lot's own record does not hold was capitalised by a release that booked it on no
            # fund and named no lot, so it comes off no fund: never off what another lot's
            # record holds.
            weights: dict[str, dict[tuple[int | None, str], _Dec]] = {}
            for of, by_account in landed_lines.items():
                for code, v in by_account.items():
                    weights.setdefault(code, {})[of] = v
            # A lot that gives up less than its goods were billed takes nothing off: that
            # amount goes back onto its account as it stands, on no fund and for no line, and
            # the lots that do give up landed cost there share the rest, each on its own record.
            by_lot: dict[tuple[int | None, str], dict[str, _Dec]] = {}
            unrecorded: dict[str, _Dec] = {}
            for code, v in landed.items():
                gave = {of: w for of, w in weights.get(code, {}).items() if w > 0}
                back = money_total(round_money(w, currency) for w in weights.get(code, {}).values() if w < 0)
                if gave and v - back > 0:
                    for of, part in split_on_weights(gave, v - back, currency):
                        if part:
                            by_lot.setdefault(of, {})[code] = part
                    v = back
                if v:
                    unrecorded[code] = v
            paid: dict[tuple[int | None, str], list[tuple]] = {}
            booked = {cell[:2] for cell in _held_by_fund(
                entry_lines(await _posted_landed_caps(session, company_id, doc_id)),
                lambda e: _on_lot(settings, e), cell=_landed_cell)}
            in_order = sorted(by_lot.items(), key=lambda kv: (kv[0][0] is None, kv[0][0] or 0, kv[0][1]))
            for of, part in in_order:
                # The line's own cells give first. Where they hold less than the goods now
                # take, the lot's other cells give the rest, each written as the cell it is:
                # for goods named by their lot and counted against the line
                # (``landed_counted``), which take the lot's cost per unit whatever the line
                # paid of it, and for a line the lot was booked cells for (goods named by the
                # lot took them); never for a line named whose goods no cell was booked for.
                need = money_total(part.values())
                paid[of] = []
                for mine in (True, False) if of in landed_counted or (of[1], (of[0] or 0) + 1) in booked else (True,):
                    own = {key: v for key, v in cells.items() if key[0] == of[1] and v > 0 and mine == (
                        of[0] is None or key[1] in (0, of[0] + 1))}
                    give = min(need, money_total(own.values()))
                    for key, share in split_on_weights(own, give, currency) if give else ():
                        if share:
                            paid[of].append(_as_booked(key, share))
                            cells[key] = money_net(cells[key], share)
                    need = money_net(need, give)
                if need:
                    paid[of].append(_as_booked((of[1], 0 if of[0] is None else of[0] + 1, "", ()), need))
            if paid:
                entries = [*(line for of, part in in_order
                             for side in SIDES if (lines := [e for e in leaving(part) if e.get(side)])
                             for line in _side_by_funds(lines, paid[of], funds, currency)),
                           *leaving(unrecorded)]
        await _emit_auto_posted_je(
            session,
            company_id=company_id,
            user_id=user_id,
            je_id=f"je:auto:{doc_id}:landed-rtn:{return_key}", record_id=doc_id,
            idem_create=je_idempotency_key(doc_id, f"landed.returned:{return_key}", "c"),
            idem_posted=je_idempotency_key(doc_id, f"landed.returned:{return_key}", "p"),
            memo=f"Auto JE for {doc_id} landed cost of goods returned to supplier",
            ts=day,
            entries=entries,
            metadata_={"trigger": "doc.items_returned", "doc_id": doc_id},
        )
    return taken


async def _returned_pending(session, company_id, doc_id: str, charges: ReturnCharges, pending_d: _Dec,
                            currency: str) -> dict[tuple[str | None, str], tuple[_Dec, dict]]:
    """A supplier return's cash-basis tax ``pending_d`` by the code it is held for and the account
    it is due on (held_for; the code's own account, else the input tax account), with what of it
    each returned line carries (by line, as ``charges.pending``). Each line's share
    (``charges.pending``) splits by the cash-basis tax the bill charged on that line per code
    (pending_line_tax; goods no one line stands behind by every line's); the return of the last
    goods takes what the bill's entries still hold pending for each code (cash_basis.issued), so
    every code empties to the cent."""
    from celerp.services import cash_basis
    row = await session.get(Projection, {"company_id": company_id, "entity_id": doc_id})
    state = row.state or {}
    acc = await resolve_many(session, company_id, [R.TAX_INPUT])
    on_line: dict[int | None, dict[tuple[str | None, str], _Dec]] = {}
    for target, taxes in pending_line_tax(state, R.TAX_INPUT_PENDING).items():
        held = (target.code, target.due or acc[R.TAX_INPUT])
        for n, tax in enumerate(taxes):
            for key in (n, None):
                cell = on_line.setdefault(key, {})
                cell[held] = money_total((cell.get(held, _Dec(0)), tax))
    behind: dict[tuple[str | None, str], dict] = {}
    for n, share in charges.pending.items():
        weights = {a: w for a, w in sorted(on_line.get(n, {}).items(), key=lambda kv: str(kv[0])) if w > 0}
        for account, part in zip(weights, allocate_pro_rata(share, list(weights.values()), currency) if share and weights else []):
            behind.setdefault(account, {})[n] = part
    if charges.settles is not None:
        stands = {a: v for a, v in sorted((await cash_basis.issued(session, company_id, doc_id, state)).items(),
                                          key=lambda kv: str(kv[0])) if v > 0}
    else:
        stands = {a: money_total(by.values()) for a, by in sorted(behind.items(), key=lambda kv: str(kv[0]))}
    if not stands:
        return {}
    return {a: (part, behind.get(a, {})) for a, part in zip(stands, allocate_pro_rata(
        pending_d, list(stands.values()), currency)) if part}


async def reverse_return_charges(session, *, company_id, user_id, doc_id: str, revert_count: int) -> None:
    """A bill going back to its purchase order leaves its returns to the supplier with the order
    (void_for_doc_finalized, goods_movements=False): the goods they took off stock stay off,
    against the payable the order's receipts booked. The input tax and withheld tax they took
    off and the exchange difference they booked belong to the bill, so they reverse with it, against
    accounts payable, in one entry per revert (their cash-basis tax back onto pending input tax,
    where they took it from). Finalizing the bill again voids that entry
    (restore_return_charges), so the returns take off what they did before. Each leg copies the
    fund of the legs it reverses (rule V), and accounts payable balances each fund."""
    settings = await current_settings(session, company_id)
    charged = {R.TAX_INPUT.value, R.TAX_INPUT_PENDING.value, R.TAX_WITHHELD_PAYABLE.value, R.FX_GAIN.value,
               R.FX_LOSS.value}
    # (account, role, fund, what a pending line holds tax for: held_for, the document line it took tax
    # back from: DOC_LINE) -> what reverses, debit positive
    back: dict[tuple[str, str, str | None, tuple[str | None, str | None], int | None], _Dec] = {}
    for row in (await session.execute(_select(Projection).where(
            Projection.company_id == company_id,
            Projection.entity_type == "journal_entry",
            Projection.entity_id.startswith(f"je:auto:{doc_id}:rtn:", autoescape=True),
    ))).scalars().all():
        if row.state.get("status") != "posted":
            continue
        for e in row.state.get("entries") or []:
            for role in charged.intersection(line_roles(settings, e)):
                key = (e["account"], role, e.get("fund_id") or None, held_for(e), e.get(DOC_LINE))
                back[key] = money_total((back.get(key, _Dec(0)), money_net(e.get("credit"), e.get("debit"))))
    back = {key: amount for key, amount in sorted(back.items(), key=lambda kv: (*kv[0][:2], kv[0][2] or "", str(kv[0][3]), str(kv[0][4])))
            if amount}
    if not back:
        return
    owed: dict[str | None, _Dec] = {}
    for (_, _, fund, _, _), amount in back.items():
        owed[fund] = money_total((owed.get(fund, _Dec(0)), amount))
    payable = await _payable_line(session, company_id, doc_id, settings)
    legs = [*((fund, {**_line(code, role, debit=max(v, _Dec(0)), credit=max(-v, _Dec(0))), **due_tags(held),
                       **doc_line_tag(line)})
              for (code, role, fund, held, line), v in back.items()),
            *((fund, {**payable, "debit": max(-total, _Dec(0)), "credit": max(total, _Dec(0))})
              for fund, total in owed.items() if total)]
    await _emit_auto_posted_je(
        session,
        company_id=company_id,
        user_id=user_id,
        je_id=f"je:auto:{doc_id}:rtn-bill:{revert_count}", record_id=doc_id,
        idem_create=je_idempotency_key(doc_id, f"items.returned.bill:{revert_count}", "c"),
        idem_posted=je_idempotency_key(doc_id, f"items.returned.bill:{revert_count}", "p"),
        memo=f"Auto JE for {doc_id} tax and exchange difference of its returns, reversed with the bill",
        ts=await entry_day(session, company_id),
        entries=fund_legs([line for _, line in legs], [Funded(fund, {}) for fund, _ in legs], {}, None,
                          await company_currency(session, company_id)),
        metadata_={"trigger": "doc.reverted_to_draft", "doc_id": doc_id},
    )


async def restore_return_charges(session, *, company_id, user_id, doc_id: str, revert_count: int) -> None:
    """Void the entries that reversed a bill's returns' tax and exchange difference when it went
    back to its order (reverse_return_charges), as the bill is finalized again."""
    for row in (await session.execute(_select(Projection).where(
            Projection.company_id == company_id,
            Projection.entity_type == "journal_entry",
            Projection.entity_id.startswith(f"je:auto:{doc_id}:rtn-bill:", autoescape=True),
    ))).scalars().all():
        await _void_je_if_posted(
            session, company_id=company_id, user_id=user_id, doc_id=doc_id, je_id=row.entity_id,
            idem_key=f"{row.entity_id}:void:fin:{revert_count}", reason=f"Restored: {doc_id} finalized again",
            trigger="doc.finalized",
        )


async def _bill_line_target(session, company_id, li: dict):
    """What a bill line debits: the account chosen on the line, the role for what it brings
    in (inventory for stock, general expense for anything else), or, for a landed charge on
    an account of its own, that account posted for the charge's role."""
    # receive_as overrides SKU-based account selection for bills.
    receive_as = (li.get("receive_as") or "").strip().lower()
    landed_role = await landed_role_for_line(session, company_id, li)
    if li.get("account_code"):
        # A landed charge posted to a clearing account of its own clears from there.
        return ((li["account_code"], landed_role) if landed_role and landed_role.value in _LANDED_ROLES
                else li["account_code"])
    if receive_as == "expense":
        return R.GENERAL_EXPENSE
    if receive_as == "asset":
        return R.FIXED_ASSETS
    if landed_role:
        # Landed-cost charge (freight/insurance/duty/import_vat): clearing or input tax.
        return landed_role
    return R.INVENTORY_PURCHASED if bill_line_kind(li) == "stock" else R.GENERAL_EXPENSE


def _bill_debit_line(acc: dict, target, amount: float) -> dict:
    """The debit line for a bill line's target (see _bill_line_target, _tax_by_target); ``acc``
    resolves roles."""
    if isinstance(target, Pending):
        return {**_line(acc[target.role], target.role, debit=amount), **due_tag(target, acc[R.TAX_INPUT])}
    if isinstance(target, AccountRole):
        return _line(acc[target], target, debit=amount)
    if isinstance(target, tuple):
        return _line(*target, debit=amount)
    return {"account": target, "debit": amount, "credit": 0.0}


async def _undo_books_unclear(session, company_id, lot: str) -> HTTPException:
    """The refusal of a receipt undo whose value the books do not place on one account."""
    row = await session.get(Projection, {"company_id": company_id, "entity_id": lot})
    return refused(409, "docs.undo_receipt_books_unclear", sku=((row.state if row else None) or {}).get("sku") or lot)


async def create_for_receipt_undone(
    session, *, company_id, user_id, doc_id: str, undo_key: str, lots: list[tuple[str, str, int, dict, float]],
) -> None:
    """Undoing a bill's receipts takes goods its purchase order receipts added to lots on hand
    off those lots. Their receipt entries booked them on the lots' inventory accounts, and the
    bill booked only what those entries had not; the goods' value now moves to the account the
    bill books their line on, as on a bill finalized before its goods came in. A line the bill
    books outside the lots' accounts took them off when the bill netted its receipts, so it
    moves nothing here. Accounts payable is untouched: the bill still owes for them.

    ``lots`` holds (the lot, its inventory account, the bill line's index and the line, the cost
    taken off the lot) per receipt undone. The value comes off the account the lot stands on
    today: a move of the lot to another inventory account took the receipt's value along, so
    what the receipt entries booked is read over every account the lot stood on since the
    document first added to it (left_since_added). No more moves than those entries left
    booked there, so receipts no entry booked move nothing and an undo already accounted for
    posts nothing. Each move copies the fund the line posted with (rule V, _posted_line_funds)
    and comes off what that fund still holds on those accounts. A line's role goes on the
    account the bill's standing entry booked that role on (rule V), whatever the role maps to
    today; a role that entry never booked (its receipts covered the line whole) takes the
    account it maps to now.

    Refused whole (docs.undo_receipt_books_unclear) where the books cannot say which account
    to use: the bill's standing entry holds a line's role on several accounts, or the receipt
    entries hold the goods' value on an account the lot never stood on.
    """
    settings = await current_settings(session, company_id)
    booked: dict[tuple[str, str | None], _Dec] = {}
    for (code, roles, fund), amount in (await _doc_receipt_booked(session, company_id, doc_id, settings)).items():
        if set(roles) <= set(_LOT_ROLES):
            booked[code, fund] = money_total((booked.get((code, fund), _Dec(0)), amount))
    line_fund = await _posted_line_funds(session, company_id, doc_id)
    currency = await company_currency(session, company_id)
    standing = [row for row in await _doc_bill_recognition_jes(session, company_id, doc_id)
                if (row.state or {}).get("status") == "posted"]
    credits: dict[tuple[str, str | None], _Dec] = {}
    debits: dict = {}
    acc: dict = {}
    left = await left_since_added(session, company_id, doc_id, [lot for lot, *_ in lots])
    # Per fund: what a receipt's cost was not found for, the first such lot, and every account looked on.
    short: dict[str | None, _Dec] = {}
    unclear: dict[str | None, str] = {}
    looked: set[str] = set()
    for lot, code, index, li, cost in lots:
        target = await _bill_line_target(session, company_id, li)
        if isinstance(target, AccountRole) and target not in acc:
            booked_on = await booked_role_weights(session, company_id, entry_lines(standing), target)
            if len(booked_on) > 1:
                raise await _undo_books_unclear(session, company_id, lot)
            acc[target] = next(iter(booked_on)) if booked_on else await resolve(session, company_id, target)
        account = acc[target] if isinstance(target, AccountRole) else target[0] if isinstance(target, tuple) else target
        # Only a line the bill books as lot value left the goods on the lot's account.
        line = _bill_debit_line(acc, target, 0.0)
        looked.add(account)
        if _net_group(_net_key(settings, line)[1]) != _LOT_ROLES or account == code:
            continue
        fund = line_fund.get(index + 1)
        stood = dict.fromkeys([*left.get(lot, ()), code])
        looked.update(stood)
        want = round_money(cost, currency)
        amount = min(want, max(money_total(booked.get((a, fund), _Dec(0)) for a in stood), _Dec(0)))
        if amount < want:
            short[fund] = money_total((short.get(fund, _Dec(0)), want, amount.copy_negate()))
            unclear.setdefault(fund, lot)
        if amount <= 0:
            continue
        # The entry credits the account of today, so the next receipt reads what this one left.
        booked[code, fund] = money_total((booked.get((code, fund), _Dec(0)), amount.copy_negate()))
        credits[code, fund] = money_total((credits.get((code, fund), _Dec(0)), amount))
        debits[target, fund] = money_total((debits.get((target, fund), _Dec(0)), amount))
    # A cent a line apart is rounding between the lots' cost and the entries; more of a receipt's
    # cost missing while the entries hold that much on an account no lot stood on is not.
    cents = _Dec(1).scaleb(-currency_dp(currency)) * len(lots)
    for fund, gap in short.items():
        elsewhere = money_total(max(v, _Dec(0)) for (a, f), v in booked.items() if f == fund and a not in looked)
        if min(gap, elsewhere) > cents:
            raise await _undo_books_unclear(session, company_id, unclear[fund])
    if not credits:
        return
    await _emit_auto_posted_je(
        session,
        company_id=company_id,
        user_id=user_id,
        je_id=f"je:auto:{doc_id}:rcv:undo:{undo_key}", record_id=doc_id,
        idem_create=je_idempotency_key(doc_id, f"receipt.undone:{undo_key}", "c"),
        idem_posted=je_idempotency_key(doc_id, f"receipt.undone:{undo_key}", "p"),
        memo=f"Auto JE for {doc_id} goods received undone",
        ts=await entry_day(session, company_id),
        entries=fund_legs([*(_bill_debit_line(acc, t, to_stored_float(a)) for (t, _), a in debits.items()),
                           *(_lot_line(settings, c, credit=a) for (c, _), a in credits.items())],
                          [Funded(f, {}) for _, f in [*debits, *credits]], {}, None, currency),
        metadata_={"trigger": "doc.receive_undone", "doc_id": doc_id},
    )


async def void_po_receipts(session, *, company_id, user_id, doc_id: str, undo_key: str) -> None:
    """Undoing a purchase order's receipts voids the entries they posted: the order books
    nothing of its own, so the goods and what is owed for them leave the books with them."""
    for row in await _doc_receipt_jes(session, company_id, doc_id):
        await _void_je_if_posted(
            session, company_id=company_id, user_id=user_id, doc_id=doc_id, je_id=row.entity_id,
            idem_key=je_idempotency_key(doc_id, f"receipt.undone:{undo_key}:{row.entity_id}", "v"),
            reason="Goods received undone", trigger="doc.receive_undone")


def _tax_by_line(doc: dict, keep) -> tuple[dict[int, _Dec], _Dec]:
    """The tax a document computed on the snapshots ``keep`` picks (self_assessed,
    withheld_on_document), in the document's currency: by line number the tax on each line above
    zero (the weights a fund split takes), and the net of it over every line, the shipping and the
    document taxes, a line that takes money off included."""
    currency = doc.get("currency", "USD")

    def due(taxes) -> _Dec:
        return money_total((t.get("amount") or 0 for t in tax_entries(taxes) if keep(t)), currency)

    lines = [due(li.get("taxes")) if isinstance(li, dict) else _Dec(0) for li in doc.get("line_items") or []]
    whole = money_total(lines) + due(doc.get("shipping_taxes")) + due(doc.get("doc_taxes"))
    return {n: d for n, d in enumerate(lines, 1) if d > 0}, whole


async def _bill_entries(session, company_id, doc_id: str, doc: dict,
                        base_currency: str) -> tuple[list[dict], list[int | None], list[_Dec]] | None:
    """What a bill books, before any netting: its debit lines and then the AP line, the
    line index each debit comes from (None for tax and shipping), and each debit in base
    currency. None for a bill with nothing to book. Self-assessed tax (self_assessed) is
    booked both ways just before the AP line, input debited and output credited (debits holds
    it as a positive and a negative amount), and never in the AP. Tax withheld on the document
    (``withheld``) is credited to the withheld tax payable just before the AP line (debits holds
    it as a negative amount), and the AP is what is owed, the total less it (amount_due).

    A line's own account_code takes priority; otherwise the line posts to the role
    for what it brings in: inventory for stock, general expense for anything else."""
    currency = doc.get("currency", "USD")
    rate = require_doc_rate(doc, base_currency)
    total_d = round_money(doc.get("total", 0) or 0, currency)
    line_items = doc.get("line_items", [])
    # (account chosen on the line, the role to post to, or an account posted for a role;
    # amount in the document currency)
    parts = _bill_debit_parts(doc)
    lines: list[tuple[str | AccountRole | tuple[str, AccountRole], _Dec]] = [
        (await _bill_line_target(session, company_id, line_items[part]) if isinstance(part, int) else part, amount)
        for part, amount in parts]
    if not books_entry(doc):
        return None
    # A bill total below its lines, tax and shipping is a discount on those lines: each line's
    # cost is reduced by its share (bill_line_charges), so the debits sum to what the bill says
    # is owed. Any other gap between the parts and the total is refused rather than posted unbalanced.
    if not lines:
        lines.append((R.GENERAL_EXPENSE, total_d))
        parts = [(R.GENERAL_EXPENSE, total_d)]
    # The line index each debit comes from (None for tax, shipping and a bill with no lines).
    sources: list[int | None] = [part if isinstance(part, int) else None for part, _ in parts]
    if money_total(a for _, a in lines) != total_d:
        raise UnbalancedJournalEntry("error.bill_lines_mismatch", doc_id=doc_id, total=str(total_d),
                                     currency=currency)

    settings = await current_settings(session, company_id)
    # A charge its receipts already drew from clearing (goods received before the bill was
    # finalized) is booked on the account they drew it from.
    drawn = await landed_clearing(session, company_id, doc_id, settings)

    def drawn_home(target):
        held = {c: v for c, v in drawn.get(str(target), {}).items() if v > 0}
        if not isinstance(target, AccountRole) or not held:
            return target
        return min(held, key=lambda c: (-held[c], c)), target

    lines = [(drawn_home(target), a) for target, a in lines]
    assessed = role_amount(doc, "self_assessed")
    kept = _ledger_withheld(doc, base_currency)
    pending = {t.role for t, _ in lines if isinstance(t, Pending)}
    acc = await resolve_many(session, company_id, [*(t for t, _ in lines if isinstance(t, AccountRole)),
                                                   *([*pending, R.TAX_INPUT] if pending else []),
                                                   *([R.TAX_INPUT, R.TAX_OUTPUT] if assessed else []),
                                                   *([R.TAX_WITHHELD_PAYABLE] if kept else [])])
    base_total = to_base(to_stored_float(total_d), rate, base_currency)
    debits = _base_debits(doc, parts, base_total, rate, base_currency)
    entries = [_bill_debit_line(acc, target, to_stored_float(d)) for (target, _), d in zip(lines, debits)]
    if assessed:
        both = to_decimal(to_base(to_stored_float(assessed), rate, base_currency))
        entries += [_line(acc[R.TAX_INPUT], R.TAX_INPUT, debit=to_stored_float(both)),
                    _line(acc[R.TAX_OUTPUT], R.TAX_OUTPUT, credit=to_stored_float(both))]
        sources += [None, None]
        debits = [*debits, both, -both]
    if kept:
        entries.append(_line(acc[R.TAX_WITHHELD_PAYABLE], R.TAX_WITHHELD_PAYABLE, credit=to_stored_float(kept)))
        sources.append(None)
        debits = [*debits, -kept]
    entries.append(await _payable_line(session, company_id, doc_id, settings, credit=to_decimal(base_total) - kept))
    return entries, sources, debits


def _bill_bases(doc: dict, built) -> list:
    """The document lines behind each line _bill_entries books: a debit its own line, tax the
    lines that incurred it, shipping every goods line, the self-assessed pair and the withheld
    tax the lines that computed them, and the payable each fund's balance."""
    entries, sources, debits = built
    goods = {index + 1: d for index, d in zip(sources, debits) if index is not None}
    behind = {role.kind: _tax_by_line(doc, role.picks)[0] or HEADER for role in tax_roles(doc)}
    assessed_lines, withheld_lines = behind.get("self_assessed", HEADER), behind.get("withheld", HEADER)
    pair = 2 if "self_assessed" in behind else 0
    kept = 1 if any(R.TAX_WITHHELD_PAYABLE.value in (e.get("account_roles") or []) for e in entries) else 0
    charged_lines = len(debits) - pair - kept
    # The part each charged line books (_bill_debit_parts; a bill with no lines books one expense).
    parts = [part for part, _ in _bill_debit_parts(doc)] or [R.GENERAL_EXPENSE]
    return [*({part + 1: d} if isinstance(part, int)
              else _line_tax_basis(doc, None if part == R.TAX_INPUT else part)
              if part == R.TAX_INPUT or not isinstance(part, AccountRole)
              else goods or HEADER
              for part, d in zip(parts, debits[:charged_lines], strict=True)),
            *[assessed_lines] * pair, *[withheld_lines] * kept, CONTROL]


async def create_for_bill_conversion(
    session,
    *,
    company_id,
    user_id,
    doc_id: str,
    doc: dict,
    base_currency: str = "USD",
    revert_count: int = 0,
    correction: bool = False,
) -> dict[int, tuple[str, _Dec]]:
    """Create JE when a bill is finalized (direct bill) or when a PO is converted to a bill.

    Debit per-line expense/inventory accounts, credit AP (_bill_entries), less what the
    document's purchase order receipts already booked and less what the opening balances
    carry for a document imported into them (imported_carriage). ``correction`` marks the
    posting as the correction of an earlier import's (correct_earlier_import), apart from
    the cycle's own. Where funds are on, each debit and the AP are carried by the funds of
    the bill's lines (_document_fund_legs) and net only against what was booked for the same fund.
    Returns what each line debits, in base currency, by line index: {index: (account,
    amount)}, before any netting against receipts.
    """
    settings = await current_settings(session, company_id)
    refuse_unissuable_taxes(settings, "bill", doc)
    built = await _bill_entries(session, company_id, doc_id, doc, base_currency)
    if built is None:
        return {}
    entries, sources, debits = built
    by_line = {index: (e["account"], d) for index, e, d in zip(sources, entries, debits) if index is not None}
    entries = _document_fund_legs(settings, doc, entries, _bill_bases(doc, built), base_currency)
    # What the document's purchase order receipts already booked is not booked again, so
    # receiving before or after finalizing ends in the same books.
    # A line first takes up what the receipts booked for the same purpose, on the accounts
    # they booked it to (goods added to a lot on the lot's own account, AP recognized before
    # a remap); only what no receipt booked lands on the line's own account.
    # The part of an imported document the opening balances hold is booked there already.
    booked = await _doc_receipt_booked(session, company_id, doc_id, settings)
    for e in await imported_carriage(session, company_id, doc_id):
        key = _net_key(settings, e)
        booked[key] = money_total((booked.get(key, _Dec(0)), money_net(e["debit"], e["credit"])))
    if booked:
        # A pending tax line nets as its own line for each code and account it holds tax for
        # (held_for); no receipt books one.
        booked = {(*key, (None, None)): amount for key, amount in booked.items()}
        unfilled = dict(booked)
        net: dict[tuple, _Dec] = {}
        source_lines: dict[tuple, set[int]] = {}
        for e in entries:
            key = (*_net_key(settings, e), held_for(e))
            source_lines.setdefault(key, set()).update(e.get("source_lines") or [])
            left = money_net(e["debit"], e["credit"])
            slots = sorted((k for k in unfilled if k[1] and _net_group(k[1]) == _net_group(key[1]) and k[2] == key[2]),
                           key=lambda k: (k != key, -abs(unfilled[k]), k[0]))
            for slot in slots:
                if left and unfilled[slot] and (unfilled[slot] > 0) == (left > 0):
                    take = min(abs(left), abs(unfilled[slot])) * (1 if left > 0 else -1)
                    net[slot] = money_total((net.get(slot, _Dec(0)), take))
                    unfilled[slot] = money_total((unfilled[slot], to_decimal(take).copy_negate()))
                    left = money_total((left, to_decimal(take).copy_negate()))
            if left:
                net[key] = money_total((net.get(key, _Dec(0)), left))
        for key, amount in booked.items():
            net[key] = money_total((net.get(key, _Dec(0)), to_decimal(amount).copy_negate()))
        entries = [{"account": acct, "account_roles": list(roles),
                    "debit": max(v, _Dec(0)), "credit": max(-v, _Dec(0)),
                    **({"source_lines": sorted(source_lines[key])} if key in source_lines else {}),
                    **({"fund_id": fund} if fund else {}), **due_tags(held)}
                   for key, v in net.items() if v for acct, roles, fund, held in [key]]
        if not entries:
            return by_line

    tag = f":{_CORRECTION}" if correction else ""
    await _emit_auto_posted_je(
        session,
        company_id=company_id,
        user_id=user_id,
        je_id=f"je:auto:{doc_id}:bill", record_id=doc_id,
        idem_create=je_idempotency_key(doc_id, f"po.converted_to_bill:{revert_count}{tag}", "c"),
        idem_posted=je_idempotency_key(doc_id, f"po.converted_to_bill:{revert_count}{tag}", "p"),
        memo=f"Auto JE for {doc_id} converted to bill",
        ts=await entry_day(session, company_id, doc.get("issue_date") or doc.get("finalized_at")),
        entries=entries,
        metadata_={"trigger": "doc.converted_to_bill", "doc_id": doc_id, **({IMPORTED_CUTOVER: True} if correction else {})},
    )
    return by_line


@dataclass
class ImportedDocument:
    """A purchase order or bill imported already issued, and what its history did with
    the value the opening balances hold for it.

    in_opening: imported now, into books whose opening balances hold it; nothing posted.
    origins: ledger ids of the entries an earlier release posted for the import itself
    (the order's receipt or the bill's own entry, booking the document a second time on
    top of the opening balances), and of every unvoid restore of one.
    """
    doc_id: str
    snapshot: dict
    in_opening: bool
    origins: set[int]
    posted_origins: list[str]
    reversals: list[LedgerEntry]
    posted_reversals: list[str]
    je_events: list[LedgerEntry]

    @property
    def carried(self) -> bool:
        """The opening balances hold the document now: it stands as imported, neither
        reversed with it (a void or revert) nor still carried by an earlier release's entry."""
        return (self.in_opening or bool(self.origins)) and not self.posted_origins and not self.posted_reversals


_IMPORTED_REVERSAL = "imported-rev"
_CORRECTION = "imported-cutover"
_CORRECTION_TRIGGER = "imported.cutover_repair"


def _is_origin(event: LedgerEntry, doc_id: str, kind: str, origins: set[int], latest: dict[str, int]) -> bool:
    """Whether a JE creation event is the entry an earlier release posted for the import."""
    meta = event.metadata_ or {}
    restores = meta.get("restores")
    if restores:
        return latest.get(restores) in origins
    if kind == "purchase_order":
        return (event.entity_id == f"je:auto:{doc_id}:rcv"
                and event.idempotency_key == je_idempotency_key(doc_id, "po.received", "c"))
    return (event.entity_id == f"je:auto:{doc_id}:bill"
            and event.idempotency_key == je_idempotency_key(doc_id, "po.converted_to_bill:0", "c")
            and meta.get("trigger") == "doc.converted_to_bill")


async def imported_document(session, company_id, doc_id: str) -> ImportedDocument | None:
    """The document's import, when it is a purchase order or bill imported issued into
    books whose opening balances hold it (now, or under an earlier release that also
    booked it on import); None for any other document."""
    from celerp.models.ledger import LedgerEntry

    created = (await session.execute(_select(LedgerEntry).where(
        LedgerEntry.company_id == company_id, LedgerEntry.entity_id == doc_id,
        LedgerEntry.event_type == "doc.created",
    ).order_by(LedgerEntry.id).limit(1))).scalars().first()
    meta = (created.metadata_ or {}) if created is not None else {}
    if not meta.get(IMPORTED_SNAPSHOT) or meta.get(IMPORT_TREATMENT) == "record_now":
        return None
    kind = imported_issue_kind(created.data or {})
    if kind not in ("purchase_order", "bill"):
        return None
    in_opening = bool(meta.get(IMPORTED_OPENING))
    prefix = f"je:auto:{doc_id}:"
    events = list((await session.execute(_select(LedgerEntry).where(
        LedgerEntry.company_id == company_id, LedgerEntry.entity_type == "journal_entry",
        LedgerEntry.entity_id.startswith(prefix, autoescape=True),
    ).order_by(LedgerEntry.id))).scalars())
    origins: set[int] = set()
    latest: dict[str, int] = {}  # je id -> ledger id of its latest creation
    reversals: list[LedgerEntry] = []
    for event in events:
        if event.event_type != "acc.journal_entry.created":
            continue
        if not in_opening and _is_origin(event, doc_id, kind, origins, latest):
            origins.add(event.id)
        if event.entity_id.startswith(f"{prefix}{_IMPORTED_REVERSAL}:"):
            reversals.append(event)
        latest[event.entity_id] = event.id
    if not in_opening and not origins:
        return None
    ids = {*(je for je, seq in latest.items() if seq in origins), *(e.entity_id for e in reversals)}
    posted = set((await session.execute(_select(Projection.entity_id).where(
        Projection.company_id == company_id, Projection.entity_id.in_(sorted(ids)),
        Projection.state["status"].as_string() == "posted",
    ))).scalars()) if ids else set()
    return ImportedDocument(
        doc_id=doc_id, snapshot=created.data or {}, in_opening=in_opening, origins=origins,
        posted_origins=sorted(je for je, seq in latest.items() if seq in origins and je in posted),
        reversals=reversals, posted_reversals=[e.entity_id for e in reversals if e.entity_id in posted],
        je_events=events,
    )


async def _carriage_entries(session, company_id, imported: ImportedDocument) -> list[dict]:
    """What the opening balances hold for an imported document, as the entry its bill
    would book (_bill_carriage_parts), carried by the funds the document's lines have now
    as that bill's would be (_document_fund_legs), so the two net fund by fund."""
    parts = await _bill_carriage_parts(session, company_id, imported.doc_id, imported.snapshot)
    entries = [e for e, _, _ in parts]
    settings = await current_settings(session, company_id)
    if not entries or not funds_enabled(settings):
        return entries
    row = await session.get(Projection, {"company_id": company_id, "entity_id": imported.doc_id})
    return _document_fund_legs(settings, row.state if row is not None else imported.snapshot, entries,
                               [basis for _, _, basis in parts], await company_currency(session, company_id))


async def _bill_carriage_parts(session, company_id, doc_id: str, snapshot: dict) -> list[tuple[dict, int | None, object]]:
    """Each line of what the opening balances hold for an imported document, with the
    index of the document line it comes from (None for tax, shipping, retained earnings
    and payables) and the document lines behind it as its bill's entry has them
    (_bill_bases; the retained earnings none). For a bill, its whole entry, except that goods it had already received
    are in opening stock, held by their lots: what is owed for them is held against
    retained earnings, never in transit. For a purchase order, each line's share received
    when it was imported. A purchase order's receipts book only the goods, so its tax and
    shipping are not in the opening balances; its bill books them when it is converted."""
    base_currency = await company_currency(session, company_id)
    built = await _bill_entries(session, company_id, doc_id, snapshot, base_currency)
    if built is None:
        return []
    entries, sources, debits = built
    bases = _bill_bases(snapshot, built)
    from celerp.services.document_lines import received_line_index

    lines = snapshot.get("line_items") or []
    received: dict[int, _Dec] = {}
    for x in snapshot.get("received_items") or []:
        index = received_line_index(lines, x)
        if index is not None and (x.get("receive_as") or "stock") == "stock":
            received[index] = received.get(index, _Dec(0)) + to_decimal(x.get("quantity_received"))

    def received_fraction(source: int | None) -> _Dec:
        ordered = to_decimal(lines[source].get("quantity")) if source is not None else _Dec(0)
        return min(received.get(source, _Dec(0)) / ordered, _Dec(1)) if ordered > 0 else _Dec(0)

    if snapshot.get("doc_type") == "bill":
        held: list[tuple[dict, int | None, object]] = []
        in_stock: list = []  # each stock line's received amount
        for e, s, d, basis in zip(entries, sources, debits, bases):
            stock = s is not None and bill_line_kind(lines[s]) == "stock"
            amount = round_money(d * received_fraction(s), base_currency) if stock else _Dec(0)
            if amount:
                in_stock.append(amount)
                e = {**e, "debit": d - amount}
            if to_decimal(e["debit"]) or to_decimal(e["credit"]):
                held.append((e, s, basis))
        if moved := money_total(in_stock):
            held.append((_line(await resolve(session, company_id, R.RETAINED_EARNINGS), R.RETAINED_EARNINGS,
                               debit=moved), None, None))
        return [*held, (entries[-1], None, CONTROL)]
    carried = []
    for e, s, d, basis in zip(entries, sources, debits, bases):
        if s is None:
            continue
        amount = round_money(d * received_fraction(s), base_currency)
        if amount:
            carried.append(({**e, "debit": amount}, s, basis))
    if not carried:
        return []
    total = money_total(e["debit"] for e, _, _ in carried)
    return [*carried, ({**entries[-1], "credit": total}, None, CONTROL)]


@dataclass(frozen=True)
class OpeningHeld:
    """A document imported as already in the opening balances, as its import snapshot
    says it stood at cutover. Amounts in base currency are rounded once per document, as a
    posting would round them. goods_by_account: for a bill, the goods it billed and had
    not received, per goods account. payable: what the opening holds owed on a purchase
    document (a bill's outstanding; an order's goods received). receivable: an invoice's
    outstanding, a credit note's as a negative. base_amount is that payable or receivable;
    amount is the same in the document's currency, None for a foreign-currency order,
    whose received share is only ever booked in base."""
    doc_id: str
    doc_type: str
    doc_number: str
    date: str
    currency: str
    amount: _Dec | None
    base_amount: _Dec
    goods_by_account: dict[str, _Dec]


async def _opening_held(session, company_id) -> list:
    """The creation rows of the documents imported issued with the treatment "opening_balances"
    (the import keeps a treatment only for an issued document), whether or not their entry books anything."""
    from celerp.models.ledger import LedgerEntry

    created = (await session.execute(_select(LedgerEntry).where(
        LedgerEntry.company_id == company_id, LedgerEntry.event_type == "doc.created",
        LedgerEntry.metadata_[IMPORT_TREATMENT].as_string() == "opening_balances",
    ).order_by(LedgerEntry.id))).scalars().all()
    return [row for row in created if (row.metadata_ or {}).get(IMPORTED_SNAPSHOT)]


async def opening_held_ids(session, company_id) -> set[str]:
    """The ids of the documents the opening balances hold (_opening_held): issued before these
    books, so their tax is never booked or reported here."""
    return {row.entity_id for row in await _opening_held(session, company_id)}


async def opening_held_documents(session, company_id) -> list[OpeningHeld]:
    """Every document imported with the treatment "opening_balances", from its import
    snapshot (_opening_held) whose entry books something. Later payments and voids do not change it:
    at cutover the opening held it."""
    base = await company_currency(session, company_id)
    out: list[OpeningHeld] = []
    for row in await _opening_held(session, company_id):
        snapshot = row.data or {}
        # One held as a draft for the tax authority (issued_in) was issued before its import.
        kind = imported_issue_kind(snapshot) or (snapshot.get("issued_in") and str(snapshot.get("doc_type")))
        if not kind:
            continue
        currency = str(snapshot.get("currency") or base).upper()
        rate = require_doc_rate(snapshot, base)
        goods: dict[str, _Dec] = {}
        if kind == "purchase_order":
            parts = await _bill_carriage_parts(session, company_id, row.entity_id, snapshot)
            base_amount = to_decimal(parts[-1][0]["credit"]) if parts else _Dec(0)
            amount = base_amount if currency == base else None
        else:
            amount = round_money(snapshot.get("amount_outstanding") or 0, currency)
            base_amount = to_decimal(to_base(amount, rate, base))
            if kind == "credit_note":
                amount, base_amount = -amount, -base_amount
        if kind == "bill":
            lines = snapshot.get("line_items") or []
            for e, s, _ in await _bill_carriage_parts(session, company_id, row.entity_id, snapshot):
                if s is not None and bill_line_kind(lines[s]) == "stock":
                    goods[e["account"]] = money_total((goods.get(e["account"], _Dec(0)), to_decimal(e["debit"])))
        out.append(OpeningHeld(
            doc_id=row.entity_id, doc_type=kind, doc_number=str(snapshot.get("doc_number") or ""),
            date=str(snapshot.get("issue_date") or snapshot.get("date") or "")[:10], currency=currency,
            amount=amount, base_amount=base_amount, goods_by_account=goods,
        ))
    return out


async def imported_carriage(session, company_id, doc_id: str) -> list[dict]:
    """The entry the opening balances hold for an imported document while they hold it
    (ImportedDocument.carried), or [] when they do not."""
    imported = await imported_document(session, company_id, doc_id)
    if imported is None or not imported.carried:
        return []
    return await _carriage_entries(session, company_id, imported)


async def reverse_imported_carriage(session, *, company_id, user_id, doc_id: str, trigger: str,
                                    carriage: list[dict], metadata_: dict | None = None) -> None:
    """Take out of the books what the opening balances hold for an imported document,
    when it is voided or reverted to draft: the imported value stops being owed and the
    goods billed with it stop being carried. ``trigger`` is the operation, so an unvoid
    knows which reversal is its void's to take back."""
    if not carriage:
        return
    prefix = f"je:auto:{doc_id}:{_IMPORTED_REVERSAL}:"
    n = 1 + len((await session.execute(_select(Projection.entity_id).where(
        Projection.company_id == company_id, Projection.entity_type == "journal_entry",
        Projection.entity_id.startswith(prefix, autoescape=True),
    ))).scalars().all())
    await _emit_auto_posted_je(
        session,
        company_id=company_id,
        user_id=user_id,
        je_id=f"{prefix}{n}", record_id=doc_id,
        idem_create=je_idempotency_key(doc_id, f"{_IMPORTED_REVERSAL}:{n}", "c"),
        idem_posted=je_idempotency_key(doc_id, f"{_IMPORTED_REVERSAL}:{n}", "p"),
        memo=f"Reversed: {doc_id} as held in the opening balances",
        ts=await entry_day(session, company_id),
        entries=[swapped(e) for e in carriage],
        metadata_={"trigger": trigger, "doc_id": doc_id, **(metadata_ or {})},
    )


async def take_back_imported_reversals(session, *, company_id, user_id, doc_id: str) -> None:
    """On an unvoid, void the reversals the document's voids posted, so the opening
    balances hold it again (a revert's reversal stands: the document was booked anew)."""
    imported = await imported_document(session, company_id, doc_id)
    if imported is None:
        return
    for event in imported.reversals:
        if (event.metadata_ or {}).get("trigger") != "doc.voided" or event.entity_id not in imported.posted_reversals:
            continue
        await _void_je_if_posted(
            session, company_id=company_id, user_id=user_id, doc_id=doc_id, je_id=event.entity_id,
            idem_key=je_idempotency_key(doc_id, f"unvoid:{event.entity_id.rsplit(':', 1)[-1]}:{_IMPORTED_REVERSAL}", "void"),
            reason=f"Reversed: {doc_id} unvoided", trigger="doc.unvoided",
        )


async def correct_earlier_import(session, *, company_id, doc_id: str, doc: dict) -> bool:
    """Bring a document an earlier release imported to where the books would be had it
    been imported now (imported_document). Returns whether anything was posted.

    That release booked the import itself on top of the opening balances (its origins).
    Each origin still posted is voided, on its own date. A purchase order since converted
    to a bill had that bill's entry netted against the origin, so a live bill's entry is
    voided and booked again against what the opening balances hold. A document voided or
    ever reverted to draft has the opening balances' value reversed, as a void or revert
    does now, unless that reversal is already posted. Safe to run again: a second run
    finds nothing posted to void and the reversal in place."""
    imported = await imported_document(session, company_id, doc_id)
    if imported is None or imported.in_opening:
        return False
    marker = {IMPORTED_CUTOVER: True}
    latest = {e.entity_id: e.id for e in imported.je_events if e.event_type == "acc.journal_entry.created"}
    changed = False

    async def void(je_id: str) -> None:
        row = await session.get(Projection, {"company_id": company_id, "entity_id": je_id})
        if row is None or (row.state or {}).get("status") != "posted":
            return
        await emit_event(
            session, company_id=company_id, entity_id=je_id, entity_type="journal_entry",
            event_type="acc.journal_entry.voided",
            data=je_void_data(f"Reversed: {doc_id} is held in the opening balances", row.state),
            actor_id=None, location_id=None, source="auto_je",
            idempotency_key=f"{_CORRECTION}:void:{je_id}:{latest.get(je_id)}",
            metadata_={"trigger": _CORRECTION_TRIGGER, "doc_id": doc_id, **marker},
        )
        await withdraw_schedule_credits(session, company_id, None, doc_id, je_id, _CORRECTION_TRIGGER)

    for je_id in imported.posted_origins:
        await void(je_id)
        changed = True
    status = doc.get("status")
    if changed and doc.get("doc_type") == "bill" and imported.snapshot.get("doc_type") == "purchase_order" \
            and status not in ("draft", "void"):
        for suffix, row in (await _doc_recognition_jes(session, company_id, doc_id)).items():
            if _recognition_root(suffix) == "bill":
                await void(row.entity_id)
        await create_for_bill_conversion(
            session, company_id=company_id, user_id=None, doc_id=doc_id, doc=doc,
            base_currency=await company_currency(session, company_id),
            revert_count=int(doc.get("revert_count", 0) or 0), correction=True,
        )

    from celerp.models.ledger import LedgerEntry

    reverted = (await session.execute(_select(LedgerEntry.id).where(
        LedgerEntry.company_id == company_id, LedgerEntry.entity_id == doc_id,
        LedgerEntry.event_type == "doc.reverted_to_draft",
    ).limit(1))).first() is not None
    if reverted or status == "void":
        imported = await imported_document(session, company_id, doc_id)
        if not imported.posted_reversals and not imported.posted_origins:
            carriage = await _carriage_entries(session, company_id, imported)
            await reverse_imported_carriage(
                session, company_id=company_id, user_id=None, doc_id=doc_id,
                trigger="doc.reverted_to_draft" if reverted else "doc.voided",
                carriage=carriage, metadata_=marker,
            )
            changed = changed or bool(carriage)
    return changed


async def _void_je_if_posted(session, *, company_id, user_id, doc_id: str, je_id: str, idem_key: str, reason: str, trigger: str) -> bool:
    """Void a single auto-JE when it is currently posted. Returns True if it voided one.

    Voiding an entry already in 'void' status is a no-op (the status guard skips it),
    so callers may safely sweep a set of candidate JEs without tracking which are live.
    """
    row = await session.get(Projection, {"company_id": company_id, "entity_id": je_id})
    if row is None or row.state.get("status") != "posted":
        return False
    await emit_event(
        session,
        company_id=company_id,
        entity_id=je_id,
        entity_type="journal_entry",
        event_type="acc.journal_entry.voided",
        data=je_void_data(reason, row.state),
        actor_id=user_id,
        location_id=None,
        source="auto_je",
        idempotency_key=idem_key,
        metadata_={"trigger": trigger, "doc_id": doc_id},
    )
    await withdraw_schedule_credits(session, company_id, user_id, doc_id, je_id, trigger)
    return True


async def void_supplier_return(session, *, company_id, user_id, doc_id: str, return_key: str,
                               note_id: str) -> str:
    """Reverse the entries one return to the supplier posted on a document (the goods, their
    corrected cost and their landed cost), when the supplier credit note it raised is voided,
    each at the entry standing for it (current_entry). An entry already void is skipped, so a
    retry reverses nothing twice. Returns the day the goods entry comes off: its own day, or the
    day a locked period sends the reversal to (void_reversal), so what the return moved with it
    goes back in the same period."""
    undone_on = None
    for kind in ("rtn", "rtn-value", "landed-rtn"):
        je_id = await current_entry(session, company_id, f"je:auto:{doc_id}:{kind}:{return_key}")
        if kind == "rtn":
            goods = await session.get(Projection, {"company_id": company_id, "entity_id": je_id})
            sent_back_on = (goods.state or {}).get("ts") if goods is not None else None
            undone_on = (await correction_day(session, company_id, sent_back_on)
                         or await entry_day(session, company_id, sent_back_on))
        await _void_je_if_posted(
            session, company_id=company_id, user_id=user_id, doc_id=doc_id, je_id=je_id,
            idem_key=f"{je_id}:void:{note_id}", reason=f"Reversed: supplier credit note {note_id} voided",
            trigger="doc.supplier_return_undone")
    return undone_on


# The JE families that carry a doc's recognized economics: finalize (fin, and
# fin:{cycle} after reverts), bill conversion, the one-time COGS backfill, the
# fulfillment COGS adjustment (cogs-adj:{cycle_tag}), and the COGS an invoice
# booked at fulfillment before COGS moved into the finalize JE (fulfill,
# fulfill-{cycle}), which no flow posts or reverses any more, and the withholding
# correction of an upgraded bill (wht-fix:{n}), and the moves of cash-basis tax
# from pending to due (cashbasis:{n}, cashcutoff:{n}). These are what a
# doc void or revert to draft reverses and an unvoid restores. Settlement and
# stock-movement JEs (payments, credit-note applications, receiving, landed
# cost, returns) are not recognition: they reverse through their own flows.
_RECOGNITION_FAMILIES = ("fin", "bill", "cogs-backfill", "cogs-adj", WITHHOLDING_FIX, "cashbasis", "cashcutoff")
_FULFILLMENT_COGS = re.compile(r"fulfill(?:-\d+)?")
# The entries of a bill's own receipts and returns to the supplier: the goods, the landed
# cost the receipts capitalised and the returns expensed, that expense put back when the bill
# went back to its order (landed-left) and the returns' tax reversed then
# (reverse_return_charges). One family: an entry and what settled it are replaced together.
_GOODS_MOVEMENTS = ("rcv", "rtn", "landed-cap", "landed-rtn", "landed-left", "rtn-bill")


def _without_restores(je_id: str) -> str:
    """``je_id`` (a whole id or a suffix) with its unvoid-restore generations stripped:
    fin:2:unvoid:1 -> fin:2, je:auto:doc:B:bill:unvoid:2 -> je:auto:doc:B:bill."""
    return re.sub(r"(?::unvoid(?::\d+)?)+$", "", je_id)


def _recognition_root(suffix: str, goods_movements: bool = False) -> str | None:
    """The recognition root of a JE id suffix, or None for non-recognition JEs.

    The root is the suffix with any unvoid-restore generations stripped, so a
    restore shares its original's root: fin, fin:2, fin:unvoid, fin:2:unvoid:1
    all root to their cycle id; cogs-adj:fulfill-0:l0:unvoid:1 roots to
    cogs-adj:fulfill-0:l0, fulfill-1:unvoid to fulfill-1. With goods_movements, the entries of the bill's
    own receipts and returns to the supplier (rcv:0, rtn:0 and their restores) root to
    themselves. Otherwise a payment (pay:0) or receipt (rcv:0) suffix returns None.
    """
    root = _without_restores(suffix)
    if _FULFILLMENT_COGS.fullmatch(root):
        return root
    if goods_movements and root.split(":")[0] in _GOODS_MOVEMENTS:
        return root
    for family in _RECOGNITION_FAMILIES:
        if root == family or root.startswith(f"{family}:"):
            return root
    return None


async def receipts_void_leaves(session, company_id, doc_id: str) -> list[str]:
    """The ids of a document's posted receipt entries that voiding it would leave standing."""
    prefix = f"je:auto:{doc_id}:"
    return [row.entity_id for row in await _doc_receipt_jes(session, company_id, doc_id)
            if _recognition_root(row.entity_id[len(prefix):]) is None]


async def _doc_recognition_jes(session, company_id, doc_id: str,
                               goods_movements: bool = False) -> dict[str, Projection]:
    """suffix -> JE projection for every recognition-family auto-JE of the doc, with its
    receipt and return entries when ``goods_movements`` (_recognition_root)."""
    prefix = _doc_je_prefix(doc_id)
    jes: dict[str, Projection] = {}
    for row in await _doc_auto_jes(session, company_id, doc_id):
        suffix = row.entity_id[len(prefix):]
        if _recognition_root(suffix, goods_movements) is not None:
            jes[suffix] = row
    return jes


# The families of a document's own recognition entries: its finalize entries (fin, fin:2, and the
# credit note rate true-up fin:rate that restates them) and a bill's entry.
_ISSUE_FAMILIES = ("fin", "bill")
# The roots of a document's issue entries proper, one per issue cycle: a finalize cycle
# (_finalize_cycle: fin, fin:2) and a bill's entry. An entry restating one of them (fin:rate)
# carries none of the document's base.
_ISSUE_CYCLE = re.compile(r"fin(?::\d+)?|bill")


def issue_entry(doc_id: str, je_id: str) -> bool:
    """Whether ``je_id`` is one of document ``doc_id``'s own issue entries: its finalize or bill
    entry, a later finalize cycle and an unvoid restore of either, never an entry that restates
    one of them (_ISSUE_CYCLE)."""
    prefix = _doc_je_prefix(doc_id)
    root = _recognition_root(je_id[len(prefix):]) if je_id.startswith(prefix) else None
    return root is not None and _ISSUE_CYCLE.fullmatch(root) is not None


def _issue_weights(doc_id: str, row) -> list[tuple[str, int]] | None:
    """The days automatic entry ``row`` lists document ``doc_id`` on when it is one of its own
    issue entries (issue_entry): the day it posts, +1, and the day its reversal posts (an entry
    voided out of a locked period), -1, as the ledger reads them (entry_rows); none for one voided
    in place, and None for an entry that is not an issue entry."""
    from celerp.services.ledger_rows import REVERSAL_SUFFIX, entry_rows
    if not issue_entry(doc_id, row.entity_id):
        return None
    return [(day, -1 if entry.endswith(REVERSAL_SUFFIX) else 1) for entry, _, day in entry_rows(row.entity_id, row.state)]


async def issue_postings(session, company_id) -> dict[str, list[tuple[str, int]]]:
    """By document, the days its own issue entries post on and their reversals post on, each
    with its weight (_issue_weights). A document whose issue entries were all voided in place has
    none listed; one with no issue entry is absent."""
    out: dict[str, list[tuple[str, int]]] = {}
    for row in sorted(await _doc_auto_jes(session, company_id, None), key=lambda r: r.entity_id):
        doc_id = str((row.state or {}).get("record_id") or "")
        if (weights := _issue_weights(doc_id, row)) is not None:
            out.setdefault(doc_id, []).extend(weights)
    return out


async def payment_void_days(session, company_id, doc_id: str, payment_index: int) -> list[str]:
    """The days the entries voiding the document's payment ``payment_index`` post on
    (void_for_doc_payment); none for a payment whose void posted no entry."""
    from celerp.services.ledger_rows import entry_rows
    under = f"payvoid:void_{payment_index}"
    own = f"{_doc_je_prefix(doc_id)}{under}"
    return [day for row in await _doc_auto_jes(session, company_id, doc_id, under)
            if row.entity_id.split("~")[0] == own for _, _, day in entry_rows(row.entity_id, row.state or {})]


async def payment_withheld_booked(session, company_id, doc_id: str, payment_index: int, settings: dict) -> _Dec:
    """The tax withheld on the document's payment ``payment_index`` as its entry booked it
    (withheld_payment_line), voided since or not; 0 for a payment that posted none."""
    entry_id = await posted_payment_entry_id(session, company_id, doc_id, payment_index)
    row = await session.get(Projection, {"company_id": company_id, "entity_id": entry_id}) if entry_id else None
    return abs(money_total(money_net(e.get("debit"), e.get("credit")) for e in entry_lines([row] if row else [])
                           if {R.TAX_WITHHELD_CREDIT, R.TAX_WITHHELD_PAYABLE} & set(line_roles(settings, e))))


@dataclass(frozen=True)
class Restatement:
    """The legacy settlement's re-rate of a credit note: ``day``, the day its rate true-up entry
    ``entry`` is dated on; ``rate``, the rate it replaced; ``carried``, the weights (_issue_weights)
    of the note's issue entries posted before that day, at the replaced rate."""
    day: str
    rate: object
    entry: str
    carried: tuple[tuple[str, int], ...]


async def rate_restatements(session, company_id) -> dict[str, Restatement]:
    """By document, the re-rate the legacy settlement made when it brought the credit note to its
    invoice's rate (its first doc.updated with takes_invoice_rate, the one change a finalized
    document's rate takes), with its rate true-up entry (fin:rate, true_up_credit_note_rate)
    posted or voided since. A document re-rated with nothing posted at the old rate has no
    true-up entry and is absent."""
    from celerp.models.ledger import LedgerEntry
    rows = (await session.execute(
        _select(LedgerEntry).where(LedgerEntry.company_id == company_id, LedgerEntry.event_type == "doc.updated",
                                   LedgerEntry.data["takes_invoice_rate"].as_string().isnot(None))
        .order_by(LedgerEntry.id))).scalars().all()
    replaced: dict[str, object] = {}
    for row in rows:
        change = ((row.data or {}).get("fields_changed") or {}).get("conversion_rate")
        if (row.data or {}).get("takes_invoice_rate") and change:
            replaced.setdefault(row.entity_id, change.get("old"))
    out: dict[str, Restatement] = {}
    for doc_id, old in replaced.items():
        entry_id = f"{_doc_je_prefix(doc_id)}fin:rate"
        entry = await session.get(Projection, {"company_id": company_id, "entity_id": entry_id})
        day = str(((entry.state or {}).get("ts") if entry else None) or "")[:10]
        if not day:
            continue
        issues = [_issue_weights(doc_id, row) for row in await _doc_auto_jes(session, company_id, doc_id)]
        out[doc_id] = Restatement(day, old, entry_id, tuple(w for weights in issues if weights and weights[0][0] < day
                                                            for w in weights))
    return out


async def _doc_bill_recognition_jes(session, company_id, doc_id: str) -> list[Projection]:
    """The document's own recognition entries (its finalize and bill entries), posted or not."""
    return [row for suffix, row in (await _doc_recognition_jes(session, company_id, doc_id)).items()
            if suffix.split(":")[0] in _ISSUE_FAMILIES]


async def _doc_goods_movement_jes(session, company_id, doc_id: str) -> list[str]:
    """JE id suffixes of the doc's receipt and supplier-return entries (_GOODS_MOVEMENTS)."""
    prefix = _doc_je_prefix(doc_id)
    suffixes = [row.entity_id[len(prefix):] for row in await _doc_auto_jes(session, company_id, doc_id)]
    return [suffix for suffix in suffixes if suffix.split(":")[0] in _GOODS_MOVEMENTS]


async def _doc_void_events(session, company_id, doc_id: str) -> list:
    """Every acc.journal_entry.voided ledger event on the doc's auto-JEs, oldest
    first (ledger id order)."""
    from celerp.models.ledger import LedgerEntry

    prefix = f"je:auto:{doc_id}:"
    rows = (await session.execute(
        _select(LedgerEntry)
        .where(
            LedgerEntry.company_id == company_id,
            LedgerEntry.event_type == "acc.journal_entry.voided",
            LedgerEntry.entity_id.startswith(prefix, autoescape=True),
        )
        .order_by(LedgerEntry.id)
    )).scalars().all()
    return list(rows)


async def _notify_asset_lines(session, company_id, user_id, doc_id: str, change: str) -> None:
    """Hand a reversal or restore of a document's entries to the module keeping the assets
    it sells or credits (doc_asset_lines.notify), with the document as it is stored."""
    row = await session.get(Projection, {"company_id": company_id, "entity_id": doc_id})
    if row is not None:
        await doc_asset_lines.notify(session, company_id=company_id, user_id=user_id, doc_id=doc_id,
                                     doc=row.state or {}, change=change)


async def void_for_doc_finalized(session, *, company_id, user_id, doc_id: str, revert_count: int = 0,
                                 goods_movements: bool = True) -> None:
    """Void every posted recognition-family auto-JE when a doc reverts to draft
    (invoice or bill).

    The candidates are enumerated from the doc's actual JE projections, so any
    recognition JE the doc has accumulated - finalize cycles, unvoid restores,
    the COGS backfill, fulfillment COGS adjustments - is reversed without a
    fixed list to fall out of date. _void_je_if_posted skips anything already
    void, so the sweep only ever reverses what is live.

    A document reverts only once no received goods remain on it, so the entries
    that booked its receipts and its returns to the supplier reverse with it. A
    bill going back to the purchase order it was made from, still holding goods
    received on that order, passes goods_movements=False: those receipts and
    returns stay with the order, and only the bill's own entries reverse. What the
    opening balances hold for an imported document is reversed with it too
    (reverse_imported_carriage).

    revert_count: the current revert_count from doc state (before this revert
    increments it), scoping the void idempotency keys per revert cycle.
    """
    moved = await _doc_goods_movement_jes(session, company_id, doc_id) if goods_movements else []
    for suffix in dict.fromkeys([*await _doc_recognition_jes(session, company_id, doc_id), *moved]):
        await _void_je_if_posted(
            session,
            company_id=company_id,
            user_id=user_id,
            doc_id=doc_id,
            je_id=f"je:auto:{doc_id}:{suffix}",
            # Cycle- and suffix-aware so multiple revert cycles and multiple
            # live JEs in one revert each get their own void event.
            idem_key=je_idempotency_key(doc_id, f"revert_to_draft:{revert_count}:{suffix}", "void"),
            reason=f"Reversed: {doc_id} reverted to draft",
            trigger="doc.reverted_to_draft",
        )
    await reverse_imported_carriage(
        session, company_id=company_id, user_id=user_id, doc_id=doc_id, trigger="doc.reverted_to_draft",
        carriage=await imported_carriage(session, company_id, doc_id))
    await _notify_asset_lines(session, company_id, user_id, doc_id, "revert")


async def void_record_postings(session, *, company_id, user_id, doc_id: str, trigger: str, reason: str,
                               goods_movements: bool = False, replaced_by: Mapping[str, str] | None = None) -> int:
    """Void every posted recognition-family entry of the document as one batch and return its
    number: one more than the highest ``void_batch`` its void events carry, written in each
    void's metadata and idempotency key, so every void and unvoid cycle keeps its events
    distinct and the unvoid restores exactly the latest batch. ``replaced_by`` (entry id
    suffix -> the id of the copy that replaces it) is written into the data of the voids it
    names; only Change fund passes it."""
    void_events = await _doc_void_events(session, company_id, doc_id)
    batch = 1 + max(
        (int((e.metadata_ or {}).get("void_batch") or 0) for e in void_events),
        default=0,
    )
    for suffix, row in (await _doc_recognition_jes(session, company_id, doc_id, goods_movements)).items():
        if (row.state or {}).get("status") != "posted":
            continue
        data = je_void_data(reason, row.state)
        if replaced_by and suffix in replaced_by:
            data["replaced_by"] = replaced_by[suffix]
        await emit_event(
            session,
            company_id=company_id,
            entity_id=f"je:auto:{doc_id}:{suffix}",
            entity_type="journal_entry",
            event_type="acc.journal_entry.voided",
            data=data,
            actor_id=user_id,
            location_id=None,
            source="auto_je",
            idempotency_key=je_idempotency_key(doc_id, f"voided:{batch}:{suffix}", "void"),
            metadata_={"trigger": trigger, "doc_id": doc_id, "void_batch": batch},
        )
        await withdraw_schedule_credits(session, company_id, user_id, doc_id, row.entity_id, trigger)
    return batch


async def void_for_doc_voided(session, *, company_id, user_id, doc_id: str,
                              goods_movements: bool = False) -> None:
    """Reverse every posted recognition-family auto-JE when a finalized doc is
    voided, stamping each void event with this void's batch number.

    Symmetric with create_for_doc_unvoided, which restores exactly the JEs the
    most recent batch voided. The candidates come from the doc's actual JE
    projections (finalize cycles, unvoid restores, COGS backfill, COGS
    adjustments), so nothing live is left behind and nothing settled (payments,
    fulfillment stock moves) is touched. The batch number in both the metadata
    and the idempotency key keeps every void/unvoid cycle's events distinct:
    a second cycle's voids can never dedup against the first's. What the opening
    balances hold for an imported document is reversed with it too
    (reverse_imported_carriage), and the unvoid takes that reversal back.

    goods_movements: the doc received goods and sent every one of them back; the entries of
    those receipts and returns reverse with it, so it leaves nothing booked.
    """
    await void_record_postings(session, company_id=company_id, user_id=user_id, doc_id=doc_id, trigger="doc.voided",
                               reason=f"Reversed: {doc_id} voided", goods_movements=goods_movements)
    await reverse_imported_carriage(
        session, company_id=company_id, user_id=user_id, doc_id=doc_id, trigger="doc.voided",
        carriage=await imported_carriage(session, company_id, doc_id))
    await _notify_asset_lines(session, company_id, user_id, doc_id, "void")


def _cogs_lines(settings: dict, cogs: Mapping[str, _Dec], by_account: dict[str, float], currency: str) -> list[dict]:
    """Cost of goods sold against the inventory accounts the goods are valued in.

    ``by_account`` is a signed amount per inventory account: positive takes goods off
    that account into COGS, negative puts them back. Each amount is rounded once and
    the COGS side is their sum, on the cost of sales accounts ``cogs`` (booked_role_weights)
    split by weight, so the entry balances once rounded."""
    amounts = {code: round_money(v, currency) for code, v in sorted(by_account.items())}
    amounts = {code: a for code, a in amounts.items() if a != 0}
    lines = [_line(code, R.COGS, debit=max(a, _Dec(0)), credit=max(-a, _Dec(0)))
             for code, a in split_on_weights(cogs, money_total(amounts.values()), currency) if a]
    for code, a in amounts.items():
        lines.append(_lot_line(settings, code, debit=max(-a, _Dec(0)), credit=max(a, _Dec(0))))
    return lines


def entry_lines(rows) -> list[dict]:
    """Every line of the entries ``rows``."""
    return [e for row in rows for e in (row.state or {}).get("entries") or []]


def _standing_on(settings: dict, lines, role: AccountRole, *, credit: bool = False) -> dict[str, _Dec]:
    """What ``lines`` leave standing for ``role`` per account (debit less credit, where that is
    above nothing; credit less debit for a role booked on the ``credit`` side); once they stand
    at nothing, what they booked there (their debits, or credits), so a later amount still finds
    the accounts they used. Empty when they never booked the role."""
    net: dict[str, _Dec] = {}
    gross: dict[str, _Dec] = {}
    sign = -1 if credit else 1
    for e in lines:
        code, roles, _ = _net_key(settings, e)
        if str(role) in roles:
            net[code] = money_total((net.get(code, _Dec(0)), sign * money_net(e.get("debit"), e.get("credit"))))
            gross[code] = money_total((gross.get(code, _Dec(0)), to_decimal(e.get("credit" if credit else "debit") or 0)))
    return ({code: v for code, v in sorted(net.items()) if v > 0}
            or {code: v for code, v in sorted(gross.items()) if v > 0})


async def booked_role_weights(session, company_id, lines, role: AccountRole, *,
                              credit: bool = False) -> dict[str, _Dec]:
    """Rule V: the accounts the posted ``lines`` booked ``role`` on, each weighted by what stands
    there now (_standing_on: what they booked less what was taken back since), so an amount that
    trues up or takes back what they booked goes where they put it, never where the role maps to
    now, and take backs in any pieces empty each account exactly. Only when none of them booked
    the role (nothing posted to copy) is it today's mapping."""
    standing = _standing_on(await current_settings(session, company_id), lines, role, credit=credit)
    return standing or {await resolve(session, company_id, role): _Dec(1)}


async def _notes_on(session, company_id, doc_id: str, doc_type: str) -> list[str]:
    """The ids of the notes of ``doc_type`` (credit_note, debit_note) issued on document ``doc_id``."""
    return sorted((await session.execute(_select(Projection.entity_id).where(
        Projection.company_id == company_id, Projection.entity_type == "doc",
        Projection.state["doc_type"].as_string() == doc_type,
        Projection.state["original_doc_id"].as_string() == doc_id))).scalars().all())


async def held_legs(session, company_id, doc_id: str, note_type: str, but: str = "") -> list[dict]:
    """Every posted line of document ``doc_id``'s automatic entries and of those of the notes of
    ``note_type`` issued on it (other than the note ``but``): what the document booked with
    what was taken back of it since, for booked_role_weights to weigh a further take back of
    its tax or of a line's account."""
    rows = await _doc_auto_jes(session, company_id, doc_id, posted=True)
    for note in await _notes_on(session, company_id, doc_id, note_type):
        if note != but:
            rows += await _doc_auto_jes(session, company_id, note, posted=True)
    return entry_lines(rows)


def split_on_weights(weights: Mapping[str, _Dec], amount, currency: str, taken=0) -> list[tuple[str, _Dec]]:
    """``amount`` over the accounts of ``weights`` (booked_role_weights) in their proportions, through
    booked_shares; a negative amount (a take back) the same way with its sign. Weights that are
    what was booked rather than what stands name what earlier pieces ``taken`` of them in all, so
    pieces in any number land where one take of their total would."""
    amount = round_money(amount, currency)
    if not amount:
        return []
    sign = -1 if amount < 0 else 1
    given = (booked_shares([Booked(v, v) for v in weights.values()], taken, currency) if to_decimal(taken)
             else [_Dec(0)] * len(weights))
    shares = booked_shares([Booked(v, v, g) for v, g in zip(weights.values(), given)], abs(amount), currency)
    return [(code, sign * share) for code, share in zip(weights, shares)]


_COGS_TAKEN = "cogs_taken"  # entry metadata: what it moved on other documents' cost of sales, {doc: {account: debit}}


async def cogs_legs(session, company_id, doc_ids) -> list[dict]:
    """The posted lines that carry the cost of sales of the documents ``doc_ids``, wherever they
    were posted (the ownership _standing_cogs reads for the inventory side): each document's own
    entries, without the credit side of a cost move posted under it (that side is the other
    invoice's cost leaving it, create_for_cost_moves); the credit side of the cost moves that
    took cost from it, posted under the invoice that shipped; what its credit notes' received
    returns took back, posted under the note (create_for_return_received); and what another
    document's entry recorded as moved on its cost of sales (_COGS_TAKEN: a purchase's landed
    cost taken back, void_landed_capitalisation)."""
    from celerp.models.ledger import LedgerEntry

    legs: list[dict] = []
    for doc_id in sorted(set(doc_ids)):
        prefix = _doc_je_prefix(doc_id)
        for row in await _doc_auto_jes(session, company_id, doc_id, posted=True):
            moved = row.entity_id[len(prefix):].startswith("cost-move:")
            legs += [e for e in entry_lines([row]) if not moved or to_decimal(e.get("debit") or 0)]
        taken_from = (await session.execute(_select(Projection).where(
            Projection.company_id == company_id, Projection.entity_id.like(_COST_MOVE_IDS),
            Projection.entity_id.endswith(f":{doc_id}", autoescape=True)))).scalars().all()
        legs += [e for e in entry_lines(row for row in taken_from if (row.state or {}).get("status") == "posted"
                                        and not row.entity_id.startswith(prefix))
                 if to_decimal(e.get("credit") or 0)]
        for note in await _notes_on(session, company_id, doc_id, "credit_note"):
            legs += entry_lines(await _doc_auto_jes(session, company_id, note, "return:", posted=True))
        recorded = dict((await session.execute(_select(LedgerEntry.entity_id, LedgerEntry.metadata_).where(
            LedgerEntry.company_id == company_id,
            LedgerEntry.metadata_[_COGS_TAKEN].isnot(None),  # what ix_ledger_cogs_taken holds
            LedgerEntry.metadata_[_COGS_TAKEN][doc_id].isnot(None)).order_by(LedgerEntry.id))).all())
        standing = await _load_rows(session, company_id, set(recorded))
        for je_id, metadata_ in recorded.items():
            if je_id in standing and (standing[je_id].state or {}).get("status") == "posted":
                legs += [_line(code, R.COGS, debit=max(to_decimal(v), _Dec(0)), credit=max(-to_decimal(v), _Dec(0)))
                         for code, v in metadata_[_COGS_TAKEN][doc_id].items()]
    return legs


async def _cogs_entries(session, company_id, by_account: dict[str, float], *, docs, expense: bool = True) -> list[dict]:
    """Cost of goods sold against the inventory accounts the goods are valued in:
    ``expense`` moves each account's amount out of stock into COGS, otherwise back
    from COGS into stock. The COGS side goes on the accounts the documents ``docs`` (whose
    cost of sales this trues up or takes back) hold their cost of sales on (cogs_legs)."""
    cogs = await booked_role_weights(session, company_id, await cogs_legs(session, company_id, docs), R.COGS)
    settings = await current_settings(session, company_id)
    sign = 1 if expense else -1
    return _cogs_lines(settings, cogs, {code: sign * v for code, v in by_account.items()},
                       await company_currency(session, company_id))


async def lots_by_account(session, company_id, amounts: Mapping) -> dict[str, _Dec]:
    """{lot entity id: amount} onto the account each lot is costed against (sold_lot_key),
    each lot's amount rounded to the currency before it is added, as an account carries
    every lot (lot_origin.booked_value): a total of raw values rounded once would move a
    different amount than the lots hold."""
    currency = await company_currency(session, company_id)
    out: dict[str, _Dec] = {}
    for lot_id, amount in amounts.items():
        if not amount:
            continue
        row = await session.get(Projection, {"company_id": company_id, "entity_id": lot_id})
        code = await sold_lot_key(session, company_id, lot_id, (row.state or {}) if row is not None else {})
        out[code] = money_total((out.get(code, _Dec(0)), round_money(amount, currency)))
    return out


async def stock_gain_lines(session, company_id, by_account: Mapping, *, gain: bool = True) -> list[dict]:
    """Goods that come into stock with no cost of sales to take back (units a count finds,
    goods a customer returns that no sale sent out): each inventory account's amount onto
    it and off stock gains, or with ``gain`` False back again."""
    currency = await company_currency(session, company_id)
    gained = {code: round_money(v, currency) for code, v in sorted(by_account.items())}
    total = money_total(gained.values())
    if total <= 0:
        return []
    settings = await current_settings(session, company_id)
    side = (lambda a: {"debit": a}) if gain else (lambda a: {"credit": a})
    other = (lambda a: {"credit": a}) if gain else (lambda a: {"debit": a})
    return [*(_lot_line(settings, code, **side(a)) for code, a in gained.items() if a),
            _line(await resolve(session, company_id, R.STOCK_GAIN), R.STOCK_GAIN, **other(total))]


async def stock_relief_lines(session, company_id, by_account: dict[str, float]) -> list[dict]:
    """The inventory credits that take goods off the books, each on the account the
    goods are valued in."""
    settings = await current_settings(session, company_id)
    return [_lot_line(settings, code, credit=to_decimal(amount))
            for code, amount in sorted(by_account.items()) if to_decimal(amount)]


async def create_for_doc_cogs_backfill(session, *, company_id, user_id, doc_id: str, by_account: dict[str, float], ts: str | None) -> None:
    """Post the one-time COGS JE for a finalized invoice that predates
    COGS-at-finalize and never received its COGS at fulfillment.

    ts carries the doc's finalize-family JE date so the expense lands in the
    period that recognized the revenue; a dateless doc stays dateless. by_account
    is the cost per inventory account the goods are valued in (CogsResult).
    """
    await _emit_auto_posted_je(
        session,
        company_id=company_id,
        user_id=user_id,
        je_id=f"je:auto:{doc_id}:cogs-backfill", record_id=doc_id,
        idem_create=je_idempotency_key(doc_id, "invoice.cogs_backfill", "c"),
        idem_posted=je_idempotency_key(doc_id, "invoice.cogs_backfill", "p"),
        memo=f"Auto JE for {doc_id} COGS backfill",
        ts=ts,
        entries=await _cogs_entries(session, company_id, by_account, docs=[doc_id]),
        metadata_={"trigger": "doc.cogs_backfill", "doc_id": doc_id},
    )


@dataclass
class RecognizedCogs:
    """The per-line COGS a doc's live finalize-family JE recognized.

    cycle is the recognition root of that JE (fin, fin:2, ...), shared by its
    unvoid restores; allocations is the snapshot keyed by line index, less the goods
    other invoices shipped and took the cost of since (cost moves); je_id is that JE
    and seq the ledger id of its creation, the order invoices took their goods in."""

    cycle: str
    allocations: dict
    je_id: str = ""
    seq: int = 0


def _finalize_root(doc_id: str, je_id: str) -> str | None:
    """The finalize cycle root of a doc's JE id (fin, fin:2), or None for any other JE."""
    prefix = f"je:auto:{doc_id}:"
    if not je_id.startswith(prefix):
        return None
    root = _recognition_root(je_id[len(prefix):])
    return root if root is not None and (root == "fin" or root.startswith("fin:")) else None


def _finalize_doc(je_id: str, doc_ids: set[str]) -> str | None:
    """The doc of ``doc_ids`` whose finalize-family JE ``je_id`` is, or None."""
    body = je_id[len("je:auto:"):] if je_id.startswith("je:auto:") else ""
    at = body.find(":fin")
    while at > 0:
        if body[:at] in doc_ids and _finalize_root(body[:at], je_id) is not None:
            return body[:at]
        at = body.find(":fin", at + 1)
    return None


def _finalize_entry_doc(je_id):
    """SQL for the doc part of a finalize-family JE id: what lies between ``je:auto:`` and
    the last ``:fin``. A finalize suffix (fin, fin:2, fin:rate, any unvoid restore) holds
    no other ``:fin``, so this is the doc _finalize_doc finds; matching it to the docs
    asked about reads only their entries, however many the company has posted."""
    start = len("je:auto:") + 1
    return func.substr(je_id, start, func.length(je_id) - func.strpos(func.reverse(je_id), "nif:") - (start + 2),
                       type_=String)


async def _created_metadata(session, company_id, je_ids) -> dict[str, tuple[int, dict]]:
    """je id -> (ledger id, metadata) of the latest creation event of each JE."""
    from celerp.models.ledger import LedgerEntry

    if not je_ids:
        return {}
    rows = (await session.execute(
        _select(LedgerEntry.id, LedgerEntry.entity_id, LedgerEntry.metadata_).where(
            LedgerEntry.company_id == company_id,
            LedgerEntry.event_type == "acc.journal_entry.created",
            among(LedgerEntry.entity_id, sorted(je_ids)),
        ).order_by(LedgerEntry.id)
    )).all()
    return {je_id: (seq, metadata_ or {}) for seq, je_id, metadata_ in rows}


def _line_holdings(doc_state: dict) -> dict:
    """The goods a document's lines name, as an allocation snapshot that costs nothing:
    each line holds its lot's quantity. What an invoice finalized before snapshots
    existed holds (_recognitions with ``legacy``)."""
    out: dict = {}
    for idx, li in enumerate(doc_state.get("line_items") or []):
        lot_id, qty = li.get("item_id") or li.get("entity_id"), float(li.get("quantity") or 0)
        if lot_id and qty > 0:
            out[str(idx)] = {"lots": [{"lot_entity_id": str(lot_id), "qty": qty, "unit_cost": 0.0}],
                             "provisional_qty": 0.0, "amount": 0.0}
    return out


async def _recognitions(session, company_id, doc_ids, legacy: dict[str, dict] | None = None,
                        ) -> dict[str, RecognizedCogs]:
    """recognized_cogs for each of ``doc_ids``, read in a fixed number of queries. A doc
    in ``legacy`` ({doc id: state}) whose live finalize entry carries no snapshot (one
    finalized before snapshots existed) holds the goods its lines name, at no cost
    (_line_holdings): where only how many goods are held matters, it holds them too."""
    docs = set(doc_ids)
    if not docs:
        return {}
    query = _select(Projection.entity_id, Projection.created_at, Projection.state["status"].as_string()).where(
        Projection.company_id == company_id, Projection.entity_type == "journal_entry")
    if len(docs) == 1:
        query = query.where(Projection.entity_id.startswith(f"je:auto:{next(iter(docs))}:", autoescape=True))
    else:
        query = query.where(Projection.entity_id.like("je:auto:%:fin%"),
                            among(_finalize_entry_doc(Projection.entity_id), sorted(docs)))
    live: dict[str, tuple[str, datetime | None]] = {}
    for je_id, created_at, status in (await session.execute(query)).all():
        doc_id = _finalize_doc(je_id, docs) if status == "posted" else None
        if doc_id is None:
            continue
        current = live.get(doc_id)
        if current is None or (created_at is not None and (current[1] is None or created_at > current[1])):
            live[doc_id] = (je_id, created_at)
    created = await _created_metadata(session, company_id, {je_id for je_id, _at in live.values()})
    moved = await _cost_moves(session, company_id, from_jes={je_id for je_id, _at in live.values()})
    currency = await company_currency(session, company_id) if live else None
    out: dict[str, RecognizedCogs] = {}
    for doc_id, (je_id, _at) in live.items():
        seq, metadata_ = created.get(je_id, (0, {}))
        allocations = metadata_.get("cogs_allocations")
        if not allocations and doc_id in (legacy or {}):
            allocations = _line_holdings(legacy[doc_id])
        if allocations:
            out[doc_id] = RecognizedCogs(
                cycle=_finalize_root(doc_id, je_id), je_id=je_id, seq=seq,
                allocations=await _snapshot_held(session, company_id, metadata_, allocations, [
                    m for e in moved if e["from_je"] == je_id for m in e["moves"]], currency))
    return out


async def _snapshot_held(session, company_id, metadata_: dict, allocations: dict, moves: list[dict],
                         currency: str) -> dict:
    """A finalize entry's allocation snapshot as its identity (_identified), less the goods
    cost moves took from it (_less_moved), each move resolved to the allocated lot its goods
    came from (_allocated_origin)."""
    allocations = _identified(allocations, currency, whole_line=metadata_.get("trigger") == "doc.imported")
    origins: dict[tuple[str, str], str | None] = {}
    for move in moves:
        alloc = allocations.get(str(move["line"]))
        if alloc is not None and not move.get("from_lot"):
            origins[(str(move["line"]), move["lot_id"])] = await _allocated_origin(
                session, company_id, move["lot_id"], {lot["lot_entity_id"] for lot in alloc["lots"]})
    return _less_moved(allocations, moves, origins, currency)


async def recognized_cogs(session, company_id, doc_id: str) -> RecognizedCogs | None:
    """The COGS the doc's currently posted finalize-family JE recognized.

    Reads the allocation snapshot off the creation event of the currently posted
    finalize-family JE (fin, a re-finalize cycle, or an unvoid restore of one), less
    the goods other invoices shipped and took the cost of from it (cost moves).
    None when no posted finalize-family JE carries a snapshot - which is every doc
    finalized before snapshots existed; those are trued up against the entries that
    booked their cost instead (_legacy_cogs_truth).
    """
    return (await recognized_cogs_of(session, company_id, [doc_id])).get(doc_id)


async def recognized_cogs_of(session, company_id, doc_ids) -> dict[str, RecognizedCogs]:
    """recognized_cogs for each of ``doc_ids``, read in a fixed number of queries; a doc
    with none is left out."""
    return await _recognitions(session, company_id, doc_ids)


def _less_moved(allocations: dict, moves: list[dict], origins: dict, currency: str) -> dict:
    """An allocation identity (_identified) less the goods cost moves took from it: each
    moved quantity leaves the allocated lot it came from (``from_lot``, else the lot the move
    names or the one it was split off, ``origins``), or, for a move whose lot the line no
    longer names (an older release's), the line's lots from the last allocated, and is owed by
    the line (``moved_qty``, released after its lots), costed when the line ships. Only a lot
    that gives units gives value: the move's amount's running share of those units
    (booked_shares), never more than the lot holds, so no money crosses to a lot the move
    took nothing from."""
    if not moves:
        return allocations
    out = _copy_identity(allocations)
    for move in moves:
        alloc = out.get(str(move["line"]))
        if alloc is None:
            continue
        origin = move.get("from_lot") or origins.get((str(move["line"]), move["lot_id"]))
        named = [lot for lot in alloc["lots"] if lot["lot_entity_id"] == origin]
        units, amount = to_decimal(move["qty"]), to_decimal(move["amount"])
        had_qty = given = _Dec(0)
        for lot in named or list(reversed(alloc["lots"])):
            taken = min(units - had_qty, to_decimal(lot.get("qty")))
            if taken <= 0:
                continue
            share = booked_shares([Booked(amount, units, given, had_qty)], [taken], currency)[0]
            lot["qty"] = float(to_decimal(lot.get("qty")) - taken)
            lot["booked"] = money_net(lot["booked"], min(share, lot["booked"]))
            had_qty, given = had_qty + taken, given + share
        alloc["moved_qty"] += float(had_qty)
        _settle(alloc)
    return out


def lot_cost_of_sale(state: dict) -> _Dec:
    """What a lot costs when it leaves on a sale, exact: its cost_total, or its unit
    cost_price times its quantity when it carries no total."""
    cost_total = state.get("cost_total")
    if cost_total is not None:
        return to_decimal(cost_total)
    return to_decimal(state.get("cost_price")) * to_decimal(state.get("quantity"))


@dataclass(frozen=True)
class MergeReclassification:
    """Where a merged lot is valued and the carrying value that moves there.

    ``moves`` is the amount leaving each other inventory account: what that account
    carries for its sources, each lot to the cent as the books carry it (booked_value);
    empty when every source already sits in ``destination``."""

    destination: str | None
    moves: dict[str, _Dec]
    currency: str

    def disclosure(self) -> dict | None:
        if not self.moves:
            return None
        return {"destination": self.destination, "currency": self.currency,
                "moves": [{"account": code, "amount": to_stored_float(a)} for code, a in self.moves.items()]}


def merge_reclassification(survivor: dict, sources: list[dict], currency: str) -> MergeReclassification:
    """The inventory account a merge keeps and the value it moves into it.

    The merged lot keeps the surviving lot's own account, never the account new stock
    goes to today. Every other source's carrying value (what a sale of it would
    relieve, landed cost included) moves out of the account that lot is held in."""
    recorded = {s.get(LOT_ACCOUNT_FIELD) for s in sources}
    if len(recorded) == 1 and None not in recorded:
        return MergeReclassification(recorded.pop(), {}, currency)
    if not any(lot_cost_of_sale(state) for state in sources):
        # No source carries value, so nothing moves and no account needs proving. The
        # merged lot records the survivor's own account, unknown included, as any lot
        # carved from it would.
        return MergeReclassification(survivor.get(LOT_ACCOUNT_FIELD), {}, currency)
    from celerp.services.lot_origin import recorded_value

    destination = lot_account(survivor)
    by_account: dict[str, list[_Dec]] = {}
    for state in sources:
        code = lot_account(state)
        if code != destination:
            by_account.setdefault(code, []).append(round_money(recorded_value(state), currency))
    totals = {code: money_total(booked) for code, booked in sorted(by_account.items())}
    moves = {code: amount for code, amount in totals.items() if amount != 0}
    return MergeReclassification(destination, moves, currency)


def merge_reclass_je_id(merged_id: str) -> str:
    return f"je:auto:{merged_id}:merge-reclass"


async def create_for_merge_reclassification(
    session, *, company_id, user_id, merged_id: str, merged_sku: str, source_ids: list[str],
    reclass: MergeReclassification, ts: str,
) -> None:
    """Post the merge's reclassification: one credit per account the value leaves, one
    debit to the surviving account. Nothing when no value moves."""
    if not reclass.moves:
        return
    settings = await current_settings(session, company_id)
    total = money_total(reclass.moves.values())
    lines = []
    if total != 0:
        lines.append(_lot_line(settings, reclass.destination, debit=max(total, _Dec(0)),
                               credit=max(-total, _Dec(0))))
    for code, a in reclass.moves.items():
        lines.append(_lot_line(settings, code, debit=max(-a, _Dec(0)), credit=max(a, _Dec(0))))
    await _emit_auto_posted_je(
        session, company_id=company_id, user_id=user_id, je_id=merge_reclass_je_id(merged_id), record_id=None,
        idem_create=je_idempotency_key(merged_id, "item.merged.reclass", "c"),
        idem_posted=je_idempotency_key(merged_id, "item.merged.reclass", "p"),
        memo=f"Inventory reclassified on merge into {merged_sku}",
        entries=lines,
        metadata_={"trigger": "item.merged", "item_id": merged_id, "source_ids": source_ids},
        ts=ts,
    )


def merge_residual_je_id(merged_id: str) -> str:
    return f"je:auto:{merged_id}:merge-residual"


async def void_for_merge_reclassification(session, *, company_id, user_id, merged_id: str) -> bool:
    """Reverse a merge's entries exactly, each on its own date: its reclassification and the
    rounding residual it booked (lot_origin.book_resulting_value)."""
    voided = False
    for je_id, part in ((merge_reclass_je_id(merged_id), "reclass"), (merge_residual_je_id(merged_id), "residual")):
        voided |= await _void_je_if_posted(
            session, company_id=company_id, user_id=user_id, doc_id=merged_id, je_id=je_id,
            idem_key=je_idempotency_key(merged_id, f"item.merged.{part}", "void"),
            reason="Merge undone", trigger="item.merge_undone",
        )
    return voided


def recorded_line_index(event) -> int | None:
    """The doc line index an item.fulfilled event recorded, if it recorded one."""
    idx = (event.metadata_ or {}).get("line_index")
    return idx if isinstance(idx, int) and not isinstance(idx, bool) else None


def recorded_line(event) -> tuple[str | None, int | None]:
    """The line id and line index an item.fulfilled event recorded, each None when absent."""
    line_id = (event.metadata_ or {}).get("source_line_id")
    return (line_id if isinstance(line_id, str) and line_id else None), recorded_line_index(event)


def stamped_line(event) -> str | None:
    """The line of its target doc an item.status.set stamp names, or None: the invoice line a
    memo draw put the lot on, else the doc line the stamp was written for."""
    meta = event.metadata_ or {}
    line_id = meta.get("invoice_line_id") or meta.get("source_line_id")
    return line_id if isinstance(line_id, str) and line_id else None


def line_of_lot(line_items: list[dict], lot_id: str, lot_state: dict, recorded: int | None,
                source_line_id: str | None = None) -> int | None:
    """The index of the doc line a lot belongs to, or None when it cannot be told safely.

    In order: the line its shipment recorded by id (``source_line_id``), while that line is
    still on the doc; the line its shipment recorded by position (``recorded``), while that
    line still binds the lot or is of its SKU; the only line binding the lot; the only line
    of its SKU."""
    if source_line_id:
        for idx, line in enumerate(line_items):
            if line.get("line_id") == source_line_id:
                return idx
    sku = str(lot_state.get("sku") or "").strip()

    def _binds(line: dict) -> bool:
        return (line.get("entity_id") or line.get("item_id")) == lot_id

    def _same_sku(line: dict) -> bool:
        return bool(sku) and str(line.get("sku") or "").strip() == sku

    if recorded is not None and 0 <= recorded < len(line_items) and (
            _binds(line_items[recorded]) or _same_sku(line_items[recorded])):
        return recorded
    binders = [idx for idx, line in enumerate(line_items) if _binds(line)]
    if len(binders) == 1:
        return binders[0]
    if binders:
        return None
    matches = [idx for idx, line in enumerate(line_items) if _same_sku(line)]
    return matches[0] if len(matches) == 1 else None


async def doc_line_of_lot(session, company_id, doc_id: str, doc_state: dict, lot_id: str, lot_state: dict) -> int | None:
    """line_of_lot for one lot, reading from the ledger the line that sent it under this doc.

    That is the lot's latest shipment for this doc. Without one, it is the latest stamp of the
    lot onto this doc that names a line: a memo draw stamps each lot onto the invoice line it
    adds, and a lot that came back onto a memo line or was split off on it carries that line.
    An invoice converted from a memo before partial invoicing bills goods the memo sent, so
    there a lot's latest shipment on that memo names its line. Line ids carry across the
    conversion; positions do not, so only the line id is read from the memo's shipment."""
    from celerp.models.ledger import LedgerEntry
    from celerp.services.document_lines import converted_from_memo

    rows = (await session.execute(
        _select(LedgerEntry).where(
            LedgerEntry.company_id == company_id,
            LedgerEntry.entity_id == lot_id,
            LedgerEntry.event_type.in_(("item.fulfilled", "item.status.set")),
        ).order_by(LedgerEntry.id.desc())
    )).scalars().all()

    def latest(event_type: str, doc: str):
        return next((e for e in rows if e.event_type == event_type and (e.data or {}).get("source_doc_id") == doc
                     and (event_type == "item.fulfilled" or stamped_line(e))), None)

    shipped = latest("item.fulfilled", doc_id)
    line_id, recorded = recorded_line(shipped) if shipped is not None else (None, None)
    if shipped is None and (stamp := latest("item.status.set", doc_id)) is not None:
        line_id = stamped_line(stamp)
    elif shipped is None and (memo_id := await converted_from_memo(session, company_id, doc_id, doc_state)):
        sent = latest("item.fulfilled", memo_id)
        line_id = recorded_line(sent)[0] if sent is not None else None
    return line_of_lot(doc_state.get("line_items", []), lot_id, lot_state, recorded, line_id)


async def allocations_naming_lot(session, company_id, lot_id: str) -> dict[tuple[str, str, int], float]:
    """{(doc_id, finalize cycle, line index): quantity} for every current finalize
    allocation that prices a line at this lot, less what cost moves took from it.

    Current means the doc's latest finalize cycle, whether that cycle's JE is
    posted or voided, so a correction reaches a voided invoice when it is restored.
    A doc reverted to draft has no current cycle until it is finalized again."""
    from sqlalchemy import Text, cast

    from celerp.models.ledger import LedgerEntry

    rows = (await session.execute(
        _select(LedgerEntry.entity_id, LedgerEntry.metadata_).where(
            LedgerEntry.company_id == company_id,
            LedgerEntry.event_type == "acc.journal_entry.created",
            cast(LedgerEntry.metadata_, Text).contains(lot_id, autoescape=True),
        )
    )).all()
    moved = await _cost_moves(session, company_id, from_jes={je_id for je_id, _m in rows})
    currency = await company_currency(session, company_id)
    found: dict[tuple[str, str, int], float] = {}
    for je_id, metadata_ in rows:
        doc_id = (metadata_ or {}).get("doc_id")
        allocations = (metadata_ or {}).get("cogs_allocations") or {}
        cycle = _finalize_root(str(doc_id), je_id) if doc_id else None
        if cycle is None or not allocations:
            continue
        doc = await session.get(Projection, {"company_id": company_id, "entity_id": doc_id})
        if doc is None:
            continue
        revert_count = int((doc.state or {}).get("revert_count") or 0)
        if cycle != (f"fin:{revert_count}" if revert_count else "fin"):
            continue
        allocations = await _snapshot_held(session, company_id, metadata_ or {}, allocations, [
            m for e in moved if e["from_je"] == je_id for m in e["moves"]], currency)
        for idx, alloc in allocations.items():
            qty = sum(float(lot.get("qty") or 0) for lot in alloc.get("lots", [])
                      if lot.get("lot_entity_id") == lot_id)
            if qty:
                found[(doc_id, cycle, int(idx))] = qty
    return found


async def _repricings(session, company_id) -> dict[tuple[str, str], dict[int, dict[str, _Dec]]]:
    """(doc id, finalize cycle) -> line index -> lot id -> total cost correction recorded
    against that cycle's allocation of the lot (the item event the correction rides on)."""
    from sqlalchemy import Text, cast

    from celerp.models.ledger import LedgerEntry

    rows = (await session.execute(
        _select(LedgerEntry.entity_id, LedgerEntry.metadata_).where(
            LedgerEntry.company_id == company_id,
            LedgerEntry.entity_type == "item",
            cast(LedgerEntry.metadata_, Text).contains("cogs_repriced", autoescape=True),
        )
    )).all()
    out: dict[tuple[str, str], dict[int, dict[str, _Dec]]] = {}
    for lot_id, metadata_ in rows:
        for rec in (metadata_ or {}).get("cogs_repriced") or []:
            by_lot = out.setdefault((rec.get("doc_id"), rec.get("cycle")), {}).setdefault(int(rec["line"]), {})
            by_lot[lot_id] = money_total((by_lot.get(lot_id, _Dec(0)), rec["amount"]))
    return out


def _repriced(allocations: dict, by_line: dict[int, dict[str, _Dec]], currency: str) -> dict:
    """An allocation identity with the cost corrections recorded against it since
    (_repricings): each allocated lot holds its corrections, added exactly and rounded once,
    and what it holds then is what its units are allocated at. A correction to a lot the
    line no longer holds corrects nothing it holds."""
    if not by_line:
        return allocations
    out = _copy_identity(allocations)
    for idx, by_lot in by_line.items():
        alloc = out.get(str(idx))
        for lot in (alloc or {}).get("lots", []):
            if lot["lot_entity_id"] in by_lot:
                lot["booked"] = max(_Dec(0), money_total((lot["booked"], by_lot[lot["lot_entity_id"]]), currency))
                lot["whole"], lot["value"] = lot["qty"], lot["booked"]
        if alloc is not None:
            _settle(alloc)
    return out


@dataclass
class _Shipments:
    """What invoices shipped, read once for many: per doc, the lots it ships (latest
    fulfillment event for the doc not reversed) and the lots it took back into stock and
    no longer holds, each with the quantity that came back (a lot reversed and then
    reserved to the doc again is still held for it, so it is in neither), and per
    (doc, lot) the line id and line index its latest fulfillment for the doc recorded.

    Only the doc's current issue counts: what it shipped before its last revert to draft
    belongs to the earlier issue, whose costs the revert voided and whose lines may since
    have changed. A lot the doc still holds out (sent_out_by) keeps its earlier history,
    though: the revert is refused while a lot is out, so such a lot means a guard was
    bypassed, and it must still reach the line refusal rather than drop out of the books.
    ``shipped`` lists every lot the doc ever shipped, in any issue, for an invoice no longer
    standing (_legacy_cogs_truth)."""

    out: dict[str, list[Projection]] = field(default_factory=dict)
    shipped: dict[str, list[Projection]] = field(default_factory=dict)
    back: dict[str, list[tuple[Projection, float]]] = field(default_factory=dict)
    recorded: dict[tuple[str, str], tuple[str | None, int | None]] = field(default_factory=dict)


async def _load_rows(session, company_id, entity_ids) -> dict[str, Projection]:
    """The projections of ``entity_ids``, in one query."""
    if not entity_ids:
        return {}
    rows = (await session.execute(_select(Projection).where(
        Projection.company_id == company_id, among(Projection.entity_id, sorted(entity_ids))))).scalars().all()
    return {r.entity_id: r for r in rows}


async def _shipments(session, company_id, doc_ids) -> _Shipments:
    from celerp.models.ledger import LedgerEntry

    result = _Shipments()
    if not doc_ids:
        return result
    rows = (await session.execute(
        _select(LedgerEntry.id, LedgerEntry.entity_id, LedgerEntry.event_type, LedgerEntry.data,
                LedgerEntry.metadata_).where(
            LedgerEntry.company_id == company_id,
            LedgerEntry.entity_type == "item",
            LedgerEntry.event_type.in_(SHIPMENT_EVENTS),
            among(LedgerEntry.data["source_doc_id"].as_string(), sorted(doc_ids)),
        ).order_by(LedgerEntry.id)
    )).all()
    reverted = dict((await session.execute(
        _select(LedgerEntry.entity_id, func.max(LedgerEntry.id)).where(
            LedgerEntry.company_id == company_id,
            among(LedgerEntry.entity_id, sorted(doc_ids)),
            LedgerEntry.event_type == "doc.reverted_to_draft",
        ).group_by(LedgerEntry.entity_id)
    )).all())
    last: dict[tuple[str, str], tuple[str, dict, bool]] = {}
    for entry_id, entity_id, event_type, data, metadata_ in rows:
        key = (str((data or {}).get("source_doc_id")), entity_id)
        last[key] = (event_type, data or {}, entry_id <= reverted.get(key[0], 0))
        if event_type == "item.fulfilled":
            result.recorded[key] = recorded_line(SimpleNamespace(metadata_=metadata_))
    lots = await _load_rows(session, company_id, {lot_id for _doc, lot_id in last})
    for (doc_id, lot_id), (event_type, data, earlier) in sorted(last.items()):
        row = lots.get(lot_id)
        if row is not None:
            result.shipped.setdefault(doc_id, []).append(row)
        if row is None or (earlier and not sent_out_by(row.state or {}, doc_id)):
            continue
        if event_type == "item.fulfilled":
            result.out.setdefault(doc_id, []).append(row)
        elif not ((row.state or {}).get("status") == "reserved" and (row.state or {}).get("status_doc_id") == doc_id):
            result.back.setdefault(doc_id, []).append((row, float(data.get("quantity_restored") or 0)))
    return result


UNPLACED = ""
"""The key cost recognized on older stock not placed yet is read under, when neither
the allocation nor the entry that took it says which account it left (_read_books with
``pending``). Placing the stock puts it on the account placing records (lot_origin._place)."""


@dataclass
class _Books:
    """What reading many invoices' recognized cost needs, read once (_read_books): each
    invoice's allocation identity with every cost correction, cost move and credit since.

    ``relieved`` names, per invoice whose allocation leaves a lot's account out (one an
    older release finalized), the one inventory account its finalize entry took the cost
    from. ``pending`` reads goods awaiting placement under UNPLACED instead of refusing
    them, for readers that only report or count."""

    recognized: dict[str, RecognizedCogs]
    shipments: _Shipments
    payable_codes: frozenset
    relieved: dict[str, str] = field(default_factory=dict)
    pending: bool = False


async def credited_quantities(session, company_id, doc_ids) -> dict[str, dict[int, float]]:
    """Per invoice of ``doc_ids``, per line, the quantity the issued credit notes on it
    credit (not drafts, not voided). A credit note line counts on the invoice line it
    credits: the one linked to the same item (line_item_id), else one of the same SKU (a
    line raised with no lot, or before the line's goods were carved off to ship), the
    first with quantity left to credit. A line with neither (a service or a free-text
    charge) credits no goods."""
    ids = sorted(set(doc_ids))
    if not ids:
        return {}
    notes = (await session.execute(_select(Projection).where(
        Projection.company_id == company_id, Projection.entity_type == "doc",
        Projection.state["doc_type"].as_string() == "credit_note",
        among(Projection.state["original_doc_id"].as_string(), ids)))).scalars().all()
    notes = [n for n in notes if (n.state or {}).get("status") not in ("draft", "void")]
    invoices = await _load_rows(session, company_id, {n.state["original_doc_id"] for n in notes})
    out: dict[str, dict[int, float]] = {}
    for note in sorted(notes, key=lambda n: n.entity_id):
        invoice_id = note.state["original_doc_id"]
        lines = ((invoices[invoice_id].state or {}) if invoice_id in invoices else {}).get("line_items") or []
        per = out.setdefault(invoice_id, {})
        for li in note.state.get("line_items") or []:
            lot_id, qty = line_item_id(li), float(li.get("quantity") or 0)
            sku = str(li.get("sku") or "").strip()
            matched = [i for i, line in enumerate(lines) if lot_id and line_item_id(line) == lot_id]
            matched += [i for i, line in enumerate(lines)
                        if sku and i not in matched and str(line.get("sku") or "").strip() == sku]
            for idx in matched:
                if qty <= 1e-9:
                    break
                line = lines[idx]
                take = min(qty, float(line.get("quantity") or 0) - per.get(idx, 0.0))
                if take > 1e-9:
                    per[idx] = per.get(idx, 0.0) + take
                    qty -= take
    return {doc_id: per for doc_id, per in out.items() if per}


def _less_credited(allocations: dict, credited: dict[int, float], currency: str) -> dict:
    """An allocation identity (_identified) less the goods credit notes credited
    (credited_quantities): a credited line holds that many fewer, its provisional quantity
    first, then its lots from the last allocated, each giving up what it holds for the
    units cancelled (_release)."""
    if not credited:
        return allocations
    out = _copy_identity(allocations)
    for idx, qty in credited.items():
        if str(idx) in out:
            _release(out[str(idx)], qty, currency)
    return out


def _relieved_account(settings: dict, row: Projection | None, recognized: RecognizedCogs) -> str | None:
    """The one inventory account an invoice's finalize entry ``row`` took the cost of the
    allocated lots naming no account from: the only account it relieved beyond those the
    allocation names, else the only account it relieved. None when that is not one account."""
    relief = {code for code, amount in _inventory_relief(settings, [row] if row is not None else []).items()
              if amount > 0.005}
    named = {lot["account"] for alloc in recognized.allocations.values() for lot in alloc.get("lots") or []
             if lot.get("account")}
    left = relief - named
    return next(iter(left)) if len(left) == 1 else (next(iter(relief)) if len(relief) == 1 else None)


async def _read_books(session, company_id, doc_ids, legacy: dict[str, dict] | None = None, *,
                      pending: bool = False) -> _Books:
    """The recognitions, shipments and cost corrections of ``doc_ids``, less the goods
    credit notes credited on them, with every lot they name loaded into the session, in a
    fixed number of queries. ``legacy`` as for _recognitions, ``pending`` as for _Books."""
    recognized = await _recognitions(session, company_id, doc_ids, legacy)
    repriced = await _repricings(session, company_id)
    credited = await credited_quantities(session, company_id, recognized)
    currency = await company_currency(session, company_id)
    for doc_id, r in recognized.items():
        recognized[doc_id] = RecognizedCogs(cycle=r.cycle, je_id=r.je_id, seq=r.seq, allocations=_less_credited(
            _repriced(r.allocations, repriced.get((doc_id, r.cycle), {}), currency),
            credited.get(doc_id, {}), currency))
    shipments = await _shipments(session, company_id, set(recognized))
    await _load_rows(session, company_id, {lot["lot_entity_id"] for r in recognized.values()
                                           for alloc in r.allocations.values() for lot in alloc.get("lots") or []})
    settings = await current_settings(session, company_id)
    bare = {doc_id: r for doc_id, r in recognized.items()
            if any(not lot.get("account") for alloc in r.allocations.values() for lot in alloc.get("lots") or [])}
    entries = await _load_rows(session, company_id, {r.je_id for r in bare.values()})
    relieved = {doc_id: code for doc_id, r in bare.items()
                if (code := _relieved_account(settings, entries.get(r.je_id), r)) is not None}
    return _Books(recognized=recognized, shipments=shipments,
                  payable_codes=frozenset(scope_codes(settings, R.CONSIGNOR_PAYABLE)),
                  relieved=relieved, pending=pending)


async def _sold_key(session, company_id, lot_id: str, state: dict, books: _Books) -> str:
    """sold_lot_key of a lot, or UNPLACED for goods of the company's own awaiting
    placement when ``books`` reads them (``pending``)."""
    if books.pending and not is_consigned(state) and not state.get(LOT_ACCOUNT_FIELD):
        return UNPLACED
    return await sold_lot_key(session, company_id, lot_id, state)


def _placed(shipments: _Shipments, doc_id: str, doc_state: dict):
    """The invoice's lots out and back in its current issue, each with the index of the line
    it is on (None when no line holds it)."""
    def _line(lot: Projection) -> int | None:
        line_id, recorded = shipments.recorded.get((doc_id, lot.entity_id), (None, None))
        return line_of_lot(doc_state.get("line_items", []), lot.entity_id, lot.state or {}, recorded, line_id)

    return ([(lot, _line(lot)) for lot in shipments.out.get(doc_id, [])],
            [(lot, qty, _line(lot)) for lot, qty in shipments.back.get(doc_id, [])])


def _unplaced_params(doc_id: str, doc_state: dict, lots) -> dict:
    return {"doc": _doc_number(doc_id, doc_state),
            "items": ", ".join(str((lot.state or {}).get("sku") or lot.entity_id) for lot in lots)}


async def unplaced_shipments(session, company_id, doc_id: str, doc_state: dict) -> dict | None:
    """The params of error.cogs_line_unknown_out when goods the invoice shipped or took back
    in its current issue are on none of its lines, else None. Only data an earlier release
    saved holds such goods: an issued invoice keeps its lines now."""
    out, back = _placed(await _shipments(session, company_id, {doc_id}), doc_id, doc_state)
    unknown = [lot for lot, idx in out if idx is None] + [lot for lot, _qty, idx in back if idx is None]
    return _unplaced_params(doc_id, doc_state, unknown) if unknown else None


async def _cogs_line_unknown_key(session, company_id, doc_id: str, doc_state: dict, still_out: bool) -> str:
    """The refusal for goods no line of the invoice holds, by the way out the app takes: a new
    issue (Revert to Draft, then Issue Invoice) places goods that came back, so its advice
    follows the revert rule (celerp_docs.routes.revert_check), read as the invoice stands once
    this refusal undoes the action. Nothing refused names the revert; payments alone name
    voiding them first. Anything else, or goods still out, which no revert takes back, leaves
    no step to take, so it asks for a report."""
    from celerp_docs.routes import revert_check

    from celerp.services.units import read_company_units

    reasons = (await revert_check(session, company_id, doc_id, doc_state, await read_company_units(session, company_id),
                                  as_locked=True)).reasons
    if still_out:
        reasons.append("out")
    if not reasons:
        return "error.cogs_line_unknown"
    return "error.cogs_line_unknown_paid" if reasons == ["payments"] else "error.cogs_line_unknown_out"


async def _recognized_by_account(
    session, company_id, doc_id: str, doc_state: dict, books: _Books,
) -> tuple[dict[str, _Dec], dict[int, dict[str, _Dec]], dict[int, float], dict[int, list[dict]]]:
    """What an invoice recognizes today, per inventory account, in two parts: the actual
    cost of the lots it shipped, each to the cent, and, per line, what its allocation still
    holds for the goods it has not shipped (with every cost correction since), with the
    quantity not shipped and the allocated lots still holding them (_identified).

    Goods shipped or taken back leave the allocated lot they came from (the lot, or the one
    it was split off), giving up what that lot holds for them (_take), so a line of a $10
    unit and a $90 unit that ships the $90 one still holds $10. Goods the allocation names
    no lot for leave its provisional quantity first, then its lots from the last allocated.
    Raises Refused when a lot shipped or returned in this issue cannot be matched to one of
    the invoice's lines."""
    recognized = books.recognized[doc_id]
    shipped: dict[str, _Dec] = {}
    held: dict[int, dict[str, _Dec]] = {}
    unshipped_qty: dict[int, float] = {}
    remaining: dict[int, list[dict]] = {}

    # Every lot shipped or returned must be on exactly one line; the refusal names them all.
    out, back = _placed(books.shipments, doc_id, doc_state)
    unknown_out = [lot for lot, idx in out if idx is None]
    unknown = unknown_out + [lot for lot, _qty, idx in back if idx is None]
    if unknown:
        raise Refused(await _cogs_line_unknown_key(session, company_id, doc_id, doc_state, bool(unknown_out)),
                      **_unplaced_params(doc_id, doc_state, unknown))
    currency = await company_currency(session, company_id)
    gone: dict[int, list[tuple[str, float]]] = {}
    # Each lot shipped takes what the books carry it at, to the cent (as booked_value): a
    # total of raw costs rounded once would leave a cent on the account with no lot.
    for lot, idx in out:
        cost = round_money(lot_cost_of_sale(lot.state or {}), currency)
        if cost:
            key = await _sold_key(session, company_id, lot.entity_id, lot.state or {}, books)
            shipped[key] = money_total((shipped.get(key, _Dec(0)), cost))
        gone.setdefault(idx, []).append((lot.entity_id, float((lot.state or {}).get("quantity") or 0)))
    for lot, qty, idx in back:
        gone.setdefault(idx, []).append((lot.entity_id, qty))
    for idx, alloc in _copy_identity(recognized.allocations).items():
        allocated = list(alloc["lots"])
        for lot_id, qty in gone.get(int(idx), []):
            origin = await _allocated_origin(session, company_id, lot_id, {lot["lot_entity_id"] for lot in alloc["lots"]})
            lot = next((lot for lot in alloc["lots"] if lot["lot_entity_id"] == origin), None)
            taken = min(to_decimal(qty), to_decimal(lot.get("qty"))) if lot is not None else _Dec(0)
            if taken > 0:
                _take(lot, taken, currency)
            _release(alloc, to_decimal(qty) - taken, currency)
        _settle(alloc)
        units = sum(float(lot.get("qty") or 0) for lot in alloc["lots"]) + alloc["provisional_qty"]
        if units <= 1e-9:
            continue
        by_key = held.setdefault(int(idx), {})
        for lot in alloc["lots"]:
            if lot["booked"]:
                key = await _allocated_lot_key(session, company_id, lot, books, doc_id)
                by_key[key] = money_total((by_key.get(key, _Dec(0)), lot["booked"]))
        # Value on the quantity no lot names (an imported line's undelivered goods) sits on
        # the accounts the line's goods were allocated from, by their allocated value.
        if alloc["provisional"]["booked"] and allocated:
            keys = [await _allocated_lot_key(session, company_id, lot, books, doc_id) for lot in allocated]
            for key, share in zip(keys, booked_shares([Booked(None, to_decimal(lot["value"])) for lot in allocated],
                                                      alloc["provisional"]["booked"], currency)):
                by_key[key] = money_total((by_key.get(key, _Dec(0)), share))
        unshipped_qty[int(idx)] = units
        remaining[int(idx)] = alloc["lots"]
    return shipped, held, unshipped_qty, remaining


@dataclass(frozen=True)
class UnshippedClaim:
    """Goods on hand a finalized invoice costed and has not shipped: ``qty`` units of
    lot ``lot_id`` on line ``line``, ``amount`` of the invoice's recognized cost on
    ``key``, and the value the lot holds now (``on_hand``). A claim read for its quantity
    only (unshipped_claims, not costed) has no key and no amount. A claim moving to another
    invoice (moved_costs) has ``left``: the units of the lot its invoice still holds after.
    ``allocated`` is the lot of the invoice's allocation the goods were set aside from, which
    ``lot_id`` holds now (the lot itself, a part split off it, or the lot it merged into)."""

    doc_id: str
    line: int
    lot_id: str
    qty: float
    key: str | None
    amount: float
    on_hand: _Dec
    left: float = 0.0
    allocated: str | None = None


class LotTaken(str, Enum):
    """How much of a lot another open invoice held a shipment takes from it (create_for_cost_moves,
    and the fulfill route for a lot shipped whole): all of it, so that invoice can no longer ship
    the lot, or part, so it has less of it to ship."""

    ALL = "all"
    PART = "part"


def taken_entry(*, sku, name, takes, lot_id, doc_id, doc_number) -> dict:
    """One lot a shipment takes from another open invoice (create_for_cost_moves, and the
    fulfill route for a lot shipped whole): the lot's ``sku`` and ``name``, ``takes`` (a
    LotTaken value) and the ``doc_number`` of the invoice it is taken from, with their ids. Every
    leaf is text, or None when the record holds nothing there, whatever type the stored lot or
    invoice holds (an item PATCH keeps a SKU sent as a number), so the entries sort and are
    worded alike."""
    leaves = {"sku": sku, "name": name, "takes": takes, "lot_id": lot_id, "doc_id": doc_id, "doc_number": doc_number}
    return {k: None if v is None or v == "" else str(v) for k, v in leaves.items()}


def _on_hand_value(row: Projection, currency: str) -> _Dec | None:
    """The value goods a lot holds in stock carry, to the cent as the books carry each lot,
    or None when it holds none: owned stock at its booked value (booked_value), consigned
    goods of a stock type at their recorded cost, owed to the consignor."""
    if held_value(row) is not None:
        return booked_value(row, currency)
    if is_consigned(row.state or {}) and in_stock(row.state) and is_stock_type(row.state):
        return round_money(recorded_value(row.state or {}), currency)
    return None


async def _held_where(session, company_id, lot_ids: set[str]) -> dict[str, list[Projection]]:
    """Per lot, the lots that hold its goods: the lot, then the parts split off it and the
    lot it was merged into, and theirs in turn (account_roles.lineage). Goods made into
    something else or that came back from a customer are other goods."""
    rows: dict[str, Projection] = {}
    parts: dict[str, list[str]] = {}
    for row, parent, link in await lineage(session, company_id, sorted(lot_ids)):
        rows[row.entity_id] = row
        if link == "split_from":
            parts.setdefault(parent, []).append(row.entity_id)
    out: dict[str, list[Projection]] = {}
    for root in sorted(lot_ids & set(rows)):
        members: list[str] = [root]
        for lot_id in members:
            into = (rows[lot_id].state or {}).get("merged_into")
            members += [m for m in (*parts.get(lot_id, []), into) if m in rows and m not in members]
        out[root] = [rows[m] for m in members]
    return out


_LOT_LINKS = ("split_from", "merged_into")


async def _lot_family(session, company_id, lot_ids) -> set[str]:
    """``lot_ids`` and every lot joined to them by a split or a merge, either way: the
    only lots whose goods an invoice holding one of them can hold (_held_where)."""
    return (await _lot_families(session, company_id, {None: lot_ids}))[None]


async def _lot_families(session, company_id, groups: dict) -> dict:
    """_lot_family of each group of lots ({key: lot ids}), read in the queries one family
    of all of them takes: each split or merge found on the way is kept as a link, and
    each group follows the links from its own lots."""
    links: dict[str, set[str]] = {}
    reached: set[str] = set()
    frontier = {str(i) for ids in groups.values() for i in ids if i}
    while frontier:
        reached |= frontier
        rows = (await session.execute(_select(Projection).where(
            Projection.company_id == company_id, Projection.entity_type == "item",
            or_(Projection.entity_id.in_(sorted(frontier)),
                *(Projection.state[key].as_string().in_(sorted(frontier)) for key in _LOT_LINKS))))).scalars().all()
        found = {r.entity_id for r in rows}
        for r in rows:
            for other in ((r.state or {}).get(k) for k in _LOT_LINKS):
                if other:
                    links.setdefault(r.entity_id, set()).add(str(other))
                    links.setdefault(str(other), set()).add(r.entity_id)
                    found.add(str(other))
        frontier = found - reached
    families = {}
    for key, ids in groups.items():
        family, todo = set(), [str(i) for i in ids if i]
        while todo:
            if (lot := todo.pop()) not in family:
                family.add(lot)
                todo += links.get(lot, ())
        families[key] = family
    return families


async def _open_invoices(session, company_id, *, exclude: str | None, lots=None) -> dict[str, dict]:
    """{doc id: state} of the finalized invoices not shipped in full, leaving out
    ``exclude``. Given ``lots``, only those that may hold goods of their family
    (_lot_family): whose lines name one of its lots, or whose live cost snapshot does."""
    from sqlalchemy import Text, cast

    from celerp.models.ledger import LedgerEntry

    query = _select(Projection).where(
        Projection.company_id == company_id, Projection.entity_type == "doc",
        Projection.state["doc_type"].as_string() == "invoice")
    if lots is not None:
        family = sorted(await _lot_family(session, company_id, lots))
        if not family:
            return {}
        named = [cast(Projection.state, Text).contains(f'"{lot_id}"', autoescape=True) for lot_id in family]
        snapshots = (await session.execute(_select(LedgerEntry.entity_id).where(
            LedgerEntry.company_id == company_id,
            LedgerEntry.event_type == "acc.journal_entry.created",
            LedgerEntry.entity_id.like("je:auto:%:fin%"),
            or_(*(cast(LedgerEntry.metadata_, Text).contains(f'"{lot_id}"', autoescape=True)
                  for lot_id in family))))).scalars().all()
        ids = {je[len("je:auto:"):].split(":fin", 1)[0] for je in snapshots}
        query = query.where(or_(*named, Projection.entity_id.in_(sorted(ids))))
    out: dict[str, dict] = {}
    for doc in (await session.execute(query)).scalars().all():
        state = doc.state or {}
        if (doc.entity_id == exclude or state.get("status") in ("draft", "void")
                or state.get("fulfillment_status") == "fulfilled"):
            continue
        out[doc.entity_id] = state
    return out


def _hold_order(state: dict | None, doc_id: str) -> int:
    """Where an invoice's claim looks first among the lots holding its goods: a part
    reserved for this invoice holds its goods, a part reserved for another holds that
    one's, and the rest come between, in lineage order (the sort is stable)."""
    state = state or {}
    if state.get("status") != "reserved" or not state.get("status_doc_id"):
        return 1
    return 0 if state.get("status_doc_id") == doc_id else 2


async def unshipped_claims(session, company_id, *, exclude: str | None = None,
                           states: dict[str, dict] | None = None, costed: bool = True,
                           lots=None, unplaced: bool = False) -> list[UnshippedClaim]:
    """Every claim finalized invoices hold on goods still on hand (UnshippedClaim), in
    the order the invoices were finalized, leaving out the invoice ``exclude``. A lot in
    ``states`` ({lot id: state}) is read as holding that state instead of its own, which
    is how a change is judged against the claims held before it. Not ``costed``, claims
    carry quantities only (no account key, no amount), so goods whose inventory account
    was never recorded are still counted where only how many are held matters, and an
    invoice finalized before cost snapshots existed holds the goods its lines name.
    Given ``lots``, only the claims on goods of their family are read, from only the
    invoices that may hold them (_open_invoices), which is every claim on those lots.
    ``unplaced`` (and not ``costed``) reads goods of an older release awaiting placement
    under the account their invoice's finalize entry relieved, else UNPLACED, instead of
    refusing them; posting paths leave it off, so they still refuse unplaced goods.

    Claims follow the goods, never a label: an invoice holds the lots its lines were
    allocated and the lots their goods went to, whatever SKU any of them or the line names.

    Only invoices that are final and not shipped in full count: not drafts, not voided.
    A line's unshipped goods are what each of its allocated lots still holds. The goods of an allocated lot are wherever they went
    while still in stock: the lot itself, the parts split off it, and the lot it was
    merged into (_held_where), each up to what it still holds less what earlier claims
    took from it, a part reserved for the invoice first (_hold_order). Each claims what its
    allocated lot holds for those units (_recognized_by_account, _take), so the claims on
    an allocated lot add up to what it holds when all its goods are found. Goods no longer
    in stock claim nothing: they left stock some other way."""
    open_docs = await _open_invoices(session, company_id, exclude=exclude, lots=lots)
    books = await _read_books(session, company_id, open_docs, legacy=None if costed else open_docs,
                              pending=unplaced or not costed)
    held_where = await _held_where(session, company_id, {
        lot["lot_entity_id"] for recognized in books.recognized.values()
        for alloc in recognized.allocations.values() for lot in alloc.get("lots") or []})
    claims: list[UnshippedClaim] = []
    currency = await company_currency(session, company_id)
    # What each lot still holds is shared by every claim on it, so one tally runs across
    # all invoices in finalize order: a later claim takes what an earlier one left, which
    # may be a part split off the lot it was allocated from.
    used: dict[str, float] = {}
    for doc_id, recognized in sorted(books.recognized.items(), key=lambda d: (d[1].seq, d[0])):
        *_, remaining = await _recognized_by_account(session, company_id, doc_id, open_docs[doc_id], books)
        for idx, lots_left in sorted(remaining.items()):
            for lot in lots_left:
                # The goods of each allocated lot claim what it holds for them (_take, by
                # units): a lot set aside at no cost still holds its claim, and goods no longer
                # in stock claim nothing. Where they are spread over parts split off it (or the
                # lot it merged into), each part takes of that the share the value it carries
                # for those units gives it (booked_shares): a split records how the lot's value
                # was divided, so the part that ships carries the claim its value moves.
                piece = {**lot, "whole": lot["qty"], "value": lot["booked"]}
                key = await _allocated_lot_key(session, company_id, lot, books, doc_id) if costed else None
                members = [SimpleNamespace(entity_id=m.entity_id, state=states[m.entity_id],
                                           consignment_flag=m.consignment_flag)
                           if states and m.entity_id in states else m
                           for m in held_where.get(lot["lot_entity_id"], [])]
                found: list[tuple[object, float, _Dec]] = []
                left = float(piece["qty"])
                for member in sorted(members, key=lambda m: _hold_order(m.state, doc_id)):
                    value = _on_hand_value(member, currency)
                    has = float((member.state or {}).get("quantity") or 0)
                    qty = min(left, has - used.get(member.entity_id, 0.0))
                    if value is None or qty <= 1e-9:
                        continue
                    used[member.entity_id] = used.get(member.entity_id, 0.0) + qty
                    left -= qty
                    found.append((member, qty, value))
                taken = _take(piece, sum(qty for _m, qty, _v in found), currency)
                carried = [Booked(value * to_decimal(qty) / to_decimal(member.state["quantity"]), to_decimal(qty))
                           for member, qty, value in found]
                shares = booked_shares(carried, taken, currency) if found else []
                for (member, qty, value), amount in zip(found, shares):
                    claims.append(UnshippedClaim(doc_id=doc_id, line=idx, lot_id=member.entity_id, qty=qty, key=key,
                                                 amount=to_stored_float(amount) if costed else 0.0, on_hand=value,
                                                 allocated=lot["lot_entity_id"]))
    return claims


async def set_aside(session, company_id, lots) -> dict[str, dict[str, float]]:
    """Per lot of ``lots`` that finalized invoices have costed and not shipped
    (unshipped_claims), {invoice number: quantity}. Counted by quantity, so goods an
    invoice holds at no recorded cost count too."""
    ids = {row.entity_id for row in lots}
    out: dict[str, dict[str, float]] = {}
    for claim in await unshipped_claims(session, company_id, costed=False, lots=ids):
        if claim.lot_id not in ids:
            continue
        number = await _doc_number_of(session, company_id, claim.doc_id)
        held = out.setdefault(claim.lot_id, {})
        held[number] = held.get(number, 0.0) + claim.qty
    return out


async def other_invoices_naming(session, company_id, doc_id: str, lot_ids) -> dict[str, list[dict]]:
    """Per lot of ``lot_ids``, the open invoices other than ``doc_id`` whose lines name it
    (_open_invoices): ``[{doc_id, doc_number, qty}]``, by invoice number. Whatever cost, if
    any, they hold it at: an invoice that names a lot cannot ship it once it is gone."""
    ids = {str(i) for i in lot_ids if i}
    if not ids:
        return {}
    out: dict[str, list[dict]] = {}
    for other, state in (await _open_invoices(session, company_id, exclude=doc_id, lots=ids)).items():
        number = _doc_number(other, state)
        named: dict[str, float] = {}
        for li in state.get("line_items") or []:
            lot = str(line_item_id(li) or "")
            if lot in ids:
                named[lot] = named.get(lot, 0.0) + stock_quantity(li)
        for lot, qty in named.items():
            out.setdefault(lot, []).append({"doc_id": other, "doc_number": number, "qty": qty})
    for docs in out.values():
        docs.sort(key=lambda d: (d["doc_number"], d["doc_id"]))
    return out


def _doc_number(doc_id: str, state: dict) -> str:
    """The number a reader knows document ``doc_id`` by."""
    return str(state.get("doc_number") or state.get("ref_id") or doc_id)


async def _doc_number_of(session, company_id, doc_id: str) -> str:
    doc = await session.get(Projection, {"company_id": company_id, "entity_id": doc_id})
    return _doc_number(doc_id, (doc.state if doc is not None else None) or {})


async def refuse_stranding_set_aside(session, company_id, lot_id: str, before: dict, after: dict,
                                     *, exclude: str | None = None, moves_cost: bool = False) -> None:
    """Goods a finalized invoice has costed and not shipped stay for that invoice: it
    already gave up their cost, so any other way out of stock (an adjustment, an edit or
    import of the quantity, a write-off, a count, a return to the supplier, an undone
    receipt, production, making them into something else, archiving, expiring, or sending
    them out on memo) would give it up a second time.

    Judged on one change to lot ``lot_id`` (its state ``before`` and ``after``), as every
    item event applies (events.engine._item_applied), so no writer can go around it. The
    claims held before the change (unshipped_claims, with the lot read as ``before``) are
    compared with those held after it, line by line: a change that leaves a line holding
    fewer of its goods is refused, naming the invoices. Goods that move to a part split
    off the lot are still held, so that change passes; units no invoice holds leave as
    before. A lot an invoice holds cannot be archived, expired, merged into another lot or
    sent out on memo while it holds any of it: the invoice's line names this lot, so it
    could no longer ship them.

    Only stock-type lots hold goods (lot_origin.ready_to_ship), so changing a lot to a
    service or another type that holds no stock takes its goods out of stock. Invoice
    ``exclude`` is left out of both sides: it is the invoice the change ships goods for.
    When that shipment ``moves_cost`` (it has a cost snapshot, so the cost of goods it
    takes from another invoice's set-aside moves with them, moved_costs), the claims of
    invoices with a cost snapshot are left out too; an invoice with none has no cost to
    move, so the goods it holds stay refused to every other shipment.

    A caller may judge a change before writing it, as split_off_child does for goods
    leaving stock through a part carved off the lot: ``after`` is read as the lot's state.

    Refused with lots.held_for_invoice_floor or lots.held_for_invoice_leave, naming the
    invoices and the next step (ship the invoice, or release the goods by voiding it or
    changing its line).

    Takes the company lock first, as finalize does, so a finalize in flight is either
    seen or waits for this transaction (emit_event takes it before the row lock)."""
    from fastapi import HTTPException

    from celerp.services.lot_origin import RETIRED, ready_to_ship

    await lock_company(session, company_id)
    was = await unshipped_claims(session, company_id, exclude=exclude, states={lot_id: before},
                                 costed=False, lots={lot_id})
    if moves_cost:
        costed = {d for d in {c.doc_id for c in was} if await recognized_cogs(session, company_id, d) is not None}
        was = [c for c in was if c.doc_id not in costed]
    held_here: dict[str, float] = {}
    for claim in was:
        if claim.lot_id == lot_id:
            held_here[claim.doc_id] = held_here.get(claim.doc_id, 0.0) + claim.qty
    if not held_here:
        return
    status = str(after.get("status") or "").lower()
    leaves = not ready_to_ship(after)
    if not (leaves and (status in RETIRED or status in ("memo_out", "merged"))):
        def cover(claims) -> dict[tuple[str, int], float]:
            out: dict[tuple[str, int], float] = {}
            for claim in claims:
                out[(claim.doc_id, claim.line)] = out.get((claim.doc_id, claim.line), 0.0) + claim.qty
            return out

        held, now = cover(was), cover(c for c in await unshipped_claims(session, company_id, exclude=exclude,
                                                                        states={lot_id: after},
                                                                        costed=False, lots={lot_id})
                                      if not moves_cost or c.doc_id not in costed)
        lost = sum(max(0.0, qty - now.get(key, 0.0)) for key, qty in held.items())
        if lost <= 1e-9:
            return
    # Archived, expired, merged and memo stock is no longer free to ship from this lot: an
    # invoice holding any of it is refused outright.
    numbers = sorted({await _doc_number_of(session, company_id, d) for d in held_here})
    params = {"sku": after.get("sku") or before.get("sku") or lot_id, "qty": f"{sum(held_here.values()):g}",
              "docs": ", ".join(numbers)}
    next_step = ("Ship that invoice, or release the goods by voiding it or changing its line, "
                 "then try again.")
    lead = (f"{params['sku']}: {params['qty']} of this lot are set aside for invoice {params['docs']}, "
            "which has not shipped them, so the lot")
    if leaves:
        detail = refusal("lots.held_for_invoice_leave", f"{lead} cannot leave stock. {next_step}", **params)
    else:
        floor = f"{float(after.get('quantity') or 0) + lost:g}"
        detail = refusal("lots.held_for_invoice_floor", f"{lead} cannot go below {floor}. {next_step}",
                         **params, floor=floor)
    raise HTTPException(status_code=409, detail=detail)


async def held_short(session, company_id, doc_id: str, doc_state: dict) -> set[str]:
    """The lots of invoice ``doc_id``'s lines whose goods still on hand fall short of
    what it costed and has not shipped (unshipped_claims): goods it set aside that left
    stock or went to another invoice. Empty when it still holds every unit."""
    books = await _read_books(session, company_id, [doc_id])
    if doc_id not in books.recognized:
        return set()
    _shipped, _held, unshipped, _lots = await _recognized_by_account(session, company_id, doc_id, doc_state, books)
    lots = {lot["lot_entity_id"] for alloc in books.recognized[doc_id].allocations.values()
            for lot in alloc.get("lots") or []}
    claimed: dict[int, float] = {}
    for claim in await unshipped_claims(session, company_id, lots=lots):
        if claim.doc_id == doc_id:
            claimed[claim.line] = claimed.get(claim.line, 0.0) + claim.qty
    return {lot["lot_entity_id"] for idx, alloc in books.recognized[doc_id].allocations.items()
            if unshipped.get(int(idx), 0.0) - claimed.get(int(idx), 0.0) > 1e-9
            for lot in alloc.get("lots") or []}


async def taken_back_by_consignor(session, company_id, doc_id: str, doc_state: dict) -> list[str]:
    """The numbers of the consignments that took back goods invoice ``doc_id`` costed
    and has not shipped, when what is still held of them falls short of what the invoice
    set aside: those goods are the consignor's again and the invoice cannot hold them.
    Empty when the invoice still holds every unit it set aside."""
    short = await held_short(session, company_id, doc_id, doc_state)
    if not short:
        return []
    members = {row.entity_id for rows in (await _held_where(session, company_id, short)).values() for row in rows}
    consignments = (await session.execute(_select(Projection).where(
        Projection.company_id == company_id, Projection.entity_type == "doc",
        Projection.state["doc_type"].as_string() == "consignment_in"))).scalars().all()
    return sorted(str(c.state.get("doc_number") or c.state.get("ref_id") or c.entity_id) for c in consignments
                  if any(r.get("item_id") in members for r in (c.state or {}).get("returned_items") or []))


async def recognized_unshipped(session, company_id) -> dict[str, _Dec]:
    """Per inventory account, the cost finalized invoices have recognized for goods they
    have not shipped: relieved from the books at finalize while the lots are still on hand.
    The books check and the stock oracles count it as stock the books already gave up.

    A lot counts at most once, however many invoices costed it: each claim, in the order
    the invoices were finalized, counts only up to what the lot still holds after the
    claims before it, so goods two invoices costed, or that left stock another way,
    still show as a gap.

    Goods an older release left with no account are read as unshipped_claims reads them
    with ``unplaced``, so placing that stock (lot_origin._place) and the books check can
    count them before the stock is placed."""
    left: dict[str, _Dec] = {}
    total: dict[str, _Dec] = {}
    for claim in await unshipped_claims(session, company_id, unplaced=True):
        room = left.setdefault(claim.lot_id, claim.on_hand)
        take = max(_Dec(0), min(to_decimal(claim.amount), room))
        left[claim.lot_id] = money_total((room, take.copy_negate()))
        code = split_party_key(claim.key)[0]
        total[code] = money_total((total.get(code, 0), take))
    return total


_COST_MOVE_IDS = "je:auto:%:cost-move:%"


async def _cost_moves(session, company_id, *, from_jes: set[str] | None = None,
                      doc_id: str | None = None) -> list[dict]:
    """The metadata of every cost move (create_for_cost_moves) taken from one of the
    finalize JEs ``from_jes``, or into or out of invoice ``doc_id``."""
    from celerp.models.ledger import LedgerEntry

    if from_jes is not None and not from_jes:
        return []
    query = _select(LedgerEntry.metadata_).where(
        LedgerEntry.company_id == company_id,
        LedgerEntry.event_type == "acc.journal_entry.created",
        LedgerEntry.entity_id.like(_COST_MOVE_IDS),
    )
    if from_jes is not None:
        query = query.where(among(LedgerEntry.metadata_["from_je"].as_string(), sorted(from_jes)))
    if doc_id is not None:
        query = query.where(or_(LedgerEntry.metadata_["doc_id"].as_string() == doc_id,
                                LedgerEntry.metadata_["from_doc_id"].as_string() == doc_id))
    return [m for m in (await session.execute(query)).scalars().all() if m]


async def moved_costs(session, company_id, *, doc_id: str, cycle_tag: str,
                      taken: dict[str, float]) -> dict[str, list[UnshippedClaim]]:
    """The claims other open invoices hold on goods invoice ``doc_id`` is about to ship,
    that shipping them leaves no goods for: ``taken`` is the quantity it ships from each
    lot, read while the lots still hold it (after any split). A lot keeps what remains in
    stock for the invoices that took it first; the claims the shipment leaves uncovered
    are the latest ones. Returns {source doc id: [claim, with the quantity moving]}."""
    if not taken:
        return {}
    rows = await _load_rows(session, company_id, set(taken))
    currency = await company_currency(session, company_id)
    claims = [c for c in await unshipped_claims(session, company_id, exclude=doc_id, lots=set(taken))
              if c.lot_id in taken]
    moving: dict[str, list[UnshippedClaim]] = {}
    for lot_id, take in taken.items():
        row = rows.get(lot_id)
        on = [c for c in claims if c.lot_id == lot_id]
        # Quantities exact (Decimal), so a claim moving whole takes exactly its amount.
        remaining = to_decimal((row.state or {}).get("quantity") or 0) - to_decimal(take) if row is not None else _Dec(0)
        over = min(to_decimal(take), sum((to_decimal(c.qty) for c in on), _Dec(0)) - max(remaining, _Dec(0)))
        moved: list[tuple[UnshippedClaim, _Dec]] = []
        for claim in reversed(on):
            if over <= 0:
                break
            qty = min(to_decimal(claim.qty), over)
            over -= qty
            moved.append((claim, qty))
        # What each invoice still holds of the lot once its moving units are gone.
        units_left = {c.doc_id: _Dec(0) for c, _ in moved}
        for c in on:
            if c.doc_id in units_left:
                units_left[c.doc_id] += to_decimal(c.qty)
        for c, qty in moved:
            units_left[c.doc_id] -= qty
        for claim, qty in moved:
            moving.setdefault(claim.doc_id, []).append(
                UnshippedClaim(doc_id=claim.doc_id, line=claim.line, lot_id=lot_id, qty=to_float(qty), key=claim.key,
                               amount=to_stored_float(booked_shares(
                                   [Booked(to_decimal(claim.amount), to_decimal(claim.qty))], [qty], currency)[0]),
                               on_hand=claim.on_hand, left=to_float(max(units_left[claim.doc_id], _Dec(0))),
                               allocated=claim.allocated))
    return moving


async def create_for_cost_moves(session, *, company_id, user_id, doc_id: str, doc_number: str, cycle_tag: str,
                                moving: dict[str, list[UnshippedClaim]], ts: str | None,
                                post: bool = True) -> list[dict]:
    """Move the cost of goods invoice ``doc_id`` ships from the open invoices that had set
    them aside (moved_costs): one entry per invoice, Dr cost of goods sold for the shipper,
    Cr cost of goods sold for the other, at the cost that invoice set them aside at.
    Inventory is not touched: it gave the goods up once, when they were set aside. The
    other invoice holds that many fewer units (recognized_cogs) and is costed for them
    when it ships. Returns the invoices the goods were taken from, for the notice: a
    taken_entry for each lot, ``takes`` all the invoice held of it or part. Without ``post``
    (a preview) it posts nothing and returns the same notice."""
    if not moving:
        return []
    currency = await company_currency(session, company_id)
    # Rule V: each side on the accounts that invoice's posted entries booked its cost of sales on.
    cogs_of = {d: await booked_role_weights(session, company_id, await cogs_legs(session, company_id, [d]), R.COGS)
               for d in {doc_id, *moving}} if post else {}
    sources = await _recognitions(session, company_id, list(moving))
    rows = await _load_rows(session, company_id, set(moving) | {c.lot_id for cs in moving.values() for c in cs})
    notice: list[dict] = []
    for from_doc, claims in sorted(moving.items()):
        source = sources.get(from_doc)
        if source is None:
            continue
        from_state = (rows[from_doc].state or {}) if from_doc in rows else {}
        from_number = from_state.get("doc_number") or from_state.get("ref_id") or from_doc
        amount = money_total((c.amount for c in claims), currency)
        skus = sorted({str((rows[c.lot_id].state or {}).get("sku") or "") for c in claims if c.lot_id in rows})
        if post:
            await _emit_auto_posted_je(
                session, company_id=company_id, user_id=user_id,
                je_id=f"je:auto:{doc_id}:cost-move:{cycle_tag}:{from_doc}", record_id=doc_id,
                idem_create=je_idempotency_key(doc_id, f"cost_move:{cycle_tag}:{from_doc}", "c"),
                idem_posted=je_idempotency_key(doc_id, f"cost_move:{cycle_tag}:{from_doc}", "p"),
                memo=f"Cost of {', '.join(skus)} moved from {from_number} to {doc_number}, which shipped them",
                ts=ts, currency=currency,
                entries=[*(_line(code, R.COGS, debit=a) for code, a in split_on_weights(cogs_of[doc_id], amount, currency)),
                         *(_line(code, R.COGS, credit=a) for code, a in split_on_weights(cogs_of[from_doc], amount, currency))],
                metadata_={"trigger": "doc.cost_moved", "doc_id": doc_id, "from_doc_id": from_doc,
                           "from_je": source.je_id,
                           "moves": [{"line": c.line, "lot_id": c.lot_id, "from_lot": c.allocated, "qty": c.qty,
                                      "key": c.key, "amount": c.amount} for c in claims]},
            )
        for lot_id in dict.fromkeys(c.lot_id for c in claims):
            lot = (rows[lot_id].state or {}) if lot_id in rows else {}
            takes = LotTaken.PART if any(c.left > 1e-9 for c in claims if c.lot_id == lot_id) else LotTaken.ALL
            notice.append(taken_entry(sku=lot.get("sku"), name=lot.get("name"), takes=takes.value,
                                      lot_id=lot_id, doc_id=from_doc, doc_number=from_number))
    return notice


class CogsShareUnknown(Refused):
    """An older invoice's cost of goods sold cannot be split by lot from what it posted,
    so goods it takes back cannot give their share back. ``detail`` is the refusal."""

    def __init__(self) -> None:
        super().__init__(
            "documents.cogs_share_unknown",
            "The cost of goods sold this invoice posted does not match the cost of its goods, "
            "so the share of the goods taken back cannot be worked out. Nothing was changed.")


async def reconcile_doc_cogs(
    session, *, company_id, user_id, doc_id: str, cycle_tag: str, ts: str | None,
    trigger: str, memo: str | None = None, context: dict | None = None,
) -> None:
    """Bring an invoice's booked COGS to what it recognizes today, in one entry.

    A shipped line recognizes the actual cost of the lots it shipped, plus its
    allocation's share for any quantity it has not shipped (an imported invoice can
    deliver part of a line). A line not shipped recognizes its finalize allocation plus
    every cost correction since recorded against that allocation, less the goods other
    invoices shipped and took the cost of. Goods the invoice took back into stock and no
    longer holds (Set as available after shipping) take their share of the allocation
    with them, so a lot sold again elsewhere is costed once. An invoice issued before
    invoices kept their allocation is trued up the same way against what its own entries
    booked (_legacy_cogs_truth). The difference from the
    cost of sales the invoice already books - the net relief of inventory by its live
    entries, whichever account carries the expense, plus the cost it took over from other
    invoices less the cost they took over from it (cost moves) - is taken once each
    account's truth is rounded to the currency, for the whole invoice, and posted
    through create_for_doc_cogs_adjustment.

    An invoice void or back in draft recognizes nothing but the cost of placed goods it
    returned to stock, on the account the placement put them on (_legacy_cogs_truth): once
    its own entries are reversed, that and any cost it still carries through moves is
    settled on a cost-settle entry, which no void or restore touches. An invoice with no recognized allocation on record
    posts nothing. Raises Refused when a shipped lot cannot be matched to one of the
    invoice's lines, and CogsShareUnknown when an older invoice's share of goods taken
    back cannot be worked out.
    """
    settings = await current_settings(session, company_id)
    doc = await session.get(Projection, {"company_id": company_id, "entity_id": doc_id})
    doc_state = (doc.state or {}) if doc is not None else {}
    live = await _doc_auto_jes(session, company_id, doc_id, posted=True)
    standing = any(_finalize_root(doc_id, r.entity_id) for r in live)
    truth: dict[str, _Dec] = {}
    if standing:
        books = await _read_books(session, company_id, [doc_id])
        if doc_id in books.recognized:
            truth = await _recognized_total(session, company_id, doc_id, doc_state, books)
            # Issued again after its entries were reversed, it still owes what that reversal
            # settled for the goods placed on another account.
            for code, amount in (await _legacy_cogs_truth(
                    session, company_id, doc_id, doc_state, settings, standing=False) or {}).items():
                truth[code] = money_total((truth.get(code, _Dec(0)), amount))
        else:
            legacy = await _legacy_cogs_truth(session, company_id, doc_id, doc_state, settings)
            if legacy is None:
                return
            truth = legacy
    else:
        truth = await _legacy_cogs_truth(session, company_id, doc_id, doc_state, settings, standing=False) or {}
    booked = await _standing_cogs(session, company_id, doc_id, live, settings, await merge_survivors(session, company_id))
    # Booked amounts are already money, so the truth is compared once it is money too:
    # half a cent of cost recognized at finalize is not given back at fulfillment.
    currency = await company_currency(session, company_id)
    truth = {code: round_money(amount, currency) for code, amount in truth.items()}
    await create_for_doc_cogs_adjustment(
        session, company_id=company_id, user_id=user_id, doc_id=doc_id,
        delta={code: truth.get(code, _Dec(0)) - booked.get(code, _Dec(0)) for code in truth.keys() | booked.keys()},
        cycle_tag=cycle_tag, doc_number=doc_state.get("doc_number") or doc_state.get("ref_id") or doc_id,
        ts=ts, trigger=trigger, memo=memo, context=context, family="cogs-adj" if standing else "cost-settle",
    )


async def _doc_auto_jes(session, company_id, doc_id: str | None, under: str = "", *,
                        posted: bool = False) -> list[Projection]:
    """The automatic entries of document ``doc_id`` (of every document when None) whose id
    continues its prefix with ``under`` (every one by default), only the posted ones when
    ``posted``: the one read of a document's automatic entries."""
    prefix = recognition.PREFIX if doc_id is None else f"{_doc_je_prefix(doc_id)}{under}"
    rows = (await session.execute(_select(Projection).where(
        Projection.company_id == company_id, Projection.entity_type == "journal_entry",
        Projection.entity_id.startswith(prefix, autoescape=True)))).scalars().all()
    return [row for row in rows if not posted or (row.state or {}).get("status") == "posted"]


def _doc_je_prefix(doc_id: str) -> str:
    """The id prefix every automatic entry of document ``doc_id`` carries."""
    return f"{recognition.PREFIX}{doc_id}:"


async def _standing_cogs(session, company_id, doc_id: str, live, settings: dict, survivors) -> dict[str, _Dec]:
    """The cost of sales invoice ``doc_id``'s standing entries book, per inventory account and
    per consignor payable: the net relief of those accounts by its live recognition and
    cost-settle entries ``live``, plus the cost it took over from other invoices less the cost
    they took over from it (cost moves). Booked lines name the consignor they were posted for;
    one merged since is owed as the contact that survives it (``survivors``)."""
    prefix = _doc_je_prefix(doc_id)
    booked: dict[str, _Dec] = {}
    for row in live:
        suffix = row.entity_id[len(prefix):]
        if _recognition_root(suffix) is None and not suffix.startswith("cost-settle:"):
            continue
        for e in (row.state or {}).get("entries", []):
            if any(line_has_role(settings, e, r) for r in (R.INVENTORY_PURCHASED, R.INVENTORY_OPENING,
                                                           R.CONSIGNOR_PAYABLE)):
                # The consignor payable is owed per consignor, so each is trued up apart.
                key = surviving_key(party_key(e["account"], e.get("contact")), survivors) if line_has_role(
                    settings, e, R.CONSIGNOR_PAYABLE) else e["account"]
                booked[key] = money_total((booked.get(key, _Dec(0)), money_net(e.get("credit"), e.get("debit"))))
    for move in await _cost_moves(session, company_id, doc_id=doc_id):
        sign = 1 if move.get("doc_id") == doc_id else -1
        for m in move.get("moves") or []:
            key = surviving_key(m["key"], survivors)
            booked[key] = money_total((booked.get(key, _Dec(0)), sign * to_decimal(m["amount"])))
    return booked


async def sale_relief(session, company_id, doc_id: str) -> dict[str, _Dec] | None:
    """What invoice ``doc_id``'s standing entries relieved for each lot it shipped, or None
    when the invoice is gone. The cost of sales its entries book on each account or
    consignor payable (_standing_cogs), less what it still holds there for goods it has not
    shipped (_recognized_by_account), is what its shipped lots on that account took; within
    that one scope each lot takes what the books carry it at (booked_shares, so a lot gets
    exactly its own cost when the entries agree with it, and a share within the scope only
    where they booked the lots summed, as an older release did). An invoice whose entries
    relieved nothing relieved nothing for any lot: goods it shipped come back as goods only.
    The answer covers every lot the invoice shipped, whichever lots a caller asks about."""
    doc = await session.get(Projection, {"company_id": company_id, "entity_id": doc_id})
    if doc is None:
        return None
    doc_state = doc.state or {}
    settings = await current_settings(session, company_id)
    survivors = await merge_survivors(session, company_id)
    live = await _doc_auto_jes(session, company_id, doc_id, posted=True)
    standing = await _standing_cogs(session, company_id, doc_id, live, settings, survivors)
    books = await _read_books(session, company_id, [doc_id], pending=True)
    held: dict[str, _Dec] = {}
    if doc_id in books.recognized:
        try:
            _shipped, by_line, *_ = await _recognized_by_account(session, company_id, doc_id, doc_state, books)
        except Refused:
            by_line = {}  # goods on no line: the books check names them; nothing is held apart
        for by_key in by_line.values():
            for key, amount in by_key.items():
                key = surviving_key(key, survivors)
                held[key] = money_total((held.get(key, _Dec(0)), amount))
    shipments = books.shipments if doc_id in books.recognized else await _shipments(session, company_id, {doc_id})
    currency = await company_currency(session, company_id)
    lots = sorted(shipments.out.get(doc_id, []), key=lambda r: r.entity_id)
    parts = [Booked(round_money(lot_cost_of_sale(lot.state or {}), currency), to_decimal((lot.state or {}).get("quantity")),
                    scope=surviving_key(await sold_lot_key(session, company_id, lot.entity_id, lot.state or {}), survivors))
             for lot in lots]
    take = {p.scope: max(money_net(standing.get(p.scope), held.get(p.scope)), _Dec(0)) for p in parts}
    return dict(zip((lot.entity_id for lot in lots), booked_shares(parts, take, currency)))


async def _recognized_total(session, company_id, doc_id: str, doc_state: dict, books: _Books) -> dict[str, float]:
    """What the invoice recognizes per inventory account (_recognized_by_account): the
    actual cost of the lots it shipped plus each line's share for the goods it has not."""
    truth, held, *_ = await _recognized_by_account(session, company_id, doc_id, doc_state, books)
    for by_account in held.values():
        for code, amount in by_account.items():
            truth[code] = money_total((truth.get(code, 0), amount))
    return truth


def _inventory_relief(settings: dict, rows) -> dict[str, _Dec]:
    """Net credit to each inventory account over the given posted JE projections, exact."""
    relief: dict[str, _Dec] = {}
    for row in rows:
        for e in (row.state or {}).get("entries", []):
            if any(line_has_role(settings, e, r) for r in (R.INVENTORY_PURCHASED, R.INVENTORY_OPENING)):
                relief[e["account"]] = money_total((relief.get(e["account"], 0), money_net(e.get("credit"), e.get("debit"))))
    return relief


async def _legacy_cogs_truth(
    session, company_id, doc_id: str, doc_state: dict, settings: dict, standing: bool = True,
) -> dict[str, float] | None:
    """What an invoice issued before invoices kept their allocation recognizes, or None
    when there is nothing to true up: no goods taken back, no take-back booked yet and no
    goods credited by a credit note, or no cost of goods sold booked at all.

    Its cost of goods sold sits in one kind of entry, plus any cost corrections posted
    against it since (cogs-adj:restate-*). The backfill booked every line at its bound
    lot's cost (compute_doc_cogs), so that computation is its allocation, less the goods
    credit notes credited (_less_credited, as _read_books does for a kept allocation),
    and the invoice is trued up as one that kept it: a credited unit not yet shipped
    never left, while a shipped one keeps its cost until it is received back. A fulfilment entry booked the lots shipped before
    it, each at its cost of sale; those lots are what it covers, and the invoice
    recognizes the ones still out. Either way the basis must
    reproduce what was posted, per account to the cent, or the share of a lot taken back
    is unknown and CogsShareUnknown is raised. A lot an older-stock placement recorded
    since (lot_origin.placed_automatically), on either root, had no account when the entry relieved it
    (_placed_relief):
    the entry's relief beyond the other lots, on whichever accounts it fell, must equal
    those lots' cost to the cent, stays recognized there, and a placed lot taken back
    gives its cost back to the account the placement put it on, which the placement's
    transfer left holding its value. Lots shipped after a fulfilment entry were
    never booked by it and are left as they are.

    Not ``standing`` (void or back in draft), its entries are reversed and every lot is back
    in stock, so the invoice recognizes nothing except where a placed lot lies: the reversed
    fulfilment entry gave its cost back to the account it relieved, while the lot sits on
    the account the placement put it on, so that cost moves across. The entries are read as
    they stood, one generation of each (restores repost the same lines), and an invoice
    with no placed lot returns None. An invoice issued again since kept its allocation from
    then on: those entries give each lot's cost back to the account it is recorded on, so
    only what was booked before them is read.
    """
    jes = await _doc_recognition_jes(session, company_id, doc_id)
    if standing:
        posted = {s: row for s, row in jes.items() if (row.state or {}).get("status") == "posted"}
    else:
        posted = {s: row for s, row in jes.items() if s == _recognition_root(s)}
    # Issued again since, the invoice kept its allocation: that finalize and every entry after
    # it recognize through the allocation, and reversing them gives each lot's cost back to the
    # account it is recorded on, so only the entries booked before it are read here.
    created = await _created_metadata(session, company_id, [row.entity_id for row in posted.values()])
    allocated_at = min((seq for seq, meta in created.values() if meta.get("cogs_allocations")), default=None)
    if allocated_at is not None:
        posted = {s: row for s, row in posted.items() if created[row.entity_id][0] < allocated_at}
    roots = {s: _recognition_root(s) or "" for s in posted}
    backfills = {s for s, r in roots.items() if r == "cogs-backfill"}
    backfilled = bool(backfills)
    fulfilment = [s for s, r in roots.items() if _FULFILLMENT_COGS.fullmatch(r)]
    if not backfilled and not fulfilment:
        return None
    takebacks = {s for s, r in roots.items() if r.startswith("cogs-adj:") and not r.startswith("cogs-adj:restate-")}
    shipments = await _shipments(session, company_id, {doc_id})
    out, back = shipments.out.get(doc_id, []), shipments.back.get(doc_id, [])
    if not standing:
        # Every lot is back in stock; what it shipped before a revert to draft counts too.
        out, back = [], [(lot, 0.0) for lot in shipments.shipped.get(doc_id, [])]
    credited = (await credited_quantities(session, company_id, [doc_id])).get(doc_id, {})
    if not back and not takebacks and not credited:
        return None
    if backfilled and fulfilment:
        raise CogsShareUnknown()
    currency = await company_currency(session, company_id)
    basis = _inventory_relief(settings, [row for s, row in posted.items() if s not in takebacks])
    if backfilled:
        # Each lot as the backfill and its corrections booked it, never as it stands now (a
        # lot taken back and repriced since); a part split off a lot since carries the lot's
        # cost as booked. The backfill refused a line its bound lot could not cost; the
        # amounts still have to reproduce what was posted.
        chains: dict[str, list[str]] = {}
        for li in doc_state.get("line_items", []):
            lot = li.get("item_id") or li.get("entity_id")
            chain = chains.setdefault(str(lot), [str(lot)]) if lot else []
            while chain and (row := await session.get(Projection, {"company_id": company_id, "entity_id": chain[-1]})) \
                    and (parent := (row.state or {}).get("split_from")) and parent not in chain:
                chain.append(str(parent))
        booked, placed = await _states_when_booked(
            session, company_id, doc_id, sorted({a for chain in chains.values() for a in chain}),
            [roots[s] for s in posted if s in backfills or roots[s].startswith("cogs-adj:restate-")])
        source = {lot: a for lot, chain in chains.items() if (a := next((a for a in chain if booked.get(a)), None))}
        if not standing and not any(a in placed for a in source.values()):
            return None
        cogs = await compute_doc_cogs(session, company_id, doc_state,
                                      booked={lot: booked[a] for lot, a in source.items()})
        # The backfill prices each line at its bound lot alone, so a line's amount is its lot's.
        on_placed: dict[str, _Dec] = {}
        for alloc in cogs.allocations.values():
            for lot in alloc["lots"]:
                if source.get(lot["lot_entity_id"]) in placed:
                    on_placed[lot["account"]] = money_total(
                        (on_placed.get(lot["account"], _Dec(0)), round_money(alloc["amount"], currency)))
        kept = {code: round_money(v, currency) - on_placed.get(code, _Dec(0)) for code, v in cogs.by_account.items()}
        moved = _placed_relief(basis, kept, on_placed, currency)
        if not standing:
            return moved
        allocations = _less_credited(_identified(cogs.allocations, currency), credited, currency)
        books = _Books(recognized={doc_id: RecognizedCogs(cycle="", allocations=allocations)},
                       shipments=shipments,
                       payable_codes=frozenset(scope_codes(settings, R.CONSIGNOR_PAYABLE)))
        truth = {code: round_money(v, currency)
                 for code, v in (await _recognized_total(session, company_id, doc_id, doc_state, books)).items()}
    else:
        covered = await _lots_booked_at_fulfilment(
            session, company_id, doc_id, [posted[s].entity_id for s in fulfilment], [*out, *(lot for lot, _ in back)])
        booked, placed = await _states_when_booked(
            session, company_id, doc_id, [lot.entity_id for lot in covered],
            [roots[s] for s in posted if s not in takebacks])
        if not placed and not standing:
            return None
        kept, on_placed, truth = {}, {}, {}
        out_ids = {lot.entity_id for lot in out}
        # Each lot's cost as money. The fulfilment entry relieved the lots' raw cost summed and
        # rounded once (2 x 1.005 relieved 2.01, not 1.01 + 1.01), so the lots placed since share
        # what the relief leaves beyond the other lots (allocate_pro_rata) when that is their raw
        # cost to within the rounding; the cent it falls short sits on the placed account (the
        # placement moved it there), so a placed lot still out is recognized at its own cost.
        # Relief that is not the lots' cost (a lot repriced since) is left to _placed_relief to refuse.
        cost = {lot.entity_id: round_money(lot_cost_of_sale(booked.get(lot.entity_id, {})), currency)
                for lot in covered}
        movers = [lot.entity_id for lot in covered if lot.entity_id in placed]
        raw = [to_decimal(lot_cost_of_sale(booked.get(i, {}))) for i in movers]
        rest = money_net(money_total(round_money(v, currency) for v in basis.values()),
                         money_total(v for i, v in cost.items() if i not in placed))
        rounding = _Dec(10) ** -currency_dp(currency) / 2 * (len(basis) + len(covered))
        share = {**cost, **dict(zip(movers, allocate_pro_rata(rest, raw, currency)))} \
            if any(raw) and abs(money_net(rest, money_total(raw))) <= rounding else cost
        for lot in covered:
            code = lot_account(booked.get(lot.entity_id, {}))
            into = on_placed if lot.entity_id in placed else kept
            into[code] = money_total((into.get(code, _Dec(0)), share[lot.entity_id]))
            if lot.entity_id in out_ids:
                truth[code] = money_total((truth.get(code, _Dec(0)), cost[lot.entity_id]))
        moved = _placed_relief(basis, kept, on_placed, currency)
    for code, amount in moved.items():
        truth[code] = money_total((truth.get(code, _Dec(0)), amount))
    return truth


def _placed_relief(relief: dict[str, _Dec], kept: dict[str, _Dec], placed: dict[str, _Dec],
                   currency: str) -> dict[str, _Dec]:
    """What a legacy invoice's entries relieved for lots an older-stock placement recorded
    since, moved to where those lots' cost now returns. ``relief`` is what the entries
    relieved per inventory account, ``kept`` the booked cost of the other lots on the
    account each is recorded on, ``placed`` the placed lots' booked cost on the account the
    placement put them on; both are sums of costs each rounded to money first, so every
    amount compared and moved is money. The placed lots had no account when the entries relieved them,
    so the relief beyond the other lots, on whichever accounts it fell, must be their cost
    to the cent (none when no lot is placed), or the share of a lot is unknown and
    CogsShareUnknown is raised. That relief stays recognized where it fell, and the
    placement's account gives the placed cost back: a placed lot still out nets to its
    relief, one back in stock returns its cost to the account its value now sits on."""
    booked = {code: round_money(v, currency) for code, v in relief.items()}
    beyond = {code: booked.get(code, _Dec(0)) - kept.get(code, _Dec(0)) for code in booked.keys() | kept.keys()}
    if any(v < 0 for v in beyond.values()) or money_total(beyond.values()) != money_total(placed.values()):
        raise CogsShareUnknown()
    moved = {code: v for code, v in beyond.items() if v}
    for code, amount in placed.items():
        moved[code] = money_net(moved.get(code, _Dec(0)), amount)
    return moved


async def _lots_booked_at_fulfilment(
    session, company_id, doc_id: str, je_ids: list[str], lots: list[Projection],
) -> list[Projection]:
    """The lots among ``lots`` whose cost the doc's fulfilment entries booked: those
    shipped on the doc before the latest of the entries was created."""
    from celerp.models.ledger import LedgerEntry

    created = (await session.execute(_select(func.max(LedgerEntry.id)).where(
        LedgerEntry.company_id == company_id,
        LedgerEntry.entity_id.in_(je_ids),
        LedgerEntry.event_type == "acc.journal_entry.created",
    ))).scalar()
    shipped = set((await session.execute(_select(LedgerEntry.entity_id).where(
        LedgerEntry.company_id == company_id,
        LedgerEntry.entity_type == "item",
        LedgerEntry.event_type == "item.fulfilled",
        LedgerEntry.data["source_doc_id"].as_string() == doc_id,
        LedgerEntry.id < (created or 0),
    ))).scalars().all())
    return [lot for lot in lots if lot.entity_id in shipped]


async def _states_when_booked(session, company_id, doc_id: str, lot_ids: list[str],
                              roots: list[str]) -> tuple[dict[str, dict], dict[str, str]]:
    """Each of ``lot_ids`` at the cost and account the doc's entries of recognition ``roots``
    (whose restores repost them as they were, so each counts from its first booking)
    booked for it, replayed from the lot's own events through the last entry that booked THAT
    lot: the first entry booked after the lot last shipped on the doc, or a later cost
    correction naming it (its ``item_id``, or a lot its restatement re-costed). Never a later
    event no entry booked for the lot (a cost edit or a move once taken back), even when
    another lot's correction was booked after it. A lot no entry booked after it shipped (the
    backfill costed goods still on hand) counts from the first entry.

    Each state names the account the lot's cost returns to: the one it recorded, or for a
    lot from a release that stored none, the one recorded since. Returned with them are the
    lots an older-stock placement recorded since (placed_automatically), each with the
    placement's account: they had no account when the entry relieved them, so what it
    relieved for them is read from the entry (_placed_relief)."""
    from celerp.events.types import EventType
    from celerp.models.ledger import LedgerEntry
    from celerp.projections.engine import ProjectionEngine

    je_ids = [f"{recognition.PREFIX}{doc_id}:{root}" for root in roots]
    created = dict((await session.execute(_select(LedgerEntry.entity_id, func.min(LedgerEntry.id)).where(
        LedgerEntry.company_id == company_id, LedgerEntry.entity_id.in_(je_ids),
        LedgerEntry.event_type == EventType.ACC_JOURNAL_ENTRY_CREATED).group_by(LedgerEntry.entity_id))).all())
    metadata = await _created_metadata(session, company_id, list(created))
    corrections = {je: metadata[je][1] for je in created if (metadata[je][1] or {}).get("restatement")}
    bookings = sorted(seq for je, seq in created.items() if je not in corrections)
    through = dict.fromkeys(lot_ids, bookings[0] if bookings else 0)
    for lot_id, shipped in (await session.execute(_select(LedgerEntry.entity_id, LedgerEntry.id).where(
            LedgerEntry.company_id == company_id, LedgerEntry.entity_type == "item",
            LedgerEntry.entity_id.in_(lot_ids), LedgerEntry.event_type == "item.fulfilled",
            LedgerEntry.data["source_doc_id"].as_string() == doc_id).order_by(LedgerEntry.id))).all():
        booking = next((seq for seq in bookings if seq > shipped), None)
        if booking is not None:
            through[lot_id] = booking
    recosted = {f"cost-restate:{meta['restatement']}:{lot_id}": je for je, meta in corrections.items()
                for lot_id in lot_ids}
    named = {(lot_id, recosted[key]) for lot_id, key in (await session.execute(
        _select(LedgerEntry.entity_id, LedgerEntry.idempotency_key).where(
            LedgerEntry.company_id == company_id, LedgerEntry.idempotency_key.in_(list(recosted))))).all()}
    named |= {(meta.get("item_id"), je) for je, meta in corrections.items()}
    for lot_id, je in named:
        if lot_id in through:
            through[lot_id] = max(through[lot_id], created[je])
    states: dict[str, dict] = {}
    for e in (await session.execute(_select(LedgerEntry).where(
            LedgerEntry.company_id == company_id, LedgerEntry.entity_type == "item",
            LedgerEntry.entity_id.in_(lot_ids), LedgerEntry.id < max(through.values(), default=0))
            .order_by(LedgerEntry.id))).scalars():
        if e.id < through[e.entity_id]:
            states[e.entity_id] = ProjectionEngine.replay(states.get(e.entity_id, {}), e)
    # A release that stored no account on its lots relieved the one the lot was recorded on
    # later (an upgrade's normalization); a placed lot's cost returns to the placement's account.
    placed = await placed_automatically(session, company_id, list(states))
    for lot_id, code in (await recorded_not_placed(session, company_id, list(states))).items():
        if not states[lot_id].get(LOT_ACCOUNT_FIELD):
            states[lot_id] = {**states[lot_id], LOT_ACCOUNT_FIELD: code}
    for lot_id, code in placed.items():
        states[lot_id] = {**states[lot_id], LOT_ACCOUNT_FIELD: code}
    return states, placed


async def _allocated_lot_key(session, company_id, lot: dict, books: _Books, doc_id: str) -> str:
    """The account an allocated lot of invoice ``doc_id`` is costed against: the one
    recorded in the allocation unless it is a consignor payable; for goods of the
    company's own allocated with no account (an older release), the account the
    invoice's finalize entry took their cost from (_Books.relieved); else the lot's own
    (_sold_key)."""
    code = lot.get("account")
    if code and code not in books.payable_codes:
        return code
    row = await session.get(Projection, {"company_id": company_id, "entity_id": lot["lot_entity_id"]})
    state = (row.state or {}) if row is not None else {}
    if not code and not is_consigned(state) and doc_id in books.relieved:
        return books.relieved[doc_id]
    return await _sold_key(session, company_id, lot["lot_entity_id"], state, books)


async def create_for_doc_cogs_adjustment(
    session, *, company_id, user_id, doc_id: str, delta: dict[str, float], cycle_tag: str, doc_number: str,
    ts: str | None = None, trigger: str = "doc.fulfilled", memo: str | None = None,
    context: dict | None = None, family: str = "cogs-adj",
) -> None:
    """Post one COGS true-up JE for a document (see reconcile_doc_cogs), on the family
    ``family``: cogs-adj, a recognition entry void and restore carry with the invoice, or
    cost-settle, which settles cost an invoice no longer standing carries and stays.

    delta is per inventory account: a positive amount debits COGS and relieves that
    account; a negative one reverses that. Each amount is rounded once to the
    company currency and nothing posts when they all round to zero. cycle_tag scopes the JE id and its idempotency keys to the
    event that triggered it (fulfill-0:l0-1, reverse-1:l2, restate-<id>), so
    replaying that event is a no-op while each distinct event trues up on its
    own JE.
    """
    currency = await company_currency(session, company_id)
    rounded = {code: round_money(v, currency) for code, v in delta.items()}
    rounded = {code: v for code, v in rounded.items() if v != 0}
    if not rounded:
        return
    entries = await _cogs_entries(session, company_id, {code: to_stored_float(v) for code, v in rounded.items()},
                                  docs=[doc_id])
    await _emit_auto_posted_je(
        session,
        company_id=company_id,
        user_id=user_id,
        je_id=f"je:auto:{doc_id}:{family}:{cycle_tag}", record_id=doc_id,
        idem_create=je_idempotency_key(doc_id, f"{family}:{cycle_tag}" if family != "cogs-adj" else f"cogs_adjustment:{cycle_tag}", "c"),
        idem_posted=je_idempotency_key(doc_id, f"{family}:{cycle_tag}" if family != "cogs-adj" else f"cogs_adjustment:{cycle_tag}", "p"),
        memo=memo or f"COGS adjustment for {doc_number}",
        ts=ts,
        entries=entries,
        metadata_={
            "trigger": trigger, "doc_id": doc_id, "cogs_delta": money_text(money_total(rounded.values()), currency),
            **(context or {}),
        },
    )


async def _free_goods_only(session, company_id, doc_id: str, allocations: dict, *, whole_line: bool = False) -> dict:
    """A restored invoice's finalize allocation, holding only goods still on hand that no
    other open invoice has set aside (unshipped_claims), lines in document order. What it
    can no longer hold becomes provisional, costed when the invoice ships, and gives up what
    its lot held for it (_take), so the line keeps exactly what its lots still hold; the
    reconcile after the restore brings the books to it. ``whole_line`` as for _identified."""
    claimed: dict[str, float] = {}
    for claim in await unshipped_claims(session, company_id, exclude=doc_id, costed=False):
        claimed[claim.lot_id] = claimed.get(claim.lot_id, 0.0) + claim.qty
    currency = await company_currency(session, company_id)
    identity = _identified(allocations, currency, whole_line=whole_line)
    for idx in sorted(identity, key=int):
        alloc = identity[idx]
        for lot in alloc["lots"]:
            row = await session.get(Projection, {"company_id": company_id, "entity_id": lot["lot_entity_id"]})
            free = 0.0
            if row is not None and _on_hand_value(row, currency) is not None:
                free = max(0.0, float((row.state or {}).get("quantity") or 0) - claimed.get(lot["lot_entity_id"], 0.0))
            keep_units = min(float(lot.get("qty") or 0), free)
            claimed[lot["lot_entity_id"]] = claimed.get(lot["lot_entity_id"], 0.0) + keep_units
            cut_qty = to_decimal(lot.get("qty")) - to_decimal(keep_units)
            if cut_qty > 0:
                _take(lot, cut_qty, currency)
                alloc["provisional"]["qty"] += float(cut_qty)
        _settle(alloc)
    return _stored(identity)


async def current_entry(session, company_id, je_id: str) -> str:
    """The live entry standing for ``je_id``: the entry itself, unless it was voided and
    posted again, when the copy standing in its place: the one Change fund named
    (``replaced_by``), followed to the latest, or, for a document's entry voided with the
    document and restored by its unvoid, the posted restore of the same entry
    (_without_restores of its id equals the entry's own)."""
    seen = {je_id}
    while True:
        row = await session.get(Projection, {"company_id": company_id, "entity_id": je_id})
        state = (row.state or {}) if row is not None else {}
        if state.get("status") != "void":
            return je_id
        nxt = state.get("replaced_by") or await _posted_restore(session, company_id, je_id)
        if not nxt or nxt in seen:
            return je_id
        seen.add(nxt)
        je_id = nxt


async def _posted_restore(session, company_id, je_id: str) -> str | None:
    """The posted generation of entry ``je_id``: the entry it restores or one of its
    unvoid restores (_restore_id), the latest when more than one stands."""
    base = _without_restores(je_id)
    posted = (await session.execute(_select(Projection.entity_id).where(
        Projection.company_id == company_id,
        or_(Projection.entity_id == base, Projection.entity_id.startswith(f"{base}:unvoid", autoescape=True)),
        Projection.state["status"].as_string() == "posted"))).scalars().all()
    standing = [eid for eid in posted if _without_restores(eid) == base]
    return max(standing, key=lambda eid: [int(n) if n.isdigit() else 0 for n in eid[len(base):].split(":")],
               default=None)


async def live_entries(session, company_id, ids) -> dict[str, str]:
    """Each of ``ids`` -> the entry standing for it now (current_entry): itself, or, where it
    was voided and posted again, the copy."""
    ids = list(dict.fromkeys(ids))
    voided = set((await session.execute(_select(Projection.entity_id).where(
        Projection.company_id == company_id, Projection.entity_id.in_(ids),
        Projection.state["status"].as_string() == "void"))).scalars().all()) if ids else set()
    return {je_id: await current_entry(session, company_id, je_id) if je_id in voided else je_id for je_id in ids}


def _restore_id(doc_id: str, root: str, family) -> str:
    """The id of the next copy of a recognition family: {root}:unvoid:{n}, n one more than the
    copies the family already holds, which _recognition_root strips back to the family."""
    return f"je:auto:{doc_id}:{root}:unvoid:{1 + sum(1 for s in family if s != root)}"


async def restore_ids(session, company_id, doc_id: str, goods_movements: bool = False) -> dict[str, str]:
    """suffix -> the id its copy will take, for each posted recognition-family entry of the
    document: fixed before a void, so the void can name the copy replacing it."""
    jes = await _doc_recognition_jes(session, company_id, doc_id, goods_movements)
    roots = {s: _recognition_root(s, goods_movements) for s in jes}
    return {s: _restore_id(doc_id, roots[s], [t for t in jes if roots[t] == roots[s]])
            for s, row in jes.items() if (row.state or {}).get("status") == "posted"}


async def create_for_doc_unvoided(session, *, company_id, user_id, doc_id: str,
                                  goods_movements: bool = False) -> None:
    """Restore exactly what the immediately preceding void removed
    (repost_record_postings of the latest void batch, with no relabel), then take back the
    reversal an imported document's void posted of what the opening balances hold
    (take_back_imported_reversals) and tell the module keeping its assets.

    goods_movements: as for void_for_doc_voided, so the receipt and return entries the void
    reversed are restored with the document's own.
    """
    batches = [int(e.metadata_["void_batch"]) for e in await _doc_void_events(session, company_id, doc_id)
               if (e.metadata_ or {}).get("void_batch")]
    await repost_record_postings(session, company_id=company_id, user_id=user_id, doc_id=doc_id,
                                 batch=max(batches) if batches else None, relabel=None, trigger="doc.unvoided",
                                 goods_movements=goods_movements)
    await take_back_imported_reversals(session, company_id=company_id, user_id=user_id, doc_id=doc_id)
    await _notify_asset_lines(session, company_id, user_id, doc_id, "unvoid")


async def _credit_note_restored(session, company_id, doc_id: str, ts) -> tuple[list[dict], dict | None, dict, dict] | None:
    """A restored credit note's lines, line allocations, schedule credits and revenue record,
    posted on day ``ts`` through its invoice's revenue budget and revenue schedules as the
    notes standing now and the runs posted since leave them (_credit_note_lines), so the
    restore lands where reverting it to draft and issuing it again lands: it never takes an
    account past the revenue the invoice booked there, nor deferred revenue past what its
    schedule still plans (the void, or the restore for a note an earlier release voided, gave
    the note's earlier credit back, withdraw_schedule_credits). None for any other document."""
    row = await session.get(Projection, {"company_id": company_id, "entity_id": doc_id})
    if row is None or (row.state or {}).get("doc_type") != "credit_note":
        return None
    day = date.fromisoformat(str(ts)[:10]) if ts else None
    return await _credit_note_lines(session, company_id, row.state or {}, await company_currency(session, company_id),
                                    day=day, settles=True, doc_id=doc_id)


async def repost_record_postings(session, *, company_id, user_id, doc_id: str, batch: int | None,
                                 relabel: Callable[[list[dict]], list[dict]] | None, trigger: str,
                                 goods_movements: bool = False) -> dict[str, str]:
    """Post again each entry void batch ``batch`` of the document reversed, and return voided
    entry id -> the id of its copy.

    Each copy writes the voided entry's memo and lines again verbatim, funds included
    (peer_lines.copy_posted_lines), never recomputing: costs may have moved since the void,
    and the copy must put back the numbers the void took out, not today's. A credit note's
    revenue is the one exception: its invoice's other notes may have taken from the same
    budget since the void, and the runs posted since may have recognized what a revenue
    schedule planned, so it posts through both as they stand (_credit_note_restored) and
    credits each schedule again. It lives at the
    family's restore id (_restore_id), so every cycle keeps each generation distinct, and a
    family that already holds a posted entry is skipped (the restore already happened). One
    copy mechanism covers every doc type and family: invoice finalize, bill conversion, COGS
    backfill and COGS adjustments alike. An imported document's own entry from an earlier
    release is never posted again (the opening balances hold the document).

    ``relabel`` (Change fund only, inside an open fund_change_action, else RuntimeError)
    rewrites each copy's lines and keeps each entry's own date. Without it the copy keeps
    the entry's date unless that date is locked, when it posts on the open date the shared
    rule gives (posting_dates.correction_day).

    ``batch`` None: the document was voided before batch stamping existed, its void events
    carry no batch number; each recognition family whose latest void came from a doc void
    (not a revert to draft) posts again the entry that void reversed.
    """
    from celerp.models.ledger import LedgerEntry
    from celerp.services.journal_accounts import open_fund_change

    if relabel is not None and open_fund_change(session) is None:
        raise RuntimeError("A relabelled repost runs only inside an open fund change")
    prefix = f"je:auto:{doc_id}:"
    jes = await _doc_recognition_jes(session, company_id, doc_id, goods_movements)
    void_events = await _doc_void_events(session, company_id, doc_id)
    imported = await imported_document(session, company_id, doc_id)

    if batch is not None:
        to_restore = [e.entity_id for e in void_events if int((e.metadata_ or {}).get("void_batch") or 0) == batch]
    else:
        last_void_by_root: dict[str, object] = {}
        for event in void_events:  # oldest first, so the latest event wins
            root = _recognition_root(event.entity_id[len(prefix):], goods_movements)
            if root is not None:
                last_void_by_root[root] = event
        to_restore = [e.entity_id for e in last_void_by_root.values()
                      if (e.metadata_ or {}).get("trigger") == "doc.voided"]

    copies: dict[str, str] = {}
    for voided_je_id in to_restore:
        suffix = voided_je_id[len(prefix):]
        root = _recognition_root(suffix, goods_movements)
        source = jes.get(suffix)
        if root is None or source is None:
            continue
        family = {s: r for s, r in jes.items() if _recognition_root(s, goods_movements) == root}
        if any((r.state or {}).get("status") == "posted" for r in family.values()):
            continue
        state = source.state or {}
        entries = state.get("entries") or []
        if not entries:
            continue
        created = (await session.execute(
            _select(LedgerEntry)
            .where(
                LedgerEntry.company_id == company_id,
                LedgerEntry.entity_id == voided_je_id,
                LedgerEntry.event_type == "acc.journal_entry.created",
            )
            .order_by(LedgerEntry.id.desc())
            .limit(1)
        )).scalars().first()
        if imported is not None and created is not None and created.id in imported.origins:
            continue  # an earlier release's entry for the import: the opening balances hold it
        # The allocation snapshot rides along so fulfillment still trues up against
        # what the restored JE recognizes.
        allocations = ((created.metadata_ or {}) if created else {}).get("cogs_allocations")
        if allocations:
            allocations = await _free_goods_only(session, company_id, doc_id, allocations,
                                                 whole_line=(created.metadata_ or {}).get("trigger") == "doc.imported")
        metadata_ = {
            **_recognition_metadata(trigger, doc_id, allocations),
            "restores": voided_je_id,
        }
        # So do the line allocations and a credit note's record of the revenue it credited and
        # linked, so the copy holds the voided entry's place in its invoice's budget.
        recorded = (created.metadata_ or {}) if created else {}
        if recorded.get("line_allocations"):
            metadata_["line_allocations"] = recorded["line_allocations"]
        metadata_.update({key: recorded[key] for key in _REVENUE_RECORD if key in recorded})
        je_id = _restore_id(doc_id, root, family)
        generation = je_id.rsplit(":", 1)[1]
        lines = copy_posted_lines(voided_je_id, entries, reverse=False)
        ts = state.get("ts") if relabel is not None else await correction_day(session, company_id, state.get("ts")) or state.get("ts")
        # A release that voided a credit note kept its credit on the schedules: that goes back first,
        # so the note takes what they plan without it. A void made since left nothing to give back.
        await withdraw_schedule_credits(session, company_id, user_id, doc_id, voided_je_id, trigger)
        budgeted = await _credit_note_restored(session, company_id, doc_id, ts)
        credits = {}
        # A note recorded before notes kept their spread is copied as posted, unless it credits a
        # revenue schedule: what the schedule still plans decides what it takes off deferred revenue.
        if budgeted and (_REVENUE_SPREAD in recorded or budgeted[2]):
            # Posted afresh on the funds the note carries now, so Change fund lays it out no further.
            lines, line_allocations, credits, record = budgeted
            relabel_copy = None
            for key in ("line_allocations", _REVENUE_FUNDED):
                metadata_.pop(key, None)
            metadata_.update({"line_allocations": line_allocations} if line_allocations else {}, **record)
        else:
            relabel_copy = relabel
        await _emit_auto_posted_je(
            session,
            company_id=company_id,
            user_id=user_id,
            je_id=je_id, record_id=doc_id,
            idem_create=je_idempotency_key(doc_id, f"unvoid:{root}:{generation}", "c"),
            idem_posted=je_idempotency_key(doc_id, f"unvoid:{root}:{generation}", "p"),
            memo=state.get("memo") or f"Auto JE for {doc_id} unvoided",
            ts=ts,
            entries=relabel_copy(lines) if relabel_copy is not None else lines,
            metadata_=metadata_,
        )
        if credits:
            await _record_schedule_credits(session, company_id, user_id, doc_id, credits,
                                           date.fromisoformat(str(ts)[:10]), je_id[len(prefix):], trigger)
        copies[voided_je_id] = je_id
    return copies


async def create_for_doc_fulfilled(session, *, company_id, user_id, doc_id: str, lot_costs: dict[str, _Dec], cycle: int = 0, ts: str | None = None) -> None:
    """Create COGS JE when a doc is fulfilled: Debit COGS / Credit Inventory.

    lot_costs is the cost each shipped lot takes off the books, relieved on the
    inventory account that lot is valued in. cycle must be incremented each time a doc is re-fulfilled (e.g. use doc revert_count so that
    fulfill → revert → re-fulfill produces distinct JE idempotency keys and entity IDs).
    """
    if money_total(lot_costs.values()) <= 0:
        return
    cycle_tag = f"fulfill-{cycle}" if cycle else "fulfill"
    # Use cycle-scoped deterministic idempotency keys so retries are safe (same key → no-op)
    # while re-fulfill after revert produces a distinct JE (different cycle → different keys).
    # The original uuid4 approach was an overcorrection that broke retry idempotency.
    await _emit_auto_posted_je(
        session,
        company_id=company_id,
        user_id=user_id,
        je_id=f"je:auto:{doc_id}:{cycle_tag}", record_id=doc_id,
        idem_create=f"je:auto:{doc_id}:{cycle_tag}:create",
        idem_posted=f"je:auto:{doc_id}:{cycle_tag}:posted",
        memo=f"Auto JE for {doc_id} fulfilled (COGS)",
        ts=ts,
        entries=await _cogs_entries(session, company_id, await lots_by_account(session, company_id, lot_costs),
                                    docs=[doc_id]),
        metadata_={"trigger": "doc.fulfilled", "doc_id": doc_id},
    )


async def _credited_invoices(session, company_id, cn_ids) -> list[str]:
    """The invoices the credit notes ``cn_ids`` credit (original_doc_id), whose cost of sales a
    return takes back."""
    rows = await _load_rows(session, company_id, set(cn_ids))
    return sorted({str(row.state["original_doc_id"]) for row in rows.values()
                   if (row.state or {}).get("original_doc_id")})


def _return_je_id(cn_id: str, suffix: str) -> str:
    """The entry of a credit note's receipt of returned goods (suffix: the receipt's key) or of
    its undo (suffix: undo:{key})."""
    return f"je:auto:{cn_id}:return:{suffix}"


async def create_for_return_received(session, *, company_id, user_id, cn_id: str, lot_costs: dict[str, _Dec],
                                     found_costs: dict[str, _Dec], je_suffix: str, received_at: str) -> None:
    """Reversing COGS JE when goods are returned via credit note: Debit Inventory / Credit COGS.

    lot_costs is each returned lot's cost, put back on the inventory account that lot is valued in.
    found_costs is each returned lot no sale sent out at the value it came in at: Debit
    Inventory / Credit stock gains (stock_gain_lines), as units a count finds.

    je_suffix names the receive-return call, so each return received on the credit note has its own entry.
    received_at is when the return recorded the goods received; the entry is dated its business day.
    """
    entries = [*await _cogs_entries(session, company_id, await lots_by_account(session, company_id, lot_costs),
                                    docs=await _credited_invoices(session, company_id, [cn_id]), expense=False),
               *await stock_gain_lines(session, company_id, await lots_by_account(session, company_id, found_costs))]
    if not entries:
        return
    await _emit_auto_posted_je(
        session,
        company_id=company_id,
        user_id=user_id,
        je_id=_return_je_id(cn_id, je_suffix), record_id=cn_id,
        idem_create=je_idempotency_key(cn_id, f"return:{je_suffix}", "c"),
        idem_posted=je_idempotency_key(cn_id, f"return:{je_suffix}", "p"),
        memo=f"Auto JE for {cn_id} return received (COGS reversal)",
        ts=await entry_day(session, company_id, received_at),
        entries=entries,
        metadata_={"trigger": "doc.return_received", "cn_id": cn_id},
    )


async def create_for_consigned_return_bought(
    session, *, company_id, user_id, bill_id: str, lot_id: str, account: str, value: float,
    payable: str, owed: float, ts: str,
) -> None:
    """Consigned goods a customer returned, bought on a bill: Dr inventory / Cr Consignor
    payable, the difference to COGS.

    The return took the goods' recorded cost (``owed``) back off cost of goods sold onto
    the consignor payable, while the invoice that sold them settles that payable once the
    goods are bought. The goods held are now the company's own at the bill's cost
    (``value``), so that cost goes onto ``account`` and the payable the return recognized
    is cleared against cost of goods sold. Returned goods that went back to the consignor
    are not held, so they add nothing to ``value``. Keyed by the bill and the returned
    lot, so it posts once. The cost of goods sold side goes where the sale the return took
    back booked it: the invoice the returning credit note credits."""
    from celerp.models.ledger import LedgerEntry

    made = (await session.execute(_select(LedgerEntry.metadata_).where(
        LedgerEntry.company_id == company_id, LedgerEntry.entity_id == lot_id,
        LedgerEntry.event_type == "item.created"))).scalars().first() or {}
    entries = await _cogs_entries(session, company_id, {account: -value, payable: owed}, docs=await _credited_invoices(
        session, company_id, [made["source_return_cn"]] if made.get("source_return_cn") else []))
    if not entries:
        return
    await _emit_auto_posted_je(
        session,
        company_id=company_id,
        user_id=user_id,
        je_id=f"je:auto:{bill_id}:consigned-return:{lot_id}", record_id=bill_id,
        idem_create=je_idempotency_key(bill_id, f"consigned_return:{lot_id}", "c"),
        idem_posted=je_idempotency_key(bill_id, f"consigned_return:{lot_id}", "p"),
        memo=f"Consigned goods returned by a customer, bought on {bill_id}",
        ts=ts,
        entries=entries,
        metadata_={"trigger": "doc.converted_to_bill", "doc_id": bill_id, "item_id": lot_id},
    )


async def return_receipt_booked(session, company_id, cn_id: str, key: str | None = None) -> dict[str | None, _Dec]:
    """The cost of goods sold credit note ``cn_id``'s receipt of returned goods under ``key``
    took back, per inventory account and consignor payable it put the goods back on, as its
    standing entry (live_entries) posted it; empty when it posted none or its entry no longer
    stands. With no ``key``, the same per scope summed over every standing return entry of the
    note, its undos included: an undo reads negative, by what it put back on cost of sales.
    Every release posts what it booked here (an older one summed its lots per account before
    rounding, and an undo of one swapped what that release chose), so this, never a value
    worked out from a lot's cost, is what the receipts reversed. An entry posts the reversal on
    its COGS lines and then the accounts the goods went back to, before any stock gain
    (create_for_return_received; an undo the same lines swapped), so those accounts are read in
    order up to the COGS lines' amount, wherever the COGS lines sit; an entry whose accounts
    cannot cover that amount keeps only its total, under None."""
    if key is None:
        rows = await _doc_auto_jes(session, company_id, cn_id, "return:", posted=True)
    else:
        je_id = (await live_entries(session, company_id, [_return_je_id(cn_id, key)]))[_return_je_id(cn_id, key)]
        row = await session.get(Projection, {"company_id": company_id, "entity_id": je_id})
        rows = [row] if row is not None and (row.state or {}).get("status") == "posted" else []
    settings = await current_settings(session, company_id)
    survivors = await merge_survivors(session, company_id)
    out: dict[str | None, _Dec] = {}
    for row in rows:
        for scope, amount in _return_entry_booked(row.state.get("entries") or [], settings, survivors).items():
            out[scope] = money_total((out.get(scope, _Dec(0)), amount))
    return out


def _return_entry_booked(entries: list[dict], settings: dict, survivors) -> dict[str | None, _Dec]:
    """return_receipt_booked of one entry's lines, signed by its COGS lines' net credit."""
    total = money_total(money_net(e.get("credit"), e.get("debit")) for e in entries if line_has_role(settings, e, R.COGS))
    if not total:
        return {}
    sign = 1 if total > 0 else -1
    out: dict[str | None, _Dec] = {}
    left = sign * total
    for e in entries:
        if line_has_role(settings, e, R.COGS):
            continue
        if left <= 0:
            break
        payable = line_has_role(settings, e, R.CONSIGNOR_PAYABLE)
        if not payable and not any(line_has_role(settings, e, r) for r in (R.INVENTORY_PURCHASED, R.INVENTORY_OPENING)):
            break
        scope = surviving_key(party_key(e["account"], e.get("contact")), survivors) if payable else e["account"]
        amount = min(sign * money_net(e.get("debit"), e.get("credit")), left)
        out[scope] = money_total((out.get(scope, _Dec(0)), sign * amount))
        left = money_net(left, amount)
    return out if left == 0 else {None: total}


async def return_receipt_standing(session, company_id, cn_id: str) -> tuple[dict[str, dict], list[str]]:
    """What a credit note's undo takes back, read before the undo is recorded: the lots its
    receipts of returned goods created since its last undo (lot id -> the data it was created
    with, ledger_sources.lots_created_by) and the ids of the entries to reverse, found by what
    each entry records (ledger_sources), never by its id: those receipts' postings and every
    later posting on those lots (a value change or cost restatement, the bill that bought
    consigned goods back). The note's stored goods received never widen either."""
    from celerp.services.ledger_sources import last_event_id, lot_entry_ids, lots_created_by, record_entry_ids

    last_undo = await last_event_id(session, company_id, cn_id, "doc.return_undone")
    lots = await lots_created_by(session, company_id, cn_id, "source_return_cn", after=last_undo)
    return lots, sorted({*await record_entry_ids(session, company_id, cn_id, trigger="doc.return_received", after=last_undo),
                         *await lot_entry_ids(session, company_id, lots, after=last_undo)})


async def create_for_return_undone(session, *, company_id, user_id, cn_id: str, entry_ids: list[str],
                                   unique_suffix: str, undone_at: str) -> None:
    """Undo of a credit note's receipts: post every line they booked back, swapped.

    Reversed are the entries ``entry_ids`` names (return_receipt_standing), each followed
    through live_entries to a void's restored copy: the receipts and every later posting on
    the lots they wrote. The books return to what they were before the receipts, whatever the
    lots carry today.

    unique_suffix must be unique per call (e.g. a UUID) so repeated undo attempts each get their own JE.
    undone_at is when the undo was recorded; the entry is dated its business day.
    """
    standing = [je for je in (await live_entries(session, company_id, entry_ids)).values() if je]
    rows = (await session.execute(_select(Projection).where(
        Projection.company_id == company_id, Projection.entity_type == "journal_entry",
        Projection.entity_id.in_(standing),
        Projection.state["status"].as_string() == "posted",
    ).order_by(Projection.entity_id))).scalars().all() if standing else []
    entries = [swapped(e) for row in rows for e in row.state.get("entries") or []]
    if not entries:
        return
    await _emit_auto_posted_je(
        session,
        company_id=company_id,
        user_id=user_id,
        je_id=_return_je_id(cn_id, f"undo:{unique_suffix}"), record_id=cn_id,
        idem_create=je_idempotency_key(cn_id, f"return.undo.{unique_suffix}", "c"),
        idem_posted=je_idempotency_key(cn_id, f"return.undo.{unique_suffix}", "p"),
        memo=f"Auto JE for {cn_id} return undone (receipt postings reversed)",
        ts=await entry_day(session, company_id, undone_at),
        entries=entries,
        metadata_={"trigger": "doc.return_undone", "cn_id": cn_id, "reverses": [row.entity_id for row in rows]},
    )


async def void_landed_capitalisation(session, *, company_id, user_id, doc_id: str, undo_key: str,
                                     held_by_lot: dict[str, dict[str, float]], lots: list[tuple[dict[str, _Dec], _Dec]],
                                     trigger: str, reason: str,
                                     sent_back: float | None) -> None:
    """Void the entries that capitalised a bill's landed cost when its receipt is undone or
    the bill goes back to its purchase order (``trigger``, with the void's ``reason``), so
    the cost goes back to the clearing accounts it came from. ``held_by_lot`` is what each
    lot still holds of it on its inventory account, which is what leaves them. Where that
    differs from what was capitalised there, the difference is what the lots let go of since:
    the part that went back to the supplier with returned goods (``sent_back``, never more than
    the returns it still answers for booked there, _landed_returns) comes back off
    stock shrinkage, where the return expensed it, and the rest off cost of goods sold, where
    the sales expensed it. With ``sent_back`` None (an undone receipt) all of it is stock
    shrinkage, so the undo never takes back more than the lots still hold and the books follow
    the lots. Each part comes back off the accounts it was booked on (rule V, booked_role_weights):
    the shrinkage where the bill's landed-return entries put it, the cost of goods sold where the
    invoices that shipped the bill's goods booked theirs. ``lots`` is, per lot the bill put landed
    cost on, the lots its goods went to, each with the landed cost of the bill it carries, and the
    landed cost those in stock no longer hold between them (what the units that left took along):
    each sale's weight is what the lots it shipped carry."""
    rows = await _posted_landed_caps(session, company_id, doc_id)
    settings = await current_settings(session, company_id)
    holds = await _landed_on_lots(session, company_id, doc_id, settings, cell=_landed_cell)
    on_lots: dict[str, _Dec] = {}
    for row in rows:
        for e in row.state.get("entries") or []:
            if _on_lot(settings, e):
                on_lots[e["account"]] = (on_lots.get(e["account"], _Dec(0)) + to_decimal(e.get("debit") or 0)
                                         - to_decimal(e.get("credit") or 0))
        await _void_je_if_posted(
            session, company_id=company_id, user_id=user_id, doc_id=doc_id, je_id=row.entity_id,
            idem_key=f"{row.entity_id}:void:{undo_key}", reason=reason, trigger=trigger,
        )
    currency = await company_currency(session, company_id)
    held_by_account: dict[str, _Dec] = {}
    for by_account in held_by_lot.values():
        for code, amount in by_account.items():
            held_by_account[code] = money_total((held_by_account.get(code, _Dec(0)), amount))
    left = {code: round_money(on_lots.get(code, _Dec(0)) - held_by_account.get(code, _Dec(0)), currency)
            for code in sorted({*on_lots, *held_by_account})}
    left = {code: v for code, v in left.items() if v}
    went_back = entry_lines(await _landed_returns(session, company_id, doc_id))
    put = _held_by_fund(entry_lines(rows), lambda e: _on_lot(settings, e),
                        cell=lambda e: (_landed_cell(e)[0], e["account"]))
    # (role, account) -> the cell as booked (_landed_cell) -> amount: onto a stock account
    # (role None; negative: off it), off an expense account.
    cells: dict[tuple, dict[tuple, _Dec]] = {}

    def cell_takes(at: tuple, cell: tuple, part: _Dec) -> None:
        cells.setdefault(at, {})[cell] = money_total((cells.get(at, {}).get(cell, _Dec(0)), part))

    # A lot that stands on another stock account than the one its landed cost was capitalised
    # on (moved there since) gives it up where it stands, cell by cell as the books hold it
    # for that lot (_landed_cell) and never more than they hold, and the account it was
    # capitalised on takes the same cells back; what the lot holds beyond its record holds no fund.
    for lot, by_account in sorted(held_by_lot.items()):
        came = {stock: v for (of, stock), v in put.items() if of == lot}
        own = {cell: v for cell, v in holds.items() if cell[0] == lot}
        for code, amount in sorted(by_account.items()):
            if came and code not in came and any(fund for _, _, fund, _ in own):
                recorded = min(round_money(to_decimal(amount), currency), money_total(own.values()))
                for cell, part in split_on_weights(own, recorded, currency):
                    for stock, piece in ((code, -part), *split_on_weights(came, part, currency)):
                        cell_takes((None, stock), cell, piece)
    if not left and not cells:
        return
    total = money_total(left.values())
    shrinkage = total
    # What the returns this capitalisation still answers for expensed, cell by cell (_landed_cell).
    returned = _held_by_fund(went_back, lambda e: R.STOCK_SHRINKAGE.value in line_roles(settings, e),
                             cell=lambda e: (e["account"], *_landed_cell(e)))
    if sent_back is not None and total > 0:
        # Goods gone before the bill were expensed by the capitalisation voided above, so what
        # their lots record came off no stock.
        gone = money_total(_held_by_fund(entry_lines(rows), lambda e: R.STOCK_SHRINKAGE.value in line_roles(settings, e)).values())
        shrinkage = min(total, max(round_money(to_decimal(sent_back) - gone, currency), _Dec(0)))
        # Never more than those returns booked there. A return an earlier release booked no
        # entry for leaves the rest of ``sent_back`` as it is.
        if returned:
            shrinkage = min(shrinkage, money_total(returned.values()))
    entries = [*(_lot_line(settings, code, debit=max(v, _Dec(0)),
                           credit=max(-v, _Dec(0))) for code, v in left.items())]
    sold = total - shrinkage
    # What the sales expensed comes back off each sale by the landed cost of this document the
    # lots it shipped took along, which each of them carries still (``lots``): each family's
    # part over the sales that have lots of it out, on the accounts each sale holds its cost of
    # sales on. Units a sale still holds in stock are in no shipped lot, so they took none, and
    # nothing else an invoice sold weighs in.
    carried: dict[str, _Dec] = {}
    for family, let_go in (lots if sold else ()):
        sellers: set[str] = set()
        for lot in sorted(family):
            sellers |= {seller for seller, _cycle, _index in await allocations_naming_lot(session, company_id, lot)}
        out = (await _shipments(session, company_id, sellers)).out
        took = {seller: money_total(family[row.entity_id] for row in out.get(seller, ()) if row.entity_id in family)
                for seller in sorted(sellers)}
        took = {seller: amount for seller, amount in took.items() if amount > 0}
        if let_go > 0 and took:
            for seller, part in zip(took, allocate_pro_rata(let_go, list(took.values()), currency)):
                carried[seller] = money_total((carried.get(seller, _Dec(0)), part))
    held_on = {seller: _standing_on(settings, await cogs_legs(session, company_id, [seller]), R.COGS)
               for seller in sorted(carried) if carried[seller] > 0}
    held_on = {seller: on for seller, on in held_on.items() if on}
    taken: dict[str, dict[str, str]] = {}
    parts = [(R.STOCK_SHRINKAGE, code, a) for code, a in split_on_weights(await booked_role_weights(
        session, company_id, went_back, R.STOCK_SHRINKAGE), shrinkage, currency)]
    for seller, share in zip(held_on, allocate_pro_rata(sold, [carried[d] for d in held_on], currency) if held_on else ()):
        for code, a in split_on_weights(held_on[seller], share, currency):
            parts.append((R.COGS, code, a))
            if a:
                taken.setdefault(seller, {})[code] = str(-a)
    if sold and not held_on:
        parts += [(R.COGS, code, a) for code, a in split_on_weights(
            await booked_role_weights(session, company_id, [], R.COGS), sold, currency)]
    expensed = {role: [_line(code, role, debit=max(-amount, _Dec(0)), credit=max(amount, _Dec(0)))
                       for part, code, amount in parts if part is role and amount]
                for role in (R.STOCK_SHRINKAGE, R.COGS)}
    # The shrinkage comes back cell by cell as the returns booked it (_landed_cell): off the
    # account, in the fund and for the lines that paid each return expensed it on, and onto the
    # stock account the capitalisation put that lot's landed cost on, in the same fund and for
    # the same lines; what the sales expensed carries no fund, as the sales booked it.
    spent = dict(split_on_weights(returned, shrinkage, currency)) if returned else {}
    funded = shrinkage > 0 and any(fund for _, _, _, fund, _ in spent)
    for (code, *cell), amount in spent.items() if funded else ():
        cell_takes((R.STOCK_SHRINKAGE, code), tuple(cell), amount)
        for stock, part in split_on_weights({stock: v for (of, stock), v in put.items() if of == cell[0]}
                                            or {stock: v for stock, v in left.items() if v > 0}, amount, currency):
            cell_takes((None, stock), tuple(cell), part)
    if cells:
        funds = await _posted_line_funds(session, company_id, doc_id)

        def booked(at: tuple) -> list[dict]:
            role, code = at
            return [leg for cell, part in sorted(cells[at].items()) if part
                    for side in (("credit" if (role is None) == (part < 0) else "debit"),)
                    for leg in _side_by_funds(
                        [_line(code, role, **{side: abs(part)}) if role else _lot_line(settings, code, **{side: abs(part)})],
                        [_as_booked(cell, abs(part))], funds, currency)]
        entries = []
        for code in sorted({*left, *(code for role, code in cells if role is None)}):
            rest = left.get(code, _Dec(0)) - money_total(cells.get((None, code), {}).values())
            entries += [*(booked((None, code)) if (None, code) in cells else ()),
                        *([_lot_line(settings, code, debit=max(rest, _Dec(0)), credit=max(-rest, _Dec(0)))] if rest else [])]
        if funded:
            expensed[R.STOCK_SHRINKAGE] = [line for at in sorted(at for at in cells if at[0]) for line in booked(at)]
    entries += [*expensed[R.STOCK_SHRINKAGE], *expensed[R.COGS]]
    await _emit_auto_posted_je(
        session,
        company_id=company_id,
        user_id=user_id,
        je_id=f"je:auto:{doc_id}:landed-left:{undo_key}", record_id=doc_id,
        idem_create=je_idempotency_key(doc_id, f"landed.left:{undo_key}", "c"),
        idem_posted=je_idempotency_key(doc_id, f"landed.left:{undo_key}", "p"),
        memo=f"Auto JE for {doc_id} landed cost the lots no longer hold when its capitalisation was reversed",
        ts=await entry_day(session, company_id),
        entries=entries,
        metadata_={"trigger": trigger, "doc_id": doc_id, **({_COGS_TAKEN: taken} if taken else {})},
    )


async def create_for_mfg_movement(
    session, *, company_id, user_id, order_id: str, movement: str, memo: str, wip_code: str | None,
    wip: _Dec, lots: dict[str, _Dec], waste: _Dec = _Dec(0), equity: _Dec = _Dec(0), day: str,
) -> None:
    """Post one production run movement: ``wip`` onto (positive) or off (negative) the run's
    work in progress account ``wip_code``, ``lots`` onto or off the inventory accounts the lots
    record, ``waste`` to cost of goods sold, and ``equity`` (value the books first recognize,
    as opening stock is) to retained earnings. Amounts are already money in the company
    currency and balance. ``movement`` names the operation (issue:<key>, return:<key>,
    receive:<key>, unreceive:<key>, complete:<key>, reopen:<key>, wip-opened) and keys the entry, so a retried operation posts nothing more. Nothing posts
    when every amount is zero."""
    def _side(amount: _Dec) -> dict:
        value = to_stored_float(abs(amount))
        return {"debit": value} if amount > 0 else {"credit": value}

    settings = await current_settings(session, company_id)
    entries = [_lot_line(settings, code, **_side(amount)) for code, amount in sorted(lots.items()) if amount]
    if wip:
        entries.append(_line(wip_code, R.WORK_IN_PROGRESS, **_side(wip)))
    if waste:
        entries.append(_line(await resolve(session, company_id, R.COGS), R.COGS, **_side(waste)))
    if equity:
        entries.append(_line(await resolve(session, company_id, R.RETAINED_EARNINGS), R.RETAINED_EARNINGS,
                             **_side(equity)))
    if not entries:
        return
    await _emit_auto_posted_je(
        session,
        company_id=company_id,
        user_id=user_id,
        je_id=f"je:auto:{order_id}:{movement}", record_id=order_id,
        idem_create=je_idempotency_key(order_id, f"mfg.{movement}", "c"),
        idem_posted=je_idempotency_key(order_id, f"mfg.{movement}", "p"),
        memo=memo,
        ts=day,
        entries=entries,
        metadata_={"trigger": f"mfg.order.{movement.split(':')[0]}", "order_id": order_id},
    )


# Memo prefix per list-adjustment kind; the full memo is "<prefix> <list_id>".
_ADJUST_MEMO = {"audit": "Inventory audit adjustment", "writeoff": "Inventory write-off",
                "writeoff_cost": "Inventory write-off cost correction"}


def _list_adjustment_je_id(list_id: str, kind: str, cycle: int) -> str:
    return f"je:auto:{list_id}:{kind}:{cycle}"


def list_adjustment_scope(je_id: str, kind: str, cycle: int = 0) -> str:
    """The scope a list-adjustment entry was posted under: the inverse of _list_adjustment_je_id."""
    return je_id.removeprefix("je:auto:").removesuffix(f":{kind}:{cycle}")


async def create_for_line_adjustment(
    session, *, company_id, user_id, list_id: str, kind: str, entries: list[dict], cycle: int = 0,
    recorded: object = None, scope: str | None = None,
) -> None:
    """Post one balanced auto JE for a list terminal that adjusts stock value, dated the
    business day of ``recorded``, when the terminal started (entry_day).

    `entries` is the caller-built balanced set of debit/credit lines: audit builds fixed
    shrinkage/overage lines; write-off builds one debit per chosen destination account against
    a single Inventory credit. Idempotency is namespaced by kind+cycle so audit and write-off
    never collide, and a re-run after an undo posts a fresh cycle rather than a duplicate.

    `scope` namespaces the entry id and its idempotency when one List posts more than one
    entry of a kind (a write-off's cost corrections); the entry still names `list_id` as
    its source, so it shows on the List it belongs to.
    """
    if not entries:
        return  # nothing to post (no value change)
    scope = scope or list_id
    await _emit_auto_posted_je(
        session,
        company_id=company_id,
        user_id=user_id,
        je_id=_list_adjustment_je_id(scope, kind, cycle), record_id=list_id,
        idem_create=je_idempotency_key(scope, f"{kind}.adjusted:{cycle}", "c"),
        idem_posted=je_idempotency_key(scope, f"{kind}.adjusted:{cycle}", "p"),
        memo=f"{_ADJUST_MEMO.get(kind, kind)} {list_id}",
        ts=await entry_day(session, company_id, recorded),
        entries=entries,
        metadata_={"trigger": f"{kind}.adjusted", "list_id": list_id},
    )


async def void_for_list_adjustment(session, *, company_id, user_id, list_id: str, kind: str, cycle: int = 0,
                                   scope: str | None = None) -> None:
    """Void a list-adjustment JE (undo), `scope` as create_for_line_adjustment posted it. No-op if
    it was never posted (zero-value adjustment)."""
    scope = scope or list_id
    je_id = _list_adjustment_je_id(scope, kind, cycle)
    row = await session.get(Projection, {"company_id": company_id, "entity_id": je_id})
    if row is not None and row.state.get("status") == "posted":
        await emit_event(
            session,
            company_id=company_id,
            entity_id=je_id,
            entity_type="journal_entry",
            event_type="acc.journal_entry.voided",
            data=je_void_data(f"Reversed: {kind} {list_id} stock adjustment undone", row.state),
            actor_id=user_id,
            location_id=None,
            source="auto_je",
            idempotency_key=je_idempotency_key(scope, f"{kind}.undo:{cycle}", "void"),
            metadata_={"trigger": f"{kind}.undo", "list_id": list_id},
        )


async def create_for_audit_adjustment(
    session, *, company_id, user_id, list_id: str, shrinkage: dict[str, float], overage: dict[str, float],
    cycle: int = 0, recorded: object = None,
) -> None:
    """Post the balanced inventory write-down/up JE for an audit's stock adjustment.

    shrinkage / overage = value lost (count below system) / gained, per inventory account
    of the lots counted.
    Shrinkage (count below system) is Dr stock shrinkage / Cr inventory; overage is Dr inventory /
    Cr stock gains. Thin wrapper: builds those entries and delegates to the shared list-adjustment
    poster (kind="audit"), so audit and write-off share one posting core.
    """
    currency = await company_currency(session, company_id)
    lost = {code: round_money(v, currency) for code, v in sorted(shrinkage.items())}
    gained = {code: round_money(v, currency) for code, v in sorted(overage.items())}
    shrink_d, over_d = money_total(lost.values()), money_total(gained.values())
    if not (shrink_d > 0 or over_d > 0):
        return
    entries: list[dict] = []
    if shrink_d > 0:
        settings = await current_settings(session, company_id)
        entries.append(_line(await resolve(session, company_id, R.STOCK_SHRINKAGE), R.STOCK_SHRINKAGE, debit=shrink_d))
        entries += [_lot_line(settings, code, credit=a)
                    for code, a in lost.items() if a]
    entries += await stock_gain_lines(session, company_id, gained)
    await create_for_line_adjustment(
        session, company_id=company_id, user_id=user_id, list_id=list_id,
        kind="audit", entries=entries, cycle=cycle, recorded=recorded,
    )


async def void_for_audit_adjustment(session, *, company_id, user_id, list_id: str, cycle: int = 0) -> None:
    """Void the audit-adjustment JE (undo). No-op if it was never posted (zero-value adjustment)."""
    await void_for_list_adjustment(
        session, company_id=company_id, user_id=user_id, list_id=list_id, kind="audit", cycle=cycle,
    )


async def book_opening_inventory(
    session,
    *,
    company_id,
    user_id,
    in_production: _Dec,
) -> None:
    """Auto-post (or update) the opening inventory JE for pre-system stock.

    Computes gap = catalog_cost_total (stocked, non-consignment, non-archived, plus
    ``in_production``: what older releases issued to runs still open while the inventory
    accounts kept carrying it, lot_origin.in_production) minus the sum of all JE-backed balances on the inventory value accounts
    (excluding the OB JE itself). The gap is rounded once to the company currency; a positive representable
    amount emits/updates je:auto:opening-inventory:{company_id}, while zero voids the OB JE.

    The gap is debited to each account that has served as the opening inventory
    account, up to what the lots recording it hold beyond what is already posted
    there, so every such account carries exactly its lots' value after the opening
    account is changed; whatever is left goes to the current opening account.

    When the gap or its split changes, voids the old JE and posts a fresh one so
    it stays current. Each void and repost is keyed on the entry's ledger version
    read before it, so every restatement is its own transition and returning to an
    earlier amount posts again. Idempotent. The caller holds the company lock
    (company_lock.locked_company), which serializes concurrent restatements. Raises
    when the entry cannot be written (posting accounts, a period lock on either half,
    an unreadable timezone), before anything changes.
    """
    from sqlalchemy import select as _sel

    from celerp.services.company_lock import holds_company_lock

    if not holds_company_lock(session, company_id):
        raise RuntimeError("book_opening_inventory needs the company lock; take locked_company() first")

    # --- Catalog cost: sum total_cost for stocked, non-consignment, non-archived items ---
    item_rows = (
        await session.execute(
            _sel(Projection).where(
                Projection.company_id == company_id,
                Projection.entity_type == "item",
            )
        )
    ).scalars().all()

    catalog_total = _Dec("0")
    by_lot_account: dict[str, _Dec] = {}  # catalog cost per recorded inventory account
    for row in item_rows:
        value = held_value(row)
        if value is None:
            continue
        catalog_total += value
        if row.state.get(LOT_ACCOUNT_FIELD):
            by_lot_account[row.state[LOT_ACCOUNT_FIELD]] = by_lot_account.get(row.state[LOT_ACCOUNT_FIELD], _Dec("0")) + value

    catalog_total += in_production

    # --- JE-backed inventory: every posted line that holds the value of goods on hand ---
    je_rows = (
        await session.execute(
            _sel(Projection).where(
                Projection.company_id == company_id,
                Projection.entity_type == "journal_entry",
            )
        )
    ).scalars().all()

    # Inventory value is every line posted for goods, their opening balance, or landed cost
    # waiting to be capitalised (INVENTORY_VALUE_ROLES). catalog cost_total includes capitalised
    # landed cost, so the JE-backed sum must cover the clearing roles too or the landed amount
    # would show up as a spurious opening-balance gap.
    settings = await current_settings(session, company_id)
    value_roles = {str(r) for r in INVENTORY_VALUE_ROLES}
    ob_je_id = f"je:auto:opening-inventory:{company_id}"
    je_backed = _Dec("0")
    backed_by_account: dict[str, _Dec] = {}
    ob_proj = None
    for row in je_rows:
        if row.entity_id == ob_je_id:
            ob_proj = row
            continue  # exclude OB JE itself from gap calculation
        s = row.state
        if s.get("status") != "posted":
            continue
        for entry in s.get("entries", []):
            if value_roles.intersection(line_roles(settings, entry)):
                net = _Dec(str(entry.get("debit") or 0)) - _Dec(str(entry.get("credit") or 0))
                je_backed += net
                code = entry.get("account")
                backed_by_account[code] = backed_by_account.get(code, _Dec("0")) + net

    gap = catalog_total - je_backed
    base_currency = settings.get("currency", "USD")

    # Current OB JE split (empty if not posted): its opening-inventory debits, per account
    current: dict[str, _Dec] = {}
    if ob_proj and ob_proj.state.get("status") == "posted":
        for entry in ob_proj.state.get("entries", []):
            if to_float(entry.get("debit") or 0) and line_has_role(settings, entry, R.INVENTORY_OPENING):
                current[entry["account"]] = round_money(entry["debit"], base_currency)

    needed_d = round_money(gap, base_currency)
    if needed_d < 0:
        needed_d = _Dec("0")
    needed = to_stored_float(needed_d)

    split: dict[str, _Dec] = {}
    if needed_d > 0:
        acc = await resolve_many(session, company_id, [R.INVENTORY_OPENING, R.RETAINED_EARNINGS])
        left = needed_d
        opening = scope_codes(settings, R.INVENTORY_OPENING)
        for code in sorted(c for c in {*by_lot_account, *backed_by_account} if c in opening):
            share = min(round_money(by_lot_account.get(code, _Dec("0")) - backed_by_account.get(code, _Dec("0")),
                                    base_currency), left)
            if share > 0:
                split[code] = share
                left -= share
        if left > 0:
            target = acc[R.INVENTORY_OPENING]
            split[target] = split.get(target, _Dec("0")) + left

    if split == current:
        # Split is correct - but also void+repost if the JE is missing a ts (dateless legacy)
        if not (ob_proj and ob_proj.state.get("status") == "posted" and not ob_proj.state.get("ts")):
            return  # already correct and has a date, nothing to do

    # Both halves (void + repost) are lock-checked BEFORE anything mutates, so a lock
    # can never leave a half-done restatement behind. The entry is dated the
    # company's business day.
    from celerp.events.engine import _check_period_lock

    today = await entry_day(session, company_id)
    version = (ob_proj.version if ob_proj else 0) or 0
    if ob_proj and ob_proj.state.get("status") == "posted":
        await void_reversal(session, company_id, ob_je_id, je_void_data("", ob_proj.state))
    if needed_d > 0:
        await _check_period_lock(session, company_id, {"ts": today})
    # Void the existing OB JE if posted (amount changed or gap closed)
    if ob_proj and ob_proj.state.get("status") == "posted":
        from celerp.events.engine import emit_event as _emit
        await _emit(
            session,
            company_id=company_id,
            entity_id=ob_je_id,
            entity_type="journal_entry",
            event_type="acc.journal_entry.voided",
            data=je_void_data("opening inventory amount updated", ob_proj.state),
            actor_id=user_id,
            location_id=None,
            source="auto_je",
            idempotency_key=f"opening-inv:{company_id}:void:{version}",
            metadata_={"trigger": "opening_inventory.auto"},
        )

    if needed_d <= 0:
        return  # gap closed, no new JE needed

    await _emit_auto_posted_je(
        session,
        company_id=company_id,
        user_id=user_id,
        je_id=ob_je_id, record_id=None,
        idem_create=f"opening-inv:{company_id}:c:{version}",
        idem_posted=f"opening-inv:{company_id}:p:{version}",
        memo="Opening inventory balance (pre-system stock)",
        entries=[
            *(_line(code, R.INVENTORY_OPENING, debit=v) for code, v in sorted(split.items())),
            _line(acc[R.RETAINED_EARNINGS], R.RETAINED_EARNINGS, credit=needed),
        ],
        metadata_={"trigger": "opening_inventory.auto"},
        ts=today,
    )
