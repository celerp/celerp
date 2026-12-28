# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: MIT
"""Fixed assets pages.

GET  /fixed-assets                      The register: start panel, or the asset list
GET  /fixed-assets/intake               Bill and journal lines not yet registered
GET  /fixed-assets/intake/line          What to do with one line
GET  /fixed-assets/assets/new           Add an asset by hand
GET  /fixed-assets/assets/{id}          One asset: details, figures, what holds it, sources, corrections, movements
GET  /fixed-assets/assets/{id}/correct  Correct an asset: depreciation settings, an error, or a source line
GET  /fixed-assets/assets/{id}/dispose  Dispose of an asset, in whole or part
GET  /fixed-assets/dispose?ids=         Dispose of the assets ticked on the register, each in whole
GET  /fixed-assets/assets/{id}/sell     Sell an asset through a draft invoice
GET  /fixed-assets/assets/{id}/remeasure  Revalue an asset, impair it, or reverse an impairment
GET  /fixed-assets/assets/{id}/add      Add an improvement or a replacement part to an asset
GET  /fixed-assets/assets/{id}/place-in-service  Move construction cost to the assets it built
GET  /fixed-assets/assets/{id}/move     Move an asset to a location or a custodian
GET  /fixed-assets/move?ids=            Move the assets ticked on the register
GET  /fixed-assets/assets/{id}/reclassify  Move an asset to another class
GET  /fixed-assets/assets/{id}/transfer?company=  Transfer an asset to another company the user keeps books for
GET  /fixed-assets/reviews              Impairment reviews due or overdue
GET  /fixed-assets/classes/{id}/revalue Revalue every asset in a class on one date
GET  /fixed-assets/corrections          Every correction newest first, and those waiting to be applied
GET  /fixed-assets/corrections/{id}     One correction: what it changed and posted; apply, withdraw or undo it
GET  /fixed-assets/classes/{id}/apply   Apply a class's depreciation settings to the assets on older ones
GET  /fixed-assets/reports/...          The reports, each with its print view and CSV (celerp_fixed_assets.ui_reports)
GET  /fixed-assets/import, /imports/{id}  Import an opening register and the imports made (celerp_fixed_assets.ui_imports)
GET  /fixed-assets/reconciliation?at=   The register against the ledger, account by account, with every difference
GET  /fixed-assets/opening              Opening balances at the cutover: finish, keep open or reopen them
GET  /fixed-assets/runs                 Depreciation runs: run a month, every month's run newest first
GET  /fixed-assets/runs/{month}         One month's run: its journal and the assets held out of it
GET  /fixed-assets/tax-books?regime=&year=  One tax regime's book for a tax year: categories, elections, close, reopen
GET  /fixed-assets/year-end?year=       What stands between a tax year and its close, each item noted or accepted
GET  /fixed-assets/year-end/print?year= The year end on paper, with every accepted item's reason and effect
GET  /settings/fixed-assets             Settings and asset classes

Every financial action is one form with two steps: Review shows the exact journal lines
and the assets it creates, Confirm does what was reviewed (POST /fixed-assets/op/...).
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from contextvars import ContextVar
from datetime import date
from decimal import Decimal
from urllib.parse import quote, urlencode, urlsplit

from fasthtml.common import *
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

import ui.api_client as api
from ui.security import attachment_sender
from ui.api_client import APIError
from ui.components.operation_key import FIELD as OP_KEY_FIELD, operation_key_input
from ui.components.shell import base_shell, page_header, page_title, toast_header
from ui.components.table import (EMPTY, select_all_th, breadcrumbs, bulk_toolbar, display_cell, editable_cell, empty_mark, empty_state_cta,
                                 fmt_money, pagination, party_options, row_menu, searchable_select,
                                 PARTY_PRELOAD, PARTY_SEARCH_URL)
from ui.config import get_company_id, get_role, get_token
from ui.i18n import refusal_text, t
from ui.routes.csv_import import TABLE_ACCEPT, read_tabular_source
from celerp.importers import tabular
from celerp.modules.registry import uses_module
from celerp.services.money import SIDES, money_number, money_net, to_decimal, to_float

from celerp_fixed_assets.operations import DESCRIPTIVE_FIELDS, MODULE, RESPONSIBLE
from celerp_fixed_assets.projections import OPENING_AMOUNTS
from ui.components.encode import safe_url
from ui.components.journal import posting_money

log = logging.getLogger(__name__)

# The asset fields edited in place on its page.
_EDITABLE = (*DESCRIPTIVE_FIELDS, RESPONSIBLE)

PER_PAGE = 50
MANUAL_PREFIX = "je:manual:"


# ── Shared pieces ────────────────────────────────────────────────────────────


def _error_text(e: APIError) -> str:
    return refusal_text((e.data or {}).get("detail")) or str(e.detail) or t("fixed_assets.error")


def _missing_permission(e: APIError) -> bool:
    """True when the API refused because the user's role lacks a permission."""
    from celerp.services.permissions import PERMISSIONS, missing_permission_text

    return e.status == 403 and any(e.detail == missing_permission_text(p.key) for p in PERMISSIONS)


async def _grants_permissions(request: Request) -> bool:
    """True when the user can open Users, where roles are granted permissions."""
    from celerp.services.permissions import role_has_permission

    try:
        settings = (await api.get_company(_token(request))).get("settings") or {}
    except APIError:
        return False
    return role_has_permission(settings, get_role(request), "manage_company_settings")


async def _error_box(request: Request, e: APIError):
    """A refusal, with the way to fix it when it names one (its ``href`` and ``action`` label),
    or a link to each record it names (``links``), placed where the message first names it. A
    missing permission leads to Users, where it is granted, for a user who can open Users; the
    refusal tells anyone else who to ask."""
    params = (e.data or {}).get("params") or {}
    if _missing_permission(e):
        params = ({"href": "/settings/general?tab=users", "action": "fixed_assets.action.open_users"}
                  if await _grants_permissions(request) else {})
    return _refusal_box(_error_text(e), params)


def _refusal_box(text: str, params: dict, cls: str = "flash flash--error") -> FT:
    """A refusal's text with its links and its way on (``href`` and ``action``, or ``fill``)."""
    fix = [" ", A(t(params["action"]), href=safe_url(params["href"]))] if params.get("href") and params.get("action") else []
    if params.get("fill"):
        fix += [" ", _fill_button(params["fill"])]
    return Div(*_linked(text, params.get("links") or []), *fix, cls=cls)


def _undo_refused(asset: dict, kind: str) -> tuple:
    """Why the asset's undo of ``kind`` would be refused now, said beside its button before it
    is pressed. The button stays, so the way to undo is still known when it cannot be used."""
    detail = (asset.get("undo_refused") or {}).get(kind)
    if not detail:
        return ()
    params = (detail.get("params") or {}) if isinstance(detail, dict) else {}
    return (_refusal_box(refusal_text(detail), params, "flash flash--warning"),)


def _fill_button(fill: dict) -> FT:
    """The value a refusal names as the one that works (``fill``: its form ``field``, ``value``
    and ``action`` label), one click away: it fills the field and reviews again."""
    return Button(t(fill["action"], value=fill["value"]), type="button", cls="btn btn--sm btn--secondary",
                  data_field=fill["field"], data_value=fill["value"],
                  onclick="const f = this.closest('form'); f.elements[this.dataset.field].value = this.dataset.value;"
                          " f.querySelector('[hx-post$=\"/review\"]').click();")


def _linked(text: str, links: list[dict]) -> list:
    """``text`` with each link's label made a link where the text first names it; a label the
    text does not name follows it."""
    hrefs = {link["label"]: link["href"] for link in links}
    if not hrefs:
        return [text]
    labels = "|".join(re.escape(label) for label in sorted(hrefs, key=len, reverse=True))
    out, seen = [], set()
    for piece in re.split(rf"(?<!\w)({labels})(?!\w)", text):
        if piece in hrefs and piece not in seen:
            seen.add(piece)
            out.append(A(piece, href=safe_url(hrefs[piece])))
        elif piece:
            out.append(piece)
    for label in hrefs:
        if label not in seen:
            out += [" ", A(label, href=safe_url(hrefs[label]))]
    return out


# Set from the setup each page reads: the member's role does not read amounts, so an amount
# the API withheld reads as hidden, not as nil.
_amounts_hidden: ContextVar[bool] = ContextVar("fixed_assets_amounts_hidden", default=False)
# Every request a module page sends carries the company the page was opened in, so a write
# sent after the session switched company in another tab is refused, never saved in the other
# company. Set per request from that header, or for a plain form (which sends no page headers)
# from its address: the page's company and where the page is.
_PAGE_COMPANY = "X-Celerp-Page-Company"
_PAGE_COMPANY_QUERY = "page_company"
_switched: ContextVar[tuple[str, str] | None] = ContextVar("fixed_assets_switched", default=None)


def _token(request: Request) -> str | None:
    """The session's token, noting whether the page that sent the request was opened in
    another company than the session is in now."""
    page = request.headers.get(_PAGE_COMPANY) or request.query_params.get(_PAGE_COMPANY_QUERY)
    now = get_company_id(request)
    if page and now and page != now:
        here = urlsplit(request.headers.get("HX-Current-URL") or request.headers.get("Referer") or "")
        _switched.set((page, here.path + (f"?{here.query}" if here.query else "")))
    else:
        _switched.set(None)
    return get_token(request)


def _page_company_action(request: Request, action: str) -> str:
    """A plain form's address, carrying the company its page was opened in."""
    company = get_company_id(request)
    return f"{action}?{urlencode({_PAGE_COMPANY_QUERY: company})}" if company else action


async def _refuse_if_switched(token: str) -> None:
    """Refuse a write (nothing saved) when the session switched company in another tab after
    the page was opened."""
    if switched := _switched.get():
        raise await _switched_refusal(token, *switched)


async def _send(token: str, method: str, path: str, body: dict) -> dict:
    """A write to the module's API, refused when the session switched company since the page opened."""
    await _refuse_if_switched(token)
    return await api.fixed_assets_send(token, method, path, body)


async def _send_form(token: str, method: str, path: str, data: dict, files: dict | None = None) -> dict:
    """A form write (with files when given) to the module's API, refused like :func:`_send`."""
    await _refuse_if_switched(token)
    return await api.fixed_assets_form(token, method, path, data, files=files)


async def _switched_refusal(token: str, page_id: str, back: str) -> APIError:
    """Which company the page was opened in, which one the session is in now, and the way back."""
    mine = (await api.my_companies(token)).get("items") or []
    now = next((c["company_name"] for c in mine if c.get("is_current")), "")
    page = next((c["company_name"] for c in mine if c["company_id"] == page_id), None)
    if page is None:
        message = t("fixed_assets.switched_company_gone", now=now)
        return APIError(409, message, {"message": message, "params": {}})
    switch = t("fixed_assets.switch_to", company=page)
    message = t("fixed_assets.switched_company", page=page, now=now, switch=switch)
    href = f"/switch-company/{quote(page_id)}?{urlencode({'next': back or '/fixed-assets'})}"
    return APIError(409, message, {"message": message, "params": {"links": [{"label": switch, "href": href}]}})


def _left_use_notice(asset: dict) -> FT | str:
    """An asset no longer in use says so, and the way back, above any form opened on it."""
    left = asset.get("left_use")
    if not left:
        return ""
    return Div(*_linked(refusal_text(left), left["params"]["links"]), cls="flash flash--warning", id="fa-left-use")


def _money(value, currency: str | None) -> FT | str:
    if value in (None, ""):
        return Span(t("fixed_assets.amount_hidden"), cls="cell-empty") if _amounts_hidden.get() else empty_mark()
    return fmt_money(value, currency)


def _known(value) -> Decimal | None:
    """An amount, or None when it is hidden or not worked out."""
    return None if value in (None, "") else to_decimal(value)


def _signed_row(value, currency: str | None, up: str, down: str, either: str) -> tuple[str, FT]:
    """An amount that can go either way, named by the way it went (``up`` or ``down``) at its
    size, so a loss reads as a loss, never as a minus. Unknown (hidden or not yet worked out)
    or nil, it is named ``either``."""
    amount = _known(value) or Decimal(0)
    key = up if amount > 0 else down if amount < 0 else either
    return t(key), _money_td(abs(amount) if amount else value, currency)


def _result_row(value, currency: str | None) -> tuple[str, FT]:
    """A disposal's result named as the gain or the loss it is."""
    return _signed_row(value, currency, "fixed_assets.gain", "fixed_assets.loss", "fixed_assets.gain_or_loss")


def _text(value) -> str:
    return EMPTY if value in (None, "") else str(value)


def _money_td(value, currency, **attrs):
    """A money cell, right-aligned on screen and on paper alike."""
    return Td(_money(value, currency), cls="cell--number", **attrs)


def _posting_td(value, currency):
    """One side of a journal line: blank when that side is unused, in every currency (a JPY
    zero reads "0" and a BHD one "0.000", so the value is tested, never its text)."""
    if value in (None, ""):
        return _money_td(value, currency)
    return Td(posting_money(value, currency), cls="cell--number")


def _money_th(label: str, **attrs):
    return Th(label, cls="cell--number", **attrs)


def _detail_table(rows: list[tuple[str, object]]) -> FT:
    """A label and value table; a value given as its own cell (money) keeps that cell."""
    return Table(Tbody(*[Tr(Th(label, scope="row"), value if getattr(value, "tag", None) == "td" else Td(value))
                         for label, value in rows]), cls="data-table detail-table")


def _subhead(text) -> FT:
    """A heading inside a card or review, under its section title."""
    return H4(text, cls="form-subtitle")


def _more_menu(*items: FT) -> FT:
    """Actions used now and then, behind one More button so the everyday ones stand out; Esc closes it."""
    return Details(Summary(t("fixed_assets.more"), cls="btn btn--secondary"), Div(*items, cls="actions-menu-list"),
                   cls="actions-menu",
                   onkeydown="if(event.key==='Escape'){this.open=false;this.querySelector('summary').focus();}")


def _month_input(name: str, value="", **attrs) -> FT:
    """A month typed as YYYY-MM, the same in every browser; the server checks it."""
    return _input(name, value, placeholder="YYYY-MM", **attrs)


def _postable(chart: list[dict]) -> list[dict]:
    """Accounts a journal line can post to: active, with no accounts under them."""
    parents = {a.get("parent_code") for a in chart}
    return [a for a in chart if a.get("is_active", True) and a["code"] not in parents]


def _picker(name: str, options: list[tuple[str, str]], value: str = "", *, label: str,
            empty: str = "fixed_assets.choose") -> FT:
    """A searchable choice from a list the company can grow past ten (rule i): classes,
    accounts, places, people, lines. `empty` labels no choice, which stays pickable."""
    return searchable_select(name, [("", t(empty)), *options], value=value, placeholder=t(empty), aria_label=label)


def _account_options(chart: list[dict], keep: str = "") -> list[tuple[str, str]]:
    """The accounts a journal line can post to (a header or inactive account is no choice
    for a posting, and is refused at Review by name), and ``keep``, the value a field holds
    now, so it shows as it is."""
    postable = {a["code"] for a in _postable(chart)}
    return [(a["code"], f"{a['code']} {a['name']}") for a in chart if a["code"] in postable or a["code"] == keep]


# A form whose fields stand one above another, each label clear of the field above it.
_STACK = "flex-col gap-md"


def _field(label: str, control: FT, hint: str | None = None, **attrs) -> FT:
    return Div(Label(label, cls="form-label"), control, *( [P(hint, cls="form-hint")] if hint else []),
               cls="form-group", **attrs)


def _input(name: str, value="", type_: str = "text", **attrs) -> FT:
    return Input(type=type_, name=name, value="" if value is None else str(value), cls="form-input",
                 onkeydown="if(event.key==='Escape'){this.blur();}", **attrs)


async def _context(token: str) -> tuple[dict, str]:
    """The fixed assets setup and the company currency."""
    setup = await api.fixed_assets_get(token, "/setup")
    _amounts_hidden.set(not setup["money_shown"])
    from celerp.services.money import books_currency

    currency = ""
    try:
        currency = books_currency(await api.get_company(token))
    except APIError:
        pass
    return setup, currency


def _acts(content) -> bool:
    """Whether the page is an operation form (one with its #fa-preview), which a read-only page
    hides. A record page that only carries forms inside its cards still has its records to read."""
    def preview(c) -> bool:
        return isinstance(c, FT) and c.attrs.get("id") == "fa-preview"

    return any(_acts(c) if isinstance(c, (list, tuple)) else
               preview(c) or isinstance(c, FT) and any(map(preview, c.children)) for c in content)


async def _page(request: Request, *content, title_key: str, nav: str = "fixed_assets"):
    """A module page. While the company has the module turned off its records stay readable
    here, read-only, under a banner that says so."""
    settings = {}
    if token := _token(request):
        try:
            settings = (await api.get_company(token)).get("settings") or {}
        except APIError:
            settings = {}
    if not uses_module(settings, MODULE):
        from ui.routes.modules_page import turn_on_action

        back = str(request.url.replace(scheme="", netloc=""))
        if _acts(content):
            # Its actions are hidden, so the page says where they went and offers the way on there.
            way_on = ""
            hidden = (turn_on_action(get_role(request), settings, MODULE, t("fixed_assets.turn_on_to_act"),
                                     t("fixed_assets.ask_admin_to_act"), back, primary=True),)
        else:
            way_on = turn_on_action(get_role(request), settings, MODULE, t("fixed_assets.turn_on_records"),
                                    t("fixed_assets.ask_admin_records"), back)
            hidden = ()
        content = (Div(t("fixed_assets.records_read_only"), way_on, cls="flash flash--warning", id="fa-read-only"),
                   Div(*content, cls="records-read-only"), *hidden)
    if _amounts_hidden.get():
        content = (Div(t("fixed_assets.amounts_hidden"), cls="flash flash--info", id="fa-amounts-hidden"), *content)
    if company := get_company_id(request):
        content = (Div(*content, hx_headers=json.dumps({_PAGE_COMPANY: company}), style="display: contents"),)
    return await base_shell(*content, title=page_title(title_key), nav_active=nav, request=request,
                            company_settings=settings)


async def _refused(request: Request, e: APIError, title_key: str):
    """A page the API refused, under the module's breadcrumb, saying why with the way on. A
    record that is not there leads back to the register. A page waiting on the first managed
    period offers its confirmation in place, and comes back here once confirmed."""
    if e.status == 401:
        return RedirectResponse("/login", status_code=302)
    crumbs = breadcrumbs([(t("fixed_assets.title"), "/fixed-assets"),
                          *([(t(title_key), None)] if title_key != "fixed_assets.title" else [])])
    if e.status == 404:
        body = empty_state_cta(_error_text(e), t("fixed_assets.view_all"), "/fixed-assets")
    else:
        body = await _error_box(request, e)
    if (e.data or {}).get("message_key") == "fixed_assets.not_managed":
        try:
            first = (await api.fixed_assets_get(_token(request), "/setup")).get("first_period")
        except APIError:
            first = None
        if first:
            body = _first_period_card(first, back=request.url.path + (f"?{request.url.query}" if request.url.query else ""))
    return await _page(request, crumbs, page_header(t(title_key)), body, title_key=title_key)


# ── Review and confirm ───────────────────────────────────────────────────────


def _placement(result: dict, key: str) -> str:
    """What a move or its undo does to the asset's location or custodian: a move leaves a field it is not
    given unchanged; an undo names where the asset is and where it goes back to, "no location"
    when it had none."""
    to = (result.get(key) or {}).get("name")
    if "moved_from" not in result:
        return _text(to) if result.get(key) else t("fixed_assets.unchanged")
    now = (result["moved_from"].get(key) or {}).get("name")
    if now == to:
        return t("fixed_assets.unchanged")
    none = t(f"fixed_assets.no_{key}")
    return t("fixed_assets.back_to", now=now or none[:1].upper() + none[1:], was=to or none)


def _said(value, currency: str | None) -> str:
    """An amount inside a sentence: the money, or the hidden mark's word."""
    return t("fixed_assets.amount_hidden") if value in (None, "") else fmt_money(value, currency)


def _sale_effect(action: str, result: dict, currency: str) -> str | None:
    """What Confirm does on a review of a sale's next step, which posts no journal of its own."""
    number = result.get("number")
    if action == "sale-reissue":
        return t("fixed_assets.effect.sale_reissue", number=number, price=_said(result.get("price"), currency),
                 buyer=_text(result.get("contact_name")), date=result["date"])
    if action == "sale-cancel":
        return (t("fixed_assets.effect.sale_cancel_voids", number=number, invoice=result["voids"])
                if result.get("voids") else t("fixed_assets.effect.sale_cancel", number=number))
    if action == "sale-credit" and "kind" in result:
        return t(f"fixed_assets.effect.sale_credit.{result['kind']}", number=number, invoice=result["invoice"],
                 amount=_said(result.get("amount"), result.get("currency") or currency))
    return None


def _preview(action: str, result: dict, currency: str) -> FT:
    """What an operation will do: the assets it creates or changes, and every journal line."""
    parts: list[FT] = []
    if effect := _sale_effect(action, result, currency):
        parts.append(P(effect, cls="settings-hint", id="fa-effect"))
    assets = result.get("assets") or []
    if "missing" in result:
        parts += _class_revaluation_preview(result, currency)
    elif assets:
        # Operations that post nothing (a move) carry no amounts, so they get no amount column.
        priced = any("cost" in a or "accumulated_depreciation" in a for a in assets)
        rows = [Tr(Td(a.get("number") or EMPTY), Td(_text(a.get("name"))),
                   *([_money_td(a.get("cost", a.get("accumulated_depreciation")), currency)] if priced else []))
                for a in assets]
        parts.append(Table(Thead(Tr(Th(t("fixed_assets.number")), Th(t("fixed_assets.name")),
                                    *([_money_th(t("fixed_assets.amount"))] if priced else []))),
                           Tbody(*rows), cls="data-table"))
    if registers := result.get("registers"):
        parts.append(_detail_table([(t("fixed_assets.class"), registers["class"]),
                                    (t("fixed_assets.available_date"), registers["available_date"]),
                                    *[(t(f"fixed_assets.{k}"), _money_td(registers[k], currency))
                                      for k in OPENING_AMOUNTS if k in registers],
                                    *_policy_rows(registers["policy"])]))
    if result.get("classification"):
        parts += _correction_preview(result, currency)
    if result.get("open_draft"):
        parts.append(P(t("fixed_assets.credit_open_draft", number=result["open_draft"]), cls="flash flash--info"))
    if "gain_or_loss" in result:
        # A percent disposed of applies to every asset it names.
        shares = {a.get("share") for a in assets}
        part = _part(shares.pop()) if len(shares) == 1 else None
        parts.append(_detail_table([*([(t("fixed_assets.buyer"), result["contact_name"])] if "contact_name" in result else []),
                                    *([(t("fixed_assets.percent_disposed"), part)] if part else []),
                                    _depreciation_row("fixed_assets.depreciation", result["depreciation"], currency),
                                    *[(t(f"fixed_assets.leaving.{k}"), _money_td(result[k], currency))
                                      for k in OPENING_AMOUNTS
                                      if k == "cost" or _known(result[k]) != 0],
                                    (t("fixed_assets.carrying_amount"), _money_td(result["carrying_amount"], currency)),
                                    _result_row(result["gain_or_loss"], currency)]))
    if "new_carrying_amount" in result:
        parts.append(_remeasure_figures(result, currency))
    if "remainder" in result:
        parts.append(_detail_table([(t(f"fixed_assets.construction.{k}"), _money_td(result[k], currency))
                                    for k in ("balance", "remainder")]))
    if result.get("kind") in ("improvement", "replacement"):
        parts.append(_addition_figures(result, currency))
    if "custodian" in result:
        parts.append(_detail_table([(t("fixed_assets.date"), _text(result.get("date"))),
                                    *[(t(f"fixed_assets.{key}"), _placement(result, key))
                                      for key in ("location", "custodian")]]))
    if "old_account" in result:
        parts.append(_detail_table([(t("fixed_assets.date"), _text(result["date"])),
                                    (t("fixed_assets.old_account"), result["old_account"]),
                                    (t("fixed_assets.new_account"), result["new_account"])]))
    if "to_class" in result:
        parts.append(_detail_table([(t("fixed_assets.date"), _text(result["date"])),
                                    (t("fixed_assets.from_class"), result["from_class"]),
                                    (t("fixed_assets.to_class"), result["to_class"]),
                                    (t("fixed_assets.catch_up"), _money_td(result["depreciation"], currency))]))
    journals = result.get("journals") or []
    if "their_number" in result:
        parts.append(_transfer_figures(result, currency))
        parts += [_subhead(t("fixed_assets.transfer_here")), _lines_table(journals[0].get("lines") or [], currency),
                  _subhead(t("fixed_assets.transfer_there", company=result["company"])),
                  _lines_table(journals[1].get("lines") or [], result.get("their_currency") or currency)]
    else:
        parts += [_lines_table(je.get("lines") or [], currency) for je in journals]
    months = result.get("months") or []
    if len(months) > 1:
        # A review of several months opens with what it adds up to, and can be confirmed from there.
        assets = {a["asset_id"] for m in months for a in m["assets"]}
        parts += [_detail_table([
            (t("fixed_assets.run_months_covered"),
             t("fixed_assets.months_covered", first=months[0]["month"], last=months[-1]["month"])),
            (t("fixed_assets.asset_count"), str(len(assets))),
            (t("label.total"), _money_td(result.get("total"), currency))])]
        if not result.get("errors"):
            parts.append(_step(action, "confirm", t("fixed_assets.confirm"), "btn btn--primary", "closest #fa-preview"))
    for month in months:
        parts.append(_subhead(f"{month['month']}: {_money(month['total'], currency)}"))
        parts.append(_lines_table(month["lines"], currency) if month["lines"]
                     else P(t("fixed_assets.month_posts_nothing"), cls="form-hint"))
        if month["assets"]:
            parts.append(_run_assets_table(month["assets"], currency))
        if month["exceptions"]:
            parts.append(_held_table(month["exceptions"], currency))
    if result.get("empty"):
        parts.append(P(t("fixed_assets.nothing_to_depreciate"), cls="form-hint"))
    elif not journals and not months:
        parts.append(P(t("fixed_assets.posts_nothing"), cls="form-hint"))
    # Rows an import would refuse: each named, and nothing to confirm until they are fixed.
    errors = result.get("errors") or []
    if errors:
        parts.append(Div(*[P(f"{t('import.col_row')} {e['row']}: {e['message']}") for e in errors],
                         cls="flash flash--error"))
    return Div(H3(t("fixed_assets.review_title"), cls="section-title"), *parts,
               Input(type="hidden", name="fingerprint", value=result.get("fingerprint", "")),
               _step(action, "confirm", t("fixed_assets.confirm"), "btn btn--primary", "closest #fa-preview")
               if not errors else "",
               cls="detail-card section-card", id="fa-preview")


