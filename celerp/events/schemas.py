# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from celerp.schemas.numbers import FiniteFloat, LineFigure, PositiveFloat

# The SKU/barcode write-time predicates live in celerp.inventory_codes so the event
# boundary, the interactive routes, the allocation service, and the scanner share one
# source of truth. reject_comma_sku is re-exported here because
# celerp_inventory.routes imports it from this module.
from celerp.inventory_codes import (  # noqa: F401 - re-exported for celerp_inventory
    reject_comma_sku,
    validate_barcode,
    validate_gtin,
    validate_rfid_epc,
    validate_sku,
)


# -----------------
# Items
# -----------------


def _normalize_item_codes(data: dict) -> None:
    """Validate and canonicalize an item event's identity codes IN PLACE.

    SKU: no comma (Celerp's OR operator in the SKU/search syntax) and a bounded length.
    Barcode: digits only and a bounded length. GTIN: digits only, standard length; the
    validated value replaces the input so the stored form is canonical. rfid_epc trims
    and upper-cases so the stored value equals what the availability check and the
    partial unique index compare against - a case-variant EPC then collides. This is the
    single normalization used both by the schema validator (on the validated copy) and by
    the event boundary (on the persisted dict), so storage, lookup, and uniqueness agree.
    """
    validate_sku(data.get("sku"))
    validate_barcode(data.get("barcode"))
    if "gtin" in data:
        data["gtin"] = validate_gtin(data.get("gtin"))
    if "rfid_epc" in data:
        data["rfid_epc"] = validate_rfid_epc(data.get("rfid_epc"))


class _SkuGuard(BaseModel):
    """Mixin: enforce the SKU and barcode invariants on any item event that sets them.

    The canonical write-time predicates live in _normalize_item_codes; interactive routes
    wrap them to surface a friendly 422, every other emitter hits them here at the event
    boundary (imports, connector upserts, document receiving). Replay never runs these
    schemas (the reducer does), so enforcing here can never brick a historical projection.
    """

    @classmethod
    def normalize_for_storage(cls, data: dict) -> None:
        """Canonicalize identity codes on the dict that will be persisted (in place).

        The schema validator runs against a Pydantic-made copy, so its normalization
        never reaches the raw event data the engine stores. The engine calls this on the
        persisted dict itself so the stored value is the canonical one.
        """
        if isinstance(data, dict):
            _normalize_item_codes(data)

    @model_validator(mode="before")
    @classmethod
    def _guard_item_codes(cls, data: Any) -> Any:
        if isinstance(data, dict):
            _normalize_item_codes(data)
        return data


class ItemCreated(_SkuGuard):
    sku: str
    name: str
    quantity: FiniteFloat = 0
    category: str | None = None
    location_id: str | None = None
    sell_by: str | None = None
    allow_splitting: bool = True
    weight: FiniteFloat | None = None
    weight_unit: str | None = None
    inventory_type: str = "stocked"
    attributes: dict[str, Any] = Field(default_factory=dict)
    model_config = {"extra": "allow"}


class ItemSnapshot(_SkuGuard):
    """Snapshot of full item state - used for imports. sku/name optional (absent in some sources)."""

    sku: str | None = None
    name: str | None = None
    quantity: FiniteFloat = 0
    category: str | None = None
    location_id: str | None = None
    sell_by: str | None = None
    allow_splitting: bool = True
    weight: FiniteFloat | None = None
    weight_unit: str | None = None
    attributes: dict[str, Any] = Field(default_factory=dict)
    entity_id: str | None = None
    status: str | None = None
    reserved_quantity: FiniteFloat | None = None
    created_at: str | None = None   # ISO date or datetime from source system
    updated_at: str | None = None   # ISO datetime from source system

    model_config = {"extra": "allow"}  # CIF adapters may pass source-specific fields


def _normalize_updated_codes(fields_changed: dict) -> None:
    """Validate and canonicalize the new identity-code values of an item.updated in place."""
    if "sku" in fields_changed:
        validate_sku((fields_changed.get("sku") or {}).get("new"))
    if "barcode" in fields_changed:
        validate_barcode((fields_changed.get("barcode") or {}).get("new"))
    if "gtin" in fields_changed:
        change = fields_changed["gtin"] or {}
        change["new"] = validate_gtin(change.get("new"))
        fields_changed["gtin"] = change
    if "rfid_epc" in fields_changed:
        change = fields_changed["rfid_epc"] or {}
        # Canonicalize the new value so the stored/looked-up form matches.
        change["new"] = validate_rfid_epc(change.get("new"))
        fields_changed["rfid_epc"] = change


class ItemUpdated(BaseModel):
    fields_changed: dict[str, dict[str, Any]]
    # Set by an edit that archives stock the company keeps (lot_origin.in_stock).
    inventory_on_books: bool | None = None
    # Set by a goods-cost change that leaves the lot's goods cost unknown (a clear that keeps
    # landed cost, a part of a lot whose goods cost is unknown).
    goods_cost_unknown: bool | None = None

    @classmethod
    def normalize_for_storage(cls, data: dict) -> None:
        """Canonicalize the persisted item.updated data's new identity values (in place)."""
        if isinstance(data, dict) and isinstance(data.get("fields_changed"), dict):
            _normalize_updated_codes(data["fields_changed"])

    @model_validator(mode="after")
    def _guard_item_codes(self) -> "ItemUpdated":
        _normalize_updated_codes(self.fields_changed)
        return self


class ItemPricingSet(BaseModel):
    price_type: str
    # A price typed (bounded where it comes in) or copied from stored history: a split, carved
    # or cut lot takes its parent's prices, a kept cost its parent's cost (numbers.LineFigure).
    new_price: LineFigure
    # The value this change replaced, in the unit of new_price; None when the item had none.
    # Absent on changes recorded before it was kept.
    old_price: LineFigure | None = None
    # As ItemUpdated.goods_cost_unknown, for a goods-cost price_type.
    goods_cost_unknown: bool | None = None


class ItemStatusSet(BaseModel):
    new_status: str
    # Set by revert-to-draft only.
    reason: str | None = None
    # When a move between draft and stock happened: the business day its entry carries.
    ts: str | None = None
    # Set by Archive: the lot keeps its stock on the books (lot_origin.in_stock).
    inventory_on_books: bool | None = None


class ItemTransferred(BaseModel):
    to_location_id: str
    # Source location + resolved names for "from -> to" history (optional: pre-existing
    # events and imports may lack them, and the renderer degrades gracefully).
    from_location_id: str | None = None
    from_location_name: str | None = None
    to_location_name: str | None = None


class ItemQuantityAdjusted(BaseModel):
    new_qty: LineFigure
    # Optional provenance for audit-driven adjustments (Q6): why and from which audit list, plus the
    # pre-adjustment quantity so the audit's "Adjust stock" action can be undone.
    reason: str | None = None
    source_list_id: str | None = None
    prior_qty: LineFigure | None = None
    # The value the audit booked for the change, in the books' currency: what the lot recorded
    # before less what it records after (lot_origin.value_moved), negative for stock counted up.
    value: FiniteFloat | None = None
    # Set only when returning consigned goods to a supplier: None once nothing is left on
    # hand, "in" while a partial balance remains. Omitted by ordinary stock adjustments,
    # which must leave the item's consignment status untouched.
    consignment_flag: str | None = None
    # The lot's goods cost after the adjustment, set only when the adjustment moves cost:
    # a return to a supplier rescales it to the quantity still on hand, and a migrated
    # stock position carries the source's value. Omitted by ordinary stock adjustments,
    # which leave the lot's cost alone.
    cost_base: LineFigure | None = None
    # The lot's landed cost pools ("<source_bill_id>::<kind>" -> amount) after the adjustment,
    # set only when part of the lot leaves as a lot of its own (a split, a return to the
    # supplier) and keeps what carve_cost left it. Omitted, the pools stay put beside an
    # explicit cost_base and otherwise follow the quantity.
    landed_costs: dict[str, LineFigure] | None = None
    # Set only when stock consumed earlier is given back (materials returned from production):
    # the quantity no longer counts as used.
    quantity_returned: FiniteFloat | None = None
    # Goods added to a lot on hand: true when the lot held goods of unknown cost, false when it
    # held none and the received cost is now its whole goods cost. Omitted, it stays as it is.
    goods_cost_unknown: bool | None = None


class ItemLandedCostAllocated(BaseModel):
    # The absolute landed amount one (source bill, kind) puts on a lot, in the books' currency;
    # overwrite-safe so re-running the allocation self-corrects. amount=0 removes it.
    source_bill_id: str
    kind: str                       # freight | insurance | duty | import_vat
    amount: FiniteFloat


class ItemFulfilled(BaseModel):
    source_doc_id: str
    quantity_fulfilled: LineFigure
    fulfilled_by: str


