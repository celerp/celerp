# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

"""Celerp UI entrypoint.

Run:
    cd core && PYTHONPATH=. uvicorn ui.app:app --reload --port 8080
"""

from __future__ import annotations

import logging
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from celerp import runtime as _runtime
_runtime.watch_supervisor_pipe()
from celerp.config import settings

# Set log level from settings (LOG_LEVEL env var, default INFO).
# Must happen before uvicorn calls logging.config.dictConfig(), which only
# configures uvicorn.* loggers and leaves the root level untouched.
logging.basicConfig(level=settings.log_level.upper())

# httpx logs every request at INFO; demote to WARNING to keep logs clean.
logging.getLogger("httpx").setLevel(logging.WARNING)

# Suppress noisy access log lines.
# All GET 2xx/3xx lines are suppressed in the UI process - errors still show.
# Patch logging.Logger.handle on the base class: survives uvicorn logger reconfiguration.
_orig_logger_handle = logging.Logger.handle

def _filtered_logger_handle(self, record):
    if self.name == "uvicorn.access":
        try:
            msg = record.getMessage()
            # Keep 4xx/5xx so errors are visible; suppress everything else
            if '" 4' not in msg and '" 5' not in msg:
                return
        except Exception:
            pass
    _orig_logger_handle(self, record)

logging.Logger.handle = _filtered_logger_handle

from fasthtml.common import FastHTML, Beforeware, RedirectResponse
from starlette.staticfiles import StaticFiles
from starlette.requests import Request
from starlette.responses import Response

from ui.config import COOKIE_NAME, REFRESH_COOKIE_NAME, clear_session_cookies, cookie_domain, is_stale_cookie
from ui.security import NoticeMiddleware, hx_redirect
from ui.routes import (
    auth, setup, search, settings, settings_import,
    settings_general, settings_cloud, settings_connectors, settings_payments, notifications, events, stars,
    modules_page, account, commercial, system_update, migrations, company_backup, doctor, firm_view,
    sync_accounts, help, settings_menu, tax_compliance, tax_returns,
)
from fasthtml.common import *
from starlette.responses import PlainTextResponse

from ui.components.encode import html_response, inert_media_type, safe_url

# Public paths that don't require auth
_PUBLIC = {"/login", "/setup", "/logout", "/static", "/health", "/api/labels/preview",
           "/forgot-password"}
# The pages under /setup a signed-in person opens, so a lapsed session renews there as on
# every other page; the rest of /setup is the first run, which has no session yet.
_SIGNED_IN_SETUP = {"/setup/activating", "/setup/cloud", "/setup/company", "/setup/new-company",
                    "/setup/restore-backup/done", "/setup/start-company/restore-backup/done"}


def _under(path: str, prefixes: set[str]) -> bool:
    return any(path == p or path.startswith(p + "/") for p in prefixes)


def _is_public(path: str) -> bool:
    return _under(path, _PUBLIC) and not _under(path, _SIGNED_IN_SETUP)

def _next_qs(req: Request) -> str:
    """'&next=<encoded page>' for a login bounce, so signing back in returns
    the user to the page they were on instead of the dashboard. HTMX fragments
    carry the real browser page in HX-Current-URL; a full-page GET is the page
    itself; other requests carry nothing usable."""
    from urllib.parse import quote, urlsplit
    cur = req.headers.get("hx-current-url")
    if cur:
        parts = urlsplit(cur)
        path = parts.path + (f"?{parts.query}" if parts.query else "")
    elif req.method == "GET":
        path = req.url.path + (f"?{req.url.query}" if req.url.query else "")
    else:
        return ""
    if not path.startswith("/") or path == "/" or path.startswith(("/login", "/logout")):
        return ""
    return "&next=" + quote(path, safe="")


