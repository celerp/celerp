# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

from __future__ import annotations

import os
import sys
import zoneinfo as _zi
from datetime import date, timedelta
from typing import Any

from fasthtml.common import *
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

import ui.api_client as api
from ui.components.icons import icon, import_icon
from ui.api_client import APIError
from ui.components.attrs import hx_vals
from ui.components.shell import base_shell, page_header, flash, toast_header, page_title, error_flash
from ui.components.cards import section_card
from ui.components.tax_upgrade import tax_upgrade_links
from ui.components.operation_key import operation_key_input
from ui.components.preview_confirm import binding_input
from ui.components.table import EMPTY, bulk_toolbar, editable_cell, searchable_select, select_all_th, unwrap_address
from celerp.localization.subdivision import subdivision_label, subdivision_names
from celerp.localization.taxcodes import NoRateInForce, TaxCode, list_fingerprint, version_on
from celerp.tax_regimes import TAX_LIST_PAGES, TAX_TYPES, country_name, taxes_on
from celerp.services.currencies import KNOWN_CURRENCY_CODES
from celerp.services.periods import FISCAL_YEAR_STARTS
from celerp.services.units import plain_number
from celerp.services.field_schema import SYSTEM_ITEM_KEYS
from ui.components.currency import currency_combobox_td, currency_label
from ui.components.phone import phone_input_td as _phone_input_td
from ui.config import PAYMENT_TERMS_URL, PRIVACY_POLICY_URL
from ui.config import get_token as _token
from ui.security import not_permitted_redirect, owner_refusal
from ui.config import get_role as _get_role
from celerp.services.auth import MIN_PASSWORD_LENGTH
from celerp.services.pricing import PRICE_FACTOR_KEYS, ROUNDING_CHOICES
from ui.i18n import category_label, get_lang, lang_label, language_options, refusal_text, t, tier_label
from ui.routes.documents import _action_error
from ui.routes.reports import _company_today
from ui.routes.setup import business_type_label, business_type_options
from ui.components.encode import call, EVENT, html_response, inert_media_type, safe_url, THIS
from celerp.services.money import to_float


# Where a page moves a browser's older column copy (celerp-page.js importBrowserColumns).
_KEEP_SAVED_PREFS = "/column-prefs/keep-saved"

def _refusal_message(e: APIError) -> str:
    """An API refusal as its message in the user's language."""
    return refusal_text(e.data or e.detail) or str(e.detail)


def _refusal(e: APIError) -> FT:
    """An API refusal as its message in the user's language, shown where the action was taken."""
    return P(_refusal_message(e), cls="cell-error")


async def _check_permission(
    request: Request, key: str, *, page_view: bool = False
) -> Response | None:
    """Return None if the caller holds the named permission, else a redirect.

    The role and its permission overrides are read from authenticated API state
    (``GET /companies/me`` returns the DB-authoritative ``current_role`` and the
    company settings), never from the client-held cookie, which is unsigned and
    forgeable.

    Failure handling splits by caller intent:
    - No token, or the API rejects the token (401): converge to ``/login``.
    - Any other API failure (transient 5xx / connection error): a mutation or
      privileged-action gate (the default) hard-denies to ``/dashboard`` because
      it cannot confirm the permission; a page-view gate (``page_view=True``)
      returns None so the route renders its own neutral/empty state rather than
      bouncing a logged-in user off their page.
    """
    from celerp.services.permissions import role_has_permission
    token = _token(request)
    if not token:
        return RedirectResponse("/login", status_code=302)
    try:
        company = await api.get_company(token)
    except APIError as e:
        if e.status == 401:
            return RedirectResponse("/login", status_code=302)
        if page_view:
            return None
        return RedirectResponse("/dashboard", status_code=302)
    request.state.auth_company = company
    role = api.role_from_company(company)
    settings = company.get("settings") or {}
    if not role_has_permission(settings, role, key):
        return not_permitted_redirect(request)
    return None


def authorize_in_process(session, request: Request, key: str) -> None:
    """Register on an in-process database session the authority _check_permission
    verified through the API (company, role, the permission ``key``), so the company lock
    judges it again before the write: access revoked meanwhile is refused (403). The user
    is the subject of the token the API just accepted."""
    import uuid

    from celerp.modules.loader import route_module
    from celerp.services.permissions import authorize_request
    from ui.config import get_claims

    company = request.state.auth_company
    authority = authorize_request(session, uuid.UUID(str(company["id"])),
                                  uuid.UUID(str(get_claims(request)["sub"])),
                                  api.role_from_company(company), route_module(request.scope))
    authority.keys.add(key)


async def _category_name(token: str, key: str) -> str:
    """The name a category shows the user, from the company's stored names."""
    try:
        names = await api.get_category_display_names(token)
    except Exception:
        names = {}
    return category_label(key, names.get(key))


async def _category_field_count(token: str, key: str) -> int:
    try:
        return len((await api.get_company_category_schemas(token)).get(key, []))
    except Exception:
        return 0


def _cat_fields_url(key: str) -> str:
    """The page listing one category's fields."""
    from urllib.parse import quote
    return f"/settings/inventory?tab=categories&cat={quote(key, safe='')}"


def _category_row(key: str, display_name: str, field_count: int) -> FT:
    """Single category Tr for the Your Categories table."""
    from urllib.parse import quote as _q
    return Tr(
        Td(
            Span(display_name, cls="cat-name-display",
                 hx_get=f"/settings/categories/{_q(key, safe='')}/edit",
                 hx_target="closest tr",
                 hx_swap="outerHTML"),
            cls="cell your-cats-name",
        ),
        Td(str(field_count), cls="cell cell--center your-cats-fields"),
        Td(
            A(t("settings.edit"),
              href=_cat_fields_url(key),
              cls="btn btn--secondary btn--xs"),
            Button("x", cls="btn btn--danger btn--xs",
                   hx_delete=f"/settings/categories/{_q(key, safe='')}",
                   hx_target="closest tr",
                   hx_swap="outerHTML"),
            cls="cell cell--action your-cats-action",
        ),
        cls="data-row",
    )


def _category_editor(key: str, value: str, error: FT | None = None) -> FT:
    """The rename row for a category: the name box holding ``value``, Save and Cancel, and a
    refused rename's reason under the box, so a refusal keeps the row and what was typed."""
    return Tr(
        Td(
            Form(
                Input(type="text", name="new_name", value=value,
                      cls="form-input form-input--sm cat-add-input",
                      autofocus=True),
                Button(t("btn.save"), type="submit", cls="btn btn--primary btn--xs"),
                Button(t("btn.cancel"), type="button", cls="btn btn--secondary btn--xs",
                       hx_get=f"/settings/categories/{key}/cancel",
                       hx_target="closest tr",
                       hx_swap="outerHTML"),
                hx_patch=f"/settings/categories/{key}",
                hx_target="closest tr",
                hx_swap="outerHTML",
                cls="cat-add-form",
            ),
            error or "",
            colspan="3", cls="cell",
        ),
        cls="data-row",
    )


# ── Constrained field options ────────────────────────────────────────────

# IANA timezones - canonical names only (no deprecated aliases)
_TIMEZONES: list[str] = sorted(
    tz for tz in _zi.available_timezones()
    if "/" in tz and not tz.startswith("Etc/") and not tz.startswith("SystemV/")
) + ["UTC"]

def _tz_offset_str(tz_name: str) -> str:
    """Return 'UTC+7' / 'UTC-5:30' for a given IANA timezone name."""
    import datetime
    tz = _zi.ZoneInfo(tz_name)
    offset = datetime.datetime.now(tz).utcoffset()
    total_min = int(offset.total_seconds() / 60)
    h, m = divmod(abs(total_min), 60)
    sign = "+" if total_min >= 0 else "-"
    return f"UTC{sign}{h}" if m == 0 else f"UTC{sign}{h}:{m:02d}"

# Precompute search strings: "Asia/Bangkok UTC+7" - built once at startup
_TZ_SEARCH: dict[str, str] = {tz: f"{tz} {_tz_offset_str(tz)}" for tz in _TIMEZONES}

# (raw fiscal-year-start value -> translation key); labels resolved at render (R1)
_FISCAL_MONTHS: list[tuple[str, str]] = [
    (v, f"settings.fiscal_month_{m}")
    for v, m in zip(FISCAL_YEAR_STARTS, ("jan", "feb", "mar", "apr", "may", "jun",
                                         "jul", "aug", "sep", "oct", "nov", "dec"))
]

# Fields that use constrained selects/comboboxes instead of free-text input
_COMPANY_SELECT_FIELDS = frozenset({"currency", "timezone", "fiscal_year_start"})




def _load_cat_schema_sorted(fields_raw: list[dict]) -> list[dict]:
    return sorted(fields_raw, key=lambda x: x.get("position", 0))


# ── DRY tax/terms CRUD registration helpers ──────────────────────────────

_TAX_FIELDS = frozenset({"name", "rate", "tax_type", "is_default", "is_compound", "description"})
_TAX_BOOL_FIELDS = frozenset({"is_default", "is_compound"})
_TAX_SELECT_FIELDS = _TAX_BOOL_FIELDS | {"tax_type"}
# A rate version's editable fields, each with its cell editor type.
_VERSION_FIELDS = {"rate": "rate", "valid_from": "date", "valid_to": "date"}
_YES_NO = {"true": True, "yes": True, "1": True, "false": False, "no": False, "0": False}


def _tax_fingerprint(prefix: str, taxes: list[dict], oob: bool = False) -> FT:
    """The fingerprint of the tax list a table rendered, sent with every edit of that table so
    the server refuses an edit made on a list someone else changed since (a save swaps in the
    fingerprint of the list it left)."""
    return Input(type="hidden", id=f"{prefix}-fingerprint", name="fingerprint", value=list_fingerprint(taxes),
                 **({"hx_swap_oob": "true"} if oob else {}))


def _list_delete(gname: str, pname: str, redir: str, *, fingerprinted: bool = False):
    """DELETE /{idx} for a settings list kept as one array: drop that row and save the rest;
    a ``fingerprinted`` list is saved with the fingerprint of the list the row was deleted from."""
    async def delete_row(request: Request, idx: int):
        from starlette.responses import Response as _R
        token = _token(request)
        if not token:
            return _R("", status_code=401, headers={"HX-Redirect": "/login"})
        try:
            rows = await getattr(api, gname)(token)
            if 0 <= idx < len(rows):
                rows.pop(idx)
                # htmx sends a DELETE's values in the query string.
                await getattr(api, pname)(token, rows, *([request.query_params.get("fingerprint", "")] if fingerprinted else []))
        except APIError as e:
            return api.refusal_response(e)
        return _R("", status_code=204, headers={"HX-Redirect": redir})
    return delete_row


def _register_tax_crud(app, prefix: str, get_fn_name: str, patch_fn_name: str, redirect_url: str):
    """Register GET edit, PATCH, POST new, DELETE for tax CRUD at /settings/{prefix}/...

    get_fn_name/patch_fn_name are attribute names on the ``api`` module, resolved
    at call time so that ``unittest.mock.patch`` can intercept them.
    """

    async def _read_taxes(request: Request, gname: str) -> list[dict] | FT:
        """The list ``gname`` reads, or the cell-error paragraph to show instead."""
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        try:
            return await getattr(api, gname)(token)
        except APIError as e:
            if e.status == 401:
                raise
            return P(str(e.detail), cls="cell-error")

    async def _tax_at(request: Request, gname: str, idx: int, field: str) -> dict | FT:
        """The tax row ``idx`` of the list ``gname`` reads (an empty row past its end), or the
        cell-error paragraph to show instead."""
        if idx < 0 or field not in _TAX_FIELDS:
            return P(t("error.invalid_value"), cls="cell-error")
        taxes = await _read_taxes(request, gname)
        if not isinstance(taxes, list):
            return taxes
        return taxes[idx] if idx < len(taxes) else {}

    async def _version_at(request: Request, gname: str, idx: int, v: int, field: str) -> dict | FT:
        """Rate version ``v`` of tax row ``idx``, or the cell-error paragraph to show instead."""
        taxes = await _read_taxes(request, gname)
        if not isinstance(taxes, list):
            return taxes
        if field not in _VERSION_FIELDS or not (0 <= idx < len(taxes) and 0 <= v < len(taxes[idx]["versions"])):
            return P(t("error.invalid_value"), cls="cell-error")
        return taxes[idx]["versions"][v]

    async def _cell_day(request: Request, field: str) -> date | None:
        """The company's today for a rate cell (the rate shown is the one in force that day)."""
        return date.fromisoformat(await _company_today(_token(request))) if field == "rate" else None

    def _make_edit(pfx, gname):
        async def tax_field_edit(request: Request, idx: int, field: str):
            tax = await _tax_at(request, gname, idx, field)
            if not isinstance(tax, dict):
                return tax
            restore_url = f"/settings/{pfx}/{idx}/{field}/display"
            esc_js = call("celerpCellKey", THIS, EVENT, {"url": restore_url})
            if field in _TAX_SELECT_FIELDS:
                if field in _TAX_BOOL_FIELDS:
                    val = str(bool(tax.get(field))).lower()
                    choices = [("true", "settings.yes"), ("false", "settings.no")]
                else:
                    val = str(tax.get(field, "") or "")
                    choices = [(v, f"enum.tax_type.{v}") for v in TAX_TYPES]
                return Td(
                    Select(
                        *[Option(t(label), value=v, selected=(v == val)) for v, label in choices],
                        name="value",
                        hx_patch=f"/settings/{pfx}/{idx}/{field}",
                        hx_target="closest td", hx_swap="outerHTML", hx_include=f"this,#{pfx}-fingerprint",
                        hx_trigger="change",
                        cls="cell-input cell-input--select", autofocus=True,
                        onkeydown=esc_js,
                    ),
                    cls="cell cell--editing",
                )
            # Typed fields use the shared cell editor: Enter saves, Escape restores, and an
            # untouched editor puts the shown cell back without a write.
            val = _rate_on(tax, await _cell_day(request, field)) if field == "rate" else tax.get(field)
            if field == "rate" and val not in (None, ""):
                val = plain_number(to_float(val))
            return editable_cell(str(idx), field, val, cell_type="rate" if field == "rate" else "text",
                                 patch_url=f"/settings/{pfx}/{idx}/{field}", restore_url=restore_url,
                                 cls_extra="cell--number" if field == "rate" else "",
                                 include=f"#{pfx}-fingerprint")
        return tax_field_edit

    def _make_display(pfx, gname):
        async def tax_field_display(request: Request, idx: int, field: str):
            """The display cell again (the Escape cancel handler)."""
            tax = await _tax_at(request, gname, idx, field)
            if not isinstance(tax, dict):
                return tax
            return _tax_display_cell(idx, field, tax, await _cell_day(request, field), prefix=pfx)
        return tax_field_display

    def _make_patch(pfx, gname, pname):
        async def tax_field_patch(request: Request, idx: int, field: str):
            token = _token(request)
            if not token:
                return P(t("error.session_expired"), cls="cell-error")
            if idx < 0 or field not in _TAX_FIELDS:
                return P(t("error.invalid_value"), cls="cell-error")
            form = await request.form()
            value = str(form.get("value", ""))
            if field in _TAX_BOOL_FIELDS and value.strip().lower() not in _YES_NO:
                return P(t("settings.value_must_be_yes_or_no"), cls="cell-error")
            if field == "tax_type" and value not in TAX_TYPES:
                return P(t("error.invalid_tax_type", value=repr(value)), cls="cell-error")
            if field == "rate":
                try:
                    rate = api.typed_amount(value)
                except APIError as e:
                    return P(str(e.detail), cls="cell-error")
                except ValueError:
                    return P(t("settings.rate_must_be_a_number"), cls="cell-error")
            day = await _cell_day(request, field)
            at = None
            try:
                taxes = await getattr(api, gname)(token)
                if idx < len(taxes):
                    if field == "rate":
                        # The rate shown is the one in force today, so the edit changes that version.
                        try:
                            at = version_on(TaxCode.model_validate(taxes[idx]), day)
                        except NoRateInForce:
                            return P(t("settings.no_rate_in_force", name=taxes[idx].get("name", ""), date=day),
                                     cls="cell-error")
                        taxes[idx]["versions"][at]["rate"] = rate
                    elif field in _TAX_BOOL_FIELDS:
                        taxes[idx][field] = _YES_NO[value.strip().lower()]
                    else:
                        taxes[idx][field] = value
                await getattr(api, pname)(token, taxes, str(form.get("fingerprint", "")))
                taxes = await getattr(api, gname)(token)
            except APIError as e:
                if e.status == 401:
                    raise
                return P(str(e.detail), cls="cell-error")
            tax = taxes[idx] if idx < len(taxes) else {}
            # The version the rate cell edited also shows in the rate versions under the row.
            version = (_version_cell(pfx, idx, at, "rate", tax["versions"][at], oob=True)
                       if at is not None and at < len(tax.get("versions", [])) else "")
            return (_tax_display_cell(idx, field, tax, day, prefix=pfx), version,
                    _tax_fingerprint(pfx, taxes, oob=True))
        return tax_field_patch

    def _make_version_edit(pfx, gname):
        async def version_field_edit(request: Request, idx: int, v: int, field: str):
            version = await _version_at(request, gname, idx, v, field)
            if not isinstance(version, dict):
                return version
            val = version.get(field)
            if field == "rate":
                val = plain_number(float(val))
            base = f"/settings/{pfx}/{idx}/versions/{v}/{field}"
            return editable_cell(f"{idx}-{v}", field, "" if val is None else str(val), cell_type=_VERSION_FIELDS[field],
                                 patch_url=base, restore_url=f"{base}/display",
                                 cls_extra="cell--number" if field == "rate" else "", include=f"#{pfx}-fingerprint")
        return version_field_edit

    def _make_version_display(pfx, gname):
        async def version_field_display(request: Request, idx: int, v: int, field: str):
            """The version cell again (the Escape cancel handler)."""
            version = await _version_at(request, gname, idx, v, field)
            if not isinstance(version, dict):
                return version
            return _version_cell(pfx, idx, v, field, version)
        return version_field_display

    def _make_version_patch(pfx, gname, pname):
        async def version_field_patch(request: Request, idx: int, v: int, field: str):
            token = _token(request)
            form = await request.form()
            raw = str(form.get("value", "")).strip()
            if field == "rate":
                try:
                    value = float(raw)
                except ValueError:
                    return P(t("settings.rate_must_be_a_number"), cls="cell-error")
            elif field in _VERSION_FIELDS:
                try:
                    value = date.fromisoformat(raw).isoformat() if raw else None
                except ValueError:
                    return P(t("error.date_invalid", value=raw), cls="cell-error")
            else:
                return P(t("error.invalid_value"), cls="cell-error")
            try:
                taxes = await getattr(api, gname)(token)
                if not (0 <= idx < len(taxes) and 0 <= v < len(taxes[idx]["versions"])):
                    return P(t("error.invalid_value"), cls="cell-error")
                taxes[idx]["versions"][v][field] = value
                await getattr(api, pname)(token, taxes, str(form.get("fingerprint", "")))
                taxes = await getattr(api, gname)(token)
            except APIError as e:
                if e.status == 401:
                    raise
                return P(str(e.detail), cls="cell-error")
            tax = taxes[idx]
            # A version's rate or dates can change the rate in force today, shown in the row above.
            return (_version_cell(pfx, idx, v, field, tax["versions"][v]),
                    _tax_display_cell(idx, "rate", tax, await _cell_day(request, "rate"), prefix=pfx, oob=True),
                    _tax_fingerprint(pfx, taxes, oob=True))
        return version_field_patch

    def _make_add_version(gname, pname, redir):
        async def add_version(request: Request, idx: int):
            from starlette.responses import Response as _R
            token = _token(request)
            try:
                taxes = await getattr(api, gname)(token)
                if 0 <= idx < len(taxes):
                    _append_version(taxes[idx]["versions"], date.fromisoformat(await _company_today(token)))
                    await getattr(api, pname)(token, taxes, str((await request.form()).get("fingerprint", "")))
            except APIError as e:
                return api.refusal_response(e)
            return _R("", status_code=204, headers={"HX-Redirect": redir})
        return add_version

    def _make_remove_version(gname, pname, redir):
        async def remove_version(request: Request, idx: int, v: int):
            from starlette.responses import Response as _R
            token = _token(request)
            try:
                taxes = await getattr(api, gname)(token)
                if 0 <= idx < len(taxes) and 0 <= v < len(taxes[idx]["versions"]):
                    # The server refuses a code left with no version.
                    taxes[idx]["versions"].pop(v)
                    await getattr(api, pname)(token, taxes, request.query_params.get("fingerprint", ""))
            except APIError as e:
                return api.refusal_response(e)
            return _R("", status_code=204, headers={"HX-Redirect": redir})
        return remove_version

    def _make_new(gname, pname, redir):
        async def create_tax(request: Request):
            from starlette.responses import Response as _R
            token = _token(request)
            if not token:
                return _R("", status_code=401, headers={"HX-Redirect": "/login"})
            try:
                taxes = await getattr(api, gname)(token)
                taxes.append({"name": "New Tax", "tax_type": "sales", "versions": [{"rate": 0.0}]})
                await getattr(api, pname)(token, taxes, str((await request.form()).get("fingerprint", "")))
            except APIError as e:
                return api.refusal_response(e)
            return _R("", status_code=204, headers={"HX-Redirect": redir})
        return create_tax

    app.get(f"/settings/{prefix}/{{idx}}/{{field}}/edit")(_make_edit(prefix, get_fn_name))
    app.patch(f"/settings/{prefix}/{{idx}}/{{field}}")(_make_patch(prefix, get_fn_name, patch_fn_name))
    app.get(f"/settings/{prefix}/{{idx}}/{{field}}/display")(_make_display(prefix, get_fn_name))
    app.post(f"/settings/{prefix}/new")(_make_new(get_fn_name, patch_fn_name, redirect_url))
    app.delete(f"/settings/{prefix}/{{idx}}")(_list_delete(get_fn_name, patch_fn_name, redirect_url, fingerprinted=True))
    versions = f"/settings/{prefix}/{{idx}}/versions"
    app.get(f"{versions}/{{v}}/{{field}}/edit")(_make_version_edit(prefix, get_fn_name))
    app.get(f"{versions}/{{v}}/{{field}}/display")(_make_version_display(prefix, get_fn_name))
    app.patch(f"{versions}/{{v}}/{{field}}")(_make_version_patch(prefix, get_fn_name, patch_fn_name))
    app.post(versions)(_make_add_version(get_fn_name, patch_fn_name, redirect_url))
    app.delete(f"{versions}/{{v}}")(_make_remove_version(get_fn_name, patch_fn_name, redirect_url))


def _register_terms_crud(app, prefix: str, get_fn_name: str, patch_fn_name: str, redirect_url: str):
    """Register GET edit, PATCH, POST new, DELETE for terms CRUD at /settings/{prefix}/..."""

    def _make_edit(pfx, gname):
        async def term_field_edit(request: Request, idx: int, field: str):
            token = _token(request)
            if not token:
                return P(t("error.session_expired"), cls="cell-error")
            try:
                terms = await getattr(api, gname)(token)
            except APIError as e:
                return P(e.detail, cls="cell-error")
            term = terms[idx] if idx < len(terms) else {}
            val = str(term.get(field, "") or "")
            input_type = "number" if field == "days" else "text"
            return Td(
                Input(
                    type=input_type, name="value", value=val,
                    hx_patch=f"/settings/{pfx}/{idx}/{field}",
                    hx_target="closest td", hx_swap="outerHTML", hx_include="this",
                    hx_trigger="blur delay:200ms",
                    cls="cell-input" + (" cell-input--number" if input_type == "number" else ""),
                    autofocus=True,
                ),
                cls="cell cell--editing",
            )
        return term_field_edit

    def _make_patch(pfx, gname, pname):
        async def term_field_patch(request: Request, idx: int, field: str):
            token = _token(request)
            if not token:
                return P(t("error.session_expired"), cls="cell-error")
            form = await request.form()
            value = str(form.get("value", ""))
            if field == "days":
                try:
                    days = api.typed_amount(value)
                except APIError as e:
                    return P(str(e.detail), cls="cell-error")
                except ValueError:
                    return P(t("error.days_must_be_number"), cls="cell-error")
                if days < 0:
                    return P(t("error.days_negative"), cls="cell-error")
                if not days.is_integer():
                    return P(t("error.days_must_be_number"), cls="cell-error")
            try:
                terms = await getattr(api, gname)(token)
                if idx < len(terms):
                    terms[idx][field] = int(days) if field == "days" else value
                await getattr(api, pname)(token, terms)
                terms = await getattr(api, gname)(token)
            except APIError as e:
                return P(str(e.detail), cls="cell-error")
            term = terms[idx] if idx < len(terms) else {}
            return _term_display_cell(idx, field, term, prefix=pfx)
        return term_field_patch

    def _make_new(gname, pname, redir):
        async def create_term(request: Request):
            from starlette.responses import Response as _R
            token = _token(request)
            if not token:
                return _R("", status_code=401, headers={"HX-Redirect": "/login"})
            try:
                terms = await getattr(api, gname)(token)
                terms.append({"name": "New Term", "days": 30, "description": ""})
                await getattr(api, pname)(token, terms)
            except APIError as e:
                return api.refusal_response(e)
            return _R("", status_code=204, headers={"HX-Redirect": redir})
        return create_term


    app.get(f"/settings/{prefix}/{{idx}}/{{field}}/edit")(_make_edit(prefix, get_fn_name))
    app.patch(f"/settings/{prefix}/{{idx}}/{{field}}")(_make_patch(prefix, get_fn_name, patch_fn_name))
    app.post(f"/settings/{prefix}/new")(_make_new(get_fn_name, patch_fn_name, redirect_url))
    app.delete(f"/settings/{prefix}/{{idx}}")(_list_delete(get_fn_name, patch_fn_name, redirect_url))


