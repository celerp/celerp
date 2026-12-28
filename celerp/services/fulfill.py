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
from celerp.services.money import Booked, booked_shares, money_net, money_total, round_money, to_decimal
from celerp.services.units import is_non_stock_line, sum_quantities


# The events that send a lot out on a document and take that shipment back: a lot's latest
# one says whether, and on which document, it stands shipped.
SHIPMENT_EVENTS = ("item.fulfilled", "item.fulfillment_reversed")


def _to_uuid(val) -> _uuid.UUID:
    """Coerce str or UUID to UUID."""
    return val if isinstance(val, _uuid.UUID) else _uuid.UUID(str(val))


def returned_cost(lot: dict, relieved: Decimal, back: tuple[Decimal, Decimal], quantity: Decimal,
                  currency: str) -> Decimal:
    """What ``quantity`` more units of a sold lot bring back when ``back`` (units, booked) of it
    are back in stock already (returned_from): their own share of what the sale relieved
    (``relieved``, sale_relieved), read from the sale as booked (money.booked_shares in units),
    never more than the sale has left to relieve (that less what returns booked against it),
    and the units that reach what it sold take exactly what is left. So a sale's cost comes
    back once in all, a history booked above or below its share never moves a later receipt's
    own share, and never what its stock left behind costs now. The one rule a return is costed
    by."""
    units, booked = back
    return booked_shares([Booked(relieved, to_decimal(lot.get("quantity")), booked, units)], [quantity], currency)[0]