class ItemFulfillmentReversed(BaseModel):
    source_doc_id: str
    quantity_restored: LineFigure
    reversed_by: str
    reason: str


class ItemExpired(BaseModel):
    reason: str | None = None
    # Set by Expire: the lot keeps its stock on the books (lot_origin.in_stock).
    inventory_on_books: bool | None = None


class ItemWrittenOff(BaseModel):
    # A unit of stock leaving the company for a non-sale reason (spoilage, samples,
    # drawings). reason/account live single-sourced on the write-off list; the item row
    # only records that it is off the books and points back to that list via source_list_id.
    account: str
    qty: FiniteFloat
    unit_cost: LineFigure
    cost_total: FiniteFloat
    reason: str | None = None
    source_list_id: str | None = None
    doc_number: str | None = None
    # Set when the lot was written off from Expired (celerp_inventory WRITE_OFF_FROM); undo
    # puts it back to Expired. Unset means it left from Available.
    prior_status: Literal["expired"] | None = None


class ItemReturnedToSupplier(BaseModel):
    # Goods sent back to the supplier they came from leave stock. The lot that goes back is
    # the whole lot, or the part carved off for it; source_doc_id is the receiving document.
    source_doc_id: str
    qty: FiniteFloat
    reason: str | None = None
    # Present on consigned goods only: they stop being held on consignment.
    consignment_flag: str | None = None


class ItemSupplierReturnUndone(BaseModel):
    # The supplier credit note a return raised was voided: the goods that went back are in
    # stock again, in the status they had before the return.
    source_doc_id: str
    restored_status: str


class ItemSplit(BaseModel):
    # Aggregate marker on the MOTHER. The projection consumes child_ids/child_skus;
    # children_detail drives the per-child history rows (one row per child).
    child_ids: list[str]
    child_skus: list[str] = Field(default_factory=list)
    quantities: list[FiniteFloat]
    parent_sku: str | None = None
    # One entry per child: {child_id, child_sku, origin_event_id, qty_before, qty_after,
    # pieces_before, pieces_after, weight_before, weight_after}. Sequential mother deltas.
    children_detail: list[dict[str, Any]] = Field(default_factory=list)
    # Weight expected to remain minus weight measured, recorded only when a real
    # measurement exists (full weighed break-up, or an operator re-weigh). None when
    # the remainder is only derived, so no false anomaly is asserted. Worked out from the weight
    # the lot holds, so it is kept as stored (LineFigure).
    delta: LineFigure | None = None
    reason: str | None = None


class ItemSplitFrom(BaseModel):
    """Origin marker on the CHILD created by a split. The child's "first entry"."""
    parent_id: str
    parent_sku: str
    qty: FiniteFloat
    pieces: FiniteFloat | None = None
    weight: FiniteFloat | None = None


class ItemTransform(BaseModel):
    child_id: str
    child_sku: str
    child_category: str
    parent_cost_total: LineFigure
    child_cost_total: LineFigure
    parent_sku: str | None = None
    child_origin_event_id: int | None = None
    qty_before: LineFigure | None = None
    qty_after: FiniteFloat | None = None
    pieces_before: LineFigure | None = None
    pieces_after: FiniteFloat | None = None
    weight_before: LineFigure | None = None
    weight_after: FiniteFloat | None = None
    # Processing/trim loss: mother weight in minus child weight out, recorded only
    # when both weights exist. None otherwise (no fabricated loss). Worked out from the
    # weight the mother holds, so it is kept as stored (LineFigure).
    delta: LineFigure | None = None


class ItemTransformedFrom(BaseModel):
    """Origin marker on the CHILD created by a transform. The child's "first entry"."""
    parent_id: str
    parent_sku: str
    qty: FiniteFloat
    category: str
    pieces: FiniteFloat | None = None
    weight: FiniteFloat | None = None


class ItemMerged(BaseModel):
    """Marker event on the NEW item created by a merge. Real state comes from item.created."""
    source_entity_ids: list[str]


class ItemPatched(_SkuGuard):
    """CSV upsert patch: accepts any item data fields."""
    model_config = {"extra": "allow"}


class ItemSourceDeactivated(BaseModel):
    merged_into: str
    # What the source was before the merge, restored if the merge is undone.
    original_status: str | None = None
    original_status_doc_id: str | None = None
    original_status_doc_number: str | None = None


class ItemMergeUndone(BaseModel):
    """On a merge result whose merge was undone: its sources hold the stock again."""
    source_entity_ids: list[str]


class ItemUnmerged(BaseModel):
    """On a merge source when its merge is undone."""
    merged_into: str
    restored_status: str
    source_doc_id: str | None = None
    doc_number: str | None = None


class ItemConsumed(BaseModel):
    quantity_consumed: FiniteFloat
    # The landed pools the lot keeps, each to the cent; absent, they follow the units.
    landed_costs: dict[str, FiniteFloat] | None = None


class ItemProduced(BaseModel):
    quantity_produced: FiniteFloat


class ItemCostAdjusted(BaseModel):
    # Restate a lot's goods cost after the fact. Manufacturing re-costs a produced lot to the run's
    # actual input cost once completion knows the true received quantity. cost_total is the new
    # absolute cost_base; landed contributions rescale from it.
    cost_total: FiniteFloat
    manufacturing_order_id: str | None = None   # the run that re-costed the lot (audit trail)
    # Whether the restated goods cost is known: set or cleared when named, kept when omitted.
    goods_cost_unknown: bool | None = None


class ItemInventoryAccountRecorded(BaseModel):
    # A lot from before lots recorded their inventory account: the account the upgrade
    # placed it on. Only a lot with no account can take one.
    inventory_account_code: str


class ItemInventoryAccountMoved(BaseModel):
    # Older stock placed automatically, moved to another inventory account (or back, when
    # the move is undone). Applied only while the lot is still on ``from_account``.
    inventory_account_code: str
    from_account: str


class ItemConsignorPayableRecorded(BaseModel):
    # A consigned lot's first sale: the account what the company owes its consignor for
    # the goods is recognized on, and the consignor it is owed to. Only a lot with none
    # recorded can take one.
    consignor_payable_code: str
    consignor_id: str


class ItemConsignmentBought(BaseModel):
    # Consigned goods bought on a vendor bill: the lot becomes the company's own, valued at
    # the bill's cost on the inventory account the bill debited, for the units it held then.
    cost_total: FiniteFloat
    quantity: FiniteFloat
    inventory_account_code: str
    consignment_doc_id: str
    bill_doc_id: str


class ItemInventoryOnBooksRecorded(BaseModel):
    # A lot an older release archived or expired at the user's request that the books
    # show still holds the company's stock, recognized once on upgrade
    # (lot_origin.normalize_legacy_inventory_origins).
    pass


# --- Manufacturing recipe (materials + labor + overhead) attached to an item ---
# The recipe is the single source of truth for how a manufactured item is built.
# Interpretation (cost roll-up, expansion) lives in celerp-manufacturing; the schema
# is shared here and the projection stores it verbatim (full-replace).

class ComponentSpec(BaseModel):
    item_id: str                       # entity_id of the input inventory item
    sku: str | None = None             # denormalized for display; resolved server-side
    quantity: PositiveFloat            # qty of this component per recipe batch (output_qty)
    unit: str | None = None


class CoProductSpec(BaseModel):
    """Something else a batch yields beside the product, such as the press cake left after
    pressing oil. ``cost_share`` is the percentage of the batch's value it carries; the
    product carries the rest. The same line is used by a recipe and by a run's creation."""
    model_config = ConfigDict(extra="forbid")

    item_id: str                       # entity_id of the extra inventory item
    sku: str | None = None             # denormalized for display; resolved server-side
    unit: str | None = None            # the item's own sell unit; resolved server-side
    quantity: PositiveFloat            # qty yielded per recipe batch (output_qty), or per run
    cost_share: FiniteFloat = 0        # percent of the batch value, 0 <= share < 100
    unit_cost: FiniteFloat | None = None     # derived by the cost roll-up, never trusted from the client


class LaborLine(BaseModel):
    operation: str
    kind: str = "hourly"               # "hourly" (hours × rate) | "fixed" (flat amount)
    hours: FiniteFloat = 0
    rate: FiniteFloat = 0              # per-line rate (no company default)
    amount: FiniteFloat = 0            # flat cost, used when kind == "fixed"
    source: str = "manual"             # "manual" | "auto:<rule>" (future auto-labor module)


class OverheadLine(BaseModel):
    description: str
    amount: FiniteFloat = 0


class RecipeSpec(BaseModel):
    output_qty: PositiveFloat = 1      # units one batch of this recipe yields
    components: list[ComponentSpec] = Field(default_factory=list)
    labor: list[LaborLine] = Field(default_factory=list)
    overhead: list[OverheadLine] = Field(default_factory=list)
    also_produces: list[CoProductSpec] = Field(default_factory=list)
    # Derived, written server-side by the cost roll-up — never trusted from the client:
    unit_cost: FiniteFloat | None = None
    materials_cost: FiniteFloat | None = None
    labor_cost: FiniteFloat | None = None
    overhead_cost: FiniteFloat | None = None


