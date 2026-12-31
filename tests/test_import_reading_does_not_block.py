# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

"""While a large file is read, the other pages and requests of the app keep answering."""

from __future__ import annotations

import asyncio
import threading
import uuid

import pytest

from celerp.importers import tabular
from ui.routes import csv_import

_CSV = b"name,quantity\nRing,1\n"


class _Upload:
    filename = "items.csv"

    def __init__(self, content: bytes = _CSV):
        self.content = content

    async def read(self, size: int = -1) -> bytes:
        content, self.content = self.content, b""
        return content


async def _answers_while(monkeypatch, module, reader: str, work) -> None:
    """``work`` reads a file with ``module.reader``, which finishes only once something else has run."""
    real, started, other = getattr(module, reader), threading.Event(), threading.Event()
    answered = []

    def slow(*args, **kw):
        started.set()
        answered.append(other.wait(3))
        return real(*args, **kw)

    monkeypatch.setattr(module, reader, slow)

    reading = asyncio.ensure_future(work())
    while not started.is_set() and not reading.done():
        await asyncio.sleep(0.01)
    other.set()
    await reading
    assert answered and all(answered)


@pytest.mark.asyncio
async def test_an_import_page_reads_its_file_beside_other_requests(monkeypatch, tmp_path):
    monkeypatch.setattr("celerp.config.settings.data_dir", tmp_path)

    company = str(uuid.uuid4())

    async def _company(token):
        return company

    monkeypatch.setattr(csv_import, "_company_id", _company)

    async def work():
        rows, ref, err = await csv_import.stage_tabular_upload("tok", {"csv_file": _Upload()})
        assert (rows, bool(ref), err) == ([{"name": "Ring", "quantity": "1"}], True, None)

    await _answers_while(monkeypatch, tabular, "read_table_at_header", work)


@pytest.mark.asyncio
async def test_a_plain_upload_and_a_fair_value_file_are_read_beside_other_requests(monkeypatch):
    from celerp_fixed_assets.ui_routes import _fair_value_lines

    async def upload():
        assert (await csv_import.read_tabular_upload({"csv_file": _Upload()}))[1] is None

    async def fair_values():
        assert await _fair_value_lines({"csv_file": _Upload(b"asset,value\nFA-1,10\n")}) == ([("FA-1", "10", "")], None)

    for work in (upload, fair_values):
        with monkeypatch.context() as m:
            await _answers_while(m, tabular, "read_table_at_header", work)


@pytest.mark.asyncio
async def test_a_file_the_assistant_imports_is_read_beside_other_requests(monkeypatch, client, auth):
    monkeypatch.setattr("celerp.ai.files.load_file", lambda *a: (_CSV, {"filename": "items.csv"}))

    async def work():
        answer = await client.post("/items/import/preview", headers=auth["headers"], json={"file_id": "ai_up_" + "f" * 32})
        assert answer.status_code == 200, answer.text

    await _answers_while(monkeypatch, tabular, "read_table_at_header", work)
