# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary
# Copyright (c) 2026 Noah Severs. All rights reserved.
"""
Browser test conftest.
Starts FastAPI and the FastHTML UI in background threads, on per-worker ports from 18000
(API) and 18100 (UI), or from BROWSER_TEST_PORT_BASE when set.
Seeds one admin user + company. Provides a Playwright browser context with auth cookie.

Run: pytest tests/test_browser/ -m browser --tb=short
Skip from default suite: pytest -m "not browser"
"""
from __future__ import annotations

import os
import re
import socket
import threading
import time
from contextlib import contextmanager

import httpx
import pytest

# Must set env vars BEFORE importing any celerp modules (they read on import).
# DATABASE_URL is provided by the root conftest (a throwaway container, or the local
# test database CELERP_TEST_DATABASE_URL names); the browser servers run against it.
os.environ.setdefault("ALLOW_INSECURE_JWT", "true")
# The browser servers run every first-party module. Set in api_server, not here: pytest
# imports this file for any run over tests/, and a unit test must not run as a server
# whose ENABLED_MODULES pins the module list.
_ALL_MODULES = (
    "celerp-accounting,celerp-ai,celerp-connectors,celerp-contacts,celerp-sales-funnel,celerp-dashboard,celerp-docs,celerp-inventory,"
    "celerp-fixed-assets,celerp-labels,celerp-manufacturing,celerp-reports,celerp-subscriptions,celerp-verticals"
)

# Per-xdist-worker ports so the browser suite can SHARD with `-n` (each worker boots its own API +
# UI servers and browser against its own worker database — see the root conftest's per-worker DB).
# gw0 -> +0, gw1 -> +1, ...; "" / "master" (no xdist) -> +0. API and UI ranges never overlap.
# BROWSER_TEST_PORT_BASE moves both ranges so two suites can run on one machine at once.
_worker = os.environ.get("PYTEST_XDIST_WORKER", "")
_offset = int(_worker[2:]) if _worker[2:].isdigit() else 0
_PORT_BASE = int(os.environ.get("BROWSER_TEST_PORT_BASE", "18000"))
_API_PORT = _PORT_BASE + _offset
_UI_PORT = _PORT_BASE + 100 + _offset
_API_BASE = f"http://127.0.0.1:{_API_PORT}"
_UI_BASE = f"http://127.0.0.1:{_UI_PORT}"

_TEST_EMAIL = "browser_test@celerp.test"
_TEST_PASSWORD = "BrowserTest123!"
_TEST_COMPANY = "Browser Test Co"


# ── Port helpers ──────────────────────────────────────────────────────────────

def _wait_for_port(port: int, timeout: float = 15.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                return
        except OSError:
            time.sleep(0.1)
    raise RuntimeError(f"Port {port} did not open within {timeout}s")


def _require_free_port(port: int) -> None:
    """A server already on the port is not this run's: its code and database would be
    tested instead, so refuse to start rather than use it."""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.2):
            pass
    except OSError:
        return
    raise RuntimeError(f"Port {port} is already in use by another server; set BROWSER_TEST_PORT_BASE "
                       "to a free range to run the browser suite alongside it")


def _reset_pg_database() -> None:
    """Drop + recreate the public schema, so the browser session starts clean (the app
    rebuilds all tables via create_all when the server boots) and leaves the database empty.
    A lock still held on a table fails the reset at once rather than hanging the session."""
    import psycopg2
    from urllib.parse import urlsplit

    parts = urlsplit(os.environ["DATABASE_URL"].replace("+asyncpg", ""))
    conn = psycopg2.connect(host=parts.hostname, port=parts.port, user=parts.username,
                            password=parts.password, dbname=parts.path.lstrip("/"))
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            cur.execute("SET lock_timeout = '10s'")
            cur.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
    finally:
        conn.close()


# ── Server fixtures ───────────────────────────────────────────────────────────

