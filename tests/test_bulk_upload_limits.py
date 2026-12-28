# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Proof tests for the bulk-upload / relay-tunnel size fix.

These reproduce the ROOT CAUSE of the bulk file/cert import failure and verify the
fix at the mechanism level (the full live-relay path can only be checked manually):

1. WS frame cap — the relay forwards each proxied HTTP request as ONE base64'd
   WebSocket message. The host client used the `websockets` default max_size of
   1 MiB, so any bulk body > ~750 KB overflowed the frame → connection drop →
   relay 504. We reproduce that, then show the raised max_size (the fix) accepts it.

2. Body-cap middleware — the bulk path must be exempt from the 10 MB cap while
   every other path stays capped.
"""

from __future__ import annotations

import asyncio

import pytest
import websockets

# A modest cert ZIP — 5 MB is well over the 1 MiB default frame cap, so it
# represents a bulk import that fails over the relay TODAY.
_BULK_MSG = b"x" * (5 * 1024 * 1024)
_RAISED_MAX = 160 * 1024 * 1024  # matches the host client's new max_size


async def _push_handler(ws):
    """Server pushes one large message — mirrors the relay forwarding a base64'd
    bulk request body to the host's WS client (relay sends, host receives)."""
    await ws.send(_BULK_MSG)
    await asyncio.sleep(0.2)


@pytest.mark.asyncio
async def test_default_ws_max_size_rejects_bulk_message():
    """REPRODUCES THE BUG: with the default 1 MiB max_size, receiving a 5 MB
    message fails (the connection is dropped) — this is why bulk upload 504s."""
    async with websockets.serve(_push_handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        async with websockets.connect(f"ws://127.0.0.1:{port}") as ws:  # DEFAULT max_size
            with pytest.raises(websockets.exceptions.ConnectionClosed):
                await ws.recv()


@pytest.mark.asyncio
async def test_raised_ws_max_size_accepts_bulk_message():
    """VERIFIES THE FIX: with max_size raised (as in celerp/gateway/client.py),
    the same 5 MB message is received intact."""
    async with websockets.serve(_push_handler, "127.0.0.1", 0, max_size=_RAISED_MAX) as server:
        port = server.sockets[0].getsockname()[1]
        async with websockets.connect(f"ws://127.0.0.1:{port}", max_size=_RAISED_MAX) as ws:
            got = await ws.recv()
            assert len(got) == len(_BULK_MSG)


def test_raised_max_size_covers_100mb_body():
    """The chosen ceiling actually fits a 100 MB body once base64-expanded (~134 MB)."""
    assert _RAISED_MAX >= int(100 * 1024 * 1024 * 4 / 3)


# ── Body-cap middleware exemption ──────────────────────────────────────────────

async def _ok_app(scope, receive, send):
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"ok"})


async def _drive(mw, path: str, content_length: int) -> int:
    """Run the ASGI middleware for one request; return the response status."""
    statuses: list[int] = []
    scope = {"type": "http", "method": "POST", "path": path,
             "headers": [(b"content-length", str(content_length).encode())]}

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(msg):
        if msg["type"] == "http.response.start":
            statuses.append(msg["status"])

    await mw(scope, receive, send)
    return statuses[0]


@pytest.mark.asyncio
async def test_body_cap_still_rejects_large_non_bulk():
    from celerp.middleware import MaxBodySizeMiddleware
    mw = MaxBodySizeMiddleware(_ok_app, max_body_size_bytes=10 * 1024 * 1024)
    assert await _drive(mw, "/items", 50 * 1024 * 1024) == 413  # other paths stay capped


@pytest.mark.asyncio
async def test_bulk_path_takes_more_than_the_one_body_cap():
    from celerp.middleware import MaxBodySizeMiddleware
    mw = MaxBodySizeMiddleware(_ok_app, max_body_size_bytes=10 * 1024 * 1024)
    # 50 MB to the bulk route passes under the archive limit instead of 413.
    assert await _drive(mw, "/items/files/bulk", 50 * 1024 * 1024) == 200