def _auth_guard(req: Request):
    """Redirect unauthenticated requests to login/setup before they reach any route."""
    path = req.url.path
    if _is_public(path):
        return None
    if req.cookies.get(COOKIE_NAME):
        return None
    # An HTMX request follows a 302 and swaps the login page into the fragment (a silent, broken
    # in-page failure). HX-Redirect makes the browser do a real navigation instead.
    if req.headers.get("hx-request"):
        return hx_redirect(f"/login?reason=expired{_next_qs(req)}")
    nxt = _next_qs(req)
    return RedirectResponse(f"/login?{nxt[1:]}" if nxt else "/login", status_code=302)


def _token_needs_refresh(access_token: str) -> bool:
    """Return True if the access token has consumed more than half its lifetime.

    Decodes the JWT payload without signature verification (the API already
    verified it). If decoding fails for any reason, returns False (safe default:
    let the route handler deal with it).
    """
    import base64
    import json as _json
    import time

    try:
        # JWT: header.payload.signature — payload is base64url-encoded
        payload_b64 = access_token.split(".")[1]
        # Pad to a multiple of 4
        padding = 4 - len(payload_b64) % 4
        payload_bytes = base64.urlsafe_b64decode(payload_b64 + "=" * (padding % 4))
        claims = _json.loads(payload_bytes)
        exp = claims.get("exp")
        if not isinstance(exp, (int, float)):
            return False
        now = time.time()
        # iat is not always present; estimate iss time from settings TTL
        from celerp.config import settings as _settings
        total_ttl = int(_settings.access_token_expire_minutes) * 60
        issued_at = exp - total_ttl
        elapsed = now - issued_at
        return elapsed > total_ttl / 2
    except Exception:
        return False


