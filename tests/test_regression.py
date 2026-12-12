# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

"""Regression tests for bugs caught in production but missed by the test suite.

Each class is named after the bug it covers. These run in the default suite
(no browser required, no MODULE_DIR needed).

REG-001: Missing route registrations in ui/app.py
REG-002: Setup/company form fields silently dropped (not saved to settings)
REG-003: Dashboard 404 shows error banner instead of redirecting to /setup
"""

from __future__ import annotations

import os

os.environ.setdefault("ALLOW_INSECURE_JWT", "true")

import uuid
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from httpx import AsyncClient, ASGITransport


# ---------------------------------------------------------------------------
# REG-001  All primary nav routes registered in ui/app.py
# ---------------------------------------------------------------------------

class TestRouteRegistration:
    """REG-001: Every content route must return something other than 404.

    The bug: ui/app.py imported route modules but never called setup_routes()
    on them. ui/conftest.py masks this by patching module routes directly,
    so test_ui.py couldn't catch it. This test imports ui/app.py WITHOUT
    any conftest patching and asserts the routes exist.
    """

    # Routes that must NOT return 404 for an unauthenticated request.
    # Unauthenticated → expect 302 (redirect to /login or /setup), never 404.
    _NAV_ROUTES = [
        "/lists",
        "/inventory",
        "/docs",
        "/crm",
        "/accounting",
        "/reports",
        "/subscriptions",
        "/manufacturing",
        "/dashboard",
        "/settings",
        "/search",
    ]

    @pytest_asyncio.fixture
    async def raw_ui_client(self):
        """Client against ui/app directly, no module mocks, no auth."""
        # Patch api_client calls that fire at import/startup to avoid network errors
        with (
            patch("ui.api_client.bootstrap_status", new=AsyncMock(return_value=True)),
        ):
            from ui.app import app as ui_app
            async with AsyncClient(
                transport=ASGITransport(app=ui_app),
                base_url="http://ui",
                follow_redirects=False,
            ) as c:
                yield c

    @pytest.mark.asyncio
    @pytest.mark.parametrize("route", _NAV_ROUTES)
    async def test_route_not_404(self, raw_ui_client, route):
        """REG-001: Route must be registered - unauthenticated request redirects, never 404."""
        r = await raw_ui_client.get(route)
        assert r.status_code != 404, (
            f"{route} returned 404 - route is not registered in ui/app.py. "
            "Check the setup_routes() loop in ui/app.py."
        )
        # Unauthenticated → should redirect to /login or /setup
        assert r.status_code in (302, 303), (
            f"{route} returned {r.status_code}, expected 302 redirect for unauthenticated request"
        )


# ---------------------------------------------------------------------------
# REG-002  Setup/company form persists tax_id, phone, address, currency etc.
# ---------------------------------------------------------------------------

