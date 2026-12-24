# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

"""Company migration wizard: move a company's books from another system into Celerp.

The wizard runs in three modes that share every step renderer and differ only in
their base path, Back target and API authentication:

- bootstrap (`/setup/migrate`): no user exists yet; the first owner and company
  are created by the migration itself.
- company (`/setup/new-company/migrate`): a signed-in owner adds another company.
- start_company (`/setup/start-company/migrate`): a login whose last company was
  reset signs in with its email and password at the upload and at the start, and the
  migration creates its company.

Steps: choose source and upload, coverage and method, mapping (only when the scan
asks questions), review, then the run pages under `/migrations/{run_id}`: progress,
verify, complete, discard.

The scan token lives only in an HttpOnly cookie scoped to the mode's base path and
in request bodies to the API, never in a URL.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from datetime import date
from decimal import InvalidOperation
from pathlib import Path
from urllib.parse import urlsplit

from fasthtml.common import *
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

from celerp.accounting_roles import account_label
from celerp.services.app_paths import is_app_local_path
from celerp.importers.adapters.base import COMPANY_QUESTION
from celerp.importers.schema import HISTORY_CHECK, shown_count
from celerp.services.migration_scan_store import LONGEST_TTL_SECONDS
import ui.api_client as api
from ui.api_client import APIError
from ui.components.posting_accounts import NEW_ACCOUNT, account_picker
from ui.components.shell import auth_shell, client_scripts, flash, page_title, sign_in_fields, toast_header, error_flash
from ui.components.activity import fmt_qty
from ui.components.attrs import hx_vals
from ui.components.currency import currency_label
from ui.components.files import fmt_size
from ui.components.table import EMPTY, display_enum, fmt_money, format_value, searchable_select
from ui.config import (
    clear_session_cookies,
    cookie_domain,
    get_token,
    session_cookie_secure,
)
from ui.i18n import date_text, doc_type_label, get_lang, refusal_text, role_label, t
from ui.routes.account import account_panel
from ui.security import company_owner, hx_redirect, upload_sender
from ui.routes.auth import auth_header, finish_sign_in
from ui.routes.setup import browser_timezone_field, company_choice_script, setup_timezone
from ui.streaming import ClosingStreamingResponse
from ui.components.encode import EVENT, call, html_response, safe_url
from celerp.services.money import to_decimal

SCAN_COOKIE = "celerp_migration_scan"
SOURCE_REQUEST_URL = "https://celerp.com/migrate/request"
_SEARCHABLE_OVER = 10
_ACTIVE_STATUSES = ("preparing", "running", "cancel_requested", "reconciling")
_RESUMABLE_STATUSES = ("cancelled", "interrupted", "failed")
_PHASES = (
    "company_settings", "currencies_taxes_accounts", "contacts_locations", "inventory_masters",
    "operational_documents", "settlements", "inventory_opening_adjustments",
    "residual_journals_or_cutover_opening", "attachments", "reconciliation", "ready_to_finalize",
)
_BLOCKING_COVERAGE = ("unsupported_financial_blocker", "unclassified")
_COVERAGE_BADGE = {
    "mapped": "badge--active",
    "mapped_with_loss": "badge--warning",
    "ignored_non_business": "badge--inactive",
    "unsupported_nonfinancial": "badge--warning",
    "unsupported_financial_blocker": "badge--danger",
    "unclassified": "badge--danger",
}
_PHASE_BADGE = {"done": "badge--active", "running": "badge--open", "failed": "badge--danger"}
_RESULT_BADGE = {"pass": "badge--active", "rounding": "badge--warning", "fail": "badge--danger"}
_TOTAL_CHECKS = ("debits_equal_credits", "ar_control", "ap_control")


@dataclass(frozen=True)
class WizardMode:
    key: str
    base: str
    back: str
    title: str = "migration.title"
    owner_only: str = "migration.owner_only"

    @property
    def bootstrap(self) -> bool:
        return self.key == "bootstrap"

    @property
    def start_company(self) -> bool:
        return self.key == "start_company"

    @property
    def api_group(self) -> str:
        """The API routes the steps use without a session."""
        return "start-company" if self.start_company else "bootstrap"


BOOTSTRAP = WizardMode("bootstrap", "/setup/migrate", "/setup")
COMPANY = WizardMode("company", "/setup/new-company/migrate", "/setup/new-company")
START_COMPANY = WizardMode("start_company", "/setup/start-company/migrate", "/setup/start-company")


# ---------------------------------------------------------------------------
# Scan state
# ---------------------------------------------------------------------------
# The scan lives in the API's scan store and every step reads it back by token.
# The Prepared by name typed at upload rides in its own cookie until the first
# decisions save stores it with the scan.

PREPARED_BY_COOKIE = "celerp_migration_prepared_by"
# A login with no company: the email it signed the upload with, so the start asks only
# for its password again.
EMAIL_COOKIE = "celerp_migration_email"


def wizard_cookie(resp, request: Request, name: str, value: str, max_age: int, path: str) -> None:
    """A cookie a setup or wizard page sets for its own pages (under *path*) only."""
    resp.set_cookie(name, value, max_age=max_age, path=path, httponly=True, samesite="strict",
                    secure=session_cookie_secure(request), domain=cookie_domain(request))


def _set_cookie(resp, name: str, value: str, mode: WizardMode, request: Request) -> None:
    wizard_cookie(resp, request, name, value, LONGEST_TTL_SECONDS, mode.base)


def _set_scan_cookies(resp, token: str, prepared_by: str, mode: WizardMode, request: Request,
                      email: str = "") -> None:
    for name, value in ((SCAN_COOKIE, token), (PREPARED_BY_COOKIE, prepared_by), (EMAIL_COOKIE, email)):
        if name == EMAIL_COOKIE and not email:
            continue
        _set_cookie(resp, name, value, mode, request)


def _clear_scan_cookie(resp, mode: WizardMode, request: Request) -> None:
    for name in (SCAN_COOKIE, PREPARED_BY_COOKIE, EMAIL_COOKIE):
        resp.delete_cookie(name, path=mode.base, domain=cookie_domain(request))


async def _read_scan(request: Request, mode: WizardMode, token: str) -> dict:
    """The scan entry for a token: the API's scan view plus the Prepared by name, or
    ``{"run_id"}`` when a run was already started from the scan. Raises APIError."""
    body = await api.migration_scan_read(api_token(request, mode), token, group=mode.api_group)
    if "run_id" in body:
        return {"run_id": body["run_id"]}
    scan = body["scan"]
    saved = (scan.get("decisions") or {}).get("prepared_by")
    return {"scan": scan, "prepared_by": saved or request.cookies.get(PREPARED_BY_COOKIE, "")}


# ---------------------------------------------------------------------------
# Shared page pieces
# ---------------------------------------------------------------------------

def _wizard_help(request: Request) -> list:
    """The way to the imports help page. Help pages need a signed-in company, so a login
    that has no company yet is not offered a page it cannot open."""
    if not get_token(request):
        return []
    return [A(t("help.title"), href="/help/core.imports", target="_blank",
              cls="btn btn--secondary btn--sm migration-wizard__help")]


def wizard_page(request: Request, *content, status_code: int = 200, title: str = "migration.title"):
    page = auth_shell(*client_scripts(get_lang(request), request),
                      Div(*_wizard_help(request), *content, cls="auth-card migration-wizard"),
                      title=page_title(title))
    if status_code == 200:
        return page
    return html_response(page, status_code=status_code)


def wizard_table(*parts, cls: str = "data-table") -> FT:
    """A wizard table: wider than the card, it scrolls sideways inside its own box."""
    return Div(Table(*parts, cls=cls), cls="table-scroll-wrap")


def back_link(href: str) -> FT:
    label = t("auth.return_to_setup") if href == "/setup" else t("btn.back")
    return P(A(label, href=safe_url(href), cls="auth-link"), cls="auth-alt-action")


def _steps(current: int) -> FT:
    labels = [t("migration.step_source"), t("migration.step_coverage"), t("migration.step_mapping"),
              t("migration.step_review"), t("migration.step_import"), t("migration.step_verify")]
    return Div(
        *[
            Div(
                Span(str(i + 1), cls=f"step-num {'step-num--active' if i + 1 == current else 'step-num--done' if i + 1 < current else ''}"),
                Span(label, cls=f"step-label {'step-label--active' if i + 1 == current else ''}"),
                cls="wizard-step",
            )
            for i, label in enumerate(labels)
        ],
        cls="wizard-steps",
    )


def _badge(text: str, cls: str) -> FT:
    return Span(text, cls=f"badge {cls}")


def field_errors(e: APIError) -> dict[str, str]:
    """A form refused field by field (each entry of ``errors`` names its ``field``), as
    the text of each field's refusal; empty for any other refusal."""
    return {x["field"]: refusal_text(x) for x in (e.data or {}).get("errors", [])
            if isinstance(x, dict) and "field" in x}


def field_error(errors: dict, field: str) -> FT | str:
    message = errors.get(field)
    return P(str(message), cls="form-hint text-danger") if message else ""


def choice_card(label: str, desc: str, *, href: str | None = None, post_to: str | None = None) -> FT:
    """One card of a setup chooser: a link, or a POST form for an action. The
    whole card is the click target; the label is the link or button itself."""
    if post_to:
        action = Button(label, type="submit", cls="quick-link-action")
        return Form(Strong(action), P(desc, cls="quick-link-desc"), method="post", action=safe_url(post_to),
                    cls="quick-link-card")
    return Div(Strong(A(label, href=safe_url(href), cls="quick-link-action")), P(desc, cls="quick-link-desc"),
               cls="quick-link-card")


def chooser(title: str, subtitle: str, cards: list, back: FT | str = "") -> FT:
    """The choice screen for adding another company (/setup/new-company)."""
    return Div(
        auth_header(title, subtitle),
        Div(*cards, cls="quick-links-grid"),
        back,
        cls="onboarding-card setup-chooser",
    )


# ---------------------------------------------------------------------------
# Gates
# ---------------------------------------------------------------------------

async def gate(request: Request, mode: WizardMode):
    """Return a response when the request may not use this mode, else None."""
    if mode.start_company:
        # A signed-in user has a company: this way in is for a login without one.
        return RedirectResponse("/", status_code=302) if get_token(request) else None
    if mode.bootstrap:
        if get_token(request):
            return RedirectResponse("/", status_code=302)
        try:
            bootstrapped = await api.bootstrap_status()
        except APIError as e:
            from ui.routes.auth import _api_error_page
            return auth_shell(_api_error_page(str(e.detail)), title=page_title("page.api_unavailable"))
        if bootstrapped:
            from ui.routes.help import LOGIN
            return RedirectResponse(LOGIN, status_code=302)
        return await setup_code_step(request, mode.base)
    # The role is the API's, never the cookie's: the cookie is unsigned, and an upload
    # page runs this before its archive is read (ui.security.upload_sender).
    from ui.routes.settings import _check_permission

    async def owner_only() -> Response:
        owner = await company_owner(get_token(request))
        return wizard_page(request, auth_header(t(mode.title)), flash(t(mode.owner_only, owner=owner)),
                           back_link(mode.back),
                           status_code=403, title=mode.title)
    return await _check_permission(request, "manage_company_lifecycle", denied=owner_only)


def api_token(request: Request, mode: WizardMode) -> str | None:
    """The session token for the API, or None where there is no session: in bootstrap mode
    no user exists yet, and a login with no company has none."""
    return None if mode.bootstrap or mode.start_company else get_token(request)


def upload_again_page(request: Request, mode: WizardMode, message: str) -> Response:
    """An upload that is gone: the reason, and the way to upload the file again."""
    resp = wizard_page(request, auth_header(t(mode.title)), flash(message),
                       A(t("migration.upload_again"), href=safe_url(mode.base), cls="btn btn--primary btn--full"),
                       back_link(mode.back), title=mode.title)
    return resp if isinstance(resp, Response) else html_response(resp)


def _expired(request: Request, mode: WizardMode, message: str | None = None):
    resp = upload_again_page(request, mode, message or t("migration.scan_expired"))
    _clear_scan_cookie(resp, mode, request)
    return resp


async def _current_scan(request: Request, mode: WizardMode):
    """(token, entry) for the request's scan, or (None, the response explaining why not)."""
    token = request.cookies.get(SCAN_COOKIE)
    if not token:
        return None, _expired(request, mode)
    try:
        entry = await _read_scan(request, mode, token)
    except APIError as e:
        if e.status == 410:
            return None, _expired(request, mode, str(e.detail))
        return None, wizard_page(request, auth_header(t("migration.title")), error_flash(e), back_link(mode.back),
                           status_code=e.status if e.status >= 400 else 502)
    if "run_id" in entry:
        # The start went through but its response was lost: continue with that run.
        resp = RedirectResponse(f"/migrations/{entry['run_id']}", status_code=303)
        _clear_scan_cookie(resp, mode, request)
        return None, resp
    return token, entry