class TokenRefreshMiddleware:
    """Pure ASGI sliding-window JWT refresh middleware.

    Two refresh scenarios handled on every authenticated request:

    1. Access token absent, refresh token present:
       Exchange immediately before the route handler runs (proactive).
       Patches the cookie header in-scope so the route sees a valid token.

    2. Access token present but past half its lifetime (sliding window):
       Exchange after the route handler returns. The route succeeds with the
       current token; the response silently carries fresh cookies.

    In both cases, new cookies are set on the response.
    """

    def __init__(self, app):
        self._app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return

        request = Request(scope, receive)
        path = request.url.path
        if _is_public(path):
            await self._app(scope, receive, send)
            return

        access_token = request.cookies.get(COOKIE_NAME)
        refresh_token = request.cookies.get(REFRESH_COOKIE_NAME)
        new_access: str | None = None
        new_refresh: str | None = None

        # Case 1: no access token — try proactive exchange before route
        if not access_token and refresh_token:
            from ui.api_client import refresh_access_token, APIError as _APIError
            try:
                new_access, new_refresh = await refresh_access_token(refresh_token)
            except _APIError as exc:
                if exc.status == 401:
                    # The refresh credential is dead or revoked, so no session can
                    # be minted: converge to login now and drop the rejected
                    # cookies, rather than letting the route bounce on its own 401.
                    resp = _401_redirect("Refresh token rejected", request)
                    await resp(scope, receive, send)
                    return
                # A transient upstream failure (5xx) is not a revoked session:
                # leave the request unauthenticated and let the route's own guard
                # decide, without discarding a still-usable credential.
            except Exception:
                pass
            else:
                existing = dict(request.cookies)
                existing[COOKIE_NAME] = new_access
                existing[REFRESH_COOKIE_NAME] = new_refresh
                cookie_header = "; ".join(f"{k}={v}" for k, v in existing.items())
                scope["headers"] = [
                    (k, v) for k, v in scope.get("headers", [])
                    if k.lower() != b"cookie"
                ] + [(b"cookie", cookie_header.encode())]

        # A pre-v2 / wrong-type access cookie is rejected outright by the API, so
        # it must converge to login now rather than waiting for its expiry.
        stale_access = bool(access_token) and is_stale_cookie(request)

        # Case 2: access token present and either past half-life or a stale
        # pre-v2 token - exchange it for a v2 pair.
        if not new_access and access_token and refresh_token and (
            _token_needs_refresh(access_token) or stale_access
        ):
            from ui.api_client import refresh_access_token, APIError as _APIError
            try:
                new_access, new_refresh = await refresh_access_token(refresh_token)
            except _APIError as exc:
                if exc.status == 401:
                    # A revoked refresh credential means this session is over even
                    # though the access token has not expired yet: converge to
                    # login and clear the cookies instead of serving on borrowed
                    # time. A transient 5xx keeps the still-valid access cookie.
                    resp = _401_redirect("Refresh token rejected", request)
                    await resp(scope, receive, send)
                    return
            except Exception:
                pass

        # A stale pre-v2 cookie that could not be exchanged is NOT cleared here:
        # the route runs with it, the API rejects it, and the 401 handler
        # (_401_redirect) is the single place that clears the rejected cookies
        # and redirects to login. Clearing on the response here instead would
        # clobber the Set-Cookie of any route that legitimately mints fresh
        # cookies (login, company switch) whenever the incoming cookie happened
        # to be stale.

        if new_access and new_refresh:
            from ui.config import ACCESS_COOKIE_MAX_AGE, REFRESH_COOKIE_MAX_AGE, session_cookie_secure
            domain = cookie_domain(request)
            # Sliding-refresh cookies follow the same transport rule as normal
            # issuance, so a refresh over direct HTTP is not silently Secured.
            secure = session_cookie_secure(request)

            def _make_set_cookie(name, value, http_only, max_age_, secure, samesite):
                parts = [f"{name}={value}", f"Max-Age={max_age_}", f"SameSite={samesite}", "Path=/"]
                if http_only:
                    parts.append("HttpOnly")
                if secure:
                    parts.append("Secure")
                if domain:
                    parts.append(f"Domain={domain}")
                return "; ".join(parts)

            extra_cookies = [
                _make_set_cookie(COOKIE_NAME, new_access, True, ACCESS_COOKIE_MAX_AGE, secure, "lax"),
                _make_set_cookie(REFRESH_COOKIE_NAME, new_refresh, True, REFRESH_COOKIE_MAX_AGE, secure, "lax"),
            ]

            session_cookie = f"{COOKIE_NAME}=".encode()

            async def send_with_cookies(message):
                if message["type"] == "http.response.start":
                    headers = list(message.get("headers", []))
                    # A route that opened another session (company switch, a restored
                    # company, login) set its own cookies; the refreshed old session
                    # must not follow them, or the browser keeps the old one.
                    if not any(k.lower() == b"set-cookie" and v.startswith(session_cookie) for k, v in headers):
                        for cookie_val in extra_cookies:
                            headers.append((b"set-cookie", cookie_val.encode()))
                    message = {**message, "headers": headers}
                await send(message)

            await self._app(scope, receive, send_with_cookies)
        else:
            await self._app(scope, receive, send)


async def _close_ui_api_client() -> None:
    """Close the shared bounded httpx pool the UI uses to reach the API, so its
    connections are released cleanly on shutdown rather than left to the event loop."""
    from ui.api_client import close_shared_client
    await close_shared_client()


_version_fence = None


def _join_version_fence() -> None:
    """Hold this version's database fence while the UI runs: it writes to the
    database directly, so another Celerp version must not run alongside it
    (celerp.migrations.compatibility)."""
    global _version_fence
    from celerp.config import settings as _settings
    from celerp.db_url import sync_url
    from celerp.migrations.compatibility import Fence
    try:
        _version_fence = Fence.join(sync_url(_settings.database_url))
    except Exception as exc:
        print(f"\n{exc}\n", file=sys.stderr)
        sys.exit(1)
    from celerp.db import engine, lifecycle_engine
    _version_fence.guard(engine, lifecycle_engine)


def _report_module_stops() -> None:
    """A module that failed here stops in the API process too. Written at
    startup, through the fence this process has just joined."""
    if _admission is not None:
        from celerp.modules.outcome import report_stopped
        report_stopped(_version_fence, _api_record)


