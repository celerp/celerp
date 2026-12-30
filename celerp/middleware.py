# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1

from __future__ import annotations

import json
import logging
import re
import time
from contextvars import ContextVar
from dataclasses import dataclass, field

from sqlalchemy import event
from sqlalchemy.engine import Engine

from fastapi import HTTPException
from starlette.requests import Request
from starlette.types import ASGIApp, Receive, Scope, Send

# Imported at module level so tests can patch celerp.middleware.is_draining
# and celerp.middleware.get_session_ctx
from celerp.db import get_session_ctx
from celerp.error_body import error_response
from celerp.held_back import HeldBack, held_back
from celerp.services.money import typed_float
from celerp.services.runtime_state import is_draining
from ui.i18n import t
from ui.routes.auth import IMPORT_BACKUP


logger = logging.getLogger(__name__)


class SecurityHeadersMiddleware:
    """Pure ASGI middleware - avoids BaseHTTPMiddleware body_stream CancelledError on shutdown."""

    _HEADERS = [
        (b"x-content-type-options", b"nosniff"),
        (b"x-frame-options", b"DENY"),
        (
            b"content-security-policy",
            b"default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; font-src 'self'; connect-src 'self'",
        ),
        (b"referrer-policy", b"strict-origin-when-cross-origin"),
        (b"permissions-policy", b"geolocation=(), camera=(), microphone=()"),
    ]

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        existing_keys: set[bytes] = set()

        async def send_with_headers(message: dict) -> None:
            if message["type"] == "http.response.start":
                existing_keys.update(k.lower() for k, _ in message.get("headers", []))
                extra = [(k, v) for k, v in self._HEADERS if k not in existing_keys]
                message = dict(message)
                message["headers"] = list(message.get("headers", [])) + extra
            await send(message)

        await self.app(scope, receive, send_with_headers)


# The request-body limit both the API and the UI apply; one source for the number.
MAX_BODY_BYTES = 10 * 1024 * 1024

# The one upload policy: the paths that take more than the one limit and how much each
# may carry. Each of these routes checks its caller before it reads the body; the UI pages
# that hand their upload to one of them are listed beside it and take the same limit.
#
# A whole-installation restore takes no cap: it is the installation's own archive (DB +
# files), inherently large, open to the installation owner or, before anyone is set up,
# to the holder of the setup code. The migration uploads (a scan or an export-set check in
# every wizard, and the several-companies upload) stream to disk under the scan store's own
# per-file and total caps. A login with no company signs its upload with the email and
# password in the form itself, so its wizard pages cannot check the caller before the body
# and take the one limit (its API route reads them from the request's own header first).
_UNCAPPED = (
    "/backup/import", "/backup/import-bootstrap", "/migrations/bootstrap/scan", "/migrations/scan",
    "/migrations/start-company/scan", "/migrations/several",
    IMPORT_BACKUP, "/setup/migrate/scan", "/setup/new-company/migrate/scan",
    "/setup/migrate/check", "/setup/new-company/migrate/check", "/setup/new-company/migrate/several",
)
# A bulk attachment archive is taken up to the total its files may unpack to.
_BULK_ARCHIVE = ("/items/files/bulk", "/items/attachments/bulk", "/settings/bulk-attach")
# A company backup, which carries the company's attachment files, is staged under its own
# total cap; the UI's restore pages send theirs to the same reads.
_COMPANY_ARCHIVE = (
    "/company-backups/read", "/company-backups/bootstrap/read", "/company-backups/start-company/read",
    "/restore-backup/read",
)
_MULTIPART_FRAMING = 256 * 1024
# A table of items, contacts, documents or lists is taken up to the size the table reader takes.
_TABLE_FILE = ("/inventory/import/preview", "/crm/import/contacts/preview", "/docs/import/preview",
               "/lists/import/preview")