def _correction_preview(result: dict, currency: str) -> list[FT]:
    """How a correction is classified, when it takes effect or posts, what it restates in
    earlier years, the corrective movements, and the corrected charge ahead."""
    classification = result["classification"]
    when = (t("fixed_assets.effective_from", date=result["effective_date"]) if result.get("effective_date")
            else t("fixed_assets.posts_on", date=_text(result.get("posting_date"))))
    parts: list[FT] = [P(Strong(t(f"fixed_assets.classification.{classification}")), " ", when)]
    if classification != result.get("default_classification"):
        parts.append(P(t("fixed_assets.override_note", reason=_text(result.get("override_reason"))),
                       cls="form-hint"))
    if result.get("prior_years"):
        hint = (t("fixed_assets.prior_to_pl", reason=_text(result.get("immaterial_reason")))
                if result.get("treatment") == "profit_and_loss" else t("fixed_assets.prior_to_equity"))
        parts += [_subhead(t("fixed_assets.prior_years_title")), P(hint, cls="form-hint"), _restated_table(
            result["prior_years"], currency)]
    if result.get("movements"):
        parts += [_subhead(t("fixed_assets.movements")), Table(
            Thead(Tr(Th(t("fixed_assets.movement")), Th(t("fixed_assets.effective_date")),
                     Th(t("fixed_assets.posting_date")))),
            Tbody(*[Tr(Td(t(f"fixed_assets.movement.{m['operation']}")), Td(_text(m.get("effective_date"))),
                       Td(_text(m.get("posting_date")))) for m in result["movements"]]), cls="data-table")]
    if result.get("corrected"):
        # A replaced source: the movements that stay as they posted, and the ones it rewrites.
        parts += [_subhead(t("fixed_assets.kept_title")), Table(
            Thead(Tr(Th(t("fixed_assets.movement")), Th(t("fixed_assets.effective_date")),
                     Th(t("fixed_assets.posting_date")))),
            Tbody(*[Tr(Td(t(f"fixed_assets.movement.{m['operation']}")), Td(_text(m.get("effective_date"))),
                       Td(_text(m.get("posting_date")))) for m in sorted(
                result.get("kept") or [], key=lambda m: m["effective_date"], reverse=True)]), cls="data-table"),
            _subhead(t("fixed_assets.corrected_title")), Table(
            Thead(Tr(Th(t("fixed_assets.effective_date")), Th(t("fixed_assets.posting_date")),
                     _money_th(t("fixed_assets.cost")))),
            Tbody(*[Tr(Td(_text(m.get("effective_date"))), Td(_text(m.get("posting_date"))),
                       _money_td(m.get("cost"), currency)) for m in result["corrected"]]), cls="data-table")]
    if result.get("future"):
        parts += [_subhead(t("fixed_assets.future_title")), Table(
            Thead(Tr(Th(t("fixed_assets.month")), _money_th(t("fixed_assets.amount")))),
            Tbody(*[Tr(Td(f["month"]), _money_td(f["amount"], currency)) for f in result["future"]]),
            cls="data-table")]
    return parts


_REMEASURED = ("depreciation", "carrying_amount", "measured", "new_carrying_amount", "surplus", "profit_or_loss")


def _remeasure_figures(result: dict, currency: str) -> FT:
    """Depreciation brought up to the date, the carrying amount before and after, and where
    the difference goes; a reversal also shows the limit it stops at."""
    keys = _REMEASURED + tuple(k for k in ("reversal", "limit") if k in result)
    signed = {"surplus": ("fixed_assets.remeasure.surplus", "fixed_assets.remeasure.surplus_used"),
              "profit_or_loss": ("fixed_assets.remeasure.gain", "fixed_assets.remeasure.loss")}
    return _detail_table([_depreciation_row(f"fixed_assets.remeasure.{k}", result[k], currency) if k == "depreciation"
                          else _signed_row(result[k], currency, *signed[k], f"fixed_assets.remeasure.{k}")
                          if k in signed else (t(f"fixed_assets.remeasure.{k}"), _money_td(result[k], currency))
                          for k in keys])


def _depreciation_row(label_key: str, value, currency: str) -> tuple[str, FT]:
    """Depreciation an operation brings up to its date. Below zero it is depreciation the runs after
    the date had charged, taken back, so it reads as that and as a positive amount."""
    if (_known(value) or 0) < 0:
        return t("fixed_assets.depreciation_taken_back"), _money_td(-_known(value), currency)
    return t(label_key), _money_td(value, currency)


def _class_revaluation_preview(result: dict, currency: str) -> list[FT]:
    """Each asset before and after, the class totals, and any asset still without a fair value."""
    parts: list[FT] = []
    if result["missing"]:
        parts.append(Div(t("fixed_assets.revalue_class_missing", numbers=", ".join(result["missing"])),
                         cls="flash flash--warning"))
    keys = ("carrying_amount", "measured", "surplus", "profit_or_loss")
    rows = [Tr(Td(a["number"]), Td(_text(a.get("name"))), *[_money_td(a[k], currency) for k in keys])
            for a in result["assets"]]
    totals = result["totals"]
    rows.append(Tr(Td(Strong(t("label.total"))), Td(""),
                   *[_money_td(totals[k], currency) for k in ("carrying_amount", "fair_value", "surplus",
                                                              "profit_or_loss")]))
    parts.append(Table(Thead(Tr(Th(t("fixed_assets.number")), Th(t("fixed_assets.name")),
                                *[_money_th(t(f"fixed_assets.remeasure.{k}")) for k in keys])),
                       Tbody(*rows), cls="data-table"))
    return parts


def _transfer_figures(result: dict, currency: str) -> FT:
    """The other company, the asset it gets, and the price on each side."""
    their = result.get("their_currency") or currency
    rows = [(t("fixed_assets.transfer_company"), result["company"]),
            (t("fixed_assets.transfer_their_asset"), f"{result['their_number']} ({result['their_class']})"),
            (t("fixed_assets.transfer_price"), _money_td(result["price"], currency))]
    if result.get("rate"):
        rows.append((t("fixed_assets.exchange_rate"), result["rate"]))
    rows.append((t("fixed_assets.transfer_their_cost"), _money_td(result["their_cost"], their)))
    return _detail_table(rows)


def _addition_figures(result: dict, currency: str) -> FT:
    """What is added, over what life, and for a replacement the part that leaves the books."""
    rows = [(t("fixed_assets.add_kind"), t(f"fixed_assets.add_kind.{result['kind']}")),
            (t("fixed_assets.date"), _text(result.get("date"))),
            (t("fixed_assets.amount"), _money_td(result.get("amount"), currency)),
            (t("fixed_assets.life_months"),
             _text(result.get("life_months")) if result.get("life_months") else t("fixed_assets.keep_end_date"))]
    if result["kind"] == "replacement":
        rows.insert(1, (t("fixed_assets.new_part"), f"{result['number_of_part']} {result['name']}"))
        gone = result["replaced"]
        rows += [(t("fixed_assets.replaced_part"), f"{gone['number']} {gone.get('name') or ''}".strip())]
        rows += [*[(t(f"fixed_assets.replaced.{k}"), _money_td(gone[k], currency)) for k in ("cost", "carrying_amount")],
                 _result_row(gone["gain_or_loss"], currency)]
    return _detail_table(rows)


def _restated_table(years: list[dict], currency: str) -> FT:
    return Table(Thead(Tr(Th(t("fixed_assets.year")), _money_th(t("fixed_assets.reported")),
                          _money_th(t("fixed_assets.restated")))),
                 Tbody(*[Tr(Td(str(y["year"])), _money_td(y["reported"], currency), _money_td(y["restated"], currency))
                         for y in years]), cls="data-table")


def _lines_table(lines: list[dict], currency: str) -> FT:
    rows = [Tr(Td(ln.get("label") or ln["account"]), *(_posting_td(ln.get(side), currency) for side in SIDES))
            for ln in lines]
    return Table(Thead(Tr(Th(t("fixed_assets.account")), _money_th(t("fixed_assets.debit")),
                          _money_th(t("fixed_assets.credit")))), Tbody(*rows), cls="data-table")


def _held_table(held: list[dict], currency: str) -> FT:
    """Assets held out of a run, what they would have posted, and what clears them."""
    rows = [Tr(Td(A(h["number"], href=f"/fixed-assets/assets/{h['asset_id']}")), Td(_text(h.get("name"))),
               _money_td(h.get("amount"), currency),
               Td(t(f"fixed_assets.action.{h['action']}"))) for h in held]
    return Table(Thead(Tr(Th(t("fixed_assets.held_asset")), Th(t("fixed_assets.name")), _money_th(t("fixed_assets.held_amount")),
                          Th(t("fixed_assets.held_action")))), Tbody(*rows), cls="data-table")


def _run_assets_table(assets: list[dict], currency: str) -> FT:
    """A run month asset by asset: the months each figure covers, months caught up from earlier included."""
    rows = [Tr(Td(A(a["number"], href=f"/fixed-assets/assets/{a['asset_id']}")), Td(_text(a.get("name"))),
               Td(", ".join(a["months"])), _money_td(a["amount"], currency)) for a in assets]
    return Table(Thead(Tr(Th(t("fixed_assets.held_asset")), Th(t("fixed_assets.name")),
                          Th(t("fixed_assets.run_months_covered")), _money_th(t("fixed_assets.amount")))),
                 Tbody(*rows), cls="data-table")


def _op_form(action: str, *fields: FT, review_label: str | None = None, actions: tuple = ()) -> FT:
    """A two-step operation form: Review fills the form's own #fa-preview, Confirm (inside it)
    does it. Targets are relative, so a page can carry several of these forms. ``actions`` sit
    beside Review. Each answer is brought into view, since it lands below the fields."""
    return Form(*fields, operation_key_input(),
                _step(action, "review", review_label or t("fixed_assets.review"), "btn btn--primary",
                      "next #fa-preview", *actions),
                Div(id="fa-preview"),
                hx_on__after_settle="this.querySelector('#fa-preview')?.scrollIntoView({block: 'nearest'});",
                onsubmit="return false;", cls=f"settings-card {_STACK}")


def _titled(asset: dict) -> str:
    """An asset as an action page's title names it: its number and its name."""
    return " ".join(filter(None, (asset["number"], asset.get("name"))))


def _step(action: str, step: str, label: str, cls: str, target: str, *actions: FT) -> FT:
    """The button for one step of an operation (review or confirm) with ``actions`` beside it.
    While its request runs the button is disabled and the step is named beside it, so a slow
    answer is not taken for no answer."""
    return Div(Button(label, type="button", cls=cls, hx_post=f"/fixed-assets/op/{action}/{step}",
                      hx_include="closest form", hx_target=target, hx_swap="outerHTML",
                      hx_disabled_elt="this", hx_indicator="closest .form-actions"),
               *actions, Span(t(f"fixed_assets.working.{step}"), cls="htmx-indicator form-hint"),
               cls="form-actions")


def _amount(form, name: str):
    value = str(form.get(name, "")).strip()
    return value or None


def _register_body(form) -> dict:
    mode = str(form.get("mode") or "separate")
    body = {"source": str(form.get("source") or ""), "mode": mode}
    if mode in ("expense", "maintenance"):
        body["expense_account"] = str(form.get("expense_account") or "")
        if mode == "maintenance":
            body["asset_id"] = str(form.get("asset_id") or "")
    else:
        body.update(class_id=str(form.get("class_id") or ""), name=str(form.get("name") or ""),
                    available_date=str(form.get("available_date") or ""))
    return body


def _link_body(form) -> dict:
    allocations = [{"asset_id": key.removeprefix("share:"), "amount": str(value).strip()}
                   for key, value in form.multi_items() if key.startswith("share:") and str(value).strip()]
    return {"source": str(form.get("source") or ""), "allocations": allocations}


def _asset_body(form) -> dict:
    body = {"kind": str(form.get("kind") or ""), "name": str(form.get("name") or ""),
            "class_id": str(form.get("class_id") or "")}
    if body["kind"] != "physical":
        body.update(available_date=str(form.get("available_date") or ""), cost=_amount(form, "cost"))
    if body["kind"] == "opening":
        body.update(accumulated_depreciation=_amount(form, "accumulated_depreciation") or "0",
                    accumulated_impairment=_amount(form, "accumulated_impairment") or "0")
    if body["kind"] == "contributed":
        body["credit_account"] = str(form.get("credit_account") or "")
    return body


def _financials_body(form) -> dict:
    return {k: v for k, v in _asset_body(form).items() if k != "name"}


def _q(form, name: str) -> str:
    return quote(str(form.get(name) or ""), safe=":")


def _month_start(form, name: str) -> str | None:
    month = str(form.get(name) or "").strip()
    return f"{month}-01" if month else None


def _settings_changes(form) -> dict:
    """The depreciation settings the user changed: each field against the value it showed."""
    changes: dict = {}
    for name in ("method", "life_months", "residual_percent", "convention"):
        value = str(form.get(name) or "").strip()
        if name in form and value != str(form.get(f"was:{name}") or ""):
            changes[name] = int(value) if name == "life_months" and value.isdigit() else (value or None)
    method = str(form.get("method") or form.get("was:method") or "")
    was = json.loads(str(form.get("was:params") or "{}"))
    prefix = f"params:{method}:"
    params = {k.removeprefix(prefix): str(v).strip() for k, v in form.multi_items()
              if k.startswith(prefix) and not k.endswith(":flag") and str(v).strip()}
    for flag in [k for k, _ in form.multi_items() if k.startswith(prefix) and k.endswith(":flag")]:
        name = flag.removeprefix(prefix).removesuffix(":flag")
        if str(form.get(f"{prefix}{name}") or "") == "true":
            params[name] = True
        elif was.get(name) is True:
            params[name] = False
        else:
            params.pop(name, None)
    if params != was or "method" in changes:
        changes["params"] = params
    return changes


def _correct_body(form) -> dict:
    """A correction from the Correct form: the one thing changed and how its effect posts."""
    field = str(form.get("field") or "")
    if field == "settings":
        changes = _settings_changes(form)
    elif field == "opening_values":
        changes = {field: {k: str(form.get(k)).strip() for k in OPENING_AMOUNTS
                           if str(form.get(k) or "").strip()}}
    elif field == "maintenance":
        changes = {field: {"expense_account": str(form.get("expense_account") or "")}}
    elif field == "replace_source":
        changes = {field: {"old": str(form.get("old") or ""), "new": str(form.get("new") or "")}}
    elif field in ("link_source", "release_source"):
        changes = {field: {"source": str(form.get("source") or "")}}
    else:
        changes = {field: str(form.get(field) or "").strip()} if field else {}
    body = {"changes": changes, "classification": str(form.get("classification") or "") or None,
            "override_reason": str(form.get("override_reason") or "").strip() or None,
            "effective_date": _month_start(form, "effective_month"),
            "posting_date": str(form.get("posting_date") or "") or None,
            "prior_years": str(form.get("prior_years") or "") or None,
            "immaterial_reason": str(form.get("immaterial_reason") or "").strip() or None}
    return {k: v for k, v in body.items() if v is not None}


def _dispose_body(form) -> dict:
    """A disposal from the Dispose form: when, why, and for one asset what share of it."""
    body = {"date": str(form.get("date") or ""), "reason": str(form.get("reason") or ""),
            "note": str(form.get("note") or "").strip() or None,
            "percent": _amount(form, "percent"), "quantity": _amount(form, "quantity")}
    ids = form.getlist("asset_ids")
    if ids:
        body["asset_ids"] = [str(i) for i in ids]
    return {k: v for k, v in body.items() if v is not None}


def _sell_body(form) -> dict:
    return {"date": str(form.get("date") or ""), "price": _amount(form, "price"),
            "contact_id": str(form.get("contact_id") or "")}


def _sale_credit_body(form) -> dict:
    body = {"kind": str(form.get("kind") or ""), "date": str(form.get("date") or ""),
            "amount": _amount(form, "amount")}
    return {k: v for k, v in body.items() if v is not None}


def _remeasure_body(form) -> dict:
    body = {"date": str(form.get("date") or ""), "fair_value": _amount(form, "fair_value"),
            "recoverable_amount": _amount(form, "recoverable_amount"),
            "basis": str(form.get("basis") or "").strip() or None}
    return {k: v for k, v in body.items() if v is not None}


def _class_revalue_body(form) -> dict:
    """One row per asset given a fair value, with its own basis or the one shared by all."""
    shared = str(form.get("basis") or "").strip()
    rows = []
    for key, value in form.multi_items():
        if key.startswith("fair_value:") and str(value).strip():
            asset_id = key.removeprefix("fair_value:")
            rows.append({"asset_id": asset_id, "fair_value": str(value).strip(),
                         "basis": str(form.get(f"basis:{asset_id}") or "").strip() or shared or None})
    return {"date": str(form.get("date") or ""), "rows": rows}


def _add_body(form) -> dict:
    """An addition: what pays for it, and for a replacement part its name, life and the part it replaces."""
    kind = str(form.get("kind") or "")
    body = {"kind": kind, "date": str(form.get("date") or "") or None,
            "source": str(form.get("source") or "") or None, "life_months": _amount(form, "life_months")}
    if not body["source"]:
        body.update(amount=_amount(form, "amount"), credit_account=str(form.get("credit_account") or "") or None)
    if kind == "replacement":
        body["name"] = str(form.get("name") or "").strip()
        part = str(form.get("replaced") or "")
        body["replaced"] = {"asset_id": part} if part else {"estimate": _amount(form, "estimate")}
    return {k: v for k, v in body.items() if v is not None}


def _place_body(form) -> dict:
    """The allocation rows given a name or an amount; empty rows are left out."""
    rows: dict[str, dict] = {}
    for key, value in form.multi_items():
        if key.startswith("row:") and str(value).strip():
            _, n, name = key.split(":", 2)
            rows.setdefault(n, {})[name] = str(value).strip()
    allocations = [r for _, r in sorted(rows.items(), key=lambda kv: int(kv[0])) if r.get("name") or r.get("amount")]
    return {"date": str(form.get("date") or ""), "allocations": allocations}


def _move_body(form) -> dict:
    """Where the assets go: a location, a member of the company, or a person who is not a user."""
    member, name = str(form.get("custodian_user") or ""), str(form.get("custodian_name") or "").strip()
    body = {"date": str(form.get("date") or ""), "location_id": str(form.get("location_id") or "") or None,
            "custodian": {"user_id": member} if member else {"name": name} if name else None}
    ids = form.getlist("asset_ids")
    if ids:
        body["asset_ids"] = [str(i) for i in ids]
    return {k: v for k, v in body.items() if v is not None}


def _reclassify_body(form) -> dict:
    return {"date": str(form.get("date") or ""), "class_id": str(form.get("class_id") or "")}


def _transfer_body(form) -> dict:
    body = {"date": str(form.get("date") or ""), "target_company_id": str(form.get("target_company_id") or ""),
            "price": _amount(form, "price"), "rate": _amount(form, "rate"),
            "class_id": str(form.get("class_id") or ""),
            "receivable_account": str(form.get("receivable_account") or ""),
            "payable_account": str(form.get("payable_account") or "")}
    return {k: v for k, v in body.items() if v is not None}


def _import_rows_body(form) -> dict:
    """Fix and import rows: each ticked row with its values as the form now holds them."""
    rows = []
    for n in (int(v) for v in form.getlist("row") if str(v).isdigit()):
        prefix = f"v.{n}."
        rows.append({"row": n, "values": {k[len(prefix):]: str(v).strip() for k, v in form.multi_items()
                                          if k.startswith(prefix) and str(v).strip()}})
    return {"rows": rows}


def _batch_path(suffix: str):
    return lambda f: f"/imports/{_q(f, 'batch_id')}/{suffix}"


def _to_batch(r, f) -> str:
    return f"/fixed-assets/imports/{_q(f, 'batch_id')}"


def _asset_path(suffix: str):
    return lambda f: f"/assets/{_q(f, 'asset_id')}/{suffix}"


def _to_asset(r, f) -> str:
    return f"/fixed-assets/assets/{f.get('asset_id')}"


def _disposition_body(f) -> dict:
    return {"source": str(f.get("source") or ""), "reason": str(f.get("reason") or "")}


# action -> (API path for the form, body from the form, where the done result leads)
_OPERATIONS = {
    "register": (lambda f: "/register", _register_body,
                 lambda r, f: f"/fixed-assets/assets/{r['assets'][0]['id']}" if r.get("assets")
                 else "/fixed-assets/intake"),
    "not-acquisition": (lambda f: "/not-acquisition", _disposition_body, lambda r, f: "/fixed-assets/intake"),
    "keep-line": (lambda f: "/keep-line", _disposition_body, lambda r, f: "/fixed-assets/intake"),
    "link-depreciation": (lambda f: "/link-depreciation", _link_body, lambda r, f: "/fixed-assets/intake"),
    "add-asset": (lambda f: "/assets", _asset_body,
                  lambda r, f: f"/fixed-assets/assets/{r['assets'][0]['id']}"),
    "financial-details": (lambda f: f"/assets/{quote(str(f.get('asset_id') or ''), safe=':')}/financial-details",
                          _financials_body, lambda r, f: f"/fixed-assets/assets/{f.get('asset_id')}"),
    "undo-asset": (lambda f: f"/assets/{quote(str(f.get('asset_id') or ''), safe=':')}/undo",
                   lambda f: {}, lambda r, f: "/fixed-assets"),
    "run": (lambda f: "/runs", lambda f: {"month": str(f.get("month") or "")}, lambda r, f: "/fixed-assets/runs"),
    "reverse-run": (lambda f: f"/runs/{quote(str(f.get('month') or ''), safe='')}/reverse", lambda f: {},
                    lambda r, f: f"/fixed-assets/runs/{f.get('month')}"),
    "correct": (lambda f: f"/assets/{_q(f, 'asset_id')}/correct", _correct_body,
                lambda r, f: f"/fixed-assets/corrections/{r['correction']['id']}"),
    "apply-correction": (lambda f: f"/corrections/{_q(f, 'correction_id')}/apply",
                         lambda f: {"posting_date": str(f.get("posting_date") or "") or None},
                         lambda r, f: f"/fixed-assets/corrections/{f.get('correction_id')}"),
    "undo-correction": (lambda f: f"/corrections/{_q(f, 'correction_id')}/undo", lambda f: {},
                        lambda r, f: f"/fixed-assets/corrections/{f.get('correction_id')}"),
    "apply-class": (lambda f: f"/classes/{_q(f, 'class_id')}/apply-to-assets",
                    lambda f: {k: v for k, v in {"effective_date": _month_start(f, "effective_month")}.items() if v},
                    lambda r, f: "/fixed-assets/corrections"),
    "dispose": (lambda f: f"/assets/{_q(f, 'asset_id')}/dispose" if f.get("asset_id") else "/dispose",
                _dispose_body,
                lambda r, f: f"/fixed-assets/assets/{f.get('asset_id')}" if f.get("asset_id") else "/fixed-assets"),
    "undo-disposal": (lambda f: f"/assets/{_q(f, 'asset_id')}/undo-disposal", lambda f: {},
                      lambda r, f: f"/fixed-assets/assets/{f.get('asset_id')}"),
    "sell": (lambda f: f"/assets/{_q(f, 'asset_id')}/sell", _sell_body, lambda r, f: _doc_href(r["invoice_id"])),
    "sale-reissue": (lambda f: f"/assets/{_q(f, 'asset_id')}/sale/reissue", lambda f: {},
                     lambda r, f: _doc_href(r["invoice_id"])),
    "sale-cancel": (lambda f: f"/assets/{_q(f, 'asset_id')}/sale/cancel", lambda f: {},
                    lambda r, f: f"/fixed-assets/assets/{f.get('asset_id')}"),
    "sale-credit": (lambda f: f"/assets/{_q(f, 'asset_id')}/sale/credit", _sale_credit_body,
                    lambda r, f: _doc_href(r["credit_note_id"])),
    "revalue": (_asset_path("revalue"), _remeasure_body, _to_asset),
    "impair": (_asset_path("impair"), _remeasure_body, _to_asset),
    "reverse-impairment": (_asset_path("reverse-impairment"), _remeasure_body, _to_asset),
    "revalue-class": (lambda f: f"/classes/{_q(f, 'class_id')}/revalue", _class_revalue_body,
                      lambda r, f: "/settings/fixed-assets"),
    "add-to-asset": (_asset_path("add"), _add_body, lambda r, f: f"/fixed-assets/assets/{r['assets'][0]['id']}"),
    "place-in-service": (_asset_path("place-in-service"), _place_body, _to_asset),
    "undo-latest": (_asset_path("undo-latest"), lambda f: {}, _to_asset),
    "move": (lambda f: f"/assets/{_q(f, 'asset_id')}/move" if f.get("asset_id") else "/move", _move_body,
             lambda r, f: f"/fixed-assets/assets/{f.get('asset_id')}" if f.get("asset_id") else "/fixed-assets"),
    "undo-move": (_asset_path("undo-move"), lambda f: {}, _to_asset),
    "reclassify": (_asset_path("reclassify"), _reclassify_body, _to_asset),
    "transfer": (_asset_path("transfer"), _transfer_body, _to_asset),
    "fix-account": (lambda f: f"/classes/{_q(f, 'class_id')}/fix-account",
                    lambda f: {k: str(f.get(k) or "") for k in ("field", "account", "mode")},
                    lambda r, f: f"/fixed-assets/classes/{f.get('class_id')}/fix-account?field={f.get('field')}"),
    "undo-fix-account": (lambda f: f"/classes/{_q(f, 'class_id')}/fix-account/undo", lambda f: {},
                         lambda r, f: f"/fixed-assets/classes/{f.get('class_id')}/fix-account"),
    "import-rows": (_batch_path("rows"), _import_rows_body, _to_batch),
    "undo-import": (_batch_path("undo"), lambda f: {}, _to_batch),
}


# ── Pages ────────────────────────────────────────────────────────────────────


def _start_panel(currency: str) -> FT:
    from celerp_fixed_assets.setup import STARTER_CLASSES

    return Div(
        H2(t("fixed_assets.start_title"), cls="section-title"),
        P(t("fixed_assets.start_hint"), cls="settings-hint"),
        Ul(*[Li(t(f"fixed_assets.starter.{name.lower().replace(' ', '_')}")) for name, *_ in STARTER_CLASSES],
           cls="list-disc mb-md"),
        P(t("fixed_assets.start_defaults"), cls="settings-hint"),
        Button(t("fixed_assets.start"), type="button", cls="btn btn--primary",
               hx_post="/fixed-assets/start", hx_swap="none"),
        cls="settings-card", id="fa-start",
    )


def _source_document(source: str) -> str:
    """The document or journal a source line ("<document>:<line>") sits on."""
    return source.rsplit(":", 1)[0]


def _source_name(source: str, ref: str | None = None) -> str:
    """The document a source line sits on as the user knows it: its number, or "Journal
    entry" for a manual journal, which has none."""
    if ref:
        return ref
    document = _source_document(source)
    return t("fixed_assets.manual_journal") if document.startswith(MANUAL_PREFIX) else document


def _doc_href(doc_id: str) -> str:
    return f"/docs/{quote(doc_id, safe=':')}"


def _source_href(source: str) -> str:
    document = _source_document(source)
    if document.startswith(MANUAL_PREFIX):
        return f"/accounting?{urlencode({'q': document})}"
    return _doc_href(document)


def _class_names(classes: list[dict]) -> dict[str, str]:
    return {c["id"]: c["name"] for c in classes}


# Each asset's figures in the register, so its cost less both accumulations reads as its net book value.
_REGISTER_MONEY = ("cost", "accumulated_depreciation", "accumulated_impairment", "nbv")


