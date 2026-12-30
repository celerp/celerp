# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

"""The parts of a list page (GEN-012): a header with a summary line, the status widgets, one
filters panel with a label above every filter, then the table and pager. The panel is a plain
GET form, so every filter lives in the URL (GDR 2m): selects submit on change, the search stays
live, and Apply shows only while a custom date range is being typed. Reset is a link to the page.

The filter panel and its fields are styled by their own classes in app.css, so they look the
same on any page. Only the header's summary line and title size need the page to wrap itself in
``Div(..., cls="list-page")``."""

from __future__ import annotations

import json
from urllib.parse import parse_qsl

from fasthtml.common import A, Button, Details, Div, Form, Input, Label, Option, Select, Span, Summary

from celerp.services.money import currency_dp

from ui.components.encode import as_js, call, safe_url
from ui.components.icons import icon
from ui.components.shell import page_header
from ui.components.table import breadcrumbs, currency_symbol
from ui.i18n import t

DATE_KEYS = ("preset", "from", "to")

# A preset submits at once and its from/to are dropped so they cannot override it; Custom only
# reveals the range (and the panel's Apply) for the dates to be typed.
_PERIOD_ON_CHANGE = (
    "var f=this.form,c=this.value==='custom';"
    "f.querySelectorAll('.period-custom').forEach(function(e){e.hidden=!c;});"
    "if(c){f.elements['from'].focus();return;}"
    "f.querySelectorAll('.date-input').forEach(function(i){i.disabled=true;});f.submit();"
)


def _presets(lang: str | None) -> list[tuple[str, str]]:
    # Imported here: the reports routes import the shell, which a component must not loop back into.
    from ui.routes.reports import _date_presets
    return _date_presets(lang)


def list_page_header(title: str, *actions, summary="") -> tuple:
    """The breadcrumb (Dashboard > the page, GEN-093), then the page title, its actions, and a
    muted summary line under the title (str or FT)."""
    return (breadcrumbs([(t("nav.dashboard"), "/dashboard"), (title, None)]),
            page_header(title, *actions, summary=summary))


def _holds_id(ft, element_id: str) -> bool:
    if getattr(ft, "attrs", {}).get("id") == element_id:
        return True
    return any(_holds_id(child, element_id) for child in getattr(ft, "children", ()) if hasattr(child, "attrs"))


def filter_field(label: str, control, *, field_id: str, wide: bool = False) -> object:
    """One filter: its label above its control, the label tied to the control by id. A control
    wrapped with extras (a search box with its help button) keeps its own id on the input."""
    if not control.attrs.get("id") and not _holds_id(control, field_id):
        control.attrs["id"] = field_id
    return Div(
        Label(label, fr=field_id, cls="filter-field-label"),
        control,
        cls="filter-field filter-field--wide" if wide else "filter-field",
    )


def select_field(name: str, label: str, options: list[tuple[str, str]], value: str, *,
                 lang: str | None = None, locked: bool = False,
                 on_change: str = call('this.form.submit')) -> object:
    """A labelled select that submits its form on change. options: [(value, label)], labels
    already translated. locked=True means the page fixes the value (a menu entry chose it), so
    only a hidden field carries it. on_change replaces the plain submit, e.g. to drop fields
    that the new value makes stale first; it is built with call()."""
    if locked:
        return Input(type="hidden", name=name, value=value)
    field_id = f"filter-{name}"
    return filter_field(label, Select(
        *[Option(text, value=key, selected=key == value) for key, text in options],
        name=name, id=field_id, cls="form-input form-input--sm filter-select",
        onchange=as_js(on_change),
    ), field_id=field_id)


def more_filters(*fields, applied: int = 0, lang: str | None = None) -> object:
    """The filters a page needs less often, behind one More filters button that says how many of
    them are applied. Escape or a click outside closes it (celerp-page.js, .doc-more)."""
    return Details(
        Summary(t("filter.more", lang), Span(str(applied), cls="filter-count") if applied else None,
                icon("chevron-down"), cls="btn btn--secondary"),
        Div(*fields, cls="doc-more-menu"), cls="doc-more filter-more",
    )


def list_toolbar(filters, columns="") -> object:
    """The one row above a list's table (GEN-069): its filters form, then Columns."""
    return Div(filters, Div(columns, cls="column-manager-row") if columns else "", cls="list-toolbar")


def period_fields(date_from: str, date_to: str, preset: str, *, lang: str | None = None) -> tuple:
    """(Period, From, To) for a filter panel. From and To show only for Custom."""
    is_custom = preset == "custom"
    period = filter_field(t("filter.period", lang), Select(
        *[Option(label, value=key, selected=key == preset) for key, label in _presets(lang)],
        name="preset", id="filter-preset", cls="form-input form-input--sm date-preset-select",
        onchange=_PERIOD_ON_CHANGE,
    ), field_id="filter-preset")
    date_from_field = filter_field(t("filter.from", lang), Input(
        type="date", name="from", id="filter-from", value=date_from, max=date_to or "",
        cls="form-input form-input--sm date-input",
    ), field_id="filter-from")
    date_to_field = filter_field(t("filter.to", lang), Input(
        type="date", name="to", id="filter-to", value=date_to, min=date_from or "",
        cls="form-input form-input--sm date-input",
    ), field_id="filter-to")
    for field in (date_from_field, date_to_field):
        field.attrs["class"] += " period-custom"
        field.attrs["hidden"] = not is_custom
    return period, date_from_field, date_to_field


