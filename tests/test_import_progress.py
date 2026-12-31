# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

"""A long import goes on in the background while its page shows how far it is.

An import that takes longer than a moment answers with a progress bar and an address the
person can leave and come back to. A second press joins the running import, only the person
who started it sees it, and an import cut off half way says how far it got.
"""

from __future__ import annotations

import asyncio
import re
import time
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, patch

import httpx
from httpx import ASGITransport, AsyncClient

from celerp.services import import_stage
from test_helpers import make_test_token
from test_import_stage_invariants import _COMPANY_A, _COMPANY_B, _get, _patched_api, _post, stage_dir  # noqa: F401

_CONFIRM = "/crm/import/contacts/confirm"
_ROWS = 1200


def _csv(rows: int = _ROWS) -> str:
    return "name,email\n" + "".join(f"Buyer {n},b{n}@example.com\n" for n in range(rows))


class _Api:
    """Stands in for the API: every group waits for ``gate`` unless it is among the ``free`` first ones."""

    def __init__(self, free: int = 1):
        self.gate, self.free, self.tokens = asyncio.Event(), free, []

    async def post(self, token, path, payload):
        self.tokens.append(token)
        if len(self.tokens) > self.free:
            await self.gate.wait()
        return {"created": len(payload["records"]), "skipped": 0, "errors": []}


@asynccontextmanager
async def _started(api: _Api, *, rows: int = _ROWS, show_after: float = 0.1, company: str = _COMPANY_A):
    """A signed-in browser and a staged contacts file, with the API replaced by ``api``."""
    from ui.app import app
    ref = import_stage.write_stage(_COMPANY_A, _csv(rows))
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    with _patched_api(company), patch("ui.api_client._post_import", api.post), \
            patch("ui.routes.import_progress.SHOW_AFTER", show_after):
        async with AsyncClient(transport=transport, base_url="http://ui") as c:
            c.cookies.update({"celerp_token": make_test_token(role="owner")})
            try:
                yield c, ref
            finally:
                api.gate.set()
                await _settle()


async def _settle():
    from ui import import_runs
    for _ in range(200):
        if not import_runs.runs:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("an import is still running")


async def test_a_long_import_shows_its_progress_and_then_its_result(stage_dir):
    api = _Api()
    async with _started(api) as (c, ref):
        r = await c.post(_CONFIRM, data={"csv_ref": ref})
        assert r.status_code == 200, r.text
        assert 'role="progressbar"' in r.text and "500 of 1,200" in r.text
        assert r.headers["HX-Push-Url"] == f"/import/progress/{ref}"
        # Another page answers while the import is going on, and so does the bar's own address.
        page = await c.get(f"/import/progress/{ref}")
        assert page.status_code == 200 and "<title>" in page.text and "500 of 1,200" in page.text
        api.gate.set()
        await _settle()
        done = await c.get(f"/import/progress/{ref}/bar")
        assert done.headers["HX-Retarget"] == "#import-preview"
        assert re.search(r'import-card-value">1200<', done.text), done.text
        again = await c.get(f"/import/progress/{ref}")
        assert re.search(r'import-card-value">1200<', again.text), "the result is there after a reload"
        assert import_stage.read_stage(_COMPANY_A, ref) is None, "the rows are not kept after a clean import"
        late = await c.post(_CONFIRM, data={"csv_ref": ref})
        assert re.search(r'import-card-value">1200<', late.text), "a late press shows the result, not expired"
    assert len(api.tokens) == 3


async def test_a_second_press_joins_the_running_import(stage_dir):
    api = _Api()
    async with _started(api) as (c, ref):
        await c.post(_CONFIRM, data={"csv_ref": ref})
        second = await c.post(_CONFIRM, data={"csv_ref": ref})
        assert "500 of 1,200" in second.text
        api.gate.set()
        await _settle()
    assert len(api.tokens) == 3, "the file was sent once"


async def test_a_short_import_answers_its_result_and_keeps_nothing(stage_dir):
    async with _started(_Api(free=9), rows=3, show_after=5) as (c, ref):
        r = await c.post(_CONFIRM, data={"csv_ref": ref})
        assert "progressbar" not in r.text and "HX-Push-Url" not in r.headers
        assert re.search(r'import-card-value">3<', r.text)
        assert not list(stage_dir.glob(f"{ref}*"))


