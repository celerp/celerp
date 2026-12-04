# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1

"""What a document's physical stock lines have been sent and still owe."""

from __future__ import annotations

import uuid as _uuid
from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from celerp.accounting_roles import VALUED_FROM_KEY
from celerp.models.projections import Projection
from celerp.services.money import money_net, money_total, received_share, round_money, to_decimal
from celerp.services.units import is_non_stock_line, sum_quantities


def _to_uuid(val) -> _uuid.UUID:
    """Coerce str or UUID to UUID."""
    return val if isinstance(val, _uuid.UUID) else _uuid.UUID(str(val))


def sale_share(lot: dict, relieved: Decimal, had: Decimal, units: Decimal, currency: str) -> Decimal:
    """The share of what a sold lot's sale relieved (``relieved``, sale_relieved) that its units
    ``had`` to ``had + units`` carry (received_share), so the shares of a whole that comes back
    in parts add up to it exactly. Only a lot that went out with units is taken back: a lot
    recording none is refused by name there (money.err_share_outside_whole, 422)."""
    return received_share(relieved, had, had + units, to_decimal(lot.get("quantity")), currency)


def returned_cost(lot: dict, relieved: Decimal, back: tuple[Decimal, Decimal], quantity: Decimal,
                  currency: str) -> Decimal:
    """What ``quantity`` more units of a sold lot bring back when ``back`` (units, booked) of it
    are back in stock already (returned_from): their own share of what the sale relieved
    (``relieved``, sale_relieved; sale_share), never more than the sale has left to relieve
    (that less what returns booked against it), and the units that reach what it sold take
    exactly what is left. So a sale's cost comes back once in all, a history booked above or
    below its share never moves a later receipt's own share, and never what its stock left
    behind costs now. The one rule a return is costed by. A lot recording no units is never
    asked for a share here: every quantity reaches what it sold, so it takes what the sale has
    left (callers pass only parts that went out with units, so that case does not arise)."""
    units, booked = back
    sold = to_decimal(lot.get("quantity"))
    left = max(relieved - booked, Decimal(0))
    return left if units + quantity >= sold else min(sale_share(lot, relieved, units, quantity, currency), left)


async def sale_relieved(session: AsyncSession, cid, lots: dict[str, dict], currency: str) -> dict[str, Decimal]:
    """Per sold lot of ``lots`` ({lot id: state}), what its sale booked for it: its share of the
    cost its sale's line posted, as the finalize entry's allocation snapshot holds it
    (auto_je.recognized_cogs_of on the lot's ``status_doc_id``), split over the line's lots by
    what each weighed there (auto_je._shares, as the entry posted it), and a lot's share over
    the parts of it the sale shipped (the lot, or parts split off it), by quantity
    (money.allocate_pro_rata). An older release costed a line's lots summed before rounding,
    so a lot's own cost rounded is not what was booked for it. A lot the snapshot does not
    hold at the cost it carries (no snapshot, a quantity shipped apart from what it costed, a
    cost corrected since and booked on its own) relieved its own cost of sale rounded
    (auto_je.lot_cost_of_sale), as the sale or the correction booked it."""
    from celerp.services import auto_je
    from celerp.services.money import allocate_pro_rata

    out = {lot: round_money(auto_je.lot_cost_of_sale(state), currency) for lot, state in lots.items()}
    docs = sorted({str(s.get("status_doc_id")) for s in lots.values() if s.get("status_doc_id")})
    for doc_id, recognized in (await auto_je.recognized_cogs_of(session, cid, docs)).items():
        sold = {lot: s for lot, s in lots.items() if str(s.get("status_doc_id")) == doc_id}
        for alloc in recognized.allocations.values():
            named = alloc.get("lots") or []
            parts = {x["lot_entity_id"]: to_decimal(x.get("qty")) * to_decimal(x.get("unit_cost")) for x in named}
            if not parts or len(parts) != len(named) or not alloc.get("amount"):
                continue
            for lot_id, share in auto_je._shares(parts, alloc["amount"], currency).items():
                members = sorted(m for m, s in sold.items() if m == lot_id or s.get("split_from") == lot_id)
                qty = [to_decimal(sold[m].get("quantity")) for m in members]
                if (members and sum(qty) == next(to_decimal(x.get("qty")) for x in named if x["lot_entity_id"] == lot_id)
                        and round_money(parts[lot_id], currency)
                        == round_money(sum(auto_je.lot_cost_of_sale(sold[m]) for m in members), currency)):
                    out.update(zip(members, allocate_pro_rata(share, qty, currency)))
    return out