def _release_version_fence() -> None:
    if _version_fence is not None:
        _version_fence.release()


def _cleanup_import_stages() -> None:
    """Remove expired staged import files at startup, so they do not linger on
    an installation where nobody imports again."""
    from celerp.services.import_stage import cleanup_expired
    try:
        cleanup_expired()
    except OSError:
        logging.getLogger(__name__).exception("Could not clean up staged import files at startup")


_REQUEST_SCOPE_KEY = "celerp.ui.request"


def _keep_request(req) -> None:
    """Keep the request in its scope, so CloseFormMiddleware can close its form."""
    req.scope[_REQUEST_SCOPE_KEY] = req


app = FastHTML(
    before=[_keep_request,
            Beforeware(_auth_guard, skip=[r"/login", r"/login-force", r"/setup.*", r"/logout", r"/static/.*", r"/health"])],
    secret_key=os.environ.get("JWT_SECRET", "dev-secret"),
    on_startup=[_join_version_fence, _report_module_stops, _cleanup_import_stages],
    on_shutdown=[_close_ui_api_client, _release_version_fence],
)



class ModuleGateMiddleware:
    """Pure ASGI middleware: a module's pages answer only for a company that
    uses the module. Inside TokenRefreshMiddleware, so it reads the refreshed
    token."""

    def __init__(self, app):
        self._app = app

    async def __call__(self, scope, receive, send):
        from celerp.modules.loader import route_module
        module = route_module(scope) if scope["type"] == "http" else None
        if module is None:
            await self._app(scope, receive, send)
            return
        request = Request(scope, receive)
        refusal = await _module_refusal(request, module)
        await (refusal or self._app)(scope, receive, send)


async def _module_refusal(request: Request, module: str) -> Response | None:
    import ui.api_client as api
    token = request.cookies.get(COOKIE_NAME)
    if not token:
        return _auth_guard(request)
    from ui.components.shell import minimal_shell, page_header
    from ui.i18n import t
    try:
        company = await api.get_company(token)
    except _APIError as exc:
        if exc.status == 401:
            return _401_redirect(str(exc.detail or ""), request)
        # Celerp could not say whether the module is on: report that, never "off".
        # No company was read, so the page carries no menu built from guesses.
        page = minimal_shell(
            page_header(t("page.api_unavailable")),
            Div(P(str(exc.detail or ""), cls="flash flash--error"),
                A(t("btn.retry"), href=safe_url(str(request.url.replace(scheme="", netloc=""))), cls="btn btn--primary"),
                cls="content-area"),
            title=t("page.api_unavailable"),
            request=request,
        )
        return html_response(page, status_code=exc.status)
    from celerp.modules.loader import reads_when_off
    if reads_when_off(request.scope, module):
        return None
    from ui.components.module_off import module_off_page
    return await module_off_page(request, module, company)


app.add_middleware(ModuleGateMiddleware)
app.add_middleware(NoticeMiddleware)


def _body_refusal(request: Request, status_code: int, detail: str) -> Response:
    """The UI's answer to a body the API's limits refuse, given before the body is read:
    a toast for an htmx request, otherwise a page with the reason and a way back."""
    from urllib.parse import urlsplit
    from ui.components.shell import minimal_shell, toast_header
    from ui.i18n import t
    if request.headers.get("hx-request"):
        return Response(status_code=status_code, headers=toast_header(detail, "error"))
    back = urlsplit(request.headers.get("referer") or "/")
    page = minimal_shell(
        Div(P(detail, cls="flash flash--error"),
            A(t("btn.back"), href=safe_url(back.path + (f"?{back.query}" if back.query else "")), cls="btn btn--primary"),
            cls="content-area"),
        title=detail, request=request,
    )
    return html_response(page, status_code=status_code)