async def _drive_chunked(limit: int, path: str, chunks: int, chunk_size: int) -> tuple[int, int]:
    """Stream a body with no Content-Length through the body cap to an app that
    reads it all; return (status, bytes the app read)."""
    from celerp.middleware import MaxBodySizeMiddleware
    statuses: list[int] = []
    seen = {"bytes": 0}
    pending = [b"x" * chunk_size] * chunks

    async def receive():
        body = pending.pop() if pending else b""
        return {"type": "http.request", "body": body, "more_body": bool(pending)}

    async def reading_app(scope, receive, send):
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                raise RuntimeError("client went away")
            seen["bytes"] += len(message.get("body", b""))
            if not message.get("more_body"):
                break
        await _ok_app(scope, receive, send)

    async def send(msg):
        if msg["type"] == "http.response.start":
            statuses.append(msg["status"])

    mw = MaxBodySizeMiddleware(reading_app, max_body_size_bytes=limit)
    await mw({"type": "http", "method": "POST", "path": path, "headers": []}, receive, send)
    return statuses[0], seen["bytes"]


@pytest.mark.asyncio
async def test_body_cap_counts_a_chunked_body_without_content_length():
    status, read = await _drive_chunked(1024, "/accounting/reconciliation/files", 10, 512)
    assert status == 413
    assert read <= 1024  # the app never sees more than the limit
    assert await _drive_chunked(1024, "/items", 2, 512) == (200, 1024)  # at the limit passes


@pytest.mark.asyncio
async def test_chunked_upload_over_the_cap_is_refused_by_the_app(client):
    """A real upload route: a streamed multipart body with no Content-Length is
    refused once it passes the cap, before any handler reads it whole."""
    from celerp.main import app
    import httpx

    boundary = "b0undary"

    async def body():
        yield (f"--{boundary}\r\nContent-Disposition: form-data; name=\"files\"; filename=\"s.csv\"\r\n"
               "Content-Type: text/csv\r\n\r\n").encode()
        for _ in range(11):
            yield b"x" * (1024 * 1024)
        yield f"\r\n--{boundary}--\r\n".encode()

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        r = await c.post(
            "/accounting/reconciliation/files",
            content=body(), headers={"content-type": f"multipart/form-data; boundary={boundary}"},
        )
    assert r.status_code == 413, r.text


@pytest.mark.asyncio
@pytest.mark.parametrize("path", [
    "/company-backups/read",
    "/company-backups/bootstrap/read",
    "/company-backups/start-company/read",
])
async def test_company_archive_upload_has_path_specific_streaming_cap(path):
    from celerp.middleware import MaxBodySizeMiddleware
    from celerp.services.company_backup import MAX_UPLOAD_BYTES
    mw = MaxBodySizeMiddleware(_ok_app, max_body_size_bytes=10 * 1024 * 1024)
    assert await _drive(mw, path, 50 * 1024 * 1024) == 200
    assert await _drive(mw, path, MAX_UPLOAD_BYTES + 256 * 1024 + 1) == 413


@pytest.mark.asyncio
async def test_company_archive_cap_applies_to_chunked_uploads(monkeypatch):
    from celerp.services import company_backup
    monkeypatch.setattr(company_backup, "MAX_UPLOAD_BYTES", 1024)
    # The general cap is far above this body, so only the archive's own cap can stop it.
    status, received = await _drive_chunked(10 * 1024 * 1024, "/company-backups/start-company/read", 3, 128 * 1024)
    assert status == 413
    assert received <= 1024 + 256 * 1024

@pytest.mark.asyncio
async def test_document_file_upload_reuses_canonical_file_limit():
    from celerp.middleware import MaxBodySizeMiddleware
    from celerp.services.attachments import MAX_FILE_BYTES
    mw = MaxBodySizeMiddleware(_ok_app, max_body_size_bytes=10 * 1024 * 1024)
    assert await _drive(mw, "/docs/doc:x/files", 30 * 1024 * 1024) == 200
    assert await _drive(mw, "/docs/doc:x/files", MAX_FILE_BYTES + 256 * 1024 + 1) == 413
    assert await _drive(mw, "/docs/doc:x/files/extra", 30 * 1024 * 1024) == 413
    assert await _drive(mw, "/crm/contacts/import/batch", 30 * 1024 * 1024) == 413