# ---------------------------------------------------------------------------
# Step 1: choose source and upload
# ---------------------------------------------------------------------------

async def _sources() -> tuple[list[dict], str | None]:
    try:
        return await api.migration_sources(), None
    except APIError as e:
        return [], str(e.detail)


def _source_request_form() -> FT:
    return Form(
        Label(t("migration.source_request"), For="source-request", cls="form-label"),
        Div(
            Input(type="text", id="source-request", name="source", cls="form-input",
                  placeholder=t("migration.source_request_placeholder")),
            Button(t("migration.source_request_open"), type="submit", cls="btn btn--secondary"),
            cls="inline-form-row",
        ),
        method="get", action=SOURCE_REQUEST_URL, target="_blank", rel="noopener",
        cls="auth-form mt-md",
    )


def _credentials(form) -> tuple[str, str] | None:
    """The email and password a login with no company typed, or None when either is missing."""
    email, password = str(form.get("email", "")).strip(), str(form.get("password", ""))
    return (email, password) if email and password else None


def setup_code_field() -> FT:
    from celerp.config import config_path
    return Div(
        Label(t("label.setup_code"), For="setup_code", cls="form-label"),
        Input(type="text", id="setup_code", name="setup_code", required=True, cls="form-input"),
        P(t("msg.setup_code_hint", path=str(config_path().parent / "setup-code")), cls="form-hint"),
        cls="form-group",
    )


# Before anyone is set up, a first-run upload page asks for the setup code first and the
# browser keeps it for the setup pages; each step hands it to the API (X-Setup-Code).
SETUP_CODE_COOKIE = "celerp_setup_code"
SETUP_CODE_SECONDS = 3600  # how long the browser keeps it
SETUP_CODE_STEP = "/setup/setup-code"


def setup_code(request: Request) -> str | None:
    """The setup code the browser holds from the setup-code step, or None."""
    return request.cookies.get(SETUP_CODE_COOKIE) or None


def _setup_code_page(request: Request, page: str, error: str | None = None) -> Response:
    """The step asking for the setup code, which then goes on to *page*."""
    return html_response(wizard_page(
        request,
        auth_header(t("label.setup_code"), t("setup.code_first")),
        flash(error) if error else "",
        Form(setup_code_field(), Input(type="hidden", name="next", value=page),
             Button(t("btn.continue"), type="submit", cls="btn btn--primary btn--full"),
             method="post", action=SETUP_CODE_STEP, cls="auth-form",
             onkeydown=call("celerpGoOnEscape", EVENT, "/setup")),
        back_link("/setup"),
        title="label.setup_code",
    ))


async def setup_code_step(request: Request, page: str, *, check: bool = False) -> Response | None:
    """None when the first-run page *page* may go on: the install asks for no setup code, or
    the browser holds one; else the step asking for it. With *check*, run before an upload's
    body is read, the API checks the code held (a wrong one is dropped and asked again); an
    in-page check (HTMX) goes to *page*, which asks for the code."""
    code = setup_code(request)
    if not check:
        return None if code or not await api.setup_code_required() else _setup_code_page(request, page)
    try:
        await api.check_setup_code(code)
    except APIError as e:
        resp = (hx_redirect(page) if request.headers.get("hx-request")
                else _setup_code_page(request, page, refusal_text(e.detail)))
        if e.status == 403:
            resp.delete_cookie(SETUP_CODE_COOKIE, path="/setup", domain=cookie_domain(request))
        return resp
    return None


def setup_code_first(check, page: str):
    """The upload sender of the first-run page *page*: *check*, then the setup code."""
    async def sender(request: Request) -> Response | None:
        refused = await check(request)
        return refused if refused is not None else await setup_code_step(request, page, check=True)
    return sender


async def _setup_code_submit(request: Request):
    form = await request.form()
    code, page = str(form.get("setup_code", "")).strip(), str(form.get("next", ""))
    page = page if is_app_local_path(page) and page.startswith("/setup" + "/") else "/setup"
    try:
        await api.check_setup_code(code or None)
    except APIError as e:
        return _setup_code_page(request, page, refusal_text(e.detail))
    resp = RedirectResponse(page, status_code=303)
    if code:
        wizard_cookie(resp, request, SETUP_CODE_COOKIE, code, SETUP_CODE_SECONDS, "/setup")
    return resp


# Where each source's file comes from, in the words of that system's own menus, or what to
# know before exporting it.
_EXPORT_HELP = {"manager_io": "migration.export_help.manager_io", "quickbooks_online": "migration.export_warning_qbo"}


def _fetched_help(mode: WizardMode) -> list[tuple]:
    """The source step's words for Xero, read by signing in: before setup there is no
    login to sign in with yet."""
    if mode.bootstrap:
        return [(t("migration.xero_snapshot_bootstrap"),)]
    return [(t("migration.err_xero_uploaded"), " ",
             A(t("migration.xero_snapshot_connect"), href=safe_url(f"{mode.base}/xero"), cls="auth-link"))]


async def _source_page(request: Request, mode: WizardMode, *, selected: str = "", prepared_by: str = "",
                       error: str | None = None, back: str | None = None, email: str = "",
                       notice: str | None = None):
    sources, sources_error = await _sources()
    artifacts = [a for s in sources if not s.get("fetched") for a in s.get("artifacts", [])]
    accepted = ", ".join(f"{a['label']} ({', '.join(a.get('extensions', []))})" for a in artifacts)
    # How to export from each system; once a system is chosen only its own steps show. A
    # system Celerp reads by signing in shows the way to sign in instead.
    guidance = [P(*text, cls="form-hint", data_export_help=s["key"], hidden=bool(selected) and s["key"] != selected)
                for s in sources
                for text in (_fetched_help(mode) if s.get("fetched") else
                             ([(t(_EXPORT_HELP[s["key"]]),)] if s["key"] in _EXPORT_HELP else []) + (
                                 [(s["accepts"],)] if s.get("accepts") else []))]
    options = [("", t("migration.detect_source"))] + [(s["key"], s["display_name"]) for s in sources]
    radios = [
        Label(
            Input(type="radio", name="source", value=key, checked=(key == selected)),
            Span(label),
            cls="migration-source",
        )
        for key, label in options
    ]
    upload = Form(
        Fieldset(Legend(t("migration.source_label"), cls="form-label"), *radios, cls="form-group",
                 onchange="document.querySelectorAll('[data-export-help]').forEach(p => "
                          "p.hidden = !!event.target.value && p.dataset.exportHelp !== event.target.value)"),
        Div(
            Label(t("migration.files_label"), For="files", cls="form-label"),
            # No accept filter: an unexpected file reaches the scan and its refusal message.
            Input(type="file", id="files", name="files", cls="form-input"),
            P(t("migration.accepted_files", files=accepted), cls="form-hint") if accepted else "",
            *guidance,
            cls="form-group",
        ),
        Div(
            Label(t("migration.prepared_by"), For="prepared_by", cls="form-label"),
            Input(type="text", id="prepared_by", name="prepared_by", value=prepared_by, cls="form-input"),
            P(t("migration.prepared_by_hint"), cls="form-hint"),
            cls="form-group",
        ),
        *(sign_in_fields(email) if mode.start_company else []),
        P(t("migration.retention"), cls="form-hint"),
        Button(t("migration.analyze"), type="submit", cls="btn btn--primary btn--full"),
        method="post", action=safe_url(f"{mode.base}/scan"), enctype="multipart/form-data", cls="auth-form",
    )
    sample = Form(
        *(sign_in_fields(email) if mode.start_company else []),
        Button(t("migration.try_sample"), type="submit", cls="btn btn--secondary btn--full"),
        method="post", action=safe_url(f"{mode.base}/sample"), cls="auth-form mt-sm",
    )
    return wizard_page(
        request,
        _steps(1),
        auth_header(t("migration.title"), t("migration.source_subtitle")),
        P(t("migration.start_company_hint"), cls="form-hint") if mode.start_company else "",
        flash(error) if error else "",
        flash(sources_error) if sources_error else "",
        flash(notice, "success") if notice else "",
        upload,
        # A client can send their export files by link instead; loaded after the page,
        # since it asks the cloud for the requests sent.
        Div(id="export-requests", hx_get=f"{mode.base}/requests", hx_trigger="load", hx_swap="outerHTML") if mode is COMPANY else "",
        # Or the firm hands the whole set to Celerp's team to move.
        Div(id="move-requests", hx_get=f"{mode.base}/move-requests", hx_trigger="load", hx_swap="outerHTML") if mode is COMPANY else "",
        sample,
        _source_request_form(),
        back_link(back or mode.back),
    )


def _change_source_page(request: Request, mode: WizardMode, entry: dict, source: str):
    scan = entry["scan"]
    return wizard_page(
        request,
        _steps(1),
        auth_header(t("migration.change_source_title"),
                t("migration.change_source_body", file=scan.get("file_name", ""))),
        Form(
            Input(type="hidden", name="source", value=source),
            Input(type="hidden", name="confirm", value="1"),
            Input(type="hidden", name="prepared_by", value=entry.get("prepared_by", "")),
            Button(t("migration.change_source_confirm"), type="submit", cls="btn btn--primary btn--full"),
            method="get", action=safe_url(mode.base), cls="auth-form",
        ),
        A(t("migration.keep_current_file"), href=safe_url(f"{mode.base}/coverage"), cls="btn btn--secondary btn--full mt-sm"),
        back_link(mode.back),
    )


async def _choose_source(request: Request, mode: WizardMode):
    if (denied := await gate(request, mode)) is not None:
        return denied
    q = request.query_params
    source = q.get("source", "")
    prepared_by = q.get("prepared_by", "")
    back = None
    clear = False
    token = request.cookies.get(SCAN_COOKIE)

    from_run = q.get("from_run", "") if api_token(request, mode) else ""
    if from_run:
        clear = True
        back = f"/migrations/{from_run}/complete"
        try:
            run = await api.get_migration_run(get_token(request), from_run)
            source = source or run.get("source_system") or ""
            prepared_by = prepared_by or run.get("prepared_by") or ""
        except APIError as e:
            resp = await _source_page(request, mode, selected=source, prepared_by=prepared_by,
                                      error=str(e.detail), back=back)
            return _with_cleared_scan(resp, request, mode)
    elif source and token:
        try:
            entry = await _read_scan(request, mode, token)
        except APIError as e:
            if e.status not in (404, 410):  # unknown, not gone: the confirm step cannot be shown, so say why
                return await _source_page(request, mode, selected=source, prepared_by=prepared_by,
                                          error=str(e.detail), back=back)
            entry = None  # the scan is gone: nothing to replace
        if entry is not None and "scan" in entry and source != entry["scan"].get("source_system"):
            if q.get("confirm") != "1":
                return _change_source_page(request, mode, entry, source)
            clear = True

    resp = await _source_page(request, mode, selected=source, prepared_by=prepared_by, back=back)
    return _with_cleared_scan(resp, request, mode) if clear else resp


def _with_cleared_scan(resp, request: Request, mode: WizardMode):
    if not isinstance(resp, Response):
        resp = html_response(resp)
    _clear_scan_cookie(resp, mode, request)
    return resp


async def _scan_and_continue(request: Request, mode: WizardMode, files: list, source: str | None,
                             prepared_by: str, credentials: tuple[str, str] | None):
    email = credentials[0] if credentials else ""
    page = {"selected": source or "", "prepared_by": prepared_by, "email": email}
    if mode.start_company and credentials is None:
        return await _source_page(request, mode, **page, error=t("auth.email_password_required"))
    try:
        result = await api.migration_scan(api_token(request, mode), files, source, setup_code=setup_code(request),
                                          group=mode.api_group, credentials=credentials)
    except APIError as e:
        error = t("migration.scan_rate_limited") if e.status == 429 else str(e.detail)
        return await _source_page(request, mode, **page, error=error)
    resp = RedirectResponse(f"{mode.base}/coverage", status_code=303)
    _set_scan_cookies(resp, result["scan_token"], prepared_by, mode, request, email)
    return resp


async def _upload(request: Request, mode: WizardMode):
    if (denied := await gate(request, mode)) is not None:
        return denied
    form = await request.form()
    source = str(form.get("source", "")).strip() or None
    prepared_by = str(form.get("prepared_by", "")).strip()
    credentials = _credentials(form) if mode.start_company else None
    uploads = [f for f in form.getlist("files") if getattr(f, "filename", "")]
    if not uploads:
        return await _source_page(request, mode, selected=source or "", prepared_by=prepared_by,
                                  email=str(form.get("email", "")).strip(), error=t("migration.choose_file"))
    files = [(f.filename, f.file) for f in uploads]
    return await _scan_and_continue(request, mode, files, source, prepared_by, credentials)