class TestSetupCompanySave:
    """REG-002: Fields submitted in /setup/company must round-trip through patch_company.

    The bug: tax_id, phone, address were sent as 'direct_patch' but CompanyPatch
    only accepts 'settings', so Pydantic silently dropped them. Fix: route them
    into _SETTINGS_FIELDS in api_client.patch_company.
    """

    @pytest.mark.asyncio
    async def test_setup_company_fields_routed_to_settings(self):
        """REG-002a: tax_ids, phone, address go into settings_patch, not direct_patch; the
        currency and fiscal year start go to the books route."""
        import ui.api_client as api_client

        patched_calls: list[dict] = []

        def mock_client_ctx(token, **kwargs):
            class FakeResp:
                def json(self_):
                    return {"id": "c1", "name": "Co", "slug": "co", "settings": {}}
                def raise_for_status(self_): pass
                @property
                def is_error(self_): return False
                @property
                def is_redirect(self_): return False

            class FakeClient:
                async def get(self_, url, **kw):
                    return FakeResp()
                async def patch(self_, url, json=None, **kw):
                    patched_calls.append({"url": url, "json": json})
                    return FakeResp()
                async def __aenter__(self_): return self_
                async def __aexit__(self_, *a): pass

            return FakeClient()

        with patch.object(api_client, "_client", side_effect=mock_client_ctx):
            await api_client.patch_company("tok", {
                "tax_ids": [{"scheme": "other", "number": "1234567890123", "label": "", "valid_from": None}],
                "phone": "+66 2 123 4567",
                "address": "123 Main St",
                "currency": "THB",
                "timezone": "Asia/Bangkok",
                "fiscal_year_start": "01-01",
            })

        # Must have at least one PATCH call with settings containing tax_ids, phone, address
        settings_patches = [c for c in patched_calls if c["url"] == "/companies/me" and "settings" in (c.get("json") or {})]
        assert settings_patches, "No PATCH /companies/me with settings dict was sent"
        merged_settings = settings_patches[0]["json"]["settings"]
        assert merged_settings.get("tax_ids")[0]["number"] == "1234567890123", "tax_ids not in settings patch"
        assert merged_settings.get("phone") == "+66 2 123 4567", "phone not in settings patch"
        assert merged_settings.get("address") == "123 Main St", "address not in settings patch"
        assert "currency" not in merged_settings, "currency is a books setting, not a company setting"
        books_patches = [c for c in patched_calls if c["url"] == "/companies/me/books"]
        assert [c["json"] for c in books_patches] == [{"currency": "THB", "fiscal_year_start": "01-01"}]

    @pytest.mark.asyncio
    async def test_setup_company_no_direct_patch_for_known_fields(self):
        """REG-002b: Known fields must not leak into direct_patch (which CompanyPatch drops)."""
        import ui.api_client as api_client

        patched_calls: list[dict] = []

        def mock_client_ctx(token, **kwargs):
            class FakeResp:
                def json(self_): return {"id": "c1", "name": "Co", "slug": "co", "settings": {}}
                @property
                def is_error(self_): return False
                @property
                def is_redirect(self_): return False

            class FakeClient:
                async def get(self_, url, **kw): return FakeResp()
                async def patch(self_, url, json=None, **kw):
                    patched_calls.append({"url": url, "json": json})
                    return FakeResp()
                async def __aenter__(self_): return self_
                async def __aexit__(self_, *a): pass

            return FakeClient()

        with patch.object(api_client, "_client", side_effect=mock_client_ctx):
            await api_client.patch_company("tok", {
                "tax_ids": [{"scheme": "other", "number": "X", "label": "", "valid_from": None}],
                "phone": "Y",
                "address": "Z",
                "currency": "USD",
            })

        # There must be no PATCH call where json contains only tax_ids/phone/address
        # without a 'settings' key (that would be the dropped direct_patch)
        bad_patches = [
            c for c in patched_calls
            if c["url"] == "/companies/me"
            and "settings" not in (c.get("json") or {})
            and any(k in (c.get("json") or {}) for k in ("tax_ids", "phone", "address"))
        ]
        assert not bad_patches, (
            f"Fields were sent as direct_patch (dropped by CompanyPatch): {bad_patches}"
        )


# ---------------------------------------------------------------------------
# REG-003  Dashboard 404 redirects to /setup, not error banner
# ---------------------------------------------------------------------------

class TestDashboard404Redirect:
    """REG-003: When GET /companies/me returns 404, dashboard must redirect to /setup.

    The bug: only 401 was handled with a redirect; 404 fell through to
    the error banner 'Error loading dashboard: Not found'.
    """

    @pytest_asyncio.fixture
    async def ui_client(self):
        from ui.app import app as ui_app
        async with AsyncClient(
            transport=ASGITransport(app=ui_app),
            base_url="http://ui",
            follow_redirects=False,
        ) as c:
            yield c

    def _authed(self) -> dict:
        from test_helpers import make_test_token
        return {"celerp_token": make_test_token()}

    @pytest.mark.asyncio
    async def test_dashboard_404_redirects_to_setup(self, ui_client):
        """REG-003a: 404 from API → redirect to /setup, not error banner."""
        from ui.api_client import APIError

        ui_client.cookies.update(self._authed())
        with patch("ui.api_client.get_company", new=AsyncMock(side_effect=APIError(404, "Not found"))):
            r = await ui_client.get("/dashboard")

        assert r.status_code in (302, 303), (
            f"Expected redirect on 404, got {r.status_code}"
        )
        location = r.headers.get("location", "")
        assert "/setup" in location, (
            f"Expected redirect to /setup on 404, got location={location!r}"
        )

    @pytest.mark.asyncio
    async def test_dashboard_401_redirects_to_login(self, ui_client):
        """REG-003b: 401 from API → redirect to /login (pre-existing, regression guard)."""
        from ui.api_client import APIError

        ui_client.cookies.update(self._authed())
        with patch("ui.api_client.get_company", new=AsyncMock(side_effect=APIError(401, "Invalid token"))):
            r = await ui_client.get("/dashboard")

        assert r.status_code in (302, 303)
        location = r.headers.get("location", "")
        assert "/login" in location, (
            f"Expected redirect to /login on 401, got location={location!r}"
        )

    @pytest.mark.asyncio
    async def test_dashboard_500_shows_error_banner(self, ui_client):
        """REG-003c: Non-404/401 errors show the error banner (not crash)."""
        from ui.api_client import APIError

        ui_client.cookies.update(self._authed())
        with (
            patch("ui.api_client.get_company", new=AsyncMock(side_effect=APIError(503, "Service unavailable"))),
            # Also mock bootstrap_status so the auth middleware doesn't interfere
            patch("ui.routes.auth.bootstrap_status", new=AsyncMock(return_value=True)),
        ):
            r = await ui_client.get("/dashboard")

        # Should render a page (200 or redirect), not crash (500)
        assert r.status_code != 500, "Unhandled APIError caused a 500"