def _serve_api():
    """FastAPI on this worker's API port against the (Postgres) test database, from a clean
    schema to a clean schema."""
    _require_free_port(_API_PORT)
    import uvicorn
    os.environ.setdefault("ENABLED_MODULES", _ALL_MODULES)
    # Start from a clean schema; the app rebuilds tables on startup (create_all).
    _reset_pg_database()

    from celerp.main import app
    from celerp.services import update

    async def _no_index_call(*args, **kwargs):
        return None

    config = uvicorn.Config(app, host="127.0.0.1", port=_API_PORT, log_level="error")
    server = uvicorn.Server(config)
    # The update loop asks the package index a minute after startup; its answer would
    # light the bell part way through a run, so pages would differ with run length.
    # Every other outbound call of the API and UI servers (both run in this process) goes
    # through a proxy port that is bound and never listens, so it is refused at once: the
    # pages read the relay's and the internet's absence, the same on every machine.
    closed = socket.socket()
    closed.bind(("127.0.0.1", 0))
    proxy = f"http://127.0.0.1:{closed.getsockname()[1]}"
    with closed, pytest.MonkeyPatch.context() as mp:
        mp.setattr(update, "auto_update_tick", _no_index_call)
        for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
            mp.setenv(name, proxy)
        for name in ("NO_PROXY", "no_proxy"):
            mp.setenv(name, "localhost,127.0.0.1")
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        _wait_for_port(_API_PORT)
        yield _API_BASE
        server.should_exit = True
        thread.join(timeout=3)
    _reset_pg_database()


@pytest.fixture(scope="session")
def api_server():
    """Start FastAPI on this worker's API port against the (Postgres) test database."""
    yield from _serve_api()