# ---------------------------------------------------------------------------
# Export requests: a client sends their export file by link
# ---------------------------------------------------------------------------
# The owner emails a client how to export a source's one file. The client uploads it
# from the link, encrypted with a key only the link and this installation hold, and the
# owner scans what arrived. Only a signed-in owner has a firm to send from, so only the
# company mode shows this.

EXPORT_REQUEST_FIELDS = ("operation_id", "firm_name", "client_name", "recipient", "reply_to", "source")
_REQUEST_BADGE = {"pending": "badge--pending", "sent": "badge--open", "arrived": "badge--active",
                  "revoked": "badge--neutral", "expired": "badge--neutral"}


def _request_id(request: Request) -> str | None:
    try:
        return str(uuid.UUID(request.path_params["request_id"]))
    except ValueError:
        return None


def _request_state(row: dict) -> str:
    status = row.get("status") or "pending"
    return "arrived" if status == "sent" and row.get("files") else status


def _request_actions(mode: WizardMode, row: dict) -> FT:
    path = f"{mode.base}/requests/{row['id']}"
    actions = []
    if row.get("files") and row.get("readable"):
        actions.append(Form(Button(t("migration.export_request_add"), type="submit", cls="btn btn--primary btn--sm"),
                            method="post", action=safe_url(f"{path}/add")))
    if row.get("status") in ("pending", "sent"):
        actions.append(Button(t("btn.revoke"), type="button", hx_post=f"{path}/revoke",
                              hx_confirm=t("migration.export_request_revoke_confirm"),
                              hx_target="#export-requests", hx_swap="outerHTML", cls="btn btn--danger btn--sm"))
    return Div(*actions, cls="flex-row flex-wrap gap-sm") if actions else Span(EMPTY)


def _client_cell(row: dict, names: dict[str, str]) -> FT:
    """The client, with the system its files come from on the line below."""
    return Td(Div(row.get("client_name") or EMPTY),
              Div(names.get(row.get("source"), row.get("source") or EMPTY), cls="form-hint"))


def _files_cell(row: dict) -> FT:
    """A request's files: the first name, and the rest one click away so a full set keeps
    the table inside the card."""
    names = [str(f.get("name")) for f in row.get("files") or []]
    if len(names) < 2:
        return Td(names[0] if names else EMPTY)
    return Td(Details(Summary(t("migration.request_files_more", first=names[0], n=len(names) - 1)),
                      *(Div(n) for n in names)))


def _requests_table(mode: WizardMode, rows: list[dict], names: dict[str, str]) -> FT:
    """The requests sent, newest first, each with the files that arrived."""
    if not rows:
        return P(t("migration.export_requests_empty"), cls="empty-state")
    rows = sorted(rows, key=lambda r: str(r.get("created_at") or ""), reverse=True)
    return Div(
        H4(t("migration.export_requests_waiting")),
        wizard_table(
            Thead(Tr(Th(t("migration.export_request_client")),
                     Th(t("migration.export_request_sent")), Th(t("th.status")),
                     Th(t("migration.export_request_files")), Th(t("th.actions")))),
            Tbody(*(Tr(_client_cell(r, names),
                       Td(format_value(r["created_at"], "date") if r.get("created_at") else EMPTY, cls="cell--date"),
                       Td(_badge(t(f"migration.export_request_status_{_request_state(r)}"),
                                 _REQUEST_BADGE.get(_request_state(r), "badge--neutral"))),
                       _files_cell(r),
                       Td(_request_actions(mode, r)))
                    for r in rows)),
        ),
        P(t("migration.export_request_revoke_reason"), cls="form-hint"),
    )


async def _requests_panel(request: Request, mode: WizardMode, *, values: dict | None = None,
                          error: str | None = None, notice: str | None = None, account: bool = False):
    """The ask-a-client section of the upload page, swapped in place by every action on it."""
    token = get_token(request)
    sources, sources_error = await _sources()
    sources = [s for s in sources if not s.get("fetched")]   # a fetched source has no file to ask a client for
    if values is None:
        try:
            last = await api.company_backup_sender(token)
        except APIError:
            last = {}
        values = {"firm_name": last.get("firm_name") or "", "reply_to": last.get("reply_to") or ""}
    operation = values.get("operation_id") or str(uuid.uuid4())
    try:
        rows, list_error = await api.migration_export_requests(token), None
    except APIError as e:
        rows, list_error = [], str(e.detail)
    if account:
        try:
            google = bool((await api.account_methods(token)).get("google"))
        except APIError:
            google = False
        message = account_panel(get_lang(request), google=google, next_action="export-send")
    else:
        message = flash(error) if error else ""

    def field(name: str, label: str, kind: str = "text", maxlength: str = "160") -> FT:
        return Div(Label(t(label), For=f"export-{name}", cls="form-label"),
                   Input(type=kind, id=f"export-{name}", name=name, value=values.get(name, ""),
                         required=True, maxlength=maxlength, cls="form-input"), cls="form-group")

    form = Form(
        Input(type="hidden", name="operation_id", value=operation),
        Div(Label(t("migration.source_label"), For="export-source", cls="form-label"),
            Select(*(Option(s["display_name"], value=s["key"], selected=s["key"] == values.get("source"))
                     for s in sources), id="export-source", name="source", cls="form-input"), cls="form-group"),
        field("client_name", "migration.export_request_client"),
        field("recipient", "migration.export_request_recipient", "email", "320"),
        field("firm_name", "company_backup.firm_label"),
        field("reply_to", "company_backup.reply_label", "email", "320"),
        Button(t("migration.export_request_send"), type="submit", cls="btn btn--secondary btn--full"),
        id="export-request-form", hx_post=f"{mode.base}/requests", hx_target="#export-requests",
        hx_swap="outerHTML", method="post", action=safe_url(f"{mode.base}/requests"), cls="auth-form",
    ) if sources else P(sources_error or t("migration.export_requests_no_source"), cls="empty-state")
    return html_response(Div(
        H3(t("migration.export_requests_title")),
        P(t("migration.export_requests_hint"), cls="form-hint"),
        P(notice, cls="flash flash--success") if notice else "",
        message,
        form,
        flash(list_error) if list_error else _requests_table(mode, rows, {s["key"]: s["display_name"] for s in sources}),
        id="export-requests", cls="export-requests",
    ))


async def _requests(request: Request, mode: WizardMode):
    if (denied := await gate(request, mode)) is not None:
        return denied
    return await _requests_panel(request, mode)


async def _send_request(request: Request, mode: WizardMode):
    if (denied := await gate(request, mode)) is not None:
        return denied
    form = await request.form()
    values = {k: str(form.get(k, "")).strip() for k in EXPORT_REQUEST_FIELDS}
    try:
        await api.migration_send_export_request(get_token(request), values)
    except APIError as e:
        # A retry keeps the same operation, so the client gets one email with one link.
        return await _requests_panel(request, mode, values=values, error=str(e.detail), account=e.status == 428)
    return await _requests_panel(
        request, mode, values={k: values[k] for k in ("firm_name", "reply_to", "source")},
        notice=t("migration.export_request_sent_to", email=values["recipient"]))


async def _add_request_files(request: Request, mode: WizardMode):
    """The client's file, scanned as if it had been chosen on the upload page."""
    if (denied := await gate(request, mode)) is not None:
        return denied
    token, request_id = get_token(request), _request_id(request)
    if request_id is None:
        return await _source_page(request, mode, error=t("migration.export_request_not_found"))
    try:
        result = await api.migration_add_export_request(token, request_id)
    except APIError as e:
        return await _source_page(request, mode, error=str(e.detail))
    resp = RedirectResponse(f"{mode.base}/coverage", status_code=303)
    _set_scan_cookies(resp, result["scan_token"], "", mode, request)
    return resp


async def _revoke_request(request: Request, mode: WizardMode):
    if (denied := await gate(request, mode)) is not None:
        return denied
    if (request_id := _request_id(request)) is None:
        return await _requests_panel(request, mode, error=t("migration.export_request_not_found"))
    try:
        await api.migration_revoke_export_request(get_token(request), request_id)
    except APIError as e:
        return await _requests_panel(request, mode, error=str(e.detail))
    return await _requests_panel(request, mode, notice=t("migration.export_request_revoked"))


# ---------------------------------------------------------------------------
# Move requests: Celerp's team moves a client from the scanned file
# ---------------------------------------------------------------------------
# The owner sends the file scanned on the upload page to Celerp's team, who move the
# books and email back a company copy. The file is sent readable, so the panel says
# who reads it and when it is deleted before anything is sent.

MOVE_REQUEST_FIELDS = ("operation_id", "firm_name", "client_name", "reply_to")
_MOVE_BADGE = {"uploading": "badge--pending", "received": "badge--open", "in_progress": "badge--active",
               "returned": "badge--active", "declined": "badge--danger", "withdrawn": "badge--neutral",
               "expired": "badge--neutral"}
_MOVE_OPEN = ("uploading", "received", "in_progress")


def _moves_table(mode: WizardMode, rows: list[dict], names: dict[str, str]) -> FT:
    """The move requests sent, newest first, each with its status and the team's note."""
    if not rows:
        return P(t("migration.move_requests_empty"), cls="empty-state")
    rows = sorted(rows, key=lambda r: str(r.get("created_at") or ""), reverse=True)

    def withdraw(row: dict) -> FT:
        if row.get("status") not in _MOVE_OPEN:
            return Span(EMPTY)
        return Button(t("migration.move_request_withdraw"), type="button",
                      hx_post=f"{mode.base}/move-requests/{row['id']}/withdraw",
                      hx_confirm=t("migration.move_request_withdraw_confirm"),
                      hx_target="#move-requests", hx_swap="outerHTML", cls="btn btn--danger btn--sm")

    def status(row: dict) -> FT:
        state = row.get("status") or "uploading"
        return _badge(t(f"migration.move_request_status_{state}") if state in _MOVE_BADGE else state,
                      _MOVE_BADGE.get(state, "badge--neutral"))

    return Div(
        H4(t("migration.move_requests_sent")),
        wizard_table(
            Thead(Tr(Th(t("migration.export_request_client")),
                     Th(t("migration.export_request_sent")), Th(t("th.status")),
                     Th(t("migration.move_request_note")), Th(t("migration.export_request_files")),
                     Th(t("th.actions")))),
            Tbody(*(Tr(_client_cell(r, names),
                       Td(format_value(r.get("submitted_at") or r["created_at"], "date")
                          if r.get("submitted_at") or r.get("created_at") else EMPTY, cls="cell--date"),
                       Td(status(r)), Td(r.get("note") or EMPTY),
                       _files_cell(r),
                       Td(withdraw(r)))
                    for r in rows)),
        ),
        P(t("migration.move_request_withdraw_reason"), cls="form-hint"),
    )


async def _moves_panel(request: Request, mode: WizardMode, *, values: dict | None = None,
                       error: str | None = None, notice: str | None = None, account: bool = False):
    """The ask-Celerp section of the upload page, swapped in place by every action on it."""
    token = get_token(request)
    sources, _ = await _sources()
    if values is None:
        try:
            last = await api.company_backup_sender(token)
        except APIError:
            last = {}
        values = {"firm_name": last.get("firm_name") or "", "reply_to": last.get("reply_to") or ""}
    operation = values.get("operation_id") or str(uuid.uuid4())
    try:
        rows, list_error = await api.migration_move_requests(token), None
    except APIError as e:
        rows, list_error = [], str(e.detail)
    if account:
        try:
            google = bool((await api.account_methods(token)).get("google"))
        except APIError:
            google = False
        message = account_panel(get_lang(request), google=google, next_action="move-send")
    else:
        message = flash(error) if error else ""

    def field(name: str, label: str, kind: str = "text", maxlength: str = "160") -> FT:
        return Div(Label(t(label), For=f"move-{name}", cls="form-label"),
                   Input(type=kind, id=f"move-{name}", name=name, value=values.get(name, ""),
                         required=True, maxlength=maxlength, cls="form-input"), cls="form-group")

    form = Form(
        Input(type="hidden", name="operation_id", value=operation),
        field("client_name", "migration.export_request_client"),
        field("firm_name", "company_backup.firm_label"),
        field("reply_to", "company_backup.reply_label", "email", "320"),
        P(t("migration.move_request_files_read"), cls="form-hint"),
        Button(t("migration.move_request_send"), type="submit", cls="btn btn--secondary btn--full"),
        id="move-request-form", hx_post=f"{mode.base}/move-requests", hx_target="#move-requests",
        hx_swap="outerHTML", method="post", action=safe_url(f"{mode.base}/move-requests"), cls="auth-form",
    )
    return html_response(Div(
        H3(t("migration.move_requests_title")),
        P(t("migration.move_requests_hint"), cls="form-hint"),
        P(notice, cls="flash flash--success") if notice else "",
        message,
        form,
        flash(list_error) if list_error else _moves_table(mode, rows, {s["key"]: s["display_name"] for s in sources}),
        id="move-requests", cls="export-requests",
    ))