@dataclass(frozen=True)
class ReturnExcess:
    """What a credit note's receipts recorded apart from what was sold of a product (historical
    data only; this release books neither): ``units`` back that no eligible sale sent out, and
    ``value`` what the receipts booked less the share of each sale's cost the units they took
    back carry (above it positive, below it negative). The books keep both as recorded (owner
    return spec 5); this only names them."""
    sku: str
    units: Decimal
    value: Decimal


async def returned_from(session: AsyncSession, cid, lot_ids: list[str]) -> dict[str, tuple[Decimal, Decimal]]:
    """Per sold lot, how many of its units are back in stock on credit notes now and what the
    books hold for them: every lot a return valued from it (``VALUED_FROM_KEY``) that its credit
    note still holds (an undone return no longer counts), at the value it was booked at
    (auto_je.lot_cost_of_sale: its cost_total, or the unit cost_price times the quantity an
    older release recorded instead). This is the one reading of what came back of a lot.

    No lot has more back than it went out with: units a return recorded past that (a release
    valued a whole return from one lot) count against the other sold lots of its SKU the return
    could have taken back, most recent first, each sold before the return was received and, on
    a credit note raised on an invoice, sent out by that invoice. Returns are read in the order
    they were received, so the answer is the same whichever lots are asked about.

    The value is only ever what a receipt booked, never a cost worked out for it: each receipt's
    booked value goes to the lots it took back, each up to its own share of what its sale
    relieved, in the order it took them, and what it booked above all of them stays on the lot
    it names. Units no lot can take, and what a receipt booked apart from its lots' shares, are
    named by return_excess and never written back."""
    return (await _return_attribution(session, cid, lot_ids))[0]


async def return_excess(session: AsyncSession, cid, note_id: str, note: dict) -> list[ReturnExcess]:
    """Per product, what credit note ``note_id`` (state ``note``) took back past what was sold
    and booked above the cost relieved, read by the same attribution as returned_from: units no
    eligible sold lot can take, and the value its receipts booked less the share of each sale's
    cost the units it took back carry. Empty when the note matches its sales."""
    lots = sorted({r["item_id"] for r in note.get("return_received_items") or [] if r.get("item_id")})
    excess = (await _return_attribution(session, cid, lots))[1]
    return [x for (note, _), x in sorted(excess.items()) if note == note_id and (x.units or x.value)]


