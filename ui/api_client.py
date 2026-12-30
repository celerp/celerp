# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

from __future__ import annotations

import datetime as dt
import logging
from contextlib import asynccontextmanager
from contextvars import ContextVar
from typing import BinaryIO
from urllib.parse import quote

import httpx
from starlette.responses import PlainTextResponse

from celerp.accounting_roles import WITHHOLDING_CORRECTIONS_PATH
from celerp.compliance.obligation import KEY as COMPLIANCE_KEY
from celerp.capacity import MODULE_SETTLE_SECONDS, REQUEST_DB_POOL_SIZE
from celerp.services.auth import CALLER_HEADER, CONNECT_HEADER, connect_caller, is_loopback
from celerp.services.company_settings import BOOKS_KEYS, GENERAL
from celerp.tax_regimes import doc_side, taxes_on
from ui.i18n import current_lang, refusal_text, t
from ui.import_runs import current, live_token, report, stopping
from celerp.services.money import to_float
from ui.components.operation_key import FIELD

logger = logging.getLogger(__name__)

# The address of the visitor whose request the UI is serving, as the UI sees it.
_caller: ContextVar[str | None] = ContextVar("celerp_caller", default=None)
# Whether that visitor came through Connect, as the gateway marks every request it proxies.
_via_connect: ContextVar[bool] = ContextVar("celerp_via_connect", default=False)
_CONNECT_KEY = CONNECT_HEADER.lower().encode()
_CALLER_KEY = CALLER_HEADER.lower().encode()


def _segment(value: str) -> str:
    """``value`` as one path segment: every reserved character escaped, and a segment of dots
    (".", "..") escaped too, which the client would otherwise resolve into another path."""
    quoted = quote(value, safe="")
    return quoted.replace(".", "%2E") if quoted.strip(".") == "" else quoted


class CallerMiddleware:
    """Pure ASGI middleware: records each request's caller, which every call into the local
    API names in CALLER_HEADER so the API's rate limits count the visitor, never the UI
    server. The caller is the connection's address, except for a Connect visitor: they reach
    the UI from the gateway on this computer, which marks them and names them by the address
    the relay saw. That name counts only from a loopback peer carrying the mark; a marked
    request without one valid address is named as the Connect caller, never this computer.
    The mark is passed on in CONNECT_HEADER; it can only take something away, so another
    computer that sends it is still named by its own address."""

    def __init__(self, app):
        self._app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        peer = (scope.get("client") or ("",))[0] or None
        headers = scope.get("headers") or ()
        via_connect = any(key.lower() == _CONNECT_KEY for key, _ in headers)
        if via_connect and peer and is_loopback(peer):
            peer = connect_caller([v.decode("latin-1") for k, v in headers if k.lower() == _CALLER_KEY])
        token = _caller.set(peer)
        marked = _via_connect.set(via_connect)
        try:
            await self._app(scope, receive, send)
        finally:
            _via_connect.reset(marked)
            _caller.reset(token)

# The bulk transport carries the handful of long, finite local operations (backup
# bootstrap/import, large attachment transfer) so they never hold an interactive
# connection slot. Two is enough for the concurrent long operations the UI can
# start, and keeping it small guarantees a page fan-out cannot be starved by them.
_BULK_MAX_CONNECTIONS = 2
# How long a request waits for a free pooled connection before failing fast rather
# than hanging: a saturated pool should surface a temporary error, not an
# indefinite stall.
_POOL_ACQUIRE_TIMEOUT = 2.0

# Uvicorn's local API keep-alive window is 5 seconds. Drop idle client sockets
# comfortably before that boundary so a request after an idle gap never races a
# server-side close and reuses a stale connection.
_LOCAL_KEEPALIVE_EXPIRY = 3.0

# One source of truth for the temporary-failure copy every local client surfaces,
# so the interactive, anonymous, AI, and bulk context managers cannot drift apart.
# Each reads in the language of the request it fails.
def saturation_message() -> str:
    return t("api.busy")


def timeout_message() -> str:
    return t("api.timed_out")


def call_failure_text(exc: Exception) -> str:
    """What to show for a failed call: the API's own reason, else the unreachable copy."""
    return exc.detail if isinstance(exc, APIError) else t("api.unreachable")


NO_RESPONSE = "no_response"


def _connect_message() -> str:
    """The copy for an unreachable local service. Where it was looked for goes to the log only."""
    from ui.config import API_BASE
    logger.warning("Local API unreachable at %s", API_BASE)
    return t("api.unreachable")


class APIError(Exception):
    def __init__(self, status: int, detail: str, data: dict | None = None):
        self.status = status
        self.detail = detail
        self.data = data
        super().__init__(f"API {status}: {detail}")


class TypedNumberRefused(APIError, ValueError):
    """A typed figure no stored float keeps (typed_amount): money's refusal naming it (an
    APIError, its words as str) and a ValueError, so a form that refuses a typed figure that is
    no number answers this one in words too."""

    def __str__(self) -> str:
        return self.detail


class _SharedTransport(httpx.AsyncHTTPTransport):
    """A shared bounded transport reused by every per-token AsyncClient.

    httpx.AsyncClient.aclose() (and __aexit__) unconditionally closes its
    transport, including one injected and shared across clients. With per-token
    clients driving this one transport concurrently (asyncio.gather), the first
    client to leave its `async with` block would close the connection pool out
    from under a sibling request still reading its response, surfacing as a
    ReadError. The per-client close is therefore a no-op here: the pool outlives
    every client and is torn down only by shutdown_pool(), called once from the
    UI app shutdown.
    """

    async def aclose(self) -> None:
        return None

    async def __aexit__(self, *exc_info) -> None:
        return None

    async def shutdown_pool(self) -> None:
        await super().aclose()


# One shared bounded connection pool for every UI-to-API request. Each call still
# gets its own cheap AsyncClient wrapper (a per-token Authorization header cannot be
# shared across tokens), but they all drive requests through this single transport,
# whose Limits cap how many connections the UI process can open into the API. Before
# this, every _client()/_anon_client() call built a fresh AsyncClient with its own
# pool, so a burst of requests opened an unbounded number of pools - a contributor to
# the connection-pool exhaustion in the incident. A shared transport (not one shared
# client) is the right shape here because auth differs per request; alt (d) in the
# plan rejected a single global client for exactly that reason.
_shared_transport: _SharedTransport | None = None
_bulk_transport: _SharedTransport | None = None

# Lightweight observability for the UI client path: how many requests were driven
# through the shared pool, logged on shutdown so pool pressure is visible.
_ui_request_count = 0


def _get_transport() -> _SharedTransport:
    """Return the shared interactive transport, building it lazily on first use.

    Its connection ceiling is the API's own request pool size, so an interactive
    page fan-out can never ask the pool for more connections than it holds for
    interactive work.
    """
    global _shared_transport
    if _shared_transport is None:
        _shared_transport = _SharedTransport(
            limits=httpx.Limits(
                max_connections=REQUEST_DB_POOL_SIZE,
                max_keepalive_connections=8,
                keepalive_expiry=_LOCAL_KEEPALIVE_EXPIRY,
            ),
        )
    return _shared_transport


def _get_bulk_transport() -> _SharedTransport:
    """Return the shared bulk transport for long, finite local operations.

    Separate and small (two connections) so backup import and large attachment
    transfers cannot consume the interactive pool's slots.
    """
    global _bulk_transport
    if _bulk_transport is None:
        _bulk_transport = _SharedTransport(
            limits=httpx.Limits(
                max_connections=_BULK_MAX_CONNECTIONS,
                max_keepalive_connections=1,
                keepalive_expiry=_LOCAL_KEEPALIVE_EXPIRY,
            ),
        )
    return _bulk_transport


def _local_timeout(timeout: float | httpx.Timeout) -> httpx.Timeout:
    """Return a Timeout that always forces the local pool-acquire bound.

    A caller may hand in a bare float or a fully specified httpx.Timeout; either
    way the pool component is overridden to the local bound so no call site can
    accidentally widen or drop it, while any connect/read/write the caller set is
    preserved.
    """
    if isinstance(timeout, httpx.Timeout):
        return httpx.Timeout(
            connect=timeout.connect,
            read=timeout.read,
            write=timeout.write,
            pool=_POOL_ACQUIRE_TIMEOUT,
        )
    return httpx.Timeout(timeout, pool=_POOL_ACQUIRE_TIMEOUT)


class _LocalAsyncClient(httpx.AsyncClient):
    """The local API client. httpx refuses to encode a json body holding inf or nan with a
    ValueError, which would answer 500; here it is the invalid input it is, refused before
    anything is sent. Only the encoding is caught, so a ValueError from the caller's own
    code (a bad response's JSONDecodeError included) is never reported as invalid input."""

    def build_request(self, *args, **kwargs) -> httpx.Request:
        if kwargs.get("json") is None:
            return super().build_request(*args, **kwargs)
        try:
            return super().build_request(*args, **kwargs)
        except ValueError as exc:
            raise APIError(422, t("error.invalid_input")) from exc


def _local_client(
    token: str | None = None,
    *,
    timeout: float | httpx.Timeout | None = 10.0,
    follow_redirects: bool = True,
    bulk: bool = False,
    headers: dict | None = None,
) -> httpx.AsyncClient:
    """Build an AsyncClient sharing one of the two bounded local transports.

    This is the single place UI code creates a client into the local API, so no
    call site opens its own private pool. Each site keeps control of the behavior
    that differs between them: an optional bearer token, its timeout, whether
    redirects are followed (proxy routes that inspect a raw redirect pass
    follow_redirects=False), and interactive versus bulk transport selection. A
    finite pool-acquire timeout is applied so a saturated pool fails fast instead
    of hanging.
    """
    global _ui_request_count
    _ui_request_count += 1
    from ui.config import API_BASE

    merged_headers = dict(headers or {})
    # The API answers in the language of the page that asked, so the messages it
    # returns read in the user's language.
    merged_headers.setdefault("Accept-Language", current_lang())
    if caller := _caller.get():
        merged_headers[CALLER_HEADER] = caller
    if _via_connect.get():
        merged_headers[CONNECT_HEADER] = "1"
    if token is not None:
        merged_headers["Authorization"] = f"Bearer {token}"

    return _LocalAsyncClient(
        base_url=API_BASE,
        headers=merged_headers or None,
        timeout=_local_timeout(timeout),
        follow_redirects=follow_redirects,
        transport=_get_bulk_transport() if bulk else _get_transport(),
    )


async def close_shared_client() -> None:
    """Close the shared transports if built. Called from the UI app shutdown.

    Safe to call when none was built. Owns BOTH background coordinators: it
    snapshots every in-flight refresh and metadata task, clears their maps and
    caches, bumps the metadata generation so no straggler can repopulate, then
    cancels and awaits every task before tearing down the transports they run on.
    Logs the total request count as observability for how much traffic the
    bounded pool carried this process lifetime."""
    global _shared_transport, _bulk_transport
    refresh_tasks = _refresh_coordinator.tasks_for_shutdown()
    metadata_tasks = _metadata_coordinator.tasks_for_shutdown()
    _refresh_coordinator.clear_maps()
    _metadata_coordinator.invalidate_all()
    all_tasks = refresh_tasks + metadata_tasks
    for task in all_tasks:
        task.cancel()
    if all_tasks:
        await asyncio.gather(*all_tasks, return_exceptions=True)
    transports = [t for t in (_shared_transport, _bulk_transport) if t is not None]
    _shared_transport = None
    _bulk_transport = None
    logger.info("UI API client shutdown: %d requests served via shared pool", _ui_request_count)
    for transport in transports:
        try:
            await transport.shutdown_pool()
        except Exception:
            pass


def _client(token: str, timeout: float | httpx.Timeout = 10.0) -> httpx.AsyncClient:
    return _local_client(token, timeout=timeout, follow_redirects=True, bulk=False)


def _anon_client(timeout: float | httpx.Timeout = 10.0) -> httpx.AsyncClient:
    """Unauthenticated client (no Authorization header)."""
    return _local_client(None, timeout=timeout, follow_redirects=True, bulk=False)


def _no_response(status: int, message: str) -> APIError:
    """The request went out and no answer came back. The body carries the message as
    well as the code, so a caller showing ``e.data`` shows the message."""
    return APIError(status, message, {"code": NO_RESPONSE, "detail": message})


@asynccontextmanager
async def _local_error_mapping():
    """Map httpx transport errors to the shared APIError statuses/copy.

    The order matters: PoolTimeout (pool saturated -> 503 retryable) subclasses
    TimeoutException (slow upstream -> 504), so it is caught first. A failure after the
    request went out (read/write timeout, dropped connection) carries code
    ``no_response``: the API may have done the work, so the caller cannot say it did
    not. Every local
    client context manager wraps its body in this one mapping so the four of them
    can never diverge in status or copy.
    """
    try:
        yield
    except httpx.PoolTimeout as exc:
        raise APIError(503, saturation_message()) from exc
    except (httpx.ReadTimeout, httpx.WriteTimeout) as exc:
        raise _no_response(504, timeout_message()) from exc
    except httpx.TimeoutException as exc:
        raise APIError(504, timeout_message()) from exc
    except (httpx.ReadError, httpx.WriteError, httpx.RemoteProtocolError) as exc:
        raise _no_response(503, _connect_message()) from exc
    except httpx.TransportError as exc:
        raise APIError(503, _connect_message()) from exc


@asynccontextmanager
async def _api_client(token: str, timeout: float | httpx.Timeout = 10.0):
    """Authenticated client context manager.

    Converts httpx network errors to APIError so all callers only need to
    handle APIError — no scattered per-function try/except for timeouts or
    connection failures.
    """
    async with _local_error_mapping():
        async with _client(await live_token(token), timeout=timeout) as c:
            yield c


@asynccontextmanager
async def _anon_api_client(timeout: float | httpx.Timeout = 10.0):
    """Unauthenticated client context manager with the same error mapping."""
    async with _local_error_mapping():
        async with _anon_client(timeout=timeout) as c:
            yield c


@asynccontextmanager
async def _ai_api_client(token: str, session_token: str, timeout: float | httpx.Timeout = 10.0,
                         bulk: bool = False):
    """Authenticated client with X-Session-Token header for AI endpoints.

    AI traffic rides the interactive transport by default; a file upload sets
    ``bulk`` so its finite body drives the small bulk pool instead of holding an
    interactive connection slot, while still carrying the session token.
    """
    async with _local_error_mapping():
        async with _local_client(
            token,
            timeout=timeout,
            follow_redirects=True,
            bulk=bulk,
            headers={"X-Session-Token": session_token},
        ) as c:
            yield c


@asynccontextmanager
async def _bulk_api_client(token: str, timeout: float | httpx.Timeout = 10.0):
    """Authenticated client on the bulk transport for long, finite file transfers.

    Same 503/504/connect mapping as the interactive wrapper, but its requests
    drive the small separate bulk pool so a large upload/download can never hold
    an interactive connection slot.
    """
    async with _local_error_mapping():
        async with _local_client(
            await live_token(token),
            timeout=timeout,
            follow_redirects=True,
            bulk=True,
        ) as c:
            yield c


def _api_error(status: int, body, text: str) -> APIError:
    """The APIError an error response raises: ``detail`` is the plain string the sites
    render, in the user's language; ``data`` keeps the structured payload for callers
    that branch on it.

    A refusal (``message``) or a list of them (``errors``) renders through refusal_text.
    A body that is not JSON (a proxy's error page) reads as a plain generic sentence.
    Any other dict detail (a field-by-field map) passes through for its page to lay out;
    an error body carrying fields beyond ``detail`` (a machine ``code``) rides on data,
    beside a refusal's own fields."""
    if not isinstance(body, dict):
        return APIError(status, t("error.unexpected_error_body"))
    detail = body.get("detail", text)
    if isinstance(detail, dict) and ("message" in detail or "errors" in detail):
        extra = {k: v for k, v in body.items() if k != "detail"}
        return APIError(status, refusal_text(detail) or t("error.unexpected_error_body"), data={**extra, **detail})
    if isinstance(detail, list):
        # A request validation error: one sentence (validation_refusal), the original
        # list carried on data.
        from celerp.error_body import validation_refusal

        return APIError(status, refusal_text(validation_refusal(detail)), data=body)
    if isinstance(detail, str):
        detail = refusal_text(detail)
    return APIError(status, detail, data=body if set(body) - {"detail"} else None)


def error_message(e: APIError) -> str:
    """An APIError as the plain sentence a page shows: the rendered refusal, else the
    error's own text, else a generic sentence; never a raw payload or an empty string."""
    text = refusal_text(e.data) or (e.detail if isinstance(e.detail, str) else "")
    return text or t("error.unexpected_error_body")


def error_code(e: APIError) -> str:
    """The machine code a refusal carries (``detail.code``), else "". Pages branch on
    this, never on the status alone: one status can carry several refusals."""
    for source in (e.data, e.detail):
        if isinstance(source, dict) and source.get("code"):
            return str(source["code"])
    return ""


def connect_refused(e: APIError) -> bool:
    """Whether ``e`` is the Connect session gate's 401 (celerp.session_gate): this install
    is not connected to the AI service, which the page says; the sign-in still holds."""
    from celerp.session_gate import CONNECT_REFUSALS

    return e.status == 401 and isinstance(e.data, dict) and e.data.get("message_key") in CONNECT_REFUSALS


def signed_out(e: APIError) -> bool:
    """Whether ``e`` is an ended sign-in: a 401 other than the Connect session gate's."""
    return e.status == 401 and not connect_refused(e)


def raise_if_signed_out(e: APIError) -> None:
    """Raise ``e`` again when it is an ended sign-in (signed_out), so the app's handler clears
    the session cookies and sends the browser to the sign-in page. Not part of error_message:
    the API also answers 401 for a wrong password on a confirmation prompt, which the
    routes asking for one show as text."""
    if signed_out(e):
        raise e


def refusal_response(e: APIError) -> PlainTextResponse:
    """The reply a UI route gives for an APIError it caught: the refusal as short plain
    text with its status, which the page's error banner shows. An ended session is raised
    again (raise_if_signed_out)."""
    raise_if_signed_out(e)
    return PlainTextResponse(error_message(e), status_code=e.status)


def error_text(r: httpx.Response, fallback: str) -> str:
    """An error response's ``detail`` as the user reads it, for pages that call the API
    with their own client: ``fallback`` when the body carries none."""
    try:
        body = r.json()
    except ValueError:
        return fallback
    return refusal_text(body.get("detail") if isinstance(body, dict) else None) or fallback


def recovery_running(e: APIError) -> bool:
    """Whether the API refused because a System Recovery is running: it answers again by
    itself when the recovery ends (celerp.middleware.RecoveryMaintenanceMiddleware)."""
    return isinstance(e.data, dict) and e.data.get("message_key") == "error.recovery_running"


def recovery_interrupted(e: APIError) -> bool:
    """Whether the API refused because a System Recovery stopped before its end: it answers
    again only after Celerp is restarted."""
    return isinstance(e.data, dict) and e.data.get("message_key") == "error.recovery_incomplete"


def typed_amount(text) -> float:
    """An amount typed in a form, read through money's one reader (money.money_number) and kept
    as typed (money.typed_float): a figure no float keeps exactly raises money's refusal naming it
    (TypedNumberRefused, an APIError and a ValueError); text that is no money number ("12_50",
    "nan", "1e3", "12,50") raises ValueError, as the form's own not-a-number refusal answers it. A
    number already parsed (a JSON body's value, a default 0) is read from its text."""
    from fastapi import HTTPException

    from celerp.services.money import money_number, typed_float

    number = money_number(text) if isinstance(text, str) else str(text)
    if number is None:
        raise ValueError(f"not a money number: {text!r}")
    try:
        return typed_float(number)
    except HTTPException as refusal:
        error = _api_error(refusal.status_code, {"detail": refusal.detail}, "")
        raise TypedNumberRefused(error.status, error.detail, error.data) from None


def typed_refusal(error: Exception, not_a_number: str) -> str:
    """The words a form answers a typed figure it refused with: money's own bounded refusal for a
    figure no float keeps (TypedNumberRefused, from typed_amount), else the form's own
    ``not_a_number`` words for text that is no number."""
    return str(error) if isinstance(error, TypedNumberRefused) else not_a_number


def typed_count(text) -> int:
    """A count of whole things typed in a form (a unit's decimal places, a schedule's days, a port),
    read as the API reads one (schemas.numbers.WholeCount: money's one reader, then whole and not
    below zero): text that is no number ("12_50", a full-width digit, "abc"), a figure that is not
    whole (2.5) or one below zero raises ValueError (pydantic's ValidationError is one), as the
    form's own refusal answers it; never read as another count."""
    from pydantic import TypeAdapter

    from celerp.schemas.numbers import WholeCount

    return TypeAdapter(WholeCount).validate_python(text.strip() if isinstance(text, str) else text)


def response_error(r: httpx.Response) -> APIError:
    """The APIError an error response stands for, once its body is read."""
    try:
        body = r.json()
    except Exception:
        body = None
    return _api_error(r.status_code, body, r.text)


def _raise(r: httpx.Response) -> httpx.Response:
    if r.is_redirect:
        raise APIError(r.status_code, t("error.unexpected_redirect"))
    if r.is_error:
        err = response_error(r)
        detail = err.detail
        if r.status_code == 401:
            # 401 is expected during fresh init / token expiry; not a warning
            logger.debug("API 401: %s", detail)
        elif r.status_code == 409 and detail == "direct_connection_limit":
            # Expected when another session is already active (single-session enforcement);
            # the caller handles it (force-login prompt), so it is not a warning.
            logger.debug("API 409: %s", detail)
        else:
            logger.warning("API %s: %s", r.status_code, detail)
        raise err
    return r


# ---------------------------------------------------------------------------
# Generic helpers
# ---------------------------------------------------------------------------

# The most records an import route takes in one request (each route's ``records`` limit).
IMPORT_GROUP = 500
# Sent whole, whatever its size: an account's parent can be anywhere in the chart file.
_WHOLE_FILE_IMPORTS = "/accounting/accounts/import/"


async def _post_import(token: str, path: str, payload: dict) -> dict:
    """POST one import payload. Timeout is set high (300s) because it involves many DB writes
    server-side; the request holds its connection for the whole write, so it rides the bulk
    pool rather than pinning an interactive slot a page fan-out needs."""
    async with _bulk_api_client(token, timeout=300.0) as c:
        return _raise(await c.post(path, json=payload)).json()


def _later_rows(error, by: int):
    """A group's refusal with the file rows it names (``import.row_n``) counted from the
    start of the file, ``by`` rows before the group."""
    if not isinstance(error, dict) or not isinstance(error.get("params"), dict):
        return error
    params = {k: _later_rows(v, by) for k, v in error["params"].items()}
    if error.get("message_key") in ("import.row_n", "import.row_n_code"):
        params["n"] += by
    return {**error, "params": params}


def import_uncertain(e: APIError, n: int, total: int) -> str:
    """What an import page says when ``e`` leaves it unknown whether the last ``n`` of ``total``
    records were saved (a time-out, a lost connection, a server fault); "" when the API refused
    them, so nothing of them was saved."""
    return t("import.group_uncertain", n=n, total=total, reason=error_message(e)) if e.status >= 500 else ""


def import_stopped(done: int, total: int) -> str:
    """What an import page says when the person stopped it after ``done`` of ``total`` records."""
    return t("import.stopped", done=f"{done:,}", total=f"{total:,}") if done else t("import.stopped_early")


async def batch_import(token: str, path: str, records: list[dict], upsert: bool = False,
                       fund_choices: dict | None = None) -> dict:
    """POST a CIF batch import payload to an API path, with the funds an import screen chose
    for its records when given.

    This is intentionally generic so UI routes can reuse it for items/docs/lists/crm/etc.
    More than IMPORT_GROUP records go in groups of that size, each saved on its own, and the
    answer adds the groups up. A refused group is reported in ``errors`` and the next ones
    still go; after a group whose outcome is unknown (import_uncertain) nothing more is sent, and
    the message is in ``errors`` and in ``uncertain``, as it is when the person stopped the import
    (import_stopped). A sign-in that ends after the first group
    stops there and the answer says how many are left; before it, it is raised, and so are the
    refusal of a file sent whole and any failure of a preview, which saves nothing.
    """
    def payload(group: list[dict]) -> dict:
        body = {"records": group, "upsert": upsert}
        if fund_choices and len(group) < len(records):
            ids = {r.get("entity_id") for r in group}
            chosen = {
                "records": {k: v for k, v in (fund_choices.get("records") or {}).items() if k in ids},
                "lines": {k: v for k, v in (fund_choices.get("lines") or {}).items() if k.rpartition(":")[0] in ids}}
            return {**body, "fund_choices": chosen} if any(chosen.values()) else body
        return {**body, "fund_choices": fund_choices} if fund_choices else body

    total = len(records)
    counts = dict(created=0, skipped=0)
    preview = path.endswith("/preview")
    if not preview:
        if stopping():
            stopped = import_stopped(0, total)
            return {**counts, "errors": [stopped], "uncertain": stopped}
        together = total <= IMPORT_GROUP or path.startswith(_WHOLE_FILE_IMPORTS)
        report("sending" if together else "saving", 0, total)
    if total <= IMPORT_GROUP or path.startswith(_WHOLE_FILE_IMPORTS):
        try:
            return await _post_import(token, path, payload(records))
        except APIError as e:
            uncertain = "" if preview else import_uncertain(e, total, total)
            if not uncertain:
                raise
            return {**counts, "errors": [uncertain], "uncertain": uncertain}
    errors: list = []
    refused: dict[str, int] = {}
    uncertain = ""
    for start in range(0, total, IMPORT_GROUP):
        group = records[start:start + IMPORT_GROUP]
        if start and not preview:
            report("saving", start, total)
            if stopping():
                errors.append(uncertain := import_stopped(start, total))
                break
        try:
            result = await _post_import(token, path, payload(group))
        except APIError as e:
            if preview or not start:
                raise_if_signed_out(e)
            if uncertain := import_uncertain(e, total - start, total):
                errors.append(uncertain)
                break
            reason = error_message(e)
            if signed_out(e):
                refused[reason] = refused.get(reason, 0) + total - start
                break
            refused[reason] = refused.get(reason, 0) + len(group)
            continue
        for key, n in result.items():
            if isinstance(n, int):
                counts[key] = counts.get(key, 0) + n
        errors += [_later_rows(e, start) for e in result.get("errors") or []]
    # What stopped whole groups comes first: the result page lists only the first reasons.
    return {**counts, "uncertain": uncertain, "errors": [
        *(t("import.group_refused", n=n, total=total, reason=reason) for reason, n in refused.items()), *errors]}


async def plan_import_rows(
    token: str, rows: list[dict], *, upsert: bool, idempotency_key: str, decisions: dict | None = None,
) -> dict:
    """The import plan of mapped inventory rows under the user's row decisions:
    every blocker, the locations that would be created, the row counts, rows
    that read as totals, SKUs shared by several rows, and the hash a commit of
    exactly these rows and decisions must echo."""
    async with _bulk_api_client(token, timeout=1800.0) as c:
        r = _raise(await c.post(
            "/items/import/rows/preview",
            json={"rows": rows, "upsert": upsert, "idempotency_key": idempotency_key,
                  "decisions": decisions or {}},
        ))
        return r.json()


