# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

"""A file of more than 500 records is imported whole: it is sent in groups the API takes, the
counts and refused rows are added up, and when a group does not go in the result says how many
are missing and the same file can be imported again without adding anything twice."""

from __future__ import annotations

from contextlib import asynccontextmanager
from html import escape
from unittest.mock import AsyncMock

import pytest
from fasthtml.common import to_xml

from celerp.services import import_stage
from test_import_stage_invariants import _ALL, _IMPORTERS, _confirm
from ui import api_client as api
from ui.i18n import refusal_text, t
from ui.routes.csv_import import import_numbered, import_result_panel


class _Wire:
    """The test API behind the UI's client; ``fail`` maps the number of a post (from 1) to the
    APIError it ends in."""

    def __init__(self, client, headers):
        self.client, self.headers, self.sizes, self.fail = client, headers, [], {}

    async def get(self, path, **kw):
        return await self.client.get(path, headers=self.headers, **kw)

    async def post(self, path, **kw):
        self.sizes.append(len(kw["json"]["records"]))
        if error := self.fail.get(len(self.sizes)):
            raise error
        return await self.client.post(path, headers=self.headers, **kw)


@pytest.fixture
def wire(client, auth, monkeypatch):
    wired = _Wire(client, auth["headers"])

    @asynccontextmanager
    async def _client(token, timeout=None):
        yield wired

    monkeypatch.setattr(api, "_bulk_api_client", _client)
    monkeypatch.setattr(api, "_api_client", _client)
    return wired


def _contacts(n):
    return [{"entity_id": f"contact:big-{i}", "event_type": "crm.contact.created", "source": "csv_import",
             "data": {"name": f"Customer {i}", "email": f"c{i}@example.test"},
             "idempotency_key": f"csv:contact:c{i}@example.test"} for i in range(n)]


def _settings(n, **data):
    return [{"entity_id": f"s{i}", "event_type": "sys.setting", "source": "csv_import",
             "data": {"name": f"Name {i}", **data}, "idempotency_key": f"s:{i}"} for i in range(n)]


def _numbered(kind, field, n, **data):
    return [{"event_type": f"{kind}.created", "source": "csv_import", "data": {field: f"N-{i}", "status": "draft", **data},
             "idempotency_key": f"csv:{kind}:n-{i}"} for i in range(n)]


@pytest.mark.asyncio
@pytest.mark.parametrize("path,records", [
    ("/crm/contacts/import/batch", _contacts(501)),
    ("/companies/me/locations/import/batch", [{"name": f"Shelf {i}", "type": "warehouse"} for i in range(501)]),
    ("/companies/me/taxes/import/batch", _settings(501, rate="7")),
    ("/companies/me/payment-terms/import/batch", _settings(501, days="30")),
])
async def test_501_records_go_in_and_a_second_import_adds_nothing(wire, path, records):
    result = await api.batch_import("tok", path, records)
    assert (result["created"], result["errors"]) == (501, [])
    assert wire.sizes == [500, 1]
    again = await api.batch_import("tok", path, records)
    assert (again["created"], again["skipped"], again["errors"]) == (0, 501, [])


@pytest.mark.asyncio
@pytest.mark.parametrize("resource,kind,field,data", [
    ("docs", "doc", "doc_number", {"doc_type": "invoice", "contact_name": "Buyer", "total": 10}),
    ("lists", "list", "ref_id", {"total": 10}),
])
async def test_documents_and_lists_finish_on_a_second_import(wire, monkeypatch, resource, kind, field, data):
    monkeypatch.setattr(api, "IMPORT_GROUP", 2)
    wire.fail = {2: api.APIError(504, "Too slow.")}
    first = await import_numbered("tok", resource, _numbered(kind, field, 5, **data), field, kind, upsert=False)
    assert first["created"] == 2 and wire.sizes == [2, 2]
    assert first["errors"] == [t("import.group_uncertain", n=3, total=5, reason="Too slow.")]
    again = await import_numbered("tok", resource, _numbered(kind, field, 5, **data), field, kind, upsert=False)
    assert (again["created"], again["skipped"], again["errors"]) == (3, 2, [])


@pytest.mark.asyncio
async def test_a_refused_group_does_not_stop_the_ones_after_it(wire, monkeypatch):
    monkeypatch.setattr(api, "IMPORT_GROUP", 2)
    wire.fail = {2: api.APIError(422, "Not these."), 3: api.APIError(422, "Not these.")}
    result = await api.batch_import("tok", "/crm/contacts/import/batch", _contacts(7))
    assert result["created"] == 3
    assert result["errors"] == [t("import.group_refused", n=4, total=7, reason="Not these.")]


@pytest.mark.asyncio
async def test_an_ended_sign_in_goes_to_the_sign_in_page(wire, monkeypatch):
    monkeypatch.setattr(api, "IMPORT_GROUP", 2)
    wire.fail = {2: api.APIError(401, "Signed out")}
    with pytest.raises(api.APIError):
        await api.batch_import("tok", "/crm/contacts/import/batch", _contacts(3))