async def sale_relieved(session: AsyncSession, cid, lots: dict[str, dict], currency: str) -> dict[str, Decimal]:
    """Per sold lot of ``lots`` ({lot id: state}), what its sale booked for it: what the
    standing entries of the invoice its own latest shipment event names relieved for it
    (auto_je.sale_relief), which reads every lot that invoice shipped, so the answer never
    depends on which lots are asked about, nor on the lot's stored link to the invoice. An
    invoice whose entries relieved nothing relieved nothing for its lots: they come back as
    goods only. A lot no shipment sent out (one that arrived sold), or one its invoice does not
    ship now, relieved its own cost of sale rounded (auto_je.lot_cost_of_sale)."""
    from sqlalchemy import select

    from celerp.models.ledger import LedgerEntry
    from celerp.services import auto_je

    out = {lot: round_money(auto_je.lot_cost_of_sale(state), currency) for lot, state in lots.items()}
    sold_by: dict[str, str | None] = {}
    for e in (await session.execute(select(LedgerEntry).where(
            LedgerEntry.company_id == cid, LedgerEntry.entity_id.in_(list(lots)),
            LedgerEntry.event_type.in_(SHIPMENT_EVENTS)).order_by(LedgerEntry.id))).scalars():
        sold_by[e.entity_id] = (e.data or {}).get("source_doc_id") if e.event_type == "item.fulfilled" else None
    for doc_id in sorted({str(d) for d in sold_by.values() if d}):
        relief = await auto_je.sale_relief(session, cid, doc_id) or {}
        out.update({lot: relief[lot] for lot, d in sold_by.items() if d == doc_id and lot in relief})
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
    valued a whole return from one lot, or from a lot no sale sent out) count against the other sold lots of its SKU the return
    could have taken back, most recent first, each sold before the return was received and, on
    a credit note raised on an invoice, sent out by that invoice. Returns are read in the order
    they were received, so the answer is the same whichever lots are asked about. Units a
    return brought in as a stock gain (no sold lot had room for them) count against the room an
    earlier receipt, since undone, had taken on such a lot: they stand in for the unit undone.

    The value is only ever what a receipt booked, never a cost worked out for it: each receipt's
    booked value goes to the lots it took back, each up to its own share of what its sale
    relieved, in the order it took them, and what it booked above all of them stays on the lot
    it names. Units no lot can take, and what a receipt booked apart from its lots' shares, are
    named by return_excess and never written back."""
    return (await _return_attribution(session, cid, lot_ids))[0]


async def returned_receipts(session: AsyncSession, cid, note_id: str) -> list[dict]:
    """The goods credit note ``note_id``'s standing receipts of returned goods took back (lot
    id, SKU, quantity), as those receipts' own events record them (ledger_sources.standing_receipts),
    the same reading its undo acts on."""
    from celerp.services.ledger_sources import standing_receipts

    return [r for data in await standing_receipts(session, cid, note_id, "doc.return_received", "doc.return_undone")
            for r in data.get("items") or [] if r.get("item_id")]


async def return_excess(session: AsyncSession, cid, note_id: str) -> list[ReturnExcess]:
    """Per product, what credit note ``note_id`` (state ``note``) took back past what was sold
    and booked above the cost relieved, read by the same attribution as returned_from: units no
    eligible sold lot can take, and the value its receipts booked less the share of each sale's
    cost the units it took back carry. Empty when the note matches its sales."""
    lots = sorted({r["item_id"] for r in await returned_receipts(session, cid, note_id)})
    excess = (await _return_attribution(session, cid, lots))[1]
    return [x for (note, _), x in sorted(excess.items()) if note == note_id and (x.units or x.value)]


async def _return_attribution(session: AsyncSession, cid, lot_ids: list[str]) -> tuple[
        dict[str, tuple[Decimal, Decimal]], dict[tuple[str, str], ReturnExcess]]:
    """returned_from's reading, and per (credit note, SKU) the ReturnExcess it leaves."""
    from sqlalchemy import or_, select

    from celerp.models.ledger import LedgerEntry
    from celerp.services import auto_je
    from celerp.services.account_roles import merge_survivors, sold_lot_key, surviving_key
    from celerp.services.pick import in_recorded_order, most_recent_first
    from celerp.services.record_quantities import sent_out_by

    if not lot_ids:
        return {}, {}
    items = Projection.company_id == cid, Projection.entity_type == "item"
    skus = {str((r.state or {}).get("sku") or "").strip() for r in (await session.execute(select(Projection).where(
        *items, Projection.entity_id.in_(lot_ids)))).scalars().all()}
    # Every lot of the SKUs: an older release valued a return on no invoice from whichever lot
    # its line named, sold or still in stock.
    rows = await in_recorded_order(session, cid, (await session.execute(select(Projection).where(*items, or_(
        Projection.entity_id.in_(lot_ids), Projection.state["sku"].as_string().in_(skus),
    )))).scalars().all())
    pool = {r.entity_id: r.state or {} for r in rows}
    # The lot's age: its row's creation time, as receive_return's _returned_parts orders lots.
    made_at = {r.entity_id: r.created_at.isoformat() if r.created_at else "" for r in rows}
    made = (await session.execute(select(LedgerEntry).where(
        LedgerEntry.company_id == cid, LedgerEntry.event_type == "item.created",
        LedgerEntry.metadata_[VALUED_FROM_KEY].as_string().in_(list(pool)),
    ).order_by(LedgerEntry.id))).scalars().all()
    # Goods a return brought in with no sale to take back (a stock gain, valued from no lot)
    # still came back from the customer: they fill the room an earlier receipt left when it
    # was undone, in units only (they booked no cost of sales).
    found = [e for e in (await session.execute(select(LedgerEntry).where(
        LedgerEntry.company_id == cid, LedgerEntry.event_type == "item.created",
        LedgerEntry.entity_id.in_(list(pool)), LedgerEntry.metadata_["source_return_cn"].isnot(None),
    ).order_by(LedgerEntry.id))).scalars().all() if VALUED_FROM_KEY not in (e.metadata_ or {})]
    notes = {(e.metadata_ or {}).get("source_return_cn") for e in (*made, *found)} - {None}
    if not notes:
        return {}, {}
    held: dict[str, Decimal] = {}  # returned lot -> units its credit note still holds
    invoice_of: dict[str, str | None] = {}
    for n in (await session.execute(select(Projection).where(
        Projection.company_id == cid, Projection.entity_type == "doc", Projection.entity_id.in_(list(notes)),
    ))).scalars().all():
        invoice_of[n.entity_id] = (n.state or {}).get("original_doc_id")
        for r in await returned_receipts(session, cid, n.entity_id):
            held[r["item_id"]] = sum_quantities((held.get(r["item_id"], 0), r.get("quantity")))
    # When each lot was sold: its latest shipment, or its creation for a lot that arrived sold.
    sold_at = {e.entity_id: e.id for e in (await session.execute(select(LedgerEntry).where(
        LedgerEntry.company_id == cid, LedgerEntry.entity_id.in_(list(pool)),
        LedgerEntry.event_type.in_(("item.created", "item.fulfilled")),
    ).order_by(LedgerEntry.id))).scalars().all()}
    # A lot no sale sent out has nothing to take back: what a return valued from it took counts
    # against the SKU's sold lots, as units past what a sold lot sent out do.
    sent = {lot: to_decimal(state.get("quantity") or 0) if lot in lot_ids or state.get("status") == "sold"
            else Decimal(0) for lot, state in pool.items()}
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
    shared: dict[str, Decimal] = {}  # lot -> its sale's share the units taken back so far carry

    def take(e: LedgerEntry, lot: str, units: Decimal) -> None:
        """``units`` of ``lot`` taken back by return ``e``, with the share of what its sale relieved they carry."""
        had, given = units_back.get(lot, Decimal(0)), shared.get(lot, Decimal(0))
        share = booked_shares([Booked(relieved[lot], sent[lot], given, had)], [units], currency)[0]
        units_back[lot], shared[lot] = had + units, given + share
        parts.setdefault(e.id, []).append((lot, share))

    def valued_lot(e: LedgerEntry) -> str:
        """The lot return ``e`` was valued from; a stock gain, valued from no lot, names its own."""
        return e.metadata_.get(VALUED_FROM_KEY, e.entity_id)

    def spill(e: LedgerEntry) -> list[str]:
        """The other sold lots return ``e`` can take back beyond the lot it names, in the order
        it takes them: same SKU, sold before it, sent out by its note's invoice, most recent first."""
        lot = valued_lot(e)
        invoice = invoice_of.get(e.metadata_.get("source_return_cn"))
        sku = str(pool[lot].get("sku") or "").strip()
        return most_recent_first((o for o in pool if o != lot and str(pool[o].get("sku") or "").strip() == sku
                                  and pool[o].get("status") == "sold" and sold_at.get(o, e.id) < e.id
                                  and (not invoice or sent_out_by(pool[o], invoice))), made_at.__getitem__)

    live = [e for e in made if e.entity_id in held]
    gains = [e for e in found if e.entity_id in held]
    reopened: dict[str, Decimal] = {}  # sold lot -> units undone receipts read so far had valued from it
    # Returns are read in the order they were received: each takes what it names, then what
    # it brought back beyond that from older sales, before a later return takes anything, so
    # a later return never changes what an earlier one took back. A stock gain takes only the
    # room an earlier receipt, since undone, had taken: the unit it stands in for.
    for e in sorted((*made, *gains), key=lambda e: e.id):
        if e.entity_id not in held:
            lot = e.metadata_[VALUED_FROM_KEY]
            reopened[lot] = sum_quantities((reopened.get(lot, 0), (e.data or {}).get("quantity")))
            continue
        gain = VALUED_FROM_KEY not in e.metadata_
        units, lot = held[e.entity_id], valued_lot(e)
        got = Decimal(0)
        if not gain:
            got = max(min(units, sent[lot] - units_back.get(lot, Decimal(0))), Decimal(0))
            take(e, lot, got)
        units_left = units - got
        if units_left <= 0:
            continue
        for other in spill(e):
            units = min(units_left, sent[other] - units_back.get(other, Decimal(0)))
            if gain:
                units = min(units, reopened.get(other, Decimal(0)))
                reopened[other] = reopened.get(other, Decimal(0)) - max(units, Decimal(0))
            if units > 0:
                take(e, other, units)
                units_left -= units
        if not gain:
            count(note_sku(e), units_left, Decimal(0))
    booked: dict[str, list[Decimal]] = {}  # lot -> what each receipt booked against it
    took_back = await receipts_booked(session, cid, [e.entity_id for e in live], currency)
    scope = {lot: await sold_lot_key(session, cid, lot, pool[lot]) for lot in {lot for ps in parts.values() for lot, _ in ps}}

    def book(e: LedgerEntry, left: Decimal, mine: list[tuple[str, Decimal]]) -> None:
        """``left``, booked by return ``e``, over ``mine`` (lot, share) in order, each up to its
        share; what is left beyond them stays on the lot ``e`` names. Money
        stays in the account or consignor scope it was booked in: ``mine`` holds only lots of
        the scope of the lot ``e`` was valued from, never another scope's."""
        for lot, share in mine:
            given = min(left, share)
            booked.setdefault(lot, []).append(given)
            left = money_net(left, given)
        booked.setdefault(e.metadata_[VALUED_FROM_KEY], []).append(left)

    for e in live:  # each receipt's booked value over the lots it took back, each up to its share
        named = e.metadata_[VALUED_FROM_KEY]
        mine = [(lot, share) for lot, share in parts[e.id] if scope[lot] == scope[named]]
        count(note_sku(e), Decimal(0), money_net(took_back[e.entity_id], money_total(share for _lot, share in mine)))
        book(e, took_back[e.entity_id], mine)
    # An undo posts back what its receipts booked, as the release that recorded it chose, so a
    # wholly undone receipt can leave cost of sales reversed (or restored) on the books. That
    # residue, per note and scope (every standing return entry of the note less what its live
    # receipts booked), goes over the lots its undone receipts named and could spill to, in the
    # order a live receipt's value does, each up to what its sale has left to relieve; units
    # never: an undone receipt holds none. All of it is booked by the note, so all of it counts
    # in the note's excess, whose live receipts already count the shares their units carry.
    gone = [e for e in made if e.entity_id not in held and e.metadata_.get("source_return_cn")]
    survivors = await merge_survivors(session, cid) if gone else {}
    kept = {e.entity_id for e in live}
    for note in sorted({e.metadata_["source_return_cn"] for e in gone}):
        residue = await auto_je.return_receipt_booked(session, cid, note)
        for r in (await session.execute(select(LedgerEntry).where(
                LedgerEntry.company_id == cid, LedgerEntry.event_type == "doc.return_received",
                LedgerEntry.entity_id == note).order_by(LedgerEntry.id))).scalars().all():
            if any(isinstance(x, dict) and x.get("item_id") in kept for x in (r.data or {}).get("items") or []):
                for k, v in (await auto_je.return_receipt_booked(session, cid, note, r.idempotency_key)).items():
                    residue[k] = money_net(residue.get(k, Decimal(0)), v)
        mine = [e for e in gone if e.metadata_["source_return_cn"] == note]
        lots = list(dict.fromkeys(lot for e in mine for lot in (e.metadata_[VALUED_FROM_KEY], *spill(e))))
        for lot in lots:
            if lot not in scope:
                scope[lot] = await sold_lot_key(session, cid, lot, pool[lot])
        for k, left in sorted(residue.items(), key=lambda kv: str(kv[0])):
            ours = [e for e in mine if k is None or surviving_key(scope[e.metadata_[VALUED_FROM_KEY]], survivors) == k]
            if left and ours:
                count(note_sku(ours[0]), Decimal(0), left)
                book(ours[0], left, [
                    (lot, max(money_net(relieved[lot], money_total(booked.get(lot, ()))), Decimal(0)))
                    for lot in lots if k is None or surviving_key(scope[lot], survivors) == k])
    return ({lot: (units_back.get(lot, Decimal(0)), money_total(booked.get(lot, ())))
             for lot in units_back.keys() | booked.keys() if lot in lot_ids},
            {k: ReturnExcess(k[1], u, v) for k, (u, v) in over.items()})