async def _upload_sender(request: Request) -> Response | None:
    """The check the page behind a lifted or raised body limit runs on its caller
    (ui.security.upload_sender), before the body is read. A path with no check named
    takes nothing over the one limit."""
    from ui.i18n import t
    from ui.security import upload_sender_of
    check = upload_sender_of(request.url.path)
    if check is None:
        return _body_refusal(request, 413, t("error.upload_too_large"))
    return await check(request)


from celerp.middleware import MaxBodySizeMiddleware  # noqa: E402

# Inside I18nMiddleware, so the refusal is in the reader's language, and inside the session
# refresh, so an upload's sender is checked on the renewed session, still before its body.
app.add_middleware(MaxBodySizeMiddleware, refuse=_body_refusal, sender=_upload_sender)
app.add_middleware(TokenRefreshMiddleware)


# ── i18n middleware: set context language per request ───────────────────────────

from ui.i18n import I18nMiddleware  # noqa: E402

app.add_middleware(I18nMiddleware)


class CommercialMirrorMiddleware:
    """Pure ASGI middleware: before each request, bring this process's commercial
    context up to the one the API persisted. The UI never receives the relay push,
    so without this every partner-managed choice here (the Enterprise mark, the
    partner's offers in place of direct prices) would read the neutral default."""

    def __init__(self, app):
        self._app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            from celerp.gateway.state import mirror_stored_commercial_context
            mirror_stored_commercial_context()
        await self._app(scope, receive, send)

app.add_middleware(CommercialMirrorMiddleware)


class NoStorePagesMiddleware:
    """Pure ASGI middleware: HTML responses carry Cache-Control: no-store unless the
    route set its own, so Back never shows a page cached for another company or user."""

    def __init__(self, app):
        self._app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return

        async def _send(message):
            if message["type"] == "http.response.start":
                headers = message.get("headers", [])
                names = {k.lower() for k, _ in headers}
                ctype = next((v for k, v in headers if k.lower() == b"content-type"), b"")
                if ctype.startswith(b"text/html") and b"cache-control" not in names:
                    message["headers"] = [*headers, (b"cache-control", b"no-store")]
            await send(message)

        await self._app(scope, receive, _send)

app.add_middleware(NoStorePagesMiddleware)


class CloseFormMiddleware:
    """Pure ASGI middleware: close the form a page request carried once the request is
    answered. Every route reads its parameters from the form, and nothing else closes it,
    so each uploaded file would stay open in a temporary file until garbage collection."""

    def __init__(self, app):
        self._app = app

    async def __call__(self, scope, receive, send):
        try:
            await self._app(scope, receive, send)
        finally:
            request = scope.pop(_REQUEST_SCOPE_KEY, None)
            if request is not None:
                await request.close()

app.add_middleware(CloseFormMiddleware)

# Added after every middleware that calls the API, so each of those calls names its visitor too.
from ui.api_client import CallerMiddleware  # noqa: E402

app.add_middleware(CallerMiddleware)

# ── Error handlers ─────────────────────────────────────────────────────────────

async def ui_404_handler(request: Request, exc) -> Response:
    from ui.components.shell import base_shell, page_header
    from ui.i18n import t
    from fasthtml.common import A, Div, P
    page = await base_shell(
        page_header(t("error.page_not_found")),
        Div(
            P(t("error.page_not_found_body"), cls="flash flash--error"),
            A(t("error.go_to_settings"), href="/settings", cls="btn btn--primary"),
            cls="content-area",
        ),
        title=t("error.not_found_title"),
        request=request,
    )
    return html_response(page, status_code=404)

app.exception_handlers[404] = ui_404_handler


async def ui_500_handler(request: Request, exc) -> Response:
    import logging as _logging
    _logging.getLogger(__name__).error("UI 500: %s", exc, exc_info=True)
    from ui.components.shell import base_shell, page_header
    from ui.i18n import t
    from fasthtml.common import A, Div, P
    page = await base_shell(
        page_header(t("error.something_went_wrong")),
        Div(
            P(t("error.unexpected_error_body"), cls="flash flash--error"),
            A(t("error.back_to_dashboard"), href="/", cls="btn btn--primary"),
            cls="content-area",
        ),
        title=t("error.server_error_title"),
        request=request,
    )
    return html_response(page, status_code=500)