class ItemRecipeSet(BaseModel):
    recipe: RecipeSpec


# --- Production workflow (ordered build steps) attached to an item ---
# Independent of the costing recipe: this is the shop-floor instruction sequence,
# stored verbatim by the inventory projection (full-replace) and rendered on the
# Manufacturing tab + printable worksheet. Time is canonical in MINUTES; time_unit
# is a cosmetic display hint only, so all logic reads a single field.

_WORKFLOW_TIME_UNITS = ("min", "hr", "day")
_WORKFLOW_UNIT_MINUTES = {"min": 1.0, "hr": 60.0, "day": 1440.0}


def workflow_step_minutes(time_value, time_unit: str) -> float:
    """Canonical elapsed minutes for a workflow step — the single conversion point.

    time_value is the number as the user typed it, in time_unit; the result is the
    one value every calculation (active-time totals, scheduling) reads.
    """
    try:
        value = float(time_value or 0)
    except (TypeError, ValueError):
        value = 0.0
    return value * _WORKFLOW_UNIT_MINUTES.get(time_unit, 1.0)


class WorkflowStep(BaseModel):
    id: str = ""                       # stable uuid; the server assigns one if blank
    station: str = ""                  # work center / location (links to a WorkCenter name)
    instructions: str = ""             # free-text detail for the worker (multi-line)
    time_value: FiniteFloat = 0              # elapsed time as typed, in time_unit
    time_unit: str = "min"             # min | hr | day
    ref_file_id: str | None = None     # optional reference image/doc (an item file id)
    # Derived, written server-side from (time_value, time_unit) — never trusted from the client.
    # CANONICAL: every calculation reads time_minutes, never the typed value/unit.
    time_minutes: FiniteFloat | None = None


class WorkflowSpec(BaseModel):
    steps: list[WorkflowStep] = Field(default_factory=list)


class ItemWorkflowSet(BaseModel):
    workflow: WorkflowSpec


class ItemReserved(BaseModel):
    quantity: FiniteFloat
    reserved_for: str | None = None  # source doc entity_id


class ItemUnreserved(BaseModel):
    quantity: FiniteFloat
    released_from: str | None = None  # source doc entity_id


# -----------------
# CRM
# -----------------


class CrmContactCreated(BaseModel):
    name: str
    email: str | None = None
    phone: str | None = None
    attributes: dict[str, Any] = Field(default_factory=dict)

    model_config = {"extra": "allow"}  # CIF adapters may pass address and other fields


class CrmContactUpdated(BaseModel):
    fields_changed: dict[str, dict[str, Any]]


class CrmContactMerged(BaseModel):
    source_contact_ids: list[str]
    merged_people: list[dict] = Field(default_factory=list)
    merged_addresses: list[dict] = Field(default_factory=list)
    merged_tags: list[str] = Field(default_factory=list)


class CrmContactTagged(BaseModel):
    tags: list[str]


class CrmDealCreated(BaseModel):
    name: str
    stage: str | None = None
    value: FiniteFloat | None = None
    contact_id: str | None = None
    attributes: dict[str, Any] = Field(default_factory=dict)


class CrmDealStageChanged(BaseModel):
    new_stage: str


class CrmDealWon(BaseModel):
    notes: str | None = None


class CrmDealLost(BaseModel):
    reason: str | None = None


class CrmDealUpdated(BaseModel):
    fields_changed: dict[str, Any] = Field(default_factory=dict)


class CrmDealDeleted(BaseModel):
    model_config = {"extra": "allow"}


class CrmDealReopened(BaseModel):
    model_config = {"extra": "allow"}


class CrmContactNoteAdded(BaseModel):
    contact_id: str
    note_id: str
    note: str
    author_id: str | None = None
    author_name: str | None = None
    created_at: str | None = None


class CrmContactNoteUpdated(BaseModel):
    contact_id: str
    note_id: str
    note: str
    updated_at: str | None = None


class CrmContactNoteRemoved(BaseModel):
    contact_id: str
    note_id: str


class CrmContactPersonAdded(BaseModel):
    person_id: str
    name: str
    role: str | None = None
    email: str | None = None
    phone: str | None = None
    is_primary: bool = False


class CrmContactPersonUpdated(BaseModel):
    person_id: str
    name: str | None = None
    role: str | None = None
    email: str | None = None
    phone: str | None = None
    is_primary: bool | None = None


class CrmContactPersonRemoved(BaseModel):
    person_id: str


class CrmContactAddressAdded(BaseModel):
    address_id: str
    address_type: str = "billing"
    line1: str | None = None
    line2: str | None = None
    city: str | None = None
    state: str | None = None
    postal_code: str | None = None
    country: str | None = None
    is_default: bool = False


class CrmContactAddressUpdated(BaseModel):
    address_id: str
    address_type: str | None = None
    line1: str | None = None
    line2: str | None = None
    city: str | None = None
    state: str | None = None
    postal_code: str | None = None
    country: str | None = None
    is_default: bool | None = None


class CrmContactAddressRemoved(BaseModel):
    address_id: str


class CrmContactCollectionBinding(BaseModel):
    """The contact's card on file for automatic collection, as Celerp Connect last reported it."""
    state: str
    card_brand: str | None = None
    card_last4: str | None = None
    receipt_sent: bool


class CrmContactStatementSent(BaseModel):
    """A donor statement emailed to the contact: its period, wording version, total and address."""
    date_from: str
    date_to: str
    version: int
    total: LineFigure  # the period's gifts as the books hold them
    email: str


# -----------------
# Documents
# -----------------


class DocCreated(BaseModel):
    title: str | None = None
    doc_type: str | None = None
    payload: dict[str, Any] = Field(default_factory=dict)

    model_config = {"extra": "allow"}  # CIF adapters pass invoice fields directly


class DocUpdated(BaseModel):
    fields_changed: dict[str, dict[str, Any]]


class DocRenumbered(BaseModel):
    fields_changed: dict[str, dict[str, Any]]


class DocPatched(BaseModel):
    """CSV upsert patch: accepts any doc data fields."""
    model_config = {"extra": "allow"}


class DocPushed(BaseModel):
    """Outbound write-back: a Celerp doc was pushed OUT to an external platform, which
    returned `external_id`. Stamping it (as {platform}_{entity}_id) means the doc drops
    off list_unsynced_* and is never created on the platform twice."""
    platform: str
    external_id: str
    entity: str = "invoice"
    model_config = {"extra": "allow"}


class DocLinked(BaseModel):
    entity_id: str
    entity_type: str


class DocFinalized(BaseModel):
    notes: str | None = None


class DocStatutory(BaseModel):
    """A governed document's statutory record (doc.statutory): its legal facts as the tax
    authority's answer leaves them (none clears them), the number a rejection voids and the
    authority's message; ``issue`` is what the posting writes once the authority accepts."""
    legal_facts: dict | None = None
    issue: dict | None = None
    void_number: str | None = None
    message: str | None = None


class DocVoided(BaseModel):
    reason: str | None = None
    pre_void_status: str | None = None
    pre_void_fulfillment: str | None = None
    # The statutory operation a governed document's void went through (tax authority).
    statutory_operation_id: str | None = None
    # The day the reversal of a document of a locked period posts on (posting_dates.correction_day).
    reversed_on: str | None = None


class FundChanged(BaseModel):
    """Change fund on a posted outside record (doc.fund_changed, acc.journal_entry.fund_changed):
    why, the choices before and after, who held the reallocation authority when the change
    needed it, and the answer a repeat of the request gets."""
    model_config = {"populate_by_name": True}

    reason: str
    from_: dict = Field(alias="from")
    to: dict
    authorized_by: str | None = None
    result: dict


class DocRevertedToDraft(BaseModel):
    reverted_by: str
    previous_status: str
    reason: str | None = None
    doc_type: str | None = None  # for PO->bill revert: restored doc_type
    ref_id: str | None = None    # for PO->bill revert: restored ref_id
    # The document's own date: the revert restates that period, so the period
    # lock evaluates it even when no posted finalize JE exists to void.
    ts: str | None = None


class DocUnvoided(BaseModel):
    unvoided_by: str
    restored_status: str


class DocClosed(BaseModel):
    reason: str | None = None
    pre_close_status: str | None = None


class DocReopened(BaseModel):
    restored_status: str


class DocSent(BaseModel):
    sent_via: str | None = None
    sent_to: str | None = None