async def import_rows(
    token: str, rows: list[dict], upsert: bool = False, idempotency_key: str | None = None,
    preview_hash: str | None = None, decisions: dict | None = None,
) -> dict:
    """POST mapped inventory CSV rows, with the user's row decisions, to the shared import committer.

    Rows are raw column-to-value dicts; the server owns location resolution and
    creation, unit and quantity derivation, monetary conversion, command
    idempotency, and the category-schema follow-up. Rows the server would reject
    raise APIError 422 whose detail is ``{"code": "validation_failed", "errors":
    [{"row", "field", "code", "message"}]}``, and nothing is written. With
    ``preview_hash`` the server also refuses, with 409 ``preview_stale``, a
    commit that no longer matches its own preview. Rides the
    bulk pool for the same reason batch_import does: a large import holds its
    write connection. The import running in this context, if any, is told how far
    it is.
    """
    body = {"rows": rows, "upsert": upsert, "idempotency_key": idempotency_key, "preview_hash": preview_hash,
            "decisions": decisions or {}}
    asking = asyncio.create_task(_report_prepared(token, idempotency_key)) if idempotency_key and current.get() else None
    try:
        async with _bulk_api_client(token, timeout=1800.0) as c:
            r = _raise(await c.post("/items/import/rows", json=body))
            return r.json()
    finally:
        if asking:
            asking.cancel()


async def _report_prepared(token: str, idempotency_key: str) -> None:
    """Report how far a running item import is, every two seconds until cancelled, and pass on that
    the person stopped it: the API then ends it with 409 ``import_stopped`` and saves nothing."""
    while True:
        await asyncio.sleep(2)
        try:
            async with _api_client(await live_token(token)) as c:
                if stopping():
                    _raise(await c.post("/items/import/rows/stop", params={"idempotency_key": idempotency_key}))
                at = _raise(await c.get("/items/import/rows/progress",
                                        params={"idempotency_key": idempotency_key})).json()
        except (APIError, httpx.HTTPError):
            continue  # the import itself says what went wrong
        if at:
            report(at["phase"], at["done"], at["total"])


# ---------------------------------------------------------------------------
# Auth (no token needed)
# ---------------------------------------------------------------------------

async def bootstrap_status() -> bool:
    """Returns True if the system has been bootstrapped (any user exists).

    Raises APIError when the API cannot be reached or answers with an error (an
    unfinished System Recovery answers 503): only a successful answer says that nobody
    is set up. Callers catch it and show what the API said, with a way to try again.
    """
    async with _anon_api_client(timeout=5.0) as c:
        return _raise(await c.get("/auth/bootstrap-status")).json()["bootstrapped"]


async def has_data(token: str) -> bool:
    """Returns True if the company has any inventory/docs/contacts loaded."""
    async with _api_client(token) as c:
        try:
            val = _raise(await c.get("/items/valuation")).json()
            return (val.get("item_count", 0) or 0) > 0
        except APIError:
            return False


async def login(email: str, password: str) -> tuple[str, str]:
    """Returns (access_token, refresh_token)."""
    async with _anon_api_client() as c:
        r = _raise(await c.post("/auth/login", json={"email": email, "password": password}))
        data = r.json()
        return data["access_token"], data["refresh_token"]


async def recovery_send(email: str, handle: str | None = None) -> dict:
    """{"outcome", "handle"}: the outcome "sent", "unavailable" (no code is coming) or
    "undeliverable" (no code is ever sent to such an address), the same whether or not the
    email is a user here, and the handle of the visitor's recovery, which *handle* resends."""
    async with _anon_api_client(timeout=20.0) as c:
        return _raise(await c.post("/auth/password-recovery/send", json={"email": email, "handle": handle})).json()


async def recovery_reset(email: str, handle: str, code: str, new_password: str) -> None:
    """Raises APIError: 400 the code was refused, 422 the password, 503 the relay is out of reach."""
    async with _anon_api_client(timeout=20.0) as c:
        _raise(await c.post("/auth/password-recovery/reset",
                            json={"email": email, "handle": handle, "code": code, "new_password": new_password}))


async def recovery_terminal() -> str | None:
    """The terminal reset command, or None when the visitor is not at this computer."""
    async with _anon_api_client() as c:
        return _raise(await c.get("/auth/password-recovery/terminal")).json()["command"]


async def reset_notices(token: str) -> list[dict]:
    """The password resets this user has not acknowledged yet."""
    async with _api_client(token) as c:
        return _raise(await c.get("/auth/password-reset-notices")).json()


async def acknowledge_reset_notices(token: str, ids: list[str]) -> None:
    """This user has seen the resets *ids*."""
    async with _api_client(token) as c:
        _raise(await c.post("/auth/password-reset-notices/acknowledge", json={"ids": ids}))


async def logout(access_token: str | None, refresh_token: str | None = None) -> None:
    """Best-effort server-side logout using whichever session credential remains.

    A browser can reach logout after its access cookie expires while its refresh
    cookie is still valid. Send the refresh credential as a fallback so that case
    still rotates the server nonce before the browser clears local cookies.
    """
    headers = {"Authorization": f"Bearer {access_token}"} if access_token else None
    payload = {"refresh_token": refresh_token} if refresh_token else None
    try:
        async with _anon_client(timeout=5.0) as c:
            await c.post("/auth/logout", headers=headers, json=payload)
    except Exception:
        pass  # best-effort: cookie is cleared regardless


async def login_force(email: str, password: str) -> tuple[str, str]:
    """Like login() but evicts other active sessions first."""
    async with _anon_api_client() as c:
        r = _raise(await c.post("/auth/login-force", json={"email": email, "password": password}))
        data = r.json()
        return data["access_token"], data["refresh_token"]


async def start_company(email: str, password: str, company_name: str) -> tuple[str, str]:
    """Create a company for a login that has none. Returns (access_token, refresh_token)."""
    async with _anon_api_client() as c:
        r = _raise(await c.post("/auth/start-company",
                                json={"email": email, "password": password, "company_name": company_name}))
        data = r.json()
        return data["access_token"], data["refresh_token"]


async def change_password(token: str, current_password: str, new_password: str) -> None:
    """Change password for the authenticated user."""
    async with _api_client(token) as c:
        _raise(await c.post("/auth/change-password", json={
            "current_password": current_password, "new_password": new_password,
        }))


async def setup_code_required() -> bool:
    """True if this (headless) install requires a setup code to create the first admin."""
    async with _anon_api_client(timeout=5.0) as c:
        r = await c.get("/auth/bootstrap-status")
        if r.is_error:
            return False
        return r.json().get("setup_code_required", False)


async def check_setup_code(setup_code: str | None) -> None:
    """Refuse (APIError) unless *setup_code* is this install's setup code, or none is asked
    for; the API checks it without using it up."""
    async with _anon_api_client(timeout=5.0) as c:
        _raise(await c.post("/auth/setup-code/check", headers=_setup_code_headers(setup_code)))


async def register(company_name: str, email: str, name: str, password: str,
                   setup_code: str | None = None) -> tuple[str, str]:
    """Returns (access_token, refresh_token)."""
    payload = {"company_name": company_name, "email": email, "name": name, "password": password}
    if setup_code:
        payload["setup_code"] = setup_code
    async with _anon_api_client() as c:
        r = _raise(await c.post("/auth/register", json=payload))
        data = r.json()
        return data["access_token"], data["refresh_token"]


# ---------------------------------------------------------------------------
# Single-flight refresh coordinator
# ---------------------------------------------------------------------------
# Several authenticated requests can arrive at once carrying the same refresh
# cookie (a page that fires a handful of concurrent HTMX fragments, all past the
# token's sliding half-life). Each used to run its own POST /auth/token/refresh,
# so N concurrent requests meant N upstream refreshes hammering the auth path at
# exactly the moment the pool is under pressure. The coordinator collapses
# concurrent identical presentations into one upstream POST whose result every
# caller receives.
#
# Keys are the SHA-256 digest of the refresh token, never the raw token: the map
# lives in process memory and the digest is enough to coalesce identical
# presentations without keeping the secret around as a dict key. A failure is
# never cached - only a successful pair is held, and only for a short grace so a
# straggler that arrives microseconds after the winner still coalesces, after
# which the next presentation refreshes again.
import asyncio  # noqa: E402 - kept beside the coordinator it serves
import hashlib  # noqa: E402
import time  # noqa: E402
import copy as _copy  # noqa: E402

_REFRESH_GRACE_SECONDS = 0.5


def _token_key(token: str) -> bytes:
    """The cache key of a token: SHA-256 of the whole token, never a decoded claim.
    The UI does not verify JWT signatures locally, so keying on a claim would let a
    forged token collide with an authorized entry; a different token is a different key."""
    return hashlib.sha256(token.encode()).digest()


async def _refresh_upstream(refresh_token: str) -> tuple[str, str]:
    """The raw upstream exchange: POST the refresh token, return the new pair.

    This is the single network call the coordinator coalesces onto; it holds no
    coordination state of its own so it stays trivially testable and mockable.
    """
    async with _anon_api_client() as c:
        r = _raise(await c.post("/auth/token/refresh", json={"refresh_token": refresh_token}))
        data = r.json()
        return data["access_token"], data["refresh_token"]


def _consume_task_exception(task: asyncio.Task) -> None:
    """Retrieve a finished task's exception so the loop never warns about it.

    Registered as a done-callback on every shared coordinator task, so a failed
    orphan (one whose every waiter cancelled before it finished) has its
    exception state read and never surfaces as "Task exception was never
    retrieved".
    """
    try:
        task.exception()
    except asyncio.CancelledError:
        pass


class _SingleFlightCoordinator:
    """One coalescing coordinator, shared by the refresh and metadata caches.

    Concurrent callers presenting the same key share one task. The task, never a
    waiter, owns its own map cleanup: on failure it removes its own inflight
    entry so the next presentation retries; on success it removes its own
    inflight entry and, only if it is still the registered task for the key AND
    the generation captured at its creation still matches, publishes into the
    success/cache map for a short grace/TTL window - so a fetch that started
    before an invalidation can never overwrite fresher state. A waiter is
    shielded from its own cancellation so the shared task keeps running for the
    others. Failures are never cached.

    ``grace_seconds`` is a callable, not a fixed float, so a caller (or a test)
    that reassigns the backing module constant is observed on the coordinator's
    next prune, exactly as the two hand-written coordinators this replaces did.
    """

    def __init__(self, *, grace_seconds, track_tasks: bool = False, copy_on_read: bool = False):
        self.lock = asyncio.Lock()
        self.inflight: dict[bytes, asyncio.Task] = {}
        self.store: dict[bytes, tuple[float, object]] = {}
        self.tasks: set[asyncio.Task] | None = set() if track_tasks else None
        self._grace_seconds = grace_seconds
        self._generation = 0
        self._copy_on_read = copy_on_read

    def _prune_locked(self, now: float) -> None:
        """Drop every store entry older than the grace/TTL. Lock held.

        Pruned globally (every key), not only the one being read, so a digest
        never presented again does not accumulate forever in a long-running
        process.
        """
        grace = self._grace_seconds()
        for key, (created_at, _value) in list(self.store.items()):
            if now - created_at > grace:
                self.store.pop(key, None)

    def clear_maps(self) -> None:
        """Clear the inflight and store maps. Tracked tasks and generation untouched.

        Invalidation and shutdown both call this to drop cached results and
        detach new callers from any old task, but a task already running is
        removed from the tracked set only by its own completion callback or by
        final shutdown - never here. Forgetting a live task here would hide it
        from tasks_for_shutdown(), so close_shared_client could tear down the
        transport the task is still reading on.
        """
        self.inflight.clear()
        self.store.clear()

    def reset_for_tests(self) -> None:
        """Clear inflight, store, and any tracked tasks. For tests only."""
        self.clear_maps()
        if self.tasks is not None:
            self.tasks.clear()

    def invalidate_all(self) -> None:
        """Bump the generation and clear the inflight and store maps. Process-wide.

        No request that starts after this can attach to the old task, and any
        old inflight fetch cannot repopulate the store because its captured
        generation is now stale. A pre-invalidation fetch keeps running and stays
        tracked, so shutdown can still cancel and await it before its transport is
        torn down: invalidation forgets cached results, never live tasks.
        """
        self._generation += 1
        self.clear_maps()

    def tasks_for_shutdown(self) -> list[asyncio.Task]:
        """Every task shutdown must cancel and await.

        A tracked coordinator uses its done-tracked set, a superset of inflight
        that stays populated through the brief window between the task's own
        inflight cleanup and asyncio marking it done. An untracked coordinator
        has no such set and uses inflight directly.
        """
        if self.tasks is not None:
            return list(self.tasks)
        return list(self.inflight.values())

    async def _run(self, key: bytes, generation: int, fetch) -> object:
        current = asyncio.current_task()
        try:
            result = await fetch()
        except BaseException:
            async with self.lock:
                if self.inflight.get(key) is current:
                    self.inflight.pop(key, None)
            raise

        async with self.lock:
            if self.inflight.get(key) is current:
                self.inflight.pop(key, None)
                if generation == self._generation:
                    self.store[key] = (time.monotonic(), result)
        return result

    async def run(self, key: bytes, fetch):
        """Coalesce concurrent identical-key calls onto one shared task.

        A fresh store entry is served directly; a cold or expired key runs
        exactly one shared task even under a concurrent burst, because
        concurrent callers await the same task rather than each starting their
        own.
        """
        async with self.lock:
            now = time.monotonic()
            self._prune_locked(now)
            entry = self.store.get(key)
            if entry is not None and (now - entry[0]) <= self._grace_seconds():
                value = entry[1]
                return _copy.deepcopy(value) if self._copy_on_read else value
            task = self.inflight.get(key)
            if task is None:
                generation = self._generation
                task = asyncio.create_task(self._run(key, generation, fetch))
                if self.tasks is not None:
                    tracked = self.tasks
                    tracked.add(task)

                    def _done(finished: asyncio.Task) -> None:
                        tracked.discard(finished)
                        _consume_task_exception(finished)

                    task.add_done_callback(_done)
                else:
                    task.add_done_callback(_consume_task_exception)
                self.inflight[key] = task

        # shield: this waiter's own cancellation must not cancel the shared task
        # the other waiters are still awaiting. The task, not the waiter, owns
        # cleanup.
        result = await asyncio.shield(task)
        return _copy.deepcopy(result) if self._copy_on_read else result


_refresh_coordinator = _SingleFlightCoordinator(grace_seconds=lambda: _REFRESH_GRACE_SECONDS)
_refresh_inflight = _refresh_coordinator.inflight
_refresh_success = _refresh_coordinator.store


def _reset_refresh_state_for_tests() -> None:
    """Clear the coordinator's module-level maps. For tests only."""
    _refresh_coordinator.reset_for_tests()


async def refresh_access_token(refresh_token: str) -> tuple[str, str]:
    """Exchange refresh token for new (access_token, refresh_token), single-flight.

    Concurrent callers presenting the same refresh token share one upstream POST.
    A waiter that is cancelled (its request disconnected) simply raises
    CancelledError; the shared task keeps running and cleans itself up, so the
    other waiters still complete and a later request never replays a dead task.
    Raises APIError on failure, and a failure is never cached.
    """
    # A non-string, empty, or whitespace-only token cannot be a valid credential:
    # reject it here, before hashing or any upstream call, so the same guard covers
    # every caller of this single refresh seam.
    if not isinstance(refresh_token, str) or not refresh_token.strip():
        raise APIError(401, "Invalid refresh token")
    key = _token_key(refresh_token)
    return await _refresh_coordinator.run(key, lambda: _refresh_upstream(refresh_token))


async def my_companies(token: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.get("/auth/my-companies")).json()


async def firm_view(token: str, params: dict | None = None) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.get("/auth/firm-view", params=params or None)).json()


async def switch_company(token: str, company_id: str) -> tuple[str, str]:
    async with _api_client(token) as c:
        r = _raise(await c.post(f"/auth/switch-company/{company_id}"))
        data = r.json()
        return data["access_token"], data["refresh_token"]


async def reactivate_company(token: str, company_id: str) -> dict:
    """Reactivate one of the user's deactivated companies. The API reactivates the
    session's company, so the call runs on a token for that company; the caller's own
    session stays in the company it is working in."""
    access, _ = await switch_company(token, company_id)
    async with _api_client(access) as c:
        return _raise(await c.post("/companies/me/reactivate")).json()


# ---------------------------------------------------------------------------
# Company / settings
# ---------------------------------------------------------------------------

def _flatten_company(data: dict) -> dict:
    """Flatten settings sub-fields into top-level for UI convenience."""
    settings = data.get("settings") or {}
    for k in ("currency", "timezone", "fiscal_year_start", "opening_balance_date", "tax_ids", "country", "phone", "address", "vertical", "email",
              "document_language", "reorder_alerts_enabled", "reorder_alert_email", "inventory_method", "stripe_deposit_account",
              "stripe_payout_bank", "woocommerce_deposit_account", "line_item_identifier"):
        if k not in data:
            data[k] = settings.get(k)
    # Expose dashboard preferences at top level
    dashboard = settings.get("dashboard") or {}
    data["docs_default_preset"] = dashboard.get("docs_default_preset", "last_12m")
    data["default_per_page"] = dashboard.get("per_page", 50)
    return data


async def get_company(token: str) -> dict:
    async with _api_client(token) as c:
        data = _raise(await c.get("/companies/me")).json()
        return _flatten_company(data)


async def get_fund_waiting(token: str) -> dict:
    """The outside records waiting for a fund choice: {count, held, documents}."""
    async with _api_client(token) as c:
        return _raise(await c.get("/accounting/funds/waiting")).json()


async def choose_doc_funds(token: str, entity_id: str, body: dict) -> dict:
    """Save fund choices on a document from outside: {expected_version, document, all, lines}."""
    async with _api_client(token) as c:
        return _raise(await c.post(f"/docs/{entity_id}/fund-choices", json=body)).json()


async def change_doc_fund(token: str, entity_id: str, body: dict) -> dict:
    """Change fund on a posted document from outside: {expected_version, request_key, reason,
    document, lines}."""
    async with _api_client(token) as c:
        return _raise(await c.post(f"/docs/{entity_id}/change-fund", json=body)).json()


async def get_journal_funds(token: str, je_id: str) -> dict:
    """A journal's version and its lines by number, each with the fund it posted on."""
    async with _api_client(token) as c:
        return _raise(await c.get(f"/accounting/journal/{_segment(je_id)}/funds")).json()


async def change_journal_fund(token: str, je_id: str, body: dict) -> dict:
    """Change fund on a posted journal from outside: {expected_version, request_key, reason,
    all, lines (line number from 1 -> fund)}."""
    async with _api_client(token) as c:
        return _raise(await c.post(f"/accounting/journal/{_segment(je_id)}/change-fund", json=body)).json()


async def list_funds(token: str) -> dict:
    """The company's funds, archived ones included, by name."""
    async with _api_client(token) as c:
        return _raise(await c.get("/accounting/funds")).json()


async def set_funds_setting(token: str, enabled: bool) -> dict:
    """Turn funds on or off: {enabled}."""
    async with _api_client(token) as c:
        return _raise(await c.put("/accounting/funds/setting", json={"enabled": enabled})).json()


async def create_fund(token: str, body: dict) -> dict:
    """Add a fund: {request_key, name, restricted, purpose}; answers the fund."""
    async with _api_client(token) as c:
        return _raise(await c.post("/accounting/funds", json=body)).json()


async def update_fund(token: str, fund_id: str, body: dict) -> dict:
    """Rename a fund or change its purpose: {name, purpose}; answers the fund."""
    async with _api_client(token) as c:
        return _raise(await c.patch(f"/accounting/funds/{_segment(fund_id)}", json=body)).json()


async def archive_fund(token: str, fund_id: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"/accounting/funds/{_segment(fund_id)}/archive")).json()


async def unarchive_fund(token: str, fund_id: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"/accounting/funds/{_segment(fund_id)}/unarchive")).json()


async def list_release_spending(token: str) -> dict:
    """The purpose spending a release from restriction can still name: {items}, newest first."""
    async with _api_client(token) as c:
        return _raise(await c.get("/accounting/funds/release-spending")).json()


async def move_funds(token: str, kind: str, body: dict) -> dict:
    """Post a movement between funds: ``kind`` is transfer, release, reallocate or opening;
    ``body`` carries its request_key, date, reason and the movement's own fields."""
    async with _api_client(token) as c:
        return _raise(await c.post(f"/accounting/funds/{kind}", json=body)).json()


async def get_fund_balance_sheet(token: str, params: dict) -> dict:
    """Each asset and liability account by fund on ``as_of``, with each fund's net assets."""
    async with _api_client(token) as c:
        return _raise(await c.get("/accounting/funds/balance-sheet", params=params)).json()


async def get_fund_activity(token: str, params: dict) -> dict:
    """Each fund's opening, received, spent, released, transferred and closing between
    ``date_from`` and ``date_to``, with the period's movements and fund changes."""
    async with _api_client(token) as c:
        return _raise(await c.get("/accounting/funds/activity", params=params)).json()


async def get_fund_reconciliation(token: str, params: dict) -> dict:
    """The funds against the company ledger on ``as_of``, with what does not agree."""
    async with _api_client(token) as c:
        return _raise(await c.get("/accounting/funds/reconciliation", params=params)).json()


async def reverse_fund_movement(token: str, je_id: str, body: dict) -> dict:
    """Reverse a movement between funds: {date, reason}; a repeat answers the same reversal."""
    async with _api_client(token) as c:
        return _raise(await c.post(f"/accounting/funds/movements/{_segment(je_id)}/reverse", json=body)).json()


async def get_recognition(token: str) -> dict:
    """Every revenue recognition run by month (newest first), the document each schedule came
    from, the summary and whether runs post automatically."""
    async with _api_client(token) as c:
        return _raise(await c.get("/accounting/recognition")).json()


async def get_recognition_roll_forward(token: str, params: dict) -> dict:
    """The deferred revenue roll-forward between ``date_from`` and ``date_to``; an open end
    runs from the first entry or to today."""
    async with _api_client(token) as c:
        return _raise(await c.get("/accounting/recognition/roll-forward", params=params)).json()


async def get_recognition_setting(token: str) -> dict:
    """Whether recognition posts automatically: {enabled, by, at, lapsed}."""
    async with _api_client(token) as c:
        return _raise(await c.get("/accounting/recognition/setting")).json()


async def set_recognition_setting(token: str, enabled: bool) -> dict:
    """Turn automatic posting of recognition runs on or off."""
    async with _api_client(token) as c:
        return _raise(await c.put("/accounting/recognition/setting", json={"enabled": enabled})).json()


async def post_recognition_month(token: str, month: str, post_on: str | None) -> dict:
    """Post every outstanding run of ``month``; ``post_on`` is the first open day chosen for a locked month."""
    async with _api_client(token) as c:
        return _raise(await c.post(f"/accounting/recognition/{_segment(month)}/post",
                                   json={"post_on": post_on})).json()


async def reverse_recognition_month(token: str, month: str, reverse_on: str | None) -> dict:
    """Reverse every posted run of ``month``; ``reverse_on`` is the first open day chosen for a locked month."""
    async with _api_client(token) as c:
        return _raise(await c.post(f"/accounting/recognition/{_segment(month)}/reverse",
                                   json={"reverse_on": reverse_on})).json()


async def reverse_year_close(token: str, fiscal_year_end: str, reason: str) -> dict:
    """Reverse the latest close of the year ending ``fiscal_year_end``."""
    async with _api_client(token) as c:
        return _raise(await c.post(f"/accounting/close-year/{_segment(fiscal_year_end)}/reverse",
                                   json={"reason": reason})).json()


async def list_connection_defaults(token: str) -> dict:
    """The standing fund of every connection records arrive through: {items}."""
    async with _api_client(token) as c:
        return _raise(await c.get("/accounting/funds/connection-defaults")).json()


async def set_connection_default(token: str, body: dict) -> dict:
    """Set, change or clear a connection's standing fund:
    {origin, source_key, value | null, expected_version, request_key}."""
    async with _api_client(token) as c:
        return _raise(await c.put("/accounting/funds/connection-defaults", json=body)).json()


def role_from_company(company: dict) -> str:
    """Return the DB-authoritative current role from /companies/me."""
    return company.get("current_role") or ""


async def get_commercial_state(token: str, timeout: float = 3.0) -> dict:
    """Fetch the live commercial state (feature_flags, commercial_context,
    partner_identity, commercial_mode) the API process holds from the relay.

    Short timeout so a hung API degrades the settings page to neutral quickly
    rather than hanging on the render path."""
    async with _api_client(token, timeout=timeout) as c:
        return _raise(await c.get("/companies/commercial-state")).json()


async def patch_company(token: str, data: dict) -> dict:
    """Patch company. Only the changed settings keys are sent (the API merges them),
    so keys owned by dedicated endpoints are never echoed back through this door; the
    books settings go to their own route.
    Dashboard preferences are one nested dict, merged here with its current value;
    top-level fields (name, slug) are patched directly."""
    _DASHBOARD_FIELDS = {"docs_default_preset", "default_per_page"}
    settings_patch = {k: v for k, v in data.items() if k in GENERAL}
    books_patch = {k: v for k, v in data.items() if k in BOOKS_KEYS}
    dashboard_patch = {}
    # Map default_per_page to per_page for storage
    for k in _DASHBOARD_FIELDS:
        if k in data:
            storage_key = "per_page" if k == "default_per_page" else k
            dashboard_patch[storage_key] = data[k]
    direct_patch = {k: v for k, v in data.items()
                    if k not in GENERAL and k not in BOOKS_KEYS and k not in _DASHBOARD_FIELDS}
    async with _api_client(token) as c:
        if books_patch:
            _raise(await c.patch("/companies/me/books", json=books_patch))
        if dashboard_patch:
            current = _raise(await c.get("/companies/me")).json()
            settings_patch["dashboard"] = {**((current.get("settings") or {}).get("dashboard") or {}), **dashboard_patch}
        if settings_patch:
            _raise(await c.patch("/companies/me", json={"settings": settings_patch}))
        if direct_patch:
            _raise(await c.patch("/companies/me", json=direct_patch))
        raw = _raise(await c.get("/companies/me")).json()
    _invalidate_inventory_metadata()
    return _flatten_company(raw)


async def localization_preview(token: str) -> dict:
    """POST /settings/taxes/localization/preview: what applying the company's country pack
    changes (``diff``) and the ``fingerprint`` that binds a confirm to it."""
    async with _api_client(token) as c:
        return _raise(await c.post("/settings/taxes/localization/preview")).json()


async def localization_confirm(token: str, binding: str, idempotency_key: str) -> dict:
    """POST /settings/taxes/localization/confirm: apply the previewed pack; a retry with the
    same ``idempotency_key`` applies it once. Returns the ``operation_id`` Undo takes."""
    async with _api_client(token) as c:
        return _raise(await c.post("/settings/taxes/localization/confirm",
                                   json={"binding": binding, "idempotency_key": idempotency_key})).json()


async def localization_undo(token: str, operation_id: str) -> dict:
    """POST /settings/taxes/localization/undo: put back what an update changed; ``kept`` names
    the codes left as they are because they were edited since."""
    async with _api_client(token) as c:
        return _raise(await c.post("/settings/taxes/localization/undo", json={"operation_id": operation_id})).json()


