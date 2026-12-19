# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

"""Render-time language resolution for the lists CSV import routes.

The lists import routes build every user-facing page title, section header,
expired-data error, upsert hint, and import-result label by calling ``t()`` at
render time, so a request in a non-English language gets translated output.
These tests prove that by registering a sentinel language ``xx`` and asserting
the sentinel text reaches the rendered output while ``xx`` is the active
language. They are red against a tree that hardcodes the English literals in
``ui/routes/lists_import.py``.
"""

import pytest

from fasthtml.common import to_xml, Div, Span

import ui.api_client as api_client
from ui import i18n
from ui.routes import lists_import as li
from ui.routes.csv_import import stash_import_csv


# Sentinel catalog: unmistakable values for the keys these routes render.
# ``lists_import.entity_lists`` flows into ``import_result_panel`` which calls
# ``str.title()`` on it, so its sentinel is chosen to survive ``.title()``.
_XX = {
    "lists_import.import_lists": "XX_IMPORT_LISTS",
    "import.csv_expired": "XX_CSV_EXPIRED",
    "lists_import.upsert_label": "XX_UPSERT",
    "lists_import.entity_lists": "Zzlists",
}


@pytest.fixture(autouse=True)
def _xx_lang():
    i18n.clear_registry()
    i18n._cached_load.cache_clear()
    i18n.register_catalog("xx", _XX)
    i18n.set_lang("xx")
    yield
    i18n.set_lang("en")
    i18n.clear_registry()
    i18n._cached_load.cache_clear()


class _CaptureApp:
    """Minimal stand-in for the FastHTML app: records the route handlers that
    ``setup_routes`` registers so a test can invoke one directly."""

    def __init__(self):
        self.handlers: dict = {}

    def get(self, path):
        def deco(fn):
            self.handlers[("GET", path)] = fn
            return fn
        return deco

    def post(self, path):
        def deco(fn):
            self.handlers[("POST", path)] = fn
            return fn
        return deco


def _routes():
    app = _CaptureApp()
    li.setup_routes(app)
    return app.handlers


class _FormReq:
    """Fake request exposing a cookies dict and an async ``form()``."""

    def __init__(self, form: dict):
        self._form = form
        self.cookies: dict = {}

    async def form(self):
        return self._form


async def _company(token):
    return {"id": "company-a"}


async def _fake_base_shell(*content, title="", **kwargs):
    return Div(Span(title), Div(*content))


@pytest.mark.asyncio
async def test_import_page_header_and_title_translate(monkeypatch):
    monkeypatch.setattr("ui.components.shell.base_shell", _fake_base_shell)
    monkeypatch.setattr(li, "_token", lambda request: "tok")
    monkeypatch.setattr("ui.config.get_token", lambda request: "tok")

    handler = _routes()[("GET", "/lists/import")]
    html = to_xml(await handler(_FormReq({})))

    # page_header(t(...)) renders the sentinel as the H1 text.
    assert "XX_IMPORT_LISTS" in html
    # page_title(...) composes "<sentinel> - Celerp" for the browser title.
    assert "XX_IMPORT_LISTS - Celerp" in html


@pytest.mark.asyncio
async def test_expired_csv_error_translates(monkeypatch):
    monkeypatch.setattr("ui.components.shell.base_shell", _fake_base_shell)
    monkeypatch.setattr(li, "_token", lambda request: "tok")
    monkeypatch.setattr("ui.config.get_token", lambda request: "tok")

    # No csv_ref in the form -> the "expired" branch renders
    # upload_form(error=t("import.csv_expired")).
    handler = _routes()[("POST", "/lists/import/mapped")]
    html = to_xml(await handler(_FormReq({})))

    assert "XX_CSV_EXPIRED" in html


