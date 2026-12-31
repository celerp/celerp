# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

"""Sign-in and first-run setup routes.

State machine:
    bootstrapped=false  -> /setup           (one form: first admin, company, business type, currency, tax country)
    bootstrapped=true   -> /login           (normal login)
    logged in           -> /dashboard

/register is disabled at the public URL once bootstrapped.
"""

from __future__ import annotations

import json
import logging
from urllib.parse import unquote, urlencode, urlsplit

from fasthtml.common import *
from starlette.requests import Request
from starlette.responses import RedirectResponse

import ui.api_client as api
from ui.api_client import APIError, bootstrap_status
from ui.api_client import login as api_login, login_force as api_login_force, logout as api_logout, register as api_register
from ui.api_client import start_company as api_start_company
from ui.api_client import my_companies as api_my_companies
from ui.api_client import get_company as api_get_company
from ui.api_client import migration_staged_run as api_migration_staged_run
from ui.components.shell import (
    API_UNAVAILABLE_HEADER, CELERP_ANSWERS_JS,
    auth_shell, client_scripts, flash, landing_path, page_title, sign_in_fields, update_notice,
)
from ui.components.branding import logo
from ui.config import COOKIE_NAME, REFRESH_COOKIE_NAME, set_session_cookies, clear_session_cookies, get_role, get_token
from ui.i18n import t, get_lang
from ui.security import upload_sender
from celerp.services import backup_import
from celerp.services.app_paths import is_app_local_path
from celerp.services.auth import MIN_PASSWORD_LENGTH, NO_COMPANY
from celerp.services.currencies import is_email
from ui.components.encode import html_response, js_value, safe_url


logger = logging.getLogger(__name__)

# Where a login with no company left signs in and starts a new one.
START_COMPANY = "/setup/start-company"
START_COMPANY_RESTORE = f"{START_COMPANY}/restore-backup"
IMPORT_BACKUP = "/setup/import-backup"
START_COMPANY_MIGRATE = f"{START_COMPANY}/migrate"

def auth_header(title: str, subtitle: str = "") -> FT:
    """The logo, title and optional subtitle that open every sign-in and setup card."""
    return Div(
        logo("auth-logo"),
        H1(title, cls="auth-title"),
        P(subtitle, cls="auth-subtitle") if subtitle else "",
        cls="auth-header",
    )