async def _moves(request: Request, mode: WizardMode):
    if (denied := await gate(request, mode)) is not None:
        return denied
    return await _moves_panel(request, mode)


async def _send_move(request: Request, mode: WizardMode):
    """Send the file scanned on this page; the API refuses with what to do when none is
    open, so the button is always there to press."""
    if (denied := await gate(request, mode)) is not None:
        return denied
    form = await request.form()
    values = {k: str(form.get(k, "")).strip() for k in MOVE_REQUEST_FIELDS}
    try:
        await api.migration_send_move_request(
            get_token(request), {**values, "scan_token": request.cookies.get(SCAN_COOKIE) or ""})
    except APIError as e:
        # A retry keeps the same operation, so it continues the same request.
        return await _moves_panel(request, mode, values=values, error=str(e.detail), account=e.status == 428)
    return await _moves_panel(request, mode, values={k: values[k] for k in ("firm_name", "reply_to")},
                              notice=t("migration.move_request_sent_to", email=values["reply_to"]))


async def _withdraw_move(request: Request, mode: WizardMode):
    if (denied := await gate(request, mode)) is not None:
        return denied
    if (request_id := _request_id(request)) is None:
        return await _moves_panel(request, mode, error=t("migration.move_request_not_found"))
    try:
        await api.migration_withdraw_move_request(get_token(request), request_id)
    except APIError as e:
        return await _moves_panel(request, mode, error=str(e.detail))
    return await _moves_panel(request, mode, notice=t("migration.move_request_withdrawn"))


# ---------------------------------------------------------------------------
# Move several companies: several one-file sources in one upload, each continued
# through the steps above on its own
# ---------------------------------------------------------------------------

_SEVERAL_BADGE = {"ready": "badge--open", "gone": "badge--neutral", "unreadable": "badge--danger"}
_FILE_ID = re.compile(r"[A-Za-z0-9-]{1,64}")


def _several_table(mode: WizardMode, rows: list[dict]) -> FT:
    """Each file uploaded, newest first, with its step and what to do next."""
    if not rows:
        return P(t("migration.several_empty"), cls="empty-state")
    rows = sorted(rows, key=lambda r: str(r.get("uploaded_at") or ""), reverse=True)

    def step(row: dict) -> FT:
        if row["state"] == "started":
            status = row.get("run_status") or ""
            return _badge(t(f"migration.status.{status}"), "badge--active")
        return _badge(t(f"migration.several_state.{row['state']}"), _SEVERAL_BADGE.get(row["state"], "badge--neutral"))

    def next_action(row: dict) -> FT:
        if row["state"] == "ready":
            return Form(Button(t("migration.several_continue"), type="submit", cls="btn btn--primary btn--sm"),
                        method="post", action=safe_url(f"{mode.base}/several/{row['id']}/open"))
        if row["state"] == "started":
            return A(t("migration.several_open_run"), href=f"/migrations/{row['run_id']}", cls="auth-link")
        return Span(row.get("error") or t("migration.several_gone"))

    def remove(row: dict) -> FT:
        return Button(t("migration.several_remove"), type="button",
                      hx_post=f"{mode.base}/several/{row['id']}/remove",
                      hx_confirm=t("migration.several_remove_confirm", file=row["file_name"]),
                      hx_target="#several-list", hx_swap="outerHTML", cls="btn btn--danger btn--sm")

    return Div(
        wizard_table(
            Thead(Tr(Th(t("migration.several_file")), Th(t("migration.several_uploaded")), Th(t("th.status")),
                     Th(t("migration.export_request_client")), Th(t("migration.several_next")), Th(t("th.actions")))),
            Tbody(*(Tr(Td(row["file_name"]),
                       Td(format_value(row["uploaded_at"], "date") if row.get("uploaded_at") else EMPTY,
                          cls="cell--date"),
                       Td(step(row)), Td(row.get("company_name") or EMPTY),
                       Td(next_action(row)), Td(remove(row)))
                    for row in rows)),
        ),
        P(t("migration.several_remove_reason"), cls="form-hint"),
    )


async def _several_panel(request: Request, mode: WizardMode, *, error: str | None = None,
                         notice: str | None = None, rows: list[dict] | None = None) -> FT:
    """The list of files, swapped in place by an upload or a remove."""
    list_error = None
    if rows is None:
        try:
            rows = (await api.migration_several(get_token(request)))["items"]
        except APIError as e:
            rows, list_error = [], str(e.detail)
    return Div(
        P(notice, cls="flash flash--success") if notice else "",
        flash(error) if error else "",
        flash(list_error) if list_error else _several_table(mode, rows),
        id="several-list",
    )


async def _several(request: Request, mode: WizardMode, *, error: str | None = None, status_code: int = 200):
    if (denied := await gate(request, mode)) is not None:
        return denied
    sources, sources_error = await _sources()
    # A source Celerp reads by signing in has no file to upload; it is listed with that reason.
    files = [s for s in sources if not s.get("fetched")]
    radios = [Label(Input(type="radio", name="source", value=key, checked=not key), Span(label),
                    cls="migration-source")
              for key, label in [("", t("migration.detect_source"))] + [(s["key"], s["display_name"]) for s in files]]
    signed_in = [P(Strong(s["display_name"]), ": ", t("migration.err_xero_uploaded"), cls="form-hint")
                 for s in sources if s.get("fetched")]
    upload = Form(
        Fieldset(Legend(t("migration.source_label"), cls="form-label"), *radios, *signed_in, cls="form-group",
                 onchange="document.querySelectorAll('[data-export-help]').forEach(p => "
                          "p.hidden = !!event.target.value && p.dataset.exportHelp !== event.target.value)"),
        Div(Label(t("migration.files_label"), For="files", cls="form-label"),
            Input(type="file", id="files", name="files", multiple=True, cls="form-input"),
            P(t("migration.several_files_hint"), cls="form-hint"), cls="form-group"),
        Div(Label(t("migration.prepared_by"), For="prepared_by", cls="form-label"),
            Input(type="text", id="prepared_by", name="prepared_by", cls="form-input"),
            P(t("migration.prepared_by_hint"), cls="form-hint"), cls="form-group"),
        P(t("migration.several_retention"), cls="form-hint"),
        Button(t("migration.several_upload"), type="submit", cls="btn btn--primary btn--full"),
        hx_post=f"{mode.base}/several", hx_encoding="multipart/form-data", hx_target="#several-list",
        hx_swap="outerHTML", hx_on__after_request="if (event.detail.successful) this.files.value=''",
        method="post", action=safe_url(f"{mode.base}/several"), enctype="multipart/form-data", cls="auth-form",
    )
    page = wizard_page(
        request,
        auth_header(t("migration.several_title"), t("migration.several_hint")),
        flash(sources_error) if sources_error else "",
        upload,
        H3(t("migration.several_list_title")),
        await _several_panel(request, mode, error=error),
        back_link(mode.back),
        status_code=status_code, title="migration.several_title",
    )
    return page


async def _upload_several(request: Request, mode: WizardMode):
    if (denied := await gate(request, mode)) is not None:
        return denied
    form = await request.form()
    uploads = [f for f in form.getlist("files") if getattr(f, "filename", "")]
    try:
        body = await api.migration_several_upload(
            get_token(request), [(f.filename, f.file) for f in uploads],
            str(form.get("source", "")).strip() or None, str(form.get("prepared_by", "")).strip())
    except APIError as e:
        return html_response(await _several_panel(request, mode, error=e.detail))
    return html_response(await _several_panel(
        request, mode, rows=body["items"], notice=t("migration.several_added", count=len(uploads))))


def _file_id(request: Request) -> str | None:
    file_id = request.path_params["file_id"]
    return file_id if _FILE_ID.fullmatch(file_id) else None


async def _open_several(request: Request, mode: WizardMode):
    """Continue one file in the one-company wizard, at the step after its upload."""
    if (denied := await gate(request, mode)) is not None:
        return denied
    if (file_id := _file_id(request)) is None:
        return await _several(request, mode, error=t("migration.several_gone"), status_code=404)
    try:
        body = await api.migration_several_open(get_token(request), file_id)
    except APIError as e:
        return await _several(request, mode, error=str(e.detail), status_code=e.status if e.status >= 400 else 502)
    if "run_id" in body:
        return RedirectResponse(f"/migrations/{body['run_id']}", status_code=303)
    resp = RedirectResponse(f"{mode.base}/coverage", status_code=303)
    _set_scan_cookies(resp, body["scan_token"], body.get("prepared_by") or "", mode, request)
    return resp


async def _remove_several(request: Request, mode: WizardMode):
    if (denied := await gate(request, mode)) is not None:
        return denied
    if (file_id := _file_id(request)) is None:
        return html_response(await _several_panel(request, mode, error=t("migration.several_gone")))
    try:
        await api.migration_several_remove(get_token(request), file_id)
    except APIError as e:
        return html_response(await _several_panel(request, mode, error=str(e.detail)))
    return html_response(await _several_panel(request, mode, notice=t("migration.several_removed")))


async def _sample(request: Request, mode: WizardMode):
    if (denied := await gate(request, mode)) is not None:
        return denied
    form = await request.form()
    credentials = _credentials(form) if mode.start_company else None
    try:
        from celerp.importers.sample import SAMPLE_ARTIFACT
    except ImportError:
        return await _source_page(request, mode, error=t("migration.sample_unavailable"))
    try:
        artifact = Path(SAMPLE_ARTIFACT)
        with artifact.open("rb") as fh:
            return await _scan_and_continue(request, mode, [(artifact.name, fh)], None, "",
                                            credentials)
    except OSError:
        return await _source_page(request, mode, error=t("migration.sample_unavailable"))


# ---------------------------------------------------------------------------
# Step 2: coverage and method
# ---------------------------------------------------------------------------

def _coverage_label(coverage_class: str) -> str:
    return t(f"migration.coverage.{coverage_class}")


def _default_mode(scan: dict) -> str:
    if any(row.get("coverage_class") in _BLOCKING_COVERAGE for row in scan.get("coverage", [])):
        return "cutover"
    return "full_history"


def _decisions(scan: dict) -> dict:
    return scan.get("decisions") or {}


def _summary(scan: dict) -> FT:
    period = f"{scan.get('period_start') or '--'} - {scan.get('period_end') or '--'}"
    rows = [
        (t("migration.file"), f"{scan.get('file_name', '')} ({fmt_size(scan.get('size_bytes') or 0)})"),
        (t("label.company_name"), scan.get("company_name") or "--"),
        (t("migration.base_currency"),
         (_decisions(scan).get("mappings") or {}).get(_CURRENCY_QUESTION) or scan.get("base_currency") or "--"),
        (t("migration.period"), period),
        (t("migration.lock_date"), scan.get("lock_date") or "--"),
        (t("migration.currencies"), ", ".join(scan.get("currencies") or []) or "--"),
    ]
    return wizard_table(Tbody(*[Tr(Td(k), Td(v)) for k, v in rows]))


def _coverage_table(scan: dict) -> FT:
    rows = scan.get("coverage") or []
    if not rows:
        return P(t("migration.no_records"), cls="empty-state")
    return wizard_table(
        Thead(Tr(Th(t("migration.record_type")), Th(t("migration.count"), cls="cell--number"),
                 Th(t("migration.outcome")), Th(t("migration.note")))),
        Tbody(*[
            Tr(
                Td(row.get("source_type", "")),
                Td(shown_count(row.get("count")), cls="cell--number"),
                Td(_badge(_coverage_label(row.get("coverage_class", "unclassified")),
                          _COVERAGE_BADGE.get(row.get("coverage_class"), "badge--danger"))),
                Td(row.get("note") or "--"),
            )
            for row in rows
        ]),
    )


def _issues(scan: dict) -> FT:
    blockers = scan.get("blockers") or []
    warnings = scan.get("warnings") or []
    return Div(
        H3(t("migration.blocking_issues")),
        Ul(*[Li(t("migration.blocker_line", type=b.get("source_type", ""), count=shown_count(b.get("count")),
                   reason=b.get("reason", ""))) for b in blockers])
        if blockers else P(t("migration.no_blockers"), cls="form-hint"),
        Div(H3(t("migration.warnings")), Ul(*[Li(w) for w in warnings])) if warnings else "",
    )