@pytest.mark.asyncio
async def test_upsert_label_translates(monkeypatch, tmp_path):
    monkeypatch.setattr(li, "_token", lambda request: "tok")
    monkeypatch.setattr("ui.config.get_token", lambda request: "tok")
    monkeypatch.setattr("ui.api_client.get_company", _company)
    monkeypatch.setattr("celerp.config.settings.data_dir", tmp_path)

    # A staged CSV -> the validation panel's upsert hint interpolates
    # upsert_label=t("lists_import.upsert_label").
    handler = _routes()[("POST", "/lists/import/revalidate")]
    csv_ref = await stash_import_csv("tok", "ref_id,status\nL-1,draft\n")
    req = _FormReq({"csv_ref": csv_ref})
    html = to_xml(await handler(req))

    assert "XX_UPSERT" in html


@pytest.mark.asyncio
async def test_result_panel_entity_label_translates(monkeypatch, tmp_path):
    async def _no_rows(token, resource, number, doc_type=None):
        return []

    async def _fake_batch(token, path, records, upsert=False, fund_choices=None):
        return {"created": 1, "skipped": 0, "updated": 0, "errors": []}

    monkeypatch.setattr(li, "_token", lambda request: "tok")

    monkeypatch.setattr("ui.config.get_token", lambda request: "tok")
    monkeypatch.setattr(api_client, "batch_import", _fake_batch)
    monkeypatch.setattr(api_client, "numbered_ids", _no_rows)
    monkeypatch.setattr(api_client, "get_company", _company)
    monkeypatch.setattr("celerp.config.settings.data_dir", tmp_path)

    # entity_label=t("lists_import.entity_lists"), title-cased inside the
    # result panel's "View {label}" button.
    handler = _routes()[("POST", "/lists/import/confirm")]
    csv_ref = await stash_import_csv("tok", "ref_id,status\nL-1,draft\n")
    req = _FormReq({"csv_ref": csv_ref})
    html = to_xml(await handler(req))

    assert "Zzlists" in html


@pytest.mark.asyncio
async def test_a_mapping_with_an_error_shows_the_mapping_again_with_the_rows(monkeypatch, tmp_path):
    monkeypatch.setattr("ui.components.shell.base_shell", _fake_base_shell)
    monkeypatch.setattr("ui.config.get_token", lambda request: "tok")
    monkeypatch.setattr("ui.api_client.get_company", _company)
    monkeypatch.setattr("celerp.config.settings.data_dir", tmp_path)

    # Two columns mapped to one field: the mapping step comes back with the error, the file's
    # rows and a fresh staged copy of it, never the review.
    csv_ref = await stash_import_csv("tok", "ref_id,other\nL-ONE,L-TWO\n")
    handler = _routes()[("POST", "/lists/import/mapped")]
    html = to_xml(await handler(_FormReq({"csv_ref": csv_ref, "map__ref_id": "ref_id", "map__other": "ref_id"})))

    assert 'name="map__other"' in html and "L-TWO" in html
    assert 'name="csv_ref"' in html
    assert "fixes_json" not in html


@pytest.mark.asyncio
async def test_a_review_of_an_expired_file_offers_the_upload_again(monkeypatch):
    monkeypatch.setattr("ui.components.shell.base_shell", _fake_base_shell)
    monkeypatch.setattr("ui.config.get_token", lambda request: "tok")

    handler = _routes()[("POST", "/lists/import/revalidate")]
    html = to_xml(await handler(_FormReq({})))

    assert "XX_CSV_EXPIRED" in html


@pytest.mark.asyncio
async def test_a_review_applies_the_fixes_made_on_screen(monkeypatch, tmp_path):
    monkeypatch.setattr("ui.config.get_token", lambda request: "tok")
    monkeypatch.setattr("ui.api_client.get_company", _company)
    monkeypatch.setattr("celerp.config.settings.data_dir", tmp_path)

    csv_ref = await stash_import_csv("tok", "ref_id,status\nL-1,draft\n")
    handler = _routes()[("POST", "/lists/import/revalidate")]
    html = to_xml(await handler(_FormReq({"csv_ref": csv_ref, "fixes_json": '{"0__ref_id": "L-FIXED"}'})))

    assert "L-FIXED" in html and "L-1<" not in html