app.exception_handlers[500] = ui_500_handler


from ui.api_client import APIError as _APIError
from ui.routes.reports import CompanySettingsUnavailable as _CompanySettingsUnavailable
from starlette.responses import RedirectResponse as _RR


async def ui_company_settings_unavailable_handler(request: Request, exc) -> Response:
    """A page that needs the company's timezone or fiscal year could not read them.

    Say so, with a way to try again, rather than showing dates worked out from a guess.
    An htmx request gets the message as its error text, which the shell shows in its
    error banner; the user retries the same action.
    """
    from ui.i18n import t
    message = t("error.company_settings_unavailable")
    if request.headers.get("hx-request"):
        return PlainTextResponse(message, status_code=503)
    from ui.components.shell import base_shell, page_header
    from fasthtml.common import A, Button, Div, P
    page = await base_shell(
        page_header(t("error.company_settings_unavailable_title")),
        Div(
            P(message, cls="flash flash--error"),
            Div(
                A(t("btn.retry"), href=safe_url(str(request.url)), cls="btn btn--primary"),
                Button(t("label.back"), type="button", onclick="history.back()", cls="btn btn--secondary"),
                cls="flex-row",
            ),
            cls="content-area",
        ),
        title=t("error.company_settings_unavailable_title"),
        request=request,
    )
    return html_response(page, status_code=503)


def _401_redirect(detail: str, request: Request | None = None):
    """Build a /login redirect from a 401 detail string and clear the rejected
    session cookies.

    detail may be bare 'Session expired' or 'Session expired|<ip>' (force-login).
    Any other detail is treated as a generic expiry. For an HTMX request, return HX-Redirect so the
    browser navigates instead of swapping the login page into the fragment that fired the request.

    The rejected access and refresh cookies are deleted on the response so a
    stale or pre-v2 token cannot drive an endless refresh/redirect loop.
    """
    if detail.startswith("Session expired"):
        parts = detail.split("|", 1)
        ip = parts[1] if len(parts) == 2 else ""
        params = f"reason=evicted&by={ip}" if ip else "reason=evicted"
    else:
        params = "reason=expired"
    url = f"/login?{params}{_next_qs(request) if request is not None else ''}"
    if request is not None and request.headers.get("hx-request"):
        resp = hx_redirect(url)
    else:
        resp = _RR(url, status_code=302)
    clear_session_cookies(resp, request)
    return resp


async def ui_401_handler(request: Request, exc):
    """Redirect HTTPException 401s to /login."""
    return _401_redirect(getattr(exc, "detail", "") or "", request)


async def ui_api_error_handler(request: Request, exc: _APIError):
    """An API failure a route let through: 401 signs in again, 403 lands on the
    dashboard's no-access notice (as a page gate refusal does), 404 is the not-found
    page, anything else the 500 page. A route never renders a record it could not read.
    The Connect session gate's 401 is no ended sign-in (signed_out): signing in again
    would land back on the same refusal."""
    from ui.api_client import signed_out
    if signed_out(exc):
        return _401_redirect(str(exc.detail or ""), request)
    if exc.status == 403:
        from ui.security import not_permitted_redirect
        return not_permitted_redirect(request)
    if exc.status == 404:
        return await ui_404_handler(request, exc)
    raise exc


app.exception_handlers[401] = ui_401_handler
app.exception_handlers[_APIError] = ui_api_error_handler
app.exception_handlers[_CompanySettingsUnavailable] = ui_company_settings_unavailable_handler


_static_dir = os.path.join(os.path.dirname(__file__), "static")

