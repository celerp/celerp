# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Settings > Tax compliance: the company's tax authority obligation with its branches and
permits, each value click-to-edit; and Credentials: the certificates and keys the compliance
module uses with its tax authority, listed by label and fingerprint only, with Add, Replace and
Delete. Every row and refusal comes from the API (celerp/routers/tax_compliance.py)."""
from __future__ import annotations

from fasthtml.common import *
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

import ui.api_client as api
from ui.api_client import APIError
from ui.components.encode import safe_url
from ui.components.list_page import list_page_header
from ui.components.shell import base_shell, no_access_banner, page_title
from ui.components.table import (
    EMPTY, breadcrumbs, display_cell, editable_cell, empty_state_cta, format_value, searchable_select,
)
from ui.config import get_token as _token
from ui.i18n import t

SETTINGS = "/settings/tax-compliance"
CREDENTIALS = SETTINGS + "/credentials"
_SECTION = "credentials-section"
_OBLIGATION = "obligation-section"
# Click-to-edit values: the obligation's, and each branch's (its permit's but the point of sale).
_OBLIGATION_FIELDS = {"module": "th.module", "from": "th.valid_from", "to": "th.valid_to"}
_BRANCH_FIELDS = {"pos": "compliance.th_pos", "reference": "compliance.th_permit",
                  "scope": "compliance.th_permit_scope", "from": "th.valid_from", "to": "th.valid_to"}
_DAYS = ("from", "to")


def _error(e: APIError) -> FT:
    api.raise_if_signed_out(e)
    return no_access_banner(e) if e.status == 403 else Div(api.error_message(e), cls="error-banner")


def _secret_fields(required_label: bool) -> list:
    """The label, and the credential as an uploaded file or pasted text."""
    return [
        Label(t("th.label"), Input(type="text", name="label", maxlength="100", required=required_label,
                                   cls="form-input")),
        Label(t("compliance.credential_file"), Input(type="file", name="file", cls="form-input")),
        Label(t("compliance.credential_paste"), Textarea("", name="secret", rows="3", cls="form-input")),
    ]


def _form(action: str, *fields, submit: str) -> FT:
    return Form(*fields, Button(submit, type="submit", cls="btn btn--primary"),
                hx_post=safe_url(action), hx_encoding="multipart/form-data", hx_target=f"#{_SECTION}",
                hx_swap="outerHTML", cls="form-stack")


def _add_form(modules: list[str]) -> FT:
    module = Label(t("th.module"), Select(*[Option(m, value=m) for m in modules], name="module", cls="form-input"))
    return Details(Summary(t("compliance.credential_add"), cls="btn btn--secondary"),
                   _form(CREDENTIALS, *_secret_fields(True), module, submit=t("btn.save")), id="credential-add")


def _row(row: dict) -> FT:
    handle = row["handle"]
    replace = Details(Summary(t("compliance.credential_replace"), cls="btn btn--ghost"),
                      _form(f"{CREDENTIALS}/{handle}/replace", *_secret_fields(False),
                            submit=t("compliance.credential_replace")))
    delete = Button(t("btn.delete"), cls="btn btn--ghost", hx_post=safe_url(f"{CREDENTIALS}/{handle}/delete"),
                    hx_target=f"#{_SECTION}", hx_swap="outerHTML",
                    hx_confirm=t("compliance.credential_delete_confirm", label=row["label"]))
    return Tr(Td(row["label"]), Td(Code(row["fingerprint"])), Td(row["module"]),
              Td(format_value(row["created_at"], "date")), Td(row.get("status") or t("compliance.credential_ready")),
              Td(replace, delete), cls="data-row", id=f"credential-{handle}")


def _section(rows: list[dict]) -> FT:
    modules = sorted({r["module"] for r in rows})
    if not rows:
        body = empty_state_cta(t("compliance.credentials_empty"), hint=t("compliance.credentials_summary"),
                               more=(_add_form(modules),))
    else:
        head = Tr(*[Th(t(k)) for k in ("th.label", "compliance.th_fingerprint", "th.module", "th.date", "th.status")],
                  Th(EMPTY))
        body = Div(_add_form(modules), Div(Table(Thead(head), Tbody(*[_row(r) for r in rows]), cls="data-table"),
                                           cls="table-scroll-wrap"))
    return Div(body, id=_SECTION)


def _cell_url(branch_id: str | None, field: str) -> str:
    return safe_url(f"{SETTINGS}/branches/{branch_id}/{field}" if branch_id else f"{SETTINGS}/obligation/{field}")


def _branch_value(branch: dict, field: str):
    return branch["pos"] if field == "pos" else branch["permit"].get(field)


def _cell(branch_id: str | None, field: str, value) -> FT:
    return display_cell(branch_id or "obligation", field, value or None, cell_type="date" if field in _DAYS else "text",
                        edit_url=_cell_url(branch_id, field) + "/edit")


def _editor(branch_id: str | None, field: str, value, modules: list[str] = ()) -> FT:
    url = _cell_url(branch_id, field)
    label = t((_BRANCH_FIELDS if branch_id else _OBLIGATION_FIELDS)[field])
    if field == "module":
        return editable_cell("obligation", field, value, cell_type="select", options=list(modules),
                             patch_url=url, searchable=True, aria_label=label)
    return editable_cell(branch_id or "obligation", field, value or "", cell_type="date" if field in _DAYS else "text",
                         patch_url=url, aria_label=label)


def _missing():
    return Response(status_code=404)


def _date_input(name: str, required: bool) -> FT:
    return Input(type="date", name=name, required=required, cls="form-input")


def _obligation_form(modules: list[str]) -> FT:
    return Details(Summary(t("compliance.obligation_add"), cls="btn btn--primary"), Form(
        Label(t("th.module"), searchable_select("module", modules)),
        Label(t("th.valid_from"), _date_input("from", True)), Label(t("th.valid_to"), _date_input("to", False)),
        Button(t("btn.save"), type="submit", cls="btn btn--primary"),
        hx_post=safe_url(SETTINGS + "/obligation"), hx_target=f"#{_OBLIGATION}", hx_swap="outerHTML",
        cls="form-stack"), id="obligation-add")


def _branch_form(locations: list[dict]) -> FT:
    return Details(Summary(t("compliance.branch_add"), cls="btn btn--secondary"), Form(
        Label(t("th.location"), searchable_select("location_id", [(str(x["id"]), x["name"]) for x in locations])),
        Label(t("compliance.th_pos"), Input(type="text", name="pos", maxlength="64", cls="form-input")),
        Label(t("compliance.th_permit"), Input(type="text", name="reference", maxlength="100", required=True,
                                               cls="form-input")),
        Label(t("compliance.th_permit_scope"), Input(type="text", name="scope", maxlength="200", cls="form-input")),
        Label(t("th.valid_from"), _date_input("from", True)), Label(t("th.valid_to"), _date_input("to", False)),
        Button(t("btn.save"), type="submit", cls="btn btn--primary"),
        hx_post=safe_url(SETTINGS + "/branches"), hx_target=f"#{_OBLIGATION}", hx_swap="outerHTML",
        cls="form-stack"), id="branch-add")


def _obligation_section(read: dict, locations: list[dict]) -> FT:
    value = read["tax_compliance"]
    ob = value.get("obligation")
    if ob is None:
        return Div(empty_state_cta(t("compliance.no_obligation"), more=(_obligation_form(read["modules"]),)),
                   id=_OBLIGATION)
    names = {str(x["id"]): x["name"] for x in locations}
    head = Tr(Th(t("label.country")), *[Th(t(k)) for k in _OBLIGATION_FIELDS.values()])
    obligation = Table(Thead(head), Tbody(Tr(Td(ob["country"]), *[_cell(None, f, ob[f]) for f in _OBLIGATION_FIELDS],
                                             cls="data-row")), cls="data-table")
    rows = value.get("branches") or []
    branch_head = Tr(Th(t("th.location")), *[Th(t(k)) for k in _BRANCH_FIELDS.values()])
    branches = Table(Thead(branch_head), Tbody(*[
        Tr(Td(names.get(b["location_id"], EMPTY)), *[_cell(b["branch_id"], f, _branch_value(b, f)) for f in _BRANCH_FIELDS],
           cls="data-row", id=f"branch-{b['branch_id']}") for b in rows]), cls="data-table") if rows \
        else P(t("compliance.branches_empty"), cls="text-muted")
    return Div(Div(obligation, cls="table-scroll-wrap"), H3(t("compliance.branches_heading")), _branch_form(locations),
               Div(branches, cls="table-scroll-wrap"), id=_OBLIGATION)


async def _locations(token: str) -> list[dict]:
    rows = await api.get_locations(token)
    return rows.get("items", rows) if isinstance(rows, dict) else rows


async def _upload(request: Request) -> tuple[dict, tuple[str, bytes, str] | None]:
    form = await request.form()
    upload = form.get("file")
    file = (upload.filename, await upload.read(), upload.content_type or "application/octet-stream") \
        if getattr(upload, "filename", "") else None
    return {k: form.get(k) or "" for k in ("label", "module", "secret") if form.get(k) is not None}, file


def setup_routes(app):

    @app.get(SETTINGS)
    async def tax_compliance_page(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        try:
            content = _obligation_section(await api.compliance_obligation(token), await _locations(token))
        except APIError as e:
            content = _error(e)
        crumbs = breadcrumbs([(t("page.settings"), "/settings"), (t("page.tax_compliance"), None)])
        return await base_shell(crumbs, list_page_header(t("page.tax_compliance"), summary=t("compliance.settings_summary")),
                                content, title=page_title("page.tax_compliance"), nav_active="settings",
                                request=request)

    async def _obligation_after(request: Request, change) -> FT:
        """The obligation section after ``change``, or the refusal as the page's error text."""
        token = _token(request)
        try:
            await change(token)
            return _obligation_section(await api.compliance_obligation(token), await _locations(token))
        except APIError as e:
            return api.refusal_response(e)

    def _dates(form) -> dict:
        return {"from": form.get("from") or None, "to": form.get("to") or None}

    @app.post(SETTINGS + "/obligation")
    async def tax_compliance_obligation_add(request: Request):
        form = await request.form()

        async def change(token):
            read = await api.compliance_obligation(token)
            value = {"obligation": {"country": (await api.get_company(token)).get("settings", {}).get("country"),
                                    "module": form.get("module") or "", **_dates(form)},
                     "branches": read["tax_compliance"].get("branches") or []}
            await api.compliance_obligation_save(token, value, read["digest"])
        return await _obligation_after(request, change)

    @app.post(SETTINGS + "/branches")
    async def tax_compliance_branch_add(request: Request):
        form = await request.form()
        body = {"location_id": form.get("location_id") or "", "pos": form.get("pos") or "",
                "permit": {"reference": form.get("reference") or "", "scope": form.get("scope") or "", **_dates(form)}}
        return await _obligation_after(request, lambda token: api.compliance_branch_save(token, body))

    async def _current(token: str, branch_id: str | None, field: str):
        """The value shown in the cell, and the read it came from."""
        read = await api.compliance_obligation(token)
        value = read["tax_compliance"]
        if branch_id is None:
            return (value.get("obligation") or {}).get(field), read
        branch = next((b for b in value.get("branches") or [] if b["branch_id"] == branch_id), None)
        return (_branch_value(branch, field) if branch else None), read

    async def _cell_view(request: Request, branch_id: str | None, field: str, edit: bool):
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        try:
            value, read = await _current(token, branch_id, field)
        except APIError as e:
            return P(api.error_message(e), cls="cell-error")
        return _editor(branch_id, field, value, read["modules"]) if edit else _cell(branch_id, field, value)

    async def _cell_save(request: Request, branch_id: str | None, field: str):
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        typed = str((await request.form()).get("value", "")).strip()
        modules: list[str] = []
        try:
            value, read = await _current(token, branch_id, field)
            modules, stored = read["modules"], read["tax_compliance"]
            if branch_id is None:
                ob = {**(stored.get("obligation") or {}), field: typed or None}
                await api.compliance_obligation_save(token, {**stored, "obligation": ob}, read["digest"])
            else:
                branch = next((b for b in stored.get("branches") or [] if b["branch_id"] == branch_id), {})
                body = {"pos": typed} if field == "pos" else {"permit": {**branch.get("permit", {}), field: typed or None}}
                await api.compliance_branch_save(token, body, branch_id)
        except APIError as e:
            return _editor(branch_id, field, typed, modules)(P(api.error_message(e), cls="cell-error"))
        return _cell(branch_id, field, typed or None)

    @app.get(SETTINGS + "/obligation/{field}/edit")
    async def tax_compliance_obligation_edit(request: Request, field: str):
        return await _cell_view(request, None, field, True) if field in _OBLIGATION_FIELDS else _missing()

    @app.get(SETTINGS + "/obligation/{field}/display")
    async def tax_compliance_obligation_display(request: Request, field: str):
        return await _cell_view(request, None, field, False) if field in _OBLIGATION_FIELDS else _missing()

    @app.patch(SETTINGS + "/obligation/{field}")
    async def tax_compliance_obligation_save(request: Request, field: str):
        return await _cell_save(request, None, field) if field in _OBLIGATION_FIELDS else _missing()

    @app.get(SETTINGS + "/branches/{branch_id}/{field}/edit")
    async def tax_compliance_branch_edit(request: Request, branch_id: str, field: str):
        return await _cell_view(request, branch_id, field, True) if field in _BRANCH_FIELDS else _missing()

    @app.get(SETTINGS + "/branches/{branch_id}/{field}/display")
    async def tax_compliance_branch_display(request: Request, branch_id: str, field: str):
        return await _cell_view(request, branch_id, field, False) if field in _BRANCH_FIELDS else _missing()

    @app.patch(SETTINGS + "/branches/{branch_id}/{field}")
    async def tax_compliance_branch_save(request: Request, branch_id: str, field: str):
        return await _cell_save(request, branch_id, field) if field in _BRANCH_FIELDS else _missing()

    @app.get(CREDENTIALS)
    async def compliance_credentials_page(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        try:
            content = _section(await api.compliance_credentials(token))
        except APIError as e:
            content = _error(e)
        crumbs = breadcrumbs([(t("page.settings"), "/settings"), (t("page.tax_compliance"), SETTINGS),
                              (t("page.tax_compliance_credentials"), None)])
        return await base_shell(crumbs, list_page_header(t("page.tax_compliance_credentials"),
                                                         summary=t("compliance.credentials_summary")),
                                content, title=page_title("page.tax_compliance_credentials"),
                                nav_active="settings", request=request)

    async def _after(request: Request, change) -> FT:
        """The credentials section after ``change``, or the refusal as the page's error text."""
        token = _token(request)
        try:
            await change(token)
            return _section(await api.compliance_credentials(token))
        except APIError as e:
            return api.refusal_response(e)

    @app.post(CREDENTIALS)
    async def compliance_credential_add(request: Request):
        form, file = await _upload(request)
        return await _after(request, lambda token: api.compliance_credential_save(token, form, file))

    @app.post(CREDENTIALS + "/{handle}/replace")
    async def compliance_credential_replace(request: Request, handle: str):
        form, file = await _upload(request)
        return await _after(request, lambda token: api.compliance_credential_save(token, form, file, handle))

    @app.post(CREDENTIALS + "/{handle}/delete")
    async def compliance_credential_delete(request: Request, handle: str):
        return await _after(request, lambda token: api.compliance_credential_delete(token, handle))