async def rate_review_get(token: str, operation_id: str) -> dict:
    """GET /settings/taxes/rate-review/{operation_id}: the items the update gives a different tax
    code by HS code (``items``) and the ``fingerprint`` an apply sends back as its binding."""
    async with _api_client(token) as c:
        return _raise(await c.get(f"/settings/taxes/rate-review/{_segment(operation_id)}")).json()


async def rate_review_apply(token: str, operation_id: str, item_ids: list[str], binding: str) -> dict:
    """POST /settings/taxes/rate-review/{operation_id}/apply: give the ticked items their proposed
    code; ``skipped`` lists the ids left as they are because they were edited since."""
    async with _api_client(token) as c:
        return _raise(await c.post(f"/settings/taxes/rate-review/{_segment(operation_id)}/apply",
                                   json={"item_ids": item_ids, "binding": binding})).json()


async def rate_review_undo(token: str, operation_id: str) -> dict:
    """POST /settings/taxes/rate-review/{operation_id}/undo: put back the codes the review wrote;
    ``kept`` lists the ids left as they are because they were edited since."""
    async with _api_client(token) as c:
        return _raise(await c.post(f"/settings/taxes/rate-review/{_segment(operation_id)}/undo")).json()


async def dismiss_tax_upgrade_notice(token: str, dismissed: bool = True) -> dict:
    """POST /settings/taxes/upgrade-notice/dismiss: hide the tax codes upgrade notice for the
    company, or show it again."""
    async with _api_client(token) as c:
        return _raise(await c.post("/settings/taxes/upgrade-notice/dismiss", json={"dismissed": dismissed})).json()


async def withholding_corrections(token: str) -> dict:
    """GET /settings/taxes/withholding-corrections: the bills from before tax codes still waiting
    for their withholding correction (``bills``) and those corrected (``corrected``)."""
    async with _api_client(token) as c:
        return _raise(await c.get(WITHHOLDING_CORRECTIONS_PATH)).json()


async def withholding_correct(token: str, doc_id: str, day: str) -> dict:
    """POST /settings/taxes/withholding-corrections/{doc_id}: post the bill's correction on ``day``."""
    async with _api_client(token) as c:
        return _raise(await c.post(f"{WITHHOLDING_CORRECTIONS_PATH}/{_segment(doc_id)}",
                                   json={"date": day})).json()


async def withholding_correction_undo(token: str, doc_id: str) -> dict:
    """POST /settings/taxes/withholding-corrections/{doc_id}/undo: reverse the bill's correction."""
    async with _api_client(token) as c:
        return _raise(await c.post(f"{WITHHOLDING_CORRECTIONS_PATH}/{_segment(doc_id)}/undo")).json()


async def set_business_type(token: str, vertical: str) -> dict:
    """Set the company's business type. Returns the API result, including
    ``restart_required`` when the type's modules are not running yet."""
    async with _api_client(token) as c:
        result = _raise(await c.post("/companies/me/business-type", json={"vertical": vertical})).json()
    _invalidate_inventory_metadata()
    return result


async def create_company(token: str, company_name: str) -> tuple[str, str]:
    """Create a new company linked to the current user and return its token pair."""
    async with _api_client(token) as c:
        r = _raise(await c.post("/companies", json={"name": company_name})).json()
        return r["access_token"], r["refresh_token"]


async def patch_role_permission(token: str, perm_key: str, role_key: str, granted: bool) -> dict:
    """Toggle one permission's minimum role. Owner-gated by the backing endpoint."""
    async with _api_client(token) as c:
        result = _raise(await c.patch(
            "/companies/me/role-permissions",
            json={"perm_key": perm_key, "role_key": role_key, "granted": granted},
        )).json()
    _invalidate_inventory_metadata()
    return result


async def get_item_schema(token: str) -> list[dict]:
    async with _api_client(token) as c:
        return _raise(await c.get("/companies/me/item-schema")).json()


async def patch_item_schema(token: str, fields: list[dict]) -> dict:
    async with _api_client(token) as c:
        result = _raise(await c.patch("/companies/me/item-schema", json={"fields": fields})).json()
    _invalidate_inventory_metadata()
    return result


async def get_all_category_schemas(token: str) -> dict:
    async with _api_client(token) as c:
        data = _raise(await c.get("/companies/me/category-schemas")).json()
    from ui.components.item_fields import item_detail_schema
    return {category: item_detail_schema([], fields, category) for category, fields in data.items()}


async def get_company_category_schemas(token: str) -> dict:
    """Return only company-applied schemas (no module defaults). Used to determine which categories the user explicitly applied."""
    async with _api_client(token) as c:
        return _raise(await c.get("/companies/me/company-category-schemas")).json()


async def get_category_display_names(token: str) -> dict:
    """Return display names keyed by category slug."""
    async with _api_client(token) as c:
        return _raise(await c.get("/companies/me/category-display-names")).json()


async def get_category_labels(token: str) -> dict:
    """The company's category names as the user reads them, keyed by category
    (``ui.i18n.category_labels``); empty when they cannot be fetched, so a category
    falls back to its library name or key."""
    from ui.i18n import category_labels
    try:
        return category_labels(await get_category_display_names(token))
    except Exception:
        return {}


async def get_category_schema(token: str, category: str) -> list[dict]:
    async with _api_client(token) as c:
        return _raise(await c.get(f"/companies/me/category-schema/{category}")).json()


async def patch_category_schema(token: str, category: str, fields: list[dict]) -> dict:
    async with _api_client(token) as c:
        result = _raise(await c.patch(f"/companies/me/category-schema/{category}", json={"fields": fields})).json()
    _invalidate_inventory_metadata()
    return result


async def get_column_prefs(token: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.get("/companies/me/column-prefs")).json()


async def column_layouts(token: str) -> dict:
    """The signed-in user's saved column setup for a page to render with: when it cannot be read,
    each table opens with its default columns (an ended session still raises)."""
    try:
        return await get_column_prefs(token)
    except APIError as e:
        if e.status == 401:
            raise
        return {}


async def patch_column_prefs(token: str, prefs: dict[str, dict | None], *, keep_saved: bool = False) -> dict:
    async with _api_client(token) as c:
        result = _raise(await c.patch("/companies/me/column-prefs",
                                      json={"prefs": prefs, "keep_saved": keep_saved})).json()
    _invalidate_inventory_metadata()
    return result


async def get_locations(token: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.get("/companies/me/locations")).json()


async def create_location(token: str, data: dict) -> dict:
    async with _api_client(token) as c:
        result = _raise(await c.post("/companies/me/locations", json=data)).json()
    _invalidate_inventory_metadata()
    return result


async def delete_location(token: str, location_id: str) -> dict:
    async with _api_client(token) as c:
        result = _raise(await c.delete(f"/companies/me/locations/{location_id}")).json()
    _invalidate_inventory_metadata()
    return result


async def get_users(token: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.get("/companies/me/users")).json()


async def create_user(token: str, data: dict) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post("/companies/me/users", json=data)).json()


async def patch_user(token: str, user_id: str, data: dict) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.patch(f"/companies/me/users/{user_id}", json=data)).json()


async def transfer_install_owner(token: str, user_id: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"/companies/me/users/{user_id}/installation-owner")).json()


async def can_reset_user_password(token: str, user_id: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.get(f"/companies/me/users/{user_id}/password")).json()


async def reset_user_password(token: str, user_id: str, new_password: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"/companies/me/users/{user_id}/password",
                                   json={"new_password": new_password})).json()


async def get_line_tax_component(token: str, contact_id: str | None, doc_type: str | None) -> str | None:
    """The tax component a new line on a document of this type to the contact takes by the
    pack's subdivision rules (celerp.localization.subdivision), None for the company defaults."""
    params = {key: value for key, value in (("contact_id", contact_id), ("doc_type", doc_type)) if value}
    async with _api_client(token) as c:
        return _raise(await c.get("/companies/me/line-tax-component", params=params)).json()["component"]


async def get_taxes(token: str) -> list[dict]:
    async with _api_client(token) as c:
        return _raise(await c.get("/companies/me/taxes")).json()


async def compliance_credentials(token: str) -> list[dict]:
    """GET /compliance/credentials: the company's credentials by label and fingerprint, newest first."""
    async with _api_client(token) as c:
        return _raise(await c.get("/compliance/credentials")).json()


async def _compliance_credential_post(token: str, path: str, form: dict,
                                      file: tuple[str, bytes, str] | None) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(path, data=form, files={"file": file} if file else None)).json()


async def compliance_credential_add(token: str, form: dict, file: tuple[str, bytes, str] | None) -> dict:
    """POST a new credential: ``form`` holds label, module and a pasted ``secret``; ``file`` the
    uploaded one as (name, bytes, type)."""
    return await _compliance_credential_post(token, "/compliance/credentials", form, file)


async def compliance_credential_replace(token: str, handle: str, form: dict,
                                        file: tuple[str, bytes, str] | None) -> dict:
    """POST a replacement of credential ``handle``, with ``form`` and ``file`` as for an add."""
    return await _compliance_credential_post(token, f"/compliance/credentials/{_segment(handle)}/replace", form, file)


async def compliance_credential_delete(token: str, handle: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.delete(f"/compliance/credentials/{_segment(handle)}")).json()


async def compliance_obligation(token: str) -> dict:
    """GET /compliance/obligation: ``{tax_compliance, digest}``."""
    async with _api_client(token) as c:
        return _raise(await c.get("/compliance/obligation")).json()


async def compliance_checklist(token: str) -> dict:
    """GET /compliance/checklist: ``{ready, items, rule_changes, ranges}``."""
    async with _api_client(token) as c:
        return _raise(await c.get("/compliance/checklist")).json()


async def compliance_obligation_save(token: str, value: dict, digest: str) -> dict:
    """PUT the whole tax compliance key, with the digest of the value it was edited from."""
    async with _api_client(token) as c:
        return _raise(await c.put("/compliance/obligation", json={COMPLIANCE_KEY: value, "digest": digest})).json()


async def compliance_branch_add(token: str, body: dict) -> dict:
    """POST a new branch."""
    async with _api_client(token) as c:
        return _raise(await c.post("/compliance/branches", json=body)).json()


async def compliance_branch_update(token: str, branch_id: str, body: dict) -> dict:
    """PATCH branch ``branch_id`` with ``body``."""
    async with _api_client(token) as c:
        return _raise(await c.patch(f"/compliance/branches/{_segment(branch_id)}", json=body)).json()


async def compliance_records(token: str) -> list[dict]:
    """GET /compliance/records: the approval trail, newest first."""
    async with _api_client(token) as c:
        return _raise(await c.get("/compliance/records")).json()


async def compliance_approval(token: str) -> dict:
    """GET /compliance/approval: the module, approved and waiting versions, and its submissions."""
    async with _api_client(token) as c:
        return _raise(await c.get("/compliance/approval")).json()


async def compliance_record_add(token: str, body: dict) -> dict:
    """POST /compliance/records: an approval, classification, submission or authorization."""
    async with _api_client(token) as c:
        return _raise(await c.post("/compliance/records", json=body)).json()


async def compliance_operations(token: str, params: dict) -> list[dict]:
    """GET /compliance/operations: the statutory operations, newest first, filtered by state, from and to."""
    async with _api_client(token) as c:
        return _raise(await c.get("/compliance/operations", params={k: v for k, v in params.items() if v})).json()


async def compliance_chain(token: str) -> list[dict]:
    """GET /compliance/operations/chain: the records whose link to the record before them is broken."""
    async with _api_client(token) as c:
        return _raise(await c.get("/compliance/operations/chain")).json()


async def compliance_outcome(token: str, operation_id: str, body: dict) -> dict:
    """POST /compliance/operations/{operation_id}/outcome: the authority's answer recorded by an admin."""
    async with _api_client(token) as c:
        return _raise(await c.post(f"/compliance/operations/{_segment(operation_id)}/outcome", json=body)).json()


def _tax_return_path(rtype: str, period: str, action: str = "") -> str:
    return f"/tax-returns/{_segment(rtype)}/{_segment(period)}" + (f"/{_segment(action)}" if action else "")


async def tax_returns(token: str, params: dict) -> dict:
    """GET /tax-returns: the company's return types, its prepared or filed returns (filtered
    by ``params``) and any module that could not list its types."""
    async with _api_client(token) as c:
        return _raise(await c.get("/tax-returns", params=params)).json()


async def tax_return_periods(token: str, rtype: str) -> dict:
    """GET /tax-returns/{type}/periods: ``periods``, the module's periods of a return type, newest first."""
    async with _api_client(token) as c:
        return _raise(await c.get(f"/tax-returns/{_segment(rtype)}/periods")).json()


async def tax_return(token: str, rtype: str, period: str, box: str | None = None) -> dict:
    """GET one tax return's figures, or one box's lines with ``box``."""
    async with _api_client(token) as c:
        return _raise(await c.get(_tax_return_path(rtype, period), params={"box": box} if box else {})).json()


async def tax_return_action(token: str, rtype: str, period: str, action: str, body: dict | None = None) -> dict:
    """POST a tax return action (prepare, file, amend, record, lines/classify, lines/exclude,
    lines/unmark); the answer is the return as it stands after it."""
    async with _api_client(token) as c:
        return _raise(await c.post(_tax_return_path(rtype, period, action), json=body)).json()


async def tax_return_export(token: str, rtype: str, period: str) -> httpx.Response:
    """GET .../export: the module's file of the return as the API sent it."""
    async with _api_client(token) as c:
        return _raise(await c.get(_tax_return_path(rtype, period, "export")))


async def patch_taxes(token: str, taxes: list[dict], fingerprint: str) -> dict:
    """Save the whole list, edited from the list whose list_fingerprint is ``fingerprint``."""
    async with _api_client(token) as c:
        return _raise(await c.patch("/companies/me/taxes", json={"taxes": taxes, "fingerprint": fingerprint})).json()


async def get_payment_terms(token: str) -> list[dict]:
    async with _api_client(token) as c:
        return _raise(await c.get("/companies/me/payment-terms")).json()


async def patch_payment_terms(token: str, terms: list[dict]) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.patch("/companies/me/payment-terms", json={"terms": terms})).json()


async def get_purchasing_taxes(token: str) -> list[dict]:
    async with _api_client(token) as c:
        return _raise(await c.get("/companies/me/purchasing-taxes")).json()


async def patch_purchasing_taxes(token: str, taxes: list[dict], fingerprint: str) -> dict:
    """Save the whole list, edited from the list whose list_fingerprint is ``fingerprint``."""
    async with _api_client(token) as c:
        return _raise(await c.patch("/companies/me/purchasing-taxes", json={"taxes": taxes, "fingerprint": fingerprint})).json()


async def get_document_taxes(token: str, doc_type: str | None, day: dt.date) -> list[dict]:
    """The tax list a document of this type draws from as it charges on ``day`` (taxes_on):
    purchasing taxes for a purchase document, sales taxes for any other."""
    stored = await (get_purchasing_taxes(token) if doc_side(doc_type) == "purchase" else get_taxes(token))
    return taxes_on(stored, day)


async def get_purchasing_payment_terms(token: str) -> list[dict]:
    async with _api_client(token) as c:
        return _raise(await c.get("/companies/me/purchasing-payment-terms")).json()


async def patch_purchasing_payment_terms(token: str, terms: list[dict]) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.patch("/companies/me/purchasing-payment-terms", json={"terms": terms})).json()


async def get_terms_conditions(token: str) -> list[dict]:
    async with _api_client(token) as c:
        return _raise(await c.get("/companies/me/terms-conditions")).json()


async def patch_terms_conditions(token: str, templates: list[dict]) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.patch("/companies/me/terms-conditions", json={"templates": templates})).json()


async def get_price_lists(token: str) -> list[dict]:
    async with _api_client(token) as c:
        return _raise(await c.get("/companies/me/price-lists")).json()


async def patch_price_lists(token: str, price_lists: list[dict], base_price_list: str | None = None) -> dict:
    body: dict = {"price_lists": price_lists}
    if base_price_list is not None:
        # Sent together so renaming the base list stays consistent in one write.
        body["base_price_list"] = base_price_list
    async with _api_client(token) as c:
        return _raise(await c.patch("/companies/me/price-lists", json=body)).json()


async def get_base_price_list(token: str) -> str:
    async with _api_client(token) as c:
        return _raise(await c.get("/companies/me/base-price-list")).json()


async def patch_base_price_list(token: str, name: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.patch("/companies/me/base-price-list", json={"name": name})).json()


async def get_default_price_list(token: str) -> str:
    async with _api_client(token) as c:
        return _raise(await c.get("/companies/me/default-price-list")).json()


async def patch_default_price_list(token: str, name: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.patch("/companies/me/default-price-list", json={"name": name})).json()


async def get_units(token: str) -> list[dict]:
    """GET /companies/me/units → list of unit dicts."""
    async with _api_client(token) as c:
        return _raise(await c.get("/companies/me/units")).json()


async def patch_units(token: str, units: list[dict]) -> list[dict]:
    """PUT /companies/me/units → replace units list."""
    async with _api_client(token) as c:
        result = _raise(await c.put("/companies/me/units", json={"units": units})).json()
    _invalidate_inventory_metadata()
    return result


# ---------------------------------------------------------------------------
# Inventory static-metadata cache
# ---------------------------------------------------------------------------
# The inventory pages fetch the same six genuinely static getters on every
# load (company/settings is fetched separately and fresh every time, never
# cached here). A short-lived cache collapses those repeated round-trips to one
# per token per window without ever serving a stale snapshot: the TTL is small,
# failures are never cached, and every write that could change the snapshot
# invalidates it centrally in the mutation wrapper, not the route.

from typing import NamedTuple  # noqa: E402

_METADATA_TTL_SECONDS = 5.0


class InventoryMetadata(NamedTuple):
    """One immutable snapshot of the six genuinely static inventory getters.

    Company/settings is deliberately NOT here: it carries authorization state
    (role_grants, enabled_modules) that must never be served from a short-lived,
    per-token UI optimization, so inventory views fetch it fresh on every
    request. Named fields (not a tuple of positional results) so a caller can
    never swap two same-typed results by position. Callers receive defensive
    copies, so a caller mutating what it reads cannot poison the cache.
    """

    item_schema: list[dict]
    category_schemas: dict
    category_display_names: dict
    column_prefs: dict
    locations: dict
    units: list[dict]


_metadata_coordinator = _SingleFlightCoordinator(
    grace_seconds=lambda: _METADATA_TTL_SECONDS,
    track_tasks=True,
    copy_on_read=True,
)
_metadata_cache = _metadata_coordinator.store
_metadata_inflight = _metadata_coordinator.inflight
# Every created metadata task, tracked so shutdown can cancel and await them all.
_metadata_tasks = _metadata_coordinator.tasks


def _reset_metadata_cache_for_tests() -> None:
    """Clear the metadata cache maps. For tests only."""
    _metadata_coordinator.reset_for_tests()


async def _fetch_inventory_metadata(token: str) -> InventoryMetadata:
    """One cold fetch: the six static getters gathered once, assembled by name.

    Company is intentionally absent: it is fetched fresh per request outside this
    cache so authorization state is never stale.
    """
    (
        item_schema,
        category_schemas,
        category_display_names,
        column_prefs,
        locations,
        units,
    ) = await asyncio.gather(
        get_item_schema(token),
        get_all_category_schemas(token),
        get_category_display_names(token),
        get_column_prefs(token),
        get_locations(token),
        get_units(token),
    )
    return InventoryMetadata(
        item_schema=item_schema,
        category_schemas=category_schemas,
        category_display_names=category_display_names,
        column_prefs=column_prefs,
        locations=locations,
        units=units,
    )


async def get_inventory_metadata(token: str) -> InventoryMetadata:
    """Return the six static-metadata getters as one snapshot, cached briefly.

    A fresh entry within the TTL is served from cache; a cold key runs exactly
    one gather even under a concurrent burst, because concurrent cold callers
    await a single shared inflight Task rather than each launching their own. The
    shared task owns its own cleanup, so a cancelled waiter never orphans state.
    Failures are never cached. Every returned snapshot is a defensive deep copy
    so a caller mutating what it reads cannot corrupt the stored entry.
    """
    key = _token_key(token)
    return await _metadata_coordinator.run(key, lambda: _fetch_inventory_metadata(token))


def _invalidate_inventory_metadata() -> None:
    """Invalidate all cached static metadata process-wide after a settings write.

    A settings write by one authenticated user can change what other users see,
    so invalidating only the writer's token digest would leave others stale.
    Bumping the generation and clearing both maps means no request that starts
    after the write attaches to the old task, and any old inflight fetch cannot
    repopulate the cache because its captured generation is now stale. Existing
    requests already awaiting the old task still finish against their snapshot;
    over-invalidating across companies is acceptable for a five-second cache and
    far safer than cross-token staleness.
    """
    _metadata_coordinator.invalidate_all()


# ---------------------------------------------------------------------------
# Global search
# ---------------------------------------------------------------------------

async def global_search(token: str, q: str) -> dict:
    """Search across items, contacts, docs."""
    async with _api_client(token) as c:
        return _raise(await c.get("/search", params={"q": q})).json()


# ---------------------------------------------------------------------------
# Help pages
# ---------------------------------------------------------------------------

async def help_search(token: str, q: str, module: str | None = None) -> dict:
    """Help pages matching *q*, best first, each flagged for this company and role."""
    params = {"q": q, **({"module": module} if module else {})}
    async with _api_client(token) as c:
        return _raise(await c.get("/help/search", params=params)).json()


async def help_read(token: str, page_id: str) -> dict:
    """One help page with its steps in the reader's language."""
    async with _api_client(token) as c:
        return _raise(await c.get(f"/help/page/{_segment(page_id)}")).json()


async def help_browse(token: str, module: str | None = None) -> dict:
    """Every help page by module, or one module's pages."""
    async with _api_client(token) as c:
        return _raise(await c.get("/help/browse", params={"module": module} if module else {})).json()


async def help_image(token: str, page_id: str, step: str) -> bytes:
    """The WebP screenshot of one step of a help page."""
    async with _api_client(token) as c:
        return _raise(await c.get(f"/help/img/{_segment(page_id)}/{_segment(step)}")).content


async def help_for_route(token: str, path: str) -> dict:
    """The help pages that cover the screen at *path*."""
    async with _api_client(token) as c:
        return _raise(await c.get("/help/for-route", params={"path": path})).json()


# ---------------------------------------------------------------------------
# Items
# ---------------------------------------------------------------------------

def _flatten_item_attrs(item: dict) -> dict:
    """Promote item.attributes keys to the top level so data_table can read them directly.

    Attribute keys never conflict with core item fields (they are schema-defined separately).
    The original ``attributes`` key is preserved for callers that need the nested form.
    """
    attrs = item.get("attributes") or {}
    if not attrs:
        return item
    return {**item, **attrs}


async def list_items(token: str, params: dict | None = None) -> dict:
    async with _api_client(token) as c:
        raw = _raise(await c.get("/items", params=params or {})).json()
    items = raw.get("items") or []
    return {**raw, "items": [_flatten_item_attrs(i) for i in items]}


async def get_item(token: str, entity_id: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.get(f"/items/{_segment(entity_id)}")).json()


# The server caps a single /items/metadata request at MAX_ITEMS_METADATA (5000)
# ids and 422s an over-cap body. A list can hold more unique items than that, so
# split the ids into batches within the cap and merge the per-batch maps. 1000
# keeps each request small while staying well inside the server bound.
ITEMS_METADATA_BATCH = 1000


async def get_items_metadata(token: str, entity_ids: list[str]) -> dict[str, dict]:
    """Bulk item-metadata read: entity_id -> flattened item dict.

    Returns the same per-item shape get_item returns (minus the sold_price
    enrichment). Duplicate ids are collapsed and the request is chunked into
    batches within the server cap, so a list with more unique items than the cap
    still resolves fully. Unknown ids are absent from the map. Callers wrap this in
    their own try/except so a failure degrades to stored line values."""
    ids = list(dict.fromkeys(entity_ids))
    if not ids:
        return {}
    merged: dict[str, dict] = {}
    async with _api_client(token) as c:
        for start in range(0, len(ids), ITEMS_METADATA_BATCH):
            batch = ids[start:start + ITEMS_METADATA_BATCH]
            merged.update(
                (_raise(await c.post("/items/metadata", json={"entity_ids": batch})).json()).get("items", {})
            )
    return merged


async def get_items(token: str, entity_ids: list[str]) -> list[dict]:
    """Every selected item, in the order given, read in bulk (get_items_metadata). An id that
    is not an item raises APIError 404, as get_item does, so nothing is built from part of a
    selection."""
    found = await get_items_metadata(token, entity_ids)
    if any(eid not in found for eid in entity_ids):
        raise APIError(404, t("inventory.err_items_not_found"))
    return [found[eid] for eid in entity_ids]


async def get_reorder_suggestion(token: str, entity_id: str) -> dict:
    """Velocity-based reorder suggestion: {reorder_point, reorder_qty} (sell units),
    values None when there is no outbound history. Read-only display hint."""
    async with _api_client(token) as c:
        return _raise(await c.get(f"/items/{entity_id}/reorder-suggestion")).json()


async def patch_item(token: str, entity_id: str, fields_changed: dict, expected_version: int | None = None) -> dict:
    """Patch item fields. Pass a flat {field: value} dict; wraps into {field: {old, new}} format.

    Numeric fields (quantity, *_price) are coerced to float so projection state
    never receives string values from inline edits. A cost change may carry the item
    version its editor opened on (``expected_version``): the API refuses it (409) once
    the item has moved.
    """
    _NUMERIC = lambda k: k == "quantity" or k.endswith("_price")
    def _coerce(k, v):
        if k == "pieces" and v is not None:
            try:
                return int(to_float(v))
            except (ValueError, TypeError):
                pass
        if _NUMERIC(k) and v is not None:
            try:
                return to_float(v)
            except (ValueError, TypeError):
                pass
        return v
    wrapped = {k: (v if isinstance(v, dict) and "new" in v else {"old": None, "new": _coerce(k, v)}) for k, v in fields_changed.items()}
    async with _api_client(token) as c:
        body: dict = {"fields_changed": wrapped}
        if expected_version is not None:
            body["expected_version"] = expected_version
        return _raise(await c.patch(f"/items/{entity_id}", json=body)).json()


def _received_doc_path(r: httpx.Response) -> str:
    """The API answers a shared-document import with a redirect to its Received entry."""
    location = r.headers.get("location", "")
    if r.status_code == 302 and location.startswith("/docs/received/"):
        return location
    _raise(r)
    raise APIError(r.status_code, "Import did not return a document")


async def import_shared_doc(token: str, share_page: str) -> str:
    """Fetch a document shared from another Celerp into Received; returns its UI path."""
    async with _local_error_mapping():
        async with _local_client(token, timeout=30.0, follow_redirects=False) as c:
            r = await c.post("/docs/import-link", params={"link": share_page})
    return _received_doc_path(r)


async def _import_received_file(token: str, path: str, field: str, filename: str, content: BinaryIO,
                                mime: str) -> str:
    async with _local_error_mapping():
        async with _local_client(token, timeout=30.0, follow_redirects=False, bulk=True) as c:
            r = await c.post(path, files={field: (filename, content, mime)})
    return _received_doc_path(r)


async def import_doc_bundle(token: str, filename: str, content: BinaryIO) -> str:
    """Import a downloaded .celerp bundle; returns its Received entry's UI path."""
    return await _import_received_file(token, "/docs/import-bundle", "bundle", filename, content, "application/json")