# ── An upload is refused before its body is taken ─────────────────────────────

async def _declared_upload(app, path: str, *, headers: dict | None = None, chunks: int = 64,
                           declared: int = 2_000_000_000):
    """POST a multipart upload declaring a body of *declared* bytes (2 GB by default);
    return (response, body chunks the server pulled before it answered)."""
    import httpx
    pulled = {"n": 0}

    async def body():
        yield b"--XB\r\nContent-Disposition: form-data; name=\"file\"; filename=\"a.zip\"\r\n\r\n"
        for _ in range(chunks):
            pulled["n"] += 1
            yield b"\0" * 65536

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        r = await c.post(path, content=body(), headers={
            "content-type": "multipart/form-data; boundary=XB", "content-length": str(declared), **(headers or {})})
    return r, pulled["n"]


@pytest.mark.asyncio
async def test_the_ui_refuses_an_oversized_upload_before_reading_it():
    """The UI applies the API's body limits: a declared 2 GB file for a document is
    refused at once, as a page for a form post and as a toast for an htmx request."""
    from ui.app import app
    r, pulled = await _declared_upload(app, "/docs/doc:x/files", headers={"cookie": "celerp_token=x"})
    assert r.status_code == 413 and pulled == 0
    assert "too large" in r.text
    r, pulled = await _declared_upload(app, "/docs/doc:x/files", headers={"hx-request": "true"})
    assert r.status_code == 413 and pulled == 0
    assert "too large" in r.headers["hx-trigger"]


def _route_function(fn):
    """The function a route runs: FastHTML wraps each page in a closure (``_endp``) and the
    migration wizards bind one handler per mode (``bind``)."""
    for name in ("f", "handler"):
        cells = dict(zip(fn.__code__.co_freevars, fn.__closure__ or ()))
        if name in cells and callable(cells[name].cell_contents):
            fn = cells[name].cell_contents
    return fn


def _forwarded_paths(api_fn) -> set[str]:
    """The API paths an ``ui.api_client`` function posts a file to, as request paths: the
    literal ones and those its path helper (``_migration_path``, ``_backup_path``) builds for
    a session and for each first-run group."""
    import inspect
    import re
    from ui import api_client
    src = inspect.getsource(api_fn)
    if "files=" not in src:
        return set()
    paths = {re.sub(r"\{([^}]+)\}", lambda m: str(getattr(api_client, m[1], "x")), p)
             for p in re.findall(r'\.(?:post|request)\(\s*(?:\w+,\s*)?f?"(/[^"]*)"', src)}
    for helper, step in re.findall(r"\b(_\w+_path)\(\s*\w+,\s*\"([^\"]+)\"", src):
        build = getattr(api_client, helper)
        groups = ("bootstrap", "start-company") if "group" in inspect.signature(build).parameters else (None,)
        for token in ("t", None):
            for group in groups:
                paths.add(build(token, step, *(() if group is None else (group,))))
    return paths


