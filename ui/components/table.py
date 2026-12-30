# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

from __future__ import annotations

import json
import math
import re
from urllib.parse import urlencode

from fasthtml.common import *
from ui.i18n import refusal_text, sentence, t, t_or, field_label
from ui.components.encode import call, EVENT, html_response, js_value, safe_url, THIS
from ui.components.attrs import tip_attrs
from ui.components.icons import icon
from celerp.services.field_schema import MIXED_VALUE
from celerp.services.line_measures import splitting_allowed
from celerp.services.lot_origin import already_expired, expire_refusal, make_available_refusal
from celerp.services.units import plain_number
# Canonical definitions live with the shared document renderer; re-exported
# here for the UI's many call sites. EMPTY is the canonical empty-value
# placeholder (rule k).
from celerp.output.doc_print import (  # noqa: F401
    CURRENCY_SYMBOLS, EMPTY, currency_symbol, fmt_money, fmt_rate, unwrap_address,
)
from celerp.services.money import to_float

# Statuses that dim a row to indicate it is not actively available for sale/use.
# Allowlist: adding a new status requires an explicit decision (mirrors fulfillment guard pattern).
def empty_mark() -> FT:
    """The EMPTY placeholder as a cell's content. Its class keeps the mark in the body font:
    inside a monospace number or money cell a bare "--" spreads out to read as "- -"."""
    return Span(EMPTY, cls="cell-empty")


def not_set_mark() -> FT:
    """The empty mark of a value the user can set: a list table's cell, a detail field, a
    Company Details field. It reads as a muted "Not set" (GEN-097); the mark that means "does not
    apply" stays empty_mark()."""
    return Span(EMPTY, cls="cell-empty cell-unset")


INACTIVE_ITEM_STATUSES: frozenset[str] = frozenset({"archived", "expired", "sold", "memo_out", "disposed"})


def shows_empty(cell) -> bool:
    """Whether a value cell shows nothing but the empty mark; a picture is a value."""
    def text(el) -> str:
        if getattr(el, "tag", "") == "img":
            return "img"
        return el if isinstance(el, str) else "".join(text(c) for c in getattr(el, "children", ()) or ())
    return text(cell).strip() in ("", EMPTY)


def display_enum(raw_value, domain: str | None = None) -> str:
    """Human-facing label for a raw enum/status value. DISPLAY ONLY: the raw value
    stays canonical everywhere else (APIs, filters, URL params, persistence,
    comparisons) - never pass a translated label back into any of those.

    Looks up ``enum.<domain>.<raw_value>`` when a domain is known and a catalog
    entry exists; otherwise falls back to underscore/hyphen-to-space title case,
    so a caller with no domain context (or a value with no catalog entry yet)
    still gets readable text instead of a raw slug."""
    if raw_value is None:
        return ""
    raw = str(raw_value)
    fallback = raw.replace("_", " ").replace("-", " ").title()
    if not domain:
        return fallback
    key = f"enum.{domain}.{raw}"
    translated = t(key)
    return translated if translated != key else fallback

def display_unit(name, fallback: str | None = None) -> str:
    """Display name for a unit. An app default unit (``enum.unit.<name>``) reads in the user's
    language; a unit the company named shows as named, or as ``fallback`` when one is given.
    DISPLAY ONLY: the unit name stays the stored value."""
    raw = str(name or "")
    key = f"enum.unit.{raw}"
    translated = t(key) if raw else key
    if translated != key:
        return translated
    return fallback if fallback is not None else raw


def doc_href(doc_id, kind: str | None = None) -> str:
    """The page of a document or list: by its kind ("list" or a document type) when the
    caller holds it, as an imported list keeps the id it came with; else by its id."""
    did = str(doc_id or "")
    is_list = kind == "list" if kind else did.startswith("list:")
    return f"/lists/{did}" if is_list else f"/docs/{did}"


# Default column widths for fixed-layout tables.
# Keys are schema field keys; "_attr_default" applies to any column not listed here.
_DEFAULT_COL_WIDTHS: dict[str, int] = {  # px
    "sku": 110,
    "name": 190,
    "barcode": 130,
    "category": 130,
    "quantity": 110,
    "status": 90,
    "weight": 100,
    "weight_unit": 80,
    "sell_by": 90,
    "location_name": 110,
    "pieces": 80,
    "created_at": 120,
    "updated_at": 120,
    "_attr_default": 120,
}


# An issued invoice nobody has paid is stored as "final"; a bill in the same state is stored
# as "awaiting_payment". Both read as Awaiting Payment so one state carries one label.
# A draft invoice is a pro forma (it carries a PF number until it is issued).
_DOC_STATUS_SHOWN_AS = {("invoice", "final"): "awaiting_payment", ("invoice", "draft"): "pro_forma"}


def doc_status_shown(doc_type: str | None, status: str | None) -> str:
    """The status a document reads as on screen (badge label and colour)."""
    return _DOC_STATUS_SHOWN_AS.get((doc_type or "", status or ""), status or "")


def doc_status_badge(doc_type: str | None, status: str | None, overdue: bool = False) -> str | FT:
    """A document's status badge, in the user's language. ``overdue`` as in status_chip."""
    return format_value("overdue" if overdue else doc_status_shown(doc_type, status), "badge", domain="doc_status")


# The tone of a status chip, by what the status means for the reader: not live (gray), live and
# waiting (blue), owed or part done (amber), done (green), late (red). Any other status reads blue.
_CHIP_TONES = {
    "gray": {"draft", "pro_forma", "void", "cancelled", "converted", "archived", "disposed", "deleted", "merged"},
    "amber": {"awaiting_payment", "partial", "partially_received", "partial_returned", "partially_returned", "partially_applied", "memo_out"},
    "green": {"available", "paid", "closed", "received", "returned", "applied", "accepted", "completed", "fulfilled"},
    "red": {"overdue", "expired"},
}


def status_chip(doc_type: str | None, status: str | None, overdue: bool = False,
                domain: str = "doc_status") -> FT | str:
    """A record's status as a chip, in the user's language, toned by what the status means.
    ``overdue`` shows a live record past its due date as Overdue; ``domain`` names the status
    labels (an item's are item_status)."""
    shown = "overdue" if overdue else doc_status_shown(doc_type, status)
    if not shown:
        return ""
    tone = next((k for k, v in _CHIP_TONES.items() if shown in v), "blue")
    return Span(display_enum(shown, domain), cls=f"status-chip status-chip--{tone}", data_status=shown)


def format_cell(v, fmt: str = "text", currency: str | None = None, domain: str | None = None) -> str | FT:
    """``format_value`` for a table cell: an empty value shows the not-set mark, which reads as a
    muted "Not set" (GEN-097). A zero is a value and shows as one."""
    shown = format_value(v, fmt, currency, domain)
    return not_set_mark() if isinstance(shown, str) and shown == EMPTY else shown


def format_value(v, fmt: str = "text", currency: str | None = None, domain: str | None = None) -> str | FT:
    """Universal display formatter for table cells and detail pages.

    fmt: text | money | badge | date | weight
    domain: for fmt="badge" only - the enum domain (see display_enum) used to
            translate the raw value's label; omit when the domain is unknown.
    """
    if v is None or (isinstance(v, str) and not v.strip()):
        return EMPTY
    if fmt == "money":
        try:
            return fmt_money(v, currency)
        except (ValueError, TypeError):
            return EMPTY
    if fmt == "rate":
        return fmt_rate(v, currency)
    if fmt == "badge":
        raw = str(v)
        key = raw.lower().replace(" ", "-").replace("_", "-")
        label = display_enum(raw, domain)
        return Span(label, cls=f"badge badge--{key}")
    if fmt == "date":
        s = str(v)[:10] if v else ""
        return s or EMPTY
    if fmt == "number":
        try:
            n = to_float(v)
            return str(int(n)) if n == int(n) else f"{n:g}"
        except (ValueError, TypeError):
            return str(v)
    if fmt == "weight":
        s = str(v).strip()
        return Span(f"{s} ct", cls="cell-weight") if s else empty_mark()
    return str(v)

# Threshold above which a select must become searchable (UI/UX rule i)
_SEARCHABLE_THRESHOLD = 10