async def _return_attribution(session: AsyncSession, cid, lot_ids: list[str]) -> tuple[
        dict[str, tuple[Decimal, Decimal]], dict[tuple[str, str], ReturnExcess]]:
    """returned_from's reading, and per (credit note, SKU) the ReturnExcess it leaves."""
    from sqlalchemy import or_, select

    from celerp.models.ledger import LedgerEntry
    from celerp.services import auto_je
    from celerp.services.record_quantities import sent_out_by

    if not lot_ids:
        return {}, {}
    items = Projection.company_id == cid, Projection.entity_type == "item"
    skus = {str((r.state or {}).get("sku") or "").strip() for r in (await session.execute(select(Projection).where(
        *items, Projection.entity_id.in_(lot_ids)))).scalars().all()}
    rows = (await session.execute(select(Projection).where(*items, or_(
        Projection.entity_id.in_(lot_ids),
        (Projection.state["status"].as_string() == "sold") & Projection.state["sku"].as_string().in_(skus),
    )))).scalars().all()
    pool = {r.entity_id: r.state or {} for r in rows}
    # The lot's age: its row's creation time, as receive_return's _returned_parts orders lots.
    made_at = {r.entity_id: r.created_at.isoformat() if r.created_at else "" for r in rows}
    made = (await session.execute(select(LedgerEntry).where(
        LedgerEntry.company_id == cid, LedgerEntry.event_type == "item.created",
        LedgerEntry.metadata_[VALUED_FROM_KEY].as_string().in_(list(pool)),
    ).order_by(LedgerEntry.id))).scalars().all()
    notes = {(e.metadata_ or {}).get("source_return_cn") for e in made} - {None}
    if not notes:
        return {}, {}
    held: dict[str, Decimal] = {}  # returned lot -> units its credit note still holds
    invoice_of: dict[str, str | None] = {}
    for n in (await session.execute(select(Projection).where(
        Projection.company_id == cid, Projection.entity_type == "doc", Projection.entity_id.in_(list(notes)),
    ))).scalars().all():
        invoice_of[n.entity_id] = (n.state or {}).get("original_doc_id")
        for r in (n.state or {}).get("return_received_items") or []:
            if r.get("item_id"):
                held[r["item_id"]] = sum_quantities((held.get(r["item_id"], 0), r.get("quantity")))
    # When each lot was sold: its latest shipment, or its creation for a lot that arrived sold.
    sold_at = {e.entity_id: e.id for e in (await session.execute(select(LedgerEntry).where(
        LedgerEntry.company_id == cid, LedgerEntry.entity_id.in_(list(pool)),
        LedgerEntry.event_type.in_(("item.created", "item.fulfilled")),
    ).order_by(LedgerEntry.id))).scalars().all()}
    sent = {lot: to_decimal(state.get("quantity") or 0) for lot, state in pool.items()}
    units_back: dict[str, Decimal] = {}
    parts: dict[int, list[tuple[str, Decimal]]] = {}  # return -> (lot, its sale's share) taken, named lot first
    currency = await auto_je.company_currency(session, cid)
    over: dict[tuple[str, str], tuple[Decimal, Decimal]] = {}  # (note, sku) -> (units, value)

    def note_sku(e: LedgerEntry) -> tuple[str, str]:
        return e.metadata_.get("source_return_cn"), str(pool[e.metadata_[VALUED_FROM_KEY]].get("sku") or "").strip()

    def count(key: tuple[str, str], units: Decimal, value: Decimal) -> None:
        u, v = over.get(key, (Decimal(0), Decimal(0)))
        over[key] = (u + units, money_total((v, value)))

    relieved = await sale_relieved(session, cid, pool, currency)

    def take(e: LedgerEntry, lot: str, units: Decimal) -> None:
        """``units`` of ``lot`` taken back by return ``e``, with the share of what its sale relieved they carry."""
        had = units_back.get(lot, Decimal(0))
        share = sale_share(pool[lot], relieved[lot], had, units, currency) if units else Decimal(0)
        units_back[lot] = had + units
        parts.setdefault(e.id, []).append((lot, share))

    live = [e for e in made if e.entity_id in held]
    excess: list[tuple[LedgerEntry, Decimal]] = []
    for e in live:  # what each return names first, in the order they were received
        units, lot = held[e.entity_id], e.metadata_[VALUED_FROM_KEY]
        got = max(min(units, sent[lot] - units_back.get(lot, Decimal(0))), Decimal(0))
        take(e, lot, got)
        if units > got:
            excess.append((e, units - got))
    for e, units_left in excess:
        lot = e.metadata_[VALUED_FROM_KEY]
        invoice = invoice_of.get(e.metadata_.get("source_return_cn"))
        sku = str(pool[lot].get("sku") or "").strip()
        for other in sorted((o for o in pool if o != lot and str(pool[o].get("sku") or "").strip() == sku
                             and pool[o].get("status") == "sold" and sold_at.get(o, e.id) < e.id
                             and (not invoice or sent_out_by(pool[o], invoice))),
                            key=lambda o: (made_at[o], o), reverse=True):
            units = min(units_left, sent[other] - units_back.get(other, Decimal(0)))
            if units > 0:
                take(e, other, units)
                units_left -= units
        count(note_sku(e), units_left, Decimal(0))
    booked: dict[str, list[Decimal]] = {}  # lot -> what each receipt booked against it
    took_back = await receipts_booked(session, cid, [e.entity_id for e in live], currency)
    for e in live:  # each receipt's booked value over the lots it took back, each up to its share
        left = took_back[e.entity_id]
        count(note_sku(e), Decimal(0), money_net(left, money_total(share for _lot, share in parts[e.id])))
        for lot, share in parts[e.id]:
            given = min(left, share)
            booked.setdefault(lot, []).append(given)
            left = money_net(left, given)
        booked.setdefault(e.metadata_[VALUED_FROM_KEY], []).append(left)
    return ({lot: (units_back.get(lot, Decimal(0)), money_total(booked[lot])) for lot in booked if lot in lot_ids},
            {k: ReturnExcess(k[1], u, v) for k, (u, v) in over.items()})