async def test_only_the_person_who_started_it_sees_an_import(stage_dir):
    api = _Api()
    async with _started(api) as (c, ref):
        await c.post(_CONFIRM, data={"csv_ref": ref})
        with patch("ui.api_client.get_company", AsyncMock(return_value={"id": _COMPANY_B, "settings": {}})):
            assert (await c.get(f"/import/progress/{ref}")).status_code == 404
            assert "500 of" not in (await c.post(_CONFIRM, data={"csv_ref": ref})).text
        c.cookies.clear()
        c.cookies.update({"celerp_token": make_test_token(user_id="00000000-0000-0000-0000-0000000000ff")})
        assert (await c.get(f"/import/progress/{ref}")).status_code == 404
        assert "500 of" not in (await c.post(_CONFIRM, data={"csv_ref": ref})).text
    assert len(api.tokens) == 3


async def test_an_import_cut_off_half_way_says_how_far_it_got(stage_dir):
    from ui import import_runs
    api = _Api()
    async with _started(api) as (c, ref):
        await c.post(_CONFIRM, data={"csv_ref": ref})
        run = import_runs.runs[ref]
        run.task.cancel()  # Celerp closes
        await _settle()
        r = await c.get(f"/import/progress/{ref}")
        assert "500 of 1,200" in r.text and "not added twice" in r.text
        assert "progressbar" not in r.text
        assert import_stage.read_stage(_COMPANY_A, ref), "the file is still there to import again"


async def test_a_file_sent_whole_that_is_cut_off_does_not_say_what_was_saved(stage_dir):
    """Its records are saved in one step, so Celerp cannot know from here whether they are in."""
    from ui import import_runs
    api = _Api(free=0)
    async with _started(api, rows=20) as (c, ref):
        shown = await c.post(_CONFIRM, data={"csv_ref": ref})
        assert "20 records" in shown.text and "0 of 20" not in shown.text
        import_runs.runs[ref].task.cancel()
        await _settle()
        r = await c.get(f"/import/progress/{ref}")
        assert "may already have been added" in r.text and "before any records were saved" not in r.text


async def test_the_sign_in_is_renewed_during_a_long_import(stage_dir):
    from ui import api_client, import_runs
    run = import_runs.ImportRun(ref="imp_" + "0" * 32, company_id=_COMPANY_A, user="u", page={},
                                first_token="old", token="old", refresh_token="r1")
    renew = AsyncMock(return_value=("new", "r2"))
    with patch("ui.api_client.refresh_access_token", renew), \
            patch("ui.config.token_needs_refresh", lambda token: token == "old"):
        assert await import_runs.live_token("old") == "old", "outside an import nothing is renewed"
        reset = import_runs.current.set(run)
        try:
            async with api_client._bulk_api_client("old") as c:
                assert c.headers["Authorization"] == "Bearer new"
            async with api_client._api_client("old") as c:
                assert c.headers["Authorization"] == "Bearer new"
        finally:
            import_runs.current.reset(reset)
    renew.assert_awaited_once_with("r1")


async def test_a_sign_in_that_ends_half_way_reports_what_was_added(stage_dir):
    from ui import api_client
    calls = []

    async def post(token, path, payload):
        calls.append(path)
        if len(calls) == 2:
            raise api_client.APIError(401, "Signed out")
        return {"created": len(payload["records"]), "skipped": 0, "errors": []}

    with patch("ui.api_client._post_import", post), patch("ui.api_client.signed_out", lambda e: e.status == 401):
        result = await api_client.batch_import("t", "/crm/contacts/import/batch", [{"n": n} for n in range(_ROWS)])
    assert result["created"] == 500 and len(calls) == 2
    assert "700 of the 1200" in result["errors"][0]


async def _subscriptions_import(rows: int = 5):
    """Press Import on a subscriptions file of ``rows`` rows."""
    text = "name,doc_type,frequency,start_date\n" + "".join(
        f"Plan {n},subscription_invoice,monthly,2026-01-0{n + 1}\n" for n in range(rows))
    ref = import_stage.write_stage(_COMPANY_A, text)
    return ref, await _post("/subscriptions/import/confirm", data={"csv_ref": ref})