class DocCollection(BaseModel):
    """The invoice's automatic card collection as it stands after the change (celerp.services.collection)."""
    model_config = ConfigDict(extra="forbid")
    state: str
    asked: bool | None = None
    attempt_number: int | None = None
    request_key: str | None = None
    request: dict | None = None  # the attempt request as first sent; every retry sends it again
    amount_minor: int | None = None
    currency: str | None = None
    failure_code: str | None = None
    retry_eligible_at: str | None = None
    action_url: str | None = None
    definitive: bool | None = None
    cancel: str | None = None
    reason: str | None = None
    replace: bool | None = None  # cancelled for a smaller balance: the next attempt asks what is owed then
    kept: str | None = None  # the succeeded charge's payment, kept among the unmatched payments
    charged: bool | None = None  # a charge was recorded on the invoice while the attempt was with Cloud
    waits: str | None = None  # another invoice of the agreement whose unresolved charge holds this attempt


class PaymentBooks(BaseModel):
    """The books a payment posted on, which every refund and void of it reverses."""
    bank_account: str
    base_currency: str
    doc_rate: FiniteFloat
    settlement_rate: FiniteFloat


class DocPaymentReceived(BaseModel):
    amount: FiniteFloat
    currency: str | None = None
    method: str | None = None
    reference: str | None = None
    remaining_balance: FiniteFloat | None = None
    payment_date: str
    bank_account: str | None = None
    conversion_rate: FiniteFloat | None = None  # pass-through for premium multicurrency module
    source_doc_id: str | None = None
    target_doc_id: str | None = None
    # The recorder allocates the payment's identity index (skipping any value
    # a journal entry was minted with); paired_index links the two halves of a
    # credit-note application.
    index: int | None = None
    paired_index: int | None = None
    books: PaymentBooks | None = None
    # Tax the payer kept back and pays to the authority: each entry's code, amount, rate,
    # base, report tags and certificate file. ``amount`` is the gross it settles.
    withheld: list[dict] | None = None


class PaymentBatchRecorded(BaseModel):
    doc_ids: list[str]
    amount: FiniteFloat
    currency: str
    payment_date: str
    allocations: list[dict]
    skipped: list[dict]
    total_allocated: FiniteFloat
    remaining: FiniteFloat


class LineActionRecorded(BaseModel):
    owner_id: str
    action: str
    line_ids: list[str]


class DocPaymentRefunded(BaseModel):
    amount: FiniteFloat
    reason: str | None = None
    method: str | None = None
    payment_index: int | None = None  # the payment the money is given back from
    refund_date: str | None = None
    refund_number: int | None = None  # which refund of the payment; names its journal entry
    refund_id: str | None = None  # the Stripe refund, for a refund Stripe reported
    allocation_seq: int | None = None  # the payment's allocation that routed a Stripe refund here


class DocPaymentRefundReversed(BaseModel):
    """A refund Stripe reported failed or was canceled after it was applied: its money
    came back to the payment."""
    payment_index: int
    refund_number: int
    amount: LineFigure
    refund_id: str | None = None
    reversal_date: str | None = None


class DocPaymentStripeReleased(BaseModel):
    """Stripe was disconnected: the payment is no longer linked to Stripe, for good, and
    is refunded or voided here like any other payment. It was received through Stripe,
    so it is never deleted."""
    payment_index: int
    reference: str
    released_at: str


class DocPaymentDisputed(BaseModel):
    """A step of a customer's card dispute on an online payment, as Stripe reported it
    (celerp.services.payments.DISPUTE_STATES). The payment itself is never changed."""
    model_config = ConfigDict(extra="forbid")
    payment_index: int
    reference: str
    dispute_id: str
    state: str
    outcome: str | None = None
    amount_minor: int
    currency: str
    occurred_at: str | None = None
    limit_minor: int | None = None  # the amount, in Stripe's units, the step was checked against
    posted: list[str] = []  # the DISPUTE_STEPS postings this step made


class DocPaymentDisputeMoved(BaseModel):
    """A card dispute went with the share of a split payment Stripe moved
    (celerp.services.payments._move_dispute): *dispute* is the dispute as recorded, set on
    the payment entry taking it with the invoice or the unmatched payment it came from
    (*document*), and None on the entry it leaves. No payment or balance changes, and its postings stay where they were made."""
    model_config = ConfigDict(extra="forbid")
    payment_index: int
    reference: str
    dispute_id: str
    dispute: dict | None = None
    document: str | None = None


class DocPaymentVoided(BaseModel):
    payment_index: int
    void_reason: str | None = None
    refund_date: str | None = None  # ISO date for the reversal JE; defaults to today if absent
    amount: LineFigure | None = None     # what was left of the payment (a held figure), for the history detail
    method: str | None = None


class DocPaymentDeleted(BaseModel):
    payment_index: int
    delete_reason: str | None = None
    amount: LineFigure | None = None     # the payment's stored amount, for the history detail
    method: str | None = None
    # True on events written since deletion started tombstoning the payment in
    # place; absent on the compaction-era events, whose replay must keep
    # compacting because later events reference the compacted indices.
    tombstone: bool = False
    # The payment's own date: the period lock evaluates the deletion against
    # the payment's period even when there is no posted JE to void.
    ts: str | None = None


class DocConverted(BaseModel):
    target_doc_id: str
    target_doc_type: str
    pre_convert_status: str | None = None


class MemoTakeLine(BaseModel):
    invoice_line_id: str
    memo_line_id: str
    lot_ids: list[str]
    quantity: FiniteFloat
    memo_amount: FiniteFloat
    memo_line_amount: FiniteFloat


class MemoTake(BaseModel):
    draw_id: str
    invoice_id: str
    doc_number: str | None = None
    lines: list[MemoTakeLine]
    shipping: FiniteFloat = 0
    discount: FiniteFloat = 0
    tax: FiniteFloat = 0


class DocLinesInvoiced(BaseModel):
    """A memo's goods drawn onto an invoice: what the draw took, recorded on the memo."""
    take: MemoTake


class ReturnedLine(BaseModel):
    invoice_line_id: str
    draw_id: str


class DocLinesReturned(BaseModel):
    """Drawn goods back on a memo: the invoice lines returned, and the draws that stop counting."""
    invoice_id: str
    lines: list[ReturnedLine] = Field(default_factory=list)
    release: list[str] = Field(default_factory=list)


class DocConvertedToBill(BaseModel):
    ref_id: str | None = None
    source_po_ref: str | None = None
    doc_type: str | None = None


class DocReceived(BaseModel):
    received_items: list[dict[str, Any]] = Field(default_factory=list)
    location_id: str
    received_by: str | None = None
    notes: str | None = None


class DocSharedImport(BaseModel):
    """Inbound document received via p2p share link or .celerp bundle upload."""
    source_share_token: str | None = None
    source_origin: str | None = None

    model_config = {"extra": "allow"}  # carries the allowlisted shared-document fields


class ReceivedDocImported(BaseModel):
    """A document another business shared, held apart from our own documents.

    Carries the sender identity, the revision digest and the sanitized document.
    The same event type records a first import and a later sender revision."""
    source_installation: str
    source_company: str = ""
    source_document: str
    source_revision: str | None = None
    source_link: str | None = None
    digest: str
    received_at: str
    document: dict[str, Any]


class ReceivedDocBooked(BaseModel):
    """The recipient booked a received document as a local draft."""
    target_id: str
    target_kind: Literal["doc", "list"]
    target_type: str
    revision_seq: int
    revision_digest: str
    target_version: int


class ReceivedDocDraftUpdated(BaseModel):
    """The booked draft now stands for a newer revision: the recipient applied
    it (draft_updated) or reconciled the draft with it by hand (reconciled)."""
    revision_seq: int
    revision_digest: str
    target_version: int


class DocNoteAdded(BaseModel):
    doc_id: str
    note_id: str
    note: str
    author_id: str
    author_name: str
    created_at: str


class DocNoteUpdated(BaseModel):
    doc_id: str
    note_id: str
    note: str
    updated_at: str


class DocNoteRemoved(BaseModel):
    doc_id: str
    note_id: str


class ListNoteAdded(BaseModel):
    list_id: str
    note_id: str
    note: str
    author_id: str
    author_name: str
    created_at: str


class ListNoteUpdated(BaseModel):
    list_id: str
    note_id: str
    note: str
    updated_at: str


class ListNoteRemoved(BaseModel):
    list_id: str
    note_id: str


class DocFulfilled(BaseModel):
    fulfilled_items: list[dict[str, Any]]
    fulfilled_by: str
    fulfilled_at: str = ""
    strategy: str
    total_cogs: list[FiniteFloat]  # money.stored_parts: the floats that hold the total exactly


class DocItemsReturned(BaseModel):
    """Goods sent back to a supplier off a consignment_in / bill / purchase_order."""
    items: list[dict[str, Any]]
    returned_by: str
    returned_at: str = ""
    notes: str | None = None