async def import_einvoice(token: str, filename: str, content: BinaryIO) -> str:
    """Import a supplier's UBL or CII e-invoice; returns its Received entry's UI path."""
    return await _import_received_file(token, "/docs/import-einvoice", "file", filename, content, "application/xml")


async def list_received(token: str) -> list[dict]:
    async with _api_client(token) as c:
        return _raise(await c.get("/docs/received")).json()["items"]


async def get_received(token: str, rid: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.get(f"/docs/received/{rid}")).json()


async def book_received(token: str, rid: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"/docs/received/{rid}/book")).json()


async def update_received_draft(token: str, rid: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"/docs/received/{rid}/update-draft")).json()


async def mark_received_reconciled(token: str, rid: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"/docs/received/{rid}/mark-reconciled")).json()


async def upload_attachment(token: str, entity_id: str, file) -> dict:
    async with _bulk_api_client(token) as c:
        content = await file.read() if hasattr(file, "read") else file.file.read()
        filename = getattr(file, "filename", "upload")
        content_type = getattr(file, "content_type", "application/octet-stream") or "application/octet-stream"
        return _raise(await c.post(
            f"/items/{entity_id}/attachments",
            files={"file": (filename, content, content_type)},
        )).json()


async def upload_item_file(token: str, entity_id: str, file, *, as_hero: bool = False) -> dict:
    """Attach ``file`` to an item; ``as_hero`` makes an image the item's preview even when it
    already has one."""
    async with _bulk_api_client(token) as c:
        content = await file.read() if hasattr(file, "read") else file.file.read()
        filename = getattr(file, "filename", "upload")
        content_type = getattr(file, "content_type", "application/octet-stream") or "application/octet-stream"
        return _raise(await c.post(
            f"/items/{entity_id}/files",
            params={"as_hero": "true"} if as_hero else None,
            files={"file": (filename, content, content_type)},
        )).json()


async def tag_item_file(token: str, entity_id: str, file_id: str, tag: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(
            f"/items/{entity_id}/files/{file_id}/tag",
            data={"document_tag": tag},
        )).json()


async def describe_item_file(token: str, entity_id: str, file_id: str, description: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.patch(
            f"/items/{entity_id}/files/{file_id}/description",
            data={"description": description},
        )).json()


async def set_item_file_hero(token: str, entity_id: str, file_id: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"/items/{entity_id}/files/{file_id}/hero")).json()


async def delete_item_file(token: str, entity_id: str, file_id: str) -> None:
    async with _api_client(token) as c:
        _raise(await c.delete(f"/items/{entity_id}/files/{file_id}"))


async def delete_attachment(token: str, entity_id: str, att_id: str) -> None:
    async with _api_client(token) as c:
        _raise(await c.delete(f"/items/{entity_id}/attachments/{att_id}"))


async def bulk_attach(token: str, file, override_hero: bool = False) -> dict:
    # Large ZIP upload + per-file processing can take well over the default 10s.
    async with _bulk_api_client(token, timeout=180.0) as c:
        content = await file.read() if hasattr(file, "read") else file.file.read()
        filename = getattr(file, "filename", "attachments.zip")
        params = {"override_hero": "1"} if override_hero else {}
        return _raise(await c.post(
            "/items/files/bulk",
            files={"file": (filename, content, "application/zip")},
            params=params,
        )).json()


async def get_valuation(token: str, params: dict | None = None) -> dict:
    """Valuation and counts. ``params`` takes the item list's filters, so the counts
    describe the same items the list returns for them."""
    async with _api_client(token) as c:
        return _raise(await c.get("/items/valuation", params=params)).json()


async def get_item_field_values(token: str, field: str) -> list[str]:
    async with _api_client(token) as c:
        return _raise(await c.get("/items/field-values", params={"field": field})).json().get("values", [])


async def list_item_categories(token: str) -> list[str]:
    async with _api_client(token) as c:
        return _raise(await c.get("/items/categories")).json()


# ---------------------------------------------------------------------------
# Documents
# ---------------------------------------------------------------------------

async def list_docs(token: str, params: dict | None = None) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.get("/docs", params=params or {})).json()


async def list_contact_docs(token: str, contact_id: str, params: dict | None = None) -> dict:
    p = {"contact_id": contact_id, **(params or {})}
    async with _api_client(token) as c:
        return _raise(await c.get("/docs", params=p)).json()


async def get_doc(token: str, entity_id: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.get(f"/docs/{entity_id}")).json()


async def get_doc_summary(token: str, params: dict | None = None) -> dict:
    """Document counts and totals; ``params`` are the list filters the cards summarise."""
    async with _api_client(token) as c:
        return _raise(await c.get("/docs/summary", params=params or {})).json()


async def _wrap_fields_changed(c, get_path: str, data: dict) -> dict:
    """Build a fields_changed payload from a flat field->value dict, capturing the entity's
    CURRENT values as ``old`` (one GET) so history shows from -> to, not none -> to. A caller
    may pre-pass a ``{"old","new"}`` dict for any field to supply its own old value; only the
    bare-value fields trigger the lookup, and a failed lookup degrades to ``old: None``."""
    bare = [k for k, v in data.items() if not (isinstance(v, dict) and "new" in v)]
    current: dict = {}
    if bare:
        try:
            current = (await c.get(get_path)).json()
        except Exception:
            current = {}
    return {
        k: (v if isinstance(v, dict) and "new" in v else {"old": current.get(k), "new": v})
        for k, v in data.items()
    }


async def patch_doc(token: str, entity_id: str, data: dict, expected_version: int | None = None) -> dict:
    """data is a flat dict of field->value; wraps into fields_changed format."""
    async with _api_client(token) as c:
        fields_changed = await _wrap_fields_changed(c, f"/docs/{entity_id}", data)
        body: dict = {"fields_changed": fields_changed}
        if expected_version is not None:
            body["expected_version"] = expected_version
        return _raise(await c.patch(f"/docs/{entity_id}", json=body)).json()


async def renumber_doc(token: str, entity_id: str, ref_id: str) -> dict:
    """Change the display number (ref_id) of any non-void document via /renumber endpoint."""
    async with _api_client(token) as c:
        return _raise(await c.post(f"/docs/{entity_id}/renumber", json={"ref_id": ref_id})).json()


async def create_doc(token: str, data: dict) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post("/docs", json=data)).json()


async def get_doc_sequences(token: str) -> list[dict]:
    async with _api_client(token) as c:
        return _raise(await c.get("/docs/sequences")).json()


async def patch_doc_sequence(token: str, doc_type: str, data: dict) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.patch(f"/docs/sequences/{doc_type}", json=data)).json()


async def finalize_doc(token: str, entity_id: str, issued_elsewhere: dict | None = None) -> dict:
    """``issued_elsewhere``: where an invoice an accounting system issued stands with the tax
    authority (provenance, authority_reference)."""
    async with _api_client(token) as c:
        return _raise(await c.post(f"/docs/{entity_id}/finalize", json=issued_elsewhere)).json()


async def send_doc(token: str, entity_id: str, data: dict | None = None) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"/docs/{entity_id}/send", json=data or {})).json()


async def void_doc(token: str, entity_id: str, reason: str | None = None, idempotency_key: str | None = None) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"/docs/{entity_id}/void", json={"reason": reason, "idempotency_key": idempotency_key})).json()


async def revert_doc_to_draft(token: str, entity_id: str, reason: str | None = None, idempotency_key: str | None = None) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"/docs/{entity_id}/revert-to-draft", json={"reason": reason, "idempotency_key": idempotency_key})).json()


async def revert_list_to_draft(token: str, entity_id: str, reason: str | None = None) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"/lists/{entity_id}/revert-to-draft", json={"reason": reason})).json()


async def unvoid_doc(token: str, entity_id: str, idempotency_key: str | None = None) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"/docs/{entity_id}/unvoid", json={"idempotency_key": idempotency_key})).json()


async def close_doc(token: str, entity_id: str, reason: str | None = None, idempotency_key: str | None = None) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"/docs/{entity_id}/close", json={"reason": reason, "idempotency_key": idempotency_key})).json()


async def reopen_doc(token: str, entity_id: str, idempotency_key: str | None = None) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"/docs/{entity_id}/reopen", json={"idempotency_key": idempotency_key})).json()


async def fulfill_lines(token: str, entity_id: str, *, line_ids: list[str] | None = None,
                        idempotency_key: str | None = None, dry_run: bool = False,
                        binding: str | None = None) -> dict:
    """Ship the chosen lines, named by line id. ``dry_run``: what it would do, changing nothing;
    ``binding``: the preview's, so the action refuses anything but what it showed."""
    async with _api_client(token) as c:
        return _raise(await c.post(f"/docs/{entity_id}/fulfill-lines", json={
            "line_ids": line_ids or [], "idempotency_key": idempotency_key, "dry_run": dry_run,
            "binding": binding})).json()


async def set_lines_available(token: str, entity_id: str, *, line_ids: list[str] | None = None,
                              quantities: dict[str, float] | None = None,
                              idempotency_key: str | None = None, is_list: bool = False,
                              dry_run: bool = False, binding: str | None = None) -> dict:
    """Set as available in one request: lines holding stock give it back, lines that shipped
    take their goods back. quantities={line_id: qty_coming_back} takes back only part of a
    memo line; the rest stays out with the customer. ``dry_run``: what it would do, changing
    nothing; ``binding``: the preview's, so the action refuses anything but what it showed."""
    base = "/lists" if is_list else "/docs"
    async with _api_client(token) as c:
        return _raise(await c.post(f"{base}/{entity_id}/set-available", json={
            "line_ids": line_ids or [], "quantities": quantities or None, "idempotency_key": idempotency_key,
            "dry_run": dry_run, "binding": binding})).json()


async def reserve_lines(token: str, entity_id: str, *, line_ids: list[str] | None = None, new_status: str,
                        idempotency_key: str | None = None, is_list: bool = False, dry_run: bool = False,
                        binding: str | None = None) -> dict:
    """Set lines reserved or available (ledger-neutral). is_list routes to the list router,
    whose reserve-lines wrapper serves list rows (the docs router 404s them). ``dry_run``: what
    it would do, changing nothing; ``binding``: the preview's, so the action refuses anything
    but what it showed."""
    base = "/lists" if is_list else "/docs"
    async with _api_client(token) as c:
        return _raise(await c.post(f"{base}/{entity_id}/reserve-lines", json={
            "line_ids": line_ids or [], "new_status": new_status, "idempotency_key": idempotency_key,
            "dry_run": dry_run, "binding": binding})).json()


async def receive_return(token: str, entity_id: str, items: list[dict], notes: str | None = None,
                         idempotency_key: str | None = None, extra: bool = False) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"/docs/{entity_id}/receive-return", json={
            "items": items, "notes": notes, "idempotency_key": idempotency_key, "extra": extra,
        })).json()


async def undo_receive_return(token: str, entity_id: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.delete(f"/docs/{entity_id}/receive-return")).json()


async def return_goods(token: str, entity_id: str, data: dict) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"/docs/{entity_id}/return-items", json=data)).json()


async def undo_receive_goods(token: str, entity_id: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.delete(f"/docs/{entity_id}/receive")).json()


async def delete_doc(token: str, entity_id: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.delete(f"/docs/{entity_id}")).json()


async def delete_bulk_drafts(token: str, doc_ids: list[str]) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.delete("/docs/bulk-draft", params={"doc_ids": ",".join(doc_ids)})).json()


async def record_payment(token: str, entity_id: str, data: dict) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"/docs/{entity_id}/payment", json=data)).json()


async def get_doc_fund_open(token: str, entity_id: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.get(f"/docs/{entity_id}/fund-open")).json()


# ---------------------------------------------------------------------------
# CRM / contacts
# ---------------------------------------------------------------------------

async def list_contacts(token: str, params: dict | None = None) -> dict:
    async with _api_client(token) as c:
        data = _raise(await c.get("/crm/contacts", params=params or {})).json()
        # Normalise: backend now returns {items, total}; keep backward compat for callers
        if isinstance(data, list):
            return {"items": data, "total": len(data)}
        return data


async def get_contact(token: str, contact_id: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.get(f"/crm/contacts/{contact_id}")).json()


async def patch_contact(token: str, contact_id: str, data: dict) -> dict:
    """data is a flat dict of field->value; wraps into fields_changed format."""
    async with _api_client(token) as c:
        fields_changed = await _wrap_fields_changed(c, f"/crm/contacts/{contact_id}", data)
        return _raise(await c.patch(f"/crm/contacts/{contact_id}", json={"fields_changed": fields_changed})).json()


async def create_contact(token: str, data: dict) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post("/crm/contacts", json=data)).json()


# ---------------------------------------------------------------------------
# Accounting
# ---------------------------------------------------------------------------

async def get_chart(token: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.get("/accounting/chart")).json()


async def seed_chart(token: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post("/accounting/chart/seed")).json()


async def create_account(token: str, data: dict) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post("/accounting/accounts", json=data)).json()


async def patch_account(token: str, code: str, data: dict) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.patch(f"/accounting/accounts/{code}", json=data)).json()


async def get_ledger(token: str, account_code: str, params: dict | None = None) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.get(f"/accounting/ledger/{account_code}", params=params or {})).json()


async def get_trial_balance(token: str, params: dict | None = None) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.get("/accounting/trial-balance", params=params or {})).json()


async def get_opening_tie_out(token: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.get("/accounting/opening-tie-out")).json()


async def get_pnl(token: str, params: dict | None = None) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.get("/accounting/pnl", params=params or {})).json()


async def get_balance_sheet(token: str, params: dict | None = None) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.get("/accounting/balance-sheet", params=params or {})).json()


async def get_journal(token: str, params: dict | None = None) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.get("/accounting/journal", params=params or {})).json()


async def get_extended_journal(token: str, params: dict | None = None) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.get("/accounting/extended-journal", params=params or {})).json()


async def get_doc_gl_impact(token: str, doc_id: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.get(f"/accounting/journal/by-doc/{doc_id}")).json()


async def get_general_ledger(token: str, params: dict | None = None) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.get("/accounting/general-ledger", params=params or {})).json()


async def get_soa(token: str, contact_id: str, params: dict | None = None) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.get(f"/accounting/soa/{contact_id}", params=params or {})).json()


async def get_cash_flow(token: str, params: dict | None = None) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.get("/accounting/cash-flow", params=params or {})).json()


async def create_journal_entry(token: str, data: dict) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post("/accounting/journal-entries", json=data)).json()


async def bulk_void_journal_entries(token: str, je_ids: list[str], reason: str | None = None) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post("/accounting/journal-entries/bulk-void",
                                   json={"je_ids": je_ids, "reason": reason})).json()


async def get_bank_accounts(token: str, include_inactive: bool = False) -> dict:
    async with _api_client(token) as c:
        params = {"include_inactive": "true"} if include_inactive else {}
        return _raise(await c.get("/accounting/bank-accounts", params=params)).json()


async def get_bank_account(token: str, bank_id: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.get(f"/accounting/bank-accounts/{bank_id}")).json()


async def get_bank_reconciliations(token: str, bank_id: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.get(f"/accounting/bank-accounts/{bank_id}/reconciliations")).json()


# ── Bank statements: read, preview, import, then each bank's lines ─────────────

_RECON = "/accounting/reconciliation"


async def bank_files(token: str, files: list[tuple[str, bytes, str]]) -> dict:
    """POST the bank page's statement files or a client's receipts; returns {"file_ids": [...]}."""
    from celerp.ai import deadlines
    budget = deadlines.upload_budget_s(sum(len(data) for _, data, _ in files))
    async with _bulk_api_client(token, timeout=budget) as c:
        return _raise(await c.post(f"{_RECON}/files", files=[("files", f) for f in files])).json()


async def read_statement(token: str, data: dict) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"{_RECON}/read-statement", json=data)).json()


async def statement_preview(token: str, job_id: str, statements: list[dict] | None = None,
                            column_map: dict | None = None, reading: dict | None = None) -> dict:
    """The reading job's statements checked for import; ``statements`` re-checks them
    with edited header figures, ``column_map`` with a tabular file's columns named and
    ``reading`` with the answers to what the file leaves open."""
    path = f"{_RECON}/statement-preview/{_segment(job_id)}"
    async with _api_client(token) as c:
        if statements is None:
            return _raise(await c.get(path)).json()
        return _raise(await c.post(path, json={"statements": statements, "column_map": column_map,
                                               "reading": reading})).json()


async def import_statement(token: str, data: dict) -> dict:
    async with _api_client(token, timeout=60.0) as c:
        return _raise(await c.post(f"{_RECON}/import-statement", json=data)).json()


async def bank_groups(token: str, bank_id: str, view: str = "open", q: str = "") -> dict:
    async with _api_client(token) as c:
        return _raise(await c.get(f"{_RECON}/bank/{_segment(bank_id)}/groups", params={"view": view, "q": q})).json()


async def bank_action(token: str, bank_id: str, action: str, data: dict) -> dict:
    """One of a bank's line actions: suggest, resolve, unmatch, complete, ask or withdraw-question."""
    async with _api_client(token, timeout=120.0) as c:
        return _raise(await c.post(f"{_RECON}/bank/{_segment(bank_id)}/{_segment(action)}", json=data)).json()


async def delete_statement(token: str, session_id: str, key: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.request("DELETE", f"{_RECON}/{_segment(session_id)}",
                                      json={"idempotency_key": key})).json()


async def bank_questions(token: str, status: str = "open") -> dict:
    async with _api_client(token) as c:
        return _raise(await c.get("/accounting/bank-questions", params={"status": status})).json()


async def answer_bank_question(token: str, line_id: str, data: dict) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"/accounting/bank-questions/{_segment(line_id)}/answer", json=data)).json()


async def create_bank_account(token: str, data: dict) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post("/accounting/bank-accounts", json=data)).json()


async def patch_bank_account(token: str, bank_id: str, data: dict) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.patch(f"/accounting/bank-accounts/{bank_id}", json=data)).json()


async def create_transfer(token: str, data: dict) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post("/accounting/transfers", json=data)).json()


async def reopen_reconciliation(token: str, session_id: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"/accounting/reconciliation/{session_id}/reopen")).json()


async def unmatch_recon_entries(token: str, session_id: str, je_ids: list[str]) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"/accounting/reconciliation/{session_id}/unmatch", json={"je_ids": je_ids})).json()


async def write_off_recon(token: str, session_id: str, data: dict) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"/accounting/reconciliation/{session_id}/write-off", json=data)).json()


async def get_recon_rules(token: str, bank_account_id: str | None = None) -> dict:
    async with _api_client(token) as c:
        params = {"bank_account_id": bank_account_id} if bank_account_id else {}
        return _raise(await c.get("/accounting/rules", params=params)).json()


async def create_recon_rule(token: str, data: dict) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post("/accounting/rules", json=data)).json()


async def patch_recon_rule(token: str, rule_id: str, data: dict) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.patch(f"/accounting/rules/{rule_id}", json=data)).json()


async def delete_recon_rule(token: str, rule_id: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.delete(f"/accounting/rules/{rule_id}")).json()


# ---------------------------------------------------------------------------
# Reports
# ---------------------------------------------------------------------------

async def get_ar_aging(token: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.get("/reports/ar-aging")).json()


async def get_ap_aging(token: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.get("/reports/ap-aging")).json()


async def get_sales_report(token: str, params: dict | None = None) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.get("/reports/sales", params=params or {})).json()


async def get_purchases_report(token: str, params: dict | None = None) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.get("/reports/purchases", params=params or {})).json()


async def get_expiring(token: str, days: int = 30) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.get("/reports/expiring", params={"days": days})).json()



# ---------------------------------------------------------------------------
# Subscriptions
# ---------------------------------------------------------------------------

async def list_subscriptions(token: str, params: dict | None = None) -> dict:
    """Returns {items: [...], total: N}."""
    async with _api_client(token) as c:
        return _raise(await c.get("/subscriptions", params=params or {})).json()


async def list_ledger(token: str, params: dict | None = None) -> dict:
    """A page of the events History shows, by the /ledger filters ``params``."""
    p = {"resolve": "true", **(params or {}), "history": "true"}
    async with _api_client(token) as c:
        return _raise(await c.get("/ledger", params=p)).json()


async def entity_history(token: str, entity_id: str, query: dict, *, limit: int,
                         cursor: dict) -> tuple[dict, dict]:
    """One page of a record's history, newest first, read from ``cursor`` ({"before": id},
    {"after": id} or {} for the newest) with the ledger filters ``query``; and the filter
    choices over the record's whole history."""
    async with _api_client(token) as c:
        page, facets = await asyncio.gather(
            c.get("/ledger", params={"entity_id": entity_id, "resolve": "true", "history": "true", "limit": limit,
                                     **cursor, **query}),
            c.get("/ledger/facets", params={"entity_id": entity_id}))
    return _raise(page).json(), _raise(facets).json()


SUBSCRIPTION_ACTIONS = ("activate", "generate-due", "bill-early", "pause", "resume", "cancel")
PERIOD_ACTIONS = ("skip", "unskip", "reopen", "send")


async def subscription_action(token: str, entity_id: str, action: str, body: dict | None = None) -> dict:
    if action not in SUBSCRIPTION_ACTIONS:
        raise ValueError(f"Unknown subscription action: {action}")
    async with _api_client(token) as c:
        return _raise(await c.post(f"/subscriptions/{entity_id}/{action}", json=body)).json()


async def subscription_billing_owner(token: str, entity_id: str, body: dict) -> dict:
    """Preview (dry_run) or confirm who bills an agreement imported from Stripe."""
    async with _api_client(token) as c:
        return _raise(await c.post(f"/subscriptions/{entity_id}/billing-owner", json=body)).json()


async def subscription_billing_owner_settle(token: str, entity_id: str, body: dict) -> dict:
    """Check with Stripe again on a change of who bills still moving, or say who bills it."""
    async with _api_client(token) as c:
        return _raise(await c.post(f"/subscriptions/{entity_id}/billing-owner/settle", json=body)).json()


async def amend_subscription(token: str, entity_id: str, body: dict) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"/subscriptions/{entity_id}/amend", json=body)).json()


async def get_subscription_collection(token: str, entity_id: str) -> dict:
    """Whether Celerp Connect offers automatic collection, and the agreement payer's card on file."""
    async with _api_client(token) as c:
        return _raise(await c.get(f"/subscriptions/{entity_id}/collection")).json()


async def subscription_setup_link(token: str, entity_id: str, body: dict) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"/subscriptions/{entity_id}/collection/setup-link", json=body)).json()


async def revoke_subscription_card(token: str, entity_id: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"/subscriptions/{entity_id}/collection/revoke")).json()


async def get_subscription_periods(token: str, entity_id: str, *, before: int | None = None) -> dict:
    """Returns one bounded page, newest period first, with an older-page cursor."""
    async with _api_client(token) as c:
        return _raise(await c.get(f"/subscriptions/{entity_id}/periods",
                                  params={"before": before} if before is not None else None)).json()


async def subscription_period_action(token: str, entity_id: str, k: int, action: str, body: dict | None = None) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"/subscriptions/{entity_id}/periods/{k}/{action}", json=body)).json()


async def update_subscription_schedule(token: str, entity_id: str, changes: dict) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.patch(f"/subscriptions/{entity_id}/schedule", json=changes)).json()


HISTORY_ACTIONS = ("confirm", "set-aside", "withdraw")


async def subscription_history_action(token: str, entity_id: str, doc_id: str, action: str,
                                      body: dict | None = None) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"/subscriptions/{entity_id}/history/{doc_id}/{action}", json=body)).json()


async def subscriptions_due(token: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.get("/subscriptions/due")).json()


async def generate_all_due(token: str, items: list[dict]) -> dict:
    """Bill the chosen periods in bounded batches; retries keep each period identity."""
    results = []
    async with _api_client(token) as c:
        for start in range(0, len(items), 50):
            batch = _raise(await c.post("/subscriptions/generate-due",
                                        json={"items": items[start:start + 50]})).json()
            results.extend(batch["results"])
    billed = sum(bool(row.get("ok")) for row in results)
    return {"results": results, "billed": billed, "refused": len(results) - billed}


async def subscriptions_catch_up(token: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.get("/subscriptions/catch-up")).json()


async def run_subscriptions_catch_up(token: str, items: list[dict]) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post("/subscriptions/catch-up/run", json={"items": items})).json()


async def subscriptions_summary(token: str, everything: bool = False) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.get("/subscriptions/summary", params={"all": "true"} if everything else {})).json()


async def subscriptions_metrics(token: str, params: dict) -> dict:
    """Returns {currency, months, cohorts}: MRR, ARR, churn and cohorts by month."""
    async with _api_client(token) as c:
        return _raise(await c.get("/subscriptions/metrics", params=params)).json()


async def subscriptions_members(token: str) -> dict:
    """Returns {items: [...]}: every member with their standing today."""
    async with _api_client(token) as c:
        return _raise(await c.get("/subscriptions/members")).json()


async def donor_statements_preview(token: str, params: dict) -> dict:
    """Returns {donors, wording, period}: each donor of the period (``from``/``to``, an open end
    left out) with their gifts, email and whether their statement under the current wording was
    sent, and the period's dates as the API resolved them."""
    async with _api_client(token) as c:
        return _raise(await c.get("/donors/statements/preview", params=params)).json()


async def send_donor_statements(token: str, date_from: str, date_to: str, confirm: bool,
                                resend: dict[str, str]) -> dict:
    """Returns {results}: each donor's statement sent, skipped without an email, or failed;
    *resend* maps each donor to send again to the number of the send it asks for."""
    async with _api_client(token, timeout=60.0) as c:
        return _raise(await c.post("/donors/statements/send", json={
            "from": date_from, "to": date_to, "confirm": confirm, "resend": resend})).json()


async def get_donor_wording(token: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.get("/donors/statements/wording")).json()


async def set_donor_wording(token: str, text: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.put("/donors/statements/wording", json={"text": text})).json()


async def donor_statement_pdf(token: str, contact_id: str, params: dict) -> bytes:
    async with _api_client(token, timeout=30.0) as c:
        return _raise(await c.get(f"/donors/{_segment(contact_id)}/statement.pdf", params=params)).content


async def acknowledge_subscriptions_summary(token: str, keys: list[str]) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post("/subscriptions/summary/ack", json={"keys": keys})).json()


# ---------------------------------------------------------------------------
# Manufacturing
# ---------------------------------------------------------------------------

async def list_mfg_orders(token: str, params: dict | None = None) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.get("/manufacturing", params=params or {})).json()


async def get_mfg_order(token: str, order_id: str) -> dict:
    """A single production run (raises 404 through APIError for an unknown id)."""
    async with _api_client(token) as c:
        return _raise(await c.get(f"/manufacturing/{order_id}")).json()


async def manufacturing_to_make(token: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.get("/manufacturing/to-make")).json()


async def manufacturing_make_work_orders(token: str, lines: list[dict], complete: bool = False, *,
                                         idempotency_key: str) -> dict:
    """Create one work order per selected demand line (each {item_id, doc_id}), linked 1:1 to its
    source order, for the line's shortfall. With complete=True, also issue/receive/close each.
    The key names the user's action: sending it again makes nothing more."""
    async with _api_client(token) as c:
        return _raise(await c.post("/manufacturing/to-make/make", json={
            "lines": lines, "complete": complete, "idempotency_key": idempotency_key})).json()


