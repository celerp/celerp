# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

from __future__ import annotations

import asyncio
import logging
import uuid
import math
import re
import time
import json as _json
from decimal import Decimal
from typing import Callable, NamedTuple

from fasthtml.common import *
from starlette.requests import Request
from starlette.responses import RedirectResponse

from urllib.parse import parse_qsl, quote_plus, urlencode

import ui.api_client as api
from ui.components.icons import icon, import_icon
from ui.components.activity import fmt_qty
from ui.components.disputes import dispute_notes
from ui.api_client import APIError, error_code, error_message
from celerp.accounting_roles import account_label
from celerp.downloads import content_disposition
from celerp.exchange.en16931 import TYPE_CODES as EINVOICE_TYPE_CODES
from celerp.services.csv_export import CELERP_EXPORT_FIELD, csv_line, csv_unquote_rows
from celerp.services.units import (
    DEFAULT_UNITS, RECEIVE_KINDS, build_unit_map, default_receive_as, format_qty, is_non_stock_line, line_receive_kind, plain_number,
    quantity_step, sum_quantities, unit_decimals,
)
from celerp.services.line_measures import identifier_backfill, item_measure_meta, line_identifier, line_label, line_name, measure_locks, measure_sublines, qty_label, resolve_line_measures, splitting_allowed
from ui.components.shell import base_shell, page_header, toast_header, page_title
from ui.components.list_page import date_range_select, filter_field, filter_panel, list_footer, list_page_header, list_selection_line, list_toolbar, more_filters, period_fields, select_field
from ui.security import attachment_sender, not_permitted_redirect
from celerp.services.peer_lines import UNRESTRICTED
from ui.components.funds import ALL as FUND_ALL, DOCUMENT as FUND_DOCUMENT, FundView, document_meta as fund_document_meta, editor as fund_editor, line_cell as fund_line_cell, save_answer as fund_save_answer, set_all as fund_set_all, shows_funds
from ui.components.pack_fields import add_pack_field_routes, pack_fields_card, pack_fields_state
from ui.components.table import column_manager, even_rows, format_cell, not_set_mark, search_bar, search_results, EMPTY, PARTY_PRELOAD, pagination, per_page_value, server_pager, searchable_select, breadcrumbs, status_cards, empty_state_cta, period_all_time_link, period_empty_text, fmt_money, fmt_rate, format_value, currency_symbol, unwrap_address, col_resize_script, bank_account_options as _bank_account_options, display_cell, editable_cell, empty_mark, display_enum, display_unit, doc_href, doc_status_badge, doc_status_shown, status_chip
from celerp.services.background import spawn_background
from celerp.services.payments import STRIPE
from celerp.services.record_quantities import TEMPLATE_DOC_TYPES
from celerp.services.document_lines import line_item_id
from celerp.services.business_time import business_today
from celerp.services.doc_balance import MEMO_DRAW_STATUSES, doc_tax, doc_value, is_awaiting_payment, is_overdue_document, is_owed, outstanding_balance
from celerp.services.record_quantities import FULFILLABLE_STATUSES, RECEIVABLE_STATUSES
from celerp.services.money import (currency_dp, doc_rate, document_line_amount, money_text, money_total, own_currency, rate_dp, round_money,
                                   round_rate, to_decimal, to_float)
from celerp.services.pricing import DEFAULT_PRICE_LIST_NAME, line_price_list, resolve_price
from celerp.tax_regimes import (charged, default_line_taxes, doc_side, holds_tax, item_line_taxes, legacy_line_taxes, line_tax,
                                line_tax_unset, matching_tax, outdated_tax_holders, set_new_line_taxes, tax_day, tax_entries,
                                tax_holder_name, tax_summary, tax_text, taxes_for, taxes_in_force, taxes_on)
from celerp.services.payment_terms import due_date_for_terms
from celerp.services.permissions import missing_permission_text, role_has_permission
from ui.components.import_access import can_import_documents
from ui.module_slots import connected_connector_ids, required_connectors, visible_slot_contributions
from celerp.output.document_context import letterhead_fields, prepare_document_output
from celerp.output.layout import list_type_label, tax_row_label, withheld_amounts
from ui.components.activity import EVENT_TYPE_LABELS, actor_label, format_timestamp
from ui.components.notes import notes_tab as _shared_notes_tab, note_edit_form as _shared_note_edit_form
from ui.components.cards import detail_view_toggle, detail_views, dismissible, empty_section, section_card, section_header
from ui.components.files import file_upload_zone, files_error, files_section as _shared_doc_files_section, files_session_expired
from ui.components.encode import as_js, call, css_string, EVENT, html_response, js_value, raw_html, safe_url, THIS, to_markup
from ui.components.doc_money import ATTRS as DOC_MONEY_ATTRS, redraw_trigger as doc_money_redraw
from ui.components.preview_confirm import FORM_ATTRS as CONFIRMS_PREVIEW, PREVIEW_ATTRS, binding_input, confirmed_binding
from ui.components.operation_key import FIELD as OPERATION_KEY_FIELD
from ui.components.operation_key import (
    kept_operation_key, operation_key_attrs, operation_key_input, operation_key_vals, required_operation_key, submitted_operation_key,
)


from celerp.output.doc_print import (
    INVOICE_LAYOUT_DOC_TYPES as _INVOICE_LAYOUT_DOC_TYPES,
    input_money,
    money_step as _money_step,
    input_rate,
    render_doc_print_html,
)

# Free-send quota advertised by the relay's public auth-methods endpoint.
# Refreshed with a non-blocking background fetch at most once per TTL. The value
# reads 0 until a fetch lands, or when the relay was unreachable at fetch time,
# retrying at the next expiry. Offer visibility keys off _free_send_offer, which
# treats a never-fetched cache as unknown (show) rather than zero (hide), so the
# offer is not missing on the first document opened after startup.
_FREE_SEND_QUOTA_TTL = 300.0
_free_send_quota_cache: dict = {"value": 0, "fetched_at": None, "pending": False}


def _scan_added_label(result: dict, unit_map: dict) -> str:
    """What the scan bar says for one added code: the SKU and the quantity this scan placed in
    its unit, and when the scan was held to what is left, that it took all that is left."""
    qty, unit = result.get("quantity"), result.get("unit") or ""
    shown = format_qty(qty, unit, unit_map)
    key = "documents.scan_added_line_capped" if result.get("capped") else "documents.scan_added_line"
    return t(key, sku=result.get("sku") or "", qty=shown, unit=display_unit(unit)).strip()


def _free_send_quota(token: str) -> int:
    # fetched_at None means never fetched. It must not be a numeric sentinel:
    # time.monotonic() counts from boot, so 0.0 would read as "fetched at boot"
    # and suppress the first refresh for the TTL on a freshly started machine.
    fetched_at = _free_send_quota_cache["fetched_at"]
    expired = fetched_at is None or time.monotonic() - fetched_at > _FREE_SEND_QUOTA_TTL
    if expired and not _free_send_quota_cache["pending"]:
        _free_send_quota_cache["pending"] = True

        async def _refresh():
            value = 0
            try:
                methods = await api.account_methods(token)
                value = int(methods.get("free_email_quota") or 0)
            except Exception:
                value = 0
            _free_send_quota_cache.update(
                {"value": value, "fetched_at": time.monotonic()})

        def _done(_task) -> None:
            _free_send_quota_cache["pending"] = False

        spawn_background(_refresh()).add_done_callback(_done)
    return int(_free_send_quota_cache["value"])


def _free_send_offer(token: str) -> bool:
    """Whether to show the signed-out free-send offer on an unbound instance.

    Shows when the relay advertises a free email quota. That quota is a
    non-blocking cache (_free_send_quota); the first document opened after
    startup has not fetched it yet, and hiding the offer on that unknown is the
    "reload to appear" symptom. A never-fetched cache is unknown, not zero: show
    the offer - it only opens a signup gate, so validating on the click rather
    than hiding to prevent it is correct (GDR 2e) - and let the landed fetch
    settle it. A fetch that returns a real zero then hides the offer."""
    if _free_send_quota(token) > 0:  # triggers the background refresh
        return True
    # value 0 with no fetch yet is "unknown", not "advertised zero".
    return _free_send_quota_cache["fetched_at"] is None


def _relay_rejected(rs: dict) -> bool:
    """The relay refused this instance's credential - a terminal state, not a
    transient drop - so every relay send or share is guaranteed to fail until
    the user reconnects. Pages fall back to the signed-out email path with a
    notice pointing at Settings; "connecting" and a lazily-down tunnel keep
    the normal send path."""
    return rs.get("relay_status") == "error"


async def _company_letterhead(token: str, issue_date=None) -> dict:
    """The company's letterhead identity (name/address/phone/tax_id/email/website) for documents.

    The company's identity is edited on its self-contact (the Contact Info card + address book on Finance
    > Company Details), so name/phone/tax_id/email/website and the billing address are read from there - falling
    back to company settings for legacy/unmigrated data."""
    company = await api.get_company(token)
    self_id = (company.get("settings") or {}).get("self_contact_id")
    contact: dict = {}
    if self_id:
        try:
            contact = await api.get_contact(token, self_id) or {}
        except Exception:
            contact = {}
    if not contact:  # legacy/unmigrated: locate the is_self contact
        try:
            for c in (await api.list_contacts(token, {"limit": 999})).get("items", []):
                if c.get("is_self"):
                    contact = c
                    break
        except Exception:
            pass
    prepared = prepare_document_output({"issue_date": issue_date}, company=company, self_contact=contact)
    return letterhead_fields(prepared)


async def _merge_company_letterhead(token: str, state: dict) -> dict:
    """Fill only missing seller fields from the live company identity.

    Presence, not truthiness, is the invariant: an explicitly stored blank is a
    document snapshot and must never be resurrected from today's company data.
    Output routes are fail-soft on live identity lookup because the stored
    document remains printable without it.
    """
    try:
        for key, value in (await _company_letterhead(token, state.get("issue_date"))).items():
            if key not in state and value:
                state[key] = value
    except Exception:
        pass
    return state


def _measure_pcs_field(val, *, locked: bool, show: bool, avail=None):
    """Inline PCS input for an invoice description cell ('pcs' suffix after the number).
    Hovering the unit shows the parcel's available pieces (max)."""
    _title = f"max: {float(avail):g} pcs" if avail is not None else ""
    return Span(
        Input(type="number", value=("" if val is None else str(val)), step="any",
              data_name="pieces", disabled=bool(locked), onblur="celerpAutoSave()",
              cls="cell-input cell-input--measure"),
        Span("pcs", cls="unit-label", title=_title),
        cls="measure-pcs", style=("" if show else "display:none"),
    )


def _measure_weight_field(val, unit, *, locked: bool, show: bool, avail=None):
    """Inline WEIGHT input + unit suffix for an invoice description cell.
    Hovering the unit shows the parcel's available weight (max)."""
    _title = f"max: {float(avail):g} {unit}".rstrip() if avail is not None else ""
    return Span(
        Input(type="number", value=("" if val is None else str(val)), step="any",
              data_name="weight", disabled=bool(locked), onblur="celerpAutoSave()",
              cls="cell-input cell-input--measure"),
        Span(display_unit(unit), cls="unit-label js-weight-unit", title=_title),
        cls="measure-weight", style=("" if show else "display:none"),
    )


def _ident_mode_from(company: dict) -> str:
    """The company's line_item_identifier setting; 'sku' unless validly configured."""
    from celerp.services.line_measures import LINE_IDENTIFIER_MODES
    mode = company.get("line_item_identifier") or (company.get("settings") or {}).get("line_item_identifier")
    return mode if mode in LINE_IDENTIFIER_MODES else "sku"


async def _line_identifier_mode(token: str) -> str:
    """Fetch-and-resolve variant of _ident_mode_from for handlers without a company in hand."""
    try:
        return _ident_mode_from(await api.get_company(token))
    except Exception:
        return "sku"


def _enrich_line_meta(line_items: list[dict], item_meta: dict | None,
                      company_settings: dict, ident_mode: str = "sku"):
    """Build the three per-line enrichment maps (measures, item status, status-doc) from the
    item_meta the page response already carries, and backfill identifiers in place when needed.

    item_meta is {entity_id: flattened item dict} for exactly the page's catalog ids, enriched
    server-side in the page call. When it is absent (an older server that omits the field) every
    map stays empty and the lines render from their own stored values ("--" / 0). The unit map is
    built from the company settings already in hand, so no extra round-trip is made."""
    item_meta_map: dict[str, dict] = {}
    item_status_map: dict[str, str] = {}
    item_status_doc_map: dict[str, tuple[str, str]] = {}
    if not item_meta:
        return item_meta_map, item_status_map, item_status_doc_map
    unit_map = build_unit_map((company_settings or {}).get("units") or DEFAULT_UNITS)
    for eid, item in item_meta.items():
        if not item:
            continue
        item_meta_map[eid] = item_measure_meta(item, unit_map)
        if item.get("status"):
            item_status_map[eid] = item["status"]
            if _sdoc := _status_doc(item):
                item_status_doc_map[eid] = _sdoc
    if ident_mode != "sku":
        # Lines saved before barcodes were stamped: fill from the catalog item.
        for _li in line_items:
            _it = item_meta.get(_li.get("item_id") or _li.get("entity_id") or "")
            if _it:
                identifier_backfill(_li, _it)
    return item_meta_map, item_status_map, item_status_doc_map


def _receive_kind_label(li: dict) -> str:
    """A purchase line's kind (stock, expense or asset) in the user's language."""
    return t(f"doc.{line_receive_kind(li)}")


def _receive_kind_select(li: dict | None) -> FT:
    """The Type select of a draft purchase row, showing the line's stored kind. A saved row is
    marked as having its kind, so picking an item later does not change it; a new row (None)
    takes its kind from the first item picked."""
    kind = line_receive_kind(li) if li is not None else "stock"
    return Select(
        *[Option(t(f"doc.{k}"), value=k, selected=(k == kind)) for k in RECEIVE_KINDS],
        data_name="receive_as",
        cls="cell-input cell-input--select cell-input--xs",
        onchange="this.dataset.kindSet='1';celerpAutoSave()",
        **({"data-kind-set": "1"} if li is not None else {}),
    )


# Line links the page never edits: the credited invoice line, and the asset a line sells or
# credits. Every save sends them back as stored, so editing a draft keeps its links. A carried
# value travels as JSON, so a number or a flag comes back as one.
_CARRIED_LINE_KEYS = ("source_line_id", "asset_id", "asset_returned")
# An invoice line's keys a credit note created from it leaves behind: its own id and total, and
# where it came from and its fund, which the note takes from the invoice line it credits.
_NOT_CREDITED_LINE_KEYS = ("id", "line_total", "line_id", "origin", "fund_choice", "fund_id")


def _carried_inputs(li: dict) -> list:
    return [Input(type="hidden", value=_json.dumps(li[k]), data_carry=k)
            for k in _CARRIED_LINE_KEYS if li.get(k) not in (None, "", False)]


def _writeoff_carry_input(line_id: str, field: str, value, oob: bool = False) -> FT:
    """A draft write-off line's entry (qty_out, account, comment) carried in its row, so a save of
    the row editor sends it back as stored. Its cell's save refreshes it out of band."""
    return Input(type="hidden", value=_json.dumps(value), data_carry=field, id=f"wo-carry-{line_id}-{field}",
                 **({"hx_swap_oob": "true"} if oob else {}))


def _status_doc(item: dict) -> tuple[str, str] | None:
    """The document behind an item's status as (id, number), or None when either is missing."""
    doc_id, doc_number = str(item.get("status_doc_id") or ""), str(item.get("status_doc_number") or "")
    return (doc_id, doc_number) if doc_id and doc_number else None


def _line_status_doc(li: dict, eid: str, item_status_doc_map: dict | None, status: str = "",
                     memo: tuple[str, str] | None = None) -> tuple[str, str] | None:
    """The document a line's status badge names: for a line invoiced from a memo, the memo its
    goods are out on (the invoice holding them is the page itself); on a memo page (``memo``),
    a lot still out names that memo even once a draw has restamped it onto its invoice (the
    Shipped column names the invoice); otherwise the item's own."""
    drawn = li.get("drawn_from") or {}
    if drawn.get("memo_id"):
        return drawn["memo_id"], drawn.get("memo_number") or drawn["memo_id"]
    if memo and status == "memo_out":
        return memo
    return (item_status_doc_map or {}).get(eid)


def _picker_item(item: dict, unit_price, unit_map: dict) -> dict:
    """Inventory item -> line-item picker payload, shared by both catalog
    autocomplete endpoints (lookup-by-SKU and typeahead search)."""
    meta = item_measure_meta(item, unit_map)
    return {
        "sku": item.get("sku") or "",
        "description": item.get("name") or item.get("description") or "",
        "unit_price": unit_price,
        "sell_by": meta["sell_by"] or None,
        "sell_by_label": display_unit(meta["sell_by"]) if meta["sell_by"] else None,
        "quantity": meta["quantity"] or 0,
        "hs_code": item.get("hs_code") or None,
        "country_of_origin": item.get("country_of_origin") or None,
        "entity_id": item.get("entity_id") or item.get("id") or None,
        "allow_splitting": meta["allow_splitting"],
        "batch_no": item.get("batch_no") or None,
        "location_name": item.get("location_name") or None,
        "category": item.get("category") or None,
        "cost_price": item.get("cost_price") or None,
        "wholesale_price": item.get("wholesale_price") or None,
        "barcode": item.get("barcode") or None,
        "receive_as": default_receive_as(item.get("inventory_type"), meta["sell_by"]),
        "weight": meta["weight"],
        "weight_unit": meta["weight_unit"],
        "weight_unit_label": display_unit(meta["weight_unit"]) if meta["weight_unit"] else None,
        "pieces": meta["pieces"],
        "qty_is_weight": meta["qty_is_weight"],
        "qty_is_pieces": meta["qty_is_pieces"],
        "status": item.get("status") or None,
        "status_doc_id": item.get("status_doc_id") or None,
        "status_doc_number": item.get("status_doc_number") or None,
    }


def _consolidate_sales_lots(items: list[dict], company_settings: dict) -> list[dict]:
    """The canonical sales-lot selection primitive, for the forward-sale picker."""
    from celerp.services.pick import consolidate_sales_lots
    return consolidate_sales_lots(items, company_settings)


class _PickerRefusal(Exception):
    """A code the document picker must not resolve to a lot, with the sentence to show."""

    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.message = message
        self.status = status


async def _held_by_another_record(token: str, items: list[dict], code: str) -> str:
    """The refusal for ``code`` whose lots ``items`` are reserved for, or out on a memo to,
    another record, naming that record by its number when they are all held by one whose
    number can be found (on the lot, or by looking the record up); otherwise the plain
    wording."""
    holders = {str(i.get("status_doc_id") or "") for i in items}
    holder = holders.pop() if len(holders) == 1 else ""
    number = next((str(i["status_doc_number"]) for i in items if i.get("status_doc_number")), "") if holder else ""
    if holder and not number:
        try:
            held_by = await api.get_doc(token, holder)
            number = str(held_by.get("doc_number") or held_by.get("ref_id") or "")
        except APIError:
            number = ""
    on_memo = all(str(i.get("status") or "").lower() == "memo_out" for i in items)
    if number:
        return t("documents.lot_on_memo_by" if on_memo else "documents.lot_reserved_by", code=code, doc=number)
    return t("documents.lot_on_memo_elsewhere" if on_memo else "documents.lot_reserved_elsewhere", code=code)


async def _hold_refusal(token: str, item: dict, code: str, *, doc_type: str, doc_id: str | None,
                        line_id: str | None, source_memo_id: str | None) -> str | None:
    """Why this line may not take ``item`` by its exact code, or None. Mirrors the line
    rules the document API enforces (celerp.services.document_lines): a draft is not
    stock; another record's hold, or a lot out on another memo, blocks the stock-claiming
    documents; a hold for another line of this record blocks every other line."""
    from celerp.services.document_lines import DOCUMENT_ITEM_UNIQUE_DOC_TYPES
    from celerp_inventory.projections import held_elsewhere

    if str(item.get("status") or "").lower() == "draft":
        return t("item.draft", sku=item.get("sku") or code)
    if not held_elsewhere(item, doc_id, line_id, source_memo_id):
        return None
    if doc_id and item.get("status_doc_id") == doc_id:
        return t("documents.lot_held_by_other_line", code=code)
    if doc_type in DOCUMENT_ITEM_UNIQUE_DOC_TYPES:
        return await _held_by_another_record(token, [item], code)
    return None


async def _physical_lots(token: str, code: str, *, credit_note: bool) -> list[dict]:
    """Every distinct live lot whose barcode or RFID/EPC is exactly ``code``.

    Barcode and RFID/EPC are one physical namespace, gathered together before any product
    identifier (GTIN, SKU, name), so leaving the SKU field and picking from the autocomplete
    list resolve a code to the same lot. A credit note looks among sold lots first. The API
    normalizes the rfid_epc filter (trim + upper). A failed lookup raises: it is never
    reported as no match.
    """
    from celerp_inventory.routes import PHYSICAL_CODE_RESOLVE_EXCLUDED_STATUSES

    async def exact(field: str) -> list[dict]:
        params = {field: code, "limit": 20}
        found = (await api.list_items(token, {**params, "status": "sold"}))["items"] if credit_note else []
        return found or (await api.list_items(token, params))["items"]

    lots: dict = {}
    for item in (await exact("barcode")) + (await exact("rfid_epc")):
        if str(item.get("status") or "").lower() not in PHYSICAL_CODE_RESOLVE_EXCLUDED_STATUSES:
            lots.setdefault(item.get("entity_id") or item.get("id"), item)
    return list(lots.values())


async def _exact_physical_lot(token: str, code: str, *, doc_type: str, doc_id: str | None,
                              line_id: str | None, source_memo_id: str | None) -> dict | None:
    """The one lot ``code`` names physically, None when no lot carries it as a barcode
    or RFID tag. Raises ``_PickerRefusal`` when it names several lots, or one this line
    may not take: an exact code never falls back to another lot."""
    lots = await _physical_lots(token, code, credit_note=doc_type == "credit_note")
    if len(lots) > 1:
        raise _PickerRefusal(t("documents.code_names_several_lots", code=code))
    if not lots:
        return None
    if doc_type != "credit_note":
        reason = await _hold_refusal(token, lots[0], code, doc_type=doc_type, doc_id=doc_id, line_id=line_id,
                                     source_memo_id=source_memo_id)
        if reason:
            raise _PickerRefusal(reason)
    return lots[0]


def _drawable_lots(items: list[dict], doc_id: str | None, line_id: str | None,
                   source_memo_id: str | None) -> list[dict]:
    """The lots a line may newly draw: drafts dropped, then splittable lots held for another
    record or another line, or out on another memo."""
    from celerp_inventory.projections import held_elsewhere

    return [i for i in items if str(i.get("status") or "").lower() != "draft"
            and not (splitting_allowed(i) and held_elsewhere(i, doc_id, line_id, source_memo_id))]


async def _sales_options(token: str, items: list[dict], company_settings: dict, code: str, *,
                         doc_id: str | None, line_id: str | None, source_memo_id: str | None) -> list[dict]:
    """Forward-sale picker options for matched lots: the drawable lots, consolidated, so a
    SKU's option only ever stands for (and counts) stock this line may draw. Raises
    ``_PickerRefusal`` when every matched lot is held elsewhere, rather than letting the
    caller fall through to a different item."""
    stock = [i for i in items if str(i.get("status") or "").lower() != "draft"]
    drawable = _drawable_lots(stock, doc_id, line_id, source_memo_id)
    if stock and not drawable:
        raise _PickerRefusal(await _held_by_another_record(token, stock, code))
    return _consolidate_sales_lots(drawable, company_settings)


async def _starting_options(token: str, company_settings: dict, *, doc_id: str | None,
                            line_id: str | None, source_memo_id: str | None) -> list[dict]:
    """The line-item picker's list before anything is typed, on every document type: the first
    _PICKER_START_LIMIT options in the inventory list's default order (most recently updated
    first) that this line may draw. Lots held elsewhere are skipped and the reading goes on, so
    the newest items being held by another record (a quotation's reservation, a memo) never
    leaves the list empty while other stock is free. At most _PICKER_START_PAGES pages are read."""
    drawable: list[dict] = []
    options: list[dict] = []
    more = False
    for page in range(_PICKER_START_PAGES):
        result = await api.list_items(token, {
            "limit": _PICKER_START_LIMIT,
            "offset": page * _PICKER_START_LIMIT,
        })
        found = result["items"]
        drawable += _drawable_lots(found, doc_id, line_id, source_memo_id)
        options = _consolidate_sales_lots(drawable, company_settings)
        more = (
            len(found) == _PICKER_START_LIMIT
            and (result.get("total") is None
                 or result["total"] > (page + 1) * _PICKER_START_LIMIT)
        )
        if len(options) >= _PICKER_START_LIMIT or not more:
            break
    return options[:_PICKER_START_LIMIT], more


def _enrich_doc_files(doc: dict) -> list[dict]:
    """Tag each file in a doc with its linked_ref and linked_url."""
    doc_id = doc.get("entity_id") or doc.get("id") or ""
    ref = doc.get("ref_id") or doc.get("doc_number") or ""
    resource = "lists" if doc.get("entity_type") == "list" else "docs"
    url = f"/{resource}/{doc_id}" if doc_id else ""
    return [{**f, "linked_ref": ref, "linked_url": url} for f in doc.get("files", [])]


def _noun(label: str) -> str:
    """A type's name inside a sentence: lower case, except in German, which capitalises its nouns."""
    return label if current_lang() == "de" else label.lower()


def _doc_files_section(entity_type: str, entity_id: str, files: list[dict], *, doc: dict | None = None, **kwargs):
    """The document's Files section; an empty one says which kind of document it is
    ("No files attached to this invoice.")."""
    kind = ((doc or {}).get("list_type") if (doc or {}).get("doc_type") == "list" else (doc or {}).get("doc_type"))
    if kind:
        kwargs.setdefault("empty_text", t("doc.no_files_attached", type=_noun(doc_type_label(kind))))
    return _shared_doc_files_section(entity_type, entity_id, files, **kwargs)
from ui.components.files import _safe_id
from ui.config import get_token as _token, get_role as _get_role
from ui.i18n import category_label, current_lang, doc_type_label, get_lang, refusal_text, sentence, t
from ui.routes.csv_import import cell_number
from ui.routes.docs_import import _GOODS_STATUSES
from ui.routes.reports import _company_today, _date_presets, _get_company, _parse_dates, _resolve_preset

logger = logging.getLogger(__name__)

# How many items the line-item picker offers before anything is typed, and how many pages of
# that size it reads at most to find them past lots held for other records.
_PICKER_START_LIMIT = 20
_PICKER_START_PAGES = 5

# ---------------------------------------------------------------------------
# Lists constants
# ---------------------------------------------------------------------------
from celerp.services.list_behavior import (
    behavior as _list_behavior, status_key as _list_status_key, list_fact, SUPPLIER_DOC_TYPES, STOCK_LIST_TYPES,
    stock_list_places,
    LIST_TYPES as _REG_LIST_TYPES, LIST_STATUSES as _LIST_STATUSES, DRAFT as _LD, FINALIZED as _LF, CLOSED as _LC,
    DEFAULT_LIST_TYPE as _QUOTATION,
)


def _list_status_label(state: dict) -> str:
    """A list's type-aware status (Sent, In transit, Counting, ...) in the user's language."""
    return display_enum(_list_status_key(state), "doc_status")


def _doc_status_label(doc_type: str, status: str) -> str:
    """A document's status in the user's language, as its badge reads."""
    return display_enum(doc_status_shown(doc_type, status), "doc_status")
# Selectable list types come straight from the behaviour registry (one source — adding a type
# there surfaces it here automatically).
_LIST_TYPES = list(_REG_LIST_TYPES)


# The menu entry of each list type: its label heads the type's page, and its key is the entry
# its pages highlight. Quotations, and any page showing no single known type, use the rest.
_LIST_NAV: dict[str, tuple[str, str]] = {
    "transfer": ("nav.transfers", "transfers"),
    "audit": ("nav.audits", "audits"),
    "writeoff": ("nav.write_offs", "write-offs"),
    "shipping_doc": ("nav.shipping_documents", "shipping-docs"),
}


# What each list type's empty page says; a page of every type says what lists are for.
_LIST_EMPTY_KEYS = {"transfer": "label.no_transfers_yet", "audit": "label.no_stock_counts_yet",
                    "writeoff": "label.no_write_offs_yet", "shipping_doc": "label.no_delivery_notes_yet"}


def _list_nav(list_type: str | None) -> tuple[str, str]:
    return _LIST_NAV.get(list_type or "", ("page.lists", "lists"))


def _lists_page_heading(list_type: str | None, lang: str | None = None) -> str:
    """The lists page heading, named as the menu entry for its type, so a filtered page never
    calls its documents quotations."""
    return t(_list_nav(list_type)[0], lang)


_LIST_DATE_FIELDS = {"date", "link_expiry", "valid_until"}

_PER_PAGE = 50

# Every URL parameter the document list understands. One dict, read once per request, feeds
# the API call, the date bar, the status cards, the sort links, the search box, pagination
# and the export link, so no link on the page can drop a filter another link set.
# The list's flag filters, each applying one API rule (celerp_docs.routes._doc_flag_rules).
_DOC_FLAG_KEYS = ("overdue_only", "awaiting_only", "paid_only", "unfulfilled_only", "not_restocked", "not_stocked")
_DOC_STATE_KEYS = ("q", "type", "status", "status_in", "contact_id", *_DOC_FLAG_KEYS, "all_issued",
                   "converted_to_type", "view", "ids", "sort", "dir", "per_page", "preset", "from", "to",
                   "currency", "accounting_sync", "fund_choice")
_DOC_BOOL_KEYS = frozenset({*_DOC_FLAG_KEYS, "all_issued"})
# The keys a status card replaces when clicked; card links carry everything else.
_DOC_STATUS_KEYS = ("status", "status_in", *_DOC_FLAG_KEYS, "all_issued", "converted_to_type", "view", "ids")
_DATE_KEYS = ("preset", "from", "to")
# Document types whose card row opens with All issued instead of All: with no status filter the
# page shows exactly that card's set, so the card is highlighted and its count matches the rows.
_ALL_ISSUED_DEFAULT_TYPES = frozenset({"invoice"})


def _page_number(request: Request) -> int:
    """The 1-based page from the URL; anything that is not a positive integer is page 1."""
    try:
        return max(1, int(request.query_params.get("page", 1)))
    except (ValueError, TypeError):
        return 1


# The document summary takes every filter of the list and none of its paging or order: its
# figures (the chips) total the rows the list shows, and its ``cards`` count the set the
# status cards split, which the API selects by leaving the status filters out. The list
# summary cards are split by status, so only the narrowing filters travel to theirs.
_DOC_PAGE_KEYS = ("limit", "offset", "sort", "dir")
_LIST_SUMMARY_KEYS = ("list_type", "q", "contact_id", "currency", "date_from", "date_to")


def _summary_params(params: dict, keys: tuple[str, ...]) -> dict:
    return {k: params[k] for k in keys if k in params}


def _doc_list_state(request: Request) -> dict[str, str]:
    qp = request.query_params
    state: dict[str, str] = {}
    for key in _DOC_STATE_KEYS:
        value = qp.get(key, "")
        if key == "type" and not value:
            value = qp.get("doc_type", "")
        if key in _DOC_BOOL_KEYS:
            value = "1" if value in ("1", "true") else ""
        if value:
            state[key] = value
    return state


def _state_query(state: dict[str, str], *, without: tuple[str, ...] = ()) -> str:
    return urlencode({k: v for k, v in state.items() if k not in without})


# What narrows a page beyond its type, its status card and its dates.
_NARROWING_KEYS = ("q", "contact_id", "currency", "accounting_sync", "ids")


def _narrowed_url(base: str, state: dict[str, str]) -> str:
    """The page without its search and filters, when it has any: an empty list then offers the
    way back to the rest instead of reading as a page with nothing in it."""
    if not any(state.get(k) for k in _NARROWING_KEYS):
        return ""
    return f"/{base}?" + _state_query(state, without=_NARROWING_KEYS)


def _list_period(base: str, state: dict[str, str], date_from: str, date_to: str) -> tuple[str, str, str]:
    """The (from, to, All time url) window a /docs or /lists state shows, for its empty state;
    the All time link keeps the rest of the state (type, status, search, sort)."""
    return date_from, date_to, f"/{base}?" + urlencode({**{k: v for k, v in state.items()
                                                          if k not in _DATE_KEYS and k != "page"},
                                                       "preset": "all"})


def _doc_api_params(state: dict[str, str], date_from: str, date_to: str, *, limit: int | None, offset: int = 0) -> dict:
    """The list_docs query for a page state. limit=None asks the API for every matching row."""
    is_drafts_view = state.get("view") == "drafts" or state.get("status") == "draft"
    has_status_filter = any(state.get(k) for k in _DOC_STATUS_KEYS)
    params: dict = {}
    if limit is not None:
        params["limit"], params["offset"] = limit, offset
    for src, dst in (("q", "q"), ("contact_id", "contact_id"), ("currency", "currency"),
                     ("ids", "ids"), ("type", "doc_type")):
        if state.get(src):
            params[dst] = state[src]
    if is_drafts_view:
        params["status"] = "draft"
    elif state.get("status_in"):
        params["status_in"] = state["status_in"]
    elif state.get("all_issued"):
        params["all_issued"] = "1"
    elif state.get("status"):
        if (state.get("type"), state["status"]) != ("purchase_order", "all"):
            params["status"] = state["status"]
    elif state.get("fund_choice"):
        pass  # the documents waiting for a fund choice are drafts and open documents alike
    elif not has_status_filter and state.get("type") in _ALL_ISSUED_DEFAULT_TYPES:
        params["all_issued"] = "1"
    else:
        params["exclude_status"] = "draft"
    for key in _DOC_FLAG_KEYS:
        if state.get(key):
            params[key] = "1"
    if state.get("converted_to_type"):
        params["converted_to_type"] = state["converted_to_type"]
    if state.get("accounting_sync") in ("included", "excluded"):
        params["accounting_sync"] = state["accounting_sync"]
    if state.get("fund_choice") == "needed":
        params["fund_choice"] = "needed"
    if date_from:
        params["date_from"] = date_from
    if date_to:
        params["date_to"] = date_to
    # The sort travels with the filters so the export and every page are the list the user
    # sees; drafts are open work, so their default order is last-updated rather than date.
    sort = state.get("sort", "")
    if is_drafts_view and sort in ("", "date"):
        sort = "updated"
    if sort:
        params["sort"] = sort
    if state.get("dir"):
        params["dir"] = state["dir"]
    return params


async def _doc_list_dates(request: Request, state: dict[str, str], company: dict) -> tuple[str, str, str]:
    """(date_from, date_to, preset) for the list: an explicit id batch is never windowed, an
    explicit selection wins, the documents waiting for a fund choice are not windowed by
    default (a draft of any age waits), else the company default preset."""
    if state.get("ids"):
        return "", "", "all"
    if any(state.get(k) for k in _DATE_KEYS):
        return _parse_dates(request, company)
    if state.get("fund_choice"):
        return "", "", "all"
    default_preset = company.get("docs_default_preset") or "last_12m"
    if default_preset == "all":
        return "", "", "all"
    date_from, date_to = _resolve_preset(default_preset, company)
    return date_from, date_to, default_preset


_LIST_STATE_KEYS = ("q", "type", "contact_id", "currency", "status", "converted_to_type", "all_issued", "view", "per_page", "preset", "from", "to")
_LIST_STATUS_KEYS = ("status", "converted_to_type", "all_issued", "view")


def _list_page_state(request: Request) -> dict[str, str]:
    qp = request.query_params
    state: dict[str, str] = {}
    for key in _LIST_STATE_KEYS:
        value = qp.get(key, "")
        if key == "all_issued":
            value = "1" if value in ("1", "true") else ""
        if value:
            state[key] = value
    if not _made_out_to_customer(state.get("type", "")):
        # The page has no Customer or Currency filter, so a choice left from another type must not narrow it.
        state.pop("contact_id", None)
        state.pop("currency", None)
    return state


def _list_api_params(state: dict[str, str], date_from: str, date_to: str, *, limit: int | None, offset: int = 0) -> dict:
    """The list_lists query for a page state. limit=None asks the API for every matching row.
    With no status filter the page shows the issued lists (the All issued card); "all" is the
    show-everything view and drafts have their own view."""
    status = state.get("status", "")
    is_drafts_view = state.get("view") == "drafts" or status == "draft"
    params: dict = {}
    if limit is not None:
        params["limit"], params["offset"] = limit, offset
    if state.get("q"):
        params["q"] = state["q"]
    if state.get("type"):
        params["list_type"] = state["type"]
    if state.get("contact_id"):
        params["contact_id"] = state["contact_id"]
    if state.get("currency"):
        params["currency"] = state["currency"]
    if is_drafts_view:
        params["status"] = "draft"
    elif state.get("all_issued") or (not status and not state.get("converted_to_type")):
        params["all_issued"] = "1"
    elif status and status != "all":
        params["status"] = status
    if state.get("converted_to_type"):
        params["converted_to_type"] = state["converted_to_type"]
    if date_from:
        params["date_from"] = date_from
    if date_to:
        params["date_to"] = date_to
    return params


async def _list_page_dates(request: Request, state: dict[str, str], company: dict) -> tuple[str, str, str]:
    """(date_from, date_to, preset) for the lists page. The drafts view is never date-windowed by
    default: a draft is open work, and many list types carry no issue date yet, so a default
    window would silently hide them."""
    if any(state.get(k) for k in _DATE_KEYS):
        return _parse_dates(request, company)
    if state.get("view") == "drafts" or state.get("status") == "draft":
        return "", "", "all"
    default_preset = company.get("docs_default_preset") or "last_12m"
    if default_preset == "all":
        return "", "", "all"
    date_from, date_to = _resolve_preset(default_preset, company)
    return date_from, date_to, default_preset


async def _doc_results(token: str, state: dict[str, str], date_from: str, date_to: str,
                       page: int, per_page: int) -> tuple[list[dict], int, dict, dict]:
    """(docs on the page, filtered total, status card summary, chip summary) for a document
    list state."""
    import asyncio as _asyncio
    params = _doc_api_params(state, date_from, date_to, limit=per_page, offset=(page - 1) * per_page)
    docs_resp, chips = await _asyncio.gather(
        api.list_docs(token, params),
        api.get_doc_summary(token, {k: v for k, v in params.items() if k not in _DOC_PAGE_KEYS}),
    )
    docs = docs_resp.get("items", []) if isinstance(docs_resp, dict) else docs_resp
    total = docs_resp.get("total", len(docs)) if isinstance(docs_resp, dict) else len(docs)
    chips = chips if isinstance(chips, dict) else {}
    return docs, total, chips.get("cards") or {}, chips


_ACCOUNTING_SYNC_CHOICES = (
    ("", "documents.accounting_sync_all"),
    ("included", "documents.accounting_sync_included"),
    ("excluded", "documents.accounting_sync_excluded"),
)


def _accounting_sync_warning(state: dict[str, str], lang: str | None = None) -> FT:
    """A sync filter Celerp does not know filters nothing, and says so."""
    if state.get("accounting_sync", "") in dict(_ACCOUNTING_SYNC_CHOICES):
        return ""
    return P(t("documents.accounting_sync_unknown", lang), cls="flash flash--warning")


def _doc_cards(state: dict[str, str], summary: dict, currency: str | None, lang: str,
               *, oob: bool = False) -> FT:
    """The status widgets for a document list state, counted from the card summary. They sit
    above the filters panel, outside the area the live search replaces, so a search response
    sends them again out of band."""
    doc_type = state.get("type", "")
    # The status cards keep the dates and sort; the sort links and pages keep everything. An id
    # batch is never windowed (_doc_list_dates) and its cards count every date, so their links,
    # which leave the batch, say so.
    cards_state = {k: v for k, v in state.items() if k not in _DOC_STATUS_KEYS and k != "type"}
    if state.get("ids") and not any(state.get(k) for k in _DATE_KEYS):
        cards_state["preset"] = "all"
    cards_base_url = "/docs?" + urlencode({"type": doc_type, **cards_state})
    return Div(
        _doc_status_cards(summary, doc_type, state, currency=currency, lang=lang, base_url=cards_base_url),
        id="doc-cards", **({"hx_swap_oob": "true"} if oob else {}),
    )


def _docs_content(state: dict[str, str], docs: list[dict], total_count: int,
                  page: int, per_page: int, currency: str | None, lang: str,
                  date_from: str = "", date_to: str = "", totals: FT | str = "", today: str = "") -> FT:
    """Table and footer for a document list state: the page embeds it and the live search
    replaces it (with the cards out of band), so all of them always describe the same result
    set. The footer (GEN-069) holds ``totals``, the figures of every match, over the pager."""
    doc_type = state.get("type", "")
    return Div(
        _accounting_sync_warning(state, lang),
        _doc_table(
            docs,
            sort=state.get("sort", "date"),
            sort_dir=state.get("dir", "desc"),
            base_params={**state, "page": str(page)},
            doc_type=doc_type,
            lang=lang,
            currency=currency,
            is_drafts_view=state.get("view") == "drafts" or state.get("status") == "draft",
            period=_list_period("docs", state, date_from, date_to),
            clear_url=_narrowed_url("docs", state),
            today=today,
        ),
        list_footer(
            totals, pagination(page, total_count, per_page, "/docs", _state_query(state, without=("per_page",))),
            selection=list_selection_line([("total", t("th.total", lang)), ("outstanding", t("th.outstanding", lang))],
                                          money=True, currency=currency, lang=lang)),
        id="doc-content", data_list_fill="1",
    )


# A select in the /docs panel keeps every other filter, as the old date and sync controls did;
# dates the user never chose (the company default) and a hidden custom range are not sent.
_DOC_FILTER_ON_CHANGE = call("celerpSubmitWithout", THIS, "[data-unchosen],.period-custom[hidden] input")
# The panel's own fields; every other state key rides along hidden (the type fixed by the menu
# entry, the status filter, contact, sort, page size).
_DOC_PANEL_KEYS = ("q", "contact_id", "currency", "accounting_sync", *_DATE_KEYS)


def _made_out_to_customer(list_type: str) -> bool:
    """Whether a /lists page holds lists with a customer and a value: quotations and delivery notes do."""
    kind = _list_behavior(list_type)
    return not list_type or kind.money or kind.customs


async def _party_options(token: str, state: dict[str, str], side: str) -> list[tuple[str, str]] | None:
    """The contacts the list's Customer or Vendor filter opens with, the chosen one included.
    None, so the page shows no such filter, for a role that may not read contacts."""
    chosen = state.get("contact_id", "")
    try:
        found = (await api.list_contacts(token, {"limit": PARTY_PRELOAD, **({"contact_type": side} if side != "all" else {})}))["items"]
        if chosen and all(c.get("id") != chosen for c in found):
            found = [await api.get_contact(token, chosen), *found]
    except APIError as e:
        if e.status == 401:
            raise
        return None
    return [(c["id"], c.get("name") or EMPTY) for c in found if c.get("id")]


def _party_side(doc_type: str) -> str:
    """Whose documents a /docs page lists: "customer", "vendor", or "all" on the page of every type."""
    if not doc_type:
        return "all"
    return "vendor" if doc_type in SUPPLIER_DOC_TYPES else "customer"


def _party_field(parties: list[tuple[str, str]] | None, side: str, chosen: str, on_change: str, lang: str) -> FT | str:
    """The Customer (Vendor, Contact) filter of a document list: type to search every contact.
    Contacts that cannot be read leave no picker, but a contact already chosen stays chosen."""
    if parties is None:
        return Input(type="hidden", name="contact_id", value=chosen) if chosen else ""
    every = t("doc.all", lang)
    label = t("th.contact", lang) if side == "all" else display_enum(side, "contact_type")
    # Unchosen, the box is empty so typing searches; chosen, it offers the way back to all.
    picker = searchable_select("contact_id", ([("", every)] if chosen else []) + parties, value=chosen, placeholder=every,
                               search_url=f"/contacts/search-options?contact_type={side}&add_new=0",
                               aria_label=label, record_type="filter", onchange=as_js(on_change))
    # The box only looks contacts up; its text must not travel with the form as a second search.
    picker.children[0].attrs["form"] = ""
    return filter_field(label, picker, field_id="filter-contact_id")


def _currency_field(used: list[str], chosen: str, on_change: str, lang: str) -> FT:
    """The Currency filter: the currencies the page's documents are in."""
    codes = sorted({*used, *([chosen] if chosen else [])})
    return select_field("currency", t("th.currency", lang), [("", t("doc.all", lang)), *((c, c) for c in codes)], chosen,
                        lang=lang, on_change=on_change)


def _doc_filters(state: dict[str, str], date_from: str, date_to: str, preset: str, lang: str,
                 parties: list[tuple[str, str]] | None = None, currencies: list[str] | None = None,
                 columns: FT | None = None) -> FT:
    """The /docs filters panel: Search, Customer (or Vendor), Period (From / To for Custom),
    Currency, and Records (accounting sync) under More filters.
    It sits outside #doc-content, so typing keeps the focus; a select reloads the page with the
    panel's values. The document type is fixed by the menu entry and carried hidden."""
    doc_type = state.get("type", "")
    period = period_fields(date_from, date_to, preset, lang=lang)
    if not any(state.get(k) for k in _DATE_KEYS):
        for field in period:
            field.children[1].attrs["data-unchosen"] = "1"
    placeholder = t("documents.search_docs_placeholder")
    search = search_bar(placeholder=placeholder, target="#doc-content",
                        url="/docs/search?" + _state_query(state, without=("q",)), value=state.get("q", ""))
    caption = t(_DOC_TYPE_SEARCH_LABELS.get(doc_type, "documents.search_all"), lang)
    # A phone shows only a short placeholder; the box's name carries the caption and what it searches.
    search.attrs["aria-label"] = f"{caption}: {placeholder.rstrip('. …')}"
    po_status_filter = []
    hidden_keys = _DOC_PANEL_KEYS
    if doc_type == "purchase_order":
        choices = [("", t("status.all_issued", lang)), ("all", t("doc.all", lang))]
        for kind in _DOC_CARDS[doc_type][0]:
            card = _DOC_CARD_KINDS[kind]
            if status := dict(card.link).get("status"):  # the All card sets none: the first choice is its list
                choices.append((status, t(card.label, lang)))
        po_status_filter.append(select_field("status", t("label.status", lang), choices,
                                            "draft" if state.get("view") == "drafts" else state.get("status", ""),
                                            lang=lang, on_change=_DOC_FILTER_ON_CHANGE))
        hidden_keys += ("status", "status_in", "all_issued", "view")
    side = _party_side(doc_type)
    return list_toolbar(filter_panel(
        "/docs",
        filter_field(caption, search, field_id="search-input", wide=True),
        _party_field(parties, side, state.get("contact_id", ""), _DOC_FILTER_ON_CHANGE, lang),
        *po_status_filter,
        *period,
        _currency_field(currencies or [], state.get("currency", ""), _DOC_FILTER_ON_CHANGE, lang)
        if doc_type not in _NO_MONEY_DOC_TYPES else "",
        more_filters(
            select_field("accounting_sync", t("filter.records", lang),
                         [(choice, t(title, lang)) for choice, title in _ACCOUNTING_SYNC_CHOICES],
                         state.get("accounting_sync", ""), lang=lang, on_change=_DOC_FILTER_ON_CHANGE),
            applied=1 if state.get("accounting_sync") else 0, lang=lang),
        hidden={k: v for k, v in state.items() if k not in hidden_keys},
        reset_href="/docs" + (f"?{urlencode({'type': doc_type})}" if doc_type else ""),
        show_apply=preset == "custom", lang=lang, panel_id="doc-filters",
    ), columns)


# Moved to the list page kit (GEN-012); the pages not yet on the panel still call it here.
_date_range_select = date_range_select


def _export_link(base: str, state: dict[str, str], can_export: bool, *, oob: bool = False) -> FT:
    """Export CSV for /docs or /lists, carrying the page state (search included), so a search
    response sends it again out of band (oob=True)."""
    if not can_export:
        return ""
    return A(t("btn.export_csv"), href=safe_url(f"/{base}/export/csv?" + _state_query(state)), cls="btn btn--secondary",
             id=f"{base}-export", **({"hx_swap_oob": "true"} if oob else {}))


async def _list_results(token: str, state: dict[str, str], date_from: str, date_to: str,
                        page: int, per_page: int) -> tuple[list[dict], int, dict]:
    """(lists on the page, filtered total, summary) for a lists page state."""
    params = _list_api_params(state, date_from, date_to, limit=per_page, offset=(page - 1) * per_page)
    result = await api.list_lists(token, params)
    lists = result.get("items", [])
    summary = await api.get_list_summary(token, _summary_params(params, _LIST_SUMMARY_KEYS))
    return lists, result.get("total", len(lists)), summary


def _list_cards(state: dict[str, str], summary: dict, *, oob: bool = False, currency: str | None = None) -> FT:
    """The status widgets for a lists page state. They sit above the filters panel, outside the
    area the live search replaces, so a search response sends them again out of band."""
    all_issued = _list_api_params(state, "", "", limit=None).get("all_issued") == "1"
    return Div(
        _list_status_cards(summary, "all_issued" if all_issued else state.get("status", ""),
                           converted_to_type=state.get("converted_to_type", ""),
                           base_url="/lists?" + _state_query(state, without=_LIST_STATUS_KEYS),
                           dates_chosen=any(state.get(k) for k in _DATE_KEYS),
                           list_type=state.get("type", ""), currency=currency),
        id="list-cards", **({"hx_swap_oob": "true"} if oob else {}),
    )


def _lists_content(state: dict[str, str], lists: list[dict], total_count: int,
                   page: int, per_page: int, lang: str, date_from: str = "", date_to: str = "",
                   show_cost: bool = False) -> FT:
    """Table and footer for a lists page state: the page embeds it and the live search replaces
    it (with the cards out of band), so both always describe the same result set. The footer
    (GEN-069) counts every match over the pager. It shows no value: the lists summary adds each
    list's total in its own currency, so no one currency could label the sum."""
    list_type = state.get("type", "")
    count = t("label.list_count", lang, label=_lists_page_heading(list_type, lang), count=total_count)
    # The rows fill a tall window under their pinned header and footer, as on /docs.
    return Div(
        Div(_list_table(lists, lang=lang, period=_list_period("lists", state, date_from, date_to),
                        list_type=list_type, clear_url=_narrowed_url("lists", state), show_cost=show_cost),
            cls="table-scroll-wrap"),
        list_footer(Span(count, cls="doc-summary-item"),
                    pagination(page, total_count, per_page, "/lists", _state_query(state, without=("per_page",))),
                    totals_id="lists-summary"),
        id="list-content", data_list_fill="1",
    )


# Changing Type starts a fresh status filter for the new type and keeps the search, the dates
# and the page size. Dates the user never chose (the company default) and a hidden custom range
# are not sent, so they do not become a chosen range.
_LIST_TYPE_ON_CHANGE = call("celerpSubmitWithout", THIS,
                            ".list-status-filter,[data-unchosen],.period-custom[hidden] input")


def _list_type_options(lang: str | None = None) -> list[tuple[str, str]]:
    return [("", t("doc.all", lang))] + [(lt, list_type_label(lt)) for lt in _LIST_TYPES]


def _list_filters(state: dict[str, str], date_from: str, date_to: str, preset: str, lang: str,
                  *, type_locked: bool = False, parties: list[tuple[str, str]] | None = None,
                  currencies: list[str] | None = None, columns: FT | None = None) -> FT:
    """The /lists filters panel: Search, Type, Period (From / To for Custom), and on the lists
    made out to a customer Customer and Currency. It sits outside
    #list-content, so typing keeps the focus; a select reloads the page with the panel's values.
    type_locked (SAL-001) keeps the type as a hidden field when a menu entry fixes it."""
    period = period_fields(date_from, date_to, preset, lang=lang)
    if not any(state.get(k) for k in _DATE_KEYS):
        for field in period:
            field.children[1].attrs["data-unchosen"] = "1"
    search = search_bar(placeholder=t("documents.search_ref_customer_short" if _made_out_to_customer(state.get("type", "")) else "documents.search_doc_ref"), target="#list-content",
                        url="/lists/search?" + _state_query(state, without=("q",)), value=state.get("q", ""))
    on_change = call("celerpSubmitWithout", THIS, "[data-unchosen],.period-custom[hidden] input")
    return list_toolbar(filter_panel(
        "/lists",
        filter_field(t("label.search" if state.get("type") in _LIST_NAV else "documents.search_lists", lang), search, field_id="search-input", wide=True),
        select_field("type", t("th.doc_type", lang), _list_type_options(lang), state.get("type", ""),
                     lang=lang, locked=type_locked, on_change=_LIST_TYPE_ON_CHANGE),
        _party_field(parties, "customer", state.get("contact_id", ""), on_change, lang),
        *period,
        _currency_field(currencies, state.get("currency", ""), on_change, lang) if currencies is not None else "",
        *[Input(type="hidden", name=k, value=state[k], cls="list-status-filter")
          for k in _LIST_STATUS_KEYS if state.get(k)],
        hidden={"per_page": state.get("per_page", "")},
        reset_href="/lists?" + urlencode({"type": state["type"]}) if state.get("type") else "/lists",
        show_apply=preset == "custom", lang=lang, panel_id="list-filters",
    ), columns)

_DOC_TYPES = ["invoice", "purchase_order", "bill", "receipt", "credit_note", "memo", "consignment_in", "list"]
# Doc types that support per-line inventory item status display (fetch + render).
# Inbound doc types (bill, consignment_in) show item status but use /receive not fulfill-lines.
_FULFILLABLE_DOC_TYPES: frozenset[str] = frozenset(FULFILLABLE_STATUSES)
# Outbound, item-priced doc types that use the invoice line-table design: a single-level
# header with PCS/WEIGHT shown inline (and editable) inside the description cell, the unit
# merged into the quantity cell, and no standalone UNIT/PCS/WEIGHT columns.
# memo = "Consignment Out", list = "Lists".
# Doc types that may carry a header-level (whole-document) discount. Sales concessions
# (invoice/quotation/memo) and supplier order-level discounts (bill/PO/consignment_in). Excludes
# credit notes (reversals) and receipts (payment records), where a header discount is incoherent.
_HEADER_DISCOUNT_DOC_TYPES: frozenset[str] = frozenset(
    {"invoice", "quotation", "memo", "bill", "purchase_order", "consignment_in"})
# Internal demand docs that carry no money: hide price / discount / tax / total columns and the
# financial totals panel. A production order is invoice-to-self demand, not a sale.
_NO_MONEY_DOC_TYPES: frozenset[str] = frozenset({"production_order"})
def _list_column_policy(doc_type: str, list_type: str, status: str | None = None) -> dict:
    """Single source of truth for type-driven columns in the list line table.

    For list docs this defers to the behaviour registry (money flag + extra columns), so a new
    list type needs no edit here. `counted` is editable only in the finalized (counting) stage.
    Read by header builders, row builders, the no-money class, and the totals/terms gates.
    """
    if doc_type == "list":
        b = _list_behavior(list_type)
        is_audit = "counted" in b.extra_columns
        # `counting` is the finalized/closed audit stage: the manifest is locked, so its rows render as
        # static text and only the Counted cell opens. A DRAFT audit is the build/seed-the-manifest
        # stage and keeps editable rows like any other list. The On-hand/Counted columns show in every
        # audit state (a draft just has no frozen on-hand or counts yet).
        counting = is_audit and status in (_LF, _LC)
        # A write-off list carries qty_out/account/comment entry columns (registry: extra_columns).
        # Its lines are entered on-page (click-to-edit) only while the list is a draft; once
        # finalized/closed the manifest is locked and the columns render as static text.
        writeoff = "qty_out" in b.extra_columns
        return {
            "no_money": not b.money,
            # customs (shipping documents): value-bearing but non-accounting. The draft shows
            # every field a printout needs (HS code, origin, customs value); disc/tax stay off.
            "customs": b.customs,
            # Write-off lines show the item on-hand too (sourced from item_meta_map like audits).
            "show_onhand": ("on_hand" in b.extra_columns) or writeoff,
            "show_counted": "counted" in b.extra_columns,
            "audit": is_audit,
            "counting": counting,
            "counted_editable": is_audit and status == _LF,
            "writeoff": writeoff,
            "writeoff_editable": writeoff and status == _LD,
            "show_qtyout": writeoff,
            "show_account": writeoff,
            "show_comment": writeoff,
        }
    return {
        "no_money": doc_type in _NO_MONEY_DOC_TYPES,
        "customs": False,
        "show_onhand": False,
        "show_counted": False,
        "audit": False,
        "counting": False,
        "counted_editable": False,
        "writeoff": False,
        "writeoff_editable": False,
        "show_qtyout": False,
        "show_account": False,
        "show_comment": False,
    }
class _LineActions(NamedTuple):
    fulfil: bool
    revert: bool
    reserve: bool


def _doc_line_actions(doc_type: str, status: str) -> _LineActions:
    """Which line actions a document's status allows, read from the maps the API enforces
    so the page never offers an action the API refuses. Inbound doc types (bill,
    consignment_in) are in none of them: they receive through POST /receive."""
    from celerp_docs.doc_constants import RESERVABLE_DOC_STATUSES, REVERTIBLE_STATUSES
    return _LineActions(
        fulfil=status in FULFILLABLE_STATUSES.get(doc_type, frozenset()),
        revert=status in REVERTIBLE_STATUSES.get(doc_type, frozenset()),
        reserve=status in RESERVABLE_DOC_STATUSES.get(doc_type, frozenset()),
    )


# Item-status badges, module level so the mapping is importable and unit-testable. The "reserved"
# row is the manual-reservation badge; without it a reserved line fell through to a bare "-".
# Value is (label i18n key, css class); the label resolves at render time via t()
# (see _item_status_badge_cell) so the raw status stays canonical everywhere else (R3).
_STATUS_BADGE: dict[str, tuple[str, str]] = {
    "available":     ("documents.status_available",    "badge--available"),
    "reserved":      ("documents.status_reserved",     "badge--reserved"),
    "memo_out":      ("inventory.status_on_memo",      "badge--memo_out"),
    "sold":          ("enum.item_status.sold",         "badge--sold"),
    "archived":      ("enum.item_status.archived",     "badge--inactive"),
    "expired":       ("enum.item_status.expired",      "badge--expired"),
    "deleted":       ("enum.item_status.deleted",      "badge--inactive"),
    "not_received":  ("documents.status_not_received", "badge--not_received"),
}


# Header fields whose save changes a figure the page works out from the document's money (the
# totals, their currency, the conversion note, Outstanding): the save redraws those figures.
DOC_MONEY_FIELDS = frozenset({"currency", "conversion_rate", "tax_rate"})


def _badge_cell(*content, cls: str) -> FT:
    """A line table cell holding badges or links. Every such cell is made here, so one rule
    (.cell-badges) wraps them inside the column, whatever its width, and each shows whole."""
    return Td(*content, cls=f"{cls} cell-badges")


def _line_select_box(li: dict, index: int | None = None) -> FT:
    """The checkbox that ticks a line for a bulk action, the same on every line table: it
    carries the line's id (how an action names it), its label (how a notice names it), its
    item and, on the finalized table, its position. Which lines an action acts on is the
    action's own answer, never the page's."""
    eid = str(li.get("entity_id") or li.get("item_id") or "")
    attrs = {"data-line-id": str(li.get("line_id") or ""),
             "data-label": line_label(li) if li else "", "data-sku": str(li.get("sku") or "")}
    if index is not None:
        attrs["data-line-index"] = str(index)
    return Input(type="checkbox", cls="li-select", value=eid, **attrs)


def _line_held(li: dict, status_doc: tuple[str, str] | None, owner_id: str,
               holds: dict | None) -> tuple[float, float] | None:
    """(held, quantity) of a line whose item ``owner_id`` reserves, for its status badge;
    ``holds`` is the owner's held quantity by line id, None when the page carries none."""
    if holds is None or not status_doc or status_doc[0] != owner_id or not li.get("line_id"):
        return None
    return float(holds.get(str(li["line_id"])) or 0), float(li.get("quantity") or 0)


def _item_status_badge_cell(status_val: str, eid: str, status_doc: tuple[str, str] | None = None,
                            held: tuple[float, float] | None = None) -> FT:
    """Status column cell for a document line: linked badge when the item's status is
    known, the empty mark otherwise. Shared by the draft and finalized line tables.

    status_doc: (doc_entity_id, doc_number) of the document that caused the status.
    The badge then reads STATUS: DOC-NUMBER with the number linked to that document,
    the same format the inventory page uses. The label and the doc number are sibling
    anchors inside the badge span (an anchor may not nest inside an anchor).

    held: (held, quantity) of a line this document reserves. When the line holds other
    than its quantity, as after a quantity edit, the badge reads "Reserved h of q" (less)
    or "Holds h, needs q" (more), never a plain "Reserved"."""
    if status_val and status_val in _STATUS_BADGE:
        label_key, badge_cls = _STATUS_BADGE[status_val]
        label = t(label_key)
        if status_val == "reserved" and held is not None and abs(held[0] - held[1]) > 1e-9:
            key = "documents.status_reserved_over" if held[0] > held[1] else "documents.status_reserved_part"
            label = t(key, held=f"{held[0]:g}", qty=f"{held[1]:g}")
        if status_doc:
            doc_id, doc_number = status_doc
            badge_el = Span(
                A(label, href=f"/inventory/{eid}", title=t("documents.view_in_catalog"), cls="badge__doc-link")
                if eid else label,
                ": ",
                A(doc_number, href=safe_url(doc_href(doc_id)),
                  title=t("documents.view_reserving_document"), cls="badge__doc-link"),
                cls=f"badge {badge_cls}",
            )
        else:
            badge_el = (
                A(Span(label, cls=f"badge {badge_cls} badge--link"), href=f"/inventory/{eid}", title=t("documents.view_in_catalog"))
                if eid else Span(label, cls=f"badge {badge_cls}")
            )
        return _badge_cell(badge_el, cls="col-item-status")
    return Td(empty_mark(), cls="col-item-status")


# The type tab of a document whose goods move without a payment (GEN-067): what each line moved,
# from the document's own lines, and a balance line under them.
_LINE_BALANCE_KINDS = {"purchase_order": "receipts", "memo": "returns", "consignment_in": "returns"}


def _line_balance_section(doc: dict) -> FT | str:
    """A memo's, consignment in's or purchase order's goods, line by line: a purchase order what
    each line ordered, received and has left to receive; a consignment in what it received,
    sent back and still holds; a memo what it sent out, got back and still has out (on memo or
    sold). Read from the lines the document page already holds, so nothing else is fetched.
    Empty when no line has moved yet."""
    doc_type = doc.get("doc_type") or ""
    lines = [li for li in doc.get("line_items") or [] if li.get("sku") or li.get("name")]
    if doc_type not in _LINE_BALANCE_KINDS or not lines:
        return ""

    def num(qty) -> Decimal:
        return to_decimal(qty)

    def sent_back(li: dict) -> Decimal | None:
        """What the line sent back, in its own unit: the API traces it in stock units. None when
        goods went back but cannot be traced to this line; an expense or asset line never sends
        any back."""
        back = li.get("quantity_sent_back")
        if back is None:
            untraced = doc.get("returned_items") and num(li.get("quantity_received")) and line_receive_kind(li) == "stock"
            return None if untraced else Decimal(0)
        came = num(li.get("quantity_brought_in"))
        return round(num(back) * num(li.get("quantity_received")) / came, 6) if came else num(back)

    def qty(v: Decimal | None, li: dict) -> FT:
        if v is None:
            return Td(empty_mark(), cls="cell--number")
        unit = li.get("unit") or li.get("sell_by") or ""
        return Td(fmt_qty(v) + (f" {display_unit(unit)}" if unit else ""), cls="cell--number")

    if doc_type == "purchase_order":
        heads = (t("th.ordered"), t("documents.status_received"), t("documents.line_label_returned"), t("th.outstanding"))
        figures = [(num(li.get("quantity")), num(li.get("quantity_received")), sent_back(li),
                    max(Decimal(0), num(li.get("quantity")) - num(li.get("quantity_received")))) for li in lines]
        moved = sum(line_qty[1] for line_qty in figures)
        balance = "doc.receipts_balance"
        empty = "doc.receipts_empty"
    elif doc_type == "consignment_in":
        heads = (t("documents.status_received"), t("documents.line_label_returned"), t("doc.still_held"))
        figures = [(num(li.get("quantity_received")), back := sent_back(li),
                    None if back is None else max(Decimal(0), num(li.get("quantity_received")) - back)) for li in lines]
        moved = sum(line_qty[0] for line_qty in figures)
        balance = "doc.returns_in_balance"
        empty = "doc.returns_in_empty"
    else:
        # A memo line's goods that are no longer out came back.
        heads = (t("th.quantity"), t("documents.line_label_returned"), t("doc.still_out"))
        figures = [(num(li.get("quantity")),
                    max(Decimal(0), num(li.get("quantity")) - num(li.get("out_quantity", li.get("quantity")))),
                    num(li.get("out_quantity", li.get("quantity")))) for li in lines]
        moved = sum(line_qty[1] for line_qty in figures) if doc.get("status") != "draft" else 0
        balance = "doc.returns_memo_balance"
        empty = "doc.returns_memo_empty"
    if moved <= 1e-9:
        return Div(empty_section(t(empty)), cls="doc-section", id="doc-line-balance")
    # A column holding a figure nobody can trace has no total, and then no balance line either.
    totals = [None if any(line_qty[i] is None for line_qty in figures) else sum(line_qty[i] for line_qty in figures)
              for i in range(len(heads))]
    return Div(
        Table(
            Thead(Tr(Th(t("th.sku")), Th(t("th.description")), *[Th(h, cls="cell--number") for h in heads])),
            Tbody(*[Tr(Td(li.get("sku") or EMPTY, cls="cell--nowrap"), Td(li.get("name") or li.get("description") or EMPTY),
                       *[qty(v, li) for v in f]) for li, f in zip(lines, figures)]),
            Tfoot(Tr(Td(t("th.total"), colspan="2"), *[Td(empty_mark() if v is None else fmt_qty(v), cls="cell--number") for v in totals])),
            cls="data-table",
        ),
        P(t(balance, **{k: fmt_qty(v) for k, v in zip(("a", "b", "c", "d"), totals)}), cls="doc-line-balance")
        if None not in totals else "",
        cls="doc-section", id="doc-line-balance",
    )


def _vendor_line_badge(li: dict, doc_status: str, receipt_unknown: bool = False) -> FT:
    """What a purchase document did for one of its stock lines, from the document's own receipts
    and returns, never the catalog item's status (other documents move the same item): Returned
    or Part returned once the line sent goods back, else Received, Received n of m, or Not
    Received. A document shared in as received carries no receipts of its own and reads
    Received; an imported bill whose source never recorded its receipt (``receipt_unknown``)
    reads Receipt unknown."""
    returned = li.get("return_status")
    if returned == "returned":
        return Span(t("documents.line_label_returned"), cls="badge badge--inactive")
    if returned == "partial_returned":
        return Span(t("documents.status_part_returned"), cls="badge badge--warning")
    qty = float(li.get("quantity") or 0)
    received = float(li.get("quantity_received") or 0)
    if (received > 1e-9 and received + 1e-9 >= qty) or (
            doc_status == "received" and "quantity_received" not in li):
        return Span(t("documents.status_received"), cls="badge badge--received")
    if received > 1e-9:
        return Span(t("documents.status_received_part", received=f"{received:g}", qty=f"{qty:g}"),
                    cls="badge badge--pending")
    if receipt_unknown:
        return Span(t("documents.status_receipt_unknown"), cls="badge badge--pending",
                    title=t("documents.status_receipt_unknown_tip"))
    return Span(t("documents.status_not_received"), cls="badge badge--not_received")


def _item_link_eye(entity_id: str, title: str | None = None) -> FT:
    """Eye glyph on a document line linking to its catalog item, in EVERY document state.
    Active (accent, opens the catalog) when the line came from the catalog; a greyed,
    inert placeholder otherwise, so the SKU column reads the same in the draft and
    finalized views. One source of truth for both row builders (the editable SKU input
    and the finalized SKU cell); the draft autocomplete JS re-points the same element
    live as the user picks an item."""
    active = bool(entity_id)
    if title is None:
        title = t("documents.view_item_details")
    return A(icon("eye"), href=f"/inventory/{entity_id}" if active else "#",
             target="_blank" if active else "",
             cls="item-link item-link--active" if active else "item-link item-link--inactive",
             data_name="item_link",
             title=title if active else t("documents.no_linked_item"),
             onclick="" if active else "event.preventDefault();")


# Plural page/breadcrumb labels per doc type. Values are i18n keys resolved at render
# time (see _doc_section_label / the list handler), never frozen English (R1).
_DOC_TYPE_PAGE_LABELS: dict[str, str] = {
    "invoice": "nav.invoices",
    "purchase_order": "nav.purchase_orders",
    "bill": "nav.vendor_bills",
    "receipt": "documents.page_receipts",
    "credit_note": "nav.credit_notes",
    "debit_note": "nav.supplier_credit_notes",
    "memo": "nav.consignment_out",
    "consignment_in": "nav.consignment_in",
    "list": "nav.lists",
    "production_order": "documents.page_stock_orders",
    "subscription_invoice": "documents.page_subscription_templates",
    "subscription_po": "documents.page_subscription_po_templates",
    # A quotation is a list (GEN-095): its page is the Quotations list, named as the lists page is.
    _QUOTATION: _list_nav(_QUOTATION)[0],
}
# A doc type whose page is not /docs?type=...: a quotation's is the Quotations list.
_DOC_TYPE_SECTION_URLS: dict[str, str] = {_QUOTATION: f"/lists?type={_QUOTATION}"}
# The search label per doc-type list, a whole sentence each (same doc types as above).
_DOC_TYPE_SEARCH_LABELS: dict[str, str] = {
    dt: "documents.search_lists" if dt in ("list", _QUOTATION) else f"documents.search_{dt}" for dt in _DOC_TYPE_PAGE_LABELS
}
# Short explanatory banner shown above certain doc-type lists where the purpose isn't
# obvious. Values are i18n keys resolved at render time (see _doc_type_intro).
_DOC_TYPE_INTRO: dict[str, str] = {
    "production_order": "documents.intro_production_order",
}


def _tax_version_notice(doc: dict, taxes: list[dict], tz: str | None = None) -> FT | None:
    """The notice on a draft whose date moved past a tax rate change: it names where the draft
    still holds a tax on the earlier rate (a line, the shipping or the document), and Use the
    rate in force rebuilds those taxes on the document's day. ``taxes`` are the company codes of
    its side."""
    if doc.get("status", "draft") != "draft":
        return None
    codes = {row["id"]: row for row in taxes if row.get("id")}
    outdated = outdated_tax_holders(doc, codes, tax_day(doc, tz))
    if not outdated:
        return None
    names = ", ".join(tax_holder_name(doc, holder, t) for holder in outdated)
    entity_id = doc.get("entity_id") or doc.get("id") or ""
    return Div(Span(icon("info"), cls="info-banner-icon"),
               Span(t("documents.tax_version_notice", lines=names), " ",
                    Button(t("documents.tax_version_use"), type="button", cls="btn btn--secondary btn--sm",
                           hx_post=f"/docs/{entity_id}/tax-versions", hx_swap="none")),
               cls="info-banner", id="tax-version-notice")


def _doc_type_intro(doc_type: str) -> FT:
    key = _DOC_TYPE_INTRO.get(doc_type)
    return Div(Span(icon("info"), cls="info-banner-icon"), Span(t(key)), cls="info-banner") if key else ""


_DOC_TYPE_NEW_LABEL_KEYS: dict[str, str] = {
    "invoice": "btn.new_invoice",
    "purchase_order": "btn.new_purchase_order",
    "bill": "btn.new_bill",
    "receipt": "btn.new_receipt",
    "credit_note": "btn.new_credit_note",
    "debit_note": "btn.new_supplier_credit_note",
    "memo": "btn.new_memo",
    "consignment_in": "btn.new_consignment_in",
    "list": "btn.new_list",
    "production_order": "btn.new_production_order",
}


def _doc_type_new_label(doc_type: str, lang: str = "en") -> str:
    """Return localised "New <DocType>" label."""
    key = _DOC_TYPE_NEW_LABEL_KEYS.get(doc_type)
    if key:
        return t(key, lang)
    return t("btn.new_document", lang)

# Singular labels for doc detail pages / breadcrumbs
# Singular labels for doc detail pages / breadcrumbs. Values are i18n keys resolved at
# render time (see _doc_singular_label), never frozen English (R1).
_DOC_TYPE_SINGULAR: dict[str, str] = {
    "invoice": "label.invoice",
    "purchase_order": "label.purchase_order",
    "bill": "label.vendor_bill",
    "receipt": "documents.doc_receipt",
    "credit_note": "doc.credit_note",
    "debit_note": "doc.debit_note",
    "memo": "nav.consignment_out",
    "consignment_in": "nav.consignment_in",
    "list": "documents.doc_list",
    "production_order": "documents.doc_stock_order",
    "subscription_invoice": "documents.doc_subscription_template",
    "subscription_po": "documents.doc_subscription_po_template",
}


# Maps doc_type → sidebar nav key. Used by both list and detail pages so the
# sidebar highlight is always correct regardless of URL structure.
_DOC_TYPE_NAV_KEY: dict[str, str] = {
    "invoice": "invoices",
    "memo": "memos",
    "purchase_order": "purchase-orders",
    "bill": "vendor-bills",
    "consignment_in": "consignment-in",
    "credit_note": "credit-notes",
    "debit_note": "supplier-credit-notes",
    "receipt": "receipts",
    "list": "lists",
    "production_order": "production-orders",
    "subscription_invoice": "subscriptions_sales",
    "subscription_po": "subscriptions_purchasing",
    # The Quotations menu entry, the one that lights for the lists page of quotations.
    _QUOTATION: _list_nav(_QUOTATION)[1],
}
# Doc types that owe nothing, so their party card shows no Outstanding: a subscription agreement is
# a template (what is owed is on the documents it issues), and a quotation never posts (what is owed
# is on the invoice it becomes).
_NO_OUTSTANDING_DOC_TYPES = frozenset({*TEMPLATE_DOC_TYPES, _QUOTATION})


def _doc_nav_key(doc_type: str) -> str:
    return _DOC_TYPE_NAV_KEY.get(doc_type, "invoices")


def _doc_section_label(doc_type: str) -> str:
    """Section label for breadcrumb (plural)."""
    return t(_DOC_TYPE_PAGE_LABELS.get(doc_type, "page.documents"))


# ---------------------------------------------------------------------------
# Inline fulfillment helpers (no celerp-fulfillment module needed)
# ---------------------------------------------------------------------------

def _render_fulfillment_badge(doc: dict):
    """Fulfillment badge - shown when doc is fulfilled."""
    if doc.get("status") == "closed":
        # A closed memo is resolved: the terminal state supersedes any lingering
        # partial-fulfillment reading (fulfillment_status stays orthogonal).
        return Span(t("doc.closed"), cls="badge badge--active")
    fs = doc.get("fulfillment_status") or ""
    if fs == "fulfilled":
        return Span(t("doc.fulfilled"), cls="badge badge--active")
    if fs == "partial":
        return Span(t("doc.partially_fulfilled"), cls="badge badge--amber")
    return None


def _line_qty_input(name: str, max_qty: float, unit_label: str, default: float | None = None,
                    step: float | None = None, disabled: bool = False, cls: str = "li-qty-input") -> FT:
    """A quantity field for part of one line, with the unit it is counted in. ``max_qty`` is
    the most the line allows and ``step`` the smallest quantity its unit allows (None when the
    unit sets none, any amount above 0); the page checks the entry against both before anything
    is sent, and the server proves it again. ESC leaves the field. A disabled field sends
    nothing until the page enables it. ``cls`` sets a field apart from the line's own."""
    return _line_number_field(
        unit_label, name=name, min=f"{step:g}" if step else "0", step=f"{step:g}" if step else "any",
        max=f"{max_qty:g}", value=f"{(max_qty if default is None else default):g}", data_max=f"{max_qty:g}",
        cls=cls, style="width:6em;", disabled=disabled)


def _line_measure_input(name: str, placeholder: str, unit_label: str, step: str, disabled: bool = False,
                        cls: str = "li-measure-input") -> FT:
    """An optional weight or pieces field for part of one line: blank unless the user knows
    the measure, and a blank field is sent as not known. ESC leaves the field."""
    return _line_number_field(unit_label, name=name, min="0", step=step, value="", placeholder=placeholder,
                              cls=cls, style="width:9em;", disabled=disabled)


def _line_number_field(unit_label: str, **attrs) -> FT:
    """A number field of a line action row, with the unit it is counted in after it."""
    return Span(
        Input(type="number", onkeydown="if(event.key==='Escape'){this.blur();event.preventDefault();}", **attrs),
        Span(display_unit(unit_label), cls="meta-value meta-value--muted unit-label") if unit_label else None,
        cls="li-qty-field",
    )


def _panel_field(label: str, field, hint=None, hint_cls: str = "") -> FT:
    """A field of a line action panel (Receive Goods, Return Goods, a credit memo's returns): its
    label over it and its helper text under it, the same in every panel."""
    return Label(Span(label, cls="form-label"), field,
                 Span(hint, cls=f"form-hint {hint_cls}".strip()) if hint else None, cls="line-action-field")


def _panel_title(title: str) -> FT:
    """The heading of a line action panel: the action it takes."""
    return H4(title, cls="line-action-panel__title")


def _with_notices(message: str, answer) -> tuple[str, bool]:
    """``message`` followed by the notices naming the lines an action left as they are and the
    shipped lines it took back into stock, and whether the toast stays until it is closed,
    which it does when it names any."""
    notice = [*(answer.get("skipped_notice") or []), *(answer.get("taken_back_notice") or [])] \
        if isinstance(answer, dict) else []
    return (f"{message} {refusal_text(notice)}", True) if notice else (message, False)


def _count_text(key: str, n: int, **params) -> str:
    """The message ``key`` in the form that reads right for ``n``: its ``_one`` or ``_many``."""
    return t(f"{key}_{'one' if n == 1 else 'many'}", n=n, **params)


def _lot_taken_text(shown: dict, when: int) -> str:
    """The sentence for a lot taken from another invoice (doc_constants.lot_taken_message)."""
    from celerp_docs.doc_constants import lot_taken_message
    key, params = lot_taken_message(shown, when, t("documents.lot_no_sku"))
    return t(key, **params)


def _preview_confirm(confirm: str, answer: dict) -> str:
    """The question a stock line action asks from its own preview ``answer``, read only from
    what the preview binds (outcome_shown), part by part: how many lines it acts on
    (``confirm``, a counted message key), the lines it leaves as they are and why, the shipped
    lines it takes back into stock, and each lot it takes from another invoice."""
    from celerp_docs.doc_constants import outcome_shown
    shown = outcome_shown(answer)
    parts = [_count_text(confirm, len(shown["acted"]))]
    by_kind: dict[str, list[dict]] = {}
    for s in shown["skipped"]:
        by_kind.setdefault(s["kind"], []).append(s)
    for kind, skipped in by_kind.items():
        parts.append(_count_text(f"documents.will_skip_{kind}", len(skipped),
                                 lines=", ".join(line_name(s["line"], s["name"]) for s in skipped)))
    if taken_back := shown["taken_back"]:
        parts.append(_count_text("documents.will_take_back", len(taken_back),
                                 lines=", ".join(line_name(s["line"], s["name"]) for s in taken_back)))
    parts += [_lot_taken_text(m, 0) for m in shown["taken_from"]]
    return " ".join(parts)


def _reopened_toast(answer) -> dict:
    """A notice that stays until closed, naming the memo an action gave goods back to and
    opened again, with a link to it; empty when no memo reopened."""
    memos = (answer.get("reopened_memos") or []) if isinstance(answer, dict) else []
    if not memos:
        return {}
    names = ", ".join(m.get("doc_number") or m.get("id") or "" for m in memos)
    message, _ = _with_notices(t("documents.memo_reopened_notice", memo=names), answer)
    return toast_header(message, "info", persist=True,
                        action={"href": doc_href(memos[0].get("id")), "label": memos[0].get("doc_number") or ""})


def _action_error(msg: str | dict | APIError, *, persist: bool = False, action: dict | list[dict] | None = None,
                  **triggers):
    """Fire a toast popup for action errors and restore any open editable cell to display mode.
    An APIError shows as its refusal, so a refusal resolved on another page links to it; an ended
    session is raised again (raise_if_signed_out) so it goes to sign-in.
    ``persist`` and ``action`` are toast_header's; ``triggers`` are further client events fired
    with it."""
    if isinstance(msg, APIError):
        api.raise_if_signed_out(msg)
        msg = msg.data if isinstance(msg.data, dict) and msg.data.get("message_key") else error_message(msg)
    return html_response(
        (),
        status_code=200,
        headers={"HX-Reswap": "none",
                 **toast_header(msg, "error", persist=persist, action=action, celerpRestoreCell=True,
                                **triggers)},
    )


async def _list_total_notice(token: str, entity_id: str, lst: dict) -> FT | None:
    """A quotation an earlier version totalled by its own rule offers Recalculate total; a
    recalculated one offers Restore previous total until it is next edited. The buttons stay
    on a completed or void quotation too, where the server keeps the total and says why."""
    if not _list_behavior(lst.get("list_type")).money:
        return None
    from celerp_docs.doc_projections import RESTORE_POINT

    cur = lst.get("currency")
    if previous := lst.get(RESTORE_POINT):
        return Div(
            Span(t("documents.list_total_recalculated", old=fmt_money(previous["totals"]["total"], cur),
                   new=fmt_money(lst.get("total"), cur))),
            Button(t("documents.btn_restore_total"), hx_post=f"/lists/{entity_id}/action/restore-total",
                   hx_swap="none", cls="btn btn--secondary btn--sm"),
            cls="flash flash--info", id="list-old-rule-notice")
    try:
        differ = await api.get_list_old_rule_total(token, entity_id)
    except APIError as e:
        if e.status == 401:
            raise
        return None
    if differ.get("stored") is None:
        return None
    return Div(
        Span(t("documents.list_old_rule_notice", stored=fmt_money(differ["stored"], cur),
               current=fmt_money(differ["current"], cur))),
        Button(t("documents.btn_recalculate_total"), hx_post=f"/lists/{entity_id}/action/recalculate-total",
               hx_swap="none", cls="btn btn--primary btn--sm"),
        cls="flash flash--warning", id="list-old-rule-notice")


_LINE_PAGE_CAP = 100


def _line_window(params) -> tuple[int, int]:
    """The (offset, limit) window of list lines a request addresses, from its query or form
    params. Limit is capped so one request never renders more than one bounded page."""
    try:
        offset = max(0, int(params.get("offset", 0)))
    except (TypeError, ValueError):
        offset = 0
    try:
        limit = int(params.get("limit", _LINE_PAGE_CAP))
    except (TypeError, ValueError):
        limit = _LINE_PAGE_CAP
    return offset, max(1, min(limit, _LINE_PAGE_CAP))


def _list_line_section_id(entity_id: str) -> str:
    """DOM id of a list's line section (rows + pager), the swap target for line paging.
    Entity ids carry colons, which break CSS selectors."""
    return "list-line-section-" + entity_id.replace(":", "-").replace("/", "-")


def _list_line_pager(entity_id: str, offset: int, limit: int, total: int, save_first: bool = False) -> FT | None:
    """Pager for a list's line table, or None when every line fits on one page. Controls
    swap the line section in place. `save_first` (a draft whose rows are editable) routes
    them through celerpPageNav, which saves unsaved row edits before leaving the page."""
    if total <= limit:
        return None
    return server_pager(
        offset, limit, total, lambda o, l: f"/lists/{entity_id}?offset={o}&limit={l}",
        page_sizes=(25, 50, 100),
        hx_target=None if save_first else "#" + _list_line_section_id(entity_id),
        nav_js="celerpPageNav" if save_first else None,
    )


def _render_undo_receipt_section(doc: dict, can_undo: bool):
    """Undo receipt where the API says the receipt undoes (``undo_receipt_refused`` is False:
    a bill or purchase order that has received goods not sold, split, returned to the supplier
    or otherwise moved on since)."""
    if not can_undo or doc.get("undo_receipt_refused") is not False:
        return ""
    entity_id = doc.get("entity_id") or doc.get("id") or ""
    return Form(
        Button(t("documents.undo_receipt"), type="submit", cls="btn btn--secondary btn--sm"),
        id="undo-receipt-form",
        hx_delete=f"/docs/{entity_id}/receive",
        hx_confirm=t("documents.undo_receipt_confirm_po" if doc.get("doc_type") == "purchase_order"
                     else "documents.undo_receipt_confirm"),
        hx_swap="none",
    )


def _return_box_id(entity_id) -> str:
    """The id of a credit note's receive-return box (an entity id holds ":", which a selector cannot)."""
    return f"receive-return-{str(entity_id).replace(':', '-')}"


def _customer_return_rows(doc: dict) -> list[dict]:
    """What a credit memo's receive box offers: each stocked line, at the memo's quantity less
    what came back of its SKU already (earlier lines first), so an ordinary return needs
    nothing typed and a second visit offers only the rest."""
    from decimal import Decimal
    back: dict[str, Decimal] = {}
    for got in doc.get("return_received_items") or []:
        back[got.get("sku") or ""] = sum_quantities((back.get(got.get("sku") or "", 0), got.get("quantity")))
    rows: list[dict] = []
    for li in doc.get("line_items") or []:
        sku = li.get("sku") or ""
        if not sku or is_non_stock_line(li.get("inventory_type"), li.get("sell_by")):
            continue
        quantity = sum_quantities((li.get("quantity"),))
        taken = min(quantity, back.get(sku, Decimal(0)))
        back[sku] = back.get(sku, Decimal(0)) - taken
        rows.append({"sku": sku, "item_id": li.get("item_id") or "", "name": li.get("name") or sku,
                     "unit": li.get("unit") or "", "quantity": plain_number(quantity - taken)})
    return rows


def _render_receive_return_section(doc: dict, rows: list[dict] | None = None, value_for: frozenset = frozenset(),
                                   notice: str | dict | None = None, confirm_extra: bool = False,
                                   operation_key: str = ""):
    """The receive box of a finalized credit memo, when celerp-inventory is installed.

    Each stocked line has its own quantity field, at what the memo credits less what came
    back already (_customer_return_rows); the user changes it to what actually came back, leaves it at
    0 for goods that did not, and adds a product the memo does not name. Receiving never
    changes the memo. ``rows`` keeps what the user entered when the server asks for more:
    a value per unit for the SKUs in ``value_for`` (goods with no sale or stock to take a cost
    from), or, with ``confirm_extra``, whether goods already received came in again.
    ``notice`` is the server's message, shown in the box, and ``operation_key`` the key of the
    form it answers, so the corrected form is the same operation. A memo with no stocked line
    still offers the row for a product it does not name. Once goods came in, the box lists
    them with Revert Return Stock, and the same form folds under Receive more goods."""
    from celerp.modules.loader import loaded_modules
    if not any(m["name"] == "celerp-inventory" for m in loaded_modules()):
        return ""
    if doc.get("doc_type") != "credit_note":
        return ""
    if doc.get("status") in ("draft", "void"):
        return ""

    entity_id = doc.get("entity_id") or doc.get("id") or ""
    cid_safe = _return_box_id(entity_id)
    received = doc.get("return_received_items") or []
    rows = _customer_return_rows(doc) if rows is None else rows

    def row_fields(i: int, row: dict) -> Div:
        # A memo line shows its product; a product the memo does not name is picked by its SKU.
        product = ([Span(row["name"] if row["name"] == row["sku"] else f"{row['name']} ({row['sku']})",
                         cls="receive-row__label"),
                    Input(type="hidden", name=f"items[{i}][sku]", value=row["sku"])] if row.get("name") else
                   [searchable_select(f"items[{i}][sku]", [], value=row.get("sku") or "",
                                      placeholder=t("documents.receive_other_product"),
                                      search_url="/docs/return-product-options",
                                      aria_label=t("documents.receive_other_product"))])
        value = ([_panel_field(t("documents.receive_unit_value"), _line_number_field(
                      "", name=f"items[{i}][unit_cost]", min="0", step="any",
                      value=row.get("unit_cost") or "", placeholder=t("documents.receive_unit_value"),
                      aria_label=t("documents.receive_unit_value"), style="width:9em;",
                      cls="form-input li-measure-input", required=True))]
                 if row.get("unit_cost") or (row.get("sku") and row["sku"] in value_for) else [])
        return Div(*product,
                   *([Input(type="hidden", name=f"items[{i}][item_id]", value=row["item_id"])] if row.get("item_id") else []),
                   _panel_field(t("label.quantity"), _line_number_field(
                       row.get("unit") or "", name=f"items[{i}][quantity]", min="0", step="any",
                       value=row.get("quantity") or "", style="width:6em;", cls="form-input li-qty-input")),
                   *value, cls="receive-row inline-form-row")

    if all(row.get("name") for row in rows):
        rows = [*rows, {}]
    lines = [row_fields(i, row) for i, row in enumerate(rows)]

    target = dict(hx_post=f"/docs/{entity_id}/receive-return", hx_target=f"#{cid_safe}", hx_swap="outerHTML")
    form = Form(
        _panel_title(t("btn.receive_returns")),
        *([Div(refusal_text(notice) if isinstance(notice, dict) else notice, cls="field-error", role="alert")]
          if notice else []),
        *lines,
        operation_key_input(operation_key),
        Div(Button(t("documents.receive_as_extra") if confirm_extra else t("btn.receive_returns"),
                   cls="btn btn--primary", title=t("documents.receive_returns_tooltip"),
                   **({"name": "extra", "value": "1"} if confirm_extra else {})),
            cls="line-action-panel__actions"),
        cls="line-action-panel",
        **target,
    )
    if not received:
        return Div(form, id=cid_safe, cls="receive-return")
    got = Ul(*[Li(f"{r.get('name') or r.get('sku')}: {plain_number(r.get('quantity'))}",
                  *([" ", Span(t("documents.received_no_sale"), cls="text-muted")] if r.get("no_sale") else []))
               for r in received], cls="receive-return__got")
    # What a release let this note take back past what was sold, and what its receipts booked
    # above or below the cost its sales relieved, kept as booked (API return_excess, value signed;
    # its value only for a role shown costs).
    def excess_line(x: dict, key: str) -> P:
        if key == "units":
            return P(t("documents.return_excess_units", units=x["units"], sku=x["sku"]), cls="text-muted")
        value = to_decimal(x["value"])
        return P(t("documents.return_excess_value" if value > 0 else "documents.return_excess_value_below",
                   value=fmt_money(abs(value)), sku=x["sku"]), cls="text-muted")
    excess = [excess_line(x, key) for x in doc.get("return_excess") or []
              for key in ("units", "value") if key in x and to_decimal(x[key]) != 0]
    undo_form = Form(
        Button(t("btn.revert_return_stock"), cls="btn btn--secondary btn--sm", title=t("documents.revert_return_tooltip")),
        hx_delete=f"/docs/{entity_id}/receive-return",
        hx_confirm=t("documents.revert_return_confirm"),
        hx_target=f"#{cid_safe}",
        hx_swap="outerHTML",
    )
    return Div(got, *excess, undo_form, Details(Summary(t("documents.receive_more")), form, open=bool(notice)), id=cid_safe,
               cls="receive-return")


def _doc_section_url(doc_type: str) -> str:
    """URL for the doc type's listing page."""
    if doc_type == "list":
        return "/lists"
    return _DOC_TYPE_SECTION_URLS.get(doc_type) or (f"/docs?type={doc_type}" if doc_type else "/docs")


def _doc_singular_label(doc_type: str) -> str:
    """Singular label for a doc type (e.g. 'Invoice', 'Purchase Order')."""
    key = _DOC_TYPE_SINGULAR.get(doc_type)
    if key:
        return t(key)
    return display_enum(doc_type, domain="doc_type") if doc_type else t("activity.document")




def _form_version(form) -> int | None:
    """The entity version a page posted with a guarded edit, or None when it sent none."""
    raw = str(form.get("expected_version") or "").strip()
    return int(raw) if raw.isdigit() else None


async def _new_line_taxes(token: str, doc_type: str | None, doc: dict | None) -> Callable[[dict], list[dict] | None]:
    """The taxes a new line for a catalog item (its state; {} for a line with no item) on a document
    of this type starts with, as a function of the item (see item_line_taxes; `doc` is the target
    document when appending, None for a new one; None where the user sets them); none for a list.
    The tax list is read once; a failed read raises, so no line is added without its tax."""
    if not doc_type or doc_type == "list":
        return lambda item: []
    day = tax_day(doc)
    taxes = await api.get_document_taxes(token, doc_type, day)
    component = await api.get_line_tax_component(token, (doc or {}).get("contact_id"), doc_type)
    return lambda item: item_line_taxes(item, taxes, doc_type, day, doc=doc, component=component)


async def _line_items_from_inventory(token: str, entity_ids: list[str], price_list: str = DEFAULT_PRICE_LIST_NAME,
                                     doc_type: str | None = None, doc: dict | None = None) -> list[dict]:
    """Fetch inventory items and build doc/list line items; a document's lines start with its default
    taxes (see _new_line_taxes; pass the target `doc` when appending). A failed item read raises
    (APIError), so the door shows it and nothing is created, never a document missing the item."""
    from celerp_inventory.services import line_rate

    line_taxes = await _new_line_taxes(token, doc_type, doc)
    line_items = []
    for eid, item in zip(entity_ids, await api.get_items(token, entity_ids)):
        sku = item.get("sku", "")
        name = item.get("name", "")
        sell_by = item.get("sell_by") or "piece"
        unit_price = line_rate(item, price_list)
        qty = float(item.get("quantity", 1)) if float(item.get("quantity", 1)) > 0 else 1
        desc = f"{sku} - {name}" if sku else name

        line = {
            "description": desc,
            "quantity": qty,
            **({} if unit_price is None else {"unit_price": unit_price}),
            "unit": sell_by,
            "sku": sku,
            "price_list": price_list,
            "hs_code": item.get("hs_code") or None,
            "country_of_origin": item.get("country_of_origin") or None,
            "entity_id": eid,
            "allow_splitting": splitting_allowed(item),
            "item_quantity": item.get("quantity"),
        }
        set_new_line_taxes(line, line_taxes(item))
        line_items.append(line)
    return line_items


def _to_purchase_qty(sell_qty: float, factor: float, decimals: int | None) -> float:
    """Convert a sell-unit quantity into purchase units, rounded UP to the purchase
    unit's precision.

    reorder_qty / velocity are in sell units; a PO line is in purchase units, so we
    divide by ``purchase_conversion_factor`` (= sell units per purchase unit). We ceil
    to the purchase unit's ``decimals`` because you cannot order a fraction of an
    indivisible purchase unit (a box); a divisible unit (kg, decimals>0) keeps its
    precision. ``decimals=None`` falls back to a plain 4-dp round.
    """
    if sell_qty <= 0:
        return 0
    raw_qty = sell_qty / (factor or 1)
    if decimals is None:
        return round(raw_qty, 4)
    q = 10 ** int(decimals)
    return math.ceil(raw_qty * q) / q


def _reorder_po_line(item: dict, currency: str, unit_decimals: int | None = None) -> dict:
    """Map an inventory item to a purchase-order line for reordering.

    Purchase-side (mirrors _line_items_from_inventory but for buying):
    - quantity = reorder_qty (sell units) converted to the purchase unit via
      purchase_conversion_factor and ceil'd to the purchase unit's precision; BLANK (0)
      when reorder_qty is unset (never a fabricated number). The API refuses 0 in a known
      unit, so _reorder_lines_from_inventory refuses such an item by name; only a unit the
      API does not constrain keeps the blank, with the velocity suggestion as placeholder.
    - unit_price = cost per PURCHASE unit = cost_price (per sell unit) x factor, so the
      PO total is the real money owed (qty_purchase x price_purchase == sell_qty x cost);
      left out when the item's goods cost is not known (line_rate), so the line asks for it.
    - carries the purchase_* fields + item_id so PO -> Bill -> receive reads back the
      same factor and restocks exactly reorder_qty sell units.
    """
    sku = item.get("sku", "")
    name = item.get("name", "")
    try:
        factor = float(item.get("purchase_conversion_factor") or 1) or 1
    except (TypeError, ValueError):
        factor = 1.0
    try:
        reorder_qty = float(item.get("reorder_qty") or 0)
    except (TypeError, ValueError):
        reorder_qty = 0.0
    from celerp_inventory.services import line_rate

    cost = line_rate(item, "Cost")
    qty = _to_purchase_qty(reorder_qty, factor, unit_decimals) if reorder_qty > 0 else 0
    unit = item.get("purchase_unit") or item.get("sell_by") or "piece"
    eid = item.get("entity_id") or item.get("id") or ""
    return {
        "description": f"{sku} - {name}" if sku else name,
        "quantity": qty,
        # cost per purchase unit; unpriced when the goods cost is not known
        **({} if cost is None else {"unit_price": to_float(round_rate(to_decimal(cost) * to_decimal(factor), currency))}),
        "unit": unit,
        "sell_by": unit,
        "sku": sku,
        "purchase_sku": item.get("purchase_sku") or None,
        "purchase_name": item.get("purchase_name") or None,
        "purchase_unit": item.get("purchase_unit") or None,
        "purchase_conversion_factor": factor,
        "entity_id": eid,
    }


async def _reorder_lines_from_inventory(token: str, entity_ids: list[str], doc_type: str | None = None,
                                        doc: dict | None = None) -> list[dict]:
    """Fetch inventory items and build purchase-order reorder lines (see _reorder_po_line).

    Loads the company unit map once so each line's qty is ceil'd to its purchase
    unit's precision (unit_decimals, the API's own rule). With a doc_type, each line starts with
    that document's default taxes (see _new_line_taxes; pass the target `doc` when appending).
    A failed unit or item read raises (APIError), and so does an item with no reorder quantity in
    a unit the API refuses a zero quantity for, naming each such item: nothing is created.
    """
    line_taxes = await _new_line_taxes(token, doc_type, doc)
    currency = own_currency(doc or {}, "") or own_currency(await _get_company(token), "USD")
    unit_map = build_unit_map(await api.get_units(token))
    lines, unset = [], []
    for eid, item in zip(entity_ids, await api.get_items(token, entity_ids)):
        pu = item.get("purchase_unit") or item.get("sell_by") or "piece"
        decimals = unit_decimals(pu, unit_map)
        line = _reorder_po_line(item, currency, unit_decimals=decimals)
        if not line["quantity"] and decimals is not None:
            unset.append(item.get("sku") or item.get("name") or eid)
        set_new_line_taxes(line, line_taxes(item))
        lines.append(line)
    if unset:
        raise APIError(422, t("inv.reorder_needs_quantity", items=", ".join(unset)))
    return lines


async def _po_line_suggestions(token: str, doc: dict) -> dict[str, str]:
    """Per-line grey qty placeholder for a DRAFT purchase order: the item's velocity
    suggestion converted to purchase units (see _to_purchase_qty). Only for lines that
    carry an item_id and whose qty is blank/zero. Best-effort; empty on any failure.
    Display-only guidance - never stored.
    """
    out: dict[str, str] = {}
    lines = doc.get("line_items") or []
    targets = []
    for li in lines:
        eid = li.get("entity_id") or li.get("item_id") or ""
        try:
            blank = not float(li.get("quantity") or 0)
        except (TypeError, ValueError):
            blank = True
        if eid and blank:
            targets.append(eid)
    if not targets:
        return out
    try:
        unit_map = build_unit_map(await api.get_units(token))
    except Exception:
        unit_map = {}
    try:
        items = await api.get_items_metadata(token, targets)
    except Exception:
        return out
    for eid in targets:
        item = items.get(eid)
        try:
            sugg = await api.get_reorder_suggestion(token, eid) if item else {}
        except Exception:
            continue
        sv = sugg.get("reorder_qty")
        if sv in (None, ""):
            continue
        factor = float(item.get("purchase_conversion_factor") or 1) or 1
        pu = item.get("purchase_unit") or item.get("sell_by") or "piece"
        q = _to_purchase_qty(to_float(sv), factor, unit_decimals(pu, unit_map))
        if q:
            out[eid] = f"{q:g}"
    return out


def _send_to_option_list(items: list[dict], kind: str) -> FT:
    """Render the searchable option list for send-to-modal (docs or lists)."""
    if not items:
        return Div(P(t("doc.no_results"), cls="send-to-empty"), id="send-to-options")
    rows = []
    for d in items:
        eid = d.get("id") or d.get("entity_id", "")
        if kind == "list":
            ref = d.get("ref_id") or eid.split(":")[-1][:8]
            contact = d.get("contact_name") or ""
            label = t("documents.list_ref", ref=ref)
        else:
            ref = d.get("ref_id") or d.get("doc_number") or eid.split(":")[-1][:8]
            contact = d.get("contact_name") or ""
            label = ref
        status = d.get("status", "")
        rows.append(
            Div(
                Input(type="radio", name="target_id", value=eid, cls="send-to-radio"),
                Span(label, cls="send-to-ref"),
                Span(contact, cls="send-to-contact") if contact else None,
                doc_status_badge(d.get("doc_type"), status) if status else None,
                cls="send-to-option",
            )
        )
    return Div(*rows, id="send-to-options")


def _send_to_modal(
    type_label: str,
    create_url: str,
    add_url: str,
    search_url: str,
    drafts: list[dict],
    hidden_items: list[FT],
    kind: str,
) -> FT:
    """Unified send-to modal: create new draft or add to existing doc or list."""
    return Div(
        Div(
            H3(t("documents.send_to", target=type_label), cls="modal-title"),
            # Create new draft
            Form(
                *hidden_items,
                Button(t("documents.create_new_draft", target=type_label.lower()), type="submit", cls="btn btn--primary btn--full"),
                hx_post=create_url,
                hx_target="#modal-container",
                hx_swap="innerHTML",
                cls="send-to-create",
            ),
            Hr(),
            P(t("doc.or_add_to_an_existing_one"), cls="send-to-subtitle"),
            # Search input
            Input(
                type="search",
                name="q",
                placeholder=t("documents.search_ref_customer"),
                hx_get=search_url,
                hx_trigger="input changed delay:300ms",
                hx_target="#send-to-options",
                hx_swap="outerHTML",
                cls="form-input send-to-search",
                autocomplete="off",
            ),
            # Options list (pre-loaded with recent drafts)
            _send_to_option_list(drafts, kind),
            # Add to selected
            Form(
                *hidden_items,
                Input(type="hidden", name="target_id", value="", id="send-to-target-hidden"),
                Button(t("documents.add_to_selected", target=type_label.lower()), type="submit", cls="btn btn--secondary btn--full",
                       id="send-to-add-btn", disabled=True),
                hx_post=add_url,
                hx_target="#modal-container",
                hx_swap="innerHTML",
                cls="send-to-add-form",
            ),
            # JS: sync radio selection to the hidden input + enable button
            Script("""
(function(){
  var opts = document.getElementById('send-to-options');
  var hidden = document.getElementById('send-to-target-hidden');
  var btn = document.getElementById('send-to-add-btn');
  if (!opts || !hidden) return;
  document.addEventListener('change', function(e) {
    if (e.target.name === 'target_id' && e.target.type === 'radio') {
      hidden.value = e.target.value;
      if (btn) { btn.disabled = false; btn.classList.add('btn--active'); }
    }
  });
})();
"""),
            Button(t("btn.cancel"), cls="btn btn--ghost btn--full send-to-cancel",
                   onclick="document.getElementById('modal-container').replaceChildren()"),
            cls="modal-body send-to-modal",
        ),
        id="modal-container",
        cls="modal-overlay",
    )


# Compact SVG icons for CSV export/import (16x16, matching pair)
_ICON_CSV_EXPORT = '<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/><line x1="12" y1="18" x2="12" y2="12"/><polyline points="9 15 12 18 15 15"/></svg>'
_ICON_COPY = '<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="9" width="13" height="13" rx="2" ry="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>'
_ICON_PRINT = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 24 24" fill="none" '
    'stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">'
    '<polyline points="6 9 6 2 18 2 18 9"/>'
    '<path d="M6 18H4a2 2 0 0 1-2-2v-5a2 2 0 0 1 2-2h16a2 2 0 0 1 2 2v5a2 2 0 0 1-2 2h-2"/>'
    '<rect x="6" y="14" width="12" height="8"/></svg>'
)

# Globe: the commercial-invoice (customs) print action on shipping documents.
_ICON_GLOBE = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 24 24" fill="none" '
    'stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">'
    '<circle cx="12" cy="12" r="10"/>'
    '<line x1="2" y1="12" x2="22" y2="12"/>'
    '<path d="M12 2a15.3 15.3 0 0 1 4 10 15.3 15.3 0 0 1-4 10 15.3 15.3 0 0 1-4-10 15.3 15.3 0 0 1 4-10z"/></svg>'
)

async def _doc_notes_section_response(token: str, entity_id: str, is_list: bool):
    """Fetch notes and return the rendered notes section (innerHTML target)."""
    tz = (await _get_company(token)).get("timezone") or "UTC"
    notes = await api.list_list_notes(token, entity_id) if is_list else await api.list_doc_notes(token, entity_id)
    _base = f"/lists/{entity_id}" if is_list else f"/docs/{entity_id}"
    return _shared_notes_tab(
        entity_id=entity_id,
        notes=notes,
        add_url=f"{_base}/notes",
        edit_url=f"{_base}/notes/{{note_id}}/edit",
        delete_url=f"{_base}/notes/{{note_id}}",
        refresh_target=f"#notes-section-{_safe_id(entity_id)}",
        note_field="note",
        author_field="author_name",
        tz=tz,
    )


async def _save_pack_fields(token: str, entity_id: str, edited_from: dict, attributes: dict) -> dict:
    """Save ``attributes`` only while the document still holds ``edited_from``, pinned to the version
    of the copy compared, so another admin's change made since is never overwritten."""
    doc = await api.get_doc(token, entity_id)
    if (doc.get("attributes") or {}) != edited_from:
        raise api.APIError(409, t("pack_fields.err_changed"))
    return await api.patch_doc(token, entity_id, {"attributes": attributes}, expected_version=doc.get("version"))


_EINVOICE_SYNTAXES = ("ubl", "cii")


def setup_routes(app):
    add_pack_field_routes(app, "/docs/{entity_id}", "document",
                          pack_fields_state(lambda token, entity_id: api.get_doc(token, entity_id), "edit_documents", _get_role),
                          _save_pack_fields, _token)

    @app.get("/docs")
    async def docs_page(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        from ui.routes.settings import _check_permission
        denied = await _check_permission(request, "view_documents", page_view=True)
        if denied:
            return denied
        if request.query_params.get("type") == "quotation":
            # A quotation is a list: its page is the Quotations list, never a documents page (GEN-095).
            return RedirectResponse(f"/lists?{request.url.query}", status_code=302)
        state = _doc_list_state(request)
        q = state.get("q", "")
        doc_type = state.get("type", "")
        status = state.get("status", "")
        view = state.get("view", "")  # "drafts" = drafts-only mode
        page = _page_number(request)
        per_page = per_page_value(state.get("per_page"), _PER_PAGE)
        company = await _get_company(token)
        currency = company.get("currency") or None
        date_from, date_to, preset = await _doc_list_dates(request, state, company)

        # Drafts are segregated: only shown when ?view=drafts or explicit ?status=draft.
        # All other views exclude drafts by default (like email treats Drafts).
        is_drafts_view = view == "drafts" or status == "draft"
        has_status_filter = any(state.get(k) for k in _DOC_STATUS_KEYS)
        try:
            docs, total_count, summary, chips = await _doc_results(token, state, date_from, date_to, page, per_page)
        except APIError as e:
            if e.status == 401:
                raise
            docs, total_count, summary, chips = [], 0, {}, {}
        draft_count = summary.get("draft_count", 0)

        # Auto-redirect to drafts when no finalized docs exist but drafts do.
        # Prevents the "where did my draft go?" confusion for new users.
        # It keeps the type, contact, dates and order the user chose.
        if not is_drafts_view and not docs and draft_count > 0 and not q and not has_status_filter:
            return RedirectResponse("/docs?" + _state_query({"view": "drafts", **state}), status_code=302)

        lang = get_lang(request)
        section_label_key = _DOC_TYPE_PAGE_LABELS.get(doc_type, "page.documents")
        section_title = t(section_label_key)
        new_label = _doc_type_new_label(doc_type, lang)
        create_type = doc_type or "invoice"
        _role = _get_role(request)
        _settings = company.get("settings") or {}
        export_link = _export_link("docs", state, role_has_permission(_settings, _role, "import_export_data"))
        return await base_shell(
            Div(
                list_page_header(
                    section_title,
                    Button(
                        new_label,
                        hx_post=f"/docs/create-blank?type={create_type}",
                        hx_swap="none",
                        cls="btn btn--primary",
                    ) if role_has_permission(_settings, _role, "edit_documents") else "",
                    export_link,
                    A(import_icon(), t("btn.import"), href="/docs/import", cls="btn btn--secondary", data_import_hint=True) if can_import_documents(_settings, _role) else "",
                ),
                _doc_type_intro(doc_type),
                _doc_cards(state, summary, currency, lang),
                _doc_filters(state, date_from, date_to, preset, lang,
                             await _party_options(token, state, _party_side(doc_type)), chips.get("currencies"),
                             column_manager(_doc_columns(doc_type, is_drafts_view), "docs",
                                            layout=(await api.column_layouts(token)).get("docs"),
                                            table_selector="#doc-table table")),
                _docs_content(state, docs, total_count, page, per_page, currency, lang, date_from, date_to,
                              totals=_doc_summary_line(state, chips, summary, currency, lang),
                          today=business_today(company.get("timezone")).isoformat()),
                cls="list-page",
            ),
            title=page_title(section_label_key),
            nav_active=_doc_nav_key(doc_type),
            lang=lang,
            request=request,
        )

    @app.get("/docs/search")
    async def docs_search(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        state = _doc_list_state(request)
        page = _page_number(request)
        company = await _get_company(token)
        date_from, date_to, preset = await _doc_list_dates(request, state, company)
        per_page = per_page_value(state.get("per_page"), _PER_PAGE)
        try:
            docs, total_count, summary, chips = await _doc_results(token, state, date_from, date_to, page, per_page)
        except APIError as e:
            if e.status == 401:
                raise
            docs, total_count, summary, chips = [], 0, {}, {}
        lang = get_lang(request)
        can_export = role_has_permission(company.get("settings") or {}, _get_role(request), "import_export_data")
        currency = company.get("currency") or None
        return search_results(
            _docs_content(state, docs, total_count, page, per_page, currency, lang, date_from, date_to,
                          totals=_doc_summary_line(state, chips, summary, currency, lang),
                          today=business_today(company.get("timezone")).isoformat()),
            "/docs?" + _state_query(state),
            _doc_cards(state, summary, currency, lang, oob=True),
            _export_link("docs", state, can_export, oob=True),
        )

    @app.get("/docs/export/csv")
    async def docs_export_csv(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        # The export is the list the user is looking at, in full: every filter and the
        # date window travel; the page does not.

        from ui.streaming import ClosingStreamingResponse
        state = _doc_list_state(request)
        try:
            company = await api.get_company(token)
            date_from, date_to, _preset = await _doc_list_dates(request, state, company)
            stream, headers = await api.export_docs_csv(
                token, _doc_api_params(state, date_from, date_to, limit=None),
            )
        except APIError as e:
            return api.refusal_response(e)
        out_headers = {"Content-Disposition": "attachment; filename=documents.csv"}
        if "content-length" in headers:
            out_headers["Content-Length"] = headers["content-length"]
        return ClosingStreamingResponse(stream, media_type="text/csv", headers=out_headers)

    @app.post("/docs/create-blank")
    async def create_blank_doc(request: Request):
        token = _token(request)
        if not token:
            from starlette.responses import Response as _R
            return _R("", status_code=401, headers={"HX-Redirect": "/login"})
        doc_type = request.query_params.get("type", "invoice")
        try:
            result = await api.create_doc(token, {"doc_type": doc_type, "status": "draft"})
            entity_id = result.get("entity_id") or result.get("id", "")
        except APIError as e:
            logger.warning("API error on create_blank_doc: %s", e.detail)
            return api.refusal_response(e)
        from starlette.responses import Response as _R
        return _R("", status_code=204, headers={"HX-Redirect": f"/docs/{entity_id}"})

    @app.post("/docs/from-items")
    async def doc_from_items_modal(request: Request):
        """Modal: choose to create new draft invoice or add to existing."""
        token = _token(request)
        if not token:
            from starlette.responses import Response as _R
            return _R("", status_code=401, headers={"HX-Redirect": "/login"})
        form = await request.form()
        entity_ids = [v.strip() for v in form.getlist("selected") if v.strip()]
        if not entity_ids:
            return Div(P(t("flash.no_items_selected"), cls="flash flash--warning"), id="bulk-action-result")
        # Fetch recent draft invoices for the picker
        try:
            drafts_resp = await api.list_docs(token, {"status": "draft", "doc_type": "invoice", "limit": 20})
            drafts = drafts_resp.get("items", [])
        except APIError:
            drafts = []
        hidden_items = [Input(type="hidden", name="selected", value=eid) for eid in entity_ids]
        return _send_to_modal(t("label.invoice"), "/docs/from-items/new", "/docs/from-items/add",
                              "/docs/from-items/search", drafts, hidden_items, "doc")

    @app.post("/docs/from-items/new")
    async def create_doc_from_items(request: Request):
        """Create a draft invoice pre-populated with line items from selected inventory items."""
        from starlette.responses import Response as _R
        token = _token(request)
        if not token:
            return _R("", status_code=401, headers={"HX-Redirect": "/login"})
        form = await request.form()
        entity_ids = [v.strip() for v in form.getlist("selected") if v.strip()]
        if not entity_ids:
            return Div(P(t("flash.no_items_selected"), cls="flash flash--warning"), id="modal-container")
        try:
            line_items = await _line_items_from_inventory(token, entity_ids, doc_type="invoice")
            result = await api.create_doc(token, {
                "doc_type": "invoice",
                "status": "draft",
                "line_items": line_items,
            })
            doc_id = result.get("entity_id") or result.get("id", "")
        except APIError as e:
            api.raise_if_signed_out(e)
            return Div(P(error_message(e), cls="flash flash--error"), id="modal-container")
        return _R("", status_code=204, headers={"HX-Redirect": f"/docs/{doc_id}"})

    @app.post("/docs/from-items/add")
    async def add_items_to_doc(request: Request):
        """Append line items from selected inventory to an existing document."""
        from starlette.responses import Response as _R
        token = _token(request)
        if not token:
            return _R("", status_code=401, headers={"HX-Redirect": "/login"})
        form = await request.form()
        entity_ids = [v.strip() for v in form.getlist("selected") if v.strip()]
        target_id = str(form.get("target_id", "")).strip()
        if not entity_ids or not target_id:
            return Div(P(t("label.no_items_or_target_selected"), cls="flash flash--warning"), id="modal-container")
        try:
            doc = await api.get_doc(token, target_id)
            new_lines = await _line_items_from_inventory(token, entity_ids, doc_type=doc.get("doc_type"), doc=doc)
            await api.patch_doc(token, target_id, {"line_items": (doc.get("line_items") or []) + new_lines},
                                expected_version=doc.get("version"))
        except APIError as e:
            api.raise_if_signed_out(e)
            return Div(P(error_message(e), cls="flash flash--error"), id="modal-container")
        return _R("", status_code=204, headers={"HX-Redirect": f"/docs/{target_id}"})

    @app.get("/docs/from-items/search")
    async def doc_from_items_search(request: Request):
        """HTMX search endpoint for the doc picker dropdown."""
        token = _token(request)
        if not token:
            return Div()
        q = request.query_params.get("q", "").strip()
        try:
            resp = await api.list_docs(token, {"doc_type": "invoice", "q": q, "limit": 20} if q else {"status": "draft", "doc_type": "invoice", "limit": 20})
            docs = resp.get("items", [])
        except APIError:
            docs = []
        return _send_to_option_list(docs, "doc")
    async def _picker_context(request: Request) -> dict:
        """What both picker endpoints read from the request and the company. A failed
        read raises: the picker never guesses units or the draw order."""

        token = _token(request)
        q = request.query_params
        settings = (await api.get_company(token)).get("settings") or {}
        unit_map = build_unit_map(await api.get_units(token))
        doc_type = q.get("doc_type", "").strip()
        price_list = line_price_list(doc_type, q.get("price_list", "").strip())
        doc_id = q.get("doc_id", "").strip() or None
        # An invoice made from a memo may take that memo's lots.
        source_memo_id = (await api.get_doc(token, doc_id)).get("source_memo_id") if doc_type == "invoice" and doc_id else None
        return {
            "token": token,
            "settings": settings,
            "doc_type": doc_type,
            "doc_id": doc_id,
            "source_memo_id": source_memo_id,
            "line_id": q.get("line_id", "").strip() or None,
            "extract": lambda item: _picker_item(item, resolve_price(item, price_list), unit_map),
        }

    def _picker_error(e: Exception):
        """A refusal or a failed lookup as JSON the editor shows: never an empty match."""
        from starlette.responses import JSONResponse

        if isinstance(e, _PickerRefusal):
            return JSONResponse({"error": e.message}, status_code=e.status)
        logger.warning("Document picker lookup failed: %s", e)
        return JSONResponse({"error": error_message(e)}, status_code=502)

    @app.get("/docs/catalog-search")
    async def doc_catalog_search(request: Request):
        """Autocomplete options for a typed code or name. An exact barcode or RFID/EPC
        offers only its lot, marked ``exact``; otherwise items matching the text. 409 for a
        code it must not resolve, 502 when the lookup failed."""
        from starlette.responses import JSONResponse as _J
        if not _token(request):
            return _J({"error": "unauthorized"}, status_code=401)
        q = request.query_params.get("q", "").strip()
        try:
            ctx = await _picker_context(request)
            token, extract = ctx["token"], ctx["extract"]
            if not q:
                # Focus or click on an empty field: a starting list in the inventory list's own
                # default order (most recently updated first), not a blank dropdown.
                if ctx["doc_type"] == "credit_note":
                    # Sold lots first, as for a typed search: you credit the lot the customer returns.
                    sold = (await api.list_items(token, {"limit": _PICKER_START_LIMIT // 2, "status": "sold"}))["items"]
                    active = (await api.list_items(token, {"limit": _PICKER_START_LIMIT // 2}))["items"]
                    seen, items = set(), []
                    for item in sold + active:
                        key = item.get("entity_id") or item.get("id") or item.get("sku")
                        if key and key not in seen and str(item.get("status") or "").lower() != "draft":
                            seen.add(key)
                            items.append(item)
                    return _J([extract(i) for i in items])
                items, more = await _starting_options(
                    token, ctx["settings"], doc_id=ctx["doc_id"],
                    line_id=ctx["line_id"], source_memo_id=ctx["source_memo_id"],
                )
                if not items and more:
                    return _J({"error": t("inventory.scope_all_items")}, status_code=409)
                return _J([extract(i) for i in items])
            lot = await _exact_physical_lot(token, q, doc_type=ctx["doc_type"], doc_id=ctx["doc_id"],
                                            line_id=ctx["line_id"], source_memo_id=ctx["source_memo_id"])
            if lot is not None:
                return _J([{**extract(lot), "exact": True}])
            if ctx["doc_type"] == "credit_note":
                # Credit notes: sold lots first, then active ones, each lot separately
                # selectable (deduped by entity_id, not by sku): you credit the exact lot
                # the customer returns.
                sold = (await api.list_items(token, {"q": q, "limit": 10, "status": "sold"}))["items"]
                active = (await api.list_items(token, {"q": q, "limit": 10}))["items"]
                seen = set()
                items = []
                for item in sold + active:
                    if str(item.get("status") or "").lower() == "draft":
                        continue  # drafts are not stock; never offered on a document
                    key = item.get("entity_id") or item.get("id") or item.get("sku")
                    if key and key not in seen:
                        seen.add(key)
                        items.append(item)
                return _J([extract(i) for i in items[:10]])
            found = (await api.list_items(token, {"q": q, "limit": 10}))["items"]
            try:
                items = await _sales_options(token, found, ctx["settings"], q, doc_id=ctx["doc_id"],
                                             line_id=ctx["line_id"], source_memo_id=ctx["source_memo_id"])
            except _PickerRefusal:
                items = []  # a list of text matches simply omits lots held elsewhere
            return _J([extract(i) for i in items])
        except (APIError, _PickerRefusal) as e:
            return _picker_error(e)

    # ── Line item CSV export/import ─────────────────────────────────

    _CSV_COLUMNS = ["sku", "description", "quantity", "unit", "unit_price", "discount_pct", "tax_code", "tax_rate", "hs_code", "account_code"]
    _CSV_ALIASES: dict[str, str] = {
        "item": "sku", "item_code": "sku", "code": "sku", "product": "sku", "barcode": "sku",
        "name": "description", "desc": "description", "item_name": "description", "product_name": "description",
        "qty": "quantity", "amount": "quantity",
        "price": "unit_price", "rate": "unit_price", "unit price": "unit_price",
        "discount": "discount_pct", "disc": "discount_pct", "disc_pct": "discount_pct", "discount_percent": "discount_pct",
        "tax": "tax_rate", "tax_pct": "tax_rate", "vat": "tax_rate", "vat_rate": "tax_rate",
        "tax_name": "tax_code", "tax code": "tax_code",
        "hs": "hs_code", "hs code": "hs_code", "tariff": "hs_code",
        "account": "account_code", "gl_code": "account_code",
    }

    def _map_csv_header(header: str) -> str | None:
        """Map a CSV header to a canonical column name, or None if unmapped."""
        h = header.strip().lower().replace("-", "_").replace(" ", "_")
        if h in _CSV_COLUMNS:
            return h
        return _CSV_ALIASES.get(h)

    async def _export_line_items_csv(request: Request, entity_id: str, read):
        """Shared: export a doc/list's line items as CSV. `read` is the resource's own read
        (api.get_doc or api.get_list): a list is not a document and the documents API refuses it."""
        from starlette.responses import Response as _Resp
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        try:
            doc = await read(token, entity_id)
        except APIError as e:
            return api.refusal_response(e)
        line_items = doc.get("line_items") or []
        doc_ref = (doc.get("ref_id") or doc.get("doc_number") or entity_id).replace(" ", "_")

        rows = [{
            "sku": li.get("sku") or "",
            "description": li.get("description") or li.get("name") or "",
            "quantity": li.get("quantity", 0),
            "unit": li.get("unit") or "",
            "unit_price": li.get("unit_price", 0),
            "discount_pct": li.get("discount_pct") or 0,
            "tax_code": li.get("tax_code") or "",
            "tax_rate": li.get("tax_rate") or 0,
            "hs_code": li.get("hs_code") or "",
            "account_code": li.get("account_code") or "",
        } for li in line_items]
        return _Resp(
            content="".join([csv_line(_CSV_COLUMNS), *(csv_line(_CSV_COLUMNS, r) for r in rows)]),
            media_type="text/csv",
            headers={"Content-Disposition": content_disposition("attachment", f"{doc_ref}_items.csv")},
        )

    @app.get("/docs/{entity_id}/items/csv")
    async def doc_items_export_csv(request: Request, entity_id: str):
        """Export a document's line items as CSV."""
        return await _export_line_items_csv(request, entity_id, api.get_doc)

    @app.post("/docs/{entity_id}/items/csv")
    async def doc_items_import_csv(request: Request, entity_id: str):
        """Import line items from CSV and append to document."""
        return await _import_line_items_csv(request, entity_id, api.get_doc, api.patch_doc)

    async def _import_line_items_csv(request: Request, entity_id: str, read, write):
        """Shared: append CSV rows to a doc/list's lines. `read`/`write` are the resource's own
        read and patch (api.get_doc/patch_doc or api.get_list/patch_list)."""
        from starlette.responses import JSONResponse as _J
        token = _token(request)
        if not token:
            return _J({"error": "unauthorized"}, status_code=401)
        form = await request.form()
        upload = form.get("file")
        if not upload or not hasattr(upload, "read"):
            return _J({"error": t("doc.csv_no_file")}, status_code=400)

        from celerp.importers import tabular
        try:
            fieldnames, rows = tabular.read_table(await tabular.read_upload_bytes(upload), "items.csv")
        except UnicodeDecodeError:
            return _J({"error": t("doc.csv_decode_error")}, status_code=400)
        except tabular.TabularError as exc:
            return _J({"error": str(exc)}, status_code=400)
        if not fieldnames:
            return _J({"error": t("doc.csv_no_headers")}, status_code=400)
        # Read exactly as written, unless the user marks the file as a Celerp export.
        if form.get(CELERP_EXPORT_FIELD):
            csv_unquote_rows(rows)

        # Map CSV headers to canonical names
        col_map: dict[str, str] = {}
        for h in fieldnames:
            mapped = _map_csv_header(h)
            if mapped:
                col_map[h] = mapped

        if "sku" not in col_map.values() and "description" not in col_map.values():
            return _J({"error": t("doc.csv_missing_sku_or_description")}, status_code=400)

        # A row with no tax of its own is a new line like any other (_new_line_taxes).
        try:
            doc = await read(token, entity_id)
            new_taxes = (await _new_line_taxes(token, doc.get("doc_type"), doc))({})
        except APIError as e:
            if e.status == 401:
                raise
            return _J({"error": error_message(e)}, status_code=e.status)

        # Parse rows
        new_lines: list[dict] = []
        price_list = form.get("price_list") or DEFAULT_PRICE_LIST_NAME
        for n, row in enumerate(rows, 1):
            mapped_row: dict[str, str] = {}
            for csv_col, canon in col_map.items():
                mapped_row[canon] = row.get(csv_col, "").strip()
            # Skip empty rows
            if not mapped_row.get("sku") and not mapped_row.get("description"):
                continue

            sku = mapped_row.get("sku", "")
            desc = mapped_row.get("description", "")
            unit = mapped_row.get("unit", "")
            tax_code = mapped_row.get("tax_code", "")
            hs_code = mapped_row.get("hs_code", "")
            account_code = mapped_row.get("account_code", "")

            # A figure that is no number refuses the paste naming its row and column. A blank
            # quantity is 1, a blank price is none (the catalog's), a blank discount or tax rate 0.
            try:
                qty = cell_number(mapped_row, "quantity")
                qty = 1 if qty is None else qty
                unit_price = cell_number(mapped_row, "unit_price")
                discount_pct = cell_number(mapped_row, "discount_pct") or 0
                tax_rate = cell_number(mapped_row, "tax_rate") or 0
            except APIError as e:
                return _J({"error": f"{t('import.row_n', n=n)}: {error_message(e)}"}, status_code=e.status)

            # Resolve against the catalog: barcode (unique) binds directly; an exact
            # SKU matching multiple physical lots is flagged for attention rather than
            # silently bound to the first lot (SKUs can repeat across lots).
            catalog_item: dict = {}
            row_ambiguous = False
            if sku:
                try:
                    resp = await api.list_items(token, {"barcode": sku, "limit": 1})
                    items = resp.get("items", []) if isinstance(resp, dict) else resp
                    if items:
                        catalog_item = items[0]
                    else:
                        resp = await api.list_items(token, {"sku": sku, "limit": 20})
                        items = resp.get("items", []) if isinstance(resp, dict) else resp
                        if len(items) > 1:
                            row_ambiguous = True
                        elif items:
                            catalog_item = items[0]
                except Exception:
                    pass

            line = {
                "sku": sku or (catalog_item.get("sku") or ""),
                "description": desc or catalog_item.get("name") or "",
                "quantity": qty,
                "unit": unit or catalog_item.get("sell_by") or "",
                "unit_price": unit_price if unit_price is not None else resolve_price(catalog_item, price_list) if catalog_item else 0,
                "discount_pct": discount_pct,
                "hs_code": hs_code or catalog_item.get("hs_code") or "",
                "account_code": account_code,
                "entity_id": catalog_item.get("entity_id") or "",
                "allow_splitting": splitting_allowed(catalog_item),
                "item_quantity": catalog_item.get("quantity"),
                "ambiguous": row_ambiguous,
            }
            if mapped_row.get("tax_code") or mapped_row.get("tax_rate"):
                line.update(tax_code=tax_code, tax_rate=tax_rate)
            else:
                set_new_line_taxes(line, new_taxes)
            new_lines.append(line)

        if not new_lines:
            return _J({"error": t("doc.csv_no_valid_rows")}, status_code=400)

        # Appended to the lines as they stand; the server recalculates the money.
        try:
            await write(token, entity_id, {"line_items": (doc.get("line_items") or []) + new_lines},
                        expected_version=doc.get("version"))
        except APIError as e:
            if e.status == 401:
                raise
            return _J({"error": error_message(e)}, status_code=e.status)

        return _J({"ok": True, "imported": len(new_lines)})

    async def _enrich_print_lines(token: str, doc: dict, line_identifier_mode: str = "sku") -> None:
        """Source pieces/weight (and the weight's unit) from each line's parcel for the
        printout. Invoice-layout docs (invoice / consignment-out / list) show those
        measures, and lines created before the PCS/WEIGHT feature don't store them
        (notably the weight unit). They also backfill each line's HS code / country of
        origin from its catalog item - the item is the durable home of customs data, the
        line only overrides - and an issued one reads each item as it was at Issue
        (shipping.issued_item); shipping documents add the gross weight. When the company
        shows barcodes on lines, every doc type also backfills barcodes onto lines
        saved before barcode stamping. No-op otherwise for non-invoice types."""
        _needs_ident = line_identifier_mode != "sku"
        _invoice_layout = doc.get("doc_type") in _INVOICE_LAYOUT_DOC_TYPES
        if not _invoice_layout and not _needs_ident:
            return
        from celerp.services.line_measures import resolve_line_measures
        from celerp.services.shipping import (
            SHIPPING_LIST_TYPE, backfill_item_customs, issued_item, line_gross_weight)
        _is_shipping = doc.get("list_type") == SHIPPING_LIST_TYPE
        try:
            _umap = build_unit_map(await api.get_units(token))
        except Exception:
            _umap = {}

        # An issued document reads each item as it was at Issue; every other line's item comes
        # from ONE bulk read (deduplicated, batched within the server cap), never a request per
        # line: a large list printed one GET per line at once and starved other requests.
        _lines = [li for li in doc.get("line_items", []) if li.get("entity_id") or li.get("item_id")]
        _issued = {id(li): issued_item(li, doc) for li in _lines}
        _live_ids = [li.get("entity_id") or li.get("item_id") for li in _lines if _issued[id(li)] is None]
        try:
            _live = await api.get_items_metadata(token, _live_ids)
        except Exception:
            _live = {}
        for li in _lines:
            item = _issued[id(li)] or _live.get(li.get("entity_id") or li.get("item_id"))
            if item is None:
                continue
            if _needs_ident:
                identifier_backfill(li, item)
            if not _invoice_layout:
                continue
            meta = item_measure_meta(item, _umap)
            li["pieces"], li["weight"], li["weight_unit"], _, _qiw = resolve_line_measures(
                li, unit_map=_umap, item_meta=meta)
            backfill_item_customs(li, item, doc)
            if _is_shipping:
                # Net weight = the line's actual weight (above); gross adds the item's packaging.
                li["gross_weight"], li["gross_weight_unit"] = line_gross_weight(li, item, _qiw)

    async def _print_import_url(token: str, entity_id: str) -> str | None:
        """Import link for the printout footer. The API gives one only while the
        share link is live and the document can be imported, so a paper or PDF
        copy never carries a link that goes nowhere."""
        try:
            status = await api.get_share_status(token, entity_id)
        except APIError:
            return None
        return status.get("url")

    # Same export for lists
    @app.get("/lists/{entity_id}/print")
    async def list_print_view(request: Request, entity_id: str):
        """Standalone printable HTML for a list - auto-triggers window.print().

        A shipping document prints as a Delivery Note by default; pass
        ?layout=commercial_invoice for the customs rendering of the same record."""
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        try:
            lst = await api.get_list(token, entity_id)
        except APIError as e:
            if e.status == 401:
                raise
            return html_response(P(error_message(e)), status_code=e.status)
        layout = request.query_params.get("layout") or None
        lst.setdefault("doc_type", "list")
        if not lst.get("issue_date"):
            lst["issue_date"] = lst.get("created_at") or lst.get("date")
        if lst.get("contact_id"):
            try:
                lst = prepare_document_output(lst, contact=await api.get_contact(token, lst["contact_id"]))
            except Exception:
                pass
        lst = await _merge_company_letterhead(token, lst)
        _ident_mode = await _line_identifier_mode(token)
        await _enrich_print_lines(token, lst, _ident_mode)
        try:
            html = render_doc_print_html(
                lst, import_url=await _print_import_url(token, entity_id), auto_print=True,
                layout=layout, line_identifier=_ident_mode)
        except ValueError as e:
            return html_response(P(str(e)), status_code=422)
        return html_response(html)

    @app.get("/lists/{entity_id}/items/csv")
    async def list_items_export_csv(request: Request, entity_id: str):
        """Export a list's line items as CSV - delegates to shared handler."""
        return await _export_line_items_csv(request, entity_id, api.get_list)

    @app.post("/lists/{entity_id}/items/csv")
    async def list_items_import_csv(request: Request, entity_id: str):
        """Import line items from CSV and append to list - delegates to shared handler."""
        return await _import_line_items_csv(request, entity_id, api.get_list, api.patch_list)

    @app.get("/docs/{entity_id}/print")
    async def doc_print_view(request: Request, entity_id: str):
        """Standalone printable HTML for a document - auto-triggers window.print()."""
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        try:
            doc = await api.get_doc(token, entity_id)
        except APIError as e:
            if e.status == 401:
                raise
            return html_response(P(error_message(e)), status_code=e.status)
        # Inject company fields
        doc = await _merge_company_letterhead(token, doc)
        # Fill any missing customer-facing fields independently from the selected contact.
        cid = doc.get("contact_id")
        if cid:
            try:
                doc = prepare_document_output(doc, contact=await api.get_contact(token, cid))
            except Exception:
                pass
        # Source pieces/weight (+ the weight unit) from each line's parcel for the printout.
        _ident_mode = await _line_identifier_mode(token)
        await _enrich_print_lines(token, doc, _ident_mode)
        _imp = await _print_import_url(token, entity_id)
        return html_response(render_doc_print_html(doc, import_url=_imp, auto_print=True, line_identifier=_ident_mode))

    @app.get("/docs/{entity_id}/pdf")
    async def doc_pdf_redirect(request: Request, entity_id: str):
        """Legacy PDF route - redirect to new print view."""
        return RedirectResponse(f"/docs/{entity_id}/print", status_code=302)

    def _einvoice_download(fmt: str):
        async def doc_einvoice(request: Request, entity_id: str):
            """Download the issued invoice or credit note as a UBL or CII e-invoice; a refusal
            (a draft, a type not sent as an e-invoice) shows its reason."""
            from starlette.responses import Response as _R
            from ui.components.report_kit import plain_error_response
            token = _token(request)
            if not token:
                return RedirectResponse("/login", status_code=302)
            try:
                r = await api.download_doc_einvoice(token, entity_id, fmt)
            except APIError as e:
                return plain_error_response(e)
            return _R(content=r.content, media_type="application/xml",
                      headers={"Content-Disposition": api.file_disposition(r, "attachment")})
        return doc_einvoice

    # One literal route per format: the assistant's download tools link to these paths.
    for _fmt in _EINVOICE_SYNTAXES:
        app.get(f"/docs/{{entity_id}}/{_fmt}.xml")(_einvoice_download(_fmt))

    @app.get("/docs/bulk-payment-panel")
    async def bulk_payment_panel(request: Request):
        """HTMX endpoint: render inline bulk payment panel for selected docs."""
        token = _token(request)
        if not token:
            return Div(P(t("error.session_expired")), id="bulk-payment-panel")
        company = await api.get_company(token)
        _settings = company.get("settings") or {}
        if not role_has_permission(_settings, _get_role(request), "record_payments"):
            return Div(P(missing_permission_text("record_payments")), id="bulk-payment-panel")
        doc_ids_raw = request.query_params.get("doc_ids", "")
        doc_ids = [d.strip() for d in doc_ids_raw.split(",") if d.strip()]
        if not doc_ids:
            return Div(P(t("doc.no_documents_selected")), id="bulk-payment-panel")

        docs = []
        for did in doc_ids:
            try:
                docs.append(await api.get_doc(token, did))
            except APIError:
                pass
        if not docs:
            return Div(P(t("doc.could_not_load_selected_documents")), id="bulk-payment-panel")

        # Validate same contact
        contact_ids = set(d.get("contact_id") or "" for d in docs)
        contact_ids.discard("")
        if len(contact_ids) > 1:
            return Div(
                P(t("documents.err_selected_contacts_differ"), cls="flash flash--error"),
                id="bulk-payment-panel",
            )

        # Fetch bank accounts for dropdown
        bank_accounts = []
        try:
            bank_accounts = (await api.get_bank_accounts(token)).get("items", [])
        except Exception:
            pass

        contact_name = docs[0].get("contact_name") or ""
        doc_type = docs[0].get("doc_type") or "invoice"

        payable = [d for d in docs if is_awaiting_payment(d.get("doc_type"), d.get("status")) and is_owed(d)]
        currencies = {str(d.get("currency") or "USD").upper() for d in payable}
        if len(currencies) > 1:
            return Div(
                P(t("doc.bulk_payment_same_currency"), cls="flash flash--error"),
                id="bulk-payment-panel",
            )
        currency = next(iter(currencies), str(docs[0].get("currency") or "USD").upper())
        money_dp = currency_dp(currency)
        money_step = _money_step(currency)
        payable.sort(key=lambda d: d.get("due_date") or d.get("issue_date") or "")
        skipped = len(docs) - len(payable)
        total_outstanding_d = round_money(
            money_total(outstanding_balance(d) for d in payable),
            currency,
        )

        alloc_rows = []
        for d in payable:
            eid = d.get("entity_id") or d.get("id", "")
            doc_num = d.get("doc_number") or d.get("ref_id") or eid
            due = d.get("due_date") or "--"
            outstanding = round_money(outstanding_balance(d), currency)
            alloc_rows.append(Tr(
                Td(doc_num),
                Td(str(due)[:10]),
                Td(fmt_money(outstanding, currency), cls="cell--number"),
                Td(Span("--", cls="alloc-amount"), cls="cell--number"),
                data_outstanding=money_text(outstanding, currency),
                data_doc_id=eid,
            ))

        today = business_today(company.get("timezone")).isoformat()
        _methods = [Option(t("doc.cash"), value="cash"), Option(t("doc.bank_transfer"), value="transfer"),
                    Option(t("doc.card"), value="card"), Option(t("doc.check"), value="check"), Option(t("doc.other"), value="other")]
        _bank_opts = _bank_account_options(bank_accounts, default_code=bank_accounts[0].get("chart_account_code") if bank_accounts else None)
        hidden_ids = [Input(type="hidden", name="doc_ids", value=(d.get("entity_id") or d.get("id", ""))) for d in payable]

        panel = Div(
            H3(t("documents.bulk_payment_title", contact=contact_name, n=len(payable)), cls="section-title"),
            P(t("documents.docs_skipped", n=skipped), cls="text-muted") if skipped else "",
            P(t("documents.total_outstanding", amount=fmt_money(total_outstanding_d, currency)), cls="total-label--final"),
            Table(
                Thead(Tr(Th(t("th.document")), Th(t("th.due_date")), Th(t("th.outstanding")), Th(t("th.allocation")))),
                Tbody(*alloc_rows),
                cls="data-table data-table--compact", id="bulk-alloc-table",
            ),
            Form(
                *hidden_ids,
                Input(type="hidden", name="doc_type", value=doc_type),
                operation_key_input(),
                Div(
                    Div(Label(t("label.amount"), cls="form-label"),
                        Input(type="number", name="amount", value=input_money(total_outstanding_d, currency), step=money_step,
                              min="0", cls="form-input", id="bulk-pay-amount",
                              oninput="celerpUpdateBulkAlloc()"), cls="form-group"),
                    Div(Label(t("th.date"), cls="form-label"),
                        Input(type="date", name="payment_date", value=today, cls="form-input"), cls="form-group"),
                    Div(Label(t("label.method"), cls="form-label"),
                        Select(*_methods, name="method", cls="form-input"), cls="form-group"),
                    Div(Label(t("label.bank_account"), cls="form-label"),
                        Select(*_bank_opts, name="bank_account", cls="form-input"), cls="form-group"),
                    Div(Label(t("label.reference"), cls="form-label"),
                        Input(type="text", name="reference", cls="form-input"), cls="form-group"),
                    cls="form-row",
                ),
                Div(
                    Button(t("btn.save_payment"), type="submit", cls="btn btn--primary"),
                    Button(t("btn.cancel"), type="button", cls="btn btn--ghost",
                           onclick="docBulkPayCancel()"),
                    cls="form-actions",
                ),
                hx_post="/docs/bulk-payment", hx_swap="none", cls="form-card",
            ),
            Script("""
(function () {
    const cfg = JSON.parse(document.currentScript.dataset.cfg);
    window.celerpUpdateBulkAlloc = function () {
        const amount = parseFloat(document.getElementById('bulk-pay-amount')?.value || 0);
        let remaining = amount;
        document.querySelectorAll('#bulk-alloc-table tbody tr').forEach(row => {
            const outstanding = parseFloat(row.dataset.outstanding || 0);
            const alloc = Math.min(remaining, outstanding);
            remaining = Math.max(0, remaining - alloc);
            row.querySelector('.alloc-amount').textContent = alloc > 0 ? cfg.symbol + alloc.toFixed(cfg.dp) : '--';
        });
    };
    celerpUpdateBulkAlloc();
})();
""", data_cfg=js_value({"symbol": str(currency_symbol(currency)), "dp": money_dp})),
            id="bulk-payment-panel",
            cls="bulk-payment-panel",
        )
        return panel

    @app.get("/docs/return-product-options")
    async def doc_return_product_options(request: Request):
        """The products a customer return can bring back, for the receive box's product picker:
        option fragments for the typed text, one per SKU, empty for no text."""
        from starlette.responses import Response as _R
        token = _token(request)
        q = request.query_params.get("q", "").strip()
        if not token or not q:
            return _R(status_code=200, content="")
        try:
            found = (await api.list_items(token, {"q": q, "limit": 20}))["items"]
        except APIError:
            found = []
        skus: dict[str, str] = {}
        for item in found:
            if item.get("sku") and str(item.get("status") or "").lower() != "draft":
                skus.setdefault(item["sku"], item.get("name") or "")
        options = [Div(f"{sku} - {name}" if name else sku, cls="combobox-option", data_value=sku)
                   for sku, name in skus.items()]
        options.append(Div(t("msg.no_results"), cls="combobox-option combobox-option--empty",
                           style="display:none" if skus else ""))
        return html_response(tuple(options))

    @app.get("/docs/{entity_id}")
    async def doc_detail(request: Request, entity_id: str):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        from ui.routes.settings import _check_permission
        denied = await _check_permission(request, "view_documents", page_view=True)
        if denied:
            return denied
        try:
            doc = await api.get_doc(token, entity_id)
        except APIError as e:
            if e.status != 404:
                raise
            # A missing document is final: the app's own page says so and leads back to the list.
            from ui.components.files import files_error_block
            return await base_shell(
                breadcrumbs([(t("nav.dashboard"), "/dashboard")]),
                files_error_block((t("documents.document_not_found"), " ",
                                   A(t("documents.back_to_documents"), href="/docs")), 404),
                title=page_title("nav.invoices"), nav_active=_doc_nav_key("invoice"), request=request,
            )
        if doc.get("doc_type") in ("subscription_invoice", "subscription_po"):
            # The next bill date its own page shows, read from its periods; without the
            # subscriptions module, the date an agreement not yet on a schedule still stores.
            try:
                doc["next_bill_date"] = (await api.get_subscription_periods(token, entity_id)).get("next_bill_date")
            except APIError as e:
                api.raise_if_signed_out(e)
                doc["next_bill_date"] = doc.get("next_run_date")

        # Inject company fields so "My company info" box is populated
        doc = await _merge_company_letterhead(token, doc)

        # Resolve the live contact once, then use the same key-presence fallback
        # policy as print/PDF/share. Stored document snapshots, including explicit
        # blanks, always win; the address list is retained separately for editing.
        cid = doc.get("contact_id")
        contact_shipping_addresses: list[dict] = []
        if cid:
            try:
                _resolved_contact = await api.get_contact(token, cid)
                doc = prepare_document_output(doc, contact=_resolved_contact)
                contact_shipping_addresses = _shipping_addresses(_resolved_contact)
            except Exception:
                pass

        # Fetch locations for receive-goods dropdown (PO + consignment_in) + company address picker
        locations: list[dict] = []
        doc_type = doc.get("doc_type", "")
        company_locations: list[dict] = []
        try:
            loc_resp = await api.get_locations(token)
            _all_locs = loc_resp.get("items") or loc_resp.get("locations") or (loc_resp if isinstance(loc_resp, list) else [])
            if not isinstance(_all_locs, list):
                _all_locs = []
            locations = _all_locs if doc_type in ("purchase_order", "consignment_in", "bill") else []
            company_locations = _all_locs
        except Exception:
            locations = []

        item_categories: dict[str, str] = {}
        chart_accounts: list[dict] = []
        if doc_type in ("purchase_order", "bill", "consignment_in"):
            try:
                _keys = await api.list_item_categories(token)
                _names = await api.get_category_display_names(token)
                item_categories = dict(sorted(((k, category_label(k, _names.get(k))) for k in _keys),
                                              key=lambda kv: kv[1].lower()))
            except Exception:
                item_categories = {}
            try:
                chart_accounts = (await api.get_chart(token)).get("items", [])
            except Exception:
                chart_accounts = []
            company_locations = []
        elif doc.get("payments"):
            # The payments table names each payment's account (a bank, or the account a
            # withholding or starting balance settled from) by code and name.
            try:
                chart_accounts = (await api.get_chart(token)).get("items", [])
            except Exception:
                chart_accounts = []

        # History loaded lazily via HTMX GET {_base}/history
        ledger: list[dict] = []

        doc_ref = doc.get("ref_id") or doc.get("doc_number") or doc.get("ref") or doc.get("external_id") or t("th.document")
        status = doc.get("status", "draft")

        # Fetch price lists for price list dropdown on doc detail
        price_lists: list[dict] = []
        try:
            price_lists = await api.get_price_lists(token)
        except Exception:
            pass
        # Fetch T&C templates for dropdown on doc detail
        tc_templates: list[dict] = []
        try:
            tc_templates = await api.get_terms_conditions(token)
        except Exception:
            pass
        _co = await _get_company(token)
        tz: str = _co.get("timezone") or "UTC"
        company_currency: str = _co.get("currency") or "USD"
        _ident_mode = _ident_mode_from(_co)
        _co_settings: dict = _co.get("settings") or {}
        _co_connectors: set[str] = set()
        try:
            _co_connectors = await doc_detail_connectors(_co)
        except Exception:
            pass
        company_taxes: list[dict] = []
        line_tax_component: str | None = None
        try:
            company_taxes = await api.get_document_taxes(token, doc_type, tax_day(doc))
            line_tax_component = await api.get_line_tax_component(token, doc.get("contact_id"), doc_type)
        except Exception:
            pass
        # Fetch bank accounts for payment section
        bank_accounts: list[dict] = []
        if doc_type in ("invoice", "bill", "credit_note", "debit_note"):
            try:
                ba_resp = await api.get_bank_accounts(token)
                bank_accounts = ba_resp.get("items", []) if isinstance(ba_resp, dict) else ba_resp
                if not isinstance(bank_accounts, list):
                    bank_accounts = []
            except Exception:
                pass
        # The contact's documents a credit note can be applied to; _payment_section keeps the open ones.
        note_targets: list[dict] = []
        if doc_type in _NOTE_TARGETS and doc.get("contact_id") and doc.get("status") not in ("draft", "void"):
            try:
                note_targets = await _credit_target_options(token, doc)
            except APIError as e:
                api.raise_if_signed_out(e)
                note_targets = []
        # The invoice or bill a credit or debit note was raised against, named and linked in its header.
        original: dict | None = None
        if doc.get("original_doc_id"):
            try:
                original = await api.get_doc(token, doc["original_doc_id"])
            except APIError as e:
                api.raise_if_signed_out(e)
                original = None
        # Fetch notes for doc (first-class entities)
        doc_notes: list[dict] = []
        try:
            doc_notes = await api.list_doc_notes(token, entity_id)
        except Exception:
            pass
        # Relay binding drives Send/Share visibility (gateway_token_set), and the
        # quota line reads email usage from the same status call.
        _token_bound: bool = False
        _relay_error: bool = False
        _share_active: bool = False
        _email_used: int = 0
        _email_quota: int = 0
        _email_resets_on: str | None = None
        try:
            _relay_status = await api.get_relay_status(token)
            _email_used = int(_relay_status.get("email_used") or 0)
            _email_quota = int(_relay_status.get("email_quota") or 0)
            _email_resets_on = _relay_status.get("email_resets_on")
            # Share needs a relay-bound instance that can mint a link. A paid
            # instance serves it from its own public URL; a free relay-bound
            # instance mints a share.celerp.com envelope on demand. Only a
            # self-hosted instance with no relay token can never mint, so it
            # stays hidden. The offline case surfaces the online-only note, it
            # does not hide the panel (GDR 2e). A credential the relay has
            # refused (_relay_rejected) is the one carve-out: the token exists
            # locally but cannot send, so the page treats it as unbound and
            # says why.
            _relay_error = _relay_rejected(_relay_status)
            _token_bound = bool(_relay_status.get("gateway_token_set")) and not _relay_error
        except Exception:
            pass
        _payments_on: bool = False
        if _token_bound:
            try:
                _share_active = bool((await api.get_share_state(token, entity_id)).get("active"))
            except Exception:
                pass
            if doc_type in ("invoice", "proforma"):
                try:
                    _payments_on = await api.get_payments_enabled(token)
                except Exception:
                    pass
        type_label = _doc_singular_label(doc_type)
        section_label = _doc_section_label(doc_type)
        section_url = _doc_section_url(doc_type)
        back_url = _doc_section_url(doc_type)
        # Bulk-fetch inventory statuses for fulfillable doc types to show status column
        item_status_map: dict[str, str] = {}
        # eid -> (doc_entity_id, doc_number) of the document causing the status, so the
        # badge can read STATUS: DOC-NUMBER like the inventory page. Parallel to
        # item_status_map because six sites consume that one as plain strings.
        item_status_doc_map: dict[str, tuple[str, str]] = {}
        # Per-line item meta (sell_by / weight / pieces / allow_splitting) drives the
        # invoice PCS+WEIGHT editability; needed on drafts too, so fetch for invoices
        # regardless of status.
        item_meta_map: dict[str, dict] = {}
        # Outbound docs show the item-status column on drafts too (the user picks lines
        # while drafting); inbound docs only after receiving starts - draft lines have
        # no received items yet.
        _need_status = (doc_type in _FULFILLABLE_DOC_TYPES) or (
            doc_type in ("bill", "consignment_in") and status not in ("draft",)
        )
        # Showing barcodes also needs the items (legacy lines predate barcode stamping).
        # Every other document fetches them only for statuses, so a deleted item's line
        # reads "[Deleted]" next to its SKU.
        _need_meta = _need_status or doc_type in _INVOICE_LAYOUT_DOC_TYPES or _ident_mode != "sku"
        try:
            _line_eids = list(dict.fromkeys(
                li.get("entity_id") or li.get("item_id") or ""
                for li in doc.get("line_items", [])
                if li.get("entity_id") or li.get("item_id")
            ))
            if _line_eids:
                # Classify each item's sell_by unit (weight/pieces) so the row can tell
                # whether quantity already IS the pieces/weight measure (then it's locked).
                _unit_map = {}
                if _need_meta:
                    try:
                        _unit_map = build_unit_map(await api.get_units(token))
                    except Exception:
                        pass
                # ONE bulk metadata call for every line, replacing the former per-line fan-out.
                _items_by_eid = await api.get_items_metadata(token, _line_eids)
                for eid, item in _items_by_eid.items():
                    if not item:
                        continue
                    if item.get("status"):
                        item_status_map[eid] = item["status"]
                        if _sdoc := _status_doc(item):
                            item_status_doc_map[eid] = _sdoc
                    if _need_meta:
                        item_meta_map[eid] = item_measure_meta(item, _unit_map)
                if _ident_mode != "sku":
                    # Lines saved before barcodes were stamped: fill from the catalog item.
                    for _li in doc.get("line_items", []):
                        _it = _items_by_eid.get(_li.get("entity_id") or _li.get("item_id") or "")
                        if _it:
                            identifier_backfill(_li, _it)
        except Exception:
            pass
        # A live memo's Invoice selected offers the drafts of its customer in its currency.
        draw_targets: list[tuple[str, str]] = []
        if doc_type == "memo" and status in MEMO_DRAW_STATUSES and doc.get("contact_id"):
            try:
                drafts = await api.list_docs(token, {"doc_type": "invoice", "status": "draft", "limit": 200,
                                                     "contact_id": doc["contact_id"], "currency": doc.get("currency") or ""})
                draw_targets = [(d.get("entity_id") or d.get("id"), d.get("ref_id") or d.get("doc_number") or "--")
                                for d in drafts.get("items") or []]
            except APIError as e:
                if e.status == 401:
                    raise
        # Draft PO: grey qty placeholder per blank line = velocity suggestion in purchase units.
        line_suggestions: dict[str, str] = {}
        if doc_type == "purchase_order" and status == "draft":
            line_suggestions = await _po_line_suggestions(token, doc)
        doc_funds = await _doc_funds(token, doc, _co_settings)
        column_prefs = await api.column_layouts(token)
        void_event = await _void_event(token, entity_id) if status == "void" else None
        return await base_shell(
            breadcrumbs([(t("nav.dashboard"), "/dashboard"), (section_label, section_url), (f"{type_label} {doc_ref}", None)]),
            page_header(Span(f"{type_label} {doc_ref}", " ",
                             status_chip(doc_type, status, is_overdue_document(doc, business_today(tz).isoformat())))),
            _doc_detail(doc, locations=locations, ledger=ledger, price_lists=price_lists, tc_templates=tc_templates, tz=tz, company_taxes=company_taxes, line_tax_component=line_tax_component, bank_accounts=bank_accounts, company_locations=company_locations, role=_get_role(request), settings=_co_settings, connected_connectors=_co_connectors, item_categories=item_categories, notes=doc_notes, company_currency=company_currency, free_send_offer=(False if _token_bound else _free_send_offer(token)), email_used=_email_used, email_quota=_email_quota, email_resets_on=_email_resets_on, share_enabled=_token_bound, share_active=_share_active, payments_on=_payments_on, item_status_map=item_status_map, item_status_doc_map=item_status_doc_map, item_meta_map=item_meta_map, chart_accounts=chart_accounts, contact_shipping_addresses=contact_shipping_addresses, line_suggestions=line_suggestions, line_identifier_mode=_ident_mode, relay_error=_relay_error, note_targets=note_targets, original=original, draw_targets=draw_targets, funds=doc_funds, void_event=void_event, column_prefs=column_prefs,
                        fund_open=await _doc_fund_open(token, doc, _co_settings)),
            title=f"{type_label} {doc_ref} - Celerp",
            nav_active=_doc_nav_key(doc_type),
            request=request,
        )

    @app.get("/docs/{entity_id}/credit-target-options")
    async def credit_target_options_route(request: Request, entity_id: str, q: str = ""):
        token = _token(request)
        if not token:
            return Div(t("error.session_expired"), cls="combobox-option combobox-option--empty")
        try:
            note = await api.get_doc(token, entity_id)
            choices = _note_target_options(note, await _credit_target_options(token, note, q))
        except APIError as exc:
            return Div(error_message(exc), cls="combobox-option combobox-option--empty")
        currency = str(note.get("currency") or "USD")
        remaining = round_money(outstanding_balance(note) or 0, currency)
        options = [Div(label, cls="combobox-option", data_value=eid,
                       data_amount=f"{min(owed, remaining):.{currency_dp(currency)}f}")
                   for eid, label, owed in choices]
        if not options:
            options = [Div(t("msg.no_results"), cls="combobox-option combobox-option--empty")]
        return Div(*options)

    @app.get("/docs/{entity_id}/field/{field}/display")
    async def doc_field_display(request: Request, entity_id: str, field: str):
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        try:
            doc = await api.get_doc(token, entity_id)
        except APIError as e:
            return P(error_message(e), cls="cell-error")
        # Resolve contact fields to display names
        if field in ("contact_id", "commission_contact_id"):
            display_value = _resolve_contact_display(doc, field)
        elif field == "contact_company_name":
            display_value = doc.get("contact_company_name")
        else:
            display_value = doc.get(field)
        return _doc_display_cell(entity_id, field, display_value)

    async def _set_memo_rate(token: str, entity_id: str, memo: dict, value: str, form):
        """Set an issued memo's tax rate from its Rate cell, confirming the preview on screen, and
        redraw every figure of the page that comes from its money, with a notice of the tax before
        and after that stays until closed."""
        from starlette.responses import Response as _R
        try:
            rate = api.typed_amount(value)
        except APIError as e:
            return P(error_message(e), cls="cell-error")
        except ValueError:
            return P(t("documents.enter_a_number"), cls="cell-error")
        try:
            result = await api.set_memo_tax_rate(
                token, entity_id, rate, confirmed_binding(form, t("documents.memo_rate_wait_for_preview")),
                required_operation_key(form))
        except ValueError as exc:
            return P(str(exc), cls="cell-error")
        except APIError as e:
            if e.status == 401:
                raise
            return P(error_message(e), cls="cell-error")
        currency = memo.get("currency") or "USD"
        notice = t("documents.memo_tax_rate_set", memo=memo.get("ref_id") or memo.get("doc_number") or "",
                   rate=f"{rate:g}", old=fmt_money(result.get("previous_tax") or 0, currency),
                   new=fmt_money(result.get("tax") or 0, currency))
        return _R("", status_code=200, headers={
            "HX-Reswap": "none",
            **toast_header(notice, "success", persist=True, celerpListVersion={"version": result.get("version")},
                           **doc_money_redraw())})

    @app.post("/docs/{entity_id}/tax-rate/preview")
    async def memo_tax_rate_preview(request: Request, entity_id: str):
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        form = await request.form()
        currency = str(form.get("currency") or "") or "USD"
        try:
            result = await api.memo_tax_rate_preview(token, entity_id, api.typed_amount(str(form.get("value") or "")))
        except APIError as e:
            if e.status == 401:
                raise
            return Span(error_message(e), cls="cell-error")
        except ValueError:
            return Span("")
        return Span(f"{t('doc.tax')} {fmt_money(result.get('tax') or 0, currency)}  "
                    f"{t('doc.total')} {fmt_money(result.get('total') or 0, currency)}",
                    *binding_input(result), cls="text-muted")

    @app.get("/docs/{entity_id}/field/{field}/edit")
    async def doc_field_edit(request: Request, entity_id: str, field: str):
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        company = await api.get_company(token)
        _settings = company.get("settings") or {}
        if not role_has_permission(_settings, _get_role(request), "edit_documents"):
            # Without the edit permission, return the display state instead of an
            # input (a role granted the write in the matrix keeps its input).
            return await doc_field_display(request, entity_id, field)
        try:
            doc = await api.get_doc(token, entity_id)
        except APIError as e:
            return P(error_message(e), cls="cell-error")
        value = str(doc.get(field, "") or "")

        restore_url = f"/docs/{entity_id}/field/{field}/display"
        cell = {"url": restore_url, "target": ".editable-cell"}
        esc_js = call("celerpCellKey", THIS, EVENT, cell)
        key_js = call("celerpCellKey", THIS, EVENT, {**cell, "enter": "blur"})
        blur_restore = call("celerpCellBlur", THIS, cell)
        blur_empty = call("celerpCellBlur", THIS, {**cell, "when": "empty"})
        if field == "tax_rate" and _memo_rate_open(doc):
            # Setting a memo's rate cannot be undone, so it waits for Save (never on blur), shows
            # the tax and total it gives first, and saves only the rate whose preview is on screen.
            return Form(
                Input(type="number", name="value", step="any", min="0", cls="cell-input", autofocus=True,
                      onkeydown=esc_js),
                Input(type="hidden", name="currency", value=doc.get("currency") or ""),
                operation_key_input(),
                Button(t("btn.save"), type="submit", cls="btn btn--primary btn--sm", disabled=True),
                Span(cls="memo-rate-preview", hx_post=f"/docs/{entity_id}/tax-rate/preview",
                     hx_trigger="input delay:400ms from:closest form", hx_include="closest form", **PREVIEW_ATTRS),
                cls="editable-cell", hx_patch=f"/docs/{entity_id}/field/{field}",
                hx_target="this", hx_swap="outerHTML",
                # The preview swaps its own answer into its span; the form's swap is Save's alone.
                hx_disinherit="hx-swap hx-target", **CONFIRMS_PREVIEW,
            )
        if field == "company_address":
            # Re-editing the From address must re-open the location picker (the same control shown on
            # initial render), not a bare text box - otherwise the user can't switch back to a saved
            # location address once they've picked one. Fall through to free-text only when no location
            # has a usable address.
            try:
                _loc_resp = await api.get_locations(token)
                _all_locs = _loc_resp.get("items") or _loc_resp.get("locations") or (_loc_resp if isinstance(_loc_resp, list) else [])
            except Exception:
                _all_locs = []
            if isinstance(_all_locs, list) and any(unwrap_address(l.get("address")) for l in _all_locs):
                return _company_address_picker(entity_id, value, _all_locs)
            # else: no usable location addresses -> fall through to the plain text input below.
        if field == "contact_shipping_address":
            # Once issued, Ship To shows as a click-to-edit value; editing it opens the same picker
            # a draft shows (company locations on purchasing documents, the contact's addresses
            # on sales documents).
            try:
                if doc.get("doc_type") in ("purchase_order", "consignment_in", "bill"):
                    _loc_resp = await api.get_locations(token)
                    _locs = _loc_resp.get("items") or _loc_resp.get("locations") or (_loc_resp if isinstance(_loc_resp, list) else [])
                    if isinstance(_locs, list) and _locs:
                        return _ship_to_picker(entity_id, value, _locs)
                elif doc.get("contact_id"):
                    return _contact_ship_to_picker(
                        entity_id, value, _shipping_addresses(await api.get_contact(token, doc["contact_id"])),
                        doc["contact_id"])
            except APIError:
                pass
        if field == "status":
            # Status is a state-machine field; transitions happen via lifecycle buttons only.
            # Return a non-editable display to block direct manipulation via URL.
            return _doc_display_cell(entity_id, "status", value)
        elif field == "currency":
            # Currency is immutable after creation - show read-only display
            return _doc_display_cell(entity_id, "currency", value)
        elif field == "conversion_rate":
            # Editable on draft only; locked after finalization
            doc_status = doc.get("status", "draft")
            if doc_status != "draft":
                return _doc_display_cell(entity_id, "conversion_rate", value)
            input_el = Input(
                type="number", name="value", value=value, step="any", min="0",
                hx_patch=f"/docs/{entity_id}/field/{field}",
                hx_target="closest .editable-cell", hx_swap="outerHTML",
                hx_trigger="blur delay:200ms", cls="cell-input", autofocus=True,
                onkeydown=key_js,
                onblur=blur_empty,
                oninput="this.dataset.dirty='1'",
                data_orig=value,
                placeholder=t("documents.eg_amount"),
            )
        elif field == "purchase_kind":
            opts = ["inventory", "expense", "asset"]
            input_el = Select(
                *[Option(t("documents.purchase_kind_" + o), value=o, selected=(o == value)) for o in opts],
                name="value",
                hx_patch=f"/docs/{entity_id}/field/{field}",
                hx_target="closest .editable-cell", hx_swap="outerHTML",
                hx_trigger="change", cls="cell-input cell-input--select", autofocus=True,
                onkeydown=esc_js, onblur=blur_restore,
            )
        elif field in ("issue_date", "due_date", "valid_until"):
            display_value = value[:10] if value else ""
            if not display_value and field == "issue_date":
                display_value = business_today(company.get("timezone")).isoformat()
            # Constrain pickers to prevent inverted issue/due date.
            # issue_date max = due_date (if set); due_date min = issue_date (if set).
            date_min = ""
            date_max = ""
            if field == "due_date":
                date_min = (doc.get("issue_date") or "")[:10]
            elif field == "issue_date":
                date_max = (doc.get("due_date") or "")[:10]
            input_el = Input(
                type="date", name="value", value=display_value,
                hx_patch=f"/docs/{entity_id}/field/{field}",
                hx_target="closest .editable-cell", hx_swap="outerHTML",
                hx_trigger="blur delay:200ms", cls="cell-input", autofocus=True,
                onkeydown=key_js,
                onblur=blur_empty,
                oninput="this.dataset.dirty='1'",
                data_orig=value,
                **({} if not date_min else {"min": date_min}),
                **({} if not date_max else {"max": date_max}),
            )
        elif field == "price_list":
            # Searchable dropdown of company price lists
            try:
                price_lists = await api.get_price_lists(token)
            except APIError:
                price_lists = []
            pl_names = [pl.get("name", "") for pl in price_lists]
            input_el = Select(
                Option(t("doc._default"), value=""),
                *[Option(name, value=name, selected=(name == value)) for name in pl_names],
                name="value",
                hx_patch=f"/docs/{entity_id}/field/{field}",
                hx_target="closest .editable-cell", hx_swap="outerHTML",
                hx_trigger="change",
                cls="cell-input cell-input--select", autofocus=True,
                onkeydown=esc_js,
            )
        elif field in ("contact_id", "commission_contact_id", "contact_company_name"):
            # Commission agents are always vendors; the party is a vendor on purchase-side
            # documents and a customer everywhere else.
            is_vendor = field == "commission_contact_id" or doc.get("doc_type", "") in SUPPLIER_DOC_TYPES
            input_el = await _contact_picker(
                token, resource="doc", entity_id=entity_id, field=field,
                value=value if field == "commission_contact_id" else str(doc.get("contact_id") or ""),
                contact_type="vendor" if is_vendor else "customer",
            )
        elif field in ("contact_billing_address", "contact_shipping_address"):
            # Address dropdown from contact's saved addresses
            addr_type = "billing" if field == "contact_billing_address" else "shipping"
            contact_id = doc.get("contact_id") or ""
            addr_opts: list[tuple[str, str]] = []
            if contact_id:
                try:
                    contact = await api.get_contact(token, contact_id)
                    addresses = contact.get("addresses") or []
                    typed = [a for a in addresses if a.get("address_type") == addr_type]
                    for a in typed:
                        label = a.get("label") or a.get("line1") or a.get("street") or str(a)
                        addr_str = a.get("full_address") or a.get("address") or label
                        addr_opts.append((addr_str, addr_str))
                    # Only use top-level field if no typed addresses found
                    if not typed:
                        top_addr = contact.get(f"{addr_type}_address") or ""
                        if top_addr:
                            addr_opts.append((top_addr, top_addr))
                except Exception:
                    pass
            if not addr_opts:
                # Fall back to plain text input if no addresses available
                input_el = Input(
                    type="text", name="value", value=value,
                    hx_patch=f"/docs/{entity_id}/field/{field}",
                    hx_target="closest .editable-cell", hx_swap="outerHTML",
                    hx_trigger="blur delay:200ms", cls="cell-input", autofocus=True,
                    onkeydown=key_js,
                    oninput="this.dataset.dirty='1'",
                )
            else:
                auto_select = len(addr_opts) == 1 and not value
                input_el = Select(
                    Option(t("documents.select_address"), value="", selected=not value and not auto_select),
                    *[Option(lbl, value=val, selected=(val == value) or (auto_select and i == 0)) for i, (val, lbl) in enumerate(addr_opts)],
                    name="value",
                    hx_patch=f"/docs/{entity_id}/field/{field}",
                    hx_target="closest .editable-cell", hx_swap="outerHTML",
                    hx_trigger="change" + (", load" if auto_select else ""), cls="cell-input cell-input--select", autofocus=True,
                    onkeydown=esc_js, onblur=blur_restore,
                )
        else:
            input_el = Input(
                type="text", name="value", value=value,
                hx_patch=f"/docs/{entity_id}/field/{field}",
                hx_target="closest .editable-cell", hx_swap="outerHTML",
                hx_trigger="blur delay:200ms", cls="cell-input", autofocus=True,
                onkeydown=key_js,
                onblur=blur_empty,
                oninput="this.dataset.dirty='1'",
                data_orig=value,
            )
        return Div(input_el, cls="editable-cell editable-cell--editing")

    @app.patch("/docs/{entity_id}/field/{field}")
    async def doc_field_patch(request: Request, entity_id: str, field: str):
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        form = await request.form()
        value = str(form.get("value", ""))
        if value == "__new__":
            from starlette.responses import Response as _R
            # Route to vendors page for vendor doc types and commission contacts
            try:
                doc = await api.get_doc(token, entity_id)
                is_vendor_context = field == "commission_contact_id" or doc.get("doc_type") in SUPPLIER_DOC_TYPES
            except APIError as e:
                api.raise_if_signed_out(e)
                is_vendor_context = field == "commission_contact_id"
            target = "/contacts/vendors" if is_vendor_context else "/contacts/customers"
            return _R("", status_code=204, headers={"HX-Redirect": target})
        if field == "tax_rate":
            try:
                doc = await api.get_doc(token, entity_id)
            except APIError as e:
                api.raise_if_signed_out(e)
                return P(error_message(e), cls="cell-error")
            if _memo_rate_open(doc):
                return await _set_memo_rate(token, entity_id, doc, value, form)
        if field == "shipping_taxes":
            return await _set_shipping_taxes(token, entity_id, value)
        try:
            patch = {field: value == "true"} if field == "prices_include_tax" else {field: value}
            # A contact change sends only the contact: the backend copies its details, terms,
            # currency and prices onto the document in the same save.
            expected_version = _form_version(form) if field == "contact_id" else None
            # Auto-calculate due_date when payment_terms changes
            if field == "payment_terms" and value:
                try:
                    doc_pre = await api.get_doc(token, entity_id)
                    terms_list = await api.get_payment_terms(token)
                    new_due = due_date_for_terms(doc_pre.get("issue_date"), value, terms_list)
                    if new_due:
                        patch["due_date"] = new_due
                except APIError as e:
                    api.raise_if_signed_out(e)
                    pass
            # Auto-populate terms_text when terms_template changes
            elif field == "terms_template" and value:
                try:
                    tc_templates = await api.get_terms_conditions(token)
                    tmpl = next((tc for tc in tc_templates if tc.get("name") == value), None)
                    if tmpl:
                        patch["terms_text"] = tmpl.get("text", "")
                except (APIError, Exception) as e:
                    if isinstance(e, APIError):
                        api.raise_if_signed_out(e)
                    pass
            # Resolve commission contact name for display
            elif field == "commission_contact_id" and value:
                try:
                    contact = await api.get_contact(token, value)
                    name = contact.get("name") or contact.get("display_name")
                    if name:
                        patch["commission_contact_name"] = name
                except APIError as e:
                    api.raise_if_signed_out(e)
                    pass
            # A price-list change is one domain operation: the backend repricer updates
            # the header and the lines atomically.
            new_pl = patch.pop("price_list", None)
            # ref_id edits go through /renumber (works on finalized docs; patch_doc rejects them)
            if field == "ref_id":
                await api.renumber_doc(token, entity_id, value)
            elif patch:
                await api.patch_doc(token, entity_id, patch, expected_version=expected_version)
            if new_pl:
                version = (await api.get_doc(token, entity_id)).get("version")
                if version is None:
                    raise APIError(409, t("documents.reprice_version_unknown"))
                await api.reprice_doc(token, entity_id, new_pl, int(version))
            doc = await api.get_doc(token, entity_id)
        except APIError as e:
            return _action_error(e)
        # Contact, price_list, prices_include_tax (every line's tax) or terms_template changes affect
        # multiple sections - full page refresh, on the page the record is edited on (an agreement's
        # own page holds its schedule).
        if field in ("contact_id", "price_list", "prices_include_tax", "terms_template"):
            from starlette.responses import Response as _R
            page = "subscriptions" if doc.get("doc_type") in TEMPLATE_DOC_TYPES else "docs"
            return _R("", status_code=204, headers={"HX-Redirect": f"/{page}/{entity_id}"})
        # Resolve contact fields to display names
        if field in ("contact_id", "commission_contact_id"):
            display_value = _resolve_contact_display(doc, field)
        else:
            display_value = doc.get(field)
        from starlette.responses import Response as _R
        return html_response(_doc_display_cell(entity_id, field, display_value), headers={"HX-Trigger": _json.dumps({
                "celerpListVersion": {"version": doc.get("version")},
                **(doc_money_redraw() if field in DOC_MONEY_FIELDS else {}),
            })})

    async def _set_shipping_taxes(token: str, entity_id: str, value: str):
        """Save the shipping's tax picked in the totals: a code id (the API builds the tax from
        the code on the document's day) or "" for No Tax. The stored taxes shown as one option
        are kept as they are. The page then redraws its money figures."""
        if value != "|stored":
            try:
                await api.patch_doc(token, entity_id, {"shipping_taxes": [{"code_id": value}] if value else []})
            except APIError as e:
                # The redraw puts the stored choice back beside the refusal.
                return _action_error(e, **doc_money_redraw())
        from starlette.responses import Response as _R
        return _R("", status_code=204, headers={"HX-Trigger": _json.dumps(doc_money_redraw())})

    # Line-item fields editable on finalized docs (description, account_code)
    _LI_FINALIZED_EDITABLE = {"description", "account_code"}

    @app.get("/docs/{entity_id}/line/{li_index}/field/{field}/edit")
    async def doc_li_field_edit(request: Request, entity_id: str, li_index: str, field: str):
        if field not in _LI_FINALIZED_EDITABLE:
            return P(t("documents.err_finalized_field_locked"), cls="cell-error")
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        _settings = (await api.get_company(token)).get("settings") or {}
        if not role_has_permission(_settings, _get_role(request), "edit_documents"):
            return await doc_li_field_display(request, entity_id, li_index, field)
        try:
            doc = await api.get_doc(token, entity_id)
            line_items = doc.get("line_items") or []
            idx = int(li_index)
            li = line_items[idx] if 0 <= idx < len(line_items) else {}
        except Exception:
            return P(t("settings.error"), cls="cell-error")
        current = li.get(field) or ""
        restore_url = f"/docs/{entity_id}/line/{li_index}/field/{field}/display"
        cell_id = f"li-{li_index}-{field}"
        patch_attrs = dict(
            hx_patch=f"/docs/{entity_id}/line/{li_index}/field/{field}",
            hx_target=f"#{cell_id}",
            hx_swap="outerHTML",
        )
        esc_js = call("celerpCellKey", THIS, EVENT, {"url": restore_url, "target": f"#{cell_id}"})
        if field == "account_code":
            try:
                acct_resp = await api.get_chart(token)
                accts = acct_resp.get("items", [])
            except Exception:
                accts = []
            acct_opts = [(a.get("code", ""), account_label(a)) for a in accts if a.get("code")]
            input_el = Div(
                searchable_select(
                    name="value",
                    options=acct_opts,
                    value=current,
                    placeholder=t("documents.line_account_default"),
                    cls_extra="cell-input",
                    allow_custom=True,
                    hx_trigger="change",
                    **patch_attrs,
                ),
                onkeydown=esc_js,
                style="width:100%",
            )
        else:
            input_el = Input(
                type="text", name="value", value=current, cls="cell-input",
                hx_trigger="blur, keydown[key=='Enter']",
                onkeydown=esc_js,
                autofocus=True,
                **patch_attrs,
            )
        return Div(input_el, id=cell_id, cls="editable-cell editable-cell--editing")

    @app.get("/docs/{entity_id}/line/{li_index}/field/{field}/display")
    async def doc_li_field_display(request: Request, entity_id: str, li_index: str, field: str):
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        try:
            doc = await api.get_doc(token, entity_id)
            line_items = doc.get("line_items") or []
            idx = int(li_index)
            li = line_items[idx] if 0 <= idx < len(line_items) else {}
        except Exception:
            return P(t("settings.error"), cls="cell-error")
        return _li_field_display_cell(entity_id, li_index, field, li.get(field) or "")

    @app.patch("/docs/{entity_id}/line/{li_index}/field/{field}")
    async def doc_li_field_patch(request: Request, entity_id: str, li_index: str, field: str):
        if field not in _LI_FINALIZED_EDITABLE:
            return _action_error(t("documents.err_finalized_field_locked"))
        token = _token(request)
        if not token:
            return _action_error(t("error.session_expired"))
        form = await request.form()
        value = str(form.get("value", ""))
        try:
            doc = await api.get_doc(token, entity_id)
            line_items = list(doc.get("line_items") or [])
            idx = int(li_index)
            if not (0 <= idx < len(line_items)):
                return _action_error(t("documents.line_item_not_found"))
            line_items[idx] = {**line_items[idx], field: value}
            await api.patch_doc(token, entity_id, {"line_items": line_items}, expected_version=doc.get("version"))
        except APIError as e:
            return _action_error(e)
        display_value = value
        if field == "account_code" and value:
            try:
                acct_resp = await api.get_chart(token)
                accts = acct_resp.get("items", [])
                acct_map = {a.get("code", ""): account_label(a) for a in accts if a.get("code")}
                display_value = acct_map.get(value) or value
            except Exception:
                pass
        return _li_field_display_cell(entity_id, li_index, field, display_value)

    async def _fund_view(request: Request, entity_id: str) -> FundView | FT:
        """The fund controls' view of a document, or the reason there is none as a cell error."""
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        try:
            settings = (await api.get_company(token)).get("settings") or {}
            doc = await api.get_doc(token, entity_id)
            funds = await _doc_funds(token, doc, settings)
        except APIError as e:
            return P(error_message(e), cls="cell-error")
        if funds is None:
            return P(t("fund.not_enabled"), cls="cell-error")
        return FundView.of(doc, funds, settings, _get_role(request))

    @app.get("/docs/{entity_id}/funds/{target}")
    async def doc_fund_display(request: Request, entity_id: str, target: str):
        view = await _fund_view(request, entity_id)
        return fund_save_answer(view, target)[0] if isinstance(view, FundView) else view

    @app.get("/docs/{entity_id}/funds/{target}/edit")
    async def doc_fund_edit(request: Request, entity_id: str, target: str):
        view = await _fund_view(request, entity_id)
        if not isinstance(view, FundView):
            return view
        return fund_editor(view, target) if view.editable or view.changes else fund_save_answer(view, target)[0]

    @app.post("/docs/{entity_id}/funds")
    async def doc_fund_save(request: Request, entity_id: str):
        """Save a fund choice: the document's, one line's, or Set all outside lines. A refusal
        keeps the selection beside its reason; a save answers with every fund control again."""
        view = await _fund_view(request, entity_id)
        if not isinstance(view, FundView):
            return view
        form = await request.form()
        target, value = str(form.get("target") or ""), str(form.get("value") or "")
        choice = {FUND_DOCUMENT: {"document": value or None}, FUND_ALL: {"all": value or None}}.get(
            target, {"lines": {target: value or None}})
        try:
            result = await api.choose_doc_funds(token := _token(request), entity_id,
                                                {"expected_version": _form_version(form), **choice})
            doc = await api.get_doc(token, entity_id)
        except APIError as e:
            if target == FUND_ALL:
                return fund_set_all(view, value=value, error=error_message(e))
            return fund_editor(view, target, value=value, error=error_message(e))
        return html_response(fund_save_answer(FundView(doc, view.funds, view.editable), target), headers={
            "HX-Trigger": _json.dumps({"celerpListVersion": {"version": result.get("version")}})})

    @app.post("/docs/{entity_id}/funds/change")
    async def doc_fund_change(request: Request, entity_id: str):
        """Change fund on a posted document from outside: the document's or one line's new fund,
        with a reason; its entries are voided and posted again on the new fund. A refusal keeps
        the selection, the reason and the form's key (sending it again is the same change); a
        change answers with every fund control again."""
        view = await _fund_view(request, entity_id)
        if not isinstance(view, FundView):
            return view
        form = await request.form()
        target, value = str(form.get("target") or ""), str(form.get("value") or "")
        reason, key = str(form.get("reason") or ""), str(form.get(OPERATION_KEY_FIELD) or "")
        choice = {"document": value} if target == FUND_DOCUMENT else {"lines": {target: value}}
        try:
            await api.change_doc_fund(token := _token(request), entity_id, {
                "expected_version": _form_version(form), "request_key": key, "reason": reason, **choice})
            doc = await api.get_doc(token, entity_id)
        except APIError as e:
            return fund_editor(view, target, value=value, error=error_message(e), reason=reason, key=key)
        # The entries posted again move the open balance by fund the payment form shows.
        return html_response(fund_save_answer(FundView(doc, view.funds, view.editable, view.changes), target), headers={
            "HX-Trigger": _json.dumps({"celerpListVersion": {"version": doc.get("version")}, **doc_money_redraw()})})

    async def doc_field_post(request: Request, entity_id: str, field: str):
        """Handle autosave of a document's or a list's text fields (terms_text, customer_note) via
        hx_post."""
        from starlette.responses import Response as _R
        token = _token(request)
        if not token:
            return _R("", status_code=401)
        form = await request.form()
        # Field name may come as the field name itself or as 'value'
        value = str(form.get(field, form.get("value", "")))
        version = None
        try:
            if request.url.path.startswith("/lists/"):
                version = (await api.patch_list(token, entity_id, {field: value})).get("version")
            else:
                version = (await api.patch_doc(token, entity_id, {field: value})).get("event_id")
        except APIError:
            pass  # silent autosave failure
        headers = (
            {"HX-Trigger": _json.dumps({
                "celerpListVersion": {"version": version},
            })}
            if version is not None else {}
        )
        return _R("", status_code=204, headers=headers)

    # One handler for both: a stacked route decorator would register its wrapper, not the handler.
    app.post("/docs/{entity_id}/field/{field}")(doc_field_post)
    app.post("/lists/{entity_id}/field/{field}")(doc_field_post)

    @app.post("/docs/{entity_id}/notes")
    async def doc_add_note(request: Request, entity_id: str):
        """Add a note to a document."""
        token = _token(request)
        if not token:
            from starlette.responses import Response as _Res
            return _Res("", status_code=401)
        form = await request.form()
        note = str(form.get("note", "")).strip()
        if note:
            try:
                await api.add_doc_note(token, entity_id, note)
            except APIError:
                pass
        return await _doc_notes_section_response(token, entity_id, is_list=False)

    @app.get("/docs/{entity_id}/notes/{note_id}/edit")
    async def doc_note_edit_form(request: Request, entity_id: str, note_id: str):
        token = _token(request)
        if not token:
            from starlette.responses import Response as _Res
            return _Res("", status_code=401)
        notes = await api.list_doc_notes(token, entity_id)
        note = next((n for n in notes if (n.get("note_id") or n.get("id")) == note_id), {})
        return _shared_note_edit_form(
            note_id=note_id,
            current_text=note.get("note", ""),
            save_url=f"/docs/{entity_id}/notes/{note_id}",
            cancel_url=f"/docs/{entity_id}/notes/refresh",
            refresh_target=f"#notes-section-{_safe_id(entity_id)}",
        )

    @app.patch("/docs/{entity_id}/notes/{note_id}")
    async def doc_edit_note(request: Request, entity_id: str, note_id: str):
        token = _token(request)
        if not token:
            from starlette.responses import Response as _Res
            return _Res("", status_code=401)
        form = await request.form()
        note = str(form.get("note", "")).strip()
        if note:
            try:
                await api.update_doc_note(token, entity_id, note_id, note)
            except APIError as e:
                return _action_error(e)
        return await _doc_notes_section_response(token, entity_id, is_list=False)

    @app.delete("/docs/{entity_id}/notes/{note_id}")
    async def doc_delete_note(request: Request, entity_id: str, note_id: str):
        token = _token(request)
        if not token:
            from starlette.responses import Response as _Res
            return _Res("", status_code=401)
        try:
            await api.delete_doc_note(token, entity_id, note_id)
        except APIError:
            pass
        return await _doc_notes_section_response(token, entity_id, is_list=False)

    @app.get("/docs/{entity_id}/notes/refresh")
    async def doc_notes_refresh(request: Request, entity_id: str):
        token = _token(request)
        if not token:
            from starlette.responses import Response as _Res
            return _Res("", status_code=401)
        return await _doc_notes_section_response(token, entity_id, is_list=False)

    @app.post("/lists/{entity_id}/notes")
    async def list_add_note(request: Request, entity_id: str):
        """Add a note to a list."""
        token = _token(request)
        if not token:
            from starlette.responses import Response as _Res
            return _Res("", status_code=401)
        form = await request.form()
        note = str(form.get("note", "")).strip()
        if note:
            try:
                await api.add_list_note(token, entity_id, note)
            except APIError:
                pass
        return await _doc_notes_section_response(token, entity_id, is_list=True)

    @app.get("/lists/{entity_id}/notes/{note_id}/edit")
    async def list_note_edit_form(request: Request, entity_id: str, note_id: str):
        token = _token(request)
        if not token:
            from starlette.responses import Response as _Res
            return _Res("", status_code=401)
        notes = await api.list_list_notes(token, entity_id)
        note = next((n for n in notes if (n.get("note_id") or n.get("id")) == note_id), {})
        return _shared_note_edit_form(
            note_id=note_id,
            current_text=note.get("note", ""),
            save_url=f"/lists/{entity_id}/notes/{note_id}",
            cancel_url=f"/lists/{entity_id}/notes/refresh",
            refresh_target=f"#notes-section-{_safe_id(entity_id)}",
        )

    @app.patch("/lists/{entity_id}/notes/{note_id}")
    async def list_edit_note(request: Request, entity_id: str, note_id: str):
        token = _token(request)
        if not token:
            from starlette.responses import Response as _Res
            return _Res("", status_code=401)
        form = await request.form()
        note = str(form.get("note", "")).strip()
        if note:
            try:
                await api.update_list_note(token, entity_id, note_id, note)
            except APIError as e:
                return _action_error(e)
        return await _doc_notes_section_response(token, entity_id, is_list=True)

    @app.delete("/lists/{entity_id}/notes/{note_id}")
    async def list_delete_note(request: Request, entity_id: str, note_id: str):
        token = _token(request)
        if not token:
            from starlette.responses import Response as _Res
            return _Res("", status_code=401)
        try:
            await api.delete_list_note(token, entity_id, note_id)
        except APIError:
            pass
        return await _doc_notes_section_response(token, entity_id, is_list=True)

    @app.get("/lists/{entity_id}/notes/refresh")
    async def list_notes_refresh(request: Request, entity_id: str):
        token = _token(request)
        if not token:
            from starlette.responses import Response as _Res
            return _Res("", status_code=401)
        return await _doc_notes_section_response(token, entity_id, is_list=True)


    # T2: Save line items
    @app.post("/docs/{entity_id}/lines")
    async def save_doc_lines(request: Request, entity_id: str):
        from starlette.responses import JSONResponse
        token = _token(request)
        if not token:
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": "Invalid JSON"}, status_code=400)
        # The version the page read: the API refuses the save if the document moved since.
        expected_version = body.get("expected_version")
        if expected_version is not None and type(expected_version) is not int:
            return JSONResponse({"error": "Invalid expected_version"}, status_code=400)
        # The lines, the header discount and the document taxes are inputs; the API computes the
        # document's subtotal, discount amount, taxes and total from them.
        try:
            patch_data = {"line_items": [_typed_line(_local_fund(li)) for li in body.get("line_items", [])]}
            # Always sent (0 clears it) so removing a discount sticks.
            if "discount" in body:
                patch_data["discount"] = api.typed_amount(body.get("discount") or 0)
                patch_data["discount_type"] = body.get("discount_type") or "flat"
            # An empty list clears them, so removing the last document tax sticks.
            if "doc_taxes" in body:
                patch_data["doc_taxes"] = body["doc_taxes"]
            result = await api.patch_doc(token, entity_id, patch_data, expected_version=expected_version)
        except APIError as e:
            if e.status == 401:
                raise
            # Saved from an older copy: the page keeps the user's rows and offers Try again.
            if error_code(e) == "stale_version":
                return JSONResponse({"code": "stale_version", "error": error_message(e)}, status_code=409)
            payload = {"error": error_message(e)}
            # Foreign-reserved rejection: pass the structured conflict list through
            # so the page can open the resolution modal instead of the inline error.
            if isinstance(e.data, dict) and e.data.get("conflicts"):
                payload["reserved_conflicts"] = e.data["conflicts"]
            return JSONResponse(payload, status_code=e.status)
        except ValueError:  # a price or discount typed as text that is no number
            return JSONResponse({"error": t("documents.enter_a_number")}, status_code=422)
        saved = {"ok": True, "version": result.get("version"), "line_ids": _sent_line_ids(patch_data["line_items"])}
        if notice := _fund_notice(result.get("fund_choices_cleared")):
            saved["fund_notice"] = notice
        # The page shows the taxes, subtotal, discount, total and outstanding the API just computed,
        # never its own copy.
        try:
            doc = await api.get_doc(token, entity_id)
        except APIError as e:
            if e.status == 401:
                raise
            return JSONResponse({**saved, "error": error_message(e)})
        return JSONResponse({**saved, "money": _doc_money(doc)})

    async def _proxy_reprice(request: Request, entity_id: str, reprice_fn):
        """Transport-only Web UI adapter; all repricing semantics live in celerp-docs."""
        from starlette.responses import JSONResponse
        token = _token(request)
        if not token:
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        try:
            body = await request.json()
            price_list = str(body.get("price_list") or "").strip()
            expected_version = int(body["expected_version"])
        except (KeyError, TypeError, ValueError):
            return JSONResponse(
                {"error": "price_list and expected_version are required"}, status_code=400)
        if not price_list:
            return JSONResponse(
                {"error": "price_list and expected_version are required"}, status_code=400)
        try:
            result = await reprice_fn(token, entity_id, price_list, expected_version)
        except APIError as e:
            if e.status == 401:
                raise
            return JSONResponse({"error": error_message(e)}, status_code=e.status or 400)
        return JSONResponse(result)

    @app.post("/docs/{entity_id}/reprice")
    async def reprice_doc_lines(request: Request, entity_id: str):
        return await _proxy_reprice(request, entity_id, api.reprice_doc)

    @app.post("/docs/{entity_id}/tax-versions")
    async def doc_tax_versions(request: Request, entity_id: str):
        """Use the rate in force: each tax the version notice names, on a line, the shipping or
        the document, is sent back as its code id alone, so the server rebuilds it from the code
        on the document's day (taxes_in_force)."""
        from starlette.responses import Response as _R
        token = _token(request)
        try:
            doc = await api.get_doc(token, entity_id)
            side = doc_side(doc.get("doc_type"))
            taxes = await (api.get_purchasing_taxes(token) if side == "purchase" else api.get_taxes(token))
            day = tax_day(doc, (await _get_company(token)).get("timezone"))
            codes = {row["id"]: row for row in taxes if row.get("id")}
            fields = taxes_in_force(doc, codes, day)
            if fields:
                await api.patch_doc(token, entity_id, fields, expected_version=doc.get("version"))
        except APIError as e:
            return _action_error(e)
        return _R("", status_code=204, headers={"HX-Redirect": f"/docs/{entity_id}"})

    @app.post("/lists/{entity_id}/reprice")
    async def reprice_list_lines(request: Request, entity_id: str):
        return await _proxy_reprice(request, entity_id, api.reprice_list)

    # T3: Document actions (finalize, void, send, mark_sent, unmark_sent)
    @app.post("/docs/{entity_id}/action/{action}")
    async def doc_action(request: Request, entity_id: str, action: str):
        from starlette.responses import Response as _R
        from celerp_docs.doc_money import uncomputable_tax, unreadable_tax_refusal
        token = _token(request)
        if not token:
            return _R("", status_code=401, headers={"HX-Redirect": "/login"})
        notice: dict = {}
        try:
            form = await request.form()
            op_key = submitted_operation_key(form)
            if action == "finalize":
                provenance = request.query_params.get("provenance")
                answer = await api.finalize_doc(token, entity_id, {
                    "provenance": provenance,
                    "authority_reference": str(form.get("authority_reference", "")).strip() or None,
                } if provenance else None)
                # A lot another invoice names too: only one of them can ship it. Say so in a
                # notice that stays on the document page until it is closed.
                shared = (answer.get("shared_lots") or []) if isinstance(answer, dict) else []
                if shared:
                    notice = " ".join(t("documents.lot_on_other_invoice", sku=s.get("sku") or s.get("lot_id"),
                                        docs=", ".join(s.get("docs") or [])) for s in shared)
                    return _R("", status_code=204, headers={**toast_header(notice, "info", persist=True),
                                                            "HX-Redirect": f"/docs/{entity_id}"})
            elif action == "send":
                sent_to = str(form.get("sent_to", "")).strip()
                if not sent_to:
                    return _R("", status_code=204, headers={"HX-Redirect": "/settings/general?tab=cloud-relay"})
                data: dict = {
                    "sent_to": sent_to,
                    "sent_via": "email",
                    "cc": str(form.get("cc", "")).strip() or None,
                    "bcc": str(form.get("bcc", "")).strip() or None,
                    "subject": str(form.get("subject", "")).strip() or None,
                    "message": str(form.get("message", "")).strip() or None,
                }
                await api.send_doc(token, entity_id, data={**data, **op_key})
            elif action == "mark_sent":
                await api.send_doc(token, entity_id, data={"sent_via": "manual", **op_key})
            elif action == "unmark_sent":
                await api.revert_doc_to_draft(token, entity_id, reason=None, **op_key)
            elif action == "void":
                reason = str(form.get("reason", "")).strip() or None
                notice = _reopened_toast(await api.void_doc(token, entity_id, reason, **op_key))
            elif action == "revert_to_draft":
                reason = str(form.get("reason", "")).strip() or None
                await api.revert_doc_to_draft(token, entity_id, reason, **op_key)
            elif action == "unvoid":
                await api.unvoid_doc(token, entity_id, **op_key)
            elif action == "close":
                reason = str(form.get("reason", "")).strip() or None
                await api.close_doc(token, entity_id, reason, **op_key)
            elif action == "reopen":
                await api.reopen_doc(token, entity_id, **op_key)
            elif action == "delete":
                notice = _reopened_toast(await api.delete_doc(token, entity_id))
                doc_type = str(form.get("doc_type", "")).strip() or "invoice"
                if doc_type == "subscription_invoice":
                    return _R("", status_code=204, headers={"HX-Redirect": "/subscriptions?direction=sales"})
                if doc_type == "subscription_po":
                    return _R("", status_code=204, headers={"HX-Redirect": "/subscriptions?direction=purchasing"})
                return _R("", status_code=204, headers={**notice, "HX-Redirect": f"/docs?type={doc_type}"})
            elif action == "create-credit-note":
                # Fetch source invoice and pre-populate CN with its line items (negated quantities)
                # and its taxes: one it cannot carry is refused by name, never left off the note.
                # Each line names the invoice line it credits (_NOT_CREDITED_LINE_KEYS).
                source = await api.get_doc(token, entity_id)
                if (named := uncomputable_tax(source)) is not None:
                    return _action_error(unreadable_tax_refusal(named, source).detail)
                line_items = [
                    {**{k: v for k, v in li.items() if k not in _NOT_CREDITED_LINE_KEYS},
                     **({"source_line_id": li["line_id"]} if li.get("line_id") else {})}
                    for li in (source.get("line_items") or [])
                ]
                cn_payload = {
                    "doc_type": "credit_note",
                    "original_doc_id": entity_id,
                    "contact_id": source.get("contact_id"),
                    "line_items": line_items,
                    "doc_taxes": source.get("doc_taxes") or [],
                    "subtotal": source.get("subtotal") or 0,
                    "tax": source.get("tax") or 0,
                    "total": source.get("total") or 0,
                }
                result = await api.create_doc(token, cn_payload)
                cn_id = result.get("entity_id") or result.get("id", "")
                return _R("", status_code=204, headers={"HX-Redirect": f"/docs/{cn_id}"})
            elif action == "create-supplier-credit-note":
                # A draft supplier credit note against this bill, for a price or charge the
                # supplier gives back, taxed as the bill is taxed as a whole. Goods go back
                # through Return items, so no lines are copied.
                source = await api.get_doc(token, entity_id)
                if (named := uncomputable_tax({"doc_taxes": source.get("doc_taxes")})) is not None:
                    return _action_error(unreadable_tax_refusal(named, source).detail)
                result = await api.create_doc(token, {
                    "doc_type": "debit_note",
                    "original_doc_id": entity_id,
                    "contact_id": source.get("contact_id"),
                    "currency": source.get("currency"),
                    "conversion_rate": source.get("conversion_rate"),
                    "line_items": [],
                    "doc_taxes": source.get("doc_taxes") or [],
                })
                note_id = result.get("entity_id") or result.get("id", "")
                return _R("", status_code=204, headers={"HX-Redirect": f"/docs/{note_id}"})
            elif action == "create-shipment":
                # One step from "sold it" to "ship it": a draft shipping document
                # prefilled from this invoice/memo, ready to print as a Delivery
                # Note or Commercial Invoice. (Same endpoint the bulk consolidation
                # uses - one mechanism, two entry points.)
                result = await api.create_shipment_from_docs(token, [entity_id])
                ship_id = result.get("entity_id") or result.get("id", "")
                return _R("", status_code=204, headers={"HX-Redirect": f"/lists/{ship_id}"})
            else:
                return _R("", status_code=400)
        except APIError as e:
            if e.status == 401:
                raise
            refused = e.data if isinstance(e.data, dict) else {}
            if refused.get("message_key") == "docs.revert_lineage_folded":
                # The items it names link to their pages, where a merge or transform is undone.
                return _action_error(error_message(e), persist=True, action=[
                    {"href": f"/inventory/{x['params']['id']}", "label": x["params"]["sku"]}
                    for x in refused["params"]["lots"]])
            # Return error inline
            return _action_error(e)
        return _R("", status_code=204, headers={**notice, "HX-Redirect": f"/docs/{entity_id}"})

    # T4: Record payment
    @app.post("/docs/{entity_id}/payment")
    async def record_doc_payment(request: Request, entity_id: str):
        from starlette.responses import Response as _R
        token = _token(request)
        if not token:
            return _R("", status_code=401, headers={"HX-Redirect": "/login"})
        try:
            form = await request.form()
            amount_str = str(form.get("amount", "0"))
            try:
                amount = api.typed_amount(amount_str)
            except APIError:
                raise  # a figure the books cannot keep: refused below naming it
            except ValueError:
                return _action_error(t("migration.err_export_number", where=t("label.amount"), value=amount_str))
            payment_date = str(form.get("payment_date", "")).strip() or None
            method = str(form.get("method", "")).strip() or None
            reference = str(form.get("reference", "")).strip() or None
            bank_account = str(form.get("bank_account", "")).strip() or None
            conversion_rate_str = str(form.get("conversion_rate", "")).strip()
            try:
                conversion_rate = api.typed_amount(conversion_rate_str) if conversion_rate_str else None
            except APIError:
                raise  # a figure the books cannot keep: refused below naming it
            except ValueError:
                return _action_error(t("acct.err_bank_rate_invalid", raw=conversion_rate_str))
            await api.record_payment(token, entity_id, {
                "amount": amount,
                "method": method,
                "reference": reference,
                "payment_date": payment_date,
                "bank_account": bank_account,
                "conversion_rate": conversion_rate,
                **_submitted_fund_allocation(form),
                **submitted_operation_key(form),
            })
        except APIError as e:
            if e.status == 401:
                raise
            return _action_error(e)
        return _R("", status_code=204, headers={"HX-Redirect": f"/docs/{entity_id}"})

    # T1: Convert quotation to invoice
    @app.post("/docs/{entity_id}/convert")
    async def convert_doc_route(request: Request, entity_id: str):
        from starlette.responses import Response as _R
        token = _token(request)
        if not token:
            return _R("", status_code=401, headers={"HX-Redirect": "/login"})
        try:
            result = await api.convert_doc(token, entity_id)
            target_id = result.get("target_doc_id", entity_id)
        except APIError as e:
            if e.status == 401:
                raise
            return _action_error(e)
        return _R("", status_code=204, headers={"HX-Redirect": f"/docs/{target_id}"})

    def _draw_picks(form) -> dict:
        """The Invoice selected panel as a draw request: the units of each selected line by its
        line id and the draft invoice chosen (None for a new one)."""
        quantities = {}
        # A selected line with nothing out sends no quantity; the server says why it cannot be invoiced.
        picked = [str(form.get(k)) for k in sorted((k for k in form.keys() if re.fullmatch(r"pick_\d+", k)),
                                                    key=lambda k: int(k[5:])) if form.get(k)]
        for idx, qty in _selected_line_quantities(form):
            line_id = str(form.get(f"line_id_{idx}") or "")
            if qty is None:
                raise ValueError(t("documents.select_lines_to_invoice"))
            if line_id:
                quantities[line_id] = qty
        if not quantities and not picked:
            raise ValueError(t("documents.select_lines_to_invoice"))
        return {"line_ids": [*quantities, *picked], "quantities": quantities,
                "target_doc_id": str(form.get("target_doc_id") or "").strip() or None}

    # Invoice selected: chosen units of a memo onto a new or a draft invoice of its customer.
    @app.post("/docs/{entity_id}/invoice-lines")
    async def invoice_lines_route(request: Request, entity_id: str):
        from starlette.responses import Response as _R
        token = _token(request)
        if not token:
            return _R("", status_code=401, headers={"HX-Redirect": "/login"})
        form = await request.form()
        try:
            # The draw confirms the preview on screen: its binding, or nothing at all.
            binding = confirmed_binding(form, t("documents.draw_wait_for_preview"))
            body = {**_draw_picks(form), "binding": binding,
                    "idempotency_key": required_operation_key(form, "invoice-lines")}
            result = await api.invoice_lines(token, entity_id, body)
        except ValueError as exc:
            return _action_error(str(exc))
        except APIError as e:
            if e.status == 401:
                raise
            also = (e.data.get("also") or []) if isinstance(e.data, dict) else []
            if not also:
                return _action_error(e)
            return _action_error(f"{refusal_text({**e.data, 'also': []})} {t('documents.draw_also')} {refusal_text(also)}")
        # Read on the new invoice: say what came over from which memo, and what stayed there.
        n = result.get("invoiced") or 0
        message, persist = _with_notices(
            _count_text("documents.lines_invoiced", n, memo=result.get("memo_ref") or ""), result)
        return _R("", status_code=204, headers={
            "HX-Redirect": doc_href(result.get("target_doc_id")), **toast_header(message, "info", persist=persist)})

    @app.post("/docs/{entity_id}/invoice-lines/preview")
    async def invoice_lines_preview_route(request: Request, entity_id: str):
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        form = await request.form()
        try:
            # A preview always reads fresh: the binding it answers with is the one a submit sends back.
            preview = await api.invoice_lines_preview(token, entity_id, _draw_picks(form))
        except ValueError:
            return ""
        except APIError as e:
            if e.status == 401:
                raise
            return P(error_message(e), cls="cell-error")
        return _draw_panel_preview({"currency": str(form.get("currency") or "")}, preview)

    # T2: Receive PO goods
    @app.post("/docs/{entity_id}/receive")
    async def receive_po_route(request: Request, entity_id: str):
        from starlette.responses import Response as _R
        token = _token(request)
        if not token:
            return _R("", status_code=401, headers={"HX-Redirect": "/login"})
        try:
            form = await request.form()
            location_id = str(form.get("location_id", "")).strip()
            notes = str(form.get("notes", "")).strip() or None
            # Only the selected rows submit a quantity. Each names its line; the server takes
            # the goods, their kind and their cost from that line.
            received_items = []
            for idx, qty in _selected_line_quantities(form):
                if qty is None:
                    return _action_error(t("documents.receive_pick_quantity"))
                item = {"po_line_index": idx, "quantity_received": qty}
                if line_id := str(form.get(f"line_id_{idx}", "")).strip():
                    item["source_line_id"] = line_id
                received_items.append(item)
            if not received_items:
                return _action_error(t("documents.receive_nothing_selected"))
            data = {"location_id": location_id, "received_items": received_items, **submitted_operation_key(form)}
            if notes:
                data["notes"] = notes
            result = await api.receive_po(token, entity_id, data)
        except ValueError as exc:
            return _action_error(str(exc))
        except APIError as e:
            if e.status == 401:
                raise
            return _action_error(e)
        summary = _receive_summary(result.get("line_counts"))
        return _R("", status_code=204, headers={"HX-Redirect": f"/docs/{entity_id}",
                                                **(toast_header(summary, "info") if summary else {})})

    @app.post("/docs/{entity_id}/return-goods")
    async def return_goods_route(request: Request, entity_id: str):
        from starlette.responses import Response as _R
        token = _token(request)
        if not token:
            return _R("", status_code=401, headers={"HX-Redirect": "/login"})
        try:
            form = await request.form()
            # Only the selected rows submit a quantity, in stock units. Each names its line,
            # or, with its lot list open, the lots ticked there.
            picked_lines = _selected_line_quantities(form)
            picked_lots = _selected_lot_quantities(form)
            if picked_lines and picked_lots:
                return _action_error(t("documents.return_by_line_or_lot"))
            lines, items = [], []
            for idx, qty in picked_lines:
                if qty is None:
                    return _action_error(t("documents.receive_pick_quantity"))
                line_id = str(form.get(f"line_id_{idx}", "")).strip()
                measures = _return_measures(form, str(idx))
                if isinstance(measures, str):
                    return _action_error(measures)
                lines.append({"line_id": line_id, "quantity_returned": qty, **measures})
            for idx, key, qty in picked_lots:
                if qty is None:
                    return _action_error(t("documents.return_lot_pick_quantity"))
                measures = _return_measures(form, key)
                if isinstance(measures, str):
                    return _action_error(measures)
                items.append({"item_id": str(form.get(key, "")).strip(), "quantity_returned": qty, **measures})
            if not lines and not items:
                return _action_error(t("documents.return_nothing_selected"))
            result = await api.return_goods(token, entity_id, {**({"items": items} if items else {"lines": lines}),
                                                               **submitted_operation_key(form)})
        except ValueError as exc:
            return _action_error(str(exc))
        except APIError as e:
            if e.status == 401:
                raise
            # A line whose lots the server cannot pick for it opens its lot list.
            data = e.data if isinstance(e.data, dict) else {}
            line = (data.get("params") or {}).get("line")
            if data.get("message_key") in _RETURN_BY_LOT_KEYS and isinstance(line, int):
                return _action_error(error_message(e), celerpOpenReturnLots={"line": line})
            return _action_error(e)
        count = len({idx for idx, _, _ in picked_lots}) or len(lines)
        done = _count_text("documents.return_done", count)
        # Goods already paid for come back as a supplier credit note: say so until it is read.
        credit = (result or {}).get("supplier_credit_doc_number")
        if credit:
            done = f"{done} {t('documents.return_raised_supplier_credit', number=credit)}"
        return _R("", status_code=204, headers={"HX-Redirect": f"/docs/{entity_id}",
                                                **toast_header(done, "info", persist=bool(credit))})

    @app.delete("/docs/{entity_id}/receive")
    async def undo_receipt_route(request: Request, entity_id: str):
        from starlette.responses import Response as _R
        token = _token(request)
        if not token:
            return _R("", status_code=401, headers={"HX-Redirect": "/login"})
        try:
            await api.undo_receive_goods(token, entity_id)
        except APIError as e:
            if e.status == 401:
                raise
            return _action_error(e)
        return _R("", status_code=204, headers={"HX-Redirect": f"/docs/{entity_id}",
                                                **toast_header(t("documents.receipt_undone"), "info")})

    # T7: Refund payment
    @app.post("/docs/{entity_id}/refund")
    async def refund_payment_route(request: Request, entity_id: str):
        from starlette.responses import Response as _R
        token = _token(request)
        if not token:
            return _R("", status_code=401, headers={"HX-Redirect": "/login"})
        try:
            form = await request.form()
            amount_str = str(form.get("amount", "0"))
            try:
                amount = api.typed_amount(amount_str)
            except APIError:
                raise  # a figure the books cannot keep: refused below naming it
            except ValueError:
                return _action_error(t("migration.err_export_number", where=t("label.amount"), value=amount_str))
            try:
                payment_index = int(str(form.get("payment_index", "")))
            except ValueError:
                payment_index = -1
            await api.refund_payment(token, entity_id, {
                "payment_index": payment_index,
                "amount": amount,
                "payment_date": str(form.get("payment_date", "")).strip() or await _company_today(token),
                "method": str(form.get("method", "")).strip() or None,
                "reference": str(form.get("reference", "")).strip() or None,
                **submitted_operation_key(form),
            })
        except APIError as e:
            if e.status == 401:
                raise
            return _action_error(e)
        return _R("", status_code=204, headers={"HX-Redirect": f"/docs/{entity_id}"})

    # ---- Payment management routes ----

    @app.post("/docs/{entity_id}/void-payment")
    async def void_payment_route(request: Request, entity_id: str):
        from starlette.responses import Response as _R
        token = _token(request)
        if not token:
            return _R("", status_code=401, headers={"HX-Redirect": "/login"})
        try:
            form = await request.form()
            payment_index = int(form.get("payment_index", -1))
            void_reason = str(form.get("void_reason", "")).strip()
            await api.void_payment(token, entity_id, payment_index, void_reason, **submitted_operation_key(form))
        except APIError as e:
            if e.status == 401:
                raise
            return _action_error(e)
        return _R("", status_code=204, headers={"HX-Redirect": f"/docs/{entity_id}"})

    @app.post("/docs/{entity_id}/delete-payment")
    async def delete_payment_route(request: Request, entity_id: str):
        from starlette.responses import Response as _R
        token = _token(request)
        if not token:
            return _R("", status_code=401, headers={"HX-Redirect": "/login"})
        try:
            form = await request.form()
            payment_index = int(form.get("payment_index", -1))
            await api.delete_payment(token, entity_id, payment_index, **submitted_operation_key(form))
        except APIError as e:
            if e.status == 401:
                raise
            return _action_error(e)
        return _R("", status_code=204, headers={"HX-Redirect": f"/docs/{entity_id}"})

    async def _apply_note(request: Request, entity_id: str, apply):
        from starlette.responses import Response as _R
        token = _token(request)
        if not token:
            return _R("", status_code=401, headers={"HX-Redirect": "/login"})
        try:
            form = await request.form()
            target_doc_id = str(form.get("target_doc_id", "")).strip()
            amount = api.typed_amount(form.get("amount", 0))
            date = str(form.get("date", "")).strip() or None
            await apply(token, entity_id, target_doc_id, amount, date, **submitted_operation_key(form))
        except APIError as e:
            if e.status == 401:
                raise
            return _action_error(e)
        except ValueError:  # an amount typed as text that is no number
            return _action_error(t("acct.err_not_a_number", where=t("label.amount"), value=form.get("amount", "")))
        return _R("", status_code=204, headers={"HX-Redirect": f"/docs/{entity_id}"})

    @app.post("/docs/{entity_id}/apply-credit")
    async def apply_credit_route(request: Request, entity_id: str):
        return await _apply_note(request, entity_id, api.apply_credit_note)

    @app.post("/docs/{entity_id}/apply-supplier-credit")
    async def apply_supplier_credit_route(request: Request, entity_id: str):
        return await _apply_note(request, entity_id, api.apply_supplier_credit)

    @app.post("/docs/{entity_id}/refund-credit")
    async def refund_credit_route(request: Request, entity_id: str):
        from starlette.responses import Response as _R
        token = _token(request)
        if not token:
            return _R("", status_code=401, headers={"HX-Redirect": "/login"})
        try:
            form = await request.form()
            amount = api.typed_amount(form.get("amount", 0))
            date = str(form.get("date", "")).strip() or None
            method = str(form.get("method", "")).strip() or None
            bank_account = str(form.get("bank_account", "")).strip() or None
            reference = str(form.get("reference", "")).strip() or None
            await api.refund_credit_note(token, entity_id, amount, date, method, bank_account, reference,
                                         **submitted_operation_key(form))
        except APIError as e:
            if e.status == 401:
                raise
            return _action_error(e)
        except ValueError:  # an amount typed as text that is no number
            return _action_error(t("acct.err_not_a_number", where=t("label.amount"), value=form.get("amount", "")))
        return _R("", status_code=204, headers={"HX-Redirect": f"/docs/{entity_id}"})

    @app.delete("/docs/bulk-draft")
    async def bulk_delete_drafts_route(request: Request):
        from starlette.responses import Response as _R
        token = _token(request)
        if not token:
            return _R("", status_code=401, headers={"HX-Redirect": "/login"})
        # htmx sends the included #doc-bulk-ids in the request body for DELETE;
        # fall back to the query param for direct/legacy callers.
        form = await request.form()
        doc_ids_raw = str(form.get("doc_ids") or request.query_params.get("doc_ids", ""))
        doc_ids = [d.strip() for d in doc_ids_raw.split(",") if d.strip()]
        if not doc_ids:
            return _action_error(t("doc.no_documents_selected"))
        try:
            await api.delete_bulk_drafts(token, doc_ids)
        except APIError as e:
            return _action_error(e)
        # Reload once the docs are actually gone (htmx triggers a full refresh).
        return _R("", status_code=204, headers={"HX-Refresh": "true"})

    @app.post("/docs/bulk-shipment")
    async def bulk_shipment_route(request: Request):
        """Consolidate the selected issued invoices/memos into ONE draft shipping
        document (one customer, one currency - the API enforces both)."""
        from starlette.responses import Response as _R
        token = _token(request)
        if not token:
            return _R("", status_code=401, headers={"HX-Redirect": "/login"})
        form = await request.form()
        doc_ids_raw = str(form.get("doc_ids") or request.query_params.get("doc_ids", ""))
        doc_ids = [d.strip() for d in doc_ids_raw.split(",") if d.strip()]
        if not doc_ids:
            return _action_error(t("doc.no_documents_selected"))
        try:
            result = await api.create_shipment_from_docs(token, doc_ids)
        except APIError as e:
            api.raise_if_signed_out(e)
            return _action_error(e)
        ship_id = result.get("entity_id") or result.get("id", "")
        return _R("", status_code=204, headers={"HX-Redirect": f"/lists/{ship_id}"})

    @app.post("/docs/bulk-accounting-sync")
    async def bulk_accounting_sync_route(request: Request):
        from starlette.responses import Response as _R
        token = _token(request)
        if not token:
            return _R("", status_code=401, headers={"HX-Redirect": "/login"})
        flag = request.query_params.get("excluded")
        if flag not in ("0", "1"):
            return _action_error(t("documents.accounting_sync_invalid"))
        form = await request.form()
        doc_ids = [d.strip() for d in str(form.get("doc_ids") or "").split(",") if d.strip()]
        operation_id = str(form.get("operation_id") or "")
        try:
            uuid.UUID(operation_id)
        except ValueError:
            return _action_error(t("documents.accounting_sync_invalid"))
        if not doc_ids:
            return _action_error(t("doc.no_documents_selected"))
        try:
            await api.bulk_accounting_sync(token, doc_ids, flag == "1", operation_id)
        except APIError as exc:
            if exc.status == 401:
                raise
            return _action_error(error_message(exc))
        return _R("", status_code=204, headers={"HX-Refresh": "true"})


    @app.post("/docs/bulk-payment")
    async def bulk_payment_route(request: Request):
        from starlette.responses import Response as _R
        token = _token(request)
        if not token:
            return _R("", status_code=401, headers={"HX-Redirect": "/login"})
        try:
            form = await request.form()
            doc_ids = [v.strip() for v in form.getlist("doc_ids") if v.strip()]
            amount = api.typed_amount(form.get("amount", 0))
            payment_date = str(form.get("payment_date", "")).strip() or None
            method = str(form.get("method", "")).strip() or None
            bank_account = str(form.get("bank_account", "")).strip() or None
            reference = str(form.get("reference", "")).strip() or None
            result = await api.bulk_payment(token, doc_ids, amount, payment_date, method, bank_account, reference,
                                            **submitted_operation_key(form))
        except APIError as e:
            if e.status == 401:
                raise
            return _action_error(e)
        except ValueError:  # an amount typed as text that is no number
            return _action_error(t("acct.err_not_a_number", where=t("label.amount"), value=form.get("amount", "")))
        # A doc concurrently closed, already paid, or shrunk under its row lock is skipped
        # by the API, not paid. Report every skipped doc by name and reason so the user is
        # never told a partial run fully succeeded; only a clean run refreshes the list.
        skipped = result.get("skipped") or []
        if skipped:
            paid = len(result.get("allocations") or [])
            reasons = "; ".join(f"{s.get('doc_id')}: {refusal_text(s.get('reason'))}" for s in skipped)
            return _action_error(t("documents.bulk_payment_result", paid=paid, skipped=len(skipped), reasons=reasons))
        # Refresh the page
        doc_type = str(form.get("doc_type", "invoice")).strip()
        return _R("", status_code=204, headers={"HX-Redirect": f"/docs?type={doc_type}"})

    @app.get("/payments")
    async def payments_list_page(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        tab = request.query_params.get("tab", "all")
        q = request.query_params.get("q", "")
        method_filter = request.query_params.get("method", "")
        contact_filter = request.query_params.get("contact", "")
        company = await _get_company(token)
        date_from, date_to, preset = _parse_dates(request, company)
        currency = company.get("currency") or None
        if not role_has_permission(company.get("settings") or {}, _get_role(request), "view_payments"):
            return not_permitted_redirect(request)

        # Fetch all docs and extract payments
        try:
            docs_resp = await api.list_docs(token, {"limit": 5000, "exclude_status": "draft"})
            all_docs = docs_resp.get("items", []) if isinstance(docs_resp, dict) else docs_resp
        except APIError as e:
            if e.status == 401:
                raise
            all_docs = []

        # Build flat payment list from all docs
        payments_list: list[dict] = []
        for d in all_docs:
            eid = d.get("entity_id") or d.get("id", "")
            doc_number = d.get("doc_number") or d.get("ref_id") or eid
            doc_type = d.get("doc_type", "")
            contact_name = d.get("contact_name") or ""
            contact_id = d.get("contact_id") or ""
            doc_currency = d.get("currency") or currency
            for p in (d.get("payments") or []):
                if p.get("status") == "deleted":
                    continue
                payments_list.append({
                    "doc_id": eid,
                    "doc_number": doc_number,
                    "doc_type": doc_type,
                    "contact_name": contact_name,
                    "contact_id": contact_id,
                    "date": p.get("payment_date") or (p.get("recorded_at") or "")[:10],
                    "method": p.get("method", ""),
                    "bank_account": p.get("bank_account", ""),
                    "reference": p.get("reference") or "",
                    "amount": to_float(p.get("amount", 0)),
                    "status": p.get("status", "active"),
                    "currency": doc_currency,
                    "index": p.get("index", 0),
                })

        # Apply filters: the search, method, contact and dates first, so the cards count within them.
        if q:
            q_lower = q.lower()
            payments_list = [p for p in payments_list if q_lower in p["doc_number"].lower() or q_lower in p["reference"].lower()]
        if method_filter:
            payments_list = [p for p in payments_list if p["method"] == method_filter]
        if contact_filter:
            c_lower = contact_filter.lower()
            payments_list = [p for p in payments_list if c_lower in p["contact_name"].lower()]
        if date_from:
            payments_list = [p for p in payments_list if p["date"] >= date_from]
        if date_to:
            payments_list = [p for p in payments_list if p["date"] <= date_to]

        # Sort newest first
        payments_list.sort(key=lambda p: p["date"], reverse=True)

        # The direction is a status card (GEN-070): each counts the payments of the other filters,
        # Received and Sent with the amount still standing; the selected card filters the table.
        in_tab = {
            "all": lambda p: True,
            "received": lambda p: p["doc_type"] in ("invoice", "credit_note"),
            "sent": lambda p: p["doc_type"] in ("bill", "purchase_order"),
            "voided": lambda p: p["status"] == "voided",
        }
        if tab not in in_tab:
            tab = "all"
        extra_params = (f"&q={quote_plus(q)}&method={quote_plus(method_filter)}&contact={quote_plus(contact_filter)}"
                        if any([q, method_filter, contact_filter]) else "")
        _card_dates = urlencode({k: v for k in _DATE_KEYS if (v := request.query_params.get(k, ""))})
        _card_dates = f"&{_card_dates}" if _card_dates else ""

        def _standing(key: str) -> Decimal:
            return money_total(p["amount"] for p in payments_list if p["status"] == "active" and in_tab[key](p))

        tabs = status_cards([
            {"label": t(label), "count": sum(1 for p in payments_list if in_tab[key](p)), "status": key,
             "color": color, "_url": f"/payments?tab={key}{extra_params}{_card_dates}",
             **({"total": _standing(key)} if key in ("received", "sent") else {})}
            for key, label, color in (("all", "doc.all", "gray"), ("received", "doc.received", "green"),
                                      ("sent", "doc.sent", "blue"), ("voided", "doc.voided", "gray"))
        ], "/payments", tab, currency=currency, show_all_card=False)
        payments_list = [p for p in payments_list if in_tab[tab](p)]

        # Footer totals of the payments shown
        active_payments = [p for p in payments_list if p["status"] == "active"]
        total_received = money_total(p["amount"] for p in active_payments if p["doc_type"] in ("invoice", "credit_note"))
        total_sent = money_total(p["amount"] for p in active_payments if p["doc_type"] in ("bill", "purchase_order"))
        net = money_total([total_received, -total_sent])
        summary_bar = Div(
            Span(t("documents.received_total", amount=fmt_money(total_received, currency)), cls="val-chip"),
            Span(t("documents.sent_total", amount=fmt_money(total_sent, currency)), cls="val-chip"),
            Span(t("documents.net_total", amount=fmt_money(net, currency)),
                 cls="val-chip val-chip--alert" if net < 0 else "val-chip"),
            Span(t("label.list_count", label=t("documents.payments"), count=len(payments_list)), cls="doc-summary-item"),
            cls="valuation-bar",
        )
        # The rows of the page asked for (GEN-094); the totals above count every match.
        pay_total = len(payments_list)
        pay_per_page = per_page_value(request.query_params.get("per_page"), _PER_PAGE)
        pay_page = _page_number(request)
        payments_list = payments_list[(pay_page - 1) * pay_per_page:pay_page * pay_per_page]
        pay_pager = pagination(pay_page, pay_total, pay_per_page, "/payments",
                               urlencode({k: v for k in ("tab", "q", "method", "contact", *_DATE_KEYS)
                                          if (v := request.query_params.get(k, ""))}))

        # Filters
        methods = [("", t("doc.all_methods")), ("cash", t("doc.cash")),
                   ("transfer", t("btn.transfer")), ("card", t("doc.card")),
                   ("check", t("doc.check")), ("credit_note", t("doc.credit_note")),
                   ("other", t("doc.other"))]
        lang = get_lang(request)
        _tab_enc, _q_enc = quote_plus(tab), quote_plus(q)
        _method_enc, _contact_enc = quote_plus(method_filter), quote_plus(contact_filter)
        # Keep the chosen date arguments when a text or method filter changes.
        _dates_qs = urlencode({k: v for k in _DATE_KEYS if (v := request.query_params.get(k, ""))})
        _dates_enc = f"&{_dates_qs}" if _dates_qs else ""
        filters = filter_panel(
            "/payments",
            filter_field(
                t("label.search"),
                Input(type="search", name="q", value=q, placeholder=t("documents.search_doc_ref"),
                      cls="form-input",
                      onchange=call("celerpGoWith", THIS, f"/payments?tab={_tab_enc}&q=",
                                    f"&method={_method_enc}&contact={_contact_enc}{_dates_enc}")),
                field_id="payments-search", wide=True,
            ),
            filter_field(
                t("label.contact"),
                Input(type="text", name="contact", value=contact_filter,
                      placeholder=t("documents.contact_placeholder"), cls="form-input",
                      onchange=call("celerpGoWith", THIS,
                                    f"/payments?tab={_tab_enc}&q={_q_enc}&method={_method_enc}{_dates_enc}&contact=")),
                field_id="payments-contact",
            ),
            select_field(
                "method", t("label.method"), methods, method_filter,
                on_change=call("celerpGoWith", THIS, f"/payments?tab={_tab_enc}&q={_q_enc}&method=",
                               f"&contact={_contact_enc}{_dates_enc}"),
            ),
            *period_fields(date_from, date_to, preset, lang=lang),
            hidden={"tab": tab, "per_page": request.query_params.get("per_page", "")},
            reset_href=f"/payments?tab={_tab_enc}",
            show_apply=preset == "custom", lang=lang, panel_id="payments-filters",
        )
        # An implicit Enter submission must skip the hidden custom dates.
        filters.attrs["onsubmit"] = (
            "this.querySelectorAll('.period-custom[hidden] input').forEach(e=>e.disabled=true)"
        )

        # Table
        def _pay_row(p: dict) -> FT:
            voided = p["status"] == "voided"
            row_cls = "data-row" + (" payment-voided" if voided else "")
            return Tr(
                Td(format_cell(p["date"], "date"), data_col="date"),
                Td(A(p["doc_number"], href=f"/docs/{p['doc_id']}", cls="table-link"), data_col="document"),
                Td(p["contact_name"] or not_set_mark(), data_col="contact"),
                Td(format_cell(p["method"], "badge"), data_col="method"),
                Td(p["reference"] or not_set_mark(), data_col="reference"),
                Td(fmt_money(p["amount"], p.get("currency")), cls="cell--number", data_col="amount"),
                Td(
                    Span(t("doc.voided"), cls="badge badge--void") if voided
                    else Span(t("th.active"), cls="badge badge--active"),
                    data_col="status",
                ),
                cls=row_cls,
            )

        # The table's columns, in order: its headers and its Columns menu (GEN-096).
        pay_columns = _table_columns("date", "document", "contact", "method", "reference", "amount", "status")
        payment_table = Div(Table(
            Thead(Tr(*_column_headers(pay_columns))),
            Tbody(*[_pay_row(p) for p in payments_list]) if payments_list else Tbody(Tr(Td(t("doc.no_payments_found"), colspan="7", cls="empty-state-msg"))),
            cls="data-table sticky-head", id="payments-table",
        ), cls="table-scroll-wrap")

        return await base_shell(
            Div(
                list_page_header(t("documents.payments")),
                tabs,
                list_toolbar(filters, column_manager(pay_columns, "payments",
                                                     layout=(await api.column_layouts(token)).get("payments"),
                                                     table_selector="#payments-table")),
                # The rows fill a tall window over the pinned totals of the payments shown (GEN-069).
                Div(payment_table, list_footer(summary_bar, pay_pager), data_list_fill="1"),
                cls="list-page",
            ),
            title=page_title("documents.payments"),
            nav_active="payments",
            lang=lang,
            request=request,
        )

    def _share_panel(entity_id: str, status: dict, today: str) -> FT:
        """Share modal body. The document's stable link is always shown (dimmed
        while off) with a copy indicator; below it one control row: auto-revoke
        date picker, state light, and a single action button - Share while the
        link is off, Revoke while it is live."""
        from datetime import date as _d, timedelta as _td
        eid = entity_id.replace(":", "-")
        body_id = f"share-body-{eid}"
        active = bool(status.get("active"))
        expired = bool(status.get("expired"))
        view_url = status.get("view_url") or ""
        # A link about to go live gets a sane default lifetime instead of forever.
        expires = (status.get("expires_at") or "") if active else (_d.fromisoformat(today) + _td(days=30)).isoformat()

        if active:
            dot_cls, dot_tip = "share-dot share-dot--live", t("doc.share_live_tip")
        elif expired:
            dot_cls, dot_tip = "share-dot share-dot--expired", t("doc.share_expired_tip")
        else:
            dot_cls, dot_tip = "share-dot", t("doc.share_off_tip")

        url_row = None
        if view_url:
            input_id = f"share-url-{eid}"
            url_row = Div(
                Input(type="text", value=view_url, readonly=True, onclick="this.select()",
                      cls="form-input share-url__input", id=input_id),
                Button(raw_html(_ICON_COPY), type="button", cls="share-url__copy",
                       title=t("btn.copy"), aria_label=t("btn.copy"),
                       onclick=call("celerpCopyField", THIS, input_id)),
                cls="share-url",
            )

        expiry_id = f"share-expiry-{eid}"
        expiry = Label(
            t("doc.share_expires"),
            Input(type="date", name="expires_at", value=expires, id=expiry_id,
                  cls="form-input share-expiry__input",
                  # While the link is live, changing the date applies it directly.
                  **({"hx_post": f"/docs/{entity_id}/share", "hx_target": f"#{body_id}",
                      "hx_swap": "innerHTML", "hx_trigger": "change"} if active else {})),
            cls="share-expiry",
        )
        dot = Span(cls=dot_cls, title=dot_tip)

        if active:
            action = Button(t("btn.revoke"), type="button", hx_delete=f"/docs/{entity_id}/share",
                            hx_target=f"#{body_id}", hx_swap="innerHTML",
                            cls="btn btn--ghost btn--sm share-panel__action")
        else:
            action = Button(t("btn.share"), type="button", hx_post=f"/docs/{entity_id}/share",
                            hx_include=f"#{expiry_id}",
                            hx_target=f"#{body_id}", hx_swap="innerHTML",
                            cls="btn btn--primary btn--sm share-panel__action")
        # One container for both states: a Form here would pick up the generic
        # .modal-dialog form column layout and break the row.
        controls = Div(expiry, dot, action, cls="share-controls")

        return Div(
            P(t("doc.share_hint") if active else t("doc.share_hint_off"), cls="form-hint"),
            *([P(t("doc.share_online_note"), cls="form-hint")] if active else []),
            url_row,
            controls,
        )

    @app.get("/docs/{entity_id}/share")
    async def share_panel_route(request: Request, entity_id: str):
        token = _token(request)
        if not token:
            from starlette.responses import Response as _R
            return _R("", status_code=401, headers={"HX-Redirect": "/login"})
        try:
            return _share_panel(entity_id, await api.get_share_status(token, entity_id), await _company_today(token))
        except APIError as e:
            return _action_error(e)

    @app.post("/docs/{entity_id}/share")
    async def create_share_link_route(request: Request, entity_id: str):
        token = _token(request)
        if not token:
            from starlette.responses import Response as _R
            return _R("", status_code=401, headers={"HX-Redirect": "/login"})
        form = await request.form()
        expires_at = (form.get("expires_at") or "").strip() or None
        try:
            return _share_panel(entity_id, await api.create_share_link(token, entity_id, expires_at), await _company_today(token))
        except APIError as e:
            api.raise_if_signed_out(e)
            return _action_error(e)

    @app.delete("/docs/{entity_id}/share")
    async def revoke_share_link_route(request: Request, entity_id: str):
        token = _token(request)
        if not token:
            from starlette.responses import Response as _R
            return _R("", status_code=401, headers={"HX-Redirect": "/login"})
        try:
            return _share_panel(entity_id, await api.revoke_share_link(token, entity_id), await _company_today(token))
        except APIError as e:
            return _action_error(e)

    # -----------------------------------------------------------------------
    # Fulfillment toggle routes
    # -----------------------------------------------------------------------

    def _line_action_form(form, action: str) -> dict:
        """The selection a line action form names: ``line_id`` per chosen line, and the page's
        key for this action, so the same action sent again is answered with the first result."""
        return {"line_ids": list(form.getlist("line_id")), "idempotency_key": required_operation_key(form, action)}

    async def _line_action_proxy(request: Request, build):
        """Send a line action and answer with a toast saying what it did, shown on the page
        the caller opens next. ``build`` returns the API call and its arguments, plus ``_done``:
        the message key naming the action, with a ``_one`` and a ``_many`` form, and for a
        stock action ``_confirm``, the key of its question. Such an action sent with
        ``dry_run=1`` is the API's preview, answered with the question to ask (``confirm``)
        and its ``binding``, or the action's refusal; nothing changes. Sent with that
        ``binding``, the action refuses anything but what the preview showed: when the lines
        changed meanwhile, nothing changes and the answer is the fresh question, saying so."""
        from starlette.responses import JSONResponse, Response as _R
        token = _token(request)
        if not token:
            return _R("", status_code=401, headers={"HX-Redirect": "/login"})
        form = await request.form()
        try:
            kwargs = build(form)
            send, entity_id, done = kwargs.pop("_send"), kwargs.pop("entity_id"), kwargs.pop("_done")
            confirm = kwargs.pop("_confirm", None)
            if preview := bool(confirm) and form.get("dry_run") == "1":
                kwargs["dry_run"] = True
            elif confirm:
                kwargs["binding"] = form.get("binding") or None
            try:
                answer = await send(token, entity_id, **kwargs)
            except APIError as e:
                if e.status != 409 or not isinstance(e.data, dict) or e.data.get("message_key") != "lines.preview_differs":
                    raise
                fresh = await send(token, entity_id, **{**kwargs, "binding": None, "dry_run": True})
                return JSONResponse({"confirm": f'{t("documents.lines_changed_since_confirm")} '
                                                f'{_preview_confirm(confirm, fresh)}', "binding": fresh["binding"]})
        except ValueError as exc:
            return _action_error(str(exc))
        except APIError as e:
            if e.status == 401:
                raise
            return _action_error(e)
        if preview:
            return JSONResponse({"confirm": _preview_confirm(confirm, answer), "binding": answer["binding"]})
        said = _count_text(done, len(answer.get("acted") or []))
        # Goods another invoice named: say whose, and how much of them it loses, in a notice
        # that stays until it is closed.
        from celerp_docs.doc_constants import OUTCOME_SHOWN
        moved = OUTCOME_SHOWN["taken_from"](answer)
        if reopened := _reopened_toast(answer):
            toast = reopened
        elif moved:
            notice = " ".join([said, *(_lot_taken_text(m, 1) for m in moved)])
            toast = toast_header(_with_notices(notice, answer)[0], "info", persist=True)
        else:
            message, persist = _with_notices(said, answer)
            toast = toast_header(message, "info", persist=persist)
        return _R("", status_code=204, headers=toast)

    @app.post("/docs/{entity_id}/fulfill-lines")
    async def doc_fulfill_lines(request: Request, entity_id: str):
        return await _line_action_proxy(
            request, lambda form: {"_send": api.fulfill_lines, "entity_id": entity_id, "_done": "documents.lines_shipped",
                                   "_confirm": "documents.confirm_set_shipped", **_line_action_form(form, "fulfil")})

    @app.post("/docs/{entity_id}/back-to-memo")
    async def doc_back_to_memo(request: Request, entity_id: str):
        return await _line_action_proxy(
            request, lambda form: {"_send": api.back_to_memo, "entity_id": entity_id,
                                   "_done": "documents.lines_back_to_memo", **_line_action_form(form, "back-to-memo")})

    def _set_available_form(form, entity_id: str, is_list: bool) -> dict:
        import re as _re_qty
        # qty[<line id>] marks a line where only part of what went out is coming back.
        quantities: dict[str, float] = {}
        for key, value in form.multi_items():
            m = _re_qty.match(r"qty\[(.+)\]$", key)
            if not m or not str(value).strip():
                continue
            try:
                quantities[m.group(1)] = api.typed_amount(value)
            except ValueError as refused:
                raise ValueError(api.typed_refusal(refused, t("documents.invalid_returned_quantity", id=m.group(1)))) from None
        return {"_send": api.set_lines_available, "entity_id": entity_id, "_done": "documents.lines_available",
                "_confirm": "documents.confirm_set_available", **_line_action_form(form, "set-available"),
                "quantities": quantities, "is_list": is_list}

    @app.post("/docs/{entity_id}/set-available")
    async def doc_set_available(request: Request, entity_id: str):
        return await _line_action_proxy(
            request, lambda form: _set_available_form(form, entity_id, False))

    @app.post("/lists/{entity_id}/set-available")
    async def list_set_available(request: Request, entity_id: str):
        return await _line_action_proxy(
            request, lambda form: _set_available_form(form, entity_id, True))

    def _reserve_form(form, entity_id: str, is_list: bool) -> dict:
        new_status = form.get("new_status") or "reserved"
        word = "reserved" if new_status == "reserved" else "available"
        return {"_send": api.reserve_lines, "entity_id": entity_id, "_done": f"documents.lines_{word}",
                "_confirm": f"documents.confirm_set_{word}", **_line_action_form(form, new_status),
                "new_status": new_status, "is_list": is_list}

    @app.post("/docs/{entity_id}/reserve-lines")
    async def doc_reserve_lines(request: Request, entity_id: str):
        return await _line_action_proxy(request, lambda form: _reserve_form(form, entity_id, False))

    @app.post("/lists/{entity_id}/reserve-lines")
    async def list_reserve_lines(request: Request, entity_id: str):
        return await _line_action_proxy(request, lambda form: _reserve_form(form, entity_id, True))

    @app.post("/docs/{entity_id}/receive-return")
    async def doc_receive_return(request: Request, entity_id: str):
        import re as _re
        from starlette.responses import Response as _R
        token = _token(request)
        if not token:
            return _R("", status_code=401, headers={"HX-Redirect": "/login"})
        form = await request.form()
        items_raw: dict[int, dict] = {}
        for key, value in form.multi_items():
            m = _re.match(r"items\[(\d+)\]\[(\w+)\]", key)
            if m:
                items_raw.setdefault(int(m.group(1)), {})[m.group(2)] = str(value).strip()
        # A line left empty or at 0 did not come back; any other figure is sent as typed, and
        # the API refuses one below 0 with the step to take.
        rows, items = [], []
        for idx in sorted(items_raw):
            row = items_raw[idx]
            if not row.get("sku"):
                continue
            rows.append(row)
            try:
                qty = api.typed_amount(row.get("quantity") or "0")
                unit_cost = api.typed_amount(row["unit_cost"]) if row.get("unit_cost") else None
            except api.TypedNumberRefused as e:
                return _action_error(t("import.record_refused", entity_id=row["sku"], refusal=str(e)))
            except ValueError:
                return _action_error(t("documents.invalid_returned_quantity", id=row["sku"]))
            if qty:
                items.append({"sku": row["sku"], "quantity": qty,
                              **({"item_id": row["item_id"]} if row.get("item_id") else {}),
                              **({"unit_cost": unit_cost} if unit_cost is not None else {})})
        if not items:
            return _action_error(t("documents.return_nothing_selected"))
        try:
            await api.receive_return(token, entity_id, items, extra=form.get("extra") == "1",
                                     **submitted_operation_key(form))
        except APIError as e:
            if e.status == 401:
                raise
            # What the server needs to know to receive the goods is asked for in the box,
            # keeping what the user entered.
            data = e.data if isinstance(e.data, dict) else {}
            asked = data.get("message_key")
            if asked not in ("documents.err_return_value_needed", "documents.err_return_already_received"):
                return _action_error(e)
            try:
                doc = await api.get_doc(token, entity_id)
            except APIError:
                return _action_error(e)
            sku = (data.get("params") or {}).get("sku") or ""
            for row in rows:
                memo_line = next((r for r in _customer_return_rows(doc) if r["sku"] == row["sku"]), None)
                row.update(name=row.get("name") or (memo_line or {}).get("name") or "",
                           unit=(memo_line or {}).get("unit") or "")
            return _render_receive_return_section(
                doc, rows, value_for=frozenset({sku}) if asked == "documents.err_return_value_needed" else frozenset(),
                notice=data, operation_key=kept_operation_key(form, e),
                confirm_extra=asked == "documents.err_return_already_received" or form.get("extra") == "1")
        try:
            doc = await api.get_doc(token, entity_id)
        except Exception:
            return _R("", status_code=204, headers={"HX-Redirect": f"/docs/{entity_id}"})
        return _render_receive_return_section(doc)

    @app.delete("/docs/{entity_id}/receive-return")
    async def doc_undo_receive_return(request: Request, entity_id: str):
        from starlette.responses import Response as _R
        token = _token(request)
        if not token:
            return _R("", status_code=401, headers={"HX-Redirect": "/login"})
        try:
            await api.undo_receive_return(token, entity_id)
        except APIError as e:
            if e.status == 401:
                raise
            return _action_error(e)
        try:
            doc = await api.get_doc(token, entity_id)
        except Exception:
            return _R("", status_code=204, headers={"HX-Redirect": f"/docs/{entity_id}"})
        return _render_receive_return_section(doc)

    # ── Doc file management (upload / delete / tag / description / download) ──

    async def doc_upload_file(request: Request, entity_id: str):
        resource = "lists" if request.url.path.startswith("/lists/") else "docs"
        file_args = {"resource": resource} if resource == "lists" else {}
        token = _token(request)
        if not token:
            return files_session_expired()
        form = await request.form()
        file = form.get("file")
        if not file or not hasattr(file, "read"):
            return files_error(t("msg.no_file_provided"))
        description = str(form.get("description", "")).strip()
        document_tag = str(form.get("document_tag", "")).strip()
        content = await file.read()
        filename = getattr(file, "filename", "upload")
        content_type = getattr(file, "content_type", "application/octet-stream") or "application/octet-stream"
        try:
            await api.upload_doc_file(token, entity_id, content, filename, content_type, description, document_tag, **file_args)
            doc = await (api.get_list(token, entity_id) if resource == "lists" else api.get_doc(token, entity_id))
        except APIError as e:
            return files_error(error_message(e), e.status)
        return _doc_files_section("list" if resource == "lists" else "doc", entity_id, _enrich_doc_files(doc), doc=doc)

    async def doc_delete_file(request: Request, entity_id: str, file_id: str):
        resource = "lists" if request.url.path.startswith("/lists/") else "docs"
        file_args = {"resource": resource} if resource == "lists" else {}
        token = _token(request)
        if not token:
            return files_session_expired()
        try:
            await api.delete_doc_file(token, entity_id, file_id, **file_args)
            doc = await (api.get_list(token, entity_id) if resource == "lists" else api.get_doc(token, entity_id))
        except APIError as e:
            return files_error(error_message(e), e.status)
        return _doc_files_section("list" if resource == "lists" else "doc", entity_id, _enrich_doc_files(doc), doc=doc)

    async def doc_tag_file(request: Request, entity_id: str, file_id: str):
        resource = "lists" if request.url.path.startswith("/lists/") else "docs"
        file_args = {"resource": resource} if resource == "lists" else {}
        token = _token(request)
        if not token:
            return files_session_expired()
        form = await request.form()
        document_tag = str(form.get("document_tag", "")).strip()
        try:
            await api.tag_doc_file(token, entity_id, file_id, document_tag, **file_args)
            doc = await (api.get_list(token, entity_id) if resource == "lists" else api.get_doc(token, entity_id))
        except APIError as e:
            return files_error(error_message(e), e.status)
        return _doc_files_section("list" if resource == "lists" else "doc", entity_id, _enrich_doc_files(doc), doc=doc)

    async def doc_patch_file_description(request: Request, entity_id: str, file_id: str):
        resource = "lists" if request.url.path.startswith("/lists/") else "docs"
        file_args = {"resource": resource} if resource == "lists" else {}
        token = _token(request)
        if not token:
            return files_session_expired()
        form = await request.form()
        description = str(form.get("description", "")).strip()
        try:
            await api.patch_doc_file_description(token, entity_id, file_id, description, **file_args)
            doc = await (api.get_list(token, entity_id) if resource == "lists" else api.get_doc(token, entity_id))
        except APIError as e:
            return files_error(error_message(e), e.status)
        return _doc_files_section("list" if resource == "lists" else "doc", entity_id, _enrich_doc_files(doc), doc=doc)

    async def doc_gl_impact(request: Request, entity_id: str):
        from starlette.responses import Response as _R
        token = _token(request)
        if not token:
            return _R("", status_code=401)
        try:
            company = await api.get_company(token)
            if not role_has_permission(company.get("settings") or {}, _get_role(request), "view_financial_reports"):
                return _R("", status_code=403)
            data = await api.get_doc_gl_impact(token, entity_id)
        except APIError as e:
            if e.status == 404:
                return Div(id=_gl_impact_dom_id(entity_id))
            return Div(
                H3(t("documents.gl_impact"), cls="section-title"),
                P(error_message(e), cls="flash flash--error"),
                id=_gl_impact_dom_id(entity_id), cls="doc-section",
            )
        return _doc_gl_impact_section(data, entity_id, data.get("currency"))

    app.get("/docs/{entity_id}/gl-impact")(doc_gl_impact)
    app.get("/lists/{entity_id}/gl-impact")(doc_gl_impact)

    async def doc_related(request: Request, entity_id: str):
        from starlette.responses import Response as _R
        token = _token(request)
        if not token:
            return _R("", status_code=401)
        try:
            data = await api.get_related_records(token, entity_id)
        except APIError:
            # Gone, not readable by this role, or its module is off: no card, and nothing of it shown.
            return Div(id=_related_dom_id(entity_id))
        return _doc_related_section(data, entity_id)

    app.get("/docs/{entity_id}/related")(doc_related)
    app.get("/lists/{entity_id}/related")(doc_related)

    async def doc_history_paginated(request: Request, entity_id: str):
        from starlette.responses import Response as _R
        # Docs and Lists share this handler at both doors; the record's kind names the page it lives on.
        page_path = f"/{'lists' if entity_id.startswith('list:') else 'docs'}/{entity_id}"
        token = _token(request)
        if not token:
            return _R("", status_code=401)
        if not entity_id.strip():
            # A blank id is no record; the ledger would read it as no filter at all.
            return _R("", status_code=404)
        # entity_id may contain colons (e.g. "doc:BILL-2605-0003") which break
        # CSS querySelectorAll. Use a safe slug for the DOM id.
        safe_id = entity_id.replace(":", "-").replace("/", "-")
        _DEFAULT_PER_PAGE = 10
        _HISTORY_PAGE_SIZES = (10, 20, 50, 100)
        from urllib.parse import parse_qsl, urlencode, urlsplit
        from ui.components.activity import (
            HISTORY_FILTERS, filter_history, history_choices, history_cursor, history_query, history_rows,
            history_table, quiet_history,
        )
        from ui.components.table import cursor_pager
        qp = request.query_params
        # The filters ride in the document page's URL. The card's first load reads them from it
        # (HX-Current-URL); a filter or page change sends them along and pushes them back.
        current = urlsplit(request.headers.get("HX-Current-URL") or "")
        page_params = dict(parse_qsl(current.query)) if current.path == page_path else {}
        filters = {k: (qp.get(k) if k in qp else page_params.get(k, "")) for k in HISTORY_FILTERS}
        filters = {k: v for k, v in filters.items() if v}
        per_page = min(per_page_value(qp.get("per_page"), _DEFAULT_PER_PAGE), _HISTORY_PAGE_SIZES[-1])
        # One page of the document's history, filtered by the ledger; the choices cover all of it.
        (page, facets), category_names = await asyncio.gather(
            api.entity_history(token, entity_id, history_query(filters), limit=per_page, cursor=history_cursor(qp)),
            api.get_category_labels(token))
        # A Documents page: it opens only while the company can open Documents.
        rows = quiet_history(filter_history(
            history_rows(page["items"], category_names=category_names, docs_on=True), filters))
        dom_id = f"doc-history-{safe_id}"
        # "Showing n of N" events, with Show all (the largest page) while more are left. n counts the
        # events this page shows (quiet_history hides some it read); N is the record's whole history,
        # so it stays the same on every page.
        total = int(page.get("total") or 0)
        read = len(page.get("items") or [])
        shown = len({r["id"] for r in rows})
        show_all = (Button(t("activity.show_all"), type="button", cls="btn btn--ghost btn--sm",
                           hx_get=f"{page_path}/history?" + urlencode({"per_page": _HISTORY_PAGE_SIZES[-1], **filters}),
                           hx_target=f"#{dom_id}", hx_swap="outerHTML")
                    if total > read and per_page < _HISTORY_PAGE_SIZES[-1] else None)
        footer = Div(
            Div(Span(t("activity.showing_n_of_total", n=shown, total=total), cls="text-muted"), show_all,
                cls="history-count gap-sm", data_pane_count=total),
            cursor_pager(
                page, per_page,
                lambda cursor, l: f"{page_path}/history?" + urlencode({**cursor, "per_page": l, **filters}),
                page_sizes=_HISTORY_PAGE_SIZES, hx_target=f"#{dom_id}",
            ),
        )
        card = history_table([], rows=rows, choices=history_choices(facets), filters=filters,
                             filter_url=f"{page_path}/history", filter_target=f"#{dom_id}",
                             footer=footer, section_id=dom_id)
        headers = {}
        if "hist_event" in qp or "hist_field" in qp or "hist_who" in qp:
            kept = {k: v for k, v in page_params.items() if k not in HISTORY_FILTERS}
            query = urlencode({**kept, **filters})
            headers["HX-Push-Url"] = page_path + (f"?{query}" if query else "")
        return html_response(card, headers=headers)

    app.get("/docs/{entity_id}/history")(doc_history_paginated)
    app.get("/lists/{entity_id}/history")(doc_history_paginated)

    async def doc_files_section(request: Request, entity_id: str):
        resource = "lists" if request.url.path.startswith("/lists/") else "docs"
        token = _token(request)
        if not token:
            return files_session_expired()
        qp = request.query_params
        try:
            doc = await (api.get_list(token, entity_id) if resource == "lists" else api.get_doc(token, entity_id))
        except APIError as e:
            return files_error(error_message(e), e.status)
        return _doc_files_section("list" if resource == "lists" else "doc", entity_id, _enrich_doc_files(doc), doc=doc,
            page=_page_number(request),
            sort_dir=qp.get("sort_dir", "desc"),
            tag_filter=qp.get("tag_filter", ""),
            date_from=qp.get("date_from", ""),
            date_to=qp.get("date_to", ""),
            search=qp.get("search", ""),
        )

    async def doc_download_file(request: Request, entity_id: str, file_id: str):
        from starlette.responses import Response as _R
        resource = "lists" if request.url.path.startswith("/lists/") else "docs"
        file_args = {"resource": resource} if resource == "lists" else {}
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        try:
            r = await api.download_doc_file(token, entity_id, file_id, **file_args)
        except APIError as e:
            return _action_error(e)
        return _R(content=r.content, status_code=r.status_code, headers=dict(r.headers))

    attachment_sender("/docs/{entity_id}/files", "edit_documents")
    attachment_sender("/lists/{entity_id}/files", "edit_documents")
    app.post("/docs/{entity_id}/files")(doc_upload_file)
    app.post("/lists/{entity_id}/files")(doc_upload_file)
    app.delete("/docs/{entity_id}/files/{file_id}")(doc_delete_file)
    app.delete("/lists/{entity_id}/files/{file_id}")(doc_delete_file)
    app.post("/docs/{entity_id}/files/{file_id}/tag")(doc_tag_file)
    app.post("/lists/{entity_id}/files/{file_id}/tag")(doc_tag_file)
    app.post("/docs/{entity_id}/files/{file_id}/description")(doc_patch_file_description)
    app.post("/lists/{entity_id}/files/{file_id}/description")(doc_patch_file_description)
    app.get("/docs/{entity_id}/files/_section")(doc_files_section)
    app.get("/lists/{entity_id}/files/_section")(doc_files_section)
    app.get("/docs/{entity_id}/files/{file_id}/download")(doc_download_file)
    app.get("/lists/{entity_id}/files/{file_id}/download")(doc_download_file)

    @app.get("/lists")
    async def lists_page(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        from ui.routes.settings import _check_permission
        denied = await _check_permission(request, "view_documents", page_view=True)
        if denied:
            return denied
        state = _list_page_state(request)
        q = state.get("q", "")
        list_type = state.get("type", "")
        page = _page_number(request)
        per_page = per_page_value(state.get("per_page"), _PER_PAGE)
        company = await _get_company(token)
        date_from, date_to, preset = await _list_page_dates(request, state, company)
        try:
            lists, filtered_total, summary = await _list_results(token, state, date_from, date_to, page, per_page)
        except APIError as e:
            if e.status == 401:
                raise
            lists, summary, filtered_total = [], {}, 0
        lang = get_lang(request)
        _role = _get_role(request)
        _settings = company.get("settings") or {}
        _new_url, _ = _new_list_target(list_type)
        if list_type == "audit":
            _new_btn = A(_new_list_label(list_type, lang), href=safe_url(_new_url), cls="btn btn--primary")
        elif list_type == "shipping_doc":
            _new_btn = Button(_new_list_label(list_type, lang), hx_post=_new_url,
                              hx_swap="none", cls="btn btn--primary", data_tip=t("documents.new_shipping_doc_tooltip"))
        else:
            _new_btn = Button(_new_list_label(list_type, lang), hx_post=_new_url, hx_swap="none", cls="btn btn--primary", data_tip=t("documents.new_list_tooltip"))
        export_link = _export_link("lists", state, role_has_permission(_settings, _role, "import_export_data"))
        _show_cost = role_has_permission(_settings, _role, "view_inventory_costs")
        return await base_shell(
            Div(
                list_page_header(
                    _lists_page_heading(list_type, lang),
                    _new_btn if role_has_permission(_settings, _role, "edit_documents") else "",
                    export_link,
                    A(import_icon(), t("btn.import"), href="/lists/import", cls="btn btn--secondary", data_import_hint=True) if role_has_permission(_settings, _role, "import_export_data") else "",
                ),
                _list_cards(state, summary, currency=company.get("currency")),
                # A stock count, transfer or write-off is made out to no customer and carries no money.
                # Quotations is a sales page: no other list type belongs there, so its Type dropdown
                # would offer one value and is dropped (GEN-095). Stock lists keep theirs to switch type.
                _list_filters(state, date_from, date_to, preset, lang, type_locked=list_type == "quotation",
                              columns=column_manager(_list_columns(any(d.get("has_weight") for d in lists), list_type, _show_cost), "lists",
                                                     layout=(await api.column_layouts(token)).get("lists"),
                                                     table_selector="#list-table"), **({
                    "parties": await _party_options(token, state, "customer"), "currencies": summary.get("currencies") or [],
                } if _made_out_to_customer(list_type) else {})),
                # Self-explanatory page: the shipping type says what these are and what to do next.
                (P(t("lists.shipping_intro", lang), cls="section-hint") if list_type == "shipping_doc" else ""),
                _lists_content(state, lists, filtered_total, page, per_page, lang, date_from, date_to, _show_cost),
                cls="list-page",
            ),
            title=page_title(_list_nav(list_type)[0]),
            nav_active=_list_nav(list_type)[1],
            request=request,
        )

    # A new list is created by POST /lists/create-blank; a GET only opens the lists.
    @app.route("/lists/new", methods=["GET", "POST"])
    async def lists_new_redirect(request: Request):
        return RedirectResponse("/lists", status_code=302)

    @app.get("/lists/search")
    async def lists_search(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        state = _list_page_state(request)
        page = _page_number(request)
        company = await _get_company(token)
        date_from, date_to, preset = await _list_page_dates(request, state, company)
        per_page = per_page_value(state.get("per_page"), _PER_PAGE)
        try:
            lists, filtered_total, summary = await _list_results(token, state, date_from, date_to, page, per_page)
        except APIError as e:
            if e.status == 401:
                raise
            logger.warning("API error on lists_search: %s", e.detail)
            lists, filtered_total, summary = [], 0, {}
        lang = get_lang(request)
        settings, role = company.get("settings") or {}, _get_role(request)
        can_export = role_has_permission(settings, role, "import_export_data")
        show_cost = role_has_permission(settings, role, "view_inventory_costs")
        return search_results(
            _lists_content(state, lists, filtered_total, page, per_page, lang, date_from, date_to, show_cost),
            "/lists?" + _state_query(state),
            _list_cards(state, summary, oob=True, currency=company.get("currency")),
            _export_link("lists", state, can_export, oob=True),
        )

    @app.get("/lists/export/csv")
    async def lists_export_csv(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)

        from ui.streaming import ClosingStreamingResponse
        state = _list_page_state(request)
        try:
            company = await api.get_company(token)
            date_from, date_to, _preset = await _list_page_dates(request, state, company)
            stream, headers = await api.export_lists_csv(
                token, _list_api_params(state, date_from, date_to, limit=None),
            )
        except APIError as e:
            return api.refusal_response(e)
        out_headers = {"Content-Disposition": "attachment; filename=lists.csv"}
        if "content-length" in headers:
            out_headers["Content-Length"] = headers["content-length"]
        return ClosingStreamingResponse(stream, media_type="text/csv", headers=out_headers)

    @app.post("/lists/create-blank")
    async def create_blank_list(request: Request):
        from starlette.responses import Response as _R
        token = _token(request)
        if not token:
            return _R("", status_code=401, headers={"HX-Redirect": "/login"})
        _lt = request.query_params.get("type") or "quotation"
        if _lt not in _LIST_TYPES:
            return _R("", status_code=422)
        try:
            result = await api.create_list(token, {"list_type": _lt, "status": "draft"})
            entity_id = result.get("entity_id") or result.get("id", "")
        except APIError as e:
            logger.warning("API error on create_blank_list: %s", e.detail)
            return api.refusal_response(e)
        return _R("", status_code=204, headers={"HX-Redirect": f"/lists/{entity_id}"})

    @app.post("/lists/from-items")
    async def list_from_items_modal(request: Request):
        """Modal: choose to create new draft list or add to existing."""
        token = _token(request)
        if not token:
            from starlette.responses import Response as _R
            return _R("", status_code=401, headers={"HX-Redirect": "/login"})
        form = await request.form()
        entity_ids = [v.strip() for v in form.getlist("selected") if v.strip()]
        if not entity_ids:
            return Div(P(t("flash.no_items_selected"), cls="flash flash--warning"), id="bulk-action-result")
        try:
            drafts_resp = await api.list_lists(token, {"status": "draft", "limit": 20})
            drafts = drafts_resp.get("items", [])
        except APIError:
            drafts = []
        hidden_items = [Input(type="hidden", name="selected", value=eid) for eid in entity_ids]
        return _send_to_modal(t("documents.doc_list"), "/lists/from-items/new", "/lists/from-items/add",
                              "/lists/from-items/search", drafts, hidden_items, "list")

    @app.post("/lists/from-items/new")
    async def create_list_from_items(request: Request):
        """Create a draft list pre-populated with line items from selected inventory items."""
        from starlette.responses import Response as _R
        token = _token(request)
        if not token:
            return _R("", status_code=401, headers={"HX-Redirect": "/login"})
        form = await request.form()
        entity_ids = [v.strip() for v in form.getlist("selected") if v.strip()]
        if not entity_ids:
            return Div(P(t("flash.no_items_selected"), cls="flash flash--warning"), id="modal-container")
        try:
            line_items = await _line_items_from_inventory(token, entity_ids)
            result = await api.create_list(token, {
                "list_type": "quotation",
                "status": "draft",
                "line_items": line_items,
            })
            list_id = result.get("entity_id") or result.get("id", "")
        except APIError as e:
            api.raise_if_signed_out(e)
            return Div(P(error_message(e), cls="flash flash--error"), id="modal-container")
        return _R("", status_code=204, headers={"HX-Redirect": f"/lists/{list_id}"})

    @app.post("/lists/from-items/add")
    async def add_items_to_list(request: Request):
        """Append line items from selected inventory to an existing list."""
        from starlette.responses import Response as _R
        token = _token(request)
        if not token:
            return _R("", status_code=401, headers={"HX-Redirect": "/login"})
        form = await request.form()
        entity_ids = [v.strip() for v in form.getlist("selected") if v.strip()]
        target_id = str(form.get("target_id", "")).strip()
        if not entity_ids or not target_id:
            return Div(P(t("label.no_items_or_target_selected"), cls="flash flash--warning"), id="modal-container")
        try:
            new_lines = await _line_items_from_inventory(token, entity_ids)
            lst = await api.get_list(token, target_id)
            existing_lines = lst.get("line_items") or []
            combined = existing_lines + new_lines
            subtotal = sum(l.get("quantity", 0) * l.get("unit_price", 0) for l in combined)
            # A line_items replacement is version-guarded: pass the version we just read so a
            # concurrent edit between this GET and the save is rejected, never silently overwritten.
            await api.patch_list(token, target_id, {
                "line_items": combined,
                "subtotal": subtotal,
                "total": subtotal,
            }, expected_version=lst.get("version"))
        except APIError as e:
            api.raise_if_signed_out(e)
            return Div(P(error_message(e), cls="flash flash--error"), id="modal-container")
        return _R("", status_code=204, headers={"HX-Redirect": f"/lists/{target_id}"})

    @app.get("/lists/from-items/search")
    async def list_from_items_search(request: Request):
        """HTMX search endpoint for the list picker dropdown."""
        token = _token(request)
        if not token:
            return Div()
        q = request.query_params.get("q", "").strip()
        try:
            resp = await api.list_lists(token, {"q": q, "limit": 20} if q else {"status": "draft", "limit": 20})
            items = resp.get("items", [])
        except APIError:
            items = []
        return _send_to_option_list(items, "list")

    @app.get("/lists/new-audit")
    async def list_new_audit_page(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        try:
            locations = (await api.get_locations(token)).get("items", [])
        except APIError as e:
            # A failed read is said as such, never as "no locations".
            api.raise_if_signed_out(e)
            return await base_shell(
                page_header(t("documents.new_audit_title")),
                P(error_message(e), cls="flash flash--error"),
                title=page_title("documents.new_audit_title"), nav_active="audits", request=request,
            )
        if not locations:
            return await base_shell(
                page_header(t("documents.new_audit_title")),
                P(t("documents.audit_no_locations"), cls="empty-state"),
                title=page_title("documents.new_audit_title"), nav_active="audits", request=request,
            )
        loc_options = [(l.get("id"), l.get("name") or l.get("id")) for l in locations]
        form = Form(
            Div(
                Label(t("label.location"), cls="form-label"),
                searchable_select("location_id", loc_options, placeholder=t("documents.search_location")),
                P(t("documents.audit_prepopulate_hint"), cls="hint"),
                cls="form-group",
            ),
            Button(t("documents.start_audit"), type="submit", cls="btn btn--primary"),
            hx_post="/lists/new-audit", cls="form-card",
        )
        return await base_shell(
            page_header(t("documents.new_audit_title"),
                        A(t("documents.all_audits"), href="/lists?type=audit", cls="btn btn--sm btn--secondary")),
            P(t("documents.audit_pick_location_hint"), cls="hint"),
            form,
            title=page_title("documents.new_audit_title"), nav_active="audits", request=request,
        )

    @app.post("/lists/new-audit")
    async def list_create_audit(request: Request):
        from starlette.responses import Response as _R
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        form = await request.form()
        location_id = str(form.get("location_id", "")).strip()
        if not location_id:
            return api.refusal_response(APIError(400, t("flash.no_location_selected")))
        try:
            res = await api.create_audit(token, location_id)
        except APIError as e:
            return api.refusal_response(e)
        return _R("", status_code=204, headers={"HX-Redirect": f"/lists/{res['id']}"})

    @app.get("/lists/{entity_id}")
    async def list_detail(request: Request, entity_id: str):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)

        # One bounded page of lines. A large list rendered every stored line in one
        # pass; instead read the requested window (limit hard-capped at 100) and render
        # only that page, with a pager to reach the rest. Off-page lines stay in place -
        # this only bounds what is fetched and rendered per request.
        _line_offset, _line_limit = _line_window(request.query_params)
        try:
            resp = await api.get_list_page(token, entity_id, offset=_line_offset, limit=_line_limit)
        except APIError as e:
            if e.status == 404:
                return html_response((H2(t("documents.list_not_found")), P(A(t("documents.back_to_lists"), href="/lists"))),
                                     status_code=404)
            raise
        lst = resp.get("list", {}) or {}
        lst["line_items"] = resp.get("items", []) or []
        lst["line_holds"] = resp.get("line_holds") or {}
        _line_total = resp.get("total", len(lst["line_items"]))

        # Inject doc_type so _doc_detail() treats it as a list
        lst.setdefault("doc_type", "list")

        if not lst.get("issue_date"):
            lst["issue_date"] = lst.get("created_at") or lst.get("date")

        # Inject company fields
        lst = await _merge_company_letterhead(token, lst)

        # Fetch price lists
        price_lists: list[dict] = []
        try:
            price_lists = await api.get_price_lists(token)
        except Exception:
            pass

        _co = await _get_company(token)
        tz: str = _co.get("timezone") or "UTC"
        _ident_mode = _ident_mode_from(_co)
        _co_settings: dict = _co.get("settings") or {}
        _co_connectors: set[str] = set()
        try:
            _co_connectors = await doc_detail_connectors(_co)
        except Exception:
            pass
        company_taxes: list[dict] = []
        try:
            company_taxes = await api.get_document_taxes(token, lst["doc_type"], tax_day(lst))
        except Exception:
            pass

        list_notes: list[dict] = []
        try:
            list_notes = await api.list_list_notes(token, entity_id)
        except Exception:
            pass

        # Item metadata for the list lines: On-hand (audit/write-off), the Status
        # column (reservable lists) and PCS/WEIGHT measure editability (a list is an
        # invoice-layout doc type, so every line renders its measures from item meta).
        # The page response enriches the page's ids in the same call, so no follow-up
        # metadata round-trip is made; if the server omits item_meta (older server) the
        # maps stay empty and the lines render from their stored values.
        item_meta_map, item_status_map, item_status_doc_map = _enrich_line_meta(
            lst.get("line_items", []), resp.get("item_meta"), _co_settings, _ident_mode)
        from celerp.services.shipping import backfill_item_customs
        for _li in lst["line_items"]:
            _item = (resp.get("item_meta") or {}).get(_li.get("item_id") or _li.get("entity_id") or "")
            if _item:
                backfill_item_customs(_li, _item, lst)

        ref = lst.get("ref_id") or entity_id
        type_name = list_type_label(lst.get("list_type"))
        # Locations feed the transfer "Move all to" dropdown; relay state gates the quotation Send
        # modal (same as documents).
        try:
            _list_locations = (await api.get_locations(token)).get("items", [])
        except APIError as e:
            api.raise_if_signed_out(e)
            _list_locations = []
        _list_share = False
        _list_share_active = False
        _ls_error: bool = False
        _ls_used: int = 0
        _ls_quota: int = 0
        _ls_resets_on: str | None = None
        try:
            _ls_status = await api.get_relay_status(token)
            _ls_error = _relay_rejected(_ls_status)
            _list_share = bool(_ls_status.get("public_url")) and not _ls_error
            _ls_used = int(_ls_status.get("email_used") or 0)
            _ls_quota = int(_ls_status.get("email_quota") or 0)
            _ls_resets_on = _ls_status.get("email_resets_on")
        except Exception:
            pass
        if _list_share:
            try:
                _list_share_active = bool((await api.get_share_state(token, entity_id)).get("active"))
            except Exception:
                pass
        # A write-off list enters each line's destination account on-page, so it needs the chart of
        # accounts for the picker. Fetched only for this type - other lists have no account column.
        _chart_accounts: list[dict] = []
        if (lst.get("list_type") or "") == "writeoff":
            try:
                _chart_accounts = (await api.get_chart(token)).get("items", [])
            except Exception:
                _chart_accounts = []
        _detail = _doc_detail(lst, column_prefs=await api.column_layouts(token), price_lists=price_lists, tz=tz, company_taxes=company_taxes, role=_get_role(request), settings=_co_settings, connected_connectors=_co_connectors,
                        notes=list_notes, item_status_map=item_status_map, item_status_doc_map=item_status_doc_map, item_meta_map=item_meta_map, locations=_list_locations,
                        email_used=_ls_used, email_quota=_ls_quota, email_resets_on=_ls_resets_on, share_enabled=_list_share, share_active=_list_share_active,
                        chart_accounts=_chart_accounts,
                        line_identifier_mode=_ident_mode, relay_error=_ls_error,
                        line_offset=_line_offset, line_total=_line_total, line_limit=_line_limit,
                        item_locations=[(_it or {}).get("location_id") for _it in (resp.get("item_meta") or {}).values()])
        _total_notice = await _list_total_notice(token, entity_id, lst)
        _type = lst.get("list_type") or ""
        _type_page = (t(_list_nav(_type)[0]), f"/lists?type={_type}") if _type in _LIST_NAV else (t("nav.lists"), "/lists")
        return await base_shell(
            breadcrumbs([(t("nav.dashboard"), "/dashboard"), _type_page, (f"{type_name} {ref}", None)]),
            page_header(Span(f"{type_name} {ref}", " ", status_chip("list", _list_status_key(lst)))),
            *([_total_notice] if _total_notice is not None else []),
            _detail,
            title=f"{type_name} {ref} - Celerp",
            nav_active=_list_nav(_type)[1],
            request=request,
        )

    @app.get("/lists/{entity_id}/field/{field}/edit")
    async def list_field_edit(request: Request, entity_id: str, field: str):
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        _settings = (await api.get_company(token)).get("settings") or {}
        if not role_has_permission(_settings, _get_role(request), "edit_documents"):
            return await list_field_display(request, entity_id, field)
        try:
            lst = await api.get_list(token, entity_id)
        except APIError as e:
            api.raise_if_signed_out(e)
            return P(error_message(e), cls="cell-error")
        value = str(lst.get(field, "") or "")
        restore_url = f"/lists/{entity_id}/field/{field}/display"
        patch_url = f"/lists/{entity_id}/field/{field}"
        cell = {"url": restore_url, "target": ".editable-cell"}
        esc_js = call("celerpCellKey", THIS, EVENT, cell)
        key_js = call("celerpCellKey", THIS, EVENT, {**cell, "enter": "blur"})
        if field == "list_type":
            input_el = Select(
                *[Option(list_type_label(lt), value=lt, selected=(lt == value)) for lt in _LIST_TYPES],
                name="value",
                cls="cell-input cell-input--select", autofocus=True,
                onchange=call('_celerpPatchListField', THIS, patch_url, lst.get('status') == 'draft'),
                onkeydown=esc_js,
            )
        elif field in _LIST_DATE_FIELDS or field in ("issue_date",):
            input_el = Input(
                type="date", name="value", value=value[:10] if value else "",
                cls="cell-input", autofocus=True,
                onblur=call("celerpLater", 200, "_celerpPatchListField", THIS, patch_url),
                onkeydown=key_js,
            )
        elif field in ("contact_id", "contact_company_name"):
            # A List's party is a customer, chosen exactly as on a sales document.
            input_el = await _contact_picker(
                token, resource="list", entity_id=entity_id, field=field,
                value=str(lst.get("contact_id") or ""), contact_type="customer",
            )
        elif field == "status":
            # Status is lifecycle-driven (finalize / terminal actions), not freely set; this branch
            # only survives for any legacy cell that still mounts it. Offer the uniform spine.
            input_el = Select(
                *[Option(display_enum(s, "doc_status"), value=s, selected=(s == value)) for s in _LIST_STATUSES],
                name="value",
                cls="cell-input cell-input--select", autofocus=True,
                onchange=call('_celerpPatchListField', THIS, patch_url),
                onkeydown=esc_js,
            )
        else:
            input_el = Input(
                type="text", name="value", value=value,
                cls="cell-input", autofocus=True,
                onblur=call("celerpLater", 200, "_celerpPatchListField", THIS, patch_url),
                onkeydown=key_js,
            )
        return Div(input_el, cls="editable-cell editable-cell--editing")

    @app.get("/lists/{entity_id}/field/{field}/display")
    async def list_field_display(request: Request, entity_id: str, field: str):
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        try:
            lst = await api.get_list(token, entity_id)
        except APIError as e:
            return P(error_message(e), cls="cell-error")
        value = _resolve_contact_display(lst, field) if field == "contact_id" else lst.get(field)
        return _doc_display_cell(entity_id, field, value, "list")

    @app.patch("/lists/{entity_id}/field/{field}")
    async def list_field_patch(request: Request, entity_id: str, field: str):
        from starlette.responses import Response as _R
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        form = await request.form()
        value = str(form.get("value", ""))
        # The type can change while draft OR issued — it goes through its own endpoint (allows
        # finalized, re-freezes audit on-hand). It restructures the whole column set, so re-render the
        # page (HX-Redirect, the codebase's idiom for structural list changes) rather than swap a cell.
        if field == "list_type":
            try:
                await api.change_list_type(token, entity_id, value)
            except APIError as e:
                api.raise_if_signed_out(e)
                return _action_error(e)
            return _R("", status_code=204, headers={"HX-Redirect": f"/lists/{entity_id}"})
        if field == "contact_id":
            if value == "__new__":
                return _R("", status_code=204, headers={"HX-Redirect": "/contacts/customers"})
            try:
                # The backend copies the customer's details, currency and prices in the same save.
                await api.patch_list(token, entity_id, {"contact_id": value}, expected_version=_form_version(form))
            except APIError as e:
                return _action_error(e)
            # Customer details and repriced lines change together - re-render the page.
            return _R("", status_code=204, headers={"HX-Redirect": f"/lists/{entity_id}"})
        try:
            result = await api.patch_list(token, entity_id, {field: value})
            lst = await api.get_list(token, entity_id)
        except APIError as e:
            return _action_error(e)
        cell = _doc_display_cell(entity_id, field, lst.get(field), "list")
        return html_response(cell, headers={"HX-Trigger": _json.dumps({
                "celerpListVersion": {"version": result.get("version")},
            })})

    @app.post("/lists/{entity_id}/lines")
    async def save_list_lines(request: Request, entity_id: str):
        from starlette.responses import JSONResponse
        token = _token(request)
        if not token:
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": "Invalid JSON"}, status_code=400)
        page = body.get("line_items", [])
        try:
            offset = max(0, int(body.get("offset", 0)))
        except (TypeError, ValueError):
            offset = 0
        try:
            original_count = max(0, int(body.get("original_count", len(page))))
        except (TypeError, ValueError):
            original_count = len(page)
        expected_version = body.get("expected_version")
        try:
            # Save only the submitted page slice: the server replaces the stored window
            # [offset, offset+original_count) under a row lock and recomputes totals from the full
            # merged array, so off-page rows are never disturbed and a shorter page truncates.
            result = await api.patch_list_line_page(token, entity_id, [_typed_line(li) for li in page], offset,
                                                    original_count, expected_version)
        except APIError as e:
            if e.status == 401:
                raise
            # A stale expected_version means someone else saved this list first; surface it
            # structurally (code, not English text) so the page can prompt a reload.
            if error_code(e) == "stale_version":
                return JSONResponse({"code": "stale_version", "error": error_message(e)}, status_code=409)
            return JSONResponse({"error": error_message(e)}, status_code=e.status)
        except ValueError:  # a price typed as text that is no number
            return JSONResponse({"error": t("documents.enter_a_number")}, status_code=422)
        saved = {"ok": True, "version": result.get("version"), "line_ids": _sent_line_ids(page)}
        # As on a document: the page shows the money the API just computed, never its own copy.
        try:
            lst = await api.get_list(token, entity_id)
        except APIError as e:
            if e.status == 401:
                raise
            return JSONResponse({**saved, "error": error_message(e)})
        return JSONResponse({**saved, "money": _doc_money({"doc_type": "list", **lst})})

    @app.post("/lists/{entity_id}/action/{action}")
    async def list_action(request: Request, entity_id: str, action: str):
        from starlette.responses import Response as _R
        token = _token(request)
        if not token:
            return _R("", status_code=401, headers={"HX-Redirect": "/login"})
        done = ""
        try:
            form = await request.form()
            if action == "finalize":
                await api.finalize_list(token, entity_id)
            elif action == "revert_to_draft":
                await api.revert_list(token, entity_id)
            elif action == "void":
                reason = str(form.get("reason", "")).strip() or None
                await api.void_list(token, entity_id, reason)
            elif action == "delete":
                await api.delete_list(token, entity_id)
                list_type = str(form.get("list_type", "")).strip() or "quotation"
                return _R("", status_code=204, headers={"HX-Redirect": f"/lists?type={list_type}"})
            elif action == "duplicate":
                result = await api.duplicate_list(token, entity_id)
                return _R("", status_code=204, headers={"HX-Redirect": f"/lists/{result.get('id') or result.get('entity_id')}"})
            elif action == "convert-invoice":
                result = await api.convert_list(token, entity_id, "invoice")
                return _R("", status_code=204, headers={"HX-Redirect": f"/docs/{result['target_doc_id']}"})
            elif action == "convert-memo":
                result = await api.convert_list(token, entity_id, "memo")
                return _R("", status_code=204, headers={"HX-Redirect": f"/docs/{result['target_doc_id']}"})
            elif action == "move":
                to_loc = str(form.get("to_location_id", "")).strip()
                if not to_loc:
                    return _action_error(t("documents.pick_destination_location"))
                await api.move_transfer(token, entity_id, to_loc)
            elif action == "send":
                sent_to = str(form.get("sent_to", "")).strip()
                if not sent_to:  # no relay recipient -> point at relay setup (mirrors docs)
                    return _R("", status_code=204, headers={"HX-Redirect": "/settings/general?tab=cloud-relay"})
                await api.send_list(token, entity_id, {
                    "sent_to": sent_to, "sent_via": "email",
                    "cc": str(form.get("cc", "")).strip() or None,
                    "bcc": str(form.get("bcc", "")).strip() or None,
                    "subject": str(form.get("subject", "")).strip() or None,
                    "message": str(form.get("message", "")).strip() or None,
                })
            elif action == "mark_sent":
                await api.send_list(token, entity_id, {"sent_via": "manual"})
                done = t("documents.marked_as_sent")
            elif action == "unmark_sent":
                await api.unmark_list_sent(token, entity_id)
                done = t("documents.sent_marker_cleared")
            elif action in ("adjust", "undo-adjust", "write-off", "undo-write-off",
                            "recalculate-total", "restore-total"):
                await api.list_action(token, entity_id, action)
            else:
                return _R("", status_code=400)
        except APIError as e:
            if e.status == 401:
                raise
            if isinstance(e.data, dict) and e.data.get("code") == "list_old_rule_total":
                return _action_error(error_message(e), action={
                    "href": "#list-old-rule-notice", "label": t("documents.btn_recalculate_total")})
            return _action_error(e)
        # The page reloads to show the new state; the shell keeps the toast across that redirect.
        return _R("", status_code=204, headers={"HX-Redirect": f"/lists/{entity_id}",
                                                **(toast_header(done, "success") if done else {})})

    async def _audit_line_tbody(token: str, entity_id: str, offset: int, limit: int) -> FT:
        """Render the editable audit tbody for #line-body swap.

        Reads the page the user is viewing (offset/limit as the pager rendered it), so the swapped
        rows always match the pager around them, and enriches the On-hand column from the
        item_meta that page carries, never pulling the whole list through the unbounded read.
        It emits the shared editable row set.
        """
        resp = await api.get_list_page(token, entity_id, offset=offset, limit=limit)
        lst = resp.get("list", {}) or {}
        line_items = resp.get("items", []) or []
        # On-hand comes from the page's own item_meta (quantity), so no extra metadata round-trip is
        # made; if the server omits item_meta the map stays empty and On-hand shows "--".
        item_meta_map, status_map, status_doc_map = _enrich_line_meta(
            line_items, resp.get("item_meta"), {})
        holds = resp.get("line_holds") or {}

        # This fast tbody swap only runs for a finalized audit (the locked counting manifest); a draft
        # audit reloads instead. Counts are editable only while finalized.
        _counted_editable = lst.get("status") == _LF
        _ident_mode = await _line_identifier_mode(token)
        rows = [_audit_editable_row(entity_id, li, item_meta_map, status_map, status_doc_map, holds,
                                    _counted_editable, _ident_mode) for li in line_items]
        if not rows:
            rows = [Tr(Td(t("documents.no_items_scan"), colspan="4", cls="empty-row"))]
        return Tbody(*rows, id="line-body")

    def _audit_editable_row(audit_id: str, li: dict, item_meta_map: dict, status_map: dict, status_doc_map: dict,
                            holds: dict, counted_editable: bool = True, line_identifier_mode: str = "sku") -> FT:
        """Shared audit row builder for the finalized-audit scan re-render. On-hand prefers the
        snapshot frozen at Finalize (else live); Counted is click-to-edit only while counting.
        The status cell reads ``status_map``/``status_doc_map`` and the audit's ``holds``."""
        from ui.components.table import EMPTY as _EMPTY
        item_key = li.get("item_id") or li.get("entity_id") or ""
        audited = li.get("audited_at") is not None
        adjusted = bool(li.get("adjusted"))
        onhand = li.get("on_hand")
        if onhand is None:
            onhand = item_meta_map.get(item_key, {}).get("quantity")
        counted = li.get("counted_qty")
        counted_display = f"{float(counted):g}" if counted is not None else _EMPTY
        edit_url = f"/lists/{audit_id}/line/{item_key}/counted/edit"

        onhand_td = Td(f"{float(onhand):g}" if onhand is not None else "--", cls="cell--number col-onhand")
        if counted_editable:
            counted_td = Td(
                Div(
                    Span(counted_display,
                         hx_get=edit_url,
                         hx_target="closest .editable-cell",
                         hx_swap="outerHTML",
                         cls="editable-cell",
                         title=t("documents.click_to_edit_count")),
                    cls="editable-cell",
                ),
                cls="cell--number col-counted",
            )
        else:
            counted_td = Td(counted_display, cls="cell--number col-counted")
        qty = float(li.get("quantity", 0) or 0)
        row_cls = "data-row--adjusted" if adjusted else ("data-row--audited" if audited else "")
        # Must mirror the editable header's FULL column structure (checkbox + hidden money cells) so
        # the scan-swapped tbody stays aligned. Audit identity is static text (never inputs); the
        # money/total cells are empty placeholders hidden by the doc-lines--no-money CSS.
        _ident_1st, _ident_2nd = line_identifier(li, line_identifier_mode)
        return Tr(
            Td(_line_select_box(li),
               cls="col-checkbox li-checkbox-cell"),
            _item_status_badge_cell(status_map.get(item_key, ""), item_key,
                                    status_doc=_line_status_doc(li, item_key, status_doc_map, status_map.get(item_key, "")),
                                    held=_line_held(li, status_doc_map.get(item_key), audit_id, holds)),
            Td(_ident_1st or _EMPTY,
               Div(_ident_2nd, cls="li-ident-2nd", title=_ident_2nd) if _ident_2nd else None,
               cls="col-sku"),
            Td(li.get("name") or li.get("description") or _EMPTY, cls="col-desc"),
            Td(f"{qty:g}" if qty else "--", cls="col-qty"),
            Td("", cls="col-unit-price"), Td("", cls="col-disc"), Td("", cls="col-tax"),
            Td("", cls="cell--number col-total"),
            onhand_td,
            counted_td,
            cls=row_cls,
        )

    async def _proxy_scan(request: Request, entity_id: str, kind: str, tbody=None):
        """The one scan endpoint adapter, shared by lists and documents. The scan bar accumulates
        codes client-side (Enter appends a comma, never a per-scan request) and submits the whole run
        here as one comma-separated batch with its run key. The backend adds every resolvable code
        against a single write; codes that fail to resolve come back in the JSON body so the good ones
        still land. The reply is always JSON:

        - `html`: the re-rendered #line-body tbody when `tbody` renders one (the finalized audit's
          rapid check-off case); empty otherwise, and the client pulls the fresh tbody from a
          background page fetch so the editable layout renders through the same detail renderer;
        - `failed`: the per-code failures (code + detail) - the client repopulates the field with just
          those to retry. It is deliberately not returned in a response header: a code or detail can be
          a non-Latin SKU, and Starlette encodes headers as Latin-1, which would 500 after the good
          scans had already committed and leave the client able to re-submit and duplicate them;
        - `version`: the record version after the write, so the client's optimistic-lock token
          tracks it (a later line save must not 409 on a stale version);
        - `lines`: the line ids the run added or raised, which the client highlights until the next run;
        - `added`: one label per added code naming the quantity it placed, which the scan bar shows.
        """
        from starlette.responses import JSONResponse as _JSON
        token = _token(request)
        if not token:
            return _action_error(t("error.session_expired"))
        form = await request.form()
        barcode = str(form.get("barcode", "")).strip()
        price_list = str(form.get("price_list", "")).strip() or None
        run_key = str(form.get("run_key", "")).strip() or None
        if not barcode:
            return _JSON({"scanned": 0, "failed": [], "html": ""})
        try:
            res = await api.scan_codes(token, kind, entity_id, barcode, price_list, run_key)
        except APIError as e:
            if e.status == 401:
                raise
            # A RECORD-LEVEL rejection (closed/void, a finalized record that refuses scanning, or a
            # spent scan run key reused for a different batch, which carries the current version).
            # The scan bar branches on the structured body: a machine `code` (e.g. scan_run_conflict)
            # drives its recovery; either way the detail is the sentence the bar shows. Per-code failures are NOT this -
            # they come back 200 in the JSON body.
            body = {**e.data, "detail": error_message(e)} if isinstance(e.data, dict) and e.data.get("code") \
                else {"detail": error_message(e)}
            return _JSON(body, status_code=e.status or 400)
        res = res or {}
        html = (await tbody(token, form)) if tbody else ""
        results = res.get("results") or []
        lines = list(dict.fromkeys(r["line_id"] for r in results if r.get("line_id")))
        placed = [r for r in results if r.get("state") == "added" and r.get("quantity") is not None]
        try:  # the run has committed: a units read failure only drops the decimals, never the reply
            unit_map = build_unit_map(await api.get_units(token)) if placed else {}
        except APIError:
            unit_map = {}
        # A code refused with a structured refusal reaches the scan bar as its sentence, in the
        # reader's language, like every other refusal the page shows.
        failed = [{**f, "label": refusal_text(f.get("label")) or f.get("code") or ""} for f in res.get("failed") or []]
        return _JSON({"scanned": res.get("scanned", 0), "failed": failed,
                      "html": html, "version": res.get("version"), "lines": lines,
                      "added": [_scan_added_label(r, unit_map) for r in placed]})

    @app.post("/docs/{entity_id}/scan")
    async def doc_scan(request: Request, entity_id: str):
        return await _proxy_scan(request, entity_id, "docs")

    @app.post("/lists/{entity_id}/scan")
    async def list_scan(request: Request, entity_id: str):
        async def _audit_tbody(token, form):
            # Only a finalized audit (the locked counting manifest) gets the fast static tbody swap; a
            # draft audit is editable, so it reloads like every other building list to keep its inputs.
            # Read the header only (bounded page); the whole list array is never pulled.
            lst = (await api.get_list_page(token, entity_id, limit=1)).get("list", {}) or {}
            if (lst.get("list_type") or "") == "audit" and lst.get("status") in (_LF, _LC):
                return to_markup(await _audit_line_tbody(token, entity_id, *_line_window(form)))
            return ""
        return await _proxy_scan(request, entity_id, "lists", _audit_tbody)

    @app.post("/lists/{entity_id}/set-scanned")
    async def list_set_scanned(request: Request, entity_id: str):
        """Bulk action: mark or clear the scanned highlight on the chosen rows (``line_id`` each).
        Returns the re-rendered audit tbody for the same smooth #line-body swap scanning uses, with
        a notice counting the rows it changed, then naming the rows it left as they are."""
        from starlette.responses import Response as _R
        token = _token(request)
        if not token:
            return _R(t("error.session_expired"), status_code=401)
        form = await request.form()
        scanned = str(form.get("scanned", "1")).strip() not in ("0", "false", "")
        try:
            result = await api.set_scanned(token, entity_id, list(form.getlist("line_id")), scanned)
        except APIError as e:
            return api.refusal_response(e)
        verb = "lines_scanned" if scanned else "lines_unscanned"
        message, persist = _with_notices(_count_text(f"documents.{verb}", result.get("changed") or 0), result)
        return html_response(await _audit_line_tbody(token, entity_id, *_line_window(form)), headers=toast_header(message, "info", persist=persist))

    @app.post("/lists/{entity_id}/line/{item_id}")
    async def list_audit_set_count(request: Request, entity_id: str, item_id: str):
        """Set counted_qty for an audit line - returns the display editable-cell."""
        from ui.components.table import EMPTY as _EMPTY
        token = _token(request)
        if not token:
            return _action_error(t("error.session_expired"))
        form = await request.form()
        raw = str(form.get("counted_qty", "")).strip()
        try:
            cq = api.typed_amount(raw) if raw else None
        except ValueError as refused:
            return _action_error(api.typed_refusal(refused, t("documents.enter_a_number")))
        try:
            await api.set_audit_count(token, entity_id, item_id, cq)
        except APIError as e:
            return _action_error(e)
        display_val = f"{float(cq):g}" if cq is not None else _EMPTY
        edit_url = f"/lists/{entity_id}/line/{item_id}/counted/edit"
        return Div(
            Span(display_val,
                 hx_get=edit_url,
                 hx_target="closest .editable-cell",
                 hx_swap="outerHTML",
                 cls="editable-cell",
                 title=t("documents.click_to_edit_count")),
            cls="editable-cell",
        )

    @app.get("/lists/{entity_id}/line/{item_id}/counted/edit")
    async def list_audit_counted_edit(request: Request, entity_id: str, item_id: str):
        """Return an inline edit input for the Counted cell (standard editable-cell idiom)."""
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        try:
            lst = await api.get_list(token, entity_id)
        except APIError as e:
            return P(error_message(e), cls="cell-error")
        li = next((l for l in (lst.get("line_items") or []) if (l.get("item_id") or l.get("entity_id")) == item_id), None)
        counted = li.get("counted_qty") if li else None
        prefill = f"{float(counted):g}" if counted is not None else ""
        restore_url = f"/lists/{entity_id}/line/{item_id}/counted/display"
        patch_url = f"/lists/{entity_id}/line/{item_id}"
        key_js = call("celerpCellKey", THIS, EVENT, {"url": restore_url, "target": ".editable-cell", "enter": "blur"})
        inp = Input(
            type="number", name="counted_qty", value=prefill, step="any",
            cls="cell-input cell-input--number cell-input--xs",
            autofocus=True,
            hx_post=patch_url,
            hx_target="closest .editable-cell",
            hx_swap="outerHTML",
            hx_trigger="blur delay:200ms",
            onkeydown=key_js,
        )
        return Div(inp, cls="editable-cell editable-cell--editing")

    @app.get("/lists/{entity_id}/line/{item_id}/counted/display")
    async def list_audit_counted_display(request: Request, entity_id: str, item_id: str):
        """Return the display span for the Counted cell after save/cancel."""
        from ui.components.table import EMPTY as _EMPTY
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        try:
            lst = await api.get_list(token, entity_id)
        except APIError as e:
            return P(error_message(e), cls="cell-error")
        li = next((l for l in (lst.get("line_items") or []) if (l.get("item_id") or l.get("entity_id")) == item_id), None)
        counted = li.get("counted_qty") if li else None
        display_val = f"{float(counted):g}" if counted is not None else _EMPTY
        edit_url = f"/lists/{entity_id}/line/{item_id}/counted/edit"
        return Div(
            Span(display_val,
                 hx_get=edit_url,
                 hx_target="closest .editable-cell",
                 hx_swap="outerHTML",
                 cls="editable-cell",
                 title=t("documents.click_to_edit_count")),
            cls="editable-cell",
        )

    def _writeoff_line_field(lst: dict, line_id: str, field: str):
        """The stored value of one write-off line field in *lst*, or None if the line is gone."""
        li = next((l for l in (lst.get("line_items") or []) if l.get("line_id") == line_id), None)
        return li.get(field) if li else None

    async def _writeoff_line_value(token: str, entity_id: str, line_id: str, field: str):
        """The stored value of one write-off line field, or None if the line is gone."""
        return _writeoff_line_field(await api.get_list(token, entity_id), line_id, field)

    async def _writeoff_account_opts(token: str) -> tuple[list, dict]:
        """(codes, labels) for the write-off account picker, from the chart of accounts."""
        try:
            return _writeoff_account_choices((await api.get_chart(token)).get("items", []))
        except Exception:
            return [], {}

    @app.get("/lists/{entity_id}/writeoff-line/{line_id}/{field}/edit")
    async def list_writeoff_line_edit(request: Request, entity_id: str, line_id: str, field: str):
        """Inline editor for a write-off line's qty_out / account / comment (draft-only entry)."""
        from starlette.responses import Response as _R
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        if field not in _WRITEOFF_FIELDS:
            return _R("Unknown field", status_code=404)
        try:
            value = await _writeoff_line_value(token, entity_id, line_id, field)
        except APIError as e:
            return P(error_message(e), cls="cell-error")
        opts, labels = await _writeoff_account_opts(token) if field == "account" else ([], {})
        return _writeoff_editable_cell(entity_id, line_id, field, value, opts, labels)

    @app.patch("/lists/{entity_id}/writeoff-line/{line_id}/{field}")
    async def list_writeoff_line_save(request: Request, entity_id: str, line_id: str, field: str):
        """Save one write-off line field. qty_out and account are validated at the function level by
        the API; on rejection the editor stays open with the value and an inline reason (GDR 2e - the
        control is never removed to prevent the error)."""
        from starlette.responses import Response as _R
        token = _token(request)
        if not token:
            return _cell_save_refusal(t("error.session_expired"))
        if field not in _WRITEOFF_FIELDS:
            return _R("Unknown field", status_code=404)
        form = await request.form()
        raw = str(form.get("value", "")).strip()
        opts, labels = await _writeoff_account_opts(token) if field == "account" else ([], {})
        # Assemble the API kwargs. A blank qty_out stores no quantity (0 to the API), so the write-off
        # skips the line; a blank account is a no-op (the API cannot clear one), so it restores the
        # stored value rather than fabricating a clear.
        kwargs: dict = {}
        if field == "qty_out":
            if raw == "":
                kwargs["qty_out"] = 0
            else:
                try:
                    qty = api.typed_amount(raw)
                except ValueError as refused:
                    return _writeoff_editable_cell(entity_id, line_id, field, raw, opts, labels)(
                        _cell_save_refusal(api.typed_refusal(refused, t("documents.enter_a_number"))))
                kwargs["qty_out"] = qty
        elif field == "account":
            if raw != "":
                kwargs["account"] = raw
        else:  # comment - free text, may be blanked
            kwargs["comment"] = raw
        if kwargs:
            try:
                await api.set_writeoff_line(token, entity_id, line_id=line_id, **kwargs)
            except APIError as e:
                return _writeoff_editable_cell(entity_id, line_id, field, kwargs.get(field, raw), opts, labels)(
                    _cell_save_refusal(error_message(e)))
        try:
            lst = await api.get_list(token, entity_id)
        except APIError:
            return _writeoff_display_cell(entity_id, line_id, field, kwargs.get(field), opts, labels)
        # The page takes the stored entry into its row (the row editor's save carries it) and the
        # list's new version, so its next line save neither drops the entry nor is refused as
        # someone else's change.
        value = _writeoff_line_field(lst, line_id, field)
        return html_response((_writeoff_display_cell(entity_id, line_id, field, value, opts, labels), _writeoff_carry_input(line_id, field, value, oob=True)), headers={"HX-Trigger": _json.dumps({"celerpListVersion": {"version": lst.get("version")}})})

    @app.get("/lists/{entity_id}/writeoff-line/{line_id}/{field}/display")
    async def list_writeoff_line_display(request: Request, entity_id: str, line_id: str, field: str):
        """Read-only cell for a write-off line field (ESC restore / post-save path)."""
        from starlette.responses import Response as _R
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        if field not in _WRITEOFF_FIELDS:
            return _R("Unknown field", status_code=404)
        try:
            value = await _writeoff_line_value(token, entity_id, line_id, field)
        except APIError as e:
            return P(error_message(e), cls="cell-error")
        opts, labels = await _writeoff_account_opts(token) if field == "account" else ([], {})
        return _writeoff_display_cell(entity_id, line_id, field, value, opts, labels)


def _selection_rate(doc: dict, currency: str | None) -> float | None:
    """The rate a selected document's amounts are added up at in the company currency; None when
    it has none that can be used."""
    if not currency:
        return 1.0
    try:
        rate = doc_rate(doc, currency)
    except (ArithmeticError, TypeError, ValueError):
        return None
    return None if rate is None else float(rate)


# The label of each column a documents, lists or payments table can show, by its key: the key
# ties a header (data-key), its cells (data-col) and its Columns menu entry (GEN-096).
_TABLE_COLUMN_LABELS = {
    "number": "th.number", "type": "th.type", "doc_type": "th.doc_type", "contact": "th.contact",
    "customer": "th.customer", "date": "th.date", "issue_date": "label.issue_date",
    "updated": "documents.th_last_updated", "due": "documents.th_due", "total": "th.total",
    "outstanding": "th.outstanding", "status": "th.status", "accounting_sync": "documents.th_accounting_sync",
    "ref": "th.ref", "items": "th.items", "weight": "th.weight", "amount": "label.amount",
    "document": "th.document", "method": "label.method", "reference": "label.reference",
    "from_location": "field.from", "to_location": "field.to", "stock_location": "th.location",
    "cost_value": "dashboard.cost_value",
}
# The columns that hold a number, set flush right.
_NUMBER_COLUMNS = frozenset({"total", "outstanding", "items", "weight", "amount", "cost_value"})


def _table_columns(*keys: str) -> list[dict]:
    """The columns of a table, in order, as its headers and its Columns menu read them."""
    return [{"key": key, "label": t(_TABLE_COLUMN_LABELS[key])} for key in keys]


def _column_headers(columns: list[dict]) -> list:
    """A table's plain headers: each keyed for the Columns menu, a number column set flush right."""
    return [Th(c["label"], data_key=c["key"], cls="cell--number" if c["key"] in _NUMBER_COLUMNS else None)
            for c in columns]


def _doc_columns(doc_type: str, is_drafts_view: bool) -> list[dict]:
    """The columns of the /docs table, in order: its headers and its Columns menu (GEN-096)."""
    money = () if doc_type in _NO_MONEY_DOC_TYPES else ("total", "outstanding")
    return _table_columns("number", "type", "contact", "date", "updated" if is_drafts_view else "due",
                          *money, "status", "accounting_sync")


def _doc_table(
    docs: list[dict],
    sort: str = "date",
    sort_dir: str = "desc",
    base_params: dict[str, str] | None = None,
    doc_type: str = "",
    lang: str = "en",
    currency: str | None = None,
    is_drafts_view: bool = False,
    period: tuple[str, str, str] | None = None,
    clear_url: str = "",
    today: str = "",
) -> FT:
    """``period`` is the (from, to, All time url) window the list shows and ``clear_url`` the page
    without its search and filters, for its empty state. ``today`` is the company's business day,
    which says what is overdue."""
    # Per-doc-type empty-state labels: (no_docs_key, create_btn_key)
    _EMPTY_STATE_KEYS: dict[str, tuple[str, str]] = {
        "invoice": ("label.no_invoices_yet", "btn.new_invoice"),
        "memo": ("label.no_memos_yet", "btn.new_memo"),
        "bill": ("label.no_bills_yet", "btn.new_bill"),
        "purchase_order": ("label.no_purchase_orders_yet", "btn.new_purchase_order"),
        "consignment_in": ("label.no_consignment_in_yet", "btn.new_consignment_in"),
        "receipt": ("label.no_receipts_yet", "btn.new_receipt"),
        "credit_note": ("label.no_credit_notes_yet", "btn.new_credit_note"),
        "debit_note": ("label.no_supplier_credit_notes_yet", "btn.new_supplier_credit_note"),
        "list":("label.no_lists_yet", "btn.new_list"),
        "production_order": ("label.no_production_orders_yet", "btn.new_production_order"),
    }
    if not docs and clear_url:
        return Div(empty_state_cta(t("msg.no_results", lang), t("acct.filter_clear", lang), clear_url), id="doc-table")
    if not docs:
        dt_slug = doc_type if doc_type else "invoice"
        empty_keys = _EMPTY_STATE_KEYS.get(dt_slug, ("label.no_documents_yet", "btn.new_document"))
        windowed = period_empty_text(period, lang)
        return Div(
            empty_state_cta(windowed or t(empty_keys[0], lang), t(empty_keys[1], lang),
                            f"/docs/create-blank?type={dt_slug}", hx_post=True,
                            more=(period_all_time_link(period, lang, "btn btn--secondary"),) if windowed else ()),
            id="doc-table",
        )

    # Internal demand docs carry no money: drop the Total / Outstanding columns.
    no_money = doc_type in _NO_MONEY_DOC_TYPES
    # Checkboxes: invoice/bill for bulk payment; any doc type in draft view for bulk delete
    show_checkboxes = True

    # The rows arrive in the API's order (the same sort the export uses); the headers only
    # mark it. Draft views default to last-updated, matching _doc_api_params.
    if is_drafts_view and sort == "date":
        sort = "updated"

    def _th(label: str, key: str, cls: str | None = None) -> FT:
        next_dir = "asc" if (sort == key and sort_dir == "desc") else "desc"
        marker = " ▲" if (sort == key and sort_dir == "asc") else (" ▼" if sort == key else "")

        params = dict(base_params or {})
        params["sort"] = key
        params["dir"] = next_dir
        href = f"/docs?{urlencode({k: v for k, v in params.items() if v not in (None, '', [])})}"
        return Th(A(f"{label}{marker}", href=href, cls="sort-link"), cls=cls, data_key=key)

    def _row(d: dict) -> FT:
        eid = d.get("entity_id") or d.get("id", "")
        doc_number = d.get("doc_number") or eid
        contact = d.get("contact_name")
        issue_date = d.get("issue_date")
        due_date = d.get("due_date")
        total_amount = d.get("total")
        outstanding_amount = d.get("amount_outstanding")
        outstanding = to_float(outstanding_amount or 0)
        # In the company currency, as the status cards value it; a row with no usable rate is
        # left out of the selection's totals, which then say so.
        rate = _selection_rate(d, currency)
        checkbox_td = [Td(Input(type="checkbox", cls="doc-row-select", value=eid, data_list_row="1",
                     # What the row shows, for the footer's selected totals (GEN-069).
                     data_total=money_text(to_decimal(total_amount) * to_decimal(rate), currency),
                     **({"data_unvalued": "1"} if rate is None else {}),
                     data_contact_id=d.get("contact_id") or "",
                     # Consignee identity for the bulk-ship mixed-customer check;
                     # mirrors how the API groups (id first, typed name as fallback).
                     data_contact_key=d.get("contact_id") or d.get("contact_name") or d.get("customer_name") or "",
                     data_outstanding=money_text(to_decimal(outstanding_amount) * to_decimal(rate), currency)),
                     cls="col-checkbox")] if show_checkboxes else []
        money_tds = [] if no_money else [
            Td(format_cell(total_amount, "money", currency), cls="cell--number", data_col="total"),
            Td(
                format_cell(outstanding_amount, "money", currency),
                cls=f"cell--number {'cell--alert' if outstanding > 0 and d.get('doc_type') == 'invoice' else ''}",
                data_col="outstanding",
            ),
        ]
        return Tr(
            *checkbox_td,
            Td(A(doc_number or EMPTY, href=f"/docs/{eid}", cls="table-link"), data_col="number"),
            Td(format_value(d.get("doc_type"), "badge", domain="doc_type"), data_col="type"),
            Td(format_cell(contact), data_col="contact"),
            Td(format_cell(issue_date, "date"), data_col="date"),
            *([Td(format_cell(d.get("_updated_at"), "date"), data_col="updated")] if is_drafts_view
              else [Td(format_cell(due_date, "date"), data_col="due")]),
            *money_tds,
            Td(doc_status_badge(d.get("doc_type"), d.get("status"), bool(today) and is_overdue_document(d, today)),
               data_col="status"),
            Td(t("documents.accounting_sync_excluded") if d.get("accounting_sync_excluded")
               else t("documents.accounting_sync_included"), data_col="accounting_sync"),
            id=f"doc-{eid}",
            cls="data-row",
        )

    checkbox_th = [Th(Input(type="checkbox", id="doc-select-all", aria_label=t("label.select_all")), cls="col-checkbox")] if show_checkboxes else []

    # Bulk action bar (hidden by default, shown when checkboxes selected)
    # Uses the same dropdown-then-confirm pattern as _li_bulk_toolbar for consistency.
    bulk_bar = ""
    if show_checkboxes:
        _action_opts = [Option(t("doc.action"), value="", disabled=True, selected=True)]
        if is_drafts_view:
            _action_opts.append(Option(t("btn.delete_selected"), value="doc-delete"))
        if doc_type in ("invoice", "bill") and not is_drafts_view:
            _action_opts.append(Option(t("btn.record_payment"), value="doc-pay"))
        if doc_type in ("invoice", "memo") and not is_drafts_view:
            # Consolidation: several orders for one customer ship as one box on
            # one shipping document (same endpoint as the detail-page action).
            _action_opts.append(Option(t("btn.create_shipping_doc"), value="doc-ship"))
        _action_opts.extend([
            Option(t("documents.accounting_sync_exclude_action"), value="doc-exclude"),
            Option(t("documents.accounting_sync_include_action"), value="doc-include"),
        ])
        _bulk_children = [
            Span(t("doc.0_selected"), id="doc-bulk-count", cls="bulk-count"),
            Select(*_action_opts, id="doc-bulk-select", cls="form-input form-input--sm",
                   onchange="docBulkActionSelected(this.value)"),
            # Confirm buttons - shown after action selected. Delete runs via htmx
            # so the button shows an inline spinner + is disabled during the request
            # (immediate feedback), and the route returns HX-Refresh to reload once
            # the docs are actually gone.
            Button(
                Span(cls="spinner htmx-indicator",
                     style="display:inline-block;width:12px;height:12px;margin-right:6px;vertical-align:middle;"),
                t("btn.delete_selected"),
                type="button", id="doc-bulk-delete-btn",
                cls="btn btn--danger btn--sm", style="display:none",
                hx_delete="/docs/bulk-draft",
                hx_include="#doc-bulk-ids",
                hx_confirm=t("documents.confirm_delete_drafts"),
                hx_disabled_elt="this",
                hx_swap="none",
            ),
            Button(t("btn.record_payment"), type="button", id="doc-bulk-pay-btn",
                   cls="btn btn--primary btn--sm", style="display:none",
                   onclick="docBulkPayConfirmed()"),
            Button(
                Span(cls="spinner htmx-indicator",
                     style="display:inline-block;width:12px;height:12px;margin-right:6px;vertical-align:middle;"),
                t("btn.create_shipping_doc"),
                type="button", id="doc-bulk-ship-btn",
                cls="btn btn--primary btn--sm", style="display:none",
                hx_post="/docs/bulk-shipment",
                hx_include="#doc-bulk-ids",
                hx_disabled_elt="this",
                hx_swap="none",
            ),
            Button(t("documents.accounting_sync_exclude_action"),
                   type="button", id="doc-bulk-exclude-btn",
                   cls="btn btn--secondary btn--sm", style="display:none",
                   hx_post="/docs/bulk-accounting-sync?excluded=1",
                   hx_include="#doc-bulk-ids,#doc-bulk-operation",
                   hx_confirm=t("documents.accounting_sync_exclude_confirm"),
                   hx_disabled_elt="this", hx_swap="none"),
            Button(t("documents.accounting_sync_include_action"),
                   type="button", id="doc-bulk-include-btn",
                   cls="btn btn--secondary btn--sm", style="display:none",
                   hx_post="/docs/bulk-accounting-sync?excluded=0",
                   hx_include="#doc-bulk-ids,#doc-bulk-operation",
                   hx_disabled_elt="this", hx_swap="none"),
            Div(id="bulk-payment-panel"),
            Input(type="hidden", id="doc-bulk-operation", name="operation_id",
                  value=str(uuid.uuid4())),
            Input(type="hidden", id="doc-bulk-ids", name="doc_ids", value=""),
        ]
        bulk_bar = Div(*_bulk_children, cls="bulk-toolbar", id="doc-bulk-bar")

    bulk_js = ""
    if show_checkboxes:
        bulk_js = Script("""
(function() {
  var CFG = JSON.parse(document.currentScript.dataset.cfg);
    var N_SELECTED = CFG.nSelected;
    var table = document.getElementById('doc-table');
    if (!table) return;
    var selectAll = document.getElementById('doc-select-all');
    var countEl = document.getElementById('doc-bulk-count');
    var bar = document.getElementById('doc-bulk-bar');
    var sel_input = document.getElementById('doc-bulk-select');
    var delBtn = document.getElementById('doc-bulk-delete-btn');
    var payBtn = document.getElementById('doc-bulk-pay-btn');
    var shipBtn = document.getElementById('doc-bulk-ship-btn');
    var excludeBtn = document.getElementById('doc-bulk-exclude-btn');
    var includeBtn = document.getElementById('doc-bulk-include-btn');
    var idsInput = document.getElementById('doc-bulk-ids');
    function getSelected() {
        return Array.from(table.querySelectorAll('.doc-row-select:checked'));
    }
    function updateBar() {
        var sel = getSelected();
        var n = sel.length;
        if (countEl) countEl.textContent = N_SELECTED.replace('{n}', n);
        var ids = sel.map(cb => cb.value).join(',');
        if (idsInput) idsInput.value = ids;
        if (bar) bar.style.display = n > 0 ? 'flex' : 'none';
        if (sel_input) { sel_input.value = ''; }
        if (delBtn) delBtn.style.display = 'none';
        if (payBtn) payBtn.style.display = 'none';
        if (shipBtn) shipBtn.style.display = 'none';
        if (excludeBtn) excludeBtn.style.display = 'none';
        if (includeBtn) includeBtn.style.display = 'none';
    }
    window.docBulkActionSelected = function(action) {
        if (delBtn) delBtn.style.display = action === 'doc-delete' ? '' : 'none';
        if (payBtn) payBtn.style.display = action === 'doc-pay' ? '' : 'none';
        if (shipBtn) shipBtn.style.display = action === 'doc-ship' ? '' : 'none';
        if (excludeBtn) excludeBtn.style.display = action === 'doc-exclude' ? '' : 'none';
        if (includeBtn) includeBtn.style.display = action === 'doc-include' ? '' : 'none';
    };
    // Mixed-customer consolidation is deliberate (a freight consolidator's box),
    // so it confirms first: the shipping document will have NO customer details
    // and the consignee must be entered by hand. Cancel aborts the request.
    if (shipBtn) {
        shipBtn.addEventListener('htmx:confirm', function(e) {
            var keys = new Set(getSelected().map(function(cb) {
                return cb.getAttribute('data-contact-key') || '';
            }));
            if (keys.size <= 1) return;
            e.preventDefault();
            celerpConfirm(CFG.mixedConfirm).then(function(yes) { if (yes) e.detail.issueRequest(true); });
        });
    }
    // Bulk delete now runs via htmx on the button (hx-delete + HX-Refresh); the
    // updateBar()/docBulkActionSelected() logic still populates #doc-bulk-ids and
    // toggles the button's visibility.
    window.docBulkPayConfirmed = function() {
        var ids = idsInput ? idsInput.value : '';
        if (!ids) return;
        if (payBtn) payBtn.style.display = 'none';
        htmx.ajax('GET', '/docs/bulk-payment-panel?doc_ids=' + encodeURIComponent(ids), {
            target: '#bulk-payment-panel',
            swap: 'innerHTML'
        });
    };
    window.docBulkPayCancel = function() {
        document.getElementById('bulk-payment-panel').replaceChildren();
        if (payBtn) payBtn.style.display = '';
        if (sel_input) sel_input.value = '';
    };
    if (selectAll) {
        selectAll.addEventListener('change', function() {
            table.querySelectorAll('.doc-row-select').forEach(cb => cb.checked = selectAll.checked);
            updateBar();
        });
    }
    table.addEventListener('change', function(e) {
        if (e.target && e.target.classList.contains('doc-row-select')) updateBar();
    });
})();
""", data_cfg=js_value({'nSelected': t('documents.n_selected'), 'mixedConfirm': t('shipment.mixed_confirm')}))

    return Div(
        bulk_bar,
        Div(Table(
            Thead(Tr(
                *checkbox_th,
                *[Th(c["label"], data_tip=t("documents.accounting_sync"), data_key=c["key"]) if c["key"] == "accounting_sync"
                  else _th(c["label"], c["key"], "cell--number" if c["key"] in _NUMBER_COLUMNS else None)
                  for c in _doc_columns(doc_type, is_drafts_view)],
            )),
            Tbody(*[_row(d) for d in docs]),
            cls="data-table sticky-head",
        ), cls="table-scroll-wrap"),
        bulk_js,
        id="doc-table",
    )


def _resolve_contact_display(doc: dict, field: str) -> str:
    """Resolve a contact field to its display name. DRY helper for all contact display contexts."""
    _NAME_MAP = {
        "contact_id": "contact_name",
        "commission_contact_id": "commission_contact_name",
    }
    name_field = _NAME_MAP.get(field)
    if name_field:
        name = doc.get(name_field)
        if name:
            return name
    raw = doc.get(field) or ""
    # If the raw value looks like an entity_id (contact:uuid), return "--" to signal unresolved
    if raw.startswith("contact:"):
        return "--"
    return raw


async def _contact_picker(token: str, *, resource: str, entity_id: str, field: str, value: str,
                          contact_type: str) -> FT:
    """Searchable contact selector for a document or List header contact cell.

    field is contact_id (options by name, with Add new) or contact_company_name (options by
    company, still saving contact_id). A document saves through htmx; a List saves through
    its mutation queue, persisting pending line edits first because the save reloads the page.
    """
    prefix = "/lists" if resource == "list" else "/docs"
    restore_url = f"{prefix}/{entity_id}/field/{field}/display"
    try:
        contacts = (await api.list_contacts(token, {"limit": 500, "contact_type": contact_type})).get("items", [])
    except APIError as exc:
        logger.warning("Contact picker preload failed: %s", exc)
        # A failed load is not an empty company: say so, and offer another try.
        return Div(
            Span(t("documents.contact_picker_error"), cls="field-error", role="alert"),
            " ",
            Button(t("documents.contact_picker_retry"), type="button", cls="btn btn--ghost btn--xs contact-picker-retry",
                   hx_get=f"{prefix}/{entity_id}/field/{field}/edit", hx_target="closest .editable-cell",
                   hx_swap="outerHTML"),
            cls="contact-picker-error",
        )
    if field == "contact_company_name":
        options = [
            (c.get("entity_id") or c.get("id") or "", c.get("company_name") or c.get("name") or "")
            for c in contacts if c.get("company_name")
        ]
        save_field = "contact_id"
    else:
        options = [(c.get("entity_id") or c.get("id") or "", c.get("name") or c.get("entity_id") or c.get("id") or "") for c in contacts]
        options.append(("__new__", t("documents.add_new_contact")))
        save_field = field
    patch_url = f"{prefix}/{entity_id}/field/{save_field}"
    if resource == "list":
        save_attrs = {"onchange": call("_celerpPatchListField", THIS, patch_url, True)}
    else:
        save_attrs = {"hx_patch": patch_url, "hx_target": "closest .editable-cell",
                      "hx_swap": "outerHTML", "hx_trigger": "change",
                      # The page's current version pins the selection to the document it shows.
                      "hx_vals": "js:{expected_version: window._celerpEntityVersion}"}
    # The wrapper catches ESC bubbling out of the combobox and restores the display cell.
    no_contacts = None
    if not contacts:
        # Nothing of this kind exists yet: say so, rather than showing a silent blank list.
        no_contacts = P(
            t("documents.picker_no_vendors" if contact_type == "vendor" else "documents.picker_no_customers",
              add=t("documents.add_new_contact")),
            cls="contact-picker-empty muted")
    return Div(
        searchable_select(
            name="value",
            options=options,
            value=value,
            placeholder=t("documents.search_contacts"),
            record_type="contact",
            search_url=f"/contacts/search-options?contact_type={contact_type}&field={field}",
            # Opening the field is to search it: the cursor lands in the search box (SAL-024).
            autofocus=True,
            **save_attrs,
        ),
        no_contacts,
        onkeydown=call("celerpCellKey", THIS, EVENT, {"url": restore_url, "target": ".editable-cell"}),
    )


def _li_field_display_cell(entity_id: str, li_index: str, field: str, value: str, read_only: bool = False) -> FT:
    """Finalized line-item cell: double-click to edit description or account_code; plain when
    ``read_only`` (a void document)."""
    cell_id = f"li-{li_index}-{field}"
    if read_only:
        return Div(format_value(value or None), id=cell_id, cls="editable-cell editable-cell--static")
    return Div(
        format_value(value or None),
        id=cell_id,
        hx_get=f"/docs/{entity_id}/line/{li_index}/field/{field}/edit",
        hx_target=f"#{cell_id}", hx_swap="outerHTML", hx_trigger="dblclick",
        title=t("label.dblclick_to_edit"),
        cls="editable-cell",
    )


# ── Write-off line entry cells (list_type=writeoff) ──────────────────────────
# The three per-line entry columns: qty_out is a number (right-aligned over its figures),
# account a searchable select filtered to the write-off destination classes, comment free text.
_WRITEOFF_FIELDS: frozenset[str] = frozenset({"qty_out", "account", "comment"})
_WRITEOFF_CELL_TYPES: dict[str, str] = {"qty_out": "number", "account": "select", "comment": "text"}
_WRITEOFF_COL_CLASS: dict[str, str] = {"qty_out": "col-qtyout", "account": "col-account", "comment": "col-comment"}


def _writeoff_account_choices(chart_items: list | None) -> tuple[list[str], dict[str, str]]:
    """(codes, {code: 'CODE Name'}) for the chart accounts a write-off may post to."""
    from celerp_docs.doc_constants import WRITEOFF_ACCOUNT_TYPES

    accts = [a for a in (chart_items or []) if a.get("account_type") in WRITEOFF_ACCOUNT_TYPES]
    options = [a.get("code", "") for a in accts if a.get("code")]
    labels = {a.get("code", ""): f"{a.get('code','')} {a.get('name','')}".strip() for a in accts if a.get("code")}
    return options, labels


def _writeoff_display_cell(entity_id: str, line_id: str, field: str, value,
                           acct_options: list[str] | None = None, acct_labels: dict | None = None) -> FT:
    """Read-only write-off entry cell (click-to-edit). Empty renders the -- sentinel."""
    kw: dict = {"options": acct_options or [], "label_map": acct_labels or {}} if field == "account" else {}
    return display_cell(
        entity_id, field, value, cell_type=_WRITEOFF_CELL_TYPES[field],
        edit_url=f"/lists/{entity_id}/writeoff-line/{line_id}/{field}/edit",
        cls_extra=_WRITEOFF_COL_CLASS[field], **kw,
    )


def _writeoff_editable_cell(entity_id: str, line_id: str, field: str, value,
                            acct_options: list[str] | None = None, acct_labels: dict | None = None) -> FT:
    """Editing state of a write-off entry cell. Saves via PATCH to the writeoff-line route;
    ESC restores through the field's /display sibling (editable_cell's default restore_url)."""
    kw: dict = {"options": acct_options or [], "label_map": acct_labels or {}} if field == "account" else {}
    return editable_cell(
        entity_id, field, value, cell_type=_WRITEOFF_CELL_TYPES[field],
        patch_url=f"/lists/{entity_id}/writeoff-line/{line_id}/{field}",
        cls_extra=_WRITEOFF_COL_CLASS[field], **kw,
    )


def _cell_save_refusal(text: str) -> FT:
    """A line cell save's reason it stored nothing (refused, invalid or the session expired). It carries
    data-cell-unsaved, the only mark the page's line actions read as a line edit not stored, so a styling
    class (a picker's hint shares cell-error) never stops them."""
    return P(text, cls="cell-error", data_cell_unsaved="1")


def _writeoff_static_cell(field: str, value, acct_labels: dict | None = None) -> FT:
    """Finalized/closed write-off cell: static text, -- when empty. qty_out right-aligned;
    account shows its 'CODE Name' label."""
    col = _WRITEOFF_COL_CLASS[field]
    if field == "qty_out":
        return Td(f"{to_float(value):g}" if value is not None else "--", cls=f"cell--number {col}")
    if field == "account":
        disp = (acct_labels or {}).get(value, value) if value else None
        return Td(str(disp) if disp else "--", cls=col)
    return Td(str(value) if value not in (None, "") else "--", cls=col)


def _doc_display_cell(entity_id: str, field: str, value, doc_type: str = "", read_only: bool = False) -> FT:
    """A header field's value, click to edit. ``read_only`` (a void document, which the page keeps
    read-only) shows the value alone."""
    _prefix = "/lists" if doc_type == "list" else "/docs"
    # Status is a state-machine field; transitions happen via lifecycle buttons only.
    if field == "status":
        return Div(
            doc_status_badge(doc_type, value),
            cls="editable-cell",
        )
    shown = format_value(value, "badge" if field in {"purchase_kind"} else ("money" if field in {"total_amount", "tax_amount", "outstanding_balance"} else "date" if field in {"issue_date", "due_date"} else "text"))
    if read_only:
        return Div(empty_mark() if shown == EMPTY else shown, cls="editable-cell editable-cell--static")
    return Div(
        empty_mark() if shown == EMPTY else shown,
        hx_get=f"{_prefix}/{entity_id}/field/{field}/edit",
        hx_target="this", hx_swap="outerHTML", hx_trigger="click",
        title=t("documents.click_to_edit"),
        cls="editable-cell",
    )


def _tc_dropdown(entity_id: str, doc: dict, tc_templates: list[dict], doc_type: str, is_draft: bool) -> list:
    """Build T&C template dropdown + terms_text for a doc detail page."""
    # Filter templates by doc_type
    relevant = [tc for tc in tc_templates if doc_type in (tc.get("doc_types") or [])]
    current = doc.get("terms_template") or ""
    options = []
    for item in relevant:
        options.append(Option(item["name"], value=item["name"], selected=(item["name"] == current)))
    options.append(Option(t("label._add_new"), value="__add_new__"))
    settings_url = "/settings/sales?tab=terms-conditions" if doc_type not in ("purchase_order", "bill", "consignment_in") else "/settings/purchasing?tab=terms-conditions"
    # JS: if user picks __add_new__, navigate to settings
    select_js = call("celerpAddNew", THIS, "__add_new__", settings_url, False)
    return [
        Div(
            Div(t("doc.template"), cls="form-label"),
            Select(
                *options,
                name="value",
                hx_patch=f"/docs/{entity_id}/field/terms_template",
                hx_target="closest .doc-section",
                hx_swap="outerHTML",
                hx_trigger="change",
                cls="filter-select",
                onchange=select_js,
            ) if is_draft else P(current or "--", cls="meta-value"),
            cls="form-group",
        ),
    ]


# What a note settles, and the words for it: a customer credit note goes against
# invoices and is refunded to the customer; a supplier credit note goes against bills
# and purchase orders and is refunded by the supplier.
_NOTE_TARGETS: dict[str, dict] = {
    "credit_note": {"targets": ("invoice",), "apply_title": "page.apply_to_invoice",
                    "target_label": "label.invoice", "apply_path": "apply-credit",
                    "refund_title": "page.refund_to_customer"},
    "debit_note": {"targets": ("bill", "purchase_order"), "apply_title": "page.apply_to_bill",
                   "target_label": "label.vendor_bill", "apply_path": "apply-supplier-credit",
                   "refund_title": "page.refund_from_supplier"},
}


async def _credit_target_options(token: str, note: dict, q: str = "", limit: int = 30) -> list[dict]:
    """Find eligible applications through the paginated document-list API, not a capped
    page of the supplier's history. Search can reach older open documents."""
    if not note.get("contact_id") or note.get("doc_type") not in _NOTE_TARGETS:
        return []
    found: list[dict] = []
    for kind in _NOTE_TARGETS[note["doc_type"]]["targets"]:
        offset = 0
        while len(found) < limit:
            params = {"contact_id": note["contact_id"], "doc_type": kind,
                      "awaiting_only": "1", "limit": 50, "offset": offset}
            if q.strip():
                params["q"] = q.strip()
            response = await api.list_docs(token, params)
            items = response.get("items") or []
            eligible_ids = {eid for eid, _, _ in _note_target_options(note, items)}
            found.extend(item for item in items if (item.get("id") or item.get("entity_id")) in eligible_ids
                         and len(found) < limit)
            offset += len(items)
            if not items or offset >= int(response.get("total", offset)):
                break
    return found


def _note_target_options(doc: dict, candidates: list[dict]) -> list[tuple[str, str, Decimal]]:
    """The documents a credit note can settle: same contact, same currency, issued and
    still owing, as (id, "number - outstanding", outstanding) picker options."""
    how = _NOTE_TARGETS.get(doc.get("doc_type", ""))
    if how is None:
        return []
    currency = str(doc.get("currency") or "USD").upper()
    options = []
    for cand in candidates:
        owed = round_money(outstanding_balance(cand) or 0, currency)
        if (cand.get("doc_type") in how["targets"]
                and cand.get("contact_id") == doc.get("contact_id")
                and str(cand.get("currency") or "USD").upper() == currency
                and cand.get("status") not in ("draft", "void", "paid")
                and owed > 0):
            number = cand.get("ref_id") or cand.get("doc_number") or EMPTY
            options.append((cand.get("entity_id") or cand.get("id") or "",
                            f"{number} - {t('documents.outstanding_label')}{fmt_money(owed, currency)}",
                            owed))
    return options


FUND_ALLOCATION_FIELD = "fund_allocation:"  # the payment form's amount for one fund: this, then the fund


def _payment_fund_split(fund_open: dict | None, outstanding: Decimal, currency: str) -> FT | str:
    """An invoice's or bill's open balance by fund on its payment form: each fund's open part
    (``fund_open`` from GET /docs/{id}/fund-open, in the books' currency) and the rule that
    splits a payment by it, then Allocate by fund: one amount per fund in the document's
    currency, empty until filled in, each hinting the share the rule gives the whole balance."""
    from celerp.services.money import allocate_pro_rata

    funds = (fund_open or {}).get("funds") or []
    if not funds:
        return ""
    books, dp = fund_open["currency"], currency_dp(currency)
    shares = allocate_pro_rata(outstanding, [to_decimal(f["open"]) for f in funds], currency)
    names = [f["name"] or t("label.unrestricted") for f in funds]
    return Div(
        Div(t("documents.by_fund"), cls="form-label"),
        Table(
            Thead(Tr(Th(t("th.fund")), Th(t("th.outstanding"), cls="cell--number"))),
            Tbody(*(Tr(Td(name), Td(fmt_money(f["open"], books), cls="cell--number")) for f, name in zip(funds, names))),
            cls="data-table data-table--compact",
        ),
        P(t("documents.fund_split_rule"), cls="text-muted"),
        Details(
            Summary(t("documents.allocate_by_fund")),
            P(t("documents.allocate_by_fund_hint"), cls="text-muted"),
            Div(*(Div(Label(name, cls="form-label"),
                      Input(type="number", name=f"{FUND_ALLOCATION_FIELD}{f['fund']}", placeholder=f"{share:.{dp}f}",
                            step=_money_step(currency), min="0", cls="form-input"), cls="form-group")
                  for f, name, share in zip(funds, names, shares)), cls="form-row"),
        ),
        cls="payment-fund-split",
    )


def _submitted_fund_allocation(form) -> dict:
    """The amounts typed under Allocate by fund, as the payment's ``fund_allocation`` (an empty
    amount counting as nothing), or nothing when every amount was left empty. Each is sent as
    typed: the API refuses one that is not a number."""
    typed = {str(k)[len(FUND_ALLOCATION_FIELD):]: str(form.get(k, "")).strip()
             for k in form.keys() if str(k).startswith(FUND_ALLOCATION_FIELD)}
    if not any(typed.values()):
        return {}
    return {"fund_allocation": {fund: amount or "0" for fund, amount in typed.items()}}


def _collection_status(collection: dict | None, tz: str | None) -> FT | str:
    """How the invoice's automatic collection through Celerp Connect stands; nothing for an
    invoice that is not collected."""
    from celerp.services.business_time import business_date_of
    from celerp.services.collection import IN_FLIGHT, stopped_why
    state = (collection or {}).get("state")
    if not state:
        return ""
    if state == "requires_action":
        url = collection.get("action_url")
        text = Span(t("collection.status_requires_action"),
                    *((" ", A(t("collection.payer_action_link"), href=safe_url(url), target="_blank", rel="noopener"))
                      if url else ()))
    elif state in IN_FLIGHT:
        waits = collection.get("waits")
        text = t("collection.status_waits", document=waits) if waits else t("collection.status_pending")
    elif state == "failed":
        at = collection.get("retry_eligible_at")
        text = sentence("collection.status_failed_retry", date=business_date_of(at, tz)) if at else t("collection.status_failed")
    elif state == "paid":
        text = t("collection.status_paid")
    elif state == "succeeded":
        text = t("collection.status_succeeded")
    elif state == "stopped":
        why_key, why_params = stopped_why(collection.get("reason") or EMPTY)
        why = t(why_key, **why_params)
        text = t("collection.status_stopped", reason=why)
    elif state == "canceled":
        text = t("collection.status_canceled")
    else:
        text = t("collection.status_unverifiable")
    return Div(text, cls="text-muted small", id="doc-collection")


def _payment_section(doc: dict, bank_accounts: list[dict] | None = None, is_operator: bool = True,
                     targets: list[dict] | None = None, tz: str | None = None,
                     chart_accounts: list[dict] | None = None, fund_open: dict | None = None) -> FT:
    """Shared payment/credit section for invoices, bills, and customer and supplier credit notes.

    DRY: one function, different labels based on doc_type. ``targets`` holds the contact's
    documents a credit note may be applied to; the picker shows only those still open.
    ``fund_open`` (funds in use) adds the open balance by fund to an invoice's or bill's form.
    Each payment's account reads by code and name from ``chart_accounts`` (``account_label``),
    the bare code only for an account the chart no longer holds.
    Hidden for drafts, void docs, and non-payable doc types.
    """
    from celerp_docs.doc_constants import CREDIT_APPLICATION_METHODS
    entity_id = doc.get("entity_id") or doc.get("id") or ""
    doc_type = doc.get("doc_type", "")
    status = doc.get("status", "draft")
    currency = doc.get("currency") or "USD"

    # Determine if this doc type should show payments
    _PAYABLE_TYPES = ("invoice", "bill", "credit_note", "debit_note")
    if doc_type not in _PAYABLE_TYPES:
        return Span()
    if status in ("draft", "void"):
        return Span()

    note = _NOTE_TARGETS.get(doc_type)
    is_credit_note = note is not None
    is_bill = doc_type == "bill"

    # Labels
    section_title = t("documents.credit_application") if is_credit_note else t("documents.payments")
    section_icon = "credit-card"
    add_label = t(note["apply_title"]) if is_credit_note else (t("btn.record_payment") if is_bill else t("documents.receive_payment"))

    # Deleted payments are tombstoned in the doc, not removed; only voided ones
    # stay visible (struck through).
    payments = [p for p in (doc.get("payments") or []) if p.get("status") != "deleted"]
    total_val = doc_value(doc, "total") or 0
    amount_paid = doc.get("amount_paid") or 0
    outstanding_d = round_money(outstanding_balance(doc) or 0, currency)
    money_step = _money_step(currency)
    money_value = input_money(outstanding_d, currency)

    today = business_today(tz).isoformat()

    # --- Payment history table ---
    account_names = {a.get("code"): account_label(a) for a in chart_accounts or [] if a.get("code")}
    history_rows = []
    for p in payments:
        voided = p.get("status") == "voided"
        p_date = p.get("payment_date") or (p.get("recorded_at") or "")[:10]
        p_method = p.get("method", "")
        p_bank = p.get("bank_account", "")
        p_ref = p.get("reference", "")
        p_amount = to_decimal(p.get("amount", 0))
        p_source = p.get("source_doc_id") or ""
        p_target = p.get("target_doc_id") or ""

        # For credit notes, show "Applied To" instead of bank
        if is_credit_note and p_target:
            link_col = Td(A(p_target.split(":")[-1][:12], href=f"/docs/{p_target}", cls="table-link"))
        elif p_method in ("credit_note", "supplier_credit") and p_source:
            _prefix = "CN" if p_method == "credit_note" else "SCN"
            link_col = Td(A(f"{_prefix} {p_source.split(':')[-1][:12]}", href=f"/docs/{p_source}", cls="table-link"))
        else:
            link_col = Td(account_names.get(p_bank, p_bank) or EMPTY)

        row_cls = "data-row" + (" payment-voided" if voided else "")
        void_cell = Td("")
        if voided:
            void_reason = p.get("void_reason") or ""
            void_cell = Td(Span(t("doc.voided"), cls="badge badge--void", title=void_reason))
        elif p.get("unmatched") and is_operator:
            # Recorded here from the unmatched payments: taking it off puts it back on that list.
            void_cell = Td(Details(
                Summary(icon("trash"), cls="btn btn--ghost btn--xs", title=t("documents.return_to_unmatched")),
                Form(
                    Input(type="hidden", name="payment_index", value=str(p.get("index", 0))),
                    operation_key_input(),
                    Button(t("btn.confirm_return_to_unmatched"), type="submit", cls="btn btn--danger btn--xs"),
                    hx_post=f"/docs/{entity_id}/delete-payment", hx_swap="none",
                    cls="inline-form inline-form--compact",
                ),
                cls="void-inline",
            ))
        elif p.get("held_by") == STRIPE:
            void_cell = Td(Span(t("documents.refund_in_stripe"), cls="text-muted small"))
        elif not voided and is_operator:
            refund_form = ""
            p_left = round_money(p_amount, currency) - round_money(p.get("refunded") or 0, currency)
            if p_method not in CREDIT_APPLICATION_METHODS and p_left > 0:
                refund_form = Details(
                    Summary(t("btn.refund"), cls="btn btn--ghost btn--xs", title=t("documents.refund_this_payment")),
                    Form(
                        Input(type="hidden", name="payment_index", value=str(p.get("index", 0))),
                        operation_key_input(),
                        Input(type="number", name="amount", value=input_money(p_left, currency), step=money_step,
                              min=money_step, max=input_money(p_left, currency), cls="form-input form-input--sm"),
                        Input(type="date", name="payment_date", value=today, cls="form-input form-input--sm"),
                        Button(t("btn.refund"), type="submit", cls="btn btn--secondary btn--xs"),
                        hx_post=f"/docs/{entity_id}/refund", hx_swap="none",
                        cls="inline-form inline-form--compact",
                    ),
                    cls="void-inline",
                )
            void_cell = Td(
                Span(t("documents.stripe_released"), cls="text-muted small") if p.get("stripe_released_at") else "",
                refund_form,
                Details(
                    Summary(icon("trash"), cls="btn btn--ghost btn--xs", title=t("documents.void_this_payment")),
                    Form(
                        Input(type="hidden", name="payment_index", value=str(p.get("index", 0))),
                        operation_key_input(),
                        Input(type="text", name="void_reason", placeholder=t("documents.reason_placeholder"), cls="form-input form-input--sm"),
                        Button(t("btn.confirm_void"), type="submit", cls="btn btn--danger btn--xs"),
                        hx_post=f"/docs/{entity_id}/void-payment", hx_swap="none",
                        cls="inline-form inline-form--compact",
                    ),
                    cls="void-inline",
                ),
                cls="payment-actions",
            )
        else:
            void_cell = Td()

        history_rows.append(Tr(
            Td(format_value(p_date, "date")),
            Td(format_value(p_method, "badge")),
            link_col,
            Td(p_ref or EMPTY, *dispute_notes(p.get("disputes"))),
            Td(fmt_money(p_amount, currency),
               Div(t("documents.refunded_amount", amount=fmt_money(p["refunded"], currency)), cls="text-muted small")
               if p.get("refunded") else "", cls="cell--number"),
            void_cell,
            cls=row_cls,
        ))

    history_table = ""
    if history_rows:
        _hist_header = t("documents.applied_to") if is_credit_note else t("documents.bank")
        history_table = Table(
            Thead(Tr(Th(t("th.date")), Th(t("label.method")), Th(_hist_header), Th(t("label.reference")), Th(t("label.amount"), cls="cell--number"), Th(""))),
            Tbody(*history_rows),
            cls="data-table data-table--compact",
        )

    # --- Summary line ---
    if is_credit_note:
        summary_line = Div(
            Span(t("documents.credit_total", amount=fmt_money(total_val, currency)), cls="total-label"),
            Span(t("documents.applied_amount", amount=fmt_money(amount_paid, currency)), cls="total-label"),
            Span(t("documents.remaining_amount", amount=fmt_money(outstanding_d, currency)),
                 cls="total-value" + (" total-value--alert" if outstanding_d > 0 else " total-value--success")),
            cls="payment-summary",
        )
    else:
        paid_label = t("documents.total_paid", paid=fmt_money(amount_paid, currency), total=fmt_money(total_val, currency))
        # A bill whose goods all went back owes nothing because of the return, not a payment.
        if outstanding_d == 0 and status == "returned":
            outstanding_label = t("documents.returned_nothing_owed", amount=fmt_money(outstanding_d, currency))
        elif outstanding_d == 0:
            outstanding_label = t("documents.paid_in_full")
        else:
            outstanding_label = t("documents.outstanding_amount", amount=fmt_money(outstanding_d, currency))
        outstanding_cls = "total-value--success" if outstanding_d == 0 else "total-value--alert"
        summary_line = Div(
            Span(paid_label, cls="total-label"),
            Span(outstanding_label, cls=f"total-value {outstanding_cls}"),
            _collection_status(doc.get("collection"), tz),
            cls="payment-summary",
        )

    # --- Add Payment / Apply Credit form ---
    # Only show form if there's outstanding balance
    add_form = ""
    if outstanding_d > 0:
        _methods = [Option(t("doc.cash"), value="cash"), Option(t("doc.bank_transfer"), value="transfer"),
                    Option(t("doc.card"), value="card"), Option(t("doc.check"), value="check"), Option(t("doc.other"), value="other")]
        _bank_opts = _bank_account_options(bank_accounts, default_code=bank_accounts[0].get("chart_account_code") if bank_accounts else None)

        if is_credit_note:
            options = _note_target_options(doc, targets or [])
            # Picking a document fills in the most this note can settle on it.
            fill = {oid: input_money(min(owed, outstanding_d), currency) for oid, _label, owed in options}
            add_form = Div(
                # Apply to Invoice / Bill form
                Div(
                    H4(add_label, cls="form-subtitle"),
                    Form(
                        Div(
                            Div(Label(t(note["target_label"]), cls="form-label"),
                                searchable_select("target_doc_id", [(oid, label) for oid, label, _owed in options], record_type="doc",
                                                  search_url=f"/docs/{entity_id}/credit-target-options"),
                                cls="form-group"),
                            Div(Label(t("label.amount"), cls="form-label"),
                                Input(type="number", name="amount", value=money_value,
                                      step=money_step, min="0", cls="form-input"), cls="form-group"),
                            Div(Label(t("th.date"), cls="form-label"),
                                Input(type="date", name="date", value=today, cls="form-input"), cls="form-group"),
                            cls="form-row",
                        ),
                        operation_key_input(),
                        Div(Button(t("btn.apply"), type="submit", cls="btn btn--primary"), cls="form-actions"),
                        hx_post=f"/docs/{entity_id}/{note['apply_path']}",
                        hx_swap="none",
                        cls="form-card",
                        data_fill=_json.dumps(fill),
                        onchange="if(event.target.name==='target_doc_id'){var v=JSON.parse(this.dataset.fill)[event.target.value];"
                                 "if(!v){var el=Array.from(this.querySelectorAll('.combobox-option')).find("
                                 "x=>x.dataset.value===event.target.value);v=el&&el.dataset.amount;}"
                                 "if(v)this.elements.amount.value=v;}",
                    ),
                    cls="payment-form-section",
                ),
                # Refund form: to the customer, or from the supplier
                Div(
                    H4(t(note["refund_title"]), cls="form-subtitle"),
                    Form(
                        Div(
                            Div(Label(t("label.amount"), cls="form-label"),
                                Input(type="number", name="amount", value=money_value,
                                      step=money_step, min="0", cls="form-input"), cls="form-group"),
                            Div(Label(t("th.date"), cls="form-label"),
                                Input(type="date", name="date", value=today, cls="form-input"), cls="form-group"),
                            Div(Label(t("label.method"), cls="form-label"),
                                Select(*_methods, name="method", cls="form-input"), cls="form-group"),
                            Div(Label(t("label.bank_account"), cls="form-label"),
                                Select(*_bank_opts, name="bank_account", cls="form-input"), cls="form-group"),
                            # No conversion rate field: a refund is issued at the
                            # rate the credit note itself carries, which the
                            # endpoint reads from the note. An input here would
                            # invite a rate the refund never uses.
                            Div(Label(t("label.reference"), cls="form-label"),
                                Input(type="text", name="reference", cls="form-input"), cls="form-group"),
                            cls="form-row",
                        ),
                        operation_key_input(),
                        Div(Button(t("btn.refund"), type="submit", cls="btn btn--secondary"), cls="form-actions"),
                        hx_post=f"/docs/{entity_id}/refund-credit", hx_swap="none", cls="form-card",
                    ),
                    cls="payment-form-section",
                ),
            )
        else:
            # Standard payment form for invoices and bills
            add_form = Div(
                H4(add_label, cls="form-subtitle"),
                Form(
                    Div(
                        Div(Label(t("label.amount"), cls="form-label"),
                            Input(type="number", name="amount", value=money_value,
                                  step=money_step, min="0", cls="form-input"), cls="form-group"),
                        Div(Label(t("th.date"), cls="form-label"),
                            Input(type="date", name="payment_date", value=today, cls="form-input"), cls="form-group"),
                        Div(Label(t("label.method"), cls="form-label"),
                            Select(*_methods, name="method", cls="form-input"), cls="form-group"),
                        Div(Label(t("label.bank_account"), cls="form-label"),
                            Select(*_bank_opts, name="bank_account", cls="form-input"), cls="form-group"),
                        Div(Label(t("label.conversion_rate"), cls="form-label", title=t("documents.tip_conversion_rate")),
                            Input(type="number", name="conversion_rate",
                                  value=str(doc.get("conversion_rate") or 1),
                                  step="any", min="0", cls="form-input"),
                            cls="form-group"),
                        Div(Label(t("label.reference"), cls="form-label"),
                            Input(type="text", name="reference", cls="form-input"), cls="form-group"),
                        cls="form-row",
                    ),
                    _payment_fund_split(fund_open, outstanding_d, currency),
                    operation_key_input(),
                    Div(Button(t("btn.save_payment"), type="submit", cls="btn btn--primary"), cls="form-actions"),
                    hx_post=f"/docs/{entity_id}/payment", hx_swap="none", cls="form-card",
                ),
                cls="payment-form-section",
            )

    return Div(
        section_header(section_title, icon_name=section_icon),
        history_table,
        summary_line,
        add_form,
        id="doc-payments", cls="doc-section payment-section", **DOC_MONEY_ATTRS,
    )


def _shipment_fields(doc: dict, entity_id: str, is_draft: bool) -> list:
    """Shipment section rows for a shipping document (list_type="shipping_doc").

    The draft exposes every header field the two printouts (Delivery Note /
    Commercial Invoice) can render - a printout never carries a field the user
    could not see and edit here first. Closed-set fields (incoterms, reason for
    export) are fixed selects; countries are searchable datalists (free text
    still saves); the rest use the standard editable cell.
    """
    from celerp.services.shipping import COUNTRIES, INCOTERMS_2020, REASONS_FOR_EXPORT

    def _fixed_select(field: str, options: list[tuple[str, str]]) -> FT:
        current = str(doc.get(field) or "")
        if not is_draft:
            _label = dict(options).get(current, current)
            return Span(_label or "--", cls="meta-value")
        _url = f"/lists/{entity_id}/field/{field}"
        return Select(
            Option("--", value="", selected=(not current)),
            *[Option(label, value=val, selected=(val == current)) for val, label in options],
            name="value",
            onchange=call('_celerpPatchListField', THIS, _url),
            cls="filter-select",
        )

    def _country_cell(field: str) -> FT:
        current = str(doc.get(field) or "")
        if not is_draft:
            return Span(current or "--", cls="meta-value")
        # Native searchable dropdown (same pattern as the setup currency picker);
        # `change` fires on a datalist pick and on leaving a typed value.
        _url = f"/lists/{entity_id}/field/{field}"
        return Input(
            type="text", name="value", value=current, list="country-options",
            autocomplete="off", placeholder=t("documents.type_to_search"),
            onchange=call('_celerpPatchListField', THIS, _url),
            cls="form-input",
        )

    def _text_cell(field: str) -> FT:
        return Div(Div(t(f"doc.{field}"), cls="form-label"),
                   _doc_display_cell(entity_id, field, doc.get(field), "list"), cls="form-group")

    rows = [
        _text_cell("carrier"),
        _text_cell("tracking"),
        Div(Div(t("doc.incoterms"), cls="form-label"),
            _fixed_select("incoterms", [(c, c) for c in INCOTERMS_2020]), cls="form-group"),
        Div(Div(t("doc.reason_for_export"), cls="form-label"),
            _fixed_select("reason_for_export", [(c, t(f"reason_export.{c}")) for c in REASONS_FOR_EXPORT]), cls="form-group"),
        _text_cell("package_count"),
        _text_cell("gross_weight"),
        Div(Div(t("doc.country_of_export"), cls="form-label"), _country_cell("country_of_export"), cls="form-group"),
        Div(Div(t("doc.country_of_destination"), cls="form-label"), _country_cell("country_of_destination"), cls="form-group"),
        _text_cell("importer"),
        Datalist(*[Option(value=c) for c in COUNTRIES], id="country-options"),
    ]
    _srcs = [str(s) for s in (doc.get("source_docs") or []) if s]
    if _srcs:
        _links = []
        for _s in _srcs:
            _ref = _s.split(":", 1)[1] if ":" in _s else _s
            if _links:
                _links.append(Span(", "))
            _links.append(A(_ref, href=f"/docs/{_s}", cls="auth-link"))
        rows.append(Div(Div(t("doc.source_doc"), cls="form-label"),
                        Div(*_links), cls="form-group"))
    return rows


def _ship_to_picker(doc_id: str, current_address: str, locations: list, is_list: bool = False) -> FT:
    """Purchasing-doc Ship To: dropdown of company locations, patches contact_shipping_address."""
    base = f"/lists/{doc_id}" if is_list else f"/docs/{doc_id}"

    def _addr_text(loc: dict) -> str:
        return unwrap_address(loc.get("address")) or loc.get("name") or ""

    options = [Option(t("documents.select_address_lower"), value="", selected=(not current_address))]
    for loc in locations:
        addr_text = _addr_text(loc)
        options.append(Option(
            loc.get("name") or addr_text,
            value=addr_text,
            selected=(addr_text == current_address),
        ))
    # Preserve unknown free-text value
    known = {_addr_text(l) for l in locations}
    if current_address and current_address not in known and current_address != "--":
        options.append(Option(t("documents.custom_address", address=current_address[:40]), value=current_address, selected=True))
    # GDR: always include Add new option
    options.append(Option(t("documents.add_new_location"), value="__add_new__"))

    return Div(
        Select(
            *options,
            name="value",
            hx_patch=f"{base}/field/contact_shipping_address",
            hx_target="closest .editable-cell",
            hx_swap="outerHTML",
            hx_trigger="change",
            onchange="if(this.value==='__add_new__'){celerpOpen('/settings/inventory?tab=locations','_blank');this.value='';return;}",
            cls="cell-input cell-input--select",
        ),
        cls="editable-cell editable-cell--editing",
    ) if locations else _doc_display_cell(doc_id, "contact_shipping_address", current_address or "--")


def _shipping_addresses(contact: dict) -> list[dict]:
    """A contact's shipping addresses, the choices of a sales document's Ship To."""
    return [a for a in (contact.get("addresses") or [])
            if isinstance(a, dict) and a.get("address_type") == "shipping"]


def _contact_ship_to_picker(doc_id: str, current_address: str, contact_shipping_addresses: list, contact_id: str = "") -> FT:
    """Sales-doc Ship To: dropdown of contact's shipping addresses; GDR Add new → contact detail."""
    def _addr_text(a: dict) -> str:
        return a.get("full_address") or a.get("address") or a.get("label") or ""

    add_new_url = f"/contacts/{contact_id}" if contact_id else "/contacts/customers"

    options = [Option(t("documents.select_address_lower"), value="", selected=(not current_address))]
    for a in contact_shipping_addresses:
        addr_text = _addr_text(a)
        label = a.get("label") or a.get("attn") or addr_text[:40]
        options.append(Option(label, value=addr_text, selected=(addr_text == current_address)))
    # Preserve unknown free-text value
    known = {_addr_text(a) for a in contact_shipping_addresses}
    if current_address and current_address not in known and current_address != "--":
        options.append(Option(t("documents.custom_address", address=current_address[:40]), value=current_address, selected=True))
    # GDR: always include Add new option
    options.append(Option(t("documents.add_new_shipping_address"), value="__add_new__"))

    return Div(
        Select(
            *options,
            name="value",
            hx_patch=f"/docs/{doc_id}/field/contact_shipping_address",
            hx_target="closest .editable-cell",
            hx_swap="outerHTML",
            hx_trigger="change",
            onchange=call("celerpAddNew", THIS, "__add_new__", add_new_url, True),
            cls="cell-input cell-input--select",
        ),
        cls="editable-cell editable-cell--editing",
    )


def _company_address_picker(doc_id: str, current_address, company_locations: list) -> FT:
    """Render address as a location picker dropdown if locations exist, else a plain editable cell."""
    current_address = unwrap_address(current_address)  # may arrive as a structured dict, not a string

    def _addr_text(loc: dict) -> str:
        return unwrap_address(loc.get("address"))

    # Only locations that actually carry an address can be a "print-from" address. A location with no
    # address (e.g. a stub named "Location 2") must never appear here: offering it let users set the
    # company_address field to the location's *name*, which then printed a bogus address.
    addressed = [l for l in (company_locations or []) if _addr_text(l)]
    if not addressed:
        # Fallback: plain editable cell (no usable location addresses configured)
        display = current_address or "--"
        return _doc_display_cell(doc_id, "company_address", display)

    options = [Option(t("documents.select_address_lower"), value="", selected=(not current_address))]
    for loc in addressed:
        addr_text = _addr_text(loc)
        options.append(Option(
            loc.get("name") or addr_text,
            value=addr_text,
            selected=(addr_text == current_address),
        ))
    # Free-text option if current_address doesn't match any location
    known = {_addr_text(l) for l in addressed}
    if current_address and current_address not in known and current_address != "--":
        options.append(Option(t("documents.custom_address", address=current_address[:40]), value=current_address, selected=True))

    return Div(
        Select(
            *options,
            name="value",
            hx_patch=f"/docs/{doc_id}/field/company_address",
            hx_target="closest .editable-cell",
            hx_swap="outerHTML",
            hx_trigger="change",
            cls="cell-input cell-input--select",
        ),
        cls="editable-cell editable-cell--editing",
    )



def _count_forms(key: str) -> dict[str, str]:
    """A count message's singular and plural forms (``<key>_one`` / ``<key>_many``), for the
    page script to pick by count with celerpCount."""
    return {"one": t(f"{key}_one"), "many": t(f"{key}_many")}


def _line_skip_strings() -> dict:
    """The page script's part of the bulk line actions' skip table (LINE_SKIP_REASONS): the
    notice of Print labels, the one line action that runs in the page."""
    from celerp_docs.doc_constants import LINE_SKIP_REASONS
    return {"labels_skipped": _count_forms(LINE_SKIP_REASONS["labels"]["no_item"][0])}


def _receive_summary(line_counts: dict | None) -> str:
    """What a receipt did with its lines: how many added stock, and how many expense and asset
    lines added none. Groups with no lines are left out; no counts, no summary."""
    if not line_counts:
        return ""

    def _n(kind: str) -> str:
        n = int(line_counts.get(kind) or 0)
        return _count_text(f"documents.receive_summary_{kind}", n) if n else ""

    parts = []
    if stock := _n("stock"):
        parts.append(stock)
    no_stock = [g for g in (_n("expense"), _n("asset")) if g]
    if len(no_stock) == 2:
        parts.append(t("documents.receive_summary_no_stock_two", first=no_stock[0], second=no_stock[1]))
    elif no_stock:
        parts.append(t("documents.receive_summary_no_stock", groups=no_stock[0]))
    return " ".join(parts)


def _picked_quantity(text, label: str) -> float | None:
    """A quantity typed against a picked line or lot, read by the one money reader: None when it
    is blank or not above 0 (the caller refuses the pick). Text that reader does not read as a
    number raises ValueError with the not-a-number refusal naming ``label`` and the text."""
    raw = str(text).strip()
    if not raw:
        return None
    try:
        qty = api.typed_amount(raw)
    except api.TypedNumberRefused:
        raise  # a figure no float keeps: money's refusal names it, bounded
    except ValueError:
        raise ValueError(t("documents.err_qty_not_number", label=label, qty=raw)) from None
    return qty if qty > 0 else None


def _selected_line_quantities(form) -> list[tuple[int, float | None]]:
    """(line index, quantity) for each ``qty_<i>`` a line form submitted, in line order; the
    quantity is None unless it is a positive number (text that is no number: see _picked_quantity)."""
    out = []
    for key in sorted((k for k in form.keys() if re.fullmatch(r"qty_\d+", k)), key=lambda k: int(k[4:])):
        idx = int(key[4:])
        out.append((idx, _picked_quantity(form.get(key, ""), t("acct.field_line", n=idx + 1))))
    return out


def _selected_lot_quantities(form) -> list[tuple[int, str, float | None]]:
    """(line index, field name, quantity) for each lot ticked in a line's lot list
    (``lot_<i>_<j>`` naming the lot, ``lot_qty_<i>_<j>`` its quantity), in line and lot order;
    the quantity is None unless it is a positive number (text that is no number: see _picked_quantity)."""
    out = []
    keys = (k for k in form.keys() if re.fullmatch(r"lot_\d+_\d+", k))
    for key in sorted(keys, key=lambda k: tuple(int(x) for x in k[4:].split("_"))):
        idx = int(key[4:].split("_")[0])
        out.append((idx, key, _picked_quantity(form.get(f"lot_qty_{key[4:]}", ""), t("acct.field_line", n=idx + 1))))
    return out


def _return_measures(form, key: str) -> dict | str:
    """The weight and pieces a return row gave (``weight_<key>``, ``pieces_<key>``), or the
    message refusing one that is not a number. A field left blank is not known, and is not sent."""
    measures = {}
    for measure in ("weight", "pieces"):
        raw = str(form.get(f"{measure}_{key}", "")).strip()
        if not raw:
            continue
        try:
            measures[measure] = api.typed_amount(raw)
        except ValueError as refused:
            return api.typed_refusal(refused, t(f"lines.{measure}_invalid"))
    return measures


# Refusals of a return by line that name the line to return by lot instead.
_RETURN_BY_LOT_KEYS = ("docs.return_line_by_lot", "docs.return_line_measure_lots")


def _line_action_rows(line_items: list, available, unit, none_left: str, unit_map: dict, note=None,
                      extra=None, refusable: bool = False) -> list:
    """One row per document line for a form acting on the selected lines, a fieldset the page
    script shows and enables only while its line is selected. A line with something to act on
    offers all of it, ``available(line)`` in ``unit(line)``, stepping by what that unit allows in
    ``unit_map``; any other line says ``none_left``
    and submits nothing. ``note(line, has_some)``, when given, may return a plain reason shown
    in place of ``none_left`` or beside the field. ``extra(line, index)``, when given, returns
    further fields shown after the quantity of a line that has something to act on. With
    ``refusable``, a selected line with nothing to act on still names itself (``pick_<i>``), so
    the server can say why it cannot be acted on rather than the form going quiet."""
    rows = []
    for i, li in enumerate(line_items):
        qty = available(li)
        label = Span(li.get("sku") or li.get("description") or li.get("name") or "--", cls="receive-row__label")
        why = note(li, qty > 1e-9) if note else ""
        if qty <= 1e-9:
            body = [label, Span(why or none_left, cls="text-muted")]
            if refusable and li.get("line_id"):
                body.append(Input(type="hidden", name=f"pick_{i}", value=li["line_id"]))
        else:
            body = [label, _panel_field(t("label.quantity"),
                                        _line_qty_input(f"qty_{i}", qty, unit(li), qty, step=quantity_step(unit(li), unit_map)),
                                        why, "receive-row__note"),
                    *(extra(li, i) if extra else [])]
            if li.get("line_id"):
                body.append(Input(type="hidden", name=f"line_id_{i}", value=li["line_id"]))
        rows.append(Fieldset(*body, cls="receive-row inline-form-row", data_line_index=str(i),
                             disabled=True, style="display:none"))
    return rows


def _receive_remaining(line: dict) -> float:
    return max(0.0, float(line.get("quantity") or 0) - float(line.get("quantity_received") or 0))


def _receive_rows(line_items: list, unit_map: dict) -> list:
    """Receive Goods rows: a line still awaiting goods offers what it awaits, in its purchase unit."""
    return _line_action_rows(
        line_items,
        _receive_remaining,
        lambda li: li.get("purchase_unit") or li.get("unit") or "",
        t("documents.already_received"),
        unit_map,
        note=lambda li, has_some: " · ".join((
            f'{t("doc.ordered")}: {float(li.get("quantity") or 0):g}',
            t("documents.received_total", amount=f'{float(li.get("quantity_received") or 0):g}'),
            t("documents.remaining_amount", amount=f'{_receive_remaining(li):g}'),
        )) if has_some else "",
    )


def _return_held_note(li: dict, has_some: bool) -> str:
    """Why part or all of what a line brought in cannot go back now, from the document's
    ``return_held`` (reason -> stock units): "2 reserved, 1 sold"; empty when nothing is held.
    Goods split off into other lots name those lots (``return_split_lots``)."""
    held = li.get("return_held") or {}
    lots = ", ".join(li.get("return_split_lots") or [])
    parts = [t(f"documents.return_held_{reason}", qty=f"{units:g}", lots=lots)
             for reason, units in held.items() if units > 1e-9]
    if not parts:
        return ""
    return t("documents.return_held_some" if has_some else "documents.return_held_none", held=", ".join(parts))


def _return_note(li: dict, has_some: bool) -> str:
    """A Return Goods row's counts, Received, Returned and Returnable, all in the stock units the
    row takes back, then what holds the rest."""
    counts = t("documents.return_counts",
               received=f"{float(li.get('quantity_brought_in', li.get('quantity_received')) or 0):g}",
               returned=f"{float(li.get('quantity_sent_back') or 0):g}",
               returnable=f"{float(li.get('returnable_quantity') or 0):g}")
    held = _return_held_note(li, has_some)
    return f"{counts}. {held}" if held else counts


def _return_measure_inputs(meta: dict, key: str, disabled: bool = False,
                           cls: str = "li-measure-input") -> list:
    """The optional weight and pieces fields of a Return Goods row (``weight_<key>``,
    ``pieces_<key>``), for the measures its item keeps beside its quantity: weight when the
    item has one and is not sold by weight, pieces likewise."""
    out = []
    if not meta.get("qty_is_weight") and (meta.get("weight") is not None or meta.get("weight_unit")):
        out.append(_panel_field(t("th.weight"), _line_measure_input(
            f"weight_{key}", t("inventory.ph_weight_optional"), meta.get("weight_unit") or "", "any", disabled, cls)))
    if not meta.get("qty_is_pieces") and meta.get("pieces") is not None:
        out.append(_panel_field(t("field.label.pieces"), _line_measure_input(
            f"pieces_{key}", t("inventory.ph_pieces_optional"), "", "1", disabled, cls)))
    return out


def _return_lot_picker(li: dict, i: int, unit_map: dict, meta: dict) -> FT | None:
    """A Return Goods row's lot list, closed until opened: each lot the line can send goods
    back from, with what of it is free to go back and its own measures, ticked with a
    quantity of its own. A lot offers weight and pieces fields for the measures it keeps
    itself; whether the quantity is already one of them comes from the line's item (``meta``). While the list is open the line sends its ticked lots instead of its
    quantity (the page enables a lot's fields once it is ticked)."""
    lots = li.get("return_lots") or []
    if not lots:
        return None
    unit = li.get("unit") or ""
    esc = "if(event.key==='Escape'){this.blur();event.preventDefault();}"

    def measure(value, unit_label: str = "") -> str:
        return "--" if value is None else f"{to_float(value):g} {unit_label}".strip()

    rows = []
    for j, lot in enumerate(lots):
        key, qty = f"lot_{i}_{j}", float(lot.get("quantity") or 0)
        facts = [f"{t('documents.return_lot_free')}: {qty:g} {display_unit(unit)}".strip(),
                 f"{t('th.weight')}: {measure(lot.get('weight'), display_unit(lot.get('weight_unit')))}",
                 f"{t('inventory.th_pieces')}: {measure(lot.get('pieces'))}"]
        rows.append(Div(
            Label(Input(type="checkbox", name=key, value=lot["item_id"], cls="return-lot-pick", disabled=True,
                        onkeydown=esc),
                  Span(lot.get("label") or "--", cls="receive-row__label")),
            _line_qty_input(f"lot_qty_{i}_{j}", qty, unit, qty, step=quantity_step(unit, unit_map), disabled=True,
                            cls="return-lot-qty"),
            *_return_measure_inputs({**meta, "weight": lot.get("weight"), "weight_unit": lot.get("weight_unit"),
                                     "pieces": lot.get("pieces")}, key, disabled=True, cls="return-lot-measure"),
            Span(" · ".join(facts), cls="text-muted receive-row__note"),
            Span(t("documents.return_lot_whole_only"), cls="badge badge--amber") if lot.get("whole_only") else None,
            cls="return-lot inline-form-row",
        ))
    return Details(Summary(t("documents.return_by_lot")), *rows, cls="return-lots", data_line_index=str(i))


def _return_row_extras(item_meta_map: dict, unit_map: dict):
    """What a Return Goods row offers after its quantity: optional weight and pieces fields
    (blank means the measure of what goes back, and so of what stays, is not known), and the
    line's lot list."""
    def extras(li: dict, i: int) -> list:
        meta = item_meta_map.get(li.get("entity_id") or li.get("item_id") or "") or {}
        out = _return_measure_inputs(meta, str(i))
        if out:
            out.append(Span(t("documents.return_measure_blank_hint"), cls="form-hint receive-row__hint"))
        return [*out, _return_lot_picker(li, i, unit_map, meta)]
    return extras


def _return_rows(line_items: list, unit_map: dict, item_meta_map: dict) -> list:
    """Return Goods rows: a line offers what of its goods is on hand and free, in stock units,
    with optional fields for the weight and pieces going back and a list of its lots to return
    from instead, and says what holds the rest."""
    return _line_action_rows(
        line_items,
        lambda li: float(li.get("returnable_quantity") or 0),
        lambda li: li.get("unit") or "",
        t("documents.nothing_to_return"),
        unit_map,
        _return_note,
        _return_row_extras(item_meta_map, unit_map),
    )


# A Return Goods row's lot list: while it is open the row sends its ticked lots, each lot's
# fields enabled once it is ticked, and not the line's own quantity. A refusal naming a line
# to return by lot opens that line's list.
_RETURN_LOTS_JS = """
(function(){
  if(window._celerpReturnLots) return;
  window._celerpReturnLots=true;
  function sync(d){
    var row=d.closest('fieldset.receive-row');
    if(!row) return;
    row.querySelectorAll('input').forEach(function(inp){
      if(inp.type==='hidden') return;
      var lot=inp.closest('.return-lot');
      if(!lot){ inp.disabled=d.open; return; }
      if(inp.classList.contains('return-lot-pick')){ inp.disabled=!d.open; return; }
      inp.disabled=!(d.open&&lot.querySelector('.return-lot-pick').checked);
    });
  }
  document.addEventListener('toggle',function(e){
    if(e.target.matches&&e.target.matches('details.return-lots')) sync(e.target);
  },true);
  document.addEventListener('change',function(e){
    if(e.target.classList&&e.target.classList.contains('return-lot-pick')) sync(e.target.closest('details.return-lots'));
  });
  document.body.addEventListener('celerpOpenReturnLots',function(e){
    var d=document.querySelector('#li-bulk-revert-btn details.return-lots[data-line-index="'+e.detail.line+'"]');
    if(!d) return;
    d.open=true;
    sync(d);
    var first=d.querySelector('.return-lot-pick');
    // Once the page is done with the response, which would otherwise take the focus back.
    if(first) setTimeout(function(){ first.focus(); },0);
  });
})();
"""


def _line_action_submit(label: str, cls: str, **attrs) -> FT:
    """The submit button of a line action form. The second click of a double click does
    nothing, so the action's confirm is asked once; the form disables the button while its
    request is on the way."""
    return Button(label, type="submit", cls=cls, onclick="if(event.detail>1)event.preventDefault()", **attrs)


def _li_bulk_toolbar(entity_id: str, is_list: bool, labels_only: bool = False, show_fulfill: bool = False, is_inbound: bool = False, inbound_line_items: list | None = None, locations: list | None = None, scan_marks: bool = False, show_reserve: bool = False, show_release: bool = False, can_delete: bool = True, unit_map: dict | None = None, item_meta_map: dict | None = None, draw_panel: FT | None = None, show_back_to_memo: bool = False, show_return: bool | None = None) -> FT:
    """Bulk action toolbar for line items. Hidden until JS detects 1+ checked rows.
    labels_only=True: finalized docs - only Print Labels action, no delete.
    can_delete=False: the line structure is locked (a counting audit), so no Delete selected.
    show_fulfill=True: add Set as shipped / Set as available as dropdown options.
    show_reserve=True: add Set as reserved (ledger-neutral) as a dropdown option.
    show_release=True: add Set as available alone, for a draft that may still hold stock
    (a draft cannot reserve, but gives back what it holds).
    is_inbound=True: show Receive Goods / Return Goods for the selected lines' quantities.
    show_return: on an inbound document, whether Return Goods is offered, apart from Receive Goods
    (which then shows only while a line awaits goods); None keeps both on show_fulfill.
    unit_map: the company units, so each quantity field steps by what its unit allows.
    item_meta_map: the lines' item measures, so a return row offers the weight and pieces its item keeps.
    draw_panel: a live memo's Invoice selected panel (_draw_panel), offered as an action.
    show_back_to_memo=True: a draft invoice offers Back to memo for lines invoiced from a memo.
    Two-stage: select action → confirm button appears. Print Labels only shown when
    celerp-labels is installed (slot-driven, DRY)."""
    from celerp.modules.slots import get as get_slot
    labels_action = next(
        (a for a in get_slot("bulk_action") if a.get("_module") == "celerp-labels"),
        None,
    )
    if is_inbound and show_return is None:
        show_return = show_fulfill
    elif is_inbound:
        # The document page says what can go back (show_return), so Receive Goods follows only
        # what is left to receive: each is offered independent of the other.
        _lines = inbound_line_items or []
        show_fulfill = show_fulfill and any(
            float(li.get("quantity") or 0) - float(li.get("quantity_received") or 0) > 1e-9 for li in _lines)
    _fulfill_label = t("doc.receive_goods") if is_inbound else t("documents.set_as_shipped")
    _revert_label = t("documents.return_goods") if is_inbound else t("documents.set_as_available")
    _reserve_label = t("documents.set_as_reserved")
    if not labels_only:
        options = [
            Option(t("doc.action"), value="", disabled=True, selected=True),
        ]
        if can_delete:
            options.append(Option(t("btn.delete_selected"), value="li-delete"))
        if labels_action:
            options.append(Option(t("doc.print_labels"), value="mod:labels_print-bulk"))
        if show_fulfill:
            options.append(Option(_fulfill_label, value="li-fulfill"))
        if show_reserve:
            options.append(Option(_reserve_label, value="li-reserve"))
        if (show_return if is_inbound else (show_fulfill or show_reserve or show_release)):
            options.append(Option(_revert_label, value="li-revert"))
        if show_back_to_memo:
            options.append(Option(t("btn.back_to_memo"), value="li-back-to-memo"))
    else:
        options = [
            Option(t("doc.action"), value="", disabled=True, selected=True),
        ]
        if labels_action:
            options.append(Option(t("doc.print_labels"), value="mod:labels_print-bulk"))
        if show_fulfill:
            options.append(Option(_fulfill_label, value="li-fulfill"))
        if show_reserve:
            options.append(Option(_reserve_label, value="li-reserve"))
        if (show_return if is_inbound else (show_fulfill or show_reserve)):
            options.append(Option(_revert_label, value="li-revert"))
        if draw_panel is not None:
            options.append(Option(t("btn.invoice_selected"), value="li-invoice"))
    # Marking/reverting scanned highlights on a finalized audit is a row-selection action, not a button.
    if scan_marks:
        options.append(Option(t("documents.mark_as_scanned"), value="li-mark-scanned"))
        options.append(Option(t("documents.clear_scanned"), value="li-clear-scanned"))
    children = [
        Span(t("doc.0_rows_selected"), id="li-bulk-count", cls="bulk-count"),
        Select(*options, id="li-bulk-select", cls="form-input form-input--sm",
               onchange="liBulkActionSelected(this.value)"),
    ]
    if not labels_only and can_delete:
        children.append(
            Button(t("btn.delete_selected"), type="button", id="li-bulk-delete-btn",
                   cls="btn btn--danger btn--sm", style="display:none",
                   onclick="liBulkDeleteConfirmed()"),
        )
    children += [
        Button(t("doc.print_labels"), type="button", id="li-bulk-labels-btn",
               cls="btn btn--secondary btn--sm", style="display:none",
               onclick="liBulkLabelsConfirmed()"),
    ]
    if show_back_to_memo:
        children.append(
            Button(t("btn.back_to_memo"), type="button", id="li-bulk-backmemo-btn",
                   cls="btn btn--secondary btn--sm", style="display:none",
                   onclick="liBulkBackToMemo(event)"),
        )
    if draw_panel is not None:
        children.append(draw_panel)
    if scan_marks:
        children += [
            Button(t("documents.mark_as_scanned"), type="button", id="li-bulk-markscan-btn",
                   cls="btn btn--secondary btn--sm", style="display:none",
                   onclick="liBulkSetScanned(true, event)"),
            Button(t("documents.clear_scanned"), type="button", id="li-bulk-clearscan-btn",
                   cls="btn btn--secondary btn--sm", style="display:none",
                   onclick="liBulkSetScanned(false, event)"),
        ]
    if show_fulfill or show_reserve or show_release or (is_inbound and show_return):
        if is_inbound:
            loc_opts = [Option(loc.get("name", ""), value=loc.get("id", "")) for loc in (locations or [])]
            loc_el = (Select(*loc_opts, name="location_id", cls="form-input form-input--sm", id="li-bulk-location")
                      if loc_opts else "")
            children += [
                (Form(
                    _panel_title(_fulfill_label),
                    *_receive_rows(inbound_line_items or [], unit_map or {}),
                    operation_key_input(),
                    Div(
                        _panel_field(t("label.location"), loc_el) if loc_el else "",
                        _line_action_submit(_fulfill_label, "btn btn--primary"),
                        cls="line-action-panel__actions",
                    ),
                    id="li-bulk-fulfill-btn", cls="line-action-panel",
                    style="display:none",
                    hx_post=f"/docs/{entity_id}/receive",
                    hx_swap="none",
                    hx_confirm=t("documents.confirm_receive_selected"),
                    hx_disabled_elt="find button[type=submit]",
                ) if show_fulfill else None),
                Form(
                    _panel_title(_revert_label),
                    *_return_rows(inbound_line_items or [], unit_map or {}, item_meta_map or {}),
                    operation_key_input(),
                    Div(_line_action_submit(_revert_label, "btn btn--primary"), cls="line-action-panel__actions"),
                    id="li-bulk-revert-btn", cls="line-action-panel",
                    style="display:none",
                    hx_post=f"/docs/{entity_id}/return-goods",
                    hx_swap="none",
                    hx_confirm=t("documents.confirm_return_selected"),
                    hx_disabled_elt="find button[type=submit]",
                ),
                Script(_RETURN_LOTS_JS),
            ]
        else:
            if show_fulfill:
                # A plain button, as Set as reserved is, so it confirms the same way: the count
                # and the lines it will leave as they are. It carries its own address, as the
                # inbound Receive form does, so the page script names no shipping route.
                children.append(
                    Button(_fulfill_label, type="button", id="li-bulk-fulfill-btn",
                           cls="btn btn--primary btn--sm", style="display:none",
                           data_url=f"/docs/{entity_id}/fulfill-lines",
                           onclick="liBulkFulfillConfirmed(event)"),
                )
            if show_reserve:
                children.append(
                    Button(_reserve_label, type="button", id="li-bulk-reserve-btn",
                           cls="btn btn--primary btn--sm", style="display:none",
                           onclick="liBulkReserveConfirmed(event)"),
                )
            # "Set as available" sends the whole selection to set-available in one request: held
            # lines give their hold back, shipped lines take their goods back. A plain button (not
            # an HTMX form) so the handler can check every return quantity and confirm first.
            children.append(
                Button(_revert_label, type="button", id="li-bulk-revert-btn",
                       cls="btn btn--warning btn--sm", style="display:none",
                       onclick="liBulkAvailableConfirmed(event)"),
            )
    return Div(
        *children,
        id="li-bulk-toolbar",
        cls="bulk-toolbar bulk-toolbar--overlay",
        style="display:none",
        **operation_key_attrs(),
    )


async def doc_detail_connectors(company: dict) -> set[str]:
    """The connectors this company is connected to among those the document detail slots require."""
    return await connected_connector_ids(
        str(company.get("id") or ""), required_connectors("doc_detail_actions", "doc_detail_badges"))


def _tax_label(tax: dict) -> str:
    """A tax as the line's tax choice names it: its code (a company tax's name), rate in brackets."""
    name = tax.get("code") or tax.get("name") or tax.get("label") or t("documents.tax")
    return f"{name} ({plain_number(float(tax.get('rate', 0) or 0))}%)"


def _held_taxes(value) -> list:
    """A stored ``doc_taxes`` or line ``taxes`` value as the list the editor shows and sends back
    as it is: every entry, one it cannot read included, so a save never drops it."""
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _held_tax_label(tax) -> str:
    """An entry of _held_taxes as the editor names it: a tax as _tax_label, anything else as its text."""
    return _tax_label(tax) if isinstance(tax, dict) else tax_text(tax)


def _tax_option_value(tax: dict) -> str:
    """The tax choice's option value for a company tax (``name``) or an applied one (``code``)."""
    return f"{tax.get('code') or tax.get('name') or ''}|{float(tax.get('rate', 0) or 0)}"


def _codes_in_force(company_taxes: list | None, doc: dict) -> list:
    """The company taxes a document's tax choices offer: those for its side, each in force on the
    document's day at its rate that day (taxes_on)."""
    return taxes_on(taxes_for(company_taxes or [], doc.get("doc_type", "")), tax_day(doc))


def _shipping_tax_choice(doc: dict, company_taxes: list | None, can_edit: bool) -> FT:
    """The shipping's taxes beside its amount. On an editable draft, a choice of the codes in force
    on the document's day (or No Tax), saved as soon as one is picked; the API builds the tax from
    the code. Stored taxes no single code in force matches show as one option naming them all.
    Elsewhere, their names as text."""
    held = _held_taxes(doc.get("shipping_taxes"))
    stored_label = " + ".join(_held_tax_label(tx) for tx in held)
    if not can_edit:
        return Span(stored_label or t("doc.no_tax"), cls="total-label")
    in_force = _codes_in_force(company_taxes, doc)
    stored = tax_entries(held)
    code_id = stored[0].get("code_id") if len(held) == 1 and len(stored) == 1 else None
    options = [("", t("doc.no_tax"))] + [(tax.get("id", ""), _tax_label(tax)) for tax in in_force if tax.get("id")]
    if not held:
        value = ""
    elif code_id in {val for val, _label in options}:
        value = code_id
    else:
        value = "|stored"
        options.insert(0, (value, stored_label))
    entity_id = doc.get("entity_id") or doc.get("id") or ""
    return searchable_select(
        name="value", options=options, value=value, cls_extra="cell-input cell-input--xs",
        aria_label=t("documents.shipping_tax"), hx_patch=f"/docs/{entity_id}/field/shipping_taxes",
        hx_trigger="change", hx_swap="none",
    )


def _prices_include_tax_row(doc: dict, can_edit: bool) -> FT:
    """Whether the line prices already hold their taxes, at the top of the totals. On an
    editable draft, a Yes or No choice saved as soon as one is picked; the page then reloads,
    as every line's tax changes. Elsewhere, shown only when the prices include tax."""
    on = doc.get("prices_include_tax") is True
    if not can_edit:
        return Div(Span(t("doc.prices_include_tax"), cls="total-label"),
                   Span(t("settings.yes"), cls="total-value"), cls="total-row") if on else ""
    entity_id = doc.get("entity_id") or doc.get("id") or ""
    choice = Select(
        Option(t("settings.no"), value="false", selected=not on),
        Option(t("settings.yes"), value="true", selected=on),
        name="value", id="doc-prices-include-tax", cls="cell-input cell-input--xs",
        aria_label=t("doc.prices_include_tax"), hx_patch=f"/docs/{entity_id}/field/prices_include_tax",
        hx_trigger="change", hx_swap="none",
    )
    return Div(Span(t("doc.prices_include_tax"), cls="total-label"), choice, cls="total-row")


def _line_account_picker(chart_accounts: list | None, value: str) -> FT:
    """A purchase line's account, saved as soon as one is picked. Blank posts the line to
    the company's account for its kind (stock or expense)."""
    return searchable_select(
        name="account_code",
        options=[(a.get("code", ""), account_label(a)) for a in (chart_accounts or []) if a.get("code")],
        value=value,
        placeholder=t("documents.line_account_default"),
        cls_extra="cell-input cell-input--xs",
        allow_custom=True,
        onchange="celerpAutoSave()",
    )


def _stored_doc_tax_rows(doc: dict, currency: str | None, can_edit: bool) -> FT:
    """The document-level taxes stored on a document, each with the amount the API computed for
    what it charges (charged: a self-assessed or withheld tax charges nothing). The page adds
    these amounts to its live total and never recomputes them. On an editable
    draft each row can be removed, and the rows' state rides along with the next line save. An
    entry that is not a tax shows by its text with no amount ("--"), so it can be removed."""
    doc_taxes = _held_taxes(doc.get("doc_taxes"))
    rows = []
    for i, dtax in enumerate(doc_taxes):
        readable = isinstance(dtax, dict)
        amount = to_decimal(dtax.get("amount") if readable and charged(dtax) else 0)
        name = (dtax.get("code") or t("documents.tax")) if readable else tax_text(dtax)
        remove = (Button("×", type="button", cls="btn-disc-edit", title=t("btn.remove"),
                         aria_label=t("documents.remove_doc_tax"), onclick=call('celerpRemoveDocTax', i))
                  if can_edit else "")
        rows.append(Div(
            Span(remove, Span(f"{name}:", cls="total-label"), cls="total-final-left"),
            Span(fmt_money(amount, currency) if readable else "--", cls="total-value"),
            cls="total-row", data_amount=f"{amount}", data_doc_tax_index=str(i)))
    state = (Input(type="hidden", id="doc-taxes-state", value=_json.dumps(doc_taxes))
             if can_edit and doc_taxes else "")
    return Div(*rows, state, id="doc-stored-tax-rows")


def _doc_tax_rows(doc: dict, currency: str, can_edit: bool) -> tuple[FT, FT]:
    """The tax rows of a document's totals, from the amounts the API stored: one row per tax on
    the lines and the shipping (#doc-tax-rows) and the document-level taxes (#doc-stored-tax-rows). The page renders
    them and every line save puts them back in place, so the rows always hold the saved figures."""
    summary = tax_summary(doc)
    # When the stored tax stands as one row (tax_summary), the document taxes it charges are in it.
    stored_tax_rows = (_stored_doc_tax_rows(doc, currency, can_edit)
                       if any(row["document"] for row in summary)
                       or not any(charged(tax) for tax in tax_entries(doc.get("doc_taxes")))
                       else Div(id="doc-stored-tax-rows"))
    rate_row = (Div(Span(t("label.tax_rate"), cls="total-label"),
                    _doc_display_cell(doc.get("entity_id") or doc.get("id") or "", "tax_rate", None),
                    cls="total-row") if _memo_rate_open(doc) else "")
    line_tax_rows = Div(*(Div(Span(f"{tax_row_label(row)}:", cls="total-label"),
                              Span(fmt_money(row["amount"], currency), cls="total-value"), cls="total-row")
                          for row in summary if not row["document"]), rate_row, id="doc-tax-rows")
    return line_tax_rows, stored_tax_rows


def _from_memo_link(li: dict):
    """The "From memo M-12" link to the memo under the quantity of an invoice line drawn from
    it; "" for any other line."""
    drawn = li.get("drawn_from") or {}
    if not drawn.get("memo_id"):
        return ""
    return Div(A(t("documents.line_from_memo", memo=drawn.get("memo_number") or drawn["memo_id"]),
                 href=safe_url(doc_href(drawn["memo_id"])), cls="auth-link"), cls="text-muted drawn-from")


def _memo_take_labels(li: dict) -> list:
    """A memo line's shipped cell once invoices took some of it: On Memo for the units still out,
    then each invoice holding units, linked, as a draft or sold, or Returned once that invoice
    took them back to stock."""
    out, qty = float(li.get("out_quantity") or 0), float(li.get("quantity") or 0)
    labels = []
    if out > 1e-9:
        labels.append(Span(t("documents.line_label_on_memo_part", out=f"{out:g}", qty=f"{qty:g}")
                           if out < qty - 1e-9 else t("inventory.status_on_memo"), cls="badge badge--inactive"))
    for take in li.get("invoiced_on") or []:
        if take.get("taken_back"):
            labels.append(Span(t("documents.line_label_returned"), cls="badge badge--inactive"))
            continue
        key = "documents.line_invoiced_draft" if take.get("status") == "draft" else "documents.line_sold_on"
        labels.append(A(t(key, number=take.get("doc_number") or ""), href=safe_url(doc_href(take.get("invoice_id"))),
                        cls="badge badge--inactive"))
    return labels


def _memo_rate_open(doc: dict) -> bool:
    """Whether a memo's tax was entered as an amount with no rate, so its Rate cell can set one
    (the memo cannot be invoiced in part until it has)."""
    return (doc.get("doc_type") == "memo" and doc.get("status") in MEMO_DRAW_STATUSES and not doc.get("tax_rate")
            and to_float((doc.get("memo_fixed_amounts") or {}).get("tax") or 0) > 0.005)


_FIXED_AMOUNT_LABELS = (("shipping", "doc.shipping"), ("discount", "doc.discount"), ("tax", "doc.tax"))


def _fixed_amounts_text(amounts: dict | None, currency: str) -> str:
    """A memo's fixed amounts as one phrase of labelled figures, "Shipping: $50.00, Discount:
    -$100.00", leaving out the ones that are zero; a discount reads as taken off."""
    parts = []
    for key, label in _FIXED_AMOUNT_LABELS:
        amount = round_money((amounts or {}).get(key) or 0, currency)
        if amount:
            parts.append(f"{t(label)} {fmt_money(-amount if key == 'discount' else amount, currency)}")
    return ", ".join(parts)


def _memo_take_rows(doc: dict, currency: str) -> list:
    """Totals rows of what invoices took from a memo: on a memo, each invoice holding some of its
    fixed amounts, then what is still on the memo; on an invoice, what it took from each memo."""
    if doc.get("doc_type") == "memo":
        fixed = doc.get("memo_fixed_amounts") or {}
        takes = [tk for tk in fixed.get("takes") or [] if _fixed_amounts_text(tk, currency)]
        taken = [Div(Span(t("documents.memo_fixed_taken"), cls="total-label"), cls="total-row"),
                 *(Div(Span(A(tk.get("doc_number") or tk.get("invoice_id"), href=safe_url(doc_href(tk.get("invoice_id"))),
                              cls="auth-link"), cls="total-label"),
                       Span(_fixed_amounts_text(tk, currency), cls="total-value"), cls="total-row")
                   for tk in takes)] if takes else []
        # None on a memo no draw can come from (draft, closed, void): nothing is still on it to bill.
        still = ([Div(Span(t("documents.memo_still_on_memo"), cls="total-label"),
                      Span(fmt_money(fixed["still_on_memo"], currency), id="doc-still-on-memo",
                           cls="total-value"), cls="total-row"),
                  P(t("documents.memo_nothing_out_hint" if _nothing_out(doc) else "documents.memo_still_on_memo_hint"),
                    cls="form-hint total-hint")]
                 if fixed.get("still_on_memo") is not None else [])
        return [*taken, *still]
    return [Div(A(t("documents.invoice_amount_from_memo", amounts=_fixed_amounts_text(tk, currency),
                    memo=tk.get("memo_number") or tk.get("memo_id")), href=safe_url(doc_href(tk.get("memo_id")))),
                cls="total-row total-label--conversion")
            for tk in doc.get("memo_fixed_taken") or [] if _fixed_amounts_text(tk, currency)]


def _nothing_out(doc: dict) -> bool:
    """True when no line of a memo has been shipped to the customer yet."""
    lines = [li for li in doc.get("line_items") or [] if li.get("shipped_label")]
    return bool(lines) and all(li["shipped_label"] == "Not shipped" for li in lines)


# A memo line's shipped state as get_doc derives it (shipped_label) -> its catalog key.
SHIPPED_LABEL_KEYS = {
    "Returned": "documents.line_label_returned",
    "Not shipped": "documents.line_label_not_shipped",
    "On Memo": "inventory.status_on_memo",
    "Sold": "enum.item_status.sold",
}


def _shipped_label(li: dict) -> str:
    """A memo line's shipped state in the user's language, or "" when it was not derived."""
    key = SHIPPED_LABEL_KEYS.get(li.get("shipped_label") or "")
    return t(key) if key else ""


def _draw_panel(entity_id: str, doc: dict, targets: list | None, unit_map: dict) -> FT:
    """Invoice selected on a memo: the units of each selected line to invoice (all it has out
    unless changed), the draft invoice of the same customer to add them to or a new one, and
    the server's preview of what that invoice bills and what stays on the memo."""
    lines = doc.get("line_items") or []
    # A line with nothing out says where its goods are and still asks the preview, which says
    # what to do (set it as shipped first) rather than leaving nothing to confirm. A line with
    # no item has no goods: it stays on the memo, as the preview's note says.
    rows = _line_action_rows(lines, lambda li: float(li.get("out_quantity") or 0),
                             lambda li: li.get("unit") or "", t("documents.line_label_not_shipped"), unit_map,
                             note=lambda li, has_some: "" if has_some else (
                                 _shipped_label(li) if line_item_id(li) else t("documents.draw_row_stays_on_memo")),
                             refusable=True)
    options = [("", t("documents.invoice_target_new")), *((tid, ref) for tid, ref in targets or [])]
    return Form(
        _panel_title(t("btn.invoice_selected")),
        *rows,
        Input(type="hidden", name="currency", value=doc.get("currency") or ""),
        Div(Label(t("documents.invoice_target"), cls="form-label"),
            searchable_select("target_doc_id", options, value="", record_type="doc"), cls="inline-form-row"),
        Div(id="draw-preview", hx_post=f"/docs/{entity_id}/invoice-lines/preview", hx_include="#draw-panel",
            hx_trigger="change from:#draw-panel, input delay:400ms from:#draw-panel, celerpDrawOpen",
            **PREVIEW_ATTRS),
        operation_key_input(),
        # Enabled only by a preview of the current selection (ui.components.preview_confirm).
        _line_action_submit(t("btn.invoice_selected"), "btn btn--primary", disabled=True),
        id="draw-panel", cls="line-action-panel", style="display:none", hx_post=f"/docs/{entity_id}/invoice-lines", hx_swap="none",
        **CONFIRMS_PREVIEW,
        hx_disabled_elt="find button[type=submit]",
        # The preview inside swaps its own answer in; the form's swap and disabled element are the draw's alone.
        hx_disinherit="hx-swap hx-disabled-elt",
    )


def _draw_panel_preview(memo: dict, preview: dict) -> FT:
    """What Invoice selected would do, from the server's dry run: the reason it cannot, or the
    fixed amounts the invoice takes from the memo, its total after the draw and what stays on
    the memo, with a note naming the chosen lines it leaves on the memo. Carries the preview's
    binding, which the confirm sends so the draw is refused unless it is exactly the one shown."""
    currency = memo.get("currency") or ""
    binding = binding_input(preview)
    if preview.get("problems"):
        return Div(*binding, P(refusal_text(preview["problems"]), cls="cell-error"))
    taken = _fixed_amounts_text(preview.get("fixed_taken"), currency)
    total = (preview.get("totals_after") or {}).get("total") or 0
    left = ((preview.get("left_on_memo") or {}).get("fixed") or {}).get("still_on_memo") or 0
    return Div(*binding,
               P(t("documents.draw_takes_fixed", amounts=taken)) if taken else "",
               P(t("documents.draw_preview_totals", total=fmt_money(total, currency))),
               P(t("documents.draw_preview_left", left=fmt_money(left, currency)), cls="text-muted"),
               P(refusal_text(preview["skipped_notice"]), cls="text-muted") if preview.get("skipped_notice") else "")


def _header_discount_row(doc: dict, discount: Decimal, currency: str):
    """The totals panel's whole-document discount row, or None when there is none. A save puts
    the server's row back in place of the page's estimate (_celerpShowStoredMoney)."""
    if round_money(discount, currency) <= 0:
        return None
    pct = to_float(doc.get("discount") or 0)
    # doc.discount carries its trailing colon ("Discount:"); for the % variant build from the
    # colon-less label.discount and re-add the colon after the percentage.
    label = (f"{t('label.discount')} ({pct:g}%):"
             if doc.get("discount_type") == "percentage" and pct else t("doc.discount"))
    return Div(Span(label, cls="total-label"),
               Span(f"-{fmt_money(discount, currency)}", id="doc-header-discount", cls="total-value"),
               id="doc-header-discount-row", cls="total-row")


def _withheld_rows(doc: dict, total: float, currency: str) -> list:
    """The totals panel's rows for tax withheld on the document (its ``withheld``): what is
    withheld and what is left to pay, the total less it. None when nothing is withheld."""
    amounts = withheld_amounts(doc, total, currency)
    if amounts is None:
        return []
    return [Div(Span(t("documents.withheld"), cls="total-label"),
                Span(f"-{fmt_money(amounts['withheld'], currency)}", id="doc-withheld", cls="total-value"),
                cls="total-row"),
            Div(Span(t("documents.amount_payable"), cls="total-label"),
                Span(fmt_money(amounts["payable"], currency), id="doc-amount-payable", cls="total-value"),
                cls="total-row")]


async def _doc_funds(token: str, doc: dict, settings: dict) -> list | None:
    """The company's funds, for the fund controls of a document whose lines post to a fund or
    that came from outside; None with funds off, on any other document, or when they can't be
    read (the controls are left out then)."""
    from celerp.services.journal_accounts import funds_enabled
    from celerp_docs.doc_constants import FUND_DOC_TYPES

    if not funds_enabled(settings) or not (shows_funds(doc) or doc.get("doc_type") in FUND_DOC_TYPES):
        return None
    try:
        return (await api.list_funds(token)).get("items") or []
    except APIError as e:
        if e.status == 401:
            raise
        return None


async def _doc_fund_open(token: str, doc: dict, settings: dict) -> dict | None:
    """An open invoice's or bill's balance by fund, for its payment form; None with funds off, on
    any other document, or when it can't be read (the payment still splits by the rule then)."""
    from celerp.services.journal_accounts import funds_enabled

    if not funds_enabled(settings) or doc.get("doc_type") not in ("invoice", "bill") \
            or doc.get("status") in ("draft", "void") or not (outstanding_balance(doc) or 0) > 0:
        return None
    try:
        return await api.get_doc_fund_open(token, doc.get("entity_id") or doc.get("id") or "")
    except APIError as e:
        if e.status == 401:
            raise
        return None


def _typed_line(line):
    """A line as the editor sent it, its price read from the text typed (api.typed_amount)."""
    if isinstance(line, dict) and isinstance(line.get("unit_price"), str):
        return {**line, "unit_price": api.typed_amount(line["unit_price"])}
    return line


def _local_fund(line):
    """A line as the editor sent it, a local line's Unrestricted stored as no fund."""
    if isinstance(line, dict) and line.get("fund_id") == UNRESTRICTED:
        return {**line, "fund_id": None}
    return line


def _fund_notice(cleared: dict | None) -> str:
    """What a save that changed amounts says about the fund choices it cleared."""
    if not cleared:
        return ""
    lines = ", ".join(str(n) for n in cleared.get("lines") or [])
    if lines:
        return t("fund.choices_cleared_both" if cleared.get("document") else "fund.choices_cleared_lines", lines=lines)
    return t("fund.choices_cleared_document") if cleared.get("document") else ""


def _sent_line_ids(lines: list) -> list[str]:
    """The line ids a line save hands back to its page, one per line it sent.

    The API keeps a well-formed line id as sent and refuses any other, so these are the ids
    the saved lines carry, whatever another writer does after the save. They are taken from
    the request, never from a later read, which could see that writer's lines. A line sent
    with no id (the page always gives its rows one) is handed back an empty one, as its id
    is not known without that read: a line action then refuses it as no longer on the
    record, and acts on nothing."""
    return [str(li.get("line_id") or "") if isinstance(li, dict) else "" for li in lines]


def _doc_money(doc: dict) -> dict:
    """The stored money a document editor puts in place of its own figures after a line save
    (_celerpShowStoredMoney): the tax rows as HTML, the other figures formatted. A shipping
    document's total is its declared value, the subtotal, as its page shows it."""
    currency = doc.get("currency") or "USD"
    doc_type = doc.get("doc_type") or ""
    customs = _list_column_policy(doc_type, (doc.get("list_type") or "") if doc_type == "list" else "")["customs"]
    total = doc.get("total_amount") if doc.get("total_amount") is not None else doc.get("total")
    line_tax_rows, stored_tax_rows = _doc_tax_rows(doc, currency, doc.get("status") == "draft")
    return {"tax_rows_html": to_markup(line_tax_rows), "stored_tax_rows_html": to_markup(stored_tax_rows),
            "subtotal": fmt_money(doc.get("subtotal") or 0, currency),
            "discount_row_html": to_markup(_header_discount_row(doc, to_decimal(doc.get("discount_amount")), currency)),
            "total": fmt_money((doc.get("subtotal") if customs else total) or 0, currency),
            "outstanding": fmt_money(doc_value(doc, "amount_outstanding") or 0, currency)}


def persist_then_post(url: str, confirm: str | None = None, form: bool = False) -> str:
    """The onclick of an action that runs on the page's lines (Finalize, Issue, Write off stock,
    Duplicate, Convert, a draft agreement's Activate), or the onsubmit of a form that does (Send,
    form=True, which posts the form's fields): the page's pending line edits are saved first, and
    the action is posted only once they are. With a confirmation the question is asked before
    anything is saved, and Cancel sends nothing."""
    if form:
        return call("_celerpPostOnLines", EVENT, url, confirm or None, THIS)
    return call("_celerpPostOnLines", EVENT, url, confirm or None)


def subscription_meta_cells(doc: dict) -> tuple:
    """An agreement's frequency and next bill date in the document header. Its schedule changes
    only through its own controls, which check it against the periods already billed, so here
    it is shown, not edited; a schedule save draws these again by their ids."""
    return (
        Div(Div(t("th.frequency"), cls="meta-label"),
            Div(display_enum(doc["frequency"], "subscription_frequency") if doc.get("frequency") else "--"),
            id="sub-frequency", cls="meta-cell"),
        Div(Div(t("doc.next_issue_date"), cls="meta-label"), Div(doc.get("next_bill_date") or "--"),
            id="sub-next-bill", cls="meta-cell"),
    )


def _ft_text(el) -> str:
    """The plain text an element shows (its string children, depth first)."""
    if isinstance(el, str):
        return el
    return "".join(_ft_text(c) for c in getattr(el, "children", ()) or ())


def _header_actions(items: list, primary_fallback=None) -> list:
    """The document header's actions, in order: ONE primary button, Send, More (every other
    action, then a divider and the destructive ones in red), so nothing the page offered is
    dropped and each keeps its own attributes. Dialogs and scripts stay outside the menu.
    ``primary_fallback`` is the primary button when no action is already primary."""
    primary = send = None
    more, danger, outside, groups = [], [], [], []
    send_labels = {t("btn.send"), t("account.doc_send_offer_button")}
    for el in items:
        if not el:
            continue
        tag = getattr(el, "tag", "")
        cls = (getattr(el, "attrs", {}) or {}).get("class", "") or ""
        if tag in ("script", "dialog") or not tag:
            outside.append(el)
        elif tag in ("span", "div") and "btn" not in cls:
            # A group of actions the caller keeps together (a module slot, or a page's own group
            # it swaps in place by id) stays in the header beside the primary, never in More.
            groups.append(el)
        elif primary is None and "btn--primary" in cls.split():
            primary = el
        elif send is None and tag == "button" and _ft_text(el).strip() in send_labels:
            send = el
        elif tag == "details" and "void-section" in cls and "btn--danger" in str(el.children[0].attrs.get("class", "")):
            danger.append(el)
        else:
            more.append(el)
    primary = primary or primary_fallback
    menu = ""
    if more or danger:
        menu = Details(
            Summary(t("btn.more"), icon("chevron-down"), cls="btn btn--secondary", aria_haspopup="menu"),
            Div(*more, Hr(cls="doc-more-divider") if more and danger else "", *danger, cls="doc-more-menu"),
            cls="doc-more",
        )
    return [x for x in (primary, *groups, send, menu) if x] + outside


def _doc_summary_strip(doc: dict, currency: str, cell, outstanding, original: dict | None = None,
                       price_list_name: str | None = None, locations: list | None = None, *,
                       number=None, item_locations=(), line_count: int | None = None) -> FT | str:
    """The bordered strip of a document's key facts, the key amount last and bold. ``cell``
    renders a field as the page does (click to edit where the page allows it), and an empty
    fact reads Not set. A stock list's strip carries its document number (``number``, the page's
    own cell, else the bare number), where its goods are (from ``item_locations``, the location
    ids of its items) and its item count (``line_count`` lines in all, the page's included)."""
    doc_type = doc.get("doc_type") or ""
    not_set = t("doc.not_set")

    def fact(label: str, value, key: bool = False, mirror: str | None = None, **value_attrs) -> FT:
        """``mirror`` names the figure the fact repeats: a totals panel figure (doc-total,
        doc-outstanding), or line-count for the lines the page shows plus ``data_off_page``. The page
        redraws it with the panel and the lines (_celerpMirrorStrip). A money figure (a mirrored
        total, the currency) is also redrawn alone with the page's other money figures after a
        write that changes them; the click-to-edit facts beside it are never replaced."""
        if mirror in ("doc-total", "doc-outstanding"):
            value_attrs = {**value_attrs, "id": f"strip-{mirror}", **DOC_MONEY_ATTRS}
        shown = value if (value not in (None, "") and not (isinstance(value, str) and not value.strip())) else Span(not_set, cls="text-muted")
        # Some labels are shared with forms, where they end with a colon; in the strip none does.
        return Div(Div(label.rstrip().rstrip(":：").rstrip(), cls="meta-label"),
                   Div(shown, cls="meta-value", **({"data_mirror": mirror} if mirror else {}), **value_attrs),
                   cls="doc-summary-fact" + (" doc-summary-fact--key" if key else ""))

    def money(v):
        return fmt_money(v or 0, currency) if v not in (None, "") else None

    def edit(field: str, value) -> FT:
        """The page's own cell for a field (click to edit where allowed), reading Not set when empty."""
        out = cell(field, value)
        if value in (None, "") and hasattr(out, "children"):
            out.children = (Span(not_set, cls="text-muted"),)
        return out

    ref = edit("reference", doc.get("reference"))
    # A vendor's document carries the vendor's reference, never "Customer reference".
    ref_label = t("label.reference") if doc_type in ("bill", "consignment_in") else t("doc.reference")
    issue = edit("issue_date", doc.get("issue_date") or doc.get("date"))
    due = edit("due_date", doc.get("due_date"))
    total = money(doc_value(doc, "total"))
    if doc_type == "quotation" or (doc_type == "list" and doc.get("list_type") == "quotation"):
        facts = [fact(ref_label, ref), fact(t("doc.issue_date"), issue),
                 fact(t("doc.valid_until"), edit("valid_until", doc.get("valid_until"))),
                 fact(t("doc.currency"), currency, id="strip-currency", **DOC_MONEY_ATTRS), fact(t("doc.price_list"), price_list_name),
                 fact(t("th.total"), total, key=True, mirror="doc-total")]
    elif doc_type in ("invoice", "bill"):
        facts = [fact(ref_label, ref), fact(t("doc.issue_date"), issue), fact(t("doc.due_date"), due),
                 fact(t("doc.payment_terms"), doc.get("payment_terms")), fact(t("th.total"), total, mirror="doc-total"),
                 fact(t("doc.balance_due"), money(outstanding), key=True, mirror="doc-outstanding")]
    elif doc_type in ("memo", "consignment_in"):
        facts = [fact(ref_label, ref), fact(t("doc.issue_date"), issue), fact(t("doc.return_by"), due),
                 fact(t("th.items"), str(len(doc.get("line_items") or []))), fact(t("th.value"), total, key=True, mirror="doc-total")]
    elif doc_type in _NOTE_TARGETS:
        orig = (A(original.get("ref_id") or original.get("doc_number") or doc.get("original_doc_id"),
                  href=safe_url(doc_href(doc["original_doc_id"])), cls="table-link") if original else None)
        facts = [fact(t("doc.original_label", doc_type=doc_type_label((original or {}).get("doc_type", ""))) if original
                      else t("doc.original_document"), orig), fact(t("doc.issue_date"), issue),
                 # Why the credit was given; documents carry no reason field yet, so it reads Not set.
                 fact(t("label.reason"), doc.get("reason")),
                 fact(t("th.total"), total, mirror="doc-total"), fact(t("doc.unapplied"), money(outstanding), key=True, mirror="doc-outstanding")]
    elif doc_type == "purchase_order":
        facts = [fact(t("label.reference"), ref), fact(t("doc.order_date"), issue),
                 fact(t("doc.expected_date"), due), fact(t("doc.currency"), currency, id="strip-currency", **DOC_MONEY_ATTRS),
                 fact(t("th.total"), total, key=True, mirror="doc-total")]
    elif doc_type == "list" and doc.get("list_type") in STOCK_LIST_TYPES:
        # A transfer, count or write-off (INV-034): no money and no party, but where the goods are,
        # its own reference (never the customer's; it has no reason field) and how many lines; the
        # status is the chip beside the title, never repeated here.
        names = {loc.get("id"): loc.get("name") for loc in (locations or []) if loc.get("id")}
        here, to = stock_list_places(doc, item_locations)
        at = ", ".join(sorted(names[loc] for loc in here if loc in names))
        places = ([fact(t("field.from"), at), fact(t("field.to"), names.get(to))]
                  if doc.get("list_type") == "transfer" else [fact(t("th.location"), at)])
        shown = len(doc.get("line_items") or [])
        lines = line_count if line_count is not None else shown
        facts = [fact(t("doc.doc"), number if number is not None else doc.get("ref_id")), fact(t("doc.issue_date"), issue),
                 *places, fact(t("label.reference"), ref),
                 fact(t("th.items"), str(lines), key=True, mirror="line-count", data_off_page=str(lines - shown))]
    else:
        return ""
    return Div(*facts, cls="doc-summary-strip", **even_rows(len(facts)))


async def _void_event(token: str, doc_id: str) -> dict | None:
    """Who voided a document and when, from its doc.voided event (the document keeps neither).
    None when the history cannot be read: the page then says only that the document is void."""
    try:
        page, _ = await api.entity_history(token, doc_id, {"event_type": ["doc.voided"]}, limit=1, cursor={})
    except APIError as e:
        if e.status == 401:
            raise
        return None
    items = page.get("items") or []
    return items[0] if items else None


def _void_callout(event: dict | None, tz: str) -> FT:
    """The void notice above a void document: "Voided {date} by {user}" when its event is known,
    then the reason the event carries, when one was given."""
    if not event:
        return Div(t("doc.voided"), cls="flash flash--muted doc-void-callout")
    reason = str((event.get("data") or {}).get("reason") or "").strip()
    return Div(t("doc.voided_on_by", date=format_timestamp(str(event.get("ts") or "")), user=actor_label(event)),
               *((" ", Span(f"{t('label.reason')}: ", reason, cls="doc-void-reason")) if reason else ()),
               cls="flash flash--muted doc-void-callout")


def _doc_detail(doc: dict, locations: list | None = None, ledger: list | None = None, price_lists: list | None = None, tc_templates: list | None = None, tz: str = "UTC", company_taxes: list | None = None, line_tax_component: str | None = None, bank_accounts: list | None = None, company_locations: list | None = None, role: str = "owner", settings: dict | None = None, item_categories: dict | None = None, notes: list | None = None, company_currency: str = "USD", suppress_doc_actions: bool = False, extra_left_actions: list | None = None, extra_right_actions: list | None = None, suppress_pdf: bool = False, free_send_offer: bool = False, email_used: int = 0, email_quota: int = 0, email_resets_on: str | None = None, share_enabled: bool = False, share_active: bool = False, payments_on: bool = False, item_status_map: dict | None = None, item_status_doc_map: dict | None = None, item_meta_map: dict | None = None, chart_accounts: list | None = None, contact_shipping_addresses: list | None = None, line_suggestions: dict | None = None, line_identifier_mode: str = "sku", relay_error: bool = False, line_offset: int = 0, line_total: int | None = None, line_limit: int = 100, column_prefs: dict | None = None,
                connected_connectors: set[str] | None = None, note_targets: list | None = None, original: dict | None = None,
                draw_targets: list | None = None, funds: list | None = None, fund_open: dict | None = None,
                void_event: dict | None = None, item_locations=()) -> FT:
    from celerp_docs.doc_projections import UNISSUED_STATUSES
    def _pick(*keys: str):
        for k in keys:
            if k in doc and doc.get(k) is not None:
                return doc.get(k)
        return None

    line_items = doc.get("line_items", [])
    entity_id = doc.get("entity_id") or doc.get("id") or ""
    status = doc.get("status", "draft")
    doc_type = doc.get("doc_type", "")
    is_draft = status == "draft"
    _holds = doc.get("line_holds")

    # Remaining balance (net of applied payments/credits) - what a Pay button
    # would charge; all payment hints/labels use this, never the face total.
    _pay_due = outstanding_balance(doc) or Decimal(0)
    list_type = (doc.get("list_type") or "") if doc_type == "list" else ""
    # A transfer, stock count or write-off is made out to no customer (INV-026): no party card, no
    # customer reference, no commission and nothing said about what the customer does not see.
    is_stock_list = list_type in STOCK_LIST_TYPES
    pol = _list_column_policy(doc_type, list_type, status)
    # Write-off entry columns (qty_out / account / comment). Built once for every render path (draft
    # editable, finalized static) so the finalized _li_row - shared with non-list docs - always sees a
    # bound helper. The account picker options are the expense and equity chart codes.
    _wo_acct_options, _wo_acct_labels = _writeoff_account_choices(chart_accounts)

    def _writeoff_cells(li: dict) -> list:
        """Write off qty / Account / Comment cells for a write-off line, appended after In stock.
        A draft (pol['writeoff_editable']) renders click-to-edit cells saving to the writeoff-line
        routes; finalized/closed renders static text. Each cell is guarded by its pol['show_*'] flag
        so non-write-off lists (every show_* False) render byte-identical."""
        out: list = []
        lid = li.get("line_id") or ""
        editable = pol["writeoff_editable"]
        _fields = (("qty_out", pol["show_qtyout"]), ("account", pol["show_account"]),
                   ("comment", pol["show_comment"]))
        for _f, _show in _fields:
            if not _show:
                continue
            if editable:
                out.append(_writeoff_display_cell(entity_id, lid, _f, li.get(_f),
                                                  _wo_acct_options, _wo_acct_labels))
            else:
                out.append(_writeoff_static_cell(_f, li.get(_f), _wo_acct_labels))
        return out

    _s = settings or {}
    _unit_map = build_unit_map(_s.get("units") or DEFAULT_UNITS)
    _can_edit = role_has_permission(_s, role, "edit_documents")
    _can_finalize = role_has_permission(_s, role, "finalize_documents")
    _can_delete = role_has_permission(_s, role, "delete_documents")
    _can_pay = role_has_permission(_s, role, "record_payments")
    # The interactive line section renders while BUILDING (draft, any type) or COUNTING (a finalized
    # audit: scan-to-count + editable Counted cells). Counting never implies building: line structure
    # (and the page-save path that persists it) is draft-only, while a finalized audit only gates the
    # Counted cells open (pol["counted_editable"]). Without the edit permission there are no line
    # controls (the API enforces it; the UI must not offer controls that would 403).
    can_edit_lines = is_draft and _can_edit
    # The fund controls of a record from outside; funds are given only with funds in use.
    _fv = FundView.of(doc, funds, _s, role) if funds is not None else None

    def _on_lines(url: str, confirm: str | None = None, form: bool = False) -> dict:
        """The posting attributes of an action (a button, or a form with form=True) whose server
        side reads the stored lines: while the lines are editable it saves them first
        (persist_then_post), otherwise it posts directly."""
        if can_edit_lines:
            return {"onsubmit" if form else "onclick": as_js(persist_then_post(url, confirm, form))}
        return {"hx_post": url, "hx_swap": "none", **({"hx_confirm": confirm} if confirm else {})}

    can_count_audit = pol["audit"] and status == _LF and _can_edit
    is_editable = can_edit_lines or can_count_audit

    def _deleted_mark(eid: str):
        """"[Deleted]" beside the SKU of a line whose item was deleted; the line itself is unchanged."""
        if (item_status_map or {}).get(eid) == "deleted":
            return Span(t("item.deleted_mark"), cls="li-deleted-mark")
        return None

    def _static_ident_cell_content(li: dict):
        """Identifier for a read-only line cell per the company mode: the primary
        text, with the secondary (SKU under barcode) as a muted second line."""
        primary, secondary = line_identifier(li, line_identifier_mode)
        if not secondary:
            return primary or "--"
        return Div(Div(primary, cls="li-ident-1st"), Div(secondary, cls="li-ident-2nd", title=secondary))

    _is_vendor_doc = doc_type in ("bill", "purchase_order", "consignment_in")
    ref = _pick("ref_id", "doc_number", "ref", "external_id") or entity_id
    _memo_self = (entity_id, ref) if doc_type == "memo" else None

    # A void document's page is read-only: it is changed by Unvoid first, the way back the API names
    # for a void document (_assert_doc_editable). The API itself still accepts the corrective fields
    # of a finalized document (_FINALIZED_EDITABLE_FIELDS) on a void one; the page offers none of them.
    is_void = status == "void"

    def _cell(field: str, value) -> FT:
        """Editable display cell, routing to the correct /docs/ or /lists/ URL; plain on a void document."""
        return _doc_display_cell(entity_id, field, value, doc_type, read_only=is_void)

    contact_value = _resolve_contact_display(doc, "contact_id")
    issue_date_value = _pick("issue_date", "created_at")
    due_date_value = _pick("due_date", "payment_due_date")
    total_value = doc_value(doc, "total")
    tax_value = doc_tax(doc)
    outstanding_value = doc_value(doc, "amount_outstanding")
    subtotal_value = _pick("subtotal")
    discount_value = _pick("discount_amount") or 0
    currency = doc.get("currency") or "USD"
    is_list = doc.get("entity_type") == "list" or (doc_type == "list" and doc.get("entity_type") != "doc")
    # Lists use /lists/ endpoints; docs use /docs/
    _base = f"/lists/{entity_id}" if is_list else f"/docs/{entity_id}"

    # --- List type selector (shown above action buttons for lists) ---
    list_type_selector = ""
    if is_list:
        _current_lt = doc.get("list_type") or "quotation"
        # Type is switchable while a draft OR issued (finalized) — the change is recorded in history
        # and forward actions stay status-gated. A closed/void list is terminal: show a read-only badge.
        if is_draft or status == _LF:
            list_type_selector = Div(
                Span(t("doc.list_type"), cls="meta-label"),
                Select(
                    *[Option(list_type_label(lt), value=lt, selected=(lt == _current_lt)) for lt in _LIST_TYPES],
                    name="value",
                    onchange=(
                        call('_celerpPatchListField', THIS, f"/lists/{entity_id}/field/list_type", is_draft)
                    ),
                    cls="filter-select",
                ),
                cls="list-type-bar",
                style="display:flex;align-items:center;gap:0.5rem;margin-bottom:0.75rem;",
            )
        else:
            list_type_selector = Div(
                Span(t("doc.list_type"), cls="meta-label"),
                Span(list_type_label(_current_lt), cls=f"badge badge--{_current_lt}"),
                cls="list-type-bar",
                style="display:flex;align-items:center;gap:0.5rem;margin-bottom:0.75rem;",
            )

    # --- Action buttons ---
    # action_btns_left:  primary workflow actions (left-aligned)
    # action_btns_right: destructive/void/delete (right side, before print group)
    # action_btns_print: PDF + CSV export/import – always far-right, preceded by "|" separator
    action_btns_left = []
    action_btns_right = []
    action_btns_print = []
    if doc_type == "invoice" and status in ("partial", "paid"):
        action_btns_left.append(
            Button(t("btn.create_credit_note"),
                hx_post=f"/docs/{entity_id}/action/create-credit-note",
                hx_swap="none",
                cls="btn btn--secondary btn--sm",
                title=t("documents.tip_create_credit_note"),
            )
        )
    if doc_type == "bill" and status not in ("draft", "void"):
        action_btns_left.append(
            Button(t("btn.create_supplier_credit_note"),
                hx_post=f"/docs/{entity_id}/action/create-supplier-credit-note",
                hx_swap="none",
                cls="btn btn--secondary btn--sm",
                title=t("documents.tip_create_supplier_credit_note"),
            )
        )
    if doc_type == "invoice" and status in ("sent", "final", "partial", "awaiting_payment"):
        pass  # Payment section is now a separate component rendered below
    if doc_type == "quotation" and status not in ("void", "converted"):
        action_btns_left.append(
            Button(t("btn.convert"), **_on_lines(f"/docs/{entity_id}/convert"), cls="btn btn--primary",
                   title=t("documents.tip_convert_quote"))
        )
    # Invoice all: every product still out on a live memo goes onto one draft invoice.
    if doc_type == "memo" and status in MEMO_DRAW_STATUSES:
        action_btns_left.append(
            Button(t("btn.invoice_all"), hx_post=f"/docs/{entity_id}/convert",
                   hx_swap="none", cls="btn btn--secondary",
                   title=t("documents.tip_convert_memo"))
        )
    # Terminal Close for a live memo: shown on every live status (the server
    # returns the count error if any stone is still out, per GDR 2e - the button
    # is never hidden to prevent the error). Reversible via Reopen when closed.
    if doc_type == "memo" and status not in ("draft", "void", "converted", "closed") and _can_finalize and not suppress_doc_actions:
        action_btns_left.append(
            Details(
                Summary(t("btn.close_memo"), cls="btn btn--secondary",
                        title=t("documents.tip_close_memo")),
                Form(
                    Input(type="text", name="reason", placeholder=t("documents.reason_optional_placeholder"), cls="form-input form-input--sm",
                          onkeydown="if(event.key==='Escape'){this.closest('details').removeAttribute('open');event.preventDefault();}"),
                    operation_key_input(),
                    Button(t("btn.confirm_close_memo"), type="submit", cls="btn btn--secondary", style="margin-top:0.5rem;"),
                    hx_post=f"{_base}/action/close", hx_swap="none", cls="inline-form",
                ),
                cls="void-section",
            )
        )
    if doc_type == "memo" and status == "closed" and _can_finalize and not suppress_doc_actions:
        action_btns_left.append(
            Details(
                Summary(t("btn.reopen"), cls="btn btn--secondary",
                        title=t("documents.tip_reopen_memo")),
                Form(
                    P(t("documents.reopen_memo_confirm"), cls="text-muted"),
                    operation_key_input(),
                    Button(t("btn.confirm_reopen"), type="submit", cls="btn btn--secondary"),
                    hx_post=f"{_base}/action/reopen", hx_swap="none", cls="inline-form",
                ),
                cls="void-section",
            )
        )
    # Invoices and consignment-out memos ship: one step to a prefilled shipping
    # document (Delivery Note / Commercial Invoice printouts). Issued documents
    # only - a draft's lines are still moving, so its paperwork would go stale.
    if doc_type in ("invoice", "memo") and status not in ("draft", "void", "closed") and not suppress_doc_actions and _can_edit:
        action_btns_left.append(
            Button(t("btn.create_shipping_doc"),
                   hx_post=f"/docs/{entity_id}/action/create-shipment",
                   hx_swap="none", cls="btn btn--secondary",
                   title=t("documents.tip_create_shipping_doc"))
        )
    # Issued consignment_in can be converted to vendor bills (vendor keeps goods)
    if doc_type == "consignment_in" and status in ("final", "sent", "received", "partially_received"):
        action_btns_left.append(
            Button(t("btn.convert_to_vendor_bill"), hx_post=f"/docs/{entity_id}/convert",
                   hx_swap="none", cls="btn btn--secondary",
                   title=t("documents.tip_convert_consignment"))
        )
    # List lifecycle buttons — uniform invoice-style across every type (a list behaves like a list
    # whatever its type): Draft -> [Issue] -> finalized, then the type's primary action in the same
    # slot. Revert-to-draft is rendered by the shared doc block below (consistent placement); the
    # quotation's relay-gated Send / Mark-as-sent come from the shared _can_send block.
    if is_list:
        if status == _LD and pol["writeoff"]:
            # A draft write-off finalizes and removes stock in one step (validation runs server-side),
            # so its draft primary is the Write off stock terminal, not the generic Issue. GDR 2b.
            _wo_term = _list_behavior("writeoff").terminal[0]
            action_btns_left.append(Button(_wo_term.label,
                                           **_on_lines(f"/lists/{entity_id}/action/{_wo_term.key}", _wo_term.confirm),
                                           cls="btn btn--primary", title=t("documents.tip_writeoff")))
        elif status == _LD:
            # The single "what's next" cue for every type (mirrors the invoice's finalize). GDR 2b.
            _list_word = _list_behavior(list_type).label.lower() if list_type else t("documents.word_list")
            action_btns_left.append(Button(t("documents.issue"), **_on_lines(f"/lists/{entity_id}/action/finalize"),
                                           cls="btn btn--primary",
                                           title=t("documents.tip_finalize_list", word=_list_word)))
        elif status == _LF:
            if pol["audit"]:
                # "Adjust stock" lives directly above the Counted column (see the line section),
                # not in this top toolbar — keeps count-then-adjust together.
                pass
            elif list_type == "transfer":
                # Move every item on the transfer to a chosen location (repeatable — stays finalized).
                _move_opts = [Option(t("documents.move_all_to"), value="", disabled=True, selected=True)] + [
                    Option(_l.get("name", ""), value=_l.get("id", "")) for _l in (locations or [])]
                action_btns_left.append(Form(
                    Select(*_move_opts, name="to_location_id", cls="form-input form-input--sm",
                           required=True, onchange="if(this.value)this.closest('form').requestSubmit()"),
                    Button(t("documents.move"), type="submit", cls="btn btn--primary btn--sm"),
                    hx_post=f"/lists/{entity_id}/action/move", hx_swap="none", cls="inline-form-row",
                ))
            elif list_type == "quotation":
                # Convert is the quote's terminal (closes); Send / Mark-as-sent come from _can_send.
                action_btns_left.append(Button(t("btn.convert"), hx_post=f"/lists/{entity_id}/action/convert-invoice",
                                               hx_swap="none", cls="btn btn--primary",
                                               title=t("documents.tip_convert_quote_close")))
                action_btns_left.append(Button(t("btn.convert_to_memo"), hx_post=f"/lists/{entity_id}/action/convert-memo",
                                               hx_swap="none", cls="btn btn--secondary",
                                               title=t("documents.tip_convert_quote_memo")))
            elif pol["writeoff"]:
                # Write-off terminal (registry-declared): removes each line's qty out from stock and
                # posts one journal entry. Manager permission is enforced server-side (GDR 2e).
                _wo_term = _list_behavior("writeoff").terminal[0]
                action_btns_left.append(Button(_wo_term.label, hx_post=f"/lists/{entity_id}/action/{_wo_term.key}",
                                               hx_swap="none", cls="btn btn--primary",
                                               hx_confirm=_wo_term.confirm,
                                               title=t("documents.tip_writeoff")))
        elif status == _LC and pol["writeoff"] and doc.get("result") == "written_off":
            # Closed write-off: the terminal is reversible (GDR 2a) - void the JE, restore the stock.
            action_btns_left.append(Button(t("documents.undo_writeoff"), hx_post=f"/lists/{entity_id}/action/undo-write-off",
                                           hx_swap="none", cls="btn btn--secondary",
                                           title=t("documents.tip_undo_writeoff"),
                                           hx_confirm=t("documents.confirm_undo_writeoff")))
        elif status == _LC and pol["audit"] and doc.get("result") == "stock_adjusted":
            # Closed audit: the terminal stock adjustment is reversible (GDR 2a).
            action_btns_left.append(Button(t("documents.undo_stock_adjustment"), hx_post=f"/lists/{entity_id}/action/undo-adjust",
                                           hx_swap="none", cls="btn btn--secondary",
                                           title=t("documents.tip_undo_adjust"),
                                           hx_confirm=t("documents.confirm_undo_adjust")))
        action_btns_left.append(Button(t("btn.duplicate"), **_on_lines(f"/lists/{entity_id}/action/duplicate"),
                                       cls="btn btn--secondary",
                                       title=t("documents.tip_duplicate_list")))
    # The Issue button shows only for an un-issued document. "sent" is
    # ambiguous: a draft can be marked-sent (still un-issued) OR a finalized doc
    # can be emailed, which overwrites its status to "sent". Distinguish via the
    # durable `finalized` flag, with a fallback for invoices finalized before
    # that flag existed (a real, non-proforma number). A "draft" is never
    # issued - including a reverted invoice that keeps its INV number.
    _inv_ref = str(doc.get("ref_id") or doc.get("doc_number") or "") if doc_type == "invoice" else ""
    _sent_but_unissued = (
        status == "sent"
        and not doc.get("finalized")
        and not (_inv_ref and not _inv_ref.upper().startswith("PF"))
    )
    _received_po = (doc_type == "purchase_order" and not doc.get("finalized")
                    and status in _GOODS_STATUSES)
    if not is_list and (status == "draft" or _sent_but_unissued or _received_po):
        _finalize_labels = {
            "invoice": t("documents.finalize_label_invoice"),
            "purchase_order": t("documents.finalize_label_purchase_order"),
            "memo": t("documents.finalize_label_memo"),
            "consignment_in": t("documents.finalize_label_consignment_in"),
            "credit_note": t("documents.finalize_label_credit_note"),
            "debit_note": t("documents.finalize_label_debit_note"),
            "receipt": t("documents.finalize_label_receipt"),
        }
        # Plain-language tooltip for the primary lifecycle action: "Issue"/"Finalize"
        # is jargon until you know it locks the document and makes it official.
        _finalize_tips = {
            "invoice": t("documents.finalize_tip_invoice"),
            "purchase_order": t("documents.finalize_tip_purchase_order"),
            "memo": t("documents.finalize_tip_memo"),
            "consignment_in": t("documents.finalize_tip_consignment_in"),
            "credit_note": t("documents.finalize_tip_credit_note"),
            "debit_note": t("documents.finalize_tip_debit_note"),
            "receipt": t("documents.finalize_tip_receipt"),
        }
        finalize_label = _finalize_labels.get(doc_type, t("btn.finalize"))
        finalize_tip = _finalize_tips.get(doc_type, t("documents.finalize_tip_default"))
        if _can_finalize and not suppress_doc_actions and doc.get("issued_in"):
            # Issued already, in an accounting system or before it was imported: never issued
            # anew, so the two actions say where it stands with the tax authority.
            # One group, so the header keeps both beside the primary's place, never in More.
            action_btns_left.append(Div(
                Form(Input(type="text", name="authority_reference", maxlength="200",
                           placeholder=t("documents.authority_reference"), cls="form-input form-input--width-lg"),
                     Button(t("documents.record_reported"), type="submit", cls="btn btn--primary"),
                     **_on_lines(f"/docs/{entity_id}/action/finalize?provenance=reported", form=True),
                     cls="inline-form-row"),
                Button(t("documents.report_issued"),
                       **_on_lines(f"/docs/{entity_id}/action/finalize?provenance=report"), cls="btn"),
                cls="inline-form-row"))
        elif _can_finalize and not suppress_doc_actions:
            action_btns_left.append(
                Button(finalize_label,
                       **_on_lines(f"/docs/{entity_id}/action/finalize"),
                       title=finalize_tip, cls="btn btn--primary")
            )
    if status not in ("void", "draft", "closed") and _can_finalize and not suppress_doc_actions:
        action_btns_right.append(
            Details(
                Summary(t("btn.void"), cls="btn btn--danger",
                        title=t("documents.tip_void")),
                Form(
                    Input(type="text", name="reason", placeholder=t("documents.void_reason_placeholder"), cls="form-input form-input--sm",
                          onkeydown="if(event.key==='Escape'){this.closest('details').removeAttribute('open');event.preventDefault();}"),
                    operation_key_input() if not is_list else "",
                    Button(t("btn.confirm_void"), type="submit", cls="btn btn--danger", style="margin-top:0.5rem;"),
                    hx_post=f"{_base}/action/void", hx_swap="none", cls="inline-form",
                ),
                cls="void-section",
            )
        )
    # "Revert to Draft" button: offered from the reasons the API's revert rule gives
    # (revert_refused), unless one is a status, a payment or a credit note (REVERT_HIDDEN_BY).
    # A list goes back from finalized, through the lists API.
    from celerp_docs.doc_constants import REVERT_HIDDEN_BY
    _revert_refused = doc.get("revert_refused")
    _revert_offered = (status == "finalized" if is_list
                       else _revert_refused is not None and not REVERT_HIDDEN_BY & set(_revert_refused))
    if (_revert_offered
            and _can_finalize and not suppress_doc_actions):
        action_btns_right.insert(0,
            Details(
                Summary(t("doc.revert_to_draft"), cls="btn btn--secondary",
                        title=t("documents.tip_revert")),
                Form(
                    Input(type="text", name="reason", placeholder=t("documents.reason_optional_placeholder"), cls="form-input form-input--sm",
                          onkeydown="if(event.key==='Escape'){this.closest('details').removeAttribute('open');event.preventDefault();}"),
                    operation_key_input() if not is_list else "",
                    Button(t("btn.confirm_revert"), type="submit", cls="btn btn--secondary", style="margin-top:0.5rem;"),
                    hx_post=f"{_base}/action/revert_to_draft", hx_swap="none", cls="inline-form",
                ),
                cls="void-section",
            )
        )
    # "Unvoid" button - only from void with pre_void_status set
    if status == "void" and doc.get("pre_void_status") and _can_finalize and not suppress_doc_actions:
        action_btns_right.append(
            Details(
                Summary(t("doc.unvoid"), cls="btn btn--secondary"),
                Form(
                    P(t("documents.restore_to_status", status=doc['pre_void_status']), cls="text-muted"),
                    operation_key_input() if not is_list else "",
                    Button(t("btn.confirm_unvoid"), type="submit", cls="btn btn--secondary"),
                    hx_post=f"{_base}/action/unvoid", hx_swap="none", cls="inline-form",
                ),
                cls="void-section",
            )
        )
    if status == "draft" and _can_delete:
        action_btns_right.append(
            Details(
                Summary(t("btn.delete"), cls="btn btn--danger"),
                Form(
                    Input(type="hidden", name="doc_type", value=doc_type),
                    P(t("doc.permanently_delete_this_draft_this_cannot_be_undon"), cls="text-muted"),
                    Button(t("btn.confirm_delete"), type="submit", cls="btn btn--danger"),
                    hx_post=f"{_base}/action/delete", hx_swap="none", cls="inline-form",
                ),
                cls="void-section",
            )
        )
    # Refund is now handled via credit notes + void in the payment section
    # Send (relay modal) + Mark as Sent - hidden for internal/receiving doc types (bill, consignment_in)
    from celerp_docs.doc_constants import NO_SEND_DOC_TYPES, NO_SEND_STATUSES, is_shareable
    # Quotations get the same Send / Mark-as-sent as documents (relay-gated). For a list, "sent" is a
    # milestone (sent_at) on the finalized state, so the gates below are list-aware.
    _list_sendable = is_list and list_type == "quotation"
    _list_sent = bool(list_fact(doc, "sent_at"))
    _can_send = (
        not suppress_doc_actions
        and _can_edit
        and ((not is_list and doc_type not in NO_SEND_DOC_TYPES) or _list_sendable)
    )
    # Share is independent of Send's status gates (a paid invoice is a receipt): it is
    # offered on exactly the types the other side can import. Gated on a relay-bound
    # instance (gateway_token_set) that can mint a link: a paid instance serves it from
    # its own public URL, a free instance mints one through the relay. Only a self-hosted
    # instance with no relay stays hidden, since it can never mint.
    _can_share = (
        share_enabled and not suppress_doc_actions
        and is_shareable("list" if is_list else "doc", {"doc_type": doc_type, "list_type": list_type})
    )
    if _can_send:
        # Send via relay - modal popup, shown whenever this instance is relay-bound
        # (gateway_token_set) and the status allows it. Gate on relay-bound, NOT on a
        # live tunnel (relay_connected): a signed-in free account keeps its tunnel
        # lazily down until a share is created, yet can send - the send flow brings
        # the tunnel up on demand. Gating on the live tunnel wrongly dropped such an
        # account into the "connect your account" offer below despite being signed in.
        # A credential the relay has refused is different: share_enabled arrives
        # False (routes strip it via _relay_rejected) and relay_error adds the
        # notice below, so the page offers the signed-out email path instead of a
        # modal whose submit cannot succeed.
        _send_ok = (status == _LF and not _list_sent) if is_list else (status not in NO_SEND_STATUSES)
        if share_enabled and _send_ok:
            contact_email = doc.get("contact_email") or ""
            doc_number = doc.get("ref_id") or doc.get("doc_number") or ""
            company_name = doc.get("company_name") or t("documents.your_company")
            # Worded as the email goes out: in the document language, not the reader's.
            _lang = doc.get("document_language")
            _type_label_send = doc_type_label(doc_type, lang=_lang)
            default_subject = t("documents.email_subject", lang=_lang, type=_type_label_send, number=doc_number, company=company_name) if doc_number else ""
            default_body = t("documents.email_body", lang=_lang, type=_type_label_send, number=doc_number) if doc_number else ""
            modal_id = f"send-modal-{entity_id.replace(':', '-')}"
            action_btns_left.append(
                Button(t("btn.send"), type="button",
                       onclick=call("celerpShowModal", modal_id),
                       title=t("documents.tip_send"),
                       cls="btn btn--secondary"),
            )
            # Dialog rendered at the bottom of the page via extra content - inject as sibling
            # We append it to the page by including it in the actions area; dialog CSS positions it correctly
            action_btns_left.append(
                Dialog(
                    Div(
                        H3(t("btn.send"), cls="modal-dialog__title"),
                        Button(icon("x"), type="button",
                               onclick="this.closest('dialog').close()",
                               cls="modal-dialog__close", aria_label=t("btn.close")),
                        cls="modal-dialog__header",
                    ),
                    Form(
                        operation_key_input() if not is_list else "",
                        Div(
                            Label(t("label.to_email"), cls="form-label"),
                            Input(type="text", name="sent_to", value=contact_email,
                                  placeholder="recipient@example.com", cls="form-input"),
                            P(t("doc.send_multiple_hint"), cls="form-hint"),
                            cls="form-group",
                        ),
                        Div(
                            Label(t("documents.cc"), cls="form-label"),
                            Input(type="text", name="cc", placeholder="cc@example.com", cls="form-input"),
                            cls="form-group",
                        ),
                        Div(
                            Label(t("documents.bcc"), cls="form-label"),
                            Input(type="text", name="bcc", placeholder="bcc@example.com", cls="form-input"),
                            cls="form-group",
                        ),
                        Div(
                            Label(t("label.subject"), cls="form-label"),
                            Input(type="text", name="subject", value=default_subject, cls="form-input"),
                            cls="form-group",
                        ),
                        Div(
                            Label(t("label.message"), cls="form-label"),
                            Textarea(default_body, name="message", rows="3", cls="form-input"),
                            P(t("doc.send_appends_hint") if share_enabled else t("doc.send_appends_hint_offline"),
                              cls="form-hint"),
                            *([P(t("doc.share_online_note"), cls="form-hint")] if share_enabled else []),
                            # Online payment, payable docs only: a quiet state line. On, it
                            # confirms the Pay button and the exact amount due (net of
                            # payments/credits); off, it is the discovery path to setup.
                            (P(t("pay.send_includes_button",
                                 amount=fmt_money(_pay_due, doc.get("currency") or company_currency)),
                               cls="form-hint")
                             if payments_on and _pay_due > 0 else
                             P(t("pay.send_hint_off"), " ",
                               A(t("pay.send_hint_link"), href="/settings/payments", cls="auth-link"),
                               cls="form-hint")
                             if share_enabled and not payments_on else None)
                            if doc_type in ("invoice", "proforma") else None,
                            cls="form-group",
                        ),
                        Div(
                            # Quota state, quiet and left of the buttons: how much
                            # of this period's email quota is used and when it
                            # resets. Omitted when the relay doesn't report it.
                            Span(t("doc.send_quota_line", used=email_used,
                                   quota=email_quota, date=email_resets_on),
                                 cls="modal-dialog__quota")
                            if email_quota > 0 and email_resets_on else None,
                            Button(t("btn.cancel"), type="button",
                                   onclick="this.closest('dialog').close()",
                                   cls="btn btn--ghost"),
                            Button(t("btn.send_document"), type="submit", cls="btn btn--primary"),
                            cls="modal-dialog__actions",
                        ),
                        **_on_lines(f"{_base}/action/send", form=True),
                        hx_on__after_request="if(event.detail.successful)this.closest('dialog').close()",
                    ),
                    id=modal_id,
                    cls="modal-dialog",
                )
            )
            # One-shot continuation from the send-offer signup: the poll page
            # reloads with a sessionStorage marker; consume it and open the
            # dialog the user originally asked for, prefilled as usual.
            action_btns_left.append(Script(call("celerpShowModalOnce", "celerp_open_send", modal_id)))
        elif _send_ok and free_send_offer:
            # No relay bound: offer sending through a free Celerp account
            # instead of hiding the send path. The click opens the shared
            # account-gate modal; after verification the poll reloads this
            # page with the relay connected and the dialog auto-opens.
            action_btns_left.append(
                Button(t("account.doc_send_offer_button"), type="button",
                       hx_get="/account/panel?intent=signup"
                              "&panel=account-gate-panel&next=doc-send&modal=1",
                       hx_target="#account-gate-host", hx_swap="outerHTML",
                       cls="btn btn--secondary"),
            )
        # A refused credential silently swapping the Send path would read as a
        # bug; this persistent lower-right toast says what happened and where to
        # fix it (GDR 2d), and stays open until the user dismisses it rather than
        # sitting inline beside the Send action.
        if _send_ok and relay_error:
            _notice_text = t("doc.send_relay_error_notice")
            _link_text = t("doc.send_relay_error_link")
            action_btns_left.append(Script(call(
                "celerpToastWhenReady", _notice_text, "error", True, {"href": "/settings/cloud", "label": _link_text})))
        # Mark as Sent (manual, no relay needed): a draft document, or a finalized-not-yet-sent quote.
        _mark_ok = (status == _LF and not _list_sent) if is_list else (status == "draft")
        if _mark_ok:
            action_btns_left.append(
                Button(t("btn.mark_as_sent"), hx_post=f"{_base}/action/mark_sent",
                       hx_vals=operation_key_vals() if not is_list else None,
                       hx_swap="none", cls="btn btn--secondary",
                       title=t("documents.tip_mark_sent"))
            )
        # Unmark Sent: a "sent" document, or a finalized quote whose sent milestone is set.
        _unmark_ok = (status == _LF and _list_sent) if is_list else (status == "sent")
        if _unmark_ok:
            action_btns_left.append(
                Button(t("btn.unmark_sent"), hx_post=f"{_base}/action/unmark_sent",
                       hx_vals=operation_key_vals() if not is_list else None,
                       hx_swap="none", cls="btn btn--secondary",
                       title=t("documents.tip_unmark_sent"))
            )
    # Share: a public read-only link (customer-facing docs + lists; never supplier docs).
    if _can_share:
        _share_modal_id = f"share-modal-{entity_id.replace(':', '-')}"
        _share_body_id = f"share-body-{entity_id.replace(':', '-')}"
        _fail_text = t("doc.share_failed")
        # Status dot on the button itself: green when the link is live, red when
        # not, so the state is visible without opening the modal.
        _dot_cls = "share-btn-dot share-btn-dot--live" if share_active else "share-btn-dot"
        _dot_tip = t("doc.share_live_tip") if share_active else t("doc.share_off_tip")
        action_btns_left.append(
            Button(Span(cls=_dot_cls, title=_dot_tip), t("btn.share"), type="button",
                   hx_get=f"/docs/{entity_id}/share",
                   hx_target=f"#{_share_body_id}", hx_swap="innerHTML",
                   # A refusal (no permission to share) answers with its toast and no panel,
                   # so the modal opens only when the panel came back.
                   hx_on__after_request=call("celerpShowModalOnAnswer", EVENT, _share_modal_id, _fail_text),
                   cls="btn btn--secondary"),
        )
        action_btns_left.append(
            Dialog(
                Div(
                    H3(t("btn.share"), cls="modal-dialog__title"),
                    Button(icon("x"), type="button",
                           onclick="this.closest('dialog').close()",
                           cls="modal-dialog__close", aria_label=t("btn.close")),
                    cls="modal-dialog__header",
                ),
                Div(id=_share_body_id, cls="modal-body"),
                id=_share_modal_id, cls="modal-dialog",
            )
        )
    # PDF + CSV buttons → print group (hidden entirely when suppress_pdf is set)
    if not suppress_pdf:
        _print_href = f"/lists/{entity_id}/print" if is_list else f"/docs/{entity_id}/print"
        if pol["customs"]:
            # One shipment, two papers: printer icon = delivery note, globe icon =
            # commercial invoice; tooltips name the paper each one produces.
            action_btns_print.append(A(raw_html(_ICON_PRINT), href=_print_href, target="_blank",
                                       cls="btn btn--ghost btn--icon", title=t("btn.print_delivery_note")))
            action_btns_print.append(A(raw_html(_ICON_GLOBE), href=safe_url(f"{_print_href}?layout=commercial_invoice"),
                                       target="_blank", cls="btn btn--ghost btn--icon",
                                       title=t("btn.print_commercial_invoice")))
        else:
            action_btns_print.append(A(raw_html(_ICON_PRINT), href=_print_href, target="_blank", cls="btn btn--ghost btn--icon", title=t("btn.print")))
        if not is_list and doc_type in EINVOICE_TYPE_CODES:
            # The e-invoice downloads go with the page's other actions, into More. A draft shows
            # them too; its download answers with the reason it is refused.
            for _fmt in _EINVOICE_SYNTAXES:
                action_btns_left.append(A(t(f"doc.download_{_fmt}"), href=f"/docs/{entity_id}/{_fmt}.xml",
                                          cls="btn btn--secondary", title=t(f"doc.download_{_fmt}_tip")))
        action_btns_print.append(detail_view_toggle())
        # CSV line items export/import icons
        action_btns_print.append(
            A(raw_html(_ICON_CSV_EXPORT), href=safe_url(f"{_base}/items/csv"),
              cls="btn btn--ghost btn--icon", title=t("doc.export_line_items_csv")),
        )
        if is_draft:
            # The import opens a small menu: the Celerp export choice, then the file picker. The
            # choice belongs to the import, so it never shows loose in the header.
            action_btns_print.append(Details(
                Summary(import_icon(), cls="btn btn--ghost btn--icon", title=t("doc.import_line_items_csv")),
                Div(Label(Input(type="checkbox", id="csv-import-celerp-export", name=CELERP_EXPORT_FIELD, value="1"),
                          " " + t("import.celerp_export_label"), title=t("import.celerp_export_hint"),
                          cls="form-hint"),
                    Button(t("doc.import_line_items_csv"), type="button", cls="btn btn--secondary btn--sm",
                           onclick="this.closest('details').open=false;document.getElementById('csv-import-input').click()"),
                    cls="doc-more-menu csv-import-menu"),
                cls="doc-more csv-import-control",
            ))
    action_btns_print.append(Span("", id="share-result"))

    # --- Slot: doc_detail_actions (module-contributed action buttons - go left) ---
    # Only contributions from modules the company has on, and only those whose
    # permission the role holds; the module's own route still checks it.
    for _contrib in visible_slot_contributions("doc_detail_actions", settings or {}, role, connected_connectors):
        _render_path = _contrib.get("render", "")
        if _render_path:
            try:
                _mod_path, _fn_name = _render_path.rsplit(":", 1)
                import importlib as _il
                _render_fn = getattr(_il.import_module(_mod_path), _fn_name)
                _el = _render_fn(doc)
                if _el is not None:
                    action_btns_left.append(_el)
            except Exception:
                pass

    # --- Inventory section action buttons (rendered above line items, not in the top bar) ---
    _receive_return_el = (_render_receive_return_section(doc)
                          or _render_undo_receipt_section(doc, role_has_permission(settings or {}, role, "fulfill_documents")))

    # --- Slot: doc_detail_badges (module-contributed status badges) ---
    _slot_badges = []
    _fulfill_badge = _render_fulfillment_badge(doc)
    if _fulfill_badge is not None:
        _slot_badges.append(_fulfill_badge)
    for _contrib in visible_slot_contributions("doc_detail_badges", settings or {}, role, connected_connectors):
        _render_path = _contrib.get("render", "")
        if _render_path:
            try:
                _mod_path, _fn_name = _render_path.rsplit(":", 1)
                import importlib as _il
                _render_fn = getattr(_il.import_module(_mod_path), _fn_name)
                _el = _render_fn(doc)
                if _el is not None:
                    _slot_badges.append(_el)
            except Exception:
                pass

    # --- Price list bar (positioned in line items section) ---
    _pl_names = [pl.get("name", "") for pl in (price_lists or []) if pl.get("name")]
    _current_pl = doc.get("price_list") or ""
    if pol["no_money"]:
        _pl_bar = ""  # No-money types carry no pricing.
    elif doc_type in SUPPLIER_DOC_TYPES:
        _pl_bar = ""  # A supplier document's lines are priced at cost, never from a price list
    elif is_draft and _pl_names:
        _pl_select = Select(
            *[Option(name, value=name, selected=(name == _current_pl)) for name in _pl_names],
            id="doc-price-list",
            cls="cell-input cell-input--select",
            onchange=f"celerpReprice(this.value)",
        )
        # Line prices are snapshots: an item price changed after the line was added does not
        # follow automatically. The refresh icon repulls current prices for the selected list
        # without the select-something-else-and-back workaround. Browser-style reload glyph,
        # so its meaning is recognizable at a glance.
        _reprice_icon = Button(
            raw_html(
                '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
                'stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
                '<path d="M21 12a9 9 0 1 1-2.64-6.36"/><polyline points="21 3 21 9 15 9"/></svg>'
            ),
            type="button",
            cls="reprice-refresh",
            title=t("doc.get_current_prices"),
            onclick="celerpReprice(document.getElementById('doc-price-list').value)",
        )
        _pl_bar = Div(
            _reprice_icon,
            Span(t("doc.price_list"), cls="meta-label"),
            _pl_select,
            cls="price-list-bar",
        )
    else:
        _pl_bar = Div(
            Span(t("doc.price_list"), cls="meta-label"),
            Span(_current_pl or EMPTY, cls="meta-value"),
            cls="price-list-bar",
        ) if _current_pl else ""

    # --- Line items section ---
    line_body_id = "line-body"
    # Compute gross (pre-discount) and net (post-discount) subtotals. Every per-line amount is
    # rounded to currency precision (the same boundary the stored line_total uses) so a unit price
    # carrying more than currency-precision decimals (e.g. 15.285) never leaves a sub-cent residue
    # that surfaces as a phantom "discount". A line's net amount is the one every document total
    # charges it (document_line_amount).
    def _li_gross(li: dict) -> Decimal:
        return round_money(to_decimal(li.get("quantity", 0)) * to_decimal(li.get("unit_price", 0)), currency)

    if is_editable:
        def _sku_input(val: str = "", entity_id: str = "", barcode: str = "") -> FT:
            eye = _item_link_eye(entity_id)
            # Barcode is stamped on every line (hidden input) regardless of the display
            # mode, so the stored data never depends on the company's identifier setting.
            # The visible line under the SKU input exists only when barcodes are shown.
            barcode_display = (
                Div(barcode, cls="li-ident-2nd", data_name="barcode_display",
                    title=barcode,
                    style="" if barcode else "display:none")
                if line_identifier_mode != "sku" else None
            )
            # The barcode sits BELOW the input row, never inside it. As a flex item
            # of .catalog-ac-wrap it had to share a 70px column with the eye and the
            # SKU box, which squeezed it to 1-2 digits + an ellipsis (#234). The
            # finalized view already stacks it as a block on its own full-width line;
            # the editable view now matches, so the "barcode is never truncated"
            # invariant (line_measures.line_identifier) holds in every renderer.
            return Div(
                Div(
                    eye,
                    Input(type="text", value=val, data_name="sku", placeholder=t("documents.sku_placeholder"),
                          cls="cell-input cell-input--sm catalog-ac-input",
                          autocomplete="off",
                          title=t("documents.tip_catalog_search"),
                          oninput="celerpAcSearch(this,'sku')",
                          onfocus="celerpAcSearch(this,'sku')",
                          onclick="celerpAcSearch(this,'sku')",
                          onblur="celerpAcBlur(this)",
                          onkeydown="celerpAcKey(event,this)"),
                    Div(cls="catalog-ac-list", style="display:none"),
                    Input(type="hidden", value=barcode, data_name="barcode"),
                    cls="catalog-ac-wrap",
                ),
                barcode_display,
                cls="li-ident-edit",
            )

        def _desc_input(val: str = "") -> FT:
            return Div(
                Input(type="text", value=val, data_name="description", placeholder=t("documents.description_placeholder"),
                      cls="cell-input cell-input--sm catalog-ac-input",
                      autocomplete="off",
                      title=t("documents.tip_catalog_search"),
                      oninput="celerpAcSearch(this,'description')",
                      onfocus="celerpAcSearch(this,'description')",
                      onclick="celerpAcSearch(this,'description')",
                      onblur="celerpAcBlur(this)",
                      onkeydown="celerpAcKey(event,this)"),
                Div(cls="catalog-ac-list", style="display:none"),
                cls="catalog-ac-wrap",
            )

        _taxes_list = taxes_for(company_taxes or [], doc_type)
        _tax_on = tax_day(doc)
        _taxes_in_force = _codes_in_force(company_taxes, doc)

        def _tax_select(li: dict | None = None) -> FT:
            """Build tax <select> + hidden custom-rate input + hidden label for a line item.

            The line's stored ``taxes`` decide what it shows (its ``tax_rate``/``tax_code``
            only when it has none). Stored taxes also ride along in a hidden input, and the
            client sends them back unchanged while the tax choice is unchanged, so a save
            never rewrites taxes the user did not touch. Taxes no configured tax matches,
            two or more on one line included, show as a single option naming them all, as
            does a line holding an entry that is not a tax (sent back as it is, so the save
            is refused naming it until the line's tax is picked again).

            Each configured tax in force on the document's day (taxes_on) is an option at its rate
            that day and carries the tax as a line holds it (line_tax), so a pick saves its
            calculation order and compounding. The "--" choice (hidden otherwise)
            shows a line whose tax the user sets (line_tax_unset, default_line_taxes).
            """
            li = li or {}
            unset = line_tax_unset(li)
            held = _held_taxes(li.get("taxes"))
            stored = tax_entries(held)
            unreadable = len(stored) != len(held)
            from celerp_docs.doc_money import line_tax_rate
            current_rate = float(line_tax_rate(li))
            if len(stored) == 1:
                current_code = stored[0].get("code", "") or ""
                current_label = stored[0].get("label", "") or ""
            else:
                current_code = "" if stored else (li.get("tax_code", "") or "")
                current_label = ""
            # A configured tax shows by name when the line carries exactly it: the same code
            # (or, with no code, the same rate on the whole amount: matching_tax) at the same rate.
            selected_val = "|0"
            is_custom = False
            stored_option = None
            match = None if len(stored) > 1 or unreadable else matching_tax(_taxes_list, current_code, current_rate, _tax_on)
            if match is None and not held and current_code:
                # A line saved with only a rate, under a name no company tax has, shows by that
                # name as the new-line rule reads it (legacy_line_taxes), never as a nameless rate.
                held = legacy_line_taxes(li, _taxes_list, doc_type, _tax_on) or []
            if match is not None:
                selected_val = _tax_option_value(match)
            elif held:
                # Taxes no configured tax matches show as they are, named, never as Custom.
                current_label = " + ".join(_held_tax_label(tx) for tx in held)
                selected_val = "|stored"
                taxed_rate = sum(float(tx.get("rate") or 0) * (1 if tx.get("base_fraction") is None
                                                                else float(tx["base_fraction"])) for tx in stored)
                stored_option = Option(current_label, value=selected_val, selected=True,
                                       data_rate=str(current_rate),
                                       data_taxed_rate=str(taxed_rate if stored else current_rate))
            elif current_rate != 0:
                selected_val = "|custom"
                is_custom = True

            options = [Option(t("doc.no_tax"), value="|0", selected=(selected_val == "|0" and not unset)),
                       Option("--", value="|unset", selected=unset, hidden=not unset,
                              title=t("documents.line_tax_unset"))]
            if stored_option is not None:
                options.append(stored_option)
            for tax in _taxes_in_force:
                val = _tax_option_value(tax)
                options.append(Option(_tax_label(tax), value=val, selected=(selected_val == val),
                                      data_tax=_json.dumps(line_tax(tax, _tax_on, doc_side(doc_type)))))
            options.append(Option(t("doc.custom"), value="|custom", selected=is_custom))

            custom_input = Input(
                type="number", value=str(current_rate) if is_custom else "0",
                step="0.01", data_name="tax_rate_custom",
                cls="cell-input cell-input--xs",
                style=("display:inline-block;" if is_custom else "display:none;"),
            )
            stored_input = (Input(type="hidden", value=_json.dumps(held), data_name="taxes_json")
                            if held else "")
            return Div(
                Select(*options, data_name="tax_select",
                       data_orig="|unset" if unset else selected_val, data_orig_rate=str(current_rate),
                       title=t("documents.line_tax_unset") if unset else None,
                       cls="cell-input cell-input--select cell-input--xs",
                       onchange="celerpTaxChange(this)",
                       onblur="celerpAutoSave()"),
                custom_input,
                Input(type="hidden", value=current_label, data_name="tax_label"),
                stored_input,
                style="display:flex;gap:2px;align-items:center;",
            )

        def _counted_cell(audit_id: str, item_id: str, li: dict) -> FT:
            """Counted-qty cell: click-to-edit via standard editable-cell idiom.

            Display shows '--' for None, '0' for 0. Saves to POST /lists/{id}/line/{item_id}.
            Esc restores display; Enter/blur saves. GDR 2.f / 2.k / 2.k.i / 2.j.
            """
            from ui.components.table import EMPTY as _EMPTY
            counted = li.get("counted_qty")
            display_val = f"{float(counted):g}" if counted is not None else _EMPTY
            edit_url = f"/lists/{audit_id}/line/{item_id}/counted/edit"
            restore_url = f"/lists/{audit_id}/line/{item_id}/counted/display"
            return Td(
                Div(
                    Span(display_val,
                         hx_get=edit_url,
                         hx_target="closest .editable-cell",
                         hx_swap="outerHTML",
                         cls="editable-cell",
                         title=t("documents.click_to_edit_count")),
                    cls="editable-cell",
                ),
                cls="cell--number col-counted",
            )

        # Drafts of outbound docs and lists show the item Status column, so the user sees
        # each line's stock state while building the document. Every list type qualifies:
        # reserve-lines accepts drafts of all list types, so the column is where the
        # reservation state reads back. Inbound drafts (bill, consignment in) have no
        # received items yet and stay without it.
        _draft_show_item_status = doc_type in _FULFILLABLE_DOC_TYPES or is_list
        # Whether this draft holds any stock: a hold stamped with one of its lines, or a
        # line's own item reserved by it.
        _draft_holds = bool(_holds) or any(
            (item_status_map or {}).get(_eid) == "reserved"
            and (item_status_doc_map or {}).get(_eid, ("",))[0] == entity_id
            for _eid in (li.get("entity_id") or li.get("item_id") or "" for li in line_items))

        def _li_editable_row(li: dict, idx: int) -> FT:
            qty = li.get("quantity", 0)
            price = li.get("unit_price", 0)
            discount_pct = float(li.get("discount_pct") or 0)
            line_tot = (document_line_amount(li, currency) or Decimal(0))
            li_entity_id = li.get("entity_id") or li.get("item_id") or ""
            _meta = (item_meta_map or {}).get(li_entity_id) or {}
            _allow_split = splitting_allowed(_meta) if "allow_splitting" in _meta else splitting_allowed(li)
            li_allow_splitting = "1" if _allow_split else ""
            account_cell = None
            if doc_type in ("purchase_order", "bill"):
                account_cell = Td(_line_account_picker(chart_accounts, li.get("account_code") or ""), cls="col-account")

            _show_category = doc_type in ("bill", "purchase_order", "consignment_in")
            _show_receive_as = doc_type in ("bill", "purchase_order", "consignment_in")
            _cats = item_categories or {}
            if _show_category and is_draft:
                _cat_val = li.get("category") or ""
                _cat_options = [Option("", value="")]
                for c, label in _cats.items():
                    _cat_options.append(Option(label, value=c, selected=(c == _cat_val)))
                _cat_options.append(Option(t("label._add_new"), value="__add_new__"))
                category_cell = Td(Select(
                    *_cat_options,
                    data_name="category",
                    cls="cell-input cell-input--select cell-input--xs",
                    onchange="if(this.value==='__add_new__'){celerpOpen('/settings/inventory?tab=category-library','_blank');this.value='';}else{celerpAutoSave();}",
                ), cls="col-cat")
            elif _show_category:
                _cat_val = li.get("category") or ""
                category_cell = Td(category_label(_cat_val, _cats.get(_cat_val)) if _cat_val else "--", cls="col-cat")
            else:
                category_cell = None

            if _show_receive_as and is_draft:
                receive_as_cell = Td(_receive_kind_select(li), cls="col-type")
            elif _show_receive_as:
                receive_as_cell = Td(_receive_kind_label(li), cls="col-type")
            else:
                receive_as_cell = None

            _qty_disabled = False
            _qty_measure = ""  # which measure the quantity IS, so editing qty syncs it
            _desc_inner = _desc_input(li.get("description", "") or li.get("name", ""))
            if doc_type in _INVOICE_LAYOUT_DOC_TYPES:
                # PCS / WEIGHT are editable inputs inline in the description cell. Show
                # only the secondary measure (the one qty is NOT) — same skip rule as the
                # print/finalized view; locks + values come from the shared helper.
                _locks = measure_locks(_meta, allow_split=_allow_split)
                if li.get("drawn_from"):
                    # A line invoiced from a memo keeps the measures of the lot it was drawn with.
                    _locks = {**_locks, "pcs_locked": True, "weight_locked": True}
                _qty_disabled = _locks["qty_locked"]
                # The weight input posts a number without a unit (for a weight-sold line it mirrors
                # the quantity), so a weight the lot records in another unit is shown on the
                # finished document and printout, never carried into this input.
                _pcs_val, _weight_val, _wu, _qip, _qiw = resolve_line_measures(
                    li, unit_map=_unit_map, item_meta={**_meta, "recorded_weight": None})
                _qty_measure = "weight" if _qiw else ("pieces" if _qip else "")
                if pol["writeoff"]:
                    # A write-off line's measures are those of the part written off, which the
                    # write-off carries as the line states them: the row holds only what the line
                    # states, never the lot's, and its quantity (the lot's) never fills them in.
                    _pcs_val, _weight_val, _qty_measure = li.get("pieces"), li.get("weight"), ""
                _desc_cell = Td(Div(
                    _desc_inner,
                    _measure_pcs_field(_pcs_val, locked=bool(_locks["pcs_locked"]),
                                       show=(_pcs_val is not None and not _qip), avail=_meta.get("pieces")),
                    _measure_weight_field(_weight_val, _wu, locked=bool(_locks["weight_locked"]),
                                          show=(_weight_val is not None and not _qiw), avail=_meta.get("weight")),
                    cls="desc-measures"), cls="col-desc")
            else:
                _desc_cell = Td(_desc_inner, cls="col-desc")
            # Once an audit is finalized (counting stage) its manifest is locked, so SKU / Description /
            # Qty render as static text and only the Counted cell opens. While DRAFT, the audit is still
            # being built, so its rows stay editable like any other list.
            if pol["counting"]:
                _desc_cell = Td(li.get("description") or li.get("name") or "--", cls="col-desc")
            cells = [
                Td(_line_select_box(li),
                   cls="col-checkbox li-checkbox-cell"),
                Td(_static_ident_cell_content(li) if pol["counting"]
                   else _sku_input(li.get("sku", "") or "", li_entity_id, li.get("barcode", "") or ""),
                   _deleted_mark(li_entity_id),
                   cls="col-sku"),
                _desc_cell,
            ]
            if _draft_show_item_status:
                cells.insert(1, _item_status_badge_cell(
                    (item_status_map or {}).get(li_entity_id, ""), li_entity_id,
                    status_doc=_line_status_doc(li, li_entity_id, item_status_doc_map,
                                               (item_status_map or {}).get(li_entity_id, ""), _memo_self),
                    held=_line_held(li, (item_status_doc_map or {}).get(li_entity_id), entity_id, _holds)))
            if category_cell:
                cells.append(category_cell)
            if receive_as_cell:
                cells.append(receive_as_cell)
            if pol["customs"]:
                # Shipping documents edit customs data per line; other types keep hs_code
                # as a hidden pass-through (see the col-total cell below).
                cells.append(Td(Input(type="text", value=li.get("hs_code", "") or "",
                                      data_name="hs_code", oninput="celerpFieldEdited(this)",
                                      onblur="celerpAutoSave()", cls="cell-input cell-input--xs"),
                              cls="col-hs"))
                cells.append(Td(Input(type="text", value=li.get("country_of_origin", "") or "",
                                      data_name="country_of_origin", oninput="celerpFieldEdited(this)",
                                      onblur="celerpAutoSave()", cls="cell-input cell-input--xs"),
                              cls="col-origin"))
            _unit_span = Span(display_unit(li.get("unit")), data_name="unit", **{"data-unit": li.get("unit") or ""},
                              cls="meta-value meta-value--muted unit-label", style="font-size:12px;")
            if pol["counting"]:
                # Static qty once counting (the system figure is On hand) — no input on a locked line.
                cells.append(Td(f"{float(qty):g}" if qty else "--", cls="col-qty"))
            else:
                # Draft PO reorder line: an empty qty shows the converted velocity suggestion as
                # a grey placeholder (hint only, never submitted). Tightly gated so every other
                # doc type / line is byte-identical (value=str(qty), no placeholder).
                # One format, the one an edit leaves: 1 (never 1.0), 1.5 kept.
                _qty_str = plain_number(float(qty or 0))
                _qty_ph: dict = {}
                if doc_type == "purchase_order" and not float(qty or 0):
                    _hint = (line_suggestions or {}).get(li_entity_id)
                    if _hint:
                        _qty_str = ""
                        _qty_ph = {"placeholder": _hint}
                _qty_input = Input(type="number", value=_qty_str, step="any",
                                   data_name="quantity", **{"data-qty-measure": _qty_measure}, **_qty_ph,
                                   oninput="celerpFieldEdited(this); celerpSyncQtyMeasure(this)",
                                   onblur="celerpQtyBlur(this); celerpAutoSave()",
                                   disabled=bool(_qty_disabled),
                                   cls="cell-input cell-input--xs")
                if pol["audit"]:
                    # Draft audit manifest: editable qty, but no unit label and no separate col-unit
                    # cell. Audits are counts; the audit header has no Unit column (and col-qty is
                    # CSS-hidden), so emitting the unit as invoice rows do would add an unheadered
                    # column and leak the label, pushing On-hand/Counted out of alignment.
                    cells.append(Td(_qty_input, cls="col-qty"))
                elif li.get("drawn_from"):
                    # A line invoiced from a memo keeps the quantity it was drawn with until it goes
                    # back to the memo: plain text, the stored figure kept for the line save.
                    cells.append(_badge_cell(Div(Span(f"{float(qty or 0):g}"),
                                                 Input(type="hidden", value=str(qty), data_name="quantity"),
                                                 _unit_span, cls="qty-unit-wrap"),
                                             _from_memo_link(li), cls="col-qty"))
                elif doc_type in _INVOICE_LAYOUT_DOC_TYPES:
                    # Quantity and its (read-only) unit share one cell; only the number edits.
                    # Invoice layout has NO standalone unit column (the header skips it and the
                    # empty-row builder emits only col-qty), so we must not add a col-unit cell
                    # here - an extra cell shifts every column right (tax lands under Total).
                    cells.append(Td(Div(_qty_input, _unit_span, cls="qty-unit-wrap"), cls="col-qty"))
                else:
                    cells.append(Td(_qty_input, cls="col-qty"))
                    cells.append(Td(_unit_span, cls="col-unit"))
            cells.extend([
                Td(Input(type="number", value=input_rate(price, currency), step="any",
                         data_name="unit_price", oninput="celerpFieldEdited(this)",
                         onblur="celerpAutoSave()",
                         cls="cell-input cell-input--xs"), cls="col-unit-price"),
                Td(Input(type="number", value=plain_number(discount_pct), step="0.01",
                         data_name="discount_pct", oninput="celerpFieldEdited(this)",
                         onblur="celerpAutoSave()",
                         cls="cell-input cell-input--xs"), cls="col-disc"),
                Td(_tax_select(li), cls="col-tax"),
            ])
            if account_cell:
                cells.append(account_cell)
            if _fv:
                cells.append(Td(fund_line_cell(_fv, li), cls="col-fund"))
            cells.extend([
                Td(Input(type="number", value=input_money(line_tot, currency), step="0.01",
                         cls="cell-input line-total",
                         oninput="celerpLineTotalInput(this)",
                         onblur="celerpUpdateTotals(); celerpAutoSave()",
                         data_name="line_total"),
                   # Customs rows carry hs_code as a visible column instead (one input per field).
                   None if pol["customs"] else Input(type="hidden", value=li.get("hs_code", "") or "", data_name="hs_code"),
                   Input(type="hidden", value=li_entity_id, data_name="entity_id"),
                   Input(type="hidden", value=li.get("line_id") or "", data_name="line_id"),
                   *_carried_inputs(li),
                   *([_writeoff_carry_input(li.get("line_id") or "", _f, li.get(_f)) for _f in sorted(_WRITEOFF_FIELDS)]
                     if pol["writeoff_editable"] else []),
                   Input(type="hidden", value=li_allow_splitting, data_name="allow_splitting"),
                   Input(type="hidden", value=str(li.get("item_quantity") or _meta.get("quantity") or qty), data_name="item_quantity"),
                   cls="cell--number col-total"),
            ])
            if pol["show_onhand"]:
                _item_key = li.get("item_id") or li.get("entity_id") or ""
                _onhand = li.get("on_hand")  # frozen at Finalize; else the live qty
                if _onhand is None:
                    _onhand = (item_meta_map or {}).get(_item_key, {}).get("quantity")
                cells.append(Td(f"{float(_onhand):g}" if _onhand is not None else "--", cls="cell--number col-onhand"))
            if pol["show_counted"]:
                _item_key = li.get("item_id") or li.get("entity_id") or ""
                if pol["counted_editable"]:
                    cells.append(_counted_cell(entity_id, _item_key, li))
                else:
                    _cq = li.get("counted_qty")
                    cells.append(Td(f"{float(_cq):g}" if _cq is not None else "--", cls="cell--number col-counted"))
            cells.extend(_writeoff_cells(li))
            # The scanned/adjusted highlight only means something on an audit. If the list was switched
            # to another type, the stored audited_at/adjusted flags persist but carry no meaning there
            # (no row action), so don't paint the highlight.
            audited = pol["audit"] and li.get("audited_at") is not None
            adjusted = pol["audit"] and bool(li.get("adjusted"))
            _row_cls = "data-row--adjusted" if adjusted else ("data-row--audited" if audited else "")
            _row_attrs = {"cls": _row_cls} if _row_cls else {}
            if li.get("drawn_from"):
                _row_attrs["data_drawn"] = "1"
            return Tr(*cells, **_row_attrs)

        def _li_empty_row(target: dict | None) -> FT:
            """An empty line row starting with the taxes default_line_taxes gives a new line on
            `target` for the saved contact ("--" where the user sets them); a contact change
            reloads the page, so the row follows the new contact."""
            _new_taxes = default_line_taxes(_taxes_list, doc_type, _tax_on, doc=target,
                                            component=line_tax_component)
            _show_category = doc_type in ("bill", "purchase_order", "consignment_in")
            _show_receive_as = doc_type in ("bill", "purchase_order", "consignment_in")
            _cats = item_categories or {}
            if _show_category:
                _cat_options = [Option("", value="")]
                for c, label in _cats.items():
                    _cat_options.append(Option(label, value=c))
                _cat_options.append(Option(t("label._add_new"), value="__add_new__"))
                _cat_cell = Td(Select(
                    *_cat_options,
                    data_name="category",
                    cls="cell-input cell-input--select cell-input--xs",
                    onchange="if(this.value==='__add_new__'){celerpOpen('/settings/inventory?tab=category-library','_blank');this.value='';}else{celerpAutoSave();}",
                ), cls="col-cat")
            else:
                _cat_cell = None

            if _show_receive_as:
                _ra_cell = Td(_receive_kind_select(None), cls="col-type")
            else:
                _ra_cell = None

            if doc_type in _INVOICE_LAYOUT_DOC_TYPES:
                # Both measure fields render hidden; celerpFillRow reveals the relevant
                # one (and sets value/lock) when an item is picked.
                _e_desc_cell = Td(Div(
                    _desc_input(),
                    _measure_pcs_field(None, locked=True, show=False),
                    _measure_weight_field(None, "", locked=True, show=False),
                    cls="desc-measures"), cls="col-desc")
            else:
                _e_desc_cell = Td(_desc_input(), cls="col-desc")
            cells = [
                Td(_line_select_box({}), cls="col-checkbox li-checkbox-cell"),
                Td(_sku_input(), cls="col-sku"), _e_desc_cell,
            ]
            if _draft_show_item_status:
                # No item picked yet; newly added rows show the empty mark until an item is picked.
                cells.insert(1, Td(empty_mark(), cls="col-item-status"))
            if _cat_cell:
                cells.append(_cat_cell)
            if _ra_cell:
                cells.append(_ra_cell)
            if pol["customs"]:
                cells.append(Td(Input(type="text", value="", data_name="hs_code",
                                      oninput="celerpFieldEdited(this)", onblur="celerpAutoSave()",
                                      cls="cell-input cell-input--xs"), cls="col-hs"))
                cells.append(Td(Input(type="text", value="", data_name="country_of_origin",
                                      oninput="celerpFieldEdited(this)", onblur="celerpAutoSave()",
                                      cls="cell-input cell-input--xs"), cls="col-origin"))
            _e_unit_span = Span("", data_name="unit", **{"data-unit": ""}, cls="meta-value meta-value--muted unit-label", style="font-size:12px;")
            _e_qty_input = Input(type="number", value="1", step="any", data_name="quantity",
                                 **{"data-qty-measure": ""},
                                 oninput="celerpFieldEdited(this); celerpSyncQtyMeasure(this)",
                                 onblur="celerpQtyBlur(this); celerpAutoSave()",
                                 cls="cell-input cell-input--xs")
            if doc_type in _INVOICE_LAYOUT_DOC_TYPES:
                cells.append(Td(Div(_e_qty_input, _e_unit_span, cls="qty-unit-wrap"), cls="col-qty"))
            else:
                cells.append(Td(_e_qty_input, cls="col-qty"))
                cells.append(Td(_e_unit_span, cls="col-unit"))
            cells.extend([
                Td(Input(type="number", value="0", step="any", data_name="unit_price",
                         oninput="celerpFieldEdited(this)", onblur="celerpAutoSave()",
                         cls="cell-input cell-input--xs"), cls="col-unit-price"),
                Td(Input(type="number", value="0", step="0.01", data_name="discount_pct",
                         oninput="celerpFieldEdited(this)", onblur="celerpAutoSave()",
                         cls="cell-input cell-input--xs"), cls="col-disc"),
                Td(_tax_select({"taxes": _new_taxes}), cls="col-tax"),
            ])
            if doc_type in ("purchase_order", "bill"):
                cells.append(Td(_line_account_picker(chart_accounts, ""), cls="col-account"))
            if _fv:
                cells.append(Td(fund_line_cell(_fv, {}), cls="col-fund"))
            cells.extend([
                Td(Input(type="number", value="0", step="0.01",
                         cls="cell-input line-total",
                         oninput="celerpLineTotalInput(this)",
                         onblur="celerpUpdateTotals(); celerpAutoSave()",
                         data_name="line_total"),
                   None if pol["customs"] else Input(type="hidden", value="", data_name="hs_code"),
                   Input(type="hidden", value="", data_name="entity_id"),
                   Input(type="hidden", value="", data_name="line_id"),
                   Input(type="hidden", value="1", data_name="allow_splitting"),
                   Input(type="hidden", value="", data_name="item_quantity"),
                   cls="cell--number col-total"),
            ])
            # Audit/write-off columns: empty row has no item so show placeholder dashes.
            if pol["show_onhand"]:
                cells.append(Td("--", cls="cell--number col-onhand"))
            if pol["show_counted"]:
                cells.append(Td("--", cls="cell--number col-counted"))
            if pol["show_qtyout"]:
                cells.append(_writeoff_static_cell("qty_out", None))
            if pol["show_account"]:
                cells.append(_writeoff_static_cell("account", None, _wo_acct_labels))
            if pol["show_comment"]:
                cells.append(_writeoff_static_cell("comment", None))
            return Tr(*cells)

        rows = [_li_editable_row(li, i) for i, li in enumerate(line_items)]
        if not rows:
            rows = [_li_empty_row(doc)]

        is_invoice_layout = doc_type in _INVOICE_LAYOUT_DOC_TYPES
        # Single-level header. Invoice-layout docs (invoice / consignment-out / list) carry
        # PCS/WEIGHT inline inside the description cell and merge the unit into the qty cell,
        # so they have no PCS/WEIGHT/UNIT columns of their own.
        _line_headers = [Th(Input(type="checkbox", id="li-select-all"), cls="col-checkbox li-checkbox-cell"), Th(t("th.skuitem"), cls="col-sku"), Th(t("th.description"), cls="col-desc")]
        if _draft_show_item_status:
            _line_headers.insert(1, Th(t("th.status"), cls="col-item-status"))
        if doc_type in ("bill", "purchase_order", "consignment_in"):
            _line_headers.append(Th(t("th.category"), cls="col-cat"))
            _line_headers.append(Th(t("th.type"), cls="col-type"))
        if pol["customs"]:
            _line_headers.append(Th(t("th.hs_code"), cls="col-hs"))
            _line_headers.append(Th(t("th.origin"), cls="col-origin"))
        _line_headers.append(Th(t("th.qty"), cls="col-qty"))
        if not is_invoice_layout:
            _line_headers.append(Th(t("th.unit"), cls="col-unit"))
        _line_headers.extend([Th(t("th.customs_value") if pol["customs"] else t("th.unit_price"), cls="col-unit-price"), Th(t("th.disc"), cls="col-disc"), Th(t("th.tax"), cls="col-tax")])
        if doc_type in ("purchase_order", "bill"):
            _line_headers.append(Th(t("th.account"), cls="col-account"))
        if _fv:
            _line_headers.append(Th(t("th.fund"), cls="col-fund"))
        _line_headers.extend([Th(t("th.total"), cls="cell--number col-total")])
        if pol["show_onhand"]:
            _line_headers.append(Th(t("documents.th_in_stock") if pol["writeoff"] else t("documents.th_on_hand"), cls="cell--number col-onhand"))
        if pol["show_counted"]:
            _line_headers.append(Th(t("documents.th_counted"), cls="cell--number col-counted"))
        # Write off qty is numeric (right-aligned over its figures); Account/Comment are text (left).
        if pol["show_qtyout"]:
            _line_headers.append(Th(t("documents.th_qty_out"), cls="cell--number col-qtyout"))
        if pol["show_account"]:
            _line_headers.append(Th(t("th.account"), cls="col-account"))
        if pol["show_comment"]:
            _line_headers.append(Th(t("documents.th_comment"), cls="col-comment"))
        _line_thead = Thead(Tr(*_line_headers))
        _line_colgroup = None

        # CSV import hidden file input + JS handler
        _csv_import_el = Div(
            Input(type="file", id="csv-import-input", accept=".csv,.tsv,.txt",
                  style="display:none",
                  onchange=call('celerpCsvImport', THIS, str(entity_id))),
            cls="csv-import-hidden",
        )

        # AI dropzone — only on draft bills/expenses when celerp-ai is loaded
        from celerp.modules.slots import get as _get_slots_ai
        _ai_loaded = any(c.get("key") == "ai" for c in _get_slots_ai("nav"))
        _ai_dropzone = ([file_upload_zone(entity_id, f"/docs/{entity_id}/files", ai=True)]
                        if doc_type in ("bill", "expense") and _ai_loaded else [])

        # Scan-bar wording follows what a scan actually does for this (type, state): a finalized
        # audit's manifest is locked, so scanning checks items OFF the list (it never adds); a draft
        # audit is still being built, so scanning ADDS; other lists just add a line.
        # The submit button and its done-confirmation follow the same wording: a finalized audit
        # CHECKS items off its locked manifest (nothing is added), everything else ADDS.
        if pol["audit"] and status == _LF:
            _scan_placeholder = t("documents.scan_check_off")
            _scan_btn = t("documents.scan_check_off_btn")
            _scan_done = t("documents.scan_checked_off_prefix")
        elif pol["audit"]:
            _scan_placeholder = t("documents.scan_add_count")
            _scan_btn = t("documents.scan_add_btn")
            _scan_done = t("documents.scan_added_prefix")
        else:
            _scan_placeholder = t("documents.scan_barcode")
            _scan_btn = t("documents.scan_add_btn")
            _scan_done = t("documents.scan_added_prefix")
        lines_section = Div(
            *_ai_dropzone,
            _csv_import_el,
            # The added-row template carries the company defaults; while the page's draft charges a
            # tax as a whole, celerpAddLine gives the line the other lines' taxes instead
            # (_celerpApplyDefaultTaxes), which a removal on the page can change live.
            Template(_li_empty_row(None), id="line-row-tpl"),
            Template(icon("check"), id="doc-status-check"),
            Template(icon("x"), id="doc-status-x"),
            Div(
                Span(icon("camera"), cls="scan-bar-icon"),
                Input(type="text", id="scan-bar-input", placeholder=_scan_placeholder,
                      cls="scan-bar-input", autocomplete="off", autofocus=False),
                # Scans accumulate as a comma list (Enter appends a comma, never a request) and the
                # whole run submits with this one button, on lists and documents alike.
                Button(_scan_btn, type="button", id="scan-bar-add", cls="btn btn--primary btn--sm"),
                # The price list a scan prices its lines from sits on the same row, at its end.
                _pl_bar,
                # The result takes a line of its own under the input, so the input never moves.
                Span("", id="scan-bar-status", cls="scan-bar-status", role="status"),
                cls="scan-bar",
            ),
            # Audit terminal action sits right above its Counted column (right-aligned). (Marking/clearing
            # scanned highlights is a row-selection bulk action — see the bulk toolbar, not a button.)
            (Div(
                Button(t("documents.adjust_stock"), hx_post=f"/lists/{entity_id}/action/adjust", hx_swap="none",
                       cls="btn btn--primary btn--sm",
                       hx_confirm=t("documents.confirm_adjust_stock")),
                cls="audit-adjust-bar",
                # Buffer on every side so the button never touches the scan bar above, the table
                # below, or the right edge (consistent with button spacing elsewhere).
                style="display:flex;justify-content:flex-end;margin:0.75rem 0;padding:0 0.75rem;",
            ) if pol["audit"] and status == _LF else None),
            (fund_set_all(_fv) if _fv else None),
            # The selection bar lies over the table's header (doc-lines-frame), so selecting a line
            # never moves the table.
            Div(
            # Lists reserve while still drafts; a draft document cannot (acquiring stock is
            # gated by its status) but gives back any hold it kept from before, so it offers
            # Set as available only while it holds something.
            _li_bulk_toolbar(entity_id, is_list, scan_marks=(pol["audit"] and status == _LF),
                             show_reserve=is_list, show_release=_draft_show_item_status and _draft_holds,
                             can_delete=can_edit_lines,
                             show_back_to_memo=doc_type == "invoice" and any(li.get("drawn_from") for li in line_items)),
            Div(
                Table(
                    *([_line_colgroup] if _line_colgroup else []),
                    _line_thead,
                    Tbody(*rows, id=line_body_id, data_line_count=str(len(line_items))),
                    cls="data-table doc-lines" + (" doc-lines--invoice" if is_invoice_layout else "")
                        + (" doc-lines--status" if _draft_show_item_status else "")
                        + (" doc-lines--no-money" if pol["no_money"] and not pol["customs"] else "")
                        + (" doc-lines--customs" if pol["customs"] else "")
                    + (" doc-lines--audit" if pol["audit"] else "")
                    + (" doc-lines--writeoff" if pol["writeoff_editable"] else ""),
                ),
                cls="table-scroll-wrap",
            ),
            cls="doc-lines-frame"),
            # The Indian seed's default: say plainly what IGST is for, beside the lines that take it.
            (P(t("documents.igst_note"), cls="form-hint") if holds_tax(_taxes_list, "IGST 18%") else None),
            (_list_line_pager(entity_id, line_offset, line_limit,
                              line_total if line_total is not None else len(line_items),
                              save_first=can_edit_lines) if is_list else None),
            Div(
                # Hidden only on a locked (counting) audit manifest. A draft audit is editable like any
                # other building list, so it keeps the "Add item" affordance alongside scan-to-add.
                Button(t("btn._add_item"), type="button", cls="btn btn--secondary",
                       onclick="celerpAddLine()") if not pol["counting"] else None,
                Span("", id="save-status", cls="save-status", role="status"),
                cls="line-actions gap-sm",
            ),
            Script("""
/* HTMX outerHTML-swaps this section (list-line-section-*) and re-evaluates this whole
   script, so every top-level binding is a window property (idempotent on re-eval); bare
   `const`/`let` here would throw a redeclaration SyntaxError on the second page and kill
   the pager. Bare reads elsewhere resolve against these same global properties. The
   script element's data-cfg attribute carries every server value it reads. */
window._CELERP_CFG = JSON.parse(document.currentScript.dataset.cfg);
window._CELERP_EID = _CELERP_CFG.eid;
window._CELERP_BASE = _CELERP_CFG.base;
// Did this document render with any line items? Drives whether emptying the table
// persists (deleting the last line must stick) vs. a blank never-used doc (skip).
window._celerpHadLines = _CELERP_CFG.hadLines;
// Entity version used by repricing and by List line saves. Refresh it after successful
// in-tab writes so the next guarded operation pins the state this tab just produced.
window._celerpEntityVersion = _CELERP_CFG.version;
if (!window._celerpEntityVersionListener) {
    window._celerpEntityVersionListener = function(event) {
        const version = event.detail && event.detail.version;
        if (version != null) window._celerpEntityVersion = version;
    };
    document.body.addEventListener('celerpListVersion', window._celerpEntityVersionListener);
}
// One ordering point for draft List mutations that advance the same projection version.
// The server remains the concurrency authority across tabs; this queue only prevents this
// page from racing its own line saves, header patches, and repricing requests.
window._celerpMutationTail = window._celerpMutationTail || Promise.resolve(true);
// Local line revisions distinguish unsaved DOM edits from a merely stale server
// version (for example after a scan response is lost). A save only acknowledges
// the revision it actually serialized; edits made while it is in flight stay dirty.
window._celerpLineRevision = 0;
window._celerpSavedLineRevision = 0;
window._celerpLineSaveFailures = 0;
function _celerpLinesDirty() {
    return window._celerpLineRevision !== window._celerpSavedLineRevision;
}
function _celerpMutate(run) {
    const next = window._celerpMutationTail.then(run, run);
    window._celerpMutationTail = next.then(() => true, () => false);
    return next;
}
function _celerpPatchListField(input, url, persistFirst=false) {
    const value = input.value;
    const cell = input.closest('.editable-cell');
    const target = cell || input;
    const swap = cell ? 'outerHTML' : 'none';
    return _celerpMutate(async () => {
        // ESC may replace an inline editor before a delayed blur runs. Never save a detached control.
        if (!input.isConnected || !target.isConnected) return false;
        if (persistFirst) {
            clearTimeout(_celerpSaveTimer);
            _celerpSaveTimer = null;
            const ok = await _celerpPersistOnce();
            if (!ok) return false;
        }
        await htmx.ajax('PATCH', url, {target: target, swap: swap,
            values: {value: value, expected_version: window._celerpEntityVersion}});
        return true;
    }).catch(() => false);
}
/* Stored-array position of the first rendered row. A list renders one bounded page
   of lines, so a save overwrites exactly the positions this page occupies and leaves
   every off-page row untouched. Docs are never paged (offset 0). */
window._CELERP_LINE_OFFSET = _CELERP_CFG.lineOffset;
window._CELERP_LINE_LIMIT = _CELERP_CFG.lineLimit;
/* Length of the stored window this page loaded. A save REPLACES exactly
   [offset, offset+original_count) so a shorter submitted page truncates deleted rows and
   a longer one inserts; after each save it becomes the count just written. */
window._CELERP_ORIGINAL_COUNT = _CELERP_CFG.originalCount;
window._CELERP_TAXES = _CELERP_CFG.taxes;
/* Currency precision: amounts use _CELERP_CDP decimals, unit prices may use up to _CELERP_RDP. */
window._CELERP_CDP = _CELERP_CFG.cdp;
/* Shipping is part of the document total; the editor's live total adds it like the stored one. */
window._CELERP_SHIPPING = _CELERP_CFG.shipping;
window._CELERP_RDP = _CELERP_CFG.rdp;
/* Derive a unit price from a target line amount at the FEWEST decimals that still reconciles
   (round(unit * qty) === target). Mirrors the backend money.unit_price_from_total so the stored
   unit price keeps its real precision instead of being truncated to 2 dp (which made qty*price
   drift from the line total and surfaced the gap as a phantom discount). */
function _celerpUnitFromTotal(total, qty) {
    if (!qty) return 0;
    const tf = Math.pow(10, _CELERP_CDP);
    const target = Math.round(total * tf) / tf;
    const exact = total / qty;
    for (let d = _CELERP_CDP; d <= _CELERP_RDP; d++) {
        const f = Math.pow(10, d);
        const cand = Math.round(exact * f) / f;
        if (Math.abs(Math.round(cand * qty * tf) / tf - target) < 1e-9) return cand;
    }
    const hf = Math.pow(10, _CELERP_RDP);
    return Math.round(exact * hf) / hf;
}
/* ── Price list / doc-type helpers ── */
window._CELERP_DOC_TYPE = _CELERP_CFG.docType;
window._CELERP_DOC_ID = _CELERP_CFG.docId;
window._CELERP_IS_DRAFT = _CELERP_CFG.isDraft;
// A counting (finalized) audit renders this section too, but its line structure is locked:
// nothing on it may write the line array.
window._CELERP_CAN_EDIT_LINES = _CELERP_CFG.canEditLines;
/* Translated UI strings resolved in Python at render time (R2: never splice
   translated text into JS source; hand it over as one config object). */
window._L = _CELERP_CFG.labels;
""" + ("""
/* Item-status badges, serialized from the Python _STATUS_BADGE dict (the
   authoritative source) so the JS-rendered cell can never drift from it. */
window._CELERP_STATUS_BADGE = _CELERP_CFG.statusBadge;""" if _draft_show_item_status else "") + """
function _celerpPriceListParam() {
    const plSelect = document.getElementById('doc-price-list');
    return plSelect ? '&price_list=' + encodeURIComponent(plSelect.value) : '';
}
function _celerpDocTypeParam() {
    return _CELERP_DOC_TYPE ? '&doc_type=' + encodeURIComponent(_CELERP_DOC_TYPE) : '';
}
/* The record and line a pick is for, so the picker never offers a lot held for another
   record or another line. A new row has no line id yet. */
function _celerpHolderParam(row) {
    const lineId = row ? (row.querySelector('[data-name="line_id"]')?.value || '') : '';
    return (_CELERP_DOC_ID ? '&doc_id=' + encodeURIComponent(_CELERP_DOC_ID) : '')
        + (lineId ? '&line_id=' + encodeURIComponent(lineId) : '');
}
/* The sentence a refused or failed picker request carries, else the generic lookup error. */
async function _celerpPickerError(resp) {
    try { const body = await resp.json(); if (body && body.error) return body.error; } catch (e) {}
    return _L.lookup_error;
}
/* Clone only the server-rendered SVG. A scan result is always plain text. */
function _celerpShowStatus(target, name, text, label) {
    const template = document.getElementById('doc-status-' + name);
    const svg = template.content.firstElementChild.cloneNode(true);
    svg.setAttribute('data-status-icon', name);
    if (label) {
        svg.removeAttribute('aria-hidden');
        svg.setAttribute('role', 'img');
        svg.setAttribute('aria-label', label);
    }
    target.replaceChildren(svg);
    if (text) {
        const message = document.createElement('span');
        message.textContent = text;
        target.append(' ', message);
    }
}
/* The one way the page shows that a save or lookup stored nothing (stale, failed, refused, lines
   unsaved): on its save status and in a toast, so it reaches the user wherever it started, a dialog
   over the page included. */
function _celerpSaveRefused(text) {
    const statusEl = document.getElementById('save-status');
    if (statusEl) { _celerpShowStatus(statusEl, 'x', text); statusEl.style.color = 'red'; celerpTryAgain(statusEl); }
    if (window.celerpToast) celerpToast(text, 'error');
}
/* ── Barcode scan bar ── */
(function() {
    const scanInput = document.getElementById('scan-bar-input');
    const scanStatus = document.getElementById('scan-bar-status');
    if (!scanInput) return;
    // The result keeps to one line, with the whole of a longer one in its tip; only a message that
    // carries Try again is shown whole (app.css).
    new MutationObserver(() => { scanStatus.title = scanStatus.textContent.trim(); })
        .observe(scanStatus, {childList: true, characterData: true, subtree: true});
    const addBtn = document.getElementById('scan-bar-add');

    // Submit the whole accumulated comma list in ONE request. Every resolvable code is added
    // against a single write; codes that fail come back in the JSON body, so the good ones still land
    // and only the failures are left in the field to retry. The body's `html` is either a re-rendered
    // tbody (finalized-audit fast path) or empty, in which case the fresh tbody comes from a background
    // page fetch so the editable columns still render through the same detail renderer - never a reload.
    // One idempotency key per Add click. A retry of the SAME unacknowledged run reuses it, so if the
    // backend committed but its response (or the tbody refresh) never landed, the re-submit replays
    // instead of adding the successful lines again. Cleared only once a JSON response is received.
    let pendingRunKey = null;
    function _newRunKey() {
        return (window.crypto && crypto.randomUUID) ? crypto.randomUUID()
            : String(Date.now()) + '-' + Math.random().toString(16).slice(2);
    }
    // A result or refusal stays until the next scan or edit (SAL-029): no timer clears it and a
    // line refresh never touches it. Typing in the box or in a line clears it, except while Add
    // is locked, when the message is the only guidance on the page.
    document.addEventListener('input', (e) => {
        if (!e.isTrusted || scanInput.disabled || (addBtn && addBtn.disabled)) return;
        if (e.target !== scanInput && !(e.target.closest && e.target.closest('#' + _CELERP_CFG.lineBodyId))) return;
        if (e.target.type === 'checkbox') return;  // ticking a line is no edit
        scanStatus.textContent = '';
        scanStatus.className = 'scan-bar-status';
    });
    async function submitList() {
        const raw = scanInput.value.trim();
        if (!raw) return;
        if (scanInput.disabled) return;  // a run is already in flight; ignore the double-fire
        if (!pendingRunKey) pendingRunKey = _newRunKey();
        // Lock the field, Add button, and price-list selector for the whole round-trip so a second
        // click or Enter - or a mid-run price-list change - cannot start an overlapping run that races
        // the run_key and field-pruning logic. All released in finally.
        const plSelect = document.getElementById('doc-price-list');
        // Set true only when we cannot safely re-enable Add - a scan-run conflict whose recovery refresh
        // failed. The finally block leaves Add disabled so no submission runs against stale rows.
        let keepAddLocked = false;
        scanInput.disabled = true;
        if (addBtn) addBtn.disabled = true;
        if (plSelect) plSelect.disabled = true;
        // Busy until the run's lines are on the page: the result is shown only then.
        scanStatus.textContent = _L.scanning;
        scanStatus.className = 'scan-bar-status';
        scanStatus.setAttribute('aria-busy', 'true');
        // Draft scans rewrite line_items from the persisted projection. Freeze only
        // the line tbody while this operation is queued/executing, so a user cannot
        // create a newer local edit between the canonical line save and the scan.
        // Locked audit scanning is not a draft-line mutation and stays untouched.
        const lockDraftLines = _CELERP_IS_DRAFT === 'true' && _CELERP_CAN_EDIT_LINES;
        if (lockDraftLines) {
            const lineBody = document.getElementById(_CELERP_CFG.lineBodyId);
            if (lineBody) lineBody.inert = true;
            clearTimeout(_celerpSaveTimer);
            _celerpSaveTimer = null;
        }
        const performScan = async () => {
            let data;
            try {
                const fd = new URLSearchParams({barcode: raw, run_key: pendingRunKey,
                    offset: _CELERP_LINE_OFFSET, limit: _CELERP_LINE_LIMIT});
                if (plSelect) fd.append('price_list', plSelect.value);
                const resp = await celerpFetch(_CELERP_BASE + _CELERP_EID + '/scan', {method: 'POST', body: fd});
                if (!resp.ok) {
                    // Branch on the structured code, never on message text.
                    let code = null, detail = null, version = null;
                    try { const e = await resp.json(); code = e && e.code; detail = e && e.detail; version = e && e.version; } catch (_e) {}
                    if (code === 'scan_run_conflict') {
                        // An earlier run under this key already committed a DIFFERENT batch: its response
                        // was lost, so the field may still hold codes that are now on the list. Minting a
                        // fresh key here would let those be added a second time. Instead end this run
                        // (key = null), keep the field for the operator, reload the visible lines so they
                        // can see what actually committed, and sync the version only after that install.
                        // If the reload fails, keep Add locked - a fresh-key submission against stale rows
                        // could duplicate lines - and tell the operator to reload the page.
                        pendingRunKey = null;
                        let refreshed = false;
                        try { refreshed = await _celerpInstallLineBody('', version); } catch (_e) {}
                        scanStatus.className = 'scan-bar-status scan-bar-status--err';
                        if (refreshed) {
                            // Rows are current again and Add re-enables in finally: the operator can
                            // carry on, and the notice stays until they do.
                            _celerpShowStatus(scanStatus, 'x', _L.scan_run_committed);
                        } else {
                            // Refresh failed: Add stays locked (keepAddLocked) so no submission runs
                            // against stale rows. Leave the reload instruction on screen - clearing it
                            // would hide the only guidance while the field is unusable.
                            keepAddLocked = true;
                            _celerpShowStatus(scanStatus, 'x', _L.scan_reload_needed);
                            celerpTryAgain(scanStatus);
                        }
                        return;
                    }
                    // Any other rejection (a closed, void, or locked record) committed nothing, so keep the field AND the
                    // key for a plain retry.
                    _celerpShowStatus(scanStatus, 'x', (typeof detail === 'string' ? detail : _L.scan_error));
                    celerpTryAgain(scanStatus);
                    scanStatus.className = 'scan-bar-status scan-bar-status--err';
                    return;
                }
                data = await resp.json();
            } catch (err) {
                // The request never completed: the run may or may not have committed. Keep the field and
                // the run_key so a retry reuses it and the backend refuses to add the same lines twice.
                _celerpShowStatus(scanStatus, 'x', _L.scan_error);
                scanStatus.className = 'scan-bar-status scan-bar-status--err';
                return;
            }
            // JSON received = the run is acknowledged. Prune successful codes from the field IMMEDIATELY,
            // BEFORE any tbody refresh, so a refresh failure can never leave successful codes to be
            // re-added. Only the failures stay in the field for the operator to fix.
            pendingRunKey = null;
            const failed = data.failed || [];
            scanInput.value = failed.map(f => f.code).join(', ');
            // Best-effort: refresh the visible lines. A failure here never resurrects the pruned codes -
            // the lines are already committed and will appear on the next natural render. The version is
            // advanced only inside a successful install (see _celerpInstallLineBody).
            window._celerpScannedLines = data.lines || [];
            let shown = false;
            try {
                shown = await _celerpInstallLineBody(data.html || '', data.version);
                if (shown) _celerpMarkScanned(true);
            } catch (err) { /* refresh is best-effort; codes are already acknowledged */ }
            // The bar said it was scanning until here, so "Added" never shows over a line that is
            // not on the page yet, and a refusal is not replaced by the refresh.
            if (!shown) {
                // The run is recorded on the record whatever it placed, so the page is behind it and
                // its next line save would be refused: say so, with the way out. "Saved" only when
                // a line was.
                const refused = failed.map(f => f.label).join('; ');
                _celerpShowStatus(scanStatus, 'x', (refused ? refused + '. ' : '')
                    + (data.scanned > 0 ? _L.scan_reload_needed : _L.scan_list_stale));
                celerpTryAgain(scanStatus);
                scanStatus.className = 'scan-bar-status scan-bar-status--err';
            } else if (failed.length) {
                _celerpShowStatus(scanStatus, 'x', failed.map(f => f.label).join('; '));
                scanStatus.className = 'scan-bar-status scan-bar-status--err';
            } else {
                _celerpShowStatus(scanStatus, 'check', ((data.added || []).join('; ') || _L.scan_added));
                scanStatus.className = 'scan-bar-status scan-bar-status--ok';
            }
            return true;
        };
        try {
            if (lockDraftLines) {
                const completed = await _celerpMutate(async () => {
                    // Queue ordering handles saves already in flight. Revision tracking
                    // handles a pending/newer DOM edit without forcing a clean stale DOM
                    // through /lines, which would break scan retry after a lost response.
                    if (_celerpLinesDirty()) {
                        const ok = await _celerpPersistOnce();
                        if (!ok) {
                            scanStatus.textContent = '';
                            return false;
                        }
                    }
                    return await performScan();
                }).catch(() => {
                    _celerpShowStatus(scanStatus, 'x', _L.save_failed);
                    celerpTryAgain(scanStatus);
                    scanStatus.className = 'scan-bar-status scan-bar-status--err';
                    return false;
                });
                if (!completed && scanStatus.textContent === _L.scanning) scanStatus.textContent = '';
            } else {
                await performScan();
            }
        } finally {
            const currentBody = lockDraftLines ? document.getElementById(_CELERP_CFG.lineBodyId) : null;
            if (currentBody) currentBody.inert = false;
            scanStatus.removeAttribute('aria-busy');
            scanInput.disabled = false;
            if (addBtn) addBtn.disabled = keepAddLocked;
            if (plSelect) plSelect.disabled = false;
            if (!keepAddLocked) scanInput.focus();
        }
    }
    if (addBtn) addBtn.addEventListener('click', submitList);

    scanInput.addEventListener('keydown', async function(e) {
        if (e.key === 'Escape') { e.preventDefault(); scanInput.blur(); return; }
        if (e.key !== 'Enter') return;
        e.preventDefault();
        const code = scanInput.value.trim();
        if (!code) return;
        // Enter is a SEPARATOR, not a submit: append a comma so a fast next scan can never glue
        // onto this one, and NEVER touch the server per scan. The run submits once via Add.
        if (!/,\\s*$/.test(scanInput.value)) scanInput.value = scanInput.value.replace(/\\s+$/, '') + ', ';
        scanInput.focus();
    });
})();
function celerpFindPhysicalDuplicate(row, data) {
    // Return an existing line row that is a PHYSICAL DUPLICATE of `data`, or null.
    // A physical duplicate is a non-splittable item (strict allow_splitting ===
    // false) already present on another row: such an item may appear at most once.
    // Match on the item id (entity_id) primarily; fall back to barcode only when
    // no id is present (free-text lines carry no id). The row being edited is
    // excluded so re-picking the same item on its own row is never a duplicate.
    //
    // The single-occurrence rule is scoped to the outbound customer-stock documents
    // the backend enforces it on (invoice, memo); on every other document type
    // (bills and other inbound/expense docs) the same physical item may repeat, so
    // the guard is a no-op there. Mirrors DOCUMENT_ITEM_UNIQUE_DOC_TYPES.
    if (_CELERP_DOC_TYPE !== 'invoice' && _CELERP_DOC_TYPE !== 'memo') return null;
    if (data.allow_splitting !== false) return null;
    const id = data.entity_id || null;
    const barcode = data.barcode || null;
    if (!id && !barcode) return null;
    const rows = document.querySelectorAll('#' + _CELERP_CFG.lineBodyId + ' tr');
    for (const other of rows) {
        if (other === row) continue;
        if (id) {
            const otherId = other.querySelector('[data-name="entity_id"]')?.value || null;
            if (otherId && otherId === id) return other;
        } else if (barcode) {
            const otherBc = other.querySelector('[data-name="barcode"]')?.value || null;
            if (otherBc && otherBc === barcode) return other;
        }
    }
    return null;
}
function celerpFillRow(row, data) {
    // Reject a non-splittable item that is already on another line: leave this row
    // untouched and report failure so the caller can surface the message and not
    // append/autosave. Returns true on a successful fill, false when rejected.
    if (celerpFindPhysicalDuplicate(row, data)) return false;
    // Picking a catalog item resets this row to a derived total (drops any user-typed override).
    const _ltEl = row.querySelector('.line-total');
    if (_ltEl) delete _ltEl.dataset.userset;
    const descEl = row.querySelector('[data-name="description"]');
    const priceEl = row.querySelector('[data-name="unit_price"]');
    const unitEl = row.querySelector('[data-name="unit"]');
    const qtyEl = row.querySelector('[data-name="quantity"]');
    const skuEl = row.querySelector('[data-name="sku"]');
    const hsCodeEl = row.querySelector('[data-name="hs_code"]');
    const cooEl = row.querySelector('[data-name="country_of_origin"]');
    const entityIdEl = row.querySelector('[data-name="entity_id"]');
    const allowSplitEl = row.querySelector('[data-name="allow_splitting"]');
    const itemQtyEl = row.querySelector('[data-name="item_quantity"]');
    if (skuEl && data.sku) skuEl.value = data.sku;
    if (descEl && data.description) descEl.value = data.description;
    if (hsCodeEl && data.hs_code) hsCodeEl.value = data.hs_code;
    if (cooEl && data.country_of_origin) cooEl.value = data.country_of_origin;
    if (priceEl && data.unit_price != null) priceEl.value = data.unit_price;
    if (unitEl && data.sell_by) { unitEl.dataset.unit = data.sell_by; unitEl.textContent = data.sell_by_label || data.sell_by; }
    if (entityIdEl) entityIdEl.value = data.entity_id || '';
    if (allowSplitEl) allowSplitEl.value = data.allow_splitting ? '1' : '';
    if (itemQtyEl && data.quantity) itemQtyEl.value = data.quantity;
    // Stamp the picked/scanned item's barcode on the line (always stored; the
    // visible secondary line exists only when the company shows barcodes).
    const barcodeEl = row.querySelector('[data-name="barcode"]');
    if (barcodeEl) barcodeEl.value = data.barcode || '';
    const barcodeDisp = row.querySelector('[data-name="barcode_display"]');
    if (barcodeDisp) {
        barcodeDisp.textContent = data.barcode || '';
        barcodeDisp.style.display = data.barcode ? '' : 'none';
    }
    // A row's kind is set once, when the row is created; picking an item for a saved row
    // never rewrites it.
    const receiveAsEl = row.querySelector('[data-name="receive_as"]');
    if (receiveAsEl && !receiveAsEl.dataset.kindSet) {
        receiveAsEl.value = data.receive_as || 'expense';
        receiveAsEl.dataset.kindSet = '1';
    }
    const categoryEl = row.querySelector('[data-name="category"]');
    if (categoryEl && data.category) {
        // Ensure option exists before setting value (category may not be in inventory yet)
        if (categoryEl.tagName === 'SELECT') {
            const exists = Array.from(categoryEl.options).some(o => o.value === data.category);
            if (!exists) {
                const opt = new Option(data.category, data.category);
                // Insert before the last "Add new" option if present
                const addNewIdx = Array.from(categoryEl.options).findIndex(o => o.value === '__add_new__');
                if (addNewIdx >= 0) categoryEl.insertBefore(opt, categoryEl.options[addNewIdx]);
                else categoryEl.appendChild(opt);
            }
        }
        categoryEl.value = data.category;
    }
    // Set quantity: if allow_splitting is false, use full item quantity
    if (qtyEl) {
        if (!data.allow_splitting && data.quantity > 0) {
            qtyEl.value = data.quantity;
        } else if (data.quantity > 0 && (!qtyEl.value || qtyEl.value === '1')) {
            qtyEl.value = data.quantity;
        }
    }
    // Invoice PCS / WEIGHT / quantity-lock — mirror the server-side rules on pick.
    if (qtyEl) {
        qtyEl.disabled = !data.allow_splitting;
        qtyEl.dataset.qtyMeasure = data.qty_is_weight ? 'weight' : (data.qty_is_pieces ? 'pieces' : '');
    }
    // Inline PCS / WEIGHT in the description cell: show only the secondary measure
    // (the one qty is NOT) and only when the item tracks it.
    const showPcs = (data.pieces != null) && !data.qty_is_pieces;
    const pcsGroup = row.querySelector('.measure-pcs');
    // display (not visibility) so a hidden measure reserves no space and the description fills.
    if (pcsGroup) pcsGroup.style.display = showPcs ? '' : 'none';
    const pcsEl = row.querySelector('[data-name="pieces"]');
    if (pcsEl) { pcsEl.disabled = !data.allow_splitting; pcsEl.value = (data.pieces == null) ? '' : data.pieces; }
    const showWt = (data.weight != null) && !data.qty_is_weight;
    const wtGroup = row.querySelector('.measure-weight');
    if (wtGroup) wtGroup.style.display = showWt ? '' : 'none';
    const weightEl = row.querySelector('[data-name="weight"]');
    if (weightEl) { weightEl.disabled = !data.allow_splitting; weightEl.value = (data.weight == null) ? '' : data.weight; }
    const wuEl = row.querySelector('.js-weight-unit');
    if (wuEl) {
        wuEl.textContent = data.weight_unit_label || (data.qty_is_weight ? (data.sell_by_label || '') : '');
        wuEl.title = (data.weight != null) ? ('max: ' + data.weight + ' ' + wuEl.textContent) : '';
    }
    const pcsUnitEl = row.querySelector('.measure-pcs .unit-label');
    if (pcsUnitEl) pcsUnitEl.title = (data.pieces != null) ? ('max: ' + data.pieces + ' pcs') : '';
    // Update eye icon link
    const linkEl = row.querySelector('[data-name="item_link"]');
    if (linkEl) {
        if (data.entity_id) {
            celerpSetUrl(linkEl, 'href', '/inventory/' + data.entity_id);
            linkEl.target = '_blank';
            linkEl.className = 'item-link item-link--active';
            linkEl.title = _L.view_item_details;
            linkEl.onclick = null;
        } else {
            celerpSetUrl(linkEl, 'href', '#');
            linkEl.target = '';
            linkEl.className = 'item-link item-link--inactive';
            linkEl.title = _L.no_linked_item;
            linkEl.onclick = (e) => e.preventDefault();
        }
    }
    // Set tax dropdown: the item's tax_code/tax_rate, else the company defaults the added-row
    // template carries; a tax the document already charges as a whole is left off either way.
    const taxSel = row.querySelector('[data-name="tax_select"]');
    if (taxSel) {
        let matched = false;
        if (data.tax_code) {
            for (const opt of taxSel.options) {
                if (opt.value.split('|')[0] === data.tax_code) { taxSel.value = opt.value; matched = true; break; }
            }
        }
        if (!matched && data.tax_rate != null && data.tax_rate > 0) {
            for (const opt of taxSel.options) {
                if (parseFloat(opt.value.split('|')[1]) === data.tax_rate && opt.value !== '|custom') {
                    taxSel.value = opt.value; matched = true; break;
                }
            }
        }
        if (matched && !_celerpDocTaxed()) {
            celerpTaxChange(taxSel);
        } else {
            const cell = document.getElementById('line-row-tpl').content.querySelector('.col-tax').cloneNode(true);
            taxSel.closest('.col-tax').replaceWith(cell);
            _celerpApplyDefaultTaxes(cell);
        }
    }
""" + ("""    // Item status column (status-column pages only): populate with the rest of the
    // row, same markup as the server-rendered cell (see _item_status_badge_cell),
    // so no reload is needed.
    const statusCell = row.querySelector('.col-item-status');
    if (statusCell) {
        const badge = data.status ? _CELERP_STATUS_BADGE[data.status] : null;
        if (badge && data.entity_id) {
            const invHref = '/inventory/' + data.entity_id;
            if (data.status_doc_id) {
                const docNum = data.status_doc_number || String(data.status_doc_id).replace(/^doc:/, '');
                const span = document.createElement('span');
                span.className = 'badge ' + badge.cls;
                const invA = document.createElement('a');
                celerpSetUrl(invA, 'href', invHref); invA.title = _L.view_in_catalog;
                invA.className = 'badge__doc-link'; invA.textContent = badge.label;
                const docA = document.createElement('a');
                celerpSetUrl(docA, 'href', '/docs/' + data.status_doc_id); docA.title = _L.view_reserving_document;
                docA.className = 'badge__doc-link'; docA.textContent = docNum;
                span.append(invA, ': ', docA);
                statusCell.replaceChildren(span);
            } else {
                const invA = document.createElement('a');
                celerpSetUrl(invA, 'href', invHref); invA.title = _L.view_in_catalog;
                const span = document.createElement('span');
                span.className = 'badge ' + badge.cls + ' badge--link';
                span.textContent = badge.label;
                invA.appendChild(span);
                statusCell.replaceChildren(invA);
            }
        } else {
            const dash = document.createElement('span');
            dash.className = 'cell-empty'; dash.textContent = '--';
            statusCell.replaceChildren(dash);
        }
        const cb = row.querySelector('.li-select');
        if (cb) {
            // Bind the checkbox to the item so bulk status actions work on a
            // freshly added row without a reload.
            cb.value = data.entity_id || '';
        }
    }
""" if _draft_show_item_status else "") + """    return true;
}
/* ── Catalog autocomplete ── */
window._celerpAcTimer = null;
async function celerpAcSearch(input, field) {
    const q = input.value.trim();
    const wrap = input.parentElement;
    const list = wrap.querySelector('.catalog-ac-list');
    // An empty field offers the starting list; one typed character waits for a second.
    if (q.length === 1) { list.style.display = 'none'; return; }
    clearTimeout(_celerpAcTimer);
    _celerpAcTimer = setTimeout(async () => {
        const pl = _celerpPriceListParam();
        const resp = await celerpFetch('/docs/catalog-search?q=' + encodeURIComponent(q) + pl + _celerpDocTypeParam() + _celerpHolderParam(input.closest('tr')));
        if (!resp.ok) { list.style.display = 'none'; _celerpSaveRefused(await _celerpPickerError(resp)); return; }
        const items = await resp.json();
        // Typing moved on while this answered (the starting list, or an earlier word).
        if (input.value.trim() !== q) return;
        list.replaceChildren();
        if (!q && !items.length) {
            const none = document.createElement('div');
            none.className = 'catalog-ac-option catalog-ac-option--empty';
            none.textContent = _L.no_items_yet;
            list.appendChild(none);
            list.style.display = 'block';
            _celerpAcPlace(list, wrap);
            followAnchor(list, wrap, () => _celerpAcPlace(list, wrap));
            return;
        }
        items.forEach(item => {
            const opt = document.createElement('div');
            opt.className = 'catalog-ac-option';
            const label = field === 'sku'
                ? (item.sku || '')
                : (item.description || '') + (item.sku ? ' [' + item.sku + ']' : '');
            opt.textContent = label;
            opt.addEventListener('mousedown', e => {
                e.preventDefault();
                const row = input.closest('tr');
                list.style.display = 'none';
                // Reject a non-splittable item already on another line: leave this
                // row as the operator left it and show the message, no autosave.
                if (row && !celerpFillRow(row, {...item, description: item.description})) {
                    _celerpSaveRefused(_L.dup_on_doc);
                    return;
                }
                celerpUpdateTotals();
                celerpAutoSave();
            });
            list.appendChild(opt);
        });
        // A typed text always offers a custom-entry option at the bottom; the starting list has none.
        if (!q) {
            list.style.display = 'block';
            _celerpAcPlace(list, wrap);
            followAnchor(list, wrap, () => _celerpAcPlace(list, wrap));
            return;
        }
        const _expenseTypes = ['bill', 'purchase_order', 'consignment_in'];
        const _customLabel = _expenseTypes.includes(_CELERP_DOC_TYPE)
            ? 'Use as expense: "' + q + '"'
            : 'Use as custom entry: "' + q + '"';
        const custom = document.createElement('div');
        custom.className = 'catalog-ac-option catalog-ac-option--custom';
        custom.append(celerpFragment(_L.icon_pencil), ' ');
        custom.append(document.createTextNode(_customLabel));
        custom.addEventListener('mousedown', e => {
            e.preventDefault();
            list.style.display = 'none';
            // Auto-set receive_as=expense only for purchasing-side documents
            const row = input.closest('tr');
            if (row && _expenseTypes.includes(_CELERP_DOC_TYPE)) {
                const raEl = row.querySelector('[data-name="receive_as"]');
                if (raEl) { raEl.value = 'expense'; raEl.dataset.kindSet = '1'; }
            }
        });
        list.appendChild(custom);
        list.style.display = 'block';
        _celerpAcPlace(list, wrap);
        followAnchor(list, wrap, () => _celerpAcPlace(list, wrap));
    }, 250);
}
// Fixed to the window so it escapes overflow:auto scroll containers. A fixed list cannot be
// scrolled to: open it above the field when it does not fit below and there is more room above.
function _celerpAcPlace(list, wrap) {
    placeFieldPopup(list, wrap.querySelector('.catalog-ac-input') || wrap, 200);
}
function celerpAcBlur(input) {
    const list = input.parentElement.querySelector('.catalog-ac-list');
    // If cursor moved to a dropdown option (mousedown), let that handler fire first
    setTimeout(() => { list.style.display = 'none'; }, 200);
    // If this is the SKU field and no entity_id linked yet, look the text up exactly: an
    // exact barcode or RFID tag (the option marked exact, the same lot Enter picks), else
    // an exact SKU. A refused or failed lookup is shown, never treated as no match. The
    // fill (and its autosave) happen inside the async resolution, so that branch owns its
    // own save: a rejected non-splittable duplicate must not be saved.
    if (input.dataset.name === 'sku') {
        const row = input.closest('tr');
        const eidEl = row ? row.querySelector('[data-name="entity_id"]') : null;
        if (row && eidEl && !eidEl.value && input.value.trim()) {
            const sku = input.value.trim();
            const pl = _celerpPriceListParam();
            celerpFetch('/docs/catalog-search?q=' + encodeURIComponent(sku) + pl + _celerpDocTypeParam() + _celerpHolderParam(row))
              .then(async r => {
                if (!r.ok) { _celerpSaveRefused(await _celerpPickerError(r)); return []; }
                return r.json();
              })
              .then(items => {
                const exact = items.find(i => i.exact)
                    || items.find(i => i.sku && i.sku.toLowerCase() === sku.toLowerCase());
                if (exact && exact.entity_id) {
                    if (celerpFillRow(row, exact)) {
                        celerpAutoSave();
                    } else {
                        _celerpSaveRefused(_L.dup_on_doc);
                    }
                }
              })
              .catch(() => _celerpSaveRefused(_L.lookup_error));
        }
    }
    celerpAutoSave();
}
function celerpAcKey(e, input) {
    const list = input.parentElement.querySelector('.catalog-ac-list');
    const opts = list.querySelectorAll('.catalog-ac-option');
    const active = list.querySelector('.catalog-ac-option--active');
    if (e.key === 'ArrowDown') {
        e.preventDefault();
        const next = active ? active.nextElementSibling : opts[0];
        if (active) active.classList.remove('catalog-ac-option--active');
        if (next) next.classList.add('catalog-ac-option--active');
    } else if (e.key === 'ArrowUp') {
        e.preventDefault();
        const prev = active ? active.previousElementSibling : opts[opts.length - 1];
        if (active) active.classList.remove('catalog-ac-option--active');
        if (prev) prev.classList.add('catalog-ac-option--active');
    } else if (e.key === 'Enter' && active) {
        e.preventDefault();
        active.dispatchEvent(new MouseEvent('mousedown'));
    } else if (e.key === 'Escape') {
        list.style.display = 'none';
    }
}
function celerpLineTotalInput(input) {
    const row = input.closest('tr');
    if (!row) return;
    const tot = parseFloat(input.value);
    // Cleared the field -> this row goes back to a derived total.
    if (isNaN(tot)) { delete input.dataset.userset; celerpUpdateTotals(); return; }
    // Mark this total as user-set so celerpUpdateTotals never re-derives it from qty x price.
    input.dataset.userset = '1';
    const qty = parseFloat(row.querySelector('[data-name="quantity"]')?.value || 0);
    const discPct = parseFloat(row.querySelector('[data-name="discount_pct"]')?.value || 0);
    const factor = qty * (1 - discPct / 100);
    if (factor === 0) { celerpUpdateTotals(); return; }
    const unitPriceEl = row.querySelector('[data-name="unit_price"]');
    // Keep the unit price at its real precision so qty*price reconciles to the entered total
    // (no truncation to 2 dp, which would leave a residue read as a discount).
    if (unitPriceEl) unitPriceEl.value = _celerpUnitFromTotal(tot, factor);
    celerpUpdateTotals();
}
function celerpFieldEdited(input) {
    // Editing qty / unit price / discount means this row's total is derived again (drop any
    // user-typed override), then recompute the document totals.
    const totalEl = input.closest('tr')?.querySelector('.line-total');
    if (totalEl) delete totalEl.dataset.userset;
    celerpUpdateTotals();
}
function celerpQtyBlur(input) {
    const row = input.closest('tr');
    if (!row) return;
    const allowSplit = row.querySelector('[data-name="allow_splitting"]');
    const itemQtyEl = row.querySelector('[data-name="item_quantity"]');
    const entityIdEl = row.querySelector('[data-name="entity_id"]');
    if (!allowSplit || !entityIdEl || !entityIdEl.value) return;
    // allow_splitting = "1" means splittable, empty/"" means not splittable
    if (allowSplit.value === '1') return;
    const itemQty = parseFloat(itemQtyEl?.value || 0);
    const currentQty = parseFloat(input.value || 0);
    if (itemQty > 0 && currentQty !== itemQty) {
        const eid = entityIdEl.value;
        const msg = _L.allow_split_warn.replace('{qty}', itemQty);
        alert(msg);
        // Per UX rules: do NOT revert the value or make readonly - just warn
    }
}
function celerpTaxChange(sel) {
    const customInput = sel.parentElement.querySelector('[data-name="tax_rate_custom"]');
    if (!customInput) return;
    if (sel.value === '|custom') {
        customInput.style.display = 'inline-block';
        customInput.oninput = () => celerpUpdateTotals();
        customInput.onblur = () => celerpAutoSave();
    } else {
        customInput.style.display = 'none';
    }
    celerpUpdateTotals();
}
function _celerpTaxRate(row) {
    const sel = row.querySelector('[data-name="tax_select"]');
    if (!sel) return 0;
    if (sel.value === '|custom') {
        return parseFloat(row.querySelector('[data-name="tax_rate_custom"]')?.value || 0);
    }
    if (sel.value === '|stored') return parseFloat(sel.selectedOptions[0].dataset.rate || 0);
    return parseFloat(sel.value.split('|')[1]) || 0;  // "--" (|unset) charges nothing
}
function _celerpTaxedRate(row) {
    // The rate a line's tax charges on its whole amount: a tax code's rate on its share of the
    // amount (base_fraction), the stored taxes' own figure, else the rate itself.
    const opt = row.querySelector('[data-name="tax_select"]')?.selectedOptions[0];
    if (opt?.value === '|stored') return parseFloat(opt.dataset.taxedRate || 0);
    const rate = _celerpTaxRate(row);
    const tax = opt?.dataset.tax ? JSON.parse(opt.dataset.tax) : null;
    return tax && tax.base_fraction != null ? rate * tax.base_fraction : rate;
}
function _celerpTaxCode(row) {
    const sel = row.querySelector('[data-name="tax_select"]');
    if (!sel || sel.value === '|custom' || sel.value === '|0' || sel.value === '|stored') return '';
    return sel.value.split('|')[0];
}
function _celerpLineTaxes(row) {
    // The taxes a line row saves: null while its tax is still for the user to set ("--"), its
    // stored taxes while its tax choice is unchanged, else the picked company tax as the company
    // saved it (its option's data-tax), else a custom rate.
    if (row.querySelector('[data-name="tax_select"]')?.value === '|unset') return null;
    const rate = _celerpTaxRate(row);
    const picked = row.querySelector('[data-name="tax_select"]')?.selectedOptions[0]?.dataset.tax;
    const label = row.querySelector('[data-name="tax_label"]')?.value || '';
    return _celerpStoredTaxes(row, rate) || (picked ? [JSON.parse(picked)]
        : rate !== 0 ? [{code: '', rate: rate, amount: 0, order: 0, is_compound: false, label: label}] : []);
}
function _celerpStoredTaxes(row, rate) {
    // The line's stored taxes while its tax choice is unchanged, else null. Sending them
    // back as they are keeps every tax the user did not touch (code, label, order, compound).
    const sel = row.querySelector('[data-name="tax_select"]');
    const el = row.querySelector('[data-name="taxes_json"]');
    if (!sel || !el || sel.value !== sel.dataset.orig || rate !== parseFloat(sel.dataset.origRate)) return null;
    return JSON.parse(el.value);
}
function _celerpEditTaxLabel(key, rate, labelEl) {
    const currentText = labelEl.textContent.replace(/:$/, '').replace(/\\s*\\(\\d+(\\.\\d+)?%\\)$/, '');
    const input = document.createElement('input');
    input.type = 'text';
    input.value = currentText;
    input.className = 'cell-input cell-input--xs';
    input.style.width = '120px';
    input.style.display = 'inline';
    const commit = () => {
        const newLabel = input.value.trim() || 'Custom';
        // Update all matching line rows' hidden tax_label inputs
        document.querySelectorAll('#' + _CELERP_CFG.lineBodyId + ' tr').forEach(row => {
            const sel = row.querySelector('[data-name="tax_select"]');
            if (sel && sel.value === '|custom') {
                const rowRate = parseFloat(row.querySelector('[data-name="tax_rate_custom"]')?.value || 0);
                if (rowRate === rate) {
                    const lbl = row.querySelector('[data-name="tax_label"]');
                    if (lbl) lbl.value = newLabel;
                }
            }
        });
        celerpUpdateTotals();
        celerpAutoSave();
    };
    input.addEventListener('blur', commit);
    input.addEventListener('keydown', e => {
        if (e.key === 'Enter') { e.preventDefault(); input.blur(); }
        if (e.key === 'Escape') { e.preventDefault(); input.value = currentText; input.blur(); }
    });
    labelEl.textContent = '';
    labelEl.appendChild(input);
    input.focus();
    input.select();
}
function celerpAddLine() {
    _celerpHadLines = true;  // once a line exists, emptying the table later must persist
    const tpl = document.getElementById('line-row-tpl').content.cloneNode(true);
    const row = tpl.querySelector('tr') || tpl.children[0];
    const taxCell = row && row.querySelector('.col-tax');
    if (taxCell) _celerpApplyDefaultTaxes(taxCell);
    const tbody = document.getElementById(_CELERP_CFG.lineBodyId);
    tbody.appendChild(tpl);
    // Re-init comboboxes in the newly-added row (cloneNode bypasses htmx:afterSettle)
    const newRow = tbody.lastElementChild;
    if (newRow) newRow.querySelectorAll('.combobox-wrap').forEach(initCombobox);
    celerpUpdateTotals();
}
function celerpSyncQtyMeasure(qtyEl) {
    // Weight/piece-sold items: the quantity IS that measure, so editing qty keeps
    // the (locked) weight/pieces cell in sync.
    var m = qtyEl && qtyEl.dataset ? qtyEl.dataset.qtyMeasure : '';
    if (!m) return;
    var row = qtyEl.closest('tr');
    var target = row ? row.querySelector('[data-name="' + m + '"]') : null;
    if (target) target.value = qtyEl.value;
}
function celerpUpdateTotals() {
    // The figures below are the page's estimate until the lines save: keep the stored ones to put
    // back if the edit is abandoned, and mark the panel as an estimate.
    const _panel = _celerpTotalPanel();
    if (_panel && !_panel.classList.contains('total-panel--pending')) {
        window._celerpStoredMoney = _celerpMoneyOn(document);
        _panel.classList.add('total-panel--pending');
    }
    const _cur = _CELERP_CFG.currency;
    function _fmt(n) {
        try { return new Intl.NumberFormat('en-US', {style:'currency',currency:_cur}).format(n); }
        catch(e) { return _cur + ' ' + n.toLocaleString('en-US', {minimumFractionDigits:2}); }
    }
    let sub = 0;
    let grossSub = 0;
    let totalDiscount = 0;
    const taxByCode = {};
    const _incl = document.getElementById('doc-prices-include-tax')?.value === 'true';
    document.querySelectorAll('#' + _CELERP_CFG.lineBodyId + ' tr').forEach(row => {
        const qty = parseFloat(row.querySelector('[data-name="quantity"]')?.value || 0);
        const price = parseFloat(row.querySelector('[data-name="unit_price"]')?.value || 0);
        const discPct = parseFloat(row.querySelector('[data-name="discount_pct"]')?.value || 0);
        const gross = qty * price;
        const discAmt = gross * discPct / 100;
        const totalEl = row.querySelector('.line-total');
        // A total the user typed directly is the source of truth for THIS row (it back-calculated
        // the unit price). Never re-derive it - that is what made one line's edit drift another.
        // Only derived totals are auto-filled from qty x price x discount.
        let lineTot;
        if (totalEl && totalEl.dataset.userset === '1') {
            // A user-typed total is the final line amount; for the Gross/Discount/Net breakdown it
            // is its own gross with no separate discount, so the three lines always reconcile.
            lineTot = parseFloat(totalEl.value) || 0;
            grossSub += lineTot;
        } else {
            lineTot = gross - discAmt;
            grossSub += gross;
            totalDiscount += discAmt;
            if (totalEl && totalEl !== document.activeElement) totalEl.value = lineTot.toFixed(_CELERP_CDP);
        }
        sub += lineTot;
        const rate = _celerpTaxRate(row);
        if (rate !== 0) {
            const code = _celerpTaxCode(row);
            const key = code || ('custom_' + rate);
            const customLabel = row.querySelector('[data-name="tax_label"]')?.value || '';
            const sel = row.querySelector('[data-name="tax_select"]');
            // A line's stored taxes are already labelled with their rates.
            const label = code
                ? ((_CELERP_TAXES.find(t => t.name === code) || {}).name || code) + ' (' + rate + '%)'
                : sel.value === '|stored' ? sel.selectedOptions[0].text
                : (customLabel || 'Custom') + ' (' + rate + '%)';
            if (!taxByCode[key]) taxByCode[key] = {label, amount: 0, isCustom: !code, rate};
            // Prices that include tax hold it: the tax is the part of the line total it makes up.
            const taxed = _celerpTaxedRate(row);
            taxByCode[key].amount += _incl ? lineTot - lineTot / (1 + taxed / 100) : lineTot * taxed / 100;
        }
    });
    // Gross subtotal + discount breakdown (only when line discounts exist)
    const grossEl = document.getElementById('doc-gross-subtotal');
    const discEl = document.getElementById('doc-line-discount');
    if (totalDiscount > 0.005) {
        if (!grossEl) {
            // Insert gross subtotal + discount rows before the net subtotal
            const subEl = document.getElementById('doc-subtotal');
            if (subEl) {
                const subRow = subEl.closest('.total-row');
                if (subRow) {
                    const discRow = document.createElement('div');
                    discRow.className = 'total-row';
                    discRow.append(celerpNode('span', {class: 'total-label'}, _L.discount),
                                   celerpNode('span', {class: 'total-value', id: 'doc-line-discount'}, '-' + _fmt(totalDiscount)));
                    subRow.parentNode.insertBefore(discRow, subRow);
                    const grossRow = document.createElement('div');
                    grossRow.className = 'total-row';
                    grossRow.append(celerpNode('span', {class: 'total-label'}, _L.subtotal),
                                    celerpNode('span', {class: 'total-value', id: 'doc-gross-subtotal'}, _fmt(grossSub)));
                    discRow.parentNode.insertBefore(grossRow, discRow);
                    // Relabel net subtotal
                    const lbl = subRow.querySelector('.total-label');
                    if (lbl) lbl.textContent = _L.net_subtotal;
                }
            }
        } else {
            grossEl.textContent = _fmt(grossSub);
            if (discEl) discEl.textContent = '-' + _fmt(totalDiscount);
            // Ensure label says Net Subtotal
            const subEl = document.getElementById('doc-subtotal');
            if (subEl) {
                const lbl = subEl.closest('.total-row')?.querySelector('.total-label');
                if (lbl) lbl.textContent = _L.net_subtotal;
            }
        }
    } else {
        // Remove gross/discount rows if no discount
        if (grossEl) grossEl.closest('.total-row')?.remove();
        if (discEl) discEl.closest('.total-row')?.remove();
        const subEl = document.getElementById('doc-subtotal');
        if (subEl) {
            const lbl = subEl.closest('.total-row')?.querySelector('.total-label');
            if (lbl) lbl.textContent = _L.subtotal;
        }
    }
    const subEl = document.getElementById('doc-subtotal');
    if (subEl) subEl.textContent = _fmt(sub);
    // Header (whole-document) discount: reduce the taxable base and scale every tax line by the same
    // ratio, so the rows/discount/total always reconcile and a discount survives line edits.
    const _hd = _celerpHeaderDiscount(sub);          // amount / taxable / ratio
    _celerpRenderHeaderDiscount(_hd.amount);
    // Update per-code tax rows
    const taxContainer = document.getElementById('doc-tax-rows');
    if (taxContainer) {
        taxContainer.replaceChildren();
        let totalTax = 0;
        Object.entries(taxByCode).forEach(([key, t]) => {
            const amt = t.amount * _hd.ratio;
            totalTax += amt;
            const row = document.createElement('div');
            row.className = 'total-row';
            if (t.isCustom) {
                const lbl = document.createElement('span');
                lbl.className = 'total-label total-label--editable';
                lbl.textContent = t.label + ':';
                lbl.title = _L.double_click_rename;
                lbl.style.cursor = 'pointer';
                lbl.addEventListener('dblclick', () => _celerpEditTaxLabel(key, t.rate, lbl));
                const val = document.createElement('span');
                val.className = 'total-value';
                val.textContent = _fmt(amt);
                row.appendChild(lbl);
                row.appendChild(val);
            } else {
                row.append(celerpNode('span', {'class': 'total-label'}, [t.label + ':']),
                           celerpNode('span', {'class': 'total-value'}, [_fmt(amt)]));
            }
            taxContainer.appendChild(row);
        });
        const totEl = document.getElementById('doc-total');
        // Included taxes are already in the prices: the subtotal is net of them, the total is not raised.
        if (_incl && subEl) subEl.textContent = _fmt(sub - totalTax);
        if (totEl) totEl.textContent = _fmt(_hd.taxable + (_incl ? 0 : totalTax) + _celerpStoredTax() + _CELERP_SHIPPING);
    } else {
        const totEl = document.getElementById('doc-total');
        if (totEl) totEl.textContent = _fmt(_hd.taxable + _celerpStoredTax() + _CELERP_SHIPPING);
    }
    _celerpMirrorStrip();
}
/* The summary strip repeats figures of the totals panel (data-mirror names the panel figure) and
   a stock list's line count (line-count: the rows the page shows plus the lines on other pages):
   each redraw of the panel or the lines redraws them. */
function _celerpMirrorStrip() {
    document.querySelectorAll('[data-mirror]').forEach(el => {
        if (el.dataset.mirror === 'line-count') {
            const rows = document.querySelectorAll('#' + _CELERP_CFG.lineBodyId + ' tr');
            el.textContent = String(Number(el.dataset.offPage || 0) + Array.from(rows).filter(_celerpRowHasContent).length);
            return;
        }
        const src = document.getElementById(el.dataset.mirror);
        if (src) el.textContent = src.textContent;
    });
}
// Document-level taxes keep the amounts the server last computed (#doc-stored-tax-rows); the
// page never recomputes them: each line save, and each install of the stored lines, swaps in the
// server's rows (_celerpShowStoredMoney).
function _celerpStoredTax() {
    let sum = 0;
    document.querySelectorAll('#doc-stored-tax-rows [data-amount]').forEach(r => {
        sum += parseFloat(r.dataset.amount) || 0;
    });
    return sum;
}
function _celerpDocTaxed() {
    // Whether the draft charges a tax as a whole: a document tax not removed on this page.
    const st = document.getElementById('doc-taxes-state');
    return !!st && JSON.parse(st.value || '[]').some(tax => tax != null);
}
function _celerpLineTaxesKey(row) {
    // What a row's taxes charge, as line_tax_key (celerp/tax_regimes.py) compares them; 'null'
    // for a line whose tax is still to be set.
    const taxes = _celerpLineTaxes(row);
    return taxes === null ? 'null' : JSON.stringify(taxes.map(x => [x.code ?? null, +x.rate || 0, +x.order || 0,
                                                                   !!x.is_compound, x.label || '']));
}
function _celerpApplyDefaultTaxes(cell) {
    // A new line's taxes, by default_line_taxes' rule (celerp/tax_regimes.py) on the page as it
    // stands: the cell comes with the company defaults; while the draft charges a tax as a whole,
    // the line takes instead the taxes the other lines all carry, copied whole but for the amount
    // and base the server computes for the new line, or "--" for the
    // user to set when they differ, are themselves still to be set, or there are none.
    const sel = cell.querySelector('[data-name="tax_select"]');
    if (!sel) return;
    if (_celerpDocTaxed()) {
        const own = cell.closest('tr');
        const lines = [...document.querySelectorAll('#' + _CELERP_CFG.lineBodyId + ' tr')]
            .filter(r => r !== own && _celerpRowHasContent(r));
        let json = cell.querySelector('[data-name="taxes_json"]');
        if (!json) {
            json = document.createElement('input');
            json.type = 'hidden';
            json.dataset.name = 'taxes_json';
            sel.parentElement.appendChild(json);
        }
        const keys = new Set(lines.map(_celerpLineTaxesKey));
        if (keys.size !== 1 || keys.has('null')) {
            const unset = sel.querySelector('option[value="|unset"]');
            unset.hidden = false;
            sel.value = '|unset';
            sel.title = unset.title;
            json.value = '[]';
        } else {
            const taxes = _celerpLineTaxes(lines[0]).map(x => ({...x, amount: 0, base: null}));
            json.value = JSON.stringify(taxes);
            if (!taxes.length) {
                sel.value = '|0';
            } else {
                let opt = sel.querySelector('option[value="|stored"]');
                if (!opt) {
                    opt = document.createElement('option');
                    opt.value = '|stored';
                    sel.insertBefore(opt, sel.options[2]);
                }
                opt.textContent = lines[0].querySelector('[data-name="tax_select"]').selectedOptions[0].text;
                opt.dataset.rate = String(_celerpTaxRate(lines[0]));
                sel.value = '|stored';
            }
        }
        // The copy is what the line holds, so a save sends it as it is (_celerpStoredTaxes).
        sel.dataset.orig = sel.value;
        sel.dataset.origRate = String(_celerpTaxRate(cell));
    }
    celerpTaxChange(sel);
}
function celerpRemoveDocTax(i) {
    const st = document.getElementById('doc-taxes-state');
    if (!st) return;
    // The slot is emptied, not spliced, so the other rows keep their indices until the save
    // brings the server's rows back.
    const taxes = JSON.parse(st.value || '[]');
    taxes[i] = null;
    st.value = JSON.stringify(taxes);
    document.querySelector('#doc-stored-tax-rows [data-doc-tax-index="' + i + '"]')?.remove();
    celerpUpdateTotals();
    celerpAutoSave();
}
// Header-discount helpers. State lives in hidden inputs (#doc-discount-value/#doc-discount-type),
// seeded from the doc and edited via the pencil popover next to the Total.
function _celerpHeaderDiscount(sub) {
    const vEl = document.getElementById('doc-discount-value');
    const tEl = document.getElementById('doc-discount-type');
    let v = vEl ? parseFloat(vEl.value || 0) : 0;
    if (isNaN(v) || v < 0) v = 0;
    const type = tEl ? tEl.value : 'flat';
    let amount = v > 0 ? (type === 'percentage' ? sub * v / 100 : Math.min(v, sub)) : 0;
    if (amount < 0) amount = 0;
    const taxable = sub - amount;
    const ratio = (sub > 0 && amount > 0.005) ? taxable / sub : 1;
    return {amount, taxable, ratio, value: v, type};
}
function _celerpRenderHeaderDiscount(amount) {
    const tEl = document.getElementById('doc-discount-type');
    const vEl = document.getElementById('doc-discount-value');
    let row = document.getElementById('doc-header-discount-row');
    if (amount > 0.005) {
        const _cur2 = _CELERP_CFG.currency;
        function _f(n) { try { return new Intl.NumberFormat('en-US', {style:'currency',currency:_cur2}).format(n); } catch(e) { return _cur2 + ' ' + n.toFixed(2); } }
        const v = vEl ? parseFloat(vEl.value || 0) : 0;
        const isPct = tEl && tEl.value === 'percentage';
        const label = _L.discount_word + (isPct && v ? ' (' + (+v) + '%)' : '');
        if (!row) {
            row = document.createElement('div');
            row.className = 'total-row';
            row.id = 'doc-header-discount-row';
            const tax = document.getElementById('doc-tax-rows');
            if (tax && tax.parentNode) tax.parentNode.insertBefore(row, tax);
        }
        row.replaceChildren(celerpNode('span', {class: 'total-label'}, label + ':'),
                            celerpNode('span', {class: 'total-value', id: 'doc-header-discount'}, '-' + _f(amount)));
    } else if (row) {
        row.remove();
    }
}
function celerpCloseDiscount() {
    const pop = document.getElementById('discount-popover');
    if (pop) pop.classList.remove('disc-popover--open');
}
function celerpOpenDiscount() {
    const pop = document.getElementById('discount-popover');
    if (!pop) return;
    // Seed the popover from current state and reflect the active type on the toggle.
    const vEl = document.getElementById('doc-discount-value');
    const tEl = document.getElementById('doc-discount-type');
    const input = document.getElementById('disc-pop-value');
    if (input && vEl) input.value = vEl.value || '';
    // Editing an existing discount keeps its type; a brand-new discount defaults to % (the common
    // case), so an accidental Apply can't silently set a flat $0.
    const _hasExisting = vEl && parseFloat(vEl.value || 0) > 0;
    celerpDiscType((_hasExisting && tEl && tEl.value) ? tEl.value : 'percentage');
    // Nothing to remove yet -> the secondary button just cancels.
    const rmBtn = document.getElementById('disc-remove-btn');
    if (rmBtn) rmBtn.textContent = _hasExisting ? _CELERP_CFG.removeLabel : _CELERP_CFG.cancelLabel;
    const willOpen = !pop.classList.contains('disc-popover--open');
    pop.classList.toggle('disc-popover--open', willOpen);
    if (willOpen && input) { input.focus(); input.select(); }
}
function celerpDiscType(type) {
    const tEl = document.getElementById('doc-discount-type');
    if (tEl) tEl.value = type;
    const pct = document.getElementById('disc-type-pct');
    const flat = document.getElementById('disc-type-flat');
    if (pct) pct.classList.toggle('disc-type-btn--on', type === 'percentage');
    if (flat) flat.classList.toggle('disc-type-btn--on', type !== 'percentage');
}
function celerpApplyDiscount() {
    const input = document.getElementById('disc-pop-value');
    const tEl = document.getElementById('doc-discount-type');
    const vEl = document.getElementById('doc-discount-value');
    let v = input ? parseFloat(input.value || 0) : 0;
    if (isNaN(v) || v < 0) v = 0;
    if (vEl) vEl.value = v ? String(v) : '';
    // type already set on the hidden input by celerpDiscType
    if (tEl && !tEl.value) tEl.value = 'flat';
    celerpUpdateTotals();
    celerpAutoSave();
    celerpCloseDiscount();
}
function celerpRemoveDiscount() {
    // Acts as Cancel when no discount is set (pure close, no save); removes it otherwise.
    const vEl = document.getElementById('doc-discount-value');
    if (vEl && parseFloat(vEl.value || 0) > 0) {
        vEl.value = '';
        celerpUpdateTotals();
        celerpAutoSave();
    }
    celerpCloseDiscount();
}
// Dismiss the discount popover on an outside click (not on the popover or the pencil).
document.addEventListener('click', function(e) {
    const pop = document.getElementById('discount-popover');
    if (!pop || !pop.classList.contains('disc-popover--open')) return;
    if (pop.contains(e.target) || (e.target.closest && e.target.closest('.btn-disc-edit'))) return;
    pop.classList.remove('disc-popover--open');
});
function _celerpReadQuantity(row) {
    // Read a line's quantity, failing closed: a missing, blank, or non-finite
    // (NaN/Infinity) value returns null so the caller can abort the whole save
    // rather than silently coerce it. A numeric 0 is a real value and is kept.
    const el = row.querySelector('[data-name="quantity"]');
    const raw = el ? el.value : null;
    if (raw == null || String(raw).trim() === '') return null;
    const n = Number(raw);
    return Number.isFinite(n) ? n : null;
}
function _celerpNewLineId() {
    // A random UUID v4 from crypto.getRandomValues, which (unlike crypto.randomUUID)
    // also works when the app is opened over plain HTTP on a local network.
    const b = new Uint8Array(16);
    crypto.getRandomValues(b);
    b[6] = (b[6] & 0x0f) | 0x40;
    b[8] = (b[8] & 0x3f) | 0x80;
    const h = Array.from(b, x => x.toString(16).padStart(2, '0')).join('');
    return h.slice(0, 8) + '-' + h.slice(8, 12) + '-' + h.slice(12, 16) + '-' + h.slice(16, 20) + '-' + h.slice(20);
}
function _celerpRowLineId(row) {
    // The row's stable line id: kept from the stored line, or minted once for a new row
    // and written back so every later save sends the same id.
    const el = row.querySelector('[data-name="line_id"]');
    if (!el) return undefined;
    if (!el.value) el.value = _celerpNewLineId();
    return el.value;
}
function _celerpSetRowLineId(row, id) {
    // The id the server saved the row's line under, on its hidden field and its checkbox,
    // so a line action right after the save names the line.
    const el = row.querySelector('[data-name="line_id"]');
    if (el) el.value = id || '';
    const cb = row.querySelector('.li-select');
    if (cb) cb.setAttribute('data-line-id', id || '');
}
function _celerpRowHasContent(row) {
    // A row is a line worth saving once it names something or carries a price.
    const val = name => row.querySelector(`[data-name="${name}"]`)?.value;
    return !!(val('description') || val('sku') || parseFloat(val('unit_price') || 0)
              || val('entity_id') || val('barcode'));
}
function _celerpCollectLines() {
    // Returns the serialized lines, or null when a meaningful row carries an
    // invalid quantity - the caller aborts the whole save and sends nothing.
    const lines = [];
    const rows = document.querySelectorAll('#' + _CELERP_CFG.lineBodyId + ' tr');
    for (const row of rows) {
        const desc = row.querySelector('[data-name="description"]')?.value;
        const sku = row.querySelector('[data-name="sku"]')?.value;
        const qty = _celerpReadQuantity(row);
        const unitEl = row.querySelector('[data-name="unit"]'); const unit = unitEl ? (unitEl.value || unitEl.dataset.unit || '').trim() : '';
        const priceText = (row.querySelector('[data-name="unit_price"]')?.value || '').trim();
        const price = parseFloat(priceText || 0);
        const discPct = parseFloat(row.querySelector('[data-name="discount_pct"]')?.value || 0);
        const rate = _celerpTaxRate(row);
        const hsCode = row.querySelector('[data-name="hs_code"]')?.value || null;
        const countryOfOrigin = row.querySelector('[data-name="country_of_origin"]')?.value || null;
        const entityId = row.querySelector('[data-name="entity_id"]')?.value || null;
        const categoryEl = row.querySelector('[data-name="category"]');
        const category = categoryEl ? (categoryEl.tagName === 'SELECT' ? (categoryEl.value || null) : (categoryEl.value || categoryEl.textContent || '').trim() || null) : null;
        const receiveAsEl = row.querySelector('[data-name="receive_as"]');
        const receiveAs = receiveAsEl ? (receiveAsEl.value || receiveAsEl.textContent || '').trim().toLowerCase() || null : null;
        const accountCode = row.querySelector('[data-name="account_code"]')?.value || null;
        const fundEl = row.querySelector('[data-name="fund_id"]');
        const allowSplitting = row.querySelector('[data-name="allow_splitting"]')?.value === '1';
        const barcode = row.querySelector('[data-name="barcode"]')?.value || null;
        // A row drawn from a memo shows its lot's measures but never sends them: the draw owns them.
        const drawn = row.dataset.drawn === '1';
        const piecesEl = drawn ? null : row.querySelector('[data-name="pieces"]');
        const pieces = piecesEl && piecesEl.value !== '' ? parseFloat(piecesEl.value) : null;
        const carried = {};
        for (const el of row.querySelectorAll('input[data-carry]')) {
            const value = JSON.parse(el.value);
            if (value !== null) carried[el.dataset.carry] = value;
        }
        const weightEl = drawn ? null : row.querySelector('[data-name="weight"]');
        const weight = weightEl && weightEl.value !== '' ? parseFloat(weightEl.value) : null;
        if (_celerpRowHasContent(row)) {
            // A meaningful row with no usable quantity fails the whole save closed:
            // surface the error on the save-status element and send nothing, rather
            // than coerce a blank/NaN quantity to 1 and persist corrupt data.
            if (qty === null) {
                _celerpSaveRefused(_L.invalid_qty);
                return null;
            }
            const lineTotalEl = row.querySelector('.line-total');
            const discounted = lineTotalEl ? (parseFloat(lineTotalEl.value) || 0) : qty * price * (1 - discPct / 100);
            lines.push({line_id: _celerpRowLineId(row), description: desc || '', sku: sku || '', quantity: qty, unit,
                         // The price as typed: the server reads it from its text, never a float's neighbour.
                         unit_price: priceText !== '' && !isNaN(Number(priceText)) ? priceText : price, discount_pct: discPct, tax_rate: rate, taxes: _celerpLineTaxes(row),
                         line_total: discounted, hs_code: hsCode || undefined,
                         country_of_origin: countryOfOrigin || undefined,
                         entity_id: entityId || undefined,
                         ...(barcode ? {barcode} : {}),
                         ...(category ? {category} : {}),
                         ...(receiveAs ? {receive_as: receiveAs} : {}),
                         ...(accountCode ? {account_code: accountCode} : {}),
                         ...(fundEl ? {fund_id: fundEl.value || null} : {}),
                         ...(pieces !== null ? {pieces} : {}),
                         ...(weight !== null ? {weight} : {}),
                         ...carried,
                         allow_splitting: allowSplitting});
        }
    }
    return lines;
}
/* Install a fresh #line-body tbody in place and, ONLY on a successful install, advance the tracked
   optimistic-lock version. An empty `html` pulls the tbody from a background page fetch. Returns
   true iff the rows were installed - callers hold position when it returns false rather than let
   a submission run against stale rows. */
async function _celerpFetchLineBody() {
    // The page being viewed, not location.href: in-place paging never changes the URL.
    const page = await celerpFetch(_CELERP_BASE + _CELERP_EID + '?offset=' + _CELERP_LINE_OFFSET
        + '&limit=' + _CELERP_LINE_LIMIT);
    const doc = new DOMParser().parseFromString(await page.text(), 'text/html');
    return doc.getElementById(_CELERP_CFG.lineBodyId);
}
/* The lines the last scan run added or raised keep the scanned highlight, through any re-render of
   the rows, until the next run replaces them. Rows stay in their stored order; after a scan the
   first highlighted row is scrolled into view. */
window._celerpScannedLines = window._celerpScannedLines || [];
function _celerpMarkScanned(scroll) {
    const tbody = document.getElementById(_CELERP_CFG.lineBodyId);
    if (!tbody) return;
    let first = null;
    tbody.querySelectorAll('tr').forEach(function(row) {
        const ref = row.querySelector('[data-name="line_id"], [data-line-id]');
        const id = ref ? (ref.dataset.lineId || ref.value || '') : '';
        const on = !!id && window._celerpScannedLines.indexOf(id) >= 0;
        row.classList.toggle('data-row--scanned', on);
        if (on && !first) first = row;
    });
    if (scroll && first) first.scrollIntoView({block: 'nearest'});
}
/* The money the server stored (tax rows, subtotal, discount, total, outstanding), put in place of
   the page's estimate. Every successful save and every path that installs stored lines takes the
   stored money with them, so the figures beside the lines always belong to them and only an
   estimate is ever marked as one. */
function _celerpTotalPanel() {
    const totEl = document.getElementById('doc-total');
    return totEl ? totEl.closest('.total-panel') : null;
}
function _celerpMoneyOn(root) {
    const html = id => { const el = root.getElementById(id); return el ? el.outerHTML : null; };
    const text = id => { const el = root.getElementById(id); return el ? el.textContent : null; };
    return {tax_rows_html: html('doc-tax-rows'), stored_tax_rows_html: html('doc-stored-tax-rows'),
             discount_row_html: html('doc-header-discount-row') || '',
             subtotal: text('doc-subtotal'), total: text('doc-total'), outstanding: text('doc-outstanding')};
}
function _celerpShowStoredMoney(money) {
    ['doc-tax-rows', 'doc-stored-tax-rows'].forEach(id => {
        const el = document.getElementById(id);
        const html = money[id === 'doc-tax-rows' ? 'tax_rows_html' : 'stored_tax_rows_html'];
        if (el && html != null) el.replaceWith(celerpFragment(html));
    });
    // The discount row is the server's too: the page's estimate drops it where the discount is
    // not edited on the page (a list), and only the stored row can put it back.
    const discRow = document.getElementById('doc-header-discount-row');
    if (money.discount_row_html != null) {
        if (discRow) discRow.replaceWith(celerpFragment(money.discount_row_html));
        else if (money.discount_row_html) {
            const tax = document.getElementById('doc-tax-rows');
            if (tax) tax.before(celerpFragment(money.discount_row_html));
        }
    }
    [['doc-subtotal', 'subtotal'], ['doc-total', 'total'],
     ['doc-outstanding', 'outstanding']].forEach(([id, key]) => {
        const el = document.getElementById(id);
        if (el && money[key]) el.textContent = money[key];
    });
    _celerpMirrorStrip();
    const panel = _celerpTotalPanel();
    if (panel) panel.classList.remove('total-panel--pending');
    window._celerpStoredMoney = money;
}
async function _celerpInstallLineBody(html, version) {
    let page = null;
    const revision = window._celerpLineRevision;
    if (!html) {
        const fresh = await _celerpFetchLineBody();
        html = fresh ? fresh.outerHTML : '';
        page = fresh ? fresh.ownerDocument : null;
    }
    const tbody = document.getElementById(_CELERP_CFG.lineBodyId);
    if (!tbody || !html) return false;
    // Swapping the rows out removes a focused field, and its blur would save the rows being
    // replaced. Leave the field first without saving: the installed rows are the stored ones.
    if (tbody.contains(document.activeElement)) _celerpQuietBlur(document.activeElement);
    tbody.replaceWith(celerpFragment(html));
    const swapped = document.getElementById(_CELERP_CFG.lineBodyId);
    htmx.process(swapped);
    swapped.querySelectorAll('.combobox-wrap').forEach(initCombobox);
    _celerpMarkStoredRows();
    // The installed rows are the stored window now, so the next save replaces exactly them.
    if (swapped.dataset.lineCount != null) _CELERP_ORIGINAL_COUNT = Number(swapped.dataset.lineCount);
    celerpUpdateTotals();
    // An edit made while the page was fetched (a document tax removed) stays: its own save
    // brings the server's figures.
    if (page && revision === window._celerpLineRevision) _celerpShowStoredMoney(_celerpMoneyOn(page));
    _celerpMarkScanned(false);
    _celerpHadLines = true;
    if (version != null) _celerpEntityVersion = version;
    return true;
}
""" + ("""/* A reserved line's badge says how much it holds against its quantity, so a saved quantity
   can change it. After a save, put each reserved row's stored status cell in place, leaving
   the rest of the rows (and any field being edited) alone. Only the latest save's refresh
   lands. (Status-column pages only.) */
window._celerpHeldRefresh = window._celerpHeldRefresh || 0;
async function _celerpRefreshHeldBadges() {
    const tbody = document.getElementById(_CELERP_CFG.lineBodyId);
    if (!tbody || !tbody.querySelector('.col-item-status .badge--reserved')) return;
    const seq = ++window._celerpHeldRefresh;
    const fresh = await _celerpFetchLineBody();
    if (!fresh || seq !== window._celerpHeldRefresh) return;
    const stored = {};
    fresh.querySelectorAll('tr').forEach(function(row) {
        const id = row.querySelector('[data-name="line_id"]');
        const cell = row.querySelector('.col-item-status');
        if (id && id.value && cell) stored[id.value] = cell;
    });
    tbody.querySelectorAll('tr').forEach(function(row) {
        const id = row.querySelector('[data-name="line_id"]');
        const cell = row.querySelector('.col-item-status');
        const now = id && stored[id.value];
        if (cell && now) cell.replaceWith(document.importNode(now, true));
    });
}
""" if _draft_show_item_status else "") + """async function _celerpPersistOnce() {
    if (!window._CELERP_CAN_EDIT_LINES) return true;
    const revision = window._celerpLineRevision;
    const lines = _celerpCollectLines();
    // The rows the collector sent, in its order, so the saved line ids land on them.
    const savedRows = Array.from(document.querySelectorAll('#' + _CELERP_CFG.lineBodyId + ' tr')).filter(_celerpRowHasContent);
    // A null return means the collector aborted on an invalid quantity and has
    // already shown the error: send no request and report the save as failed so
    // callers that gate on a clean save hold position.
    if (lines === null) return false;
    // Persist even when empty if the doc had lines - deleting the last line must stick.
    // Skip only a blank doc that never had any lines (avoids a spurious empty save).
    // Return value: true when nothing needed saving or the save succeeded, false when a
    // save was attempted and failed, so callers that gate on a clean save (page navigation)
    // can hold position instead of discarding unsaved rows.
    if (!lines.length && !_celerpHadLines) {
        window._celerpSavedLineRevision = Math.max(window._celerpSavedLineRevision, revision);
        return true;
    }
    const hd = _celerpHeaderDiscount(lines.reduce((s, l) => s + l.line_total, 0));
    // What each row holds as sent, so the rows this save writes count as unchanged after it.
    const sentAs = savedRows.map(_celerpRowSignature);
    // A list keeps the stored line of a row sent as unchanged: the page shows only some of a
    // line's fields, so a row rebuilt from it would drop or reset the rest. A document save
    // replaces every line.
    const sent = _CELERP_BASE === '/lists/'
        ? lines.map((l, i) => _celerpRowUnchanged(savedRows[i]) ? {line_id: l.line_id, unchanged: true} : l)
        : lines;
    const statusEl = document.getElementById('save-status');
    const _docTaxesState = document.getElementById('doc-taxes-state');
    // Send the current page's rows, the stored offset they occupy, and the length of the
    // stored window this page loaded. The server REPLACES positions [offset, offset+original_count)
    // with the submitted rows (a shorter page truncates deleted rows, a longer one inserts) and
    // recomputes totals from the full merged array, so off-page rows are never touched by a page save.
    const resp = await celerpFetch(_CELERP_BASE + _CELERP_EID + '/lines', {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify(Object.assign({line_items: sent, offset: _CELERP_LINE_OFFSET,
            original_count: _CELERP_ORIGINAL_COUNT,
            discount: hd.value > 0 ? document.getElementById('doc-discount-value').value.trim() : 0, discount_type: hd.type,
            expected_version: _celerpEntityVersion},
            _docTaxesState ? {doc_taxes: JSON.parse(_docTaxesState.value || '[]').filter(x => x !== null)} : {}))
    });
    if (resp.ok) {
        // A newer edit may have happened while this request was in flight. Only
        // acknowledge the revision serialized by this request; the newer one stays dirty.
        window._celerpSavedLineRevision = Math.max(window._celerpSavedLineRevision, revision);
        // Advance the cached version to the one this save produced, so the tab's next
        // autosave/reprice pins the state it just wrote.
        let savedNotice = '';
        // Rows added or typed in while the request was in flight (they save when the field is
        // left) are not in the server's money, so the page's estimate for them stays.
        const rowsAsSent = _celerpRowsAsSent(savedRows, sentAs);
        try {
            const data = await resp.json();
            if (data && data.fund_notice) savedNotice = data.fund_notice;
            if (data && data.version != null) _celerpEntityVersion = data.version;
            if (data && Array.isArray(data.line_ids) && data.line_ids.length === savedRows.length)
                savedRows.forEach((row, i) => _celerpSetRowLineId(row, data.line_ids[i]));
            savedRows.forEach((row, i) => { row.dataset.storedAs = sentAs[i]; });
            // The server's money for what was just saved, unless a newer edit is already pending
            // (its own save brings fresher figures). Rows changed since the request keep the
            // estimate, with the stored money kept to put back if that change is abandoned.
            if (data && data.money && revision === window._celerpLineRevision) {
                if (rowsAsSent) _celerpShowStoredMoney(data.money);
                else window._celerpStoredMoney = data.money;
            }
        } catch (_e) {}
        // The rows just written become this page's stored window, so a follow-up save
        // in the same view replaces the new window length, not the original one.
        _CELERP_ORIGINAL_COUNT = lines.length;
        // After a line save, status-column drafts put each reserved row's stored badge back.
        if (_CELERP_CFG.showItemStatus) _celerpRefreshHeldBadges().catch(function() {});
        // Changed amounts cleared fund choices on lines from outside: the notice stays beside
        // the cells until the next save, so it cannot be missed.
        if (savedNotice) {
            statusEl.textContent = savedNotice;
            statusEl.style.color = 'var(--c-amber-dark)';
            return true;
        }
        _celerpShowStatus(statusEl, 'check', '', _L.saved);
        statusEl.style.color = '';
        setTimeout(() => { statusEl.textContent = ''; }, 1500);
        return true;
    } else {
        window._celerpLineSaveFailures += 1;
        // A stale-version 409 carries {code: 'stale_version', error: <reload prompt>}; every
        // other failure carries {error}. Both surface the server's message (no client-side
        // English matching), so the same display path handles them.
        let msg = _L.save_failed;
        let conflicts = null;
        let stale = false;
        try {
            const e = await resp.json();
            if (e && e.error) msg = e.error;
            if (e && e.reserved_conflicts) conflicts = e.reserved_conflicts;
            if (e && e.code === 'stale_version') stale = true;
        } catch (_e) {}
        if (conflicts && conflicts.length) {
            statusEl.textContent = '';
            _celerpShowReservedConflicts(conflicts);
        } else if (stale) {
            // Another save landed first, so this tab's rows are stale. The message offers the
            // only safe way back to a consistent state - Try again opens the latest before
            // editing again - rather than a dead-end error. Nothing was written.
            _celerpSaveRefused(msg);
        } else {
            // Nothing was written: put the stored lines back in place so the table matches
            // what is saved, and say why.
            _celerpSaveRefused(msg);
            window._celerpSavedLineRevision = window._celerpLineRevision;
            await _celerpInstallLineBody('', null);
        }
        return false;
    }
}
function _celerpPersist() {
    // Direct persistence callers mutate the rendered line state before saving.
    // Incrementing here is intentionally harmless when autosave already marked it.
    window._celerpLineRevision += 1;
    return _celerpMutate(_celerpPersistOnce);
}
/* A row is unchanged while every field it shows holds what it held when its stored line was
   drawn or last saved. Carried values are left out: the page never edits them (a write-off
   cell saves its own entry and refreshes them). */
function _celerpRowSignature(row) {
    return JSON.stringify(Array.from(row.querySelectorAll('input, select, textarea, [data-name]'))
        .filter(el => !el.matches('[data-carry]'))
        .map(el => 'value' in el ? el.value : el.textContent));
}
function _celerpRowsAsSent(savedRows, sentAs) {
    // The rows a save sent are still the page's rows with content, each holding what it sent.
    const rows = Array.from(document.querySelectorAll('#' + _CELERP_CFG.lineBodyId + ' tr')).filter(_celerpRowHasContent);
    return rows.length === savedRows.length
        && rows.every((row, i) => row === savedRows[i] && _celerpRowSignature(row) === sentAs[i]);
}
function _celerpRowUnchanged(row) {
    return row.dataset.storedAs != null && row.dataset.storedAs === _celerpRowSignature(row);
}
function _celerpMarkStoredRows() {
    // Rows drawn from stored lines (they carry the line's id) start unchanged.
    document.querySelectorAll('#' + _CELERP_CFG.lineBodyId + ' tr').forEach(row => {
        if (row.querySelector('[data-name="line_id"]')?.value) row.dataset.storedAs = _celerpRowSignature(row);
    });
}
_celerpMarkStoredRows();
/* Click-to-edit line cells (a write-off's quantity out, account and comment) save on their own
   PATCH, outside the line rows' save. Each such save, from the blur that starts it until its
   answer, is held here, so an action on the lines can wait for it. */
window._celerpLineCellSaves = window._celerpLineCellSaves || new Map();
if (!window._celerpLineCellsBound) {
    window._celerpLineCellsBound = true;
    const lineCell = (el) => (el instanceof Element && el.matches('[hx-patch]') && el.closest('#' + _CELERP_CFG.lineBodyId)) ? el : null;
    const track = (el, sent) => {
        if (window._celerpLineCellSaves.has(el)) return;
        const saved = new Promise((resolve) => {
            el.addEventListener('htmx:beforeRequest', () => { sent = true; });
            // A refusal answers 200 with the editor and its reason (marked data-cell-unsaved) in
            // place, and says so as every save refusal does. The redrawn editor keeps this one's
            // opening value, so leaving it as refused saves it again rather than restoring the
            // stored value over the reason.
            el.addEventListener('htmx:afterRequest', (e) => {
                const body = document.getElementById(_CELERP_CFG.lineBodyId);
                const answer = celerpFragment((e.detail.xhr && e.detail.xhr.responseText) || '');
                const reason = answer.querySelector('[data-cell-unsaved]');
                if (reason) _celerpSaveRefused(reason.textContent);
                const again = reason && el._v !== undefined && body
                    && body.querySelector('[hx-patch="' + CSS.escape(el.getAttribute('hx-patch')) + '"]');
                if (again) again._v = el._v;
                resolve();
            }, {once: true});
            el.addEventListener('htmx:beforeCleanupElement', () => { if (!sent) resolve(); });
        });
        window._celerpLineCellSaves.set(el, saved);
        saved.then(() => window._celerpLineCellSaves.delete(el));
    };
    // The blur save fires after a short delay: hold it from the blur, mirroring its trigger.
    document.addEventListener('focusout', (e) => {
        const el = lineCell(e.target);
        if (el && !el._escaping && el._v !== undefined && el.value !== el._v) track(el, false);
    }, true);
    document.addEventListener('htmx:beforeRequest', (e) => {
        const el = lineCell(e.target);
        if (el) track(el, true);
    }, true);
}
function _celerpLineCellsSaved() {
    return Promise.all(window._celerpLineCellSaves.values());
}
/* A line cell edit the page holds that is not stored: a line cell save still on its way, an open
   line cell editor whose value differs from the one it opened with, or the reason a line cell save
   stored nothing (data-cell-unsaved, which only that save's answer carries). */
function _celerpLineCellsUnsaved() {
    const body = document.getElementById(_CELERP_CFG.lineBodyId);
    const cells = body ? [...body.querySelectorAll('[hx-patch]')] : [];
    return window._celerpLineCellSaves.size > 0
        || cells.some((el) => el._v !== undefined && el.value !== el._v)
        || !!(body && body.querySelector('[data-cell-unsaved]'));
}
/* Any line edit the page holds that is not stored: rows changed since their last save, or a line
   cell edit above. */
function _celerpLinesUnsaved() {
    return _celerpLinesDirty() || _celerpLineCellsUnsaved();
}
/* An action that runs on the stored lines (persist_then_post): stop the click or submit, ask its question first, wait for
   line cell saves on their way, then save the lines with the page's version, so a page changed
   elsewhere is refused with the server's own message. It is posted only when all of it is
   stored: a rows save that fails or is refused, one already on its way included, shows its own
   message, and a line edit still unsaved (a line cell save that failed or was refused leaves
   its edit or its error showing) says the lines are unsaved; nothing is sent. */
/* A draft write-off removes each line's quantity to its account; a line with no quantity is
   skipped. A line with a quantity and no account is marked on the line, and nothing is asked or
   sent. (A list with no quantity at all is refused by the write-off itself, with its reason.) */
async function _celerpWriteoffLinesReady() {
    const body = document.getElementById(_CELERP_CFG.lineBodyId);
    if (!body || !body.closest('.doc-lines--writeoff')) return true;
    await _celerpLineCellsSaved();
    const carried = (row, k) => {
        const el = row.querySelector('input[data-carry="' + k + '"]');
        try { return el ? JSON.parse(el.value) : null; } catch (e) { return null; }
    };
    let ready = true;
    body.querySelectorAll('tr').forEach(row => {
        const cell = row.querySelector('td.col-account');
        if (!cell || !row.querySelector('input[data-carry]')) return;
        const missing = carried(row, 'qty_out') > 0 && !carried(row, 'account');
        cell.classList.toggle('cell--alert', missing);
        if (missing) { cell.setAttribute('aria-invalid', 'true'); ready = false; }
        else cell.removeAttribute('aria-invalid');
    });
    if (!ready && window.celerpToast) celerpToast(_L.writeoff_incomplete, 'error');
    return ready;
}
async function _celerpPostOnLines(ev, url, question, form) {
    ev.preventDefault();
    const failures = window._celerpLineSaveFailures;
    if (!(await _celerpWriteoffLinesReady())) return;
    if (question && !(await celerpConfirm(question))) return;
    await _celerpLineCellsSaved();
    clearTimeout(_celerpSaveTimer);
    _celerpSaveTimer = null;
    if (!(await _celerpPersist())) return;
    if (window._celerpLineSaveFailures !== failures) return;
    if (_celerpLinesUnsaved()) {
        _celerpSaveRefused(_L.lines_unsaved);
        return;
    }
    htmx.ajax('POST', url, form ? {source: form, swap: 'none'} : {swap: 'none'});
}
/* Swap to another page of the same draft list. Paging must never silently drop unsaved
   edits: a dirty page saves first, and a failed save (including a stale-version conflict)
   holds the current page in place with its message showing. A clean page saves nothing and
   swaps straight through. */
async function celerpPageNav(url) {
    if (_celerpLinesDirty()) {
        clearTimeout(_celerpSaveTimer);
        _celerpSaveTimer = null;
        const ok = await _celerpMutate(_celerpPersistOnce);
        if (!ok) return;
    }
    const sel = '#' + _CELERP_CFG.lineSectionId;
    const target = document.querySelector(sel);
    if (target) {
        // The list route returns the whole page, so extract just the lines section from it
        // (hx select) before swapping it in place.
        htmx.ajax('GET', url, {target: target, select: sel, swap: 'outerHTML'});
    } else {
        celerpGo(url);
    }
}
/* Foreign-reserved save rejection: resolution dialog instead of the inline error.
   A native dialog element, so ESC closes it; closing keeps the rows so the user can
   open the reserving document (linked per line) to release the stock, then save again.
   "Remove from draft" deletes the conflicted rows and re-saves clean.
   A refusal can arrive for a save sent before the user removed those rows; it names only
   the rows still on the page, and none left means no dialog (the save after the removal
   is already queued). */
function _celerpShowReservedConflicts(conflicts) {
    const onPage = new Set(Array.from(document.querySelectorAll('#' + _CELERP_CFG.lineBodyId + ' [data-name="entity_id"]'), i => i.value));
    conflicts = conflicts.filter(c => !c.entity_id || onPage.has(c.entity_id));
    if (!conflicts.length) return;
    document.getElementById('reserved-conflict-modal')?.remove();
    const dlg = document.createElement('dialog');
    dlg.id = 'reserved-conflict-modal';
    dlg.className = 'modal-dialog';
    const header = document.createElement('div');
    header.className = 'modal-dialog__header';
    const title = document.createElement('h3');
    title.className = 'modal-dialog__title';
    title.textContent = _L.reserved_conflict_title;
    const closeBtn = document.createElement('button');
    closeBtn.type = 'button';
    closeBtn.className = 'modal-dialog__close';
    closeBtn.setAttribute('aria-label', _L.close);
    closeBtn.replaceChildren(celerpFragment(_L.icon_x));
    closeBtn.onclick = () => dlg.close();
    header.append(title, closeBtn);
    dlg.appendChild(header);
    conflicts.forEach(c => {
        const p = document.createElement('p');
        p.className = 'form-hint reserved-conflict-line';
        p.append((c.sku || c.entity_id) + _L.is_reserved_on);
        if (c.doc_id) {
            const a = document.createElement('a');
            celerpSetUrl(a, 'href', '/docs/' + c.doc_id);
            a.className = 'auth-link';
            a.textContent = c.doc_number || String(c.doc_id).replace(/^doc:/, '');
            p.appendChild(a);
        } else {
            p.append(_L.another_document);
        }
        p.append('.');
        dlg.appendChild(p);
    });
    const hint = document.createElement('p');
    hint.className = 'form-hint';
    hint.textContent = _L.reserved_conflict_hint;
    dlg.appendChild(hint);
    const actions = document.createElement('div');
    actions.className = 'modal-dialog__actions';
    const keepBtn = document.createElement('button');
    keepBtn.type = 'button';
    keepBtn.className = 'btn btn--ghost';
    keepBtn.textContent = _L.keep_lines;
    keepBtn.onclick = () => dlg.close();
    const removeBtn = document.createElement('button');
    removeBtn.type = 'button';
    removeBtn.className = 'btn btn--primary';
    removeBtn.textContent = _L.remove_from_draft;
    removeBtn.onclick = () => {
        const eids = new Set(conflicts.map(c => c.entity_id).filter(Boolean));
        document.querySelectorAll('#' + _CELERP_CFG.lineBodyId + ' tr').forEach(row => {
            const eid = row.querySelector('[data-name="entity_id"]')?.value;
            if (eid && eids.has(eid)) row.remove();
        });
        dlg.close();
        celerpUpdateTotals();
        _celerpPersist();
    };
    actions.append(keepBtn, removeBtn);
    dlg.appendChild(actions);
    dlg.addEventListener('close', () => dlg.remove());
    document.body.appendChild(dlg);
    dlg.showModal();
}
/* Auto-save on blur away from any row cell */
window._celerpSaveTimer = null;
function celerpAutoSave() {
    if (window._celerpBlurQuietly) return;
    window._celerpLineRevision += 1;
    clearTimeout(_celerpSaveTimer);
    _celerpSaveTimer = setTimeout(() => {
        _celerpSaveTimer = null;
        _celerpPersist();
    }, 400);
}
/* Leave a line field without the save its blur would start. */
function _celerpQuietBlur(el) {
    window._celerpBlurQuietly = true;
    try { el.blur(); } finally { window._celerpBlurQuietly = false; }
}
/* Line fields follow the click-to-edit keys: Enter commits the field (its blur saves) and
   Escape puts back the value it had when focused and leaves it without saving. Escape runs
   in the capture phase so the document-wide Escape handler, which only blurs, never sees it. */
if (!window._celerpLineKeysBound) {
    window._celerpLineKeysBound = true;
    const lineField = (e) => (e.target instanceof HTMLInputElement
        && e.target.closest('#' + _CELERP_CFG.lineBodyId)
        && !['hidden', 'checkbox'].includes(e.target.type)) ? e.target : null;
    document.addEventListener('focusin', (e) => {
        const field = lineField(e);
        if (field) field.dataset.committed = field.value;
    });
    document.addEventListener('keydown', (e) => {
        const field = lineField(e);
        if (!field || e.key !== 'Escape') return;
        e.preventDefault();
        if (field.dataset.committed != null && field.value !== field.dataset.committed) {
            field.value = field.dataset.committed;
            celerpUpdateTotals();
            if (!_celerpLinesDirty() && window._celerpStoredMoney) _celerpShowStoredMoney(window._celerpStoredMoney);
        }
        _celerpQuietBlur(field);
    }, true);
    document.addEventListener('keydown', (e) => {
        const field = lineField(e);
        if (!field || e.key !== 'Enter' || e.defaultPrevented) return;
        e.preventDefault();
        field.blur();
    });
}
function _celerpRepriceWarningKey() {
    return 'celerp_reprice_skipped:' + _CELERP_EID;
}
function _celerpShowRepriceWarning(updated, skipped) {
    const dlg = document.createElement('dialog');
    dlg.className = 'modal-dialog';
    const body = document.createElement('div');
    body.className = 'modal-body';
    const title = document.createElement('h3');
    title.className = 'section-title';
    title.textContent = _L.reprice_partial_title;
    const msg = document.createElement('p');
    const tpl = skipped === 1 ? _L.reprice_partial_one : _L.reprice_partial_many;
    msg.textContent = tpl.replace('{updated}', String(updated)).replace('{skipped}', String(skipped));
    const actions = document.createElement('div');
    actions.className = 'modal-dialog__actions';
    const close = document.createElement('button');
    close.type = 'button';
    close.className = 'btn btn--primary';
    close.textContent = _L.close;
    close.onclick = function() { dlg.close(); };
    actions.appendChild(close);
    body.append(title, msg, actions);
    dlg.appendChild(body);
    dlg.addEventListener('close', function() { dlg.remove(); });
    document.body.appendChild(dlg);
    dlg.showModal();
}
function _celerpApplyRepriceWarnings() {
    let state = null;
    try {
        state = JSON.parse(sessionStorage.getItem(_celerpRepriceWarningKey()) || 'null');
    } catch (_e) {
        sessionStorage.removeItem(_celerpRepriceWarningKey());
    }
    if (!state || !Array.isArray(state.item_ids) || !state.item_ids.length) return;
    const ids = new Set(state.item_ids);
    document.querySelectorAll('#' + _CELERP_CFG.lineBodyId + ' tr').forEach(function(row) {
        const itemId = row.querySelector('[data-name="entity_id"]')?.value || '';
        if (itemId && ids.has(itemId)) {
            row.classList.add('doc-line--reprice-warning');
            row.title = _L.reprice_missing_item_tip;
        }
    });
    if (state.show_modal) {
        state.show_modal = false;
        sessionStorage.setItem(_celerpRepriceWarningKey(), JSON.stringify(state));
        _celerpShowRepriceWarning(Number(state.repriced || 0), Number(state.skipped_count || state.item_ids.length));
    }
}
_celerpApplyRepriceWarnings();
if (!window._celerpRepriceWarningAfterSwap) {
    window._celerpRepriceWarningAfterSwap = _celerpApplyRepriceWarnings;
    document.body.addEventListener('htmx:afterSwap', window._celerpRepriceWarningAfterSwap);
}

window._CELERP_AUTHORITATIVE_PRICE_LIST = _CELERP_CFG.currentPl;
function _celerpRestorePriceList() {
    const select = document.getElementById('doc-price-list');
    if (select) select.value = window._CELERP_AUTHORITATIVE_PRICE_LIST;
}
async function celerpReprice(priceList) {
    /* A pending blur save is redundant here; this queued transition owns the save + reprice. */
    clearTimeout(_celerpSaveTimer);
    _celerpSaveTimer = null;
    return _celerpMutate(async () => {
        /* Save current lines first; never discard an invalid or stale page to reprice. */
        const ok = await _celerpPersistOnce();
        if (!ok) {
            _celerpRestorePriceList();
            return false;
        }
        const body = {price_list: priceList, expected_version: _celerpEntityVersion};
        try {
            const resp = await celerpFetch(_CELERP_BASE + _CELERP_EID + '/reprice', {
                method: 'POST', headers: {'Content-Type': 'application/json'},
                body: JSON.stringify(body)
            });
            if (resp.ok) {
                const data = await resp.json().catch(() => ({}));
                if (data && data.version != null) _celerpEntityVersion = data.version;
                const skipped = Array.isArray(data.skipped) ? data.skipped : [];
                if (skipped.length) {
                    sessionStorage.setItem(_celerpRepriceWarningKey(), JSON.stringify({
                        item_ids: skipped.map(function(x) { return x.item_id; }).filter(Boolean),
                        skipped_count: skipped.length,
                        repriced: Number(data.repriced || 0),
                        show_modal: true
                    }));
                } else {
                    sessionStorage.removeItem(_celerpRepriceWarningKey());
                }
                window.location.reload();
                return true;
            }
            const err = await resp.json().catch(() => ({}));
            alert(err.error || _L.reprice_failed);
            /* The line save above succeeded, so reloading cannot discard edits and
               guarantees the selector/version reflect authoritative server state. */
            window.location.reload();
            return false;
        } catch (err) {
            /* The reprice outcome is ambiguous after transport loss. The lines are
               already saved; reload to reconcile instead of guessing the price list. */
            alert(_L.reprice_failed + ': ' + err.message);
            window.location.reload();
            return false;
        }
    });
}
/* ── CSV import ── */
async function celerpCsvImport(input, entityId) {
    const file = input.files && input.files[0];
    if (!file) return;
    const formData = new FormData();
    formData.append('file', file);
    const plSelect = document.getElementById('doc-price-list');
    if (plSelect) formData.append('price_list', plSelect.value);
    const celerpExport = document.getElementById('csv-import-celerp-export');
    if (celerpExport && celerpExport.checked) formData.append(celerpExport.name, celerpExport.value);
    try {
        const resp = await celerpFetch(_CELERP_BASE + entityId + '/items/csv', {
            method: 'POST', body: formData
        });
        const data = await resp.json();
        if (resp.ok && data.ok) {
            window.location.reload();
        } else {
            alert(data.error || _L.import_failed);
        }
    } catch (err) {
        alert(_L.import_failed);
    }
    input.value = '';
}
/* ── Line-item bulk select ── */
(function(){
  var table=document.querySelector('.doc-lines');
  var toolbar=document.getElementById('li-bulk-toolbar');
  var countEl=document.getElementById('li-bulk-count');
  var sel=document.getElementById('li-bulk-select');
  function _n(){return table?table.querySelectorAll('tbody .li-select:checked').length:0;}
  function _update(){
    var n=_n();
    if(countEl) countEl.textContent=_L.rows_selected.replace('{n}', n);
    if(toolbar) toolbar.style.display=n>0?'flex':'none';
    if(sel&&n===0) sel.value='';
  }
  if(table) table.addEventListener('change',function(e){
    if(e.target&&e.target.classList.contains('li-select')) _update();
  });
  liSelectAll(table, document.getElementById('li-select-all'), _update);
  var deleteBtn=document.getElementById('li-bulk-delete-btn');
  var labelsBtn=document.getElementById('li-bulk-labels-btn');
  var markScanBtn=document.getElementById('li-bulk-markscan-btn');
  var clearScanBtn=document.getElementById('li-bulk-clearscan-btn');
  var reserveBtn=document.getElementById('li-bulk-reserve-btn');
  var revertBtn=document.getElementById('li-bulk-revert-btn');
  var backMemoBtn=document.getElementById('li-bulk-backmemo-btn');
  function _hideBtns(){
    if(backMemoBtn) backMemoBtn.style.display='none';
    if(deleteBtn) deleteBtn.style.display='none';
    if(labelsBtn) labelsBtn.style.display='none';
    if(markScanBtn) markScanBtn.style.display='none';
    if(clearScanBtn) clearScanBtn.style.display='none';
    if(reserveBtn) reserveBtn.style.display='none';
    if(revertBtn) revertBtn.style.display='none';
  }
  window.liBulkActionSelected=function(action){
    _hideBtns();
    if(!action) return;
    if(action==='li-delete'){
      if(deleteBtn) deleteBtn.style.display='';
    } else if(action==='li-mark-scanned'){
      if(markScanBtn) markScanBtn.style.display='';
    } else if(action==='li-clear-scanned'){
      if(clearScanBtn) clearScanBtn.style.display='';
    } else if(action==='li-reserve'){
      if(reserveBtn) reserveBtn.style.display='';
    } else if(action==='li-revert'){
      if(revertBtn) revertBtn.style.display='';
    } else if(action==='li-back-to-memo'){
      if(backMemoBtn) backMemoBtn.style.display='';
    } else if(action.startsWith('mod:')){
      if(labelsBtn) labelsBtn.style.display='';
    }
  };
  async function _liDraftSetStatus(target){
    var rows=table?Array.prototype.slice.call(table.querySelectorAll('tbody .li-select:checked')):[];
    if(!rows.length){
      if(window.celerpToast)celerpToast(_L.no_lines_selected,'error');
      return;
    }
    // Persist pending edits first so the server previews and acts on every selected line. A
    // failed save has already shown its reason; acting on top of it would use stale lines.
    if(!(await _celerpPersist())) return;
    var _bar=document.getElementById('li-bulk-toolbar');
    var _key=_bar?_bar.getAttribute('data-operation-key'):'';
    var reserve=(target==='reserved');
    var url=_CELERP_BASE + _CELERP_EID + (reserve?'/reserve-lines':'/set-available');
    var fields=reserve?[['new_status','reserved']]:[];
    var fallback=reserve?_L.could_not_set_reserved:_L.could_not_set_available;
    var ok=await celerpStockLineAction(url, rows, fields, _key, fallback);
    if(ok) window.location.reload();
    return ok;
  }
  window.liBulkReserveConfirmed=function(e){ return celerpLineActionOnce(e, function(){ return _liDraftSetStatus('reserved'); }); };
  window.liBulkAvailableConfirmed=function(e){ return celerpLineActionOnce(e, function(){ return _liDraftSetStatus('available'); }); };
  // Back to memo saves pending edits first, then sends the chosen lines back to their memos.
  window.liBulkBackToMemo=function(e){ return celerpLineActionOnce(e, async function(){
    var rows=table?Array.prototype.slice.call(table.querySelectorAll('tbody .li-select:checked')):[];
    if(!rows.length||!(await _celerpPersist())) return false;
    var _bar=document.getElementById('li-bulk-toolbar');
    var ok=await celerpLineAction(_CELERP_BASE + _CELERP_EID + '/back-to-memo', rows, [],
                                  _bar?_bar.getAttribute('data-operation-key'):'', _L.unexpected_error);
    if(ok) window.location.reload();
    return ok;
  }); };
  window.liBulkSetScanned=function(scanned, e){ return celerpLineActionOnce(e, async function(){
    var rows=table?Array.prototype.slice.call(table.querySelectorAll('tbody .li-select:checked')):[];
    var fd=new URLSearchParams();
    fd.append('scanned', scanned?'1':'0');
    fd.append('offset', window._CELERP_LINE_OFFSET); fd.append('limit', window._CELERP_LINE_LIMIT);
    celerpLineSelection(rows).forEach(function(kv){ fd.append(kv[0], kv[1]); });
    try{
      var resp=await celerpFetch('/lists/' + _CELERP_CFG.entityId + '/set-scanned', {method:'POST', body:fd});
      var html=await resp.text();
      if(resp.ok){
        var tbody=document.getElementById(_CELERP_CFG.lineBodyId);
        if(tbody&&html) tbody.replaceWith(celerpFragment(html));
        htmx.process(document.getElementById(_CELERP_CFG.lineBodyId));
        var tr=null;
        try{ tr=JSON.parse(resp.headers.get('HX-Trigger')||'null'); }catch(e){}
        if(tr&&tr.celerpToast&&window.celerpToast) celerpToast(tr.celerpToast.message, tr.celerpToast.type, tr.celerpToast.persist);
      } else if(window.celerpToast) celerpToast(html||_L.unexpected_error,'error');
    }catch(err){
      if(window.celerpToast) celerpToast(_L.unexpected_error,'error');
    }
    if(sel) sel.value='';
    _hideBtns(); _update();
  }); };
  window.liBulkDeleteConfirmed=async function(){
    var rows=table?Array.prototype.slice.call(table.querySelectorAll('tbody .li-select:checked')):[];
    if(!rows.length) return;
    if(!(await celerpConfirm(celerpCount(_L.confirm_delete_lines, rows.length)))) return;
    rows.forEach(function(cb){cb.closest('tr').remove();});
    celerpUpdateTotals(); celerpAutoSave();
    if(sel) sel.value='';
    _hideBtns(); _update();
  };
  window.liBulkLabelsConfirmed=function(){
    var ids=[], left=[];
    if(table) table.querySelectorAll('tbody .li-select:checked').forEach(function(cb){
      var row=cb.closest('tr');
      var eidInput=row?row.querySelector('[data-name="entity_id"]'):null;
      var id=(eidInput&&eidInput.value)||cb.value||'';
      if(!id){var skuEl=row?row.querySelector('[data-name="sku"]'):null;var sku=skuEl?skuEl.value.trim():'';if(sku)id='sku:'+sku;}
      if(id) ids.push(id); else left.push(cb);
    });
    if(!ids.length){if(window.celerpToast)celerpToast(_L.no_inventory_labels,'error');return;}
    var form=document.createElement('form');
    form.method='POST';celerpSetUrl(form, 'action', '/labels/print-bulk');form.target='_blank';
    ids.forEach(function(id){
      var inp=document.createElement('input');inp.type='hidden';inp.name='selected';inp.value=id;
      form.appendChild(inp);
    });
    document.body.appendChild(form);form.submit();setTimeout(function(){form.remove();},100);
    liSkipNotice(left, _L.labels_skipped);
  };
  window.liActionChanged=function(action){ window.liBulkActionSelected(action); };
})();
""", data_cfg=js_value({
                "lineBodyId": line_body_id,
                "showItemStatus": _draft_show_item_status,
                "lineSectionId": _list_line_section_id(entity_id),
                "currentPl": _current_pl,
                "entityId": entity_id,
                "currency": str(currency),
                "removeLabel": t('btn.remove'),
                "cancelLabel": t('btn.cancel'),
                "eid": str(entity_id),
                "base": '/lists/' if is_list else '/docs/',
                "hadLines": bool(line_items),
                "version": doc.get('version'),
                "lineOffset": int(line_offset),
                "lineLimit": int(line_limit),
                "originalCount": len(line_items),
                "taxes": _taxes_list,
                "cdp": currency_dp(currency),
                "shipping": to_float(doc.get('shipping') or 0),
                "rdp": rate_dp(currency),
                "docType": str(doc_type),
                "docId": entity_id or '',
                "isDraft": str('true' if is_draft else 'false'),
                "canEditLines": bool(can_edit_lines),
                "labels": {'scanning': t('documents.scanning'), 'scan_error': t('documents.scan_error'), 'scan_add_btn': _scan_btn, 'scan_added': _scan_done, 'scan_run_committed': t('documents.scan_run_committed'), 'scan_reload_needed': t('documents.scan_reload_needed'), 'scan_list_stale': t('documents.scan_list_stale'), 'lookup_error': t('documents.lookup_error'), 'no_items_yet': t('documents.picker_no_items_yet'), 'view_item_details': t('documents.view_item_details'), 'no_linked_item': t('documents.no_linked_item'), 'view_in_catalog': t('documents.view_in_catalog'), 'view_reserving_document': t('documents.view_reserving_document'), 'discount': t('doc.discount'), 'discount_word': t('label.discount'), 'subtotal': t('doc.subtotal'), 'net_subtotal': t('documents.net_subtotal'), 'double_click_rename': t('documents.double_click_rename'), 'saved': t('msg.saved'), 'save_failed': t('documents.save_failed'), 'invalid_qty': t('documents.enter_a_number'), 'lines_unsaved': t('documents.lines_unsaved'), 'writeoff_incomplete': t('documents.err_enter_quantity_destination_account_each_item'), 'dup_on_doc': t('documents.duplicate_item_on_document'), 'reprice_failed': t('documents.reprice_failed'), 'reprice_partial_title': t('documents.reprice_partial_title'), 'reprice_partial_one': t('documents.reprice_partial_one'), 'reprice_partial_many': t('documents.reprice_partial_many'), 'reprice_missing_item_tip': t('documents.reprice_missing_item_tip'), 'import_failed': t('documents.import_failed'), 'allow_split_warn': t('documents.allow_split_warn'), 'reserved_conflict_title': t('documents.reserved_conflict_title'), 'close': t('btn.close'), 'is_reserved_on': t('documents.is_reserved_on'), 'another_document': t('documents.another_document'), 'reserved_conflict_hint': t('documents.reserved_conflict_hint'), 'keep_lines': t('documents.keep_lines'), 'remove_from_draft': t('documents.remove_from_draft'), 'rows_selected': t('documents.rows_selected'), 'no_lines_selected': t('documents.no_lines_selected'), 'no_inventory_labels': t('documents.no_inventory_items_labels'), **_line_skip_strings(), 'confirm_delete_lines': _count_forms('documents.confirm_delete_lines'), 'could_not_set_reserved': t('documents.could_not_set_reserved'), 'could_not_set_available': t('documents.could_not_set_available'), 'unexpected_error': t('error.unexpected_error_body'), 'icon_pencil': str(icon('pencil')), 'icon_x': str(icon('x'))},
                "statusBadge": {k: {'label': t(v[0]), 'cls': v[1]} for k, v in _STATUS_BADGE.items()},
            })),
            cls="lines-section",
        )
        if is_list:
            # Wrap the interactive list lines in the pager's swap target so a page control can
            # replace the whole section (rows + pager) in place.
            lines_section = Div(lines_section, id=_list_line_section_id(entity_id))
    else:
        # Show checkboxes + bulk toolbar on finalized docs when celerp-labels is installed
        # or when doc type supports per-line fulfill/revert
        from celerp.modules.slots import get as _get_slot_labels_fin
        _fin_labels_active = any(a.get("_module") == "celerp-labels" for a in _get_slot_labels_fin("bulk_action"))
        _line_acts = _doc_line_actions(doc_type, status)
        # Shipping and holding act on stock, so they are offered only when a line holds an item;
        # on a document with none they could act on no line.
        _stocked_lines = any(li.get("entity_id") or li.get("item_id") for li in line_items)
        # Set as shipped and Set as available share the toolbar's shipping options.
        _fulfillable_status = (_line_acts.fulfil or _line_acts.revert) and _stocked_lines
        # Inbound docs (bill, consignment_in) show Receive Goods / Return Goods in toolbar.
        # They do NOT use fulfill-lines; the toolbar posts to /receive instead.
        _inbound_receivable = (
            _is_vendor_doc
            and status in RECEIVABLE_STATUSES[doc_type]
            and bool(line_items)
            and (doc_type != "purchase_order" or (
                role_has_permission(settings or {}, role, "fulfill_documents")
                and any(_receive_remaining(line) > 1e-9 for line in line_items)
            ))
        )
        # Return Goods follows what can still go back (received minus returned), whatever is left
        # to receive, for a user who may return goods; the API proves the quantities again.
        _inbound_returnable = (
            _is_vendor_doc
            and role_has_permission(_s, role, "fulfill_documents")
            and any(float(li.get("returnable_quantity") or 0) > 1e-9 for li in line_items)
        )
        _fin_show_fulfill = _fulfillable_status or _inbound_receivable
        # Reservable surface (manual reservation): an invoice/memo in a reservable status, OR a
        # finalized list of any type. Reserve/Release are ledger-neutral, so a list qualifies
        # with no fulfil capability - unlike Set as shipped, which stays invoice/memo only.
        # (Draft lists reserve too - handled on the draft branch, not here.)
        _doc_reservable = _line_acts.reserve and _stocked_lines
        _list_reservable = (
            is_list
            and status == _LF
            and bool(line_items)
        )
        _fin_show_reserve = _doc_reservable or _list_reservable
        # A live memo invoices chosen goods (Invoice selected), paid or not: the server names why it cannot.
        _fin_draw_panel = (_draw_panel(entity_id, doc, draw_targets, _unit_map)
                           if doc_type == "memo" and status in MEMO_DRAW_STATUSES else None)
        _fin_show_bulk = (_fin_labels_active or _fin_show_fulfill or _fin_show_reserve or _inbound_returnable
                          or _fin_draw_panel is not None) and bool(line_items)
        _show_item_status = (doc_type in _FULFILLABLE_DOC_TYPES or _inbound_receivable or _fin_show_reserve) and bool(line_items)
        # Memo lines carry a derived shipped-state label (Returned / Not shipped /
        # On Memo / Sold) computed by the backend get_doc from the event log and the
        # item's live status; render it in a read-only cell beside the status badge.
        # Absent the derivation (a ledger-read fault degraded it away), the column
        # simply shows nothing.
        _show_shipped_label = doc_type == "memo" and bool(line_items)

        # Account code -> its label (account_label), for finalized line display
        _acct_map: dict[str, str] = {
            a["code"]: account_label(a)
            for a in (chart_accounts or [])
            if a.get("code") and a.get("name")
        }

        def _li_row(li: dict, idx: int = 0) -> FT:
            from celerp_docs.doc_money import line_tax_rate
            discount_pct = float(li.get("discount_pct") or 0)
            line_total = (document_line_amount(li, currency) or Decimal(0))
            li_eid = li.get("entity_id") or li.get("item_id") or ""
            cells = []
            if _fin_show_bulk:
                cells.append(Td(
                    _line_select_box(li, idx),
                    Input(type="hidden", value=li_eid, data_name="entity_id"),
                    cls="col-checkbox li-checkbox-cell",
                ))
            if _show_item_status:
                if _is_vendor_doc and line_receive_kind(li) != "stock":
                    cells.append(Td("", cls="col-item-status"))
                elif _is_vendor_doc:
                    cells.append(_badge_cell(_vendor_line_badge(li, status, bool(doc.get("receipt_unknown"))),
                                            cls="col-item-status"))
                else:
                    status_val = item_status_map.get(li_eid, "") if item_status_map else ""
                    cells.append(_item_status_badge_cell(
                        status_val, li_eid,
                        status_doc=_line_status_doc(li, li_eid, item_status_doc_map, status_val, _memo_self),
                        held=_line_held(li, (item_status_doc_map or {}).get(li_eid), entity_id, _holds)))
            if _show_shipped_label:
                _lbl = li.get("shipped_label")
                _key = SHIPPED_LABEL_KEYS.get(_lbl) if _lbl else None
                _text = t(_key) if _key else None
                # Part taken back: say how much of the line is still out.
                _still_out = float(li.get("out_quantity") or 0)
                _line_qty = float(li.get("quantity") or 0)
                if _lbl == "On Memo" and 1e-9 < _still_out < _line_qty - 1e-9:
                    _text = t("documents.line_label_on_memo_part", out=f"{_still_out:g}", qty=f"{_line_qty:g}")
                cells.append(_badge_cell(
                    *_memo_take_labels(li) if li.get("invoiced_on") else
                    [Span(_text, cls="badge badge--inactive") if _text else "--"],
                    cls="col-shipped-label",
                ))
            # Pieces / Weight as compact sub-lines under the description (shared with
            # the print view + PDF): source from the line, else the parcel; skip the
            # measure the quantity already is.
            # Pieces/Weight sub-lines are an invoice-layout (sales) affordance; vendor documents
            # (purchase order / bill / consignment in) and other non-invoice layouts omit them -
            # matching the editable view, which already gates them on _INVOICE_LAYOUT_DOC_TYPES.
            _meta = (item_meta_map or {}).get(li.get("entity_id") or li.get("item_id") or "") or {}
            _desc_extra = (
                [Div(_ln, cls="li-measure") for _ln in measure_sublines(li, unit_map=_unit_map, item_meta=_meta)]
                if doc_type in _INVOICE_LAYOUT_DOC_TYPES else []
            )
            # The eye links to the catalog item in every state (shared with the editable
            # view). On a shipping document the catalog item is where HS code / origin are
            # maintained, so the eye there says so; one affordance, no duplicate SKU link.
            _ident_1st, _ident_2nd = line_identifier(li, line_identifier_mode)
            _ident_2nd_div = Div(_ident_2nd, cls="li-ident-2nd", title=_ident_2nd) if _ident_2nd else None
            _eye_title = (t("documents.tip_eye_customs")
                          if pol["customs"] else t("documents.view_item_details"))
            _sku_cell = Td(
                Div(_item_link_eye(li_eid, title=_eye_title),
                    Span(format_value(_ident_1st or None)), _deleted_mark(li_eid), cls="li-ident-view"),
                _ident_2nd_div, cls="col-sku",
            )
            cells += [
                _sku_cell,
                Td(_li_field_display_cell(entity_id, str(idx), "description", li.get("description") or li.get("name") or "", read_only=is_void),
                   *_desc_extra, cls="col-desc"),
            ]
            if _is_vendor_doc:
                cells.append(Td(_receive_kind_label(li), cls="col-type"))
            if pol["customs"]:
                cells.append(Td(format_value(li.get("hs_code") or None), cls="col-hs"))
                cells.append(Td(format_value(li.get("country_of_origin") or None), cls="col-origin"))
            # A line out on memo can come back in part: its field, in the units it went out
            # in, starts at and allows no more than what is still out, and shows when Set as
            # available is chosen.
            _return_qty = None
            _out_qty = float(li.get("out_quantity") or 0)
            if (_fin_show_bulk and li.get("line_id") and _out_qty > 0
                    and (item_status_map or {}).get(li_eid) == "memo_out"):
                _out_unit = li.get("unit") or li.get("sell_by") or ""
                _return_qty = Div(
                    _line_qty_input(f"qty[{li['line_id']}]", _out_qty, _out_unit, step=quantity_step(_out_unit, _unit_map)),
                    cls="li-return-qty", style="display:none;",
                    title=t("documents.memo_return_prompt", qty=f"{_out_qty:g}"))
            cells.extend([
                (_badge_cell if li.get("drawn_from") else Td)(
                    qty_label({**li, "unit": display_unit(li.get("unit") or li.get("sell_by"))}), _return_qty,
                    _from_memo_link(li), cls="col-qty"),
                Td(fmt_rate(li.get("unit_price"), currency), cls="cell--number col-unit-price"),
                # A rate reads as one, 0% when it is zero (an issued line's tax can no longer be set, so
                # one never set reads 0% too).
                Td(f"{plain_number(discount_pct)}%", cls="col-disc"),
                Td(f"{plain_number(float(line_tax_rate(li)))}%", cls="col-tax"),
            ])
            if doc_type in ("purchase_order", "bill"):
                acct_code = li.get("account_code") or ""
                acct_display = _acct_map.get(acct_code) or acct_code or ""
                cells.append(Td(_li_field_display_cell(entity_id, str(idx), "account_code", acct_display, read_only=is_void), title=acct_display, cls="col-account"))
            if _fv:
                cells.append(Td(fund_line_cell(_fv, li), cls="col-fund"))
            cells.append(Td(format_value(line_total, "money", currency), cls="cell--number col-total"))
            if pol["show_onhand"]:
                _item_key = li.get("item_id") or li.get("entity_id") or ""
                _onhand = li.get("on_hand")  # frozen at Finalize; else the live qty
                if _onhand is None:
                    _onhand = (item_meta_map or {}).get(_item_key, {}).get("quantity")
                cells.append(Td(f"{float(_onhand):g}" if _onhand is not None else "--", cls="cell--number col-onhand"))
            if pol["show_counted"]:
                _cq = li.get("counted_qty")
                _cq_display = f"{float(_cq):g}" if _cq is not None else "--"
                cells.append(Td(_cq_display, cls="cell--number col-counted"))
            cells.extend(_writeoff_cells(li))
            # The scanned/adjusted highlight only means something on an audit. If the list was switched
            # to another type, the stored audited_at/adjusted flags persist but carry no meaning there
            # (no row action), so don't paint the highlight.
            audited = pol["audit"] and li.get("audited_at") is not None
            adjusted = pol["audit"] and bool(li.get("adjusted"))
            _row_cls = "data-row--adjusted" if adjusted else ("data-row--audited" if audited else "")
            return Tr(*cells, cls=_row_cls) if _row_cls else Tr(*cells)

        _thead_base = []
        if _fin_show_bulk:
            _thead_base.append(Th(Input(type="checkbox", id="li-select-all"), cls="col-checkbox li-checkbox-cell"))
        if _show_item_status:
            _thead_base.append(Th(t("th.status"), cls="col-item-status"))
        if _show_shipped_label:
            _thead_base.append(Th(t("documents.th_shipped"), cls="col-shipped-label"))
        _thead_base += [Th(t("th.skuitem"), cls="col-sku"), Th(t("th.description"), cls="col-desc")]
        if _is_vendor_doc:
            _thead_base += [Th(t("th.type"), cls="col-type")]
        if pol["customs"]:
            _thead_base += [Th(t("th.hs_code"), cls="col-hs"), Th(t("th.origin"), cls="col-origin")]
        _thead_base += [Th(t("th.qty"), cls="col-qty"), Th(t("th.customs_value") if pol["customs"] else t("th.unit_price"), cls="col-unit-price"), Th(t("th.disc"), cls="col-disc"), Th(t("th.tax"), cls="col-tax")]
        if doc_type in ("purchase_order", "bill"):
            _thead_base.append(Th(t("th.account"), cls="col-account"))
        if _fv:
            _thead_base.append(Th(t("th.fund"), cls="col-fund"))
        _thead_base.append(Th(t("th.total"), cls="cell--number col-total"))
        if pol["show_onhand"]:
            _thead_base.append(Th(t("documents.th_in_stock") if pol["writeoff"] else t("documents.th_on_hand"), cls="cell--number col-onhand"))
        if pol["show_counted"]:
            _thead_base.append(Th(t("documents.th_counted"), cls="cell--number col-counted"))
        if pol["show_qtyout"]:
            _thead_base.append(Th(t("documents.th_qty_out"), cls="cell--number col-qtyout"))
        if pol["show_account"]:
            _thead_base.append(Th(t("th.account"), cls="col-account"))
        if pol["show_comment"]:
            _thead_base.append(Th(t("documents.th_comment"), cls="col-comment"))
        _colspan = len(_thead_base)
        _fin_bulk_id = "fin-lines-body"
        _fin_total = line_total if line_total is not None else len(line_items)
        _fin_pager = _list_line_pager(entity_id, line_offset, line_limit, _fin_total) if is_list else None
        lines_section = Div(
            (fund_set_all(_fv) if _fv else None),
            # The selection bar lies over the table's header, so selecting a line never moves the table.
            Div(
            _li_bulk_toolbar(entity_id, is_list, labels_only=True, show_fulfill=_fin_show_fulfill, show_reserve=_fin_show_reserve, show_return=_inbound_returnable, is_inbound=_is_vendor_doc, inbound_line_items=line_items if _is_vendor_doc else None, locations=locations, unit_map=_unit_map, item_meta_map=item_meta_map, draw_panel=_fin_draw_panel) if _fin_show_bulk else None,
            Table(
                Thead(Tr(*_thead_base)),
                Tbody(*([_li_row(li, line_offset + i) for i, li in enumerate(line_items)] if line_items else [
                    Tr(Td(t("doc.no_line_items"), colspan=str(_colspan), cls="empty-state-msg"))
                ]), id=_fin_bulk_id),
                cls="data-table doc-lines doc-lines--issued" + (" doc-lines--fin-invoice" if doc_type in _INVOICE_LAYOUT_DOC_TYPES else "")
                    + (" doc-lines--no-money" if pol["no_money"] and not pol["customs"] else "")
                    + (" doc-lines--customs" if pol["customs"] else "")
                    + (" doc-lines--audit" if pol["audit"] else ""),
            ),
            cls="doc-lines-frame"),
            Script("""
(function(){
  var CFG = JSON.parse(document.currentScript.dataset.cfg);
  /* Translated UI strings resolved in Python at render time (R2). */
  const _L = CFG.L;
  var table=document.getElementById(CFG.tableId);
  var toolbar=document.getElementById('li-bulk-toolbar');
  var countEl=document.getElementById('li-bulk-count');
  var sel=document.getElementById('li-bulk-select');
  function _n(){return table?table.querySelectorAll('.li-select:checked').length:0;}
  // The receive and return forms show and enable the row of each selected line only.
  function _syncReceiveRows(){
    var picked={};
    if(table) table.querySelectorAll('.li-select:checked').forEach(function(cb){picked[cb.getAttribute('data-line-index')]=1;});
    document.querySelectorAll('#li-bulk-fulfill-btn fieldset.receive-row, #li-bulk-revert-btn fieldset.receive-row, #draw-panel fieldset.receive-row').forEach(function(row){
      var on=!!picked[row.getAttribute('data-line-index')];
      row.style.display=on?'':'none';
      row.disabled=!on;
    });
  }
  function _update(){
    var n=_n();
    if(countEl) countEl.textContent=_L.rows_selected.replace('{n}', n);
    if(toolbar) toolbar.style.display=n>0?'flex':'none';
    if(sel&&n===0) { sel.value=''; _hideBtns(); }
    _syncReceiveRows();
    if(drawPanel&&drawPanel.style.display!=='none') htmx.trigger('#draw-preview','celerpDrawOpen');
  }
  if(table) table.addEventListener('change',function(e){
    if(e.target&&e.target.classList.contains('li-select')) _update();
  });
  liSelectAll(table, document.getElementById('li-select-all'), _update);
  const _liEid = CFG.eid;
  const _liBase = CFG.base;
  var labelsBtn=document.getElementById('li-bulk-labels-btn');
  var fulfillBtn=document.getElementById('li-bulk-fulfill-btn');
  var reserveBtn=document.getElementById('li-bulk-reserve-btn');
  var revertBtn=document.getElementById('li-bulk-revert-btn');
  var drawPanel=document.getElementById('draw-panel');
  function _hideBtns(){
    if(labelsBtn) labelsBtn.style.display='none';
    if(fulfillBtn) fulfillBtn.style.display='none';
    if(reserveBtn) reserveBtn.style.display='none';
    if(revertBtn) revertBtn.style.display='none';
    if(drawPanel) drawPanel.style.display='none';
  }
  window.liBulkActionSelected=function(action){
    _hideBtns();
    if(!action) return;
    if(action.startsWith('mod:')){ if(labelsBtn) labelsBtn.style.display=''; }
    else if(action==='li-fulfill'){ if(fulfillBtn) fulfillBtn.style.display=''; }
    else if(action==='li-reserve'){ if(reserveBtn) reserveBtn.style.display=''; }
    else if(action==='li-revert'){ if(revertBtn) revertBtn.style.display=''; }
    else if(action==='li-invoice'&&drawPanel){ drawPanel.style.display=''; htmx.trigger('#draw-preview','celerpDrawOpen'); }
    if(table) table.querySelectorAll('.li-return-qty').forEach(function(el){
      el.style.display=(action==='li-revert')?'':'none';
    });
  };
  window.liBulkLabelsConfirmed=function(){
    var ids=[], left=[];
    if(table) table.querySelectorAll('tbody .li-select:checked').forEach(function(cb){
      var row=cb.closest('tr');
      var eidInput=row?row.querySelector('[data-name="entity_id"]'):null;
      var id=(eidInput&&eidInput.value)||cb.value||'';
      if(!id){var sku=cb.dataset.sku||'';if(sku)id='sku:'+sku;}
      if(id) ids.push(id); else left.push(cb);
    });
    if(!ids.length){if(window.celerpToast)celerpToast(_L.no_inventory_labels,'error');return;}
    var form=document.createElement('form');
    form.method='POST';celerpSetUrl(form, 'action', '/labels/print-bulk');form.target='_blank';
    ids.forEach(function(id){
      var inp=document.createElement('input');inp.type='hidden';inp.name='selected';inp.value=id;
      form.appendChild(inp);
    });
    document.body.appendChild(form);form.submit();setTimeout(function(){form.remove();},100);
    liSkipNotice(left, _L.labels_skipped);
  };
  window.liActionChanged=function(action){ window.liBulkActionSelected(action); };
  // The operation key this page was rendered with (see ui/components/operation_key.py).
  function _liKey(){ return toolbar?(toolbar.getAttribute('data-operation-key')||''):''; }
  function _liCheckedRows(){
    return table?Array.prototype.slice.call(table.querySelectorAll('.li-select:checked')):[];
  }

  // A stock line action on the chosen rows, asked from its own preview and bound to it
  // (celerpStockLineAction), in one request.
  async function _liStockAction(url, rows, fields, fallback){
    if(!(await celerpStockLineAction(url, rows, fields, _liKey(), fallback))) return false;
    window.location.reload();
    return true;
  }

  // "Set as shipped": the chosen lines that can ship, in one request.
  window.liBulkFulfillConfirmed=function(e){ return celerpLineActionOnce(e, _liFulfill); };
  async function _liFulfill(){
    var rows=_liCheckedRows();
    if(!rows.length){ if(window.celerpToast)celerpToast(_L.no_lines_selected,'error'); return; }
    return _liStockAction(document.getElementById('li-bulk-fulfill-btn').dataset.url, rows, [], _L.could_not_set_shipped);
  }

  // "Set as reserved": status change on the selected lines, one request. A line this doc
  // already shipped is taken back into stock first (sale reversed), which the preview says.
  window.liBulkReserveConfirmed=function(e){ return celerpLineActionOnce(e, _liReserve); };
  async function _liReserve(){
    var rows=_liCheckedRows();
    if(!rows.length){ if(window.celerpToast)celerpToast(_L.no_lines_selected,'error'); return; }
    return _liStockAction(_liBase+_liEid+'/reserve-lines', rows, [['new_status','reserved']], _L.could_not_set_reserved);
  }
  // "Set as available": one request for the whole selection. Held lines give their hold back,
  // shipped lines take their goods back, and a memo line can come back in part (its quantity
  // field). Every quantity is checked and the confirm answered before anything is sent;
  // cancelling sends nothing.
  window.liBulkAvailableConfirmed=function(e){ return celerpLineActionOnce(e, _liSetAvailable); };
  async function _liSetAvailable(){
    var rows=_liCheckedRows();
    if(!rows.length){ if(window.celerpToast)celerpToast(_L.no_lines_selected,'error'); return; }
    // Every row goes to the server, which leaves a row with no item, a service or a row with
    // nothing held or out as it is and names it.
    var fields=[];
    for(var i=0;i<rows.length;i++){
      var tr=rows[i].closest('tr');
      var inp=tr?tr.querySelector('.li-return-qty input'):null;
      if(!inp) continue;
      var max=parseFloat(inp.getAttribute('data-max'));
      var min=parseFloat(inp.min)||0;
      var raw=String(inp.value||'').trim();
      var qty=parseFloat(raw);
      if(!raw||!(qty>0)||qty<min||qty>max){
        var msg=min>0?_L.qty_between.replace('{min}', inp.min):_L.qty_up_to;
        if(window.celerpToast) celerpToast(msg.replace('{qty}', max),'error');
        inp.focus();
        return;
      }
      // The whole line coming back needs no quantity: everything still out returns.
      if(qty!==max) fields.push([inp.name,String(qty)]);
    }
    return _liStockAction(_liBase+_liEid+'/set-available', rows, fields, _L.could_not_set_available);
  }
})();
""", data_cfg=js_value({'L': {'rows_selected': t('documents.rows_selected'), 'no_inventory_labels': t('documents.no_inventory_items_labels'), **_line_skip_strings(), 'no_lines_selected': t('documents.no_lines_selected'), 'could_not_set_shipped': t('documents.could_not_set_shipped'), 'could_not_set_reserved': t('documents.could_not_set_reserved'), 'could_not_set_available': t('documents.could_not_set_available'), 'qty_between': t('documents.qty_between'), 'qty_up_to': t('documents.qty_up_to')}, 'tableId': str(_fin_bulk_id), 'eid': str(entity_id), 'base': '/lists/' if is_list else '/docs/'})) if _fin_show_bulk else None,
            _fin_pager,
        )
        if is_list:
            lines_section = Div(lines_section, id=_list_line_section_id(entity_id))

    # --- Totals ---

    subtotal = to_decimal(subtotal_value) or money_total((document_line_amount(li, currency) or Decimal(0)) for li in line_items)
    # A discount only exists where a line actually carries a discount_pct. Summing per discounted
    # line (never gross_subtotal - subtotal) keeps rounding residue on plain lines out of the figure.
    line_discount = money_total(_li_gross(li) - (document_line_amount(li, currency) or Decimal(0)) for li in line_items if to_decimal(li.get("discount_pct")))
    gross_subtotal = subtotal + line_discount
    # Every money figure below is the stored one the document calculation produced (header discount
    # applied to the taxable base before tax, shipping in the total); the page only lays them out.
    tax_amount = to_decimal(tax_value)
    shipping = to_decimal(doc.get("shipping"))
    discount_raw = to_float(doc.get("discount") or 0)
    discount_type = doc.get("discount_type") or "flat"
    discount = to_decimal(discount_value)
    total_amount = (to_decimal(total_value) if total_value not in (None, "")
                    else subtotal - discount + tax_amount + shipping)

    line_tax_rows, stored_tax_rows = _doc_tax_rows(doc, currency, can_edit_lines)
    # Shown while the panel holds the page's own estimate (celerpUpdateTotals), until a save brings
    # the stored figures back.
    _totals_pending_note = Div(t("documents.totals_pending"), cls="total-pending-note")

    # Header-discount affordance: a faint pencil by the Total opens a small editor. Only on a draft
    # of an eligible money doc (sales + supplier order/bill); the discount row itself shows whenever
    # a discount is set (so it stays visible on a finalized doc too).
    _can_discount = is_draft and doc_type in _HEADER_DISCOUNT_DOC_TYPES and not pol["no_money"]

    total_panel = Div(
        # A list is no document: it always adds tax on top (list_money), so it has no such choice,
        # and its shipping tax, which would save to a document's routes, shows as text.
        _prices_include_tax_row(doc, can_edit_lines) if not pol["no_money"] and not is_list else "",
        Div(Span(t("doc.subtotal"), cls="total-label"),
            Span(fmt_money(gross_subtotal, currency), id="doc-gross-subtotal", cls="total-value"), cls="total-row") if line_discount > 0.005 else "",
        Div(Span(t("doc.discount"), cls="total-label"),
            Span(f"-{fmt_money(line_discount, currency)}", id="doc-line-discount", cls="total-value"), cls="total-row") if line_discount > 0.005 else "",
        Div(Span(t("documents.net_subtotal") if line_discount > 0.005 else t("doc.subtotal"), cls="total-label"),
            Span(fmt_money(subtotal, currency), id="doc-subtotal", cls="total-value"), cls="total-row"),
        _header_discount_row(doc, discount, currency),
        line_tax_rows,
        stored_tax_rows,
        *_memo_take_rows(doc, currency),
        Div(Span(t("doc.shipping"), cls="total-label"),
            _shipping_tax_choice(doc, company_taxes, can_edit_lines and not is_list),
            Span(fmt_money(shipping, currency), id="doc-shipping", cls="total-value"),
            cls="total-row") if shipping else "",
        Div(
            # The pencil sits just LEFT of the "Total:" label; the amount stays flush-right
            # (accounting format).
            Span(
                (Button(icon("pencil"), type="button", cls="btn-disc-edit",
                        title=t("documents.add_edit_discount"), aria_label=t("documents.add_edit_discount"),
                        onclick="celerpOpenDiscount()") if _can_discount else ""),
                Span(t("doc.total"), cls="total-label total-label--final"),
                cls="total-final-left",
            ),
            Span(fmt_money(total_amount, currency), id="doc-total", cls="total-value total-value--final"),
            cls="total-row total-row--final"),
        # A void document owes nothing: no Amount payable, as no Paid or Balance due (GEN-101).
        *([] if is_void else _withheld_rows(doc, total_amount, currency)),
        # An issued invoice or bill says what was paid and what is still due under its total (GEN-067).
        *([Div(Span(t("label.paid"), cls="total-label"),
               Span(fmt_money(doc.get("amount_paid") or 0, currency), cls="total-value"), cls="total-row"),
           Div(Span(t("doc.balance_due"), cls="total-label total-label--final"),
               Span(fmt_money(outstanding_value or 0, currency), cls="total-value total-value--final"),
               cls="total-row total-row--balance")]
          if doc_type in ("invoice", "bill") and not is_draft and status != "void" else []),
        # Conversion note: shown only when doc currency differs from company base currency
        *([Div(
            Span(t("documents.conversion_note", amount=fmt_money(total_amount * to_decimal(doc.get('conversion_rate') or 1), company_currency), rate=doc.get('conversion_rate'), base=company_currency, currency=currency), cls="total-label total-label--conversion"),
            cls="total-row total-row--conversion",
        )] if currency != company_currency and doc.get("conversion_rate") else []),
        # Header-discount state (read by celerpUpdateTotals) + the inline editor popover. An anchored
        # popover (not a dialog) keeps the doc detail free of blocking modals.
        *([
            Input(type="hidden", id="doc-discount-value", value=(f"{discount_raw:g}" if discount_raw else "")),
            Input(type="hidden", id="doc-discount-type", value=discount_type),
            Div(
                Div(
                    Input(type="number", step="any", min="0", id="disc-pop-value",
                          value=(f"{discount_raw:g}" if discount_raw else ""), placeholder="0",
                          cls="form-input disc-pop-input",
                          onkeydown="if(event.key==='Enter'){event.preventDefault();celerpApplyDiscount();}else if(event.key==='Escape'){celerpCloseDiscount();}"),
                    Div(
                        Button("%", type="button", id="disc-type-pct",
                               onclick="celerpDiscType('percentage')", cls="btn btn--sm disc-type-btn"),
                        Button(currency_symbol(currency), type="button", id="disc-type-flat",
                               onclick="celerpDiscType('flat')", cls="btn btn--sm disc-type-btn"),
                        cls="disc-toggle",
                    ),
                    cls="disc-pop-row",
                ),
                Div(
                    # "Remove" once a discount exists, else "Cancel" (nothing to remove yet).
                    Button(t("btn.remove") if discount > 0.005 else t("btn.cancel"), type="button", id="disc-remove-btn",
                           onclick="celerpRemoveDiscount()", cls="btn btn--ghost btn--sm"),
                    Button(t("btn.apply"), type="button", onclick="celerpApplyDiscount()", cls="btn btn--primary btn--sm"),
                    cls="disc-pop-actions",
                ),
                id="discount-popover", cls="disc-popover",
            ),
        ] if _can_discount else []),
        _totals_pending_note,
        id="doc-total-panel", cls="total-panel", **DOC_MONEY_ATTRS,
    )
    # No-money types (production_order, transfer, audit) carry no totals panel.
    is_no_money = pol["no_money"]
    if is_no_money:
        total_panel = ""
    if pol["customs"]:
        # A shipment posts nothing, so no accounting totals - but customs cares about one
        # number, the declared value, and the draft must show what the paper will say.
        # #doc-total keeps the figure live while lines are edited (celerpUpdateTotals).
        total_panel = Div(
            Div(Span(f'{t("doc.total_declared_value")} ({currency}):', cls="total-label total-label--final"),
                Span(fmt_money(subtotal_value or 0, currency), id="doc-total", cls="total-value total-value--final"),
                cls="total-row total-row--final"),
            _totals_pending_note,
            id="doc-total-panel", cls="total-panel", **DOC_MONEY_ATTRS,
        )

    contact_label = {
        "invoice": t("documents.party_bill_to"), "purchase_order": t("documents.party_vendor"), "quotation": t("documents.party_quote_to"),
        "memo": t("documents.party_receiver"), "credit_note": t("documents.party_issued_to"), "receipt": t("th.customer"),
        "list": t("th.customer"), "bill": t("documents.party_vendor"), "consignment_in": t("documents.party_vendor"),
        "debit_note": t("documents.party_vendor"),
    }.get(doc_type, t("label.contact"))

    # Build contact detail rows - hide payment terms/outstanding for lists
    _contact_rows: list = [
        Div(Span(icon("user"), cls="section-icon"), H3(contact_label, cls="section-title"), cls="section-header"),
        Div(Div(t("doc.contact"), cls="form-label"), _cell("contact_id", contact_value), cls="form-group"),
        Div(Div(t("doc.company"), cls="form-label"), _cell("contact_company_name", doc.get("contact_company_name") or "--"), cls="form-group"),
        Div(Div(t("doc.address"), cls="form-label"), _cell("contact_billing_address", doc.get("contact_billing_address") or doc.get("contact_address")), cls="form-group"),
        Div(Div(t("doc.phone"), cls="form-label"), _cell("contact_phone", doc.get("contact_phone")), cls="form-group"),
        Div(Div(t("doc.email"), cls="form-label"), _cell("contact_email", doc.get("contact_email")), cls="form-group"),
        Div(Div(t("doc.tax_id"), cls="form-label"), _cell("contact_tax_id", doc.get("contact_tax_id")), cls="form-group"),
        Hr(cls="section-divider"),
    ]
    if not is_list and not is_no_money:
        _contact_rows.append(Div(Div(t("doc.payment_terms"), cls="form-label"), _cell("payment_terms", doc.get("payment_terms")), cls="form-group"))
    # Lists show the friendly, type-aware lifecycle label (Sent / In transit / Counting / Converted /
    # Adjusted / ...), matching the page title, not the raw spine enum. Status is lifecycle-driven,
    # so it is read-only here for lists.
    _status_field = Div(status_chip("list", _list_status_key(doc)) if is_list else
                        doc_status_badge(doc_type, status, is_overdue_document(doc, business_today(tz).isoformat())),
                        cls="meta-value")
    _contact_rows.append(Div(Div(t("doc.status"), cls="form-label"), _status_field, *_slot_badges, cls="form-group"))
    # A converted quotation points at the document it became.
    _converted_to = list_fact(doc, "converted_to") if is_list else None
    if _converted_to:
        _contact_rows.append(Div(Div(t("doc.converted_to"), cls="form-label"),
                                 A(_converted_to.split(":", 1)[-1], href=safe_url(doc_href(_converted_to)), cls="table-link"),
                                 cls="form-group"))
    # Currency row: always show (except money-less internal docs); rate row only when foreign.
    # Shipping documents keep it - the commercial invoice declares values in this currency.
    if not is_no_money or pol["customs"]:
        _contact_rows.append(Div(Div(t("doc.currency"), cls="form-label"), _cell("currency", currency), cls="form-group"))
        if currency != company_currency:
            _rate_val = doc.get("conversion_rate")
            _rate_display = str(_rate_val) if _rate_val else "--"
            _contact_rows.append(Div(Div(t("label.conversion_rate"), cls="form-label"), _cell("conversion_rate", _rate_display), cls="form-group"))
        if not is_list and doc_type not in _NO_OUTSTANDING_DOC_TYPES and outstanding_value is not None:
            _outstanding_hint = P(t("doc.memo_outstanding_hint"), cls="form-hint") if doc_type == "memo" else ""
            _contact_rows.append(Div(Div(t("doc.outstanding"), cls="form-label"), Span(fmt_money(outstanding_value or 0, currency), id="doc-outstanding", cls="meta-value", **DOC_MONEY_ATTRS), _outstanding_hint, cls="form-group"))

    source_ref = doc.get("source_po_ref") or doc.get("source_proforma_ref")
    if source_ref == ref or (is_draft and doc.get("revert_count")):
        source_ref = None

    # Cards show an empty value as "Not set" (CSS reads the word from this variable, so a cell's
    # own value, the one its editor opens with, stays empty).
    _not_set_var = f"--not-set:{css_string(t('doc.not_set'))}"
    _party_summary = (_resolve_contact_display(doc, "contact_id").replace("--", "")
                      or doc.get("contact_company_name") or t("doc.not_set"))
    _doc_files = _enrich_doc_files(doc)
    _pay_el = _payment_section(doc, bank_accounts=bank_accounts, is_operator=_can_pay, targets=note_targets, tz=tz,
                         chart_accounts=chart_accounts, fund_open=fund_open)
    _pay_el = "" if getattr(_pay_el, "tag", "") == "span" else _pay_el
    _payment_count = len([p for p in (doc.get("payments") or []) if p.get("status") != "deleted"])
    _type_tab_title = (t("doc.tab_applications") if doc_type in _NOTE_TARGETS else t("documents.payments"))
    _line_balance = _line_balance_section(doc)
    if _line_balance:
        _type_tab_title = t(f"doc.tab_{_LINE_BALANCE_KINDS[doc_type]}")
    _is_sub_template = doc_type in ("subscription_invoice", "subscription_po")
    # The primary action of an issued invoice, bill or credit memo is its own payment or apply
    # form further down; the header points to it (the form keeps its own permission check).
    _primary_fallback = None
    if (doc_type in _POSTING_DOC_TYPES and status not in UNISSUED_STATUSES
            and _can_pay and _pay_due > 0 and not suppress_doc_actions):
        _note = _NOTE_TARGETS.get(doc_type)
        _primary_fallback = A(t(_note["apply_title"]) if _note else t("btn.record_payment"),
                              href="#doc-payments", cls="btn btn--primary")

    # Draft numbers are provisional (a new contiguous number is assigned on finalize), so they are
    # read-only with an explanatory tooltip. Once finalized, the number is editable (manual override).
    _number = (Div(format_value(ref, "text"), title=t("doc.ref_draft_tooltip"), cls="editable-cell editable-cell--locked")
               if is_draft else _cell("ref_id", ref))
    _strip = _doc_summary_strip(doc, currency, _cell, outstanding_value, original,
                                doc.get("price_list") or (DEFAULT_PRICE_LIST_NAME if is_list and list_type == "quotation" else None),
                                locations, number=_number, item_locations=item_locations,
                                line_count=line_total)
    return Div(
        list_type_selector,
        Div(
            Div(*_header_actions([*(extra_left_actions or []), *action_btns_left, *action_btns_right,
                                  *(extra_right_actions or [])], _primary_fallback),
                cls="doc-actions-left"),
            Div(Div(*action_btns_print, cls="doc-actions-print"), cls="doc-actions-right-group"),
            cls="doc-actions",
        ) if (action_btns_left or action_btns_right or action_btns_print or extra_left_actions
              or extra_right_actions or _primary_fallback) else "",
        _strip,
        _void_callout(void_event, tz) if status == "void" and not is_list else "",
        _tax_version_notice(doc, company_taxes or [], tz) or "",
        # Online-payment discovery: one muted line under the action row on an
        # unpaid, sendable invoice when payments are not connected. Dismissable
        # for good via localStorage (server state never sees the dismissal).
        dismissible(
            "celerp_pay_hint_dismissed",
            Span(t("pay.doc_hint"), " ", A(t("pay.send_hint_link"), href="/settings/payments", cls="auth-link")),
            cls="form-hint hint-line",
        ) if (share_enabled and not payments_on and not suppress_doc_actions
              and doc_type in ("invoice", "proforma") and not is_draft and _pay_due > 0) else "",
        # Metadata bar: Doc ID | Reference | Original (credit and debit notes) | Issue date | Due date
        # For subscription templates: show Frequency + Next Issue Date instead of Issue/Due date.
        # Where the summary strip above carries a fact (reference, original, dates) the bar leaves it
        # out, so no fact shows twice; the document number stays, its only place to be edited.
        # A stock list's strip carries its number too (INV-034), so it has no bar.
        "" if is_stock_list else Div(
            Div(Div(t("doc.doc"), cls="meta-label"),
                _number,
                Div(t("documents.converted_from", ref=source_ref), cls="meta-value meta-value--muted")
                if source_ref else None,
                cls="meta-cell"),
            # Sales documents carry the customer's reference; purchasing ones the vendor's own.
            Div(Div(t("label.reference") + ":" if doc_type in ("purchase_order", "bill", "consignment_in", "debit_note")
                    else t("doc.reference"), cls="meta-label"),
                _cell("reference", doc.get("reference")), cls="meta-cell") if not (_strip or is_stock_list) else "",
            (fund_document_meta(_fv) if _fv and doc.get("origin") else ""),
            (Div(Div(t("doc.original_label", doc_type=doc_type_label(original.get("doc_type", ""))), cls="meta-label"),
                 A(original.get("ref_id") or original.get("doc_number") or doc["original_doc_id"],
                   href=safe_url(doc_href(doc["original_doc_id"]))),
                 cls="meta-cell") if original and not _strip else ""),
            *(subscription_meta_cells(doc) if _is_sub_template else (
                () if _strip else (
                    Div(Div(t("doc.issue_date"), cls="meta-label"), _cell("issue_date", issue_date_value), cls="meta-cell"),
                    Div(Div(t("doc.due_date"), cls="meta-label"), _cell("due_date", due_date_value), cls="meta-cell")
                    if not is_list else ""))),
            cls="doc-meta-bar",
        ),
        "" if is_list else
        pack_fields_card(f"/docs/{doc.get('id') or doc.get('entity_id')}", "document", settings or {},
                         doc.get("attributes"), doc.get("field_messages"),
                         read_only=is_void or not role_has_permission(settings or {}, role, "edit_documents")),
        # From (closed: it rarely changes), then the party with its shipping (open). Each says
        # what it holds in one line while closed; an empty value reads "Not set".
        section_card(
            t("page.from"),
            Div(Div(t("doc.company"), cls="form-label"), _cell("company_name", doc.get("company_name") or "--"), cls="form-group"),
            Div(
                Div(t("doc.address"), cls="form-label"),
                # The location picker saves to a document's routes; a list keeps the plain cell.
                _cell("company_address", unwrap_address(doc.get("company_address")) or "--") if is_void or is_list else
                _company_address_picker(entity_id, doc.get("company_address") or "", company_locations or []),
                cls="form-group",
            ),
            Div(Div(t("doc.phone"), cls="form-label"), _cell("company_phone", doc.get("company_phone") or "--"), cls="form-group"),
            Div(Div(t("doc.email"), cls="form-label"), _cell("company_email", doc.get("company_email") or "--"), cls="form-group"),
            Div(Div(t("doc.tax_id"), cls="form-label"), _cell("company_tax_id", doc.get("company_tax_id") or "--"), cls="form-group"),
            Div(Div(t("doc.website"), cls="form-label"), _cell("company_website", doc.get("company_website") or "--"), cls="form-group"),
            icon_name="building", collapsible=True, body_cls="detail-grid",
            summary=doc.get("company_name") or t("doc.not_set"), cls="doc-card-from",
            style=_not_set_var,
        ),
        "" if is_stock_list else section_card(
            contact_label,
            *_contact_rows[1:],
            Div(Span(icon("truck"), cls="section-icon"), H3(t("page.ship_to"), cls="section-title"),
                cls="detail-grid-subtitle"),
            Div(Div(t("doc.address"), cls="form-label"),
                _cell("contact_shipping_address", doc.get("contact_shipping_address") or "--")
                if (not is_draft and not is_list) or is_void else
                _ship_to_picker(entity_id, doc.get("contact_shipping_address") or "", locations or [], is_list)
                if _is_vendor_doc else
                (_contact_ship_to_picker(entity_id, doc.get("contact_shipping_address") or "", contact_shipping_addresses or [], doc.get("contact_id") or "")
                 if doc.get("contact_id") else Span("--", cls="form-value-placeholder", title=t("documents.select_customer_first"))),
                cls="form-group"),
            Div(Div(t("doc.attn"), cls="form-label"), _cell("shipping_attn", doc.get("shipping_attn")), cls="form-group"),
            icon_name="user", collapsible=True, open=True, body_cls="detail-grid",
            summary=_party_summary, cls="doc-card-party", style=_not_set_var,
        ),
        # The record's sections as tabs (GEN-065): Items first, then what applies to the type.
        detail_views([
            ("items", t("doc.tab_items"), None, (
                # Shipping documents: a full-width Shipment section right above the lines.
                # The draft carries EVERY field the printouts need (draft shows more, the
                # papers subtract), laid out as one unmissable grid.
                (Div(
                    Div(Span(icon("package"), cls="section-icon"), H3(t("page.shipment"), cls="section-title"), cls="section-header"),
                    P(t("shipment.section_hint"), cls="section-hint"),
                    Div(*_shipment_fields(doc, entity_id, is_draft), cls="shipment-grid"),
                    cls="doc-section",
                ) if pol["customs"] else ""),
                # Inventory action button - appears just above the line items section, aligned right
                Div(
                    _receive_return_el or "",
                    cls="doc-inventory-action",
                ) if _receive_return_el else "",
                # Line items + price list bar
                Div(
                    lines_section,
                    # Widths are saved per list_type: the three list types have different column sets, so
                    # one shared table name would let one type's saved widths corrupt another's layout.
                    col_resize_script(
                        "table.doc-lines",
                        table := f"doc_lines_{doc_type}" + (f"_{list_type}" if is_list and list_type else ""),
                        (column_prefs or {}).get(table),
                    ),
                    cls="doc-section doc-section--lines",
                ),
                # Totals (a quotation's valid-until is in the summary strip, where it is edited)
                Div(
                    total_panel,
                    cls="doc-section doc-section--totals",
                ),
            )),
            ("type", _type_tab_title, None if _line_balance else _payment_count, (_line_balance, _pay_el)),
            ("terms", t("doc.tab_terms_notes"), None, (
                # Terms & Conditions + Note to customer (2 columns). Both are customer-facing, so an
                # internal money-less doc (production order) hides them - it uses the Internal Notes
                # section below instead.
                ("" if is_no_money else Div(
                    Div(
                        Div(Span(icon("file-text"), cls="section-icon"), H3(t("page.terms_conditions"), cls="section-title"), cls="section-header"),
                        *(_tc_dropdown(entity_id, doc, tc_templates or [], doc_type, is_draft) if is_draft and not is_list else [
                            Div(Div(t("doc.template"), cls="form-label"), P(doc.get("terms_template") or "--", cls="meta-value"), cls="form-group"),
                        ]),
                        Div(
                            Div(t("doc.terms_text"), cls="form-label"),
                            Textarea(doc.get("terms_text") or "", name="terms_text", rows="4",
                                     placeholder=t("documents.terms_placeholder"), cls="form-input",
                                     hx_post=f"{_base}/field/terms_text",
                                     hx_trigger="blur", hx_swap="none") if is_draft
                            else Div(doc.get("terms_text") or "--", cls="meta-value"),
                            cls="form-group",
                        ),
                        cls="doc-section doc-section--half",
                    ),
                    Div(
                        Div(Span(icon("message-square"), cls="section-icon"),
                            H3(t("page.note_to_vendor") if _is_vendor_doc else t("page.note_to_customer"), cls="section-title"),
                            cls="section-header"),
                        P(t("doc.printed_on_pdf"), cls="section-hint"),
                        Div(
                            Textarea(doc.get("customer_note") or "", name="customer_note", rows="4",
                                     placeholder=t("documents.vendor_note_placeholder" if _is_vendor_doc else "documents.customer_note_placeholder"), cls="form-input",
                                     hx_post=f"{_base}/field/customer_note",
                                     hx_trigger="blur", hx_swap="none") if is_draft
                            else Div(doc.get("customer_note") or EMPTY, cls="meta-value"),
                            cls="form-group",
                        ),
                        cls="doc-section doc-section--half",
                    ),
                    cls="doc-row",
                )),
            )),
            ("internal", t("doc.tab_internal"), None, (
                # Internal information: shown in its tab or card, under what it is not shown to
                "" if is_stock_list else P(t("doc.not_visible_to_vendor") if _is_vendor_doc else t("doc.not_visible_to_customer"),
                                           cls="section-hint"),
                Div(
                        Div(
                            Div(Span(icon("notebook-pen"), cls="section-icon"), H3(t("page.internal_notes"), cls="section-title"), cls="section-header"),
                            _shared_notes_tab(
                                entity_id=entity_id,
                                notes=notes or [],
                                add_url=f"{_base}/notes",
                                edit_url=f"{_base}/notes/{{note_id}}/edit",
                                delete_url=f"{_base}/notes/{{note_id}}",
                                refresh_target=f"#notes-section-{_safe_id(entity_id)}",
                                note_field="note",
                                author_field="author_name",
                                tz=tz,
                            ),
                            cls="doc-section doc-section--half",
                            id=f"notes-section-{_safe_id(entity_id)}",
                        ),
                        (Div(
                            Div(Span(icon("handshake"), cls="section-icon"), H3(t("page.sales_commissions"), cls="section-title"), cls="section-header"),
                            P(t("doc.commission_agent_and_fee_for_this_document_agent_m"), cls="section-hint"),
                            Div(Div(Div(t("doc.commission_agent"), cls="form-label"), _cell("commission_contact_id", _resolve_contact_display(doc, "commission_contact_id")), cls="form-group"),
                                Div(Div(t("doc.commission"), cls="form-label"), _cell("commission_rate_pct", doc.get("commission_rate_pct")), cls="form-group"),
                                cls="detail-grid", style=_not_set_var),
                            cls="doc-section doc-section--half",
                        ) if not (_is_vendor_doc or is_stock_list) else ""),
                        cls="doc-row",
                ),
            )),
            ("related", t("documents.related_records"), None, (
                # --- Related records (what this was created from, and what from it) ---
                Div(id=_related_dom_id(entity_id),
                    hx_get=f"{_base}/related",
                    hx_trigger="load",
                    hx_swap="outerHTML"),
            )),
            ("files", t("label.files"), len(_doc_files), (
                # --- Attachments section ---
                _doc_files_section("list" if is_list else "doc", entity_id, _doc_files, doc=doc),
            )),
            ("gl", t("doc.tab_gl_impact"), None, (
                # --- GL Impact section (accounting permission only) ---
                (Div(id=_gl_impact_dom_id(entity_id),
                     hx_get=f"{_base}/gl-impact",
                     hx_trigger="load",
                     hx_swap="outerHTML")
                 if doc_type not in TEMPLATE_DOC_TYPES and role_has_permission(settings or {}, role, "view_financial_reports") else ""),
            )),
            ("history", t("documents.history"), None, (
                # --- History / Activity section ---
                Div(id=f"doc-history-{entity_id.replace(':', '-').replace('/', '-')}",
                    hx_get=f"{_base}/history?page=1",
                    hx_trigger="load",
                    hx_swap="outerHTML"),
            )),
        ], label=t("doc.sections")),
        cls="doc-detail doc-detail--gc" + (" doc-detail--void" if status == "void" else ""),
    )


def _related_dom_id(entity_id: str) -> str:
    return "doc-related-" + entity_id.replace(":", "-").replace("/", "-")


def _related_row(r: dict, relation: str) -> FT:
    """One related record: its number (a link when the reader may open it), how it relates to
    this one ("Source quotation", "Created invoice"), date, status as a chip and amount. A reference
    with no record behind it (a proforma or PO number) is text. ``relation``: source or created."""
    number = str(r.get("number") or EMPTY)
    linked = r.get("linked") and r.get("id")
    kind = str(r.get("type") or "")
    status = r.get("status")
    chip = status_chip(kind if r.get("entity_type") == "doc" else None, str(status)) if status else ""
    total = r.get("total")
    return Tr(
        Td(A(number, href=doc_href(r["id"]), cls="table-link") if linked else number),
        Td(t(f"documents.related_{relation}", type=_noun(doc_type_label(kind))) if kind else EMPTY),
        Td(str(r.get("date") or "")[:10] or EMPTY),
        Td(chip or EMPTY),
        Td(fmt_money(total, r.get("currency")) if total not in (None, "") else EMPTY, cls="cell--number"),
    )


def _doc_related_section(data: dict, entity_id: str) -> FT:
    """The Related records card: what this record was created from and what was created from it,
    in one table, the source records first."""
    heading = Div(Span(icon("link"), cls="section-icon"), H3(t("documents.related_records"), cls="section-title"),
                  cls="section-header")
    rows = [_related_row(r, "source") for r in data.get("created_from") or []] \
        + [_related_row(r, "created") for r in data.get("created_to") or []]
    body = Table(
        Thead(Tr(Th(t("th.document")), Th(t("th.type")), Th(t("th.date")), Th(t("th.status")),
                 Th(t("label.amount"), cls="cell--number"))),
        Tbody(*rows),
        cls="data-table doc-card-table") if rows else P(t("documents.related_none"), cls="empty-state-msg")
    return Div(heading, body, id=_related_dom_id(entity_id), cls="doc-section", data_pane_count=len(rows))


def _gl_impact_dom_id(entity_id: str) -> str:
    return "doc-gl-impact-" + entity_id.replace(":", "-").replace("/", "-")


# Drafts of these post when they are issued; a draft of anything else (a quotation, a
# list) never reaches the books, so it gets the plain "does not affect" message.
_POSTING_DOC_TYPES = ("invoice", "credit_note", "debit_note", "bill")


def _gl_entry_heading(entry: dict, doc_ref: str) -> str:
    """What an entry was posted for, in the words of the activity feed: the event that posted
    it and the document number, or the entry's own memo for a posting the feed has no name for."""
    key = EVENT_TYPE_LABELS.get(entry.get("trigger") or "")
    if key:
        return f"{t(key)} {doc_ref}".strip()
    return entry.get("memo") or doc_ref


def _readable_date(value) -> str:
    """An ISO date or timestamp as "28 Oct 2026", the month in the reader's language."""
    text = str(value or "")[:10]
    try:
        y, m, d = (int(p) for p in text.split("-"))
    except ValueError:
        return text
    return f"{d} {t(f'date.month_short_{m}')} {y}"


def _gl_line_item(ln: dict) -> str:
    """What a journal line is for: the item, its quantity and unit, never the entry's raw memo."""
    if not ln.get("item"):
        return EMPTY
    qty = ln.get("quantity")
    if qty is None:
        return str(ln["item"])
    unit = display_unit(ln.get("unit")) if ln.get("unit") else ""
    return f"{ln['item']} \u00d7 {fmt_qty(qty)}{' ' + unit if unit else ''}"


def _doc_gl_impact_section(data: dict, entity_id: str, currency: str | None) -> FT:
    """One document ledger table, retaining void lines but totalling live postings only."""
    entries = data.get("entries") or []
    heading = section_header(t("documents.gl_impact"), icon_name="book-open")
    if not entries:
        draft = str(data.get("status") or "").lower() == "draft" and data.get("doc_type") in _POSTING_DOC_TYPES
        key = ("documents.gl_impact_list_not_posted" if _list_behavior(data.get("list_type")).posts
               else "documents.gl_impact_not_posted" if draft else "documents.gl_impact_none")
        # A document that never posts says so once, as an info callout (GEN-067).
        body = (Div(t(key), cls="flash flash--info gl-impact-none") if key == "documents.gl_impact_none"
                else P(t(key), cls="empty-state-msg"))
        return Div(heading, body, id=_gl_impact_dom_id(entity_id), cls="doc-section")
    rows = []
    debit_total = credit_total = Decimal(0)
    # Newest first, as the Journal the entry links open lists them (the API answers oldest first).
    for entry in reversed(entries):
        voided = entry.get("status") == "void"
        ref = str((entry.get("source_doc") or {}).get("doc_ref") or data.get("doc_ref") or "")
        date = _readable_date(entry.get("ts"))
        entry_no = str(entry.get("entry_no") or "")
        # What posted the entry and the document number, never an internal entry id; named once,
        # on the entry's first line.
        label = _gl_entry_heading(entry, ref) or t("documents.gl_impact_entry_for", ref=ref, date=date)
        for n, line in enumerate(entry.get("lines") or []):
            if not voided:
                debit_total = money_total((debit_total, to_decimal(line.get("debit") or 0)))
                credit_total = money_total((credit_total, to_decimal(line.get("credit") or 0)))
            rows.append(Tr(
                Td(ref or EMPTY, cls="gl-impact-source"),
                Td(A(label, href="/accounting?q=" + quote_plus(entry_no or ref or str(entry.get("je_id") or "")),
                     cls="table-link"), Span(f" {entry_no}", cls="cell--mono text-muted") if entry_no else "",
                   cls="gl-impact-entry") if n == 0 else Td("", cls="gl-impact-entry"),
                Td(date or EMPTY),
                Td(Span(t("documents.gl_impact_void").upper() if voided else t("documents.gl_impact_posted"),
                        cls="badge badge--void" if voided else "badge badge--accepted")),
                Td(f"{line.get('account') or ''} {line.get('name') or ''}".strip()),
                Td(fmt_money(line["debit"], currency) if to_decimal(line.get("debit") or 0) else EMPTY, cls="cell--number"),
                Td(fmt_money(line["credit"], currency) if to_decimal(line.get("credit") or 0) else EMPTY, cls="cell--number"),
                Td(line.get("party_name") or EMPTY),
                Td(_gl_line_item(line)),
                cls="gl-impact-row--void" if voided else "gl-impact-row--posted",
            ))
    balanced = debit_total == credit_total
    table = Table(
        Thead(Tr(Th(t("documents.gl_impact_source")), Th(t("acct.soa_kind_journal")), Th(t("th.date")),
                 Th(t("th.status")), Th(t("documents.gl_impact_account")),
                 Th(t("documents.gl_impact_debit"), cls="cell--number"),
                 Th(t("documents.gl_impact_credit"), cls="cell--number"),
                 Th(t("documents.gl_impact_party")), Th(t("th.item")))),
        Tbody(*rows),
        Tfoot(Tr(Td(t("th.total") + " (" + t("documents.gl_impact_posted") + ")", colspan="5"),
                 Td(fmt_money(debit_total, currency), cls="cell--number"),
                 Td(fmt_money(credit_total, currency), cls="cell--number"),
                 Td(Span(t("documents.gl_impact_balanced" if balanced else "acct.out_of_balance"),
                         cls="badge badge--accepted" if balanced else "badge badge--danger"), colspan="2"),
                 cls="gl-impact-totals")),
        cls="data-table doc-card-table",
    )
    return Div(heading, Div(table, cls="table-scroll-wrap"), id=_gl_impact_dom_id(entity_id), cls="doc-section")


# A status card: its label, colour, the list filter its link applies and how it reads its count
# and total from the card summary. A card linked by status counts and totals that status
# (count_by_status, total_by_status); a card linked by a flag or all_issued reads the summary
# figures the API counts with the same rule the flag lists by (_doc_flag_rules), and its total is
# a receivable figure, over issued invoices only. One label is one card everywhere, so a label
# means the same on every list and every card counts the rows its link opens.
class _DocCard(NamedTuple):
    label: str
    color: str
    link: tuple[tuple[str, str], ...]
    count: str | None = None
    total: str | None = None


# Every status a document with something still to pay, apply or make can have.
_UNPAID = ("status_in", "awaiting_payment,final,partial,sent")
_DOC_CARD_KINDS: dict[str, _DocCard] = {
    # The list with no status filter: every document but the drafts.
    "all": _DocCard("doc.all", "blue", (), count="total_count"),
    "draft": _DocCard("status.draft", "gray", (("status", "draft"),)),
    "pro_forma": _DocCard("enum.doc_status.pro_forma", "gray", (("status", "draft"),)),
    "all_issued": _DocCard("status.all_issued", "blue", (("all_issued", "1"),), "all_issued_count", "all_issued_total"),
    "awaiting_payment": _DocCard("status.awaiting_payment", "yellow", (("awaiting_only", "1"),),
                                 "awaiting_payment_count", "awaiting_payment_total"),
    "overdue": _DocCard("status.overdue", "red", (("overdue_only", "1"),), "overdue_count", "overdue_total"),
    "unfulfilled": _DocCard("status.unfulfilled", "orange", (("unfulfilled_only", "1"),), "unfulfilled_count", "unfulfilled_total"),
    "paid": _DocCard("label.paid", "green", (("paid_only", "1"),), "paid_count", "paid_total"),
    "not_restocked": _DocCard("documents.not_restocked", "orange", (("not_restocked", "1"),), "not_restocked_count"),
    "not_stocked": _DocCard("documents.not_stocked_goods", "orange", (("not_stocked", "1"),), "not_stocked_count"),
    "sent": _DocCard("doc.sent", "blue", (("status", "sent"),)),
    "partially_received": _DocCard("enum.doc_status.partially_received", "yellow", (("status", "partially_received"),)),
    "received": _DocCard("enum.doc_status.received", "green-dark", (("status", "received"),)),
    "partial_returned": _DocCard("enum.doc_status.partial_returned", "yellow", (("status", "partial_returned"),)),
    "returned": _DocCard("enum.doc_status.returned", "gray", (("status", "returned"),)),
    "open": _DocCard("connectors.open", "blue", (_UNPAID,)),
    "converted": _DocCard("status.converted", "green", (("status", "converted"),)),
    # Goods out with the customer on a memo, or in from the consignor on a consignment in.
    "out": _DocCard("status.out", "blue", (("status_in", "final,partial,partial_returned,partially_received,received,sent"),)),
    "in": _DocCard("status.in", "blue", (("status_in", "final,partially_received,received"),)),
    "closed": _DocCard("enum.doc_status.closed", "green", (("status", "closed"),)),
    # A credit memo with a balance still to apply or refund, valued at what is left of it.
    "unapplied": _DocCard("doc.unapplied", "yellow", (_UNPAID,), total="open_credit_total"),
    "applied": _DocCard("status.applied", "green", (("status", "paid"),)),
    "void": _DocCard("enum.doc_status.void", "gray", (("status", "void"),)),
}

# The status cards of each list, fixed by its document type (never by the rows), and which totals
# they show: "receivable" every card's total (the invoice list, where every row is an invoice),
# "status" the totals of the cards linked by status (one type's documents in that status) and of
# All and All issued (the statuses their links open), None none (the all-types list would add
# documents of different types and of both sides).
_ANY_TYPE_CARDS = ("all", "draft", "awaiting_payment", "overdue", "paid", "void")
_NOTE_CARDS = ("all", "draft", "all_issued", "unapplied", "applied", "void")
_DOC_CARDS: dict[str, tuple[tuple[str, ...], str | None]] = {
    "all": (_ANY_TYPE_CARDS, None),
    "invoice": (("pro_forma", "all_issued", "awaiting_payment", "overdue", "unfulfilled", "paid", "void"), "receivable"),
    "bill": (_ANY_TYPE_CARDS, "status"),
    "credit_note": (_NOTE_CARDS, "status"),
    "debit_note": (_NOTE_CARDS, "status"),
    "memo": (("all", "draft", "out", "partial_returned", "overdue", "closed", "void"), "status"),
    "consignment_in": (("all", "draft", "in", "partial_returned", "closed", "void"), "status"),
    "purchase_order": (("all", "draft", "sent", "partially_received", "received", "partial_returned", "returned", "void"), "status"),
    "production_order": (("all", "draft", "open", "void"), None),
    "typed": (_ANY_TYPE_CARDS, "status"),
}


def _doc_card_group(doc_type: str) -> str:
    return doc_type if doc_type in _DOC_CARDS else ("typed" if doc_type else "all")


def _doc_card_active(state: dict[str, str], doc_type: str) -> str | None:
    """The card whose link applies exactly the status filter the page applies, if any."""
    applied = tuple(sorted((k, state[k]) for k in _DOC_STATUS_KEYS if k != "view" and state.get(k)))
    if state.get("view") == "drafts":
        applied = (("status", "draft"),)
    elif not applied and doc_type in _ALL_ISSUED_DEFAULT_TYPES:
        applied = (("all_issued", "1"),)
    kinds, _totals = _DOC_CARDS[_doc_card_group(doc_type)]
    return next((k for k in kinds if tuple(sorted(_DOC_CARD_KINDS[k].link)) == applied), None)


def _doc_cards_unvalued(summary: dict, doc_type: str) -> int:
    """How many documents the status cards' totals leave out (unvalued in the company currency):
    every unvalued document of the card set when the cards show totals, else none."""
    return (summary.get("unvalued_count") or 0) if _DOC_CARDS[_doc_card_group(doc_type)][1] else 0


def _doc_status_cards(summary: dict | None, doc_type: str = "", state: dict[str, str] | None = None,
                      currency: str | None = None, lang: str = "en", base_url: str | None = None) -> FT:
    """The status cards _DOC_CARDS names for the list's document type, counted from the card
    summary. base_url carries the filters a card click keeps (search, dates, sort); it always
    holds a query string."""
    from celerp_docs.doc_projections import UNISSUED_STATUSES
    sm = summary or {}
    base_url = base_url or f"/docs?type={doc_type}"
    by_count, by_total = sm.get("count_by_status") or {}, sm.get("total_by_status") or {}
    kinds, totals = _DOC_CARDS[_doc_card_group(doc_type)]
    cards = []
    for kind in kinds:
        card = _DOC_CARD_KINDS[kind]
        statuses = [s for k, v in card.link if k in ("status", "status_in") for s in v.split(",")]
        if card.count:
            count, total = sm.get(card.count, 0), sm.get(card.total, 0.0) if card.total and totals == "receivable" else None
            if kind in ("all", "all_issued") and totals == "status":
                # Every listed document but the drafts (All), or but the drafts and the voids (All
                # issued, the documents its link opens), in the company currency (GEN-082).
                left_out = {"draft"} if kind == "all" else UNISSUED_STATUSES
                total = money_total(v for st, v in by_total.items() if st not in left_out)
        else:
            count = sum(by_count.get(s, 0) for s in statuses)
            # A card valued by its own figure (what is left to apply) reads that; else the face totals.
            total = (sm.get(card.total, 0.0) if card.total else
                     money_total(by_total.get(s) for s in statuses)) if totals else None
        cards.append({"label": t(card.label, lang), "count": count, "total": total, "color": card.color,
                      "_url": f"{base_url}&{urlencode(card.link)}" if card.link else base_url, "_active_key": kind})
    return status_cards(cards, base_url, _doc_card_active(state or {}, doc_type), currency=currency, show_all_card=False)


# The chips above a document list, fixed per view: (type group, view class) -> chips. The view
# class is what the list's status filter admits (_doc_view_class), so a view's chips never change
# with the rows it holds. No money chip adds documents of different types or of the two sides
# (receivable, payable): the receivable chips total issued invoices only, and a Total sums one
# type's drafts or voids. The all-types list counts its rows and states the issued-invoice figures.
_RECEIVABLE_CHIPS = ("billed", "paid", "ar", "overdue")
_UNISSUED_CHIPS = ("count", "total")
_DOC_CHIPS: dict[tuple[str, str], tuple[str, ...]] = {
    ("all", "issued"): ("documents", "issued_invoices", *_RECEIVABLE_CHIPS),
    ("all", "unissued"): ("documents",),
    ("invoice", "issued"): ("count", *_RECEIVABLE_CHIPS),
    ("invoice", "unissued"): _UNISSUED_CHIPS,
    ("typed", "issued"): ("count",),
    ("typed", "unissued"): _UNISSUED_CHIPS,
    ("no_money", "issued"): ("count",),
    ("no_money", "unissued"): ("count",),
}


def _doc_view_class(params: dict) -> str:
    """"unissued" when the list query admits only drafts or voids, else "issued" (it admits an
    issued status, alone or with drafts or voids)."""
    from celerp_docs.doc_projections import UNISSUED_STATUSES
    if params.get("all_issued"):
        return "issued"
    admitted = {params["status"]} if params.get("status") else set(filter(None, (params.get("status_in") or "").split(",")))
    return "unissued" if admitted and admitted <= UNISSUED_STATUSES else "issued"


def _doc_chip_group(doc_type: str) -> str:
    if not doc_type:
        return "all"
    if doc_type == "invoice":
        return "invoice"
    return "no_money" if doc_type in _NO_MONEY_DOC_TYPES else "typed"


def _doc_summary_line(state: dict[str, str], chips: dict, summary: dict, currency: str | None = None,
                      lang: str = "en") -> FT:
    """The /docs list footer's totals (GEN-069): the figures _DOC_CHIPS names for the view, from
    the chip summary of every row the list matches (chips), and how many documents the totals on
    the page leave out. summary is the card summary; the cards' totals may leave out more
    (_doc_cards_unvalued). It sits in #doc-content, so the live search renders it again."""
    doc_type = state.get("type", "")
    kinds = _DOC_CHIPS[(_doc_chip_group(doc_type), _doc_view_class(_doc_api_params(state, "", "", limit=None)))]
    rows = (chips.get("total_count") or 0) + (chips.get("draft_count") or 0)

    def money(key: str) -> str:
        return fmt_money(chips.get(key, 0) or 0, currency)

    count_label = t("chip.invoices", lang) if doc_type == "invoice" else None
    parts = {
        "documents": lambda: f"{t('page.documents', lang)}: {rows}",
        "issued_invoices": lambda: f"{t('chip.issued_invoices', lang)}: {chips.get('invoice_count', 0)}",
        "count": lambda: (f"{count_label}: {rows}" if count_label else
                          t("documents.doc_type_count", lang, type=doc_type_label(doc_type), count=rows)),
        "ar": lambda: f"{t('th.outstanding', lang)}: {money('ar_outstanding')}",
        # Issued invoices only: beside drafts or other types it is what was billed, not a total of the rows.
        "billed": lambda: (f"{t('chip.total' if doc_type == 'invoice' and not state.get('status_in') else 'chip.billed', lang)}: "
                           f"{money('ar_total')}"),
        "overdue": lambda: f"{t('status.overdue', lang)}: {money('overdue_total')}",
        "paid": lambda: f"{t('chip.paid', lang)}: {money('ar_paid')}",
        "total": lambda: (f"{t('chip.total', lang)}: "
                          f"{fmt_money(money_total(v or 0 for v in (chips.get('total_by_status') or {}).values()), currency)}"),
    }
    items = [Span(parts[k](), cls="doc-summary-item") for k in kinds]
    # Totals leave out documents that cannot be valued in the company currency; say how many
    # documents the totals on the page (summary and status cards) leave out. The cards count a
    # superset of the rows, so their figure covers the summary's whenever they show totals.
    chip_unvalued = (chips.get("unvalued_count") if "total" in kinds
                     else chips.get("invoice_unvalued_count") if "ar" in kinds else 0) or 0
    unvalued = max(chip_unvalued, _doc_cards_unvalued(summary, doc_type))
    if unvalued:
        items.append(Span(t("chip.not_in_totals", lang, n=unvalued), cls="doc-summary-item doc-summary-alert"))
    return Span(*items, id="docs-summary", cls="doc-summary")


# ---------------------------------------------------------------------------
# List listing-page helpers (kept for /lists table view)
# ---------------------------------------------------------------------------

def _new_list_target(list_type: str) -> tuple[str, bool]:
    """Where New List goes on a lists page filtered to ``list_type``, and whether it posts. It
    makes that type, numbered from its own counter; audits are location-bound, not blank drafts,
    so they go through the location picker."""
    if list_type == "audit":
        return "/lists/new-audit", False
    return f"/lists/create-blank?type={list_type}" if list_type in _LIST_TYPES else "/lists/create-blank", True


def _new_list_label(list_type: str, lang: str | None = None) -> str:
    """The New button on a lists page names the type it makes, so a page filtered to transfers
    never offers a New Quotation that makes a transfer."""
    if list_type == "audit":
        return t("documents.new_audit", lang)
    if list_type == "shipping_doc":
        return t("page.new_shipping_doc", lang)
    if not list_type or list_type == "quotation" or list_type not in _LIST_TYPES:
        return t("page.new_list", lang)
    return t("table.new_doc_type", lang, type=list_type_label(list_type))


def _list_columns(show_weight: bool, list_type: str = "", show_cost: bool = False) -> list[dict]:
    """The columns of the /lists table, in order: its headers and its Columns menu (GEN-096).
    The Weight column shows only when some list on the page has a weighed line. A stock list
    (INV-026) has no customer and no amount: its page shows where the goods are (From and To on
    transfers, Location otherwise) and, to a role that may see costs, their value at cost."""
    if list_type in STOCK_LIST_TYPES:
        party = ("from_location", "to_location") if list_type == "transfer" else ("stock_location",)
        value = ("cost_value",) if show_cost else ()
    else:
        party, value = ("customer",), ("amount",)
    return _table_columns("ref", "doc_type", *party, "issue_date", "items", *(("weight",) if show_weight else ()),
                          *value, "status")


def _list_table(lists: list[dict], lang: str = "en", period: tuple[str, str, str] | None = None,
                list_type: str = "", clear_url: str = "", show_cost: bool = False) -> FT:
    if not lists and clear_url:
        return Div(empty_state_cta(t("msg.no_results", lang), t("acct.filter_clear", lang), clear_url), id="list-table")
    if not lists:
        windowed = period_empty_text(period, lang)
        new_url, posts = _new_list_target(list_type)
        return Div(
            empty_state_cta(windowed or t(_LIST_EMPTY_KEYS.get(list_type, "label.no_lists_yet"), lang), _new_list_label(list_type, lang), new_url,
                            hx_post=posts, hint=None if list_type else t("lists.empty_hint", lang),
                            more=(period_all_time_link(period, lang, "btn btn--secondary"),) if windowed else ()),
            id="list-table",
        )

    # The Weight column shows only when some list on the page has a weighed line.
    show_weight = any(d.get("has_weight") for d in lists)
    columns = _list_columns(show_weight, list_type, show_cost)
    keys = {c["key"] for c in columns}

    def _row(d: dict) -> FT:
        eid = d.get("entity_id") or d.get("id", "")
        ref = d.get("ref_id") or eid
        # The listing endpoint carries the per-row rollups (item_count, total_weight and its
        # weight_unit) computed in SQL, so the table never materializes the line array. A list
        # whose lines do not all carry a weight in one unit has no total and shows a dash.
        raw_count = d.get("item_count")
        count_cell = str(int(raw_count)) if raw_count is not None else not_set_mark()
        weight = d.get("total_weight")
        weight_cell = f"{float(weight):g} {display_unit(d.get('weight_unit'))}" if weight is not None else not_set_mark()
        # A stock list's places (INV-026): where its goods are or leave from, and where they went.
        places = ", ".join(d.get("locations") or [])
        party = {"customer": d.get("customer"), "from_location": places, "to_location": d.get("to_location"),
                 "stock_location": places}
        money = {"amount": d.get("total"), "cost_value": d.get("cost_value")}
        return Tr(
            Td(A(ref, href=f"/lists/{eid}", cls="table-link"), data_col="ref"),
            Td(format_value(d.get("list_type"), "badge"), data_col="doc_type"),
            *(Td(format_cell(value), data_col=key) for key, value in party.items() if key in keys),
            Td(format_cell(d.get("date"), "date"), data_col="issue_date"),
            Td(count_cell, cls="cell--number", data_col="items"),
            *((Td(weight_cell, cls="cell--number", data_col="weight"),) if show_weight else ()),
            *(Td(format_cell(value, "money"), cls="cell--number", data_col=key) for key, value in money.items() if key in keys),
            # The label the list's own page shows (_list_status_label), computed by the index.
            Td(format_value(d.get("status_label") or d.get("status"), "badge", domain="doc_status"), data_col="status"),
            cls="data-row",
        )

    return Table(
        Thead(Tr(*_column_headers(columns))),
        Tbody(*[_row(d) for d in lists]),
        cls="data-table sticky-head",
        id="list-table",
    )


def _quotation_status_cards(summary: dict, active_key: str, base_url: str, draft_count: int,
                            draft_total: Decimal | None, issued_total: Decimal | None,
                            currency: str | None = None) -> FT:
    """The quotation cards of the design standard (GEN-095): All (every quotation but the drafts
    and the voids, the page's own view), Draft, Issued, Sent, Accepted, Expired and Void, each with
    its count and the value quoted. Issued, Sent and Accepted are the finalized quotations by the
    status they show. Nothing records a quotation as accepted or expired yet, so those two read 0."""
    by_key = summary.get("count_by_status_key") or {}
    key_totals = summary.get("total_by_status_key") or {}
    count_by_status, by_total = summary.get("count_by_status", {}), summary.get("total_by_status") or {}

    def card(key: str, label: str, color: str, count: int, total, url: str | None = None) -> dict:
        return {"label": label, "count": count, "total": to_decimal(total), "status": key, "color": color,
                **({"_url": url, "_active_key": "all_issued"} if url else {})}

    cards = [
        card("all_issued", t("doc.all"), "blue", summary.get("all_issued_count", 0), issued_total,
             f"{base_url}&all_issued=1"),
        card("draft", t("status.draft"), "gray", draft_count, draft_total),
        *[card(key, t(f"enum.doc_status.{key}"), color, by_key.get(key, 0), key_totals.get(key))
          for key, color in (("issued", "blue"), ("sent", "blue"), ("accepted", "green"))],
        card("expired", t("enum.doc_status.expired"), "red", 0, 0),
        card("void", t("enum.doc_status.void"), "gray", count_by_status.get("void", 0), by_total.get("void")),
    ]
    shown = status_cards(cards, base_url, active_key or None, currency=currency, show_all_card=False)
    unvalued = int(summary.get("unvalued_count") or 0)
    return Div(shown, P(t("chip.not_in_totals", n=unvalued), cls="doc-summary-item doc-summary-alert")) if unvalued else shown


def _list_status_cards(summary: dict, active_status: str = "", converted_to_type: str = "", base_url: str = "/lists?",
                       dates_chosen: bool = False, list_type: str = "", currency: str | None = None) -> FT:
    """base_url carries the filters a card click keeps (search, type, dates); it always holds a query string.
    The Draft card counts every draft, like the drafts view it opens, unless the user chose a date range.
    On quotations each card also shows the value quoted (GEN-070) in the company currency; a quotation
    in another currency is only counted, and the cards say how many the values leave out."""
    from celerp_docs.doc_projections import UNISSUED_STATUSES
    count_by_status = summary.get("count_by_status", {})
    draft_cnt          = count_by_status.get("draft", 0) if dates_chosen else summary.get("draft_count", 0)
    all_issued_cnt     = summary.get("all_issued_count", 0)
    memo_cnt           = summary.get("converted_to_memo_count", 0)
    invoice_cnt        = summary.get("converted_to_invoice_count", 0)
    void_cnt           = count_by_status.get("void", 0)
    valued = list_type == "quotation"
    by_total = summary.get("total_by_status") or {}

    def value(amount) -> Decimal | None:
        return to_decimal(amount) if valued else None

    draft_total   = value(by_total.get("draft") if dates_chosen else summary.get("draft_total"))
    issued_total  = value(money_total(v for st, v in by_total.items() if st not in UNISSUED_STATUSES))
    memo_total    = value(summary.get("converted_to_memo_total"))
    invoice_total = value(summary.get("converted_to_invoice_total"))
    void_total    = value(by_total.get("void"))

    if converted_to_type == "memo":
        _active_key = "converted_to_memo"
    elif converted_to_type == "invoice":
        _active_key = "converted_to_invoice"
    elif active_status == "all_issued":
        _active_key = "all_issued"
    else:
        _active_key = active_status or ""

    if list_type == "quotation":
        return _quotation_status_cards(summary, _active_key, base_url, draft_cnt, draft_total, issued_total,
                                       currency=currency)
    cards = [
        {"label": t("status.draft"),                "count": draft_cnt,      "total": draft_total,   "status": "draft",            "color": "gray"},
        {"label": t("status.all_issued"),           "count": all_issued_cnt, "total": issued_total,  "status": "all_issued",       "color": "blue",  "_url": f"{base_url}&all_issued=1",              "_active_key": "all_issued"},
        {"label": t("status.converted_to_memo"),    "count": memo_cnt,       "total": memo_total,    "status": "converted_to_memo","color": "green", "_url": f"{base_url}&converted_to_type=memo",    "_active_key": "converted_to_memo"},
        {"label": t("status.converted_to_invoice"), "count": invoice_cnt,    "total": invoice_total, "status": "converted_to_invoice","color": "green","_url": f"{base_url}&converted_to_type=invoice","_active_key": "converted_to_invoice"},
        {"label": t("enum.doc_status.void"),                 "count": void_cnt,       "total": void_total,    "status": "void",             "color": "gray"},
    ]
    # Only a quotation converts to a memo or an invoice; a page of every type holds quotations too.
    if list_type in _LIST_NAV:
        cards = [c for c in cards if not c["status"].startswith("converted_to_")]
    shown = status_cards(cards, base_url, _active_key or None, currency=currency, show_all_card=False)
    unvalued = int(summary.get("unvalued_count") or 0) if valued else 0
    if not unvalued:
        return shown
    return Div(shown, P(t("chip.not_in_totals", n=unvalued), cls="doc-summary-item doc-summary-alert"))