class DocReturnReceived(BaseModel):
    items: list[dict[str, Any]]
    received_by: str
    received_at: str = ""
    notes: str | None = None


class DocSupplierReturnUndone(BaseModel):
    """A return to the supplier undone by voiding the supplier credit note it raised: the
    document holds the goods again and owes what the return took off it."""
    return_key: str
    supplier_credit_doc_id: str
    payable_credit: LineFigure = 0.0
    supplier_credit: LineFigure = 0.0


class DocReturnUndone(BaseModel):
    undone_by: str
    undone_at: str = ""
    item_ids: list[str] = []
    notes: str | None = None


class DocReceiveUndone(BaseModel):
    undone_by: str
    undone_at: str = ""
    item_ids: list[str] = []



class DocPartiallyFulfilled(BaseModel):
    fulfilled_items: list[dict[str, Any]]
    unfulfilled_items: list[dict[str, Any]]
    fulfilled_by: str
    fulfilled_at: str = ""
    strategy: str


class DocFulfillmentReversed(BaseModel):
    reversed_items: list[dict[str, Any]]
    reversed_by: str
    reason: str
    # Lots that came back in part: the new in-stock parcel split off each part-returned
    # line. Named apart from reversed_items because those lines are still out, for the
    # balance the customer kept.
    partially_returned_items: list[dict[str, Any]] = []


class DocPartiallyReverted(BaseModel):
    """Some (not all) fulfilled lines reverted; the doc remains partially fulfilled. Distinct
    from doc.partially_fulfilled so the activity reads as a revert, not a fulfillment."""
    reversed_items: list[dict[str, Any]]
    reversed_by: str
    reason: str
    partially_returned_items: list[dict[str, Any]] = []


# -----------------
# Manufacturing
# -----------------


class MfgOrderCreated(BaseModel):
    product_sku: str | None = None
    quantity: FiniteFloat | None = None
    inputs: list[dict[str, Any]] = Field(default_factory=list)
    outputs: list[dict[str, Any]] = Field(default_factory=list)
    attributes: dict[str, Any] = Field(default_factory=dict)


class MfgOrderStarted(BaseModel):
    started_by: str | None = None


class MfgOrderCompleted(BaseModel):
    completed_by: str | None = None
    # Value moved out of work in progress at completion: into the finished lots, and to waste.
    transferred: str | None = None
    wasted: str | None = None


class MfgOrderCancelled(BaseModel):
    reason: str | None = None


class MfgOrderOnHold(BaseModel):
    reason: str | None = None


class MfgOrderResumed(BaseModel):
    resumed_by: str | None = None


class MfgOrderIssued(BaseModel):
    # Components issued from stock into a run (decrements the components). Partial issues allowed.
    items: list[dict[str, Any]] = Field(default_factory=list)
    issued_by: str | None = None
    # The stock value that left with the components, and the account it went to.
    value: str | None = None
    wip_account_code: str | None = None


class MfgOrderReceived(BaseModel):
    # Finished goods received from a run. quantity is received as a discrete lot under the product;
    # lot_item_id is that lot's id.
    quantity: FiniteFloat
    lot_item_id: str | None = None
    received_by: str | None = None
    # The work in progress value the received lot carries.
    value: str | None = None
    # Set only when the lot is of one of the run's extras, not its product.
    output_item_id: str | None = None
    sku: str | None = None


class MfgOrderWipOpened(BaseModel):
    # An older run's work in progress, reconstructed from its own history: in all, and each
    # component's value ({item_id, value}).
    issued: str
    components: list[dict[str, Any]] = Field(default_factory=list)
    transferred: str
    receipts: list[dict[str, Any]] = Field(default_factory=list)
    wip_account_code: str | None = None


class MfgOrderWipUnresolved(BaseModel):
    # An older run whose work in progress cannot be proved from its history.
    reason: str


class MfgOperationRecorded(BaseModel):
    # What one keyed action on many runs or demand lines was asked and answered, so the
    # same key sent again gives the same answer and changes nothing.
    action: str
    result: dict


class MfgOrderScheduled(BaseModel):
    # Scheduling fields for a run (Phase A). All optional; only provided keys are applied.
    due_date: str | None = None
    planned_start: str | None = None
    priority: str | None = None


# The standalone BOM entity was retired (recipes live on the inventory item). Its bom.* event
# schemas are gone too: nothing emits them, and historical bom.* events replay as that release
# applied them (celerp.projections.retired).

# -----------------
# Marketplace
# -----------------


class MpListingCreated(BaseModel):
    marketplace: str | None = None
    sku: str | None = None
    price: FiniteFloat | None = None
    attributes: dict[str, Any] = Field(default_factory=dict)


class MpListingUpdated(BaseModel):
    fields_changed: dict[str, dict[str, Any]]


class MpListingPublished(BaseModel):
    published_at: str | None = None


class MpListingUnpublished(BaseModel):
    reason: str | None = None


class MpOrderReceived(BaseModel):
    order_ref: str
    items: list[dict[str, Any]] = Field(default_factory=list)


class MpOrderFulfilled(BaseModel):
    fulfillment_ref: str | None = None


class MpOrderCancelled(BaseModel):
    reason: str | None = None


# -----------------
# Accounting
# -----------------


class JELine(BaseModel):
    # Every field tolerates absence AND explicit null: batch import is
    # shape-permissive (external serializers commonly emit null for optional
    # numerics), and every reader already skips empty accounts and coerces
    # null amounts with `or 0`.
    account: str | None = ""
    debit: LineFigure | None = 0
    credit: LineFigure | None = 0
    # The foreign amounts the author actually typed, when the line carries a
    # rate. Stored rather than derived so the journal shows the document's own
    # figure: dividing the local amount back out can read 99.99 against a
    # 100.00 invoice, which is exactly what an auditor is tying back.
    fx_debit: LineFigure | None = None
    fx_credit: LineFigure | None = None
    # What currency those figures are in and what one unit of it was worth in
    # base currency. Absent on an ordinary base-currency line, which is why the
    # posted amounts are the only ones such a line carries.
    fx_currency: str | None = None
    fx_rate: LineFigure | None = None
    # The posting roles the line served when it was written, set once by the
    # journal boundary and never rewritten: what a line meant does not change when
    # a role later points at another account. Absent on lines posted before roles
    # existed; an empty list is a line deliberately left unclassified.
    account_roles: list[str] | None = None
    # The fund the line belongs to (a fund entity id); absent on a line of the
    # unrestricted group, which is every line of a company that never used funds.
    fund_id: str | None = None
    # A line that came from outside, and the fund this company chose for it (peer_lines).
    origin: str | None = None
    fund_choice: str | None = None
    # The document lines (1-based) whose fund a document's entry gave this line (fund_legs).
    source_lines: list[int] | None = None
    # The document line (1-based) whose goods took the landed cost the line carries, where
    # another line may have paid for it (auto_je.create_for_landed_capitalisation).
    goods_lines: list[int] | None = None
    # The lot the receipt put that landed cost on.
    goods_lot: str | None = None
    # The posted entry this line copies, with its fund (peer_lines.copy_posted_lines).
    posted_from: str | None = None
    # A gift, classified once when the line was posted (auto_je._stamp_gifts, or by the company's
    # rules for any other new line: journal_accounts._stamp_named_gifts); donor history reads
    # gifts by this alone.
    gift: bool | None = None
    # Which line of its entry this is (money.line_no), on every line of an entry where some line
    # stands elsewhere than its number: a line written as parts, or one not written.
    line_no: int | None = None
    # On a line of a pending tax role, the cash-basis code it holds tax for (tax_regimes.cash_basis_key)
    # and the account that tax is due on (cash_basis): its code's own account, or the side's tax account.
    tax_code: str | None = None
    tax_account: str | None = None


class AccJournalEntryFx(BaseModel):
    """The currency and rate one whole entry was recorded in.

    Nothing writes this shape any more: currency and rate live on the line. It
    stays because stored events are immutable, so entries posted before the move
    still have to validate and render. Both sides tolerate absence: a malformed
    or partial fx read back from history must degrade to a blank cell rather
    than refuse to load the journal.
    """

    currency: str | None = None
    rate: LineFigure | None = None