async def manufacturing_requirements(token: str, item_ids: list[str]) -> dict:
    """Aggregated raw-material + sub-assembly requirements to make the selected products' shortfall."""
    async with _api_client(token) as c:
        return _raise(await c.post("/manufacturing/to-make/requirements",
                                   json={"item_ids": item_ids})).json()


async def manufacturing_bulk_run_action(token: str, run_ids: list[str], action: str, *,
                                        idempotency_key: str) -> dict:
    """Apply a lifecycle action (start/issue/return/complete/hold/resume/cancel) to many runs at once."""
    async with _api_client(token) as c:
        return _raise(await c.post("/manufacturing/bulk-action", json={
            "run_ids": run_ids, "action": action, "idempotency_key": idempotency_key})).json()


async def manufacturing_item_hub(token: str, item_id: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.get(f"/manufacturing/items/{item_id}/hub")).json()




async def set_item_recipe(token: str, entity_id: str, recipe: dict) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.put(f"/manufacturing/items/{entity_id}/recipe", json=recipe)).json()


async def set_item_workflow(token: str, entity_id: str, workflow: dict) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.put(f"/manufacturing/items/{entity_id}/workflow", json=workflow)).json()


async def recost_dependents(token: str, entity_id: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"/manufacturing/items/{entity_id}/recost-dependents")).json()


# Every call below changes a run or stock, so each takes the key of the user's action, minted
# by the page before it sends and sent again unchanged on a retry: the server then records
# the action once. A new action gets a new key.


async def build_item(token: str, item_id: str, quantity: float, complete: bool = False, *,
                     idempotency_key: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"/manufacturing/items/{item_id}/build", json={
            "quantity": quantity, "complete": complete, "idempotency_key": idempotency_key})).json()


async def start_mfg_order(token: str, order_id: str, *, idempotency_key: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"/manufacturing/{order_id}/start",
                                   json={"idempotency_key": idempotency_key})).json()


async def issue_mfg_order(token: str, order_id: str, items: list[dict] | None = None, *,
                          idempotency_key: str) -> dict:
    """Issue components into a run (decrements them; auto-advances to In Progress). None = issue all."""
    async with _api_client(token) as c:
        return _raise(await c.post(f"/manufacturing/{order_id}/issue",
                                   json={"items": items, "idempotency_key": idempotency_key})).json()


async def receive_mfg_order(token: str, order_id: str, quantity: float | None = None, *,
                            idempotency_key: str) -> dict:
    """Receive finished goods from a run as a discrete lot. None = receive all remaining."""
    async with _api_client(token) as c:
        return _raise(await c.post(f"/manufacturing/{order_id}/receive",
                                   json={"quantity": quantity, "idempotency_key": idempotency_key})).json()


async def complete_mfg_order(token: str, order_id: str, data: dict | None = None, *, idempotency_key: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"/manufacturing/{order_id}/complete",
                                   json={**(data or {}), "idempotency_key": idempotency_key})).json()


async def cancel_mfg_order(token: str, order_id: str, reason: str | None = None, *, idempotency_key: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"/manufacturing/{order_id}/cancel",
                                   json={"reason": reason, "idempotency_key": idempotency_key})).json()


async def return_mfg_materials(token: str, order_id: str, *, idempotency_key: str) -> dict:
    """Return everything issued to a run to the lots it came from."""
    async with _api_client(token) as c:
        return _raise(await c.post(f"/manufacturing/{order_id}/return",
                                   json={"idempotency_key": idempotency_key})).json()


async def undo_mfg_receipt(token: str, order_id: str, lot_item_id: str, *, idempotency_key: str) -> dict:
    """Undo one receipt of a run: its lot leaves stock and its value goes back to the run."""
    async with _api_client(token) as c:
        return _raise(await c.post(f"/manufacturing/{order_id}/undo-receipt",
                                   json={"lot_item_id": lot_item_id, "idempotency_key": idempotency_key})).json()


async def mfg_reconcile_needs(token: str, order_id: str) -> dict:
    """Why a run needs reconciling, and the components whose value reconciling it records."""
    async with _api_client(token) as c:
        return _raise(await c.get(f"/manufacturing/{order_id}/reconcile")).json()


async def reconcile_mfg_order(token: str, order_id: str, data: dict, *, idempotency_key: str) -> dict:
    """Record the value of each component in a run needing reconciliation and the account it comes off."""
    async with _api_client(token) as c:
        return _raise(await c.post(f"/manufacturing/{order_id}/reconcile",
                                   json={**data, "idempotency_key": idempotency_key})).json()


async def repair_mfg_output(token: str, order_id: str, *, idempotency_key: str) -> dict:
    """Discard what an older release recorded as received from a run without making any stock."""
    async with _api_client(token) as c:
        return _raise(await c.post(f"/manufacturing/{order_id}/repair-output",
                                   json={"idempotency_key": idempotency_key})).json()


async def reopen_mfg_order(token: str, order_id: str, *, idempotency_key: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"/manufacturing/{order_id}/reopen",
                                   json={"idempotency_key": idempotency_key})).json()


async def hold_mfg_order(token: str, order_id: str, reason: str | None = None, *, idempotency_key: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"/manufacturing/{order_id}/hold",
                                   json={"reason": reason, "idempotency_key": idempotency_key})).json()


async def resume_mfg_order(token: str, order_id: str, *, idempotency_key: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"/manufacturing/{order_id}/resume",
                                   json={"idempotency_key": idempotency_key})).json()


async def schedule_mfg_order(token: str, order_id: str, fields: dict, *, idempotency_key: str) -> dict:
    """Set scheduling fields (due_date / planned_start / priority) on a run."""
    async with _api_client(token) as c:
        return _raise(await c.post(f"/manufacturing/{order_id}/schedule",
                                   json={**fields, "idempotency_key": idempotency_key})).json()


# ── Work Centers (manufacturing master data) ──────────────────────────────────
async def list_work_centers(token: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.get("/manufacturing/work-centers")).json()


async def create_work_center(token: str, data: dict) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post("/manufacturing/work-centers", json=data)).json()


async def patch_work_center(token: str, wc_id: str, data: dict) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.patch(f"/manufacturing/work-centers/{wc_id}", json=data)).json()


async def set_default_work_center(token: str, wc_id: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.patch(f"/manufacturing/work-centers/{wc_id}/is_default")).json()


async def delete_work_center(token: str, wc_id: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.delete(f"/manufacturing/work-centers/{wc_id}")).json()


async def update_mfg_settings(token: str, mfg: dict) -> dict:
    """Persist the manufacturing settings block under company.settings.manufacturing."""
    async with _api_client(token) as c:
        return _raise(await c.patch("/companies/me", json={"settings": {"manufacturing": mfg}})).json()


# ---------------------------------------------------------------------------
# CSV export
# ---------------------------------------------------------------------------

async def _stream_get(token: str, path: str, *, params: dict | None = None,
                      timeout_message: str, first_byte_timeout: float = 300.0):
    """GET a streaming endpoint on the BULK transport, body streamed not buffered.
    Returns (chunk_iterator, headers).

    The one streaming helper behind every long/large local download (CSV exports,
    backup archives). Each can run long or reach many GB, so they ride the small
    bulk pool: a slow export or a multi-GB download can never hold one of the
    interactive connection slots ordinary page requests need. The UI must not
    re-read the whole body into memory (that would defeat the backend's streaming
    and pin a connection for the full read); the caller pipes the iterator
    straight into a ClosingStreamingResponse, and the httpx client + response stay
    open until the iterator ends or is closed. Content-Length is forwarded so the browser
    shows a real download progress bar. PoolTimeout (bulk pool saturated -> 503
    retryable) is caught before TimeoutException (slow upstream -> 504), the same
    order the shared error mapping uses, because PoolTimeout subclasses it."""
    client = _local_client(token, timeout=httpx.Timeout(first_byte_timeout, connect=10.0), bulk=True)
    try:
        resp = await client.send(client.build_request("GET", path, params=params or {}), stream=True)
    except httpx.PoolTimeout as exc:
        await client.aclose()
        raise APIError(503, saturation_message()) from exc
    except httpx.TimeoutException as exc:
        await client.aclose()
        raise APIError(504, timeout_message) from exc
    except httpx.ConnectError as exc:
        await client.aclose()
        raise APIError(503, _connect_message()) from exc
    if resp.status_code >= 400:
        body = await resp.aread()
        await resp.aclose()
        await client.aclose()
        text = body.decode("utf-8", "replace")
        try:
            import json as _json
            parsed = _json.loads(body)
        except ValueError:
            parsed = None
        raise _api_error(resp.status_code, parsed, text)
    headers = {
        k: resp.headers[k]
        for k in ("content-length", "content-disposition", "content-type")
        if k in resp.headers
    }

    return _OpenStream(resp, client), headers


class _OpenStream:
    """The body of an opened streaming response, chunk by chunk. It owns the response and
    its client: both close when the body ends, when reading fails, or when it is closed,
    also before reading begins (a generator closed before its first chunk would skip its
    cleanup and leave the connection open)."""

    def __init__(self, resp: httpx.Response, client: httpx.AsyncClient):
        self._resp, self._client = resp, client
        self._chunks = resp.aiter_bytes()

    def __aiter__(self) -> "_OpenStream":
        return self

    async def __anext__(self) -> bytes:
        try:
            return await self._chunks.__anext__()
        except BaseException:
            await self.aclose()
            raise

    async def aclose(self) -> None:
        await self._resp.aclose()
        await self._client.aclose()


async def export_items_csv(token: str, params: dict | None = None) -> bytes:
    async with _bulk_api_client(token) as c:
        r = _raise(await c.get("/items/export/csv", params=params or {}))
        return r.content


async def export_docs_csv(token: str, params: dict | None = None):
    """GET /docs/export/csv, streamed on the bulk transport. Returns (iter, headers)."""
    return await _stream_get(token, "/docs/export/csv", params=params,
                             timeout_message=t("api.export_timed_out"))


async def export_contacts_csv(token: str, params: dict | None = None) -> bytes:
    async with _bulk_api_client(token) as c:
        r = _raise(await c.get("/crm/contacts/export/csv", params=params or {}))
        return r.content


# ---------------------------------------------------------------------------
# Lists
# ---------------------------------------------------------------------------

async def numbered_ids(token: str, resource: str, number: str, doc_type: str | None = None,
                       contact: str | None = None) -> list[str]:
    """Ids of the ``resource`` ("docs" or "lists") records numbered exactly ``number``, of
    ``contact`` when given (documents only)."""
    params = {k: v for k, v in (("number", number), ("doc_type", doc_type), ("contact", contact)) if v}
    async with _api_client(token) as c:
        return _raise(await c.get(f"/{resource}/numbered", params=params)).json()["ids"]


async def list_lists(token: str, params: dict | None = None) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.get("/lists", params=params or {})).json()


async def get_list(token: str, entity_id: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.get(f"/lists/{entity_id}")).json()


async def get_list_summary(token: str, params: dict | None = None) -> dict:
    """List status counts; ``params`` are the index filters the cards summarise."""
    async with _api_client(token) as c:
        return _raise(await c.get("/lists/summary", params=params or {})).json()


async def create_list(token: str, data: dict) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post("/lists", json=data)).json()


async def patch_list(token: str, entity_id: str, data: dict, expected_version: int | None = None) -> dict:
    async with _api_client(token) as c:
        fields_changed = await _wrap_fields_changed(c, f"/lists/{entity_id}", data)
        body: dict = {"fields_changed": fields_changed}
        if expected_version is not None:
            body["expected_version"] = expected_version
        return _raise(await c.patch(f"/lists/{entity_id}", json=body)).json()


async def _reprice_entity(
    token: str, resource: str, entity_id: str, price_list: str, expected_version: int,
) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(
            f"/{resource}/{entity_id}/reprice",
            json={"price_list": price_list, "expected_version": expected_version},
        )).json()


async def reprice_doc(token: str, entity_id: str, price_list: str, expected_version: int) -> dict:
    return await _reprice_entity(token, "docs", entity_id, price_list, expected_version)


async def reprice_list(token: str, entity_id: str, price_list: str, expected_version: int) -> dict:
    return await _reprice_entity(token, "lists", entity_id, price_list, expected_version)


async def get_list_page(token: str, entity_id: str, offset: int = 0, limit: int = 100) -> dict:
    """One bounded page of a list's stored lines, with the list header and page metadata.

    Returns {"list": {...stored header without line_items, plus id and version...},
    "items": [...raw stored slice...], "total": int, "version": int,
    "item_meta": {entity_id: flattened item dict}} where items is the raw stored slice
    of positions [offset:offset+limit) and item_meta is the catalog metadata for exactly
    the page's ids (the server enriches it in the same call, so the detail view needs no
    follow-up metadata read). The server hard-caps limit at 100 and applies the effective
    value. An older server that omits item_meta leaves it absent and the caller degrades
    to each line's stored values.
    """
    async with _api_client(token) as c:
        return _raise(await c.get(
            f"/lists/{entity_id}/page",
            params={"offset": offset, "limit": limit},
        )).json()


async def patch_list_line_page(token: str, entity_id: str, page: list[dict], offset: int,
                               original_count: int, expected_version: int | None) -> dict:
    """Save one page slice of a list's lines by position.

    Replaces the stored window [offset:offset+original_count) the client loaded with the
    submitted page: a shorter page deletes tail rows, a longer one inserts. off-window rows
    are untouched. Calls the slice endpoint directly rather than through _wrap_fields_changed,
    so it does not trigger the extra full-list GET that the bare-field patch wrapper performs.
    """
    body: dict = {"line_items": page, "offset": offset, "original_count": original_count,
                  "expected_version": expected_version}
    async with _api_client(token) as c:
        return _raise(await c.patch(f"/lists/{entity_id}/line-page", json=body)).json()


# ── Inventory audits (a list_type=audit on the unified /lists lifecycle) ──────
async def create_audit(token: str, location_id: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post("/lists/audit", json={"location_id": location_id})).json()


async def get_audit(token: str, entity_id: str) -> dict:
    return await get_list(token, entity_id)


async def scan_codes(token: str, kind: str, entity_id: str, barcode: str, price_list: str | None = None,
                     run_key: str | None = None) -> dict:
    """Post one batched scan run to a list or document (kind "lists" or "docs")."""
    body: dict = {"barcode": barcode}
    if price_list:
        body["price_list"] = price_list
    if run_key:
        body["run_key"] = run_key
    async with _api_client(token) as c:
        return _raise(await c.post(f"/{kind}/{entity_id}/scan", json=body)).json()


async def set_audit_count(token: str, entity_id: str, item_id: str, counted_qty: float | None) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.patch(f"/lists/{entity_id}/line/{item_id}", json={"counted_qty": counted_qty})).json()


# ── Inventory write-offs (a list_type=writeoff on the unified /lists lifecycle) ──
async def create_writeoff(token: str, entity_ids: list[str]) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post("/lists/writeoff", json={"entity_ids": entity_ids})).json()


async def set_writeoff_line(token: str, entity_id: str, *, line_id: str | None = None, item_id: str | None = None, qty_out: float | None = None, account: str | None = None, comment: str | None = None) -> dict:
    body: dict = {}
    if line_id is not None: body["line_id"] = line_id
    if item_id is not None: body["item_id"] = item_id
    if qty_out is not None: body["qty_out"] = qty_out
    if account is not None: body["account"] = account
    if comment is not None: body["comment"] = comment
    async with _api_client(token) as c:
        return _raise(await c.post(f"/lists/{entity_id}/writeoff-line", json=body)).json()


async def move_transfer(token: str, entity_id: str, to_location_id: str | None = None,
                        expected_version: int | None = None) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"/lists/{entity_id}/move", json={
            "to_location_id": to_location_id, "expected_version": expected_version})).json()


async def set_scanned(token: str, entity_id: str, line_ids: list[str], scanned: bool = True) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"/lists/{entity_id}/set-scanned", json={"line_ids": line_ids, "scanned": scanned})).json()


async def change_list_type(token: str, entity_id: str, list_type: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"/lists/{entity_id}/change-type", json={"list_type": list_type})).json()


async def send_list(token: str, entity_id: str, data: dict | None = None) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"/lists/{entity_id}/send", json=data or {})).json()


async def unmark_list_sent(token: str, entity_id: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"/lists/{entity_id}/unmark-sent")).json()


async def list_action(token: str, entity_id: str, action: str) -> dict:
    """Unified lifecycle/terminal action: finalize, revert-to-draft, adjust, undo-adjust, receive."""
    async with _api_client(token) as c:
        return _raise(await c.post(f"/lists/{entity_id}/{action}")).json()


async def finalize_list(token: str, entity_id: str) -> dict:
    return await list_action(token, entity_id, "finalize")


async def revert_list(token: str, entity_id: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"/lists/{entity_id}/revert-to-draft", json={})).json()


async def void_list(token: str, entity_id: str, reason: str | None = None) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"/lists/{entity_id}/void", json={"reason": reason} if reason else {})).json()


async def delete_list(token: str, entity_id: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.delete(f"/lists/{entity_id}")).json()


async def get_list_old_rule_total(token: str, entity_id: str) -> dict:
    """{"stored", "current"} totals of a list an earlier version totalled, or nulls when they agree."""
    async with _api_client(token) as c:
        return _raise(await c.get(f"/lists/{entity_id}/old-rule-total")).json()


async def convert_list(token: str, entity_id: str, target_type: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"/lists/{entity_id}/convert", json={"target_type": target_type})).json()


async def duplicate_list(token: str, entity_id: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"/lists/{entity_id}/duplicate", json={})).json()


async def list_doc_notes(token: str, entity_id: str) -> list[dict]:
    async with _api_client(token) as c:
        return _raise(await c.get(f"/docs/{entity_id}/notes")).json()


async def add_doc_note(token: str, entity_id: str, note: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"/docs/{entity_id}/notes", json={"note": note})).json()


async def update_doc_note(token: str, entity_id: str, note_id: str, note: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.patch(f"/docs/{entity_id}/notes/{note_id}", json={"note": note})).json()


async def delete_doc_note(token: str, entity_id: str, note_id: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.delete(f"/docs/{entity_id}/notes/{note_id}")).json()


async def list_list_notes(token: str, entity_id: str) -> list[dict]:
    async with _api_client(token) as c:
        return _raise(await c.get(f"/lists/{entity_id}/notes")).json()


async def add_list_note(token: str, entity_id: str, note: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"/lists/{entity_id}/notes", json={"note": note})).json()


async def update_list_note(token: str, entity_id: str, note_id: str, note: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.patch(f"/lists/{entity_id}/notes/{note_id}", json={"note": note})).json()


async def delete_list_note(token: str, entity_id: str, note_id: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.delete(f"/lists/{entity_id}/notes/{note_id}")).json()


async def export_lists_csv(token: str, params: dict | None = None):
    """GET /lists/export/csv, streamed. Returns (chunk_iterator, headers)."""
    return await _stream_get(token, "/lists/export/csv", params=params,
                             timeout_message=t("api.export_timed_out"))


# ---------------------------------------------------------------------------
# T1: Document conversion (quotation → invoice)
# ---------------------------------------------------------------------------

async def convert_doc(token: str, entity_id: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"/docs/{entity_id}/convert")).json()


async def invoice_lines(token: str, memo_id: str, body: dict) -> dict:
    """Invoice chosen goods out on a memo (Invoice selected)."""
    async with _api_client(token) as c:
        return _raise(await c.post(f"/docs/{memo_id}/invoice-lines", json=body)).json()


async def invoice_lines_preview(token: str, memo_id: str, body: dict) -> dict:
    """What Invoice selected would do with these goods (a dry run; nothing is saved)."""
    async with _api_client(token) as c:
        return _raise(await c.post(f"/docs/{memo_id}/invoice-lines", json={**body, "dry_run": True})).json()


async def back_to_memo(token: str, entity_id: str, *, line_ids: list[str] | None = None,
                       idempotency_key: str | None = None) -> dict:
    """Send chosen lines of a draft invoice back to the memos they were invoiced from."""
    async with _api_client(token) as c:
        return _raise(await c.post(f"/docs/{entity_id}/back-to-memo", json={
            "line_ids": line_ids or [], "idempotency_key": idempotency_key})).json()


async def set_memo_tax_rate(token: str, memo_id: str, rate: float, binding: str, idempotency_key: str) -> dict:
    """Set the tax rate of an issued memo whose tax was entered as an amount, confirming the
    preview whose ``binding`` is sent; the same ``idempotency_key`` sent again returns the first result."""
    async with _api_client(token) as c:
        return _raise(await c.post(f"/docs/{memo_id}/tax-rate", json={
            "tax_rate": rate, "binding": binding, "idempotency_key": idempotency_key})).json()


async def memo_tax_rate_preview(token: str, memo_id: str, rate: float) -> dict:
    """The tax and total a memo tax rate would give, with their binding (a dry run; nothing is saved)."""
    async with _api_client(token) as c:
        return _raise(await c.post(f"/docs/{memo_id}/tax-rate", json={"tax_rate": rate, "dry_run": True})).json()


async def create_shipment_from_docs(token: str, doc_ids: list[str]) -> dict:
    """Create ONE draft shipping document from one or more issued invoices/memos."""
    async with _api_client(token) as c:
        return _raise(await c.post("/docs/shipment", json={"doc_ids": doc_ids})).json()


# ---------------------------------------------------------------------------
# T2: PO receive
# ---------------------------------------------------------------------------

async def receive_po(token: str, entity_id: str, data: dict) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"/docs/{entity_id}/receive", json=data)).json()



# ---------------------------------------------------------------------------
# T3: Item actions
# ---------------------------------------------------------------------------

async def adjust_item(token: str, entity_id: str, new_qty: float) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"/items/{entity_id}/adjust", json={"new_qty": new_qty})).json()


async def return_item_to_vendor(token: str, entity_id: str, quantity: float, reason: str | None, **key) -> dict:
    """Send goods back to the supplier: on the document that brought them in, or, when no one
    document did, by taking them off the quantity on hand."""
    source_doc = (await get_item(token, entity_id)).get("source_doc")
    if source_doc:
        return await return_goods(token, source_doc, {
            "items": [{"item_id": entity_id, "quantity_returned": quantity}], "notes": reason, **key})
    async with _api_client(token) as c:
        return _raise(await c.post(f"/items/{entity_id}/adjust",
                                   json={"returned_qty": quantity, "reason": reason, **key})).json()


async def transfer_item(token: str, entity_id: str, location_id: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"/items/{entity_id}/transfer", json={"to_location_id": location_id})).json()


async def set_item_price(token: str, entity_id: str, price_type: str, new_price: float) -> dict:
    # Normalize price_type: accept either raw price list name ("Retail") or
    # conventional key ("retail_price"). Always emit the conventional key so
    # projection state is consistent with the item.pricing.set handler which
    # writes current[price_type] directly.
    if not price_type.endswith("_price"):
        price_type = f"{price_type.lower()}_price"
    async with _api_client(token) as c:
        return _raise(await c.post(f"/items/{entity_id}/price", json={"price_type": price_type, "new_price": new_price})).json()


async def reserve_item(token: str, entity_id: str, quantity: float, reference: str | None = None) -> dict:
    async with _api_client(token) as c:
        payload: dict = {"quantity": quantity}
        if reference:
            payload["reference"] = reference
        return _raise(await c.post(f"/items/{entity_id}/reserve", json=payload)).json()


async def unreserve_item(token: str, entity_id: str, quantity: float) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"/items/{entity_id}/unreserve", json={"quantity": quantity})).json()


async def expire_item(token: str, entity_id: str, reason: str | None = None) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"/items/{entity_id}/expire", json={"reason": reason})).json()



async def set_item_status(token: str, entity_id: str, status: str, reason: str | None = None) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post("/items/bulk/status", json={"entity_ids": [entity_id], "status": status, "reason": reason})).json()


async def create_item(token: str, data: dict) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post("/items", json=data)).json()


async def split_item(token: str, entity_id: str, payload: dict) -> dict:
    """payload: {"children": [...], "mother_qty": float|None, "mother_weight": float|None}"""
    async with _api_client(token) as c:
        return _raise(await c.post(f"/items/{entity_id}/split", json=payload)).json()


async def transform_item(token: str, entity_id: str, payload: dict) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"/items/{entity_id}/transform", json=payload)).json()


async def split_preview(token: str, entity_id: str, child_sku: str | None = None) -> dict:
    params: dict = {}
    if child_sku:
        params["child_sku"] = child_sku
    async with _api_client(token) as c:
        return _raise(await c.get(f"/items/{entity_id}/split-preview", params=params)).json()


def _merge_body(source_entity_ids: list[str], target_sku_from: str, resulting_sku: str | None) -> dict:
    """What a merge asks for. The preview and the confirmation send the same body, so
    the fingerprint the preview returns matches only the merge the user reviewed."""
    body: dict = {"source_entity_ids": source_entity_ids, "target_sku_from": target_sku_from}
    if resulting_sku is not None:
        body["resulting_sku"] = resulting_sku
    return body


async def merge_items(
    token: str,
    source_entity_ids: list[str],
    target_sku_from: str,
    plan_fingerprint: str | None,
    resulting_sku: str | None = None,
    idempotency_key: str | None = None,
) -> dict:
    """Confirm a merge with the fingerprint of the preview the user reviewed."""
    body = _merge_body(source_entity_ids, target_sku_from, resulting_sku)
    if plan_fingerprint:
        body["plan_fingerprint"] = plan_fingerprint
    if idempotency_key:
        body["idempotency_key"] = idempotency_key
    async with _api_client(token) as c:
        return _raise(await c.post("/items/merge", json=body)).json()


async def preview_merge(token: str, source_entity_ids: list[str], target_sku_from: str,
                        resulting_sku: str | None = None) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post("/items/merge/preview",
                                   json=_merge_body(source_entity_ids, target_sku_from, resulting_sku))).json()


async def undo_merge(token: str, entity_id: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"/items/{entity_id}/undo-merge")).json()


async def bulk_set_status(token: str, entity_ids: list[str], status: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post("/items/bulk/status", json={"entity_ids": entity_ids, "status": status})).json()


async def make_items_available(token: str, entity_ids: list[str]) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post("/items/bulk/make-available", json={"entity_ids": entity_ids})).json()


async def revert_items_to_draft(token: str, entity_ids: list[str], reason: str | None = None) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post("/items/bulk/revert-to-draft", json={"entity_ids": entity_ids, "reason": reason})).json()


async def set_connector_item_sync(
    token: str, platform: str, entity_ids: list[str], action: str,
    confirm_link: dict[str, str] | None = None,
) -> dict:
    """Publish, unpublish, stop or resume items on a store; ``confirm_link`` maps each
    item to the existing store product a person agreed to link it to."""
    async with _api_client(token, timeout=60.0) as c:
        return _raise(await c.post(
            f"/connector-items/{platform}/sync",
            json={"entity_ids": entity_ids, "action": action, "confirm_link": confirm_link or {}},
        )).json()


async def bulk_transfer(token: str, entity_ids: list[str], to_location_id: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post("/items/bulk/transfer", json={"entity_ids": entity_ids, "to_location_id": to_location_id})).json()


async def bulk_delete(token: str, entity_ids: list[str], untouched_samples_only: bool = False) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post("/items/bulk/delete", json={
            "entity_ids": entity_ids, "untouched_samples_only": untouched_samples_only})).json()