async def receipts_booked(session: AsyncSession, cid, lot_ids: list[str], currency: str) -> dict[str, Decimal]:
    """Per lot of ``lot_ids`` a return valued from a sale, what the books took back for it: the
    cost of goods sold its receipt's standing entry reversed (auto_je.return_receipt_booked),
    allocated over the lots that receipt valued from a sale by what each recorded
    (money.allocate_pro_rata); 0 for a lot no standing receipt took back. An older release
    posted a receipt's lots summed before rounding, so a lot's own value rounded is not what
    was booked for it; the allocation hands out exactly what was, and never rounds a lot on
    its own."""
    from sqlalchemy import select

    from celerp.models.ledger import LedgerEntry
    from celerp.services import auto_je
    from celerp.services.money import allocate_pro_rata

    if not lot_ids:
        return {}
    made = (await session.execute(select(LedgerEntry).where(
        LedgerEntry.company_id == cid, LedgerEntry.event_type == "item.created",
        LedgerEntry.entity_id.in_(list(lot_ids)), LedgerEntry.metadata_["source_return_cn"].as_string().isnot(None),
    ))).scalars().all()
    notes = sorted({e.metadata_["source_return_cn"] for e in made})
    receipt_of: dict[str, tuple[str, str]] = {}  # returned lot -> (credit note, receipt key)
    for r in (await session.execute(select(LedgerEntry).where(
            LedgerEntry.company_id == cid, LedgerEntry.event_type == "doc.return_received",
            LedgerEntry.entity_id.in_(notes)))).scalars().all():
        for x in (r.data or {}).get("items") or []:
            if isinstance(x, dict) and x.get("item_id"):
                receipt_of[x["item_id"]] = (r.entity_id, r.idempotency_key)
    valued = {e.entity_id: auto_je.lot_cost_of_sale(e.data or {}) for e in (await session.execute(select(LedgerEntry).where(
        LedgerEntry.company_id == cid, LedgerEntry.event_type == "item.created",
        LedgerEntry.entity_id.in_(list(receipt_of)), LedgerEntry.metadata_[VALUED_FROM_KEY].as_string().isnot(None),
    ))).scalars().all()}
    out: dict[str, Decimal] = {lot: Decimal(0) for lot in lot_ids}
    for receipt in sorted({receipt_of[e.entity_id] for e in made if e.entity_id in receipt_of}):
        lots = sorted(lot for lot, of in receipt_of.items() if of == receipt and lot in valued)
        total = await auto_je.return_receipt_booked(session, cid, *receipt)
        if total and any(valued[lot] for lot in lots):
            out.update(zip(lots, allocate_pro_rata(total, [valued[lot] for lot in lots], currency)))
    return out


@dataclass(frozen=True)
class OutstandingLine:
    """A physical stock line of a document: what it ordered and what it has received."""
    index: int
    item_id: str
    ordered: float
    fulfilled: float

    @property
    def outstanding(self) -> float:
        return max(0.0, self.ordered - self.fulfilled)