def test_every_upload_route_is_in_the_one_upload_policy():
    """celerp.middleware.body_limit is the one registry of upload routes and their limits,
    read by the API and the UI. Every API route that streams its upload to disk under the
    scan store's own caps (``_upload_parts``) is uncapped there, and every UI page that hands
    a file to an API path takes that path's limit (the UI never refuses what the API takes)
    and names the check it runs before it reads the upload. The one exception: a login with
    no company signs its migration upload with the email and password in the form, so its
    pages cannot check the caller before the body and take the one limit."""
    import inspect
    import re
    from celerp.ai.tools import _api_routes
    from celerp.main import app as api_app
    from celerp.middleware import body_limit, over_the_one_limit
    from ui import api_client
    from ui.app import app as ui_app
    from ui.routes.migrations import START_COMPANY
    from ui.security import upload_sender_of

    def sample(path):
        return re.sub(r"\{[^}]+\}", "x", path)

    def takes_less(a, b):  # whether limit *a* refuses a body limit *b* takes
        return a is not None and (b is None or a < b)

    streams = [sample(path) for path, methods, r in _api_routes(api_app)
               if "POST" in methods and "_upload_parts(" in inspect.getsource(_route_function(r.endpoint))]
    assert len(streams) >= 4, streams
    assert [p for p in streams if body_limit(p) is not None] == []

    forwarders, outside = 0, []
    for r in ui_app.routes:
        if "POST" not in (getattr(r, "methods", None) or ()) or not hasattr(r, "endpoint"):
            continue
        try:
            src = inspect.getsource(_route_function(r.endpoint))
        except (OSError, TypeError):
            continue
        fed = set().union(*(_forwarded_paths(getattr(api_client, name))
                            for name in set(re.findall(r"\bapi\.(\w+)\(", src))
                            if inspect.isfunction(getattr(api_client, name, None))))
        if not fed:
            continue
        forwarders += 1
        page, limits = sample(r.path), [body_limit(p) for p in fed]
        widest = None if None in limits else max(limits)
        if r.path.startswith(START_COMPANY.base + "/"):
            wrong = over_the_one_limit(page)
        else:
            wrong = takes_less(body_limit(page), widest) or (over_the_one_limit(page) and upload_sender_of(page) is None)
        if wrong:
            outside.append((r.path, sorted(fed)))
    assert forwarders >= 10, forwarders
    assert outside == [], "\n".join(map(str, outside))


def test_adding_collected_migration_files_uploads_no_body():
    """Adding the files a client already sent to a migration request moves no upload: the
    page posts no file, so it takes the one limit and needs no entry in the upload policy."""
    import inspect
    from celerp.middleware import MAX_BODY_BYTES, body_limit
    from ui import api_client
    from ui.routes.migrations import _add_request_files
    assert body_limit("/setup/new-company/migrate/requests/x/add") == MAX_BODY_BYTES
    assert body_limit("/migrations/export-requests/x/add") == MAX_BODY_BYTES
    assert "request.form(" not in inspect.getsource(_add_request_files)
    assert _forwarded_paths(api_client.migration_add_export_request) == set()


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/items/files/bulk", "/items/attachments/bulk", "/backup/import"])
async def test_an_anonymous_upload_to_an_uncapped_path_is_refused_before_its_body(client, path):
    from celerp.main import app
    r, pulled = await _declared_upload(app, path)
    assert r.status_code in (401, 403), r.text
    assert pulled == 0


@pytest.mark.asyncio
async def test_a_bootstrap_restore_on_a_set_up_installation_is_refused_before_its_body(client):
    from celerp.main import app
    await client.post("/auth/register", json={"company_name": "SetUpCo", "email": "s@test.example",
                                              "name": "Owner", "password": "pwvalid1"})
    r, pulled = await _declared_upload(app, "/backup/import-bootstrap")
    assert r.status_code == 403, r.text
    assert pulled == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("role,company_read", [
    ("owner", "refused"),   # a made-up session cookie: the API does not know it
    ("viewer", "viewer"),   # a real session without the right to attach files
])
async def test_the_ui_bulk_attach_page_knows_its_sender_before_it_reads_the_upload(role, company_read):
    """The bulk-attach page takes an uncapped archive, so it asks the API who sends it
    (and whether they may attach files) before it reads a byte of the body."""
    from unittest.mock import AsyncMock, patch
    from test_helpers import authed_cookies
    from ui.api_client import APIError
    from ui.app import app
    read = (AsyncMock(side_effect=APIError(401, "Invalid token")) if company_read == "refused"
            else AsyncMock(return_value={"id": "co:1", "current_role": company_read, "settings": {}}))
    forward = AsyncMock(return_value={"report": []})
    cookie = "; ".join(f"{k}={v}" for k, v in authed_cookies(role).items())
    with patch("ui.api_client.get_company", new=read), patch("ui.api_client.bulk_attach", new=forward):
        r, pulled = await _declared_upload(app, "/settings/bulk-attach", headers={"cookie": cookie, "hx-request": "true"})
    assert pulled == 0, r.text
    assert r.status_code in (302, 303, 200) and "bulk-attach-result" not in r.text, (r.status_code, r.text[:200])
    forward.assert_not_called()