# The item rows read from such a file go to the API in one request, each value beside its column's name.
_TABLE_ROWS = ("/items/import/rows", "/items/import/rows/preview")
_ROWS_PER_FILE_BYTE = 4
# One file attached to a record takes the per-file attachment limit, on the API route that
# stores it (a connected company's included) and on each UI page that hands it there. A
# new attachment route joins this list; its route reads the form only after its caller checks.
_ATTACHMENT_ROUTES = (
    "/docs/{id}/files", "/lists/{id}/files", "/items/{id}/files", "/items/{id}/attachments",
    "/crm/contacts/{id}/files", "/fixed-assets/api/assets/{id}/files", "/fixed-assets/api/maintenance/{id}/files",
    "/fixed-assets/api/classes/{id}/valuer-report", "/accounting/reconciliation/{id}/lines/{id}/attach",
    "/fixed-assets/api/mine/{id}/problems",
    # UI pages
    "/api/items/{id}/thumbnail", "/api/items/{id}/workflow-section", "/contacts/{id}/files",
    "/finance/company-files", "/fixed-assets/assets/{id}/files", "/fixed-assets/maintenance/{id}/files",
    "/fixed-assets/classes/{id}/revalue/report", "/fixed-assets/mine/{id}/problems",
)
_ATTACHMENT_FILE = re.compile("|".join(re.escape(r).replace(re.escape("{id}"), "[^/]+") for r in _ATTACHMENT_ROUTES))


def body_limit(path: str, default: int = MAX_BODY_BYTES, method: str = "POST") -> int | None:
    """The most bytes a request body to *path* may carry, ``None`` for no cap. Every upload is
    a POST: any other method on the same path (a page that reads what the upload changes)
    takes the one limit."""
    if method != "POST":
        return default
    if path.endswith(_UNCAPPED):
        return None
    if path.endswith(_BULK_ARCHIVE):
        from celerp.services.attachments import MAX_BULK_ARCHIVE_BYTES
        return MAX_BULK_ARCHIVE_BYTES + _MULTIPART_FRAMING
    if path.endswith(_COMPANY_ARCHIVE):
        from celerp.services.company_backup import MAX_UPLOAD_BYTES
        return MAX_UPLOAD_BYTES + _MULTIPART_FRAMING
    if path in _TABLE_FILE or path in _TABLE_ROWS:
        from celerp.importers.tabular import MAX_TABLE_BYTES
        return MAX_TABLE_BYTES + _MULTIPART_FRAMING if path in _TABLE_FILE else MAX_TABLE_BYTES * _ROWS_PER_FILE_BYTE
    if _ATTACHMENT_FILE.fullmatch(path):
        from celerp.services.attachments import MAX_FILE_BYTES
        return MAX_FILE_BYTES + _MULTIPART_FRAMING
    return default


def over_the_one_limit(path: str, default: int = MAX_BODY_BYTES, method: str = "POST") -> bool:
    """Whether *method* on *path* takes a body larger than *default*: no cap, or a raised one."""
    limit = body_limit(path, default, method)
    return limit is None or limit > default