async def test_a_long_subscriptions_import_counts_its_records(stage_dir):
    gate, sent = asyncio.Event(), []

    async def create(token, record):
        sent.append(record)
        if len(sent) == 3:
            await gate.wait()
        return {"id": f"doc:{len(sent)}"}

    with _patched_api(create_doc=create, list_contacts=AsyncMock(return_value={"items": [], "total": 0})), \
            patch("ui.routes.import_progress.SHOW_AFTER", 0.2):
        try:
            ref, r = await _subscriptions_import()
            assert 'role="progressbar"' in r.text and "2 of 5" in r.text, r.text
            assert r.headers["HX-Push-Url"] == f"/import/progress/{ref}"
        finally:
            gate.set()
            await _settle()
        done = await _get(f"/import/progress/{ref}")
    assert re.search(r'import-card-value">5<', done.text), done.text
    assert len(sent) == 5


async def test_a_sign_in_that_ends_in_a_subscriptions_import_reports_what_was_added(stage_dir):
    from ui import api_client
    sent = []

    async def create(token, record):
        sent.append(record)
        if len(sent) == 3:
            raise api_client.APIError(401, "Signed out")
        return {"id": f"doc:{len(sent)}"}

    with _patched_api(create_doc=create, list_contacts=AsyncMock(return_value={"items": [], "total": 0})), \
            patch("ui.api_client.signed_out", lambda e: e.status == 401):
        ref, r = await _subscriptions_import()
    assert re.search(r'import-card-value">2<', r.text), r.text
    assert "3 of the 5" in r.text and len(sent) == 3
    assert import_stage.read_stage(_COMPANY_A, ref), "the file is still there to import again"


async def test_deleting_the_company_removes_a_finished_imports_result(stage_dir):
    api = _Api()
    async with _started(api) as (c, ref):
        await c.post(_CONFIRM, data={"csv_ref": ref})
        api.gate.set()
        await _settle()
        assert list(stage_dir.glob(f"{ref}*"))
        import_stage.delete_company_stages(_COMPANY_A)
        assert not list(stage_dir.glob(f"{ref}*"))


def test_the_time_left_is_only_given_once_it_is_measured():
    from ui.components.import_progress import time_left
    now = time.time()
    assert time_left({"done": 0, "total": 100, "phase_started": now - 60}) == ""
    assert time_left({"done": 50, "total": 100, "phase_started": now - 1}) == ""
    assert "minute" in time_left({"done": 90, "total": 100, "phase_started": now - 60})
    assert "3 minutes" in time_left({"done": 50, "total": 100, "phase_started": now - 150})


async def test_a_long_item_import_counts_its_prepared_records(stage_dir):
    """Items are saved together, so a cut-off item import never claims that nothing was saved."""
    from ui import import_runs
    gate, asked = asyncio.Event(), []

    async def answer(request):
        if request.method == "GET":
            asked.append(request.url.params["idempotency_key"])
            return httpx.Response(200, json={"phase": "preparing", "done": 1000, "total": 4000})
        await gate.wait()
        return httpx.Response(200, json={"created": 4000, "skipped": 0, "updated": 0, "errors": []})

    def client(*_args, **_kwargs):
        return AsyncClient(transport=httpx.MockTransport(answer), base_url="http://api")

    real_sleep = asyncio.sleep
    async with _started(_Api()) as (c, _ref):
        with patch("ui.api_client._bulk_api_client", client), patch("ui.api_client._api_client", client), \
                patch("ui.api_client.asyncio.sleep", lambda _s: real_sleep(0.01)):
            ref = import_stage.write_stage(_COMPANY_A, "sku,name,sell_by\nS1,Widget,piece\n")
            shown = await c.post("/inventory/import/confirm", data={"csv_ref": ref, "preview_hash": "h"})
            assert f"/import/progress/{ref}/bar" in shown.text
            await real_sleep(0.1)
            bar = await c.get(f"/import/progress/{ref}/bar")
            assert "Preparing records: 1,000 of 4,000" in bar.text and asked[0]
            import_runs.runs[ref].task.cancel()
            await _settle()
            ended = await c.get(f"/import/progress/{ref}")
            assert "may already have been added" in ended.text
            gate.set()