@pytest.mark.asyncio
async def test_a_refused_row_keeps_its_row_number_in_the_file(wire, monkeypatch):
    monkeypatch.setattr(api, "IMPORT_GROUP", 2)
    rows = [{"name": "A"}, {"name": "B"}, {"name": "C"}, {"name": ""}]
    result = await api.batch_import("tok", "/companies/me/locations/import/batch", rows)
    assert result["created"] == 3
    assert [refusal_text(e) for e in result["errors"]] == [f"{t('import.row_n', n=4)}: {t('settings.name_required')}"]


@pytest.mark.asyncio
async def test_each_group_carries_the_funds_of_its_own_records(monkeypatch):
    sent = []

    async def _post(token, path, payload):
        sent.append(payload.get("fund_choices"))
        return {"created": 1, "skipped": 0, "errors": []}

    monkeypatch.setattr(api, "IMPORT_GROUP", 1)
    monkeypatch.setattr(api, "_post_import", _post)
    await api.batch_import("tok", "/docs/import/batch", [{"entity_id": "doc:a"}, {"entity_id": "doc:b"}, {"entity_id": "doc:c"}],
                           fund_choices={"records": {"doc:a": "f1"}, "lines": {"doc:b:2": "f2"}})
    assert sent == [{"records": {"doc:a": "f1"}, "lines": {}}, {"records": {}, "lines": {"doc:b:2": "f2"}}, None]


@pytest.mark.asyncio
async def test_a_chart_file_is_sent_whole(wire):
    """An account's parent can be anywhere in the file, so the chart is never split."""
    child = {"code": "9100", "name": "Child", "account_type": "expense", "parent_code": "9999"}
    rest = [{"code": f"8{i:03d}", "name": f"Account {i}", "account_type": "expense"} for i in range(500)]
    parent = {"code": "9999", "name": "Parent", "account_type": "expense"}
    for step in ("preview", "batch"):
        result = await api.batch_import("tok", f"/accounting/accounts/import/{step}", [child, *rest, parent])
        assert (result["created"], result["errors"]) == (502, [])
    assert wire.sizes == [502, 502]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/crm/contacts/import/batch", "/docs/import/batch", "/lists/import/batch",
                                  "/accounting/import/batch", "/manufacturing/import/batch", "/companies/import/batch"])
async def test_every_refused_record_is_reported(wire, path):
    records = [{"entity_id": f"x:{i}", "event_type": "sys.nope", "source": "csv_import", "data": {},
                "idempotency_key": f"x:{i}"} for i in range(12)]
    result = await api.batch_import("tok", path, records)
    assert (result["created"], len(result["errors"])) == (0, 12), result


def test_the_result_page_lists_every_refused_row():
    page = to_xml(import_result_panel(created=0, skipped=0, errors=[f"Row {i} refused" for i in range(1, 201)],
                                      entity_label="contacts", back_href="/", import_more_href="/"))
    assert "Row 1 refused" in page and "Row 200 refused" in page


@pytest.mark.asyncio
@pytest.mark.parametrize("name", _ALL)
async def test_a_time_out_never_reads_as_nothing_created(name, tmp_path, monkeypatch):
    monkeypatch.setattr("celerp.config.settings.data_dir", tmp_path)
    spec = {**_IMPORTERS[name]}
    if spec["writer"] == "batch_import":
        spec["writer"] = "_post_import"
        monkeypatch.setitem(_IMPORTERS, name, spec)
    ref, done = await _confirm(name, AsyncMock(side_effect=api.APIError(504, "Too slow.")))
    assert escape(t("import.group_uncertain", n=1, total=1, reason="Too slow.")) in done.text
    assert "import-card-value" not in done.text
    assert import_stage.stage_paths(ref)[0].exists(), "the file is kept to import again"


@pytest.mark.asyncio
async def test_a_preview_that_times_out_does_not_say_records_may_have_been_added(wire):
    wire.fail = {1: api.APIError(504, "Too slow.")}
    with pytest.raises(api.APIError):
        await api.batch_import("tok", "/accounting/accounts/import/preview", [{"code": "1"}])


@pytest.mark.asyncio
async def test_subscriptions_imported_again_after_a_time_out_are_not_added_twice(client, auth, monkeypatch, tmp_path):
    monkeypatch.setattr("celerp.config.settings.data_dir", tmp_path)

    async def create(token, payload):
        r = await client.post("/docs", headers=auth["headers"], json=payload)
        assert r.status_code == 200, r.text
        return r.json()

    for _ in range(2):
        await _confirm("subscriptions", create)
    docs = (await client.get("/docs?doc_type=subscription_invoice", headers=auth["headers"])).json()["items"]
    assert len(docs) == 1