# Proxy /static/attachments/* to the API server (API and UI serve /static from different dirs)
@app.route("/static/attachments/{path:path}")
async def proxy_attachment(request: Request, path: str) -> Response:
    # A dumb authenticated byte proxy: it forwards the caller's bearer token to
    # the API, which scopes the request to the token's own company and refuses
    # any other tenant's path. Tenant authorization is never decided here off the
    # unsigned cookie; this route only requires that a session cookie is present.
    token = request.cookies.get(COOKIE_NAME)
    if not token:
        return RedirectResponse("/login", status_code=302)
    import ui.api_client as api
    # Attachments can be large binaries, so they ride the small bulk transport and
    # never contend with interactive page traffic for a connection.
    async with api._local_client(token=token, timeout=30.0, follow_redirects=False, bulk=True) as c:
        r = await c.get(f"/static/attachments/{path}")
    return Response(content=r.content, media_type=inert_media_type(r.headers.get("content-type", "application/octet-stream")),
                    status_code=r.status_code)

@app.route("/company-logo/{name}")
async def proxy_company_logo(request: Request, name: str) -> Response:
    # The API reads the logo of the session's own company. ``name`` makes the address change when
    # the logo does, so a browser keeps what it got; a page from before a change or a company
    # switch asks under the old name, and that answer is not kept.
    token = request.cookies.get(COOKIE_NAME)
    if not token:
        return RedirectResponse("/login", status_code=302)
    import ui.api_client as api
    content, media_type, current = await api.get_company_logo(token)
    return Response(content, media_type=inert_media_type(media_type),
                    headers={"Cache-Control": "private, max-age=86400" if name == current else "no-store", "X-Content-Type-Options": "nosniff"})

@app.route("/static/try-again/{lang}.js")
async def try_again_pattern_js(request: Request, lang: str) -> Response:
    # Versioned by content in its address (client_scripts), so it is kept for good, but only
    # under the version of what it serves: an address from before a restart gets it uncached.
    from ui.components.shell import try_again_script, try_again_version
    from ui.i18n import available_langs
    if lang not in available_langs():
        return Response(status_code=404)
    current = request.query_params.get("v") == try_again_version(lang)
    return Response(try_again_script(lang), media_type="application/javascript",
                    headers={"Cache-Control": "public, max-age=31536000, immutable" if current else "no-store"})

app.mount("/static", StaticFiles(directory=_static_dir), name="static")

# Correct a bundled-dir first entry so the UI lists imports from the writable drop-in;
# an unset MODULE_DIR (a bare dev run) means the bundled trees.
from celerp.modules.loader import with_writable_module_dir as _with_writable_module_dir
os.environ["MODULE_DIR"] = _with_writable_module_dir(os.environ.get("MODULE_DIR"))
_MODULE_DIR = os.environ["MODULE_DIR"]

# Determine enabled modules from env (set by cli.py _config_to_env).
# Fall back to config.toml when env is absent (e.g. Electron binary restart, a dev run).
_ENABLED_MODULES: set[str] = set(
    m.strip() for m in os.environ.get("ENABLED_MODULES", "").split(",") if m.strip()
)
if not _ENABLED_MODULES and _MODULE_DIR:
    try:
        from celerp.config import read_config as _read_config
        _cfg = _read_config()
        _ENABLED_MODULES = set(_cfg.get("modules", {}).get("enabled") or [])
    except Exception:
        pass

# The API process decides which modules run. Offer only the ones it reports as
# running; every other enabled module, and anything depending on it, is skipped
# with the API's reason. Blocks until the API has finished starting.
_admission = None
_OFFERED_MODULES: set[str] = set()
if _MODULE_DIR and _ENABLED_MODULES:
    from celerp.config import settings as _settings
    from celerp.modules.outcome import admission_as_reported, reported_by_api
    from ui.config import API_BASE as _API_BASE
    _api_record = reported_by_api(_API_BASE, _settings.database_url)
    _admission = admission_as_reported(_MODULE_DIR, _ENABLED_MODULES, _api_record)
    _OFFERED_MODULES = {m.name for m in _admission.admitted}