def setup_routes(app):

    # ── Pre-auth gate: check bootstrap state ────────────────────────────────

    def _safe_next(raw) -> str:
        """Same-app absolute paths only - ?next= must never become an open
        redirect or bounce back into the auth pages."""
        raw = str(raw or "")
        if is_app_local_path(raw) and not raw.startswith(("/login", "/logout")):
            return raw
        return "/"

    @app.get("/login")
    async def login_page(request: Request):
        nxt = _safe_next(request.query_params.get("next"))
        token = request.cookies.get(COOKIE_NAME)
        refresh = request.cookies.get(REFRESH_COOKIE_NAME)
        ended = False
        if token or refresh:
            # Validate before trusting - stale tokens (e.g. after init --force) must not
            # redirect back to dashboard and cause an infinite redirect loop.
            try:
                if (renewed := await _still_signed_in(token, refresh)):
                    resp = RedirectResponse(nxt, status_code=302)
                    set_session_cookies(resp, *renewed, request)
                    return resp
                return RedirectResponse(nxt, status_code=302)
            except APIError as e:
                if e.status == 401:
                    ended = True
                elif e.status == 404:
                    # Valid token but no company - redirect to setup
                    return RedirectResponse("/setup", status_code=302)
                elif e.status == 403:
                    if staged := await _staged_run_redirect(token):
                        return staged
                else:
                    # Nothing said the sign-in ended: it stays, and Retry asks again.
                    return _api_error_page(e, f"/login?{request.url.query}")
        try:
            bootstrapped = await bootstrap_status()
        except APIError as e:
            return _api_error_page(e)
        if not bootstrapped:
            return RedirectResponse("/setup", status_code=302)
        deactivated = request.query_params.get("deactivated")
        reason = request.query_params.get("reason")
        by_ip_raw = request.query_params.get("by", "").strip()
        # Validate as IP address to prevent XSS - only show if it looks like a real IP
        import ipaddress as _ip
        try:
            by_ip = str(_ip.ip_address(by_ip_raw)) if by_ip_raw else ""
        except ValueError:
            by_ip = ""
        # A recovery ends every session, so the page that ran it arrives here as
        # an eviction; its outcome is the true reason and is shown first. Anyone can
        # open this page, so it only says what happened: the details name server
        # paths and wait for the owner's first signed-in page (shell).
        if backup_import.restore_notice_waiting():
            notice = flash(t("auth.backup_restored_signin"), kind="success")
        elif backup_import.recovery_failure_waiting():
            notice = flash(t("auth.recovery_failed_signin"))
        elif deactivated:
            notice = flash(t("auth.company_deactivated"))
        elif reason == "evicted" and not by_ip:
            # Ended without another sign-in taking its place: a sign-out in another tab, a
            # changed password or role.
            notice = flash(t("error.session_expired"), kind="warning")
        elif reason == "evicted":
            ip_note = t("auth.evicted_from_ip", ip=by_ip)
            pre, _, post = t("auth.evicted_message", ip_note=ip_note, relay_link="{relay_link}").partition("{relay_link}")
            relay = A(t("auth.evicted_relay_link"), href="https://celerp.com/pricing", target="_blank", rel="noopener noreferrer")
            notice = flash((pre, relay, post), kind="warning")
        elif reason == "expired":
            notice = flash(t("auth.session_expired_signin"), kind="warning")
        elif reason == "idle":
            notice = flash(t("auth.signed_out_idle"), kind="warning")
        elif reason == "password-changed":
            notice = flash(t("settings.password_changed"), kind="success")
        elif reason == "password-reset":
            notice = flash(t("recovery.reset_done"), kind="success")
        elif request.query_params.get("imported"):
            notice = flash(t("auth.backup_restored_signin"), kind="success")
        elif nxt != "/":
            # Sent here from a page that needs a signed-in user: say so, not just "Sign in".
            notice = flash(t("auth.sign_in_to_continue"), kind="info")
        else:
            notice = ""
        resp = auth_shell(_login_form(notice=notice, next_url=nxt), title=page_title("btn.sign_in"))
        if ended:
            # Clear the invalid token so the browser doesn't keep sending it
            from starlette.responses import Response as _Resp
            html_resp = html_response(resp)
            clear_session_cookies(html_resp, request)
            return html_resp
        return resp

    @app.post("/login")
    async def login_submit(request: Request):
        form = await request.form()
        email = str(form.get("email", "")).strip()
        password = str(form.get("password", ""))
        nxt = _safe_next(form.get("next"))
        if not email or not password:
            return auth_shell(_login_form(email=email, error=t("auth.email_password_required"), next_url=nxt), title=page_title("btn.sign_in"))
        try:
            access_token, refresh_token = await api_login(email, password)
        except APIError as e:
            if e.status == 409 and e.detail == "direct_connection_limit":
                return auth_shell(
                    _direct_connection_gate(email, password, nxt),
                    title=page_title("btn.sign_in"),
                )
            if api.recovery_running(e):
                return _api_error_page(e, _login_address(nxt))
            if e.status == 401 and e.detail == NO_COMPANY:
                return RedirectResponse(START_COMPANY, status_code=302)
            return auth_shell(_login_form(email=email, error=_sign_in_error(e), next_url=nxt), title=page_title("btn.sign_in"))
        except Exception as e:
            return auth_shell(_login_form(email=email, error=t("auth.server_error", e=e), next_url=nxt), title=page_title("btn.sign_in"))
        return await finish_sign_in(request, access_token, refresh_token, nxt)

    # The address bar keeps the address a form posted to; opening it again goes to the
    # page that starts that form rather than to an error.
    @app.get("/login-force")
    async def login_force_page(request: Request):
        return RedirectResponse("/login", status_code=303)

    @app.post("/login-force")
    async def login_force_submit(request: Request):
        form = await request.form()
        email = str(form.get("email", "")).strip()
        password = str(form.get("password", ""))
        nxt = _safe_next(form.get("next"))
        if not email or not password:
            return auth_shell(_login_form(email=email, error=t("auth.email_password_required"), next_url=nxt), title=page_title("btn.sign_in"))
        try:
            access_token, refresh_token = await api_login_force(email, password)
        except APIError as e:
            if api.recovery_running(e):
                return _api_error_page(e, _login_address(nxt))
            if e.status == 401 and e.detail == NO_COMPANY:
                return RedirectResponse(START_COMPANY, status_code=302)
            return auth_shell(_login_form(email=email, error=_sign_in_error(e), next_url=nxt), title=page_title("btn.sign_in"))
        except Exception as e:
            return auth_shell(_login_form(email=email, error=t("auth.server_error", e=e), next_url=nxt), title=page_title("btn.sign_in"))
        return await finish_sign_in(request, access_token, refresh_token, nxt)

    @app.get(START_COMPANY)
    async def start_company_page(request: Request):
        return auth_shell(_start_company_form(), title=page_title("setup.start_company_title"))

    @app.post(START_COMPANY)
    async def start_company_submit(request: Request):
        form = await request.form()
        email = str(form.get("email", "")).strip()
        password = str(form.get("password", ""))
        company_name = str(form.get("company_name", "")).strip()

        def _fail(msg):
            return auth_shell(_start_company_form(email=email, company_name=company_name, error=msg),
                              title=page_title("setup.start_company_title"))

        if not all([email, password, company_name]):
            return _fail(t("settings.all_fields_required"))
        try:
            access_token, refresh_token = await api_start_company(email, password, company_name)
        except APIError as e:
            if e.status == 409 and e.detail == "direct_connection_limit":
                return _fail(t("auth.direct_connection_gate_body"))
            return _fail(_sign_in_error(e) if e.status == 401 or isinstance(e.detail, str)
                         else t("auth.server_error", e=e.detail))
        except Exception as e:
            return _fail(t("auth.server_error", e=e))
        return await finish_sign_in(request, access_token, refresh_token, "/setup/company")

    # ── Bootstrap wizard: first-admin + company setup ───────────────────────

    @app.get("/setup")
    async def setup_page(request: Request):
        if (gate := await _unbootstrapped_gate(request)) is not None:
            return gate
        from ui.api_client import setup_code_required as _code_req
        return await _setup_page(request, {}, code_required=await _code_req())

    @app.get(IMPORT_BACKUP)
    async def setup_import_page(request: Request):
        if request.cookies.get(COOKIE_NAME):
            return RedirectResponse("/", status_code=302)
        if (refused := await _installed_refusal(request)) is not None:
            return refused
        return _import_page(request)

    async def _installed_refusal(request: Request):
        """Recovering an installation is open only before anyone is set up, to the holder of
        the setup code when the install has one: no user exists to ask."""
        from ui.routes.help import LOGIN
        from ui.routes.migrations import setup_code_step
        try:
            bootstrapped = await bootstrap_status()
        except APIError as e:
            return _api_error_page(e)
        if bootstrapped:
            return RedirectResponse(LOGIN, status_code=302)
        return await setup_code_step(request, IMPORT_BACKUP)

    from ui.routes.migrations import setup_code_first
    upload_sender(IMPORT_BACKUP, setup_code_first(_installed_refusal, IMPORT_BACKUP))

    @app.post(IMPORT_BACKUP)
    async def setup_import_submit(request: Request):
        import httpx
        from ui.routes.migrations import setup_code
        form = await request.form()
        file = form.get("backup_file")
        if not file or not hasattr(file, "read"):
            return _import_page(request, error=t("auth.select_backup_file"))
        if getattr(file, "size", None) == 0:
            return _import_page(request, error=t("auth.file_empty"))
        try:
            await file.seek(0)
            async with api._local_client(timeout=120.0, follow_redirects=False, bulk=True) as c:
                r = await c.post(
                    "/backup/import-bootstrap",
                    files={
                        "file": (
                            file.filename,
                            file.file,
                            file.content_type or "application/octet-stream",
                        )
                    },
                    headers=api._setup_code_headers(setup_code(request)),
                )
            if r.status_code != 200:
                ct = r.headers.get("content-type", "")
                if ct.startswith("application/json"):
                    detail = api.error_text(r, t("auth.import_failed_unreadable"))
                else:
                    detail = r.text[:300] or t("auth.import_failed")
                return _import_page(request, error=detail)
            # Success - surface missing-module warnings (if any) on the form
            warnings: list[str] = []
            restart_scheduled = False
            try:
                payload = r.json()
                warnings = list(payload.get("warnings") or [])
                restart_scheduled = bool(payload.get("restart_scheduled"))
            except Exception:
                warnings = []
            if warnings:
                # Show a non-blocking warning page with "Continue anyway" link
                parts: list[str] = [str(w) for w in warnings]
                if restart_scheduled:
                    parts.append(t("auth.restore_restart_note"))
                warn_msg = t("auth.restore_complete_but") + " ".join(parts)
                return _import_page(request, warning=warn_msg, continue_to="/login?imported=1")
        except httpx.TimeoutException:
            return _import_page(request, error=t("auth.import_timed_out"))
        except Exception as exc:
            return _import_page(request, error=t("auth.connection_error", exc=exc))
        return RedirectResponse("/login?imported=1", status_code=302)

    @app.post("/setup")
    async def setup_submit(request: Request):
        from ui.routes.setup import apply_company_setup, company_setup_error
        try:
            bootstrapped = await bootstrap_status()
        except APIError as e:
            return _api_error_page(e)
        if bootstrapped:
            # A second submit after setup finished: the signed-in owner goes on to their
            # first page, anyone else signs in.
            return RedirectResponse("/" if request.cookies.get(COOKIE_NAME) else "/login",
                                    status_code=302)
        form = await request.form()
        values = {k: str(form.get(k, "")).strip() for k in _SETUP_KEPT_FIELDS}
        password = str(form.get("password", ""))
        confirm = str(form.get("confirm_password", ""))

        from ui.api_client import setup_code_required as _code_req
        code_required = await _code_req()

        async def _fail(errors: dict[str, str]):
            return await _setup_page(request, values, code_required=code_required, errors=errors)

        # Every field's problem is named at once, under that field.
        errors = {f: t("settings.all_fields_required") for f in ("company_name", "name", "email") if not values[f]}
        if values["email"] and not is_email(values["email"]):
            errors["email"] = t("error.email_invalid")
        if not password:
            errors["password"] = t("settings.all_fields_required")
        elif len(password) < MIN_PASSWORD_LENGTH:
            errors["password"] = t("settings.password_min_length")
        if password and password != confirm:
            errors["confirm_password"] = t("settings.passwords_do_not_match")
        if code_required and not values["setup_code"]:
            errors["setup_code"] = t("auth.setup_code_required")
        # The browser only suggests; the server checks every choice before anything
        # is created.
        if invalid := company_setup_error(values["currency"], values["vertical"], values["country"]):
            errors[invalid[0]] = invalid[1]
        if errors:
            return await _fail(errors)
        try:
            access_token, refresh_token = await api_register(values["company_name"], values["email"],
                                                             values["name"], password,
                                                             setup_code=values["setup_code"] or None)
        except APIError as e:
            return await _fail({"password": e.detail})
        except Exception as e:
            return await _fail({"password": t("auth.server_error", e=e)})
        # The account exists from here on, so every outcome signs the user in.
        try:
            nxt = await apply_company_setup(access_token, values["currency"], str(form.get("timezone", "")),
                                            values["vertical"], values["country"])
        except Exception:
            # The retry page shows a fixed message; the reason stays in the server log.
            logger.exception("First-run setup could not apply the business type")
            nxt = "/setup/company?failed=1"
        return await finish_sign_in(request, access_token, refresh_token, nxt)

    # ── Post-login landing ──────────────────────────────────────────────────

    @app.get("/")
    async def root(request: Request):
        token = request.cookies.get(COOKIE_NAME)
        # /login goes on to /setup when nobody is set up.
        if not token:
            return RedirectResponse("/login", status_code=302)
        # Validate token - stale cookies (e.g. after init --force) must not
        # skip setup when the DB has been wiped.
        try:
            co = await api_get_company(token)
        except APIError as e:
            if e.status == 401:
                resp = RedirectResponse("/login", status_code=302)
                clear_session_cookies(resp, request)
                return resp
            elif e.status == 404:
                return RedirectResponse("/setup", status_code=302)
            elif e.status == 403 and (staged := await _staged_run_redirect(token)):
                return staged
            # Any other API error is transient: let them through to their first page
            return RedirectResponse(landing_path({}, get_role(request)), status_code=302)
        return RedirectResponse(landing_path(co.get("settings") or {}, get_role(request)), status_code=302)

    # ── Company switcher (HTMX partial) ─────────────────────────────────────

    # The pages a switch may land on (listed pages, and any page of the Fixed assets module, which
    # offers the switch from its own pages); anything else opens the dashboard, so switching is
    # never a general-purpose redirect.
    SWITCH_DESTINATIONS = ("/settings/company-handoff", "/accounting/journal/new", "/settings/users/new",
                           "/settings/accountant-access")
    SWITCH_PREFIXES = ("/fixed-assets/",)

    @app.get("/switch-company/{company_id}")
    async def do_switch_company_get(request: Request, company_id: str):
        """GET handler so the topbar <select> onchange can use location= directly."""
        return await do_switch_company(request, company_id)

    @app.post("/switch-company/{company_id}")
    async def do_switch_company(request: Request, company_id: str):
        token = request.cookies.get(COOKIE_NAME)
        if not token:
            return RedirectResponse("/login", status_code=302)
        from ui.api_client import switch_company as api_switch
        try:
            new_access, new_refresh = await api_switch(token, company_id)
        except APIError as e:
            return RedirectResponse(f"/?error={e.detail}", status_code=302)
        # A destination keeps its query (Post again names the journal to copy) but is
        # always one of the listed pages on this site.
        destination = _safe_next(request.query_params.get("next"))
        path = urlsplit(destination).path
        # A dot segment would let the browser resolve a listed prefix to an unlisted page.
        climbs = any(seg in (".", "..") for seg in unquote(path).split("/"))
        if climbs or (path not in SWITCH_DESTINATIONS and not path.startswith(SWITCH_PREFIXES)):
            destination = "/"
        resp = RedirectResponse(destination, status_code=302)
        set_session_cookies(resp, new_access, new_refresh, request)
        return resp

    # ── Logout ───────────────────────────────────────────────────────────────

    @app.post("/logout")
    async def logout(request: Request):
        token = request.cookies.get(COOKIE_NAME)
        refresh_token = request.cookies.get(REFRESH_COOKIE_NAME)
        if token or refresh_token:
            await api_logout(token, refresh_token)
        resp = RedirectResponse("/login", status_code=302)
        clear_session_cookies(resp, request)
        return resp

    @app.get("/logout")
    async def logout_get(request: Request):
        """GET fallback for no-JS clients and the idle-timer. Clears tokens and redirects."""
        token = request.cookies.get(COOKIE_NAME)
        refresh_token = request.cookies.get(REFRESH_COOKIE_NAME)
        if token or refresh_token:
            await api_logout(token, refresh_token)
        from urllib.parse import urlencode
        params = {k: v for k, v in (("reason", request.query_params.get("reason", "")),
                                    ("next", request.query_params.get("next", ""))) if v}
        dest = f"/login?{urlencode(params)}" if params else "/login"
        resp = RedirectResponse(dest, status_code=302)
        clear_session_cookies(resp, request)
        return resp

    @app.get("/health")
    async def health_proxy():
        """Proxy /health to the API so version checks work from the UI port."""
        from starlette.responses import JSONResponse
        try:
            async with api._local_client(timeout=3.0, follow_redirects=False) as c:
                r = await c.get("/health")
                return JSONResponse(r.json(), status_code=r.status_code)
        except Exception:
            return JSONResponse({"status": "degraded", "version": ""}, status_code=503)

    @app.get("/health/system")
    async def health_system_proxy(request: Request):
        """Proxy /health/system to the API so the UI health banner works on any port.

        The API endpoint reports host resources and is authenticated, so forward
        the caller's session token. Without a token, or on any transient API
        failure, the banner degrades to a neutral state rather than surfacing an
        error - it is chrome, and the host data stays protected at the API."""
        from starlette.responses import JSONResponse
        token = request.cookies.get(COOKIE_NAME)
        try:
            if not token:
                raise RuntimeError("no session token")
            async with api._api_client(token, timeout=3.0) as c:
                r = await c.get("/health/system")
                return JSONResponse(r.json(), status_code=r.status_code)
        except Exception:
            return JSONResponse({"overall": "degraded", "api": "unreachable"}, status_code=503)

    # ── Password recovery ────────────────────────────────────────────────────
    # Plain forms and links, no script: these pages work wherever the sign-in page does.

    def _recovery(*content) -> FT:
        return auth_shell(*content, title=page_title("recovery.title"))

    @app.get("/forgot-password")
    async def recovery_page(request: Request):
        return _recovery(_recovery_start())

    @app.post("/forgot-password")
    async def recovery_send(request: Request):
        form = await request.form()
        email = str(form.get("email", "")).strip()
        if not email:
            return _recovery(_recovery_start(error=t("auth.email_required")))
        handle = str(form.get("handle", "")) or None
        try:
            answer = await api.recovery_send(email, handle)
        except APIError as e:
            if e.status == 429:
                # A refused new code leaves the one already sent usable, so keep its page.
                if handle:
                    return _recovery(_recovery_code_form(email, handle, error=e.detail))
                return _recovery(_recovery_start(email, error=e.detail))
            return _api_error_page(e)
        if answer["outcome"] == "unavailable":
            return RedirectResponse(_TERMINAL_UNAVAILABLE, status_code=303)
        if answer["outcome"] == "undeliverable":
            return RedirectResponse(_TERMINAL_UNDELIVERABLE, status_code=303)
        return _recovery(_recovery_code_form(email, answer["handle"]))

    @app.get("/forgot-password/reset")
    async def recovery_reset_page(request: Request):
        return RedirectResponse("/forgot-password", status_code=303)

    @app.post("/forgot-password/reset")
    async def recovery_reset(request: Request):
        form = await request.form()
        email, code = str(form.get("email", "")).strip(), str(form.get("code", "")).strip()
        handle = str(form.get("handle", ""))
        password, confirm = str(form.get("password", "")), str(form.get("confirm", ""))
        if password != confirm:
            return _recovery(_recovery_code_form(email, handle, error=t("settings.passwords_do_not_match")))
        try:
            await api.recovery_reset(email, handle, code, password)
        except APIError as e:
            if _relay_unavailable(e):
                return RedirectResponse(_TERMINAL_UNAVAILABLE, status_code=303)
            if e.status == 400:
                try:
                    command = await api.recovery_terminal()
                except APIError:
                    command = None
                return _recovery(_recovery_code_form(email, handle, error=e.detail, terminal=_terminal_block(command)))
            if e.status in (422, 429):
                return _recovery(_recovery_code_form(email, handle, error=e.detail))
            return _api_error_page(e)
        return RedirectResponse("/login?reason=password-reset", status_code=303)

    @app.get("/forgot-password/terminal")
    async def recovery_terminal(request: Request):
        try:
            command = await api.recovery_terminal()
        except APIError as e:
            return _api_error_page(e)
        reason = request.query_params.get("reason")
        unavailable = reason == "unavailable"
        notice = {"unavailable": "recovery.unavailable", "undeliverable": "recovery.undeliverable"}.get(reason)
        return _recovery(Div(
            auth_header(t("recovery.terminal_title")),
            _above_form(flash(t(notice), kind="warning") if notice else "",
                        _terminal_block(command)),
            P(A(t("recovery.send_new_code"), href="/forgot-password", cls="auth-link"),
              cls="auth-footer-text") if unavailable else "",
            P(A(t("auth.back_to_login"), href="/login", cls="auth-link"), cls="auth-footer-text"),
            cls="auth-card",
        ))

    @app.post("/password-reset-notices/acknowledge")
    async def acknowledge_reset_notices(request: Request):
        """Continue from the reset notices: they are not shown again, and the user goes on
        to where the sign-in was going. Should that not save, they show at the next sign-in."""
        form = await request.form()
        try:
            await api.acknowledge_reset_notices(get_token(request) or "", form.getlist("id"))
        except APIError:
            logger.warning("Password reset notices could not be acknowledged", exc_info=True)
        return RedirectResponse(_safe_next(form.get("next")), status_code=303)


