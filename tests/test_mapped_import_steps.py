# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

"""The shared mapped import steps (ui/routes/csv_import.py::serve_mapped_import_steps), driven through one
importer that uses them (lists): a mapping error re-shows the mapping step with the error and the file kept,
an expired file on the fix step re-shows the upload form with its reason, and a fix typed on the fix step
reaches the rows that are staged for writing."""

import json

import pytest
from bs4 import BeautifulSoup
from fasthtml.common import Div, Span, to_xml

from celerp.importers.tabular import MAPPING_SKIP, validate_column_mapping
from ui.i18n import t
from ui.routes import lists_import as li
from ui.routes.csv_import import load_import_csv, stash_import_csv

_CSV = "ref_id,status\nL-1,draft\nL-2,draft\n"


class _CaptureApp:
    def __init__(self):
        self.handlers: dict = {}

    def get(self, path):
        return lambda fn: self.handlers.setdefault(("GET", path), fn)

    def post(self, path):
        return lambda fn: self.handlers.setdefault(("POST", path), fn)


class _FormReq:
    def __init__(self, form: dict):
        self._form, self.cookies = form, {}

    async def form(self):
        return self._form


async def _company(token):
    return {"id": "company-a"}


async def _shell(*content, title="", **kwargs):
    return Div(Span(title), Div(*content))


@pytest.fixture
def post(monkeypatch, tmp_path):
    monkeypatch.setattr("ui.components.shell.base_shell", _shell)
    monkeypatch.setattr("ui.config.get_token", lambda request: "tok")
    monkeypatch.setattr("ui.api_client.get_company", _company)
    monkeypatch.setattr("celerp.config.settings.data_dir", tmp_path)
    app = _CaptureApp()
    li.setup_routes(app)

    async def _post(path: str, form: dict) -> BeautifulSoup:
        return BeautifulSoup(to_xml(await app.handlers[("POST", path)](_FormReq(form))), "html.parser")
    return _post


def _staged_ref(soup: BeautifulSoup) -> str:
    return soup.find("input", attrs={"name": "csv_ref"})["value"]


@pytest.mark.asyncio
async def test_a_mapping_error_shows_the_mapping_step_again_with_the_error_and_the_file_kept(post):
    ref = await stash_import_csv("tok", _CSV)
    mapping = {"map__ref_id": MAPPING_SKIP, "map__status": "status"}
    [error] = validate_column_mapping(mapping, ["ref_id", "status"], core_fields=li._LIST_IMPORT_SPEC.cols,
                                      required_targets=li._LIST_IMPORT_SPEC.required)
    soup = await post("/lists/import/mapped", {"csv_ref": ref, **mapping})
    text = soup.get_text(" ")
    assert error in text
    assert soup.find("form", attrs={"action": "/lists/import/mapped"}) is not None
    assert soup.find("form", attrs={"action": "/lists/import/confirm"}) is None
    assert "L-1" in text
    assert await load_import_csv("tok", _staged_ref(soup)) == _CSV


@pytest.mark.asyncio
async def test_an_expired_file_on_the_fix_step_shows_the_upload_form_with_its_reason(post):
    soup = await post("/lists/import/revalidate", {"csv_ref": "gone"})
    assert t("import.csv_expired") in soup.get_text(" ")
    assert soup.find("input", attrs={"type": "file"}) is not None


@pytest.mark.asyncio
async def test_a_fix_typed_on_the_fix_step_reaches_the_staged_rows(post):
    ref = await stash_import_csv("tok", _CSV)
    soup = await post("/lists/import/revalidate", {"csv_ref": ref, "fixes_json": json.dumps({"1__status": "sent"})})
    staged = await load_import_csv("tok", _staged_ref(soup))
    assert staged.splitlines() == ["ref_id,status", "L-1,draft", "L-2,sent"]