def _over_the_one_limit(app) -> list[str]:
    """Every POST route of *app* whose body limit is lifted or raised, as a request path."""
    import re
    from celerp.ai.tools import _api_routes
    from celerp.middleware import MAX_BODY_BYTES, body_limit
    from celerp.main import app as api_app
    routes = ([(path, methods) for path, methods, _ in _api_routes(app)] if app is api_app else
              [(getattr(r, "path", ""), getattr(r, "methods", None) or ()) for r in app.routes])
    paths = []
    for path, methods in routes:
        if "POST" not in methods:
            continue
        sample = re.sub(r"\{[^}]+\}", "x", path)
        limit = body_limit(sample)
        if limit is None or limit > MAX_BODY_BYTES:
            paths.append(sample)
    return paths


@pytest.mark.asyncio
async def test_every_upload_route_checks_its_caller_before_it_reads_the_body(client, session):
    """One ingress order for every upload: each route, API or UI, that takes more than the one
    body limit (celerp.middleware.body_limit, the upload policy) authorizes its caller before
    it asks for a byte of the body (``Expect: 100-continue``: the server asks only when the app
    reads). The callers: none, a made-up session, and a signed-in member with the least role
    acting on a record that is not theirs (every path id is one no record has), so each route
    must refuse; a route that reads first and checks after shows up as a pulled chunk."""
    from unittest.mock import patch
    from httpx import ASGITransport, AsyncClient
    from celerp.main import app as api_app
    from celerp.middleware import MAX_BODY_BYTES
    from test_helpers import authed_cookies, invite_user, register_admin
    from ui.app import app as ui_app
    from ui.routes.company_backup import TICKET_COOKIE, UPLOAD_COOKIE
    owner = await register_admin(client)
    viewer = await invite_user(client, session, {"Authorization": f"Bearer {owner}"}, "viewer@perm.example", "viewer")

    def _bridged(tok=None, *, timeout=10.0, follow_redirects=True, bulk=False, headers=None):
        merged = {**(headers or {}), **({"Authorization": f"Bearer {tok}"} if tok is not None else {})}
        return AsyncClient(transport=ASGITransport(app=api_app), base_url="http://test",
                           headers=merged, timeout=timeout, follow_redirects=follow_redirects)

    made_up = authed_cookies("owner")["celerp_token"]
    callers = {api_app: ({}, {"authorization": f"Bearer {made_up}", "x-upload-ticket": made_up},
                         {"authorization": f"Bearer {viewer}"}),
               ui_app: ({}, {"cookie": f"celerp_token={made_up}; {UPLOAD_COOKIE}={made_up}; {TICKET_COOKIE}={made_up}"},
                        {"cookie": f"celerp_token={viewer}"})}
    read = []
    with patch("ui.api_client._local_client", _bridged):
        for app, headers in callers.items():
            paths = _over_the_one_limit(app)
            assert len(paths) >= 8, paths
            for path in paths:
                for caller in headers:
                    r, pulled = await _declared_upload(app, path, declared=MAX_BODY_BYTES + 1,
                                                       headers={"expect": "100-continue", **caller})
                    if pulled:
                        read.append((path, sorted(caller), r.status_code))
    assert read == [], "\n".join(map(str, read))


# ── One upload policy over every equivalent route ─────────────────────────────

@pytest.mark.asyncio
@pytest.mark.parametrize("code", [None, "wrong-code"])
async def test_a_bootstrap_restore_without_the_setup_code_is_refused_before_its_body(client, monkeypatch, code):
    """Before anyone is set up, the whole-installation restore asks for the setup code
    before it takes the archive, as the other first-run uploads do."""
    import hashlib
    from celerp.main import app
    from celerp.services import bootstrap
    monkeypatch.setattr(bootstrap, "setup_code_hash", lambda: hashlib.sha256(b"right-code").hexdigest())
    r, pulled = await _declared_upload(app, "/backup/import-bootstrap",
                                       headers={"x-setup-code": code} if code else None)
    assert r.status_code == 403, r.text
    assert pulled == 0