def _toast_response(message: str, *fragments: FT):
    """Swap the given fragments and surface ``message`` as an auto-dismissing error toast,
    so no stale error text persists in the page."""
    return html_response(fragments, headers=toast_header(message, "error"))


def _status_error(status_id: str, message: str, oob: FT | None = None):
    """Error for an auto-saving control: toast the message and reset the inline status
    span. ``oob`` optionally re-syncs a related element (e.g. a select showing a
    rejected choice)."""
    span = Span("", id=status_id, cls="settings-hint")
    return _toast_response(message, span, oob) if oob is not None else _toast_response(message, span)


def _pl_cell_error(idx: int, field: str, pl: dict, prefix: str, message: str):
    """Failed cell save: swap the saved display value back into the cell and toast the
    error. The cell stays click-to-edit for a retry."""
    return _toast_response(message, _price_list_display_cell(idx, field, pl, prefix=prefix))


def _register_price_lists_crud(app, prefix: str, get_fn_name: str, patch_fn_name: str, redirect_url: str):
    """Register GET edit, PATCH, POST new, DELETE for price list CRUD at /settings/{prefix}/..."""

    def _make_edit(pfx, gname):
        async def price_list_field_edit(request: Request, idx: int, field: str):
            token = _token(request)
            if not token:
                return P(t("error.session_expired"), cls="cell-error")
            try:
                price_lists = await getattr(api, gname)(token)
            except APIError as e:
                api.raise_if_signed_out(e)
                return P(e.detail, cls="cell-error")
            pl = price_lists[idx] if idx < len(price_lists) else {}
            val = str(pl.get(field, "") or "")
            if field == "multiplier":
                return Td(
                    Input(
                        type="number", name="value", value=val, step="any", min="0",
                        placeholder=EMPTY,
                        title=t("settings.factor_tooltip"),
                        # Validate before sending: an unparseable entry reads as "" from a
                        # number input and would otherwise save as an unintended clear.
                        hx_validate="true",
                        hx_patch=f"/settings/{pfx}/{idx}/{field}",
                        hx_target="closest td", hx_swap="outerHTML", hx_include="this",
                        hx_trigger="blur delay:200ms, keyup[key=='Enter']",
                        cls="cell-input",
                        autofocus=True,
                    ),
                    cls="cell cell--editing",
                )
            if field == "rounding":
                def _selected(choice: str) -> bool:
                    try:
                        return val != "" and to_float(val) == to_float(choice)
                    except ValueError:
                        return False
                return Td(
                    Select(
                        Option(EMPTY, value="", selected=(val == "")),
                        *[Option(c, value=c, selected=_selected(c)) for c in ROUNDING_CHOICES],
                        name="value",
                        title=t("settings.rounding_tooltip"),
                        hx_patch=f"/settings/{pfx}/{idx}/{field}",
                        hx_target="closest td", hx_swap="outerHTML", hx_include="this",
                        hx_trigger="change",
                        cls="cell-input cell-input--select", autofocus=True,
                    ),
                    cls="cell cell--editing",
                )
            if field == "prices_include_tax":
                included = pl.get(field) is True
                return Td(
                    Select(
                        Option(t("settings.yes"), value="true", selected=included),
                        Option(t("settings.no"), value="false", selected=not included),
                        name="value",
                        title=t("settings.prices_include_tax_tooltip"),
                        hx_patch=f"/settings/{pfx}/{idx}/{field}",
                        hx_target="closest td", hx_swap="outerHTML", hx_include="this",
                        hx_trigger="change",
                        cls="cell-input cell-input--select", autofocus=True,
                    ),
                    cls="cell cell--editing",
                )
            return Td(
                Input(
                    type="text", name="value", value=val,
                    hx_patch=f"/settings/{pfx}/{idx}/{field}",
                    hx_target="closest td", hx_swap="outerHTML", hx_include="this",
                    hx_trigger="blur delay:200ms, keyup[key=='Enter']",
                    cls="cell-input",
                    autofocus=True,
                ),
                cls="cell cell--editing",
            )
        return price_list_field_edit

    def _make_patch(pfx, gname, pname):
        async def price_list_field_patch(request: Request, idx: int, field: str):
            token = _token(request)
            if not token:
                return P(t("error.session_expired"), cls="cell-error")
            form = await request.form()
            value = str(form.get("value", ""))
            try:
                price_lists = await getattr(api, gname)(token)
                renamed_base: str | None = None
                renamed_default = False
                if idx < len(price_lists):
                    if field in PRICE_FACTOR_KEYS:
                        if value.strip() == "":
                            price_lists[idx].pop(field, None)
                            if field == "multiplier":
                                # Rounding only applies to a derived list; clearing the factor clears it too.
                                price_lists[idx].pop("rounding", None)
                        else:
                            try:
                                price_lists[idx][field] = api.typed_amount(value)
                            except APIError:
                                raise  # a figure the books cannot keep: refused below naming it
                            except ValueError:
                                return _pl_cell_error(idx, field, price_lists[idx], pfx,
                                                      t("settings.enter_a_number_greater_than_0"))
                    elif field == "prices_include_tax":
                        price_lists[idx][field] = value == "true"
                    else:
                        if field == "name":
                            # Base and default are stored by name; a rename must carry them along
                            # (the base atomically, so validation holds through the write).
                            old_name = price_lists[idx].get("name", "")
                            if old_name == await api.get_base_price_list(token):
                                renamed_base = value
                            renamed_default = old_name == await api.get_default_price_list(token)
                        price_lists[idx][field] = value
                await getattr(api, pname)(token, price_lists, base_price_list=renamed_base)
                if renamed_default:
                    await api.patch_default_price_list(token, value)
                price_lists = await getattr(api, gname)(token)
            except APIError as e:
                # Re-fetch so the cell reverts to the value the server actually holds.
                api.raise_if_signed_out(e)
                try:
                    price_lists = await getattr(api, gname)(token)
                    pl = price_lists[idx] if idx < len(price_lists) else {}
                except APIError as reread:
                    api.raise_if_signed_out(reread)
                    pl = {}
                return _pl_cell_error(idx, field, pl, pfx, _refusal_message(e))
            pl = price_lists[idx] if idx < len(price_lists) else {}
            cell = _price_list_display_cell(idx, field, pl, prefix=pfx)
            if field == "name":
                # Re-render both selectors OOB so they reflect the new name. Returned as
                # sibling fragments, NOT wrapped in a Div: an HTML5 parser drops a <td>
                # nested inside a <div>, which would destroy the swapped name cell.
                try:
                    base_name = await api.get_base_price_list(token)
                    default_name = await api.get_default_price_list(token)
                except APIError as e:
                    api.raise_if_signed_out(e)
                    return cell
                visible_names = [p.get("name", "") for p in price_lists if p.get("name") != "Cost"]
                all_names = [p.get("name", "") for p in price_lists]
                return (
                    cell,
                    _pl_select("default-price-list-select", "/settings/default-price-list",
                               "#default-price-list-status", visible_names, default_name, oob=True),
                    _pl_select("base-price-list-select", "/settings/base-price-list",
                               "#base-price-list-status", all_names, base_name, oob=True),
                )
            return cell
        return price_list_field_patch

    def _make_new(gname, pname, redir):
        async def create_price_list(request: Request):
            from starlette.responses import Response as _R
            token = _token(request)
            if not token:
                return _R("", status_code=401, headers={"HX-Redirect": "/login"})
            try:
                price_lists = await getattr(api, gname)(token)
                # Unique placeholder name: list names key derivation, default, and base.
                names = {pl.get("name", "") for pl in price_lists}
                name, n = "New Price List", 2
                while name in names:
                    name, n = f"New Price List {n}", n + 1
                price_lists.append({"name": name, "description": ""})
                await getattr(api, pname)(token, price_lists)
            except APIError as e:
                return _action_error(_refusal_message(e))
            return _R("", status_code=204, headers={"HX-Redirect": redir})
        return create_price_list

    def _make_delete(gname, pname, redir, get_default_fn_name: str):
        async def delete_price_list(request: Request, idx: int):
            from starlette.responses import Response as _R
            token = _token(request)
            if not token:
                return _R("", status_code=401, headers={"HX-Redirect": "/login"})
            try:
                price_lists = await getattr(api, gname)(token)
                default_name = await getattr(api, get_default_fn_name)(token)
                if 0 <= idx < len(price_lists):
                    name = price_lists[idx].get("name", "")
                    if name == "Retail":
                        return _action_error(t("settings.retail_price_list_cannot_be_deleted"))
                    if name in ("Cost", "Wholesale"):
                        return _action_error(t("settings.system_price_list_cannot_be_deleted").replace("{name}", name))
                    if name == default_name:
                        return _action_error(t("settings.default_price_list_cannot_be_deleted").replace("{name}", name))
                    base_name = await api.get_base_price_list(token)
                    if name == base_name:
                        return _action_error(t("settings.base_price_list_cannot_be_deleted").replace("{name}", name))
                    price_lists.pop(idx)
                    await getattr(api, pname)(token, price_lists)
            except APIError as e:
                return _action_error(_refusal_message(e))
            return _R("", status_code=204, headers={"HX-Redirect": redir})
        return delete_price_list

    app.get(f"/settings/{prefix}/{{idx}}/{{field}}/edit")(_make_edit(prefix, get_fn_name))
    app.patch(f"/settings/{prefix}/{{idx}}/{{field}}")(_make_patch(prefix, get_fn_name, patch_fn_name))
    app.post(f"/settings/{prefix}/new")(_make_new(get_fn_name, patch_fn_name, redirect_url))
    app.delete(f"/settings/{prefix}/{{idx}}")(_make_delete(get_fn_name, patch_fn_name, redirect_url, "get_default_price_list"))


def _company_reset_card(company_name: str) -> FT:
    """Reset this company card, inside the Danger Zone. Errors show inside the dialog."""
    from ui.routes.company_backup import DOWNLOAD
    modal_id = "company-reset-modal"
    step1_id = "company-reset-step1"
    step2_id = "company-reset-step2"
    input_id = "company-reset-confirm-input"
    btn_id   = "company-reset-confirm-btn"
    close_js = f"document.getElementById('{modal_id}').close()"

    to_step2_js = (
        f"document.getElementById('{step1_id}').style.display='none';"
        f"document.getElementById('{step2_id}').style.display='block';"
        f"document.getElementById('{input_id}').focus();"
    )
    validate_js = f"document.getElementById('{btn_id}').disabled=this.value!==this.dataset.name;"

    return Div(
        P(t("settings.company_reset_desc"), cls="settings-help-text"),
        Button(t("settings.reset_this_company"),
               type="button",
               cls="btn btn--outline btn--danger",
               onclick=f"document.getElementById('{modal_id}').showModal()"),
        Dialog(
            # Step 1: warning and the optional company backup
            Div(
                Div(
                    Div(
                        Span(icon("alert-triangle"), cls="reset-modal__icon"),
                        H3(t("settings.reset_this_company_q"), cls="modal-dialog__title reset-modal__title--danger"),
                        cls="reset-modal__title-row",
                    ),
                    Button(icon("x"), type="button", cls="modal-dialog__close", aria_label=t("btn.close"),
                           onclick=close_js),
                    cls="modal-dialog__header",
                ),
                Div(
                    P(Strong(company_name)),
                    P(t("settings.company_reset_warning")),
                    P(Strong(t("settings.company_reset_kept"))),
                    Div(
                        A(t("settings.download_backup_first"),
                          href=DOWNLOAD,
                          cls="btn btn--sm btn--ghost",
                          onclick=to_step2_js,
                          download=True),
                        Button(t("settings.skip_continue"),
                               type="button",
                               cls="btn btn--sm btn--secondary",
                               onclick=to_step2_js),
                        cls="modal-dialog__actions",
                    ),
                    cls="reset-modal__body",
                ),
                id=step1_id,
            ),
            # Step 2: type the company name to confirm
            Form(
                Div(
                    H3(t("settings.confirm_deletion"), cls="modal-dialog__title reset-modal__title--danger"),
                    Button(icon("x"), type="button", cls="modal-dialog__close", aria_label=t("btn.close"),
                           onclick=close_js),
                    cls="modal-dialog__header",
                ),
                Div(
                    Div(id="company-reset-flash"),
                    P(t("settings.type_reset_prefix"), Strong(company_name), t("settings.type_reset_suffix")),
                    Input(type="text", id=input_id, name="company_name",
                          autocomplete="off", cls="form-input",
                          data_name=company_name, oninput=validate_js),
                    Div(
                        Button(t("settings.reset_this_company"),
                               type="submit",
                               id=btn_id,
                               cls="btn btn--danger",
                               disabled=True),
                        Button(t("btn.cancel"),
                               type="button",
                               cls="btn btn--ghost",
                               onclick=close_js),
                        cls="modal-dialog__actions",
                    ),
                    cls="reset-modal__body",
                ),
                id=step2_id,
                style="display:none",
                hx_post="/settings/company/reset",
                hx_target="#company-reset-flash",
                hx_swap="innerHTML",
            ),
            id=modal_id,
            cls="modal-dialog",
        ),
        cls="settings-card settings-card--danger",
    )