def _register_table(items: list[dict], classes: dict[str, str], currency: str) -> FT:
    """The asset list, each row ticked to dispose of several at once from the toolbar above it.
    Every row can be ticked: an asset that cannot be disposed of is refused at review with
    the reason, rather than its box going missing."""
    rows = [Tr(Td(Input(type="checkbox", cls="bulk-select", name="selected", value=a["id"]), cls="col-checkbox"),
               Td(A(a["number"], href=f"/fixed-assets/assets/{a['id']}")), Td(_text(a.get("name")), cls="cell--text"),
               Td(_text(classes.get(a.get("class_id")))), Td(_text(a.get("available_date"))),
               *[_money_td(a.get(k), currency) for k in _REGISTER_MONEY],
               Td(t(f"fixed_assets.status.{a.get('status')}")), cls="data-row")
            for a in items]
    return Div(Table(Thead(Tr(select_all_th(),
                              Th(t("fixed_assets.number")), Th(t("fixed_assets.name")), Th(t("fixed_assets.class")),
                              Th(t("fixed_assets.available_date")),
                              *[_money_th(t(f"fixed_assets.{k}")) for k in _REGISTER_MONEY],
                              Th(t("fixed_assets.status")))),
                     Tbody(*rows), cls="data-table", id="fa-register"), cls="table-scroll-wrap")


def _register_toolbar() -> FT:
    return bulk_toolbar("fa-register", [
        {"value": "move", "label": t("fixed_assets.move"), "method": "post", "url": "/fixed-assets/move/selected",
         "swap": "none"},
        {"value": "dispose", "label": t("fixed_assets.dispose"), "method": "post",
         "url": "/fixed-assets/dispose/selected", "swap": "none"}])


def _disposal_fields(asset: dict | None, today: str) -> list[FT]:
    """When and why an asset leaves; for one asset, the share of it that does (blank for all)."""
    from celerp_fixed_assets.disposal import REASONS

    fields = [_field(t("fixed_assets.disposal_date"), _input("date", today, type_="date",
                                                             required=True)),
              _field(t("fixed_assets.reason"),
                     Select(*[Option(t(f"fixed_assets.disposal_reason.{r}"), value=r) for r in REASONS],
                            name="reason", cls="form-input")),
              _field(t("fixed_assets.note"), _input("note"), t("fixed_assets.disposal_note_hint"))]
    if asset is None:
        return fields
    if float(asset.get("quantity") or 1) > 1:
        share = _field(t("fixed_assets.quantity_disposed"),
                       _input("quantity", type_="number", step="any", min="0", max=str(asset["quantity"])),
                       t("fixed_assets.quantity_disposed_hint", quantity=asset["quantity"]))
    else:
        share = _field(t("fixed_assets.percent_disposed"), _input("percent", type_="number", step="any", min="0",
                                                                  max="100"), t("fixed_assets.percent_disposed_hint"))
    return [*fields, share]


def _part(fraction) -> str | None:
    """The share of an asset a partial disposal took off, as a percent; None when the whole asset left."""
    fraction = Decimal(str(fraction or 1))
    return None if fraction >= 1 else f"{(fraction * 100).quantize(Decimal('0.01')).normalize():f}%"


def _disposal_card(asset: dict, movements: list[dict], currency: str) -> FT | str:
    """The latest disposal still standing, what it posted, and the form that undoes it. A sale
    is shown by its own card and undone through its invoice."""
    undone = {m.get("reverses") for m in movements}
    live = [m for m in movements if m.get("operation") == "disposal" and m["id"] not in undone]
    if not live or live[-1].get("reason") == "sold":
        return ""
    latest = live[-1]
    asset_id = quote(asset["id"], safe=":")
    part = _part(latest.get("share"))
    rows = [(t("fixed_assets.disposal_date"), _text(latest.get("effective_date"))),
            *([(t("fixed_assets.leaving.cost"),
                _money_td(-to_decimal((latest.get("amounts") or {}).get("cost") or 0), currency))] if part else []),
            (t("fixed_assets.reason"), t(f"fixed_assets.disposal_reason.{latest.get('reason')}")),
            (t("fixed_assets.note"), _text(latest.get("note"))),
            _result_row(latest.get("gain_or_loss"), currency),
            (t("fixed_assets.journal"), A(t("fixed_assets.journal"),
                                          href=f"/accounting?{urlencode({'q': latest['journal_id']})}")
             if latest.get("journal_id") else empty_mark())]
    target = latest.get("target")
    if target:
        rows.insert(2, (t("fixed_assets.transfer_company"),
                        f"{target['company_name']}: {target['number']} ({_money(latest.get('price'), currency)})"))
    # A transfer is undone in both companies at once, through Undo latest.
    undo = "" if target else _op_form("undo-disposal", Input(type="hidden", name="asset_id", value=asset["id"]),
                                      P(t("fixed_assets.undo_disposal_hint"), cls="settings-hint"),
                                      *_undo_refused(asset, "disposal"), review_label=t("fixed_assets.undo_disposal"))
    title = t("fixed_assets.partial_disposal_title", share=part) if part else t("fixed_assets.disposal_title")
    return Div(H2(title, cls="section-title"),
               _detail_table(rows), undo, cls="detail-card section-card", id=f"fa-disposal-{asset_id}")


def _sale_card(asset: dict, sale: dict, currency: str, today: str) -> FT | str:
    """Where the asset's sale stands: its invoice, what completing it posts or posted, its
    credit notes, and what can be done next."""
    if not sale.get("state"):
        return ""
    asset_id = asset["id"]
    hidden = Input(type="hidden", name="asset_id", value=asset_id)
    rows = [(t("fixed_assets.status"), t(f"fixed_assets.sale_state.{sale['state']}")),
            (t("fixed_assets.sale_invoice"), sale["invoice_number"] if sale.get("draft_deleted")
             else A(sale["invoice_number"], href=_doc_href(sale["invoice_id"]))),
            (t("fixed_assets.sale_date"), _text(sale.get("date"))),
            (t("fixed_assets.buyer"), _text(sale.get("contact_name"))),
            (t("fixed_assets.proceeds"), _money_td(sale.get("proceeds"), currency))]
    if sale["state"] != "pending":
        # Only a completed sale can be credited.
        rows += [(t("fixed_assets.credited"), _money_td(sale.get("credited"), currency)),
                 (t("fixed_assets.remaining"), _money_td(sale.get("remaining"), currency))]
    if sale["state"] != "returned":
        # A returned sale's result went back with the asset.
        rows += [(t("fixed_assets.sale_carrying_amount"), _money_td(sale.get("carrying_amount"), currency)),
                 _result_row(sale.get("gain_or_loss"), currency)]
    parts: list[FT] = [H2(t("fixed_assets.sale_title"), cls="section-title")]
    if sale.get("draft_deleted"):
        parts.append(Div(Strong(t("fixed_assets.sale_draft_deleted")), " ", t("fixed_assets.sale_draft_deleted_hint"),
                         cls="flash flash--warning"))
    elif sale.get("invoice_void"):
        parts.append(Div(t("fixed_assets.sale_invoice_void", invoice=sale["invoice_number"]),
                         cls="flash flash--warning"))
    elif sale["state"] == "pending":
        parts.append(P(t("fixed_assets.sale_pending_hint", invoice=sale["invoice_number"]), cls="settings-hint"))
        if sale.get("problem"):
            # What finalizing the invoice would meet, and where it is fixed.
            parts.append(Div(t("fixed_assets.sale_blocked", invoice=sale["invoice_number"]), " ", str(sale["problem"]),
                             " ", A(t("fixed_assets.open_invoice"), href=_doc_href(sale["invoice_id"])),
                             cls="flash flash--warning"))
    parts.append(_detail_table(rows))
    # A void or deleted invoice will never be finalized, so it has no journal to show.
    if (sale.get("journal") or {}).get("lines") and not (sale.get("invoice_void") or sale.get("draft_deleted")):
        parts += [_subhead(t("fixed_assets.sale_journal_" + ("pending" if sale["state"] == "pending" else "posted"))),
                  _lines_table(sale["journal"]["lines"], currency)]
    notes = sale.get("credit_notes") or []
    if notes:
        parts += [_subhead(t("fixed_assets.credit_notes")), Table(
            Thead(Tr(Th(t("fixed_assets.number")), Th(t("fixed_assets.date")), Th(t("fixed_assets.credit_kind")),
                     _money_th(t("fixed_assets.amount")))),
            Tbody(*[Tr(Td(A(n["number"], href=_doc_href(n["id"]))), Td(_text(n.get("date"))),
                       Td(t(f"fixed_assets.credit_kind.{n['kind']}")), _money_td(n.get("amount"), currency))
                    for n in sorted(notes, key=lambda n: n.get("date") or "", reverse=True)]),
            cls="data-table")]
    for draft in sale.get("draft_credit_notes") or []:
        parts.append(Div(t("fixed_assets.credit_open_draft", number=draft["number"]), " ",
                         A(t("fixed_assets.open_credit_note"), href=_doc_href(draft["id"]), cls="btn btn--secondary"),
                         cls="flash flash--info"))
    actions = sale.get("actions") or []
    if "reissue" in actions:
        parts.append(_op_form("sale-reissue", hidden, P(t("fixed_assets.reissue_hint"), cls="settings-hint"),
                              review_label=t("fixed_assets.reissue")))
    if "cancel" in actions:
        parts.append(_op_form("sale-cancel", hidden, P(t("fixed_assets.cancel_sale_hint"), cls="settings-hint"),
                              review_label=t("fixed_assets.cancel_sale")))
    if "credit" in actions:
        parts.append(_op_form(
            "sale-credit", hidden, _subhead(t("fixed_assets.credit_sale")),
            P(t("fixed_assets.credit_sale_hint"), cls="settings-hint"),
            _field(t("fixed_assets.credit_kind"),
                   Select(*[Option(t(f"fixed_assets.credit_kind.{k}"), value=k) for k in ("adjust", "returned")],
                          name="kind", cls="form-input")),
            _field(t("fixed_assets.date"), _input("date", today, type_="date", required=True)),
            _field(t("fixed_assets.amount"), _input("amount", type_="number", step="any", min="0"),
                   t("fixed_assets.credit_amount_hint")),
            review_label=t("fixed_assets.credit_sale")))
    if sale["state"] == "returned":
        # The sale no longer stands: kept as history, folded under one line.
        parts = [Details(Summary(t("fixed_assets.sale_returned_summary", invoice=sale["invoice_number"]),
                                 cls="section-title"), *parts[1:])]
    return Div(*parts, cls="detail-card section-card", id=f"fa-sale-{quote(asset_id, safe=':')}")


def doc_sale_actions(doc: dict) -> FT | None:
    """The doc_detail_actions slot: an invoice or credit note carrying an asset line links to
    that asset's sale, where every change after finalize is made."""
    from celerp.services.doc_asset_lines import ASSET_DOC_TYPES, asset_lines

    if doc.get("doc_type") not in ASSET_DOC_TYPES:
        return None
    links = []
    for li in asset_lines(doc):
        asset_id = quote(li["asset_id"], safe=":")
        links.append(A(t("fixed_assets.correct_sale"), href=f"/fixed-assets/assets/{asset_id}#fa-sale-{asset_id}",
                       cls="btn btn--secondary btn--sm", title=_text(li.get("description"))))
    return Span(*links) if links else None


def doc_register_actions(doc: dict) -> FT | None:
    """The doc_detail_actions slot: each asset line of a finalized bill leads to registering
    it, or to the asset it became."""
    from celerp_fixed_assets.sources import BILL_TYPES

    if doc.get("doc_type") not in BILL_TYPES or doc.get("status") in ("draft", "void"):
        return None
    doc_id = doc.get("entity_id") or doc.get("id") or ""
    links = []
    for i, li in enumerate(doc.get("line_items") or []):
        if isinstance(li, dict) and (li.get("receive_as") or "").strip().lower() == "asset":
            source = f"{doc_id}:{li.get('line_id') or i}"
            links.append(A(t("fixed_assets.register_as_asset"), cls="btn btn--secondary btn--sm",
                           title=_text(li.get("name")), href=f"/fixed-assets/intake/line?{urlencode({'source': source})}"))
    return Span(*links) if links else None


def _filters(q: str, class_id: str, classes: list[dict]) -> FT:
    """Search, class and Filter on one row; on a phone Filter wraps with the class, never alone.
    The list follows the search as it is typed, with the search kept in the address."""
    return Form(
        _input("q", q, type_="search", placeholder=t("fixed_assets.search"), aria_label=t("fixed_assets.search"),
               hx_get="/fixed-assets", hx_trigger="input changed delay:300ms", hx_include="closest form",
               hx_target="#fa-register-body", hx_select="#fa-register-body", hx_swap="outerHTML",
               hx_push_url="true"),
        Div(_picker("class_id", [(c["id"], c["name"]) for c in classes], class_id, label=t("fixed_assets.class"),
                    empty="fixed_assets.all_classes"),
            Button(t("fixed_assets.filter"), type="submit", cls="btn btn--secondary"), cls="flex-row gap-sm"),
        method="get", action="/fixed-assets", cls="flex-row gap-sm mt-md",
    )


def _rule_label(kind: str, key) -> str:
    """A rule's name in the user's language; the key itself when no module provides it."""
    from celerp_fixed_assets.calc import rules

    rule = rules.registry().rules[kind].get(key)
    return t(rule.label_key) if rule is not None else str(key or "")


def _rule_options(available: list[dict], kind: str, current=None) -> dict[str, str]:
    """The rules a company may choose, by key, keeping the current one even when its
    module is turned off, so a select never changes a value on its own."""
    options = {r["key"]: _rule_label(kind, r["key"]) for r in available}
    if current and current not in options:
        options[current] = _rule_label(kind, current)
    return options


def _settings_form(settings: dict, available: dict) -> FT:
    from celerp_fixed_assets.setup import RUN_MODES

    chosen = set(settings.get("tax_regimes") or [])
    regimes = [r["key"] for r in available["tax_regimes"]] + sorted(chosen - {r["key"] for r in available["tax_regimes"]})

    return Form(
        P(t("fixed_assets.settings_autosave"), cls="settings-hint"),
        _field(t("fixed_assets.run_mode"), Select(
            *[Option(t(f"fixed_assets.run_mode.{m}"), value=m, selected=m == settings.get("run_mode"))
              for m in RUN_MODES], name="run_mode", cls="form-input"), t("fixed_assets.run_mode_hint")),
        _field(t("fixed_assets.run_day"), _input("run_day", settings.get("run_day"), type_="number", min="1",
                                                 max="28", step="1"), t("fixed_assets.run_day_hint")),
        _field(t("fixed_assets.convention"), Select(
            *[Option(label, value=c, selected=c == settings.get("convention"))
              for c, label in _rule_options(available["conventions"], "convention",
                                            settings.get("convention")).items()],
            name="convention", cls="form-input")),
        _field(t("fixed_assets.threshold"), _input("threshold", settings.get("threshold"), type_="number",
                                                   step="any", min="0"), t("fixed_assets.threshold_hint")),
        _field(t("fixed_assets.first_managed_period"),
               _input("first_managed_period", settings.get("first_managed_period"), type_="date"),
               t("fixed_assets.first_managed_period_hint")),
        _field(t("fixed_assets.tax_year_end"), _input("tax_year_end", settings.get("tax_year_end"),
                                                      placeholder="12-31", pattern=r"\d\d-\d\d"),
               t("fixed_assets.tax_year_end_hint")),
        _field(t("fixed_assets.tax_regimes"), Div(
            Input(type="hidden", name="tax_regimes:flag", value="1"),
            *[Label(Input(type="checkbox", name="tax_regimes", value=k, checked=k in chosen), _rule_label("tax_regime", k),
                    cls="settings-toggle") for k in regimes] or [
                P(t("fixed_assets.no_tax_regime"), " ", t("fixed_assets.no_tax_regime_install_here"), " ",
                  A(t("fixed_assets.open_modules"), href="/modules"), cls="form-hint")], id="fa-tax-regimes"),
               # With none offered, the statement above already says where a regime comes from.
               t("fixed_assets.tax_regimes_hint") if regimes else None),
        hx_post="/settings/fixed-assets", hx_trigger="change", hx_swap="none", cls=f"settings-card {_STACK}",
    )


def _rule_problems_card(problems: list[dict]) -> FT | None:
    """Rules another module registered that could not be used, so whoever installed it can see why."""
    if not problems:
        return None
    return Div(H2(t("fixed_assets.rule_problems"), cls="section-title"),
               P(t("fixed_assets.rule_problems_hint"), cls="settings-hint"),
               Table(Thead(Tr(Th(t("fixed_assets.module")), Th(t("fixed_assets.rule_kind")), Th(t("fixed_assets.rule_key")),
                              Th(t("fixed_assets.reason")))),
                     Tbody(*[Tr(Td(p.get("module") or "--"), Td(str(p.get("kind") or "--")), Td(str(p.get("key") or "--")),
                                Td(p["reason"])) for p in problems]), cls="data-table"),
               cls="settings-card")


_CLASS_EDITABLE = {"name": "text", "method": "select", "life_months": "number", "residual_percent": "number",
                   "asset_account": "select", "accumulated_depreciation_account": "select",
                   "depreciation_account": "select"}


def _class_cell(cls: dict, field: str, chart: list[dict]) -> FT:
    value = cls.get(field)
    labels = None
    if field == "method":
        labels = {value: _rule_label("method", value)}
    elif field.endswith("account"):
        labels = {a["code"]: f"{a['code']} {a['name']}" for a in chart}
    # A settings table edits on one click, as Celerp's other settings tables do.
    return display_cell(cls["id"], field, value, "text", label_map=labels,
                        cls_extra="cell--number" if field in ("life_months", "residual_percent") else "",
                        edit_url=f"/settings/fixed-assets/classes/{quote(cls['id'], safe=':')}/{field}/edit")(
        hx_trigger="click", title=t("settings.click_to_edit"))


def _classes_card(classes: list[dict], chart: list[dict]) -> FT:
    rows = [Tr(*[_class_cell(c, f, chart) for f in _CLASS_EDITABLE],
               row_menu(c["id"].replace(":", "-"), *([] if c.get("archived") else [
                   A(t("fixed_assets.apply_to_assets"), cls="row-menu-item",
                     href=f"/fixed-assets/classes/{quote(c['id'], safe=':')}/apply"),
                   *([] if c.get("construction") else [
                       A(t("fixed_assets.revalue_class" if c.get("measurement_policy") == "revaluation"
                           else "fixed_assets.change_to_revaluation"), cls="row-menu-item",
                         href=f"/fixed-assets/classes/{quote(c['id'], safe=':')}/revalue")])]),
                   Button(t("fixed_assets.restore") if c.get("archived") else t("fixed_assets.archive"),
                          type="button", cls="row-menu-item",
                          hx_post=f"/settings/fixed-assets/classes/{quote(c['id'], safe=':')}/archive",
                          hx_vals=f'{{"archived": "{"0" if c.get("archived") else "1"}"}}',
                          hx_target="#fa-classes", hx_swap="outerHTML")),
               cls="row--muted" if c.get("archived") else None)
            for c in classes]
    return Div(
        Div(H2(t("fixed_assets.classes_title"), cls="section-title"),
            Button(t("fixed_assets.add_class"), type="button", cls="btn btn--sm btn--primary",
                   hx_post="/settings/fixed-assets/classes", hx_target="#fa-classes", hx_swap="outerHTML"),
            cls="flex-row flex-between settings-card-header"),
        P(t("fixed_assets.classes_hint"), cls="settings-hint"),
        # The three accounts sit under one "Posting accounts" heading, so their short labels
        # keep the table inside the card at desktop width.
        Div(Table(Thead(Tr(Th(t("fixed_assets.name"), rowspan="2"), Th(t("fixed_assets.method"), rowspan="2"),
                           Th(t("fixed_assets.life_months"), cls="cell--number", rowspan="2"),
                           Th(t("fixed_assets.residual_percent"), cls="cell--number", rowspan="2"),
                           Th(t("fixed_assets.posting_accounts"), colspan="3"), Th("", rowspan="2")),
                        Tr(Th(t("fixed_assets.asset")), Th(t("fixed_assets.accumulated_depreciation")),
                           Th(t("fixed_assets.depreciation_expense")))),
                  Tbody(*rows), cls="data-table"), cls="table-scroll-wrap"),
        cls="settings-card", id="fa-classes",
    )


def _movement_name(m: dict, by_id: dict[str, dict]) -> str:
    """A movement as the history names it. Depreciation brought up to date or taken back by a
    dated operation names the months it covers, which can be months already charged; an undo
    names what it undid."""
    name = t(f"fixed_assets.movement.{m.get('operation')}")
    if m.get("operation") == "undo" and (undone := by_id.get(m.get("reverses"))):
        return t("fixed_assets.movement_undoes", what=_movement_name(undone, by_id))
    if m.get("operation") != "run" and (months := sorted(m.get("periods") or {})):
        covered = months[0] if len(months) == 1 else t("fixed_assets.months_covered", first=months[0], last=months[-1])
        return t("fixed_assets.movement_months", what=name, months=covered)
    return name


def _movements_table(items: list[dict], currency: str) -> FT:
    """Each movement's change to cost and depreciation, and to impairment once any movement
    has touched it. A column the movement does not change reads as empty."""
    if not items:
        return P(t("fixed_assets.no_movements"), cls="empty-state")
    columns = ["cost", "accumulated_depreciation"]
    if any(to_decimal((m.get("amounts") or {}).get("accumulated_impairment") or 0) for m in items):
        columns.append("accumulated_impairment")
    by_id = {m["id"]: m for m in items if m.get("id")}
    rows = [Tr(Td(_text(m.get("posting_date"))), Td(_text(m.get("effective_date"))), Td(_movement_name(m, by_id)),
               *[_money_td(_known((m.get("amounts") or {}).get(c)) or None, currency) for c in columns])
            for m in items]
    return Table(Thead(Tr(Th(t("fixed_assets.posting_date")), Th(t("fixed_assets.effective_date")),
                          Th(t("fixed_assets.movement")),
                          *[_money_th(t(f"fixed_assets.movement_column.{c}")) for c in columns])),
                 Tbody(*rows), cls="data-table")


async def _members(token: str) -> dict[str, str]:
    """The company's active members by id, each shown by name (else email)."""
    return {u["id"]: u.get("name") or u["email"] for u in (await api.get_users(token))["items"] if u.get("is_active")}


def _asset_cell(asset: dict, field: str, members: dict[str, str]) -> FT:
    url = f"/fixed-assets/assets/{quote(asset['id'], safe=':')}/field/{field}/edit"
    if field == RESPONSIBLE:
        return display_cell(asset["id"], field, asset.get(field), "select", label_map=members, edit_url=url)
    return display_cell(asset["id"], field, asset.get(field), "text", edit_url=url)


def _details_card(asset: dict, members: dict[str, str]) -> FT:
    return Div(
        H2(t("fixed_assets.details"), cls="section-title"),
        _detail_table([(t(f"fixed_assets.{f}"), _asset_cell(asset, f, members)) for f in _EDITABLE]),
        cls="detail-card section-card", id="fa-details",
    )


def _figures_card(asset: dict, class_name: str, currency: str) -> FT:
    rows = [(t("fixed_assets.class"), _text(class_name)), (t("fixed_assets.status"),
                                                          t(f"fixed_assets.status.{asset.get('status')}")),
            (t("fixed_assets.quantity"), _text(asset.get("quantity"))),
            (t("fixed_assets.available_date"), _text(asset.get("available_date")))]
    if asset.get("review_due"):
        rows.append((t("fixed_assets.next_review"), asset["review_due"]))
    money = [("cost", "fixed_assets.cost"), ("accumulated_depreciation", "fixed_assets.accumulated_depreciation"),
             ("accumulated_impairment", "fixed_assets.accumulated_impairment"), ("nbv", "fixed_assets.nbv")]
    if to_float(asset.get("revaluation_surplus") or 0):
        money.append(("revaluation_surplus", "fixed_assets.revaluation_surplus"))
    return Div(
        H2(t("fixed_assets.figures"), cls="section-title"),
        _detail_table(rows + [(t(key), _money_td(asset.get(field), currency)) for field, key in money]),
        cls="detail-card section-card",
    )


def _policy_rows(policy: dict) -> list[tuple[str, object]]:
    """How an asset depreciates, as detail rows: its method, and unless it is not depreciated, the rest."""
    rows = [(t("fixed_assets.method"), _rule_label("method", policy.get("method")))]
    if policy.get("method") != "none":
        rows += [(t("fixed_assets.life_months"), _text(policy.get("life_months"))),
                 (t("fixed_assets.residual_percent"), _text(policy.get("residual_percent"))),
                 (t("fixed_assets.convention"), _rule_label("convention", policy.get("convention") or "full_month")),
                 *[(t(f"fixed_assets.param.{name}"), _text(value)) for name, value in (policy.get("params") or {}).items()]]
    return rows


def _depreciation_card(asset: dict, currency: str) -> FT:
    """How the asset depreciates, and what the next run charges it."""
    rows = _policy_rows(asset.get("policy") or {})
    upcoming = asset.get("next_charge")
    if upcoming and upcoming["held"]:
        rows.append((t("fixed_assets.next_charge"),
                     Span(t("fixed_assets.next_charge_held", month=upcoming["month"]), " ",
                          A(t("fixed_assets.runs_title"), href="/fixed-assets/runs"))))
    elif upcoming:
        catches_up = upcoming["catches_up"]
        rows.append((t("fixed_assets.next_charge"), Span(
            upcoming["month"], " ", _money(upcoming["amount"], currency),
            *([" ", t("fixed_assets.next_charge_includes", months=", ".join(catches_up))] if catches_up else []))))
    return Div(H2(t("fixed_assets.depreciation_card"), cls="section-title"), _detail_table(rows),
               cls="detail-card section-card", id="fa-depreciation")


def _transfer_needs(others: list[dict]) -> FT:
    """What a transfer needs when no company can take the asset: another company, or in each
    of the user's others, fixed assets in use or a role there with both rights."""
    if not others:
        return P(t("fixed_assets.transfer_only_company"), " ", A(t("fixed_assets.add_company"), href="/setup/new-company"),
                 cls="form-hint")
    return Ul(*[Li(t(f"fixed_assets.transfer_other.{o['reason']}", company=o["name"]),
                   *((" ", A(t("fixed_assets.switch_to", company=o["name"]), href=f"/switch-company/{o['company_id']}"))
                     if o["reason"] == "not_using" else ()))
                for o in others], cls="form-hint list-disc")


def _origin(asset: dict, first: dict | None) -> FT:
    """How an asset with no source lines came in: an import row, a contribution with its journal,
    an opening balance entered by hand, or a record kept without figures."""
    if asset.get("import_batch"):
        return P(t("fixed_assets.origin.imported", row=asset.get("import_row")), " ",
                 A(t("fixed_assets.origin.open_import"), href=f"/fixed-assets/imports/{quote(asset['import_batch'], safe=':')}"))
    first = first or {}
    if first.get("operation") == "contributed":
        journal = (first.get("contributions") or [{}])[0].get("journal_id")
        return P(t("fixed_assets.origin.contributed"), " ",
                 *([A(t("fixed_assets.journal"), href=f"/accounting?{urlencode({'q': journal})}")] if journal else []))
    if first.get("operation") == "opening":
        return P(t("fixed_assets.origin.opening"))
    return P(t("fixed_assets.no_sources"), cls="empty-state")