# ---------------------------------------------------------------------------
# Components
# ---------------------------------------------------------------------------

async def finish_sign_in(request: Request, access_token: str, refresh_token: str, dest: str,
                         status_code: int = 302):
    """The response that starts a session and goes on to *dest*. A sign-in after a
    password reset first shows what was reset, when and how, with Continue to *dest*;
    a reset shows at every sign-in until the user continues past it. Should the notices
    not load, the sign-in goes on without them and they wait for the next one."""
    try:
        notices = await api.reset_notices(access_token)
    except APIError:
        logger.warning("Password reset notices could not be loaded at sign-in", exc_info=True)
        notices = []
    if notices:
        resp = html_response(auth_shell(_reset_notices(notices, dest),
                                              title=page_title("recovery.notice_title")))
    else:
        resp = RedirectResponse(dest, status_code=status_code)
    set_session_cookies(resp, access_token, refresh_token, request)
    return resp


def _reset_how(notice: dict) -> str:
    if notice["method"] == "owner":
        return t("recovery.how_owner", name=notice.get("by_name") or "--")
    if notice["method"] == "terminal":
        return (t("recovery.how_terminal_user", os_user=notice["os_user"]) if notice.get("os_user")
                else t("recovery.how_terminal"))
    return t("recovery.how_email_code")