def filter_panel(action: str, *fields, hidden: dict[str, str] | None = None, reset_href: str | None,
                 show_apply: bool = False, lang: str | None = None, panel_id: str | None = None,
                 submit_label: str | None = None) -> object:
    """The page's one filters form. hidden carries the state no field shows (sort, per page, a
    type fixed by the menu); empty values are dropped. Apply submits typed dates, so it shows
    with the custom range (show_apply, then toggled by the Period select). A panel whose fields
    do not submit on their own (typed text and dates only) passes submit_label for an
    always-visible primary submit in Apply's place."""
    hidden_inputs = [Input(type="hidden", name=k, value=v) for k, v in (hidden or {}).items() if v]
    submit = (Button(submit_label, type="submit", cls="btn btn--primary btn--sm") if submit_label else
              Button(t("btn.apply", lang), type="submit", cls="btn btn--secondary btn--sm period-custom",
                     hidden=not show_apply))
    return Form(
        *hidden_inputs,
        *fields,
        Div(
            submit,
            A(t("acct.filter_clear", lang), href=safe_url(reset_href), cls="btn btn--ghost btn--sm filter-reset")
            if reset_href is not None else None,
            cls="filter-actions",
        ),
        action=safe_url(action), method="get", cls="list-filters", **({"id": panel_id} if panel_id else {}),
    )


def date_range_select(base_url: str, date_from: str, date_to: str, preset: str,
                      extra_params: str = "", lang: str | None = None) -> object:
    """The one date control of a list page not yet on the panel: a preset dropdown that reveals
    a from/to range (with Apply) only when Custom is chosen. extra_params ("&k=v...") rides along
    as hidden fields so switching the dates keeps the search and every other filter."""
    hidden_params = [
        Input(type="hidden", name=k, value=v)
        for k, v in parse_qsl(extra_params.lstrip("&"), keep_blank_values=True)
        if k and k not in DATE_KEYS
    ]
    is_custom = preset == "custom"
    on_change = (
        "var f=this.form,r=f.querySelector('.date-range-custom'),c=this.value==='custom';"
        "r.hidden=!c;"
        "if(c){f.elements['from'].focus();return;}"
        "f.querySelectorAll('.date-input').forEach(function(i){i.disabled=true;});f.submit();"
    )
    return Form(
        *hidden_params,
        Select(
            *[Option(label, value=key, selected=key == preset) for key, label in _presets(lang)],
            name="preset", cls="form-input form-input--sm date-preset-select",
            aria_label=t("filter.date_range", lang), onchange=on_change,
        ),
        Span(
            Input(type="date", name="from", value=date_from, max=date_to or "", cls="date-input"),
            Span("--", cls="date-sep"),
            Input(type="date", name="to", value=date_to, min=date_from or "", cls="date-input"),
            Button(t("btn.apply", lang), type="submit", cls="btn btn--secondary btn--sm"),
            cls="date-range-custom", hidden=not is_custom,
        ),
        action=safe_url(base_url), method="get", cls="date-range-form",
    )


def list_footer_totals(totals, *, id: str | None = None, oob: bool = False) -> object:
    """The list footer's first row (GEN-069): the figures of every match, such as their count.
    ``id`` and ``oob`` let a live search send it again with the rows it found."""
    return Div(totals, cls="doc-summary list-footer-totals", id=id, **({"hx_swap_oob": "true"} if oob else {}))


def list_footer(totals, pager="", *, selection=None, totals_id: str | None = None) -> object:
    """The pinned footer of a list page (GEN-069): the figures of every match, or "N selected"
    with the selected rows' own figures while rows are ticked, over the rows per page, the range
    and the pager. The page wraps its table and this footer in ``data_list_fill="1"``."""
    return Div(list_footer_totals(totals, id=totals_id),
               list_selection_line([]) if selection is None else selection, pager, cls="list-footer")


def list_selection_line(sums: list[tuple], *, money: bool = False, currency: str | None = None,
                        units: dict[str, str] | None = None, lang: str | None = None) -> object:
    """The list footer's "N selected" line (GEN-069), hidden until rows are selected; then it
    takes the place of the totals of every match (celerp-page.js). ``sums`` names each figure as
    (field, label) or (field, label, unit field): the selected rows' own values of that field,
    added up per unit where a unit field is named, so units are never mixed. ``money`` shows
    them in ``currency``, the currency the rows show them in; ``units`` maps a unit to its name."""
    spec = [{"field": s[0], "label": s[1], **({"unit": s[2], "units": units or {}} if len(s) > 2 else {}),
             **({"money": True} if money else {})} for s in sums]
    # Money is shown as fmt_money shows it: the currency's symbol and decimal places.
    money_fmt = {"data_symbol": currency_symbol(currency), "data_dp": str(currency_dp(currency or "USD")),
                 "data_unvalued": t("chip.not_in_totals", lang)} if money else {}
    return Span(hidden=True, cls="doc-summary list-footer-selected", aria_live="polite",
                data_n=t("label.n_selected", lang), data_sums=json.dumps(spec), **money_fmt)