def _sources_card(asset: dict, first: dict | None, currency: str) -> FT:
    """Where an asset came from: its source lines, or else its first movement."""
    sources = asset.get("sources") or []
    if not sources:
        body = _origin(asset, first)
    else:
        body = Ul(*[Li(A(_source_name(s["source"], s.get("ref")), href=_source_href(s["source"])), " ",
                       _money(s.get("amount"), currency) if s.get("amount") is not None else "")
                    for s in sources], cls="list-disc")
    return Div(H2(t("fixed_assets.sources"), cls="section-title"), body, cls="detail-card section-card")


def _exception_card(asset: dict, currency: str) -> FT:
    """What holds an asset out of depreciation, and what clears it."""
    held = asset["exception"]
    months = ", ".join(held.get("months") or [])
    asset_id = quote(asset["id"], safe=":")
    fixes = {"review_source": ("fixed_assets.replace_source",
                               f"/fixed-assets/assets/{asset_id}/correct?field=replace_source"),
             "enter_reading": ("fixed_assets.enter_reading", "#fa-readings"),
             "disposition_journal": ("fixed_assets.register_from_bills", "/fixed-assets/intake")}
    if asset.get("class_id"):
        fixes["fix_account"] = ("fixed_assets.action.fix_account",
                                f"/fixed-assets/classes/{quote(asset['class_id'], safe=':')}/fix-account")
    fix = fixes.get(held["action"])
    return Div(H2(t("fixed_assets.exception_title"), cls="section-title"),
               P(t("fixed_assets.exception_months", months=months), " ",
                 t("fixed_assets.exception_amount"), ": ", _money(held.get("amount"), currency)),
               P(Strong(t(f"fixed_assets.action.{held['action']}")), " ", t(f"fixed_assets.action_hint.{held['action']}")),
               *([A(t(fix[0]), href=safe_url(fix[1]), cls="btn btn--sm btn--primary write-only")] if fix else []),
               cls="flash flash--warning", id="fa-exception")


def _skips_card(asset: dict) -> FT:
    """Months held out of depreciation with a reason, and the form that adds one."""
    asset_id = quote(asset["id"], safe=":")
    skips = sorted((asset.get("skips") or {}).items(), reverse=True)
    rows = [Tr(Td(month), Td(reason),
               Td(Button(t("fixed_assets.withdraw_skip"), type="button", cls="btn btn--sm btn--secondary",
                         hx_delete=f"/fixed-assets/assets/{asset_id}/skip/{month}", hx_swap="none")))
            for month, reason in skips]
    table = Table(Thead(Tr(Th(t("fixed_assets.month")), Th(t("fixed_assets.reason")), Th(""))), Tbody(*rows),
                  cls="data-table") if rows else P(t("fixed_assets.no_skips"), cls="empty-state")
    form = Form(_field(t("fixed_assets.month"), _month_input("month", required=True)),
                _field(t("fixed_assets.reason"), _input("reason", required=True)),
                Button(t("fixed_assets.skip_month"), type="submit", cls="btn btn--secondary"),
                hx_post=f"/fixed-assets/assets/{asset_id}/skip", hx_swap="none", cls="flex-row flex-wrap gap-md items-end")
    return Div(H2(t("fixed_assets.skips_title"), cls="section-title"), P(t("fixed_assets.skips_hint"), cls="settings-hint"),
               table, form, cls="detail-card section-card")


def _readings_card(asset: dict) -> FT:
    """Units an asset produced per month, for a class that depreciates by units."""
    asset_id = quote(asset["id"], safe=":")
    readings = sorted((asset.get("readings") or {}).items(), reverse=True)
    table = Table(Thead(Tr(Th(t("fixed_assets.month")), Th(t("fixed_assets.units"), cls="cell--number"))),
                  Tbody(*[Tr(Td(p), Td(u, cls="cell--number")) for p, u in readings]),
                  cls="data-table") if readings else P(t("fixed_assets.no_readings"), cls="empty-state")
    form = Form(_field(t("fixed_assets.month"), _month_input("period", required=True)),
                _field(t("fixed_assets.units"), _input("units", type_="number", step="any", min="0", required=True)),
                Div(Button(t("fixed_assets.record_reading"), type="submit", cls="btn btn--secondary"),
                    cls="form-actions"),
                hx_post=f"/fixed-assets/assets/{asset_id}/readings", hx_swap="none", cls="flex-row")
    return Div(H2(t("fixed_assets.readings_title"), cls="section-title"), table, form, cls="detail-card section-card",
               id="fa-readings")


def _components_card(asset: dict, components: list[dict], currency: str) -> FT:
    """The parts registered as components of an asset, each depreciated on its own."""
    rows = [Tr(Td(A(c["number"], href=f"/fixed-assets/assets/{c['id']}")), Td(_text(c.get("name"))),
               Td(t(f"fixed_assets.status.{c.get('status')}")), _money_td(c.get("cost"), currency),
               _money_td(c.get("nbv"), currency)) for c in components]
    return Div(H2(t("fixed_assets.components_title"), cls="section-title"),
               P(t("fixed_assets.components_hint"), cls="settings-hint"),
               Table(Thead(Tr(Th(t("fixed_assets.number")), Th(t("fixed_assets.name")), Th(t("fixed_assets.status")),
                              _money_th(t("fixed_assets.cost")), _money_th(t("fixed_assets.nbv")))),
                     Tbody(*rows), cls="data-table"), cls="detail-card section-card")


def _reviews_card(asset: dict, reviews: list[dict], currency: str, today: str) -> FT:
    """An indefinite-life intangible's annual impairment reviews, newest first, the latest
    withdrawable, and the form that records the next."""
    from celerp_fixed_assets.remeasure import REVIEW_OUTCOMES

    asset_id = quote(asset["id"], safe=":")
    rows = [Tr(Td(r["date"]), Td(t(f"fixed_assets.review_outcome.{r['outcome']}")),
               _money_td(r.get("recoverable_amount"), currency), Td(_text(r.get("basis"))),
               Td(Button(t("fixed_assets.withdraw_review"), type="button", cls="btn btn--sm btn--secondary",
                         hx_post=f"/fixed-assets/assets/{asset_id}/reviews/{quote(r['id'], safe=':')}/withdraw",
                         hx_swap="none") if i == 0 else ""))
            for i, r in enumerate(reviews)]
    table = Table(Thead(Tr(Th(t("fixed_assets.date")), Th(t("fixed_assets.review_found")),
                           _money_th(t("fixed_assets.recoverable_amount")), Th(t("fixed_assets.basis")), Th(""))),
                  Tbody(*rows), cls="data-table") if rows else P(t("fixed_assets.no_reviews"), cls="empty-state")
    form = Form(_field(t("fixed_assets.date"), _input("date", today, type_="date", required=True)),
                _field(t("fixed_assets.review_found"),
                       Select(*[Option(t(f"fixed_assets.review_outcome.{o}"), value=o) for o in REVIEW_OUTCOMES],
                              name="outcome", cls="form-input")),
                _field(t("fixed_assets.recoverable_amount"),
                       _input("recoverable_amount", type_="number", step="any", min="0"),
                       t("fixed_assets.recoverable_amount_hint")),
                _field(t("fixed_assets.basis"), _input("basis", required=True)),
                Div(Button(t("fixed_assets.record_review"), type="submit", cls="btn btn--secondary"),
                    cls="form-actions"),
                hx_post=f"/fixed-assets/assets/{asset_id}/reviews", hx_swap="none", cls="flex-row")
    due = t("fixed_assets.review_due", date=asset["review_due"])
    return Div(H2(t("fixed_assets.reviews_title"), cls="section-title"),
               P(t("fixed_assets.reviews_hint"), " ", Strong(due), cls="settings-hint"), table, form,
               cls="detail-card section-card", id="fa-reviews")


def _placement_card(asset: dict, locations: dict[str, str]) -> FT:
    """Where the asset is and who holds it, each move newest first."""
    placements = list(reversed(asset.get("placements") or []))
    current = [(t("fixed_assets.location"), _text(locations.get(asset.get("location_id") or ""))),
               (t("fixed_assets.custodian"), _text((asset.get("custodian") or {}).get("name")))]
    history = Table(Thead(Tr(Th(t("fixed_assets.date")), Th(t("fixed_assets.location")),
                             Th(t("fixed_assets.custodian")))),
                    Tbody(*[Tr(Td(p["date"]), Td(_text(locations.get(p.get("location_id") or ""))),
                               Td(_text((p.get("custodian") or {}).get("name")))) for p in placements]),
                    cls="data-table") if placements else ""
    undo = _op_form("undo-move", Input(type="hidden", name="asset_id", value=asset["id"]),
                    P(t("fixed_assets.undo_move_hint"), cls="settings-hint"),
                    review_label=t("fixed_assets.undo_move")) if placements else ""
    return Div(H2(t("fixed_assets.placement_title"), cls="section-title"), _detail_table(current), history, undo,
               cls="detail-card section-card", id="fa-placement")


def _transferred_from_card(asset: dict, currency: str) -> FT:
    """The company the asset came from and what happened to it there, read only."""
    source = asset["transferred_from"]
    currency = source.get("currency") or currency
    rows = [Tr(Td(_text(m.get("effective_date"))), Td(t(f"fixed_assets.movement.{m.get('operation')}")),
               _money_td((m.get("amounts") or {}).get("cost"), currency),
               _money_td((m.get("amounts") or {}).get("accumulated_depreciation"), currency))
            for m in reversed(source.get("history") or [])]
    return Div(H2(t("fixed_assets.transferred_from_title"), cls="section-title"),
               P(t("fixed_assets.transferred_from_hint", company=source["company_name"], number=source["number"]),
                 cls="settings-hint"),
               Table(Thead(Tr(Th(t("fixed_assets.date")), Th(t("fixed_assets.movement")),
                              _money_th(t("fixed_assets.cost")), _money_th(t("fixed_assets.accumulated_depreciation")))),
                     Tbody(*rows), cls="data-table"),
               cls="detail-card section-card", id="fa-transferred-from")


def _undo_latest_card(asset: dict) -> FT:
    change = t(f"fixed_assets.movement.{asset['undoable']}")
    return Div(H2(t("fixed_assets.undo_latest"), cls="section-title"),
               _op_form("undo-latest", Input(type="hidden", name="asset_id", value=asset["id"]),
                        P(t("fixed_assets.undo_latest_hint", change=change), cls="settings-hint"),
                        review_label=t("fixed_assets.undo_latest")),
               cls="detail-card section-card")


def _attention_card(items: list[dict]) -> FT:
    return Div(H3(t("fixed_assets.attention_title")), P(t("fixed_assets.attention_hint")),
               Ul(*[Li(A(f"{a['number']} {a.get('name') or ''}".strip(), href=f"/fixed-assets/assets/{a['asset_id']}"),
                       " ", t(f"fixed_assets.action.{a['exception']['action']}")) for a in items], cls="list-disc"),
               cls="flash flash--warning", id="fa-attention")


def _reviews_due_card(items: list[dict]) -> FT:
    return Div(H3(t("fixed_assets.reviews_due_title")),
               P(t("fixed_assets.reviews_due_count", count=len(items)), " ",
                 A(t("fixed_assets.reviews_open"), href="/fixed-assets/reviews")),
               cls="flash flash--warning", id="fa-reviews-due")


def _first_period_card(first: dict, back: str = "/fixed-assets") -> FT:
    """The first managed period suggested, what it was read from, and the button that confirms it.
    Confirming returns to ``back``, the page that needed it."""
    evidence = first.get("evidence") or {}
    booked = evidence.get("depreciation") or []
    if booked:
        why = t("fixed_assets.first_period_from_depreciation", account=booked[-1]["label"], date=booked[-1]["date"])
    elif evidence.get("earliest_journal"):
        why = t("fixed_assets.first_period_from_journal", date=evidence["earliest_journal"])
    else:
        why = t("fixed_assets.first_period_from_today")
    return Div(H3(t("fixed_assets.first_period_title")), P(t("fixed_assets.first_period_hint")),
               P(t("fixed_assets.first_period_suggested", period=first["suggested"]), " ", why),
               Form(Input(type="hidden", name="first_managed_period", value=first["suggested"]),
                    Input(type="hidden", name="back", value=back),
                    Button(t("fixed_assets.first_period_confirm"), type="submit", cls="btn btn--primary"),
                    A(t("fixed_assets.first_period_other"), href="/settings/fixed-assets#first_managed_period"),
                    hx_post="/fixed-assets/first-period", hx_swap="none", cls="flex-row gap-md"),
               cls="flash flash--warning", id="fa-first-period")


def _recon_banner() -> FT:
    return Div(P(t("fixed_assets.recon_banner"), " ",
                 A(t("fixed_assets.recon_open"), href="/fixed-assets/reconciliation")),
               cls="flash flash--warning", id="fa-recon-banner")


def _class_accounts_banner(classes: list[dict]) -> FT | str:
    """Each class account the chart no longer takes postings on, before anything is refused
    for it, with the way to fix it."""
    found = [(c, p) for c in classes if not c.get("archived") for p in c.get("account_problems") or []]
    if not found:
        return ""
    return Div(H3(t("fixed_assets.class_accounts_title")),
               Ul(*[Li(t(f"fixed_assets.class_account_{p['problem']}", asset_class=c["name"], account=p["label"]),
                       " ", A(t("fixed_assets.action.fix_account"), href=safe_url(p["href"]))) for c, p in found],
                  cls="error-list"),
               cls="flash flash--error", id="fa-class-accounts")


def _expandable(key: str, cells: list[FT], detail: FT) -> list[FT]:
    """A row with a labelled Details button that opens the row below it, which holds the
    row's detail and its form, so every control stays in view on a narrow screen."""
    detail_id = "fa-detail-" + _slug(key)
    toggle = Button(t("fixed_assets.details"), type="button", cls="btn btn--sm btn--secondary",
                    aria_expanded="false", aria_controls=detail_id,
                    onclick="const r=document.getElementById(this.getAttribute('aria-controls'));"
                            "r.hidden=!r.hidden;this.setAttribute('aria-expanded',String(!r.hidden));")
    return [Tr(*cells, Td(toggle)),
            Tr(Td(Div(detail, cls="row-detail"), colspan=str(len(cells) + 1)), id=detail_id, hidden=True)]


def _slug(*parts: str) -> str:
    """An element id made from parts that may hold any character."""
    return re.sub(r"[^A-Za-z0-9_-]", "-", "-".join(parts))


def _state_cell(item: dict) -> FT:
    """An item's status, with the reason it was noted or accepted."""
    reason = [P(item["reason"], cls="form-hint")] if item.get("reason") else []
    return Td(t(f"fixed_assets.recon_state.{item['state']}"), *reason)


def _mark_form(action: str, item: dict, *hidden: FT) -> FT:
    """Note an item or accept it with its reason and accounting effect, or open it again, on the page."""
    base = "fa-mark" + _slug(action, item["key"])

    def field(label: str, name: str, control: FT) -> FT:
        return Div(Label(label, cls="form-label", fr=f"{base}-{name}"), control, cls="form-group")

    state = Select(*[Option(t(f"fixed_assets.recon_state.{s}"), value=s, selected=s == item["state"])
                     for s in ("open", "noted", "accepted")], name="state", cls="form-input",
                   id=f"{base}-state")
    return Form(*hidden, Input(type="hidden", name="key", value=item["key"]),
                field(t("fixed_assets.status"), "state", state),
                *[field(label, name, _input(name, item.get(name), id=f"{base}-{name}"))
                  for label, name in ((t("fixed_assets.reason"), "reason"), (t("fixed_assets.recon_effect"), "effect"))],
                Div(Button(t("fixed_assets.save"), type="submit", cls="btn btn--primary btn--sm"), cls="form-actions"),
                hx_post=action, hx_swap="none", cls=_STACK)


def _recon_accounts_table(accounts: list[dict], currency: str) -> FT:
    rows = [Tr(Td(a["label"]), _money_td(a["ledger"], currency),
               _money_td(a["registered"], currency),
               _money_td(str(money_net(a["ledger"], a["registered"])), currency),
               Td(t(f"fixed_assets.recon_status.{_RECON_STATUS[a['status']]}"))) for a in accounts]
    table = Table(Thead(Tr(Th(t("fixed_assets.account")), _money_th(t("fixed_assets.recon_ledger")),
                           _money_th(t("fixed_assets.recon_registered")), _money_th(t("fixed_assets.difference")),
                           Th(t("fixed_assets.status")))),
                 Tbody(*rows), cls="data-table", id="fa-recon-accounts")
    return Div(table, cls="table-scroll-wrap")


_RECON_STATUS = {"Reconciled": "reconciled", "Differences acknowledged": "acknowledged",
                 "Differences open": "open"}
_RECON_ACTIONS = {"opening": lambda a, d: "/fixed-assets/opening", "intake": lambda a, d: "/fixed-assets/intake",
                  "ledger": lambda a, d: f"/accounting/ledger/{a['account']}",
                  "replace_source": lambda a, d: (f"/fixed-assets/assets/{d['asset_id']}/correct?field=replace_source"
                                                  if d.get("asset_id") else None)}


def _recon_cause(d: dict) -> str:
    return t(f"fixed_assets.recon_rule.{d['rule']}")


def _recon_next(a: dict, d: dict) -> FT | str:
    """The page that clears the difference, and the date the fix takes when its own is locked."""
    route = _RECON_ACTIONS.get(d.get("action") or "")
    href = route(a, d) if route else None
    if not href:
        return EMPTY
    when = [P(t("fixed_assets.recon_fix_from", day=d["fix_from"]), cls="form-hint")] if d.get("fix_from") else []
    return Div(A(t(f"fixed_assets.recon_action.{d['action']}"), href=safe_url(href)), *when)


def _difference_detail(a: dict, d: dict) -> FT:
    lines = "; ".join(_text(li.get("description")) for li in d["lines"]) or EMPTY
    form = "" if d["rule"] == 4 else _mark_form("/fixed-assets/reconciliation/acknowledge", d,
                                                 Input(type="hidden", name="amount", value=d["amount"]))
    return Div(_detail_table([(t("fixed_assets.recon_lines"), lines), (t("fixed_assets.recon_next"), _recon_next(a, d))]),
               form)


def _differences_table(accounts: list[dict], currency: str) -> FT:
    found = sorted(((a, d) for a in accounts for d in a["differences"]), key=lambda x: x[1]["date"], reverse=True)
    if not found:
        return P(t("fixed_assets.recon_no_differences"), cls="form-hint")
    rows = [row for a, d in found for row in _expandable(
        d["key"], [Td(d["date"]), Td(a["label"]), Td(_recon_cause(d)), _money_td(d["amount"], currency), _state_cell(d)],
        _difference_detail(a, d))]
    table = Table(Thead(Tr(Th(t("fixed_assets.date")), Th(t("fixed_assets.account")), Th(t("fixed_assets.recon_cause")),
                           _money_th(t("fixed_assets.amount")), Th(t("fixed_assets.status")), Th(""))),
                  Tbody(*rows), cls="data-table", id="fa-recon-differences")
    return Div(table, cls="table-scroll-wrap")


def _opening_table(accounts: list[dict], currency: str) -> FT:
    """Each asset account at the cutover: the ledger, the register and, in an import's
    review, what the import adds, with the difference left."""
    importing = any("importing" in a for a in accounts)
    rows = [Tr(Td(a["label"]), _money_td(a["ledger"], currency), _money_td(a["registered"], currency),
               *([_money_td(a["importing"], currency)] if importing else []),
               _money_td(a["difference"], currency)) for a in accounts]
    return Div(Table(Thead(Tr(Th(t("fixed_assets.account")), _money_th(t("fixed_assets.recon_ledger")),
                              _money_th(t("fixed_assets.recon_registered")),
                              *([_money_th(t("fixed_assets.importing"))] if importing else []),
                              _money_th(t("fixed_assets.difference")))),
                     Tbody(*rows), cls="data-table", id="fa-opening-accounts"), cls="table-scroll-wrap")


def _opening_actions(state: str | None, cutover: str) -> FT:
    """Finish, keep open or reopen; a refusal is said in the box above them with its way on."""
    def button(label: str, primary: bool = False, **body):
        return Button(label, type="button", cls="btn " + ("btn--primary" if primary else "btn--secondary"),
                      hx_post="/fixed-assets/opening/finish", hx_vals=json.dumps(body),
                      hx_target="#fa-opening-refusal", hx_swap="innerHTML")

    refusal = Div(id="fa-opening-refusal")
    if state:
        return Div(refusal, Div(P(t(f"fixed_assets.opening_state.{state}"), cls="settings-hint"),
                                button(t("fixed_assets.opening_reopen"), reopen="1"), cls="form-actions"))
    return Div(refusal, Div(button(t("fixed_assets.opening_finish"), primary=True),
                            button(t("fixed_assets.opening_keep_open"), keep_open="1"),
                            A(t("fixed_assets.record_opening_journal"), href=f"/accounting/journal/new?ts={cutover}",
                              cls="btn btn--secondary"), cls="form-actions"))


def _last_year(setup: dict) -> int:
    """The year before the company's today, the one a year end is usually about."""
    return date.fromisoformat(setup["today"]).year - 1


def _runs_table(items: list[dict], currency: str) -> FT:
    rows = [Tr(Td(A(r["month"], href=f"/fixed-assets/runs/{r['month']}")),
               Td(t(f"fixed_assets.run_status.{r['status']}")), _money_td(r.get("total"), currency)) for r in items]
    return Table(Thead(Tr(Th(t("fixed_assets.month")), Th(t("fixed_assets.status")), _money_th(t("label.total")))),
                 Tbody(*rows), cls="data-table", id="fa-runs")


async def _hx_write(token: str, method: str, path: str, body: dict, done: str, said: str) -> Response:
    """A plain write from a small form: on success go to ``done`` with a toast that ``said`` what changed, else say why."""
    try:
        await _send(token, method, path, body)
    except APIError as e:
        return Response(headers=toast_header(_error_text(e), "error", persist=True))
    return Response(headers={"HX-Redirect": done, **toast_header(said)})


def _class_select(classes: list[dict], value: str = "") -> FT:
    return _picker("class_id", [(c["id"], c["name"]) for c in classes], value, label=t("fixed_assets.class"))


def _asset_fields(kind: str, classes: list[dict], chart: list[dict], *, with_name: bool = True) -> list[FT]:
    """The fields of one kind. A shared field is kept, with what is typed in it, when
    :func:`_kind_tabs` changes the kind; a kind that does not use it (``shown`` False) holds it out of sight."""
    def shared(name: str, label: str, control: FT, shown: bool = True) -> FT:
        field = _field(label, control, id=f"fa-field-{name}", hx_preserve="true")
        return field if shown else Div(field, hidden=True)

    fields = []
    if with_name:
        fields.append(shared("name", t("fixed_assets.name"), _input("name", required=True)))
    fields.append(shared("class", t("fixed_assets.class"), _class_select(classes)))
    financial, opening = kind != "physical", kind == "opening"
    fields += [shared("date", t("fixed_assets.available_date"), _input("available_date", type_="date"), financial),
               shared("cost", t("fixed_assets.cost"), _input("cost", type_="number", step="any", min="0"), financial),
               *[shared(name, t(f"fixed_assets.{name}"), _input(name, "0", type_="number", step="any", min="0"), opening)
                 for name in OPENING_AMOUNTS[1:]]]
    if kind == "contributed":
        fields.append(_field(t("fixed_assets.credit_account"),
                             _picker("credit_account", _account_options(chart), label=t("fixed_assets.credit_account")),
                             t("fixed_assets.contributed_bill_hint")))
    return fields


def _tabs(base: str, param: str, current: str, choices, label_prefix: str, *, attrs: dict | None = None,
          **query) -> FT:
    """One button per choice, the current one highlighted, each passing its choice (after ``query``) in the URL."""
    return Div(*[A(t(f"{label_prefix}.{c}"), href=safe_url(f"{base}?{urlencode({**query, param: c})}"), **(attrs or {}),
                   cls="btn btn--sm " + ("btn--primary" if c == current else "btn--secondary")) for c in choices],
               cls="flex-row flex-wrap gap-sm mb-md")


def _kind_tabs(base: str, kind: str, kinds: tuple[str, ...]) -> FT:
    """The kinds an asset can be added as. A click swaps the enclosing #fa-kind in place."""
    return _tabs(base, "kind", kind, kinds, "fixed_assets.kind", attrs={
        "hx_boost": "true", "hx_target": "#fa-kind", "hx_select": "#fa-kind", "hx_swap": "outerHTML show:none",
        "hx_replace_url": "true"})


# ── Corrections ──────────────────────────────────────────────────────────────

_PRIOR_TREATMENTS = ("retained_earnings", "profit_and_loss")


def _correction_what(record: dict) -> str:
    return ", ".join(t(f"fixed_assets.correct_field.{k}") for k in record.get("changes") or {}) or EMPTY


def _correction_day(record: dict) -> str:
    return _text((record.get("applied_at") or record.get("requested_at") or "")[:10])


def _corrections_table(items: list[dict], *, with_asset: bool = True) -> FT:
    """Corrections newest first, each opening its own page."""
    rows = [Tr(Td(_correction_day(r)),
               *([Td(A(r.get("number") or EMPTY, href=f"/fixed-assets/assets/{r['asset_id']}"))] if with_asset else []),
               Td(A(_correction_what(r), href=f"/fixed-assets/corrections/{r['id']}")),
               Td(t(f"fixed_assets.classification.{r['classification']}") if r.get("classification") else EMPTY),
               Td(t(f"fixed_assets.correction_state.{r.get('state')}")))
            for r in items]
    return Table(Thead(Tr(Th(t("fixed_assets.date")), *([Th(t("fixed_assets.asset"))] if with_asset else []),
                          Th(t("fixed_assets.correction")), Th(t("fixed_assets.classification")),
                          Th(t("fixed_assets.status")))),
                 Tbody(*rows), cls="data-table", id="fa-corrections")


def _corrections_card(asset: dict, items: list[dict]) -> FT:
    correct = (A(t("fixed_assets.correct"), href=f"/fixed-assets/assets/{asset['id']}/correct",
                 cls="btn btn--sm btn--primary") if asset.get("status") == "active" else "")
    return Div(Div(H2(t("fixed_assets.corrections_title"), cls="section-title"), correct,
                   cls="flex-row flex-between settings-card-header"),
               P(t("fixed_assets.corrections_card_hint"), cls="settings-hint"),
               _corrections_table(items, with_asset=False) if items
               else P(t("fixed_assets.no_corrections"), cls="empty-state"),
               cls="detail-card section-card")


def _param_inputs(policy: dict, methods: list[dict]) -> list[FT]:
    """Each method's settings, filled from the asset's own where its method is that one, and
    shown only while that method is chosen."""
    groups = []
    for method in methods:
        key = method["key"]
        if not method["params_schema"]:
            continue
        current = (policy.get("params") or {}) if policy.get("method") == key else {}
        inputs = []
        for name, kind in method["params_schema"].items():
            field = f"params:{key}:{name}"
            if kind == "bool":
                inputs += [Input(type="hidden", name=f"{field}:flag", value="1"),
                           Label(Input(type="checkbox", name=field, value="true", checked=current.get(name) is True),
                                 t(f"fixed_assets.param.{name}"), cls="settings-toggle")]
            else:
                inputs.append(_field(t(f"fixed_assets.param.{name}"),
                                     _input(field, current.get(name), type_="number", step="any", min="0")))
        # The plain wrapper carries `hidden`, which the form group's own display would override.
        groups.append(Div(Div(_subhead(t("fixed_assets.params_for", method=_rule_label("method", key))),
                              *inputs, cls="form-group"), data_method=key, hidden=policy.get("method") != key))
    return groups