@pytest.mark.parametrize("path", [
    "/docs/doc:x/files", "/lists/list:x/files", "/items/item:x/files", "/items/item:x/attachments",
    "/crm/contacts/c:x/files", "/fixed-assets/api/assets/fa:x/files", "/fixed-assets/api/maintenance/m:x/files",
    "/fixed-assets/api/classes/k:x/valuer-report", "/accounting/reconciliation/s/lines/l/attach",
    "/contacts/c:x/files", "/finance/company-files", "/api/items/item:x/thumbnail",
    "/fixed-assets/assets/fa:x/files", "/fixed-assets/maintenance/m:x/files",
    "/fixed-assets/classes/k:x/revalue/report", "/fixed-assets/api/mine/fa:x/problems",
    "/fixed-assets/mine/fa:x/problems"])
def test_one_attached_file_takes_one_size_limit_on_every_door(path):
    """The same file is taken, or refused with the same limit, on every attachment route."""
    from celerp.middleware import body_limit
    from celerp.services.attachments import MAX_FILE_BYTES
    assert body_limit(path) == MAX_FILE_BYTES + 256 * 1024, path


def test_a_table_file_the_reader_takes_is_never_refused_by_the_body_limit():
    """The upload page, the item rows sent on to the API and the size the page states follow the
    one limit of the table reader; a page left on the one body limit states that one."""
    from fasthtml.common import to_xml
    from celerp.importers.tabular import MAX_ROWS, MAX_TABLE_BYTES
    from celerp.middleware import MAX_BODY_BYTES, _TABLE_FILE, _TABLE_ROWS, body_limit
    from ui.app import app as ui_app
    from ui.routes.csv_import import upload_form
    assert MAX_TABLE_BYTES > MAX_BODY_BYTES
    assert set(_TABLE_FILE) <= {getattr(r, "path", "") for r in ui_app.routes}
    for path in _TABLE_FILE:
        assert body_limit(path) > MAX_TABLE_BYTES, path
        page = to_xml(upload_form(template_href="/t", preview_action=path))
        assert f"{MAX_ROWS:,} rows and {MAX_TABLE_BYTES >> 20} MB" in page
        assert f'data-max-mb="{MAX_TABLE_BYTES >> 20}"' in page
    for path in _TABLE_ROWS:
        assert body_limit(path) >= 4 * MAX_TABLE_BYTES, path
    other = to_xml(upload_form(template_href="/t", preview_action="/settings/import/taxes/preview"))
    assert f"{MAX_ROWS:,} rows and {MAX_BODY_BYTES >> 20} MB" in other


def test_every_attachment_door_is_a_route_and_every_ui_door_checks_its_sender():
    """Each entry of the attachment table names a POST route of the API or the UI, and each
    UI page in it names the check it runs before it reads the file."""
    import re
    from celerp.ai.tools import _api_routes
    from celerp.main import app as api_app
    from celerp.middleware import _ATTACHMENT_ROUTES
    from ui.app import app as ui_app
    from ui.security import upload_sender_of

    def shape(path):
        return re.sub(r"\{[^}]+\}", "{id}", path)

    api = {shape(path) for path, methods, _ in _api_routes(api_app) if "POST" in methods}
    ui = {shape(getattr(r, "path", "")) for r in ui_app.routes if "POST" in (getattr(r, "methods", None) or ())}
    assert [r for r in _ATTACHMENT_ROUTES if r not in api | ui] == []
    unchecked = [r for r in _ATTACHMENT_ROUTES if r in ui and upload_sender_of(r.replace("{id}", "x")) is None]
    assert unchecked == []


