# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

"""Settings - Purchasing: Taxes, Payment Terms, Doc Numbering."""

from __future__ import annotations

from datetime import date

from fasthtml.common import *
from starlette.requests import Request
from starlette.responses import RedirectResponse

import ui.api_client as api
from ui.api_client import APIError
from ui.components.shell import base_shell, page_header, page_title
from ui.config import COOKIE_NAME
from ui.i18n import t

from ui.routes.reports import _company_today
from ui.routes.settings import _token, _check_permission, _taxes_tab, _terms_conditions_tab
from ui.routes.settings_general import _section_breadcrumb
from ui.routes.settings_sales import _numbering_content

_PURCHASING_DOC_TYPES = frozenset({"purchase_order", "bill", "consignment_in", "debit_note"})


def _purchasing_tabs(active: str, lang: str = "en") -> FT:
    tabs: list[tuple[str, str]] = [
        ("taxes", t("settings.tab_taxes", lang)),
        ("terms-conditions", t("page.terms_conditions", lang)),
        ("numbering", t("settings_sales.tab_numbering", lang)),
    ]
    return Div(
        *[
            A(label, href=f"/settings/purchasing?tab={key}",
              cls=f"tab {'tab--active' if key == active else ''}")
            for key, label in tabs
        ],
        cls="settings-tabs",
    )


def setup_routes(app):

    @app.get("/settings/purchasing")
    async def settings_purchasing_page(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        if (r := await _check_permission(request, "manage_module_settings")):
            return r
        tab = request.query_params.get("tab", "taxes")
        lang = request.cookies.get("celerp_lang", "en")
        try:
            purchasing_taxes = await api.get_purchasing_taxes(token)
        except APIError as e:
            api.raise_if_signed_out(e)
            purchasing_taxes = []

        if tab == "taxes":
            content = _taxes_tab(purchasing_taxes, date.fromisoformat(await _company_today(token)), lang=lang,
                                prefix="purchasing-taxes", import_path=None)
        elif tab == "terms-conditions":
            try:
                tc_templates = await api.get_terms_conditions(token)
            except (APIError, Exception) as e:
                if isinstance(e, APIError):
                    api.raise_if_signed_out(e)
                tc_templates = []
            content = _terms_conditions_tab(tc_templates, prefix="purchasing-terms-conditions", scope="purchasing")
        elif tab == "numbering":
            content = await _numbering_content(token, _PURCHASING_DOC_TYPES)
        else:
            content = _taxes_tab(purchasing_taxes, date.fromisoformat(await _company_today(token)), lang=lang,
                                prefix="purchasing-taxes", import_path=None)
            tab = "taxes"

        return await base_shell(
            _section_breadcrumb(t("subscriptions.purchasing", lang)),
            page_header(t("settings_purchasing.page_title", lang)),
            _purchasing_tabs(tab, lang=lang),
            content,
            title=page_title("page.settings"),
            nav_active="settings",
            lang=lang,
            request=request,
        )