def _reset_notices(notices: list[dict], dest: str) -> FT:
    from ui.components.activity import format_timestamp

    def _line(n: dict) -> str:
        when, how = f"{format_timestamp(n['created_at'])} {n['timezone']}", _reset_how(n)
        if n["own"]:
            return t("recovery.notice_own", when=when, how=how)
        return t("recovery.notice_other", user=n["user_name"] or n["user_email"], when=when, how=how)

    return Div(
        auth_header(t("recovery.notice_title")),
        _above_form(*(P(_line(n), cls="flash flash--warning") for n in notices)),
        Form(
            *(Input(type="hidden", name="id", value=n["id"]) for n in notices),
            Input(type="hidden", name="next", value=dest),
            Button(t("btn.continue"), type="submit", cls="btn btn--primary btn--full"),
            method="post", action="/password-reset-notices/acknowledge",
        ),
        cls="auth-card",
    )


def _sign_in_error(e: APIError) -> str:
    """Refused credentials read in the visitor's language; any other refusal shows the API's own message."""
    return t("auth.invalid_credentials") if e.status == 401 else e.detail


def _login_form(email: str = "", error: str | None = None, notice: str = "", next_url: str = "/") -> FT:
    return Div(
        auth_header(t("page.sign_in_to_celerp")),
        _above_form(notice),
        Form(
            flash(error) if error else "",
            # Carries the page the user was bounced from, so signing back in
            # returns there instead of the dashboard.
            Input(type="hidden", name="next", value=next_url) if next_url != "/" else "",
            *sign_in_fields(email, autofocus=True),
            Button(t("btn.sign_in"), type="submit", cls="btn btn--primary btn--full"),
            method="post", action="/login", cls="auth-form",
        ),
        cls="auth-card",
    )


