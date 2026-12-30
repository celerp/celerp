# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

from __future__ import annotations

import asyncio
import csv
import io
import hashlib
import json
import math
import logging
import re
import uuid
from urllib.parse import quote, urlencode, urlsplit

logger = logging.getLogger(__name__)

from fasthtml.common import *
from starlette.datastructures import QueryParams
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

import ui.api_client as api
from ui.components.attrs import tip_attrs
from ui.components.module_off import can_open
from ui.components.deleted_items import deleted_items, deleted_label, is_deleted
from ui.components.demo_items import DEMO_ITEMS_FILTER
from ui.components.icons import icon, import_icon
from ui.api_client import APIError, _flatten_item_attrs, error_message
from ui.components.cards import detail_view_toggle, detail_views, section_card, section_header
from ui.components.item_fields import LEGACY_CORE_KEYS, core_field_key, item_detail_schema
from ui.components.files import files_error, files_section as _shared_files_section, files_session_expired
from ui.components.operation_key import kept_operation_key, operation_key_vals, required_operation_key
from ui.components.shell import base_shell, info_tip, minimal_shell, module_active, page_header, search_help, toast_header, page_title
from ui.components.list_page import filter_field, list_footer, list_page_header, list_selection_line, list_toolbar, more_filters, select_field
from ui.components.encode import (
    as_js,
    call,
    EVENT,
    html_response,
    inert_media_type,
    js_value,
    raw_html,
    safe_url,
    THIS,
)
from ui.components.table import selection_view, even_rows, shows_empty, fmt_money, data_table, search_bar, pagination, per_page_value, EMPTY, empty_mark, not_set_mark, breadcrumbs, status_cards, empty_state_cta, add_new_option, searchable_select, currency_symbol, SERVER_FILTER_JS, filter_th, sortable_th, table_pager, COLUMN_FILTER_JS, ENHANCED_TABLE_JS, date_range_filter, display_enum, display_unit, doc_href, status_chip
from ui.config import get_token as _token, get_role as _get_role
from celerp.services import import_stage
from celerp.services.ledger_display import run_reference
from celerp.services.record_quantities import extra_to_receive, run_outputs
from ui.security import attachment_sender, not_permitted_redirect
from celerp.services.permissions import missing_permission_text, role_has_permission
from celerp.accounting_roles import INCOME_ACCOUNT_FIELD, RECOGNIZE_FIELD
from ui.components.posting_accounts import income_account_view
from ui.routes.recognition import flag_view
from ui.module_slots import (
    connected_connector_ids, module_contribution_visible, required_connectors, visible_slot_contributions,
)
from celerp.services.cost_visibility import COST_ITEM_KEYS
from celerp.services.field_schema import AMOUNT_EDIT_GATED_KEYS, COST_SCHEMA_KEYS, SYSTEM_ITEM_KEYS, builtin_label_keys, cost_columns, out_of_category_keys, out_of_category_refusal
from celerp.services.field_schema import union_category_attr_keys as _union_category_attr_keys
from celerp.services.pricing import DEFAULT_PRICE_LIST_NAME, PRICE_LISTS_FALLBACK, is_cost_list_name, is_derived, is_price_item_key, price_key, price_lists_in, resolve_price, stored_price
from celerp.events.schemas import _WORKFLOW_TIME_UNITS
from celerp.importers.tabular import known_headers
from celerp.services.goods_cost import GOODS_COST_UNKNOWN
from celerp.services.money import currency_dp, money_total, rate_dp, to_decimal, to_float
from celerp.services.lot_origin import is_draft
from celerp.output.doc_print import fmt_rate, input_money, input_rate
from ui.i18n import t, t_or, get_lang, is_rtl, field_label, price_list_label, category_label, category_labels, refusal_text, doc_type_label
from celerp.services.units import format_qty, is_weight_unit, is_pieces_unit
from celerp.services.line_measures import FULL, proposed_sell_qty, splitting_allowed, stored_sell_qty
from celerp_inventory.services import (
    COST_REVIEW_FILTER,
    apply_source_semantics,
    build_item_import_spec,
    CostVersionStale,
    CostRefused,
    CostTotalBelowLanded,
    cost_written_back,
    goods_cost_known,
    parse_cost,
    is_item_field_key,
    importable_price_lists,
    item_price_mutex_groups,
    source_header_semantics,
)

_DEFAULT_PER_PAGE = 50



def _sp_static_td(val, num: bool = False) -> FT:
    """Static (non-editable) split-preview table cell; num right-aligns per HTML/CSS rule 4a."""
    return Td(val, cls="sp-td sp-td--num" if num else "sp-td")

# Shared live-delta helper, injected on the split surfaces that show a net gain/loss badge:
# the split preview table (used by both the bulk-split preview and the item-detail split
# card) and the transform preview badge. One definition, one term for the sum-and-subtract
# math: delta = parcel weight - sum of the elements marked data-delta-weight. Which elements
# carry that marker is a template decision per surface:
#   - split preview table: marks BOTH the mother's post-split element and each child's
#     outgoing element, so delta = original - (mother_post + children) = the net gain/loss,
#     non-zero only when the mother is edited independently or the children exceed it.
#   - transform preview: marks the child's outgoing element alone (trim-loss, parent_in -
#     child_out, not net gain/loss).
# Parcel weight comes from data-parent-weight (or data-parent-qty when the parcel is
# weight-sold, data-sell-by-weight="1"). The previews open with prefilled child weights and
# show a value immediately.
_SPLIT_DELTA_JS = """
function _updateSplitDelta(form) {
  var deltaEl = form.querySelector('.sp-delta-val');
  if (!deltaEl) return;
  var wDec = parseInt(form.dataset.weightDecimals || '2', 10);
  // Parcel weight: data-parent-weight, falling back to data-parent-qty for a weight-sold
  // parcel where quantity IS the weight (data-sell-by-weight="1").
  var parentWeight = parseFloat(form.dataset.parentWeight);
  if (isNaN(parentWeight) && form.dataset.sellByWeight === '1') {
    parentWeight = parseFloat(form.dataset.parentQty);
  }
  function setDelta(txt, negative) {
    deltaEl.textContent = txt;
    var badge = deltaEl.closest('.sp-delta');
    if (badge) badge.classList.toggle('cell--negative', !!negative);
  }
  // The template marks whichever elements carry the surface's split-weight terms with
  // data-delta-weight; this function only sums the marker, never a field name, so which
  // elements are marked (child only, or mother-post-split plus children) is a template
  // decision per surface, not a branch here.
  var sumW = 0;
  form.querySelectorAll('[data-delta-weight]').forEach(function(el) {
    var raw = (el.value !== undefined ? el.value : el.textContent);
    var v = parseFloat(raw);
    if (!isNaN(v)) sumW += v;
  });
  if (isNaN(parentWeight)) { setDelta('--', false); return; }
  var rounded = parseFloat((parentWeight - sumW).toFixed(wDec));  // own unclamped subtraction, never Math.max
  setDelta(rounded.toFixed(wDec), rounded < 0);
}
"""

_BULK_SPLIT_JS = """
function validateSplitInputs(form) {
  var fields = form.matches('[data-validates-split]') ? form.querySelectorAll('[name="child_qty"]') : [];
  for (var input of fields) {
    if (!Number.isFinite(Number(input.value)) || !input.value.trim() || Number(input.value) <= 0) {
      input.setCustomValidity(form.dataset.invalidQty); input.focus(); input.reportValidity(); return false;
    }
  }
  return true;
}
if (!window._splitValidationInstalled) {
  window._splitValidationInstalled = true;
  document.addEventListener('input', function(e) { if(e.target.setCustomValidity) e.target.setCustomValidity(''); });
  document.addEventListener('keydown', function(e) {
    var form=e.target.closest('form[data-validates-split]');
    if(e.key==='Enter' && form && !validateSplitInputs(form)) { e.preventDefault(); e.stopImmediatePropagation(); }
  }, true);
  document.addEventListener('submit', function(e) {
    var form=e.target.closest('form[data-validates-split]');
    if(form && !validateSplitInputs(form)) { e.preventDefault(); e.stopImmediatePropagation(); }
  }, true);
}

function _setMotherQty(form, val, decimals) {
  // Mother qty is now an editable input; update its value reactively.
  // Only updates if the user has NOT manually edited the mother qty field.
  if (form.dataset.motherEdited === 'true') return;
  var inp = form.querySelector('.mother-qty-input');
  if (inp) inp.value = val.toFixed(decimals);
}
function _sumInputs(form, sel) {
  // Sum the numeric value/textContent of every element matching sel (N children).
  var total = 0;
  form.querySelectorAll(sel).forEach(function(el) {
    var raw = (el.value !== undefined ? el.value : el.textContent);
    var v = parseFloat(raw);
    if (!isNaN(v)) total += v;
  });
  return total;
}
function _updateSplitTotals(form) {
  // Sum QTY, Weight, Pieces across mother + all child rows and update tfoot cells.
  var decimals = parseInt(form.dataset.unitDecimals || '0', 10);
  var weightDecimals = parseInt(form.dataset.weightDecimals || '2', 10);
  // QTY total
  var qtyTotal = form.querySelector('.sp-total-qty');
  if (qtyTotal) {
    var motherQtyEl = form.querySelector('.mother-qty-input');
    var motherQty = motherQtyEl ? (parseFloat(motherQtyEl.value) || 0) : 0;
    qtyTotal.textContent = (motherQty + _sumInputs(form, '[name="child_qty"]')).toFixed(decimals);
  }
  // Weight total: each child row carries either an editable input or a static display.
  var weightTotal = form.querySelector('.sp-total-weight');
  if (weightTotal) {
    var mwEl = form.querySelector('.mother-weight-display');
    var mw = mwEl ? (parseFloat(mwEl.textContent) || 0) : 0;
    var cw = _sumInputs(form, '[name="child_weight"]') + _sumInputs(form, '.child-weight-display');
    weightTotal.textContent = (mw + cw).toFixed(weightDecimals);
  }
  // Pieces total
  var piecesTotal = form.querySelector('.sp-total-pieces');
  if (piecesTotal) {
    var mpEl = form.querySelector('.mother-pieces-display');
    var mp = mpEl ? (parseInt(mpEl.textContent) || 0) : 0;
    var cp = _sumInputs(form, '[name="child_pieces"]') + _sumInputs(form, '.child-pieces-display');
    piecesTotal.textContent = String(mp + cp);
  }
  // Sync hidden inputs so form submission carries mother weight for server override.
  var mwHidden = form.querySelector('[name="mother_weight"]');
  if (mwHidden) {
    var mwDisp = form.querySelector('.mother-weight-display');
    if (mwDisp) mwHidden.value = mwDisp.textContent.trim();
  }
  _updateSplitDelta(form);
}
function splitRecalc(form) {
  // Shared recompute after a child changes, is added, or is removed: derive the mother
  // from parentQty minus the sum of all children (unless the mother is user-owned), keep
  // the mother weight/pieces displays in step, then refresh totals and delta.
  if (!form) return;
  if (form.dataset.motherEdited !== 'true') {
    var parentQty = parseFloat(form.dataset.parentQty || '0');
    var decimals = parseInt(form.dataset.unitDecimals || '0', 10);
    var weightDecimals = parseInt(form.dataset.weightDecimals || '2', 10);
    var motherQty = Math.max(0, parentQty - _sumInputs(form, '[name="child_qty"]'));
    _setMotherQty(form, motherQty, decimals);
    var sellByType = form.dataset.sellByType;
    // The sell-by dimension IS the qty, so its mother display mirrors the derived mother qty.
    if (sellByType === 'weight') {
      var mwSell = form.querySelector('.mother-weight-display');
      if (mwSell) mwSell.textContent = motherQty.toFixed(weightDecimals);
    } else if (sellByType === 'pieces') {
      var mpSell = form.querySelector('.mother-pieces-display');
      if (mpSell) mpSell.textContent = String(Math.round(motherQty));
    }
    // Any dimension that is NOT the sell-by unit is independent: derive its mother display from
    // that dimension's own parent total minus the sum of its children so it stays live too.
    if (sellByType !== 'weight') {
      var parentWeight = parseFloat(form.dataset.parentWeight);
      if (!isNaN(parentWeight)) {
        var mwd = form.querySelector('.mother-weight-display');
        if (mwd) mwd.textContent = Math.max(0, parentWeight - _sumInputs(form, '[name="child_weight"]')).toFixed(weightDecimals);
      }
    }
    if (sellByType !== 'pieces') {
      var parentPieces = parseFloat(form.dataset.parentPieces);
      if (!isNaN(parentPieces)) {
        var mpd = form.querySelector('.mother-pieces-display');
        if (mpd) mpd.textContent = String(Math.round(Math.max(0, parentPieces - _sumInputs(form, '[name="child_pieces"]'))));
      }
    }
  }
  _updateSplitTotals(form);
}
function splitAddChild(btn) {
  // Clone the server-rendered <template> child row, append it, recompute, focus its qty.
  var form = btn.closest('form');
  if (!form) return;
  var tpl = form.querySelector('.split-child-template');
  var tbody = form.querySelector('.split-preview-table tbody');
  if (!tpl || !tbody) return;
  // The template wraps its child row in <table><tbody> so the server HTML parser keeps the
  // <tr> intact; extract that <tr> and append it, or it nests a whole <table> in one column.
  var frag = tpl.content.cloneNode(true);
  var tr = frag.querySelector('tr');
  if (!tr) return;
  tbody.appendChild(tr);
  splitRecalc(form);
  var rows = tbody.querySelectorAll('tr');
  var last = rows[rows.length - 1];
  var inp = last ? last.querySelector('[name="child_qty"]') : null;
  if (inp) inp.focus();
}
function splitRecalcMotherWeight(input) {
  // oninput on an editable child weight: recompute via the shared helper. Never write
  // input.value here, which would destroy a decimal being typed.
  var form = input.closest('form');
  if (!form) return;
  splitRecalc(form);
}
function splitClampWeight(input) {
  // onblur clamp for an editable child weight; a single child is upper-bounded at the parent
  // weight, over-split across N children is left for the server to reject (GDR 2e).
  var form = input.closest('form');
  if (!form) return;
  var parentWeight = parseFloat(form.dataset.parentWeight || '0');
  var decimals = parseInt(form.dataset.weightDecimals || '2', 10);
  var childVal = Math.min(Math.max(0, parseFloat(input.value) || 0), parentWeight);
  input.value = childVal.toFixed(decimals);
  splitRecalc(form);
}
function splitRecalcMotherPieces(input) {
  // oninput on an editable child pieces count: recompute via the shared helper. Never write
  // input.value here.
  var form = input.closest('form');
  if (!form) return;
  splitRecalc(form);
}
function splitClampPieces(input) {
  // onblur clamp for an editable child pieces count.
  var form = input.closest('form');
  if (!form) return;
  var parentPieces = parseFloat(form.dataset.parentPieces || '0');
  var motherEdited = form.dataset.motherEdited === 'true';
  var childP = motherEdited
    ? Math.max(0, Math.round(parseFloat(input.value) || 0))
    : Math.min(Math.max(0, Math.round(parseFloat(input.value) || 0)), Math.max(0, parentPieces - 1));
  input.value = String(childP);
  splitRecalc(form);
}
function bulkSplitAutoLoad() {
  var checked = document.querySelector('.row-select:checked');
  if (!checked) return;
  var entityId = checked.dataset.entityId || checked.value;
  if (!entityId) return;
  var url = '/api/items/bulk/split-preview?entity_id=' + encodeURIComponent(entityId);
  htmx.ajax('GET', url, { target: '#bulk-split-preview', swap: 'innerHTML' })
    .then(function() { if (window.htmx) htmx.process(document.getElementById('bulk-split-preview')); });
}
function bulkSplitMotherQtyChanged(input) {
  // Mother qty manually edited: mark form so child-change handlers never overwrite it.
  var form = input.closest('form');
  if (!form) return;
  form.dataset.motherEdited = 'true';
  var decimals = parseInt(form.dataset.unitDecimals || '0', 10);
  var epsilon = decimals > 0 ? Math.pow(10, -decimals) : 1;
  var motherQty = Math.max(epsilon, parseFloat(input.value) || epsilon);
  input.value = motherQty.toFixed(decimals);
  // For weight-unit items qty IS weight: keep mother-weight-display in sync.
  if (form.dataset.sellByType === 'weight') {
    var weightDecimals = parseInt(form.dataset.weightDecimals || '2', 10);
    var mw = form.querySelector('.mother-weight-display');
    if (mw) mw.textContent = motherQty.toFixed(weightDecimals);
  }
  // For piece-unit items qty IS pieces: keep mother-pieces-display in sync.
  if (form.dataset.sellByType === 'pieces') {
    var mp = form.querySelector('.mother-pieces-display');
    if (mp) mp.textContent = String(Math.round(motherQty));
  }
  _updateSplitTotals(form);
}
function bulkSplitChildQtyChanged(input) {
  var form = input.closest('form');
  if (!form) return;
  var parentQty = parseFloat(form.dataset.parentQty || '0');
  var decimals = parseInt(form.dataset.unitDecimals || '0', 10);
  var epsilon = decimals > 0 ? Math.pow(10, -decimals) : 1;
  var motherEdited = form.dataset.motherEdited === 'true';
  // Clamp a single child at the parent budget unless the mother is user-owned; the mother is
  // derived from the sum of ALL children in splitRecalc.
  var childQty = motherEdited
    ? Math.max(0, parseFloat(input.value) || 0)
    : Math.min(Math.max(0, parseFloat(input.value) || 0), parentQty - epsilon);
  input.value = childQty.toFixed(decimals);
  var row = input.closest('tr');
  // For piece-unit items qty and pieces are the same: mirror this row's pieces cell.
  if (form.dataset.sellByType === 'pieces' && row) {
    var piecesInput = row.querySelector('[name="child_pieces"]');
    if (piecesInput) { piecesInput.value = Math.round(childQty); }
    var childPiecesDisplay = row.querySelector('.child-pieces-display');
    if (childPiecesDisplay) { childPiecesDisplay.textContent = String(Math.round(childQty)); }
  }
  // For weight-unit items qty IS the weight: mirror this row's weight cell.
  if (form.dataset.sellByType === 'weight' && row) {
    var weightDecimals = parseInt(form.dataset.weightDecimals || '2', 10);
    var weightInput = row.querySelector('[name="child_weight"]');
    if (weightInput) { weightInput.value = childQty.toFixed(weightDecimals); }
    var childWeightDisplay = row.querySelector('.child-weight-display');
    if (childWeightDisplay) { childWeightDisplay.textContent = childQty.toFixed(weightDecimals); }
  }
  splitRecalc(form);
}
function bulkSplitChildPiecesChanged(input) {
  var form = input.closest('form');
  if (!form || form.dataset.sellBy !== 'piece') return;
  var decimals = parseInt(form.dataset.unitDecimals || '0', 10);
  var motherEdited = form.dataset.motherEdited === 'true';
  var parentPieces = parseFloat(form.dataset.parentPieces || form.dataset.parentQty || '0');
  var childPieces = motherEdited
    ? Math.max(0, Math.round(parseFloat(input.value) || 0))
    : Math.min(Math.max(0, Math.round(parseFloat(input.value) || 0)), Math.round(parentPieces) - 1);
  input.value = String(childPieces);
  var row = input.closest('tr');
  var qtyInput = row ? row.querySelector('[name="child_qty"]') : null;
  if (qtyInput) { qtyInput.value = childPieces.toFixed(decimals); }
  splitRecalc(form);
}
function bulkSplitChildWeightChanged(input) {
  var form = input.closest('form');
  if (!form) return;
  if (form.dataset.sellByType !== 'weight') return;
  var parentWeight = parseFloat(form.dataset.parentWeight || '0');
  var weightDecimals = parseInt(form.dataset.weightDecimals || '2', 10);
  var decimals = parseInt(form.dataset.unitDecimals || weightDecimals, 10);
  var motherEdited = form.dataset.motherEdited === 'true';
  var childWeight = motherEdited
    ? Math.max(0, parseFloat(input.value) || 0)
    : Math.min(Math.max(0, parseFloat(input.value) || 0), parentWeight);
  input.value = childWeight.toFixed(weightDecimals);
  var row = input.closest('tr');
  var qtyInput = row ? row.querySelector('[name="child_qty"]') : null;
  if (qtyInput) { qtyInput.value = childWeight.toFixed(decimals); }
  splitRecalc(form);
}
function bulkSplitSkuChanged(input) {}
function bulkSplitSubmit(formEl) {
  if (!validateSplitInputs(formEl)) return false;
  var existing = formEl.querySelector('input[name="entity_id"]');
  if (!existing || !existing.value) {
    var checked = document.querySelector('.row-select:checked');
    var entityId = checked ? (checked.dataset.entityId || checked.value) : '';
    if (!existing) {
      var inp = document.createElement('input'); inp.type = 'hidden'; inp.name = 'entity_id'; inp.value = entityId;
      formEl.appendChild(inp);
    } else { existing.value = entityId; }
  }
  // Disable the confirm button for the duration of the request so a double-click cannot
  // double-post; htmx:afterRequest re-enables it (e.g. when a validation error swaps back).
  var confirmBtn = formEl.querySelector('.sp-confirm-btn');
  if (confirmBtn && !confirmBtn.disabled) {
    confirmBtn.disabled = true;
    formEl.addEventListener('htmx:afterRequest', function reenable() {
      confirmBtn.disabled = false;
      formEl.removeEventListener('htmx:afterRequest', reenable);
    });
  }
  return true;
}
"""

_BULK_TRANSFORM_JS = """
function transformCostManualEdit(input) {
  input.closest('form').dataset.costOverridden = 'true';
}
function transformUnitChanged(select) {
  var form = select.closest('form');
  var unit = select.value;
  var weightTd = form.querySelector('.tr-weight-td');
  var piecesTd = form.querySelector('.tr-pieces-td');
  var weightInput = weightTd ? weightTd.querySelector('input') : null;
  var piecesInput = piecesTd ? piecesTd.querySelector('input') : null;
  var weightUnits = (form.dataset.weightUnits || '').split(',').filter(Boolean);
  var qtyInput = form.querySelector('[name="child_qty"]');
  var qtyVal = qtyInput ? qtyInput.value : '0';
  if (weightUnits.indexOf(unit) !== -1) {
    if (weightInput) { weightInput.value = qtyVal; weightInput.disabled = true; weightInput.classList.add('tr-locked'); }
    if (piecesInput) { piecesInput.disabled = false; piecesInput.classList.remove('tr-locked'); }
  } else if (unit === 'piece') {
    if (piecesInput) { piecesInput.value = Math.round(parseFloat(qtyVal || '0')); piecesInput.disabled = true; piecesInput.classList.add('tr-locked'); }
    if (weightInput) { weightInput.disabled = false; weightInput.classList.remove('tr-locked'); }
  } else {
    if (weightInput) { weightInput.disabled = false; weightInput.classList.remove('tr-locked'); }
    if (piecesInput) { piecesInput.disabled = false; piecesInput.classList.remove('tr-locked'); }
  }
  _updateSplitDelta(form);
}
function transformQtyChanged(input) {
  var form = input.closest('form');
  var unitSelect = form.querySelector('[name="child_sell_by"]');
  if (unitSelect) transformUnitChanged(unitSelect);
}
function transformPreviewInit(formId) {
  var form = document.getElementById(formId);
  if (!form) return;
  var unitSelect = form.querySelector('[name="child_sell_by"]');
  if (unitSelect) transformUnitChanged(unitSelect);
}
"""




def _opt_float_field(form, key: str):
    """An optional figure typed in a form, read as typed (api.typed_amount): None when blank;
    text that is no number raises ValueError, so the caller refuses it rather than dropping it."""
    raw = str(form.get(key, "") or "").strip()
    return api.typed_amount(raw) if raw else None


def _split_table_form(preview: dict, *, action: str, target: str, form_id: str,
                      allow_add_child: bool, child_sku_editable: bool,
                      entity_id: str | None = None) -> FT:
    """Shared split-table renderer used by both the bulk-split preview and the item-detail
    split card. Reads all unit/format context from the server preview dict and emits the
    Mother row (editable qty), one or more Child rows, a totals footer, and the live delta
    net-gain/loss badge next to Confirm. Both surfaces mark BOTH the mother's post-split
    element and each child's outgoing element with data-delta-weight, so the badge reads 0
    for a balanced carve and non-zero only when the mother is edited independently or the
    children exceed it. allow_add_child renders a + control plus a hidden <template> child
    row (cloned client-side for N children), each added row carrying a remove control;
    child_sku_editable renders the child SKU as an editable input (bulk) or a static cell
    keeping the parent SKU (item-detail)."""
    from fasthtml.common import Template

    sell_by_label = preview.get("sell_by_label", preview.get("sell_by", ""))
    decimals = preview.get("unit_decimals", 0)
    weight_decimals = preview.get("weight_decimals", 2)
    fmt = f"{{:.{decimals}f}}"
    wfmt = f"{{:.{weight_decimals}f}}"
    sell_by_type = preview.get("sell_by_type", "other")
    weight_unit_label = preview.get("weight_unit_label", "")

    def _unit_display_name(label: str) -> str:
        """Strip abbreviation in parens from a unit label: 'Carat (ct)' -> 'Carat'."""
        return re.sub(r"\s*\([^)]*\)\s*$", "", label).strip()

    sell_by_display = display_unit(preview.get("sell_by"), _unit_display_name(sell_by_label))
    weight_display = display_unit(preview.get("weight_unit"), _unit_display_name(weight_unit_label))

    # QTY is always shown. Weight/pieces columns follow one symmetric rule:
    #   - weight-type sell_by: qty IS weight, so the weight column is a read-only mirror of
    #     QTY, only worth showing alongside an editable pieces column.
    #   - pieces-type sell_by: qty IS pieces, the pieces mirror shows only alongside an
    #     editable weight column.
    #   - other sell_by: weight/pieces show when the item has them (editable).
    has_weight = preview.get("has_weight", False)
    has_pieces = preview.get("has_pieces", False)
    parent_pieces_val = preview.get("parent_pieces")
    if sell_by_type == "weight":
        show_weight = has_pieces
        show_pieces = has_pieces
    elif sell_by_type == "pieces":
        show_weight = has_weight
        show_pieces = has_weight
        if parent_pieces_val is None:
            parent_pieces_val = int(round(float(preview["parent_qty"])))
    else:
        show_weight = has_weight
        show_pieces = has_pieces

    weight_col_header = t("inventory.weight_with_unit", unit=weight_display) if weight_display else t("th.weight")
    # Numeric/currency headers right-align over their figures (HTML/CSS rule 4a); SKU stays text.
    headers = [Th(""), Th(t("th.sku"), cls="sp-th"), Th(t("inventory.qty_with_unit", unit=sell_by_display), cls="sp-th sp-th--num")]
    if show_weight:
        headers.append(Th(weight_col_header, cls="sp-th sp-th--num"))
    if show_pieces:
        headers.append(Th(t("inventory.th_pieces"), cls="sp-th sp-th--num"))
    if allow_add_child:
        headers.append(Th("", cls="sp-th-remove"))

    # ESC-to-blur on every editable input the helper renders (GDR 2j); mirrors the
    # repeated-row convention in the journal-entry table (ui/routes/accounting.py:442).
    esc = "if(event.key==='Escape'){this.blur();event.preventDefault();}"

    def _editable_td(name: str, val: str, oninput: str | None = None, onblur: str | None = None, max: str | None = None, min: str | None = None, num: bool = False, dw: bool = False, width_cls: str | None = None) -> FT:
        base_cls = "form-input form-input--xs sp-input" + (f" {width_cls}" if width_cls else "")
        kwargs = dict(type="number", name=name, value=val, step="any", cls=base_cls, onkeydown=esc)
        if oninput:
            kwargs["oninput"] = oninput
        if onblur:
            kwargs["onblur"] = onblur
        if max is not None:
            kwargs["max"] = max
        if min is not None:
            kwargs["min"] = min
        if dw:
            kwargs["data_delta_weight"] = "1"
        return Td(Input(**kwargs), cls="sp-td sp-td--num" if num else "sp-td")

    _child_weight_oninput = "splitRecalcMotherWeight(this)"
    _child_weight_onblur = "splitClampWeight(this)"
    _child_pieces_oninput = "splitRecalcMotherPieces(this)"
    _child_pieces_onblur = "splitClampPieces(this)"

    def _parcel_row(label, sku_cell: FT, qty_cell: FT, weight_val, pieces_val,
                    weight_name: str | None, pieces_name: str | None, is_child: bool = False,
                    trailing: FT | None = None) -> FT:
        cells = [Td(label, cls="sp-row-label"), sku_cell, qty_cell]
        if show_weight:
            w = wfmt.format(weight_val) if weight_val is not None else wfmt.format(0)
            # Child weight is editable only when sell_by is NOT a weight unit.
            # When sell_by IS weight, qty = weight so child weight is derived from QTY (static).
            child_weight_editable = is_child and weight_name and sell_by_type != "weight"
            if child_weight_editable:
                # This editable weight IS the outgoing weight for the delta sum (marker).
                cells.append(_editable_td(weight_name, w, oninput=_child_weight_oninput, onblur=_child_weight_onblur, num=True, dw=True, width_cls="sp-input--weight"))
            elif is_child:
                cells.append(Td(Span(w, cls="child-weight-display sp-static-val"), cls="sp-td sp-td--num"))
            else:
                # Mother: static display (grey italic), updated by JS. Also carries the delta
                # marker (data-delta-weight) when sell_by is NOT weight-type, so the badge sums
                # mother_post + children (net gain/loss), not children alone. When sell_by IS
                # weight, this span may not render (no weight column for a pure weight-sold
                # parcel), so the marker lives on .mother-qty-input instead (mother_row below).
                _mother_span_dw = {"data_delta_weight": "1"} if sell_by_type != "weight" else {}
                cells.append(Td(Span(w, cls="mother-weight-display sp-static-val", **_mother_span_dw), cls="sp-td sp-td--num"))
        if show_pieces:
            p = str(int(pieces_val)) if pieces_val is not None else "0"
            # Child pieces is editable only when sell_by is NOT a pieces unit.
            child_pieces_editable = is_child and pieces_name and sell_by_type != "pieces"
            if child_pieces_editable:
                pieces_max = str(int(parent_pieces_val or 1) - 1)
                cells.append(_editable_td(pieces_name, p, oninput=_child_pieces_oninput, onblur=_child_pieces_onblur, max=pieces_max, num=True, width_cls="sp-input--pieces"))
            elif is_child:
                cells.append(Td(Span(p, cls="child-pieces-display sp-static-val"), cls="sp-td sp-td--num"))
            else:
                cells.append(Td(Span(p, cls="mother-pieces-display sp-static-val"), cls="sp-td sp-td--num"))
        # Trailing remove column, present on every row when add-child is enabled so the mother,
        # first child, and each cloned child keep an equal column count.
        if allow_add_child:
            cells.append(trailing or Td("", cls="sp-td sp-remove-td"))
        return Tr(*cells)

    # When sell_by is weight, qty IS the mother's post-split weight (no separate weight
    # column may render), so this input carries the delta marker instead of the span above.
    _mother_qty_dw = {"data_delta_weight": "1"} if sell_by_type == "weight" else {}
    mother_row = _parcel_row(
        t("inventory.mother"),
        _sp_static_td(preview["parent_sku"]),
        Td(Input(type="number", name="mother_qty", value=fmt.format(preview["parent_qty"]),
                 step=str(10 ** -decimals if decimals > 0 else 1), min="0",
                 cls="form-input form-input--xs sp-input sp-input--qty mother-qty-input",
                 onchange="bulkSplitMotherQtyChanged(this)", onkeydown=esc, **_mother_qty_dw), cls="sp-td sp-td--num"),
        preview.get("parent_weight"),
        parent_pieces_val,
        weight_name=None,
        pieces_name=None,
        is_child=False,
    )

    # When sell_by is weight, child_qty IS the outgoing weight (no separate weight field),
    # so it carries the delta marker; oninput keeps the badge live as it is typed.
    _child_qty_dw = {"data_delta_weight": "1", "oninput": "_updateSplitDelta(this.form)"} if sell_by_type == "weight" else {}

    def _child_row(removable: bool) -> FT:
        if child_sku_editable:
            sku_cell = Td(Input(type="text", name="child_sku", value=preview["child_sku"],
                                cls="form-input sp-sku-input", onkeydown=esc,
                                oninput="bulkSplitSkuChanged(this)"), cls="sp-td")
        else:
            sku_cell = _sp_static_td(preview.get("child_sku") or "--")
        qty_cell = Td(Input(type="number", name="child_qty", value="0",
                            step=str(10 ** -decimals if decimals > 0 else 1), min="0",
                            max=fmt.format(preview["parent_qty"] - (10 ** -decimals if decimals > 0 else 1)),
                            cls="form-input form-input--xs sp-input sp-input--qty", onkeydown=esc,
                            onchange="bulkSplitChildQtyChanged(this)", **_child_qty_dw), cls="sp-td sp-td--num")
        # Removable children (cloned from the template) carry a trailing remove control; the
        # single permanent child carries the gutter "+" in its leading label cell. Both only
        # when add-child is enabled (item-detail card); bulk passes allow_add_child=False.
        if removable:
            label = t("inventory.child")
            trailing = Td(
                Button(icon("x"), type="button", cls="btn btn--ghost btn--xs split-remove-child-btn",
                       **tip_attrs(t("inventory.remove_child"), label=True),
                       onclick="var f=this.closest('form');var tr=this.closest('tr');if(tr)tr.remove();splitRecalc(f);"),
                cls="sp-td sp-remove-td",
            )
        elif allow_add_child:
            label = Span(
                Button("+", type="button", cls="btn btn--ghost btn--xs split-add-child-btn",
                       **tip_attrs(t("inventory.add_another_child"), label=True), onclick="splitAddChild(this)"),
                " ", t("inventory.child"),
            )
            trailing = None
        else:
            label = t("inventory.child")
            trailing = None
        return _parcel_row(
            label,
            sku_cell,
            qty_cell,
            None,
            0,
            weight_name="child_weight" if (show_weight and sell_by_type != "weight") else None,
            pieces_name="child_pieces" if (show_pieces and sell_by_type != "pieces") else None,
            is_child=True,
            trailing=trailing,
        )

    child_row = _child_row(removable=False)

    form_data: dict = {
        "data_weight_decimals": str(weight_decimals),
        "data_unit_decimals": str(decimals),
        "data_parent_qty": str(preview["parent_qty"]),
        "data_sell_by": preview["sell_by"],
        "data_sell_by_type": sell_by_type,
        "data_weight_units": ",".join(preview.get("weight_unit_names", [])),
    }
    if show_weight:
        form_data["data_parent_weight"] = str(preview["parent_weight"])
    if show_pieces:
        form_data["data_parent_pieces"] = str(int(parent_pieces_val))
    if sell_by_type == "weight":
        # Weight-sold: quantity IS the weight, so the delta reads parent weight from
        # data-parent-qty (data-parent-weight is absent for these parcels).
        form_data["data_sell_by_weight"] = "1"

    # Totals footer: mother qty (initial) + child qty (0) for QTY column; weight/pieces use
    # parent totals since the children start at 0.
    tfoot_cells: list = [Td(t("th.total"), cls="sp-row-label sp-total-label"), Td("")]
    tfoot_cells.append(Td(
        fmt.format(preview["parent_qty"]),
        cls="sp-td sp-total-val sp-total-qty",
    ))
    if show_weight:
        tfoot_cells.append(Td(
            wfmt.format(preview.get("parent_weight") or 0),
            cls="sp-td sp-total-val sp-total-weight",
        ))
    if show_pieces:
        tfoot_cells.append(Td(
            str(int(parent_pieces_val or 0)),
            cls="sp-td sp-total-val sp-total-pieces",
        ))
    if allow_add_child:
        tfoot_cells.append(Td("", cls="sp-total-val"))

    # Live delta badge next to Confirm: net gain/loss of the split, parcel weight minus the
    # sum of the elements marked data-delta-weight (the mother's post-split weight/qty plus
    # every child's outgoing weight/qty). Both surfaces mark both, so the badge reads 0 for a
    # balanced carve and non-zero only when the mother is edited independently or the children
    # exceed it. The JS reads the parcel weight from data-parent-weight (or data-parent-qty
    # when the parcel is weight-sold). Units with no weight carry no delta.
    delta_unit = f" {weight_display}" if weight_display else ""
    _show_delta_badge = (sell_by_type == "weight") or show_weight

    add_child_controls = []
    if allow_add_child:
        # The template wraps the child row in Table(Tbody(...)) so the server HTML parser keeps
        # the <tr> intact inside <template>; splitAddChild extracts and appends that <tr>. The
        # gutter "+" that adds a child lives in the first child's label cell (see _child_row).
        add_child_controls = [
            Template(Table(Tbody(_child_row(removable=True))), cls="split-child-template"),
        ]

    return Form(
        *([Input(type="hidden", name="entity_id", value=entity_id)] if entity_id is not None else []),
        # mother_weight hidden: tracks the mother-weight-display span value so JS can submit
        # it; _updateSplitTotals keeps it in sync after every change.
        *(
            [Input(type="hidden", name="mother_weight",
                   value=wfmt.format(preview.get("parent_weight") or 0))]
            if show_weight else []
        ),
        P(t_or("inventory.split_no_weight", "No net weight is recorded for this item."), cls="form-hint") if not has_weight and sell_by_type != "weight" else None,
        Table(
            Thead(Tr(*headers)),
            Tbody(mother_row, child_row),
            Tfoot(Tr(*tfoot_cells, cls="sp-totals-row")),
            cls="split-preview-table",
        ),
        *add_child_controls,
        Div(
            Button(t("btn.confirm"), type="submit", cls="btn btn--primary btn--sm sp-confirm-btn"),
            *(
                [Span(
                    Span("Δ ", cls="sp-delta-label"),
                    Span("", cls="sp-delta-val"),
                    Span(delta_unit, cls="sp-delta-unit"),
                    cls="sp-delta sp-delta-badge",
                    data_tip=t("inv.split_delta_tooltip"),
                )]
                if _show_delta_badge else []
            ),
            cls="sp-confirm-row",
        ),
        *(
            [Script("_updateSplitDelta(document.currentScript.closest('form'));")]
            if _show_delta_badge else []
        ),
        hx_post=action,
        hx_target=target,
        hx_swap="outerHTML",
        onsubmit="return bulkSplitSubmit(this)",
        data_validates_split="true",
        data_invalid_qty=t("inv.split_quantity_must_be_greater_than_0"),
        id=form_id,
        **form_data,
    )


def _parse_params(request: Request) -> dict:
    return _page_state(request.query_params)


def _page_state(q) -> dict:
    """The inventory list state carried by query params ``q``."""
    try:
        per_page = int(q.get("per_page", _DEFAULT_PER_PAGE))
    except (ValueError, TypeError):
        per_page = _DEFAULT_PER_PAGE
    try:
        page = int(q.get("page", 1))
    except (ValueError, TypeError):
        page = 1
    raw_cols = q.getlist("cols") or q.get("cols", "").split(",")
    cols = [c for part in raw_cols for c in part.split(",") if c]
    return {
        "q": q.get("q", ""),
        "skus": q.get("skus", ""),  # comma-separated exact SKU filter
        "tax_codes": q.get("tax_codes", ""),  # comma-separated tax code ids (items carrying any)
        "page": max(1, page),
        "status": q.get("status", ""),
        "category": q.get("category", ""),
        "inventory_type": q.get("inventory_type", ""),
        "location_id": q.get("location_id", ""),  # column-filter funnel (csv of location ids)
        **{k: _number_param(q.get(k, "")) for k in _RANGE_PARAMS},
        "source": q.get("source", ""),  # connector source filter (e.g. ?source=shopify)
        "filter": q.get("filter", ""),  # semantic filter (e.g. ?filter=low_stock)
        # Contact-scoped holdings: goods out on memo to a customer, or held on
        # consignment from a supplier. Backs the contact page's On Memo / Consignment cards.
        "on_memo_to": q.get("on_memo_to", ""),
        "consigned_from": q.get("consigned_from", ""),
        # Category-attribute column funnels: every ?attr.<key>=csv pair, keyed by <key>.
        "attr_filters": {k[len("attr."):]: v for k, v in q.items() if k.startswith("attr.") and v},
        "sort": q.get("sort", ""),
        "dir": q.get("dir", "desc"),
        "per_page": max(1, per_page),
        "cols": cols,
    }


# The filter bar's quantity and price ranges (inclusive, either end may be left empty).
_RANGE_PARAMS = ("min_qty", "max_qty", "min_price", "max_price")


def _number_param(raw: str) -> str:
    """A range bound as typed when it is a finite number, else empty (a stray word is no filter)."""
    try:
        return raw.strip() if math.isfinite(to_float(raw)) else ""
    except (TypeError, ValueError):
        return ""


# The state keys that order, page or dress the same rows: a view of the list is the rest.
_SAME_ROWS_KEYS = ("sort", "dir", "per_page", "cols", "page")


def _base_state(p: dict, include_page: bool = False) -> dict:
    state = {}
    for k in ("q", "skus", "tax_codes", "status", "category", "inventory_type", "location_id", *_RANGE_PARAMS, "source", "filter",
              "on_memo_to", "consigned_from", "sort", "dir"):
        if p.get(k) and (k != "dir" or p.get("sort")):  # a direction means nothing without a sort
            state[k] = p[k]
    for akey, aval in (p.get("attr_filters") or {}).items():
        if aval:
            state[f"attr.{akey}"] = aval
    if p.get("per_page") and p["per_page"] != _DEFAULT_PER_PAGE:
        state["per_page"] = str(p["per_page"])
    if p.get("cols"):
        state["cols"] = ",".join(p["cols"])
    if include_page and p.get("page", 1) > 1:
        state["page"] = str(p["page"])
    return state


def _holdings_scope_banner(p: dict, holdings_total: float | None, currency: str | None,
                           holdings_missing: int = 0) -> FT:
    """Banner for the contact-scoped holdings views, with a way back to all inventory.

    Under a scope the Value column is not the catalog price: for memo it is the price the
    customer was quoted, for consignment it is what the goods cost us. Say so, so the
    figure is never read as a list price. Items with no resolvable value are left out of
    the total, and the banner says how many.
    """

    on_memo, consigned = p.get("on_memo_to", ""), p.get("consigned_from", "")
    if not (on_memo or consigned):
        return ""
    if on_memo:
        label, basis = t("inventory.memo_scope_label"), t("inventory.memo_scope_basis")
    else:
        label, basis = t("inventory.consign_scope_label"), t("inventory.consign_scope_basis")
    total_text = fmt_money(holdings_total, currency) if holdings_total is not None else ""
    if total_text and holdings_missing:
        total_text += " (" + t("inventory.sold_without_price", n=holdings_missing) + ")"
    total_el = Span(total_text, cls="holdings-scope-total") if total_text else ""
    return _scope_banner(label, basis, total_el)


def _pricing_keys(price_lists: list[dict]) -> set[str]:
    """The item keys the pricing tab shows, kept out of the detail fields: each price list's
    name and its conventional key (``retail_price`` for Retail), and the lot totals."""
    names = {pl.get("name", "") for pl in price_lists}
    return names | {price_key(n) for n in names} | {"total_cost", "total_wholesale", "total_retail"}


# The item list's link to the lots whose goods cost is worth checking.
COST_REVIEW_URL = f"/inventory?filter={COST_REVIEW_FILTER}"

# A semantic filter's banner (label, basis), its empty-list message, and the permission its
# list needs with what a role without it reads instead (the API lists nothing to that role,
# so the plain empty message would tell it nothing needs doing).
_FILTER_SCOPES = {
    DEMO_ITEMS_FILTER: ("inventory.demo_scope_label", "inventory.demo_scope_basis", "inventory.no_demo_items",
                        None, None),
    COST_REVIEW_FILTER: ("inventory.cost_review_scope_label", "inventory.cost_review_scope_basis",
                         "inventory.no_cost_review_items", "view_inventory_costs", "inventory.cost_review_withheld"),
}


def _filter_scope_banner(p: dict) -> FT | str:
    """Banner for a semantic filter's list (demo items, costs to check), so the filter
    stays visible and the list can be left for all inventory."""
    scope = _FILTER_SCOPES.get(p.get("filter") or "")
    if not scope:
        return ""
    return _scope_banner(t(scope[0]), t(scope[1]))


def _scope_banner(label: str, basis: str, total_el: FT | str = "") -> FT:
    """A scoped inventory list's banner: what the list holds and a Clear filter link."""
    return Div(
        Div(Span(label, cls="holdings-scope-label"), total_el, cls="holdings-scope-heading"),
        Div(basis, cls="holdings-scope-basis"),
        A(t("table.clear_filter_btn"), href="/inventory", cls="btn btn--xs btn--secondary"),
        cls="holdings-scope-banner",
    )


def _inventory_column_filters(eff_schema: list[dict], global_schema: list[dict], locations: list[dict],
                              attribute_facets: dict, p: dict) -> dict | None:
    """Server-backed column funnels for the inventory table: Location plus every category-specific
    attribute that has distinct values. Each funnel reloads with ?param=csv (full-dataset filter)."""
    global_keys = {f["key"] for f in global_schema}
    attr_filters = p.get("attr_filters") or {}
    filters: dict = {
        # Item type was a row of tabs above the table; it is a funnel on its own column now.
        # An inventory_type URL parameter (one type, or several joined by commas) shows as selected.
        "inventory_type": {
            "param": "inventory_type",
            "options": [(raw, label) for raw, label in _inventory_type_labels().items()],
            "selected": [v for v in (p.get("inventory_type") or "").split(",") if v],
        },
    }
    loc_opts = [(loc.get("id") or loc.get("location_id"), loc.get("name"))
                for loc in locations if (loc.get("id") or loc.get("location_id"))]
    if loc_opts:
        filters["location_name"] = {
            "param": "location_id", "options": loc_opts,
            "selected": [s for s in (p.get("location_id") or "").split(",") if s],
        }
    for f in eff_schema:
        key = f["key"]
        if key in global_keys:
            continue  # base fields keep their existing filters (status cards, category tabs)
        vals = attribute_facets.get(key)
        if not vals:
            continue
        filters[key] = {
            "param": f"attr.{key}", "options": [(v, v) for v in vals],
            "selected": [s for s in (attr_filters.get(key) or "").split(",") if s],
        }
    return filters or None


def _selection_view(p: dict) -> dict:
    """The view a selection belongs to: the search and filters, not the paging, sort or columns."""
    return selection_view(**{k: v for k, v in _base_state(p).items() if k not in _SAME_ROWS_KEYS})


def _inventory_content_error(p: dict, lang: str) -> FT:
    """Honest read-failure fragment for #inventory-content.

    Rendered when the list, valuation, or required metadata actually failed to
    load - never a blank table dressed up as an empty catalog. Retries its own
    content URL with the current filters so the user can recover in place."""
    retry_url = "/inventory/content" + (f"?{urlencode(_base_state(p))}" if _base_state(p) else "")
    return Div(
        P(t("inventory.content_load_failed", lang), cls="flash flash--error"),
        Button(
            t("btn.retry", lang),
            hx_get=retry_url,
            hx_target="#inventory-content",
            hx_swap="outerHTML",
            cls="btn btn--primary",
        ),
        id="inventory-content",
        cls="empty-state",
        **_selection_view(p),
    )


async def _load_inventory_static_metadata(token: str) -> tuple:
    """Unpack the cached six static inventory values `_inventory_content` renders
    from (schema, category schemas, column prefs, locations, units, category
    labels).

    One round-trip-collapsing snapshot backs every inventory view (page,
    content, search); each caller unpacks the same shape here rather
    than repeating a six-call gather. Company/settings is deliberately not part
    of this snapshot: it carries authorization state and is fetched fresh per
    request. Raises `APIError` so the caller decides how to degrade (401 ->
    login, other -> honest error fragment)."""
    m = await api.get_inventory_metadata(token)
    return (
        m.item_schema,
        m.category_schemas,
        m.column_prefs,
        m.locations.get("items", []),
        m.units,
        m.category_display_names,
    )


async def _load_inventory_view_metadata(token: str) -> tuple:
    """Fresh company plus the cached static metadata, as the seven values
    `_inventory_content` renders from.

    Company is fetched fresh on every request so a dynamically revoked
    permission is never served from a warm per-token cache, then combined with
    the cached static snapshot. Raises `APIError` so the caller decides how to
    degrade."""
    company = await api.get_company(token)
    schema, cat_schemas, col_prefs, locations, units, cat_labels = (
        await _load_inventory_static_metadata(token)
    )
    return (schema, cat_schemas, col_prefs, company, locations, units, cat_labels)


async def _export_columns(token: str, p: dict) -> list[str]:
    """The columns the export carries for state ``p``: the URL's ``cols`` when given, else the
    saved column preference for the view (else the schema defaults) plus the derived money
    column of an active holdings or sold scope. Image columns are list-only previews and never
    export. Raises `APIError` like the metadata load."""
    schema, cat_schemas, col_prefs, _company, _locations, _units, _cat_labels = (
        await _load_inventory_view_metadata(token)
    )
    active_cat = p.get("category", "")
    eff_schema = _effective_schema(schema, cat_schemas, active_cat)
    cols = list(p.get("cols") or []) or _resolve_visible_cols(eff_schema, col_prefs, [])
    if not p.get("cols"):
        if p.get("on_memo_to") or p.get("consigned_from"):
            cols.append("holding_value")
        if "sold" in {s.strip().lower() for s in str(p.get("status") or "").split(",") if s.strip()}:
            cols.append("sold_price")
    image_keys = {fld["key"] for fld in eff_schema if fld.get("type") == "image"}
    return [c for c in cols if c not in image_keys]


def _inventory_toolbar(p: dict, settings: dict, role: str, lang: str = "en", *, oob: bool = False) -> FT:
    """The same permission and status rules on first load and filtered navigation."""
    read_only_view = p.get("status") in {"sold", "archived", "disposed"}
    can_write = not read_only_view
    can_exchange = role_has_permission(settings, role, "import_export_data")
    return Div(
        Button(t("btn.add_item", lang), hx_post="/inventory/create-blank", hx_swap="none", cls="btn btn--primary")
        if can_write and role_has_permission(settings, role, "edit_inventory") else None,
        A(t("btn.export_csv", lang), href="/inventory/export/csv?" + urlencode(_base_state(p)), cls="btn btn--secondary") if can_exchange else None,
        A(import_icon(), t("btn.import", lang), href="/inventory/import", cls="btn btn--secondary", data_import_hint=True)
        if can_write and can_exchange else None,
        A(t("inv.customize_fields", lang), href="/settings/inventory?tab=category-library", cls="btn btn--ghost btn--sm")
        if can_write and can_exchange else None,
        id="inventory-toolbar-actions", cls="flex-row flex-wrap gap-sm",
        **({"hx_swap_oob": "outerHTML"} if oob else {}),
    )


async def _render_inventory_fragment(
    token: str, p: dict, lang: str, role: str, **content_kwargs,
):
    """Load the view metadata then render #inventory-content, degrading identically.

    Shared by every HTMX fragment route (content, search): each one loads
    fresh view metadata and renders content in the same two steps, and each must
    degrade the same way on failure - a 401 from either step sends the browser to
    login, any other APIError falls back to the honest content-error fragment
    rather than a blank or broken swap.

    The full page route does not use this helper: it wraps a single try/except
    around both the metadata load and the content render together (one honest
    error covers either failure), whereas the fragment routes need the metadata
    failure to short-circuit before it produces a possibly-incomplete `p` for the
    content render. The two shapes are similar but not identical, so folding them
    together would need a flag to tell them apart.
    """
    try:
        schema, cat_schemas, col_prefs, company, locations, units, cat_labels = (
            await _load_inventory_view_metadata(token)
        )
    except APIError as e:
        if e.status == 401:
            return RedirectResponse("/login", status_code=302)
        return _inventory_content_error(p, lang)
    try:
        *around, content = await _inventory_content(
            token, p, schema, cat_schemas, col_prefs, company, locations, units, cat_labels,
            lang=lang, role=role, **content_kwargs,
        )
        for part in around:
            part.attrs["hx-swap-oob"] = "true"
        return content, *around, _inventory_toolbar(p, company.get("settings") or {}, role, lang, oob=True)
    except APIError as e:
        if e.status == 401:
            return RedirectResponse("/login", status_code=302)
        return _inventory_content_error(p, lang)


def _inventory_page_error(request: Request, lang: str) -> FT:
    """Minimal authenticated full-page inventory error with a retry.

    Rendered when the fresh company/settings read itself fails, so the page has no
    authorization context. It uses `minimal_shell` - header/chrome only, no
    permission-filtered sidebar - so it never performs a second company read and
    never presents nav entries derived from registry DEFAULT grants (which would
    misrepresent a company-revoked capability as available). It shows an honest
    error and a way to retry, never a normal inventory page backed by fabricated
    empty settings."""
    return minimal_shell(
        page_header(t("page.inventory", lang)),
        Div(
            P(t("inventory.content_load_failed", lang), cls="flash flash--error"),
            A(t("btn.retry", lang), href="/inventory", cls="btn btn--primary"),
            cls="empty-state",
        ),
        title=page_title("nav.inventory"),
        lang=lang,
        request=request,
    )


# The demo list offers Delete. A selection is kept to the view it was made on (INV-038), and
# the demo list goes further: it starts with nothing selected whenever it renders (the link,
# Back, a refresh, a reload after Delete, a page restored from the back cache), so a row
# ticked earlier never rides into Delete with the samples.
_CLEAR_SELECTION_JS = """(function(){
  function clear(){ document.body.dispatchEvent(new CustomEvent('celerpSelectionClear')); }
  clear();
  if (window.__celerpClearOnShow) return;
  window.__celerpClearOnShow = true;
  window.addEventListener('pageshow', function(e){ if (e.persisted) clear(); });
})();"""


async def _catalog_channels(company: dict, role: str) -> tuple[set, list[dict]]:
    """The company's connected connectors, and the catalog channels the role sees."""
    from celerp.modules.slots import get as get_slot

    connected = await connected_connector_ids(
        str(company.get("id") or ""), required_connectors("catalog_channel", "send_to_targets", "bulk_action"))
    settings = company.get("settings") or {}
    return connected, [ch for ch in get_slot("catalog_channel")
                       if module_contribution_visible(ch, settings, role, connected)]


def _inventory_table(
    p: dict,
    items: list[dict],
    schema: list[dict],
    cat_schemas: dict,
    col_prefs: dict,
    company: dict,
    locations: list[dict],
    units: list[dict],
    category_label_map: dict,
    *,
    role: str,
    catalog_channels: list[dict],
) -> tuple[list[dict], list[str], dict]:
    """The inventory table for page state ``p``: its effective schema, its visible columns,
    and the ``data_table`` arguments that draw it. The list page draws the table from these
    arguments and the single-row reload draws its row from the same ones (``data_row``), so
    a reloaded row always has the page's cells and row menu. Marks the draft rows of
    ``items`` whose locked amount fields stay authorable."""
    active_cat = p.get("category", "")
    eff_schema = _effective_schema(schema, cat_schemas, active_cat)
    # Patch location_name in eff_schema to be editable with resolved options
    loc_names = [loc.get("name", "") for loc in locations if loc.get("name")]
    eff_schema = [
        {**f, "type": "select", "options": loc_names, "editable": True} if f.get("key") == "location_name"
        else f
        for f in eff_schema
    ]
    _cs = company.get("settings") or {}
    _draft_unlocked = sorted(
        _locked_edit_keys(eff_schema, role, _cs) - _locked_edit_keys(eff_schema, role, _cs, is_draft=True)
    )
    eff_schema = _apply_edit_permission(eff_schema, role, _cs)
    if catalog_channels and any(f.get("key") == "name" for f in eff_schema):
        eff_schema = eff_schema + [{
            "key": "_channels", "label": "Channels", "label_key": "inventory.col_channels", "type": "text",
            "editable": False, "required": False, "options": [],
            "visible_to_roles": [], "position": 2.5, "show_in_table": True, "sortable": False,
        }]
    # Draft rows stay authorable: when the transform above locked the amount or cost
    # fields for this role, mark each DRAFT row so the table renders those cells
    # click-to-edit anyway - the edit endpoints re-check status + permission
    # server-side, so this is presentation only.
    if _draft_unlocked:
        for _it in items:
            if is_draft(_it):
                _it["_row_editable_keys"] = _draft_unlocked
    # A category attribute a row's category does not define reads as not applicable there.
    for _it in items:
        if _na := out_of_category_keys(_cs, _it.get("category") or ""):
            _it["_not_applicable_keys"] = _na
    # Derived read-only money columns, appended to the schema whenever their scope is active
    # (the same rule as _export_columns), so the column set follows from the page state alone
    # and a single re-rendered row lines up with the header the page drew:
    # - Under a contact holdings scope the meaningful per-row value is the scope value the
    #   total is summed from (quoted memo price / consignment cost), not the catalog
    #   price; surfacing it makes the rows visibly add up to the banner figure.
    # - On the sold view, each row's realized per-unit sale price sits alongside the
    #   wholesale/retail prices for direct comparison (derived server-side, list_items).
    derived_money_cols = []
    if p.get("on_memo_to"):
        derived_money_cols.append(("holding_value", t("inventory.col_quoted"), 99))
    elif p.get("consigned_from"):
        derived_money_cols.append(("holding_value", t("th.cost"), 99))
    if "sold" in {s.strip().lower() for s in str(p.get("status") or "").split(",") if s.strip()}:
        derived_money_cols.append(("sold_price", t("chip.sold"), 98))
    for _key, _label, _position in derived_money_cols:
        eff_schema = eff_schema + [{
            "key": _key, "label": _label, "type": "money",
            "editable": False, "required": False, "options": [], "visible_to_roles": [],
            "position": _position, "show_in_table": True,
        }]

    visible_cols = _resolve_visible_cols(eff_schema, col_prefs, p.get("cols") or [])
    for _key, _label, _position in derived_money_cols:
        if _key not in visible_cols:
            # Saved column prefs predate this derived column, so force it visible.
            visible_cols = visible_cols + [_key]
    unit_names = [u["name"] for u in units if u.get("name")]
    units_map = {u["name"]: u for u in units if u.get("name")}
    currency = company.get("currency")
    table_args = dict(
        schema=_label_price_cols(eff_schema),
        entity_type="inventory",
        show_cols=visible_cols or None,
        currency=currency,
        cell_renderers=_inventory_cell_renderers(
            eff_schema, unit_names, units_map, category_label_map, currency=currency,
            can_edit_images=role_has_permission(_cs, role, "edit_inventory"),
            catalog_channels=catalog_channels,
            settings=_cs, role=role,
        ),
        hidden_fields=set(_PAIRED_TABLE.values()),
    )
    if str(p.get("q") or "").strip():
        table_args["match_labels"] = {f["key"]: field_label(f) for f in eff_schema}
    return eff_schema, visible_cols, table_args


async def _inventory_content(
    token: str,
    p: dict,
    schema: list[dict],
    cat_schemas: dict,
    col_prefs: dict,
    company: dict,
    locations: list[dict],
    units: list[dict],
    category_display_names: dict,
    lang: str = "en",
    role: str = "owner",
) -> tuple[FT, FT, FT, FT]:
    """The inventory list's moving parts: (status cards, filters, Columns, #inventory-content).

    Shared by GET /inventory (full page), GET /inventory/content (HTMX partial), and
    GET /inventory/search (legacy alias). Search, sort and paging swap #inventory-content (the
    table and its footer) and send the other three again out of band, so the search box beside
    them is never replaced while someone types in it.

    A failed read raises APIError: both callers show _inventory_content_error for it, and send a
    signed-out person to the login page.
    """
    # One filter set for the rows and their counts: the tabs and status cards count
    # exactly what the list shows for the same search and filters.
    row_filters: dict = {}
    if p["q"]:
        row_filters["q"] = p["q"]
    if p.get("skus"):
        row_filters["skus"] = p["skus"]
    if p.get("tax_codes"):
        row_filters["tax_codes"] = p["tax_codes"]
    if p["status"]:
        row_filters["status"] = p["status"]
    if p["category"]:
        row_filters["category"] = p["category"]
    if p.get("inventory_type"):
        row_filters["inventory_type"] = p["inventory_type"]
    if p.get("location_id"):
        row_filters["location_id"] = p["location_id"]
    row_filters.update({k: p[k] for k in _RANGE_PARAMS if p.get(k)})
    if p.get("source"):
        row_filters["source"] = p["source"]
    if p.get("filter"):
        row_filters["filter"] = p["filter"]
    if p.get("on_memo_to"):
        row_filters["on_memo_to"] = p["on_memo_to"]
    if p.get("consigned_from"):
        row_filters["consigned_from"] = p["consigned_from"]
    for akey, aval in (p.get("attr_filters") or {}).items():
        if aval:
            row_filters[f"attr.{akey}"] = aval
    valuation = await api.get_valuation(token, row_filters)
    params: dict = {**row_filters, "limit": p["per_page"], "offset": (p["page"] - 1) * p["per_page"]}
    if p["sort"]:
        params["sort"] = p["sort"]
        params["dir"] = p["dir"]
    items_resp = await api.list_items(token, params)
    items = items_resp.get("items", [])
    # Pagination must reflect the SAME filters as the rows (incl. the search `q`), not the
    # valuation's unfiltered item_count - otherwise a search shows pages that don't exist
    # and clicking them lands on a blank page.
    list_total = items_resp.get("total", len(items))
    # Present only under a contact holdings scope: the value of the whole scoped set.
    holdings_total = items_resp.get("value_total")
    holdings_missing = int(items_resp.get("value_total_missing") or 0)
    attribute_facets = items_resp.get("attribute_facets", {})
    # Totals of the same filtered set as the rows, refreshed with them.
    aggregates = items_resp.get("aggregates") or {}
    # Scoped barcode/RFID/GTIN/SKU values that matched no item (a scan with no lot).
    not_found = items_resp.get("not_found") or []
    # Units and category display names come from the shared metadata snapshot,
    # not a per-render round-trip.
    category_label_map: dict = category_labels(category_display_names)
    _settings = company.get("settings") or {}
    connected_connectors, catalog_channels = await _catalog_channels(company, role)

    currency = company.get("currency")
    vertical = company.get("settings", {}).get("vertical", "") if isinstance(company.get("settings"), dict) else ""

    category_counts = valuation.get("category_counts", {})
    count_by_status = valuation.get("count_by_status", {})
    active_cat = p.get("category", "")
    eff_schema, visible_cols, table_args = _inventory_table(
        p, items, schema, cat_schemas, col_prefs, company, locations, units,
        category_label_map, role=role, catalog_channels=catalog_channels,
    )
    # Inject resolved cols into URL state so sort links and pagination always carry
    # the exact column set being rendered, even when it came from col_prefs not URL params.
    p_with_cols = {**p, "cols": visible_cols}
    extra_params = urlencode(_base_state(p_with_cols))
    total_items = valuation.get("item_count", 0)

    cards = Div(_inventory_status_cards(count_by_status, p.get("status", ""), vertical, p, lang=lang,
                                        currency=currency, cost_by_status=valuation.get("cost_by_status")),
                id="inventory-cards")
    filters = _inventory_filters(p, category_counts, category_label_map, locations, lang)
    columns = Div(_column_manager(eff_schema, active_cat, visible_cols, col_prefs.get("inventory")),
                  id="inventory-columns")
    return cards, filters, columns, Div(
        _holdings_scope_banner(p, holdings_total, currency, holdings_missing),
        _filter_scope_banner(p),
        _bulk_toolbar(locations, p, total_items, settings=_settings, role=role,
                      connected_connectors=connected_connectors),
        P(t("inventory.search_not_found", codes=", ".join(not_found)), cls="flash flash--warning")
        if not_found else None,
        data_table(
            rows=items,
            sort_key=p["sort"],
            sort_dir=p["dir"],
            sort_url="/inventory/content",
            extra_params=_base_state(p_with_cols),
            sort_target="#inventory-content",
            auto_hide_empty=False,
            column_filters=_inventory_column_filters(eff_schema, schema, locations, attribute_facets, p),
            layout=col_prefs.get("inventory"),
            **table_args,
        ) if items else _inventory_empty_state(p, _settings, role),
        list_footer(
            _inventory_totals(aggregates, currency, lang),
            pagination(p["page"], list_total, p["per_page"], "/inventory", extra_params),
            # The selection spans pages (CelerpSelection): its quantities and weights by unit.
            selection=list_selection_line(
                [("qty", t("th.quantity", lang), "sell_by"), ("weight", t("th.weight", lang), "weight_unit")],
                units={u.get("name", ""): display_unit(u.get("name", "")) for u in units or []}, lang=lang),
        ),
        Script(SERVER_FILTER_JS),
        Script(_CLEAR_SELECTION_JS) if p.get("filter") == DEMO_ITEMS_FILTER else None,
        Div(id="modal-container"),
        id="inventory-content", data_list_fill="1",
        **_selection_view(p),
    )


async def _import_export_allowed(request: Request, token: str) -> bool:
    """True when the caller's role holds import_export_data over live company settings."""
    try:
        settings = (await api.get_company(token)).get("settings") or {}
    except APIError:
        settings = {}
    return role_has_permission(settings, _get_role(request), "import_export_data")


def _duplicate_payload(source: dict, new_sku: str, *, can_set_prices: bool) -> dict:
    """Build a create payload from an existing item, carrying every field except
    id, status, location_name, created_at, updated_at (status is reset by the create
    path), barcode and the fields only the app sets (SYSTEM_ITEM_KEYS: a copy starts
    with no files, lineage, documents or inventory account of its own). Barcode is globally unique, so a copy never inherits the
    source's: auto_barcode tells the create path to mint a fresh unique one from the
    shared sequence (the same reset a split child gets). Core columns, the cost and any
    *_price stay top-level; everything else goes into attributes. Without
    set_inventory_prices the copy leaves the sell prices out (the create path refuses
    them); the cost is kept, because the copy is a draft its creator may still cost. A
    source whose goods cost is not known gives a copy without cost: unknown is never
    copied as a number. Shared by the single-item and bulk duplicate paths."""
    _SKIP = {"id", "status", "location_name", "created_at", "updated_at", "barcode",
             "idempotency_key", "external_links", "_channel_state", "_version"} | SYSTEM_ITEM_KEYS
    _CORE = {"sku", "name", "quantity", "category", "location_id",
             "description", "unit", "sell_by", "tax_codes", "allow_splitting", "default_sell_qty"}
    payload: dict = {"sku": new_sku, "auto_barcode": True}
    attrs: dict = {}
    known = goods_cost_known(source)
    for k, v in source.items():
        if k in _SKIP or k == "sku" or v is None:
            continue
        if k in COST_ITEM_KEYS:
            if known:
                payload[k] = v
            continue
        if not can_set_prices and is_price_item_key(k) and k not in COST_ITEM_KEYS:
            continue
        if k in _CORE or k.endswith("_price"):
            payload[k] = v
        else:
            attrs[k] = v
    if attrs:
        payload["attributes"] = attrs
    return payload


async def _gen_copy_sku(token: str, orig: str, reserved: set[str] | None = None) -> str:
    """Generate a unique copy SKU for a source SKU: {orig}-copy, -copy2, -copy3 ...
    skipping any SKU that already exists (scanned via api.list_items) and any already
    in `reserved` (copies generated earlier in the same batch). When `reserved` is
    given, the chosen SKU is added to it so the next call in the batch skips it."""
    candidate = f"{orig}-copy"
    try:
        resp = await api.list_items(token, {"q": orig, "limit": 100, "status": "all"})
        existing_skus = {str(it.get("sku", "")) for it in (resp.get("items", []) if isinstance(resp, dict) else resp)}
    except Exception:
        existing_skus = set()
    taken = existing_skus | (reserved or set())
    n = 2
    while candidate in taken:
        candidate = f"{orig}-copy{n}"
        n += 1
    if reserved is not None:
        reserved.add(candidate)
    return candidate


async def _cost_correction_toast(token: str, results: list[dict]) -> dict:
    """The toast header telling the person who changed a sold item's cost what that
    posted: each cost of goods sold adjustment by document, or that a sale made without
    a document carries no entry. Empty when the cost change touched no sale."""
    corrections = [r.get("cost_correction") or {} for r in results]
    adjusted = [a for c in corrections for a in c.get("cogs_adjusted") or []]
    unposted = any(c.get("cogs_unposted") for c in corrections)
    if not adjusted and not unposted:
        return {}
    currency = None
    if adjusted:
        try:
            currency = ((await api.get_company(token)).get("currency") or "").strip() or None
        except APIError:
            pass  # the amount still reads correctly without its symbol
    parts = [
        t("inventory.cogs_adjusted", doc=a.get("doc_number") or EMPTY,
          amount=("-" if to_decimal(a.get("amount")) < 0 else "+") + fmt_money(abs(to_decimal(a.get("amount"))), currency))
        for a in adjusted
    ]
    if unposted:
        parts.append(t("inventory.cogs_unposted"))
    return toast_header(" ".join(parts), "info", persist=True)


def setup_routes(app):
    from ui.routes import inventory_channels
    inventory_channels.setup_routes(app)

    @app.get("/inventory")
    async def inventory_page(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        p = _parse_params(request)
        lang = get_lang(request)

        # Authorization state is fetched fresh, never from the per-token metadata
        # cache. If this read itself fails there is no basis to authorize the
        # page, so we show an honest error rather than a page backed by empty
        # settings that would fall back to registry-default permissions.
        try:
            company = await api.get_company(token)
        except APIError as e:
            if e.status == 401:
                return RedirectResponse("/login", status_code=302)
            return _inventory_page_error(request, lang)

        _settings = company.get("settings") or {}
        _role = _get_role(request)
        if not role_has_permission(_settings, _role, "view_inventory"):
            return not_permitted_redirect(request)

        # Company is fresh and valid here; a static-metadata or list/valuation
        # failure degrades to an honest content error inside the normal shell,
        # never a blank catalog.
        try:
            schema, cat_schemas, col_prefs, locations, units, cat_labels = (
                await _load_inventory_static_metadata(token)
            )
            cards, filters, columns, content = await _inventory_content(
                token, p, schema, cat_schemas, col_prefs, company, locations, units, cat_labels,
                lang=lang, role=_role,
            )
        except APIError as e:
            if e.status == 401:
                return RedirectResponse("/login", status_code=302)
            # The retry sends these three with the list, so their places are kept.
            cards, filters, columns = Div(id="inventory-cards"), Div(id="inventory-filters"), Div(id="inventory-columns")
            content = _inventory_content_error(p, lang)

        # Search keeps everything else the page shows (its filters, contact scope, sort and columns), so
        # searching inside Sold stays in Sold instead of falling back to the default active set.
        _search_state = urlencode(_base_state({**p, "q": ""}))
        _search_url = "/inventory/content" + (f"?{_search_state}" if _search_state else "")

        search = search_bar(
            placeholder=t("msg.search_inventory_placeholder", lang),
            target="#inventory-content",
            url=_search_url,
            help=search_help(lang, panel_id="page-search-help-panel"),
            value=p.get("q", ""),
        )
        search_label = _search_label(p.get("status") or "", lang)
        # Sold, Archived and Disposed are the same page as Inventory under their own menu entry,
        # and their title is that entry's name (INV-005).
        title_key = _STATUS_VIEW_TITLES.get(p.get("status") or "", "page.inventory")
        return await base_shell(
            Div(
                list_page_header(t(title_key, lang), _inventory_toolbar(p, _settings, _role, lang)),
                cards,
                # One row (GEN-069): the search, its filters and Columns.
                list_toolbar(Form(filter_field(search_label, search, field_id="search-input", wide=True), filters,
                                  method="get", action="/inventory", cls="list-filters inventory-filters"),
                             columns),
                content,
                Script(_SPLIT_DELTA_JS),
                Script(_BULK_SPLIT_JS),
                Script(_BULK_TRANSFORM_JS),
                cls="list-page",
            ),
            title=page_title(_STATUS_VIEW_TITLES.get(p.get("status") or "", "nav.inventory")),
            nav_active="inventory",
            lang=lang,
            request=request,
            company_settings=_settings,
            company_name=company.get("name"),
        )

    @app.get("/inventory/content")
    async def inventory_content(request: Request):
        """HTMX partial: returns #inventory-content fragment (tabs + cards + valuation + table).

        Used by category tabs, status tabs, search, sort, and pagination so all state stays consistent.
        Direct (non-HTMX) navigation to this URL redirects to the full inventory page so users
        can bookmark/refresh sort/filter URLs without getting a bare HTML fragment.
        """
        if not request.headers.get("HX-Request"):
            qs = request.url.query
            return RedirectResponse(f"/inventory{'?' + qs if qs else ''}", status_code=302)
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        p = _parse_params(request)
        lang = get_lang(request)
        return await _render_inventory_fragment(token, p, lang, _get_role(request))

    @app.get("/inventory/search")
    async def inventory_search(request: Request):
        """Legacy search endpoint - now delegates to /inventory/content for full fragment swap."""
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        p = _parse_params(request)
        lang = get_lang(request)
        return await _render_inventory_fragment(token, p, lang, _get_role(request))

    @app.get("/inventory/export/csv")
    async def inventory_export_csv(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        if not await _import_export_allowed(request, token):
            return RedirectResponse("/inventory", status_code=302)
        # The export carries the whole list state (every filter, the sort, the visible
        # columns) and never the page: it is the list the user is looking at, in full.
        p = _parse_params(request)
        params = _base_state(p)
        params.pop("per_page", None)
        try:
            params["cols"] = ",".join(await _export_columns(token, p))
            data = await api.export_items_csv(token, params)
        except APIError as e:
            return api.refusal_response(e)
        return Response(
            content=data,
            media_type="text/csv",
            headers={"Content-Disposition": "attachment; filename=items.csv"},
        )

    @app.get("/inventory/import")
    async def inventory_import_page(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        if not await _import_export_allowed(request, token):
            return RedirectResponse("/inventory", status_code=302)
        lang = get_lang(request)
        return await base_shell(
            _import_page_header(),
            _import_upload_form(),
            title=page_title("page.import_inventory"),
            nav_active="inventory",
            lang=lang,
            request=request,
        )

    @app.get("/inventory/import/template")
    async def inventory_import_template(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        if not await _import_export_allowed(request, token):
            return RedirectResponse("/inventory", status_code=302)
        try:
            price_lists = await api.get_price_lists(token)
        except Exception:
            price_lists = PRICE_LISTS_FALLBACK
        spec = _build_import_spec(price_lists)
        try:
            cat_schemas = await api.get_all_category_schemas(token)
            cat_attrs = _union_category_attr_keys(cat_schemas)
        except Exception:
            cat_attrs = []
        all_cols = spec.cols + [a for a in cat_attrs if a not in spec.cols]
        output = io.StringIO()
        writer = csv.DictWriter(output, fieldnames=all_cols)
        writer.writeheader()
        writer.writerow({c: "" for c in all_cols})
        return Response(
            content=output.getvalue(),
            media_type="text/csv",
            headers={"Content-Disposition": "attachment; filename=items_template.csv"},
        )

    @app.post("/inventory/import/preview")
    async def inventory_import_preview(request: Request):
        """Step 1: Upload CSV -> show column mapping form."""
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        if not await _import_export_allowed(request, token):
            return RedirectResponse("/inventory", status_code=302)
        lang = get_lang(request)
        form = await request.form()
        try:
            price_lists = await api.get_price_lists(token)
        except Exception:
            price_lists = PRICE_LISTS_FALLBACK
        spec = _build_import_spec(price_lists)
        rows, csv_ref, err = await stage_tabular_upload(token, form, known=known_headers(spec.cols))
        if err:
            return await base_shell(
                _import_page_header(),
                _import_upload_form(error=err),
                title=page_title("page.import_inventory"),
                nav_active="inventory",
                lang=lang,
                request=request,
            )

        cols = list(rows[0].keys()) if rows else []
        if not cols:
            return await base_shell(
                _import_page_header(),
                _import_upload_form(error=t("inventory.csv_no_columns")),
                title=page_title("page.import_inventory"),
                nav_active="inventory",
                lang=lang,
                request=request,
            )

        cat_schemas = await api.get_all_category_schemas(token)
        cat_attrs = _union_category_attr_keys(cat_schemas)

        return await base_shell(
            page_header(t("page.import_inventory", lang)),
            column_mapping_form(
                csv_cols=cols,
                target_cols=spec.cols,
                csv_ref=csv_ref,
                sample_rows=rows,
                confirm_action="/inventory/import/mapped",
                back_href="/inventory/import",
                required_targets=spec.required,
                category_attrs=cat_attrs,
                col_labels=_import_field_labels(price_lists, cat_schemas),
                mutex_groups=item_price_mutex_groups(price_lists),
                skip_cols=spec.skip_cols,
            ),
            title=page_title("page.import_inventory"),
            nav_active="inventory",
            lang=lang,
            request=request,
        )

    @app.post("/inventory/import/mapped")
    async def inventory_import_mapped(request: Request):
        """Step 2: Apply column mapping -> validate -> show preview."""
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        if not await _import_export_allowed(request, token):
            return RedirectResponse("/inventory", status_code=302)
        lang = get_lang(request)
        form = await request.form()
        staged = await load_import_draft(token, str(form.get("csv_ref") or ""))
        if staged is None:
            return await base_shell(
                _import_page_header(),
                _import_upload_form(error=t("inventory.csv_expired")),
                title=page_title("page.import_inventory"),
                nav_active="inventory",
                lang=lang,
                request=request,
            )
        csv_text, uploaded, _revision = staged

        try:
            price_lists = await api.get_price_lists(token)
        except Exception:
            price_lists = PRICE_LISTS_FALLBACK
        spec = _build_import_spec(price_lists)

        # Parse original CSV columns for validation
        original_cols = list(csv.DictReader(io.StringIO(csv_text)).fieldnames or [])

        # Validate mapping before applying
        cat_schemas = await api.get_all_category_schemas(token)
        cat_attrs = _union_category_attr_keys(cat_schemas)
        mapping_errors = validate_column_mapping(
            form, original_cols, core_fields=spec.cols, required_targets=spec.required,
            is_reserved_field=is_item_field_key, allowed_category_attrs=cat_attrs,
            mutex_groups=item_price_mutex_groups(price_lists),
        )
        company = await api.get_company(token)
        semantics = source_header_semantics(form_mapping(form, original_cols), company.get("currency") or "USD")
        mapping_errors += [t(f"import.err_{e['code']}", col=e["field"]) for e in semantics.errors]
        if mapping_errors:
            # Re-render the mapping form with errors and preserved form values
            csv_ref = str(form.get("csv_ref") or "")
            rows = list(csv.DictReader(io.StringIO(csv_text)))
            return await base_shell(
                page_header(t("page.import_inventory", lang)),
                column_mapping_form(
                    csv_cols=original_cols,
                    target_cols=spec.cols,
                    csv_ref=csv_ref,
                    sample_rows=rows,
                    confirm_action="/inventory/import/mapped",
                    back_href="/inventory/import",
                    required_targets=spec.required,
                    category_attrs=cat_attrs,
                    errors=mapping_errors,
                    form_values=dict(form),
                    col_labels=_import_field_labels(price_lists, cat_schemas),
                    mutex_groups=item_price_mutex_groups(price_lists),
                    skip_cols=spec.skip_cols,
                ),
                title=page_title("page.import_inventory"),
                nav_active="inventory",
                lang=lang,
                request=request,
            )

        remapped_csv, remapped_cols = apply_column_mapping(form, csv_text)
        rows = apply_source_semantics(list(csv.DictReader(io.StringIO(remapped_csv))), semantics)
        cols = list(dict.fromkeys([*(remapped_cols or spec.cols), *(k for row in rows for k in row)]))

        # The mapped rows become the import's draft; every later step reads it.
        draft = {"upsert": False, "decisions": {}, "source": uploaded.get("source") or {}}
        csv_ref = await stash_import_csv(token, _rows_to_csv(rows, cols), draft)
        return RedirectResponse(f"/inventory/import/draft/{csv_ref}", status_code=303)

    @app.get("/inventory/import/draft/{csv_ref}")
    async def inventory_import_draft(request: Request, csv_ref: str):
        """The current review of an import draft, so refresh, Back and a language change keep it."""
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        if not await _import_export_allowed(request, token):
            return RedirectResponse("/inventory", status_code=302)
        return await base_shell(
            page_header(t("page.import_inventory")),
            await _item_import_review(token, csv_ref),
            title=page_title("page.import_inventory"),
            nav_active="inventory",
            lang=get_lang(request),
            request=request,
        )

    @app.post("/inventory/import/revalidate")
    async def inventory_import_revalidate(request: Request):
        return await _save_and_review(request)

    @app.post("/inventory/import/review")
    async def inventory_import_review(request: Request):
        return await _save_and_review(request)

    async def _save_and_review(request: Request):
        """Save the user's cell fixes, exclusions, decisions and update choice; review again."""
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        if not await _import_export_allowed(request, token):
            return RedirectResponse("/inventory", status_code=302)
        form = await request.form()
        csv_ref = str(form.get("csv_ref") or "")
        loaded = await load_import_draft(token, csv_ref)
        if loaded is None:
            return _import_upload_form(error=t("inventory.csv_expired"))
        if "revision" not in form:
            return await _item_import_review(token, csv_ref)
        rows, cols, draft, _revision = _draft_rows(loaded)
        rows = _apply_fixes(form, rows, cols)
        draft = {**draft, "upsert": form.get("upsert") == "1", "decisions": {
            "exclude": form.getlist("exclude"),
            "import_summary": form.getlist("import_summary"),
            "separate_lots": form.getlist("separate_lots"),
        }}
        try:
            submitted = int(str(form.get("revision") or ""))
        except ValueError:
            submitted = -1
        saved = await save_import_draft(token, csv_ref, _rows_to_csv(rows, cols), draft, submitted)
        return await _item_import_review(
            token, csv_ref, notice="" if saved else t("inventory.import_draft_changed"),
        )

    @app.post("/inventory/import/use-category")
    async def inventory_import_use_category(request: Request):
        """One click from a category warning: every row whose category matches ``category``
        ignoring case takes ``use`` instead, and the draft is reviewed again (INV-014)."""
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        if not await _import_export_allowed(request, token):
            return RedirectResponse("/inventory", status_code=302)
        form = await request.form()
        csv_ref = str(form.get("csv_ref") or "")
        loaded = await load_import_draft(token, csv_ref)
        if loaded is None:
            return _import_upload_form(error=t("inventory.csv_expired"))
        rows, cols, draft, _revision = _draft_rows(loaded)
        folded, use = str(form.get("category") or "").strip().casefold(), str(form.get("use") or "").strip()
        if folded and use and use.casefold() == folded:
            rows = [{**r, "category": use} if str(r.get("category") or "").strip().casefold() == folded else r
                    for r in rows]
        try:
            submitted = int(str(form.get("revision") or ""))
        except ValueError:
            submitted = -1
        saved = await save_import_draft(token, csv_ref, _rows_to_csv(rows, cols), draft, submitted)
        return await _item_import_review(
            token, csv_ref, notice="" if saved else t("inventory.import_draft_changed"),
        )

    @app.post("/inventory/import/errors")
    async def inventory_import_errors(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        if not await _import_export_allowed(request, token):
            return RedirectResponse("/inventory", status_code=302)
        form = await request.form()
        loaded = await load_import_draft(token, str(form.get("csv_ref") or ""))
        if loaded is None:
            return _import_upload_form(error=t("inventory.csv_expired"))
        rows, cols, draft, _revision = _draft_rows(loaded)
        try:
            plan = await _item_import_plan(token, rows, draft)
        except APIError as e:
            return _item_import_api_error(e)
        return plan_error_report_response(rows, cols, list(plan.get("errors") or []), "inventory_errors.csv")

    @app.post("/inventory/import/cancel")
    async def inventory_import_cancel(request: Request):
        """Discard the caller's import draft and leave the import."""
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        form = await request.form()
        csv_ref = str(form.get("csv_ref") or "")
        loaded = await load_import_draft(token, csv_ref)
        if loaded is not None:
            import_stage.delete_ref(csv_ref)
        return Response("", headers={"HX-Redirect": "/inventory"})

    @app.post("/inventory/import/confirm")
    async def inventory_import_confirm(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        if not await _import_export_allowed(request, token):
            return RedirectResponse("/inventory", status_code=302)

        form = await request.form()
        csv_ref = str(form.get("csv_ref") or "")
        loaded = await load_import_draft(token, csv_ref)
        if loaded is None:
            return _import_upload_form(error=t("inventory.csv_expired"))
        rows, _cols, draft, _revision = _draft_rows(loaded)
        preview_hash = str(form.get("preview_hash") or "")
        if not preview_hash:
            return await _item_import_review(token, csv_ref)

        # The import is exactly the saved draft: its rows, decisions and update
        # choice. The server re-plans them and refuses the import when the plan
        # no longer matches the reviewed hash, as after a change in another tab.
        upsert = bool(draft.get("upsert"))
        decisions = dict(draft.get("decisions") or {})
        try:
            result = await api.import_rows(
                token, rows, upsert=upsert, idempotency_key=_import_operation_key(rows, upsert),
                preview_hash=preview_hash, decisions=decisions,
            )
        except APIError as e:
            stale = api.error_code(e) == "preview_stale"
            if stale or e.status == 422:
                return await _item_import_review(
                    token, csv_ref, notice=t("inventory.import_review_changed") if stale else "",
                )
            return _item_import_api_error(e)

        await discard_import_csv(token, form, result)
        created = int(result.get("created", 0) or 0)
        updated = int(result.get("updated", 0) or 0)
        already = int(result.get("already_imported", 0) or 0)
        batch_id = str(result.get("batch_id") or "")
        extra = Div(
            P(t("inventory.import_already_imported"), cls="flash flash--info")
            if already and not created and not updated else "",
            Button(t("inventory.import_undo"), cls="btn btn--secondary",
                   hx_post=f"/settings/import-history/{batch_id}/undo",
                   hx_confirm=t("settings.confirm_undo_import", n=created),
                   hx_target="#import-preview", hx_swap="outerHTML")
            if result.get("reversible") and batch_id else "",
            cls="flex-col gap-sm mt-sm",
        )
        return import_result_panel(
            created=created,
            skipped=int(result.get("skipped", 0) or 0) - already,
            updated=updated,
            errors=list(result.get("errors", []) or []),
            entity_label=t("nav.inventory"),
            back_href="/inventory",
            import_more_href="/inventory/import",
            has_mapping=True,
            extra=extra,
        )

    # ── Blank-create: /inventory/create-blank ──────────────────────────────────
    # MUST be registered BEFORE /inventory/{entity_id} (static before variable)

    @app.post("/inventory/create-blank")
    async def inventory_create_blank(request: Request):
        """Create a minimal item, with ?type=component a component (the "+ Add new
        component" picker option), or with ?type=plan a SaaS plan (a service item in the
        plan category, from the Plans page), and open its detail page."""
        token = _token(request)
        if not token:
            return Response("", status_code=401, headers={"HX-Redirect": "/login"})
        blank = {"name": "New Item", "quantity": 0, "sell_by": "piece"}
        if request.query_params.get("type") == "component":
            blank.update(name="New Component", inventory_type="component")
        elif request.query_params.get("type") == "plan":
            from ui.routes.subscriptions import PLAN_CATEGORY

            blank.update(name="New Plan", inventory_type="service", category=PLAN_CATEGORY)
        try:
            result = await api.create_item(token, blank)
            item_id = result.get("id", result.get("entity_id", ""))
        except APIError as e:
            logger.warning("Blank-create item failed: %s", e.detail)
            return api.refusal_response(e)
        return Response("", status_code=204, headers={"HX-Redirect": f"/inventory/{item_id}"})

    @app.get("/inventory/new")
    async def inventory_new_redirect(request: Request):
        return RedirectResponse("/inventory", status_code=302)

    @app.get("/inventory/{entity_id}")
    async def item_detail(request: Request, entity_id: str):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        if not entity_id or entity_id.strip() == "":
            return RedirectResponse("/inventory", status_code=302)
        from ui.routes.settings import _check_permission
        denied = await _check_permission(request, "view_inventory", page_view=True)
        if denied:
            return denied
        schema, item, company, cat_schemas, price_lists, units_resp, category_names = await asyncio.gather(
            api.get_item_schema(token),
            api.get_item(token, entity_id),
            api.get_company(token),
            api.get_all_category_schemas(token),
            api.get_price_lists(token),
            api.get_units(token),
            api.get_category_labels(token),
        )
        ledger = (await api.list_ledger(token, {"entity_id": entity_id, "limit": 10})).get("items", [])
        locations = (await api.get_locations(token)).get("items", [])
        deleted_parents = await deleted_items(token, [item.get("split_from"), item.get("transformed_from")])
        split_preview = await _item_split_preview(token, entity_id)
        # The base price list name (used by the pricing tab's derivation note) rides on the
        # company payload; the settings tab manages it through its dedicated endpoint.
        base_price_list = (company.get("settings") or {}).get("base_price_list") or DEFAULT_PRICE_LIST_NAME

        currency = company.get("currency")
        # Inject category options into the schema's category field
        cat_names = sorted(cat_schemas.keys())
        loc_names = [loc.get("name", "") for loc in locations if loc.get("name")]
        # A chapter 99 code reads under the country pack's service label (the HS code field
        # is also the service code).
        is_service = str(item.get("hs_code") or "").startswith("99")
        schema = [
            {**f, "type": "select", "options": cat_names} if f.get("key") == "category"
            else {**f, "type": "select", "options": loc_names, "editable": True} if f.get("key") == "location_name"
            else {**f, "label": f["service_label"]} if f.get("key") == "hs_code" and is_service and f.get("service_label")
            else f
            for f in schema
        ]
        schema = _apply_edit_permission(schema, _get_role(request), company.get("settings") or {}, is_draft=is_draft(item))
        # Merge category-specific fields for this item's category
        item_cat = item.get("category", "")
        schema = item_detail_schema(schema, cat_schemas.get(item_cat) or [], item_cat)

        # A draft's creator may set its cost even without view_inventory_costs, but
        # /me/price-lists strips the cost definition for that role, so the pricing tab's
        # Cost card would have no row to render. Re-add it for a draft this caller can author.
        price_lists = _with_draft_cost_list(price_lists, item, company.get("settings") or {}, _get_role(request))
        # The parallel strip on /me/item-schema: re-add the cost columns (editable) so the
        # pricing tab renders an editable cost input for that draft, not a read-only span.
        schema = _with_draft_cost_schema(schema, item, company.get("settings") or {}, _get_role(request))
        pricing_keys = _pricing_keys(price_lists)
        detail_fields = [f for f in schema if f.get("key") not in pricing_keys and f.get("key") not in _PAIRED_SECONDARY_KEYS and f.get("key") not in _LIST_ONLY_KEYS and not f.get("virtual")]
        pricing_fields = [f for f in schema if f.get("key") in pricing_keys]

        active_tab = request.query_params.get("tab", "details")
        _mfg_on = module_active(company.get("settings") or {}, "celerp-manufacturing")
        _starting_recipe = (request.query_params.get("recipe") == "new" and _mfg_on
                            and (item.get("inventory_type") or "stocked") == "stocked")
        _show_mfg = _manufacturing_applies(item, _mfg_on) or _starting_recipe
        if active_tab == "manufacturing" and not _show_mfg:
            # An old link to a tab this item no longer shows opens the item instead.
            return RedirectResponse(f"/inventory/{entity_id}", status_code=302)

        units_list = units_resp if isinstance(units_resp, list) else []
        unit_names = [u["name"] for u in units_list]
        units_map = {u["name"]: u for u in units_list}
        # Attach reorder velocity-suggestion hints (grey placeholder for empty reorder fields).
        await _inject_reorder_hints(token, item)
        detail_renderers = _inventory_cell_renderers(schema, unit_names, units_map, category_names, currency=currency)
        try:  # the chart is read for this one row: the item page never fails on it
            income_account = await income_account_view(token, "item", entity_id, company.get("settings") or {},
                                                       _get_role(request))
        except APIError as e:
            api.raise_if_signed_out(e)
            income_account = None
        if income_account is not None:
            detail_fields = [*detail_fields, {"key": INCOME_ACCOUNT_FIELD, "label_key": "item.income_account"}]
            detail_renderers[INCOME_ACCOUNT_FIELD] = lambda *_: income_account
        recognize = flag_view("item", entity_id, bool(item.get(RECOGNIZE_FIELD)), company.get("settings") or {},
                              _get_role(request))
        if recognize is not None:
            detail_fields = [*detail_fields, {"key": RECOGNIZE_FIELD, "label_key": "item.recognize_over_service_period"}]
            detail_renderers[RECOGNIZE_FIELD] = lambda *_: recognize

        _item_role = _get_role(request)
        _item_settings = company.get("settings") or {}
        _item_connectors = await connected_connector_ids(
            str(company.get("id") or ""), required_connectors("item_action", "pricing_action"))
        _make_available_btn = (
            Button(
                t("inventory.make_available"),
                onclick=call("celerpPost", EVENT, f"/api/items/{entity_id}/make-available", "#item-header-error"),
                cls="btn btn--primary",
            )
            if item.get("status") == "draft" and role_has_permission(_item_settings, _item_role, "edit_inventory")
            else ""
        )
        return await base_shell(
            breadcrumbs([(t("nav.dashboard"), "/dashboard"), (t("nav.inventory"), "/inventory"), (item.get("name") or item.get("sku") or entity_id, None)]),
            # Before the Split menu, which works out its running difference as it is drawn.
            Script(_SPLIT_DELTA_JS),
            Script(_BULK_SPLIT_JS),
            page_header(
                Span(item.get("name") or item.get("sku") or entity_id, " ",
                     status_chip("item", item.get("status"), domain="item_status")),
                _make_available_btn,
                _advanced_panel(entity_id, item, split_preview, role=_item_role, settings=_item_settings,
                                connected_connectors=_item_connectors),
                _print_label_dropdown(entity_id),
                detail_view_toggle(),
            ),
            Span("", id="item-header-error"),
            Span("", id="item-action-error"),
            _item_summary_strip(entity_id, item, price_lists, currency, category_names),
            _item_detail_tabs(entity_id, item, detail_fields, pricing_fields, ledger, currency, active_tab, category_names, price_lists=price_lists, cell_renderers=detail_renderers, base_price_list=base_price_list, role=_item_role, settings=_item_settings, connected_connectors=_item_connectors,
                              deleted_parents=deleted_parents, manufacturing=_show_mfg),
            title=page_title("page.item_detail"),
            nav_active="inventory",
            request=request,
        )

    @app.get("/api/items/{entity_id}/summary-strip")
    async def item_summary_strip(request: Request, entity_id: str):
        """The item page's key facts again, after a field on the page was saved."""
        token = _token(request)
        if not token:
            return Response("", status_code=401)
        try:
            item, company, price_lists, category_names = await asyncio.gather(
                api.get_item(token, entity_id), api.get_company(token), api.get_price_lists(token),
                api.get_category_labels(token),
            )
        except APIError as e:
            return api.refusal_response(e)
        price_lists = _with_draft_cost_list(price_lists, item, company.get("settings") or {}, _get_role(request))
        return _item_summary_strip(entity_id, item, price_lists, company.get("currency"), category_names)

    @app.get("/inventory/{entity_id}/history")
    async def item_history_page(request: Request, entity_id: str):
        """Full, paginated activity history for one item (the Activity tab shows only the
        most recent; this is the 'see all' surface). The shared History table, filtered by Event,
        Field and Who from the URL and paged here over the item's history."""
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        from urllib.parse import urlencode
        from ui.components.activity import (
            HISTORY_FILTERS, filter_history, history_choices, history_cursor, history_query, history_rows,
            history_table,
        )
        from ui.components.table import cursor_pager
        qp = request.query_params
        sizes = (25, 50, 100)
        per_page = min(per_page_value(qp.get("per_page"), 50), sizes[-1])
        filters = {k: qp.get(k) for k in HISTORY_FILTERS if qp.get(k)}
        # One page of the item's history, filtered by the ledger; the choices cover all of it.
        item, company, category_names, (page, facets) = await asyncio.gather(
            api.get_item(token, entity_id), api.get_company(token), api.get_category_labels(token),
            api.entity_history(token, entity_id, history_query(filters), limit=per_page, cursor=history_cursor(qp)))

        currency = company.get("currency")
        name = item.get("name") or item.get("sku") or entity_id

        deleted_parents = await deleted_items(token, [item.get("split_from"), item.get("transformed_from")])
        rows = filter_history(history_rows(page["items"], currency=currency,
                                           category_names=category_names, deleted=deleted_parents,
                                           docs_on=can_open(company, "celerp-docs")), filters)
        table = history_table([], rows=rows, choices=history_choices(facets), filters=filters,
                              filter_url=f"/inventory/{entity_id}/history", section_cls="section",
                              show_header=False)
        pager = cursor_pager(page, per_page, lambda cursor, l: f"/inventory/{entity_id}/history?"
                             + urlencode({**cursor, "per_page": l, **filters}), page_sizes=sizes)

        return await base_shell(
            breadcrumbs([(t("nav.dashboard"), "/dashboard"), (t("nav.inventory"), "/inventory"),
                         (name, f"/inventory/{entity_id}"), (t("inventory.breadcrumb_history"), None)]),
            page_header(
                t("inventory.history_of", name=name),
                A(t("inventory.back_to_item"), href=f"/inventory/{entity_id}", cls="btn btn--secondary"),
            ),
            Div(table, pager, cls="page-body"),
            title=page_title("inventory.page_item_history"),
            nav_active="inventory",
            request=request,
        )

    @app.get("/api/items/{entity_id}/label-templates")
    async def item_label_templates(request: Request, entity_id: str):
        """Return label template dropdown options for the print button."""
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        try:
            async with api._local_client(token, timeout=5.0, follow_redirects=False) as c:
                r = await c.get("/api/labels/templates")
                templates = r.json().get("items", []) if r.status_code == 200 else []
        except Exception:
            templates = []
        if not templates:
            return Div(
                P(t("inv.no_label_templates"), cls="dropdown-empty"),
                A(t("inv.create_template"), href="/settings/labels", cls="dropdown-link"),
            )
        print_js = """
function celerpPrintLabel(link, ev, entityId, templateId) {
    ev.preventDefault();
    link.closest('.print-label-dropdown').classList.remove('open');
    // UI-layer GET route: no API auth needed, auto-triggers window.print()
    celerpOpen('/labels/print/' + encodeURIComponent(entityId) + '?template_id=' + encodeURIComponent(templateId));
}
"""
        items = [
            A(
                tpl.get("name", "Template"),
                href="#",
                onclick=call("celerpPrintLabel", THIS, EVENT, str(entity_id), str(tpl["id"])),
                cls="dropdown-item",
            )
            for tpl in templates
        ]
        return Div(*items, Script(print_js))

    async def _recipe_section_response(token: str, entity_id: str, show_all: bool = False,
                                       flash_msg: str | None = None, flash_kind: str = "success"):
        """Fetch item + item list + currency and render the Manufacturing section."""
        item, company = await asyncio.gather(api.get_item(token, entity_id), api.get_company(token))
        items = (await api.list_items(token, {"limit": 1000})).get("items", [])
        # A component the list hides (deleted, archived) is read on its own, so its row
        # still names it: "SKU [Deleted]" for a deleted one.
        listed = {it.get("id") or it.get("entity_id") for it in items}
        unlisted = [c.get("item_id") for c in (item.get("recipe") or {}).get("components", [])
                    if c.get("item_id") and c.get("item_id") not in listed]
        try:
            hidden = await api.get_items_metadata(token, unlisted) if unlisted else {}
        except APIError:
            hidden = {}  # the rows fall back to "(unavailable)", as before
        return _recipe_section(entity_id, item, items, company.get("currency") or (company.get("settings") or {}).get("currency"),
                               show_all=show_all, flash_msg=flash_msg, flash_kind=flash_kind, hidden=hidden)

    def _recipe_saved_status(msg: str | None = None, kind: str = "saved"):
        return Div(msg if msg is not None else Span(t("inventory.saved_check"), " ", icon("check")), id="recipe-save-status", cls=f"recipe-save-status hint {kind}", hx_swap_oob="true")

    @app.get("/api/items/{entity_id}/recipe-section")
    async def recipe_section(request: Request, entity_id: str):
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        # The self-refresh (recipeSaved) includes #recipe-form, so the picker scope survives.
        show_all = str(request.query_params.get("show_all_components", "")) in ("on", "true", "1")
        try:
            return await _recipe_section_response(token, entity_id, show_all=show_all)
        except APIError as e:
            if e.status == 401:
                return P(t("error.session_expired"), cls="cell-error")
            return Div(P(e.detail, cls="cell-error"), id="recipe-section")

    async def _production_block_response(token: str, entity_id: str, flash_msg: str | None = None,
                                         flash_kind: str = "success", kept_keys: dict[str, str] | None = None):
        item, company, hub = await asyncio.gather(
            api.get_item(token, entity_id), api.get_company(token),
            api.manufacturing_item_hub(token, entity_id),
        )
        cur = company.get("currency") or (company.get("settings") or {}).get("currency")
        return _production_block(entity_id, item, hub, cur, flash_msg=flash_msg, flash_kind=flash_kind,
                                 kept_keys=kept_keys)

    @app.get("/api/items/{entity_id}/production-block")
    async def production_block(request: Request, entity_id: str):
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        try:
            return await _production_block_response(token, entity_id)
        except APIError as e:
            if e.status == 401:
                return P(t("error.session_expired"), cls="cell-error")
            return Div(P(e.detail, cls="cell-error"), id="production-block")

    # The client call each action makes, looked up when it is made. "undo:<lot id>" names the receipt to undo.
    _RUN_ACTIONS = {"start": "start_mfg_order", "complete": "complete_mfg_order", "hold": "hold_mfg_order",
                    "resume": "resume_mfg_order", "cancel": "cancel_mfg_order", "return": "return_mfg_materials",
                    "reopen": "reopen_mfg_order", "undo": "undo_mfg_receipt"}
    # The undo actions change nothing the run's row shows, so they say what they did.
    _RUN_ACTION_DONE = {"return": "inventory.wo_returned", "undo": "inventory.wo_receipt_undone",
                        "reopen": "inventory.wo_reopened"}

    async def _extra_refusal(token: str, item_id: str, negative: bool) -> str:
        """Why an extra's quantity was not sent: below zero, or not a number."""
        sku = (await api.get_item(token, item_id)).get("sku") or item_id
        return t("mfg.extra_quantity", sku=sku) if negative else f"{sku}: {t('inventory.invalid_numeric_input')}"

    @app.post("/api/items/{entity_id}/runs/{run_id}/act")
    async def run_action(request: Request, entity_id: str, run_id: str):
        """Advance a work order via its Action dropdown (action in the form body); refresh the block."""
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        form = await request.form()
        action, _, lot = str(form.get("action") or "").partition(":")
        fn = getattr(api, _RUN_ACTIONS[action]) if action in _RUN_ACTIONS else None
        if fn is None:
            return await _production_block_response(token, entity_id)
        try:
            # The run's action list carries the key it was rendered with, so a choice sent
            # again after a lost answer is recorded once; the refreshed block brings new keys.
            key = required_operation_key(form, str(form.get("action")))
            if action == "complete":
                extras, bad = _extras_entered(form)
                if bad is not None:
                    return await _production_block_response(token, entity_id, flash_kind="error",
                                                            flash_msg=await _extra_refusal(token, *bad))
                await fn(token, run_id, {"also_produces": extras}, idempotency_key=key)
            else:
                await (fn(token, run_id, lot, idempotency_key=key) if action == "undo"
                       else fn(token, run_id, idempotency_key=key))
            done = _RUN_ACTION_DONE.get(action)
            return await _production_block_response(token, entity_id, flash_msg=t(done) if done else None)
        except APIError as e:
            if e.status == 401:
                return P(t("error.session_expired"), cls="cell-error")
            # Whether it happened is not known (the answer may have been lost): the run's
            # action list keeps its key, so sending it again is the same action.
            return await _production_block_response(token, entity_id, flash_msg=error_message(e),
                                                    flash_kind="error", kept_keys={run_id: kept_operation_key(form, e)})

    @app.post("/api/items/{entity_id}/recipe-section")
    async def recipe_section_edit(request: Request, entity_id: str):
        """Structural recipe change (add/remove/clear row): persist immediately, re-render."""
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        form = await request.form()
        show_all = str(form.get("show_all_components", "")) in ("on", "true", "1")
        action = request.query_params.get("action", "")
        try:
            index = int(request.query_params.get("index", "-1"))
        except ValueError:
            index = -1
        try:
            item = await api.get_item(token, entity_id)
            recipe = item.get("recipe") or {"output_qty": 1, "components": [], "labor": [], "overhead": []}
            changed = True
            if action == "add_component":
                new_id = str(form.get("comp_new", "")).strip()
                if new_id.startswith("__scope__"):
                    # In-dropdown scope toggle for this picker: no data change, just re-render.
                    show_all = new_id == "__scope__all"
                    changed = False
                else:
                    # A process recipe can use the same ingredient in more than one step
                    # (water added in two stages of dough), so the same component may appear
                    # more than once; each line carries its own quantity and cost.
                    changed = bool(new_id)
                    if changed:
                        recipe["components"].append({"item_id": new_id, "quantity": 1})
            elif action == "add_labor":
                # The whole line is filled in the add-row, so commit all fields at once.
                new_op = str(form.get("labor_new_op", "")).strip()
                changed = bool(new_op)
                if changed:
                    kind = str(form.get("labor_new_kind") or "hourly")
                    # Fixed uses the flat amount; rate-based lines derive cost from hours x rate,
                    # so amount is 0 (the add-row's Total there is just a read-only preview).
                    amount = _num_field(form.get("labor_new_amount")) if kind == "fixed" else 0.0
                    recipe["labor"].append({
                        "operation": new_op, "kind": kind,
                        "hours": _num_field(form.get("labor_new_hours")),
                        "rate": _num_field(form.get("labor_new_rate")),
                        "amount": amount,
                    })
            elif action == "add_overhead":
                new_desc = str(form.get("oh_new_desc", "")).strip()
                changed = bool(new_desc)
                if changed:
                    recipe["overhead"].append({"description": new_desc, "amount": _num_field(form.get("oh_new_amount"))})
            elif action == "add_also":
                # The share starts at 0 (the product keeps all the value) until it is entered.
                new_id = str(form.get("also_new", "")).strip()
                changed = bool(new_id)
                if changed:
                    recipe.setdefault("also_produces", []).append({"item_id": new_id, "quantity": 1, "cost_share": 0})
            elif action == "remove_also" and 0 <= index < len(recipe.get("also_produces", [])):
                recipe["also_produces"].pop(index)
            elif action == "remove_component" and 0 <= index < len(recipe.get("components", [])):
                recipe["components"].pop(index)
            elif action == "remove_labor" and 0 <= index < len(recipe.get("labor", [])):
                recipe["labor"].pop(index)
            elif action == "remove_overhead" and 0 <= index < len(recipe.get("overhead", [])):
                recipe["overhead"].pop(index)
            elif action == "clear":
                recipe = {"output_qty": 1, "components": [], "labor": [], "overhead": []}
            else:  # "noop" (Show-all toggle) or an out-of-range index: render only
                changed = False
            if changed:
                await api.set_item_recipe(token, entity_id, _recipe_api_payload(recipe))
            return await _recipe_section_response(token, entity_id, show_all=show_all)
        except APIError as e:
            if e.status == 401:
                return P(t("error.session_expired"), cls="cell-error")
            try:
                return await _recipe_section_response(token, entity_id, show_all=show_all,
                                                      flash_msg=e.detail, flash_kind="error")
            except APIError:
                return Div(P(e.detail, cls="cell-error"), id="recipe-section")

    @app.post("/api/items/{entity_id}/recipe-autosave")
    async def recipe_autosave(request: Request, entity_id: str):
        """Persist the output quantity on change, then fire recipeSaved to re-render the section."""
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        form = await request.form()
        output_text = str(form.get("output_qty", ""))
        try:
            output_qty = api.typed_amount(output_text)
        except ValueError as refused:
            return _recipe_saved_status(api.typed_refusal(refused, t(
                "migration.err_export_number", where=t("inventory.output_qty_label"), value=output_text)), "error")
        if not output_qty > 0:
            return _recipe_saved_status(t("inventory.not_saved_quantity_positive"), "error")
        try:
            item = await api.get_item(token, entity_id)
            recipe = item.get("recipe") or {"output_qty": 1, "components": [], "labor": [], "overhead": []}
            recipe["output_qty"] = output_qty
            await api.set_item_recipe(token, entity_id, _recipe_api_payload(recipe))
            # Body is ignored (the output_qty input swaps nothing); the trigger re-renders the section.
            return "", HttpHeader("HX-Trigger", "recipeSaved")
        except APIError as e:
            if e.status == 401:
                return P(t("error.session_expired"), cls="cell-error")
            return _recipe_saved_status(t("inventory.not_saved_detail", detail=e.detail), "error")

    @app.get("/api/items/{entity_id}/recipe-cell/{section}/{idx}/{field}/edit")
    async def recipe_cell_edit(request: Request, entity_id: str, section: str, idx: int, field: str):
        """Edit mode for one recipe value: the system-standard editable cell."""
        from ui.components.table import editable_cell
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        cell_type = _RECIPE_CELLS.get(section, {}).get(field)
        if cell_type is None:
            return P(t("inventory.unknown_recipe_field"), cls="cell-error")
        try:
            item = await api.get_item(token, entity_id)
        except APIError as e:
            return P(e.detail, cls="cell-error")
        rows_ = (item.get("recipe") or {}).get(section, [])
        value = rows_[idx].get(field, "") if 0 <= idx < len(rows_) else ""
        return editable_cell(
            entity_id=entity_id, field=f"recipe__{section}__{idx}__{field}", value=value,
            cell_type=cell_type,
            options=list(_LABOR_KINDS) if field == "kind" else None,
            restore_url=f"/api/items/{entity_id}/recipe-cell/{section}/{idx}/{field}/display",
            label_map=_labor_kind_labels() if field == "kind" else None,
        )

    @app.get("/api/items/{entity_id}/recipe-cell/{section}/{idx}/{field}/display")
    async def recipe_cell_display(request: Request, entity_id: str, section: str, idx: int, field: str):
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        if _RECIPE_CELLS.get(section, {}).get(field) is None:
            return P(t("inventory.unknown_recipe_field"), cls="cell-error")
        try:
            item = await api.get_item(token, entity_id)
        except APIError as e:
            return P(e.detail, cls="cell-error")
        rows_ = (item.get("recipe") or {}).get(section, [])
        value = rows_[idx].get(field, "") if 0 <= idx < len(rows_) else ""
        return _recipe_cell(entity_id, section, idx, field, value)

    # ── Production workflow (ordered build steps) ────────────────────────────
    async def _workflow_section_response(token: str, entity_id: str):
        item = await api.get_item(token, entity_id)
        return _workflow_section(entity_id, item)

    @app.get("/api/items/{entity_id}/workflow-section")
    async def workflow_section(request: Request, entity_id: str):
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        try:
            return await _workflow_section_response(token, entity_id)
        except APIError as e:
            if e.status == 401:
                return P(t("error.session_expired"), cls="cell-error")
            return Div(P(e.detail, cls="cell-error"), id="workflow-section")

    attachment_sender("/api/items/{entity_id}/workflow-section", "edit_inventory")
    @app.post("/api/items/{entity_id}/workflow-section")
    async def workflow_section_edit(request: Request, entity_id: str):
        """Structural workflow change (add / remove / reorder / set or upload a step reference)."""
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        action = request.query_params.get("action", "")
        form = await request.form()
        try:
            index = int(request.query_params.get("index", "-1"))
        except ValueError:
            index = -1
        try:
            item = await api.get_item(token, entity_id)
            steps = list((item.get("workflow") or {}).get("steps") or [])
            if action == "add":
                steps.append({"station": "", "instructions": "",
                              "time_value": 0, "time_unit": "min", "wait": False})
            elif action == "remove" and 0 <= index < len(steps):
                steps.pop(index)
            elif action == "reorder":
                order = [s for s in str(form.get("order", "")).split(",") if s]
                by_id = {s.get("id"): s for s in steps}
                seen = set(order)
                steps = [by_id[i] for i in order if i in by_id] + [s for s in steps if s.get("id") not in seen]
            elif action == "clear_ref" and 0 <= index < len(steps):
                steps[index]["ref_file_id"] = None
            elif action == "upload_ref" and 0 <= index < len(steps):
                up = form.get("file")
                if up is not None:
                    meta = await api.upload_item_file(token, entity_id, up)
                    steps[index]["ref_file_id"] = meta.get("file_id") or meta.get("id")
            await api.set_item_workflow(token, entity_id, {"steps": steps})
            return await _workflow_section_response(token, entity_id)
        except APIError as e:
            if e.status == 401:
                return P(t("error.session_expired"), cls="cell-error")
            return Div(P(e.detail, cls="cell-error"), id="workflow-section")

    @app.get("/api/items/{entity_id}/workflow-cell/{idx}/{field}/edit")
    async def workflow_cell_edit(request: Request, entity_id: str, idx: int, field: str):
        from ui.components.table import editable_cell
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        cell_type = _WORKFLOW_CELLS.get(field)
        if cell_type is None:
            return P(t("inventory.unknown_workflow_field"), cls="cell-error")
        try:
            item = await api.get_item(token, entity_id)
        except APIError as e:
            return P(e.detail, cls="cell-error")
        steps = (item.get("workflow") or {}).get("steps") or []
        value = steps[idx].get(field, "") if 0 <= idx < len(steps) else ""
        options = list(_WORKFLOW_TIME_UNITS) if field == "time_unit" else None
        allow_custom = False
        if field == "station":
            # Dropdown of the company's work centers, with an add-new option (GDR §2i searchable).
            try:
                centers = (await api.list_work_centers(token)).get("items", [])
            except APIError:
                centers = []
            options = [c.get("name") for c in centers if c.get("name")] + [
                ("__new__:/settings/manufacturing#work-centers", t("inventory.add_new_work_center"))]
            allow_custom = True
        return editable_cell(
            entity_id=entity_id, field=f"workflow__{idx}__{field}", value=value, cell_type=cell_type,
            options=options, allow_custom=allow_custom,
            restore_url=f"/api/items/{entity_id}/workflow-cell/{idx}/{field}/display",
        )

    @app.get("/api/items/{entity_id}/workflow-cell/{idx}/{field}/display")
    async def workflow_cell_display(request: Request, entity_id: str, idx: int, field: str):
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        if _WORKFLOW_CELLS.get(field) is None:
            return P(t("inventory.unknown_workflow_field"), cls="cell-error")
        try:
            item = await api.get_item(token, entity_id)
        except APIError as e:
            return P(e.detail, cls="cell-error")
        steps = (item.get("workflow") or {}).get("steps") or []
        value = steps[idx].get(field, "") if 0 <= idx < len(steps) else ""
        return _workflow_cell(entity_id, idx, field, value)

    @app.get("/inventory/{entity_id}/worksheet/print")
    async def worksheet_print(request: Request, entity_id: str):
        """Standalone printable production worksheet (auto window.print(); user saves as PDF)."""
        from ui.routes.reports import _company_today
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        try:
            item = await api.get_item(token, entity_id)
        except APIError as e:
            return P(str(e.detail), cls="cell-error")
        items = (await api.list_items(token, {"limit": 1000, "status": "all"})).get("items", [])
        items += (await deleted_items(token, [c.get("item_id") for c in (item.get("recipe") or {}).get("components", [])])).values()
        cat = item.get("category") or ""
        category = category_label(cat, (await api.get_category_labels(token)).get(cat)) if cat else ""
        today = await _company_today(token)
        return html_response(_worksheet_print_view(entity_id, item, items, today, category))

    @app.post("/api/items/{entity_id}/gallery-hero/{file_id}")
    async def gallery_set_hero(request: Request, entity_id: str, file_id: str):
        """Set a file as the hero image by clicking its gallery thumbnail; re-render the gallery."""
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        try:
            await api.set_item_file_hero(token, entity_id, file_id)
            item = await api.get_item(token, entity_id)
        except APIError as e:
            return P(str(e.detail), cls="cell-error")
        return _workflow_gallery(entity_id, item)

    @app.get("/api/items/{entity_id}/field/{field}/edit")
    async def field_edit_cell(request: Request, entity_id: str, field: str):
        return await _edit_cell(request, entity_id, field)

    async def _edit_cell(request: Request, entity_id: str, field: str, typed: str | None = None):
        """The editor for one field, holding the stored value or, after a refusal, what was typed."""
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        try:
            schema, item, cat_schemas, locs, company = await asyncio.gather(
                api.get_item_schema(token),
                api.get_item(token, entity_id),
                api.get_all_category_schemas(token),
                api.get_locations(token),
                api.get_company(token),
            )
        except APIError as e:
            return P(e.detail, cls="cell-error")
        if not role_has_permission(company.get("settings") or {}, _get_role(request), "edit_inventory"):
            # Without the edit permission, swap back a non-editable display cell
            # (a role granted the write in the matrix keeps its input).
            from ui.components.table import display_cell
            _f = next((x for x in schema if x.get("key") == field), {})
            return display_cell(entity_id=entity_id, field=field, value=item.get(field, ""),
                                cell_type=_f.get("type", "text"), editable=False, domain="item_status")
        if not_applicable := _not_applicable_cell(company, item, entity_id, field, explain=True):
            return not_applicable
        if field in _locked_edit_keys(schema, _get_role(request), company.get("settings") or {}, is_draft=is_draft(item)):
            # Amount fields and sell_by (edit_inventory_amounts) and prices
            # (set_inventory_prices): this GET is the single edit-entry chokepoint, so
            # no gated cell can enter edit state without the permission, however it rendered.
            # Draft items keep amounts and cost authorable - the lock attaches when the
            # item is committed to available (status re-read per edit).
            from ui.components.table import display_cell
            _f = next((x for x in schema if x.get("key") == field), {})
            return display_cell(entity_id=entity_id, field=field, value=item.get(field, ""),
                                cell_type=_f.get("type", "number"), editable=False)
        locations = locs.get("items", [])

        # Virtual total field (e.g. cost_price_total): show editable cell with computed value
        virtual_fields = {f["key"]: f for f in schema if f.get("virtual")}
        if field in virtual_fields:
            from ui.components.table import editable_cell
            if field == "cost_price_total":
                # The cell opens on the lot's value only where its goods cost is known: a
                # value of unknown cost is not offered as a number to confirm by accident.
                opened = _cost_door_text(item, company.get("currency"), per_unit=False)
                cell = editable_cell(entity_id=entity_id, field=field, value=opened if typed is None else typed,
                                     cell_type="money", options=[], allow_custom=True, opened=opened,
                                     opened_version=item.get("_version"))
                if not goods_cost_known(item) and to_float(item.get("cost_total") or 0):
                    # Its value can only be cleared on purpose, never by a blank save.
                    cell(Button(
                        t("inventory.clear_cost"), type="button", cls="btn btn--secondary btn--sm",
                        onmousedown="event.preventDefault()",
                        hx_patch=f"/api/items/{entity_id}/field/{field}",
                        hx_vals=json.dumps({"value": "", "clear": "1", "opened_version": item.get("_version")}),
                        hx_target="closest td", hx_swap="outerHTML"))
                return cell
            paired = virtual_fields[field].get("paired_with", "")
            price, qty = (to_decimal(item.get(k), tolerant=True) for k in (paired, "quantity"))
            total = price * qty if price is not None and qty is not None else None
            display_val = input_money(total, company.get("currency")) if total else ""
            return editable_cell(entity_id=entity_id, field=field, value=display_val,
                                 cell_type="money", options=[], allow_custom=True)
        f_def, cell_type, options, allow_custom = _resolve_field_def(field, schema, cat_schemas, item, locations)
        from ui.components.table import editable_cell
        # Apply unit-field override (sell_by, purchase_unit, weight_unit → searchable select)
        if field in _UNIT_FIELDS:
            try:
                units_resp = await api.get_units(token)
                unit_names = [u["name"] for u in units_resp if u.get("name")]
                weight_unit_names = [u["name"] for u in units_resp if u.get("unit_type") == "weight"]
            except Exception:
                unit_names = []
                weight_unit_names = []
            cell_type, options, allow_custom = _apply_unit_field_override(field, cell_type, options, allow_custom, unit_names, weight_unit_names)
        label_map: dict | None = _unit_labels(field, options)
        if field == "category":
            label_map = await api.get_category_labels(token)
        elif field == "inventory_type":
            label_map = _inventory_type_labels()
        edit_value = item.get(field, "")
        custom_hint = _unit_field_hint(field)
        if field == "default_sell_qty":
            # Full from the list, a number typed in the same box, or back to the unit's default,
            # whatever a stored schema says.
            cell_type, allow_custom, label_map = "select", True, _sell_qty_labels()
            options = [("", t("field.option.default_sell_qty_unset")), FULL]
            custom_hint = t("item.default_sell_qty_pick_or_type")
            edit_value = _sell_qty_text(item, await _units_by_name(token))
        # location_name: render a select cell with locations + "Add new" as last option
        if field == "location_name":
            loc_names = [loc.get("name", "") for loc in locations if loc.get("name")]
            current_val = str(item.get("location_name") or "")
            restore_url = f"/api/items/{entity_id}/field/{field}/display"
            patch_url = f"/api/items/{entity_id}/field/{field}"
            swap = dict(hx_patch=patch_url, hx_target="closest td", hx_swap="outerHTML", hx_include="this")
            escape_js = call("celerpCellKey", THIS, EVENT, {"url": restore_url})
            onchange_js = call("celerpAddNew", THIS, "__add_new__", "/settings/inventory?tab=locations", True, current_val)
            return Td(
                Select(
                    *[Option(n, value=n, selected=(n == current_val)) for n in loc_names],
                    Option(t("inventory.add_new_location"), value="__add_new__"),
                    name="value", **swap, hx_trigger="change[this.value!='__add_new__']",
                    cls="cell-input cell-input--select", autofocus=True,
                    onkeydown=escape_js,
                    onchange=onchange_js,
                ),
                cls="cell cell--editing",
            )
        # Reorder fields: carry the velocity suggestion as a grey placeholder while editing
        # an empty field (a hint only - it is never submitted, so the stored value is unaffected).
        _placeholder = await _reorder_placeholder(token, entity_id, field, item.get(field))
        opened = opened_version = None
        if field in _COST_CELLS:
            # Opens on the text the cell shows; a lot of unknown goods cost opens empty.
            opened = edit_value = _cost_door_text(item, company.get("currency"), per_unit=field == "cost_price")
            opened_version = item.get("_version")
        return editable_cell(entity_id=entity_id, field=field, value=edit_value if typed is None else typed,
                             cell_type=cell_type, options=options, allow_custom=allow_custom,
                             custom_hint=custom_hint, label_map=label_map, placeholder=_placeholder, opened=opened,
                             opened_version=opened_version)

    @app.get("/api/items/{entity_id}/field/{field}/display")
    async def field_display_cell(request: Request, entity_id: str, field: str):
        """Restore a cell to display (read-only) state — used by Escape key handler."""
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        try:
            schema, item, cat_schemas, locs, company = await asyncio.gather(
                api.get_item_schema(token),
                api.get_item(token, entity_id),
                api.get_all_category_schemas(token),
                api.get_locations(token),
                api.get_company(token),
            )
        except APIError as e:
            return P(e.detail, cls="cell-error")
        locations = locs.get("items", [])
        if not_applicable := _not_applicable_cell(company, item, entity_id, field):
            return not_applicable
        # ESC restore inherits the same read-only state as the static cell, so a
        # restored gated cell never re-offers click-to-edit without the permission.
        schema = _apply_edit_permission(schema, _get_role(request), company.get("settings") or {}, is_draft=is_draft(item))
        f_def, cell_type, options, _ = _resolve_field_def(field, schema, cat_schemas, item, locations)
        if field == "default_sell_qty":
            return _default_sell_qty_cell(entity_id, item, f_def, await _units_by_name(token))
        from ui.components.table import display_cell
        label_map: dict | None = None
        if field == "category":
            label_map = await api.get_category_labels(token)
        elif field == "inventory_type":
            label_map = _inventory_type_labels()
        # Virtual total fields store no value in item state; derive from primitives
        virtual_fields = {f["key"]: f for f in schema if f.get("virtual")}
        if field in virtual_fields:
            currency = (company or {}).get("currency") or "USD"
            return _virtual_total_cell(entity_id, field, item, currency)
        # Reorder fields: keep the grey suggestion visible instantly on Escape (empty field).
        _placeholder = await _reorder_placeholder(token, entity_id, field, item.get(field))
        return display_cell(entity_id=entity_id, field=field, value=item.get(field, ""),
                            cell_type=cell_type, options=options,
                            editable=f_def.get("editable", True) if f_def else True,
                            label_map=label_map, placeholder=_placeholder, domain="item_status")

    _PAIRED_FIELDS: dict[str, str] = {"quantity": "sell_by", "sell_by": "quantity",
                                      "weight": "weight_unit", "weight_unit": "weight",
                                      "gross_weight": "gross_weight_unit", "gross_weight_unit": "gross_weight",
                                      "purchase_unit": "purchase_conversion_factor",
                                      "purchase_conversion_factor": "purchase_unit"}

    def _pair_column(field: str) -> str:
        """The table column a paired field is shown in: the amount of an amount/unit pair,
        purchase_unit for the purchase triple."""
        if field in ("purchase_unit", "purchase_conversion_factor"):
            return "purchase_unit"
        return field if field in ("quantity", "weight", "gross_weight") else _PAIRED_FIELDS[field]

    async def _refused_cell(request: Request, entity_id: str, field: str, detail: str, typed: str | None):
        """A refused edit keeps the cell's editor open, holding what was typed (None: the value as
        it is now), with the reason under it, so the user can correct the value or press Esc, never
        left without a cell to retry."""
        edit = _paired_edit_cell if field in _PAIRED_FIELDS else _edit_cell
        cell = await edit(request, entity_id, field, typed)
        if cell.tag != "td":
            return P(detail, cls="cell-error")
        cell.attrs["class"] = f'{cell.attrs.get("class", "")} cell--error'.strip()
        return cell(P(detail, cls="cell-error"))

    # The refusals of a sell unit switch whose way out is the quantity in the new unit, given
    # with the change (units.sell_unit_needs_quantity; services.resolve_item_amounts' switch refusals).
    _NEEDS_QUANTITY_IN_UNIT = {"inventory.err_sell_unit_needs_quantity", "inventory.err_switch_needs_weight",
                               "inventory.err_switch_needs_pieces", "inventory.err_switch_needs_quantity"}

    def _quantity_in_unit_cell(entity_id: str, unit: str, detail: str, typed: str = ""):
        """The Qty cell asking for the quantity in the sell unit just picked (``unit``) when the
        move onto it needs one (a refusal in _NEEDS_QUANTITY_IN_UNIT): the quantity
        and the unit save together, and Esc leaves both as they were."""
        from ui.components.table import editable_cell
        cell = editable_cell(entity_id=entity_id, field="quantity", value=typed, cell_type="number",
                             restore_url=f"/api/items/{entity_id}/field/quantity/paired-display",
                             placeholder=display_unit(unit), extra_vals={"sell_by": unit})
        cell.attrs["data-col"] = "quantity"
        cell.attrs["class"] = f'{cell.attrs.get("class", "")} cell--error'.strip()
        return cell(P(detail, cls="cell-error"))

    async def _write_cost_cell(request: Request, entity_id: str, field: str, old_item: dict, form,
                               corrections: list[dict]):
        """Write the cost a cost cell sent back, or the cell's refusal: a stale edit (409) reopens
        on the cost as it is now, any other refusal on what was typed. None once written."""
        typed = str(form.get("value", ""))
        try:
            change = _cost_written_back(old_item, typed, form.get("opened"), await _company_currency(_token(request)),
                                        per_unit=field == "cost_price")
            if change:
                corrections.append(await _patch_cost(_token(request), entity_id, old_item, change, _opened_version(form)))
        except CostRefused as exc:
            return await _refused_cell(request, entity_id, field, refusal_text(exc.detail), typed)
        except APIError as e:
            if not _is_version_stale(e):
                raise
            return _stale(await _refused_cell(request, entity_id, field, error_message(e), None))
        return None

    @app.patch("/api/items/{entity_id}/field/{field}")
    async def field_patch(request: Request, entity_id: str, field: str):
        corrections: list[dict] = []
        out = await _field_patch(request, entity_id, field, corrections)
        headers = await _cost_correction_toast(_token(request), corrections)
        if not headers:
            return out
        if isinstance(out, Response):
            out.headers["HX-Trigger"] = headers["HX-Trigger"]
            return out
        return (*(out if isinstance(out, tuple) else (out,)), *(HttpHeader(k, v) for k, v in headers.items()))

    async def _field_patch(request: Request, entity_id: str, field: str, corrections: list[dict]):
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        form = await request.form()
        value: str | float | bool = str(form.get("value", ""))
        # A quantity given in the sell unit just picked saves with it (_quantity_in_unit_cell).
        new_unit = str(form.get("sell_by") or "").strip() if field == "quantity" else ""

        # Workflow cells (field = workflow__{idx}__{name}): patch one value on the persisted
        # workflow and swap ONLY that cell back. No section reload — the running total is
        # recomputed client-side (WORKFLOW_JS) so editing a unit never reloads the page.
        if field.startswith("workflow__"):
            from ui.components.table import editable_cell
            try:
                _, idx_s, fname = field.split("__", 2)
                idx = int(idx_s)
            except ValueError:
                return P(t("inventory.bad_workflow_field"), cls="cell-error")
            restore_url = f"/api/items/{entity_id}/workflow-cell/{idx}/{fname}/display"
            cell_type = _WORKFLOW_CELLS.get(fname)
            if cell_type is None:
                return P(t("inventory.unknown_workflow_field"), cls="cell-error")
            if cell_type == "number":
                try:
                    value = api.typed_amount(str(value or "0"))
                except (ValueError, TypeError) as refused:
                    edit_td = editable_cell(entity_id=entity_id, field=field, value=str(form.get("value", "")),
                                            cell_type="number", restore_url=restore_url)
                    edit_td.attrs["class"] = (edit_td.attrs.get("class", "") + " cell--error").strip()
                    edit_td.attrs["title"] = t("inventory.not_saved_detail",
                                               detail=api.typed_refusal(refused, t("inventory.invalid_numeric_input")))
                    return edit_td
            try:
                item = await api.get_item(token, entity_id)
                steps = list((item.get("workflow") or {}).get("steps") or [])
                if not (0 <= idx < len(steps)):
                    return P(t("inventory.step_gone_reload"), cls="cell-error")
                steps[idx][fname] = value
                await api.set_item_workflow(token, entity_id, {"steps": steps})
                item = await api.get_item(token, entity_id)
                fresh = (item.get("workflow") or {}).get("steps") or []
                new_val = fresh[idx].get(fname, "") if 0 <= idx < len(fresh) else ""
                return _workflow_cell(entity_id, idx, fname, new_val)
            except APIError as e:
                if e.status == 401:
                    return P(t("error.session_expired"), cls="cell-error")
                edit_td = editable_cell(entity_id=entity_id, field=field, value=str(form.get("value", "")),
                                        cell_type=_WORKFLOW_CELLS.get(fname, "text"), restore_url=restore_url,
                                        options=list(_WORKFLOW_TIME_UNITS) if fname == "time_unit" else None)
                edit_td.attrs["class"] = (edit_td.attrs.get("class", "") + " cell--error").strip()
                edit_td.attrs["title"] = t("inventory.not_saved_detail", detail=e.detail)
                return edit_td

        # Recipe cells (field = recipe__{section}__{idx}__{name}): patch one value on the
        # persisted recipe, then return the display cell + cost card refresh (out-of-band).
        if field.startswith("recipe__"):
            from ui.components.table import editable_cell
            try:
                _, section, idx_s, fname = field.split("__", 3)
                idx = int(idx_s)
            except ValueError:
                return P(t("inventory.bad_recipe_field"), cls="cell-error")
            cell_type = _RECIPE_CELLS.get(section, {}).get(fname)
            if cell_type is None:
                return P(t("inventory.unknown_recipe_field"), cls="cell-error")
            restore_url = f"/api/items/{entity_id}/recipe-cell/{section}/{idx}/{fname}/display"
            if cell_type == "number":
                refusal = None
                try:  # a rate or amount is read as typed (api.typed_amount), as every typed figure is
                    value = api.typed_amount(str(value) or 0)
                except APIError as e:
                    value, refusal = None, error_message(e)
                except (ValueError, TypeError):
                    value = None
                # A component a recipe uses must be more than nothing (the API refuses it too).
                if value is None or (section == "components" and not value > 0):
                    edit_td = editable_cell(entity_id=entity_id, field=field, value=str(form.get("value", "")),
                                            cell_type="number", restore_url=restore_url)
                    edit_td.attrs["class"] = (edit_td.attrs.get("class", "") + " cell--error").strip()
                    if refusal:
                        edit_td.attrs["title"] = t("inventory.not_saved_detail", detail=refusal)
                    elif value is not None:
                        edit_td.attrs["title"] = t("inventory.not_saved_quantity_positive")
                    return edit_td
            try:
                item = await api.get_item(token, entity_id)
                recipe = item.get("recipe") or {}
                rows_ = recipe.get(section) or []
                if not (0 <= idx < len(rows_)):
                    return P(t("inventory.row_gone_reload"), cls="cell-error")
                rows_[idx][fname] = value
                await api.set_item_recipe(token, entity_id, _recipe_api_payload(recipe))
                item = await api.get_item(token, entity_id)
                fresh = (item.get("recipe") or {}).get(section, [])
                new_val = fresh[idx].get(fname, "") if 0 <= idx < len(fresh) else ""
                # A <td> swap cannot carry OOB siblings (table fragment parsing mangles them);
                # fire recipeSaved instead, which the cost card + status listen for.
                return _recipe_cell(entity_id, section, idx, fname, new_val), HttpHeader("HX-Trigger", "recipeSaved")
            except APIError as e:
                if e.status == 401:
                    return P(t("error.session_expired"), cls="cell-error")
                # Keep the user in the editor with the system-standard error styling.
                edit_td = editable_cell(entity_id=entity_id, field=field, value=str(form.get("value", "")),
                                        cell_type=cell_type, restore_url=restore_url,
                                        options=list(_LABOR_KINDS) if fname == "kind" else None,
                                        label_map=_labor_kind_labels() if fname == "kind" else None)
                edit_td.attrs["class"] = (edit_td.attrs.get("class", "") + " cell--error").strip()
                edit_td.attrs["title"] = t("inventory.not_saved_detail", detail=e.detail)
                return edit_td

        # Convert bool fields from string to proper bool
        if field == "allow_splitting":
            value = value.lower() in ("true", "1", "yes")
        elif field == "default_sell_qty" and not str(value).strip():
            value = None  # blanking it clears it: a scan then takes the unit's default
        elif field in _COST_CELLS:
            # The cost owner reads the text as typed; only the clear button clears unasked.
            value = None if form.get("clear") == "1" else value
        # Convert numeric fields from string to float
        elif field == "quantity" or field.endswith("_price") or field.endswith("_price_total"):
            raw_str = str(form.get("value", ""))
            if raw_str.strip() == "" and field != "quantity":
                value = None  # blanking an optional price/cost cell = clear it (issue #202)
            else:
                try:
                    value = api.typed_amount(value)
                except APIError as e:
                    return await _refused_cell(request, entity_id, field, error_message(e), raw_str)
                except (ValueError, TypeError):
                    # Return editable cell with error so user can correct without a page reload.
                    if new_unit:
                        return _quantity_in_unit_cell(entity_id, new_unit, t("error.invalid_input"), raw_str)
                    cell_type = "number" if field == "quantity" else "money"
                    patch_url = f"/api/items/{entity_id}/field/{field}"
                    restore_url = (
                        f"/api/items/{entity_id}/field/{field}/paired-display"
                        if field in _PAIRED_FIELDS
                        else f"/api/items/{entity_id}/field/{field}/display"
                    )
                    from ui.components.table import editable_cell
                    edit_td = editable_cell(
                        entity_id=entity_id, field=field, value=raw_str,
                        cell_type=cell_type, restore_url=restore_url,
                    )
                    edit_td.attrs["class"] = (edit_td.attrs.get("class", "") + " cell--error").strip()
                    return edit_td

        try:
            if value is None:
                # Clearing an optional price/cost field (issue #202): unset it. A "<x>_price_total"
                # cell is virtual — clear its underlying unit price (cost maps to cost_total, which is
                # the canonical primitive for cost).
                if field.endswith("_price_total"):
                    _unit = field[: -len("_total")]          # retail_price_total -> retail_price
                    clear_field = "cost_total" if _unit == "cost_price" else _unit
                else:
                    clear_field = "cost_total" if field == "cost_price" else field
                old_item = await api.get_item(token, entity_id)
                try:
                    corrections.append(await api.patch_item(
                        token, entity_id, {clear_field: {"old": old_item.get(clear_field), "new": None}},
                        expected_version=_opened_version(form) if clear_field == "cost_total" else None))
                except APIError as e:
                    if not _is_version_stale(e):
                        raise
                    return _stale(await _refused_cell(request, entity_id, field, error_message(e), None))
            elif field == "location_name":
                # Transfer requires location_id; resolve name → id from locations list
                locs = (await api.get_locations(token)).get("items", [])
                loc = next((l for l in locs if l.get("name") == value), None)
                if loc is None:
                    return P(t("inventory.unknown_location", value=value), cls="cell-error")
                await api.transfer_item(token, entity_id, loc.get("location_id") or loc.get("id", ""))
            elif field.endswith("_price_total"):
                # Virtual total field: patch cost_total directly; back-calculate unit for other price lists.
                # Return: a placeholder td (keeps the cell in place) + OOB row reload (refreshes all cells
                # with correct formatting). Single-cell render can't work here because cost_total is not
                # a schema field, so field resolution produces no formatting.
                unit_price_field = field[: -len("_total")]  # e.g. "cost_price_total" → "cost_price"
                old_item = await api.get_item(token, entity_id)
                if unit_price_field == "cost_price":
                    # The cell shows the lot's whole value, landed cost included.
                    refused = await _write_cost_cell(request, entity_id, field, old_item, form, corrections)
                    if refused is not None:
                        return refused
                else:
                    qty = float(old_item.get("quantity") or 0)
                    if qty == 0:
                        return P(t("error.cannot_divide_by_zero_qty"), cls="cell-error")
                    # Derive the unit price (a rate) at the fewest decimals that make rate*qty
                    # reconcile to the entered total - so the typed total is honoured exactly and the
                    # stored rate stays clean. Same helper as CSV import (DRY) -> both pages agree.
                    try:
                        _co = await api.get_company(token)
                        _cur = (_co.get("currency") or "").strip() or "USD"
                    except Exception:
                        _cur = "USD"
                    from celerp.services.money import unit_price_from_total, to_stored_float
                    unit_price = to_stored_float(unit_price_from_total(value, qty, _cur))
                    old_unit_price = old_item.get(unit_price_field)
                    await api.patch_item(token, entity_id, {unit_price_field: {"old": old_unit_price, "new": unit_price}})
                safe_id = entity_id.replace(":", "-")
                # Fetch updated item and currency for cell rendering
                updated_item = await api.get_item(token, entity_id)
                try:
                    company = await api.get_company(token)
                    currency = (company.get("currency") or "").strip() or None
                except Exception:
                    currency = None
                flat = _flatten_item_attrs(updated_item)
                total_td = _virtual_total_cell(entity_id, field, flat, currency)
                if unit_price_field != "cost_price":
                    return total_td
                # Cell 2: cost_price (OOB swap into its existing td by id)
                unit_cost = flat.get("cost_price")
                unit_inner = Span(fmt_rate(unit_cost, currency), cls="cell-money") if unit_cost is not None else Span("--")
                sell_by = (flat.get("sell_by") or "").strip()
                annotation = Span(f"/ {display_unit(sell_by)}", cls="cell-price-unit") if sell_by else ""
                unit_td = Td(
                    unit_inner, annotation,
                    id=f"cell-{safe_id}-cost_price",
                    hx_swap_oob="true",
                    cls="cell cell--money cell--clickable",
                    data_col="cost_price",
                    hx_get=f"/api/items/{entity_id}/field/cost_price/edit",
                    hx_target="this", hx_swap="outerHTML", hx_trigger="dblclick",
                )
                return total_td, unit_td
            else:
                # Fetch old value before patching so activity log shows old → new.
                # get_item returns a flatten_item result: attribute fields are already
                # promoted to top level, so old_item.get(field) is always authoritative.
                old_item = await api.get_item(token, entity_id)
                if field in _COST_CELLS:
                    # The unit cost shown is the lot's value per unit, landed cost included.
                    refused = await _write_cost_cell(request, entity_id, field, old_item, form, corrections)
                    if refused is not None:
                        return refused
                else:
                    old_val = old_item.get(field)
                    changes = {field: {"old": old_val, "new": value}}
                    if new_unit:
                        changes["sell_by"] = {"old": old_item.get("sell_by"), "new": new_unit}
                    await api.patch_item(token, entity_id, changes)
            schema, item, cat_schemas, locs_data = await asyncio.gather(
                api.get_item_schema(token),
                api.get_item(token, entity_id),
                api.get_all_category_schemas(token),
                api.get_locations(token),
            )
        except APIError as e:
            if e.status == 401:
                return P(t("error.session_expired"), cls="cell-error")
            if field == "sell_by" and (e.data or {}).get("message_key") in _NEEDS_QUANTITY_IN_UNIT:
                return _quantity_in_unit_cell(entity_id, str(value), e.detail)
            if new_unit:
                return _quantity_in_unit_cell(entity_id, new_unit, e.detail, str(form.get("value", "")))
            return await _refused_cell(request, entity_id, field, e.detail, str(form.get("value", "")))

        locations = locs_data.get("items", [])
        try:
            _fp_company = await api.get_company(token)
        except Exception:
            _fp_company = {}
        schema = _apply_edit_permission(schema, _get_role(request), _fp_company.get("settings") or {}, is_draft=is_draft(item))
        f_def, cell_type, options, _ = _resolve_field_def(field, schema, cat_schemas, item, locations)
        # Category change: context-aware response
        if field == "category":
            safe_id = entity_id.replace(":", "-")
            if _on_item_page(request):
                # Detail page: return display cell + OOB reload of attributes section
                label_map = await api.get_category_labels(token)
                f_def2, cell_type2, options2, _ = _resolve_field_def(field, schema, cat_schemas, item, locations)
                from ui.components.table import display_cell
                cat_cell = display_cell(
                    entity_id=entity_id, field=field, value=item.get(field, ""),
                    cell_type=cell_type2, options=options2,
                    editable=f_def2.get("editable", True) if f_def2 else True,
                    label_map=label_map,
                )
                oob_reload = Div(
                    hx_get=f"/api/items/{entity_id}/attributes-section",
                    hx_trigger="load",
                    hx_swap="outerHTML",
                    hx_swap_oob="true",
                    id="item-attributes-section",
                )
                return cat_cell, oob_reload
            else:
                # List page: row reload
                return Div(
                    hx_get=f"/api/items/{entity_id}/row",
                    hx_trigger="load",
                    hx_target=f"#row-{safe_id}",
                    hx_swap="outerHTML",
                    style="display:none",
                )
        # Allow-splitting change: return the toggled cell plus an OOB replacement of the
        # Default Sell Qty cell, which locks or unlocks with it (value kept). On the detail
        # page also an OOB reload of the actions card so the Split card reflects the new
        # value without a page reload, mirroring the category -> attributes-section idiom above.
        if field == "allow_splitting":
            from ui.components.table import display_cell
            split_cell = display_cell(
                entity_id=entity_id, field=field, value=item.get(field, ""),
                cell_type=cell_type, options=options,
                editable=f_def.get("editable", True) if f_def else True,
            )
            sell_qty_def = next((f for f in schema if f["key"] == "default_sell_qty"), None)
            sell_qty_cell = _default_sell_qty_cell(entity_id, item, sell_qty_def, await _units_by_name(token), oob=True)
            if _on_item_page(request):
                oob_reload = Div(
                    hx_get=f"/api/items/{entity_id}/advanced-panel",
                    hx_trigger="load",
                    hx_swap="outerHTML",
                    hx_swap_oob="true",
                    id="item-advanced-panel",
                )
                return split_cell, sell_qty_cell, oob_reload
            return split_cell, sell_qty_cell
        # Paired fields: return the combined paired cell after save
        if field in _PAIRED_FIELDS:
            try:
                paired_td = await _paired_display(token, entity_id, field, _get_role(request), _fp_company.get("settings") or {})
            except Exception:
                paired_td = None
            if paired_td is not None:
                # If quantity changes, any virtual total columns (e.g. cost_price_total) must refresh
                has_virtual_totals = any(f2.get("virtual") and f2.get("type") == "money" for f2 in schema)
                if field == "quantity" and has_virtual_totals:
                    safe_id = entity_id.replace(":", "-")
                    # Re-fetch updated item for new virtual total values
                    updated_item = await api.get_item(token, entity_id)
                    flat = _flatten_item_attrs(updated_item)
                    try:
                        company = await api.get_company(token)
                        currency2 = (company.get("currency") or "").strip() or None
                    except Exception:
                        currency2 = None
                    # Build OOB cells for all virtual totals; the item page shows no total columns
                    oob_cells = [] if _on_item_page(request) else [
                        _virtual_total_cell(entity_id, vf["key"], flat, currency2, oob=True)
                        for vf in schema if vf.get("virtual") and vf.get("type") == "money"
                    ]
                    # Also re-render derived weight/pieces cells (qty value changed)
                    try:
                        units_resp2 = await api.get_units(token)
                        _umap2 = {u["name"]: u for u in units_resp2 if u.get("name")}
                        unit_names2 = [u["name"] for u in units_resp2 if u.get("name")]
                    except Exception:
                        _umap2, unit_names2 = {}, []
                    cell_renderers2 = _inventory_cell_renderers(schema, unit_names2, _umap2)
                    for derive_field in ("weight", "pieces", *(("default_sell_qty",) if new_unit else ())):
                        if derive_field not in cell_renderers2:
                            continue
                        rendered = cell_renderers2[derive_field](entity_id, flat)
                        children = list(rendered.children) if hasattr(rendered, "children") else []
                        attrs = {k: v for k, v in rendered.attrs.items() if k not in ("id",)}
                        oob_cells.append(Td(*children, id=f"cell-{safe_id}-{derive_field}",
                                            hx_swap_oob="true", **attrs))
                    return paired_td, *oob_cells
                # sell_by change: re-render weight and pieces cells via shared renderers so
                # they correctly switch between derived (read-only) and paired/editable display,
                # and the Default Sell Qty cell, whose unset default follows the unit.
                if field == "sell_by" or new_unit:
                    safe_id = entity_id.replace(":", "-")
                    try:
                        units_resp2 = await api.get_units(token)
                        _umap2 = {u["name"]: u for u in units_resp2 if u.get("name")}
                        unit_names2 = [u["name"] for u in units_resp2 if u.get("name")]
                    except Exception:
                        _umap2, unit_names2 = {}, []
                    cell_renderers2 = _inventory_cell_renderers(schema, unit_names2, _umap2)
                    flat = _flatten_item_attrs(item)
                    oob_derived = []
                    for derive_field in ("weight", "pieces", "default_sell_qty"):
                        if derive_field not in cell_renderers2:
                            continue
                        rendered = cell_renderers2[derive_field](entity_id, flat)
                        # Ensure the td carries id + hx-swap-oob for OOB targeting.
                        # display_cell already sets id=cell-{safe_id}-{field}; derived Td does not.
                        # Re-create with both attrs as constructor kwargs (underscore→hyphen by FastHTML).
                        children = list(rendered.children) if hasattr(rendered, "children") else []
                        attrs = {k: v for k, v in rendered.attrs.items() if k not in ("id",)}
                        oob_td = Td(*children, id=f"cell-{safe_id}-{derive_field}",
                                    hx_swap_oob="true", **attrs)
                        oob_derived.append(oob_td)
                    if oob_derived:
                        return paired_td, *oob_derived
                return paired_td
        # Price fields: re-render with currency symbol + / sell_unit annotation
        if cell_type == "money":
            sell_by = (item.get("sell_by") or "").strip()
            val = item.get(field, "")
            try:
                company = await api.get_company(token)
                currency = (company.get("currency") or "").strip() or None
            except Exception:
                currency = None
            try:
                formatted = fmt_money(val, currency) if val not in (None, "", "--") else "--"
            except (ValueError, TypeError):
                formatted = "--"
            annotation = Span(f"/ {display_unit(sell_by)}", cls="cell-price-unit") if sell_by else ""
            inner = Span(formatted, cls="cell-money") if formatted != "--" else Span("--")
            safe_id = entity_id.replace(":", "-")
            price_td = Td(
                inner, annotation,
                id=f"cell-{safe_id}-{field}",
                cls="cell cell--money cell--clickable",
                data_col=field,
                hx_get=f"/api/items/{entity_id}/field/{field}/edit",
                hx_target="this", hx_swap="outerHTML", hx_trigger="dblclick",
            )
            # If this price field has a virtual total counterpart, update it OOB by cell id
            virtual_total_field = f"{field}_total"
            vf_def = next((f2 for f2 in schema if f2.get("key") == virtual_total_field and f2.get("virtual")), None)
            if vf_def and not _on_item_page(request):
                total_td = _virtual_total_cell(entity_id, virtual_total_field, item, currency, oob=True)
                return price_td, total_td
            return price_td
        if field == "default_sell_qty":
            return _default_sell_qty_cell(entity_id, item, f_def, await _units_by_name(token))
        from ui.components.table import display_cell
        label_map = _inventory_type_labels() if field == "inventory_type" else None
        if field == "category":
            label_map = await api.get_category_labels(token)
        # Reorder fields: if saved empty, re-show the grey suggestion immediately.
        _placeholder = await _reorder_placeholder(token, entity_id, field, item.get(field))
        return display_cell(entity_id=entity_id, field=field, value=item.get(field, ""),
                            cell_type=cell_type, options=options,
                            editable=f_def.get("editable", True) if f_def else True,
                            label_map=label_map, placeholder=_placeholder, domain="item_status")

    # ── Paired-cell endpoints (quantity+sell_by, weight+weight_unit, purchase_unit+purchase_conversion_factor) ─────────

    @app.get("/api/items/{entity_id}/attributes-section")
    async def item_attributes_section(request: Request, entity_id: str):
        """Return the attributes detail-card for an item. Used by detail page after category change."""
        token = _token(request)
        if not token:
            return Response("", status_code=401)
        try:
            schema, item, cat_schemas, price_lists = await asyncio.gather(
                api.get_item_schema(token),
                api.get_item(token, entity_id),
                api.get_all_category_schemas(token),
                api.get_price_lists(token),
            )
        except APIError as e:
            return api.refusal_response(e)
        # Build category options
        cat_names = sorted(cat_schemas.keys())
        schema = [
            {**f, "type": "select", "options": cat_names} if f.get("key") == "category" else f
            for f in schema
        ]
        # Merge category-specific fields
        item_cat = item.get("category", "")
        schema = item_detail_schema(schema, cat_schemas.get(item_cat) or [], item_cat)
        pricing_keys = _pricing_keys(price_lists)
        detail_fields = [f for f in schema if f.get("key") not in pricing_keys and f.get("key") not in _PAIRED_SECONDARY_KEYS and f.get("key") not in _LIST_ONLY_KEYS and not f.get("virtual")]
        right = [f for f in detail_fields if f.get("key") not in _ITEM_CORE_KEYS]
        currency = None
        try:
            company = await api.get_company(token)
            currency = company.get("currency")
        except Exception:
            pass
        return Div(
            _detail_table(entity_id, item, right, title=t("inventory.attributes"), currency=currency),
            id="item-attributes-section",
        )

    @app.get("/api/items/{entity_id}/advanced-panel")
    async def item_advanced_panel(request: Request, entity_id: str):
        """Return the item header's actions fragment. Used by the item-detail page to
        refresh Split in place after the allow_splitting toggle changes."""
        token = _token(request)
        if not token:
            return Response("", status_code=401)
        try:
            item, company = await asyncio.gather(api.get_item(token, entity_id), api.get_company(token))
        except APIError as e:
            return api.refusal_response(e)
        split_preview = await _item_split_preview(token, entity_id)
        connected = await connected_connector_ids(str(company.get("id") or ""), required_connectors("item_action"))
        return _advanced_panel(entity_id, item, split_preview, role=_get_role(request), settings=company.get("settings") or {},
                               connected_connectors=connected)

    @app.get("/api/items/{entity_id}/row")
    async def item_row(request: Request, entity_id: str):
        """Return the full <tr> for one item, as the list page it sits on draws it (the
        page state comes from the page's URL). Used after category change to reload
        attribute columns."""
        token = _token(request)
        if not token:
            return Response("", status_code=401)
        from urllib.parse import urlsplit
        from starlette.datastructures import QueryParams
        from ui.components.table import data_row, table_columns

        p = _page_state(QueryParams(urlsplit(request.headers.get("hx-current-url", "")).query))
        try:
            (schema, cat_schemas, col_prefs, company, locations, units, cat_labels), item = (
                await asyncio.gather(_load_inventory_view_metadata(token), api.get_item(token, entity_id)))
            # The row as the list endpoint returns it in this page's scope (its holding or
            # sold value included), falling back to the item itself outside any scope.
            scoped = await api.list_items(token, {
                "skus": item.get("sku", ""), "limit": 50,
                **{k: p[k] for k in ("q", "status", "on_memo_to", "consigned_from") if p.get(k)}})
        except APIError as e:
            return api.refusal_response(e)
        row = next((r for r in scoped.get("items", []) if r.get("id") == entity_id), None) \
            or _flatten_item_attrs(item)
        role = _get_role(request)
        _, catalog_channels = await _catalog_channels(company, role)
        _, _, args = _inventory_table(p, [row], schema, cat_schemas, col_prefs, company, locations,
                                      units, category_labels(cat_labels), role=role, catalog_channels=catalog_channels)
        columns = table_columns(args.pop("schema"), args.pop("show_cols"), args.pop("hidden_fields"))
        return data_row(row, columns, **args)

    async def _paired_display(token: str, entity_id: str, field: str, role: str = "owner", settings: dict | None = None):
        """Return a display cell TD for the pair/triple containing `field`."""
        schema, item, cat_schemas, locs = await asyncio.gather(
            api.get_item_schema(token), api.get_item(token, entity_id),
            api.get_all_category_schemas(token), api.get_locations(token),
        )
        schema = _apply_edit_permission(schema, role, settings or {}, is_draft=is_draft(item))
        # Purchase triple: purchase_unit + purchase_conversion_factor + sell_by (read-only)
        if field in ("purchase_unit", "purchase_conversion_factor"):
            from ui.components.table import purchase_display_cell
            return purchase_display_cell(
                entity_id=entity_id,
                pu_val=item.get("purchase_unit", ""),
                cf_val=item.get("purchase_conversion_factor", ""),
                sb_val=item.get("sell_by", ""),
            )
        from ui.components.table import paired_display_cell
        locations = locs.get("items", [])
        primary = _pair_column(field)
        secondary = _PAIRED_FIELDS[primary]
        pri_def, pri_type, pri_opts, _ = _resolve_field_def(primary, schema, cat_schemas, item, locations)
        sec_def, sec_type, sec_opts, _ = _resolve_field_def(secondary, schema, cat_schemas, item, locations)
        # Build unit map for format_qty; secondary is the unit field (sell_by / weight_unit)
        units_resp = await api.get_units(token)
        umap = {u["name"]: u for u in units_resp if u.get("name")}
        unit_name = item.get(secondary, "")
        fmt_fn = (lambda v, _u=unit_name, _m=umap: format_qty(v, _u, _m)) if pri_type == "number" else None
        return paired_display_cell(
            entity_id=entity_id,
            primary_field=primary, primary_value=item.get(primary, ""),
            secondary_field=secondary, secondary_value=item.get(secondary, ""),
            primary_type=pri_type, secondary_type=sec_type,
            primary_options=pri_opts, secondary_options=sec_opts,
            format_fn=fmt_fn,
            primary_editable=(pri_def or {}).get("editable", True),
            secondary_editable=(sec_def or {}).get("editable", True),
        )

    @app.get("/api/items/{entity_id}/field/{field}/paired-edit")
    async def field_paired_edit_cell(request: Request, entity_id: str, field: str):
        return await _paired_edit_cell(request, entity_id, field)

    async def _paired_edit_cell(request: Request, entity_id: str, field: str, typed: str | None = None):
        """Return editable_cell for `field` with restore_url → paired-display, holding the
        stored value or, after a refusal, what was typed."""
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        if field not in _PAIRED_FIELDS:
            return P(t("inventory.not_paired_field"), cls="cell-error")
        try:
            schema, item, cat_schemas, locs = await asyncio.gather(
                api.get_item_schema(token), api.get_item(token, entity_id),
                api.get_all_category_schemas(token), api.get_locations(token),
            )
        except APIError as e:
            return P(e.detail, cls="cell-error")
        locations = locs.get("items", [])
        if field in AMOUNT_EDIT_GATED_KEYS and str(item.get("status") or "").lower() != "draft":
            # The paired cell is a second inline-edit entry point for amount fields
            # (quantity/weight/gross_weight) and the sell unit; gate it exactly like
            # field_edit_cell so nothing gated can be hand-set without
            # edit_inventory_amounts (draft items exempt, same as field_edit_cell).
            # Restore the read-only paired cell rather than an editable input.
            try:
                _pe_company = await api.get_company(token)
            except Exception:
                _pe_company = {}
            _pe_settings = _pe_company.get("settings") or {}
            if not role_has_permission(_pe_settings, _get_role(request), "edit_inventory_amounts"):
                return await _paired_display(token, entity_id, field, _get_role(request), _pe_settings)
        f_def, cell_type, options, allow_custom = _resolve_field_def(field, schema, cat_schemas, item, locations)
        # Field-specific overrides
        if field in _UNIT_FIELDS:
            try:
                units_resp = await api.get_units(token)
                unit_names = [u["name"] for u in units_resp if u.get("name")]
                weight_unit_names = [u["name"] for u in units_resp if u.get("unit_type") == "weight"]
            except Exception:
                unit_names = []
                weight_unit_names = []
            cell_type, options, allow_custom = _apply_unit_field_override(field, cell_type, options, allow_custom, unit_names, weight_unit_names)
        elif field == "purchase_conversion_factor":
            # Plain number input
            cell_type = "number"
        elif field in ("weight", "pieces"):
            # Derived fields: block editing when sell_by qualifies
            try:
                units_resp = await api.get_units(token)
                _umap = {u["name"]: u for u in units_resp if u.get("name")}
            except Exception:
                _umap = {}
            sell_by = item.get("sell_by") or ""
            derived = (field == "weight" and is_weight_unit(sell_by, _umap)) or \
                      (field == "pieces" and is_pieces_unit(sell_by, _umap))
            if derived:
                return Td(
                    Span(t("inventory.derived_from_qty"), cls="cell-derived"),
                    cls="cell",
                    data_col=field,
                )
        from ui.components.table import editable_cell
        restore_url = f"/api/items/{entity_id}/field/{field}/paired-display"
        cell = editable_cell(entity_id=entity_id, field=field,
                             value=item.get(field, "") if typed is None else typed,
                             cell_type=cell_type, options=options, allow_custom=allow_custom,
                             label_map=_unit_labels(field, options), restore_url=restore_url,
                             custom_hint=_unit_field_hint(field))
        # The editor stays in its column, so column show/hide and order still find it.
        cell.attrs["data-col"] = _pair_column(field)
        return cell

    @app.get("/api/items/{entity_id}/field/{field}/paired-display")
    async def field_paired_display_cell(request: Request, entity_id: str, field: str):
        """Restore paired cell to display state (ESC or after save)."""
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        if field not in _PAIRED_FIELDS:
            return P(t("inventory.not_paired_field"), cls="cell-error")
        try:
            _pd_company = await api.get_company(token)
        except Exception:
            _pd_company = {}
        try:
            return await _paired_display(token, entity_id, field, _get_role(request), _pd_company.get("settings") or {})
        except APIError as e:
            return P(e.detail, cls="cell-error")

    # ── Bulk actions (list-level) ─────────────────────────────────────────────

    def _current_list_query(request: Request) -> dict:
        """The list the owner is on (search, tab, filters), from the page htmx names."""
        return _page_state(QueryParams(urlsplit(request.headers.get("hx-current-url", "")).query))

    def _bulk_destructive_success(request: Request, message: str, redirect_qs: str = "",
                                  kind: str = "success", notice: str = "") -> Response:
        """Answer a bulk action that worked (merge, delete, archive, expire, duplicate, ...).

        The outcome is a toast: the response also fires celerpSelectionClear, which resets
        CelerpSelection and hides the toolbar, and the table reloads a second later, so the
        toast is the one place that is still on screen afterwards. A partial outcome
        (``kind`` "warning": some rows kept or failed) and a ``notice`` the user must read
        (what a merge did to the books) stay until dismissed.
        """
        # Without a result filter of its own the table reloads the list the owner is on
        # (search, tab, filters), never the unfiltered default.
        state = _base_state(_current_list_query(request))
        content_qs = redirect_qs or (f"?{urlencode(state)}" if state else "")
        content = Div(
            id="bulk-action-result",
            hx_trigger="load delay:1s",
            hx_get=f"/inventory/content{content_qs}",
            hx_target="#inventory-content",
            hx_swap="outerHTML",
            **({"hx_push_url": f"/inventory{redirect_qs}"} if redirect_qs else {}),
        )
        headers = toast_header(f"{message} {notice}".strip(), kind, persist=bool(notice) or kind == "warning",
                               celerpSelectionClear=True)
        return html_response(content, headers=headers)

    def _bulk_toast_error(msg: str) -> Response:
        """Surface a bulk-action error as the standard lower-right toast (no inline swap), so
        validation failures like a weight-unit mismatch read as a clear popup."""
        return html_response((), status_code=200, headers={"HX-Reswap": "none", **toast_header(str(msg), "error")})

    @app.post("/api/items/bulk/status")
    async def bulk_item_status(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        form = await request.form()
        entity_ids = [v.strip() for v in form.getlist("selected") if v.strip()]
        status = str(form.get("bulk_status", "")).strip()
        if not entity_ids:
            return Div(P(t("flash.no_items_selected"), cls="flash flash--warning"), id="bulk-action-result")
        if not status:
            return Div(P(t("flash.no_status_selected"), cls="flash flash--warning"), id="bulk-action-result")
        try:
            result = await api.bulk_set_status(token, entity_ids, status)
        except APIError as e:
            return Div(P(str(e.detail), cls="flash flash--error"), id="bulk-action-result")
        updated = result.get("updated", len(entity_ids))
        return _bulk_destructive_success(request, t("inventory.bulk_status_updated", n=updated, status=display_enum(status, domain="item_status")))

    @app.post("/api/items/bulk/make-available")
    async def bulk_item_make_available(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        form = await request.form()
        entity_ids = [v.strip() for v in form.getlist("selected") if v.strip()]
        if not entity_ids:
            return Div(P(t("flash.no_items_selected"), cls="flash flash--warning"), id="bulk-action-result")
        try:
            result = await api.make_items_available(token, entity_ids)
        except APIError as e:
            return Div(P(str(e.detail), cls="flash flash--error"), id="bulk-action-result")
        updated = result.get("updated", len(entity_ids))
        return _bulk_destructive_success(request, t("inventory.bulk_made_available", n=updated))

    @app.post("/api/items/bulk/revert-to-draft")
    async def bulk_item_revert_to_draft(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        form = await request.form()
        entity_ids = [v.strip() for v in form.getlist("selected") if v.strip()]
        if not entity_ids:
            return Div(P(t("flash.no_items_selected"), cls="flash flash--warning"), id="bulk-action-result")
        try:
            result = await api.revert_items_to_draft(token, entity_ids)
        except APIError as e:
            return Div(P(str(e.detail), cls="flash flash--error"), id="bulk-action-result")
        updated = result.get("updated", len(entity_ids))
        return _bulk_destructive_success(request, t("inventory.bulk_reverted_draft", n=updated))

    @app.post("/api/items/bulk/transfer")
    async def bulk_item_transfer(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        form = await request.form()
        entity_ids = [v.strip() for v in form.getlist("selected") if v.strip()]
        location_id = str(form.get("bulk_location_id", "")).strip()
        if not entity_ids:
            return Div(P(t("flash.no_items_selected"), cls="flash flash--warning"), id="bulk-action-result")
        if not location_id:
            return Div(P(t("flash.no_location_selected"), cls="flash flash--warning"), id="bulk-action-result")
        try:
            result = await api.bulk_transfer(token, entity_ids, location_id)
        except APIError as e:
            return Div(P(str(e.detail), cls="flash flash--error"), id="bulk-action-result")
        updated = result.get("updated", len(entity_ids))
        refused = [row["detail"] for row in result.get("refused") or []]
        return _bulk_destructive_success(request, t("inventory.bulk_transferred", n=updated),
                                         kind="warning" if refused else "success",
                                         notice=refusal_text(refused))

    @app.post("/api/items/bulk/delete")
    async def bulk_item_delete(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        form = await request.form()
        entity_ids = [v.strip() for v in form.getlist("selected") if v.strip()]
        if not entity_ids:
            return Div(P(t("flash.no_items_selected"), cls="flash flash--warning"), id="bulk-action-result")
        # The demo list deletes only what is still an untouched sample at delete time;
        # a sample edited or used since the list was shown is kept and reported.
        on_demo_list = _current_list_query(request).get("filter") == DEMO_ITEMS_FILTER
        try:
            result = await api.bulk_delete(token, entity_ids, untouched_samples_only=on_demo_list)
        except APIError as e:
            return Div(P(str(e.detail), cls="flash flash--error"), id="bulk-action-result")
        message = t("inventory.bulk_deleted", n=result["deleted"])
        if on_demo_list:
            if result["kept"]:
                message += " " + t("settings.business_type_changes.demo_kept", count=result["kept"])
            return _bulk_destructive_success(request, message, kind="warning" if result["kept"] else "success")
        # Each item kept as Deleted is named with the reason, so nothing moves silently.
        moved = [_moved_to_deleted_line(i) for i in result["items"] if i["outcome"] == "moved_to_deleted"]
        if moved:
            message = f'{message} {t("inventory.bulk_moved_to_deleted", n=len(moved))}'
        return _bulk_destructive_success(request, message, kind="warning" if moved else "success",
                                         notice=" ".join(moved))

    def _moved_to_deleted_line(item: dict) -> str:
        """One item Delete moved to Deleted, with what still names it or the files it holds."""
        sku = item["sku"] or item["entity_id"]
        if item["referenced_by"]:
            return t("inventory.moved_to_deleted_referenced", sku=sku, refs=", ".join(item["referenced_by"]))
        return t("inventory.moved_to_deleted_files", sku=sku)

    @app.post("/api/items/bulk/restore-deleted")
    async def bulk_item_restore_deleted(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        form = await request.form()
        entity_ids = [v.strip() for v in form.getlist("selected") if v.strip()]
        if not entity_ids:
            return Div(P(t("flash.no_items_selected"), cls="flash flash--warning"), id="bulk-action-result")
        try:
            result = await api.bulk_restore_deleted(token, entity_ids)
        except APIError as e:
            return Div(P(str(e.detail), cls="flash flash--error"), id="bulk-action-result")
        return _bulk_destructive_success(request, t("inventory.bulk_restored_deleted", n=result["restored"]))

    # ── Bulk expire ──────────────────────────────────────────────────────

    @app.post("/api/items/bulk/expire")
    async def bulk_item_expire(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        form = await request.form()
        entity_ids = [v.strip() for v in form.getlist("selected") if v.strip()]
        if not entity_ids:
            return Div(P(t("flash.no_items_selected"), cls="flash flash--warning"), id="bulk-action-result")
        try:
            result = await api.bulk_expire(token, entity_ids)
        except APIError as e:
            return Div(P(str(e.detail), cls="flash flash--error"), id="bulk-action-result")
        expired = result.get("expired", len(entity_ids))
        return _bulk_destructive_success(request, t("inventory.bulk_expired", n=expired))

    # ── Bulk write-off (seed a write-off list from the selection, then open it) ──
    @app.post("/api/items/bulk/write-off")
    async def bulk_item_write_off(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        form = await request.form()
        entity_ids = [v.strip() for v in form.getlist("selected") if v.strip()]
        if not entity_ids:
            return Div(P(t("flash.no_items_selected"), cls="flash flash--warning"), id="bulk-action-result")
        try:
            new = await api.create_writeoff(token, entity_ids)
        except APIError as e:
            api.raise_if_signed_out(e)
            return Div(P(error_message(e), cls="flash flash--error"), id="bulk-action-result")
        return Response("", status_code=204, headers={"HX-Redirect": f"/lists/{new['id']}"})

    # ── Bulk duplicate (create a copy of each selected item) ─────────────

    @app.post("/api/items/bulk/duplicate")
    async def bulk_item_duplicate(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        form = await request.form()
        # Dedupe as well as filter: each id creates a new persistent entity, so a
        # repeated id in a crafted POST must not multiply copies of one item.
        entity_ids = list(dict.fromkeys(v.strip() for v in form.getlist("selected") if v.strip()))
        if not entity_ids:
            return Div(P(t("flash.no_items_selected"), cls="flash flash--warning"), id="bulk-action-result")
        try:
            settings = (await api.get_company(token)).get("settings") or {}
        except APIError as e:
            api.raise_if_signed_out(e)
            return Div(P(error_message(e), cls="flash flash--error"), id="bulk-action-result")
        if not role_has_permission(settings, _get_role(request), "edit_inventory"):
            return Div(P(missing_permission_text("edit_inventory"), cls="flash flash--error"), id="bulk-action-result")
        reserved: set[str] = set()
        ok = 0
        refusals: list[str] = []
        for eid in entity_ids:
            label = eid
            try:
                source = await api.get_item(token, eid)
                label = source.get("sku") or source.get("name") or eid
                new_sku = await _gen_copy_sku(token, str(source.get("sku", "") or ""), reserved=reserved)
                await api.create_item(token, _duplicate_payload(
                    source, new_sku,
                    can_set_prices=role_has_permission(settings, _get_role(request), "set_inventory_prices"),
                ))
                ok += 1
            except APIError as e:
                api.raise_if_signed_out(e)
                refusals.append(f"{label}: {error_message(e)}")
        failed = len(refusals)
        refused = t("inventory.bulk_duplicate_refusals", items="; ".join(refusals)) if refusals else ""
        if ok == 0:
            return Div(P(f'{t("inventory.bulk_duplicate_failed", n=failed)} {refused}', cls="flash flash--error"),
                       id="bulk-action-result")
        if failed:
            return _bulk_destructive_success(request, t("inventory.bulk_duplicated_partial", ok=ok, failed=failed),
                                             kind="warning", notice=refused)
        return _bulk_destructive_success(request, t("inventory.bulk_duplicated", n=ok))

    # ── Bulk merge (direct — no preview modal) ───────────────────────────

    @app.post("/api/items/bulk/merge")
    async def bulk_item_merge(request: Request):
        token = _token(request)
        if not token:
            return Response("", status_code=401, headers={"HX-Redirect": "/login"})
        form = await request.form()
        entity_ids = [v.strip() for v in form.getlist("selected") if v.strip()]
        target_sku_from = str(form.get("target_sku_from", "")).strip()
        resulting_sku = str(form.get("resulting_sku", "")).strip() or None
        idempotency_key = str(form.get("idempotency_key", "")).strip() or None
        plan_fingerprint = str(form.get("plan_fingerprint", "")).strip() or None
        if len(entity_ids) < 2:
            return Div(P(t("inv.select_at_least_2_items_to_merge"), cls="flash flash--warning"), id="bulk-action-result")
        if not target_sku_from:
            return Div(P(t("inv.target_item_selection_is_required"), cls="flash flash--warning"), id="bulk-action-result")
        # Fetch items to name the merged SKU in the post-merge filter.
        try:
            items = await api.get_items(token, entity_ids)
        except APIError as e:
            return Div(P(str(e.detail), cls="flash flash--error"), id="bulk-action-result")
        # Attribute conflict resolution lives entirely in the merge endpoint (schema-aware: dropdowns
        # and custom attributes collapse to the "Mixed" system value, numeric fields drop). The UI
        # must not duplicate that logic.
        try:
            result = await api.merge_items(
                token,
                source_entity_ids=entity_ids,
                target_sku_from=target_sku_from,
                resulting_sku=resulting_sku,
                idempotency_key=idempotency_key,
                plan_fingerprint=plan_fingerprint,
            )
        except APIError as e:
            # Surface merge failures (e.g. a weight-unit mismatch) as the standard lower-right toast.
            return _bulk_toast_error(e.detail)
        # Post-merge filter: the merged item's actual SKU - the custom one when
        # typed, else the target item's.
        target_item = next((it for it in items if it.get("entity_id") == target_sku_from or it.get("id") == target_sku_from), None)
        target_sku = resulting_sku or (target_item.get("sku", "") if target_item else "")
        redirect_qs = f"?q={target_sku}" if target_sku else ""
        moved = _merge_reclass_sentence(result.get("inventory_reclassification"), done=True)
        return _bulk_destructive_success(request, t("inv.items_merged_successfully"), redirect_qs, notice=moved)

    @app.post("/api/items/merge/preview")
    async def item_merge_preview(request: Request):
        """The inventory accounts the pending merge moves value between, as one sentence
        for the merge confirmation (empty when the items share an account), and the
        fingerprint the confirmation sends back so a changed item or request stops the merge."""
        token = _token(request)
        if not token:
            return Response("", status_code=401, headers={"HX-Redirect": "/login"})
        form = await request.form()
        entity_ids = [v.strip() for v in form.getlist("selected") if v.strip()]
        target_sku_from = str(form.get("target_sku_from", "")).strip()
        resulting_sku = str(form.get("resulting_sku", "")).strip() or None
        try:
            preview = await api.preview_merge(token, entity_ids, target_sku_from, resulting_sku)
        except APIError as e:
            return JSONResponse({"error": str(e.detail)}, status_code=e.status)
        try:
            labels = {price_key(pl["name"]): price_list_label(pl["name"]) for pl in await api.get_price_lists(token)
                      if pl.get("name")}
            currency = (await api.get_company(token)).get("currency") or "USD"
        except APIError as e:
            return JSONResponse({"error": str(e.detail)}, status_code=e.status)
        message = " ".join(part for part in (
            _merge_reclass_sentence(preview.get("inventory_reclassification")),
            _merge_result_sentence(preview.get("result") or {}, labels, currency)) if part)
        return JSONResponse({"message": message, "plan_fingerprint": preview.get("plan_fingerprint")})

    @app.post("/api/items/{entity_id}/undo-merge")
    async def item_undo_merge(request: Request, entity_id: str):
        token = _token(request)
        if not token:
            return Response("", status_code=401, headers={"HX-Redirect": "/login"})
        try:
            await api.undo_merge(token, entity_id)
        except APIError as e:
            return _bulk_toast_error(e.detail)
        return Div(P(t("inv.merge_undone"), cls="flash flash--success"), id="merge-undo")

    async def _next_transform_sku(token: str, parent_sku: str) -> str:
        """Suggest a fresh child SKU for a TRANSFORM (a new, distinct product derived from
        the parent) as the next available ``{parent_sku}.N``. User-editable in the form.

        DEMO-RGH-001 -> DEMO-RGH-001.1, DEMO-RGH-001.2, ...
        DEMO-RGH-001.1 -> DEMO-RGH-001.1.1, DEMO-RGH-001.1.2, ...

        (Splitting does NOT use this — a split child keeps the parent SKU; see split_item.)
        """
        prefix = f"{parent_sku}."
        resp = await api.list_items(token, {"q": parent_sku, "limit": 200, "status": "all"})
        items = resp.get("items", []) if isinstance(resp, dict) else resp
        taken: set[int] = set()
        for it in items:
            sku = str(it.get("sku", ""))
            if sku.startswith(prefix):
                suffix_part = sku[len(prefix):]
                if "." not in suffix_part:
                    try:
                        taken.add(int(suffix_part))
                    except ValueError:
                        pass
        n = 1
        while n in taken:
            n += 1
        return f"{prefix}{n}"

    @app.get("/api/items/bulk/split-preview")
    async def bulk_split_preview(request: Request):
        """HTMX fragment: preview for bulk split (inline in toolbar, no modal)."""
        token = _token(request)
        if not token:
            return Response("", status_code=401)
        entity_id = request.query_params.get("entity_id", "").strip()
        child_sku_param = request.query_params.get("child_sku", "").strip() or None
        if not entity_id:
            return Div()
        try:
            preview = await api.split_preview(token, entity_id, child_sku_param)
        except APIError as e:
            return Div(P(str(e.detail), cls="flash flash--warning"))

        if preview.get("cannot_split"):
            return Div(P(t("inventory.cannot_split_one_piece"), cls="flash flash--warning"))

        return _split_table_form(
            preview,
            action="/api/items/bulk/split",
            target="#bulk-action-result",
            form_id="bulk-split-preview-form",
            allow_add_child=False,
            child_sku_editable=True,
            entity_id=entity_id,
        )

    @app.post("/api/items/bulk/split")
    async def bulk_item_split(request: Request):
        token = _token(request)
        if not token:
            return Response("", status_code=401, headers={"HX-Redirect": "/login"})
        form = await request.form()

        # Accept entity_id from form (preview form path) or from selected checkboxes
        eid = str(form.get("entity_id", "")).strip()
        if not eid:
            entity_ids = [v.strip() for v in form.getlist("selected") if v.strip()]
            if len(entity_ids) != 1:
                return Div(P(t("inv.select_exactly_1_item_to_split"), cls="flash flash--warning"), id="bulk-action-result")
            eid = entity_ids[0]

        child_qty_raw = str(form.get("child_qty", "")).strip()
        try:
            child_qty = api.typed_amount(child_qty_raw)
        except (ValueError, TypeError) as refused:
            return Div(P(api.typed_refusal(refused, t("inv.invalid_split_quantity")), cls="flash flash--warning"), id="bulk-action-result")
        if child_qty <= 0:
            return Div(P(t("inv.split_quantity_must_be_greater_than_0"), cls="flash flash--warning"), id="bulk-action-result")

        try:
            item = await api.get_item(token, eid)
        except APIError as e:
            return Div(P(str(e.detail), cls="flash flash--error"), id="bulk-action-result")

        current_qty = float(item.get("quantity", 0) or 0)
        if child_qty >= current_qty:
            return Div(P(t("inventory.split_qty_too_high", qty=current_qty), cls="flash flash--warning"), id="bulk-action-result")

        orig_sku = str(item.get("sku", "") or "")

        # Child SKU: honour an explicit override from the preview form; otherwise omit it
        # so split_item keeps the parent SKU (a split child is the same product).
        child_sku_input = str(form.get("child_sku", "")).strip()
        child_sku = child_sku_input or orig_sku   # display value for the message / filter below

        # Optional weight/pieces overrides from preview form
        # mother_qty/mother_weight: present when user manually edited the mother parcel in the preview.
        # Pass through to API so the server uses the user's value directly rather than computing
        # parent_qty - child_qty (which would ignore the user's explicit override).
        try:
            child_weight = _opt_float_field(form, "child_weight")
            child_pieces = _opt_float_field(form, "child_pieces")
            mother_qty_override = _opt_float_field(form, "mother_qty")
            mother_weight_override = _opt_float_field(form, "mother_weight")
        except ValueError as refused:
            return Div(P(api.typed_refusal(refused, t("inventory.invalid_numeric_input")), cls="flash flash--warning"), id="bulk-action-result")

        if child_pieces is not None:
            parent_pieces_raw = item.get("pieces") or (item.get("attributes") or {}).get("pieces")
            parent_pieces_val = float(parent_pieces_raw) if parent_pieces_raw is not None else None
            if parent_pieces_val is not None and child_pieces >= parent_pieces_val:
                return Div(P(t("inventory.child_pieces_too_high", child=int(child_pieces), parent=int(parent_pieces_val)), cls="flash flash--warning"), id="bulk-action-result")

        child: dict = {"quantity": child_qty}
        if child_sku_input:
            child["sku"] = child_sku_input
        if child_weight is not None:
            child["weight"] = child_weight
        if child_pieces is not None:
            child["attributes"] = {"pieces": child_pieces}

        split_payload: dict = {"children": [child]}
        if mother_qty_override is not None:
            split_payload["mother_qty"] = mother_qty_override
        if mother_weight_override is not None:
            split_payload["mother_weight"] = mother_weight_override

        try:
            await api.split_item(token, eid, split_payload)
        except APIError as e:
            return Div(P(str(e.detail), cls="flash flash--error"), id="bulk-action-result")

        remaining_qty = mother_qty_override if mother_qty_override is not None else (current_qty - child_qty)
        exact_skus = f"{quote(orig_sku)},{quote(child_sku)}"
        return _bulk_destructive_success(
            request,
            t("inventory.split_success", orig=orig_sku, remaining=remaining_qty, child=child_sku, child_qty=child_qty),
            f"?skus={exact_skus}&status=all",
        )

    @app.get("/api/items/bulk/transform-preview")
    async def bulk_transform_preview(request: Request):
        token = _token(request)
        if not token:
            return Response("", status_code=401)
        entity_id = request.query_params.get("entity_id", "").strip()
        if not entity_id:
            return Div()
        try:
            item = await api.get_item(token, entity_id)
        except APIError as e:
            return Div(P(str(e.detail), cls="flash flash--warning"))
        try:
            company = await api.get_company(token)
        except APIError as e:
            return Div(P(str(e.detail), cls="flash flash--warning"))
        # The endpoint is the trust boundary; the cost override is only offered to a role
        # that may both see cost and set prices. On any settings error the guard above fails closed.
        _tf_settings = company.get("settings") or {}
        can_see_cost = all(role_has_permission(_tf_settings, _get_role(request), p) for p in ("view_inventory_costs", "set_inventory_prices"))

        parent_qty = float(item.get("quantity") or 0)
        parent_sell_by = item.get("sell_by") or "piece"
        parent_category = item.get("category") or ""
        parent_weight_unit = item.get("weight_unit") or parent_sell_by
        parent_pieces = item.get("pieces") or (item.get("attributes") or {}).get("pieces")
        # The box opens on the parent's whole value as the door shows it; a parent whose goods
        # cost is not known offers no number to restate the product at: left blank, the
        # product keeps the parent's cost as it is, unknown included.
        parent_cost_text = _cost_door_text(item, company.get("currency"), per_unit=False)

        try:
            units = await api.get_units(token)
        except APIError as e:
            return Div(P(str(e.detail), cls="flash flash--warning"))
        unit_map = {u["name"]: u for u in units}
        unit_names = [u["name"] for u in units]
        weight_unit_names = [u["name"] for u in units if u.get("unit_type") == "weight"]

        # For weight-sold items, quantity IS the weight; no separate weight field
        sell_by_is_weight = is_weight_unit(parent_sell_by, unit_map)
        if sell_by_is_weight:
            parent_weight = parent_qty
            parent_weight_unit = parent_sell_by
        else:
            parent_weight = item.get("weight")

        try:
            categories = await api.list_item_categories(token)
        except APIError as e:
            return Div(P(str(e.detail), cls="flash flash--warning"))
        category_names = await api.get_category_labels(token)

        child_sku = await _next_transform_sku(token, item.get("sku", ""))

        fmt = lambda qty, d=2: f"{to_float(qty):.{d}f}" if qty is not None else ""

        unit_select = Select(
            *[Option(display_unit(u), value=u, selected=(u == parent_sell_by)) for u in unit_names],
            name="child_sell_by",
            cls="form-input form-input--xs",
            onchange="transformUnitChanged(this)",
        )
        cat_select = Select(
            *[Option(category_label(c, category_names.get(c)), value=c, selected=(c == parent_category))
              for c in categories],
            name="child_category",
            cls="form-input form-input--sm split-child-category",
        )

        # Weight and pieces columns always shown (may be empty if item has no value)
        parent_name = item.get("name") or ""
        mother_cells = [
            Td(t("inventory.mother"), cls="sp-row-label"),
            _sp_static_td(item.get("sku", "")),
            _sp_static_td(parent_name),
            _sp_static_td(parent_category),
            _sp_static_td(f"{fmt(parent_qty)} {display_unit(parent_sell_by)}", num=True),
            _sp_static_td(f"{fmt(parent_weight)} {display_unit(parent_weight_unit)}" if parent_weight is not None else "--", num=True),
            _sp_static_td(str(int(parent_pieces)) if parent_pieces is not None else "--", num=True),
        ]
        if can_see_cost:
            mother_cells.append(Td(*_cost_total_view(item, company.get("currency")), cls="sp-td sp-td--num"))

        child_qty_input = Td(
            Input(type="number", name="child_qty", value=fmt(parent_qty), step="any", min="0",
                  cls="form-input form-input--xs sp-input",
                  onchange="transformQtyChanged(this)"),
            unit_select,
            cls="sp-td sp-td--num",
        )
        # child_weight IS the outgoing weight for the transform yield delta (marker).
        child_weight_td = Td(
            Input(type="number", name="child_weight",
                  value=fmt(parent_weight) if parent_weight is not None else "",
                  step="any", cls="form-input form-input--xs sp-input",
                  data_delta_weight="1",
                  oninput="_updateSplitDelta(this.form)"),
            cls="sp-td sp-td--num tr-weight-td",
        )
        child_pieces_td = Td(
            Input(type="number", name="child_pieces",
                  value=str(int(parent_pieces)) if parent_pieces is not None else "",
                  step="1", cls="form-input form-input--xs sp-input"),
            cls="sp-td sp-td--num tr-pieces-td",
        )

        child_cells = [
            Td(t("inventory.child"), cls="sp-row-label"),
            Td(Input(type="text", name="child_sku", value=child_sku, cls="form-input sp-sku-input"), cls="sp-td"),
            Td(Input(type="text", name="child_name", value=parent_name, cls="form-input sp-sku-input"), cls="sp-td"),
            Td(cat_select, cls="sp-td"),
            child_qty_input,
            child_weight_td,
            child_pieces_td,
        ]
        if can_see_cost:
            child_cells.append(
                Td(
                    Input(type="number", name="child_cost_total", step="any", value=parent_cost_text,
                          cls="form-input form-input--xs sp-input",
                          oninput="transformCostManualEdit(this)"),
                    Input(type="hidden", name="child_cost_total_opened", value=parent_cost_text),
                    Input(type="hidden", name="child_cost_total_opened_version", value=str(item.get("_version", ""))),
                    cls="sp-td sp-td--num",
                )
            )

        # Numeric/currency headers right-align over their figures (HTML/CSS rule 4a); text stays left.
        headers = [
            Th(""), Th(t("th.sku"), cls="sp-th"), Th(t("th.name"), cls="sp-th"), Th(t("th.category"), cls="sp-th"),
            Th(t("inventory.th_qty_unit"), cls="sp-th sp-th--num"), Th(t("th.weight"), cls="sp-th sp-th--num"),
            Th(t("inventory.th_pieces"), cls="sp-th sp-th--num"),
        ]
        if can_see_cost:
            headers.append(Th(t("inventory.th_cost_total"), cls="sp-th sp-th--num"))

        # Live delta badge next to Confirm: processing yield = mother weight - child weight.
        # A pieces-sold parent with no weight carries no reconciliation and shows no badge.
        _tr_delta = parent_weight is not None
        _tr_delta_unit = f" {parent_weight_unit}" if parent_weight_unit else ""

        form_attrs = {
            "data-weight-units": ",".join(weight_unit_names),
            "data-parent-qty": str(parent_qty),
        }
        if _tr_delta:
            # parent_weight is always numeric when the badge shows, so the delta reads it
            # straight from data-parent-weight (no data-sell-by-weight fallback needed here).
            form_attrs["data-parent-weight"] = str(parent_weight)
            form_attrs["data-weight-decimals"] = "2"

        return Form(
            Input(type="hidden", name="entity_id", value=entity_id),
            Table(
                Thead(Tr(*headers)),
                Tbody(Tr(*mother_cells), Tr(*child_cells)),
                cls="split-preview-table",
            ),
            Div(
                Button(t("btn.confirm"), type="submit", cls="btn btn--primary btn--sm sp-confirm-btn"),
                *(
                    [Span(
                        Span("Δ ", cls="sp-delta-label"),
                        Span("", cls="sp-delta-val"),
                        Span(_tr_delta_unit, cls="sp-delta-unit"),
                        cls="sp-delta sp-delta-badge",
                        data_tip=t("inv.split_delta_tooltip"),
                    )]
                    if _tr_delta else []
                ),
                cls="sp-confirm-row",
            ),
            *(
                [Script("_updateSplitDelta(document.getElementById('bulk-transform-preview-form'));")]
                if _tr_delta else []
            ),
            hx_post="/api/items/bulk/transform",
            hx_target="#bulk-action-result",
            hx_swap="outerHTML",
            id="bulk-transform-preview-form",
            **form_attrs,
        )

    @app.post("/api/items/bulk/transform")
    async def bulk_item_transform(request: Request):
        token = _token(request)
        if not token:
            return Response("", status_code=401)
        form = await request.form()
        entity_id = str(form.get("entity_id", "")).strip()
        if not entity_id:
            return Div(P(t("inventory.no_item_selected"), cls="flash flash--warning"), id="bulk-action-result")

        cost_raw = str(form.get("child_cost_total") or "")
        try:
            child_qty = api.typed_amount(str(form.get("child_qty", "0")).strip())
            child_weight = _opt_float_field(form, "child_weight")
            child_pieces = _opt_float_field(form, "child_pieces")
        except ValueError as refused:
            return Div(P(api.typed_refusal(refused, t("inventory.invalid_numeric_input")), cls="flash flash--warning"), id="bulk-action-result")
        if child_pieces is not None and not child_pieces.is_integer():
            return Div(P(t("inventory.invalid_numeric_input"), cls="flash flash--warning"), id="bulk-action-result")
        child_cost_total = None  # left blank or sent back as it opened: the parent's cost and freight carry
        if cost_raw.strip():
            # Read like every other cost door, against the text the box opened with.
            try:
                try:
                    written = _cost_written_back(await api.get_item(token, entity_id), cost_raw,
                                                 form.get("child_cost_total_opened"),
                                                 await _company_currency(token), per_unit=False) is not None
                except CostTotalBelowLanded:
                    written = True  # below the parent's freight: the child's goods cost entire
                if written:  # the figure as typed (api.typed_amount), refused naming it when no float keeps it
                    child_cost_total = api.typed_amount(parse_cost(cost_raw))
            except CostRefused as exc:
                return Div(P(refusal_text(exc.detail), cls="flash flash--warning"), id="bulk-action-result")
            except APIError as e:
                return Div(P(error_message(e), cls="flash flash--warning"), id="bulk-action-result")
            except ValueError:  # a cost typed as text that is no number
                return Div(P(t("inventory.invalid_numeric_input"), cls="flash flash--warning"), id="bulk-action-result")


        payload = {
            "child_sku": str(form.get("child_sku", "")).strip(),
            "child_name": str(form.get("child_name", "")).strip() or None,
            "child_category": str(form.get("child_category", "")).strip(),
            "child_sell_by": str(form.get("child_sell_by", "")).strip(),
            "child_quantity": child_qty,
            "child_weight": child_weight,
            "child_pieces": None if child_pieces is None else int(child_pieces),
            "child_cost_total": child_cost_total,
            # A typed cost is refused once the parent has moved since the page opened.
            "expected_version": (None if child_cost_total is None
                                 else _opened_version(form, "child_cost_total_opened_version")),
        }

        try:
            result = await api.transform_item(token, entity_id, payload)
        except APIError as e:
            return Div(P(str(e.detail), cls="flash flash--warning"), id="bulk-action-result")

        child_sku = result.get("child_sku", "")
        parent_sku = result.get("parent_sku", "")
        exact_skus = f"{quote(parent_sku)},{quote(child_sku)}"
        notice = refusal_text(result.get("notices") or [])
        return _bulk_destructive_success(
            request,
            t("inventory.transformed", parent=parent_sku, child=child_sku),
            f"?skus={exact_skus}&status=all",
            kind="warning" if notice else "success",
            notice=notice,
        )

    # ── Send-to search (HTMX dropdown) ───────────────────────────────────

    @app.get("/api/items/send-to/search")
    async def send_to_search(request: Request):
        from starlette.responses import JSONResponse
        token = _token(request)
        if not token:
            return JSONResponse([], status_code=401)
        doc_type = request.query_params.get("doc_type", "").strip()
        q = request.query_params.get("q", "").strip()
        try:
            if doc_type == "invoice":
                params: dict = {"doc_type": "invoice", "limit": 20}
                if q:
                    params["q"] = q
                else:
                    params["status"] = "draft"
                resp = await api.list_docs(token, params)
                items = resp.get("items", [])
                # filter by draft/awaiting_payment
                items = [d for d in items if d.get("status") in ("draft", "awaiting_payment")]
                return JSONResponse([
                    {"id": d.get("id") or d.get("entity_id", ""),
                     "label": d.get("ref_id") or d.get("doc_number") or d.get("id", ""),
                     "status": d.get("status", "")}
                    for d in items
                ])
            elif doc_type in ("list", "shipping_doc"):
                params = {"limit": 20}
                # The Delivery Note target only offers shipping-doc drafts; the Quotation
                # (list) target keeps offering every list type.
                if doc_type == "shipping_doc":
                    params["list_type"] = "shipping_doc"
                if q:
                    params["q"] = q
                else:
                    params["status"] = "draft"
                resp = await api.list_lists(token, params)
                items = resp.get("items", [])
                items = [d for d in items if d.get("status") in ("draft", "sent")]
                return JSONResponse([
                    {"id": d.get("id") or d.get("entity_id", ""),
                     "label": d.get("ref_id") or d.get("id", ""),
                     "status": d.get("status", "")}
                    for d in items
                ])
            elif doc_type == "memo":
                params = {"doc_type": "memo", "limit": 20}
                if q:
                    params["q"] = q
                else:
                    params["status"] = "draft"
                resp = await api.list_docs(token, params)
                items = resp.get("items", [])
                items = [d for d in items if d.get("status") in ("draft",)]
                return JSONResponse([
                    {"id": d.get("id") or d.get("entity_id", ""),
                     "label": d.get("ref_id") or d.get("doc_number") or d.get("id", ""),
                     "status": d.get("status", "")}
                    for d in items
                ])
            elif doc_type == "purchase_order":
                params = {"doc_type": "purchase_order", "limit": 20}
                if q:
                    params["q"] = q
                else:
                    params["status"] = "draft"
                resp = await api.list_docs(token, params)
                items = resp.get("items", [])
                items = [d for d in items if d.get("status") in ("draft",)]
                return JSONResponse([
                    {"id": d.get("id") or d.get("entity_id", ""),
                     "label": d.get("ref_id") or d.get("doc_number") or d.get("id", ""),
                     "status": d.get("status", "")}
                    for d in items
                ])
        except APIError:
            pass
        return JSONResponse([])

    # ── Send-to action ────────────────────────────────────────────────────

    @app.post("/api/items/send-to")
    async def send_to_action(request: Request):
        from ui.routes.documents import _line_items_from_inventory, _reorder_lines_from_inventory
        token = _token(request)
        if not token:
            return Response("", status_code=401, headers={"HX-Redirect": "/login"})
        form = await request.form()
        entity_ids = [v.strip() for v in form.getlist("selected") if v.strip()]
        doc_type = str(form.get("send_to_doc_type", "")).strip()
        target_id = str(form.get("send_to_target", "")).strip()
        if not entity_ids:
            return Div(P(t("flash.no_items_selected"), cls="flash flash--warning"), id="bulk-action-result")
        if not doc_type:
            return Div(P(t("inv.no_document_type_selected"), cls="flash flash--warning"), id="bulk-action-result")
        try:
            if target_id and not target_id.startswith("__new__"):
                # Add to existing document
                if doc_type == "invoice":
                    doc = await api.get_doc(token, target_id)
                    new_lines = await _line_items_from_inventory(token, entity_ids, doc_type="invoice", doc=doc)
                    await api.patch_doc(token, target_id, {"line_items": (doc.get("line_items") or []) + new_lines},
                                        expected_version=doc.get("version"))
                    return Response("", status_code=204, headers={"HX-Redirect": f"/docs/{target_id}"})
                elif doc_type in ("list", "shipping_doc"):
                    new_lines = await _line_items_from_inventory(token, entity_ids)
                    lst = await api.get_list(token, target_id)
                    combined = (lst.get("line_items") or []) + new_lines
                    subtotal = sum(l.get("quantity", 0) * l.get("unit_price", 0) for l in combined)
                    # Version-guarded line replacement: pass the version we just read so a concurrent
                    # edit between this GET and the save is rejected, never silently overwritten.
                    await api.patch_list(token, target_id, {"line_items": combined, "subtotal": subtotal, "total": subtotal}, expected_version=lst.get("version"))
                    return Response("", status_code=204, headers={"HX-Redirect": f"/lists/{target_id}"})
                elif doc_type == "memo":
                    doc = await api.get_doc(token, target_id)
                    new_lines = await _line_items_from_inventory(token, entity_ids, doc_type="memo", doc=doc)
                    await api.patch_doc(token, target_id, {"line_items": (doc.get("line_items") or []) + new_lines},
                                        expected_version=doc.get("version"))
                    return Response("", status_code=204, headers={"HX-Redirect": f"/docs/{target_id}"})
                elif doc_type == "purchase_order":
                    doc = await api.get_doc(token, target_id)
                    new_lines = await _reorder_lines_from_inventory(token, entity_ids, doc_type="purchase_order", doc=doc)
                    await api.patch_doc(token, target_id, {"line_items": (doc.get("line_items") or []) + new_lines},
                                        expected_version=doc.get("version"))
                    return Response("", status_code=204, headers={"HX-Redirect": f"/docs/{target_id}"})
            else:
                # Create new document
                if doc_type == "invoice":
                    line_items = await _line_items_from_inventory(token, entity_ids, doc_type="invoice")
                    result = await api.create_doc(token, {"doc_type": "invoice", "status": "draft", "line_items": line_items})
                    doc_id = result.get("entity_id") or result.get("id", "")
                    return Response("", status_code=204, headers={"HX-Redirect": f"/docs/{doc_id}"})
                elif doc_type in ("list", "shipping_doc"):
                    line_items = await _line_items_from_inventory(token, entity_ids)
                    _lt = "shipping_doc" if doc_type == "shipping_doc" else "quotation"
                    result = await api.create_list(token, {"list_type": _lt, "status": "draft", "line_items": line_items})
                    list_id = result.get("entity_id") or result.get("id", "")
                    return Response("", status_code=204, headers={"HX-Redirect": f"/lists/{list_id}"})
                elif doc_type == "memo":
                    line_items = await _line_items_from_inventory(token, entity_ids, doc_type="memo")
                    result = await api.create_doc(token, {"doc_type": "memo", "status": "draft", "line_items": line_items})
                    doc_id = result.get("entity_id") or result.get("id", "")
                    return Response("", status_code=204, headers={"HX-Redirect": f"/docs/{doc_id}"})
                elif doc_type == "purchase_order":
                    # Purchase-side: qty = reorder_qty in purchase units (an unset one is refused by name),
                    # cost price, purchase unit, the purchase-side default tax. Group the selection by each
                    # item's preferred supplier so a multi-supplier reorder becomes one draft
                    # PO per supplier (plus one for items with no supplier set).
                    from celerp.services.reorder import group_by_supplier
                    # A failed read reaches the outer handler before anything is created, never
                    # an item silently left out of every supplier group.
                    items = [{"entity_id": eid, "preferred_supplier": it.get("preferred_supplier")}
                             for eid, it in zip(entity_ids, await api.get_items(token, entity_ids))]
                    groups = group_by_supplier(items)
                    created: list[tuple[str, str, str]] = []
                    failed: list[str] = []
                    for sup, ids in groups.items():
                        label = sup or t("inv.no_supplier")
                        try:
                            line_items = await _reorder_lines_from_inventory(token, ids, doc_type="purchase_order")
                            payload = {"doc_type": "purchase_order", "status": "draft",
                                       "purchase_kind": "inventory", "line_items": line_items}
                            # preferred_supplier is a free-text name, so record it as the
                            # draft's contact name (shown on the PO); it is not a contact
                            # reference, so contact_id is left for the user to link.
                            if sup:
                                payload["contact_name"] = sup
                            result = await api.create_doc(token, payload)
                        except APIError as e:
                            api.raise_if_signed_out(e)
                            # One supplier group failed. Record it and keep going so the
                            # drafts already created are never discarded: the user is shown
                            # exactly which POs exist and which supplier to retry, rather than
                            # a bare error that invites re-sending the whole selection and
                            # duplicating the drafts that did succeed.
                            failed.append(f"{label}: {error_message(e)}")
                            continue
                        # create_doc returns id="doc:<ref_id>"; the part after the
                        # prefix is the human-readable document number (e.g. PO-2608-0003).
                        did = result.get("id", "")
                        ref = did.split(":", 1)[-1]
                        created.append((sup, did, ref))
                    if not created:
                        # Every group failed: surface the errors, nothing was created.
                        return Div(
                            P(t("inv.pos_none_created"), cls="flash flash--error"),
                            *[P(m) for m in failed],
                            id="bulk-action-result",
                        )
                    if not failed and len(created) == 1:
                        return Response("", status_code=204, headers={"HX-Redirect": f"/docs/{created[0][1]}"})
                    # One or more drafts created; list each by supplier and draft reference
                    # (no silent multi-create). Any group that failed is listed too, so a
                    # partially successful send never hides the drafts it already created.
                    children = [P(A(f"{sup or t('inv.no_supplier')}: {ref}",
                                    href=f"/docs/{did}", cls="link")) for sup, did, ref in created]
                    if failed:
                        children.append(P(t("inv.pos_some_failed"), cls="flash flash--error"))
                        children.extend(P(m) for m in failed)
                    return Div(
                        P(t("inv.pos_created", n=len(created)),
                          cls="flash flash--warning" if failed else "flash flash--success"),
                        *children,
                        id="bulk-action-result",
                    )
        except APIError as e:
            api.raise_if_signed_out(e)
            return Div(P(error_message(e), cls="flash flash--error"), id="bulk-action-result")
        return Div(P(t("inv.unknown_document_type"), cls="flash flash--warning"), id="bulk-action-result")

    # ── T3: Item action routes ───────────────────────────────────────────

    @app.post("/api/items/{entity_id}/adjust")
    async def item_adjust(request: Request, entity_id: str):
        token = _token(request)
        if not token:
            return Response("", status_code=401, headers={"HX-Redirect": "/login"})
        form = await request.form()
        try:
            await api.adjust_item(token, entity_id, api.typed_amount(str(form.get("new_qty") or "")))
        except APIError as e:
            return Div(Span(str(e.detail), cls="flash flash--error"), id="item-action-error")
        except ValueError:
            return Div(Span(t("inventory.invalid_numeric_input"), cls="flash flash--error"), id="item-action-error")
        return Response("", status_code=204, headers={"HX-Redirect": f"/inventory/{entity_id}"})

    @app.post("/api/items/{entity_id}/transfer")
    async def item_transfer(request: Request, entity_id: str):
        token = _token(request)
        if not token:
            return Response("", status_code=401, headers={"HX-Redirect": "/login"})
        form = await request.form()
        location_id = str(form.get("location_id", "")).strip()
        try:
            await api.transfer_item(token, entity_id, location_id)
        except APIError as e:
            return Div(Span(str(e.detail), cls="flash flash--error"), id="item-action-error")
        return Response("", status_code=204, headers={"HX-Redirect": f"/inventory/{entity_id}"})

    @app.post("/api/items/{entity_id}/reserve")
    async def item_reserve(request: Request, entity_id: str):
        token = _token(request)
        if not token:
            return Response("", status_code=401, headers={"HX-Redirect": "/login"})
        form = await request.form()
        try:
            qty = api.typed_amount(str(form.get("quantity", "0")))
        except ValueError as refused:
            return Div(Span(api.typed_refusal(refused, t("inventory.invalid_numeric_input")), cls="flash flash--error"), id="item-action-error")
        reference = str(form.get("reference", "")).strip() or None
        try:
            await api.reserve_item(token, entity_id, qty, reference)
        except APIError as e:
            return Div(Span(str(e.detail), cls="flash flash--error"), id="item-action-error")
        return Response("", status_code=204, headers={"HX-Redirect": f"/inventory/{entity_id}"})

    @app.post("/api/items/{entity_id}/unreserve")
    async def item_unreserve(request: Request, entity_id: str):
        token = _token(request)
        if not token:
            return Response("", status_code=401, headers={"HX-Redirect": "/login"})
        form = await request.form()
        try:
            qty = api.typed_amount(str(form.get("quantity", "0")))
        except ValueError as refused:
            return Div(Span(api.typed_refusal(refused, t("inventory.invalid_numeric_input")), cls="flash flash--error"), id="item-action-error")
        try:
            await api.unreserve_item(token, entity_id, qty)
        except APIError as e:
            return Div(Span(str(e.detail), cls="flash flash--error"), id="item-action-error")
        return Response("", status_code=204, headers={"HX-Redirect": f"/inventory/{entity_id}"})

    @app.post("/api/items/{entity_id}/price")
    async def item_price(request: Request, entity_id: str):
        token = _token(request)
        if not token:
            return Response("", status_code=401, headers={"HX-Redirect": "/login"})
        form = await request.form()
        # Read all price list names dynamically from company settings
        try:
            price_lists = await api.get_price_lists(token)
        except Exception:
            price_lists = PRICE_LISTS_FALLBACK
        try:
            item_for_price = await api.get_item(token, entity_id)
            # Same re-injection as the Cost card and its input: without it, a draft's cost
            # field is never recognized below and a submitted cost is silently dropped.
            try:
                company_for_price = await api.get_company(token)
            except APIError:
                company_for_price = {}
            price_lists = _with_draft_cost_list(price_lists, item_for_price, company_for_price.get("settings") or {}, _get_role(request))
            cur = (company_for_price.get("currency") or "").strip() or "USD"
            cost_changed = False
            corrections: list[dict] = []
            for pl in price_lists:
                pl_name = pl.get("name", "")
                conventional_key = price_key(pl_name)
                per_unit = conventional_key in form
                if conventional_key == "cost_price" and not per_unit and "cost_price_total" in form:
                    submitted = "cost_price_total"  # the Cost total, typed as a total
                elif per_unit:
                    submitted = conventional_key
                else:
                    continue  # field not submitted — leave it untouched
                val = str(form.get(submitted, ""))
                if conventional_key == "cost_price":
                    # The cost as its input opened (_cost_door_text), read like every other cost
                    # door; an emptied input clears it.
                    try:
                        change = _cost_written_back(item_for_price, val, form.get("opened"), cur, per_unit)
                        if change:
                            corrections.append(await _patch_cost(token, entity_id, item_for_price, change,
                                                                 _opened_version(form)))
                            cost_changed = True
                    except CostRefused as exc:
                        return Div(t("inventory.not_saved_detail", detail=refusal_text(exc.detail)), id="pricing-save-status",
                                   cls="recipe-save-status hint error", hx_swap_oob="true")
                    except APIError as e:
                        if not _is_version_stale(e):
                            raise
                        return _stale(_pricing_cost_stale(await api.get_item(token, entity_id), cur, error_message(e)))
                    continue
                val = val.strip()
                if val == "":
                    # Cleared price → unset it (issue #202). Use patch_item with new=None so the
                    # field is removed, not stored as "" / 0.
                    await api.patch_item(token, entity_id, {conventional_key: {"old": item_for_price.get(conventional_key), "new": None}})
                    continue
                try:
                    price = api.typed_amount(val)
                except APIError:
                    raise  # a figure the books cannot keep: refused below naming it
                except ValueError:
                    return Div(t("inventory.not_saved_detail", detail=t("migration.err_export_number", where=pl_name, value=val)),
                               id="pricing-save-status", cls="recipe-save-status hint error", hx_swap_oob="true")
                await api.set_item_price(token, entity_id, pl_name, price)
            # A cost change ripples into every recipe that uses this item — recost them now so
            # the Manufacturing tab and margins stay current without any manual step.
            if cost_changed:
                try:
                    await api.recost_dependents(token, entity_id)
                except APIError:
                    pass  # best-effort propagation; the cost itself is already saved
        except APIError as e:
            # OOB so the message lands in the save-status (inputs use hx_swap="none").
            return Div(t("inventory.not_saved_detail", detail=e.detail), id="pricing-save-status",
                       cls="recipe-save-status hint error", hx_swap_oob="true")
        # Derived lists recompute from the base at read time; push their fresh values into
        # the open pricing form as out-of-band swaps (inputs save with hx_swap="none", so
        # the user's focus never moves and no reload is needed).
        oob_cells: list = []
        if any(price_key(pl.get("name", "")) == "cost_price" for pl in price_lists):
            try:
                # The cost inputs' opening texts and item version move with every save here: a
                # price saved on this tab must not leave the cost reading as changed by someone else.
                oob_cells.extend(_pricing_cost_opened(await api.get_item(token, entity_id), cur, oob=True))
            except APIError:
                pass  # a stale opening only asks the user to look again
        derived_lists = [pl for pl in price_lists if is_derived(pl)]
        if derived_lists:
            try:
                item_after = await api.get_item(token, entity_id)
                company_after = await api.get_company(token)
                qty_after = float(item_after.get("quantity") or 0)
                for pl in derived_lists:
                    name = pl.get("name", "")
                    unit, total = _readonly_price_cells(
                        price_key(name), resolve_price(item_after, name),
                        qty_after, qty_after > 0, oob=True, currency=company_after.get("currency"),
                    )
                    oob_cells.extend([unit, total])
            except APIError:
                pass  # refresh is cosmetic; the save itself already succeeded
        # Autosave: a transient saved indicator, no page reload (consistent with the rest of the UI).
        return (Div(t("inventory.saved_check"), " ", icon("check"), id="pricing-save-status", cls="recipe-save-status hint saved", hx_swap_oob="true"),
                *oob_cells, *(HttpHeader(k, v) for k, v in (await _cost_correction_toast(token, corrections)).items()))

    @app.post("/api/items/{entity_id}/status")
    async def item_status(request: Request, entity_id: str):
        token = _token(request)
        if not token:
            return Response("", status_code=401, headers={"HX-Redirect": "/login"})
        form = await request.form()
        status = str(form.get("status", "")).strip()
        try:
            await api.set_item_status(token, entity_id, status)
        except APIError as e:
            return Div(Span(str(e.detail), cls="flash flash--error"), id="item-action-error")
        return Response("", status_code=204, headers={"HX-Redirect": f"/inventory/{entity_id}"})

    @app.post("/api/items/{entity_id}/expire")
    async def item_expire(request: Request, entity_id: str):
        token = _token(request)
        if not token:
            return Response("", status_code=401, headers={"HX-Redirect": "/login"})
        form = await request.form()
        reason = str(form.get("reason", "")).strip() or None
        try:
            await api.expire_item(token, entity_id, reason)
        except APIError as e:
            return Div(Span(str(e.detail), cls="flash flash--error"), id="item-action-error")
        return Response("", status_code=204, headers={"HX-Redirect": f"/inventory/{entity_id}"})

    @app.post("/api/items/{entity_id}/archive")
    async def item_archive(request: Request, entity_id: str):
        token = _token(request)
        if not token:
            return Response("", status_code=401, headers={"HX-Redirect": "/login"})
        form = await request.form()
        reason = str(form.get("reason", "")).strip() or None
        try:
            await api.set_item_status(token, entity_id, "archived", reason=reason)
        except APIError as e:
            return Div(Span(str(e.detail), cls="flash flash--error"), id="item-action-error")
        return Response("", status_code=204, headers={"HX-Redirect": f"/inventory/{entity_id}"})

    @app.post("/api/items/{entity_id}/restore")
    async def item_restore(request: Request, entity_id: str):
        token = _token(request)
        if not token:
            return Response("", status_code=401, headers={"HX-Redirect": "/login"})
        form = await request.form()
        reason = str(form.get("reason", "")).strip() or None
        try:
            await api.set_item_status(token, entity_id, "available", reason=reason)
        except APIError as e:
            return Div(Span(str(e.detail), cls="flash flash--error"), id="item-action-error")
        return Response("", status_code=204, headers={"HX-Redirect": f"/inventory/{entity_id}"})

    @app.post("/api/items/{entity_id}/restore-deleted")
    async def item_restore_deleted(request: Request, entity_id: str):
        token = _token(request)
        if not token:
            return Response("", status_code=401, headers={"HX-Redirect": "/login"})
        try:
            await api.bulk_restore_deleted(token, [entity_id])
        except APIError as e:
            return Div(Span(str(e.detail), cls="flash flash--error"), id="item-action-error")
        return Response("", status_code=204, headers={"HX-Redirect": f"/inventory/{entity_id}"})

    @app.post("/api/items/{entity_id}/make-available")
    async def item_make_available(request: Request, entity_id: str):
        token = _token(request)
        if not token:
            return Response("", status_code=401, headers={"HX-Redirect": "/login"})
        try:
            await api.make_items_available(token, [entity_id])
        except APIError as e:
            return Div(Span(str(e.detail), cls="flash flash--error"), id="item-action-error")
        return Response("", status_code=204, headers={"HX-Redirect": f"/inventory/{entity_id}"})

    @app.post("/api/items/{entity_id}/revert-to-draft")
    async def item_revert_to_draft(request: Request, entity_id: str):
        token = _token(request)
        if not token:
            return Response("", status_code=401, headers={"HX-Redirect": "/login"})
        form = await request.form()
        reason = str(form.get("reason", "")).strip() or None
        try:
            await api.revert_items_to_draft(token, [entity_id], reason)
        except APIError as e:
            return Div(Span(str(e.detail), cls="flash flash--error"), id="item-action-error")
        return Response("", status_code=204, headers={"HX-Redirect": f"/inventory/{entity_id}"})

    @app.post("/api/items/{entity_id}/return-to-vendor")
    async def item_return_to_vendor(request: Request, entity_id: str):
        """Return an item received from a bill/PO back to the vendor."""
        token = _token(request)
        if not token:
            return Response("", status_code=401, headers={"HX-Redirect": "/login"})
        form = await request.form()
        try:
            qty = api.typed_amount(str(form.get("quantity", "0")))
        except ValueError as refused:
            return Div(Span(api.typed_refusal(refused, t("inventory.invalid_numeric_input")), cls="flash flash--error"), id="item-action-error")
        reason = str(form.get("reason", "")).strip() or None
        if qty <= 0:
            return Div(Span(t("inv.quantity_must_be_greater_than_0"), cls="flash flash--error"), id="item-action-error")
        try:
            # Reduce item quantity
            item = await api.get_item(token, entity_id)
            current_qty = float(item.get("quantity", 0) or 0)
            new_qty = max(0.0, current_qty - qty)
            await api.adjust_item(token, entity_id, new_qty)
            # Log the return event on the item
            # Note: the source doc tracking for returns will be enhanced in future
        except APIError as e:
            return Div(Span(str(e.detail), cls="flash flash--error"), id="item-action-error")
        return Response("", status_code=204, headers={"HX-Redirect": f"/inventory/{entity_id}"})

    @app.post("/api/items/{entity_id}/bring-back-in")
    async def item_bring_back_in(request: Request, entity_id: str):
        """Return a consigned-out item back into inventory."""
        token = _token(request)
        if not token:
            return Response("", status_code=401, headers={"HX-Redirect": "/login"})
        form = await request.form()
        try:
            qty = api.typed_amount(str(form.get("quantity", "0")))
        except ValueError as refused:
            return Div(Span(api.typed_refusal(refused, t("inventory.invalid_numeric_input")), cls="flash flash--error"), id="item-action-error")
        if qty <= 0:
            return Div(Span(t("inv.quantity_must_be_greater_than_0"), cls="flash flash--error"), id="item-action-error")
        try:
            item = await api.get_item(token, entity_id)
            current_qty = float(item.get("quantity", 0) or 0)
            new_qty = current_qty + qty
            await api.adjust_item(token, entity_id, new_qty)
            # Update item status back to available
            await api.set_item_status(token, entity_id, "available")
        except APIError as e:
            return Div(Span(str(e.detail), cls="flash flash--error"), id="item-action-error")
        return Response("", status_code=204, headers={"HX-Redirect": f"/inventory/{entity_id}"})

    @app.post("/api/items/{entity_id}/split")
    async def item_split(request: Request, entity_id: str):
        import json as _json
        token = _token(request)
        if not token:
            return Response("", status_code=401, headers={"HX-Redirect": "/login"})

        # Get parent item for SKU
        try:
            item = await api.get_item(token, entity_id)
        except APIError as e:
            return Div(Span(str(e.detail), cls="flash flash--error"), id="item-action-error")
        orig_sku = str(item.get("sku", "") or "")

        content_type = request.headers.get("content-type", "")
        if "application/json" in content_type:
            try:
                body = await request.json()
                children = body.get("children", [])
            except Exception:
                return Div(Span(t("inv.invalid_json_body"), cls="flash flash--error"), id="item-action-error")
        else:
            form = await request.form()
            # Simple format: comma-separated quantities (children keep the parent SKU)
            parts_raw = str(form.get("parts", "")).strip()
            if parts_raw:
                try:
                    quantities = [api.typed_amount(p) for p in parts_raw.split(",") if p.strip()]
                except ValueError as refused:
                    return Div(Span(api.typed_refusal(refused, t("inv.invalid_quantities_use_commaseparated_numbers")), cls="flash flash--error"), id="item-action-error")
                if len(quantities) < 1:
                    return Div(Span(t("inv.enter_at_least_one_split_quantity"), cls="flash flash--error"), id="item-action-error")
                # All quantities become new child items; the parent's quantity is reduced by
                # the total. Split children keep the parent SKU (same product), so send only
                # the qty and let split_item default the SKU.
                children = [{"quantity": qty} for qty in quantities]
            else:
                return Div(Span(t("inv.enter_commaseparated_quantities_eg_321"), cls="flash flash--error"), id="item-action-error")
        if len(children) < 1:
            return Div(Span(t("inv.enter_at_least_one_split_quantity"), cls="flash flash--error"), id="item-action-error")
        try:
            await api.split_item(token, entity_id, {"children": children})
        except APIError as e:
            return Div(Span(str(e.detail), cls="flash flash--error"), id="item-action-error")
        redirect = f"/inventory?q={quote(orig_sku)}" if orig_sku else f"/inventory/{entity_id}"
        return Response("", status_code=204, headers={"HX-Redirect": redirect})

    @app.post("/api/items/{entity_id}/split-inline")
    async def item_split_inline(request: Request, entity_id: str):
        """Detail page split: one or more children (each keeps the parent SKU), redirect to exact filtered inventory."""
        token = _token(request)
        if not token:
            return Response("", status_code=401, headers={"HX-Redirect": "/login"})
        form = await request.form()
        qty_raws = [v.strip() for v in form.getlist("child_qty") if v.strip()]
        if not qty_raws:
            return Span(t("inv.invalid_split_quantity"), cls="flash flash--error", id="item-action-error")
        children_qtys: list[float] = []
        for raw in qty_raws:
            try:
                q = api.typed_amount(raw)
            except (ValueError, TypeError) as refused:
                return Span(api.typed_refusal(refused, t("inv.invalid_split_quantity")), cls="flash flash--error", id="item-action-error")
            if q <= 0:
                return Span(t("inv.split_quantity_must_be_greater_than_0"), cls="flash flash--error", id="item-action-error")
            children_qtys.append(q)
        try:
            item = await api.get_item(token, entity_id)
        except APIError as e:
            return Span(str(e.detail), cls="flash flash--error", id="item-action-error")
        orig_sku = str(item.get("sku", "") or "")
        sell_by = str(item.get("sell_by") or "piece")
        from celerp.services.units import DEFAULT_UNITS
        _default_umap = {u["name"]: u for u in DEFAULT_UNITS}
        # Optional complement fields (one value per row; may be empty)
        comp_weights  = form.getlist("child_weight")
        comp_pieces_l = form.getlist("child_pieces")
        # Split children keep the parent SKU (same product; a distinct lot by barcode /
        # entity_id) — omit the SKU and let split_item resolve it to the parent's.
        children: list[dict] = []
        for idx, qty in enumerate(children_qtys):
            child: dict = {"quantity": qty}
            # Attach complement if provided for this row
            if is_pieces_unit(sell_by, _default_umap) and idx < len(comp_weights):
                raw_w = (comp_weights[idx] or "").strip()
                if raw_w:
                    try:
                        _apply_complement(child, sell_by, api.typed_amount(raw_w), _default_umap)
                    except ValueError as refused:
                        return Span(api.typed_refusal(refused, t("inventory.invalid_numeric_input")), cls="flash flash--error", id="item-action-error")
            elif is_weight_unit(sell_by, _default_umap) and idx < len(comp_pieces_l):
                raw_p = (comp_pieces_l[idx] or "").strip()
                if raw_p:
                    try:
                        _apply_complement(child, sell_by, api.typed_amount(raw_p), _default_umap)
                    except ValueError as refused:
                        return Span(api.typed_refusal(refused, t("inventory.invalid_numeric_input")), cls="flash flash--error", id="item-action-error")
            children.append(child)
        # mother_qty/mother_weight: present when the user edited the mother parcel directly.
        # Forward so the server uses the explicit value rather than deriving parent - children.
        split_payload: dict = {"children": children}
        try:
            mother_qty_override = _opt_float_field(form, "mother_qty")
            mother_weight_override = _opt_float_field(form, "mother_weight")
        except ValueError as refused:
            return Span(api.typed_refusal(refused, t("inventory.invalid_numeric_input")), cls="flash flash--error", id="item-action-error")
        if mother_qty_override is not None:
            split_payload["mother_qty"] = mother_qty_override
        if mother_weight_override is not None:
            split_payload["mother_weight"] = mother_weight_override
        try:
            await api.split_item(token, entity_id, split_payload)
        except APIError as e:
            return Span(str(e.detail), cls="flash flash--error", id="item-action-error")
        return _split_redirect(orig_sku, [])   # children share the parent SKU

    def _split_redirect(orig_sku: str, child_skus: list[str]) -> Response:
        """Build the HX-Redirect response after a successful split."""
        from urllib.parse import quote as _quote
        skus_param = ",".join(_quote(s) for s in [orig_sku] + child_skus)
        redirect = f"/inventory?skus={skus_param}&status=all" if orig_sku else "/inventory"
        return Response("", status_code=204, headers={"HX-Redirect": redirect})

    def _apply_complement(child: dict, sell_by: str, complement: float, unit_map: dict) -> None:
        """Attach the complement field to a split child dict based on the item's sell_by unit.

        weight-unit items carry pieces as the complement, sent as typed in the child's attributes
        as the bulk split sends them, so the server's one pieces reader refuses a count that is
        not whole; piece-unit items carry weight. Mutates child in place.
        """
        if is_weight_unit(sell_by, unit_map):
            child["attributes"] = {"pieces": complement}
        elif is_pieces_unit(sell_by, unit_map):
            child["weight"] = complement

    @app.post("/api/items/{entity_id}/batch-split")
    async def item_batch_split(request: Request, entity_id: str):
        """Batch split: N identical children of the same qty (each keeps the parent SKU), redirect to filtered inventory."""
        token = _token(request)
        if not token:
            return Response("", status_code=401, headers={"HX-Redirect": "/login"})
        form = await request.form()
        raw_qty   = str(form.get("batch_qty",   "")).strip()
        raw_count = str(form.get("batch_count", "")).strip()
        try:
            batch_qty = api.typed_amount(raw_qty)
        except (ValueError, TypeError) as refused:
            return Span(api.typed_refusal(refused, t("inv.invalid_split_quantity")), cls="flash flash--error", id="item-action-error")
        if not raw_count.isdigit():
            return Span(t("inventory.count_whole_number"), cls="flash flash--error", id="item-action-error")
        batch_count = int(raw_count)
        if batch_qty <= 0:
            return Span(t("inv.split_quantity_must_be_greater_than_0"), cls="flash flash--error", id="item-action-error")
        if batch_count < 2:
            return Span(t("inventory.count_min_two"), cls="flash flash--error", id="item-action-error")
        try:
            item = await api.get_item(token, entity_id)
        except APIError as e:
            return Span(str(e.detail), cls="flash flash--error", id="item-action-error")
        available = float(item.get("quantity") or 0)
        if batch_qty * batch_count > available:
            return Span(
                t("inventory.total_exceeds_available", total=batch_qty * batch_count, available=available),
                cls="flash flash--error", id="item-action-error",
            )
        orig_sku = str(item.get("sku", "") or "")
        # Optional complement field (weight when sell_by is pieces, pieces when sell_by is weight)
        raw_comp = str(form.get("batch_complement", "")).strip()
        complement: float | None = None
        if raw_comp:
            try:
                complement = api.typed_amount(raw_comp)
            except ValueError as refused:
                return Span(api.typed_refusal(refused, t("inventory.invalid_numeric_input")), cls="flash flash--error", id="item-action-error")
        children: list[dict] = []
        sell_by = item.get("sell_by") or "piece"
        from celerp.services.units import DEFAULT_UNITS
        _default_umap = {u["name"]: u for u in DEFAULT_UNITS}
        for _ in range(batch_count):
            child: dict = {"quantity": batch_qty}   # keeps the parent SKU (split_item default)
            if complement is not None:
                _apply_complement(child, sell_by, complement, _default_umap)
            children.append(child)
        try:
            await api.split_item(token, entity_id, {"children": children})
        except APIError as e:
            return Span(str(e.detail), cls="flash flash--error", id="item-action-error")
        return _split_redirect(orig_sku, [])   # children share the parent SKU

    @app.post("/api/items/{entity_id}/duplicate")
    async def item_duplicate(request: Request, entity_id: str):
        token = _token(request)
        if not token:
            return Response("", status_code=401, headers={"HX-Redirect": "/login"})
        form = await request.form()
        new_sku = str(form.get("new_sku", "")).strip()
        try:
            source = await api.get_item(token, entity_id)
        except APIError as e:
            return Div(Span(str(e.detail), cls="flash flash--error"), id="item-action-error")
        if not new_sku:
            new_sku = await _gen_copy_sku(token, str(source.get("sku", "") or ""))
        try:
            _dup_settings = (await api.get_company(token)).get("settings") or {}
        except APIError as e:
            return Div(Span(str(e.detail), cls="flash flash--error"), id="item-action-error")
        payload = _duplicate_payload(
            source, new_sku,
            can_set_prices=role_has_permission(_dup_settings, _get_role(request), "set_inventory_prices"),
        )
        try:
            result = await api.create_item(token, payload)
        except APIError as e:
            api.raise_if_signed_out(e)
            return Div(Span(error_message(e), cls="flash flash--error"), id="item-action-error")
        new_id = result.get("id", "")
        return Response("", status_code=204, headers={"HX-Redirect": f"/inventory/{new_id}"})

    # ── Item file routes (unified file system) ───────────────────────────────

    attachment_sender("/items/{entity_id}/files", "edit_inventory")
    @app.post("/items/{entity_id}/files")
    async def item_upload_file(request: Request, entity_id: str):
        token = _token(request)
        if not token:
            return files_session_expired()
        form = await request.form()
        file = form.get("file")
        if file is None:
            return files_error(t("msg.no_file_provided"))
        try:
            await api.upload_item_file(token, entity_id, file)
            item = await api.get_item(token, entity_id)
        except APIError as e:
            return files_error(str(e.detail), e.status)
        return _item_files_section(entity_id, item, show_preview=True)

    @app.post("/items/{entity_id}/files/{file_id}/tag")
    async def item_tag_file(request: Request, entity_id: str, file_id: str):
        token = _token(request)
        if not token:
            return files_session_expired()
        form = await request.form()
        tag = str(form.get("document_tag", ""))
        try:
            await api.tag_item_file(token, entity_id, file_id, tag)
            item = await api.get_item(token, entity_id)
        except APIError as e:
            return files_error(str(e.detail), e.status)
        return _item_files_section(entity_id, item, show_preview=True)

    @app.post("/items/{entity_id}/files/{file_id}/description")
    async def item_describe_file(request: Request, entity_id: str, file_id: str):
        token = _token(request)
        if not token:
            return files_session_expired()
        form = await request.form()
        description = str(form.get("description", ""))
        try:
            await api.describe_item_file(token, entity_id, file_id, description)
            item = await api.get_item(token, entity_id)
        except APIError as e:
            return files_error(str(e.detail), e.status)
        return _item_files_section(entity_id, item, show_preview=True)

    @app.post("/items/{entity_id}/files/{file_id}/hero")
    async def item_set_file_hero(request: Request, entity_id: str, file_id: str):
        token = _token(request)
        if not token:
            return files_session_expired()
        try:
            await api.set_item_file_hero(token, entity_id, file_id)
            item = await api.get_item(token, entity_id)
        except APIError as e:
            return files_error(str(e.detail), e.status)
        return _item_files_section(entity_id, item, show_preview=True)

    @app.delete("/items/{entity_id}/files/{file_id}")
    async def item_delete_file(request: Request, entity_id: str, file_id: str):
        token = _token(request)
        if not token:
            return files_session_expired()
        try:
            await api.delete_item_file(token, entity_id, file_id)
            item = await api.get_item(token, entity_id)
        except APIError as e:
            return files_error(str(e.detail), e.status)
        return _item_files_section(entity_id, item, show_preview=True)

    @app.get("/items/{entity_id}/files/_section")
    async def item_files_section_partial(request: Request, entity_id: str):
        token = _token(request)
        if not token:
            return files_session_expired()
        try:
            item = await api.get_item(token, entity_id)
        except APIError as e:
            return files_error(str(e.detail), e.status)
        qp = request.query_params
        return _item_files_section(
            entity_id, item, show_preview=True,
            tag_filter=qp.get("tag_filter", ""), search=qp.get("search", ""),
            sort_dir=qp.get("sort_dir", "desc"), page=int(qp.get("page") or 1),
            date_from=qp.get("date_from", ""), date_to=qp.get("date_to", ""),
        )

    @app.get("/items/{entity_id}/files/{file_id}/download")
    async def item_download_file(request: Request, entity_id: str, file_id: str):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        try:
            resp = await api.download_item_file(token, entity_id, file_id)
        except APIError as e:
            return api.refusal_response(e)
        content_type = resp.headers.get("content-type", "application/octet-stream")
        from starlette.responses import Response as _R
        return _R(
            content=resp.content,
            media_type=inert_media_type(content_type),
            headers={"Content-Disposition": api.file_disposition(resp, "inline")},
        )

    # ── List thumbnail column: upload into the cell, serve the preview ─────────

    attachment_sender("/api/items/{entity_id}/thumbnail", "edit_inventory")
    @app.post("/api/items/{entity_id}/thumbnail")
    async def item_upload_thumbnail(request: Request, entity_id: str):
        """Drop or pick an image in the list image cell; returns the re-rendered cell."""
        token = _token(request)
        if not token:
            return _thumbnail_cell_error(entity_id, t("error.session_expired"))
        form = await request.form()
        file = form.get("file")
        error = None
        if file is None:
            error = t("msg.no_file_provided")
        else:
            try:
                # A drop into the cell is a request to show this image, so it becomes the
                # preview even when the item already has one.
                await api.upload_item_file(token, entity_id, file, as_hero=True)
            except APIError as e:
                error = str(e.detail)
        try:
            item = await api.get_item(token, entity_id)
            settings = (await api.get_company(token)).get("settings") or {}
        except APIError as e:
            return _thumbnail_cell_error(entity_id, str(e.detail))
        editable = role_has_permission(settings, _get_role(request), "edit_inventory")
        cell = _thumbnail_cell(entity_id, item, editable=editable)
        if error:
            return Td(*cell.children, P(error, cls="cell-error"), **cell.attrs)
        return cell

    @app.get("/items/{entity_id}/files/{file_id}/thumbnail")
    async def item_file_thumbnail(request: Request, entity_id: str, file_id: str):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        try:
            resp = await api.get_item_thumbnail(token, entity_id, file_id)
        except APIError as e:
            return api.refusal_response(e)
        return Response(
            content=resp.content,
            media_type=inert_media_type(resp.headers.get("content-type", "image/jpeg")),
            headers={"Cache-Control": resp.headers.get("cache-control", "private, max-age=86400")},
        )

    @app.delete("/api/items/{entity_id}")
    async def item_delete(request: Request, entity_id: str):
        """Delete a single item from the row-action menu.

        The data_table component renders the row menu with:
            hx_delete="/api/items/{entity_id}"
            hx_target="#row-{safe_id}"
            hx_swap="outerHTML"

        Returning an empty 200 causes htmx to replace the row element with
        nothing, removing it from the DOM immediately without a page reload. A refusal
        leaves the row in place and says why in a toast, and an item moved to Deleted
        rather than erased says so in a toast that stays until dismissed.
        """
        token = _token(request)
        if not token:
            return Response("", status_code=401, headers={"HX-Redirect": "/login"})
        try:
            result = await api.bulk_delete(token, [entity_id])
        except APIError as e:
            return _bulk_toast_error(e.detail)
        moved = [_moved_to_deleted_line(i) for i in result["items"] if i["outcome"] == "moved_to_deleted"]
        return Response("", status_code=200,
                        headers=toast_header(" ".join(moved), "info", persist=True) if moved else None)

    @app.delete("/api/items/{entity_id}/attachments/{att_id}")
    async def item_delete_attachment(request: Request, entity_id: str, att_id: str):
        token = _token(request)
        if not token:
            return Response("", status_code=401)
        try:
            await api.delete_attachment(token, entity_id, att_id)
        except APIError as e:
            logger.warning("API error on delete attachment %s/%s: %s", entity_id, att_id, e.detail)
        return Response("", status_code=204, headers={"HX-Refresh": "true"})


def _slot_label(slot: dict, fallback: str = "") -> str:
    """Display text for a module slot: its translated label_key when present,
    else the raw manifest label, else the fallback. Mirrors the nav-slot
    resolution in ui.components.shell so every slot label routes through t()."""
    key = slot.get("label_key")
    return t(key) if key else slot.get("label", fallback)


def _slot_action_link(action: dict, **values: str) -> FT:
    """A module action's button. Each placeholder value is URL-encoded, so an id or a
    price-list name holding "/", "?", "&" or a space stays one value in the link."""
    href = action.get("href_template", "")
    for name, value in values.items():
        href = href.replace("{" + name + "}", quote(str(value), safe=""))
    return A(_slot_label(action, t("inv.action")), href=safe_url(href), cls="btn btn--secondary btn--sm")


def _bulk_toolbar(locations: list[dict], p: dict | None = None, total_items: int = 0,
                  settings: dict | None = None, role: str = "owner",
                  connected_connectors: set[str] | None = None) -> FT:
    """Sticky toolbar: [N selected] [Clear] [Action ▾] [context-area].

    Single action dropdown drives everything. Context area swaps based on selection.
    """
    from celerp.modules.slots import get as get_slot

    _loc_opt, _loc_js = add_new_option(t("inventory.add_new_location"), "/settings/inventory?tab=locations")
    loc_opts = [Option(loc.get("name", ""), value=loc.get("location_id") or loc.get("id", "")) for loc in locations]

    # Send-to targets from modules (e.g. Invoice, Quotation, Consignment Out)
    _settings = settings or {}
    send_to_targets = [
        tgt for tgt in get_slot("send_to_targets")
        if module_contribution_visible(tgt, _settings, role, connected_connectors)
    ]
    send_to_opts = [
        Option(_slot_label(tgt, tgt.get("doc_type", "")), value=tgt.get("doc_type", ""))
        for tgt in send_to_targets
    ]

    # Module bulk actions - each shows a confirm button in the context area.
    # action_type="navigate" → opens in new tab via native form submit.
    # action_type="htmx" (default) → HTMX POST into #bulk-action-result.
    visible_bulk_actions = [
        action for action in get_slot("bulk_action")
        if module_contribution_visible(action, _settings, role, connected_connectors)
    ]
    module_action_opts = []
    for action in visible_bulk_actions:
        action_id = action["form_action"].replace("/", "_").strip("_")
        module_action_opts.append(
            Option(_slot_label(action, t("inv.action")), value=f"mod:{action_id}")
        )

    # Build the main Action dropdown options
    action_options = [
        Option(t("inv.action"), value="", disabled=True, selected=True),
        Option(t("btn.transfer"), value="transfer"),
        Option(t("inv.split"), value="split"),
        Option(t("inv.transform"), value="transform"),
        Option(t("inv.merge"), value="merge"),
    ]
    if send_to_opts:
        action_options.append(Option(t("inv.send_to"), value="send_to"))
    action_options.extend(module_action_opts)
    action_options.append(Option(t("inv.archive"), value="archive"))
    if role_has_permission(settings or {}, role, "edit_documents"):
        action_options.append(Option(t("inv.writeoff"), value="write_off"))
    action_options.append(Option(t("inv.expire"), value="expire"))
    if role_has_permission(settings or {}, role, "edit_inventory"):
        action_options.append(Option(t("inv.duplicate"), value="duplicate"))
    # Restore only shown when viewing archived/expired items
    active_status = (p or {}).get("status", "")
    if active_status in ("archived", "expired"):
        action_options.append(Option(t("inv.restore"), value="restore"))
    if active_status == "deleted" and role_has_permission(settings or {}, role, "adjust_inventory"):
        action_options.append(Option(t("inv.restore"), value="restore_deleted"))
    # JS shows/hides these three based on the actual checked rows' statuses (updateBulkToolbar).
    # On the demo items list, which the dashboard's "Remove demo items" link opens, Delete
    # removes the untouched samples in any status, so it stays shown there.
    if role_has_permission(settings or {}, role, "adjust_inventory"):
        on_demo_list = (p or {}).get("filter") == DEMO_ITEMS_FILTER
        action_options.append(Option(t("btn.delete"), value="delete", data_samples="1" if on_demo_list else None))
    if role_has_permission(settings or {}, role, "edit_inventory"):
        action_options.append(Option(t("inventory.make_available"), value="make_available"))
    if role_has_permission(settings or {}, role, "revert_items_to_draft"):
        action_options.append(Option(t("doc.revert_to_draft"), value="revert_to_draft"))

    return Div(
        Span(t("doc.0_selected"), id="bulk-count", cls="bulk-count",
             **{"data-zero-label": t("doc.0_selected")}),
        Button(t("btn.clear"), id="bulk-clear-btn", cls="btn btn--ghost btn--sm",
               onclick="CelerpSelection.clear();CelerpSelection.syncCheckboxes();"
                       "var _bc=document.getElementById('bulk-count');_bc.textContent=_bc.getAttribute('data-zero-label');"
                       "document.getElementById('bulk-toolbar').classList.remove('is-active');"
                       "this.style.display='none';"
                       "_resetBulkActions();",
               style="display:none"),
        # Action dropdown
        Select(
            *action_options,
            id="bulk-action-select",
            cls="form-input form-input--sm",
            onchange="bulkActionChanged(this.value)",
        ),
        # Why an action the menu shows is disabled for the selection (INV-031, updateBulkToolbar).
        Span(id="bulk-action-hint", cls="form-hint bulk-action-hint", hidden=True, aria_live="polite"),
        # Context area - swapped by JS based on action selection
        Div(id="bulk-context", cls="bulk-context"),
        Div(id="bulk-action-result"),
        # Hidden templates for context area content
        _bulk_context_templates(loc_opts, _loc_opt, _loc_js, send_to_opts, visible_bulk_actions, p or {}, total_items),
        id="bulk-toolbar",
        cls="bulk-toolbar",
        **{"data-hidden": "true"},
    )


def _bulk_context_templates(
    loc_opts: list,
    loc_new_opt,
    loc_new_js: str,
    send_to_opts: list,
    module_actions: list,
    p: dict | None = None,
    total_items: int = 0,
) -> FT:
    """Hidden <template> elements for each action's context area. JS clones them into #bulk-context."""
    from fasthtml.common import Template

    # Transfer: location dropdown + apply button
    transfer_tpl = Template(
        Form(
            Select(
                Option(t("inv.select_location"), value="", disabled=True, selected=True),
                *loc_opts,
                loc_new_opt,
                name="bulk_location_id", cls="form-input form-input--sm",
                onchange=as_js(loc_new_js),
            ),
            Button(t("btn.apply"), type="submit", cls="btn btn--primary btn--sm"),
            hx_post="/api/items/bulk/transfer",
            hx_target="#bulk-action-result",
            hx_swap="outerHTML",
            onsubmit="submitBulkAction(this)",
            cls="display-contents",
        ),
        id="tpl-transfer",
    )

    # Split: auto-loads preview on action select; child QTY editable in preview table
    split_tpl = Template(
        Div(
            Div(id="bulk-split-preview"),
            id="bulk-split-form",
        ),
        id="tpl-split",
    )

    # Transform: auto-loads preview on action select
    transform_tpl = Template(
        Div(
            Div(id="bulk-transform-preview"),
            id="bulk-transform-form",
        ),
        id="tpl-transform",
    )

    # Merge: the target dropdown lists the selected items plus a final "New SKU"
    # option. Picking an item merges into it (its SKU wins, nothing extra shown);
    # picking "New SKU" reveals [dropdown] -> [enter SKU] on the same line and the
    # merge bases on the first selected item. JS moves the option to the end after
    # populating the item choices.
    merge_tpl = Template(
        Div(
            Div(
                Select(
                    Option(t("inv.select_target_item"), value="", disabled=True, selected=True),
                    Option(t("inv.new_sku"), value="__new__", id="merge-new-sku-opt"),
                    id="merge-target-select",
                    name="target_sku_from", cls="form-input form-input--sm",
                ),
                Span("←" if is_rtl() else "→", id="merge-sku-arrow", style="display:none"),
                Input(
                    type="text", id="merge-resulting-sku", cls="form-input form-input--sm",
                    placeholder=t("inv.enter_sku"), data_tip=t("inv.enter_sku"), style="display:none",
                ),
                style="display:flex;align-items:center;gap:0.5rem",
            ),
            Div(id="merge-confirm", style="display:none"),
            id="merge-context",
        ),
        id="tpl-merge",
    )

    # Send-to: doc type dropdown + searchable doc dropdown + send button
    send_to_tpl = Template(
        Form(
            Select(
                Option(t("inv.document_type"), value="", disabled=True, selected=True),
                *send_to_opts,
                name="send_to_doc_type", cls="form-input form-input--sm",
                onchange="sendToTypeChanged(this.value, this.options[this.selectedIndex].text)",
                id="send-to-type-select",
            ),
            Select(
                Option(t("inv.new"), value="__new__"),
                name="send_to_target", cls="form-input form-input--sm",
                id="send-to-target-select",
            ),
            Button(t("btn.send"), type="submit", cls="btn btn--primary btn--sm"),
            hx_post="/api/items/send-to",
            hx_target="#bulk-action-result",
            hx_swap="outerHTML",
            onsubmit="submitBulkAction(this)",
            cls="display-contents",
        ),
        id="tpl-send-to",
    )

    # Module action templates.
    # navigate type: native form submit opening a new tab (for full-page responses).
    # htmx type (default): HTMX POST into #bulk-action-result.
    # celerp-labels gets a special inline template selector to skip the intermediate page.
    module_tpls = []
    for action in module_actions:
        action_id = action["form_action"].replace("/", "_").strip("_")
        is_labels = action.get("_module") == "celerp-labels"
        is_navigate = action.get("action_type") == "navigate"

        if is_labels:
            form = Form(
                # Template selector loaded via HTMX on first use
                Select(
                    Option(t("label.loading_templates"), value="", disabled=True, selected=True),
                    name="template_id",
                    id="bulk-labels-template-select",
                    cls="form-input form-input--sm",
                    hx_get="/labels/template-options",
                    hx_trigger="load",
                    hx_swap="innerHTML",
                    hx_target="#bulk-labels-template-select",
                ),
                Button(_slot_label(action, t("btn._print_labels")), type="submit", cls="btn btn--primary btn--sm"),
                action="/labels/print-bulk/generate",
                method="post",
                target="_blank",
                onsubmit="submitBulkAction(this)",
                cls="display-contents",
            )
            module_tpls.append(Template(form, id=f"tpl-mod-{action_id}"))
        elif is_navigate:
            form = Form(
                Button(_slot_label(action, t("btn.go")), type="submit", cls="btn btn--primary btn--sm"),
                action=safe_url(action["form_action"]),
                method="post",
                target="_blank",
                onsubmit="submitBulkAction(this)",
                cls="display-contents",
            )
            module_tpls.append(Template(form, id=f"tpl-mod-{action_id}"))
        else:
            form = Form(
                Button(_slot_label(action, t("btn.go")), type="submit", cls="btn btn--primary btn--sm"),
                hx_post=action["form_action"],
                hx_target="#bulk-action-result",
                hx_swap="outerHTML",
                onsubmit="submitBulkAction(this)",
                cls="display-contents",
            )
            module_tpls.append(Template(form, id=f"tpl-mod-{action_id}"))

    return Div(
        transfer_tpl,
        split_tpl,
        transform_tpl,
        merge_tpl,
        send_to_tpl,
        *module_tpls,
        style="display:none",
    )


# ---------------------------------------------------------------------------
# Vertical-specific status configuration
# ---------------------------------------------------------------------------
# Status filter tabs (value, label_key) shown in the tab bar per vertical; the
# label key is resolved with t() at render so the active request language wins.
# "memo" verticals (gems, watches, art, coins, wine) use memo_out + expired.
# "perishable" verticals (food, agricultural) use expired but not memo_out.
# Generic verticals show just available/reserved/sold.
_VERTICAL_STATUS_TABS: dict[str, list[tuple[str, str]]] = {
    "gemstones": [
        ("", "chip.available"), ("reserved", "inventory.status_reserved"), ("memo_out", "inventory.status_on_memo"),
        ("sold", "chip.sold"), ("archived", "chip.archived"), ("deleted", "chip.deleted"), ("all", "doc.all"),
    ],
    "watches_accessories": [
        ("", "chip.available"), ("reserved", "inventory.status_reserved"), ("memo_out", "inventory.status_on_memo"),
        ("sold", "chip.sold"), ("archived", "chip.archived"), ("deleted", "chip.deleted"), ("all", "doc.all"),
    ],
    "artwork": [
        ("", "chip.available"), ("reserved", "inventory.status_reserved"), ("memo_out", "inventory.status_on_memo"),
        ("sold", "chip.sold"), ("archived", "chip.archived"), ("deleted", "chip.deleted"), ("all", "doc.all"),
    ],
    "coins_precious_metals": [
        ("", "chip.available"), ("reserved", "inventory.status_reserved"), ("memo_out", "inventory.status_on_memo"),
        ("sold", "chip.sold"), ("archived", "chip.archived"), ("deleted", "chip.deleted"), ("all", "doc.all"),
    ],
    "wine_spirits": [
        ("", "chip.available"), ("reserved", "inventory.status_reserved"),
        ("sold", "chip.sold"), ("archived", "chip.archived"), ("deleted", "chip.deleted"), ("all", "doc.all"),
    ],
    "food_beverage": [
        ("", "chip.available"), ("reserved", "inventory.status_reserved"),
        ("sold", "chip.sold"), ("expired", "chip.expired"), ("archived", "chip.archived"), ("deleted", "chip.deleted"), ("all", "doc.all"),
    ],
    "agricultural": [
        ("", "chip.available"), ("reserved", "inventory.status_reserved"),
        ("sold", "chip.sold"), ("expired", "chip.expired"), ("archived", "chip.archived"), ("deleted", "chip.deleted"), ("all", "doc.all"),
    ],
}
# The inventory search label per status filter: one whole sentence each, so every
# language can word it naturally. Any other status gets the plain "Search inventory".
_STATUS_SEARCH_LABELS: dict[str, str] = {
    s: f"inventory.search_{s}"
    for s in ("available", "reserved", "sold", "archived", "disposed", "all", "expired", "memo_out", "draft", "deleted")
}


def _search_label(status: str, lang: str | None = None) -> str:
    """The search box's label on an inventory view: "Search <view> inventory" (INV-036), or
    "Search inventory" for a view whose label no catalog has yet (t gives the key back)."""
    key = _STATUS_SEARCH_LABELS.get(status or "available", "inventory.search_any")
    label = t(key, lang)
    return label if label != key else t("inventory.search_any", lang)

_DEFAULT_STATUS_TABS: list[tuple[str, str]] = [
    ("", "chip.available"), ("reserved", "inventory.status_reserved"), ("sold", "chip.sold"),
    ("archived", "chip.archived"), ("deleted", "chip.deleted"), ("all", "doc.all"),
]

# Status card definitions (status_key, label_key, color) per vertical; the label
# key is resolved with t() at render so the active request language wins.
_VERTICAL_STATUS_CARDS: dict[str, list[tuple[str, str, str]]] = {
    "gemstones": [
        ("available", "chip.available", "green"),
        ("reserved", "inventory.status_reserved", "blue"),
        ("memo_out", "inventory.status_on_memo", "yellow"),
        ("draft", "status.drafts", "gray"),
    ],
    "food_beverage": [
        ("available", "chip.available", "green"),
        ("reserved", "inventory.status_reserved", "blue"),
        ("expired", "chip.expired", "red"),
        ("draft", "status.drafts", "gray"),
    ],
    "agricultural": [
        ("available", "chip.available", "green"),
        ("reserved", "inventory.status_reserved", "blue"),
        ("expired", "chip.expired", "red"),
        ("draft", "status.drafts", "gray"),
    ],
    "watches_accessories": [
        ("available", "chip.available", "green"),
        ("reserved", "inventory.status_reserved", "blue"),
        ("memo_out", "inventory.status_on_memo", "yellow"),
        ("draft", "status.drafts", "gray"),
    ],
    "artwork": [
        ("available", "chip.available", "green"),
        ("reserved", "inventory.status_reserved", "blue"),
        ("memo_out", "inventory.status_on_memo", "yellow"),
        ("draft", "status.drafts", "gray"),
    ],
    "coins_precious_metals": [
        ("available", "chip.available", "green"),
        ("reserved", "inventory.status_reserved", "blue"),
        ("memo_out", "inventory.status_on_memo", "yellow"),
        ("draft", "status.drafts", "gray"),
    ],
}
_DEFAULT_STATUS_CARDS: list[tuple[str, str, str]] = [
    ("available", "chip.available", "green"),
    ("reserved", "inventory.status_reserved", "blue"),
    ("memo_out", "inventory.status_on_memo", "yellow"),
    ("draft", "status.drafts", "gray"),
]


def _vertical_status_filter_tabs(vertical: str) -> list[tuple[str, str]]:
    return _VERTICAL_STATUS_TABS.get(vertical, _DEFAULT_STATUS_TABS)


def _vertical_status_card_defs(vertical: str) -> list[tuple[str, str, str]]:
    return _VERTICAL_STATUS_CARDS.get(vertical, _DEFAULT_STATUS_CARDS)


# The filters the bar under the status cards sets.
_FILTER_BAR_PARAMS = ("category", "inventory_type", "location_id", *_RANGE_PARAMS)


def _inventory_filters(p: dict, category_counts: dict, label_map: dict | None, locations: list,
                       lang: str = "en") -> FT:
    """The filters beside the inventory search: Category, Type and Location, the quantity and price
    ranges under More filters, and Clear filters. They live in the URL with the search and the
    status card, so the list, its totals and its cards follow them (the API filters before
    paging). Every status view (Sold, Archived, Disposed ...) keeps the same bar. Category is the
    only way to pick a category (GEN-069 took out the tab row), so each one shows its count."""
    # The search box sends its own text.
    keep = {k: v for k, v in _base_state(p).items() if k not in _FILTER_BAR_PARAMS and k != "q"}

    def select(name: str, label: str, options: list[tuple[str, str]]) -> FT:
        chosen = p.get(name) or ""
        # A column's own filter can hold several values at once (comma-joined), and a category may
        # hold no item now: the box keeps whatever is applied instead of dropping it on submit.
        if chosen and chosen not in dict(options):
            options = [*options, (chosen, ", ".join(dict(options).get(v) or names.get(v, v) for v in chosen.split(",")))]
        return select_field(name, label, [("", t("doc.all", lang)), *options], chosen, lang=lang,
                            on_change=call("this.form.requestSubmit"))

    names = label_map or {}
    cats = sorted(category_counts or {})
    locs = [(str(l.get("id") or l.get("location_id")), l.get("name") or "") for l in locations or []
            if l.get("id") or l.get("location_id")]

    def span(label: str, low: str, high: str) -> FT:
        """A min and a max box that filter on Enter or when left, in the URL like the selects."""
        def box(name: str, placeholder: str) -> FT:
            return Input(type="number", name=name, value=p.get(name) or "", placeholder=placeholder, step="any",
                         min="0", cls="form-input form-input--sm filter-range-input",
                         aria_label=f"{label} {placeholder}", onchange="this.form.requestSubmit()")
        return Div(Span(label, cls="filter-field-label"),
                   Div(box(low, t("inventory.filter_min", lang)), Span("-", cls="text-muted"),
                       box(high, t("inventory.filter_max", lang)), cls="filter-range"),
                   cls="filter-field")

    return Div(
        *[Input(type="hidden", name=k, value=v) for k, v in keep.items()],
        select("category", t("field.label.category", lang),
               [(c, f"{names.get(c, c)} ({int((category_counts or {}).get(c) or 0)})") for c in cats]),
        select("inventory_type", t("th.type", lang),
               [(v, display_enum(v, "inventory_type")) for v in _INVENTORY_TYPE_SLUGS]),
        select("location_id", t("label.location", lang), locs),
        more_filters(span(t("field.label.quantity", lang), "min_qty", "max_qty"),
                     span(t("th.price", lang), "min_price", "max_price"),
                     applied=sum(1 for k in _RANGE_PARAMS if p.get(k)), lang=lang),
        A(t("acct.filter_clear", lang), href="/inventory" + (f"?{urlencode(keep)}" if keep else ""),
          cls="btn btn--ghost btn--sm filter-reset"),
        id="inventory-filters", cls="filter-group",
    )


# The inventory views with a menu entry of their own, named as that entry (INV-005).
_STATUS_VIEW_TITLES = {"sold": "nav.sold_inventory", "archived": "nav.archived_inventory",
                       "disposed": "nav.disposed_inventory"}


def _inventory_status_cards(count_by_status: dict, active_status: str, vertical: str = "", p: dict | None = None, lang: str = "en",
                            currency: str | None = None, cost_by_status: dict | None = None) -> FT:
    """Status cards driven by backend count_by_status dict (scoped to active category/status filter).
    Each card also shows its stock value at cost (GEN-095), from cost_by_status, which the API
    sends only to a role that may see costs; without it the cards show their counts alone.

    When a specific status filter is active (sold/archived/etc.), shows a single
    Total card with the count and value of that filtered view instead of the
    available/reserved breakdown (which would all be 0 and is meaningless); Sold,
    Archived and Disposed read alike (INV-036).
    """
    # Strip skus/tax_codes/q: clicking a status card is a catalog navigation action and should
    # clear any transient item-specific filters (post-split/merge result views etc.)
    base_state = {k: v for k, v in _base_state(p or {}).items() if k not in ("status", "skus", "tax_codes", "q")}
    base_url = "/inventory" + (f"?{urlencode(base_state)}" if base_state else "")

    # When viewing a specific hidden/archived status, the available/reserved card
    # defs are irrelevant. Show a single total card instead.
    _HIDDEN = {"sold", "archived", "merged", "expired", "disposed"}
    if active_status and active_status not in ("", "all"):
        card = {"label": t("chip.total", lang), "count": sum(count_by_status.values()), "status": active_status,
                "color": "gray", **({"total": money_total(cost_by_status.values())} if cost_by_status is not None else {})}
        # Its one card, selected: an All card here would count this view yet lead back to the
        # whole inventory.
        return status_cards([card], base_url, active_status, currency=currency, show_all_card=False)

    _CARD_DEFS = _vertical_status_card_defs(vertical)
    cards = [
        {"label": t(label_key, lang), "count": count_by_status.get(key, 0), "status": key, "color": color,
         **({"total": to_decimal(cost_by_status.get(key))} if cost_by_status is not None else {})}
        for key, label_key, color in _CARD_DEFS
    ]
    # The All card counts and values what the cards after it count and value.
    every = {"label": t("doc.all", lang), "count": sum(c["count"] for c in cards), "status": "", "color": "blue",
             **({"total": money_total(c["total"] for c in cards)} if cost_by_status is not None else {})}
    return status_cards([every, *cards], base_url, active_status or None, currency=currency, show_all_card=False)


def _inventory_empty_state(p: dict, settings: dict, role: str) -> FT:
    """The shared empty-state card for an empty list, whatever emptied it: the sentence for the
    view, and on the unfiltered one Add item (the toolbar's own rule) with Import beside it."""
    active_status = p.get("status", "")
    active_q = p.get("q", "")
    scope = _FILTER_SCOPES.get(p.get("filter") or "")
    if scope:
        _label, _basis, empty, permission, withheld = scope
        msg = withheld if permission and not role_has_permission(settings, role, permission) else empty
        return Div(empty_state_cta(t(msg)), id="data-table")
    if active_status:
        label = display_enum(active_status, domain="item_status")
        return Div(empty_state_cta(t("inventory.no_status_items", status=label.lower())), id="data-table")
    if active_q:
        return Div(empty_state_cta(t("inventory.no_results_for", q=active_q)), id="data-table")
    # Any other filter in the URL (the bar's, a column's, a contact's goods, a source) found nothing.
    shown = {k: v for k, v in _base_state(p).items() if k in ("sort", "dir", "per_page", "cols")}
    if shown != _base_state(p):
        return Div(empty_state_cta(t("msg.no_results"), t("acct.filter_clear"),
                                   "/inventory" + (f"?{urlencode(shown)}" if shown else "")), id="data-table")
    can_add = role_has_permission(settings, role, "edit_inventory")
    can_import = role_has_permission(settings, role, "import_export_data")
    more = (A(import_icon(), t("inventory.import_from_csv"), href="/inventory/import",
              cls="btn btn--secondary"),) if can_import else ()
    return Div(empty_state_cta(
        t("msg.no_items_inventory"), t("btn.add_item") if can_add else None, "/inventory/create-blank",
        hx_post=True, more=more), id="data-table")


def _inventory_totals(aggregates: dict, currency: str | None = None, lang: str = "en") -> FT:
    """The list footer's figures for exactly the rows the current search and filters return (the
    list endpoint's ``aggregates``): the items, their quantities and weights, and the value at
    the first sell price list, with every other price list under All price lists. Each unit keeps
    its own figure; units are never added together."""
    from ui.components.activity import fmt_qty

    def figure(text: str) -> FT:
        return Span(text, cls="doc-summary-item")

    def per_unit(label: str, unit: str, value) -> FT:
        # The unit heads the figure ("Quantity (piece): 8"): unit names are company data with
        # no plural forms, so "8 piece" cannot be made to agree with its count.
        unit = display_unit(unit)
        return figure(f"{label} ({unit}): {fmt_qty(value)}" if unit else f"{label}: {fmt_qty(value)}")

    missing = aggregates.get("price_missing") or {}

    def price(name: str, total) -> FT:
        label = f"{price_list_label(name, lang)}: {fmt_money(total, currency)}"
        if missing.get(name):
            # An item missing from the cost list has an unknown cost, not a missing sale price.
            gap = "inventory.cost_unknown_count" if is_cost_list_name(name) else "inventory.sold_without_price"
            label += " (" + t(gap, lang, n=missing[name]) + ")"
        return figure(label)

    figures = [figure(f"{t('th.items', lang)}: {int(aggregates.get('item_count') or 0):,}")]
    figures += [per_unit(t("th.quantity", lang), u, v) for u, v in (aggregates.get("quantity_by_unit") or {}).items()]
    figures += [per_unit(t("th.weight", lang), u, v) for u, v in (aggregates.get("weight_by_unit") or {}).items()]
    if aggregates.get("pieces_total") is not None:
        figures.append(figure(f"{t('inventory.th_pieces', lang)}: {fmt_qty(aggregates['pieces_total'])}"))
    prices = aggregates.get("price_totals") or {}
    first = next((n for n in prices if not is_cost_list_name(n)), next(iter(prices), None))
    if first is not None:
        figures.append(price(first, prices[first]))
    if len(prices) > 1:
        figures.append(Details(
            Summary(t("inventory.all_price_lists", lang), icon("chevron-down"), cls="btn btn--ghost btn--sm"),
            Div(*[price(n, v) for n, v in prices.items()], cls="doc-more-menu"),
            cls="doc-more doc-more--up",
        ))
    return Div(*figures, cls="list-figures")


def _status_tabs(p: dict, vertical: str = "") -> FT:
    """Status filter tabs. Default view excludes sold/archived. Vertical controls which statuses appear."""
    _TABS = _vertical_status_filter_tabs(vertical)
    active_status = p.get("status", "")
    base = {k: v for k, v in _base_state(p).items() if k != "status"}

    def _tab(s: str, label: str) -> FT:
        state = {**base, "status": s} if s else base
        content_url = "/inventory/content" + (f"?{urlencode(state)}" if state else "")
        page_url = "/inventory" + (f"?{urlencode(state)}" if state else "")
        return A(
            label,
            href=page_url,
            cls=f"category-tab {'category-tab--active' if active_status == s else ''}",
            hx_get=content_url,
            hx_target="#inventory-content",
            hx_swap="outerHTML",
            hx_push_url=page_url,
        )

    tabs = [_tab(s, t(label_key)) for s, label_key in _TABS]
    return Div(*tabs, cls="category-tabs status-tabs", id="status-tabs")


# Human labels for the inventory_type slugs, resolved at render time so the active
# request language is honoured (i18n). "Inventory" is spelled out on stocked/non-stocked
# so they aren't confused with the Component type (added with the manufacturing module).
_INVENTORY_TYPE_SLUGS: tuple[str, ...] = ("stocked", "component", "service", "non_stocked", "freight")


def _inventory_type_labels() -> dict[str, str]:
    """Raw inventory_type slug -> translated display label, built per request."""
    return {raw: display_enum(raw, domain="inventory_type") for raw in _INVENTORY_TYPE_SLUGS}

# Item fields whose value is a unit name: edited by a unit select, shown via display_unit.
_UNIT_FIELDS: frozenset[str] = frozenset({"sell_by", "purchase_unit", "weight_unit", "gross_weight_unit"})
_PAIRED_TABLE: dict[str, str] = {"quantity": "sell_by", "weight": "weight_unit", "gross_weight": "gross_weight_unit", "purchase_unit": "purchase_conversion_factor"}
# Derived from _PAIRED_TABLE — secondary fields already rendered inside paired cells; exclude from standalone rows
_PAIRED_SECONDARY_KEYS: frozenset[str] = frozenset(_PAIRED_TABLE.values())

# Built-in fields that exist only as list columns: the item detail page has its
# own files section, so the thumbnail column never renders there.
_LIST_ONLY_KEYS: frozenset[str] = frozenset({"thumbnail"})
# Core item fields shown in the left (core details) panel on the detail page — single definition
_ITEM_CORE_KEYS: frozenset[str] = frozenset({
    "sku", "name", "status", "category", "quantity", "pieces", "weight", "weight_unit",
    "gross_weight", "gross_weight_unit", "sell_by", "allow_splitting", "default_sell_qty", "barcode",
    "batch_no", "hs_code", "location_name", "short_description", "reorder_point",
    "reorder_qty", "purchase_sku", "purchase_name",
    "purchase_unit", "purchase_conversion_factor", INCOME_ACCOUNT_FIELD, RECOGNIZE_FIELD,
})


def _label_price_cols(schema: list[dict]) -> list[dict]:
    """Return schema with '(Unit Price)' appended to price column labels at render time.
    Virtual columns (e.g. cost_price_total) already have their final label set.
    Does not mutate the input list."""
    result = []
    for f in schema:
        if f.get("type") == "money" and not f.get("virtual"):
            result.append({**f, "label": t("inventory.import_col_unit_price", name=f.get('label', f['key']))})
        else:
            result.append(f)
    return result


def _cost_total_view(row: dict, currency: str | None, *, review_link: bool = False) -> tuple:
    """A lot's cost total as every surface shows it: its book value ("--" only when it carries
    no cost, a known 0 reads 0.00), with "goods cost unknown" beside a value whose goods cost
    is not known. With ``review_link`` that note is followed, on a line of its own, by the
    link to every item with a cost to check."""
    total = row.get("cost_total")
    if total is None:
        return (Span("--"),)
    value = Span(fmt_money(total, currency), cls="cell-money")
    if goods_cost_known(row):
        return (value,)
    link = (Div(A(t("inventory.cost_review_link"), href=COST_REVIEW_URL, cls="link")),) if review_link else ()
    return (value, Span(t("inventory.goods_cost_unknown"), cls="cell-price-unit"), *link)


def _virtual_total_cell(entity_id: str, field: str, row: dict, currency: str | None, oob: bool = False) -> FT:
    """The display Td of a virtual total column from a flattened item: the cost total as
    _cost_total_view shows it, other totals as unit price x qty."""
    try:
        if field == "cost_price_total":
            view = _cost_total_view(row, currency)
        else:
            paired = field[: -len("_total")]
            total = to_decimal(row.get(paired)) * to_decimal(row.get("quantity"))
            view = (Span(fmt_money(total, currency), cls="cell-money") if total != 0 else Span("--"),)
    except (ValueError, TypeError, ArithmeticError):
        view = (Span("--"),)
    safe_eid = entity_id.replace(":", "-")
    attrs = {"hx_swap_oob": "true"} if oob else {}
    return Td(
        *view,
        id=f"cell-{safe_eid}-{field}",
        cls="cell cell--money cell--clickable",
        data_col=field,
        hx_get=f"/api/items/{entity_id}/field/{field}/edit",
        hx_target="this", hx_swap="outerHTML", hx_trigger="dblclick",
        **attrs,
    )


async def _company_currency(token: str) -> str:
    """The company's currency code, USD when it cannot be read (the money helpers' default)."""
    try:
        return (((await api.get_company(token)).get("currency")) or "").strip() or "USD"
    except APIError:
        return "USD"


_COST_CELLS = frozenset({"cost_price", "cost_price_total", "cost_total"})


def _cost_door_text(item: dict, currency: str | None, per_unit: bool) -> str:
    """A lot's cost as every cost door shows it and opens its editor on it: the unit at
    fmt_rate's digits (the list cell, the Pricing tab), the whole value at the currency's
    precision (the total cell, the Pricing tab, the transform page). Empty where the lot offers
    no number: no cost, or a goods cost not known, so what is typed there confirms it. The one
    source of both the text a door renders and the text a save is read against."""
    value = item.get("cost_price" if per_unit else "cost_total")
    if value is None or not goods_cost_known(item):
        return ""
    currency = currency or "USD"
    return input_rate(value, currency) if per_unit else input_money(value, currency)


def _cost_written_back(item: dict, typed: str, opened: str | None, currency: str | None, per_unit: bool) -> dict | None:
    """cost_written_back at a UI door: ``opened`` is what the editor opened with, and a request
    sending none is read against the cost as the door shows it now."""
    now = _cost_door_text(item, currency, per_unit)
    return cost_written_back(item, typed, opened=now if opened is None else str(opened), now=now, per_unit=per_unit)


def _pricing_cost_stale(item: dict, currency: str | None, detail: str) -> tuple:
    """The Pricing tab's answer to a cost save refused as stale: the refusal in its status, and
    both cost inputs and their opening texts set to the cost as it is now."""
    unit, total = (_cost_door_text(item, currency, per_unit) for per_unit in (True, False))
    return (Div(t("inventory.not_saved_detail", detail=detail),
                Script(call("celerpSetValues", {"unit_cost_price": unit, "total_cost_price": total})),
                id="pricing-save-status", cls="recipe-save-status hint error", hx_swap_oob="true"),
            *_pricing_cost_opened(item, currency, oob=True))


_PRICING_OPENED = {True: "opened_unit_cost_price", False: "opened_total_cost_price"}
_PRICING_OPENED_VERSION = "opened_cost_version"


def _pricing_cost_opened(item: dict, currency: str | None, oob: bool = False) -> tuple[FT, FT, FT]:
    """The Pricing tab's cost inputs' opening texts (unit, total), each sent back as "opened"
    beside its input, and the item version both opened on; refreshed out-of-band after every save."""
    swap = {"hx_swap_oob": "true"} if oob else {}
    return (*(Input(type="hidden", name="opened", id=_PRICING_OPENED[per_unit],
                    value=_cost_door_text(item, currency, per_unit), **swap) for per_unit in (True, False)),
            Input(type="hidden", name="opened_version", id=_PRICING_OPENED_VERSION,
                  value=str(item.get("_version", "")), **swap))


def _opened_version(form, name: str = "opened_version") -> int | None:
    """The item version a cost editor opened on, as its form sent it back; None when it sent none."""
    raw = str(form.get(name) or "").strip()
    return int(raw) if raw.isdigit() else None


def _is_version_stale(e: APIError) -> bool:
    """A cost write the API refused because the item moved since its editor opened."""
    return e.status == 409 and (e.data or {}).get("message_key") == CostVersionStale().detail["message_key"]


def _stale(content) -> Response:
    """A cost refused because it changed since its editor opened: 409, swapped in like any
    answer (X-Swap-Refusal), so the editor shows the cost as it is now."""
    return html_response(content, status_code=409, headers={"X-Swap-Refusal": "1"})


async def _patch_cost(token: str, entity_id: str, old_item: dict, change: dict, opened_version: int | None) -> dict:
    """Write the goods-cost change cost_written_back returned, each key with its old value,
    against the item version its editor opened on (refused with 409 once the item moved)."""
    return await api.patch_item(token, entity_id, {k: {"old": old_item.get(k), **v} for k, v in change.items()},
                                expected_version=opened_version)


async def _units_by_name(token: str) -> dict:
    """The company's units keyed by name; empty when they cannot be read (cells then show "--")."""
    try:
        return {u["name"]: u for u in await api.get_units(token) if u.get("name")}
    except Exception:
        return {}


def _sell_qty_labels() -> dict:
    return {FULL: t("field.option.default_sell_qty_full")}


def _sell_qty_text(item: dict, units_map: dict) -> str | None:
    """A stored Default Sell Qty as the cell shows it: Full as its key, a number at the
    item's unit precision (3 on a piece item, not 3.0), None when unset."""
    stored = stored_sell_qty(item.get("default_sell_qty"))
    if stored in (None, FULL):
        return stored
    return format_qty(stored, item.get("sell_by"), units_map)


def _on_item_page(request: Request) -> bool:
    """Whether an htmx request came from an item's own page (HX-Current-URL), which lays its
    fields out as detail rows rather than list cells and shows no total columns."""
    return "/inventory/item:" in request.headers.get("hx-current-url", "")


def _default_sell_qty_cell(entity_id: str, item: dict, f_def: dict | None, units_map: dict, *, oob: bool = False) -> FT:
    """The Default Sell Qty cell, one render for list rows, the detail page and cell saves.
    Unset shows what a scan will do in grey ("--" when the item's unit is unknown). While
    Allow Splitting is off the value has no effect (a scan takes the whole lot), so the cell
    is locked with the reason as its title, its value kept."""
    from ui.components.table import display_cell
    locked = not splitting_allowed(item)
    placeholder = None
    if (item.get("sell_by") or "") in units_map:
        proposed = proposed_sell_qty({**item, "default_sell_qty": None}, units_map)
        placeholder = (_sell_qty_labels()[FULL] if proposed == FULL
                       else format_qty(proposed, item.get("sell_by"), units_map))
    cell = display_cell(
        entity_id=entity_id, field="default_sell_qty", value=_sell_qty_text(item, units_map),
        cell_type="select", options=[FULL],
        editable=not locked and (f_def.get("editable", True) if f_def else True),
        label_map=_sell_qty_labels(), placeholder=placeholder,
    )
    if locked:
        cell.attrs["title"] = t("field.tooltip.default_sell_qty_locked")
        cell.attrs["class"] = f'{cell.attrs.get("class", "")} cell--locked'.strip()
    if oob:
        cell.attrs["hx-swap-oob"] = "true"
    return cell


def _inventory_cell_renderers(schema: list[dict], unit_names: list[str] | None = None, units_map: dict[str, dict] | None = None, category_label_map: dict | None = None, currency: str | None = None, can_edit_images: bool = False, catalog_channels: list[dict] | None = None, settings: dict | None = None, role: str = "owner") -> dict:
    """Build cell_renderers dict for paired/triple columns.

    Handles:
    - quantity+sell_by paired cell
    - weight+weight_unit paired cell
    - purchase_unit+purchase_conversion_factor+sell_by triple cell
    - weight derived from qty when sell_by is a weight unit
    - pieces derived from qty when sell_by is a pieces unit

    unit_names: company unit names used as sell_by/purchase_unit dropdown options.
    units_map: full unit dict keyed by name, used to check unit_type for derivation.
    """
    from ui.components.table import paired_display_cell, display_cell
    schema_keys = {f["key"] for f in schema}
    renderers: dict = {}
    _umap = units_map or {}
    # sell_by options: company units (searchable select); fallback to text if no units
    sell_by_opts = unit_names or None
    weight_unit_opts = [n for n, u in _umap.items() if u.get("unit_type") == "weight"] or None
    paired_options: dict[str, list[str] | None] = {
        "sell_by": sell_by_opts,
        "weight_unit": weight_unit_opts,
        "gross_weight_unit": weight_unit_opts,
    }
    for primary, secondary in _PAIRED_TABLE.items():
        if primary in schema_keys and secondary in schema_keys:
            pri_def = next((f for f in schema if f["key"] == primary), {})
            sec_def = next((f for f in schema if f["key"] == secondary), {})
            sec_opts = paired_options.get(secondary)
            sec_type = "select" if sec_opts else sec_def.get("type", "text")
            def _make(pri=primary, sec=secondary, pt=pri_def.get("type", "number"),
                      st=sec_type, po=pri_def.get("options"), so=sec_opts, _um=_umap,
                      ped=pri_def.get("editable", True), sed=sec_def.get("editable", True)):
                def renderer(entity_id: str, row: dict, _umap=_um):
                    # Format primary numeric value using its unit's decimal precision
                    raw_pri = row.get(pri, "")
                    unit_for_pri = row.get(sec, "") if pri in ("quantity", "weight") else None
                    fmt_pri = format_qty(raw_pri, unit_for_pri, _umap) if pt == "number" else raw_pri
                    # Same per-row escape as data_table._row: draft rows keep their
                    # amount cells click-to-edit despite the schema-level lock.
                    _rek = set(row.get("_row_editable_keys") or ())
                    return paired_display_cell(
                        entity_id=entity_id,
                        primary_field=pri, primary_value=fmt_pri,
                        secondary_field=sec, secondary_value=row.get(sec, ""),
                        primary_type=pt, secondary_type=st,
                        primary_options=po, secondary_options=so,
                        primary_editable=ped or pri in _rek,
                        secondary_editable=sed or sec in _rek,
                        hide_empty_secondary=pri in ("weight", "gross_weight"),
                    )
                return renderer
            renderers[primary] = _make()

    # purchase_unit triple renderer: overrides the generic paired renderer from _PAIRED_TABLE loop
    # Shows: purchase_unit → conversion_factor sell_by (sell_by read-only from item)
    if "purchase_unit" in schema_keys:
        def _purchase_renderer(entity_id: str, row: dict) -> FT:
            from ui.components.table import purchase_display_cell
            return purchase_display_cell(
                entity_id=entity_id,
                pu_val=row.get("purchase_unit", ""),
                cf_val=row.get("purchase_conversion_factor", ""),
                sb_val=row.get("sell_by", ""),
            )
        renderers["purchase_unit"] = _purchase_renderer

    # Derived cell renderers for weight and pieces
    # weight: derived from qty when sell_by is a weight unit; falls back to paired cell
    if "weight" in schema_keys:
        _weight_paired = renderers.get("weight")  # paired renderer built above (may be None)
        _weight_editable = next((f.get("editable", True) for f in schema if f.get("key") == "weight"), True)
        def _weight_renderer(entity_id: str, row: dict, _umap=_umap, _paired=_weight_paired, _ed=_weight_editable) -> FT:
            sell_by = row.get("sell_by") or ""
            _safe_id = entity_id.replace(":", "-")
            if is_weight_unit(sell_by, _umap):
                qty_val = row.get("quantity", "")
                fmt = format_qty(qty_val, sell_by, _umap)
                decimals = _umap.get(sell_by, {}).get("decimals", "")
                return Td(
                    Span(
                        f"{fmt} {display_unit(sell_by)}" if fmt not in ("", None) else EMPTY,
                        data_tip=t("inventory.derived_from_qty"),
                        cls="cell-derived" if fmt not in ("", None) else "cell-derived cell-empty",
                    ),
                    id=f"cell-{_safe_id}-weight",
                    cls="cell cell--number",
                    data_col="weight",
                    data_decimals=str(decimals),
                )
            # Not a weight unit - use paired cell (weight + weight_unit) or plain editable
            if _paired:
                td = _paired(entity_id, row)
                td.attrs["id"] = f"cell-{_safe_id}-weight"
                return td
            return display_cell(entity_id=entity_id, field="weight", value=row.get("weight", ""), cell_type="number", editable=_ed)
        renderers["weight"] = _weight_renderer

    # pieces: derived from qty when sell_by is a pieces unit
    if "pieces" in schema_keys:
        _pieces_editable = next((f.get("editable", True) for f in schema if f.get("key") == "pieces"), True)
        def _pieces_renderer(entity_id: str, row: dict, _umap=_umap, _ed=_pieces_editable) -> FT:
            sell_by = row.get("sell_by") or ""
            _safe_id = entity_id.replace(":", "-")
            if is_pieces_unit(sell_by, _umap):
                qty_val = row.get("quantity", "")
                fmt = format_qty(qty_val, sell_by, _umap)
                decimals = _umap.get(sell_by, {}).get("decimals", "")
                return Td(
                    Span(
                        fmt if fmt not in ("", None) else EMPTY,
                        data_tip=t("inventory.derived_from_qty"),
                        cls="cell-derived" if fmt not in ("", None) else "cell-derived cell-empty",
                    ),
                    id=f"cell-{_safe_id}-pieces",
                    cls="cell cell--number",
                    data_col="pieces",
                    data_decimals=str(decimals),
                )
            _rek = set(row.get("_row_editable_keys") or ())
            return display_cell(entity_id=entity_id, field="pieces", value=row.get("pieces", ""), cell_type="number", editable=_ed or "pieces" in _rek)
        renderers["pieces"] = _pieces_renderer

    if "_channels" in schema_keys and catalog_channels:
        from ui.routes.inventory_channels import channels_cell
        _channels, _settings = list(catalog_channels), settings or {}
        renderers["_channels"] = lambda entity_id, row: channels_cell(
            entity_id, _channels, row.get("_channel_state") or {}, _settings, role)

    if "default_sell_qty" in schema_keys:
        _dsq_def = next(f for f in schema if f["key"] == "default_sell_qty")
        renderers["default_sell_qty"] = lambda entity_id, row, _f=_dsq_def: _default_sell_qty_cell(entity_id, row, _f, _umap)

    # Status renderer: a doc-driven status (sold, memo_out, consigned-in stock) carries
    # the causing document on the item state; the badge reads STATUS: DOC-NUMBER with
    # the number linked to the doc, so list rows are traceable and filterable by doc.
    if "status" in schema_keys:
        _status_def = next(f for f in schema if f["key"] == "status")
        def _status_renderer(entity_id: str, row: dict, _f=_status_def) -> FT:
            doc_id = str(row.get("status_doc_id") or "")
            doc_num = str(row.get("status_doc_number") or "")
            return display_cell(
                entity_id=entity_id, field="status", value=row.get("status", ""),
                cell_type=_f.get("type", "status"), options=_f.get("options"),
                editable=_f.get("editable", True),
                status_doc=(doc_id, doc_num) if doc_id and doc_num else None, domain="item_status",
            )
        renderers["status"] = _status_renderer

    # Category renderer: shows display name instead of slug
    if category_label_map:
        _clm = category_label_map
        _cat_def = next((f for f in schema if f["key"] == "category"), {})
        def _cat_renderer(entity_id: str, row: dict, _lm=_clm, _f=_cat_def) -> FT:
            return display_cell(entity_id=entity_id, field="category", value=row.get("category", ""),
                                cell_type="select", editable=_f.get("editable", True), label_map=_lm)
        renderers["category"] = _cat_renderer

    # Price column renderers: show currency symbol + "/ sell_unit" annotation
    # sold_price is derived and read-only, so it is excluded from the click-to-edit price
    # loop below and gets its own display-only renderer.
    price_keys = [f["key"] for f in schema if f.get("type") == "money" and not f.get("virtual") and f["key"] != "sold_price"]
    virtual_total_fields = {f["key"]: f for f in schema if f.get("virtual") and f.get("type") == "money"}
    _cur = currency
    def _make_price_renderer(field, _currency=_cur, editable=True):
        def renderer(entity_id: str, row: dict) -> FT:
            sell_by = (row.get("sell_by") or "").strip()
            val = row.get(field, "")
            # Render formatted money value with currency symbol
            try:
                formatted = fmt_money(val, _currency) if val not in (None, "", "--") else "--"
            except (ValueError, TypeError):
                formatted = "--"
            # A read-only cell suppresses the unit annotation next to "--": there is
            # no value the unit could belong to and no edit affordance to hint at.
            annotate = sell_by and (editable or formatted != "--")
            annotation = Span(f"/ {display_unit(sell_by)}", cls="cell-price-unit") if annotate else ""
            inner = Span(formatted, cls="cell-money") if formatted != "--" else Span("--")
            _safe_eid = entity_id.replace(":", "-")
            attrs: dict = {
                "id": f"cell-{_safe_eid}-{field}",
                "cls": "cell cell--money cell--clickable" if editable else "cell cell--money",
                "data_col": field,
            }
            if editable:
                attrs.update(
                    hx_get=f"/api/items/{entity_id}/field/{field}/edit",
                    hx_target="this", hx_swap="outerHTML", hx_trigger="dblclick",
                )
            return Td(inner, annotation, **attrs)
        return renderer

    for pk in price_keys:
        renderers[pk] = _make_price_renderer(pk)

    # Sold price: read-only realized per-unit sale price, shown with the same "/ sell_unit"
    # annotation as the wholesale/retail columns but without any click-to-edit affordance.
    if "sold_price" in schema_keys:
        renderers["sold_price"] = _make_price_renderer("sold_price", editable=False)

    # Virtual total column renderers
    for vk in virtual_total_fields:
        renderers[vk] = lambda entity_id, row, _f=vk, _currency=_cur: _virtual_total_cell(entity_id, _f, row, _currency)

    # Reorder fields: show the velocity suggestion as a grey placeholder when empty.
    # The hint string is injected onto the row (`_<field>_hint`) only on the single-item
    # detail view; elsewhere (list/edit re-render) it is absent, so the cell renders as a
    # plain number cell - byte-identical to the default. The suggestion is display-only.
    for _rk in ("reorder_point", "reorder_qty"):
        if _rk in schema_keys:
            def _make_reorder(rk=_rk):
                def renderer(entity_id: str, row: dict) -> FT:
                    return display_cell(
                        entity_id=entity_id, field=rk, value=row.get(rk, ""),
                        cell_type="number", placeholder=row.get(f"_{rk}_hint"),
                    )
                return renderer
            renderers[_rk] = _make_reorder()

    if "thumbnail" in schema_keys:
        renderers["thumbnail"] = lambda entity_id, row: _thumbnail_cell(entity_id, row, can_edit_images)

    return renderers


def _thumbnail_cell(entity_id: str, item: dict, editable: bool) -> FT:
    """List image cell: the item's hero (or first) image thumbnail, or a drop target."""
    from ui.components.table import display_cell
    fid = item.get("thumbnail_file_id")
    return display_cell(
        entity_id=entity_id, field="thumbnail",
        value=f"/items/{entity_id}/files/{fid}/thumbnail" if fid else "",
        cell_type="image", editable=editable,
    )


def _thumbnail_cell_error(entity_id: str, message: str) -> FT:
    """The image cell with ``message`` in place of a preview, so a failed upload swaps a
    cell for a cell and the row keeps its shape."""
    cell = _thumbnail_cell(entity_id, {}, editable=False)
    return Td(P(message, cls="cell-error"), **cell.attrs)


async def _inject_reorder_hints(token: str, item: dict) -> None:
    """Attach velocity-suggestion hint strings for EMPTY reorder fields, so the item
    detail can show them as a grey placeholder. Mutates `item` in place; best-effort
    (never raises). Only fetched when a field is actually unset (no wasted calls)."""
    need = [k for k in ("reorder_point", "reorder_qty")
            if str(item.get(k) or "").strip() in ("", "0")]
    if not need:
        return
    try:
        sugg = await api.get_reorder_suggestion(token, item.get("entity_id") or item.get("id") or "")
    except Exception:
        return
    for k in need:
        v = sugg.get(k)
        if v not in (None, ""):
            item[f"_{k}_hint"] = str(v)


async def _reorder_placeholder(token: str, entity_id: str, field: str, value) -> str | None:
    """Grey-placeholder string for a single reorder cell: the velocity suggestion when the
    field is empty/zero, else None. Used by the edit/display/patch re-render endpoints so the
    suggestion stays visible instantly after Escape or an empty save. Never raises."""
    if field not in ("reorder_point", "reorder_qty") or str(value or "").strip() not in ("", "0"):
        return None
    try:
        sv = (await api.get_reorder_suggestion(token, entity_id)).get(field)
    except Exception:
        return None
    return str(sv) if sv not in (None, "") else None


def _column_manager(schema: list[dict], active_cat: str = "", visible_cols: list[str] | None = None,
                    layout: dict | None = None) -> FT:
    """Column manager dropdown with immediate JS toggle + drag-and-drop reorder, saved to the
    signed-in user's inventory column setup (``layout`` is its saved copy).
    """
    selected = set(visible_cols) if visible_cols else {f.get("key") for f in schema if f.get("show_in_table", True)}
    # JS data for all columns (key, label, visible) — exclude paired secondaries and virtual columns
    _cm_exclude = _PAIRED_SECONDARY_KEYS | {f.get("key") for f in schema if f.get("virtual")}
    col_data = [{"key": f.get("key", ""), "label": field_label(f)} for f in schema if f.get("key") not in _cm_exclude]
    # Map: primary_key → [virtual_key, ...] so applyOrderToTable can drag virtual cols alongside primary.
    # Virtual total always follows its paired unit-price column (the primary).
    _vf_map: dict[str, list[str]] = {}
    for f in schema:
        if f.get("virtual") and f.get("paired_with"):
            key, paired = f["key"], f["paired_with"]
            _vf_map.setdefault(paired, []).append(key)
    virtual_followers = _vf_map
    selected_keys = sorted(selected)
    # Hidden inputs for fallback server save (category, status, sort etc.)

    # Build checkbox list for initial render (exclude paired secondaries - they render inside primary cells)
    checkboxes = [
        Label(
            Input(
                type="checkbox",
                name="cols",
                value=f.get("key"),
                checked=f.get("key") in selected,
                id=f"col-chk-{f.get('key', '')}",
            ),
            Span(field_label(f)),
            cls="column-option",
            draggable="true",
            data_col=f.get("key", ""),
        )
        for f in schema
        if f.get("key") not in _cm_exclude
    ]


    col_mgr_js = """
(function() {var CFG=JSON.parse(document.currentScript.dataset.cfg);
  var COLS = celerpColumns('inventory', CFG.layout);
  var SELECTED_KEYS = CFG.selected;
  var ALL_COLS = CFG.allCols;
  // Virtual columns that must move with their primary (e.g. cost_price_total follows cost_price)
  var VIRTUAL_FOLLOWERS = CFG.followers;
  var btn = document.getElementById('col-mgr-btn');
  var menu = document.getElementById('col-mgr-menu');
  if (!btn || !menu) return;

  // The saved visibility
  function loadVis() {
    return COLS.get('vis');
  }
  function saveVis(prefs) {
    COLS.set('vis', prefs);
  }

  // The saved order
  function loadOrder() {
    return COLS.get('order');
  }
  function saveOrder(order) {
    COLS.set('order', order);
  }

  // Apply column visibility to the data table
  function applyVisToTable(prefs) {
    var table = document.getElementById('data-table');
    if (!table) return;
    var ths = Array.from(table.querySelectorAll('thead th[data-key]'));
    var rows = Array.from(table.querySelectorAll('tbody tr.data-row'));
    ths.forEach(function(th) {
      var key = th.dataset.key;
      var colIdx = Array.from(th.parentNode.children).indexOf(th);
      var show = prefs[key] !== false;
      th.style.display = show ? '' : 'none';
      rows.forEach(function(tr) {
        var td = tr.querySelector('[data-col="' + CSS.escape(key) + '"]');
        if (td) td.style.display = show ? '' : 'none';
      });
    });
    window.celerpSyncExportCols(table);
  }

  // Sync checkboxes in menu to the saved visibility
  function syncCheckboxes() {
    // A column the saved setup does not name keeps its default, as the page drew it.
    var prefs = loadVis() || {};
    menu.querySelectorAll('input[type=checkbox]').forEach(function(cb) {
      if (cb.value in prefs) cb.checked = prefs[cb.value] !== false;
    });
  }

  // Apply column order to table (move TH and TD columns)
  function applyOrderToTable(order) {
    if (!order || !order.length) return;
    var table = document.getElementById('data-table');
    if (!table) return;
    var thead_tr = table.querySelector('thead tr');
    if (!thead_tr) return;
    var actionsTh = thead_tr.querySelector('.col-actions');
    // Move TH elements into order (before actions column); each primary drags its virtual followers
    order.forEach(function(key) {
      var th = thead_tr.querySelector('th[data-key="' + CSS.escape(key) + '"]');
      if (th && actionsTh) thead_tr.insertBefore(th, actionsTh);
      // Place virtual followers immediately after their primary
      (VIRTUAL_FOLLOWERS[key] || []).forEach(function(vk) {
        var vth = thead_tr.querySelector('th[data-key="' + CSS.escape(vk) + '"]');
        if (vth && actionsTh) thead_tr.insertBefore(vth, actionsTh);
      });
    });
    // Re-order tbody cells to match header using data-col attribute
    var allThs = Array.from(thead_tr.querySelectorAll('th[data-key]'));
    table.querySelectorAll('tbody tr.data-row').forEach(function(tr) {
      var cells = Array.from(tr.children);
      var checkboxTd = tr.querySelector('.col-checkbox');
      var matchTd = tr.querySelector('.col-match');
      var actionsTd = tr.querySelector('.col-actions');
      var dataCells = allThs.map(function(th) {
        return cells.find(function(td) { return td.dataset.col === th.dataset.key; });
      }).filter(Boolean);
      [checkboxTd, matchTd].concat(dataCells).concat([actionsTd]).forEach(function(td) {
        if (td) tr.appendChild(td);
      });
    });
    window.celerpSyncExportCols(table);
  }

  // Mirror the picker label order to match a given key array (picker is source of truth)
  function applyOrderToPicker(order) {
    if (!order || !order.length) return;
    var labels = menu.querySelectorAll('label[data-col]');
    if (!labels.length) return;
    var parent = labels[0].parentNode;
    // Move labels into the declared order; unmentioned keys stay at end
    order.forEach(function(key) {
      var lbl = menu.querySelector('label[data-col="' + CSS.escape(key) + '"]');
      if (lbl) parent.appendChild(lbl);
    });
    // Always keep reset button and custom-col link at the bottom
    var resetBtn = menu.querySelector('#col-mgr-reset');
    if (resetBtn) parent.appendChild(resetBtn);
    var customLink = menu.querySelector('#col-mgr-custom-link');
    if (customLink) parent.appendChild(customLink);
  }

  // Get current picker order (label DOM order = source of truth)
  function pickerOrder() {
    return Array.from(menu.querySelectorAll('label[data-col]')).map(function(l) { return l.dataset.col; });
  }

  // Toggle open/close
  btn.addEventListener('click', function(e) {
    e.stopPropagation();
    var isOpen = menu.style.display !== 'none';
    menu.style.display = isOpen ? 'none' : '';
    if (!isOpen) { syncCheckboxes(); celerpFitMenu(menu); }
  });

  // Close on outside click
  document.addEventListener('click', function(e) {
    if (!btn.contains(e.target) && !menu.contains(e.target)) {
      menu.style.display = 'none';
    }
  });

  // Checkbox change: immediate column toggle + re-apply order so new column
  // appears at its picker position rather than at the DOM end of the table.
  menu.addEventListener('change', function(e) {
    if (e.target.type !== 'checkbox') return;
    var key = e.target.value;
    var prefs = Object.assign({}, loadVis());
    // Init prefs from current state if empty
    if (!Object.keys(prefs).length) {
      ALL_COLS.forEach(function(c) { prefs[c.key] = SELECTED_KEYS.indexOf(c.key) !== -1; });
    }
    prefs[key] = e.target.checked;
    saveVis(prefs);
    applyVisToTable(prefs);
    // Re-apply picker order so the newly-visible column lands in the right slot
    applyOrderToTable(pickerOrder());
  });

  // Drag-and-drop reordering within column manager menu
  var dragSrc = null;
  menu.querySelectorAll('label[draggable]').forEach(function(lbl) {
    lbl.addEventListener('dragstart', function(e) {
      dragSrc = lbl;
      e.dataTransfer.effectAllowed = 'move';
      lbl.style.opacity = '0.5';
    });
    lbl.addEventListener('dragend', function() {
      lbl.style.opacity = '';
      dragSrc = null;
    });
    lbl.addEventListener('dragover', function(e) {
      e.preventDefault();
      e.dataTransfer.dropEffect = 'move';
    });
    lbl.addEventListener('drop', function(e) {
      e.preventDefault();
      if (!dragSrc || dragSrc === lbl) return;
      // Swap in picker DOM
      var parent = lbl.parentNode;
      var srcNext = dragSrc.nextSibling;
      parent.insertBefore(dragSrc, lbl);
      if (srcNext) parent.insertBefore(lbl, srcNext); else parent.appendChild(lbl);
      dragSrc.style.opacity = '';
      // Persist new order and apply to table
      var newOrder = pickerOrder();
      saveOrder(newOrder);
      applyOrderToTable(newOrder);
    });
  });

  // Listen for table-header drag reorder (fired by data_table.py drag handler)
  document.addEventListener('celerp:col-reorder', function(e) {
    if (!e.detail || !e.detail.order) return;
    applyOrderToPicker(e.detail.order);
  });

  // Init: apply the saved setup on page load
  var storedVis = loadVis();
  if (storedVis) applyVisToTable(storedVis);
  var storedOrder = loadOrder();
  if (storedOrder) {
    applyOrderToPicker(storedOrder);
    applyOrderToTable(storedOrder);
  }

  menu.style.display = 'none';
})();
"""

    return Div(
        Button(t("btn.columns"), id="col-mgr-btn", cls="btn btn--secondary", type="button"),
        Div(
            *checkboxes,
            Button(
                t("inventory.reset_columns"),
                id="col-mgr-reset",
                cls="btn btn--sm btn--ghost col-mgr-reset-btn",
                type="button",
                onclick=call("celerpResetColumns", ["inventory"]),
                data_tip=t("btn.reset_columns_title"),
            ),
            A(
                (t("inventory.add_custom_column") if active_cat else t("inventory.manage_category_columns")),
                href=(
                    f"/settings/inventory?tab=category-library&cat={active_cat}"
                    if active_cat
                    else "/settings/inventory?tab=category-library"
                ),
                id="col-mgr-custom-link",
                cls="col-mgr-custom-link",
            ),
            cls="column-menu",
            id="col-mgr-menu",
            style="display:none",
        ),
        Script(col_mgr_js, data_cfg=js_value({'layout': layout or {}, 'allCols': col_data, 'followers': virtual_followers, 'selected': selected_keys})),
        cls="column-manager",
        id="col-mgr-details",
    )



_UNIVERSAL_FIELD_OPTIONS: dict[str, list[str]] = {
    "inventory_type": ["stocked", "component", "non_stocked", "service", "freight"],
}


def _unit_labels(field: str, options) -> dict | None:
    """Option labels for a unit picker: each unit by its display name. The add-new option
    already carries its label."""
    if field not in _UNIT_FIELDS:
        return None
    return {u: display_unit(u) for u in options or () if isinstance(u, str)}


def _unit_field_hint(field: str) -> str:
    """The note for a unit box whose typed text still matches several units. Sell By takes only
    the company's units, so it points to the list and its add-new option; the other unit boxes
    take a typed unit and keep the shared note."""
    return t("item.sell_by_pick_or_add") if field == "sell_by" else ""


def _apply_unit_field_override(
    field: str, cell_type: str, options, allow_custom: bool, unit_names: list[str],
    weight_unit_names: list[str] | None = None,
) -> tuple[str, list | None, bool]:
    """Return (cell_type, options, allow_custom) with unit-field overrides applied.
    sell_by and purchase_unit become searchable selects populated from company units.
    weight_unit becomes a searchable select filtered to weight-type units only.
    """
    if field in ("sell_by", "purchase_unit"):
        return (
            "select",
            [*unit_names, ("__new__:/settings/inventory?tab=units", t("inventory.add_new_unit"))],
            True,
        )
    if field in ("weight_unit", "gross_weight_unit"):
        opts = weight_unit_names or unit_names
        return (
            "select",
            [*opts, ("__new__:/settings/inventory?tab=units", t("inventory.add_new_unit"))],
            True,
        )
    return cell_type, options, allow_custom


def _locked_edit_keys(schema: list[dict], role: str, settings: dict, *, is_draft: bool = False) -> set[str]:
    """Schema keys *role* may not hand-edit: the amount fields and sell unit without
    edit_inventory_amounts, every price without set_inventory_prices. On a draft the
    creator (edit_inventory) still authors the amounts and the cost; sell prices stay
    locked. Mirrors the backend item write gates, which enforce the same rules."""
    locked: set[str] = set()
    if not role_has_permission(settings, role, "edit_inventory_amounts"):
        locked |= AMOUNT_EDIT_GATED_KEYS
    if not role_has_permission(settings, role, "set_inventory_prices"):
        _lists = price_lists_in(settings or {})
        locked |= {f["key"] for f in schema if f.get("key") and is_price_item_key(f["key"], _lists)}
    if is_draft and role_has_permission(settings, role, "edit_inventory"):
        locked -= AMOUNT_EDIT_GATED_KEYS | COST_SCHEMA_KEYS
    return locked


def _apply_edit_permission(schema: list[dict], role: str, settings: dict, *, is_draft: bool = False) -> list[dict]:
    """Return *schema* with the fields *role* may not edit (_locked_edit_keys) marked
    read-only. One transform at the schema source, mirroring apply_field_visibility for
    costs (celerp.services.cost_visibility): every cell that reads a field's 'editable'
    flag - the data_table default cells and the weight/pieces renderers alike - inherits
    the restriction, so no gated cell renders as click-to-edit without the permission."""
    locked = _locked_edit_keys(schema, role, settings, is_draft=is_draft)
    return [{**f, "editable": False} if f.get("key") in locked else f for f in schema]


def _not_applicable_cell(company: dict, item: dict, entity_id: str, field: str, *, explain: bool = False) -> FT | None:
    """The not-applicable cell when ``field`` is a category attribute the item's category
    does not define (field_schema.out_of_category_keys), else None. ``explain`` (the cell
    opened) holds the refusal a value there gets, with the link to the page that adds the
    attribute to the category, instead of an editor."""
    from ui.components.shell import refusal_fix
    from ui.components.table import not_applicable_cell
    from ui.i18n import refusal_text

    category = item.get("category") or ""
    if field not in out_of_category_keys(company.get("settings") or {}, category):
        return None
    if not explain:
        return not_applicable_cell(entity_id, field)
    detail = out_of_category_refusal(category, field)
    fix = refusal_fix(detail)
    return not_applicable_cell(entity_id, field, P(
        refusal_text(detail), *((" ", A(fix["label"], href=safe_url(fix["href"]))) if fix else ()), cls="cell-error"))


def _resolve_field_def(
    field: str,
    schema: list[dict],
    cat_schemas: dict[str, list[dict]],
    item: dict,
    locations: list[dict] | None = None,
) -> tuple[dict | None, str, list | None, bool]:
    """Return (f_def, cell_type, options, allow_custom) for a field.

    allow_custom=True means the field is a select but also accepts free-text entries.
    Set by "add_new": true in category JSON field definitions.
    """
    # Universal constrained fields take priority
    if field in _UNIVERSAL_FIELD_OPTIONS:
        return None, "select", _UNIVERSAL_FIELD_OPTIONS[field], False
    # Category field: options = all known category names
    if field == "category":
        return {"key": "category", "editable": True}, "select", sorted(cat_schemas.keys()), True
    # Location field: options = all known location names
    if field == "location_name":
        loc_names = [l.get("name", "") for l in (locations or []) if l.get("name")]
        return {"key": "location_name", "editable": True}, "select", loc_names, True
    # Check global schema first
    f_def = next((f for f in schema if f["key"] == field), None)
    # Then check category-specific schema for this item's category
    if f_def is None:
        item_cat = item.get("category", "")
        if item_cat and item_cat in cat_schemas:
            f_def = next((f for f in cat_schemas[item_cat] if f["key"] == field), None)
    if f_def is None:
        return None, "text", None, False
    allow_custom = bool(f_def.get("add_new"))
    return f_def, f_def.get("type", "text"), f_def.get("options") or None, allow_custom




def _print_label_dropdown(entity_id: str) -> FT:
    """Print label icon button with HTMX-loaded template dropdown."""
    dropdown_id = f"print-label-dd-{entity_id.replace(':', '-')}"
    return Div(
        Button(icon("printer"),
            cls="btn btn--secondary btn--icon",
            **tip_attrs(t("btn._print_labels"), label=True),
            onclick=call("celerpToggleOpen", dropdown_id),
        ),
        Div(
            Div(
                hx_get=f"/api/items/{entity_id}/label-templates",
                hx_trigger="load",
                hx_swap="innerHTML",
            ),
            cls="print-label-dropdown",
            id=dropdown_id,
        ),
        cls="print-label-wrapper",
    )


def _item_files_section(entity_id: str, item: dict, *, title: str | None = None, show_preview: bool = False, tag_filter: str = "", search: str = "", sort_dir: str = "desc", page: int = 1, date_from: str = "", date_to: str = "") -> FT:
    """Render the shared files section for an item, with hero toggle enabled.

    Titled "Production documents & images" everywhere it appears (Details +
    Manufacturing tabs) so the heading stays consistent across every HTMX refresh
    (all the file mutation routes funnel through here) and describes what it is."""
    if title is None:
        title = t("inventory.production_docs_images")
    files = item.get("files") or []
    if not files and item.get("attachments"):
        # Display-side adapter: convert old attachment format for display until
        # the lazy migration fires on the first real file event.
        from celerp_inventory.projections import _ATTACHMENT_TYPE_TO_TAG, _is_image_mime
        existing_preview = item.get("preview_image_id")
        first_image_done = False
        for att in item["attachments"]:
            att_type = att.get("type", "image")
            tag = _ATTACHMENT_TYPE_TO_TAG.get(att_type, "product_images")
            att_id = att.get("id", "")
            is_hero = False
            if tag == "product_images" and _is_image_mime(att.get("mime", "")):
                if existing_preview:
                    is_hero = att_id == existing_preview
                elif not first_image_done:
                    is_hero = True
                    first_image_done = True
            files.append({
                "id": att_id,
                "filename": att.get("filename", ""),
                "mime": att.get("mime", ""),
                "size": att.get("size", 0),
                "url": att.get("url", ""),
                "document_tag": tag,
                "description": att.get("label") or None,
                "uploaded_at": None,
                "is_hero": is_hero,
            })
    # On the Manufacturing tab this lives in a narrow column with no inline preview (the gallery
    # shows images large above), so callers default show_preview=False; the Details tab passes
    # show_preview=True to put thumbnails back next to filenames. No hero column either way (set
    # the hero by clicking a gallery thumbnail); compact filters keep the bar on one row.
    return _shared_files_section("item", entity_id, files, can_set_hero=False, show_linked=False,
                                 title=title, show_preview=show_preview, compact=True,
                                 tag_filter=tag_filter, search=search, sort_dir=sort_dir,
                                 page=page, date_from=date_from, date_to=date_to)


def _recipe_money(v, currency: str | None) -> str:
    """Format a derived cost; '--' (not blank) for unset, per GDR §2k."""
    if v in (None, ""):
        return EMPTY
    return fmt_money(v, currency)


# Editable fields per recipe section, with their system-standard cell types.
_RECIPE_CELLS: dict[str, dict[str, str]] = {
    "components": {"quantity": "number"},
    "labor": {"operation": "text", "kind": "select", "hours": "number", "rate": "number", "amount": "number"},
    "overhead": {"description": "text", "amount": "number"},
    "also_produces": {"quantity": "number", "cost_share": "number"},
}
# Hourly and Daily are both rate-based (qty x rate); Fixed is a flat total. Order = dropdown order.
_LABOR_KINDS: tuple[str, ...] = ("hourly", "daily", "fixed")


def _labor_kind_labels() -> dict[str, str]:
    """Raw labor-kind slug -> translated display label, built per request."""
    return {k: display_enum(k, domain="labor_kind") for k in _LABOR_KINDS}
# Kinds whose cost is quantity x rate (vs a flat fixed total).
_LABOR_RATE_KINDS = frozenset({"hourly", "daily"})


def _num_field(v) -> float:
    """Parse a numeric add-row field; blank/invalid -> 0.0 (deterministic, no guessing)."""
    try:
        return to_float(str(v).strip() or 0)
    except (TypeError, ValueError):
        return 0.0


_EXTRA_FIELD = "also:"


def _extras_entered(form) -> tuple[list[dict], tuple[str, bool] | None]:
    """The extras a run's row sends with Complete, as API lines, or the first one that cannot be
    sent as (item id, below zero): blank or text, or a quantity below zero. A figure no float keeps
    raises money's refusal (api.TypedNumberRefused)."""
    lines = []
    for name, raw in form.multi_items():
        if not name.startswith(_EXTRA_FIELD):
            continue
        item_id = name[len(_EXTRA_FIELD):]
        try:
            qty = api.typed_amount(str(raw).strip())
        except api.TypedNumberRefused:
            raise  # a figure no float keeps: the run action answers money's refusal (an APIError)
        except ValueError:
            return [], (item_id, False)
        if qty < 0:
            return [], (item_id, True)
        lines.append({"item_id": item_id, "quantity": qty})
    return lines, None


def _recipe_api_payload(recipe: dict) -> dict:
    """The persisted recipe, shaped for the manufacturing API (derived costs recomputed there)."""
    def _num(v):
        # A figure that is no number (NaN, infinity, text) is sent as it is, so the API refuses
        # it by name; only a missing one is zero.
        f = to_float(v, tolerant=True)
        return f if f is not None else 0.0 if v is None or v == "" else v
    return {
        # Sent as stored: a recipe saved with nothing as its output is refused until it is
        # corrected, never quietly changed to 1.
        "output_qty": _num(recipe.get("output_qty", 1)),
        "components": [
            {"item_id": c.get("item_id"), "sku": c.get("sku"), "quantity": _num(c.get("quantity")), "unit": c.get("unit")}
            for c in recipe.get("components", []) if c.get("item_id")
        ],
        "labor": [
            {"operation": l.get("operation", ""), "kind": l.get("kind") or "hourly", "hours": _num(l.get("hours")),
             "rate": _num(l.get("rate")), "amount": _num(l.get("amount")), "source": l.get("source") or "manual"}
            for l in recipe.get("labor", [])
        ],
        "overhead": [
            {"description": o.get("description", ""), "amount": _num(o.get("amount"))}
            for o in recipe.get("overhead", [])
        ],
        # Extras go back as stored, so an edit elsewhere keeps them; their unit cost is derived.
        **({"also_produces": [
            {"item_id": x.get("item_id"), "sku": x.get("sku"), "unit": x.get("unit"),
             "quantity": _num(x.get("quantity")), "cost_share": _num(x.get("cost_share"))}
            for x in recipe["also_produces"] if x.get("item_id")
        ]} if "also_produces" in recipe else {}),
    }


def _recipe_cell(entity_id: str, section: str, idx: int, field: str, value) -> FT:
    """A recipe value as the system-standard dblclick-to-edit cell (same as item/doc tables)."""
    from ui.components.table import display_cell
    return display_cell(
        entity_id=entity_id,
        field=f"recipe__{section}__{idx}__{field}",
        value=value,
        cell_type=_RECIPE_CELLS[section][field],
        edit_url=f"/api/items/{entity_id}/recipe-cell/{section}/{idx}/{field}/edit",
        label_map=_labor_kind_labels() if field == "kind" else None,
    )


def _recipe_cost_card(entity_id: str, item: dict, currency: str | None) -> FT:
    """The Cost Summary card: live materials / labor / overhead / unit-cost totals.

    The card always reflects the current recipe (the whole section re-renders on every save),
    and the rolled unit cost is applied to the item's cost price automatically, so there are
    no Recalculate / Apply buttons to press.
    """
    recipe = item.get("recipe") or {}
    has_recipe = bool(recipe.get("components"))

    def _row(label, key, total=False):
        return Tr(Td(label, cls="detail-label detail-label--total" if total else "detail-label"),
                  Td(_recipe_money(recipe.get(key), currency), cls="recipe-amount cell--total" if total else "recipe-amount"))

    hint = (t("inventory.cost_rollup_hint")
            if has_recipe else
            t("inventory.cost_standard_hint"))
    children = [
        section_header(t("inventory.cost_summary"), icon_name="credit-card"),
        Table(Tbody(_row(t("inventory.materials"), "materials_cost"), _row(t("inventory.labor"), "labor_cost"),
                    _row(t("inventory.overhead"), "overhead_cost"), _row(t("inventory.unit_cost"), "unit_cost", total=True)), cls="detail-table doc-card-table"),
        P(hint, cls="hint"),
    ]
    return Div(*children, id="recipe-cost-card", cls="doc-section recipe-cost-summary")


def _item_image_files(item: dict) -> list[dict]:
    """The item's image files, hero first, then product/360 tags, then the rest.

    Shared by the Manufacturing-tab gallery and the printable worksheet so both
    show the same images in the same order (DRY)."""
    images = [f for f in (item.get("files") or []) if (f.get("mime") or "").startswith("image/")]

    def _rank(f: dict):
        if f.get("is_hero"):
            return 0
        return 1 if (f.get("document_tag") or "") in ("product_images", "view_360") else 2

    return sorted(images, key=_rank)


def _workflow_gallery(entity_id: str, item: dict) -> FT:
    """Product image gallery for the Manufacturing tab: a large hero image plus a
    thumbnail strip, sized for shop-floor reference. Renders above the Cost summary.

    Images obey GDR §2l (one dimension fixed: width 100%, height auto, contained),
    and come from the item's uploaded files (managed in Production documents below).
    """
    images = _item_image_files(item)
    if not images:
        return Div(
            section_header(t("inventory.product_images"), icon_name="camera"),
            P(t("inventory.no_product_images"), cls="empty-state"),
            cls="doc-section wf-gallery wf-gallery--empty",
            id="wf-gallery",
        )

    def _src(f: dict) -> str:
        return f"/items/{entity_id}/files/{f['id']}/download"

    hero = images[0]
    # Clicking a thumbnail makes that image the hero (the large one) — it does not open a new tab.
    thumbs = (
        Div(*[
            Button(Img(src=safe_url(_src(f)), alt=f.get("filename", ""), cls="wf-thumb-img", loading="lazy"),
                   type="button", **tip_attrs(t("inventory.set_main_image"), label=True),
                   hx_post=f"/api/items/{entity_id}/gallery-hero/{f['id']}",
                   hx_target="#wf-gallery", hx_swap="outerHTML",
                   cls="wf-thumb" + (" wf-thumb--active" if f is hero else ""))
            for f in images
        ], cls="wf-thumbs")
        if len(images) > 1 else ""
    )
    return Div(
        section_header(t("inventory.product_images"), icon_name="camera"),
        Img(src=safe_url(_src(hero)), alt=hero.get("filename", ""), cls="wf-hero-img", loading="lazy"),
        thumbs,
        P(t("inventory.click_thumb_main"), cls="hint") if len(images) > 1 else "",
        cls="doc-section wf-gallery",
        id="wf-gallery",
    )


# Editable workflow-step fields and their system-standard cell types (double-click to edit).
# `station` is a select linked to the company's work centers (with an add-new option);
# `instructions` is a multi-line text box.
_WORKFLOW_CELLS: dict[str, str] = {
    "station": "select", "instructions": "textarea",
    "time_value": "number", "time_unit": "select",
}


def _fmt_minutes(mins) -> str:
    """Human elapsed time from canonical minutes: '90 min' -> '1 h 30 min', exact days/hours kept."""
    m = int(round(float(mins or 0)))
    if m <= 0:
        return t("inventory.dur_zero")
    if m % 1440 == 0:
        return t("inventory.dur_days", n=m // 1440)
    if m % 60 == 0:
        return t("inventory.dur_hours", n=m // 60)
    if m >= 60:
        h, mm = divmod(m, 60)
        return t("inventory.dur_h_min", h=h, m=mm)
    return t("inventory.dur_min", n=m)


def _workflow_cell(entity_id: str, idx: int, field: str, value) -> FT:
    """One double-click-to-edit workflow cell (mirrors _recipe_cell: same display_cell engine,
    so editing behaves identically to the rest of the system)."""
    from ui.components.table import display_cell
    return display_cell(
        entity_id=entity_id,
        field=f"workflow__{idx}__{field}",
        value=value,
        cell_type=_WORKFLOW_CELLS[field],
        options=list(_WORKFLOW_TIME_UNITS) if field == "time_unit" else None,
        edit_url=f"/api/items/{entity_id}/workflow-cell/{idx}/{field}/edit",
    )


WORKFLOW_JS = """
(function(){
 function init(){
  var sec=document.getElementById('workflow-section');
  if(!sec||sec._wfInit) return; sec._wfInit=true;
  var base=sec.getAttribute('data-base');
  // Fragment swaps do not re-run inline scripts, so re-init the fresh section after a reload.
  function reload(html){ sec.replaceWith(celerpFragment(html)); var ns=document.getElementById('workflow-section'); if(ns&&window.htmx) htmx.process(ns); init(); }
  // Running total, recomputed client-side after each single-cell edit so editing a value or unit
  // never triggers a section reload.
  function fmtMin(m){ m=Math.round(m); if(m<=0)return '0 min'; if(m%1440===0)return (m/1440)+' d'; if(m%60===0)return (m/60)+' h'; if(m>=60){var h=Math.floor(m/60),mm=m%60;return h+' h '+mm+' min';} return m+' min'; }
  function recalc(){
    var total=0;
    sec.querySelectorAll('tr.wf-row').forEach(function(r){
      var tv=r.querySelector('[data-col$="__time_value"]'), tu=r.querySelector('[data-col$="__time_unit"]');
      if(!tv) return;
      var v=parseFloat((tv.textContent||'').replace(/[^0-9.\\-]/g,'')); if(isNaN(v)) v=0;
      var u=(tu?tu.textContent.trim():'min'), f=u==='day'?1440:(u==='hr'?60:1);
      total+=v*f;
    });
    var el=sec.querySelector('.wf-summary'); if(el) el.textContent=(sec.getAttribute('data-total-label')||'Total time')+' '+fmtMin(total);
  }
  sec.addEventListener('htmx:afterSettle', recalc);
  var dragId=null;
  sec.querySelectorAll('.wf-drag').forEach(function(h){
    h.addEventListener('dragstart',function(e){ var tr=h.closest('tr'); dragId=tr.getAttribute('data-step-id'); tr.classList.add('wf-dragging'); e.dataTransfer.effectAllowed='move'; e.dataTransfer.setData('text/plain',dragId); });
    h.addEventListener('dragend',function(){ var tr=h.closest('tr'); if(tr) tr.classList.remove('wf-dragging'); });
  });
  sec.querySelectorAll('tr.wf-row').forEach(function(tr){
    tr.addEventListener('dragover',function(e){ if(dragId){ e.preventDefault(); tr.classList.add('wf-drag-over'); } });
    tr.addEventListener('dragleave',function(){ tr.classList.remove('wf-drag-over'); });
    tr.addEventListener('drop',function(e){
      tr.classList.remove('wf-drag-over');
      if(e.dataTransfer.files&&e.dataTransfer.files.length) return;  // file drops handled by the ref cell
      if(!dragId) return; e.preventDefault();
      var rows=Array.prototype.slice.call(sec.querySelectorAll('tr.wf-row'));
      var ids=rows.map(function(r){return r.getAttribute('data-step-id');});
      var from=ids.indexOf(dragId), to=ids.indexOf(tr.getAttribute('data-step-id'));
      if(from<0||to<0||from===to){ dragId=null; return; }
      ids.splice(to,0,ids.splice(from,1)[0]); dragId=null;
      var fd=new FormData(); fd.append('order',ids.join(','));
      fetch(base+'?action=reorder',{method:'POST',headers:{'HX-Request':'true'},body:fd}).then(function(r){return r.text();}).then(reload);
    });
  });
  sec.querySelectorAll('.wf-ref-drop').forEach(function(cell){
    cell.addEventListener('dragover',function(e){ if(e.dataTransfer.types&&Array.prototype.indexOf.call(e.dataTransfer.types,'Files')>=0){ e.preventDefault(); cell.classList.add('wf-ref-active'); } });
    cell.addEventListener('dragleave',function(){ cell.classList.remove('wf-ref-active'); });
    cell.addEventListener('drop',function(e){
      if(!(e.dataTransfer.files&&e.dataTransfer.files.length)) return;
      e.preventDefault(); e.stopPropagation(); cell.classList.remove('wf-ref-active');
      var idx=cell.getAttribute('data-idx');
      var fd=new FormData(); fd.append('file',e.dataTransfer.files[0]);
      fetch(base+'?action=upload_ref&index='+idx,{method:'POST',headers:{'HX-Request':'true'},body:fd}).then(function(r){return r.text();}).then(reload);
    });
  });
 }
 init();
})();
"""


def _workflow_section(entity_id: str, item: dict) -> FT:
    """The Production workflow: an ordered, drag-to-reorder list of build steps. Cells are the
    system-standard double-click-to-edit cells; the elapsed Time is canonical minutes (a number
    plus a unit select), Instructions is a multi-line text box, and a reference image can be
    dropped onto a step's Reference cell.
    """
    steps = list((item.get("workflow") or {}).get("steps") or [])
    files_by_id = {f.get("id"): f for f in (item.get("files") or [])}
    base = f"/api/items/{entity_id}/workflow-section"
    _struct = {"hx_post": base, "hx_target": "#workflow-section", "hx_swap": "outerHTML", "hx_disabled_elt": "this"}

    total = sum(float(s.get("time_minutes") or 0) for s in steps)
    summary = f"{t('inventory.total_time_label')} {_fmt_minutes(total)}"

    def _ref_cell(idx: int, step: dict) -> FT:
        ref = files_by_id.get(step.get("ref_file_id")) if step.get("ref_file_id") else None
        if ref:
            src = f"/items/{entity_id}/files/{ref['id']}/download"
            inner = [
                A(Img(src=src, alt=ref.get("filename", ""), cls="wf-ref-img", loading="lazy"),
                  href=src, target="_blank", data_tip=ref.get("filename", "")),
                Button("×", type="button", **tip_attrs(t("inventory.remove_reference"), label=True), cls="btn btn--xs btn--ghost",
                       hx_post=f"{base}?action=clear_ref&index={idx}", **{k: v for k, v in _struct.items() if k != "hx_post"}),
            ]
        else:
            inner = [Span(t("inventory.drop_image"), cls="wf-ref-hint")]
        return Td(*inner, cls="wf-ref-drop", **{"data-idx": str(idx)})

    def _row(idx: int, step: dict) -> FT:
        # Cell order must match the filter/sort column indices below (0-based, drag handle is 0).
        return Tr(
            Td(Span("⠿", cls="wf-drag", draggable="true", data_tip=t("inventory.drag_reorder")), cls="wf-col-drag"),
            _workflow_cell(entity_id, idx, "station", step.get("station")),
            _workflow_cell(entity_id, idx, "instructions", step.get("instructions")),
            _workflow_cell(entity_id, idx, "time_value", step.get("time_value")),
            _workflow_cell(entity_id, idx, "time_unit", step.get("time_unit") or "min"),
            _ref_cell(idx, step),
            Td(Button("×", type="button", **tip_attrs(t("inventory.remove_step"), label=True), cls="btn btn--xs btn--ghost",
                      hx_post=f"{base}?action=remove&index={idx}", **{k: v for k, v in _struct.items() if k != "hx_post"}),
               cls="cell--actions"),
            cls="wf-row data-row", **{"data-step-id": step.get("id") or f"idx-{idx}"},
        )

    # Columns: 0 drag, 1 Station, 2 Instructions, 3 Time, 4 Unit, 5 Reference, 6 remove.
    # Station/Instructions/Unit are Excel-filterable + sortable; Time sorts. Filtering/sorting
    # is a client-side view (COLUMN_FILTER_JS/ENHANCED_TABLE_JS) over the manual drag order.
    head = Tr(
        Th("", cls="wf-col-drag"),
        filter_th(t("inventory.th_station"), 1, sortable=True),
        filter_th(t("inventory.th_instructions"), 2, sortable=True),
        sortable_th(t("inventory.th_time"), 3, right=True),
        filter_th(t("th.unit"), 4, sortable=True, center=True),
        Th(t("label.reference")), Th("", cls="cell--actions"),
    )
    body = [_row(i, s) for i, s in enumerate(steps)]
    table = Table(Thead(head), Tbody(*body), cls="data-table js-table wf-table") if steps else ""
    empty = P(t("inventory.no_steps_yet"),
              cls="hint") if not steps else ""

    return Div(
        section_header(t("inventory.production_workflow"), icon_name="factory",
                       extra=Span(summary, cls="wf-summary") if steps else None),
        P(t("inventory.workflow_intro"),
          cls="hint"),
        table,
        empty,
        Button(t("inventory.add_step"), type="button", cls="btn btn--sm btn--secondary",
               hx_post=f"{base}?action=add", **{k: v for k, v in _struct.items() if k != "hx_post"}),
        Script(COLUMN_FILTER_JS), Script(ENHANCED_TABLE_JS), Script(WORKFLOW_JS),
        id="workflow-section",
        cls="doc-section recipe-block",
        **{"data-base": base, "data-total-label": t("inventory.total_time_label")},
    )


_WORKSHEET_PRINT_CSS = """
* { box-sizing: border-box; margin: 0; padding: 0; }
body { font-family: Arial, sans-serif; font-size: 10pt; color: #111; background: #fff; padding: 16mm; }
.ws-header { display: flex; justify-content: space-between; align-items: flex-start; border-bottom: 2px solid #111; padding-bottom: 4mm; margin-bottom: 6mm; }
.ws-title { font-size: 17pt; font-weight: 700; }
.ws-sub { color: #555; font-size: 9pt; margin-top: 1mm; }
.ws-meta { text-align: right; font-size: 9pt; color: #333; }
.ws-meta strong { font-size: 11pt; }
.ws-section { margin-top: 6mm; page-break-inside: avoid; }
.ws-section h2 { font-size: 11pt; border-bottom: 1px solid #999; padding-bottom: 1mm; margin-bottom: 2mm; }
table.ws-tbl { width: 100%; border-collapse: collapse; font-size: 9pt; }
.ws-tbl th, .ws-tbl td { border: 1px solid #ccc; padding: 1.6mm 2.6mm; text-align: left; vertical-align: top; }
.ws-tbl th { background: #f2f2f2; }
.ws-tbl th:not(.ws-num) { text-align: center; }
.ws-tbl th.ws-num, .ws-tbl td.ws-num { text-align: right; }
.ws-num { text-align: right; font-variant-numeric: tabular-nums; white-space: nowrap; }
.ws-pre { white-space: pre-wrap; }
.ws-images { display: flex; flex-wrap: wrap; gap: 4mm; }
.ws-images img { height: 38mm; width: auto; max-width: 62mm; object-fit: contain; border: 1px solid #ddd; }
.ws-step-img { height: 16mm; width: auto; border: 1px solid #ddd; }
.ws-muted { color: #777; }
.ws-foot { margin-top: 8mm; border-top: 1px solid #ccc; padding-top: 2mm; font-size: 8pt; color: #777; display: flex; justify-content: space-between; }
@page { size: A4 portrait; margin: 0; }
@media print { body { padding: 14mm; } }
"""


def _worksheet_unit_label(unit: str) -> str:
    return {"min": "min", "hr": "hr", "day": "day"}.get(unit, unit or "min")


def _component_label(c: dict, by_id: dict[str, dict]) -> str:
    """SKU plus name for a recipe component. Imported-recipe rows carry only a SKU, so the name
    is resolved from the item list at render; an item that no longer exists shows its SKU alone,
    and a deleted one its SKU and the "[Deleted]" mark."""
    it = by_id.get(c.get("item_id") or "") or {}
    sku = c.get("sku") or c.get("item_id") or ""
    if is_deleted(it):
        return deleted_label(it.get("sku") or sku)
    name = c.get("name") or it.get("name") or ""
    return f"{sku} - {name}".strip(" -") or EMPTY


def _worksheet_print_view(entity_id: str, item: dict, items: list[dict], today: str, category: str = "") -> FT:
    """Standalone printable production worksheet: product info + images + materials + workflow.
    Costs never appear here — this is a shop-floor build sheet, not a costing document. Mirrors
    the document print view (auto window.print(); the browser saves it as one PDF)."""
    recipe = item.get("recipe") or {}
    EM = EMPTY
    by_id = {(it.get("id") or it.get("entity_id") or ""): it for it in items}

    # ── Product images ──
    images = _item_image_files(item)
    img_section = (
        Div(
            H2(t("inventory.product_images")),
            Div(*[Img(src=f"/items/{entity_id}/files/{f['id']}/download", alt=f.get("filename", ""))
                  for f in images[:6]], cls="ws-images"),
            cls="ws-section",
        ) if images else ""
    )

    # ── Materials to gather (no costs) ──
    comps = recipe.get("components", []) or []
    materials = (
        Div(
            H2(t("inventory.materials")),
            Table(
                Thead(Tr(Th(t("inventory.th_component")), Th(t("th.qty"), cls="ws-num"), Th(t("th.unit")))),
                Tbody(*[Tr(
                    Td(_component_label(c, by_id)),
                    Td(f"{float(c.get('quantity') or 0):g}", cls="ws-num"),
                    Td(display_unit(c.get("unit")) or EM),
                ) for c in comps]),
                cls="ws-tbl",
            ),
            cls="ws-section",
        ) if comps else ""
    )

    # ── Workflow steps ──
    steps = (item.get("workflow") or {}).get("steps") or []
    files_by_id = {f.get("id"): f for f in (item.get("files") or [])}

    def _time_cell(s: dict) -> FT:
        txt = f"{float(s.get('time_value') or 0):g} {_worksheet_unit_label(s.get('time_unit') or 'min')}"
        return Td(txt, cls="ws-num")

    def _step_ref(s: dict) -> FT:
        f = files_by_id.get(s.get("ref_file_id")) if s.get("ref_file_id") else None
        if f:
            return Td(Img(src=f"/items/{entity_id}/files/{f['id']}/download", alt="", cls="ws-step-img"))
        return Td(EM, cls="ws-muted")

    workflow = (
        Div(
            H2(t("inventory.production_workflow")),
            Table(
                Thead(Tr(Th("#", cls="ws-num"), Th(t("inventory.th_station")), Th(t("inventory.th_instructions")),
                         Th(t("inventory.th_time"), cls="ws-num"), Th(t("th.ref")))),
                Tbody(*[Tr(
                    Td(str(i + 1), cls="ws-num"),
                    Td(s.get("station") or EM),
                    Td(s.get("instructions") or EM, cls="ws-pre"),
                    _time_cell(s),
                    _step_ref(s),
                ) for i, s in enumerate(steps)]),
                cls="ws-tbl",
            ),
            cls="ws-section",
        ) if steps else ""
    )

    sku = item.get("sku") or ""
    name = item.get("name") or sku or entity_id
    return Html(
        Head(
            Meta(charset="utf-8"),
            Meta(name="viewport", content="width=device-width, initial-scale=1"),
            Title(t("inventory.worksheet_title", name=name)),
            Style(_WORKSHEET_PRINT_CSS),
        ),
        Body(
            Div(
                Div(
                    Div(name, cls="ws-title"),
                    Div(t("inventory.ws_sku", sku=sku) + (f"  ·  {category}" if category else ""), cls="ws-sub"),
                    cls="ws-headl",
                ),
                Div(
                    Div(t("inventory.production_worksheet_title")),
                    Div(t("inventory.ws_output", qty=f"{float(recipe.get('output_qty', 1)):g}")),
                    Div(today, cls="ws-muted"),
                    cls="ws-meta",
                ),
                cls="ws-header",
            ),
            img_section,
            materials,
            workflow,
            Div(Span(f"{sku} - {name}"), Span(t("inventory.powered_by")), cls="ws-foot"),
            Script("window.onload = function() { window.print(); }"),
        ),
    )


def _run_sheet_print_view(order: dict, items: list[dict], today: str) -> FT:
    """Standalone printable run sheet: a production run's calculated (scaled) input quantities.
    Reuses the worksheet's print shell, CSS and auto-print. Costs never appear here - it is a
    shop-floor pick list for one run, so it shows required vs issued-to-date quantity only."""
    EM = EMPTY
    by_id = {(it.get("id") or it.get("entity_id") or ""): it for it in items}
    outs = order.get("expected_outputs") or [{}]
    build_qty = float(outs[0].get("quantity") or 0)
    inputs = order.get("inputs") or []

    def _row(inp: dict) -> FT:
        it = by_id.get(inp.get("item_id") or "") or {}
        sku = it.get("sku") or inp.get("item_id") or EM
        return Tr(
            Td(deleted_label(sku) if is_deleted(it) else sku),
            Td(it.get("name") or EM),
            Td(f"{float(inp.get('quantity') or 0):g}", cls="ws-num"),
            Td(f"{float(inp.get('issued_qty') or 0):g}", cls="ws-num"),
        )

    table = Table(
        Thead(Tr(Th(t("th.sku")), Th(t("th.name")), Th(t("th.required"), cls="ws-num"), Th(t("status.issued"), cls="ws-num"))),
        Tbody(*[_row(inp) for inp in inputs]),
        cls="ws-tbl",
    ) if inputs else P(t("inventory.no_inputs_run"), cls="ws-muted")

    title = t("inventory.run_sheet_title", qty=f"{build_qty:g}")
    return Html(
        Head(
            Meta(charset="utf-8"),
            Meta(name="viewport", content="width=device-width, initial-scale=1"),
            Title(title),
            Style(_WORKSHEET_PRINT_CSS),
        ),
        Body(
            Div(
                Div(Div(title, cls="ws-title"), cls="ws-headl"),
                Div(Div(t("inventory.run_sheet_label")), Div(today, cls="ws-muted"), cls="ws-meta"),
                cls="ws-header",
            ),
            Div(H2(t("th.inputs")), table, cls="ws-section"),
            Div(Span(title), Span(t("inventory.powered_by")), cls="ws-foot"),
            Script("window.onload = function() { window.print(); }"),
        ),
    )


def _recipe_section(entity_id: str, item: dict, items: list[dict], currency: str | None,
                    show_all: bool = False, flash_msg: str | None = None, flash_kind: str = "success",
                    hidden: dict[str, dict] | None = None) -> FT:
    """The Manufacturing tab: Materials / Labor / Overhead tables + Cost Summary.

    ``hidden`` holds the components the item list leaves out, keyed by id: they label
    their rows but are never offered in the picker.

    The persisted recipe is the single source of truth: every change saves immediately.
    Values use the system-standard double-click-to-edit cells (same as item and document
    tables) so the page behaves like the rest of celerp. All editing is on-page via HTMX.
    """
    num = "cell--number"
    recipe = item.get("recipe") or {}
    components = recipe.get("components", [])
    labor_rows = recipe.get("labor", [])
    overhead_rows = recipe.get("overhead", [])

    # list_items flattens the projection id onto "id" (see flatten_item); exclude the
    # item being edited so it can't be a component of itself.
    item_opts = []
    component_ids: set[str] = set()
    by_id: dict[str, dict] = {}
    for it in items:
        iid = it.get("id") or it.get("entity_id") or ""
        if not iid:
            continue
        by_id[iid] = it
        if iid != entity_id:
            item_opts.append((iid, f"{it.get('sku', '')} - {it.get('name', '')}".strip(" -")))
            if (it.get("inventory_type") or "stocked") == "component":
                component_ids.add(iid)

    sec = f"/api/items/{entity_id}/recipe-section"
    # hx_disabled_elt disables the clicked button while its request is in flight (no double-submits).
    _htmx = {"hx_include": "#recipe-form", "hx_target": "#recipe-section", "hx_swap": "outerHTML", "hx_disabled_elt": "this"}

    # The add-picker searches COMPONENTS only by default. Scope is controlled inside the
    # dropdown itself (the common footer-action pattern): a pinned "Search all items…"
    # option widens this picker only, and the last option creates a brand-new component.
    # Already-added components stay in the picker: a process recipe can use the same
    # ingredient in more than one step, so an added item must remain addable again.
    base_opts = [o for o in item_opts if show_all or o[0] in component_ids]
    scope_opt = ("__scope__components", t("inventory.scope_components")) if show_all else ("__scope__all", t("inventory.scope_all_items"))
    comp_opts = base_opts + [scope_opt, ("__new__:/inventory/create-blank?type=component", t("inventory.add_new_component"))]

    def _comp_row(i, c):
        cid = c.get("item_id", "")
        it = by_id.get(cid) or (hidden or {}).get(cid)
        orphan = it is None
        label = f"{c.get('sku') or cid} - {it.get('name', '')}".strip(" -") if it else t("inventory.unavailable_suffix", name=c.get('sku') or cid)
        if is_deleted(it):
            label = deleted_label(it.get('sku') or cid)
        return Tr(
            Td(A(label, href=f"/inventory/{cid}", cls="table-link") if not orphan else Span(label)),
            _recipe_cell(entity_id, "components", i, "quantity", c.get("quantity")),
            Td(display_unit(c.get("unit")) or EMPTY, cls="comp-unit-cell"),
            # Unit cost + extended cost are read-only: they come from the component's catalog cost.
            Td(_recipe_money(c.get("unit_cost"), currency), cls="recipe-amount"),
            Td(_recipe_money(c.get("line_cost"), currency), cls="recipe-amount"),
            Td(Button("×", type="button", **tip_attrs(t("inventory.remove_component"), label=True), cls="btn btn--xs btn--ghost",
                      hx_post=f"{sec}?action=remove_component&index={i}", **_htmx), cls="cell--actions"),
            cls="data-row recipe-row--orphan" if orphan else "data-row",
        )

    def _labor_row(i, l):
        # Qty + Rate apply to rate-based kinds (Hourly/Daily); the Total then shows qty x rate
        # (read-only). Fixed has no qty/rate, so its Total cell is the editable flat amount.
        # The Total column therefore always shows a value — never a hidden "--".
        kind = l.get("kind") or "hourly"
        rate_based = kind in _LABOR_RATE_KINDS
        _na = lambda: Td(EMPTY, cls="recipe-cell--na", data_tip=t("inventory.not_used_labor_type"))
        if rate_based:
            qty_cell = _recipe_cell(entity_id, "labor", i, "hours", l.get("hours"))
            rate_cell = _recipe_cell(entity_id, "labor", i, "rate", l.get("rate"))
            line_total = _num_field(l.get("hours")) * _num_field(l.get("rate"))
            total_cell = Td(_recipe_money(line_total, currency), cls="recipe-amount")
        else:
            qty_cell, rate_cell = _na(), _na()
            total_cell = _recipe_cell(entity_id, "labor", i, "amount", l.get("amount"))
        return Tr(
            _recipe_cell(entity_id, "labor", i, "operation", l.get("operation")),
            _recipe_cell(entity_id, "labor", i, "kind", kind),
            qty_cell, rate_cell, total_cell,
            Td(Button("×", type="button", **tip_attrs(t("inventory.remove_operation"), label=True), cls="btn btn--xs btn--ghost",
                      hx_post=f"{sec}?action=remove_labor&index={i}", **_htmx), cls="cell--actions"),
            cls="data-row",
        )

    def _oh_row(i, o):
        return Tr(
            _recipe_cell(entity_id, "overhead", i, "description", o.get("description")),
            _recipe_cell(entity_id, "overhead", i, "amount", o.get("amount")),
            Td(Button("×", type="button", **tip_attrs(t("inventory.remove_cost"), label=True), cls="btn btn--xs btn--ghost",
                      hx_post=f"{sec}?action=remove_overhead&index={i}", **_htmx), cls="cell--actions"),
            cls="data-row",
        )

    def _also_row(i, x):
        xid = x.get("item_id", "")
        it = by_id.get(xid) or (hidden or {}).get(xid)
        label = deleted_label(it.get("sku") or xid) if is_deleted(it) else (x.get("sku") or xid)
        return Tr(
            Td(A(label, href=f"/inventory/{xid}", cls="table-link") if it else Span(label)),
            _recipe_cell(entity_id, "also_produces", i, "quantity", x.get("quantity")),
            Td(display_unit(x.get("unit")) or EMPTY, cls="comp-unit-cell"),
            _recipe_cell(entity_id, "also_produces", i, "cost_share", x.get("cost_share")),
            # The standard cost the share gives it, derived by the roll-up.
            Td(_recipe_money(x.get("unit_cost"), currency), cls="recipe-amount"),
            Td(Button("×", type="button", **tip_attrs(t("btn.remove"), label=True), cls="btn btn--xs btn--ghost",
                      hx_post=f"{sec}?action=remove_also&index={i}", **_htmx), cls="cell--actions"),
            cls="data-row",
        )

    cur_label = f" ({currency_symbol(currency).strip()})" if currency else ""

    # Permanent "add" row at the bottom of each table: committing on first input creates a real,
    # persisted row (then a fresh add-row appears). No orphan blank rows to lose on navigation.
    _add = {"hx_include": "#recipe-form", "hx_target": "#recipe-section", "hx_swap": "outerHTML",
            "hx_disabled_elt": "this"}
    # Enter anywhere in an add-row commits the whole line (clicks that row's + Add button).
    _add_enter = ("if(event.key==='Enter'){event.preventDefault();"
                  "this.closest('tr').querySelector('button.recipe-add-btn').click();}")

    # Materials: selecting a SKU adds the line in one action (the docs item-picker pattern);
    # quantity defaults to 1 and is edited in place. The scope toggle lives in the dropdown.
    comp_add_row = Tr(
        Td(searchable_select("comp_new", comp_opts, value="", placeholder=t("inventory.ph_search_component"),
                             hx_post=f"{sec}?action=add_component", hx_trigger="change",
                             hx_include="#recipe-form", hx_target="#recipe-section", hx_swap="outerHTML")),
        Td("", cls=num), Td(""), Td("", cls="recipe-amount"), Td("", cls="recipe-amount"),
        Td("", cls="cell--actions"),
        cls="recipe-add-row",
    )
    # Labor / Overhead: free-form lines — fill the whole row, then + Add commits it in one step.
    # Rate-based kinds (Hourly/Daily) use Qty+Rate and the Total shows Qty x Rate live (read-only);
    # Fixed uses the flat editable Total. Self-contained inline JS so it survives re-renders.
    # Live Total preview as Qty/Rate are typed (only while Total is the computed/read-only field).
    _live_total = ("var r=this.closest('tr'),"
                   "q=parseFloat(r.querySelector('[name=labor_new_hours]').value)||0,"
                   "rt=parseFloat(r.querySelector('[name=labor_new_rate]').value)||0,"
                   "t=r.querySelector('[name=labor_new_total]');"
                   "t.value=(q&&rt)?(q*rt).toFixed(+r.dataset.dp):'';")
    # Switching Type flips which fields apply AND clears the now-inapplicable ones so no stale
    # greyed values linger (Qty/Rate for Fixed; the flat Total for rate-based).
    _kind_toggle = ("var r=this.closest('tr'),fx=this.value==='fixed',"
                    "q=r.querySelector('[name=labor_new_hours]'),"
                    "rt=r.querySelector('[name=labor_new_rate]'),"
                    "t=r.querySelector('[name=labor_new_amount]'),o=r.querySelector('[name=labor_new_total]');"
                    "q.disabled=fx;rt.disabled=fx;t.hidden=!fx;t.disabled=!fx;o.hidden=fx;"
                    "if(fx){q.value='';rt.value='';t.value='';o.value='';}"
                    "else{t.value='';var a=(parseFloat(q.value)||0)*(parseFloat(rt.value)||0);o.value=a?a.toFixed(+r.dataset.dp):'';}")
    # Clicking + Add with the required text field empty flashes it red instead of failing silently.
    _add_validate = ("var q=this.closest('tr').querySelector('.recipe-req');"
                     "if(q&&!q.value.trim()){q.classList.add('field-flash-error');q.focus();"
                     "setTimeout(function(){q.classList.remove('field-flash-error');},1500);"
                     "event.stopImmediatePropagation();event.preventDefault();return false;}")
    labor_add_row = Tr(
        Td(Input(type="text", name="labor_new_op", value="", placeholder=t("inventory.ph_add_operation"), cls="form-input recipe-req", onkeydown=_add_enter)),
        Td(Select(*[Option(lbl, value=val, selected=(val == "hourly")) for val, lbl in _labor_kind_labels().items()],
                  name="labor_new_kind", cls="form-input labor-kind", onchange=_kind_toggle)),
        Td(Input(type="number", name="labor_new_hours", value="", placeholder="0", step="any", min="0", cls="form-input cell--number", oninput=_live_total, onkeydown=_add_enter), cls=num),
        Td(Input(type="number", name="labor_new_rate", value="", placeholder="0", step="any", min="0", cls="form-input cell--number", oninput=_live_total, onkeydown=_add_enter), cls=num),
        # Total: read-only computed preview for rate-based (default Hourly), editable only for Fixed.
        Td(Output("", name="labor_new_total", cls="recipe-amount"),
           Input(type="number", name="labor_new_amount", value="", placeholder="0", step="any", min="0",
                 cls="form-input cell--number", hidden=True, disabled=True, onkeydown=_add_enter), cls=num),
        Td(Button(t("btn.save"), type="button", cls="btn btn--xs btn--secondary recipe-add-btn",
                  hx_post=f"{sec}?action=add_labor", onclick=_add_validate, **_add), cls="cell--actions"),
        # Computed previews use the company's money precision, just like saved totals.
        cls="recipe-add-row", data_dp=currency_dp(currency or "USD"),
    )
    oh_add_row = Tr(
        Td(Input(type="text", name="oh_new_desc", value="", placeholder=t("inventory.ph_add_cost"), cls="form-input recipe-req", onkeydown=_add_enter)),
        Td(Input(type="number", name="oh_new_amount", value="", placeholder="0", step="any", min="0", cls="form-input cell--number", onkeydown=_add_enter), cls=num),
        Td(Button(t("btn.save"), type="button", cls="btn btn--xs btn--secondary recipe-add-btn",
                  hx_post=f"{sec}?action=add_overhead", onclick=_add_validate, **_add), cls="cell--actions"),
        cls="recipe-add-row",
    )
    also_rows = recipe.get("also_produces") or []
    also_add_row = Tr(
        Td(searchable_select("also_new", item_opts, value="", placeholder=t("inventory.scope_all_items"),
                             hx_post=f"{sec}?action=add_also", hx_trigger="change",
                             hx_include="#recipe-form", hx_target="#recipe-section", hx_swap="outerHTML")),
        Td("", cls=num), Td(""), Td("", cls=num), Td("", cls="recipe-amount"),
        Td("", cls="cell--actions"),
        cls="recipe-add-row",
    )
    also_produces = Table(
        Thead(Tr(Th(t("th.sku")), Th(t("th.quantity"), cls=num), Th(t("th.unit")),
                 Th(t("inventory.cost_share"), cls=num),
                 Th(f"{t('inventory.unit_cost')}{cur_label}", cls=num), Th("", cls="cell--actions"))),
        Tbody(*[_also_row(i, x) for i, x in enumerate(also_rows)], also_add_row),
        cls="data-table",
    )
    main_pct = 100 - sum(to_float(x.get("cost_share") or 0) for x in also_rows)

    materials = Table(
        Thead(Tr(Th(t("inventory.th_component_sku")), Th(t("th.quantity"), cls=num), Th(t("th.unit")),
                 Th(f"{t('inventory.unit_cost')}{cur_label}", cls=num), Th(f"{t('th.cost')}{cur_label}", cls=num),
                 Th("", cls="cell--actions"))),
        Tbody(*[_comp_row(i, c) for i, c in enumerate(components)], comp_add_row),
        cls="data-table",
    )
    labor = Table(
        Thead(Tr(Th(t("inventory.th_operation")), Th(t("th.type")), Th(t("th.qty"), cls=num),
                 Th(f"{t('th.rate')}{cur_label}", cls=num), Th(f"{t('th.total')}{cur_label}", cls=num),
                 Th("", cls="cell--actions"))),
        Tbody(*[_labor_row(i, l) for i, l in enumerate(labor_rows)], labor_add_row),
        cls="data-table",
    )
    overhead = Table(
        Thead(Tr(Th(t("th.description")), Th(f"{t('label.amount')}{cur_label}", cls=num), Th("", cls="cell--actions"))),
        Tbody(*[_oh_row(i, o) for i, o in enumerate(overhead_rows)], oh_add_row),
        cls="data-table",
    )

    has_recipe = bool((item.get("recipe") or {}).get("components"))

    # Mark-to-market is automatic: changing a component's cost recosts every item that uses it
    # (see the inventory pricing endpoint + manufacturing set_item_recipe), so there is no
    # manual "re-cost dependents" control here.
    # Under the recipe, top to bottom: product images, then the drop-files area.
    # The item's files have their own tab (GEN-025): one files section per page.
    right_col = [
        _workflow_gallery(entity_id, item),
    ]

    has_rows = bool(components or labor_rows or overhead_rows)

    def _section_total(key: str):
        # An unset total is left off: a bare "--" beside a heading has no label to explain it.
        value = recipe.get(key)
        return None if value in (None, "") else Span(_recipe_money(value, currency), cls="recipe-section-total ml-auto")

    flash_el = Div(flash_msg, cls=f"flash flash--{flash_kind}", role="status") if flash_msg else ""

    # No Save button: every change persists automatically. Clear keeps an inline confirm.
    clear_action = ""
    if has_rows:
        clear_action = Div(
            Button(t("inventory.clear_recipe"), type="button", cls="btn btn--ghost btn--danger",
                   onclick="this.style.display='none';this.nextElementSibling.style.display='inline-flex';"),
            Span(
                Span(t("inventory.clear_all_rows"), cls="confirm-label"),
                Button(t("inventory.yes_clear"), type="button", cls="btn btn--danger btn--xs",
                       hx_post=f"{sec}?action=clear", **_htmx),
                Button(t("btn.cancel"), type="button", cls="btn btn--ghost btn--xs",
                       onclick="var w=this.closest('.clear-confirm');w.style.display='none';w.previousElementSibling.style.display='';"),
                cls="clear-confirm", style="display:none;",
            ),
            cls="clear-recipe-wrap",
        )

    # Per-picker scope state rides in the form so it survives re-renders.
    scope_state = Input(type="hidden", name="show_all_components", value="on") if show_all else ""

    # Auto-save for the one standalone form field (output qty); rows save per-cell.
    _save = {"hx_post": f"/api/items/{entity_id}/recipe-autosave", "hx_trigger": "change",
             "hx_include": "#recipe-form", "hx_swap": "none"}

    return Div(
        Form(
            flash_el,
            scope_state,
            Div(t("inventory.autosave_hint"),
                id="recipe-save-status", cls="recipe-save-status hint"),
            Div(
                Label(t("inventory.output_qty_label"), For="output_qty"),
                Input(type="number", id="output_qty", name="output_qty",
                      value=f"{float(recipe.get('output_qty', 1)):g}", min="0.001", step="any", cls="form-input cell--number", **_save),
                P(t("inventory.unit_cost_formula"), cls="hint"),
                cls="doc-section recipe-block",
            ),
            section_card(t("inventory.materials"), materials, header_extra=_section_total("materials_cost"), body_cls="recipe-block"),
            section_card(t("inventory.labor"), labor, header_extra=_section_total("labor_cost"), body_cls="recipe-block"),
            section_card(t("inventory.also_produces"), also_produces,
                         P(t("inventory.main_share", share=f"{main_pct:g}"), cls="hint"),
                         body_cls="recipe-block"),
            section_card(t("inventory.overhead"), overhead, header_extra=_section_total("overhead_cost"), body_cls="recipe-block"),
            _recipe_cost_card(entity_id, item, currency),
            clear_action,
            id="recipe-form",
        ),
        Div(*right_col, cls="recipe-right"),
        id="recipe-section",
        cls="recipe-grid",
        # Any per-cell or output-qty save fires "recipeSaved"; the whole section re-renders so
        # the per-row costs, the per-section totals and the cost summary all stay consistent.
        hx_get=f"/api/items/{entity_id}/recipe-section",
        hx_trigger="recipeSaved from:body",
        hx_include="#recipe-form",
        hx_swap="outerHTML",
    )


def _production_block(entity_id: str, item: dict, hub: dict, cur: str,
                      flash_msg: str | None = None, flash_kind: str = "success",
                      kept_keys: dict[str, str] | None = None) -> FT:
    """The product Manufacturing-tab production hub: open demand for this product (with coverage) +
    its work orders. Both tables are client-sortable and Excel-filterable with from/to due-date
    filters, and paginate when long. Completed/cancelled work orders are hidden by default via the
    Status filter (re-check them in its funnel to show them) - no separate toggle."""
    from ui.routes.manufacturing import _status_badge as _coverage_badge
    demand = hub.get("demand", []) or []
    runs = hub.get("runs", []) or []
    flash_el = Div(flash_msg, cls=f"flash flash--{flash_kind}", role="status") if flash_msg else ""

    demand_rows = [
        Tr(
            Td(A(d.get("doc_number") or d.get("doc_id"), href=safe_url(doc_href(d.get("doc_id"))), cls="table-link")),
            Td(doc_type_label(d.get("doc_type") or "")),
            Td(d.get("contact_name") or EMPTY),
            Td(f"{float(d.get('quantity', 0)):g}", cls="cell--number"),
            Td(d.get("due") or EMPTY, cls="cell--center"),
            Td(_coverage_badge(d["coverage"]) if d.get("coverage") else EMPTY, cls="cell--center"),
            cls="data-row",
        )
        for d in demand
    ]
    demand_tbl = Div(
        date_range_filter("wo-demand-table", 4, t("field.due_date")) if demand_rows else "",
        Table(
            Thead(Tr(
                sortable_th(t("th.document"), 0), filter_th(t("th.type"), 1, sortable=True),
                filter_th(t("th.customer"), 2, sortable=True), sortable_th(t("th.qty"), 3, right=True),
                sortable_th(t("inventory.th_due"), 4, center=True), filter_th(t("inventory.th_coverage"), 5, sortable=True, center=True),
            )),
            Tbody(*demand_rows) if demand_rows else Tbody(Tr(Td(t("inventory.no_open_demand"), colspan="6", cls="empty-row"))),
            cls="data-table js-table", id="wo-demand-table", **{"data-page-size": "25"},
        ),
        table_pager("wo-demand-table"),
    )

    # Work orders are shown in a table that surfaces the order each one fulfils. The status is a
    # badge (with a tooltip); the lifecycle action is a concise per-row Action dropdown. Transitions
    # have side effects (Complete issues components, receives output and posts a JE).
    def _wo_status_badge(status: str) -> FT:
        from ui.routes.manufacturing import RUN_STATUS_HELP
        s = (status or "planned").lower()
        help_txt = RUN_STATUS_HELP.get(s, "")
        return Span(s.replace("_", " ").title(), cls=f"badge badge--{s.replace('_', '-')}",
                    **({"title": help_txt} if help_txt else {}))

    def _wo_action_select(run: dict) -> FT:
        rid, status = run.get("id"), run.get("status", "planned")
        opts = [Option(t("inventory.wo_action"), value="", disabled=True, selected=True)]
        if status == "planned":
            opts.append(Option(t("btn.start"), value="start"))
        if status == "in_progress":
            opts += [Option(t("inventory.wo_complete"), value="complete"), Option(t("inventory.wo_hold"), value="hold")]
        if status == "on_hold":
            opts.append(Option(t("btn.resume"), value="resume"))
        if status not in ("completed", "cancelled"):
            # Each step of a run can be taken back: its receipts, then the materials it holds.
            opts += [Option(t("inventory.wo_undo_receipt", lot=r.get("sku") or r.get("lot_item_id")),
                            value=f"undo:{r.get('lot_item_id')}") for r in run.get("receipts") or []]
            if any(float(i.get("issued_qty") or 0) > 0 for i in run.get("inputs") or []):
                opts.append(Option(t("inventory.wo_return"), value="return"))
            opts.append(Option(t("btn.cancel"), value="cancel"))
        if status == "completed":
            opts.append(Option(t("btn.reopen"), value="reopen"))
        if len(opts) == 1:  # a cancelled run - no further actions
            return empty_mark()
        return Select(*opts, name="action", cls="wo-action-select", hx_trigger="change",
                      hx_post=f"/api/items/{entity_id}/runs/{rid}/act",
                      hx_target="#production-block", hx_swap="outerHTML", hx_disabled_elt="this",
                      hx_vals=operation_key_vals((kept_keys or {}).get(rid, "")),
                      # The row's extra quantities go with its own choice, never another row's.
                      **({"hx_include": "closest tr"} if status == "in_progress" and run_outputs(run) else {}))

    def _wo_extras(run: dict) -> list:
        """An in-progress run's extras as quantity inputs (prefilled with what is still to come),
        sent with its own row's Complete; a completed run's extras as received."""
        rid, status = run.get("id"), run.get("status")
        if status == "in_progress":
            return [Label(x.get("sku") or x["item_id"],
                          Input(type="number", name=f"{_EXTRA_FIELD}{x['item_id']}", min="0", step="any",
                                value=f"{extra_to_receive(run, x['item_id']):g}", cls="form-input cell--number wo-extra-qty"),
                          cls="wo-extra")
                    for x in run_outputs(run)]
        if status == "completed":
            return [Span(f"{o.get('sku') or o['item_id']} {float(o.get('quantity') or 0):g}", cls="wo-extra hint")
                    for o in run.get("actual_outputs") or [] if o.get("item_id")]
        return []

    def _wo_source_cell(run: dict) -> FT:
        src_id, src_no = run.get("source_doc_id"), run.get("source_doc_number")
        if src_id and src_no:
            return A(src_no, href=safe_url(doc_href(src_id)), cls="table-link")
        return Span(t("inventory.to_stock"), cls="hint")  # no linked order = made to stock

    def _wo_row(run: dict) -> FT:
        rid, status = run.get("id"), run.get("status", "planned")
        qty = float((run.get("expected_outputs") or [{}])[0].get("quantity", 0))
        return Tr(
            Td(run_reference(rid), cls="wo-ref"),
            Td(_wo_source_cell(run)),
            Td(run.get("source_contact_name") or EMPTY),
            Td(f"{qty:g}", cls="cell--number"),
            Td(run.get("source_due") or (run.get("created_at") or "")[:10] or EMPTY, cls="cell--center"),
            Td(_wo_status_badge(status),
               # A run whose materials' value its history cannot prove moves nothing until reconciled.
               A(t("inventory.wo_needs_reconciling"), href=f"/manufacturing/runs/{rid}/reconcile",
                 cls="table-link ml-sm") if run.get("wip_unresolved") else ""),
            Td(*_wo_extras(run), _wo_action_select(run), cls="cell--actions"),
            cls="data-row" + (" data-row--inactive" if status == "cancelled" else ""),
        )

    runs_view = (Div(
        date_range_filter("wo-orders-table", 4, t("field.due_date")),
        Table(
            Thead(Tr(
                sortable_th(t("inventory.th_work_order"), 0), filter_th(t("inventory.th_source_order"), 1, sortable=True),
                filter_th(t("th.customer"), 2, sortable=True), sortable_th(t("th.qty"), 3, right=True),
                sortable_th(t("inventory.th_due"), 4, center=True),
                filter_th(t("th.status"), 5, sortable=True, default_exclude=["Completed", "Cancelled"]),
                Th("", cls="cell--actions"),
            )),
            Tbody(*[_wo_row(r) for r in runs]),
            cls="data-table js-table", id="wo-orders-table", **{"data-page-size": "25"},
        ),
        table_pager("wo-orders-table"),
    ) if runs else P(t("inventory.no_work_orders"), cls="empty-state"))

    return Div(
        flash_el,
        Div(section_header(t("inventory.open_demand"), icon_name="clipboard-list"),
            P(t("inventory.open_demand_hint"), cls="hint"),
            demand_tbl, cls="doc-section recipe-block"),
        Div(
            section_header(t("inventory.work_orders_title"), icon_name="factory"),
            P(t("inventory.work_orders_hint"), cls="hint"),
            runs_view, cls="doc-section recipe-block"),
        Script(COLUMN_FILTER_JS),
        Script(ENHANCED_TABLE_JS),
        # Re-seed the Status default-exclude (hide Completed/Cancelled) on every (re)render — runs
        # on the initial lazy load and after each Action-dropdown swap.
        Script("window.celerpRefreshFilters&&window.celerpRefreshFilters(document.getElementById('production-block'));"),
        id="production-block",
    )


# INV-013 (option A): the item types a recipe or a production run can be about.
_MANUFACTURED_TYPES = frozenset({"stocked", "component"})


def _manufacturing_applies(item: dict, manufacturing_on: bool) -> bool:
    """Whether the item's Manufacturing tab is shown: only while the module is on, and only for a
    stock item that has a recipe (what a production run makes) or a component. A plain stock
    item starts a recipe from Add recipe instead; nothing new is stored on the item."""
    kind = item.get("inventory_type") or "stocked"
    if not manufacturing_on or kind not in _MANUFACTURED_TYPES:
        return False
    recipe = item.get("recipe") or {}
    return kind == "component" or any(recipe.get(k) for k in ("components", "labor", "overhead"))


def _item_detail_tabs(
    entity_id: str,
    item: dict,
    detail_fields: list[dict],
    pricing_fields: list[dict],
    ledger: list[dict],
    currency: str | None,
    active_tab: str,
    category_names: dict,
    price_lists: list[dict] | None = None,
    cell_renderers: dict | None = None,
    base_price_list: str = "",
    role: str = "owner",
    settings: dict | None = None,
    connected_connectors: set[str] | None = None,
    *,
    deleted_parents: dict[str, dict] | None = None,
    manufacturing: bool,
) -> FT:
    """The item's sections in the shared tab and list views (GEN-025): Details, Pricing,
    Manufacturing (only where it applies: _manufacturing_applies), Files and History. Every section is in the
    page; ``active_tab`` (an old ?tab= link) opens its tab first."""
    if price_lists:
        # _pricing_form owns its own Cost / Sell-prices grid; no single-column wrapper.
        pricing = _pricing_form(entity_id, item, price_lists, currency, pricing_fields, base_price_list,
                                role=role, settings=settings, connected_connectors=connected_connectors)
    else:
        pricing = Div(
            _detail_table(entity_id, item, pricing_fields, title=t("page.pricing"), currency=currency),
            cls="detail-grid detail-grid--single",
        )
    # Lazy-loaded sections. recipe-section holds the recipe and cost summary, then the image
    # gallery. The workflow renders below them, then the production hub (demand + runs).
    production = (
        Div(
            P(t("inventory.loading"), cls="hint"),
            hx_get=f"/api/items/{entity_id}/recipe-section",
            hx_trigger="load", hx_swap="outerHTML", id="recipe-section",
        ),
        Div(
            P(t("inventory.loading"), cls="hint"),
            hx_get=f"/api/items/{entity_id}/workflow-section",
            hx_trigger="load", hx_swap="outerHTML", id="workflow-section",
        ),
        Div(
            hx_get=f"/api/items/{entity_id}/production-block",
            hx_trigger="load", hx_swap="outerHTML", id="production-block",
        ),
    ) if manufacturing else ()
    activity = Div(
        _undo_merge_block(entity_id, ledger),
        _ledger_table(ledger, entity_id=entity_id, currency=currency, category_names=category_names,
                      deleted=deleted_parents, docs_on=can_open({"settings": settings}, "celerp-docs")),
        cls="detail-grid detail-grid--single",
    )
    # Details: core fields left, attributes right.
    left = [f for f in detail_fields if f.get("key") in _ITEM_CORE_KEYS]
    right = [f for f in detail_fields if f.get("key") not in _ITEM_CORE_KEYS]
    details = (
        Div(
            _detail_table(entity_id, item, left, title=t("inventory.core_details"), currency=currency, cell_renderers=cell_renderers),
            Div(
                _detail_table(entity_id, item, right, title=t("inventory.attributes"), currency=currency),
                id="item-attributes-section",
            ) if right else Div(id="item-attributes-section"),
            cls="detail-grid",
        ),
    )
    return detail_views([
        ("details", t("th.details"), None, details),
        ("pricing", t("page.pricing"), None, (pricing,)),
        ("manufacturing", t("nav.manufacturing"), None, production),
        ("files", t("label.files"), len(item.get("files") or item.get("attachments") or []),
         (_item_files_section(entity_id, item, show_preview=True),)),
        ("activity", t("inventory.breadcrumb_history"), None, (activity,)),
    ], label=t("page.item_detail"), initial=active_tab)


def _readonly_price_cells(conventional_key: str, price_val, qty: float,
                          has_qty: bool, oob: bool = False, currency: str | None = None):
    """The unit/total value spans of a read-only pricing row.

    Shared by the pricing form render and the price-save response: after a base
    price saves, the same spans return as out-of-band swaps so derived rows update
    immediately without re-rendering the form or moving the user's focus."""
    unit_val = fmt_rate(price_val, currency) if price_val else ""
    total_val = fmt_money(to_decimal(price_val) * to_decimal(qty), currency) if price_val and has_qty else ""
    oob_kw = {"hx_swap_oob": "true"} if oob else {}
    unit = Span(unit_val or EMPTY, cls="form-input form-input--readonly",
                id=f"derived_unit_{conventional_key}", **oob_kw)
    total = Span(total_val or EMPTY, cls="form-input form-input--readonly",
                 id=f"derived_total_{conventional_key}", **oob_kw)
    return unit, total


def _with_draft_cost_list(price_lists: list[dict], item: dict, company_settings: dict, role: str) -> list[dict]:
    """Re-add the cost price-list definition for a draft this caller can author. /me/price-lists
    strips cost lists for a role without view_inventory_costs, but a draft's creator
    (edit_inventory) still authors its cost - including entering one for the first time, before
    any cost_price/cost_total key exists on the item - so this checks the same edit_inventory
    permission the write path checks, not whether a value happens to be present already. The real
    name is taken from company config so a renamed cost list keeps its label. No-op for committed
    items, for a caller without edit_inventory, or when the cost list is already present."""
    if str(item.get("status") or "").lower() != "draft":
        return price_lists
    if not role_has_permission(company_settings, role, "edit_inventory"):
        return price_lists
    if any(is_cost_list_name(pl.get("name", "")) for pl in price_lists):
        return price_lists
    cost_defs = [pl for pl in price_lists_in(company_settings) if is_cost_list_name(pl.get("name", ""))]
    return price_lists + cost_defs if cost_defs else price_lists


def _with_draft_cost_schema(schema: list[dict], item: dict, company_settings: dict, role: str) -> list[dict]:
    """Re-add the cost schema columns for a draft this caller can author. /me/item-schema strips
    cost_price/cost_price_total for a role without view_inventory_costs, and it is company-scoped,
    so it cannot make the draft exception _with_draft_cost_list makes for the price-list
    definition. Without the schema column _pricing_form marks the cost row read-only (its editable
    flag is schema-driven), so a draft's cost input would be uneditable even though the write
    guard allows an edit_inventory caller to set it - including entering a first value, before any
    cost_price/cost_total key exists on the item. Re-inject the columns, editable, from company
    config - the same source and permission test as its sibling, so the card and its editable
    input always agree. No-op for a committed item, a caller without edit_inventory, or when the
    columns are already present."""
    if str(item.get("status") or "").lower() != "draft":
        return schema
    if not role_has_permission(company_settings, role, "edit_inventory"):
        return schema
    if any(f.get("key") in COST_SCHEMA_KEYS for f in schema):
        return schema
    return schema + cost_columns(price_lists_in(company_settings))


def _pricing_form(entity_id: str, item: dict, price_lists: list[dict], currency: str | None,
                  pricing_fields: list[dict] | None = None, base_price_list: str = "",
                  role: str = "owner", settings: dict | None = None,
                  connected_connectors: set[str] | None = None) -> FT:
    """Pricing tab: Cost on the left, Sell prices on the right. Every field saves automatically.

    Each input autosaves on change (no Save button), consistent with the rest of the system.
    For a manufactured item the cost is rolled from the recipe and shown read-only here — it is
    edited on the Manufacturing tab — so the single source of truth stays the recipe.
    Derived price lists render read-only the same way: their values are computed from the base
    price list, and the schema (config-driven) marks their columns non-editable for every role.

    Modules add per-row actions through the pricing_action slot. A card gains an Actions
    column only when one of its rows shows an action, so without one the tab is unchanged.
    """
    qty = float(item.get("quantity") or 0)
    sell_by = str(item.get("sell_by") or "unit")
    has_qty = qty > 0
    cur_sym = currency_symbol(currency)
    has_recipe = bool((item.get("recipe") or {}).get("components"))

    cdp, rdp = currency_dp(currency or "USD"), rate_dp(currency or "USD")

    unit_hdr = t("inventory.pricing_unit_hdr", sym=cur_sym, sell_by=sell_by) if cur_sym else t("inventory.pricing_unit_hdr_nosym", sell_by=sell_by)
    total_hdr = t("inventory.pricing_total_hdr", qty=f"{qty:g}", sell_by=sell_by) if has_qty else t("inventory.pricing_total_hdr_nostock")

    def price_headers() -> list[FT]:
        """The price list, then its unit and total figures, each over its own right-aligned column."""
        return [Th(t("th.price_list")), Th(unit_hdr, cls="cell--right"), Th(total_hdr, cls="cell--right")]

    def _cur(v):
        if getattr(v, "tag", "") == "span":
            return v
        return Div(Span(cur_sym, cls="input-prefix") if cur_sym else "", v, cls="input-with-prefix")

    # Schema editability is config-driven: derived lists' price columns are marked
    # non-editable by the effective field schema for every role.
    schema_editable = {f.get("key") for f in (pricing_fields or []) if f.get("editable")}
    pricing_actions = visible_slot_contributions("pricing_action", settings or {}, role, connected_connectors)

    def _row_actions(pl: dict, editable: bool) -> list[FT]:
        pl_name = pl.get("name", "")
        traits = {
            "editable" if editable else "readonly",
            "cost" if is_cost_list_name(pl_name) else "sell",
            "derived" if is_derived(pl) else "manual",
        }
        return [
            _slot_action_link(action, entity_id=entity_id, price_list=pl_name, field_name=price_key(pl_name))
            for action in pricing_actions if set(action.get("show_on") or ()) <= traits
        ]

    def _row(pl: dict, editable: bool) -> tuple[FT, list[FT]]:
        """The row's value cells and the module actions it shows."""
        pl_name = pl.get("name", "")
        conventional_key = price_key(pl_name)
        editable = editable and (not pricing_fields or conventional_key in schema_editable)
        actions = _row_actions(pl, editable)
        price_val = resolve_price(item, pl_name)
        if conventional_key == "cost_price":
            # The cost doors open on the text a save is read against (_cost_door_text).
            unit_val, total_val = (_cost_door_text(item, currency, per_unit) for per_unit in (True, False))
        else:
            unit_val = input_rate(price_val, currency) if price_val else ""
            total_val = input_money(to_decimal(price_val) * to_decimal(qty), currency) if price_val and has_qty else ""
        if not editable:
            # Read-only display: recipe-managed cost (edited on the Manufacturing tab)
            # or a derived price list (computed from the base price list). The value spans
            # carry ids so a base-price save can refresh them out-of-band.
            unit_span, total_span = _readonly_price_cells(conventional_key, price_val, qty, has_qty, currency=currency)
            return (
                Td(pl_name, cls="detail-label"),
                Td(_cur(unit_span), cls="cell--right"),
                Td(_cur(total_span) if has_qty else empty_mark(), cls="cell--right"),
            ), actions
        unit_id = f"unit_{conventional_key}"
        total_id = f"total_{conventional_key}"
        # Enter commits by blurring (which fires `change` → the autosave below), matching the
        # rest of the system where Enter always commits an inline edit.
        enter_commits = "if(event.key==='Enter'){event.preventDefault();this.blur();}"
        # Autosave on change (blur/Enter); the linked total mirrors the unit live via oninput.
        _save = {"hx_post": f"/api/items/{entity_id}/price", "hx_trigger": "change",
                 "hx_include": "this", "hx_swap": "none"}
        is_cost = conventional_key == "cost_price"
        unit_input = Input(type="number", name=conventional_key, id=unit_id, value=unit_val,
                           step="any", min="0", placeholder="--", cls="form-input",
                           oninput=call('syncPricingTotal', str(unit_id), str(total_id), qty, cdp),
                           onkeydown=enter_commits,
                           **{**_save, **({"hx_include": f"this, #{_PRICING_OPENED[True]}, #{_PRICING_OPENED_VERSION}"}
                                          if is_cost else {})})
        if is_cost:
            # The cost total saves as the total typed (the lot's whole value), not as a unit
            # rounded from it; a lot whose goods cost is unknown shows the value it carries.
            # Each input sends back the text it opened with beside what was typed.
            total_save = {"name": f"{conventional_key}_total", **_save,
                          "hx_include": f"this, #{_PRICING_OPENED[False]}, #{_PRICING_OPENED_VERSION}"}
            carried = (*(() if goods_cost_known(item) or item.get("cost_total") is None
                         else _cost_total_view(item, currency, review_link=True)),
                       *_pricing_cost_opened(item, currency))
        else:
            # Editing the total back-fills the unit, then re-fires its autosave.
            total_save = {"onchange": f"document.getElementById('{unit_id}').dispatchEvent(new Event('change'))"}
            carried = ()
        total_input = Input(type="number", id=total_id, value=total_val, step="any", min="0",
                            placeholder="--", cls="form-input", disabled=not has_qty,
                            oninput=call('syncPricingUnit', str(unit_id), str(total_id), qty, cdp, rdp),
                            onkeydown=enter_commits, **total_save)
        return (Td(pl_name, cls="detail-label"), Td(_cur(unit_input), cls="cell--right"), Td(_cur(total_input), *carried, cls="cell--right")), actions

    def _card(title: str, lists: list[dict], editable: bool, note: str | None = None) -> FT:
        rows = [_row(pl, editable) for pl in lists]
        with_actions = any(actions for _, actions in rows)
        headers = price_headers()
        if with_actions:
            headers.append(Th(t("th.actions")))
            body = [Tr(*cells, Td(*actions)) for cells, actions in rows]
        else:
            body = [Tr(*cells) for cells, _ in rows]
        return section_card(
            title,
            Table(Thead(Tr(*headers)), Tbody(*body), cls="detail-table doc-card-table"),
            P(note, cls="empty-state-msg") if note else "",
            icon_name="credit-card",
        )

    cost_lists = [pl for pl in price_lists if is_cost_list_name(pl.get("name", ""))]
    sell_lists = [pl for pl in price_lists if not is_cost_list_name(pl.get("name", ""))]

    cards = []
    if cost_lists:
        note = t("inventory.cost_rollup_note") if has_recipe else None
        cards.append(_card(t("th.cost"), cost_lists, editable=not has_recipe, note=note))
    if sell_lists:
        derived_lists = [pl for pl in sell_lists if is_derived(pl)]
        if derived_lists:
            base_label = price_list_label(base_price_list) if base_price_list else t("inventory.the_base_price_list")
            sentences = []
            for pl in derived_lists:
                s = t("inventory.derived_price_sentence", name=price_list_label(pl.get('name', '')), base=base_label, mult=f"{float(pl['multiplier']):g}")
                if pl.get("rounding") is not None:
                    s += t("inventory.rounded_to_nearest", value=f"{to_float(pl['rounding']):g}")
                sentences.append(s)
            note = ". ".join(sentences) + t("inventory.derived_prices_suffix")
        elif pricing_fields and any(price_key(pl.get("name", "")) not in schema_editable for pl in sell_lists):
            # Factors are manager-only, but a read-only sell row still gets an explanation.
            note = t("inventory.computed_from_base")
        else:
            note = None
        cards.append(_card(t("inventory.card_sell_prices"), sell_lists, editable=True, note=note))

    if str(item.get("status") or "").lower() == "sold" and item.get("sold_price") is not None:
        sold_val = to_decimal(item["sold_price"], tolerant=True)
        unit_span, total_span = _readonly_price_cells("sold_price", sold_val, qty, has_qty, currency=currency)
        cards.append(section_card(
            t("inventory.card_sold_price"),
            Table(Thead(Tr(*price_headers())),
                  Tbody(Tr(Td(t("chip.sold"), cls="detail-label"), Td(_cur(unit_span), cls="cell--right"),
                           Td(_cur(total_span) if has_qty else empty_mark(), cls="cell--right"))),
                  cls="detail-table doc-card-table"),
            icon_name="credit-card",
        ))

    return Div(
        Script("""
function roundTo(x, d) { var f = Math.pow(10, d); return Math.round((x + Number.EPSILON) * f) / f; }
function syncPricingTotal(unitId, totalId, qty, cdp) {
  var u = parseFloat(document.getElementById(unitId).value);
  var tEl = document.getElementById(totalId);
  if (tEl) tEl.value = (isNaN(u) || !qty) ? '' : (u * qty).toFixed(cdp);
}
function syncPricingUnit(unitId, totalId, qty, cdp, rdp) {
  if (!qty) return;
  var total = parseFloat(document.getElementById(totalId).value);
  var uEl = document.getElementById(unitId);
  if (isNaN(total)) { uEl.value = ''; return; }
  // Fewest decimals (cdp..rdp) where unit*qty still rounds to the entered total - mirrors the
  // server's unit_price_from_total so the saved unit price actually matches the total entered.
  var target = roundTo(total, cdp), out = null;
  for (var d = cdp; d <= rdp; d++) {
    var cand = roundTo(total / qty, d);
    if (roundTo(cand * qty, cdp) === target) { out = cand.toFixed(d); break; }
  }
  if (out === null) out = (total / qty).toFixed(rdp);
  if (out.indexOf('.') >= 0) { out = out.replace(/0+$/, ''); if (out.charAt(out.length - 1) === '.') out = out.slice(0, -1); }
  uEl.value = out;
}
"""),
        Div(t("inventory.prices_autosave"), id="pricing-save-status", cls="recipe-save-status hint"),
        Div(*cards, cls="pricing-grid"),
        cls="pricing-tab",
    )


def _detail_table(entity_id: str, item: dict, fields: list[dict], title: str | None = None, currency: str | None = None, cell_renderers: dict | None = None) -> FT:
    if not fields:
        return ""
    if title is None:
        title = t("th.details")
    from ui.components.table import display_cell
    def _row(f):
        key = f.get("key", "")
        if cell_renderers and key in cell_renderers:
            cell = cell_renderers[key](entity_id, item)
        else:
            cell = display_cell(
                entity_id=entity_id,
                field=key,
                value=item.get(key, ""),
                cell_type=f.get("type", "text"),
                options=f.get("options"),
                editable=f.get("editable", True),
                currency=currency,
                label_map=_inventory_type_labels() if key == "inventory_type" else None,
                domain="item_status",
            )
        return Tr(
            Td(field_label(f), (info_tip(t(f["tooltip_key"]), glyph="?") if f.get("tooltip_key") else ""),
               P(f["help_text"], cls="form-hint") if f.get("help_text") else None, cls="detail-label"),
            cell,
        )
    rows = [_row(f) for f in fields]
    filled = [row for row in rows if not shows_empty(row.children[1])]
    empty = [row for row in rows if shows_empty(row.children[1])]

    def table(some: list) -> FT:
        return Table(Tbody(*some), cls="detail-table doc-card-table")

    # Fields with nothing in them fold away behind one line; a draft is still being filled in.
    return section_card(
        title,
        table(filled) if filled else "",
        Details(Summary(t("inventory.empty_fields", n=len(empty)), cls="empty-fields-toggle"), table(empty),
                cls="empty-fields", open=is_draft(item) or None) if empty else "",
        icon_name="package", collapsible=True, open=True,
    )


def _item_summary_strip(entity_id: str, item: dict, price_lists: list[dict] | None, currency: str | None,
                        category_names: dict) -> FT:
    """The six facts an item is looked up for, under its title. A role that may not see costs
    reads the reorder point in the cost's place. A saved field on the page loads them again."""
    from ui.components.activity import fmt_qty

    def fact(label: str, value, key: bool = False) -> FT:
        return Div(Div(label, cls="meta-label"), Div(not_set_mark() if value in (None, "") else value, cls="meta-value"),
                   cls="doc-summary-fact" + (" doc-summary-fact--key" if key else ""))

    def unit_price(name: str):
        price = stored_price(item, name)
        return None if price is None else fmt_rate(price, currency)

    def measure(value):
        return None if value in (None, "") else f"{fmt_qty(value)} {display_unit(item.get('sell_by') or '')}".strip()

    names = [pl.get("name", "") for pl in price_lists or []]
    cost = next((n for n in names if is_cost_list_name(n)), None)
    sell = next((n for n in names if not is_cost_list_name(n)), None)
    category = item.get("category") or ""
    facts = [
        fact(t("field.label.quantity"), measure(item.get("quantity"))),
        fact(t("label.location"), item.get("location_name")),
        fact(t("field.label.category"), category_labels(category_names).get(category, category)),
        fact(t("th.type"), display_enum(item.get("inventory_type") or "stocked", "inventory_type")),
        fact(price_list_label(cost), unit_price(cost)) if cost else fact(t("field.label.reorder_point"), measure(item.get("reorder_point"))),
        *([fact(price_list_label(sell), unit_price(sell), key=True)] if sell else []),
    ]
    return Div(
        *facts,
        id="item-summary", cls="doc-summary-strip", **even_rows(len(facts)),
        hx_get=f"/api/items/{quote(entity_id, safe='')}/summary-strip", hx_swap="outerHTML",
        hx_trigger="htmx:afterRequest[detail.successful&&detail.requestConfig.verb!='get'] from:body delay:150ms",
    )


def _merge_reclass_sentence(disclosure: dict | None, *, done: bool = False) -> str:
    """The merge's inventory reclassification in words: how much moves from which
    inventory account into the surviving one. A role that cannot see cost is told the
    accounts without the amounts. Empty when the merge moves nothing."""
    if not disclosure:
        return ""
    moves = disclosure["moves"]
    to = disclosure["destination_name"]
    tense = "done" if done else "pending"
    if any(m["amount"] is None for m in moves):
        return t(f"inv.merge_reclass_accounts_{tense}", accounts=", ".join(m["name"] for m in moves), to=to)
    parts = ", ".join(t("inv.merge_reclass_move", amount=fmt_money(m["amount"], disclosure["currency"]),
                        account=m["name"]) for m in moves)
    return t(f"inv.merge_reclass_{tense}", moves=parts, to=to)


def _merge_result_sentence(result: dict, labels: dict, currency: str) -> str:
    """What the merged item will carry, in words: its unit price on each list the role may
    see ("--" where it will have none), and for a role that may see cost its value and unit
    cost, saying so when its goods cost is unknown."""
    def money(v) -> str:
        return "--" if v is None else fmt_money(v, currency)
    prices = ", ".join(f"{labels.get(k, k)} {money(v)}" for k, v in result.items()
                       if k not in ("cost_total", "cost_price", "goods_cost_known"))
    parts = [t("inv.merge_result_prices", prices=prices)] if prices else []
    if "goods_cost_known" in result:
        value = money(result.get("cost_total"))
        if not result["goods_cost_known"] and result.get("cost_total") is not None:
            value = f"{value} ({t('inventory.goods_cost_unknown')})"
        parts.append(t("inv.merge_result_cost", value=value, unit_cost=money(result.get("cost_price"))))
    return " ".join(parts)


def _undo_merge_block(entity_id: str, ledger: list[dict]) -> FT | str:
    """Undo for a merge result, offered while the merge is still the item's latest event
    (the API explains any other reason it cannot be undone)."""
    if not ledger or ledger[0].get("event_type") != "item.merged":
        return ""
    return Div(
        Button(t("inv.undo_merge"), type="button", cls="btn btn--secondary btn--sm",
               hx_post=f"/api/items/{entity_id}/undo-merge", hx_target="#merge-undo", hx_swap="outerHTML",
               hx_confirm=t("inv.undo_merge_confirm")),
        id="merge-undo", style="margin-bottom:0.75rem",
    )


def _ledger_table(ledger: list[dict], entity_id: str | None = None, currency: str | None = None,
                  category_names: dict | None = None, deleted: dict[str, dict] | None = None,
                  docs_on: bool = False) -> FT:
    from ui.components.activity import history_table
    history_url = f"/inventory/{entity_id}/history" if entity_id else None
    return history_table(ledger, max_display=10, currency=currency,
                         category_names=category_names, history_url=history_url, deleted=deleted,
                         docs_on=docs_on, empty_msg=t("activity.empty"))


# ---------------------------------------------------------------------------
# CSV import helpers
# ---------------------------------------------------------------------------

from ui.routes.csv_import import (
    CsvImportSpec,
    discard_import_csv,
    _rows_to_csv,
    stash_import_csv,
    load_import_draft,
    save_import_draft,
    apply_column_mapping,
    form_mapping,
    apply_fixes_to_rows as _apply_fixes,
    column_mapping_form,
    import_abort_panel,
    import_page_header,
    import_result_panel,
    plan_error_report_response,
    plan_review_panel,
    stage_tabular_upload,
    upload_form as _csv_upload_form,
    validate_column_mapping,
)

def _import_operation_key(rows: list[dict], upsert: bool) -> str:
    """One idempotency key for a whole browser import: same rows and choice, same key.

    The server folds the row decisions into the operation it derives from this key."""
    fingerprint = hashlib.sha256(
        json.dumps({"upsert": upsert, "rows": rows}, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return f"ui-import:{fingerprint}"


def _item_import_api_error(e: APIError):
    if e.status == 401:
        return import_abort_panel(
            message=t("error.session_expired"),
            import_more_href="/login",
            back_href="/inventory",
            has_mapping=True,
        )
    return import_abort_panel(
        message=t("inventory.import_failed", detail=e.detail),
        import_more_href="/inventory/import",
        back_href="/inventory",
        has_mapping=True,
    )


def _draft_rows(loaded: tuple[str, dict, int]) -> tuple[list[dict], list[str], dict, int]:
    csv_text, draft, revision = loaded
    reader = csv.DictReader(io.StringIO(csv_text))
    rows = list(reader)
    return rows, list(reader.fieldnames or []), draft, revision


async def _item_import_plan(token: str, rows: list[dict], draft: dict) -> dict:
    upsert = bool(draft.get("upsert"))
    decisions = dict(draft.get("decisions") or {})
    return await api.plan_import_rows(
        token, rows, upsert=upsert, decisions=decisions,
        idempotency_key=_import_operation_key(rows, upsert),
    )


# The operational columns every review shows, whatever else the file carries.
_REVIEW_COL_KEYS = {
    "name": "field.name",
    "sku": "field.sku",
    "quantity": "field.quantity",
    "qty": "th.qty",
    "sell_by": "th.unit",
    "cost_price": "label.cost_price",
}


async def _item_import_review(token: str, csv_ref: str, *, notice: str = ""):
    """The server's plan of the saved draft, rendered as the review."""
    loaded = await load_import_draft(token, csv_ref)
    if loaded is None:
        return _import_upload_form(error=t("inventory.csv_expired"))
    rows, cols, draft, revision = _draft_rows(loaded)
    try:
        plan = await _item_import_plan(token, rows, draft)
        price_lists = await api.get_price_lists(token)
    except APIError as e:
        return _item_import_api_error(e)
    col_labels = {
        **_import_field_labels(price_lists),
        **{k: t(v) for k, v in _REVIEW_COL_KEYS.items()},
        "cost_price_total": t("inventory.import_col_total", name=t("label.cost_price")),
        **_import_price_col_labels(price_lists),
    }
    return plan_review_panel(
        rows=rows,
        cols=cols,
        col_labels=col_labels,
        csv_ref=csv_ref,
        revision=revision,
        upsert=bool(draft.get("upsert")),
        upsert_label=t("inventory.upsert_sku_barcode"),
        plan=plan,
        review_action="/inventory/import/review",
        confirm_action="/inventory/import/confirm",
        error_report_action="/inventory/import/errors",
        cancel_action="/inventory/import/cancel",
        upload_href="/inventory/import",
        notice=notice,
        extra=Div(_import_category_warnings(plan.get("category_warnings") or [], csv_ref, revision),
                  _import_cost_changes(plan.get("cost_changes") or [])),
    )


def _import_category_warnings(warnings: list[dict], csv_ref: str, revision: int) -> FT | str:
    """The plan's category warnings (INV-014), above the rows. They never block the import; a
    category that differs only by case from another offers one click to use the one to keep."""
    if not warnings:
        return ""

    def rows(w: dict) -> str:
        return ", ".join(str(n) for n in w.get("rows") or [])

    items = []
    for w in warnings:
        if w.get("code") == "category_case":
            items.append(Li(
                t("inventory.import_category_case", category=w["category"], use=w["use"], rows=rows(w)), " ",
                Form(Input(type="hidden", name="csv_ref", value=csv_ref),
                     Input(type="hidden", name="revision", value=str(revision)),
                     Input(type="hidden", name="category", value=w["category"]),
                     Input(type="hidden", name="use", value=w["use"]),
                     Button(t("inventory.import_use_category", category=w["use"]), type="submit",
                            cls="btn btn--secondary btn--sm", hx_disabled_elt="this"),
                     hx_post="/inventory/import/use-category", hx_target="#import-preview", hx_swap="outerHTML",
                     cls="d-inline")))
        elif w.get("code") == "category_no_schema":
            items.append(Li(t("inventory.import_category_no_schema", category=w["category"], rows=rows(w))))
    return Div(P(t("inventory.import_category_warnings"), cls="hint"), Ul(*items),
               cls="import-category-warnings flash flash--warning", role="status")


def _import_cost_changes(changes: list[dict]) -> FT | str:
    """Every lot whose cost the file changes, with its value now and after, listed before
    the import is confirmed: a spreadsheet can round a cost it saves back."""
    if not changes:
        return ""
    return Div(
        P(t("inventory.import_cost_changes", count=len(changes)), cls="hint"),
        Ul(*[Li(t("inventory.import_cost_change", row=c["row"], sku=c["sku"], old=c["old"] or "--", new=c["new"]))
             for c in changes]),
        cls="import-cost-changes",
    )


# The dynamic item import spec (with the company's price columns) is built by
# celerp_inventory.services.build_item_import_spec, the single source shared with
# the agent preview/commit routes. This default spec (the three built-in price
# lists) drives the upload form and template before a company's lists are known.
_IMPORT_SPEC = build_item_import_spec(PRICE_LISTS_FALLBACK)


def _build_import_spec(price_lists: list[dict]) -> CsvImportSpec:
    """Build the item import spec with dynamic price columns from company price lists."""
    return build_item_import_spec(price_lists)


def _import_field_labels(price_lists: list[dict], cat_schemas: dict | None = None) -> dict[str, str]:
    """Every item import target in the reader's language: built-in fields by their
    translated label, the company's price columns, and category fields by the label
    their category gives them. Built-in fields win over a category field of the same key."""
    labels: dict[str, str] = {}
    for fields in (cat_schemas or {}).values():
        for field in fields if isinstance(fields, list) else []:
            if field.get("key") and field["key"] not in labels:
                labels[field["key"]] = field_label(field)
    labels.update({key: t(label_key) for key, label_key in builtin_label_keys().items()})
    labels.update(_import_price_col_labels(price_lists))
    return labels


def _import_price_col_labels(price_lists: list[dict]) -> dict[str, str]:
    """Human-readable labels for price columns in the import mapping UI."""
    labels: dict[str, str] = {}
    for pl in importable_price_lists(price_lists):
        name = pl.get("name", "")
        key = price_key(name)
        labels[key] = t("inventory.import_col_unit_price", name=name)
        labels[f"{key}_total"] = t("inventory.import_col_total", name=name)
    return labels


def _import_page_header() -> FT:
    return import_page_header(t("page.import_inventory"), "/inventory")


def _import_upload_form(error: str | None = None) -> FT:
    return _csv_upload_form(
        cols=_IMPORT_SPEC.cols,
        template_href="/inventory/import/template",
        preview_action="/inventory/import/preview",
        error=error,
        has_mapping=True,
    )


def _effective_schema(
    global_schema: list[dict],
    cat_schemas: dict[str, list[dict]],
    active_cat: str,
) -> list[dict]:
    """Merge global schema with category-specific fields.

    For "All" view (active_cat=""): include union of all category fields,
    appended after global fields.
    For a specific category: include only that category's fields appended.
    Hidden-by-default attribute columns (show_in_table=False at category level)
    are still included in the schema so they appear in the column manager.
    """
    global_keys = {f["key"] for f in global_schema}

    if active_cat:
        cat_fields = cat_schemas.get(active_cat) or []
        # An old preset field, now named by its core field, keeps the category's column.
        shown = {f["key"]: f.get("show_in_table", True) for f in cat_fields if f["key"] in LEGACY_CORE_KEYS}
        global_schema = [{**f, "show_in_table": shown[f["key"]]} if f["key"] in shown else f for f in global_schema]
        extra = [f for f in cat_fields if f["key"] not in global_keys]
    else:
        # Union of all category schemas, deduped by key
        seen: set[str] = set(global_keys)
        extra = []
        for fields in cat_schemas.values():
            for f in fields:
                if f["key"] not in seen:
                    extra.append(f)
                    seen.add(f["key"])

    # Category fields default show_in_table=True for their own category,
    # but False for "All" view (too noisy across mixed categories)
    if not active_cat:
        extra = [{**f, "show_in_table": False} for f in extra]

    return global_schema + extra


def _resolve_visible_cols(
    eff_schema: list[dict],
    col_prefs: dict,
    url_cols: list[str],
) -> list[str]:
    """Determine visible column list for the current view.

    Priority: URL ?cols= override > the user's saved inventory column setup (its order, then
    each column it does not name in schema order, shown unless it hides them) > schema defaults.

    Virtual columns (e.g. cost_price_total) are always injected immediately after
    their ``paired_with`` column when that column is visible.
    """
    if url_cols:
        base = url_cols
    else:
        layout = col_prefs.get("inventory") or {}
        vis, order = layout.get("vis") or {}, layout.get("order") or []
        schema_keys = [f["key"] for f in eff_schema]
        default = {f["key"]: f.get("show_in_table", True) for f in eff_schema}
        ordered = [k for k in order if k in default] + [k for k in schema_keys if k not in order]
        base = [k for k in ordered if vis.get(k, default[k])]

    # Inject virtual columns immediately after their paired_with counterpart
    virtual_cols = {f["key"]: f for f in eff_schema if f.get("virtual")}
    result: list[str] = []
    seen: set[str] = set()
    for col in map(core_field_key, base):
        if col in seen:
            continue
        result.append(col)
        seen.add(col)
        # Insert virtual columns paired with this column
        for vk, vf in virtual_cols.items():
            if vf.get("paired_with") == col and vk not in seen:
                result.append(vk)
                seen.add(vk)
    # Also include any virtual columns whose paired_with wasn't in base (shouldn't happen, but safe)
    return result


# ---------------------------------------------------------------------------
# T3: Advanced operations panel (non-inline-editable actions only)
# ---------------------------------------------------------------------------

async def _item_split_preview(token: str, entity_id: str) -> dict:
    """Split preview for the item's Split card. A refusal (nothing left, item gone) keeps the
    server's reason so the disabled card says why, rather than blanking the page."""
    try:
        return await api.split_preview(token, entity_id)
    except APIError as e:
        return {"cannot_split": True, "reason": str(e.detail)}


# Batch Split preview and submit. Constant script: the unit, available quantity and post URL
# come from the form's data attributes, and the preview is written as text.
_BATCH_SPLIT_JS = """
function batchSplitPreview(form) {
  form.querySelectorAll('input').forEach(el=>el.setCustomValidity(''));
  var qty   = parseFloat(form.querySelector('[name=batch_qty]').value)     || 0;
  var count = parseInt(form.querySelector('[name=batch_count]').value, 10) || 0;
  var avail = parseFloat(form.getAttribute('data-avail')) || 0;
  var unit  = form.getAttribute('data-unit') || '';
  var el    = form.querySelector('.batch-split-preview');
  if (!el) return;
  if (!qty || !count) { el.replaceChildren(); return; }
  var total = qty * count;
  el.replaceChildren(count + ' \u00d7 ' + qty + '\u00a0' + unit + ' = ' + total.toFixed(2) + '\u00a0' + unit);
  if (total > avail) {
    el.append(' ', celerpNode('span', {'class': 'batch-split-over'},
      [(form.getAttribute('data-exceeds-label') || '').replace('{avail}', avail)]));
  }
}
function batchSplitSubmit(form) {
  var qtyEl = form.querySelector('[name=batch_qty]');
  var countEl = form.querySelector('[name=batch_count]');
  var qty = Number(qtyEl.value);
  var count = Number(countEl.value);
  if (!Number.isFinite(qty) || qty <= 0) { qtyEl.setCustomValidity(form.dataset.alertQty); qtyEl.focus(); qtyEl.reportValidity(); return; }
  if (!Number.isFinite(count) || !Number.isInteger(count) || count < 2) { countEl.setCustomValidity(form.dataset.alertCount); countEl.focus(); countEl.reportValidity(); return; }
  var complementEl = form.querySelector('[name=batch_complement]');
  if (complementEl && (complementEl.validity.badInput || (complementEl.value && (!Number.isFinite(Number(complementEl.value)) || Number(complementEl.value) <= 0)))) { complementEl.setCustomValidity(form.dataset.alertQty); complementEl.focus(); complementEl.reportValidity(); return; }
  var btn = form.querySelector('[data-batch-submit]');
  if (btn) { btn.disabled = true; btn.style.opacity = '0.5'; }
  var compEl = form.querySelector('[name=batch_complement]');
  var vals = { batch_qty: qty, batch_count: count };
  if (compEl && compEl.value) vals.batch_complement = compEl.value;
  htmx.ajax('POST', form.getAttribute('data-split-url'),
    { target: '#item-action-error', swap: 'outerHTML', values: vals });
}
"""


def _advanced_panel(entity_id: str, item: dict, split_preview: dict | None = None, role: str = "owner", settings: dict | None = None,
                    connected_connectors: set[str] | None = None) -> FT:
    """The item header's actions: Split and Duplicate, then every other one under More. Each
    opens its own small form; one is open at a time (celerp-page.js, .doc-more)."""
    current_qty = float(item.get("quantity", 0) or 0)

    module_item_actions = [
        _slot_action_link(action, entity_id=entity_id)
        for action in visible_slot_contributions("item_action", settings or {}, role, connected_connectors)
    ]

    safe_id = re.sub(r"[^a-zA-Z0-9]", "_", entity_id)

    # 2x2 compact action cards
    allow_splitting = splitting_allowed(item)
    sell_by = item.get("sell_by") or "piece"
    # Splittable only when the server preview resolved and the parcel can be carved.
    can_split = bool(allow_splitting and split_preview and not split_preview.get("cannot_split"))
    if can_split:
        sell_by_label = sell_by.capitalize()
        # Batch Split reuses the unit classification for its optional complement field.
        from celerp.services.units import DEFAULT_UNITS
        _default_umap = {u["name"]: u for u in DEFAULT_UNITS}
        _is_weight = is_weight_unit(sell_by, _default_umap)
        _is_pieces = is_pieces_unit(sell_by, _default_umap)
        if _is_weight:
            _comp_name   = "split_pieces"
            _comp_ph     = t("inventory.ph_pieces_optional")
            _comp_title  = t("inv.tooltip.split_pieces_opt")
            _comp_step   = "1"
        elif _is_pieces:
            _comp_name   = "split_weight"
            _comp_ph     = t("inventory.ph_weight_optional")
            _comp_title  = t("inv.tooltip.split_weight_opt")
            _comp_step   = "0.001"
        else:
            _comp_name   = None
            _comp_ph     = None
            _comp_title  = None
            _comp_step   = None

        _batch_qty_title   = t("inv.tooltip.batch_qty").replace("{unit}", sell_by_label)
        _batch_count_title = t("inv.tooltip.batch_count")

        # One Split control with mutually exclusive manual and batch modes.
        split_card = Div(
            Strong(icon("scissors"), " ", t("inv.u2702_split"), cls="action-card-title"),
            Select(
                Option(t("inventory.split_manual"), value="manual"),
                Option(t("inv.batch_split"), value="batch"),
                cls="form-input form-input--sm split-mode",
                aria_label=t("inv.u2702_split"),
                onchange="var c=this.closest('.split-control');c.querySelectorAll('[data-split-mode]').forEach(p=>p.hidden=p.dataset.splitMode!==this.value);",
            ),
            Div(_split_table_form(
                split_preview,
                action=f"/api/items/{entity_id}/split-inline",
                target="#item-action-error",
                form_id=f"split-form-{safe_id}",
                allow_add_child=True,
                child_sku_editable=False,
            ), data_split_mode="manual"),
            Div(
            # Batch Split submits via JS; onsubmit guard blocks accidental Enter submission.
            Form(
                Strong(t("inv.batch_split"), cls="action-card-title batch-split-title"),
                Div(
                    Input(type="number", name="batch_qty",
                          placeholder=t("inventory.ph_per_child", unit=sell_by_label),
                          data_tip=_batch_qty_title,
                          step="any", min="0.001",
                          cls="form-input form-input--sm split-qty-main",
                          oninput="batchSplitPreview(this.form)"),
                    *([Input(type="number", name="batch_complement",
                             placeholder=_comp_ph, data_tip=_comp_title,
                             step=_comp_step, min="0",
                             cls="form-input form-input--sm split-complement",
                             oninput="batchSplitPreview(this.form)")]
                      if _comp_name else []),
                    Span("×", cls="batch-split-sep"),
                    Input(type="number", name="batch_count",
                          placeholder=t("inventory.ph_count"),
                          data_tip=_batch_count_title,
                          step="1", min="2",
                          cls="form-input form-input--sm batch-split-count",
                          oninput="batchSplitPreview(this.form)"),
                    Button(t("btn.confirm"), type="button",
                           data_tip=t("inv.tooltip.batch_submit"),
                           cls="btn btn--primary btn--xs", data_batch_submit=True,
                           onclick="batchSplitSubmit(this.closest('form'))"),
                    cls="action-card-row",
                ),
                Div(cls="batch-split-preview"),
                Script(_BATCH_SPLIT_JS),
                onsubmit="batchSplitSubmit(this);return false;",
                onkeydown="if(event.key==='Enter'){event.preventDefault();batchSplitSubmit(this);}",
                **{
                    "data-unit": sell_by_label,
                    "data-avail": current_qty,
                    "data-split-url": f"/api/items/{entity_id}/batch-split",
                    "data-exceeds-label": t("inventory.js_exceeds_available"),
                    "data-alert-qty": t("inventory.js_enter_valid_qty"),
                    "data-alert-count": t("inventory.count_min_two"),
                },
            ), data_split_mode="batch", hidden=True),
            cls="action-card split-control",
        )
    elif not allow_splitting:
        split_card = None
    else:
        split_card = Div(
            Strong(icon("scissors"), " ", t("inv.u2702_split"), cls="action-card-title"),
            P((split_preview or {}).get("reason") or t("inventory.cannot_split_one_piece"), cls="action-card-hint"),
            cls="action-card action-card--disabled",
        )

    duplicate_card = Div(
        Form(
            Strong(icon("copy"), " ", t("inv.u0001f4cb_duplicate"), cls="action-card-title"),
            Div(
                Input(type="text", name="new_sku", placeholder=t("inventory.ph_new_sku"), cls="form-input form-input--sm"),
                Button(t("btn.go"), type="submit", cls="btn btn--primary btn--xs"),
                cls="action-card-row",
            ),
            hx_post=f"/api/items/{entity_id}/duplicate",
            hx_target="#item-action-error",
            hx_swap="outerHTML",
        ),
        cls="action-card",
    )

    expire_card = Div(
        Form(
            Strong(icon("hourglass"), " ", t("inv.u23f3_expire"), cls="action-card-title"),
            Div(
                Input(type="text", name="reason", placeholder=t("inventory.ph_reason"), cls="form-input form-input--sm"),
                Button(t("btn.go"), type="submit", cls="btn btn--secondary btn--xs"),
                cls="action-card-row",
            ),
            hx_post=f"/api/items/{entity_id}/expire",
            hx_confirm=t("inventory.confirm_expire"),
            hx_target="#item-action-error",
            hx_swap="outerHTML",
        ),
        cls="action-card",
    )

    archive_card = Div(
        Form(
            Strong(icon("archive"), " ", t("inv.u1f4e6_archive"), cls="action-card-title"),
            Div(
                Input(type="text", name="reason", placeholder=t("inventory.ph_reason"), cls="form-input form-input--sm"),
                Button(t("btn.go"), type="submit", cls="btn btn--secondary btn--xs"),
                cls="action-card-row",
            ),
            hx_post=f"/api/items/{entity_id}/archive",
            hx_confirm=t("inventory.confirm_archive"),
            hx_target="#item-action-error",
            hx_swap="outerHTML",
        ),
        cls="action-card",
    )

    restore_card = Div(
        Form(
            Strong(t("inv.u21a9_restore"), cls="action-card-title"),
            Div(
                Input(type="text", name="reason", placeholder=t("inventory.ph_reason"), cls="form-input form-input--sm"),
                Button(t("btn.go"), type="submit", cls="btn btn--primary btn--xs"),
                cls="action-card-row",
            ),
            hx_post=f"/api/items/{entity_id}/restore",
            hx_target="#item-action-error",
            hx_swap="outerHTML",
        ),
        cls="action-card",
    )

    # Items already in a terminal/hidden state: show restore instead of expire/archive
    item_status = item.get("status", "available")
    _RESTORABLE = {"archived", "expired"}
    if item_status == "draft":
        lifecycle_cards = []
    elif item_status == "deleted":
        lifecycle_cards = [Div(
            Form(
                Strong(t("inv.u21a9_restore"), cls="action-card-title"),
                Div(Button(t("btn.go"), type="submit", cls="btn btn--primary btn--xs"), cls="action-card-row"),
                P(t("inventory.restore_deleted_hint"), cls="action-card-hint"),
                hx_post=f"/api/items/{entity_id}/restore-deleted",
                hx_target="#item-action-error",
                hx_swap="outerHTML",
            ),
            cls="action-card",
        )]
    elif item_status in _RESTORABLE:
        lifecycle_cards = [restore_card]
    else:
        lifecycle_cards = [expire_card, archive_card]
        if role_has_permission(settings or {}, role, "revert_items_to_draft"):
            revert_to_draft_card = Div(
                Form(
                    Strong(t("doc.revert_to_draft"), cls="action-card-title"),
                    Div(
                        Input(type="text", name="reason", placeholder=t("inventory.ph_reason"), cls="form-input form-input--sm"),
                        Button(t("btn.go"), type="submit", cls="btn btn--secondary btn--xs"),
                        cls="action-card-row",
                    ),
                    P(t("inventory.revert_no_history"), cls="empty-state"),
                    hx_post=f"/api/items/{entity_id}/revert-to-draft",
            hx_confirm=t("inventory.confirm_revert_draft"),
                    hx_target="#item-action-error",
                    hx_swap="outerHTML",
                ),
                cls="action-card",
            )
            lifecycle_cards.append(revert_to_draft_card)

    # Return to Vendor (conditional)
    rtv_card = ""
    if item.get("consignment_flag") == "in" or item.get("source_doc"):
        rtv_card = Div(
            Form(
                Strong(t("inv.u21a9_return_to_vendor"), cls="action-card-title"),
                Div(
                    Input(type="number", name="quantity", value=str(current_qty),
                          step="any", min="0", max=str(current_qty), cls="form-input form-input--sm"),
                    Button(t("btn.go"), type="submit", cls="btn btn--secondary btn--xs"),
                    cls="action-card-row",
                ),
                hx_post=f"/api/items/{entity_id}/return-to-vendor",
                hx_target="#item-action-error",
                hx_swap="outerHTML",
            ),
            cls="action-card",
        )

    # Bring Back In (conditional)
    bbi_card = ""
    if item.get("consignment_flag") == "out" or item.get("status") == "consigned_out":
        bbi_card = Div(
            Form(
                Strong(t("inv.u21a9_bring_back_in"), cls="action-card-title"),
                Div(
                    Input(type="number", name="quantity", value=str(current_qty),
                          step="any", min="0", max=str(current_qty), cls="form-input form-input--sm"),
                    Button(t("btn.go"), type="submit", cls="btn btn--primary btn--xs"),
                    cls="action-card-row",
                ),
                hx_post=f"/api/items/{entity_id}/bring-back-in",
                hx_target="#item-action-error",
                hx_swap="outerHTML",
            ),
            cls="action-card",
        )

    def menu(label: str, tip: str, *content, wide: bool = False) -> FT:
        return Details(Summary(label, icon("chevron-down"), cls="btn btn--secondary", **tip_attrs(tip)),
                       Div(*content, cls="doc-more-menu item-action-menu" + (" item-action-menu--wide" if wide else "")),
                       cls="doc-more")

    more = [
        A(t("inventory.print_production_worksheet"), href=f"/inventory/{entity_id}/worksheet/print",
          target="_blank", cls="btn btn--ghost"),
        A(t("inventory.add_recipe"), href=f"/inventory/{entity_id}?tab=manufacturing&recipe=new", cls="btn btn--ghost")
        if module_active(settings or {}, "celerp-manufacturing") and not _manufacturing_applies(item, True)
        and (item.get("inventory_type") or "stocked") == "stocked"
        and role_has_permission(settings or {}, role, "edit_inventory") else None,
        *module_item_actions,
        *lifecycle_cards, rtv_card, bbi_card,
        P(t("inv.to_merge_items_select_multiple_from_the_inventory"), cls="form-hint"),
    ]
    return Div(
        menu(t("inv.u2702_split"), t("inventory.tip_split"), split_card, wide=True) if split_card else "",
        menu(t("inv.u0001f4cb_duplicate"), t("inventory.tip_duplicate"), duplicate_card),
        menu(t("btn.more"), t("inventory.tip_more"), *[m for m in more if m]),
        id="item-advanced-panel", cls="filter-group",
    )