def _coverage_page(request: Request, mode: WizardMode, entry: dict, errors: dict | None = None,
                   error: str | None = None):
    scan = entry["scan"]
    decisions = _decisions(scan)
    errors = errors or {}
    chosen = decisions.get("mode") or _default_mode(scan)
    method = Fieldset(
        Legend(t("migration.method"), cls="form-label"),
        Label(Input(type="radio", name="mode", value="full_history", checked=chosen == "full_history"),
              Span(t("migration.full_history")), cls="migration-source"),
        Label(Input(type="radio", name="mode", value="cutover", checked=chosen == "cutover"),
              Span(t("migration.cutover")), cls="migration-source"),
        P(t("migration.cutover_explanation"), cls="form-hint"),
        field_error(errors, "mode"),
        cls="form-group",
    )
    cutover = Div(
        Label(t("migration.cutover_date"), For="cutover_date", cls="form-label"),
        Input(type="date", id="cutover_date", name="cutover_date", value=decisions.get("cutover_date") or "",
              cls="form-input"),
        field_error(errors, "cutover_date"),
        cls="form-group cutover-date",
    )
    return wizard_page(
        request,
        _steps(2),
        auth_header(t("migration.coverage_title"), t("migration.coverage_subtitle")),
        flash(error) if error else "",
        _summary(scan),
        _coverage_table(scan),
        P(t("migration.xero_attachments_later"), cls="form-hint") if scan.get("source_system") == "xero" else "",
        _issues(scan),
        Form(
            Input(type="hidden", name="step", value="coverage"),
            method, cutover,
            field_error(errors, "mappings"),
            field_error(errors, "prepared_by"),
            Button(t("btn.continue"), type="submit", cls="btn btn--primary btn--full"),
            method="post", action=safe_url(f"{mode.base}/decisions"), cls="auth-form",
        ),
        back_link(mode.base),
    )


async def _coverage(request: Request, mode: WizardMode):
    if (denied := await gate(request, mode)) is not None:
        return denied
    token, entry = await _current_scan(request, mode)
    if token is None:
        return entry
    return _coverage_page(request, mode, entry)


# ---------------------------------------------------------------------------
# Step 3: mapping
# ---------------------------------------------------------------------------

# The scan's question key for the currency the books are kept in.
_CURRENCY_QUESTION = "currency"


def _mapping_control(question: dict, value: str) -> FT:
    name = f"mapping__{question['key']}"
    # The currency question names each code, so typing "Baht" finds THB.
    label = currency_label if question["key"] == _CURRENCY_QUESTION else str
    options = [(o, label(o)) for o in question.get("options") or []]
    if len(options) > _SEARCHABLE_OVER:
        return searchable_select(name, options, value=value, aria_label=question.get("label", ""))
    return Select(*[Option(text, value=o, selected=o == value) for o, text in options], name=name,
                  aria_label=question.get("label", ""), cls="form-input")


def _mapping_page(request: Request, mode: WizardMode, entry: dict, errors: dict | None = None,
                  error: str | None = None):
    scan = entry["scan"]
    current = _decisions(scan).get("mappings") or {}
    errors = errors or {}
    questions = scan.get("questions") or []
    # A backup that holds several companies asks which one to import: a choice from the
    # file, so it stands above the table of where items go in Celerp.
    company = next((q for q in questions if q["key"] == COMPANY_QUESTION), None)
    rows = [q for q in questions if q is not company]
    # One question reads as a field of the form; a table pays off only when there are several.
    single = [q for q in (company, *(rows if len(rows) == 1 else ())) if q]

    def control(q: dict) -> FT:
        return _mapping_control(q, current.get(q["key"], q.get("suggested") or ""))

    header = auth_header(t("migration.mapping_title"), t("migration.mapping_subtitle")) if rows else \
        auth_header(t("migration.company_choice_title"), t("migration.company_choice_subtitle"))
    return wizard_page(
        request,
        _steps(3),
        header,
        flash(error) if error else "",
        Form(
            Input(type="hidden", name="step", value="mapping"),
            *(Div(Label(q.get("label", ""), cls="form-label"), control(q), field_error(errors, q["key"]),
                  cls="form-group") for q in single),
            wizard_table(
                Thead(Tr(Th(t("migration.source_item")), Th(t("migration.celerp_item")))),
                Tbody(*[
                    Tr(
                        Td(q.get("label", ""), Br(), Span(q.get("source_type", ""), cls="form-hint")),
                        Td(control(q), field_error(errors, q["key"])),
                    )
                    for q in rows
                ]),
            ) if len(rows) > 1 else "",
            field_error(errors, "mappings"),
            Button(t("btn.continue"), type="submit", cls="btn btn--primary btn--full mt-md"),
            method="post", action=safe_url(f"{mode.base}/decisions"), cls="auth-form",
        ),
        back_link(f"{mode.base}/coverage"),
    )


async def _mapping(request: Request, mode: WizardMode):
    if (denied := await gate(request, mode)) is not None:
        return denied
    token, entry = await _current_scan(request, mode)
    if token is None:
        return entry
    if not entry["scan"].get("questions"):
        return RedirectResponse(f"{mode.base}/review", status_code=303)
    return _mapping_page(request, mode, entry)


async def _save_decisions(request: Request, mode: WizardMode):
    if (denied := await gate(request, mode)) is not None:
        return denied
    token, entry = await _current_scan(request, mode)
    if token is None:
        return entry
    form = await request.form()
    scan = entry["scan"]
    saved = _decisions(scan)
    step = "mapping" if form.get("step") == "mapping" else "coverage"
    # Only answers the person submitted count: the mapping page preselects a suggestion, the coverage
    # step answers nothing.
    mappings = {**(saved.get("mappings") or {}), **{
        key[len("mapping__"):]: str(value) for key, value in form.multi_items() if key.startswith("mapping__")
    }}
    decisions = {
        "mode": str(form.get("mode") or saved.get("mode") or _default_mode(scan)),
        "cutover_date": str(form.get("cutover_date") or saved.get("cutover_date") or "") or None,
        "mappings": mappings,
        "prepared_by": entry.get("prepared_by") or None,
    }
    render = _mapping_page if step == "mapping" else _coverage_page
    try:
        new_scan = await api.migration_save_decisions(api_token(request, mode), token, decisions,
                                                      group=mode.api_group)
    except APIError as e:
        if e.status == 410:
            return _expired(request, mode, str(e.detail))
        if errors := field_errors(e):
            # A refused answer to a scan question belongs on Mapping, where the question is asked.
            if errors.keys() & {q["key"] for q in scan.get("questions") or []}:
                render = _mapping_page
            return render(request, mode, entry, errors=errors)
        return render(request, mode, entry, error=str(e.detail))
    if step == "coverage" and new_scan.get("questions"):
        return RedirectResponse(f"{mode.base}/mapping", status_code=303)
    # An answer the others depend on (the books' currency, the company) can open new questions:
    # they are asked here, before the review.
    answered = _decisions(new_scan).get("mappings") or {}
    if missing := {q["key"]: t("migration.err_answer_missing", question=q.get("label", ""))
                   for q in new_scan.get("questions") or [] if q["key"] not in answered}:
        return _mapping_page(request, mode, {**entry, "scan": new_scan}, errors=missing)
    return RedirectResponse(f"{mode.base}/review", status_code=303)


# ---------------------------------------------------------------------------
# Step 4: review and start
# ---------------------------------------------------------------------------

# The first owner's account fields: form name, label key, input type.
_ACCOUNT_FIELDS = (
    ("name", "label.your_name", "text"),
    ("email", "label.email", "email"),
    ("password", "label.password", "password"),
    ("confirm_password", "label.confirm_password", "password"),
)


def account_fields(values: dict) -> list:
    return [
        Div(
            Label(t(label), For=name, cls="form-label"),
            Input(type=kind, id=name, name=name, cls="form-input",
                  value=values.get(name, "") if kind != "password" else None),
            cls="form-group",
        )
        for name, label, kind in _ACCOUNT_FIELDS
    ]


async def _review_page(request: Request, mode: WizardMode, entry: dict, *, values: dict | None = None,
                       error: str | None = None, errors: dict | None = None):
    scan = entry["scan"]
    decisions = _decisions(scan)
    values = values or {}
    errors = errors or {}
    method = t("migration.cutover") if decisions.get("mode") == "cutover" else t("migration.full_history")
    if decisions.get("mode") == "cutover":
        method = f"{method} ({decisions.get('cutover_date') or '--'})"
    rows = [
        (t("migration.method"), method),
        (t("migration.prepared_by"), entry.get("prepared_by") or "--"),
    ]
    back = f"{mode.base}/mapping" if scan.get("questions") else f"{mode.base}/coverage"
    return wizard_page(
        request,
        _steps(4),
        auth_header(t("migration.review_title"), t("migration.review_subtitle")),
        flash(error) if error else "",
        _summary(scan),
        wizard_table(Tbody(*[Tr(Td(k), Td(v)) for k, v in rows])),
        H3(t("migration.records")),
        _coverage_table(scan),
        _issues(scan),
        P(t("migration.expected_reconciliation"), cls="form-hint"),
        Form(
            Div(
                Label(t("label.company_name"), For="company_name", cls="form-label"),
                Input(type="text", id="company_name", name="company_name", cls="form-input",
                      value=values.get("company_name", scan.get("company_name") or "")),
                field_error(errors, "company_name"),
                cls="form-group",
            ),
            *(account_fields(values) if mode.bootstrap else []),
            *(sign_in_fields(values.get("email") or request.cookies.get(EMAIL_COOKIE, ""))
              if mode.start_company else []),
            browser_timezone_field(),
            Button(t("migration.create_and_migrate"), type="submit", cls="btn btn--primary btn--full"),
            method="post", action=safe_url(f"{mode.base}/start"), cls="auth-form",
        ),
        company_choice_script(),
        back_link(back),
    )


async def _review(request: Request, mode: WizardMode):
    if (denied := await gate(request, mode)) is not None:
        return denied
    token, entry = await _current_scan(request, mode)
    if token is None:
        return entry
    if not entry["scan"].get("decisions"):
        return RedirectResponse(f"{mode.base}/coverage", status_code=303)
    return await _review_page(request, mode, entry)


def account_error(values: dict) -> str | None:
    """The first owner's account fields, checked before the API is called."""
    from celerp.services.auth import MIN_PASSWORD_LENGTH
    missing = next((label for name, label, _ in _ACCOUNT_FIELDS if not values.get(name)), None)
    if missing is not None:
        return t("settings.field_required", field=t(missing))
    if values["password"] != values.get("confirm_password"):
        return t("settings.passwords_do_not_match")
    if len(values["password"]) < MIN_PASSWORD_LENGTH:
        return t("settings.password_min_length")
    return None


async def _start(request: Request, mode: WizardMode):
    if (denied := await gate(request, mode)) is not None:
        return denied
    # The scan is read only to show the review page again: a repeated start whose first
    # response was lost finds its scan already claimed, and the API returns that run.
    token = request.cookies.get(SCAN_COOKIE)
    if not token:
        return _expired(request, mode)
    form = await request.form()
    values = {k: str(form.get(k, "")).strip() for k in ("company_name", "name", "email")}
    values["password"] = str(form.get("password", ""))
    values["confirm_password"] = str(form.get("confirm_password", ""))
    timezone = setup_timezone(str(form.get("timezone", "")))

    async def review(**feedback):
        scan_token, entry = await _current_scan(request, mode)
        if scan_token is None:
            return entry
        return await _review_page(request, mode, entry, values=values, **feedback)

    if not values["company_name"]:
        return await review(error=t("settings.field_required", field=t("label.company_name")))
    try:
        if mode.bootstrap:
            if (problem := account_error(values)) is not None:
                return await review(error=problem)
            started = await api.migration_bootstrap_start(
                token, values["company_name"], timezone, values["name"], values["email"], values["password"],
                setup_code=setup_code(request))
        elif mode.start_company:
            if not (values["email"] and values["password"]):
                return await review(error=t("auth.email_password_required"))
            started = await api.migration_start_company_start(values["email"], values["password"], token,
                                                               values["company_name"], timezone)
        else:
            started = await api.migration_start_from_scan(get_token(request), token, values["company_name"],
                                                          timezone)
    except APIError as e:
        if e.status == 410:
            return _expired(request, mode, str(e.detail))
        if errors := field_errors(e):
            return await review(errors=errors)
        return await review(error=str(e.detail))
    dest = f"/migrations/{started['run_id']}"
    if api_token(request, mode) is None:
        # The first owner, or a login with no company, has no working session yet. A
        # company-mode start keeps the current session: the new company is opened only
        # after the migration finishes.
        resp = await finish_sign_in(request, started["access_token"], started["refresh_token"], dest, 303)
    else:
        resp = RedirectResponse(dest, status_code=303)
    _clear_scan_cookie(resp, mode, request)
    return resp


# ---------------------------------------------------------------------------
# Run pages
# ---------------------------------------------------------------------------

def _run_error_page(request: Request, message: str):
    return wizard_page(request, auth_header(t("migration.title")), flash(message), back_link("/"))


def _phase_label(phase: dict) -> str:
    key = phase.get("phase", "")
    return t(f"migration.phase.{key}") if key in _PHASES else phase.get("label", key)