class AccJournalEntryCreated(BaseModel):
    """Shape of a journal entry creation. Validates structure only; accounting
    policy (balanced totals, real accounts) is enforced by the journal boundary
    (journal_accounts.normalize_journal_entry and prepare_journal_entry)."""

    memo: str | None = None
    ts: str | None = None
    status: str | None = None
    je_type: str | None = None
    entries: list[JELine] = Field(default_factory=list)
    # Read-only history: entries posted before currency and rate moved onto the
    # line carry one pair here for the whole entry. Nothing emits it now.
    fx: AccJournalEntryFx | None = None
    # Accountant sync: where a journal came from and what it reverses.
    peer_origin: dict | None = None
    peer_source: dict | None = None
    reverses: str | None = None
    # A module journal: the record it belongs to (module, entity id, page, label as
    # posted) and the hash of the request that posted it.
    source: dict | None = None
    intent_hash: str | None = None
    # An outside journal: where it came from (peer_lines.ORIGINS). An automatic
    # posting: the record it posts for.
    origin: str | None = None
    record_id: str | None = None
    # A settlement split by fund: how (``open_share`` or ``explicit``) and each fund's share
    # ("unrestricted" for the lines carrying no fund), in the books' currency.
    fund_allocation: dict | None = None
    # The other records an automatic posting settles besides its own (a note applied to a
    # document): a line may follow the fund one of their entries posted with.
    settles: list[str] | None = None


class AccJournalEntryPosted(BaseModel):
    posted_at: str | None = None
    # The entry's effective date, mirrored from the created event so the
    # period-lock check evaluates the entry's period for both halves of the
    # created/posted pair (a dateless posted event is checked against today).
    ts: str | None = None


class AccJournalEntryVoided(BaseModel):
    reason: str | None = None
    # The voided entry's effective date. Emitters set it so the period-lock
    # check evaluates the entry's own date; a void without it is checked
    # against today and could mutate a locked period.
    ts: str | None = None
    # The date the reversal posts on when the entry is not voided in place: set at the
    # event boundary (posting_dates.void_reversal) from the date the user picked, or
    # today when the entry's own period is locked. The entry stays in its own period.
    reversed_on: str | None = None
    # The entry posted again in its place with new funds (Change fund only; auto_je.current_entry).
    replaced_by: str | None = None


class AccPeriodClosed(BaseModel):
    period: str


class AccPeriodReopened(BaseModel):
    period: str


class FundCreated(BaseModel):
    name: str
    restricted: bool
    purpose: str | None = None
    opening_date: str | None = None


class FundUpdated(BaseModel):
    name: str | None = None
    restricted: bool | None = None
    purpose: str | None = None
    opening_date: str | None = None


class FundArchived(BaseModel):
    pass


class FundUnarchived(BaseModel):
    pass


class RevSegment(BaseModel):
    start: str
    end: str
    amount: FiniteFloat


class RevAmendment(BaseModel):
    """An amendment (``amend``) or a credit note (``credit``: the note ``note_id`` and the
    ``amount`` it took off deferred revenue, negative where its void put that back)."""
    kind: Literal["amend", "credit"]
    effective: str
    reason: str | None = None
    by: str | None = None
    at: str
    note_id: str | None = None
    amount: FiniteFloat | None = None


class RevScheduleCreated(BaseModel):
    """A deferred sale line's schedule (celerp.services.recognition), made at finalize."""
    doc_id: str
    line_id: str
    line: int
    account: str
    deferred_account: str
    fund_id: str | None = None
    currency: str
    doc_currency: str
    rate: FiniteFloat
    basis: Literal["daily"]
    source_je: str
    segments: list[RevSegment]
    amendments: list[RevAmendment] = []


class RevScheduleAmended(BaseModel):
    """The schedule's segments planned again, and the amendment that did it."""
    segments: list[RevSegment]
    amendment: RevAmendment


class RevScheduleFundChanged(BaseModel):
    """Change fund on the schedule's source document: the fund its line now posts on."""
    fund_id: str | None = None


class AccReconciliationReopened(BaseModel):
    """A completed bank reconciliation put back in progress. Only the reconciliation
    changes; the books do not."""
    bank_account_id: str
    statement_date: str
    completed_at: str | None = None


class AccBankStatementDone(BaseModel):
    """A keyed bank statement operation (reading, import, resolve, unmatch, completion and
    the rest) as it answered, so the same key with the same request answers it again.
    The books change only through the entries the operation posted."""
    operation: str
    bank_account_id: str | None = None
    # The receipts read with an imported statement, which suggestions match to its lines.
    receipts: list[dict] = []


# -----------------
# System
# -----------------


class SysCompanyCreated(BaseModel):
    name: str
    slug: str


class SysUserCreated(BaseModel):
    email: str
    role: str | None = None


class SysUserDeactivated(BaseModel):
    reason: str | None = None


class SysApiKeyCreated(BaseModel):
    api_key_id: str | None = None


class SysApiKeyRevoked(BaseModel):
    api_key_id: str | None = None


class SysBackupCreated(BaseModel):
    backup_id: str | None = None


class SysMigrationApplied(BaseModel):
    revision: str


# Who asks a person to record a provider transaction's fee by hand: Celerp Connect's fee
# report with a notice (payments.receive_fees), or the Stripe balance sync with a line of its
# own in the transaction's listing (record_stripe_balance_move).
FEE_ASKERS = ("notice", "listing")


class SysOnlineFeeNoticed(BaseModel):
    # A person was asked to record a provider transaction's fee by hand, by a notice
    # (payments.receive_fees) or by the Stripe balance sync's listing; written only by
    # auto_je.ask_about_fee, so no one asks about the same fee a second time.
    transaction_id: str
    by: Literal[FEE_ASKERS]


class SysOnlineFeeWithdrawn(BaseModel):
    # The Undo of a Stripe balance move's mark took back the fee ask its listing made
    # (auto_je.withdraw_fee_ask): the fee is no longer the person's to record by hand.
    transaction_id: str


class SysReconciledMarkMarked(BaseModel):
    # A person marked a record a connector listed reconciled (reconciled_marks.mark): the hand
    # journal entry it rests on and the one for a fee a notice asked for (each None for none),
    # the amount the listing missed then (minor units, signed as the bank moved, 0 for none)
    # and the attention entry the person marked, as listed. The mark counts while its journal
    # entries stay posted.
    platform: str
    record_id: str
    je_id: str | None
    fee_je_id: str | None = None
    missing: int
    entry: dict


class SysReconciledMarkUnmarked(BaseModel):
    # The mark's own Undo (reconciled_marks.unmark) took back one mark: the newest that
    # counted then, by its place among the record's marks (0 for the oldest).
    platform: str
    record_id: str
    mark: int


class SysOlderStockPlaced(BaseModel):
    # One placement of older stock (lot_origin._place): the account its lots were placed
    # on, what each inventory account held beyond its stock before (rooms), the value
    # moved onto the account, recognized as opening stock or left unresolved, the cost
    # invoices recognized on the lots before with no entry naming its account
    # (provisional), and the journal entries that booked it. Every figure is worked out from
    # the lots and accounts an older release stored, so each is a LineFigure.
    placement: str
    day: str
    count: int
    value: LineFigure
    account: str
    rooms: dict[str, LineFigure]
    transferred: LineFigure
    recognized: LineFigure
    unresolved: LineFigure
    provisional: LineFigure
    classification: str
    journal: list[str]


class SysOlderStockCorrected(BaseModel):
    # A correction of how a placement treated its difference (lot_origin.correct_placements):
    # ``amount`` booked onto the books (off them when negative), and what the placement
    # has recognized and left unresolved after it: worked out from the placement as stored,
    # so each is a LineFigure.
    placement: str
    kind: str
    day: str
    amount: LineFigure
    recognized: LineFigure
    unresolved: LineFigure
    journal: str


class SysLocalizationApplied(BaseModel):
    # One Update localization operation (localization/apply.py), or the undo of one
    # (``undoes``): the settings fields it wrote, before and after, the request fingerprint its
    # key is bound to, and the codes an undo kept because they were edited since.
    operation_id: str
    undoes: str | None
    binding: str | None
    before: dict
    after: dict
    kept: list[dict]


# Tax returns (celerp/compliance/returns.py): every event carries ``date``, the business day it
# was recorded, which the period lock is checked against.
class TaxReturnPrepared(BaseModel):
    type: str
    period: str
    start: str
    end: str
    digest: str
    boxes: list[dict]
    module: str | None
    module_name: str | None
    date: str


# A submission (filed or amended). ``reconciled``: a recovered period's confirmation that the
# authority's records match the ones shown ({fingerprint, generation, at}; the actor is the
# event's). ``external``: one made with the authority elsewhere and recorded here
# ({submitted_on, reference, acknowledgement, outcome, recorded_on, recorded_by, amends: the
# ``submission`` id of the one it corrects}), dated the day it was submitted, its ``boxes`` as
# submitted with the ``calculated`` ones beside them when they differ, and then no ``digest`` and
# no ``marks``. ``submission``: the submission's immutable id, the key it was recorded under.
class _Submitted(BaseModel):
    boxes: list[dict]
    digest: str | None
    marks: list[str] | None  # the keys of the line marks calculated figures used
    submission: str | None = None
    operation_id: str | None  # the return operation that carries these figures to the authority
    reconciled: dict | None = None
    external: dict | None = None
    calculated: list[dict] | None = None
    date: str


