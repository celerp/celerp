# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Settings > Tax compliance > Credentials: the certificates and keys the company's compliance
module uses with its tax authority, listed by label and fingerprint only, with Add, Replace and
Delete. Every row and refusal comes from the API (celerp/routers/tax_compliance.py)."""
from __future__ import annotations

from fasthtml.common import *
from starlette.requests import Request
from starlette.responses import RedirectResponse

import ui.api_client as api
from ui.api_client import APIError
from ui.components.encode import safe_url
from ui.components.list_page import list_page_header
from ui.components.shell import base_shell, no_access_banner, page_title
from ui.components.table import EMPTY, breadcrumbs, empty_state_cta, format_value
from ui.config import get_token as _token
from ui.i18n import t

SETTINGS = "/settings/tax-compliance"
CREDENTIALS = SETTINGS + "/credentials"
_SECTION = "credentials-section"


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


async def _upload(request: Request) -> tuple[dict, tuple[str, bytes, str] | None]:
    form = await request.form()
    upload = form.get("file")
    file = (upload.filename, await upload.read(), upload.content_type or "application/octet-stream") \
        if getattr(upload, "filename", "") else None
    return {k: form.get(k) or "" for k in ("label", "module", "secret") if form.get(k) is not None}, file


def setup_routes(app):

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