def _run_actions(run: dict) -> FT:
    run_id = run["id"]
    status = run.get("status")
    buttons = []
    if status == "running":  # a run that is reconciling cannot be cancelled
        buttons.append(Form(Button(t("migration.pause"), type="submit", cls="btn btn--secondary"),
                            method="post", action=f"/migrations/{run_id}/cancel"))
    if status == "interrupted":
        buttons.append(Form(Button(t("migration.interrupted_resume"), type="submit", cls="btn btn--primary"),
                            method="post", action=f"/migrations/{run_id}/start"))
    elif status in _RESUMABLE_STATUSES:
        buttons.append(Form(Button(t("migration.resume"), type="submit", cls="btn btn--primary"),
                            method="post", action=f"/migrations/{run_id}/start"))
    elif status == "ready" and not run.get("preparing"):
        buttons.append(Form(Button(t("migration.start"), type="submit", cls="btn btn--primary"),
                            method="post", action=f"/migrations/{run_id}/start"))
    if status == "ready_to_finalize":
        buttons.append(A(t("migration.check_results"), href=f"/migrations/{run_id}/verify", cls="btn btn--primary"))
    if status == "completed":
        buttons.append(A(t("btn.continue"), href=f"/migrations/{run_id}/complete", cls="btn btn--primary"))
    else:
        buttons.append(A(t("migration.discard"), href=f"/migrations/{run_id}/discard",
                         cls="btn btn--outline btn--danger"))
    return Div(*buttons, cls="form-actions")


def _error_block(error: dict | None) -> FT | str:
    """A failed run's message, and the records it names when there are any."""
    if not error:
        return ""
    missing = error.get("missing") or []
    records = ", ".join(str(m) for m in missing) if isinstance(missing, list) else str(missing)
    return Div(P(error["message"]),
               P(t("migration.error_records", records=records), cls="form-hint") if records else "",
               cls="flash flash--error")


def _status_label(run: dict) -> str:
    return t("migration.status.preparing" if run.get("preparing") else f"migration.status.{run.get('status', '')}")


def _progress_fragment(run: dict) -> FT:
    status = run.get("status", "")
    phases = run.get("phases") or []
    active = status in _ACTIVE_STATUSES or run.get("preparing")
    polling = {"hx_get": f"/migrations/{run['id']}", "hx_trigger": "every 2s", "hx_swap": "outerHTML"} \
        if active else {}
    if run.get("preparing"):
        # Preparing ends in the restart the notice below announces (or asks the owner
        # to perform when nothing can restart Celerp). Polls that fail
        # while the servers are down must not raise the shell's error alert: this
        # page has no in-page error box, and a native alert freezes the window so
        # it cannot follow the restart to the new servers.
        polling["data-quiet-error"] = "1"
    return Div(
        # While preparing, the notice below already says the user can leave.
        P(t("migration.progress_subtitle"), cls="form-hint") if active and not run.get("preparing") else "",
        P(_badge(_status_label(run), _PHASE_BADGE.get(
            {"completed": "done", "failed": "failed", "running": "running"}.get(status, ""), "badge--inactive"))),
        wizard_table(
            Thead(Tr(Th(t("migration.phase")), Th(t("label.status")),
                     Th(t("migration.created"), cls="cell--number"),
                     Th(t("migration.skipped"), cls="cell--number"),
                     Th(t("migration.errors"), cls="cell--number"))),
            Tbody(*[
                Tr(
                    Td(_phase_label(p)),
                    Td(_badge(t(f"migration.phase_status.{p.get('status', 'pending')}"),
                              _PHASE_BADGE.get(p.get("status"), "badge--inactive"))),
                    Td(str(p.get("created", 0) or 0), cls="cell--number"),
                    Td(str(p.get("skipped", 0) or 0), cls="cell--number"),
                    Td(str(p.get("errors", 0) or 0), cls="cell--number"),
                )
                for p in phases
            ]),
        ),
        P(t("migration.restart_by_hand" if run.get("restart_by_hand") else "migration.preparing_notice"),
          cls="form-hint") if run.get("preparing") else "",
        _error_block(run.get("error")),
        _run_actions(run),
        id="migration-progress",
        **polling,
    )


def _reconnecting_fragment(run_id: str) -> FT:
    """The polled block while the API does not answer, as during the restart a run's
    preparing ends in. It says so and keeps polling; its own failed polls stay quiet."""
    return Div(P(t("migration.reconnecting"), cls="form-hint"), id="migration-progress",
               hx_get=f"/migrations/{run_id}", hx_trigger="every 2s", hx_swap="outerHTML",
               **{"data-quiet-error": "1"})


async def _load_run(request: Request, run_id: str):
    try:
        return await api.get_migration_run(get_token(request), run_id), None
    except APIError as e:
        return None, _run_error_page(request, str(e.detail))


def _open_runs_banner(runs: list[dict], current_url: str) -> FT | str:
    """One line per move still in progress, each leading to its run page. The run
    page the user is already on is left out."""
    shown = urlsplit(current_url).path.rstrip("/")
    lines = [P(t("migration.open_runs_banner", company=run["company_name"], status=_status_label(run)), " ",
               A(t("migration.open_runs_link"), href=f"/migrations/{run['id']}"))
             for run in runs if not shown.startswith(f"/migrations/{run['id']}")]
    return Div(*lines, id="open-migrations", cls="info-banner", style="flex-direction:column") if lines else ""


def _progress_page(request: Request, run: dict, error: str | None = None):
    # A refusal sits outside the polled block so the next poll does not drop it.
    return wizard_page(
        request,
        _steps(5),
        auth_header(t("migration.progress_title", company=run.get("company_name", ""))),
        flash(error) if error else "",
        _progress_fragment(run),
        P(t("migration.retention" if run.get("status") == "ready" and not run.get("preparing")
            else "migration.retention_started"),
          cls="form-hint"),
    )


def migrations_routes(app) -> None:
    """Register the wizard for every mode and the run pages."""

    for mode in (BOOTSTRAP, COMPANY, START_COMPANY):
        _register_wizard(app, mode)
    app.post(SETUP_CODE_STEP)(_setup_code_submit)

    @app.get("/migrations/open-banner")
    async def migration_open_banner(request: Request):
        try:
            runs = await api.open_migration_runs(get_token(request))
        except APIError:
            return ""
        return _open_runs_banner(runs, request.headers.get("HX-Current-URL", ""))

    @app.get("/migrations/{run_id}")
    async def migration_progress(request: Request, run_id: str):
        if not request.headers.get("HX-Request"):
            run, failure = await _load_run(request, run_id)
            return failure if failure is not None else _progress_page(request, run)
        try:
            return _progress_fragment(await api.get_migration_run(get_token(request), run_id))
        except APIError as e:
            # A poll swaps its answer into the block, so it never gets the full error page.
            if e.status in (503, 504):
                return _reconnecting_fragment(run_id)
            return html_response((), headers={"HX-Refresh": "true"})

    async def _action(request: Request, run_id: str, action: str):
        token = get_token(request)
        try:
            return await api.migration_run_action(token, run_id, action), None
        except APIError as e:
            return None, str(e.detail)

    def _run_step(action: str):
        async def route(request: Request, run_id: str):
            _, error = await _action(request, run_id, action)
            if error is None:
                return RedirectResponse(f"/migrations/{run_id}", status_code=303)
            run, failure = await _load_run(request, run_id)
            return failure if failure is not None else _progress_page(request, run, error)
        route.__name__ = f"migration_{action}"
        return route

    for action in ("start", "cancel"):
        app.post(f"/migrations/{{run_id}}/{action}")(_run_step(action))

    @app.post("/migrations/{run_id}/finalize")
    async def migration_finalize(request: Request, run_id: str):
        token = get_token(request)
        form = await request.form()
        chosen = {k.removeprefix(_ROLE_FIELD): str(v) for k, v in form.items()
                  if k.startswith(_ROLE_FIELD) and v}
        try:
            proposals = {row["role"]: row["proposal"]
                         for row in (await api.migration_posting_accounts(token, run_id)).get("roles") or []}
            await api.migration_finalize(token, run_id, {
                "roles": {role: code for role, code in chosen.items() if code != NEW_ACCOUNT},
                "add_accounts": [{**proposals[role], "role": role} for role, code in chosen.items()
                                 if code == NEW_ACCOUNT and role in proposals],
                "reviewed_differences": form.get("reviewed_differences") == "true",
            })
        except APIError as e:
            run, failure = await _load_run(request, run_id)
            if failure is None and run.get("status") != "ready_to_finalize":
                return _progress_page(request, run, str(e.detail))  # already on its way
            return await _verify_page(request, run_id, str(e.detail), chosen)
        return RedirectResponse(f"/migrations/{run_id}/complete", status_code=303)

    @app.get("/migrations/{run_id}/verify")
    async def migration_verify(request: Request, run_id: str):
        return await _verify_page(request, run_id)

    @app.get("/migrations/{run_id}/pack")
    async def migration_pack(request: Request, run_id: str):
        try:
            chunks, headers = await api.migration_pack(get_token(request), run_id)
        except APIError as e:
            return await _verify_page(request, run_id, str(e.detail))
        return ClosingStreamingResponse(chunks, media_type=headers.get("content-type", "text/csv"),
                                        headers={k.title(): v for k, v in headers.items() if k != "content-type"})

    @app.get("/migrations/{run_id}/complete")
    async def migration_complete(request: Request, run_id: str):
        run, failure = await _load_run(request, run_id)
        if failure is not None:
            return failure
        if run.get("status") != "completed":
            return RedirectResponse(f"/migrations/{run_id}", status_code=303)
        return await _complete_page(request, run)

    @app.get("/migrations/{run_id}/xero-attachments")
    async def migration_xero_attachments(request: Request, run_id: str):
        # The panel is a fragment of the run's pages; opened on its own it goes to the run.
        if not request.headers.get("HX-Request"):
            return RedirectResponse(f"/migrations/{run_id}", status_code=303)
        return await _xero_attachments(request, run_id)

    @app.post("/migrations/{run_id}/xero-attachments")
    async def migration_xero_attachments_start(request: Request, run_id: str):
        return await _xero_attachments(request, run_id, "start")

    @app.post("/migrations/{run_id}/xero-attachments/confirm")
    async def migration_xero_attachments_confirm(request: Request, run_id: str):
        return await _xero_attachments(request, run_id, "confirm")

    @app.post("/migrations/{run_id}/xero-attachments/stop")
    async def migration_xero_attachments_stop(request: Request, run_id: str):
        return await _xero_attachments(request, run_id, "stop")

    @app.post("/migrations/templates/{source}/forget")
    async def migration_forget_answers(request: Request, source: str):
        return await _forget_answers(request, source)

    @app.get("/migrations/{run_id}/discard")
    async def migration_discard_confirm(request: Request, run_id: str):
        run, failure = await _load_run(request, run_id)
        if failure is not None:
            return failure
        return _discard_page(request, run)

    @app.post("/migrations/{run_id}/discard")
    async def migration_discard(request: Request, run_id: str):
        run, failure = await _load_run(request, run_id)
        if failure is not None:
            return failure
        result, error = await _action(request, run_id, "discard")
        if error is not None:
            return _discard_page(request, run, error)
        target = result.get("redirect") or "/"
        resp = RedirectResponse(target, status_code=303)
        if request.headers.get("HX-Request"):
            # The next page is another company's; the notice says which migration went.
            resp = Response(status_code=204, headers={"HX-Redirect": target, **toast_header(
                t("migration.discarded", company=run.get("company_name", "")), persist=True)})
        if target in ("/setup", START_COMPANY.back):
            # The login has no company left, so its session has nothing to open.
            clear_session_cookies(resp, request)
        return resp


def _register_wizard(app, mode: WizardMode) -> None:
    steps = (
        ("get", "", _choose_source), ("post", "/scan", _upload), ("post", "/sample", _sample),
        ("get", "/coverage", _coverage), ("get", "/mapping", _mapping),
        ("post", "/decisions", _save_decisions), ("get", "/review", _review), ("post", "/start", _start),
    )
    if mode is COMPANY:
        steps += (("get", "/requests", _requests), ("post", "/requests", _send_request),
                  ("post", "/requests/{request_id}/add", _add_request_files),
                  ("post", "/requests/{request_id}/revoke", _revoke_request),
                  ("get", "/move-requests", _moves), ("post", "/move-requests", _send_move),
                  ("post", "/move-requests/{request_id}/withdraw", _withdraw_move),
                  ("get", "/several", _several), ("post", "/several", _upload_several),
                  ("post", "/several/{file_id}/open", _open_several),
                  ("post", "/several/{file_id}/remove", _remove_several))
    if not mode.bootstrap:
        # Before setup no user exists to own a Xero read; the source page says so.
        steps += (("get", "/xero", _xero_snapshot_page), ("post", "/xero", _xero_snapshot_start),
                  ("get", "/xero/{fetch_id}", _xero_snapshot_view), ("post", "/xero/{fetch_id}", _xero_snapshot_view),
                  ("post", "/xero/{fetch_id}/confirm", _xero_snapshot_confirm),
                  ("post", "/xero/{fetch_id}/stop", _xero_snapshot_stop))
    for method, suffix, handler in steps:
        getattr(app, method)(f"{mode.base}{suffix}")(bind(handler, mode, "migrate"))
    sender = bind(gate, mode, "migrate")
    for suffix in ("/scan", "/check"):
        upload_sender(f"{mode.base}{suffix}", setup_code_first(sender, mode.base) if mode.bootstrap else sender)
    if mode is COMPANY:
        upload_sender(f"{mode.base}/several", sender)


