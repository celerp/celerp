# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

from __future__ import annotations

import asyncio
import json
from datetime import date, timedelta
from urllib.parse import parse_qsl, urlencode

from ui.components.icons import icon
from fasthtml.common import *
from starlette.requests import Request
from starlette.responses import PlainTextResponse, RedirectResponse

import ui.api_client as api
from ui.api_client import APIError
from ui.components.shell import base_shell, no_access_banner, page_header, page_title
from ui.components.table import EMPTY, empty_state_cta, fmt_money
from ui.config import PAYMENT_TERMS_URL, get_token as _token, get_role as _get_role
from ui.i18n import t, get_lang, category_label
from celerp.compliance import RETURNS_PATH
from celerp.services.business_time import business_today
from celerp.services.periods import fiscal_year_bounds, fiscal_year_start_month
from celerp.services.permissions import role_has_permission
from ui.components.encode import safe_url
from ui.components.list_page import filter_field, filter_panel
from celerp.services.money import to_decimal, to_float


def _show_margin(request, settings: dict | None) -> bool:
    """Return True only if the current role may see cost/margin figures.

    Gated on view_inventory_costs, the same key the dashboard margin strip uses,
    so cost visibility stays coherent across surfaces.
    """
    return role_has_permission(settings or {}, _get_role(request), "view_inventory_costs")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

class CompanySettingsUnavailable(Exception):
    """The company settings could not be read, so no date that depends on them can be worked out."""


async def _get_company(token: str) -> dict:
    """The company (fiscal year start, timezone, currency, settings).

    Raises CompanySettingsUnavailable when they cannot be read: today, date presets and
    fiscal years worked out from a guessed timezone or year start would be wrong. A 401
    still propagates so the session handling sends the user to sign in.
    """
    try:
        return await api.get_company(token)
    except APIError as e:
        if e.status == 401:
            raise
        raise CompanySettingsUnavailable() from e
    except Exception as e:
        raise CompanySettingsUnavailable() from e


async def _company_today(token: str) -> str:
    """Today's date (ISO) in the company's timezone."""
    return business_today((await _get_company(token)).get("timezone")).isoformat()


def _is_htmx(request: Request) -> bool:
    return request.headers.get("HX-Request") == "true"


async def _page_or_fragment(request: Request, *content, title: str, nav_active: str) -> FT:
    """Return full shell or HTMX fragment depending on request type."""
    if _is_htmx(request):
        return Div(*content, id="main-content", cls="main-content")
    return await base_shell(*content, title=title, nav_active=nav_active, request=request)


async def _no_access_page(request: Request, header: FT, error: APIError, title_key: str) -> FT:
    """A report the reader's role may not open: its header and the no-access banner, never an empty report."""
    return await _page_or_fragment(request, header, no_access_banner(error), title=page_title(title_key), nav_active="reports")


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