# Kernel UI routes — always registered
for mod in (auth, setup, search, settings, settings_import,
            settings_general, settings_cloud, settings_connectors, settings_payments,
            notifications, events, stars, modules_page, account, commercial, system_update, doctor,
            firm_view, sync_accounts, help, settings_menu, tax_compliance, tax_returns):
    mod.setup_routes(app)
migrations.migrations_routes(app)
company_backup.company_backup_routes(app)

import importlib as _importlib

# The modules folded into core (AI, backup, connectors) are wired here, not by the module
# loader, so they are always present and cannot be replaced by a user-supplied module.
# Mirrors the API wiring in main.py.
from pathlib import Path as _Path

from celerp.modules.loader import register_core_folded_slots

_default_modules = _Path(__file__).resolve().parent.parent / "default_modules"
register_core_folded_slots(_default_modules)
if str(_default_modules / "celerp-ai") not in sys.path:
    sys.path.insert(0, str(_default_modules / "celerp-ai"))
_importlib.import_module("celerp_ai.ui_routes").setup_ui_routes(app)

# Register UI routes from the loaded modules.
if _admission is not None:
    from celerp.modules.loader import load_all, register_ui_routes
    _ui_loaded = load_all(_MODULE_DIR, _ENABLED_MODULES, admission=_admission)
    register_ui_routes(app, _ui_loaded)

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("ui.app:app", host="0.0.0.0", port=8080, reload=True)

# Debug proxy routes — only registered when CELERP_DEBUG=1
# Proxies /debug/* to the API with the logged-in user's bearer token.
# Visit http://localhost:8080/debug/pool, /debug/sse, /debug/caches in the browser.
if os.environ.get("CELERP_DEBUG") == "1":
    from starlette.responses import JSONResponse as _JSONResponse
    import ui.api_client as _api
    import time as _time
    import uuid as _uuid

    _ui_slow_requests: list[dict] = []
    _UI_SLOW_THRESHOLD_S = 5.0
    _UI_MAX_SLOW = 50

    class _UISlowMiddleware:
        def __init__(self, app):
            self._app = app
        async def __call__(self, scope, receive, send):
            if scope["type"] != "http":
                await self._app(scope, receive, send)
                return
            path = scope.get("path", "")
            started = _time.monotonic()
            await self._app(scope, receive, send)
            elapsed = _time.monotonic() - started
            if elapsed >= _UI_SLOW_THRESHOLD_S:
                _ui_slow_requests.append({
                    "path": path,
                    "method": scope.get("method", ""),
                    "duration_s": round(elapsed, 2),
                })
                if len(_ui_slow_requests) > _UI_MAX_SLOW:
                    del _ui_slow_requests[:-_UI_MAX_SLOW]

    app.add_middleware(_UISlowMiddleware)
    def _make_debug_proxy(path: str):
        async def _proxy(request: Request):
            token = request.cookies.get(COOKIE_NAME)
            if not token:
                return _JSONResponse({"error": "not authenticated"}, status_code=401)
            try:
                async with _api._local_client(token, timeout=10.0, follow_redirects=False) as c:
                    r = await c.get(path)
                    return _JSONResponse(r.json(), status_code=r.status_code)
            except Exception as exc:
                return _JSONResponse({"error": str(exc)}, status_code=503)
        return _proxy

    for _debug_path in ("/debug/pool", "/debug/sse", "/debug/caches", "/debug/requests", "/debug/slow"):
        app.get(_debug_path)(_make_debug_proxy(_debug_path))

    async def _ui_slow_handler(request: Request):
        return _JSONResponse({
            "threshold_s": _UI_SLOW_THRESHOLD_S,
            "count": len(_ui_slow_requests),
            "requests": list(reversed(_ui_slow_requests)),
        })
    app.get("/debug/ui-slow")(_ui_slow_handler)