async def bulk_restore_deleted(token: str, entity_ids: list[str]) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post("/items/bulk/restore-deleted", json={"entity_ids": entity_ids})).json()


async def bulk_expire(token: str, entity_ids: list[str]) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post("/items/bulk/expire", json={"entity_ids": entity_ids})).json()



# ---------------------------------------------------------------------------
# T5: Deals pipeline
# ---------------------------------------------------------------------------

async def list_deals(token: str, params: dict | None = None) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.get("/crm/deals", params=params or {})).json()


async def create_deal(token: str, data: dict) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post("/crm/deals", json=data)).json()


async def move_deal_stage(token: str, deal_id: str, stage: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.patch(f"/crm/deals/{deal_id}/stage", json={"new_stage": stage})).json()


async def mark_deal_won(token: str, deal_id: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"/crm/deals/{deal_id}/won")).json()


async def mark_deal_lost(token: str, deal_id: str, reason: str | None = None) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"/crm/deals/{deal_id}/lost", json={"reason": reason})).json()


async def get_deal(token: str, deal_id: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.get(f"/crm/deals/{deal_id}")).json()


async def patch_deal(token: str, deal_id: str, data: dict) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.patch(f"/crm/deals/{deal_id}", json=data)).json()


async def delete_deal(token: str, deal_id: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.delete(f"/crm/deals/{deal_id}")).json()


async def reopen_deal(token: str, deal_id: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"/crm/deals/{deal_id}/reopen")).json()


async def add_contact_tags(token: str, contact_id: str, tags: list[str]) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"/crm/contacts/{contact_id}/tags", json={"tags": tags})).json()


# ---------------------------------------------------------------------------
# Contact people / addresses / notes
# ---------------------------------------------------------------------------

async def add_contact_person(token: str, contact_id: str, data: dict) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"/crm/contacts/{contact_id}/people", json=data)).json()


async def update_contact_person(token: str, contact_id: str, person_id: str, data: dict) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.patch(f"/crm/contacts/{contact_id}/people/{person_id}", json=data)).json()


async def remove_contact_person(token: str, contact_id: str, person_id: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.delete(f"/crm/contacts/{contact_id}/people/{person_id}")).json()


async def add_contact_address(token: str, contact_id: str, data: dict) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"/crm/contacts/{contact_id}/addresses", json=data)).json()


async def update_contact_address(token: str, contact_id: str, address_id: str, data: dict) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.patch(f"/crm/contacts/{contact_id}/addresses/{address_id}", json=data)).json()


async def remove_contact_address(token: str, contact_id: str, address_id: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.delete(f"/crm/contacts/{contact_id}/addresses/{address_id}")).json()


async def add_contact_note(token: str, contact_id: str, data: dict) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"/crm/contacts/{contact_id}/notes", json=data)).json()


async def list_contact_notes(token: str, contact_id: str) -> list[dict]:
    async with _api_client(token) as c:
        return _raise(await c.get(f"/crm/contacts/{contact_id}/notes")).json()


async def update_contact_note(token: str, contact_id: str, note_id: str, data: dict) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.patch(f"/crm/contacts/{contact_id}/notes/{note_id}", json=data)).json()


async def delete_contact_note(token: str, contact_id: str, note_id: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.delete(f"/crm/contacts/{contact_id}/notes/{note_id}")).json()


async def get_contact_tags_vocabulary(token: str) -> list[dict]:
    async with _api_client(token) as c:
        return _raise(await c.get("/companies/me/contact-tags")).json()


async def patch_contact_tags_vocabulary(token: str, tags: list[dict]) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.patch("/companies/me/contact-tags", json={"tags": tags})).json()


async def get_contact_defaults(token: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.get("/companies/me/contact-defaults")).json()


async def patch_contact_defaults(token: str, defaults: dict) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.patch("/companies/me/contact-defaults", json={"defaults": defaults})).json()


async def upload_contact_file(token: str, contact_id: str, file_data: bytes, filename: str, content_type: str, description: str = "", document_tag: str = "") -> dict:
    async with _bulk_api_client(token) as c:
        files = {"file": (filename, file_data, content_type)}
        data = {"description": description, "document_tag": document_tag}
        return _raise(await c.post(f"/crm/contacts/{contact_id}/files", files=files, data=data)).json()


async def tag_contact_file(token: str, contact_id: str, file_id: str, document_tag: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"/crm/contacts/{contact_id}/files/{file_id}/tag", data={"document_tag": document_tag})).json()


async def patch_contact_file_description(token: str, contact_id: str, file_id: str, description: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.patch(f"/crm/contacts/{contact_id}/files/{file_id}/description", data={"description": description})).json()


async def delete_contact_file(token: str, contact_id: str, file_id: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.delete(f"/crm/contacts/{contact_id}/files/{file_id}")).json()


async def download_contact_file(token: str, contact_id: str, file_id: str) -> httpx.Response:
    async with _bulk_api_client(token) as c:
        r = _raise(await c.get(f"/crm/contacts/{contact_id}/files/{file_id}"))
        return r


async def upload_doc_file(token: str, entity_id: str, file_data: bytes, filename: str, content_type: str, description: str = "", document_tag: str = "", *, resource: str = "docs") -> dict:
    async with _bulk_api_client(token) as c:
        files = {"file": (filename, file_data, content_type)}
        data = {"description": description, "document_tag": document_tag}
        return _raise(await c.post(f"/{resource}/{entity_id}/files", files=files, data=data)).json()


async def tag_doc_file(token: str, entity_id: str, file_id: str, document_tag: str, *, resource: str = "docs") -> dict:
    async with _api_client(token) as c:
        return _raise(await c.patch(f"/{resource}/{entity_id}/files/{file_id}/tag", data={"document_tag": document_tag})).json()


async def patch_doc_file_description(token: str, entity_id: str, file_id: str, description: str, *, resource: str = "docs") -> dict:
    async with _api_client(token) as c:
        return _raise(await c.patch(f"/{resource}/{entity_id}/files/{file_id}/description", data={"description": description})).json()


async def delete_doc_file(token: str, entity_id: str, file_id: str, *, resource: str = "docs") -> dict:
    async with _api_client(token) as c:
        return _raise(await c.delete(f"/{resource}/{entity_id}/files/{file_id}")).json()


async def download_doc_file(token: str, entity_id: str, file_id: str, *, resource: str = "docs") -> httpx.Response:
    async with _bulk_api_client(token) as c:
        return _raise(await c.get(f"/{resource}/{entity_id}/files/{file_id}"))


async def download_doc_einvoice(token: str, entity_id: str, fmt: str) -> httpx.Response:
    """An issued invoice or credit note as a UBL or CII e-invoice (``fmt`` "ubl" or "cii")."""
    async with _bulk_api_client(token) as c:
        return _raise(await c.get(f"/docs/{_segment(entity_id)}/{_segment(fmt)}"))


async def download_item_file(token: str, entity_id: str, file_id: str) -> httpx.Response:
    async with _bulk_api_client(token) as c:
        return _raise(await c.get(f"/items/{entity_id}/files/{file_id}"))


def file_disposition(resp: httpx.Response, kind: str) -> str:
    """The Content-Disposition for forwarding a downloaded file as ``kind`` (inline or
    attachment), with the API's own file-name parameters kept as sent. A name outside
    latin-1 arrives only as RFC 5987 ``filename*``; reading just ``filename=`` loses it."""
    params = resp.headers.get("content-disposition", "").partition(";")[2].strip()
    return f"{kind}; {params}" if params else kind


async def get_item_thumbnail(token: str, entity_id: str, file_id: str) -> httpx.Response:
    """Fetch the list thumbnail bytes; a cloud-stored preview is followed to its URL."""
    async with _bulk_api_client(token) as c:
        return _raise(await c.get(f"/items/{entity_id}/files/{file_id}/thumbnail", follow_redirects=True))


async def patch_location(token: str, location_id: str, data: dict) -> dict:
    async with _api_client(token) as c:
        result = _raise(await c.patch(f"/companies/me/locations/{location_id}", json=data)).json()
    _invalidate_inventory_metadata()
    return result


# ---------------------------------------------------------------------------
# T7: Payment refund
# ---------------------------------------------------------------------------

async def refund_payment(token: str, entity_id: str, data: dict) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"/docs/{entity_id}/refund", json=data)).json()


async def void_payment(token: str, entity_id: str, payment_index: int, void_reason: str = "",
                       idempotency_key: str | None = None) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"/docs/{entity_id}/void-payment", json={
            "payment_index": payment_index, "void_reason": void_reason, "idempotency_key": idempotency_key,
        })).json()


async def delete_payment(token: str, entity_id: str, payment_index: int, delete_reason: str = "",
                         idempotency_key: str | None = None) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.request("DELETE", f"/docs/{entity_id}/payments/{payment_index}", json={
            "delete_reason": delete_reason, "idempotency_key": idempotency_key,
        })).json()


async def _apply_note(token: str, path: str, target_doc_id: str, amount: float, date: str | None,
                      idempotency_key: str | None) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(path, json={
            "target_doc_id": target_doc_id, "amount": amount, "date": date, "idempotency_key": idempotency_key,
        })).json()


async def apply_credit_note(token: str, cn_id: str, target_doc_id: str, amount: float, date: str | None = None,
                            idempotency_key: str | None = None) -> dict:
    return await _apply_note(token, f"/docs/{cn_id}/apply-to-invoice", target_doc_id, amount, date, idempotency_key)


async def apply_supplier_credit(token: str, note_id: str, target_doc_id: str, amount: float, date: str | None = None,
                                idempotency_key: str | None = None) -> dict:
    return await _apply_note(token, f"/docs/{note_id}/apply-to-bill", target_doc_id, amount, date, idempotency_key)


async def refund_credit_note(token: str, cn_id: str, amount: float, date: str | None = None,
                             method: str | None = None, bank_account: str | None = None,
                             reference: str | None = None, idempotency_key: str | None = None) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"/docs/{cn_id}/cn-refund", json={
            "amount": amount, "date": date, "method": method,
            "bank_account": bank_account, "reference": reference, "idempotency_key": idempotency_key,
        })).json()


async def bulk_payment(token: str, doc_ids: list[str], amount: float, payment_date: str | None = None,
                       method: str | None = None, bank_account: str | None = None,
                       reference: str | None = None, idempotency_key: str | None = None) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post("/docs/bulk-payment", json={
            "doc_ids": doc_ids, "amount": amount, "payment_date": payment_date,
            "method": method, "bank_account": bank_account, "reference": reference,
            "idempotency_key": idempotency_key,
        })).json()


async def bulk_accounting_sync(
    token: str, entity_ids: list[str], excluded: bool, operation_id: str,
) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post("/docs/accounting-sync/bulk", json={
            "entity_ids": entity_ids, "excluded": excluded, "operation_id": operation_id,
        })).json()


# ---------------------------------------------------------------------------
# Sprint 6a: Activity feed
# ---------------------------------------------------------------------------

async def get_activity(token: str, limit: int = 15) -> list[dict]:
    async with _api_client(token) as c:
        r = await c.get("/dashboard/activity", params={"limit": limit})
        if r.is_error:
            return []
        return r.json().get("activities", [])


async def search_activity(token: str, *, q: str = "", date_from: str = "", date_to: str = "", page: int = 1, per_page: int = 50) -> dict:
    async with _api_client(token) as c:
        params = {"page": page, "per_page": per_page}
        if q:
            params["q"] = q
        if date_from:
            params["date_from"] = date_from
        if date_to:
            params["date_to"] = date_to
        r = await c.get("/dashboard/activity/search", params=params)
        if r.is_error:
            return {"activities": [], "total": 0, "page": 1, "per_page": per_page, "pages": 1}
        return r.json()

async def get_dashboard_kpis(token: str) -> dict:
    """GET /dashboard/kpis - full KPI payload for vertical-aware dashboard rendering."""
    async with _api_client(token) as c:
        r = await c.get("/dashboard/kpis")
        if r.is_error:
            return {}
        return r.json()


# ---------------------------------------------------------------------------
# Sprint S8: Document share links
# ---------------------------------------------------------------------------

async def get_share_status(token: str, entity_id: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.get(f"/docs/{entity_id}/share")).json()


async def get_share_state(token: str, entity_id: str) -> dict:
    """Read-only: {'active': bool}. Does not mint a token (page-load light)."""
    async with _api_client(token) as c:
        return _raise(await c.get(f"/docs/{entity_id}/share/state")).json()


async def create_share_link(token: str, entity_id: str, expires_at: str | None = None) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"/docs/{entity_id}/share", json={"expires_at": expires_at})).json()


async def revoke_share_link(token: str, entity_id: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.delete(f"/docs/{entity_id}/share")).json()


async def get_payments_status(token: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.get("/payments/status")).json()


async def get_unmatched_payments(token: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.get("/payments/unmatched")).json()


async def get_unmatched_invoices(token: str, reference: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.get("/payments/unmatched/invoices", params={"reference": reference})).json()


async def record_unmatched_payment(token: str, reference: str, entity_id: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post("/payments/unmatched/record",
                                   json={"reference": reference, "entity_id": entity_id})).json()


async def set_unmatched_paid_date(token: str, reference: str, paid_on: str | None) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post("/payments/unmatched/paid-date",
                                   json={"reference": reference, "paid_on": paid_on})).json()


async def get_unmatched_refund_invoices(token: str, refund_id: str, cycle: int) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.get("/payments/unmatched/refunds/invoices",
                                  params={"refund_id": refund_id, "cycle": cycle})).json()


async def apply_unmatched_refund(token: str, refund_id: str, cycle: int, entity_id: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post("/payments/unmatched/refunds/apply",
                                   json={"refund_id": refund_id, "cycle": cycle, "entity_id": entity_id})).json()


async def unapply_unmatched_refund(token: str, refund_id: str, cycle: int) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post("/payments/unmatched/refunds/unapply",
                                   json={"refund_id": refund_id, "cycle": cycle})).json()


async def get_payments_enabled(token: str) -> bool:
    """Cached payments flag - cheap per-render gate (no cloud round-trip)."""
    async with _api_client(token) as c:
        return bool(_raise(await c.get("/payments/enabled")).json().get("enabled"))


async def start_payments_connect(token: str) -> dict:
    """Begin Stripe Connect onboarding; returns {url} to redirect the merchant to."""
    async with _api_client(token) as c:
        return _raise(await c.post("/payments/connect")).json()


async def disconnect_payments(token: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post("/payments/disconnect")).json()


# ---------------------------------------------------------------------------
# AI assistant
# ---------------------------------------------------------------------------

async def ai_conversation_create(token: str, session_token: str, title: str | None = None) -> dict:
    """POST /ai/conversations - start a new conversation. Returns {"id", ...}."""
    async with _ai_api_client(token, session_token) as c:
        return _raise(await c.post("/ai/conversations", json={"title": title})).json()


async def ai_conversation_get(token: str, session_token: str, conversation_id: str) -> dict:
    """GET /ai/conversations/{id} - the conversation: its newest messages, older ones
    still carrying actions, and ``older_actions``, the cursor of older ones beyond those."""
    async with _ai_api_client(token, session_token) as c:
        return _raise(await c.get(f"/ai/conversations/{conversation_id}")).json()


async def ai_older_actions(token: str, session_token: str, conversation_id: str,
                           before_at: str, before_id: str) -> dict:
    """GET /ai/conversations/{id}/older-actions - the next older page of messages that
    still carry actions, before the cursor (before_at, before_id): {"messages",
    "older_actions"}, the cursor of the page after it or None."""
    async with _ai_api_client(token, session_token) as c:
        return _raise(await c.get(f"/ai/conversations/{conversation_id}/older-actions",
                                  params={"before_at": before_at, "before_id": before_id})).json()


async def ai_conversation_query(token: str, session_token: str, conversation_id: str,
                                query: str, file_ids: list[str] | None = None,
                                document_mode: str = "chat", operation_id: str = "") -> dict:
    """POST /ai/conversations/{id}/query - ask a question in a conversation.

    ``operation_id`` is the question's id; the same id with the same question
    asks it again. A question that already has an answer returns it: {"answer",
    "model_used", "tools_called", "pending_actions", "message_id", "asked_again",
    "error", "error_code", "retryable"}; each pending action carries its own
    message_id and tool_call_id for confirmation. Otherwise it starts as a job and
    returns at once with {"job_id", "message_id", "asked_again"}: the thread polls
    ``ai_question_state`` for a question, ``ai_batch_status`` for a reading job.
    """
    payload: dict = {"query": query}
    if file_ids:
        payload["file_ids"] = file_ids
    if document_mode != "chat":
        payload["document_mode"] = document_mode
    if operation_id:
        payload["operation_id"] = operation_id
    from celerp.ai import deadlines
    async with _ai_api_client(token, session_token, timeout=deadlines.UI_REQUEST_S) as c:
        return _raise(await c.post(f"/ai/conversations/{conversation_id}/query", json=payload)).json()


async def ai_question_state(token: str, session_token: str, conversation_id: str, question_id: str) -> dict:
    """GET /ai/conversations/{id}/questions/{question} - where a question stands:
    {"state": "running" | "answered" | "failed" | "interrupted", "promoted", "waiting",
    "notice", "message"}; ``message`` is the stored reply once the question ended."""
    from celerp.ai import deadlines
    async with _ai_api_client(token, session_token, timeout=deadlines.UI_REQUEST_S) as c:
        return _raise(await c.get(f"/ai/conversations/{conversation_id}/questions/{question_id}")).json()


async def ai_confirm_action(token: str, session_token: str, conversation_id: str,
                            message_id: str, tool_call_id: str, *, run_again: bool = False) -> dict:
    """POST /ai/conversations/{id}/confirm - execute one confirmed pending action.

    Sends IDs only, never business arguments; ``run_again`` repeats a change whose
    outcome is unknown. Returns {"tool_call_id", "title", "ok", "status",
    "action_status", "data", "error", "continued_job_id"}, plus "shown_once" when
    the change generated a secret.
    """
    from celerp.ai import deadlines
    async with _ai_api_client(token, session_token, timeout=deadlines.ACTIONS_TIMEOUT_S) as c:
        return _raise(await c.post(
            f"/ai/conversations/{conversation_id}/confirm",
            json={"message_id": message_id, "tool_call_id": tool_call_id, "run_again": run_again},
        )).json()


async def ai_dismiss_action(token: str, session_token: str, conversation_id: str,
                            message_id: str, tool_call_id: str) -> dict:
    """POST /ai/conversations/{id}/dismiss - persist dismissal of one proposal."""
    from celerp.ai import deadlines
    async with _ai_api_client(token, session_token, timeout=deadlines.UI_REQUEST_S) as c:
        return _raise(await c.post(
            f"/ai/conversations/{conversation_id}/dismiss",
            json={"message_id": message_id, "tool_call_id": tool_call_id},
        )).json()


async def ai_confirm_all(token: str, session_token: str, conversation_id: str,
                         message_id: str, tool_call_ids: list[str] | None = None) -> dict:
    """POST /ai/conversations/{id}/confirm-all - execute the pending actions on one
    message, or only the selected ``tool_call_ids``, in proposal order.

    Returns {"results": [{"tool_call_id", "name", "title", "ok", "status", "data", "error"}],
    "completed", "failed"}.
    """
    body: dict = {"message_id": message_id}
    if tool_call_ids is not None:
        body["tool_call_ids"] = tool_call_ids
    from celerp.ai import deadlines
    async with _ai_api_client(token, session_token, timeout=deadlines.ACTIONS_TIMEOUT_S) as c:
        return _raise(await c.post(
            f"/ai/conversations/{conversation_id}/confirm-all", json=body,
        )).json()



async def ai_dismiss_all(token: str, session_token: str, conversation_id: str,
                         message_id: str, tool_call_ids: list[str]) -> dict:
    """POST /ai/conversations/{id}/dismiss-all - dismiss selected proposals."""
    from celerp.ai import deadlines
    async with _ai_api_client(token, session_token, timeout=deadlines.UI_REQUEST_S) as c:
        return _raise(await c.post(
            f"/ai/conversations/{conversation_id}/dismiss-all",
            json={"message_id": message_id, "tool_call_ids": tool_call_ids},
        )).json()


async def ai_job_proposals(token: str, session_token: str, conversation_id: str, job_id: str) -> dict:
    """POST /ai/conversations/{id}/jobs/{job}/proposals - bill proposals from a finished reading job.

    Returns {"message_id", "answer", "pending_actions"}; calling again returns the same.
    """
    from celerp.ai import deadlines
    async with _ai_api_client(token, session_token, timeout=deadlines.ACTIONS_TIMEOUT_S) as c:
        return _raise(await c.post(
            f"/ai/conversations/{conversation_id}/jobs/{job_id}/proposals",
        )).json()


async def ai_batch_status(token: str, session_token: str, job_id: str) -> dict:
    """GET /ai/batch/{id} - status and per-file results of a reading job."""
    async with _ai_api_client(token, session_token) as c:
        return _raise(await c.get(f"/ai/batch/{job_id}")).json()


async def ai_job_cancel(token: str, session_token: str, job_id: str) -> dict:
    """POST /ai/jobs/{id}/cancel - stop a running job; what it finished is kept."""
    from celerp.ai import deadlines
    async with _ai_api_client(token, session_token, timeout=deadlines.UI_REQUEST_S) as c:
        return _raise(await c.post(f"/ai/jobs/{job_id}/cancel")).json()


async def ai_job_resume(token: str, session_token: str, job_id: str) -> dict:
    """POST /ai/jobs/{id}/resume - send what a stopped job left unsent."""
    from celerp.ai import deadlines
    async with _ai_api_client(token, session_token, timeout=deadlines.UI_REQUEST_S) as c:
        return _raise(await c.post(f"/ai/jobs/{job_id}/resume")).json()


async def ai_conversations_list(token: str, session_token: str) -> list[dict]:
    """GET /ai/conversations - list conversations for sidebar."""
    async with _ai_api_client(token, session_token) as c:
        return _raise(await c.get("/ai/conversations?limit=100&include_protected=true")).json()


async def ai_memory_get(token: str, session_token: str) -> dict:
    """GET /ai/memory - get AI memory for current company."""
    async with _ai_api_client(token, session_token) as c:
        return _raise(await c.get("/ai/memory")).json()


async def ai_memory_clear(token: str, session_token: str) -> None:
    """DELETE /ai/memory - clear AI memory for current company."""
    async with _ai_api_client(token, session_token) as c:
        _raise(await c.delete("/ai/memory"))


async def ai_upload(token: str, session_token: str, files: list[tuple[str, bytes, str]]) -> dict:
    """POST /ai/upload - upload files for AI processing.

    files: list of (filename, content_bytes, content_type).
    Returns {"file_ids": [...]}.
    """
    multipart = [("files", (name, data, ct)) for name, data, ct in files]
    from celerp.ai import deadlines
    budget = deadlines.upload_budget_s(sum(len(data) for _, data, _ in files))
    async with _ai_api_client(token, session_token, timeout=budget, bulk=True) as c:
        return _raise(await c.post("/ai/upload", files=multipart)).json()


async def ai_usage_stats(token: str, session_token: str = "", *, period: str = "month") -> dict:
    """GET /ai/usage-stats - per-user questions and credits, ``period`` month or all."""
    params = {"period": period}
    if session_token:
        async with _ai_api_client(token, session_token) as c:
            return _raise(await c.get("/ai/usage-stats", params=params)).json()
    async with _api_client(token) as c:
        return _raise(await c.get("/ai/usage-stats", params=params)).json()


async def ai_quota_status(token: str, session_token: str = "") -> dict:
    """GET /ai/quota-status - get current quota usage for UI badge."""
    if session_token:
        async with _ai_api_client(token, session_token) as c:
            return _raise(await c.get("/ai/quota-status")).json()
    async with _api_client(token) as c:
        return _raise(await c.get("/ai/quota-status")).json()


# ---------------------------------------------------------------------------
# Import history
# ---------------------------------------------------------------------------

async def list_import_batches(token: str) -> dict:
    """GET /items/import/batches — list all import batches for the company."""
    async with _api_client(token) as c:
        return _raise(await c.get("/items/import/batches")).json()


async def undo_import_batch(token: str, batch_id: str) -> dict:
    """POST /items/import/batches/{batch_id}/undo — undo an import batch."""
    async with _bulk_api_client(token, timeout=1800.0) as c:
        return _raise(await c.post(f"/items/import/batches/{batch_id}/undo")).json()


# ---------------------------------------------------------------------------
# Module management
# ---------------------------------------------------------------------------

async def get_modules(token: str) -> list[dict]:
    """GET /companies/me/modules — list installed modules with enabled state.

    The API reports what its own process loaded. A module can also fail in this
    (UI) process, for example when its UI routes do not register, so this
    process's own load failures are laid over the rows: such a module shows as
    not running, with its reason."""
    from celerp.modules.loader import load_errors

    async with _api_client(token) as c:
        rows = _raise(await c.get("/companies/me/modules")).json()
    local_errors = load_errors()
    for row in rows:
        error = local_errors.get(row.get("name"))
        if error:
            row["running"] = False
            row["load_error"] = error
    return rows


async def enable_module(token: str, module_name: str) -> dict:
    """POST /companies/me/modules/{name}/enable — enable a module (admin only)."""
    async with _api_client(token) as c:
        result = _raise(await c.post(f"/companies/me/modules/{module_name}/enable")).json()
    _invalidate_inventory_metadata()
    return result


async def disable_module(token: str, module_name: str) -> dict:
    """POST /companies/me/modules/{name}/disable: disable a module (admin only). The
    turn-off can wait MODULE_SETTLE_SECONDS for the company's running work in the module,
    so this waits longer than that and always gets its outcome."""
    async with _api_client(token, timeout=MODULE_SETTLE_SECONDS + 30) as c:
        result = _raise(await c.post(f"/companies/me/modules/{module_name}/disable")).json()
    _invalidate_inventory_metadata()
    return result


async def delete_module(token: str, module_name: str) -> dict:
    """POST /companies/me/modules/{name}/delete - remove a disabled, non-default module (admin only)."""
    async with _api_client(token) as c:
        result = _raise(await c.post(f"/companies/me/modules/{module_name}/delete")).json()
    _invalidate_inventory_metadata()
    return result


async def purge_module_data(token: str, module_name: str) -> dict:
    """POST /companies/me/modules/{name}/purge-data - drop the module's prefixed tables (admin only).

    Carries no preview data: the server re-derives the drop list from the manifest
    prefix, so displayed counts are never replayed as input."""
    async with _api_client(token) as c:
        result = _raise(await c.post(f"/companies/me/modules/{module_name}/purge-data")).json()
    _invalidate_inventory_metadata()
    return result


async def import_module_zip(token: str, filename: str, data: bytes,
                            source: str = "sideloaded") -> dict:
    """POST /companies/me/modules/import - install a module from a .zip (admin only).

    `source` records the module's provenance (a plain sideload by default; the
    community-import surface passes "community")."""
    async with _bulk_api_client(token) as c:
        return _raise(await c.post(
            "/companies/me/modules/import",
            files={"file": (filename, data, "application/zip")},
            data={"source": source},
        )).json()


async def import_module_path(token: str, path: str) -> dict:
    """POST /companies/me/modules/import-path - install a module from a local folder."""
    async with _api_client(token) as c:
        return _raise(await c.post("/companies/me/modules/import-path", json={"path": path})).json()