def _start_company_form(email: str = "", company_name: str = "", error: str | None = None) -> FT:
    """Sign in and name a new company, move one in from another system, or restore a
    company backup: the ways back in for a login whose last company was reset."""
    return Div(
        auth_header(t("setup.start_company_title"), t("setup.start_company_subtitle")),
        P(t("setup.start_company_explain"), cls="form-hint"),
        Form(
            flash(error) if error else "",
            *sign_in_fields(email, autofocus=True),
            Div(Label(t("label.company_name"), For="company_name", cls="form-label"),
                Input(type="text", id="company_name", name="company_name", value=company_name,
                      required=True, cls="form-input"),
                cls="form-group"),
            Button(t("setup.start_company_title"), type="submit", cls="btn btn--primary btn--full"),
            P(A(t("setup.card_move"), href=START_COMPANY_MIGRATE, cls="auth-link"), cls="auth-alt-action"),
            P(A(t("setup.card_restore"), href=START_COMPANY_RESTORE, cls="auth-link"), cls="auth-alt-action"),
            P(A(t("auth.back_to_login"), href="/login", cls="auth-link"), cls="auth-footer-text"),
            method="post", action=START_COMPANY, cls="auth-form",
        ),
        cls="auth-card",
    )


async def _still_signed_in(token: str | None, refresh: str | None) -> tuple[str, str] | None:
    """Check the session a browser holds. A lapsed access token is renewed and the new
    pair returned; None means the held one works. Raises APIError: 401 only when the API
    refused the session itself, any other status when it could not say."""
    if token:
        try:
            await api_get_company(token)
            return None
        except APIError as e:
            if e.status != 401 or not refresh:
                raise
    return await api.refresh_access_token(refresh)


async def _staged_run_redirect(token: str) -> RedirectResponse | None:
    """A session on a company still being moved in lands on that company's migration run."""
    try:
        run = await api_migration_staged_run(token)
    except APIError:
        return None
    return RedirectResponse(f"/migrations/{run['id']}", status_code=302)


async def _unbootstrapped_gate(request: Request):
    """The response for a request that may not use first-run setup, else None."""
    if request.cookies.get(COOKIE_NAME):
        return RedirectResponse("/", status_code=302)
    try:
        bootstrapped = await bootstrap_status()
    except APIError as e:
        return _api_error_page(e)
    if bootstrapped:
        return RedirectResponse("/login", status_code=302)
    return None