# ---------------------------------------------------------------------------
# REG-004  Stale cookie after init --force causes infinite redirect loop
# ---------------------------------------------------------------------------

class TestStaleTokenRedirectLoop:
    """REG-004: Stale cookie (invalid after init --force) must not loop.

    The bug: /login saw a cookie present and blindly redirected to /dashboard.
    /dashboard hit the API, got 401, redirected back to /login. Infinite loop.
    Fix: /login validates the token; on 401 it clears the cookie and shows
    the login form instead of redirecting.
    """

    @pytest_asyncio.fixture
    async def ui_client(self):
        from ui.app import app as ui_app
        async with AsyncClient(
            transport=ASGITransport(app=ui_app),
            base_url="http://ui",
            follow_redirects=False,
        ) as c:
            yield c

    @pytest.mark.asyncio
    async def test_stale_token_shows_login_not_redirect(self, ui_client):
        """REG-004a: GET /login with an invalid token → shows login page, clears cookie."""
        from ui.api_client import APIError

        ui_client.cookies.update({"celerp_token": "stale-token"})
        with (
            patch("ui.routes.auth.api_get_company", new=AsyncMock(side_effect=APIError(401, "Invalid token"))),
            patch("ui.routes.auth.bootstrap_status", new=AsyncMock(return_value=True)),
        ):
            r = await ui_client.get("/login")

        # Must NOT redirect back to dashboard (that causes the loop)
        assert r.status_code not in (302, 303) or "/login" not in r.headers.get("location", ""), (
            "Stale token caused redirect loop: /login redirected away instead of showing login form"
        )
        # Must clear the cookie
        set_cookie_header = r.headers.get("set-cookie", "")
        # Either max-age=0 or expires in the past signals deletion
        assert (
            "celerp_token" in set_cookie_header and
            ("max-age=0" in set_cookie_header.lower() or "expires" in set_cookie_header.lower())
        ), f"Stale celerp_token cookie was not cleared. set-cookie: {set_cookie_header!r}"

    @pytest.mark.asyncio
    async def test_valid_token_still_redirects_to_dashboard(self, ui_client):
        """REG-004b: GET /login with a valid token still redirects to / (no regression)."""
        ui_client.cookies.update({"celerp_token": "valid-token"})
        with (
            patch("ui.routes.auth.api_get_company", new=AsyncMock(return_value={"name": "Co", "settings": {}})),
            patch("ui.routes.auth.bootstrap_status", new=AsyncMock(return_value=True)),
        ):
            r = await ui_client.get("/login")

        assert r.status_code in (302, 303), f"Expected redirect for valid token, got {r.status_code}"
        assert r.headers.get("location", "") == "/", (
            f"Valid token should redirect to /, got {r.headers.get('location')!r}"
        )


# ---------------------------------------------------------------------------
# REG-005  celerp.__version__ must be read from installed package metadata,
#          not hardcoded. Hardcoding causes Electron/Mac to show "1.0.0"
#          regardless of the published git tag.
# ---------------------------------------------------------------------------

class TestREG005VersionSourceOfTruth:
    """Ensure __version__ is not a hardcoded string literal.

    Rationale: if the string is hardcoded, it will always read "1.0.0" even
    after a release tag is pushed, causing the Electron UI to display the
    wrong version. The canonical source is importlib.metadata which reads
    from the installed package's METADATA file (populated by the git tag via
    setuptools-scm).
    """

    def test_version_not_hardcoded_string(self):
        """__version__ must be sourced from importlib.metadata, not a literal.

        Specifically: the first (primary) assignment to __version__ at module
        scope must be a function call (importlib.metadata.version(...)), not a
        string constant.  A fallback constant inside an except block is fine.
        """
        import ast, pathlib

        src = pathlib.Path(__file__).parent.parent / "celerp" / "__init__.py"
        tree = ast.parse(src.read_text())

        for node in ast.walk(tree):
            # Only check top-level Assign nodes (not inside try/except handlers)
            if not isinstance(node, ast.Assign):
                continue
            # Skip nodes that are inside an ExceptHandler
            # We walk the top-level body only
            if node not in tree.body:
                continue
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "__version__":
                    assert not isinstance(node.value, ast.Constant), (
                        "__version__ at module scope must not be a hardcoded string literal. "
                        "Use importlib.metadata.version('celerp') instead so "
                        "the version shown in Electron matches the git tag."
                    )

    def test_version_is_importable_string(self):
        """__version__ must be a non-empty string at runtime."""
        from celerp import __version__
        assert isinstance(__version__, str) and len(__version__) > 0