def test_a_bulk_archive_upload_is_bounded_by_the_archive_limit():
    """A bulk attachment archive, through the API or the settings page, is taken up to the
    same total its contents are held to, never without a bound."""
    from celerp.middleware import body_limit
    from celerp.services.attachments import MAX_BULK_ARCHIVE_BYTES
    for path in ("/items/files/bulk", "/items/attachments/bulk", "/settings/bulk-attach"):
        assert body_limit(path) == MAX_BULK_ARCHIVE_BYTES + 256 * 1024, path


@pytest.mark.asyncio
async def test_a_bulk_archive_over_the_limit_is_refused_before_its_body(client):
    from celerp.main import app
    from celerp.services.attachments import MAX_BULK_ARCHIVE_BYTES
    r, pulled = await _declared_upload(app, "/items/files/bulk", headers=client.headers,
                                       declared=MAX_BULK_ARCHIVE_BYTES + 256 * 1024 + 1)
    assert r.status_code == 413, r.text
    assert pulled == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/docs/doc:x/files", "/lists/list:x/files"])
async def test_a_document_file_from_someone_who_may_not_edit_documents_is_refused_before_its_body(path):
    """The page asks the API whether the sender may edit documents before it reads a byte
    of the file, not only whether they are signed in."""
    from unittest.mock import AsyncMock, patch
    from test_helpers import authed_cookies
    from ui.app import app
    read = AsyncMock(return_value={"id": "co:1", "current_role": "viewer", "settings": {}})
    forward = AsyncMock(return_value={})
    cookie = "; ".join(f"{k}={v}" for k, v in authed_cookies("viewer").items())
    with patch("ui.api_client.get_company", new=read), patch("ui.api_client.upload_doc_file", new=forward):
        r, pulled = await _declared_upload(app, path, declared=20 * 1024 * 1024,
                                           headers={"cookie": cookie, "hx-request": "true"})
    assert pulled == 0, (r.status_code, r.text[:200])
    forward.assert_not_called()


# ── The upload check belongs to the upload, not to its path ──────────────────

@pytest.mark.asyncio
async def test_a_viewer_reads_a_section_whose_path_also_takes_an_upload():
    """The workflow section is read (GET) and edited with a file (POST) on one path: the
    upload's check that the sender may edit inventory applies to the upload only, so a
    viewer still sees the section."""
    from unittest.mock import AsyncMock, patch
    import httpx
    from test_helpers import authed_cookies
    from ui.app import app
    read = AsyncMock(return_value={"id": "co:1", "current_role": "viewer", "settings": {}})
    item = AsyncMock(return_value={"id": "item:x", "entity_id": "item:x", "recipe": {}})
    cookie = "; ".join(f"{k}={v}" for k, v in authed_cookies("viewer").items())
    with patch("ui.api_client.get_company", new=read), patch("ui.api_client.get_item", new=item):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
            r = await c.get("/api/items/item:x/workflow-section", headers={"cookie": cookie, "hx-request": "true"})
    assert r.status_code == 200 and 'id="workflow-section"' in r.text, (r.status_code, r.text[:300])
    item.assert_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("access", ["current", "expired"])
async def test_a_permitted_upload_is_read_even_when_its_access_token_has_expired(access):
    """A sender who may edit documents gets the file read, also when the access cookie has
    expired and the refresh session is still good: the session is renewed first, as on every
    other page, and the sender is checked on the renewed one before a byte of the body."""
    from unittest.mock import AsyncMock, patch
    import httpx
    from test_helpers import authed_cookies
    from ui.app import COOKIE_NAME, REFRESH_COOKIE_NAME, app
    owner = authed_cookies("owner")
    cookies = owner if access == "current" else {REFRESH_COOKIE_NAME: "live-refresh"}
    renew = AsyncMock(return_value=(owner[COOKIE_NAME], "next-refresh"))
    read = AsyncMock(return_value={"id": "co:1", "current_role": "owner", "settings": {}})
    cookie = "; ".join(f"{k}={v}" for k, v in cookies.items())
    forward = AsyncMock(return_value={})
    with patch("ui.api_client.refresh_access_token", new=renew), patch("ui.api_client.get_company", new=read), \
            patch("ui.api_client.upload_doc_file", new=forward):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
            r = await c.post("/docs/doc:x/files", files={"file": ("a.txt", b"hello")},
                             headers={"cookie": cookie, "hx-request": "true"})
    assert forward.await_count == 1, (r.status_code, r.headers.get("hx-trigger"), r.text[:200])
    assert renew.await_count == (access == "expired")