def bind(handler, mode: WizardMode, prefix: str):
    """A route calling ``handler`` in ``mode``, named ``<prefix>_<mode><handler>``."""
    async def route(request: Request):
        return await handler(request, mode)
    route.__name__ = f"{prefix}_{mode.key}{handler.__name__}"
    return route


# ---------------------------------------------------------------------------
# Verify, complete, discard
# ---------------------------------------------------------------------------

# Document states and settlement kinds a check can be keyed by, as the app already names them.
_DOC_STATUS_KEYS = {"paid": "label.paid", "awaiting_payment": "status.awaiting_payment"}
_SETTLEMENT_KEYS = {"receipt": "settings.doc_type_receipt", "payment": "acct.soa_kind_payment"}


def _check_subject(row: dict) -> str:
    """What a check is about: the source's own name for an account, contact or item, or the
    app's name for a document type, state or settlement kind. A record key without a name
    is never shown: it is an identifier, kept for the technical pack."""
    check, key = row.get("check", ""), row.get("key") or ""
    if row.get("label"):
        return row["label"]
    if check == HISTORY_CHECK:
        return t(key)
    if check == "document_status":
        doc_type, _, status = key.partition(":")
        state = _DOC_STATUS_KEYS.get(status)
        return f"{doc_type_label(doc_type)}: {t(state) if state else display_enum(status)}"
    if check == "settlement_allocation":
        kind = _SETTLEMENT_KEYS.get(key)
        return t(kind) if kind else display_enum(key)
    if check in ("document_count", "document_total") and key:
        doc_type = doc_type_label(key)
        return f"{doc_type} ({row['currency']})" if check == "document_count" and row.get("currency") else doc_type
    return ""


def _check_label(row: dict) -> str:
    label = t(f"migration.check.{row.get('check', '')}")
    subject = _check_subject(row)
    return f"{label}: {subject}" if subject else label


def _figure(row: dict, column: str) -> str:
    """One figure of a check as the app shows figures: money at its currency's decimals, a
    count or quantity as a plain number, and a credit-side balance shown as the amount it is."""
    from celerp.importers.schema import COUNTED_MEASURES

    try:
        value = to_decimal(row.get(column))
    except (InvalidOperation, ValueError):
        return EMPTY
    if not value.is_finite():
        return EMPTY
    if row.get("credit_normal"):
        value = -value + 0
    money = row.get("currency") and row.get("check") not in COUNTED_MEASURES
    return fmt_money(value, row["currency"]) if money else fmt_qty(value)


_ROLE_FIELD = "role."
POSTING_SECTION = "posting-accounts"


def _picked(row: dict, chosen: dict[str, str]) -> str:
    """What a role's picker shows chosen: the user's own choice, else the answer from the
    previous client (an added account as the account to add), else the source's single
    control. An account proposed from the chart's names is never chosen for the user: a name
    cannot authorize where entries post, so it is shown beside the picker instead."""
    previous = row.get("previous")
    return (chosen.get(row["role"]) or (previous and (NEW_ACCOUNT if previous["add"] else previous["code"]))
            or row["preselect"] or "")


def _suggestion(row: dict, chosen: dict[str, str]) -> FT | str:
    """The account the chart's names propose for a role whose picker starts empty."""
    code = row.get("suggested")
    account = next((c for c in row["candidates"] if c["code"] == code), None) if code else None
    if account is None or _picked(row, chosen):
        return ""
    return P(t("posting.suggested", account=account_label(account)), cls="form-hint")


def _posting_accounts(roles: list[dict], chosen: dict[str, str]) -> FT:
    """The posting accounts finishing needs: each already set one shown, each other one
    picked from the chart or added as proposed, an answer from the previous client marked."""
    rows = [row for row in roles if row["required"] or row["current"]]
    if not rows:
        return ""
    return Div(
        H3(t("posting.section_title")),
        P(t("posting.section_hint"), cls="form-hint"),
        wizard_table(
            Thead(Tr(Th(t("posting.col_role")), Th(t("posting.col_account")))),
            Tbody(*[
                Tr(Td(role_label(row["role"], row["label"])),
                   Td((account_label(row["current_account"]) or row["current"]) if row["current"] else (
                       account_picker(f"{_ROLE_FIELD}{row['role']}", row["candidates"], value=_picked(row, chosen),
                                      proposal=row["proposal"], aria_label=role_label(row["role"], row["label"])),
                       _suggestion(row, chosen),
                       P(t("sync_accounts.from_previous"), cls="form-hint") if row.get("previous") else "")))
                for row in rows
            ]),
            cls="data-table posting-choices",
        ),
        id=POSTING_SECTION,
        cls="mt-md",
    )


async def _verify_page(request: Request, run_id: str, error: str | None = None,
                       chosen: dict[str, str] | None = None):
    token = get_token(request)
    try:
        recon = await api.migration_reconciliation(token, run_id)
        run = await api.get_migration_run(token, run_id)
        roles = (await api.migration_posting_accounts(token, run_id)).get("roles") or []
    except APIError as e:
        if e.status != 409:
            return _run_error_page(request, str(e.detail))
        return wizard_page(request, _steps(6), auth_header(t("migration.verify_title")), flash(error) if error else "",
                     P(str(e.detail), cls="form-hint"), back_link(f"/migrations/{run_id}"))
    rows = recon.get("rows") or []
    failures = any(row.get("result") == "fail" for row in rows)
    incomplete = _history_incomplete(rows)
    lock_date = run.get("lock_date")
    source = run.get("source_system") or ""
    if failures:
        sources, _ = await _sources()
        source = next((s["display_name"] for s in sources if s["key"] == source), source)
    return wizard_page(
        request,
        _steps(6),
        auth_header(t("migration.verify_title"), t("migration.verify_subtitle")),
        flash(error) if error else "",
        P(A(t("posting.go_to_section"), href=f"#{POSTING_SECTION}", cls="auth-link"))
        if error and any(row["required"] and not row["current"] for row in roles) else "",
        wizard_table(
            Thead(Tr(Th(t("migration.col_check")), Th(t("migration.col_source"), cls="cell--number"),
                     Th(t("migration.col_celerp"), cls="cell--number"),
                     Th(t("migration.col_difference"), cls="cell--number"),
                     Th(t("migration.col_result")))),
            Tbody(*[
                Tr(
                    Td(_check_label(row)),
                    Td(_figure(row, "source"), cls="cell--number"),
                    Td(_figure(row, "celerp"), cls="cell--number"),
                    Td(_figure(row, "difference"), cls="cell--number"),
                    Td(_badge(t(f"migration.result.{row.get('result', 'n-a').replace('-', '_')}"),
                              _RESULT_BADGE.get(row.get("result"), "badge--inactive"))),
                )
                for row in rows
            ]),
        ) if rows else P(t("migration.no_checks"), cls="form-hint"),
        P(t("migration.lock_date_notice", date=lock_date), cls="form-hint") if lock_date else "",
        Div(
            H3(t("migration.differences_title")),
            P(t("migration.differences_hint"), cls="form-hint"),
            P(t("migration.history_incomplete_hint")) if incomplete else "",
            P(t("migration.differences_fix_later")),
            P(t("migration.differences_fix_source", source=source)),
            Form(Button(t("migration.check_again"), type="submit", cls="btn btn--secondary"),
                 method="post", action=f"/migrations/{run_id}/start"),
            P(t("migration.finish_cannot_undo"), cls="form-hint mt-md"),
            cls="mt-md",
        ) if failures else "",
        Form(_posting_accounts(roles, chosen or {}),
             Label(
                 Input(type="checkbox", name="reviewed_differences", value="true"),
                 t("migration.review_incomplete_history" if incomplete else "migration.review_differences"),
                 cls="form-label mt-md",
             ) if failures else "",
             Button(t("migration.finish"), type="submit", cls="btn btn--primary btn--full mt-md"),
             method="post", action=f"/migrations/{run_id}/finalize", cls="auth-form mt-md"),
        _xero_attachments_slot(run),
        P(A(t("migration.download_pack"), href=f"/migrations/{run_id}/pack", cls="auth-link")),
        A(t("migration.discard"), href=f"/migrations/{run_id}/discard", cls="btn btn--outline btn--danger mt-lg"),
        back_link(f"/migrations/{run_id}"),
    )


def _history_incomplete(rows: list[dict] | None) -> bool:
    """Whether part of the source could not be read, so the history moved is incomplete."""
    return any(row.get("check") == HISTORY_CHECK for row in rows or [])


async def _complete_page(request: Request, run: dict):
    run_id = run["id"]
    pack = P(A(t("migration.download_pack"), href=f"/migrations/{run_id}/pack", cls="auth-link"))
    open_href = f"/switch-company/{run['company_id']}"
    open_company = A(t("migration.open_company"), href=open_href, cls="btn btn--primary btn--full")
    if run.get("is_sample"):
        return wizard_page(
            request,
            auth_header(t("migration.sample_done_title"), t("migration.sample_done_body")),
            pack,
            A(t("migration.move_first_company"), href=safe_url(COMPANY.base), cls="btn btn--primary btn--full"),
            A(t("migration.open_sample"), href=open_href, cls="btn btn--secondary btn--full mt-sm"),
        )
    unchecked = ""
    try:
        recon = await api.migration_reconciliation(get_token(request), run_id)
    except APIError:
        recon = {}
        unchecked = P(t("migration.done_checks_unchecked"), cls="flash flash--warning")
    totals = [row for row in recon.get("rows") or [] if row.get("check") in _TOTAL_CHECKS]

    def option(label: str, href: str, hint: str = ""):
        return Div(A(label, href=safe_url(href), cls="btn btn--secondary btn--full"),
                   P(hint, cls="form-hint") if hint else "", cls="mt-sm")

    return wizard_page(
        request,
        auth_header(t("migration.success_title"), run.get("company_name", "")),
        wizard_table(
            Thead(Tr(Th(t("migration.col_check")), Th(t("migration.col_celerp"), cls="cell--number"))),
            Tbody(*[Tr(Td(_check_label(row)), Td(_figure(row, "celerp"), cls="cell--number"))
                    for row in totals]),
        ) if totals else "",
        P(t("migration.history_incomplete_done"), cls="form-hint") if _history_incomplete(recon.get("rows")) else "",
        unchecked,
        _xero_attachments_slot(run),
        await _saved_answers(run),
        pack,
        open_company,
        option(t("migration.correcting_entry"), f"{open_href}?next=/accounting/journal/new")
        if recon.get("reviewed_differences") else "",
        option(t("company_backup.send_title"), f"{open_href}?next=/settings/company-handoff",
               t("migration.send_copy_hint")),
        option(t("migration.invite_client"), f"{open_href}?next=/settings/users/new",
               t("migration.invite_client_hint")),
        option(t("migration.move_another"), f"{COMPANY.base}?from_run={run_id}"),
        P(A(t("company_backup.download"), href=f"/company-backup/download?from_run={run_id}",
            cls="auth-link"), cls="mt-md"),
    )


_XERO_LIVE = ("signing_in", "fetching", "waiting")


async def _source_name(source: str) -> str:
    sources, _ = await _sources()
    return next((s["display_name"] for s in sources if s["key"] == source), source)


async def _saved_answers(run: dict) -> FT | str:
    """Tells the user the posting accounts they chose were kept for their next client from
    this source, with the way to forget them."""
    if not run.get("saved_answers"):
        return ""
    return _saved_answers_panel(run["source_system"], await _source_name(run["source_system"]))


def _saved_answers_panel(source: str, name: str, *, forgotten: bool = False, error: str | None = None) -> FT:
    """Forgetting has no undo: it changes no records, only drops the suggestions, and the
    next client finished from this source saves its answers again. The button asks first
    and says so."""
    if forgotten:
        return Div(flash(t("migration.answers_forgotten"), "success"), id="saved-answers")
    return Div(
        flash(error) if error else "",
        Div(t("migration.answers_saved", source=name), cls="flash flash--success"),
        P(Button(t("migration.forget_answers"), type="button", hx_post=f"/migrations/templates/{source}/forget",
                 hx_confirm=t("migration.forget_answers_confirm", source=name),
                 hx_target="#saved-answers", hx_swap="outerHTML", cls="btn btn--secondary btn--sm"), cls="mt-sm mb-md"),
        id="saved-answers", cls="mt-md",
    )