# A filing establishes the return it files by itself: its type, period and dates (absent only
# from a filing recorded before filings carried them, whose return a prepare had established).
class TaxReturnFiled(_Submitted):
    type: str | None = None
    period: str | None = None
    start: str | None = None
    end: str | None = None
    module: str | None
    module_name: str | None
    module_version: str
    rule_version: dict | None  # the module's rules in force at the period end


class TaxReturnAmended(_Submitted):
    reason: str | None = None  # None only for one recorded as made elsewhere


class TaxReturnAnswered(BaseModel):
    operation: str  # the return operation the tax authority answered
    state: str
    message: str
    ids: dict
    date: str


# Information about a submission the return already holds, recorded again
# (returns.record): ``submission``, the immutable id of the one it is about; ``facts``, the stated
# facts that change (none for a request that only repeats what is held: its receipt).
class TaxReturnRecordReconciled(BaseModel):
    submission: str
    facts: dict
    recorded_on: str
    recorded_by: str | None
    date: str


class TaxReturnRestored(BaseModel):
    date: str


class TaxReturnCarried(BaseModel):
    source: str  # the source company's operation the backup left with no answer
    operation: str  # the restored company's own operation carrying it
    date: str


class TaxReturnLineClassified(BaseModel):
    doc_id: str
    line: str  # the line's stable name (its line id, else its source; returns._rows), never its position
    code_id: str
    report_tags: list[str]
    date: str


class TaxReturnLineExcluded(BaseModel):
    doc_id: str
    line: str  # the line's stable name (its line id, else its source; returns._rows), never its position
    reason: str
    date: str


class TaxReturnLineUnmarked(BaseModel):
    doc_id: str
    line: str  # the line's stable name (its line id, else its source; returns._rows), never its position
    date: str


# Subscription schemas - open/permissive since subscription data is user-defined
class SubCreated(BaseModel):
    model_config = {"extra": "allow"}
    name: str
    doc_type: str
    frequency: str
    start_date: str


class SubUpdated(BaseModel):
    model_config = {"extra": "allow"}
    fields_changed: dict = {}


class SubPaused(BaseModel):
    model_config = {"extra": "allow"}


class SubCancelled(BaseModel):
    model_config = {"extra": "allow"}


class SubResumed(BaseModel):
    model_config = {"extra": "allow"}
    next_run: str | None = None


class SubGenerated(BaseModel):
    model_config = {"extra": "allow"}
    doc_id: str
    generated_at: str
    next_run: str | None = None


class SubExpired(BaseModel):
    model_config = {"extra": "allow"}


# -----------------
# Lists
# -----------------


class ListTotals(BaseModel):
    """The totals a list event gives the list, written with it (emit_event stamps it: doc_projections.with_list_totals)."""
    subtotal: LineFigure
    discount_amount: LineFigure
    tax_amount: LineFigure
    total: LineFigure


class ListCreated(BaseModel):
    model_config = {"extra": "allow"}
    list_type: str | None = None
    ref_id: str | None = None
    contact_id: str | None = None
    status: str = "draft"
    totals: ListTotals


class ListUpdated(BaseModel):
    model_config = {"extra": "allow"}
    fields_changed: dict[str, dict[str, Any]]
    totals: ListTotals


class ListTotalsRecalculated(BaseModel):
    """A list an earlier version totalled, given the totals the document rule gives it; what it
    held before rides along so it can be restored."""
    fields_changed: dict[str, dict[str, Any]]
    totals: ListTotals
    line_items: list
    previous: dict[str, Any]


class ListTotalsRestored(BaseModel):
    """A recalculated list given back the totals it held before."""
    fields_changed: dict[str, dict[str, Any]]
    totals: ListTotals
    line_items: list


class ListPatched(BaseModel):
    """CSV upsert patch: accepts any list data fields."""
    model_config = {"extra": "allow"}


class ListFinalized(BaseModel):
    """draft -> finalized. Carries status, finalize milestone(s), and (audit) the frozen snapshot."""
    model_config = {"extra": "allow"}


class ListReverted(BaseModel):
    """finalized -> draft (go back before a terminal action)."""
    model_config = {"extra": "allow"}


class ListClosed(BaseModel):
    """finalized -> closed. `result` is the terminal outcome; terminal-specific fields ride along."""
    result: str
    model_config = {"extra": "allow"}


class ListReopened(BaseModel):
    """closed -> finalized (undo a terminal action)."""
    model_config = {"extra": "allow"}


class ListVoided(BaseModel):
    reason: str | None = None


# ── Entity File schemas (shared by contacts, docs) ───────────────────────────


class EntityFileAttached(BaseModel):
    entity_id: str
    entity_type: str  # "contact", "doc", "item"
    file_id: str
    filename: str
    mime: str
    size: int
    document_tag: str | None = None
    description: str | None = None
    # The platform file it was pulled from: {platform: {"id", "src", "store"}}.
    remote: dict | None = None


class EntityFileTagged(BaseModel):
    entity_id: str
    entity_type: str
    file_id: str
    document_tag: str
    filename: str | None = None  # captured at emit for the activity log


class EntityFileDescriptionUpdated(BaseModel):
    entity_id: str
    entity_type: str
    file_id: str
    description: str
    filename: str | None = None  # captured at emit for the activity log


class EntityFileDeleted(BaseModel):
    entity_id: str
    entity_type: str
    file_id: str
    filename: str | None = None  # captured at emit so the log keeps the name post-delete


class EntityFileHeroSet(BaseModel):
    entity_id: str
    entity_type: str  # always "item"
    file_id: str  # the file to mark as hero (must be an image MIME)
    filename: str | None = None  # captured at emit for the activity log