def even_rows(count: int) -> dict:
    """The style that lays ``count`` boxes (status cards, a summary strip's facts) out in even
    rows (GEN-115). A row holds at most 8 boxes above 1280px, 7 up to 1280px, 6 up to 1100px, 4
    up to 768px and 2 up to 480px (app.css switches between them); at each the boxes take as few
    rows as that allows, every row the same number of boxes give or take one: 7 boxes go 4 + 3,
    never 6 + 1. At two per row an odd last box spans the row (app.css)."""
    def cols(most: int) -> int:
        rows = -(-count // most)
        return -(-count // rows) if count else 1
    return {"style": f"--cols-wide:{int(cols(8))};--cols-1280:{int(cols(7))};--cols-1100:{int(cols(6))};"
                     f"--cols-768:{int(cols(4))};--cols-480:{int(cols(2))}"}


def _bulk_refusals(row: dict) -> dict:
    """The inventory row checkbox's data-refuse-<action> attributes (INV-031): for each bulk
    action that refuses the lot, the message that action's own check gives (make_available_refusal,
    expire_refusal), in the reader's words. Expire skips a lot already expired without a word;
    the menu disables it there, saying the lot is no longer stock on hand."""
    ref = row.get("id") or row.get("entity_id") or ""
    expire = expire_refusal(row, ref) or (
        t("inventory.err_expire_not_on_hand", status=row.get("status")) if already_expired(row) else None)
    refusals = {"make_available": make_available_refusal(row), "expire": expire}
    return {f"data_refuse_{action}": refusal_text(why) if why else None for action, why in refusals.items()}


# Colors supported by status_cards (maps to CSS modifier class)
_STATUS_CARD_COLORS = {"green", "green-dark", "yellow", "red", "blue", "gray"}

def status_cards(cards: list[dict], base_url: str, active_status: str | None = None, total_override: int | None = None, currency: str | None = None, show_all_card: bool = True, all_label: str | None = None) -> FT:
    """Clickable status filter cards at top of list pages.

    cards: [{"label": "Paid", "count": 489, "total": 2990000.0, "status": "paid", "color": "green"}, ...]
    Clicking a card navigates to base_url?status=<status>.
    Cards may include a "_url" key to override the generated href entirely.
    Cards may include "_active_key" to override which value is compared against active_status.
    "All" card (status=None/"") is prepended unless show_all_card=False.
    total_override: if provided, the "All" card shows this count instead of summing cards.
    """
    any_total = any(c.get("total") is not None for c in cards)

    def _card(label: str, count: int, total: float | None, status: str | None, color: str, href_override: str | None = None, active_key: str | None = None, title: str | None = None) -> FT:
        _cmp = active_key if active_key is not None else (status or "")
        is_active = (active_status or "") == _cmp
        color_cls = color if color in _STATUS_CARD_COLORS else "gray"
        cls = f"status-card status-card--{color_cls}" + (" status-card--active" if is_active else "")
        if href_override:
            href = href_override
        elif not status:
            href = base_url
        else:
            href = f"{base_url}{'&' if '?' in base_url else '?'}status={status}"
        inner = [
            Span(label, cls="status-card-label"),
            Span(str(count), cls="status-card-count"),
        ]
        if total is not None:
            inner.append(Span(fmt_money(total, currency), cls="status-card-total"))
        elif any_total:  # an empty line keeps the row's counts level
            inner.append(Span("\u00a0", cls="status-card-total", aria_hidden="true"))
        card = A(*inner, href=safe_url(href), cls=cls, **({"data_tip": title} if title else {}))
        if is_active:
            # Set after the class so the card's markup still opens href, class (pages and tests read it so).
            card.attrs["aria-current"] = "true"
        return card

    # Ensure "All" card is first (optional)
    _all_label = all_label if all_label is not None else t("doc.all")
    all_total = total_override if total_override is not None else sum(c.get("count", 0) for c in cards)
    els = [_card(_all_label, all_total, None, None, "blue")] if show_all_card else []
    for c in cards:
        els.append(_card(
            c.get("label", ""),
            c.get("count", 0),
            c.get("total"),
            c.get("status"),
            c.get("color", "gray"),
            href_override=c.get("_url"),
            active_key=c.get("_active_key"),
            title=c.get("title"),
        ))
    return Div(*els, cls="status-cards", **even_rows(len(els)))


# Shared bulk-action toolbar: [N selected] [Action ▾] [Clear]. Reused across list pages so bulk
# actions are consistent and extensible. Rows are `.bulk-select` checkboxes (name='selected',
# value=id) in the table; the header `.bulk-select-all` checkbox toggles visible rows; only
# VISIBLE (not .dp-row-hidden) rows count, so it composes with the column filters.
BULK_TOOLBAR_JS = """
(function(){
  if(window.__celerpBulkbar)return;window.__celerpBulkbar=true;
  function table(bar){return document.getElementById(bar.getAttribute('data-table'));}
  function visBoxes(t){if(!t)return [];return Array.prototype.slice.call(
    t.querySelectorAll('tbody tr.data-row:not(.dp-row-hidden) .bulk-select'));}
  function checkedIds(t){var seen={},out=[];visBoxes(t).forEach(function(c){
    if(c.checked&&!(c.value in seen)){seen[c.value]=1;out.push(c.value);}});return out;}
  function fieldsBox(bar){return bar.querySelector('.bulk-fields');}
  function closeFields(bar){var fb=fieldsBox(bar);if(fb)fb.classList.remove('bulk-fields--open');
    bar.removeAttribute('data-pending');var sel=bar.querySelector('.bulk-action-select');if(sel)sel.selectedIndex=0;}
  function refresh(bar){
    var t=table(bar);if(!t)return;var b=visBoxes(t),n=b.filter(function(c){return c.checked}).length;
    var cnt=bar.querySelector('.bulk-count');
    if(cnt)cnt.textContent=(bar.getAttribute('data-count-label')||'{n} selected').replace('{n}',n);
    bar.classList.toggle('is-active',n>0);
    var clr=bar.querySelector('.bulk-clear');if(clr)clr.style.visibility=n>0?'visible':'hidden';
    if(n===0)closeFields(bar);
  }
  // Every select-all header shows whether its table's visible rows are all, some or none
  // ticked, with or without a toolbar.
  function syncHead(all){var b=visBoxes(all.closest('table')),n=b.filter(function(c){return c.checked}).length;
    all.checked=n>0&&n===b.length;all.indeterminate=n>0&&n<b.length;}
  function refreshAll(){document.querySelectorAll('.bulkbar').forEach(refresh);
    document.querySelectorAll('thead .bulk-select-all').forEach(syncHead);}
  window.celerpBulkRefresh=refreshAll;
  function findAction(bar,val){
    var sel=bar.querySelector('.bulk-action-select');if(!sel)return null;
    var acts=JSON.parse(sel.getAttribute('data-actions')||'[]');
    for(var i=0;i<acts.length;i++){if(acts[i].value===val)return acts[i];}return null;}
  function runAction(bar,a){
    var t=table(bar);if(!t||!a)return;var ids=checkedIds(t);if(!ids.length)return;
    if(a.confirm){var q=a.confirm.replace('{n}',ids.length);a=Object.assign({},a,{confirm:null});
      celerpConfirm(q).then(function(yes){if(yes)runAction(bar,a);});return;}
    if(a.method==='open'){celerpOpen(a.url+(a.url.indexOf('?')>=0?'&':'?')+'ids='+encodeURIComponent(ids.join(',')),'_blank');return;}
    var form=document.createElement('form');
    ids.forEach(function(id){var inp=document.createElement('input');inp.type='hidden';inp.name='selected';inp.value=id;form.appendChild(inp);});
    // A table that carries its render's operation key sends it, so an action sent again
    // after a lost answer is recorded once (see ui/components/operation_key.py).
    var key=t.getAttribute('data-operation-key');
    if(key){var k=document.createElement('input');k.type='hidden';k.name='idempotency_key';k.value=key;form.appendChild(k);}
    bar.querySelectorAll('.bulk-field[name]').forEach(function(f){
      var inp=document.createElement('input');inp.type='hidden';
      inp.name=f.getAttribute('name');inp.value=f.value;form.appendChild(inp);});
    document.body.appendChild(form);
    htmx.ajax('POST',a.url,{source:form,target:a.target||('#'+t.id),swap:a.swap||'outerHTML'})
      .then(function(){form.remove();},function(){form.remove();});
  }
  // Field-bearing actions (e.g. void, which takes an optional reason) reveal their
  // inputs below the bar and wait for the confirm button; field-less actions fire at once.
  function doAction(sel){
    var bar=sel.closest('.bulkbar');var t=table(bar);if(!t)return;
    var val=sel.value;if(!val)return;
    // The action list is always usable so its options can be read; if nothing is
    // ticked, say so and reset rather than silently swallowing the choice (GDR 2e).
    if(!checkedIds(t).length){sel.selectedIndex=0;
      if(window.celerpToast)celerpToast(bar.getAttribute('data-empty-msg')||'Select at least one row first.','error');
      return;}
    var a=findAction(bar,val);if(!a){sel.selectedIndex=0;return;}
    var fb=fieldsBox(bar);
    if(a.fields&&fb){fb.classList.add('bulk-fields--open');bar.setAttribute('data-pending',val);
      var f0=fb.querySelector('.bulk-field');if(f0)f0.focus();return;}
    sel.selectedIndex=0;runAction(bar,a);
  }
  document.addEventListener('change',function(e){
    var el=e.target;if(!el||!el.classList)return;
    if(el.classList.contains('bulk-select-all')){var t=el.closest('table');
      if(t)visBoxes(t).forEach(function(c){c.checked=el.checked;});refreshAll();}
    else if(el.classList.contains('bulk-select')){refreshAll();}
    else if(el.classList.contains('bulk-action-select')){doAction(el);}
  });
  document.addEventListener('click',function(e){
    var clr=e.target.closest&&e.target.closest('.bulk-clear');
    if(clr){var t=table(clr.closest('.bulkbar'));if(t)visBoxes(t).forEach(function(c){c.checked=false;});refreshAll();return;}
    var ap=e.target.closest&&e.target.closest('.bulk-apply');
    if(ap){var bar=ap.closest('.bulkbar');var val=bar.getAttribute('data-pending');
      var a=val?findAction(bar,val):null;closeFields(bar);if(a)runAction(bar,a);return;}
    var cx=e.target.closest&&e.target.closest('.bulk-cancel');
    if(cx){closeFields(cx.closest('.bulkbar'));return;}
  });
  document.addEventListener('keydown',function(e){
    if(e.key!=='Escape')return;var fb=e.target.closest&&e.target.closest('.bulk-fields');
    if(fb)closeFields(fb.closest('.bulkbar'));
  });
  document.addEventListener('htmx:afterSwap',function(){refreshAll();});
  refreshAll();
})();
"""


def select_all_th(lang: str | None = None) -> FT:
    """The header cell that ticks or clears every visible `.bulk-select` row of its table
    (rows are `tr.data-row`), named for screen readers and hover, with the script that runs it."""
    return Th(Input(type="checkbox", cls="bulk-select-all", aria_label=t("label.select_all", lang)),
              Script(BULK_TOOLBAR_JS), cls="col-checkbox")


def selection_view(**filters) -> dict:
    """The attribute a list's content box names its view by (INV-038): what its search and filters
    admit, never the page, order or columns. The bulk selection is kept to the view it was made on."""
    return {"data-selection-view": urlencode(sorted((k, str(v)) for k, v in filters.items() if v not in ("", None)))}


def bulk_toolbar(table_id: str, actions: list[dict], fields: list | None = None) -> FT:
    """Standard bulk-action toolbar: [N selected] [Action ▾] [Clear] [fields…].
    Hidden until at least one row is ticked (the JS toggles `is-active`), so the
    action list appears only when there is a selection for it to act on.
    actions: [{value, label, method('post'|'open'), url, confirm?, target?, swap?}].
    POST actions submit the selected ids (name='selected') via htmx; 'open' actions open
    url?ids=<csv> in a new tab. A table carrying `operation_key_attrs()` has its key posted too. Pair with `.bulk-select` row checkboxes + a `select_all_th()`
    header in #table_id. `data-table` lives on the outer Div (the JS reads it there).

    `confirm` text may contain `{n}`, replaced with the number selected at click time.
    `fields` are extra inputs for an action that takes a value (a void reason). They
    sit hidden in a `.bulk-fields` group below the action list and only appear when an
    action marked `"fields": True` is chosen, revealed with its own Apply/Cancel rather
    than a popup (GDR 2f); any input carrying class `bulk-field` and a name is posted
    alongside the ids. A field-less action still fires the instant it is chosen."""
    import json as _json
    opts = [Option(t("inv.action"), value="", disabled=True, selected=True)]
    opts += [Option(a["label"], value=a["value"]) for a in actions]
    field_group = ()
    if fields:
        field_group = (Div(
            *fields,
            Button(t("btn.apply"), type="button", cls="btn btn--xs btn--primary bulk-apply"),
            Button(t("btn.cancel"), type="button", cls="btn btn--xs btn--ghost bulk-cancel"),
            cls="bulk-fields",
        ),)
    return Div(
        Span(t("label.n_selected", n=0), cls="bulk-count"),
        Select(*opts, cls="bulk-action-select",
               **{"data-actions": _json.dumps(actions)}),
        Button(t("btn.clear"), type="button", cls="btn btn--xs btn--ghost bulk-clear"),
        *field_group,
        Script(BULK_TOOLBAR_JS),
        cls="bulkbar bulk-action-bar", id=f"bulkbar-{table_id}",
        **{"data-table": table_id, "data-count-label": t("label.n_selected"),
           "data-empty-msg": t("label.select_rows_first")},
    )


def filter_th(label: str, col: int, *, center: bool = False, sortable: bool = False,
              right: bool = False, default_exclude: list[str] | None = None) -> FT:
    """A column header with an Excel-style filter funnel (client-side checkbox value list).
    `col` is the 0-based cell index the funnel filters on. Pair with COLUMN_FILTER_JS on the page.
    With sortable=True the label also sorts the column (needs ENHANCED_TABLE_JS); the sort arrow sits
    inner (right after the label) and the funnel arrow outer - matching the inventory list. right=True
    right-aligns the header to match numeric cells. The funnel is guarded so clicking it filters.
    default_exclude: values hidden by default (the funnel starts with them unchecked) - e.g. Status
    excludes Completed/Cancelled until the user re-checks them."""
    filter_label = t("label.filter_by", label=label)
    attrs = {
        "data-col": str(col),
        "data-i18n-select-all": t("table.select_all_option"),
        "data-i18n-clear-filter": t("table.clear_filter_btn"),
        "data-i18n-blank": t("table.blank_value"),
        "data-i18n-search": t("table.search_ellipsis"),
    }
    if default_exclude:
        attrs["data-filter-exclude"] = "␟".join(default_exclude)  # unit-separator: values may contain commas
    inner = [Span(label)] + ([Span(cls="sort-ind")] if sortable else [])
    inner.append(Button("▾", type="button", cls="colfilter", **tip_attrs(filter_label, label=True), **attrs))
    cls = ("colfilter-th" + (" sortable-th" if sortable else "")
           + (" cell--center" if center else "") + (" cell--number" if right else ""))
    return Th(*inner, cls=cls, **({"data-sort": str(col)} if sortable else {}))


def date_range_filter(table_id: str, col: int, label: str) -> FT:
    """A from/to date-range filter bound to a client table column (composes with the Excel funnels
    via COLUMN_FILTER_JS). `col` is the 0-based cell index holding an ISO date (YYYY-MM-DD)."""
    return Span(
        Span(f"{label}:", cls="daterange-label"),
        Input(type="date", cls="daterange-input", aria_label=t("table.daterange_from_aria", label=label), **{"data-bound": "from"}),
        Span(t("table.daterange_to"), cls="daterange-sep"),
        Input(type="date", cls="daterange-input", aria_label=t("table.daterange_to_aria", label=label), **{"data-bound": "to"}),
        cls="daterange", **{"data-daterange-table": table_id, "data-daterange-col": str(col)},
    )


# Both funnel kinds open their panel under the button, kept inside the window, and keep it
# there while it is open (followAnchor in the shell's client bundle).
_FILTER_POP_JS = """
  function placeFilterPop(pop,btn){var br=btn.getBoundingClientRect();
    var below=Math.max(0,window.innerHeight-br.bottom-10),above=Math.max(0,br.top-10);
    pop.style.maxHeight='';
    var flip=pop.offsetHeight>below && above>below;
    pop.style.maxHeight=(flip?above:below)+'px';
    pop.style.overflowY='auto';
    pop.style.top=Math.max(8,flip?br.top-2-pop.offsetHeight:br.bottom+2)+'px';
    pop.style.left=Math.max(8,Math.min(br.left,window.innerWidth-8-pop.offsetWidth))+'px';}
  function openFilterPop(pop,btn){pop.style.position='fixed';document.body.appendChild(pop);
    placeFilterPop(pop,btn);followAnchor(pop,btn,function(){placeFilterPop(pop,btn);});}
"""

# Excel-style column filters: each `.colfilter` funnel (in a `filter_th`) opens a checkbox list of
# the distinct values in its column (data-col = cell index). Filtering is client-side and instant;
# multiple columns AND together; hidden rows get `.dp-row-hidden` and are de-selected. Per-table
# state (WeakMap) so it works on any table on the page; resets when a table is re-rendered via htmx.
COLUMN_FILTER_JS = """
(function(){
  if(window.__celerpColFilter)return;window.__celerpColFilter=true;""" + _FILTER_POP_JS + """
  var state=new WeakMap();
  function active(t){if(!state.has(t))state.set(t,new Map());return state.get(t);}
  function rows(t){return Array.prototype.slice.call(t.querySelectorAll('tbody tr.data-row'));}
  function cellText(r,col){var c=r.children[col];if(!c)return '';var dv=c.getAttribute('data-filter-value');return (dv!==null?dv:c.textContent).trim();}
  function distinct(t,col){var out=[],seen={};rows(t).forEach(function(r){var v=cellText(r,col);if(!(v in seen)){seen[v]=1;out.push(v);}});out.sort();return out;}
  function apply(t){
    var a=active(t);
    rows(t).forEach(function(r){
      var show=true;
      for(var [key,s] of a){
        if(key.indexOf('_range_')===0){
          // Date-range filter: cell must be an ISO date within [from, to].
          var rc=+key.slice(7), cv=cellText(r,rc), ok=/^\\d{4}-\\d{2}-\\d{2}/.test(cv);
          if(!ok){show=false;break;}
          if(s.from&&cv<s.from){show=false;break;}
          if(s.to&&cv>s.to){show=false;break;}
        } else if(key==='_search_'){
          // Free-text search box (table_search): match the row's whole text.
          if(s&&r.textContent.toLowerCase().indexOf(s)<0){show=false;break;}
        } else if(s&&!s.has(cellText(r,+key))){show=false;break;}
      }
      r.classList.toggle('dp-row-hidden',!show);
      if(!show){var cb=r.querySelector('.bulk-select');if(cb&&cb.checked)cb.checked=false;}
    });
    t.querySelectorAll('thead .colfilter').forEach(function(b){b.classList.toggle('colfilter--active',a.has(b.getAttribute('data-col')));});
    if(window.celerpBulkRefresh)window.celerpBulkRefresh();
    if(window.celerpTableEnhance)window.celerpTableEnhance(t);
  }
  // Seed a column's default-excluded values (e.g. Status hides Completed/Cancelled) once per table.
  function seedDefaults(t){
    var a=active(t);
    t.querySelectorAll('thead .colfilter[data-filter-exclude]').forEach(function(b){
      var col=b.getAttribute('data-col'); if(a.has(col)) return;
      var ex=b.getAttribute('data-filter-exclude').split('\\u241f');
      var keep=distinct(t,+col).filter(function(v){return ex.indexOf(v)<0;});
      a.set(col,new Set(keep));
    });
  }
  function refresh(t){ if(t){seedDefaults(t);apply(t);} }
  // Seed default filters for tables under `root` (called by sections after an htmx swap, since
  // htmx:afterSwap's target is unreliable for outerHTML swaps). A freshly swapped table is a new
  // element with empty state, so this seeds it without wiping user filters elsewhere.
  window.celerpRefreshFilters=function(root){(root||document).querySelectorAll('table.js-table,table.data-table').forEach(refresh);};
  function closeAll(){var p=document.querySelector('.colfilter-pop');if(p)p.remove();}
  function open(btn){
    var t=btn.closest('table');if(!t)return;
    var col=btn.getAttribute('data-col');
    var a=active(t),values=distinct(t,+col);
    var i18nSearch=btn.getAttribute('data-i18n-search')||'Search\\u2026';
    var i18nSelectAll=btn.getAttribute('data-i18n-select-all')||'(Select all)';
    var i18nBlank=btn.getAttribute('data-i18n-blank')||'(blank)';
    var i18nClearFilter=btn.getAttribute('data-i18n-clear-filter')||'Clear filter';
    var pop=document.createElement('div');pop.className='colfilter-pop';pop.setAttribute('data-col',col);
    var search=document.createElement('input');search.type='text';search.className='colfilter-search';search.placeholder=i18nSearch;
    var selAll=document.createElement('label');selAll.className='colfilter-item colfilter-all';
    var selAllCb=document.createElement('input');selAllCb.type='checkbox';
    selAll.appendChild(selAllCb);selAll.appendChild(document.createTextNode(' '+i18nSelectAll));
    var list=document.createElement('div');list.className='colfilter-list';
    function commit(){
      var checked=[];list.querySelectorAll('input[type=checkbox]').forEach(function(c){if(c.checked)checked.push(c.value);});
      if(checked.length===values.length){a.delete(col);}else{a.set(col,new Set(checked));}
      selAllCb.checked=(checked.length===values.length);
      selAllCb.indeterminate=(checked.length>0&&checked.length<values.length);
      apply(t);
    }
    values.forEach(function(v){
      var lbl=document.createElement('label');lbl.className='colfilter-item';
      var cb=document.createElement('input');cb.type='checkbox';cb.value=v;
      cb.checked=!a.has(col)||a.get(col).has(v);
      cb.addEventListener('change',commit);
      lbl.appendChild(cb);lbl.appendChild(document.createTextNode(' '+(v||i18nBlank)));
      list.appendChild(lbl);
    });
    selAllCb.checked=!a.has(col);selAllCb.indeterminate=a.has(col);
    selAllCb.addEventListener('change',function(){
      list.querySelectorAll('input[type=checkbox]').forEach(function(c){c.checked=selAllCb.checked;});commit();});
    search.addEventListener('input',function(){var q=search.value.toLowerCase();
      list.querySelectorAll('.colfilter-item').forEach(function(it){it.style.display=it.textContent.toLowerCase().indexOf(q)>=0?'':'none';});});
    var clear=document.createElement('button');clear.type='button';clear.className='colfilter-clear';clear.textContent=i18nClearFilter;
    clear.addEventListener('click',function(){a.delete(col);closeAll();apply(t);});
    pop.appendChild(search);pop.appendChild(selAll);pop.appendChild(list);pop.appendChild(clear);
    openFilterPop(pop,btn);
    search.focus();
  }
  document.addEventListener('click',function(e){
    var btn=e.target.closest&&e.target.closest('.colfilter');
    if(btn){e.preventDefault();e.stopPropagation();
      var wasOpen=!!document.querySelector('.colfilter-pop[data-col="'+CSS.escape(btn.getAttribute('data-col'))+'"]');
      closeAll();if(!wasOpen)open(btn);return;}
    if(!(e.target.closest&&e.target.closest('.colfilter-pop')))closeAll();
  });
  document.addEventListener('keydown',function(e){if(e.key==='Escape')closeAll();});
  // Free-text search box (table_search): filters its table's rows in place, ANDing
  // with any active column funnels since both funnel state and search live in the
  // same per-table state object.
  document.addEventListener('input',function(e){
    var inp=e.target;
    if(!(inp.classList&&inp.classList.contains('js-table-search')))return;
    var t=document.getElementById(inp.getAttribute('data-search-for'));if(!t)return;
    var a=active(t),q=inp.value.trim().toLowerCase();
    if(q)a.set('_search_',q);else a.delete('_search_');
    apply(t);
  });
  // Date-range inputs (date_range_filter): bound to a table column via .daterange wrapper.
  document.addEventListener('change',function(e){
    var inp=e.target;
    if(!(inp.classList&&inp.classList.contains('daterange-input')))return;
    var wrap=inp.closest('.daterange');if(!wrap)return;
    var t=document.getElementById(wrap.getAttribute('data-daterange-table'));if(!t)return;
    var col=wrap.getAttribute('data-daterange-col'),a=active(t);
    var from=(wrap.querySelector('[data-bound=from]')||{}).value||'';
    var to=(wrap.querySelector('[data-bound=to]')||{}).value||'';
    if(from||to)a.set('_range_'+col,{from:from,to:to});else a.delete('_range_'+col);
    apply(t);
  });
  document.addEventListener('htmx:afterSwap',function(e){
    var tg=e.detail&&e.detail.target;if(!tg)return;
    var tables=tg.tagName==='TABLE'?[tg]:(tg.querySelectorAll?tg.querySelectorAll('table'):[]);
    if(tables.length){closeAll();Array.prototype.forEach.call(tables,function(t){state.delete(t);refresh(t);});}
  });
  if(document.readyState!=='loading')document.querySelectorAll('table.js-table,table.data-table').forEach(refresh);
  else document.addEventListener('DOMContentLoaded',function(){document.querySelectorAll('table.js-table,table.data-table').forEach(refresh);});
})();
"""


def _filter_funnel_btn(param: str, options: list, selected, label: str = "") -> FT:
    """The funnel button for a server-backed column filter. `options` is [(value, label), ...];
    `selected` is the active values (from the current query). SERVER_FILTER_JS handles the rest."""
    import json as _json
    sel = [str(s) for s in (selected or [])]
    filter_label = t("label.filter_by", label=label) if label else t("table.filter_generic")
    return Button(
        "▾", type="button", cls="colfilter" + (" colfilter--active" if sel else ""),
        **tip_attrs(filter_label, label=True),
        **{"data-param": param,
           "data-options": _json.dumps([[str(v), (lbl if lbl is not None else str(v))] for v, lbl in options]),
           "data-selected": _json.dumps(sel),
           "data-i18n-select-all": t("table.select_all_option"),
           "data-i18n-search": t("table.search_ellipsis"),
           "data-i18n-apply": t("btn.apply"),
           "data-i18n-clear": t("btn.clear")},
    )


def server_filter_th(label: str, param: str, options: list, selected=None, *, center: bool = False) -> FT:
    """A column header with a SERVER-backed Excel filter funnel (for paginated lists). Checking
    values and applying reloads the page with `?<param>=<csv>` so the full dataset is filtered
    server-side. Pair with SERVER_FILTER_JS on the page."""
    return Th(
        Span(label), _filter_funnel_btn(param, options, selected, label),
        cls="colfilter-th" + (" cell--center" if center else ""),
    )


# Server-backed column filter: the funnel popup lists the column's value domain (provided
# server-side); Apply reloads with the chosen values as a `?<param>=csv` query so a PAGINATED list
# is filtered across its whole dataset, not just the visible page. Reuses the .colfilter-pop styling.
SERVER_FILTER_JS = """
(function(){
  if(window.__celerpSrvFilter)return;window.__celerpSrvFilter=true;""" + _FILTER_POP_JS + """
  function closeAll(){var p=document.querySelector('.colfilter-pop');if(p)p.remove();}
  function build(btn){
    var param=btn.getAttribute('data-param');
    var options=JSON.parse(btn.getAttribute('data-options')||'[]');
    var selected=new Set(JSON.parse(btn.getAttribute('data-selected')||'[]'));
    var noFilter=selected.size===0;
    var i18nSearch=btn.getAttribute('data-i18n-search')||'Search\\u2026';
    var i18nSelectAll=btn.getAttribute('data-i18n-select-all')||'(Select all)';
    var i18nApply=btn.getAttribute('data-i18n-apply')||'Apply';
    var i18nClear=btn.getAttribute('data-i18n-clear')||'Clear';
    var pop=document.createElement('div');pop.className='colfilter-pop';pop.setAttribute('data-param',param);
    var search=document.createElement('input');search.type='text';search.className='colfilter-search';search.placeholder=i18nSearch;
    var selAll=document.createElement('label');selAll.className='colfilter-item colfilter-all';
    var selAllCb=document.createElement('input');selAllCb.type='checkbox';
    selAll.appendChild(selAllCb);selAll.appendChild(document.createTextNode(' '+i18nSelectAll));
    var list=document.createElement('div');list.className='colfilter-list';
    options.forEach(function(o){
      var v=String(o[0]),label=o[1]==null?v:o[1];
      var lbl=document.createElement('label');lbl.className='colfilter-item';
      var cb=document.createElement('input');cb.type='checkbox';cb.value=v;cb.checked=noFilter||selected.has(v);
      lbl.appendChild(cb);lbl.appendChild(document.createTextNode(' '+label));
      list.appendChild(lbl);
    });
    function checkedVals(){var out=[];list.querySelectorAll('input[type=checkbox]').forEach(function(c){if(c.checked)out.push(c.value);});return out;}
    function syncAll(){var n=checkedVals().length;selAllCb.checked=n===options.length;selAllCb.indeterminate=n>0&&n<options.length;}
    syncAll();list.addEventListener('change',syncAll);
    selAllCb.addEventListener('change',function(){list.querySelectorAll('input[type=checkbox]').forEach(function(c){c.checked=selAllCb.checked;});});
    search.addEventListener('input',function(){var q=search.value.toLowerCase();
      list.querySelectorAll('.colfilter-item').forEach(function(it){it.style.display=it.textContent.toLowerCase().indexOf(q)>=0?'':'none';});});
    function go(vals){var p=new URLSearchParams(window.location.search);
      if(!vals||vals.length===0||vals.length===options.length){p.delete(param);}else{p.set(param,vals.join(','));}
      p.set('page','1');window.location.search=p.toString();}
    var foot=document.createElement('div');foot.className='colfilter-foot';
    var apply=document.createElement('button');apply.type='button';apply.className='btn btn--xs btn--primary';apply.textContent=i18nApply;
    apply.addEventListener('click',function(){go(checkedVals());});
    var clear=document.createElement('button');clear.type='button';clear.className='colfilter-clear';clear.textContent=i18nClear;
    clear.addEventListener('click',function(){go([]);});
    foot.appendChild(apply);foot.appendChild(clear);
    pop.appendChild(search);pop.appendChild(selAll);pop.appendChild(list);pop.appendChild(foot);
    openFilterPop(pop,btn);
    search.focus();
  }
  document.addEventListener('click',function(e){
    var btn=e.target.closest&&e.target.closest('.colfilter[data-param]');
    if(btn){e.preventDefault();e.stopPropagation();
      var open=!!document.querySelector('.colfilter-pop[data-param="'+CSS.escape(btn.getAttribute('data-param'))+'"]');
      closeAll();if(!open)build(btn);return;}
    if(!(e.target.closest&&e.target.closest('.colfilter-pop')))closeAll();
  });
  document.addEventListener('keydown',function(e){if(e.key==='Escape')closeAll();});
})();
"""


def sortable_th(label, col: int, *, center: bool = False, right: bool = False) -> FT:
    """A clickable, client-sortable column header (asc/desc); the sort arrow sits inner (right after
    the label). Pair with ENHANCED_TABLE_JS and a `js-table` table. `col` is the 0-based cell index
    to sort on. right=True right-aligns the header to match numeric cells."""
    cls = "sortable-th" + (" cell--center" if center else "") + (" cell--number" if right else "")
    return Th(Span(label), Span(cls="sort-ind"), cls=cls, **{"data-sort": str(col)})


def table_pager(table_id: str) -> FT:
    """Client-side pager controls for a `js-table` (hidden until the table spans >1 page). Data
    loaded in full pages in the browser; it shares server_pager's look, not its behavior."""
    return Div(
        Button(t('btn.prev'), type="button", cls="page-btn",
               **{"data-page-nav": "prev", "data-page-for": table_id}),
        Span("", cls="page-count enh-page-info"),
        Button(t('btn.next'), type="button", cls="page-btn",
               **{"data-page-nav": "next", "data-page-for": table_id}),
        cls="pagination", style="display:none", **{"data-pager-for": table_id},
    )


# Client-side table enhancer for bounded tables (`table.js-table`): clickable sort on
# `th[data-sort]` (asc/desc) and windowed pagination (`data-page-size`). Composes with the Excel
# column funnels - it only paginates VISIBLE (not .dp-row-hidden) rows and re-windows when a filter
# changes. Reusable across pages; no server round-trips.
ENHANCED_TABLE_JS = """
(function(){
  if(window.__celerpEnhTable)return;window.__celerpEnhTable=true;
  function dataRows(t){return Array.prototype.slice.call(t.querySelectorAll('tbody tr.data-row'));}
  function visible(t){return dataRows(t).filter(function(r){return !r.classList.contains('dp-row-hidden');});}
  function num(s){var n=parseFloat(String(s).replace(/[^0-9.\\-]/g,''));return (s!==''&&!isNaN(n))?n:null;}
  function cmp(a,b,col,dir){
    var av=a.children[col]?a.children[col].textContent.trim():'';
    var bv=b.children[col]?b.children[col].textContent.trim():'';
    var an=num(av),bn=num(bv),r;
    if(an!==null&&bn!==null)r=an-bn; else r=av.toLowerCase().localeCompare(bv.toLowerCase());
    return dir==='asc'?r:-r;
  }
  function paginate(t){
    var size=parseInt(t.getAttribute('data-page-size')||'0',10);
    var vis=visible(t),pager=document.querySelector('[data-pager-for="'+t.id+'"]');
    if(!size){return;}
    var pages=Math.max(1,Math.ceil(vis.length/size));
    var page=Math.min(pages,Math.max(1,parseInt(t.getAttribute('data-page')||'1',10)));
    t.setAttribute('data-page',page);
    vis.forEach(function(r,i){r.classList.toggle('enh-page-hidden',!(i>=(page-1)*size&&i<page*size));});
    if(pager){
      pager.style.display=pages>1?'':'none';
      var info=pager.querySelector('.enh-page-info');if(info)info.textContent=page+' / '+pages+' ('+vis.length+')';
      var prev=pager.querySelector('[data-page-nav=prev]'),next=pager.querySelector('[data-page-nav=next]');
      if(prev)prev.disabled=page<=1; if(next)next.disabled=page>=pages;
    }
  }
  function sortBy(t,col){
    var cur=t.getAttribute('data-sort-col');
    var dir=(cur===String(col)&&t.getAttribute('data-sort-dir')==='asc')?'desc':'asc';
    t.setAttribute('data-sort-col',col);t.setAttribute('data-sort-dir',dir);t.setAttribute('data-page','1');
    var tb=t.querySelector('tbody');
    dataRows(t).sort(function(a,b){return cmp(a,b,col,dir);}).forEach(function(r){tb.appendChild(r);});
    t.querySelectorAll('thead th[data-sort]').forEach(function(th){th.classList.remove('sort-asc','sort-desc');});
    var th=t.querySelector('thead th[data-sort="'+CSS.escape(col)+'"]');if(th)th.classList.add(dir==='asc'?'sort-asc':'sort-desc');
    paginate(t);
  }
  window.celerpTableEnhance=function(t){ if(t){paginate(t);return;} document.querySelectorAll('table.js-table').forEach(paginate); };
  document.addEventListener('click',function(e){
    if(e.target.closest&&e.target.closest('.colfilter'))return;  // funnel handles its own clicks
    var th=e.target.closest&&e.target.closest('th[data-sort]');
    if(th){var t=th.closest('table');if(t&&t.classList.contains('js-table'))sortBy(t,parseInt(th.getAttribute('data-sort'),10));return;}
    var nav=e.target.closest&&e.target.closest('[data-page-nav]');
    if(nav){var t=document.getElementById(nav.getAttribute('data-page-for'));if(!t)return;
      var p=parseInt(t.getAttribute('data-page')||'1',10);
      t.setAttribute('data-page',nav.getAttribute('data-page-nav')==='next'?p+1:p-1);paginate(t);}
  });
  document.addEventListener('htmx:afterSwap',function(){document.querySelectorAll('table.js-table').forEach(paginate);});
  document.querySelectorAll('table.js-table').forEach(paginate);
})();
"""


def empty_state_cta(
    message: str,
    action_label: str | None = None,
    action_url: str | None = None,
    hx_post: bool = False,
    icon: FT | None = None,
    hint: str | None = None,
    more: tuple = (),
) -> FT:
    """Centered card with message + optional action button for empty pages. ``icon``
    goes on the button's left (an import action passes the spreadsheet icon); ``hint``
    is a line under the message saying what the page is for; ``more`` are further
    actions beside the button."""
    label = (icon, action_label) if icon else (action_label,)
    inner: list[FT] = [P(message, cls="empty-state-cta-msg")]
    if hint:
        inner.append(P(hint, cls="empty-state-cta-hint"))
    if action_label:
        if hx_post and action_url:
            inner.append(
                Button(*label, hx_post=action_url, hx_swap="none", cls="empty-state-cta-btn")
            )
        elif action_url:
            inner.append(A(*label, href=safe_url(action_url), cls="empty-state-cta-btn"))
    if more:
        button = (inner.pop(),) if action_label and action_url else ()
        inner.append(Div(*button, *more, cls="empty-state-cta-actions"))
    return Div(*inner, cls="empty-state-cta")


def period_empty_text(period: tuple[str, str, str] | None, lang: str | None = None) -> str:
    """What an empty dated list or report says when it shows a date window, or "" when it
    does not. ``period`` is (date_from, date_to, all_time_url); None or no dates means the
    view is not windowed, so the caller's own first-run message stands."""
    if not period or not (period[0] or period[1]):
        return ""
    return sentence("filter.empty_period", lang, date_from=period[0] or EMPTY, date_to=period[1] or EMPTY)


def period_all_time_link(period: tuple[str, str, str], lang: str | None = None, cls: str | None = None) -> FT:
    return A(t("filter.all_time", lang), href=safe_url(period[2]), cls=cls)


def period_empty_note(period: tuple[str, str, str] | None, lang: str | None = None) -> FT | str:
    """A report's empty state for a date window: the window and a link to All time, so
    records dated outside it never read as missing."""
    text = period_empty_text(period, lang)
    if not text:
        return ""
    return P(text, " ", period_all_time_link(period, lang), cls="empty-state")


# A journal line's party picker: every contact, and no add-new. The forms that
# post to a control account by hand share one search URL and one option shape, so
# a party chosen on the reconciliation screen is the same party the manual entry
# form would have chosen. There is nowhere on either form to finish creating a
# contact, and a half-made one would be a party no statement could ever show.
PARTY_SEARCH_URL = "/contacts/search-options?contact_type=all&add_new=0"

# Parties drawn into a picker before anything is typed. Where the list opens, not
# the limit of what can be chosen: typing searches the whole list server-side.
PARTY_PRELOAD = 50


def party_options(contacts: list[dict]) -> list[tuple[str, str]]:
    """Contacts as picker options, labelled with the side of the books they sit on."""
    return [
        (c["id"], f"{c.get('name', '')} ({c.get('contact_type') or 'customer'})")
        for c in contacts if c.get("id")
    ]


def searchable_select(
    name: str,
    options: list[str | tuple[str, str] | tuple[str, str, str]],
    value: str = "",
    placeholder: str = "",
    cls_extra: str = "",
    allow_custom: bool = False,
    custom_hint: str = "",
    search_url: str = "",
    multiple: bool = False,
    values: list[str] | None = None,
    count_label: str = "",
    aria_label: str = "",
    autofocus: bool = False,
    record_type: str = "",
    *, input_id: str | None = None,
    **htmx_attrs,
) -> FT:
    """
    Combobox-style searchable select for datasets with >10 options (rule i).
    Renders a visible text input + hidden value input + floating option list.
    Works with the initCombobox() JS in shell.py (no build step).

    options: list of strings OR list of (value, label) tuples. A (value, label, search)
        tuple also names text the box finds the option by besides its label (GEN-110).
    allow_custom: if True, user can type a value not in the list (saved as-is).
    custom_hint: the note shown when typed text still matches several options, for a box
        whose custom values follow a rule; defaults to offering Enter to add the text as typed.
    search_url: if set, enables server-side search. The text input sends hx-get
        requests to this URL with ?q=<typed>, replacing the option list via HTMX.
        When q is empty the JS restores the original static options.
    multiple: if True, options toggle instead of replacing and every selection is
        submitted under the same name, so the server reads a repeated key. Pass the
        current selection as `values`. Callers that leave this off render exactly
        what they rendered before it existed.
    count_label: summary shown in the closed input when several are selected;
        "{n}" is replaced with the count. Defaults to the same `label.n_selected`
        the bulk toolbar counts with, so a caller passes one only to say something
        other than "N selected".
    aria_label: accessible name for the visible input, for a control whose only label
        would otherwise be a column header the screen reader does not read with it.
    autofocus: focus the visible input when it is swapped in, as an inline-edit cell does.
    htmx_attrs: HTMX attributes forwarded to the hidden input (hx_get, hx_target, etc.)
    """
    placeholder = placeholder or t("table.search_or_select")
    count_label = count_label or t("label.n_selected")
    normalized = [
        (o, o) if isinstance(o, str) else (o[0], o[1])
        for o in options
    ]
    search_by_value = {o[0]: o[2] for o in options if not isinstance(o, str) and len(o) > 2}
    selected = list(values or [])
    label_by_value = {val: lbl for val, lbl in normalized}
    # Current label for display
    if multiple:
        if len(selected) == 1:
            display_label = label_by_value.get(selected[0], selected[0])
        elif selected:
            display_label = count_label.replace("{n}", str(len(selected)))
        else:
            display_label = ""
    else:
        display_label = next((lbl for val, lbl in normalized if val == value), value)

    def _opt_cls(val: str) -> str:
        # "__"-prefixed values are action options (add-new, scope toggles): pinned so they
        # survive typing/filtering; "__new__" additionally gets the add-new styling.
        cls = "combobox-option"
        if val.startswith("__"):
            cls += " combobox-option--pinned"
        if val.startswith("__new__"):
            cls += " combobox-option--new"
        return cls

    if multiple:
        chosen = set(selected)
        opt_els = [
            Div(label,
                cls=_opt_cls(val) + (" combobox-option--selected" if val in chosen else ""),
                data_value=val, data_search=search_by_value.get(val), role="option")
            for val, label in normalized
        ]
    else:
        opt_els = [Div(label, cls=_opt_cls(val), data_value=val, data_search=search_by_value.get(val), role="option")
                   for val, label in normalized]
    opt_els.append(Div(t("msg.no_results"), cls="combobox-option combobox-option--empty", style="display:none"))

    record_type = record_type or ({"contact_id": "contact", "customer_id": "contact", "supplier_id": "contact",
                                  "commission_contact_id": "contact", "item_id": "item"}.get(name, ""))
    prefixes = {"contact": "/contacts/", "item": "/inventory/", "doc": "/docs/", "list": "/lists/"}
    record_prefix = prefixes.get(record_type, "") if not multiple else ""
    jump = None
    if record_prefix:
        from urllib.parse import quote
        selected_record = bool(value and not value.startswith("__"))
        jump = A(icon("eye"), href=safe_url(record_prefix + quote(value, safe="")) if selected_record else None,
                 hidden=not selected_record, cls="combobox-record-link", target="_blank", rel="noopener",
                 **tip_attrs(t("documents.view_item_details") if record_type == "item" else t("ai.open_record"), label=True))
    wrap_attrs: dict = {"cls": "combobox-wrap"}
    if record_prefix:
        wrap_attrs["data_record_prefix"] = record_prefix
    if allow_custom:
        wrap_attrs["data_allow_custom"] = "true"
    if custom_hint:
        wrap_attrs["data_custom_hint"] = custom_hint
    if multiple:
        wrap_attrs["data_multiple"] = "true"
        wrap_attrs["data_count_label"] = count_label
        wrap_attrs["data_empty_label"] = placeholder
    if search_url:
        wrap_attrs["data_search_url"] = "1"
        wrap_attrs["hx_get"] = search_url
        wrap_attrs["hx_trigger"] = "input from:.combobox-input changed delay:300ms"
        wrap_attrs["hx_target"] = "find .combobox-list"
        wrap_attrs["hx_swap"] = "innerHTML"
        wrap_attrs["hx_include"] = "find .combobox-input"

    text_input_extra: dict = {"id": input_id} if input_id else {}
    if search_url:
        text_input_extra["name"] = "q"
    # The visible input is the control a screen reader lands on, so the accessible
    # name belongs there rather than on the hidden value input.
    if aria_label:
        text_input_extra["aria_label"] = aria_label
    if autofocus:
        text_input_extra["autofocus"] = True
    # ARIA combobox semantics (rule i): a screen reader announces this as a
    # combobox owning a popup listbox. The dynamic wiring - aria-controls to the
    # list id, aria-expanded on open/close, aria-activedescendant to the focused
    # option - is done by initCombobox() in shell.py, which owns the unique ids.
    text_input_extra["role"] = "combobox"
    text_input_extra["aria_expanded"] = "false"
    text_input_extra["aria_haspopup"] = "listbox"
    text_input_extra["aria_autocomplete"] = "list"

    if multiple:
        # The bag carries the submitted values; the sibling hidden input carries no
        # value of its own and exists only so the JS can read the field name.
        return Div(
            Input(type="text", cls=f"combobox-input {cls_extra}".strip(),
                  value=display_label, placeholder=placeholder, autocomplete="off", **text_input_extra),
            Input(type="hidden", data_name=name, value="", **htmx_attrs),
            Div(*[Input(type="hidden", name=name, value=v,
                        data_label=label_by_value.get(v, v)) for v in selected],
                cls="combobox-selected"),
            Div(*opt_els, cls="combobox-list", role="listbox"),
            **wrap_attrs,
        )

    return Div(
        Input(type="text", cls=f"combobox-input {cls_extra}".strip(),
              value=display_label, placeholder=placeholder, autocomplete="off", **text_input_extra),
        Input(type="hidden", name=name, data_name=name, value=value, **htmx_attrs),
        Div(*opt_els, cls="combobox-list", role="listbox"),
        jump,
        **wrap_attrs,
    )


def paired_display_cell(
    entity_id: str,
    primary_field: str,
    primary_value,
    secondary_field: str,
    secondary_value,
    primary_type: str = "text",
    secondary_type: str = "text",
    primary_options: list[str] | None = None,
    secondary_options: list[str] | None = None,
    format_fn=None,
    primary_editable: bool = True,
    secondary_editable: bool = True,
    hide_empty_secondary: bool = False,
) -> FT:
    """Combined cell showing two separately dbl-click-editable values in one TD.

    Used for quantity+sell_by and weight+weight_unit so they share a column; the
    secondary value is the unit, shown through ``display_unit``.
    Each span is independently double-click-to-edit via the paired-edit endpoint,
    which returns an editable_cell whose restore_url points back to paired-display.

    format_fn: optional callable(value) -> str for formatting the primary value.
    When provided, it is used instead of str(). Callers supply unit-aware formatters
    (e.g. format_qty) without coupling this generic component to inventory logic.
    primary_editable / secondary_editable: when False the corresponding value renders
    as a plain, non-clickable span - no dblclick trigger, no edit affordance. The
    sell unit gates on the same edit_inventory_amounts permission as the amount it
    pairs with, because changing the unit rewrites the amount.
    """
    pri_edit = f"/api/items/{entity_id}/field/{primary_field}/paired-edit?peer={secondary_field}"
    sec_edit = f"/api/items/{entity_id}/field/{secondary_field}/paired-edit?peer={primary_field}"
    if primary_value not in (None, ""):
        pri_disp = format_fn(primary_value) if format_fn is not None else str(primary_value)
    else:
        pri_disp = EMPTY
    sec_disp = display_unit(secondary_value) if secondary_value not in (None, "") else EMPTY
    both_empty = pri_disp == EMPTY and sec_disp == EMPTY
    pri_span = (
        Span(
            pri_disp,
            cls="paired-primary",
            hx_get=pri_edit,
            hx_target="closest td",
            hx_swap="outerHTML",
            hx_trigger="dblclick",
        )
        if primary_editable
        else Span(pri_disp, cls="paired-primary paired-primary--readonly")
    )
    if hide_empty_secondary and sec_disp == EMPTY and not both_empty:
        sec_disp = icon("pencil", size=0.75) if secondary_editable else ""
    sec_span = (
        Span(
            sec_disp,
            cls="paired-secondary",
            hx_get=sec_edit,
            hx_target="closest td",
            hx_swap="outerHTML",
            hx_trigger="dblclick",
        )
        if secondary_editable
        else Span(sec_disp, cls="paired-secondary paired-secondary--readonly")
    )
    # Nothing to pair yet: one mark, which opens the primary editor (rule k), not "-- --".
    parts = (pri_span,) if both_empty else (pri_span, Span(" ", cls="paired-sep"), sec_span)
    return Td(
        *parts,
        cls=f"cell cell--paired",
        data_col=primary_field,
    )


def purchase_display_cell(
    entity_id: str,
    pu_val,
    cf_val,
    sb_val,
) -> FT:
    """Cell showing purchase_unit → cf_val sell_by (tertiary read-only).

    purchase_unit and purchase_conversion_factor are dbl-click editable;
    sell_by is read-only in this column (edit via the Qty column).
    """
    pu_edit = f"/api/items/{entity_id}/field/purchase_unit/paired-edit"
    cf_edit = f"/api/items/{entity_id}/field/purchase_conversion_factor/paired-edit"
    pu_disp = display_unit(pu_val) if pu_val not in (None, "") else EMPTY
    cf_disp = str(cf_val) if cf_val not in (None, "") else EMPTY
    sb_disp = display_unit(sb_val) if sb_val not in (None, "") else EMPTY
    pu_span = Span(
        pu_disp,
        cls="paired-primary",
        hx_get=pu_edit,
        hx_target="closest td",
        hx_swap="outerHTML",
        hx_trigger="dblclick",
    )
    # No purchase unit: nothing converts yet, so one mark that opens the unit editor, not "-- → 1 --".
    parts = (pu_span,) if pu_val in (None, "") else (
        pu_span,
        Span(" → ", cls="paired-sep", data_tip=t("table.purchase_unit_conversion_hint")),
        Span(
            cf_disp,
            cls="paired-secondary",
            hx_get=cf_edit,
            hx_target="closest td",
            hx_swap="outerHTML",
            hx_trigger="dblclick",
        ),
        Span(" ", cls="paired-sep"),
        Span(sb_disp, cls="paired-tertiary cell-readonly"),
    )
    return Td(
        *parts,
        cls="cell cell--paired cell--conversion",
        data_col="purchase_unit",
    )


# MIXED_VALUE ("Mixed") is the reserved SYSTEM value for a field whose sources disagreed — e.g. a
# merge of items whose dropdown or custom attribute differed. It is never part of a field's configured
# options, but a select holding it must still render and count as a real value instead of matching no
# option and showing empty. These helpers make that work without polluting the configured option list.
def _is_mixed(value) -> bool:
    return str(value or "").strip().casefold() == MIXED_VALUE.casefold()


def _options_with_mixed(options: list, value) -> list:
    """Append a ('Mixed', 'Mixed') option when the cell value is the reserved 'Mixed' sentinel and the
    field's options don't already include it — so a merged select renders as Mixed, not empty."""
    if not _is_mixed(value):
        return options
    def _opt_val(o):
        return o[0] if isinstance(o, tuple) else o
    if any(_is_mixed(_opt_val(o)) for o in options):
        return options
    return list(options) + [(MIXED_VALUE, MIXED_VALUE)]


def editable_cell(
    entity_id: str,
    field: str,
    value,
    cell_type: str = "text",
    options: list[str] | None = None,
    allow_custom: bool = False,
    custom_hint: str = "",
    restore_url: str | None = None,
    label_map: dict | None = None,
    placeholder: str | None = None,
    patch_url: str | None = None,
    aria_label: str | None = None,
    cls_extra: str = "",
    searchable: bool = False,
    opened: str | None = None,
    opened_version: int | None = None,
    include: str = "",
    extra_vals: dict | None = None,
) -> FT:
    """Table cell in edit mode. Fires HTMX PATCH on blur/change, swaps itself back to display_cell.
    label_map: optional {slug: display_name} - if set, select renders option labels from map.
    placeholder: optional grey hint text for empty number/text inputs (e.g. a suggested value).
                 It is a hint only - never submitted - so the stored value is unaffected.
    patch_url: where the edit saves to. Defaults to the item field route, so a caller that
               owns its own REST surface (a module) points the cell at its own endpoint.
    aria_label: accessible name for the control. A cell editor replaces the cell it sits
               in, so the column header is no longer beside it once the editor opens.
    searchable: a select is the searchable combobox however few options it holds now,
               for a list that could hold more than ten.
    custom_hint: passed to searchable_select for an allow-custom box whose typed values follow a rule.
    opened:    the text the editor opened with, sent back beside the value (a cost cell's save is
               read against it).
    opened_version: the item version the editor opened on, sent back beside ``opened`` (a cost
               cell's save is refused once the item has moved).
    include:   a selector of more inputs the save sends beside the value (a list cell sends the
               fingerprint of the list its table rendered).
    extra_vals: fields saved together with the value (the sell unit a quantity is given in)."""
    # Grey hint for empty inputs (e.g. a reorder suggestion). Kept separate from `value`
    # so it can never be saved: HTML placeholder is shown only while the input is empty and
    # is never part of the submitted form data.
    _ph = {"placeholder": str(placeholder)} if placeholder not in (None, "") else {}
    _aria = {"aria_label": str(aria_label)} if aria_label not in (None, "") else {}
    display_val = str(value) if value is not None else ""
    if cell_type == "number" and display_val:
        display_val = _normalize_number_str(display_val)
    if cell_type == "text" and "\n" in display_val:
        cell_type = "textarea"  # a single-line box would drop the line break
    patch_url = patch_url or f"/api/items/{entity_id}/field/{field}"
    # ESC restores from the same field route it saves to, so pointing the cell at another
    # REST surface moves both halves together instead of leaving the restore on core's.
    restore_url = restore_url or f"{patch_url}/display"
    vals = {**({} if opened is None else {"opened": opened}),
            **({} if opened is None or opened_version is None else {"opened_version": opened_version}),
            **(extra_vals or {})}
    swap = dict(hx_patch=patch_url, hx_target="closest td", hx_swap="outerHTML",
                hx_include=f"this,{include}" if include else "this",
                **({"hx_vals": json.dumps(vals)} if vals else {}))
    # Apply label_map to options for selects; a (value, label) option already has its label.
    if options is not None and label_map:
        options = [(o, label_map.get(o, o)) if isinstance(o, str) else o for o in options]
    # ESC cancel: prevent onblur from also firing by setting a flag before removing focus.
    # Enter: trigger blur to save.
    # ESC: the restore request targets the cell, so the global htmx handler snapshots
    # the table's scroll position before it and restores it when it settles.
    cell = {"url": str(restore_url)}
    escape_js = call("celerpCellKey", THIS, EVENT, {**cell, "enter": "trigger"})
    blur_restore_js = call("celerpCellBlur", THIS, cell)
    # Typed editors save on blur only a value changed from the one they opened with; leaving
    # an untouched editor restores the cell, so opening one and moving on never writes.
    # The opening value is read from the box on its first focus, not from the HTML value:
    # a text input drops line breaks, so the two differ before anything is typed.
    blur_save = dict(
        onfocus="if(this._v===undefined)this._v=this.value",
        hx_trigger="blur[this.value!==this._v] delay:200ms",
        onblur=call("celerpCellBlur", THIS, {**cell, "when": "unchanged"}),
    )
    # ESC handler for combobox wrapper (keydown bubbles up from the inner input)
    combobox_escape_js = call("celerpCellKey", THIS, EVENT, cell)

    if cell_type in ("select", "status") and options is not None:
        options = _options_with_mixed(options, display_val)
        if len(options) > _SEARCHABLE_THRESHOLD or allow_custom or searchable:
            # Searchable combobox for large option sets or allow-custom fields
            input_el = Div(
                searchable_select(
                    name="value",
                    options=options,
                    value=display_val,
                    allow_custom=allow_custom,
                    custom_hint=custom_hint,
                    autofocus=True,
                    hx_patch=patch_url,
                    hx_target="closest td",
                    hx_swap="outerHTML",
                    hx_trigger="change",
                    **_aria,
                ),
                cls="cell-input-wrap",
                onkeydown=combobox_escape_js,
            )
        else:
            _opt_items = [(o, o) if isinstance(o, str) else o for o in options]
            input_el = Select(
                # Offer a selectable blank "(clear)" option so a SET optional select can be unset
                # (issue #202); `status` stays required. When empty, show a disabled placeholder.
                *([Option(t("table.select_clear_option"), value="")] if (display_val and cell_type == "select")
                  else [] if display_val
                  else [Option("", value="", disabled=True, selected=True)]),
                *[Option(lbl, value=val, selected=(val == display_val)) for val, lbl in _opt_items],
                name="value",
                **swap, **_aria,
                hx_trigger="change",
                cls=f"cell-input cell-input--{cell_type}",
                autofocus=True,
                onkeydown=escape_js,
                onblur=blur_restore_js,
            )
    elif cell_type in ("money", "weight", "rate"):
        # A rate (unit price) may carry more precision than a money amount, so don't constrain the
        # input step to whole cents - accept any precision and normalise on the server (GDR 2e).
        step = {"money": "0.01", "weight": "0.001"}.get(cell_type, "any")
        input_el = Input(
            type="number", name="value", value=display_val, step=step,
            **swap, **_ph, **_aria, **blur_save,
            cls="cell-input cell-input--number",
            autofocus=True,
            onkeydown=escape_js,
        )
    elif cell_type == "date":
        # Native date picker: saving on `change` is what a picker gives us (there is no
        # meaningful blur-to-save for a calendar popup), and blur restores the display cell
        # so an opened-but-untouched editor never sticks. Same pair the select branch uses.
        input_el = Input(
            type="date", name="value", value=display_val[:10],
            **swap, **_aria,
            hx_trigger="change",
            cls="cell-input",
            autofocus=True,
            onkeydown=escape_js,
            onblur=blur_restore_js,
        )
    elif cell_type == "textarea":
        # Multi-line editor: Enter inserts a newline (not save), Esc cancels, blur saves.
        textarea_escape_js = call("celerpCellKey", THIS, EVENT, cell)
        input_el = Textarea(
            display_val, name="value", **swap, **_aria, **blur_save,
            cls="cell-input cell-textarea-input", rows="5",
            autofocus=True,
            onkeydown=textarea_escape_js,
        )
    elif cell_type == "bool":
        # Toggle: send "true"/"false" on change
        is_true = display_val.lower() in ("true", "1", "yes")
        input_el = Select(
            Option(t("settings.no"), value="false", selected=not is_true),
            Option(t("settings.yes"), value="true", selected=is_true),
            name="value",
            **swap, **_aria,
            hx_trigger="change",
            cls="cell-input cell-input--select",
            autofocus=True,
            onkeydown=escape_js,
            onblur=blur_restore_js,
        )
    else:
        input_el = Input(
            type="text", name="value", value=display_val,
            **swap, **_ph, **_aria, **blur_save,
            cls="cell-input",
            autofocus=True,
            onkeydown=escape_js,
        )

    return Td(input_el, cls=f"cell cell--editing cell--{cell_type}{(' ' + cls_extra) if cls_extra else ''}")


def _normalize_number_str(s: str) -> str:
    """Format a numeric string for display and editing: drop .0 for integers and keep
    every digit of a real number, so an editor opened on a value holds exactly that value.
    Text that is not a finite number (a refused entry such as "inf" or "1e309") stays as typed."""
    try:
        n = to_float(s)
    except (ValueError, TypeError):
        return s
    return plain_number(n) if math.isfinite(n) else s


def _display_val(value, cell_type: str, currency: str | None = None,
                 status_doc: tuple[str, str] | None = None, domain: str | None = None) -> FT:
    """Format a value for display. Empty/null → EMPTY constant.

    status_doc: for status cells only - (doc_entity_id, doc_number) of the document
    that caused the status. The badge then reads STATUS: DOC-NUMBER with the number
    linking to the document.
    domain: for status cells only - the enum domain (see display_enum) used to
            translate the raw status value's label; omit when unknown."""
    s = str(value).strip() if value is not None else ""
    if cell_type == "bool":
        is_true = str(value).strip().lower() in ("true", "1", "yes")
        return Span(t("settings.yes") if is_true else t("settings.no"),
                    cls="badge badge--yes" if is_true else "badge badge--no")
    if cell_type == "status":
        badge_cls = f"badge badge--{s.lower().replace(' ', '-')}" if s else ""
        label = display_enum(s, domain) if s else ""
        if s and status_doc:
            doc_id, doc_number = status_doc
            return Span(label, ": ", A(doc_number, href=safe_url(doc_href(doc_id)), cls="badge__doc-link"), cls=badge_cls)
        return Span(label or EMPTY, cls=badge_cls)
    if cell_type == "money":
        try:
            return Span(fmt_money(s, currency), cls="cell-money") if s else not_set_mark()
        except ValueError:
            return not_set_mark()
    if cell_type == "rate":
        return Span(fmt_rate(s, currency), cls="cell-money") if s else not_set_mark()
    if cell_type == "number":
        if not s:
            return not_set_mark()
        return Span(_normalize_number_str(s), cls="cell-number")
    if cell_type == "date":
        # Store may hold a full timestamp; the cell shows the day, matching _fmt("date").
        return Span(s[:10], cls="cell-text") if s else not_set_mark()
    if cell_type == "weight":
        return Span(f"{s} ct", cls="cell-weight") if s else not_set_mark()
    if cell_type == "tags":
        tags = value if isinstance(value, list) else []
        return Span(*[Span(t, cls="tag-pill tag-pill--sm") for tag in tags]) if tags else not_set_mark()
    if cell_type == "image":
        if s:
            return Img(src=safe_url(s), cls="cell-thumbnail", loading="lazy", alt="")
        return Span("＋", cls="cell-image-empty", data_tip=t("table.drop_image_upload_hint"))
    if cell_type == "textarea":
        # Multi-line text: preserve line breaks on display (CSS white-space: pre-wrap).
        return Span(s, cls="cell-textarea") if s else not_set_mark()
    return Span(s, cls="cell-text") if s else not_set_mark()


def display_cell(
    entity_id: str,
    field: str,
    value,
    cell_type: str = "text",
    options: list[str] | None = None,
    editable: bool = True,
    currency: str | None = None,
    link_href: str | None = None,
    edit_url: str | None = None,
    label_map: dict | None = None,
    placeholder: str | None = None,
    status_doc: tuple[str, str] | None = None,
    cls_extra: str = "",
    domain: str | None = None,
) -> FT:
    """Read-only cell. Double-click-to-edit fires HTMX GET to fetch editable_cell.
    Image cells support drag-and-drop upload in addition to click.
    link_href: if set, renders cell value as a clickable hyperlink (e.g. SKU -> detail page).
    edit_url: custom HTMX GET URL for editing this cell. Overrides the default
              ``/api/items/{entity_id}/field/{field}/edit`` pattern.
    label_map: optional {slug: display_name} dict - if set, display_val shows the mapped name.
    placeholder: optional grey hint shown ONLY when the cell is empty (e.g. a suggested
                 reorder value). It is display-only guidance, never a stored value; the cell
                 stays click-to-edit and saving still uses whatever the user types.
    status_doc: status cells only - (doc_entity_id, doc_number) of the causing document,
                rendered inside the badge as a link (see _display_val).
    domain: status cells only - the enum domain (see display_enum) used to translate
            the raw status value's label; omit when the caller doesn't know one."""
    _x = f" {cls_extra}" if cls_extra else ""
    display_value = label_map.get(value, value) if label_map and value is not None else value
    # Normalize the reserved conflict sentinel to the canonical "Mixed" for any cell that can carry it
    # (dropdowns AND custom/free attributes left after a merge), so legacy/any-case values read alike.
    if _is_mixed(value):
        display_value = MIXED_VALUE
    inner = _display_val(display_value, cell_type, currency, status_doc=status_doc, domain=domain)
    # Empty cell + a suggestion -> show it greyed (a hint, not a stored value). The
    # edit trigger below is unchanged, so the cell stays fully editable.
    if placeholder not in (None, "") and (value is None or str(value).strip() in ("", EMPTY)):
        inner = Span(str(placeholder), cls="cell-suggestion", style="color:#9aa0a6;",
                     data_tip=t("table.suggested_value_hint"))
    _edit = edit_url or f"/api/items/{entity_id}/field/{field}/edit"
    _safe_id = entity_id.replace(":", "-")
    _safe_field = re.sub(r"[^A-Za-z0-9_-]", "_", field)
    _cell_id = f"cell-{_safe_id}-{_safe_field}"

    if not editable:
        # Only render hyperlink when there's actual content (not empty/placeholder)
        if link_href and value is not None and str(value).strip() and str(value).strip() != EMPTY:
            return Td(A(inner, href=safe_url(link_href), cls="table-link"), id=_cell_id, cls=f"cell cell--{cell_type}{_x}", data_col=field)
        return Td(inner, id=_cell_id, cls=f"cell cell--{cell_type}{_x}", data_col=field)

    if cell_type == "image":
        # Drop zone: the hidden file input carries both click-to-pick and dropped
        # files (the shell's drop handler assigns them to it) to the thumbnail upload.
        return Td(
            inner,
            Input(
                type="file",
                name="file",
                accept="image/*",
                cls="cell-image-input",
                hx_post=f"/api/items/{entity_id}/thumbnail",
                hx_encoding="multipart/form-data",
                hx_target=f"#img-cell-{entity_id.replace(':', '-')}",
                hx_swap="outerHTML",
                style="display:none",
                id=f"img-input-{entity_id.replace(':', '-')}",
            ),
            id=f"img-cell-{entity_id.replace(':', '-')}",
            cls=f"cell cell--image cell--droppable{_x}",
            data_entity_id=entity_id,
            data_col=field,
            data_tip=t("table.drag_drop_image_upload_hint"),
        )

    if link_href and value is not None and str(value).strip() and str(value).strip() != EMPTY:
        return Td(
            A(inner, href=safe_url(link_href), cls="table-link"),
            id=_cell_id,
            hx_get=_edit,
            hx_target="this",
            hx_swap="outerHTML",
            hx_trigger="dblclick",
            cls=f"cell cell--{cell_type} cell--clickable{_x}",
            data_col=field,
        )

    if field == "sku":
        return Td(
            A(inner, href=f"/inventory/{entity_id}", cls="table-link"),
            id=_cell_id,
            hx_get=_edit,
            hx_target="this",
            hx_swap="outerHTML",
            hx_trigger="dblclick",
            cls=f"cell cell--{cell_type} cell--clickable{_x}",
            data_col=field,
        )

    return Td(
        inner,
        id=_cell_id,
        hx_get=_edit,
        hx_target="this",
        hx_swap="outerHTML",
        hx_trigger="dblclick",
        cls=f"cell cell--{cell_type} cell--clickable{_x}",
        data_col=field,
    )


def not_applicable_cell(entity_id: str, field: str, message: FT | str = "") -> FT:
    """The cell of an attribute the row's category does not define (field_schema.
    out_of_category_keys): a not-applicable mark that, opened like any cell, shows
    ``message``, the refusal a value there would get, instead of an editor."""
    _cell_id = f"cell-{entity_id.replace(':', '-')}-{re.sub(r'[^A-Za-z0-9_-]', '_', field)}"
    return Td(
        message or Span(t("table.not_applicable"), cls="cell-na"),
        id=_cell_id,
        data_tip=t("table.not_applicable_hint"),
        hx_get=f"/api/items/{entity_id}/field/{field}/edit",
        hx_target="this",
        hx_swap="outerHTML",
        hx_trigger="dblclick",
        cls="cell cell--clickable cell--na",
        data_col=field,
    )


def table_columns(schema: list[dict], show_cols: list[str] | None = None,
                  hidden_fields: set | None = None) -> list[dict]:
    """The columns ``data_table`` renders, in order.

    Every schema column is rendered server-side; show_cols only controls the INITIAL JS
    visibility state, and puts those columns first (in declared order), extras following.
    This ensures the column manager can show any column without a round-trip, and page 2 /
    HTMX navigation retains all columns. Fields rendered inside another cell (paired
    secondaries etc.) are dropped."""
    visible = list(schema)
    if show_cols:
        ordered = [f for key in show_cols for f in schema if f["key"] == key]
        rest = [f for f in schema if f["key"] not in show_cols]
        visible = ordered + rest
    if hidden_fields:
        visible = [f for f in visible if f["key"] not in hidden_fields]
    return visible


def match_field_label(field: str, labels: dict[str, str]) -> str:
    """Display label of a searched field: the page's label for it (``field_label`` of its
    schema entry, so a custom field reads as the user named it), else the built-in
    ``field.label.*`` translation, else the key."""
    return labels.get(field) or t_or(f"field.label.{field}", field)


def match_value(record: dict, field: str) -> str | None:
    """The record's value of a searched field as text (numbers without a trailing .0), or
    None when the record does not carry it (e.g. hidden by role visibility)."""
    raw = record.get(field)
    if raw is None or raw == "":
        return None
    return format(raw, "g") if isinstance(raw, (int, float)) else str(raw)


def match_reason_text(record: dict, labels: dict[str, str]) -> str | None:
    """Why a searched row matched, as one sentence per reason (q_match), joined by "; ":
    "Matched Barcode: 7436" when the reason is the field's whole value (or its exact
    identifier hit, q_exact), else "Barcode contains 7436". None when no reason names a
    field the row carries, so nothing is ever shown that the row cannot back."""
    parts = []
    for reason in record.get("q_match") or []:
        field, match = reason.get("field") or "", str(reason.get("match") or "")
        value = match_value(record, field) if field and match else None
        if value is None:
            continue
        label = match_field_label(field, labels)
        if record.get("q_exact") == field or value.lower() == match.lower():
            parts.append(t("inventory.search_matched", field=label, value=value))
        else:
            parts.append(t("inventory.search_contains", field=label, value=match))
    return "; ".join(parts) or None


def row_menu(safe_id: str, *items: FT) -> FT:
    """A row's actions behind its ⋮ button, as the last cell of the row. Each item is an
    ``A`` or ``Button`` carrying ``row-menu-item``; ``safe_id`` is unique on the page."""
    return Td(
        Div(
            Button("⋮", cls="row-menu-btn", onclick=call('toggleRowMenu', str(safe_id))),
            Div(*items, cls="row-menu-dropdown", id=f"menu-{safe_id}"),
            cls="row-menu",
        ),
        cls="col-actions",
    )


def data_row(
    row: dict,
    columns: list[dict],
    *,
    entity_type: str = "item",
    currency: str | None = None,
    show_row_menu: bool = True,
    show_checkboxes: bool = True,
    link_fn: dict[str, str] | None = None,
    edit_url_tpl: str | None = None,
    delete_url_tpl: str | None = None,
    cell_renderers: dict | None = None,
    match_labels: dict[str, str] | None = None,
) -> FT:
    """One body row of ``data_table``: checkbox, the search-match cell (when
    ``match_labels`` is given), a cell per column of ``table_columns``, and the row menu.
    Every path that renders or re-renders a row calls this, so a row never differs from
    the one the table drew. Arguments as for ``data_table``."""
    entity_id = row.get("id") or row.get("entity_id", "")
    safe_id = entity_id.replace(":", "-")
    _delete_url = (delete_url_tpl or "/api/items/{entity_id}").format(entity_id=entity_id)
    _confirm_delete_row = t("table.confirm_delete_row")
    action_cell = [] if not show_row_menu else [
        row_menu(
            safe_id,
            A(t("btn.edit"), href=safe_url(f"/{entity_type}/{entity_id}"), cls="row-menu-item"),
            # Only a draft, or one already Deleted, can be deleted (the bulk bar's
            # rule); stock is written off.
            *([Button(t("btn.delete"), cls="row-menu-item row-menu-item--danger",
                      onclick=call("celerpConfirmDelete", _confirm_delete_row, str(_delete_url),
                                   f"#row-{safe_id}"))]
              if str(row.get("status", "") or "").lower() in ("draft", "deleted") else []),
        )
    ]
    status_val = str(row.get("status", "") or "").lower()
    row_read_only = bool(row.get("_row_read_only"))
    # autocomplete off: the stored selection decides the tick, never the browser
    # restoring a form on Back or Forward.
    checkbox_td = [Td(Input(type="checkbox", cls="row-select", name="selected", value=entity_id,
                 autocomplete="off",
                 data_entity_id=entity_id,
                 data_sku=row.get("sku", ""),
                 data_name=row.get("name", ""),
                 data_qty=str(row.get("quantity", 0)),
                 data_weight=str(row.get("weight", "") or ""),
                 data_weight_unit=row.get("weight_unit", ""),
                 data_sell_by=row.get("sell_by", ""),
                 data_status=status_val,
                 data_splitting=None if splitting_allowed(row) else "off",
                 # Why an inventory bulk action cannot take this lot (INV-031), by the rule the
                 # action's own check applies; the bulk menu disables the action and shows the reason.
                 **(_bulk_refusals(row) if entity_type == "inventory" else {}),
                 disabled=row_read_only,
           ), cls="col-checkbox")] if show_checkboxes else []
    row_cls = "data-row data-row--inactive" if status_val in INACTIVE_ITEM_STATUSES else "data-row"
    if str(row.get("inventory_type") or "") == "component":
        row_cls += " data-row--component"  # visual cue for component (raw-material) items
    # Search ranking cue: the row's identifier equals the search term exactly (q_exact,
    # from the inventory search); the match cell's "?" says which field.
    if row.get("q_exact"):
        row_cls += " data-row--exact"
    match_td = []
    if match_labels is not None:
        from ui.components.shell import info_tip
        reason = match_reason_text(row, match_labels)
        match_td = [Td(info_tip(reason, glyph="?") if reason else "", cls="col-match")]
    # Per-row editability escape: a row may carry _row_editable_keys naming fields
    # that render click-to-edit even when the schema marked them read-only
    # (used for draft items, whose amount fields stay authorable until commit).
    row_editable = set(row.get("_row_editable_keys") or ())
    # An attribute the row's category does not define shows a not-applicable mark
    # (_not_applicable_keys, set by the inventory list from field_schema.out_of_category_keys).
    not_applicable = set(row.get("_not_applicable_keys") or ())
    return Tr(
        *checkbox_td,
        *match_td,
        *[
            not_applicable_cell(entity_id, f["key"]) if f["key"] in not_applicable
            else cell_renderers[f["key"]](entity_id, row) if cell_renderers and f["key"] in cell_renderers
            else display_cell(
                entity_id=entity_id,
                field=f["key"],
                value=row.get(f["key"], ""),
                cell_type=f.get("type", "text"),
                options=f.get("options"),
                editable=(f.get("editable", True) or f["key"] in row_editable) and not row_read_only,
                currency=currency,
                link_href=(link_fn[f["key"]].format(id=entity_id) if link_fn and f["key"] in link_fn else None),
                edit_url=(edit_url_tpl.format(id=entity_id, field=f["key"]) if edit_url_tpl else None),
                domain=(f"{entity_type}_status" if f.get("type", "text") == "status" else None),
            )
            for f in columns
        ],
        *action_cell,
        id=f"row-{safe_id}",
        cls=row_cls,
    )


# Cell types that hold figures: their cells and headers sit right, so a header stays over its numbers.
# The class of a cell holding a number, right-aligned.
NUM = "cell--number"
NUMERIC_CELL_TYPES = frozenset({"number", "money", "rate", "weight"})


def data_table(
    schema: list[dict],
    rows: list[dict],
    entity_type: str = "item",
    show_cols: list[str] | None = None,
    layout: dict | None = None,
    sort_key: str = "",
    sort_dir: str = "desc",
    sort_url: str = "",
    extra_params: dict | None = None,
    currency: str | None = None,
    sort_target: str = "#data-table",
    q: str | None = None,
    show_row_menu: bool = True,
    show_checkboxes: bool = True,
    selection_key: str = "celerp_inv_selection",
    link_fn: dict[str, str] | None = None,
    auto_hide_empty: bool = True,
    edit_url_tpl: str | None = None,
    delete_url_tpl: str | None = None,
    cell_renderers: dict | None = None,
    hidden_fields: set | None = None,
    column_filters: dict | None = None,
    match_labels: dict[str, str] | None = None,
) -> FT:
    """
    Dynamic spreadsheet table. Headers from schema (never hardcoded), rows from API.
    sort_key/sort_dir: current sort state for column header indicators.
    sort_target: HTMX swap target for sort header clicks. Use '#inventory-content' to
                 refresh tabs+cards+table together; use '#data-table' for table-only refreshes.
    sort_url: base URL for sort links (e.g. /inventory/search).
    q: active search query; when non-empty and rows is empty, shows a targeted "no results" message.
    show_checkboxes: render row-select checkboxes (default True). Set False for tables without bulk actions.
    link_fn: dict mapping field keys to URL templates with ``{id}`` placeholder
             (e.g. ``{"name": "/contacts/{id}"}``). Matched cells render as hyperlinks.
    auto_hide_empty: auto-hide columns where >80% of cells are empty (default True).
    layout: the signed-in user's saved column setup for this table ({vis, order, widths}).
                     Set False when schema already defines the right visible set.
    edit_url_tpl: URL template for cell editing, with ``{id}`` and ``{field}`` placeholders
                  (e.g. ``"/contacts/{id}/field/{field}/edit"``). Overrides the default
                  ``/api/items/{id}/field/{field}/edit`` for all editable cells.
    delete_url_tpl: URL template for row-menu delete, with ``{entity_id}`` placeholder
                    (e.g. ``"/api/items/{entity_id}"``). Defaults to ``/api/items/{entity_id}``.
    match_labels: display labels by field key for a searched list; when given, a leading
                  column after the checkbox holds each row's "?" match reason
                  (``match_reason_text``).
    """
    visible = table_columns(schema, show_cols, hidden_fields)
    if not rows:
        if q and q.strip():
            return Div(
                P(t("table.no_results_for_query", q=q.strip()), cls="search-empty--table"),
                cls="empty-state",
                id="data-table",
            )
        return Div(
            P(t("msg.no_items"), cls="empty-state-msg"),
            cls="empty-state",
            id="data-table",
        )

    def _th(f: dict) -> FT:
        key = f["key"]
        default_width = _DEFAULT_COL_WIDTHS.get(key, _DEFAULT_COL_WIDTHS["_attr_default"])
        th_style = f"width:{int(default_width)}px"
        spec = (column_filters or {}).get(key)
        funnel = _filter_funnel_btn(spec["param"], spec["options"], spec.get("selected"),
                                    field_label(f)) if spec else ""
        th_cls = (f"col-{key}" + (" colfilter-th" if spec else "")
                  + (" cell--number" if f.get("type") in NUMERIC_CELL_TYPES else ""))
        if sort_url and f.get("sortable", True):
            params = {**(extra_params or {}), "sort": key}
            new_dir = "asc" if (sort_key == key and sort_dir == "desc") else "desc"
            params["dir"] = new_dir
            query = "&".join(f"{k}={v}" for k, v in params.items() if v not in ("", None))
            indicator = ""
            if sort_key == key:
                indicator = " ▲" if sort_dir == "asc" else " ▼"
            return Th(
                A(field_label(f), indicator, href="#",
                  hx_get=f"{sort_url}?{query}" if query else sort_url,
                  hx_target=sort_target,
                  hx_swap="outerHTML",
                  hx_push_url="true",
                  cls="sort-link"),
                funnel,
                cls=th_cls, data_key=key, draggable="true",
                data_tip=t("table.drag_to_reorder_columns"),
                style=th_style,
            )
        return Th(field_label(f), funnel, cls=th_cls, data_key=key, draggable="true",
                   data_tip=t("table.drag_to_reorder_columns"), style=th_style)

    checkbox_th = [Th(Input(type="checkbox", id="select-all-rows", aria_label=t("label.select_all")), cls="col-checkbox")] if show_checkboxes else []
    header = Thead(Tr(
        *checkbox_th,
        *([] if match_labels is None else [Th("", cls="col-match")]),
        *[_th(f) for f in visible],
        *([] if not show_row_menu else [Th("", cls="col-actions")]),
    ))

    def _row(row: dict) -> FT:
        return data_row(row, visible, entity_type=entity_type, currency=currency,
                        show_row_menu=show_row_menu, show_checkboxes=show_checkboxes,
                        link_fn=link_fn, edit_url_tpl=edit_url_tpl, delete_url_tpl=delete_url_tpl,
                        cell_renderers=cell_renderers, match_labels=match_labels)

    # JS: smart column defaults + the user's saved column setup + drag-to-resize
    import json as _json
    # Default visibility: show_cols if provided (user/saved selection), else schema show_in_table.
    # Columns not in show_cols start hidden but are fully rendered in DOM so JS can toggle them.
    if show_cols:
        _schema_defaults = {f["key"]: (f["key"] in show_cols) for f in visible}
    else:
        _schema_defaults = {f["key"]: f.get("show_in_table", True) for f in visible}
    # Map primary_key → [virtual_key, ...] so drag and restore both move virtual cols with their primary.
    # Virtual total always follows its paired unit-price column (the primary).
    _virtual_followers: dict[str, list[str]] = {}
    for f in schema:
        if f.get("virtual") and f.get("paired_with"):
            paired = f["paired_with"]
            key = f["key"]
            _virtual_followers.setdefault(paired, []).append(key)
    _js = """
(function(){
  var CFG = JSON.parse(document.currentScript.dataset.cfg);
  var COLS = celerpColumns(CFG.entityType, CFG.layout);
  var SCHEMA_DEFAULTS = CFG.schemaDefaults;
  // Virtual columns that must move with their primary (e.g. cost_price_total follows cost_price)
  var VIRTUAL_FOLLOWERS = CFG.virtualFollowers;
  var table = document.getElementById('data-table');
  if (!table) return;
  var ths = Array.from(table.querySelectorAll('thead th[data-key]'));
  var rows = Array.from(table.querySelectorAll('tbody tr.data-row'));

  var AUTO_HIDE = CFG.autoHide;

  // Detect empty columns (>80% null/dash cells in tbody)
  var colEmpty = {};
  if (AUTO_HIDE) {
    ths.forEach(function(th, idx) {
      var key = th.dataset.key;
      var total = rows.length;
      if (total === 0) return;
      var col_idx = Array.from(th.parentNode.children).indexOf(th);
      var empty = rows.filter(function(tr) {
        var td = tr.cells[col_idx];
        if (!td) return true;
        var txt = td.textContent.trim();
        return !txt || txt === '--';
      }).length;
      colEmpty[key] = total > 0 && (empty / total > 0.8);
    });
  }

  // Load persisted prefs or compute smart defaults
  var prefs;
  prefs = COLS.get('vis') && Object.assign({}, COLS.get('vis'));
  if (!prefs) {
    prefs = {};
    ths.forEach(function(th) {
      prefs[th.dataset.key] = AUTO_HIDE ? !colEmpty[th.dataset.key] : (SCHEMA_DEFAULTS[th.dataset.key] !== false);
    });
  } else {
    // Merge: columns not in stored prefs get their schema default
    ths.forEach(function(th) {
      if (!(th.dataset.key in prefs)) {
        prefs[th.dataset.key] = SCHEMA_DEFAULTS[th.dataset.key] !== false;
      }
    });
  }

  // One source for the export link's column list: the columns the table shows, in order.
  window.celerpSyncExportCols = function(t) {
    var keys = Array.from(t.querySelectorAll('thead th[data-key]'))
      .filter(function(th) { return th.style.display !== 'none'; })
      .map(function(th) { return th.dataset.key; });
    document.querySelectorAll('a[href*="/inventory/export/csv"]').forEach(function(a) {
      var url = new URL(a.getAttribute('href'), window.location.origin);
      url.searchParams.set('cols', keys.join(','));
      celerpSetUrl(a, 'href', url.pathname + url.search);
    });
  };

  // Apply visibility — accept optional live table so post-swap calls use the new DOM node
  function applyVis(liveTable) {
    liveTable = liveTable || table;
    // Re-read the page's copy so post-swap calls reflect changes made in the column-manager
    // dropdown (which does not share the in-memory `prefs` of this closure).
    prefs = COLS.get('vis') || prefs;
    var liveRows = Array.from(liveTable.querySelectorAll('tbody tr.data-row'));
    var liveThs = Array.from(liveTable.querySelectorAll('thead th[data-key]'));
    liveThs.forEach(function(th) {
      var key = th.dataset.key;
      var show = prefs[key] !== false;
      th.style.display = show ? '' : 'none';
      liveRows.forEach(function(tr) {
        var td = tr.querySelector('[data-col="' + CSS.escape(key) + '"]');
        if (td) td.style.display = show ? '' : 'none';
      });
    });
    window.celerpSyncExportCols(liveTable);
    COLS.hold('vis', prefs);
  }
  applyVis();
  // Re-apply after HTMX settles so rows added during the swap phase are also covered.
  // Guard with a global flag so repeated IIFE executions (after HTMX swaps) don't
  // accumulate duplicate listeners on document.body.
  window.__celerpVisSettle = window.__celerpVisSettle || new Set();
  if (!window.__celerpVisSettle.has(CFG.entityType)) {
    window.__celerpVisSettle.add(CFG.entityType);
    document.body.addEventListener('htmx:afterSettle', function(e) {
      var tid = e.detail && e.detail.target ? e.detail.target.id || '' : '';
      // The whole content, or one row re-rendered in place (data_row draws every column).
      if (tid === 'inventory-content' || tid.indexOf('row-') === 0) {
        // Re-query the live table after each settle - the old `table` ref may be detached
        var liveTable = document.getElementById('data-table');
        if (liveTable) applyVis(liveTable);
      }
    });
  }

  // Drag-to-resize column headers - widths are saved with the user's column setup
  function loadWidths() { return COLS.get('widths'); }
  function saveWidths() {
    var w = {};
    ths.forEach(function(th) { if (th.style.width) w[th.dataset.key] = th.style.width; });
    COLS.set('widths', w);
  }
  // Restore persisted widths synchronously. A saved width is an explicit px value that needs no
  // committed layout, and applying it before the sticky controller can pin the header is what keeps
  // the frozen header's captured geometry in step with the body for a custom column layout.
  (function() {
    var saved = loadWidths();
    if (saved) ths.forEach(function(th) { if (saved[th.dataset.key]) th.style.width = saved[th.dataset.key]; });
  })();
  ths.forEach(function(th) {
    var handle = document.createElement('div');
    handle.className = 'col-resize-handle';
    th.style.position = 'relative';
    th.appendChild(handle);
    var startX, startW;
    handle.addEventListener('mousedown', function(e) {
      startX = e.pageX;
      startW = th.offsetWidth;
      e.preventDefault();
      e.stopPropagation();
      // Signal an in-progress resize so the sticky-header controller leaves the header alone while
      // dragging (its per-mutation re-pin would otherwise recapture the pre-drag width every pixel).
      document.body.classList.add('col-resizing');
      var scrollWrap = table.closest('.table-scroll-wrap');
      var autoScrollRaf = null;
      function onMove(e2) {
        e2.preventDefault();
        th.style.width = Math.max(40, startW + e2.pageX - startX) + 'px';
        // Auto-scroll the container when dragging near the right edge
        if (scrollWrap) {
          var rect = scrollWrap.getBoundingClientRect();
          var ZONE = 48; // px from edge to trigger auto-scroll
          if (autoScrollRaf) cancelAnimationFrame(autoScrollRaf);
          if (e2.clientX > rect.right - ZONE) {
            var speed = Math.round((e2.clientX - (rect.right - ZONE)) / ZONE * 12) + 2;
            (function scroll() {
              scrollWrap.scrollLeft += speed;
              autoScrollRaf = requestAnimationFrame(scroll);
            })();
          }
        }
      }
      function onUp() {
        document.removeEventListener('mousemove', onMove);
        document.removeEventListener('mouseup', onUp);
        if (autoScrollRaf) cancelAnimationFrame(autoScrollRaf);
        saveWidths();
        document.body.classList.remove('col-resizing');
        // Let the sticky controller recapture the new width once, now the drag is over, so a pinned
        // header re-aligns its body to the dragged column instead of staying at the old geometry.
        window.dispatchEvent(new Event('resize'));
      }
      document.addEventListener('mousemove', onMove);
      document.addEventListener('mouseup', onUp);
    });
  });

  // Drag-and-drop column reorder via HTML5 drag on <th>
  var dragKey = null;
  ths.forEach(function(th) {
    th.addEventListener('dragstart', function(e) {
      dragKey = th.dataset.key;
      e.dataTransfer.effectAllowed = 'move';
      th.classList.add('col-dragging');
    });
    th.addEventListener('dragend', function() {
      th.classList.remove('col-dragging');
      dragKey = null;
      table.querySelectorAll('th[data-key]').forEach(function(t) { t.classList.remove('col-drag-over'); });
    });
    th.addEventListener('dragover', function(e) {
      e.preventDefault();
      e.dataTransfer.dropEffect = 'move';
      table.querySelectorAll('th[data-key]').forEach(function(t) { t.classList.remove('col-drag-over'); });
      th.classList.add('col-drag-over');
    });
    th.addEventListener('drop', function(e) {
      e.preventDefault();
      th.classList.remove('col-drag-over');
      if (!dragKey || dragKey === th.dataset.key) return;
      // Resolve the canonical group: if dragging a virtual, treat its primary as the drag source
      var effectiveDragKey = dragKey;
      for (var pk in VIRTUAL_FOLLOWERS) {
        if (VIRTUAL_FOLLOWERS[pk].indexOf(dragKey) !== -1) { effectiveDragKey = pk; break; }
      }
      // Move TH (and any virtual followers) before the drop target
      var thead_tr = table.querySelector('thead tr');
      var srcTh = thead_tr.querySelector('th[data-key="' + CSS.escape(effectiveDragKey) + '"]');
      if (!srcTh) return;
      thead_tr.insertBefore(srcTh, th);
      // Place virtual followers immediately after the primary
      (VIRTUAL_FOLLOWERS[effectiveDragKey] || []).forEach(function(vk) {
        var vth = thead_tr.querySelector('th[data-key="' + CSS.escape(vk) + '"]');
        if (vth) srcTh.insertAdjacentElement('afterend', vth);
      });
      // Re-order body cells to match header
      var allThs = Array.from(thead_tr.children);
      table.querySelectorAll('tbody tr.data-row').forEach(function(tr) {
        var cells = Array.from(tr.children);
        var newOrder = allThs.map(function(h) {
          var k = h.dataset.key;
          if (!k) return null;
          return cells.find(function(td) { return td.dataset.col === k; });
        }).filter(Boolean);
        // Preserve fixed columns (checkbox, search match, actions) by class
        var checkboxTd = tr.querySelector('.col-checkbox');
        var matchTd = tr.querySelector('.col-match');
        var actionsTd = tr.querySelector('.col-actions');
        var dataTds = newOrder.filter(function(td) {
          return td && td !== checkboxTd && td !== actionsTd;
        });
        var ordered = [];
        if (checkboxTd) ordered.push(checkboxTd);
        if (matchTd) ordered.push(matchTd);
        ordered = ordered.concat(dataTds);
        if (actionsTd) ordered.push(actionsTd);
        ordered.forEach(function(td) { tr.appendChild(td); });
      });
      // Persist new order and notify picker
      var newOrder = Array.from(thead_tr.querySelectorAll('th[data-key]')).map(function(h){return h.dataset.key;});
      COLS.set('order', newOrder);
      document.dispatchEvent(new CustomEvent('celerp:col-reorder', {detail: {order: newOrder}}));
      window.celerpSyncExportCols(table);
      dragKey = null;
    });
  });

  // Apply persisted column order on page load
  var storedOrder = COLS.get('order');
  if (storedOrder && storedOrder.length) {
    var thead_tr = table.querySelector('thead tr');
    var actionsTh = thead_tr.querySelector('.col-actions');
    storedOrder.forEach(function(key) {
      var th2 = thead_tr.querySelector('th[data-key="' + CSS.escape(key) + '"]');
      if (th2 && actionsTh) thead_tr.insertBefore(th2, actionsTh);
      // Place virtual followers immediately after their primary
      (VIRTUAL_FOLLOWERS[key] || []).forEach(function(vk) {
        var vth = thead_tr.querySelector('th[data-key="' + CSS.escape(vk) + '"]');
        if (vth && actionsTh) thead_tr.insertBefore(vth, actionsTh);
      });
    });
    // Re-order tbody to match new header order
    var allThs2 = Array.from(thead_tr.querySelectorAll('th[data-key]'));
    table.querySelectorAll('tbody tr.data-row').forEach(function(tr) {
      var cells = Array.from(tr.children);
      var checkboxTd = tr.querySelector('.col-checkbox');
      var matchTd = tr.querySelector('.col-match');
      var actionsTd = tr.querySelector('.col-actions');
      var dataCells = allThs2.map(function(th2) {
        return cells.find(function(td) { return td.dataset.col === th2.dataset.key; });
      }).filter(Boolean);
      var ordered = [];
      if (checkboxTd) ordered.push(checkboxTd);
      if (matchTd) ordered.push(matchTd);
      ordered = ordered.concat(dataCells);
      if (actionsTd) ordered.push(actionsTd);
      ordered.forEach(function(td) { tr.appendChild(td); });
    });
  }
})();
"""
    _bulk_js = r"""var _CELERP_BULK_CFG=JSON.parse(document.currentScript.dataset.cfg);
var I18N_CONFIRM_MERGE=_CELERP_BULK_CFG.confirmMerge;
var I18N_A_NEW_SKU=_CELERP_BULK_CFG.aNewSku;
var I18N_NEW_DOC_TYPE=_CELERP_BULK_CFG.newDocType;
var I18N_N_SELECTED=_CELERP_BULK_CFG.nSelected;

var CelerpSelection=(function(){
  var KEY=_CELERP_BULK_CFG.selectionKey,VIEW_KEY=KEY+'_view',_map={};
  // A selection belongs to one view of the list (INV-038): the rows its search and filters
  // admit, which the list names on its content box (selection_view). Paging, sorting and column
  // setup show the same view. Another view starts with nothing selected, so no bulk action
  // takes a row the reader cannot see.
  function _view(){
    var el=document.querySelector('[data-selection-view]');
    return el?el.dataset.selectionView:'';
  }
  function _save(){try{sessionStorage.setItem(KEY,JSON.stringify(_map));sessionStorage.setItem(VIEW_KEY,_view())}catch(e){}}
  function _load(){try{_map=JSON.parse(sessionStorage.getItem(KEY)||'{}')}catch(e){_map={}}}
  _load();
  return {
    keepToView:function(){
      var made=null;try{made=sessionStorage.getItem(VIEW_KEY)}catch(e){}
      if(made!==_view()){_map={};_save()}
    },
    add:function(id,meta){_map[id]=meta;_save()},
    remove:function(id){delete _map[id];_save()},
    has:function(id){return id in _map},
    clear:function(){_map={};_save()},
    count:function(){return Object.keys(_map).length},
    ids:function(){return Object.keys(_map)},
    all:function(){return Object.assign({},_map)},
    syncCheckboxes:function(){
      document.querySelectorAll('.row-select').forEach(function(cb){cb.checked=!!_map[cb.value]});
    }
  };
})();
function submitBulkAction(formEl){
  formEl.querySelectorAll('input[name="selected"]').forEach(function(el){el.remove()});
  CelerpSelection.ids().forEach(function(id){
    var inp=document.createElement('input');inp.type='hidden';inp.name='selected';inp.value=id;
    formEl.appendChild(inp);
  });
  return true;
}
function _clearBulkResult(){
  var r=document.getElementById('bulk-action-result');
  if(r) r.replaceChildren();
}
function _resetBulkActions(){
  var sel=document.getElementById('bulk-action-select');
  if(sel) sel.value='';
  var ctx=document.getElementById('bulk-context');
  if(ctx) ctx.replaceChildren();
  _clearBulkResult();
}
function bulkActionChanged(action){
  var ctx=document.getElementById('bulk-context');
  if(!ctx) return;
  ctx.replaceChildren();
  _clearBulkResult();
  var n=CelerpSelection.count();
  // Immediate actions (no context UI)
  if(action==='archive'){
    // Archiving retires the product but leaves any remaining stock on the books. When stock is
    // still held the user must choose (keep on books vs write off) - never a silent ledger move.
    if(_selectedStockedIds().length){_stockGuardChoice(function(){_bulkImmediate('/api/items/bulk/status','bulk_status','archived');});return;}
    celerpConfirm(_CELERP_BULK_CFG.confirmArchive).then(function(yes){if(yes)_bulkImmediate('/api/items/bulk/status','bulk_status','archived');});return;
  }
  if(action==='restore'){
    celerpConfirm(_CELERP_BULK_CFG.confirmRestore).then(function(yes){if(yes)_bulkImmediate('/api/items/bulk/status','bulk_status','available');});return;
  }
  if(action==='expire'){
    // Same guard as archive: an expired item that still holds stock needs the keep/write-off choice.
    if(_selectedStockedIds().length){_stockGuardChoice(function(){_bulkImmediate('/api/items/bulk/expire',null,null);});return;}
    _bulkImmediate('/api/items/bulk/expire',null,null);return;
  }
  if(action==='write_off'){
    _bulkWriteOff();return;
  }
  if(action==='make_available'){
    celerpConfirm(_CELERP_BULK_CFG.confirmMakeAvailable).then(function(yes){if(yes)_bulkImmediate('/api/items/bulk/make-available',null,null);});return;
  }
  if(action==='revert_to_draft'){
    celerpConfirm(_CELERP_BULK_CFG.confirmRevertToDraft).then(function(yes){if(yes)_bulkImmediate('/api/items/bulk/revert-to-draft',null,null);});return;
  }
  if(action==='delete'){
    // The demo items list removes untouched samples outright; elsewhere Delete takes drafts.
    var samples=document.querySelector('#bulk-action-select option[value="delete"][data-samples]');
    celerpConfirm(samples?_CELERP_BULK_CFG.confirmDelete:_CELERP_BULK_CFG.confirmDeleteDrafts).then(function(yes){if(yes)_bulkImmediate('/api/items/bulk/delete',null,null);});return;
  }
  if(action==='restore_deleted'){
    _bulkImmediate('/api/items/bulk/restore-deleted',null,null);return;
  }
  if(action==='duplicate'){
    celerpConfirm(_CELERP_BULK_CFG.confirmDuplicate).then(function(yes){if(yes)_bulkImmediate('/api/items/bulk/duplicate',null,null);});return;
  }
  // Context-driven actions - clone template (includes module actions via mod: prefix)
  // mod: actions use tpl-mod-{action_id} where action_id strips the mod: prefix.
  // The option value and template id must be derived the same way to stay in sync.
  var tplId=action.startsWith('mod:')?'tpl-mod-'+action.slice(4):'tpl-'+action;
  if(action==='send_to') tplId='tpl-send-to';
  var tpl=document.getElementById(tplId);
  if(!tpl) return;
  // Validate selection count constraints
  if(action==='split'&&n!==1){alert(_CELERP_BULK_CFG.splitNeedsOne);return;}
  if(action==='transform'&&n!==1){alert(_CELERP_BULK_CFG.transformNeedsOne);return;}
  if(action==='merge'&&n<2){alert(_CELERP_BULK_CFG.mergeNeedsTwo);return;}
  var clone=tpl.content.cloneNode(true);
  ctx.appendChild(clone);
  // Split: auto-load preview immediately; no qty input needed
  if(action==='split'){
    if(window.htmx) htmx.process(ctx);
    if(typeof bulkSplitAutoLoad==='function') bulkSplitAutoLoad();
    return;
  }
  // Transform: auto-load preview immediately
  if(action==='transform'){
    var ids = CelerpSelection.ids();
    if(!ids.length) return;
    var entityId = ids[0];
    var url = '/api/items/bulk/transform-preview?entity_id=' + encodeURIComponent(entityId);
    htmx.ajax('GET', url, { target: '#bulk-transform-preview', swap: 'innerHTML' })
      .then(function() {
        if (window.htmx) htmx.process(document.getElementById('bulk-transform-preview'));
        if (typeof transformPreviewInit === 'function') transformPreviewInit('bulk-transform-preview-form');
      });
    return;
  }
  // Merge: populate target dropdown with selected items
  if(action==='merge') _populateMergeTargets();
  // Re-process htmx on new content
  if(window.htmx) htmx.process(ctx);
}
function _bulkImmediate(url,extraName,extraValue){
  var form=document.createElement('form');
  CelerpSelection.ids().forEach(function(id){
    var inp=document.createElement('input');inp.type='hidden';inp.name='selected';inp.value=id;
    form.appendChild(inp);
  });
  if(extraName){
    var ex=document.createElement('input');ex.type='hidden';ex.name=extraName;ex.value=extraValue;
    form.appendChild(ex);
  }
  document.body.appendChild(form);
  // Remove the form only after the request completes (see merge handler note) so HX-Trigger
  // events fired on the source element still reach the document-level listeners.
  htmx.ajax('POST',url,{source:form,target:'#bulk-action-result',swap:'outerHTML'})
    .then(function(){form.remove();},function(){form.remove();});
}
function _selectedStockedIds(){
  // Selected items that still hold stock (quantity > 0). Prefer the live rendered qty - an inline
  // edit re-renders the row's checkbox - and fall back to the selection snapshot for rows not on
  // the current page, so the guard is never skipped on stale zero data.
  var all=CelerpSelection.all();
  return Object.keys(all).filter(function(id){
    var cb=document.querySelector('.row-select[value="'+id.replace(/"/g,'\"')+'"]');
    var q=(cb&&cb.dataset.qty!=null&&cb.dataset.qty!=='')?cb.dataset.qty:(all[id].qty||'0');
    return parseFloat(q)>0;
  });
}
function _stockGuardChoice(keepFn){
  // The unmissable two-way choice for archiving/expiring still-stocked items (GDR 2d): keep the
  // stock on the books, or write it off. Cancel and Esc are the way back; no action fires until
  // the user picks, so nothing moves on the ledger automatically.
  var existing=document.getElementById('stock-guard-choice');
  if(existing){existing.close();existing.remove();}
  var dlg=document.createElement('dialog');
  dlg.className='modal-dialog';dlg.id='stock-guard-choice';
  var body=document.createElement('div');body.className='modal-body';
  var msg=document.createElement('p');
  msg.textContent=_CELERP_BULK_CFG.stockGuardPrompt;
  body.appendChild(msg);
  var acts=document.createElement('div');acts.className='modal-actions';
  function mkBtn(label,cls,fn){var b=document.createElement('button');b.type='button';b.className='btn '+cls;b.textContent=label;b.addEventListener('click',function(){dlg.close();dlg.remove();if(fn)fn();});return b;}
  acts.appendChild(mkBtn(_CELERP_BULK_CFG.keepStock,'btn--secondary',keepFn));
  acts.appendChild(mkBtn(_CELERP_BULK_CFG.writeOff,'btn--primary',_bulkWriteOff));
  acts.appendChild(mkBtn(_CELERP_BULK_CFG.cancel,'btn--ghost',null));
  body.appendChild(acts);dlg.appendChild(body);
  document.body.appendChild(dlg);
  dlg.addEventListener('cancel',function(){dlg.remove();});
  dlg.showModal();
}
function _bulkWriteOff(){
  // Seed a draft write-off list from the current selection and navigate to it (the server proxy
  // replies with HX-Redirect to the new list). Data entry happens on-page in that list.
  var form=document.createElement('form');
  CelerpSelection.ids().forEach(function(id){
    var inp=document.createElement('input');inp.type='hidden';inp.name='selected';inp.value=id;
    form.appendChild(inp);
  });
  document.body.appendChild(form);
  htmx.ajax('POST','/api/items/bulk/write-off',{source:form,target:'#bulk-action-result',swap:'outerHTML'})
    .then(function(){form.remove();},function(){form.remove();});
}
function _liveMergeMeta(id){
  // The SKU/name shown here must reflect the CURRENT value: an inline edit changes the
  // cell without re-selecting the row, so the meta snapshotted at select time (and kept
  // in sessionStorage) goes stale. Read the live row when it is on the page; fall back to
  // the stored snapshot only for selected rows not currently rendered (other pages).
  var cb=document.querySelector('.row-select[value="'+id.replace(/"/g,'\"')+'"]');
  if(cb){
    var tr=cb.closest('tr');
    var skuCell=tr&&tr.querySelector('[data-col="sku"]');
    var nameCell=tr&&tr.querySelector('[data-col="name"]');
    return {sku:((skuCell?skuCell.textContent:cb.dataset.sku)||'').trim(),
            name:((nameCell?nameCell.textContent:cb.dataset.name)||'').trim()};
  }
  var m=CelerpSelection.all()[id]||{};
  return {sku:m.sku||'',name:m.name||''};
}
function _populateMergeTargets(){
  var sel=document.getElementById('merge-target-select');
  if(!sel) return;
  var all=CelerpSelection.all();
  Object.keys(all).forEach(function(id){
    var meta=_liveMergeMeta(id);
    var opt=document.createElement('option');
    opt.value=id;
    opt.textContent=(meta.sku||id)+' - '+(meta.name||'');
    sel.appendChild(opt);
  });
  // Keep "New SKU" as the last choice, below the item options.
  var newSkuOpt=document.getElementById('merge-new-sku-opt');
  if(newSkuOpt) sel.appendChild(newSkuOpt);
  sel.addEventListener('change',function(){
    var confirmDiv=document.getElementById('merge-confirm');
    if(!confirmDiv) return;
    var n=CelerpSelection.count();
    var isNewSku=sel.value==='__new__';
    var targetText=sel.options[sel.selectedIndex].textContent;
    confirmDiv.replaceChildren();
    confirmDiv.style.display='flex';
    confirmDiv.style.flexDirection='column';
    confirmDiv.style.gap='0.5rem';
    confirmDiv.style.marginTop='0.5rem';
    var msg=document.createElement('span');
    msg.textContent=I18N_CONFIRM_MERGE.replace('{n}',n).replace('{target}',isNewSku?I18N_A_NEW_SKU:targetText);
    msg.style.fontSize='0.85rem';
    // "New SKU" reveals [dropdown] -> [enter SKU]; picking an item hides it
    // (that item's SKU wins, so there is nothing extra to show).
    var skuInput=document.getElementById('merge-resulting-sku');
    var skuArrow=document.getElementById('merge-sku-arrow');
    if(skuInput){skuInput.style.display=isNewSku?'':'none';skuInput.value='';}
    if(skuArrow){skuArrow.style.display=isNewSku?'':'none';}
    if(isNewSku&&skuInput){skuInput.focus();}
    // Items held in different inventory accounts: say how much value the merge moves
    // between them before the user confirms.
    var survivor=isNewSku?CelerpSelection.ids()[0]:sel.value;
    var note=document.createElement('span');
    note.id='merge-reclass-note';
    note.style.fontSize='0.85rem';
    note.style.display='none';
    // The confirmation carries the fingerprint of a preview of exactly what it asks
    // for, so the merge refuses if the items change after the user saw this.
    function preview(resultingSku){
      var pf=new FormData();
      CelerpSelection.ids().forEach(function(id){pf.append('selected',id);});
      pf.append('target_sku_from',survivor);
      if(resultingSku) pf.append('resulting_sku',resultingSku);
      return fetch('/api/items/merge/preview',{method:'POST',body:pf})
        .then(function(r){return r.json();})
        .then(function(d){return {message:(d&&(d.message||d.error))||'',fingerprint:(d&&d.plan_fingerprint)||''};})
        .catch(function(){return {message:'',fingerprint:''};});
    }
    function show(p){note.textContent=p.message;note.style.display=p.message?'':'none';}
    var planned=preview('');
    planned.then(show);
    // One key per confirmation, so a repeated click merges once.
    var mergeKey='merge-'+(window.crypto&&crypto.randomUUID?crypto.randomUUID():String(Date.now())+Math.random());
    var btnRow=document.createElement('div');
    btnRow.style.display='flex';
    btnRow.style.gap='0.5rem';
    var btn=document.createElement('button');
    btn.type='button';btn.className='btn btn--primary btn--sm';btn.textContent=_CELERP_BULK_CFG.confirm;
    btn.addEventListener('click',function(){
      var skuEl=document.getElementById('merge-resulting-sku');
      // "New SKU" mode needs a typed SKU; the merge bases on the first selected
      // item (deterministic - the pick only decides the SKU, not the survivor).
      if(isNewSku && (!skuEl || !skuEl.value.trim())){
        if(skuEl) skuEl.focus();
        return;
      }
      var resultingSku=isNewSku?skuEl.value.trim():'';
      // The typed SKU is part of the merge, so it is previewed with it. If what the
      // merge moves changed since the user read it, show the new note and wait for
      // another click.
      var reviewed=planned;
      if(resultingSku){
        reviewed=preview(resultingSku).then(function(p){
          if(p.message!==note.textContent){show(p);return null;}
          return p;
        });
      }
      reviewed.then(function(p){
        if(!p) return;
        var fingerprint=p.fingerprint;
        var form=document.createElement('form');
        CelerpSelection.ids().forEach(function(id){
          var inp=document.createElement('input');inp.type='hidden';inp.name='selected';inp.value=id;
          form.appendChild(inp);
        });
        var fields={target_sku_from:survivor,idempotency_key:mergeKey,resulting_sku:resultingSku,plan_fingerprint:fingerprint};
        Object.keys(fields).forEach(function(name){
          if(!fields[name]) return;
          var inp=document.createElement('input');inp.type='hidden';inp.name=name;inp.value=fields[name];
          form.appendChild(inp);
        });
        document.body.appendChild(form);
        // Keep the form attached until the request finishes - removing it early detaches the htmx
        // event source so HX-Trigger toasts (e.g. a unit-mismatch error) never reach the listener.
        htmx.ajax('POST','/api/items/bulk/merge',{source:form,target:'#bulk-action-result',swap:'outerHTML'})
          .then(function(){form.remove();},function(){form.remove();});
      });
    });
    var cancel=document.createElement('button');
    cancel.type='button';cancel.className='btn btn--ghost btn--sm';cancel.textContent=_CELERP_BULK_CFG.cancel;
    cancel.addEventListener('click',function(){
      confirmDiv.style.display='none';
      sel.value='';
      if(skuInput){skuInput.style.display='none';skuInput.value='';}
      if(skuArrow){skuArrow.style.display='none';}
      _clearBulkResult();
    });
    confirmDiv.appendChild(msg);
    confirmDiv.appendChild(note);
    btnRow.appendChild(btn);
    btnRow.appendChild(cancel);
    confirmDiv.appendChild(btnRow);
  });
}
function sendToTypeChanged(docType, docLabel){
  var targetSel=document.getElementById('send-to-target-select');
  if(!targetSel) return;
  // Reset to just "New <type>", using the type's display label not its raw key
  targetSel.replaceChildren();
  var newOpt=document.createElement('option');
  newOpt.value='__new__';newOpt.textContent=I18N_NEW_DOC_TYPE.replace('{type}',(docLabel||docType));
  targetSel.appendChild(newOpt);
  if(!docType) return;
  // Fetch matching docs
  fetch('/api/items/send-to/search?doc_type='+encodeURIComponent(docType))
    .then(function(r){return r.json()})
    .then(function(docs){
      docs.forEach(function(d){
        var opt=document.createElement('option');
        opt.value=d.id||d.entity_id||'';
        opt.textContent=(d.label||d.doc_number||d.number||'')+(d.contact_name?' - '+d.contact_name:'');
        targetSel.appendChild(opt);
      });
    }).catch(function(){});
}
(function(){
  function _meta(cb){return {sku:cb.dataset.sku||'',name:cb.dataset.name||'',qty:cb.dataset.qty||'0',weight:cb.dataset.weight||'',weight_unit:cb.dataset.weightUnit||'',sell_by:cb.dataset.sellBy||'',status:cb.dataset.status||'',splitting:cb.dataset.splitting||'',refuse:{make_available:cb.dataset.refuseMakeAvailable||'',expire:cb.dataset.refuseExpire||''}};}
  // An action some selected lot cannot take (INV-031) stays in the menu, disabled, with the
  // reason its own check gives on the option and in the hint beside the menu.
  function refuseOn(all,action){var ids=Object.keys(all);for(var i=0;i<ids.length;i++){
    var r=(all[ids[i]].refuse||{})[action];if(r)return r;}return '';}
  function updateBulkToolbar(){
    var n=CelerpSelection.count(),shown={};
    document.querySelectorAll('.row-select').forEach(function(cb){shown[cb.value]=true});
    var toolbar=document.getElementById('bulk-toolbar');
    var countEl=document.getElementById('bulk-count');
    var clearBtn=document.getElementById('bulk-clear-btn');
    // Rows of the selection on other pages of this view are named, with Clear beside the count.
    var away=CelerpSelection.ids().filter(function(id){return !shown[id]}).length;
    if(countEl) countEl.textContent=away
      ?_CELERP_BULK_CFG.nSelectedHidden.replace('{n}',n).replace('{hidden}',away)
      :I18N_N_SELECTED.replace('{n}',n);
    if(toolbar){if(n>0){toolbar.classList.add('is-active')}else{toolbar.classList.remove('is-active')}}
    if(clearBtn){clearBtn.style.display=n>0?'':'none'}
    var all=CelerpSelection.all();
    // A deleted row is still a draft mistake: Delete erases it once nothing names it.
    var hasDraft=false,hasDeleted=false,hasNonDraft=false;
    Object.keys(all).forEach(function(id){
      var s=all[id].status||'';
      if(s==='draft'){hasDraft=true}else if(s==='deleted'){hasDeleted=true}else{hasNonDraft=true}
    });
    var makeAvailOpt=document.querySelector('#bulk-action-select option[value="make_available"]');
    var revertOpt=document.querySelector('#bulk-action-select option[value="revert_to_draft"]');
    if(makeAvailOpt) makeAvailOpt.hidden=!hasDraft;
    if(revertOpt) revertOpt.hidden=!hasNonDraft;
    var splitOpt=document.querySelector('#bulk-action-select option[value="split"]');
    if(splitOpt) splitOpt.hidden=Object.keys(all).some(function(id){return all[id].splitting==='off'});
    var deleteOpt=document.querySelector('#bulk-action-select option[value="delete"]');
    if(deleteOpt) deleteOpt.hidden=!(deleteOpt.hasAttribute('data-samples')||((hasDraft||hasDeleted)&&!hasNonDraft));
    var reasons=[];
    ['make_available','expire'].forEach(function(action){
      var opt=document.querySelector('#bulk-action-select option[value="'+action+'"]');
      if(!opt)return;
      var why=refuseOn(all,action);
      opt.disabled=!!why;
      if(why){opt.title=why;if(!opt.hidden)reasons.push(opt.textContent+': '+why);}else{opt.removeAttribute('title');}
    });
    var hint=document.getElementById('bulk-action-hint');
    if(hint){hint.textContent=reasons.join(' ');hint.hidden=!reasons.length;}
  }
  var table=document.getElementById('data-table');
  if(!table) return;
  var selectAll=table.querySelector('thead .col-checkbox input');
  if(selectAll){
    selectAll.type='checkbox';
    selectAll.addEventListener('change',function(){
      table.querySelectorAll('tbody .row-select').forEach(function(cb){
        if(selectAll.checked){CelerpSelection.add(cb.value,_meta(cb));cb.checked=true}
        else{CelerpSelection.remove(cb.value);cb.checked=false}
      });
      _resetBulkActions();
      updateBulkToolbar();
    });
  }
  table.addEventListener('change',function(e){
    if(e.target&&e.target.classList.contains('row-select')){
      if(e.target.checked){CelerpSelection.add(e.target.value,_meta(e.target))}
      else{CelerpSelection.remove(e.target.value)}
      _resetBulkActions();
      updateBulkToolbar();
    }
  });
  document.body.addEventListener('celerpSelectionClear',function(){
    CelerpSelection.clear();
    document.querySelectorAll('.row-select').forEach(function(cb){cb.checked=false});
    var selectAll=document.querySelector('#data-table thead .col-checkbox input');
    if(selectAll) selectAll.checked=false;
    updateBulkToolbar();
    _resetBulkActions();
  });
  // The selection as this page may show it: none from another view, and each selected row on
  // the page with its current figures (a quantity changed since it was ticked).
  function keepSelectionCurrent(){
    CelerpSelection.keepToView();
    document.querySelectorAll('.row-select').forEach(function(cb){
      if(CelerpSelection.has(cb.value)) CelerpSelection.add(cb.value,_meta(cb));
    });
    CelerpSelection.syncCheckboxes();updateBulkToolbar();
  }
  // After the settle, when a search or filter has put its own address in place.
  document.body.addEventListener('htmx:afterSettle',function(e){
    if(e.detail&&e.detail.target){
      var tid=e.detail.target.id;
      if(tid==='inventory-content'||tid==='contacts-content'||tid==='data-table') keepSelectionCurrent();
    }
  });
  // Guard: register body-level htmx handlers only once per page load
  if(!window.__celerpHtmxHandlers){
    window.__celerpHtmxHandlers=true;
  // Preserve horizontal scroll position across an HTMX request that may replace
  // the table or its scroll container (cell edits, sort, search, pagination, etc.):
  // its target holds the scroll container or sits inside it. Other requests (page
  // chrome refreshes) leave the position alone, even when they settle after the
  // user scrolled. Saved on htmx:beforeRequest for that request and restored when
  // that same request settles, using requestAnimationFrame to run after browser reflow.
  window.__celerpScrollSnap=null;
  document.body.addEventListener('htmx:beforeRequest',function(e){
    var sw=document.querySelector('.table-scroll-wrap'),t=e.detail.target;
    if(sw&&t&&(t.contains(sw)||sw.contains(t))){window.__celerpScrollSnap={xhr:e.detail.xhr,left:sw.scrollLeft};}
  });
  document.body.addEventListener('htmx:afterSettle',function(e){
    var snap=window.__celerpScrollSnap;
    if(snap&&snap.xhr===e.detail.xhr){
      window.__celerpScrollSnap=null;
      requestAnimationFrame(function(){
        var sw=document.querySelector('.table-scroll-wrap');
        if(sw)sw.scrollLeft=snap.left;
      });
    }
  });
  // Sync derived cells (weight/pieces) after a quantity PATCH.
  // Use htmx:afterRequest (fires before swap) to get the requestConfig path reliably,
  // then re-query the live DOM after the swap completes via htmx:afterSettle.
  document.body.addEventListener('htmx:afterSettle',function(e){
    var path=(e.detail.requestConfig&&e.detail.requestConfig.path)||
             (e.detail.pathInfo&&e.detail.pathInfo.requestPath)||'';
    if(!path){return;}
    var m=path.match(/\/api\/items\/([^/]+)\/field\/quantity/);
    if(!m){return;}
    var eid=m[1];
    var safeId=eid.replace(/:/g,'-');
    var tr=document.getElementById('row-'+safeId);
    if(!tr){return;}
    var qtyTd=tr.querySelector('[data-col="quantity"]');
    if(!qtyTd){return;}
    var primSpan=qtyTd.querySelector('.paired-primary');
    var secSpan=qtyTd.querySelector('.paired-secondary');
    // Use the raw numeric value from the paired-primary span for precise formatting
    var rawQty=primSpan?primSpan.textContent.trim():qtyTd.textContent.trim();
    var newUnit=secSpan?secSpan.textContent.trim():'';
    function fmtNum(val, decimals) {
      var n=parseFloat(val);
      if(isNaN(n)){return val||'--';}
      if(decimals===''||decimals===null||decimals===undefined){return String(n);}
      return n.toFixed(parseInt(decimals,10));
    }
    tr.querySelectorAll('.cell-derived').forEach(function(span){
      var derivedTd=span.closest('td');
      if(!derivedTd){return;}
      var col=derivedTd.dataset.col;
      var decimals=derivedTd.dataset.decimals;
      var fmt=fmtNum(rawQty, decimals);
      if(col==='weight'){
        span.textContent=(rawQty&&rawQty!=='--'&&newUnit&&newUnit!=='--')
          ?fmt+' '+newUnit:(fmt||'--');
      } else if(col==='pieces'){
        span.textContent=fmt||'--';
      }
      span.classList.toggle('cell-empty',span.textContent==='--');span.classList.toggle('cell-unset',span.textContent==='--');
    });
  });
  } // end if(!window.__celerpHtmxHandlers)
  keepSelectionCurrent();
})();
"""
    # The top scrollbar mirrors .table-scroll-wrap. A 1px shim provides its scrollable width.
    # Only injected when the table has more than 10 rows, otherwise not needed.
    _top_scroll_js = Script("""
(function(){
  var wrap = document.querySelector('#data-table-wrap .table-scroll-wrap');
  var phantom = document.querySelector('#data-table-wrap .table-top-scroll');
  var inner = phantom && phantom.firstElementChild;
  if (!wrap || !phantom || !inner) return;
  // Size the inner spacer to match the scrollable content width
  // Written only when it changes: an unchanged write is still a DOM change that wakes the
  // pinned header's observer, which re-pins the header every frame of a sideways scroll.
  function syncWidth() {
    var w = wrap.scrollWidth + 'px';
    if (inner.style.width !== w) inner.style.width = w;
  }
  syncWidth();
  // Bidirectional scroll sync (guard flag prevents infinite loop)
  var syncing = false;
  phantom.addEventListener('scroll', function() {
    if (syncing) return; syncing = true;
    wrap.scrollLeft = phantom.scrollLeft;
    syncing = false;
  });
  wrap.addEventListener('scroll', function() {
    if (syncing) return; syncing = true;
    phantom.scrollLeft = wrap.scrollLeft;
    syncing = false;
  });
  // Re-sync width if columns change (e.g. column manager toggle)
  new MutationObserver(function(records){ if(!celerpScrollCueOnly(records)) syncWidth(); })
    .observe(wrap, {childList: true, subtree: true, attributes: true});
})();
""")
    top_scroll = Div(Div(cls="table-scroll-shim"), cls="table-top-scroll") if len(rows) > 10 else None
    scripts = [Script(_js, data_cfg=js_value({
        "layout": layout or {}, "entityType": entity_type, "schemaDefaults": _schema_defaults,
        "virtualFollowers": _virtual_followers, "autoHide": bool(auto_hide_empty)}))]
    if show_checkboxes:
        scripts.append(Script(_bulk_js, data_cfg=js_value({
            "confirmMerge": t("table.confirm_merge"),
            "aNewSku": t("table.a_new_sku"),
            "newDocType": t("table.new_doc_type"),
            "nSelected": t("label.n_selected"),
            "nSelectedHidden": t("label.n_selected_hidden"),
            "selectionKey": selection_key,
            "confirmArchive": t("table.confirm_archive_selected"),
            "confirmRestore": t("table.confirm_restore_selected"),
            "confirmMakeAvailable": t("table.confirm_make_available_selected"),
            "confirmRevertToDraft": t("table.confirm_revert_to_draft_selected"),
            "confirmDeleteDrafts": t("table.confirm_delete_drafts_selected"),
            "confirmDelete": t("table.confirm_delete_selected"),
            "confirmDuplicate": t("table.confirm_duplicate_selected"),
            "splitNeedsOne": t("inv.select_exactly_1_item_to_split"),
            "transformNeedsOne": t("table.select_exactly_1_to_transform"),
            "mergeNeedsTwo": t("inv.select_at_least_2_items_to_merge"),
            "stockGuardPrompt": t("table.stock_guard_prompt"),
            "keepStock": t("table.keep_stock_on_books"),
            "writeOff": t("table.write_off_remaining_stock"),
            "cancel": t("btn.cancel"),
            "confirm": t("btn.confirm"),
        })))
    if top_scroll:
        scripts.append(_top_scroll_js)
    return Div(
        top_scroll,
        Div(
            Table(header, Tbody(*[_row(r) for r in rows]), cls="data-table sticky-head", id="data-table"),
            cls="table-scroll-wrap",
        ),
        *scripts,
        id="data-table-wrap",
    )


def column_manager(schema: list[dict], entity_type: str, visible_cols: list[str] | None = None,
                   layout: dict | None = None, table_selector: str = "#data-table") -> FT:
    """Generic column manager dropdown. Toggles column visibility and order in the signed-in
    user's column setup (``layout``, saved on the server under ``entity_type``), the same copy
    ``data_table`` reads, so the manager UI and the table's own JS share one state.
    ``table_selector`` finds the table it manages: its headers carry ``data-key`` and each row's
    cells ``data-col``. A table a search swaps in again gets the saved setup once it settles.

    Features:
    - Checkbox toggle per column with immediate visibility apply
    - Drag-and-drop reordering within the picker (source of truth for column order)
    - Listens for ``celerp:col-reorder`` events fired by data_table header drag, keeping
      the picker in sync when the user drags a table column header directly
    - Reset to default button (forgets the saved setup and reloads)
    """
    selected = set(visible_cols) if visible_cols else {f["key"] for f in schema if f.get("show_in_table", True)}
    col_data = [{"key": f["key"], "label": field_label(f)} for f in schema]
    default_keys = [f["key"] for f in schema if f.get("show_in_table", True)]

    checkboxes = [
        Label(
            Input(type="checkbox", value=f["key"], checked=f["key"] in selected, id=f"col-chk-{f['key']}"),
            Span(field_label(f)),
            cls="column-option",
            draggable="true",
            data_col=f["key"],
        )
        for f in schema
    ]

    _mgr_js = """
(function(){
  var CFG = JSON.parse(document.currentScript.dataset.cfg);
  var COLS=celerpColumns(CFG.table,CFG.layout);
  var ALL=CFG.all;
  var DEFAULTS=CFG.defaults;
  var btn=document.getElementById('col-mgr-btn'),menu=document.getElementById('col-mgr-menu');
  if(!btn||!menu) return;
  function loadVis(){return COLS.get('vis')}
  function saveVis(p){COLS.set('vis',p)}
  function loadOrder(){return COLS.get('order')}
  function saveOrder(o){COLS.set('order',o)}
  function applyVis(prefs){
    var t=document.querySelector(CFG.sel);if(!t)return;
    var ths=Array.from(t.querySelectorAll('thead th[data-key]'));
    var rows=Array.from(t.querySelectorAll('tbody tr.data-row'));
    ths.forEach(function(th){
      var k=th.dataset.key,show=prefs[k]!==false;
      th.style.display=show?'':'none';
      rows.forEach(function(tr){var td=tr.querySelector('[data-col="'+CSS.escape(k)+'"]');if(td)td.style.display=show?'':'none';});
    });
  }
  function applyOrderToTable(order){
    if(!order||!order.length)return;
    var t=document.querySelector(CFG.sel);if(!t)return;
    var htr=t.querySelector('thead tr');if(!htr)return;
    var actTh=htr.querySelector('.col-actions');
    // One saved order serves tables whose columns differ (drafts show Last updated, some lists
    // Weight): a column the order does not name keeps its place among the others.
    var shown=Array.from(htr.querySelectorAll('th[data-key]')).map(function(h){return h.dataset.key;});
    order=order.filter(function(k){return shown.indexOf(k)!==-1;});
    shown.forEach(function(k,i){if(order.indexOf(k)===-1)order.splice(Math.min(i,order.length),0,k);});
    order.forEach(function(k){var th=htr.querySelector('th[data-key="'+CSS.escape(k)+'"]');if(th&&actTh)htr.insertBefore(th,actTh);else if(th)htr.appendChild(th);});
    var allThs=Array.from(htr.querySelectorAll('th[data-key]'));
    t.querySelectorAll('tbody tr.data-row').forEach(function(tr){
      var cbTd=tr.querySelector('.col-checkbox'),mTd=tr.querySelector('.col-match'),aTd=tr.querySelector('.col-actions');
      var data=allThs.map(function(h){return tr.querySelector('[data-col="'+CSS.escape(h.dataset.key)+'"]');}).filter(Boolean);
      var out=[];if(cbTd)out.push(cbTd);if(mTd)out.push(mTd);out=out.concat(data);if(aTd)out.push(aTd);
      out.forEach(function(td){tr.appendChild(td);});
    });
  }
  function applyOrderToPicker(order){
    if(!order||!order.length)return;
    var labels=menu.querySelectorAll('label[data-col]');if(!labels.length)return;
    var parent=labels[0].parentNode;
    order.forEach(function(key){var lbl=menu.querySelector('label[data-col="'+CSS.escape(key)+'"]');if(lbl)parent.appendChild(lbl);});
  }
  function pickerOrder(){
    return Array.from(menu.querySelectorAll('label[data-col]')).map(function(l){return l.dataset.col;});
  }
  function syncCB(){var p=loadVis()||{};menu.querySelectorAll('input[type=checkbox]').forEach(function(c){if(c.value in p)c.checked=p[c.value]!==false;});}
  btn.addEventListener('click',function(e){e.stopPropagation();var o=menu.style.display!=='none';menu.style.display=o?'none':'';if(!o){syncCB();celerpFitMenu(menu);}});
  document.addEventListener('click',function(e){if(!btn.contains(e.target)&&!menu.contains(e.target))menu.style.display='none';});
  menu.addEventListener('change',function(e){
    if(e.target.type!=='checkbox')return;
    var k=e.target.value,p=Object.assign({},loadVis());
    if(!Object.keys(p).length)ALL.forEach(function(c){p[c.key]=DEFAULTS.indexOf(c.key)!==-1;});
    p[k]=e.target.checked;saveVis(p);applyVis(p);
    applyOrderToTable(pickerOrder());
  });
  var ds=null;
  menu.querySelectorAll('label[draggable]').forEach(function(l){
    l.addEventListener('dragstart',function(e){ds=l;e.dataTransfer.effectAllowed='move';l.style.opacity='0.5';});
    l.addEventListener('dragend',function(){l.style.opacity='';ds=null;});
    l.addEventListener('dragover',function(e){e.preventDefault();e.dataTransfer.dropEffect='move';});
    l.addEventListener('drop',function(e){
      e.preventDefault();if(!ds||ds===l)return;
      var par=l.parentNode,sn=ds.nextSibling;par.insertBefore(ds,l);if(sn)par.insertBefore(l,sn);else par.appendChild(l);
      ds.style.opacity='';
      var no=pickerOrder();saveOrder(no);applyOrderToTable(no);
    });
  });
  // Sync picker when table header is dragged (data_table fires this event)
  document.addEventListener('celerp:col-reorder',function(e){
    if(!e.detail||!e.detail.order)return;
    applyOrderToPicker(e.detail.order);
    saveOrder(e.detail.order);
  });
  function applySaved(){
    var sv=loadVis();if(sv)applyVis(sv);
    var so=loadOrder();if(so)applyOrderToTable(so);
  }
  // The toolbar comes before its table: a page still loading applies the setup once it is read.
  if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',applySaved);else applySaved();
  applyOrderToPicker(loadOrder());
  // A search or a page change swaps the rows in again: they take the saved setup too.
  document.body.addEventListener('htmx:afterSettle',function(){if(document.body.contains(btn))applySaved();});
  menu.style.display='none';
})();
"""
    reset_onclick = call("celerpResetColumns", [entity_type])
    return Div(
        Button(t("btn.columns"), id="col-mgr-btn", cls="btn btn--secondary", type="button"),
        Div(
            *checkboxes,
            Button(
                t("btn.reset_columns"),
                id="col-mgr-reset",
                cls="btn btn--sm btn--ghost col-mgr-reset-btn",
                type="button",
                onclick=reset_onclick,
                data_tip=t("btn.reset_columns_title"),
            ),
            cls="column-menu",
            id="col-mgr-menu",
            style="display:none",
        ),
        Script(_mgr_js, data_cfg=js_value({'table': entity_type, 'sel': table_selector, 'layout': layout or {}, 'all': col_data, 'defaults': default_keys})),
        cls="column-manager",
    )


def compact_pages(page: int, total_pages: int) -> list[int | None]:
    """Page numbers for a compact pager: first, current +/- 1, last, with `None` marking an
    ellipsis gap, so the real page count (and the last page) is reachable up front."""
    out: list[int | None] = []
    if page > 2:
        out.append(1)
    if page > 3:
        out.append(None)
    if page > 1:
        out.append(page - 1)
    out.append(page)
    if page < total_pages:
        out.append(page + 1)
    if page < total_pages - 2:
        out.append(None)
    if page < total_pages - 1:
        out.append(total_pages)
    return out


def server_pager(offset: int, limit: int, total: int, href, *,
                 page_sizes: tuple[int, ...] = (25, 50, 100, 250, 500),
                 hx_target: str | None = None, nav_js: str | None = None) -> FT | str:
    """The one pager for server-paged data. Renders from the transport's offset/limit/total;
    `href(offset, limit)` builds each target URL, so every caller keeps its own query
    convention and the page size rides along in every target. With no rows there is nothing
    to page, so it renders nothing.

    The range label always describes the rows actually shown for `offset`. A page is marked
    current only when `offset` is exactly that page's start; past the last page none is, and
    Prev leads back to the last page.

    Every control is a real link (plain navigation is the fallback). `hx_target` swaps that
    element in place instead (the response must contain it); `nav_js` names a page-level JS
    function that receives the target URL and decides how to get there."""
    limit = max(1, limit)
    total = max(0, total)
    offset = max(0, offset)
    if not total:
        return ""
    total_pages = (total + limit - 1) // limit
    # The page holding the first row shown; past the end, one beyond the last page.
    page = min(total_pages + 1, offset // limit + 1)
    current = page if offset % limit == 0 and page <= total_pages else None

    def _link(label: str, p: int, *, current: bool = False) -> FT:
        url = href((p - 1) * limit, limit)
        extra = {"aria-current": "page"} if current else {}
        return A(label, href=safe_url(url), cls="page-btn" + (" page-btn--active" if current else ""),
                 **_pager_nav_attrs(url, hx_target, nav_js), **extra)

    def _edge(label: str, p: int, enabled: bool) -> FT:
        if enabled:
            return _link(label, p)
        return Span(label, cls="page-btn page-btn--disabled", aria_disabled="true")

    controls = [_edge(t('btn.prev'), page - 1, page > 1)]
    controls += [Span("…", cls="page-gap") if p is None else _link(str(p), p, current=(p == current))
                 for p in compact_pages(min(page, total_pages), total_pages)]
    controls.append(_edge(t('btn.next'), page + 1, page < total_pages))

    if offset < total:
        label = t("table.page_range", first=f"{offset + 1:,}", last=f"{min(offset + limit, total):,}",
                  total=f"{total:,}")
    else:
        label = t("table.page_range_none", total=f"{total:,}")
    # Rows per page on the left, the range in the middle, the page buttons on the right (GEN-094),
    # in that order in the page too, so Tab moves through them as they are seen.
    return Nav(_page_size_select(page_sizes, limit, lambda n: href(0, n), hx_target, nav_js),
               Span(label, cls="page-count"),
               Div(*controls, cls="page-buttons"),
               cls="pagination")


def _pager_nav_attrs(url: str, hx_target: str | None, nav_js: str | None) -> dict:
    if nav_js:
        return {"onclick": call("celerpPageLink", THIS, EVENT, nav_js)}
    if hx_target:
        return {"hx_get": url, "hx_target": hx_target, "hx_select": hx_target, "hx_swap": "outerHTML"}
    return {}


def _page_size_select(page_sizes, limit: int, first_page, hx_target: str | None, nav_js: str | None) -> FT:
    """The page-size box; ``first_page(n)`` is the URL of the first page at size n."""
    sizes = sorted(set(page_sizes) | {limit})
    return Select(
        *[Option(t("table.per_page_option", n=n), value=first_page(n), selected=(n == limit)) for n in sizes],
        onchange=call("celerpPageSize", THIS, nav_js or "", hx_target or ""), cls="filter-select per-page-select",
    )


def cursor_pager(page: dict, limit: int, href, *, page_sizes: tuple[int, ...] = (25, 50, 100),
                 hx_target: str | None = None) -> FT | str:
    """The pager for data read newest first from a stable cursor (``page`` is the transport's
    page: items, total, newer, has_older). Prev reads the page just newer than the first row
    shown, Next the page just older than the last, so rows written meanwhile never shift a page.
    ``href(cursor, limit)`` builds each URL from ``{"after": id}``, ``{"before": id}`` or ``{}`` for
    the newest page. With nothing to page it renders nothing."""
    items, total, newer = page.get("items") or [], int(page.get("total") or 0), int(page.get("newer") or 0)
    if not total:
        return ""

    def _edge(label: str, cursor: dict | None) -> FT:
        if cursor is None:
            return Span(label, cls="page-btn page-btn--disabled", aria_disabled="true")
        url = href(cursor, limit)
        return A(label, href=safe_url(url), cls="page-btn", **_pager_nav_attrs(url, hx_target, None))

    label = (t("table.page_range", first=f"{newer + 1:,}", last=f"{newer + len(items):,}", total=f"{total:,}")
             if items else t("table.page_range_none", total=f"{total:,}"))
    return Nav(_page_size_select(page_sizes, limit, lambda n: href({}, n), hx_target, None),
               Span(label, cls="page-count"),
               Div(_edge(t("btn.prev"), {"after": items[0]["id"]} if items and newer else (None if items else {})),
                   _edge(t("btn.next"), {"before": items[-1]["id"]} if items and page.get("has_older") else None),
                   cls="page-buttons"),
               cls="pagination")


def per_page_value(raw, default: int) -> int:
    """The page size a `per_page` query value asks for; anything that is not an integer is
    `default`."""
    try:
        return max(1, int(raw))
    except (ValueError, TypeError):
        return default


def pagination(page: int, total: int, per_page: int, base_url: str, extra_params: str = "") -> FT | str:
    """`server_pager` for full-page lists addressed by `page`/`per_page` query params."""
    suffix = f"&{extra_params}" if extra_params else ""

    def _href(offset: int, limit: int) -> str:
        return f"{base_url}?page={offset // limit + 1}&per_page={limit}{suffix}"

    # A list page offers 20, 50 or 100 rows a page (GEN-069); a larger per_page in the URL still works.
    return server_pager((page - 1) * per_page, per_page, total, _href, page_sizes=(20, 50, 100))


def search_bar(placeholder: str = "", target: str = "#data-table", url: str = "",
               help: FT | None = None, label: str = "", value: str = "") -> FT:
    # The scope label reads inside the box when the page gives no placeholder of its own (GEN-075).
    placeholder = placeholder or label or t("table.search_dots")
    # Enter key → insert comma (for barcode scanner multi-scan: each scan ends with Enter,
    # becoming a comma-separated OR query without submitting the form).
    enter_js = (
        "if(event.key==='Enter'){"
        "event.preventDefault();"
        "var v=this.value,end=this.selectionEnd;"
        "if(v.length&&v[v.length-1]!==','){"
        "this.value=v+',';"
        "} }"
    )
    inp = Input(
        type="search",
        name="q",
        value=value,
        placeholder=placeholder,
        hx_get=url,
        hx_trigger="input changed delay:300ms",
        hx_target=target,
        hx_swap="outerHTML",
        hx_push_url="true",
        hx_include="this",
        cls="search-input",
        id="search-input",
        onkeydown=enter_js,
        data_tip=t("table.search_barcode_hint"),
    )
    # Wrap only when a help affordance is attached (e.g. search_help from
    # ui.components.shell) so pages without one keep their exact markup.
    if label:
        # The scope ("Search available inventory") is the box's accessible name, so the on-page
        # box is told apart from the global header search without a caption floating over it.
        inp.attrs["aria-label"] = label
    inner = Div(inp, help, cls="page-search-wrap") if help is not None else inp
    if not label:
        return inner
    return Div(inner, cls="search-scope")


def search_results(fragment: FT, page_url: str, *out_of_band: FT):
    """The response to a search_bar or sort request: the result fragment, with the page's own
    URL for the address bar, so a reload or a shared link opens the whole page. Page controls
    outside the fragment that carry the search are passed as out_of_band (hx_swap_oob) elements."""
    return html_response(tuple((fragment, *out_of_band)), headers={"HX-Push-Url": page_url})


def table_search(table_id: str, placeholder: str = "") -> FT:
    """A client-side free-text filter for a bounded `js-table` (all rows already on
    the page). Typing hides non-matching rows in place and composes with the column
    funnels; ESC clears it. `table_id` is the id of the table it filters. Pair with
    COLUMN_FILTER_JS on the page (which owns the `.js-table-search` handler)."""
    placeholder = placeholder or t("table.search_ellipsis")
    return Input(
        type="search",
        placeholder=placeholder,
        aria_label=placeholder,
        cls="search-input js-table-search",
        onkeydown="if(event.key==='Escape'){this.value='';"
                  "this.dispatchEvent(new Event('input',{bubbles:true}));}",
        **{"data-search-for": table_id},
    )


def breadcrumbs(crumbs: list[tuple[str, str | None]]) -> FT:
    """Breadcrumb navigation. Each crumb is (label, href). Last crumb has href=None (current page)."""
    parts: list[FT] = []
    for i, (label, href) in enumerate(crumbs):
        if i > 0:
            parts.append(Span("›", cls="breadcrumb-sep"))
        if href is not None:
            parts.append(A(label, href=safe_url(href), cls="breadcrumb-link"))
        else:
            parts.append(Span(label, cls="breadcrumb-current"))
    return Div(*parts, cls="breadcrumbs")


def bank_account_labels(bank_accounts: list[dict] | None) -> dict[str, str]:
    """{chart account code: "1110 - Bank name"} for every bank account given. Key names
    match _bank_to_dict in celerp-accounting: chart_account_code and bank_name."""
    return {ba.get("chart_account_code", ""): f"{ba.get('chart_account_code', '')} - {ba.get('bank_name', '')}"
            for ba in (bank_accounts or [])}


def bank_account_options(bank_accounts: list[dict] | None, default_code: str | None = None) -> list:
    """Option elements for every active bank account ("1110 - Bank name").

    DRY: doc payment forms and the bulk-pay modal. default_code pre-selects its option.
    """
    return [Option(label, value=code, selected=(code == default_code))
            for code, label in bank_account_labels(bank_accounts).items()]


def add_new_option(label: str = "", redirect_url: str = "#") -> tuple:
    """Return (Option element, onchange handler) for 'add new' in dynamic selects."""
    label = label or t("label._add_new")
    option = Option(label, value="__new__")
    return option, call("celerpAddNew", THIS, "__new__", redirect_url)


def simple_table(headers: list[str], rows: list[list], id: str = "", cls_extra: str = "") -> FT:
    """Simple table for pages that don't use the full data_table (reports, settings, etc.).
    Applies consistent styling: headers centered, text left, currency right.
    Empty values → EMPTY.
    """
    def _cell(val) -> FT:
        if val is None or (isinstance(val, str) and not val.strip()):
            return Td(EMPTY)
        # If it's already an FT element, pass through
        if hasattr(val, '__ft__') or isinstance(val, (tuple, list)):
            return Td(val)
        s = str(val)
        # Currency detection — check against all known symbols
        _MONEY_PREFIXES = tuple(CURRENCY_SYMBOLS.values()) + ("฿", "$", "€", "£", "¥")
        if any(s.startswith(p) for p in _MONEY_PREFIXES):
            return Td(s, cls="cell--number")
        return Td(s)

    return Table(
        Thead(Tr(*[Th(h) for h in headers])),
        Tbody(*[Tr(*[_cell(c) for c in row], cls="data-row") for row in rows]),
        cls=f"data-table {cls_extra}".strip(),
        **({"id": id} if id else {}),
    )


def col_resize_script(table_selector: str, table: str, layout: dict | None):
    """Reusable PROPORTIONAL drag-to-resize for a header's columns.

    The table is meant to fill its container (``width:100%; table-layout:fixed``). Every column
    width is held as a PERCENTAGE of the table, so the layout scales with the viewport and the
    rightmost column stays locked to the right edge at any screen size. Dragging a handle widens
    one column and narrows its right-hand neighbour by the same amount, so the columns always sum
    to 100% (no overflow, no horizontal scroll).

    On first load (no saved prefs) the columns' current rendered proportions are captured as the
    baseline; otherwise the saved percentages are restored. Widths persist to
    the signed-in user's column setup for ``table`` (``layout`` is its saved copy), keyed by each
    th's first ``col-*`` class. The column set is
    fixed — this only resizes, never adds/removes/reorders. The last column has no handle (it is
    pinned to the right edge; resize it by dragging its left neighbour's handle).
    """
    # MIN = floor width per column, in %
    resize_js = (
        "(function(){var CFG=JSON.parse(document.currentScript.dataset.cfg);"
        "var SEL=CFG.sel,COLS=celerpColumns(CFG.table,CFG.layout),MIN=3;function ck(h){var m=(h.className||'').match(/col-[a-z-]+/);"
            "return m?m[0]:'';}"
            # A table in a hidden tab measures nothing: it is set up once it shows, never from widths of 0.
            "function whenShown(t,go){if(t.offsetWidth){go();return;}var ro=new ResizeObserver(function(){"
            "if(!t.offsetWidth)return;ro.disconnect();go();});ro.observe(t);}"
            "document.querySelectorAll(SEL).forEach(function(t){"
            "if(t.dataset.colResize)return;t.dataset.colResize='1';setup(t);});"
            "function setup(t){var ths=Array.from(t.querySelectorAll('thead th')).filter(function(h){"
            "return getComputedStyle(h).display!=='none';});if(!ths.length)return;function tw(){"
            'return t.offsetWidth||1;}function pct(h){return h.offsetWidth/tw()*100;'
            '}function save(){var w={};ths.forEach(function(h){var k=ck(h);if(k)w[k]=parseFloat(h.style.width)||pct(h);'
            '});COLS.set(\'widths\',w);}requestAnimationFrame(function(){whenShown(t,function(){'
            "var sv=COLS.get('widths');"
            'var ws=ths.map(function(h){var k=ck(h);return(sv&&sv[k]!=null)?sv[k]:pct(h);'
            '});var s=ws.reduce(function(a,b){return a+b;},0)||1;ths.forEach(function(h,'
            "i){h.style.width=(ws[i]/s*100)+'%';});});});ths.forEach(function(h,idx){"
            "if(idx>=ths.length-1)return;if(h.querySelector('.col-resize-handle'))return;"
            "var d=document.createElement('div');d.className='col-resize-handle';h.style.position='relative';"
            "h.appendChild(d);d.addEventListener('mousedown',function(e){var nx=ths[idx+1],"
            'W=tw(),sx=e.pageX,a0=h.offsetWidth/W*100,b0=nx.offsetWidth/W*100,sum=a0+b0;'
            "document.body.style.cursor='col-resize';function mv(ev){var dp=(ev.pageX-sx)/W*100,"
            'a=a0+dp,b=b0-dp;if(a<MIN){a=MIN;b=sum-MIN;}if(b<MIN){b=MIN;a=sum-MIN;'
            "}h.style.width=a+'%';nx.style.width=b+'%';}function up(){document.removeEventListener('mousemove',"
            "mv);document.removeEventListener('mouseup',up);document.body.style.cursor='';"
            "save();}document.addEventListener('mousemove',mv);document.addEventListener('mouseup',"
            'up);e.preventDefault();e.stopPropagation();});});}})();'
    )
    return Script(resize_js, data_cfg=js_value({"sel": table_selector, "table": table, "layout": layout or {}}))