async def _forget_answers(request: Request, source: str) -> FT:
    name = await _source_name(source)
    try:
        await api.migration_forget_template(get_token(request), source)
    except APIError as e:
        return _saved_answers_panel(source, name, error=str(e.detail))
    return _saved_answers_panel(source, name, forgotten=True)


def _xero_attachments_slot(run: dict) -> FT | str:
    """Where the Xero attachments section loads on a Xero migration's result pages."""
    if run.get("source_system") != "xero" or run.get("is_sample"):
        return ""
    return Div(id="xero-attachments", hx_get=f"/migrations/{run['id']}/xero-attachments",
               hx_trigger="load", hx_swap="outerHTML")


@dataclass(frozen=True)
class _XeroFetch:
    """What differs between the two Xero fetches, the files attached after Finish and the
    books read into a scan before it: the panel's id and the words on it. Everything else
    is the one panel below."""
    part: str  # the panel's id is xero-<part>
    title: str
    hint: str
    start: str
    retry: str
    again: str
    confirm_hint: str
    confirm: str
    stopped: str
    done: str
    discard: str = ""  # a finished fetch that waits to be used offers Continue and this
    gone: str = ""  # and says this once it is no longer kept


_ATTACHMENTS = _XeroFetch("attachments", "migration.xero_attachments_title", "migration.xero_attachments_hint",
                          "migration.xero_attachments_fetch", "migration.xero_attachments_retry",
                          "migration.xero_attachments_again", "migration.xero_attachments_confirm_hint",
                          "migration.xero_attachments_confirm", "migration.xero_attachments_stopped",
                          "migration.xero_attachments_done")
_SNAPSHOT = _XeroFetch("snapshot", "migration.xero_snapshot_title", "migration.xero_snapshot_hint",
                       "migration.xero_snapshot_connect", "migration.xero_snapshot_connect",
                       "migration.xero_snapshot_connect", "migration.xero_snapshot_confirm_hint",
                       "migration.xero_snapshot_confirm", "migration.xero_snapshot_stopped",
                       "migration.xero_snapshot_done", "migration.xero_snapshot_discard",
                       "migration.xero_snapshot_gone")


def _xero_panel(request: Request, kind: _XeroFetch, fetch: dict, *, start_url: str, view_url: str,
                progress: list, error: str | None = None, account: bool = False, include: str = "") -> FT:
    """A Xero fetch, swapped in place by every action on it and refreshed every few seconds
    while it is under way. ``start_url`` starts or restarts it, ``view_url`` shows it and
    takes /confirm and /stop, each carrying the operation shown here so it acts on no other;
    ``include`` names inputs every request carries (the sign-in of a login with no company)."""
    status = fetch.get("status") or "none"
    panel_id = f"xero-{kind.part}"
    swap = {"hx_target": f"#{panel_id}", "hx_swap": "outerHTML", **({"hx_include": include} if include else {})}
    reviewed = {"hx_vals": hx_vals({"operation_id": fetch.get("operation_id") or ""})}
    organisation = fetch.get("organisation") or "Xero"
    counts = {"attached": fetch.get("attached", 0), "total": fetch.get("total", 0), "organisation": organisation}
    stop = Button(t("migration.xero_attachments_stop"), type="button", hx_post=f"{view_url}/stop",
                  cls="btn btn--secondary btn--sm", **swap, **reviewed)

    def start(label: str) -> FT:
        return Form(Button(t(label), type="submit", cls="btn btn--secondary btn--full"),
                    id=f"{panel_id}-form", hx_post=start_url, method="post", action=safe_url(start_url), **swap)

    if status == "signing_in":
        url = fetch.get("authorize_url") or ""
        body = [P(t("migration.xero_attachments_sign_in_hint")),
                Div(A(t("migration.xero_attachments_sign_in"), href=safe_url(url), target="_blank", rel="noopener",
                      cls="btn btn--primary btn--sm") if url else "",
                    Button(t("company_backup.ready_copy_link"), type="button", cls="btn btn--secondary btn--sm",
                           **{"data-copy": "", "data-copy-text": url}) if url else "",
                    stop, cls="form-actions")]
    elif status == "confirming":
        body = [P(t(kind.confirm_hint, **counts)),
                Div(Button(t(kind.confirm), type="button", hx_post=f"{view_url}/confirm",
                           cls="btn btn--primary btn--sm", **swap, **reviewed),
                    Button(t("migration.xero_attachments_other_org"), type="button", hx_post=start_url,
                           cls="btn btn--secondary btn--sm", **swap),
                    stop, cls="form-actions")]
    elif status in ("fetching", "waiting"):
        body = [flash(fetch["error"], "warning") if status == "waiting" and fetch.get("error") else "",
                *progress, stop]
    elif status == "done" and kind.discard:
        # Kept until the owner moves it in or discards it, or its date; once it is gone a start reads again.
        kept = fetch.get("kept_until")
        body = [P(t(kind.done, organisation=organisation, date=date_text(date.fromisoformat(kept))),
                  cls="flash flash--success"),
                Div(Button(t("btn.continue"), type="button", hx_post=view_url, cls="btn btn--primary btn--sm", **swap),
                    Button(t(kind.discard), type="button", hx_post=f"{view_url}/stop",
                           cls="btn btn--secondary btn--sm", **swap, **reviewed),
                    cls="form-actions")] if fetch.get("scan_token") and kept else [P(t(kind.gone)), start(kind.start)]
    elif status == "done":
        body = [P(t(kind.done, **counts), cls="flash flash--success"), start(kind.again)]
    elif status == "stopped":
        body = [P(t(kind.stopped, **counts)), start(kind.again)]
    elif status == "failed":
        body = [flash(fetch.get("error") or t("migration.xero_att_ended")), start(kind.retry)]
    else:
        body = [start(kind.start)]
    message = account_panel(get_lang(request), next_action=panel_id) if account \
        else (flash(error) if error else "")
    # A poll carrying a sign-in is a POST: a query string would leak the password.
    poll = {"hx_post": view_url, "hx_include": include} if include else {"hx_get": view_url}
    polling = {**poll, "hx_trigger": "every 5s", "hx_swap": "outerHTML"} if status in _XERO_LIVE else {}
    return Div(H3(t(kind.title)), P(t(kind.hint), cls="form-hint"), message, *body,
               id=panel_id, cls="export-requests mt-md", **polling)


def _xero_attachments_panel(request: Request, run_id: str, fetch: dict, *, error: str | None = None,
                            account: bool = False) -> Response:
    """The Xero attachments section of a Xero migration's result pages, with the files the
    fetch could not attach and why."""
    base = f"/migrations/{run_id}/xero-attachments"
    counts = {"attached": fetch.get("attached", 0), "total": fetch.get("total", 0),
              "organisation": fetch.get("organisation") or "Xero"}
    panel = _xero_panel(request, _ATTACHMENTS, fetch, start_url=base, view_url=base,
                        progress=[P(t("migration.xero_attachments_progress", **counts))], error=error, account=account)
    unmatched = fetch.get("unmatched") or []
    if unmatched:
        panel.children = (*panel.children, Div(
            H4(t("migration.xero_attachments_not_attached")),
            wizard_table(
                Thead(Tr(Th(t("migration.xero_attachments_document")), Th(t("migration.xero_attachments_contact")),
                         Th(t("migration.export_request_files"), cls="cell--number"),
                         Th(t("migration.xero_attachments_reason")))),
                Tbody(*(Tr(Td(row.get("document") or EMPTY), Td(row.get("contact") or EMPTY),
                           Td(str(row.get("files", 0)), cls="cell--number"), Td(row.get("reason") or EMPTY))
                        for row in unmatched)),
            ),
            cls="mt-md",
        ))
    return html_response(panel)


async def _xero_attachments(request: Request, run_id: str, action: str = "") -> Response:
    token = get_token(request)
    error, account = None, False
    if action:
        operation = str((await request.form()).get("operation_id", ""))
        try:
            return _xero_attachments_panel(request, run_id,
                                           await api.migration_xero_attachments(token, run_id, action, operation))
        except APIError as e:
            error, account = str(e.detail), e.status == 428
    try:
        fetch = await api.migration_xero_attachments(token, run_id)
    except APIError as e:
        fetch, error = {}, error or str(e.detail)
    return _xero_attachments_panel(request, run_id, fetch, error=error, account=account)


# ── Xero: the books read by signing in ──────────────────────────────────────
# Xero has no file to upload: the source step opens this panel, the sign-in reads the
# books page by page into a scan, and the finished read moves on to Coverage with that
# scan. A login with no company signs every request with its email and password, which
# stay in the page's fields and are never sent back.

_SIGN_IN_ID = "xero-sign-in"


def _snapshot_panel(request: Request, mode: WizardMode, fetch: dict, *, error: str | None = None,
                    account: bool = False) -> FT:
    base = f"{mode.base}/xero"
    view = f"{base}/{fetch['fetch_id']}" if fetch.get("fetch_id") else base
    progress = [P(t("migration.xero_snapshot_reading", organisation=fetch.get("organisation") or "Xero")),
                Ul(*(Li(t("migration.xero_snapshot_pages", resource=resource, pages=pages))
                     for resource, pages in (fetch.get("pages") or {}).items()))]
    if fetch.get("status") == "failed" and fetch.get("next_action") == "sign_in" and not mode.start_company:
        account = True
    return _xero_panel(request, _SNAPSHOT, fetch, start_url=base, view_url=view, progress=progress,
                       error=error, account=account, include=f"#{_SIGN_IN_ID}" if mode.start_company else "")


async def _xero_snapshot_page(request: Request, mode: WizardMode, panel: FT | None = None):
    if (denied := await gate(request, mode)) is not None:
        return denied
    return wizard_page(
        request,
        _steps(1),
        auth_header(t("migration.title"), t("migration.source_subtitle")),
        Div(*sign_in_fields(), id=_SIGN_IN_ID) if mode.start_company else "",
        panel or _snapshot_panel(request, mode, {}),
        back_link(f"{mode.base}?source=xero"),
    )


async def _xero_snapshot(request: Request, mode: WizardMode, action: str) -> Response:
    """Start, show, confirm or stop the read. A read that finishes while its panel is open,
    or its Continue, opens Coverage with its scan; a start, or the page opened from the
    finished read's notice, shows it with Continue and Discard."""
    if (denied := await gate(request, mode)) is not None:
        return denied
    fetch_id = request.path_params.get("fetch_id", "")
    form = await request.form()
    credentials = _credentials(form) if mode.start_company else None
    if mode.start_company and credentials is None:
        return html_response(_snapshot_panel(request, mode, {}, error=t("auth.email_password_required")))
    token = api_token(request, mode)
    error, account, fetch = None, False, {}
    try:
        fetch = await api.migration_xero_snapshot(token, fetch_id, action, str(form.get("operation_id", "")),
                                                  credentials=credentials)
    except APIError as e:
        error, account = str(e.detail), e.status == 428 and not mode.start_company
        if fetch_id and action:
            try:
                fetch = await api.migration_xero_snapshot(token, fetch_id, credentials=credentials)
            except APIError:
                pass  # the refusal above is the message; the panel offers a fresh start
    panel = _snapshot_panel(request, mode, fetch, error=error, account=account)
    if not request.headers.get("HX-Request"):
        return await _xero_snapshot_page(request, mode, panel)
    if fetch_id and fetch.get("status") == "done" and fetch.get("scan_token"):
        resp = Response(headers={"HX-Redirect": f"{mode.base}/coverage"})
        _set_scan_cookies(resp, fetch["scan_token"], "", mode, request, credentials[0] if credentials else "")
        return resp
    return html_response(panel)


async def _xero_snapshot_start(request: Request, mode: WizardMode) -> Response:
    return await _xero_snapshot(request, mode, "")


async def _xero_snapshot_view(request: Request, mode: WizardMode) -> Response:
    return await _xero_snapshot(request, mode, "")


async def _xero_snapshot_confirm(request: Request, mode: WizardMode) -> Response:
    return await _xero_snapshot(request, mode, "confirm")


async def _xero_snapshot_stop(request: Request, mode: WizardMode) -> Response:
    return await _xero_snapshot(request, mode, "stop")


def _discard_page(request: Request, run: dict, error: str | None = None):
    run_id = run["id"]
    return wizard_page(
        request,
        auth_header(t("migration.discard")),
        Form(flash(error) if error else "",
             P(t("migration.discard_confirm", company=run.get("company_name", ""))),
             Button(t("migration.discard"), type="submit", cls="btn btn--danger btn--full"),
             hx_post=f"/migrations/{run_id}/discard", hx_target="body",
             method="post", action=f"/migrations/{run_id}/discard", cls="auth-form"),
        back_link(f"/migrations/{run_id}"),
    )