class MaxBodySizeMiddleware:
    """Pure ASGI middleware - rejects request bodies larger than the limit.

    A declared Content-Length over the limit is refused before the app runs. A
    body sent without one (chunked) is counted as it streams: once it passes the
    limit the app sees the client as gone and the response is a 413. Nothing is
    buffered here, so streaming responses (CSV exports, SSE) are unaffected.
    ``refuse(request, status, text)`` builds the refusal: the API answers JSON, the
    UI a page or a toast. ``sender(request)``, when given, runs before the app on
    every upload whose limit is lifted or raised and answers a refusal (or None to go
    on): the app may parse the whole body before any route code runs, so a route
    that takes more than the one limit learns who sends it here, first.
    """

    def __init__(self, app: ASGIApp, max_body_size_bytes: int = MAX_BODY_BYTES, refuse=error_response,
                 sender=None) -> None:
        self.app = app
        self.max_body_size_bytes = int(max_body_size_bytes)
        self.refuse = refuse
        self.sender = sender

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path, method = scope.get("path", ""), scope.get("method", "")
        limit = body_limit(path, self.max_body_size_bytes, method)
        cl = dict(scope.get("headers", [])).get(b"content-length")
        if limit is not None and cl is not None:
            try:
                if int(cl) > limit:
                    await self.refuse(Request(scope), 413, t("error.upload_too_large"))(scope, receive, send)
                    return
            except ValueError:
                await self.refuse(Request(scope), 400, t("error.invalid_content_length"))(scope, receive, send)
                return
        if self.sender is not None and over_the_one_limit(path, self.max_body_size_bytes, method):
            if (answer := await self.sender(Request(scope, receive))) is not None:
                await answer(scope, receive, send)
                return
        if limit is None:
            await self.app(scope, receive, send)
            return

        received = 0
        too_large = False
        started = False

        async def counted_receive() -> dict:
            nonlocal received, too_large
            if too_large:
                return {"type": "http.disconnect"}
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    too_large = True
                    return {"type": "http.disconnect"}
            return message

        async def guarded_send(message: dict) -> None:
            nonlocal started
            if too_large and not started:
                return  # the 413 below replaces whatever the app answered
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, counted_receive, guarded_send)
        except Exception:
            if not too_large:
                raise
        if too_large and not started:
            await self.refuse(Request(scope), 413, t("error.upload_too_large"))(scope, receive, send)