async def outstanding_physical_lines(session: AsyncSession, company_id, docs: list[Projection]) -> dict[str, list[OutstandingLine]]:
    """For each document, its physical stock lines with what each ordered and what has been
    sent against it and not taken back. Service, freight and other non-stock lines, and lines
    naming no item, are left out; document lines are never changed.

    What is sent is read from the fulfillment record, as the invoice's cost of sales reads
    it: each lot whose latest fulfillment event for the document ships it counts at its
    quantity, on the line it belongs to (auto_je.line_of_lot), so a reversal asks for the
    goods again. Goods an invoice bills from a memo were sent under the memo: a line drawn
    from a memo is sent in full, and for an invoice converted from a memo the memo's record
    counts for the invoice. A lot no line can claim is put on the document's lines of its SKU
    in order, each taking at most what it ordered.

    Goods a customer sent back were taken back too: what of each lot it sent is back in stock
    (returned_from) comes off the line that lot went on."""
    from celerp.services import auto_je
    from sqlalchemy import select

    from celerp.models.ledger import LedgerEntry
    from celerp.services.document_lines import converted_from_memo

    docs = [d for d in docs if d is not None]
    if not docs:
        return {}
    cid = _to_uuid(company_id)
    # The document whose deliveries a fulfillment event records: its own, or the invoice a
    # memo was converted to.
    owner: dict[str, str] = {d.entity_id: d.entity_id for d in docs}
    for d in docs:
        memo = await converted_from_memo(session, cid, d.entity_id, d.state or {})
        if memo:
            owner[memo] = d.entity_id
    events = (await session.execute(
        select(LedgerEntry).where(
            LedgerEntry.company_id == cid,
            LedgerEntry.entity_type == "item",
            LedgerEntry.event_type.in_(("item.fulfilled", "item.fulfillment_reversed")),
            LedgerEntry.data["source_doc_id"].as_string().in_(list(owner)),
        ).order_by(LedgerEntry.id)
    )).scalars().all()
    latest: dict[tuple[str, str], LedgerEntry] = {}  # (document, lot) -> latest event
    recorded: dict[tuple[str, str], tuple[str | None, int | None]] = {}  # (document, lot) -> line its latest fulfillment named
    for e in events:
        source = (e.data or {}).get("source_doc_id")
        key = (owner[source], e.entity_id)
        latest[key] = e
        if e.event_type == "item.fulfilled":
            # A memo's line numbers are the memo's, not the invoice's; a line id is carried
            # across the conversion, so it still names the invoice's line.
            line_id, idx = auto_je.recorded_line(e)
            recorded[key] = (line_id, idx if source == owner[source] else None)
    out_lots = {key: e for key, e in latest.items() if e.event_type == "item.fulfilled"}
    returned = await returned_from(session, cid, sorted({lot for _doc, lot in out_lots}))

    wanted = {lot for _doc, lot in out_lots}
    for d in docs:
        for li in (d.state or {}).get("line_items") or []:
            if li.get("entity_id") or li.get("item_id"):
                wanted.add(li.get("entity_id") or li.get("item_id"))
    items = {r.entity_id: (r.state or {}) for r in (await session.execute(
        select(Projection).where(Projection.company_id == cid, Projection.entity_id.in_(list(wanted)))
    )).scalars().all()} if wanted else {}

    result: dict[str, list[OutstandingLine]] = {}
    for d in docs:
        line_items = (d.state or {}).get("line_items") or []
        physical: dict[int, str] = {}
        for idx, li in enumerate(line_items):
            item_id = li.get("entity_id") or li.get("item_id")
            st = items.get(item_id) if item_id else None
            if st is not None and not is_non_stock_line(st.get("inventory_type"), st.get("sell_by")):
                physical[idx] = item_id
        ordered = {idx: float(line_items[idx].get("quantity") or 0) for idx in physical}
        sent = {idx: ordered[idx] if line_items[idx].get("drawn_from") else 0.0 for idx in physical}
        unclaimed: list[tuple[str, float]] = []
        line_of: dict[str, int | None] = {}  # lot sent -> the line it went on
        for (doc_id, lot), e in out_lots.items():
            if doc_id != d.entity_id:
                continue
            lot_state = items.get(lot)
            qty = float((lot_state or {}).get("quantity") or (e.data or {}).get("quantity_fulfilled") or 0)
            line_id, recorded_idx = recorded.get((doc_id, lot), (None, None))
            idx = auto_je.line_of_lot(line_items, lot, lot_state or {}, recorded_idx, line_id)
            line_of[lot] = idx
            if idx in sent:
                sent[idx] += qty
            else:
                unclaimed.append((str((lot_state or {}).get("sku") or "").strip(), qty))
        for sku, qty in unclaimed:
            for idx in physical:
                if qty <= 1e-9:
                    break
                if str(line_items[idx].get("sku") or "").strip() != sku:
                    continue
                take = min(qty, max(0.0, ordered[idx] - sent[idx]))
                sent[idx] += take
                qty -= take
        for lot, idx in line_of.items():
            # What of a lot it sent is back comes off the line it went on, or for a lot no
            # line claims off the lines of its SKU from the last (returned_from reads every
            # credit note, each kept to the goods it could have taken back).
            qty = float(returned.get(lot, (0, 0))[0])
            sku = str((items.get(lot) or {}).get("sku") or "").strip()
            for at in [idx] if idx in sent else [i for i in reversed(physical)
                                                 if str(line_items[i].get("sku") or "").strip() == sku]:
                take = min(qty, sent[at])
                sent[at] -= take
                qty -= take
        result[d.entity_id] = [
            OutstandingLine(index=idx, item_id=item_id, ordered=ordered[idx], fulfilled=min(sent[idx], ordered[idx]))
            for idx, item_id in physical.items()
        ]
    return result