def _import_page(request: Request, **form) -> FT:
    """The restore-from-backup page. It carries the client bundle so a message that says to
    select Try again gets the button, which opens this page again with GET (never re-sending
    the upload)."""
    return auth_shell(*client_scripts(get_lang(request), request), _setup_import_form(**form),
                      title=page_title("system_recovery.title"))


# What a failed submit renders back: everything the user typed except the passwords.
_SETUP_KEPT_FIELDS = ("company_name", "name", "email", "setup_code", "vertical", "currency", "country")
# The setup fields that show their own error under them, in form order.
_SETUP_TEXT_FIELDS = ("company_name", "name", "email", "password", "confirm_password")


async def _setup_page(request: Request, values: dict, *, code_required: bool,
                      errors: dict[str, str] | None = None) -> FT:
    from ui.components.start_options import supported_sources
    return auth_shell(
        *client_scripts(get_lang(request), request),
        *update_notice(),
        _setup_form(values, errors=errors or {}, setup_code_required=code_required,
                    sources=await supported_sources()),
        title=t("page.setup"),
    )


# Keeps the typed values (never the passwords) while the user looks at an
# additional option and comes back, and makes Create a single submit. Runs before
# the dropdowns initialise, so a restored choice is the one they show.
_SETUP_FORM_JS = """
(function () {var CFG=JSON.parse(document.currentScript.dataset.cfg);
  var form = document.getElementById('setup-form');
  var KEY = 'celerp-setup-form';
  var KEPT = CFG.kept;
  function field(name) { return form.querySelector('[name="' + name + '"]'); }
  function save() {
    var data = {};
    KEPT.forEach(function (name) { var el = field(name); if (el && el.value) data[name] = el.value; });
    try { sessionStorage.setItem(KEY, JSON.stringify(data)); } catch (e) {}
  }
  var saved = {};
  try { saved = JSON.parse(sessionStorage.getItem(KEY) || '{}') || {}; } catch (e) {}
  KEPT.forEach(function (name) {
    var el = field(name);
    if (!el || el.value || !saved[name]) return;
    var wrap = el.closest('.combobox-wrap');
    if (!wrap) { el.value = saved[name]; return; }
    var opt = wrap.querySelector('.combobox-option[data-value="' + CSS.escape(saved[name]) + '"]');
    if (!opt) return;
    el.value = saved[name];
    wrap.querySelector('.combobox-input').value = opt.textContent;
  });
  save();
  form.addEventListener('input', save);
  form.addEventListener('change', save);
  window.addEventListener('pagehide', function () { if (!form.dataset.sent) save(); });
  var button = form.querySelector('button[type="submit"]');
  // A password mismatch is caught here so the typed passwords stay; the server
  // checks again and says the same thing under the same field.
  var confirm = field('confirm_password');
  var confirmError = document.getElementById('confirm_password-error');
  function markConfirm(message) {
    confirmError.textContent = message;
    confirmError.hidden = !message;
    if (message) {
      confirm.setAttribute('aria-invalid', 'true');
      confirm.setAttribute('aria-describedby', confirmError.id);
    } else {
      confirm.removeAttribute('aria-invalid');
      confirm.removeAttribute('aria-describedby');
    }
  }
  [field('password'), confirm].forEach(function (el) {
    el.addEventListener('input', function () { markConfirm(''); });
  });
  form.addEventListener('submit', function (e) {
    if (field('password').value !== confirm.value) {
      e.preventDefault();
      markConfirm(form.dataset.mismatch);
      confirm.focus();
      return;
    }
    form.dataset.sent = '1';
    try { sessionStorage.removeItem(KEY); } catch (e) {}
    button.disabled = true;
  });
  // Coming back with the browser's Back button shows the page from cache.
  window.addEventListener('pageshow', function () { button.disabled = false; delete form.dataset.sent; });
  var focus = form.dataset.focus && field(form.dataset.focus);
  if (focus) {
    var wrap = focus.closest('.combobox-wrap');
    (wrap ? wrap.querySelector('.combobox-input') : focus).focus();
  }
})();
"""


def _setup_form(
    values: dict, errors: dict[str, str] | None = None,
    setup_code_required: bool = False, sources: list[str] | None = None,
) -> FT:
    from ui.components.start_options import start_options
    from ui.routes.company_backup import BOOTSTRAP as RESTORE
    from ui.routes.migrations import BOOTSTRAP as MIGRATE
    from ui.routes.setup import company_choice_fields, company_choice_script
    v = {k: values.get(k, "") for k in _SETUP_KEPT_FIELDS}

    errors = errors or {}

    def _text(label_key: str, name: str, *, type: str = "text", autocomplete: str, hint: str = "") -> FT:
        error = errors.get(name, "")
        bad = bool(error)
        return Div(
            Label(t(label_key), For=name, cls="form-label"),
            Input(type=type, id=name, name=name, value=v.get(name, "") if type != "password" else "",
                  required=True, autocomplete=autocomplete, cls="form-input",
                  aria_invalid="true" if bad else None, aria_describedby=f"{name}-error" if bad else None,
                  # The first field takes focus on a fresh page; after an error the
                  # script focuses the field the error is about.
                  autofocus=(name == "company_name" and not errors)),
            P(hint, cls="form-hint") if hint else "",
            P(error, id=f"{name}-error", cls="form-field-error", hidden=not bad),
            cls="form-group",
        )

    texts = (
        _text("label.company_name", "company_name", autocomplete="organization"),
        _text("label.your_name", "name", autocomplete="name"),
        _text("label.email", "email", type="email", autocomplete="email"),
        _text("label.password", "password", type="password", autocomplete="new-password",
              hint=t("setup.password_hint", n=MIN_PASSWORD_LENGTH)),
        _text("label.confirm_password", "confirm_password", type="password", autocomplete="new-password"),
    )

    code_field = ""
    if setup_code_required:
        from celerp.config import config_path as _cp
        code_field = Div(
            Label(t("label.setup_code"), For="setup_code", cls="form-label"),
            Input(type="text", id="setup_code", name="setup_code", value=v["setup_code"],
                  required=True, autocomplete="off", cls="form-input"),
            P(t("msg.setup_code_hint", path=str(_cp().parent / "setup-code")), cls="form-hint"),
            cls="form-group",
        )
    return Div(
        auth_header(t("page.set_up_your_workspace"), t("msg.you_are_first_admin")),
        Form(
            # A problem with a field that has no place of its own (a choice, the setup
            # code, the server) shows at the top.
            *[flash(msg) for name, msg in errors.items() if name not in _SETUP_TEXT_FIELDS],
            *texts,
            code_field,
            *company_choice_fields(v["currency"], v["vertical"], v["country"]),
            Button(t("btn.create_workspace"), type="submit", cls="btn btn--primary btn--full"),
            method="post", action="/setup", id="setup-form", cls="auth-form",
            data_focus=next(iter(errors), ""),
            data_mismatch=t("settings.passwords_do_not_match"),
        ),
        Script(_SETUP_FORM_JS, data_cfg=js_value({'kept': list(_SETUP_KEPT_FIELDS)})),
        company_choice_script(),
        Div(
            H2(t("setup.options_heading"), cls="setup-options-heading"),
            start_options(restore_href=RESTORE.base, move_href=MIGRATE.base, sources=sources or []),
            P(t("setup.not_sure_yet"), cls="setup-options-note"),
            P(t("setup.later_from_dashboard"), cls="setup-options-note"),
            cls="setup-options",
        ),
        cls="auth-card setup-card",
    )