class SlidingTokenRefreshMiddleware:
    """Pure ASGI sliding-window JWT refresh for Bearer token (API) clients.

    On every successful (2xx) authenticated response, if the Bearer token is
    past half its lifetime, issue a fresh access token and include it in the
    ``X-Refreshed-Token`` response header. The client should replace its stored
    token with this value to maintain a sliding session.

    No-op when:
    - No Authorization: Bearer header is present
    - Token decode fails (invalid/expired - the route handler already rejected it)
    - Response status >= 300 (redirects, errors)
    - Token has not yet consumed half its TTL
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = dict(scope.get("headers", []))
        auth = headers.get(b"authorization", b"").decode("latin-1")
        token = auth[len("Bearer "):] if auth.startswith("Bearer ") else None

        status_holder: list[int] = []

        async def send_with_refresh(message: dict) -> None:
            if message["type"] == "http.response.start":
                status_holder.append(message["status"])
                if message["status"] < 300 and token:
                    refreshed = await _refresh_bearer_validated(token)
                    if refreshed:
                        message = dict(message)
                        message["headers"] = list(message.get("headers", [])) + [
                            (b"x-refreshed-token", refreshed.encode("latin-1"))
                        ]
            await send(message)

        await self.app(scope, receive, send_with_refresh)


def _past_half_life(exp: object) -> bool:
    """True when a token with expiry *exp* (unix seconds) is past half its TTL."""
    if not isinstance(exp, (int, float)):
        return False
    from celerp.config import settings
    capped_minutes = min(int(settings.access_token_expire_minutes), 24 * 60)
    total_ttl = capped_minutes * 60
    issued_at = exp - total_ttl
    return (time.time() - issued_at) > total_ttl / 2


async def _refresh_bearer_validated(token: str) -> str | None:
    """The request-path sliding refresh: return a freshly signed access token, or
    None when the bearer must not be re-minted.

    This runs at the ASGI layer BEFORE any route dependency, so it establishes DB
    authority itself rather than trusting that a route validated the token:

    - Fully validate the bearer via ``validate_access_token`` (signature, v2
      contract, access type, active user + membership, company-active rule, and
      exact per-user nonce). A forged, refresh-typed, revoked, or expired token
      raises and is never re-minted.
    - Only when it validates and is past half-life, re-mint through the single
      issuance point, reusing the original JTI so the session slot is not
      duplicated. The role comes from current DB membership (``ctx.role``), never
      the token claim, so a demoted user's refreshed token reflects the demotion.

    Fails closed: any DB or validation error yields no refreshed token.
    """
    from celerp.credentials import issue_token_pair
    from celerp.services.auth import validate_access_token

    try:
        async with get_session_ctx() as s:
            try:
                ctx = await validate_access_token(s, token)
            except HTTPException:
                return None
            if not _past_half_life(ctx.claims.get("exp")):
                return None
            # Sliding refresh is a continuation of the authenticated session:
            # pass the snonce it validated on so a concurrent revocation cannot
            # be jumped over (the reused JTI would otherwise re-register onto the
            # newer generation).
            pair = await issue_token_pair(
                s,
                user=ctx.user,
                company_id=ctx.company.id,
                jti=ctx.claims["jti"],
                expected_snonce=ctx.snonce,
            )
            return pair["access_token"]
    except Exception:
        return None


def log_unhandled_exception(request: Request, exc: Exception) -> None:
    logger.exception(
        json.dumps(
            {
                "event": "unhandled_exception",
                "method": request.method,
                "path": request.url.path,
                "query": request.url.query,
                "client": request.client.host if request.client else None,
            }
        ),
        exc_info=exc,
    )


_WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
_DRAIN_BYPASS_PREFIXES = ("/__celerp/", "/health")
# What still changes while the stored records are not current: signing in and out,
# reading notices, enabling or installing the module that holds them back, updating
# Celerp, and the repairs that bring them current. Nothing here changes a business record:
# the doctor is allowed for its report, and refuses its repairs itself (run_doctor).
_HELD_BACK_ALLOWED_PREFIXES = ("/auth/", "/notifications", "/companies/me/modules/", "/system/restart",
                               "/system/update", "/ledger/rebuild", "/admin/doctor")
_HELD_BACK_REFUSED_SUFFIXES = ("/purge-data",)


def _refused_while_held_back(scope: Scope, path: str) -> HeldBack | None:
    """Why a change to records is refused: the last start could not bring them current."""
    cause = held_back(scope.get("app"))
    if cause is None or (path.startswith(_HELD_BACK_ALLOWED_PREFIXES)
                         and not path.endswith(_HELD_BACK_REFUSED_SUFFIXES)):
        return None
    return cause


class DrainMiddleware:
    """Return 503 on write requests while the cluster is draining, or while the last
    start could not bring the stored records current (``app.state.data_current``).

    Reads the drain flag from ``SystemRuntimeState`` on every write request.
    Fails open (passes the request through) if the DB is unreachable so that
    a DB hiccup doesn't hard-block all mutations.

    Safe paths (bypass): /__celerp/*, /health. While the records are not current,
    only the sign-in, notice, module, update and repair paths above still accept writes.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        method = scope.get("method", "")
        path = scope.get("path", "")
        if method not in _WRITE_METHODS or any(path.startswith(p) for p in _DRAIN_BYPASS_PREFIXES):
            await self.app(scope, receive, send)
            return

        if (cause := _refused_while_held_back(scope, path)) is not None:
            await error_response(Request(scope), 503, cause.refusal())(scope, receive, send)
            return

        try:
            async with get_session_ctx() as s:
                draining = await is_draining(s)
        except Exception:
            draining = False  # fail open

        if draining:
            response = error_response(Request(scope), 503, t("error.maintenance"), headers={"Retry-After": "10"})
            await response(scope, receive, send)
            return

        await self.app(scope, receive, send)


class _Token(str):
    """A NaN or Infinity token of a JSON body, kept as written until its field is known."""


def _non_finite(value, where: str = "") -> tuple[str, str] | None:
    """The field and token of the first NaN or Infinity token in a parsed JSON body, or None."""
    if isinstance(value, _Token):
        return where, value
    items = value.items() if isinstance(value, dict) else enumerate(value) if isinstance(value, list) else ()
    for key, item in items:
        if found := _non_finite(item, f"{where}.{key}" if where else str(key)):
            return found
    return None


class OlderStockMiddleware:
    """Read a write request's body once: refuse a number in it that a float would change, then
    run the request, once more after placing older stock it was refused for.

    A JSON body's numbers are read from their text (money.typed_float) before any route reads
    them as floats, so a figure no float keeps exactly (99999999999999.99) is refused naming it
    as typed, never stored as a neighbouring figure, and a NaN or Infinity token is refused
    naming its field. A body that is not JSON is the route's to
    answer.

    A request refused only because a lot it needs records no inventory account yet
    (lot_origin.PLACEABLE_REFUSALS) has ended, rolled back, holding nothing. Its
    company's stock is then placed the one way (lot_origin.place_unplaced_stock) in a
    transaction of its own, and once none waits the request runs again, once, and its
    answer is the one returned. Placing that cannot happen (a posting account or a
    period lock holds it back, each with its own notice) returns the refusal as it was.
    Only a writer marked lot_origin.rerun_after_placing runs again, as nothing it does
    before such a refusal reaches outside the database; and not when it committed any
    write before it was refused (_WRITES), so nothing it wrote is written twice. Any
    other has its stock placed and its refusal returned. The company is the one the
    request was authorised for (auth.get_auth_context)."""

    _REFUSED = (409, 422)

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # An upload over the one body limit is streamed to its route, never held here: its
        # route reads the body only after its caller checks, and none of them runs again.
        if (scope["type"] != "http" or scope.get("method", "") not in _WRITE_METHODS
                or over_the_one_limit(scope.get("path", ""), method=scope["method"])):
            await self.app(scope, receive, send)
            return
        body, more = [], True
        while more:
            message = await receive()
            if message["type"] != "http.request":
                return  # the client went away before sending the request
            body.append(message.get("body", b""))
            more = message.get("more_body", False)
        body = b"".join(body)
        try:
            if found := _non_finite(json.loads(body, parse_float=typed_float, parse_constant=_Token)):
                from celerp.accounting_roles import refused  # imports ui.i18n, which reads prices
                raise refused(422, "acct.err_not_a_number", where=found[0] or "body", value=found[1])
        except HTTPException as refusal:
            await error_response(Request(scope), refusal.status_code, refusal.detail)(scope, receive, send)
            return
        except Exception:  # noqa: BLE001 - not JSON: the route answers it as it would
            pass
        token = _WRITES.set(writes := _Writes())
        try:
            held = await self._run(scope, body, receive, send)
        finally:
            _WRITES.reset(token)
        if held is None:
            return
        company_id = (scope.get("state") or {}).get("company_id")
        if (company_id is not None and _placeable(held) and await _placed(company_id) and not writes.committed
                and _reruns(scope)):
            await self._run(scope, body, receive, send, hold=False)
            return
        for message in held:
            await send(message)

    async def _run(self, scope: Scope, body: bytes, receive: Receive, send: Send, *,
                   hold: bool = True) -> list[dict] | None:
        """Run the request on ``body``. A refusal is kept and returned instead of sent
        when ``hold``; anything else is sent as it comes and None returned."""
        sent = False
        held: list[dict] = []

        async def replay() -> dict:
            nonlocal sent
            if sent:
                return await receive()
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}

        async def keep(message: dict) -> None:
            if held or (hold and message["type"] == "http.response.start" and message["status"] in self._REFUSED):
                held.append(message)
            else:
                await send(message)

        await self.app(scope, replay, keep)
        return held or None


@dataclass
class _Writes:
    """What a request run by OlderStockMiddleware wrote: the connections holding a write
    not committed yet (by id), and whether any write was committed."""
    pending: set[int] = field(default_factory=set)
    committed: bool = False


# Set while OlderStockMiddleware runs a request the first time. A statement other than
# a read marks its connection, and that connection's commit marks the request as having
# kept a write, whether through a session's objects, a text or Core statement, or a
# connection of its own. A released savepoint is not a commit; a write inside one
# rolled back still counts, which only ever keeps a request from running again. Only
# the connection's identity is read, so a connection being invalidated is never touched.
_WRITES: ContextVar[_Writes | None] = ContextVar("older_stock_writes", default=None)
_READS = frozenset({"SELECT", "SHOW", "SAVEPOINT", "RELEASE", "ROLLBACK", "BEGIN", "COMMIT", "SET"})


@event.listens_for(Engine, "begin")
@event.listens_for(Engine, "rollback")
def _discarded(conn) -> None:
    if (writes := _WRITES.get()) is not None:
        writes.pending.discard(id(conn))


@event.listens_for(Engine, "after_cursor_execute")
def _executed(conn, _cursor, statement: str, _parameters, _context, _executemany) -> None:
    writes = _WRITES.get()
    if writes is not None and (statement.split(None, 1) or ["SELECT"])[0].upper() not in _READS:
        writes.pending.add(id(conn))


@event.listens_for(Engine, "commit")
def _committed(conn) -> None:
    if (writes := _WRITES.get()) is not None and id(conn) in writes.pending:
        writes.pending.discard(id(conn))
        writes.committed = True


def _reruns(scope: Scope) -> bool:
    """Whether the request's writer may run again (lot_origin.rerun_after_placing)."""
    from celerp.services.lot_origin import RERUN_AFTER_PLACING

    return getattr(scope.get("endpoint"), RERUN_AFTER_PLACING, False)


def _placeable(held: list[dict]) -> bool:
    """Whether a held refusal is one placing older stock can lift."""
    from celerp.services.lot_origin import PLACEABLE_REFUSALS

    try:
        detail = json.loads(b"".join(m.get("body", b"") for m in held[1:])).get("detail")
    except (ValueError, AttributeError):
        return False
    return isinstance(detail, dict) and detail.get("message_key") in PLACEABLE_REFUSALS


async def _placed(company_id) -> bool:
    from celerp.services.lot_origin import place_unplaced_stock

    async with get_session_ctx() as session:
        await session.rollback()  # nothing of the refused request is kept
        placed = await place_unplaced_stock(session, company_id)
        await session.commit()
    return placed


async def notify_refused(company_id, roles: list[str]) -> None:
    """A posting was refused because ``roles`` have no account that can take it. The
    refused request has rolled back, so those who manage accounting are notified in a
    transaction of its own (posting_readiness.notify_unmapped)."""
    from celerp.services.posting_readiness import notify_unmapped

    async with get_session_ctx() as session:
        await session.rollback()
        await notify_unmapped(session, company_id, roles)
        await session.commit()


# The anonymous liveness probes, matched exactly: the only routes an unfinished
# System Recovery still serves. Readiness is refused until the recovery converges,
# so nothing routes traffic to an installation that answers only 503s. Never a
# prefix, so no authenticated or state-reading route under /health or /__celerp/
# gets through.
_RECOVERY_PROBES = frozenset({"/health", "/__celerp/health"})


class ModuleStartupMiddleware:
    """Serve no module route until the UI process has reported which modules it
    started (celerp.modules.outcome), so a module that failed there is stopped
    here before any of its routes answer."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        from celerp.db import lifecycle_engine
        from celerp.modules import outcome
        from celerp.modules.loader import route_module

        if (scope["type"] != "http" or outcome.ui_report_applied()
                or route_module(scope) is None):
            await self.app(scope, receive, send)
            return
        try:
            ready = await outcome.confirm_ui_report(scope["app"], lifecycle_engine)
        except Exception:
            logger.exception("Reading the module outcome record failed")
            ready = False
        if ready:
            await self.app(scope, receive, send)
            return
        response = error_response(Request(scope), 503, t("error.still_starting"))
        await response(scope, receive, send)


class RecoveryMaintenanceMiddleware:
    """Serve nothing but the liveness probes while a System Recovery is unfinished.

    Until the recovery finishes or is undone, the database, files and modules may
    not agree, and no session from before the replacement may be honoured.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        from celerp.services.backup_import import recovery_incomplete, recovery_running

        if (scope["type"] != "http" or scope.get("path", "") in _RECOVERY_PROBES
                or not recovery_incomplete()):
            await self.app(scope, receive, send)
            return
        # A recovery under way ends by itself; one that was cut off needs a restart.
        message = t("error.recovery_running") if recovery_running() else t("error.recovery_incomplete")
        response = error_response(Request(scope), 503, message)
        await response(scope, receive, send)