EVENT_SCHEMA_MAP: dict[str, type[BaseModel]] = {
    # Items
    "item.created": ItemCreated,
    "item.snapshot": ItemSnapshot,
    "item.updated": ItemUpdated,
    "item.pricing.set": ItemPricingSet,
    "item.status.set": ItemStatusSet,
    "item.transferred": ItemTransferred,
    "item.quantity.adjusted": ItemQuantityAdjusted,
    "item.landed_cost.allocated": ItemLandedCostAllocated,
    "item.fulfilled": ItemFulfilled,
    "item.fulfillment_reversed": ItemFulfillmentReversed,
    "item.expired": ItemExpired,
    "item.written_off": ItemWrittenOff,
    "item.returned_to_supplier": ItemReturnedToSupplier,
    "item.supplier_return_undone": ItemSupplierReturnUndone,
    "item.split": ItemSplit,
    "item.split_from": ItemSplitFrom,
    "item.transform": ItemTransform,
    "item.transformed_from": ItemTransformedFrom,
    "item.merged": ItemMerged,
    "item.source_deactivated": ItemSourceDeactivated,
    "item.merge_undone": ItemMergeUndone,
    "item.unmerged": ItemUnmerged,
    "item.patched": ItemPatched,
    "item.consumed": ItemConsumed,
    "item.produced": ItemProduced,
    "item.cost_adjusted": ItemCostAdjusted,
    "item.inventory_account.recorded": ItemInventoryAccountRecorded,
    "item.inventory_account.moved": ItemInventoryAccountMoved,
    "item.consignor_payable.recorded": ItemConsignorPayableRecorded,
    "item.consignment.bought": ItemConsignmentBought,
    "item.inventory_on_books.recorded": ItemInventoryOnBooksRecorded,
    "item.recipe.set": ItemRecipeSet,
    "item.workflow.set": ItemWorkflowSet,
    "item.reserved": ItemReserved,
    "item.unreserved": ItemUnreserved,
    "item.file.attached": EntityFileAttached,
    "item.file.tagged": EntityFileTagged,
    "item.file.deleted": EntityFileDeleted,
    "item.file.description_updated": EntityFileDescriptionUpdated,
    "item.file.hero_set": EntityFileHeroSet,

    # CRM
    "crm.contact.created": CrmContactCreated,
    "crm.contact.updated": CrmContactUpdated,
    "crm.contact.merged": CrmContactMerged,
    "crm.contact.tagged": CrmContactTagged,
    "crm.contact.note_added": CrmContactNoteAdded,
    "crm.contact.note_updated": CrmContactNoteUpdated,
    "crm.contact.note_removed": CrmContactNoteRemoved,
    "crm.contact.person_added": CrmContactPersonAdded,
    "crm.contact.person_updated": CrmContactPersonUpdated,
    "crm.contact.person_removed": CrmContactPersonRemoved,
    "crm.contact.address_added": CrmContactAddressAdded,
    "crm.contact.address_updated": CrmContactAddressUpdated,
    "crm.contact.address_removed": CrmContactAddressRemoved,
    "crm.contact.statement_sent": CrmContactStatementSent,
    "crm.contact.collection_binding": CrmContactCollectionBinding,
    "crm.contact.file_attached": EntityFileAttached,
    "crm.contact.file_tagged": EntityFileTagged,
    "crm.contact.file_deleted": EntityFileDeleted,
    "crm.contact.file_description_updated": EntityFileDescriptionUpdated,
    "crm.deal.created": CrmDealCreated,
    "crm.deal.stage_changed": CrmDealStageChanged,
    "crm.deal.won": CrmDealWon,
    "crm.deal.lost": CrmDealLost,
    "crm.deal.updated": CrmDealUpdated,
    "crm.deal.deleted": CrmDealDeleted,
    "crm.deal.reopened": CrmDealReopened,

    # Documents
    "doc.created": DocCreated,
    "doc.updated": DocUpdated,
    "doc.renumbered": DocRenumbered,
    "doc.patched": DocPatched,
    "doc.pushed": DocPushed,
    "doc.linked": DocLinked,
    "doc.finalized": DocFinalized,
    "doc.voided": DocVoided,
    "doc.fund_changed": FundChanged,
    "doc.statutory": DocStatutory,
    "doc.reverted_to_draft": DocRevertedToDraft,
    "doc.unvoided": DocUnvoided,
    "doc.closed": DocClosed,
    "doc.reopened": DocReopened,
    "doc.converted_to_bill": DocConvertedToBill,
    "doc.sent": DocSent,
    "doc.collection": DocCollection,
    "doc.payment.received": DocPaymentReceived,
    "doc.payment.refunded": DocPaymentRefunded,
    "doc.payment.refund_reversed": DocPaymentRefundReversed,
    "doc.payment.stripe_released": DocPaymentStripeReleased,
    "doc.payment.disputed": DocPaymentDisputed,
    "doc.payment.dispute_moved": DocPaymentDisputeMoved,
    "payment_batch.recorded": PaymentBatchRecorded,
    "line_action.recorded": LineActionRecorded,
    "doc.payment.voided": DocPaymentVoided,
    "doc.payment.deleted": DocPaymentDeleted,
    "doc.converted": DocConverted,
    "doc.lines_invoiced": DocLinesInvoiced,
    "doc.lines_returned": DocLinesReturned,
    "doc.received": DocReceived,
    "doc.shared_import": DocSharedImport,
    "received_doc.imported": ReceivedDocImported,
    "received_doc.revised": ReceivedDocImported,
    "received_doc.booked": ReceivedDocBooked,
    "received_doc.draft_updated": ReceivedDocDraftUpdated,
    "received_doc.reconciled": ReceivedDocDraftUpdated,
    "doc.note_added": DocNoteAdded,
    "doc.note_updated": DocNoteUpdated,
    "doc.note_removed": DocNoteRemoved,
    "list.file_attached": EntityFileAttached,
    "list.file_tagged": EntityFileTagged,
    "list.file_deleted": EntityFileDeleted,
    "list.file_description_updated": EntityFileDescriptionUpdated,
    "doc.file_attached": EntityFileAttached,
    "doc.file_tagged": EntityFileTagged,
    "doc.file_deleted": EntityFileDeleted,
    "doc.file_description_updated": EntityFileDescriptionUpdated,
    "list.note_added": ListNoteAdded,
    "list.note_updated": ListNoteUpdated,
    "list.note_removed": ListNoteRemoved,
    "doc.fulfilled": DocFulfilled,
    "doc.partially_fulfilled": DocPartiallyFulfilled,
    "doc.partially_reverted": DocPartiallyReverted,
    "doc.items_returned": DocItemsReturned,
    "doc.return_received": DocReturnReceived,
    "doc.return_undone": DocReturnUndone,
    "doc.supplier_return_undone": DocSupplierReturnUndone,
    "doc.receive_undone": DocReceiveUndone,
    "doc.fulfillment_reversed": DocFulfillmentReversed,

    # Manufacturing
    "mfg.order.created": MfgOrderCreated,
    "mfg.order.started": MfgOrderStarted,
    "mfg.order.completed": MfgOrderCompleted,
    "mfg.order.cancelled": MfgOrderCancelled,
    "mfg.order.on_hold": MfgOrderOnHold,
    "mfg.order.resumed": MfgOrderResumed,
    "mfg.order.issued": MfgOrderIssued,
    "mfg.order.received": MfgOrderReceived,
    "mfg.order.scheduled": MfgOrderScheduled,
    "mfg.order.wip_opened": MfgOrderWipOpened,
    "mfg.order.wip_unresolved": MfgOrderWipUnresolved,
    "mfg.operation.recorded": MfgOperationRecorded,

    # Marketplace
    "mp.listing.created": MpListingCreated,
    "mp.listing.updated": MpListingUpdated,
    "mp.listing.published": MpListingPublished,
    "mp.listing.unpublished": MpListingUnpublished,
    "mp.order.received": MpOrderReceived,
    "mp.order.fulfilled": MpOrderFulfilled,
    "mp.order.cancelled": MpOrderCancelled,

    # Accounting
    "acc.journal_entry.created": AccJournalEntryCreated,
    "acc.journal_entry.posted": AccJournalEntryPosted,
    "acc.journal_entry.voided": AccJournalEntryVoided,
    "acc.journal_entry.fund_changed": FundChanged,
    "acc.period.closed": AccPeriodClosed,
    "acc.period.reopened": AccPeriodReopened,
    "acc.reconciliation.reopened": AccReconciliationReopened,
    "acc.bank_statement.done": AccBankStatementDone,
    "fund.created": FundCreated,
    "fund.updated": FundUpdated,
    "fund.archived": FundArchived,
    "fund.unarchived": FundUnarchived,
    "rev_schedule.created": RevScheduleCreated,
    "rev_schedule.amended": RevScheduleAmended,
    "rev_schedule.fund_changed": RevScheduleFundChanged,

    # System
    "sys.company.created": SysCompanyCreated,
    "sys.user.created": SysUserCreated,
    "sys.user.deactivated": SysUserDeactivated,
    "sys.api_key.created": SysApiKeyCreated,
    "sys.api_key.revoked": SysApiKeyRevoked,
    "sys.backup.created": SysBackupCreated,
    "sys.migration.applied": SysMigrationApplied,
    "sys.older_stock.placed": SysOlderStockPlaced,
    "sys.older_stock.corrected": SysOlderStockCorrected,
    "sys.localization.applied": SysLocalizationApplied,
    "tax_return.prepared": TaxReturnPrepared,
    "tax_return.filed": TaxReturnFiled,
    "tax_return.amended": TaxReturnAmended,
    "tax_return.answered": TaxReturnAnswered,
    "tax_return.record_reconciled": TaxReturnRecordReconciled,
    "tax_return.restored": TaxReturnRestored,
    "tax_return.carried": TaxReturnCarried,
    "tax_return.line_classified": TaxReturnLineClassified,
    "tax_return.line_excluded": TaxReturnLineExcluded,
    "tax_return.line_unmarked": TaxReturnLineUnmarked,
    "sys.online_fee.noticed": SysOnlineFeeNoticed,
    "sys.online_fee.withdrawn": SysOnlineFeeWithdrawn,
    "sys.reconciled_mark.marked": SysReconciledMarkMarked,
    "sys.reconciled_mark.unmarked": SysReconciledMarkUnmarked,

    # Lists
    "list.created": ListCreated,
    "list.updated": ListUpdated,
    "list.patched": ListPatched,
    "list.finalized": ListFinalized,
    "list.reverted": ListReverted,
    "list.closed": ListClosed,
    "list.reopened": ListReopened,
    "list.voided": ListVoided,
    "list.totals_recalculated": ListTotalsRecalculated,
    "list.totals_restored": ListTotalsRestored,

    # Subscriptions
    "sub.created": SubCreated,
    "sub.updated": SubUpdated,
    "sub.paused": SubPaused,
    "sub.cancelled": SubCancelled,
    "sub.resumed": SubResumed,
    "sub.generated": SubGenerated,
    "sub.expired": SubExpired,
}


class ModuleEvent(BaseModel):
    """Generic schema for module-defined event types.

    Modules register custom event types at load time via register_event_type().
    Events validated against this schema accept any dict payload.
    """
    model_config = {"extra": "allow"}


def register_event_type(event_type: str, schema: type[BaseModel] | None = None) -> None:
    """Register a custom event type (typically called by premium modules at load time).

    Args:
        event_type: The event type string (e.g. "rate.set", "tax_group.set")
        schema: Optional Pydantic model for validation. Defaults to ModuleEvent (accepts anything).
    """
    if event_type not in EVENT_SCHEMA_MAP:
        EVENT_SCHEMA_MAP[event_type] = schema or ModuleEvent


# First-party connector events: per-item outbound (ERP -> Shopify) sync opt-in toggle.
# Empty payload, so the accept-any ModuleEvent schema is sufficient.
register_event_type("shop.sync.enabled")
register_event_type("shop.sync.disabled")