def _setup_import_form(
    error: str | None = None,
    warning: str | None = None,
    continue_to: str | None = None,
) -> FT:
    # When a warning is present, show a non-blocking "Continue" button instead
    # of re-rendering the form. The user can decide to proceed (GDR - never
    # restrict the UI; warn-and-continue is the rule).
    if warning:
        return Div(
            auth_header(t("auth.restore_complete"), warning),
            Div(
                A(
                    t("auth.continue_to_login"),
                    href=safe_url(continue_to or "/login?imported=1"),
                    cls="btn btn--primary btn--full",
                ),
                A(
                    t("btn.cancel"),
                    href="/setup",
                    cls="btn btn--secondary btn--full mt-sm",
                ),
                cls="auth-actions",
            ),
            cls="auth-card",
        )
    return Div(
        auth_header(t("system_recovery.title"), t("auth.upload_backup_desc")),
        Form(
            flash(error) if error else "",
            P(t("system_recovery.scope"), cls="flash flash--warning"),
            Div(
                Label(t("auth.backup_file_label"), For="backup_file", cls="form-label"),
                Input(type="file", id="backup_file", name="backup_file",
                      accept=".celerp-backup", required=True, cls="form-input"),
                cls="form-group",
            ),
            Button(t("auth.restore_backup_btn"), type="submit", id="restore-btn",
                   data_loading_label=t("auth.restoring"), cls="btn btn--primary btn--full"),
            Script("""
document.querySelector('#restore-btn').closest('form').addEventListener('submit', function() {
  var btn = document.getElementById('restore-btn');
  btn.disabled = true;
  btn.textContent = btn.getAttribute('data-loading-label');
  btn.classList.add('btn--loading');
});
"""),
            method="post", action=IMPORT_BACKUP,
            enctype="multipart/form-data", cls="auth-form",
        ),
        P(
            A(t("auth.return_to_setup"), href="/setup", cls="auth-link"),
            cls="auth-alt-action",
        ),
        cls="auth-card",
    )


def _direct_connection_gate(email: str, password: str, next_url: str) -> FT:
    """Shown when a second user tries to log in without relay connected. Signing
    the other user out lands on next_url, where the sign-in itself would have."""
    from celerp.gateway.state import (
        build_public_acquisition_url,
        get_commercial_mode,
        get_partner_identity,
        safe_support_email,
        safe_support_url,
    )
    from ui.components.cloud_gate import direct_price
    # Pre-auth surface: no authenticated app session is guaranteed here, so this
    # resolves through the public acquisition resolver rather than the in-app
    # mint route. It fails closed like the mint route (never a direct checkout
    # under partner_managed or an unknown mode) and, on a direct install, always
    # returns the anonymous celerp.com/subscribe URL with no instance_id, since
    # this pre-auth path can never mint the handoff token a named checkout needs.
    handoff_url = build_public_acquisition_url("cloud")
    # Keep the label in lockstep with that destination: the direct price/trial
    # label only when the URL is the direct subscribe page, a partner-support
    # label when it resolves to a partner support URL or mailto, and a
    # Contact-Celerp label on the Enterprise fallback (partner with no contact,
    # or any unknown mode). Mirrors build_public_acquisition_url's own ladder.
    _mode = get_commercial_mode()
    if _mode == "partner_managed":
        _identity = get_partner_identity() or {}
        if safe_support_url(_identity.get("support_url")) \
                or safe_support_email(_identity.get("support_email")):
            cta_label = t("cloud.partner_support")
        else:
            cta_label = t("cloud.contact_celerp")
    elif _mode == "celerp_direct":
        cta_label = t("btn.get_connect")
    else:
        cta_label = t("cloud.contact_celerp")

    return Div(
        Div(
            logo("auth-logo"),
            H2(t("page.direct_connections_are_one_at_a_time"),
               style="font-size:18px;"),
            P(
                t("auth.direct_connection_gate_body"),
                cls="auth-subtitle",
                style="text-align:left;",
            ),
            Div(
                A(cta_label,
                  href=safe_url(handoff_url), target="_blank",
                  cls="btn btn--primary"),
                Form(
                    Input(type="hidden", name="email", value=email),
                    Input(type="hidden", name="password", value=password),
                    Input(type="hidden", name="next", value=next_url),
                    Button(t("btn.continue_sign_out_the_other_user"),
                           type="submit",
                           cls="btn btn--secondary"),
                    action="/login-force",
                    method="post",
                    style="display:inline;",
                ),
                style="display:flex;gap:12px;align-items:center;justify-content:center;margin-top:20px;flex-wrap:wrap;",
            ),
            cls="auth-header",
        ),
        cls="onboarding-card",
    )