def setup_routes(app):

    async def column_prefs_save(request: Request):
        """Save the signed-in user's column setup ({table: layout or null}) to their server copy,
        the one every device reads. Posted to _KEEP_SAVED_PREFS it moves a browser's older copy:
        the parts the user has saved are kept."""
        token = _token(request)
        if not token:
            return Response(status_code=401)
        try:
            prefs = await request.json()
        except ValueError:
            return Response(status_code=400)
        try:
            await api.patch_column_prefs(token, prefs, keep_saved=request.url.path == _KEEP_SAVED_PREFS)
        except APIError as e:
            return api.refusal_response(e)
        return Response(status_code=204)

    app.post("/column-prefs")(column_prefs_save)
    app.post(_KEEP_SAVED_PREFS)(column_prefs_save)

    @app.get("/settings")
    async def settings_redirect(request: Request):
        """Redirect legacy /settings to the new /settings/general."""
        # Preserve tab redirects for backward-compat deep links
        tab = request.query_params.get("tab", "")
        _SALES_TABS = {"taxes", "terms"}
        _INVENTORY_TABS = {"schema", "locations", "import-history", "bulk-attach", "verticals"}
        _ACCOUNTING_TABS = {"bank-accounts"}
        if tab in _SALES_TABS:
            return RedirectResponse(f"/settings/sales?tab={tab}", status_code=302)
        if tab in _ACCOUNTING_TABS:
            return RedirectResponse(f"/settings/accounting?tab={tab}", status_code=302)
        if tab in _INVENTORY_TABS:
            if tab == "schema":
                cat_tab = request.query_params.get("cat_tab", "")
                dest = f"/settings/inventory?tab=category-library"
                if cat_tab:
                    dest += f"&cat={cat_tab}"
                return RedirectResponse(dest, status_code=302)
            if tab == "verticals":
                return RedirectResponse("/settings/inventory?tab=category-library", status_code=302)
            return RedirectResponse(f"/settings/inventory?tab={tab}", status_code=302)
        # general tabs + default
        if tab == "cloud-relay":
            return RedirectResponse("/settings/cloud", status_code=302)
        if tab == "ai":
            return RedirectResponse("/ai", status_code=302)
        if tab in {"company", "users", "modules", "backup"}:
            return RedirectResponse(f"/settings/general?tab={tab}", status_code=302)
        return RedirectResponse("/settings/general", status_code=302)

    # ── Preference endpoints ─────────────────────────────────────────
    @app.get("/settings/preferences/{key}/edit")
    async def preference_edit(request: Request, key: str):
        """HTMX: return editable select for a dashboard preference."""
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        try:
            company = await api.get_company(token)
        except APIError as e:
            return P(e.detail, cls="cell-error")
        current = str(company.get(key, "") or "")
        lang = get_lang(request)
        options = _preference_choices(key, lang)
        if not options:
            return P(t("msg.unknown_preference"), cls="cell-error")
        return Td(
            Select(
                *[Option(label, value=val, selected=(val == current))
                  for val, label in options.items()],
                name="value",
                hx_patch=f"/settings/preferences/{key}",
                hx_target="closest td", hx_swap="outerHTML", hx_include="this",
                hx_trigger="change",
                cls="cell-input cell-input--select", autofocus=True,
            ),
            cls="cell cell--editing",
        )

    @app.patch("/settings/preferences/{key}")
    async def preference_patch(request: Request, key: str):
        """HTMX: save a dashboard preference, return display cell."""
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        form = await request.form()
        raw = str(form.get("value", ""))
        # Coerce numeric preferences
        value: str | int = int(raw) if key == "default_per_page" and raw.isdigit() else raw
        try:
            await api.patch_company(token, {key: value})
        except APIError as e:
            return P(str(e.detail), cls="cell-error")
        return _preference_display_cell(key, value, get_lang(request))

    # ── Password change (POST only - UI is in settings_general) ──────
    @app.post("/settings/password")
    async def settings_password_submit(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        form = await request.form()
        current = str(form.get("current_password", ""))
        new_pw = str(form.get("new_password", ""))
        confirm = str(form.get("confirm_password", ""))
        lang = get_lang(request)

        if not current or not new_pw:
            return _password_form(error=t("settings.all_fields_required", lang), lang=lang)
        if new_pw != confirm:
            return _password_form(error=t("settings.passwords_do_not_match", lang), lang=lang)
        if len(new_pw) < MIN_PASSWORD_LENGTH:
            return _password_form(error=t("settings.password_min_length", lang), lang=lang)
        try:
            await api.change_password(token, current, new_pw)
        except APIError as e:
            return _password_form(error=e.detail, lang=lang)
        # A successful change rotates the user's session on the server, so the
        # current cookie is now dead. Clear both cookies and redirect to login
        # with a clear reason rather than leaving the user on a settings page
        # with a silently revoked session.
        from ui.config import clear_session_cookies
        resp = Response("", status_code=204, headers={"HX-Redirect": "/login?reason=password-changed"})
        clear_session_cookies(resp, request)
        return resp

    @app.get("/settings/company/companies-list")
    async def company_settings_companies_list(request: Request):
        """HTMX fragment: list of all user's companies with switch links."""
        token = _token(request)
        if not token:
            return Response(content="", media_type="text/html")
        return await _companies_list_response(token, get_lang(request))

    @app.post("/settings/company/{company_id}/reactivate")
    async def company_settings_reactivate(request: Request, company_id: str):
        """Reactivate a deactivated company from "Your companies"; the session stays in
        the company the user is working in. Answers with the refreshed list."""
        token = _token(request)
        if not token:
            return Response(content="", media_type="text/html")
        lang = get_lang(request)
        try:
            done = await api.reactivate_company(token, company_id)
        except APIError as e:
            return await _companies_list_response(token, lang, P(str(e.detail), cls="cell-error"))
        mine = await api.my_companies(token)
        name = next((c.get("company_name", "") for c in mine.get("items", [])
                     if c.get("company_id") == company_id), "")
        notice = [P(t("settings.company_reactivated", lang, name=name), cls="flash flash--success")]
        if done.get("connectors_to_reconnect"):
            notice.append(P(t("settings.company_reactivated_reconnect", lang,
                              names=", ".join(done["connectors_to_reconnect"])), cls="flash flash--warning"))
        return await _companies_list_response(token, lang, *notice)

    # ── Company PATCH endpoints ──────────────────────────────────────
    @app.get("/settings/company/{field}/edit")
    async def company_field_edit(request: Request, field: str):
        """HTMX: return editable input for a company field."""
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        try:
            company = await api.get_company(token)
        except APIError as e:
            api.raise_if_signed_out(e)
            return P(e.detail, cls="cell-error")
        val = str(company.get(field, "") or "")

        if field == "phone":
            return _phone_input_td(
                value=val,
                patch_url=f"/settings/company/phone",
                cancel_url=f"/settings/company/phone/display",
                field_id="company-phone",
            )

        if field == "currency":
            return currency_combobox_td(
                value=val,
                hidden_id=f"company-{field}-input",
                patch_url=f"/settings/company/{field}",
                cancel_url=f"/settings/company/{field}/display",
            )

        if field == "fiscal_year_start":
            return Td(
                Select(
                    *[Option(t(label), value=v, selected=(v == val)) for v, label in _FISCAL_MONTHS],
                    name="value",
                    id=f"company-{field}-input",
                    cls="cell-input cell-input--select", autofocus=True,
                ),
                *_company_cell_buttons(field),
                onkeydown=_SAVE_CANCEL_KEYS,
                cls="cell cell--editing",
            )

        if field == "country":
            from ui.routes.setup import tax_country_options
            return Td(
                searchable_select(
                    "value", tax_country_options(val), value=val,
                    aria_label=t("label.country"), autofocus=True,
                    hx_patch=f"/settings/company/{field}",
                    hx_target="closest td", hx_swap="outerHTML", hx_trigger="change",
                ),
                cls="cell cell--editing",
            )

        if field == "document_language":
            return Td(
                searchable_select(
                    "value", language_options(), value=val,
                    aria_label=t("label.document_language"), autofocus=True,
                    hx_patch=f"/settings/company/{field}",
                    hx_target="closest td", hx_swap="outerHTML", hx_trigger="change",
                ),
                cls="cell cell--editing",
            )

        if field == "vertical":
            # Searchable combobox: the preset catalog can exceed ten entries.
            return Td(
                Div(
                    Input(
                        type="text", value=business_type_label(val) or "",
                        placeholder=t("setup.choose_business_type"),
                        cls="cell-input combobox-input", autofocus=True,
                    ),
                    Input(type="hidden", name="value", value=val, id=f"company-{field}-input"),
                    Div(
                        *[Div(label, cls="combobox-option", data_value=value,
                              data_search=f"{value} {label}".lower())
                          for value, label in business_type_options()],
                        cls="combobox-list",
                    ),
                    cls="combobox-wrap",
                ),
                *_company_cell_buttons(field),
                cls="cell cell--editing",
            )

        if field == "timezone":
            # Searchable combobox - searches both IANA name and UTC offset
            return Td(
                Div(
                    Input(
                        type="text", value=val, placeholder=t("msg.search_timezone_placeholder"),
                        cls="cell-input combobox-input", autofocus=True,
                    ),
                    Input(type="hidden", name="value", value=val,
                          id=f"company-{field}-input"),
                    Div(
                        *[Div(
                            Span(tz, cls="tz-name"),
                            Span(_tz_offset_str(tz), cls="tz-offset"),
                            cls="combobox-option",
                            data_value=tz,
                            data_search=_TZ_SEARCH[tz],
                          ) for tz in _TIMEZONES],
                        cls="combobox-list",
                    ),
                    cls="combobox-wrap",
                ),
                *_company_cell_buttons(field),
                cls="cell cell--editing",
            )

        return Td(
            Input(
                type="date" if field == "opening_balance_date" else "text", name="value", value=val,
                id=f"company-{field}-input",
                cls="cell-input",
                autofocus=True,
            ) if field != "address" else Textarea(
                val,
                name="value",
                id=f"company-{field}-input",
                cls="cell-input",
                rows="3",
                autofocus=True,
            ),
            *_company_cell_buttons(field),
            onkeydown=_SAVE_CANCEL_KEYS,
            cls="cell cell--editing",
        )

    @app.get("/settings/company/{field}/display")
    async def company_field_display(request: Request, field: str):
        """HTMX: return read-only display cell (used by Cancel button)."""
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        try:
            company = await api.get_company(token)
        except APIError as e:
            return P(e.detail, cls="cell-error")
        return _company_display_cell(field, company.get(field))

    @app.patch("/settings/company/{field}")
    async def company_field_patch(request: Request, field: str):
        """HTMX: save a company field, return display cell."""
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        form = await request.form()
        value = str(form.get("value", ""))

        # Server-side validation for constrained fields
        if field == "name" and not value.strip():
            return P(t("error.company_name_blank"), cls="cell-error")
        if field == "slug":
            import re as _re
            if not value.strip() or not _re.fullmatch(r"[a-z0-9][a-z0-9\-]*", value.strip()):
                return P(t("error.invalid_slug"), cls="cell-error")
        # A withdrawn currency the books are already kept in may be saved unchanged; the API refuses moving to one.
        if field == "currency" and value not in KNOWN_CURRENCY_CODES:
            return P(t("error.invalid_currency", value=repr(value)), cls="cell-error")
        if field == "fiscal_year_start" and value not in FISCAL_YEAR_STARTS:
            return P(t("error.invalid_fiscal_year", value=repr(value)), cls="cell-error")
        if field == "timezone":
            try:
                _zi.ZoneInfo(value)
            except (_zi.ZoneInfoNotFoundError, KeyError):
                return P(t("error.invalid_timezone", value=value), cls="cell-error")

        if field == "vertical":
            if value not in dict(business_type_options()):
                return P(t("setup.unknown_business_type", value=repr(value)), cls="cell-error")
            try:
                result = await api.set_business_type(token, value)
            except APIError as e:
                api.raise_if_signed_out(e)
                return P(str(e.detail), cls="cell-error")
            cell = _company_display_cell(field, value)
            restart = bool(result.get("restart_required"))
            if restart:
                # The type's modules load on the next restart, which is run from the Modules page.
                cell.children = (*cell.children, A(t("settings.restart_needed"), href="/modules",
                                                   cls="badge badge--warning ml-sm"))
            changes = _business_type_change_lines(result.get("changes") or {})
            headline = t("settings.business_type_saved_restart" if restart else "settings.business_type_saved")
            # Changes made on the user's behalf stay on screen until dismissed.
            return html_response(cell, headers=toast_header("\n".join([headline, *changes]), "success",
                                                 persist=restart or bool(changes)))

        try:
            # No document language is English: the empty choice clears the setting.
            await api.patch_company(token, {field: (value or None) if field == "document_language" else value})
            company = await api.get_company(token)
        except APIError as e:
            api.raise_if_signed_out(e)
            return P(str(e.detail), cls="cell-error")
        flat = {**company, **(company.get("settings") or {})}
        return _company_display_cell(field, flat.get(field))

    # ── An owner resets a staff member's password ────────────────────
    # Registered before the field editor, whose path would otherwise take /password/edit.
    @app.get("/settings/users/{user_id}/password/edit")
    async def user_password_edit(request: Request, user_id: str):
        """The form, or, when this viewer cannot reset this member, the reason and who can."""
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        try:
            await api.can_reset_user_password(token, user_id)
        except APIError as e:
            return _user_password_refusal(user_id, str(e.detail), own_row=_is_own_row(request, user_id))
        return _user_password_form(user_id)

    @app.get("/settings/users/{user_id}/actions")
    async def user_actions_cell(request: Request, user_id: str):
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        try:
            users = (await api.get_users(token)).get("items", [])
            _, install_owner_id = await _users_viewer(request, token)
        except APIError as e:
            return P(str(e.detail), cls="cell-error")
        user = next((u for u in users if u.get("id") == user_id), {"id": user_id})
        return _user_actions_cell(user, install_owner_id=install_owner_id, lang=get_lang(request))

    @app.post("/settings/users/{user_id}/password")
    async def user_password_post(request: Request, user_id: str):
        """Set a staff member's new password; their sessions end and they are told at
        their next sign-in. Undo: reset it again. A refusal shows in the cell; success
        redraws the users card with what happened."""
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        form = await request.form()
        password, confirm = str(form.get("password", "")), str(form.get("confirm", ""))
        if password != confirm:
            return _user_password_form(user_id, t("settings.passwords_do_not_match"))
        lang = get_lang(request)
        try:
            await api.reset_user_password(token, user_id, password)
        except APIError as e:
            return _user_password_form(user_id, str(e.detail), own_row=_is_own_row(request, user_id))
        try:
            users = (await api.get_users(token)).get("items", [])
            settings = (await api.get_company(token)).get("settings")
            card = await users_tab_for(request, token, users, settings, lang,
                                       flash(t("users.reset_password_done", lang), "success"))
        except APIError:
            # The reset is done; only the redraw failed, so the cell says so.
            return Td(flash(t("users.reset_password_done", lang), "success"), cls="cell")
        return html_response(card, headers={"HX-Retarget": "#users-card", "HX-Reswap": "outerHTML"})

    # ── Users PATCH endpoints ────────────────────────────────────────
    @app.get("/settings/users/{user_id}/{field}/edit")
    async def user_field_edit(request: Request, user_id: str, field: str):
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        try:
            users = (await api.get_users(token)).get("items", [])
        except APIError as e:
            return P(e.detail, cls="cell-error")
        user = next((u for u in users if u.get("id") == user_id), {})
        val = str(user.get(field, "") or "")
        if field == "role":
            return Td(
                Select(
                    *[Option(t(f"settings.{r}"), value=r, selected=(r == val)) for r in ["owner", "admin", "manager", "operator", "viewer"]],
                    name="value",
                    hx_patch=f"/settings/users/{user_id}/{field}",
                    hx_target="closest td", hx_swap="outerHTML", hx_include="this",
                    hx_trigger="change",
                    cls="cell-input cell-input--select", autofocus=True,
                ),
                cls="cell cell--editing",
            )
        if field == "is_active":
            return Td(
                Select(
                    Option(t("th.active"), value="true", selected=val.lower() == "true"),
                    Option(t("settings.inactive"), value="false", selected=val.lower() != "true"),
                    name="value",
                    hx_patch=f"/settings/users/{user_id}/{field}",
                    hx_target="closest td", hx_swap="outerHTML", hx_include="this",
                    hx_trigger="change",
                    cls="cell-input cell-input--select", autofocus=True,
                ),
                cls="cell cell--editing",
            )
        # Only role and status are editable here. Name and email are set when the
        # user is invited and the backend user PATCH rejects them, so an edit
        # request for any other field returns the plain, non-clickable cell.
        return _user_display_cell(user_id, field, user.get(field))

    @app.patch("/settings/users/{user_id}/{field}")
    async def user_field_patch(request: Request, user_id: str, field: str):
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        if field not in ("role", "is_active"):
            # Name and email are not editable here (the backend user PATCH accepts
            # only role and is_active); ignore a stray patch and re-render the
            # plain cell rather than sending a request the API would reject.
            try:
                users = (await api.get_users(token)).get("items", [])
            except APIError as e:
                return P(str(e.detail), cls="cell-error")
            user = next((u for u in users if u.get("id") == user_id), {})
            return _user_display_cell(user_id, field, user.get(field))
        form = await request.form()
        value = str(form.get("value", ""))
        patch_data = {field: value}
        if field == "is_active":
            new_active = value.lower() == "true"
            # Block self-deactivation
            if not new_active:
                import base64, json as _json
                try:
                    payload_b64 = token.split(".")[1]
                    payload_b64 += "=" * (-len(payload_b64) % 4)
                    claims = _json.loads(base64.b64decode(payload_b64))
                    if str(claims.get("sub", "")) == str(user_id):
                        return P(t("error.cannot_deactivate_self"), cls="cell-error")
                except Exception:
                    pass
            patch_data[field] = new_active
        if field == "role" and value != "owner":
            # Block if this is the last owner
            try:
                users_now = (await api.get_users(token)).get("items", [])
                owner_count = sum(1 for u in users_now if u.get("role") == "owner" and u.get("is_active", True))
                is_currently_owner = any(u.get("id") == user_id and u.get("role") == "owner" for u in users_now)
                if is_currently_owner and owner_count <= 1:
                    return P(t("company.err_last_owner_demote"), cls="cell-error")
            except APIError:
                pass
        try:
            await api.patch_user(token, user_id, patch_data)
            users = (await api.get_users(token)).get("items", [])
        except APIError as e:
            return P(str(e.detail), cls="cell-error")
        user = next((u for u in users if u.get("id") == user_id), {})
        return _user_display_cell(user_id, field, user.get(field))

    @app.post("/settings/users/{user_id}/installation-owner")
    async def user_install_owner_post(request: Request, user_id: str):
        """Hand installation ownership to another active user of this company and
        redraw the users card in place. Undo: the new owner can hand it back the
        same way; the previous owner cannot take it back alone, because the
        installation has exactly one owner and the handover would mean nothing if
        they could. The confirm step says so before anything changes."""
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        lang = get_lang(request)
        try:
            users = (await api.get_users(token)).get("items", [])
            settings = (await api.get_company(token)).get("settings")
        except APIError as e:
            return error_flash(e)
        target = next((u for u in users if u.get("id") == user_id), {})
        try:
            await api.transfer_install_owner(token, user_id)
            notice = flash(t("settings.install_owner_moved", lang,
                             name=target.get("name") or target.get("email") or ""), "success")
        except APIError as e:
            notice = error_flash(e)
        return await users_tab_for(request, token, users, settings, lang, notice)

    # ── Role permission matrix ───────────────────────────────────────
    @app.patch("/settings/roles/{perm_key}/{role_key}")
    async def role_permission_patch(request: Request, perm_key: str, role_key: str):
        from celerp.services.permissions import PERMISSIONS
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        form = await request.form()
        granted = str(form.get("granted", "")).lower() == "true"
        perm = next((p for p in PERMISSIONS if p.key == perm_key), None)
        if perm is None:
            return P(t("settings.unknown_permission", perm_key=perm_key), cls="cell-error")
        try:
            await api.patch_role_permission(token, perm_key, role_key, granted)
            company = await api.get_company(token)
        except APIError as e:
            return P(str(e.detail), cls="cell-error")
        return _role_matrix_row(perm, company.get("settings"), is_owner=True)

    # ── Invite user ──────────────────────────────────────────────────
    @app.get("/settings/users/new")
    async def invite_user_page(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        lang = get_lang(request)
        return await base_shell(
            page_header(t("btn.create_user", lang), A(t("btn.back", lang), href="/settings/general?tab=users", cls="btn btn--secondary")),
            Div(
                H3(t("settings.new_user", lang), cls="settings-section-title"),
                Form(
                    Table(
                        Tr(Td(t("label.name", lang), cls="detail-label"),
                           Td(Input(type="text", name="name", placeholder=t("settings.full_name"), cls="cell-input", required=True))),
                        Tr(Td(t("label.email", lang), cls="detail-label"),
                           Td(Input(type="email", name="email", placeholder="user@example.com", cls="cell-input", required=True))),
                        Tr(Td(t("label.password", lang), cls="detail-label"),
                           Td(Input(type="password", name="password", placeholder=t("settings.temporary_password"), cls="cell-input", required=True))),
                        Tr(Td(t("label.role", lang), cls="detail-label"),
                           Td(Select(
                               Option(t("settings.owner"), value="owner"),
                               Option(t("settings.admin"), value="admin"),
                               Option(t("settings.manager"), value="manager"),
                               Option(t("settings.operator"), value="operator"),
                               Option(t("settings.viewer"), value="viewer"),
                               name="role", cls="cell-input cell-input--select",
                           ))),
                        cls="detail-table",
                    ),
                    Div(
                        Button(t("btn.create_user", lang), type="submit", cls="btn btn--primary"),
                        A(t("btn.cancel", lang), href="/settings/general?tab=users", cls="btn btn--secondary ml-sm"),
                        cls="mt-md",
                    ),
                    Div(id="invite-error"),
                    hx_post="/settings/users/new",
                    hx_target="#invite-error",
                    hx_swap="innerHTML",
                ),
                cls="settings-card",
            ),
            title=page_title("btn.create_user"),
            nav_active="settings",
            lang=lang,
            request=request,
        )

    @app.post("/settings/users/new")
    async def invite_user_submit(request: Request):
        from starlette.responses import Response as _R
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="error-banner")
        form = await request.form()
        name = str(form.get("name", "")).strip()
        email = str(form.get("email", "")).strip()
        password = str(form.get("password", "")).strip()
        role = str(form.get("role", "operator")).strip()
        if not name or not email or not password:
            return P(t("error.name_email_password_required"), cls="error-banner")
        try:
            await api.create_user(token, {"name": name, "email": email, "password": password, "role": role})
        except APIError as e:
            api.raise_if_signed_out(e)
            return P(api.error_message(e), cls="error-banner")
        # Redirect to users tab on success
        return _R("", status_code=204, headers={"HX-Redirect": "/settings/general?tab=users"})

    # ── Taxes PATCH endpoints ────────────────────────────────────────
    _register_tax_crud(app, "taxes", "get_taxes", "patch_taxes", TAX_LIST_PAGES["sales"])
    _register_tax_crud(app, "purchasing-taxes", "get_purchasing_taxes", "patch_purchasing_taxes", TAX_LIST_PAGES["purchase"])

    # ── Payment Terms PATCH endpoints ────────────────────────────────
    _register_terms_crud(app, "terms", "get_payment_terms", "patch_payment_terms", PAYMENT_TERMS_URL)
    _register_terms_crud(app, "purchasing-terms", "get_purchasing_payment_terms", "patch_purchasing_payment_terms", "/settings/purchasing?tab=terms")

    # ── Price Lists CRUD endpoints ───────────────────────────────────
    _register_price_lists_crud(app, "price-lists", "get_price_lists", "patch_price_lists", "/settings/contacts?tab=price-lists")

    @app.post("/settings/default-price-list")
    async def set_default_price_list(request: Request):
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        form = await request.form()
        name = str(form.get("name", "")).strip()
        if not name:
            return _status_error("default-price-list-status", t("settings.name_required"))
        try:
            await api.patch_default_price_list(token, name)
        except APIError as e:
            return _status_error("default-price-list-status", _refusal_message(e))
        return Span(t("settings._saved"), id="default-price-list-status", cls="flash flash--success")

    @app.post("/settings/base-price-list")
    async def set_base_price_list(request: Request):
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        form = await request.form()
        name = str(form.get("name", "")).strip()
        if not name:
            return _status_error("base-price-list-status", t("settings.name_required"))
        try:
            await api.patch_base_price_list(token, name)
        except APIError as e:
            # Re-sync the select out-of-band: without it the rejected choice would keep
            # displaying as if it had been saved.
            oob = None
            try:
                price_lists = await api.get_price_lists(token)
                base_name = await api.get_base_price_list(token)
                oob = _pl_select("base-price-list-select", "/settings/base-price-list",
                                 "#base-price-list-status",
                                 [pl.get("name", "") for pl in price_lists], base_name, oob=True)
            except APIError:
                pass
            return _status_error("base-price-list-status", _refusal_message(e), oob)
        return Span(t("settings._saved"), id="base-price-list-status", cls="flash flash--success")

    # ── Terms & Conditions CRUD endpoints ────────────────────────────
    _register_tc_crud(app, "terms-conditions", "get_terms_conditions", "patch_terms_conditions", "/settings/sales?tab=terms-conditions", scope_doc_types=_TC_DOC_TYPES_SALES)
    _register_tc_crud(app, "purchasing-terms-conditions", "get_terms_conditions", "patch_terms_conditions", "/settings/purchasing?tab=terms-conditions", scope_doc_types=_TC_DOC_TYPES_PURCHASING)

    # ── Schema PATCH endpoints ───────────────────────────────────────
    @app.get("/settings/schema/{idx}/{field}/edit")
    async def schema_field_edit(request: Request, idx: int, field: str):
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        try:
            schema = await api.get_item_schema(token)
        except APIError as e:
            return P(e.detail, cls="cell-error")
        sorted_schema = sorted(schema, key=lambda x: x.get("position", 0))
        f = sorted_schema[idx] if idx < len(sorted_schema) else {}
        val = str(f.get(field, "") or "")
        if field in ("required", "editable"):
            return Td(
                Select(
                    Option(t("settings.yes"), value="true", selected=val.lower() == "true"),
                    Option(t("settings.no"), value="false", selected=val.lower() != "true"),
                    name="value",
                    hx_patch=f"/settings/schema/{idx}/{field}",
                    hx_target="closest td", hx_swap="outerHTML", hx_include="this",
                    hx_trigger="change",
                    cls="cell-input cell-input--select", autofocus=True,
                ),
                cls="cell cell--editing",
            )
        if field == "type":
            _SCHEMA_TYPES = ["text", "number", "money", "select", "date", "boolean", "weight", "status", "image"]
            return Td(
                Select(
                    *[Option(stype, value=stype, selected=(stype == val)) for stype in _SCHEMA_TYPES],
                    name="value",
                    hx_patch=f"/settings/schema/{idx}/{field}",
                    hx_target="closest td", hx_swap="outerHTML", hx_include="this",
                    hx_trigger="change",
                    cls="cell-input cell-input--select", autofocus=True,
                ),
                cls="cell cell--editing",
            )
        if field == "options":
            val = ", ".join(f.get("options", []))
        return Td(
            Input(
                type="number" if field == "position" else "text",
                name="value", value=val,
                hx_patch=f"/settings/schema/{idx}/{field}",
                hx_target="closest td", hx_swap="outerHTML", hx_include="this",
                hx_trigger="blur delay:200ms",
                cls="cell-input", autofocus=True,
            ),
            cls="cell cell--editing",
        )

    @app.patch("/settings/schema/{idx}/{field}")
    async def schema_field_patch(request: Request, idx: int, field: str):
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        form = await request.form()
        value = str(form.get("value", ""))
        _SCHEMA_TYPES = frozenset({"text", "number", "money", "select", "date", "boolean", "weight", "status", "image"})
        if field == "type" and value not in _SCHEMA_TYPES:
            return P(t("settings.invalid_field_type", value=repr(value)), cls="cell-error")
        if field == "position":
            try:
                position = api.typed_count(value)
            except ValueError:
                return P(t("settings.position_must_be_a_whole_number"), cls="cell-error")
        try:
            schema = await api.get_item_schema(token)
            sorted_schema = sorted(schema, key=lambda x: x.get("position", 0))
            if idx < len(sorted_schema):
                if field in ("required", "editable"):
                    sorted_schema[idx][field] = value.lower() in ("true", "yes", "1")
                elif field == "position":
                    sorted_schema[idx][field] = position
                elif field == "options":
                    sorted_schema[idx][field] = [o.strip() for o in value.split(",") if o.strip()]
                else:
                    sorted_schema[idx][field] = value
            await api.patch_item_schema(token, sorted_schema)
            schema = await api.get_item_schema(token)
        except APIError as e:
            return P(str(e.detail), cls="cell-error")
        sorted_schema = sorted(schema, key=lambda x: x.get("position", 0))
        f = sorted_schema[idx] if idx < len(sorted_schema) else {}
        return _schema_display_cell(idx, field, f)

    # ── Category schema PATCH/DELETE/POST endpoints ───────────────────

    @app.get("/settings/cat-schema/{category}/{idx}/{field}/display")
    async def cat_schema_field_display(request: Request, category: str, idx: int, field: str):
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        try:
            fields = await api.get_category_schema(token, category)
        except APIError as e:
            return P(e.detail, cls="cell-error")
        sorted_fields = _load_cat_schema_sorted(fields)
        f = sorted_fields[idx] if idx < len(sorted_fields) else {}
        return _cat_schema_display_cell(category, idx, field, f)

    @app.get("/settings/cat-schema/{category}/{idx}/{field}/edit")
    async def cat_schema_field_edit(request: Request, category: str, idx: int, field: str):
        from urllib.parse import quote
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        try:
            fields = await api.get_category_schema(token, category)
        except APIError as e:
            return P(e.detail, cls="cell-error")
        sorted_fields = _load_cat_schema_sorted(fields)
        f = sorted_fields[idx] if idx < len(sorted_fields) else {}
        # Key is auto-managed - clicking the hidden key cell should never open an editor
        if field == "key":
            return _cat_schema_display_cell(category, idx, field, f)
        val = str(f.get(field, "") or "")
        enc = quote(category, safe="")
        patch_url = f"/settings/cat-schema/{enc}/{idx}/{field}"
        display_url = f"/settings/cat-schema/{enc}/{idx}/{field}/display"
        esc_js = call("celerpCellKey", THIS, EVENT, {"url": display_url})
        if field in ("required", "editable", "show_in_table"):
            return Td(
                Select(
                    Option(t("settings.yes"), value="true", selected=val.lower() == "true"),
                    Option(t("settings.no"), value="false", selected=val.lower() != "true"),
                    name="value",
                    hx_patch=patch_url,
                    hx_target="closest td", hx_swap="outerHTML", hx_include="this",
                    hx_trigger="change",
                    cls="cell-input cell-input--select", autofocus=True,
                    onkeydown=esc_js,
                ),
                cls="cell cell--editing",
            )
        if field == "type":
            _SCHEMA_TYPES = ["text", "number", "money", "select", "date", "boolean", "weight", "status", "image"]
            return Td(
                Select(
                    *[Option(stype, value=stype, selected=(stype == val)) for stype in _SCHEMA_TYPES],
                    name="value",
                    hx_patch=patch_url,
                    hx_target="closest td", hx_swap="outerHTML", hx_include="this",
                    hx_trigger="change",
                    cls="cell-input cell-input--select", autofocus=True,
                    onkeydown=esc_js,
                ),
                cls="cell cell--editing",
            )
        if field == "options":
            if f.get("type") not in _OPTIONS_TYPES:
                return _cat_schema_display_cell(category, idx, field, f)
            val = ", ".join(f.get("options", []))
        return Td(
            Input(
                type="number" if field == "position" else "text",
                name="value", value=val,
                hx_patch=patch_url,
                hx_target="closest td", hx_swap="outerHTML", hx_include="this",
                hx_trigger="blur delay:200ms",
                cls="cell-input", autofocus=True,
                onkeydown=esc_js,
            ),
            cls="cell cell--editing",
        )

    @app.patch("/settings/cat-schema/{category}/{idx}/{field}")
    async def cat_schema_field_patch(request: Request, category: str, idx: int, field: str):
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        # Key is auto-managed - never directly editable
        if field == "key":
            fields = await api.get_category_schema(token, category)
            sorted_fields = _load_cat_schema_sorted(fields)
            f = sorted_fields[idx] if idx < len(sorted_fields) else {}
            return _cat_schema_display_cell(category, idx, field, f)
        form = await request.form()
        value = str(form.get("value", ""))
        _SCHEMA_TYPES = frozenset({"text", "number", "money", "select", "date", "boolean", "weight", "status", "image"})
        if field == "type" and value not in _SCHEMA_TYPES:
            return P(t("settings.invalid_field_type", value=repr(value)), cls="cell-error")
        if field == "position":
            try:
                position = api.typed_count(value)
            except ValueError:
                return P(t("settings.position_must_be_a_whole_number"), cls="cell-error")
        try:
            fields = await api.get_category_schema(token, category)
            sorted_fields = _load_cat_schema_sorted(fields)
            if idx < len(sorted_fields):
                if field in ("required", "editable", "show_in_table"):
                    sorted_fields[idx][field] = value.lower() in ("true", "yes", "1")
                elif field == "position":
                    sorted_fields[idx][field] = position
                elif field == "options":
                    sorted_fields[idx][field] = [o.strip() for o in value.split(",") if o.strip()]
                else:
                    sorted_fields[idx][field] = value
                # When label changes, rederive key to match (excluding self from collision check)
                if field == "label":
                    other_keys = {f["key"] for j, f in enumerate(sorted_fields) if j != idx and f.get("key")}
                    sorted_fields[idx]["key"] = _derive_key(value, other_keys)
            await api.patch_category_schema(token, category, sorted_fields)
            fields = await api.get_category_schema(token, category)
        except APIError as e:
            return P(str(e.detail), cls="cell-error")
        sorted_fields = _load_cat_schema_sorted(fields)
        f = sorted_fields[idx] if idx < len(sorted_fields) else {}
        return _cat_schema_display_cell(category, idx, field, f)

    @app.delete("/settings/cat-schema/{category}/{idx}")
    async def cat_schema_field_delete(request: Request, category: str, idx: int):
        from starlette.responses import Response as _R
        token = _token(request)
        if not token:
            return _R("", status_code=401, headers={"HX-Redirect": "/login"})
        try:
            fields = await api.get_category_schema(token, category)
            sorted_fields = _load_cat_schema_sorted(fields)
            if idx < len(sorted_fields):
                sorted_fields.pop(idx)
            await api.patch_category_schema(token, category, sorted_fields)
        except APIError as e:
            if e.status == 401:
                return _R("", status_code=401, headers={"HX-Redirect": "/login"})
            return _refusal(e)
        return _R("", status_code=204, headers={"HX-Redirect": _cat_fields_url(category)})

    @app.post("/settings/cat-schema/{category}/add")
    async def cat_schema_field_add(request: Request, category: str):
        from starlette.responses import Response as _R
        token = _token(request)
        if not token:
            return _R("", status_code=401, headers={"HX-Redirect": "/login"})
        try:
            fields = list(await api.get_category_schema(token, category))
            max_pos = max((f.get("position", 0) for f in fields), default=-1)
            existing_keys = {f["key"] for f in fields if f.get("key")}
            label = "New Field"
            key = _derive_key(label, existing_keys)
            new_field = {
                "key": key,
                "label": label,
                "type": "text",
                "required": False,
                "editable": True,
                "show_in_table": True,
                "options": [],
                "position": max_pos + 1,
            }
            fields.append(new_field)
            await api.patch_category_schema(token, category, fields)
        except APIError as e:
            if e.status == 401:
                return _R("", status_code=401, headers={"HX-Redirect": "/login"})
            return _refusal(e)
        return _R("", status_code=204, headers={"HX-Redirect": _cat_fields_url(category)})

    # ── Module toggle endpoints ──────────────────────────────────────
    @app.post("/settings/locations/new")
    async def create_location_route(request: Request):
        from starlette.responses import Response as _R
        token = _token(request)
        if not token:
            return _R("", status_code=401, headers={"HX-Redirect": "/login"})
        try:
            await api.create_location(token, {"name": "New Location", "type": "warehouse", "address": None})
        except APIError as e:
            return api.refusal_response(e)
        return _R("", status_code=204, headers={"HX-Redirect": "/settings/inventory?tab=locations"})

    @app.get("/settings/locations/{location_id}/{field}/edit")
    async def location_field_edit(request: Request, location_id: str, field: str):
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        try:
            locations = (await api.get_locations(token)).get("items", [])
        except APIError as e:
            api.raise_if_signed_out(e)
            return P(e.detail, cls="cell-error")
        loc = next((l for l in locations if l.get("id") == location_id), {})
        if field == "country":
            from ui.routes.setup import tax_country_options
            country = _location_country(loc.get("address"))
            return Td(
                searchable_select(
                    "value", tax_country_options(country), value=country,
                    aria_label=t("label.country"), autofocus=True,
                    hx_patch=f"/settings/locations/{location_id}/{field}",
                    hx_target="closest td", hx_swap="outerHTML", hx_trigger="change",
                ),
                cls="cell cell--editing",
            )
        if field == "subdivision":
            try:
                names = subdivision_names((await api.get_company(token)).get("settings") or {})
            except APIError as e:
                api.raise_if_signed_out(e)
                return P(e.detail, cls="cell-error")
            return Td(
                searchable_select(
                    "value", [("", EMPTY)] + [(c, subdivision_label(c, names)) for c in names],
                    value=_location_subdivision(loc.get("address")),
                    aria_label=t("label.subdivision"), autofocus=True,
                    hx_patch=f"/settings/locations/{location_id}/{field}",
                    hx_target="closest td", hx_swap="outerHTML", hx_trigger="change",
                ),
                cls="cell cell--editing",
            )
        val = (_location_address_text(loc.get("address")) if field == "address"
               else str(loc.get(field, "") or ""))

        if field == "type":
            return Td(
                Select(
                    *[Option(t(label), value=v, selected=(v == val)) for v, label in _LOC_TYPES],
                    name="value",
                    hx_patch=f"/settings/locations/{location_id}/{field}",
                    hx_target="closest td", hx_swap="outerHTML", hx_include="this",
                    hx_trigger="change",
                    cls="cell-input cell-input--select", autofocus=True,
                ),
                cls="cell cell--editing",
            )

        return Td(
            Input(
                type="text", name="value", value=val,
                hx_patch=f"/settings/locations/{location_id}/{field}",
                hx_target="closest td", hx_swap="outerHTML", hx_include="this",
                hx_trigger="blur delay:200ms",
                cls="cell-input", autofocus=True,
                onkeydown="if(event.key==='Enter'){event.preventDefault();this.blur();}",
            ),
            cls="cell cell--editing",
        )

    @app.patch("/settings/locations/{location_id}/{field}")
    async def location_field_patch(request: Request, location_id: str, field: str):
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        form = await request.form()
        value = str(form.get("value", ""))
        if field == "type" and value not in _LOC_TYPE_VALUES:
            return P(t("error.invalid_location_type", value=repr(value)), cls="cell-error")
        patch_val: str | bool | dict = value
        if field == "is_default":
            patch_val = value.strip().lower() in {"true", "1", "yes"}
        elif field in _LOC_ADDRESS_FIELDS:
            try:
                current = next((l for l in (await api.get_locations(token)).get("items", [])
                                if l.get("id") == location_id), {})
            except APIError as e:
                api.raise_if_signed_out(e)
                return P(str(e.detail), cls="cell-error")
            # Address text, country and subdivision live in one address record: each keeps the others.
            changes = {"address": {"text": value}, "country": {"country": value.strip().upper()},
                       "subdivision": {"subdivision": value.strip()}}[field]
            patch_val = location_address(current.get("address"), **changes)
        if field == "is_default":
            # The default badge moves between rows, so the whole list is drawn again.
            from starlette.responses import Response as _R
            try:
                await api.patch_location(token, location_id, {field: patch_val})
            except APIError as e:
                return api.refusal_response(e)
            return _R("", status_code=204, headers={"HX-Redirect": "/settings/inventory?tab=locations"})
        stored = "address" if field in _LOC_ADDRESS_FIELDS else field
        try:
            saved = await api.patch_location(token, location_id, {stored: patch_val})
            names = (subdivision_names((await api.get_company(token)).get("settings") or {})
                     if field == "subdivision" else {})
        except APIError as e:
            api.raise_if_signed_out(e)
            return P(str(e.detail), cls="cell-error")
        return _location_display_cell(location_id, field, saved.get(stored), names)

    @app.delete("/settings/locations/{location_id}")
    async def delete_location(request: Request, location_id: str):
        from starlette.responses import Response as _R
        token = _token(request)
        if not token:
            return _R("", status_code=401, headers={"HX-Redirect": "/login"})
        try:
            await api.delete_location(token, location_id)
        except APIError as e:
            return api.refusal_response(e)
        return _R("", status_code=204, headers={"HX-Redirect": "/settings/inventory?tab=locations"})

    @app.post("/settings/bulk-attach")
    async def settings_bulk_attach(request: Request):
        token = _token(request)
        if not token:
            return Div(P(t("error.session_expired"), cls="error-banner"), id="bulk-attach-result")
        form = await request.form()
        file = form.get("file")
        if file is None:
            return Div(P(t("error.no_file"), cls="error-banner"), id="bulk-attach-result")
        try:
            override_hero = bool(form.get("override_hero"))
            result = await api.bulk_attach(token, file, override_hero=override_hero)
        except APIError as e:
            return Div(P(str(e.detail), cls="error-banner"), id="bulk-attach-result")

        report = result.get("report", [])
        n_matched = result.get("matched", 0)
        n_unmatched = result.get("unmatched", 0)
        n_errors = len(result.get("errors", []))

        def _row(r: dict) -> FT:
            status = r.get("status", "")
            cls = {"ok": "status-ok", "unmatched": "status-warn", "error": "status-error"}.get(status, "")
            hero_icon = icon("star") if r.get("is_hero") else ""
            # data-status lets the client-side filter (celerpBulkFilter) show/hide rows.
            return Tr(
                Td(r.get("sku", "")),
                Td(r.get("file", "")),
                Td(Span(status, cls=f"badge badge--{cls}") if cls else Span(status)),
                Td(r.get("tag", "") or refusal_text(r.get("detail"))),
                Td(hero_icon, style="text-align:center;"),
                data_status=status or "unknown",
            )

        def _filter_btn(label: str, value: str, flash_cls: str, active: bool = False) -> FT:
            return Button(
                label,
                type="button",
                cls=f"flash {flash_cls} bulk-filter-btn{' is-active' if active else ''}",
                data_filter=value,
                onclick=call('celerpBulkFilter', str(value), THIS),
            )

        return Div(
            Div(
                _filter_btn(f"All {len(report)}", "all", "flash--muted", active=True),
                _filter_btn(f"✓ {n_matched} matched", "ok", "flash--success"),
                _filter_btn(f"{n_unmatched} unmatched", "unmatched", "flash--warning") if n_unmatched else "",
                _filter_btn(f"{n_errors} errors", "error", "flash--error") if n_errors else "",
                cls="bulk-result-summary",
            ),
            Table(
                Thead(Tr(Th(t("th.sku")), Th(t("th.file")), Th(t("th.status")), Th(t("label.tag")), Th(t("th.hero"), style="text-align:center;"))),
                Tbody(*[_row(r) for r in report]),
                cls="data-table",
            ) if report else "",
            id="bulk-attach-result",
        )

    @app.post("/settings/import-history/{batch_id}/undo")
    async def undo_import_batch_route(request: Request, batch_id: str):
        from starlette.responses import Response as _R
        token = _token(request)
        if not token:
            return _R("", status_code=401, headers={"HX-Redirect": "/login"})
        try:
            result = await api.undo_import_batch(token, batch_id)
        except APIError as e:
            return _R("", status_code=200, headers={"HX-Reswap": "none", **toast_header(str(e.detail), "error")})
        removed = result.get("removed", 0)
        return _R("", status_code=204, headers={"HX-Redirect": f"/settings/inventory?tab=import-history&msg={removed}+undone"})

    # ── Cloud status HTMX fragment ───────────────────────────────────

    @app.get("/settings/cloud-connect")
    async def cloud_connect_fragment(request: Request):
        """HTMX fragment: return just the connect section (Back button target)."""
        token = _token(request)
        if not token:
            return Response(status_code=401)
        from celerp.config import ensure_instance_id
        iid = ensure_instance_id()
        return _cloud_relay_unconnected(iid)

    @app.get("/settings/cloud-status")
    async def cloud_status_fragment(request: Request):
        """HTMX fragment: render cloud connection status card."""
        from celerp.config import ensure_instance_id
        token = _token(request)
        try:
            async with api._local_client(token, timeout=3.0, follow_redirects=False) as c:
                r = await c.get("/settings/cloud-status")
                data = r.json() if r.status_code == 200 else {}
        except Exception:
            data = {}
        connected = data.get("connected", False)

        iid = ensure_instance_id()
        if connected:
            tier = data.get("tier") or "unknown"
            last_backup = data.get("last_backup")
            email_quota = data.get("email_quota", 0)
            email_used = data.get("email_used", 0)
            backup_text = t("settings.cloud_status_last_backup", last_backup=last_backup) if last_backup else ""
            return Div(
                Span(t("settings._connected"), cls="text-connected"),
                Span(t("settings.cloud_status_tier_plan", tier=tier, backup_text=backup_text), cls="settings-hint"),
                Br(),
                Span(t("settings.cloud_status_email_usage", email_used=email_used, email_quota=email_quota), cls="settings-hint"),
                Br(),
                A(t("settings.manage_subscription"), href="/settings/billing-portal", target="_blank", cls="auth-link"),
                cls="cloud-status-connected",
            )
        return _cloud_relay_unconnected(iid)

    @app.get("/settings/billing-portal")
    async def billing_portal_redirect(request: Request):
        """Open the Stripe Billing Portal for the Celerp subscription (cancel,
        change card, invoices). Linked from the Web Access connected-status card."""
        if refused := await owner_refusal(request):
            return refused
        token = _token(request)
        redir = await _check_permission(request, "manage_integrations")
        if redir:
            return redir
        try:
            url = await api.get_billing_portal_url(token)
        except APIError as e:
            return await base_shell(error_flash(e), nav_active="web-access", request=request)
        return RedirectResponse(url, status_code=302)

    def _relay_base() -> str:
        from celerp.config import settings as _s
        if _s.gateway_http_url:
            return _s.gateway_http_url.rstrip("/")
        return _s.gateway_url.replace("wss://", "https://").replace("ws://", "http://").replace("/ws/connect", "")

    _RELAY_BASE = _relay_base()

    @app.post("/settings/cloud-reconnect-confirm")
    async def cloud_reconnect_confirm(request: Request):
        """Compatibility handover for stale UI forms.

        Submitted legacy gateway-token fields are intentionally ignored. The
        current Connect button performs the authenticated reconnect instead.
        """
        if await _check_permission(request, "manage_integrations"):
            return Div(id="cloud-relay-tab")
        from celerp.config import ensure_instance_id
        return _cloud_relay_unconnected(
            ensure_instance_id(),
            info=t("settings.previously_signed_in_free"),
            show_email_form=False,
        )

    @app.post("/settings/cloud-activate")
    async def cloud_activate(request: Request):
        """HTMX: proxy to API process to call relay /auth/activate + start gateway."""
        if refused := await owner_refusal(request):
            return refused
        if await _check_permission(request, "manage_integrations"):
            return Div(id="cloud-relay-tab")
        import ui.api_client as _api
        from celerp.config import ensure_instance_id

        ui_token = _token(request)
        # iid from UI process as fallback for error rendering only
        iid = ensure_instance_id()

        try:
            form = await request.form()
            intent = str(form.get("intent") or "connect")
            data = await _api.activate_relay(ui_token, intent=intent)
        except Exception as exc:
            return _cloud_relay_unconnected(iid, error=api.call_failure_text(exc))

        # Use instance_id from API response if present (canonical process)
        iid = data.get("instance_id") or iid

        if data.get("verification_required"):
            from ui.routes.account import account_panel, signup_methods
            methods = await signup_methods(ui_token)
            return account_panel(
                get_lang(request), intent="signup", panel_id="cloud-relay-tab",
                google=bool(methods.get("google")), counts=methods)

        if err := data.get("error"):
            return _cloud_relay_unconnected(iid, error=err)

        # Rolling-upgrade compatibility with the older API contract. Never put
        # the returned gateway credential into HTML; current API versions apply
        # activation server-side and therefore never return this branch.
        if data.get("reconnect"):
            info = (
                t("settings.previously_signed_in_free")
                if not data.get("public_url")
                else t("settings.reconnect_to_same_subscription")
            )
            return _cloud_relay_unconnected(
                iid, info=info, show_email_form=False)

        # Connected: the page chrome changes with the relay state (value-prop
        # landing vs connected tabs), so load the page fresh instead of
        # swapping only the panel.
        return Response(status_code=204, headers={"HX-Redirect": "/settings/cloud"})

    @app.get("/topbar-company-switcher")
    async def topbar_company_switcher(request: Request):
        """HTMX fragment: company switcher pill for the topbar. Renders empty when only 1 company."""
        token = _token(request)
        if not token:
            return Response(content="", media_type="text/html")
        try:
            resp = await api.my_companies(token)
            companies = resp.get("items", []) if isinstance(resp, dict) else resp
        except Exception:
            return Response(content="", media_type="text/html")
        if len(companies) <= 1:
            return Response(content="", media_type="text/html")
        options = [
            Option(c.get("company_name", ""), value=c.get("company_id", ""), selected=c.get("is_current", False))
            for c in companies
        ]
        widget = Select(
            *options,
            Option(t("firm_view.all_companies", get_lang(request)), value=""),
            onchange="celerpGo(this.value?'/switch-company/'+this.value:'/companies')",
            cls="company-switcher-select",
        )
        return html_response(widget)

    @app.get("/topbar-relay-status")
    async def topbar_relay_status(request: Request):
        """HTMX fragment: return the relay dot span for the topbar user menu."""
        from ui.i18n import get_lang
        token = _token(request)
        lang = get_lang(request)
        data: dict = {}
        try:
            async with api._local_client(token, timeout=2.0, follow_redirects=False) as c:
                r = await c.get("/settings/cloud-status")
                if r.status_code == 200:
                    data = r.json()
        except Exception:
            pass
        connected = bool(data.get("connected"))
        public_url = data.get("public_url") or ""
        dot_cls = "relay-dot relay-dot--on" if connected else "relay-dot relay-dot--off"
        if connected and public_url:
            dot_title = f"{t('msg.relay_connected', lang)}: {public_url}"
            dot_href = public_url
            dot_target = "_blank"
        else:
            dot_title = t("msg.relay_not_connected", lang)
            dot_href = "/settings/cloud"
            dot_target = "_self"
        dot = Span(
            A(Span(cls=dot_cls, title=dot_title), href=safe_url(dot_href), target=dot_target,
              cls="relay-dot-link", onclick="event.stopPropagation()"),
            id="relay-dot-wrap",
        )
        return html_response(dot)

    def _cloud_claim_selection(
        matches: list[dict], email: str, iid: str,
        otp_code: str | None = None,
        connect_intent: str = "connect") -> FT:
        """Render the subscription selection UI when multiple subs match an email.

        Replaces the entire #cloud-relay-tab (same swap target as cloud_claim).
        Each radio option shows the slug-based URL (if linked) or 'Not yet linked',
        plus tier and status. Confirm re-POSTs to /settings/cloud-claim with the
        chosen subscription_id and the original email.
        """
        def _match_row(m: dict, idx: int) -> FT:
            slug = m.get("slug")
            sub_id = m["subscription_id"]
            tier = tier_label(m.get("tier", ""))
            status = m.get("status", "")
            if slug:
                primary = f"{slug}.celerp.com"
                secondary = t("settings.previously_linked")
            else:
                primary = t("settings.not_yet_linked")
                secondary = t("settings.no_installation_connected")
            return Label(
                Input(
                    type="radio",
                    name="subscription_id",
                    value=sub_id,
                    required=True,
                    checked=(idx == 0),
                    style="margin-right:10px;flex-shrink:0;",
                ),
                Div(
                    Div(
                        Span(primary, style="font-weight:500;"),
                        Span(f"{tier} · {status.title()}", cls="text-muted", style="margin-left:10px;font-size:0.85em;"),
                        style="display:flex;align-items:baseline;gap:4px;flex-wrap:wrap;",
                    ),
                    Span(secondary, cls="settings-hint", style="font-size:0.82em;"),
                    style="display:flex;flex-direction:column;gap:2px;",
                ),
                style=(
                    "display:flex;align-items:flex-start;gap:0;padding:10px 12px;"
                    "border:1px solid var(--c-border);border-radius:6px;cursor:pointer;"
                    + ("background:var(--c-bg-alt);" if idx == 0 else "")
                ),
            )

        radio_rows = [_match_row(m, i) for i, m in enumerate(matches)]

        form_content = Form(
            Input(type="hidden", name="claim_email", value=email),
            Input(type="hidden", name="connect_intent", value=connect_intent),
            *([] if otp_code is None else [Input(type="hidden", name="otp_code", value=otp_code)]),
            P(t("settings.multiple_subscriptions_are_associated_with_that_em"),
                cls="settings-hint",
                style="margin:0 0 12px;",
            ),
            Div(*radio_rows, style="display:flex;flex-direction:column;gap:8px;margin-bottom:16px;"),
            Div(
                Button(t("btn.connect_to_cloud"), type="submit", cls="btn btn--sm btn--primary"),
                Button(t("btn.back"),
                    type="button",
                    cls="btn btn--sm btn--outline",
                    hx_get="/settings/cloud-connect",
                    hx_target="#cloud-relay-tab",
                    hx_swap="outerHTML",
                ),
                style="display:flex;gap:8px;align-items:center;",
            ),
            hx_post="/settings/cloud-claim",
            hx_target="#cloud-relay-tab",
            hx_swap="outerHTML",
            hx_disabled_elt="find button[type='submit']",
            hx_sync="#cloud-relay-tab:drop",
        )

        return Div(
            H3(t("settings.tab_cloud_relay"), style="margin:0 0 16px;"),
            form_content,
            id="cloud-relay-tab",
            cls="settings-tab-content",
        )

    def _cloud_claim_otp_form(
        email: str, iid: str, error: str | None = None,
        connect_intent: str = "connect") -> FT:
        """Render the OTP entry step after sending a verification code."""
        children: list = [
            H3(t("page.check_your_email"), cls="settings-section-title"),
            P(
                t("settings.otp_sent_hint", email=email),
                cls="settings-hint",
                style="margin-bottom:12px;",
            ),
        ]
        if error:
            children.append(P(error, cls="text-error", style="margin:0 0 10px;"))

        children += [
            Form(
                Input(type="hidden", name="claim_email", value=email),
                Input(type="hidden", name="connect_intent", value=connect_intent),
                Div(
                    Input(
                        type="text",
                        inputmode="numeric",
                        pattern="[0-9]{6}",
                        maxlength="6",
                        name="otp_code",
                        placeholder="000000",
                        required=True,
                        autofocus=True,
                        cls="input input--sm",
                        style="width:120px;letter-spacing:4px;font-size:1.1em;",
                    ),
                    Button(t("btn.verify_connect"), type="submit", cls="btn btn--sm btn--primary", style="margin-left:8px;"),
                    style="display:flex;align-items:center;",
                ),
                hx_post="/settings/cloud-claim",
                hx_target="#cloud-relay-tab",
                hx_swap="outerHTML",
                hx_disabled_elt="find button[type='submit']",
                hx_sync="#cloud-relay-tab:drop",
                style="margin-bottom:12px;",
            ),
            Div(
                Button(t("btn.resend_code"),
                    type="button",
                    cls="btn btn--sm btn--outline",
                    hx_post="/settings/cloud-send-otp",
                    hx_target="#cloud-relay-tab",
                    hx_swap="outerHTML",
                    hx_vals=hx_vals({
                        "claim_email": email,
                        "connect_intent": connect_intent,
                    }),
                    hx_disabled_elt="this",
                    hx_sync="#cloud-relay-tab:drop",
                ),
                Button(t("btn.back"),
                    type="button",
                    cls="btn btn--sm btn--outline",
                    hx_get="/settings/cloud-connect",
                    hx_target="#cloud-relay-tab",
                    hx_swap="outerHTML",
                    style="margin-left:8px;",
                ),
                style="display:flex;align-items:center;",
            ),
        ]
        return Div(*children, id="cloud-relay-tab", cls="settings-card")

    @app.post("/settings/cloud-send-otp")
    async def cloud_send_otp(request: Request):
        """HTMX: send OTP via API process (uses canonical instance_id)."""
        if refused := await owner_refusal(request):
            return refused
        if await _check_permission(request, "manage_integrations"):
            return Div(id="cloud-relay-tab")
        import ui.api_client as _api
        form = await request.form()
        email = str(form.get("claim_email", "")).strip()
        connect_intent = str(form.get("connect_intent", "connect"))
        if connect_intent not in ("connect", "account"):
            connect_intent = "connect"
        ui_token = _token(request)

        if not email:
            from celerp.config import ensure_instance_id
            return _cloud_relay_unconnected(ensure_instance_id(), error=t("settings.please_enter_email"))

        try:
            data = await _api.send_otp(ui_token, email)
        except Exception as exc:
            from celerp.config import ensure_instance_id
            return _cloud_relay_unconnected(ensure_instance_id(), error=api.call_failure_text(exc))

        iid = data.get("instance_id", "")
        if err := data.get("error"):
            return _cloud_relay_unconnected(iid, error=err)

        return _cloud_claim_otp_form(
            email, iid, connect_intent=connect_intent)

    @app.post("/settings/cloud-claim")
    async def cloud_claim(request: Request):
        """HTMX: verify OTP + link subscription + activate - all via API process.

        Using the API process ensures the same instance_id is used for both
        the /billing/claim relay call and the subsequent /auth/activate call.
        """
        if refused := await owner_refusal(request):
            return refused
        if await _check_permission(request, "manage_integrations"):
            return Div(id="cloud-relay-tab")
        import ui.api_client as _api
        form = await request.form()
        email = str(form.get("claim_email", "")).strip()
        subscription_id = str(form.get("subscription_id", "")).strip() or None
        otp_code = str(form.get("otp_code", "")).strip() or None
        connect_intent = str(form.get("connect_intent", "connect"))
        if connect_intent not in ("connect", "account"):
            connect_intent = "connect"
        ui_token = _token(request)

        if not email:
            from celerp.config import ensure_instance_id
            return _cloud_relay_unconnected(ensure_instance_id(), error=t("settings.please_enter_email"))

        claim_payload: dict = {"email": email, "intent": connect_intent}
        if subscription_id:
            claim_payload["subscription_id"] = subscription_id
        if otp_code:
            claim_payload["otp_code"] = otp_code

        try:
            data = await _api.cloud_claim(ui_token, claim_payload)
        except _api.APIError as exc:
            # A UI-deadline timeout is explained in link terms: the relay may
            # already have moved the subscription, so the honest advice is to
            # restart or retry, not the generic busy-server copy.
            from celerp.config import ensure_instance_id
            copy = t("settings.link_timed_out") if exc.status == 504 else api.call_failure_text(exc)
            return _cloud_relay_unconnected(ensure_instance_id(), error=copy)
        except Exception as exc:
            from celerp.config import ensure_instance_id
            return _cloud_relay_unconnected(ensure_instance_id(), error=api.call_failure_text(exc))

        iid = data.get("instance_id", "")

        if data.get("otp_error"):
            code = data.get("code", "otp_invalid")
            attempts_left = data.get("attempts_left", 0)
            if code == "otp_invalid":
                return _cloud_claim_otp_form(
                    email, iid,
                    error=t("settings.incorrect_code_attempts", n=attempts_left),
                    connect_intent=connect_intent,
                )
            return _cloud_relay_unconnected(iid, error=t("settings.code_expired"))

        if data.get("otp_required"):
            return _cloud_claim_otp_form(
                email, iid, connect_intent=connect_intent)

        if data.get("requires_selection"):
            return _cloud_claim_selection(
                data["matches"], email, iid, otp_code=otp_code,
                connect_intent=connect_intent)

        if err := data.get("error"):
            return _cloud_relay_unconnected(iid, error=err)

        notice = data.get("notice")
        notice = notice if notice in _CLAIM_NOTICES else None
        if data.get("connected"):
            # Same as cloud_activate: connecting changes the whole page, reload it.
            target = f"/settings/cloud?notice={notice}" if notice else "/settings/cloud"
            return Response(status_code=204, headers={"HX-Redirect": target})

        # The account link is complete. If bounded activation was not
        # confirmed inline, Connect (or restart) safely redeems the same durable
        # proof; there is no background mutation to poll.
        return _cloud_link_handover(iid, notice=claim_notice_text(notice))

    @app.post("/settings/cloud-disconnect")
    async def cloud_disconnect(request: Request):
        """HTMX: disconnect only after the API durably records the user's intent."""
        if refused := await owner_refusal(request):
            return refused
        import ui.api_client as _api
        from celerp.config import ensure_instance_id
        token = _token(request)
        iid = ensure_instance_id()
        try:
            data = await _api.disconnect_relay(token)
        except Exception as exc:
            return Div(
                H3(t("settings.tab_cloud_relay"), cls="settings-section-title"),
                P(api.call_failure_text(exc), cls="text-error"),
                id="cloud-relay-tab", cls="settings-card",
            )
        if err := data.get("error"):
            return Div(
                H3(t("settings.tab_cloud_relay"), cls="settings-section-title"),
                P(err, cls="text-error"),
                id="cloud-relay-tab", cls="settings-card",
            )
        return _cloud_relay_unconnected(iid)

    @app.post("/settings/cloud-accept-tos")
    async def cloud_accept_tos(request: Request):
        """HTMX: record TOS acceptance via API, reconnect gateway, re-render tab."""
        if refused := await owner_refusal(request):
            return refused
        if await _check_permission(request, "manage_integrations"):
            return Div(id="cloud-relay-tab")
        import ui.api_client as _api
        from celerp.config import ensure_instance_id
        ui_token = _token(request)
        iid = ensure_instance_id()
        try:
            data = await _api.accept_relay_tos(ui_token)
        except Exception as exc:
            return _cloud_relay_unconnected(iid, error=api.call_failure_text(exc))
        return _cloud_relay_tab(
            relay_status=data.get("relay_status", "connecting"),
            public_url=data.get("public_url", ""),
        )

    # ── Verticals / Category Library endpoints ───────────────────────

    @app.post("/settings/verticals/apply-preset")
    async def verticals_apply_preset(request: Request):
        """HTMX: apply a vertical preset (seeds category schemas)."""
        from starlette.responses import Response as _R
        token = _token(request)
        if not token:
            return _R("", status_code=401, headers={"HX-Redirect": "/login"})
        form = await request.form()
        vertical = str(form.get("vertical", "")).strip()
        if not vertical:
            return P(t("settings.no_vertical_specified"), cls="error-banner")
        try:
            result = await api.apply_vertical_preset(token, vertical)
        except APIError as e:
            return _refusal(e)
        destination = "/modules" if result.get("restart_required") else "/settings/inventory?tab=categories"
        return _R("", status_code=204, headers={"HX-Redirect": destination})

    @app.post("/settings/verticals/apply-category")
    async def verticals_apply_category(request: Request):
        """HTMX: apply a single category schema."""
        from starlette.responses import Response as _R
        token = _token(request)
        if not token:
            return _R("", status_code=401, headers={"HX-Redirect": "/login"})
        form = await request.form()
        name = str(form.get("name", "")).strip()
        if not name:
            return P(t("settings.no_category_specified"), cls="error-banner")
        try:
            await api.apply_vertical_category(token, name)
        except APIError as e:
            return _refusal(e)
        return _R("", status_code=204, headers={"HX-Redirect": "/settings/inventory?tab=categories"})

    # ── Category CRUD UI routes ─────────────────────────────────────────────

    @app.post("/settings/categories")
    async def settings_category_create(request: Request):
        token = _token(request)
        if not token:
            return Response("", status_code=401, headers={"HX-Redirect": "/login"})
        form = await request.form()
        name = str(form.get("new_category_name", "")).strip()
        if not name:
            return P(t("settings.category_name_required"), cls="cell-error")
        try:
            await api.create_category(token, name)
        except APIError as e:
            api.raise_if_signed_out(e)
            return P(api.error_message(e), cls="cell-error")
        return Response("", status_code=204, headers={"HX-Redirect": "/settings/inventory?tab=categories"})

    @app.delete("/settings/categories/{category_key}")
    async def settings_category_delete(request: Request, category_key: str):
        token = _token(request)
        if not token:
            return Response("", status_code=401, headers={"HX-Redirect": "/login"})
        try:
            await api.delete_category(token, category_key)
        except APIError as e:
            # The in-use refusal is a dict carrying its count; its text is already worded.
            msg = e.detail["detail"] if isinstance(e.detail, dict) else str(e.detail)
            return Tr(
                Td(await _category_name(token, category_key), cls="cell"),
                Td(
                    A(t("settings.edit"), href=f"/settings/inventory?tab=category-library&cat={category_key}", cls="auth-link"),
                    cls="cell",
                ),
                Td(
                    Button(icon("x"), cls="btn btn--danger btn--xs",
                           hx_delete=f"/settings/categories/{category_key}",
                           hx_target="closest tr",
                           hx_swap="outerHTML"),
                    Span(msg, cls="error-inline"),
                    cls="cell",
                ),
                cls="data-row",
            )
        return Response("", status_code=200)

    @app.get("/settings/categories/{category_key}/edit")
    async def settings_category_rename_form(request: Request, category_key: str):
        token = _token(request)
        if not token:
            return Response("", status_code=401, headers={"HX-Redirect": "/login"})
        return _category_editor(category_key, await _category_name(token, category_key))

    @app.get("/settings/categories/{category_key}/cancel")
    async def settings_category_rename_cancel(request: Request, category_key: str):
        token = _token(request)
        if not token:
            return Response("", status_code=401, headers={"HX-Redirect": "/login"})
        return _category_row(category_key, await _category_name(token, category_key),
                             await _category_field_count(token, category_key))

    @app.patch("/settings/categories/{category_key}")
    async def settings_category_rename(request: Request, category_key: str):
        token = _token(request)
        if not token:
            return Response("", status_code=401, headers={"HX-Redirect": "/login"})
        form = await request.form()
        new_name = str(form.get("new_name", "")).strip()
        if not new_name:
            return _category_editor(category_key, new_name, P(t("settings.category_name_required"), cls="cell-error"))
        # Saving the name as shown (a library category reads in the user's language) is
        # no rename: the category keeps its library name and keeps translating.
        if new_name == await _category_name(token, category_key):
            return _category_row(category_key, new_name, await _category_field_count(token, category_key))
        try:
            await api.rename_category(token, category_key, new_name)
        except APIError as e:
            return _category_editor(category_key, new_name, _refusal(e))
        import re as _re
        new_key = _re.sub(r"[^a-z0-9]+", "_", new_name.lower()).strip("_")
        return _category_row(new_key, category_label(new_key, new_name), await _category_field_count(token, new_key))

    @app.post("/settings/company/reset")
    async def company_reset_ui(request: Request):
        """Reset this company through the API. Owner only. Errors return into the dialog."""
        role = _get_role(request)
        from celerp.services.permissions import role_has_permission
        if not role_has_permission({}, role, "manage_company_lifecycle"):
            return Div(t("settings.owner_role_required"), cls="flash flash--error")
        token = _token(request)
        form = await request.form()
        try:
            async with api._local_client(token, timeout=60.0, follow_redirects=False) as c:
                r = await c.post("/companies/me/reset", json={"company_name": str(form.get("company_name", ""))})
        except Exception:
            return Div(t("api.unreachable"), cls="flash flash--error")
        body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
        if r.status_code != 200:
            return Div(api.error_text(r, t("settings.reset_failed")), cls="flash flash--error")
        from ui.config import clear_session_cookies, set_session_cookies
        from ui.routes.auth import START_COMPANY
        resp = Response(status_code=200)
        if body.get("next") == "start_company":
            clear_session_cookies(resp, request)
            resp.headers["HX-Redirect"] = START_COMPANY
        else:
            set_session_cookies(resp, body["access_token"], body["refresh_token"], request)
            resp.headers["HX-Redirect"] = "/"
        return resp

    @app.delete("/settings/company/deactivate")
    async def deactivate_company_ui(request: Request):
        """Deactivate the current company and redirect to login. Owner only."""
        role = _get_role(request)
        from celerp.services.permissions import role_has_permission
        if not role_has_permission({}, role, "manage_company_lifecycle"):
            return Div(t("settings.only_owner_can_deactivate"), cls="flash flash--error")
        token = _token(request)
        try:
            async with api._local_client(token, timeout=5.0, follow_redirects=False) as c:
                r = await c.delete("/companies/me")
            if r.status_code != 200:
                return Div(api.error_text(r, t("settings.deactivation_failed")), cls="flash flash--error")
        except Exception:
            return Div(t("api.unreachable"), cls="flash flash--error")
        from starlette.responses import RedirectResponse
        # Check if the user has other active companies
        try:
            async with api._local_client(token, timeout=5.0, follow_redirects=False) as c:
                r2 = await c.get("/auth/my-companies")
            remaining = r2.json().get("total", 0) if r2.status_code == 200 else 0
        except Exception:
            remaining = 0
        if remaining == 0:
            # No companies left - keep token so they can create a new one
            return RedirectResponse(url="/setup/new-company?reason=deactivated", status_code=303)
        # Other companies exist - clear session, go to login to pick one
        from ui.config import clear_session_cookies
        resp = RedirectResponse(url="/login?deactivated=1", status_code=303)
        clear_session_cookies(resp, request)
        return resp

    # ── Backup HTMX handlers ──────────────────────────────────────────────
    # These forward to the API process via api_client (standard auth pattern).
    # The HTMX targets on System Recovery (/backup/list, /backup/trigger,
    # /backup/restore, /backup/export, /backup/import) point here; we call the
    # API with the user's JWT just like every other settings route handler.
    #
    # Error handling rule: HTMX requests must ALWAYS return an HTML fragment
    # (never a redirect). Any 401 from the relay means "cloud not connected"
    # — show an error fragment. Only redirect to /login when the user's own
    # token is missing.

    def _backup_error(detail: str, lang: str = "en", flash_id: str | None = None) -> Response:
        from fasthtml.common import Div
        kwargs = {"cls": "empty-state-msg"}
        if flash_id:
            kwargs["id"] = flash_id
        return html_response(Div(detail, **kwargs))

    @app.get("/backup/active")
    async def backup_active(request: Request):
        """Lightweight poll for the global 'backup in progress' banner (#161).

        On success returns {"active": bool} - true while a snapshot is building
        (writes paused). When the upstream backup-active call cannot be reached,
        returns a distinct {"state": "error"} instead of a bare {"active": false}:
        a failed poll must never read as a healthy idle backend, so the banner can
        hold its last known state rather than flip to "not active"."""
        from starlette.responses import JSONResponse
        import ui.api_client as _api
        token = _token(request)
        if not token:
            return JSONResponse({"active": False})
        try:
            return JSONResponse({"active": await _api.get_backup_active(token)})
        except Exception:
            return JSONResponse({"state": "error"}, status_code=503)

    @app.get("/backup/list")
    async def backup_list(request: Request):
        """HTMX fragment: list cloud snapshots (database + files)."""
        if refused := await owner_refusal(request):
            return refused
        import ui.api_client as _api
        from fasthtml.common import Div
        token = _token(request)
        lang = get_lang(request)
        try:
            data = await _api.list_backups(token)
        except _api.APIError as exc:
            # Any error (including relay 401) renders as a fragment — never redirect.
            msg = exc.detail if exc.detail and exc.status != 401 else t("settings.cloud_not_connected", lang)
            return _backup_error(msg, lang)
        items = data.get("items", []) if isinstance(data, dict) else []
        if not items:
            return html_response(Div(t("settings.no_backups_yet", lang), cls="empty-state-msg"))
        from fasthtml.common import A, Button, Div, Table, Thead, Tbody, Tr, Th, Td
        def _fmt(iso: str | None) -> str:
            if not iso:
                return "-"
            from datetime import datetime, timezone
            try:
                dt = datetime.fromisoformat(iso).astimezone(timezone.utc)
                return dt.strftime("%Y-%m-%d %H:%M UTC")
            except Exception:
                return iso
        rows = []
        for item in items:
            sz = item.get("size_bytes") or 0
            mb = f"{sz / 1024**2:.1f} MB" if sz else "-"
            bid = item.get("id", "")
            rows.append(Tr(
                Td(_fmt(item.get("created_at")), cls="cell"),
                Td(mb, cls="cell cell--number"),
                Td(
                    A(t("btn.export"), href=f"/backup/export/{bid}",
                      cls="btn btn--xs btn--secondary"),
                    Button(t("btn.restore"),
                        hx_post=f"/backup/restore/{bid}",
                        hx_confirm=t("system_recovery.confirm"),
                        hx_target="#backup-flash", hx_swap="outerHTML",
                        cls="btn btn--xs btn--outline btn--danger ml-sm"),
                    cls="cell",
                ),
            ))
        table = Table(
            Thead(Tr(Th(t("th.date")), Th(t("th.size")), Th(t("th.actions")))),
            Tbody(*rows),
            cls="data-table",
        )
        return html_response(table)

    @app.post("/backup/trigger")
    async def backup_trigger(request: Request):
        """Trigger an immediate cloud snapshot (database + files)."""
        if refused := await owner_refusal(request):
            return refused
        import ui.api_client as _api
        from fasthtml.common import Div
        token = _token(request)
        lang = get_lang(request)
        try:
            await _api.trigger_backup(token)
        except _api.APIError as exc:
            # 422 = backup ran but failed (pg_dump error, relay error, etc.) — show real message
            # Other codes = cloud not connected or auth failure
            msg = exc.detail if exc.status == 422 else t("settings.cloud_not_connected", lang)
            return _backup_error(msg, lang, flash_id="backup-flash")
        except Exception:
            return _backup_error(t("settings.cloud_not_connected", lang), lang, flash_id="backup-flash")
        msg = t("settings.backup_triggered", lang)
        resp = html_response(Div(msg, cls="flash flash--success", id="backup-flash"))
        resp.headers["HX-Trigger"] = "backupDone"
        return resp

    @app.get("/backup/export")
    async def backup_export(request: Request):
        """Stream the full local backup archive (.celerp-backup) to the browser.

        Streamed (not buffered) so a multi-GB backup never sits in UI memory and isn't
        bound by the short default timeout; forwarding Content-Length gives the browser a
        native download progress bar."""
        if refused := await owner_refusal(request):
            return refused
        import ui.api_client as _api
        from ui.streaming import ClosingStreamingResponse
        token = _token(request)
        try:
            stream, headers = await _api.export_backup(token)
        except _api.APIError as exc:
            from fasthtml.common import Div
            return html_response(Div(str(exc.detail), cls="flash flash--error"))
        return ClosingStreamingResponse(
            stream,
            media_type=inert_media_type(headers.get("content-type")),
            headers={k.title(): v for k, v in headers.items() if k != "content-type"},
        )

    @app.get("/backup/export/{backup_id}")
    async def backup_export_cloud(request: Request, backup_id: str):
        """Stream a cloud snapshot (rebuilt as .celerp-backup) to the browser.

        Streamed (not buffered) so a multi-GB snapshot never sits in UI memory; the
        browser's native download manager shows progress via the forwarded Content-Length."""
        if refused := await owner_refusal(request):
            return refused
        import ui.api_client as _api
        from ui.streaming import ClosingStreamingResponse
        token = _token(request)
        try:
            stream, headers = await _api.export_backup(token, backup_id)
        except _api.APIError as exc:
            from fasthtml.common import Div
            return html_response(Div(str(exc.detail), cls="flash flash--error"))
        return ClosingStreamingResponse(
            stream,
            media_type=inert_media_type(headers.get("content-type")),
            headers={k.title(): v for k, v in headers.items() if k != "content-type"},
        )

    def _recovery_result(request: Request, r) -> Response:
        """Relay a System Recovery import or restore response from the API.

        The API answers with a flash (success, or "Import failed" / "Restore
        failed") at HTTP 200 for the HTMX swap; it is relayed verbatim so a
        failed restore is never reported as a success. The flash was encoded by the
        backup module; it is relayed with an inert type, which htmx swaps the same way. On success every session
        has ended, so the browser's session cookies are dropped as well. Any
        other status (403 for anyone but the installation owner) is an error flash.
        """
        from fasthtml.common import Div
        from celerp.services.backup_import import SESSION_ENDED_HEADER
        if r.status_code >= 400:
            detail = api.error_text(r, r.text[:200])
            return html_response(Div(detail, cls="flash flash--error", id="backup-flash"))
        resp = Response(content=r.content, media_type=inert_media_type(r.headers.get("content-type")))
        if r.headers.get(SESSION_ENDED_HEADER):
            from ui.config import clear_session_cookies
            clear_session_cookies(resp, request)
        return resp

    def _recovery_error(detail: str) -> Response:
        from fasthtml.common import Div
        return html_response(Div(detail, cls="flash flash--error", id="backup-flash"))

    @app.post("/backup/restore/{backup_id}")
    async def backup_restore(request: Request, backup_id: str):
        """Restore a cloud recovery point: replaces the whole installation."""
        if refused := await owner_refusal(request):
            return refused
        import httpx
        token = _token(request)
        try:
            async with api._local_client(token, timeout=900.0, follow_redirects=False, bulk=True) as c:
                r = await c.post(f"/backup/restore/{backup_id}")
        except httpx.HTTPError as exc:
            return _recovery_error(str(exc) or repr(exc))
        return _recovery_result(request, r)

    @app.post("/backup/import")
    async def backup_import(request: Request):
        """Import a .celerp-backup archive. Multipart upload forwarded to API."""
        if refused := await owner_refusal(request):
            return refused

        import httpx
        token = _token(request)
        lang = get_lang(request)
        form = await request.form()
        file_field = form.get("file")
        if file_field is None:
            return _recovery_error(t("msg.no_file_selected", lang))
        # Stream the upload to a temp file so a multi-GB archive never sits in UI memory,
        # then forward it to the API as a streamed multipart file handle.
        import asyncio
        import shutil
        import tempfile
        from pathlib import Path as _Path
        tmp = tempfile.NamedTemporaryFile(suffix=".celerp-backup", delete=False)
        try:
            await asyncio.to_thread(shutil.copyfileobj, file_field.file, tmp)
            tmp.close()
            try:
                async with api._local_client(token, timeout=300.0, follow_redirects=False, bulk=True) as c:
                    with open(tmp.name, "rb") as fh:
                        r = await c.post("/backup/import", files={"file": (file_field.filename, fh, file_field.content_type or "application/octet-stream")})
            finally:
                _Path(tmp.name).unlink(missing_ok=True)
        except httpx.HTTPError as exc:
            return _recovery_error(str(exc))
        return _recovery_result(request, r)

    @app.post("/backup/import/continue")
    async def backup_import_continue(request: Request):
        """Continue a staged System Recovery without a safety copy: replaces the whole installation."""
        if refused := await owner_refusal(request):
            return refused
        import httpx
        token = _token(request)
        form = await request.form()
        data = {k: str(form.get(k) or "") for k in ("confirmation_id", "digest")}
        try:
            async with api._local_client(token, timeout=900.0, follow_redirects=False, bulk=True) as c:
                r = await c.post("/backup/import/continue", data=data)
        except httpx.HTTPError as exc:
            return _recovery_error(str(exc) or repr(exc))
        return _recovery_result(request, r)


# ── Display cell helpers (click-to-edit pattern) ─────────────────────────

def _preference_choices(key: str, lang: str) -> dict[str, str]:
    """The values a company preference can take, each with its label in ``lang``; empty
    for a key that is not a preference."""
    if key == "docs_default_preset":
        return {
            "last_12m": t("filter.last_12m", lang),
            "this_year": t("settings.this_calendar_year", lang),
            "all": t("filter.all_time", lang),
        }
    if key == "default_per_page":
        return {n: t("settings.per_page", lang, n=n) for n in ("25", "50", "100", "250", "500")}
    return {}


def _preference_display_cell(key: str, value, lang: str) -> FT:
    display = _preference_choices(key, lang).get(str(value or ""), str(value) if value else EMPTY)
    return Td(
        Span(display, cls="cell-text"),
        title=t("settings.click_to_change", lang),
        hx_get=f"/settings/preferences/{key}/edit",
        hx_target="this", hx_swap="outerHTML", hx_trigger="click",
        cls="cell cell--clickable",
    )


# Company settings a business type change can update, by the label users know them by.
_BUSINESS_TYPE_SETTING_LABELS = {
    "inventory_method": "settings_inventory.stock_cutting_method",
    "payment_terms": "label.payment_terms",
    "purchasing_payment_terms": "settings.purchasing_payment_terms",
    "terms_conditions": "page.terms_conditions",
}


def _business_type_change_lines(changes: dict) -> list[str]:
    """One line per kind of change a business type change made on the user's behalf."""
    setting_keys = [*(changes.get("settings_updated") or []), *(changes.get("defaults_updated") or [])]
    settings_changed = [t(_BUSINESS_TYPE_SETTING_LABELS[k]) if k in _BUSINESS_TYPE_SETTING_LABELS else k
                        for k in setting_keys]
    lines = []
    categories = [category_label(k, v) for k, v in (changes.get("categories_added") or {}).items()]
    for key, names in (("categories", categories),
                       ("modules", changes.get("modules_enabled")),
                       ("settings", settings_changed)):
        if names:
            lines.append(t(f"settings.business_type_changes.{key}", names=", ".join(names)))
    for key, count in (("demo_replaced", changes.get("demo_items_replaced")),
                       ("demo_kept", changes.get("demo_items_kept"))):
        if count:
            lines.append(t(f"settings.business_type_changes.{key}", count=count))
    return lines


# A company field's edit cell: Escape cancels and Enter saves, as its Cancel and Save buttons
# do (GDR 2j). Enter in the address textarea starts a new line. The shell's own Escape handler
# leaves an open edit cell to the cell.
_SAVE_CANCEL_KEYS = (
    "if(event.key==='Escape'){event.preventDefault();this.querySelector('.cell-cancel').click();}"
    "else if(event.key==='Enter'&&event.target.matches('input,select')){"
    "event.preventDefault();this.querySelector('.cell-save').click();}"
)


def _company_cell_buttons(field: str) -> tuple[FT, FT]:
    """Save and Cancel for a company field's edit cell."""
    return (
        Button(t("btn.save"), type="button",
               hx_patch=f"/settings/company/{field}",
               hx_target="closest td", hx_swap="outerHTML",
               hx_include=f"#company-{field}-input",
               cls="btn btn--primary btn--xs ml-sm cell-save"),
        Button(t("btn.cancel"), type="button",
               hx_get=f"/settings/company/{field}/display",
               hx_target="closest td", hx_swap="outerHTML",
               cls="btn btn--secondary btn--xs ml-xs cell-cancel"),
    )


def _company_display_cell(field: str, value) -> FT:
    raw = str(value) if value and str(value).strip() else ""
    if field == "currency" and raw:
        # Show "USD – US Dollar" if we know it, else just the code
        display = currency_label(raw)
    elif field == "fiscal_year_start" and raw:
        label_map = {v: t(label) for v, label in _FISCAL_MONTHS}
        display = label_map.get(raw, raw)
    elif field == "vertical" and raw:
        display = business_type_label(raw) or EMPTY
    elif field == "country":
        display = country_name(raw) if raw else t("setup.country_other")
    elif field == "document_language" and raw:
        display = lang_label(raw)
    else:
        display = raw or EMPTY
    return Td(
        Span(display, cls="cell-text"),
        title=t("settings.click_to_edit"),
        hx_get=f"/settings/company/{field}/edit",
        hx_target="this", hx_swap="outerHTML", hx_trigger="click",
        cls="cell cell--clickable",
    )


def _user_display_cell(user_id: str, field: str, value) -> FT:
    if field == "role":
        inner = Span(str(value or ""), cls=f"badge badge--{str(value or '').lower()}")
    elif field == "is_active":
        is_active = value if isinstance(value, bool) else str(value).lower() == "true"
        inner = Span(t("th.active") if is_active else t("settings.inactive"),
                     cls="badge badge--active" if is_active else "badge badge--inactive")
    else:
        # Name and email are set at invite time and are not editable from this
        # table (the backend user PATCH accepts only role and is_active), so they
        # render as plain, non-clickable text.
        return Td(
            Span(str(value) if value and str(value).strip() else EMPTY, cls="cell-text"),
            cls="cell",
        )
    return Td(
        inner,
        title=t("settings.click_to_edit"),
        hx_get=f"/settings/users/{user_id}/{field}/edit",
        hx_target="this", hx_swap="outerHTML", hx_trigger="click",
        cls="cell cell--clickable",
    )


def _rate_on(tax: dict, day: date) -> float | None:
    """The rate of a stored tax list row in force on ``day`` (taxes_on), None when no version is."""
    [shown] = taxes_on([tax], day) or [{"rate": None}]
    return shown["rate"]


def _rate_text(rate) -> str:
    """A rate as a tax list cell shows it."""
    return f"{plain_number(to_float(rate))}%" if rate not in (None, "") else EMPTY


def _tax_cell(display: str, edit_url: str, number: bool, cell_id: str | None, oob: bool) -> FT:
    """A click-to-edit tax list cell; ``cell_id`` lets another cell's save swap it in place
    (``oob``) when that save changes what it shows."""
    return Td(
        Span(display, cls="cell-text"),
        title=t("settings.click_to_edit"),
        hx_get=edit_url,
        hx_target="this", hx_swap="outerHTML", hx_trigger="click",
        cls="cell cell--clickable" + (" cell--number" if number else ""),
        **({"id": cell_id} if cell_id else {}), **({"hx_swap_oob": "true"} if oob else {}),
    )


def _tax_display_cell(idx: int, field: str, tax: dict, day: date | None, prefix: str = "taxes",
                      oob: bool = False) -> FT:
    """One tax list cell; a rate cell shows the rate in force on ``day``, the company's today."""
    val = _rate_on(tax, day) if field == "rate" else tax.get(field, "")
    if field == "rate":
        display = _rate_text(val)
    elif field in _TAX_BOOL_FIELDS:
        display = t("settings.yes") if val else t("settings.no")
    elif field == "tax_type":
        display = t(f"enum.tax_type.{val}") if val in TAX_TYPES else EMPTY
    else:
        display = str(val) if val and str(val).strip() else EMPTY
    return _tax_cell(display, f"/settings/{prefix}/{idx}/{field}/edit", field == "rate",
                     f"{prefix}-{idx}-rate" if field == "rate" else None, oob)


def _version_cell(prefix: str, idx: int, v: int, field: str, version: dict, oob: bool = False) -> FT:
    """One cell of a tax code's rate versions: its rate, or the day it starts or ends (empty: no
    start, or still open)."""
    val = version.get(field)
    display = _rate_text(val) if field == "rate" else (str(val) if val else EMPTY)
    return _tax_cell(display, f"/settings/{prefix}/{idx}/versions/{v}/{field}/edit", field == "rate",
                     f"{prefix}-{idx}-v{v}-{field}", oob)


def _append_version(versions: list[dict], today: date) -> None:
    """Add a rate version at the last version's rate, starting today or, when the last version
    starts or ends later, the day after; an open last version now ends the day before."""
    last = versions[-1]
    start = max([today] + [date.fromisoformat(d) + timedelta(days=1)
                           for d in (last.get("valid_from"), last.get("valid_to")) if d])
    if not last.get("valid_to"):
        last["valid_to"] = (start - timedelta(days=1)).isoformat()
    versions.append({"rate": last["rate"], "valid_from": start.isoformat()})


def _term_display_cell(idx: int, field: str, term: dict, prefix: str = "terms") -> FT:
    val = term.get(field, "")
    display = str(val) if val is not None and str(val).strip() else EMPTY
    return Td(
        Span(display, cls="cell-text"),
        title=t("settings.click_to_edit"),
        hx_get=f"/settings/{prefix}/{idx}/{field}/edit",
        hx_target="this", hx_swap="outerHTML", hx_trigger="click",
        cls="cell cell--clickable",
    )


def _price_list_display_cell(idx: int, field: str, pl: dict, prefix: str = "price-lists") -> FT:
    val = pl.get(field, "")
    if field == "prices_include_tax":
        display = t("settings.yes") if val is True else t("settings.no")
    else:
        display = str(val) if val and str(val).strip() else EMPTY
    return Td(
        Span(display, cls="cell-text"),
        title=t("settings.click_to_edit"),
        hx_get=f"/settings/{prefix}/{idx}/{field}/edit",
        hx_target="this", hx_swap="outerHTML", hx_trigger="click",
        cls="cell cell--clickable",
    )


def _schema_display_cell(idx: int, field: str, f: dict) -> FT:
    if field == "options":
        val = ", ".join(f.get("options", []))
    elif field in ("required", "editable"):
        val = t("settings.yes") if f.get(field) else t("settings.no")
    else:
        val = f.get(field, "")
    display = str(val) if val and str(val).strip() else EMPTY
    cls_extra = " cell--mono" if field == "key" else ""
    return Td(
        Span(display, cls=f"cell-text{cls_extra}"),
        title=t("settings.click_to_edit"),
        hx_get=f"/settings/schema/{idx}/{field}/edit",
        hx_target="this", hx_swap="outerHTML", hx_trigger="click",
        cls="cell cell--clickable",
    )


_OPTIONS_TYPES: frozenset[str] = frozenset({"select", "status"})
_BOOL_FIELDS: frozenset[str] = frozenset({"required", "editable", "show_in_table"})
_OPTIONS_PILL_LIMIT = 4


def _derive_key(label: str, existing_keys: set[str], exclude_idx: int | None = None) -> str:
    """Derive a unique snake_case key from a label.

    Lowercases, replaces spaces and hyphens with underscores, strips non-alphanumeric chars.
    Appends _2, _3 etc. to resolve collisions with existing_keys and with the item keys only the
    app writes (a field keyed like one could never be filled).
    exclude_idx is unused (collision check is against the passed set, caller excludes self).
    """
    import re
    base = re.sub(r"[^a-z0-9_]", "", label.lower().replace(" ", "_").replace("-", "_")).strip("_") or "field"
    key = base
    n = 2
    while key in existing_keys or key in SYSTEM_ITEM_KEYS:
        key = f"{base}_{n}"
        n += 1
    return key


def _cat_schema_display_cell(category: str, idx: int, field: str, f: dict) -> FT:
    """Editable cell for a category attribute schema field."""
    from urllib.parse import quote
    enc = quote(category, safe="")

    # Boolean fields: ✓ / – icons
    if field in _BOOL_FIELDS:
        checked = bool(f.get(field))
        icon = Span("✓", cls="cell-bool-check") if checked else Span("–", cls="cell-bool-dash")
        return Td(
            icon,
            title=t("settings.click_to_edit"),
            hx_get=f"/settings/cat-schema/{enc}/{idx}/{field}/edit",
            hx_target="this", hx_swap="outerHTML", hx_trigger="click",
            cls="cell cell--clickable",
            style="text-align:center",
        )

    # Label field: shown as "Name" to the user - key is fully internal
    if field == "label":
        label_val = str(f.get("label", "") or "")
        display = label_val if label_val.strip() else EMPTY
        return Td(
            Span(display, cls="cell-text"),
            title=t("settings.click_to_edit"),
            hx_get=f"/settings/cat-schema/{enc}/{idx}/{field}/edit",
            hx_target="this", hx_swap="outerHTML", hx_trigger="click",
            cls="cell cell--clickable",
        )

    # Key field: hidden - merged into label cell
    if field == "key":
        return Td(hidden=True, style="display:none")

    # Options field: pill list with overflow
    if field == "options":
        opts: list[str] = f.get("options", []) or []
        if f.get("type") not in _OPTIONS_TYPES:
            return Td(
                Span("–", cls="cell-bool-dash"),
                title=t("settings.options_only_apply"),
                cls="cell",
                style="text-align:center",
            )
        if not opts:
            display_content: Any = Span(EMPTY, cls="cell-text text-muted")
        else:
            visible = opts[:_OPTIONS_PILL_LIMIT]
            overflow = len(opts) - _OPTIONS_PILL_LIMIT
            pills: list[Any] = [Span(o, cls="attr-pill") for o in visible]
            if overflow > 0:
                pills.append(Span(t("settings.attr_overflow_more", n=overflow), cls="attr-pill attr-pill--more"))
            display_content = Span(*pills)
        return Td(
            display_content,
            title=t("settings.click_to_edit"),
            hx_get=f"/settings/cat-schema/{enc}/{idx}/{field}/edit",
            hx_target="this", hx_swap="outerHTML", hx_trigger="click",
            cls="cell cell--clickable",
        )

    # Default: plain text
    val = f.get(field, "")
    display = str(val) if val and str(val).strip() else EMPTY
    return Td(
        Span(display, cls="cell-text"),
        title=t("settings.click_to_edit"),
        hx_get=f"/settings/cat-schema/{enc}/{idx}/{field}/edit",
        hx_target="this", hx_swap="outerHTML", hx_trigger="click",
        cls="cell cell--clickable",
    )

# Location type options: single source of truth.
# "address" = company From-address (created via Settings > General > Addresses).
# (raw location-type value -> translation key); labels resolved at render (R1)
_LOC_TYPES: list[tuple[str, str]] = [
    ("warehouse", "settings.loc_type_warehouse"),
    ("store", "settings.loc_type_store"),
    ("office", "settings.loc_type_office"),
    ("virtual", "settings.loc_type_virtual"),
    ("address", "settings.loc_type_address"),
]
_LOC_TYPE_VALUES: frozenset[str] = frozenset(v for v, _ in _LOC_TYPES)
# The locations table columns that edit one part of the location's address record.
_LOC_ADDRESS_FIELDS = ("address", "country", "subdivision")
_LOC_TYPE_LABELS: dict[str, str] = {v: lbl for v, lbl in _LOC_TYPES}


def location_address(address, **changes) -> dict:
    """A location's address record with ``changes`` applied; an empty value removes its key."""
    record = dict(address) if isinstance(address, dict) else ({"text": str(address)} if address else {})
    record.update(changes)
    return {k: v for k, v in record.items() if v}


def _location_country(address) -> str:
    """The country code on the location's address, "" when it names none."""
    return str(address.get("country") or "").strip().upper() if isinstance(address, dict) else ""


def _location_subdivision(address) -> str:
    """The ISO 3166-2 code on the location's address, "" when it names none."""
    return str(address.get("subdivision") or "") if isinstance(address, dict) else ""


def _location_address_text(address) -> str:
    """The address as typed, without the country, which has its own column."""
    return unwrap_address(location_address(address, country=""))


def _location_display_cell(location_id: str, field: str, value, names: dict[str, str] | None = None) -> FT:
    """A click-to-edit locations cell; ``names`` are the pack's subdivision names for that column."""
    if field == "address":
        display = _location_address_text(value)
    elif field == "subdivision":
        code = _location_subdivision(value)
        display = subdivision_label(code, names or {}) if code else EMPTY
    elif field == "country":
        code = _location_country(value)
        display = country_name(code) if code else t("setup.country_other")
    elif field == "type":
        if value:
            _lk = _LOC_TYPE_LABELS.get(str(value))
            display = t(_lk) if _lk else str(value)
        else:
            display = EMPTY
    else:
        display = str(value) if value and str(value).strip() else EMPTY
    if not display:
        display = EMPTY
    return Td(
        Span(display, cls="cell-text"),
        title=t("settings.click_to_edit"),
        hx_get=f"/settings/locations/{location_id}/{field}/edit",
        hx_target="this", hx_swap="outerHTML", hx_trigger="click",
        cls="cell cell--clickable",
    )



def _password_form(error: str = "", success: str = "", lang: str = "en") -> FT:
    """Password change form accessible by all authenticated users."""
    notice = ""
    if error:
        notice = P(error, cls="text-danger", style="margin-bottom:12px;")
    elif success:
        notice = P(success, cls="text-success", style="margin-bottom:12px;")

    return Div(
        notice,
        Form(
            Div(
                Label(t("settings.current_password", lang), fr="current_password"),
                Input(type="password", name="current_password", id="current_password",
                      required=True, cls="form-input", autocomplete="current-password"),
                cls="form-group",
            ),
            Div(
                Label(t("settings.new_password", lang), fr="new_password"),
                Input(type="password", name="new_password", id="new_password",
                      required=True, minlength="8", cls="form-input", autocomplete="new-password"),
                cls="form-group",
            ),
            Div(
                Label(t("settings.confirm_password", lang), fr="confirm_password"),
                Input(type="password", name="confirm_password", id="confirm_password",
                      required=True, minlength="8", cls="form-input", autocomplete="new-password"),
                cls="form-group",
            ),
            Button(t("btn.change_password", lang), type="submit", cls="btn btn--primary mt-sm"),
            action="/settings/password",
            method="post",
            hx_post="/settings/password",
            hx_target="#password-form",
            hx_swap="outerHTML",
            style="max-width:400px;",
        ),
        id="password-form",
    )


def _company_settings_card(company: dict, lang: str = "en", can_change_business_type: bool = False) -> FT:
    """The company's regional settings (Country / Currency / Timezone / Fiscal Year Start / Opening
    balances as at, Document language), plus Business Type for roles allowed to change it, edited inline via the existing
    /settings/company/{field} routes. Sits to the right of the Contact Info card on Company Details, mirroring the customer/vendor settings card.
    The interface language is omitted - it is set from the header language switcher; Document language
    is the one documents print and are emailed in when the contact has none."""
    fields = [
        ("country", t("label.country", lang)),
        ("currency", t("label.currency", lang)),
        ("timezone", t("label.timezone", lang)),
        ("document_language", t("label.document_language", lang)),
        ("fiscal_year_start", t("label.fiscal_year_start", lang)),
        ("opening_balance_date", t("label.opening_balance_date", lang)),
    ]
    if can_change_business_type:
        fields.append(("vertical", t("label.business_type", lang)))
    flat = {**company, **(company.get("settings") or {})}
    return Div(
        H3(t("page.settings", lang), cls="section-title"),
        Table(
            *[Tr(Td(label, cls="detail-label"), _company_display_cell(key, flat.get(key)))
              for key, label in fields],
            cls="detail-table",
        ),
        cls="detail-card section-card",
    )


async def _companies_list_response(token: str, lang: str, *notice) -> Response:
    """The "Your companies" fragment: the companies to work in, plus a Deactivated
    section when one of the user's companies is deactivated, with any *notice* on top."""
    try:
        resp = await api.my_companies(token)
    except Exception:
        return Response(content="", media_type="text/html")
    companies = resp.get("items", [])
    deactivated = resp.get("deactivated", [])
    if not companies:
        content = P(t("msg.no_results", lang), cls="settings-hint")
    elif len(companies) == 1:
        content = Span(companies[0].get("company_name", ""), cls="settings-hint")
    else:
        content = Select(
            *[Option(c.get("company_name", ""), value=c.get("company_id", ""),
                     selected=c.get("is_current", False)) for c in companies],
            onchange="celerpGo('/switch-company/'+this.value)",
            cls="cell-input cell-input--select",
            style="max-width:320px;",
        )
    parts = [*notice, content]
    if deactivated:
        parts.append(Div(
            H4(t("settings.deactivated_companies", lang)),
            Table(Tbody(*[_deactivated_company_row(c, lang) for c in deactivated]), cls="detail-table"),
            cls="companies-deactivated",
        ))
    return html_response(Div(*parts) if len(parts) > 1 else content)


def _deactivated_company_row(company: dict, lang: str) -> FT:
    """One deactivated company: Reactivate for its owner, otherwise who can do it."""
    if company.get("role") == "owner":
        action = Button(
            t("btn.reactivate", lang),
            hx_post=f"/settings/company/{company['company_id']}/reactivate",
            hx_target="#settings-companies-list",
            hx_swap="innerHTML",
            cls="btn btn--secondary btn--sm",
        )
    else:
        action = Span(t("settings.reactivate_ask_owner", lang), cls="settings-hint")
    return Tr(Td(company.get("company_name", "")), Td(action))


def _company_tab(company: dict, lang: str = "en", is_owner: bool = False) -> FT:
    prefs = [
        ("docs_default_preset", t("label.docs_default_preset", lang)),
        ("default_per_page", t("label.default_per_page", lang)),
    ]
    # Merge top-level company keys with settings dict; settings keys take precedence
    flat = {**company, **(company.get("settings") or {})}
    return Div(
        H3(t("settings.your_companies", lang), cls="settings-section-title"),
        Div(
            id="settings-companies-list",
            hx_get="/settings/company/companies-list",
            hx_trigger="load",
            hx_swap="innerHTML",
        ),
        A(
            "+ " + t("btn.new_company", lang),
            href="/setup/new-company",
            cls="btn btn--xs btn--secondary",
            style="margin-top:8px;display:inline-block;",
        ),
        A(
            t("firm_view.title", lang),
            href="/companies",
            cls="btn btn--xs btn--secondary",
            style="margin-top:8px;margin-left:8px;display:inline-block;",
        ),
        # Company details (name + regional settings) + addresses live on Finance > Company Details now.
        H3(t("settings.preferences", lang), cls="settings-section-title"),
        P(t("msg.preferences_hint", lang), cls="settings-hint"),
        Table(
            *[Tr(
                Td(label, cls="detail-label"),
                _preference_display_cell(key, flat.get(key), lang),
            ) for key, label in prefs],
            cls="detail-table",
        ),
        *(
            [H3(t("page.danger_zone"), cls="settings-section-title settings-section-title--danger")]
            if is_owner else []
        ),
        *(
            [
                Div(
                    P(t("settings.deactivating_this_company_will_block_all_access_an"), cls="settings-help-text"),
                    Button(t("btn.deactivate_company"),
                        cls="btn btn--danger",
                        hx_delete="/settings/company/deactivate",
                        hx_confirm=t("settings.confirm_deactivate_company"),
                        hx_target="body",
                        hx_push_url="true",
                    ),
                    cls="settings-card settings-card--danger",
                ),
                _company_reset_card(company.get("name", "")),
                *(
                    [
                        Div(
                            Div(
                                Strong(t("settings.uninstall_celerp")),
                                P(t("settings.uninstall_keep_desc"),
                                  cls="settings-help-text"),
                                cls="danger-zone-desc",
                            ),
                            Button(t("settings.uninstall_keep_data"),
                                cls="btn btn--outline btn--danger",
                                data_desktop_only=t("settings.uninstall_desktop_only"),
                                onclick="if(!window.celerp){celerpToast(this.dataset.desktopOnly,'info');return;}"
                                        "window.celerp.uninstallKeepData();"),
                            cls="settings-card settings-card--danger",
                        ),
                        Div(
                            Div(
                                Strong(t("settings.uninstall_delete_title")),
                                P(t("settings.uninstall_delete_desc"),
                                  cls="settings-help-text"),
                                cls="danger-zone-desc",
                            ),
                            Button(t("settings.uninstall_delete_data"),
                                cls="btn btn--danger",
                                data_confirm=t("settings.uninstall_confirm_js"),
                                data_desktop_only=t("settings.uninstall_desktop_only"),
                                onclick="if(!window.celerp){celerpToast(this.dataset.desktopOnly,'info');return;}"
                                        "celerpConfirm(this.dataset.confirm).then(function(yes){if(yes)window.celerp.uninstallDeleteData();})"),
                            cls="settings-card settings-card--danger",
                        ),
                    ]
                    # The cards give the macOS steps, so only the macOS desktop app shows them.
                    if os.environ.get("CELERP_INSTALL_CHANNEL") == "electron" and sys.platform == "darwin" else []
                ),
            ]
            if is_owner else []
        ),
        cls="settings-card",
    )


def _user_actions_cell(u: dict, *, install_owner_id: str, lang: str = "en") -> FT:
    """Reset password, on every row for every viewer: a reset this viewer cannot make
    says why as soon as it is clicked. The installation owner's control that hands
    installation ownership to each other active user."""
    uid = u.get("id", "")
    name = u.get("name") or u.get("email") or ""
    handover = install_owner_id and uid != install_owner_id and u.get("is_active", True)
    return Td(
        Button(t("recovery.reset_password", lang), cls="btn btn--secondary btn--xs",
               hx_get=f"/settings/users/{uid}/password/edit",
               hx_target="closest td", hx_swap="outerHTML"),
        Button(t("settings.make_install_owner", lang), cls="btn btn--secondary btn--xs",
               hx_post=f"/settings/users/{uid}/installation-owner",
               hx_confirm=t("settings.confirm_make_install_owner", lang, name=name),
               hx_target="#users-card", hx_swap="outerHTML") if handover else "",
        cls="cell",
    )


def _is_own_row(request: Request, user_id: str) -> bool:
    from ui.config import get_claims
    return user_id == str(get_claims(request).get("sub", ""))


def _user_password_error(error: str, own_row: bool) -> FT:
    """A refusal; on the viewer's own row it links to the tab where they change their own password."""
    to_own_tab = A(t("settings.change_password"), href="/settings/general?tab=password") if own_row else ""
    return P(error, " ", to_own_tab, cls="cell-error")


_USER_PASSWORD_ESC = ("if(event.key==='Escape'){event.preventDefault();event.stopPropagation();"
                      "this.querySelector('[data-cancel]').click();}")


def _user_password_back(user_id: str, **attrs) -> FT:
    return Button(t("btn.cancel"), type="button", data_cancel="1", cls="btn btn--secondary btn--xs",
                  hx_get=f"/settings/users/{user_id}/actions", hx_target="closest td", hx_swap="outerHTML",
                  **attrs)


def _user_password_refusal(user_id: str, error: str, own_row: bool = False) -> FT:
    """Why this viewer cannot reset this member, in place of the form; Escape and Cancel
    put the cell back as it was."""
    return Td(
        Div(
            _user_password_error(error, own_row),
            _user_password_back(user_id, autofocus=True),
            onkeydown=_USER_PASSWORD_ESC,
            cls="cell-form",
        ),
        cls="cell cell--editing",
    )


def _user_password_form(user_id: str, error: str = "", own_row: bool = False) -> FT:
    """The inline form an owner sets a staff member's new password in. Escape and
    Cancel put the cell back as it was."""
    return Td(
        Form(
            _user_password_error(error, own_row) if error else "",
            Input(type="password", name="password", placeholder=t("label.new_password"),
                  autocomplete="new-password", autofocus=True, cls="cell-input"),
            Input(type="password", name="confirm", placeholder=t("label.confirm_password"),
                  autocomplete="new-password", cls="cell-input"),
            Div(
                Button(t("btn.save"), type="submit", cls="btn btn--primary btn--xs"),
                _user_password_back(user_id),
                cls="inline-form-row",
            ),
            hx_post=f"/settings/users/{user_id}/password", hx_target="closest td", hx_swap="outerHTML",
            onkeydown=_USER_PASSWORD_ESC,
            cls="cell-form",
        ),
        cls="cell cell--editing",
    )


def _users_tab(users: list[dict], settings: dict | None = None, lang: str = "en", is_owner: bool = False,
               install_owner_id: str = "", notice: FT | str = "") -> FT:
    """The users table and role matrix. The user who owns the installation carries
    a badge for every viewer. ``install_owner_id`` is the viewer's own user id when
    the viewer owns the installation."""

    def _row(u: dict) -> FT:
        uid = u.get("id", "")
        name = _user_display_cell(uid, "name", u.get("name"))
        if u.get("is_install_owner"):
            name = name(Span(t("settings.install_owner_badge", lang), cls="badge badge--neutral ml-sm"))
        return Tr(
            name,
            _user_display_cell(uid, "email", u.get("email")),
            _user_display_cell(uid, "role", u.get("role")),
            _user_display_cell(uid, "is_active", u.get("is_active", True)),
            _user_actions_cell(u, install_owner_id=install_owner_id, lang=lang),
            cls="data-row",
        )

    role_matrix = _role_permissions_matrix(settings, is_owner, lang)

    return Div(
        Div(notice, cls="mb-md") if notice else "",
        Table(
            Thead(Tr(Th(t("th.name", lang)), Th(t("th.email", lang)), Th(t("th.role", lang)), Th(t("th.active", lang)),
                     Th(t("th.actions", lang)))),
            Tbody(*[_row(u) for u in users]),
            cls="data-table",
        ),
        A(t("btn.create_user", lang), href="/settings/users/new", cls="btn btn--primary mt-md"),
        role_matrix,
        cls="settings-card",
        id="users-card",
    )


async def users_tab_for(request: Request, token: str, users: list[dict], settings: dict | None,
                        lang: str, notice: FT | str = "") -> FT:
    """_users_tab for the user who asked: the role matrix is editable for an
    owner, and the handover control shows only to the installation owner."""
    is_owner, install_owner_id = await _users_viewer(request, token)
    return _users_tab(users, settings, lang=lang, is_owner=is_owner,
                      install_owner_id=install_owner_id, notice=notice)


async def _users_viewer(request: Request, token: str) -> tuple[bool, str]:
    """Whether the viewer owns the company, and their user id when they own the installation."""
    from ui.config import get_claims
    install_owner_id = str(get_claims(request).get("sub", "")) if await api.installation_owner(token) else ""
    return _get_role(request) == "owner", install_owner_id


# The fixed permissions carry no checkboxes; each states in one line why it cannot move.
_FIXED_ROW_REASON = {
    "manage_permissions": "Owner only, so no owner can remove their own access to this screen.",
    "manage_company_lifecycle": "Owner only.",
    "manage_billing": "Handled by the account owner through billing.",
}


def _role_matrix_row(perm, settings: dict | None, is_owner: bool) -> FT:
    """One permission row: a label plus a checkbox per registry role.

    A cell is interactive only for the owner, on a grantable permission, and never
    for the always-granted owner column; every other cell renders disabled. Toggling
    a cell saves through the per-toggle route and swaps this whole row, so only the
    toggled role changes and every other role keeps the grant it already had."""
    from celerp.services.permissions import ROLES, role_has_permission

    reason = _FIXED_ROW_REASON.get(perm.key) if not perm.grantable else None
    label = Td(
        t(perm.label_key),
        Span(reason, cls="role-ref-reason") if reason else "",
        cls="text-left",
    )
    cells = [label]
    for r in ROLES:
        checked = role_has_permission(settings, r.key, perm.key)
        interactive = is_owner and perm.grantable and r.key != "owner"
        attrs = {"type": "checkbox", "id": f"perm-{perm.key}-{r.key}", "checked": checked, "cls": "role-ref-check"}
        if interactive:
            # An unchecked checkbox is omitted from the request by the browser, so a
            # toggle-off simply sends no granted value; the route reads that as revoke.
            attrs.update({
                "name": "granted",
                "value": "true",
                "hx_patch": f"/settings/roles/{perm.key}/{r.key}",
                "hx_target": "closest tr",
                "hx_swap": "outerHTML",
                "hx_trigger": "change",
            })
        else:
            attrs["disabled"] = True
        cells.append(Td(Input(**attrs), cls="text-center"))
    return Tr(*cells, id=f"role-row-{perm.key}")


def _role_permissions_matrix(settings: dict | None, is_owner: bool, lang: str = "en") -> FT:
    """Owner-editable permission matrix built from the registry: a column per role,
    a row per permission, each cell the resolved grant for that pair."""
    from celerp.services.permissions import PERMISSIONS, ROLES

    return Details(
        Summary(t("settings.role_permissions_reference"), cls="role-ref-summary"),
        Table(
            Thead(Tr(
                Th(t("th.permission"), cls="text-center"),
                *[Th(t(r.label_key), cls="text-center") for r in ROLES],
            )),
            Tbody(*[_role_matrix_row(p, settings, is_owner) for p in PERMISSIONS]),
            cls="data-table role-ref-table",
        ),
        P(
            t("settings.role_permissions_note"),
            cls="role-ref-note",
        ),
        cls="role-ref-details mt-lg",
    )


def _taxes_tab(taxes: list[dict], today: date, lang: str = "en", prefix: str = "taxes",
               import_path: str | None = "/settings/import/taxes") -> FT:
    def _row(idx: int, tax: dict) -> FT:
        return Tr(
            _tax_display_cell(idx, "name", tax, today, prefix=prefix),
            _tax_display_cell(idx, "rate", tax, today, prefix=prefix),
            _tax_display_cell(idx, "tax_type", tax, today, prefix=prefix),
            _tax_display_cell(idx, "is_default", tax, today, prefix=prefix),
            _tax_display_cell(idx, "is_compound", tax, today, prefix=prefix),
            _tax_display_cell(idx, "description", tax, today, prefix=prefix),
            Td(
                Button(t("btn.delete"), cls="btn btn--danger btn--xs",
                       hx_delete=f"/settings/{prefix}/{idx}",
                       hx_confirm=t("settings.confirm_delete_tax", name=tax.get("name", "")),
                       hx_include=f"#{prefix}-fingerprint", hx_swap="none"),
                cls="cell",
            ),
            cls="data-row",
        )

    def _versions(idx: int, tax: dict) -> FT:
        versions = tax.get("versions") or []
        rows = [Tr(*[_version_cell(prefix, idx, v, field, version) for field in ("valid_from", "valid_to", "rate")],
                   Td(Button(t("btn.remove"), cls="btn btn--danger btn--xs",
                             hx_delete=f"/settings/{prefix}/{idx}/versions/{v}",
                             hx_confirm=t("settings.confirm_remove_version", rate=plain_number(float(version["rate"])),
                                          name=tax.get("name", "")),
                             hx_include=f"#{prefix}-fingerprint", hx_swap="none"),
                      cls="cell"),
                   cls="data-row")
                for v, version in enumerate(versions)]
        return Tr(Td(Details(
            Summary(t("settings.rate_versions", count=len(versions))),
            Table(Thead(Tr(Th(t("th.valid_from")), Th(t("th.valid_to")), Th(t("th.rate"), cls="cell--number"), Th(""))),
                  Tbody(*rows), cls="data-table"),
            Button(t("btn.add_rate_version"), cls="btn btn--secondary btn--xs",
                   hx_post=f"/settings/{prefix}/{idx}/versions", hx_include=f"#{prefix}-fingerprint", hx_swap="none",
                   hx_trigger="click delay:250ms"),
        ), colspan="7"))

    actions = [
        # Sent a moment after the click, behind the save an editor fires as it blurs (the card
        # queues its requests), so a rate typed just before the click is kept.
        Button(t("btn.new_tax"), cls="btn btn--primary",
               hx_post=f"/settings/{prefix}/new", hx_include=f"#{prefix}-fingerprint", hx_swap="none",
               hx_trigger="click delay:250ms"),
    ]
    if import_path:
        actions.append(A(import_icon(), t("btn.import_taxes_csv"), href=safe_url(import_path), cls="btn btn--secondary ml-sm"))

    return Div(
        Div(*actions, cls="page-actions mb-md"),
        _tax_fingerprint(prefix, taxes),
        Table(
            Thead(Tr(Th(t("th.name")), Th(t("th.rate"), cls="cell--number"), Th(t("label.tax_type")), Th(t("th.default")), Th(t("th.compound")), Th(t("th.description")), Th(""))),
            Tbody(*[part for i, tax in enumerate(taxes) for part in (_row(i, tax), _versions(i, tax))]),
            cls="data-table",
        ),
        cls="settings-card", hx_sync="this:queue all",
    )


def _localization_card(settings: dict) -> FT:
    """The country pack applied to the tax list beside the company's country, with Update
    localization (its preview opens in the panel below), Undo of the update last applied, and
    what the tax codes upgrade left to check while anything is left."""
    applied = settings.get("localization") or {}
    country = settings.get("country") or ""
    status = (t("localization.applied", country=country_name(applied.get("country") or ""),
                version=applied.get("version") or EMPTY, date=str(applied.get("applied_at") or "")[:10])
              if applied else t("localization.none"))
    actions = [Button(t("localization.update"), cls="btn btn--primary", hx_post="/settings/sales/localization/preview",
                      hx_target="#localization-panel")]
    if applied.get("operation_id"):
        actions.append(Button(t("btn.undo"), cls="btn btn--secondary ml-sm", hx_post="/settings/sales/localization/undo",
                              hx_vals=hx_vals({"operation_id": applied["operation_id"]}),
                              hx_target="#localization-panel"))
        if applied.get("item_rate_table"):
            actions.append(Button(t("rate_review.title"), cls="btn btn--secondary ml-sm",
                                  hx_get=_rate_review_url(applied["operation_id"]), hx_target="#localization-panel"))
    return section_card(
        t("localization.title"),
        P(status),
        P(t("localization.country", country=country_name(country) if country else EMPTY)),
        P(t("localization.upgrade_checks"), *checks) if (checks := tax_upgrade_links(settings)) else "",
        Div(*actions, cls="page-actions"),
        Div(id="localization-panel"),
        cls="settings-card mb-md",
    )


def _localization_preview(preview: dict) -> FT:
    """What Update localization changes, with Confirm carrying the preview's binding."""
    diff = preview.get("diff") or {}
    label = {"item_rates": "hs_prefix"}
    lines = [P(t(f"localization.{kind}", names=", ".join(row[label.get(kind, "name")] for row in rows)))
             for kind, rows in diff.items() if rows]
    return Form(
        *(lines or [P(t("localization.nothing"))]),
        *binding_input({"binding": preview.get("fingerprint")}),
        operation_key_input(),
        Div(Button(t("btn.confirm"), type="submit", cls="btn btn--primary"),
            Button(t("btn.cancel"), type="button", cls="btn btn--secondary ml-sm",
                   hx_get="/settings/sales/localization/close", hx_target="#localization-panel"),
            cls="page-actions"),
        hx_post="/settings/sales/localization/confirm", hx_target="#localization-panel",
    )


def _rate_review_url(operation_id: str, path: str = "") -> str:
    return f"/settings/sales/localization/rate-review/{operation_id}{path}"


def _rate_review_panel(operation_id: str, proposal: dict, code_names: dict[str, str],
                       notice: str = "") -> FT:
    """Review item rates: the items the update gives a different tax code by HS code, ticked and
    applied with the bulk toolbar (bound to the list shown), with Undo of what the review applied.
    ``code_names`` names the items' current codes; ``notice`` reports items left as they are."""
    items = proposal.get("items") or []
    url = _rate_review_url(operation_id)

    def row(item: dict) -> FT:
        current = ", ".join(code_names.get(code, code) for code in item.get("old") or [])
        return Tr(Td(Input(type="checkbox", cls="bulk-select", name="selected", value=item["item_id"]),
                     cls="col-checkbox"),
                  Td(item.get("sku") or EMPTY), Td(item.get("name") or EMPTY), Td(item.get("hs_code") or EMPTY),
                  Td(current or EMPTY), Td(item.get("code_name") or EMPTY), cls="data-row")

    review = (P(t("rate_review.hint"), cls="text-muted"),
              bulk_toolbar("rate-review-table", [
                  {"value": "apply", "label": t("rate_review.apply"), "method": "post",
                   "url": f"{url}/apply?binding={proposal.get('fingerprint') or ''}", "target": "#localization-panel"}]),
              Div(Table(Thead(Tr(select_all_th(), Th(t("th.sku")), Th(t("th.name")), Th(t("th.hs_code")),
                                 Th(t("rate_review.col_current")), Th(t("rate_review.col_proposed")))),
                        Tbody(*[row(item) for item in items]), cls="data-table", id="rate-review-table"),
                  cls="table-scroll-wrap")) if items else (P(t("rate_review.none"), cls="hint"),)
    return Div(
        H4(t("rate_review.title")),
        flash(notice, "warning") if notice else None,
        *review,
        Div(Button(t("btn.undo"), cls="btn btn--secondary", hx_post=f"{url}/undo", hx_target="#localization-panel"),
            Button(t("btn.close"), type="button", cls="btn btn--secondary ml-sm",
                   hx_get="/settings/sales/localization/close", hx_target="#localization-panel"),
            cls="page-actions"),
    )


def _terms_tab(terms: list[dict], lang: str = "en", prefix: str = "terms") -> FT:
    def _row(idx: int, term: dict) -> FT:
        return Tr(
            _term_display_cell(idx, "name", term, prefix=prefix),
            _term_display_cell(idx, "days", term, prefix=prefix),
            _term_display_cell(idx, "description", term, prefix=prefix),
            Td(
                Button(t("btn.delete"), cls="btn btn--danger btn--xs",
                       hx_delete=f"/settings/{prefix}/{idx}",
                       hx_confirm=t("settings.confirm_delete_term", name=term.get("name", "")),
                       hx_swap="none"),
                cls="cell",
            ),
            cls="data-row",
        )

    actions = [
        Button(t("btn.new_term"), cls="btn btn--primary",
               hx_post=f"/settings/{prefix}/new", hx_swap="none"),
        A(import_icon(), t("btn.import_payment_terms_csv"), href="/settings/import/payment-terms",
          cls="btn btn--secondary ml-sm"),
    ]

    return Div(
        Div(*actions, cls="page-actions mb-md"),
        Table(
            Thead(Tr(Th(t("th.name")), Th(t("th.days")), Th(t("th.description")), Th(""))),
            Tbody(*[_row(i, term) for i, term in enumerate(terms)]),
            cls="data-table",
        ),
        cls="settings-card",
    )


# All valid doc types for T&C association
# (raw doc-type value -> translation key); labels resolved at render (R1)
_TC_DOC_TYPES_SALES = [
    ("invoice", "settings.doc_type_invoice"), ("receipt", "settings.doc_type_receipt"),
    ("credit_note", "settings.doc_type_credit_note"),
    ("memo", "settings.doc_type_memo"),
]
_TC_DOC_TYPES_PURCHASING = [
    ("purchase_order", "settings.doc_type_purchase_order"), ("bill", "settings.doc_type_bill"),
    ("debit_note", "settings.doc_type_debit_note"),
    ("consignment_in", "settings.doc_type_consignment_in"),
]
_TC_DOC_TYPES_ALL = _TC_DOC_TYPES_SALES + _TC_DOC_TYPES_PURCHASING
_TC_DOC_TYPE_LABELS = dict(_TC_DOC_TYPES_ALL)


def _tc_display_cell(idx: int, field: str, template: dict, prefix: str = "terms-conditions") -> FT:
    """Display cell for a T&C template field."""
    if field == "doc_types":
        doc_types = template.get("doc_types") or []
        value = ", ".join(t(_TC_DOC_TYPE_LABELS[dt]) if dt in _TC_DOC_TYPE_LABELS else dt for dt in doc_types) or "--"
    elif field == "default_for":
        default_for = template.get("default_for") or []
        value = ", ".join(t(_TC_DOC_TYPE_LABELS[dt]) if dt in _TC_DOC_TYPE_LABELS else dt for dt in default_for) or "--"
    elif field == "text":
        raw = str(template.get("text") or "")
        value = (raw[:80] + "...") if len(raw) > 80 else raw or "--"
    else:
        value = str(template.get(field) or "") or "--"
    return Td(
        Div(
            value,
            hx_get=f"/settings/{prefix}/{idx}/{field}/edit",
            hx_target="closest td", hx_swap="outerHTML", hx_trigger="click",
            title=t("settings.click_to_edit"), cls="editable-cell",
        ),
        cls="cell",
    )


def _terms_conditions_tab(templates: list[dict], prefix: str = "terms-conditions", scope: str = "all") -> FT:
    """Render T&C templates tab. scope='sales'|'purchasing'|'all' filters display."""
    if scope == "sales":
        scope_types = {dt for dt, _ in _TC_DOC_TYPES_SALES}
    elif scope == "purchasing":
        scope_types = {dt for dt, _ in _TC_DOC_TYPES_PURCHASING}
    else:
        scope_types = {dt for dt, _ in _TC_DOC_TYPES_ALL}
    # Filter: show templates that have at least one doc_type in scope (or no doc_types yet)
    filtered = [(i, tpl) for i, tpl in enumerate(templates)
                if not (tpl.get("doc_types") or []) or scope_types & set(tpl.get("doc_types") or [])]

    def _row(global_idx: int, tpl: dict) -> FT:
        return Tr(
            _tc_display_cell(global_idx, "name", tpl, prefix=prefix),
            _tc_display_cell(global_idx, "text", tpl, prefix=prefix),
            _tc_display_cell(global_idx, "doc_types", tpl, prefix=prefix),
            _tc_display_cell(global_idx, "default_for", tpl, prefix=prefix),
            Td(
                Button(t("btn.delete"), cls="btn btn--danger btn--xs",
                       hx_delete=f"/settings/{prefix}/{global_idx}",
                       hx_confirm=t("settings.confirm_delete_tc", name=tpl.get("name", "")),
                       hx_swap="none"),
                cls="cell",
            ),
            cls="data-row",
        )

    return Div(
        H3(t("page.terms_conditions_templates"), cls="settings-section-title"),
        P(t("settings.configure_reusable_terms_conditions_templates_assi"),
          cls="settings-hint"),
        Div(
            Button(t("btn.new_template"), cls="btn btn--primary",
                   hx_post=f"/settings/{prefix}/new", hx_swap="none"),
            cls="page-actions mb-md",
        ),
        Div(
            Table(
                Thead(Tr(Th(t("th.name")), Th(t("th.text")), Th(t("th.document_types")), Th(t("th.default_for")), Th(""))),
                Tbody(*[_row(gi, tpl) for gi, tpl in filtered]),
                cls="data-table sticky-head",
            ),
            cls="table-scroll-wrap",
        ),
        cls="settings-card",
    )


def _register_tc_crud(app, prefix: str, get_fn_name: str, patch_fn_name: str, redirect_url: str, scope_doc_types: list[tuple[str, str]] | None = None):
    """Register CRUD endpoints for Terms & Conditions templates.
    scope_doc_types: if provided, only these doc types are shown in checkboxes.
    """
    allowed_doc_types = scope_doc_types or _TC_DOC_TYPES_ALL

    def _make_edit(pfx, gname):
        async def tc_field_edit(request: Request, idx: int, field: str):
            token = _token(request)
            if not token:
                return P(t("error.session_expired"), cls="cell-error")
            try:
                templates = await getattr(api, gname)(token)
            except APIError as e:
                return P(e.detail, cls="cell-error")
            tmpl = templates[idx] if idx < len(templates) else {}

            if field == "doc_types":
                current = set(tmpl.get("doc_types") or [])
                checkboxes = [
                    Div(
                        Input(type="checkbox", name="doc_types", value=dt, checked=(dt in current), id=f"dt-{idx}-{dt}"),
                        Label(t(label), For=f"dt-{idx}-{dt}"),
                        cls="checkbox-inline",
                    )
                    for dt, label in allowed_doc_types
                ]
                return Td(
                    Form(
                        *checkboxes,
                        Div(
                            Button(t("btn.save"), type="submit", cls="btn btn--xs btn--primary"),
                            Button(t("btn.cancel"), type="button", cls="btn btn--xs btn--secondary ml-xs",
                                   onclick="window.location.reload()"),
                            cls="mt-sm",
                        ),
                        hx_patch=f"/settings/{pfx}/{idx}/{field}",
                        hx_target="closest td", hx_swap="outerHTML",
                    ),
                    cls="cell cell--editing",
                )
            elif field == "default_for":
                # Only show doc types already assigned to this template
                my_doc_types = set(tmpl.get("doc_types") or [])
                current_defaults = set(tmpl.get("default_for") or [])
                available = [(dt, label) for dt, label in allowed_doc_types if dt in my_doc_types]
                if not available:
                    return Td(P(t("settings.assign_document_types_first"), cls="cell-hint"), cls="cell cell--editing")
                checkboxes = [
                    Div(
                        Input(type="checkbox", name="default_for", value=dt, checked=(dt in current_defaults), id=f"df-{idx}-{dt}"),
                        Label(t(label), For=f"df-{idx}-{dt}"),
                        cls="checkbox-inline",
                    )
                    for dt, label in available
                ]
                return Td(
                    Form(
                        *checkboxes,
                        Div(
                            Button(t("btn.save"), type="submit", cls="btn btn--xs btn--primary"),
                            Button(t("btn.cancel"), type="button", cls="btn btn--xs btn--secondary ml-xs",
                                   onclick="window.location.reload()"),
                            cls="mt-sm",
                        ),
                        hx_patch=f"/settings/{pfx}/{idx}/{field}",
                        hx_swap="none",
                    ),
                    cls="cell cell--editing",
                )
            elif field == "text":
                return Td(
                    Textarea(
                        str(tmpl.get("text") or ""), name="value", rows="4",
                        hx_patch=f"/settings/{pfx}/{idx}/{field}",
                        hx_target="closest td", hx_swap="outerHTML",
                        hx_trigger="blur delay:200ms",
                        cls="cell-input", autofocus=True,
                    ),
                    cls="cell cell--editing",
                )
            else:
                val = str(tmpl.get(field, "") or "")
                return Td(
                    Input(
                        type="text", name="value", value=val,
                        hx_patch=f"/settings/{pfx}/{idx}/{field}",
                        hx_target="closest td", hx_swap="outerHTML", hx_include="this",
                        hx_trigger="blur delay:200ms",
                        cls="cell-input", autofocus=True,
                    ),
                    cls="cell cell--editing",
                )
        return tc_field_edit

    def _make_patch(pfx, gname, pname):
        async def tc_field_patch(request: Request, idx: int, field: str):
            token = _token(request)
            if not token:
                return P(t("error.session_expired"), cls="cell-error")
            form = await request.form()
            try:
                templates = await getattr(api, gname)(token)
                if idx >= len(templates):
                    return P(t("settings.template_not_found"), cls="cell-error")
                if field == "doc_types":
                    new_doc_types = form.getlist("doc_types")
                    templates[idx]["doc_types"] = new_doc_types
                    # Prune default_for to only include types still in doc_types
                    old_defaults = set(templates[idx].get("default_for") or [])
                    templates[idx]["default_for"] = [dt for dt in new_doc_types if dt in old_defaults]
                elif field == "default_for":
                    new_defaults = set(form.getlist("default_for"))
                    templates[idx]["default_for"] = list(new_defaults)
                    # Remove these doc types from default_for on all other templates
                    for j, other in enumerate(templates):
                        if j != idx:
                            other["default_for"] = [dt for dt in (other.get("default_for") or []) if dt not in new_defaults]
                else:
                    templates[idx][field] = str(form.get("value", ""))
                await getattr(api, pname)(token, templates)
                templates = await getattr(api, gname)(token)
            except APIError as e:
                return api.refusal_response(e) if field == "default_for" else P(str(e.detail), cls="cell-error")
            if field == "default_for":
                # Other templates lose the types this one takes, so the whole list is drawn again.
                from starlette.responses import Response as _R
                return _R("", status_code=204, headers={"HX-Refresh": "true"})
            tmpl = templates[idx] if idx < len(templates) else {}
            return _tc_display_cell(idx, field, tmpl, prefix=pfx)
        return tc_field_patch

    def _make_new(gname, pname, redir):
        async def create_tc(request: Request):
            from starlette.responses import Response as _R
            token = _token(request)
            if not token:
                return _R("", status_code=401, headers={"HX-Redirect": "/login"})
            try:
                templates = await getattr(api, gname)(token)
                templates.append({"name": "New Template", "text": "", "doc_types": [], "default_for": []})
                await getattr(api, pname)(token, templates)
            except APIError as e:
                return api.refusal_response(e)
            return _R("", status_code=204, headers={"HX-Redirect": redir})
        return create_tc


    app.get(f"/settings/{prefix}/{{idx}}/{{field}}/edit")(_make_edit(prefix, get_fn_name))
    app.patch(f"/settings/{prefix}/{{idx}}/{{field}}")(_make_patch(prefix, get_fn_name, patch_fn_name))
    app.post(f"/settings/{prefix}/new")(_make_new(get_fn_name, patch_fn_name, redirect_url))
    app.delete(f"/settings/{prefix}/{{idx}}")(_list_delete(get_fn_name, patch_fn_name, redirect_url))


def _pl_select(select_id: str, post_url: str, status_id: str, names: list[str], selected: str, oob: bool = False) -> FT:
    """Auto-saving price-list <select>, used inline and for out-of-band refreshes after renames."""
    oob_kw = {"hx_swap_oob": "true"} if oob else {}
    return Select(
        *[Option(name, value=name, selected=(name == selected)) for name in names],
        name="name",
        id=select_id,
        cls="form-select",
        hx_post=post_url,
        hx_target=status_id,
        hx_swap="outerHTML",
        hx_trigger="change",
        **oob_kw,
    )


def _price_lists_tab(price_lists: list[dict], default_price_list: str, base_price_list: str, prefix: str = "price-lists") -> FT:
    def _row(idx: int, pl: dict) -> FT:
        name = pl.get("name", "")
        is_protected = name in ("Retail", "Wholesale")
        # Success navigates via HX-Redirect; failures surface as an auto-dismissing toast.
        delete_cell = Td(cls="cell") if is_protected else Td(
            Button(t("btn.delete"), cls="btn btn--danger btn--xs",
                   hx_delete=f"/settings/{prefix}/{idx}",
                   hx_confirm=t("settings.confirm_delete_price_list", name=name),
                   hx_swap="none"),
            cls="cell",
        )
        return Tr(
            _price_list_display_cell(idx, "name", pl, prefix=prefix),
            _price_list_display_cell(idx, "description", pl, prefix=prefix),
            _price_list_display_cell(idx, "multiplier", pl, prefix=prefix),
            _price_list_display_cell(idx, "rounding", pl, prefix=prefix),
            _price_list_display_cell(idx, "prices_include_tax", pl, prefix=prefix),
            delete_cell,
            cls="data-row",
        )

    # Filter out Cost - it's a system field, not a user-facing price list
    visible_price_lists = [(i, pl) for i, pl in enumerate(price_lists) if pl.get("name") != "Cost"]
    pl_names = [pl.get("name", "") for _, pl in visible_price_lists]
    all_names = [pl.get("name", "") for pl in price_lists]

    return Div(
        H3(t("page.price_lists"), cls="settings-section-title"),
        P(t("settings.define_your_companys_price_tiers_these_names_are_u"),
          cls="settings-hint"),
        P(t("settings.derived_price_lists_hint"), cls="settings-hint"),
        Div(
            # Success navigates via HX-Redirect; failures surface as an auto-dismissing toast.
            Button(t("btn.add_price_list"), cls="btn btn--primary",
                   hx_post=f"/settings/{prefix}/new", hx_swap="none"),
            cls="page-actions mb-md",
        ),
        Table(
            Thead(Tr(Th(t("th.name")), Th(t("th.description")),
                     Th(t("th.factor"), title=t("settings.factor_tooltip")),
                     Th(t("th.rounding"), title=t("settings.rounding_tooltip")),
                     Th(t("th.prices_include_tax"), title=t("settings.prices_include_tax_tooltip")),
                     Th(""))),
            Tbody(*[_row(i, pl) for i, pl in visible_price_lists]),
            cls="data-table",
        ),
        H3(t("page.base_price_list"), cls="settings-section-title mt-lg"),
        P(t("settings.base_price_list_hint"), cls="settings-hint"),
        Form(
            _pl_select("base-price-list-select", "/settings/base-price-list",
                       "#base-price-list-status", all_names, base_price_list),
            Span("", id="base-price-list-status", cls="settings-hint"),
            cls="form-inline",
        ),
        H3(t("page.default_price_list"), cls="settings-section-title mt-lg"),
        P(t("settings.used_when_a_contact_has_no_price_list_assigned_and"),
          cls="settings-hint"),
        Form(
            _pl_select("default-price-list-select", "/settings/default-price-list",
                       "#default-price-list-status", pl_names, default_price_list),
            Span("", id="default-price-list-status", cls="settings-hint"),
            cls="form-inline",
        ),
        cls="settings-card",
    )


def _locations_tab(locations: list[dict], settings: dict, lang: str = "en") -> FT:
    names = subdivision_names(settings)

    def _row(loc: dict) -> FT:
        lid = loc.get("id", "")
        is_default = bool(loc.get("is_default"))
        return Tr(
            _location_display_cell(lid, "name", loc.get("name")),
            _location_display_cell(lid, "type", loc.get("type")),
            _location_display_cell(lid, "address", loc.get("address")),
            _location_display_cell(lid, "country", loc.get("address")),
            _location_display_cell(lid, "subdivision", loc.get("address"), names),
            Td(
                Button(
                    t("settings.is_default_badge") if is_default else t("settings.set_default"),
                    cls=f"btn btn--xs {'btn--primary' if is_default else 'btn--secondary'}",
                    hx_patch=f"/settings/locations/{lid}/is_default",
                    hx_vals='{"value": "true"}',
                    hx_swap="none",
                    disabled=is_default,
                ),
                cls="cell",
            ),
            Td(cls="cell") if is_default else Td(
                Button(t("btn.delete"), cls="btn btn--danger btn--xs",
                       hx_delete=f"/settings/locations/{lid}",
                       hx_confirm=t("settings.confirm_delete_location", name=loc.get("name", "")),
                       hx_swap="none"),
                cls="cell",
            ),
            cls="data-row",
        )

    return Div(
        Div(
            Button(t("btn.new_location"), cls="btn btn--primary",
                   hx_post="/settings/locations/new", hx_swap="none"),
            A(import_icon(), t("settings.import_locations_csv"), href="/settings/import/locations", cls="btn btn--secondary ml-sm"),
            cls="page-actions mb-md",
        ),
        Table(
            Thead(Tr(Th(t("th.name")), Th(t("th.doc_type")), Th(t("th.address")), Th(t("label.country")),
                     Th(t("label.subdivision")), Th(t("th.default")), Th(""))),
            Tbody(*[_row(l) for l in locations]) if locations else Tbody(Tr(Td(t("settings.no_locations_yet"), colspan="7", cls="empty-state-msg"))),
            cls="data-table sticky-head",
        ),
        P(t("settings.location_country_hint"), cls="form-hint mt-sm"),
        cls="settings-card",
    )



# Relay claim notices the app knows how to explain, keyed to their copy.
_CLAIM_NOTICES = {"shopify_store_not_linked": "settings.shopify_store_not_linked"}


def claim_notice_text(code: str | None, lang: str | None = None) -> str | None:
    """Translated copy for a known claim notice code, else None."""
    key = _CLAIM_NOTICES.get(code or "")
    return t(key, lang) if key else None


def _cloud_link_handover(iid: str, notice: str | None = None) -> FT:
    """Linked, activation not confirmed: the Connect button finishes it on demand."""
    return _cloud_relay_unconnected(
        iid, error=notice, info=t("settings.subscription_linked_info"), show_email_form=False,
    )


def _cloud_relay_unconnected(
    iid: str,
    error: str | None = None,
    info: str | None = None,
    show_email_form: bool = True,
    show_header: bool = True,
) -> FT:
    """Render the unconnected state of the Celerp Connect tab (used by HTMX responses too).

    Args:
        show_header: When False, suppress the H3 title, description, and Subscribe button.
            Used when embedding inside the Web Access value-prop page which already
            has its own plan cards and CTAs.
        Opening this fragment never mutates Connect state. Reconnect happens only
            when the user presses the Connect button.
    """
    from ui.components.cloud_gate import commercial_cta
    from ui.i18n import current_lang
    # Resolve label and href together so a partner-managed or unknown install shows
    # the partner-support / Enterprise destination under its matching label, never
    # the direct "Subscribe" label over a non-checkout destination.
    subscribe_href, subscribe_label = commercial_cta(
        "subscribe", "", t("settings.subscribe"), current_lang())
    children: list = []
    if show_header:
        children += [
            H3(t("settings.tab_cloud_relay"), cls="settings-section-title"),
            P(t("settings.connect_to_celerp_cloud_to_get_a_stable_public_url"),
                cls="settings-hint",
            ),
        ]
    if error:
        children.append(P(error, cls="text-error", style="margin:8px 0;"))
    if info:
        children.append(P(info, cls="text-connected", style="margin:8px 0;"))

    children.append(
        Div(
            *(
                [A(subscribe_label, href=safe_url(subscribe_href), target="_blank", cls="btn btn--primary")]
                if show_header else []
            ),
            Button(t("btn.connect_to_cloud"),
                cls="btn btn--outline",
                id="cloud-connect-btn",
                hx_post="/settings/cloud-activate",
                hx_target="#cloud-relay-tab",
                hx_swap="outerHTML",
                hx_indicator="#cloud-connecting",
                hx_disabled_elt="this",
                hx_sync="#cloud-relay-tab:drop",
                style="margin-left:8px;" if show_header else "",
            ),
            Span(t("settings.connecting"), id="cloud-connecting", cls="settings-hint htmx-indicator", style="margin-left:12px;display:none;"),
            style="display:flex;align-items:center;flex-wrap:wrap;gap:0;margin-top:12px;",
        )
    )
    if show_email_form:
        children += [
            P(
                t("settings.claim_email_hint"),
                cls="settings-hint",
                style="margin-top:16px;",
            ),
            Form(
                Input(
                    type="email",
                    name="claim_email",
                    placeholder=t("settings.email_used_at_checkout"),
                    required=True,
                    cls="input input--sm",
                    style="width:260px;",
                ),
                Button(t("btn.link_subscription"), type="submit", cls="btn btn--sm btn--outline", style="margin-left:8px;"),
                hx_post="/settings/cloud-send-otp",
                hx_target="#cloud-relay-tab",
                hx_swap="outerHTML",
                hx_disabled_elt="find button[type='submit']",
                hx_sync="#cloud-relay-tab:drop",
                style="display:flex;align-items:center;margin-top:8px;",
            ),
        ]

    return Div(*children, id="cloud-relay-tab", cls="settings-card")


def _tos_acceptance_card(required_version: str) -> FT:
    """Render the TOS acceptance card shown when the relay requires TOS acceptance."""
    return Div(
        H3(t("settings.tab_cloud_relay"), cls="settings-section-title"),
        P(t("settings.to_use_celerp_cloud_you_must_accept_the_terms_of_s"),
            cls="settings-hint",
            style="margin-bottom:16px;",
        ),
        Div(
            Input(
                type="checkbox",
                id="tos-agree-checkbox",
                oninput="document.getElementById('tos-accept-btn').disabled = !this.checked;",
                style="margin-right:8px;",
            ),
            Label(t("label.i_agree_to_the"),
                A(t("settings.terms_of_service"), href="https://relay.celerp.com/terms", target="_blank"),
                t("label._and"),
                A(t("settings.privacy_policy"), href=PRIVACY_POLICY_URL, target="_blank"),
                **{"for": "tos-agree-checkbox"},
            ),
            style="display:flex;align-items:center;margin-bottom:16px;",
        ),
        Button(t("btn.accept_connect"),
            id="tos-accept-btn",
            cls="btn btn--primary",
            disabled=True,
            hx_post="/settings/cloud-accept-tos",
            hx_target="#cloud-relay-tab",
            hx_swap="outerHTML",
        ),
        id="cloud-relay-tab",
        cls="settings-card",
    )


def _cloud_relay_tab(relay_status: str | None = None, public_url: str | None = None,
                      tier: str | None = None, token_bound: bool = False,
                      entitlement_known: bool = False,
                      entitled: bool | None = None,
                      disconnected: bool = False) -> FT:
    """Celerp Connect settings tab.

    relay_status: caller-supplied (cross-process split); falls back to local get_client().
    public_url: caller-supplied; falls back to local config.
    tier: caller-supplied billing tier ("free", "cloud", "ai", "team").
    entitlement_known: whether the relay authoritatively supplied account state.
    entitled: authoritative paid-entitlement result when known; False covers
    lapsed paid accounts as well as Free.
    Unknown entitlement is never presented as Free.
    token_bound: a gateway credential exists in memory or preserved on disk.
    On an inactive transport it counts as account-bound only together with an
    authoritative entitlement; credential presence alone is not authentication
    proof. A known Free account intentionally remains inactive without a tunnel.
    """
    from celerp.config import settings as _cfg, ensure_instance_id
    from celerp.gateway.client import get_client
    gw = get_client()

    if disconnected:
        return _cloud_relay_unconnected(ensure_instance_id())

    if relay_status is None:
        relay_status = gw.relay_status if gw else "inactive"

    if public_url is None:
        public_url = getattr(_cfg, "celerp_public_url", "")

    required_tos = getattr(gw, "required_tos_version", "") if gw else ""
    if relay_status == "tos_required":
        return _tos_acceptance_card(required_tos)

    disconnect_button = Div(
        Button(t("btn.disconnect"),
            cls="btn btn--sm btn--outline btn--danger",
            hx_post="/settings/cloud-disconnect",
            hx_target="#cloud-relay-tab",
            hx_swap="outerHTML",
            hx_confirm=t("settings.confirm_disconnect_web"),
            hx_disabled_elt="this",
            hx_sync="#cloud-relay-tab:drop",
        ),
        style="margin-top:12px;",
    )

    def _reconnect_controls() -> FT:
        return Div(
            Button(
                t("btn.connect_automatically"),
                cls="btn btn--sm btn--primary",
                id="cloud-connect-btn",
                hx_post="/settings/cloud-activate",
                hx_target="#cloud-relay-tab",
                hx_swap="outerHTML",
                hx_indicator="#cloud-connecting",
                hx_disabled_elt="this",
                hx_sync="#cloud-relay-tab:drop",
            ),
            Span(
                t("settings.connecting"),
                id="cloud-connecting",
                cls="settings-hint htmx-indicator",
                style="margin-left:12px;display:none;",
            ),
            style="display:flex;align-items:center;margin-top:12px;",
        )

    def _link_subscription_button() -> FT:
        return Button(
            t("btn.link_subscription"), type="button",
            hx_get="/account/panel?intent=claim&panel=account-gate-panel&modal=1",
            hx_target="#account-gate-host", hx_swap="outerHTML",
            cls="btn btn--sm btn--outline", style="margin-top:8px;",
        )

    if relay_status == "inactive" and token_bound and not entitlement_known:
        # A credential exists but could not authenticate strongly enough to read
        # entitlement. Reuse the canonical recovery surface instead of treating
        # stored bytes as a connected account.
        return _cloud_relay_unconnected(
            ensure_instance_id(), error=t("account.activate_failed"))

    if relay_status == "active_elsewhere":
        return Div(
            H3(t("settings.tab_cloud_relay"), cls="settings-section-title"),
            P(t("account.linked_elsewhere"), cls="settings-hint"),
            Button(
                t("btn.link_subscription"),
                cls="btn btn--sm btn--primary",
                id="cloud-connect-btn",
                hx_post="/settings/cloud-activate",
                hx_vals=hx_vals({"intent": "takeover"}),
                hx_target="#cloud-relay-tab",
                hx_swap="outerHTML",
                hx_disabled_elt="this",
                hx_sync="#cloud-relay-tab:drop",
            ),
            disconnect_button if token_bound else "",
            id="cloud-relay-tab",
            cls="settings-card",
        )

    if relay_status in ("connecting", "error"):
        # Connecting is transient and keeps polling. Error is terminal: preserve
        # the useful failure status but always leave an explicit retry path.
        badge_cls = "badge--warning" if relay_status == "connecting" else "badge--error"
        status_hint = (t("settings.establishing_connection") if relay_status == "connecting"
                       else t("settings.connection_failed"))
        poll_attrs = ({"hx_get": "/settings/cloud-relay-tab",
                       "hx_trigger": "every 2s",
                       "hx_swap": "outerHTML"}
                      if relay_status == "connecting" else {})
        recovery: list = []
        if relay_status == "error":
            recovery.append(_reconnect_controls())
            if not entitlement_known or entitled is False:
                recovery.append(_link_subscription_button())
            if token_bound:
                recovery.append(disconnect_button)
        return Div(
            H3(t("settings.tab_cloud_relay"), cls="settings-section-title"),
            Table(Tr(Td(t("th.status"), cls="detail-label"), Td(
                Span(relay_status.capitalize(), cls=f"badge {badge_cls}"),
                Span(f" - {status_hint}", cls="settings-hint"),
            )), cls="detail-table"),
            *recovery,
            id="cloud-relay-tab",
            cls="settings-card",
            **poll_attrs,
        )

    is_connected = token_bound or relay_status == "active"
    if is_connected:
        badge_cls = "badge--active" if relay_status == "active" else "badge--inactive"
        # A Free account intentionally has no persistent Web Access tunnel.
        status_hint = (
            t("settings.initializing_connection")
            if (relay_status == "inactive" and entitlement_known
                and tier != "free" and entitled is not False) else "")
        status_label = (
            t("account.plan_free")
            if relay_status == "inactive" and entitlement_known and tier == "free"
            else relay_status.capitalize())

        rows = [
            Tr(Td(t("th.status"), cls="detail-label"), Td(
                Span(status_label, cls=f"badge {badge_cls}"),
                Span(f" - {status_hint}", cls="settings-hint") if status_hint else "",
            )),
        ]
        # Show team URL (subdomain) if configured
        if public_url:
            rows.append(Tr(Td(t("settings.team_url"), cls="detail-label"), Td(
                A(public_url, href=safe_url(public_url), target="_blank", cls="cell--mono"),
                P(t("settings.share_this_url_with_your_team_members_to_access_ce"), cls="settings-hint",
                  style="margin:4px 0 0;"),
            )))

        free_tier_note = Div(
            P(
                Span(t("cloud.free_tier_badge"), cls="badge badge--inactive", style="margin-right:6px;"),
                t("cloud.free_tier_note"),
                cls="settings-hint",
            ),
            Ul(
                Li(t("cloud.free_b1")),
                Li(t("cloud.free_b2")),
                Li(t("cloud.free_b3")),
                Li(t("cloud.free_b4")),
                style="margin:6px 0 0;padding-left:20px;",
            ),
            _link_subscription_button(),
            style="margin-top:12px;",
        ) if entitlement_known and tier == "free" else ""

        return Div(
            H3(t("settings.tab_cloud_relay"), cls="settings-section-title"),
            Table(*rows, cls="detail-table"),
            free_tier_note,
            _reconnect_controls()
            if relay_status == "inactive" and entitlement_known and tier != "free"
            else "",
            _link_subscription_button()
            if entitlement_known and entitled is False and tier != "free"
            else "",
            disconnect_button,
            id="cloud-relay-tab",
            cls="settings-card",
        )

    # No token — render subscribe/claim UI
    iid = ensure_instance_id()
    return _cloud_relay_unconnected(iid)


def _company_backup_section() -> FT:
    """What a company backup holds, said once, then download and restore."""
    from ui.routes.company_backup import DOWNLOAD, SAVED, SETTINGS, SEND
    return Div(
        P(t("company_backup.contents"), cls="settings-hint"),
        Div(
            A(t("company_backup.download"), href=DOWNLOAD, cls="btn btn--primary btn--sm"),
            A(t("company_backup.restore_title"), href=safe_url(SETTINGS.base), cls="btn btn--secondary btn--sm"),
            A(t("company_backup.send_title"), href=SEND, cls="btn btn--secondary btn--sm"),
            A(t("company_backup.saved_title"), href=SAVED, cls="btn btn--secondary btn--sm"),
            cls="flex-row gap-sm flex-wrap",
        ),
    )


def _backup_tab(is_install_owner: bool, company_backup: FT | str = "") -> FT:
    """Backup tab: this company's backup, plus the way to System Recovery for the installation owner.

    `company_backup` is the company backup section (download and restore of this
    company only). Whole-installation controls never appear here: they live on
    System Recovery, which only the installation owner can open.
    """
    recovery = Div(
        H4(t("system_recovery.title"), cls="settings-section-title"),
        P(t("system_recovery.scope"), cls="settings-hint"),
        A(t("system_recovery.title"), href="/settings/system-recovery", cls="btn btn--secondary btn--sm"),
        cls="mt-lg",
    ) if is_install_owner else ""
    return Div(
        H3(t("settings.tab_backup"), cls="settings-section-title"),
        company_backup,
        recovery,
        cls="settings-card",
    )


def _system_recovery_content(lang: str = "en", backup_data: dict | None = None) -> FT:
    """System Recovery: whole-installation export and import, and the cloud recovery points."""
    from celerp.config import settings as _cfg
    from ui.components.backup import local_backup_buttons
    from ui.components.cloud_gate import upgrade_banner

    heading = (
        H3(t("system_recovery.title"), cls="settings-section-title"),
        P(t("system_recovery.scope"), cls="flash flash--warning"),
    )

    enc_ok = bool(backup_data and backup_data.get("enc_ok")) if backup_data is not None else bool(_cfg.backup_encryption_key)
    # Backup recovery is account-scoped, not Web-Access-scoped. A canceled paid
    # account can legitimately have no public_url while its restore window remains
    # open; the relay enforces the exact retention boundary.
    _tier = (backup_data or {}).get("subscription_tier")
    _status = (backup_data or {}).get("subscription_status")
    gw_ok = bool(
        backup_data
        and backup_data.get("gateway_token_set")
        and enc_ok
        and _tier not in (None, "", "free")
        and _status in ("active", "trialing", "canceled")
    )

    if not gw_ok:
        return Div(
            *heading,
            upgrade_banner(
                t("cloud.backup_feature_name", lang),
                t("cloud.backup_desc", lang),
                plan="cloud",
                lang=lang,
            ),
            # Local export/import always available
            H3(t("page.local_backup"), cls="settings-section-title mt-lg"),
            P(t("settings.export_and_import_full_backups_locally_no_cloud_su"),
                cls="settings-hint",
            ),
            local_backup_buttons(),
            Div(id="backup-flash", cls="mt-sm"),
            cls="settings-card",
        )

    # ── Status summary ────────────────────────────────────────────────
    # backup_data is fetched from the API process by the caller to avoid
    # reading stale module-level state in the UI process.
    _bd = backup_data or {}
    _db = _bd.get("db") or {}
    scheduler_running = _bd.get("running", False)
    next_db_iso: str | None = _bd.get("next_db_utc")

    def _time_until(iso: str | None) -> str:
        if iso is None:
            return t("settings.not_scheduled")
        from datetime import datetime, timezone
        dt = datetime.fromisoformat(iso)
        delta = dt - datetime.now(timezone.utc)
        hours = int(delta.total_seconds() // 3600)
        mins = int((delta.total_seconds() % 3600) // 60)
        if hours > 0:
            return t("settings.time_in_hm", hours=hours, mins=mins)
        return t("settings.time_in_m", mins=mins)

    status_rows = [
        Tr(Td(t("settings.scheduler"), cls="detail-label"), Td(
            Span(t("settings.running"), cls="badge badge--active") if scheduler_running
            else Span(t("settings.stopped"), cls="badge badge--inactive"),
        )),
        Tr(Td(t("settings.next_db_backup"), cls="detail-label"), Td(_time_until(next_db_iso))),
    ]

    # Last snapshot result
    db_ok = _db.get("ok")
    if db_ok is not None:
        if db_ok:
            status_rows.append(Tr(Td(t("settings.last_db_backup"), cls="detail-label"), Td(
                Span(t("connectors.status_ok"), cls="badge badge--active"),
                Span(t("settings.db_backup_size_uploaded", mb=f"{(_db.get('size_bytes') or 0) / 1024**2:.1f}"), cls="settings-hint"),
            )))
        else:
            status_rows.append(Tr(Td(t("settings.last_db_backup"), cls="detail-label"), Td(
                Span(t("settings.failed"), cls="badge badge--error"),
                Span(f" - {_db.get('error', '')}", cls="settings-hint"),
            )))

    status_section = Div(
        Table(*status_rows, cls="detail-table"),
        cls="mt-md",
    )

    # ── Encryption key ────────────────────────────────────────────────
    key_val = (backup_data or {}).get("enc_key") or ""
    key_section = Div(
        H4(t("page.encryption_key"), cls="settings-section-title"),
        P(
            t("settings.enc_key_hint"),
            cls="settings-hint",
        ),
        Div(
            Code(key_val, cls="cell--mono", id="backup-enc-key"),
            Button(t("btn.copy"),
                **{"data-copy": "#backup-enc-key"},
                cls="btn btn--xs btn--secondary ml-sm",
            ),
            cls="flex-row align-center gap-sm",
        ),
        cls="mt-lg",
    ) if enc_ok else ""

    # ── Action buttons ────────────────────────────────────────────────
    from ui.components.backup import cloud_backup_buttons
    actions = cloud_backup_buttons(enc_ok=enc_ok, gw_ok=gw_ok)

    flash_target = Div(id="backup-flash", cls="mt-sm")

    # ── Backup history (HTMX lazy-loaded from relay) ──────────────────
    history_section = Div(
        H4(t("page.cloud_backups"), cls="settings-section-title"),
        Div(
            id="backup-db-list",
            hx_get="/backup/list",
            hx_trigger="load, backupDone from:body",
            hx_swap="innerHTML",
        ),
        cls="mt-lg",
    )

    # ── Local export / import ─────────────────────────────────────────
    local_section = Div(
        H4(t("page.local_backup"), cls="settings-section-title"),
        P(t("settings.export_and_import_full_backups_locally_no_cloud_su"), cls="settings-hint"),
        local_backup_buttons(),
        Hr(cls="section-divider mt-lg"),
        cls="mb-md",
    )

    # ── How it works ──────────────────────────────────────────────────
    how_it_works = Div(
        H4(t("page.how_cloud_backup_works"), cls="settings-section-title"),
        P(t("settings.celerp_runs"),
            Code("pg_dump"),
            t("settings.cloud_backup_detail"),
            cls="settings-hint",
        ),
        cls="mb-lg",
    )

    return Div(
        *heading,
        local_section,
        how_it_works,
        status_section,
        key_section,
        actions,
        flash_target,
        history_section,
        cls="settings-card",
    )


def _import_history_tab(batches: list[dict]) -> FT:
    """Import History tab - lists all import batches with undo capability."""

    def _row(b: dict) -> FT:
        bid = b.get("id", "")
        status = b.get("status", "active")
        badge_cls = "badge--active" if status == "active" else "badge--inactive"
        imported_at = b.get("imported_at", "")[:19].replace("T", " ") if b.get("imported_at") else EMPTY
        undone_at = b.get("undone_at", "")
        undone_display = undone_at[:19].replace("T", " ") if undone_at else EMPTY
        return Tr(
            Td(b.get("entity_type", ""), cls="cell"),
            Td(b.get("filename") or EMPTY, cls="cell"),
            Td(str(b.get("row_count", 0)), cls="cell"),
            Td(imported_at, cls="cell"),
            Td(Span(status.capitalize(), cls=f"badge {badge_cls}"), cls="cell"),
            Td(
                Button(t("btn.undo"),
                    cls="btn btn--danger btn--xs",
                    hx_post=f"/settings/import-history/{bid}/undo",
                    hx_confirm=t("settings.confirm_undo_import", n=b.get("row_count", 0)),
                    hx_swap="none",
                ) if status == "active" and b.get("reversible")
                else Span(t("settings.import_not_undoable"), cls="settings-hint") if status == "active"
                else Span(undone_display, cls="settings-hint"),
                cls="cell",
            ),
            cls="data-row",
        )

    return Div(
        H3(t("settings.tab_import_history"), cls="settings-section-title"),
        P(
            t("settings.import_history_hint"),
            cls="settings-hint",
        ),
        Table(
            Thead(Tr(Th(t("th.doc_type")), Th(t("th.filename")), Th(t("th.rows")), Th(t("th.imported_at_utc")), Th(t("th.status")), Th(""))),
            Tbody(*[_row(b) for b in batches]) if batches else Tbody(
                Tr(Td(t("settings.no_imports_yet"), colspan="6", cls="empty-state-msg"))
            ),
            cls="data-table sticky-head",
        ),
        cls="settings-card",
    )


def _bulk_attach_tab() -> FT:
    """Bulk Attachments tab - upload a ZIP of files named by SKU."""
    return Div(
        # Client-side filter for the result report: the summary pills (rendered by the
        # /settings/bulk-attach response) call this to show only matched/unmatched/error rows.
        Style(
            ".bulk-filter-btn{cursor:pointer;border:none;}"
            ".bulk-filter-btn.is-active{outline:2px solid currentColor;outline-offset:1px;}"
        ),
        Script(
            "function celerpBulkFilter(status, btn){"
            "var root=document.getElementById('bulk-attach-result');if(!root)return;"
            "var rows=root.querySelectorAll('tbody tr');"
            "for(var i=0;i<rows.length;i++){var s=rows[i].getAttribute('data-status');"
            "rows[i].style.display=(status==='all'||s===status)?'':'none';}"
            "var btns=root.querySelectorAll('.bulk-filter-btn');"
            "for(var j=0;j<btns.length;j++){btns[j].classList.remove('is-active');}"
            "if(btn){btn.classList.add('is-active');}}"
        ),
        H3(t("page.bulk_attach_images_documents"), cls="section-title"),
        Div(
            H4(t("page.file_naming_convention")),
            Table(
                Thead(Tr(Th(t("th.filename_pattern")), Th(t("th.result")))),
                Tbody(
                    Tr(Td(Code("SKU1234.jpg / .png / .webp")), Td(t("inv.hero_product_image"))),
                    Tr(Td(Code("SKU1234-img-2.jpg")), Td(t("inv.additional_product_image"))),
                    Tr(Td(Code("SKU1234-cert-grs.pdf")), Td(t("file_tag.certificates"))),
                    Tr(Td(Code("SKU1234-doc-warranty.pdf")), Td(t("file_tag.certificate_alias"))),
                    Tr(Td(Code("SKU1234-spec-datasheet.pdf")), Td(t("file_tag.spec_sheets"))),
                    Tr(Td(Code("SKU1234-safety-msds.pdf")), Td(t("file_tag.safety_docs"))),
                    Tr(Td(Code("SKU1234-360-exterior.mp4")), Td(t("file_tag.view_360"))),
                ),
                cls="data-table",
            ),
            cls="settings-card mb-md",
        ),
        Form(
            Div(
                Label(t("label.zip_archive"), cls="field-label"),
                Input(
                    type="file",
                    name="file",
                    accept=".zip,application/zip",
                    required=True,
                    cls="field-input",
                ),
                cls="field-group",
            ),
            Div(
                Label(
                    Input(type="checkbox", name="override_hero", value="1"),
                    f" {t('inv.override_hero_images')}",
                    cls="field-label",
                    style="display:flex;align-items:center;gap:6px;font-weight:normal;",
                ),
                cls="field-group",
                style="margin-bottom:8px;",
            ),
            Button(t("btn.upload_attach"), cls="btn btn--primary", type="submit"),
            hx_post="/settings/bulk-attach",
            hx_encoding="multipart/form-data",
            hx_target="#bulk-attach-result",
            hx_swap="outerHTML",
            hx_indicator="#bulk-attach-spinner",
        ),
        Span(t("settings.processing"), id="bulk-attach-spinner", cls="htmx-indicator"),
        Div(id="bulk-attach-result"),
        cls="settings-card",
    )