def _settings_fields(policy: dict, available: dict) -> list[FT]:
    def select(name: str, kind: str) -> FT:
        options = _rule_options(available[f"{kind}s"], kind, policy.get(name))
        return Select(*[Option(label, value=v, selected=v == policy.get(name)) for v, label in options.items()],
                      name=name, cls="form-input", aria_label=t(f"fixed_assets.{name}"),
                      **({"onchange": "this.form.querySelectorAll('[data-method]')"
                                      ".forEach(g=>{g.hidden=g.dataset.method!==this.value;})"} if name == "method" else {}))

    was = [Input(type="hidden", name=f"was:{k}", value=_blank(policy.get(k)))
           for k in ("method", "life_months", "residual_percent", "convention")]
    return [*was, Input(type="hidden", name="was:params", value=json.dumps(policy.get("params") or {})),
            _field(t("fixed_assets.method"), select("method", "method")),
            _field(t("fixed_assets.life_months"), _input("life_months", policy.get("life_months"), type_="number",
                                                        step="1", min="1")),
            _field(t("fixed_assets.residual_percent"), _input("residual_percent", policy.get("residual_percent"),
                                                             type_="number", step="0.01", min="0", max="100")),
            _field(t("fixed_assets.convention"), select("convention", "convention")),
            *_param_inputs(policy, available["methods"]),
            _field(t("fixed_assets.effective_month"), _month_input("effective_month"),
                   t("fixed_assets.effective_month_hint")),
            _field(t("fixed_assets.classification"),
                   Select(Option(t("fixed_assets.classification.estimate"), value="", selected=True),
                          Option(t("fixed_assets.classification.error"), value="error"),
                          name="classification", cls="form-input", aria_label=t("fixed_assets.classification")),
                   t("fixed_assets.classification_hint")),
            _field(t("fixed_assets.override_reason"), _input("override_reason"),
                   t("fixed_assets.override_reason_hint"))]


def _blank(value) -> str:
    return "" if value is None else str(value)


def _posting_fields() -> list[FT]:
    """How an error correction posts: its day, and where earlier years' effect goes."""
    return [_field(t("fixed_assets.posting_date"), _input("posting_date", type_="date"),
                   t("fixed_assets.correction_posting_hint")),
            _field(t("fixed_assets.prior_years"), Select(
                *[Option(t(f"fixed_assets.prior_years.{p}"), value=p, selected=p == "retained_earnings")
                  for p in _PRIOR_TREATMENTS], name="prior_years", cls="form-input",
                aria_label=t("fixed_assets.prior_years"))),
            _field(t("fixed_assets.immaterial_reason"), _input("immaterial_reason"),
                   t("fixed_assets.immaterial_reason_hint"))]


def _source_options(items: list[dict], currency: str) -> list[tuple[str, str]]:
    return [(s["source"], " ".join(x for x in (_source_name(s["source"], s.get("document_ref") or s.get("ref")),
                                               s.get("description") or "",
                                               fmt_money(s["amount"], currency) if s.get("amount") else "")
                                   if x)) for s in items]


def _error_fields(field: str, asset: dict, offer: dict, classes: list[dict], chart: list[dict],
                  intake: list[dict], currency: str) -> list[FT]:
    held = asset.get("sources") or []
    if field == "cost":
        controls = [_field(t("fixed_assets.cost"), _input("cost", asset.get("cost"), type_="number", step="any",
                                                          min="0"))]
    elif field == "available_date":
        controls = [_field(t("fixed_assets.available_date"), _input("available_date", asset.get("available_date"),
                                                                    type_="date"))]
    elif field == "class_id":
        controls = [_field(t("fixed_assets.class"), _class_select(classes, asset.get("class_id") or ""))]
    elif field == "opening_values":
        controls = [_field(t(f"fixed_assets.{k}"), _input(k, asset.get(k), type_="number", step="any", min="0"))
                    for k in OPENING_AMOUNTS]
    elif field == "maintenance":
        controls = [P(t("fixed_assets.maintenance_hint"), cls="settings-hint"),
                    _field(t("fixed_assets.expense_account"), _picker("expense_account", _account_options(chart),
                                                                      label=t("fixed_assets.expense_account")))]
    elif field == "replace_source":
        controls = [_field(t("fixed_assets.old_source"), _picker(
                        "old", _source_options([s for s in held if not s.get("linked")], currency),
                        label=t("fixed_assets.old_source"))),
                    _field(t("fixed_assets.new_source"), _picker(
                        "new", _source_options([ln for ln in intake if ln["kind"] == "acquisition"], currency),
                        label=t("fixed_assets.new_source")))]
    elif field == "link_source":
        controls = [_field(t("fixed_assets.source_line"), _picker(
            "source", _source_options(offer.get("sources") or [], currency), label=t("fixed_assets.source_line")),
            t("fixed_assets.link_source_hint"))]
    else:
        controls = [_field(t("fixed_assets.source_line"), _picker(
            "source", _source_options([s for s in held if s.get("linked")], currency),
            label=t("fixed_assets.source_line")))]
    return [*controls, *_posting_fields()]


# ── Tax books and the year end ───────────────────────────────────────────────

_TAX_FIGURES = ("opening", "additions", "disposals", "allowance", "closing")


def _chosen_regimes(setup: dict) -> list[dict]:
    """The tax regimes the company chose that a module it uses provides."""
    chosen = (setup.get("settings") or {}).get("tax_regimes") or []
    return [r for r in (setup.get("rules") or {}).get("tax_regimes") or [] if r["key"] in chosen]


def _no_tax_regime(setup: dict) -> FT:
    """What a tax surface shows while the company keeps no tax books: what that means, and
    where it changes. A regime comes from a localization module, so with none installed
    the way on is Modules; otherwise it is the choice in the fixed asset settings."""
    if (setup.get("rules") or {}).get("tax_regimes"):
        return empty_state_cta(t("fixed_assets.no_tax_regime"), t("fixed_assets.choose_tax_regime"),
                               "/settings/fixed-assets#fa-tax-regimes", hint=t("fixed_assets.no_tax_regime_effect"))
    return empty_state_cta(t("fixed_assets.no_tax_regime"), t("fixed_assets.open_modules"), "/modules",
                           hint=t("fixed_assets.no_tax_regime_install"))


def _tax_chooser(regimes: list[dict], regime: str, year: int, action: str) -> FT:
    return Form(Select(*[Option(r["label"], value=r["key"], selected=r["key"] == regime) for r in regimes],
                       name="regime", cls="form-input", aria_label=t("fixed_assets.tax_regime")),
                _input("year", year, type_="number", step="1", min="1900", aria_label=t("fixed_assets.year")),
                Button(t("fixed_assets.show"), type="submit", cls="btn btn--secondary"),
                method="get", action=safe_url(action), cls="flex-row")


def _tax_status(row: dict) -> FT | str:
    if row["status"] == "ok":
        return t("fixed_assets.tax_status.ok")
    return Span(t(f"fixed_assets.tax_status.{row['status']}"), *([" ", _text(row["reason"])] if row.get("reason") else []),
                cls="text-warning")


def _election_input(name: str, kind: str, value, label: str) -> FT:
    field = f"election.{name}"
    if kind == "bool":
        return Label(Input(type="checkbox", name=field, value="true", checked=value is True), " ", label)
    if kind == "decimal":
        return Label(label, " ", _input(field, value, type_="number", step="any", aria_label=label))
    return Label(label, " ", _input(field, value, aria_label=label))


def _tax_book_form(book: dict, row: dict) -> FT:
    """The asset's category and elections under the regime, changed on the page."""
    options = [(c["key"], c["label"]) for c in book["categories"]]
    path = f"/fixed-assets/tax-books/{row['asset_id']}/{book['regime']}?year={book['year']}"
    return Form(_picker("category", options, row.get("category") or "", label=t("fixed_assets.tax_category"),
                        empty="fixed_assets.tax_category_from_class"),
                *[_election_input(name, kind, (row.get("elections") or {}).get(name), book["election_labels"][name])
                  for name, kind in book["elections_schema"].items()],
                Button(t("fixed_assets.save"), type="submit", cls="btn btn--sm btn--secondary"),
                hx_post=path, hx_swap="none", cls="flex-row")


def _tax_rows_table(book: dict, currency: str) -> FT:
    editable = book["status"] == "open" and not book["read_only"]
    pooled = book["basis"] == "pool"
    figures = ("additions", "disposals") if pooled else _TAX_FIGURES
    head = [Th(t("fixed_assets.number")), Th(t("fixed_assets.name")), Th(t("fixed_assets.tax_category")),
            *([Th(t("fixed_assets.tax_pool"))] if pooled else []),
            *[_money_th(t(f"fixed_assets.tax_col.{f}")) for f in figures], Th(t("fixed_assets.status"))]
    rows = [Tr(Td(A(r["number"] or EMPTY, href=f"/fixed-assets/assets/{r['asset_id']}")), Td(_text(r.get("name"))),
               Td(_tax_book_form(book, r) if editable else _text(r.get("category_label"))),
               *([Td(_text(r.get("pool")))] if pooled else []),
               *[_money_td(r.get(f), currency) for f in figures], Td(_tax_status(r))) for r in book["rows"]]
    return Table(Thead(Tr(*head)), Tbody(*rows), cls="data-table", id="fa-tax-rows")


def _tax_pools_table(book: dict, currency: str) -> FT:
    rows = [Tr(Td(_text(p["key"])), Td(_text(p.get("category_label"))), Td(str(len(p["assets"])), cls="cell--number"),
               *[_money_td(p.get(f), currency) for f in _TAX_FIGURES], Td(_tax_status(p))) for p in book["pools"]]
    return Table(Thead(Tr(Th(t("fixed_assets.tax_pool")), Th(t("fixed_assets.tax_category")),
                          Th(t("fixed_assets.asset_count"), cls="cell--number"),
                          *[_money_th(t(f"fixed_assets.tax_col.{f}")) for f in _TAX_FIGURES],
                          Th(t("fixed_assets.status")))),
                 Tbody(*rows), cls="data-table", id="fa-tax-pools")


def _tax_year_actions(book: dict) -> FT | str:
    """Close the year, or reopen a closed one with the reason."""
    if book["read_only"]:
        return ""
    path = f"/fixed-assets/tax-years/{book['regime']}/{book['year']}"
    if book["status"] == "closed":
        return Form(_input("reason", placeholder=t("fixed_assets.reason"), aria_label=t("fixed_assets.reason")),
                    Button(t("fixed_assets.tax_year_reopen"), type="submit", cls="btn btn--secondary"),
                    hx_post=f"{path}/reopen", hx_swap="none", cls="flex-row", id="fa-tax-reopen")
    return Div(Button(t("fixed_assets.tax_year_close"), type="button", cls="btn btn--primary", hx_post=f"{path}/close",
                      hx_vals="{}", hx_swap="none"),
               A(t("fixed_assets.year_end_title"), href=f"/fixed-assets/year-end?year={book['year']}",
                 cls="btn btn--secondary"), cls="form-actions", id="fa-tax-close")


def _history_table(history: list[dict]) -> FT:
    rows = [Tr(Td(h["at"]), Td(t(f"fixed_assets.tax_history.{h['action']}")), Td(_text(h.get("reason"))))
            for h in history]
    return Table(Thead(Tr(Th(t("fixed_assets.date")), Th(t("fixed_assets.action")), Th(t("fixed_assets.reason")))),
                 Tbody(*rows), cls="data-table", id="fa-tax-history")


def _tax_book_body(form, schema: dict) -> dict:
    """A tax book row's form: the category (blank for the class's) and every election."""
    elections = {}
    for name, kind in schema.items():
        value = form.get(f"election.{name}")
        if kind == "bool":
            elections[name] = value == "true"
        elif value not in (None, ""):
            elections[name] = str(value)
    return {"category": str(form.get("category") or "") or None, "elections": elections}


def _year_end_status(report: dict, *, printed: bool = False) -> list:
    """Whether the year can close, or why the register has nothing to close for it."""
    dates = t("fixed_assets.tax_year_dates", start=report["start"], end=report["end"])
    if report["register"] == "unconfirmed":
        how = [] if printed else [" ", A(t("fixed_assets.ye_set_up"), href="/fixed-assets")]
        return [Strong(t("fixed_assets.ye_unconfirmed")), " ", dates, *how]
    if report["register"] == "before":
        return [Strong(t("fixed_assets.ye_before", cutover=report["cutover"])), " ", dates]
    return [Strong(t("fixed_assets.ye_ready" if report["ready"] else "fixed_assets.ye_not_ready")), " ", dates]


def _year_end_table(report: dict, currency: str, *, printed: bool = False) -> FT:
    if not report["items"]:
        nothing = [t("fixed_assets.ye_nothing")] if report["register"] == "kept" else []
        return P(*nothing, cls="form-hint", id="fa-ye-items")
    rows = []
    for i in report["items"]:
        lapsed = [P(t("fixed_assets.ye_lapsed"), cls="form-hint")] if i["lapsed"] else []
        if printed:
            status = Td(t(f"fixed_assets.recon_state.{i['state']}"), *([" ", i["at"]] if i.get("at") else []))
            rows.append(Tr(Td(i["label"]), _money_td(i.get("amount"), currency), status, Td(_text(i.get("reason"))),
                           Td(_text(i.get("effect")))))
        else:
            rows += _expandable(i["key"], [Td(A(i["label"], href=safe_url(i["href"])), *lapsed),
                                           _money_td(i.get("amount"), currency), _state_cell(i)],
                                _mark_form(f"/fixed-assets/year-end/{report['year']}/marks", i))
    head = [Th(t("fixed_assets.ye_item")), _money_th(t("fixed_assets.amount")), Th(t("fixed_assets.status")),
            *([Th(t("fixed_assets.reason")), Th(t("fixed_assets.recon_effect"))] if printed else [Th("")])]
    return Div(Table(Thead(Tr(*head)), Tbody(*rows), cls="data-table", id="fa-ye-items"), cls="table-scroll-wrap")


def _year_end_books(books: list[dict]) -> FT:
    rows = [Tr(Td(A(b["label"], href=f"/fixed-assets/tax-books?regime={b['regime']}&year={b['year']}")),
               Td(t(f"fixed_assets.tax_year_status.{b['status']}")),
               Td(_text(b.get("read_only_reason")))) for b in books]
    return Table(Thead(Tr(Th(t("fixed_assets.tax_regime")), Th(t("fixed_assets.status")), Th(t("fixed_assets.note")))),
                 Tbody(*rows), cls="data-table", id="fa-ye-books")


def _fair_value(value: str) -> str | None:
    """A fair value as written in a file, read as money text (money.money_number: thousands
    grouped in threes by commas or spaces, a decimal comma never read as another number); None if it is not
    an amount of zero or more."""
    amount = money_number(str(value))
    return str(amount) if amount is not None and amount >= 0 else None


async def _fair_value_lines(form) -> tuple[list[tuple[str, str, str]], str | None]:
    """(asset number, fair value, basis) for each line of the uploaded file, by column order
    under its header row, or the reason the file cannot be read."""
    file_obj = form.get("csv_file")
    if not hasattr(file_obj, "read"):
        return [], t("import.err_select_file")
    filename = getattr(file_obj, "filename", None) or "upload.csv"
    try:
        content = await tabular.read_upload_bytes(file_obj)
    except tabular.TabularError as exc:
        return [], t("import.err_read_file", file=filename, detail=str(exc))
    rows, _, err = await asyncio.to_thread(read_tabular_source, content, filename, header_row=0)
    if err:
        return [], str(err)
    lines = []
    for row in rows:
        cells = [str(v if v is not None else "").strip() for v in row.values()] + ["", "", ""]
        if cells[0]:
            lines.append((cells[0], cells[1], cells[2]))
    return lines, None


def _revalue_files_card(request: Request, class_id: str, report: dict | None) -> FT:
    """The valuer's report to keep on the class's assets, and a file to fill the fair values from."""
    base = f"/fixed-assets/classes/{quote(class_id, safe=':')}/revalue"
    kept = ""
    if report:
        kept = Div(P(t("fixed_assets.valuer_report_attached", name=report["filename"], count=len(report["files"]))),
                   Form(Input(type="hidden", name="files", value=json.dumps(report["files"])),
                        Button(t("fixed_assets.valuer_report_remove"), type="submit", cls="btn btn--sm btn--secondary"),
                        hx_post=f"{base}/report/remove", hx_swap="none", cls="inline-form"),
                   cls="flash flash--success")
    report_form = Form(_field(t("fixed_assets.valuer_report"),
                              Input(type="file", name="file", cls="form-input", aria_label=t("fixed_assets.valuer_report")),
                              t("fixed_assets.valuer_report_hint")),
                       Button(t("fixed_assets.valuer_report_upload"), type="submit", cls="btn btn--secondary"),
                       method="post", action=safe_url(_page_company_action(request, f"{base}/report")), enctype="multipart/form-data", cls=_STACK)
    values_form = Form(_field(t("fixed_assets.fair_values_file"),
                              Input(type="file", name="csv_file", accept=TABLE_ACCEPT, cls="form-input",
                                    aria_label=t("fixed_assets.fair_values_file")),
                              t("fixed_assets.fair_values_file_hint")),
                       Button(t("fixed_assets.fair_values_upload"), type="submit", cls="btn btn--secondary"),
                       method="post", action=f"{base}/fair-values", enctype="multipart/form-data", cls=_STACK)
    return Div(kept, report_form, Hr(), values_form, cls="settings-card", id="fa-revalue-files")