def setup_routes(app):

    async def _aging_page(request: Request, label: str, fetch, path: str, title_key: str):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        company = await _get_company(token)
        currency = company.get("currency") or None
        date_from, date_to, preset = _parse_dates(request, company)
        sort = request.query_params.get("sort", "outstanding")
        sort_dir = request.query_params.get("dir", "desc")
        order = {"sort": sort, "dir": sort_dir}
        header = page_header(t(title_key), A(t("label.back"), href="/reports", cls="btn btn--secondary"))
        try:
            data = await fetch(token, params={"date_from": date_from, "date_to": date_to} if date_from else None)
        except APIError as e:
            if e.status == 401:
                return RedirectResponse("/login", status_code=302)
            if e.status == 403:
                return await _no_access_page(request, header, e, title_key)
            data = {"lines": [], "buckets": {}}
        content = [
            header,
            _date_filter_bar(path, date_from, date_to, preset, settings_link=PAYMENT_TERMS_URL,
                             extra_params="&" + urlencode(order), lang=get_lang(request)),
            _aging_view(data, label, _carried_dates(date_from, date_to, preset),
                        sort=sort, sort_dir=sort_dir, currency=currency),
        ]
        return await _page_or_fragment(request, *content, title=page_title(title_key), nav_active="reports")

    @app.get("/reports/ar-aging")
    async def ar_aging(request: Request):
        return await _aging_page(request, "AR", api.get_ar_aging, "/reports/ar-aging", "page.ar_aging")

    @app.get("/reports/ap-aging")
    async def ap_aging(request: Request):
        return await _aging_page(request, "AP", api.get_ap_aging, "/reports/ap-aging", "page.ap_aging")

    @app.get("/reports/sales")
    async def sales_report(request: Request):
        return await _trade_report(request, "sales")

    @app.get("/reports/purchases")
    async def purchases_report(request: Request):
        return await _trade_report(request, "purchases")

    async def _trade_report(request: Request, kind: str):
        """The sales or purchases report. Every filter the user set (dates or preset, grouping,
        period, sort) is read once here and carried by every control that reloads the page."""
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        first_option, title = _TRADE_REPORTS[kind]
        base_url = f"/reports/{kind}"
        query = request.query_params
        group_by = query.get("group_by", first_option)
        sort, sort_dir = query.get("sort", "amount"), query.get("dir", "desc")
        company = await _get_company(token)
        currency, settings = company.get("currency") or None, company.get("settings") or {}
        date_from, date_to, preset = _parse_dates(request, company)
        dates = _carried_dates(date_from, date_to, preset)
        grouping = {"group_by": group_by}
        if group_by == "period":
            grouping["period"] = query.get("period") if query.get("period") in _PERIODS else "monthly"
        order = {"sort": sort, "dir": sort_dir}
        params = {**grouping, "date_from": date_from, "date_to": date_to}
        filters = [_group_by_filter(group_by, base_url, {**dates, **order}, first_option=first_option)]
        if "period" in grouping:
            filters.append(_period_filter(grouping["period"], base_url, {**dates, "group_by": group_by, **order}))
        header = page_header(
            t(title),
            *filters,
            A(t("label.back"), href="/reports", cls="btn btn--secondary"),
        )
        try:
            data = await getattr(api, f"get_{kind}_report")(token, {k: v for k, v in params.items() if v})
        except APIError as e:
            if e.status == 401:
                return RedirectResponse("/login", status_code=302)
            if e.status == 403:
                return await _no_access_page(request, header, e, title)
            data = {"lines": [], "group_by": group_by, "total": 0}

        content = [
            header,
            _date_filter_bar(base_url, date_from, date_to, preset,
                             settings_link=PAYMENT_TERMS_URL,
                             extra_params="&" + urlencode({**grouping, **order}),
                             lang=get_lang(request)),
            _sales_view(data, {**dates, **grouping}, sort=sort, sort_dir=sort_dir, currency=currency,
                        show_margin=_show_margin(request, settings)),
        ]
        return await _page_or_fragment(request, *content, title=page_title(title), nav_active="reports")

    @app.get("/reports/expiring")
    async def expiring_report(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        try:
            days = api.typed_count(request.query_params.get("days") or "30")
        except ValueError:
            return PlainTextResponse(t("error.days_must_be_number"), status_code=400)
        try:
            data = await api.get_expiring(token, days)
        except APIError as e:
            if e.status == 401:
                return RedirectResponse("/login", status_code=302)
            if e.status == 403:
                header = page_header(t("page.expiring_items"),
                                     A(t("label.back"), href="/reports", cls="btn btn--secondary"))
                return await _page_or_fragment(request, header, Div(t("perm.page_no_access"), cls="error-banner"),
                                               title=page_title("page.expiring_items"), nav_active="reports")
            data = {"count": 0, "days_threshold": days, "lines": []}
        try:
            category_names = await api.get_category_display_names(token)
        except APIError:
            category_names = {}

        content = [
            page_header(t("page.expiring_items"), A(t("label.back"), href="/reports", cls="btn btn--secondary")),
            _expiring_view(data, days=days, category_names=category_names),
        ]
        return await _page_or_fragment(request, *content, title=page_title("page.expiring_items"), nav_active="reports")


# ---------------------------------------------------------------------------
# View components
# ---------------------------------------------------------------------------

def _date_presets(lang: str | None = None) -> list[tuple[str, str]]:
    return [
        ("this_month", t("filter.this_month", lang)),
        ("last_3m", t("filter.last_3m", lang)),
        ("last_6m", t("filter.last_6m", lang)),
        ("last_12m", t("filter.last_12m", lang)),
        ("this_fy", t("filter.this_fy", lang)),
        ("last_fy", t("filter.last_fy", lang)),
        ("all", t("filter.all_time", lang)),
        ("custom", t("filter.custom", lang)),
    ]


def _resolve_preset(preset: str, company: dict) -> tuple[str, str]:
    """The (from, to) window a date preset names, ending on the company's today and
    counting fiscal years from its fiscal year start."""
    today = business_today(company.get("timezone"))
    if preset == "this_month":
        return (today.replace(day=1).isoformat(), today.isoformat())
    if preset == "last_3m":
        return ((today - timedelta(days=90)).isoformat(), today.isoformat())
    if preset == "last_6m":
        return ((today - timedelta(days=180)).isoformat(), today.isoformat())
    if preset == "last_12m":
        return ((today - timedelta(days=365)).isoformat(), today.isoformat())
    if preset in ("this_fy", "last_fy"):
        # A malformed start reads as January here: the window shows in the filter's from and
        # to fields and changes nothing, where a year close refuses the same value.
        try:
            start_month = fiscal_year_start_month(company.get("fiscal_year_start"))
        except ValueError:
            start_month = 1
        this_start = fiscal_year_bounds(today, start_month)[0]
        if preset == "this_fy":
            return (this_start.isoformat(), today.isoformat())
        last_end = this_start - timedelta(days=1)
        return (fiscal_year_bounds(last_end, start_month)[0].isoformat(), last_end.isoformat())
    return ("", "")


def _parse_dates(request: Request, company: dict) -> tuple[str, str, str]:
    preset = request.query_params.get("preset", "")
    if preset and preset != "custom":
        date_from, date_to = _resolve_preset(preset, company)
        return date_from, date_to, preset
    date_from = request.query_params.get("from", "")
    date_to = request.query_params.get("to", "")
    if date_from or date_to:
        if date_from and date_to and date_from > date_to:
            date_from, date_to = date_to, date_from
        return date_from, date_to, "custom"
    dflt_from, dflt_to = _resolve_preset("this_fy", company)
    return dflt_from, dflt_to, "this_fy"


def _carried_dates(date_from: str, date_to: str, preset: str) -> dict:
    """The query parameters that bring a report back at the dates the user chose: the typed
    range, or the preset (which resolves again on each load)."""
    return {"from": date_from, "to": date_to} if preset == "custom" else {"preset": preset}


def _date_filter_bar(base_url: str, date_from: str, date_to: str, active_preset: str,
                     settings_link: str = "", extra_params: str = "", lang: str | None = None) -> FT:
    preset_links = []
    for key, label in _date_presets(lang):
        if key == "custom":
            continue
        href = f"{base_url}?preset={key}{extra_params}"
        preset_links.append(
            A(label, href=safe_url(href), cls=f"preset-btn {'preset-btn--active' if key == active_preset else ''}"),
        )

    # Carry the non-date params (tab, group_by, contact_id, ...) through the custom-range
    # submit as hidden fields; otherwise the GET form drops them and the page falls back to
    # its default view. The form's own field names (from/to/preset) cannot be duplicated.
    # Callers URL-encode their extra_params values, so decode here; the browser re-encodes
    # the hidden values on submit.
    hidden_params = [
        Input(type="hidden", name=k, value=v)
        for k, v in parse_qsl(extra_params.lstrip("&"), keep_blank_values=True)
        if k and k not in ("from", "to", "preset")
    ]

    custom_form = Form(
        *hidden_params,
        Input(type="date", name="from", value=date_from, max=date_to or "", cls="date-input", id="dfb-from"),
        Span("--", cls="date-sep"),
        Input(type="date", name="to", value=date_to, min=date_from or "", cls="date-input", id="dfb-to"),
        Button(t("btn.apply"), type="submit", cls="btn btn--secondary btn--sm"),
        Script(
            "(function(){"
            "var f=document.getElementById('dfb-from'),t=document.getElementById('dfb-to');"
            "if(!f||!t)return;"
            "f.addEventListener('change',function(){if(f.value)t.min=f.value;});"
            "t.addEventListener('change',function(){if(t.value)f.max=t.value;});"
            "})();"
        ),
        action=safe_url(base_url),
        method="get",
        cls="date-custom-form",
    )

    parts: list[FT] = [
        Div(*preset_links, cls="preset-bar"),
        custom_form,
    ]
    if settings_link:
        parts.append(A(icon("settings"), href=safe_url(settings_link), cls="settings-gear", title=t("reports.related_settings", lang)))

    return Div(*parts, cls="date-filter-bar")


# Report cards other than the financial reports on the /reports index: the
# operational reports of this module and core's tax returns. The index itself is
# owned by the accounting module, which also ships the financial reports, so the
# section still has a landing page when this module is not installed; it lists a
# card only when its route is registered.
OPERATIONAL_REPORTS: list[tuple[str, str, str]] = [
    ("/reports/ar-aging", "page.ar_aging", "rpt.ar_aging_desc"),
    ("/reports/ap-aging", "page.ap_aging", "rpt.ap_aging_desc"),
    ("/reports/sales?group_by=customer", "page.sales_report", "rpt.sales_desc"),
    ("/reports/purchases?group_by=supplier", "page.purchases_report", "rpt.purchases_desc"),
    ("/reports/expiring?days=30", "page.expiring_items", "rpt.expiring_desc"),
    (RETURNS_PATH, "page.tax_returns", "rpt.tax_returns_desc"),
]


def _aging_view(data: dict, label: str, carried: dict | None = None, sort: str = "outstanding", sort_dir: str = "desc",
                currency: str | None = None) -> FT:
    """The aging table; its sort links keep the ``carried`` filters (the chosen dates)."""
    raw_lines = data.get("lines", [])
    buckets = data.get("buckets", {})

    def _is_meaningful(l: dict) -> bool:
        total = to_float(l.get("total", 0) or l.get("outstanding", 0) or 0)
        if total != 0:
            return True
        for k in ("customer_name", "contact_name", "customer_id", "contact_id", "supplier_name", "supplier_id"):
            if str(l.get(k, "") or "").strip() and str(l.get(k, "") or "").strip() != "unknown":
                return True
        return False

    lines = [l for l in raw_lines if _is_meaningful(l)]

    if not lines:
        return empty_state_cta(t("reports.no_data_period"))

    def _get_outstanding(l: dict) -> float:
        return to_float(l.get("total", 0) or l.get("outstanding", 0) or 0)

    def _get_contact(l: dict) -> str:
        return str(l.get("customer_name", "") or l.get("supplier_name", "") or l.get("contact_name", "") or
                   l.get("customer_id", "") or l.get("supplier_id", "") or l.get("contact_id", "") or EMPTY)

    def _get_contact_id(l: dict) -> str:
        return str(l.get("customer_id", "") or l.get("supplier_id", "") or l.get("contact_id", "") or "")

    sort_keys = {
        "contact": lambda l: _get_contact(l).lower(),
        "outstanding": lambda l: _get_outstanding(l),
        "current": lambda l: to_float(l.get("current", 0) or 0),
        "d30": lambda l: to_float(l.get("d30", 0) or 0),
        "d60": lambda l: to_float(l.get("d60", 0) or 0),
        "d90": lambda l: to_float(l.get("d90", 0) or 0),
        "d90plus": lambda l: to_float(l.get("d90plus", 0) or 0),
    }
    lines = sorted(lines, key=sort_keys.get(sort, sort_keys["outstanding"]), reverse=(sort_dir == "desc"))

    def _th(label_txt: str, key: str) -> FT:
        return _sort_header(label_txt, key, sort, sort_dir, carried or {})

    def _row(l: dict) -> FT:
        cid = _get_contact_id(l)
        name = _get_contact(l)
        linked = bool(cid) and cid not in ("unlinked", "Unlinked", "unknown")
        contact_cell = Td(A(name, href=f"/crm/contacts/{cid}", cls="link") if linked else name)

        # Build doc list drilldown links using due_date ranges, counted back from the day the
        # API aged the balances on (the company's today).
        doc_type_param = "invoice" if label == "AR" else "purchase_order"
        status_param = "status_in=final,partial"

        def _bucket_link(amount, due_from_val: str | None, due_to_val: str | None) -> FT:
            if not to_float(amount or 0):
                return Td(fmt_money(amount, currency), cls="cell--number")
            if to_float(amount) < 0:
                # A credit: the party's statement shows the credit note and what it settled.
                cell = A(fmt_money(amount, currency), href=f"/reports/statement?account=c:{cid}", cls="drilldown-link") if linked \
                    else fmt_money(amount, currency)
                return Td(cell, cls="cell--number")
            params = f"doc_type={doc_type_param}&{status_param}"
            if linked:
                params += f"&contact_id={cid}"
            if due_from_val:
                params += f"&due_from={due_from_val}"
            if due_to_val:
                params += f"&due_to={due_to_val}"
            return Td(A(fmt_money(amount, currency), href=f"/docs?{params}", cls="drilldown-link"), cls="cell--number")

        from datetime import timedelta as _td
        today_d = date.fromisoformat(data["as_of"])

        return Tr(
            contact_cell,
            _bucket_link(l.get('current', 0), today_d.isoformat(), None),
            _bucket_link(l.get('d30', 0), (today_d - _td(days=30)).isoformat(), (today_d - _td(days=1)).isoformat()),
            _bucket_link(l.get('d60', 0), (today_d - _td(days=60)).isoformat(), (today_d - _td(days=31)).isoformat()),
            _bucket_link(l.get('d90', 0), (today_d - _td(days=90)).isoformat(), (today_d - _td(days=61)).isoformat()),
            _bucket_link(l.get('d90plus', 0), None, (today_d - _td(days=91)).isoformat()),
            Td(fmt_money(_get_outstanding(l), currency), cls="cell--number"),
        )

    bucket_totals = Div(
        *[
            Span(f"{t('reports.aging_current') if k == 'current' else k}: {fmt_money(v, currency)}", cls=f"val-chip {'val-chip--alert' if k not in ('current',) else ''}")
            for k, v in (buckets.items() if isinstance(buckets, dict) else [])
        ],
        cls="valuation-bar",
    )

    return Div(
        bucket_totals,
        Table(
            Thead(Tr(
                _th(t("th.contact"), "contact"),
                _th(t("reports.aging_current"), "current"),
                _th("1-30", "d30"),
                _th("31-60", "d60"),
                _th("61-90", "d90"),
                _th("90+", "d90plus"),
                _th(t("th.total"), "outstanding"),
            )),
            Tbody(*[_row(l) for l in lines]),
            cls="data-table",
        ),
    )


def _normalize_line(line: dict, group_by: str) -> dict:
    """Normalize backend line to display dict, passing through all extra fields."""
    base: dict
    if group_by == "customer":
        base = {
            "label": line.get("customer_name") or line.get("label", ""),
            "count": line.get("invoice_count") or line.get("count", 0),
            "total": line.get("total_revenue") or line.get("total", 0),
            "_id": line.get("customer_id", ""),
            "_link": f"/docs?type=invoice&contact_id={line.get('customer_id', '')}" if line.get("customer_id") else "/docs?type=invoice",
        }
    elif group_by == "supplier":
        base = {
            "label": line.get("supplier_name") or line.get("label", ""),
            "count": line.get("po_count") or line.get("count", 0),
            "total": line.get("total_spend") or line.get("total", 0),
            "_id": line.get("supplier_id", ""),
            "_link": f"/docs?type=purchase_order&contact_id={line.get('supplier_id', '')}" if line.get("supplier_id") else "/docs?type=purchase_order",
        }
    elif group_by == "item":
        base = {
            "label": line.get("item_name") or line.get("label", ""),
            "count": line.get("qty_sold") or line.get("qty_purchased") or line.get("count", 0),
            "total": line.get("total_revenue") or line.get("total_spend") or line.get("total", 0),
            "_id": line.get("item_id", ""),
            "_link": f"/inventory/{line.get('item_id', '')}",
        }
    elif group_by == "period":
        base = {
            "label": line.get("period") or line.get("label", ""),
            "count": line.get("invoice_count") or line.get("po_count") or line.get("count", 0),
            "total": line.get("total_revenue") or line.get("total_spend") or line.get("total", 0),
            "_link": "",
        }
    elif group_by == "price_range":
        base = {
            "label": line.get("item_name") or line.get("label", ""),
            "price_range": line.get("price_range", ""),
            "unit_price": line.get("unit_price", 0),
            "qty_sold": line.get("qty_sold", 0),
            "qty_purchased": line.get("qty_purchased", 0),
            "total": line.get("total_revenue") or line.get("total_spend") or line.get("total", 0),
            "_id": line.get("item_id", ""),
            "_link": f"/inventory/{line.get('item_id', '')}" if line.get("item_id") else "",
        }
    else:
        base = {
            "label": line.get("label", ""),
            "count": line.get("count", 0),
            "total": line.get("total", 0),
            "_link": "",
        }
    # Pass through all remaining fields from the original line
    for k, v in line.items():
        if k not in base:
            base[k] = v
    return base


def _kpi(label: str, value: str, cls_suffix: str = "") -> FT:
    return Div(
        Span(label, cls="report-kpi__label"),
        Span(value, cls=f"report-kpi__value{cls_suffix}"),
        cls="report-kpi",
    )


def _summary_bar(data: dict, currency: str | None, group_by: str, show_margin: bool = True) -> FT:
    """Render the KPI summary bar for sales/purchases reports."""
    total_rev = to_decimal(data.get("total_revenue") or data.get("total_spend") or data.get("total", 0))
    total_cost = to_decimal(data.get("total_cost", 0) or 0)
    gross_profit = to_decimal(data.get("gross_profit", 0) or 0)
    is_purchases = bool(to_decimal(data.get("total_spend") or 0) and not to_decimal(data.get("total_revenue") or 0))

    kpis = []
    if is_purchases:
        kpis.append(_kpi(t("reports.total_spend"), fmt_money(total_rev, currency)))
    else:
        kpis.append(_kpi(t("reports.total_revenue"), fmt_money(total_rev, currency)))
    if total_cost:
        kpis.append(_kpi(t("reports.total_cost"), fmt_money(total_cost, currency)))
    if gross_profit:
        gp_cls = " report-kpi__value--positive" if gross_profit >= 0 else " report-kpi__value--negative"
        kpis.append(_kpi(t("acct.gross_profit"), fmt_money(gross_profit, currency), gp_cls))
        if total_rev and show_margin:
            margin = gross_profit / total_rev * 100
            margin_cls = " report-kpi__value--positive" if margin >= 0 else " report-kpi__value--negative"
            kpis.append(_kpi(t("reports.margin_pct"), f"{margin:.1f}%", margin_cls))

    return Div(*kpis, cls="report-summary-bar")


def _sort_header(label_txt: str, key: str, sort: str, sort_dir: str, carried: dict) -> FT:
    """A report column header that sorts by ``key``, toggling the direction when it is the active
    sort; its link keeps the ``carried`` filters."""
    nd = "asc" if (sort == key and sort_dir == "desc") else "desc"
    marker = " ▲" if (sort == key and sort_dir == "asc") else (" ▼" if sort == key else "")
    return Th(A(f"{label_txt}{marker}", href="?" + urlencode({**carried, "sort": key, "dir": nd}), cls="sort-link"))


def _sales_view_columns(group_by: str, is_purchases: bool = False, show_margin: bool = True) -> list[tuple[str, str, str]]:
    """Return list of (header, key, css_class) for the report table columns."""
    def _strip(cols: list) -> list:
        return cols if show_margin else [(h, k, c) for h, k, c in cols if k != "margin_pct"]
    if group_by == "customer":
        return _strip([
            (t("th.customer"), "label", ""),
            (t("reports.num_invoices"), "count", "cell--right"),
            (t("acct.section_revenue"), "total", "cell--number"),
            (t("th.cost"), "total_cost", "cell--number"),
            (t("acct.gross_profit"), "gross_profit", "cell--number"),
            (t("reports.margin_pct"), "margin_pct", "cell--right"),
        ])
    if group_by == "supplier":
        return _strip([
            (t("reports.supplier"), "label", ""),
            (t("reports.num_orders"), "count", "cell--right"),
            (t("reports.spend"), "total", "cell--number"),
        ])
    if group_by == "item":
        if is_purchases:
            return _strip([
                (t("th.item"), "label", ""),
                (t("reports.qty_purchased"), "qty_purchased", "cell--right"),
                (t("reports.avg_unit_cost"), "avg_unit_cost", "cell--number"),
                (t("reports.total_spend"), "total", "cell--number"),
            ])
        return _strip([
            (t("th.item"), "label", ""),
            (t("reports.qty_sold"), "qty_sold", "cell--right"),
            (t("reports.avg_price"), "avg_price", "cell--number"),
            (t("acct.section_revenue"), "total", "cell--number"),
            (t("th.cost"), "total_cost", "cell--number"),
            (t("acct.gross_profit"), "gross_profit", "cell--number"),
            (t("reports.margin_pct"), "margin_pct", "cell--right"),
        ])
    if group_by == "period":
        label = t("reports.period")
        count_hdr = t("reports.num_orders") if is_purchases else t("reports.num_invoices")
        amount_hdr = t("reports.spend") if is_purchases else t("acct.section_revenue")
        cols = [(label, "label", ""), (count_hdr, "count", "cell--right"), (amount_hdr, "total", "cell--number")]
        if not is_purchases:
            cols += [(t("th.cost"), "total_cost", "cell--number"), (t("acct.gross_profit"), "gross_profit", "cell--number")]
        return cols
    if group_by == "price_range":
        if is_purchases:
            return _strip([
                (t("th.item"), "label", ""),
                (t("reports.price_range"), "price_range", ""),
                (t("th.unit_price"), "unit_price", "cell--number"),
                (t("reports.qty_purchased"), "qty_purchased", "cell--right"),
                (t("reports.spend"), "total", "cell--number"),
            ])
        return _strip([
            (t("th.item"), "label", ""),
            (t("reports.price_range"), "price_range", ""),
            (t("th.unit_price"), "unit_price", "cell--number"),
            (t("reports.qty_sold"), "qty_sold", "cell--right"),
            (t("acct.section_revenue"), "total", "cell--number"),
            (t("th.cost"), "total_cost", "cell--number"),
            (t("acct.gross_profit"), "gross_profit", "cell--number"),
            (t("reports.margin_pct"), "margin_pct", "cell--right"),
        ])
    # fallback
    return _strip([(t("reports.group"), "label", ""), (t("reports.count"), "count", "cell--right"), (t("label.amount"), "total", "cell--number")])


def _sales_view(data: dict, carried: dict, sort: str = "amount", sort_dir: str = "desc",
                currency: str | None = None, show_margin: bool = True) -> FT:
    """The report table; its sort links keep the ``carried`` filters (dates, grouping, period)."""
    raw_lines = data.get("lines", [])
    group_by = data.get("group_by", "")
    is_purchases = bool(to_decimal(data.get("total_spend") or 0) and not to_decimal(data.get("total_revenue") or 0))

    def _is_meaningful(l: dict) -> bool:
        if to_float(l.get("total", 0) or 0) != 0:
            return True
        if int(l.get("count", 0) or 0) != 0:
            return True
        return bool(str(l.get("label", "") or "").strip())

    lines = [_normalize_line(l, group_by) for l in raw_lines]
    lines = [l for l in lines if _is_meaningful(l)]

    if not lines:
        return empty_state_cta(t("reports.no_data_period"))

    cols = _sales_view_columns(group_by, is_purchases, show_margin=show_margin)

    sort_key_map = {
        "group": lambda l: str(l.get("label", "") or ""),
        "count": lambda l: float(l.get("count", 0) or 0),
        "amount": lambda l: to_float(l.get("total", 0) or 0),
    }
    lines = sorted(lines, key=sort_key_map.get(sort, sort_key_map["amount"]), reverse=(sort_dir == "desc"))

    def _th(label_txt: str, key: str) -> FT:
        return _sort_header(label_txt, key, sort, sort_dir, carried)

    def _cell(l: dict, key: str, css: str) -> FT:
        val = l.get(key)
        if val is None:
            return Td(EMPTY, cls=css)
        if key in ("total", "total_cost", "gross_profit", "avg_price", "avg_unit_cost", "unit_price"):
            return Td(fmt_money(val, currency), cls=css)
        if key == "margin_pct":
            margin = to_float(val or 0)
            color_cls = " report-kpi__value--positive" if margin >= 0 else " report-kpi__value--negative"
            return Td(Span(f"{margin:.1f}%", cls=f"report-kpi__value{color_cls}"), cls=css)
        link = l.get("_link", "")
        if key == "label" and link:
            return Td(A(str(val) or EMPTY, href=safe_url(link), cls="link"), cls=css)
        return Td(str(val) if val != "" else EMPTY, cls=css)

    def _row(l: dict) -> FT:
        return Tr(*[_cell(l, key, css) for _, key, css in cols])

    th_row = Tr(*[_th(hdr, "group" if key == "label" else ("count" if key == "count" else "amount" if key == "total" else key)) for hdr, key, _ in cols])

    return Div(
        _summary_bar(data, currency, group_by, show_margin=show_margin),
        Table(
            Thead(th_row),
            Tbody(*[_row(l) for l in lines]),
            cls="data-table",
        ),
    )


def _expiring_view(data: dict, days: int = 30, category_names: dict | None = None) -> FT:
    count = data.get("count", 0)
    items = data.get("lines", [])
    threshold = data.get("days_threshold", days)

    days_select = Select(
        *[Option(t("reports.n_days", n=d), value=str(d), selected=(d == threshold)) for d in [7, 14, 30, 60, 90]],
        name="days",
        hx_get="/reports/expiring",
        hx_trigger="change",
        hx_target="#main-content",
        hx_swap="outerHTML",
        hx_include="this",
        cls="form-input form-input--sm filter-select",
    )
    filters = filter_panel(
        "/reports/expiring",
        filter_field(t("filter.period"), days_select, field_id="expiring-days"),
        reset_href="/reports/expiring", panel_id="expiring-filters",
    )

    if not items:
        return Div(
            filters,
            empty_state_cta(t("reports.no_expiring")),
        )

    def _category(key: str | None) -> str:
        return category_label(key, (category_names or {}).get(key)) if key else ""

    def _row(i: dict) -> FT:
        dr = i.get("days_remaining")
        item_id = i.get("item_id") or i.get("entity_id") or ""
        sku = i.get("sku", "") or EMPTY
        name = i.get("name", "") or EMPTY
        sku_cell = Td(A(sku, href=f"/inventory/{item_id}", cls="link") if item_id else sku)
        name_cell = Td(A(name, href=f"/inventory/{item_id}", cls="link") if item_id else name)
        return Tr(
            sku_cell,
            name_cell,
            Td(_category(i.get("category")) or EMPTY),
            Td((i.get("expires_at") or "")[:10] or EMPTY),
            Td(str(dr) if dr is not None else EMPTY),
            Td(Span(i.get("status", "") or EMPTY, cls=f"badge badge--{i.get('status', '')}" if i.get("status") else "")),
        )

    return Div(
        Div(
            Span(t("reports.expiring_summary", count=count, days=threshold), cls="val-chip val-chip--alert"),
            cls="valuation-bar",
        ),
        filters,
        Table(
            Thead(Tr(Th(t("th.sku")), Th(t("th.name")), Th(t("th.category")), Th(t("th.expiry")), Th(t("th.days_left")), Th(t("th.status")))),
            Tbody(*[_row(i) for i in items]),
            cls="data-table",
        ),
    )


# Report kind -> (default grouping, title key).
_TRADE_REPORTS = {"sales": ("customer", "page.sales_report"), "purchases": ("supplier", "page.purchases_report")}
_PERIODS = ("daily", "weekly", "monthly")


def _report_select(name: str, options: list[tuple[str, str]], active: str, base_url: str, carried: dict) -> FT:
    """A report filter that reloads the report on change, sending its own value and the
    ``carried`` filters the user set elsewhere on the page."""
    return Select(
        *[Option(label, value=value, selected=(value == active)) for value, label in options],
        name=name,
        hx_get=base_url,
        hx_trigger="change",
        hx_target="#main-content",
        hx_swap="outerHTML",
        hx_include="this",
        hx_vals=json.dumps(carried),
        hx_push_url="true",
        cls="filter-select",
    )


def _group_by_filter(active: str, base_url: str, carried: dict, first_option: str = "customer") -> FT:
    options_map = {
        "customer": ["customer", "item", "period", "price_range"],
        "supplier": ["supplier", "item", "period", "price_range"],
    }
    options = options_map.get(first_option, ["customer", "item", "period", "price_range"])
    labels = {
        "customer": t("th.customer"),
        "supplier": t("reports.supplier"),
        "item": t("th.item"),
        "period": t("reports.period"),
        "price_range": t("reports.price_range"),
    }
    return _report_select("group_by", [(o, labels.get(o, o.title())) for o in options], active, base_url, carried)


def _period_filter(active: str, base_url: str, carried: dict) -> FT:
    return _report_select("period", [(p, t(f"label.{p}")) for p in _PERIODS], active, base_url, carried)

# Alias for module loader compatibility
setup_ui_routes = setup_routes