# ── Before anyone is set up, the setup code comes before any upload ───────────

_FIRST_RUN_UPLOADS = ("/setup/import-backup", "/setup/restore-backup/read", "/setup/migrate/scan", "/setup/migrate/check")


def _bridged_to(api_app):
    from httpx import ASGITransport, AsyncClient

    def _bridged(tok=None, *, timeout=10.0, follow_redirects=True, bulk=False, headers=None):
        merged = {**(headers or {}), **({"Authorization": f"Bearer {tok}"} if tok is not None else {})}
        return AsyncClient(transport=ASGITransport(app=api_app), base_url="http://test",
                           headers=merged, timeout=timeout, follow_redirects=follow_redirects)
    return _bridged


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [None, "wrong-code"])
async def test_before_anyone_is_set_up_no_upload_over_the_one_limit_is_read_without_the_setup_code(
        client, monkeypatch, code):
    """On a fresh installation that asks for a setup code, every UI page that takes more
    than the one body limit answers a caller without the right code before it asks for a
    byte of the body; a page with no check of its sender fails this as well."""
    import hashlib
    from unittest.mock import patch
    from celerp.main import app as api_app
    from celerp.middleware import MAX_BODY_BYTES
    from celerp.services import bootstrap
    from ui.app import app as ui_app
    from ui.routes.migrations import SETUP_CODE_COOKIE
    from ui.security import upload_sender_of
    monkeypatch.setattr(bootstrap, "setup_code_hash", lambda: hashlib.sha256(b"right-code").hexdigest())
    headers = {"expect": "100-continue", **({"cookie": f"{SETUP_CODE_COOKIE}={code}"} if code else {})}
    paths = _over_the_one_limit(ui_app)
    assert set(_FIRST_RUN_UPLOADS) <= set(paths), paths
    read = []
    with patch("ui.api_client._local_client", _bridged_to(api_app)):
        for path in paths:
            assert upload_sender_of(path) is not None, path
            r, pulled = await _declared_upload(ui_app, path, declared=MAX_BODY_BYTES + 1, headers=headers)
            if pulled:
                read.append((path, r.status_code))
    assert read == [], "\n".join(map(str, read))


@pytest.mark.asyncio
@pytest.mark.parametrize("path", _FIRST_RUN_UPLOADS)
async def test_a_first_run_upload_with_the_setup_code_passes_its_sender_check(client, monkeypatch, path):
    """After the setup-code step, the check each first-run upload runs before its body
    lets the upload through, and a wrong code stops it there."""
    import hashlib
    from unittest.mock import patch
    from starlette.requests import Request
    from celerp.main import app as api_app
    from celerp.services import bootstrap
    from ui.routes.migrations import SETUP_CODE_COOKIE
    from ui.security import upload_sender_of
    monkeypatch.setattr(bootstrap, "setup_code_hash", lambda: hashlib.sha256(b"right-code").hexdigest())

    def caller(code, *extra):
        return Request({"type": "http", "method": "POST", "path": path, "query_string": b"",
                        "headers": [(b"cookie", f"{SETUP_CODE_COOKIE}={code}".encode()), *extra]})
    with patch("ui.api_client._local_client", _bridged_to(api_app)):
        assert await upload_sender_of(path)(caller("right-code")) is None
        assert await upload_sender_of(path)(caller("wrong-code")) is not None
        # an in-page upload (the export-set check) is sent to the step asking for the code,
        # never given a whole page to swap into the panel that asked
        in_page = await upload_sender_of(path)(caller("wrong-code", (b"hx-request", b"true")))
        assert in_page.headers.get("HX-Redirect", "").startswith("/setup"), in_page.headers