async def receipts_booked(session: AsyncSession, cid, lot_ids: list[str], currency: str) -> dict[str, Decimal]:
    """Per lot of ``lot_ids`` a return valued from a sale, what the books took back for it: the
    cost of goods sold its receipt's standing entry reversed on the account or consignor
    payable the lot went back to (auto_je.return_receipt_booked), over the lots that receipt
    put back there by what each recorded (money.booked_shares within that one scope); 0 for a
    lot no standing receipt took back. An older release posted a receipt's lots summed before
    rounding, so a lot's own value rounded is not what was booked for it; the reading hands out
    exactly what was, and never moves money between accounts or consignors. A receipt whose
    entry keeps only its total is read over all its lots."""
    from sqlalchemy import select

    from celerp.models.ledger import LedgerEntry
    from celerp.services import auto_je
    from celerp.services.account_roles import merge_survivors, sold_lot_key, surviving_key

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
    created = {e.entity_id: e.data or {} for e in (await session.execute(select(LedgerEntry).where(
        LedgerEntry.company_id == cid, LedgerEntry.event_type == "item.created",
        LedgerEntry.entity_id.in_(list(receipt_of)), LedgerEntry.metadata_[VALUED_FROM_KEY].as_string().isnot(None),
    ))).scalars().all()}
    survivors = await merge_survivors(session, cid)
    scope = {lot: surviving_key(await sold_lot_key(session, cid, lot, data), survivors) for lot, data in created.items()}
    out: dict[str, Decimal] = {lot: Decimal(0) for lot in lot_ids}
    for receipt in sorted({receipt_of[e.entity_id] for e in made if e.entity_id in receipt_of}):
        lots = sorted(lot for lot, of in receipt_of.items() if of == receipt and lot in created)
        by_scope = await auto_je.return_receipt_booked(session, cid, *receipt)
        whole = None in by_scope
        parts = [Booked(None, auto_je.lot_cost_of_sale(created[lot]), scope=None if whole else scope[lot])
                 for lot in lots]
        take = {k: v for k, v in by_scope.items() if any(p.scope == k and p.whole for p in parts)}
        if take:
            out.update(zip(lots, booked_shares(parts, take, currency)))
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
            LedgerEntry.event_type.in_(SHIPMENT_EVENTS),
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