async def buy_module(token: str, slug: str, kind: str, custom_text: str = "") -> dict:
    """POST /companies/me/modules/buy - get a Stripe Checkout URL for a paid module.
    custom_text carries the buyer-language purchase disclosures shown on the
    Checkout page."""
    payload: dict = {"slug": slug, "kind": kind}
    if custom_text:
        payload["custom_text"] = custom_text
    async with _api_client(token) as c:
        return _raise(await c.post("/companies/me/modules/buy", json=payload)).json()


async def module_licenses(token: str) -> list[str]:
    """GET /companies/me/modules/licenses - slugs with an active license."""
    async with _api_client(token) as c:
        r = await c.get("/companies/me/modules/licenses")
        return (r.json().get("licensed", []) or []) if r.status_code == 200 else []


async def marketplace_download(token: str, slug: str) -> dict:
    """POST /companies/me/modules/marketplace-download - fetch a marketplace
    module from the relay and stage it for install (the download can take a
    while). Returns the download reference the following Install takes. The long
    fetch rides the bulk pool so it cannot hold an interactive connection slot."""
    async with _bulk_api_client(token, timeout=90.0) as c:
        return _raise(await c.post("/companies/me/modules/marketplace-download",
                                   json={"slug": slug})).json()


async def marketplace_install(token: str, ref: str) -> dict:
    """POST /companies/me/modules/marketplace-install - install the marketplace
    download *ref* names. The module lands disabled, ready to enable."""
    async with _api_client(token) as c:
        return _raise(await c.post("/companies/me/modules/marketplace-install",
                                   json={"ref": ref})).json()


async def installation_owner(token: str) -> bool | None:
    """GET /system/installation-owner - whether this login owns the installation.

    None when the check fails. Callers test truthiness, so a failure still reads
    as not the owner and installation-wide controls are offered only on a
    confirmed answer; a page that states "you are not the owner" acts only on False."""
    try:
        async with _api_client(token) as c:
            r = _raise(await c.get("/system/installation-owner"))
        return r.json().get("installation_owner") is True
    except Exception:
        return None


async def restart_system(token: str) -> dict:
    """POST /system/restart - graceful restart; the process manager respawns."""
    async with _api_client(token) as c:
        return _raise(await c.post("/system/restart")).json()


async def get_start_report(token: str) -> dict:
    """GET /system/start-report - why the last start held the records back, if it did."""
    async with _api_client(token) as c:
        return _raise(await c.get("/system/start-report")).json()


async def doctor_report(token: str) -> dict:
    """POST /admin/doctor - the record checks as a report only (dry run, no repairs).
    The checks scan every record, so they get the long timeout."""
    async with _api_client(token, timeout=120.0) as c:
        return _raise(await c.post("/admin/doctor")).json()


# ---------------------------------------------------------------------------
# Verticals / Category Library
# ---------------------------------------------------------------------------

async def list_verticals_categories(token: str) -> list[dict]:
    """GET /companies/verticals/categories — list all category definitions."""
    async with _api_client(token) as c:
        return _raise(await c.get("/companies/verticals/categories")).json()


async def list_verticals_presets(token: str) -> list[dict]:
    """GET /companies/verticals/presets — list all vertical presets."""
    async with _api_client(token) as c:
        return _raise(await c.get("/companies/verticals/presets")).json()


async def apply_vertical_preset(token: str, vertical: str) -> dict:
    """POST /companies/me/apply-preset?vertical=X — seed category schemas from a preset."""
    async with _api_client(token) as c:
        result = _raise(await c.post("/companies/me/apply-preset", params={"vertical": vertical})).json()
    _invalidate_inventory_metadata()
    return result


async def apply_vertical_category(token: str, name: str) -> dict:
    """POST /companies/me/apply-category?name=X — seed a single category schema."""
    async with _api_client(token) as c:
        result = _raise(await c.post("/companies/me/apply-category", params={"name": name})).json()
    _invalidate_inventory_metadata()
    return result


async def create_category(token: str, name: str) -> dict:
    """POST /companies/me/categories — create a new empty category."""
    async with _api_client(token) as c:
        result = _raise(await c.post("/companies/me/categories", json={"name": name})).json()
    _invalidate_inventory_metadata()
    return result


async def rename_category(token: str, category_key: str, new_name: str) -> dict:
    """PATCH /companies/me/categories/{key} — rename category and update all item projections."""
    async with _api_client(token) as c:
        result = _raise(await c.patch(f"/companies/me/categories/{category_key}", json={"name": new_name})).json()
    _invalidate_inventory_metadata()
    return result


async def delete_category(token: str, category_key: str) -> dict:
    """DELETE /companies/me/categories/{key} — delete category (403 if items reference it)."""
    async with _api_client(token) as c:
        result = _raise(await c.delete(f"/companies/me/categories/{category_key}")).json()
    _invalidate_inventory_metadata()
    return result


async def get_category_income_accounts(token: str) -> dict:
    """GET /companies/me/category-income-accounts: {category key: revenue account code}."""
    async with _api_client(token) as c:
        return _raise(await c.get("/companies/me/category-income-accounts")).json()


async def set_category_income_account(token: str, category_key: str, code: str | None) -> dict:
    """PUT /companies/me/categories/{key}/income-account: the account the category's items
    sell on, or None to clear it."""
    async with _api_client(token) as c:
        return _raise(await c.put(f"/companies/me/categories/{_segment(category_key)}/income-account",
                                  json={"income_account": code})).json()


async def set_category_gift(token: str, category_key: str, gift: bool) -> dict:
    """PUT /companies/me/categories/{key}/gift: whether the category's items are gifts (their
    sales never defer revenue)."""
    async with _api_client(token) as c:
        return _raise(await c.put(f"/companies/me/categories/{_segment(category_key)}/gift",
                                  json={"gift": gift})).json()


# ── Period Lock + Fiscal Year Close ──────────────────────────────────────────

async def get_period_lock(token: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.get("/accounting/period-lock")).json()


async def set_period_lock(token: str, lock_date: str | None) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post("/accounting/period-lock", json={"lock_date": lock_date})).json()


async def journal_prefill(token: str, je_id: str) -> dict:
    """A new journal entry's fields copied from journal entry ``je_id``."""
    async with _api_client(token) as c:
        return _raise(await c.get(f"/accounting/journal-entries/{_segment(je_id)}/prefill")).json()


async def journals_from_accountant(token: str) -> list[dict]:
    async with _api_client(token) as c:
        return _raise(await c.get("/accounting/journal-entries/from-accountant")).json()["items"]


async def reverse_from_accountant(token: str, je_id: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"/accounting/journal-entries/{_segment(je_id)}/reverse")).json()


async def peer_holds(token: str) -> dict:
    """GET records held for an account or a fund on each line, and the accounts sync added, newest first."""
    async with _api_client(token) as c:
        return _raise(await c.get("/accounting/peer/holds")).json()


async def fix_peer_hold(token: str, item_id: str, body: dict) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"/accounting/peer/holds/{_segment(item_id)}/fix", json=body)).json()


async def post_peer_hold_funds(token: str, item_id: str, body: dict) -> dict:
    """Post a record held for funds with the choices: {revision, choices: {all, lines}, request_key}."""
    async with _api_client(token) as c:
        return _raise(await c.post(f"/accounting/peer/holds/{_segment(item_id)}/funds", json=body)).json()


async def settle_added_account(token: str, item_id: str, action: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"/accounting/peer/added/{_segment(item_id)}",
                                   json={"action": action})).json()


async def peer_review(token: str) -> dict:
    """GET each client whose accounts wait for this company's review."""
    async with _api_client(token) as c:
        return _raise(await c.get("/accounting/peer/review")).json()


async def answer_peer_review(token: str, body: dict) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post("/accounting/peer/review", json=body)).json()


async def get_posting_accounts(token: str) -> dict:
    """GET each posting role's account and status, and the accounts older stock can sit on."""
    async with _api_client(token) as c:
        return _raise(await c.get("/accounting/posting-accounts")).json()


async def set_posting_account(token: str, role: str, code: str) -> dict:
    """PUT a posting role's account."""
    async with _api_client(token) as c:
        return _raise(await c.put(f"/accounting/posting-accounts/{role}", json={"code": code})).json()


async def get_older_stock(token: str, params: dict) -> dict:
    """GET the older stock placed automatically, its placements and moves (filters ``account`` and ``q``)."""
    async with _api_client(token) as c:
        return _raise(await c.get("/accounting/older-stock", params={k: v for k, v in params.items() if v})).json()


async def move_older_stock(token: str, item_ids: list[str], code: str, key: str) -> dict:
    """POST a bulk move of older lots to inventory account ``code``, recorded once per ``key``."""
    async with _api_client(token) as c:
        return _raise(await c.post("/accounting/older-stock/move",
                                   json={"item_ids": item_ids, "code": code, "key": key})).json()


async def move_all_older_stock(token: str, filters: dict, selection: str, code: str, key: str) -> dict:
    """POST a move of every older lot matching ``filters`` (``account``, ``q``) to inventory
    account ``code``, ``selection`` being the fingerprint of the lots the user confirmed,
    recorded once per ``key``."""
    async with _api_client(token) as c:
        return _raise(await c.post("/accounting/older-stock/move-all", json={
            "account": filters.get("account"), "q": filters.get("q"), "selection": selection, "code": code,
            "key": key})).json()


async def undo_older_stock_move(token: str, move_id: str) -> dict:
    """POST the undo of an older-stock move."""
    async with _api_client(token) as c:
        return _raise(await c.post(f"/accounting/older-stock/moves/{move_id}/undo")).json()


async def retry_older_stock(token: str) -> dict:
    """POST another try at placing the older stock still awaiting an account."""
    async with _api_client(token) as c:
        return _raise(await c.post("/accounting/older-stock/retry")).json()


async def correct_older_stock(token: str, placements: list[str], kind: str) -> dict:
    """POST a correction of how older-stock placements treated their difference: ``recognize``
    books it against retained earnings, ``unresolve`` leaves it unresolved."""
    async with _api_client(token) as c:
        return _raise(await c.post("/accounting/older-stock/corrections",
                                   json={"placements": placements, "kind": kind})).json()


async def close_fiscal_year(token: str, fiscal_year_end: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post("/accounting/close-year", json={"fiscal_year_end": fiscal_year_end})).json()


async def bulk_delete_contacts(token: str, contact_ids: list) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post("/crm/contacts/bulk/delete", json={"contact_ids": contact_ids})).json()


async def merge_contacts(token: str, target_contact_id: str, source_contact_ids: list) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post("/crm/contacts/merge", json={
            "target_contact_id": target_contact_id,
            "source_contact_ids": source_contact_ids,
        })).json()


async def get_relay_status(token: str) -> dict:
    """GET /settings/cloud-status — returns {connected, relay_status, ...}."""
    async with _api_client(token) as c:
        return _raise(await c.get("/settings/cloud-status")).json()


async def get_billing_catalog(token: str) -> dict:
    """Live non-secret subscription display catalog from the relay."""
    async with _api_client(token) as c:
        data = _raise(await c.get("/settings/billing-catalog")).json()
        return data if isinstance(data, dict) else {"plans": {}}


async def get_billing_portal_url(token: str) -> str:
    """POST /settings/cloud/billing-portal - Stripe portal URL for managing the
    Celerp subscription (cancel, change card, invoices)."""
    async with _api_client(token) as c:
        return _raise(await c.post("/settings/cloud/billing-portal")).json()["portal_url"]


async def get_checkout_handoff(token: str, purpose: str) -> dict:
    """POST /settings/cloud/checkout-handoff - {instance_id, handoff_token} for the website
    checkout; both null when this installation has no Celerp account yet."""
    async with _api_client(token) as c:
        return _raise(await c.post("/settings/cloud/checkout-handoff", json={"purpose": purpose})).json()


async def get_backup_active(token: str) -> bool:
    """GET /settings/backup-active - whether a backup is running (writes paused)."""
    async with _api_client(token) as c:
        return bool(_raise(await c.get("/settings/backup-active")).json()["active"])


async def get_backup_status(token: str) -> dict:
    """GET /settings/backup-status — returns scheduler state from API process."""
    async with _api_client(token) as c:
        return _raise(await c.get("/settings/backup-status")).json()


async def list_backups(token: str) -> dict:
    """GET /backup/list — list cloud snapshots (proxied to the relay by the API)."""
    async with _api_client(token) as c:
        return _raise(await c.get("/backup/list")).json()


async def trigger_backup(token: str) -> None:
    """POST /backup/trigger — trigger an immediate cloud snapshot on the API process.

    A snapshot (pg_dump + dedup upload) can take well over 10 s; use a generous
    timeout so the UI handler gets a real success/error rather than a timeout
    exception that it can't distinguish from a connection failure. The long-held
    request rides the bulk pool so it cannot hold an interactive connection slot.
    """
    async with _bulk_api_client(token, timeout=120.0) as c:
        _raise(await c.post("/backup/trigger"))


async def export_backup(token: str, backup_id: str | None = None, *, cloud_files: bool = True):
    """GET /backup/export[/{backup_id}], streamed on the bulk transport.
    Returns (chunk_iterator, headers).

    With no ``backup_id`` this streams a fresh local export; with one it streams a
    cloud snapshot the server reassembles on the fly. Either archive can be many GB
    (DB dump + attachments), so it rides the shared streaming helper on the bulk
    pool: it is never buffered in memory and never holds an interactive connection
    slot. The server builds the archive before the first byte, copying every attachment
    kept in cloud storage into it, so it may take up to an hour; once bytes flow, each chunk
    just needs to arrive within it. ``cloud_files=False`` leaves those attachments out.
    """
    url = f"/backup/export/{backup_id}" if backup_id else "/backup/export"
    return await _stream_get(
        token, url, params=None if cloud_files else {"cloud_files": "false"},
        timeout_message=t("api.backup_timed_out"), first_byte_timeout=3600.0)


async def disconnect_relay(token: str) -> dict:
    """POST /settings/cloud-disconnect — stop gateway client, clear config."""
    async with _api_client(token) as c:
        return _raise(await c.post("/settings/cloud-disconnect")).json()


async def _with_total_timeout(awaitable, timeout: float):
    """Run one local API operation under a Python 3.10-compatible total deadline."""
    try:
        return await asyncio.wait_for(awaitable, timeout=timeout)
    except asyncio.TimeoutError as exc:
        raise APIError(504, timeout_message()) from exc


CONTROL_PLANE_TIMEOUT = 20.0


async def _control_post(token: str, path: str, payload: dict | None = None) -> dict:
    """POST a relay-backed local control route with UI headroom around its API work."""
    kwargs = {"json": payload} if payload is not None else {}

    async def _request():
        async with _api_client(token, timeout=CONTROL_PLANE_TIMEOUT) as c:
            return _raise(await c.post(path, **kwargs)).json()

    return await _with_total_timeout(_request(), CONTROL_PLANE_TIMEOUT)


async def activate_relay(
    token: str, *, explicit: bool = False, intent: str | None = None,
) -> dict:
    """POST /settings/cloud-activate with explicit activation intent."""
    chosen = intent or ("connect" if explicit else "background")
    return await _control_post(
        token, "/settings/cloud-activate", {"intent": chosen})

async def resolve_partner_claim(token: str, claim_token: str) -> dict:
    """POST /settings/partner-claim/resolve - preview the partner behind a claim
    token. Binds nothing. Returns the identity preview or a neutral error dict."""
    return await _control_post(
        token, "/settings/partner-claim/resolve", {"claim_token": claim_token})


async def accept_partner_claim(token: str, claim_token: str) -> dict:
    """POST /settings/partner-claim/accept - accept the claim; the relay binds the
    relationship and pushes the new commercial context."""
    return await _control_post(
        token, "/settings/partner-claim/accept", {"claim_token": claim_token})



async def accept_relay_tos(token: str) -> dict:
    """POST /settings/cloud-accept-tos - persist TOS, restart gateway client."""
    async with _api_client(token) as c:
        return _raise(await c.post("/settings/cloud-accept-tos")).json()



ACCOUNT_METHODS_TIMEOUT = 15.0


async def account_methods(token: str) -> dict:
    """GET /settings/account-methods with headroom for config + relay work."""
    async def _request():
        async with _api_client(token, timeout=ACCOUNT_METHODS_TIMEOUT) as c:
            return _raise(await c.get("/settings/account-methods")).json()

    return await _with_total_timeout(_request(), ACCOUNT_METHODS_TIMEOUT)


async def ai_offer(token: str) -> dict:
    """GET /settings/ai-offer - paid AI plan flag and the included AI question counts.

    The API bounds its relay read to 2 seconds; the short client timeout keeps a
    slow answer from holding up the page that asked."""
    from celerp.ai import deadlines
    async with _api_client(token, timeout=deadlines.QUOTA_READ_S) as c:
        return _raise(await c.get("/settings/ai-offer")).json()


ACCOUNT_SIGNUP_TIMEOUT = 15.0


async def account_signup(token: str, email: str) -> dict:
    """POST /settings/account-signup under a true total local-request deadline."""
    async def _request():
        async with _api_client(token, timeout=ACCOUNT_SIGNUP_TIMEOUT) as c:
            return _raise(
                await c.post("/settings/account-signup", json={"email": email})
            ).json()

    return await _with_total_timeout(_request(), ACCOUNT_SIGNUP_TIMEOUT)


async def account_status(token: str) -> dict:
    """GET /settings/account-status - poll the relay account state."""
    async with _api_client(token) as c:
        return _raise(await c.get("/settings/account-status")).json()


# Total UI-to-local-API deadline for one claim-flow request. This is an
# outer wall-clock bound; httpx.Timeout remains the per-phase guard underneath.
OTP_TIMEOUT = 15.0
CLAIM_TIMEOUT = 25.0


async def send_otp(token: str, email: str) -> dict:
    """Send claim OTP under a true total local-request deadline."""
    async def _request():
        async with _api_client(token, timeout=OTP_TIMEOUT) as c:
            return _raise(
                await c.post("/settings/cloud-send-otp", json={"email": email})
            ).json()

    return await _with_total_timeout(_request(), OTP_TIMEOUT)


async def cloud_claim(token: str, payload: dict) -> dict:
    """Claim/link under a true total local-request deadline."""
    async def _request():
        async with _api_client(token, timeout=CLAIM_TIMEOUT) as c:
            return _raise(
                await c.post("/settings/cloud-claim", json=payload)
            ).json()

    return await _with_total_timeout(_request(), CLAIM_TIMEOUT)


async def get_connectors_catalog(token: str) -> tuple[list[dict], str, bool]:
    """GET /settings/connectors-catalog — proxy relay /api/connectors via API process (has gateway token).
    Returns (connectors, error_detail, needs_plan). error_detail is "" on success;
    needs_plan is True when the relay refused with 402 (no entitled plan)."""
    async with _api_client(token) as c:
        data = _raise(await c.get("/settings/connectors-catalog")).json()
    return data.get("connectors", []), data.get("error", ""), bool(data.get("needs_plan"))


async def get_connector_authorize_url(token: str, platform: str) -> dict:
    """POST /settings/connectors/{platform}/authorize-url - claims the connector, returns {authorize_url} or {error}."""
    async with _api_client(token) as c:
        return _raise(await c.post(f"/settings/connectors/{platform}/authorize-url")).json()


async def store_connector_credentials(
    token: str, platform: str, consumer_key: str, consumer_secret: str, store_url: str = ""
) -> dict:
    """POST /connectors/{platform}/credentials - validate + store API-key credentials
    via the API process (which holds the relay session). Returns {"ok": True} or
    {"ok": False, "error": <code>, "detail": str}."""
    async with _api_client(token, timeout=20.0) as c:
        return _raise(await c.post(
            f"/connectors/{platform}/credentials",
            json={
                "consumer_key": consumer_key,
                "consumer_secret": consumer_secret,
                "store_url": store_url or None,
            },
        )).json()


async def stripe_account(token: str) -> dict | None:
    """GET /connectors/stripe/account - the Stripe account connected for card payments
    ({"account", "name", "shared"}), None when none is connected."""
    async with _api_client(token) as c:
        r = await c.get("/connectors/stripe/account")
    if r.status_code == 404:
        return None
    return _raise(r).json()


async def stripe_opening_balance(token: str) -> dict:
    """GET /connectors/stripe/opening-balance - the Stripe balance on the opening balance
    date beside the Stripe balance bank's books, with the opening figure that makes them agree."""
    async with _api_client(token, timeout=20.0) as c:
        return _raise(await c.get("/connectors/stripe/opening-balance")).json()


async def set_bank_opening(token: str, bank_id: str, amount: float, date: str, key: str) -> dict:
    """PUT /accounting/bank-accounts/{id}/opening - set a bank's opening balance; the answer
    names the figure before (previous_opening)."""
    async with _api_client(token) as c:
        return _raise(await c.put(f"/accounting/bank-accounts/{bank_id}/opening",
                                  json={"amount": amount, "date": date, FIELD: key})).json()


async def connect_stripe(token: str) -> dict:
    """POST /connectors/stripe/connect - turn on Stripe sync for that account."""
    async with _api_client(token, timeout=20.0) as c:
        return _raise(await c.post("/connectors/stripe/connect")).json()


async def delete_connector_credentials(token: str, platform: str, *, force: bool = False) -> dict:
    """DELETE /connectors/{platform}/credentials - revoke stored credentials on the
    relay via the API process. `force` disconnects even when removing the store's
    webhooks cannot be confirmed. Returns {"ok": True} or {"ok": False, "error": <code>}."""
    params = {"force": "true"} if force else None
    async with _api_client(token) as c:
        return _raise(await c.delete(f"/connectors/{platform}/credentials", params=params)).json()


async def shopify_link(token: str) -> dict:
    """GET /connectors/shopify/link - the linked Shopify store and its scopes."""
    async with _api_client(token) as c:
        return _raise(await c.get("/connectors/shopify/link")).json()


async def shopify_link_code(token: str, shop: str) -> dict:
    """POST /connectors/shopify/link/codes - a link code and the store's connect screen."""
    async with _api_client(token) as c:
        return _raise(await c.post("/connectors/shopify/link/codes",
                                   json={"shop": shop})).json()


async def shopify_link_redeem(token: str, code: str) -> dict:
    """POST /connectors/shopify/link/redeem - link the store whose Shopify app showed the code."""
    async with _api_client(token) as c:
        return _raise(await c.post("/connectors/shopify/link/redeem",
                                   json={"code": code})).json()


async def shopify_link_follow(token: str) -> dict:
    """POST /connectors/shopify/link/follow - start over with another store linked in Shopify."""
    async with _api_client(token) as c:
        return _raise(await c.post("/connectors/shopify/link/follow")).json()


async def shopify_privacy_export(token: str, params: list[tuple[str, str]]) -> bytes:
    """GET /crm/contacts/shopify-privacy-export - what the company holds for a Shopify customer, as CSV."""
    async with _api_client(token) as c:
        return _raise(await c.get("/crm/contacts/shopify-privacy-export", params=params)).content


async def shopify_unlink(token: str) -> dict:
    """DELETE /connectors/shopify/link - unlink the store."""
    async with _api_client(token) as c:
        return _raise(await c.delete("/connectors/shopify/link")).json()


async def reset_unassigned_connector(token: str, platform: str, *, force: bool = False) -> dict:
    """DELETE /connectors/{platform}/unassigned - disconnect a connection no
    company owns, for the whole installation. Returns {"ok": True} or
    {"ok": False, "error": <code>}."""
    params = {"force": "true"} if force else None
    async with _api_client(token) as c:
        return _raise(await c.delete(f"/connectors/{platform}/unassigned", params=params)).json()


async def set_order_reconciled(
    token: str, platform: str, order_id: str, signature: str | None
) -> dict:
    """Mark (signature) or unmark (None) an order on ``platform``'s attention list as
    reconciled by hand. Returns {"entry": <updated entry>}."""
    return await _set_reconciled(token, f"/connectors/{platform}/orders/{order_id}/reconciled", signature)


async def set_stripe_balance_move_reconciled(
    token: str, txn_id: str, signature: str | None
) -> dict:
    """Mark (signature) or unmark (None) a Stripe balance move on the connector's
    attention list as recorded by hand. Returns {"entry": <updated entry>}."""
    return await _set_reconciled(token, f"/connectors/stripe/balance-moves/{txn_id}/reconciled", signature)


async def set_stripe_payment_reconciled(
    token: str, payment_id: str, signature: str | None
) -> dict:
    """Mark (signature) or unmark (None) a Stripe payment no Celerp action can record, on the
    connector's attention list. Returns {"entry": <updated entry>}."""
    return await _set_reconciled(token, f"/connectors/stripe/payments/{payment_id}/reconciled", signature)


async def _set_reconciled(token: str, path: str, signature: str | None) -> dict:
    """Mark (POST with the signature the person saw) or unmark (DELETE) one attention entry."""
    async with _api_client(token) as c:
        if signature is None:
            return _raise(await c.delete(path)).json()
        return _raise(await c.post(path, json={"signature": signature})).json()


async def import_woocommerce_order_next(token: str, order_id: str, signature: str) -> dict:
    """Import a WooCommerce order whose number another record holds under the next free
    number, for the order state the person reviewed (``signature``). Returns
    {"number", "doc_id"}; refused (409) with the reason it still waits on."""
    async with _api_client(token) as c:
        return _raise(await c.post(f"/connectors/woocommerce/orders/{order_id}/import-next",
                                   json={"signature": signature})).json()


async def set_connector_direction(token: str, platform: str, entity: str, direction: str) -> dict:
    """Set the direction one kind of record syncs in; the API refuses one the connector
    cannot sync it in (422) and returns the connection's directions."""
    async with _api_client(token) as c:
        return _raise(await c.post(
            f"/connectors/{platform}/directions", json={"entity": entity, "direction": direction},
        )).json()


async def set_connector_frequency(token: str, platform: str, frequency: str) -> dict:
    """Set how often a connection syncs on its own ("manual" or "daily"); returns
    {"sync_frequency"}."""
    async with _api_client(token) as c:
        return _raise(await c.post(
            f"/connectors/{platform}/frequency", json={"sync_frequency": frequency},
        )).json()


async def resolve_product_conflict(token: str, platform: str, record_id: str, keep: str) -> dict:
    """Keep the store's ("store") or Celerp's ("celerp") values of a product changed in both."""
    async with _api_client(token) as c:
        return _raise(await c.post(
            f"/connectors/{platform}/products/{record_id}/resolve", json={"keep": keep},
        )).json()


# Reading a store for its first sync's preview: Start reads it again, so both wait this long.
_FIRST_SYNC_READ_TIMEOUT = 180.0


async def get_first_sync_preview(token: str, platform: str, orders_from: str | None) -> dict:
    """What starting the connection's first sync would do (read only on both sides)."""
    params = {"orders_from": orders_from} if orders_from else None
    async with _api_client(token, timeout=_FIRST_SYNC_READ_TIMEOUT) as c:
        return _raise(await c.get(f"/connectors/{platform}/first-sync/preview", params=params)).json()


async def start_first_sync(token: str, platform: str, directions: dict, match: str,
                           orders_from: str | None, preview_version: str) -> dict:
    """Start the connection's first sync with the choices made on its preview, naming the
    preview version the person reviewed."""
    async with _api_client(token, timeout=_FIRST_SYNC_READ_TIMEOUT) as c:
        return _raise(await c.post(f"/connectors/{platform}/first-sync", json={
            "directions": directions, "match": match, "orders_from": orders_from or None,
            "preview_version": preview_version,
        })).json()