@pytest.fixture(scope="session")
def ui_server(api_server):
    """Start FastHTML UI on this worker's UI port pointing at the API server."""
    _require_free_port(_UI_PORT)
    import uvicorn
    os.environ["API_URL"] = api_server
    os.environ["CELERP_API_URL"] = api_server

    # Patch API_BASE at its single source of truth; route modules import it
    # function-locally, so every call picks up the test URL without a reload.
    import ui.config as ui_cfg
    ui_cfg.API_BASE = api_server

    from ui.app import app as ui_app

    # The root conftest imports ui.app / celerp.main with MODULE_DIR set to "" (no
    # module trees), so neither app loaded any modules. Register the module UI routes
    # here from the default dirs - otherwise module-gated UI (e.g. the credit-note
    # Receive Returns button, which reads loaded_modules()) never renders.
    # Use absolute paths so load_all resolves correctly regardless of cwd.
    from celerp.modules.loader import load_all, register_ui_routes
    import pathlib as _pl
    _repo_root = _pl.Path(__file__).resolve().parents[2]
    _abs_module_dirs = ",".join(
        str(_repo_root / d.strip())
        for d in (os.environ.get("MODULE_DIR") or "default_modules").split(",")
        if d.strip()
    )
    _enabled = {m.strip() for m in os.environ.get("ENABLED_MODULES", "").split(",") if m.strip()}
    if _abs_module_dirs and _enabled:
        _loaded = load_all(_abs_module_dirs, _enabled)
        # The root conftest already wired some modules' UI routes straight onto
        # this app (importing their ui_routes module to do it); the loader refuses
        # a route that is already registered, so it registers only the rest.
        import sys as _sys
        register_ui_routes(ui_app, [m for m in _loaded if m.get("ui_routes") not in _sys.modules])

    config = uvicorn.Config(ui_app, host="127.0.0.1", port=_UI_PORT, log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    _wait_for_port(_UI_PORT)
    yield _UI_BASE
    server.should_exit = True
    thread.join(timeout=3)


# ── User + company seed ───────────────────────────────────────────────────────

# Pooled connections are dropped client-side well inside the test servers' 5 s
# keep-alive window, so a request after an idle gap (Playwright work between API
# calls) never reuses a socket the server has just closed.
_API_LIMITS = httpx.Limits(keepalive_expiry=3.0)


@pytest.fixture(scope="session")
def seeded_user(api_server):
    """
    Register an admin user + seed a company via the API.
    Returns {"email": str, "password": str, "access_token": str, "refresh_token": str}.
    """
    with httpx.Client(base_url=api_server, timeout=10, limits=_API_LIMITS) as client:
        # Bootstrap the app first (creates DB tables)
        r = client.get("/health")
        assert r.status_code == 200, f"API not healthy: {r.text}"

        # Register user
        r = client.post("/auth/register", json={
            "email": _TEST_EMAIL,
            "password": _TEST_PASSWORD,
            "name": "Browser Test User",
            "company_name": _TEST_COMPANY,
        })
        if r.status_code in (403, 409):
            # Already registered / bootstrapped from a previous run (port reused)
            r = client.post("/auth/login", json={
                "email": _TEST_EMAIL,
                "password": _TEST_PASSWORD,
            })
        assert r.status_code == 200, f"Auth failed: {r.text}"
        data = r.json()

    return {
        "email": _TEST_EMAIL,
        "password": _TEST_PASSWORD,
        "access_token": data["access_token"],
        "refresh_token": data["refresh_token"],
    }


# ── Playwright fixtures ────────────────────────────────────────────────────────

def auth_cookie(name: str, token: str) -> dict:
    """A session cookie as the UI sets it, lapsing with the token it holds: the UI gives each
    cookie its token's lifetime, so a browser stops sending an expired access token and the UI
    renews the session from the refresh cookie. A cookie kept past its token instead sends
    the expired token, which the UI answers with the sign-in page."""
    from jose import jwt
    return {"name": name, "value": token, "domain": "127.0.0.1", "path": "/",
            "expires": float(jwt.get_unverified_claims(token)["exp"])}


def session_cookies(seeded_user) -> list[dict]:
    """The suite's session as a browser holds it: the access cookie and, as a sign-in sets
    both, the refresh one beside it, so the session outlives the access token's few minutes
    for the length of the suite, the way a signed-in user's does."""
    return [auth_cookie(name, seeded_user[key])
            for name, key in (("celerp_token", "access_token"), ("celerp_refresh", "refresh_token"))]


@pytest.fixture(scope="session")
def browser_context(playwright, ui_server, seeded_user):
    """Chromium session context signed in with the suite's session cookies."""
    browser = playwright.chromium.launch(headless=True)
    ctx = browser.new_context(base_url=ui_server)
    ctx.add_cookies(session_cookies(seeded_user))
    # The health banner reports the real host's RAM/CPU/disk. Under a parallel suite the CPU
    # passes its warning line, and the banner, shown just after load, pushes the page down
    # under whatever a test is hovering. No browser test is about the host's load.
    ctx.route("**/health/system", lambda route: route.fulfill(json={"overall": "ok"}))
    yield ctx
    browser.close()


class SharedSignIn:
    """The suite's sign-in on the browser its tests share. Every test starts signed in and the
    browser is put back to the suite's own cookies after it, whoever the test signed in as or
    out. The cookies put back are always the suite's, never what the browser held when the test
    began: a sign-in lost between two tests would otherwise be kept lost for every later one.

    Such a loss is an error, not something to repair quietly, since the app may have caused it:
    the test that finds it runs signed in and then reports it, naming the test before."""

    def __init__(self, context, cookies: list[dict]) -> None:
        self._context = context
        self._cookies = cookies
        self._last_test = "the start of the run"

    @staticmethod
    def _session(token: str) -> str:
        from jose import JWTError, jwt
        try:
            claims = jwt.get_unverified_claims(token)
        except JWTError:
            return "an unreadable token"
        return f"user {claims.get('sub')}, company {claims.get('company_id')}"

    def _held(self) -> str:
        names = {c["name"] for c in self._cookies}
        held = [f"{c['name']} ({self._session(c['value'])}, expires {c['expires']:.0f})"
                for c in self._context.cookies() if c["name"] in names]
        return f"{', '.join(held) or 'no sign-in cookie'} at {time.time():.0f}"

    def loss(self) -> str | None:
        """What happened to the sign-in since the last test, or None while the browser holds
        it. A cookie past its token's lifetime is not lost: the browser drops it, and the UI
        renews the session from the refresh cookie."""
        held = {c["name"]: c["value"] for c in self._context.cookies()}
        now = time.time()  # after the read, so a cookie lapsing in between is not called lost
        if all(c["name"] in held and self._session(held[c["name"]]) == self._session(c["value"])
               for c in self._cookies if c["expires"] > now):
            return None
        return f"the shared browser lost its sign-in after {self._last_test}: it held {self._held()}"

    def restore(self) -> None:
        self._context.clear_cookies()
        self._context.add_cookies(self._cookies)

    @contextmanager
    def kept(self, test: str):
        """Runs *test* signed in, then puts the sign-in back and reports one lost before it."""
        loss = self.loss()
        if loss:
            self.restore()
        yield
        # Shown by pytest only when the test failed: a loss that lands during a test fails it.
        print(f"shared sign-in: the test before was {self._last_test}; this one ended with {self._held()}")
        self.restore()
        self._last_test = test
        if loss:
            pytest.fail(f"{loss}. It was put back before {test}.", pytrace=False)


@pytest.fixture(scope="session")
def shared_sign_in(browser_context, seeded_user):
    sign_in = SharedSignIn(browser_context, session_cookies(seeded_user))
    yield sign_in
    loss = sign_in.loss()
    if loss:
        pytest.fail(loss, pytrace=False)


@pytest.fixture(autouse=True)
def _shared_session_kept(request):
    """Every test that uses the shared browser starts signed in and leaves it signed in."""
    if "browser_context" not in request.fixturenames:
        yield
        return
    with request.getfixturevalue("shared_sign_in").kept(request.node.nodeid):
        yield


@pytest.fixture
def page(browser_context, ui_server, request):
    """Fresh page per test, from cold server- and client-side state. On setup, drop the UI's
    per-token metadata snapshot, forget the saved column setups (kept on the server per user) and
    clear the app origin's localStorage, so state (columns, Excel-funnel filters, etc.) can't leak
    in from an earlier test - that is what made the suite order- and shard-sensitive (e.g. the
    inventory attribute funnel). The storage is cleared
    through the browser, not a page's script, so it holds however the earlier test left its page
    (closed, or on about:blank where a script can no longer reach the app's storage); a new page
    has its own sessionStorage.

    A Playwright trace is recorded and, on failure, saved to /tmp/playwright_failures so CI-only
    browser flakes (which never reproduce locally) can be diagnosed from the uploaded artifact -
    the trace carries the DOM snapshots, network log and console for every step."""
    # The UI holds a short-lived per-token metadata snapshot (schema, locations,
    # units, category labels). In the app that snapshot is dropped the instant a
    # schema/preset/location write goes through the UI. Browser tests seed those
    # writes straight against the API, which the UI never sees, so a snapshot a
    # prior test warmed would mask this test's setup. Start each test from a cold
    # snapshot, the same reason the column setups and localStorage are cleared below.
    from ui import api_client
    api_client._reset_metadata_cache_for_tests()
    clear_column_prefs()

    p = browser_context.new_page()
    browser_context.new_cdp_session(p).send(
        "Storage.clearDataForOrigin", {"origin": ui_server, "storageTypes": "local_storage"})
    browser_context.tracing.start(snapshots=True, screenshots=True, sources=True)
    # A column setup save the server refused fails the test (GEN-084): the page shows the error,
    # but a test that only reads the page back could otherwise pass on the setup it already held.
    # A test that refuses saves on purpose says so with @pytest.mark.column_save_refused.
    refused: list[str] = []
    p.on("response", lambda r: refused.append(f"{r.status} {r.request.method} {r.url}")
         if "/column-prefs" in r.url and r.status >= 400 else None)
    yield p
    if getattr(request.node, "_failed", False):
        import pathlib
        fail_dir = pathlib.Path("/tmp/playwright_failures")
        fail_dir.mkdir(parents=True, exist_ok=True)
        try:
            browser_context.tracing.stop(path=str(fail_dir / f"{request.node.name}.trace.zip"))
        except Exception:
            pass
    else:
        try:
            browser_context.tracing.stop()
        except Exception:
            pass
    if not p.is_closed():
        p.close()
    if refused and not request.node.get_closest_marker("column_save_refused") and not getattr(request.node, "_failed", False):
        pytest.fail(f"a column setup save was refused: {refused}")


@pytest.fixture(scope="session")
def unauthed_context(playwright, ui_server, seeded_user):
    """Browser context WITHOUT any auth cookie (for auth-wall tests), against an
    installation that already has its first user, so a signed-out visitor is sent
    to login rather than first-run setup whatever test runs first."""
    browser = playwright.chromium.launch(headless=True)
    ctx = browser.new_context(base_url=ui_server)
    yield ctx
    browser.close()


@pytest.fixture
def unauthed_page(unauthed_context):
    p = unauthed_context.new_page()
    yield p
    if not p.is_closed():
        p.close()


# ── Failure screenshot hook ────────────────────────────────────────────────────

@pytest.hookimpl(tryfirst=True, hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    rep = outcome.get_result()
    if rep.when == "call" and rep.failed:
        item._failed = True  # signals the page fixture to save its Playwright trace
        page = item.funcargs.get("page") or item.funcargs.get("unauthed_page")
        if page and not page.is_closed():
            import pathlib
            fail_dir = pathlib.Path("/tmp/playwright_failures")
            fail_dir.mkdir(parents=True, exist_ok=True)
            try:
                page.screenshot(path=str(fail_dir / f"{item.name}.png"))
            except Exception:
                pass


# ── API helper (for seeding in tests) ────────────────────────────────────────

class _RenewingAuth(httpx.Auth):
    """Renews the client's sign-in once when the API answers 401, as the UI does: an
    access token lives minutes and a worker's run outlives it. The renewed token goes
    on the client's own Authorization header, which tests read."""

    def __init__(self, refresh_token: str) -> None:
        self.refresh_token = refresh_token
        self.client: httpx.Client | None = None

    def auth_flow(self, request):
        response = yield request
        if response.status_code != 401 or self.client is None:
            return
        renewed = yield httpx.Request("POST", request.url.copy_with(path="/auth/token/refresh", query=None),
                                      json={"refresh_token": self.refresh_token})
        if renewed.status_code != 200:
            return
        renewed.read()
        pair = renewed.json()
        self.refresh_token = pair["refresh_token"]
        self.client.headers["Authorization"] = request.headers["Authorization"] = f"Bearer {pair['access_token']}"
        yield request


@pytest.fixture(scope="session")
def api(api_server, seeded_user):
    """Synchronous httpx client signed in to the API, renewing its sign-in when it lapses."""
    auth = _RenewingAuth(seeded_user["refresh_token"])
    headers = {"Authorization": f"Bearer {seeded_user['access_token']}"}
    with httpx.Client(base_url=api_server, headers=headers, auth=auth, timeout=10,
                      limits=_API_LIMITS) as client:
        auth.client = client
        yield client


def _test_db():
    import psycopg2
    from urllib.parse import urlsplit
    parts = urlsplit(os.environ["DATABASE_URL"].replace("+asyncpg", ""))
    conn = psycopg2.connect(host=parts.hostname, port=parts.port, user=parts.username,
                            password=parts.password, dbname=parts.path.lstrip("/"))
    conn.autocommit = True
    return conn


def clear_session_registry() -> None:
    """Wipe session_registry rows so a second user can log in (the direct
    connection limit allows one active session; nonces stay valid)."""
    conn = _test_db()
    with conn.cursor() as cur:
        cur.execute("DELETE FROM session_registry;")
    conn.close()


def clear_column_prefs() -> None:
    """Forget every user's saved column setup (a server copy per user, read by every device),
    so a table opens with its default columns."""
    conn = _test_db()
    with conn.cursor() as cur:
        cur.execute("UPDATE companies SET settings = (settings::jsonb - 'column_prefs')::json"
                    " WHERE settings::jsonb ? 'column_prefs';")
    conn.close()


def saved_column_layout(api, table: str, ready) -> dict:
    """The signed-in user's saved column setup for *table* once ``ready(layout)`` holds (a change
    on the page is saved in the background); it fails the test when that does not hold within a
    few seconds."""
    deadline = time.monotonic() + 5
    while True:
        layout = api.get("/companies/me/column-prefs").json().get(table) or {}
        if ready(layout):
            return layout
        if time.monotonic() > deadline:  # a save that failed or never came is a failure, not a pass
            raise AssertionError(f"the saved column setup of {table} never got there: {layout}")
        time.sleep(0.1)


def css_class(name: str) -> re.Pattern:
    """A class attribute holding *name* as one whole class, for expect(...).to_have_class.
    The expect retries until it holds; a class read once can see the element mid-swap,
    while htmx still holds its settling classes."""
    return re.compile(rf"(^|\s){re.escape(name)}(\s|$)")


def open_getting_started(page):
    """The dashboard's "Bring in your data" card, opened: it is one line until then."""
    card = page.locator("#getting-started-card")
    card.locator("summary").click()
    return card


def wait_for_topbar(page) -> None:
    """Waits until the top bar's help button and company switcher have loaded in place of
    their placeholders. Both arrive after the page's load event and, on a phone, add a top
    bar row that pushes the page down, so a layout read before then can measure one box
    before the shift and the next one after it."""
    for placeholder in ("#topbar-help", "#topbar-company-switcher"):
        page.wait_for_selector(placeholder, state="detached")


def htmx_settled(locator) -> None:
    """Waits until htmx has wired up the element *locator* names: neither it, nor what holds
    it, nor what it holds is still settling from a swap. htmx attaches a swapped-in element's
    triggers (an input's save on blur) only when the swap settles, when it drops htmx-added,
    so a field typed into and left before then sends nothing. Name the element the swap
    brings in: a container that is already on the page passes before the swap arrives."""
    from playwright.sync_api import expect
    locator.wait_for()
    added = "contains(concat(' ', normalize-space(@class), ' '), ' htmx-added ')"
    expect(locator.locator(f"xpath=ancestor-or-self::*[{added}]")).to_have_count(0)
    expect(locator.locator(".htmx-added")).to_have_count(0)


def htmx_idle(page) -> None:
    """Waits until htmx is quiet across the whole page: loaded, fonts in, no request in flight
    and no swap still settling, and it stays so for three polls, because a fragment a swap
    brings in can start its own load. Parts of a page that load after it
    (``hx-trigger="load"``) are then in place, so what is read or pictured is the screen the
    person sees, not one mid-load. A navigation in between starts the count again."""
    page.wait_for_function("""() => {
      const busy = document.readyState !== "complete" || document.fonts.status !== "loaded"
        || document.querySelector(".htmx-request, .htmx-swapping, .htmx-settling, .htmx-added");
      window.__htmxQuietPolls = busy ? 0 : (window.__htmxQuietPolls || 0) + 1;
      return window.__htmxQuietPolls >= 3;
    }""", polling=100)


def settled_boxes(page, *selectors: str) -> list[dict]:
    """The box of the first element matching each selector, all read in one pass once the
    top bar has loaded (``wait_for_topbar``), web fonts have loaded and the layout has had two frames to settle. Boxes read one call at a
    time can straddle a reflow (a font swap, a header part that loads after the page), so two
    of them would describe layouts the person never sees together."""
    wait_for_topbar(page)
    return page.evaluate("""async (selectors) => {
      await document.fonts.ready;
      await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
      return selectors.map(s => { const r = document.querySelector(s).getBoundingClientRect();
        return {x: r.x, y: r.y, width: r.width, height: r.height}; });
    }""", list(selectors))


_WATCH_CONFIRMS_JS = """() => {
  if (window.__celerpConfirmWatch) return;
  window.__celerpConfirmWatch = true;
  new MutationObserver(changes => changes.forEach(c => c.addedNodes.forEach(n => {
    if (n.nodeType !== 1 || !n.matches('dialog.confirm-dialog')) return;
    window.celerpConfirmAsked(n.querySelector('.confirm-dialog__question').textContent)
      .then(choice => n.querySelector(`button[value="${choice}"]`).click());
  }))).observe(document, {childList: true, subtree: true});
}"""


def answer_confirms(page, answer=lambda question: True) -> None:
    """Answers every question the app asks in its own confirmation dialog (celerpConfirm in
    shell.py): ``answer(question)`` decides, then the dialog's own Confirm or Cancel button is
    clicked. The browser's plain box is never used, so ``page.on("dialog")`` does not see these
    questions. The click comes from the page because a Playwright call made inside a binding
    callback never returns."""
    page.expose_binding("celerpConfirmAsked", lambda source, question: "ok" if answer(question) else "")
    page.add_init_script(f"({_WATCH_CONFIRMS_JS})()")
    if page.url != "about:blank":
        page.evaluate(_WATCH_CONFIRMS_JS)


def answer_in_app(page, accept: bool = True) -> str:
    """Answers the question open in the app's own confirmation dialog with Confirm or Cancel,
    once it shows, and returns the question."""
    dialog = page.locator("dialog.confirm-dialog[open]")
    question = dialog.locator(".confirm-dialog__question").inner_text()
    dialog.locator(f"button[value='{'ok' if accept else ''}']").click()
    return question


def release_held_routes(page, glob: str, held: list) -> None:
    """Aborts the requests a test held with page.route(glob, held.append), then removes
    the route. Unrouting first would send every held request on to the server."""
    for route in held:
        route.abort()
    page.unroute(glob)


def wait_for_landing(page, timeout: float = 30000) -> str:
    """Waits until the page has left Settings and returns the path it landed on, after
    checking it is where signing in lands: the first page in the menu (top-level entries
    render before the groups, so it is the sidebar's first link)."""
    from urllib.parse import urlsplit
    page.wait_for_url(lambda u: not urlsplit(u).path.startswith("/settings"), timeout=timeout)
    page.wait_for_load_state("load")
    url = urlsplit(page.url)
    landed = url.path + (f"?{url.query}" if url.query else "")
    first = page.locator(".sidebar a.nav-link").first.get_attribute("href")
    assert landed == first, f"landed on {landed}, the first page in the menu is {first}"
    return landed


@pytest.fixture
def keep_sign_ins():
    """For a test that signs everyone out (a forced sign-in, a recovery): puts every
    user's session nonce back afterwards, so the suite's shared tokens stay valid."""
    conn = _test_db()
    with conn.cursor() as cur:
        cur.execute("SELECT user_id, nonce FROM user_auth_state")
        rows = cur.fetchall()
    try:
        yield
    finally:
        with conn.cursor() as cur:
            for user_id, nonce in rows:
                cur.execute("UPDATE user_auth_state SET nonce = %s WHERE user_id = %s", (nonce, user_id))
        conn.close()
        clear_session_registry()


def set_session_cookies(context, access_token: str, refresh_token: str | None = None) -> None:
    """Sign *context* in as one session, replacing every cookie it held: the access cookie and,
    when given, the refresh cookie the UI renews a lapsed access cookie with, as it does for a
    user. Without one the session ends with its access token."""
    context.clear_cookies()
    context.add_cookies([auth_cookie(name, token) for name, token in
                         (("celerp_token", access_token), ("celerp_refresh", refresh_token)) if token])


@pytest.fixture
def fresh_company(api_server, browser_context, api):
    """A brand-new, empty company for tests that need a clean slate, isolated from
    the shared session company's accumulated data (drafts/finals/contacts).

    Creates the company (POST /companies), points BOTH the browser page (auth
    cookie) and the returned API client at it; _shared_session_kept puts the browser
    back on the session company afterward.
    """
    import uuid as _uuid
    r = api.post("/companies", json={"name": f"Isolated {_uuid.uuid4().hex[:6]}"})
    assert r.status_code in (200, 201), f"create company failed: {r.text}"
    new_token = r.json()["access_token"]

    set_session_cookies(browser_context, new_token, r.json()["refresh_token"])
    client = httpx.Client(
        base_url=api_server, headers={"Authorization": f"Bearer {new_token}"}, timeout=10,
        limits=_API_LIMITS,
    )
    with client:
        yield client


@pytest.fixture
def company_with_books(fresh_company):
    """A company whose books currency is set: the assistant proposes accounting changes
    only once the books have a currency (it refuses them while none is set)."""
    r = fresh_company.patch("/companies/me/books", json={"currency": "USD"})
    assert r.status_code == 200, r.text
    return fresh_company


@pytest.fixture(scope="session", autouse=True)
def _reset_event_loop_after_playwright():
    """Playwright's sync API creates and closes its own asyncio event loop.

    After pw.stop() closes that loop, the asyncio policy still references a
    closed/dead loop. Any subsequent pytest-asyncio fixtures then fail with
    'Runner.run() cannot be called from a running event loop'.

    This fixture yields first (so all browser tests run), then installs a
    fresh event loop so unit tests that run after browser tests get a clean
    slate. We do NOT take ``playwright`` as a dep - that would tear down
    before playwright stops, still leaving a closed loop.
    """
    import asyncio
    yield
    # All browser tests finished. Install a new loop so pytest-asyncio can
    # create its own runner for any tests that follow.
    asyncio.get_event_loop_policy().set_event_loop(asyncio.new_event_loop())


@pytest.fixture(scope="module")
def install():
    """A new install for this test module, on its own database and ports (fresh_install)."""
    from .fresh_install import new_install

    with new_install() as fresh:
        yield fresh


@pytest.fixture
def fresh(install):
    """The module's new install with no owner yet."""
    install.ensure_new()
    return install


def open_more(page) -> None:
    """Open a document's More menu (GEN-064), where its secondary actions sit, if it is closed."""
    closed = page.locator(".doc-more:not([open]) > summary")
    if closed.count():
        closed.first.click()


def open_tab(page, key: str) -> None:
    """Open a record's section tab (GEN-065) by its pane key, as a reader clicks it."""
    tab = page.locator(f"#dv-tab-{key}")
    tab.wait_for(state="attached", timeout=10000)
    if tab.get_attribute("aria-selected") != "true":
        tab.click()