def setup_ui_routes(app) -> None:
    """Register the fixed assets pages into the FastHTML app."""

    @app.get("/fixed-assets")
    async def register_page(request: Request, q: str = "", class_id: str = "", page: int = 1,
                            per_page: int = PER_PAGE):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        page, per_page = max(page, 1), min(max(per_page, 1), 500)
        try:
            setup, currency = await _context(token)
            if not setup["started"]:
                return await _page(request, page_header(t("fixed_assets.title")), _start_panel(currency),
                                   title_key="fixed_assets.title")
            classes = (await api.fixed_assets_get(token, "/classes", {"include_archived": "true"}))["items"]
            params = {k: v for k, v in {"q": q, "class_id": class_id}.items() if v}
            found = await api.fixed_assets_get(token, "/assets", {**params, "limit": per_page,
                                                                   "offset": (page - 1) * per_page})
            held = (await api.fixed_assets_get(token, "/attention"))["items"]
            due = (await api.fixed_assets_get(token, "/reviews"))["items"]
            upkeep_due = (await api.fixed_assets_get(token, "/reminders"))["items"]
        except APIError as e:
            return await _refused(request, e, "fixed_assets.title")
        notice = _first_period_card(setup["first_period"]) if setup.get("first_period") else ""
        if not notice:
            try:
                report = await api.fixed_assets_get(token, "/reconciliation")
                notice = _recon_banner() if report["status"] == "Differences open" else ""
            except APIError:
                notice = ""  # The reconciliation is shown to those who manage accounting.
        actions = (A(t("fixed_assets.reports_title"), href="/fixed-assets/reports", cls="btn btn--secondary"),
                   A(t("fixed_assets.runs_title"), href="/fixed-assets/runs", cls="btn btn--secondary"),
                   A(t("fixed_assets.register_from_bills"), href="/fixed-assets/intake", cls="btn btn--secondary"),
                   A(t("fixed_assets.add_asset"), href="/fixed-assets/assets/new", cls="btn btn--primary"),
                   _more_menu(*[A(t(key), href=safe_url(href), cls="row-menu-item") for key, href in (
                       ("fixed_assets.year_end_title", "/fixed-assets/year-end"),
                       ("fixed_assets.corrections_title", "/fixed-assets/corrections"),
                       ("fixed_assets.checks_title", "/fixed-assets/checks"),
                       ("fixed_assets.import_register", "/fixed-assets/import"))]))
        if not found["items"] and not params:
            body = Div(empty_state_cta(t("fixed_assets.empty"), t("fixed_assets.register_from_bills"),
                                       "/fixed-assets/intake", hint=t("fixed_assets.empty_hint"),
                                       more=(A(t("fixed_assets.add_asset"), href="/fixed-assets/assets/new",
                                               cls="btn btn--secondary"),)))
        elif not found["items"]:
            body = P(t("fixed_assets.no_match"), cls="empty-state")
        else:
            body = Div(_register_toolbar(), _register_table(found["items"], _class_names(classes), currency),
                       pagination(page, found["total"], per_page, "/fixed-assets", urlencode(params)))
        return await _page(request, page_header(t("fixed_assets.title"), *actions),
                           P(t("fixed_assets.register_hint"), cls="settings-hint"), _class_accounts_banner(classes), notice,
                           _attention_card(held) if held else "", _reviews_due_card(due) if due else "",
                           due_soon_card(upkeep_due) if upkeep_due else "",
                           _filters(q, class_id, [c for c in classes if not c.get("archived")]),
                           Div(body, id="fa-register-body"), title_key="fixed_assets.title")

    @app.post("/fixed-assets/start")
    async def start(request: Request):
        token = _token(request)
        if not token:
            return Response(status_code=401)
        try:
            await _send(token, "POST", "/start", {})
        except APIError as e:
            return Response(headers=toast_header(_error_text(e), "error", persist=True))
        return Response(headers={"HX-Redirect": "/fixed-assets"})

    @app.get("/fixed-assets/intake")
    async def intake_page(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        try:
            _, currency = await _context(token)
            items = (await api.fixed_assets_get(token, "/intake"))["items"]
        except APIError as e:
            return await _refused(request, e, "fixed_assets.intake_title")
        crumbs = breadcrumbs([(t("fixed_assets.title"), "/fixed-assets"), (t("fixed_assets.intake_title"), None)])
        if not items:
            body = empty_state_cta(t("fixed_assets.intake_empty"), t("fixed_assets.view_all"), "/fixed-assets")
        else:
            # A depreciation line is not an asset: it is linked to the assets it depreciated.
            rows = [Tr(Td(_text(ln.get("date"))),
                       Td(A(_source_name(ln["source"], ln.get("document_ref")), href=safe_url(ln["href"]))),
                       Td(t(f"fixed_assets.line_kind.{ln['kind']}")),
                       Td(_text(ln.get("description"))), Td(_text(ln.get("account_label"))),
                       Td(_text(ln.get("quantity")), cls="cell--number"), _money_td(ln.get("amount"), currency),
                       Td(A(t("fixed_assets.deal_with_line" if ln["kind"] == "acquisition"
                              else "fixed_assets.line_action.link-depreciation"), cls="btn btn--sm btn--primary",
                            href=f"/fixed-assets/intake/line?{urlencode({'source': ln['source']})}")))
                    for ln in items]
            body = Table(Thead(Tr(Th(t("fixed_assets.date")), Th(t("fixed_assets.document")),
                                  Th(t("fixed_assets.line_kind_title")),
                                  Th(t("fixed_assets.description")), Th(t("fixed_assets.account")),
                                  Th(t("fixed_assets.quantity"), cls="cell--number"),
                                  _money_th(t("fixed_assets.amount")), Th(""))),
                         Tbody(*rows), cls="data-table")
        return await _page(request, crumbs, page_header(t("fixed_assets.intake_title")),
                           P(t("fixed_assets.intake_hint"), cls="settings-hint"), body,
                           title_key="fixed_assets.intake_title")

    @app.get("/fixed-assets/intake/line")
    async def line_page(request: Request, source: str = "", action: str = ""):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        try:
            _, currency = await _context(token)
            items = (await api.fixed_assets_get(token, "/intake"))["items"]
            classes = (await api.fixed_assets_get(token, "/classes"))["items"]
            assets = (await api.fixed_assets_get(token, "/assets", {"limit": 500}))["items"]
            chart = (await api.get_chart(token)).get("items") or []
        except APIError as e:
            return await _refused(request, e, "fixed_assets.intake_title")
        crumbs = breadcrumbs([(t("fixed_assets.title"), "/fixed-assets"),
                              (t("fixed_assets.intake_title"), "/fixed-assets/intake"),
                              (t("fixed_assets.line_title"), None)])
        line = next((ln for ln in items if ln["source"] == source), None)
        if line is None:
            try:
                claim = (await api.fixed_assets_get(token, "/source-line", {"source": source})).get("claim") or {}
            except APIError:
                claim = {}
            registered = list(zip(claim.get("asset_ids") or [], claim.get("numbers") or []))
            if registered:
                links = [A(number, href=f"/fixed-assets/assets/{quote(asset_id, safe=':')}") for asset_id, number in registered]
                return await _page(request, crumbs, page_header(t("fixed_assets.line_title")), Div(
                    P(t("fixed_assets.line_registered", description=_text(claim.get("description"))), " ",
                      *[x for i, link in enumerate(links) for x in ((", ", link) if i else (link,))]),
                    cls="detail-card section-card"), title_key="fixed_assets.line_title")
            return await _page(request, crumbs, page_header(t("fixed_assets.line_title")),
                               empty_state_cta(t("fixed_assets.line_gone"), t("fixed_assets.view_lines"),
                                               "/fixed-assets/intake"),
                               title_key="fixed_assets.line_title")
        summary = Div(P(Strong(_text(line.get("description"))), " ",
                        _source_name(line["source"], line.get("document_ref")), " ", _text(line.get("date"))),
                      P(t("fixed_assets.account"), ": ", _text(line.get("account_label")), " ",
                        t("fixed_assets.amount"), ": ", _money(line.get("amount"), currency)),
                      cls="detail-card section-card")
        hidden = Input(type="hidden", name="source", value=source)
        manual = line["source"].startswith(MANUAL_PREFIX)
        def line_tabs(choices: list[str], current: str) -> FT:
            return _tabs("/fixed-assets/intake/line", "action", current, choices, "fixed_assets.line_action", source=source)

        if line["kind"] != "acquisition":
            choices = ["link-depreciation"] + (["keep-line"] if manual and line["kind"] == "depreciation" else [])
            action = action if action in choices else choices[0]
            if action == "keep-line":
                form = _op_form("keep-line", hidden, P(t("fixed_assets.keep_line_hint"), cls="settings-hint"),
                                _field(t("fixed_assets.reason"), _input("reason", required=True)))
            else:
                active = [a for a in assets if a.get("status") == "active"]
                shares = [_field(f"{a['number']} {a.get('name') or ''}",
                                 _input(f"share:{a['id']}", type_="number", step="any", min="0")) for a in active]
                form = _op_form("link-depreciation", hidden, P(t("fixed_assets.link_hint"), cls="settings-hint"),
                                *(shares or [P(t("fixed_assets.no_active_assets"), cls="empty-state")]))
            return await _page(request, crumbs, page_header(t("fixed_assets.line_title")), summary,
                               line_tabs(choices, action) if len(choices) > 1 else "", form,
                               title_key="fixed_assets.line_title")
        choices = ["register", "expense", "maintenance"] + (["not-acquisition"] if manual else [])
        action = action if action in choices else "register"
        tabs = line_tabs(choices, action)
        if action == "not-acquisition":
            form = _op_form("not-acquisition", hidden,
                            _field(t("fixed_assets.reason"), _input("reason", required=True),
                                   t("fixed_assets.reason_hint")))
        elif action in ("expense", "maintenance"):
            fields = [hidden, Input(type="hidden", name="mode", value=action),
                      _field(t("fixed_assets.expense_account"),
                             _picker("expense_account", _account_options(chart),
                                     label=t("fixed_assets.expense_account")))]
            if action == "maintenance":
                fields.append(_field(t("fixed_assets.asset"), _picker(
                    "asset_id", [(a["id"], f"{a['number']} {a.get('name') or ''}") for a in assets
                                 if a.get("status") == "active"], label=t("fixed_assets.asset"))))
            form = _op_form("register", *fields)
        else:
            quantity = line.get("quantity") or "1"
            modes = [Label(Input(type="radio", name="mode", value="separate", checked=True),
                           t("fixed_assets.mode.separate", quantity=quantity), cls="settings-toggle"),
                     Label(Input(type="radio", name="mode", value="quantity"),
                           t("fixed_assets.mode.quantity", quantity=quantity), cls="settings-toggle")]
            threshold = line.get("below_threshold")
            form = _op_form("register", hidden,
                            *([P(t("fixed_assets.below_threshold"), cls="flash flash--warning")] if threshold else []),
                            _field(t("fixed_assets.name"), _input("name", line.get("description"))),
                            _field(t("fixed_assets.class"), _class_select(classes)),
                            _field(t("fixed_assets.available_date"), _input("available_date", line.get("date"),
                                                                            type_="date")),
                            *(modes if str(quantity) not in ("1", "1.0", "1.00") else []))
        return await _page(request, crumbs, page_header(t("fixed_assets.line_title")), summary, tabs, form,
                           title_key="fixed_assets.line_title")

    @app.post("/fixed-assets/op/{action}/{step}")
    async def operate(request: Request, action: str, step: str):
        token = _token(request)
        if not token:
            return Response(status_code=401)
        if action not in _OPERATIONS or step not in ("review", "confirm"):
            return Response(status_code=404)
        path_of, body_of, done_href = _OPERATIONS[action]
        form = await request.form()
        body = {**body_of(form), "op_key": str(form.get(OP_KEY_FIELD) or "")}
        if step == "review":
            body["preview"] = True
        else:
            body["fingerprint"] = str(form.get("fingerprint") or "")
        try:
            result = await _send(token, "POST", path_of(form), body)
            _, currency = await _context(token)
        except APIError as e:
            return Div(await _error_box(request, e),
                       *([_step(action, "review", t("fixed_assets.review_again"), "btn btn--primary",
                                "closest #fa-preview")] if step == "confirm" else []),
                       id="fa-preview")
        if step == "review":
            return _preview(action, result, currency)
        return Response(headers={"HX-Redirect": done_href(result, form),
                                 **toast_header(t(f"fixed_assets.toast.{action.replace('-', '_')}"))})

    @app.get("/fixed-assets/assets/new")
    async def new_asset_page(request: Request, kind: str = "opening"):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        kinds = ("opening", "contributed", "physical")
        kind = kind if kind in kinds else "opening"
        try:
            await _context(token)
            classes = (await api.fixed_assets_get(token, "/classes"))["items"]
            chart = (await api.get_chart(token)).get("items") or [] if kind == "contributed" else []
        except APIError as e:
            return await _refused(request, e, "fixed_assets.add_asset")
        crumbs = breadcrumbs([(t("fixed_assets.title"), "/fixed-assets"), (t("fixed_assets.add_asset"), None)])
        form = _op_form("add-asset", Input(type="hidden", name="kind", value=kind),
                        P(t(f"fixed_assets.kind_hint.{kind}"), cls="settings-hint"),
                        *_asset_fields(kind, classes, chart))
        # A paid supplier belongs on a bill, where tax and the supplier balance are kept.
        bill = (Div(P(t("fixed_assets.paid_supplier_hint"), cls="settings-hint"),
                    Button(t("fixed_assets.enter_bill"), hx_post="/docs/create-blank?type=bill", hx_swap="none",
                           cls="btn btn--sm btn--secondary write-only"), cls="mb-md")
                if kind == "contributed" else "")
        return await _page(request, crumbs, page_header(t("fixed_assets.add_asset")),
                           Div(_kind_tabs("/fixed-assets/assets/new", kind, kinds), bill, form, id="fa-kind"),
                           title_key="fixed_assets.add_asset")

    @app.get("/fixed-assets/assets/{asset_id}")
    async def asset_page(request: Request, asset_id: str, kind: str = "opening"):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        try:
            setup, currency = await _context(token)
            asset = await api.fixed_assets_get(token, f"/assets/{quote(asset_id, safe=':')}")
            listed = await api.fixed_assets_get(token, f"/assets/{quote(asset_id, safe=':')}/movements")
            movements = listed["items"]
            # Movements come newest first; the first one, which says how the asset came in, may be past this page.
            first = (movements[-1] if movements else None) if listed["total"] <= len(movements) else (
                await api.fixed_assets_get(token, f"/assets/{quote(asset_id, safe=':')}/movements",
                                           {"limit": 1, "offset": listed["total"] - 1}))["items"][0]
            classes = (await api.fixed_assets_get(token, "/classes", {"include_archived": "true"}))["items"]
            fixes = (await api.fixed_assets_get(token, "/corrections", {"asset_id": asset_id}))["items"]
            sale = (await api.fixed_assets_get(token, f"/assets/{quote(asset_id, safe=':')}/sale")
                    if asset.get("sale") else {})
            components = (await api.fixed_assets_get(token, f"/assets/{quote(asset_id, safe=':')}/components"))["items"]
            reviews = ((await api.fixed_assets_get(token, f"/assets/{quote(asset_id, safe=':')}/reviews"))["items"]
                       if asset.get("review_due") else [])
            whole = (await api.fixed_assets_get(token, f"/assets/{quote(asset['parent_id'], safe=':')}")
                     if asset.get("parent_id") else None)
            locations = ({loc["id"]: loc["name"] for loc in (await api.get_locations(token))["items"]}
                         if asset.get("placements") else {})
            members = await _members(token)
            physical = await physical_cards(request, token, asset)
            upkeep = await upkeep_card(token, asset, members, currency, setup["today"])
        except APIError as e:
            return await _refused(request, e, "fixed_assets.title")
        crumbs = breadcrumbs([(t("fixed_assets.title"), "/fixed-assets"), (asset["number"], None)])
        undo = _op_form("undo-asset", Input(type="hidden", name="asset_id", value=asset_id),
                        P(t("fixed_assets.undo_hint"), cls="settings-hint"), *_undo_refused(asset, "registration"),
                        review_label=t("fixed_assets.undo"))
        extra: list[FT] = []
        if asset.get("status") == "physical":
            kinds = ("opening", "contributed")
            kind = kind if kind in kinds else "opening"
            chart = []
            if kind == "contributed":
                try:
                    chart = (await api.get_chart(token)).get("items") or []
                except APIError:
                    chart = []
            extra = [Div(H2(t("fixed_assets.add_financial_details"), cls="section-title"),
                         _kind_tabs(f"/fixed-assets/assets/{asset_id}", kind, kinds),
                         _op_form("financial-details", Input(type="hidden", name="asset_id", value=asset_id),
                                  Input(type="hidden", name="kind", value=kind),
                                  *_asset_fields(kind, classes, chart, with_name=False)),
                         cls="detail-card section-card", id="fa-kind")]
        if asset.get("status") == "active":
            from celerp_fixed_assets.calc import rules

            cls = next((c for c in classes if c["id"] == asset.get("class_id")), {})
            if getattr(rules.registry().rules["method"].get(cls.get("method")), "uses_readings", False):
                extra.append(_readings_card(asset))
            extra.append(_skips_card(asset))
        if asset.get("review_due"):
            extra.append(_reviews_card(asset, reviews, currency, setup["today"]))
        if components:
            extra.append(_components_card(asset, components, currency))
        if asset.get("status") == "active" or fixes:
            extra.append(_corrections_card(asset, fixes))
        if asset.get("status") != "physical":
            extra.append(_placement_card(asset, locations))
        if asset.get("transferred_from"):
            extra.append(_transferred_from_card(asset, currency))
        if asset.get("undoable"):
            extra.append(_undo_latest_card(asset))
        title = f"{asset['number']} {asset.get('name') or ''}".strip()
        actions: tuple = ()
        if asset.get("status") == "active" and sale.get("state") != "pending":
            base = f"/fixed-assets/assets/{asset_id}"
            actions = ((A(t("fixed_assets.place_in_service"), href=f"{base}/place-in-service", cls="btn btn--primary"),)
                       if asset.get("under_construction") else
                       (A(t("fixed_assets.remeasure"), href=f"{base}/remeasure", cls="btn btn--secondary"),
                        A(t("fixed_assets.sell"), href=f"{base}/sell", cls="btn btn--secondary"),
                        A(t("fixed_assets.dispose"), href=f"{base}/dispose", cls="btn btn--secondary"))) + (
                _more_menu(*[A(t(f"fixed_assets.{key}"), href=f"{base}/{path}", cls="row-menu-item")
                             for key, path in (("add_to_asset", "add"), ("move", "move"),
                                               ("reclassify", "reclassify"), ("transfer", "transfer"))]),)
        parent = (P(t("fixed_assets.component_of"), " ",
                    A(f"{whole['number']} {whole.get('name') or ''}".strip(), href=f"/fixed-assets/assets/{whole['id']}"),
                    cls="settings-hint") if whole else "")
        return await _page(request, crumbs, page_header(title, *actions), parent,
                           _exception_card(asset, currency) if asset.get("exception") else "",
                           _sale_card(asset, sale, currency, setup["today"]),
                           _disposal_card(asset, movements, currency),
                           Div(_details_card(asset, members),
                               _figures_card(asset, _class_names(classes).get(asset.get("class_id")), currency),
                               cls="detail-grid"),
                           _depreciation_card(asset, currency) if asset.get("status") not in ("physical", "undone") else "",
                           "" if asset.get("transferred_from") else _sources_card(asset, first, currency), *physical, upkeep, *extra,
                           Div(H2(t("fixed_assets.movements"), cls="section-title"),
                               _movements_table(movements, currency), cls="detail-card section-card"),
                           Div(H2(t("fixed_assets.undo"), cls="section-title"), undo,
                               cls="detail-card section-card write-only") if asset.get("status") != "undone" else "",
                           title_key="fixed_assets.title")

    async def _asset_field_cell(token: str, asset_id: str, field: str) -> FT:
        asset = await api.fixed_assets_get(token, f"/assets/{quote(asset_id, safe=':')}")
        return _asset_cell(asset, field, await _members(token) if field == RESPONSIBLE else {})

    @app.get("/fixed-assets/assets/{asset_id}/field/{field}/edit")
    async def asset_field_edit(request: Request, asset_id: str, field: str):
        token = _token(request)
        if not token or field not in _EDITABLE:
            return P(t("fixed_assets.error"), cls="cell-error")
        try:
            asset = await api.fixed_assets_get(token, f"/assets/{quote(asset_id, safe=':')}")
            members = await _members(token) if field == RESPONSIBLE else None
        except APIError as e:
            return P(_error_text(e), cls="cell-error")
        url = f"/fixed-assets/assets/{quote(asset_id, safe=':')}/field/{field}"
        choice = ({"cell_type": "select", "options": list(members), "label_map": members, "searchable": True}
                  if members is not None else {"cell_type": "text"})
        return editable_cell(asset_id, field, asset.get(field), patch_url=url, restore_url=f"{url}/display",
                             aria_label=t(f"fixed_assets.{field}"), **choice)

    @app.get("/fixed-assets/assets/{asset_id}/field/{field}/display")
    async def asset_field_display(request: Request, asset_id: str, field: str):
        token = _token(request)
        if not token or field not in _EDITABLE:
            return P(t("fixed_assets.error"), cls="cell-error")
        try:
            return await _asset_field_cell(token, asset_id, field)
        except APIError as e:
            return P(_error_text(e), cls="cell-error")

    @app.patch("/fixed-assets/assets/{asset_id}/field/{field}")
    async def asset_field_patch(request: Request, asset_id: str, field: str):
        token = _token(request)
        if not token or field not in _EDITABLE:
            return P(t("fixed_assets.error"), cls="cell-error")
        form = await request.form()
        value = str(form.get("value", "")).strip() or None
        path = f"/assets/{quote(asset_id, safe=':')}"
        try:
            asset = await api.fixed_assets_get(token, path)
            asset = await _send(token, "PATCH", path, {
                "changes": {field: value}, "previous": {field: asset.get(field)}})
            members = await _members(token) if field == RESPONSIBLE else {}
        except APIError as e:
            return Td(P(_error_text(e), cls="cell-error"))
        return _asset_cell(asset, field, members)

    @app.post("/fixed-assets/assets/{asset_id}/skip")
    async def skip_month(request: Request, asset_id: str):
        token = _token(request)
        if not token:
            return Response(status_code=401)
        form = await request.form()
        return await _hx_write(token, "POST", f"/assets/{quote(asset_id, safe=':')}/skip",
                               {"month": str(form.get("month") or ""), "reason": str(form.get("reason") or "")},
                               f"/fixed-assets/assets/{asset_id}", t("fixed_assets.toast.month_skipped"))

    @app.delete("/fixed-assets/assets/{asset_id}/skip/{month}")
    async def withdraw_skip(request: Request, asset_id: str, month: str):
        token = _token(request)
        if not token:
            return Response(status_code=401)
        return await _hx_write(token, "DELETE", f"/assets/{quote(asset_id, safe=':')}/skip/{quote(month, safe='')}",
                               {}, f"/fixed-assets/assets/{asset_id}", t("fixed_assets.toast.skip_withdrawn"))

    @app.post("/fixed-assets/assets/{asset_id}/readings")
    async def record_reading(request: Request, asset_id: str):
        token = _token(request)
        if not token:
            return Response(status_code=401)
        form = await request.form()
        return await _hx_write(token, "POST", f"/assets/{quote(asset_id, safe=':')}/readings",
                               {"period": str(form.get("period") or ""), "units": str(form.get("units") or "")},
                               f"/fixed-assets/assets/{asset_id}", t("fixed_assets.toast.reading_recorded"))

    @app.post("/fixed-assets/first-period")
    async def confirm_first_period(request: Request):
        token = _token(request)
        if not token:
            return Response(status_code=401)
        form = await request.form()
        back = str(form.get("back") or "")
        return await _hx_write(token, "PATCH", "/settings",
                               {"first_managed_period": str(form.get("first_managed_period") or "")},
                               back if back.startswith("/fixed-assets/") else "/fixed-assets",
                               t("fixed_assets.toast.first_period_confirmed"))

    @app.get("/fixed-assets/reconciliation")
    async def reconciliation_page(request: Request, at: str = ""):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        try:
            setup, currency = await _context(token)
            if not setup["started"]:
                return RedirectResponse("/fixed-assets", status_code=302)
            report = await api.fixed_assets_get(token, "/reconciliation", {"at": at} if at else None)
        except APIError as e:
            return await _refused(request, e, "fixed_assets.recon_title")
        crumbs = breadcrumbs([(t("fixed_assets.title"), "/fixed-assets"), (t("fixed_assets.recon_title"), None)])
        when = Div(Form(Label(t("fixed_assets.recon_at"), fr="fa-recon-at", cls="form-label"),
                        Input(type="date", name="at", id="fa-recon-at", value=report["at"], min=report["cutover"],
                              cls="date-input", onkeydown="if(event.key==='Escape'){this.blur();}"),
                        Button(t("fixed_assets.filter"), type="submit", cls="btn btn--secondary btn--sm"),
                        method="get", action="/fixed-assets/reconciliation", cls="date-custom-form"),
                   cls="date-filter-bar")
        errors = Div(H3(t("fixed_assets.recon_errors")),
                     Ul(*[Li(t("fixed_assets.recon_error", account=e["label"],
                                held=_money(e["held"], currency), registered=_money(e["registered"], currency)))
                          for e in report["errors"]], cls="error-list"),
                     cls="flash flash--error", id="fa-recon-errors") if report["errors"] else ""
        return await _page(request, crumbs, page_header(t("fixed_assets.recon_title"),
                                                        A(t("fixed_assets.opening_title"), href="/fixed-assets/opening",
                                                              cls="btn btn--secondary")),
                           P(t("fixed_assets.recon_hint", cutover=report["cutover"]), cls="settings-hint"), when,
                           P(Strong(t(f"fixed_assets.recon_status.{_RECON_STATUS[report['status']]}")), id="fa-recon-status"),
                           errors, H2(t("fixed_assets.recon_accounts"), cls="section-title"),
                           _recon_accounts_table(report["accounts"], currency),
                           H2(t("fixed_assets.recon_differences"), cls="section-title"),
                           _differences_table(report["accounts"], currency), title_key="fixed_assets.recon_title")

    @app.post("/fixed-assets/reconciliation/acknowledge")
    async def acknowledge_difference(request: Request):
        token = _token(request)
        if not token:
            return Response(status_code=401)
        form = await request.form()
        return await _hx_write(token, "POST", "/reconciliation/acknowledge",
                               {k: str(form.get(k) or "") for k in ("key", "amount", "state", "reason", "effect")},
                               "/fixed-assets/reconciliation", t("fixed_assets.toast.difference_noted"))

    @app.get("/fixed-assets/opening")
    async def opening_page(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        try:
            setup, currency = await _context(token)
            if not setup["started"]:
                return RedirectResponse("/fixed-assets", status_code=302)
            shown = await api.fixed_assets_get(token, "/opening")
        except APIError as e:
            return await _refused(request, e, "fixed_assets.opening_title")
        crumbs = breadcrumbs([(t("fixed_assets.title"), "/fixed-assets"), (t("fixed_assets.opening_title"), None)])
        return await _page(request, crumbs, page_header(t("fixed_assets.opening_title"),
                                                        A(t("fixed_assets.add_asset"), href="/fixed-assets/assets/new",
                                                              cls="btn btn--secondary")),
                           P(t("fixed_assets.opening_hint", cutover=shown["cutover"]), cls="settings-hint"),
                           _opening_table(shown["accounts"], currency), _opening_actions(shown["state"], shown["cutover"]),
                           title_key="fixed_assets.opening_title")

    @app.post("/fixed-assets/opening/finish")
    async def finish_opening(request: Request):
        token = _token(request)
        if not token:
            return Response(status_code=401)
        form = await request.form()
        try:
            await _send(token, "POST", "/opening/finish",
                                        {k: True for k in ("keep_open", "reopen") if form.get(k)})
        except APIError as e:
            return await _error_box(request, e)
        said = "reopen" if form.get("reopen") else "keep_open" if form.get("keep_open") else "finish"
        return Response(headers={"HX-Redirect": "/fixed-assets/opening",
                                 **toast_header(t(f"fixed_assets.toast.opening_{said}"))})

    @app.get("/fixed-assets/runs")
    async def runs_page(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        try:
            setup, currency = await _context(token)
            if not setup["started"]:
                return RedirectResponse("/fixed-assets", status_code=302)
            listed = await api.fixed_assets_get(token, "/runs")
        except APIError as e:
            return await _refused(request, e, "fixed_assets.runs_title")
        crumbs = breadcrumbs([(t("fixed_assets.title"), "/fixed-assets"), (t("fixed_assets.runs_title"), None)])
        items = listed["items"]
        upcoming = listed["next"]
        if upcoming is None:
            # No month can be run until the first managed period is confirmed.
            return await _page(request, crumbs, page_header(t("fixed_assets.runs_title")),
                               _first_period_card(setup["first_period"], back=request.url.path),
                               title_key="fixed_assets.runs_title")
        closed = (Div(refusal_text({"message": "", "message_key": "fixed_assets.err_no_month_to_run", "params": upcoming}),
                      cls="flash flash--info", id="fa-run-opens")
                  if upcoming["opens"] else "")
        form = _op_form("run", _field(t("fixed_assets.run_through"),
                                      _month_input("month", upcoming["month"], required=True),
                                      t("fixed_assets.run_through_hint")))
        body = _runs_table(items, currency) if items else "" if closed else empty_state_cta(t("fixed_assets.runs_empty"))
        mode = t(f"fixed_assets.run_mode.{setup['settings']['run_mode']}")
        return await _page(request, crumbs, page_header(t("fixed_assets.runs_title")),
                           P(t("fixed_assets.runs_hint", mode=mode, day=setup["settings"]["run_day"]),
                             " ", A(t("fixed_assets.settings_title"), href="/settings/fixed-assets"),
                             cls="settings-hint"),
                           closed, form, body, title_key="fixed_assets.runs_title")

    @app.get("/fixed-assets/runs/{month}")
    async def run_page(request: Request, month: str):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        try:
            _, currency = await _context(token)
            items = (await api.fixed_assets_get(token, "/runs"))["items"]
        except APIError as e:
            return await _refused(request, e, "fixed_assets.runs_title")
        record = next((r for r in items if r["month"] == month), None)
        if record is None:
            crumbs = breadcrumbs([(t("fixed_assets.title"), "/fixed-assets"), (t("fixed_assets.runs_title"), None)])
            return await _page(request, crumbs, page_header(t("fixed_assets.runs_title")),
                               empty_state_cta(t("fixed_assets.run_missing"), t("fixed_assets.view_runs"),
                                               "/fixed-assets/runs"),
                               title_key="fixed_assets.runs_title")
        crumbs = breadcrumbs([(t("fixed_assets.title"), "/fixed-assets"),
                              (t("fixed_assets.runs_title"), "/fixed-assets/runs"), (month, None)])
        summary = _detail_table([
            (t("fixed_assets.status"), t(f"fixed_assets.run_status.{record['status']}")),
            (t("label.total"), _money_td(record.get("total"), currency)),
            # The journal's source label in accounting reads the same: "Depreciation <month>".
            (t("fixed_assets.journal"),
             Td(*[A(f"{t('fixed_assets.movement.run')} {month}", href=f"/accounting?{urlencode({'q': j})}")
                  for j in record.get("journal_ids") or []] or [empty_mark()]))])
        parts: list[FT] = [Div(summary, cls="detail-card section-card")]
        if record.get("assets"):
            parts.append(Div(H2(t("fixed_assets.run_assets_title"), cls="section-title"),
                             _run_assets_table(record["assets"], currency), cls="detail-card section-card"))
        if record.get("exceptions"):
            parts.append(Div(H2(t("fixed_assets.held_title"), cls="section-title"),
                             _held_table(record["exceptions"], currency), cls="detail-card section-card"))
        if record["status"] in ("posted", "posted_with_exceptions"):
            parts.append(Div(H2(t("fixed_assets.reverse_run"), cls="section-title"),
                             P(Strong(t("fixed_assets.permission.manage_accounting")), cls="settings-hint",
                               id="fa-reverse-need"),
                             _op_form("reverse-run", Input(type="hidden", name="month", value=month),
                                      P(t("fixed_assets.reverse_run_hint"), cls="settings-hint"),
                                      review_label=t("fixed_assets.reverse_run")),
                             cls="detail-card section-card"))
        return await _page(request, crumbs, page_header(t("fixed_assets.run_title", month=month)), *parts,
                           title_key="fixed_assets.runs_title")

    @app.get("/fixed-assets/assets/{asset_id}/correct")
    async def correct_page(request: Request, asset_id: str, field: str = "settings"):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        path = f"/assets/{quote(asset_id, safe=':')}"
        try:
            _, currency = await _context(token)
            asset = await api.fixed_assets_get(token, path)
            available = (await api.fixed_assets_get(token, "/setup"))["rules"]
            offer = await api.fixed_assets_get(token, f"{path}/correct-fields")
            classes = (await api.fixed_assets_get(token, "/classes"))["items"]
            choices = ["settings", *[f["field"] for f in offer["fields"] if f["classification"] == "error"],
                       *[a["action"] for a in offer["source_actions"]]]
            field = field if field in choices else "settings"
            chart = (await api.get_chart(token)).get("items") or [] if field == "maintenance" else []
            intake = (await api.fixed_assets_get(token, "/intake"))["items"] if field == "replace_source" else []
        except APIError as e:
            return await _refused(request, e, "fixed_assets.correct")
        crumbs = breadcrumbs([(t("fixed_assets.title"), "/fixed-assets"),
                              (asset["number"], f"/fixed-assets/assets/{asset_id}"), (t("fixed_assets.correct"), None)])
        tabs = _tabs(f"/fixed-assets/assets/{asset_id}/correct", "field", field, choices, "fixed_assets.correct_field")
        if field == "settings":
            fields = [P(t("fixed_assets.correct_hint.estimate"), cls="settings-hint"), *_settings_fields(asset["policy"], available)]
        else:
            fields = [P(t("fixed_assets.correct_hint.error"), cls="settings-hint"),
                      *_error_fields(field, asset, offer, classes, chart, intake, currency)]
        request_button = Button(t("fixed_assets.request_correction"), type="button", cls="btn btn--secondary",
                                hx_post=f"/fixed-assets/assets/{asset_id}/request-correction",
                                hx_include="closest form", hx_swap="none")
        form = _op_form("correct", Input(type="hidden", name="asset_id", value=asset_id),
                        Input(type="hidden", name="field", value=field), *fields,
                        _field(t("fixed_assets.request_note"), _input("reason"), t("fixed_assets.request_hint")),
                        actions=(request_button,))
        title = t("fixed_assets.correct_title", number=_titled(asset))
        return await _page(request, crumbs, page_header(title), _left_use_notice(asset), tabs, form,
                           title_key="fixed_assets.correct")

    @app.get("/fixed-assets/assets/{asset_id}/dispose")
    async def dispose_page(request: Request, asset_id: str):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        try:
            setup, _ = await _context(token)
            asset = await api.fixed_assets_get(token, f"/assets/{quote(asset_id, safe=':')}")
        except APIError as e:
            return await _refused(request, e, "fixed_assets.dispose")
        crumbs = breadcrumbs([(t("fixed_assets.title"), "/fixed-assets"),
                              (asset["number"], f"/fixed-assets/assets/{asset_id}"), (t("fixed_assets.dispose"), None)])
        form = _op_form("dispose", Input(type="hidden", name="asset_id", value=asset_id),
                        P(t("fixed_assets.dispose_hint"), cls="settings-hint"), *_disposal_fields(asset, setup["today"]))
        return await _page(request, crumbs, page_header(t("fixed_assets.dispose_title", number=_titled(asset))),
                           _left_use_notice(asset), form, title_key="fixed_assets.dispose")

    @app.get("/fixed-assets/assets/{asset_id}/sell")
    async def sell_page(request: Request, asset_id: str):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        try:
            setup, _ = await _context(token)
            asset = await api.fixed_assets_get(token, f"/assets/{quote(asset_id, safe=':')}")
        except APIError as e:
            return await _refused(request, e, "fixed_assets.sell")
        try:
            # One page of contacts to open on; typing searches them all.
            contacts = (await api.list_contacts(token, {"limit": PARTY_PRELOAD})).get("items") or []
        except APIError:
            contacts = []
        crumbs = breadcrumbs([(t("fixed_assets.title"), "/fixed-assets"),
                              (asset["number"], f"/fixed-assets/assets/{asset_id}"), (t("fixed_assets.sell"), None)])
        form = _op_form("sell", Input(type="hidden", name="asset_id", value=asset_id),
                        P(t("fixed_assets.sell_hint"), cls="settings-hint"),
                        _field(t("fixed_assets.sale_date"), _input("date", setup["today"], type_="date",
                                                                   required=True)),
                        _field(t("fixed_assets.sale_price"), _input("price", type_="number", step="any", min="0",
                                                                    required=True), t("fixed_assets.sale_price_hint")),
                        _field(t("fixed_assets.buyer"), searchable_select(
                            "contact_id", party_options(contacts), placeholder=t("fixed_assets.choose_buyer"),
                            search_url=PARTY_SEARCH_URL, aria_label=t("fixed_assets.buyer")),
                               Span(t("fixed_assets.buyer_hint"), " ",
                                    A(t("fixed_assets.add_contact"), href="/contacts/customers"))))
        return await _page(request, crumbs, page_header(t("fixed_assets.sell_title", number=_titled(asset))),
                           _left_use_notice(asset), form, title_key="fixed_assets.sell")

    async def _asset_crumbs(token: str, asset_id: str, label_key: str) -> tuple[dict, FT]:
        asset = await api.fixed_assets_get(token, f"/assets/{quote(asset_id, safe=':')}")
        return asset, breadcrumbs([(t("fixed_assets.title"), "/fixed-assets"),
                                   (asset["number"], f"/fixed-assets/assets/{asset_id}"), (t(label_key), None)])

    async def _move_fields(token: str, today: str) -> list[FT]:
        """When, to which location, and to whom: a member of the company or a person named here."""
        locations = (await api.get_locations(token))["items"]
        members = [u for u in (await api.get_users(token))["items"] if u.get("is_active")]
        return [_field(t("fixed_assets.move_date"), _input("date", today, type_="date",
                                                           required=True)),
                _field(t("fixed_assets.location"),
                       _picker("location_id", [(loc["id"], loc["name"]) for loc in locations],
                               label=t("fixed_assets.location"), empty="fixed_assets.unchanged")),
                _field(t("fixed_assets.custodian"),
                       _picker("custodian_user", [(u["id"], u.get("name") or u["email"]) for u in members],
                               label=t("fixed_assets.custodian"), empty="fixed_assets.unchanged")),
                _field(t("fixed_assets.custodian_name"), _input("custodian_name"),
                       t("fixed_assets.custodian_not_user"))]

    @app.get("/fixed-assets/assets/{asset_id}/move")
    async def move_page(request: Request, asset_id: str):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        try:
            setup, _ = await _context(token)
            asset, crumbs = await _asset_crumbs(token, asset_id, "fixed_assets.move")
            fields = await _move_fields(token, setup["today"])
        except APIError as e:
            return await _refused(request, e, "fixed_assets.move")
        form = _op_form("move", Input(type="hidden", name="asset_id", value=asset_id),
                        P(t("fixed_assets.move_hint"), cls="settings-hint"), *fields)
        return await _page(request, crumbs, page_header(t("fixed_assets.move_title", number=_titled(asset))),
                           _left_use_notice(asset), form, title_key="fixed_assets.move")

    @app.post("/fixed-assets/move/selected")
    async def move_selected(request: Request):
        """The register's ticked rows, carried to the move form in the URL."""
        ids = [str(i) for i in (await request.form()).getlist("selected")]
        return Response(headers={"HX-Redirect": f"/fixed-assets/move?{urlencode({'ids': ','.join(ids)})}"})

    @app.get("/fixed-assets/move")
    async def move_several_page(request: Request, ids: str = ""):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        chosen = [i for i in ids.split(",") if i]
        try:
            setup, _ = await _context(token)
            assets = [await api.fixed_assets_get(token, f"/assets/{quote(i, safe=':')}") for i in chosen]
            fields = await _move_fields(token, setup["today"])
        except APIError as e:
            return await _refused(request, e, "fixed_assets.move")
        crumbs = breadcrumbs([(t("fixed_assets.title"), "/fixed-assets"), (t("fixed_assets.move"), None)])
        listed = Table(Thead(Tr(Th(t("fixed_assets.number")), Th(t("fixed_assets.name")))),
                       Tbody(*[Tr(Td(A(a["number"], href=f"/fixed-assets/assets/{a['id']}")), Td(_text(a.get("name"))))
                               for a in assets]), cls="data-table")
        form = _op_form("move", *[Input(type="hidden", name="asset_ids", value=a["id"]) for a in assets],
                        P(t("fixed_assets.move_hint"), cls="settings-hint"), listed, *fields)
        return await _page(request, crumbs, page_header(t("fixed_assets.move_several_title", n=len(assets))),
                           *[_left_use_notice(a) for a in assets], form if assets else P(t("label.select_rows_first"), cls="empty-state"),
                           title_key="fixed_assets.move")

    @app.get("/fixed-assets/assets/{asset_id}/reclassify")
    async def reclassify_page(request: Request, asset_id: str):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        try:
            setup, _ = await _context(token)
            asset, crumbs = await _asset_crumbs(token, asset_id, "fixed_assets.reclassify")
            classes = (await api.fixed_assets_get(token, "/classes"))["items"]
        except APIError as e:
            return await _refused(request, e, "fixed_assets.reclassify")
        options = [(c["id"], c["name"]) for c in classes if c["id"] != asset.get("class_id")]
        form = _op_form("reclassify", Input(type="hidden", name="asset_id", value=asset_id),
                        P(t("fixed_assets.reclassify_hint"), cls="settings-hint"),
                        _field(t("fixed_assets.reclassify_date"),
                               _input("date", setup["today"], type_="date", required=True)),
                        _field(t("fixed_assets.to_class"), _picker("class_id", options, label=t("fixed_assets.to_class"))))
        return await _page(request, crumbs, page_header(t("fixed_assets.reclassify_title", number=_titled(asset))),
                           _left_use_notice(asset), form, title_key="fixed_assets.reclassify")

    @app.get("/fixed-assets/assets/{asset_id}/transfer")
    async def transfer_page(request: Request, asset_id: str, company: str = ""):
        """Transfer to one of the companies the user keeps books for, chosen in the URL."""
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        try:
            setup, currency = await _context(token)
            asset, crumbs = await _asset_crumbs(token, asset_id, "fixed_assets.transfer")
            reachable = await api.fixed_assets_get(token, "/transfer-targets")
            targets = reachable["items"]
            chart = (await api.get_chart(token)).get("items") or [] if targets else []
        except APIError as e:
            return await _refused(request, e, "fixed_assets.transfer")
        title = page_header(t("fixed_assets.transfer_title", number=_titled(asset)))
        sell = A(t("fixed_assets.sell"), href=f"/fixed-assets/assets/{asset_id}/sell", cls="btn btn--sm btn--secondary")
        hint = P(t("fixed_assets.transfer_taxable_hint"), " ", sell, cls="settings-hint")
        if not targets:
            return await _page(request, crumbs, title, _left_use_notice(asset), P(t("fixed_assets.transfer_hint"), cls="settings-hint"), hint,
                               _transfer_needs(reachable["others"]), title_key="fixed_assets.transfer")
        target = next((x for x in targets if x["company_id"] == company), targets[0])
        tabs = _field(t("fixed_assets.transfer_to"), Div(
            *[A(x["name"], href=f"/fixed-assets/assets/{asset_id}/transfer?{urlencode({'company': x['company_id']})}",
                cls="btn btn--sm " + ("btn--primary" if x is target else "btn--secondary"),
                **({"aria_current": "true"} if x is target else {})) for x in targets], cls="flex-row"))
        receivables = [(a["code"], f"{a['code']} {a['name']}") for a in _postable(chart)
                       if a.get("account_type") == "asset"]
        fields = [Input(type="hidden", name="asset_id", value=asset_id),
                  Input(type="hidden", name="target_company_id", value=target["company_id"]),
                  P(t("fixed_assets.transfer_hint"), cls="settings-hint"), hint,
                  _field(t("fixed_assets.transfer_date"),
                         _input("date", setup["today"], type_="date", required=True)),
                  _field(t("fixed_assets.transfer_price"),
                         _input("price", type_="number", step="any", min="0", required=True),
                         t("fixed_assets.transfer_price_hint", currency=currency))]
        if target["currency"] != currency:
            fields.append(_field(t("fixed_assets.exchange_rate"),
                                 _input("rate", type_="number", step="any", min="0", required=True),
                                 t("fixed_assets.exchange_rate_hint", ours=currency, theirs=target["currency"])))
        fields += [_field(t("fixed_assets.their_class", company=target["name"]),
                          _picker("class_id", [(c["id"], c["name"]) for c in target["classes"]],
                                  label=t("fixed_assets.their_class", company=target["name"]))),
                   _field(t("fixed_assets.receivable_account"),
                          _picker("receivable_account", receivables, label=t("fixed_assets.receivable_account")),
                          t("fixed_assets.receivable_hint", company=target["name"])),
                   _field(t("fixed_assets.payable_account", company=target["name"]),
                          _picker("payable_account", [(a["code"], f"{a['code']} {a['name']}") for a in target["accounts"]],
                                  label=t("fixed_assets.payable_account", company=target["name"])),
                          t("fixed_assets.payable_hint"))]
        return await _page(request, crumbs, title, _left_use_notice(asset), tabs, _op_form("transfer", *fields),
                           title_key="fixed_assets.transfer")

    @app.get("/fixed-assets/assets/{asset_id}/remeasure")
    async def remeasure_page(request: Request, asset_id: str, op: str = "revaluation", value: str = "",
                             basis: str = ""):
        """Revalue, impair or reverse an impairment; a review that found a loss arrives here
        with its date, recoverable amount and basis filled in."""
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        ops = {"revaluation": "revalue", "impairment": "impair", "impairment_reversal": "reverse-impairment"}
        op = op if op in ops else "revaluation"
        try:
            setup, _ = await _context(token)
            asset, crumbs = await _asset_crumbs(token, asset_id, "fixed_assets.remeasure")
            classes = (await api.fixed_assets_get(token, "/classes", {"include_archived": "true"}))["items"]
        except APIError as e:
            return await _refused(request, e, "fixed_assets.remeasure")
        cls = next((c for c in classes if c["id"] == asset.get("class_id")), {})
        field = "fair_value" if op == "revaluation" else "recoverable_amount"
        if op == "revaluation" and cls.get("measurement_policy") != "revaluation" and not asset.get("left_use"):
            # Revaluing one asset of a cost-model class is refused, so the tab offers what does work.
            form = Div(P(t("fixed_assets.cost_model_hint"), cls="settings-hint"),
                       Div(A(t("fixed_assets.change_to_revaluation"),
                             href=f"/fixed-assets/classes/{quote(cls.get('id') or '', safe=':')}/revalue",
                             cls="btn btn--primary")), cls=f"settings-card {_STACK}")
        else:
            form = _op_form(ops[op], Input(type="hidden", name="asset_id", value=asset_id),
                            P(t(f"fixed_assets.remeasure_hint.{op}"), cls="settings-hint"),
                            _field(t("fixed_assets.measurement_date"),
                                   _input("date", request.query_params.get("date") or setup["today"], type_="date",
                                          required=True),
                                   t("fixed_assets.measurement_date_hint")),
                            _field(t(f"fixed_assets.{field}"), _input(field, value, type_="number", step="any", min="0",
                                                                      required=True)),
                            _field(t("fixed_assets.basis"), _input("basis", basis, required=True),
                                   t("fixed_assets.basis_hint")))
        return await _page(request, crumbs, page_header(t("fixed_assets.remeasure_title", number=_titled(asset))),
                           _left_use_notice(asset), _tabs(f"/fixed-assets/assets/{asset_id}/remeasure", "op", op, ops, "fixed_assets.remeasure_op"),
                           form, title_key="fixed_assets.remeasure")

    @app.get("/fixed-assets/assets/{asset_id}/add")
    async def add_page(request: Request, asset_id: str, kind: str = "improvement"):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        kinds = ("improvement", "replacement", "repair")
        kind = kind if kind in kinds else "improvement"
        try:
            _, currency = await _context(token)
            asset, crumbs = await _asset_crumbs(token, asset_id, "fixed_assets.add_to_asset")
            if kind != "repair":
                intake = [s for s in (await api.fixed_assets_get(token, "/intake"))["items"]
                          if s.get("kind") == "acquisition"]
                chart = (await api.get_chart(token)).get("items") or []
                parts = (await api.fixed_assets_get(token, f"/assets/{quote(asset_id, safe=':')}/components"))["items"]
        except APIError as e:
            return await _refused(request, e, "fixed_assets.add_to_asset")
        tabs = _tabs(f"/fixed-assets/assets/{asset_id}/add", "kind", kind, kinds, "fixed_assets.add_kind")
        title = page_header(t("fixed_assets.add_to_asset_title", number=_titled(asset)))
        if kind == "repair":
            body = Div(P(t("fixed_assets.add_hint.repair"), cls="settings-hint"),
                       A(t("fixed_assets.register_from_bills"), href="/fixed-assets/intake", cls="btn btn--primary"),
                       cls="settings-card")
            return await _page(request, crumbs, title, _left_use_notice(asset), tabs, body,
                               title_key="fixed_assets.add_to_asset")
        fields: list[FT] = [Input(type="hidden", name="asset_id", value=asset_id),
                            Input(type="hidden", name="kind", value=kind),
                            P(t(f"fixed_assets.add_hint.{kind}"), cls="settings-hint")]
        if kind == "replacement":
            fields.append(_field(t("fixed_assets.part_name"), _input("name", required=True)))
        fields += [_field(t("fixed_assets.source_line"), _picker("source", _source_options(intake, currency),
                                                                 label=t("fixed_assets.source_line"),
                                                                 empty="fixed_assets.enter_by_hand"),
                          t("fixed_assets.source_line_hint")),
                   _field(t("fixed_assets.amount"), _input("amount", type_="number", step="any", min="0")),
                   _field(t("fixed_assets.credit_account"),
                          _picker("credit_account", _account_options(chart), label=t("fixed_assets.credit_account")),
                          t("fixed_assets.credit_account_hint")),
                   _field(t("fixed_assets.date"), _input("date", type_="date"), t("fixed_assets.add_date_hint")),
                   _field(t(f"fixed_assets.life_label.{kind}"), _input("life_months", type_="number", step="1", min="1",
                                                                     required=kind == "replacement"),
                          t(f"fixed_assets.life_hint.{kind}"))]
        if kind == "replacement":
            fields += [_field(t("fixed_assets.replaced_component"),
                              _picker("replaced", [(c["id"], f"{c['number']} {c.get('name') or ''}".strip())
                                                   for c in parts if c.get("status") == "active"],
                                      label=t("fixed_assets.replaced_component"), empty="fixed_assets.not_separate"),
                              t("fixed_assets.replaced_component_hint")),
                       _field(t("fixed_assets.old_part_estimate"), _input("estimate", type_="number", step="any",
                                                                          min="0"),
                              t("fixed_assets.old_part_estimate_hint"))]
        return await _page(request, crumbs, title, _left_use_notice(asset), tabs, _op_form("add-to-asset", *fields),
                           title_key="fixed_assets.add_to_asset")

    def _allocation_row(n: int, classes: list[dict]) -> FT:
        return Tr(Td(_input(f"row:{n}:name", aria_label=t("fixed_assets.name"))),
                  Td(_picker(f"row:{n}:class_id", [(c["id"], c["name"]) for c in classes],
                             label=t("fixed_assets.class"))),
                  Td(_input(f"row:{n}:amount", type_="number", step="any", min="0", aria_label=t("fixed_assets.amount"))),
                  Td(_input(f"row:{n}:life_months", type_="number", step="1", min="1",
                            aria_label=t("fixed_assets.life_months"))))

    async def _in_service_classes(token: str) -> list[dict]:
        return [c for c in (await api.fixed_assets_get(token, "/classes"))["items"] if not c.get("construction")]

    @app.get("/fixed-assets/assets/{asset_id}/place-in-service")
    async def place_in_service_page(request: Request, asset_id: str):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        try:
            setup, currency = await _context(token)
            asset, crumbs = await _asset_crumbs(token, asset_id, "fixed_assets.place_in_service")
            classes = await _in_service_classes(token)
        except APIError as e:
            return await _refused(request, e, "fixed_assets.place_in_service")
        rows = Table(Thead(Tr(Th(t("fixed_assets.name")), Th(t("fixed_assets.class")),
                              _money_th(t("fixed_assets.amount")), Th(t("fixed_assets.life_months")))),
                     Tbody(*[_allocation_row(n, classes) for n in range(3)], id="fa-allocations"), cls="data-table")
        add_row = Button(t("fixed_assets.add_row"), type="button", cls="btn btn--sm btn--secondary",
                         hx_get=f"/fixed-assets/assets/{quote(asset_id, safe=':')}/place-in-service/row",
                         hx_vals="js:{n: document.querySelectorAll('#fa-allocations tr').length}",
                         hx_target="#fa-allocations", hx_swap="beforeend")
        form = _op_form("place-in-service", Input(type="hidden", name="asset_id", value=asset_id),
                        P(t("fixed_assets.place_hint", balance=_money(asset.get("cost"), currency)), cls="settings-hint"),
                        _field(t("fixed_assets.available_date"),
                               _input("date", setup["today"], type_="date", required=True)),
                        rows, add_row, P(t("fixed_assets.allocation_hint"), cls="form-hint"))
        return await _page(request, crumbs, page_header(t("fixed_assets.place_title", number=_titled(asset))),
                           form, title_key="fixed_assets.place_in_service")

    @app.get("/fixed-assets/assets/{asset_id}/place-in-service/row")
    async def allocation_row(request: Request, asset_id: str, n: int = 0):
        token = _token(request)
        if not token:
            return Response(status_code=401)
        try:
            return _allocation_row(n, await _in_service_classes(token))
        except APIError as e:
            return Tr(Td(_error_text(e), colspan="4", cls="cell-error"))

    @app.post("/fixed-assets/assets/{asset_id}/reviews")
    async def record_review(request: Request, asset_id: str):
        """Record a review; one that found a loss goes on to the impairment it calls for."""
        token = _token(request)
        if not token:
            return Response(status_code=401)
        form = await request.form()
        body = {"date": str(form.get("date") or ""), "outcome": str(form.get("outcome") or ""),
                "basis": str(form.get("basis") or "").strip()}
        if body["outcome"] == "recoverable_amount":
            body["recoverable_amount"] = _amount(form, "recoverable_amount")
        try:
            done = await _send(token, "POST", f"/assets/{quote(asset_id, safe=':')}/reviews", body)
        except APIError as e:
            return Response(headers=toast_header(_error_text(e), "error", persist=True))
        found = done.get("impairment")
        if not found:
            return Response(headers={"HX-Redirect": f"/fixed-assets/assets/{asset_id}",
                                     **toast_header(t("fixed_assets.toast.review_recorded"))})
        params = {"op": "impairment", "date": found["date"], "value": found["recoverable_amount"],
                  "basis": found["basis"]}
        return Response(headers={"HX-Redirect": f"/fixed-assets/assets/{asset_id}/remeasure?{urlencode(params)}",
                                 **toast_header(t("fixed_assets.review_found_loss"), persist=True)})

    @app.post("/fixed-assets/assets/{asset_id}/reviews/{review_id}/withdraw")
    async def withdraw_review(request: Request, asset_id: str, review_id: str):
        token = _token(request)
        if not token:
            return Response(status_code=401)
        return await _hx_write(token, "POST", f"/assets/{quote(asset_id, safe=':')}/reviews/"
                                              f"{quote(review_id, safe=':')}/withdraw", {},
                               f"/fixed-assets/assets/{asset_id}", t("fixed_assets.toast.review_withdrawn"))

    @app.get("/fixed-assets/reviews")
    async def reviews_page(request: Request):
        """Impairment reviews due within 30 days or overdue. Soonest first, not newest: this
        is a list of work to do, and the most overdue is the most urgent."""
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        try:
            await _context(token)
            items = (await api.fixed_assets_get(token, "/reviews"))["items"]
        except APIError as e:
            return await _refused(request, e, "fixed_assets.reviews_due_title")
        crumbs = breadcrumbs([(t("fixed_assets.title"), "/fixed-assets"), (t("fixed_assets.reviews_due_title"), None)])
        rows = [Tr(Td(A(r["number"], href=f"/fixed-assets/assets/{r['asset_id']}")), Td(_text(r.get("name"))),
                   Td(r["due"]), Td(Span(t("fixed_assets.overdue"), cls="badge badge--overdue") if r["overdue"] else ""))
                for r in items]
        body = (Table(Thead(Tr(Th(t("fixed_assets.number")), Th(t("fixed_assets.name")), Th(t("fixed_assets.due")),
                               Th(""))), Tbody(*rows), cls="data-table") if rows
                else empty_state_cta(t("fixed_assets.reviews_empty"), t("fixed_assets.view_all"), "/fixed-assets"))
        return await _page(request, crumbs, page_header(t("fixed_assets.reviews_due_title")),
                           P(t("fixed_assets.reviews_due_hint"), cls="settings-hint"), body,
                           title_key="fixed_assets.reviews_due_title")

    @app.get("/fixed-assets/classes/{class_id}/fix-account")
    async def fix_account_page(request: Request, class_id: str, field: str = ""):
        """Give a class a new account for one of its account fields, chosen in the URL."""
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        try:
            await _context(token)
            classes = (await api.fixed_assets_get(token, "/classes", {"include_archived": "true"}))["items"]
            chart = (await api.get_chart(token)).get("items") or []
        except APIError as e:
            return await _refused(request, e, "fixed_assets.action.fix_account")
        cls = next((c for c in classes if c["id"] == class_id), None)
        crumbs = breadcrumbs([(t("fixed_assets.title"), "/fixed-assets"),
                              (t("fixed_assets.settings_title"), "/settings/fixed-assets"),
                              *([(cls["name"], None)] if cls else []), (t("fixed_assets.action.fix_account"), None)])
        if cls is None:
            return await _page(request, crumbs, page_header(t("fixed_assets.action.fix_account")),
                               empty_state_cta(t("fixed_assets.class_missing"), t("fixed_assets.view_classes"),
                                               "/settings/fixed-assets"), title_key="fixed_assets.action.fix_account")
        postable = {a["code"] for a in _postable(chart)}
        fields = ("asset_account", "accumulated_depreciation_account", "depreciation_account")
        if field not in fields:
            # The first account the chart no longer accepts, as the run found it.
            field = next((f for f in fields if cls.get(f) not in postable), fields[0])
        tabs = Div(*[A(t(f"fixed_assets.fix_field.{f}"), href=f"/fixed-assets/classes/{class_id}/fix-account?"
                       f"{urlencode({'field': f})}", cls="btn btn--sm " + ("btn--primary" if f == field else "btn--secondary"))
                     for f in fields], cls="flex-row")
        current = cls.get(field) or EMPTY
        status = t("fixed_assets.fix_current_ok" if current in postable else "fixed_assets.fix_current_refused",
                   account=current)
        move = field != "depreciation_account"
        modes = [Label(Input(type="radio", name="mode", value="move", checked=move),
                       t("fixed_assets.fix_mode.move"), cls="settings-toggle"),
                 Label(Input(type="radio", name="mode", value="future", checked=not move),
                       t("fixed_assets.fix_mode.future"), cls="settings-toggle")]
        form = _op_form("fix-account", Input(type="hidden", name="class_id", value=class_id),
                        Input(type="hidden", name="field", value=field),
                        P(t("fixed_assets.fix_account_hint"), cls="settings-hint"),
                        P(status, cls="settings-hint" if current in postable else "flash flash--warning"),
                        _field(t("fixed_assets.new_account"),
                               _picker("account", [o for o in _account_options(chart) if o[0] != current],
                                       label=t("fixed_assets.new_account"))),
                        _field(t("fixed_assets.fix_mode_label"), Div(*modes),
                               t("fixed_assets.fix_mode_hint")))
        undo = _op_form("undo-fix-account", Input(type="hidden", name="class_id", value=class_id),
                        P(t("fixed_assets.undo_fix_account_hint"), cls="settings-hint"),
                        review_label=t("fixed_assets.undo_fix_account")) if cls.get("last_fix") else None
        title = page_header(t("fixed_assets.fix_account_title", name=cls["name"]))
        return await _page(request, crumbs, title, tabs, form, *([undo] if undo else []),
                           title_key="fixed_assets.action.fix_account")

    async def _class_assets_in_use(token: str, class_id: str) -> list[dict]:
        return sorted((a for a in (await api.fixed_assets_get(token, "/assets", {"class_id": class_id, "limit": 500}))[
            "items"] if a.get("status") == "active"), key=lambda a: a["number"])

    async def _revalue_class_view(request: Request, token: str, class_id: str, *, filled: dict | None = None,
                                  notices: tuple = (), report: dict | None = None):
        """Every asset in use in a class, each with its fair value and basis, revalued on one date.
        ``filled`` holds the fair values read from a file, ``report`` the valuer's report just kept
        on the assets, which becomes the shared basis."""
        filled = filled or {}
        try:
            setup, currency = await _context(token)
            classes = (await api.fixed_assets_get(token, "/classes", {"include_archived": "true"}))["items"]
            assets = await _class_assets_in_use(token, class_id)
        except APIError as e:
            return await _refused(request, e, "fixed_assets.revalue_class")
        cls = next((c for c in classes if c["id"] == class_id), None)
        crumbs = breadcrumbs([(t("fixed_assets.title"), "/fixed-assets"),
                              (t("fixed_assets.settings_title"), "/settings/fixed-assets"),
                              *([(cls["name"], None)] if cls else [])])
        if cls is None or not assets:
            return await _page(request, crumbs, page_header(t("fixed_assets.revalue_class")), *notices,
                               empty_state_cta(t("fixed_assets.class_missing" if cls is None
                                                 else "fixed_assets.revalue_class_empty"),
                                               t("fixed_assets.view_classes"), "/settings/fixed-assets"),
                               title_key="fixed_assets.revalue_class")
        rows = [Tr(Td(A(a["number"], href=f"/fixed-assets/assets/{a['id']}")), Td(_text(a.get("name"))),
                   _money_td(a.get("nbv"), currency),
                   Td(_input(f"fair_value:{a['id']}", filled.get(a["id"], {}).get("fair_value"), type_="number",
                             step="any", min="0", aria_label=t("fixed_assets.fair_value"))),
                   Td(_input(f"basis:{a['id']}", filled.get(a["id"], {}).get("basis"),
                             aria_label=t("fixed_assets.basis"))))
                for a in assets]
        table = Table(Thead(Tr(Th(t("fixed_assets.number")), Th(t("fixed_assets.name")),
                               _money_th(t("fixed_assets.carrying_amount_now")), _money_th(t("fixed_assets.fair_value")),
                               Th(t("fixed_assets.basis")))), Tbody(*rows), cls="data-table")
        policy = "revaluation" if cls.get("measurement_policy") == "revaluation" else "cost"
        form = _op_form("revalue-class", Input(type="hidden", name="class_id", value=class_id),
                        P(t(f"fixed_assets.revalue_class_hint.{policy}", name=cls["name"], count=len(assets)),
                          cls="settings-hint"),
                        _field(t("fixed_assets.measurement_date"),
                               _input("date", setup["today"], type_="date", required=True),
                               t("fixed_assets.measurement_date_hint")),
                        _field(t("fixed_assets.basis"),
                               _input("basis", t("fixed_assets.valuer_report_basis", name=report["filename"])
                                      if report else ""), t("fixed_assets.shared_basis_hint")),
                        Div(table, cls="table-scroll-wrap"))
        title = t(f"fixed_assets.revalue_class_title.{policy}", name=cls["name"])
        return await _page(request, crumbs, page_header(title), *notices, _revalue_files_card(request, class_id, report),
                           form, title_key="fixed_assets.revalue_class")

    @app.get("/fixed-assets/classes/{class_id}/revalue")
    async def revalue_class_page(request: Request, class_id: str):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        return await _revalue_class_view(request, token, class_id)

    @app.post("/fixed-assets/classes/{class_id}/revalue/fair-values")
    async def revalue_class_fair_values(request: Request, class_id: str):
        """Fill the class table from a file: asset number, fair value, and optionally the basis."""
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        try:
            assets = await _class_assets_in_use(token, class_id)
        except APIError as e:
            return await _refused(request, e, "fixed_assets.revalue_class")
        lines, error = await _fair_value_lines(await request.form())
        if error:
            return await _revalue_class_view(request, token, class_id, notices=(Div(error, cls="flash flash--error"),))
        by_number = {a["number"]: a["id"] for a in assets}
        filled, skipped = {}, []
        for number, value, basis in lines:
            amount = _fair_value(value)
            if number not in by_number:
                skipped.append(t("fixed_assets.fair_values_unknown", number=number))
            elif amount is None:
                skipped.append(t("fixed_assets.fair_values_bad", number=number, value=value))
            else:
                filled[by_number[number]] = {"fair_value": amount, "basis": basis}
        notices = [Div(t("fixed_assets.fair_values_filled", count=len(filled)), cls="flash flash--success")]
        if skipped:
            notices.append(Div(P(t("fixed_assets.fair_values_skipped")), Ul(*[Li(s) for s in skipped], cls="list-disc"),
                               cls="flash flash--warning"))
        return await _revalue_class_view(request, token, class_id, filled=filled, notices=tuple(notices))

    attachment_sender("/fixed-assets/classes/{class_id}/revalue/report", "manage_fixed_assets")
    @app.post("/fixed-assets/classes/{class_id}/revalue/report")
    async def revalue_class_report(request: Request, class_id: str):
        """Keep the valuer's report on every asset in use in the class, and name it as the basis."""
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        file = (await request.form()).get("file")
        if not hasattr(file, "read") or not file.filename:
            return await _revalue_class_view(request, token, class_id, notices=(
                Div(t("fixed_assets.valuer_report_choose"), cls="flash flash--error"),))
        payload = {"file": (file.filename, await file.read(), file.content_type or "application/octet-stream")}
        try:
            report = await _send_form(token, "POST", f"/classes/{quote(class_id, safe=':')}/valuer-report", {},
                                      files=payload)
        except APIError as e:
            return await _revalue_class_view(request, token, class_id,
                                             notices=(await _error_box(request, e),))
        return await _revalue_class_view(request, token, class_id, report=report)

    @app.post("/fixed-assets/classes/{class_id}/revalue/report/remove")
    async def revalue_class_report_remove(request: Request, class_id: str):
        token = _token(request)
        if not token:
            return Response(status_code=401)
        try:
            copies = json.loads(str((await request.form()).get("files") or "[]"))
        except ValueError:
            copies = []
        return await _hx_write(token, "POST", f"/classes/{quote(class_id, safe=':')}/valuer-report/remove",
                               {"files": copies}, f"/fixed-assets/classes/{class_id}/revalue",
                               t("fixed_assets.toast.valuer_report_removed"))

    @app.post("/fixed-assets/dispose/selected")
    async def dispose_selected(request: Request):
        """The register's ticked rows, carried to the disposal form in the URL."""
        ids = [str(i) for i in (await request.form()).getlist("selected")]
        return Response(headers={"HX-Redirect": f"/fixed-assets/dispose?{urlencode({'ids': ','.join(ids)})}"})

    @app.get("/fixed-assets/dispose")
    async def dispose_several_page(request: Request, ids: str = ""):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        chosen = [i for i in ids.split(",") if i]
        try:
            setup, currency = await _context(token)
            assets = [await api.fixed_assets_get(token, f"/assets/{quote(i, safe=':')}") for i in chosen]
        except APIError as e:
            return await _refused(request, e, "fixed_assets.dispose")
        crumbs = breadcrumbs([(t("fixed_assets.title"), "/fixed-assets"), (t("fixed_assets.dispose"), None)])
        listed = Table(Thead(Tr(Th(t("fixed_assets.number")), Th(t("fixed_assets.name")),
                                _money_th(t("fixed_assets.nbv")))),
                       Tbody(*[Tr(Td(A(a["number"], href=f"/fixed-assets/assets/{a['id']}")), Td(_text(a.get("name"))),
                                  _money_td(a.get("nbv"), currency)) for a in assets]), cls="data-table")
        form = _op_form("dispose", *[Input(type="hidden", name="asset_ids", value=a["id"]) for a in assets],
                        P(t("fixed_assets.dispose_several_hint"), cls="settings-hint"), listed,
                        *_disposal_fields(None, setup["today"]))
        return await _page(request, crumbs, page_header(t("fixed_assets.dispose_several_title", n=len(assets))),
                           form if assets else P(t("label.select_rows_first"), cls="empty-state"),
                           title_key="fixed_assets.dispose")

    @app.post("/fixed-assets/assets/{asset_id}/request-correction")
    async def request_correction(request: Request, asset_id: str):
        token = _token(request)
        if not token:
            return Response(status_code=401)
        form = await request.form()
        body = {**_correct_body(form), "reason": str(form.get("reason") or "").strip() or None,
                "op_key": str(form.get(OP_KEY_FIELD) or "")}
        try:
            saved = await _send(token, "POST", f"/assets/{quote(asset_id, safe=':')}/corrections",
                                                body)
        except APIError as e:
            return Response(headers=toast_header(_error_text(e), "error", persist=True))
        return Response(headers={"HX-Redirect": f"/fixed-assets/corrections/{saved['id']}",
                                 **toast_header(t("fixed_assets.requested"))})

    @app.get("/fixed-assets/corrections")
    async def corrections_page(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        try:
            await _context(token)
            items = (await api.fixed_assets_get(token, "/corrections"))["items"]
        except APIError as e:
            return await _refused(request, e, "fixed_assets.corrections_title")
        crumbs = breadcrumbs([(t("fixed_assets.title"), "/fixed-assets"), (t("fixed_assets.corrections_title"), None)])
        waiting = sum(1 for r in items if r.get("state") == "requested")
        body = (_corrections_table(items) if items
                else empty_state_cta(t("fixed_assets.corrections_empty"), t("fixed_assets.view_all"), "/fixed-assets",
                                     hint=t("fixed_assets.corrections_empty_hint")))
        report = A(t("fixed_assets.ppa_title"), href="/fixed-assets/reports/prior-period-adjustments",
                   cls="btn btn--secondary")
        return await _page(request, crumbs, page_header(t("fixed_assets.corrections_title"), report),
                           P(t("fixed_assets.corrections_hint"), cls="settings-hint"),
                           Div(t("fixed_assets.notice.corrections.body", count=waiting), cls="flash flash--warning")
                           if waiting else "", body, title_key="fixed_assets.corrections_title")

    @app.get("/fixed-assets/corrections/{correction_id}")
    async def correction_page(request: Request, correction_id: str):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        try:
            _, currency = await _context(token)
            record = await api.fixed_assets_get(token, f"/corrections/{quote(correction_id, safe=':')}")
        except APIError as e:
            return await _refused(request, e, "fixed_assets.corrections_title")
        state = record.get("state")
        crumbs = breadcrumbs([(t("fixed_assets.title"), "/fixed-assets"),
                              (t("fixed_assets.corrections_title"), "/fixed-assets/corrections"),
                              (record.get("number") or EMPTY, None)])
        classification = record.get("classification")
        # A request holds the chosen treatment under prior_years; once applied, the years it restated.
        applied_years = record.get("prior_years") if isinstance(record.get("prior_years"), list) else []
        treatment = record.get("treatment") if applied_years else (
            record.get("prior_years") if isinstance(record.get("prior_years"), str) else None)
        rows = [(t("fixed_assets.asset"), A(record.get("number") or EMPTY,
                                           href=f"/fixed-assets/assets/{record['asset_id']}")),
                (t("fixed_assets.status"), t(f"fixed_assets.correction_state.{state}")),
                (t("fixed_assets.correction"), _correction_what(record)),
                (t("fixed_assets.classification"),
                 t(f"fixed_assets.classification.{classification}") if classification else EMPTY),
                (t("fixed_assets.override_reason"), _text(record.get("override_reason"))),
                (t("fixed_assets.effective_date"), _text(record.get("effective_date"))),
                (t("fixed_assets.posting_date"), _text(record.get("posting_date"))),
                (t("fixed_assets.years"), ", ".join(str(y) for y in applied_years) or EMPTY),
                (t("fixed_assets.prior_years"), t(f"fixed_assets.prior_years.{treatment}") if treatment else EMPTY),
                (t("fixed_assets.immaterial_reason"), _text(record.get("immaterial_reason"))),
                (t("fixed_assets.request_note"), _text(record.get("reason"))),
                (t("fixed_assets.journal"),
                 Span(*[A(f"{t('fixed_assets.journal')} {n}", href=f"/accounting?{urlencode({'q': j})}",
                          cls="link-list-item") for n, j in enumerate(record.get("journals") or [], 1)]
                      or [empty_mark()]))]
        parts: list[FT] = [Div(_detail_table(rows), cls="detail-card section-card")]
        if record.get("prior_detail"):
            parts.append(Div(H2(t("fixed_assets.prior_years_title"), cls="section-title"),
                             _restated_table(record["prior_detail"], currency), cls="detail-card section-card"))
        hidden = Input(type="hidden", name="correction_id", value=correction_id)
        if state == "requested":
            parts.append(Div(H2(t("fixed_assets.apply_correction"), cls="section-title"),
                             P(Strong(t("fixed_assets.permission.manage_accounting")), cls="settings-hint",
                               id="fa-correction-need"),
                             _op_form("apply-correction", hidden,
                                      P(t("fixed_assets.apply_correction_hint"), cls="settings-hint"),
                                      _field(t("fixed_assets.posting_date"), _input("posting_date", type_="date"),
                                             t("fixed_assets.correction_posting_hint")),
                                      review_label=t("fixed_assets.review")),
                             Div(Button(t("fixed_assets.withdraw_correction"), type="button",
                                        cls="btn btn--secondary",
                                        hx_post=f"/fixed-assets/corrections/{correction_id}/withdraw",
                                        hx_swap="none"),
                                 P(t("fixed_assets.withdraw_hint"), cls="form-hint"), cls="form-actions"),
                             cls="detail-card section-card"))
        elif state == "applied":
            parts.append(Div(H2(t("fixed_assets.undo_correction"), cls="section-title"),
                             _op_form("undo-correction", hidden,
                                      P(t("fixed_assets.undo_correction_hint"), cls="settings-hint"),
                                      review_label=t("fixed_assets.undo_correction")),
                             cls="detail-card section-card"))
        else:
            parts.append(P(t("fixed_assets.correction_closed"), cls="form-hint"))
        return await _page(request, crumbs, page_header(t("fixed_assets.correction_title",
                                                          number=record.get("number") or EMPTY)),
                           *parts, title_key="fixed_assets.corrections_title")

    @app.post("/fixed-assets/corrections/{correction_id}/withdraw")
    async def withdraw_correction(request: Request, correction_id: str):
        token = _token(request)
        if not token:
            return Response(status_code=401)
        return await _hx_write(token, "POST", f"/corrections/{quote(correction_id, safe=':')}/withdraw", {},
                               f"/fixed-assets/corrections/{correction_id}", t("fixed_assets.toast.correction_withdrawn"))

    @app.get("/fixed-assets/classes/{class_id}/apply")
    async def apply_class_page(request: Request, class_id: str):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        try:
            await _context(token)
            classes = (await api.fixed_assets_get(token, "/classes", {"include_archived": "true"}))["items"]
        except APIError as e:
            return await _refused(request, e, "fixed_assets.apply_to_assets")
        cls = next((c for c in classes if c["id"] == class_id), None)
        crumbs = breadcrumbs([(t("fixed_assets.title"), "/fixed-assets"),
                              (t("fixed_assets.settings_title"), "/settings/fixed-assets"),
                              *([(cls["name"], None)] if cls else [])])
        if cls is None:
            return await _page(request, crumbs, page_header(t("fixed_assets.apply_to_assets")),
                               empty_state_cta(t("fixed_assets.class_missing"), t("fixed_assets.view_classes"),
                                               "/settings/fixed-assets"),
                               title_key="fixed_assets.apply_to_assets")
        form = _op_form("apply-class", Input(type="hidden", name="class_id", value=class_id),
                        P(t("fixed_assets.apply_to_assets_hint", name=cls["name"]), cls="settings-hint"),
                        _field(t("fixed_assets.effective_month"), _month_input("effective_month"),
                               t("fixed_assets.effective_month_hint")))
        return await _page(request, crumbs, page_header(t("fixed_assets.apply_to_assets_title", name=cls["name"])),
                           form, title_key="fixed_assets.apply_to_assets")

    @app.get("/fixed-assets/tax-books")
    async def tax_books_page(request: Request, regime: str = "", year: int = 0):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        title = "fixed_assets.tax_books_title"
        crumbs = breadcrumbs([(t("fixed_assets.title"), "/fixed-assets"), (t(title), None)])
        try:
            setup, currency = await _context(token)
            year = year or _last_year(setup)
            regimes = _chosen_regimes(setup)
            if not regimes:
                return await _page(request, crumbs, page_header(t(title)), _no_tax_regime(setup), title_key=title)
            regime = regime if regime in {r["key"] for r in regimes} else regimes[0]["key"]
            book = await api.fixed_assets_get(token, "/tax-books", {"regime": regime, "year": year})
        except APIError as e:
            return await _refused(request, e, title)
        status = P(Strong(t(f"fixed_assets.tax_year_status.{book['status']}")), " ",
                   t("fixed_assets.tax_year_dates", start=book["start"], end=book["end"]), id="fa-tax-status")
        banner = Div(book["read_only_reason"], cls="flash flash--warning") if book["read_only"] else ""
        rows = (_tax_rows_table(book, currency) if book["rows"]
                else P(t("fixed_assets.tax_book_empty", year=book["year"]), cls="form-hint"))
        pools = [H2(t("fixed_assets.tax_pools"), cls="section-title"), _tax_pools_table(book, currency)] \
            if book["pools"] else []
        history = [H2(t("fixed_assets.tax_history_title"), cls="section-title"), _history_table(book["history"])] \
            if book["history"] else []
        return await _page(request, crumbs,
                           page_header(t(title), A(t("fixed_assets.book_tax_title"),
                                                       href=f"/fixed-assets/reports/book-tax?regime={regime}&year={year}",
                                                       cls="btn btn--secondary")),
                           P(t("fixed_assets.tax_books_hint"), cls="settings-hint"),
                           _tax_chooser(regimes, regime, book["year"], "/fixed-assets/tax-books"), banner, status,
                           _tax_year_actions(book), *pools, H2(t("fixed_assets.tax_assets"), cls="section-title"),
                           rows, *history, title_key=title)

    @app.post("/fixed-assets/tax-books/{asset_id}/{regime}")
    async def tax_book_save(request: Request, asset_id: str, regime: str, year: int = 0):
        token = _token(request)
        if not token:
            return Response(status_code=401)
        try:
            schema = (await api.fixed_assets_get(token, "/tax-books", {"regime": regime, "year": year}))[
                "elections_schema"]
        except APIError as e:
            return Response(headers=toast_header(_error_text(e), "error", persist=True))
        form = await request.form()
        body = _tax_book_body(form, schema)
        return await _hx_write(token, "PATCH", f"/tax-books/{asset_id}/{regime}", body,
                               f"/fixed-assets/tax-books?{urlencode({'regime': regime, 'year': year})}",
                               t("fixed_assets.toast.tax_book_saved"))

    @app.post("/fixed-assets/tax-years/{regime}/{year}/{action}")
    async def tax_year_action(request: Request, regime: str, year: int, action: str):
        token = _token(request)
        if not token:
            return Response(status_code=401)
        if action not in ("close", "reopen"):
            return Response(status_code=404)
        form = await request.form()
        body = {"reason": str(form.get("reason") or "")} if action == "reopen" else {}
        return await _hx_write(token, "POST", f"/tax-years/{regime}/{year}/{action}", body,
                               f"/fixed-assets/tax-books?{urlencode({'regime': regime, 'year': year})}",
                               t(f"fixed_assets.toast.tax_year_{action}"))

    async def _year_end(token: str, year: int) -> tuple[dict, list[dict], str, dict, int]:
        """The year end of ``year``, or of last year when none is asked for, with the year it is."""
        setup, currency = await _context(token)
        year = year or _last_year(setup)
        report = await api.fixed_assets_get(token, "/year-end", {"year": year})
        books = []
        for r in _chosen_regimes(setup):
            try:
                books.append(await api.fixed_assets_get(token, "/tax-books", {"regime": r["key"], "year": year}))
            except APIError as e:
                if e.status != 403:
                    raise
        return report, books, currency, setup, year

    @app.get("/fixed-assets/year-end")
    async def year_end_page(request: Request, year: int = 0):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        title = "fixed_assets.year_end_title"
        try:
            report, books, currency, setup, year = await _year_end(token, year)
        except APIError as e:
            return await _refused(request, e, title)
        crumbs = breadcrumbs([(t("fixed_assets.title"), "/fixed-assets"), (t(title), None)])
        when = Form(Input(type="number", name="year", value=str(year), step="1", min="1900",
                          cls="form-input form-input--narrow", aria_label=t("fixed_assets.year"),
                          onkeydown="if(event.key==='Escape'){this.blur();}"),
                    Button(t("fixed_assets.show"), type="submit", cls="btn btn--secondary"),
                    method="get", action="/fixed-assets/year-end", cls="flex-row gap-sm")
        ready = P(*_year_end_status(report), id="fa-ye-status")
        forms = (setup.get("rules") or {}).get("statutory_reports") or []
        then = Ul(*[Li(A(b["label"], href=f"/fixed-assets/tax-books?regime={b['regime']}&year={year}"), ": ",
                       t("fixed_assets.ye_close_in_book")) for b in books],
                  Li(A(t("fixed_assets.book_tax_title"), href=f"/fixed-assets/reports/book-tax?year={year}")),
                  *[Li(A(f["label"], href=f"/fixed-assets/reports/statutory/{f['key']}?year={year}")) for f in forms],
                  Li(A(t("fixed_assets.ye_period_lock"), href="/settings/accounting?tab=period-lock")), id="fa-ye-next",
                  cls="list-disc")
        return await _page(request, crumbs,
                           page_header(t(title),
                                       A(t("fixed_assets.print"), href=f"/fixed-assets/year-end/print?year={year}",
                                                       cls="btn btn--secondary", target="_blank")),
                           P(t("fixed_assets.year_end_hint"), cls="settings-hint"), when, ready,
                           H2(t("fixed_assets.ye_items"), cls="section-title"), _year_end_table(report, currency),
                           H2(t("fixed_assets.tax_books_title"), cls="section-title"),
                           _year_end_books(books) if _chosen_regimes(setup) else _no_tax_regime(setup),
                           H2(t("fixed_assets.ye_then"), cls="section-title"), then, title_key=title)

    @app.get("/fixed-assets/year-end/print")
    async def year_end_print(request: Request, year: int = 0):
        from ui.components.report_kit import print_shell

        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        try:
            report, books, currency, setup, year = await _year_end(token, year)
            company = await api.get_company(token)
        except APIError as e:
            return await _refused(request, e, "fixed_assets.year_end_title")
        body = Div(P(*_year_end_status(report, printed=True)),
                   _year_end_table(report, currency, printed=True),
                   H3(t("fixed_assets.tax_books_title")),
                   _year_end_books(books) if _chosen_regimes(setup) else
                   P(t("fixed_assets.no_tax_regime"), " ", t("fixed_assets.no_tax_regime_effect")))
        return print_shell(company, t("fixed_assets.year_end_title"), t("fixed_assets.tax_year_n", year=year), body)

    @app.post("/fixed-assets/year-end/{year}/marks")
    async def year_end_mark(request: Request, year: int):
        token = _token(request)
        if not token:
            return Response(status_code=401)
        form = await request.form()
        return await _hx_write(token, "POST", f"/year-end/{year}/marks",
                               {k: str(form.get(k) or "") for k in ("key", "state", "reason", "effect")},
                               f"/fixed-assets/year-end?year={year}", t("fixed_assets.toast.year_end_noted"))

    @app.get("/settings/fixed-assets")
    async def settings_page(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        try:
            setup, _ = await _context(token)
            if not setup["started"]:
                return RedirectResponse("/fixed-assets", status_code=302)
            classes = (await api.fixed_assets_get(token, "/classes", {"include_archived": "true"}))["items"]
            chart = (await api.get_chart(token)).get("items") or []
        except APIError as e:
            return await _refused(request, e, "fixed_assets.settings_title")
        crumbs = breadcrumbs([(t("fixed_assets.title"), "/fixed-assets"), (t("fixed_assets.settings_title"), None)])
        return await _page(request, crumbs, page_header(t("fixed_assets.settings_title")), _class_accounts_banner(classes),
                           _settings_form(setup["settings"], setup["rules"]), _classes_card(classes, chart),
                           _rule_problems_card(setup["rules"]["problems"]), title_key="fixed_assets.settings_title")

    @app.post("/settings/fixed-assets")
    async def settings_save(request: Request):
        token = _token(request)
        if not token:
            return Response(status_code=401)
        form = await request.form()
        body = {k: str(form.get(k) or "").strip() or None
                for k in ("run_mode", "run_day", "convention", "threshold", "first_managed_period", "tax_year_end")
                if k in form}
        if "tax_year_end" in body and body["tax_year_end"] is None:
            del body["tax_year_end"]
        if "tax_regimes:flag" in form:
            body["tax_regimes"] = [str(v) for v in form.getlist("tax_regimes")]
        if (body.get("run_day") or "").isdigit():
            body["run_day"] = int(body["run_day"])
        try:
            await _send(token, "PATCH", "/settings", body)
        except APIError as e:
            return Response(headers=toast_header(_error_text(e), "error", persist=True))
        return Response(headers=toast_header(t("fixed_assets.saved")))

    async def _classes_fragment(token: str) -> FT:
        classes = (await api.fixed_assets_get(token, "/classes", {"include_archived": "true"}))["items"]
        return _classes_card(classes, (await api.get_chart(token)).get("items") or [])

    @app.post("/settings/fixed-assets/classes")
    async def class_add(request: Request):
        token = _token(request)
        if not token:
            return Response(status_code=401)
        try:
            await _send(token, "POST", "/classes", {"name": t("fixed_assets.new_class"),
                                                                    "life_months": 60})
            return await _classes_fragment(token)
        except APIError as e:
            return Response(headers=toast_header(_error_text(e), "error", persist=True))

    @app.post("/settings/fixed-assets/classes/{class_id}/archive")
    async def class_archive(request: Request, class_id: str):
        token = _token(request)
        if not token:
            return Response(status_code=401)
        form = await request.form()
        try:
            await _send(token, "PATCH", f"/classes/{quote(class_id, safe=':')}",
                                        {"archived": str(form.get("archived")) == "1"})
            return await _classes_fragment(token)
        except APIError as e:
            return Response(headers=toast_header(_error_text(e), "error", persist=True))

    async def _class_and_chart(token: str, class_id: str) -> tuple[dict, list[dict]]:
        classes = (await api.fixed_assets_get(token, "/classes", {"include_archived": "true"}))["items"]
        cls = next((c for c in classes if c["id"] == class_id), None)
        if cls is None:
            raise APIError(404, t("fixed_assets.error"))
        return cls, (await api.get_chart(token)).get("items") or []

    @app.get("/settings/fixed-assets/classes/{class_id}/{field}/edit")
    async def class_field_edit(request: Request, class_id: str, field: str):
        token = _token(request)
        if not token or field not in _CLASS_EDITABLE:
            return P(t("fixed_assets.error"), cls="cell-error")
        return await _class_editor(token, class_id, field)

    async def _class_editor(token: str, class_id: str, field: str) -> FT:
        try:
            cls, chart = await _class_and_chart(token, class_id)
        except APIError as e:
            return P(_error_text(e), cls="cell-error")
        url = f"/settings/fixed-assets/classes/{quote(class_id, safe=':')}/{field}"
        options, labels = None, None
        if field == "method":
            try:
                available = (await api.fixed_assets_get(token, "/setup"))["rules"]["methods"]
            except APIError as e:
                return P(_error_text(e), cls="cell-error")
            labels = _rule_options(available, "method", cls.get("method"))
            options = list(labels)
        elif field.endswith("account"):
            options = _account_options(chart, cls.get(field) or "")
        return editable_cell(class_id, field, cls.get(field),
                             "select" if options is not None else _CLASS_EDITABLE[field], options=options,
                             label_map=labels, patch_url=url, restore_url=f"{url}/display",
                             aria_label=t(f"fixed_assets.{field}"), searchable=field.endswith("account"))

    @app.get("/settings/fixed-assets/classes/{class_id}/{field}/display")
    async def class_field_display(request: Request, class_id: str, field: str):
        token = _token(request)
        if not token or field not in _CLASS_EDITABLE:
            return P(t("fixed_assets.error"), cls="cell-error")
        try:
            cls, chart = await _class_and_chart(token, class_id)
        except APIError as e:
            return P(_error_text(e), cls="cell-error")
        return _class_cell(cls, field, chart)

    @app.patch("/settings/fixed-assets/classes/{class_id}/{field}")
    async def class_field_patch(request: Request, class_id: str, field: str):
        token = _token(request)
        if not token or field not in _CLASS_EDITABLE:
            return P(t("fixed_assets.error"), cls="cell-error")
        raw = str((await request.form()).get("value", "")).strip()
        value: object = raw
        if field == "life_months":
            value = int(raw) if raw.isdigit() else (None if not raw else raw)
        try:
            cls = await _send(token, "PATCH", f"/classes/{quote(class_id, safe=':')}",
                                              {field: value})
        except APIError as e:
            # The editor stays open on the refused row, the reason under it.
            return (await _class_editor(token, class_id, field))(P(_error_text(e), cls="cell-error"))
        try:
            chart = (await api.get_chart(token)).get("items") or []
        except APIError:
            chart = []
        return _class_cell(cls, field, chart)

    from celerp_fixed_assets.ui_physical import physical_cards, setup_physical_routes
    from celerp_fixed_assets.ui_imports import setup_import_routes
    from celerp_fixed_assets.ui_reports import setup_report_routes
    from celerp_fixed_assets.ui_upkeep import due_soon_card, setup_upkeep_routes, upkeep_card

    setup_upkeep_routes(app)
    setup_physical_routes(app)
    setup_report_routes(app)
    setup_import_routes(app)
    log.info("celerp-fixed-assets: UI routes registered")
