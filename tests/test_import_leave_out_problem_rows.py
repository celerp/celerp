# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

"""One bad row never holds back the others: the item review imports the rows without problems in
one step, leaves the others out and names them, and keeps every row left out through a recheck."""

from __future__ import annotations

import re

import pytest
from httpx import ASGITransport, AsyncClient
from starlette.datastructures import FormData

import celerp.main
import ui.config
from celerp.services import import_stage
from ui import api_client as api
from ui.app import app as ui_app
from ui.i18n import t
from ui.routes.csv_import import plan_review_panel, reviewed_exclusions


@pytest.fixture
async def pages(client, auth, monkeypatch, tmp_path):
    monkeypatch.setattr("celerp.config.settings.data_dir", tmp_path)
    monkeypatch.setattr(ui.config, "API_BASE", "http://api")
    for name in ("_get_bulk_transport", "_get_transport"):
        monkeypatch.setattr(api, name, lambda: ASGITransport(app=celerp.main.app))
    async with AsyncClient(transport=ASGITransport(app=ui_app), base_url="http://ui") as c:
        c.cookies.update({"celerp_token": auth["headers"]["Authorization"].split()[1]})
        yield c


def _button(html: str) -> dict:
    tag = re.search(r'<button[^>]*name="exclude_blocked"[^>]*>', html)
    return dict(re.findall(r'([\w-]+)="([^"]*)"', tag.group(0))) if tag else {}


@pytest.mark.asyncio
async def test_the_good_rows_go_in_and_the_others_are_named(pages, client, auth):
    company = (await client.get("/companies/me", headers=auth["headers"])).json()["id"]
    bad = 1100  # more rows than a form may have fields
    text = "name,sell_by,quantity,location_name\nGood one,piece,1,Shop\n" + "Bad,piece,many,Shop\n" * bad + "Good two,piece,2,Shop\n"
    ref = import_stage.write_stage(company, text)
    review = await pages.post("/inventory/import/review", data={"csv_ref": ref})
    assert t("import.leave_out_and_import", ok=2, bad=bad) in review.text
    revision = re.search(r'name="revision" value="(\d+)"', review.text).group(1)
    done = await pages.post(_button(review.text)["hx-post"], data={
        "csv_ref": ref, "revision": revision, "exclude_blocked": _button(review.text)["value"]})
    assert t("import.left_out_many", n=bad, rows=", ".join(map(str, range(2, bad + 2)))) in done.text
    items = (await client.get("/items", headers=auth["headers"])).json()["items"]
    assert sorted(i["name"] for i in items) == ["Good one", "Good two"]


@pytest.mark.asyncio
async def test_a_review_changed_in_another_tab_is_shown_again_not_imported(pages, client, auth):
    company = (await client.get("/companies/me", headers=auth["headers"])).json()["id"]
    ref = import_stage.write_stage(company, "name,sell_by,quantity\nGood,piece,1\nBad,piece,many\n")
    again = await pages.post("/inventory/import/confirm", data={"csv_ref": ref, "revision": "99", "exclude_blocked": "2"})
    assert t("inventory.import_draft_changed") in again.text
    assert (await client.get("/items", headers=auth["headers"])).json()["items"] == []


def test_a_row_left_out_beyond_those_shown_stays_left_out():
    form = FormData([("shown_rows", "1,2,3"), ("exclude", "2")])
    assert reviewed_exclusions(form, [3, 900]) == [2, 900]


def _panel(errors, exclude=(), n=3):
    from fasthtml.common import to_xml

    return to_xml(plan_review_panel(
        rows=[{"name": f"R{i}"} for i in range(n)], cols=["name"], col_labels={"name": "Name"}, csv_ref="r", revision=1,
        plan={"errors": errors, "decisions": {"exclude": list(exclude)}}, review_action="/r", confirm_action="/c",
        error_report_action="/e", cancel_action="/x", upload_href="/u"))


def test_the_choice_is_offered_only_when_it_would_import_something():
    row = {"row": 1, "field": "name", "message": "bad"}
    assert _button(_panel([row]))
    assert not _button(_panel([row], n=1))
    assert not _button(_panel([row, {"row": 0, "field": "", "message": "the whole file"}]))
    assert not _button(_panel([]))


def test_a_row_left_out_is_always_on_the_review():
    assert re.search(r'name="exclude" value="60"[^>]*checked', _panel([], exclude=[60], n=80))