async def get_first_sync_summary(token: str, platform: str) -> dict:
    """What the first sync did and what of it can be undone."""
    async with _api_client(token) as c:
        return _raise(await c.get(f"/connectors/{platform}/first-sync/summary")).json()


async def retry_first_sync(token: str, platform: str) -> dict:
    """Start a first sync that needs attention again."""
    async with _api_client(token) as c:
        return _raise(await c.post(f"/connectors/{platform}/first-sync/retry")).json()


async def retry_outbound(token: str, platform: str) -> dict:
    """Try the changes waiting to be sent to the store now."""
    async with _api_client(token) as c:
        return _raise(await c.post(f"/connectors/{platform}/outbound/retry")).json()


async def undo_first_sync_links(token: str, platform: str) -> dict:
    """Undo the links the first sync made to items Celerp already had."""
    async with _api_client(token) as c:
        return _raise(await c.post(f"/connectors/{platform}/first-sync/undo-links")).json()


async def start_connector_sync(token: str, platform: str) -> dict:
    """Start the connector's canonical sync plan in the API process."""
    async with _api_client(token) as c:
        return _raise(await c.post(f"/connectors/{platform}/sync-plan")).json()


# ---------------------------------------------------------------------------
# Company migrations
# ---------------------------------------------------------------------------
# A migration runs in one of two modes: bootstrap (no user exists yet, token is
# None and the setup code travels as X-Setup-Code) or company (an authenticated
# owner). Every wrapper takes the token first so the mode is chosen in one place.

_MIGRATION_UPLOAD_TIMEOUT = httpx.Timeout(600.0, connect=10.0)


def _setup_code_headers(setup_code: str | None) -> dict | None:
    return {"X-Setup-Code": setup_code} if setup_code else None


async def migration_sources() -> list[dict]:
    """GET /migrations/sources: the source systems this server can read."""
    async with _anon_api_client() as c:
        return _raise(await c.get("/migrations/sources")).json()


def _migration_path(token: str | None, step: str, group: str) -> str:
    """A wizard step's API path: the session's own, or, with no session, ``group``'s
    (``bootstrap`` before the first owner exists, ``start-company`` for a login with no
    company left)."""
    return f"/migrations/{step}" if token else f"/migrations/{group}/{step}"


async def migration_scan(token: str | None, files: list[tuple[str, BinaryIO]], source: str | None,
                         setup_code: str | None = None, *, group: str = "bootstrap",
                         credentials: tuple[str, str] | None = None, draft: str | None = None,
                         remove: list[str] = (), check: bool = False) -> dict:
    """Upload source files for analysis. Returns {"scan_token", "scan"}, or for an export
    set still short of files {"draft_token", "checklist"}. ``draft`` adds the files to that
    draft less its ``remove`` files; ``check`` only checks the set. A login with no company
    signs the upload with its ``credentials`` (email, password)."""
    # Every field travels as a multipart part, so a request with no new file stays multipart.
    fields = [("source", source), ("draft", draft), *(("remove", name) for name in remove),
              ("check", "1" if check else None)]
    async with _local_error_mapping():
        async with _local_client(token, timeout=_MIGRATION_UPLOAD_TIMEOUT, bulk=True,
                                 headers=None if token else _setup_code_headers(setup_code)) as c:
            r = await c.post(
                _migration_path(token, "scan", group),
                files=[*((name, (None, value)) for name, value in fields if value),
                       *(("files", (name, content, "application/octet-stream")) for name, content in files)],
                auth=httpx.BasicAuth(*credentials) if credentials else httpx.USE_CLIENT_DEFAULT,
            )
    return _raise(r).json()


async def migration_scan_read(token: str | None, scan_token: str, *, group: str = "bootstrap") -> dict:
    """``{"scan": view}`` for a scan token, or ``{"run_id"}`` once the caller started a run from it."""
    async with _local_error_mapping():
        async with _local_client(token) as c:
            r = await c.post(_migration_path(token, "scan/read", group), json={"scan_token": scan_token})
    return _raise(r).json()


async def migration_save_decisions(token: str | None, scan_token: str, decisions: dict, *,
                                   group: str = "bootstrap") -> dict:
    """Save method, cutover date, mappings and Prepared by. Returns the updated scan."""
    path = "/migrations/scan/decisions" if token else f"/migrations/{group}/decisions"
    async with _local_error_mapping():
        async with _local_client(token) as c:
            r = await c.post(path, json={"scan_token": scan_token, **decisions})
    return _raise(r).json()["scan"]


async def migration_bootstrap_start(scan_token: str, company_name: str, timezone: str, name: str, email: str,
                                    password: str, setup_code: str | None = None) -> dict:
    """Create the first owner and company from a scan. Returns tokens and run_id."""
    async with _local_error_mapping():
        async with _local_client(None, timeout=30.0, headers=_setup_code_headers(setup_code)) as c:
            r = await c.post("/migrations/bootstrap/start", json={
                "scan_token": scan_token, "company_name": company_name, "timezone": timezone,
                "name": name, "email": email, "password": password,
            })
    return _raise(r).json()


async def migration_start_company_start(email: str, password: str, scan_token: str, company_name: str,
                                        timezone: str) -> dict:
    """Start a migration as the company of a login that has none left. Returns tokens and run_id."""
    async with _local_error_mapping():
        async with _local_client(None, timeout=30.0) as c:
            r = await c.post("/migrations/start-company/start", json={
                "email": email, "password": password, "scan_token": scan_token, "company_name": company_name,
                "timezone": timezone,
            })
    return _raise(r).json()


async def migration_start_from_scan(token: str, scan_token: str, company_name: str, timezone: str) -> dict:
    """Create a new company for the current owner from a scan. Returns tokens and run_id."""
    async with _api_client(token, timeout=30.0) as c:
        return _raise(await c.post("/migrations/start-from-scan", json={
            "scan_token": scan_token, "company_name": company_name, "timezone": timezone,
        })).json()


async def get_migration_run(token: str, run_id: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.get(f"/migrations/{run_id}")).json()


async def open_migration_runs(token: str) -> list[dict]:
    """The moves this person started that are still in progress, newest first."""
    async with _api_client(token) as c:
        return _raise(await c.get("/migrations/open")).json()["items"]


async def migration_staged_run(token: str) -> dict:
    """The run moving the token's company in, while that company is still staged."""
    async with _api_client(token) as c:
        return _raise(await c.get("/migrations/staged")).json()


async def migration_reconciliation(token: str, run_id: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.get(f"/migrations/{run_id}/reconciliation")).json()


async def migration_run_action(token: str, run_id: str, action: str) -> dict:
    """POST start, cancel or discard on a run; returns the API body."""
    async with _api_client(token, timeout=30.0) as c:
        return _raise(await c.post(f"/migrations/{run_id}/{action}")).json()


async def migration_posting_accounts(token: str, run_id: str) -> dict:
    """GET the posting accounts finishing the run needs, with the accounts that can serve each."""
    async with _api_client(token) as c:
        return _raise(await c.get(f"/migrations/{run_id}/posting-accounts")).json()


async def migration_finalize(token: str, run_id: str, posting_accounts: dict) -> dict:
    """POST finalize with the chosen posting accounts and any accounts to add."""
    async with _api_client(token, timeout=30.0) as c:
        return _raise(await c.post(f"/migrations/{run_id}/finalize", json=posting_accounts)).json()


async def import_template(token: str, area: str):
    """GET the import template CSV of ``area`` (an API prefix such as "/accounting"),
    streamed. Returns (chunk_iterator, headers)."""
    return await _stream_get(token, f"{area}/import/template", timeout_message=timeout_message())


async def migration_pack(token: str, run_id: str):
    """GET the reconciliation pack CSV, streamed. Returns (chunk_iterator, headers)."""
    return await _stream_get(token, f"/migrations/{run_id}/reconciliation/pack",
                             timeout_message=timeout_message())


# ── Company backups ──────────────────────────────────────────────────────────

async def company_backup_download(token: str, run_id: str | None = None, *, without_files: bool = False):
    """GET the session company's backup file, streamed. ``run_id`` names a completed
    migration run of that company, whose provenance the API adds; ``without_files`` leaves
    out attached files that cannot be read. Returns (chunk_iterator, headers)."""
    return await _stream_get(token, "/company-backups/download",
                             params={**({"run_id": run_id} if run_id else {}),
                                     **({"without_files": "true"} if without_files else {})},
                             timeout_message=timeout_message())


def _backup_path(token: str | None, step: str) -> str:
    """The signed-in route for ``step``, or its first-run route when there is no session."""
    return f"/company-backups/{step}" if token else f"/company-backups/bootstrap/{step}"


async def company_backup_read(token: str | None, filename: str, content: BinaryIO,
                              setup_code: str | None = None, mode: str | None = None,
                              handoff: tuple[str, str] | None = None) -> dict:
    """Upload a company backup for checking. Nothing is written. Returns the upload token, a
    preview and, for a signed-in owner, what restoring it in ``mode`` does."""
    async with _local_error_mapping():
        async with _local_client(token, timeout=_MIGRATION_UPLOAD_TIMEOUT, bulk=True,
                                 headers=None if token else _setup_code_headers(setup_code)) as c:
            r = await c.post(_backup_path(token, "read"),
                             files=[("file", (filename, content, "application/octet-stream"))],
                             data={**({"mode": mode} if token and mode else {}),
                                   **({"handoff_copy_id": handoff[0], "handoff_proof": handoff[1]}
                                      if handoff else {})} or None)
    return _raise(r).json()


async def company_backup_send_handoff(token: str, payload: dict) -> dict:
    """Owner-authorized export and encrypted handoff on the canonical backup API."""
    async with _local_error_mapping():
        async with _local_client(token, timeout=httpx.Timeout(900, connect=10.0), bulk=True) as c:
            response = await c.post("/company-backups/send-handoff", json=payload)
    return _raise(response).json()


async def company_backup_handoffs(token: str) -> dict:
    """Activity for the authenticated company's copies."""
    async with _local_error_mapping():
        async with _local_client(token) as c:
            response = await c.get("/company-backups/handoffs")
    return _raise(response).json()


async def migration_export_requests(token: str) -> list[dict]:
    """The export checklists emailed to clients from here, newest first, with the files that arrived."""
    async with _local_error_mapping():
        async with _local_client(token, timeout=40.0) as c:
            r = await c.get("/migrations/export-requests")
    return _raise(r).json()["items"]


async def migration_send_export_request(token: str, values: dict) -> dict:
    """Email a client a source's export checklist; a retry of the same operation_id sends nothing new."""
    async with _local_error_mapping():
        async with _local_client(token, timeout=40.0) as c:
            r = await c.post("/migrations/export-requests", json=values)
    return _raise(r).json()


async def migration_add_export_request(token: str, request_id: str, draft: str | None) -> dict:
    """Add a request's files to the upload, or to the ``draft`` open: {"draft_token", "checklist"}
    or {"scan_token", "scan"}, as for an upload."""
    async with _local_error_mapping():
        async with _local_client(token, timeout=_MIGRATION_UPLOAD_TIMEOUT, bulk=True) as c:
            r = await c.post(f"/migrations/export-requests/{request_id}/add",
                             json={"draft_token": draft} if draft else {})
    return _raise(r).json()


async def migration_revoke_export_request(token: str, request_id: str) -> dict:
    async with _local_error_mapping():
        async with _local_client(token, timeout=40.0) as c:
            r = await c.post(f"/migrations/export-requests/{request_id}/revoke")
    return _raise(r).json()


async def migration_forget_template(token: str, source: str) -> None:
    """DELETE /migrations/templates/{source}: forget the posting accounts saved from this source."""
    async with _local_error_mapping():
        async with _local_client(token) as c:
            r = await c.delete(f"/migrations/templates/{source}")
    _raise(r)


async def migration_several(token: str) -> dict:
    """The files of this person's Move several companies uploads, newest first, each with its step."""
    async with _local_error_mapping():
        async with _local_client(token, timeout=40.0) as c:
            r = await c.get("/migrations/several")
    return _raise(r).json()


async def migration_several_upload(token: str, files: list[tuple[str, BinaryIO]], source: str | None,
                                   prepared_by: str) -> dict:
    """Upload several files, each one company to move; returns the whole list."""
    fields = [("source", source), ("prepared_by", prepared_by)]
    async with _local_error_mapping():
        async with _local_client(token, timeout=_MIGRATION_UPLOAD_TIMEOUT, bulk=True) as c:
            r = await c.post("/migrations/several", files=[
                *((name, (None, value)) for name, value in fields if value),
                *(("files", (name, content, "application/octet-stream")) for name, content in files)])
    return _raise(r).json()


async def migration_several_open(token: str, file_id: str) -> dict:
    """Continue one file: ``{"scan_token", "prepared_by"}``, or ``{"run_id"}`` once started."""
    async with _local_error_mapping():
        async with _local_client(token, timeout=40.0) as c:
            r = await c.post(f"/migrations/several/{file_id}/open")
    return _raise(r).json()


async def migration_several_remove(token: str, file_id: str) -> None:
    async with _local_error_mapping():
        async with _local_client(token, timeout=40.0) as c:
            r = await c.delete(f"/migrations/several/{file_id}")
    _raise(r)


async def migration_move_requests(token: str) -> list[dict]:
    """The clients sent to Celerp's team to move, newest first, with each status and note."""
    async with _local_error_mapping():
        async with _local_client(token, timeout=40.0) as c:
            r = await c.get("/migrations/move-requests")
    return _raise(r).json()["items"]


async def migration_send_move_request(token: str, values: dict) -> dict:
    """Send the open export set (``values["draft_token"]``) to Celerp's team; a retry of the
    same operation_id continues the same request."""
    async with _local_error_mapping():
        async with _local_client(token, timeout=_MIGRATION_UPLOAD_TIMEOUT, bulk=True) as c:
            r = await c.post("/migrations/move-requests", json=values)
    return _raise(r).json()


async def migration_withdraw_move_request(token: str, request_id: str) -> dict:
    async with _local_error_mapping():
        async with _local_client(token, timeout=40.0) as c:
            r = await c.post(f"/migrations/move-requests/{request_id}/withdraw")
    return _raise(r).json()


async def migration_xero_attachments(token: str, run_id: str, action: str = "") -> dict:
    """The Xero attachment fetch of a migration; ``action`` "start", "confirm" or "stop" acts
    on it first. Starting and stopping reach the cloud, so they get the cloud's time to answer."""
    path = f"/migrations/{run_id}/xero-attachments" + (f"/{action}" if action in ("confirm", "stop") else "")
    async with _local_error_mapping():
        async with _local_client(token, timeout=40.0) as c:
            r = await (c.post(path) if action else c.get(path))
    return _raise(r).json()


async def company_backup_sender(token: str) -> dict:
    """The firm name and reply address of the last company copy sent here."""
    async with _local_error_mapping():
        async with _local_client(token) as c:
            response = await c.get("/company-backups/sender")
    return _raise(response).json()


async def company_backup_revoke_handoff(token: str, copy_id: str) -> dict:
    async with _local_error_mapping():
        async with _local_client(token) as c:
            response = await c.post(f"/company-backups/handoffs/{copy_id}/revoke")
    return _raise(response).json()


async def company_backup_restore_handoff(token: str, copy_id: str) -> dict:
    async with _local_error_mapping():
        async with _local_client(token) as c:
            response = await c.post(f"/company-backups/handoffs/{copy_id}/restore")
    return _raise(response).json()


async def company_backup_new_handoff_link(token: str, copy_id: str, operation_id: str) -> dict:
    async with _local_error_mapping():
        async with _local_client(token) as c:
            response = await c.post(f"/company-backups/handoffs/{copy_id}/new-link",
                                    json={"operation_id": operation_id})
    return _raise(response).json()


async def company_backup_staged(token: str | None, upload_token: str, mode: str | None = None) -> dict:
    """The preview of a backup already uploaded, checked again."""
    async with _local_error_mapping():
        async with _local_client(token, timeout=_MIGRATION_UPLOAD_TIMEOUT) as c:
            r = await c.get(_backup_path(token, "staged"),
                            params={"upload_token": upload_token, **({"mode": mode} if token and mode else {})})
    return _raise(r).json()


async def company_backup_prepare(token: str | None, upload_token: str, consent: list[str],
                                 setup_code: str | None = None, *, mode: str | None = None,
                                 open_with: dict | None = None) -> dict:
    """Turn on the modules an uploaded backup needs; with ``open_with`` (the preview's
    plan_fingerprint and the company_name chosen) the backup opens once they run. Returns
    whether Celerp is restarting to load them."""
    body: dict = {"upload_token": upload_token, "consent": consent}
    if token and mode:
        body["mode"] = mode
    if token and open_with is not None:
        body["open"] = open_with
    async with _local_error_mapping():
        async with _local_client(token, headers=None if token else _setup_code_headers(setup_code)) as c:
            r = await c.post(_backup_path(token, "prepare"), json=body)
    return _raise(r).json()


async def company_backup_import_module(token: str | None, upload_token: str, filename: str, content: BinaryIO,
                                       mode: str | None = None, setup_code: str | None = None) -> dict:
    """Install a module an uploaded backup needs. Returns the backup's preview, checked again."""
    async with _local_error_mapping():
        async with _local_client(token, timeout=_MIGRATION_UPLOAD_TIMEOUT, bulk=True,
                                 headers=None if token else _setup_code_headers(setup_code)) as c:
            r = await c.post(_backup_path(token, "import-module"),
                             files=[("file", (filename, content, "application/zip"))],
                             data={"upload_token": upload_token, **({"mode": mode} if token and mode else {})})
    return _raise(r).json()


async def company_backup_discard(token: str | None, upload_token: str) -> None:
    """Delete an uploaded backup that is not going to be restored."""
    async with _local_error_mapping():
        async with _local_client(token) as c:
            _raise(await c.post(_backup_path(token, "discard"), json={"upload_token": upload_token}))


async def company_backup_restore(token: str, upload_token: str, mode: str, plan_fingerprint: str,
                                 company_name: str | None = None) -> dict:
    """Restore an uploaded backup as the preview showed it (mode "settings" or "new_company"):
    a new company of the signed-in owner, named ``company_name`` when given, or the one it
    was already restored as. Returns the outcome, the company and tokens for it."""
    async with _local_error_mapping():
        async with _local_client(token, timeout=_MIGRATION_UPLOAD_TIMEOUT) as c:
            r = await c.post("/company-backups/restore", json={
                "upload_token": upload_token, "mode": mode, "plan_fingerprint": plan_fingerprint,
                "company_name": company_name})
    return _raise(r).json()


async def company_backup_replace(token: str, upload_token: str, mode: str, plan_fingerprint: str,
                                 company_name: str) -> dict:
    """Replace the signed-in owner's company of the same lineage with an uploaded copy, as
    the preview offered, once its name is typed. Returns the outcome, the kept copy's id,
    the company and tokens for it."""
    async with _local_error_mapping():
        async with _local_client(token, timeout=_MIGRATION_UPLOAD_TIMEOUT) as c:
            r = await c.post("/company-backups/replace", json={
                "upload_token": upload_token, "mode": mode, "plan_fingerprint": plan_fingerprint,
                "company_name": company_name})
    return _raise(r).json()


async def company_backup_kept(token: str) -> dict:
    """The copies kept of the session company each time a copy replaced it, newest first."""
    async with _local_error_mapping():
        async with _local_client(token) as c:
            r = await c.get("/company-backups/kept")
    return _raise(r).json()


async def company_backup_kept_download(token: str, kept_id: str):
    """GET one kept copy's file, streamed. Returns (chunk_iterator, headers)."""
    return await _stream_get(token, f"/company-backups/kept/{kept_id}/download", params=None,
                             timeout_message=timeout_message())


async def company_backup_delete_kept(token: str, kept_id: str) -> None:
    async with _local_error_mapping():
        async with _local_client(token) as c:
            r = await c.delete(f"/company-backups/kept/{kept_id}")
    _raise(r)


async def company_backup_put_back(token: str, kept_id: str, company_name: str) -> dict:
    """Put a kept copy back in place of the session company once its name is typed, keeping
    the version it replaces in turn. Returns the outcome, the company and tokens for it."""
    async with _local_error_mapping():
        async with _local_client(token, timeout=_MIGRATION_UPLOAD_TIMEOUT) as c:
            r = await c.post(f"/company-backups/kept/{kept_id}/replace", json={"company_name": company_name})
    return _raise(r).json()


async def company_backup_reactivate(token: str, upload_token: str, mode: str, plan_fingerprint: str) -> dict:
    """Reactivate the deactivated company an uploaded backup was already restored as. Returns
    the outcome, the company, connectors to connect again, and tokens for it."""
    async with _local_error_mapping():
        async with _local_client(token, timeout=_MIGRATION_UPLOAD_TIMEOUT) as c:
            r = await c.post("/company-backups/reactivate", json={
                "upload_token": upload_token, "mode": mode, "plan_fingerprint": plan_fingerprint})
    return _raise(r).json()


async def company_backup_start_sign_in(email: str, password: str) -> dict:
    """Sign in a login with no company left before it uploads a backup. Returns the
    upload ticket the upload sends."""
    async with _local_error_mapping():
        async with _local_client(None) as c:
            r = await c.post("/company-backups/start-company/sign-in", json={"email": email, "password": password})
    return _raise(r).json()


async def company_backup_start_signed_in(ticket: str) -> None:
    """Raise the API's refusal unless the upload ticket still stands."""
    async with _local_error_mapping():
        async with _local_client(None, headers={"X-Upload-Ticket": ticket}) as c:
            r = await c.get("/company-backups/start-company/sign-in")
    _raise(r)


async def company_backup_start_read(ticket: str, filename: str, content: BinaryIO,
                                    handoff: tuple[str, str] | None = None) -> dict:
    """Upload a company backup for the login the upload ticket signed in, for checking.
    Nothing is written. Returns the upload token, a preview, what restoring it does and
    the login's email."""
    async with _local_error_mapping():
        async with _local_client(None, timeout=_MIGRATION_UPLOAD_TIMEOUT, bulk=True,
                                 headers={"X-Upload-Ticket": ticket}) as c:
            r = await c.post("/company-backups/start-company/read",
                             files=[("file", (filename, content, "application/octet-stream"))],
                             data={"handoff_copy_id": handoff[0], "handoff_proof": handoff[1]} if handoff else None)
    return _raise(r).json()


async def company_backup_start_restore(email: str, password: str, upload_token: str, plan_fingerprint: str,
                                       company_name: str | None = None) -> dict:
    """Restore an uploaded backup as the company of a login with no company left, named
    ``company_name`` when given. Returns the outcome, the company and tokens for it."""
    async with _local_error_mapping():
        async with _local_client(None, timeout=_MIGRATION_UPLOAD_TIMEOUT) as c:
            r = await c.post("/company-backups/start-company/restore", json={
                "email": email, "password": password, "upload_token": upload_token,
                "plan_fingerprint": plan_fingerprint, "company_name": company_name})
    return _raise(r).json()


async def company_backup_bootstrap_restore(upload_token: str, name: str, email: str, password: str,
                                           setup_code: str | None = None, company_name: str | None = None) -> dict:
    """Create the first owner and restore an uploaded backup as their company. Returns the outcome, tokens and the company."""
    async with _local_error_mapping():
        async with _local_client(None, timeout=_MIGRATION_UPLOAD_TIMEOUT, headers=_setup_code_headers(setup_code)) as c:
            r = await c.post("/company-backups/bootstrap/restore", json={
                "upload_token": upload_token, "name": name, "email": email, "password": password,
                "company_name": company_name,
            })
    return _raise(r).json()


async def accountant_peer_grants(token: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.get("/company-peers/grants")).json()


async def issue_accountant_peer_grant(token: str, payload: dict) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post("/company-peers/grants", json=payload)).json()


async def renew_accountant_peer_grant(token: str, grant_id: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"/company-peers/grants/{grant_id}/renew")).json()


async def revoke_accountant_peer_grant(token: str, grant_id: str) -> dict:
    async with _api_client(token) as c:
        return _raise(await c.post(f"/company-peers/grants/{grant_id}/revoke")).json()
# ── Fixed assets ─────────────────────────────────────────────────────────────
_FIXED_ASSETS_API = "/fixed-assets/api"


async def fixed_assets_get(token: str, path: str, params: dict | None = None) -> dict:
    """Read from the fixed assets API; ``path`` is relative to it."""
    async with _api_client(token) as c:
        return _raise(await c.get(f"{_FIXED_ASSETS_API}{path}", params=params)).json()


async def fixed_assets_send(token: str, method: str, path: str, data: dict) -> dict:
    """Write to the fixed assets API (POST or PATCH); ``path`` is relative to it. A register is
    reviewed, imported and undone whole: at the 10,000 assets one import may hold, 4 to 6
    minutes on a fast computer."""
    async with _bulk_api_client(token, timeout=1800.0) if path.startswith("/imports") else _api_client(token) as c:
        return _raise(await c.request(method, f"{_FIXED_ASSETS_API}{path}", json=data)).json()


async def fixed_assets_form(token: str, method: str, path: str, data: dict,
                            files: dict | None = None) -> dict:
    """Send a form to the fixed assets API, with files when given ({field: (name, bytes, mime)});
    a form carrying files goes over the bulk transport."""
    client = _bulk_api_client if files else _api_client
    async with client(token) as c:
        return _raise(await c.request(method, f"{_FIXED_ASSETS_API}{path}", data=data, files=files)).json()


async def fixed_assets_download(token: str, path: str, params: dict | None = None) -> httpx.Response:
    """Fetch a file or an export from the fixed assets API over the bulk transport."""
    async with _bulk_api_client(token) as c:
        return _raise(await c.get(f"{_FIXED_ASSETS_API}{path}", params=params))


# ── Label sources (records other modules register with celerp-labels) ───────


async def label_source(token: str, source: str) -> dict:
    """A kind of record labels print for: its row keys, preset template and the company's templates that fit."""
    async with _api_client(token) as c:
        return _raise(await c.get(f"/api/labels/sources/{source}")).json()


async def label_source_rows(token: str, source: str, ids: list[str]) -> list[dict]:
    async with _api_client(token) as c:
        return _raise(await c.get("/api/labels/source-rows", params={"source": source, "ids": ",".join(ids)})).json()["rows"]


async def get_nav_overrides(token: str) -> dict:
    """The company's side-menu choices and the revision needed to save them."""
    async with _api_client(token) as c:
        response = _raise(await c.get("/companies/me/nav-overrides"))
        return {**response.json(), "_etag": response.headers["etag"]}


async def patch_nav_overrides(token: str, overrides: dict, *, etag: str) -> dict:
    """Conditionally replace the company's side-menu choices."""
    async with _api_client(token) as c:
        return _raise(await c.patch(
            "/companies/me/nav-overrides", json=overrides,
            headers={"If-Match": etag},
        )).json()


async def reset_nav_overrides(token: str, *, etag: str) -> dict:
    """Conditionally reset the side menu to its defaults."""
    async with _api_client(token) as c:
        return _raise(await c.delete(
            "/companies/me/nav-overrides", headers={"If-Match": etag},
        )).json()