async def test_the_api_counts_the_prepared_rows_of_a_running_item_import(client, auth, monkeypatch):
    from celerp_inventory import services
    from celerp.services import lot_origin
    write, seen, record, booked = services.write_import_batch, [], lot_origin._record, []

    async def counted(*args, **kwargs):
        seen.append(dict(services.import_progress))
        return await write(*args, **kwargs)

    async def counted_lot(*args, **kwargs):
        booked.append(dict(services.import_progress))
        return await record(*args, **kwargs)

    monkeypatch.setattr(lot_origin, "_record", counted_lot)
    monkeypatch.setattr(services, "IMPORT_CHUNK", 2)
    monkeypatch.setattr(services, "write_import_batch", counted)
    made = await client.post("/companies/me/locations", headers=auth["headers"],
                             json={"name": "Shelf", "type": "warehouse"})
    assert made.status_code == 200, made.text
    r = await client.post("/items/import/rows", headers=auth["headers"], json={
        "rows": [{"sku": f"P{n}", "name": f"Part {n}", "sell_by": "piece", "quantity": "1", "location_name": "Shelf"}
                 for n in range(5)], "upsert": False, "idempotency_key": "op-1"})
    assert r.status_code == 200 and r.json()["created"] == 5, r.text
    key = (str(auth["company_id"]), "op-1")
    assert seen == [{key: ("preparing", n, 5)} for n in (0, 2, 4)]
    assert booked == [{key: ("booking", n, 5)} for n in range(5)]
    url, params = "/items/import/rows/progress", {"idempotency_key": "op-1"}
    assert (await client.get(url, headers=auth["headers"], params=params)).json() == {}
    services.import_progress[key] = ("booking", 2, 5)
    try:
        assert (await client.get(url, headers=auth["headers"], params=params)).json() == {
            "phase": "booking", "done": 2, "total": 5}
    finally:
        services.import_progress.clear()


def _stop(ref: str) -> str:
    return f"/import/progress/{ref}/stop"


async def test_stop_ends_an_import_after_the_records_being_saved(stage_dir):
    api = _Api()
    async with _started(api) as (c, ref):
        shown = await c.post(_CONFIRM, data={"csv_ref": ref})
        assert f'hx-post="{_stop(ref)}"' in shown.text
        pressed = await c.post(_stop(ref))
        assert "Stopping the import" in pressed.text
        page = await c.get(f"/import/progress/{ref}")
        assert "Stopping the import" in page.text and _stop(ref) not in page.text, "a reload still says so"
        api.gate.set()
        await _settle()
        ended = await c.get(f"/import/progress/{ref}")
        assert "You stopped the import. 1,000 of 1,200 records" in ended.text
        assert re.search(r'import-card-value">1000<', ended.text), ended.text
        assert import_stage.read_stage(_COMPANY_A, ref) is not None, "the file is kept for another try"
    assert len(api.tokens) == 2, "the last group was not sent"


async def test_only_the_person_who_started_an_import_can_stop_it(stage_dir):
    from ui import import_runs
    api = _Api()
    async with _started(api) as (c, ref):
        await c.post(_CONFIRM, data={"csv_ref": ref})
        c.cookies.clear()
        c.cookies.update({"celerp_token": make_test_token(user_id="00000000-0000-0000-0000-0000000000ff")})
        await c.post(_stop(ref))
        assert not import_runs.runs[ref].stopping


async def test_stop_says_when_the_records_are_saved_in_one_step(stage_dir):
    from ui import import_runs
    async with _started(_Api(free=0), rows=20) as (c, ref):
        await c.post(_CONFIRM, data={"csv_ref": ref})
        pressed = await c.post(_stop(ref))
        assert "can no longer be stopped" in pressed.text
        assert not import_runs.runs[ref].stopping


async def test_stop_while_numbers_are_checked_saves_nothing(stage_dir):
    from ui import import_runs
    from ui.routes.csv_import import import_numbered
    sent = AsyncMock()
    run = import_runs.ImportRun(ref="r", company_id=_COMPANY_A, user="u", page={}, first_token="", token="",
                                refresh_token="", stopping=True)
    held = import_runs.current.set(run)
    try:
        with patch("ui.api_client.numbered_ids", AsyncMock(return_value=[])), patch("ui.api_client._post_import", sent):
            result = await import_numbered("t", "docs", [{"data": {"ref_id": "A1"}}], "ref_id", "doc", upsert=False)
    finally:
        import_runs.current.reset(held)
    assert "before any records were saved" in result["uncertain"] and result["created"] == 0
    sent.assert_not_awaited()