# Asks the page's Retry address again until Celerp answers there, then opens it. It stays
# while the server cannot be reached: Celerp may restart after a recovery.
_AWAIT_RECOVERY_JS = """
(function () {
  var retry = document.getElementById("await-recovery");
  var timer = setInterval(function () {
    fetch(retry.href, { cache: "no-store", redirect: "manual" }).then(function (r) {
      if (""" + CELERP_ANSWERS_JS + """ || r.type === "opaqueredirect") { clearInterval(timer); retry.click(); }
      else return r.text();  // read to its end, so the request is finished
    }).catch(function () { /* restarting */ });
  }, 2000);
})();
"""


def _login_address(next_url: str) -> str:
    return "/login?" + urlencode({"next": next_url})


def _api_error_page(e: APIError, retry: str = "/login"):
    """The page shown when the API cannot answer a signed-out page: what it said, and Retry.
    While a System Recovery runs, the page opens *retry* by itself once it ends. A page that
    waits for Celerp waits on while the answer carries the header; an interrupted recovery needs
    the person to restart Celerp, so its page is one to open."""
    waiting = api.recovery_running(e)
    title = "system_recovery.title" if waiting else "page.api_unavailable"
    page = auth_shell(
        Div(
            Div(
                logo("auth-logo"),
                H1(t(title), cls="auth-title"),
                P(str(e.detail), cls="auth-subtitle" if waiting else "auth-subtitle text-danger"),
                A(t("btn.retry"), href=safe_url(retry), id="await-recovery" if waiting else None,
                  cls="btn btn--primary mt-md"),
                cls="auth-header",
            ),
            cls="auth-card",
        ),
        *([Script(_AWAIT_RECOVERY_JS)] if waiting else []),
        title=page_title(title),
    )
    if api.recovery_interrupted(e):
        return page
    response = html_response(page, status_code=503 if waiting else 200)
    response.headers[API_UNAVAILABLE_HEADER] = "1"
    return response


def _company_picker_panel(companies: list[dict]) -> FT:
    company_items = [
        Form(
            Button(
                c.get("company_name", ""),
                Span(c.get("role", ""), cls="picker-role"),
                type="submit",
                cls="company-picker-btn",
            ),
            method="post",
            action=f"/switch-company/{c['company_id']}",
            cls="company-picker-item",
        )
        for c in companies
    ]
    return Div(*company_items, cls="company-picker")


_TERMINAL_UNAVAILABLE = "/forgot-password/terminal?reason=unavailable"
_TERMINAL_UNDELIVERABLE = "/forgot-password/terminal?reason=undeliverable"


def _relay_unavailable(e: APIError) -> bool:
    """The API could not reach the relay, as opposed to the API itself being out of reach."""
    return e.status == 503 and (e.data or {}).get("outcome") == "unavailable"


def _email_field(email: str = "") -> FT:
    return Div(Label(t("label.email"), For="email", cls="form-label"),
               Input(type="text", inputmode="email", autocomplete="email", id="email", name="email",
                     value=email, placeholder=t("account.email_placeholder"), autofocus=not email,
                     cls="form-input"),
               cls="form-group")


def _code_field() -> FT:
    return Div(Label(t("recovery.code_label"), For="code", cls="form-label"),
               Input(type="text", inputmode="numeric", autocomplete="one-time-code", id="code", name="code",
                     maxlength="8", autofocus=True, cls="form-input"),
               cls="form-group")


def _recovery_links() -> FT:
    return Div(
        P(A(t("recovery.use_terminal"), href="/forgot-password/terminal", cls="auth-link"), cls="auth-alt-action"),
        P(A(t("auth.back_to_login"), href="/login", cls="auth-link"), cls="auth-footer-text"),
    )


def _above_form(*parts) -> FT:
    """The messages a card shows above its form or button, spaced like a form's fields."""
    parts = [p for p in parts if p]
    return Div(*parts, cls="auth-form mb-md") if parts else ""


def _terminal_block(command: str | None) -> FT:
    """How to reset from a terminal: the command, for the person at this computer, or
    whom to ask, for anyone else, who never sees this computer's folders."""
    if not command:
        return P(t("recovery.terminal_ask"), cls="form-hint")
    return Div(P(t("recovery.terminal_steps"), cls="form-hint"),
               Pre(Code(command), cls="error-detail-box mt-sm"))


def _recovery_start(email: str = "", error: str | None = None) -> FT:
    return Div(
        auth_header(t("recovery.title"), t("recovery.intro")),
        Form(
            flash(error) if error else "",
            P(t("recovery.consent"), cls="form-hint"),
            _email_field(email),
            Button(t("recovery.send_code"), type="submit", cls="btn btn--primary btn--full"),
            method="post", action="/forgot-password", cls="auth-form",
        ),
        _recovery_links(),
        cls="auth-card",
    )


def _recovery_code_form(email: str, handle: str, error: str | None = None, terminal: FT = "") -> FT:
    """The code from the email and the new password. The same page whether or not the
    email is a user here. Both forms carry the visitor's recovery *handle*, so the reset
    and Send a new code act on their own recovery only."""
    held = (Input(type="hidden", name="email", value=email), Input(type="hidden", name="handle", value=handle))
    return Div(
        auth_header(t("recovery.title"), "" if error else t("recovery.code_sent", email=email)),
        _above_form(flash(error) if error else "", terminal),
        Form(
            *held,
            _code_field(),
            Div(Label(t("label.new_password"), For="password", cls="form-label"),
                Input(type="password", id="password", name="password", autocomplete="new-password",
                      cls="form-input"),
                cls="form-group"),
            Div(Label(t("label.confirm_password"), For="confirm", cls="form-label"),
                Input(type="password", id="confirm", name="confirm", autocomplete="new-password",
                      cls="form-input"),
                cls="form-group"),
            Button(t("recovery.reset_password"), type="submit", cls="btn btn--primary btn--full"),
            method="post", action="/forgot-password/reset", cls="auth-form",
        ),
        Form(
            *held,
            Button(t("recovery.send_new_code"), type="submit", cls="btn btn--secondary btn--full"),
            method="post", action="/forgot-password", cls="auth-form mt-sm",
        ),
        P(A(t("auth.change"), href="/forgot-password", cls="auth-link"), cls="auth-footer-text"),
        _recovery_links(),
        cls="auth-card",
    )
