# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: MIT

from __future__ import annotations

import asyncio
import bisect
import hashlib
import inspect
import json
import math
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass, fields as _dc_fields, replace as _dc_replace
from datetime import datetime, timezone, date as _date
from decimal import Decimal
from collections.abc import Awaitable, Callable, Iterable
from typing import TYPE_CHECKING, Annotated, ClassVar, Literal, NamedTuple

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from pydantic import BaseModel, Field, StrictBool, TypeAdapter, ValidationError, field_validator, model_serializer, model_validator
from sqlalchemy import select, func as _func, text
import sqlalchemy as _sa
from sqlalchemy.ext.asyncio import AsyncSession

from celerp.db import among, get_session
from celerp.downloads import content_disposition
from celerp.events.engine import (emit_event, find_event_by_idempotency, is_stripe_receipt,
                                  refuse_stripe_payment_removal, stripe_held_refusal, stripe_payment_indexes,
                                  stripe_receipt_references)
from celerp.importers.results import BatchImportResult, record_refused, row_refusal
from celerp.models.company import Company, Location
from celerp.modules.slots import fire_lifecycle
from celerp.models.projections import (
    NUMBER_FIELDS, NUMBER_KEPT, NUMBER_SHOWN, Projection, canonical_number, key_number, shown_state, strip_key,
    strip_number,
)
from celerp.inventory_codes import MAX_SCAN_CODE_LEN, PHYSICAL_CODE_RESOLVE_EXCLUDED_STATUSES
from celerp_docs.consignment_buy import bought_parcels, bought_receipt_lots, buy_consignment
from celerp_docs.doc_money import DOC_MONEY_INPUTS, DOC_TOTAL_FIELDS, LIST_TOTAL_FIELDS, document_money, document_terms, refuse_finer_document_money, drawn_line_money, fixed_discount, list_totals_differ, memo_draws, memo_fixed_amounts, memo_tax_rate_money, figures_from_lines, money_from_lines, refuse_malformed_taxes, refuse_unset_line_tax, released_header_money, unrated_tax, build_written_taxes, refuse_negative_rates, refuse_negative_taxes, payment_withheld, build_doc_taxes, build_line_taxes, build_shipping_taxes, STATED_TAXES_FIELD
from celerp_docs.doc_projections import RESTORE_POINT, UNISSUED_STATUSES, list_lines_and_totals
from celerp_docs.line_bodies import LineItem, WriteoffLineBody
from celerp_docs.record_copy import conversion_of, copy_of
from celerp.localization.identity import OTHER, document_day, identity_number
from celerp.compliance.guard import legal_facts, pre_issue_refusal, refuse_issued_change
from celerp.compliance.obligation import doc_branch, governs
from celerp.services.periods import CalendarError
from celerp.services.posting_dates import correction_day
from celerp.localization.language import document_language
from celerp.localization.pack_fields import pack_field_messages
from celerp.localization.subdivision import line_tax_component
from celerp.localization.taxcodes import LineTaxEntry, LineTaxSnapshot
from celerp.services.field_schema import reject_system_item_fields
from celerp.services.fulfill import SHIPMENT_EVENTS
from celerp.services.locations import require_company_location, require_ship_from
from celerp.accounting_roles import CONSIGNOR_FIELD, CONSIGNOR_PAYABLE_FIELD, LOT_ACCOUNT_FIELD, VALUED_FROM_KEY, AccountRole, Refused, catalog_refusal, refusal, refusal_detail
from celerp.error_body import money_refusal, validation_refusal
from celerp.services.account_roles import current_settings, is_consigned, lineage, lot_account, new_lot_account, role_map
from celerp.services.background import spawn_background
from celerp.services.company_lock import lock_company, lock_projections, locked_company, locked_state
from celerp.services.goods_cost import GOODS_COST_UNKNOWN, negative_cost_error
from celerp.services.journal_accounts import (
    FundChoiceNeeded,
    funds_enabled, hold_fund_ledger, require_destinations, require_line_destinations, require_settlement_account,
)
from celerp.services.lot_origin import in_stock, is_stock_type, rerun_after_placing
from celerp.services.ledger_sources import record_entry_ids
from celerp.services.payments import (
    DELETED, REFUND_EVENTS, STRIPE, allocation_of, holds_allocation, records_receipt, refundable,
)
from celerp.services.recognition import PREFIX
from celerp.services.physical_codes import lock_item_code_namespace
from celerp.services.peer_import import SourceRevision, peer_batch, receive_file
from celerp.services.payments import lock_recorded_unmatched, recorded_unmatched, return_unmatched, returnable_payments
from celerp.tax_regimes import default_line_taxes, item_line_taxes, set_new_line_taxes, side_taxes, tax_day
from celerp.services.business_time import business_date_at, business_date_of, company_timezone, company_today
from celerp.services.landed_cost import compute_bill_landed_allocation, landed_received
from celerp.services.line_measures import (FULL, floor_to_unit, item_measure_meta, line_label, line_name, proposed_sell_qty,
                                          resolve_line_measures, shared_unit_total, splitting_allowed, splitting_off)
from celerp.services.peer_lines import (
    LINE_KEYS as OUTSIDE_LINE_KEYS, ChangeFundIn, ImportFundChoices, change_posted_fund, chosen_lines, copied_header,
    granted_from_stored, outside_waiting, require_fund_choices,
)
from celerp.services.document_lines import (
    DrawnLine, MemoDraw, MemoReturn, assert_line_holds_respected, assert_new_references_eligible,
    line_additions, line_id_counts, line_item_id, stock_quantity, linked_items, memo_out_refusal, out_on_another_memo, received_line_index, received_lot_of, take_off_lines,
    converted_from_memo, memo_of_line, new_line_id, refuse_drawn_line_action, refuse_drawn_memo_line_action,
    shipped_elsewhere, strip_line_ids, drop_neutral_line_values,
)
from celerp.services.attachments import attach_file, form_fields, storing, upload_body, uploaded_form
from celerp.services.csv_export import csv_stream, resolve_export_cols
from celerp.services.currencies import CURRENCY_CODES
from celerp.services.auth import AuthContext, get_auth_context, get_current_company_id, get_current_role, get_current_user
from celerp.services.permissions import assert_role_permission, get_current_company_settings, locked_authority, reject_price_change, require_permission, role_has_permission
from celerp_docs.sequences import (
    series_key,
    branch_numbered, claim_number, draft_counter, free_number, list_sequence_key, number_holder, numbering_rows,
    of_contact, peek_draft_ref, require_doc_type, require_number_free, require_storable_number, update_sequence,
)
from celerp_docs.search import doc_q_clause
from celerp.services.units import NET_WEIGHT_WRITES, WEIGHT_FIELDS, build_unit_map, default_receive_as, get_company_units, is_non_stock_line, is_pieces_unit, is_weight_unit, line_receive_kind, read_company_units, require_moving_fits, plain_number, require_moving_fits_units, sum_quantities, unit_decimals, validate_line_quantity
from celerp.services.money import Booked, CURRENCY, SIDES, allocate_pro_rata, booked_shares, books_currency, checked_exchange_rate, discount_from_inputs, doc_rate, document_line_amount, document_line_unit, holding, money_display, money_net, money_text, money_total, money_value, own_currency, received_share, require_doc_rate, round_basis, round_money, round_rate, stored_parts, to_base, to_decimal, to_float, to_stored_float
from celerp.services.pricing import DEFAULT_PRICE_LIST_NAME, get_price_config, is_cost_list_name, line_price_list, price_keys_in, resolve_price, price_list_includes_tax
from celerp.services.terms import resolve_document_terms
from celerp.services.payment_terms import company_payment_terms, due_date_for_terms
from celerp_contacts.references import (
    contact_accepts, contact_snapshot, lock_contacts, party_name_sql,
)
from celerp.output.document_context import postal_address, prepare_document_output, primary_address
from celerp.output.doc_print import fmt_money
from celerp_docs.doc_constants import NO_LONGER_STANDS_EVENTS, WRITEOFF_ACCOUNT_TYPES, INBOUND_DOC_TYPES, DRAFT_REVERT_RETURNED, DRAFT_REVERT_STATUSES, INBOUND_DRAFT_REVERT_STATUSES, LEGACY_CONTACT_FIELDS, LIFECYCLE_OWNED_FIELDS, NON_FINANCIAL_DOC_TYPES, SCHEDULE_OWNED_FIELDS, SCHEDULE_REMOVED_FIELDS, SCHEDULE_TERM_FIELDS, RESERVABLE_DOC_STATUSES, REVERTIBLE_STATUSES, SALES_PRICED_DOC_TYPES, SUPPLIER_RETURN_STATUSES, CREDIT_APPLICATION_METHODS, CONVERTIBLE_STATUSES, LINE_REFUSAL_NEXT, LINE_SKIP_REASONS, outcome_shown, TOTAL_POSTED_DOC_TYPES
from celerp.services.record_quantities import FULFILLABLE_STATUSES, QUOTATION_SPENT_STATUSES, bill_not_issued, receivable, sent_out_by
from celerp.services.doc_balance import DOC_FIELD_FALLBACKS, amount_due, canonical_doc_type, credited_amount, MEMO_DRAW_STATUSES, doc_value, is_awaiting_payment, is_open_credit, is_overdue_document, is_owed, is_paid_document, outstanding_balance, payment_status, sent_unissued, settles_on_invoice, unsettled
from celerp.services.list_behavior import (
    DRAFT, FINALIZED, CLOSED, VOID, DEFAULT_LIST_TYPE, LIST_TYPES, SCAN_RUNS_FIELD, SUPPLIER_DOC_TYPES, ScanBehavior,
    LINE_NAME_FIELDS, behavior, goods_locations, list_fact, scan_behavior, status_key, terminal_action, is_money_list,
    LIST_TYPES_WITHOUT_CUSTOMER,
)
from celerp.services.shipping import (
    INCOTERMS_2020, ITEM_AT_ISSUE, REASONS_FOR_EXPORT, customs_backfill, issued_item, item_at_issue)
from celerp.schemas.numbers import FiniteFloat, WholeCount, MoneyFloat
from ui.i18n import doc_type_label, refusal_text, t
from ui.components.encode import inert_media_type

if TYPE_CHECKING:
    from celerp.services import auto_je

router = APIRouter(dependencies=[Depends(get_current_user)])

# A document write checks these on what it is given beyond its route's permission:
# a line price, a contact it copies from, a cost price list.
_DOC_WRITE_AGENT = {
    "x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "idempotency_key",
    "x-celerp-agent-result-permissions": ["set_sales_doc_prices", "view_contacts", "view_inventory_costs"],
}

# Longest explicit id list the list route accepts; a batch of AI drafts is far below it.
MAX_IDS_FILTER = 500

# Closed-set shipment fields: unknown values never reach the event log ('' clears).
_SHIPMENT_ENUM_FIELDS: dict[str, frozenset[str]] = {
    "incoterms": frozenset(INCOTERMS_2020),
    "reason_for_export": frozenset(REASONS_FOR_EXPORT),
}


def _validate_shipment_values(values: dict) -> None:
    for field, allowed in _SHIPMENT_ENUM_FIELDS.items():
        v = values.get(field)
        if v and v not in allowed:
            raise Refused("documents.err_incoterms_invalid" if field == "incoterms" else "documents.err_export_reason_invalid", value=v)


def _calendar_date(v: str | None) -> str | None:
    """A date money moves on as YYYY-MM-DD, or ValueError when it is not a real date.

    Left out (None) stays None where the date is optional."""
    if v is None:
        return None
    try:
        return _date.fromisoformat(str(v).strip()[:10]).isoformat()
    except ValueError:
        raise ValueError("Enter the date as YYYY-MM-DD.") from None


def _stored_conversion_rate(v: float | None) -> float | None:
    """The rate as a document stores it, or ValueError naming what is wrong.

    Shared by every door that sets a rate on a document or on one of its
    payments, so a rate is one stored fact at one precision however it arrived.
    checked_exchange_rate holds the rule; this only adds that a document may
    carry no rate at all, which is what a base-currency document does.

    Validation belongs here, at the request boundary, and never in the
    projection: the projection replays stored events, so rejecting or rounding
    there would restate documents that are already posted.
    """
    if v is None:
        return v
    try:
        return float(checked_exchange_rate(v))
    except ValueError as exc:
        raise ValueError(f"conversion_rate {exc}") from exc


def _require_doc_rate_http(doc: dict, base_currency: str) -> Decimal:
    try:
        return require_doc_rate(doc, base_currency)
    except Refused as exc:
        raise HTTPException(status_code=422, detail=exc.detail) from exc


def schedule_fields_refusal(keys) -> dict | None:
    """Why a caller's data may not hold these keys, or None: a field an earlier release kept
    on a template, which no writer takes, or one only an agreement's schedule writes. Every
    create, edit and import of a document asks it first."""
    keys = set(keys)
    if removed := sorted(keys & SCHEDULE_REMOVED_FIELDS):
        return catalog_refusal("documents.err_schedule_fields_removed", fields=", ".join(removed))
    if owned := sorted(keys & SCHEDULE_OWNED_FIELDS):
        return catalog_refusal("documents.err_schedule_fields_owned", fields=", ".join(owned))
    return None


def _reject_lifecycle_fields(data):
    """Creation owns no lifecycle or settlement state. Status is checked on its
    own (it may say draft); anything else lifecycle-owned is refused by name."""
    if isinstance(data, dict):
        if (refused := schedule_fields_refusal(data)) is not None:
            raise ValueError(refused["message"])
        if "credited" in data:
            raise ValueError(
                "credited cannot be set when creating. The credited amount is set by issuing "
                "a credit note against the invoice."
            )
        forged = sorted(k for k in data if k in LIFECYCLE_OWNED_FIELDS and k != "status")
        if forged:
            raise ValueError(
                f"{', '.join(forged)} cannot be set when creating. A new record is always "
                "an unpaid draft; finalize, send, record payments or receive it with those actions."
            )
    return data


def _change_new(change):
    return change.get("new") if isinstance(change, dict) else change


def _canonical_contact(values: dict, new=lambda v: v) -> dict:
    """Name the counterparty by contact_id and contact_name only. An older field name is
    taken as the current one; an older and a current field that disagree are refused."""
    out = dict(values)
    for legacy, canonical in LEGACY_CONTACT_FIELDS.items():
        if legacy not in out:
            continue
        value = out.pop(legacy)
        current = new(out.get(canonical))
        if current in (None, ""):
            out[canonical] = value
        elif new(value) not in (None, "") and new(value) != current:
            raise ValueError(f"{legacy} and {canonical} disagree. Send {canonical} only.")
    return out


def _canonical_contact_payload(data):
    return _canonical_contact(data) if isinstance(data, dict) else data


# The dates the index windows and sorts a record by and the overdue rules read, all compared as
# text, so each must be a calendar day: YYYY-MM-DD, or an ISO timestamp whose first ten characters
# are its day. Every request model that can write a state field checks them here. A subscription
# template's start and end dates and the next bill date it was once given are dates just the same.
_DOC_DATE_FIELDS = ("issue_date", "due_date", "start_date", "end_date", "next_bill_date")


def _require_iso_dates(values, new=lambda v: v):
    """``values`` unchanged when each date field in it is empty or a calendar day, else Refused."""
    if not isinstance(values, dict):
        return values
    for key in _DOC_DATE_FIELDS:
        value = new(values.get(key))
        if value in (None, ""):
            continue
        try:
            ok = isinstance(value, str) and len(value) >= 10 and value[4] == "-" and value[7] == "-"
            if ok:
                _date.fromisoformat(value[:10])
                if len(value) > 10:
                    datetime.fromisoformat(value)
        except ValueError:
            ok = False
        if not ok:
            raise Refused("error.business_date_invalid", value=str(value))
    return values


# Fields only Celerp writes, from a source no request can supply: the tax a received e-invoice
# states is set by booking or updating from that file, and a governed document's statutory record
# (its legal facts, what waits to post, the numbers a rejection voided, the authority's message) by
# its issue and the tax authority's answers. Every external writer refuses them by name:
# create and import through _doc_state_payload, an edit through _refuse_protected_fields.
SERVER_ONLY_FIELDS = frozenset({STATED_TAXES_FIELD, "legal_facts", "statutory_issue", "void_numbers",
                                "statutory_message", "issued_in"})


def _server_only_refusal(data) -> dict | None:
    """The refusal naming the server-only fields ``data`` sends, None when it sends none."""
    if sent := sorted(SERVER_ONLY_FIELDS & data.keys()) if isinstance(data, dict) else []:
        return catalog_refusal("documents.err_server_only_fields", fields=", ".join(sent))
    return None


def _doc_state_payload(data):
    """A create or import payload's state fields: none server-only, the counterparty named
    canonically, dates checked."""
    if (refused := _server_only_refusal(data)) is not None:
        raise Refused.of(refused)
    return _require_iso_dates(_canonical_contact_payload(data))


def _request_digest(kind: str, entity_id: str | None, expected_version: int | None, body: dict) -> str:
    canonical = json.dumps([kind, entity_id, expected_version, body], sort_keys=True,
                           separators=(",", ":"), ensure_ascii=False, default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()


def _check_replay(replay, *, event_type: str, digest: str, entity_id: str | None = None) -> None:
    if (
        replay.event_type != event_type
        or (entity_id is not None and replay.entity_id != entity_id)
        or (replay.metadata_ or {}).get("request") != digest
    ):
        raise HTTPException(status_code=409, detail=catalog_refusal("documents.err_already_submitted"))


def _replay_result(replay, *, event_type: str, digest: str, entity_id: str | None = None) -> dict:
    _check_replay(replay, event_type=event_type, digest=digest, entity_id=entity_id)
    return {"event_id": replay.id, "id": replay.entity_id, "version": replay.id}


_OPERATION_KEY_MAX = 200
# Records an operation writes are named from its key and the document, so a long key
# is shortened to a digest that names them just as uniquely.
_OPERATION_KEY_KEPT = 64


def _operation(kind: str, scope: str | None, payload: BaseModel) -> tuple[str, str]:
    """The key and request digest of one call of an operation on ``scope``."""
    key = payload.idempotency_key or str(uuid.uuid4())
    if len(key) > _OPERATION_KEY_MAX:
        raise HTTPException(status_code=422, detail=refusal(
            "error.idempotency_key_too_long", f"idempotency_key is longer than {_OPERATION_KEY_MAX} characters",
            max=_OPERATION_KEY_MAX))
    if len(key) > _OPERATION_KEY_KEPT:
        key = f"op:{hashlib.sha256(key.encode()).hexdigest()}"
    return key, _request_digest(kind, scope, None, payload.model_dump(mode="json", exclude={"idempotency_key"}))


def _step_key(key: str, *parts) -> str:
    """The key of one step of the operation ``key``."""
    return ":".join((key, *map(str, parts)))


def _step_id(key: str, *parts) -> uuid.UUID:
    """The id of a record one step of the operation ``key`` creates."""
    return uuid.uuid5(uuid.NAMESPACE_OID, _step_key(key, *parts))


async def _earlier_run(session: AsyncSession, company_id, key: str, *, event_type: str,
                       entity_id: str | None, digest: str, with_event_id: bool = False) -> dict | None:
    """What an earlier call of this same request returned, or None when there was none.
    ``with_event_id``: the call answered with its event's id beside the recorded result."""
    replay = await find_event_by_idempotency(session, company_id, key)
    if replay is None:
        return None
    _check_replay(replay, event_type=event_type, digest=digest, entity_id=entity_id)
    result = (replay.metadata_ or {}).get("result")
    if with_event_id:
        return {"event_id": replay.id, **(result or {})}
    return result or {"event_id": replay.id}


# An edit writes what the user owns: never what a lifecycle action writes (LIFECYCLE_OWNED_FIELDS,
# the same set creation and import refuse) nor a schedule's terms.
_PROTECTED_FIELDS = LIFECYCLE_OWNED_FIELDS | SCHEDULE_REMOVED_FIELDS | SCHEDULE_TERM_FIELDS


def _refuse_protected_fields(fields_changed: dict) -> None:
    if (refused := _server_only_refusal(fields_changed) or schedule_fields_refusal(fields_changed)) is not None:
        raise HTTPException(status_code=422, detail=refused)
    attempted = _PROTECTED_FIELDS & set(fields_changed)
    if attempted:
        raise HTTPException(
            status_code=422,
            detail=catalog_refusal("documents.err_fields_not_patchable", fields=", ".join(sorted(attempted))),
        )


# The type of every field a line declares, read from the line model. A line's taxes are left
# to their own check (refuse_malformed_taxes), which also reads what older versions stored.
_LINE_FIELD_TYPES = {
    name: TypeAdapter(Annotated[(field.annotation, *field.metadata)]) if field.metadata else TypeAdapter(field.annotation)
    for name, field in LineItem.model_fields.items() if name != "taxes"
}


def refuse_malformed_input(values: dict, *, taxes: bool = True) -> None:
    """Refuse (422) ``line_items`` in *values* that are not a list of objects, or a line holding
    a field of the wrong type (naming the line and the field), then taxes no total can be computed from
    (refuse_malformed_taxes), before any check reads them. A document edit passes ``taxes=False``
    and checks the taxes once build_line_taxes has built those sent as a code. Every write that takes a document's
    or a List's lines from outside (a save, a create, an import, a peer) checks it first, so
    nothing of a refused write is stored.

    Only the types of the fields the line model declares are checked: keys it does not declare
    and an empty value (null) pass, and so do the model's rules across fields, which lines that
    older versions stored do not all meet."""
    lines = values.get("line_items", [])
    if not (isinstance(lines, list) and all(isinstance(line, dict) for line in lines)):
        raise HTTPException(status_code=422, detail=catalog_refusal("error.invalid_input_fields", fields="line_items"))
    for number, line in enumerate(lines, 1):
        for key, value in line.items():
            if value is None or key not in _LINE_FIELD_TYPES:
                continue
            try:
                _LINE_FIELD_TYPES[key].validate_python(value)
            except ValidationError as exc:
                # A figure past what the books store reads as money's own refusal, as at every door.
                if (money := money_refusal(exc.errors())) is not None:
                    raise money from None
                raise HTTPException(status_code=422, detail=catalog_refusal(
                    "line.invalid_field", line=number, sku=_line_label(line), field=key)) from None
    if taxes:
        refuse_malformed_taxes(values)


def _stale_doc(key: str) -> HTTPException:
    """A document or list edit refused because it was made from an older copy; the code lets the page
    keep the user's rows and offer Try again instead of an ordinary error."""
    return HTTPException(status_code=409, detail={**refusal(key, t(key)), "code": "stale_version"})


def _patch_identity(kind: str, entity_id: str, payload: "DocPatch") -> tuple[str, str | None]:
    digest = _request_digest(kind, entity_id, payload.expected_version, payload.fields_changed)
    if payload.idempotency_key:
        return digest, payload.idempotency_key
    return digest, (f"{kind}:patch:{digest}" if payload.expected_version is not None else None)


def _patch_replay(replay, event_type: str, entity_id: str, digest: str) -> dict:
    done = _replay_result(replay, event_type=event_type, digest=digest, entity_id=entity_id)
    return {"event_id": done["event_id"], "version": done["version"]}


async def _find_patch_replay(session: AsyncSession, company_id, idem_key: str | None,
                             event_type: str, entity_id: str, digest: str) -> dict | None:
    """The result of an earlier save of this same patch, or None when there was none."""
    if not idem_key:
        return None
    replay = await find_event_by_idempotency(session, company_id, idem_key)
    return None if replay is None else _patch_replay(replay, event_type, entity_id, digest)


def _created_as_draft(v):
    if v != "draft":
        raise ValueError(
            "A new record is always created as a draft. "
            "Create it, then finalize, send or receive it."
        )
    return v


class DocCreatePayload(BaseModel):
    doc_type: str
    ref_id: str | None = None
    contact_id: str | None = None
    contact_name: str | None = None
    purchase_kind: str | None = None  # inventory|expense|asset (purchase_order only)
    line_items: list[LineItem] = Field(default_factory=list)
    subtotal: FiniteFloat = 0
    tax: FiniteFloat = 0  # deprecated: kept for backward compat; prefer doc_taxes list
    doc_taxes: list[LineTaxSnapshot] = Field(default_factory=list)
    discount: FiniteFloat = 0
    shipping: FiniteFloat = 0
    # Left out, shipping takes the main supply's taxes (build_shipping_taxes); [] leaves it untaxed.
    shipping_taxes: list[LineTaxEntry] | None = None
    # Left out, it is the document's price list's (price_list_includes_tax); off for a purchase.
    prices_include_tax: StrictBool | None = None
    total: FiniteFloat = 0
    payment_terms: str | None = None
    due_date: str | None = None
    currency: str | None = None
    # Declared rather than left to extra="allow" so the rate is validated on the
    # way in. Foreign-currency documents require one before they can finalize.
    conversion_rate: FiniteFloat | None = None
    notes: str | None = None
    reference: str | None = None
    terms_template: str | None = None
    terms_text: str | None = None
    customer_note: str | None = None
    expected_delivery: str | None = None
    valid_until: str | None = None
    carrier: str | None = None
    tracking: str | None = None
    from_location_id: str | None = None
    to_address: dict | None = None
    original_doc_id: str | None = None
    reason: str | None = None
    # Creation always makes an unpaid draft; issuing and settling it are
    # lifecycle actions that post their entries. Only the import routes create
    # a document already issued.
    status: Literal["draft"] = "draft"
    idempotency_key: str | None = None
    model_config = {"extra": "allow"}

    _state_fields = model_validator(mode="before")(_doc_state_payload)
    _no_lifecycle_state = model_validator(mode="before")(_reject_lifecycle_fields)
    _known_doc_type = field_validator("doc_type")(require_doc_type)
    _draft_only = field_validator("status", mode="before")(_created_as_draft)

    @field_validator("conversion_rate")
    @classmethod
    def _rate_is_usable(cls, v: float | None) -> float | None:
        return _stored_conversion_rate(v)


# Header and line inputs a document's money is computed from (see document_money).


class DocPatch(BaseModel):
    fields_changed: dict[str, dict] = Field(default_factory=dict)
    idempotency_key: str | None = None
    # Optimistic concurrency: when set, the patch applies only if it equals the record's current
    # version (its latest ledger-entry id). A mismatch means another editor moved the record on since
    # this client last read it, so the write is a stale clobber and is rejected 409. Omitted = no check.
    expected_version: int | None = None

    @model_validator(mode="before")
    @classmethod
    def _state_fields(cls, data):
        if isinstance(data, dict) and isinstance(data.get("fields_changed"), dict):
            changed = _canonical_contact(data["fields_changed"], new=_change_new)
            data = {**data, "fields_changed": _require_iso_dates(changed, new=_change_new)}
            if not isinstance(_change_new(changed.get("prices_include_tax", False)), bool):
                raise ValueError(t("tax.err_prices_include_tax_flag"))
        return data


class DocSendBody(BaseModel):
    sent_via: str | None = None
    sent_to: str | None = None
    cc: str | None = None
    bcc: str | None = None
    subject: str | None = None
    message: str | None = None
    idempotency_key: str | None = None


class DocVoidBody(BaseModel):
    reason: str | None = None
    idempotency_key: str | None = None


class DocCloseBody(BaseModel):
    reason: str | None = None
    idempotency_key: str | None = None


class DocReopenBody(BaseModel):
    reason: str | None = None
    idempotency_key: str | None = None


# ── Preview, then confirm ─────────────────────────────────────────────────────
# A write with a preview (``dry_run``) confirms only the preview shown: the preview answers
# with a binding, and the write refuses a binding that differs from what it would write now.
# A stock line action binds the outcome of its preview (outcome_binding): the lines it acts on,
# the lines it leaves and why, what it takes back and what it takes from other invoices, each as
# its confirm words it (OUTCOME_SHOWN), so an edit that changes none of these never refuses it.

# Request fields that never change what a write does; every other field is bound to its preview.
PREVIEW_UNBOUND_FIELDS = frozenset({"idempotency_key", "dry_run", "binding"})


def preview_binding(rows: list[Projection | None], body: BaseModel) -> str:
    """What a preview shows, as one digest: each record the write changes with its version (none:
    a record it makes) and every field of the request that changes what it writes."""
    shown = {"rows": [[row.entity_id, row.version] if row else None for row in rows],
             "request": body.model_dump(mode="json", exclude=set(PREVIEW_UNBOUND_FIELDS))}
    return hashlib.sha256(json.dumps(shown, sort_keys=True).encode()).hexdigest()


def outcome_binding(result: dict) -> str:
    """What a stock line action's preview shows (outcome_shown), as one digest."""
    return hashlib.sha256(json.dumps(outcome_shown(result), sort_keys=True).encode()).hexdigest()


# What each key of a bulk line action's answer means, for the API reference (answers_with).
LINE_ANSWER_KEYS = {
    "acted": "the line ids of the chosen lines it acts on",
    "skipped": "the chosen lines it leaves as they are, each with its number (``line``), name, ``kind`` and ``line_id``",
    "skipped_notice": "the messages saying why it leaves those lines",
    "taken_back": ("the shipped lines whose shipment it reverses, taking their goods back into stock, "
                   "each with its number (``line``), name and ``line_id``"),
    "taken_back_notice": "the message naming those lines",
    "binding": ("this answer as one digest; send it back with the action to have the action refused "
                "(409 ``lines.preview_differs``), changing nothing, if it would now do anything else"),
    "fulfillment_status": "the record's shipping status after the action",
    "fulfilled": ("the items it ships; a preview names only the lots it ships whole, since a part of a lot "
                  "it would carve off has no id until the action runs"),
    "taken_from": ("the other open invoices whose goods it ships, each with the lot's ``sku`` and ``name`` "
                   "as text (null when it has none), ``takes`` (``all``: that invoice can no longer ship the lot; "
                   "``part``: it has less of it to ship), ``lot_id``, ``doc_id`` and ``doc_number``"),
    "reverted": "the items it takes back whole",
    "partially_returned": ("for each line returned in part, the new in-stock item split off, with its "
                           "``item_id``, ``sku`` and ``quantity``"),
    "new_status": "the status the lines are set to",
    "reserved": "the items it holds for this record",
    "released": "the items whose hold it gives back",
    "removed": "the line ids it takes off the invoice",
    "reopened_memos": "the memos the lines go back to",
    "changed": "how many lines it changes",
    "target_doc_id": "the invoice the goods are billed on",
    "draw_id": "the draw's id on the memo",
    "event_id": "the id of the event that records the draw",
    "invoiced": "how many memo lines it bills",
    "memo_ref": "the memo's number",
}


# Every stock line action answers these beside its own keys (_line_action_answer).
_STOCK_ANSWER = ("acted", "skipped", "skipped_notice", "binding")


def answers_with(*keys: str):
    """Add to the decorated endpoint's API reference what each of ``keys`` in its answer means
    (LINE_ANSWER_KEYS). Placed under the route decorator, which reads the reference."""
    def describe(endpoint):
        endpoint.__doc__ = (inspect.cleandoc(endpoint.__doc__ or "") + "\n\nThe answer: "
                            + "; ".join(f"``{k}``: {LINE_ANSWER_KEYS[k]}" for k in keys) + ".")
        return endpoint
    return describe


class MemoTaxRateBody(BaseModel):
    """A tax rate for an issued memo. ``dry_run`` returns the figures it gives with their
    ``binding``; the write sends that binding back and stores only that preview.
    ``idempotency_key`` names one submission: sending it again returns the first result."""
    tax_rate: FiniteFloat = Field(gt=0, le=100)
    dry_run: bool = False
    binding: str | None = None
    idempotency_key: str | None = None

    @model_validator(mode="after")
    def _confirms_a_preview(self):
        if not self.dry_run and self.binding is None:
            raise ValueError("Send the binding of the preview this rate confirms.")
        return self


class DocRevertBody(BaseModel):
    reason: str | None = None
    idempotency_key: str | None = None


class DocUnvoidBody(BaseModel):
    reason: str | None = None
    idempotency_key: str | None = None


class WithheldEntry(BaseModel):
    """Tax the payer kept back from a payment, under one withholding code, with the file of its
    certificate when one is attached to the document."""
    code_id: str
    amount: MoneyFloat
    certificate_file_id: str | None = None


class DocPaymentBody(BaseModel):
    amount: FiniteFloat
    payment_date: str  # ISO date (YYYY-MM-DD), always required
    currency: str | None = None
    method: str | None = None
    reference: str | None = None
    bank_account: str | None = None
    conversion_rate: FiniteFloat | None = None
    source_doc_id: str | None = None
    target_doc_id: str | None = None
    idempotency_key: str | None = None
    # How the payment settles by fund: fund id (or "unrestricted") -> amount in the
    # document's currency, adding up to the payment. Absent: each fund's open share.
    fund_allocation: dict[str, FiniteFloat] | None = None
    # Tax the payer withheld: ``amount`` is the cash, and the payment settles the cash plus
    # every withheld amount (payment_withheld).
    withheld: list[WithheldEntry] | None = None

    _real_date = field_validator("payment_date")(_calendar_date)

    @field_validator("conversion_rate")
    @classmethod
    def _rate_is_usable(cls, v: float | None) -> float | None:
        return _stored_conversion_rate(v)


class _StatedMeasures(BaseModel):
    """The weight and pieces of the goods moving, when the user gives them. Left out they
    are unknown, and so is what the lot they come from or go into measures."""
    weight: FiniteFloat | None = None
    pieces: FiniteFloat | None = None

    _omit_when_absent: ClassVar[tuple[str, ...]] = ("weight", "pieces")

    @model_serializer(mode="wrap")
    def _omit_absent(self, handler):
        # A request that gives none of these serializes as it did before they existed, so a
        # retry of one sent then still matches its earlier run.
        data = handler(self)
        for key in self._omit_when_absent:
            if data.get(key) is None:
                data.pop(key, None)
        return data


class ReceivedItem(_StatedMeasures):
    po_line_index: int = -1  # optional; -1 means not specified (e.g. one-click bill receive)
    source_line_id: str | None = None  # the document line's id; wins over po_line_index
    item_id: str | None = None
    quantity_received: FiniteFloat = Field(gt=0)
    condition: str = "good"
    sku: str | None = None
    name: str | None = None
    cost_price: FiniteFloat | None = None
    receive_as: str | None = None  # taken from the document line when not given
    category: str | None = None
    attributes: dict | None = None

    _omit_when_absent: ClassVar[tuple[str, ...]] = ("source_line_id", "weight", "pieces")


class ReceiveBody(BaseModel):
    location_id: str
    received_items: list[ReceivedItem]
    notes: str | None = None
    idempotency_key: str | None = None


class DocImportRecord(BaseModel):
    entity_id: str
    event_type: str
    data: dict
    source: str
    idempotency_key: str
    source_ts: str | None = None
    source_revision: SourceRevision = None  # a connected company's records only

    _state_fields = field_validator("data", mode="before")(_doc_state_payload)
    _stored_key = field_validator("entity_id")(strip_key)


class DocBatchImportRequest(BaseModel):
    records: list[DocImportRecord] = Field(..., max_length=500)
    upsert: bool = False
    fund_choices: ImportFundChoices | None = None


class FulfillLinesRequest(BaseModel):
    """The lines an action applies to: send ``line_ids`` or ``line_entity_ids``."""
    line_ids: list[str] = Field(default_factory=list, description="The chosen lines, each by its line id.")
    line_entity_ids: list[str] = Field(default_factory=list, description=(
        "The chosen lines, each by the item it binds; each item must be on exactly one line."))
    idempotency_key: str | None = Field(default=None, description=(
        "Names one submission: sending it again returns the first result."))
    # Not part of the request a key names: the preview and the action it confirms share one.
    dry_run: bool = Field(default=False, exclude=True, description=(
        "Answer what the action would do, as the action itself decides it, and change nothing: "
        "the lines it would act on, leave and take back, or the refusal it would give, with its binding."))
    binding: str | None = Field(default=None, exclude=True, description=(
        "The binding of the preview the user confirmed. The action is refused (409 lines.preview_differs), "
        "changing nothing, when it would now act on, leave or take back other lines than that preview said."))

    @field_validator("line_ids", "line_entity_ids")
    @classmethod
    def distinct(cls, v: list[str]) -> list[str]:
        """De-duplicate. An empty line id is kept, so a row sent without one is refused as
        not on the record rather than dropped from the choice unseen."""
        return list(dict.fromkeys(v))


class RevertLinesRequest(FulfillLinesRequest):
    """Revert whole lines, or return part of one. A partial return splits off what comes back
    into stock and leaves the remainder out with the customer, so goods still in their hands
    are never written off as returned."""
    quantities: dict[str, FiniteFloat] | None = Field(default=None, description=(
        "The quantity coming back per chosen line, by its line id (or its item id when lines are chosen by item). "
        "Omitted, or the whole quantity out: it all comes back. A smaller quantity is a partial return."))
    weights: dict[str, FiniteFloat] | None = Field(default=None, description=(
        "The returned lot's weight per line, for a parcel whose quantity does not imply it. "
        "Not stated for a part-returned parcel: unknown on both sides, never guessed."))
    pieces: dict[str, WholeCount] | None = Field(default=None, description=(
        "The returned lot's pieces per line, for a parcel whose quantity does not imply them. "
        "Not stated for a part-returned parcel: unknown on both sides, never guessed."))


class ReserveLinesRequest(FulfillLinesRequest):
    """Set selected lines to a ledger-neutral stock status. Neither status draws stock nor posts
    COGS - that is Set-as-shipped (fulfill-lines)."""
    new_status: Literal["reserved", "available"] = Field(description=(
        "reserved: hold the lines' goods for this record. available: give back what this record holds."))


def _assert_date_order(patch: dict, current: dict | None = None) -> None:
    """Raise 422 if due_date is set and earlier than issue_date.

    Merges patch over current so partial updates are validated against the full
    resulting state, not just the fields being changed.
    """
    merged = {**(current or {}), **patch}
    issue = merged.get("issue_date") or ""
    due = merged.get("due_date") or ""
    if issue and due and due < issue:
        raise HTTPException(
            status_code=422,
            detail=refusal("documents.due_before_issue", "The due date cannot be earlier than the issue date."),
        )


async def _get_doc(session: AsyncSession, company_id, entity_id: str, *, for_update: bool = False) -> Projection:
    # for_update takes the doc row under SELECT ... FOR UPDATE so the lifecycle
    # writers that share it (close, fulfill, send) are mutually exclusive: the
    # loser blocks until the winner commits, then populate_existing forces a fresh
    # read of the just-committed state to validate against. lock_projections takes
    # the company lock first, so every writer takes company, then document, then item rows.
    if for_update:
        row = (await lock_projections(session, company_id, [entity_id])).get(entity_id)
    else:
        row = await session.get(Projection, {"company_id": company_id, "entity_id": entity_id})
    if row is None or row.entity_type != "doc":
        raise HTTPException(status_code=404, detail=catalog_refusal("documents.document_not_found"))
    return row


async def _lock_copied_contacts(session: AsyncSession, company_id, entity_ids) -> dict[str, str]:
    """Lock the contacts that the records about to be copied name, before the records.

    Returns {entity_id: contact_id} as read before the lock; the caller locks the records
    and passes them to _assert_contacts_unchanged.
    """
    named: dict[str, str] = {}
    for eid in entity_ids:
        row = await session.get(Projection, {"company_id": company_id, "entity_id": eid})
        if row is not None:
            named[eid] = (row.state or {}).get("contact_id") or ""
    await lock_contacts(session, company_id, [c for c in named.values() if c])
    return named


def _assert_contacts_unchanged(named: dict[str, str], rows) -> None:
    for row in rows:
        if row is not None and ((row.state or {}).get("contact_id") or "") != named.get(row.entity_id, ""):
            raise HTTPException(
                status_code=409,
                detail=t("documents.err_contact_changed_copy"),
            )


async def _doc_contact_state(session: AsyncSession, company_id, state: dict) -> dict:
    """The state of the contact ``state`` names, empty when it names none or no contact."""
    row = await session.get(Projection, (company_id, state["contact_id"])) if state.get("contact_id") else None
    return (row.state or {}) if row is not None and row.entity_type == "contact" else {}


async def _lock_contact_reference(session: AsyncSession, company_id, contact_id: str) -> Projection | None:
    """Lock the local contact a Document or List is about to reference, and refuse a bad one.

    Documents and Lists deliberately support snapshot/external contact identifiers that do
    not have a local CRM projection (imports and historical records rely on it), so absence
    is valid and returns None. An id that *does* resolve locally must name a live contact.
    The row stays locked until commit, so a concurrent merge or delete (which lock the same
    rows first) cannot retire it underneath the new reference.
    """
    contact = (await lock_contacts(session, company_id, [contact_id])).get(contact_id)
    if contact is None:
        if await session.get(Projection, {"company_id": company_id, "entity_id": contact_id}) is not None:
            raise HTTPException(status_code=422, detail=catalog_refusal("documents.err_contact_not_contact"))
        return None
    if (contact.state or {}).get("deleted"):
        raise HTTPException(
            status_code=422,
            detail=catalog_refusal("documents.err_contact_deleted"),
        )
    return contact


async def _get_docs_for_update(session: AsyncSession, company_id, entity_ids) -> dict[str, Projection]:
    """Lock a set of doc rows FOR UPDATE in one deterministic (entity_id-sorted) batch,
    the multi-doc analogue of _get_doc(for_update=True). A handler that reads several
    docs (create_shipment) must take them all under the lock in sorted order so it can
    never both pass a status check against a stale read and commit after a concurrent
    lifecycle writer changes one - and so two such handlers sharing docs acquire them in
    the same order (no deadlock). populate_existing overwrites any stale identity-map
    copy. The company lock comes first and doc rows before any item rows a caller goes on
    to lock, the global company-document-item ordering. Missing or non-doc ids are the caller's to reject."""
    rows = await lock_projections(session, company_id, entity_ids)
    return {eid: r for eid, r in rows.items() if r.entity_type == "doc"}


async def _get_doc_with_link(session: AsyncSession, company_id, entity_id: str,
                             linked_id: str | None) -> Projection:
    """Lock related documents in canonical order before changing either one."""
    if not linked_id or linked_id == entity_id:
        return await _get_doc(session, company_id, entity_id, for_update=True)
    rows = await _get_docs_for_update(session, company_id, {entity_id, linked_id})
    if entity_id not in rows or linked_id not in rows:
        raise HTTPException(status_code=404, detail=t("documents.document_not_found"))
    return rows[entity_id]


def _reject_if_closed(state: dict, action: str) -> None:
    """Guard a mutation against a closed memo. A closed memo is settled paperwork:
    payment reversals (refund / void / delete) recompute its status through their
    reducers, so applying one to a closed memo silently un-closes it. The user must
    Reopen it first, which is the way back the message names. Called under the doc-row
    lock so the status read here is the committed one, not a stale pre-lock value. A
    credit note closed because its invoice is void is refused by refuse_on_void_invoice."""
    if state.get("status") == "closed" and state.get("doc_type") == "memo":
        raise HTTPException(status_code=409, detail=refusal(
            "docs.closed_memo_reopen_first", f"This memo is closed. Reopen it first, then {action}."))


def _line_item_brief(line_items: list[dict], eids) -> list[dict]:
    """Brief [{item_id, sku, quantity}] for the given line entity_ids, sourced from the doc
    lines, so fulfillment/reversal events name the items (sku x qty) for the activity feed."""
    by_id: dict[str, dict] = {}
    for li in line_items:
        lid = li.get("entity_id") or li.get("item_id")
        if lid:
            by_id[lid] = li
    out: list[dict] = []
    for e in eids:
        li = by_id.get(e, {})
        out.append({"item_id": e, "sku": line_label(li), "quantity": li.get("quantity")})
    return out


async def _get_unit_map(session: AsyncSession, company_id: str) -> dict[str, dict]:
    """Name-keyed company units, read under the company lock (get_company_units) so line
    quantities are validated against the committed precision."""
    return build_unit_map(await get_company_units(session, company_id))


async def _get_item_sell_by_map(session: AsyncSession, company_id: str) -> dict[str, str]:
    """Return a SKU -> sell_by mapping for all inventory items in the company.

    Used to resolve sell_by when it is not present on a document line item.
    """
    rows = (
        await session.execute(
            select(Projection).where(
                Projection.company_id == company_id,
                Projection.entity_type == "item",
            )
        )
    ).scalars().all()
    result: dict[str, str] = {}
    for row in rows:
        sku = row.state.get("sku")
        sell_by = row.state.get("sell_by")
        if sku and sell_by:
            result[sku] = sell_by
    return result


async def _line_sell_by_map(
    session: AsyncSession, company_id: str, line_items: list[dict]
) -> dict[str, str | None]:
    """Resolve sell_by for exactly the items the submitted lines link to.

    Keyed by the line's authoritative item id (line_item_id), never by SKU: two
    distinct lots can share a SKU string and a free-text line has none, so a
    SKU key mis-attributes a unit. Fetches only the linked ids in one bounded
    query (mirrors the id-scoped pattern in assert_document_item_uniqueness),
    never the whole inventory.

    Returns every id that RESOLVES to a real item projection (its value may be
    None when the item carries no sell_by), so a caller can distinguish a linked
    id that resolves-but-has-no-unit from one that resolves to no item at all.
    An id absent from the result did not resolve to any item.
    """
    ids = {line_item_id(li) for li in line_items if isinstance(li, dict)}
    ids.discard(None)
    if not ids:
        return {}
    rows = (
        await session.execute(
            select(Projection).where(
                Projection.company_id == company_id,
                Projection.entity_type == "item",
                Projection.entity_id.in_(ids),
            )
        )
    ).scalars().all()
    return {row.entity_id: row.state.get("sell_by") for row in rows}


def _check_line_quantity(
    qty_raw,
    sell_by: str | None,
    unit_map: dict[str, dict],
    *,
    require_positive: bool,
    label: str,
) -> None:
    """The shared per-line quantity gate used by every List and document writer.

    Applies its own type/finiteness gate first, independent of sell_by: a None, a
    bool, a value that does not coerce to float, or a non-finite float (NaN/inf) is
    rejected 422 naming the offending line. This own gate is required because
    validate_line_quantity skips entirely when sell_by is absent/unknown/service,
    and its positive check only rejects qty <= 0, so NaN and True slip past it. Only
    when a sell_by resolves is the positive/decimal check delegated to
    validate_line_quantity. A numeric 0 is a legitimate value and is not rejected by
    the finiteness gate; the per-unit rule decides it (audit lists pass
    require_positive=False so a real zero on-hand count is allowed).
    """
    if qty_raw is None or isinstance(qty_raw, bool):
        raise HTTPException(status_code=422, detail=catalog_refusal("documents.err_qty_required", label=label))
    from celerp.schemas.numbers import _as_typed
    try:
        qty = float(_as_typed(qty_raw))
    except (TypeError, ValueError):
        raise HTTPException(status_code=422, detail=catalog_refusal("documents.err_qty_not_number", label=label, qty=qty_raw))
    if not math.isfinite(qty):
        raise HTTPException(status_code=422, detail=catalog_refusal("documents.err_qty_not_finite", label=label, qty=qty_raw))
    validate_line_quantity(qty, sell_by, unit_map, label=label, require_positive=require_positive)


def _reject_line_attributes(line_items: list) -> None:
    """A line's attributes become the received lot's (see receive), so a line naming a field
    only the app writes is refused when it is written, as every item writer refuses it."""
    for li in line_items:
        attributes = li.get("attributes") if isinstance(li, dict) else getattr(li, "attributes", None)
        if attributes:
            reject_system_item_fields({"attributes": attributes})


async def _validate_document_line_quantities(
    line_items: list[dict], session: AsyncSession, company_id: str, *, require_positive: bool = True
) -> None:
    """Reject malformed document line quantities at the function boundary before a write.

    Documents preserve the unit captured on the line at the time it was added, so the
    submitted sell_by wins and the linked item's stored unit is only a fallback when the
    line carries none. Delegates each line to the shared _check_line_quantity gate. An
    unlinked / free-text line (no id, no line-supplied sell_by) gets only the finiteness
    gate.
    """
    if not line_items:
        return
    unit_map = await _get_unit_map(session, company_id)
    id_sell_by = await _line_sell_by_map(session, company_id, line_items)
    for li in line_items:
        if not isinstance(li, dict):
            continue
        label = li.get("name") or li.get("sku") or "Line item"
        resolved_sell_by = li.get("sell_by") or id_sell_by.get(line_item_id(li))
        _check_line_quantity(
            li.get("quantity"), resolved_sell_by, unit_map,
            require_positive=require_positive, label=label,
        )


async def _validate_list_line_quantities(
    line_items: list[dict], session: AsyncSession, company_id: str, *, require_positive: bool = True,
    stored: list | None = None,
) -> None:
    """Reject malformed List line quantities at the function boundary before a write.

    A List line linked by item_id takes the item's STORED unit, never the submitted one:
    a stocked piece cannot be smuggled past the positive/decimal rule by submitting a
    service unit. A linked item_id that resolves to no real item is rejected 422 by
    linked_items (the rule every line writer shares) rather than silently dropping to the
    free-text finiteness gate. ``stored`` is the stored lines these replace: as many lines
    per id as they held are carried forward even when the item has since gone, and such a
    line, having no stored unit, is checked as submitted.
    Delegates each line to the shared _check_line_quantity gate; an unlinked / free-text
    line (no id) uses its own submitted sell_by.
    """
    if not line_items:
        return
    unit_map = await _get_unit_map(session, company_id)
    items = await linked_items(session, company_id, line_items, known=line_id_counts(stored))
    for li in line_items:
        if not isinstance(li, dict):
            continue
        label = li.get("name") or li.get("sku") or "Line item"
        lid = line_item_id(li)
        if lid in items:
            # Linked line: the stored unit governs; a submitted sell_by is ignored.
            resolved_sell_by = items[lid].state.get("sell_by")
        else:
            resolved_sell_by = li.get("sell_by")
        _check_line_quantity(
            li.get("quantity"), resolved_sell_by, unit_map,
            require_positive=require_positive, label=label,
        )


async def _catalog_unit_price(session: AsyncSession, company_id, line: dict, price_config) -> float:
    """The base-list catalog price for a document line's item, or 0.0 if unknown.

    Resolved server side the same way a scanned line is priced (flatten then
    resolve against the base price list), so the price a line "should" carry is
    computed identically to how it was stamped when added.
    """
    from celerp_inventory.routes import flatten_item

    item_id = line.get("item_id") or line.get("entity_id")
    proj = None
    if item_id:
        proj = await session.get(Projection, {"company_id": company_id, "entity_id": item_id})
    if proj is None and line.get("sku"):
        proj = (
            await session.execute(
                select(Projection).where(
                    Projection.company_id == company_id,
                    Projection.entity_type == "item",
                    Projection.state["sku"].as_string() == line["sku"],
                )
            )
        ).scalars().first()
    if proj is None or not proj.state:
        return 0.0
    _lists, base_name, _currency = price_config
    return resolve_price(flatten_item(proj.state, proj.entity_id, price_config=price_config), base_name)


def _is_own_price(price: float, reference: float) -> bool:
    """Whether a line's unit price is one the caller chose, not its reference price."""
    return abs(price - reference) > 1e-6


async def _own_price_lines(session: AsyncSession, company_id, sent_lines: list[dict]) -> frozenset[int]:
    """The positions of a create's lines sent with a price that is not the item's catalog price.
    The price list of the contact named with them does not replace those prices."""
    price_config = await get_price_config(session, company_id)
    prices = [to_float(line.get("unit_price"), tolerant=True) for line in sent_lines]
    return frozenset([
        i for i, (line, price) in enumerate(zip(sent_lines, prices))
        if price is not None and _is_own_price(
            price, await _catalog_unit_price(session, company_id, line, price_config))])


async def _assert_sales_line_price_permission(
    session: AsyncSession,
    company_id,
    settings: dict,
    role: str,
    incoming_lines: list[dict],
    stored_by_idx: dict[int, dict] | None,
) -> None:
    """Reject a sales-document or quotation price change without set_sales_doc_prices.

    Callers apply it only to sales-priced documents (SALES_PRICED_DOC_TYPES) and
    money lists (is_money_list); purchase-side prices are never gated by it.

    A line's unit_price is an override when it differs from its reference price: the
    stored line at the same index when editing an existing document, otherwise the
    item's catalog price. A line with no catalog reference (no item, or an unknown
    one) treats any non-zero unit_price as an override. Lines that leave the price at
    its reference save regardless of the permission, so quantity-only edits are never
    blocked. Settings are read once per request, so a stale page is still denied at
    save time.
    """
    if role_has_permission(settings, role, "set_sales_doc_prices"):
        return
    price_config = None
    for idx, line in enumerate(incoming_lines):
        incoming = to_float(line.get("unit_price"), tolerant=True)
        if incoming is None:
            continue
        stored = (stored_by_idx or {}).get(idx)
        if stored is not None:
            reference = to_float(stored.get("unit_price"), tolerant=True) or 0.0
        else:
            if price_config is None:
                price_config = await get_price_config(session, company_id)
            reference = await _catalog_unit_price(session, company_id, line, price_config)
        if _is_own_price(incoming, reference):
            assert_role_permission(settings, role, "set_sales_doc_prices")


@dataclass
class DocListFilters:
    """Every filter the document list accepts, as one query-parameter dependency, so the list and
    its CSV export read the same filters and can never drift apart."""

    doc_type: str | None = None
    status: str | None = None
    status_in: str | None = None
    exclude_status: str | None = None
    date_from: str | None = None
    date_to: str | None = None
    due_from: str | None = None
    due_to: str | None = None
    q: str | None = None
    contact_id: str | None = None
    currency: str | None = None
    overdue_only: bool = False
    awaiting_only: bool = False
    paid_only: bool = False
    all_issued: bool = False
    unfulfilled_only: bool = False
    not_restocked: bool = False
    not_stocked: bool = False
    converted_to_type: str | None = None
    accounting_sync: Literal["excluded", "included"] | None = None
    fund_choice: Literal["needed"] | None = None
    ids: str | None = None
    sort: str | None = None
    dir: str = "desc"


# Sort keys the list accepts, mapped to the state field they order by. "updated" orders by the
# projection's updated_at column, which the rows expose as _updated_at.
_DOC_SORT_FIELDS = {
    "number": "doc_number",
    "type": "doc_type",
    "contact": "contact_name",
    "date": "issue_date",
    "due": "due_date",
    "total": "total",
    "outstanding": "amount_outstanding",
    "status": "status",
    "updated": "_updated_at",
}
_DOC_AMOUNTS = ("total", "amount_outstanding", "amount_paid")
"""A document's summed amounts: an open credit carries the first two, an invoice all three."""
_DOC_NUMERIC_SORT_FIELDS = frozenset(_DOC_AMOUNTS[:2])


def _created_business_day(tz: str):
    """The business day, in the company timezone ``tz`` (an IANA name), the projection was
    created on, as YYYY-MM-DD: the date a record stored without an issue_date is shown by."""
    return _func.to_char(_func.timezone(tz, Projection.created_at), "YYYY-MM-DD")


async def _company_tz(session: AsyncSession, company_id) -> str:
    """The company's business timezone name, for ``_created_business_day``."""
    return (await company_timezone(session, company_id)).key


def _doc_issue_date(tz: str):
    """A document's effective issue date: its own issue_date, else the business day it was
    created (``_created_business_day``). A document made without one (an import, or a conversion
    before issue dates were set) is shown, windowed, sorted and exported by that one date, as
    _list_sort_date does for lists."""
    issue = _func.nullif(_func.substr(Projection.state["issue_date"].as_string(), 1, 10), "")
    return _func.coalesce(issue, _created_business_day(tz))


def _doc_sql_where(company_id: str, f: DocListFilters, tz: str) -> list:
    """The SQL WHERE for ``f`` (company scope included): every filter the DB can evaluate. The
    flag filters (``_doc_flag_rules``) are not here; they run row by row (``_doc_filter``), and
    ``_doc_list_filter`` pairs the two."""
    id_list = [x.strip() for x in f.ids.split(",") if x.strip()] if f.ids else []
    if len(id_list) > MAX_IDS_FILTER:
        raise HTTPException(status_code=422, detail=catalog_refusal("documents.err_too_many_ids", max=MAX_IDS_FILTER))
    base_where = [
        Projection.company_id == company_id,
        Projection.entity_type == "doc",
    ]
    if f.doc_type:
        base_where.append(Projection.state["doc_type"].as_string() == f.doc_type)
    if f.status:
        base_where.append(Projection.state["status"].as_string() == f.status)
    if f.status_in:
        _allowed = set(f.status_in.split(","))
        base_where.append(Projection.state["status"].as_string().in_(_allowed))
    if f.exclude_status:
        base_where.append(Projection.state["status"].as_string() != f.exclude_status)
    if f.all_issued:
        base_where.append(Projection.state["status"].as_string().notin_((DRAFT, VOID)))
    if f.converted_to_type:
        base_where.append(Projection.state["converted_to_type"].as_string() == f.converted_to_type)
    if f.contact_id:
        base_where.append(Projection.state["contact_id"].as_string() == f.contact_id)
    if f.currency:
        base_where.append(Projection.state["currency"].as_string() == f.currency)
    if f.accounting_sync:
        excluded = Projection.state["accounting_sync_excluded"].as_boolean()
        base_where.append(excluded.is_(True) if f.accounting_sync == "excluded"
                          else excluded.is_not(True))
    if id_list:
        base_where.append(Projection.entity_id.in_(id_list))
    if f.date_from:
        base_where.append(_doc_issue_date(tz) >= f.date_from)
    if f.date_to:
        base_where.append(_doc_issue_date(tz) <= f.date_to)
    if f.due_from:
        base_where.append(Projection.state["due_date"].as_string() >= f.due_from)
    if f.due_to:
        base_where.append(Projection.state["due_date"].as_string() <= f.due_to)
    _q_clause = doc_q_clause(f.q)
    if _q_clause is not None:
        base_where.append(_q_clause)
    return base_where


def _doc_sort_field(f: DocListFilters) -> str:
    """The state field ``f.sort``/``f.dir`` order by, or a 422 naming the accepted values."""
    if f.dir not in ("asc", "desc"):
        raise HTTPException(status_code=422, detail=catalog_refusal("documents.err_sort_dir"))
    if f.sort is None:
        return "issue_date"
    field = _DOC_SORT_FIELDS.get(f.sort)
    if field is None:
        raise HTTPException(status_code=422, detail=catalog_refusal("documents.err_sort_unknown", sort=f.sort))
    return field


_SQL_NUMBER_PATTERN = r"^[+-]?([0-9]+[.]?[0-9]*|[.][0-9]+)([eE][+-]?[0-9]+)?$"


def _sql_number(expr):
    """``expr`` (json text) as NUMERIC, or NULL when it is not a number. Imported and hand-edited
    documents can hold text such as "N/A" in an amount field; a plain cast fails the whole query on
    one such row, where this treats that row's amount as missing."""
    return _sa.case((expr.op("~")(_SQL_NUMBER_PATTERN), _sa.cast(expr, _sa.Numeric)), else_=None)


def _doc_sql_order(field: str, descending: bool, tz: str) -> list:
    """ORDER BY for a sort field, with the unique entity_id tiebreak so the sort is a TOTAL order.
    Without it, rows sharing a value come back in an arbitrary order that differs between the
    per-page queries, so a row on a page boundary can be skipped (or duplicated) by OFFSET."""
    if field == "_updated_at":
        expr = Projection.updated_at
    elif field == "issue_date":
        expr = _doc_issue_date(tz)
    elif field == "contact_name":
        expr = party_name_sql()
    else:
        values = [
            _func.nullif(Projection.state[k].as_string(), "")
            for k in (field, *DOC_FIELD_FALLBACKS.get(field, ()))
        ]
        expr = _func.coalesce(*values) if len(values) > 1 else values[0]
        if field in _DOC_NUMERIC_SORT_FIELDS:
            expr = _sql_number(expr)
    if descending:
        return [expr.desc().nulls_last(), Projection.entity_id.desc()]
    return [expr.asc().nulls_first(), Projection.entity_id.asc()]


def _doc_display(state: dict) -> dict:
    """``state`` with each displayed field filled from its older keys (``doc_value``). The sort
    orders by the same keys, so the order on the page is the order of what the page shows."""
    return state | {field: doc_value(state, field) for field in DOC_FIELD_FALLBACKS}


def _doc_row(r: Projection, contact_name: str | None, issue_date: str | None) -> dict:
    """The list row for a document, before shown_state: its displayed state (``_doc_display``)
    with ``id``, ``_updated_at`` and the ``contact_name`` the list shows (``party_name_sql``). A
    document with no issue_date shows ``issue_date``, the ``_doc_issue_date`` it is windowed and
    sorted by."""
    row = r.state | {"id": r.entity_id, "_updated_at": r.updated_at.isoformat() if r.updated_at else None,
                     "contact_name": contact_name}
    if not row.get("issue_date") and issue_date:
        row["issue_date"] = issue_date
    return _doc_display(row)


# The state keys the row-by-row filters of ``_doc_filter`` read, before display fallbacks.
_DOC_FILTER_KEYS = ("doc_type", "status", "due_date", "amount_outstanding", "total", "fulfillment_status", "return_received_items", "received_items",
                    "line_items", "receipt_unknown")


def _doc_flag_rules(today: str) -> dict[str, Callable[[dict], bool]]:
    """The rule each flag filter of the list selects a displayed row (``_doc_display``) by, on
    ``today``. The list applies it (``_doc_filter``) and the summary counts it (``_doc_summary``)
    with the same function, so a status card linked through a flag counts the rows it opens."""
    def issued(x: dict) -> bool:
        return x.get("status") not in (DRAFT, VOID)

    return {
        "overdue_only": lambda x: is_overdue_document(x, today),
        "awaiting_only": lambda x: is_awaiting_payment(x.get("doc_type"), x.get("status")),
        "paid_only": is_paid_document,
        "unfulfilled_only": lambda x: issued(x) and x.get("status") != CLOSED and x.get("fulfillment_status") != "fulfilled",
        "not_restocked": lambda x: issued(x) and not (x.get("return_received_items") or []),
        "not_stocked": lambda x: issued(x) and awaits_stock(x),
    }


def awaits_stock(doc: dict) -> bool:
    """True when a purchase document has stock lines and nothing of them came in: no receipt of
    its own, and not an imported bill whose receipt its source never recorded (it reads Receipt
    unknown instead). A bill of expenses only (rent, power) brings in no stock to receive."""
    return (any(line_receive_kind(li) == "stock" for li in doc.get("line_items") or [])
            and not (doc.get("received_items") or []) and not doc.get("receipt_unknown"))


# Each flag filter's summary figures: the count key, and the total (key, field) its issued
# invoices, or bills on a list of bills, add to, or None.
_DOC_FLAG_FIGURES: dict[str, tuple[str, tuple[str, str] | None]] = {
    "overdue_only": ("overdue_count", ("overdue", "amount_outstanding")),
    "awaiting_only": ("awaiting_payment_count", ("awaiting_payment", "amount_outstanding")),
    "paid_only": ("paid_count", ("paid", "total")),
    "unfulfilled_only": ("unfulfilled_count", ("unfulfilled", "total")),
    "not_restocked": ("not_restocked_count", None),
    "not_stocked": ("not_stocked_count", None),
}
_DOC_FLAGS = tuple(_DOC_FLAG_FIGURES)


async def _doc_filter(session: AsyncSession, company_id: str, f: DocListFilters):
    """The flag filters set on ``f`` (``_doc_flag_rules``) as one predicate over displayed rows,
    or None when none is set and every filter is in the SQL WHERE. The company's day is read only
    when a filter is set."""
    flags = [flag for flag in _DOC_FLAGS if getattr(f, flag)]
    if not flags:
        return None
    rules = _doc_flag_rules((await company_today(session, company_id)).isoformat())
    checks = [rules[flag] for flag in flags]
    return lambda x: all(c(x) for c in checks)


async def _doc_list_filter(session: AsyncSession, company_id: str, f: DocListFilters, tz: str):
    """The list's filter step for ``f``: its SQL WHERE (``_doc_sql_where``) and the row-by-row
    predicate over displayed rows (``_doc_filter``, None when no such filter is set). The list,
    its CSV export and its summary all select their rows through this, so they cannot drift.
    ``fund_choice=needed`` keeps the documents waiting for a fund choice (outside_waiting)."""
    where = _doc_sql_where(company_id, f, tz)
    if f.fund_choice == "needed":
        where.append(Projection.entity_id.in_((await outside_waiting(session, company_id))["documents"]))
    return where, await _doc_filter(session, company_id, f)


# The filters the status cards split the list by. The cards count the set the other filters
# select; the summary's own figures count the rows the list shows, every filter applied.
# An ids batch is split too: a card link keeps search, contact and dates only, so a card counts
# the rows its link lands on.
_DOC_SPLIT_FILTERS = ("status", "status_in", "exclude_status", "all_issued", *_DOC_FLAGS, "converted_to_type", "ids")
_DOC_FILTER_DEFAULTS = {fl.name: fl.default for fl in _dc_fields(DocListFilters)}


def _doc_base_amounts(state: dict, fields: tuple[str, ...], base_currency: str) -> dict[str, Decimal] | None:
    """``fields`` of a document (``doc_value``; missing is 0, and ``amount_outstanding`` is what
    it still owes, ``outstanding_balance``) in the company currency, each rounded at its
    precision, or None when the document cannot be valued there: its exchange rate is unknown or
    invalid (``doc_rate``), or an amount is not a number. None is never counted as 0 or at a rate
    of 1."""
    try:
        rate = doc_rate(state, base_currency)
        if rate is None:
            return None
        amounts = {
            f: outstanding_balance(state) if f == "amount_outstanding" else to_decimal(doc_value(state, f) or 0)
            for f in fields
        }
    except (ArithmeticError, TypeError, ValueError):
        return None
    if not all(a is not None and a.is_finite() for a in amounts.values()):
        return None
    return {f: round_money(a * rate, base_currency) for f, a in amounts.items()}


# The statuses in which a document takes a payment (apply_doc_payment).
PAYABLE_STATUSES = frozenset({"sent", "final", "partial", "paid", "received", "partially_received",
                              "partial_returned", "returned", "awaiting_payment"})


def not_payable(state: dict) -> dict:
    """The refusal of a payment on a document whose status takes none: a draft is issued
    first, a void document unvoided first."""
    number = str(state.get("doc_number") or state.get("ref_id") or "")
    status = str(state.get("status") or "draft")
    if status in UNISSUED_STATUSES:
        return refusal("docs.payment_not_issued",
                       f"Document {number} is {status}, so it cannot take a payment. Payments are recorded on "
                       f"issued documents: finalize a draft, or unvoid a void document, first.",
                       number=number, status=status)
    return refusal("docs.payment_status_refused",
                   f"Document {number} is {status}, so it cannot take a payment.", number=number, status=status)


def _payable_balance(state: dict) -> Decimal:
    """What a document still owes (``outstanding_balance``) at its currency's precision, for a
    payment, credit or refund to be checked against; 409 when the recorded balance is not a
    number."""
    balance = outstanding_balance(state)
    if balance is None:
        raise HTTPException(status_code=409, detail=catalog_refusal("documents.err_balance_damaged"))
    return round_money(balance, str(state.get("currency") or "USD").upper())


async def query_docs(session: AsyncSession, company_id: str, f: DocListFilters, *, limit: int | None, offset: int = 0,
                     settings: dict | None, role: str | None) -> dict:
    """The filtered, sorted document list (newest first unless ``sort``/``dir`` say otherwise):
    ``{"items", "total"}`` where items carry ``id``, each as ``role`` reads it (shown_state).
    ``limit=None`` returns every matching row; the index passes its page."""
    # Every single-field filter is in the SQL WHERE. The multi-field filters (``_doc_filter``) run
    # in Python over the SQL-ordered rows, so both paths share one ORDER BY.
    tz = await _company_tz(session, company_id)
    base_where, keep = await _doc_list_filter(session, company_id, f, tz)
    order_by = _doc_sql_order(_doc_sort_field(f), f.dir == "desc", tz)
    row_cols = (Projection, party_name_sql(), _doc_issue_date(tz))

    if keep is not None:
        rows = (await session.execute(select(*row_cols).where(*base_where).order_by(*order_by))).all()
        out = [x for x in (_doc_row(*row) for row in rows) if keep(x)]
        total = len(out)
        if offset:
            out = out[offset:]
        if limit is not None:
            out = out[:limit]
        return {"items": [shown_state(x, settings, role) for x in out], "total": total}

    # Fast path: all filters in SQL - use COUNT + paginated SELECT.
    count_q = select(_func.count()).select_from(Projection).where(*base_where)
    total = (await session.execute(count_q)).scalar_one()

    list_q = (
        select(*row_cols)
        .where(*base_where)
        .order_by(*order_by)
        .offset(offset)
    )
    if limit is not None:
        list_q = list_q.limit(limit)

    rows = (await session.execute(list_q)).all()
    return {"items": [shown_state(_doc_row(*row), settings, role) for row in rows], "total": total}


@router.get("", summary="Find sales and purchasing documents by type, status, contact, date or text, such as unpaid invoices or overdue bills.", dependencies=[require_permission("view_documents")], openapi_extra={"x-celerp-agent": True, "x-celerp-agent-result-permissions": ["view_inventory_costs"]})
async def list_docs(
    filters: DocListFilters = Depends(),
    limit: int | None = None,
    offset: int = 0,
    company_id: str = Depends(get_current_company_id),
    role: str = Depends(get_current_role),
    settings: dict = Depends(get_current_company_settings),
    session: AsyncSession = Depends(get_session),
) -> dict:
    return await query_docs(session, company_id, filters, limit=limit, offset=offset, settings=settings, role=role)


async def _ids_numbered(session: AsyncSession, company_id, kind: Literal["doc", "list"], number: str,
                        doc_type: str | None = None, contact: str | None = None) -> list[str]:
    """Every Document (of doc_type and naming contact (of_contact), when given) or List whose number is ``number``, both compared
    in their canonical form as numbering compares them. A blank number is no number and
    names no record, as free_number reads it."""
    number = strip_number(number)
    if not number:
        return []
    wanted = canonical_number(_sa.literal(number, _sa.Text))
    numbers = (NUMBER_KEPT, NUMBER_SHOWN) if kind == "doc" else (NUMBER_SHOWN,)
    query = select(Projection.entity_id).where(
        Projection.company_id == company_id,
        Projection.entity_type == kind,
        _sa.or_(*(n == wanted for n in numbers)),
    )
    if doc_type:
        query = query.where(Projection.state["doc_type"].as_string() == doc_type)
    if contact:
        query = query.where(of_contact(contact))
    return sorted((await session.execute(query)).scalars().all())


async def free_import_numbers(session: AsyncSession, company_id, entity_id: str, data: dict, *,
                              doc_type: str | None = None) -> dict:
    """``data`` of an imported Document or List with each number it holds (NUMBER_FIELDS) as
    require_number_free returns it, once each one, and the number its storage key ``entity_id``
    holds (key_number), is free; a blank number is stored as empty. The key comes with its number
    stripped (DocImportRecord, strip_key) and is one identity across the company, so its number
    is checked against every record, whatever its type."""
    data = dict(data)
    for field in set(NUMBER_FIELDS) & data.keys():
        data[field] = await free_number(session, company_id, data[field], doc_type=doc_type,
                                        contact=data.get("contact_name"))
    await free_number(session, company_id,
                      (await session.execute(select(key_number(_sa.literal(entity_id, _sa.Text))))).scalar_one())
    return data


async def free_patched_numbers(session: AsyncSession, company_id, entity_id: str, fields_changed: dict) -> None:
    """Give each number ``fields_changed`` sets on the record ``entity_id`` (NUMBER_FIELDS) as
    free_number returns it, refused while another record holds it."""
    for field in set(NUMBER_FIELDS) & fields_changed.keys():
        fields_changed[field] = {**fields_changed[field], "new": await free_number(
            session, company_id, fields_changed[field].get("new"), exclude_entity_id=entity_id)}


@router.get("/numbered", dependencies=[require_permission("view_documents")], openapi_extra={"x-celerp-agent": True}, summary="Find the documents that carry exactly one document number.")
async def docs_numbered(
    number: str = Query(min_length=1),
    doc_type: str | None = None,
    contact: str | None = Query(None, description="Only documents of the contact with this name."),
    company_id: str = Depends(get_current_company_id),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """The ids of the documents numbered exactly ``number``, those of ``contact`` when given."""
    return {"ids": await _ids_numbered(session, company_id, "doc", number, doc_type, contact)}


@router.get("/summary", summary="Count and total the documents that match the document list filters, such as how much is unpaid or overdue.", dependencies=[require_permission("view_documents")], openapi_extra={"x-celerp-agent": True})
async def get_doc_summary(
    filters: DocListFilters = Depends(),
    company_id: str = Depends(get_current_company_id),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Counts and totals for the document list. The figures count the rows the list shows for
    the same filters (``_doc_list_filter``); ``cards`` holds the same figures for the set the
    status cards split, which is those filters without the ones the cards split by
    (``_DOC_SPLIT_FILTERS``). One read of the rows serves both.

    Totals are in the company currency (``_doc_base_amounts``). A document that cannot be valued
    there is left out of every total and counted in ``unvalued_count`` (and, when it is an issued
    invoice, in ``invoice_unvalued_count``). ``open_credit_total`` is
    what the open credit notes and supplier credit notes still have to apply or refund
    (``is_open_credit``, the rule the aging reports net them by). ``total_by_status`` totals the
    documents of every type by status. The issued, awaiting, overdue and paid totals are the bills'
    on a list of bills and the invoices' on any other, so the two sides are never added; the ``ar_``
    figures are the invoices' only. A sort the list refuses is refused here too."""
    _doc_sort_field(filters)
    today = (await company_today(session, company_id)).isoformat()
    company = await session.get(Company, company_id)
    base_currency = (company.settings or {}).get("currency", "USD") if company else "USD"
    cards_f = _dc_replace(filters, **{k: _DOC_FILTER_DEFAULTS[k] for k in _DOC_SPLIT_FILTERS})
    tz = await _company_tz(session, company_id)
    where, keep = await _doc_list_filter(session, company_id, filters, tz)
    card_where, card_keep = await _doc_list_filter(session, company_id, cards_f, tz)
    rows = (await session.execute(
        select(Projection.state, _sa.and_(*where).label("listed")).where(*card_where))).all()

    def kept(state: dict, test) -> bool:
        return test is None or test(_doc_display(state))

    owed_type = "bill" if filters.doc_type == "bill" else "invoice"
    summary = _doc_summary([s for s, listed in rows if listed and kept(s, keep)], today, base_currency, owed_type)
    if cards_f == filters:
        return summary | {"cards": summary}
    return summary | {"cards": _doc_summary([s for s, _l in rows if kept(s, card_keep)], today, base_currency, owed_type)}


def _doc_summary(states: list[dict], today: str, base_currency: str, owed_type: str) -> dict:
    """The counts and totals of ``get_doc_summary`` over the documents ``states``, the payment
    totals over those of type ``owed_type`` (invoice or bill)."""
    totals = dict.fromkeys((
        "issued", "issued_paid", "issued_outstanding", "awaiting_payment", "overdue", "paid", "sent",
        "draft", "void", "unfulfilled", "open_credit",
    ), Decimal(0))
    count_by_status: dict[str, int] = {}
    total_by_status: dict[str, Decimal] = {}
    rules = _doc_flag_rules(today)
    flag_counts = dict.fromkeys(rules, 0)
    invoice_count = 0
    unvalued_count = 0
    invoice_unvalued_count = 0

    def add(key: str, amounts: dict[str, Decimal] | None, field: str) -> None:
        if amounts is not None:
            totals[key] = money_total((totals[key], amounts[field]))

    for state in states:
        st = state.get("status", "")
        count_by_status[st] = count_by_status.get(st, 0) + 1
        dt = state.get("doc_type")
        open_credit = dt != "invoice" and st not in ("void", "draft") and is_open_credit(state)
        amounts = _doc_base_amounts(state, _DOC_AMOUNTS[:3 if dt == owed_type else 2 if open_credit else 1], base_currency)
        total_by_status.setdefault(st, Decimal(0))
        if amounts is None:
            unvalued_count += 1
        else:
            total_by_status[st] = money_total((total_by_status[st], amounts["total"]))
        shown = _doc_display(state)
        for flag, rule in rules.items():
            if rule(shown):
                flag_counts[flag] += 1
                money = _DOC_FLAG_FIGURES[flag][1]
                if money and dt == owed_type:
                    add(money[0], amounts, money[1])
        if dt == owed_type:
            if st == "draft":
                add("draft", amounts, "total")
                continue
            if st == "void":
                add("void", amounts, "total")
                continue
            if dt == "invoice":
                invoice_count += 1
                invoice_unvalued_count += amounts is None
            add("issued", amounts, "total")
            add("issued_paid", amounts, "amount_paid")
            add("issued_outstanding", amounts, "amount_outstanding")
            if st == "sent":
                add("sent", amounts, "amount_outstanding")
        elif st not in ("void", "draft"):
            if open_credit:
                add("open_credit", amounts, "amount_outstanding")
    money = {k: money_text(v, base_currency) for k, v in totals.items()}
    receivable = money if owed_type == "invoice" else dict.fromkeys(money, money_text(Decimal(0), base_currency))
    draft_count = count_by_status.get("draft", 0)
    total_rows = sum(count_by_status.values())
    live_count = total_rows - draft_count
    all_issued_count = live_count - count_by_status.get("void", 0)
    return {
        "total_count": live_count,
        "draft_count": draft_count,
        "non_void_count": sum(v for k, v in count_by_status.items() if k not in ("void", "draft")),
        "all_issued_count": all_issued_count,
        "all_issued_total": money["issued"],
        "issued_paid_total": money["issued_paid"],
        **{count_key: flag_counts[flag] for flag, (count_key, _money) in _DOC_FLAG_FIGURES.items()},
        "awaiting_payment_total": money["awaiting_payment"],
        "overdue_total": money["overdue"],
        "paid_total": money["paid"],
        "sent_total": money["sent"],
        "draft_total": money["draft"],
        "void_total": money["void"],
        "ar_total": receivable["issued"],
        "ar_paid": receivable["issued_paid"],
        "ar_outstanding": receivable["issued_outstanding"],
        "invoice_count": invoice_count,
        "unfulfilled_total": money["unfulfilled"],
        "unvalued_count": unvalued_count,
        "invoice_unvalued_count": invoice_unvalued_count,
        "open_credit_total": money["open_credit"],
        "count_by_status": count_by_status,
        "total_by_status": {k: money_text(v, base_currency) for k, v in total_by_status.items()},
    }



# ---------------------------------------------------------------------------
# Document numbering sequences (must be before /{entity_id} catch-all)
# ---------------------------------------------------------------------------


class SequencePatch(BaseModel):
    model_config = {"extra": "forbid"}
    prefix: str | None = None
    pattern: str | None = None
    next: int | None = Field(default=None, strict=True)
    branch_series: dict | None = Field(default=None, description="The pattern of each branch or point of sale's own series, {branch_id: pattern}; replaces the whole map.")
    authority_range: dict | None = Field(default=None, description="The number range a tax authority granted each series, {series: {from, to, expires, reference}}, the series being the document type or <type>@<branch_id>; replaces the whole map.")
    branch: str | None = Field(default=None, description="The branch whose own series `next` sets, instead of the type's series.")
    day: _date | None = Field(default=None, description="A day in the numbering period whose counter `next` sets, or `confirm` confirms, for documents dated in that period; today when absent.")
    confirm: bool = Field(default=False, description="In a company restored from a backup, confirm the series (the type's, or `branch`'s own) against the tax authority's record for the period of `day`, so it can give governed numbers in that period.")
    latest: _date | None = Field(default=None, description="With `confirm`: a day in the latest period in which the tax authority's record has numbers of the series; every period after it is confirmed too, in place of the one named before. Refused when the series, once this request is saved, holds a counter in a later period (a confirmed period whose next number is 1 aside).")


@router.get("/sequences", dependencies=[require_permission("manage_module_settings")], openapi_extra={"x-celerp-agent": True}, summary="List the numbering sequence of each document type, such as the next invoice number.")
async def get_sequences(company_id: str = Depends(get_current_company_id), user=Depends(get_current_user), session: AsyncSession = Depends(get_session)) -> list[dict]:
    company = await session.get(Company, company_id)
    if not company:
        raise HTTPException(status_code=404, detail=t("error.company_unavailable"))
    return await numbering_rows(session, company)


# The module whose documents a counter numbers, where that is not Documents itself: its
# numbering is changed only while the company has that module on.
_NUMBERING_MODULES = {
    "production_order": "celerp-manufacturing",
    "subscription_invoice": "celerp-subscriptions",
    "subscription_po": "celerp-subscriptions",
}


@router.patch("/sequences/{doc_type}", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/docs"}, summary="Change the numbering of a document type, such as its prefix or next number.")
async def patch_sequence(doc_type: str, payload: SequencePatch, company_id: str = Depends(get_current_company_id), _: None = require_permission("manage_module_settings"), session: AsyncSession = Depends(get_session)) -> dict:
    company = await locked_company(session, company_id)
    if not company:
        raise HTTPException(status_code=404, detail=t("error.company_unavailable"))
    if module := _NUMBERING_MODULES.get(doc_type):
        from celerp.modules.boundary import require_on
        require_on(company.settings, module)
    try:
        update_sequence(company, doc_type, prefix=payload.prefix, pattern=payload.pattern, next_num=payload.next,
                        branch_series=payload.branch_series, authority_range=payload.authority_range,
                        branch=payload.branch, day=payload.day, confirm=payload.confirm, latest=payload.latest)
    except Refused as e:
        raise HTTPException(status_code=422, detail=e.detail) from e
    row = next(r for r in await numbering_rows(session, company) if r["doc_type"] == doc_type)
    await session.commit()
    return row


async def _memo_allocation_items(session: AsyncSession, company_id, entity_id: str) -> list[Projection]:
    """Every item projection this memo currently owns as its status document.

    A memo line whose quantity exceeds its bound lot draws cross-lot siblings from
    other lots of the same SKU; fulfill stamps each drawn lot status_doc_id==this memo
    but the sibling never appears in the memo's line_items. This is the true, complete
    allocation set (bound lines plus cross-lot siblings), read from the durable stamp so
    close-eligibility and per-line labels both see the sibling a line_items-only scan
    misses."""
    rows = (
        await session.execute(
            select(Projection).where(
                Projection.company_id == company_id,
                Projection.entity_type == "item",
                Projection.state["status_doc_id"].as_string() == entity_id,
            )
        )
    ).scalars().all()
    return list(rows)


async def _derive_shipped_labels(session: AsyncSession, company_id, entity_id: str, line_items: list) -> dict:
    """Map each of this memo's line-item entity ids to a shipped-state label,
    folded last-event-wins from the append-only ledger plus the item's live status.

    "Returned" - the item's latest fulfillment event on this memo is a reversal.
    "On Memo" - shipped and not since reversed, item still out at the customer
    (item status memo_out).
    "Sold" - shipped and not since reversed, item since invoiced/finalized (item
    status sold).
    "Returned" also covers a sale that followed this memo and was later taken back
    to stock (a fulfillment reversal on the invoice, after the sold event).
    "Not shipped" - no fulfillment event for this memo (item never left stock).

    The event log is the source of truth for the ship/reverse timeline; the item
    projection's live status distinguishes On Memo from Sold. Nothing is persisted.
    """
    from celerp.models.ledger import LedgerEntry

    item_eids = {li.get("entity_id") or li.get("item_id") for li in line_items or []}
    item_eids.discard(None)
    item_eids.discard("")
    if not item_eids:
        return {}
    rows = (
        await session.execute(
            select(LedgerEntry.id, LedgerEntry.entity_id, LedgerEntry.event_type, LedgerEntry.data)
            .where(
                LedgerEntry.company_id == company_id,
                LedgerEntry.entity_id.in_(item_eids),
                LedgerEntry.event_type.in_(SHIPMENT_EVENTS),
            )
            .order_by(LedgerEntry.id.desc())
        )
    ).all()
    last_event: dict = {}
    # Ledger id of the applicable item.fulfilled event for this memo, per eid: a "sold"
    # event only promotes a line to "Sold" when it FOLLOWS this memo's fulfillment (below).
    fulfilled_id: dict = {}
    # Latest fulfillment reversal per eid on ANY document: a sale undone by taking the
    # goods back on its invoice leaves the item in stock, so it no longer reads Sold.
    reversed_id: dict = {}
    for ledger_id, item_eid, event_type, data in rows:
        if event_type == "item.fulfillment_reversed":
            reversed_id.setdefault(item_eid, ledger_id)
        if item_eid in last_event:
            continue  # id-desc order means the first row seen is the latest
        if (data or {}).get("source_doc_id") != entity_id:
            continue
        last_event[item_eid] = event_type
        if event_type == "item.fulfilled":
            fulfilled_id[item_eid] = ledger_id
    # Sold is read from the durable item.status.set(sold) event in history, not the
    # item's live projection status: an item sold then archived reads "archived" live,
    # and reading the live status would revert a genuinely-sold line to "On Memo". The
    # ledger event that promoted it to sold is never erased by a later archive.
    fulfilled_eids = [eid for eid, ev in last_event.items() if ev != "item.fulfillment_reversed"]
    sold_eids: set[str] = set()
    sale_undone: set[str] = set()
    if fulfilled_eids:
        sold_rows = (
            await session.execute(
                select(LedgerEntry.id, LedgerEntry.entity_id, LedgerEntry.data)
                .where(
                    LedgerEntry.company_id == company_id,
                    LedgerEntry.entity_id.in_(fulfilled_eids),
                    LedgerEntry.event_type == "item.status.set",
                )
            )
        ).all()
        for _sold_id, _eid, _data in sold_rows:
            # Only a sale AFTER this memo's own fulfillment marks the line Sold. A sold
            # event that predates it belongs to an earlier cycle (sold, returned to stock,
            # then re-consigned on this memo) and must read "On Memo", not "Sold".
            if (_data or {}).get("new_status") == "sold" and _sold_id > fulfilled_id.get(_eid, 0):
                if reversed_id.get(_eid, 0) > _sold_id:
                    sale_undone.add(_eid)
                else:
                    sold_eids.add(_eid)
        sale_undone -= sold_eids

    # Per-SKU rollup over the memo's full allocation set (cross-lot siblings included):
    # a line whose bound lot was returned still reads "On Memo" when a sibling of the
    # same SKU that fulfill drew from another lot is still out at the customer. Without
    # this, a returned bound lot reads "Returned" while the customer still holds a sibling.
    skus_still_out: set[str] = set()
    for item_proj in await _memo_allocation_items(session, company_id, entity_id):
        if item_proj.state.get("status") == "memo_out":
            _sku = item_proj.state.get("sku")
            if _sku:
                skus_still_out.add(_sku)
    sku_by_eid = {(li.get("entity_id") or li.get("item_id")): li.get("sku")
                  for li in line_items or []}

    def _label(eid: str) -> str:
        if sku_by_eid.get(eid) in skus_still_out:
            return "On Memo"
        ev = last_event.get(eid)
        if ev is None:
            return "Not shipped"
        if ev == "item.fulfillment_reversed" or eid in sale_undone:
            return "Returned"
        return "Sold" if eid in sold_eids else "On Memo"

    return {eid: _label(eid) for eid in item_eids}


async def _line_holds(session: AsyncSession, company_id, owner_id: str) -> dict[str, float]:
    """How much each line of a document or List holds, by line id, read from the holds
    stamped with their line. A page shows a line holding less than its quantity as held in
    part, never as fully reserved. Kept apart from the lines so no line write can store it."""
    rows = (await session.execute(select(
        Projection.state["status_line_entity_id"].as_string(), Projection.state["quantity"].as_string(),
    ).where(
        Projection.company_id == company_id,
        Projection.entity_type == "item",
        Projection.state["status_doc_id"].as_string() == owner_id,
        Projection.state["status"].as_string() == "reserved",
    ))).all()
    holds: dict[str, float] = {}
    for line_id, qty in rows:
        if line_id:
            holds[line_id] = holds.get(line_id, 0.0) + float(qty or 0)
    return holds


async def _current_doc_numbers(session: AsyncSession, company_id, ids) -> dict[str, tuple[str, str | None]]:
    """The number and status each document in *ids* has now, by id. A number recorded when a
    memo was drawn goes stale on renumber and finalize, so readers show this one."""
    ids = {i for i in ids if i}
    if not ids:
        return {}
    rows = (await session.execute(select(Projection.entity_id, Projection.state).where(
        Projection.company_id == company_id, Projection.entity_id.in_(ids)))).all()
    return {eid: (str(st.get("ref_id") or st.get("doc_number") or eid), st.get("status")) for eid, st in rows}


async def _source_doc_numbers(session: AsyncSession, company_id, state: dict) -> dict:
    """The current number of each document a shipment ships. A document keeps its draft number
    in its id once it is issued, so the id alone names a number the customer never saw."""
    numbers = await _current_doc_numbers(session, company_id, state.get("source_docs") or [])
    return {"source_doc_numbers": {eid: number for eid, (number, _) in numbers.items()}} if numbers else {}


async def _numbers_or_recorded(session: AsyncSession, company_id, ids) -> dict[str, tuple[str, str | None]]:
    """_current_doc_numbers, or nothing when it cannot be read, so each reader shows the number
    it recorded and no status."""
    try:
        return await _current_doc_numbers(session, company_id, ids)
    except Exception:
        return {}


async def _drawn_on(session: AsyncSession, company_id, state: dict,
                    numbers=None) -> list[tuple[str, str | None]]:
    """The invoices holding goods drawn from a memo *state* that have not come back (a take
    with unreturned lines, memo_draws), in draw order, by current number and status; empty
    for any other document. Whether a take counts is the memo's own record; the status only
    names a blocking draft. A caller that needs no status reads ``numbers`` with
    _numbers_or_recorded, so a number it cannot read is the one the memo recorded."""
    if state.get("doc_type") != "memo":
        return []
    takes = [t for t in memo_draws(state) if t["lines"]]
    current = await (numbers or _current_doc_numbers)(session, company_id, {t["invoice_id"] for t in takes})
    return [current.get(t["invoice_id"], (t.get("doc_number") or t["invoice_id"], None)) for t in takes]


def _take_label(number: str, status: str | None) -> str:
    if status == "draft":
        return f"Invoiced (draft) {number}"
    return f"Sold {number}" if status else number


async def _sales_taken_back(session: AsyncSession, company_id, takes: list[dict]) -> dict[str, set[str]]:
    """The drawn lots each invoice of *takes* took back to stock after selling them, by invoice
    id: a lot whose latest reversal on that invoice follows its latest sale."""
    from celerp.models.ledger import LedgerEntry

    lots = {lot for t in takes for ln in t["lines"] for lot in ln.get("lot_ids") or []}
    if not lots:
        return {}
    rows = (await session.execute(
        select(LedgerEntry.id, LedgerEntry.entity_id, LedgerEntry.event_type, LedgerEntry.data)
        .where(LedgerEntry.company_id == company_id, LedgerEntry.entity_id.in_(lots),
               LedgerEntry.event_type.in_(("item.fulfillment_reversed", "item.status.set")))
        .order_by(LedgerEntry.id))).all()
    sold: dict[str, int] = {}
    reversed_on: dict[tuple[str, str], int] = {}
    for ledger_id, lot, event_type, data in rows:
        data = data or {}
        if event_type == "item.status.set" and data.get("new_status") == "sold":
            sold[lot] = ledger_id
        elif event_type == "item.fulfillment_reversed" and data.get("source_doc_id"):
            reversed_on[(data["source_doc_id"], lot)] = ledger_id
    back: dict[str, set[str]] = {}
    for (invoice_id, lot), ledger_id in reversed_on.items():
        if ledger_id > sold.get(lot, 0):
            back.setdefault(invoice_id, set()).add(lot)
    return back


async def _attach_memo_takes(session: AsyncSession, company_id, doc: dict, state: dict) -> None:
    """Add to a memo response what its draws left: ``memo_fixed_amounts``, and on each memo line
    the invoices holding its drawn units (``invoiced_on``: id, current number and status,
    quantity), named in its ``shipped_label`` beside On Memo for the units still out."""
    takes = memo_draws(state)
    current = await _numbers_or_recorded(session, company_id, {t["invoice_id"] for t in takes})

    def number(take: dict) -> str:
        return current.get(take["invoice_id"], (take.get("doc_number") or take["invoice_id"], None))[0]

    lines = list(doc.get("line_items") or [])
    out = {li.get("line_id"): float(li.get("out_quantity") or 0) for li in lines if isinstance(li, dict)}
    fixed = memo_fixed_amounts(state, out)
    taken_back = await _sales_taken_back(session, company_id, takes)
    by_id = {t["invoice_id"]: t for t in takes}
    doc["memo_fixed_amounts"] = {**fixed, "takes": [{**t, "doc_number": number(by_id[t["invoice_id"]])}
                                                    for t in fixed["takes"]]}
    for i, line in enumerate(lines):
        if not isinstance(line, dict):
            continue
        held = [{"invoice_id": t["invoice_id"], "doc_number": number(t),
                 "status": current.get(t["invoice_id"], (None, None))[1], "quantity": ln["quantity"],
                 "taken_back": bool(ln.get("lot_ids")) and set(ln["lot_ids"]) <= taken_back.get(t["invoice_id"], set())}
                for t in takes for ln in t["lines"] if ln["memo_line_id"] == line.get("line_id")]
        if not held:
            continue
        labels = (["On Memo"] if out.get(line.get("line_id")) else []) + [
            "Returned" if h["taken_back"] else _take_label(h["doc_number"], h["status"]) for h in held]
        lines[i] = {**line, "invoiced_on": held, "shipped_label": ", ".join(labels)}
    doc["line_items"] = lines


async def _memo_fixed_taken(session: AsyncSession, company_id, entity_id: str, state: dict) -> list[dict]:
    """The fixed amounts an invoice took from each memo its lines bill (memo_of_line), one entry
    per unreleased take onto it: ``{memo_id, memo_number, shipping, discount, tax}``."""
    legacy = await converted_from_memo(session, company_id, entity_id, state)
    recorded = {(li.get("drawn_from") or {}).get("memo_id"): (li.get("drawn_from") or {}).get("memo_number")
                for li in state.get("line_items") or [] if isinstance(li, dict)}
    memo_ids = {memo_of_line(li, legacy) for li in state.get("line_items") or [] if isinstance(li, dict)}
    memo_ids.discard(None)
    if legacy:
        memo_ids.add(legacy)
    if not memo_ids:
        return []
    memos = (await session.execute(select(Projection).where(
        Projection.company_id == company_id, Projection.entity_id.in_(memo_ids)))).scalars().all()
    current = await _numbers_or_recorded(session, company_id, memo_ids)

    def number(m: Projection) -> str:
        return current.get(m.entity_id, (recorded.get(m.entity_id) or _ref(m), None))[0]

    return [{"memo_id": m.entity_id, "memo_number": number(m),
             "shipping": t["shipping"], "discount": t["discount"], "tax": t["tax"]}
            for m in sorted(memos, key=lambda m: m.entity_id) for t in memo_draws(m.state)
            if t["invoice_id"] == entity_id]


@router.get("/{entity_id}", summary="Read one document in full, with its contact, lines, totals, dates, status and payments.", dependencies=[require_permission("view_documents")], openapi_extra={"x-celerp-agent": True, "x-celerp-agent-result-permissions": ["view_inventory_costs"]})
async def get_doc(entity_id: str, company_id: str = Depends(get_current_company_id), role: str = Depends(get_current_role),
                  settings: dict = Depends(get_current_company_settings), session: AsyncSession = Depends(get_session)) -> dict:
    row = await _get_doc(session, company_id, entity_id)
    doc = row.state | {"id": row.entity_id, "version": row.version}
    if attributes := doc.get("attributes"):
        doc["field_messages"] = pack_field_messages("document", attributes, settings)
    # The language it prints and is emailed in: kept from Issue, read live on a draft.
    doc["document_language"] = document_language(doc, await _doc_contact_state(session, company_id, doc), settings)
    if missing := await _einvoice_missing(session, company_id, doc):
        doc["einvoice_missing"] = missing
    # Payments Stripe reported are refunded or reversed in Stripe, never here.
    if held := await stripe_payment_indexes(session, company_id, entity_id, doc.get("payments") or []):
        doc["payments"] = [p | {"held_by": STRIPE} if p.get("index") in held else p for p in doc["payments"]]
    # Recorded by a person from the unmatched payments: deleting it puts it back there.
    if returnable := await returnable_payments(session, company_id, entity_id, doc.get("payments") or []):
        doc["payments"] = [p | {"unmatched": True} if p.get("index") in returnable and p.get("status") == "active"
                           else p for p in doc.get("payments") or []]
    if doc.get("doc_type") == "memo":
        try:
            labels = await _derive_shipped_labels(session, company_id, entity_id, doc.get("line_items") or [])
            for li in doc.get("line_items") or []:
                eid = li.get("entity_id") or li.get("item_id")
                if eid in labels:
                    li["shipped_label"] = labels[eid]
        except Exception:
            # Degrade to the raw status badge; never 500 the whole doc payload,
            # never fabricate a label.
            for li in doc.get("line_items") or []:
                li.pop("shipped_label", None)
        # How much of each line is still out (on memo or sold), the most Set as available
        # can take back on it: read as a draw reads it.
        snap = await _draw_snapshot(session, company_id, row, None, lock=False)
        lines = list(doc.get("line_items") or [])
        for i in snap.lots:
            if i < len(lines):
                lines[i] = {**lines[i], "out_quantity": snap.out(i)}
        doc["line_items"] = lines
        await _attach_memo_takes(session, company_id, doc, row.state)
    elif doc.get("doc_type") == "invoice":
        try:
            if taken := await _memo_fixed_taken(session, company_id, entity_id, row.state):
                doc["memo_fixed_taken"] = taken
        except Exception:
            # The note degrades to nothing, as the memo labels do; the stored totals stand.
            doc.pop("memo_fixed_taken", None)
    elif doc.get("doc_type") == "credit_note" and doc.get("status") not in ("draft", "void"):
        doc["return_offer"] = await _return_offer(session, company_id, row.state)
        # What a release let this note take back past what was sold, kept as booked and named
        # here (owner return spec 5): units no sale sent out, value booked above the cost relieved.
        from celerp.services import auto_je
        from celerp.services.fulfill import return_excess
        if excess := await return_excess(session, company_id, entity_id):
            currency = await auto_je.company_currency(session, company_id)
            doc["return_excess"] = [{"sku": x.sku, "units": plain_number(x.units), "value": money_text(x.value, currency)}
                                    for x in excess]
    doc["line_holds"] = await _line_holds(session, company_id, entity_id)
    units = await read_company_units(session, company_id)
    doc["revert_refused"] = (await revert_check(session, company_id, entity_id, row.state, units)).reasons
    unit_map = build_unit_map(units)
    if doc.get("doc_type") in _BILL_POSTED and doc.get("received_items"):
        try:
            await _check_receipt_undo(session, company_id, entity_id, row.state,
                                      await _receipt_owned(session, company_id, entity_id), lock=False)
            doc["undo_receipt_refused"] = False
        except HTTPException:
            doc["undo_receipt_refused"] = True
    returnable = doc.get("status") in SUPPLIER_RETURN_STATUSES.get(doc.get("doc_type"), ())
    if doc.get("doc_type") in ("bill", "consignment_in", "purchase_order") and (
            returnable or doc.get("returned_items")):
        # How much of each line can still go back to the supplier, in stock units, and from
        # which of its lots (return_lots), what holds the rest of what it brought in
        # (return_held, reason -> units), and whether the line has sent goods back, all or
        # part of it. Lines whose goods cannot be traced to them alone carry none of these and
        # are not offered for return.
        traced = await _line_return_lots(session, company_id, entity_id, row.state, lock=False)
        if traced is not None:
            by_line, shared, kept, held, split_lots = traced[:5]
            sent_back: dict[str, float] = {}
            for x in doc.get("returned_items") or []:
                lot = received_lot_of(x)
                sent_back[lot] = sent_back.get(lot, 0.0) + float(x.get("quantity_returned") or 0)
            lines = list(doc.get("line_items") or [])
            for i, lots in by_line.items():
                if i >= len(lines) or any(lot in shared for lot, _ in lots):
                    continue
                line = {**lines[i]}
                if returnable:
                    line["returnable_quantity"] = sum(q for _, q in lots)
                    line["return_lots"] = [_return_lot(lot, q, traced.states.get(lot) or {}, traced.whole_only, unit_map)
                                           for lot, q in lots if q > 1e-9]
                    if held.get(i):
                        line["return_held"] = held[i]
                    if split_lots.get(i):
                        line["return_split_lots"] = split_lots[i]
                # A lot lines share counts only this line's goods in it.
                qty_parts = [traced.line_parts.get((lot, i)) for lot, _ in lots]
                if sum(p[0] - p[1] if p else sent_back.get(lot, 0.0) for p, (lot, _) in zip(qty_parts, lots)) > 1e-9:
                    line["return_status"] = ("returned" if sum(p[1] if p else kept.get(lot, 0.0)
                                                               for p, (lot, _) in zip(qty_parts, lots)) <= 1e-9
                                             else "partial_returned")
                lines[i] = line
            doc["line_items"] = lines
    return shown_state(doc, settings, role)


async def _output_doc(session: AsyncSession, company_id, entity_id: str) -> tuple[dict, dict]:
    """The document as its printed and exchanged forms read it (prepare_document_output over the
    company, its own contact and the document's contact), and the company dict."""
    row = await _get_doc(session, company_id, entity_id)
    return await _prepared_doc(session, company_id, row.state | {"entity_id": row.entity_id})


async def _prepared_doc(session: AsyncSession, company_id, doc: dict) -> tuple[dict, dict]:
    """``doc`` as ``_output_doc`` answers it: a governed issue prepares the numbered document it
    is about to record this way, so the file it submits is the one an export gives."""
    company_row = await session.get(Company, company_id)
    settings = (company_row.settings or {}) if company_row else {}
    company = ({"name": company_row.name} if company_row else {}) | settings | {"id": company_id, "settings": settings}
    self_contact: dict = {}
    if company_row:
        self_id = settings.get("self_contact_id")
        if self_id:
            self_row = await session.get(Projection, (company_id, self_id))
            if self_row is not None and self_row.entity_type == "contact":
                self_contact = self_row.state or {}
    contact: dict = {}
    if doc.get("contact_id"):
        contact_row = await session.get(Projection, (company_id, doc["contact_id"]))
        if contact_row is not None and contact_row.entity_type == "contact":
            contact = contact_row.state or {}
    doc = prepare_document_output(
        doc, company=company, self_contact=self_contact, contact=contact,
    )
    # What an e-invoice states as the seller's plain identifier when no number of the country's type is in force.
    doc["company_plain_id"] = identity_number(self_contact.get("tax_ids") or settings.get("tax_ids"), OTHER,
                                              document_day(doc.get("issue_date"), settings))
    doc["company_postal"], doc["contact_postal"] = await _postal_addresses(
        session, company_id, doc, settings, self_contact, contact)
    return doc, company


async def _postal_addresses(session: AsyncSession, company_id, doc: dict, settings: dict,
                            self_contact: dict, contact: dict) -> tuple[dict, dict]:
    """The seller's and the buyer's printed addresses as an e-invoice states them (postal_address):
    the seller's among its own contact's, the company's and its locations' addresses, else in the
    company's country; the buyer's among its contact's."""
    def stored(party: dict) -> list:
        return [primary_address(party, "billing"), party.get("billing_address") or party.get("address"),
                *(party.get("addresses") or [])]

    locations = (await session.execute(select(Location.address).where(
        Location.company_id == company_id).order_by(Location.is_default.desc(), Location.id))).scalars().all()
    return (
        postal_address(doc.get("company_address"), [*stored(self_contact), settings.get("address"), *locations],
                       settings.get("country")),
        postal_address(doc.get("contact_billing_address"), stored(contact)),
    )


@router.get("/{entity_id}/pdf", dependencies=[require_permission("view_documents")], openapi_extra={"x-celerp-agent": True, "x-celerp-agent-download": "/docs/{entity_id}/pdf"}, summary="Download a document as a PDF file.")
async def get_doc_pdf(
    entity_id: str,
    company_id: str = Depends(get_current_company_id),
    session: AsyncSession = Depends(get_session),
):
    """Return a PDF of the document with 'Powered by Celerp' footer branding."""
    from fastapi.responses import Response as _Resp
    from celerp.output.pdf import generate_document_pdf

    doc, company = await _output_doc(session, company_id, entity_id)

    # When the company shows barcodes on lines, backfill lines saved before
    # barcode stamping from their catalog items (mirror of the share view).
    from celerp.services.line_measures import LINE_IDENTIFIER_MODES, identifier_backfill
    if company.get("line_item_identifier") in LINE_IDENTIFIER_MODES and company["line_item_identifier"] != "sku":
        for li in doc.get("line_items") or []:
            eid = li.get("entity_id") or li.get("item_id")
            if li.get("barcode") or not eid:
                continue
            irow = await session.get(Projection, (company_id, eid))
            if irow is not None and irow.entity_type == "item":
                identifier_backfill(li, irow.state or {})

    # Footer import link only while the share link is live, so saved PDFs
    # never carry a URL that 404s.
    from celerp_docs.routes_share import _find_share_row, share_import_url
    import_url = await share_import_url(session, await _find_share_row(session, company_id, entity_id))

    # reportlab layout is CPU-bound Python; a worker thread keeps a large
    # document's render from stalling every concurrent request on the loop.
    pdf_bytes = await asyncio.to_thread(generate_document_pdf, doc, company, import_url=import_url)
    doc_ref = doc.get("ref_id") or doc.get("doc_number") or entity_id
    filename = f"{doc_ref}.pdf".replace("/", "-").replace(" ", "_")
    return _Resp(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": content_disposition("inline", filename)},
    )


async def _einvoice_missing(session: AsyncSession, company_id, doc: dict) -> list[str]:
    """The tax numbers the e-invoice file of an issued ``doc`` leaves out (missing_numbers); none
    for a document that has no file: a draft, another type, or one the download refuses."""
    from celerp.exchange.en16931 import TYPE_CODES, exported, missing_numbers
    if doc.get("doc_type") not in TYPE_CODES or doc.get("status") in UNISSUED_STATUSES:
        return []
    prepared, _ = await _prepared_doc(session, company_id, doc)
    try:
        return missing_numbers(exported(prepared, doc["id"]))
    except Exception:
        # The download says why no file can be written; the document still opens.
        return []


async def _exchanged(session: AsyncSession, company_id, entity_id: str, writer, profile: str | None,
                     suffix: str):
    """An issued invoice or credit note as EN 16931 XML from ``writer``, a profile serializer's
    rules over it when ``profile`` names one. Another type is refused naming it, then a draft, then
    a document EN 16931 cannot state (exported)."""
    from fastapi.responses import Response as _Resp
    from celerp.compliance.entries import NOT_CHECKED, ask, module_name
    from celerp.exchange.en16931 import TYPE_CODES, Unexportable, exported
    from ui.i18n import doc_type_label

    doc, company = await _output_doc(session, company_id, entity_id)
    if doc.get("doc_type") not in TYPE_CODES:
        raise HTTPException(status_code=409, detail=catalog_refusal(
            "exchange.err_type", type=doc_type_label(doc.get("doc_type") or "", lang="en")))
    if doc.get("status") in UNISSUED_STATUSES:
        raise HTTPException(status_code=409, detail=catalog_refusal("exchange.err_issue_first"))
    try:
        invoice = exported(doc, entity_id)
    except Unexportable as exc:
        raise HTTPException(status_code=422, detail=exc.detail) from exc
    xml = writer(invoice)
    if profile:
        xml = ask("invoice_serializer", profile, company.get("settings"), None, {"xml": xml, "format": suffix})
        if xml is None:
            raise HTTPException(status_code=422, detail=catalog_refusal("exchange.err_profile", profile=profile))
        if xml is NOT_CHECKED:
            raise HTTPException(status_code=409, detail=catalog_refusal(
                "exchange.err_profile_failed", module=module_name("invoice_serializer", profile, company.get("settings")), profile=profile))
    filename = f"{doc.get('ref_id') or entity_id}.{suffix}.xml".replace("/", "-").replace(" ", "_")
    return _Resp(content=xml, media_type="application/xml",
                 headers={"Content-Disposition": content_disposition("attachment", filename)})


@router.get("/{entity_id}/ubl", dependencies=[require_permission("view_documents")], openapi_extra={"x-celerp-agent": True, "x-celerp-agent-download": "/docs/{entity_id}/ubl.xml"}, summary="Download an issued invoice or credit note as a UBL e-invoice.")
async def get_doc_ubl(entity_id: str, profile: str | None = None, company_id: str = Depends(get_current_company_id),
                      session: AsyncSession = Depends(get_session)):
    from celerp.exchange import ubl
    return await _exchanged(session, company_id, entity_id, ubl.write, profile, "ubl")


@router.get("/{entity_id}/cii", dependencies=[require_permission("view_documents")], openapi_extra={"x-celerp-agent": True, "x-celerp-agent-download": "/docs/{entity_id}/cii.xml"}, summary="Download an issued invoice or credit note as a CII e-invoice.")
async def get_doc_cii(entity_id: str, profile: str | None = None, company_id: str = Depends(get_current_company_id),
                      session: AsyncSession = Depends(get_session)):
    from celerp.exchange import cii
    return await _exchanged(session, company_id, entity_id, cii.write, profile, "cii")


@router.post("", summary="Create a new sales or purchasing document, such as a quotation, invoice, credit memo, purchase order or bill.", openapi_extra=_DOC_WRITE_AGENT)
async def create_doc(
    payload: DocCreatePayload,
    company_id: str = Depends(get_current_company_id),
    _: None = require_permission("edit_documents"),
    role: str = Depends(get_current_role),
    settings: dict = Depends(get_current_company_settings),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    return await create_doc_record(payload, company_id, role, settings, user, session)


def _grant_references(lines: list, memo_draw: MemoDraw | None) -> dict[int, dict]:
    """The reference price line, by position, of each line *memo_draw* copies from a memo: the
    memo line, whose agreed price is not an override."""
    if memo_draw is None:
        return {}
    return {i: memo_draw.lines[li["line_id"]].memo_line for i, li in enumerate(lines)
            if isinstance(li, dict) and li.get("line_id") in memo_draw.lines}


def _attach_drawn_from(lines: list, memo_draw: MemoDraw | None) -> None:
    """Write each copied line's provenance from *memo_draw* onto *lines*, by line id. A grant line
    missing from the written set is a programming error, never a user path."""
    if memo_draw is None:
        return
    written = {li.get("line_id"): li for li in lines if isinstance(li, dict)}
    missing = memo_draw.lines.keys() - written.keys()
    if missing:
        raise AssertionError(f"memo draw lines not in the written set: {sorted(missing)}")
    for line_id, drawn in memo_draw.lines.items():
        written[line_id]["drawn_from"] = dict(drawn.drawn_from)


async def create_doc_record(payload: DocCreatePayload, company_id, role: str, settings: dict, user,
                            session: AsyncSession, *, commit: bool = True,
                            memo_draw: MemoDraw | None = None, origin: str | None = None,
                            stated_taxes: list[dict] | None = None) -> dict:
    """Create a document (create_doc). ``commit=False`` leaves the transaction open, so a
    caller that creates inside a larger change keeps it atomic. Only the memo draw passes
    *memo_draw*, the grant to add the lines it copies. Only booking a received e-invoice passes
    *stated_taxes*, the tax it states (STATED_TAXES_FIELD), which no request may set."""
    from celerp.services import auto_je

    idem_key = payload.idempotency_key or str(uuid.uuid4())
    digest = _request_digest("doc", None, None, payload.model_dump(mode="json", exclude={"idempotency_key"}))
    if payload.idempotency_key:
        replay = await find_event_by_idempotency(session, company_id, idem_key)
        if replay is not None:
            return _replay_result(replay, event_type="doc.created", digest=digest)

    # The contact first, as every contact-reference writer takes it (its lock takes the
    # company lock, then the contact row). The company lock comes before any line check: Revert to Draft and Reserve take it too, so
    # the lines are checked as the last of them left the items, and numbering is serialized.
    contact = await _lock_selected_contact(session, company_id, settings, role, payload.contact_id or "")
    company = await locked_company(session, company_id)
    await require_ship_from(session, company_id, payload.from_location_id)

    # Locked, so the total checked is the one the invoice's last writer left.
    inv = await credit_note_original(session, company_id, payload.model_dump(), for_update=True)
    bill = await supplier_credit_original(session, company_id, payload.model_dump(), for_update=True)

    _assert_date_order(payload.model_dump(exclude_none=True))

    _reject_line_attributes(payload.line_items)
    await require_line_destinations(session, company_id, [li.model_dump() for li in payload.line_items or []])
    # Validate line item quantities against sell_by unit precision
    if payload.line_items:
        unit_map = await _get_unit_map(session, company_id)
        sell_by_map = await _get_item_sell_by_map(session, company_id)
        for li in payload.line_items:
            resolved_sell_by = li.sell_by or (sell_by_map.get(li.sku) if li.sku else None)
            validate_line_quantity(li.quantity, resolved_sell_by, unit_map, label=li.name or li.sku or "Line item")

        # Price-override gate: on a sales document, a new line whose unit_price
        # deviates from the item's catalog price is a price override, rejected when
        # the caller lacks set_sales_doc_prices. This closes the create path so the
        # gate cannot be bypassed by making a new draft with overridden prices.
        if payload.doc_type in SALES_PRICED_DOC_TYPES:
            incoming = [li.model_dump() for li in payload.line_items]
            await _assert_sales_line_price_permission(
                session, company_id, settings, role, incoming, _grant_references(incoming, memo_draw),
            )

    # Re-check under the company lock, which also owns numbering. A concurrent
    # retry can only reach this point before the first request commits; once it does,
    # the second request observes the original event and returns without consuming a
    # second document number.
    replay = await find_event_by_idempotency(session, company_id, idem_key)
    if replay is not None:
        return _replay_result(replay, event_type="doc.created", digest=digest)
    if payload.ref_id:
        ref_id = await require_number_free(session, company_id, payload.ref_id)
    else:
        ref_id = await claim_number(session, company, draft_counter(payload.doc_type, company.settings or {}))
    entity_id = f"doc:{ref_id}"

    data = payload.model_dump(exclude_none=True)
    # A line whose tax is still for the user to set keeps that None, which the dump above drops.
    # Its taxes are kept as sent, so build_line_taxes tells a field sent from one left out.
    for line, item in zip(data.get("line_items") or [], payload.line_items):
        line["taxes"] = None if item.taxes is None else [tax.model_dump(exclude_unset=True) for tax in item.taxes]
    if payload.shipping_taxes is not None:
        data["shipping_taxes"] = [tax.model_dump(exclude_unset=True) for tax in payload.shipping_taxes]
    _attach_drawn_from(data.get("line_items") or [], memo_draw)
    chosen = _chosen_terms(data)
    if memo_draw is not None or inv is not None:
        # A memo's goods keep the price agreed on the memo and a credit note refunds its
        # invoice's amounts: the contact's prices change neither.
        chosen |= {"currency", "price_list"}
    if inv is not None:
        data.update(credit_note_currency(inv.state, company.settings.get("currency", "USD"),
                                         data.get("currency"), data.get("conversion_rate")))
    if bill is not None:
        # A supplier credit note is in its bill's currency, at the bill's rate.
        chosen |= {"currency"}
        data["currency"] = bill.state.get("currency")
        if bill.state.get("conversion_rate") is not None:
            data.setdefault("conversion_rate", bill.state["conversion_rate"])
    # Canonicalize the historical `terms` alias at the API boundary so every
    # newly-created document stores one customer-facing terms field.
    data.pop("terms", None)
    data["ref_id"] = ref_id
    data.setdefault("currency", company.settings.get("currency", "USD"))
    data.update(resolve_document_terms(
        payload.model_dump(), company.settings or {}, payload.doc_type,
        explicit_fields=payload.model_fields_set,
    ))

    # Default issue_date to the company's today so date filters and sorting work correctly on new docs
    data.setdefault("issue_date", business_date_of(None, company.settings.get("timezone")))
    if "prices_include_tax" not in data:
        data["prices_include_tax"] = payload.doc_type in SALES_PRICED_DOC_TYPES and price_list_includes_tax(
            (await get_price_config(session, company_id))[0], data.get("price_list") or _default_price_list(settings))
    build_written_taxes(data, settings)
    if stated_taxes:
        data[STATED_TAXES_FIELD] = stated_taxes

    created_currency = data.get("currency", "USD")
    refuse_finer_document_money(data, created_currency, data.get("discount_type"))
    # The money comes from the lines and header inputs by the same rule every later edit applies
    # (header discount before tax, shipping in the total), never from a total sent beside them;
    # a document with no lines keeps the figures given (money_from_lines).
    data.update(money_from_lines(data, created_currency))
    if inv is not None and to_decimal(data.get("total", 0) or 0) > to_decimal(inv.state.get("total", 0) or 0):
        raise HTTPException(status_code=409, detail=catalog_refusal("documents.err_credit_over_invoice"))
    auto_je.refuse_misplaced_tax(settings, payload.doc_type, data, data.get("line_items") or [])

    if contact is not None:
        data.update(await _contact_selection_values(
            session, company_id, settings, role, data,
            kind="doc", contact_id=payload.contact_id, contact=contact, client_values=data, chosen=chosen,
            own_prices=await _own_price_lines(
                session, company_id, [li.model_dump(exclude_unset=True) for li in payload.line_items]),
        ))
        if (contact_currency := data.get("currency")) != created_currency:
            # The contact's currency holds the figures typed into the document, so they must fit it.
            refuse_finer_document_money(data, contact_currency, data.get("discount_type"))
    # Checked on the money as stored: the contact's price list may have repriced the lines.
    refuse_negative_taxes(data)

    # What it owes is computed when the doc.created event is applied (apply_documents_event).
    data["amount_paid"] = 0.0

    entry = await emit_event(
        session,
        origin=origin,
        company_id=company_id,
        entity_id=entity_id,
        entity_type="doc",
        event_type="doc.created",
        data=data,
        actor_id=user.id,
        location_id=None,
        source="api",
        idempotency_key=idem_key,
        metadata_={"request": digest},
        memo_draw=memo_draw,
    )

    if getattr(entry, "was_deduped", False):
        return {"event_id": entry.id, "id": entry.entity_id}

    if commit:
        await session.commit()
    return {"event_id": entry.id, "id": entry.entity_id}


@router.patch("/{entity_id}", summary="Change a document's details or lines, such as its date, reference, notes, contact or line items.", openapi_extra=_DOC_WRITE_AGENT)
async def patch_doc(entity_id: str, payload: DocPatch, company_id: str = Depends(get_current_company_id), _: None = require_permission("edit_documents"), role: str = Depends(get_current_role), settings: dict = Depends(get_current_company_settings), user=Depends(get_current_user), session: AsyncSession = Depends(get_session)) -> dict:
    await _refuse_synced(session, company_id, entity_id)
    result = await write_doc_patch(session, company_id, role, settings, user, entity_id, payload)
    await session.commit()
    if (change := payload.fields_changed.get("attributes")) is not None:
        result = {**result, "field_messages": pack_field_messages("document", (change or {}).get("new") or {}, settings)}
    return result


class FundChoicesIn(BaseModel):
    """The Fund control's write: ``document`` the document's fund, ``all`` the fund of every
    line from outside that ``lines`` (line id -> choice) does not name. A choice is a fund
    id or "unrestricted"; a key left out changes nothing."""
    expected_version: int
    document: str | None = None
    all: str | None = None
    lines: dict[str, str | None] = Field(default_factory=dict)


@router.post("/{entity_id}/fund-choices", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/docs"}, summary="Choose the fund of a document that came from outside, for the whole document or line by line.")
async def choose_doc_funds(entity_id: str, payload: FundChoicesIn, company_id: str = Depends(get_current_company_id),
                           _: None = require_permission("edit_documents"), user=Depends(get_current_user),
                           session: AsyncSession = Depends(get_session)) -> dict:
    """Choose the fund of the lines that came from outside, or of the whole document. The
    choice is this company's own attribution, never a change to a sender's document, so a
    connected company's draft takes it too. Only a record with no posted entry of its own
    takes a choice; once it has posted, Change fund corrects it."""
    if not funds_enabled(await hold_fund_ledger(session, company_id)):
        raise HTTPException(status_code=422, detail=catalog_refusal("fund.not_enabled"))
    sent = payload.model_fields_set
    if not ({"document", "all"} & sent or payload.lines):
        raise HTTPException(status_code=422, detail=catalog_refusal("posting.fund.choice_empty"))
    row = await _get_doc(session, company_id, entity_id, for_update=True)
    refuse_issued_change(row.state, "doc.updated")
    if row.version != payload.expected_version:
        raise _stale_doc("documents.err_doc_changed")
    posted = await session.scalar(select(Projection.entity_id).where(
        Projection.company_id == company_id, Projection.entity_type == "journal_entry",
        Projection.state["record_id"].as_string() == entity_id,
        Projection.state["status"].as_string() == "posted").limit(1))
    if posted is not None:
        raise HTTPException(status_code=409, detail=catalog_refusal("posting.fund.document_posted"))
    entry = await write_fund_choices(session, company_id, entity_id, row.state or {}, actor_id=user.id,
                                     idempotency_key=str(uuid.uuid4()), lines=payload.lines,
                                     **({"document": payload.document} if "document" in sent else {}),
                                     **({"every": payload.all} if "all" in sent else {}))
    if entry is None:
        return {"event_id": None, "version": row.version}
    await session.commit()
    return {"event_id": entry.id, "version": entry.id}


class DocChangeFundIn(ChangeFundIn):
    """Change fund on a posted document: ``document`` its fund, ``lines`` a fund per line
    from outside (line id -> fund id or "unrestricted")."""
    document: str | None = None


@router.post("/{entity_id}/change-fund", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "request_key", "x-celerp-agent-result-permissions": ["reallocate_restricted_funds"]}, summary="Move a posted document that came from outside to another fund, reposting its entries.")
async def change_doc_fund(entity_id: str, payload: DocChangeFundIn, company_id: str = Depends(get_current_company_id),
                          _: None = require_permission("manage_accounting"), user=Depends(get_current_user),
                          session: AsyncSession = Depends(get_session)) -> dict:
    """Change fund on a posted document that came from outside: its entries are voided and
    posted again on the new funds in one action (peer_lines.change_posted_fund)."""
    result = await change_posted_fund(session, company_id, entity_id, payload, user.id, journal=False,
                                      **({"document": payload.document} if payload.document is not None else {}))
    await session.commit()
    return result


async def write_fund_choices(session: AsyncSession, company_id, entity_id: str, state: dict, *, actor_id,
                             idempotency_key: str, request: str | None = None, **choices):
    """Write a local user's fund choices (require_fund_choices: ``lines`` by line id,
    ``document``, ``every``) on document ``entity_id`` as ``actor_id``, the key bound to the
    ``request`` fingerprint when one is given; the event, or None when every choice is already stored. The Fund control and posting a held document both write here."""
    grant = await require_fund_choices(session, company_id, state, **choices)
    changes = {key: {"old": state.get(key), "new": value} for key, value in grant.header.items()
               if state.get(key) != value}
    lines = chosen_lines(state.get("line_items") or [], grant)
    if lines != (state.get("line_items") or []):
        changes["line_items"] = {"old": state.get("line_items"), "new": lines}
    if not changes:
        return None
    return await emit_event(
        session, company_id=company_id, entity_id=entity_id, entity_type="doc", event_type="doc.updated",
        data={"fields_changed": changes, "idempotency_key": idempotency_key}, actor_id=actor_id,
        location_id=None, source="api", idempotency_key=idempotency_key,
        metadata_={"request": request} if request else {}, fund_grant=grant)


async def _refuse_fixed_consignor(session: AsyncSession, company_id, entity_id: str, state: dict) -> None:
    """A consignment's consignor is who its goods are owed to from their first sale (the
    lot records it then) and who its bill is owed to, so once any goods sold or the
    consignment was billed neither the consignment's nor its bill's contact can change."""
    consignment_id = entity_id if state.get("doc_type") == "consignment_in" else state.get("source_consignment_id")
    if not consignment_id:
        return
    consignment = state if consignment_id == entity_id else (
        (await session.get(Projection, {"company_id": company_id, "entity_id": consignment_id})).state or {})
    lots = await lineage(session, company_id, consignment.get("received_item_ids") or [])
    if consignment.get("status") == "converted" or any((row.state or {}).get(CONSIGNOR_FIELD) for row, _, _ in lots):
        raise HTTPException(status_code=409, detail=refusal(
            "consignment.consignor_fixed",
            "The consignor is fixed: goods on this consignment have been sold or billed, and those sales are "
            "owed to them."))


# Fields editable on finalized docs (cosmetic/corrective, no financial impact on totals or inventory)
_FINALIZED_EDITABLE_FIELDS = frozenset({
    "description", "customer_note", "internal_note",
    "shipping_attn", "contact_shipping_address", "ref_id",
    "line_items",  # partial: only description/account_code per line
    # Contact snapshot fields - stored on doc, no JE impact
    "contact_id", "contact_name", "contact_company_name", "contact_billing_address",
    "contact_phone", "contact_email", "contact_tax_id", "payment_terms",
    "accounting_sync_excluded",
})
_LI_FINALIZED_EDITABLE = frozenset({"description", "account_code"})


def assert_finalized_edit(state: dict, fields_changed: dict) -> None:
    """Refuse (409) a change to a finalized document beyond its corrective fields, and a line
    change beyond each line's description and account. Each line is compared over every key
    the stored line or the save holds, so a field the save leaves out counts as removed, except
    the outside-line keys (peer_lines.LINE_KEYS), which a save that omits them keeps. A
    document whose issue posted its total keeps every line too, and a save that leaves one out
    is refused as a structural edit: its total, and what a payment collects, follow the lines
    as issued."""
    if set(fields_changed) - _FINALIZED_EDITABLE_FIELDS:
        _assert_doc_editable(state)
    if "line_items" not in fields_changed:
        return
    stored = state.get("line_items") or []
    incoming = fields_changed["line_items"].get("new") or []
    if state.get("doc_type") in TOTAL_POSTED_DOC_TYPES and len(incoming) < len(stored):
        _assert_doc_editable(state)
    for i, line in enumerate(incoming):
        original = stored[i] if i < len(stored) else {}
        for k in [*original, *(k for k in line if k not in original)]:
            if k in _LI_FINALIZED_EDITABLE or (k in OUTSIDE_LINE_KEYS and k not in line):
                continue
            if line.get(k) != original.get(k):
                # Revert to Draft refuses a void document, which comes back through Unvoid.
                if state.get("status") == "void":
                    _assert_doc_editable(state)
                raise HTTPException(
                    status_code=409,
                    detail=catalog_refusal("documents.err_line_field_finalized", field=k, line=i + 1),
                )


def _assert_doc_editable(state: dict) -> None:
    """Refuse a structural edit of a document past draft, naming the way back to an editable state."""
    status = state.get("status") or "final"
    if status == "draft":
        return
    # A void document comes back through Unvoid; revert to Draft refuses it.
    if status == "void":
        raise HTTPException(status_code=409, detail=refusal(
            "docs.edit_void", "This document is void and cannot be edited. To make changes, Unvoid it first."))
    raise HTTPException(status_code=409, detail=refusal(
        "docs.edit_locked",
        f"This document is {status.replace('_', ' ')} and cannot be edited. To make changes, revert it to Draft first.",
        doc_status=status))


def _same_value(field: str, old, new) -> bool:
    """Whether a document or list field is unchanged by an edit. An unset discount type is a flat
    discount, so an editor writing "flat" over none changes nothing."""
    return old == new or (field == "discount_type" and {old, new} <= {None, "flat"})


async def write_doc_patch(session: AsyncSession, company_id, role: str, settings: dict, user, entity_id: str, payload: DocPatch,
                          *, scan_runs: list[dict] | None = None, stated_taxes: list[dict] | None = None,
                          memo_draw: MemoDraw | MemoReturn | None = None, origin: str | None = None) -> dict:
    """Apply a document edit without committing, so an import can make it part of a larger unit.
    Only the document scan passes `scan_runs`, the scan ledger no caller may patch. Only updating
    a draft from a received e-invoice passes `stated_taxes` (STATED_TAXES_FIELD). Only a memo
    draw and Back to memo pass `memo_draw`, the grant to add or remove the drawn lines they name."""
    from celerp.services import auto_je

    fields_changed = dict(payload.fields_changed)
    _refuse_protected_fields(fields_changed)
    refuse_malformed_input({k: (v or {}).get("new") for k, v in fields_changed.items()}, taxes=False)
    if scan_runs is not None:
        fields_changed[SCAN_RUNS_FIELD] = {"new": scan_runs}
    if stated_taxes is not None:
        fields_changed[STATED_TAXES_FIELD] = {"new": stated_taxes}
    selecting = "contact_id" in fields_changed
    new_contact_id = str((fields_changed.get("contact_id") or {}).get("new") or "")
    if selecting and "line_items" in fields_changed:
        raise HTTPException(status_code=422, detail=catalog_refusal("documents.err_contact_and_lines"))
    digest, idem_key = _patch_identity("doc", entity_id, payload)
    if (done := await _find_patch_replay(session, company_id, idem_key, "doc.updated", entity_id, digest)) is not None:
        return done
    # The selected contact is locked before the document, the order merge and delete use.
    contact = await _lock_selected_contact(session, company_id, settings, role, new_contact_id) if selecting else None
    # Locked load so the version check and the emit are one compare-and-set, as for lists.
    row = await _get_doc(session, company_id, entity_id, for_update=True)
    if (done := await _find_patch_replay(session, company_id, idem_key, "doc.updated", entity_id, digest)) is not None:
        return done
    refuse_issued_change(row.state, "doc.updated")
    # Replacing line_items rewrites the whole array, so a writer that read an older copy would drop
    # every line change saved since. Every line writer must name the version it read, as for lists;
    # internal writers pass the version of the row they built the lines from.
    if isinstance((fields_changed.get("line_items") or {}).get("new"), list) and payload.expected_version is None:
        raise _stale_doc("documents.err_doc_stale")
    if payload.expected_version is not None and row.version != payload.expected_version:
        raise _stale_doc("documents.err_doc_changed")
    if selecting and new_contact_id != (row.state.get("contact_id") or ""):
        await _refuse_fixed_consignor(session, company_id, entity_id, row.state)
        state = row.state
        note_type = "credit_note" if state.get("doc_type") == "invoice" else (
            "debit_note" if state.get("doc_type") in ("bill", "purchase_order") else None)
        has_issued_note = bool(await issued_credit_notes(session, company_id, entity_id, note_type)) if note_type else False
        has_active_application = any(p.get("status", "active") == "active"
                                     and p.get("method") in CREDIT_APPLICATION_METHODS
                                     for p in state.get("payments") or [])
        tied_note = (state.get("doc_type") in ("credit_note", "debit_note")
                     and state.get("original_doc_id") and state.get("status") not in ("draft", "void"))
        if has_issued_note or has_active_application or tied_note:
            raise HTTPException(status_code=409, detail=refusal(
                "docs.contact_credit_fixed",
                "This document has an issued or applied credit memo. Undo its credit applications and "
                "void or revert the linked credit memo before changing the contact."))
    if selecting:
        client_values = {k: (v or {}).get("new") for k, v in fields_changed.items()}
        selection = await _contact_selection_values(
            session, company_id, settings, role, row.state,
            kind="doc", contact_id=new_contact_id, contact=contact, client_values=client_values,
        )
        fields_changed.update({f: {"new": v} for f, v in selection.items()})
    # Price-override gate: on a sales document, reject unit_price changes when the
    # caller lacks set_sales_doc_prices, comparing incoming lines against the stored
    # lines by index. Runs for drafts and finalized documents alike, before the draft branch.
    _incoming_lines = (fields_changed.get("line_items") or {}).get("new")
    if isinstance(_incoming_lines, list):
        _reject_line_attributes(_incoming_lines)
        drop_neutral_line_values(_incoming_lines, row.state.get("line_items"))
    if isinstance(_incoming_lines, list) and row.state.get("doc_type") in SALES_PRICED_DOC_TYPES:
        _stored_by_idx = {i: li for i, li in enumerate(row.state.get("line_items") or [])}
        if isinstance(memo_draw, MemoDraw):
            _stored_by_idx |= _grant_references(_incoming_lines, memo_draw)
        await _assert_sales_line_price_permission(session, company_id, settings, role, _incoming_lines, _stored_by_idx)
    if isinstance(memo_draw, MemoDraw):
        _attach_drawn_from(_incoming_lines if isinstance(_incoming_lines, list) else [], memo_draw)
    is_draft = row.state.get("status") == "draft"
    if not is_draft:
        assert_finalized_edit(row.state, fields_changed)
    if isinstance(_incoming_lines, list):
        # A line's own account is checked when it is chosen, on a draft or a finalized
        # document alike; finalizing checks every line again.
        existing_by_idx = {i: li for i, li in enumerate(row.state.get("line_items") or [])}
        await require_line_destinations(session, company_id, [
            li for i, li in enumerate(_incoming_lines)
            if isinstance(li, dict) and li.get("account_code") != existing_by_idx.get(i, {}).get("account_code")])
    if {"original_doc_id", "doc_type"} & fields_changed.keys():
        await credit_note_original(session, company_id, {
            **row.state, **{k: (v or {}).get("new") for k, v in fields_changed.items()}})
    if "from_location_id" in fields_changed:
        await require_ship_from(session, company_id, (fields_changed["from_location_id"] or {}).get("new"))
    if is_draft and isinstance(_incoming_lines, list):
        build_line_taxes({**row.state, **{k: (v or {}).get("new") for k, v in fields_changed.items()}},
                         _incoming_lines, row.state.get("line_items"), settings)
    if is_draft and ("shipping_taxes" in fields_changed
                     or ("shipping" in fields_changed and row.state.get("shipping_taxes") is None)):
        _charged = {**row.state, **{k: (v or {}).get("new") for k, v in fields_changed.items()}}
        build_shipping_taxes(_charged, row.state, settings)
        if _charged.get("shipping_taxes") is not None:
            fields_changed["shipping_taxes"] = {"new": _charged["shipping_taxes"]}
    if is_draft and "doc_taxes" in fields_changed:
        _charged = {**row.state, **{k: (v or {}).get("new") for k, v in fields_changed.items()}}
        build_doc_taxes(_charged, row.state, settings)
        fields_changed["doc_taxes"] = {**fields_changed["doc_taxes"], "new": _charged["doc_taxes"]}
    refuse_malformed_taxes({k: (v or {}).get("new") for k, v in fields_changed.items()})
    # Taxes change only on a draft; a finalized document's line edits leave them as posted.
    if is_draft and {"doc_type", "doc_taxes", "shipping_taxes", "line_items", "tax_rate", "tax"} & fields_changed.keys():
        _taxed = {**row.state, **{k: (v or {}).get("new") for k, v in fields_changed.items()}}
        auto_je.refuse_misplaced_tax(settings, _taxed.get("doc_type"), _taxed, _taxed.get("line_items") or [])
        refuse_negative_rates(_taxed)
    await free_patched_numbers(session, company_id, entity_id, fields_changed)
    # Validate issue/due date ordering against the merged resulting state
    patch_flat = {k: v.get("new") for k, v in fields_changed.items() if v.get("new") is not None}
    _assert_date_order(patch_flat, row.state)

    # Validate patched line items when present
    new_line_items = (fields_changed.get("line_items") or {}).get("new")
    if new_line_items is not None and isinstance(new_line_items, list):
        # Documents are never audits: the positive rule always applies. The document validator
        # preserves the unit captured on each line (submitted sell_by wins, stored is the
        # fallback) and applies the own finiteness gate, so a NaN/inf/bool quantity can no
        # longer be persisted onto a document.
        await _validate_document_line_quantities(new_line_items, session, company_id)


    # A draft's figures are worked out below (document_money) from its lines, a draft with no
    # lines keeps the ones typed, and a finalized document refuses them (assert_finalized_edit). A stored total
    # may carry an IEEE-754 tail from an older version: its "old" side rounds at the stored
    # currency, so history never records values like "346.50000000000006".
    _old_currency = row.state.get("currency")
    _new_currency = (fields_changed.get("currency") or {}).get("new") or _old_currency
    if is_draft and (DOC_MONEY_INPUTS | set(DOC_TOTAL_FIELDS)) & fields_changed.keys():
        # A draft with lines has its money computed here from its lines and header inputs, never
        # taken from the client: every line tax, document tax, discount and total follows the one
        # rule in document_money, so the stored figures always reconcile (shipping included); an
        # edit naming only computed figures stores the ones worked out, not its own. A draft with
        # no lines holds the total it was given (as create keeps it), so an edit keeps the figures
        # typed. Either way a typed amount finer than the currency, or past what the books hold,
        # is refused by name first, never rounded into another figure.
        typed = {k: (v or {}).get("new") for k, v in fields_changed.items()}
        merged = {**row.state, **typed}
        money_lines = [dict(li) if isinstance(li, dict) else li for li in (merged.get("line_items") or [])]
        if not figures_from_lines(money_lines, row.state.get("line_items")):
            # A draft that keeps its typed figures and moves to another currency keeps them in that
            # currency, so they must be ones it can hold.
            refuse_finer_document_money(merged if _new_currency != _old_currency else typed,
                                        _new_currency, merged.get("discount_type"))
        else:
            refuse_finer_document_money(typed, _new_currency, merged.get("discount_type"))
            money = document_money(merged, money_lines, _new_currency, keep_unrated_tax=True, stored=row.state)
            if "line_items" in fields_changed or money_lines != (row.state.get("line_items") or []):
                fields_changed["line_items"] = {"new": money_lines}
            for field, value in money.items():
                fields_changed[field] = {"new": value}
    # A draft's taxes and money are checked as they will be stored, once the money is worked out.
    if is_draft and {"doc_type", "doc_taxes", "shipping_taxes", "line_items", "tax_rate", "tax", "withheld"} & fields_changed.keys():
        refuse_negative_taxes({**row.state, **{k: (v or {}).get("new") for k, v in fields_changed.items()}})
    def _round_field(field: str, value, *, incoming: bool = False):
        if field in DOC_TOTAL_FIELDS and value is not None and not incoming:
            return to_stored_float(round_money(value, _old_currency))
        if field == "conversion_rate" and incoming:
            # The inline rate field posts a form value, so an edit arrives as a
            # string: normalised here to the same number create stores, at the
            # same ceiling. An empty value clears the rate, which is the remedy
            # for one that should not be on the document at all.
            #
            # Only the incoming value is checked. A rate stored before this guard
            # existed can then still be corrected, rather than the bad value
            # blocking the very edit that fixes it.
            if value in (None, ""):
                return None
            try:
                return float(checked_exchange_rate(value))
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=catalog_refusal("error.rate_invalid", raw=value)) from exc
        return value
    # Keep only fields that actually changed (old != new). A re-select/blur that resets a
    # field to its current value must emit no event - otherwise it records an empty
    # `doc.updated` that renders as a ghost activity row (#155).
    effective = {}
    for k, change in fields_changed.items():
        old = _round_field(k, change.get("old") if change.get("old") is not None else row.state.get(k))
        new = _round_field(k, change.get("new"), incoming=True)
        if not _same_value(k, old, new):
            effective[k] = {"old": old, "new": new}
    if not effective:
        return {"event_id": None, "version": row.version}
    entry = await emit_event(
        session, origin=origin, company_id=company_id, entity_id=entity_id, entity_type="doc", event_type="doc.updated",
        data={"fields_changed": effective, "idempotency_key": idem_key},
        actor_id=user.id, location_id=None, source="api",
        idempotency_key=idem_key or str(uuid.uuid4()), metadata_={"request": digest}, memo_draw=memo_draw,
    )
    if getattr(entry, "was_deduped", False):
        return _patch_replay(entry, "doc.updated", entity_id, digest)
    # entry.id is the document's new version, so the client's next versioned write pins
    # exactly the state this patch produced, as patch_list does. A change to the money of
    # lines that came from outside cleared their fund choices: the page says which.
    cleared = {"fund_choices_cleared": entry.fund_choices_cleared} if entry.fund_choices_cleared else {}
    return {"event_id": entry.id, "version": entry.id, **cleared}


async def _sender_reply_to(session: AsyncSession, company_id, user) -> str:
    """Reply-To for outgoing document emails: the company's business address
    (self-contact) so recipients can actually reply, falling back to company
    settings and then the sending user. Mail is sent from noreply@, so without
    this a customer's reply would bounce."""
    company_row = await session.get(Company, company_id)
    cfg = (company_row.settings or {}) if company_row else {}
    self_id = cfg.get("self_contact_id")
    if self_id:
        crow = await session.get(Projection, {"company_id": company_id, "entity_id": self_id})
        email = (crow.state or {}).get("email") if crow else None
        if email:
            return email
    return cfg.get("email") or getattr(user, "email", "") or ""


async def _payments_tip_suffix(session: AsyncSession, company_id) -> str:
    """One-time payments pitch that piggybacks on the first delivery receipt
    for a payable doc (no separate nag notification). Empty string once shown,
    once payments are on, or when the instance cannot take payments anyway."""
    from celerp.models.company import Company
    from celerp.services.payments import payments_enabled
    if payments_enabled():
        return ""
    company = await session.get(Company, company_id)
    if company is None or (company.settings or {}).get("pay_tip_shown"):
        return ""
    company = await locked_company(session, company_id)
    if (company.settings or {}).get("pay_tip_shown"):
        return ""
    settings = dict(company.settings or {})
    settings["pay_tip_shown"] = True
    company.settings = settings
    session.add(company)
    return (" Tip: connect a Stripe account under Web Access, Payments and "
            "emailed invoices include a Pay button so customers can pay you online.")


def _email_with_receipt(company_id, doc_label: str, sent_to: str, action_url: str,
                        payable: bool = False, **send_kwargs) -> None:
    """Send in the background, then drop a bell notification with the outcome.

    The route's session is gone by the time the send resolves, so the receipt
    is written in its own session. Delivery is verified: send_email only
    reports ok when a transport actually accepted the message. For payable
    docs, the very first receipt carries the one-time online-payments tip."""
    import uuid as _uuid_mod

    async def _run() -> None:
        from celerp.db import SessionLocal
        from celerp.notifications import service as notif_service
        from celerp.services.email import send_email
        result = await send_email(**send_kwargs)
        cid = company_id if isinstance(company_id, _uuid_mod.UUID) else _uuid_mod.UUID(str(company_id))
        try:
            async with SessionLocal() as s:
                if result.ok:
                    tip = await _payments_tip_suffix(s, cid) if payable else ""
                    await notif_service.create(
                        s, cid, "email", f"Email delivered to {sent_to}",
                        f"{doc_label} was emailed to {sent_to}.{tip}",
                        action_url=action_url, priority="low")
                else:
                    await notif_service.create(
                        s, cid, "email", f"Email to {sent_to} failed",
                        f"{doc_label} could not be delivered: {result.detail}",
                        action_url=action_url, priority="high")
                await s.commit()
        except Exception:
            import logging
            logging.getLogger(__name__).exception("Email receipt notification failed for %s", sent_to)

    spawn_background(_run())


async def mark_doc_sent(session: AsyncSession, company_id, entity_id: str, user,
                        payload: DocSendBody, *, source: str = "api"):
    """Canonical sent transition, caller owns commit and any email side effect."""
    # Lock the doc row so the closed-check below is race-safe against a concurrent
    # close: without it, send and close both read a non-closed memo unlocked and
    # both commit, letting doc.sent silently un-close the memo the close settled.
    row = await _get_doc(session, company_id, entity_id, for_update=True)
    refuse_issued_change(row.state, "doc.sent")
    key, digest = _operation("send", entity_id, payload)
    if (done := await _earlier_run(session, company_id, key, event_type="doc.sent",
                                   entity_id=entity_id, digest=digest, with_event_id=True)) is not None:
        return row, None, done
    if row.state.get("status") == "void":
        raise HTTPException(status_code=409, detail=t("documents.err_send_void"))
    if row.state.get("status") == "closed":
        raise HTTPException(status_code=409, detail=t("documents.err_cannot_send_closed_memo_reopen_first"))
    if not (row.state.get("line_items") or []):
        raise HTTPException(status_code=422, detail=t("documents.err_add_at_least_one_line_item"))
    from celerp_docs.doc_constants import NO_SEND_DOC_TYPES
    doc_type = row.state.get("doc_type", "")
    if doc_type in NO_SEND_DOC_TYPES:
        raise HTTPException(status_code=409, detail=t("documents.err_send_type"))
    if row.state.get("status") == "draft":  # sending a draft issues it
        refuse_unset_line_tax(row.state["line_items"])
    result = {}
    facts = row.state.get("legal_facts") or {}
    if facts and not facts.get("issuing"):
        from celerp_docs.statutory import EINVOICE, open_delivery  # noqa: PLC0415 (statutory imports routes)
        if payload.sent_via == EINVOICE and (
                delivery := await open_delivery(session, company_id, entity_id, facts, user.id)):
            result["delivery"] = delivery
    entry = await emit_event(
        session, company_id=company_id, entity_id=entity_id, entity_type="doc", event_type="doc.sent",
        data=payload.model_dump(exclude_none=True), actor_id=user.id, location_id=None, source=source,
        idempotency_key=key, metadata_={"request": digest, **({"result": result} if result else {})},
    )

    return row, entry, None


async def doc_email(session: AsyncSession, company_id, entity_id: str, state: dict, sent_to: str, user, *,
                    subject: str | None = None, message: str | None = None, cc: str = "", bcc: str = "") -> dict:
    """The email that sends a document to ``sent_to``, as keyword arguments for send_email.
    Activates the document's share link (and its pay link while something is owed), so the
    caller commits before sending."""
    from celerp_docs.doc_email import compose_doc_email
    from celerp_docs.routes_share import send_pay_url, send_view_url

    doc_type = state.get("doc_type", "")
    amount_due = outstanding_balance(state) or Decimal(0)
    # Emailing a document always shares it (an email with no viewable document is
    # pointless); send_view_url returns None only when no link can be minted (a
    # self-hosted instance with no relay). Pay button only while something is owed: it
    # charges the remaining balance (net of applied payments/credits), never the face total.
    view_url = await send_view_url(session, company_id, entity_id)
    pay_url = (await send_pay_url(session, company_id, entity_id)
               if doc_type in ("invoice", "proforma") and amount_due > 0 else None)
    doc_number = state.get("ref_id") or entity_id.split(":")[-1][:8].upper()
    company_row = await session.get(Company, company_id)
    lang = document_language(state, await _doc_contact_state(session, company_id, state),
                             (company_row.settings or {}) if company_row else {})
    type_label = doc_type_label(doc_type or "document", lang=lang)
    sender_name = company_row.name if company_row else "Your supplier"
    body_html, body_text = compose_doc_email(
        doc_type_label=type_label, doc_number=doc_number, contact_name=state.get("contact_name"),
        total=state.get("total", 0), currency=state.get("currency", "USD"), message=message,
        view_url=view_url, pay_url=pay_url, amount_due=amount_due, lang=lang,
    )
    return {"to": sent_to, "subject": (subject or "").strip() or t(
                "documents.email_subject", lang=lang, type=type_label, number=doc_number, company=sender_name),
            "body_html": body_html, "body_text": body_text,
            "reply_to": await _sender_reply_to(session, company_id, user),
            "from_name": sender_name, "cc": cc, "bcc": bcc}


@router.post("/{entity_id}/send", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "idempotency_key", "x-celerp-agent-outside": True}, summary="Email a document to its contact.")
async def send_doc(entity_id: str, payload: DocSendBody, company_id: str = Depends(get_current_company_id), _: None = require_permission("edit_documents"), user=Depends(get_current_user), session: AsyncSession = Depends(get_session)) -> dict:
    row, entry, prior = await mark_doc_sent(session, company_id, entity_id, user, payload)
    if prior is not None:
        return prior
    sent_to = payload.sent_to
    email = (await doc_email(session, company_id, entity_id, row.state, sent_to, user, subject=payload.subject,
                             message=payload.message, cc=payload.cc or "", bcc=payload.bcc or "")
             if sent_to else None)
    await session.commit()

    # Fire-and-forget email notification if a recipient was supplied
    if email:
        doc_number = row.state.get("ref_id") or entity_id.split(":")[-1][:8].upper()
        doc_label = f"{doc_type_label(row.state.get('doc_type', 'document'))} #{doc_number}"
        _email_with_receipt(
            company_id, doc_label, sent_to, f"/docs/{entity_id}",
            payable=row.state.get("doc_type") in ("invoice", "proforma"), **email,
        )

    return {"event_id": entry.id, **(entry.metadata_ or {}).get("result", {})}


async def _refuse_unsellable_lots(session, company_id, entity_id: str, state: dict) -> None:
    """Finalizing an invoice books the cost of the lots its lines are bound to, so each must be
    stock this invoice can sell: free, reserved to it, out on the memo its line bills (memo_of_line:
    the customer keeps it), or already sold to it or to that memo. A lot out on any other memo is
    refused naming that memo, and a lot sold elsewhere, expired or otherwise not stock by name
    and status (409), before anything is booked. A product made from a recipe is exempt: an
    order for it is met by making it."""
    from celerp_inventory.projections import demand_claim, is_manufacturable
    legacy = await converted_from_memo(session, company_id, entity_id, state)
    memo_of = {}
    for li in state.get("line_items") or []:
        if eid := line_item_id(li):
            memo_of.setdefault(eid, memo_of_line(li, legacy))
    lots = await lock_projections(session, company_id, list(memo_of))
    for eid, memo in memo_of.items():
        if eid not in lots:
            continue
        lot = lots[eid].state
        if is_non_stock_line(lot.get("inventory_type"), lot.get("sell_by")) or is_manufacturable(lot):
            continue
        status = str(lot.get("status") or "").lower()
        sku = lot.get("sku") or eid
        if out_on_another_memo(lot, entity_id, memo):
            raise HTTPException(status_code=409, detail=memo_out_refusal(lot, sku))
        if demand_claim(lot, entity_id) is not None or status == "memo_out" or (
                status == "sold" and lot.get("status_doc_id") in {entity_id, memo}):
            continue
        said, doc = status.replace("_", " "), lot.get("status_doc_number")
        raise HTTPException(status_code=409, detail=refusal(
            "item.invoice_not_available_on", f"{sku} is {said} on {doc}: only available stock can be invoiced.",
            sku=sku, lot_status=status, doc=doc) if doc else refusal(
            "item.invoice_not_available", f"{sku} is {said}: only available stock can be invoiced.",
            sku=sku, lot_status=status))


async def _taken_back(session, company_id, doc_ids: set[str], lots: set[str],
                      locked: dict[str, Projection]) -> set[tuple[str, str]]:
    """(invoice, lot) pairs where the invoice shipped the lot and then took it back into stock
    without holding it again: the line still names the lot, but its cost is no longer booked
    (the same rule COGS reconciliation applies), so the lot is free to sell."""
    if not doc_ids or not lots:
        return set()
    from celerp.models.ledger import LedgerEntry
    rows = (await session.execute(
        select(LedgerEntry.entity_id, LedgerEntry.event_type, LedgerEntry.data).where(
            LedgerEntry.company_id == company_id,
            LedgerEntry.entity_type == "item",
            LedgerEntry.entity_id.in_(sorted(lots)),
            LedgerEntry.event_type.in_(SHIPMENT_EVENTS),
            LedgerEntry.data["source_doc_id"].as_string().in_(sorted(doc_ids)),
        ).order_by(LedgerEntry.id)
    )).all()
    last: dict[tuple[str, str], str] = {}
    for lot_id, event_type, data in rows:
        last[(str((data or {}).get("source_doc_id")), lot_id)] = event_type
    return {(doc_id, lot_id) for (doc_id, lot_id), event_type in last.items()
            if event_type == "item.fulfillment_reversed"
            and not (locked[lot_id].state.get("status") == "reserved"
                     and locked[lot_id].state.get("status_doc_id") == doc_id)}


async def _invoiced_elsewhere(session, company_id, entity_id: str, locked: dict[str, Projection]) -> dict[str, tuple[float, list[str]]]:
    """Stock other invoices finalized with no cost record (before cost snapshots existed)
    hold and have not yet shipped, per lot: ``{lot: (quantity, invoice numbers)}``. A
    finalized invoice's line names the lot it sells until it ships (a shipped part is carved
    off and named instead), so a line of such an invoice that names a lot still in stock
    holds that much of it. Goods an invoice holds at a recorded cost are not counted: the
    invoice that ships them takes that cost with them (auto_je.reconcile_doc_cogs), so
    another invoice may name them, and its finalize costs only the units still free
    (auto_je.doc_lot_pool). Cost never recorded cannot move, so those goods stay refused."""
    from celerp.services import auto_je

    in_stock = {eid for eid, p in locked.items()
                if str(p.state.get("status") or "").lower() in ("available", "reserved")}
    if not in_stock:
        return {}
    binds = _sa.text(
        "EXISTS (SELECT 1 FROM json_array_elements(projections.state -> 'line_items') AS elem "
        "WHERE COALESCE(elem ->> 'item_id', elem ->> 'entity_id') = ANY(:lots))"
    ).bindparams(_sa.bindparam("lots", value=sorted(in_stock), type_=_sa.ARRAY(_sa.String)))
    rows = (await session.execute(select(Projection).where(
        Projection.company_id == company_id, Projection.entity_type == "doc",
        Projection.entity_id != entity_id,
        Projection.state["doc_type"].as_string() == "invoice",
        Projection.state["finalized"].as_boolean().is_(True),
        Projection.state["status"].as_string() != "void",
        binds,
    ))).scalars().all()
    costed = await auto_je.recognized_cogs_of(session, company_id, [doc.entity_id for doc in rows])
    rows = [doc for doc in rows if doc.entity_id not in costed]
    released = await _taken_back(session, company_id, {doc.entity_id for doc in rows}, in_stock, locked)
    out: dict[str, tuple[float, list[str]]] = {}
    for doc in rows:
        for li in doc.state.get("line_items") or []:
            eid = str(line_item_id(li) or "")
            if eid not in in_stock or (doc.entity_id, eid) in released:
                continue
            qty = min(float(li.get("quantity") or 0), float(locked[eid].state.get("quantity") or 0))
            held, numbers = out.get(eid, (0.0, []))
            number = str(doc.state.get("doc_number") or doc.state.get("ref_id") or doc.entity_id)
            out[eid] = (held + qty, numbers if number in numbers else [*numbers, number])
    return out


async def _refuse_unfillable_invoice_lines(session, company_id, entity_id: str, state: dict, company_settings: dict) -> None:
    """Finalizing an invoice books the cost of the stock it sells, so it plans each stock line
    the way shipping it will: a line that could be filled only by taking part of a lot that
    may not be split is refused, and so is one whose stock another finalized invoice with no
    cost record holds and has not shipped (_invoiced_elsewhere). Each line gets one
    refusal, the most specific true one: its own lot's reason before a sibling's. Stock the customer
    already has (out on the memo its line bills, or sold to it) is not drawn again.
    A line no stock covers at all is a backorder and still finalizes."""
    from celerp_inventory.projections import is_manufacturable
    line_items = state.get("line_items") or []
    legacy = await converted_from_memo(session, company_id, entity_id, state)
    indices = [i for i, li in enumerate(line_items) if line_item_id(li)]
    if not indices:
        return
    locked, by_line = await _line_stock(session, company_id, entity_id, line_items, indices)
    claimed = await _invoiced_elsewhere(session, company_id, entity_id, locked)
    remaining = {eid: float(locked[eid].state.get("quantity") or 0) - qty for eid, (qty, _n) in claimed.items()}
    for i in indices:
        bound = locked.get(str(line_item_id(line_items[i])))
        if bound is None:
            continue
        lot = bound.state
        status = str(lot.get("status") or "").lower()
        if (is_non_stock_line(lot.get("inventory_type"), lot.get("sell_by")) or is_manufacturable(lot)
                or status == "memo_out" or (status == "sold" and lot.get("status_doc_id")
                                            in {entity_id, memo_of_line(line_items[i], legacy)})):
            continue
        sku = str(lot.get("sku") or bound.entity_id)
        draws, short, _own, skipped = _line_plan(line_items, i, locked, by_line, entity_id, company_settings, remaining)
        if short <= 1e-9:
            continue
        # The line's own lot decides the reason first: a lot already invoiced elsewhere says so,
        # rather than blaming Allow Splitting on a sibling lot the plan fell back to.
        own_split = any(lt["entity_id"] == bound.entity_id for lt in skipped)
        if skipped and (own_split or bound.entity_id not in claimed):
            raise HTTPException(status_code=409, detail=splitting_off(str(skipped[0]["state"].get("sku") or sku), "invoice"))
        taken = next((eid for eid in [bound.entity_id, *(lt["entity_id"] for lt, _t, _f in draws)] if eid in claimed), None)
        if taken is not None:
            numbers = ", ".join(claimed[taken][1])
            raise HTTPException(status_code=409, detail=refusal(
                "lines.lot_already_invoiced",
                f"{sku} is already invoiced on {numbers} and not yet shipped, so it cannot be invoiced again. "
                "Ship or void that invoice first, or invoice other stock.", sku=sku, docs=numbers))


async def _shared_lots(session, company_id, entity_id: str, state: dict) -> list[dict]:
    """The lots in stock this invoice's lines name that other open invoices name too
    (auto_je.other_invoices_naming), more than the lot holds for all of them:
    ``[{sku, lot_id, docs: [invoice numbers]}]``. Only one of them can ship such a lot.
    Enough units for every invoice is nothing to tell."""
    from celerp.services import auto_je

    want: dict[str, float] = {}
    for li in state.get("line_items") or []:
        lot = str(line_item_id(li) or "")
        if lot:
            want[lot] = want.get(lot, 0.0) + stock_quantity(li)
    others = await auto_je.other_invoices_naming(session, company_id, entity_id, want)
    if not others:
        return []
    rows = {r.entity_id: r.state or {} for r in (await session.execute(select(Projection).where(
        Projection.company_id == company_id, Projection.entity_id.in_(sorted(others))))).scalars().all()}
    out: list[dict] = []
    for lot_id, qty in want.items():
        lot = rows.get(lot_id)
        if (lot_id not in others or lot is None
                or str(lot.get("status") or "").lower() not in ("available", "reserved")
                or is_non_stock_line(lot.get("inventory_type"), lot.get("sell_by"))):
            continue
        if qty + sum(d["qty"] for d in others[lot_id]) > float(lot.get("quantity") or 0) + 1e-9:
            out.append({"sku": lot.get("sku") or lot_id, "lot_id": lot_id,
                        "docs": [d["doc_number"] for d in others[lot_id]]})
    return out


# Documents whose finalize posts the bill entry, each line to its own account when it names one;
# their receipts are the ones that undo.
_BILL_POSTED = frozenset({"purchase_order", "bill"})


@contextmanager
def _named_as(ref):
    """A refusal of the entry a finalize posts names the document by ``ref``, the number the
    reader sees: the number the finalize claimed rolls back with the refusal."""
    try:
        yield
    except FundChoiceNeeded as refused:
        raise FundChoiceNeeded(str(ref or ""), refused.detail["params"]["source"], refused.fix["lines"]) from None


class IssuedElsewhere(BaseModel):
    """Where an invoice issued outside Celerp stands with the tax authority."""

    provenance: Literal["reported", "report"] | None = Field(
        default=None,
        description="reported: the tax authority already has the invoice, so nothing is sent. "
                    "report: send it to the tax authority now, under its own number and date.")
    authority_reference: str | None = Field(
        default=None, max_length=200,
        description="The tax authority's reference for the invoice, when it was already reported.")


# ``issued_in`` of an invoice an import file brought in issued: no accounting system is named.
IMPORTED = "import"


def held_issued_in(data: dict, system: str) -> dict:
    """An invoice issued in ``system`` (an accounting system's connector name, or IMPORTED) as
    the draft a company under a tax authority obligation holds it as: its own number and date,
    never issued anew, until a person says where it stands with the authority
    (finalize_document). Every door such an invoice arrives through holds it here."""
    return {**data, "status": "draft", "issued_in": system}


# The messages about an invoice issued in an accounting system, and each one's wording for an
# invoice from an import file, which names no system.
_ISSUED_BEFORE_IMPORT = {
    "compliance.issue_issued_elsewhere": "compliance.issue_issued_before_import",
    "compliance.issue_elsewhere_undated": "compliance.issue_before_import_undated",
    "compliance.doc_reported_in": "compliance.doc_reported_before_import",
}


def issued_elsewhere_message(key: str, system: str) -> dict:
    """The message ``key`` about an invoice issued in ``system``, as a refusal: it names the
    accounting system, or says the invoice was issued before it was imported."""
    from celerp import connectors

    if system == IMPORTED:
        return catalog_refusal(_ISSUED_BEFORE_IMPORT[key])
    return catalog_refusal(key, platform=connectors.get(system).display_name)


async def finalize_document(
    entity_id: str,
    company_id: str,
    user,
    session: AsyncSession,
    *,
    commit: bool = True,
    issued_elsewhere: IssuedElsewhere | None = None,
) -> dict:
    """Finalize with caller-owned transaction support for domain integrations.

    An invoice issued outside Celerp (``issued_in``: an accounting system, or an import file) that a tax authority obligation
    governs is never issued anew: it keeps its number and date, and ``issued_elsewhere`` says
    whether the authority has it (recorded with its legal facts, nothing sent) or is sent it
    now. Without that answer it is refused."""
    from celerp.services import auto_je

    # Company before the doc row: finalizing may draw the next invoice or bill number, and an
    # invoice's recognized COGS reads lot costs that a cost correction may be rewriting.
    _company = await locked_company(session, company_id)
    row = await _get_doc(session, company_id, entity_id, for_update=True)
    # A closed memo is terminal, settled paperwork; finalize maps closed->final in the
    # reducer, silently stripping the terminal status and its close metadata. Refuse under
    # the row lock, same as the other post-close mutations; the user reopens first.
    _reject_if_closed(row.state, "finalize it")
    if row.state.get("status") == "void":
        raise HTTPException(status_code=409, detail=t("documents.err_finalize_void"))
    if row.state.get("finalized"):
        return {"event_id": None, "already_finalized": True}
    # A governed issue already sent to the tax authority is not issued again: while it is
    # sending the answer names its operation; accepted but not posted, only the posting runs.
    statutory_facts = row.state.get("legal_facts") or {}
    if statutory_facts.get("issuing"):
        return {"issuing": statutory_facts["issuing"]}
    if statutory_facts.get("posting_refused"):
        from celerp_docs.statutory import post_accepted  # noqa: PLC0415
        result = await post_accepted(session, company_id, entity_id, user.id)
        if commit:
            await session.commit()
        return result
    settings = (_company.settings or {}) if _company else {}
    lines = row.state.get("line_items") or []
    if not lines:
        raise HTTPException(status_code=422, detail=catalog_refusal("documents.err_finalize_no_lines"))
    refuse_unset_line_tax(lines)
    refuse_negative_taxes(row.state)
    if row.state.get("doc_type") in _BILL_POSTED or row.state.get("doc_type") == "consignment_in":
        refuse_unpriced_lines(row.state)
    auto_je.refuse_unissuable_taxes(settings, row.state.get("doc_type"), row.state)
    if row.state.get("doc_type") in _BILL_POSTED:
        await require_line_destinations(session, company_id, lines)
    _require_doc_rate_http(row.state, settings.get("currency", "USD"))
    if row.state.get("doc_type") == "invoice":
        await _refuse_unsellable_lots(session, company_id, entity_id, row.state)
        await _refuse_unfillable_invoice_lines(session, company_id, entity_id, row.state, settings)

    # Snapshot scalar values early — avoids ORM lazy-load issues after multiple flush() calls.
    _initial_doc_state = dict(row.state)
    _user_id = user.id  # Capture before flushes may expire session objects
    doc_type = _initial_doc_state.get("doc_type", "")
    finalize_data: dict = {}

    _base_currency = (_company.settings.get("currency", "USD") if _company else "USD")
    # Locked, so the invoice's currency is checked as its last writer left it.
    _cn_invoice = await credit_note_original(session, company_id, _initial_doc_state, for_update=True)
    _cn_invoice_state = dict(_cn_invoice.state) if _cn_invoice is not None else None
    _scn_bill = await supplier_credit_original(session, company_id, _initial_doc_state, for_update=True)
    if _scn_bill is not None and _scn_bill.state.get("legacy_wht_entry"):
        # The bill still posts its withholding as before tax codes, so the note cannot mirror it.
        raise HTTPException(status_code=409, detail=catalog_refusal(
            "tax.withholding_correction_first", bill=_scn_bill.state.get("doc_number") or _scn_bill.state.get("ref_id")
            or _scn_bill.entity_id.removeprefix("doc:")))
    if doc_type == "debit_note" and any(
            auto_je.bill_line_kind(li) == "stock" for li in _initial_doc_state.get("line_items") or []):
        # Goods sent back leave stock through the bill's return, which takes them off their
        # lots at cost; a note issued by hand only adjusts a price or a charge.
        raise HTTPException(status_code=409, detail=refusal(
            "debit_note.stock_line",
            "Goods on this line are in stock. Use Return items on the bill so they leave stock; a vendor "
            "credit memo adjusts a price or a charge only."))
    # A governed issue (under a tax authority obligation) is held before a number is claimed by
    # every refusal it could meet, its own checks first and the posting's after.
    _day = document_day(_initial_doc_state.get("issue_date"), settings)
    _issued_in = _initial_doc_state.get("issued_in") if governs(settings, doc_type, _day) else None
    _provenance = issued_elsewhere.provenance if issued_elsewhere else None
    if _issued_in and not (_provenance and _initial_doc_state.get("issue_date")):
        raise HTTPException(status_code=409, detail=issued_elsewhere_message(
            "compliance.issue_issued_elsewhere" if _initial_doc_state.get("issue_date")
            else "compliance.issue_elsewhere_undated", _issued_in))
    if not _initial_doc_state.get("issue_date") and governs(settings, doc_type, _day):
        # A governed document stored without a date is issued on its tax point, and its file
        # and the document itself say so.
        _initial_doc_state["issue_date"] = finalize_data["issue_date"] = _day.isoformat()
    _later = [("credit_note_currency", lambda: credit_note_currency(
        _cn_invoice_state, _base_currency, _initial_doc_state.get("currency"),
        _initial_doc_state.get("conversion_rate")))] if doc_type == "credit_note" and _cn_invoice_state else []
    # Checked as the document its file is made of (the names an export and the issue's
    # submission fill from the company and the contact), so the pre-check refuses what they would.
    _checked, _ = await _prepared_doc(session, company_id, {**_initial_doc_state, "entity_id": entity_id})
    if refused := await pre_issue_refusal(session, _company, entity_id, _checked, _day, _later,
                                          branch_numbered(settings, doc_type),
                                          sent=not (_issued_in and _provenance == "reported")):
        raise HTTPException(status_code=409, detail=refused)

    # A type whose drafts are numbered from another counter (draft_counter: invoices, and credit
    # notes under an obligation) takes its own number at finalize, dated by the document and in
    # its branch's series, keeping the draft number as source_proforma_ref.
    # On re-finalize (after revert-to-draft) the doc already holds its own number
    # and the original source_proforma_ref; reuse both so no counter slot is wasted
    # and the proforma link stays intact.
    # One issued elsewhere keeps the number it was issued under.
    if draft_counter(doc_type, settings) != doc_type and not _initial_doc_state.get("issued_in"):
        existing_ref = _initial_doc_state.get("ref_id", "")
        is_re_finalize = bool(_initial_doc_state.get("revert_count", 0))
        if is_re_finalize and existing_ref and not existing_ref.startswith("PF-"):
            # Reuse the existing number; keep existing source_proforma_ref untouched.
            finalize_data["ref_id"] = existing_ref
        else:
            try:
                finalize_data["ref_id"] = await claim_number(
                    session, _company, doc_type, _day, doc_branch(settings, _initial_doc_state))
            except CalendarError as e:
                raise HTTPException(status_code=422, detail=e.detail) from e
            finalize_data["source_proforma_ref"] = existing_ref
            await session.flush()

    # Purchase Orders: "Convert to Bill" - assign BILL number, change doc_type
    elif doc_type == "purchase_order":
        bill_ref = await claim_number(session, _company, "bill")
        finalize_data["ref_id"] = bill_ref
        finalize_data["source_po_ref"] = _initial_doc_state.get("ref_id") or _initial_doc_state.get("doc_number") or ""
        finalize_data["doc_type"] = "bill"
        await session.flush()

    # Bills with only non-stock line items skip receiving and go straight to awaiting_payment.
    if doc_type == "bill":
        _line_items = _initial_doc_state.get("line_items") or []
        _has_stock = any(auto_je.bill_line_kind(li) == "stock" for li in _line_items)
        if not _has_stock:
            finalize_data["skip_receiving"] = True
    # Every issued document keeps its lines' item codes as they are at Issue, and its language.
    finalize_data.update(await customs_snapshot(session, company_id, lines))
    _contact = await _doc_contact_state(session, company_id, _initial_doc_state)
    finalize_data["document_language"] = document_language(_initial_doc_state, _contact, settings)
    if governs(settings, doc_type, _day):
        finalize_data["legal_facts"] = await legal_facts(
            session, _company, _initial_doc_state, _contact, _day, finalize_data["document_language"],
            finalize_data.get("ref_id") or _initial_doc_state.get("ref_id") or "")

    if _issued_in and _provenance == "reported":
        # The accounting system reported it: the legal facts are kept with what the person
        # states of the authority's answer, and nothing is sent.
        reference = (issued_elsewhere.authority_reference or "").strip()
        finalize_data["legal_facts"] |= {"reported_in": _issued_in,
                                         **({"authority": {"reference": reference}} if reference else {})}
    elif facts := finalize_data.get("legal_facts"):
        from celerp_docs.statutory import open_issue  # noqa: PLC0415 (statutory imports routes)
        if operation := await open_issue(session, _company, entity_id, _initial_doc_state, facts, finalize_data, series_key(
                settings, doc_type, doc_branch(settings, _initial_doc_state)), _user_id):
            if commit:
                await session.commit()
            return {"issuing": operation}
    result = await complete_finalize(session, company_id, entity_id, _user_id, finalize_data)
    if commit:
        await session.commit()
    return result


async def complete_finalize(session: AsyncSession, company_id, entity_id: str, actor_id, finalize_data: dict) -> dict:
    """The posting of an issue under the caller's company lock: the finalize event, the modules'
    finalize hooks and what the document books (journal entries, memo lots sold, credit
    settled). finalize_document runs it at once; a governed issue sent to the tax authority runs
    it once the authority accepts (celerp_docs.statutory). ``{"event_id", "shared_lots"}``."""
    from celerp.services import auto_je

    row = await _get_doc(session, company_id, entity_id, for_update=True)
    _initial_doc_state = dict(row.state)
    _user_id = actor_id
    doc_type = _initial_doc_state.get("doc_type", "")
    # The stored document names its own finalize event, so no caller can write another event
    # through here: a purchase order becomes a bill, every other document is finalized.
    event_type = "doc.converted_to_bill" if doc_type == "purchase_order" else "doc.finalized"
    _company = await session.get(Company, uuid.UUID(str(company_id)))
    _base_currency = ((_company.settings or {}).get("currency", "USD") if _company else "USD")
    shared_lots = (await _shared_lots(session, company_id, entity_id, _initial_doc_state)
                   if doc_type == "invoice" else [])
    _cn_invoice = await credit_note_original(session, company_id, _initial_doc_state, for_update=True)
    _cn_invoice_state = dict(_cn_invoice.state) if _cn_invoice is not None else None
    _scn_bill = await supplier_credit_original(session, company_id, _initial_doc_state, for_update=True)
    entry = await emit_event(
        session, company_id=company_id, entity_id=entity_id, entity_type="doc", event_type=event_type,
        data=finalize_data,
        actor_id=_user_id, location_id=None, source="api", idempotency_key=str(uuid.uuid4()), metadata_={},
    )
    _held_import = _initial_doc_state.get("issued_in") == IMPORTED
    if _held_import:
        # What the file says a credit note settled on its invoice is recorded now that both
        # are issued, as the same import records it where no tax authority obligation held them.
        await settle_imported_credit(session, company_id, _user_id, entity_id, _initial_doc_state)
    if _initial_doc_state.get("issued_in") and _initial_doc_state.get("import_treatment") == OPENING_BALANCES:
        # Issued before its import and already in the opening balances: it books nothing,
        # as the same import books nothing where no tax authority obligation held it.
        return {"event_id": entry.id, "shared_lots": shared_lots}
    # Modules react to the finalize before its entry is booked, so stock a module makes
    # for the document (manufacturing's make-on-finalize) is what the invoice is costed
    # and later fulfilled from.
    await fire_lifecycle(
        "doc_finalize_hook",
        session=session,
        entity_id=entity_id,
        doc_state=_initial_doc_state,
        company_id=company_id,
        user_id=_user_id,
        doc_type=doc_type,
    )
    # Auto-JE on finalize (invoices, direct bills, or convert to bill (POs))
    if doc_type == "invoice":
        # span_lots: the interactive finalize recognizes a line exceeding its bound
        # lot at the sibling lots that will actually be drawn; import/repair paths
        # stay on exact bound-lot pricing.
        with _named_as(_initial_doc_state.get("ref_id")):
            await auto_je.create_for_doc_finalized(session, company_id=company_id, user_id=_user_id, doc_id=entity_id, doc=_initial_doc_state, base_currency=_base_currency, span_lots=True)
        # A credit note an earlier release issued while this invoice was in draft is
        # settled now that the invoice stands again.
        from celerp_docs.legacy_credit_notes import settle_legacy_credit_notes  # noqa: PLC0415
        await settle_legacy_credit_notes(session, company_id, invoice_id=entity_id)
        # Finalizing is where the sale of goods out with the customer is confirmed: every
        # lot the invoice holds out on memo (a converted memo's lots, cross-lot siblings
        # included) and every memo_out lot a line binds is sold on the invoice's own number.
        # _refuse_unsellable_lots has refused any lot out on another memo, so only this
        # invoice's or its source memo's lots reach here.
        _cid = uuid.UUID(str(company_id))
        _bound = [_li.get("entity_id") or _li.get("item_id") for _li in _initial_doc_state.get("line_items", [])]
        _held = [p.entity_id for p in await _memo_allocation_items(session, company_id, entity_id)]
        for _eid in dict.fromkeys(e for e in _bound + _held if e):
            _iproj = await session.get(Projection, {"company_id": company_id, "entity_id": _eid})
            if _iproj and _iproj.state.get("status") == "memo_out":
                await emit_event(
                    session, company_id=_cid, entity_id=_eid, entity_type="item",
                    event_type="item.status.set",
                    data={"new_status": "sold", "source_doc_id": entity_id, "doc_number": finalize_data["ref_id"]},
                    actor_id=_user_id, location_id=None, source="invoice_finalize",
                    idempotency_key=str(uuid.uuid4()), metadata_={"doc_id": entity_id},
                )
    elif doc_type in _BILL_POSTED:
        # Bill conversion JE: debit expense/inventory accounts, credit accounts payable
        # Covers both PO->bill conversion and directly-created bills finalized directly.
        # Pass revert_count so cycle-aware idempotency keys are used on re-finalize.
        _revert_count = int(_initial_doc_state.get("revert_count", 0))
        await auto_je.restore_return_charges(session, company_id=company_id, user_id=_user_id, doc_id=entity_id,
                                             revert_count=_revert_count)
        with _named_as(_initial_doc_state.get("ref_id")):
            await auto_je.create_for_bill_conversion(session, company_id=company_id, user_id=_user_id, doc_id=entity_id, doc=_initial_doc_state, base_currency=_base_currency, revert_count=_revert_count)
        await _capitalise_landed_received(session, company_id, _user_id, entity_id, _initial_doc_state,
                                          f"fin:{_revert_count}")
    elif doc_type == "credit_note":
        if _cn_invoice_state is not None:
            credit_note_currency(_cn_invoice_state, _base_currency, _initial_doc_state.get("currency"),
                                 _initial_doc_state.get("conversion_rate"))
        await auto_je.create_for_credit_note_finalized(session, company_id=company_id, user_id=_user_id, doc_id=entity_id, doc=_initial_doc_state, base_currency=_base_currency,
                                                        settles=not _held_import)
        if not _held_import:
            # An imported credit note settled what its file says, never what its invoice
            # happens to owe today.
            await _settle_moved_cost(session, company_id, _user_id, entity_id, _initial_doc_state,
                                     f"cn-{entry.id}", "doc.finalized", await auto_je.entry_day(
                                         session, company_id, _initial_doc_state.get("issue_date")))
    elif doc_type == "debit_note":
        await auto_je.create_for_debit_note_finalized(session, company_id=company_id, user_id=_user_id,
                                                      doc_id=entity_id, doc=_initial_doc_state,
                                                      base_currency=_base_currency)
        if _scn_bill is not None:
            # A note against a bill settles it at once, as far as the bill still owes: the
            # same paired application a user makes by hand.
            amount = min(amount_due(_initial_doc_state), _payable_balance(_scn_bill.state))
            if amount > 0:
                await apply_credit_note(
                    session, company_id, entity_id, _scn_bill.entity_id, to_stored_float(amount),
                    payment_date=_initial_doc_state.get("issue_date"), actor_id=_user_id, source="api",
                    idempotency_key=_step_key(str(entry.id), "apply"))
    return {"event_id": entry.id, "shared_lots": shared_lots}


@router.post("/{entity_id}/finalize", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/docs"}, summary="Finalize a draft document so it is numbered, posted to the books and can be sent.")
@rerun_after_placing
async def finalize_doc(
    entity_id: str,
    company_id: str = Depends(get_current_company_id),
    _: None = require_permission("finalize_documents"),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    issued_elsewhere: IssuedElsewhere | None = None,
) -> dict:
    return await finalize_document(entity_id, company_id, user, session, commit=True,
                                   issued_elsewhere=issued_elsewhere)


async def void_document(entity_id: str, payload: DocVoidBody, company_id: str, user,
                        session: AsyncSession, *, commit: bool = True,
                        role: str | None = None, settings: dict | None = None,
                        statutory_operation_id: str | None = None) -> dict:
    """Void a finalized document. An issued governed document goes through a statutory void
    operation first (celerp_docs.statutory.open_void): while the tax authority is asked to
    cancel it the answer is ``{"cancelling": operation_id}`` and the document stays issued;
    the authority's cancellation voids it here with ``statutory_operation_id``."""
    from celerp.services import auto_je

    preview = await _get_doc(session, company_id, entity_id)
    linked = (str(preview.state.get("original_doc_id") or "")
              if preview.state.get("doc_type") == "debit_note" and preview.state.get("source_return") else "")
    row = await _get_doc_with_link(session, company_id, entity_id, linked)
    if row.state.get("doc_type") == "debit_note" and row.state.get("source_return") and (
            not linked or row.state.get("original_doc_id") != linked):
        raise HTTPException(status_code=409, detail=t("documents.err_already_submitted"))
    key, digest = _operation("void", entity_id, payload)
    if (done := await _earlier_run(session, company_id, key, event_type="doc.voided",
                                   entity_id=entity_id, digest=digest, with_event_id=True)) is not None:
        return done
    # A void document already reversed its entries: voiding it again would record "void" as
    # the status to restore, so unvoid could never bring it back.
    if row.state.get("status") == "void":
        raise HTTPException(status_code=409, detail=refusal(
            "docs.void_already_void",
            "This document is already void. To bring it back, unvoid it."))
    # Goods must be back before the paper can go void, or the stock records point
    # at a dead document with no UI path to bring the items home (the fulfillment
    # toolbar only renders on live statuses). Mirrors the revert-to-draft guards.
    delivered = None
    if row.state.get("fulfillment_status") in ("fulfilled", "partial"):
        delivered = HTTPException(status_code=409, detail=await goods_out_refusal(
            session, company_id, entity_id, row.state, catalog_refusal("documents.err_void_delivered")))
        if _unclearable(delivered.detail):
            raise delivered
    _reject_if_closed(row.state, "void it")
    if drawn := await _drawn_on(session, company_id, row.state):
        memo = _ref(row)
        raise HTTPException(status_code=409, detail=refusal(
            "docs.memo_void_while_drawn",
            f"Memo {memo} cannot be voided while its products are on invoice {drawn[0][0]}. Send them back to "
            "the memo or void that invoice first. To finish a memo whose products sold, close it instead.",
            memo=memo, invoice=drawn[0][0]))
    if row.state.get("doc_type") == "credit_note":
        await refuse_on_void_invoice(session, company_id, row.state)
    if row.state.get("doc_type") == "debit_note":
        await _refuse_void_under_supplier_credit(session, company_id, row.state)
    if (refused := await _undo_under_credit_note(session, company_id, row.state, entity_id, "void")) is not None:
        raise refused
    current_status = row.state.get("status")
    if current_status in ("paid", "partial") and not settled_by_credit_only(row.state):
        raise HTTPException(status_code=409, detail=await stripe_held_refusal(
            session, company_id, entity_id, row.state.get("payments") or [])
            or t("documents.err_cannot_void_document_with_payments_void"))
    if delivered is not None:
        raise delivered
    received = await _received_goods(session, company_id, entity_id, row.state)
    # Goods the document was imported with are opening stock: no receipt here brought them in,
    # so no void takes them back, whether they are still held or went back by return.
    if received and await _imported_receipt_held(session, company_id, entity_id):
        raise HTTPException(status_code=409, detail=refusal(
            "docs.void_imported_receipt",
            "This document cannot be voided: it was imported holding goods already in stock, which the "
            "opening balances carry. Send back any goods it still holds with Return Goods, then settle what "
            "it still owes with a payment."))
    # A document that sent back everything it received voids with its receipts and returns,
    # which net to nothing. A bill whose goods all came in on the purchase order it was made
    # from goes back to the order instead (below), which keeps them.
    emptied = await _sent_all_back(session, company_id, entity_id, row.state)
    moves = emptied and await _order_receipts_only(session, company_id, entity_id) is not True
    if received and not emptied:
        raise HTTPException(
            status_code=409,
            detail=t("docs.void_received_items"))
    # A bill made from a purchase order nets the order's receipt entries; voiding reverses
    # only the bill's own entries, so a receipt entry still posted (even one undone since)
    # would stay booked against a bill that owes nothing. Going back to the order settles it.
    if row.state.get("doc_type") == "bill" and not moves and await auto_je.receipts_void_leaves(
            session, company_id, entity_id):
        raise HTTPException(status_code=409, detail=refusal(
            "docs.void_order_receipt",
            "This bill cannot be voided: the purchase order it was made from booked its receipt, and voiding "
            "the bill would leave that entry standing. To cancel the bill, revert it to draft."))

    if row.state.get("doc_type") == "debit_note" and row.state.get("source_return"):
        if role is None or settings is None:
            raise HTTPException(status_code=403, detail=t("acct.not_authorized"))
        assert_role_permission(settings, role, "fulfill_documents")
        await _undo_supplier_return(session, company_id, user.id, entity_id, row.state)
    facts = row.state.get("legal_facts") or {}
    if statutory_operation_id is None and facts.get("operation") and not facts.get("issuing"):
        from celerp_docs.statutory import open_void  # noqa: PLC0415 (statutory imports routes)
        statutory_operation_id, cancelling = await open_void(session, company_id, entity_id, facts,
                                                             payload.reason, user.id)
        if cancelling:
            if commit:
                await session.commit()
            return {"cancelling": statutory_operation_id}
    event_data = payload.model_dump(exclude_none=True)
    event_data["pre_void_status"] = current_status
    if statutory_operation_id is not None:
        event_data["statutory_operation_id"] = statutory_operation_id
    # Reverse the recognition JEs before the doc goes void, symmetric with unvoid's
    # batch restore: leaving them posted would double-count once unvoid re-posts.
    # Voiding first also surfaces a locked-period refusal before anything else
    # mutates, mirroring the revert-to-draft ordering.
    await auto_je.void_for_doc_voided(session, company_id=company_id, user_id=user.id, doc_id=entity_id,
                                      goods_movements=moves)
    # A document of a locked period stays there, as its entries do; the day their reversal
    # posts on is where its tax returns carry the decrease.
    if reversed_on := await correction_day(session, company_id, row.state.get("issue_date")):
        event_data["reversed_on"] = reversed_on
    voided_on = reversed_on or await auto_je.entry_day(session, company_id, row.state.get("issue_date"))
    reopened, _ = await _return_to_source_memo(session, company_id=company_id, uid=user.id, owner=row)
    await _release_holds(session, company_id=company_id, uid=user.id, owner=row)
    entry = await emit_event(
        session, company_id=company_id, entity_id=entity_id, entity_type="doc", event_type="doc.voided",
        data=event_data, actor_id=user.id, location_id=None, source="api",
        idempotency_key=key, metadata_={"request": digest, "result": {"reopened_memos": reopened}},
    )
    await _settle_moved_cost(session, company_id, user.id, entity_id, row.state, f"void-{entry.id}", "doc.voided",
                             voided_on)
    if commit:
        await session.commit()
    return {"event_id": entry.id, "reopened_memos": reopened}


@router.post("/{entity_id}/void", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "idempotency_key", "x-celerp-agent-result-permissions": ["fulfill_documents"]}, summary="Void a finalized document, reversing its entries in the books.")
async def void_doc(entity_id: str, payload: DocVoidBody, company_id: str = Depends(get_current_company_id), _: None = require_permission("finalize_documents"), role: str = Depends(get_current_role), settings: dict = Depends(get_current_company_settings), user=Depends(get_current_user), session: AsyncSession = Depends(get_session)) -> dict:
    await _refuse_synced(session, company_id, entity_id)
    return await void_document(entity_id, payload, company_id, user, session,
                               commit=True, role=role, settings=settings)


async def _refuse_synced(session: AsyncSession, company_id, entity_id: str) -> None:
    """A document a connected company sent is that company's to change; this company
    answers it with a journal entry of its own."""
    from celerp.services.peer_journals import synced_source

    sender = await synced_source(session, uuid.UUID(str(company_id)), "doc", entity_id)
    if sender is not None:
        raise HTTPException(status_code=422, detail=catalog_refusal("documents.err_peer_synced", company=sender))

async def _settle_moved_cost(session, company_id, user_id, doc_id: str, state: dict, tag: str, trigger: str,
                             day: str) -> None:
    """Once an invoice stops standing (void, back to draft), settle any cost it still
    carries through cost moves (auto_je.reconcile_doc_cogs): goods another invoice
    shipped from its set-aside stay costed to that invoice, and goods it took the cost
    of stay costed while they are out with the customer.

    A credit note issued, voided, sent back to draft or restored changes how many goods
    its invoice holds (auto_je.credited_quantities), so the invoice is settled instead.
    A credit note can stop standing only while the invoice still holds the goods it gave
    up: goods that left stock since cannot be set aside again. What the invoice is owed
    follows the credit note too (_credit_note_owed), on ``day``: the day the operation's own
    entries carry, which its door decides."""
    from celerp.services import auto_je

    state = state or {}
    if state.get("doc_type") == "credit_note" and state.get("original_doc_id"):
        cn_id, cn_state = doc_id, state
        doc_id = str(state["original_doc_id"])
        invoice = await session.get(Projection, {"company_id": company_id, "entity_id": doc_id},
                                    populate_existing=True)
        invoice_state = (invoice.state if invoice is not None else None) or {}
        if invoice_state.get("status") in (None, "draft", "void"):
            return
        state = invoice_state
        if trigger in NO_LONGER_STANDS_EVENTS and await auto_je.held_short(session, company_id, doc_id, state):
            number = state.get("doc_number") or state.get("ref_id") or doc_id
            raise HTTPException(status_code=409, detail=(
                t("documents.err_credit_note_cannot_undone_goods_released", number=number)))
        await _credit_note_owed(session, company_id, user_id, cn_id, cn_state, invoice, tag, trigger, day)
    if state.get("doc_type") != "invoice":
        return
    try:
        await auto_je.reconcile_doc_cogs(session, company_id=company_id, user_id=user_id, doc_id=doc_id,
                                         cycle_tag=tag, ts=None, trigger=trigger)
    except Refused as exc:
        raise HTTPException(status_code=409, detail=refusal_detail(exc)) from exc


async def _credit_note_owed(session, company_id, user_id, cn_id: str, cn_state: dict, invoice: Projection,
                            tag: str, trigger: str, day: str) -> None:
    """Only an issued credit note reduces what its invoice is owed: issued (or restored
    from void to an issued status) it settles what the invoice still owes (or what its
    source says it settled, ``settles_invoice``), up to what the credit note is worth,
    and that amount is ``credited`` on both: owed by neither, so a later payment or refund recomputes around it and the credit note cannot spend it
    again. What is left of the credit note stays its balance, to apply or refund. Voided
    or sent back to draft it puts back what it settled. A draft has no accounting effect.
    Each effect is a doc.updated on the invoice naming the credit note, and the last one
    says whether the reduction stands, so a retried or repeated step changes nothing more.
    An older credit note reduced the balance when it was made; that reduction stands
    until it is undone. The cash-basis tax it moves is dated ``day``, the day the credit
    note's own entries carry for this step, so both land in the same return period."""
    from celerp.models.ledger import LedgerEntry

    if trigger == "doc.unvoided" and cn_state.get("pre_void_status") in (None, "draft"):
        return
    taking = trigger in ("doc.finalized", "doc.unvoided")
    effects = [e for e in (await session.execute(select(LedgerEntry).where(
        LedgerEntry.company_id == company_id, LedgerEntry.entity_id == invoice.entity_id,
        LedgerEntry.event_type == "doc.updated").order_by(LedgerEntry.id))).scalars()
        if (e.metadata_ or {}).get("source_credit_note") == cn_id]
    last = effects[-1] if effects else None
    reduced = last is not None and (last.metadata_ or {}).get("credit_note_effect", "reduced") == "reduced"
    if taking == reduced:
        return
    cn = await session.get(Projection, {"company_id": company_id, "entity_id": cn_id}, populate_existing=True)
    cn_now = (cn.state if cn is not None else None) or {}
    inv = invoice.state or {}
    currency = str(inv.get("currency") or "USD").upper()
    if taking:
        amount = settles_on_invoice(cn_now, _payable_balance(inv), _payable_balance(cn_now), currency)
    elif "credit_amount" in (last.metadata_ or {}):
        amount = round_money(to_decimal(last.metadata_["credit_amount"]), currency)
    else:
        amount = legacy_credit_reduction(last, inv)
    sign = 1 if taking else -1
    for doc, state, step in ((invoice.entity_id, inv, tag), (cn_id, cn_now, f"{tag}:credit-note")):
        credited = round_money(to_decimal(state.get("credited") or 0), currency)
        # An older credit note settled nothing on itself, so undoing it gives itself nothing back.
        moved = amount if taking or doc == invoice.entity_id else min(amount, credited)
        if doc == cn_id and not moved:
            continue
        # Credit put back is owed only past what payments and credit settled beyond the total
        # (a note that came for a refund the invoice has not seen yet).
        beyond = Decimal(0) if taking else min(moved, max(Decimal(0), -unsettled(state, state.get("amount_paid") or 0)[1]))
        await emit_credit_settlement(
            session, company_id, user_id, doc, state,
            outstanding=_payable_balance(state) - sign * moved - beyond, credited=credited + sign * moved,
            idempotency_key=f"credit-note-owed:{cn_id}:{step}",
            metadata={"source_credit_note": cn_id, "credit_note_effect": "reduced" if taking else "restored",
                      "credit_amount": to_stored_float(amount)})
    await session.refresh(invoice)
    from celerp.services import auto_je
    await auto_je.settle_cash_basis(session, company_id, user_id, [invoice.entity_id, cn_id], day)


def credit_note_currency(invoice_state: dict, base_currency: str, currency, rate) -> dict:
    """A credit note reverses its invoice's sale, so it carries the invoice's currency and
    rate: they are its defaults, and a different currency or rate is refused (422) naming
    the invoice's."""
    inv_currency = str(invoice_state.get("currency") or base_currency).upper()
    inv_rate = invoice_state.get("conversion_rate")
    if inv_rate in (None, "") and inv_currency == str(base_currency).upper():
        inv_rate = 1
    differs = currency not in (None, "") and str(currency).upper() != inv_currency
    if not differs and rate not in (None, "") and inv_rate not in (None, ""):
        differs = to_decimal(rate) != to_decimal(inv_rate)
    if differs:
        number = str(invoice_state.get("doc_number") or invoice_state.get("ref_id") or "")
        if inv_rate not in (None, ""):
            rate_text = f"{float(inv_rate):g}"
            raise HTTPException(status_code=422, detail=refusal(
                "credit_note.currency_differs_rate",
                f"A credit memo reverses its invoice's sale in the invoice's currency and rate: invoice {number} "
                f"is in {inv_currency} at rate {rate_text}. Leave the currency and rate as the invoice's.",
                invoice=number, currency=inv_currency, rate=rate_text))
        raise HTTPException(status_code=422, detail=refusal(
            "credit_note.currency_differs",
            f"A credit memo reverses its invoice's sale in the invoice's currency and rate: invoice {number} "
            f"is in {inv_currency}. Leave the currency and rate as the invoice's.",
            invoice=number, currency=inv_currency))
    out = {"currency": inv_currency}
    if invoice_state.get("conversion_rate") not in (None, ""):
        out["conversion_rate"] = invoice_state["conversion_rate"]
    return out


def legacy_credit_reduction(effect, invoice_state: dict) -> Decimal:
    """What a credit note made before credit notes recorded what they settled took off its
    invoice's balance: the fall in amount_outstanding its doc.updated ``effect`` recorded."""
    currency = str(invoice_state.get("currency") or "USD").upper()
    change = ((effect.data or {}).get("fields_changed") or {}).get("amount_outstanding") or {}
    before = change.get("old")
    before = invoice_state.get("total") or 0 if before in (None, "") else before
    return max(Decimal(0), round_money(to_decimal(before), currency) - round_money(to_decimal(change.get("new") or 0), currency))


_SETTLEMENT_STATUSES = frozenset({"final", "sent", "awaiting_payment", "partial", "paid"})


async def emit_credit_settlement(session, company_id, user_id, doc_id: str, state: dict, *, outstanding: Decimal,
                                 credited: Decimal, idempotency_key: str, metadata: dict,
                                 released: Decimal = Decimal(0)):
    """Record what an issued credit note settles on one document: its balance, its
    ``credited`` and, while the document stands, the status those make it (paid once
    nothing is owed, partial while part is settled). A document issued and sent stays sent
    until something is settled on it. A credit note that ``released`` what it still had
    open (its invoice is void) is closed: nothing was paid. The only writer of
    ``credited`` and ``released``."""
    outstanding, credited = max(Decimal(0), outstanding), max(Decimal(0), credited)
    fields = {
        "amount_outstanding": {"old": state.get("amount_outstanding"), "new": to_stored_float(outstanding)},
        "credited": {"old": state.get("credited"), "new": to_stored_float(credited)},
    }
    current = state.get("status")
    if released > 0:
        fields["released"] = {"old": state.get("released"), "new": to_stored_float(released)}
        fields["status"] = {"old": current, "new": "closed"}
    elif current in _SETTLEMENT_STATUSES:
        status = payment_status({"doc_type": state.get("doc_type"), "credited": credited}, to_decimal(state.get("amount_paid") or 0), outstanding)
        if status != current and not (status == "final" and current not in ("partial", "paid")):
            fields["status"] = {"old": current, "new": status}
    return await emit_event(
        session, company_id=company_id, entity_id=doc_id, entity_type="doc", event_type="doc.updated",
        data={"fields_changed": fields}, actor_id=user_id, location_id=None, source="api",
        idempotency_key=idempotency_key, metadata_=metadata)


def settled_by_credit_only(state: dict) -> bool:
    """Paid or partial through an issued credit note alone, with no payment on it: undoing
    it needs no payment voided first."""
    return (state.get("status") in ("partial", "paid") and not to_float(state.get("amount_paid") or 0)
            and to_float(state.get("credited") or 0) > 0)


async def credit_note_original(session, company_id, data: dict, *, for_update: bool = False) -> Projection | None:
    """The invoice a credit note credits: an issued (or since voided) invoice of this
    company. An id that names nothing in this company, a document of another type, or an
    invoice still in draft is refused (422) on every writer that sets it: create, edit,
    finalize, and the single and batch import. A void invoice passes here and is handled by
    its own rules (refuse_on_void_invoice, close_credit_on_void_invoice). None when the
    document is not a credit note or names no invoice."""
    if data.get("doc_type") != "credit_note" or not data.get("original_doc_id"):
        return None
    original = str(data["original_doc_id"])
    if for_update:
        row = (await lock_projections(session, company_id, [original])).get(original)
    else:
        row = await session.get(Projection, {"company_id": company_id, "entity_id": original})
    state = (row.state if row is not None and row.entity_type == "doc" else None) or {}
    number = str(state.get("doc_number") or state.get("ref_id") or original.removeprefix("doc:"))
    if not state:
        raise HTTPException(status_code=422, detail=refusal(
            "credit_note.original_missing",
            f"This credit memo names {number} as the invoice it credits, but no document {number} exists in "
            f"this company. Create or import that invoice here first, then the credit memo.", invoice=number))
    if state.get("doc_type") != "invoice":
        raise HTTPException(status_code=422, detail=refusal(
            "credit_note.original_not_invoice",
            f"This credit memo names {number}, which is not an invoice. A credit memo credits an invoice: "
            f"choose the invoice it credits. To reduce what a bill owes, return the goods on the bill.",
            document=number))
    if state.get("status") in (None, "draft"):
        raise HTTPException(status_code=422, detail=refusal(
            "credit_note.original_not_issued",
            f"This credit memo credits invoice {number}, which is still a draft. Finalize the invoice first, "
            f"then the credit memo.", invoice=number))
    if sent_unissued(state):
        raise HTTPException(status_code=422, detail=catalog_refusal(
            "credit_note.original_sent_not_issued", invoice=number))
    return row


async def supplier_credit_original(session, company_id, data: dict, *, for_update: bool = False) -> Projection | None:
    """The bill or purchase order a supplier credit note is issued against: an issued one of
    this company, from the same supplier and in the same currency, or the note is refused
    (409) on create and finalize. None when the document is not a supplier credit note or
    names no bill."""
    if data.get("doc_type") != "debit_note" or not data.get("original_doc_id"):
        return None
    original = str(data["original_doc_id"])
    if for_update:
        row = (await lock_projections(session, company_id, [original])).get(original)
    else:
        row = await session.get(Projection, {"company_id": company_id, "entity_id": original})
    state = (row.state if row is not None and row.entity_type == "doc" else None) or {}
    number = str(state.get("doc_number") or state.get("ref_id") or original.removeprefix("doc:"))
    if (state.get("doc_type") not in _NOTE_APPLICATIONS["debit_note"].targets
            or state.get("status") in (None, "draft", "void")
            or (data.get("contact_id") or "") != (state.get("contact_id") or "")
            or (data.get("currency") or state.get("currency")) != state.get("currency")):
        raise HTTPException(status_code=409, detail=refusal(
            "debit_note.original_mismatch",
            f"A vendor credit memo is issued against an issued bill or purchase order from the same supplier, "
            f"in the same currency. {number} is not one: choose another bill, or leave the bill empty.",
            document=number))
    return row


async def refuse_on_void_invoice(session, company_id, cn: dict) -> None:
    """A credit note reverses part of its invoice's sale. Once that invoice is void the
    sale no longer exists, so nothing is refunded, applied or restored against the
    credit note (409). A supplier credit note's bill is never voided while the note is
    issued (_undo_under_credit_note), so it has no such case."""
    original = str(cn.get("original_doc_id") or "") if cn.get("doc_type") == "credit_note" else ""
    invoice = await session.get(Projection, {"company_id": company_id, "entity_id": original}) if original else None
    if invoice is None or (invoice.state or {}).get("status") != "void":
        return
    number = str(cn.get("doc_number") or cn.get("ref_id") or "")
    inv_number = str(invoice.state.get("doc_number") or invoice.state.get("ref_id") or original)
    raise HTTPException(status_code=409, detail=refusal(
        "credit_note.invoice_void",
        f"Credit memo {number} credits invoice {inv_number}, which is void. The sale no longer exists, "
        f"so nothing is refunded, applied or restored against the credit memo.",
        credit_note=number, invoice=inv_number))


async def _issued_credit_note_rows(session, company_id, invoice_id: str,
                                   note_type: str = "credit_note", as_locked: bool = False) -> list[Projection]:
    """The issued (not draft, not void) credit notes against an invoice, or with ``note_type``
    debit_note the supplier credit notes against a bill or purchase order. ``as_locked`` judges
    each note as this transaction first locked it (company_lock.locked_state): as a refusal
    leaves it."""
    rows = (await session.execute(select(Projection).where(
        Projection.company_id == company_id, Projection.entity_type == "doc",
        Projection.state["doc_type"].as_string() == note_type,
        Projection.state["original_doc_id"].as_string() == invoice_id,
    ).order_by(Projection.entity_id))).scalars().all()
    return [r for r in rows if ((as_locked and locked_state(session, r.entity_id)) or r.state or {}).get("status")
            not in (None, "draft", "void")]


async def invoices_credited(session, company_id, invoice_ids: list[str]) -> set[str]:
    """Which of ``invoice_ids`` a credit note of the company names, whatever its status: one
    search for a batch, where _issued_credit_note_rows makes one for each invoice."""
    original = Projection.state["original_doc_id"].as_string()
    return set((await session.execute(select(original).where(
        Projection.company_id == company_id, Projection.entity_type == "doc",
        Projection.state["doc_type"].as_string() == "credit_note", among(original, invoice_ids)))).scalars())


async def refund_credit_awaited(session, company_id, invoice_id: str, state: dict) -> Decimal:
    """The room an invoice (*state*) has for an online payment beyond what it owes: what its
    issued credit notes settled on it for refunds their source made (``settled_refunds``)
    that have not reached it yet, less what is already paid and credited beyond its total.
    The payment those refunds give back was made whole, so an online payment lands on the
    invoice up to what it owes plus this (apply_doc_payment), and each refund then takes its
    part back off the payment: the invoice ends as its source settled it whichever of the
    note, the payment and the refund comes first. A refund reaches the invoice under its own
    id, or under it with a suffix when a person applied it there; one taken back again
    awaits once more."""
    from celerp.models.ledger import LedgerEntry

    awaited: dict[str, list[Decimal]] = {}
    for note in await _issued_credit_note_rows(session, company_id, invoice_id):
        left = to_decimal((note.state or {}).get("credited") or 0)
        for refund_id, amount in ((note.state or {}).get("settled_refunds") or {}).items():
            part = min(left, to_decimal(amount))
            awaited.setdefault(refund_id, []).append(part)
            left = money_total([left, -part])
    if not any(money_total(parts) for parts in awaited.values()):
        return Decimal(0)
    for event_type, data in (await session.execute(select(LedgerEntry.event_type, LedgerEntry.data).where(
            LedgerEntry.company_id == company_id, LedgerEntry.entity_id == invoice_id,
            LedgerEntry.event_type.in_(REFUND_EVENTS)))).all():
        reached = str((data or {}).get("refund_id") or "")
        for refund_id in awaited:
            if reached == refund_id or reached.startswith(f"{refund_id}:"):
                awaited[refund_id].append(to_decimal(data["amount"]) * (-1 if event_type == "doc.payment.refunded" else 1))
    _paid, beyond = unsettled(state, state.get("amount_paid") or 0)
    return max(Decimal(0), money_total([*(max(Decimal(0), money_total(parts)) for parts in awaited.values()),
                                        min(Decimal(0), beyond)]))


async def credit_applications(session, company_id, documents: dict[str, dict]) -> dict[str, list[tuple[str, dict, Decimal]]]:
    """Every issued credit note that credits each of ``documents`` (entity id -> state), as (note id,
    note, what of the note credits it, in the note's currency): an invoice's credit notes, a bill's
    or purchase order's supplier credit notes (_NOTE_APPLICATIONS). A note credits a document what
    it settled there: its live applications there (apply_credit_note's payments, the finalize
    auto-application of a supplier credit note among them, voided ones left out) and, issued
    against the document (``original_doc_id``), what its issue set off on it (credited_amount,
    the figure the note's own balance is computed from). A note issued against a document is
    listed even when it settled nothing there; a note neither issued against nor applied to a
    document credits it nothing."""
    methods = {target: spec.target_method for spec in _NOTE_APPLICATIONS.values() for target in spec.targets}
    note_types = {target: note_type for note_type, spec in _NOTE_APPLICATIONS.items() for target in spec.targets}
    kinds = {doc_id: canonical_doc_type(str(state.get("doc_type"))) for doc_id, state in documents.items()}
    credited = [doc_id for doc_id, kind in kinds.items() if kind in note_types]
    linked = (await session.execute(select(Projection.entity_id, Projection.state).where(
        Projection.company_id == company_id, Projection.entity_type == "doc",
        Projection.state["doc_type"].as_string().in_(set(note_types.values())),
        Projection.state["original_doc_id"].as_string().in_(credited)))).all() if credited else []
    applied: dict[str, dict[str, list]] = {doc_id: {} for doc_id in documents}
    for doc_id, state in documents.items():
        method = methods.get(kinds[doc_id])
        for p in state.get("payments") or []:
            if (method and isinstance(p, dict) and p.get("method") == method
                    and p.get("status") != "voided" and p.get("source_doc_id")):
                applied[doc_id].setdefault(p["source_doc_id"], []).append(p["amount"])
    wanted = {n for by_note in applied.values() for n in by_note}
    notes = dict((await session.execute(select(Projection.entity_id, Projection.state).where(
        Projection.company_id == company_id, Projection.entity_id.in_(wanted)))).all()) if wanted else {}
    out: dict[str, list[tuple[str, dict, Decimal]]] = {doc_id: [] for doc_id in documents}
    for note_id, note in linked:
        if (note.get("status") not in (None, "draft", "void")
                and note.get("doc_type") == note_types[kinds[note["original_doc_id"]]]):
            doc_id = note["original_doc_id"]
            out[doc_id].append((note_id, note, money_total(
                (credited_amount(note), *applied[doc_id].pop(note_id, ())))))
    for doc_id, by_note in applied.items():
        for note_id, amounts in by_note.items():
            note = notes.get(note_id) or {}
            if (note.get("original_doc_id") != doc_id and note.get("status") not in (None, "draft", "void")
                    and to_decimal(note.get("total")) > 0):
                out[doc_id].append((note_id, note, money_total(amounts)))
    return out


async def issued_credit_notes(session, company_id, invoice_id: str, note_type: str = "credit_note",
                              as_locked: bool = False) -> list[str]:
    """The numbers of the issued notes of ``note_type`` against a document."""
    return sorted(str(r.state.get("doc_number") or r.state.get("ref_id") or r.entity_id)
                  for r in await _issued_credit_note_rows(session, company_id, invoice_id, note_type, as_locked))


def imported_settlement_free(data: dict) -> dict:
    """An imported snapshot without ``credited``: what a credit note settled is recomputed
    from the imported credit notes (settle_imported_credit), never taken from the file, so
    a file exported from Celerp imports as it is."""
    return {k: v for k, v in data.items() if k != "credited"} if "credited" in data else data


async def check_imported_snapshot(session, company_id, entity_id: str, data: dict, base_currency: str, *,
                                  credited: bool = True) -> None:
    """Refuse (422) an imported invoice or credit note whose figures cannot be true, before
    anything is written: more paid (refunded, on a credit note) than its total or less than
    0, which no posting could book without inventing a figure, or a credit note in another
    currency or rate than its invoice, refused as creating one is (credit_note_currency),
    checked from either side so an invoice arriving after an older credit note against it
    is held to it too. A credit note is refused unless its original is an issued invoice
    of this company (credit_note_original), and a draft or void document that says it was
    paid is refused: only an issued document holds a payment. Shared by the single and the
    batch import."""
    doc_type = data.get("doc_type")
    currency = str(data.get("currency") or base_currency).upper()
    number = str(data.get("doc_number") or data.get("ref_id") or entity_id.removeprefix("doc:"))
    status = str(data.get("status") or "draft")
    if status in UNISSUED_STATUSES and (to_decimal(data.get("amount_paid") or 0) != 0 or data.get("payments")):
        raise HTTPException(status_code=422, detail=refusal(
            "doc_import.settlement_not_issued",
            f"Document {number} is {status} but says it was paid. A {status} document holds no payment: "
            f"import it as issued, or import it without the paid amount.", number=number, status=status))
    if doc_type not in ("invoice", "credit_note"):
        return
    paid = round_money(to_decimal(data.get("amount_paid") or 0), currency)
    total = round_money(to_decimal(data.get("total") or 0), currency)
    params = {"number": number, "paid": f"{paid} {currency}", "total": f"{total} {currency}"}
    if paid < 0:
        raise HTTPException(status_code=422, detail=refusal(
            "doc_import.paid_negative",
            f"Document {number} says {params['paid']} was paid. The paid amount cannot be below 0.", **params))
    if paid > total:
        if doc_type == "invoice":
            raise HTTPException(status_code=422, detail=refusal(
                "doc_import.paid_over_total",
                f"Invoice {number} says {params['paid']} was paid on a total of {params['total']}. The paid amount "
                f"cannot exceed the invoice total: import any overpayment as a credit memo.", **params))
        raise HTTPException(status_code=422, detail=refusal(
            "doc_import.refunded_over_total",
            f"Credit memo {number} says {params['paid']} was refunded on a total of {params['total']}. The "
            f"refunded amount cannot exceed the credit memo total.", **params))
    if (invoice := await credit_note_original(session, company_id, data)) is not None:
        credit_note_currency(invoice.state, base_currency, data.get("currency"), data.get("conversion_rate"))
    elif credited and doc_type == "invoice" and data.get("status") not in (None, "draft"):
        for row in await _issued_credit_note_rows(session, company_id, entity_id):
            credit_note_currency(data, base_currency, row.state.get("currency"), row.state.get("conversion_rate"))


@holding
async def close_credit_on_void_invoice(session, company_id, user_id, cn_id: str) -> None:
    """Close an issued credit note whose invoice is void. The sale it reversed no longer
    stands, so it keeps only what it already paid out (refunded or applied), which its
    entry still books against the receivable and that payout settled; what it still had
    open is released (auto_je.release_credit_note_open) and is never refunded or applied
    (refuse_on_void_invoice); the credit note reads closed with ``released`` on record. Shared by every place a credit note meets a void invoice:
    the import of either document and the settlement of earlier credit notes. Running it again
    changes nothing."""
    from celerp.services import auto_je

    row = await session.get(Projection, {"company_id": company_id, "entity_id": cn_id}, populate_existing=True)
    note = (row.state if row else None) or {}
    if note.get("status") in (None, "draft", "void"):
        return
    currency = str(note.get("currency") or "USD").upper()
    left = round_money(to_decimal(note.get("amount_outstanding") or 0), currency)
    if left <= 0:
        return
    company = await session.get(Company, company_id)
    await auto_je.release_credit_note_open(
        session, company_id=company_id, user_id=user_id, doc_id=cn_id, doc=note, amount=left,
        base_currency=(company.settings.get("currency", "USD") if company else "USD"))
    await emit_credit_settlement(
        session, company_id, user_id, cn_id, note, outstanding=Decimal(0),
        credited=round_money(to_decimal(note.get("credited") or 0), currency),
        idempotency_key=f"credit-note-void-invoice:{cn_id}",
        metadata={"credit_note_effect": "released", "released_amount": to_stored_float(left)}, released=left)


async def settle_imported_credit(session, company_id, user_id, entity_id: str, data: dict) -> None:
    """Record what each issued credit note settled between an imported invoice and the
    credit notes against it, once both are in. Both snapshots already
    carry their balances; the credit note's total, less what was paid out of it and what it
    still has open, is what it settled, up to what the invoice's balance does not explain
    (total less paid, outstanding and what other credit notes settled). That amount is
    ``credited`` on both, through the same settlement step an issued credit note takes, so
    voiding it later puts it back. What the credit note claims beyond that, the invoice
    never took off its balance, so it stays open on the credit note as the customer's
    credit.

    A credit note is imported only after its invoice (credit_note_original). What one on a
    void invoice claims, or one an older release imported first, is booked against retained
    earnings (auto_je.create_for_imported_used); the latter is reversed
    (auto_je.void_imported_used) once its invoice comes in and takes it off its own
    balance. One whose invoice is void is then closed (close_credit_on_void_invoice). A credit
    note the opening balances hold (OPENING_BALANCES) books nothing of it.

    A draft settles nothing, so a document a tax authority obligation holds as a draft at
    import is settled here once it is issued (complete_finalize)."""
    from celerp.services import auto_je

    if data.get("doc_type") == "credit_note" and data.get("original_doc_id"):
        pairs = [(str(data["original_doc_id"]), entity_id)]
    elif data.get("doc_type") == "invoice":
        pairs = [(entity_id, r.entity_id) for r in await _issued_credit_note_rows(session, company_id, entity_id)]
    else:
        return
    for invoice_id, cn_id in pairs:
        invoice = await session.get(Projection, {"company_id": company_id, "entity_id": invoice_id}, populate_existing=True)
        cn = await session.get(Projection, {"company_id": company_id, "entity_id": cn_id}, populate_existing=True)
        inv, note = (invoice.state if invoice else None) or {}, (cn.state if cn else None) or {}
        if note.get("status") in (None, "draft", "void"):
            continue
        currency = str(note.get("currency") or inv.get("currency") or "USD").upper()

        claimed = max(Decimal(0), round_money(amount_due(note), currency) - round_money(note.get("amount_paid") or 0, currency)
                      - round_money(note.get("amount_outstanding") or 0, currency) - round_money(note.get("credited") or 0, currency))
        if inv.get("status") in (None, "draft", "void"):
            if claimed > 0 and cn_id == entity_id and note.get("import_treatment") != OPENING_BALANCES:
                company = await session.get(Company, company_id)
                await auto_je.create_for_imported_used(
                    session, company_id=company_id, user_id=user_id, doc_id=cn_id, doc=note, amount=claimed,
                    base_currency=(company.settings.get("currency", "USD") if company else "USD"))
            if inv.get("status") == "void":
                await close_credit_on_void_invoice(session, company_id, user_id, cn_id)
            continue
        if claimed <= 0:
            continue
        settled = min(claimed, max(Decimal(0), round_money(amount_due(inv), currency) - round_money(inv.get("amount_paid") or 0, currency)
                                   - round_money(inv.get("amount_outstanding") or 0, currency) - round_money(inv.get("credited") or 0, currency)))
        metadata = {"source_credit_note": cn_id, "credit_note_effect": "reduced",
                    "credit_amount": to_stored_float(settled), "imported": True}
        if settled:
            await emit_credit_settlement(session, company_id, user_id, invoice_id, inv,
                                         outstanding=round_money(inv.get("amount_outstanding") or 0, currency),
                                         credited=round_money(inv.get("credited") or 0, currency) + settled,
                                         idempotency_key=f"credit-note-import:{cn_id}", metadata=metadata)
        await emit_credit_settlement(session, company_id, user_id, cn_id, note,
                                     outstanding=round_money(note.get("amount_outstanding") or 0, currency) + claimed - settled,
                                     credited=round_money(note.get("credited") or 0, currency) + settled,
                                     idempotency_key=f"credit-note-import:{cn_id}:credit-note",
                                     metadata=metadata if settled else {"imported": True})
        await auto_je.void_imported_used(session, company_id=company_id, user_id=user_id, doc_id=cn_id)


async def _undo_under_credit_note(session, company_id, state: dict, invoice_id: str, action: str,
                                  as_locked: bool = False) -> HTTPException | None:
    """An invoice is undone only after the credit notes issued against it, as its payments are,
    and a bill or purchase order only after the supplier credit notes issued against it: the
    refusal while any is issued, else None."""
    doc_type = state.get("doc_type")
    if doc_type not in ("invoice", *_NOTE_APPLICATIONS["debit_note"].targets):
        return None
    supplier = doc_type != "invoice"
    numbers = await issued_credit_notes(session, company_id, invoice_id,
                                        "debit_note" if supplier else "credit_note", as_locked)
    if not numbers:
        return None
    listed = ", ".join(numbers)
    undone = "voided" if action == "void" else "reverted to draft"
    if supplier:
        return HTTPException(status_code=409, detail=refusal(
            f"docs.{action}_under_supplier_credit_note",
            f"This document cannot be {undone}: vendor credit memos {listed} are issued against it. "
            f"Void those vendor credit memos first, then try again.", numbers=listed))
    return HTTPException(status_code=409, detail=await goods_out_refusal(session, company_id, invoice_id, state, refusal(
        f"docs.{action}_under_credit_note",
        f"This invoice cannot be {undone}: credit memos {listed} are issued against it. Void those "
        f"credit memos first, then try again.", numbers=listed)))


@router.post("/{entity_id}/close", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "idempotency_key"}, summary="Close a memo whose goods are all resolved so it leaves the open list.")
async def close_doc(entity_id: str, payload: DocCloseBody, company_id: str = Depends(get_current_company_id), _: None = require_permission("finalize_documents"), user=Depends(get_current_user), session: AsyncSession = Depends(get_session)) -> dict:
    """Terminal Close for a resolved memo: the paper leaves the "partially
    fulfilled" limbo once every stone has been sold, kept, or returned to stock.
    Reversible via /reopen. Memo-only, live-status-only, and refused with a
    product count while any line is still out at the customer (memo_out)."""
    row = await _get_doc(session, company_id, entity_id, for_update=True)
    key, digest = _operation("close", entity_id, payload)
    if (done := await _earlier_run(session, company_id, key, event_type="doc.closed",
                                   entity_id=entity_id, digest=digest)) is not None:
        return done
    state = row.state
    if state.get("doc_type") != "memo":
        raise HTTPException(status_code=422, detail=t("documents.err_close_not_memo"))
    # Denylist, not an issued-only allowlist: a memo can reach "partial" from a
    # deposit payment and stays resolvable, so only draft/void/converted/already-
    # closed are excluded.
    if state.get("status") in ("draft", "void", "converted", "closed"):
        raise HTTPException(status_code=409, detail=t("documents.err_close_memo_status"))
    # Resolution is per-item memo_out, NOT fulfillment_status (a "fulfilled" memo
    # is all-memo_out = all still at the customer = maximally unresolved). Mirror
    # convert's per-line read.
    # Resolution reads the memo's true allocation set (every item stamped
    # status_doc_id==this memo), not just line_items: a cross-lot sibling fulfill drew
    # from another lot of the same SKU carries the stamp but never appears in line_items,
    # and leaving it out silently closes a memo with stock still out at the customer.
    pending = 0
    for item_proj in await _memo_allocation_items(session, company_id, entity_id):
        item_status = item_proj.state.get("status")
        # Still out at the customer, or held reserved-from THIS memo: both are
        # unresolved allocations of this paper and must be settled before Close.
        if item_status == "memo_out" or item_status == "reserved":
            pending += 1
    if pending:
        raise HTTPException(status_code=409, detail=refusal(
            "docs.close_goods_out",
            f"This memo cannot be closed while {pending} product(s) are still out or held on it. "
            "Sell or return them first.", count=pending))
    if draft := next((number for number, status in await _drawn_on(session, company_id, state)
                      if status == "draft"), None):
        memo = _ref(row)
        raise HTTPException(status_code=409, detail=refusal(
            "docs.close_drawn_draft",
            f"Memo {memo} can't be closed while draft invoice {draft} holds its products. Finalize that "
            "invoice or send them back to the memo, then close the memo.", memo=memo, invoice=draft))
    # A fully paid memo has already settled: bulk payment brought it to "paid" and there is
    # nothing left to resolve by closing. Read status from the locked fresh row above, so a
    # payment that committed after any earlier unlocked read is seen here; refuse rather than
    # letting Close write a doc.closed onto settled paper.
    if state.get("status") == "paid":
        raise HTTPException(
            status_code=409,
            detail=t("documents.err_close_memo_paid"),
        )
    event_data = payload.model_dump(exclude_none=True)
    event_data["pre_close_status"] = state.get("status")
    entry = await emit_event(
        session, company_id=company_id, entity_id=entity_id, entity_type="doc", event_type="doc.closed",
        data=event_data, actor_id=user.id, location_id=None, source="api",
        idempotency_key=key, metadata_={"request": digest},
    )
    await session.commit()
    return {"event_id": entry.id}


@router.post("/{entity_id}/reopen", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "idempotency_key"}, summary="Reopen a closed memo, putting it back to the status it had before.")
async def reopen_doc(entity_id: str, payload: DocReopenBody, company_id: str = Depends(get_current_company_id), _: None = require_permission("finalize_documents"), user=Depends(get_current_user), session: AsyncSession = Depends(get_session)) -> dict:
    """Undo a Close: restore the memo to the status it held before closing."""
    row = await _get_doc(session, company_id, entity_id, for_update=True)
    key, digest = _operation("reopen", entity_id, payload)
    if (done := await _earlier_run(session, company_id, key, event_type="doc.reopened",
                                   entity_id=entity_id, digest=digest)) is not None:
        return done
    if row.state.get("status") != "closed":
        raise HTTPException(status_code=409, detail=t("documents.err_reopen_not_closed"))
    if row.state.get("doc_type") != "memo":
        number = str(row.state.get("doc_number") or row.state.get("ref_id") or entity_id)
        raise HTTPException(status_code=409, detail=refusal(
            "docs.reopen_memo_only",
            f"Only a closed memo can be reopened. {number} closed because its invoice is void and stays closed; "
            "to credit the customer, issue a new credit memo on a live invoice.", document=number))
    restored = row.state.get("pre_close_status") or "final"
    await require_moving_fits_units(session, company_id, entity_id, "doc", {**row.state, "status": restored})
    event_data = payload.model_dump(exclude_none=True)
    event_data["restored_status"] = restored
    entry = await emit_event(
        session, company_id=company_id, entity_id=entity_id, entity_type="doc", event_type="doc.reopened",
        data=event_data, actor_id=user.id, location_id=None, source="api",
        idempotency_key=key, metadata_={"request": digest},
    )
    await session.commit()
    return {"event_id": entry.id}


def _memo_rate_problems(row: Projection) -> list[dict]:
    """What stops a tax rate being set on an issued memo, in the draw's order (draw_problems):
    a status goods cannot be invoiced from (alone), a payment, no tax amount without a rate left."""
    memo, memo_ref = row.state, _ref(row)
    no_unrated_tax = refusal(
        "docs.memo_rate_no_unrated_tax",
        f"Memo {memo_ref} has no tax amount without a rate left to invoice, so its tax rate stays as issued.",
        memo=memo_ref)
    if memo.get("doc_type") != "memo" or memo.get("status") not in MEMO_DRAW_STATUSES:
        return [no_unrated_tax]
    problems = []
    if paid := _memo_payment_refusal(row, "docs.memo_rate_paid", "set its tax rate"):
        problems.append(paid)
    if not memo_fixed_amounts(memo, {})["tax"]:
        problems.append(no_unrated_tax)
    return problems


@router.post("/{entity_id}/tax-rate", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "idempotency_key"}, summary="Work out the tax of an issued memo entered as an amount at a chosen tax rate.")
async def set_memo_tax_rate(
    entity_id: str,
    body: MemoTaxRateBody,
    company_id: str = Depends(get_current_company_id),
    _: None = require_permission("edit_documents"),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Work out the tax of an issued memo, entered as an amount with no rate, at a rate instead
    (memo_tax_rate_money), so part of the memo can be invoiced. With ``dry_run``, the figures it
    would store and their binding, writing nothing and holding no lock. A memo whose rate cannot
    be set is refused for that alone (its preview was refused too, so there is no binding to
    compare); otherwise the write stores only the preview whose binding it sends."""
    if not body.dry_run:
        # Company, then the memo: the order every writer of these rows takes.
        await locked_company(session, company_id)
    row = await _get_doc(session, company_id, entity_id, for_update=not body.dry_run)
    refuse_issued_change(row.state, "doc.updated")
    key, digest = _operation("memo-tax-rate", entity_id, body)
    if not body.dry_run and (done := await _earlier_run(session, company_id, key, event_type="doc.updated",
                                                       entity_id=entity_id, digest=digest,
                                                       with_event_id=True)) is not None:
        return {"version": done["event_id"], **done}
    if problems := _memo_rate_problems(row):
        raise HTTPException(status_code=409, detail={**problems[0], "also": problems[1:]})
    binding = preview_binding([row], body)
    money = memo_tax_rate_money(row.state, body.tax_rate)
    figures = {k: money[k] for k in DOC_TOTAL_FIELDS}
    if body.dry_run:
        return {**figures, "binding": binding}
    if body.binding != binding:
        memo_ref = _ref(row)
        raise HTTPException(status_code=409, detail=refusal(
            "docs.memo_rate_preview_differs",
            f"Memo {memo_ref} or the rate entered changed after the preview. Check the new preview, then save again.",
            memo=memo_ref))
    previous = row.state.get("tax")
    fields = {k: {"old": row.state.get(k), "new": v} for k, v in {"tax_rate": body.tax_rate, **figures}.items()
              if row.state.get(k) != v}
    result = {"tax_rate": body.tax_rate, "previous_tax": previous, **figures}
    entry = await emit_event(
        session, company_id=company_id, entity_id=entity_id, entity_type="doc", event_type="doc.updated",
        data={"fields_changed": fields}, actor_id=user.id, location_id=None, source="memo_tax_rate",
        idempotency_key=key, metadata_={"request": digest, "result": result})
    await session.commit()
    return {"event_id": entry.id, "version": entry.id, **result}


@dataclass(frozen=True)
class RevertCheck:
    """Every reason a document cannot go back to draft now, as (reason, refusal) in the order
    Revert to Draft answers them, and how it goes back once nothing is refused: to its
    purchase order (``to_order``), or having sent back all it received (``emptied``)."""
    refusals: tuple[tuple[str, HTTPException], ...]
    to_order: bool = False
    emptied: bool = False

    @property
    def reasons(self) -> list[str]:
        return [reason for reason, _ in self.refusals]


def _refuse(refusals: list, reason: str, detail) -> None:
    """Add one reason Revert to Draft is refused, with the refusal it answers."""
    refusals.append((reason, HTTPException(status_code=409, detail=detail)))


# The refusal no step clears: report it. It answers ahead of every refusal a step clears, so
# the user is never sent to take a step (voiding a payment) that still ends at it.
_UNCLEARABLE = "error.cogs_line_unknown_out"


def _unclearable(detail) -> bool:
    return isinstance(detail, dict) and detail.get("message_key") == _UNCLEARABLE


async def goods_out_refusal(session, company_id, entity_id: str, state: dict, refused: dict) -> dict:
    """``refused``, the refusal of Void or Revert to Draft naming the step that clears it (Set
    as available, voiding a credit note), unless goods the document shipped are on none of its
    lines. That step books their cost again and is refused then too
    (auto_je._recognized_by_account), so the answer is that refusal's: report it."""
    from celerp.services.auto_je import unplaced_shipments

    unplaced = await unplaced_shipments(session, company_id, entity_id, state)
    return catalog_refusal(_UNCLEARABLE, **unplaced) if unplaced else refused


async def revert_check(session, company_id, entity_id: str, state: dict, units: list[dict],
                       as_locked: bool = False) -> RevertCheck:
    """The one rule for Revert to Draft. The route answers the first refusal (one no step clears
    comes first), GET /docs/{id}
    lists the reasons (``revert_refused``) and the document page offers the button from them
    (REVERT_HIDDEN_BY), and a refusal that would send the user to Revert to Draft picks its
    advice from them (auto_je._recognized_by_account). Only the freight a returned bill folded
    into its lots is judged later, as it goes back, under the locks on those lots. ``as_locked``
    judges the document and its credit notes as this transaction first locked them: as they
    stand again once a refusal undoes it. ``units`` are the company's units as the caller
    reads them (units.require_moving_fits), so only the revert itself takes the company lock."""
    if as_locked:
        state = locked_state(session, entity_id) or state
    refusals: list[tuple[str, HTTPException]] = []

    if (under_note := await _undo_under_credit_note(session, company_id, state, entity_id, "revert",
                                                    as_locked)) is not None:
        refusals.append(("credit_note", under_note))
    # A note a return raised holds the return's credit, so a draft of it could be edited or
    # deleted while the bill stays settled by it. Voiding it takes the return back instead.
    if state.get("doc_type") == "debit_note" and state.get("source_return"):
        _refuse(refusals, "return_note", refusal(
            "debit_note.revert_return",
            "This vendor credit memo was raised by a return, so it cannot go back to draft. To undo "
            "the return, void the credit memo: the goods go back into stock and the bill owes them again."))
    # Inbound docs (bill, consignment_in) can also revert from received/fulfilled statuses.
    _is_inbound = state.get("doc_type", "") in INBOUND_DOC_TYPES
    revertable = INBOUND_DRAFT_REVERT_STATUSES if _is_inbound else DRAFT_REVERT_STATUSES
    to_order = False
    # A document that sent back everything it received reverts too: a bill whose goods all came
    # in on the purchase order it was made from goes back to the order, which keeps them, and
    # any other reverses its receipts and returns with it. A bill that received goods itself
    # after it was made from an order has no draft to go back to that holds them, so it is voided.
    # Goods the document was imported with are opening stock, which no revert takes back.
    received = await _received_goods(session, company_id, entity_id, state)
    if received and await _imported_receipt_held(session, company_id, entity_id):
        _refuse(refusals, "imported_receipt", refusal(
            "docs.revert_imported_receipt",
            "This document cannot go back to draft: it was imported holding goods already in stock, which "
            "the opening balances carry. Send back any goods it still holds with Return Goods, then settle "
            "what it still owes with a payment."))
    emptied = _is_inbound and await _sent_all_back(session, company_id, entity_id, state)
    if emptied and state.get("doc_type") == "bill":
        on_order = await _order_receipts_only(session, company_id, entity_id)
        if on_order is False:
            _refuse(refusals, "returned_bill", refusal(
                "docs.revert_returned_bill",
                "This bill cannot go back to draft: goods were received on it after it was made from its "
                "purchase order. To cancel the bill, void it."))
        to_order = on_order is True
    if to_order or emptied:
        revertable = revertable | DRAFT_REVERT_RETURNED
    # Payments make a document paid or partial, so they alone refuse it there: once they are
    # voided it is back in a status that reverts.
    paid = to_float(state.get("amount_paid", 0) or 0) != 0
    status = state.get("status")
    if status not in revertable and not settled_by_credit_only(state) and not (paid and status in ("partial", "paid")):
        _refuse(refusals, "status", refusal(
            "documents.err_revert_status",
            "Only a finalized, sent or awaiting-payment document can go back to Draft. This one is already "
            "a draft, paid or void."))
    # Payments Stripe holds are taken off only by a refund in Stripe, never voided here.
    if paid and (held := await stripe_held_refusal(session, company_id, entity_id, state.get("payments") or [])):
        _refuse(refusals, "stripe_payments", held)
    elif paid:
        _refuse(refusals, "payments", refusal(
            "documents.err_revert_has_payments",
            "This document has payments, so it can't go back to Draft. Void the payments first."))
    # Both blocks below name the button on the document's lines that clears them, so the
    # user is sent to the action rather than left to guess where goods are returned.
    if received and not (to_order or emptied):
        _refuse(refusals, "received", refusal(
            "docs.revert_received_in_stock",
            "Cannot revert to draft while goods received on this document are still in stock. "
            "Select those lines and use Return Goods first, then revert."))
    if drawn := await _drawn_on(session, company_id, state, _numbers_or_recorded):
        memo = str(state.get("ref_id") or state.get("doc_number") or entity_id)
        _refuse(refusals, "drawn", refusal(
            "docs.memo_revert_while_drawn",
            f"Memo {memo} can't go back to Draft while its products are on invoice {drawn[0][0]}. Send them "
            "back to the memo or void that invoice first. To finish a memo whose products sold, close it instead.",
            memo=memo, invoice=drawn[0][0]))
    # Fulfilled items are tracked in state["fulfilled_items"]; each entry with a non-null
    # item_id is an inventory item that is now out on memo or sold.
    if any(fi.get("item_id") is not None for fi in state.get("fulfilled_items") or []):
        _refuse(refusals, "out", await goods_out_refusal(session, company_id, entity_id, state, refusal(
            "docs.revert_lines_out",
            "Cannot revert to draft while lines are still out on memo or sold. "
            "Select those lines and use Set as available first, then revert.")))
    try:
        await require_moving_fits(session, company_id, entity_id, "doc", {**state, "status": "draft"}, units)
    except HTTPException as exc:
        refusals.append(("units", exc))
    refusals.sort(key=lambda reason: not _unclearable(reason[1].detail))
    return RevertCheck(tuple(refusals), to_order=to_order, emptied=emptied)


@router.post("/{entity_id}/revert-to-draft", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "idempotency_key"}, summary="Put a finalized document back to draft so it can be edited.")
async def revert_doc_to_draft(entity_id: str, payload: DocRevertBody, company_id: str = Depends(get_current_company_id), _: None = require_permission("finalize_documents"), user=Depends(get_current_user), session: AsyncSession = Depends(get_session)) -> dict:
    from celerp.services import auto_je

    # The company lock comes before the document's: restoring a purchase order's number checks it.
    await lock_company(session, company_id)
    row = await _get_doc(session, company_id, entity_id, for_update=True)
    refuse_issued_change(row.state, "doc.reverted_to_draft")
    key, digest = _operation("revert-to-draft", entity_id, payload)
    if (done := await _earlier_run(session, company_id, key, event_type="doc.reverted_to_draft",
                                   entity_id=entity_id, digest=digest)) is not None:
        return done
    state = row.state
    previous_status = state.get("status")
    check = await revert_check(session, company_id, entity_id, state, await get_company_units(session, company_id))
    if check.refusals:
        raise check.refusals[0][1]
    to_order, emptied = check.to_order, check.emptied

    event_data: dict = {"reverted_by": str(user.id), "previous_status": previous_status}
    if payload.reason:
        event_data["reason"] = payload.reason
    # The revert restates the document's own period, so the lock is evaluated
    # against that date even when no posted finalize JE exists to void.
    _doc_date = state.get("finalized_at") or state.get("issue_date")
    if _doc_date:
        event_data["ts"] = str(_doc_date)[:10]

    # A bill made from a purchase order goes back to that order under the order's number. When
    # another record holds that number, the order is that record (an imported bill names its
    # imported order), so this bill was never it: it goes back to a draft bill under its own number.
    extra_data: dict = {}
    po_ref = strip_number(str(state.get("source_po_ref") or ""))
    if state.get("doc_type") == "bill" and (po_ref or to_order) and not (
            po_ref and await number_holder(session, company_id, po_ref, exclude_entity_id=entity_id)):
        extra_data["doc_type"] = "purchase_order"
        if po_ref:
            extra_data["ref_id"] = require_storable_number(po_ref)

    # Void the finalize JE first: it raises when the entry's date sits in a
    # locked period, and nothing may mutate before that check passes.
    # Pass current revert_count (before this revert increments it).
    current_revert_count = int(state.get("revert_count", 0))
    # Its landed cost is taken off every lot holding it, which first has to be all of it.
    lineage_lots = await _bill_lineage(session, company_id, state) if to_order or emptied else []
    if (folded := await _folded_freight(session, company_id, entity_id, lineage_lots)) is not None:
        raise HTTPException(status_code=409, detail=folded)
    await auto_je.void_for_doc_finalized(session, company_id=company_id, user_id=user.id, doc_id=entity_id,
                                         revert_count=current_revert_count, goods_movements=not to_order)
    if to_order:
        await auto_je.reverse_return_charges(session, company_id=company_id, user_id=user.id, doc_id=entity_id,
                                             revert_count=current_revert_count)
    if to_order or emptied:
        # The bill's landed cost goes with it. Going back to its order, the goods stay, so its
        # capitalisation is reversed here: what the lots still hold in stock goes back to
        # clearing and what returns and sales expensed comes back off stock shrinkage. Otherwise
        # the bill's own receipt and return entries were reversed above, landed cost included.
        lots = [row for row, _, _ in lineage_lots]
        if to_order:
            returned = {x.get("returned_lot_id") or x["item_id"] for x in state.get("returned_items") or []}
            freight = await _bill_freight(session, company_id, entity_id, state,
                                          await auto_je.company_currency(session, company_id))
            await auto_je.void_landed_capitalisation(
                session, company_id=company_id, user_id=user.id, doc_id=entity_id,
                undo_key=f"revert-{current_revert_count}",
                held_by_lot={r.entity_id: _landed_held(entity_id, [r.state]) for r in lots if in_stock(r.state)},
                lots=_landed_let_go(entity_id, freight, lineage_lots, returned),
                trigger="doc.reverted_to_draft", reason=f"Reversed: {entity_id} reverted to draft",
                sent_back=sum(_landed_held(entity_id, (r.state for r in lots if r.entity_id in returned)).values()),
            )
        await _drop_landed(session, company_id, user.id, entity_id, lots, f"revert-{current_revert_count}")
    entry = await emit_event(
        session, company_id=company_id, entity_id=entity_id, entity_type="doc",
        event_type="doc.reverted_to_draft",
        data={**event_data, **extra_data},
        actor_id=user.id, location_id=None, source="api",
        idempotency_key=key, metadata_={"request": digest},
    )
    await _settle_moved_cost(session, company_id, user.id, entity_id, state, f"revert-{entry.id}",
                             "doc.reverted_to_draft", await auto_je.entry_day(session, company_id, event_data.get("ts")))
    await session.commit()
    return {"event_id": entry.id}


class DocRenumberBody(BaseModel):
    ref_id: str


@router.post("/{entity_id}/renumber", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-result-permissions": ["view_inventory_costs"], "x-celerp-agent-check": "/docs"}, summary="Change the number shown on a document.")
async def renumber_doc(
    entity_id: str,
    payload: DocRenumberBody,
    company_id: str = Depends(get_current_company_id),
    _: None = require_permission("edit_documents"),
    user=Depends(get_current_user),
    role: str = Depends(get_current_role),
    settings: dict = Depends(get_current_company_settings),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Change the display number (ref_id / doc_number) of any non-void document.

    The internal entity_id (storage key) is never changed. Only the ref_id field
    in the document state is updated. Uniqueness is enforced across all doc
    ref_ids in the company (state scan, not entity_id lookup).

    Voided documents are immutable records and cannot be renumbered.
    """
    row = await _get_doc(session, company_id, entity_id, for_update=True)
    state = row.state
    refuse_issued_change(state, "doc.renumbered")
    if state.get("status") == "void":
        raise HTTPException(status_code=409, detail=t("documents.err_renumber_void"))

    new_ref = await require_number_free(session, company_id, payload.ref_id, exclude_entity_id=entity_id)
    old_ref = state.get("ref_id") or ""
    if new_ref == old_ref:
        # No-op: return current state without emitting an event
        return shown_state(row.state, settings, role) | {"id": entity_id}

    entry = await emit_event(
        session,
        company_id=company_id,
        entity_id=entity_id,
        entity_type="doc",
        event_type="doc.renumbered",
        data={"fields_changed": {
            "ref_id": {"old": old_ref, "new": new_ref},
            "doc_number": {"old": old_ref, "new": new_ref},
        }},
        actor_id=user.id,
        location_id=None,
        source="api",
        idempotency_key=str(uuid.uuid4()),
        metadata_={},
    )
    await session.commit()

    updated = await _get_doc(session, company_id, entity_id)
    return shown_state(updated.state, settings, role) | {"id": entity_id}


@router.post("/{entity_id}/unvoid", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "idempotency_key"}, summary="Restore a voided document to the status it had before it was voided.")
async def unvoid_doc(entity_id: str, payload: DocUnvoidBody, company_id: str = Depends(get_current_company_id), _: None = require_permission("finalize_documents"), user=Depends(get_current_user), session: AsyncSession = Depends(get_session)) -> dict:
    from celerp.services import auto_je

    row = await _get_doc(session, company_id, entity_id, for_update=True)
    key, digest = _operation("unvoid", entity_id, payload)
    if (done := await _earlier_run(session, company_id, key, event_type="doc.unvoided",
                                   entity_id=entity_id, digest=digest)) is not None:
        return done
    state = row.state
    if state.get("status") != "void":
        raise HTTPException(status_code=409, detail=refusal(
            "docs.unvoid_not_void", "This document is not void, so there is nothing to unvoid."))
    restored_status = state.get("pre_void_status")
    if not restored_status:
        raise HTTPException(status_code=409, detail=t("documents.err_unvoid_legacy"))
    if restored_status not in UNISSUED_STATUSES:
        # Unvoiding an issued document issues it again, under the tax rules it would be issued under today.
        auto_je.refuse_unissuable_taxes(await current_settings(session, company_id), state.get("doc_type"), state)
    # Voiding gave every drawn line's goods back to its memo, and a converted invoice's goods
    # back to the memo it was converted from, unless that memo was converted to it again.
    drawn = next((li["drawn_from"] for li in state.get("line_items") or []
                  if isinstance(li, dict) and li.get("drawn_from")), None)
    legacy = None if drawn else await converted_from_memo(session, company_id, entity_id, state)
    memo = await session.get(Projection, {"company_id": company_id, "entity_id": legacy}) if legacy else None
    if drawn or (memo is not None and memo.state.get("converted_to") != entity_id):
        number = (drawn or {}).get("memo_number") or (_ref(memo) if memo is not None else "")
        raise HTTPException(status_code=409, detail=refusal(
            "documents.unvoid_conversion_undone",
            f"The goods on this invoice went back to memo {number} when it was voided. "
            f"Invoice them from the memo again.", memo=number))
    if state.get("doc_type") == "credit_note":
        await refuse_on_void_invoice(session, company_id, state)
    if state.get("doc_type") == "debit_note":
        # Voiding a note a return raised took the return back, so the goods are in stock and
        # the bill owes them again: there is no credit left to restore.
        if state.get("source_return"):
            raise HTTPException(status_code=409, detail=refusal(
                "debit_note.unvoid_return",
                "This vendor credit memo was raised by a return, and voiding it took the return back: the "
                "goods are in stock again. To send them back, use Return items on the bill."))
        await supplier_credit_original(session, company_id, state, for_update=True)
    await require_moving_fits_units(session, company_id, entity_id, "doc", {**state, "status": restored_status})

    # Restored in a savepoint, so a refusal that can only be read off the restored books
    # leaves nothing behind.
    restore = await session.begin_nested()
    entry = await emit_event(
        session, company_id=company_id, entity_id=entity_id, entity_type="doc",
        event_type="doc.unvoided",
        data={"unvoided_by": str(user.id), "restored_status": restored_status},
        actor_id=user.id, location_id=None, source="api",
        idempotency_key=key, metadata_={"request": digest},
    )
    # Restore the JEs the void reversed (idempotent - uses doc-scoped keys).
    await auto_je.create_for_doc_unvoided(session, company_id=company_id, user_id=user.id, doc_id=entity_id,
                                          goods_movements=await _sent_all_back(session, company_id, entity_id,
                                                                               state))
    if state.get("doc_type") == "credit_note" and not [
            je for je in await _posted_journal_entries(session, company_id, entity_id)
            if je[len(f"je:auto:{entity_id}:"):].split(":")[0] == "fin"]:
        # Voided before credit notes posted their entry, it posts it now, as issued today.
        _cn_company = await session.get(Company, company_id)
        await auto_je.create_for_credit_note_finalized(
            session, company_id=company_id, user_id=user.id, doc_id=entity_id, doc=state, settles=True,
            base_currency=(_cn_company.settings or {}).get("currency", "USD") if _cn_company else "USD",
            ts=await auto_je.entry_day(session, company_id))
    # Consigned goods that went back to the consignor while the invoice was void are
    # theirs again, so the invoice cannot stand on them.
    if state.get("doc_type") == "invoice" and (
            taken := await auto_je.taken_back_by_consignor(session, company_id, entity_id, state)):
        await restore.rollback()
        raise HTTPException(status_code=409, detail=refusal(
            "consignment.unvoid.returned",
            f"This invoice cannot be restored: goods it was selling went back to the consignor on "
            f"{', '.join(taken)} while it was void. Create a new invoice for the goods still held.",
            consignments=", ".join(taken)))
    await restore.commit()
    if state.get("doc_type") == "credit_note":
        await _settle_moved_cost(session, company_id, user.id, entity_id, state, f"unvoid-{entry.id}",
                                 "doc.unvoided", await correction_day(session, company_id, state.get("issue_date"))
                                 or await auto_je.entry_day(session, company_id, state.get("issue_date")))
    if state.get("doc_type") == "invoice":
        # Cost corrections made while the invoice was void apply once it stands again.
        try:
            await auto_je.reconcile_doc_cogs(
                session, company_id=company_id, user_id=user.id, doc_id=entity_id,
                cycle_tag=f"unvoid-{entry.id}", ts=None, trigger="doc.unvoided",
            )
        except Refused as exc:
            raise HTTPException(status_code=409, detail=refusal_detail(exc)) from exc

    await session.commit()
    return {"event_id": entry.id}


async def _posted_journal_entries(session: AsyncSession, company_id: str, entity_id: str) -> list[str]:
    """The journal entries posted for a document, void ones included.

    Void ones count. Reverting a finalized document to draft reverses its
    postings but keeps both the entry and its reversal, because the books keep
    their history; the document is then deletable by status while the journal
    still names it, and deleting it leaves entries pointing at a document nothing
    can resolve.

    Entries are found by the id every automatic posting is minted with,
    `je:auto:{doc_id}:{op}` (`celerp/services/auto_je.py`), the same prefix match
    payment recording uses below. The match escapes `_` and `%`, so a document id
    carrying either cannot widen it. This finds entries posted FOR the
    document, which is not the same as every entry that mentions it: a credit
    note applied to an invoice posts under the invoice's id, and is unreachable
    here by design, because applying a credit note requires finalising it and a
    finalised document is refused a line earlier.
    """
    rows = await session.execute(
        select(Projection.entity_id)
        .where(
            Projection.company_id == company_id,
            Projection.entity_type == "journal_entry",
            Projection.entity_id.startswith(f"je:auto:{entity_id}:", autoescape=True),
        )
        .order_by(Projection.entity_id)
    )
    return list(rows.scalars().all())


def _first_few(names: list[str], limit: int = 5) -> str:
    """The names, capped, so a refusal about fifty documents is still readable."""
    if len(names) <= limit:
        return ", ".join(names)
    return f"{', '.join(names[:limit])} and {len(names) - limit} more"


@router.delete("/bulk-draft", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/docs"}, summary="Delete several draft documents at once.")
async def bulk_delete_drafts(
    doc_ids: str,
    company_id: str = Depends(get_current_company_id),
    _: None = require_permission("delete_documents"),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Delete multiple draft documents in one request. Non-draft docs are skipped (not an error).

    A document that has posted to the books refuses the whole batch and nothing is
    deleted. A successful bulk delete reloads the page, so a partly done one has
    nowhere left to say what it skipped, and the reader would be left believing
    every ticked document is gone.
    """
    ids = [x.strip() for x in doc_ids.split(",") if x.strip()]
    if not ids:
        raise HTTPException(status_code=422, detail=t("documents.err_no_docs_selected"))
    from celerp.models.ledger import LedgerEntry
    import sqlalchemy as _sa
    # Locked and read fresh, so a finalize that committed while this waited is seen.
    # Only a document is deleted here: a draft item or List sharing the ID space
    # is skipped like any other non-draft-document ID.
    rows = await lock_projections(session, company_id, ids)
    drafts = [row for eid in dict.fromkeys(ids)
              if (row := rows.get(eid)) is not None and row.entity_type == "doc" and row.state.get("status") == "draft"]

    for row in drafts:
        refuse_issued_change(row.state, "doc.deleted")
    posted = [row.state.get("ref_id") or row.state.get("doc_number") or row.entity_id
              for row in drafts
              if await _posted_journal_entries(session, company_id, row.entity_id)]
    if posted:
        raise HTTPException(
            status_code=422,
            detail=t("documents.err_delete_posted_many", docs=_first_few(posted)),
        )

    deleted, reopened = [], []
    for row in drafts:
        eid = row.entity_id
        reopened += (await _return_to_source_memo(session, company_id=company_id, uid=user.id, owner=row))[0]
        await _release_holds(session, company_id=company_id, uid=user.id, owner=row)
        await session.execute(_sa.delete(Projection).where(Projection.company_id == company_id, Projection.entity_id == eid))
        await session.execute(_sa.delete(LedgerEntry).where(LedgerEntry.company_id == company_id, LedgerEntry.entity_id == eid))
        deleted.append(eid)
    await session.commit()
    return {"deleted": deleted, "count": len(deleted), "reopened_memos": reopened}


@router.delete("/{entity_id}", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/docs"}, summary="Delete a draft document.")
async def delete_doc(entity_id: str, company_id: str = Depends(get_current_company_id), _: None = require_permission("delete_documents"), user=Depends(get_current_user), session: AsyncSession = Depends(get_session)) -> dict:
    row = await _get_doc(session, company_id, entity_id, for_update=True)
    refuse_issued_change(row.state, "doc.deleted")
    if row.state.get("status") != "draft":
        raise HTTPException(status_code=409, detail=t("documents.err_delete_not_draft"))
    entries = await _posted_journal_entries(session, company_id, entity_id)
    if entries:
        raise HTTPException(
            status_code=409,
            detail=t("documents.err_delete_posted", entries=_first_few(entries)),
        )
    from celerp.models.ledger import LedgerEntry
    import sqlalchemy as _sa
    reopened, _ = await _return_to_source_memo(session, company_id=company_id, uid=user.id, owner=row)
    await _release_holds(session, company_id=company_id, uid=user.id, owner=row)
    await session.execute(_sa.delete(Projection).where(Projection.company_id == company_id, Projection.entity_id == entity_id))
    await session.execute(_sa.delete(LedgerEntry).where(LedgerEntry.company_id == company_id, LedgerEntry.entity_id == entity_id))
    await session.commit()
    return {"deleted": entity_id, "reopened_memos": reopened}


async def _alloc_payment_index(session, company_id, payments: list,
                               key_doc_id: str | None = None,
                               key_type: str | None = None) -> int:
    """Next payment index: past the list, past any index field already in use,
    and past any index a journal entry was ever minted with under key_type.

    A payment's index field is its identity (journal-entry ids and idempotency
    keys embed it). Deletions used to compact the list, so on docs compacted
    before tombstoning, len() alone can land on an index whose JE key already
    exists - the new payment's JE would silently dedupe and post nothing.
    """
    idx = max(len(payments),
              1 + max((int(p.get("index") or 0) for p in payments), default=-1))
    if key_doc_id and key_type:
        from celerp.services.je_keys import je_minted
        while await je_minted(session, company_id, key_doc_id, f"{key_type}:{idx}"):
            idx += 1
    return idx


async def books_currency_still(session, company_id, base: str) -> str:
    """*base*, or 422 when the company now keeps its books in another currency. The
    company is read FOR SHARE, so a settings change either committed first and is seen
    here, or waits for the caller's transaction."""
    company = (await session.execute(
        select(Company).where(Company.id == company_id).with_for_update(read=True)
        .execution_options(populate_existing=True))).scalar_one_or_none()
    current = books_currency((company.settings or {}) if company else {})
    if base != current:
        raise HTTPException(status_code=422, detail=catalog_refusal("error.books_currency_changed", base=base, current=current))
    return current


async def _books_still_kept(session, company_id, doc_state: dict, books: tuple[str, Decimal]) -> tuple[str, float]:
    """The (base currency, document rate) a payment's *books* post on, or 422 when they no
    longer describe the ledger: the company now keeps its books in another currency, or
    the document now converts into them at another rate. Called under the document's row
    lock with its locked state."""
    base, rate = books
    current = await books_currency_still(session, company_id, base)
    current_rate = _require_doc_rate_http(doc_state, current)
    if rate != current_rate:
        raise HTTPException(status_code=422, detail=catalog_refusal("documents.err_payment_rate", rate=rate, current_rate=current_rate))
    return base, float(rate)


async def require_payment_bank_currency(session, company_id, bank_code: str, doc_currency: str, base: str) -> None:
    """Refuse a payment or refund of a *doc_currency* document through a bank account kept
    in a third currency: the bank line carries the amount in the account's own currency
    (auto_je.payment_bank_fx), known only when that is the document's or the books'."""
    from celerp.services.journal_accounts import bank_currencies
    bank_currency = (await bank_currencies(session, company_id)).get(bank_code)
    if bank_currency and bank_currency not in (str(doc_currency).upper(), str(base).upper()):
        raise HTTPException(status_code=422, detail=catalog_refusal(
            "documents.err_payment_bank_currency", bank_currency=bank_currency,
            doc_currency=str(doc_currency).upper(),
            currencies=[str(doc_currency).upper(), str(base).upper()]))


def _fund_allocation(given: dict | None, amount: Decimal, currency: str) -> list[tuple[str | None, float]] | None:
    """A payment's explicit split by fund as (fund or None, amount) pairs: no share below
    zero, the shares adding up to the payment. Each share is held to its fund's open part
    when the payment posts (journal_accounts.fund_open_shares)."""
    from celerp.services.peer_lines import UNRESTRICTED

    if not given:
        return None
    shares = [(None if fund == UNRESTRICTED else fund, round_money(share, currency)) for fund, share in given.items()]
    allocated = sum((share for _, share in shares), Decimal(0))
    if any(share < 0 for _, share in shares) or allocated != amount:
        raise HTTPException(status_code=422, detail=catalog_refusal(
            "fund.payment_allocation_total", allocated=str(allocated), amount=str(amount), currency=currency))
    return [(fund, to_stored_float(share)) for fund, share in shares]


def holds_online_payment(doc_state: dict, reference: str | None) -> bool:
    """Whether the document holds the online payment *reference*: a payment's identity is
    its provider's charge id, never the free text a manual payment carries. A deleted
    payment does not hold it: deleting a mistaken payment frees its charge to be recorded
    again."""
    return any(records_receipt(p, reference) and p.get("status") != DELETED for p in doc_state.get("payments", []))


async def apply_doc_payment(session, company_id, entity_id: str, body: dict,
                            *, source: str, actor_id, idempotency_key: str,
                            request: str | None = None, commit: bool = True, moves_cash: bool = True,
                            books: tuple[str, Decimal] | None = None):
    """Record a payment against a doc: guard, emit doc.payment.received, post the cash
    JE, fire the payment lifecycle hook. Shared by the manual route and online payment
    so a Stripe payment lands identically to a hand-entered one. Commits per success and
    returns (event, applied_amount) - the applied amount is the value that actually
    landed under the row lock (post-clamp), which bulk uses to report and decrement.

    Takes the doc row under SELECT ... FOR UPDATE and validates against that fresh,
    committed read: the doc-row lock is the single serializer across every payment
    path and across connections, so two recorders on one doc are ordered at the row
    and cannot compute a duplicate or colliding payment_index.

    The money moves through ``bank_account``, which must be able to hold it. Only a
    migration passes ``moves_cash=False``, for an imported debit note, for the amount a
    document was paid before its source books started, and for tax a customer withheld
    from an invoice: each settles the document against its own receivable or payable
    account, or the withholding tax account, so no money moves.

    *books* is the (base currency, document rate) the payment posts on when the caller
    already holds them - an online payment keeps the books its payment page opened with,
    while they still match the company's and the document's (_books_still_kept); otherwise
    they are the company's and the document's now."""
    from celerp.services import auto_je

    row = await _get_doc(session, company_id, entity_id, for_update=True)
    replay = await find_event_by_idempotency(session, company_id, idempotency_key)
    if replay is not None:
        if request is not None:
            _check_replay(replay, event_type="doc.payment.received", digest=request, entity_id=entity_id)
        elif replay.event_type != "doc.payment.received" or replay.entity_id != entity_id:
            raise HTTPException(status_code=409, detail=catalog_refusal("documents.err_already_submitted"))
        # Match emit_event's duplicate-race contract so callers can distinguish a
        # replay from a newly applied payment without changing this function's return shape.
        replay.was_deduped = True
        return replay, to_float((replay.data or {}).get("amount") or 0)
    doc_state = dict(row.state)
    refuse_issued_change(doc_state, "doc.payment.received")
    # Before every status check, so a memo in any payable or paid status says why.
    if drawn := await _drawn_on(session, company_id, doc_state):
        memo = _ref(row)
        raise HTTPException(status_code=409, detail=refusal(
            "docs.memo_payment_while_drawn",
            f"Memo {memo} can't take a payment while its products are on invoice {drawn[0][0]}. Record the "
            "payment on that invoice instead.", memo=memo, invoice=drawn[0][0]))
    if doc_state.get("doc_type") in NON_FINANCIAL_DOC_TYPES:
        raise HTTPException(status_code=409, detail=catalog_refusal("documents.err_no_money_doc"))
    if doc_state.get("status") not in PAYABLE_STATUSES:
        raise HTTPException(status_code=409, detail=not_payable(doc_state))
    # Replay guard for online payments: the same Stripe charge delivered twice records
    # exactly once. A manual payment's reference is free text two instalments may share.
    if body.get("method") == STRIPE and holds_allocation(doc_state, allocation_of(body)):
        raise HTTPException(status_code=409, detail=catalog_refusal("documents.err_payment_recorded"))
    doc_currency = str(doc_state.get("currency") or "USD").upper()
    payment_currency = str(body.get("currency") or doc_currency).upper()
    if payment_currency != doc_currency:
        raise HTTPException(
            status_code=422,
            detail=catalog_refusal("documents.err_payment_currency", payment_currency=payment_currency, doc_currency=doc_currency),
        )
    body["currency"] = doc_currency
    owed_d = outstanding_d = _payable_balance(doc_state)
    if body.get("method") == STRIPE:
        outstanding_d = money_total([outstanding_d, round_money(
            await refund_credit_awaited(session, company_id, entity_id, doc_state), doc_currency)])
    if outstanding_d <= 0:
        raise HTTPException(status_code=409, detail=catalog_refusal("documents.err_invoice_paid"))
    amount_d = money_value(body["amount"], doc_currency, zero_ok=True)
    if amount_d <= 0:
        raise HTTPException(status_code=422, detail=catalog_refusal("documents.err_payment_amount_positive"))
    if amount_d > outstanding_d:
        raise HTTPException(
            status_code=409,
            detail=catalog_refusal("documents.err_payment_too_much", amount=to_stored_float(amount_d),
                     outstanding=to_stored_float(outstanding_d)),
        )
    withheld_d = Decimal(0)
    if body.get("withheld"):
        _settings = (await session.get(Company, company_id)).settings or {}
        body["withheld"] = payment_withheld(
            doc_state, body["withheld"], _date.fromisoformat(body["payment_date"]), _settings)
        withheld_d = money_total(to_decimal(w["amount"]) for w in body["withheld"])
        if amount_d + withheld_d > outstanding_d:
            raise HTTPException(status_code=422, detail=catalog_refusal(
                "documents.err_withheld_too_much", amount=to_stored_float(amount_d),
                withheld=to_stored_float(withheld_d), gross=to_stored_float(amount_d + withheld_d),
                outstanding=to_stored_float(outstanding_d)))
        # The payment settles the gross: the cash and what the payer kept back for the authority.
        amount_d = money_total((amount_d, withheld_d))
    else:
        body.pop("withheld", None)
    amount = to_stored_float(amount_d)
    body["amount"] = amount
    allocation = _fund_allocation(body.get("fund_allocation"), amount_d, doc_currency)
    bank_code = body.get("bank_account")
    if not bank_code:
        raise HTTPException(status_code=422, detail=catalog_refusal("documents.err_bank_account_required"))
    if moves_cash:
        await require_settlement_account(session, company_id, bank_code)
    body["currency"] = doc_currency
    # A payment carries its own rate because the rate moves between issuing a
    # foreign-currency document and being paid for it. On a document in the
    # company's own currency there is nothing to convert, so any rate other
    # than 1 restates the receipt: 100 banked as 3500. Refused before the
    # event is written, the same way finalization refuses it on the document.
    if books is not None:
        from celerp_docs.routes_payments import require_online_deposit_account
        await require_online_deposit_account(session, company_id, bank_code)
        _base_currency, _document_rate = await _books_still_kept(session, company_id, doc_state, books)
    else:
        _company = await session.get(Company, company_id)
        _base_currency = (_company.settings.get("currency", "USD") if _company else "USD")
        _document_rate = float(_require_doc_rate_http(doc_state, _base_currency))
    if body.get("currency") == _base_currency and body.get("conversion_rate") not in (None, "") \
            and to_decimal(body["conversion_rate"]) != 1:
        raise HTTPException(
            status_code=422,
            detail=catalog_refusal("error.rate_not_one_for_base", base=_base_currency, raw=body["conversion_rate"]),
        )
    if moves_cash:
        await require_payment_bank_currency(session, company_id, bank_code, doc_currency, _base_currency)
    body["remaining_balance"] = to_stored_float(max(Decimal(0), owed_d - amount_d))
    payment_index = await _alloc_payment_index(
        session, company_id, doc_state.get("payments", []),
        key_doc_id=entity_id, key_type="invoice.paid")
    body["index"] = payment_index
    # The receivable was raised at the document's rate and can only be cleared at that
    # rate; the bank moves at the rate the cash actually converted at. A payer who
    # records no rate of their own settled at the document's rate, so the two agree
    # and no difference arises. Kept with the payment, so every refund and void of it
    # reverses exactly this (posted_books).
    books = PaymentBooks(
        bank_account=bank_code, base_currency=_base_currency, doc_rate=_document_rate,
        settlement_rate=(float(checked_exchange_rate(body["conversion_rate"]))
                         if body.get("conversion_rate") not in (None, "") else _document_rate))
    body["books"] = asdict(books)
    entry = await emit_event(
        session, company_id=company_id, entity_id=entity_id, entity_type="doc", event_type="doc.payment.received",
        data=body, actor_id=actor_id, location_id=None, source=source,
        idempotency_key=idempotency_key, metadata_={"request": request} if request else {},
    )
    if getattr(entry, "was_deduped", False):
        return entry, to_float((entry.data or {}).get("amount") or 0)
    await auto_je.create_for_doc_payment(
        session, company_id=company_id, user_id=actor_id, doc_id=entity_id,
        amount=amount, payment_index=payment_index,
        bank_account_code=bank_code, doc_type=doc_state.get("doc_type", "invoice"),
        payment_date=body["payment_date"],
        base_currency=books.base_currency, doc_rate=books.doc_rate, settlement_rate=books.settlement_rate,
        fund_allocation=allocation, withheld=to_stored_float(withheld_d),
    )
    from celerp.modules.slots import fire_lifecycle
    await fire_lifecycle(
        "on_doc_payment", session=session, company_id=company_id, user_id=actor_id,
        doc_id=entity_id, doc=doc_state, amount=amount, bank_account_code=bank_code,
    )
    # Interactive/online callers commit here; domain integrations may compose this
    # payment atomically with finalize/fulfillment and commit the enclosing transaction.
    if commit:
        await session.commit()
    # Return the applied amount (post-clamp) alongside the event so callers report
    # and decrement off what actually landed under the row lock, not a stale pre-read.
    return entry, amount


@router.post(
    "/{entity_id}/payment",
    summary="Record money received or paid against an invoice or bill.",
    openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "idempotency_key"},
)
async def record_payment(entity_id: str, payload: DocPaymentBody, company_id: str = Depends(get_current_company_id), _: None = require_permission("record_payments"), user=Depends(get_current_user), session: AsyncSession = Depends(get_session)) -> dict:
    # apply_doc_payment takes the doc row FOR UPDATE and validates against that fresh
    # read, rejecting a closed memo via its status allowlist; the row lock serializes
    # this payment against a concurrent close or a second recorder on the same doc.
    key, digest = _operation("payment", entity_id, payload)
    entry, _amount = await apply_doc_payment(
        session, company_id, entity_id, payload.model_dump(exclude_none=True),
        source="api", actor_id=user.id, idempotency_key=key, request=digest,
    )
    await session.commit()
    return {"event_id": entry.id}


@router.get("/{entity_id}/fund-open", dependencies=[require_permission("view_documents")],
            summary="Show what an invoice or bill still has open in each fund.", openapi_extra={"x-celerp-agent": True})
async def get_doc_fund_open(entity_id: str, company_id: str = Depends(get_current_company_id),
                            session: AsyncSession = Depends(get_session)) -> dict:
    """What an invoice or bill still holds open by fund, in the books' currency: the split its
    next payment takes unless the payment names its own (DocPaymentBody.fund_allocation).
    No funds with funds off; the unrestricted group (``fund`` "unrestricted") carries no name."""
    from celerp.services import auto_je
    from celerp.services.journal_accounts import fund_name, funds_by_id
    from celerp.services.peer_lines import UNRESTRICTED

    row = await _get_doc(session, company_id, entity_id)
    base = str((await current_settings(session, company_id)).get("currency") or "USD").upper()
    held = await auto_je.doc_fund_open(session, company_id, entity_id, str(row.state.get("doc_type") or ""))
    funds = await funds_by_id(session, company_id) if held else {}
    order = sorted(held, key=lambda fund: (fund is None, fund_name(funds, fund)))
    return {"currency": base, "funds": [
        {"fund": fund or UNRESTRICTED, "name": fund and fund_name(funds, fund), "open": money_text(held[fund], base)}
        for fund in order]}


class RefundBody(BaseModel):
    payment_index: int  # the payment the money is given back from
    amount: FiniteFloat
    payment_date: str  # ISO date (YYYY-MM-DD) of the refund
    currency: str | None = None
    method: str | None = None
    reference: str | None = None
    reason: str | None = None
    idempotency_key: str | None = None

    _real_date = field_validator("payment_date")(_calendar_date)


@dataclass(frozen=True)
class PaymentBooks:
    """The books a payment posted on, which every refund and void of it reverses: the
    bank the payment went to, the company currency and the two rates it posted at.
    ``apply_doc_payment`` records them with the payment."""
    bank_account: str | None
    base_currency: str
    doc_rate: float
    settlement_rate: float


async def posted_books(session, company_id, entity_id: str, row: Projection, payment: dict) -> PaymentBooks:
    """The books *payment* on the document *row* posted on. A payment recorded before
    payments kept their books: one received through Stripe has them read from its
    entry (``_books_from_entry``); any other reverses on the company's currency and the
    document's rate now, as it always did."""
    if payment.get("books"):
        return PaymentBooks(**payment["books"])
    if is_stripe_receipt(payment, await stripe_receipt_references(session, company_id, entity_id)):
        return await _books_from_entry(session, company_id, entity_id, row, payment)
    company = await session.get(Company, company_id)
    return PaymentBooks(
        bank_account=payment.get("bank_account"),
        base_currency=(company.settings.get("currency", "USD") if company else "USD"),
        doc_rate=float(row.state.get("conversion_rate") or 1),
        settlement_rate=float(payment.get("conversion_rate") or row.state.get("conversion_rate") or 1))


async def imported_payment_books(session, company_id, entity_id: str, row: Projection,
                                 payment: dict) -> PaymentBooks | None:
    """The books a void or delete of a payment an imported snapshot carried reverses on,
    or None for any other payment. It was made before the import: its cash is in the
    opening balances and the receivable it cleared came off against retained earnings at
    the document's rate (auto_je.create_for_imported_paid), so undoing it puts that back
    and never touches the bank. A refund of it is cash paid out here, so it goes through
    the bank (posted_books)."""
    from celerp.services import auto_je

    indexes = (await auto_je.imported_payment_indexes(session, company_id, entity_id)).get(entity_id, set())
    if payment.get("index") not in indexes:
        return None
    opening = await session.get(Projection, {"company_id": company_id, "entity_id": f"je:auto:{entity_id}:opening-paid"})
    if opening is None or (opening.state or {}).get("status") != "posted":
        return None
    company = await session.get(Company, company_id)
    rate = float(row.state.get("conversion_rate") or 1)
    return PaymentBooks(bank_account=await auto_je.resolve(session, company_id, AccountRole.RETAINED_EARNINGS),
                        base_currency=(company.settings.get("currency", "USD") if company else "USD"),
                        doc_rate=rate, settlement_rate=rate)


async def _books_from_entry(session, company_id, entity_id: str, row: Projection, payment: dict) -> PaymentBooks:
    """The books an older Stripe payment posted on, read from its posted entry, or 422
    (``documents.err_stripe_books_unreadable``) when the entry does not show them. The ledger keeps
    its entries in the company's currency, so the payment's entry is read in it. A
    Stripe payment posted at one rate on both sides: its own, or the document's when it
    carried none. The books are the ones whose lines are exactly the entry's."""
    from celerp.services import auto_je

    company = await session.get(Company, company_id)
    base = books_currency((company.settings or {}) if company else {})
    entry = await session.get(Projection, (company_id, f"je:auto:{entity_id}:pay:{payment.get('index')}"))

    def lines(entries) -> list[tuple]:
        return sorted((e["account"], round_money(e.get("debit") or 0, base), round_money(e.get("credit") or 0, base))
                      for e in entries)

    if entry is not None and entry.state.get("status") == "posted" and payment.get("bank_account"):
        posted = lines(entry.state.get("entries", []))
        # The receivable or payable line is on whatever account the entry recognized it on.
        others = {e["account"] for e in entry.state.get("entries", [])} - {payment["bank_account"]}
        control = next(iter(others)) if len(others) == 1 else None
        for rate in dict.fromkeys(r for r in (payment.get("conversion_rate"), row.state.get("conversion_rate"),
                                              1 if str(row.state.get("currency") or base).upper() == base else None)
                                  if r not in (None, "")):
            books = PaymentBooks(bank_account=payment["bank_account"], base_currency=base,
                                 doc_rate=float(rate), settlement_rate=float(rate))
            try:
                amounts = auto_je.payment_amounts(
                    amount=payment.get("amount") or 0, base_currency=base, doc_rate=books.doc_rate,
                    settlement_rate=books.settlement_rate)
            except ValueError:
                continue
            expected = auto_je.payment_lines(
                row.state.get("doc_type", "invoice"),
                lambda debit=0.0, credit=0.0: {"account": control, "debit": debit, "credit": credit},
                {"account": books.bank_account}, *amounts)
            if control is not None and lines(expected) == posted:
                return books
    raise HTTPException(status_code=422, detail=t("documents.err_stripe_books_unreadable"))


async def apply_payment_refund(session, company_id, entity_id: str, row: Projection, payment: dict, *,
                               amount, refund_date: str, books: PaymentBooks, data: dict,
                               actor_id, source: str, idempotency_key: str, metadata_: dict | None = None):
    """Give back *amount* of *payment* on the locked document *row*: emit
    doc.payment.refunded and post the entry that reverses the refunded share of the
    payment, on *books*. The one refund implementation, for the refund route and for
    a refund Stripe reports (``payments.receive_refund``). 422/409 when the payment
    cannot give that much back; the caller commits. Returns the event, flagged
    ``was_deduped`` when *idempotency_key* already recorded it."""
    from celerp.services import auto_je

    _reject_if_closed(row.state, "refund a payment")
    if row.state.get("doc_type") == "credit_note":
        await refuse_on_void_invoice(session, company_id, row.state)
    currency = str(row.state.get("currency") or "USD").upper()
    if payment.get("method") in CREDIT_APPLICATION_METHODS:
        raise HTTPException(
            status_code=422,
            detail=t("documents.err_refund_credit_application"),
        )
    amount_d = money_value(amount, currency, zero_ok=True)
    if amount_d <= 0:
        raise HTTPException(status_code=422, detail=t("documents.err_refund_amount_positive"))
    left = min(refundable(payment, currency), round_money(row.state.get("amount_paid", 0) or 0, currency))
    if amount_d > left:
        raise HTTPException(
            status_code=422,
            detail=t("documents.err_refund_too_much", amount=money_display(max(left, 0), currency), currency=currency),
        )
    refund_number = int(payment.get("refund_count", 0))
    given_back = to_float(payment.get("refunded") or 0)
    final = amount_d == refundable(payment, currency)
    refund_data = {**data, "amount": to_stored_float(amount_d), "currency": currency, "refund_date": refund_date,
                   "payment_index": payment.get("index"), "method": data.get("method") or payment.get("method"),
                   "refund_number": refund_number}
    entry = await emit_event(
        session, company_id=company_id, entity_id=entity_id, entity_type="doc", event_type="doc.payment.refunded",
        data=refund_data, actor_id=actor_id, location_id=None, source=source,
        idempotency_key=idempotency_key, metadata_=metadata_ or {},
    )
    if getattr(entry, "was_deduped", False):
        return entry
    # The refund gives back this payment's money: the same bank, at the same two rates
    # the payment posted at, in proportion to the amount refunded.
    await auto_je.void_for_doc_payment(
        session, company_id=company_id, user_id=actor_id, doc_id=entity_id,
        payment_index=payment.get("index"), amount=to_stored_float(amount_d),
        bank_account_code=books.bank_account, doc_type=row.state.get("doc_type", "invoice"),
        refund_date=refund_date, base_currency=books.base_currency,
        doc_rate=books.doc_rate, settlement_rate=books.settlement_rate,
        refund_number=refund_number, already_given_back=given_back, final=final, source_key=idempotency_key,
    )
    return entry


@holding
async def reverse_payment_refund(session, company_id, entity_id: str, row: Projection, payment: dict,
                                 refund: dict, *, reversal_date: str, books: PaymentBooks, actor_id,
                                 source: str, idempotency_key: str, metadata_: dict | None = None):
    """Undo *refund*, the data of a doc.payment.refunded event of *payment* on the locked
    document *row*, when the money it gave back came back: emit
    doc.payment.refund_reversed and post the lines that give *refund*'s amount back
    from the payment's refunded total (``auto_je.payment_return_entries``), swapped, on
    *books*. Undoing the latest refund mirrors its entry; undoing an earlier one still
    leaves the books at what the refunds left in place convert to. The caller commits.
    Returns the event, flagged ``was_deduped`` when *idempotency_key* already recorded it."""
    from celerp.services import auto_je
    from celerp.services.je_keys import je_idempotency_key, unminted_payment_key
    index, number = payment.get("index"), refund["refund_number"]
    amount = to_decimal(refund["amount"])
    left_given_back = to_stored_float(to_decimal(payment.get("refunded") or 0) - amount)
    was_whole = refundable(payment, own_currency(row.state, books.base_currency)) <= 0
    entry = await emit_event(
        session, company_id=company_id, entity_id=entity_id, entity_type="doc",
        event_type="doc.payment.refund_reversed",
        data={"payment_index": index, "refund_number": number, "amount": refund["amount"],
              "refund_id": refund.get("refund_id"), "reversal_date": reversal_date},
        actor_id=actor_id, location_id=None, source=source, idempotency_key=idempotency_key,
        metadata_=metadata_ or {},
    )
    if getattr(entry, "was_deduped", False):
        return entry
    key = await unminted_payment_key(session, company_id, entity_id, "payment.refund_reversed",
                                     f"refund_{index}_{number}")
    lines = await auto_je.payment_return_entries(
        session, company_id, doc_id=entity_id, payment_index=index,
        doc_type=row.state.get("doc_type", "invoice"), bank_account_code=books.bank_account,
        amount=to_stored_float(amount),
        already_given_back=left_given_back, final=was_whole,
        base_currency=books.base_currency, doc_rate=books.doc_rate, settlement_rate=books.settlement_rate,
    )
    await auto_je._emit_auto_posted_je(
        session, company_id=company_id, user_id=actor_id,
        je_id=f"je:auto:{entity_id}:payrefundrev:{key}", record_id=entity_id,
        idem_create=je_idempotency_key(entity_id, f"payment.refund_reversed:{key}", "c"),
        idem_posted=je_idempotency_key(entity_id, f"payment.refund_reversed:{key}", "p"),
        memo=f"Auto JE for {entity_id} payment refund reversed (index {index})",
        ts=reversal_date, currency=books.base_currency.upper(),
        entries=[{**e, "debit": e.get("credit") or 0.0, "credit": e.get("debit") or 0.0} for e in lines],
        metadata_={"trigger": "doc.payment.refund_reversed", "doc_id": entity_id, "payment_index": index,
                   "source_key": idempotency_key},
    )
    await auto_je.settle_cash_basis(session, company_id, actor_id, [entity_id], reversal_date)
    return entry


@router.post("/{entity_id}/refund", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "idempotency_key"}, summary="Refund a payment recorded on a document.")
async def refund_payment(entity_id: str, payload: RefundBody, company_id: str = Depends(get_current_company_id), _: None = require_permission("record_payments"), user=Depends(get_current_user), session: AsyncSession = Depends(get_session)) -> dict:
    row = await _get_doc(session, company_id, entity_id, for_update=True)
    key, digest = _operation("refund", entity_id, payload)
    if (done := await _earlier_run(session, company_id, key, event_type="doc.payment.refunded",
                                   entity_id=entity_id, digest=digest)) is not None:
        return done
    currency = str(row.state.get("currency") or "USD").upper()
    if payload.currency and str(payload.currency).upper() != currency:
        raise HTTPException(
            status_code=422,
            detail=t("documents.err_refund_currency", refund_currency=str(payload.currency).upper(), currency=currency),
        )
    payment = next((p for p in row.state.get("payments", []) if p.get("index") == payload.payment_index), None)
    if payment is None or payment.get("status") != "active":
        raise HTTPException(status_code=422, detail=refusal(
            "docs.refund_choose_payment", "Choose a payment on this document to refund."))
    entry = await apply_payment_refund(
        session, company_id, entity_id, row, payment, amount=payload.amount, refund_date=payload.payment_date,
        books=await posted_books(session, company_id, entity_id, row, payment),
        data=payload.model_dump(exclude_none=True, exclude={"payment_date", "idempotency_key", "amount", "currency"}),
        actor_id=user.id, source="api", idempotency_key=key, metadata_={"request": digest},
    )
    await session.commit()
    return {"event_id": entry.id}


# ---------------------------------------------------------------------------
# Void individual payment
# ---------------------------------------------------------------------------


class VoidPaymentBody(BaseModel):
    payment_index: int
    void_reason: str | None = None
    refund_date: str | None = None  # ISO date for the reversal JE (defaults to today)
    idempotency_key: str | None = None

    _real_date = field_validator("refund_date")(_calendar_date)


@router.post("/{entity_id}/void-payment", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "idempotency_key"}, summary="Void a payment recorded on a document, reversing its entry in the books.")
@holding
async def void_payment(entity_id: str, payload: VoidPaymentBody, company_id: str = Depends(get_current_company_id), _: None = require_permission("record_payments"), user=Depends(get_current_user), session: AsyncSession = Depends(get_session)) -> dict:
    from celerp.services import auto_je

    preview = await _get_doc(session, company_id, entity_id)
    candidate = next((p for p in preview.state.get("payments", [])
                      if p.get("index") == payload.payment_index), None)
    linked = (str(candidate.get("source_doc_id") or candidate.get("target_doc_id") or "")
              if candidate and candidate.get("method") in CREDIT_APPLICATION_METHODS else "")
    row = await _get_doc_with_link(session, company_id, entity_id, linked)
    current = next((p for p in row.state.get("payments", [])
                    if p.get("index") == payload.payment_index), None)
    if current and current.get("method") in CREDIT_APPLICATION_METHODS and (
            not linked or (current.get("source_doc_id") or current.get("target_doc_id")) != linked):
        raise HTTPException(status_code=409, detail=t("documents.err_already_submitted"))
    key, digest = _operation("void-payment", entity_id, payload)
    if (done := await _earlier_run(session, company_id, key, event_type="doc.payment.voided",
                                   entity_id=entity_id, digest=digest)) is not None:
        return done
    _reject_if_closed(row.state, "void a payment")
    if row.state.get("doc_type") == "credit_note":
        await refuse_on_void_invoice(session, company_id, row.state)
    payments = row.state.get("payments", [])
    # Payments are identified by their index FIELD, not list position.
    payment = next((p for p in payments if p.get("index") == payload.payment_index), None)
    if payment is None:
        raise HTTPException(status_code=422, detail=t("documents.err_payment_not_found"))
    if payment.get("status") != "active":
        raise HTTPException(status_code=409, detail=t("documents.err_payment_already_void"))
    # A refund already gave back part of the payment; the void reverses the rest.
    remaining = refundable(payment, str(row.state.get("currency") or "USD").upper())
    if payment.get("refunded") and remaining <= 0:
        raise HTTPException(status_code=409, detail=t("documents.err_payment_has_been_refunded_full_so"))
    given_back = to_float(payment.get("refunded") or 0)
    # The payment's own books, so the reversal is its mirror; read before anything is
    # written, so a payment whose books cannot be told is refused whole.
    books = None
    if payment.get("method") not in CREDIT_APPLICATION_METHODS:
        books =(await imported_payment_books(session, company_id, entity_id, row, payment)
                 or await posted_books(session, company_id, entity_id, row, payment))

    entry = await emit_event(
        session, company_id=company_id, entity_id=entity_id, entity_type="doc",
        event_type="doc.payment.voided",
        data={"payment_index": payload.payment_index, "void_reason": payload.void_reason,
              "refund_date": payload.refund_date, "amount": to_stored_float(remaining), "method": payment.get("method")},
        actor_id=user.id, location_id=None, source="api",
        idempotency_key=key, metadata_={"request": digest},
    )
    doc_type = row.state.get("doc_type", "invoice")
    if books is not None:
        await auto_je.void_for_doc_payment(
            session, company_id=company_id, user_id=user.id, doc_id=entity_id,
            payment_index=payload.payment_index, amount=to_stored_float(remaining),
            bank_account_code=books.bank_account, doc_type=doc_type,
            refund_date=payload.refund_date, base_currency=books.base_currency,
            doc_rate=books.doc_rate, settlement_rate=books.settlement_rate,
            already_given_back=given_back, withheld=bool(payment.get("withheld")),
        )
        if doc_type == "credit_note":
            await auto_je.void_credit_note_payment_rate(session, company_id=company_id, user_id=user.id,
                                                        doc_id=entity_id, payment_index=payload.payment_index)
    else:
        # Credit-note settlement: void the paired payment on the other doc,
        # then void this application's AR transfer entry. No bank reversal is
        # ever posted - no cash moved.
        _target_side = payment.get("method") != "applied"
        _cn_id = payment.get("source_doc_id") if _target_side else entity_id
        _inv_id = entity_id if _target_side else payment.get("target_doc_id")
        _note_kind = (
            "dn" if payment.get("method") == "supplier_credit"
            or (not _target_side and row.state.get("doc_type") == "debit_note") else "cn"
        )
        # The application's identity is the CN-side payment index (the value
        # create_for_cn_application was keyed with).
        _app_idx = payload.payment_index if payment.get("method") == "applied" else None
        _remaining_active = 0
        paired_doc_id = payment.get("source_doc_id") or payment.get("target_doc_id")
        if paired_doc_id:
            paired_row = await session.get(
                Projection, {"company_id": company_id, "entity_id": paired_doc_id}
            )
            if paired_row and paired_row.entity_type == "doc":
                paired_payments = paired_row.state.get("payments", [])
                # Find the matching payment on the other doc; its index FIELD
                # is its identity (list position can differ on skip-allocated
                # docs).
                # Correlate the exact counterpart: the same credit note can be
                # applied to the same invoice several times, so match the
                # paired index recorded at apply time, then fall back to the
                # same amount and date before settling for the first match.
                _linked = [
                    (pi, pp) for pi, pp in enumerate(paired_payments)
                    if pp.get("status") == "active" and (
                        (pp.get("source_doc_id") == entity_id) or (pp.get("target_doc_id") == entity_id)
                    )
                ]
                _exact = [c for c in _linked if c[1].get("paired_index") == payload.payment_index]
                if not _exact:
                    _exact = [
                        c for c in _linked
                        if round_money(
                            c[1].get("amount") or 0, row.state.get("currency") or "USD"
                        ) == round_money(
                            payment.get("amount") or 0, row.state.get("currency") or "USD"
                        )
                        and str(c[1].get("payment_date") or "")[:10] == str(payment.get("payment_date") or "")[:10]
                    ]
                for pi, pp in (_exact or _linked)[:1]:
                    if _app_idx is None and pp.get("method") == "applied":
                        _app_idx = pp.get("index", pi)
                    await emit_event(
                        session, company_id=company_id, entity_id=paired_doc_id, entity_type="doc",
                        event_type="doc.payment.voided",
                        data={"payment_index": pp.get("index", pi), "void_reason": payload.void_reason or "Paired void",
                              "amount": pp.get("amount"), "method": pp.get("method")},
                        actor_id=user.id, location_id=None, source="api",
                        idempotency_key=_step_key(key, "paired"), metadata_={},
                    )
                # Applications of this CN to this invoice still active after
                # this void (governs whether the legacy shared entry may be
                # voided).
                _cn_side = paired_payments if _target_side else payments
                _remaining_active = sum(
                    1 for p in _cn_side
                    if p.get("status") == "active" and p.get("method") == "applied"
                    and (p.get("target_doc_id") == _inv_id)
                    and p.get("index") != _app_idx
                )

        # Per-application entry first; fall back to the legacy shared entity
        # (written before ids carried the index), which is only safe to void
        # when no other application of this pair remains active.
        from celerp.services.je_keys import je_void_data as _je_void  # noqa: PLC0415
        _cnapply_row = None
        _cnapply_id = None
        # Without an entry of its own the application moves its tax on the void's day.
        _moved_on = await auto_je.entry_day(session, company_id, payload.refund_date)
        if _app_idx is not None:
            _cand = f"je:auto:{_inv_id}:{_note_kind}apply:{_cn_id}:{_app_idx}"
            _row_c = await session.get(Projection, {"company_id": company_id, "entity_id": _cand})
            if _row_c is not None and _row_c.state.get("status") == "posted":
                _cnapply_row, _cnapply_id = _row_c, _cand
        if _cnapply_row is None and _remaining_active == 0 and _note_kind == "cn":
            _cand = f"je:auto:{_inv_id}:cnapply:{_cn_id}"
            _row_c = await session.get(Projection, {"company_id": company_id, "entity_id": _cand})
            if _row_c is not None and _row_c.state.get("status") == "posted":
                _cnapply_row, _cnapply_id = _row_c, _cand
        if _cnapply_row is not None:
            await emit_event(
                session, company_id=company_id, entity_id=_cnapply_id, entity_type="journal_entry",
                event_type="acc.journal_entry.voided",
                data=_je_void(f"Credit note application voided on {_inv_id}", _cnapply_row.state),
                actor_id=user.id, location_id=None, source="auto_je",
                idempotency_key=f"{_cnapply_id}:void:{payload.payment_index}",
                metadata_={"trigger": f"{_note_kind}.application.voided", "doc_id": _inv_id,
                           f"{_note_kind}_id": _cn_id},
            )
            # Its entry comes off in place, or on the day a locked period sends it to
            # (posting_dates.void_reversal): the tax it moved goes back on that same day.
            _applied_on = _cnapply_row.state.get("ts")
            _moved_on = (await correction_day(session, company_id, _applied_on)
                         or await auto_je.entry_day(session, company_id, _applied_on))
        if _app_idx is not None:
            await auto_je.void_credit_note_payment_rate(session, company_id=company_id, user_id=user.id,
                                                        doc_id=_cn_id, payment_index=_app_idx)
        await auto_je.settle_cash_basis(session, company_id, user.id, [_inv_id, _cn_id], _moved_on)

    await session.commit()
    return {"event_id": entry.id}


# ---------------------------------------------------------------------------
# Delete individual payment (data-entry error correction)
# ---------------------------------------------------------------------------

class DeletePaymentBody(BaseModel):
    delete_reason: str | None = None
    idempotency_key: str | None = None


@router.delete("/{entity_id}/payments/{payment_index}", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "idempotency_key"}, summary="Delete a payment recorded on a document by mistake.")
async def delete_payment(
    entity_id: str,
    payment_index: int,
    payload: DeletePaymentBody = DeletePaymentBody(),
    company_id: str = Depends(get_current_company_id),
    _: None = require_permission("record_payments"),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Delete a payment entirely (data-entry error correction).

    Unlike void-payment (which creates a reversal JE visible in the bank ledger as a
    refund), delete tombstones the payment on the doc projection and voids the original
    JE so it disappears from all reports. Use only for payments that were never real.

    A bank reconciliation that counts the payment's entry refuses the void, and with it
    the whole deletion, until the entry is unmatched there.
    """
    key, digest = _operation("delete-payment", f"{entity_id}:{payment_index}", payload)
    result = await delete_doc_payment(session, company_id, entity_id, payment_index, actor_id=user.id,
                                      reason=payload.delete_reason, key=key, digest=digest, source="api")
    await session.commit()
    return result


@holding
async def delete_doc_payment(session: AsyncSession, company_id, entity_id: str, payment_index: int, *, actor_id,
                             reason: str | None, key: str, digest: str, source: str,
                             recorded_locked: bool = False) -> dict:
    """Tombstone the payment ``payment_index`` on ``entity_id`` and void its entry, in the
    caller's transaction: the one correction for a payment that was never real, used by
    the delete route and by a bank reconciliation undoing the payment it recorded.
    ``recorded_locked``: the caller already holds lock_recorded_unmatched for the company,
    taken before its own rows."""
    if not recorded_locked:
        await lock_recorded_unmatched(session, company_id, entity_id)  # a deleted one goes back to them
    row = await _get_doc(session, company_id, entity_id, for_update=True)
    if (done := await _earlier_run(session, company_id, key, event_type="doc.payment.deleted",
                                   entity_id=entity_id, digest=digest)) is not None:
        return done
    _reject_if_closed(row.state, "delete a payment")
    if row.state.get("doc_type") == "credit_note":
        await refuse_on_void_invoice(session, company_id, row.state)
    payments = row.state.get("payments", [])
    # Payments are identified by their index FIELD, not list position.
    payment = next((p for p in payments if p.get("index") == payment_index), None)
    if payment is None:
        raise HTTPException(status_code=422, detail=t("documents.err_payment_not_found"))
    if payment.get("status") != "active":
        raise HTTPException(status_code=409, detail=t("documents.err_payment_not_active"))
    # Said before "void it instead": a Stripe payment is voided only in Stripe either.
    await refuse_stripe_payment_removal(session, company_id, entity_id, payments, payment_index,
                                        "doc.payment.deleted")
    if payment.get("refunded"):
        raise HTTPException(
            status_code=409,
            detail=t("documents.err_payment_partly_refunded"),
        )
    if payment.get("method") in CREDIT_APPLICATION_METHODS:
        # A credit-note settlement is a pair with an AR transfer entry, not a
        # cash payment; deleting one side would strand the other and its
        # entry. Voiding unwinds the whole application cleanly.
        raise HTTPException(
            status_code=422,
            detail=t("documents.err_credit_note_applications_cannot_deleted_void"),
        )
    entry = await remove_doc_payment(session, company_id, entity_id, row, payment, actor_id=actor_id,
                                     reason=reason, key=key, digest=digest, source=source)
    await return_unmatched(session, company_id, entity_id, allocation_of(payment))
    return {"event_id": entry.id}


async def _recorded_payment_indexes(session: AsyncSession, company_id, row: Projection) -> list[int | None]:
    """The index each of the document's payments, in list order, was recorded under, which is
    the one its entry was posted under. It is the payment's index, except on a document whose
    payments an older deletion renumbered (one without the tombstone flag): there it is read
    back from the payment events, None for every payment when they do not add up to the list."""
    from celerp.models.ledger import LedgerEntry

    payments = row.state.get("payments") or []
    events = (await session.execute(
        _sa.select(LedgerEntry.event_type, LedgerEntry.data).where(
            LedgerEntry.company_id == company_id, LedgerEntry.entity_id == row.entity_id,
            LedgerEntry.event_type.in_(("doc.payment.received", "doc.payment.deleted")),
        ).order_by(LedgerEntry.id))).all()
    recorded: list[int | None] = []
    renumbered = False
    for event_type, data in events:
        if event_type == "doc.payment.received":
            recorded.append(data.get("index", len(recorded)))
        elif not data.get("tombstone"):
            renumbered = True
            del recorded[data["payment_index"]:data["payment_index"] + 1]
    if not renumbered:
        return [p.get("index") for p in payments]
    return recorded if len(recorded) == len(payments) else [None] * len(payments)


async def _payment_entry(session: AsyncSession, company_id, row: Projection, payment: dict) -> Projection | None:
    """The posted entry of the active *payment* on the document *row*, or None when it has
    none. The index a payment was recorded under names its entry, whatever amount that entry
    posted (the last instalment of a foreign document takes the rounding left, withheld tax
    and a rate of its own split it). Entries of the oldest payments carry another number: one
    of those is looked for among the entries no payment names, by its day and amount; 409
    (``documents.err_payment_entry_unknown``), with nothing changed, when they do not single
    one out, since removing the payment would leave its entry on the books or take another
    payment's off."""
    from celerp.services import auto_je

    entries = {e.entity_id: e for e in (await session.execute(_sa.select(Projection).where(
        Projection.company_id == company_id,
        Projection.entity_id.startswith(f"{PREFIX}{row.entity_id}:pay:", autoescape=True)))).scalars()}
    named = {p.get("index"): entries.pop(f"{PREFIX}{row.entity_id}:pay:{number}", None) for p, number in
             zip(row.state.get("payments") or [], await _recorded_payment_indexes(session, company_id, row))}
    own = named.get(payment.get("index"))
    if own is not None:
        return own if own.state.get("status") == "posted" else None
    unnamed = [e for e in entries.values() if e.state.get("status") == "posted"]
    if not unnamed:
        return None

    day = str(payment.get("payment_date") or "")[:10]
    rate = to_decimal((payment.get("books") or {}).get("settlement_rate") or payment.get("conversion_rate")
                      or row.state.get("conversion_rate") or 1)
    base = await auto_je.company_currency(session, company_id)
    amount = round_money(to_decimal(payment.get("amount")) * rate, base)

    def looks_like_it(state: dict) -> bool:
        return (not day or str(state.get("ts") or "")[:10] == day) and any(
            abs(round_money(line.get(side), base) - amount) < Decimal("0.02")
            for line in state.get("entries", []) for side in SIDES)

    found = [e for e in unnamed if looks_like_it(e.state)]
    if len(found) != 1:
        raise HTTPException(status_code=409, detail=t("documents.err_payment_entry_unknown"))
    return found[0]


async def remove_doc_payment(session: AsyncSession, company_id, entity_id: str, row: Projection, payment: dict, *,
                             actor_id, reason: str | None, key: str, digest: str | None, source: str):
    """Tombstone the active *payment* on the document *row* (locked by the caller) and void
    its entry, in the caller's transaction: what a person's deletion does once it is allowed
    (delete_doc_payment), and what Stripe detaching a share from its invoice does
    (payments._receive_split). Returns the deletion event."""
    from celerp_docs.migration_sink import JOURNAL
    from celerp.services import auto_je
    payment_index = payment.get("index")

    # A payment an imported snapshot carried has no payment entry of its own: what
    # it settled is reversed against retained earnings below.
    imported_books = await imported_payment_books(session, company_id, entity_id, row, payment)
    je_row = None if imported_books is not None else await _payment_entry(session, company_id, row, payment)

    # Emit doc.payment.deleted first - projection tombstones the row in place.
    # Every refusal the event carries lands before anything else is changed.
    # tombstone marks the new reducer semantics (pre-flag events compacted, and
    # replaying them must keep doing so); ts is the payment's own date, so the
    # period lock rejects the deletion even when no posted JE exists to void.
    entry = await emit_event(
        session, company_id=company_id, entity_id=entity_id, entity_type="doc",
        event_type="doc.payment.deleted",
        data={"payment_index": payment_index, "delete_reason": reason,
              "amount": payment.get("amount"), "method": payment.get("method"),
              "tombstone": True, "ts": payment.get("payment_date")},
        actor_id=actor_id, location_id=None, source=source,
        idempotency_key=key, metadata_={"request": digest},
    )

    # Void the original payment JE so it disappears from the bank ledger
    # and reports. The void carries the entry's own date, so an entry inside a
    # locked period refuses the whole deletion.
    if je_row is not None:
        from celerp.services.je_keys import je_void_data as _je_void  # noqa: PLC0415
        await emit_event(
            session, company_id=company_id, entity_id=je_row.entity_id, entity_type=JOURNAL,
            event_type="acc.journal_entry.voided",
            data=_je_void(f"Deleted: payment {payment_index} on {entity_id}. {reason or ''}".strip(),
                          je_row.state),
            actor_id=actor_id, location_id=None, source="auto_je",
            # Keyed on the resolved JE id: the old doc-scoped positional shape
            # could collide with a compaction-era deletion's key and silently
            # swallow this void.
            idempotency_key=f"{je_row.entity_id}:void:del:{payment_index}",
            metadata_={"trigger": "doc.payment.deleted", "doc_id": entity_id},
        )
    if imported_books is not None:
        await auto_je.void_for_doc_payment(
            session, company_id=company_id, user_id=actor_id, doc_id=entity_id, payment_index=payment_index,
            amount=to_stored_float(refundable(payment, str(row.state.get(CURRENCY) or "USD").upper())),
            bank_account_code=imported_books.bank_account, doc_type=row.state.get("doc_type", "invoice"),
            refund_date=payment.get("payment_date"), base_currency=imported_books.base_currency,
            doc_rate=imported_books.doc_rate, settlement_rate=imported_books.settlement_rate,
            withheld=bool(payment.get("withheld")))
    if row.state.get("doc_type") == "credit_note":
        await auto_je.void_credit_note_payment_rate(session, company_id=company_id, user_id=actor_id,
                                                    doc_id=entity_id, payment_index=payment_index)

    await auto_je.settle_cash_basis(
        session, company_id, actor_id,
        [entity_id, payment.get("source_doc_id") or payment.get("target_doc_id")],
        await auto_je.entry_day(session, company_id, payment.get("payment_date")))
    return entry


# ---------------------------------------------------------------------------
# Credit note: apply to invoice
# ---------------------------------------------------------------------------


class ApplyToInvoiceBody(BaseModel):
    target_doc_id: str
    amount: FiniteFloat
    date: str | None = None
    idempotency_key: str | None = None

    _real_date = field_validator("date")(_calendar_date)


@dataclass(frozen=True)
class _NoteApplication:
    """How one kind of credit note is applied: the documents it settles, the payment method
    the settled side records, the kind of entry it posts, and the refusals worded for its
    parties."""
    targets: tuple[str, ...]
    target_method: str
    kind: str  # "cn" or "dn": the application's JE id and idempotency keys
    finalize_first: str
    wrong_target: str
    target_not_payable: str
    contact_mismatch: str
    currency_mismatch: str
    over_credit: str
    over_target: str


_NOTE_APPLICATIONS: dict[str, _NoteApplication] = {
    "credit_note": _NoteApplication(
        ("invoice",), "credit_note", "cn",
        "documents.err_credit_note_finalize_apply", "documents.err_apply_target_invoice",
        "documents.err_apply_invoice_not_payable", "documents.err_apply_contact_mismatch",
        "documents.err_apply_currency_mismatch", "documents.err_apply_over_credit",
        "documents.err_apply_over_invoice"),
    "debit_note": _NoteApplication(
        ("bill", "purchase_order"), "supplier_credit", "dn",
        "documents.err_supplier_credit_finalize_apply", "documents.err_apply_target_bill",
        "documents.err_apply_bill_not_payable", "documents.err_apply_supplier_mismatch",
        "documents.err_apply_bill_currency_mismatch", "documents.err_apply_over_supplier_credit",
        "documents.err_apply_over_bill"),
}


async def apply_credit_note(session, company_id, entity_id: str, target_doc_id: str, amount: float, *,
                            payment_date: str | None, actor_id, source: str, idempotency_key: str,
                            request: str | None = None):
    """Apply an issued credit note to a document of the same contact: a customer credit
    note to an invoice (AR to AR), a supplier credit note to a bill or purchase order (AP
    to AP), each as a paired doc.payment.received on both sides and the entry between
    them. Shared by the apply routes, finalize and the migration sink; the caller commits.

    A replayed idempotency key returns the recorded application, marked was_deduped,
    without writing anything; with ``request`` the replay must also carry the same
    request digest. The invoice-side event is keyed as a step of the same key."""
    from celerp.services import auto_je

    # Lock both docs FOR UPDATE in one ordered batch: the doc-row lock is the single
    # serializer, so two concurrent applications sharing docs acquire them in the same
    # order (no deadlock) and each re-reads the other's committed state before allocating
    # an index. A stale list would allocate a colliding index.
    locked = await _get_docs_for_update(session, company_id, {entity_id, target_doc_id})
    cn_row = locked.get(entity_id)
    inv_row = locked.get(target_doc_id)
    if cn_row is None or inv_row is None:
        raise HTTPException(status_code=404, detail=t("documents.document_not_found"))
    replay = await find_event_by_idempotency(session, company_id, idempotency_key)
    if replay is not None:
        if request is not None:
            _check_replay(replay, event_type="doc.payment.received", digest=request, entity_id=entity_id)
        elif replay.event_type != "doc.payment.received" or replay.entity_id != entity_id:
            raise HTTPException(status_code=409, detail=t("documents.err_already_submitted"))
        replay.was_deduped = True
        return replay
    cn = cn_row.state
    how = _NOTE_APPLICATIONS.get(cn.get("doc_type"))
    if how is None:
        raise HTTPException(status_code=409, detail=t("documents.err_only_credit_note_apply"))
    if cn.get("status") in ("draft", "void"):
        raise HTTPException(status_code=409, detail=t(how.finalize_first))
    await refuse_on_void_invoice(session, company_id, cn)

    inv = inv_row.state
    if inv.get("doc_type") not in how.targets:
        raise HTTPException(status_code=409, detail=t(how.wrong_target))
    if inv.get("status") in ("draft", "void"):
        raise HTTPException(status_code=409, detail=t(how.target_not_payable))

    # Validate same contact
    cn_contact = cn.get("contact_id")
    inv_contact = inv.get("contact_id")
    # Customer credits without a named contact remain supported for legacy and
    # general adjustments. Supplier credits require a known, matching supplier.
    if (how.kind == "dn" and (not cn_contact or not inv_contact or cn_contact != inv_contact)
            or how.kind == "cn" and cn_contact and inv_contact and cn_contact != inv_contact):
        raise HTTPException(status_code=422, detail=t(how.contact_mismatch))

    cn_currency = str(cn.get("currency") or "USD").upper()
    inv_currency = str(inv.get("currency") or "USD").upper()
    if cn_currency != inv_currency:
        raise HTTPException(status_code=422, detail=t(how.currency_mismatch))
    amount_d = money_value(amount, cn_currency, zero_ok=True)
    if amount_d <= 0:
        raise HTTPException(status_code=422, detail=t("documents.err_amount_positive"))
    cn_outstanding = _payable_balance(cn)
    inv_outstanding = _payable_balance(inv)
    if amount_d > cn_outstanding:
        raise HTTPException(status_code=409, detail=t(how.over_credit))
    if amount_d > inv_outstanding:
        raise HTTPException(status_code=409, detail=t(how.over_target))
    amount = to_stored_float(amount_d)

    _cn_company = await session.get(Company, company_id)
    payment_date = payment_date or business_date_of(None, (_cn_company.settings or {}).get("timezone") if _cn_company else None)
    _cn_base_currency = (_cn_company.settings.get("currency", "USD") if _cn_company else "USD")
    _cn_rate = float(_require_doc_rate_http(cn, _cn_base_currency))
    _target_rate = float(_require_doc_rate_http(inv, _cn_base_currency))

    # Both sides get allocated indices so their identity fields never
    # collide with skip-allocated payments on either doc.
    inv_pay_index = await _alloc_payment_index(session, company_id, inv.get("payments", []))
    payment_idx = await _alloc_payment_index(
        session, company_id, cn_row.state.get("payments", []),
        key_doc_id=target_doc_id, key_type=f"{how.kind}.applied:{how.kind}_apply_{entity_id}")

    # Emit paired events: payment on the settled document (its target method), payment on
    # the note (applied method)
    await emit_event(
        session, company_id=company_id, entity_id=target_doc_id, entity_type="doc",
        event_type="doc.payment.received",
        data={
            "amount": amount, "method": how.target_method,
            "source_doc_id": entity_id, "payment_date": payment_date,
            "currency": cn.get("currency", "USD"),
            "index": inv_pay_index,
            # The counterpart's index on the other doc: voiding one side
            # must release exactly its pair, even when the same credit
            # note is applied to the same invoice more than once.
            "paired_index": payment_idx,
        },
        actor_id=actor_id, location_id=None, source=source,
        idempotency_key=_step_key(idempotency_key, "invoice"), metadata_={},
    )
    entry = await emit_event(
        session, company_id=company_id, entity_id=entity_id, entity_type="doc",
        event_type="doc.payment.received",
        data={
            "amount": amount, "method": "applied",
            "target_doc_id": target_doc_id, "payment_date": payment_date,
            "currency": cn.get("currency", "USD"),
            "index": payment_idx,
            "paired_index": inv_pay_index,
        },
        actor_id=actor_id, location_id=None, source=source,
        idempotency_key=idempotency_key, metadata_={"request": request} if request is not None else {},
    )
    post = auto_je.create_for_cn_application if how.kind == "cn" else auto_je.create_for_dn_application
    await post(
        session, company_id=company_id, user_id=actor_id,
        doc_id=target_doc_id, note_id=entity_id, amount=amount,
        payment_index=payment_idx, payment_date=payment_date,
        base_currency=_cn_base_currency,
        conversion_rate=_cn_rate, target_rate=_target_rate, currency=cn.get("currency", "USD"),
    )
    return entry


@router.post("/{entity_id}/apply-to-invoice", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "idempotency_key"}, summary="Apply a customer credit memo to an invoice of the same customer.")
async def apply_cn_to_invoice(entity_id: str, payload: ApplyToInvoiceBody, company_id: str = Depends(get_current_company_id), _: None = require_permission("record_payments"), user=Depends(get_current_user), session: AsyncSession = Depends(get_session)) -> dict:
    key, digest = _operation("apply-credit-note", entity_id, payload)
    entry = await apply_credit_note(
        session, company_id, entity_id, payload.target_doc_id, payload.amount,
        payment_date=payload.date, actor_id=user.id, source="api", idempotency_key=key, request=digest,
    )
    await session.commit()
    return {"event_id": entry.id}


@router.post("/{entity_id}/apply-to-bill", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "idempotency_key"}, summary="Apply a supplier credit memo to a bill or purchase order of the same supplier.")
async def apply_supplier_credit_to_bill(entity_id: str, payload: ApplyToInvoiceBody, company_id: str = Depends(get_current_company_id), _: None = require_permission("record_payments"), user=Depends(get_current_user), session: AsyncSession = Depends(get_session)) -> dict:
    """Apply a supplier credit note to a bill or purchase order of the same supplier."""
    key, digest = _operation("apply-supplier-credit", entity_id, payload)
    entry = await apply_credit_note(
        session, company_id, entity_id, payload.target_doc_id, payload.amount,
        payment_date=payload.date, actor_id=user.id, source="api", idempotency_key=key, request=digest,
    )
    await session.commit()
    return {"event_id": entry.id}


# ---------------------------------------------------------------------------
# Credit note: refund to customer
# ---------------------------------------------------------------------------


class CnRefundBody(BaseModel):
    amount: FiniteFloat
    date: str  # ISO date (YYYY-MM-DD), always required
    method: str | None = None
    bank_account: str | None = None
    reference: str | None = None
    idempotency_key: str | None = None

    _real_date = field_validator("date")(_calendar_date)


@router.post("/{entity_id}/cn-refund", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "idempotency_key"}, summary="Refund a credit memo to the customer in money.")
async def refund_cn(entity_id: str, payload: CnRefundBody, company_id: str = Depends(get_current_company_id), _: None = require_permission("record_payments"), user=Depends(get_current_user), session: AsyncSession = Depends(get_session)) -> dict:
    # Lock the credit note row FOR UPDATE and validate against that fresh read: the
    # doc-row lock is the single serializer, so a concurrent application/refund on this
    # credit note is ordered at the row and cannot mint a colliding index.
    from celerp.services import auto_je

    row = await _get_doc(session, company_id, entity_id, for_update=True)
    key, digest = _operation("credit-note-refund", entity_id, payload)
    if (done := await _earlier_run(session, company_id, key, event_type="doc.payment.received",
                                   entity_id=entity_id, digest=digest)) is not None:
        return done
    cn = row.state
    if cn.get("doc_type") not in _NOTE_APPLICATIONS:
        raise HTTPException(status_code=409, detail=t("documents.err_only_credit_note_refund"))
    if cn.get("status") in ("draft", "void"):
        raise HTTPException(status_code=409, detail=t("documents.err_credit_note_finalize_refund"))
    await refuse_on_void_invoice(session, company_id, row.state)
    currency = str(cn.get("currency") or "USD").upper()
    amount_d = money_value(payload.amount, currency, zero_ok=True)
    if amount_d <= 0:
        raise HTTPException(status_code=422, detail=t("documents.err_refund_amount_positive"))
    cn_outstanding = _payable_balance(cn)
    if amount_d > cn_outstanding:
        raise HTTPException(status_code=409, detail=t("documents.err_refund_over_credit"))
    amount = to_stored_float(amount_d)

    payment_date = payload.date
    if not payload.bank_account:
        raise HTTPException(status_code=422, detail=t("documents.err_bank_account_required"))
    bank_code = payload.bank_account
    await require_settlement_account(session, company_id, bank_code)

    _refund_company = await session.get(Company, company_id)
    _refund_base_currency = (_refund_company.settings.get("currency", "USD") if _refund_company else "USD")
    _refund_rate = float(_require_doc_rate_http(cn, _refund_base_currency))
    await require_payment_bank_currency(session, company_id, bank_code, currency, _refund_base_currency)
    payment_index = await _alloc_payment_index(session, company_id, cn.get("payments", []),
                                               key_doc_id=entity_id, key_type="invoice.paid")
    entry = await emit_event(
        session, company_id=company_id, entity_id=entity_id, entity_type="doc",
        event_type="doc.payment.received",
        data={
            "amount": amount, "method": "refund",
            "bank_account": bank_code, "reference": payload.reference,
            "payment_date": payment_date, "currency": currency,
            "index": payment_index,
        },
        actor_id=user.id, location_id=None, source="api",
        idempotency_key=key, metadata_={"request": digest},
    )
    # JE: a customer refund debits AR and credits bank; a supplier's refund debits bank
    # and credits AP
    await auto_je.create_for_doc_payment(
        session, company_id=company_id, user_id=user.id, doc_id=entity_id,
        amount=amount, payment_index=payment_index,
        bank_account_code=bank_code, doc_type=cn["doc_type"],
        payment_date=payment_date,
        base_currency=_refund_base_currency,
        # A refund is issued at the rate the credit note itself carries, and
        # there is no second rate to record: the form does not ask for one.
        doc_rate=_refund_rate,
        settlement_rate=_refund_rate,
    )
    await session.commit()
    return {"event_id": entry.id}


# ---------------------------------------------------------------------------
# Bulk payment
# ---------------------------------------------------------------------------


class BulkPaymentBody(BaseModel):
    doc_ids: list[str]
    amount: FiniteFloat
    payment_date: str  # ISO date (YYYY-MM-DD), always required
    method: str | None = None
    bank_account: str | None = None
    reference: str | None = None
    idempotency_key: str | None = None

    _real_date = field_validator("payment_date")(_calendar_date)


def _first_not_payable(rows: dict, refused: list[dict]) -> dict:
    """The refusal of the first document a bulk payment refused for its status."""
    return not_payable(dict(rows[refused[0]["doc_id"]].state))


@router.post("/bulk-payment", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "idempotency_key", "x-celerp-agent-selection": "doc_ids", "x-celerp-agent-bulk-of": "POST /docs/{entity_id}/payment"}, summary="Record payments on several invoices or bills at once.")
async def bulk_payment(payload: BulkPaymentBody, company_id: str = Depends(get_current_company_id), _: None = require_permission("record_payments"), user=Depends(get_current_user), session: AsyncSession = Depends(get_session)) -> dict:
    if not payload.doc_ids:
        raise HTTPException(status_code=422, detail=t("documents.err_no_docs_selected"))
    key, digest = _operation("bulk-payment", None, payload)
    rows = await _get_docs_for_update(session, company_id, payload.doc_ids)
    if (done := await _earlier_run(session, company_id, key, event_type="payment_batch.recorded",
                                   entity_id=None, digest=digest)) is not None:
        return done

    docs = [(doc_id, dict(rows[doc_id].state)) for doc_id in dict.fromkeys(payload.doc_ids) if doc_id in rows]
    if not docs:
        raise HTTPException(status_code=404, detail=t("documents.err_selected_docs_gone"))
    contact_ids = {s.get("contact_id") for _, s in docs if s.get("contact_id")}
    if len(contact_ids) > 1:
        raise HTTPException(status_code=422, detail=t("documents.err_selected_contacts_differ"))

    payable = []
    refused: list[dict] = []
    for doc_id, state in docs:
        if state.get("status") in UNISSUED_STATUSES:
            refused.append({"doc_id": doc_id, "reason": not_payable(state)})
            continue
        if not (is_awaiting_payment(state.get("doc_type"), state.get("status")) and is_owed(state)):
            continue
        currency = str(state.get("currency") or "USD").upper()
        payable.append((doc_id, state, currency, _payable_balance(state)))
    if not payable:
        raise HTTPException(status_code=409, detail=_first_not_payable(rows, refused) if len(refused) == 1 else refusal(
            "docs.bulk_payment_none_payable",
            "None of these documents awaits payment. Choose issued documents that still owe money."))

    currencies = {currency for _, _, currency, _ in payable}
    if len(currencies) != 1:
        raise HTTPException(
            status_code=422,
            detail=t("documents.err_selected_currencies_differ"),
        )
    currency = next(iter(currencies))
    tender = money_value(payload.amount, currency, zero_ok=True)
    if tender <= 0:
        raise HTTPException(status_code=422, detail=t("documents.err_payment_amount_positive"))
    if not payload.bank_account:
        raise HTTPException(status_code=422, detail=t("documents.err_bank_account_required"))
    await require_settlement_account(session, company_id, payload.bank_account)

    payable.sort(key=lambda x: (
        x[1].get("due_date") or x[1].get("issue_date") or "9999",
        x[1].get("issue_date") or "9999",
        x[0],
    ))

    remaining = tender
    allocations = []
    skipped: list[dict] = list(refused)
    first_refusal: HTTPException | None = None
    for doc_id, _state, _, outstanding in payable:
        if remaining <= 0:
            break
        alloc = min(remaining, outstanding)
        body = {
            "amount": to_stored_float(alloc),
            "method": payload.method,
            "reference": payload.reference,
            "payment_date": payload.payment_date,
            "bank_account": payload.bank_account,
            "currency": currency,
        }
        # A document that refuses its share is reported and leaves the rest of the batch intact.
        try:
            async with session.begin_nested():
                _entry, applied = await apply_doc_payment(
                    session, company_id, doc_id, body,
                    source="api", actor_id=user.id, idempotency_key=_step_key(key, doc_id),
                    commit=False)
        except HTTPException as exc:
            skipped.append({"doc_id": doc_id, "reason": exc.detail})
            first_refusal = first_refusal or exc
            continue
        applied_d = round_money(applied, currency)
        allocations.append({"doc_id": doc_id, "amount": to_stored_float(applied_d)})
        remaining = round_money(max(Decimal(0), remaining - applied_d), currency)
    if not allocations:
        # Nothing was paid: the first document's own refusal answers the batch.
        if refused or first_refusal is None:
            raise HTTPException(status_code=409, detail=_first_not_payable(rows, refused))
        raise first_refusal

    result = {
        "allocations": allocations,
        "skipped": skipped,
        "total_allocated": to_stored_float(round_money(tender - remaining, currency)),
        "remaining": to_stored_float(remaining),
    }
    await emit_event(
        session, company_id=company_id, entity_id=f"payment_batch:{_step_id(key)}",
        entity_type="payment_batch", event_type="payment_batch.recorded",
        data={"doc_ids": payload.doc_ids, "amount": to_stored_float(tender), "currency": currency,
              "payment_date": payload.payment_date, **result},
        actor_id=user.id, location_id=None, source="api",
        idempotency_key=key, metadata_={"request": digest, "result": result},
    )
    await session.commit()
    return result


_RECEIVING_DOC_LABEL = {"purchase_order": "purchase order", "bill": "bill", "consignment_in": "consignment"}


def _resolve_inbound_line(doc: dict, it: ReceivedItem, item_skus: dict[str, str]) -> None:
    """Tie received goods to the document line they are for, and take what they are from it.

    The receipt names the line by its id, else by its index, else by the one line holding its
    item, SKU or name. Whatever else it says about the goods (item, SKU, stock or expense)
    must agree with that line. Goods no line is for, or that two lines could be for, are
    refused: the line is added or changed first.
    """
    doc_type = doc.get("doc_type")
    label = _RECEIVING_DOC_LABEL.get(doc_type, "document")
    lines = doc.get("line_items") or []
    what = it.sku or it.name or it.item_id or "Received item"
    if it.source_line_id:
        found = [i for i, li in enumerate(lines) if li.get("line_id") == it.source_line_id]
        if len(found) != 1:
            raise HTTPException(status_code=422, detail=refusal(
                "docs.receive_line_unknown",
                f"{what}: that line is not on this document. Select Try again, then pick the line again.",
                what=what))
        index = found[0]
        if it.po_line_index not in (-1, index):
            raise HTTPException(status_code=422, detail=refusal(
                "docs.receive_line_mismatch",
                f"{what}: that line has moved on this document. Select Try again, then pick the line again.",
                what=what))
    elif it.po_line_index != -1:
        if not 0 <= it.po_line_index < len(lines):
            raise HTTPException(status_code=422, detail=t("documents.err_receive_no_line", what=what, line=it.po_line_index + 1, label=t(f"settings.doc_type_{doc_type}")))
        index = it.po_line_index
    else:
        found = [i for i, li in enumerate(lines)
                 if (it.item_id and line_item_id(li) == it.item_id)
                 or (it.sku and str(li.get("sku") or "").strip() == it.sku.strip())]
        if not found and not (it.item_id or it.sku) and (it.name or "").strip():
            found = [i for i, li in enumerate(lines)
                     if str(li.get("name") or li.get("description") or "").strip() == it.name.strip()]
        if len(found) > 1:
            raise HTTPException(status_code=422, detail=refusal(
                "docs.receive_line_ambiguous",
                f"{what}: more than one line on this document holds it. Pick the line to receive it on.",
                what=what))
        index = found[0] if found else None
    if index is None:
        raise HTTPException(status_code=422, detail=t("documents.err_what_not_label_add_label2_first", what=what, label=label, label2=label))
    line = lines[index]
    # The line's item, else the item it was written against; never a parcel a receipt made.
    pre_receipt = line.get("entity_id") if line.get("entity_id") not in set(doc.get("received_item_ids") or []) else None
    line_item = line.get("item_id") or pre_receipt or None
    line_sku = str(line.get("sku") or "").strip() or None
    line_kind = line_receive_kind(line)
    if it.item_id and it.item_id != line_item and not (line_item is None and line_sku
                                                      and item_skus.get(it.item_id) == line_sku):
        raise HTTPException(status_code=422, detail=t("documents.err_receive_line_other_item", what=what, line=index + 1, label=t(f"settings.doc_type_{doc_type}")))
    if it.sku and it.sku.strip() != (line_sku or item_skus.get(line_item or "")):
        raise HTTPException(status_code=422, detail=t("documents.err_receive_line_other_sku", what=what, line=index + 1, label=t(f"settings.doc_type_{doc_type}")))
    if it.receive_as and it.receive_as != line_kind:
        raise HTTPException(
            status_code=422,
            detail=t("documents.err_receive_line_kind", what=what, line=index + 1, label=t(f"settings.doc_type_{doc_type}"),
                     line_kind=line_kind, receive_as=it.receive_as))
    it.po_line_index = index
    it.source_line_id = line.get("line_id") or None
    it.item_id = it.item_id or line_item
    it.sku = line_sku or it.sku
    it.receive_as = line_kind
    it.name = it.name or line.get("name") or line.get("description") or None


def _unpriced_receipt(goods: str, doc: dict) -> HTTPException:
    """The refusal of received goods no line of the document ``doc`` prices (_received_goods_cost)."""
    number = str(doc.get("doc_number") or doc.get("ref_id") or "this document")
    return HTTPException(status_code=422, detail=refusal(
        "docs.unpriced_receipt",
        f"{goods}: no line of {number} prices it, so the received goods cannot be costed. "
        f"Add a line for it to {number} first, then receive it.",
        goods=goods, document=number))


def refuse_unpriced_lines(doc: dict) -> None:
    """Refuse to finalize or buy a supplier document holding a line without a price: a scan or
    an add from inventory at a cost list leaves the line of an item whose goods cost is unknown
    unpriced, and the bill's entry needs an amount for every line (auto_je.bill_line_charges).
    A consignment is checked at finalize, while its lines can still be priced."""
    currency = doc.get("currency") or "USD"
    for li in doc.get("line_items") or []:
        if document_line_amount(li, currency) is None:
            goods = str(li.get("sku") or li.get("name") or li.get("description") or li.get("item_id") or "")
            raise HTTPException(status_code=422, detail=refusal(
                "docs.unpriced_line", f"{goods}: this line has no price. Enter its price, then try again.",
                goods=goods))


async def _received_goods_cost(session: AsyncSession, company_id, doc: dict, it: ReceivedItem, stock_qty: float,
                               before: Decimal) -> float | None:
    """What the received goods cost in the books' currency, or None when no line prices them.

    The document line the receipt was resolved to prices them per purchase unit in the
    document's currency, and they cost that less their share of the document's discount. A
    unit cost given on the receipt (per stock unit, in the books' currency) must agree with
    the line's price, since the bill books the line. ``before`` is the purchase units of the
    line received ahead of these goods, summed exactly (sum_quantities).
    """
    from celerp.services import auto_je

    lines = doc.get("line_items") or []
    if not 0 <= it.po_line_index < len(lines):
        return None
    line = lines[it.po_line_index]
    currency = str(doc.get("currency") or "").upper()
    unit = document_line_unit(line, currency)
    if unit is None:
        return None
    company = await session.get(Company, company_id)
    base_currency = (company.settings or {}).get("currency", "USD") if company else "USD"
    rate = _require_doc_rate_http(doc, base_currency)
    amount = unit * to_decimal(it.quantity_received)
    cost = to_base(amount, rate, base_currency)
    if it.cost_price is not None:
        given, priced = (round_money(v, base_currency) for v in (to_decimal(it.cost_price) * to_decimal(stock_qty), cost))
        if given != priced:
            doc_label = _RECEIVING_DOC_LABEL.get(doc.get("doc_type"), "document")
            raise HTTPException(
                status_code=422,
                detail=(t("documents.err_value_receipt_cost_stored_float_differs", value=it.sku or it.name or it.item_id, to_stored_float=to_stored_float(given), doc_label=doc_label, to_stored_float2=to_stored_float(priced), doc_label2=doc_label)),
            )
    # Goods are carried at what the bill's entry books for their line: net of its share of
    # the discount, converted as the entry converts it. A receipt takes the line's amount up
    # to its last unit less what the receipts before it took, so the receipts of a whole
    # line carry to the cent what the bill booked for it.
    booked = auto_je.bill_line_base(doc, base_currency).get(it.po_line_index)
    ordered = to_decimal(line.get("quantity") or 0)
    if booked is not None and ordered > 0:
        cost = to_stored_float(received_share(booked, before, sum_quantities((before, it.quantity_received)),
                                              ordered, base_currency))
    return cost


def _received_landed(landed: dict[str, Decimal], line: dict, before: Decimal, quantity: float,
                     currency: str) -> dict[str, float]:
    """Kind -> the landed cost ``quantity`` purchase units of a line take, the line taking
    ``landed`` of each kind in all (compute_bill_landed_allocation) and ``before`` of its units
    received ahead of them (summed exactly, sum_quantities). Each receipt takes the line's
    landed cost up to its last unit less what the receipts before it took, so a line's receipts
    take its whole landed cost exactly. What a receipt booked and still stands is read as it
    booked it (_booked_landed); this works out the rest, the receipts a bill had not booked."""
    ordered = to_decimal(line.get("quantity") or 0)
    if ordered <= 0:
        return {}
    after = sum_quantities((before, quantity))
    shares = {kind: to_stored_float(received_share(amount, before, after, ordered, currency))
              for kind, amount in landed.items()}
    return {kind: amount for kind, amount in shares.items() if amount}


def _refuse_receipt_when_not_open(state: dict) -> None:
    """Goods are received only in the statuses RECEIVABLE_STATUSES names for the document.

    A bill not yet issued books nothing, so goods received on it would sit on no entry. That
    includes a draft an earlier release already received goods on."""
    if bill_not_issued(state):
        raise HTTPException(status_code=409, detail=refusal(
            "docs.receive_draft_bill",
            "This bill is still a draft, so it has not booked these goods. "
            "Finalize the bill first, then receive them."))
    if not receivable(state):
        raise HTTPException(status_code=409, detail=refusal(
            "docs.receive_not_open",
            "This document is not open for receiving, so no goods can be received on it."))


@router.post("/{entity_id}/receive", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "idempotency_key", "x-celerp-agent-result-permissions": ["set_inventory_prices"]}, summary="Receive the goods of a purchase order into stock.")
async def receive_po(entity_id: str, payload: ReceiveBody, company_id: str = Depends(get_current_company_id), _: None = require_permission("fulfill_documents"), role: str = Depends(get_current_role), settings: dict = Depends(get_current_company_settings), user=Depends(get_current_user), session: AsyncSession = Depends(get_session)) -> dict:
    # A receipt adds to the quantity and cost of the lots it reads, so it waits for any
    # receipt or cost change in flight and reads what that one committed.
    row = await _get_doc(session, company_id, entity_id, for_update=True)
    key, digest = _operation("receive", entity_id, payload)
    if (done := await _earlier_run(session, company_id, key, event_type="doc.received",
                                   entity_id=entity_id, digest=digest, with_event_id=True)) is not None:
        return done
    doc_type = row.state.get("doc_type")
    if doc_type not in ("purchase_order", "bill", "consignment_in"):
        raise HTTPException(status_code=409, detail=t("documents.err_receive_wrong_type"))
    _refuse_receipt_when_not_open(row.state)
    if doc_type == "consignment_in" and not row.state.get("contact_id"):
        raise HTTPException(status_code=409, detail=refusal(
            "consignment.receive.no_consignor",
            "This consignment has no consignor, so there is no one to owe for its goods when they sell. "
            "Open the consignment and choose the consignor first."))

    result = await record_receipt(session, company_id, row, payload, key, digest,
                                  role=role, settings=settings, user=user)
    await session.commit()
    return result


async def record_receipt(session: AsyncSession, company_id, row: Projection, payload: ReceiveBody, key: str,
                         digest: str, *, role: str, settings: dict, user) -> dict:
    """Receive ``payload`` onto the locked document ``row`` as the operation ``key``: the
    goods come into stock (a purchase order's onto the lots it names, a bill's or
    consignment's as new parcels) and a purchase order's receipt books them (Dr the lot's
    account / Cr payables), a bill's capitalises its landed cost. Writes doc.received and
    answers what the receipt did; the caller checks the document may receive and commits.
    Shared by the receive route and an import that records its goods now."""
    from celerp.services import auto_je

    refuse_unset_line_tax(row.state.get("line_items"), row.state, receiving=True)
    entity_id = row.entity_id
    doc_type = row.state.get("doc_type")
    location_uuid = await require_company_location(session, company_id, payload.location_id)

    is_consignment = doc_type == "consignment_in"
    # Inbound docs always create new parcels - never adjust an existing item's qty.
    # bill and consignment_in are both inbound: goods arrive and become new catalog entries.
    # purchase_order is outbound-style: it adjusts qty on the canonical item record.
    is_inbound = doc_type in ("bill", "consignment_in")
    created_item_ids: list[str] = []

    # Build sell_by lookup: item projections are authoritative; doc line items as fallback
    sell_by_map = await _get_item_sell_by_map(session, company_id)
    doc_line_sell_by: dict[str, str] = {
        li.get("sku", ""): li.get("sell_by") or ""
        for li in (row.state.get("line_items") or [])
        if li.get("sku")
    }
    unit_map = await _get_unit_map(session, company_id)
    # Build purchase_conversion_factor lookups: item_id → factor, sku → factor (default 1)
    all_item_rows = (
        await session.execute(
            select(Projection).where(
                Projection.company_id == company_id,
                Projection.entity_type == "item",
            )
        )
    ).scalars().all()
    item_skus = {r.entity_id: str(r.state.get("sku") or "").strip() for r in all_item_rows}
    for it in payload.received_items:
        _resolve_inbound_line(row.state, it, item_skus)
    _recv_price_lists = (await get_price_config(session, company_id))[0]
    item_conversion_map: dict[str, float] = {
        r.entity_id: float(r.state.get("purchase_conversion_factor") or 1)
        for r in all_item_rows
    }
    sku_conversion_map: dict[str, float] = {
        str(r.state.get("sku") or "").strip(): float(r.state.get("purchase_conversion_factor") or 1)
        for r in all_item_rows
        if r.state.get("sku")
    }
    # doc line conversion factors override sku_conversion_map (user may have set them on the PO)
    doc_line_conversion: dict[str, float] = {
        str(li.get("sku") or "").strip(): float(li.get("purchase_conversion_factor") or 1)
        for li in (row.state.get("line_items") or [])
        if li.get("sku")
    }
    # Landed-cost allocation: spread this bill's freight/duty/insurance/non-recoverable-VAT charges
    # across its stocked goods lines (by value). Each received parcel carries the part of its line's
    # landed cost its units take (_received_landed), so each item's cost reflects landed cost.
    bill_alloc: dict[int, dict[str, Decimal]] = {}
    landed_drawdown: dict[int, dict[str, float]] = {}   # bill line -> kind -> landed cost capitalised by this receipt
    if doc_type == "bill":
        bill_alloc = await compute_bill_landed_allocation(session, company_id, row.state)

    for it in payload.received_items:
        sell_by = sell_by_map.get(it.sku or "") or doc_line_sell_by.get(it.sku or "", "") or None
        validate_line_quantity(it.quantity_received, sell_by, unit_map, label=it.name or it.sku or "Received item")
        _stated_measures(it.weight, it.pieces)

    # A line is received up to what it orders, across every receipt on it. Goods sent back
    # are credited against the line, so replacing them means raising the line first.
    lines = row.state.get("line_items") or []
    held = _line_quantities_received(row.state)
    for it in payload.received_items:
        before = held.get(it.po_line_index, Decimal(0))
        held[it.po_line_index] = sum_quantities((before, it.quantity_received))
        ordered = to_decimal(lines[it.po_line_index].get("quantity") or 0)
        if held[it.po_line_index] > ordered:
            name, remaining = it.name or it.sku or it.item_id, max(Decimal(0), ordered - before)
            raise HTTPException(status_code=422, detail=refusal(
                "docs.receive_more_than_line",
                f"{name}: this line is for {plain_number(ordered)} and {plain_number(before)} has been "
                f"received, so at most {plain_number(remaining)} more can be received. Change the line "
                "first to receive more.",
                name=name, ordered=plain_number(ordered), received=plain_number(before),
                remaining=plain_number(remaining)))

    # Received parcels each get a fresh sequential barcode so every physical lot is
    # scannable and barcode uniqueness (the physical-lot key now that SKU may repeat)
    # actually holds. Allocate the whole batch in one locked call AFTER validation so
    # concurrent receipts mint distinct barcodes; the lock is held until this request
    # commits. The DB unique index is the backstop, not the normal mechanism.
    from celerp_inventory.routes import restock_measures
    from celerp_inventory.services import (
        allocate_internal_codes,
        goods_basis,
        goods_cost_known,
        resolve_catalog_anchor_for_item,
        new_item_amounts,
        topped_up_cost,
    )

    def _creates_parcel(it) -> bool:
        return not (it.item_id and not is_inbound) and it.receive_as == "stock"

    # One pricing for the whole receipt: what each received line cost is both what it adds
    # to its lot and what a purchase order receipt books, so the two cannot disagree.
    priced: list[tuple[float, float, float | None]] = []  # (conversion, stock quantity, cost)
    so_far = _line_quantities_received(row.state)  # purchase units of each line received ahead
    received_before = dict(so_far)
    ahead: list[Decimal] = []  # per received item, the purchase units of its line received before it
    for it in payload.received_items:
        before = so_far.get(it.po_line_index, Decimal(0))
        ahead.append(before)
        so_far[it.po_line_index] = sum_quantities((before, it.quantity_received))
        if it.item_id and not is_inbound:
            conversion = item_conversion_map.get(it.item_id, 1)
        elif it.receive_as == "stock":
            _sku = (it.sku or (it.name or "").strip().upper().replace(" ", "-")[:40]).strip()
            conversion = (
                (item_conversion_map.get(it.item_id) if it.item_id else None)
                or doc_line_conversion.get(_sku)
                or sku_conversion_map.get(_sku)
                or 1
            )
        else:
            conversion = 1
        stock_qty = float(it.quantity_received) * conversion
        cost: float | None = None
        if is_consignment:
            # Consigned goods are costed from their consignment line. A foreign-currency
            # consignment may have no rate until it is invoiced, and its goods carry no cost
            # until then. A different cost on the receipt is a price edit, so only a role that
            # sets prices may give one.
            base_currency = settings.get("currency", "USD")
            try:
                rate_known = doc_rate(row.state, base_currency) is not None
            except Refused as exc:
                raise HTTPException(status_code=422, detail=refusal_detail(exc)) from exc
            if rate_known:
                cost = await _received_goods_cost(session, company_id, row.state, it.model_copy(update={"cost_price": None}), stock_qty,
                                                  before)
            if it.cost_price is not None:
                given = to_decimal(it.cost_price) * to_decimal(stock_qty)
                if cost is None or round_money(given, base_currency) != round_money(cost, base_currency):
                    reject_price_change({"cost_price"}, role, settings)
                    cost = round_basis(given)
        elif doc_type == "purchase_order" or it.receive_as == "stock":
            cost = await _received_goods_cost(session, company_id, row.state, it, stock_qty, before)
            if cost is None:
                raise _unpriced_receipt(it.sku or it.name or it.item_id, row.state)
        negative = negative_cost_error(str(it.sku or it.name or it.item_id), cost)
        if negative:
            raise HTTPException(status_code=422, detail=negative)
        priced.append((conversion, stock_qty, cost))

    _new_parcel_count = sum(1 for it in payload.received_items if _creates_parcel(it))
    # Each parcel's landed cost: its part of what is left of each of the bill's charges (the
    # standing entry's charge less what the receipts before drew, under any release).
    receipt_landed: list[dict[str, Decimal]] = [{} for _ in payload.received_items]
    if any(bill_alloc.values()):
        receipt_landed = landed_received(
            bill_alloc, row.state.get("line_items") or [], received_before,
            [(it.po_line_index, to_decimal(it.quantity_received), _creates_parcel(it)) for it in payload.received_items],
            await auto_je.landed_left(session, company_id, entity_id, bill_alloc), books_currency(settings))
    _recv_barcodes = await allocate_internal_codes(session, company_id, _new_parcel_count) if _new_parcel_count else []
    _recv_barcode_idx = 0
    added_to_lot: dict[int, dict] = {}  # line -> what it added to a lot already on hand
    line_lot_account: dict[int, str] = {}  # line -> inventory account of the lot it added stock to
    landed_by_account: dict[int, dict[tuple[str, str], Decimal]] = {}  # bill line -> (receiving lot's account, lot) -> landed cost capitalised
    purchased_account = await new_lot_account(session, company_id, AccountRole.INVENTORY_PURCHASED)

    for line_no, (it, (conversion, stock_qty_received, received_cost)) in enumerate(zip(payload.received_items, priced)):
        if it.item_id and not is_inbound and it.receive_as == "stock":
            # PO (outbound-style): adjust quantity on the canonical catalog item.
            item = await session.get(Projection, {"company_id": company_id, "entity_id": it.item_id})
            if item is None:
                raise HTTPException(status_code=404, detail=t("documents.err_receive_item_gone", item=it.item_id))
            lot_before = dict(item.state)
            measures = _receipt_measures(it, lot_before, unit_map, stock_qty_received)
            new_qty = float(item.state.get("quantity", 0) or 0) + stock_qty_received
            # The receipt adds what these goods cost to the lot's basis, so a delivery at a new
            # price moves the lot's unit cost to the weighted average of old and new stock, or
            # leaves it unknown when the stock on hand has no known cost. The landed cost the
            # lot carries stays as it is: the goods joining it bring none of it.
            adjustment: dict = {"new_qty": new_qty, **topped_up_cost(item.state, received_cost)}
            await emit_event(
                session, company_id=company_id, entity_id=it.item_id, entity_type="item", event_type="item.quantity.adjusted",
                data=adjustment,
                actor_id=user.id, location_id=None, source="api",
                idempotency_key=_step_key(key, "line", line_no), metadata_={"source_doc": entity_id},
            )
            await restock_measures(
                session, company_id=company_id, user_id=user.id, lot_id=it.item_id, lot_state=lot_before,
                new_qty=new_qty, unit_map=unit_map, weight_delta=measures.get("weight"),
                pieces_delta=measures.get("pieces"), source="api",
                idempotency_key=_step_key(key, "line", line_no, "measures"), metadata={"source_doc": entity_id},
            )
            added_to_lot[line_no] = {"lot_quantity_added": stock_qty_received, "lot_cost_added": received_cost}
            if not is_consignment:
                line_lot_account[line_no] = lot_account(item.state)
        else:
            # Inbound doc (bill, consignment_in): always create a new parcel.
            # If item_id is set it refers to a catalog template - use it for attribute inheritance only.
            if it.receive_as != "stock":
                continue
            if not it.name:
                raise HTTPException(status_code=422, detail=t("documents.err_receive_name_required"))
            # Auto-generate SKU from name if not provided (e.g. custom ad-hoc items)
            _sku = it.sku or it.name.strip().upper().replace(" ", "-")[:40]

            # Template: prefer existing item by item_id, fall back to SKU match.
            template_state: dict = {}
            catalog_item_id: str | None = None
            if it.item_id:
                tmpl_row = await session.get(Projection, {"company_id": company_id, "entity_id": it.item_id})
                if tmpl_row:
                    template_state = tmpl_row.state
                    if tmpl_row.entity_type == "item":
                        try:
                            catalog_item_id = (
                                await resolve_catalog_anchor_for_item(
                                    session, company_id, tmpl_row.entity_id
                                )
                            ).entity_id
                        except ValueError:
                            # A historical physical row may not have a resolvable
                            # catalog family. Keep receiving safe without asserting
                            # a false product relation.
                            catalog_item_id = None
            if not template_state:
                template_state = next(
                    (r.state for r in all_item_rows
                     if str(r.state.get("sku") or "").strip() == _sku.strip()),
                    {},
                )
            # sku_ref is an alias kept for clarity below
            sku_ref: dict = template_state

            # Bill line item: explicit user-set fields take highest priority over sku_ref
            _lines = row.state.get("line_items") or []
            doc_line: dict = _lines[it.po_line_index] if 0 <= it.po_line_index < len(_lines) else {}

            # Fields to inherit from existing item; barcode and rfid_epc excluded (both are
            # per-physical-unit: a received parcel is a new unit, so it mints a fresh barcode
            # and carries no physical RFID/EPC tag). gtin is a product identifier and IS
            # inherited from the catalog template. The weight and pieces are the parcel's own
            # measures, so they are never copied from the template: unstated, they are unknown.
            _INHERIT = (
                "category", "unit", "sell_by", "description",
                "cost_price", "wholesale_price", "retail_price",
                "tax_codes", "hs_code", "weight_unit",
                "dimensions", "dimensions_unit", "purchase_sku",
                "purchase_name", "purchase_unit", "purchase_conversion_factor",
                "allow_splitting", "default_sell_qty", "pick_method", "gtin",
            )
            item_data: dict = {k: sku_ref[k] for k in _INHERIT if k in sku_ref and sku_ref[k] is not None}
            if not goods_cost_known(sku_ref):
                # An unknown goods cost is never copied as a number.
                item_data.pop("cost_price", None)
            if catalog_item_id:
                item_data["catalog_item_id"] = catalog_item_id
            # Copy dynamic category-specific attributes (measurements, shape/cut, etc.)
            if _template_attrs := {k: v for k, v in (sku_ref.get("attributes") or {}).items()
                                   if k not in ("weight", "pieces")}:
                item_data["attributes"] = _template_attrs
            # Bill line item fields override sku_ref (user explicitly set these on the bill)
            for _f in ("category", "attributes"):
                _doc_val = doc_line.get(_f)
                _payload_val = getattr(it, _f, None)
                _v = _doc_val or _payload_val
                if _v:
                    item_data[_f] = _v
            # With no item to name the unit, an unconverted parcel is counted in its line's unit.
            if not item_data.get("sell_by") and conversion == 1 and (_line_unit := doc_line.get("sell_by") or doc_line.get("unit")):
                item_data["sell_by"] = _line_unit
            # Attributes from the bill line or the request are caller-authored, so a price
            # among them (other than one carried over unchanged from the item) takes the
            # same set_inventory_prices gate as every inventory writer.
            _inherited = _template_attrs | {k: sku_ref.get(k) for k in _INHERIT}
            _authored = {k: v for k, v in (item_data.get("attributes") or {}).items() if _inherited.get(k) != v}
            reject_system_item_fields({"attributes": _authored})
            reject_price_change(price_keys_in({"attributes": _authored}, _recv_price_lists), role, settings)
            # Payload values always take precedence for the fields below
            item_data.update({
                "sku": _sku,
                "name": it.name,
                "quantity": stock_qty_received,
                "location_id": payload.location_id,
            })
            measures = _receipt_measures(it, item_data, unit_map, stock_qty_received)
            if "weight" in measures:
                item_data["weight"] = measures["weight"]
            if "pieces" in measures:
                item_data["attributes"] = {**(item_data.get("attributes") or {}), "pieces": measures["pieces"]}
            # Sold by weight, the parcel weighs its quantity, in the unit it is sold by.
            item_data.update(new_item_amounts(item_data, unit_map))
            # Fresh sequential barcode per physical lot (unique + scannable), taken
            # from the batch allocated under the code-namespace lock above.
            item_data["barcode"] = _recv_barcodes[_recv_barcode_idx]
            _recv_barcode_idx += 1
            if received_cost is not None:
                item_data["cost_total"] = received_cost
            # Attach the parcel's landed cost (receipt_landed) as its landed pools: the projection
            # derives cost_total = cost_base + Σ pools.
            _landed = {k: to_stored_float(v) for k, v in receipt_landed[line_no].items()}
            if _landed:
                item_data["landed_costs"] = {f"{entity_id}::{k}": amount for k, amount in _landed.items()}
                _drawn = landed_drawdown.setdefault(it.po_line_index, {})
                for _k, _amount in _landed.items():
                    _drawn[_k] = round_basis(money_total([_drawn.get(_k), _amount]))
            if not is_consignment:
                # Received goods are booked as purchased inventory, so the lot records that account.
                item_data[LOT_ACCOUNT_FIELD] = purchased_account
            if is_consignment:
                item_data["consignment_flag"] = "in"
                # Pair the new parcel with the consignment doc: inventory renders the
                # number in the status cell and q-search matches it.
                item_data["status_doc_id"] = entity_id
                item_data["status_doc_number"] = row.state.get("doc_number") or row.state.get("ref_id") or ""
            new_eid = f"item:{_step_id(key, 'line', line_no)}"
            created_item_ids.append(new_eid)
            await emit_event(
                session,
                company_id=company_id,
                entity_id=new_eid,
                entity_type="item",
                event_type="item.created",
                data=item_data,
                actor_id=user.id,
                location_id=location_uuid,
                source="api",
                idempotency_key=_step_key(key, "line", line_no),
                metadata_={"source_doc": entity_id},
            )
            if not is_consignment and (doc_type == "purchase_order" or _landed):
                parcel = await session.get(Projection, {"company_id": company_id, "entity_id": new_eid})
                line_lot_account[line_no] = lot_account(parcel.state)
                if _landed:
                    code = (line_lot_account[line_no], new_eid)
                    _kept = landed_by_account.setdefault(it.po_line_index, {})
                    _kept[code] = money_total([_kept.get(code), *_landed.values()])

    # What this receipt did with each line it received: stock lines add stock, the rest none.
    line_counts = {"stock": 0, "expense": 0, "asset": 0}
    for it in payload.received_items:
        line_counts[it.receive_as] += 1
    result = {"line_counts": line_counts}
    entry = await emit_event(
        session, company_id=company_id, entity_id=entity_id, entity_type="doc", event_type="doc.received",
        data={
            "received_items": [{**x.model_dump(exclude_none=True), **added_to_lot.get(i, {})}
                               for i, x in enumerate(payload.received_items)],
            "location_id": payload.location_id,
            "received_by": str(user.id),
            "notes": payload.notes,
            "created_item_ids": created_item_ids,
        },
        actor_id=user.id, location_id=location_uuid, source="api",
        idempotency_key=key, metadata_={"request": digest, "result": result},
    )

    if doc_type == "purchase_order":
        # A purchase order books the goods this receipt brought in: Dr inventory / Cr AP. The
        # bill it becomes books only what its receipts have not.
        # Goods added to stock are booked on their lot's inventory account; anything else
        # on the account of the role it was received as.
        # The entry records the items it books, so the extended journal names them per receipt,
        # and each debit names the order lines behind it, so it carries their funds.
        debits: dict = {}
        booked: list[dict] = []
        order_lines = row.state.get("line_items") or []
        for line_no, (it, (_, _, received_cost)) in enumerate(zip(payload.received_items, priced)):
            receipt_role = auto_je.po_receipt_role(row.state, it.receive_as)
            target = (line_lot_account.get(line_no, receipt_role)
                      if receipt_role == AccountRole.INVENTORY_PURCHASED else receipt_role)
            idx = received_line_index(order_lines, it.model_dump())
            by_line = debits.setdefault(target, {})
            n = idx + 1 if idx is not None else None
            by_line[n] = money_total([by_line.get(n), received_cost])
            booked.append({"item": line_label(order_lines[idx]) if idx is not None else (it.sku or it.name or ""),
                           "quantity": float(it.quantity_received), "cost": received_cost})
        await auto_je.create_for_po_receipt(
            session, company_id=company_id, user_id=user.id, po_id=entity_id,
            receipt_key=key, debits=debits, items=booked,
        )
    elif doc_type == "bill" and landed_drawdown:
        # A bill already recognised goods + AP at finalize (create_for_bill_conversion); receiving must
        # NOT re-post that JE (it would double-count inventory and AP). Receipt only capitalises the
        # received landed cost from the clearing accounts into inventory (Dr inventory / Cr clearing).
        await auto_je.create_for_landed_capitalisation(
            session, company_id=company_id, user_id=user.id, doc_id=entity_id,
            landed_by_line=landed_drawdown, kept_by_line=landed_by_account, receive_suffix=key,
        )
    # consignment_in: no JE (goods not owned).
    return {"event_id": entry.id, **result}


@dataclass
class _LotFreight:
    """The landed cost a bill charged for the goods its receipts put into one lot (the lot's
    part of compute_bill_landed_allocation), by kind, the stock units those goods came to, and
    the same for each document line that fed the lot."""

    row: Projection
    charged: dict[str, float]
    came: Decimal
    lines: dict[int, tuple[dict[str, float], Decimal]]  # line -> (kind -> landed cost, stock units)

    def sent_back(self, kind: str, pool: Decimal, units: Decimal, before: Decimal,
                  line: int | None, line_before: Decimal, currency: str) -> Decimal:
        """What ``units`` of the bill's own goods going back to its supplier take of its landed
        cost of ``kind``, its lot and the lots split off it holding ``pool`` of it, ``before`` of
        the bill's units in the lot (``line_before`` of the line's) gone back already: what the
        bill charged per unit of its goods, the line's when ``line`` is named, to the cent
        (received_share), never more than the lots hold. The last of the bill's units take
        whatever the lots still hold, so all of it leaves with them. Units are exact (Decimal):
        the last of them reaching what came is an exact comparison."""
        if before + units >= self.came:
            return max(pool, Decimal(0))
        charged, came, done = self.charged.get(kind, 0.0), self.came, before
        if line is not None and line in self.lines:
            line_charged, came = self.lines[line]
            charged, done = line_charged.get(kind, 0.0), line_before
        if came <= 0:
            return Decimal(0)
        return max(Decimal(0), min(received_share(charged, done, done + units, came, currency), pool))


async def _bill_freight(session: AsyncSession, company_id, doc_id: str, state: dict, currency: str,
                        allocation: dict | None = None) -> dict[str, _LotFreight]:
    """Per lot a document's receipts made or added to, the landed cost it charged for the goods
    it put there (_LotFreight): the one source of a bill's landed cost on its goods, which every
    path that moves it reads (a return to the supplier, a bill finalized after its goods came
    in, and through the lots' pools a bill taken back to draft). Each receipt takes its line's
    landed cost as that receipt booked it (_booked_landed); a receipt that booked none of it
    standing now (goods received before the bill was finalized) takes its line's landed cost up
    to its last unit less what the receipts before it took (_received_landed), as the receipt
    of a finalized bill does. Empty when the receipts' lots cannot be told."""
    out: dict[str, _LotFreight] = {}
    received = state.get("received_items") or []
    lots = await _receipt_lots(session, company_id, doc_id, state) if received else None
    if lots is None:
        return out
    if allocation is None:
        allocation = await compute_bill_landed_allocation(session, company_id, state)
    made = await _parcels_made(session, company_id, state)
    booked = await _booked_landed(session, company_id, doc_id, [into[0] for into in lots if into and into[1]])
    lines = state.get("line_items") or []
    ahead: dict[int, Decimal] = {}  # line index -> its purchase units received so far
    for x, into in zip(received, lots):
        index = received_line_index(lines, x)
        purchase_units = float(x.get("quantity_received") or 0)
        before = ahead.get(index, Decimal(0))
        if index is not None:
            ahead[index] = sum_quantities((before, purchase_units))
        if into is None or index is None:
            line_shares = {}
        elif into[1] and into[0] in booked:
            line_shares = booked[into[0]]
        else:
            line_shares = _received_landed(allocation.get(index, {}), lines[index], before, purchase_units, currency)
        if not line_shares:
            continue
        lot_id, new = into
        if lot_id not in out:
            lot = await session.get(Projection, {"company_id": company_id, "entity_id": lot_id})
            if lot is None:
                continue
            out[lot_id] = _LotFreight(row=lot, charged={}, came=Decimal(0), lines={})
        freight = out[lot_id]
        if new:
            added_units = to_decimal(made.get(lot_id, (0.0, None))[0])
        elif "lot_quantity_added" in x:
            added_units = to_decimal(x["lot_quantity_added"] or 0)
        else:
            added_units = to_decimal(purchase_units) * to_decimal(freight.row.state.get("purchase_conversion_factor") or 1)
        line_charged, line_came = freight.lines.get(index, ({}, Decimal(0)))
        for kind, amount in line_shares.items():
            freight.charged[kind] = money_total((freight.charged.get(kind, 0.0), amount))
            line_charged[kind] = money_total((line_charged.get(kind, 0.0), amount))
        freight.came += added_units
        freight.lines[index] = (line_charged, line_came + added_units)
    return out


async def _booked_landed(session: AsyncSession, company_id, doc_id: str,
                        lot_ids: list[str]) -> dict[str, dict[str, float]]:
    """Lot -> kind -> the landed cost of document ``doc_id`` the receipt that made the lot put
    on it, as it recorded it, for each of ``lot_ids`` whose receipt's capitalisation
    (auto_je.landed_cap_id, in the generation standing now: current_entry)
    is posted. A lot whose receipt's capitalisation was voided (the bill taken back to draft)
    or that came in before the bill booked any is left out: what it takes is worked out again."""
    from celerp.services import auto_je

    posted = {row.entity_id for row in await auto_je._posted_landed_caps(session, company_id, doc_id)}
    prefix = f"{doc_id}::"
    out: dict[str, dict[str, float]] = {}
    for entry in await _lots_created(session, company_id, lot_ids):
        receipt = (entry.idempotency_key or "").rpartition(":line:")[0]
        if not receipt or await auto_je.current_entry(
                session, company_id, auto_je.landed_cap_id(doc_id, receipt)) not in posted:
            continue
        kinds = out.setdefault(entry.entity_id, {})
        for pool, amount in ((entry.data or {}).get("landed_costs") or {}).items():
            if pool.startswith(prefix) and amount:
                kind = pool.removeprefix(prefix)
                kinds[kind] = to_stored_float(money_total((kinds.get(kind, 0.0), amount)))
    return out


def _own_units(returned: dict, made: dict) -> float:
    """The document's own units among goods it sent back: those it took off what it added to a
    lot already on hand, or all of them from a lot it made."""
    if "lot_quantity_taken" in returned:
        return float(returned["lot_quantity_taken"] or 0)
    return float(returned.get("quantity_returned") or 0) if received_lot_of(returned) in made else 0.0


def _own_units_back(state: dict, made: dict) -> dict[str, Decimal]:
    """Lot a document brought goods into -> its own units sent back from the lot and the lots
    split off it (_own_units), summed exactly (sum_quantities)."""
    back: dict[str, Decimal] = {}
    for x in state.get("returned_items") or []:
        lot = received_lot_of(x)
        back[lot] = sum_quantities((back.get(lot, 0), _own_units(x, made)))
    return back


async def _freight_sent_back(session: AsyncSession, company_id, user_id, doc_id: str, item: Projection,
                             root: str, freight: _LotFreight, units: Decimal, before: Decimal, line: int | None,
                             line_before: Decimal, whole: bool, currency: str, key: str,
                             lot_moved: dict[str, Decimal]) -> tuple[dict[str, float], dict[str, Decimal]]:
    """What ``units`` of document ``doc_id``'s own goods going back from ``item`` take of its
    landed cost (_LotFreight.sent_back), against what the lot it brought them into and the lots
    split off it since still hold of it: (the part ``item`` gives, by pool, for carve_cost's
    ``landed_part``; what the other lots of the lineage give on top, by pool). The other lots
    give theirs out of what each holds (money.booked_shares) and what they give is added to
    ``lot_moved`` by inventory account, so it leaves stock with the goods."""
    first = await _standing_receipt_since(session, company_id, doc_id) or 0
    root_row = await session.get(Projection, {"company_id": company_id, "entity_id": root}, populate_existing=True)
    members = [r for r in [root_row, *(await _split_since(session, company_id, [root], first))[root]]
               if r is not None and in_stock(r.state)]
    for r in members:
        await session.refresh(r)
    part: dict[str, float] = {}
    extra: dict[str, Decimal] = {}
    for kind in freight.charged:
        pool = f"{doc_id}::{kind}"
        held = {r.entity_id: to_decimal((r.state.get("landed_costs") or {}).get(pool) or 0) for r in members}
        own = to_decimal((item.state.get("landed_costs") or {}).get(pool) or 0)
        held[item.entity_id] = own
        take = freight.sent_back(kind, sum(held.values(), Decimal(0)), units, before, line, line_before, currency)
        part[pool] = to_stored_float(own if whole else min(take, own))
        if take <= own:
            continue
        others = [r for r in members if r.entity_id != item.entity_id and held[r.entity_id] > 0]
        gives = booked_shares([Booked(held[r.entity_id], 1) for r in others], take - own, currency)
        for r, given in zip(others, gives):
            if not given:
                continue
            await emit_event(
                session, company_id=company_id, entity_id=r.entity_id, entity_type="item",
                event_type="item.landed_cost.allocated",
                data={"source_bill_id": doc_id, "kind": kind, "amount": to_stored_float(held[r.entity_id] - given)},
                actor_id=user_id, location_id=None, source="api",
                idempotency_key=_step_key(key, r.entity_id, kind), metadata_={"source_doc": doc_id},
            )
            code = lot_account(r.state)
            lot_moved[code] = lot_moved.get(code, Decimal(0)) + given
        extra[pool] = take - own
    return part, extra


async def _capitalise_landed_received(session: AsyncSession, company_id, user_id, doc_id: str,
                                      state: dict, suffix: str) -> None:
    """Landed cost a bill charged for goods that came in before it was finalized (a purchase
    order received, then made into the bill), through the entry goods received after the bill
    take it by (auto_je.create_for_landed_capitalisation). It is spread as it would have been
    had the bill been finalized at the receipt, by replaying what the lots holding those goods
    did with them (_freight_since_receipt over _receipt_family). A lot whose lineage already
    carries this bill's landed cost is left as it is, so a bill finalized again takes nothing
    twice, wherever its lots were merged since."""
    from celerp.services import auto_je

    received = state.get("received_items") or []
    if not received:
        return
    allocation = await compute_bill_landed_allocation(session, company_id, state)
    if not any(allocation.values()):
        return
    first = await _standing_receipt_since(session, company_id, doc_id)
    currency = await auto_je.company_currency(session, company_id)
    freight_of = await _bill_freight(session, company_id, doc_id, state, currency, allocation)
    made = await _parcels_made(session, company_id, state)
    lots = await _bill_lineage(session, company_id, state)
    carried = {pool for row, _, _ in lots for pool, amount in (row.state.get("landed_costs") or {}).items()
               if amount and pool.partition("::")[0] == doc_id}
    # Each lot's landed cost is told by the bill lines that fed it, as each charged it.
    by_kind: dict[int, dict[str, float]] = {}
    by_account: dict[int, dict[str, float]] = {}
    expensed: dict[int, dict[AccountRole, float]] = {}
    fed: dict[str, dict[int, Decimal]] = {}  # receipt lot -> bill line -> the landed cost it charged

    def _by_line(into: dict, lot_id: str, key, amount) -> None:
        for index, part in auto_je.split_on_weights(fed[lot_id], amount, currency):
            on_line = into.setdefault(index, {})
            on_line[key] = money_total((on_line.get(key, 0.0), to_stored_float(part)))

    in_hand: dict[str, list[tuple[str, Decimal]]] = {}  # lot in stock -> (receipt lot, what it kept of its landed cost)
    # A lot merged from more than one receipt lot holds a part of each lot's freight.
    kept: dict[str, tuple[Projection, dict[str, Decimal]]] = {}
    sent: dict[str, tuple[Projection, dict[str, Decimal]]] = {}
    for lot_id, freight in freight_of.items():
        if freight.came <= 0 or any(f"{doc_id}::{k}" in carried for k in freight.charged):
            continue
        family = await _receipt_family(session, company_id, lot_id, first or 0, lots)
        spread = await _freight_since_receipt(session, company_id, doc_id, state, lot_id, freight, first,
                                              made, currency, family)
        fed[lot_id] = {index: money_total(charged.values()) for index, (charged, _) in freight.lines.items()}
        for role, amounts in ((AccountRole.STOCK_SHRINKAGE, spread.back), (AccountRole.COGS, spread.sold)):
            _by_line(expensed, lot_id, role, money_total(amounts.values()))
        for member, kinds in spread.kept.items():
            in_hand.setdefault(member.entity_id, []).append((lot_id, money_total(kinds.values())))
        # The units kept carry the rest; the units sent back carry what they took, so taking the
        # bill back to draft finds it on them.
        for into, got in ((kept, spread.kept), (sent, spread.sent)):
            for member, kinds in got.items():
                held = into.setdefault(member.entity_id, (member, {}))[1]
                for kind, part in kinds.items():
                    held[kind] = held.get(kind, Decimal(0)) + part
        for index, (charged, _) in freight.lines.items():
            on_line = by_kind.setdefault(index, {})
            for kind, amount in charged.items():
                on_line[kind] = money_total((on_line.get(kind, 0.0), amount))
    # A lot still in stock holds what it kept; only a lot gone back holds what it took.
    for member, kinds in [*kept.values(),
                          *((m, {kind: part for kind, part in k.items()
                                 if kind not in kept.get(m.entity_id, (m, {}))[1]}) for m, k in sent.values())]:
        for kind, part in kinds.items():
            await emit_event(
                session, company_id=company_id, entity_id=member.entity_id, entity_type="item",
                event_type="item.landed_cost.allocated",
                data={"source_bill_id": doc_id, "kind": kind, "amount": to_stored_float(part)},
                actor_id=user_id, location_id=None, source="api",
                idempotency_key=f"{doc_id}:landed:{suffix}:{member.entity_id}:{kind}",
                metadata_={"source_doc": doc_id},
            )
    for member, _ in kept.values():
        for lot_id, part in in_hand[member.entity_id]:
            _by_line(by_account, lot_id, (lot_account(member.state), lot_id), part)
    if by_kind:
        await auto_je.create_for_landed_capitalisation(
            session, company_id=company_id, user_id=user_id, doc_id=doc_id, landed_by_line=by_kind,
            kept_by_line=by_account, receive_suffix=suffix, expensed=expensed,
        )


class _FreightSpread(NamedTuple):
    sold: dict[str, Decimal]                       # kind -> what the units that left took
    back: dict[str, Decimal]                       # kind -> what the bill's units sent back took
    kept: dict[Projection, dict[str, Decimal]]     # lot in stock -> kind -> what it holds
    sent: dict[Projection, dict[str, Decimal]]     # lot sent back -> kind -> what it took


class _Holder(NamedTuple):
    row: Projection
    moved_in: bool           # its units came from a lot of the family as a whole (a merge or a kept transform)
    with_receipt: bool       # the receipt lot or a lot split off it since, which a return to the supplier draws on


async def _receipt_family(session: AsyncSession, company_id, lot_id: str, first: int,
                          lots: list[tuple[Projection, str | None, str | None]]) -> dict[str, _Holder]:
    """The lots holding the goods a receipt brought into ``lot_id``, from the bill's lineage
    (``lots``, _bill_lineage): the lot, the lots split off it since the receipt (_split_since),
    and on from those the lots they were merged into and the products a transform made of them
    at their cost, with whatever was split off or merged from those in turn. A customer return
    and a product made at a restated cost are not in it: those units left (the return comes
    back as goods, the restated cost is the user's own)."""
    from celerp.models.ledger import LedgerEntry

    by_id = {row.entity_id: row for row, _, _ in lots}
    if lot_id not in by_id:
        return {}
    since = {r.entity_id for r in (await _split_since(session, company_id, [lot_id], first))[lot_id]}
    kids: dict[str, list[tuple[str, str]]] = {}
    for row, parent, link in lots:
        if parent is not None:
            kids.setdefault(parent, []).append((row.entity_id, link))
        # A lot merged from lots of more than one receipt lot is in the family of each.
        into = str((row.state or {}).get("merged_into") or "")
        if into in by_id and (into, "merged_into") not in kids.get(row.entity_id, []):
            kids.setdefault(row.entity_id, []).append((into, "merged_into"))
    kept = {str(data["child_id"]) for (data,) in (await session.execute(select(LedgerEntry.data).where(
        LedgerEntry.company_id == company_id, LedgerEntry.entity_id.in_(list(by_id)),
        LedgerEntry.event_type == "item.transform"))).all()
        if data.get("child_id") and to_float(data.get("child_cost_total") or 0) == to_float(data.get("parent_cost_total") or 0)}
    out = {lot_id: _Holder(by_id[lot_id], False, True)}
    frontier = [lot_id]
    while frontier:
        parent = frontier.pop(0)
        for lot, link in kids.get(parent, []):
            if lot in out:
                continue
            if link == "split_from" and (parent == lot_id or parent in since) and lot not in since:
                continue  # split off before the receipt: none of its goods
            if link == "transformed_from" and lot not in kept:
                continue
            if link not in ("split_from", "merged_into", "transformed_from"):
                continue
            split = link == "split_from"
            out[lot] = _Holder(by_id[lot], not split, split and out[parent].with_receipt)
            frontier.append(lot)
    return out


async def _freight_since_receipt(session: AsyncSession, company_id, doc_id: str, state: dict, lot_id: str,
                                 freight: _LotFreight, first: int | None, made: dict,
                                 currency: str, family_of: dict[str, _Holder]) -> _FreightSpread:
    """Where a bill's landed cost on the goods it brought into one lot (``freight``) would be
    had the bill been finalized at the receipt: the lots holding its goods (``family_of``,
    _receipt_family) are replayed from the receipt (_family_entries), each lot holding its own
    part as the lots' pools do. The lot then held all of it. A part split off takes the share
    of the units it took; a lot merged into a lot of the family, or made at its cost into a
    product of it, hands it all on. Units that left (sold, written off, used, merged, counted
    away; a removal and its own reversal cancel, _reversal_key) take their lot's share by the
    units it held, to the cent, as a sale takes the lot's average; units the bill sent back
    take what it charged per unit of its own goods (_LotFreight.sent_back), first from the lot
    they left and then from the lot it came into and the parts split off it, as a return
    does; units another document brought in or sent back take none. What the lots in stock
    hold at the end they keep, and what any other lot holds left with the goods."""
    from celerp_inventory.services import carve_cost

    def units_moved_of(e: _FamilyEntry) -> Decimal:
        return _held(e.after) - _held(e.before)

    def heir(e: _FamilyEntry) -> str | None:
        """The lot of the family that takes all ``e.lot`` holds: the merge result it went into,
        or the product a transform made of it at its cost."""
        if e.event_type == "item.source_deactivated":
            into = str(e.data.get("merged_into") or "")
            return into if into in family_of else None
        if e.event_type == "item.status.set" and (e.meta or {}).get("reason") == "consumed_by_transform":
            return next((lot for lot, h in family_of.items()
                         if h.moved_in and str((h.row.state or {}).get("transformed_from") or "") == e.lot), None)
        return None

    def share(lot: str, part: Decimal, held: Decimal) -> dict[str, Decimal]:
        """``part`` of the ``held`` units of ``lot`` take their share of what it holds, carved as
        the lot itself carves (carve_cost)."""
        mine = {k: amount for k, amount in pools.get(lot, {}).items() if amount > 0}
        if not mine or held <= 0:
            return {}
        carve = carve_cost({"quantity": held, "landed_costs": mine}, min(part, held), currency)
        pools[lot].update({k: to_decimal(v) for k, v in carve.rest_landed.items()})
        return {k: to_decimal(v) for k, v in carve.part_landed.items()}

    kinds = list(freight.charged)
    pools: dict[str, dict[str, Decimal]] = {lot_id: {k: to_decimal(freight.charged[k]) for k in kinds}}
    sold = dict.fromkeys(kinds, Decimal(0))
    back = dict.fromkeys(kinds, Decimal(0))
    sent: dict[str, dict[str, Decimal]] = {}
    entries = (await _family_entries(session, company_id, [lot_id], first, [x for x in family_of if x != lot_id])
               if first is not None else [])
    # The bill's own units in each lot sent back, and the line they went back on.
    own_of = {x.get("returned_lot_id") or x["item_id"]: (to_decimal(_own_units(x, made)), x.get("source_line_index"))
              for x in state.get("returned_items") or [] if received_lot_of(x) == lot_id}
    # A removal and its own reversal net, at the first of them.
    netted: dict[tuple[str, str], Decimal] = {}
    for e in entries:
        if e.entry_id > first and e.source not in ("migration", "receive_undo") and (
                key := _reversal_key(e.event_type, e.data, e.meta)) is not None:
            netted[key] = netted.get(key, Decimal(0)) + units_moved_of(e)
    now: dict[str, dict] = {}
    carved = {e.lot: str(e.data.get("parent_id") or "") for e in entries
              if e.event_type == "item.split_from" and e.source == "fulfill_split"}
    seen: set[tuple[str, str]] = set()
    pending: list[tuple[str, Decimal]] = []  # parts split off and not yet off the lot they left
    own_done = Decimal(0)
    line_done: dict[int | None, Decimal] = {}
    for e in entries:
        now[e.lot] = e.after
        if e.entry_id <= first or e.source in ("migration", "receive_undo"):
            continue  # another document's goods leave at its own price
        moved = units_moved_of(e)
        key = _reversal_key(e.event_type, e.data, e.meta)
        if (to := heir(e)) is not None:
            for k, amount in pools.pop(e.lot, {}).items():
                pools.setdefault(to, {})[k] = pools.get(to, {}).get(k, Decimal(0)) + amount
            continue
        if e.before is None and key is None:
            if not (e.lot in family_of and family_of[e.lot].moved_in):
                pending.append((e.lot, moved))
            continue
        if e.event_type == "item.returned_to_supplier":
            if str(e.data.get("source_doc_id") or "") != doc_id:
                continue  # another document's goods leave at its own price, with none of this cost
            units, line = own_of.get(e.lot, (Decimal(0), None))
            if units <= 0:
                continue
            line = line if line in freight.lines else None
            line_before = line_done.get(line, Decimal(0))
            others = [x for x, h in family_of.items() if h.with_receipt and x != e.lot and _held(now.get(x)) > 0]
            # A part carved off a lot to go back carries only what the bill charged for it
            # (_freight_sent_back); the rest stays on the lot it was carved from. A lot that
            # goes back whole gives up all it carries.
            carved_from = carved.get(e.lot)
            for k in kinds:
                own = pools.get(e.lot, {}).get(k, Decimal(0))
                held = {x: pools.get(x, {}).get(k, Decimal(0)) for x in others}
                take = freight.sent_back(k, own + sum(held.values(), Decimal(0)), units, own_done, line,
                                         line_before, currency)
                emptied = _held(e.after) <= 0
                gives = own if emptied and not carved_from else min(take, own)
                if gives:
                    pools[e.lot][k] = own - gives
                rest = [x for x in others if held[x] > 0]
                for x, given in zip(rest, booked_shares([Booked(held[x], 1) for x in rest], take - gives, currency)
                                    if take > gives and rest else []):
                    pools[x][k] = money_total((pools[x][k], to_decimal(given).copy_negate()))
                if emptied and carved_from and own > gives:
                    pools[e.lot][k] = Decimal(0)
                    pools.setdefault(carved_from, {})[k] = pools.get(carved_from, {}).get(k, Decimal(0)) + own - gives
                back[k] = money_total((back[k], max(take, gives)))
                sent.setdefault(e.lot, {})[k] = sent.get(e.lot, {}).get(k, Decimal(0)) + max(take, gives)
            own_done += units
            line_done[line] = line_before + units
            continue
        if key is not None:
            if key in seen:
                continue
            seen.add(key)
            moved = min(Decimal(0), netted.get(key, Decimal(0)))
        if moved >= 0:
            continue  # units come in: what the lot holds is spread over more
        held, left = _held(e.before), -moved
        within = min(sum((units for _, units in pending), Decimal(0)), left)
        if within > 0:
            # Each part is carved off what the lot holds after the parts before it, as the split did.
            parts, pending, carving = pending, [], within
            for part, units in parts:
                units = min(units, carving)
                for k, given in share(e.lot, units, held).items():
                    pools.setdefault(part, {})[k] = pools.get(part, {}).get(k, Decimal(0)) + given
                held -= units
                carving -= units
            left -= within
        if left > 0:
            for k, amount in share(e.lot, left, held).items():
                sold[k] = money_total((sold[k], amount))
    rows = {lot: h.row for lot, h in family_of.items()} or {lot_id: freight.row}
    for lot in {*pools, *sent} - rows.keys():
        rows[lot] = await session.get(Projection, {"company_id": company_id, "entity_id": lot})
    for r in rows.values():
        if r is not None:
            await session.refresh(r)
    kept: dict[Projection, dict[str, Decimal]] = {}
    for lot, held in pools.items():
        r = rows[lot]
        for k, amount in held.items():
            if amount and r is not None and in_stock(r.state) and float(r.state.get("quantity") or 0) > 0:
                kept.setdefault(r, {})[k] = amount
            elif amount:
                sold[k] = money_total((sold[k], amount))  # with no units in stock it left with the goods
    return _FreightSpread(sold, back, kept, {rows[lot]: kinds_ for lot, kinds_ in sent.items() if rows[lot] is not None})




async def _receipt_lot(session: AsyncSession, company_id, item_id: str, received: dict,
                       came_back: dict[str, str]) -> tuple[str | None, bool, bool]:
    """The lot among ``received`` (the lots a document brought goods into) that ``item_id`` is,
    was split off or was made from, through any number of splits and transforms, and whether
    a transform lies on the way; (None, False, False) when it is none of these. Only a lot
    reached by splits alone holds goods the document brought in: a transform made something
    else of them. Goods a customer returned (``came_back``, lot -> the receipt lot they came
    in as, bought_receipt_lots) are that receipt lot's goods again; the third value is whether
    the way back crossed such a return."""
    seen: set[str] = set()
    transformed = returned = False
    while item_id not in received:
        if item_id in seen:
            return None, False, False
        seen.add(item_id)
        if item_id in came_back:
            parent, returned = came_back[item_id], True
        elif parent := (await _transform_parents(session, company_id, [item_id])).get(item_id):
            transformed = True
        else:
            row = await session.get(Projection, {"company_id": company_id, "entity_id": item_id})
            parent = ((row.state or {}) if row is not None and row.entity_type == "item" else {}).get("split_from")
        if not parent:
            return None, False, False
        item_id = str(parent)
    return item_id, transformed, returned


async def _transform_parents(session: AsyncSession, company_id, lots: list[str]) -> dict[str, str]:
    """Lot id -> the lot it was made from, for each of ``lots`` a transform made. Read from the
    transform's own ledger entry, so a product a transform made is one whatever else its
    record carries: before transforms stopped copying it, a product kept the split_from of
    the lot it was made from."""
    from celerp.models.ledger import LedgerEntry

    if not lots:
        return {}
    rows = (await session.execute(
        select(LedgerEntry.entity_id, LedgerEntry.data)
        .where(LedgerEntry.company_id == company_id, LedgerEntry.entity_id.in_(lots),
               LedgerEntry.event_type == "item.transformed_from"))).all()
    return {lot: str(data["parent_id"]) for lot, data in rows if (data or {}).get("parent_id")}


def _landed_held(doc_id: str, lots: Iterable[dict]) -> dict[str, float]:
    """Inventory account -> the landed cost of document ``doc_id`` the given lots hold on it."""
    held: dict[str, float] = {}
    for lot_state in lots:
        for pool, amount in (lot_state.get("landed_costs") or {}).items():
            if pool.partition("::")[0] == doc_id and amount:
                code = lot_account(lot_state)
                held[code] = round_basis(to_decimal(held.get(code)) + to_decimal(amount))
    return held


def _landed_let_go(doc_id: str, freight: dict[str, _LotFreight], lots: list[tuple[Projection, str | None, str | None]],
                   returned: set[str]) -> list[tuple[dict[str, Decimal], Decimal]]:
    """Per lot document ``doc_id`` put landed cost on (``freight``, _bill_freight): the lots its
    goods went to (itself and every lot of ``lots``, _bill_lineage, that came from it), each
    with the landed cost of the document it carries, and the
    landed cost of the document that left with the units sold from them, which is what the
    document charged there less what those lots hold in stock and what went back to the supplier
    (the ``returned`` lots)."""
    came_from = {row.entity_id: parent for row, parent, _link in lots}
    families: dict[str, list[Projection]] = {root: [] for root in freight}
    for row, _parent, _link in lots:
        at, seen = row.entity_id, set()
        while at is not None and at not in freight and at not in seen:
            seen.add(at)
            at = came_from.get(at)
        if at in freight:
            families[at].append(row)
    return [({r.entity_id: money_total(_landed_held(doc_id, [r.state]).values()) for r in rows},
             money_total([*freight[root].charged.values(), *(
        -to_decimal(v) for v in _landed_held(doc_id, (
            r.state for r in rows if in_stock(r.state) or r.entity_id in returned)).values())]))
            for root, rows in families.items()]


async def _bill_lineage(session: AsyncSession, company_id,
                        state: dict) -> list[tuple[Projection, str | None, str | None]]:
    """The lots a document's goods live in now, locked: the lots its receipts made or added to
    and every lot that came from them by a split, a transform, a customer return or a live
    merge, each with the lot it came from and how (account_roles.lineage). lock_projections
    takes the company lock first, which holds back every other writer, so the family read
    again under the row locks is the one that stays until the caller commits."""
    roots = list(dict.fromkeys([*(state.get("received_item_ids") or []),
                                *(x["item_id"] for x in state.get("received_items") or [] if x.get("item_id"))]))
    held: set[str] = set()
    while True:
        family = await lineage(session, company_id, roots)
        ids = {row.entity_id for row, _, _ in family}
        if ids <= held:
            return family
        held |= ids
        await lock_projections(session, company_id, held)


# Why a bill's freight can no longer be taken off a lot of its lineage (_folded_freight), by
# what folded it into the goods cost.
_FOLDS = {
    "docs.revert_folded_merged": "SKU '{sku}' was merged, or made into another product, without its freight following it.",
    "docs.revert_folded_returned": "SKU '{sku}' came back from a customer as goods, its freight included.",
    "docs.revert_folded_production": "SKU '{sku}' gave units to production run {run} while it held the freight.",
    "docs.revert_folded_counted": "SKU '{sku}' went down to zero while it held the freight and came back up.",
}


async def _folded_freight(session: AsyncSession, company_id, doc_id: str,
                          lots: list[tuple[Projection, str | None, str | None]]) -> dict | None:
    """The refusal for taking document ``doc_id``'s landed cost off its lineage (``lots``,
    _bill_lineage) when some of it became part of a goods cost on the way, so no pool holds
    it any more and taking the rest back would credit cost of goods sold for freight still in
    stock; None when every part of it is a pool, or left with units at a lot's average. Read
    from each lot's own events, replayed: a lot merged or transformed while it held a pool of
    the bill whose successor was not made holding that pool (a merge before merges carried
    freight, a product made at a restated cost), goods a customer returned from a lot that
    shipped units holding it, units a production run took from a lot holding it, and a lot
    that went to zero holding it (the pool folded into its unit cost) and came back up."""
    from celerp.models.ledger import LedgerEntry
    from celerp.projections.engine import ProjectionEngine

    prefix = f"{doc_id}::"

    def pools(s: dict) -> set[str]:
        return {k for k, v in (s.get("landed_costs") or {}).items() if k.startswith(prefix) and v}

    by_id = {row.entity_id: row for row, _, _ in lots}
    entries = (await session.execute(
        select(LedgerEntry.id, LedgerEntry.entity_id, LedgerEntry.event_type, LedgerEntry.data, LedgerEntry.metadata_)
        .where(LedgerEntry.company_id == company_id, LedgerEntry.entity_id.in_(list(by_id)))
        .order_by(LedgerEntry.id))).all()
    states: dict[str, dict] = {}
    born: dict[str, tuple[int, dict]] = {}
    history: dict[str, list[tuple[int, str, dict, dict, dict]]] = {}
    for entry_id, lot, event_type, data, meta in entries:
        before = states.get(lot) or {}
        states[lot] = ProjectionEngine._apply(dict(before), event_type, data or {})
        if event_type == "item.created":
            born.setdefault(lot, (entry_id, data or {}))
        history.setdefault(lot, []).append((entry_id, event_type, meta or {}, before, states[lot]))
    found: list[tuple[str, Projection, list[str]]] = []
    for row, parent, link in lots:
        lot, state = row.entity_id, row.state or {}
        steps = history.get(lot, [])
        if state.get("status") == "merged" and state.get("merged_into"):
            successor = str(state["merged_into"])
            exit_ = next((s for s in reversed(steps) if s[1] == "item.source_deactivated"), None)
        else:
            successor = next((r.entity_id for r, p, how in lots if p == lot and how == "transformed_from"), None)
            exit_ = next((s for s in reversed(steps) if s[1] == "item.status.set"
                          and s[2].get("reason") == "consumed_by_transform"), None)
        used = list(dict.fromkeys(str(s[2]["manufacturing_order_id"]) for s in steps if s[1] == "item.consumed"
                                  and s[2].get("manufacturing_order_id") and pools(s[3])))
        if exit_ is not None and successor in born and pools(exit_[3]) - set(born[successor][1].get("landed_costs") or {}):
            found.append(("docs.revert_folded_merged", row, []))
        elif link == "returned_from" and lot in born and any(
                s[1] == "item.fulfilled" and s[0] < born[lot][0] and pools(s[3]) for s in history.get(parent, [])):
            found.append(("docs.revert_folded_returned", row, []))
        elif used:
            found.append(("docs.revert_folded_production", row, used))
        elif any(pools(s[3]) and not pools(s[4]) and float(s[4].get("quantity") or 0) <= 0
                 and s[4].get("cost_price") is not None and s[4].get("cost_base") is None
                 and any(float(t[4].get("quantity") or 0) > 0 for t in steps[i + 1:])
                 for i, s in enumerate(steps)):
            found.append(("docs.revert_folded_counted", row, []))
    if not found:
        return None
    refs = {r.entity_id: str((r.state or {}).get("ref_id") or r.entity_id) for r in (await session.execute(
        select(Projection).where(Projection.company_id == company_id, Projection.entity_id.in_(
            sorted({run for _, _, used in found for run in used}))))).scalars()}
    folds = []
    for why, row, used in found:
        params: dict = {"sku": str((row.state or {}).get("sku") or row.entity_id), "id": row.entity_id}
        if used:
            params["run"] = ", ".join(refs.get(run, run) for run in used)
        folds.append(refusal(why, _FOLDS[why].format(**params), **params))
    return refusal(
        "docs.revert_lineage_folded",
        "This bill cannot go back to its order: part of its freight has become part of the goods cost of stock, "
        "so it can no longer be taken off. " + " ".join(f["message"] for f in folds) + " Undo the merge or the "
        "transform on that item's page while it is still the item's last change, then try again. Otherwise "
        "record a supplier credit note for what is no longer owed: the freight already in the stock's cost "
        "stays there.",
        lots=folds, runs=[{"id": run, "ref": refs.get(run, run)} for _, _, used in found for run in used])


async def _drop_landed(session: AsyncSession, company_id, user_id, doc_id: str, lots: list[Projection],
                       key: str) -> None:
    """Take the landed cost of document ``doc_id`` off ``lots``: a document gone back to draft
    charges none, so no lot, a part sent back to the supplier included, keeps a pool of it.
    The entries that move its value are the caller's."""
    for r in lots:
        for pool, amount in (r.state.get("landed_costs") or {}).items():
            source, _, kind = pool.partition("::")
            if source == doc_id and amount:
                await emit_event(
                    session, company_id=company_id, entity_id=r.entity_id, entity_type="item",
                    event_type="item.landed_cost.allocated",
                    data={"source_bill_id": doc_id, "kind": kind, "amount": 0.0},
                    actor_id=user_id, location_id=None, source="api",
                    idempotency_key=f"{doc_id}:landed-drop:{key}:{r.entity_id}:{kind}",
                    metadata_={"source_doc": doc_id},
                )






def _lot_additions(doc: dict) -> dict[str, tuple[float, float]]:
    """Lot id -> (stock quantity, cost) the document's receipts added to lots already on hand
    and that is still there: what came in, less what went back (line_additions, all lines)."""
    return {lot: (to_float(sum_quantities(qty for qty, _ in by_line.values())), round_basis(money_total(c for _, c in by_line.values()), refuse=False))
            for lot, by_line in line_additions(doc).items()}


def _line_quantities_received(doc: dict) -> dict[int, Decimal]:
    """Line index -> purchase units received on the line so far, summed exactly (sum_quantities)."""
    lines = doc.get("line_items") or []
    received: dict[int, list] = {}
    for x in doc.get("received_items") or []:
        line_index = received_line_index(lines, x)
        if line_index is not None:
            received.setdefault(line_index, []).append(x.get("quantity_received"))
    return {index: sum_quantities(quantities) for index, quantities in received.items()}


async def _historical_doc(session: AsyncSession, company_id, entity_id: str, *, doc_type: str,
                          event_types: tuple[str, ...], idempotency_key: str):
    """(locked doc row, earlier entry) for a historical receipt or delivery: the earlier entry
    when ``idempotency_key`` was already used for it, else None once the doc is checked to be
    an issued ``doc_type``."""
    row = await _get_doc(session, company_id, entity_id, for_update=True)
    replay = await find_event_by_idempotency(session, company_id, idempotency_key)
    if replay is not None:
        if replay.event_type not in event_types or replay.entity_id != entity_id:
            raise HTTPException(status_code=409, detail=t("documents.err_already_submitted"))
        replay.was_deduped = True
        return row, replay
    if row.state.get("doc_type") != doc_type or row.state.get("status") in ("draft", "void"):
        raise HTTPException(status_code=409, detail=t("documents.err_only_issued_doc_type_can_record", doc_type=doc_type))
    return row, None


def _historical_line(doc: dict, moved: dict, already: Decimal) -> dict:
    """The doc line a historical movement names, checked to hold its item and to have room
    for its quantity beside the ``already`` moved on it."""
    lines = doc.get("line_items") or []
    index = moved["line"]
    line = lines[index] if 0 <= index < len(lines) else None
    if line is None or line.get("item_id") != moved["item_id"]:
        raise HTTPException(status_code=422, detail=t("documents.err_line_value_does_not_hold_item", value=index + 1, item_id=moved['item_id']))
    still_open = to_decimal(line.get("quantity") or 0) - already
    if to_decimal(moved["quantity"]) > still_open:
        raise HTTPException(status_code=422, detail=t("documents.err_line_value_at_most_still_open", value=index + 1, still_open=plain_number(still_open)))
    return line


async def record_historical_receipt(session: AsyncSession, company_id, entity_id: str, *, lines: list[dict],
                                    received_on: str, actor_id, source: str, idempotency_key: str):
    """Record goods an issued bill received before its books came to Celerp, as receiving
    onto a lot already on hand records them: each of ``lines`` ({line, item_id, quantity,
    cost}) names the bill line, the lot, and the stock quantity and cost it added to that
    lot. The stock itself is carried separately, so this moves no stock and posts no
    journal entry. Returns the doc.received entry, or the earlier one when
    ``idempotency_key`` was already used for this receipt."""
    row, replay = await _historical_doc(session, company_id, entity_id, doc_type="bill",
                                        event_types=("doc.received",), idempotency_key=idempotency_key)
    if replay is not None:
        return replay
    held = _line_quantities_received(row.state)
    received_items = []
    for moved in lines:
        line = _historical_line(row.state, moved, held.get(moved["line"], Decimal(0)))
        quantity = float(moved["quantity"])
        held[moved["line"]] = sum_quantities((held.get(moved["line"], Decimal(0)), quantity))
        received_items.append({
            "po_line_index": moved["line"], "item_id": moved["item_id"], "quantity_received": quantity,
            "receive_as": "stock", **{k: line[k] for k in ("sku", "name") if line.get(k)},
            "lot_quantity_added": quantity, "lot_cost_added": to_float(moved["cost"]),
        })
    return await emit_event(
        session, company_id=company_id, entity_id=entity_id, entity_type="doc", event_type="doc.received",
        data={"received_items": received_items, "location_id": "",
              "received_by": str(actor_id), "created_item_ids": [], "ts": received_on},
        actor_id=actor_id, location_id=None, source=source, idempotency_key=idempotency_key,
    )


async def record_historical_delivery(session: AsyncSession, company_id, entity_id: str, *, lines: list[dict],
                                     actor_id, source: str, idempotency_key: str):
    """Record goods an issued invoice delivered before its books came to Celerp, as fulfilling
    it records them: each of ``lines`` ({line, item_id, quantity, cost, lot_id, date}) becomes
    a sold lot ``lot_id`` of that quantity and cost, taken from the line's item and fulfilled
    on the invoice at that line on ``date``. A line delivered more than once has one lot per
    delivery: the line names the first, and the others belong to it as the lots a fulfilment
    draws beside the line's own do. The stock that left is carried separately, so the item's
    own quantity is not changed and no journal entry posts. Returns the doc.fulfilled or
    doc.partially_fulfilled entry, or the earlier one when ``idempotency_key`` was already
    used for these deliveries. Each lot is stock of the product its line's item records
    (``historical_lots``)."""
    from celerp.services import auto_je
    from celerp_docs.historical_lots import link_historical_lots
    from celerp_inventory.services import allocate_internal_codes, goods_cost_known, lot_fields, resolve_item_amounts

    row, replay = await _historical_doc(session, company_id, entity_id, doc_type="invoice",
                                        event_types=("doc.fulfilled", "doc.partially_fulfilled"),
                                        idempotency_key=idempotency_key)
    if replay is not None:
        return replay
    state = row.state
    new_lines = [dict(li) for li in state.get("line_items") or []]
    barcodes = await allocate_internal_codes(session, company_id, len(lines))
    unit_map = await _get_unit_map(session, company_id)
    doc_number = state.get("doc_number") or state.get("ref_id") or ""
    delivered: dict[int, Decimal] = {}
    for moved, barcode in zip(lines, barcodes):
        index = moved["line"]
        line = _historical_line(state, moved, delivered.get(index, Decimal(0)))
        item = await session.get(Projection, {"company_id": company_id, "entity_id": moved["item_id"]})
        if item is None:
            raise HTTPException(status_code=422, detail=t("documents.err_item_item_id_does_not_exist", item_id=moved['item_id']))
        quantity, lot_id = float(moved["quantity"]), moved["lot_id"]
        await emit_event(
            session, company_id=company_id, entity_id=lot_id, entity_type="item", event_type="item.created",
            data={**lot_fields(item.state), "sku": item.state.get("sku", ""), "name": item.state.get("name", ""),
                  # Sold by weight, the lot weighs its quantity, in the unit it is sold by.
                  **resolve_item_amounts({}, {"sell_by": item.state.get("sell_by"), "quantity": quantity}, unit_map),
                  "status": "available", "barcode": barcode,
                  "allow_splitting": splitting_allowed(item.state), "cost_total": to_stored_float(moved["cost"], what="field.cost_total"),
                  # Goods leave as costed as they were held: unknown when the lot's was.
                  **({GOODS_COST_UNKNOWN: True} if not goods_cost_known(item.state) else {})},
            actor_id=actor_id, location_id=None, source=source,
            idempotency_key=f"{idempotency_key}:lot:{lot_id}", metadata_={"parent_id": moved["item_id"]},
        )
        await emit_event(
            session, company_id=company_id, entity_id=lot_id, entity_type="item", event_type="item.fulfilled",
            data={"source_doc_id": entity_id, "doc_number": doc_number, "quantity_fulfilled": quantity,
                  "fulfilled_by": str(actor_id), "doc_type": "invoice", "ts": moved["date"]},
            actor_id=actor_id, location_id=None, source=source,
            idempotency_key=f"{idempotency_key}:fulfilled:{lot_id}",
            metadata_={"doc_id": entity_id, "line_index": index,
                       "source_line_id": (state.get("line_items") or [])[index].get("line_id")},
        )
        if index not in delivered:
            new_lines[index] = {**line, "entity_id": lot_id, "item_id": lot_id}
        delivered[index] = sum_quantities((delivered.get(index), quantity))
    full = {i for i, quantity in delivered.items() if quantity == to_decimal(new_lines[i].get("quantity") or 0)}
    await emit_event(
        session, company_id=company_id, entity_id=entity_id, entity_type="doc", event_type="doc.updated",
        data={"fields_changed": {"line_items": {"old": state.get("line_items"), "new": new_lines}}},
        actor_id=actor_id, location_id=None, source=source, idempotency_key=f"{idempotency_key}:lines",
    )
    await link_historical_lots(session, company_id, [moved["lot_id"] for moved in lines])
    stock_lines = [i for i, li in enumerate(new_lines) if li.get("entity_id") or li.get("item_id")]
    data = {"fulfilled_items": _line_item_brief(new_lines, [new_lines[i]["entity_id"] for i in sorted(delivered)]),
            "fulfilled_by": str(actor_id), "fulfilled_at": max(m["date"] for m in lines),
            "strategy": "per_line", "ts": max(m["date"] for m in lines)}
    if all(i in full for i in stock_lines):
        event_type, data = "doc.fulfilled", {**data, "total_cogs": stored_parts(money_total(
            (m["cost"] for m in lines), await auto_je.company_currency(session, company_id)))}
    else:
        event_type = "doc.partially_fulfilled"
        data["unfulfilled_items"] = _line_item_brief(
            new_lines, [new_lines[i].get("entity_id") or new_lines[i].get("item_id") for i in stock_lines if i not in full])
    return await emit_event(
        session, company_id=company_id, entity_id=entity_id, entity_type="doc", event_type=event_type,
        data=data, actor_id=actor_id, location_id=None, source=source, idempotency_key=idempotency_key,
    )


def _stock_receipt(x: dict) -> bool:
    return (x.get("receive_as") or "stock") == "stock"


async def _recorded_receipts(session: AsyncSession, company_id, doc_id: str,
                             held: int) -> list[tuple[list[dict], list[str]]]:
    """The receipts recorded by the document's own receive events, oldest first: (entries,
    parcels made) per receipt, for the last ``held`` receipt entries the document holds."""
    from celerp.models.ledger import LedgerEntry

    rows = (await session.execute(select(LedgerEntry.data).where(
        LedgerEntry.company_id == company_id, LedgerEntry.entity_id == doc_id,
        LedgerEntry.event_type == "doc.received").order_by(LedgerEntry.id.desc()))).scalars().all()
    receipts: list[tuple[list[dict], list[str]]] = []
    count = 0
    for data in rows:
        if count >= held:
            break
        entries = list((data or {}).get("received_items") or [])
        receipts.insert(0, (entries, list((data or {}).get("created_item_ids") or [])))
        count += len(entries)
    return receipts


def _imported_part(received: list[dict], made: list[str],
                   recorded: list[tuple[list[dict], list[str]]]) -> tuple[list[dict], list[str]]:
    """The receipt entries and parcels the document already held when it was imported: what
    it holds ahead of what its receive events recorded."""
    count = sum(len(entries) for entries, _ in recorded)
    made_count = sum(len(created) for _, created in recorded)
    return received[:max(0, len(received) - count)], made[:max(0, len(made) - made_count)]


async def _receipt_events(session: AsyncSession, company_id, doc_id: str, received: list[dict],
                          made: list[str]) -> list[tuple[list[dict], list[str]]] | None:
    """The document's receipts as their events recorded them, oldest first: (entries, parcels
    made) per receipt, for the receipts the document still holds. Receipts the document
    already held when it was imported have no event of their own and count as one receipt,
    read from the document. None when the receipts do not add up to what the document holds."""
    receipts = await _recorded_receipts(session, company_id, doc_id, len(received))
    imported, imported_made = _imported_part(received, made, receipts)
    if imported:
        receipts.insert(0, (imported, imported_made))
    if ([x for entries, _ in receipts for x in entries] != received
            or [i for _, created in receipts for i in created] != made):
        return None
    return receipts


async def _receipt_lots(session: AsyncSession, company_id, doc_id: str,
                        doc: dict) -> list[tuple[str, bool] | None] | None:
    """Per receipt entry on the document, in order, the lot its stock went into and whether
    the receipt made that lot (True) or added to a lot already on hand (False); None for an
    entry received as an expense or an asset. None in place of the list when a receipt cannot
    be paired with its lot.

    Where goods went is a fact of the receipt, never of what the document is now: a purchase
    order becomes a bill in place, and its receipts stay as they were. An entry recording what
    it added to a lot added to that lot; every other stock entry made the next parcel its
    receipt records, except on a purchase order receipt from before lots recorded what they
    added, where an entry naming an item added to that item. Such a receipt made fewer
    parcels than it has stock entries, which its own event shows."""
    received = list(doc.get("received_items") or [])
    made = list(doc.get("received_item_ids") or [])
    unnamed = [x for x in received if _stock_receipt(x) and "lot_quantity_added" not in x]
    if len(unnamed) == len(made):
        receipts: list[tuple[list[dict], list[str]]] | None = [(received, made)]
    else:
        receipts = await _receipt_events(session, company_id, doc_id, received, made)
        if receipts is None:
            return None
    out: list[tuple[str, bool] | None] = []
    for entries, created in receipts:
        rest = [x for x in entries if _stock_receipt(x) and "lot_quantity_added" not in x]
        added_in_place = len(rest) != len(created)
        if added_in_place and sum(1 for x in rest if not x.get("item_id")) != len(created):
            return None
        parcels = iter(created)
        for x in entries:
            if not _stock_receipt(x):
                out.append(None)
            elif "lot_quantity_added" in x or (added_in_place and x.get("item_id")):
                if not x.get("item_id"):
                    return None
                out.append((x["item_id"], False))
            elif (lot := next(parcels, None)) is not None:
                out.append((lot, True))
            else:
                return None
    return out


async def _parcels_made(session: AsyncSession, company_id, doc: dict) -> dict[str, tuple[float, float | None]]:
    """Lot id -> (stock units, cost in the books' currency or None when no line priced them) of
    each lot the document's receipts created, as received: what the document charged for them.
    A bill bought from a consignment charged for what it took over (bought_parcels)."""
    if doc.get("source_consignment_id"):
        return await bought_parcels(session, company_id, doc)
    made: dict[str, tuple[float, float | None]] = {}
    for entry in await _lots_created(session, company_id, doc.get("received_item_ids") or []):
        data = entry.data or {}
        qty, cost = made.get(entry.entity_id, (0.0, 0.0))
        made[entry.entity_id] = (to_float(sum_quantities((qty, data.get("quantity")))),
                                 None if cost is None or data.get("cost_total") is None
                                 else round_basis(to_decimal(cost) + to_decimal(data["cost_total"])))
    return made


async def _lots_created(session: AsyncSession, company_id, lot_ids: list[str]) -> list:
    """The item.created ledger entries of ``lot_ids``: each lot as the receipt that made it
    recorded it."""
    from celerp.models.ledger import LedgerEntry

    if not lot_ids:
        return []
    return list((await session.execute(select(LedgerEntry).where(
        LedgerEntry.company_id == company_id, LedgerEntry.entity_id.in_(lot_ids),
        LedgerEntry.event_type == "item.created"))).scalars())


async def _returnable_quantities(session: AsyncSession, company_id, doc_id: str, doc: dict) -> dict[str, float]:
    """Item id -> stock units the document's receipts brought in and it has not sent back.

    Goods the document already held when it was imported go back only as far as the import
    recorded what they added to their lot (lot_quantity_added): goods no line priced were left
    unmarked, and what they cost is not known, so no return takes them off at a made-up cost."""
    got: dict[str, Decimal] = {}
    legacy: dict[str, Decimal] = {}  # purchase order receipts made before lots recorded what they added
    received = doc.get("received_items") or []
    lots = await _receipt_lots(session, company_id, doc_id, doc) or [None] * len(received)
    unrecorded: int | None = None  # entries held from the import, ahead of every receive event
    # Units are added and taken off exactly (sum_quantities): 0.3 received less 0.1 sent back
    # leaves 0.2, never the float 0.19999999999999998.
    for index, (x, into) in enumerate(zip(received, lots)):
        if "lot_quantity_added" in x:
            got[x["item_id"]] = sum_quantities((got.get(x["item_id"]), x["lot_quantity_added"]))
        elif into is not None and not into[1]:
            if unrecorded is None:
                recorded = await _recorded_receipts(session, company_id, doc_id, len(received))
                unrecorded = len(_imported_part(received, [], recorded)[0])
            if index >= unrecorded:
                legacy[into[0]] = sum_quantities((legacy.get(into[0]), x.get("quantity_received")))
    if legacy:
        rows = (await session.execute(select(Projection).where(
            Projection.company_id == company_id, Projection.entity_id.in_(list(legacy))))).scalars().all()
        conversion = {r.entity_id: to_decimal(r.state.get("purchase_conversion_factor") or 1) for r in rows}
        for item_id, qty in legacy.items():
            got[item_id] = sum_quantities((got.get(item_id), qty * conversion.get(item_id, 1)))
    for item_id, (qty, _cost) in (await _parcels_made(session, company_id, doc)).items():
        got[item_id] = sum_quantities((got.get(item_id), qty))
    for x in doc.get("returned_items") or []:
        if (lot := received_lot_of(x)) in got:
            got[lot] -= to_decimal(x.get("quantity_returned"))
    return {lot: to_float(qty) for lot, qty in got.items()}


def _holds_goods(received: list[dict], left: dict[str, float]) -> bool:
    """Whether a document still holds goods its receipts brought in (``received``, with
    ``left`` from _returnable_quantities): any received as something other than stock, which
    does not go back by return, or stock units not sent back yet."""
    return any(not _stock_receipt(x) for x in received) or any(q > 1e-9 for q in left.values())


async def _received_goods(session: AsyncSession, company_id, doc_id: str, doc: dict) -> bool:
    """Whether the document holds received goods: a receipt of its own stands in its events
    (ledger_sources.standing_receipts), or it was imported holding them. Read from the events,
    so a stored document that lost its receipt fields is still refused a void or revert."""
    from celerp.services.ledger_sources import standing_receipts

    return bool(doc.get("received_items")) or bool(
        await standing_receipts(session, company_id, doc_id, "doc.received", "doc.receive_undone"))


async def _imported_receipt_held(session: AsyncSession, company_id, doc_id: str) -> bool:
    """Whether the document was imported holding goods already received, with the opening
    balances carrying them (auto_je.imported_document): opening stock, not something a receipt
    here brought in, so no undo of a receipt, void or revert takes it back."""
    from celerp.services import auto_je

    imported = await auto_je.imported_document(session, company_id, doc_id)
    return imported is not None and bool(imported.snapshot.get("received_items"))


async def _sent_all_back(session: AsyncSession, company_id, doc_id: str, doc: dict) -> bool:
    """Whether a document that received goods sent every one of them back to the supplier, so
    it holds none: it then voids or reverts like one that never received any."""
    received = doc.get("received_items") or []
    return bool(received) and not _holds_goods(
        received, await _returnable_quantities(session, company_id, doc_id, doc))


async def _order_receipts_only(session: AsyncSession, company_id, doc_id: str) -> bool | None:
    """For a bill made from a purchase order, whether every receipt it holds was made on the
    order: no goods were received since the order last became a bill. A receipt on the bill
    booked its goods against the bill, so it stands or falls with the bill. None for a bill
    that never was an order."""
    from celerp.models.ledger import LedgerEntry

    events = (await session.execute(select(LedgerEntry.event_type).where(
        LedgerEntry.company_id == company_id, LedgerEntry.entity_id == doc_id,
        LedgerEntry.event_type.in_(("doc.converted_to_bill", "doc.received"))).order_by(LedgerEntry.id))).scalars().all()
    if "doc.converted_to_bill" not in events:
        return None
    return "doc.received" not in events[len(events) - events[::-1].index("doc.converted_to_bill"):]


@dataclass(frozen=True)
class _BillCharges:
    """What a finalized bill charged for its stock lines (auto_je.bill_line_charges), in its
    own currency, with the lines each lot's goods came in on."""

    lines: dict[int, tuple[Decimal, Decimal, Decimal]]  # stock line -> (amount, discount, tax)
    lot_line: dict[str, int]  # lot -> the one stock line its goods came in on
    booked: dict[int, Decimal]  # stock line -> what the bill's entry debits for it, in the books' currency
    rate: Decimal  # the bill's exchange rate to the books' currency
    pending: dict[int, Decimal]  # stock line -> the part of its tax on cash-basis codes (bill_line_charges)

    def tax_line(self, lot: str, line: int | None = None) -> int | None:
        """The stock line whose tax goods from ``lot`` carry: the line named, else the lot's
        line; None for all stock lines together, for a lot more than one line fed."""
        line = line if line is not None else self.lot_line.get(lot)
        return line if line in self.lines else None

    def tax_share(self, line: int | None, before, billed, currency: str, pending: bool = False) -> Decimal:
        """The tax the bill charged on goods of ``line`` (tax_line) it charged ``billed`` for,
        after goods of that line it charged ``before`` for came back, all in the books' currency
        (``currency``): its share of the line's tax, converted, per what the bill's entry booked
        for the line (received_share), so the returns of a line in parts take exactly the tax of
        the whole. Goods charged beyond what the line booked carry none of its tax. With
        ``pending``, the same share of the line's cash-basis tax alone."""
        picked = [line] if line is not None else list(self.lines)
        net = money_total(self.booked.get(i, Decimal(0)) for i in picked)
        if net <= 0:
            return Decimal(0)
        tax = to_base(money_total(self.pending[i] if pending else self.lines[i][2] for i in picked), self.rate, currency)
        return received_share(tax, min(before, net), min(money_total((before, billed)), net), net, currency)

    def settles(self, state: dict, rate, currency: str) -> tuple[Decimal, dict] | None:
        """Once every stock line came in whole and all of it went back: what the bill owes
        for its goods (what it charged less the tax withheld on that), in its own currency, and
        what its returns together take off the books (auto_je.ReturnCharges.settles). None
        while any of its goods are still to come or here."""
        from celerp.services import auto_je

        received = _line_quantities_received(state)
        lines = state.get("line_items") or []
        if any(received.get(i, Decimal(0)) < to_decimal(lines[i].get("quantity") or 0) for i in self.lines):
            return None
        goods = money_total(a - d + t for a, d, t in self.lines.values())
        owed = auto_je.BillOwed.of(state, rate, currency)
        kept = owed.kept(goods)
        left = to_decimal(to_base(owed.withheld - kept, rate, currency))
        return goods - kept, {
            "payable": owed.base - (to_decimal(to_base(owed.total - goods, rate, currency)) - left),
            "withheld": owed.withheld_base - left,
            "tax": to_base(money_total(t for _, _, t in self.lines.values()), rate, currency),
            "pending": to_base(money_total(self.pending.values()), rate, currency)}


async def _bill_charge_rates(session: AsyncSession, company_id, doc_id: str, state: dict) -> _BillCharges | None:
    """What a finalized bill charged for its goods (_BillCharges); None for any other document,
    whose returns take off what was charged for the goods and nothing more."""
    from celerp.services import auto_je

    if state.get("doc_type") != "bill" or not state.get("finalized"):
        return None
    lines = state.get("line_items") or []
    stock = {i: charge for i, (li, charge) in enumerate(zip(lines, auto_je.bill_line_charges(state)))
             if auto_je.bill_line_kind(li) == "stock" and await auto_je.landed_role_for_line(session, company_id, li) is None}
    lots = await _receipt_lots(session, company_id, doc_id, state)
    by = _receipt_lots_by_line(state, lots) if lots is not None else None
    lot_line = {lot: i for i, held in by[0].items() for lot in held if lot not in by[1]} if by else {}
    if state.get("source_consignment_id"):
        # Goods a customer returned came in on the line of the receipt lot they were sold from.
        lot_line.update({lot: lot_line[receipt] for lot, receipt in
                         (await bought_receipt_lots(session, company_id, state)).items() if receipt in lot_line})
    base_currency = await auto_je.company_currency(session, company_id)
    booked = auto_je.bill_line_base(state, base_currency)
    pending = auto_je.bill_line_charges(state, auto_je.cash_basis_charged)
    return _BillCharges(lines=stock, lot_line=lot_line, booked={i: booked.get(i, Decimal(0)) for i in stock},
                        rate=to_decimal(require_doc_rate(state, base_currency)), pending={i: pending[i][2] for i in stock})


def _receipt_lots_by_line(state: dict, lots: list[tuple[str, bool] | None]
                          ) -> tuple[dict[int, list[str]], set[str]] | None:
    """The lots each document line's stock receipts went into (``lots``, per receipt entry),
    in receipt order, and the lots more than one line fed. None when a receipt cannot be
    paired with its line, as then no line's goods can be told apart."""
    lines = state.get("line_items") or []
    by_line: dict[int, list[str]] = {}
    fed_by: dict[str, set[int]] = {}
    for x, into in zip(state.get("received_items") or [], lots):
        if into is None:
            continue
        lot = into[0]
        index = received_line_index(lines, x)
        if index is None:
            return None
        if lot not in by_line.setdefault(index, []):
            by_line[index].append(lot)
        fed_by.setdefault(lot, set()).add(index)
    return by_line, {lot for lot, fed in fed_by.items() if len(fed) > 1}


def _free_on_hand(state: dict | None) -> float:
    """Stock units of a lot on our shelf and held for nothing: none unless the lot is available."""
    from celerp_inventory.projections import is_item_available

    if state is None or not is_item_available(state):
        return 0.0
    return max(0.0, float(state.get("quantity") or 0) - float(state.get("reserved_quantity") or 0))


# What can hold goods a document brought in so they cannot go back to the supplier yet.
_RETURN_HOLDS = ("reserved", "sold", "memo_out")


def _held_back(state: dict | None, kept: float, free: float) -> dict[str, float]:
    """Why ``kept - free`` of the stock units a document brought into a lot and has not sent
    back cannot go back now: reason -> units. Reserved, sold or out on memo; whatever is no
    longer in the lot at all is ``not_in_stock``."""
    from celerp_inventory.projections import is_item_available

    held = kept - free
    if held <= 1e-9:
        return {}
    if state is None:
        return {"not_in_stock": held}
    if not is_item_available(state):
        status = str(state.get("status") or "").lower()
        return {status if status in _RETURN_HOLDS else "not_in_stock": held}
    gone = min(held, max(0.0, kept - float(state.get("quantity") or 0)))
    return {k: v for k, v in (("reserved", held - gone), ("not_in_stock", gone)) if v > 1e-9}


class _LineReturnLots(NamedTuple):
    by_line: dict[int, list[tuple[str, float]]]  # line -> [(lot, units it can send back now)]
    shared: set[str]                               # lots more than one line fed whose lines'
                                                   # goods cannot be told apart in them
    kept: dict[str, float]                         # lot -> units brought in, not sent back
    held: dict[int, dict[str, float]]              # line -> reason -> units it cannot send back now
    split_lots: dict[int, list[str]]               # line -> lots its goods were split off into
    whole_only: dict[str, float]                   # lot that may not be split -> its quantity
    states: dict[str, dict]                        # lot -> its state as read
    line_parts: dict[tuple[str, int], tuple[float, float]]  # (lot more than one line fed, line) ->
                                                   # (stock units the line brought into it, still there)


async def _split_descendants(session: AsyncSession, company_id, roots: list[str],
                             skip: set[str]) -> dict[str, list[Projection]]:
    """Root lot -> the rows of the lots split off it, and off those in turn, nearest first.
    Lots in ``skip`` and whatever was split off them are left out, as are products a transform
    made (_transform_parents), which are not parts of the lot."""
    out: dict[str, list[Projection]] = {root: [] for root in roots}
    root_of = {root: root for root in roots}
    frontier = list(roots)
    while frontier:
        rows = (await session.execute(select(Projection).where(
            Projection.company_id == company_id,
            Projection.state["split_from"].as_string().in_(frontier)))).scalars().all()
        made = await _transform_parents(session, company_id, [r.entity_id for r in rows])
        frontier = []
        for r in sorted(rows, key=lambda r: r.entity_id):
            if r.entity_id in skip or r.entity_id in root_of or r.entity_id in made:
                continue
            root_of[r.entity_id] = root_of[str(r.state.get("split_from"))]
            out[root_of[r.entity_id]].append(r)
            frontier.append(r.entity_id)
    return out


async def _split_since(session: AsyncSession, company_id, roots: list[str],
                       since: int) -> dict[str, list[Projection]]:
    """Root lot -> the rows of the lots split off it after ledger entry ``since``, and off
    those in turn, nearest first: the lots that can hold goods a receipt at ``since`` brought
    into the root. A lot split off before it never held any of them, nor did what was split
    off that lot."""
    from celerp.models.ledger import LedgerEntry

    family = await _split_descendants(session, company_id, roots, set())
    ids = [r.entity_id for rows in family.values() for r in rows]
    born = dict((await session.execute(
        select(LedgerEntry.entity_id, _func.min(LedgerEntry.id))
        .where(LedgerEntry.company_id == company_id, LedgerEntry.entity_id.in_(ids))
        .group_by(LedgerEntry.entity_id))).all()) if ids else {}
    out: dict[str, list[Projection]] = {}
    for root, rows in family.items():
        lineage = {root}
        out[root] = []
        for r in rows:
            if str(r.state.get("split_from")) in lineage and born.get(r.entity_id, 0) > since:
                lineage.add(r.entity_id)
                out[root].append(r)
    return out


def _split_off_holds(gone: float, children: list[dict]) -> tuple[dict[str, float], list[str]]:
    """Where ``gone`` units no longer in a lot went among the lots split off it: reason -> units,
    and the lots that hold them free on the shelf. Free goods in a split-off lot read
    ``split_off``; goods held there read as what holds them; the rest stays ``not_in_stock``."""
    from celerp_inventory.projections import is_item_available

    held: dict[str, float] = {}
    lots: list[str] = []
    for child in children:
        if gone <= 1e-9:
            break
        qty = float(child.get("quantity") or 0)
        if is_item_available(child):
            free = _free_on_hand(child)
            parts = (("split_off", free), ("reserved", qty - free))
        else:
            status = str(child.get("status") or "").lower()
            parts = ((status, qty),) if status in _RETURN_HOLDS else ()
        for reason, units in parts:
            take = min(gone, max(0.0, units))
            if take <= 1e-9:
                continue
            held[reason] = held.get(reason, 0.0) + take
            gone -= take
            label = str(child.get("barcode") or child.get("sku") or child.get("entity_id") or "")
            if reason == "split_off" and label and label not in lots:
                lots.append(label)
    if gone > 1e-9:
        held["not_in_stock"] = gone
    return held, lots


async def _line_return_lots(session: AsyncSession, company_id, doc_id: str, doc: dict, *, lock: bool
                            ) -> _LineReturnLots | None:
    """Per line, the lots its stock receipts went into with the stock units of each it can send
    back now, in receipt order, and why the rest of what it brought in cannot go back; None when
    the receipts cannot be traced to their lines. A line sends back what it brought in and has
    not sent back, while it is on hand and free. Goods no longer in a lot this document made are
    looked for in the lots split off it, so the reason says where they are; those goods are
    not offered for return here."""
    lots = await _receipt_lots(session, company_id, doc_id, doc)
    traced = _receipt_lots_by_line(doc, lots) if lots is not None else None
    if traced is None:
        return None
    lots_by_line, fed = traced
    # A lot more than one line fed keeps each line's goods apart when every receipt into it
    # says what it added (line_additions); otherwise its lines cannot be told apart.
    shared = {into[0] for x, into in zip(doc.get("received_items") or [], lots)
              if into is not None and into[0] in fed and "lot_quantity_added" not in x}
    line_added = line_additions(doc)
    line_parts: dict[tuple[str, int], tuple[float, float]] = {}
    for x, into in zip(doc.get("received_items") or [], lots):
        if into is not None and into[0] in fed and into[0] not in shared:
            index = received_line_index(doc.get("line_items") or [], x)
            came, _left = line_parts.get((into[0], index), (0.0, 0.0))
            line_parts[(into[0], index)] = (to_float(sum_quantities((came, x["lot_quantity_added"]))),
                                            line_added.get(into[0], {}).get(index, (0.0, 0.0))[0])
    ids = sorted({lot for lots in lots_by_line.values() for lot in lots})
    if lock:
        states = {eid: r.state for eid, r in (await lock_projections(session, company_id, ids)).items()}
    else:
        states = {r.entity_id: r.state for r in (await session.execute(select(Projection).where(
            Projection.company_id == company_id, Projection.entity_id.in_(ids)))).scalars()} if ids else {}
    kept = await _returnable_quantities(session, company_id, doc_id, doc)
    created = set(doc.get("received_item_ids") or [])
    made = [lot for lot in ids if lot in created]
    sent = {x["returned_lot_id"] for x in doc.get("returned_items") or [] if x.get("returned_lot_id")}
    split_off = await _split_descendants(session, company_id, made, sent) if made else {}
    by_line: dict[int, list[tuple[str, float]]] = {}
    held: dict[int, dict[str, float]] = {}
    split_lots: dict[int, list[str]] = {}
    for index, lots in lots_by_line.items():
        by_line[index] = []
        for lot in lots:
            k = max(0.0, kept.get(lot, 0.0))
            if (lot, index) in line_parts:
                k = min(k, line_parts[(lot, index)][1])  # this line's goods in a lot lines share
            free = min(k, _free_on_hand(states.get(lot)))
            by_line[index].append((lot, free))
            reasons = _held_back(states.get(lot), k, free)
            if reasons.get("not_in_stock") and split_off.get(lot):
                found, labels = _split_off_holds(reasons.pop("not_in_stock"), [r.state for r in split_off[lot]])
                for reason, units in found.items():
                    reasons[reason] = reasons.get(reason, 0.0) + units
                into = split_lots.setdefault(index, [])
                into.extend(x for x in labels if x not in into)
            for reason, units in reasons.items():
                held.setdefault(index, {})[reason] = held.get(index, {}).get(reason, 0.0) + units
    whole_only = {lot: float(st.get("quantity") or 0) for lot, st in states.items()
                  if st is not None and not splitting_allowed(st)}
    return _LineReturnLots(by_line, shared, kept, held, split_lots, whole_only, states, line_parts)


async def _merged_into(session: AsyncSession, company_id, state: dict) -> str | None:
    """The SKU of the lot a lot merged into another went into, or None when it is not merged."""
    if str(state.get("status") or "").lower() != "merged":
        return None
    target_id = state.get("merged_into")
    target = await session.get(Projection, {"company_id": company_id, "entity_id": target_id}) if target_id else None
    return str(((target.state or {}) if target is not None else {}).get("sku") or target_id or "--")


def _lot_label(state: dict) -> str:
    """A lot as the user knows it: its own barcode, else its SKU or name."""
    return str(state.get("barcode") or state.get("sku") or state.get("name") or "--")


def _return_lot(lot: str, free: float, state: dict, whole_only: dict[str, float], unit_map: dict[str, dict]) -> dict:
    """One lot a line can send goods back from, as its Return Goods row shows it: the units
    on hand and free to go back, the lot's own measures (its net weight as the item shows it),
    and whether it goes back only whole."""
    from celerp_inventory.routes import flatten_item

    flat = flatten_item(state, lot, unit_map=unit_map)
    return {"item_id": lot, "label": _lot_label(flat), "quantity": free, "weight": flat.get("weight"),
            "weight_unit": flat.get("weight_unit"), "pieces": flat.get("pieces"), "whole_only": lot in whole_only}


class ReturnItem(_StatedMeasures):
    item_id: str
    quantity_returned: FiniteFloat = Field(gt=0)


class ReturnLine(_StatedMeasures):
    """A document line to send goods back from, by its id, and the stock units to send back.
    The server finds the lots."""
    line_id: str
    quantity_returned: FiniteFloat = Field(gt=0)


class ReturnBody(BaseModel):
    items: list[ReturnItem] = Field(default_factory=list)
    lines: list[ReturnLine] | None = None
    notes: str | None = None
    idempotency_key: str | None = None

    @model_validator(mode="after")
    def _items_or_lines(self):
        if bool(self.items) == bool(self.lines):
            raise ValueError("Give the items or the lines to return, one of the two.")
        return self

    @model_serializer(mode="wrap")
    def _omit_absent_lines(self, handler):
        # A request naming lots serializes as it always has, so its retries still match.
        data = handler(self)
        if data.get("lines") is None:
            data.pop("lines", None)
        return data


def _line_label(line: dict) -> str:
    """The line's SKU, name or description, the first one set; a value that is not text (the
    line model declares all three text) is malformed input and is never shown."""
    return next((v for k in ("sku", "name", "description") if isinstance(v := line.get(k), str) and v), "--")


# Which of a line's lots make up its quantity is worked out from what the lots from each
# position on can make up together, up to the quantity asked for: first as ranges of units,
# at most ``_LINE_TAKES_RANGES`` ranges in all; past that, as the multiples of the smallest
# unit the lots that may not be split share (to at most ``_LINE_TAKES_PLACES`` decimals), at
# most ``_LINE_TAKES_BITS`` multiples in all. Past both bounds the line is refused, to return
# by lot.
_LINE_TAKES_RANGES = 200_000
_LINE_TAKES_BITS = 1 << 30
_LINE_TAKES_PLACES = 9

# What the lots from a position on can make up: reach(position, units) says whether they can
# make up ``units``; lowest(position, left, cap) is the fewest units they can be left to make
# up when the lot before them gives at most ``cap`` of ``left`` (None when none can).
_LineReach = tuple[Callable[[int, float], bool], Callable[[int, float, float], float | None]]


def _line_eps(qty: float) -> float:
    """How far apart two quantities of a line's lots may be and still count as the same: a
    billionth of a unit, or for a line of millions of units the rounding of adding them up."""
    return max(1e-9, 5e-14 * qty)


def _line_takes(lots: list[tuple[str, float]], whole_only: dict[str, float],
                qty: float) -> list[tuple[str, float]] | None:
    """How ``qty`` comes off a line's lots ([(lot, units it can send back)], in receipt order):
    each lot in turn gives the most it can while the rest can still be made up from the lots
    after it. A lot in ``whole_only`` (lot -> its quantity) may not be split, so it gives all
    of itself or nothing. When no way to make up ``qty`` exists, the lots give in receipt order
    and the part of a lot that may not be split is refused where every carve is. None when
    working it out would pass the bounds above."""
    eps = _line_eps(qty)
    if not any(lot in whole_only for lot, _ in lots):
        # Every lot may be split: each gives what it has, in receipt order.
        return _in_receipt_order(lots, qty, eps)
    gives = {lot: (whole_only[lot] if q >= whole_only[lot] - eps else 0.0) if lot in whole_only else q
             for lot, q in lots}
    if abs(qty - sum(gives[lot] for lot, _ in lots)) <= eps:
        # All of it: every lot gives what it can, a lot that may not be split all of itself.
        left, takes = qty, []
        for lot, q in lots:
            take = gives[lot] if lot in whole_only else min(q, left)
            if take > eps:
                takes.append((lot, take))
                left = to_float(sum_quantities((left, -take)))
        return takes
    after = _line_reach_ranges(lots, whole_only, qty, eps) or _line_reach_bits(lots, whole_only, qty, eps)
    if after is None:
        return None
    reach, lowest = after
    if not reach(0, qty):
        return _in_receipt_order(lots, qty, eps)
    left = qty
    takes: list[tuple[str, float]] = []
    for i, (lot, q) in enumerate(lots):
        whole = whole_only.get(lot)
        if whole is not None:
            take = whole if q >= whole - eps and whole <= left + eps and reach(i + 1, left - whole) else 0.0
        else:
            # The fewest units the later lots can be left to make up gives the most here.
            cap = min(q, left)
            low = lowest(i + 1, left, cap)
            take = min(cap, to_float(sum_quantities((left, -low)))) if low is not None and left - low >= -eps else 0.0
        if take > eps:
            takes.append((lot, take))
            left = to_float(sum_quantities((left, -take)))
    return takes


def _line_reach_ranges(lots: list[tuple[str, float]], whole_only: dict[str, float],
                       qty: float, eps: float) -> _LineReach | None:
    """What the lots from each position on can make up, as sorted ranges of units no more than
    ``eps`` apart joined; None past ``_LINE_TAKES_RANGES`` ranges in all."""
    after: list[list[tuple[float, float]]] = [[(0.0, 0.0)]]
    kept = 1
    for lot, q in reversed(lots):
        whole = whole_only.get(lot)
        if whole is None:
            spans = [(lo, hi + q) for lo, hi in after[0]]
        elif q >= whole - eps:
            spans = after[0] + [(lo + whole, hi + whole) for lo, hi in after[0] if lo + whole <= qty + eps]
        else:
            spans = after[0]
        merged: list[tuple[float, float]] = []
        for lo, hi in sorted(spans):
            if merged and lo <= merged[-1][1] + eps:
                merged[-1] = (merged[-1][0], max(merged[-1][1], hi))
            else:
                merged.append((lo, hi))
        kept += len(merged)
        if kept > _LINE_TAKES_RANGES:
            return None
        after.insert(0, merged)

    def reach(j: int, units: float) -> bool:
        spans = after[j]
        k = bisect.bisect_left(spans, True, key=lambda s: units <= s[1] + eps)
        return k < len(spans) and spans[k][0] - eps <= units

    def lowest(j: int, left: float, cap: float) -> float | None:
        spans = after[j]
        k = bisect.bisect_left(spans, True, key=lambda s: left - s[1] <= cap + eps)
        return spans[k][0] if k < len(spans) else None

    return reach, lowest


def _line_reach_bits(lots: list[tuple[str, float]], whole_only: dict[str, float],
                     qty: float, eps: float) -> _LineReach | None:
    """What the lots from each position on can make up, as the multiples of the unit the lots
    that may not be split share that those lots make up (bit n set: n units), each widened by
    what the lots that may be split hold; None when those lots share no unit of at most
    ``_LINE_TAKES_PLACES`` decimals, or past ``_LINE_TAKES_BITS`` multiples in all."""
    unit_qtys = [whole_only[lot] for lot, q in lots
              if lot in whole_only and q >= whole_only[lot] - eps and whole_only[lot] > eps]
    scale = next((10 ** p for p in range(_LINE_TAKES_PLACES + 1)
                  if all(abs(round(unit_qty * 10 ** p) / 10 ** p - unit_qty) <= 1e-12 * max(1.0, unit_qty)
                         for unit_qty in unit_qtys)), None)
    if scale is None:
        return None
    step = math.gcd(*(round(unit_qty * scale) for unit_qty in unit_qtys)) or 1
    unit = step / scale
    top = math.floor((qty + eps) / unit)
    if top < 0 or (len(unit_qtys) + 1) * (top + 1) > _LINE_TAKES_BITS:
        return None
    mask = (1 << (top + 1)) - 1
    after, split = [1], [0.0]
    for lot, q in reversed(lots):
        whole, made = whole_only.get(lot), after[0]
        if whole is None:
            split.insert(0, split[0] + q)
        else:
            split.insert(0, split[0])
            if q >= whole - eps and whole > eps:
                made |= (made << (round(whole * scale) // step)) & mask
        after.insert(0, made)

    def at_least(units: float) -> int:  # the fewest multiples n with n * unit >= units - eps
        n = max(0, math.ceil((units - eps) / unit))
        while n > 0 and (n - 1) * unit >= units - eps:
            n -= 1
        while n * unit < units - eps:
            n += 1
        return n

    def at_most(units: float) -> int:  # the most multiples n with n * unit <= units + eps
        n = math.floor((units + eps) / unit)
        while (n + 1) * unit <= units + eps:
            n += 1
        while n >= 0 and n * unit > units + eps:
            n -= 1
        return min(n, top)

    def reach(j: int, units: float) -> bool:
        lo, hi = at_least(units - split[j]), at_most(units)
        return lo <= hi and (after[j] >> lo) & ((1 << (hi - lo + 1)) - 1) != 0

    def lowest(j: int, left: float, cap: float) -> float | None:
        n = at_least(left - cap - split[j])
        rest = after[j] >> n
        return (n + (rest & -rest).bit_length() - 1) * unit if rest else None

    return reach, lowest


def _in_receipt_order(lots: list[tuple[str, float]], qty: float, eps: float) -> list[tuple[str, float]]:
    left, takes = qty, []
    for lot, q in lots:
        take = min(q, left)
        if take > eps:
            takes.append((lot, take))
            left = to_float(sum_quantities((left, -take)))
    return takes


async def _return_lines_as_lots(session: AsyncSession, company_id, doc_id: str, doc: dict,
                                lines: list[ReturnLine]) -> list[tuple[ReturnItem, str | None, int | None]]:
    """The lots and quantities selected lines send back, each with its line's id and index:
    every line's quantity is taken from its lots in receipt order, from goods on hand and free,
    taking a lot that may not be split only whole (``_line_takes``). Lines sharing a lot take
    from it no more than it holds between them."""
    doc_lines = doc.get("line_items") or []
    picked: list[int] = []
    for ln in lines:
        found = [i for i, li in enumerate(doc_lines) if li.get("line_id") == ln.line_id]
        index = found[0] if len(found) == 1 else None
        if index is None:
            raise HTTPException(status_code=422, detail=refusal(
                "docs.return_line_unknown",
                "A selected line is not on this document as named. Select Try again, then select the lines again."))
        if index in picked:
            raise HTTPException(status_code=422, detail=refusal(
                "docs.return_line_once", "Each line can be selected once."))
        picked.append(index)
    traced = await _line_return_lots(session, company_id, doc_id, doc, lock=True)
    if traced is None:
        raise HTTPException(status_code=409, detail=refusal(
            "docs.return_line_untraced",
            "Some goods received on this document cannot be traced to their line, so they cannot be returned by line."))
    by_line, shared = traced.by_line, traced.shared
    out: list[tuple[ReturnItem, str | None, int | None]] = []
    used: dict[str, float] = {}  # lot -> units earlier lines of this return take from it
    for ln, index in zip(lines, picked):
        line = doc_lines[index]
        lots = [(lot, max(0.0, min(q, _free_on_hand(traced.states.get(lot)) - used.get(lot, 0.0))))
                for lot, q in by_line.get(index, [])]
        if any(lot in shared for lot, _ in lots):
            raise HTTPException(status_code=409, detail=refusal(
                "docs.return_line_shared",
                f"{_line_label(line)}: goods received on this line went into the same stock as another line's, "
                "so they cannot be returned by line.", name=_line_label(line)))
        free = sum(qty for _, qty in lots)
        if ln.quantity_returned > free + 1e-9:
            raise HTTPException(status_code=422, detail=refusal(
                "docs.return_line_not_on_hand",
                f"{_line_label(line)}: at most {free:g} received on this line is on hand and free to return. "
                "Goods sold, out on memo or reserved go back to the supplier only once they are back in stock "
                "and free.", name=_line_label(line), qty=f"{free:g}"))
        takes = _line_takes(lots, traced.whole_only, float(ln.quantity_returned))
        # A line goes back in full or not at all: lots that fall short of it are refused too.
        if takes is None or abs(sum(t for _, t in takes) - ln.quantity_returned) > _line_eps(
                ln.quantity_returned):
            raise HTTPException(status_code=422, detail=refusal(
                "docs.return_line_by_lot",
                f"{_line_label(line)}: which of this line's lots make up the quantity cannot be worked out, "
                "as some of them may not be split. Return the goods by lot instead.", name=_line_label(line),
                line=index, line_id=line.get("line_id")))
        measures = {k: v for k, v in (("weight", ln.weight), ("pieces", ln.pieces)) if v is not None}
        if measures and len(takes) > 1:
            raise HTTPException(status_code=422, detail=refusal(
                "docs.return_line_measure_lots",
                f"{_line_label(line)}: the goods on this line are in more than one lot. Return them by lot "
                "to give their weight or pieces.", name=_line_label(line), line=index, line_id=line.get("line_id")))
        for lot, units in takes:
            used[lot] = used.get(lot, 0.0) + units
        out.extend((ReturnItem(item_id=lot, quantity_returned=units, **measures), line.get("line_id"), index)
                   for lot, units in takes)
    return out


@router.post("/{entity_id}/return-items", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "idempotency_key"}, summary="Send received goods back to the supplier.")
async def return_consignment_items(entity_id: str, payload: ReturnBody, company_id: str = Depends(get_current_company_id), _: None = require_permission("fulfill_documents"), user=Depends(get_current_user), session: AsyncSession = Depends(get_session)) -> dict:
    """Send received goods back to the supplier, named either by lot (``items``) or by document
    line (``lines``, a stock quantity per line, taken from that line's lots on the server)."""
    from celerp.services import auto_je

    # The company first: a return on a paid document numbers the supplier credit note it raises.
    # Then the document: a return takes goods off the lots it reads, so it waits for any receipt
    # or cost change in flight and reads what that one committed.
    company = await locked_company(session, company_id)
    row = await _get_doc(session, company_id, entity_id, for_update=True)
    key, digest = _operation("return-items", entity_id, payload)
    if (done := await _earlier_run(session, company_id, key, event_type="doc.items_returned",
                                   entity_id=entity_id, digest=digest, with_event_id=True)) is not None:
        return done
    doc_type = row.state.get("doc_type")
    if doc_type not in ("consignment_in", "bill", "purchase_order"):
        raise HTTPException(status_code=409, detail=t("documents.err_return_wrong_type"))
    if row.state.get("status") not in SUPPLIER_RETURN_STATUSES[doc_type]:
        status = row.state.get("status") or ""
        raise HTTPException(status_code=409, detail=refusal(
            "docs.return_not_open",
            f"Nothing can be returned on this document while it is {status.replace('_', ' ')}. Goods go back "
            "to the supplier only after they are received, from a document that is still open.",
            doc_status=status))

    from celerp_inventory.projections import is_item_available
    from celerp_inventory.routes import split_off_child
    from celerp.services.lot_origin import value_moved
    from celerp_inventory.services import carve_cost, goods_basis, restated_return

    if payload.lines:
        picked = await _return_lines_as_lots(session, company_id, entity_id, row.state, payload.lines)
    else:
        picked = [(it, None, None) for it in payload.items]
    items = [it for it, _, _ in picked]

    # A document sends back only goods it brought in, and no more than it still holds of them.
    # Goods in a part split off a lot it brought goods into count against that lot.
    returnable = await _returnable_quantities(session, company_id, entity_id, row.state)
    if doc_type == "consignment_in":
        # Consigned goods are the consignor's wherever they went since: goods a customer
        # brought back can go back too, up to what each still holds. A part split off a lot
        # counts against that lot (_receipt_lot).
        for lot, _parent, link in await lineage(session, company_id, row.state.get("received_item_ids") or []):
            if link == "returned_from" and is_consigned(lot.state or {}):
                returnable.setdefault(lot.entity_id, float((lot.state or {}).get("quantity") or 0))
    # Goods a customer brought back in a lot of their own go back as the receipt lot they
    # came in as, against what the document still holds of it.
    came_back = await bought_receipt_lots(session, company_id, row.state)
    root_of: dict[str, str] = {}
    for it in items:
        _stated_measures(it.weight, it.pieces)
        root, transformed, returned_by_customer = (
            (root_of[it.item_id], False, False) if it.item_id in root_of
            else await _receipt_lot(session, company_id, it.item_id, returnable, came_back))
        qty_left = returnable.get(root) if root is not None and not transformed else None
        if qty_left is None or it.quantity_returned > qty_left + 1e-9:
            found = await session.get(Projection, {"company_id": company_id, "entity_id": it.item_id})
            name = _lot_label(found.state if found is not None and found.entity_type == "item" else {})
            if transformed:
                raise HTTPException(status_code=422, detail=refusal(
                    "docs.return_lot_transformed",
                    f"{name} was made by processing goods received on this document, so it cannot go "
                    "back to the supplier at cost. Ask the supplier for a credit memo instead.", sku=name))
            if qty_left is None:
                raise HTTPException(status_code=422, detail=refusal(
                    "docs.return_lot_not_received",
                    f"{name} was not received on this document, so it cannot be returned on it.", sku=name))
            raise HTTPException(status_code=422, detail=refusal(
                "docs.return_lot_more_than_received",
                f"{name}: at most {max(0.0, qty_left):g} received on this document can still be returned.",
                sku=name, qty=f"{max(0.0, qty_left):g}"))
        if root != it.item_id and it.item_id not in root_of and not returned_by_customer:
            # A part split off the lot before the goods came in holds none of them: the
            # supplier credits goods it never sent with a credit note, not a return at cost.
            # Goods a customer brought back were the lot's goods when they were sold.
            first = await _standing_receipt_since(session, company_id, entity_id) or 0
            if it.item_id not in {r.entity_id for r in (await _split_since(session, company_id, [root], first))[root]}:
                found = await session.get(Projection, {"company_id": company_id, "entity_id": it.item_id})
                name = _lot_label(found.state if found is not None and found.entity_type == "item" else {})
                raise HTTPException(status_code=422, detail=refusal(
                    "docs.return_lot_split_before_receipt",
                    f"{name} was split off before this document's goods came in, so none of them are "
                    "in it. Ask the supplier for a credit memo instead.", sku=name))
        root_of[it.item_id] = root
        returnable[root] = qty_left - it.quantity_returned

    # Owned goods leave the books at what they carried; consigned goods were never on them.
    owned = doc_type != "consignment_in"
    lots = await lock_projections(session, company_id, [it.item_id for it in items])
    added = _lot_additions(row.state)
    line_added = line_additions(row.state)
    if not payload.lines:
        # By lot, the goods of lines at different prices in one lot cannot be told apart, so
        # which price they go back at would be a guess: they go back by line.
        for it in items:
            costs = [cost / qty for qty, cost in line_added.get(root_of[it.item_id], {}).values() if qty > 1e-9]
            if costs and max(costs) - min(costs) >= 0.005:
                name = _lot_label(lots[it.item_id].state if it.item_id in lots else {})
                raise HTTPException(status_code=422, detail=refusal(
                    "docs.return_lot_mixed_prices",
                    f"{name}: this lot holds goods from more than one line of this document at different "
                    "prices. Return them by line.", sku=name))
    unit_map = await _get_unit_map(session, company_id)
    currency = await auto_je.company_currency(session, company_id)
    goods_role = auto_je.po_receipt_role(row.state)
    goods: dict = {}  # cost leaving, per lot inventory account (or role, for goods not held as stock)
    billed: dict = {}  # what the document charged for those goods, keyed the same way, then per line
    # Lots this document's receipts created go back at what it charged for them, whatever their
    # cost was corrected to since: units already sent back from them are counted off first.
    made = await _parcels_made(session, company_id, row.state) if owned else {}
    made_gone: dict[str, Decimal] = {}
    for x in row.state.get("returned_items") or []:
        if (lot := received_lot_of(x)) in made:
            made_gone[lot] = (sum_quantities((made_gone.get(lot, Decimal(0)), x.get("quantity_returned")))
                              - to_decimal(x.get("lot_quantity_taken") or 0))
    # The document's own units each lot it brought goods into has sent back (_own_units_back).
    own_back = _own_units_back(row.state, made)
    # Per inventory account of the lots sent back from: what the lots gave up, and the goods
    # cost of it that leaves with the goods.
    # Per bill line the goods came from (None: no one line) and lot their receipt put them on,
    # by inventory account.
    lot_moved: dict[tuple[int | None, str], dict[str, Decimal]] = {}
    goods_off: dict[tuple[int | None, str], dict[str, Decimal]] = {}
    # Goods named by a lot several lines added to count against those lines (take_off_lines):
    # the units of each line that went, per lot, so their landed cost leaves for those lines.
    counted: dict[str, dict[int | None, Decimal]] = {}
    # The tax a finalized bill charged on each line's goods, per unit of what they cost.
    charging = await _bill_charge_rates(session, company_id, entity_id, row.state) if owned else None
    tax: dict[int | None, Decimal] = {}  # the tax on those goods, per line (_BillCharges.tax_line)
    pending: dict[int | None, Decimal] = {}  # the part of it on cash-basis codes, per line the same way
    # A lot whose cost was corrected while on hand goes back through the accounts the
    # corrections were booked to, in step with how much of the correction has gone back.
    restated_back: dict[str, tuple[Decimal, Decimal]] = {}
    # What the bill charged for the goods of each stock line already back (_BillCharges.tax_line),
    # which the tax of the next goods of that line counts on from.
    tax_before: dict[int | None, Decimal] = {}
    for x in row.state.get("returned_items") or []:
        if charging and "billed_returned" in x:
            line = charging.tax_line(x.get("received_lot_id") or x["item_id"], x.get("source_line_index"))
            tax_before[line] = money_total((tax_before.get(line, Decimal(0)), x["billed_returned"]))
        if "value_returned" in x:
            done = restated_back.get(x["item_id"], (Decimal(0), Decimal(0)))
            restated_back[x["item_id"]] = (done[0] + to_decimal(x["value_returned"]),
                                           done[1] + to_decimal(x.get("gain_returned") or 0))
    gain: dict[str, Decimal] = {}  # corrections to the lots' cost taken back, per account they were booked on
    restated_loss: dict[str, Decimal] = {}
    returned: list[dict] = []
    freight_of: dict[str, _LotFreight] | None = None  # _bill_freight, read once when a return needs it
    for line_no, (it, source_line_id, line_index) in enumerate(picked):
        item = lots.get(it.item_id)
        if item is None or item.entity_type != "item":
            raise HTTPException(status_code=404, detail=t("documents.err_receive_item_gone", item=it.item_id))
        # Only goods on the shelf and held for nothing can go back to a supplier. Goods out on
        # memo are at a customer's site, sold goods have left, and reserved goods are promised:
        # shrinking any of them here would write off stock still owed to someone.
        sku = item.state.get("sku") or it.item_id
        status = str(item.state.get("status") or "").lower()
        if (into := await _merged_into(session, company_id, item.state)) is not None:
            raise HTTPException(status_code=422, detail=refusal(
                "docs.return_lot_merged",
                f"Cannot return {sku}: it was merged into {into}, so its goods are no longer in it. Ask the "
                "supplier for a credit memo instead.", sku=sku, into=into))
        # Consigned goods sold, or held for a sale, are owed to the consignor as money, not
        # as goods: what the sale booked against the consignor stays settled once. Goods a
        # sale shipped have already left the lot, and a voided invoice holds nothing.
        if not owned and (status in ("sold", "memo_out") or it.quantity_returned > (
                float(item.state.get("quantity", 0) or 0) + 1e-9
                - sum(((await auto_je.set_aside(session, company_id, [item])).get(it.item_id) or {}).values()))):
            raise HTTPException(status_code=409, detail=refusal(
                "consignment.return.sold",
                f"Stock {item.state.get('sku', it.item_id)} from this consignment has been sold or is on a "
                "sale, so it cannot go back to the consignor. Only goods still held can be returned.",
                sku=item.state.get("sku", it.item_id)))
        if not is_item_available(item.state):
            raise HTTPException(status_code=409, detail=refusal(
                "docs.return_not_on_hand",
                f"Cannot return {sku}: it is {status}, not on hand. Goods sold, out on memo or reserved go back "
                "to the supplier only once they are back in stock and free.", sku=sku, status=status))
        validate_line_quantity(it.quantity_returned, item.state.get("sell_by"), unit_map, label=sku)
        current_qty = float(item.state.get("quantity", 0) or 0)
        free = _free_on_hand(item.state)
        if it.quantity_returned > free + 1e-9:
            raise HTTPException(status_code=409, detail=refusal(
                "docs.return_more_than_free",
                f"Cannot return {it.quantity_returned:g} of {sku}: {free:g} is on hand and not reserved.",
                qty=f"{it.quantity_returned:g}", sku=sku, free=f"{free:g}"))
        new_qty = round(current_qty - it.quantity_returned, 10)
        whole = new_qty <= 1e-9
        share: float | None = None
        landed_part: dict[str, float] | None = None
        root = root_of[it.item_id]
        # The return's key and the lot's status before it let voiding the supplier credit note
        # the return raises put the goods back as they were.
        returned.append({**it.model_dump(), **({"source_line_id": source_line_id} if source_line_id else {}),
                         **({"source_line_index": line_index} if line_index is not None else {}),
                         **({"received_lot_id": root} if root != it.item_id else {}),
                         "return_key": key, "lot_status": item.state.get("status") or "available"})
        gone_extra: dict[str, Decimal] = {}  # pool -> landed cost taken off the lot's lineage for these goods
        if owned:
            # Goods go back at what the document charged for them: the units it added to a lot
            # already on hand at what they were received for, the units of a lot it made at its
            # price for them. Units it named no price for take the lot's average. The last units
            # out take whatever cost is left.
            lot_before = dict(item.state)
            basis = goods_basis(item.state) or 0.0
            # A line sent back by line goes at its own cost, in a lot other lines fed too.
            by_line = line_added.get(root, {})
            # Quantities and costs are read exactly (to_decimal), so the units of a return in
            # parts sum to what came in and the last of them take exactly the cost left.
            qty_added, cost_added = (to_decimal(v) for v in (
                by_line[line_index] if line_index in by_line else added.get(root, (0, 0))))
            returning = to_decimal(it.quantity_returned)
            taken = min(returning, qty_added)
            [taken_cost] = booked_shares([Booked(cost_added, qty_added)], [taken], currency) if qty_added > 0 else [Decimal(0)]
            others_qty = to_decimal(current_qty) - qty_added
            rest = returning - taken
            # The other units' share of what the lot carries beyond this document's goods.
            lot = {"quantity": current_qty, "cost_base": basis}
            rest_cost = to_decimal(carve_cost(lot, rest, currency, named_units=(qty_added, cost_added)).part_goods)
            made_qty, made_cost = made.get(root, (0, None))
            own_units = taken if root in added else rest if root in made else Decimal(0)
            origin = lot_account(item.state)
            target = origin if goods_role == AccountRole.INVENTORY_PURCHASED else goods_role
            billed_rest: Decimal | None = None
            if rest > 0 and made_cost is not None and to_decimal(made_qty) > 0 and target == origin:
                made_q, before = to_decimal(made_qty), made_gone.get(root, Decimal(0))
                after = before + rest
                [charged_before] = booked_shares([Booked(made_cost, made_q)], [min(before, made_q)], currency)
                [billed_rest] = booked_shares([Booked(made_cost, made_q, charged_before, min(before, made_q))],
                                              [min(after, made_q) - min(before, made_q)], currency)
                rest_cost = billed_rest
                made_gone[root] = after
                if others_qty > 0 and others_qty == made_q - before:
                    # The lot holds only what this document made it with: its units go at what
                    # they were charged plus their share of any correction to the lot's cost.
                    # The made units' charge still on the lot is booked by name too.
                    rest_cost = billed_rest + to_decimal(carve_cost(lot, rest, currency, named_units=(
                        qty_added, money_total((cost_added, made_cost, -charged_before)))).part_goods)
            # The goods leave stock at that cost, never at more than the lot carries: what the
            # price comes to beyond that goes to stock shrinkage, and the units that stay keep
            # what is left.
            at_cost = to_stored_float(round_money(taken_cost + rest_cost, currency))
            share = basis if whole else min(at_cost, basis)
            # What the document charged for the goods comes off what it is owed: its own units at
            # their price, any others at what they cost. The lot giving up more or less than that
            # is the difference auto_je.create_for_supplier_return classifies (R09).
            if billed_rest is not None:
                billed_lot = money_total((taken_cost, billed_rest))
            else:
                billed_lot = at_cost if taken else share
            goods[target] = money_total((goods.get(target, 0), share))
            # The line the goods came from, whose fund their return copies (None: no one line).
            from_line = line_index if line_index is not None else charging.tax_line(root) if charging else None
            charged_lines = billed.setdefault(target, {})
            charged_lines[from_line] = money_total((charged_lines.get(from_line, 0.0), billed_lot))
            value = round_money(share, currency) - round_money(billed_lot, currency)
            # The part of that difference a correction to the lot's cost made goes back through
            # the accounts the correction was booked to, never past what it booked there.
            raised_on, lowered_on = await auto_je.lot_restatements(session, company_id, it.item_id)
            done_value, done_gain = restated_back.get(it.item_id, (Decimal(0), Decimal(0)))
            back, loss = restated_return(money_total(raised_on.values()), money_total(lowered_on.values()), value,
                                         done_value, done_gain, whole, currency)
            for total, booked_on, piece, done in ((gain, raised_on, back, done_gain),
                                                  (restated_loss, lowered_on, loss, done_gain - done_value)):
                for code, part in auto_je.split_on_weights(booked_on, piece, currency, done):
                    total[code] = money_total((total.get(code, Decimal(0)), part))
            restated = back - loss
            restated_back[it.item_id] = (done_value + restated, done_gain + back)
            if restated or back:
                returned[-1].update({"value_returned": to_stored_float(restated), "gain_returned": to_stored_float(back)})
            if charging:
                line = charging.tax_line(root, line_index)
                charged = round_money(billed_lot, currency)
                for into, cash in ((tax, False), (pending, True)):
                    into[line] = money_total((into.get(line, Decimal(0)), charging.tax_share(
                        line, tax_before.get(line, Decimal(0)), charged, currency, pending=cash)))
                tax_before[line] = money_total((tax_before.get(line, Decimal(0)), charged))
                returned[-1]["billed_returned"] = to_stored_float(charged)
            if root in added:
                # What the document charged for the units it takes back, so its next return
                # out of the lot is charged at its price too, whatever the lot carried.
                taken_cost = to_stored_float(round_money(taken_cost, currency))
                returned[-1].update({"lot_quantity_taken": to_float(taken), "lot_cost_taken": taken_cost})
                # Later goods in this return count these off what the document added.
                lot_qty, lot_cost = added[root]
                added[root] = (to_decimal(lot_qty) - taken, money_net(lot_cost, taken_cost))
                went = take_off_lines(by_line, taken, taken_cost, line_index)
                if from_line is None:
                    lines_gone = counted.setdefault(root, {})
                    for i, units in went.items():
                        lines_gone[i] = sum_quantities((lines_gone.get(i, 0), units))
            if freight_of is None:
                freight_of = await _bill_freight(session, company_id, entity_id, row.state, currency)
            if (freight := freight_of.get(root)) is not None and own_units > 1e-12:
                line = line_index if root in added and line_index in freight.lines else None
                landed_part, gone_extra = await _freight_sent_back(
                    session, company_id, user.id, entity_id, item, root, freight, to_decimal(own_units),
                    own_back.get(root, Decimal(0)), line,
                    freight.lines[line][1] - to_decimal(qty_added) if line is not None else Decimal(0),
                    whole, currency, _step_key(key, "landed", line_no), lot_moved.setdefault((from_line, root), {}))
                own_back[root] = sum_quantities((own_back.get(root, 0), own_units))
        # The goods going back become their own lot, which leaves stock; the lot keeps the rest
        # with the rest of its cost. Goods that are the whole lot leave as that lot.
        gone = it.item_id
        if not whole:
            try:
                gone, _sku = await split_off_child(
                    session, company_id=uuid.UUID(str(company_id)), user_id=user.id, parent_proj=item,
                    child_qty=it.quantity_returned, child_cost_base=share, child_weight=it.weight,
                    child_pieces=it.pieces, action="return", landed_of=entity_id,
                    landed_part=landed_part, reason=payload.notes)
            except (ValueError, HTTPException) as exc:
                # A part that cannot be carved (a lot that may not be split, a weight above the
                # lot's) refuses the whole return: roll back so no earlier line has left either.
                await session.rollback()
                if isinstance(exc, HTTPException):
                    raise
                raise HTTPException(status_code=409, detail=catalog_refusal(
                    "lines.cannot_split", sku=sku, reason=refusal_detail(exc)))
            returned[-1]["returned_lot_id"] = gone
        for pool, extra in gone_extra.items():
            # The goods carry what they took of the lineage's landed cost, so taking the bill
            # back to draft finds it on them.
            source, _, kind = pool.partition("::")
            held = to_decimal(((await session.get(Projection, {"company_id": company_id, "entity_id": gone},
                                                  populate_existing=True)).state.get("landed_costs") or {}).get(pool) or 0)
            await emit_event(
                session, company_id=company_id, entity_id=gone, entity_type="item",
                event_type="item.landed_cost.allocated",
                data={"source_bill_id": source, "kind": kind, "amount": to_stored_float(held + extra)},
                actor_id=user.id, location_id=None, source="api",
                idempotency_key=_step_key(key, "landed", line_no, gone, kind), metadata_={"source_doc": entity_id},
            )
        if owned:
            # The lot gives up what it recorded less what it keeps, to the cent (value_moved), so
            # the books still carry what stays. Its goods leave at ``share``; the rest of what it
            # gave up is the landed cost the goods carried.
            kept = None if whole else (await session.get(
                Projection, {"company_id": company_id, "entity_id": it.item_id}, populate_existing=True)).state
            moved = value_moved(lot_before, kept, currency)
            if target == origin:
                line_goods = goods_off.setdefault((from_line, root), {})
                line_goods[origin] = money_total((line_goods.get(origin, 0), share))
            else:
                moved -= to_decimal(share)
            line_moved = lot_moved.setdefault((from_line, root), {})
            line_moved[origin] = money_total((line_moved.get(origin, Decimal(0)), moved))
        returned_data: dict = {"source_doc_id": entity_id, "qty": it.quantity_returned,
                               **({"reason": payload.notes} if payload.notes else {})}
        if not owned:
            returned_data["consignment_flag"] = None
        await emit_event(
            session, company_id=company_id, entity_id=gone, entity_type="item",
            event_type="item.returned_to_supplier", data=returned_data,
            actor_id=user.id, location_id=None, source="api",
            idempotency_key=_step_key(key, "line", line_no), metadata_={"source_return": entity_id},
        )

    # Whether the document now holds nothing to send back, judged in stock units here
    # because a line's received quantity may be in a purchase unit.
    all_returned = all(left <= 1e-9 for left in returnable.values()) and not any(
        (x.get("receive_as") or "stock") != "stock" for x in row.state.get("received_items") or [])
    payable_credit = 0.0
    if owned:
        # What each lot's goods take of its landed cost, for the line they came from: goods
        # named by a lot several lines added to, for the lines they count against, by units
        # (``landed_counted`` names those parts).
        landed_lines: dict[tuple[int | None, str], dict[str, Decimal]] = {}
        landed_counted: set[tuple[int | None, str]] = set()
        for of, by in lot_moved.items():
            for code, value in by.items():
                landed = money_net(value, goods_off.get(of, {}).get(code, 0))
                lines_gone = counted.get(of[1]) if of[0] is None and landed > 0 else None
                for i, part in auto_je.split_on_weights(lines_gone, landed, currency) if lines_gone else [(of[0], landed)]:
                    line_landed = landed_lines.setdefault((i, of[1]), {})
                    line_landed[code] = money_total((line_landed.get(code, Decimal(0)), part))
                    if lines_gone:
                        landed_counted.add((i, of[1]))
        rate = _require_doc_rate_http(row.state, currency)
        doc_currency = str(row.state.get("currency") or currency)
        settles = charging.settles(row.state, rate, currency) if charging and all_returned else None
        payable = await auto_je.create_for_supplier_return(
            session, company_id=company_id, user_id=user.id, doc_id=entity_id, return_key=key,
            goods=goods, billed=billed, gain=gain, loss=restated_loss,
            landed_by_account={
                code: money_total(by.get(code, 0) for by in lot_moved.values())
                - round_money(money_total(by.get(code, 0) for by in goods_off.values()), currency)
                for code in sorted({code for by in lot_moved.values() for code in by})},
            landed_lines=landed_lines, landed_counted=landed_counted,
            charges=auto_je.ReturnCharges(rate=to_decimal(rate), currency=doc_currency,
                                          tax=tax, pending=pending, settles=settles and settles[1],
                                          owed=auto_je.BillOwed.of(row.state, rate, currency) if charging else None),
        )
        # What the document owes falls by what the return took off it, in the document's
        # currency, which accounts payable follows. The last goods back take off what the bill
        # charged for its goods, less what earlier returns took.
        payable_credit = to_stored_float(
            settles[0] - to_decimal(row.state.get("returned_credit") or 0) if settles else payable)
    # What the return takes off beyond what the document still owes was already paid: the
    # supplier owes it back, on a supplier credit note the return raises. The return's own
    # entry already moved accounts payable, so the note books nothing.
    credit = await _supplier_credit_for_return(session, company, user.id, entity_id, row.state, key,
                                               payable_credit) if payable_credit else None
    entry = await emit_event(
        session, company_id=company_id, entity_id=entity_id, entity_type="doc",
        event_type="doc.items_returned",
        data={
            "items": returned,
            "returned_by": str(user.id),
            "notes": payload.notes,
            **({"payable_credit": payable_credit} if payable_credit else {}),
            **({"supplier_credit": credit[1], "supplier_credit_doc_id": credit[0]} if credit else {}),
            "all_returned": all_returned,
        },
        actor_id=user.id, location_id=None, source="api",
        idempotency_key=key,
        metadata_={"request": digest, **({"result": {"supplier_credit_doc_id": credit[0],
                                                     "supplier_credit_doc_number": credit[2]}} if credit else {})},
    )
    # The goods took their cash-basis tax off what the bill left pending: what stays pending is the
    # share of what it still owes of what its returns left.
    await auto_je.settle_cash_basis(session, company_id, user.id, [entity_id], await auto_je.entry_day(session, company_id))
    await session.commit()
    return {"event_id": entry.id, **({"supplier_credit_doc_id": credit[0],
                                      "supplier_credit_doc_number": credit[2]} if credit else {})}


async def _supplier_credit_for_return(session, company, user_id, doc_id: str, state: dict, key: str,
                                      payable_credit: float) -> tuple[str, float, str] | None:
    """Raise the supplier credit note for what a return takes off a document beyond what it still
    owes, issued at once against it. -> (note id, amount, note number), or None when the
    document owes at least what the return took off."""
    currency = str(state.get("currency") or "USD").upper()
    amount = round_money(to_decimal(payable_credit) - _payable_balance(state), currency)
    if amount <= 0:
        return None
    number = await claim_number(session, company, "debit_note")
    note_id = f"doc:{number}"
    bill_number = str(state.get("doc_number") or state.get("ref_id") or doc_id)
    total = to_stored_float(amount)
    await emit_event(
        session, company_id=company.id, entity_id=note_id, entity_type="doc", event_type="doc.created",
        data={
            "doc_type": "debit_note", "ref_id": number,
            "contact_id": state.get("contact_id"), "contact_name": state.get("contact_name"),
            "currency": state.get("currency"),
            **({"conversion_rate": state["conversion_rate"]} if state.get("conversion_rate") is not None else {}),
            "original_doc_id": doc_id, "source_return": key, **copied_header(state),
            "issue_date": business_date_of(None, (company.settings or {}).get("timezone")),
            "line_items": [{"name": f"Goods returned on {bill_number}", "quantity": 1,
                            "unit_price": total, "line_total": total}],
            "subtotal": total, "tax": 0.0, "total": total,
            "status": "final", "finalized": True, "amount_paid": 0.0, "amount_outstanding": total,
        },
        actor_id=user_id, location_id=None, source="api", fund_grant=granted_from_stored([], state),
        idempotency_key=_step_key(key, "supplier-credit"), metadata_={"source_doc": doc_id},
    )
    return note_id, total, number


async def _refuse_void_under_supplier_credit(session, company_id, note: dict) -> None:
    """A supplier credit note is voided only once nothing stands on it: what it was applied to
    a bill is unapplied and what the supplier refunded on it is voided first."""
    live = [p for p in note.get("payments") or [] if p.get("status", "active") == "active"
            and p.get("method") in ("applied", "refund")]
    if not live:
        return
    targets = {p["target_doc_id"] for p in live if p.get("method") == "applied" and p.get("target_doc_id")}
    rows = {r.entity_id: r for r in (await session.execute(select(Projection).where(
        Projection.company_id == company_id, Projection.entity_id.in_(targets),
        Projection.entity_type == "doc"))).scalars().all()} if targets else {}
    bills = ", ".join(sorted(str(r.state.get("doc_number") or r.state.get("ref_id") or eid)
                             for eid, r in rows.items())) or "--"
    refunds = ", ".join(f"{fmt_money(p.get('amount') or 0, note.get('currency'))} on {p.get('payment_date') or '--'}"
                        for p in live if p.get("method") == "refund") or "--"
    raise HTTPException(status_code=409, detail=refusal(
        "docs.void_under_supplier_credit",
        f"This vendor credit memo is still applied to bills {bills} and refunded {refunds}. Unapply it "
        f"from each bill and void each refund on it first, then void it.", bills=bills, refunds=refunds))


@holding
async def _undo_supplier_return(session, company_id, user_id, note_id: str, note: dict) -> None:
    """Voiding the supplier credit note a return raised undoes that return: its entries are
    reversed, the goods are back on their lots as they were before it, and the document
    holds them again and owes what it did. Each step is keyed to the return and the note,
    so a retry repeats none of them."""
    from celerp.services import auto_je

    key = str(note["source_return"])
    doc_id = str(note.get("original_doc_id") or "")
    doc = await _get_doc(session, company_id, doc_id, for_update=True)
    returned = await find_event_by_idempotency(session, company_id, key)
    # The return is undone only by voiding the memo it raised, as its own event names it.
    if (returned is None or returned.entity_id != doc_id or returned.event_type != "doc.items_returned"
            or (returned.data or {}).get("supplier_credit_doc_id") != note_id):
        raise HTTPException(status_code=409, detail=refusal(
            "debit_note.return_missing",
            "The return this vendor credit memo was raised for cannot be found, so voiding it cannot "
            "put the goods back. Void the goods with a stock adjustment instead."))
    data = returned.data or {}
    # The tax the return moved goes back on the day its goods entry comes off.
    undone_on = await auto_je.void_supplier_return(session, company_id=company_id, user_id=user_id, doc_id=doc_id,
                                                   return_key=key, note_id=note_id)
    items = [x for x in data.get("items") or [] if x.get("return_key") == key]
    lots = {x.get("returned_lot_id") or x["item_id"]: x.get("lot_status") or "available" for x in items}
    held = await lock_projections(session, company_id, lots)
    # The lots were history while they were back with the supplier: they come back held to
    # the units of today, before any of them is put back.
    await require_moving_fits_units(session, company_id, doc_id, "doc", doc.state, also=[
        ({"item_id": lot}, row.state.get("quantity")) for lot, row in held.items()])
    for lot, restored in lots.items():
        await emit_event(
            session, company_id=company_id, entity_id=lot, entity_type="item",
            event_type="item.supplier_return_undone",
            data={"source_doc_id": doc_id, "restored_status": restored},
            actor_id=user_id, location_id=None, source="api",
            idempotency_key=_step_key(key, "undo", note_id, lot), metadata_={"source_return": doc_id},
        )
    await emit_event(
        session, company_id=company_id, entity_id=doc_id, entity_type="doc",
        event_type="doc.supplier_return_undone",
        data={"return_key": key, "supplier_credit_doc_id": note_id,
              "payable_credit": to_stored_float(data.get("payable_credit") or 0),
              "supplier_credit": to_stored_float(data.get("supplier_credit") or 0)},
        actor_id=user_id, location_id=None, source="api",
        idempotency_key=_step_key(key, "undo", note_id), metadata_={"source_doc": note_id},
    )
    await auto_je.settle_cash_basis(session, company_id, user_id, [doc_id], undone_on)


class ShipmentFromDocsBody(BaseModel):
    doc_ids: list[str]


@router.post("/shipment", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/docs"}, summary="Create one draft shipping document from one or more invoices.")
async def create_shipment_from_docs(
    payload: ShipmentFromDocsBody,
    company_id: str = Depends(get_current_company_id),
    _: None = require_permission("edit_documents"),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Create ONE draft shipping document (list_type="shipping_doc") from one or
    more issued invoices / consignment-out memos - the "now I have to ship it"
    step, single order or consolidated box alike.

    Copies contact, ship-to, currency, and every document's lines in selection
    order. Quantities and unit values carry over (the unit value doubles as the
    customs value on the Commercial Invoice); discounts and taxes do not -
    shipment paperwork is not an accounting document. A shipment goes to one
    consignee in one currency, so mixed customers or currencies are rejected.
    The shipment posts no journal entry and moves no stock; fulfillment stays on
    the source documents, referenced via source_docs.
    """
    doc_ids = [i.strip() for i in payload.doc_ids if i.strip()]
    if not doc_ids:
        raise HTTPException(status_code=422, detail=t("documents.err_select_at_least_one_document_ship"))

    # Lock every source doc FOR UPDATE in one sorted batch before validating, so a
    # concurrent close cannot slip a status change between this read and the shipment
    # commit (TOCTOU). Validate in the caller's selection order off the locked rows.
    named = await _lock_copied_contacts(session, company_id, doc_ids)
    # The company comes next: the shipment draws the next shipping-doc number.
    company = await locked_company(session, company_id)
    locked = await _get_docs_for_update(session, company_id, doc_ids)
    _assert_contacts_unchanged(named, locked.values())
    states = []
    for eid in doc_ids:
        row = locked.get(eid)
        if row is None:
            raise HTTPException(status_code=404, detail=t("documents.document_not_found"))
        state = row.state
        if state.get("doc_type") not in ("invoice", "memo"):
            raise HTTPException(status_code=422,
                                detail=t("documents.err_ship_wrong_type"))
        if state.get("status") in ("draft", "void"):
            raise HTTPException(status_code=409,
                                detail=t("documents.err_issue_every_document_before_creating_its"))
        if state.get("status") == "closed":
            raise HTTPException(status_code=409,
                                detail=t("documents.err_reopen_closed_memo_before_creating_its"))
        states.append(state)

    # One consignee prefills the shipment. Several consignees is a real flow too
    # (a freight consolidator receives one box for many end customers), so it is
    # NOT an error - the shipment is created with a blank consignee and the user
    # enters the consolidator's details on the draft.
    consignees = {(s.get("contact_id") or "",
                   s.get("contact_name") or s.get("customer_name") or "") for s in states}
    single_consignee = len(consignees) == 1
    # Currencies stay a hard stop: a commercial invoice declares one total in one
    # currency, so mixed-currency lines would produce a wrong declared value.
    currencies = {s.get("currency") or "" for s in states}
    if len(currencies) > 1:
        raise HTTPException(status_code=422,
                            detail=t("documents.err_ship_currencies"))

    lines = []
    for state in states:
        for li in state.get("line_items") or []:
            qty = float(li.get("quantity") or 0)
            price = to_float(li.get("unit_price") or 0)
            lines.append({k: v for k, v in {
                "item_id": li.get("item_id") or li.get("entity_id"),
                "sku": li.get("sku"),
                "name": li.get("name"),
                "description": li.get("description") or li.get("name"),
                "unit": li.get("unit"),
                "quantity": qty,
                "unit_price": price,
                "line_total": qty * price,
                "hs_code": li.get("hs_code"),
                "country_of_origin": li.get("country_of_origin"),
                "pieces": li.get("pieces"),
                "weight": li.get("weight"),
                "weight_unit": li.get("weight_unit"),
            }.items() if v is not None})

    first = states[0]
    _ship_to = next((s.get("contact_shipping_address") for s in states
                     if s.get("contact_shipping_address")), None)
    _attn = next((s.get("shipping_attn") for s in states if s.get("shipping_attn")), None)
    ref_id = await claim_number(session, company, list_sequence_key("shipping_doc", company.settings))
    new_entity_id = f"list:{ref_id}"
    data = {k: v for k, v in {
        "list_type": "shipping_doc",
        "status": "draft",
        "ref_id": ref_id,
        "source_docs": doc_ids,
        "line_items": lines,
        "currency": first.get("currency"),
        "contact_id": first.get("contact_id") if single_consignee else None,
        "contact_name": (first.get("contact_name") or first.get("customer_name"))
                        if single_consignee else None,
        "contact_shipping_address": _ship_to if single_consignee else None,
        "shipping_attn": _attn if single_consignee else None,
        # Consigned goods are still the sender's property: customs-wise "not for
        # resale" - but one sold item in the box makes the shipment a sale.
        "reason_for_export": "sale" if any(s.get("doc_type") == "invoice" for s in states)
                             else "not_for_resale",
    }.items() if v is not None}
    # A shipped document is history, so its lines may predate a precision change.
    await require_moving_fits_units(session, company_id, new_entity_id, "list", data)
    entry = await _emit_list(session, company_id, new_entity_id, "list.created", data, user)
    await session.commit()
    return {"event_id": entry.id, "id": new_entity_id}


class DocConvertBody(BaseModel):
    idempotency_key: str | None = None


@router.post("/{entity_id}/convert", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "idempotency_key", "x-celerp-agent-result-permissions": ["fulfill_documents", "set_sales_doc_prices", "view_contacts", "view_inventory_costs"]}, summary="Convert a document into the next type, such as a quotation into an invoice or a purchase order into a bill.")
async def convert_doc(entity_id: str, payload: DocConvertBody | None = None, company_id: str = Depends(get_current_company_id), _: None = require_permission("edit_documents"), role: str = Depends(get_current_role), settings: dict = Depends(get_current_company_settings), user=Depends(get_current_user), session: AsyncSession = Depends(get_session)) -> dict:
    if (await _get_doc(session, company_id, entity_id)).state.get("doc_type") == "memo":
        # Invoice all: one draw of every line at all it has out, under this call's own key.
        assert_role_permission(settings, role, "fulfill_documents")
        key, digest = _operation("convert", entity_id, payload or DocConvertBody())
        return await _draw_from_memo(session, company_id, role, settings, user, entity_id,
                                     InvoiceLinesRequest(idempotency_key=key), operation=(key, digest))
    named = await _lock_copied_contacts(session, company_id, [entity_id])
    # Company before the doc row: a conversion draws the next document number.
    company = await locked_company(session, company_id)
    row = await _get_doc(session, company_id, entity_id, for_update=True)
    key, digest = _operation("convert", entity_id, payload or DocConvertBody())
    if (done := await _earlier_run(session, company_id, key, event_type="doc.converted",
                                   entity_id=entity_id, digest=digest, with_event_id=True)) is not None:
        return done
    _assert_contacts_unchanged(named, [row])
    state = row.state
    if state.get("doc_type") == "quotation":
        if state.get("status") in QUOTATION_SPENT_STATUSES:
            raise HTTPException(status_code=409, detail=t("documents.err_quote_convert_status"))
        valid_until = state.get("valid_until")
        if valid_until and valid_until < business_date_of(None, (company.settings or {}).get("timezone")):
            raise HTTPException(status_code=409, detail=t("documents.err_quote_expired"))
        ref = await claim_number(session, company, draft_counter("invoice", company.settings or {}))
        new_doc_id = f"doc:{ref}"
        # The invoice is a new draft conversion of the quotation (record_copy), its money worked out
        # from its lines and the quoted money inputs as for any document created.
        new_data = money_from_lines(conversion_of(state, company.settings), state.get("currency"))
        new_data.update({"doc_type": "invoice", "ref_id": ref, "source_quotation_id": entity_id})
        refuse_negative_taxes(new_data)
        await require_moving_fits_units(session, company_id, new_doc_id, "doc", new_data)
        await emit_event(
            session, fund_grant=granted_from_stored(new_data["line_items"], new_data),
            company_id=company_id, entity_id=new_doc_id, entity_type="doc", event_type="doc.created", data=new_data,
            actor_id=user.id, location_id=None, source="api", idempotency_key=str(uuid.uuid4()), metadata_={},
        )
        entry = await emit_event(
            session, company_id=company_id, entity_id=entity_id, entity_type="doc", event_type="doc.converted",
            data={"target_doc_id": new_doc_id, "target_doc_type": "invoice"}, actor_id=user.id, location_id=None,
            source="api", idempotency_key=key, metadata_={"request": digest, "result": {"target_doc_id": new_doc_id}},
        )
        await session.commit()
        return {"event_id": entry.id, "target_doc_id": new_doc_id}

    if state.get("doc_type") == "consignment_in":
        # Returned in part or whole, it still buys whatever was kept (buy_consignment refuses
        # when nothing was).
        if state.get("status") not in CONVERTIBLE_STATUSES["consignment_in"]:
            raise HTTPException(status_code=409, detail=t("documents.err_consignment_issue_first"))
        await require_line_destinations(session, company_id, state.get("line_items"))
        refuse_unpriced_lines(state)
        new_doc_id = await buy_consignment(
            session, company_id=company_id, user_id=user.id, consignment_id=entity_id, state=state,
            ref=await claim_number(session, company, "bill"), settings=company.settings or {},
        )
        entry = await emit_event(
            session, company_id=company_id, entity_id=entity_id, entity_type="doc", event_type="doc.converted",
            data={"target_doc_id": new_doc_id, "target_doc_type": "bill"}, actor_id=user.id, location_id=None,
            source="api", idempotency_key=key, metadata_={"request": digest, "result": {"target_doc_id": new_doc_id}},
        )
        await session.commit()
        return {"event_id": entry.id, "target_doc_id": new_doc_id}

    raise HTTPException(status_code=409, detail=t("documents.err_convert_unsupported"))


class NoteCreate(BaseModel):
    note: str
    idempotency_key: str | None = None


class NoteUpdate(BaseModel):
    note: str
    idempotency_key: str | None = None


def _note_list_for(session_exec_result) -> list[dict]:
    """Filter active (non-deleted) note projections from a scalars result."""
    return [
        r.state | {"id": r.entity_id}
        for r in session_exec_result
        if not r.state.get("deleted")
    ]


@router.get("/{entity_id}/notes", dependencies=[require_permission("view_documents")], openapi_extra={"x-celerp-agent": True}, summary="List the notes written on a document, newest first.")
async def list_doc_notes(
    entity_id: str,
    company_id: str = Depends(get_current_company_id),
    session: AsyncSession = Depends(get_session),
) -> list[dict]:
    await _get_doc(session, company_id, entity_id)
    rows = (
        await session.execute(
            select(Projection).where(
                Projection.company_id == company_id,
                Projection.entity_type == "doc_note",
            )
        )
    ).scalars().all()
    notes = [r.state | {"id": r.entity_id} for r in rows if r.state.get("doc_id") == entity_id and not r.state.get("deleted")]
    notes.sort(key=lambda n: n.get("created_at") or "", reverse=True)
    return notes


@router.post("/{entity_id}/notes", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/docs", "x-celerp-agent-key": "idempotency_key"}, summary="Add a note to a document.")
async def add_doc_note(
    entity_id: str,
    payload: NoteCreate,
    company_id: str = Depends(get_current_company_id),
    _: None = require_permission("edit_documents"),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    await _get_doc(session, company_id, entity_id, for_update=True)
    if not payload.note.strip():
        raise HTTPException(status_code=422, detail=t("documents.err_note_empty"))
    note_id = f"note:{uuid.uuid4()}"
    entry = await emit_event(
        session, company_id=company_id, entity_id=note_id, entity_type="doc_note",
        event_type="doc.note_added",
        data={
            "doc_id": entity_id,
            "note_id": note_id,
            "note": payload.note.strip(),
            "author_id": str(user.id),
            "author_name": getattr(user, "name", None) or user.email,
            "created_at": datetime.now(timezone.utc).isoformat(),
        },
        actor_id=user.id, location_id=None, source="api",
        idempotency_key=payload.idempotency_key or str(uuid.uuid4()), metadata_={},
    )
    await session.commit()
    return {"event_id": entry.id, "id": note_id}


@router.patch("/{entity_id}/notes/{note_id}", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/docs", "x-celerp-agent-key": "idempotency_key"}, summary="Change the text of a note on a document.")
async def update_doc_note(
    entity_id: str,
    note_id: str,
    payload: NoteUpdate,
    company_id: str = Depends(get_current_company_id),
    _: None = require_permission("edit_documents"),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    await _get_doc(session, company_id, entity_id, for_update=True)
    row = await session.get(Projection, {"company_id": company_id, "entity_id": note_id})
    if row is None or row.entity_type != "doc_note" or row.state.get("doc_id") != entity_id:
        raise HTTPException(status_code=404, detail=t("documents.err_note_not_found"))
    entry = await emit_event(
        session, company_id=company_id, entity_id=note_id, entity_type="doc_note",
        event_type="doc.note_updated",
        data={"doc_id": entity_id, "note_id": note_id, "note": payload.note.strip(), "updated_at": datetime.now(timezone.utc).isoformat()},
        actor_id=user.id, location_id=None, source="api",
        idempotency_key=payload.idempotency_key or str(uuid.uuid4()), metadata_={},
    )
    await session.commit()
    return {"event_id": entry.id}


@router.delete("/{entity_id}/notes/{note_id}", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/docs"}, summary="Delete a note from a document.")
async def delete_doc_note(
    entity_id: str,
    note_id: str,
    company_id: str = Depends(get_current_company_id),
    _: None = require_permission("edit_documents"),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    await _get_doc(session, company_id, entity_id, for_update=True)
    row = await session.get(Projection, {"company_id": company_id, "entity_id": note_id})
    if row is None or row.entity_type != "doc_note" or row.state.get("doc_id") != entity_id:
        raise HTTPException(status_code=404, detail=t("documents.err_note_not_found"))
    entry = await emit_event(
        session, company_id=company_id, entity_id=note_id, entity_type="doc_note",
        event_type="doc.note_removed",
        data={"doc_id": entity_id, "note_id": note_id},
        actor_id=user.id, location_id=None, source="api",
        idempotency_key=str(uuid.uuid4()), metadata_={},
    )
    await session.commit()
    return {"event_id": entry.id}


@router.post("/import", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "idempotency_key", "x-celerp-agent-result-permissions": ["finalize_documents", "record_payments", "set_inventory_prices"]}, summary="Import one document record from another system.")
async def import_doc(
    body: DocImportRecord,
    company_id: str = Depends(get_current_company_id),
    _: None = require_permission("edit_documents"),
    __: None = require_permission("import_export_data"),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    # Raw import is a snapshot-create transport, not a lifecycle/event escape hatch.
    # Updates go through PATCH and state transitions through their dedicated endpoints.
    if body.event_type != "doc.created":
        raise HTTPException(status_code=422, detail=refusal(
            "doc_import.event_type_unsafe",
            f"Event type {body.event_type!r} is not import-safe",
            event_type=body.event_type,
        ))
    role, settings = await locked_authority(session, company_id, user.id, ("edit_documents", "import_export_data"))
    _assert_doc_import_permissions(settings, role, body.data)

    replay = await find_event_by_idempotency(session, company_id, body.idempotency_key)
    if replay is not None:
        refuse_reused_import_key(replay, event_type="doc.created", entity_id=body.entity_id, data=body.data)
        return {"event_id": replay.id, "id": replay.entity_id, "idempotency_hit": True}

    # Entity guard: one create event per document identity.
    existing = await session.get(Projection, {"company_id": company_id, "entity_id": body.entity_id})
    if existing is not None:
        status = existing.state.get("status", "unknown")
        raise HTTPException(
            status_code=409,
            detail=refusal(
                "doc_import.entity_exists",
                f"Document {body.entity_id} already exists (status: {status}). "
                f"Use PATCH to update or lifecycle endpoints to advance its state.",
                entity_id=body.entity_id, status=status,
            ),
        )

    from celerp_docs import import_service

    company = await session.get(Company, company_id)
    base_currency = company.settings.get("currency", "USD") if company else "USD"
    entry = await import_service.create_imported_doc(session, company_id, user, role, settings, body, base_currency,
                                                     post_ledger=True, origin="file_import")
    await session.commit()
    return {"event_id": entry.id, "id": entry.entity_id, "idempotency_hit": False}


def _assert_doc_import_permissions(settings: dict, role: str, data: dict) -> None:
    """Require the normal lifecycle permissions for snapshot state an import bypasses.

    ``import_export_data`` authorizes moving data, not issuing documents or recording
    payments.  Draft snapshots need only edit permission; non-draft/payment snapshots
    additionally require the same permissions as their normal product operations.
    """
    status = str(data.get("status") or "draft")
    if status != "draft" or data.get("finalized"):
        assert_role_permission(settings, role, "finalize_documents")
    amount_paid = to_float(data.get("amount_paid") or 0)
    if amount_paid > 0 or status in {"partial", "paid", "partially_received"}:
        assert_role_permission(settings, role, "record_payments")


# Lifecycle state is owned by dedicated document operations, and the type and
# number are established by the original create; import-upsert rewrites neither.
# import_treatment says how a new record is booked; an update cannot book it again.
_DOC_IMPORT_UPSERT_EXCLUDED = LIFECYCLE_OWNED_FIELDS | {"doc_type", "ref_id", "import_treatment"}


def _doc_import_fields_changed(state: dict, incoming: dict) -> dict[str, dict]:
    """Translate an imported snapshot into the canonical PATCH shape.

    Import-upsert may refresh editable document data, but cannot manufacture lifecycle
    transitions or replace the document's identity/type.  The normal ``patch_doc``
    implementation remains authoritative for draft/finalized edit rules, line validation,
    price permissions, dates and foreign-reservation checks.
    """
    return {
        key: {"old": state.get(key), "new": value}
        for key, value in incoming.items()
        if key not in _DOC_IMPORT_UPSERT_EXCLUDED and state.get(key) != value
    }


def import_digest(entity_id: str, data: dict) -> str:
    """The digest of one imported record as it was sent, recorded on its event so the key
    it came with names that record and no other."""
    return _request_digest("import", entity_id, None, data)


def refuse_reused_import_key(replay, *, event_type: str, entity_id: str, data: dict, batch: bool = False) -> None:
    """Refuse (409) an import whose key an earlier import used for another record, or for
    this record with other contents. An earlier import that recorded no digest is taken as
    the same record: nothing shows it differs. The single and batch imports of documents
    and lists all pass here; a batch row is pointed at its update toggle
    (doc_import.key_reused_update), a single import at editing the record
    (doc_import.key_reused)."""
    recorded = (replay.metadata_ or {}).get("request")
    if (replay.event_type == event_type and replay.entity_id == entity_id
            and recorded in (None, import_digest(entity_id, data))):
        return
    key, record = replay.idempotency_key, replay.entity_id
    if batch:
        raise HTTPException(status_code=409, detail=refusal(
            "doc_import.key_reused_update",
            f"Import key {key} was already used for {record} with other contents. To apply the change, "
            "import again with updating existing records turned on; to import a different record, give it a new key.",
            key=key, record=record))
    raise HTTPException(status_code=409, detail=refusal(
        "doc_import.key_reused",
        f"Import key {key} was already used for {record} with other contents. To change {record}, edit it; "
        "to import a different record, give it a new key.",
        key=key, record=record))


OPENING_BALANCES, RECORD_NOW = "opening_balances", "record_now"
IMPORT_TREATMENTS = (OPENING_BALANCES, RECORD_NOW)


def import_treatment(entity_id: str, data: dict, *, post_ledger: bool) -> str | None:
    """How an imported document's value enters the books (``import_treatment``): the
    opening balances already hold it (OPENING_BALANCES, nothing posts) or it is booked now
    through the entries the app posts for it (RECORD_NOW). A bill, or a purchase order
    with goods received on it, imported into live books must say which, and a treatment
    the app does not know is refused (422); an invoice or credit note is booked now unless
    it says otherwise, and a purchase order with nothing received posts nothing either
    way. A staged migration (no ``post_ledger``) posts what its reconciliation contract
    says, so it needs no choice. An issued vendor credit memo is refused unless the opening
    balances hold it: no entry books one from its snapshot. Kept for every issued document, also one
    whose entry books nothing, since the tax return reads from it whether these books issued it
    (auto_je.opening_held_ids). None for a document not issued, or in a staged migration."""
    from celerp.services import auto_je

    given = data.get("import_treatment")
    number = str(data.get("doc_number") or data.get("ref_id") or entity_id.removeprefix("doc:"))
    if given is not None and given not in IMPORT_TREATMENTS:
        raise HTTPException(status_code=422, detail=refusal(
            "doc_import.treatment_unknown",
            f"Document {number} gives import_treatment {given!r}. Use opening_balances (Already in my opening "
            "balances) or record_now (Record it now), or leave it out.", number=number, given=str(given)))
    if (post_ledger and given in (None, RECORD_NOW) and data.get("doc_type") == "debit_note"
            and str(data.get("status") or "draft") not in UNISSUED_STATUSES):
        # No entry books an issued vendor credit memo from its import snapshot, so recording one now would
        # store it as issued with nothing in the books.
        raise HTTPException(status_code=422, detail=catalog_refusal("doc_import.debit_note_issued", number=number))
    if not post_ledger or str(data.get("status") or "draft") in UNISSUED_STATUSES:
        return None
    kind = auto_je.imported_issue_kind(data)
    received = any(_received_quantity(x) > 0 for x in data.get("received_items") or [])
    if given is None and (kind == "bill" or (kind == "purchase_order" and received)):
        raise HTTPException(status_code=422, detail=refusal(
            "doc_import.treatment_required",
            f"Document {number} was not imported because it does not say how it enters the books. Import it "
            "again and choose \"Already in my opening balances\" or \"Record it now\" for it on the review "
            "screen, or first set an opening balance date in Company Details so the choice is made from the "
            "document's date.",
            number=number))
    return given or RECORD_NOW


def _received_quantity(x: dict) -> float:
    try:
        return float(x.get("quantity_received") or 0)
    except (TypeError, ValueError):
        return 0.0


def _import_metadata(source_ts: str | None, data: dict, *, post_ledger: bool, request: str,
                     treatment: str | None = None) -> dict:
    """Ledger metadata of a raw snapshot import, recording that it came through import, the
    digest of the record as sent (import_digest), the treatment it was imported with
    (auto_je.IMPORT_TREATMENT) and, for a purchase order or bill whose value the opening
    balances hold, that they hold it (auto_je.IMPORTED_OPENING)."""
    from celerp.services import auto_je

    meta: dict = {auto_je.IMPORTED_SNAPSHOT: True, "request": request}
    if treatment:
        meta[auto_je.IMPORT_TREATMENT] = treatment
    if (post_ledger and treatment == OPENING_BALANCES
            and auto_je.imported_issue_kind(data) in ("purchase_order", "bill")):
        meta[auto_je.IMPORTED_OPENING] = True
    if source_ts:
        meta["source_ts"] = source_ts
    return meta


def imported_booked_now(data: dict) -> tuple[dict, list[dict]]:
    """An issued purchase order or bill booked now (RECORD_NOW) as it enters the books, and
    the goods its snapshot says were received: a bill is finalized, since it was issued,
    and the goods are taken off the snapshot so the receipt that brings them in records
    them (imported_receipt). Goods the snapshot marks as already held in a lot
    (``lot_quantity_added``, as imported_opening_snapshot marks them) are refused (422):
    the receipt would bring them in a second time, so only the opening balances can hold
    them."""
    from celerp.services import auto_je

    received = list(data.get("received_items") or [])
    held = next((x for x in received if "lot_quantity_added" in x), None)
    if held is not None:
        number = str(data.get("doc_number") or data.get("ref_id") or "")
        lot = str(held.get("sku") or held.get("item_id") or "")
        raise HTTPException(status_code=422, detail=refusal(
            "doc_import.record_now_goods_held",
            f"Document {number} says goods received on it are already in stock in lot {lot}. Record "
            "it now brings its goods into stock, so they would be counted twice. Import it as Already "
            "in my opening balances, or remove what the lot holds from its received goods, then import "
            "it again.", number=number, lot=lot))
    data = {k: v for k, v in data.items() if k not in ("received_items", "received_item_ids")}
    data["line_items"] = [{k: v for k, v in li.items() if k != "quantity_received"}
                          for li in data.get("line_items") or []]
    if auto_je.imported_issue_kind(data) == "bill":
        data["finalized"] = True
    return data, received


def imported_receipt(entity_id: str, data: dict, received: list[dict], key: str) -> ReceiveBody:
    """The receipt of the goods an imported document booked now says were received, keyed
    off the import's own key so it is written once with it."""
    number = str(data.get("doc_number") or data.get("ref_id") or entity_id.removeprefix("doc:"))
    try:
        items = [ReceivedItem.model_validate({k: v for k, v in x.items() if k in ReceivedItem.model_fields})
                 for x in received]
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=catalog_refusal(
            "doc_import.received_invalid", number=number, problem=validation_refusal(exc.errors()))) from exc
    return ReceiveBody(location_id=str(data.get("location_id") or ""), received_items=items,
                       idempotency_key=f"{key}:receipt")


async def imported_opening_snapshot(session: AsyncSession, company_id, data: dict) -> dict:
    """An imported issued document as it enters the books. An invoice, credit note or bill is finalized,
    since it was issued, so finalizing it again books nothing a second time (a purchase
    order is finalized by converting it to a bill, which books only what the opening
    balances do not hold). A purchase order or bill also has each stock line it received
    marked with what that line holds in the lot it names, as a receipt marks what it added,
    so a return takes the goods back off that lot. A snapshot not issued is returned as it is."""
    from celerp.services import auto_je

    kind = auto_je.imported_issue_kind(data)
    if kind in ("invoice", "credit_note", "bill") and not data.get("finalized"):
        data = {**data, "finalized": True}
    if kind not in ("purchase_order", "bill"):
        return data
    marked, unpriced = await mark_received_goods(session, company_id, data)
    if unpriced:
        raise _unpriced_receipt(unpriced[0], data)
    return marked


async def mark_received_goods(session: AsyncSession, company_id, data: dict) -> tuple[dict, list[str]]:
    """The document with each stock line received on it that has no receipt record marked
    with what it holds in the lot it names (imported_opening_snapshot), and the goods no
    line of the document prices. Those are left unmarked: what they cost is not known, so
    no return can take them back off their lot."""
    received = list(data.get("received_items") or [])
    lines = data.get("line_items") or []
    marked = False
    unpriced: list[str] = []
    so_far: dict[int, Decimal] = {}  # purchase units of each line received ahead of an entry
    for n, x in enumerate(received):
        quantity = float(x.get("quantity_received") or 0)
        lot_state: dict = {}
        if x.get("item_id"):
            lot = await session.get(Projection, {"company_id": company_id, "entity_id": x["item_id"]})
            lot_state = (lot.state if lot else None) or {}
        # The record keeps the received lot's SKU, so a line keyed by SKU alone is matched to it
        # wherever the record is read later.
        sku = x.get("sku") or lot_state.get("sku")
        line_index = received_line_index(lines, {**x, "sku": sku})
        before = so_far.get(line_index, Decimal(0)) if line_index is not None else Decimal(0)
        if line_index is not None:
            so_far[line_index] = sum_quantities((before, x.get("quantity_received")))
        if (not x.get("item_id") or (x.get("receive_as") or "stock") != "stock"
                or "lot_quantity_added" in x or quantity <= 0):
            continue
        if line_index is None:
            unpriced.append(str(sku or x["item_id"]))
            continue
        stock_qty = quantity * float(lot_state.get("purchase_conversion_factor") or 1)
        it = ReceivedItem(po_line_index=line_index, item_id=x["item_id"], sku=sku,
                          quantity_received=quantity, receive_as="stock")
        cost = await _received_goods_cost(session, company_id, data, it, stock_qty, before)
        if cost is None:
            unpriced.append(str(sku or x["item_id"]))
            continue
        received[n] = {**x, **({"sku": sku} if sku else {}), "lot_quantity_added": stock_qty, "lot_cost_added": cost}
        marked = True
    return ({**data, "received_items": received} if marked else data), unpriced


async def _import_auto_je(session: AsyncSession, company_id, user, role: str, settings: dict, entity_id: str,
                          data: dict, received: list[dict], *, key: str, base_currency: str = "USD") -> None:
    """Book an imported issued document now (RECORD_NOW), through the entries the app posts
    for it: an invoice its total and a credit note its total back, at the document's date;
    a bill its recognition (auto_je.create_for_bill_conversion); and the goods received on a
    purchase order or bill through the receipt (record_receipt), which books a purchase
    order's goods (Dr the lot's account / Cr payables). What the snapshot says was already
    paid (refunded, on a credit note) comes off the receivable or payable against retained
    earnings (auto_je.create_for_imported_paid), so it holds what the imported documents
    leave open. No payment is synthesized from snapshot totals: its bank account and
    settlement date/rate are separate facts the snapshot cannot supply. A document the
    opening balances hold (OPENING_BALANCES) is not booked here at all.
    """
    from celerp.services import auto_je

    kind = auto_je.imported_issue_kind(data)
    if kind == "invoice":
        await auto_je.create_for_doc_finalized(
            session, company_id=company_id, user_id=user.id, doc_id=entity_id,
            doc=data, base_currency=base_currency,
        )
    elif kind == "credit_note":
        await auto_je.create_for_credit_note_finalized(
            session, company_id=company_id, user_id=user.id, doc_id=entity_id,
            doc=data, base_currency=base_currency,
        )
    elif kind == "bill":
        await auto_je.create_for_bill_conversion(
            session, company_id=company_id, user_id=user.id, doc_id=entity_id,
            doc=data, base_currency=base_currency,
        )
    if kind in ("purchase_order", "bill") and received:
        row = await _get_doc(session, company_id, entity_id, for_update=True)
        payload = imported_receipt(entity_id, data, received, key)
        receipt_key, digest = _operation("receive", entity_id, payload)
        await record_receipt(session, company_id, row, payload, receipt_key, digest,
                             role=role, settings=settings, user=user)
    if kind is not None:
        await auto_je.create_for_imported_paid(
            session, company_id=company_id, user_id=user.id, doc_id=entity_id,
            doc=data, base_currency=base_currency,
        )


@router.post("/import/batch", response_model=BatchImportResult, openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/docs/import", "x-celerp-agent-key": "records[].idempotency_key", "x-celerp-agent-selection": "records", "x-celerp-agent-result-permissions": ["finalize_documents", "record_payments", "set_inventory_prices", "set_sales_doc_prices", "view_contacts", "view_inventory_costs"]}, summary="Import a batch of documents from another system.")
async def batch_import_docs(
    body: DocBatchImportRequest,
    company_id: str = Depends(get_current_company_id),
    _: None = require_permission("edit_documents"),
    __: None = require_permission("import_export_data"),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    auth: AuthContext = Depends(get_auth_context),
) -> BatchImportResult:
    from celerp_docs import import_service

    if (peer := await peer_batch(auth, session, body.records)) is not None:
        return BatchImportResult(**peer)
    role, settings = await locked_authority(session, company_id, user.id, ("edit_documents", "import_export_data"))
    outcome = await import_service.import_doc_records(
        session, company_id, user, role, settings, body.records, origin="file_import", upsert=body.upsert,
        fund_choices=body.fund_choices,
    )
    await session.commit()
    return BatchImportResult(**outcome.route_counts())


# ---------------------------------------------------------------------------
# CSV export
# ---------------------------------------------------------------------------


_DOC_EXPORT_COLS = ["entity_id", "doc_number", "doc_type", "contact_name", "issue_date", "due_date", "total", "amount_outstanding", "status"]


@router.get("/export/csv", dependencies=[require_permission("view_documents"), require_permission("import_export_data")], openapi_extra={"x-celerp-agent": True, "x-celerp-agent-result-permissions": ["view_inventory_costs"], "x-celerp-agent-download": "/docs/export/csv"}, summary="Download the document list as a CSV file, with the same filters as the list.")
async def export_docs_csv(
    filters: DocListFilters = Depends(),
    cols: str | None = None,
    company_id: str = Depends(get_current_company_id),
    role: str = Depends(get_current_role),
    settings: dict = Depends(get_current_company_settings),
    session: AsyncSession = Depends(get_session),
) -> StreamingResponse:
    """The document list as CSV: the same filters, order and displayed values as the index, every
    matching row (no page), and the columns the screen asked for via ``cols``."""
    out_cols = resolve_export_cols(cols, _DOC_EXPORT_COLS, _DOC_EXPORT_COLS)
    tz = await _company_tz(session, company_id)
    base_where, keep = await _doc_list_filter(session, company_id, filters, tz)
    order_by = _doc_sql_order(_doc_sort_field(filters), filters.dir == "desc", tz)
    # Read only the state keys the exported columns and the row filters need, never whole documents.
    fields = {c for c in out_cols if c not in ("entity_id", "contact_name")} | (set(_DOC_FILTER_KEYS) if keep else set())
    keys = sorted(fields | {k for field in fields for k in DOC_FIELD_FALLBACKS.get(field, ())})

    async def _rows():
        stmt = (
            select(Projection.entity_id, party_name_sql(), _doc_issue_date(tz), *(Projection.state[k] for k in keys))
            .where(*base_where)
            .order_by(*order_by)
            .execution_options(yield_per=500)
        )
        result = await session.stream(stmt)
        try:
            async for entity_id, contact_name, issue_date, *values in result:
                state = {k: v for k, v in zip(keys, values) if v is not None}
                if not state.get("issue_date") and issue_date:
                    state["issue_date"] = issue_date
                row = _doc_display(state | {"contact_name": contact_name})
                if keep is None or keep(row):
                    yield shown_state(row, settings, role) | {"entity_id": entity_id}
        finally:
            await result.close()

    return StreamingResponse(
        csv_stream(out_cols, _rows()),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=documents.csv"},
    )


# ---------------------------------------------------------------------------
# List routes (formerly list_routes.py) - merged here to eliminate WET copy
# ---------------------------------------------------------------------------

lists_router = APIRouter(dependencies=[Depends(get_current_user)])


class ListCreatePayload(BaseModel):
    list_type: str | None = None
    ref_id: str | None = None
    issue_date: str | None = None
    contact_id: str | None = None
    contact_name: str | None = None
    line_items: list[dict] = Field(default_factory=list)
    subtotal: FiniteFloat = 0
    discount: FiniteFloat = 0
    discount_type: str = "flat"
    tax: FiniteFloat = 0
    total: FiniteFloat = 0
    currency: str | None = None
    notes: str | None = None
    status: Literal["draft"] = "draft"
    share_token: str | None = None
    # Shipment fields (list_type="shipping_doc"): one shipment record feeds both the
    # Delivery Note and Commercial Invoice printouts. Declared - not extra="allow" -
    # so the shipment contract is visible and the closed-set fields validate.
    contact_shipping_address: str | None = None
    shipping_attn: str | None = None
    carrier: str | None = None
    tracking: str | None = None
    incoterms: str | None = None
    package_count: int | None = None
    gross_weight: str | None = None
    reason_for_export: str | None = None
    country_of_export: str | None = None
    country_of_destination: str | None = None
    importer: str | None = None
    source_docs: list[str] | None = None  # invoices/memos this shipment ships
    idempotency_key: str | None = None
    model_config = {"extra": "allow"}

    _state_fields = model_validator(mode="before")(_doc_state_payload)
    _no_lifecycle_state = model_validator(mode="before")(_reject_lifecycle_fields)
    _draft_only = field_validator("status", mode="before")(_created_as_draft)

    @model_validator(mode="after")
    def _validate_shipment_enums(self) -> "ListCreatePayload":
        _validate_shipment_values({"incoterms": self.incoterms,
                                   "reason_for_export": self.reason_for_export})
        return self


ListPatch = DocPatch


ListVoidBody = DocVoidBody


class ListConvertBody(BaseModel):
    target_type: str  # invoice or memo


ListImportRecord = DocImportRecord
ListBatchImportRequest = DocBatchImportRequest


async def _get_list(session: AsyncSession, company_id, entity_id: str) -> Projection:
    row = await session.get(Projection, {"company_id": company_id, "entity_id": entity_id})
    if row is None or row.entity_type != "list":
        raise HTTPException(status_code=404, detail=t("documents.list_not_found"))
    return row


async def _get_list_for_update(session: AsyncSession, company_id, entity_id: str) -> Projection:
    """Load a list row under a write lock (SELECT ... FOR UPDATE) so a read-modify-write over its
    line_items is serialized against concurrent writers. Scan check-off and counting read the whole
    array, mutate it in Python, and write it back; two writers off the same read would lose one
    update. The lock makes the second writer block until the first commits, then re-read the
    committed array. populate_existing forces the locking SELECT even if the row is already in the
    session's identity map. The company lock comes first, as for documents."""
    row = (await lock_projections(session, company_id, [entity_id])).get(entity_id)
    if row is None or row.entity_type != "list":
        raise HTTPException(status_code=404, detail=t("documents.list_not_found"))
    return row


async def _emit_list(session, company_id, entity_id, event_type, data, user, idem_key=None, meta=None,
                     *, origin: str | None = None, fund_grant=None):
    return await emit_event(
        session, origin=origin, fund_grant=fund_grant, company_id=company_id, entity_id=entity_id, entity_type="list",
        event_type=event_type, data=data, actor_id=user.id, location_id=None,
        source="api", idempotency_key=idem_key or str(uuid.uuid4()), metadata_=meta or {},
    )


def _list_base_where(company_id) -> list:
    """The company-scoped list projection selector shared by every list read."""
    return [Projection.company_id == company_id, Projection.entity_type == "list"]


def _list_sort_date(tz: str):
    """The list's effective sort/window date: its issue_date, else the business day it was
    created in the company timezone ``tz`` (``_created_business_day``), else its legacy ``date``,
    each cut to YYYY-MM-DD. Written once and reused by the index ORDER BY, the index
    date_from/date_to bounds, the page and the export."""
    issue = _func.nullif(_func.substr(Projection.state["issue_date"].as_string(), 1, 10), "")
    date = _func.nullif(_func.substr(Projection.state["date"].as_string(), 1, 10), "")
    return _func.coalesce(issue, _created_business_day(tz), date)


async def _fill_list_issue_date(session: AsyncSession, company_id, entity_id: str, state: dict) -> dict:
    """``state`` with the list's issue_date filled in when it has none (a list made before lists
    stored one): the date the index shows and windows it by (``_list_sort_date``), so a list's
    page and its row in the index always agree. Nothing is written."""
    if state.get("issue_date"):
        return state
    effective = (await session.execute(
        select(_list_sort_date(await _company_tz(session, company_id)))
        .where(*_list_base_where(company_id), Projection.entity_id == entity_id)
    )).scalar_one_or_none()
    return state | {"issue_date": effective} if effective else state


def _list_customer():
    """The customer a list shows. The index rows, the search and the CSV export all read this one expression."""
    return _func.nullif(Projection.state["contact_name"].as_string(), "")


def _list_converted(target_type: str | None = None) -> list:
    """A list closed by converting it, optionally into ``target_type``. Reopening a list clears
    its result, so a reopened list is no longer converted even though it still names the
    document it was once converted to. Shared by the converted cards and the filter they open."""
    where = [Projection.state["status"].as_string() == CLOSED, Projection.state["result"].as_string() == "converted"]
    if target_type:
        where.append(Projection.state["converted_to_type"].as_string() == target_type)
    return where


def _list_search_where(q: str):
    """SQL predicate for the free-text list search over the reference, the shown customer and
    the contact id. A % or _ in the search is matched as itself, not as a wildcard."""
    ql = q.lower()
    return _sa.or_(
        _func.lower(Projection.state["ref_id"].as_string()).contains(ql, autoescape=True),
        _func.lower(_list_customer()).contains(ql, autoescape=True),
        _func.lower(Projection.state["contact_id"].as_string()).contains(ql, autoescape=True),
    )


@dataclass
class ListIndexFilters:
    """Every filter the list index accepts, as one query-parameter dependency shared with its CSV
    export so both narrow the same way."""

    list_type: str | None = None
    status: str | None = None
    exclude_status: str | None = None
    date_from: str | None = None
    date_to: str | None = None
    q: str | None = None
    all_issued: bool = False
    converted_to_type: str | None = None


def _list_index_where(company_id, f: ListIndexFilters, sort_date) -> list:
    """The index's full WHERE for ``f`` (company scope included); ``sort_date`` is the
    ``_list_sort_date`` expression the caller also orders by."""
    base_where = _list_base_where(company_id)
    if f.list_type:
        base_where.append(Projection.state["list_type"].as_string() == f.list_type)
    if f.all_issued:
        base_where.append(Projection.state["status"].as_string().notin_((DRAFT, VOID)))
    elif f.status:
        base_where.append(Projection.state["status"].as_string() == f.status)
    if f.exclude_status:
        base_where.append(Projection.state["status"].as_string() != f.exclude_status)
    if f.converted_to_type:
        base_where.extend(_list_converted(f.converted_to_type))
    if f.date_from:
        base_where.append(sort_date >= f.date_from)
    if f.date_to:
        base_where.append(sort_date <= f.date_to)
    if f.q:
        base_where.append(_list_search_where(f.q))
    return base_where


# The state fields, besides status and list_type, that status_key reads to name a list's status.
_LIST_STATUS_KEY_FIELDS = ("result", "sent_at", "accepted_at")


def _list_columns(sort_date) -> dict:
    """Every header value the index shows and the CSV exports, by column name, as one set of
    SQL expressions, so a row on screen and its CSV line carry the same values. ``date`` is
    ``sort_date``, the date the index orders and windows by."""
    return {
        "id": Projection.entity_id,
        "ref_id": Projection.state["ref_id"].as_string(),
        "list_type": Projection.state["list_type"].as_string(),
        "customer": _list_customer(),
        "date": sort_date,
        "total": Projection.state["total"].as_string(),
        "status": Projection.state["status"].as_string(),
    }


def _list_weight(lines: list, state: dict, items: dict, unit_map: dict) -> dict:
    """A list's weight total for its row in the index, by the print's rule: each line's weight
    comes from its item (``issued_item``, else the item as it is now) through
    ``resolve_line_measures``; a line with no item keeps its own weight and unit. The total is
    ``shared_unit_total`` of those. ``lines`` are (line, count) pairs of equal lines. A line
    whose stored measures are not numbers has no known weight, so the list has no total."""
    measures = []
    for line, count in lines:
        item = issued_item(line, state) or items.get(line.get("item_id"))
        if item is None:
            weight, unit = line.get("weight"), line.get("weight_unit")
        else:
            try:
                _, weight, unit, _, _ = resolve_line_measures(line, unit_map=unit_map, item_meta=item_measure_meta(item, unit_map))
            except (TypeError, ValueError):
                weight, unit = None, None
        try:
            weight = float(weight) * count if weight not in (None, "") else None
        except (TypeError, ValueError):
            weight = None
        measures.append((weight, unit))
    total = shared_unit_total(measures)
    return {"total_weight": total[0] if total else None, "weight_unit": total[1] if total else None,
            "has_weight": any(w not in (None, 0) for w, _ in measures)}


@lists_router.get("", dependencies=[require_permission("view_documents")], openapi_extra={"x-celerp-agent": True}, summary="Find lists, such as stock transfers, audits, write-offs and pick lists, by type, status, text or date.")
async def list_lists(
    filters: ListIndexFilters = Depends(),
    limit: int | None = None,
    offset: int = 0,
    company_id: str = Depends(get_current_company_id),
    session: AsyncSession = Depends(get_session),
) -> dict:
    sort_date = _list_sort_date(await _company_tz(session, company_id))
    base_where = _list_index_where(company_id, filters, sort_date)

    total = (await session.execute(
        select(_func.count()).select_from(Projection).where(*base_where))).scalar_one()
    # The index table needs only the header fields plus a line count and total weight; it never shows
    # individual lines. Push the count and weight sum into SQL and select the header columns alone, so
    # a list with thousands of lines never drags its whole line_items array back into Python here.
    item_count = _func.coalesce(_func.json_array_length(Projection.state["line_items"]), 0)
    # Only the line fields the weight rule reads (_list_weight), equal lines folded into one with
    # their count, so the page reads a handful of small values per list.
    weight_lines = _sa.literal_column(
        "(SELECT json_agg(json_build_array(lw.line, lw.n)) FROM ("
        "SELECT jsonb_build_object('item_id', COALESCE(elem ->> 'item_id', elem ->> 'entity_id'), "
        "'quantity', elem -> 'quantity', 'unit', elem -> 'unit', 'sell_by', elem -> 'sell_by', "
        "'weight', elem -> 'weight', 'weight_unit', elem -> 'weight_unit', "
        "'from_location_id', elem -> 'from_location_id', "
        f"'{ITEM_AT_ISSUE}', elem -> '{ITEM_AT_ISSUE}') AS line, COUNT(*) AS n "
        "FROM json_array_elements(projections.state -> 'line_items') AS elem GROUP BY 1) AS lw)",
        type_=_sa.JSON,
    )
    columns = _list_columns(sort_date)
    list_q = (
        select(
            *(expr.label(name) for name, expr in columns.items()),
            item_count.label("item_count"),
            weight_lines.label("weight_lines"),
            Projection.state["customs_saved"].as_boolean().label("customs_saved"),
            # What status_key reads beyond the columns above; only the page's rows carry them, the CSV never does.
            *(Projection.state[key].as_string().label(key)
              for key in (*_LIST_STATUS_KEY_FIELDS, "location_id", "to_location_id")),
        )
        .where(*base_where)
        # Descending newest-first with the unique entity_id tiebreak so equal-date rows have a
        # total order and OFFSET pagination never skips or duplicates a boundary row.
        .order_by(sort_date.desc(), Projection.entity_id.desc())
        .offset(offset)
    )
    if limit is not None:
        list_q = list_q.limit(limit)
    rows = (await session.execute(list_q)).all()
    lines = [line for r in rows for line, _ in (r.weight_lines or [])]
    items = await _page_item_meta(session, company_id, lines) if lines else {}
    unit_map = build_unit_map(await read_company_units(session, company_id)) if items else {}

    stock_rows = any(r.list_type in LIST_TYPES_WITHOUT_CUSTOMER for r in rows)
    names = await _location_names(session, company_id) if stock_rows else {}

    def _places(r) -> dict:
        """Where a stock list's goods are, or left, and where a transfer takes them, by name."""
        if r.list_type not in LIST_TYPES_WITHOUT_CUSTOMER:
            return {}
        origins = goods_locations({"location_id": r.location_id, "result": r.result}, [line for line, _ in r.weight_lines or []], items)
        return _named_places(names, origins, r.to_location_id)

    out = [{
        **{name: getattr(r, name) for name in columns},
        **_places(r),
        "item_count": r.item_count,
        **_list_weight(r.weight_lines or [], {"status": r.status, "customs_saved": r.customs_saved},
                       items, unit_map),
        # The label the list's page shows (Issued, Sent, In transit, ...); status stays the raw
        # lifecycle value the filters and status cards use.
        "status_label": status_key({"status": r.status, "list_type": r.list_type,
                                    **{key: getattr(r, key) for key in _LIST_STATUS_KEY_FIELDS}}),
    } for r in rows]
    return {"items": out, "total": total}


@lists_router.get("/numbered", dependencies=[require_permission("view_documents")], openapi_extra={"x-celerp-agent": True}, summary="Find the lists that carry exactly one list number.")
async def lists_numbered(
    number: str = Query(min_length=1),
    company_id: str = Depends(get_current_company_id),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """The ids of the lists numbered exactly ``number``."""
    return {"ids": await _ids_numbered(session, company_id, "list", number)}


@lists_router.get("/summary", dependencies=[require_permission("view_documents")], openapi_extra={"x-celerp-agent": True}, summary="Count the lists in each status for the same filters as the list index.")
async def get_list_summary(
    filters: ListIndexFilters = Depends(),
    company_id: str = Depends(get_current_company_id),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Status counts for the lists page, over the same type, search and date window as list_lists
    so the cards count the rows the page shows. The status filters are ignored: the cards split
    the filtered set by status. draft_count is never date-windowed, because the drafts view the
    card opens is not."""
    from celerp.services import auto_je

    sort_date = _list_sort_date(await _company_tz(session, company_id))
    unsplit = _dc_replace(filters, status=None, exclude_status=None, all_issued=False, converted_to_type=None)
    base_where = _list_index_where(company_id, unsplit, sort_date)
    status_expr = _func.coalesce(Projection.state["status"].as_string(), "")
    # One grouped pass over the projection: a bounded histogram (one row per status), with the
    # value sum carried per group so total_value is derived without a second scan. total is text
    # in the json state, so read the ->> output as a number - never a jsonb cast.
    total_num = _sql_number(Projection.state["total"].as_string())
    grouped = (await session.execute(
        select(status_expr,
               _func.count(),
               _func.coalesce(_func.sum(total_num), 0))
        .where(*base_where)
        .group_by(status_expr)
    )).all()
    count_by_status: dict[str, int] = {}
    total_count = 0
    values = []
    for st, n, value_sum in grouped:
        count_by_status[st] = n
        total_count += n
        if st != VOID:
            values.append(value_sum)
    all_issued_count = sum(v for k, v in count_by_status.items() if k not in (DRAFT, VOID))
    draft_count = (await session.execute(
        select(_func.count()).select_from(Projection)
        .where(*_list_index_where(company_id, _dc_replace(unsplit, status=DRAFT, date_from=None, date_to=None), sort_date))
    )).scalar_one()

    # Converted outcomes: closed lists whose result is a conversion, split by target type.
    converted_where = base_where + _list_converted()
    ctt_expr = Projection.state["converted_to_type"].as_string()
    converted_rows = (await session.execute(
        select(ctt_expr, _func.count())
        .where(*converted_where)
        .group_by(ctt_expr)
    )).all()
    converted_by_type = {ctt: n for ctt, n in converted_rows}
    return {
        "total_count": total_count,
        "draft_count": draft_count,
        "all_issued_count": all_issued_count,
        "total_value": money_text(money_total(values), await auto_je.company_currency(session, company_id)),
        "converted_to_memo_count": converted_by_type.get("memo", 0),
        "converted_to_invoice_count": converted_by_type.get("invoice", 0),
        "count_by_status": count_by_status,
    }


_LIST_EXPORT_COLS = ["id", "ref_id", "list_type", "customer", "date", "total", "status"]


@lists_router.get("/export/csv", dependencies=[require_permission("view_documents"), require_permission("import_export_data")], openapi_extra={"x-celerp-agent": True, "x-celerp-agent-result-permissions": ["view_inventory_costs"], "x-celerp-agent-download": "/lists/export/csv"}, summary="Download the list index as a CSV file, with the same filters as the index.")
async def export_lists_csv(
    filters: ListIndexFilters = Depends(),
    cols: str | None = None,
    company_id: str = Depends(get_current_company_id),
    role: str = Depends(get_current_role),
    settings: dict = Depends(get_current_company_settings),
    session: AsyncSession = Depends(get_session),
) -> StreamingResponse:
    """The list index as CSV: the index's filters and order, every matching row (no page), and the
    columns the screen asked for via ``cols``."""
    out_cols = resolve_export_cols(cols, _LIST_EXPORT_COLS, _LIST_EXPORT_COLS)
    sort_date = _list_sort_date(await _company_tz(session, company_id))
    base_where = _list_index_where(company_id, filters, sort_date)
    # Select only the exported columns, from the same expressions the index rows use, so a list's
    # whole line_items array is never deserialized just to write its row.
    columns = _list_columns(sort_date)
    col_exprs = [columns[c].label(c) for c in out_cols]

    async def _rows():
        stmt = (
            select(*col_exprs)
            .where(*base_where)
            .order_by(sort_date.desc(), Projection.entity_id.desc())
            .execution_options(yield_per=500)
        )
        result = await session.stream(stmt)
        try:
            async for r in result:
                yield shown_state({c: getattr(r, c) for c in out_cols}, settings, role)
        finally:
            await result.close()

    return StreamingResponse(
        csv_stream(out_cols, _rows()),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=lists.csv"},
    )


@lists_router.get("/{entity_id}", dependencies=[require_permission("view_documents")], openapi_extra={"x-celerp-agent": True, "x-celerp-agent-result-permissions": ["view_inventory_costs"]}, summary="Read one list in full, with its lines, status and dates.")
async def get_list(
    entity_id: str,
    company_id: str = Depends(get_current_company_id),
    role: str = Depends(get_current_role),
    settings: dict = Depends(get_current_company_settings),
    session: AsyncSession = Depends(get_session),
) -> dict:
    row = await _get_list(session, company_id, entity_id)
    state = await _fill_list_issue_date(session, company_id, entity_id, row.state)
    places = _named_places(
        await _location_names(session, company_id), await _list_goods_locations(session, company_id, entity_id, state),
        state.get("to_location_id")) if state.get("list_type") in LIST_TYPES_WITHOUT_CUSTOMER else {}
    places |= await _source_doc_numbers(session, company_id, state)
    return shown_state(state, settings, role) | places | {"id": row.entity_id, "version": row.version,
                    "line_holds": await _line_holds(session, company_id, entity_id),
                    "document_language": document_language(state, await _doc_contact_state(session, company_id, state),
                                                           settings)}


_PAGE_LIMIT_MAX = 100


def _page_bounds(offset: str, limit: str) -> tuple[int, int]:
    """Validate the page window at the function level (never by hiding controls): offset must be a
    non-negative integer, limit a positive integer hard-capped at 100. Returns the effective values."""
    try:
        off = int(offset)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail=t("documents.err_offset_must_integer"))
    if off < 0:
        raise HTTPException(status_code=400, detail=t("documents.err_offset_must_zero_greater"))
    try:
        lim = int(limit)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail=t("documents.err_limit_must_integer"))
    if lim <= 0:
        raise HTTPException(status_code=400, detail=t("documents.err_limit_must_greater_than_zero"))
    return off, min(lim, _PAGE_LIMIT_MAX)


@lists_router.get("/{entity_id}/page", dependencies=[require_permission("view_documents")], openapi_extra={"x-celerp-agent": True, "x-celerp-agent-result-permissions": ["view_inventory_costs"]}, summary="Read one list with one page of its lines, for long lists.")
async def get_list_page(
    entity_id: str,
    offset: str = "0",
    limit: str = str(_PAGE_LIMIT_MAX),
    company_id: str = Depends(get_current_company_id),
    role: str = Depends(get_current_role),
    settings: dict = Depends(get_current_company_settings),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """The list header (stored state without line_items), one bounded page of line_items, the total,
    and enriched item metadata for exactly the page's ids. Everything is read in bounded SQL: the
    header is `state - line_items` (never the whole document row), the total is json_array_length, the
    window is a positional json subscript over generate_series, and item_meta joins the page's catalog
    items only. The detail view renders the page and enriches it from this one call, so a large list
    is never expanded into Python and no follow-up metadata round-trip is needed."""
    off, lim = _page_bounds(offset, limit)
    # Header, version and total in ONE bounded read: the header is the stored state with line_items
    # stripped in SQL, so the whole line array is never dragged back into Python on a page request.
    head = (await session.execute(
        text("SELECT state::jsonb - 'line_items' AS header, version, "
             "COALESCE(json_array_length(state -> 'line_items'), 0) AS total "
             "FROM projections "
             "WHERE company_id = :cid AND entity_id = :eid AND entity_type = 'list'"),
        {"cid": str(company_id), "eid": entity_id},
    )).first()
    if head is None:
        raise HTTPException(status_code=404, detail=t("documents.list_not_found"))
    total = head.total
    window = (await session.execute(
        text("""
            SELECT (state -> 'line_items') -> gs AS item
            FROM projections, generate_series(CAST(:lo AS integer), CAST(:hi AS integer)) AS gs
            WHERE company_id = :cid AND entity_id = :eid
            ORDER BY gs
        """),
        {"lo": off, "hi": off + lim - 1, "cid": str(company_id), "eid": entity_id},
    )).all()
    items = [r.item for r in window if r.item is not None]
    header = await _fill_list_issue_date(session, company_id, entity_id, shown_state(head.header or {}, settings, role))
    header["id"] = entity_id
    header["version"] = head.version
    header |= await _source_doc_numbers(session, company_id, header)
    item_meta = await _page_item_meta(session, company_id, items)
    for li in items:
        saved = issued_item(li, header)
        eid = li.get("item_id") or li.get("entity_id")
        if saved is not None and eid:
            item_meta[eid] = {**item_meta.get(eid, {}), **saved, "id": eid}
    return {"list": header, "items": items, "total": total, "version": head.version,
            "item_meta": item_meta, "line_holds": await _line_holds(session, company_id, entity_id),
            "goods_locations": await _list_goods_locations(session, company_id, entity_id, header)}


async def _location_names(session: AsyncSession, company_id) -> dict[str, str]:
    return {str(loc_id): name for loc_id, name in (await session.execute(
        select(Location.id, Location.name).where(Location.company_id == company_id))).all()}


def _named_places(names: dict[str, str], origins: list[str], to_location_id: str | None) -> dict:
    """Where a stock list's goods are, or left, and where a transfer takes them, by name."""
    return {"from_location": ", ".join(names[o] for o in origins if o in names) or None,
            "to_location": names.get(to_location_id)}


async def _list_goods_locations(session: AsyncSession, company_id, entity_id: str, header: dict) -> list[str]:
    """Where a stock list's goods are, or left, read from every line whatever page is shown."""
    if header.get("list_type") not in LIST_TYPES_WITHOUT_CUSTOMER:
        return []
    rows = (await session.execute(
        text("""
            SELECT line ->> 'from_location_id' AS origin, item.entity_id, item.state ->> 'location_id' AS location_id
            FROM projections AS list
            CROSS JOIN LATERAL json_array_elements(list.state -> 'line_items') WITH ORDINALITY AS l(line, pos)
            LEFT JOIN projections AS item ON item.company_id = list.company_id AND item.entity_type = 'item'
                AND item.entity_id = COALESCE(NULLIF(line ->> 'item_id', ''), line ->> 'entity_id')
            WHERE list.company_id = :cid AND list.entity_id = :eid
            ORDER BY pos
        """),
        {"cid": str(company_id), "eid": entity_id},
    )).all()
    return goods_locations(header, [{"from_location_id": r.origin, "item_id": r.entity_id} for r in rows],
                           {r.entity_id: {"location_id": r.location_id} for r in rows if r.entity_id})


async def _page_item_meta(session: AsyncSession, company_id, page_items: list[dict]) -> dict:
    """Catalog metadata for exactly the ids on this page, keyed by entity_id: the flattened item state
    (attributes lifted to the top level, matching the bulk item-metadata shape) the detail view enriches
    each line with (measures, on-hand, item status). Off-page lines are never touched. A page with no
    catalog-backed lines returns an empty map, and the UI degrades to each line's stored values."""
    ids = list(dict.fromkeys(
        (li.get("item_id") or li.get("entity_id"))
        for li in page_items
        if (li.get("item_id") or li.get("entity_id"))
    ))
    if not ids:
        return {}
    rows = (await session.execute(
        select(Projection.entity_id, Projection.state)
        .where(Projection.company_id == company_id,
               Projection.entity_type == "item",
               Projection.entity_id.in_(ids))
    )).all()
    meta: dict = {}
    for eid, state in rows:
        flat = dict(state or {})
        # Lift attributes.* to the top level so item_measure_meta reads pieces and friends directly,
        # exactly as the bulk item-metadata read does; never overwrite a core field.
        for k, v in (flat.pop("attributes", None) or {}).items():
            flat.setdefault(k, v)
        flat["id"] = eid
        meta[eid] = flat
    return meta


@lists_router.post("", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "idempotency_key", "x-celerp-agent-result-permissions": ["set_sales_doc_prices", "view_contacts", "view_inventory_costs"]}, summary="Create a new list, such as a stock transfer, pick list or audit.")
async def create_list(
    payload: ListCreatePayload,
    company_id: str = Depends(get_current_company_id),
    _: None = require_permission("edit_documents"),
    role: str = Depends(get_current_role),
    settings: dict = Depends(get_current_company_settings),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    return await create_list_record(payload, company_id, role, settings, user, session)


async def create_list_record(payload: ListCreatePayload, company_id, role: str, settings: dict, user,
                             session: AsyncSession, *, commit: bool = True, origin: str | None = None) -> dict:
    """Create a List (create_list). ``commit=False`` leaves the transaction open, so a
    caller that creates inside a larger change keeps it atomic."""
    idem_key = payload.idempotency_key or str(uuid.uuid4())
    digest = _request_digest("list", None, None, payload.model_dump(mode="json", exclude={"idempotency_key"}))

    async def _replay() -> dict | None:
        if not payload.idempotency_key:
            return None
        replay = await find_event_by_idempotency(session, company_id, idem_key)
        if replay is None:
            return None
        return _replay_result(replay, event_type="list.created", digest=digest)

    if (done := await _replay()) is not None:
        return done
    refuse_malformed_input({"line_items": payload.line_items})
    # The contact first, as every contact-reference writer takes it (its lock takes the
    # company lock, then the contact row).
    contact = await _lock_selected_contact(session, company_id, settings, role, payload.contact_id or "")
    # Lock the company row so concurrent creates cannot read the same numbering counter, then
    # re-check the key under that lock: a retry racing the first request returns the original
    # list instead of consuming a second number. Mirrors create_doc.
    company = await locked_company(session, company_id)
    if (done := await _replay()) is not None:
        return done
    if payload.ref_id:
        ref_id = await require_number_free(session, company_id, payload.ref_id)
    else:
        ref_id = await claim_number(session, company, list_sequence_key(payload.list_type, company.settings))
    entity_id = f"list:{ref_id}"

    data = payload.model_dump(exclude_none=True)
    data["ref_id"] = ref_id
    chosen = _chosen_terms(data)
    data.setdefault("currency", company.settings.get("currency", "USD"))
    # Default issue_date to the company's today, as a new document does.
    data.setdefault("issue_date", business_date_of(None, company.settings.get("timezone")))
    if contact is not None:
        data.update(await _contact_selection_values(
            session, company_id, settings, role, data,
            kind="list", contact_id=payload.contact_id, contact=contact, client_values=data, chosen=chosen,
            own_prices=await _own_price_lines(session, company_id, payload.line_items),
        ))
    await _validate_list_line_quantities(
        data.get("line_items") or [], session, company_id,
        require_positive=(payload.list_type != "audit"),
    )
    if is_money_list(payload.list_type):
        await _assert_sales_line_price_permission(
            session, company_id, settings, role, data.get("line_items") or [], None,
        )
    entry = await _emit_list(session, company_id, entity_id, "list.created", data, user, idem_key,
                             meta={"request": digest}, origin=origin)
    if commit:
        await session.commit()
    return {"event_id": entry.id, "id": entity_id}


@lists_router.patch("/{entity_id}", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "idempotency_key", "x-celerp-agent-result-permissions": ["set_sales_doc_prices", "view_contacts", "view_inventory_costs"]}, summary="Change a list's details or lines.")
async def patch_list(
    entity_id: str,
    payload: ListPatch,
    company_id: str = Depends(get_current_company_id),
    _: None = require_permission("edit_documents"),
    role: str = Depends(get_current_role),
    settings: dict = Depends(get_current_company_settings),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    result = await write_list_patch(session, company_id, role, settings, user, entity_id, payload)
    await session.commit()
    return result


async def write_list_patch(session: AsyncSession, company_id, role: str, settings: dict, user, entity_id: str, payload: ListPatch,
                           *, origin: str | None = None) -> dict:
    """Apply a List edit without committing, so an import can make it part of a larger unit."""
    fields_changed = dict(payload.fields_changed)
    _refuse_protected_fields(fields_changed)
    refuse_malformed_input({k: (v or {}).get("new") for k, v in fields_changed.items()})
    selecting = "contact_id" in fields_changed
    new_contact_id = str((fields_changed.get("contact_id") or {}).get("new") or "")
    if selecting and "line_items" in fields_changed:
        raise HTTPException(status_code=422, detail=t("documents.err_customer_and_lines"))
    digest, idem_key = _patch_identity("list", entity_id, payload)
    if (done := await _find_patch_replay(session, company_id, idem_key, "list.updated", entity_id, digest)) is not None:
        return done
    # The selected contact is locked before the List, the order merge and delete use.
    contact = await _lock_selected_contact(session, company_id, settings, role, new_contact_id) if selecting else None
    # Locked load so the version check and the emit are one atomic compare-and-set: two concurrent
    # patches cannot both read version N, both pass the check, and both write (the second clobbering
    # the first). The second waits, re-reads the advanced version, and its stale expected_version fails.
    row = await _get_list_for_update(session, company_id, entity_id)
    if (done := await _find_patch_replay(session, company_id, idem_key, "list.updated", entity_id, digest)) is not None:
        return done
    if row.state.get("status") != "draft":
        raise HTTPException(status_code=409, detail=t("documents.err_list_not_draft"))
    # Replacing line_items is a read-modify-write over the whole array: two concurrent editors (or a
    # scan and a line edit) would each save their own full array and the second would silently drop the
    # first's lines. Require expected_version for it so the stale writer is rejected; scalar-only patches
    # touch independent fields and stay backward compatible without a version.
    _new_lines = (fields_changed.get("line_items") or {}).get("new")
    if isinstance(_new_lines, list) and payload.expected_version is None:
        raise _stale_doc("documents.err_list_stale")
    if payload.expected_version is not None and row.version != payload.expected_version:
        raise _stale_doc("documents.err_list_changed")
    await free_patched_numbers(session, company_id, entity_id, fields_changed)
    _new_values = {f: (c or {}).get("new") for f, c in fields_changed.items()}
    if selecting:
        # Lines a selection reprices are computed from the locked List, so they cannot
        # clobber a concurrent edit and need no client version; their price gate runs below.
        selection = await _contact_selection_values(
            session, company_id, settings, role, row.state,
            kind="list", contact_id=new_contact_id, contact=contact, client_values=_new_values,
        )
        fields_changed.update({f: {"old": row.state.get(f), "new": v} for f, v in selection.items()})
        _new_values.update(selection)
        _new_lines = _new_values.get("line_items")
    try:
        _validate_shipment_values(_new_values)
    except Refused as e:
        raise HTTPException(status_code=422, detail=refusal_detail(e))
    if "discount" in _new_values and discount_from_inputs(_new_values, 0, row.state.get("currency")) is None:
        raise HTTPException(status_code=422, detail=t("documents.err_discount_number"))
    if isinstance(_new_lines, list):
        _normalize_line_item_ids(_new_lines)  # keep the item link the editable UI sends as entity_id
        drop_neutral_line_values(_new_lines, row.state.get("line_items"))
        await _validate_list_line_quantities(
            _new_lines, session, company_id,
            require_positive=((row.state.get("list_type") or DEFAULT_LIST_TYPE) != "audit"),
            stored=row.state.get("line_items"),
        )
        if is_money_list(row.state.get("list_type")):
            await _assert_sales_line_price_permission(
                session, company_id, settings, role, _new_lines,
                {i: line for i, line in enumerate(row.state.get("line_items") or [])},
            )
    # A save that writes back what is stored records nothing, as for documents.
    if all(_same_value(f, row.state.get(f), (c or {}).get("new")) for f, c in fields_changed.items()):
        return {"event_id": None, "version": row.version}
    # expected_version is a concurrency guard, not list data - it never enters the event payload.
    entry = await _emit_list(session, company_id, entity_id, "list.updated",
                             {"fields_changed": fields_changed}, user, idem_key, meta={"request": digest}, origin=origin)
    if getattr(entry, "was_deduped", False):
        return _patch_replay(entry, "list.updated", entity_id, digest)
    # entry.id is the list's new version (the projection version tracks the latest entry id), so the
    # client refreshes its cached version from here and its next save pins the value it just wrote.
    return {"event_id": entry.id, "version": entry.id}


class RepriceBody(BaseModel):
    price_list: str
    expected_version: int


def _assert_reprice_access(settings: dict, role: str, price_list: str) -> None:
    """Authorization shared by every whole-entity repricing door."""
    if is_cost_list_name(price_list):
        assert_role_permission(settings, role, "view_inventory_costs")


def _require_price_list(price_config: tuple[list[dict], str, str], price_list: str) -> None:
    """Refuse a price list the company has not configured."""
    if price_list not in {str(pl.get("name") or "") for pl in price_config[0]}:
        raise HTTPException(status_code=422, detail=catalog_refusal("documents.err_price_list_unknown", price_list=price_list))


def _check_price_list(settings: dict, role: str, price_list: str, price_config: tuple[list[dict], str, str]) -> None:
    """A caller-chosen price list must exist, and a cost list needs the cost permission."""
    _require_price_list(price_config, price_list)
    _assert_reprice_access(settings, role, price_list)


def _catalog_rate(item_state: dict, entity_id: str, price_list: str, currency: str | None,
                  price_config: tuple[list[dict], str, str]):
    """An item's unit rate on a price list, on flattened state and rounded to the currency, or
    None when the line is left unpriced (line_rate)."""
    from celerp_inventory.routes import flatten_item
    from celerp_inventory.services import line_rate
    rate = line_rate(flatten_item(item_state or {}, entity_id, price_config=price_config), price_list)
    return None if rate is None else round_rate(rate, currency or price_config[2])


def _reprice_idempotency_key(kind: str, entity_id: str, payload: RepriceBody) -> str:
    canonical = json.dumps(
        [kind, entity_id, payload.expected_version, payload.price_list],
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return f"{kind}:reprice:{hashlib.sha256(canonical.encode()).hexdigest()}"


def _reprice_replay_result(
    replay, *, entity_id: str, event_type: str, payload: RepriceBody,
) -> dict:
    meta = replay.metadata_ or {}
    if (
        replay.event_type != event_type
        or replay.entity_id != entity_id
        or meta.get("operation") != "reprice"
        or meta.get("expected_version") != payload.expected_version
        or meta.get("price_list") != payload.price_list
    ):
        raise HTTPException(
            status_code=409,
            detail=t("documents.err_already_submitted"),
        )
    return {
        "ok": True,
        "event_id": replay.id,
        "version": replay.id,
        "repriced": int(meta.get("repriced") or 0),
        "skipped": list(meta.get("skipped") or []),
        "price_list": payload.price_list,
    }


async def _reprice_catalog_lines(
    session: AsyncSession,
    company_id,
    stored_lines: list,
    price_list: str,
    *,
    currency: str | None,
    own_prices: frozenset[int] = frozenset(),
) -> tuple[list, int, list[dict], str]:
    """Canonical whole-entity catalog repricing.

    Identity is exact item_id/entity_id only: SKU is display data and may identify
    many physical lots. Free-text lines and the positions in *own_prices* are untouched. Missing linked items keep
    their stored snapshot and are reported to the caller. Price-list validation,
    flattening, derived-price resolution, rate rounding, and line-total math live
    here so Docs and Lists cannot drift into separate pricing implementations.
    """
    price_config = await get_price_config(session, company_id)
    _require_price_list(price_config, price_list)
    effective_currency = currency or price_config[2]
    item_ids = {
        line_item_id(line)
        for line in stored_lines
        if isinstance(line, dict) and line_item_id(line)
    }
    items: dict[str, Projection] = {}
    if item_ids:
        item_rows = (
            await session.execute(
                select(Projection).where(
                    Projection.company_id == company_id,
                    Projection.entity_type == "item",
                    Projection.entity_id.in_(item_ids),
                )
            )
        ).scalars().all()
        items = {item.entity_id: item for item in item_rows}

    repriced = 0
    skipped: list[dict] = []
    updated_lines: list = []
    for position, stored_line in enumerate(stored_lines):
        if position in own_prices or not isinstance(stored_line, dict):
            updated_lines.append(stored_line)
            continue
        line = dict(stored_line)
        item_id = line_item_id(line)
        if item_id is None:
            updated_lines.append(line)
            continue
        item = items.get(item_id)
        if item is None:
            skipped.append({"item_id": item_id, "reason": "item_not_found"})
            updated_lines.append(line)
            continue

        new_rate = _catalog_rate(item.state, item.entity_id, price_list, effective_currency, price_config)
        if new_rate is None:
            skipped.append({"item_id": item_id, "reason": "unpriced"})
            updated_lines.append(line)
            continue
        line["unit_price"] = float(new_rate)
        line["line_total"] = to_stored_float(
            document_line_amount({**line, "line_total": None}, effective_currency) or to_decimal(0))
        repriced += 1
        updated_lines.append(line)

    return updated_lines, repriced, skipped, effective_currency


_CONTACT_SNAPSHOT_FIELDS: tuple[str, ...] = tuple(contact_snapshot({}, {}, _date.min))


CHOSEN_TERMS: tuple[str, ...] = ("currency", "price_list", "payment_terms", "due_date", "prices_include_tax")


def _default_price_list(settings: dict) -> str:
    """The price list a sales document is on when neither its caller nor its contact names one."""
    return settings.get("default_price_list") or DEFAULT_PRICE_LIST_NAME


def _chosen_terms(values: dict) -> frozenset[str]:
    """The commercial terms a new record's caller set itself, which its contact does not replace."""
    chosen = {f for f in CHOSEN_TERMS if values.get(f) not in (None, "")}
    if values.get("terms") not in (None, ""):
        chosen.add("payment_terms")
    return frozenset(chosen)


def _assert_contact_side(cstate: dict, kind: str, state: dict) -> None:
    """Refuse a contact whose type does not fit the Document or List it is named on."""
    vendor_side = kind == "doc" and state.get("doc_type") in SUPPLIER_DOC_TYPES
    role_name = "vendor" if vendor_side else "customer"
    if not contact_accepts(cstate, role_name):
        name = cstate.get("name") or refusal("documents.this_contact", "This contact")
        raise HTTPException(status_code=422, detail=refusal(
            f"documents.err_contact_not_{role_name}",
            f"{refusal_text(name)} is not a {role_name}. "
            f"Choose a {role_name}, or change the contact's type to {role_name} or both.",
            name=name))


async def _lock_imported_contact(session: AsyncSession, company_id, kind: str, data: dict) -> None:
    """Lock the local contact an imported Document or List names, and refuse a wrong one."""
    if not data.get("contact_id"):
        return
    contact = await _lock_contact_reference(session, company_id, str(data["contact_id"]))
    if contact is not None:
        _assert_contact_side(contact.state or {}, kind, data)


async def _lock_selected_contact(session: AsyncSession, company_id, settings: dict, role: str, contact_id: str) -> Projection | None:
    """Authorize and lock the contact a patch selects, before the Document or List row is locked.

    Contact rows are always locked before the records that reference them (merge and delete
    take the same order), so a selection cannot commit a reference to a contact that a
    concurrent merge or delete has retired. Returns None when clearing the contact or when
    the id has no local contact record (an imported or external reference).
    """
    if not contact_id:
        return None
    # The selection copies the contact's addresses, email and phone onto the record.
    assert_role_permission(settings, role, "view_contacts")
    return await _lock_contact_reference(session, company_id, contact_id)


async def _contact_selection_values(
    session: AsyncSession,
    company_id,
    settings: dict,
    role: str,
    state: dict,
    *,
    kind: Literal["doc", "list"],
    contact_id: str,
    contact: Projection | None,
    client_values: dict,
    chosen: frozenset[str] = frozenset(),
    own_prices: frozenset[int] = frozenset(),
) -> dict:
    """The complete header transition for selecting contact_id on a Document or List.

    Returns {field: new value} for the contact, its snapshot, and on drafts the commercial
    defaults, prices and totals that follow from it, all computed from the locked record so
    they are written as one event. Client-sent snapshot fields are ignored for a local
    contact. Terms named in *chosen* and the line prices at *own_prices*
    were set by the caller of a create and are kept.
    Raises before anything is written when the contact is the wrong type, its currency
    is invalid, the price list is unknown, or the caller may not set the prices.
    """
    values: dict = {"contact_id": contact_id, **{f: "" for f in _CONTACT_SNAPSHOT_FIELDS}}
    if not contact_id:
        return values
    if contact is None:
        # No local record to copy from: the caller's snapshot is the only source.
        values.update({f: client_values[f] for f in _CONTACT_SNAPSHOT_FIELDS if f in client_values})
        return values

    cstate = contact.state or {}
    _assert_contact_side(cstate, kind, state)
    day = document_day(client_values.get("issue_date") or state.get("issue_date"), settings)
    values.update(contact_snapshot(cstate, settings, day))
    if kind == "doc" and "payment_terms" in chosen:
        values["payment_terms"] = state.get("payment_terms")
    elif kind == "doc":
        # A contact without terms takes the configured contact default, else none:
        # the previous contact's terms are never carried over.
        values["payment_terms"] = (
            cstate.get("payment_terms")
            or (settings.get("contact_defaults") or {}).get("default_payment_terms")
            or None
        )
    if state.get("status") != "draft":
        return values

    priced = (state.get("doc_type") in SALES_PRICED_DOC_TYPES) if kind == "doc" else is_money_list(state.get("list_type"))
    if kind == "doc" and values["payment_terms"] and "due_date" not in chosen:
        due = due_date_for_terms(state.get("issue_date"), values["payment_terms"], company_payment_terms(settings))
        if due:
            values["due_date"] = due
    currency = state.get("currency")
    if (kind == "doc" or priced) and "currency" not in chosen:
        contact_currency = cstate.get("currency")
        if contact_currency and contact_currency != currency:
            if contact_currency not in CURRENCY_CODES:
                raise HTTPException(
                    status_code=422,
                    detail=catalog_refusal("documents.err_contact_currency_invalid", currency=contact_currency),
                )
            currency = values["currency"] = contact_currency
            if kind == "doc":
                # A rate quoted for the old currency is meaningless for the new one.
                values["conversion_rate"] = None
    lines = None
    if priced and "price_list" in chosen:
        _assert_reprice_access(settings, role, state.get("price_list") or "")
    elif priced:
        price_list = cstate.get("price_list") or _default_price_list(settings)
        _assert_reprice_access(settings, role, price_list)
        stored_lines = list(state.get("line_items") or [])
        lines, _repriced, _skipped, currency = await _reprice_catalog_lines(
            session, company_id, stored_lines, price_list, currency=currency, own_prices=own_prices,
        )
        await _assert_sales_line_price_permission(
            session, company_id, settings, role, lines, dict(enumerate(stored_lines)),
        )
        values["price_list"] = price_list
        values["line_items"] = lines
        if kind == "doc" and "prices_include_tax" not in chosen:
            values["prices_include_tax"] = price_list_includes_tax(
                (await get_price_config(session, company_id))[0], price_list)
    if kind == "doc" and (lines is not None or "currency" in values) and figures_from_lines(state.get("line_items")):
        merged = {**state, **values}
        values.update(document_money(merged, merged.get("line_items") or [], currency, keep_unrated_tax=True,
                                     stored=state))
    return values


@router.post("/{entity_id}/reprice", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/docs", "x-celerp-agent-result-permissions": ["set_sales_doc_prices", "view_inventory_costs"]}, summary="Update every catalog line of a draft document to the item's current price.")
async def reprice_doc(
    entity_id: str,
    payload: RepriceBody,
    company_id: str = Depends(get_current_company_id),
    _: None = require_permission("edit_documents"),
    role: str = Depends(get_current_role),
    settings: dict = Depends(get_current_company_settings),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Atomically reprice every catalog-backed line on a draft document."""
    _assert_reprice_access(settings, role, payload.price_list)
    idem_key = _reprice_idempotency_key("doc", entity_id, payload)
    replay = await find_event_by_idempotency(session, company_id, idem_key)
    if replay is not None:
        return _reprice_replay_result(
            replay, entity_id=entity_id, event_type="doc.updated", payload=payload)

    row = await _get_doc(session, company_id, entity_id, for_update=True)
    replay = await find_event_by_idempotency(session, company_id, idem_key)
    if replay is not None:
        return _reprice_replay_result(
            replay, entity_id=entity_id, event_type="doc.updated", payload=payload)
    refuse_issued_change(row.state, "doc.updated")
    if row.state.get("status") != "draft":
        raise HTTPException(status_code=409, detail=t("documents.err_reprice_not_draft"))
    if row.version != payload.expected_version:
        raise HTTPException(
            status_code=409,
            detail=t("documents.err_doc_changed_reprice"),
        )

    stored_lines = list(row.state.get("line_items") or [])
    updated_lines, repriced, skipped, currency = await _reprice_catalog_lines(
        session, company_id, stored_lines,
        payload.price_list, currency=row.state.get("currency"),
    )
    # Preserve the canonical document price-override authorization that the old
    # patch-based repricer inherited indirectly. Repricing is not a bypass around
    # set_sales_doc_prices; no-op prices remain allowed exactly as patch_doc allows.
    if row.state.get("doc_type") in SALES_PRICED_DOC_TYPES:
        await _assert_sales_line_price_permission(
            session, company_id, settings, role, updated_lines,
            {i: line for i, line in enumerate(stored_lines)},
        )
    new_values = {
        "price_list": payload.price_list,
        "line_items": updated_lines,
        # With no lines there is nothing to work the money out from: the figures it holds stand.
        **(document_money(row.state, updated_lines, currency, keep_unrated_tax=True, stored=row.state)
           if figures_from_lines(updated_lines) else {}),
    }
    refuse_negative_taxes({**row.state, **new_values})
    fields_changed = {
        field: {"old": row.state.get(field), "new": value}
        for field, value in new_values.items()
        if row.state.get(field) != value
    }
    entry = await emit_event(
        session,
        company_id=company_id,
        entity_id=entity_id,
        entity_type="doc",
        event_type="doc.updated",
        data={"fields_changed": fields_changed},
        actor_id=user.id,
        location_id=None,
        source="api",
        idempotency_key=idem_key,
        metadata_={
            "operation": "reprice",
            "expected_version": payload.expected_version,
            "price_list": payload.price_list,
            "repriced": repriced,
            "skipped": skipped,
        },
    )
    await session.commit()
    return {
        "ok": True,
        "event_id": entry.id,
        "version": entry.id,
        "repriced": repriced,
        "skipped": skipped,
        "price_list": payload.price_list,
    }


@lists_router.post("/{entity_id}/reprice", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/lists", "x-celerp-agent-result-permissions": ["set_sales_doc_prices", "view_inventory_costs"]}, summary="Update every catalog line of a draft list to the item's current price.")
async def reprice_list(
    entity_id: str,
    payload: RepriceBody,
    company_id: str = Depends(get_current_company_id),
    _: None = require_permission("edit_documents"),
    role: str = Depends(get_current_role),
    settings: dict = Depends(get_current_company_settings),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Atomically reprice every catalog-backed line on a draft List."""
    _assert_reprice_access(settings, role, payload.price_list)
    idem_key = _reprice_idempotency_key("list", entity_id, payload)
    replay = await find_event_by_idempotency(session, company_id, idem_key)
    if replay is not None:
        return _reprice_replay_result(
            replay, entity_id=entity_id, event_type="list.updated", payload=payload)

    row = await _get_list_for_update(session, company_id, entity_id)
    if not is_money_list(row.state.get("list_type")):
        raise HTTPException(
            status_code=422,
            detail=t("documents.err_list_no_reprice"),
        )
    replay = await find_event_by_idempotency(session, company_id, idem_key)
    if replay is not None:
        return _reprice_replay_result(
            replay, entity_id=entity_id, event_type="list.updated", payload=payload)
    if row.state.get("status") != "draft":
        raise HTTPException(status_code=409, detail=t("documents.err_list_not_draft"))
    if row.version != payload.expected_version:
        raise HTTPException(
            status_code=409,
            detail=t("documents.err_list_changed_reprice"),
        )

    stored_lines = list(row.state.get("line_items") or [])
    updated_lines, repriced, skipped, _currency = await _reprice_catalog_lines(
        session, company_id, stored_lines,
        payload.price_list, currency=row.state.get("currency"),
    )
    await _assert_sales_line_price_permission(
        session, company_id, settings, role, updated_lines,
        {i: line for i, line in enumerate(stored_lines)},
    )
    fields_changed = {
        "price_list": {"old": row.state.get("price_list"), "new": payload.price_list},
        "line_items": {"old": row.state.get("line_items") or [], "new": updated_lines},
    }
    entry = await _emit_list(
        session, company_id, entity_id, "list.updated",
        {"fields_changed": fields_changed}, user, idem_key,
        meta={
            "operation": "reprice",
            "expected_version": payload.expected_version,
            "price_list": payload.price_list,
            "repriced": repriced,
            "skipped": skipped,
        },
    )
    await session.commit()
    return {
        "ok": True,
        "event_id": entry.id,
        "version": entry.id,
        "repriced": repriced,
        "skipped": skipped,
        "price_list": payload.price_list,
    }


class ListLinePagePatch(BaseModel):
    line_items: list[dict] = Field(default_factory=list)
    offset: int = 0
    original_count: int | None = None
    expected_version: int | None = None


def _keep_unchanged_lines(page: list, window: list) -> list:
    """The page with every row it sent as unchanged ({"line_id": ..., "unchanged": true}, a row
    the editor did not touch) put back as the stored line of that id, exactly as stored. The page
    shows only some of a line's fields, so a row rebuilt from it would drop or reset the rest. A
    row naming no line of the loaded window means the page is out of date."""
    by_id = {li["line_id"]: li for li in window if isinstance(li, dict) and li.get("line_id")}
    kept = []
    for li in page:
        if isinstance(li, dict) and li.get("unchanged") is True:
            stored = by_id.get(li.get("line_id"))
            if stored is None:
                raise _stale_doc("documents.err_list_changed")
            li = stored
        kept.append(li)
    return kept


@lists_router.patch("/{entity_id}/line-page", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/lists", "x-celerp-agent-result-permissions": ["set_sales_doc_prices"]}, summary="Save changes to one page of a list's lines.")
async def patch_list_line_page(
    entity_id: str,
    payload: ListLinePagePatch,
    company_id: str = Depends(get_current_company_id),
    _: None = require_permission("edit_documents"),
    role: str = Depends(get_current_role),
    settings: dict = Depends(get_current_company_settings),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Save one page of a list's lines without scraping or re-sending the whole array. Under the same
    row lock and optimistic-version guard as a full save, the submitted page REPLACES the stored
    window [offset:offset+original_count] the client originally loaded. Relative to that window a
    shorter page truncates (deletes) tail rows and a longer one inserts; off-window rows are left
    byte-identical and totals are recomputed from the full merged array. Omitting original_count means
    the window is exactly the submitted page's own length (a pure in-place replace that never drops
    off-window rows), so a delete or insert must carry the loaded window length, which the editor
    always sends."""
    refuse_malformed_input({"line_items": payload.line_items})
    row = await _get_list_for_update(session, company_id, entity_id)
    if row.state.get("status") != "draft":
        raise HTTPException(status_code=409, detail=t("documents.err_list_not_draft"))
    if payload.expected_version is None:
        raise _stale_doc("documents.err_list_stale")
    if row.version != payload.expected_version:
        raise _stale_doc("documents.err_list_changed")

    page = payload.line_items
    if len(page) > _PAGE_LIMIT_MAX:
        raise HTTPException(status_code=400, detail=t("documents.err_page_too_many_lines", max=_PAGE_LIMIT_MAX))
    _normalize_line_item_ids(page)
    stored = list(row.state.get("line_items") or [])
    offset = payload.offset
    if offset < 0:
        raise HTTPException(status_code=400, detail=t("documents.err_offset_must_zero_greater"))
    # The window the client loaded is [offset:offset+original_count]; the page replaces exactly it.
    # When original_count is omitted the window is the submitted page's own length, so a bare
    # {page, offset} save is a pure in-place replace that leaves every off-window row intact. A
    # delete or insert changes the window size and so must send original_count (the editor does); the
    # UI proxy applies the same len(page) default, keeping the two layers in lockstep.
    original_count = payload.original_count
    if original_count is None:
        original_count = len(page)
    elif original_count < 0:
        raise HTTPException(status_code=400, detail=t("documents.err_original_count_must_zero_greater"))
    elif original_count > _PAGE_LIMIT_MAX:
        # A page fetch returns at most _PAGE_LIMIT_MAX rows, so the client can never have loaded a
        # window wider than that. A claimed original_count above the cap - even one that still fits
        # inside the stored array - is a forged window that would splice away rows beyond the page the
        # client actually read (150 stored, offset 0, original_count 149, a one-row page fits the
        # array yet collapses 148 unseen rows). Reject rather than mutate rows the client never loaded.
        raise HTTPException(
            status_code=400,
            detail=t("documents.err_original_count_cannot_exceed_page_limit", page_limit_max=_PAGE_LIMIT_MAX))
    # The loaded window [offset:offset+original_count] must lie within the stored array: it is the
    # exact slice the client read, so it can neither start past the end nor run beyond it. A larger
    # claimed window would splice away tail rows the client never loaded and cannot have edited
    # (offset 0 + a huge original_count + a one-row page would collapse the whole list to that row).
    # The optimistic version guard above already pins `stored` to exactly what the client loaded, so
    # any window outside it means the client's view is stale: reject and reload rather than mutate.
    if offset > len(stored) or offset + original_count > len(stored):
        raise _stale_doc("documents.err_list_changed")
    page = _keep_unchanged_lines(page, stored[offset:offset + original_count])
    # No positional id comparison: the page replaces the WHOLE window [offset:offset+original_count],
    # so a delete or insert legitimately shifts the surviving rows out of id-for-id alignment with
    # `stored`. Concurrency is guarded by the version pin (every save bumps the list version), not by
    # matching incoming rows to stored positions, which would falsely reject a mid-window delete.

    await _validate_list_line_quantities(
        page, session, company_id,
        require_positive=((row.state.get("list_type") or DEFAULT_LIST_TYPE) != "audit"),
        stored=stored[offset:offset + original_count],
    )
    if is_money_list(row.state.get("list_type")):
        stored_window = stored[offset:offset + original_count]
        await _assert_sales_line_price_permission(
            session, company_id, settings, role, page,
            {i: line for i, line in enumerate(stored_window)},
        )

    # Slice-splice: replace exactly the originally-loaded window. A shorter page truncates, a longer
    # one inserts; positional overwrite/append could never delete a tail row.
    merged = stored[:offset] + list(page) + stored[offset + original_count:]

    entry = await _emit_list(
        session, company_id, entity_id, "list.updated",
        {"fields_changed": {"line_items": {"new": merged}}}, user)
    await session.commit()
    return {"event_id": entry.id, "version": entry.id}


@lists_router.post("/{entity_id}/finalize", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/lists"}, summary="Finalize a draft list so its action can be carried out.")
async def finalize_list(
    entity_id: str,
    company_id: str = Depends(get_current_company_id),
    _: None = require_permission("edit_documents"),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    return await finalize_list_record(entity_id, company_id, user, session, commit=True)


def _refuse_transit_release(row: Projection) -> None:
    """Refuse to free lines of an issued transfer: its goods are on the way until it is received."""
    if row.state.get("list_type") == "transfer" and row.state.get("status") == FINALIZED:
        raise HTTPException(status_code=409, detail=catalog_refusal("documents.err_transfer_release"))


def _refuse_held_elsewhere(lots, owner_id: str) -> None:
    """Refuse a transfer whose goods another document holds or shipped, naming the goods and it."""
    from celerp_inventory.routes import document_held
    _refuse_unavailable([_unavailable(lot, owner_id) for lot in lots
                         if document_held(lot.state) and lot.state.get("status_doc_id") != owner_id])


def _refuse_transfer_over(lines: list[dict], lots: dict[str, Projection], *, issuing: bool = False) -> None:
    """Refuse transfer lines that together ask for more than one of ``lots`` can give. A line
    naming no quantity asks for the whole lot. Its reserved units stay behind when a part is
    moved, and are not free to issue at all."""
    asked: dict[str, float] = {}
    for line in lines:
        lot = lots.get(str(line_item_id(line) or ""))
        if lot is not None:
            qty = line.get("quantity")
            live = float(lot.state.get("quantity") or 0)
            asked[lot.entity_id] = round(asked.get(lot.entity_id, 0.0) + (live if qty is None else float(qty)), 10)
    for lot_id, total in asked.items():
        live = float(lots[lot_id].state.get("quantity") or 0)
        if issuing or total < live - 1e-9:
            live = max(0.0, live - float(lots[lot_id].state.get("reserved_quantity") or 0))
        if total > live + 1e-9:
            raise HTTPException(status_code=422, detail=t(
                "documents.err_transfer_qty_over", name=lots[lot_id].state.get("sku") or lot_id,
                total=f"{total:g}", live=f"{live:g}"))


async def _hold_transfer_lines(session, row: Projection, user) -> None:
    """Reserve the goods of a transfer being issued, so nothing else can sell them on the way.
    Goods another document holds refuse the issue; goods nothing can sell (expired, archived)
    keep their status. Does not commit."""
    lines = row.state.get("line_items") or []
    locked, _by_line = await _line_stock(session, row.company_id, row.entity_id, lines, list(range(len(lines))))
    stocked = {i: lot for i in range(len(lines)) if (lot := _stock_line(lines, i, locked)) is not None}
    _refuse_held_elsewhere({lot.entity_id: lot for lot in stocked.values()}.values(), row.entity_id)
    free = {i: lot for i, lot in stocked.items() if _unavailable(lot, row.entity_id) is None}
    _refuse_transfer_over([lines[i] for i in free], {lot.entity_id: lot for lot in free.values()}, issuing=True)
    if free:
        await _reserve_lines_impl(row, row.entity_id, "reserved", list(free), user, session,
                                  may_acquire=True, commit=False)


async def finalize_list_record(entity_id: str, company_id: str, user, session: AsyncSession, *, commit: bool = True) -> dict:
    """Lock a draft list (draft -> finalized). The single draft->open transition for every type.

    Type-specific on-finalize (from the behaviour registry): a quotation records `sent_at`, a
    transfer `issued_at`, an audit freezes each line's on-hand snapshot (for variance + a stable
    On-hand column while counting). Counting / terminal actions happen in the finalized stage.
    """
    # Lock the projection: freeze_onhand rebuilds line_items (read-modify-write), and the status guard
    # must be a compare-and-set against a concurrent scan/patch so only one draft->finalized wins.
    row = await _get_list_for_update(session, company_id, entity_id)
    state = row.state
    if state.get("status") != DRAFT:
        raise HTTPException(status_code=409, detail=t("documents.err_list_not_finalizable"))
    refuse_unset_line_tax(state.get("line_items"))
    lt = state.get("list_type") or DEFAULT_LIST_TYPE
    if lt == "transfer":
        if not state.get("to_location_id"):
            raise HTTPException(status_code=422, detail=t("documents.err_transfer_destination"))
        await _hold_transfer_lines(session, row, user)
    milestone = behavior(lt).finalize_milestone
    now = datetime.now(timezone.utc).isoformat()
    data: dict = {"status": FINALIZED, "finalized_at": now}
    if milestone == "freeze_onhand":
        # An audit counts each inventory item once, so its manifest is a set keyed by item_id. Collapse
        # duplicate item_id lines at the gateway into counting: a single item record has one physical
        # count, so two lines would leave the second unreachable when checking off (scan always matches
        # the first) and double-count at Adjust. Lines without an item_id are kept as-is.
        src = [dict(l) for l in (state.get("line_items") or [])]
        _normalize_line_item_ids(src)  # heal legacy entity_id-only lines so dedup + freeze find the item
        seen: set[str] = set()
        lines = []
        for l in src:
            key = l.get("item_id")
            if key:
                if key in seen:
                    continue
                seen.add(key)
            lines.append(l)
        await _lock_audit_lines(session, company_id, lines, keep_unlinked_on_hand=False)
        data["line_items"] = lines
    elif milestone:
        data[milestone] = now
    if behavior(lt).customs:
        data.update(await customs_snapshot(session, company_id, state.get("line_items") or []))
    entry = await _emit_list(session, company_id, entity_id, "list.finalized", data, user)
    if commit:
        await session.commit()
    return {"event_id": entry.id, "status": FINALIZED}


@lists_router.post("/{entity_id}/reserve-lines", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "idempotency_key"}, summary="Reserve or release chosen lines of a list.")
@answers_with("new_status", "reserved", "released", "taken_back", "taken_back_notice", *_STOCK_ANSWER)
async def reserve_list_lines(
    entity_id: str,
    body: ReserveLinesRequest,
    company_id: str = Depends(get_current_company_id),
    _: None = require_permission("fulfill_documents"),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Reserve or release chosen lines of a List of any type (ledger-neutral). Release works
    in any status; newly reserving stock needs a draft or finalized List.

    Lines with no inventory item and service lines are left as they are and listed in the
    answer's ``skipped`` (each line's number, name, kind and line id), with ``skipped_notice``
    saying why. A choice of only such lines is refused (422), naming them."""
    # Company first, as the document path does, so a document being created with one of
    # these items either sees the reservation or is seen by it.
    row = await _get_list_for_update(session, company_id, entity_id)
    may_acquire = row.state.get("status") in (DRAFT, FINALIZED)

    async def run(indices: list[int]) -> dict:
        if body.new_status == "available":
            _refuse_transit_release(row)
        return await _reserve_lines_impl(row, entity_id, body.new_status, indices, user, session,
                                         may_acquire=may_acquire, commit=False)

    return await _line_action(session, company_id, user, row, "reserve", body, run)


@lists_router.post("/{entity_id}/set-available", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "idempotency_key"}, summary="Set chosen lines of a list as available again, giving back what they hold.")
@answers_with("new_status", "reserved", "released", *_STOCK_ANSWER)
async def set_list_lines_available(
    entity_id: str,
    body: FulfillLinesRequest,
    company_id: str = Depends(get_current_company_id),
    _: None = require_permission("fulfill_documents"),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Give back what chosen List lines hold. A List never ships, so a line whose goods are
    sold or out on memo is refused: they are taken back on the document that shipped them.

    Lines with no inventory item, service lines and lines holding nothing are left as they
    are and listed in the answer's ``skipped`` (each line's number, name, kind and line id),
    with ``skipped_notice`` saying why. A choice in which no line holds anything is refused
    (422), naming the lines."""
    row = await _get_list_for_update(session, company_id, entity_id)

    async def run(indices: list[int]) -> dict:
        _refuse_transit_release(row)
        line_items = row.state.get("line_items", [])
        locked, by_line = await _line_stock(session, company_id, entity_id, line_items, indices)
        shipped: dict[str, list[str]] = {}
        for i in indices:
            bound = locked.get(str(line_item_id(line_items[i]) or ""))
            if not by_line.get(i) and bound is not None and bound.state.get("status") in ("sold", "memo_out"):
                by = str(bound.state.get("status_doc_number") or bound.state.get("status_doc_id") or "")
                shipped.setdefault(by, []).append(str(line_items[i].get("sku") or i + 1))
        if shipped:
            raise HTTPException(status_code=422, detail=shipped_elsewhere(shipped))
        acting, _counted, left = _acting_lines(line_items, indices, locked, "set-available")
        idle = [i for i in acting if not by_line.get(i)]
        skipped = left + _skipped_lines(line_items, idle, "idle")
        if len(idle) == len(acting):
            _refuse_skipped("set-available", skipped)
        result = await _reserve_lines_impl(row, entity_id, "available", [i for i in acting if i not in idle],
                                           user, session, may_acquire=False, commit=False)
        return {**result, "skipped": skipped}

    return await _line_action(session, company_id, user, row, "set-available", body, run)


@lists_router.post("/{entity_id}/revert-to-draft", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/lists", "x-celerp-agent-key": "idempotency_key"}, summary="Put a finalized list back to draft before its action has run.")
async def revert_list_to_draft(
    entity_id: str,
    payload: DocRevertBody = DocRevertBody(),
    company_id: str = Depends(get_current_company_id),
    _: None = require_permission("finalize_documents"),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Go back from finalized to draft, allowed only before a terminal action has run (GDR 2c)."""
    row = await _get_list_for_update(session, company_id, entity_id)
    if row.state.get("status") != FINALIZED:
        raise HTTPException(status_code=409,
                            detail=t("documents.err_list_revert"))
    event_data: dict = {"status": DRAFT, "reverted_by": str(user.id)}
    if payload.reason:
        event_data["reason"] = payload.reason
    if row.state.get("list_type") == "transfer":
        await _release_holds(session, company_id=company_id, uid=user.id, owner=row)
    entry = await _emit_list(session, company_id, entity_id, "list.reverted", event_data, user)
    await session.commit()
    return {"event_id": entry.id}


def _total_change(state: dict, totals: dict) -> dict:
    return {"total": {"old": state.get("total"), "new": totals["total"]}}


async def _list_for_total_change(session, company_id, entity_id: str) -> dict:
    """The list whose total is to be recalculated or restored. A completed or void list keeps
    its total: a completed one would no longer match the invoice or memo made from it."""
    state = (await _get_list_for_update(session, company_id, entity_id)).state
    if state.get("status") in (CLOSED, VOID):
        raise HTTPException(status_code=409, detail=t("documents.err_list_total_status"))
    return state


@lists_router.post("/{entity_id}/recalculate-total", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/lists"}, summary="Recalculate the totals of a list made by an earlier version with the current document rule.")
async def recalculate_list_total(
    entity_id: str,
    company_id: str = Depends(get_current_company_id),
    _: None = require_permission("edit_documents"),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Give a list an earlier version totalled the totals the document rule gives it, as a
    recorded change the user can undo (restore-total). A list that already agrees is left as is."""
    state = await _list_for_total_change(session, company_id, entity_id)
    if list_totals_differ(state) is None:
        return {"event_id": None}
    lines, totals = list_lines_and_totals(state)
    entry = await _emit_list(session, company_id, entity_id, "list.totals_recalculated", {
        "fields_changed": _total_change(state, totals), "totals": totals, "line_items": lines,
        "previous": {"totals": {k: state.get(k) for k in LIST_TOTAL_FIELDS}, "line_items": state.get("line_items") or []},
    }, user)
    await session.commit()
    return {"event_id": entry.id}


@lists_router.post("/{entity_id}/restore-total", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/lists"}, summary="Give a recalculated list back the totals it held before it was recalculated.")
async def restore_list_total(
    entity_id: str,
    company_id: str = Depends(get_current_company_id),
    _: None = require_permission("edit_documents"),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Give a recalculated list back the totals it held before, until it is next edited."""
    state = await _list_for_total_change(session, company_id, entity_id)
    previous = state.get(RESTORE_POINT)
    if not previous:
        return {"event_id": None}
    entry = await _emit_list(session, company_id, entity_id, "list.totals_restored", {
        "fields_changed": _total_change(state, previous["totals"]), **previous}, user)
    await session.commit()
    return {"event_id": entry.id}


@lists_router.get("/{entity_id}/old-rule-total", dependencies=[require_permission("view_documents")], openapi_extra={"x-celerp-agent": True}, summary="Compare the total an older list holds with the total the current document rule gives it.")
async def get_list_old_rule_total(
    entity_id: str,
    company_id: str = Depends(get_current_company_id),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """The total a list an earlier version totalled holds and the one the document rule gives it,
    as money text, or nulls when they agree: the list page offers Recalculate total on it."""
    stored, current = list_totals_differ((await _get_list(session, company_id, entity_id)).state) or (None, None)
    return {"stored": stored, "current": current}


@lists_router.post("/{entity_id}/void", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/lists", "x-celerp-agent-key": "idempotency_key"}, summary="Void a finalized list so it no longer counts.")
async def void_list(
    entity_id: str,
    payload: ListVoidBody = ListVoidBody(),
    company_id: str = Depends(get_current_company_id),
    _: None = require_permission("edit_documents"),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    row = await _get_list_for_update(session, company_id, entity_id)
    status = row.state.get("status")
    if status == VOID:
        raise HTTPException(status_code=409, detail=t("documents.err_already_void"))
    if status == CLOSED:
        raise HTTPException(status_code=409, detail=t("documents.err_list_void_closed"))
    await _release_holds(session, company_id=company_id, uid=user.id, owner=row)
    entry = await _emit_list(session, company_id, entity_id, "list.voided",
                             payload.model_dump(exclude_none=True), user, payload.idempotency_key)
    await session.commit()
    return {"event_id": entry.id}


@lists_router.delete("/{entity_id}", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/lists"}, summary="Delete a draft list.")
async def delete_list(
    entity_id: str,
    company_id: str = Depends(get_current_company_id),
    _: None = require_permission("delete_documents"),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    row = await _get_list_for_update(session, company_id, entity_id)
    if row.state.get("status") != "draft":
        raise HTTPException(status_code=409, detail=t("documents.err_list_delete_not_draft"))
    from celerp.models.ledger import LedgerEntry
    import sqlalchemy as _sa
    await _release_holds(session, company_id=company_id, uid=user.id, owner=row)
    await session.execute(_sa.delete(Projection).where(Projection.company_id == company_id, Projection.entity_id == entity_id))
    await session.execute(_sa.delete(LedgerEntry).where(LedgerEntry.company_id == company_id, LedgerEntry.entity_id == entity_id))
    await session.commit()
    return {"deleted": entity_id}


@lists_router.post("/{entity_id}/convert", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/lists"}, summary="Convert a list into a document, such as a pick list into an invoice.")
async def convert_list(
    entity_id: str,
    payload: ListConvertBody,
    company_id: str = Depends(get_current_company_id),
    _: None = require_permission("edit_documents"),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    named = await _lock_copied_contacts(session, company_id, [entity_id])
    company = await locked_company(session, company_id)
    row = await _get_list_for_update(session, company_id, entity_id)
    _assert_contacts_unchanged(named, [row])
    state = row.state
    lt = state.get("list_type") or DEFAULT_LIST_TYPE
    if payload.target_type not in ("invoice", "memo"):
        raise HTTPException(status_code=422, detail=catalog_refusal("documents.err_convert_unsupported"))
    if terminal_action(lt, f"convert-{payload.target_type}") is None:
        raise HTTPException(status_code=409, detail=catalog_refusal("documents.err_list_convert_type"))
    if state.get("status") != FINALIZED:
        converted_to = list_fact(state, "converted_to")
        raise HTTPException(status_code=409, detail=catalog_refusal(
            "documents.err_list_already_converted", number=converted_to.removeprefix("doc:"))
            if converted_to else catalog_refusal("documents.err_list_convert_status"))
    if (differ := list_totals_differ(state)) is not None:
        stored, current = differ
        key = "documents.err_list_old_rule_total"
        raise HTTPException(status_code=409, detail={
            **refusal(key, t(key, stored=stored, current=current), stored=stored, current=current),
            "code": "list_old_rule_total"})

    # Every hold of this list moves with the conversion, still for the same line (the new
    # document keeps the line ids): it is re-stamped to the new document first, so it is
    # its own when it is created; the create then refuses a line reserved elsewhere or a draft.
    to_transfer = await _held_lots(session, company_id, entity_id)
    # The document is a conversion of the list (record_copy), its money worked out from its lines and
    # the quoted money inputs by the document rule (money_from_lines), as for any document created.
    # A tax below zero is refused as on any document written, before a number is taken.
    converted = conversion_of(state, company.settings, tax_rate_key="tax")
    refuse_negative_rates(converted)
    new_data = money_from_lines(converted, state.get("currency"))
    refuse_negative_taxes({**new_data, "doc_type": payload.target_type})
    ref = await claim_number(session, company, draft_counter(payload.target_type, company.settings or {}))
    new_doc_id = f"doc:{ref}"
    new_data.update({"doc_type": payload.target_type, "ref_id": ref, "source_list_id": entity_id})
    await require_moving_fits_units(session, company_id, new_doc_id, "doc", new_data)
    for li_eid, held in to_transfer.items():
        data = {"new_status": "reserved", "source_doc_id": new_doc_id, "doc_number": ref}
        if held.state.get("status_line_entity_id"):
            data["source_line_entity_id"] = held.state["status_line_entity_id"]
        await emit_event(
            session, company_id=company_id, entity_id=li_eid, entity_type="item",
            event_type="item.status.set", data=data,
            actor_id=user.id, location_id=None, source="reservation",
            idempotency_key=str(uuid.uuid4()), metadata_={"doc_id": new_doc_id},
        )
    await emit_event(
        session, fund_grant=granted_from_stored(new_data["line_items"], new_data),
        company_id=company_id, entity_id=new_doc_id, entity_type="doc",
        event_type="doc.created", data=new_data, actor_id=user.id, location_id=None,
        source="api", idempotency_key=str(uuid.uuid4()), metadata_={},
    )
    entry = await _emit_list(session, company_id, entity_id, "list.closed",
                             {"result": "converted", "converted_to": new_doc_id,
                              "converted_to_type": payload.target_type}, user)
    await session.commit()
    return {"event_id": entry.id, "target_doc_id": new_doc_id}


@lists_router.post("/{entity_id}/duplicate", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/lists"}, summary="Make a copy of a list as a new draft.")
@holding
async def duplicate_list(
    entity_id: str,
    company_id: str = Depends(get_current_company_id),
    _: None = require_permission("edit_documents"),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    named = await _lock_copied_contacts(session, company_id, [entity_id])
    company = await locked_company(session, company_id)
    row = await _get_list_for_update(session, company_id, entity_id)
    _assert_contacts_unchanged(named, [row])
    state = row.state
    ref_id = await claim_number(session, company, list_sequence_key(state.get("list_type"), company.settings))
    new_entity_id = f"list:{ref_id}"
    new_data = copy_of(state, company.settings)
    new_data.update({"ref_id": ref_id, "source_list_id": entity_id,
                     **({"list_type": state["list_type"]} if state.get("list_type") else {}),
                     "line_items": strip_line_ids(new_data["line_items"])})
    await require_moving_fits_units(session, company_id, new_entity_id, "list", new_data)
    entry = await _emit_list(session, company_id, new_entity_id, "list.created", new_data, user,
                             fund_grant=granted_from_stored(new_data["line_items"], new_data))
    await session.commit()
    return {"event_id": entry.id, "id": new_entity_id}


@lists_router.get("/{entity_id}/notes", dependencies=[require_permission("view_documents")], openapi_extra={"x-celerp-agent": True}, summary="List the notes written on a list, newest first.")
async def list_list_notes(
    entity_id: str,
    company_id: str = Depends(get_current_company_id),
    session: AsyncSession = Depends(get_session),
) -> list[dict]:
    await _get_list(session, company_id, entity_id)
    rows = (
        await session.execute(
            select(Projection).where(
                Projection.company_id == company_id,
                Projection.entity_type == "list_note",
            )
        )
    ).scalars().all()
    notes = [r.state | {"id": r.entity_id} for r in rows if r.state.get("list_id") == entity_id and not r.state.get("deleted")]
    notes.sort(key=lambda n: n.get("created_at") or "", reverse=True)
    return notes


@lists_router.post("/{entity_id}/notes", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/lists", "x-celerp-agent-key": "idempotency_key"}, summary="Add a note to a list.")
async def add_list_note(
    entity_id: str,
    payload: NoteCreate,
    company_id: str = Depends(get_current_company_id),
    _: None = require_permission("edit_documents"),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    await _get_list_for_update(session, company_id, entity_id)
    if not payload.note.strip():
        raise HTTPException(status_code=422, detail=t("documents.err_note_empty"))
    note_id = f"note:{uuid.uuid4()}"
    entry = await emit_event(
        session, company_id=company_id, entity_id=note_id, entity_type="list_note",
        event_type="list.note_added",
        data={
            "list_id": entity_id,
            "note_id": note_id,
            "note": payload.note.strip(),
            "author_id": str(user.id),
            "author_name": getattr(user, "name", None) or user.email,
            "created_at": datetime.now(timezone.utc).isoformat(),
        },
        actor_id=user.id, location_id=None, source="api",
        idempotency_key=payload.idempotency_key or str(uuid.uuid4()), metadata_={},
    )
    await session.commit()
    return {"event_id": entry.id, "id": note_id}


@lists_router.patch("/{entity_id}/notes/{note_id}", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/lists", "x-celerp-agent-key": "idempotency_key"}, summary="Change the text of a note on a list.")
async def update_list_note(
    entity_id: str,
    note_id: str,
    payload: NoteUpdate,
    company_id: str = Depends(get_current_company_id),
    _: None = require_permission("edit_documents"),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    await _get_list_for_update(session, company_id, entity_id)
    row = await session.get(Projection, {"company_id": company_id, "entity_id": note_id})
    if row is None or row.entity_type != "list_note" or row.state.get("list_id") != entity_id:
        raise HTTPException(status_code=404, detail=t("documents.err_note_not_found"))
    entry = await emit_event(
        session, company_id=company_id, entity_id=note_id, entity_type="list_note",
        event_type="list.note_updated",
        data={"list_id": entity_id, "note_id": note_id, "note": payload.note.strip(), "updated_at": datetime.now(timezone.utc).isoformat()},
        actor_id=user.id, location_id=None, source="api",
        idempotency_key=payload.idempotency_key or str(uuid.uuid4()), metadata_={},
    )
    await session.commit()
    return {"event_id": entry.id}


@lists_router.delete("/{entity_id}/notes/{note_id}", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/lists"}, summary="Delete a note from a list.")
async def delete_list_note(
    entity_id: str,
    note_id: str,
    company_id: str = Depends(get_current_company_id),
    _: None = require_permission("edit_documents"),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    await _get_list_for_update(session, company_id, entity_id)
    row = await session.get(Projection, {"company_id": company_id, "entity_id": note_id})
    if row is None or row.entity_type != "list_note" or row.state.get("list_id") != entity_id:
        raise HTTPException(status_code=404, detail=t("documents.err_note_not_found"))
    entry = await emit_event(
        session, company_id=company_id, entity_id=note_id, entity_type="list_note",
        event_type="list.note_removed",
        data={"list_id": entity_id, "note_id": note_id},
        actor_id=user.id, location_id=None, source="api",
        idempotency_key=str(uuid.uuid4()), metadata_={},
    )
    await session.commit()
    return {"event_id": entry.id}



_LIST_IMPORT_UPSERT_EXCLUDED = LIFECYCLE_OWNED_FIELDS | {"list_type", "ref_id"}


def _list_import_fields_changed(state: dict, incoming: dict) -> dict[str, dict]:
    return {
        key: {"old": state.get(key), "new": value}
        for key, value in incoming.items()
        if key not in _LIST_IMPORT_UPSERT_EXCLUDED and state.get(key) != value
    }


def _assert_list_import_permissions(settings: dict, role: str, data: dict) -> None:
    if str(data.get("status") or "draft") != "draft":
        assert_role_permission(settings, role, "finalize_documents")


@lists_router.post("/import", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "idempotency_key", "x-celerp-agent-result-permissions": ["finalize_documents"]}, summary="Import one list record from another system.")
async def import_list(
    body: ListImportRecord,
    company_id: str = Depends(get_current_company_id),
    _: None = require_permission("edit_documents"),
    __: None = require_permission("import_export_data"),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    if body.event_type != "list.created":
        raise HTTPException(status_code=422, detail=refusal(
            "doc_import.event_type_unsafe",
            f"Event type {body.event_type!r} is not import-safe",
            event_type=body.event_type,
        ))
    role, settings = await locked_authority(session, company_id, user.id, ("edit_documents", "import_export_data"))
    _assert_list_import_permissions(settings, role, body.data)
    refuse_malformed_input(body.data)

    replay = await find_event_by_idempotency(session, company_id, body.idempotency_key)
    if replay is not None:
        refuse_reused_import_key(replay, event_type="list.created", entity_id=body.entity_id, data=body.data)
        return {"event_id": replay.id, "id": replay.entity_id, "idempotency_hit": True}

    existing = await session.get(Projection, {"company_id": company_id, "entity_id": body.entity_id})
    if existing is not None:
        raise HTTPException(status_code=409, detail=refusal(
            "doc_import.list_entity_exists",
            f"List {body.entity_id} already exists",
            entity_id=body.entity_id,
        ))
    await _lock_imported_contact(session, company_id, "list", body.data)
    data = await free_import_numbers(session, company_id, body.entity_id, body.data)

    entry = await emit_event(
        session, origin="file_import", company_id=company_id, entity_id=body.entity_id, entity_type="list",
        event_type="list.created", data=await _issued_import_data(session, company_id, data),
        actor_id=user.id, location_id=None,
        source=body.source, idempotency_key=body.idempotency_key,
        metadata_={"request": import_digest(body.entity_id, body.data),
                   **({"source_ts": body.source_ts} if body.source_ts else {})},
    )
    await session.commit()
    return {"event_id": entry.id, "id": entry.entity_id, "idempotency_hit": False}


@lists_router.get("/import/template", dependencies=[require_permission("view_documents")], openapi_extra={"x-celerp-agent": True, "x-celerp-agent-download": "/lists/import/template"}, summary="Download the spreadsheet template for importing lists.")
async def import_lists_template():
    from fastapi.responses import PlainTextResponse
    return PlainTextResponse(
        "entity_id,event_type,idempotency_key,ref_id,list_type,contact_id,contact_name,total,currency,status\n",
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=lists.csv"},
    )


@lists_router.post("/import/batch", response_model=BatchImportResult, openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "records[].idempotency_key", "x-celerp-agent-selection": "records", "x-celerp-agent-result-permissions": ["finalize_documents", "set_sales_doc_prices", "view_contacts", "view_inventory_costs"]}, summary="Import a batch of lists from a spreadsheet.")
async def batch_import_lists(
    body: ListBatchImportRequest,
    company_id: str = Depends(get_current_company_id),
    _: None = require_permission("edit_documents"),
    __: None = require_permission("import_export_data"),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    auth: AuthContext = Depends(get_auth_context),
) -> BatchImportResult:
    if (peer := await peer_batch(auth, session, body.records)) is not None:
        return BatchImportResult(**peer)
    role, settings = await locked_authority(session, company_id, user.id, ("edit_documents", "import_export_data"))
    from sqlalchemy import select as _select
    from celerp.models.ledger import LedgerEntry

    keys = [r.idempotency_key for r in body.records]
    existing_keys = set((await session.execute(
        _select(LedgerEntry.idempotency_key).where(
            LedgerEntry.company_id == company_id,
            LedgerEntry.idempotency_key.in_(keys),
        )
    )).scalars().all())

    create_entity_ids = [r.entity_id for r in body.records if r.event_type == "list.created"]
    existing_entities: set[str] = set()
    if create_entity_ids:
        existing_entities = set((await session.execute(
            _select(Projection.entity_id).where(
                Projection.company_id == company_id,
                Projection.entity_id.in_(create_entity_ids),
            )
        )).scalars().all())

    created = skipped = updated = 0
    errors: list[str | dict] = []
    for rec in body.records:
        if rec.event_type != "list.created":
            errors.append(record_refused(rec.entity_id, "not_import_safe", event_type=rec.event_type))
            skipped += 1
            continue
        try:
            _assert_list_import_permissions(settings, role, rec.data)
        except HTTPException as exc:
            errors.append(row_refusal(rec.entity_id, exc))
            skipped += 1
            continue
        if rec.idempotency_key in existing_keys:
            replay = await find_event_by_idempotency(session, company_id, rec.idempotency_key)
            try:
                if replay is None:
                    raise HTTPException(status_code=409, detail=t("documents.err_import_key_was_already_used_different"))
                if not body.upsert:
                    refuse_reused_import_key(replay, event_type="list.created", entity_id=rec.entity_id,
                                             data=rec.data, batch=True)
                elif replay.event_type != "list.created" or replay.entity_id != rec.entity_id:
                    refuse_reused_import_key(replay, event_type="list.created", entity_id=rec.entity_id,
                                             data=rec.data)
            except HTTPException as exc:
                errors.append(row_refusal(rec.entity_id, exc))
                skipped += 1
                continue
            if not body.upsert:
                skipped += 1
                continue
            try:
                row = await _get_list(session, company_id, replay.entity_id)
                fields_changed = _list_import_fields_changed(row.state, rec.data)
                if not fields_changed:
                    skipped += 1
                    continue
                canonical = json.dumps(fields_changed, sort_keys=True, separators=(",", ":"), default=str)
                upsert_idem = f"{rec.idempotency_key}:upsert:{hashlib.sha256(canonical.encode()).hexdigest()}"
                result = await write_list_patch(
                    session, company_id, role, settings, user, replay.entity_id, origin="file_import",
                    payload=ListPatch(
                        fields_changed=fields_changed,
                        idempotency_key=upsert_idem,
                        expected_version=row.version if "line_items" in fields_changed else None,
                    ),
                )
                if result.get("event_id") is None:
                    skipped += 1
                else:
                    updated += 1
            except Exception as exc:
                errors.append(row_refusal(replay.entity_id, exc))
            continue
        if rec.entity_id in existing_entities:
            skipped += 1
            continue
        try:
            refuse_malformed_input(rec.data)
            await _lock_imported_contact(session, company_id, "list", rec.data)
            data = await free_import_numbers(session, company_id, rec.entity_id, rec.data)
            entry = await emit_event(
                session, origin="file_import", company_id=company_id, entity_id=rec.entity_id, entity_type="list",
                event_type="list.created", data=await _issued_import_data(session, company_id, data),
                actor_id=user.id, location_id=None,
                source=rec.source, idempotency_key=rec.idempotency_key,
                metadata_={"request": import_digest(rec.entity_id, rec.data),
                           **({"source_ts": rec.source_ts} if rec.source_ts else {})},
            )
            existing_keys.add(rec.idempotency_key)
            existing_entities.add(entry.entity_id)
            if getattr(entry, "was_deduped", False):
                skipped += 1
            else:
                created += 1
        except Exception as exc:
            errors.append(row_refusal(rec.entity_id, exc))

    await session.commit()
    return BatchImportResult(created=created, skipped=skipped, updated=updated, errors=errors)


# ---------------------------------------------------------------------------
# Fulfillment endpoints
# ---------------------------------------------------------------------------
def _selected_line_indices(line_items: list[dict], body: FulfillLinesRequest) -> list[int]:
    """The lines a request names, as positions in ``line_items``, in document order.

    ``line_ids`` must each name a line on the record. A ``line_entity_ids`` entry picks
    the line that binds that item, and only when exactly one line does: an item on
    several lines does not say which of them is meant."""
    if body.line_ids and body.line_entity_ids:
        raise HTTPException(status_code=422, detail=refusal(
            "lines.choose_one_selector", "Name the lines by line id or by item, not both."))
    if not body.line_ids and not body.line_entity_ids:
        raise HTTPException(status_code=422, detail=refusal("lines.none_selected", "Choose at least one line."))
    if body.line_ids:
        index_of = {li.get("line_id"): i for i, li in enumerate(line_items) if li.get("line_id")}
        if any(lid not in index_of for lid in body.line_ids):
            raise HTTPException(status_code=422, detail=refusal(
                "lines.not_on_document", "A line you chose is no longer on this record. Select Try again, then choose again."))
        return sorted({index_of[lid] for lid in body.line_ids})
    binders: dict[str, list[int]] = {}
    for i, li in enumerate(line_items):
        if line_item_id(li):
            binders.setdefault(str(line_item_id(li)), []).append(i)
    chosen: set[int] = set()
    for eid in body.line_entity_ids:
        lines = binders.get(eid, [])
        if not lines:
            raise HTTPException(status_code=422, detail=refusal(
                "lines.not_on_document", "A line you chose is no longer on this record. Select Try again, then choose again."))
        if len(lines) > 1:
            sku = str(line_items[lines[0]].get("sku") or "")
            raise HTTPException(status_code=409, detail=refusal(
                "lines.item_on_several_lines",
                f"{sku} is on more than one line, so choose the line itself.", sku=sku))
        chosen.add(lines[0])
    return sorted(chosen)


async def _line_stock(
    session, company_id, owner_id: str, line_items: list[dict], indices: list[int], *, lock: bool = True,
) -> tuple[dict[str, Projection], dict[int, list[str]]]:
    """Lock the stock the chosen lines can touch and say which line holds which lot.

    Locks every lot a chosen line binds, every lot the owner holds or shipped, and all
    other lots of those products; without ``lock`` (a preview) reads them unlocked.
    Returns the lots and the owner's holds by line.
    A hold several lines bind with nothing recording which one holds it is refused when
    one of them is chosen: no line may treat it as its own."""
    from celerp.services.pick import attribute_holds
    owned = await _memo_allocation_items(session, company_id, owner_id)
    seeds = {str(line_item_id(line_items[i])) for i in indices if line_item_id(line_items[i])}
    locked = await _lock_item_sku_lots(session, company_id, seeds | {p.entity_id for p in owned}, lock=lock)
    held = {eid: p.state for eid, p in locked.items()
            if p.state.get("status") == "reserved" and p.state.get("status_doc_id") == owner_id}
    by_line, _orphans, ambiguous = attribute_holds(line_items, held)
    for eid, binders in ambiguous.items():
        if set(binders) & set(indices):
            sku = str(locked[eid].state.get("sku") or "")
            raise HTTPException(status_code=409, detail=refusal(
                "lines.hold_ambiguous",
                f"{sku} is held for more than one line and nothing records which. "
                "Release those lines and reserve them again.", sku=sku))
    return locked, by_line


def _line_lot(line_items: list[dict], index: int, locked: dict[str, Projection]) -> Projection | None:
    """The locked lot line ``index`` binds, or None when it binds no item that exists."""
    return locked.get(str(line_item_id(line_items[index]) or ""))


def _stock_line(line_items: list[dict], index: int, locked: dict[str, Projection]) -> Projection | None:
    """The lot line ``index`` binds, or None for a line with no stock to act on (no item, or a
    service or charge item)."""
    proj = _line_lot(line_items, index, locked)
    if proj is None or is_non_stock_line(proj.state.get("inventory_type"), proj.state.get("sell_by")):
        return None
    return proj


def _named_lines(line_items: list[dict], indices) -> list[dict]:
    """The lines at ``indices``, each named by its number and label and carrying its line id."""
    return [{"line": i + 1, "name": line_label(line_items[i]), "line_id": line_items[i].get("line_id")}
            for i in indices]


def _skipped_lines(line_items: list[dict], indices: list[int], kind: str) -> list[dict]:
    """The lines at ``indices`` a line action leaves as they are (_named_lines); ``kind`` is a
    kind of LINE_SKIP_REASONS."""
    return [{**named, "kind": kind} for named in _named_lines(line_items, indices)]


def _skip_messages(action: str, skipped: list[dict], *, refuse: bool = False,
                   reasons: list[dict] | tuple = ()) -> list[dict]:
    """One message per kind in ``skipped`` naming its lines, as ``6 "GIA Certificate"``, in
    ``action``'s own words (LINE_SKIP_REASONS): the notice that they were left as they are,
    followed by ``reasons``, why lines left as unavailable could not be taken (_merged_reasons;
    unavailable is the last kind of the one action that has it, Fulfill). With
    ``refuse``, one message: the reason for each kind that none of the chosen lines is one the
    action acts on, then the action's next step once (LINE_REFUSAL_NEXT), so no page can show
    the step apart from its reasons. A kind the action has no reason for is a KeyError, never
    another action's wording."""
    kinds = LINE_SKIP_REASONS[action]
    unknown = {s["kind"] for s in skipped} - set(kinds)
    if unknown:
        raise KeyError(f"{action} has no skip reason for {sorted(unknown)}")
    messages = []
    for kind, keys in kinds.items():
        of_kind = [s for s in skipped if s["kind"] == kind]
        if of_kind:
            key = f"{keys[refuse]}_{'one' if len(of_kind) == 1 else 'many'}"
            messages.append(catalog_refusal(key, lines=", ".join(line_name(s["line"], s["name"]) for s in of_kind)))
    messages += _merged_reasons(reasons)
    if refuse:
        step = catalog_refusal(f"{LINE_REFUSAL_NEXT[action]}_{'one' if len(skipped) == 1 else 'many'}")
        return [catalog_refusal("lines.reasons_then_next", reasons=messages, next=step)]
    return messages


def _acting_lines(line_items: list[dict], indices: list[int], locked: dict[str, Projection],
                  action: str) -> tuple[list[int], list[int], list[dict]]:
    """Which chosen lines the bulk line action ``action`` acts on: ``(acting, counted, skipped)``.

    A line with stock acts. A line whose item is not stock is skipped when the action has a
    reason for leaving a service (LINE_SKIP_REASONS) and otherwise counted (Ship counts it
    shipped); a line with no item is skipped (one whose
    item no longer exists never gets here: _lock_item_sku_lots refuses it as stock changed). A choice of lines none of which acts or counts is refused, naming them.
    With no ``indices`` (lots chosen by item) nothing is skipped or refused."""
    count_service = "service" not in LINE_SKIP_REASONS[action]
    acting: list[int] = []
    counted: list[int] = []
    no_item: list[int] = []
    service: list[int] = []
    for i in indices:
        if _stock_line(line_items, i, locked) is not None:
            acting.append(i)
        elif _line_lot(line_items, i, locked) is None:
            no_item.append(i)
        else:
            (counted if count_service else service).append(i)
    skipped = _skipped_lines(line_items, no_item, "no_item") + _skipped_lines(line_items, service, "service")
    if indices and not acting and not counted:
        _refuse_skipped(action, skipped)
    return acting, counted, skipped


def _refuse_skipped(action: str, skipped: list[dict], status_code: int = 422,
                    reasons: list[dict] | tuple = ()) -> None:
    """Refuse a choice every line of which ``action`` leaves as it is, naming them: with the
    action's refusal, its next step in the same message, when no chosen line was one it could
    act on; otherwise with its notices (and ``reasons``, as _skip_messages), as there was
    nothing to change."""
    kinds = LINE_SKIP_REASONS[action]
    msgs = _skip_messages(action, skipped, refuse=all(kinds[s["kind"]][1] for s in skipped), reasons=reasons)
    raise HTTPException(status_code=status_code, detail={**msgs[0], "also": msgs[1:]})


def _line_plan(
    line_items: list[dict], index: int, locked: dict[str, Projection], by_line: dict[int, list[str]],
    owner_id: str, company_settings: dict, remaining: dict[str, float], location_id: str | None = None,
) -> tuple[list[tuple[dict, float, bool]], float, list[dict], list[dict]]:
    """Plan line ``index`` against the locked lots: ``(draws, shortfall, own holds,
    passed-over lots)``.

    The line takes its own holds first, then its free bound lot, then (when the product may
    be split across lots) free lots of the same product in pick order. ``remaining`` is
    shared by every line of one operation, so two lines never take the same stock. A lot
    that may not be split is never taken in part; the lots passed over for that are the
    last element, so a shortfall they caused can say so. With ``location_id`` only lots at
    that location are drawn, the line's own holds and bound lot included."""
    from celerp.services.pick import as_lot, line_draw_sources, plan_line_draws, resolve_pick_method
    from celerp_inventory.projections import demand_claim
    bound = locked[str(line_item_id(line_items[index]))]
    lots = {eid: as_lot(eid, p.created_at, p.state, demand_claim(p.state, owner_id)) for eid, p in locked.items()
            if location_id is None or _same_id(p.state.get("location_id"), location_id)}
    method = resolve_pick_method(bound.state, company_settings)
    own, primary, free = line_draw_sources(line_items, index, lots, by_line, method)
    needed = stock_quantity(line_items[index])
    skipped: list[dict] = []
    draws, short = plan_line_draws(needed, own=own, primary=primary, free=free, method=method,
                                   remaining=remaining, span=splitting_allowed(bound.state), skipped=skipped)
    return draws, short, own, skipped


async def _location_name(session, company_id, location_id) -> str:
    """The company location's name, or the id as given when it names none of them."""
    try:
        location = await session.get(Location, uuid.UUID(str(location_id)))
    except ValueError:
        location = None
    return location.name if location and str(location.company_id) == str(company_id) else str(location_id)


def _same_id(a, b) -> bool:
    try:
        return uuid.UUID(str(a)) == uuid.UUID(str(b))
    except ValueError:
        return False


def _unavailable(bound: Projection, owner_id: str) -> dict | None:
    """Why line stock bound to ``bound`` cannot be taken by ``owner_id``, or None when it can."""
    from celerp_inventory.projections import demand_claim
    st = bound.state
    if demand_claim(st, owner_id) is not None:
        return None
    sku, status = st.get("sku", ""), st.get("status", "")
    by = st.get("status_doc_number")
    if by and st.get("status_doc_id") != owner_id:
        if status in ("sold", "memo_out"):
            return shipped_elsewhere({by: [sku]})
        return refusal("lines.lot_held_by", f"{sku} is held by {by} (status: {status}).",
                       sku=sku, doc=by, status=status)
    return refusal("lines.lot_status", f"{sku} has status {status}.", sku=sku, status=status)


def _stands_in(bound: Projection, owner_id: str, draws: list) -> bool:
    """Whether a line's plan takes other stock in place of its bound lot, which went out
    on another record: that line's stock is gone, and no other lot may quietly replace it."""
    st = bound.state
    return (st.get("status") in ("sold", "memo_out") and st.get("status_doc_id") not in (None, "", owner_id)
            and any(lot.get("claim") != "reserved" for lot, _take, _full in draws))


def _merged_reasons(reasons: list[dict]) -> list[dict]:
    """``reasons`` (each _unavailable's) with the goods other documents shipped named in one
    reason, each document with its own lines, placed last so they end with the next step."""
    by_doc: dict[str, list[str]] = {}
    for r in reasons:
        for went in (r["params"]["went"] if r.get("message_key") == "lines.shipped_elsewhere" else ()):
            by_doc.setdefault(went["params"]["doc"], []).append(went["params"]["lines"])
    merged = [r for r in reasons if r.get("message_key") != "lines.shipped_elsewhere"]
    return merged + [shipped_elsewhere(by_doc)] if by_doc else merged


def _refuse_unavailable(reasons: list[dict]) -> None:
    """Refuse lines that cannot be taken, each with why (_merged_reasons)."""
    if reasons:
        reasons = _merged_reasons(reasons)
        text = " ".join(r["message"] for r in reasons)
        raise HTTPException(status_code=422, detail=refusal(
            "lines.unavailable", f"Not available: {text}", reasons=reasons))


def _carve_measures(line: dict, lot_state: dict, qty: float, unit_map: dict, *, whole_line: bool) -> dict:
    """The measures of a ``qty`` part carved off a lot. The part that is a line's whole
    quantity off its own bound lot takes the line's stated weight and pieces; any other
    part only the measure the lot is sold by; its other measure is unknown on both sides."""
    if whole_line:
        return _plan_line_carve({**line, "quantity": qty}, lot_state, unit_map)
    sell_by = lot_state.get("sell_by")
    return {"child_qty": qty,
            "child_weight": qty if is_weight_unit(sell_by, unit_map) else None,
            "child_pieces": qty if is_pieces_unit(sell_by, unit_map) else None}


async def _point_line_at(session, company_id, line: dict, item_id: str) -> None:
    """Bind ``line`` to a part split off its lot. A barcode the line carries becomes the part's
    own: the lot's code finds the goods left behind."""
    line["entity_id"] = line["item_id"] = item_id
    if line.get("barcode"):
        part = await session.get(Projection, {"company_id": uuid.UUID(str(company_id)), "entity_id": item_id})
        line["barcode"] = part.state.get("barcode")


async def _apply_split_plan(
    session, *, company_id, uid, owner: Projection, splits: list[dict], source: str, action: str,
) -> list[str]:
    """Carve each planned part off its lot, in plan order, and point each line that named
    the lot at its part. Each split is ``{"lot": Projection, "line": index or None, and the
    child measures}``; returns the part ids in the same order. ``action`` is the verb a
    lot that may not be split refuses with.

    Emits no status or transition event: each caller applies its own afterwards (fulfil
    ships the parts, reserve holds or frees them). The row lock that keeps two carves of
    one lot from losing an update lives in split_off_child, the one carve primitive. The
    line update is the owner's own event (``doc.updated`` or ``list.updated``)."""
    from celerp_inventory.routes import split_off_child

    state = owner.state
    new_lines = [dict(li) for li in state.get("line_items", [])]
    retargeted = False
    children: list[str] = []
    for split in splits:
        lot = split["lot"]
        try:
            child_eid, child_sku = await split_off_child(
                session, company_id=uuid.UUID(str(company_id)), user_id=uid, parent_proj=lot,
                child_qty=split["child_qty"], child_weight=split.get("child_weight"),
                child_pieces=split.get("child_pieces"), action=action,
            )
        except ValueError as exc:
            sku = str(lot.state.get("sku") or "")
            raise HTTPException(status_code=409, detail=catalog_refusal(
                "lines.cannot_split", sku=sku, reason=refusal_detail(exc)))
        children.append(child_eid)
        if split.get("line") is not None:
            li = new_lines[split["line"]]
            li["sku"] = child_sku
            await _point_line_at(session, company_id, li, child_eid)
            retargeted = True
    if retargeted:
        await emit_event(
            session, company_id=uuid.UUID(str(company_id)), entity_id=owner.entity_id,
            entity_type=owner.entity_type, event_type=f"{owner.entity_type}.updated",
            data={"fields_changed": {"line_items": {"old": state.get("line_items"), "new": new_lines}}},
            actor_id=uid, location_id=None, source=source,
            idempotency_key=str(uuid.uuid4()), metadata_={},
        )
        state["line_items"] = new_lines
    return children


async def _set_lot_status(session, *, company_id, uid, owner: Projection, lot_id: str,
                          line_id: str | None) -> None:
    """Hold ``lot_id`` for the owner's line ``line_id``, or with no line free it."""
    data: dict = {"new_status": "reserved" if line_id else "available"}
    if line_id:
        data.update({"source_doc_id": owner.entity_id,
                     "doc_number": owner.state.get("doc_number") or owner.state.get("ref_id") or "",
                     "source_line_entity_id": line_id})
    await emit_event(
        session, company_id=uuid.UUID(str(company_id)), entity_id=lot_id, entity_type="item",
        event_type="item.status.set", data=data, actor_id=uid, location_id=None,
        source="reservation", idempotency_key=str(uuid.uuid4()),
        metadata_={"doc_id": owner.entity_id},
    )


async def _held_lots(session, company_id, owner_id: str) -> dict[str, Projection]:
    """Every lot ``owner_id`` holds reserved, locked, whichever line (if any) it is held for.
    Goods it shipped or has out on memo are not holds and are left alone."""
    ids = [p.entity_id for p in await _memo_allocation_items(session, company_id, owner_id)]
    locked = await lock_projections(session, company_id, ids)
    return {eid: p for eid, p in sorted(locked.items())
            if p.state.get("status") == "reserved" and p.state.get("status_doc_id") == owner_id}


async def _draw_stamps(session, company_id, invoice_id: str, lot_ids: list[str]) -> dict[str, dict]:
    """The metadata of the latest draw stamp putting each lot onto ``invoice_id`` (``doc_id``
    the memo, ``source_line_id`` its line, ``invoice_line_id``, ``draw_id``). Only the draw
    writes a ``draw_id`` into a stamp; a lot with none is a legacy converted invoice's."""
    from celerp.models.ledger import LedgerEntry

    if not lot_ids:
        return {}
    rows = (await session.execute(select(LedgerEntry.entity_id, LedgerEntry.metadata_).where(
        LedgerEntry.company_id == company_id, LedgerEntry.entity_id.in_(lot_ids),
        LedgerEntry.event_type == "item.status.set",
        LedgerEntry.data["source_doc_id"].as_string() == invoice_id,
    ).order_by(LedgerEntry.id))).all()
    return {eid: meta for eid, meta in rows if (meta or {}).get("draw_id")}


async def _return_to_source_memo(session, *, company_id, uid, owner: Projection,
                                 line_ids: set[str] | None = None) -> tuple[list[dict], dict[str, list[dict]]]:
    """Give the goods of an invoice back to the memos they came from, for void, delete, bulk
    delete (every lot it holds out with the customer or sold) and Back to memo (the lots of the
    drawn lines ``line_ids``). Each drawn lot goes back on its own memo line, read from its draw
    stamp; a lot with no stamp goes to the memo the invoice was converted from. Each memo records
    the lines that came back and the takes they release (``doc.lines_returned``): every take onto
    this invoice when all its goods go back, and on Back to memo the takes of a memo none of
    whose lines stay on the invoice. A closed memo, or a legacy memo converted to this invoice,
    is live again. Returns the reopened memos (``{id, doc_number}``) and the released takes by
    memo. Locks memos before lots. Does not commit."""
    cid = uuid.UUID(str(company_id))
    legacy = None if line_ids is not None else await converted_from_memo(
        session, company_id, owner.entity_id, owner.state)
    held = [p.entity_id for p in await _memo_allocation_items(session, company_id, owner.entity_id)]
    stamps = await _draw_stamps(session, company_id, owner.entity_id, held)
    if line_ids is not None:
        held = [eid for eid in held if (stamps.get(eid) or {}).get("invoice_line_id") in line_ids]
    lines = [li for li in owner.state.get("line_items") or [] if isinstance(li, dict)]
    memo_ids = {(stamps.get(eid) or {}).get("doc_id") or legacy for eid in held}
    memo_ids |= {m for li in lines if (m := memo_of_line(li, None))
                 and (line_ids is None or li.get("line_id") in line_ids)}
    memo_ids |= {legacy}
    memos = await lock_projections(session, company_id, sorted(m for m in memo_ids if m))
    returned: dict[str, set[tuple[str, str]]] = {m: set() for m in memos}
    for eid, lot in sorted((await lock_projections(session, company_id, held)).items()):
        if lot.state.get("status_doc_id") != owner.entity_id or lot.state.get("status") not in ("memo_out", "sold"):
            continue
        stamp = stamps.get(eid) or {}
        memo = memos.get(stamp.get("doc_id") or legacy)
        if memo is None:
            continue
        meta = {"doc_id": owner.entity_id}
        if stamp:
            meta["source_line_id"] = stamp.get("source_line_id")
            returned[memo.entity_id].add((stamp["invoice_line_id"], stamp["draw_id"]))
        await emit_event(
            session, company_id=cid, entity_id=eid, entity_type="item", event_type="item.status.set",
            data={"new_status": "memo_out", "source_doc_id": memo.entity_id, "doc_number": _ref(memo)},
            actor_id=uid, location_id=None, source="memo_convert_undone",
            idempotency_key=str(uuid.uuid4()), metadata_=meta,
        )
    kept = {memo_of_line(li, None) for li in lines if line_ids is not None and li.get("line_id") not in line_ids}
    reopened, released = [], {}
    for memo_id, memo in memos.items():
        takes = [t for t in memo.state.get("invoiced_on") or []
                 if t.get("invoice_id") == owner.entity_id and not t.get("released")]
        if line_ids is None:
            release = takes
        elif memo_id in kept:
            release = []
        else:
            back = {d for _, d in returned[memo_id]}
            release = [t for t in takes if t["draw_id"] in back or any(ln.get("returned") for ln in t["lines"])]
        if returned[memo_id] or release:
            await emit_event(
                session, company_id=cid, entity_id=memo_id, entity_type="doc", event_type="doc.lines_returned",
                data={"invoice_id": owner.entity_id,
                      "lines": [{"invoice_line_id": li, "draw_id": d} for li, d in sorted(returned[memo_id])],
                      "release": [t["draw_id"] for t in release]},
                actor_id=uid, location_id=None, source="memo_return",
                idempotency_key=str(uuid.uuid4()), metadata_={"doc_id": owner.entity_id},
            )
            released[memo_id] = release
        restored = None
        if memo.state.get("status") == "closed" and returned[memo_id]:
            restored = memo.state.get("pre_close_status") or "final"
        elif memo.state.get("converted_to") == owner.entity_id:
            restored = memo.state.get("pre_convert_status")
        if restored:
            await emit_event(
                session, company_id=cid, entity_id=memo_id, entity_type="doc",
                event_type="doc.reopened", data={"restored_status": restored},
                actor_id=uid, location_id=None, source="api",
                idempotency_key=str(uuid.uuid4()), metadata_={"doc_id": owner.entity_id},
            )
            reopened.append({"id": memo_id, "doc_number": _ref(memo)})
    return reopened, released


async def _release_holds(session, *, company_id, uid, owner: Projection) -> list[str]:
    """Give back every lot the owner holds, for the terminal actions that end a record
    (void, delete, write-off, audit adjustment). Does not commit: it is part of the
    terminal's own transaction, so a refused terminal gives nothing back."""
    released = list(await _held_lots(session, company_id, owner.entity_id))
    for eid in released:
        await _set_lot_status(session, company_id=company_id, uid=uid, owner=owner, lot_id=eid, line_id=None)
    return released


async def _lock_item_sku_lots(
    session, company_id, item_ids: list[str] | set[str], *, lock: bool = True,
) -> dict[str, Projection]:
    """Lock selected items and every same-SKU lot in one deterministic batch; without
    ``lock`` (a preview, which carves nothing) read the same rows unlocked.

    Takes the company code namespace first: a partial line later carves a child lot, which
    needs that lock, and taking it after these item row locks would invert the canonical
    order (see lock_item_code_namespace).
    """
    from celerp.services.pick import in_recorded_order

    ids = {eid for eid in item_ids if eid}
    if not ids:
        return {}
    if lock:
        await lock_item_code_namespace(session, company_id)
    seeds = (await session.execute(select(Projection).where(
        Projection.company_id == company_id,
        Projection.entity_type == "item",
        Projection.entity_id.in_(ids),
    ))).scalars().all()
    skus = {str(row.state.get("sku") or "").strip() for row in seeds}
    skus.discard("")
    clauses = [Projection.entity_id.in_(ids)]
    if skus:
        clauses.append(Projection.state["sku"].as_string().in_(sorted(skus)))
    query = select(Projection).where(
        Projection.company_id == company_id,
        Projection.entity_type == "item",
        _sa.or_(*clauses),
    ).order_by(Projection.entity_id)
    rows = (await session.execute(
        (query.with_for_update() if lock else query).execution_options(populate_existing=True)
    )).scalars().all()
    locked = {row.entity_id: row for row in await in_recorded_order(session, company_id, rows)}
    for eid in ids:
        if eid not in locked:
            raise HTTPException(status_code=409, detail=catalog_refusal("documents.err_stock_changed"))
    return locked


def _plan_line_carve(line: dict, parcel_state: dict, unit_map: dict) -> dict | None:
    """Plan how to carve the invoiced portion off a parent parcel for an on-page split.

    Returns the child's split measures (quantity plus the weight/pieces the parcel is
    sold by), or None when the line takes the whole parcel (a full or over-invoiced
    line needs no split). Pure computation shared by fulfill and reserve so the carve
    rule lives once.
    """
    line_qty = float(line.get("quantity") or 0)
    available = float(parcel_state.get("quantity", 0))
    if not (line_qty + 1e-9 < available):
        return None
    sell_by = parcel_state.get("sell_by")
    # An explicit line measure is authoritative and is validated by split_off_child (which
    # rejects a weight/pieces that disagrees with child_qty). Only when the line omits it
    # do we derive it: for a parcel sold BY that measure the quantity IS the measure.
    line_weight = line.get("weight")
    line_pieces = line.get("pieces")
    return {
        "child_qty": line_qty,
        "child_weight": line_weight if line_weight is not None
        else (line_qty if is_weight_unit(sell_by, unit_map) else None),
        "child_pieces": line_pieces if line_pieces is not None
        else (line_qty if is_pieces_unit(sell_by, unit_map) else None),
    }


def _less_credited_line(line: dict, share: float) -> dict:
    """An invoice line cut to the ``share`` of it a credit note left to ship: its quantity,
    any part of that not drawn from stock (stock_quantity) and any weight or pieces it states,
    in proportion."""
    return {**line, **{qty_key: float(line[qty_key]) * share
                       for qty_key in ("quantity", "shopify_left_before", "weight", "pieces")
                       if line.get(qty_key) is not None}}


async def _fulfill_lines_impl(
    entity_id: str,
    indices: list[int],
    company_id: str,
    user,
    session: AsyncSession,
    *,
    commit: bool = True,
    preview: bool = False,
) -> dict:
    """Ship the lines at ``indices``. Valid for memo and invoice docs only. With ``preview``
    it plans the shipment by the same rule and answers what it would do, writing and locking
    nothing: the confirm runs it again under the locks and its binding refuses a changed outcome.

    Each line ships what it holds and, when that is short of its quantity, free stock as a
    reservation would take it; a line holding more than its quantity is refused until it is
    reserved again. Another line's hold is never shipped. A line ships once: one that has
    shipped is left as it is until its goods are taken back, and so is one whose goods are
    sold, held or out on another record; both are named in ``skipped`` (the latter with why,
    as _unavailable says it), and a choice none of
    whose lines ships is refused. A shortage on any line refuses the whole request. Inbound
    doc types (bill, consignment_in) must use POST /receive instead.
    """
    from celerp.services import auto_je

    row = await _get_doc(session, company_id, entity_id, for_update=not preview)
    state = row.state
    doc_type = state.get("doc_type", "")

    allowed_statuses = FULFILLABLE_STATUSES.get(doc_type)
    if allowed_statuses is None:
        raise HTTPException(status_code=422, detail=t("documents.err_deliver_type"))
    if state.get("status") not in allowed_statuses:
        raise HTTPException(status_code=409, detail=refusal(
            "lines.fulfil_status", f"Lines cannot be fulfilled while this record's status is {state.get('status')}.",
            doc_status=state.get("status")))

    line_items = state.get("line_items", [])
    locked, by_line = await _line_stock(session, company_id, entity_id, line_items, indices, lock=not preview)
    indices, counted, left = _acting_lines(line_items, indices, locked, "fulfill")
    _out, line_of = await _lots_out(session, company_id, entity_id, state, locked.values())
    already = [i for i in indices if i in set(line_of.values())]
    indices = [i for i in indices if i not in already]
    service_lines = set(counted)
    unit_map = build_unit_map(await read_company_units(session, company_id)) if preview else await _get_unit_map(session, company_id)
    company = await session.get(Company, company_id)
    company_settings = (company.settings or {}) if company else {}
    ship_from = state.get("from_location_id") or None

    blocked: list[str] = []
    # Lines whose goods are not free to ship, each with why (_unavailable).
    unavailable: dict[int, dict] = {}
    remaining: dict[str, float] = {}
    # (line index, lot, quantity taken, whole lot) in plan order.
    shipments: list[tuple[int, Projection, float, bool]] = []
    # An invoice ships what it invoiced less what issued credit notes credited; a line
    # ships whole once, so nothing of it has shipped yet when it gets here.
    credited = ((await auto_je.credited_quantities(session, company_id, [entity_id])).get(entity_id, {})
                if doc_type == "invoice" else {})
    plan_items = list(line_items)
    for idx in indices:
        bound = _stock_line(line_items, idx, locked)
        line = line_items[idx]
        sku = bound.state.get("sku", "")
        line_qty = invoiced = stock_quantity(line)
        if (cut := credited.get(idx, 0.0)) > 1e-9:
            if invoiced - cut <= 1e-9:
                raise HTTPException(status_code=422, detail=(
                    t("documents.err_sku_nothing_left_ship_invoiced_invoiced", sku=sku, invoiced=f'{invoiced:g}', cut=f'{cut:g}')))
            line = plan_items[idx] = _less_credited_line(line, (invoiced - cut) / invoiced)
            line_qty = invoiced - cut
        planned_before = dict(remaining)
        draws, short, own, skipped = _line_plan(
            plan_items, idx, locked, by_line, entity_id, company_settings, remaining, ship_from)
        held = sum(lot["quantity"] for lot in own)
        if held > invoiced + 1e-9:
            blocked.append(f"{sku}: holds {held:g} for a line of {invoiced:g}; reserve the line again first")
            continue
        if short > 1e-9 or _stands_in(bound, entity_id, draws):
            if reason := _unavailable(bound, entity_id):
                # Left as it is: what it planned to take stays free for the other lines.
                unavailable[idx] = reason
                remaining.clear()
                remaining.update(planned_before)
            elif skipped and short > 1e-9:
                raise HTTPException(status_code=409, detail=splitting_off(
                    str(skipped[0]["state"].get("sku") or sku), "ship"))
            elif ship_from:
                name = await _location_name(session, company_id, ship_from)
                raise HTTPException(status_code=409, detail=refusal(
                    "lines.short_at_location",
                    f"Only {line_qty - short:g} of {line_qty:g} {sku} is at {name}, where this document "
                    f"ships from. Move stock to {name} first, or ship it from another location.",
                    sku=sku, needed=f"{line_qty:g}", available=f"{line_qty - short:g}", location=name))
            else:
                blocked.append(f"{sku}: insufficient stock - invoiced {line_qty:g}, available {line_qty - short:g}")
            continue
        for lot, take, full in draws:
            proj = locked[lot["entity_id"]]
            if full and proj.entity_id == line_item_id(line) and abs(take - float(line.get("quantity") or 0)) <= 1e-9:
                # Taking a whole lot as the whole line: the secondary measures the line
                # states (not the sell-by one) must match the lot exactly.
                sell_by = proj.state.get("sell_by")
                checks = []
                if not is_pieces_unit(sell_by, unit_map):
                    checks.append(("pcs", (proj.state.get("attributes") or {}).get("pieces"), line.get("pieces")))
                if not is_weight_unit(sell_by, unit_map):
                    checks.append(("weight", proj.state.get("weight"), line.get("weight")))
                bad = next(((n, held_qty, stated_qty) for n, held_qty, stated_qty in checks
                            if held_qty is not None and stated_qty is not None
                            and abs(float(stated_qty) - float(held_qty)) > 1e-9), None)
                if bad:
                    blocked.append(f"{sku}: invoicing the whole quantity must take all {to_float(bad[1]):g} {bad[0]} "
                                   f"(got {to_float(bad[2]):g})")
                    continue
            shipments.append((idx, proj, take, full))

    # A shortage, a non-splittable part or a line holding too much refuses the whole fulfil.
    if blocked:
        reasons = "; ".join(blocked)
        raise HTTPException(status_code=409, detail=refusal(
            "lines.cannot_fulfil", f"Cannot fulfill: {reasons}", reasons=reasons))
    drawn = [i for i in already if line_items[i].get("drawn_from")]
    left += (_skipped_lines(line_items, [i for i in already if i not in drawn], "shipped")
             + _skipped_lines(line_items, drawn, "drawn")) + [
        {**s, "reason": unavailable[s["line"] - 1]} for s in _skipped_lines(line_items, list(unavailable), "unavailable")]
    if left and not shipments and not service_lines:
        _refuse_skipped("fulfill", left, reasons=list(unavailable.values()))

    now_dt = datetime.now(timezone.utc)
    now = now_dt.isoformat()
    cid = uuid.UUID(str(company_id))
    uid = user.id
    fulfillment_date = business_date_at(now_dt, company_settings.get("timezone"))

    # Goods another open invoice set aside take that invoice's cost with them: read
    # while the lots still hold what this shipment takes, before any carve.
    _fulfill_tag = f"fulfill-{int(state.get('fulfill_cycle') or 0)}:l" + "-".join(
        str(i) for i in sorted({idx for idx, _proj, _take, _full in shipments}))
    taken_from: list[dict] = []
    if doc_type == "invoice" and shipments and await auto_je.recognized_cogs(session, cid, entity_id) is not None:
        taken: dict[str, float] = {}
        for _idx, proj, take, _full in shipments:
            taken[proj.entity_id] = taken.get(proj.entity_id, 0.0) + take
        moving = await auto_je.moved_costs(session, cid, doc_id=entity_id, cycle_tag=_fulfill_tag, taken=taken)
        taken_from = await auto_je.create_for_cost_moves(
            session, company_id=cid, user_id=uid, doc_id=entity_id,
            doc_number=state.get("doc_number") or state.get("ref_id") or entity_id,
            cycle_tag=_fulfill_tag, moving=moving, ts=fulfillment_date, post=not preview)
    if doc_type == "invoice":
        # A lot shipped whole is gone for every other invoice naming it, including one that
        # held none of it at a cost: name those too.
        whole = {proj.entity_id: proj for _idx, proj, _take, full in shipments if full}
        told = {(m["lot_id"], m["doc_id"]) for m in taken_from}
        for lot_id, docs in (await auto_je.other_invoices_naming(session, cid, entity_id, whole)).items():
            lot = whole[lot_id].state or {}
            taken_from += [auto_je.taken_entry(sku=lot.get("sku"), name=lot.get("name"),
                                               takes=auto_je.LotTaken.ALL.value, lot_id=lot_id,
                                               doc_id=d["doc_id"], doc_number=d["doc_number"])
                           for d in docs if (lot_id, d["doc_id"]) not in told]

    # The doc's fulfillment_status, from the plan. Service lines count as fulfilled (they are
    # rendered, not drawn from stock) so a service-only or mixed doc can reach "fulfilled".
    # A lot another line binds and this shipment takes whole ships with it.
    fulfilled_lines: set[int] = set(service_lines) | {idx for idx, _proj, _take, _full in shipments}
    whole = {proj.entity_id for _idx, proj, _take, full in shipments if full}
    all_statuses: list[str] = []
    for _idx, li in enumerate(line_items):
        li_eid = line_item_id(li)
        if not li_eid:
            continue
        if _idx in fulfilled_lines or li_eid in whole:
            all_statuses.append("memo_out")
        else:
            li_proj = await session.get(Projection, {"company_id": company_id, "entity_id": li_eid})
            all_statuses.append(li_proj.state.get("status", "available") if li_proj else "available")
    doc_fulfillment_status = "fulfilled" if all_statuses and all(s in ("memo_out", "sold") for s in all_statuses) else "partial"
    if preview:
        # A lot carved off is new each time, so the preview names only the lots shipped whole.
        return {"fulfillment_status": doc_fulfillment_status, "taken_from": taken_from, "skipped": left,
                "fulfilled": [proj.entity_id for _idx, proj, _take, full in shipments if full]}

    # A part of a lot ships as its own lot carved off first; a line whose bound lot is
    # carved names the carved part from then on.
    splits = [{"lot": proj, "line": idx if proj.entity_id == line_item_id(line_items[idx]) else None,
               **_carve_measures(plan_items[idx], proj.state, take, unit_map,
                                 whole_line=proj.entity_id == line_item_id(line_items[idx])
                                 and abs(take - float(plan_items[idx].get("quantity") or 0)) <= 1e-9)}
              for idx, proj, take, full in shipments if not full]
    children = iter(await _apply_split_plan(
        session, company_id=company_id, uid=uid, owner=row, splits=splits, source="fulfillment", action="ship"))

    total_cogs = Decimal(0)
    shipped: list[str] = []
    currency = await auto_je.company_currency(session, company_id)
    for idx, proj, take, full in shipments:
        lot_id = proj.entity_id if full else next(children)
        lot = await session.get(Projection, {"company_id": company_id, "entity_id": lot_id})
        # Each lot ships at what the books carry it at, to the cent (lot_origin.booked_value).
        total_cogs = money_total((total_cogs, round_money(auto_je.lot_cost_of_sale(lot.state), currency)))
        shipped.append(lot_id)
        await emit_event(
            session,
            company_id=cid,
            entity_id=lot_id,
            entity_type="item",
            event_type="item.fulfilled",
            data={
                "source_doc_id": entity_id,
                "doc_number": state.get("doc_number") or state.get("ref_id") or "",
                "quantity_fulfilled": take,
                "fulfilled_by": str(uid),
                "doc_type": doc_type,
                "ts": fulfillment_date,
            },
            actor_id=uid,
            location_id=None,
            source="fulfillment",
            idempotency_key=str(uuid.uuid4()),
            metadata_={"doc_id": entity_id, "line_index": idx,
                       "source_line_id": line_items[idx].get("line_id")},
        )

    # True up the invoice's recognized COGS to the actual cost of what it shipped.
    if doc_type == "invoice" and shipped:
        try:
            await auto_je.reconcile_doc_cogs(
                session, company_id=cid, user_id=uid, doc_id=entity_id,
                cycle_tag=_fulfill_tag,
                ts=fulfillment_date, trigger="doc.fulfilled",
            )
        except Refused as exc:
            raise HTTPException(status_code=409, detail=refusal_detail(exc)) from exc


    done_eids = shipped + [str(line_item_id(line_items[i])) for i in sorted(service_lines)]
    fulfilled_brief = _line_item_brief(line_items, done_eids)
    if doc_fulfillment_status == "fulfilled":
        doc_event_type = "doc.fulfilled"
        doc_event_data: dict = {
            "fulfilled_items": fulfilled_brief,
            "fulfilled_by": str(uid),
            "fulfilled_at": now,
            "strategy": "per_line",
            "total_cogs": stored_parts(total_cogs),
            "ts": fulfillment_date,
        }
    else:
        doc_event_type = "doc.partially_fulfilled"
        # Lines on the doc not in this fulfill batch are still pending.
        unfulfilled_brief = _line_item_brief(
            line_items, [line_item_id(li) for _idx, li in enumerate(line_items)
                         if line_item_id(li) and _idx not in fulfilled_lines])
        doc_event_data = {
            "fulfilled_items": fulfilled_brief,
            "unfulfilled_items": unfulfilled_brief,
            "fulfilled_by": str(uid),
            "fulfilled_at": now,
            "strategy": "per_line",
            "ts": fulfillment_date,
        }

    await emit_event(
        session,
        company_id=cid,
        entity_id=entity_id,
        entity_type="doc",
        event_type=doc_event_type,
        data=doc_event_data,
        actor_id=uid,
        location_id=None,
        source="fulfillment",
        idempotency_key=str(uuid.uuid4()),
        metadata_={},
    )

    if commit:
        await session.commit()
    return {"fulfillment_status": doc_fulfillment_status, "fulfilled": shipped, "taken_from": taken_from,
            "skipped": left}


def binds_its_outcome(model: type) -> bool:
    """Whether requests of ``model`` are a stock line action's, bound to the outcome of its
    preview (outcome_binding). The memo draw binds its request instead (draw_problems)."""
    return issubclass(model, FulfillLinesRequest) and not issubclass(model, InvoiceLinesRequest)


def _taken_back_notice(taken_back: list[dict]) -> dict:
    """The message naming the shipped lines a line action took back into stock, reversing
    their shipment."""
    key = f"documents.taken_back_{'one' if len(taken_back) == 1 else 'many'}"
    return catalog_refusal(key, lines=", ".join(line_name(s["line"], s["name"]) for s in taken_back))


def _line_action_answer(action: str, result: dict, chosen: list[str], *, binds: bool) -> dict:
    """``result`` of the line action ``action`` on the lines ``chosen`` (their line ids), with
    the lines it acted on (``acted``), the notices naming the lines it left and the shipped
    lines it took back, and with ``binds`` its ``binding`` (outcome_binding). The lines it
    left are listed in line order."""
    if result.get("skipped"):
        result["skipped"] = sorted(result["skipped"], key=lambda s: s["line"])
    left = {s["line_id"] for s in result.get("skipped") or []}
    result["acted"] = [lid for lid in chosen if lid not in left]
    if result.get("skipped"):
        result["skipped_notice"] = _skip_messages(
            action, result["skipped"], reasons=[s["reason"] for s in result["skipped"] if s.get("reason")])
    if result.get("taken_back"):
        result["taken_back_notice"] = [_taken_back_notice(result["taken_back"])]
    if binds:
        result["binding"] = outcome_binding(result)
    return result


@contextmanager
def _no_commit(session):
    """Refuse any commit on ``session`` inside the block: a preview's writes are rolled back."""
    def refuse(sync_session):
        # A savepoint's release is not a commit: the rollback still undoes it.
        if not sync_session.in_nested_transaction():
            raise RuntimeError("a line action preview may not commit")
    sync = session.sync_session
    _sa.event.listen(sync, "before_commit", refuse)
    try:
        yield
    finally:
        _sa.event.remove(sync, "before_commit", refuse)


async def _line_action(session, company_id, user, owner: Projection, action: str,
                       body: FulfillLinesRequest, run, select_lines=None,
                       operation: tuple[str, str] | None = None) -> dict:
    """Run one line action on ``owner`` once per key: resolve the chosen lines (with
    ``select_lines``, by default _selected_line_indices), call ``run(indices)`` and record
    the request and its result, even when it changed nothing, so the same key replays that
    result and a different request under it is refused. The result names the lines it acted
    on (``acted``) beside those it left (``skipped``). With ``body.dry_run`` the action runs
    the same way and all it wrote is rolled back unrecorded, so a preview is the action's own
    answer, never a second rule. An action that binds its outcome (binds_its_outcome) answers
    with its ``binding``, and sent with a binding refuses, changing nothing, when its own
    differs. ``operation``: the key and digest of
    the caller's own request, when it is not ``body``."""
    key, digest = operation or _operation(f"{action}-lines", owner.entity_id, body)
    record_id = f"line_action:{_step_id(key)}"
    if (done := await _earlier_run(session, company_id, key, event_type="line_action.recorded",
                                   entity_id=record_id, digest=digest)) is not None:
        return done
    line_items = owner.state.get("line_items", [])
    indices = (select_lines or _selected_line_indices)(line_items, body)
    removes = action == "back_to_memo"
    if not removes:
        refuse_drawn_line_action(owner.state, indices)
    if owner.state.get("doc_type") == "memo" and action in ("fulfill", "reserve", "set-available", "revert"):
        numbers = await _current_doc_numbers(session, company_id, {t["invoice_id"] for t in memo_draws(owner.state)})
        refuse_drawn_memo_line_action(owner.state, indices, {i: n for i, (n, _) in numbers.items()})
    # Read before the action: Back to memo takes its lines off.
    chosen = [str(lid) for i in indices if (lid := line_items[i].get("line_id"))]
    binds_outcome = binds_its_outcome(type(body))
    if body.dry_run:
        with _no_commit(session):
            try:
                return _line_action_answer(action, await run(indices), chosen, binds=binds_outcome)
            finally:
                await session.rollback()
    result = _line_action_answer(action, await run(indices), chosen, binds=binds_outcome)
    if binds_outcome and body.binding is not None and body.binding != result["binding"]:
        await session.rollback()
        raise HTTPException(status_code=409, detail=refusal(
            "lines.preview_differs",
            "The lines changed after the preview, so nothing was changed. Check the new preview, then confirm again."))
    await emit_event(
        session, company_id=uuid.UUID(str(company_id)), entity_id=record_id,
        entity_type="line_action", event_type="line_action.recorded",
        data={"owner_id": owner.entity_id, "action": action, "line_ids": result["acted"]},
        actor_id=user.id, location_id=None, source="api",
        idempotency_key=key, metadata_={"request": digest, "result": result},
    )
    await session.commit()
    return result


@router.post("/{entity_id}/fulfill-lines", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "idempotency_key"}, summary="Ship chosen lines of an invoice or memo.")
@answers_with("fulfillment_status", "fulfilled", "taken_from", *_STOCK_ANSWER)
async def fulfill_lines(
    entity_id: str,
    body: FulfillLinesRequest,
    company_id: str = Depends(get_current_company_id),
    _: None = require_permission("fulfill_documents"),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Ship chosen lines of an invoice or memo in one request.

    A service line counts as shipped. A line with no inventory item, a line that has already
    shipped and a line whose goods are sold, held or out on another record are left as they
    are and listed in the answer's ``skipped`` (its number, name, kind and line id), with
    ``skipped_notice`` saying why, and for goods not free to ship where they are and what to do
    first; ``acted`` lists the lines it ships. A choice of only such
    lines is refused (422), naming them."""
    row = await _get_doc(session, company_id, entity_id, for_update=not body.dry_run)
    return await _line_action(
        session, company_id, user, row, "fulfill", body,
        lambda indices: _fulfill_lines_impl(entity_id, indices, company_id, user, session, commit=False,
                                            preview=body.dry_run))


async def _expand_invoice_line_allocations(
    session, company_id, doc_id: str, doc_state: dict,
    item_ids: list[str], fetched: dict[str, Projection], *, whole_lines: bool = True,
) -> set[int]:
    """The invoice lines the given lots were shipped on. With ``whole_lines`` each of those
    lines gives back every lot it shipped, so a lot named alone takes its whole line with it;
    without, the lots are exactly what the user chose (a line returned in part)."""
    from celerp.services import auto_je

    requested_indices: set[int] = set()
    for item_eid in list(item_ids):
        idx = await auto_je.doc_line_of_lot(session, company_id, doc_id, doc_state, item_eid, fetched[item_eid].state or {})
        if idx is None:
            raise HTTPException(status_code=409, detail=t("documents.err_legacy_delivery"))
        requested_indices.add(idx)
    if not whole_lines:
        return requested_indices
    requested_skus = {
        str((doc_state.get("line_items") or [])[idx].get("sku") or "").strip()
        for idx in requested_indices if 0 <= idx < len(doc_state.get("line_items") or [])
    }
    for item in await _memo_allocation_items(session, company_id, doc_id):
        idx = await auto_je.doc_line_of_lot(session, company_id, doc_id, doc_state, item.entity_id, item.state or {})
        if idx is None:
            if item.entity_id not in item_ids and str((item.state or {}).get("sku") or "").strip() in requested_skus:
                raise HTTPException(status_code=409, detail=t("documents.err_legacy_delivery"))
            continue
        if idx in requested_indices and item.entity_id not in fetched:
            fetched[item.entity_id] = item
            item_ids.append(item.entity_id)
    return requested_indices

async def _refuse_unship_of_goods_back(session, company_id, to_revert: list[str], fetched: dict[str, Projection]) -> None:
    """Un-shipping a sold lot puts every unit it holds back into stock, so a lot some of whose
    units already came back on a credit note cannot be un-shipped: its units would count twice
    and the sale's cost would be taken back twice. Refused with the way out: undo the return
    on the credit note first. ``to_revert`` is the final list of lots the un-ship reverses
    (on an invoice, after the line expansion); the units back are fulfill.returned_from's."""
    from celerp.services.fulfill import returned_from

    back = await returned_from(session, company_id, list(to_revert))
    came = [(str(fetched[eid].state.get("sku") or eid), back[eid][0])
            for eid in to_revert if eid in back and back[eid][0] > 0]
    if came:
        sku, units = came[0]
        qty = f"{units.normalize():f}"
        raise HTTPException(status_code=409, detail=refusal(
            "lines.unship_goods_came_back",
            f"{sku}: {qty} already came back on a credit memo. Undo that return first, then take the sale back.",
            sku=sku, qty=qty))


async def _reverse_whole_lines(
    session,
    *,
    company_id,
    cid,
    uid,
    entity_id: str,
    state: dict,
    doc_type: str,
    to_revert: list[str],
    fetched: dict[str, Projection],
    returned_brief: list[dict] | None = None,
    whole_lines: bool = True,
) -> tuple[str, Callable[[], Awaitable[None]]]:
    """Reverse whole-line fulfillment: restore each lot to stock, recompute the doc's
    fulfillment status and log the doc-level revert. Emits events only - the caller owns
    the commit. Returns the doc's fulfillment status and the invoice's COGS true-up, which
    the caller awaits once the lots are where they will stay: a lot set available takes
    its line's cost of sales back, a lot reserved to the doc again keeps it.

    Shared by revert-lines (Set as available on sold/memo lines) and reserve-lines
    (Set as reserved on a line this doc already shipped: reverse, then reserve).
    ``whole_lines`` is passed on to _expand_invoice_line_allocations.
    """
    from celerp.services import auto_je

    reversed_line_indices: set[int] = set()
    if doc_type == "invoice" and to_revert:
        reversed_line_indices = await _expand_invoice_line_allocations(
            session, company_id, entity_id, state, to_revert, fetched, whole_lines=whole_lines,
        )
    # Judged on the final set: the expansion may have added the other lots of a named line.
    await _refuse_unship_of_goods_back(session, company_id, to_revert, fetched)
    now_dt = datetime.now(timezone.utc)
    company = await session.get(Company, company_id)
    settings = (company.settings or {}) if company else {}
    reversal_date = business_date_at(now_dt, settings.get("timezone"))
    for item_eid in to_revert:
        item_proj = fetched[item_eid]
        qty = float(item_proj.state.get("quantity", 0))
        await emit_event(
            session,
            company_id=cid,
            entity_id=item_eid,
            entity_type="item",
            event_type="item.fulfillment_reversed",
            data={
                "source_doc_id": entity_id,
                "doc_number": state.get("doc_number") or state.get("ref_id") or "",
                "quantity_restored": qty,
                "reversed_by": str(uid),
                "reason": "per_line_revert",
                "doc_type": doc_type,
                "ts": reversal_date,
            },
            actor_id=uid,
            location_id=None,
            source="fulfillment",
            idempotency_key=str(uuid.uuid4()),
            metadata_={"doc_id": entity_id},
        )
    async def reconcile() -> None:
        if not reversed_line_indices:
            return
        _lines = "-".join(str(i) for i in sorted(reversed_line_indices))
        try:
            await auto_je.reconcile_doc_cogs(
                session, company_id=cid, user_id=uid, doc_id=entity_id,
                cycle_tag=f"reverse-{int(state.get('fulfill_cycle') or 0)}:l{_lines}",
                ts=reversal_date, trigger="doc.fulfillment_reversed",
            )
        except Refused as exc:
            raise HTTPException(status_code=409, detail=refusal_detail(exc)) from exc

    # Optimistically compute doc fulfillment_status. A line drawn from a memo went out on
    # the memo, not by this document's delivery, so its lots never count as delivered here.
    newly_available = set(to_revert)
    line_items = state.get("line_items", [])
    all_statuses: list[str] = []
    for li in line_items:
        li_eid = li.get("entity_id") or li.get("item_id") or ""
        if not li_eid or li.get("drawn_from"):
            continue
        if li_eid in newly_available:
            all_statuses.append("available")
        else:
            li_proj = await session.get(Projection, {"company_id": company_id, "entity_id": li_eid})
            all_statuses.append(li_proj.state.get("status", "available") if li_proj else "available")

    # A revert is logged as a revert (naming the reverted items), regardless of whether the
    # doc lands fully unfulfilled or stays partially fulfilled. The doc status reflects what
    # remains; the activity entry reflects the action taken.
    reverted_brief = _line_item_brief(line_items, to_revert)
    doc_event_data = {
        "reversed_items": reverted_brief,
        "reversed_by": str(uid),
        "reason": "per_line_revert",
        "ts": reversal_date,
    }
    if returned_brief:
        # Part-returned lots: named separately from whole-line reverts, because the line
        # itself is still out (for the balance the customer kept).
        doc_event_data["partially_returned_items"] = returned_brief
    if any(s in ("memo_out", "sold") for s in all_statuses):
        doc_fulfillment_status = "partial"
        doc_event_type = "doc.partially_reverted"
    else:
        doc_fulfillment_status = "unfulfilled"
        doc_event_type = "doc.fulfillment_reversed"

    await emit_event(
        session,
        company_id=cid,
        entity_id=entity_id,
        entity_type="doc",
        event_type=doc_event_type,
        data=doc_event_data,
        actor_id=uid,
        location_id=None,
        source="fulfillment",
        idempotency_key=str(uuid.uuid4()),
        metadata_={},
    )

    return doc_fulfillment_status, reconcile


def _revert_selection(line_items: list[dict], body: FulfillLinesRequest) -> list[int]:
    """The lines a revert names. A ``line_entity_ids`` body, which picks lines by the item
    they bind, names the lots to take back themselves (a lot drawn from another lot of a
    line's product is on no line), so it selects no line; the lots are proved one by one
    instead."""
    if body.line_entity_ids and not body.line_ids:
        return []
    return _selected_line_indices(line_items, body)


def _return_order(lots: list[Projection], bound: str | None) -> list[Projection]:
    """The order a part of a line comes back in: lots drawn from elsewhere first, the
    line's own lot last, so the line keeps naming what is still out."""
    return sorted(lots, key=lambda p: (p.entity_id == bound, p.entity_id))


def _carve(lots: list[Projection], bound: str | None, qty: float) -> tuple[list[Projection], Projection | None, float]:
    """How *qty* of a line comes off the lots it has out, in _return_order: the lots that go
    whole, and the one lot only part of which goes with that part's quantity (None, 0 when
    whole lots cover it)."""
    whole: list[Projection] = []
    remaining = float(qty)
    for proj in _return_order(lots, bound):
        if remaining <= 1e-9:
            break
        lot_qty = float(proj.state.get("quantity") or 0)
        if remaining + 1e-9 < lot_qty:
            return whole, proj, remaining
        whole.append(proj)
        remaining -= lot_qty
    return whole, None, 0.0


async def _lots_out(session, company_id, entity_id: str, state: dict,
                    lots: Iterable[Projection]) -> tuple[dict[str, Projection], dict[str, int | None]]:
    """The lots this document has out (sold or on memo), and the line whose shipment sent
    each, None where nothing records it."""
    from celerp.services import auto_je

    out = {p.entity_id: p for p in lots
           if p.state.get("status_doc_id") == entity_id and p.state.get("status") in ("memo_out", "sold")}
    line_of = {eid: await auto_je.doc_line_of_lot(session, company_id, entity_id, state, eid, p.state)
               for eid, p in out.items()}
    return out, line_of


def _check_revert_status(state: dict) -> None:
    """Refuse taking goods back while the document's status does not allow it."""
    status = state.get("status")
    if status == "closed":
        raise HTTPException(status_code=409, detail=refusal(
            "lines.revert_closed", "Goods cannot be taken back on a closed record; reopen it first."))
    if status not in REVERTIBLE_STATUSES[state.get("doc_type", "")]:
        raise HTTPException(status_code=409, detail=refusal(
            "lines.revert_status", "Goods cannot be taken back while the record is in this status."))


async def _revert_lines_impl(row: Projection, body: RevertLinesRequest, indices: list[int], user, session,
                             *, holding: frozenset[int] | None = None) -> dict:
    """Take back what this document shipped, whole or in part, without committing.

    ``indices`` are the chosen lines: each gives back every lot it shipped. With none, the
    body picks lines by the item they bind and names the lots. Every lot is proved before anything changes: it is out
    (sold or on memo) for this document and its shipment's line can be told. Any line or
    lot that fails refuses the whole request. ``holding`` is given when the user chose Set as
    available, and the refusal names that action: a line in it gives back a hold elsewhere,
    so having nothing out is not an error for it, and a line outside it with nothing out is
    left as it is and named; the status is checked only when something is to come back."""
    set_available = holding is not None
    company_id = row.company_id
    entity_id = row.entity_id
    state = row.state
    doc_type = state.get("doc_type", "")
    if doc_type not in REVERTIBLE_STATUSES:
        raise HTTPException(status_code=422, detail=t("documents.err_undo_delivery_type"))
    if not set_available:
        _check_revert_status(state)

    line_items = state.get("line_items", [])
    quantities = body.quantities or {}
    keys = [str(line_items[i].get("line_id")) for i in indices] if indices else body.line_entity_ids
    unknown = [k for k in quantities if k not in keys]
    if unknown:
        raise HTTPException(
            status_code=422,
            detail=refusal("docs.undo_delivery_unknown_items",
                           f"quantities names items that are not in line_entity_ids: {', '.join(sorted(unknown))}",
                           items=", ".join(sorted(unknown))),
        )

    named = set(body.line_entity_ids)
    present = set((await session.execute(select(Projection.entity_id).where(
        Projection.company_id == company_id, Projection.entity_type == "item",
        Projection.entity_id.in_(named),
    ))).scalars().all()) if named else set()
    owned = {p.entity_id for p in await _memo_allocation_items(session, company_id, entity_id)}
    chosen_items = {str(line_item_id(line_items[i]) or "") for i in indices} - {""}
    locked = await _lock_item_sku_lots(session, company_id, owned | present | chosen_items)
    indices, _counted, left = _acting_lines(line_items, indices, locked, "revert")
    out, line_of = await _lots_out(session, company_id, entity_id, state, locked.values())

    def _sku(eid: str) -> str:
        return str(locked[eid].state.get("sku") or "") if eid in locked else ""

    def _unattributed(eid: str) -> dict:
        return refusal("lines.revert_unattributed",
                       f"{_sku(eid)} was shipped on this record but nothing records for which line",
                       sku=_sku(eid))

    errors: list[dict] = []
    idle: list[int] = []
    # (key the request names it by, lots it covers) per chosen line or legacy lot.
    groups: list[tuple[str, list[Projection], str | None]] = []
    # The lines with goods out that come back.
    out_lines: set[int] = set()
    if indices:
        chosen_skus = {str(line_items[i].get("sku") or "").strip() for i in indices} - {""}
        for eid, idx in line_of.items():
            if idx is None and (eid in chosen_items or _sku(eid).strip() in chosen_skus):
                errors.append(_unattributed(eid))
        for i in indices:
            lots = [out[eid] for eid, idx in line_of.items() if idx == i]
            name = line_items[i].get('sku') or line_items[i].get('description') or i + 1
            if not lots:
                if set_available and i not in holding:
                    idle.append(i)
                elif not set_available:
                    errors.append(refusal("lines.revert_nothing_out", f"{name}: nothing is out on this line",
                                          name=name))
                elif str(line_items[i].get("line_id")) in quantities:
                    errors.append(refusal("lines.revert_hold_whole", f"{name}: a hold is given back whole",
                                          name=name))
                continue
            groups.append((str(line_items[i].get("line_id")), lots, line_item_id(line_items[i])))
            out_lines.add(i)
    else:
        for eid in body.line_entity_ids:
            proj = locked.get(eid)
            if proj is None:
                errors.append(refusal("lines.revert_item_missing", f"{eid}: item not found", name=eid))
            elif proj.state.get("status") not in ("memo_out", "sold"):
                status = proj.state.get("status") or ""
                errors.append(refusal(
                    "lines.revert_not_out",
                    f"{_sku(eid) or eid}: only goods out on memo or sold can be taken back, "
                    f"this one is {status.replace('_', ' ')}", name=_sku(eid) or eid, status=status))
            elif eid not in out:
                errors.append(refusal("lines.revert_not_shipped_here",
                                      f"{_sku(eid) or eid}: was not shipped by this record", name=_sku(eid) or eid))
            elif line_of[eid] is None:
                errors.append(_unattributed(eid))
            else:
                groups.append((eid, [proj], eid))
                out_lines.add(line_of[eid])

    skipped = left + _skipped_lines(line_items, idle, "idle")
    to_revert: list[str] = []
    # lot -> quantity coming back, for lots where only part of it returns.
    partial_plan: dict[str, tuple[float, str]] = {}
    unit_map = await _get_unit_map(session, company_id) if quantities else {}
    for key, lots, bound in groups:
        label = str(lots[0].state.get("sku") or key)
        total = sum(float(p.state.get("quantity") or 0) for p in lots)
        back = quantities.get(key)
        if back is None or abs(back - total) <= 1e-9:
            to_revert.extend(p.entity_id for p in lots)
            continue
        if back <= 0:
            errors.append(refusal("lines.revert_quantity_positive",
                                  f"{label}: returned quantity must be greater than zero", name=label))
            continue
        if back > total + 1e-9:
            errors.append(refusal("lines.revert_more_than_out",
                                  f"{label}: cannot return {back:g} of {total:g} that went out",
                                  name=label, qty=f"{back:g}", total=f"{total:g}"))
            continue
        validate_line_quantity(back, lots[0].state.get("sell_by"), unit_map, label=label, require_positive=False)
        whole, part, part_qty = _carve(lots, bound, back)
        to_revert.extend(p.entity_id for p in whole)
        if part is None:
            continue
        if part.state.get("status") != "memo_out":
            status = part.state.get("status") or ""
            errors.append(refusal(
                "lines.revert_part_not_memo",
                f"{label}: only goods out on memo can be part-returned, this one is {status.replace('_', ' ')}",
                name=label, status=status))
        elif not splitting_allowed(part.state):
            raise HTTPException(status_code=409, detail=splitting_off(str(part.state.get("sku") or ""), "take_back"))
        else:
            partial_plan[part.entity_id] = (part_qty, key)

    if errors:
        reasons = "; ".join(e["message"] for e in errors)
        raise HTTPException(status_code=422, detail=refusal(
            "lines.cannot_set_available", f"Cannot set as available: {reasons}", reasons=errors)
            if set_available else
            refusal("lines.cannot_revert", f"Cannot take back: {reasons}", reasons=errors))
    # Set as available names the shipped lines it takes back; taking back is all Revert does.
    taken_back = {"taken_back": _named_lines(line_items, sorted(out_lines))} if set_available else {}
    if set_available:
        if not groups:
            return {"fulfillment_status": state.get("fulfillment_status"), "reverted": [], "partially_returned": [],
                    "skipped": skipped, **taken_back}
        _check_revert_status(state)

    cid = uuid.UUID(str(company_id))
    uid = user.id
    fetched = {eid: locked[eid] for eid in to_revert}

    # Partial returns first: split the returned amount off the lot that is out. The child
    # carries the returned goods and starts available (back in stock); the mother keeps the
    # remainder and stays memo_out, so what the customer still holds is never lost.
    returned_brief: list[dict] = []
    if partial_plan:
        from celerp_inventory.routes import split_off_child
        for parent_eid, (qty_back, key) in partial_plan.items():
            parent_proj = locked[parent_eid]
            _sb = parent_proj.state.get("sell_by") or ""
            _sku_p = parent_proj.state.get("sku", "")
            child_weight = qty_back if is_weight_unit(_sb, unit_map) else (body.weights or {}).get(key)
            child_pieces = qty_back if is_pieces_unit(_sb, unit_map) else (body.pieces or {}).get(key)
            try:
                child_eid, _child_sku = await split_off_child(
                    session, company_id=cid, user_id=uid, parent_proj=parent_proj,
                    child_qty=qty_back, child_weight=child_weight, child_pieces=child_pieces,
                    action="take_back",
                )
            except ValueError as exc:
                raise HTTPException(
                    status_code=409,
                    detail=catalog_refusal("docs.return_partial_failed",
                                           sku=_sku_p, reason=refusal_detail(exc)),
                )
            returned_brief.append({"item_id": child_eid, "sku": _sku_p, "quantity": qty_back})

    doc_fulfillment_status, reconcile = await _reverse_whole_lines(
        session, company_id=company_id, cid=cid, uid=uid, entity_id=entity_id, state=state,
        doc_type=doc_type, to_revert=to_revert, fetched=fetched, returned_brief=returned_brief,
        whole_lines=not indices,
    )
    await reconcile()
    return {
        "fulfillment_status": doc_fulfillment_status,
        "reverted": to_revert,
        # Lots that came back in part: the new in-stock parcel per part-returned line.
        "partially_returned": returned_brief,
        "skipped": skipped,
        **taken_back,
    }


@router.post("/{entity_id}/revert-lines", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "idempotency_key"}, summary="Take back goods that an invoice or memo shipped so they are available again.")
@answers_with("fulfillment_status", "reverted", "partially_returned", *_STOCK_ANSWER)
async def revert_lines(
    entity_id: str,
    body: RevertLinesRequest,
    company_id: str = Depends(get_current_company_id),
    _: None = require_permission("fulfill_documents"),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Take back goods this memo or invoice shipped (Set as available on shipped lines).

    Lines with no inventory item and service lines are left as they are and listed in the
    answer's ``skipped`` (each line's number, name, kind and line id), with ``skipped_notice``
    saying why. A choice of only such lines is refused (422), naming them.

    Inbound doc types (bill, consignment_in) must use DELETE /receive instead.
    """
    row = await _get_doc(session, company_id, entity_id, for_update=True)
    return await _line_action(
        session, company_id, user, row, "revert", body,
        lambda indices: _revert_lines_impl(row, body, indices, user, session),
        select_lines=_revert_selection)


# ── Invoice part of a memo ────────────────────────────────────────────────────
# A draw moves chosen units of an issued memo's lines onto a new or a draft invoice of the
# same customer. The goods stay with the customer: each lot is restamped onto the invoice,
# the invoice line keeps the memo line's price and records the line it came from, and the
# memo records what the draw took, so the rest stays on the memo and nothing bills twice.


class InvoiceLinesRequest(RevertLinesRequest):
    """Invoice goods out on a memo: ``line_ids`` names the memo lines and ``quantities`` the
    units of each to invoice, by line id (omitted: every unit the line has out)."""
    target_doc_id: str | None = Field(default=None, description=(
        "A draft invoice of the same customer to add the goods to; without it a new invoice is made."))
    dry_run: bool = Field(default=False, description=(
        "Answer what the draw would bill and leave on the memo, with its binding, and write nothing."))
    binding: str | None = Field(default=None, description=(
        "The binding of the preview the user confirmed: the draw is refused unless it is exactly that draw."))

    @model_validator(mode="after")
    def _names_lines_by_id(self):
        if self.line_entity_ids:
            raise ValueError("Name the memo lines by line id.")
        unknown = sorted(set(self.quantities or {}) - set(self.line_ids))
        if unknown:
            raise ValueError(f"quantities names lines that are not in line_ids: {', '.join(unknown)}")
        return self


@dataclass(frozen=True)
class _DrawSnapshot:
    """A memo and the target as a draw reads them: the lots each memo line (by index) has
    out, the decimal places of each line's unit, and the lots out on the memo that no line records."""
    memo: Projection
    target: Projection | None
    lots: dict[int, list[Projection]]
    loose: list[Projection]
    decimals: dict[int, int | None]

    def out(self, index: int) -> float:
        """The units memo line ``index`` has out: its lots' quantities, summed exactly in its unit."""
        return to_float(sum_quantities((p.state.get("quantity") for p in self.lots.get(index, [])), self.decimals.get(index)))

    def out_by_line(self) -> dict[str, float]:
        lines = self.memo.state.get("line_items") or []
        return {lines[i].get("line_id"): self.out(i) for i in self.lots}


# Memo line keys a drawn invoice line copies; its quantity, amount, lot and id are its own.
_DRAWN_LINE_KEYS = ("sku", "barcode", "name", "description", "unit", "sell_by", "unit_price", "discount_pct",
                    "tax_rate", "taxes")


def _refuse_not_memo(state: dict) -> None:
    if state.get("doc_type") != "memo":
        raise HTTPException(status_code=422, detail=refusal(
            "docs.draw_not_memo", "Only goods out on a memo can be invoiced this way."))


async def _draw_snapshot(session, company_id, memo: Projection, target: Projection | None, *,
                         lock: bool) -> _DrawSnapshot:
    owned = await _memo_allocation_items(session, company_id, memo.entity_id)
    lots = (await _lock_item_sku_lots(session, company_id, {p.entity_id for p in owned})).values() if lock else owned
    out, line_of = await _lots_out(session, company_id, memo.entity_id, memo.state, lots)
    by_line: dict[int, list[Projection]] = {}
    loose: list[Projection] = []
    for eid, index in sorted(line_of.items()):
        (loose if index is None else by_line.setdefault(index, [])).append(out[eid])
    unit_map = await _get_unit_map(session, company_id)
    lines = memo.state.get("line_items") or []
    decimals = {i: unit_decimals(lines[i].get("sell_by"), unit_map) for i in by_line if i < len(lines)}
    return _DrawSnapshot(memo, target, by_line, loose, decimals)


def _ref(row: Projection) -> str:
    return str(row.state.get("ref_id") or row.state.get("doc_number") or row.entity_id)


def _memo_payments_text(state: dict) -> str:
    """The payments standing on a document, as "$50.00 on 2026-03-02", joined."""
    return ", ".join(f"{fmt_money(p.get('amount'), state.get('currency'))} on {p.get('payment_date') or ''}".strip()
                     for p in state.get("payments") or []
                     if p.get("status", "active") == "active" and to_float(p.get("amount") or 0) > 0)


def _memo_payment_refusal(row: Projection, key: str, then: str) -> dict | None:
    """The refusal of a step that must wait until nothing is paid on the memo; None when nothing is."""
    memo, memo_ref = row.state, _ref(row)
    if to_float(memo.get("amount_paid") or 0) <= 0:
        return None
    paid, payments = fmt_money(memo.get("amount_paid"), memo.get("currency")), _memo_payments_text(memo)
    return refusal(key, f"Memo {memo_ref} has {paid} paid on it ({payments}). Refund or void what was paid on the "
                        f"memo first, then {then}.", memo=memo_ref, amount=paid, payments=payments)


def _terms_text(terms: dict, currency: str | None) -> str:
    """Document terms (document_terms) as a phrase, amounts in ``currency``."""
    parts = []
    if terms["discount_pct"] is not None:
        parts.append(f"a {terms['discount_pct']:g}% discount")
    if terms["doc_taxes"]:
        parts.append("taxes " + ", ".join(f"{code} {rate:g}%" for code, rate, _o, _c in terms["doc_taxes"]))
    if terms["tax_rate"]:
        parts.append(f"a tax rate of {terms['tax_rate']:g}%")
    if terms["unrated_tax"]:
        parts.append(f"a tax amount of {fmt_money(terms['unrated_tax'], currency)} with no rate")
    return ", ".join(parts) or "no discount or tax"


def draw_problems(snap: _DrawSnapshot, body: InvoiceLinesRequest, *,
                  everything: bool = False) -> tuple[list[dict], list[tuple[int, float]], list[dict]]:
    """Everything that stops this draw, in the one order the preview and the write report it,
    the chosen (memo line index, units) picks, and the chosen lines with no item, which the
    draw leaves on the memo and names (refused when every chosen line is one). A memo in a status goods cannot be invoiced
    from stops the check there: nothing else about it means anything. ``everything``: the draw
    is Invoice all, so no line chosen means nothing is out."""
    memo, target = snap.memo.state, snap.target
    memo_ref, currency = _ref(snap.memo), snap.memo.state.get("currency")
    problems: list[dict] = []
    if body.binding is not None and body.binding != preview_binding([snap.memo, snap.target], body):
        problems.append(refusal(
            "docs.draw_preview_differs",
            f"Memo {memo_ref}, the invoice or the lines and quantities chosen changed after the preview. "
            "Check the new preview, then confirm again.", memo=memo_ref))
    if memo.get("status") not in MEMO_DRAW_STATUSES:
        key = "documents.err_memo_nothing_out" if memo.get("status") == "converted" else "documents.err_memo_issue_first"
        return [*problems, refusal(key, t(key))], [], []
    if paid := _memo_payment_refusal(snap.memo, "docs.draw_memo_has_payment", "invoice its products"):
        problems.append(paid)

    lines = memo.get("line_items") or []
    index_of = {li.get("line_id"): i for i, li in enumerate(lines) if li.get("line_id")}
    quantities = body.quantities or {}
    picks: list[tuple[int, float]] = []
    no_item: list[int] = []
    if not body.line_ids:
        key = "documents.err_memo_nothing_out" if everything else "lines.none_selected"
        problems.append(refusal(key, t(key) if everything else "Choose at least one line."))
    for lid in body.line_ids:
        if lid not in index_of:
            problems.append(refusal("lines.not_on_document",
                                    "A line you chose is no longer on this record. Select Try again, then choose again."))
            continue
        i = index_of[lid]
        if not line_item_id(lines[i]):
            no_item.append(i)
            continue
        name = lines[i].get("sku") or lines[i].get("description") or i + 1
        out = snap.out(i)
        qty = float(quantities.get(lid, out))
        if not out:
            problems.append(refusal("docs.draw_line_not_shipped",
                                    f"{name} is not out on memo {memo_ref}, so there is nothing to invoice. "
                                    "If it has not been shipped yet, select the line and use Set as shipped first.",
                                    name=name, memo=memo_ref))
        elif qty <= 0:
            problems.append(refusal("docs.draw_quantity_positive",
                                    f"{name}: the quantity to invoice must be greater than zero.", name=name))
        elif qty > out + 1e-9:
            problems.append(refusal("docs.draw_quantity_more_than_out",
                                    f"{name}: {qty:g} chosen, but {out:g} is out on memo {memo_ref}.",
                                    name=name, qty=f"{qty:g}", out=f"{out:g}", memo=memo_ref))
        picks.append((i, qty))
    skipped = _skipped_lines(lines, no_item, "memo_no_item")
    if skipped and len(no_item) == len(body.line_ids):
        problems.extend(_skip_messages("invoice", skipped, refuse=True))
    chosen = [lines[i] for i, _ in picks]
    chosen_skus = {str(li.get("sku") or "").strip() for li in chosen} - {""}
    chosen_items = {str(line_item_id(li) or "") for li in chosen} - {""}
    for lot in snap.loose:
        sku = str(lot.state.get("sku") or "")
        if everything or lot.entity_id in chosen_items or sku.strip() in chosen_skus:
            problems.append(refusal(
                "docs.draw_lot_unattributed",
                f"{sku} is out on memo {memo_ref}, but nothing records which line it went out on.",
                sku=sku, memo=memo_ref))

    fixed = memo_fixed_amounts(memo, snap.out_by_line())
    eligible = target is None
    if target is not None:
        st = target.state
        if st.get("doc_type") != "invoice" or st.get("status") != "draft":
            problems.append(refusal(
                "docs.draw_target_not_draft",
                f"{_ref(target)} is not a draft invoice, so products can't be added to it. "
                "Invoice them onto a new invoice or a draft invoice.", target=_ref(target)))
        elif (st.get("contact_id") or "", st.get("currency") or "") != (memo.get("contact_id") or "", memo.get("currency") or ""):
            problems.append(refusal(
                "docs.draw_target_other_customer",
                f"{_ref(target)} is for another customer or currency than memo {memo_ref}. Choose a draft "
                "invoice of the same customer and currency, or a new invoice.", target=_ref(target), memo=memo_ref))
        else:
            eligible = True
    if target is not None and eligible:
        st = target.state
        held = money_total(take["tax"] for take in memo_draws(memo) if take["invoice_id"] == target.entity_id)
        memo_terms = document_terms(memo, own_unrated_tax=0)
        target_terms = document_terms(st, own_unrated_tax=max(to_decimal(0), unrated_tax(st) - held))
        percentage = st.get("discount_type") == "percentage" and fixed["discount"] > 0
        if memo_terms != target_terms or percentage:
            shown = target_terms if memo_terms != target_terms else {**target_terms, "discount_pct": to_decimal(st.get("discount") or 0)}
            problems.append(refusal(
                "docs.draw_terms_differ",
                f"{_ref(target)} has {_terms_text(shown, currency)}, and memo {memo_ref} has {_terms_text(memo_terms, currency)}. "
                f"Invoice these products onto a new invoice, which takes the memo's terms. Changing the terms "
                f"of {_ref(target)} would also change the lines already on it.",
                target=_ref(target), memo=memo_ref, target_terms=_terms_text(shown, currency), memo_terms=_terms_text(memo_terms, currency)))
    if fixed["tax"] > 0:
        taken = dict(picks)
        full = not snap.loose and all(abs(taken.get(i, 0) - snap.out(i)) <= 1e-9 for i in snap.lots)
        amount = fmt_money(fixed["tax"], currency)
        if not full:
            problems.append(refusal(
                "docs.draw_unrated_tax_partial",
                f"Memo {memo_ref} has a tax amount of {amount} with no rate, worked out on all its products. "
                "To invoice part of it, set a tax rate in the memo's totals, or use Invoice all.",
                memo=memo_ref, amount=amount))
        elif target is not None and target.state.get("line_items"):
            problems.append(refusal(
                "docs.draw_unrated_tax_existing",
                f"Memo {memo_ref} has a tax amount of {amount} with no rate, so it can't be added to {_ref(target)}, "
                f"which already has products. Invoice these products onto a new invoice, or set a tax rate in the "
                f"memo's totals that matches {_ref(target)}.", memo=memo_ref, amount=amount, target=_ref(target)))
    return problems, picks, skipped


@dataclass(frozen=True)
class _DrawBill:
    """What a draw puts on the invoice and records on the memo: the invoice lines (without
    their lots), the take, and the invoice's values the draw writes."""
    lines: list[dict]
    take: dict
    values: dict


def _draw_bill(snap: _DrawSnapshot, picks: list[tuple[int, float]], draw_id: str, invoice_id: str,
               doc_number: str) -> _DrawBill:
    """The figures of a draw, the same for its preview and its write: each line bills its units
    at the memo line's price (drawn_line_money), and the take carries the fixed amounts left on
    the memo (memo_fixed_amounts): shipping and a tax with no rate whole, a fixed discount up to
    what this draw adds. A new invoice takes the memo's header; an existing draft adds them."""
    memo = snap.memo.state
    # A tax it cannot read is refused by name, never carried onto the invoice or dropped.
    refuse_malformed_taxes({"doc_taxes": memo.get("doc_taxes"),
                            "line_items": [memo["line_items"][i] for i, _ in picks]}, memo)
    currency = memo.get("currency")
    takes = memo_draws(memo)
    lines, take_lines = [], []
    for i, n in picks:
        ml = memo["line_items"][i]
        prior = [ln for take in takes for ln in take["lines"] if ln["memo_line_id"] == ml.get("line_id")]
        amount = drawn_line_money(ml, n, prior, currency)
        line = {k: ml[k] for k in _DRAWN_LINE_KEYS if ml.get(k) not in (None, "", [])}
        line.update(line_id=new_line_id(), quantity=n, line_total=to_stored_float(amount))
        lines.append(line)
        take_lines.append({"invoice_line_id": line["line_id"], "memo_line_id": ml.get("line_id"), "lot_ids": [],
                           "quantity": n, "memo_amount": to_stored_float(amount),
                           "memo_line_amount": to_stored_float(document_line_amount(ml, currency) or to_decimal(0),
                                                               what="received.th_line_total")})
    fixed = memo_fixed_amounts(memo, snap.out_by_line())
    goods = money_total(ln["memo_amount"] for ln in take_lines)
    take = {"draw_id": draw_id, "invoice_id": invoice_id, "doc_number": doc_number, "lines": take_lines,
            "shipping": fixed["shipping"], "discount": to_stored_float(min(to_decimal(fixed["discount"]), goods)),
            "tax": fixed["tax"]}
    target = snap.target
    if target is None:
        pct = memo.get("discount_type") == "percentage"
        values = {k: memo[k] for k in ("contact_id", "currency", "conversion_rate", "price_list", "payment_terms",
                                       "doc_taxes", "tax_rate") if memo.get(k) not in (None, "", [])}
        values.update(discount_type="percentage" if pct else "flat",
                      discount=memo.get("discount") if pct else take["discount"],
                      shipping=take["shipping"], tax=take["tax"])
    else:
        st = target.state
        values = {"line_items": [*(st.get("line_items") or []), *lines]}
        if take["shipping"]:
            values["shipping"] = to_stored_float(to_decimal(st.get("shipping") or 0) + to_decimal(take["shipping"]))
        if take["discount"]:
            values.update(discount_type="flat",
                          discount=to_stored_float(fixed_discount(st) + to_decimal(take["discount"])))
        if take["tax"]:
            values["tax"] = to_stored_float(to_decimal(st.get("tax") or 0) + to_decimal(take["tax"]))
    return _DrawBill(lines, take, values)


async def _draw_preview(session, company_id, memo_id: str, body: InvoiceLinesRequest) -> dict:
    """What the draw would do, read without locks or writes; its figures are the write's own
    (_draw_bill), and its binding lets the confirmed draw refuse anything but this draw."""
    memo = await _get_doc(session, company_id, memo_id)
    _refuse_not_memo(memo.state)
    target = await _get_doc(session, company_id, body.target_doc_id) if body.target_doc_id else None
    snap = await _draw_snapshot(session, company_id, memo, target, lock=False)
    problems, picks, skipped = draw_problems(snap, body)
    if target is None:
        company = await session.get(Company, company_id)
        invoice_id, doc_number = None, await peek_draft_ref(session, company, "invoice")
    else:
        invoice_id, doc_number = target.entity_id, _ref(target)
    preview = {"target": {"id": invoice_id, "ref_id": doc_number},
               "binding": preview_binding([snap.memo, snap.target], body), "problems": problems,
               "skipped_notice": _skip_messages("invoice", skipped), "lines": [], "fixed_taken": {}, "tax": None, "totals_after": {}, "left_on_memo": {}}
    if problems:
        return preview
    bill = _draw_bill(snap, picks, "preview", invoice_id or f"doc:{doc_number}", doc_number)
    currency = memo.state.get("currency")
    if target is None:
        money = money_from_lines(DocCreatePayload(doc_type="invoice", **bill.values, line_items=bill.lines)
                                 .model_dump(exclude_none=True), currency)
    else:
        money = document_money({**target.state, **bill.values}, [dict(li) for li in bill.values["line_items"]],
                               currency, keep_unrated_tax=True, stored=target.state)
    take = bill.take
    drawn = {ln["memo_line_id"]: ln["quantity"] for ln in take["lines"]}
    left = {lid: out - drawn.get(lid, 0) for lid, out in snap.out_by_line().items()}
    after = {**memo.state, "invoiced_on": [*(memo.state.get("invoiced_on") or []), {
        **take, "released": False, "lines": [{**ln, "returned": False} for ln in take["lines"]]}]}
    preview.update(
        lines=[{"memo_line_id": ln["memo_line_id"], "quantity": ln["quantity"], "line_total": ln["memo_amount"]}
               for ln in take["lines"]],
        fixed_taken={k: take[k] for k in ("shipping", "discount", "tax")},
        tax=money["tax"],
        totals_after={k: money[k] for k in DOC_TOTAL_FIELDS},
        left_on_memo={"lines": [{"memo_line_id": lid, "quantity": q} for lid, q in left.items()],
                      "fixed": memo_fixed_amounts(after, left)})
    return preview


async def _write_draw(session, company_id, role: str, settings: dict, user, company: Company, key: str,
                      snap: _DrawSnapshot, picks: list[tuple[int, float]], body: InvoiceLinesRequest) -> dict:
    """Write a checked draw without committing: carve and restamp each lot onto the invoice,
    write the invoice through the document services under the draw's grant, then record the
    take on the memo."""
    from celerp_inventory.routes import split_off_child

    memo_row, target = snap.memo, snap.target
    memo = memo_row.state
    draw_id = _step_key(key, "lines_invoiced")
    if target is None:
        doc_number = await claim_number(session, company, draft_counter("invoice", company.settings or {}))
        invoice_id = f"doc:{doc_number}"
    else:
        invoice_id, doc_number = target.entity_id, _ref(target)
    bill = _draw_bill(snap, picks, draw_id, invoice_id, doc_number)
    unit_map = await _get_unit_map(session, company_id)
    carves = []
    for (i, n), line in zip(picks, bill.lines):
        ml = memo["line_items"][i]
        validate_line_quantity(n, ml.get("sell_by"), unit_map, label=line_label(ml), require_positive=False)
        whole, part, part_qty = _carve(snap.lots[i], line_item_id(ml), n)
        if part is not None and not splitting_allowed(part.state):
            raise HTTPException(status_code=409, detail=splitting_off(str(part.state.get("sku") or ""), "invoice"))
        carves.append((ml, whole, part, part_qty))
    cid = uuid.UUID(str(company_id))
    grant: dict[str, DrawnLine] = {}
    for (ml, whole, part, part_qty), line, take_line in zip(carves, bill.lines, bill.take["lines"]):
        lot_ids = [p.entity_id for p in whole]
        if part is not None:
            sell_by, lid = part.state.get("sell_by") or "", ml.get("line_id")
            try:
                child, _sku = await split_off_child(
                    session, company_id=cid, user_id=user.id, parent_proj=part, child_qty=part_qty,
                    child_weight=part_qty if is_weight_unit(sell_by, unit_map) else (body.weights or {}).get(lid),
                    child_pieces=part_qty if is_pieces_unit(sell_by, unit_map) else (body.pieces or {}).get(lid),
                    action="invoice")
            except ValueError as exc:
                sku = str(part.state.get("sku") or "")
                raise HTTPException(status_code=409, detail=catalog_refusal(
                    "docs.draw_partial_failed", sku=sku, reason=refusal_detail(exc)))
            lot_ids.append(child)
        line["item_id"] = lot_ids[0]
        take_line["lot_ids"] = lot_ids
        for lot in lot_ids:
            await emit_event(
                session, company_id=cid, entity_id=lot, entity_type="item", event_type="item.status.set",
                data={"new_status": "memo_out", "source_doc_id": invoice_id, "doc_number": doc_number},
                actor_id=user.id, location_id=None, source="memo_draw", idempotency_key=_step_key(key, lot),
                metadata_={"doc_id": memo_row.entity_id, "source_line_id": ml.get("line_id"),
                           "invoice_line_id": line["line_id"], "draw_id": draw_id})
        grant[line["line_id"]] = DrawnLine(ml, {"memo_id": memo_row.entity_id, "memo_number": _ref(memo_row),
                                                "memo_line_id": ml.get("line_id"), "draw_id": draw_id})
    memo_draw = MemoDraw(memo_row.entity_id, draw_id, grant)
    if target is None:
        payload = DocCreatePayload(doc_type="invoice", ref_id=doc_number, **bill.values, line_items=bill.lines,
                                   idempotency_key=_step_key(key, "invoice"))
        await create_doc_record(payload, company_id, role, settings, user, session, commit=False,
                                memo_draw=memo_draw)
    else:
        patch = DocPatch(fields_changed={k: {"new": v} for k, v in bill.values.items()},
                         expected_version=target.version, idempotency_key=_step_key(key, "invoice"))
        await write_doc_patch(session, company_id, role, settings, user, invoice_id, patch, memo_draw=memo_draw)
    entry = await emit_event(
        session, company_id=cid, entity_id=memo_row.entity_id, entity_type="doc", event_type="doc.lines_invoiced",
        data={"take": bill.take}, actor_id=user.id, location_id=None, source="memo_draw",
        idempotency_key=draw_id, metadata_={})
    return {"target_doc_id": invoice_id, "draw_id": draw_id, "event_id": entry.id}


@router.post("/{entity_id}/invoice-lines", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "idempotency_key", "x-celerp-agent-result-permissions": ["set_sales_doc_prices", "view_contacts", "view_inventory_costs"]}, summary="Invoice chosen goods of a memo onto a new or existing draft invoice.")
@answers_with("target_doc_id", "draw_id", "event_id", "invoiced", "memo_ref", "acted", "skipped", "skipped_notice")
async def invoice_lines(
    entity_id: str,
    body: InvoiceLinesRequest,
    company_id: str = Depends(get_current_company_id),
    _edit: None = require_permission("edit_documents"),
    _fulfill: None = require_permission("fulfill_documents"),
    role: str = Depends(get_current_role),
    settings: dict = Depends(get_current_company_settings),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Invoice chosen goods out on a memo onto a new invoice or a draft invoice of the same
    customer (Invoice selected). With ``dry_run``, what it would do, writing nothing."""
    if body.dry_run:
        return await _draw_preview(session, company_id, entity_id, body)
    body = body.model_copy(update={"idempotency_key": body.idempotency_key or str(uuid.uuid4())})
    return await _draw_from_memo(session, company_id, role, settings, user, entity_id, body)


async def _draw_from_memo(session, company_id, role: str, settings: dict, user, entity_id: str,
                          body: InvoiceLinesRequest, *, operation: tuple[str, str] | None = None) -> dict:
    """Run one draw from the memo and commit it. With ``operation`` (Invoice all: the convert
    call's own key and digest) the draw takes every line at all it has out."""
    # Company, contact, invoice, memo, lots: the order every writer of these rows takes.
    company = await locked_company(session, company_id)
    memo_row = await _get_doc(session, company_id, entity_id)
    _refuse_not_memo(memo_row.state)
    await _lock_selected_contact(session, company_id, settings, role, memo_row.state.get("contact_id") or "")
    target_id = body.target_doc_id
    target = (await lock_projections(session, company_id, [target_id])).get(target_id) if target_id else None
    memo_row = await _get_doc(session, company_id, entity_id, for_update=True)
    key = operation[0] if operation else _operation("invoice-lines", entity_id, body)[0]

    async def run(_indices: list[int]) -> dict:
        # After the replay check, so a replay after the target was deleted returns its result.
        if target_id and (target is None or target.entity_type != "doc"):
            raise HTTPException(status_code=404, detail=t("documents.document_not_found"))
        request = body
        snap = await _draw_snapshot(session, company_id, memo_row, target, lock=True)
        if operation:
            lines = memo_row.state.get("line_items") or []
            request = body.model_copy(update={"line_ids": [lines[i]["line_id"] for i in sorted(snap.lots)]})
        problems, picks, skipped = draw_problems(snap, request, everything=bool(operation))
        if problems:
            raise HTTPException(status_code=409, detail={**problems[0], "also": problems[1:]})
        written = await _write_draw(session, company_id, role, settings, user, company, key, snap, picks, request)
        return {**written, "skipped": skipped, "invoiced": len(picks), "memo_ref": _ref(memo_row)}

    def chosen(line_items: list[dict], request: FulfillLinesRequest) -> list[int]:
        # Unknown lines are reported with every other problem of the draw (draw_problems).
        return [i for i, li in enumerate(line_items) if operation or li.get("line_id") in set(request.line_ids)]

    return await _line_action(session, company_id, user, memo_row, "convert" if operation else "invoice", body, run,
                              select_lines=chosen, operation=operation)


@router.post("/{entity_id}/back-to-memo", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "idempotency_key", "x-celerp-agent-result-permissions": ["set_sales_doc_prices", "view_contacts", "view_inventory_costs"]}, summary="Send chosen lines of a draft invoice back to the memos they came from.")
@answers_with("removed", "reopened_memos", *_STOCK_ANSWER)
async def back_to_memo(
    entity_id: str,
    body: FulfillLinesRequest,
    company_id: str = Depends(get_current_company_id),
    _edit: None = require_permission("edit_documents"),
    _fulfill: None = require_permission("fulfill_documents"),
    role: str = Depends(get_current_role),
    settings: dict = Depends(get_current_company_settings),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Send chosen lines of a draft invoice back to the memos they were invoiced from: their
    goods go back on their memo lines, the lines leave the invoice, and the fixed amounts of a
    memo none of whose lines stay come off the invoice's header (released_header_money). A
    chosen line of the invoice's own did not come from a memo, so it stays on the invoice and
    is named in ``skipped``; a choice of only such lines is refused."""
    # Company, invoice, memos, lots: the order every writer of these rows takes.
    await locked_company(session, company_id)
    row = await _get_doc(session, company_id, entity_id, for_update=True)
    key = _operation("back_to_memo-lines", entity_id, body)[0]

    async def run(indices: list[int]) -> dict:
        state = row.state
        if state.get("doc_type") != "invoice" or state.get("status") != "draft":
            raise HTTPException(status_code=409, detail=refusal(
                "docs.back_to_memo_not_draft",
                f"{_ref(row)} is not a draft invoice, so its lines can't go back to the memo. "
                "Revert it to Draft first, or void it to send all its products back to their memos.",
                invoice=_ref(row)))
        lines = state.get("line_items") or []
        own = [i for i in indices if not lines[i].get("drawn_from")]
        chosen = [lines[i] for i in indices if i not in own]
        if not chosen:
            _refuse_skipped("back_to_memo", _skipped_lines(lines, own, "own"), status_code=409)
        removed = frozenset(li["line_id"] for li in chosen)
        kept = [li for li in lines if li.get("line_id") not in removed]
        # Numbered as the invoice stands once the drawn lines have gone back.
        stays = {lines[i]["line_id"] for i in own}
        left = _skipped_lines(kept, [i for i, li in enumerate(kept) if li["line_id"] in stays], "own")
        reopened, released = await _return_to_source_memo(
            session, company_id=company_id, uid=user.id, owner=row, line_ids=set(removed))
        fields = {k: {"new": v} for k, v in released_header_money(
            state, [t for takes in released.values() for t in takes]).items()}
        fields["line_items"] = {"new": kept}
        await write_doc_patch(session, company_id, role, settings, user, entity_id,
                              DocPatch(fields_changed=fields, expected_version=row.version,
                                       idempotency_key=_step_key(key, "invoice")),
                              memo_draw=MemoReturn(removed))
        return {"removed": sorted(removed), "reopened_memos": reopened, "skipped": left}

    return await _line_action(session, company_id, user, row, "back_to_memo", body, run)


async def _reserve_lines_impl(
    row, entity_id, new_status, indices: list[int], user, session, *,
    may_acquire: bool, commit: bool = True,
) -> dict:
    """Reserve or release the lines at ``indices`` of a document or List.

    Release gives back everything each line holds. Reserve makes each line hold exactly
    its quantity: what it holds already stays, a shortfall is taken from its free bound lot
    and then (when the product may span lots) from free lots of the same product, and a
    surplus goes back to stock last-picked first, so the line keeps its bound lot. Taking
    new stock needs ``may_acquire`` (the record's status allows reserving); keeping or
    giving back stock does not. A line this document already shipped is taken back into
    stock and held again in the same request, and named in ``taken_back``. Every line is planned before anything
    changes, so a shortage or refusal on one line changes nothing on any line.
    """
    from celerp.services import auto_je

    company_id = row.company_id
    state = row.state
    line_items = state.get("line_items", [])
    locked, by_line = await _line_stock(session, company_id, entity_id, line_items, indices)
    indices, _counted, left = _acting_lines(line_items, indices, locked, "reserve")
    uid = user.id

    if new_status == "available":
        empty = [i for i in indices if not by_line.get(i)]
        if empty:
            names = ", ".join(str(line_items[i].get("sku") or i + 1) for i in empty)
            raise HTTPException(status_code=422, detail=refusal(
                "lines.nothing_held", f"Nothing is held for {names}.", lines=names))
        released = [eid for i in indices for eid in by_line[i]]
        for eid in released:
            await _set_lot_status(session, company_id=company_id, uid=uid, owner=row, lot_id=eid, line_id=None)
        if commit:
            await session.commit()
        return {"new_status": new_status, "reserved": [], "released": released, "skipped": left}

    unit_map = await _get_unit_map(session, company_id)
    company = await session.get(Company, company_id)
    company_settings = (company.settings or {}) if company else {}

    # Lots this record shipped, by the line that shipped them. A line with a shipment is
    # held again by taking the shipment back, not by drawing new stock.
    shipped: dict[int, list[str]] = {}
    for eid, proj in locked.items():
        st = proj.state
        if st.get("status_doc_id") != entity_id or st.get("status") not in ("sold", "memo_out"):
            continue
        idx = await auto_je.doc_line_of_lot(session, company_id, entity_id, state, eid, st)
        sku = str(st.get("sku") or "")
        if idx is None:
            if any(str(line_items[i].get("sku") or "") == sku for i in indices):
                raise HTTPException(status_code=409, detail=refusal(
                    "lines.shipment_ambiguous",
                    f"{sku} was shipped on this record but nothing records for which line. "
                    "Set it as available first.", sku=sku))
            continue
        if idx not in indices:
            continue
        if st.get("status") == "memo_out":
            raise HTTPException(status_code=422, detail=refusal(
                "lines.out_on_memo",
                f"{sku} is out on memo. Use Set as available to take it back first.", sku=sku))
        shipped.setdefault(idx, []).append(eid)

    blocked: list[str] = []
    unavailable: list[dict] = []
    needs_status: list[str] = []
    remaining: dict[str, float] = {}
    # Planned changes, in plan order: (kind, line index, lot, quantity).
    #   carve_held - carve ``qty`` off a lot already held as its own lot and hold that
    #   carve_excess - carve ``qty`` off a held lot and give the part back
    #   carve_take - carve ``qty`` off a free lot and hold the part
    #   take - hold a whole free lot
    #   give - give a whole held lot back
    changes: list[tuple[str, int, Projection, float]] = []
    for idx in indices:
        bound = _stock_line(line_items, idx, locked)
        sku = str(bound.state.get("sku") or line_items[idx].get("sku") or f"Line {idx + 1}")
        if idx in shipped:
            if not may_acquire:
                needs_status.append(sku)
            continue
        line_qty = stock_quantity(line_items[idx])
        draws, short, own, skipped = _line_plan(
            line_items, idx, locked, by_line, entity_id, company_settings, remaining)
        if short > 1e-9 or _stands_in(bound, entity_id, draws):
            if reason := _unavailable(bound, entity_id):
                unavailable.append(reason)
            elif skipped and short > 1e-9:
                raise HTTPException(status_code=409, detail=splitting_off(
                    str(skipped[0]["state"].get("sku") or sku), "reserve"))
            else:
                blocked.append(f"{sku}: needs {line_qty:g}, {line_qty - short:g} available")
            continue
        drawn = {lot["entity_id"] for lot, _take, _full in draws}
        for lot, take, full in draws:
            proj = locked[lot["entity_id"]]
            is_own = lot.get("claim") == "reserved"
            whole = float(proj.state.get("quantity") or 0)
            if not is_own and not may_acquire:
                needs_status.append(sku)
                break
            if full:
                if not is_own:
                    changes.append(("take", idx, proj, take))
                continue
            if not is_own:
                changes.append(("carve_take", idx, proj, take))
            elif proj.entity_id == line_item_id(line_items[idx]) and abs(take - line_qty) <= 1e-9:
                # The bound lot shrinks to exactly the line: carve the line's part with the
                # line's own measures so weight and pieces follow the line.
                changes.append(("carve_held", idx, proj, take))
            else:
                changes.append(("carve_excess", idx, proj, whole - take))
        changes.extend(("give", idx, locked[lot["entity_id"]], 0.0)
                       for lot in own if lot["entity_id"] not in drawn)

    if blocked:
        reasons = "; ".join(blocked)
        raise HTTPException(status_code=409, detail=refusal(
            "lines.cannot_reserve", f"Cannot reserve: {reasons}", reasons=reasons))
    _refuse_unavailable(unavailable)
    if needs_status:
        skus = ", ".join(needs_status)
        raise HTTPException(status_code=409, detail=refusal(
            "lines.reserve_status",
            f"Cannot reserve {skus}: stock can only be newly reserved on a record in a status that allows it.",
            skus=skus))

    reconcile = None
    held: list[str] = []
    if shipped:
        # Take the shipped goods back into stock before holding them again; both share this
        # transaction, so a failure keeps neither.
        line_of = {eid: idx for idx, eids in shipped.items() for eid in eids}
        to_revert = [eid for eids in shipped.values() for eid in eids]
        fetched = {eid: locked[eid] for eid in to_revert}
        _status, reconcile = await _reverse_whole_lines(
            session, company_id=company_id, cid=uuid.UUID(str(company_id)), uid=uid, entity_id=entity_id,
            state=state, doc_type=state.get("doc_type", ""), to_revert=to_revert, fetched=fetched,
        )
        for eid in to_revert:
            if eid not in line_of:
                lot = fetched.get(eid) or locked.get(eid)
                idx = await auto_je.doc_line_of_lot(session, company_id, entity_id, state, eid,
                                                    lot.state if lot else {})
                if idx is None:
                    sku = str((lot.state if lot else {}).get("sku") or "")
                    raise HTTPException(status_code=409, detail=refusal(
                        "lines.shipment_ambiguous",
                        f"{sku} was shipped on this record but nothing records for which line. "
                        "Set it as available first.", sku=sku))
                line_of[eid] = idx
            await _set_lot_status(session, company_id=company_id, uid=uid, owner=row, lot_id=eid,
                                  line_id=line_items[line_of[eid]].get("line_id"))
            held.append(eid)

    carves = [(kind, idx, proj, qty) for kind, idx, proj, qty in changes if kind.startswith("carve")]
    splits = [{"lot": proj,
               "line": idx if kind in ("carve_held", "carve_take")
               and proj.entity_id == line_item_id(line_items[idx]) else None,
               **_carve_measures(line_items[idx], proj.state, qty, unit_map,
                                 whole_line=kind != "carve_excess"
                                 and proj.entity_id == line_item_id(line_items[idx])
                                 and abs(qty - float(line_items[idx].get("quantity") or 0)) <= 1e-9)}
              for kind, idx, proj, qty in carves]
    children = dict(zip(range(len(carves)), await _apply_split_plan(
        session, company_id=company_id, uid=uid, owner=row, splits=splits, source="reservation", action="reserve")))

    released: list[str] = []
    n = 0
    for kind, idx, proj, _qty in changes:
        line_id = line_items[idx].get("line_id")
        if kind == "take":
            await _set_lot_status(session, company_id=company_id, uid=uid, owner=row,
                                  lot_id=proj.entity_id, line_id=line_id)
            held.append(proj.entity_id)
        elif kind == "give":
            await _set_lot_status(session, company_id=company_id, uid=uid, owner=row,
                                  lot_id=proj.entity_id, line_id=None)
            released.append(proj.entity_id)
        else:
            child = children[n]
            n += 1
            if kind == "carve_excess":
                # The carved part is a new lot, created available: it is already given back.
                released.append(child)
                continue
            await _set_lot_status(session, company_id=company_id, uid=uid, owner=row,
                                  lot_id=child, line_id=line_id)
            held.append(child)
            if kind == "carve_held":
                await _set_lot_status(session, company_id=company_id, uid=uid, owner=row,
                                      lot_id=proj.entity_id, line_id=None)
                released.append(proj.entity_id)
    if reconcile is not None:
        await reconcile()

    if commit:
        await session.commit()
    return {"new_status": new_status, "reserved": held, "released": released, "skipped": left,
            "taken_back": _named_lines(line_items, sorted(shipped))}


@router.post("/{entity_id}/reserve-lines", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "idempotency_key"}, summary="Reserve or release chosen lines of an invoice or memo.")
@answers_with("new_status", "reserved", "released", "taken_back", "taken_back_notice", *_STOCK_ANSWER)
async def reserve_lines(
    entity_id: str,
    body: ReserveLinesRequest,
    company_id: str = Depends(get_current_company_id),
    _: None = require_permission("fulfill_documents"),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Reserve or release chosen lines of an invoice or memo (ledger-neutral). Release works
    in any status; newly reserving stock needs a status that allows reserving.

    Lines with no inventory item and service lines are left as they are and listed in the
    answer's ``skipped`` (each line's number, name, kind and line id), with ``skipped_notice``
    saying why. A choice of only such lines is refused (422), naming them."""
    row = await _get_doc(session, company_id, entity_id, for_update=True)
    doc_type = row.state.get("doc_type", "")
    allowed = RESERVABLE_DOC_STATUSES.get(doc_type)
    if allowed is None:
        raise HTTPException(status_code=422, detail=t("documents.err_reserve_type"))
    may_acquire = row.state.get("status") in allowed
    return await _line_action(
        session, company_id, user, row, "reserve", body,
        lambda indices: _reserve_lines_impl(row, entity_id, body.new_status, indices, user, session,
                                            may_acquire=may_acquire, commit=False))


class SetAvailableRequest(RevertLinesRequest):
    """Set chosen lines as available: a line that holds stock gives its hold back, a line
    this document shipped takes its goods back. ``quantities`` (by line id) returns part of
    a shipped line; a hold is always given back whole."""


async def _set_available_impl(row: Projection, body: SetAvailableRequest, indices: list[int], user, session) -> dict:
    """Give back holds and take back shipments on the chosen lines, without committing.
    Every line is proved before anything changes, so the lines come back together or not
    at all. A line with nothing held or out is left as it is and named; a choice of only such
    lines is refused, naming them."""
    line_items = row.state.get("line_items", [])
    locked, by_line = await _line_stock(session, row.company_id, row.entity_id, line_items, indices)
    indices, _counted, left = _acting_lines(line_items, indices, locked, "set-available")
    holding = frozenset(i for i in indices if by_line.get(i))
    taken = await _revert_lines_impl(row, body, indices, user, session, holding=holding)
    skipped = left + taken["skipped"]
    if not holding and not (taken["reverted"] or taken["partially_returned"]):
        _refuse_skipped("set-available", skipped)
    released: list[str] = []
    if holding:
        released = (await _reserve_lines_impl(row, row.entity_id, "available", sorted(holding), user, session,
                                              may_acquire=False, commit=False))["released"]
    return {**taken, "released": released, "skipped": skipped}


@router.post("/{entity_id}/set-available", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "idempotency_key"}, summary="Set chosen lines of an invoice or memo as available again, giving back what they hold.")
@answers_with("fulfillment_status", "reverted", "partially_returned", "released", "taken_back",
              "taken_back_notice", *_STOCK_ANSWER)
async def set_lines_available(
    entity_id: str,
    body: SetAvailableRequest,
    company_id: str = Depends(get_current_company_id),
    _: None = require_permission("fulfill_documents"),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Set chosen lines of an invoice or memo as available in one request: holds are given
    back and shipped goods are taken back, and the lines it acts on change together or not
    at all.

    Lines with no inventory item, service lines and lines with nothing held or out are left
    as they are and listed in the answer's ``skipped`` (each line's number, name, kind and
    line id), with ``skipped_notice`` saying why. A choice in which no line has anything held
    or out is refused (422), naming the lines."""
    row = await _get_doc(session, company_id, entity_id, for_update=True)
    doc_type = row.state.get("doc_type", "")
    if doc_type not in RESERVABLE_DOC_STATUSES:
        raise HTTPException(status_code=422, detail=refusal(
            "docs.set_available_unsupported_doc_type",
            f"set-available is not supported for doc type: {doc_type}.", doc_type=doc_type))
    return await _line_action(
        session, company_id, user, row, "set-available", body,
        lambda indices: _set_available_impl(row, body, indices, user, session))


class ReturnReceivedItem(BaseModel):
    sku: str
    quantity: FiniteFloat = Field(description="How many units of this product came back.")
    item_id: str | None = Field(default=None, description=(
        "The lot the units came back from, when known: it must be a lot of this product or one "
        "split from it. Without it the units are matched to the lots the sale sent out."))
    unit_cost: FiniteFloat | None = Field(default=None, description=(
        "What each unit is worth, for units no sale sent out; asked for when the product has no "
        "stock cost to use."))


class ReceiveReturnPayload(BaseModel):
    items: list[ReturnReceivedItem]
    notes: str | None = None
    idempotency_key: str | None = None
    extra: bool = Field(default=False, description=(
        "True when the user confirms these are more goods, for a line already received in full; "
        "otherwise such a receipt is refused as a likely duplicate."))


async def _return_offer(session: AsyncSession, company_id: str, note: dict) -> list[dict]:
    """The goods still to come back on a credit note: per stocked line, a row for each lot its
    invoice line shipped (auto_je.doc_line_of_lot), at the units of that lot not back yet on
    any note, up to what the note credits less what it received. A line whose lots are not
    known (no invoice, nothing shipped) is one row on the lot it names.

    A receipt counts against the line of the lot it was valued from. One that names no such lot
    (an older release's, or goods no sale sent out) counts against the lines of its product,
    first those whose lots have fewer left than the line still credits, then earlier lines."""
    from celerp.models.company import Location
    from celerp.models.ledger import LedgerEntry
    from celerp.services import auto_je
    from celerp.services.fulfill import returned_from
    from celerp.services.pick import in_recorded_order, most_recent_first

    def sku_of(record: dict) -> str:
        return str(record.get("sku") or "").strip()

    lines = [(li, line_item_id(li)) for li in note.get("line_items") or []
             if sku_of(li) and not is_non_stock_line(li.get("inventory_type"), li.get("sell_by"))]
    invoice_id = note.get("original_doc_id")
    invoice = await session.get(Projection, {"company_id": company_id, "entity_id": invoice_id}) if invoice_id else None
    shipped: dict[str, tuple[Projection, str | None]] = {}
    if invoice is not None and lines:
        rows = await in_recorded_order(session, company_id, (await session.execute(select(Projection).where(
            Projection.company_id == company_id, Projection.entity_type == "item",
            Projection.state["sku"].as_string().in_({li["sku"] for li, _ in lines}),
        ))).scalars().all())
        for lot in most_recent_first(rows, lambda r: r.created_at):
            if sent_out_by(lot.state or {}, invoice_id):
                index = await auto_je.doc_line_of_lot(session, company_id, invoice_id, invoice.state, lot.entity_id, lot.state)
                shipped[lot.entity_id] = (lot, None if index is None else invoice.state["line_items"][index].get("line_id"))
    back = await returned_from(session, company_id, sorted(shipped))
    left = {lot: to_decimal(row.state.get("quantity") or 0) - back.get(lot, (Decimal(0),))[0]
            for lot, (row, _line) in shipped.items()}

    def lots_of(li: dict, named: str | None) -> list[str]:
        same = [lot for lot, (row, _line) in shipped.items() if sku_of(row.state) == sku_of(li)]
        own = [lot for lot in same if li.get("source_line_id") and shipped[lot][1] == li["source_line_id"]]
        return sorted(own or same, key=lambda lot: lot != named)

    lots = [lots_of(li, named) for li, named in lines]
    due = [sum_quantities((li.get("quantity"),)) for li, _ in lines]
    received = note.get("return_received_items") or []
    valued_from = dict((await session.execute(select(
        LedgerEntry.entity_id, LedgerEntry.metadata_[VALUED_FROM_KEY].as_string()).where(
            LedgerEntry.company_id == company_id, LedgerEntry.event_type == "item.created",
            LedgerEntry.entity_id.in_([got.get("item_id") for got in received])))).all()) if received else {}
    unplaced: list[tuple[str, Decimal]] = []

    def settle(quantity: Decimal, order: list[int]) -> Decimal:
        for i in order:
            taken = min(quantity, due[i])
            due[i] -= taken
            quantity -= taken
        return quantity

    for got in received:
        lot = valued_from.get(got.get("item_id"))
        rest = settle(sum_quantities((got.get("quantity"),)),
                      [i for i, (_li, named) in enumerate(lines) if lot and (lot in lots[i] or lot == named)])
        unplaced.append((sku_of(got), rest))
    for sku, quantity in unplaced:
        settle(quantity, sorted((i for i, (li, _named) in enumerate(lines) if sku_of(li) == sku),
                                key=lambda i: not lots[i] or sum_quantities(left[lot] for lot in lots[i]) >= due[i]))

    offer: list[dict] = []
    for (li, named), line_lots, quantity in zip(lines, lots, due):
        for lot in line_lots or [named]:
            units = min(quantity, left[lot]) if line_lots else quantity
            if units <= 0:
                continue
            quantity -= units
            row = shipped[lot][0] if line_lots else None
            if row is not None:
                left[lot] -= units
            place = await session.get(Location, row.location_id) if row is not None and row.location_id else None
            offer.append({"sku": li["sku"], "item_id": lot or "", "name": li.get("name") or li["sku"],
                          "unit": li.get("unit") or "", "quantity": plain_number(units),
                          "location": place.name if place else "",
                          "barcode": (row.state.get("barcode") if row is not None else "") or ""})
    return offer


async def _returned_lot_origin(session: AsyncSession, company_id: str, ref: dict, cost: Decimal, *,
                               sold: bool) -> dict:
    """Who owns a lot a customer return writes, which account holds its value and where it
    came from, from the return's own facts only (``ref`` lends the product, never its owner).

    Goods a sale sent out (``sold``) come back from that sold lot (``returned_from``, so they
    trace back to the receipt that brought them in): onto the inventory account it was
    valued in, or for consigned goods back on the consignment, still the consignor's, on the
    payable the sale was costed against. Goods no sale sent out are the company's own stock,
    on the account a new lot of bought stock takes (new_lot_account), whatever their value."""
    if sold:
        came_from = {"returned_from": ref["id"]}
        if is_consigned(ref):
            return {**came_from, "consignment_flag": "in", CONSIGNOR_PAYABLE_FIELD: ref.get(CONSIGNOR_PAYABLE_FIELD),
                    **({CONSIGNOR_FIELD: ref[CONSIGNOR_FIELD]} if ref.get(CONSIGNOR_FIELD) else {})}
        if ref.get(LOT_ACCOUNT_FIELD) or cost > 0:
            return {**came_from, LOT_ACCOUNT_FIELD: lot_account(ref)}
        return {**came_from, **await _returned_lot_origin(session, company_id, ref, cost, sold=False)}
    account = await new_lot_account(session, company_id, AccountRole.INVENTORY_PURCHASED)
    return {LOT_ACCOUNT_FIELD: account} if account else {}


def _returned_parts(items: list[ReturnReceivedItem], lots: dict[str, dict], back, stock: dict[str, dict],
                    ) -> list[tuple[ReturnReceivedItem, dict, Decimal, bool]]:
    """Split a customer return over the sold ``lots`` it may come back from ({lot id: flat
    lot}): the lot the item names when it is one of them, then the ones made from it (a lot
    split before it shipped), most recent first; else the lots of its SKU, most recent first. Each takes at most
    what it went out with less what is back already (``back``: fulfill.returned_from over
    ``lots``, on any credit note). Quantities are exact (Decimal), so the parts' share of the
    lot's cost (fulfill.returned_cost) telescopes to the whole.

    Units past that came back with no sale to take back: they make one more part, not sold
    (the last element False), as the product of the lot the item names, else of the SKU's
    most recent lot it may come back from, else its most recent lot in ``stock`` (every
    lot), else of no lot ({}). Of lots made at the same moment the last recorded is the most
    recent: ``lots`` and ``stock`` come in that order (pick.in_recorded_order). A lot id that is no lot,
    or a lot of another SKU, is refused by name: the goods are never taken as another product."""
    from celerp.services.account_roles import lot_parent
    from celerp.services.pick import most_recent_first

    sent = {lot: to_decimal(flat.get("quantity") or 0) for lot, flat in lots.items()}
    left = {lot: units - back.get(lot, (Decimal(0), Decimal(0)))[0] for lot, units in sent.items()}

    def sku_of(flat: dict) -> str:
        return str(flat.get("sku") or "").strip()

    def of_sku(pool: dict[str, dict], sku: str) -> list[str]:
        return most_recent_first((lot for lot, flat in pool.items() if sku_of(flat) == sku),
                                 lambda lot: pool[lot].get("created_at") or "")

    def made_from(lot: str | None, named: str) -> bool:
        seen: set[str] = set()
        while lot and lot not in seen:
            if lot == named:
                return True
            seen.add(lot)
            lot = lot_parent(stock.get(lot) or {})
        return False

    parts: list[tuple[ReturnReceivedItem, dict, Decimal, bool]] = []
    for it in items:
        sku = (it.sku or "").strip()
        if it.item_id:
            named = stock.get(it.item_id)
            if named is None:
                raise HTTPException(status_code=422, detail=catalog_refusal(
                    "documents.err_return_lot_unknown", sku=it.sku, lot=it.item_id))
            if sku_of(named) != sku:
                raise HTTPException(status_code=422, detail=catalog_refusal(
                    "documents.err_return_lot_other_product", sku=it.sku, lot=it.item_id, lot_sku=sku_of(named)))
            # The named lot gives back what it sold first; lots split off it before they shipped
            # take only what it cannot, so a unit never comes back from a lot it was not sold from.
            candidates = sorted((lot for lot in of_sku(lots, sku) if made_from(lot, it.item_id)),
                                key=lambda lot: lot != it.item_id)
            product = named
        else:
            candidates = of_sku(lots, sku)
            product = next((pool[lot] for pool in (lots, stock) for lot in of_sku(pool, sku)), {})
        qty = to_decimal(it.quantity)
        for lot in candidates:
            got = min(qty, left[lot])
            if got > 0:
                parts.append((it, lots[lot], got, True))
                left[lot] -= got
                qty -= got
        if qty > 0:
            parts.append((it, product, qty, False))
    return parts


@router.post("/{entity_id}/receive-return", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "idempotency_key", "x-celerp-agent-result-permissions": ["fulfill_documents", "set_inventory_prices", "view_inventory_costs"]}, summary="Receive goods a customer returned on a credit memo back into stock.")
async def receive_return(
    entity_id: str,
    payload: ReceiveReturnPayload,
    company_id: str = Depends(get_current_company_id),
    _: None = require_permission("fulfill_documents"),
    role: str = Depends(get_current_role),
    settings: dict = Depends(get_current_company_settings),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Receive returned goods on a credit note.

    Item values are resolved server-side (not trusted from the UI):
    - Case 1: CN has original_doc_id -> the goods come back from the lots the invoice
      shipped, no more than it shipped less what came back already, at the cost they
      shipped at (_returned_parts).
    - Case 2: No original_doc_id -> the goods come back from the SKU's sold lots the same
      way, each no more than it sold less what came back already on any credit note.
    Creates new inventory items (status=available) and a reversing COGS JE.

    Goods valued here are open to whoever fulfills documents; a value per unit the user
    gives is a price on stock, so only a role that sets prices may give one.
    """
    from celerp.services import auto_je
    from celerp_inventory.routes import flatten_item

    reject_price_change({"cost_price"} if any(it.unit_cost is not None for it in payload.items) else set(),
                        role, settings)
    row = await _get_doc(session, company_id, entity_id, for_update=True)
    key, digest = _operation("receive-return", entity_id, payload)
    if (done := await _earlier_run(session, company_id, key, event_type="doc.return_received",
                                   entity_id=entity_id, digest=digest)) is not None:
        return shown_state(done, settings, role)
    state = row.state
    if state.get("doc_type") != "credit_note":
        raise HTTPException(status_code=409, detail=t("documents.err_return_cn_only"))
    if state.get("status") in ("draft", "void"):
        raise HTTPException(status_code=409, detail=t("documents.err_return_cn_finalize"))
    if not payload.items:
        raise HTTPException(status_code=422, detail=t("documents.err_items_required"))

    # Validate return quantities against CN line item sell_by precision
    sell_by_map = await _get_item_sell_by_map(session, company_id)
    cn_line_sell_by: dict[str, str] = {
        li.get("sku", ""): li.get("sell_by") or ""
        for li in (state.get("line_items") or [])
        if li.get("sku")
    }
    unit_map = await _get_unit_map(session, company_id)
    for it in payload.items:
        if it.quantity <= 0:
            raise HTTPException(status_code=422, detail=catalog_refusal(
                "documents.err_return_line_quantity", sku=it.sku, quantity=plain_number(it.quantity)))
        sell_by = sell_by_map.get(it.sku or "") or cn_line_sell_by.get(it.sku or "") or None
        validate_line_quantity(it.quantity, sell_by, unit_map, label=it.sku)

    # The same goods twice: goods of a line this memo received in full already (or of a
    # product it does not name that came in already) are received again only when the user
    # says they are more goods (``extra``). A retry of the same request is answered by its key.
    if not payload.extra:
        def units_by_sku(lines: list) -> dict[str, Decimal]:
            units: dict[str, Decimal] = {}
            for line in lines:
                units[line.get("sku") or ""] = units.get(line.get("sku") or "", Decimal(0)) + to_decimal(line.get("quantity") or 0)
            return units

        memo_units = units_by_sku(state.get("line_items") or [])
        back_units = units_by_sku(state.get("return_received_items") or [])
        for it in payload.items:
            if back_units.get(it.sku, 0) > 0 and back_units[it.sku] >= memo_units.get(it.sku, 0):
                raise HTTPException(status_code=409, detail=catalog_refusal(
                    "documents.err_return_already_received", sku=it.sku, quantity=plain_number(back_units[it.sku])))

    # --- Resolve item metadata ---
    # Priority: sold inventory records (most authoritative - have cost_price + full attributes).
    # Fallback for descriptive fields only: original invoice line items.
    original_doc_id = state.get("original_doc_id")
    original_line_map: dict[str, dict] = {}
    invoice_found = False
    if original_doc_id:
        try:
            orig_row = await _get_doc(session, company_id, original_doc_id)
            invoice_found = True
            for li in (orig_row.state.get("line_items") or []):
                sku = li.get("sku") or ""
                if sku and sku not in original_line_map:
                    original_line_map[sku] = li
        except HTTPException:
            pass  # original doc inaccessible - descriptive fallback unavailable

    from celerp.services.pick import in_recorded_order

    # Load all sold inventory rows upfront
    all_skus = {it.sku for it in payload.items}
    sold: dict[str, dict] = {}
    item_rows = await in_recorded_order(session, company_id, (await session.execute(
        select(Projection).where(
            Projection.company_id == company_id,
            Projection.entity_type == "item",
        )
    )).scalars().all())
    item_by_id: dict[str, dict] = {}
    for r in item_rows:
        flat = flatten_item(r.state, r.entity_id, created_at=r.created_at)  # _returned_parts: most recent first
        item_by_id[r.entity_id] = flat
        if str(flat.get("status") or "").lower() == "sold" and flat.get("sku") in all_skus:
            sold[r.entity_id] = flat

    from celerp.services.fulfill import returned_cost, returned_from, sale_relieved

    # Each part of the return: the item, the lot it comes back as, how many, and whether a
    # sale sent them out. What of each lot is back already (units, booked) is read from the
    # books over every credit note, whichever invoice it names or none, so the two kinds of
    # note cannot disagree. Goods an invoice did not ship, or no sale sent out, still come
    # back: as stock with no sale to take back (_returned_parts). A note naming an invoice
    # that cannot be found keeps to it: no other sale is taken back for its goods.
    if original_doc_id:
        pool = {r.entity_id: item_by_id[r.entity_id] for r in item_rows
                if invoice_found and sent_out_by(r.state or {}, original_doc_id)}
    else:
        pool = sold
    back = await returned_from(session, company_id, sorted(pool))
    parts = _returned_parts(payload.items, pool, back, item_by_id)
    # A service or a charge (freight) is no goods: the credit memo gives its money back and
    # nothing of it comes into stock. A physical product, stocked before or not, comes back.
    cn_line_map = {li["sku"]: li for li in reversed(state.get("line_items") or []) if li.get("sku")}
    for it, ref, _qty, _sold in parts:
        product = ref or cn_line_map.get(it.sku) or original_line_map.get(it.sku) or {}
        if is_non_stock_line(product.get("inventory_type"), product.get("sell_by")):
            raise HTTPException(status_code=422, detail=catalog_refusal("documents.err_return_not_goods", sku=it.sku))

    # --- Allocate a fresh barcode per returned parcel ---
    # A returned item is a NEW physical lot and must never inherit the sold lot's or
    # the invoice line's barcode - that barcode still belongs to the sold item and
    # reusing it would collide. Allocate the whole batch under the code-namespace lock
    # after validation and before any item.created event, so concurrent returns mint
    # distinct barcodes; the lock is held until this request commits.
    from celerp_inventory.services import allocate_internal_codes, goods_cost_known
    _return_barcodes = await allocate_internal_codes(session, company_id, len(parts))

    # --- Create returned inventory items ---
    now = datetime.now(timezone.utc).isoformat()
    currency = await auto_je.company_currency(session, company_id)
    relieved = await sale_relieved(session, company_id, pool, currency)
    lot_costs: dict[str, Decimal] = {}
    received_items = []

    _CORE_KEYS = frozenset({
        "id", "entity_id", "status", "quantity", "created_at", "updated_at",
        "location_id", "location_name", "source_doc_id",
    })

    # Goods no sale sent out come in at the cost of the product's stock, as units a count
    # finds do, or at the value the user gave; their value is a stock gain, not cost of sales.
    from celerp_inventory.services import resolve_item_amounts

    found_costs: dict[str, Decimal] = {}
    for _ridx, (it, ref, quantity, was_sold) in enumerate(parts):
        li_fallback = original_line_map.get(it.sku) or cn_line_map.get(it.sku) or {}

        # Collect any extra dynamic price keys from ref (e.g. wholesale_price, retail_price, vip_price, ...)
        extra_prices = {k: v for k, v in ref.items() if k not in _CORE_KEYS and k.endswith("_price") and k not in (
            "cost_price", "unit_price",
        )}

        resolved_name = ref.get("name") or li_fallback.get("name") or ""
        resolved_sell_by = ref.get("sell_by") or li_fallback.get("sell_by") or ""

        # Hard stop: if we cannot resolve the minimum required fields from any source, refuse loudly.
        missing = []
        if not resolved_name:
            missing.append("name")
        if not resolved_sell_by:
            missing.append("sell_by")
        if missing:
            raise HTTPException(
                status_code=422,
                detail=t("documents.err_return_origin_unknown", sku=it.sku),
            )

        if was_sold:
            before = back.get(ref.get("id"), (Decimal(0), Decimal(0)))
            cost = returned_cost(ref, relieved[ref.get("id")], before, quantity, currency)
            back[ref.get("id")] = (before[0] + quantity, money_total((before[1], round_basis(cost))))
        elif it.unit_cost is not None:
            if (bad := negative_cost_error(it.sku, it.unit_cost)) is not None:
                raise HTTPException(status_code=422, detail=bad)
            cost = to_decimal(it.unit_cost) * quantity
        elif ref and goods_cost_known(ref):
            cost = auto_je.lot_unit_cost(ref) * quantity
        else:
            raise HTTPException(status_code=422, detail=catalog_refusal(
                "documents.err_return_value_needed", sku=it.sku, quantity=plain_number(quantity)))
        origin = await _returned_lot_origin(session, company_id, ref, cost, sold=was_sold)
        item_data = {
            "sku": it.sku,
            "name": resolved_name,
            "sell_by": resolved_sell_by,
            # Sold by weight, the returned parcel weighs its quantity, in the unit it is sold by.
            **resolve_item_amounts({}, {"sell_by": resolved_sell_by, "quantity": to_float(quantity)}, unit_map),
            "cost_total": round_basis(cost),
            # Goods come back as costed as they shipped: unknown when the sold lot's was.
            **({GOODS_COST_UNKNOWN: True} if was_sold and not goods_cost_known(ref) else {}),
            "unit_price": to_float(ref.get("unit_price") or ref.get("sell_price") or li_fallback.get("unit_price") or 0),
            "wholesale_price": to_float(ref.get("wholesale_price") or li_fallback.get("wholesale_price") or 0) or None,
            "retail_price": to_float(ref.get("retail_price") or li_fallback.get("retail_price") or 0) or None,
            "barcode": _return_barcodes[_ridx],
            # A returned parcel is a NEW physical lot of the SAME product, so the trade
            # identifier (GTIN) travels with it; the physical tag (rfid_epc) does not and
            # the barcode is freshly minted above.
            "gtin": ref.get("gtin") or li_fallback.get("gtin") or None,
            "description": ref.get("description") or li_fallback.get("description") or "",
            # Owner, account and provenance from the return's own facts (_returned_lot_origin).
            **origin,
            "category": ref.get("category") or li_fallback.get("category") or "",
            "attributes": ref.get("attributes") or li_fallback.get("attributes") or {},
            **extra_prices,
            "status": "available",
            "source_doc_id": entity_id,
            "created_at": now,
            # Back where the lot it came from stands.
            **({"location_id": ref["location_id"]} if ref.get("location_id") else {}),
        }

        # The returned parcel is stock of the sold lot's product.
        if ref.get("id"):
            from celerp_inventory.services import resolve_catalog_anchor_for_item
            try:
                item_data["catalog_item_id"] = (
                    await resolve_catalog_anchor_for_item(session, company_id, ref["id"])
                ).entity_id
            except ValueError:
                pass  # A historical lot with no resolvable product stays unlinked.

        item_id = f"item:{_step_id(key, 'line', _ridx)}"
        await emit_event(
            session,
            company_id=company_id,
            entity_id=item_id,
            entity_type="item",
            event_type="item.created",
            data=item_data,
            actor_id=user.id,
            location_id=None,
            source="return",
            idempotency_key=_step_key(key, "line", _ridx),
            metadata_={"source_return_cn": entity_id,
                       **({VALUED_FROM_KEY: ref["id"]} if was_sold and ref.get("id") else {})},
        )
        if was_sold:
            lot_costs[item_id] = auto_je.lot_cost_of_sale(item_data)
        else:
            found_costs[item_id] = auto_je.lot_cost_of_sale(item_data)
        received_items.append({
            "item_id": item_id,
            "sku": it.sku,
            "name": item_data["name"],
            "quantity": to_float(quantity),
            "cost_total": item_data["cost_total"],
            "received_at": now,
            **({} if was_sold else {"no_sale": True}),
        })

    result = {"received_items": received_items, "total_cogs_reversed": money_text(
        money_total(lot_costs.values()), currency)}
    await emit_event(
        session,
        company_id=company_id,
        entity_id=entity_id,
        entity_type="doc",
        event_type="doc.return_received",
        data={
            "items": received_items,
            "received_by": str(user.id),
            "notes": payload.notes,
            "received_at": now,
        },
        actor_id=user.id,
        location_id=None,
        source="api",
        idempotency_key=key,
        metadata_={"request": digest, "result": result},
    )

    await auto_je.create_for_return_received(
        session,
        company_id=company_id,
        user_id=user.id,
        cn_id=entity_id,
        lot_costs=lot_costs,
        found_costs=found_costs,
        je_suffix=key,
        received_at=now,
    )

    await session.commit()
    return shown_state(result, settings, role)


def _parcel_moved_on(item_state: dict | None, item_id: str, came_in: float, *, receipt: bool) -> dict | None:
    """Why a parcel a receipt created can no longer be taken back whole, as a keyed refusal
    naming the real next step, or None when it is still as the receipt left it: available,
    holding what came in, none of it reserved. A split, a sale or an adjustment changes what
    it holds, so undoing the receipt would leave the moved part behind outside it. ``receipt``
    is whether the undo is of a goods receipt (not of a credit note's return), which decides
    the way back from a count adjusted up."""
    if item_state is None:
        return refusal("docs.undo_lot_missing", "A lot this document brought in is no longer in stock.")
    sku = item_state.get("sku") or item_id
    status = item_state.get("status") or "unknown"
    if status == "sold":
        return refusal("docs.undo_lot_sold", f"SKU {sku} was sold. Take the sale back first.", sku=sku)
    if status == "memo_out":
        return refusal("docs.undo_lot_on_memo", f"SKU {sku} is out on a memo. Take it back on the memo first.", sku=sku)
    if status == "reserved":
        return refusal("docs.undo_lot_reserved_on_doc",
                       f"SKU {sku} is reserved on a document. Release it on that document first.", sku=sku)
    if status != "available":
        return refusal("docs.undo_lot_not_available",
                       f"SKU {sku} is {status}, not available. Set it back to Available first.",
                       sku=sku, lot_status=status)
    held = float(item_state.get("quantity") or 0)
    if held < came_in - 1e-9:
        return refusal("docs.undo_lot_holds_fewer",
                       f"SKU {sku} holds {held:g} of the {came_in:g} that came in, because units went to a "
                       f"sale, transfer or split. Undo that first.", sku=sku, held=f"{held:g}", came_in=f"{came_in:g}")
    if held > came_in + 1e-9:
        params = {"sku": sku, "held": f"{held:g}", "came_in": f"{came_in:g}"}
        if receipt:
            # Taking the extra units off by a count would itself count as units gone.
            return refusal("docs.undo_receipt_lot_holds_more",
                           f"SKU {sku} holds {held:g} but {came_in:g} came in, because the count was adjusted up. "
                           f"Use Return to supplier for the {came_in:g} that came in.", **params)
        return refusal("docs.undo_return_lot_holds_more",
                       f"SKU {sku} holds {held:g} but {came_in:g} came in, because the count was adjusted up. "
                       f"Set it back to {came_in:g} first.", **params)
    reserved = float(item_state.get("reserved_quantity") or 0)
    if reserved > 0:
        return refusal("docs.undo_lot_reserved",
                       f"SKU {sku} has {reserved:g} reserved. Release the reservation first.",
                       sku=sku, reserved=f"{reserved:g}")
    return None


def _undo_blocked(key: str, lead: str, reasons: list[dict]) -> HTTPException:
    """The one 409 for every lot that blocks an undo: each reason keyed and named by its SKU."""
    return HTTPException(status_code=409, detail=refusal(
        key, f"{lead}: {'; '.join(r['message'] for r in reasons)}", reasons=reasons))


@router.delete("/{entity_id}/receive-return", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/docs"}, summary="Undo receiving returned goods on a credit memo.")
async def undo_receive_return(
    entity_id: str,
    company_id: str = Depends(get_current_company_id),
    _: None = require_permission("fulfill_documents"),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Undo a receive-return on a credit note.

    Archives every lot the standing receipts created and posts back every line those
    receipts and later postings on their lots booked (auto_je.return_receipt_standing), as
    the ledger records them: a lot the note's stored goods received name that no standing
    receipt of it created is never touched. Clears return_received_items on the CN projection.
    """
    from celerp.services import auto_je

    row = await _get_doc(session, company_id, entity_id, for_update=True)
    state = row.state
    if state.get("doc_type") != "credit_note":
        raise HTTPException(status_code=409, detail=t("documents.err_undo_return_cn_only"))
    # Read before the undo event below closes them.
    lots, entry_ids = await auto_je.return_receipt_standing(session, company_id, entity_id)
    if not lots:
        raise HTTPException(status_code=409, detail=t("documents.err_undo_return_none"))

    now = datetime.now(timezone.utc).isoformat()
    item_ids = list(lots)
    # Pre-flight: every returned item is still as the return left it before archiving.
    # If an item was re-sold, split or already archived, we cannot silently remove it.
    item_rows = {eid: r.state for eid, r in (await lock_projections(session, company_id, item_ids)).items()}
    came_in = {iid: to_float(data.get("quantity") or 0) for iid, data in lots.items()}
    blocked = [why for iid in item_ids
               if (why := _parcel_moved_on(item_rows.get(iid), iid, came_in[iid], receipt=False)) is not None]
    if blocked:
        raise _undo_blocked("docs.undo_return_blocked", "The return cannot be undone", blocked)

    # Unique suffix ensures each undo gets its own JE - prevents idempotency collision on repeated attempts
    undo_suffix = str(uuid.uuid4())

    # Archive each returned inventory item (sets status=archived, preserving audit trail)
    for iid in item_ids:
        await emit_event(
            session,
            company_id=company_id,
            entity_id=iid,
            entity_type="item",
            event_type="item.status.set",
            data={"new_status": "archived", "reason": f"undo receive-return on {entity_id}"},
            actor_id=user.id,
            location_id=None,
            source="return_undo",
            idempotency_key=str(uuid.uuid4()),
            metadata_={"source_return_cn": entity_id},
        )

    # Emit doc.return_undone to clear projection
    await emit_event(
        session,
        company_id=company_id,
        entity_id=entity_id,
        entity_type="doc",
        event_type="doc.return_undone",
        data={"undone_by": str(user.id), "undone_at": now, "item_ids": item_ids},
        actor_id=user.id,
        location_id=None,
        source="api",
        idempotency_key=str(uuid.uuid4()),
        metadata_={},
    )

    # Reverse the COGS JE (unique key per undo prevents idempotency collision if attempted twice)
    await auto_je.create_for_return_undone(
        session,
        company_id=company_id,
        user_id=user.id,
        cn_id=entity_id,
        entry_ids=entry_ids,
        unique_suffix=undo_suffix,
        undone_at=now,
    )

    await session.commit()
    return {"undone": True, "item_ids": item_ids}


async def _receipt_already_undone(session: AsyncSession, company_id, entity_id: str) -> bool:
    """True when the document's latest receipt event is an undo."""
    from celerp.models.ledger import LedgerEntry

    latest = (await session.execute(
        select(LedgerEntry.event_type)
        .where(LedgerEntry.company_id == company_id, LedgerEntry.entity_id == entity_id,
               LedgerEntry.event_type.in_(("doc.received", "doc.receive_undone")))
        .order_by(LedgerEntry.id.desc()).limit(1)
    )).scalar_one_or_none()
    return latest == "doc.receive_undone"


_RECEIPT_MEASURES = {"weight": WEIGHT_FIELDS, "pieces": ("pieces",)}


async def _standing_receipt_since(session: AsyncSession, company_id, entity_id: str) -> int | None:
    """The ledger id of the first receipt on the document since its receipt was last undone,
    or None when it has none."""
    from celerp.models.ledger import LedgerEntry
    from celerp.services.ledger_sources import last_event_id

    last_undo = await last_event_id(session, company_id, entity_id, "doc.receive_undone")
    return (await session.execute(
        select(_func.min(LedgerEntry.id)).where(
            LedgerEntry.company_id == company_id, LedgerEntry.entity_id == entity_id,
            LedgerEntry.event_type == "doc.received", LedgerEntry.id > last_undo)
    )).scalar_one_or_none()


async def _receipt_owned(session: AsyncSession, company_id, entity_id: str
                         ) -> tuple[list[str], list[dict]] | None:
    """What the document's standing receipts brought in, as their own events record it and
    never as its stored fields list it (ledger_sources.standing_receipts): the parcels they
    created (ledger_sources.lots_created_by) and the goods they received, each with what it
    added to a lot already on hand. None when no receipt of its own stands."""
    from celerp.services.ledger_sources import last_event_id, lots_created_by, standing_receipts

    receipts = await standing_receipts(session, company_id, entity_id, "doc.received", "doc.receive_undone")
    if not receipts:
        return None
    last_undo = await last_event_id(session, company_id, entity_id, "doc.receive_undone")
    made = await lots_created_by(session, company_id, entity_id, "source_doc", after=last_undo)
    return list(dict.fromkeys(made)), [x for data in receipts for x in data.get("received_items") or []]


# What a removal of units and its own reversal share, read off the entry: a write-off and its
# undo, a count and its undo, a production run's movements, a sale and its reversal.
_REVERSAL_MARKERS = ("writeoff_id", "audit_id", "manufacturing_order_id")


def _reversal_key(event_type: str, data: dict | None, meta: dict | None) -> tuple[str, str] | None:
    """The operation an item entry belongs to when that operation can be reversed by an entry
    carrying the same key; None for any other entry."""
    for marker in _REVERSAL_MARKERS:
        if (meta or {}).get(marker):
            return marker, str(meta[marker])
    if event_type in SHIPMENT_EVENTS and (data or {}).get("source_doc_id"):
        return "source_doc_id", str(data["source_doc_id"])
    return None


class _FamilyEntry(NamedTuple):
    entry_id: int
    lot: str
    root: str            # the lot of the receipt it is, or was split off since the receipt
    event_type: str
    data: dict
    source: str | None
    meta: dict | None
    before: dict | None  # the lot's state before the entry; None for the entry that made it
    after: dict


def _held(state: dict | None) -> Decimal:
    """Stock units a lot holds in stock, exactly (to_decimal of the stored quantity), so what
    lots of a family hold and move adds up without a float remainder."""
    return to_decimal(state.get("quantity") or 0) if state and in_stock(state) else Decimal(0)


async def _family_entries(session: AsyncSession, company_id, lots: list[str], first: int,
                         more: list[str] = ()) -> list[_FamilyEntry]:
    """Every entry on ``lots`` and the lots split off them since entry ``first`` (_split_since),
    and on the lots in ``more`` (the freight spread's lineage members, counted with the first
    lot), in ledger order, each with the lot's state before and after it, replayed from its
    events."""
    from celerp.models.ledger import LedgerEntry
    from celerp.projections.engine import ProjectionEngine

    root_of = {lot: lot for lot in lots}
    for root, rows in (await _split_since(session, company_id, lots, first)).items():
        root_of.update({r.entity_id: root for r in rows})
    root_of.update({lot: root_of.get(lot, lots[0]) for lot in more})
    rows = (await session.execute(
        select(LedgerEntry.id, LedgerEntry.entity_id, LedgerEntry.event_type, LedgerEntry.data,
               LedgerEntry.source, LedgerEntry.metadata_)
        .where(LedgerEntry.company_id == company_id, LedgerEntry.entity_id.in_(list(root_of)))
        .order_by(LedgerEntry.id))).all()
    states: dict[str, dict] = {}
    out: list[_FamilyEntry] = []
    for entry_id, lot, event_type, data, source, meta in rows:
        before = states.get(lot)
        states[lot] = ProjectionEngine._apply(dict(before or {}), event_type, data or {})
        out.append(_FamilyEntry(entry_id, lot, root_of[lot], event_type, data or {}, source, meta, before, states[lot]))
    return out


async def _units_gone_since_receipt(session: AsyncSession, company_id, entity_id: str,
                                    lots: list[str]) -> tuple[dict[str, float], dict[str, bool]]:
    """Per lot a document's standing receipt brought goods into: the stock units that have
    left it, or the lots split off it since that receipt (_split_since), since that receipt
    (sold, written off, used, transformed, merged or counted away), and whether a lot was
    split off it since. Units moving between a lot and the lots split off it have not left.
    Read by replaying the lots' own events, so whatever took the units, they are counted.

    A removal undone by its own reversal (_reversal_key: a write-off and its undo, a sale and
    its reversal, a count and its undo) took nothing away, so the two cancel. Units coming
    back any other way, a count up among them, never cancel a removal.

    Only units that left at the lot's average cost count, because they took a share of this
    receipt's cost with them. Another document's goods going back (its receipt undone, or its
    goods returned to the supplier) leave at that document's price, so they took none of it;
    whether the lot still holds enough for this receipt to leave is the undo's own check of
    what is on hand and what it carries. A migration's
    movements are the source's history at the source's own figures, written after the
    receipts it carries, so the ledger order says nothing about which came first."""
    split = dict.fromkeys(lots, False)
    first = await _standing_receipt_since(session, company_id, entity_id)
    if first is None or not lots:
        return dict.fromkeys(lots, 0.0), split
    entries = await _family_entries(session, company_id, lots, first)
    born_since: set[str] = set()
    # Per lot: units gone outside any reversible operation, and per reversible operation.
    plain = dict.fromkeys(lots, Decimal(0))
    paired: dict[str, dict[tuple[str, str], Decimal]] = {lot: {} for lot in lots}
    # A part carved off only to go back to its supplier is a return, not a split.
    sent_back = {e.lot for e in entries if e.event_type == "item.returned_to_supplier"}
    for e in entries:
        if (e.entry_id <= first or e.source in ("migration", "receive_undo")
                or e.event_type == "item.returned_to_supplier"):
            continue
        root, lot, before = e.root, e.lot, e.before
        if before is None:
            born_since.add(lot)
            split[root] = split[root] or (lot != root and lot not in sent_back)
        units_moved = _held(e.after) - _held(before)
        if (key := _reversal_key(e.event_type, e.data, e.meta)) is not None:
            paired[root][key] = paired[root].get(key, Decimal(0)) - units_moved
        elif units_moved < 0 or lot in born_since:
            plain[root] -= units_moved  # units split off into a lot of the lineage are still held
    gone = {lot: plain[lot] + sum((max(Decimal(0), units) for units in paired[lot].values()), Decimal(0)) for lot in lots}
    return {lot: max(0.0, round_basis(units, refuse=False)) for lot, units in gone.items()}, split


async def _receipt_measures_on_lots(session: AsyncSession, company_id, entity_id: str, doc: dict) -> dict:
    """Lot id -> {measure: what the document's standing receipts added to it} for each lot
    they topped up. A measure is None when it cannot be given back reliably: a receipt
    line left it out, or something other than these receipts changed it on the lot since
    the first of them."""
    from celerp.models.ledger import LedgerEntry

    added: dict[str, dict] = {}
    for x in doc.get("received_items") or []:
        if "lot_quantity_added" not in x:
            continue
        lot = added.setdefault(x["item_id"], dict.fromkeys(_RECEIPT_MEASURES, 0.0))
        for measure in _RECEIPT_MEASURES:
            stated_qty = x.get(measure)
            lot[measure] = None if lot[measure] is None or stated_qty is None else lot[measure] + float(stated_qty)
    if not added:
        return added
    first_receipt = await _standing_receipt_since(session, company_id, entity_id)
    if first_receipt is None:
        return {lot: dict.fromkeys(_RECEIPT_MEASURES) for lot in added}
    later = (await session.execute(
        select(LedgerEntry.entity_id, LedgerEntry.event_type, LedgerEntry.data, LedgerEntry.metadata_)
        .where(LedgerEntry.company_id == company_id, LedgerEntry.entity_id.in_(list(added)),
               LedgerEntry.id > first_receipt,
               LedgerEntry.event_type.in_(sorted(NET_WEIGHT_WRITES)))
    )).all()
    for lot, event_type, data, meta in later:
        if event_type == "item.updated":
            if (meta or {}).get("source_doc") == entity_id:
                continue  # a later receipt on this document stating what it added
            touched = set(data.get("fields_changed") or {})
        elif event_type == "item.patched":
            touched = {*data, *(data.get("attributes") or {})}
        else:
            touched = None  # recreated outright
        for measure, keys in _RECEIPT_MEASURES.items():
            if touched is None or touched & set(keys):
                added[lot][measure] = None
    return added


async def _check_receipt_undo(session: AsyncSession, company_id, entity_id: str, state: dict,
                              owned: tuple[list[str], list[dict]] | None, *, lock: bool) -> tuple:
    """Raise the refusal when the receipt on a bill or purchase order cannot be undone; else
    what the undo acts on, read from the receipts' own events (``owned``, _receipt_owned): the
    parcels they created, the lots they added to, each topped-up receipt line with its line
    index, the states of those lots and the document as its receipts recorded it. The one rule
    for Undo receipt: undo_receive_record answers with it under the lots' locks (``lock``), and
    GET /docs/{id} reads it (``undo_receipt_refused``) so the page offers the control only when
    it holds."""
    if state.get("returned_items"):
        raise HTTPException(status_code=409, detail=refusal(
            "docs.undo_receipt_after_return",
            "Some of these goods were already returned to the supplier, so the receipt cannot be "
            "undone. The return stays on record.",
        ))
    if await _imported_receipt_held(session, company_id, entity_id):
        raise HTTPException(status_code=409, detail=refusal(
            "docs.undo_imported_receipt",
            "Goods on this bill were already in stock when it was imported, so its receipt "
            "cannot be reverted here. Correct those quantities with a stock adjustment."))
    if owned is None:
        raise HTTPException(status_code=409, detail=refusal(
            "docs.undo_receipt_not_its_own",
            "These goods were received on another document, so the receipt cannot be undone here. "
            "Undo it on the document that received them."))
    # Everything the undo acts on (the parcels to archive, what each lot took in, the line each
    # receipt was for and the cost its entry booked) is read from the receipts' own events, never
    # from the stored document; a receipt whose events cannot say it all is refused whole.
    received_item_ids, received = owned
    lines = state.get("line_items") or []
    added = _lot_additions({"line_items": lines, "received_items": received})
    topped = [(x, received_line_index(lines, x)) for x in received if "lot_quantity_added" in x and x.get("item_id") in added]
    stock_lines = sum(1 for x in received if (x.get("receive_as") or "stock") == "stock" and "lot_quantity_added" not in x)
    if stock_lines != len(received_item_ids) or any(index is None for _, index in topped):
        raise HTTPException(
            status_code=409,
            detail=t("documents.err_undo_receive_legacy"),
        )
    from celerp_inventory.services import goods_basis

    # Pre-flight: no unit has left what the receipt brought in, every parcel is still as the
    # receipt left it and every lot still holds what came in.
    lot_ids = [*received_item_ids, *added]
    if lock:
        rows = (await lock_projections(session, company_id, lot_ids)).values()
    else:
        rows = (await session.execute(select(Projection).where(
            Projection.company_id == company_id, Projection.entity_id.in_(lot_ids)))).scalars().all()
    item_rows = {r.entity_id: r.state for r in rows}
    recorded = {**state, "received_items": received, "received_item_ids": received_item_ids}
    came_in = await _returnable_quantities(session, company_id, entity_id, recorded)
    topped_up = [lot for lot, (qty, _) in added.items() if qty > 0]
    gone, split_since = await _units_gone_since_receipt(session, company_id, entity_id,
                                                        [*received_item_ids, *topped_up])
    # Undoing a receipt means it never happened. Once any unit has left, its cost went with it
    # at the lot's average, so the goods go back by a return to the supplier, at cost, instead.
    for lot, units in gone.items():
        if units > 1e-9:
            lot_state = item_rows.get(lot) or {}
            sku = lot_state.get("sku") or lot
            if (into := await _merged_into(session, company_id, lot_state)) is not None:
                raise HTTPException(status_code=422, detail=refusal(
                    "docs.undo_receipt_merged",
                    f"SKU '{sku}' was merged into {into} since this document received it, so the receipt "
                    f"cannot be undone. Ask the supplier for a credit memo instead.", sku=sku, into=into))
            needed = came_in.get(lot, 0.0) or added.get(lot, (0.0, 0.0))[0]
            raise HTTPException(status_code=422, detail=refusal(
                "docs.undo_receipt_units_sold",
                f"SKU '{sku}': {units:g} units have left stock since this document received {needed:g}, "
                f"so the receipt cannot be undone. Use Return to supplier, which takes the goods back at cost.",
                sku=sku, gone=f"{units:g}", needed=f"{needed:g}"))
    # A split leaves the goods on hand in the lots split off, so the way back is a return.
    for lot in [*received_item_ids, *topped_up]:
        if split_since.get(lot):
            sku = (item_rows.get(lot) or {}).get("sku") or lot
            raise HTTPException(status_code=409, detail=refusal(
                "docs.undo_receipt_split",
                f"SKU {sku} was split since this document received it, so the receipt cannot be undone. "
                f"Use Return to supplier.", sku=sku))
    blocked = [why for iid in received_item_ids
               if (why := _parcel_moved_on(item_rows.get(iid), iid, came_in.get(iid, 0.0), receipt=True)) is not None]
    for lot in topped_up:
        qty, cost = added[lot]
        lot_state = item_rows.get(lot) or {}
        sku = lot_state.get("sku") or lot
        free = _free_on_hand(lot_state)
        left = round_basis(money_total([goods_basis(lot_state), -to_decimal(cost)]))
        if free + 1e-9 < qty:
            blocked.append(refusal(
                "docs.undo_lot_short",
                f"SKU {sku} has {free:g} on hand and free, but {qty:g} came in on this document. "
                f"Release the reservation first.", sku=sku, free=f"{free:g}", qty=f"{qty:g}"))
        elif left < 0 or (free - qty <= 1e-9 and left != 0):
            raise HTTPException(status_code=409, detail=refusal(
                "docs.undo_receipt_cost_changed",
                f"The cost of SKU {sku} was changed since this document received it, so the receipt "
                f"cannot be undone. Set the cost back first, or use Return to supplier.", sku=sku))
    if blocked:
        raise _undo_blocked("docs.undo_receipt_blocked", "The receipt cannot be undone", blocked)

    return received_item_ids, added, topped, item_rows, recorded


@router.delete("/{entity_id}/receive", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/docs"}, summary="Undo receiving the goods of a purchase order.")
async def undo_receive(
    entity_id: str,
    company_id: str = Depends(get_current_company_id),
    _: None = require_permission("fulfill_documents"),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    return await undo_receive_record(entity_id, company_id, user, session, commit=True)


async def undo_receive_record(entity_id: str, company_id: str, user, session: AsyncSession, *,
                              commit: bool = True) -> dict:
    """Undo everything received on a bill or a purchase order.

    A receipt exists when the document has received anything, expense and asset lines
    included. Archives the parcels the receipts created, takes back off each lot already
    on hand what the receipts added to it, and returns the landed cost they capitalised.
    The bill still stands, so what it booked stays booked; goods its purchase order's receipts
    booked onto a lot move off the lot's account with them. Undoing means the receipt never
    happened, so once any unit it brought in has left stock (sold, written off, used, returned,
    moved on) it is refused: those goods go back by a return to the supplier, at cost. Goods
    already returned to the supplier keep the receipt in place: undoing it would orphan the
    posted return. Undoing a receipt already undone reports that instead of failing.
    ``commit=False`` leaves the transaction open, so a caller that undoes inside a larger
    change keeps it atomic."""
    from celerp.services import auto_je

    row = await _get_doc(session, company_id, entity_id, for_update=True)
    state = row.state
    if state.get("doc_type") not in _BILL_POSTED:
        raise HTTPException(status_code=409, detail=t("documents.err_undo_receive_bill_only"))
    # Whether a receipt of its own stands is read from the document's receipt events, never from
    # its stored fields: a receipt the stored document lost still undoes.
    owned = await _receipt_owned(session, company_id, entity_id)
    if owned is None and not state.get("received_items"):
        if await _receipt_already_undone(session, company_id, entity_id):
            return {"undone": True, "item_ids": [], "already_undone": True}
        raise HTTPException(status_code=409, detail=t("documents.err_undo_receive_none"))
    received_item_ids, added, topped, item_rows, recorded = await _check_receipt_undo(
        session, company_id, entity_id, state, owned, lock=True)
    # Read under the lots' locks, so no change to their measures can slip in before the undo.
    measures_added = await _receipt_measures_on_lots(session, company_id, entity_id, recorded)
    lines = state.get("line_items") or []
    topped_up = [lot for lot, (qty, _) in added.items() if qty > 0]
    from celerp_inventory.routes import restock_measures
    from celerp_inventory.services import goods_basis

    unit_map = await _get_unit_map(session, company_id)
    now = datetime.now(timezone.utc).isoformat()
    undo_suffix = str(uuid.uuid4())

    for iid in received_item_ids:
        await emit_event(
            session,
            company_id=company_id,
            entity_id=iid,
            entity_type="item",
            event_type="item.status.set",
            data={"new_status": "archived", "reason": f"undo receive on {entity_id}"},
            actor_id=user.id,
            location_id=None,
            source="receive_undo",
            idempotency_key=str(uuid.uuid4()),
            metadata_={"source_doc": entity_id},
        )

    for lot, (qty, cost) in added.items():
        if qty <= 0:
            continue
        lot_state = item_rows[lot]
        new_qty = float(lot_state.get("quantity") or 0) - qty
        adjustment: dict = {"new_qty": new_qty}
        if new_qty > 0:
            # The receipt added its goods' cost to the lot, so undoing it takes that cost back.
            # The landed cost other purchases put on the lot stays with it.
            # The pre-flight refused any undo that would take more than the lot carries.
            adjustment["cost_base"] = round_basis(money_total([goods_basis(lot_state), -to_decimal(cost)]))
        pools = lot_state.get("landed_costs") or {}
        if any(k.startswith(f"{entity_id}::") for k in pools):
            # The landed cost this document put on the lot leaves with its voided capitalisation.
            adjustment["landed_costs"] = {k: v for k, v in pools.items() if not k.startswith(f"{entity_id}::")}
        await emit_event(
            session, company_id=company_id, entity_id=lot, entity_type="item",
            event_type="item.quantity.adjusted", data=adjustment,
            actor_id=user.id, location_id=None, source="receive_undo",
            idempotency_key=str(uuid.uuid4()), metadata_={"source_receive_undo": entity_id},
        )
        # The measures the receipts stated come back off the lot; one that cannot be given
        # back reliably becomes unknown rather than a guess.
        given_back = measures_added.get(lot) or {}
        weight, pieces = given_back.get("weight"), given_back.get("pieces")
        await restock_measures(
            session, company_id=company_id, user_id=user.id, lot_id=lot, lot_state=lot_state,
            new_qty=new_qty, unit_map=unit_map, source="receive_undo",
            weight_delta=-weight if weight is not None else None,
            pieces_delta=-int(pieces) if pieces is not None else None,
            idempotency_key=str(uuid.uuid4()), metadata={"source_receive_undo": entity_id},
        )

    await emit_event(
        session,
        company_id=company_id,
        entity_id=entity_id,
        entity_type="doc",
        event_type="doc.receive_undone",
        data={"undone_by": str(user.id), "undone_at": now, "item_ids": received_item_ids},
        actor_id=user.id,
        location_id=None,
        source="api",
        idempotency_key=str(uuid.uuid4()),
        metadata_={},
    )

    # The landed cost this document put on the parcels and lots goes back to clearing with them.
    await auto_je.void_landed_capitalisation(
        session, company_id=company_id, user_id=user.id, doc_id=entity_id, undo_key=undo_suffix,
        held_by_lot={iid: _landed_held(entity_id, [item_rows.get(iid) or {}])
                     for iid in dict.fromkeys([*received_item_ids, *topped_up])},
        lots=[], trigger="doc.receive_undone", reason="Goods received undone", sent_back=None,
    )
    if state.get("doc_type") == "purchase_order":
        # An order books only its receipts, so undoing them voids those entries.
        await auto_je.void_po_receipts(session, company_id=company_id, user_id=user.id,
                                       doc_id=entity_id, undo_key=undo_suffix)
    else:
        # Goods the purchase order's receipts booked onto the lots leave the lots' accounts with them.
        await auto_je.create_for_receipt_undone(
            session, company_id=company_id, user_id=user.id, doc_id=entity_id, undo_key=undo_suffix,
            lots=[(x["item_id"], lot_account(item_rows[x["item_id"]]), index, lines[index], to_float(x["lot_cost_added"] or 0))
                  for x, index in topped],
        )

    if commit:
        await session.commit()
    return {"undone": True, "item_ids": received_item_ids}


# ── Doc File Attachments ───────────────────────────────────────────────────────


# The record type each attachment route serves, by the name it is registered under: one
# implementation per file operation, registered on /docs as "doc_files" and on /lists as "list_files".
_FILE_ROUTE_TYPES = {"doc_files": "doc", "list_files": "list"}


def _route_entity_type(request: Request) -> str:
    """The record type the matched attachment route serves."""
    return _FILE_ROUTE_TYPES[request.scope["route"].name]


async def _get_file_owner(session, company_id, entity_id, entity_type: str, *, for_update=False):
    """The record whose files a route works on, refused (404) unless it is of the type the route
    serves, so a document's files are never reached through /lists nor a list's through /docs."""
    if for_update:
        row = (await lock_projections(session, company_id, [entity_id])).get(entity_id)
    else:
        row = await session.get(Projection, {"company_id": company_id, "entity_id": entity_id})
    if row is None or row.entity_type != entity_type:
        raise HTTPException(status_code=404, detail=catalog_refusal("documents.document_not_found"))
    return row


def _get_doc_file(files: list[dict], file_id: str) -> dict:
    match = next((f for f in files if f.get("id") == file_id), None)
    if match is None:
        raise HTTPException(status_code=404, detail=t("contacts.err_file_not_found"))
    return match


# The text parts of a document or list file upload, beside its file.
class DocFileForm(BaseModel):
    source_file_id: str | None = Field(default=None, min_length=1, max_length=255)
    sha256_hex: str | None = Field(default=None, min_length=64, max_length=64)
    document_tag: str | None = Field(default=None, max_length=128)
    description: str | None = Field(default=None, max_length=4096)


@lists_router.post("/{entity_id}/files", name="list_files", openapi_extra={**upload_body(DocFileForm), "x-celerp-agent": True, "x-celerp-agent-check": "/docs"}, summary="Attach a file to a list, with its tag and description.")
@router.post("/{entity_id}/files", name="doc_files", openapi_extra={**upload_body(DocFileForm), "x-celerp-agent": True, "x-celerp-agent-check": "/docs"}, summary="Attach a file to a document, with its tag and description.")
async def upload_doc_file(
    entity_id: str,
    request: Request,
    company_id: str = Depends(get_current_company_id),
    _: None = require_permission("edit_documents"),
    user=Depends(get_current_user),
    entity_type: str = Depends(_route_entity_type),
    session: AsyncSession = Depends(get_session),
    auth: AuthContext = Depends(get_auth_context),
) -> dict:
    """Attach a file to a document or a list, with its tag and description. A connected
    company's key names the document and the file by its own ids, with the file's checksum
    (peer_import.receive_file); a signed-in user may not send those ids."""
    async with uploaded_form(request, session) as form:
        return await _attach_doc_file(form["file"], form_fields(form, DocFileForm), entity_id, company_id,
                                      user, entity_type, session, auth)


async def _attach_doc_file(file, fields: DocFileForm, entity_id: str, company_id: str, user, entity_type: str,
                           session: AsyncSession, auth: AuthContext) -> dict:
    if (peer := await receive_file(auth, session, entity_id, file, entity_type,
                                   source_file_id=fields.source_file_id, sha256_hex=fields.sha256_hex,
                                   document_tag=fields.document_tag, description=fields.description)) is not None:
        return peer
    await _get_file_owner(session, company_id, entity_id, entity_type)
    async with storing(session, company_id) as store:
        try:
            meta = await store.upload(file)
        except Refused as exc:
            raise HTTPException(status_code=413, detail=refusal_detail(exc))
        # Read after the upload so a document deleted meanwhile, or an uploader who has
        # lost access, leaves no file behind.
        row = await _get_file_owner(session, company_id, entity_id, entity_type, for_update=True)
        entry = await attach_file(session, company_id, row.entity_type, entity_id, meta, user.id,
                                  document_tag=fields.document_tag, description=fields.description)
    return {"event_id": entry.id, **meta}


@lists_router.get("/{entity_id}/files/{file_id}", name="list_files", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-download": "/lists/{entity_id}/files/{file_id}/download"}, summary="Download a file attached to a list.")
@router.get("/{entity_id}/files/{file_id}", name="doc_files", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-download": "/docs/{entity_id}/files/{file_id}/download"}, summary="Download a file attached to a document.")
async def download_doc_file(
    entity_id: str,
    file_id: str,
    company_id: str = Depends(get_current_company_id),
    _: None = require_permission("view_documents"),
    entity_type: str = Depends(_route_entity_type),
    session: AsyncSession = Depends(get_session),
):
    """Download a file attached to a doc (invoice, bill, etc.)."""
    from fastapi.responses import FileResponse, RedirectResponse
    from pathlib import Path
    from celerp.services.attachments import LOCAL_URL_PREFIX, local_attachment_url_path

    row = await _get_file_owner(session, company_id, entity_id, entity_type)
    match = _get_doc_file(row.state.get("files", []), file_id)

    url = match.get("url", "")
    # Cloud/S3: redirect to the signed URL directly
    if url.startswith("http://") or url.startswith("https://"):
        return RedirectResponse(url)

    # Legacy records (pre-fix) have no url stored; reconstruct from file_id + filename.
    if not url:
        ext = Path(match.get("filename", "")).suffix
        url = f"{LOCAL_URL_PREFIX}{company_id}/{file_id}{ext}"

    dest = local_attachment_url_path(str(company_id), url)
    if dest is None:
        raise HTTPException(status_code=404, detail=t("documents.err_file_missing"))

    return FileResponse(
        path=str(dest),
        filename=match["filename"],
        media_type=inert_media_type(match.get("mime")),
    )


@lists_router.patch("/{entity_id}/files/{file_id}/tag", name="list_files", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-result-permissions": ["view_inventory_costs"], "x-celerp-agent-check": "/docs"}, summary="Change the tag of a file attached to a list.")
@router.patch("/{entity_id}/files/{file_id}/tag", name="doc_files", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-result-permissions": ["view_inventory_costs"], "x-celerp-agent-check": "/docs"}, summary="Change the tag of a file attached to a document.")
async def tag_doc_file(
    entity_id: str,
    file_id: str,
    document_tag: str = Form(""),
    company_id: str = Depends(get_current_company_id),
    _: None = require_permission("edit_documents"),
    user=Depends(get_current_user),
    entity_type: str = Depends(_route_entity_type),
    role: str = Depends(get_current_role),
    settings: dict = Depends(get_current_company_settings),
    session: AsyncSession = Depends(get_session),
) -> dict:
    row = await _get_file_owner(session, company_id, entity_id, entity_type, for_update=True)
    f = _get_doc_file(row.state.get("files", []), file_id)
    await emit_event(
        session,
        company_id=company_id,
        entity_id=entity_id,
        entity_type=row.entity_type,
        event_type=f"{row.entity_type}.file_tagged",
        data={"entity_id": entity_id, "entity_type": row.entity_type, "file_id": file_id, "document_tag": document_tag, "filename": f.get("filename")},
        actor_id=user.id,
        location_id=None,
        source="api",
        idempotency_key=str(uuid.uuid4()),
        metadata_={},
    )
    await session.commit()
    updated = await session.get(Projection, {"company_id": company_id, "entity_id": entity_id})
    return shown_state(updated.state if updated else {}, settings, role) | {"id": entity_id}


@lists_router.patch("/{entity_id}/files/{file_id}/description", name="list_files", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-result-permissions": ["view_inventory_costs"], "x-celerp-agent-check": "/docs"}, summary="Change the description of a file attached to a list.")
@router.patch("/{entity_id}/files/{file_id}/description", name="doc_files", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-result-permissions": ["view_inventory_costs"], "x-celerp-agent-check": "/docs"}, summary="Change the description of a file attached to a document.")
async def update_doc_file_description(
    entity_id: str,
    file_id: str,
    description: str = Form(""),
    company_id: str = Depends(get_current_company_id),
    _: None = require_permission("edit_documents"),
    user=Depends(get_current_user),
    entity_type: str = Depends(_route_entity_type),
    role: str = Depends(get_current_role),
    settings: dict = Depends(get_current_company_settings),
    session: AsyncSession = Depends(get_session),
) -> dict:
    row = await _get_file_owner(session, company_id, entity_id, entity_type, for_update=True)
    f = _get_doc_file(row.state.get("files", []), file_id)
    await emit_event(
        session,
        company_id=company_id,
        entity_id=entity_id,
        entity_type=row.entity_type,
        event_type=f"{row.entity_type}.file_description_updated",
        data={"entity_id": entity_id, "entity_type": row.entity_type, "file_id": file_id, "description": description, "filename": f.get("filename")},
        actor_id=user.id,
        location_id=None,
        source="api",
        idempotency_key=str(uuid.uuid4()),
        metadata_={},
    )
    await session.commit()
    updated = await session.get(Projection, {"company_id": company_id, "entity_id": entity_id})
    return shown_state(updated.state if updated else {}, settings, role) | {"id": entity_id}


@lists_router.delete("/{entity_id}/files/{file_id}", name="list_files", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-result-permissions": ["view_inventory_costs"], "x-celerp-agent-check": "/docs"}, summary="Delete a file attached to a list.")
@router.delete("/{entity_id}/files/{file_id}", name="doc_files", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-result-permissions": ["view_inventory_costs"], "x-celerp-agent-check": "/docs"}, summary="Delete a file attached to a document.")
async def delete_doc_file(
    entity_id: str,
    file_id: str,
    company_id: str = Depends(get_current_company_id),
    _: None = require_permission("edit_documents"),
    user=Depends(get_current_user),
    entity_type: str = Depends(_route_entity_type),
    role: str = Depends(get_current_role),
    settings: dict = Depends(get_current_company_settings),
    session: AsyncSession = Depends(get_session),
) -> dict:
    row = await _get_file_owner(session, company_id, entity_id, entity_type, for_update=True)
    f = _get_doc_file(row.state.get("files", []), file_id)
    entry = await emit_event(
        session,
        company_id=company_id,
        entity_id=entity_id,
        entity_type=row.entity_type,
        event_type=f"{row.entity_type}.file_deleted",
        data={"entity_id": entity_id, "entity_type": row.entity_type, "file_id": file_id, "filename": f.get("filename")},
        actor_id=user.id,
        location_id=None,
        source="api",
        idempotency_key=str(uuid.uuid4()),
        metadata_={},
    )
    await session.commit()
    updated = await session.get(Projection, {"company_id": company_id, "entity_id": entity_id})
    return shown_state(updated.state if updated else {}, settings, role) | {"id": entity_id}


# ---------------------------------------------------------------------------
# Type-specific list activities, all on lists_router (one lifecycle, type strategies):
#   - audit creation pre-seeds a draft manifest from a location;
#   - /scan dispatches on (list_type, status) — draft always ADDS a line; finalized is
#     type-specific (audit records presence, transfer receives, quotation is locked);
#   - terminal actions close a finalized list: convert (quotation, above), adjust (audit),
#     receive (transfer). Adjust + undo route stock through inventory events + auto_je.
# ---------------------------------------------------------------------------



class AuditCreateBody(BaseModel):
    location_id: str
    idempotency_key: str | None = None


# A single scan run submits its whole accumulated comma list at once. These bounds cap one
# submission by count AND by byte size, so a pathological paste can neither build an unbounded
# in-memory line set behind one write nor bloat the persisted replay data (below).
MAX_SCAN_BATCH = 200            # max codes in one submitted run
MAX_CODE_LEN = MAX_SCAN_CODE_LEN  # max chars in a single scanned code: the inventory scan-code ceiling (max sku/barcode length)
MAX_RUN_KEY_LEN = 64          # max chars in a client-supplied idempotency run key
_MAX_SCAN_BODY_LEN = MAX_SCAN_BATCH * MAX_CODE_LEN + (MAX_SCAN_BATCH - 1) * len(", ")  # comma-space-joined upper bound
# Recent scan runs retained on the record for retry dedup (post-commit refresh failure).
_MAX_SCAN_RUNS = 50


class ScanBody(BaseModel):
    barcode: str = Field(max_length=_MAX_SCAN_BODY_LEN)
    price_list: str | None = None  # priced records price the added line from this list (default Retail)
    # one Add click; a retry reuses it so a re-submit never re-adds (bounded so replay data stays small)
    run_key: str | None = Field(default=None, max_length=MAX_RUN_KEY_LEN)


class ListCountBody(BaseModel):
    counted_qty: FiniteFloat | None = None  # None clears the count (line skipped on adjust)


async def _get_audit(session: AsyncSession, company_id, entity_id: str, *, for_update: bool = False) -> Projection:
    row = await (_get_list_for_update if for_update else _get_list)(session, company_id, entity_id)
    if row.state.get("list_type") != "audit":
        raise HTTPException(status_code=404, detail=t("documents.err_audit_not_found"))
    return row


async def _set_list_fields(session, company_id, entity_id, user, fields: dict, *,
                           idempotency_key: str | None = None):
    """Emit list.updated carrying the given top-level field changes (used by every type)."""
    fc = {k: {"new": v} for k, v in fields.items()}
    return await _emit_list(session, company_id, entity_id, "list.updated",
                            {"fields_changed": fc}, user, idem_key=idempotency_key)


def _ambiguous_sku_detail(code: str, pieces: int) -> str:
    """The one message for an ambiguous product code: never silently pick a piece - the piece handed
    over must be the piece on the record, so the operator scans its own code."""
    return f"{code}: {pieces} pieces share this code - scan the piece's own barcode or tag"


def _unknown_code_detail(code: str) -> str:
    return f"{code}: no matching barcode or SKU"


def _draft_item_detail(code: str, item: Projection) -> str:
    return f"{code}: item is a draft - make it available first{_sku_note(code, item)}"


def _sku_note(code: str, item: Projection) -> str:
    """The item's SKU as context after the scanned code, unless the code already was that SKU."""
    sku = (item.state or {}).get("sku")
    return f" (SKU {sku})" if sku and sku != code else ""


def _locked_barcode_moved(code: str, item: Projection | None, lines: list[dict]) -> bool:
    """True when `code` is some line's locked barcode but no longer resolves to that line's item,
    even when it now resolves to another item that is also on the audit."""
    item_id = item.entity_id if item is not None else None
    return any(l.get("barcode") == code and l.get("item_id") != item_id for l in lines)


def _locked_manifest_failure(code: str, item: Projection | None, lines: list[dict]) -> tuple[str, str]:
    """(reason, label) for a code that checks off no line of a locked audit. A manifest keys
    physical identity by item_id; a SKU is only context. A code equal to a line's locked barcode
    that no longer resolves to that line's item means the identifier moved after locking: counting
    it against the old line could adjust the wrong stock, so it is reported, never checked off."""
    if _locked_barcode_moved(code, item, lines):
        return ("audit_identifier_changed",
                f"{code}: this barcode changed after the audit was locked; review the audit before counting")
    if item is None:
        return "unknown_code", _unknown_code_detail(code)
    sku = (item.state or {}).get("sku")
    if sku and any(l.get("sku") == sku for l in lines):
        return "not_on_audit", f"{code}: not on this audit. SKU {sku} is present on a different lot."
    return "not_on_audit", f"{code}: not on this audit{_sku_note(code, item)}"


async def customs_snapshot(session: AsyncSession, company_id: str, lines: list[dict]) -> dict:
    """The fields an issued customs document saves: copies of ``lines`` with each linked line's
    customs codes (HS code, country of origin) filled from its item where the line has none, the
    item as it is now (``item_at_issue``, replacing any earlier one), and ``customs_saved``. A
    document keeps these, so a later change to the item never reaches what was already issued;
    one without ``customs_saved`` still reads its items, never blank."""
    frozen = []
    for line in lines or []:
        line = dict(line)
        key = line.get("entity_id") or line.get("item_id")
        item = await session.get(Projection, {"company_id": company_id, "entity_id": key}) if key else None
        if item is not None and item.entity_type == "item":
            customs_backfill(line, item.state or {})
            line[ITEM_AT_ISSUE] = item_at_issue(item.state or {})
        frozen.append(line)
    return {"line_items": frozen, "customs_saved": True}


async def _issued_import_data(session: AsyncSession, company_id: str, data: dict) -> dict:
    """An imported list as it is stored: an issued customs list keeps its items' codes, as Issue
    would have given it. A draft takes them at Issue. An issued transfer holds no goods here, so it
    comes in as a draft marked to be issued again; one that had already moved them is received."""
    if data.get("list_type") == "transfer" and data.get("status") == FINALIZED:
        if moved_to := data.get("moved_to_location_id"):
            return {**data, "status": CLOSED, "result": "received", "to_location_id": moved_to}
        return {**data, "status": DRAFT, "issue_again": True}
    if (data.get("status") or DRAFT) == DRAFT or not behavior(data.get("list_type") or DEFAULT_LIST_TYPE).customs:
        return data
    return {**data, **await customs_snapshot(session, company_id, data.get("line_items") or [])}


async def _lock_audit_lines(session: AsyncSession, company_id: str, lines: list[dict],
                            *, keep_unlinked_on_hand: bool) -> None:
    """In place: refresh each linked line's identity from its item and freeze its on-hand, so the
    locked manifest agrees with the item every later scan resolves to. A line whose item no longer
    exists, or was merged into another (no scan resolves to it again), blocks the lock: it could
    never be counted and its stock never adjusted. An unlinked line has no item to read: with
    `keep_unlinked_on_hand` it keeps the on-hand it already carries, otherwise it freezes at 0."""
    for l in lines:
        key = l.get("item_id")
        item = await session.get(Projection, {"company_id": company_id, "entity_id": key}) if key else None
        if key:
            label = l.get("sku") or l.get("name") or "A line"
            if item is None or item.entity_type != "item":
                raise HTTPException(status_code=409,
                                    detail=t("documents.err_label_its_inventory_item_no_longer", label=label))
            if str((item.state or {}).get("status") or "").lower() in PHYSICAL_CODE_RESOLVE_EXCLUDED_STATUSES:
                raise HTTPException(status_code=409,
                                    detail=t("documents.err_label_its_inventory_item_was_merged", label=label))
        if item is None:
            l["on_hand"] = float(l.get("on_hand") or 0) if keep_unlinked_on_hand else 0.0
            continue
        # Counts, comments and any other line field are left as the user set them.
        l.update({f: item.state.get(f) for f in LINE_NAME_FIELDS})
        l["on_hand"] = float(item.state.get("quantity") or 0)


def _normalize_line_item_ids(lines: list) -> None:
    """In-place: ensure every line carries `item_id`. The editable list UI sends the item's id in
    `entity_id` (what celerpFillRow + the hidden field carry), but scan check-off, finalize dedup and
    the on-hand freeze all key on `item_id` (as `_scan_line` and the LineItem model set it).
    Without this, any autosave on an editable draft strips the item link and those operations break."""
    for l in lines:
        if isinstance(l, dict) and l.get("entity_id") and not l.get("item_id"):
            l["item_id"] = l["entity_id"]


def _scan_line(item: Projection, quantity, *, priced: bool, price_list: str | None,
               currency: str | None = None, price_config: tuple[list[dict], str, str] | None = None) -> dict:
    """A new line for a scanned item, on a list or a document: the item's identity and unit, the
    quantity it takes, and a unit price from the chosen price list when the record is priced,
    through the same catalog rate as repricing."""
    st = item.state or {}
    # Carry the item's unit so the stored line renders with it (a 650 gram scan stays 650 gram, not a
    # bare 650). unit and sell_by are the same value; the line row reads either.
    line = {"line_id": uuid.uuid4().hex, "item_id": item.entity_id, "sku": st.get("sku"), "name": st.get("name"),
            "description": st.get("name"), "barcode": st.get("barcode"),
            "unit": st.get("sell_by"), "sell_by": st.get("sell_by"), "quantity": float(quantity or 0)}
    rate = _catalog_rate(st, item.entity_id, price_list or DEFAULT_PRICE_LIST_NAME, currency,
                         price_config) if priced else None
    if rate is not None:
        line["unit_price"] = float(rate)
    return line


@lists_router.post("/audit", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/lists", "x-celerp-agent-key": "idempotency_key"}, summary="Start a stock audit list for chosen items or a location.")
async def create_audit_list(
    payload: AuditCreateBody,
    company_id=Depends(get_current_company_id),
    _: None = require_permission("edit_documents"),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    return await create_audit_list_record(payload, company_id, user, session, commit=True)


async def _list_made(session: AsyncSession, company_id, idem_key: str | None, list_type: str) -> dict | None:
    """What an earlier request answered that made a *list_type* list under ``idem_key``, or None when
    the key is unused; a key used for anything else is refused. Asked under the company lock, before a
    number is claimed, so of two identical requests at once the second names the first's list."""
    made = await find_event_by_idempotency(session, company_id, idem_key)
    if made is None:
        return None
    if made.event_type != "list.created" or made.data.get("list_type") != list_type:
        raise HTTPException(status_code=409, detail=catalog_refusal("documents.err_already_submitted"))
    return {"event_id": made.id, "id": made.entity_id, "ref_id": made.data["ref_id"],
            "line_count": len(made.data["line_items"])}


async def create_audit_list_record(payload: AuditCreateBody, company_id: str, user, session: AsyncSession, *,
                                  commit: bool = True, entity_id_override: str | None = None) -> dict:
    """Create a location-bound audit as a DRAFT manifest pre-seeded with the location's physical
    items. The manifest is reviewed/extended in draft (scan adds more); Finalize freezes each line's
    on-hand snapshot, then counting happens in the finalized stage."""
    company = await locked_company(session, company_id)
    if (made := await _list_made(session, company_id, payload.idempotency_key, "audit")) is not None:
        return made
    rows = (await session.execute(select(Projection).where(
        Projection.company_id == company_id, Projection.entity_type == "item"))).scalars().all()
    lines: list[dict] = []
    for r in rows:
        st = r.state
        if str(r.location_id or "") != payload.location_id:
            continue
        if (st.get("status") or "available") != "available":
            continue
        if not is_stock_type(st):  # services / non-stocked have no stock to count
            continue
        lines.append({"item_id": r.entity_id, "sku": st.get("sku"), "name": st.get("name"),
                      "barcode": st.get("barcode"), "quantity": float(st.get("quantity") or 0)})
    ref_id = await claim_number(session, company, list_sequence_key("audit", company.settings))
    entity_id = entity_id_override or f"list:{ref_id}"
    if await session.get(Projection, {"company_id": company_id, "entity_id": entity_id}) is not None:
        raise HTTPException(status_code=409, detail=t("documents.err_audit_number_taken", number=ref_id))
    data = {"list_type": "audit", "location_id": payload.location_id, "status": DRAFT,
            "ref_id": ref_id, "line_items": lines, "adjust_count": 0,
            "currency": company.settings.get("currency", "USD")}
    entry = await _emit_list(session, company_id, entity_id, "list.created", data, user, payload.idempotency_key)
    if commit:
        await session.commit()
    return {"event_id": entry.id, "id": entity_id, "ref_id": ref_id, "line_count": len(lines)}


def _scan_run_fingerprint(codes: list[str], price_list: str | None) -> str:
    """A fixed-size digest identifying one scan batch: its ordered normalized codes and the price
    list they price against. Binds a run_key to the exact batch it acknowledged, so the same key
    reused for a different batch is caught rather than mis-replayed."""
    payload = json.dumps({"codes": codes, "price_list": price_list}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _scan_codes(payload: ScanBody) -> list[str]:
    """The submitted run as a list of codes, bounded by count and length (422 otherwise).

    The scan bar accumulates codes client-side (Enter appends a comma, never a per-scan request)
    and submits the whole run at once, so `barcode` is a comma-separated batch."""
    codes = [c.strip() for c in (payload.barcode or "").split(",") if c.strip()]
    if not codes:
        raise HTTPException(status_code=422, detail=t("documents.err_scan_empty"))
    if len(codes) > MAX_SCAN_BATCH:
        raise HTTPException(status_code=422,
                            detail=t("documents.err_scan_too_many", count=len(codes), max=MAX_SCAN_BATCH))
    if any(len(c) > MAX_CODE_LEN for c in codes):
        raise HTTPException(status_code=422,
                            detail=t("documents.err_scan_code_long", max=MAX_CODE_LEN))
    return codes


def _scan_event_key(entity_id: str, run_key: str) -> str:
    raw = f"{len(entity_id)}:{entity_id}:{run_key}".encode("utf-8")
    return "scan:" + hashlib.sha256(raw).hexdigest()


async def _scan_replay(request: Request, session: AsyncSession, row: Projection, payload: ScanBody, codes: list[str]):
    """Replay a batch from the bounded projection cache or its durable domain event."""
    if not payload.run_key:
        return None
    fp = _scan_run_fingerprint(codes, payload.price_list)
    previous = next((rec for rec in (row.state.get(SCAN_RUNS_FIELD) or [])
                     if rec.get("key") == payload.run_key), None)
    if previous is None:
        entry = await find_event_by_idempotency(
            session, row.company_id, _scan_event_key(row.entity_id, payload.run_key))
        if entry is not None:
            event_type = "doc.updated" if row.entity_type == "doc" else "list.updated"
            if entry.entity_id != row.entity_id or entry.event_type != event_type:
                raise HTTPException(409, t("documents.err_scan_operation_identity_conflicts_with_previous"))
            history = ((entry.data or {}).get("fields_changed") or {}).get(SCAN_RUNS_FIELD) or {}
            previous = next((rec for rec in (history.get("new") or [])
                             if isinstance(rec, dict) and rec.get("key") == payload.run_key), None)
            if previous is None:
                raise HTTPException(409, t("documents.err_scan_operation_has_no_replayable_result"))
    if previous is None:
        return None
    if previous.get("fp") != fp:
        from celerp.error_body import error_response
        return error_response(request, 409, t("documents.err_scan_conflict"),
                              code="scan_run_conflict", version=row.version)
    return {"scanned": previous.get("scanned", 0), "results": previous.get("results", []),
            "failed": previous.get("failed", []), "duplicate": True, "version": row.version}


def _record_scan_run(state: dict, payload: ScanBody, codes: list[str], results: list[dict],
                     failed: list[dict]) -> list[dict]:
    """The record's recent scan runs with this one appended, so a retry replays instead of
    re-adding and names the same lines. The stored results and failed lists are already bounded:
    each code is <= MAX_CODE_LEN and the batch <= MAX_SCAN_BATCH, so the retained replay data can
    never bloat the projection."""
    runs = [dict(r) for r in (state.get(SCAN_RUNS_FIELD) or [])]
    runs.append({"key": payload.run_key, "fp": _scan_run_fingerprint(codes, payload.price_list),
                 "scanned": len(results) - len(failed), "results": results, "failed": failed})
    return runs[-_MAX_SCAN_RUNS:]


def _scan_status_allowed(sb: ScanBehavior, status: str | None) -> bool:
    """Whether a record in this status takes a scan: always in draft, past draft only when its
    scan behaviour counts against a locked manifest."""
    return status == DRAFT or (status == FINALIZED and sb.finalized == "count")


def _scan_failure(failed: list[dict], results: list[dict], code: str, reason: str, label: str,
                  line_id: str | None = None) -> None:
    """Report one code the run could not apply, in both the failure list and the per-code results;
    `line_id` names the line already holding what the code named."""
    extra = {"line_id": line_id} if line_id else {}
    failed.append({"code": code, "reason": reason, "label": label, **extra})
    results.append({"code": code, "state": "error", "reason": reason, "label": label, **extra})


@lists_router.post("/{entity_id}/scan", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/lists", "x-celerp-agent-result-permissions": ["view_inventory_costs"]}, summary="Add scanned items to a list by barcode or SKU.")
async def scan_list(
    entity_id: str, payload: ScanBody, request: Request,
    company_id=Depends(get_current_company_id), _: None = require_permission("edit_documents"), user=Depends(get_current_user),
    role: str = Depends(get_current_role), settings: dict = Depends(get_current_company_settings),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """One scan endpoint for every list type. The list type's scan behaviour decides what a scan
    does: in draft every type builds its list (a counting audit moves a line it already holds to the
    top, a priced list prices each new line); past draft only a counting audit takes a scan, checking
    off its locked manifest. No scan changes the list's status (GDR 2d)."""
    row = await _get_list_for_update(session, company_id, entity_id)
    state = row.state
    status = state.get("status")
    codes = _scan_codes(payload)
    if status not in (DRAFT, FINALIZED):
        raise HTTPException(status_code=409, detail=t("documents.err_scan_closed"))
    sb = scan_behavior("lists", state.get("list_type") or DEFAULT_LIST_TYPE)
    if not _scan_status_allowed(sb, status):
        raise HTTPException(status_code=409, detail=t("documents.err_scan_finalized"))
    price_config = await get_price_config(session, company_id) if sb.priced or payload.price_list else None
    if payload.price_list:
        _check_price_list(settings, role, payload.price_list, price_config)
    if (replay := await _scan_replay(request, session, row, payload, codes)) is not None:
        return replay

    lines = [dict(l) for l in (state.get("line_items") or [])]
    _normalize_line_item_ids(lines)  # heal any legacy lines stored with only entity_id so matching works
    results, failed = await _apply_scan_run(
        session, company_id, entity_id, state, lines, codes, sb, settings, noun="the list",
        build=lambda lot, quantity: _scan_line(lot, quantity, priced=sb.priced, price_list=payload.price_list,
                                               currency=state.get("currency"), price_config=price_config))
    scanned = len(results) - len(failed)
    version = row.version
    # A run is recorded whatever it placed, so its retry returns this answer (_scan_replay).
    if scanned or payload.run_key:
        fields = {"line_items": lines} if scanned else {}
        if payload.run_key:
            fields[SCAN_RUNS_FIELD] = _record_scan_run(state, payload, codes, results, failed)
        entry = await _set_list_fields(
            session, company_id, entity_id, user, fields,
            idempotency_key=_scan_event_key(entity_id, payload.run_key) if payload.run_key else None)
        await session.commit()
        version = entry.id
    return {"scanned": scanned, "results": results, "failed": failed, "version": version}


async def _apply_scan_run(session: AsyncSession, company_id: str, entity_id: str, state: dict, lines: list[dict],
                          codes: list[str], sb: ScanBehavior, settings: dict, *, noun: str,
                          build, admit=None) -> tuple[list[dict], list[dict]]:
    """Place a scan run on a record's lines, in place, as its scan behaviour says: the one loop
    behind every list and document scan. Returns (results, failed); each placed code's result names
    the line it added or raised.

    The run resolves against one inventory load and each code picks its lot by `sb.lots`. A record
    past draft (a locked audit) only checks off the lines it holds, and a counting draft moves a
    line it already holds to the top. Otherwise:
      - a splittable lot or an item kept in no stock raises its line by one, or starts a line of
        one, whatever code named it (by the item's sell quantity where `sb.sell_qty`, held to what
        is left); where goods leave stock (`sb.unstocked` refuse) neither a line nor all the lines
        drawing on one product's stock take more than is on hand;
      - a lot that may not be split is one physical piece and takes its whole on-hand on a new
        line, `build` making it; a repeat is reported as already on the record where
        `sb.repeats` refuses it and is another line where goods are bought in;
      - a lot with nothing on hand goes by `sb.unstocked`.
    An RFID tag names one piece: the same tag read again in one run is the same read and passes
    silently, and a tag already on the record from an earlier run is reported, naming the line that
    holds it, as every repeat refusal does. "On the record"
    counts stored lines, lines placed earlier in this run, and lines a concurrent run committed
    before the caller took the row lock. A line must pass the shared quantity rule and the caller's
    own writer rules (`admit`, returning a (reason, label) refusal or None). A code any rule
    refuses is reported and skipped, never aborting the run."""
    from celerp_inventory.projections import held_elsewhere
    from celerp_inventory.services import HIDDEN_STATUSES, duplicate_barcode_detail, load_item_index

    inventory = await load_item_index(session, company_id)
    resolved = inventory.resolve(codes)
    unit_map = await _get_unit_map(session, company_id)
    legacy = await converted_from_memo(session, company_id, entity_id, state)
    locked = state.get("status") == FINALIZED
    now = datetime.now(timezone.utc).isoformat()
    results: list[dict] = []
    failed: list[dict] = []
    tagged: set[str] = set()  # lots read by RFID tag in this run
    pools: dict[str, tuple[set[str], Decimal]] = {}

    def product_pool(lot: Projection) -> tuple[set[str], Decimal]:
        """Every lot of the lot's product this record may draw on (in use, stocked, not held for
        another record; pieces that may not be split included) and what they hold together, taken
        from the run's one inventory load by SKU. Lines on the product code's representative and on
        each lot's own code all draw on this one stock."""
        sku = str(lot.state.get("sku") or "")
        if sku not in pools:
            stock = [m for m in inventory.lots_of(sku)
                     if is_stock_type(m.state or {})
                     and str((m.state or {}).get("status") or "").lower() not in HIDDEN_STATUSES | {"draft"}
                     and not held_elsewhere(m.state or {}, entity_id, None, legacy)]
            pools[sku] = ({m.entity_id for m in stock},
                          sum((to_decimal((m.state or {}).get("quantity") or 0) for m in stock), Decimal(0)))
        ids, available = pools[sku]
        if lot.entity_id in ids:
            return ids, available
        return ids | {lot.entity_id}, available + to_decimal(lot.state.get("quantity") or 0)

    def drawn(on: list[dict], pool_ids: set[str]) -> Decimal:
        """What the lines drawing on one product's stock take together."""
        return sum((to_decimal(l.get("quantity") or 0) for l in on
                    if (l.get("item_id") or l.get("entity_id")) in pool_ids), Decimal(0))
    for code in codes:
        res = resolved.get(code)
        if res is not None and res.duplicate_physical:
            # The reason code "duplicate_barcode" is a stable external/audit contract; it covers a
            # barcode or RFID EPC held by more than one item.
            _scan_failure(failed, results, code, "duplicate_barcode", duplicate_barcode_detail(code))
            continue
        lot, on_hand, reason, label = ((None, 0, "unknown_code", _unknown_code_detail(code))
                                       if res is None or not res.matches
                                       else await _scan_lot(session, company_id, code, res, sb, settings, entity_id, legacy))
        if lot is None:
            if locked and reason == "unknown_code":
                reason, label = _locked_manifest_failure(code, None, lines)
            _scan_failure(failed, results, code, reason, label)
            continue
        if res.kind == "rfid_epc":
            if lot.entity_id in tagged:
                continue  # the same tag read twice in one pass is one read
            tagged.add(lot.entity_id)

        idx = next((i for i, l in enumerate(lines) if (l.get("item_id") or l.get("entity_id")) == lot.entity_id), None)
        if locked:
            # The manifest is locked: a scan checks off a line it holds and never adds one. A code
            # that is another line's locked barcode is reported, never counted against it.
            if idx is None or _locked_barcode_moved(code, lot, lines):
                _scan_failure(failed, results, code, *_locked_manifest_failure(code, lot, lines))
                continue
            line = lines.pop(idx)
            line["audited_at"] = now   # confirm presence: the row highlights as accounted for
            lines.insert(0, line)      # newest scan to the top (GDR 2n)
            result_state = "audited"
        elif idx is not None and sb.finalized == "count":
            line = lines.pop(idx)
            lines.insert(0, line)  # a counting manifest is a set: the scan moves its line up
            result_state = "present"
        else:
            stocked = is_stock_type(lot.state)
            whole = sb.unstocked == "snapshot" or _whole_piece(lot.state)
            if idx is not None and (res.kind == "rfid_epc" or (whole and sb.repeats == "refuse")):
                _scan_failure(failed, results, code, "duplicate_scan",
                              f"{code}: already on {noun}{_sku_note(code, lot)}", lines[idx].get("line_id"))
                continue
            empty = stocked and not float(on_hand or 0) > 0
            held = to_decimal(lines[idx].get("quantity") or 0) if not whole and idx is not None else Decimal(0)
            step, capped = Decimal(1), False
            if sb.sell_qty and not whole and not empty and res.kind != "rfid_epc":
                # Goods sold or offered place the item's sell quantity. Where goods leave stock it
                # is held to what is left of the lot and of the product's stock (the two bounds the
                # cap below checks); with nothing left the uncapped amount meets today's refusals.
                proposed = proposed_sell_qty(lot.state, unit_map)
                if stocked and sb.unstocked == "refuse":
                    pool_ids, available = product_pool(lot)
                    left = floor_to_unit(min(to_decimal(on_hand) - held, available - drawn(lines, pool_ids)),
                                         lot.state.get("sell_by"), unit_map)
                    full_on = proposed == FULL and left <= 0 and idx is not None
                    if proposed == FULL:
                        step = left if left > 0 else to_decimal(on_hand)
                    else:
                        step, capped = (left, True) if 0 < left < proposed else (proposed, False)
                elif proposed == FULL:
                    # A quotation offers the whole on-hand once; an item kept in no stock takes one.
                    full_on = stocked and idx is not None
                    step = to_decimal(on_hand) if stocked else Decimal(1)
                else:
                    full_on, step = False, proposed
                if full_on:
                    _scan_failure(failed, results, code, "duplicate_scan",
                                  f"{code}: already on {noun}{_sku_note(code, lot)}", lines[idx].get("line_id"))
                    continue
            if whole or idx is None:
                line = build(lot, float(step) if not whole and not empty
                             else 1 if empty and sb.unstocked == "one" else on_hand)
            else:
                line = {**lines[idx], "quantity": float(held + step)}
            sku = lot.state.get("sku") or code
            if sb.unstocked != "snapshot":
                # The same per-line rule as an ordinary writer: a stocked line carries a quantity its
                # unit allows, so a stocked item with nothing on hand is reported, never placed.
                try:
                    _check_line_quantity(line.get("quantity"), line.get("sell_by"), unit_map,
                                         require_positive=True, label=sku)
                except HTTPException as exc:
                    _scan_failure(failed, results, code, "invalid_quantity", exc.detail["message"])
                    continue
            placed = lines[:idx] + [line] + lines[idx + 1:] if not whole and idx is not None else lines + [line]
            if admit is not None and (refused := admit(lot, placed)) is not None:
                _scan_failure(failed, results, code, *refused)  # the specific reason before the cap
                continue
            if sb.unstocked == "refuse" and stocked:
                # The line never takes more than its lot stands for, and every line drawing on the
                # product's stock together never takes more than the product has.
                taken, available = to_decimal(line["quantity"]), to_decimal(on_hand or 0)
                if taken <= available:
                    pool_ids, available = product_pool(lot)
                    taken = drawn(placed, pool_ids)
                if taken > available:
                    _scan_failure(failed, results, code, "insufficient_stock", f"{sku}: insufficient stock - "
                                  f"{float(taken):g} on {noun}, available {float(available):g}")
                    continue
            if not whole and idx is not None:
                lines[idx] = line
            elif sb.finalized == "count":
                lines.insert(0, line)  # a counting manifest shows the newest scan first
            else:
                lines.append(line)
            result_state = "added"
        results.append({"code": code, "state": result_state, "item_id": lot.entity_id,
                        "sku": lot.state.get("sku"), "line_id": line.get("line_id")})
        if result_state == "added":
            # What this scan placed, so the scan bar can say it.
            results[-1].update(quantity=float(to_decimal(line.get("quantity") or 0) - held),
                               unit=line.get("sell_by"), capped=capped)
    return results, failed


def _whole_piece(item_state: dict | None) -> bool:
    """A stocked lot that may not be split: one physical piece, taken whole and placed once."""
    return is_stock_type(item_state or {}) and not splitting_allowed(item_state or {})


async def _scan_lot(session, company_id, code: str, res, sb: ScanBehavior, settings: dict, entity_id: str,
                    legacy: str | None) -> tuple[Projection | None, float, str | None, str | None]:
    """The one lot a resolved code places on a document and the quantity its line takes, as
    (lot, quantity, reason, label); reason and label name why no lot was placed.

    A physical code (barcode, RFID EPC) names its lot. A product code (GTIN, SKU) names every lot of
    the product: lots out of use are passed over, lots held for another record are taken only when
    nothing else is left (the writer then refuses them, naming the holder; ``legacy`` is the memo the
    record was converted from, converted_from_memo), and what remains is
    picked by the record's scan behaviour - the pick-order representative of splittable stock
    (consolidate) or a sold lot first (sold, for returns). Several lots still left is ambiguous: a
    piece that may not be split is never chosen for the operator, who scans its own barcode or tag.
    A list names its lot outright (single): a product code matching several lots is ambiguous."""
    from celerp_inventory.projections import held_elsewhere
    from celerp_inventory.services import HIDDEN_STATUSES
    from celerp.services.pick import consolidate_sales_lots, in_recorded_order

    def status(m):
        return str((m.state or {}).get("status") or "").lower()

    if sb.lots == "single":
        if res.ambiguous:
            return None, 0, "ambiguous_sku", _ambiguous_sku_detail(code, len(res.matches))
        if res.one is None:
            return None, 0, "unknown_code", _unknown_code_detail(code)
        if status(res.one) == "draft":
            return None, 0, "draft_item", _draft_item_detail(code, res.one)
        return res.one, (res.one.state or {}).get("quantity"), None, None
    takeable = HIDDEN_STATUSES - ({"sold"} if sb.lots == "sold" else set())
    live = [m for m in res.matches if status(m) not in takeable]
    if not live:
        return None, 0, "unknown_code", _unknown_code_detail(code)
    stock = [m for m in live if status(m) != "draft"]
    if not stock:
        return None, 0, "draft_item", _draft_item_detail(code, live[0])
    if res.kind not in ("gtin", "sku"):
        return stock[0], (stock[0].state or {}).get("quantity"), None, None
    if sb.lots == "sold":
        stock = [m for m in stock if status(m) == "sold"] or stock
    free = [m for m in stock if not held_elsewhere(m.state or {}, entity_id, None, legacy)]
    stock = free or stock
    # The pick-order representative carries the quantity of every lot it stands for.
    picked = [{**(m.state or {}), "entity_id": m.entity_id, "created_at": m.created_at}
              for m in await in_recorded_order(session, company_id, stock)]
    if sb.lots == "consolidate":
        picked = consolidate_sales_lots(picked, settings)
    if len(picked) > 1:
        return None, 0, "ambiguous_sku", _ambiguous_sku_detail(code, len(picked))
    return next(m for m in stock if m.entity_id == picked[0]["entity_id"]), picked[0].get("quantity"), None, None


def _scan_doc_line(lot: Projection, quantity, priced: bool, price_list: str, currency: str | None,
                   price_config: tuple[list[dict], str, str], line_taxes: list[dict] | None) -> dict:
    """A new document line for a scanned lot: the scan line, how a purchase receives it, the item's
    customs fields and the taxes a new line for its item takes (item_line_taxes; None leaves them to
    the user)."""
    st = lot.state or {}
    line = _scan_line(lot, quantity, priced=priced, price_list=price_list, currency=currency,
                      price_config=price_config)
    line["receive_as"] = default_receive_as(st.get("inventory_type"), st.get("sell_by"))
    line.update({k: st[k] for k in ("hs_code", "country_of_origin", "category") if st.get(k)})
    set_new_line_taxes(line, line_taxes)
    return line


@router.post("/{entity_id}/scan", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/docs", "x-celerp-agent-result-permissions": ["set_sales_doc_prices", "view_contacts", "view_inventory_costs"]}, summary="Add scanned items to a document by barcode or SKU.")
async def scan_doc(
    entity_id: str, payload: ScanBody, request: Request,
    company_id: str = Depends(get_current_company_id), _: None = require_permission("edit_documents"),
    role: str = Depends(get_current_role), settings: dict = Depends(get_current_company_settings),
    user=Depends(get_current_user), session: AsyncSession = Depends(get_session),
) -> dict:
    """Add a scanned run to a document: the same batched, idempotent primitive and placement loop as
    a list scan.

    A code the document writer would refuse (eligibility, holds, quantity) is reported per code
    instead of aborting the run. The lines that pass are written once, under the version read with
    the document row lock."""
    row = await _get_doc(session, company_id, entity_id, for_update=True)
    state = row.state
    doc_type = state.get("doc_type")
    sb = scan_behavior("docs", doc_type)
    if not _scan_status_allowed(sb, state.get("status")):
        _assert_doc_editable(state)
    codes = _scan_codes(payload)
    price_config = await get_price_config(session, company_id)
    if payload.price_list:
        _check_price_list(settings, role, payload.price_list, price_config)
    if (replay := await _scan_replay(request, session, row, payload, codes)) is not None:
        return replay
    # Priced as a line added in the editor: a purchase document at cost, which a caller who may not
    # see costs adds unpriced.
    price_list = line_price_list(doc_type, payload.price_list)
    priced = sb.priced and (not is_cost_list_name(price_list) or role_has_permission(settings, role, "view_inventory_costs"))
    legacy = await converted_from_memo(session, company_id, entity_id, state)
    currency = state.get("currency")
    taxes, tax_on = side_taxes(settings, doc_type), tax_day(state, settings.get("timezone"))
    component = await line_tax_component(session, company_id, settings, state.get("contact_id"), doc_type)
    existing = [dict(l) for l in (state.get("line_items") or [])]
    known = line_id_counts(existing)

    def admit(lot: Projection, candidate: list[dict]) -> tuple[str, str] | None:
        """The document writer's own rules for a new line, judged per code."""
        try:
            assert_new_references_eligible({lot.entity_id: lot}, candidate, known=known, doc_type=doc_type,
                                           entity_id=entity_id, source_memo_id=legacy)
            assert_line_holds_respected({lot.entity_id: lot}, candidate, existing, entity_id=entity_id)
        except HTTPException as exc:
            return "unavailable", exc.detail.get("message") or "; ".join(e["message"] for e in exc.detail["errors"])
        return None

    lines = [dict(l) for l in existing]
    results, failed = await _apply_scan_run(
        session, company_id, entity_id, state, lines, codes, sb, settings, noun="this document",
        build=lambda lot, quantity: _scan_doc_line(lot, quantity, priced, price_list, currency, price_config,
                                                   item_line_taxes(lot.state or {}, taxes, doc_type, tax_on, doc=state,
                                                                   component=component)),
        admit=admit)
    scanned = len(results) - len(failed)
    version = row.version
    # A run is recorded whatever it placed, so its retry returns this answer (_scan_replay).
    if scanned or payload.run_key:
        runs = _record_scan_run(state, payload, codes, results, failed) if payload.run_key else None
        written = await write_doc_patch(
            session, company_id, role, settings, user, entity_id,
            DocPatch(fields_changed={"line_items": {"new": lines}} if scanned else {}, expected_version=row.version,
                     idempotency_key=_scan_event_key(entity_id, payload.run_key) if payload.run_key else None),
            scan_runs=runs)
        await session.commit()
        version = written["version"]
    return {"scanned": scanned, "results": results, "failed": failed, "version": version}


@lists_router.patch("/{entity_id}/line/{item_id}", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/lists"}, summary="Set the physical count of one line on a stock audit.")
async def set_audit_count(
    entity_id: str, item_id: str, payload: ListCountBody,
    company_id=Depends(get_current_company_id), _: None = require_permission("edit_documents"), user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Set a line's physical count. Editable only while the audit is finalized (counting stage)."""
    row = await _get_audit(session, company_id, entity_id, for_update=True)
    if row.state.get("status") != FINALIZED:
        raise HTTPException(status_code=409, detail=t("documents.err_count_finalize_first"))
    lines = [dict(l) for l in (row.state.get("line_items") or [])]
    idx = next((i for i, l in enumerate(lines) if l.get("item_id") == item_id), None)
    if idx is None:
        raise HTTPException(status_code=404, detail=t("documents.err_count_item_missing"))
    cq = payload.counted_qty
    lines[idx]["counted_qty"] = float(cq) if cq is not None else None
    await _set_list_fields(session, company_id, entity_id, user, {"line_items": lines})
    await session.commit()
    return {"ok": True}


class SetScannedBody(BaseModel):
    line_ids: list[str] = Field(default_factory=list, description="The chosen audit lines, each by its line id.")
    scanned: bool = Field(default=True, description="true: mark the lines as scanned. false: clear the mark.")


@lists_router.post("/{entity_id}/set-scanned", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/lists"}, summary="Mark chosen lines of a stock audit as accounted for, or clear the mark.")
@answers_with("changed", "skipped", "skipped_notice")
async def set_scanned(
    entity_id: str, payload: SetScannedBody,
    company_id=Depends(get_current_company_id), _: None = require_permission("edit_documents"), user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Toggle the scanned/accounted-for highlight (audited_at) on the audit lines ``line_ids``
    names. scanned=True marks the rows as scanned (stamps audited_at), scanned=False clears it.
    A line with no inventory item, or one already marked (clearing: not marked), is left as it
    is and named in ``skipped``; a choice of only such lines is refused (422) and changes
    nothing. The highlight otherwise persists indefinitely."""
    row = await _get_audit(session, company_id, entity_id, for_update=True)
    if row.state.get("status") != FINALIZED:
        raise HTTPException(status_code=409, detail=t("documents.err_count_finalize_first"))
    lines = [dict(l) for l in (row.state.get("line_items") or [])]
    indices = _selected_line_indices(lines, FulfillLinesRequest(line_ids=payload.line_ids))
    no_item = [i for i in indices if not line_item_id(lines[i])]
    already = [i for i in indices if i not in no_item and (lines[i].get("audited_at") is not None) == payload.scanned]
    skipped = sorted(_skipped_lines(lines, no_item, "no_item")
                     + _skipped_lines(lines, already, "scanned" if payload.scanned else "not_scanned"),
                     key=lambda s: s["line"])
    if len(skipped) == len(indices):
        _refuse_skipped("set-scanned", skipped)
    stamp = datetime.now(timezone.utc).isoformat() if payload.scanned else None
    changed = [i for i in indices if i not in no_item and i not in already]
    for i in changed:
        lines[i]["audited_at"] = stamp
    await _set_list_fields(session, company_id, entity_id, user, {"line_items": lines})
    await session.commit()
    result = {"changed": len(changed), "skipped": skipped}
    if skipped:
        result["skipped_notice"] = _skip_messages("set-scanned", skipped)
    return result


@lists_router.post("/{entity_id}/adjust", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/lists"}, summary="Apply a stock audit's counts to stock, adjusting each item to the quantity counted.")
async def adjust_audit(
    entity_id: str, company_id=Depends(get_current_company_id),
    _: None = require_permission("adjust_inventory"), user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    return await adjust_audit_record(entity_id, company_id, user, session, commit=True)


async def adjust_audit_record(entity_id: str, company_id: str, user, session: AsyncSession, *, commit: bool = True) -> dict:
    """Apply a finalized audit against fresh, locked inventory state. A counted lot whose stock is
    no longer what the count started from (sold, moved, held or adjusted since) is left as it is
    and named in ``not_adjusted``: its count would put back goods that left."""
    from celerp.services import auto_je

    at = datetime.now(timezone.utc).isoformat()  # one business day for the whole adjustment
    await lock_company(session, company_id)  # before the audit and item row locks (lock order)
    row = await _get_audit(session, company_id, entity_id, for_update=True)
    if row.state.get("status") != FINALIZED:
        raise HTTPException(status_code=409, detail=t("documents.err_finalize_count_before_adjusting_stock"))
    # The adjustment closes the audit, so it gives back what the audit holds first.
    await _release_holds(session, company_id=company_id, uid=user.id, owner=row)
    cycle = int(row.state.get("adjust_count") or 0)
    lines = [dict(l) for l in (row.state.get("line_items") or [])]
    audit_location = str(row.state.get("location_id") or "")
    counted_ids = sorted({
        str(l.get("item_id")) for l in lines
        if l.get("counted_qty") is not None and l.get("item_id")
    })
    locked: dict[str, Projection] = {}
    if counted_ids:
        locked = {
            p.entity_id: p for p in (await session.execute(
                select(Projection).where(
                    Projection.company_id == company_id,
                    Projection.entity_type == "item",
                    Projection.entity_id.in_(counted_ids),
                ).order_by(Projection.entity_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )).scalars().all()
        }

    from celerp.services.lot_origin import value_moved
    from celerp_inventory.projections import apply_item_event
    from celerp_inventory.services import cost_kept

    currency = await auto_je.company_currency(session, company_id)
    shrink_val = Decimal(0)
    over_val = Decimal(0)
    # Value lost and gained per inventory account of the lots counted.
    shrink_by: dict[str, Decimal] = {}
    over_by: dict[str, Decimal] = {}
    adjusted = 0
    skipped = 0
    not_adjusted: list[str] = []
    for l in lines:
        cq = l.get("counted_qty")
        if cq is None:
            skipped += 1
            continue
        item_id = str(l.get("item_id") or "")
        item = locked.get(item_id)
        item_location = str(item.location_id or item.state.get("location_id") or "") if item else ""
        live = float(item.state.get("quantity") or 0) if item else 0.0
        cqf = float(cq)
        if item is not None and abs(cqf - live) < 1e-9:
            continue
        on_hand = l.get("on_hand")
        if (item is None or (item.state.get("status") or "available") != "available"
                or (audit_location and item_location != audit_location)
                or (on_hand is not None and abs(float(on_hand) - live) >= 1e-9)):
            not_adjusted.append(str(l.get("sku") or l.get("name") or item_id))
            continue
        adjustment = {"new_qty": cqf, "reason": "audit", "source_list_id": entity_id, "prior_qty": live,
                      **cost_kept(item.state, cqf, currency)}
        # The undo puts back exactly the cost the lot had, once its unit cost is still what
        # the count left it at, so it is taken before the count moves the lot.
        l["prior_cost"] = {k: item.state[k] for k in ("cost_base", "landed_costs") if k in item.state}
        # The count moves what the lot recorded before less what it records after, to the cent,
        # so the books still carry the lot whatever its cost and landed pools round to. Units
        # found come in at the lot's average goods cost and bring no freight.
        after = apply_item_event(dict(item.state), "item.quantity.adjusted", adjustment)
        moved = value_moved(item.state, after, currency)
        adjustment["value"] = to_stored_float(moved)
        value = abs(moved)
        if value:
            bucket = shrink_by if cqf < live else over_by
            origin = lot_account(item.state)
            bucket[origin] = to_decimal(bucket.get(origin)) + to_decimal(value)
        if cqf < live:
            shrink_val = money_total((shrink_val, value))
        else:
            over_val = money_total((over_val, value))
        await emit_event(
            session, company_id=company_id, entity_id=item_id, entity_type="item",
            event_type="item.quantity.adjusted",
            data=adjustment,
            actor_id=user.id, location_id=None, source="audit", idempotency_key=str(uuid.uuid4()),
            metadata_={"audit_id": entity_id},
        )
        l["prior_qty"] = live
        l["adjustment_unit_cost"] = round_basis(auto_je.lot_unit_cost(after), refuse=False)
        l["adjusted"] = True
        adjusted += 1
    await auto_je.create_for_audit_adjustment(
        session, company_id=company_id, user_id=user.id, list_id=entity_id,
        shrinkage=shrink_by, overage=over_by, cycle=cycle, recorded=at,
    )
    await _emit_list(session, company_id, entity_id, "list.closed",
                     {"result": "stock_adjusted", "line_items": lines, "adjust_count": cycle + 1,
                      "not_adjusted": not_adjusted}, user)
    if commit:
        await session.commit()
    return {
        "adjusted": adjusted, "skipped": skipped, "not_adjusted": not_adjusted,
        "shrinkage_value": money_text(shrink_val, currency),
        "overage_value": money_text(over_val, currency),
    }


@lists_router.post("/{entity_id}/undo-adjust", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/lists"}, summary="Undo the stock adjustment a stock audit applied while stock still matches it.")
async def undo_audit_adjust(
    entity_id: str, company_id=Depends(get_current_company_id),
    _: None = require_permission("adjust_inventory"), user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Undo only while stock still equals the quantity this audit applied."""
    from celerp.services import auto_je
    from celerp.services.ledger_sources import last_event_id, lots_created_by

    await lock_company(session, company_id)  # before the audit and item row locks (lock order)
    row = await _get_audit(session, company_id, entity_id, for_update=True)
    if row.state.get("status") != CLOSED or row.state.get("result") != "stock_adjusted":
        raise HTTPException(status_code=409, detail=t("documents.err_audit_no_undo"))
    cycle = int(row.state.get("adjust_count") or 1) - 1
    lines = [dict(l) for l in (row.state.get("line_items") or [])]
    audit_location = str(row.state.get("location_id") or "")
    # The lots this count moved, and what each held and was set to, are what its own adjustment
    # events record (ledger_sources), never what its lines say: a line is state.
    counted = await lots_created_by(session, company_id, entity_id, "audit_id", event_type="item.quantity.adjusted",
                                    after=await last_event_id(session, company_id, entity_id, "list.reopened"))
    targets = [{**l, "prior_qty": counted[str(l["item_id"])]["prior_qty"],
                "counted_qty": counted[str(l["item_id"])]["new_qty"]}
               for l in {str(l.get("item_id")): l for l in lines if l.get("adjusted")}.values()
               if str(l.get("item_id")) in counted]
    item_ids = sorted({str(l.get("item_id")) for l in targets if l.get("item_id")})
    locked: dict[str, Projection] = {}
    if item_ids:
        locked = {
            p.entity_id: p for p in (await session.execute(
                select(Projection).where(
                    Projection.company_id == company_id,
                    Projection.entity_type == "item",
                    Projection.entity_id.in_(item_ids),
                ).order_by(Projection.entity_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )).scalars().all()
        }
    for l in targets:
        item_id = str(l.get("item_id") or "")
        item = locked.get(item_id)
        applied = l.get("counted_qty")
        item_location = str(item.location_id or item.state.get("location_id") or "") if item else ""
        if (item is None or applied is None or (item.state.get("status") or "available") != "available"
                or (audit_location and item_location != audit_location)):
            raise HTTPException(
                status_code=409,
                detail=t("documents.err_audit_undo_changed", sku=l.get("sku") or item_id),
            )
        if abs(float(item.state.get("quantity") or 0) - to_float(applied)) > 1e-9:
            raise HTTPException(
                status_code=409,
                detail=t("documents.err_audit_undo_stock", sku=l.get("sku") or item_id),
            )
        recorded_cost = l.get("adjustment_unit_cost")
        if recorded_cost is None:
            raise HTTPException(
                status_code=409,
                detail=t("documents.err_audit_undo_legacy", sku=l.get("sku") or item_id),
            )
        current_cost = auto_je.lot_unit_cost(item.state)
        tolerance = Decimal("1e-9") * max(Decimal(1), abs(to_decimal(recorded_cost)))
        if abs(current_cost - to_decimal(recorded_cost)) > tolerance:
            raise HTTPException(
                status_code=409,
                detail=t("documents.err_audit_undo_cost", sku=l.get("sku") or item_id),
            )
    # The count reopens and each lot goes back to what it held before the count.
    await require_moving_fits_units(session, company_id, entity_id, "list", {**row.state, "status": FINALIZED},
                                    also=[({"item_id": l["item_id"]}, l["prior_qty"]) for l in targets])
    for l in targets:
        item_id = str(l["item_id"])
        await emit_event(
            session, company_id=company_id, entity_id=item_id, entity_type="item",
            event_type="item.quantity.adjusted",
            data={"new_qty": float(l["prior_qty"]), "reason": "audit_undo", "source_list_id": entity_id,
                  **(l.get("prior_cost") or {})},
            actor_id=user.id, location_id=None, source="audit", idempotency_key=str(uuid.uuid4()),
            metadata_={"audit_id": entity_id},
        )
    lines = [{k: v for k, v in l.items() if k not in ("adjusted", "prior_qty", "adjustment_unit_cost", "prior_cost")}
             for l in lines]
    await auto_je.void_for_audit_adjustment(session, company_id=company_id, user_id=user.id,
                                            list_id=entity_id, cycle=cycle)
    await _emit_list(session, company_id, entity_id, "list.reopened", {"line_items": lines}, user)
    await session.commit()
    return {"ok": True}


# --- Write-off (disposal) list: seed from a selection, remove stock per line, post one JE ----------
# Mirrors the audit trio (create / set-line / terminal / undo) but is EVENT-based: the user enters the
# known quantity leaving stock per line, with a destination expense or equity account and a comment,
# rather than counting. The terminal carves or disposes each line's stock and posts one balanced JE.


def _receipt_measures(it: ReceivedItem, lot: dict, unit_map: dict, stock_qty: float) -> dict:
    """The weight and pieces a receipt line states for the ``stock_qty`` it brings into
    ``lot`` (the lot's state, or the new parcel's fields). The measure the lot is sold by is
    its quantity, so a different figure for it is refused rather than stored."""
    measures = _stated_measures(it.weight, it.pieces)
    sell_by = lot.get("sell_by") or ""
    for measure, sold_by in (("weight", is_weight_unit), ("pieces", is_pieces_unit)):
        if measure in measures and sold_by(sell_by, unit_map) and abs(measures[measure] - stock_qty) > 1e-9:
            name = str(lot.get("sku") or it.name or it.sku or "")
            raise HTTPException(status_code=422, detail=refusal(
                "docs.receive_measure_is_quantity",
                f"{name} is sold by {sell_by}, so the quantity received ({stock_qty:g}) is its measure. "
                "Leave that measure out or give the same figure.",
                name=name, unit=sell_by, qty=f"{stock_qty:g}"))
    return measures


def _stated_measures(weight: float | None, pieces: float | None) -> dict:
    """The weight and pieces a user states for a part of a lot, validated: a weight above 0,
    pieces a whole number above 0. A measure left out is not in the result."""
    out: dict = {}
    if weight is not None:
        if weight <= 0:
            raise HTTPException(status_code=422, detail=refusal(
                "lines.weight_invalid", "Weight must be greater than 0."))
        out["weight"] = float(weight)
    if pieces is not None:
        if pieces <= 0 or float(pieces) != int(pieces):
            raise HTTPException(status_code=422, detail=refusal(
                "lines.pieces_invalid", "Pieces must be a whole number greater than 0."))
        out["pieces"] = int(pieces)
    return out


class WriteoffCreateBody(BaseModel):
    entity_ids: list[str] = Field(default_factory=list)
    idempotency_key: str | None = None


async def _get_writeoff(session: AsyncSession, company_id, entity_id: str, *, for_update: bool = False) -> Projection:
    row = await (_get_list_for_update if for_update else _get_list)(session, company_id, entity_id)
    if row.state.get("list_type") != "writeoff":
        raise HTTPException(status_code=404, detail=t("documents.err_writeoff_not_found"))
    return row


async def _validate_writeoff_account(session, company_id, code: str) -> None:
    """A write-off destination must be a destination ``require_destinations`` accepts, of a
    WRITEOFF_ACCOUNT_TYPES class. Validated at the function level, never only in the picker:
    a direct API call cannot post to a header, an inactive account, or an asset, revenue or
    cost of sales account."""
    accounts = await require_destinations(session, company_id, {code})
    account_type = (accounts or {}).get(code, {}).get("account_type")
    if accounts is not None and account_type not in WRITEOFF_ACCOUNT_TYPES:
        raise HTTPException(status_code=422, detail=refusal(
            "posting.destination.not_write_off",
            f"Account {code} is of type {account_type}. A write-off goes to an expense or equity account.",
            code=code, type=account_type))


def _writeoff_seed_line(item: Projection, settings: dict) -> dict:
    """One draft write-off line for an item, seeded with its live on-hand, the company's shrinkage
    and write-off account (blank when none is set) and blank entry fields."""
    st = item.state
    return {"line_id": uuid.uuid4().hex, "item_id": item.entity_id, "sku": st.get("sku"),
            "name": st.get("name"), "quantity": float(st.get("quantity") or 0),
            "qty_out": None, "account": role_map(settings).get(AccountRole.STOCK_SHRINKAGE.value), "comment": ""}


@lists_router.post("/writeoff", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/lists", "x-celerp-agent-key": "idempotency_key"}, summary="Start a draft write-off list from chosen inventory items.")
async def create_writeoff_list(
    payload: WriteoffCreateBody,
    company_id=Depends(get_current_company_id),
    _: None = require_permission("edit_documents"),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Create a write-off list as a DRAFT seeded from the selected inventory items - the entry point for
    the inventory Write off bulk action. Each seeded line carries the item's on-hand quantity and blank
    qty_out/account/comment for on-page entry; Finalize locks it, then the Write off stock terminal
    removes the stock and posts one JE. Mirrors create_audit_list, but the seed source is the selection,
    not a location scan."""
    if not payload.entity_ids:
        raise HTTPException(status_code=422, detail=t("documents.err_select_at_least_one_item_write"))
    company = await locked_company(session, company_id)
    if (made := await _list_made(session, company_id, payload.idempotency_key, "writeoff")) is not None:
        return made
    lines: list[dict] = []
    for eid in payload.entity_ids:
        item = await session.get(Projection, {"company_id": company_id, "entity_id": eid})
        if item is None or item.entity_type != "item":
            continue  # non-item ids in the selection are skipped, never seeded as phantom lines
        lines.append(_writeoff_seed_line(item, company.settings or {}))
    if not lines:
        raise HTTPException(status_code=422, detail=t("documents.err_writeoff_no_items"))
    ref_id = await claim_number(session, company, list_sequence_key("writeoff", company.settings))
    entity_id = f"list:{ref_id}"
    data = {"list_type": "writeoff", "status": DRAFT, "ref_id": ref_id, "line_items": lines,
            "adjust_count": 0, "currency": company.settings.get("currency", "USD")}
    entry = await _emit_list(session, company_id, entity_id, "list.created", data, user, payload.idempotency_key)
    await session.commit()
    return {"event_id": entry.id, "id": entity_id, "ref_id": ref_id, "line_count": len(lines)}


@lists_router.post("/{entity_id}/writeoff-line", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/lists"}, summary="Set the quantity, account and comment of one line on a write-off list.")
async def set_writeoff_line(
    entity_id: str, payload: WriteoffLineBody,
    company_id=Depends(get_current_company_id),
    _: None = require_permission("edit_documents"),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Set (or append) a write-off line's quantity-out, destination account and comment, on-page while
    the list is a draft. Pass line_id to edit a seeded line, or item_id (no line_id) to add another line
    for an item already selectable on the list - the SAME item can be written off to two accounts
    (spoiled -> wastage, sampled -> marketing). qty_out and account are validated at the function
    level."""
    row = await _get_writeoff(session, company_id, entity_id, for_update=True)
    if row.state.get("status") != DRAFT:
        raise HTTPException(status_code=409, detail=t("documents.err_writeoff_not_draft"))
    lines = [dict(l) for l in (row.state.get("line_items") or [])]
    if payload.line_id is not None:
        line = next((l for l in lines if l.get("line_id") == payload.line_id), None)
        if line is None:
            raise HTTPException(status_code=404, detail=t("documents.err_writeoff_line_gone"))
    elif payload.item_id is not None:
        item = await session.get(Projection, {"company_id": company_id, "entity_id": payload.item_id})
        if item is None or item.entity_type != "item":
            raise HTTPException(status_code=404, detail=t("inventory.err_item_not_found"))
        line = _writeoff_seed_line(item, await current_settings(session, company_id))
        lines.insert(0, line)  # newest line to the top (GDR 2n)
    else:
        raise HTTPException(status_code=422, detail=t("documents.err_line_id_item_id_required"))

    if payload.qty_out is not None:
        q = float(payload.qty_out)
        on_hand = float(line.get("quantity") or 0)
        if q <= 0:
            raise HTTPException(status_code=422, detail=t("inv.quantity_must_be_greater_than_0"))
        if q > on_hand:
            raise HTTPException(status_code=422, detail=t("documents.err_writeoff_over_stock", qty=q, on_hand=on_hand))
        line["qty_out"] = q
    line.update(_stated_measures(payload.weight, payload.pieces))
    if payload.account is not None:
        await _validate_writeoff_account(session, company_id, payload.account)
        line["account"] = payload.account
    if payload.comment is not None:
        line["comment"] = payload.comment
    await _set_list_fields(session, company_id, entity_id, user, {"line_items": lines})
    await session.commit()
    return {"ok": True, "line_id": line["line_id"]}


@lists_router.post("/{entity_id}/write-off", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/lists"}, summary="Write off the stock on a write-off list, removing it from stock and posting the loss.")
async def write_off_stock(
    entity_id: str, company_id=Depends(get_current_company_id),
    _: None = require_permission("adjust_inventory"), user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Write-off terminal (manager): in one step, validate every intended line, remove each line's
    qty_out from stock and post one balanced JE (one debit per destination account against a single
    Inventory credit). Runs from a draft (finalized inline after validation) or a finalized list. A
    full-quantity line disposes the whole item row; a partial line carves a child lot via the shared
    split primitive and disposes that. Every disposed portion ends as a hidden `disposed` item - the
    permanent disposal record. Lines with no quantity entered are skipped and reported; a line with a
    quantity but an invalid account/item/quantity rejects the whole action. Reversible via
    undo-write-off."""
    from celerp.services import auto_je
    from celerp_inventory.projections import DEFAULT_ITEM_STATUS, writable_off
    from celerp_inventory.routes import split_off_child
    at = datetime.now(timezone.utc).isoformat()  # one business day for the whole write-off
    # Row-lock the list for the whole transaction: this terminal moves ledger value, so a second
    # concurrent run must serialize (a double run would double-carve and post twice). The audit terminal
    # only reads status; the ledger effect here is why the write-off locks and the audit does not.
    row = (await lock_projections(session, company_id, [entity_id])).get(entity_id)
    if row is None or row.state.get("list_type") != "writeoff":
        raise HTTPException(status_code=404, detail=t("documents.err_writeoff_not_found"))
    status = row.state.get("status")
    if status not in (DRAFT, FINALIZED):
        raise HTTPException(status_code=409, detail=t("documents.err_writeoff_processed"))
    # The write-off closes the list, so it gives back what the list holds first; the stock
    # it removes is then judged as the available stock it has become.
    await _release_holds(session, company_id=company_id, uid=user.id, owner=row)
    cycle = int(row.state.get("adjust_count") or 0)
    lines = [dict(l) for l in (row.state.get("line_items") or [])]
    # Pre-flight: an "intended" line is one the user entered a quantity on. Every intended line must be
    # fully valid BEFORE anything is disposed, so a line the user meant to write off but left incomplete
    # rejects the whole action (no silent skip, no false success). Untouched (no-qty) lines are the only
    # legitimately skipped-and-reported lines.
    intended = [l for l in lines if l.get("qty_out") is not None]
    if not intended:
        raise HTTPException(status_code=422,
                            detail=t("documents.err_enter_quantity_destination_account_each_item"))
    prepared: list[tuple[dict, Projection, float]] = []  # (line, item, qty_out)
    # Validate every intended line's account and quantity, and collect the distinct item ids to lock.
    want_ids: set[str] = set()
    for l in intended:
        name = l.get("name") or l.get("sku") or l.get("item_id") or "item"
        account = l.get("account")
        if not account:
            raise HTTPException(status_code=422, detail=t("documents.err_name_choose_destination_account", name=name))
        await _validate_writeoff_account(session, company_id, account)
        qty_out = float(l.get("qty_out"))
        if qty_out <= 0:
            raise HTTPException(status_code=422, detail=t("error.qty_positive", label=name))
        want_ids.add(l.get("item_id"))
    # Lock every distinct item projection FOR UPDATE in one deterministic (entity_id-sorted) batch: two
    # concurrent runs that share items acquire them in the same order (no deadlock), and each reads the
    # other's committed decrement. populate_existing overwrites any stale identity-map copy, closing the
    # unlocked-read hazard the plain get left open. The company lock taken with the list row above also
    # covers the child lot a partial line carves.
    locked: dict[str, Projection] = {
        p.entity_id: p for p in (await session.execute(
            select(Projection).where(
                Projection.company_id == company_id,
                Projection.entity_id.in_(sorted(want_ids)),
            ).order_by(Projection.entity_id).with_for_update().execution_options(populate_existing=True)
        )).scalars().all()
    }
    # From each item's LOCKED fresh state, re-check availability and capture its live quantity and
    # unit cost once (the unit cost each disposal records).
    live_by_item: dict[str, float] = {}
    unit_cost_by_item: dict[str, float] = {}
    for l in intended:
        name = l.get("name") or l.get("sku") or l.get("item_id") or "item"
        item = locked.get(l.get("item_id"))
        # Only a lot writable_off takes: a status it cannot be written off from, or one the books no
        # longer carry (an expired lot that gave its value up), has nothing to write off here, since
        # crediting its account would take value the books never held.
        if item is None or item.entity_type != "item" or not writable_off(item.state):
            raise HTTPException(status_code=422, detail=t("documents.err_writeoff_item_gone", name=name))
        live_by_item[item.entity_id] = float(item.state.get("quantity") or 0)
        unit_cost_by_item.setdefault(item.entity_id, round_basis(auto_je.lot_unit_cost(item.state), refuse=False))
        prepared.append((l, item, float(l.get("qty_out"))))
    # Aggregate availability: the same item can appear on several lines (two destination accounts), so
    # validate the SUM of its write-off quantities against live stock, not each line on its own.
    agg: dict[str, float] = {}
    for l, item, qty_out in prepared:
        agg[item.entity_id] = round(agg.get(item.entity_id, 0.0) + qty_out, 10)
    for item_id, total_out in agg.items():
        live = live_by_item[item_id]
        if total_out > live + 1e-9:
            name = locked[item_id].state.get("sku") or item_id
            raise HTTPException(
                status_code=422,
                detail=t("documents.err_writeoff_total_over", name=name, total=total_out, live=live),
            )
    skipped = len(lines) - len(intended)  # untouched (no-qty) lines, reported alongside the write-off
    # Single step: a draft write-off is finalized inline here, after validation passes, so the manager
    # removes stock in one click. The writeoff behaviour has no finalize milestone (pure status
    # transition), and this runs under the same row lock/transaction as the disposal below, so the
    # finalize and the disposal are atomic - a later failure rolls both back and the list stays a draft.
    if status == DRAFT:
        await _emit_list(session, company_id, entity_id, "list.finalized",
                         {"status": FINALIZED, "finalized_at": at}, user)
    # Each line's value is money in the company currency; the account debits and the Inventory
    # credit are sums of those rounded values, so the entry balances.
    currency = await auto_je.company_currency(session, company_id)
    origins = {item.entity_id: lot_account(item.state or {}) for _l, item, _q in prepared}
    debits: dict[str, Decimal] = {}
    credits: dict[str, Decimal] = {}
    written_off = 0
    remaining: dict[str, float] = dict(live_by_item)
    from celerp.services.lot_origin import value_moved

    for l, item, qty_out in prepared:
        account = l.get("account")
        unit_cost = unit_cost_by_item[item.entity_id]
        origin = origins[item.entity_id]
        sku = item.state.get("sku") or ""  # read before any rollback expires the ORM row
        prior_status = item.state.get("status") or "available"
        rem = remaining[item.entity_id]
        key = {"company_id": company_id, "entity_id": item.entity_id}
        before = dict((await session.get(Projection, key, populate_existing=True)).state)
        try:
            if abs(qty_out - rem) < 1e-9:
                disposed_eid = l["item_id"]  # the line consuming the item's remainder disposes the row in place, no split
            else:
                # The part written off carries the weight and pieces the line states; one it does
                # not state is unknown on both sides, never guessed.
                disposed_eid, _sku = await split_off_child(
                    session, company_id=company_id, user_id=user.id, parent_proj=item,
                    child_qty=qty_out, child_weight=l.get("weight"), child_pieces=l.get("pieces"),
                    action="write_off",
                )
        except (ValueError, HTTPException) as exc:
            # A part that cannot be carved (a lot that may not be split, a weight above the lot's)
            # rejects the whole terminal: roll back so nothing is disposed and no JE posts.
            await session.rollback()
            if isinstance(exc, HTTPException):
                raise
            raise HTTPException(status_code=409, detail=catalog_refusal(
                "documents.err_writeoff_failed", sku=sku, error=refusal_detail(exc)))
        # The part leaving takes what the lot recorded less what it keeps, to the cent, the way
        # a sale relieves it, so the books still carry what is left of the lot.
        kept = None if disposed_eid == l["item_id"] else (
            await session.get(Projection, key, populate_existing=True)).state
        value = value_moved(before, kept, currency)
        credits[origin] = money_total((credits.get(origin, Decimal(0)), value))
        await emit_event(
            session, company_id=company_id, entity_id=disposed_eid, entity_type="item",
            event_type="item.written_off",
            data={"account": account, "qty": qty_out, "unit_cost": unit_cost, "cost_total": to_stored_float(value),
                  "reason": l.get("comment") or None, "source_list_id": entity_id,
                  "doc_number": row.state.get("ref_id") or None, "prior_status": None if prior_status == DEFAULT_ITEM_STATUS else prior_status},
            actor_id=user.id, location_id=None, source="writeoff", idempotency_key=str(uuid.uuid4()),
            metadata_={"writeoff_id": entity_id},
        )
        debits[account] = money_total((debits.get(account, Decimal(0)), value))
        l["disposed_entity_id"] = disposed_eid
        l["disposed_qty"] = qty_out
        l["adjusted"] = True
        written_off += 1
        remaining[item.entity_id] = round(rem - qty_out, 10)
    # Goods that carried no cost leave no value to move: no line, and no entry when none is left.
    # The amounts stay exact to the posting boundary, which writes each as stored (stored_parts).
    entries = [{"account": acct, "debit": val, "credit": 0.0} for acct, val in debits.items() if val]
    if entries:
        entries += await auto_je.stock_relief_lines(session, company_id, credits)
    await auto_je.create_for_line_adjustment(
        session, company_id=company_id, user_id=user.id, list_id=entity_id,
        kind="writeoff", entries=entries, cycle=cycle, recorded=at,
    )
    await _emit_list(session, company_id, entity_id, "list.closed",
                     {"result": "written_off", "line_items": lines, "adjust_count": cycle + 1}, user)
    await session.commit()
    return {"written_off": written_off, "skipped": skipped, "value": money_text(money_total(debits.values()), currency)}


@lists_router.post("/{entity_id}/undo-write-off", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/lists"}, summary="Undo a write-off, voiding its entry and putting the stock back.")
async def undo_write_off(
    entity_id: str, company_id=Depends(get_current_company_id),
    _: None = require_permission("adjust_inventory"), user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Reverse a write-off (manager): void its JE and restore each disposed lot to the status it was
    written off from (an expired lot is expired again, still on the books). A carved child lot is NOT
    re-merged into its parent - it returns as its own lot, so quantity is
    conserved (parent remainder + restored child = the original). Reopens the list (closed -> finalized)
    so it can be re-run."""
    from celerp.services import auto_je
    from celerp.services.ledger_sources import last_event_id, lots_created_by
    from celerp_inventory.routes import _kept

    # Lock the projection: undo reads each disposed line, restores its lot, and writes the line_items
    # array back (read-modify-write), so it must serialize against a concurrent re-run/undo.
    await lock_company(session, company_id)  # before the list row lock (lock order)
    row = await _get_writeoff(session, company_id, entity_id, for_update=True)
    if row.state.get("status") != CLOSED or row.state.get("result") != "written_off":
        raise HTTPException(status_code=409, detail=t("documents.err_writeoff_no_undo"))
    await require_moving_fits_units(session, company_id, entity_id, "list", {**row.state, "status": FINALIZED})
    cycle = int(row.state.get("adjust_count") or 1) - 1
    # The lots this run disposed are the ones its own write-off events name (ledger_sources), never
    # the ones its lines name: a line is state, so it can point an undo at nobody else's lot.
    disposed = await lots_created_by(session, company_id, entity_id, "writeoff_id", event_type="item.written_off",
                                     after=await last_event_id(session, company_id, entity_id, "list.reopened"))
    lot_event = {"entity_type": "item", "actor_id": user.id, "location_id": None, "source": "writeoff",
                 "metadata_": {"writeoff_id": entity_id}}
    for lot_id, written_off in disposed.items():
        # Back in stock first; an expired lot then expires again the way Expire does, so it keeps
        # its stock on the books (lot_origin.in_stock) as it did before the write-off.
        await emit_event(session, company_id=company_id, entity_id=lot_id, event_type="item.status.set",
                         data={"new_status": "available", "reason": "writeoff_undo"},
                         idempotency_key=str(uuid.uuid4()), **lot_event)
        if written_off.get("prior_status") == "expired":
            await emit_event(session, company_id=company_id, entity_id=lot_id, event_type="item.expired",
                             data={"reason": "writeoff_undo", **_kept("expired")},
                             idempotency_key=str(uuid.uuid4()), **lot_event)
    lines = [{k: v for k, v in l.items() if k not in ("adjusted", "disposed_entity_id", "disposed_qty")}
             for l in (row.state.get("line_items") or [])]
    # Corrections recorded after the disposal belong to this write-off cycle.
    # Undo them with the original entry in this same transaction, leaving the
    # restored lots on the books at their current corrected costs. They are the
    # corrections this List posted, by the one rule that says what a List posted.
    for adjustment_id in await record_entry_ids(session, company_id, entity_id, trigger="writeoff_cost.adjusted"):
        await auto_je.void_for_list_adjustment(
            session, company_id=company_id, user_id=user.id, list_id=entity_id,
            scope=auto_je.list_adjustment_scope(adjustment_id, "writeoff_cost"), kind="writeoff_cost")
    await auto_je.void_for_list_adjustment(session, company_id=company_id, user_id=user.id,
                                           list_id=entity_id, kind="writeoff", cycle=cycle)
    await _emit_list(session, company_id, entity_id, "list.reopened", {"line_items": lines}, user)
    await session.commit()
    return {"ok": True}


class ListChangeTypeBody(BaseModel):
    list_type: str


@lists_router.post("/{entity_id}/change-type", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/lists"}, summary="Change the type of a draft or finalized list.")
async def change_list_type(
    entity_id: str, payload: ListChangeTypeBody,
    company_id: str = Depends(get_current_company_id), _: None = require_permission("edit_documents"), user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Change a list's type while it is a draft OR issued (finalized). The change is just another
    event in history, so everything the list did under its old type stays recorded; terminal/
    financial actions are gated by status, so re-typing can't undo or fabricate past work. Type
    fields persist (nothing is zeroed). Switching a FINALIZED list to audit re-freezes the on-hand
    baseline that the audit's own finalize would have captured, so variance/Adjust stay correct.
    Closed/void lists are terminal — duplicate instead. A draft whose new type draws another
    counter takes that counter's number, so its number reads as its type's; an issued list
    keeps the number it was issued under. An issued list made a transfer goes back to draft
    first: issuing a transfer names its destination and holds its goods, which it has not done."""
    company = await locked_company(session, company_id)
    row = await _get_list_for_update(session, company_id, entity_id)
    state = row.state
    new_type = payload.list_type
    if new_type not in LIST_TYPES:
        raise HTTPException(status_code=422, detail=t("documents.err_unknown_list_type_new_type", new_type=new_type))
    status = state.get("status")
    if status not in (DRAFT, FINALIZED):
        raise HTTPException(status_code=409,
                            detail=t("documents.err_list_type_locked"))
    if status == FINALIZED:
        # A write-off finalizes without Issue's check, so a finalized list may still hold a "--"
        # line that a re-type would issue.
        refuse_unset_line_tax(state.get("line_items"), state)
        if state.get("list_type") == "transfer" and new_type != "transfer":
            await _release_holds(session, company_id=company_id, uid=user.id, owner=row)
        elif new_type == "transfer" and state.get("list_type") != "transfer":
            await _emit_list(session, company_id, entity_id, "list.reverted",
                             {"status": DRAFT, "reverted_by": str(user.id), "issue_again": True}, user)
            status = DRAFT
    fields: dict = {"list_type": new_type}
    counter = list_sequence_key(new_type, company.settings)
    if status == DRAFT and counter != list_sequence_key(state.get("list_type"), company.settings):
        fields["ref_id"] = await claim_number(session, company, counter)
    if new_type == "audit" and status == FINALIZED:
        lines = [dict(l) for l in (state.get("line_items") or [])]
        await _lock_audit_lines(session, company_id, lines, keep_unlinked_on_hand=True)
        fields["line_items"] = lines
    elif behavior(new_type).customs and status == FINALIZED:
        fields.update(await customs_snapshot(session, company_id, state.get("line_items") or []))
    await _set_list_fields(session, company_id, entity_id, user, fields)
    await session.commit()
    return {"ok": True, "list_type": new_type, "ref_id": fields.get("ref_id", state.get("ref_id"))}


@lists_router.post("/{entity_id}/send", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/lists", "x-celerp-agent-key": "idempotency_key", "x-celerp-agent-outside": True}, summary="Record a finalized list as sent.")
async def send_list(
    entity_id: str, payload: DocSendBody = DocSendBody(),
    company_id: str = Depends(get_current_company_id), _: None = require_permission("edit_documents"), user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Record a finalized list as sent (sets the `sent_at` milestone; status stays finalized) and,
    if a recipient is given, fire the relay email — the same Send / Mark-as-sent mechanism documents
    use. `sent_via="manual"` (no recipient) is the Mark-as-sent path."""
    row = await _get_list_for_update(session, company_id, entity_id)
    if row.state.get("status") != FINALIZED:
        raise HTTPException(status_code=409, detail=refusal(
            "docs.list_issue_before_send", "Issue the list before sending it."))
    now = datetime.now(timezone.utc).isoformat()
    await _set_list_fields(session, company_id, entity_id, user,
                           {"sent_at": now, "sent_via": payload.sent_via or "email",
                            "sent_to": payload.sent_to})
    view_url = None
    if payload.sent_to:
        from celerp_docs.routes_share import send_view_url
        view_url = await send_view_url(session, company_id, entity_id)
    # One commit for both paths: the mark as sent (no recipient) writes just as the email does.
    await session.commit()
    if payload.sent_to:
        from celerp_docs.doc_email import compose_doc_email
        ref = row.state.get("ref_id") or entity_id.split(":")[-1]
        company_row = await session.get(Company, company_id)
        sender = company_row.name if company_row else "Your supplier"
        lang = document_language(row.state, await _doc_contact_state(session, company_id, row.state),
                                 (company_row.settings or {}) if company_row else {})
        label = doc_type_label("list", lang=lang)
        subject = (payload.subject or "").strip() or t(
            "documents.email_subject", lang=lang, type=label, number=ref, company=sender)
        html, text = compose_doc_email(
            doc_type_label=label, doc_number=ref, contact_name=row.state.get("contact_name"),
            total=row.state.get("total", 0),
            currency=row.state.get("currency", "USD"), message=payload.message, view_url=view_url, lang=lang,
        )
        reply_to = await _sender_reply_to(session, company_id, user)
        _email_with_receipt(
            company_id, f"{doc_type_label('list')} #{ref}", payload.sent_to, f"/lists/{entity_id}",
            to=payload.sent_to, subject=subject, body_html=html, body_text=text,
            reply_to=reply_to, from_name=sender, cc=payload.cc or "", bcc=payload.bcc or "")
    return {"ok": True}


@lists_router.post("/{entity_id}/unmark-sent", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/lists"}, summary="Clear the sent mark of a finalized list.")
async def unmark_list_sent(
    entity_id: str, company_id: str = Depends(get_current_company_id),
    _: None = require_permission("edit_documents"),
    user=Depends(get_current_user), session: AsyncSession = Depends(get_session),
) -> dict:
    """Clear the sent milestone (the list stays finalized)."""
    await _get_list_for_update(session, company_id, entity_id)
    await _set_list_fields(session, company_id, entity_id, user,
                           {"sent_at": None, "sent_via": None, "sent_to": None})
    await session.commit()
    return {"ok": True}


class ListMoveBody(BaseModel):
    to_location_id: str | None = None  # the transfer's own destination when not given
    expected_version: int | None = None  # the version of the transfer the person received it from


@lists_router.post("/{entity_id}/move", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/lists"}, summary="Move the quantity on each line of a finalized transfer list to its destination location.")
async def move_transfer(
    entity_id: str, payload: ListMoveBody,
    company_id=Depends(get_current_company_id), _: None = require_permission("edit_documents"), user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Receive a finalized transfer: relocate what each line states to the destination, by
    emitting the inventory `item.transferred` event per line (stock is owned by inventory; docs only
    emits the event). A line for the whole lot (or naming no quantity) moves the lot itself; a line
    below it splits that part off with the shared split primitive, which keeps the lot's expiry and
    unit cost, and moves the part; lines asking for more than the lot holds are refused. The line
    records what it moved, the goods held in transit become available there, and the transfer is
    closed as received. A repeated request answers the same and records nothing more."""
    from celerp.services.lot_origin import RETIRED
    from celerp_inventory.routes import _build_transfer_data, _kept, document_held, split_off_child

    await lock_company(session, company_id)  # before the list row lock (lock order)
    row = await _get_list_for_update(session, company_id, entity_id)
    if (row.state.get("list_type") or "") != "transfer":
        raise HTTPException(status_code=409, detail=t("documents.err_transfer_only"))
    to_location_id = payload.to_location_id or row.state.get("to_location_id")
    if row.state.get("status") == CLOSED:
        if to_location_id != row.state.get("to_location_id"):
            raise HTTPException(status_code=409, detail=t("documents.err_transfer_received"))
        return {"moved": sum(1 for l in row.state.get("line_items") or [] if l.get("moved_entity_id")),
                "to_location_id": to_location_id}
    if row.state.get("status") != FINALIZED:
        raise HTTPException(status_code=409, detail=t("documents.err_issue_transfer_before_moving_its_items"))
    if payload.expected_version is not None and row.version != payload.expected_version:
        raise _stale_doc("documents.err_list_changed")
    if not to_location_id:
        raise HTTPException(status_code=422, detail=t("documents.err_transfer_destination"))
    lines = [dict(l) for l in (row.state.get("line_items") or [])]
    # Lines not moved yet take their quantity from the lot, read locked (entity_id order, as the
    # write-off does); their sum per lot is checked against what it holds before anything moves.
    first = [l for l in lines if not l.get("moved_entity_id") and (l.get("item_id") or l.get("entity_id"))]
    want = sorted({l.get("item_id") or l.get("entity_id") for l in first})
    locked: dict[str, Projection] = {
        p.entity_id: p for p in (await session.execute(
            select(Projection).where(Projection.company_id == company_id, Projection.entity_id.in_(want))
            .order_by(Projection.entity_id).with_for_update().execution_options(populate_existing=True)
        )).scalars().all()
    } if want else {}
    remaining = {eid: float(p.state.get("quantity") or 0) for eid, p in locked.items()}
    _refuse_held_elsewhere(locked.values(), entity_id)
    _refuse_transfer_over(first, locked)
    moved = 0
    for l in lines:
        lot = l.get("item_id") or l.get("entity_id")
        goods = l.get("moved_entity_id") or lot
        if not goods:
            continue
        if goods == lot and lot in remaining and not l.get("moved_entity_id"):
            qty = remaining[lot] if l.get("quantity") is None else float(l["quantity"])
            if remaining[lot] - qty > 1e-9:
                # A part starts Available, so it may come only off goods the company holds on
                # its books and no document holds: one of a sold, memo or reserved lot would be
                # stock nobody owns or goods taken from the document behind its back.
                state, name = locked[lot].state, locked[lot].state.get("sku") or lot
                if not in_stock(state) or document_held(state):
                    await session.rollback()  # an earlier line's move goes back with it
                    raise HTTPException(status_code=409, detail=t(
                        "documents.err_transfer_part_held", name=name, lot_status=state.get("status") or ""))
                try:
                    goods, _sku = await split_off_child(
                        session, company_id=company_id, user_id=user.id, parent_proj=locked[lot],
                        child_qty=qty, child_weight=l.get("weight"), child_pieces=l.get("pieces"),
                        action="transfer",
                    )
                except ValueError as exc:
                    # Measures that do not fit the lot (a weight unlike the quantity of a lot sold
                    # by weight, pieces above the lot's) refuse the whole move.
                    await session.rollback()
                    raise HTTPException(status_code=409, detail=catalog_refusal(
                        "documents.err_transfer_split_failed", name=name, error=refusal_detail(exc)))
                # A part starts Available (split_off_child); moving it changes where the goods are,
                # not what they are, so a part of an expired or archived lot keeps that status and
                # stays on the books as its lot does.
                if (status := locked[lot].state.get("status")) in RETIRED:
                    await emit_event(
                        session, company_id=company_id, entity_id=goods, entity_type="item",
                        event_type="item.status.set", data={"new_status": status, **_kept(status)},
                        actor_id=user.id, location_id=None, source="transfer",
                        idempotency_key=str(uuid.uuid4()), metadata_={"transfer_id": entity_id},
                    )
                await _point_line_at(session, company_id, l, goods)
            remaining[lot] = round(remaining[lot] - qty, 10)
        move = await _build_transfer_data(session, company_id, goods, to_location_id)
        if move["from_location_id"] != move["to_location_id"]:
            await emit_event(
                session, company_id=company_id, entity_id=goods, entity_type="item",
                event_type="item.transferred", data=move,
                actor_id=user.id, location_id=to_location_id, source="transfer",
                idempotency_key=str(uuid.uuid4()), metadata_={"transfer_id": entity_id},
            )
        l["from_location_id"] = move["from_location_id"]
        l["moved_entity_id"] = goods
        moved += 1
    await _release_holds(session, company_id=company_id, uid=user.id, owner=row)
    await _emit_list(session, company_id, entity_id, "list.closed",
                     {"result": "received", "line_items": lines, "to_location_id": to_location_id,
                      "moved_at": datetime.now(timezone.utc).isoformat()}, user)
    await session.commit()
    return {"moved": moved, "to_location_id": to_location_id}



class AccountingSyncSelection(BaseModel):
    entity_ids: list[str] = Field(min_length=1, max_length=200)
    excluded: bool
    operation_id: uuid.UUID


@router.post("/accounting-sync/bulk", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/docs", "x-celerp-agent-selection": "entity_ids", "x-celerp-agent-result-permissions": ["set_sales_doc_prices", "view_contacts", "view_inventory_costs"]}, summary="Choose which documents are sent to the connected accounting app.")
async def update_accounting_sync_selection(
    body: AccountingSyncSelection,
    company_id: str = Depends(get_current_company_id),
    _: None = require_permission("edit_documents"),
    role: str = Depends(get_current_role),
    settings: dict = Depends(get_current_company_settings),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """One reviewed selection of documents, committed atomically with their audit events."""
    if len(set(body.entity_ids)) != len(body.entity_ids):
        raise HTTPException(422, t("documents.err_document_selection_contains_duplicates"))
    await locked_company(session, company_id)
    items = (await session.execute(select(Projection).where(
        Projection.company_id == company_id,
        Projection.entity_id.in_(body.entity_ids),
    ).order_by(Projection.entity_id).with_for_update())).scalars().all()
    if len(items) != len(body.entity_ids) or any(row.entity_type != "doc" for row in items):
        raise HTTPException(404, t("documents.err_document_selection_not_found"))
    changed = 0
    for row in items:
        prior = bool((row.state or {}).get("accounting_sync_excluded"))
        if prior == body.excluded:
            continue
        identity = hashlib.sha256(row.entity_id.encode()).hexdigest()[:24]
        await write_doc_patch(
            session, company_id, role, settings, user, row.entity_id,
            DocPatch(
                fields_changed={
                    "accounting_sync_excluded": {"old": prior, "new": body.excluded},
                },
                idempotency_key=f"accounting-sync:{body.operation_id}:{identity}",
            ),
        )
        changed += 1
    await session.commit()
    return {"updated": changed, "selected": len(items)}