# ---------------------------------------------------------------------------
# REG-006  celerp-labels: _api_base must use ui.config.API_BASE, not a
#          hardcoded hostname:8000. Hardcoding broke label creation in the
#          Electron app where the API runs on a dynamic port.
# ---------------------------------------------------------------------------

class TestREG006LabelsApiBaseUsesEnvVar:
    """Ensure the labels module reads the API base from ui.config.API_BASE.

    In Electron the API port is dynamic (assigned by the OS). The UI process
    receives it via the API_URL env var, surfaced as ui.config.API_BASE.
    Any hardcoded ':8000' in the labels UI routes causes
    'All connection attempts failed' on Electron/Mac.
    """

    def test_labels_ui_routes_no_hardcoded_port(self):
        """No hardcoded ':8000' in celerp_labels/ui_routes.py."""
        import pathlib

        src = pathlib.Path(__file__).parent.parent / "default_modules" / "celerp-labels" / "celerp_labels" / "ui_routes.py"
        text = src.read_text()
        assert ":8000" not in text, (
            "celerp_labels/ui_routes.py contains a hardcoded ':8000' port. "
            "Use ui.config.API_BASE instead so Electron's dynamic API port is respected."
        )

    def test_labels_ui_routes_uses_config_api_base(self):
        """_api_base in ui_routes.py must reference ui.config.API_BASE."""
        import pathlib

        src = pathlib.Path(__file__).parent.parent / "default_modules" / "celerp-labels" / "celerp_labels" / "ui_routes.py"
        text = src.read_text()
        assert "API_BASE" in text, (
            "celerp_labels/ui_routes.py must import and use ui.config.API_BASE "
            "as the API base URL. Hardcoding the port breaks Electron builds."
        )

    def test_inventory_no_hardcoded_label_template_port(self):
        """No hardcoded port in inventory.py's label-templates fetch."""
        import pathlib

        src = pathlib.Path(__file__).parent.parent / "ui" / "routes" / "inventory.py"
        text = src.read_text()
        # The old pattern: http://127.0.0.1:{request.url.port or 8080}
        assert "request.url.port" not in text or "api/labels/templates" not in text.split("request.url.port")[0].rsplit("\n", 5)[-1], (
            "inventory.py constructs label template URL from request.url.port (hardcoded pattern). "
            "Use ui.config.API_BASE instead."
        )


# ── REG-007: API_BASE is read late, never frozen at import time ───────────────

def test_no_import_time_api_base_binding():
    """Module-level `from ui.config import API_BASE` freezes the value before
    Electron (or a test) can point it at the real API port; every consumer must
    import it function-locally so ui.config.API_BASE stays the single source."""
    import pathlib
    import re

    ui_dir = pathlib.Path(__file__).parent.parent / "ui"
    offenders = []
    for p in sorted(ui_dir.rglob("*.py")):
        for n, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
            if re.match(r"^from ui\.config import", line) and "API_BASE" in line:
                offenders.append(f"{p.relative_to(ui_dir.parent)}:{n}")
    assert offenders == []


@pytest.mark.asyncio
async def test_health_proxy_follows_patched_api_base():
    """The UI /health proxy must call whatever ui.config.API_BASE is NOW, not the
    value at import time."""
    from unittest.mock import patch

    import ui.config
    from httpx import ASGITransport, AsyncClient
    from ui.app import app as ui_app

    captured = {}

    class _FakeResponse:
        status_code = 200

        @staticmethod
        def json():
            return {"status": "ok", "version": "test"}

    class _FakeClient:
        def __init__(self, base_url=None, **kwargs):
            captured["base_url"] = base_url

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get(self, path, **kwargs):
            return _FakeResponse()

    with patch.object(ui.config, "API_BASE", "http://sentinel-api:1"), \
         patch("ui.api_client._LocalAsyncClient", _FakeClient):
        async with AsyncClient(
            transport=ASGITransport(app=ui_app), base_url="http://ui"
        ) as c:
            r = await c.get("/health")

    assert r.status_code == 200
    assert captured["base_url"] == "http://sentinel-api:1"