async def test_stop_ends_a_subscriptions_import_and_counts_what_was_added(stage_dir):
    from ui import import_runs
    gate, sent = asyncio.Event(), []

    async def create(token, record):
        sent.append(record)
        if len(sent) == 3:
            await gate.wait()
        return {"id": f"doc:{len(sent)}"}

    with _patched_api(create_doc=create, list_contacts=AsyncMock(return_value={"items": [], "total": 0})), \
            patch("ui.routes.import_progress.SHOW_AFTER", 0.2):
        try:
            ref, _shown = await _subscriptions_import()
            await _post(_stop(ref))
            assert import_runs.runs[ref].stopping
        finally:
            gate.set()
            await _settle()
        done = await _get(f"/import/progress/{ref}")
    assert "You stopped the import. 3 of 5 records" in done.text and len(sent) == 3


async def test_a_running_import_is_shown_on_its_own_upload_page(stage_dir):
    async with _started(_Api()) as (c, ref):
        await c.post(_CONFIRM, data={"csv_ref": ref})
        link = f'href="/import/progress/{ref}"'
        assert link in (await c.get("/crm/import/contacts")).text
        for other in ("/docs/import", "/inventory/import", "/accounting/import/chart"):
            page = await c.get(other)
            assert page.status_code == 200 and link not in page.text, other


async def test_stop_reaches_the_api_for_an_item_import(stage_dir):
    gate, stopped = asyncio.Event(), []

    async def answer(request):
        if request.url.path.endswith("/stop"):
            stopped.append(request.url.params["idempotency_key"])
            gate.set()
            return httpx.Response(200, json={"stopping": True})
        if request.method == "GET":
            return httpx.Response(200, json={"phase": "preparing", "done": 1000, "total": 4000})
        await gate.wait()
        return httpx.Response(409, json={"detail": {
            "code": "import_stopped", "message": "You stopped the import before any records were saved.",
            "message_key": "import.stopped_early", "params": {}}})

    def client(*_args, **_kwargs):
        return AsyncClient(transport=httpx.MockTransport(answer), base_url="http://api")

    real_sleep = asyncio.sleep
    async with _started(_Api()) as (c, _ref):
        with patch("ui.api_client._bulk_api_client", client), patch("ui.api_client._api_client", client), \
                patch("ui.api_client.asyncio.sleep", lambda _s: real_sleep(0.01)):
            ref = import_stage.write_stage(_COMPANY_A, "sku,name,sell_by\nS1,Widget,piece\n")
            await c.post("/inventory/import/confirm", data={"csv_ref": ref, "preview_hash": "h"})
            await c.post(_stop(ref))
            await _settle()
            ended = await c.get(f"/import/progress/{ref}")
    assert stopped and "You stopped the import before any records were saved." in ended.text


async def test_a_stopped_item_import_saves_nothing(client, auth, monkeypatch):
    from celerp_inventory import services
    write, written = services.write_import_batch, []
    stop, params = "/items/import/rows/stop", {"idempotency_key": "op-stop"}

    async def stopped(*args, **kwargs):
        written.append(1)
        assert (await client.post(stop, headers=auth["headers"], params=params)).json() == {"stopping": True}
        return await write(*args, **kwargs)

    monkeypatch.setattr(services, "IMPORT_CHUNK", 2)
    monkeypatch.setattr(services, "write_import_batch", stopped)
    made = await client.post("/companies/me/locations", headers=auth["headers"],
                             json={"name": "Shelf", "type": "warehouse"})
    assert made.status_code == 200, made.text
    body = {"rows": [{"sku": f"Q{n}", "name": f"Part {n}", "sell_by": "piece", "location_name": "Shelf"}
                     for n in range(5)],
            "upsert": False, "idempotency_key": "op-stop"}
    r = await client.post("/items/import/rows", headers=auth["headers"], json=body)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "import_stopped", r.text
    assert len(written) == 1 and not services.import_progress and not services.import_stops
    assert (await client.get("/items", headers=auth["headers"])).json()["total"] == 0
    # With nothing running there is nothing to stop, and the same import goes in afterwards.
    assert (await client.post(stop, headers=auth["headers"], params=params)).json() == {"stopping": False}
    monkeypatch.setattr(services, "write_import_batch", write)
    again = await client.post("/items/import/rows", headers=auth["headers"], json=body)
    assert again.status_code == 200 and again.json()["created"] == 5, again.text
