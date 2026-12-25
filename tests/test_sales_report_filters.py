# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1

"""The sales and purchases reports keep every filter the user set.

Changing the grouping, sorting a column or picking a date preset keeps the dates, the
grouping, the period and the sort chosen before; grouping by period offers daily, weekly and
monthly and the report uses the one picked; a document is in a date range by the day it was
issued.
"""
from __future__ import annotations

import json
import uuid
from unittest.mock import patch
from urllib.parse import parse_qsl, urlsplit

import pytest
from bs4 import BeautifulSoup

import ui.api_client as api
from test_cost_restatement import _item, _state
from test_list_old_rule_total_ui import _browser, _token

pytestmark = pytest.mark.asyncio

FROM, TO = "2026-01-01", "2026-01-31"
DATES = {"from": FROM, "to": TO}


def _soup(r) -> BeautifulSoup:
    assert r.status_code == 200, r.text[:300]
    return BeautifulSoup(r.text, "html.parser")


def _values(el) -> dict[str, str]:
    """The named values a form element, or every one inside a container, would send."""
    fields = [el] if el.name in ("input", "select") else el.find_all(["input", "select"])
    out = {}
    for f in fields:
        if not f.get("name"):
            continue
        if f.name == "select":
            chosen = f.find("option", selected=True) or f.find("option")
            out[f["name"]] = chosen.get("value", "") if chosen else ""
        else:
            out[f["name"]] = f.get("value", "")
    return out


def _sent_by(soup: BeautifulSoup, control) -> dict[str, str]:
    """What an htmx control sends when it fires: its URL's query, hx-vals and hx-include."""
    sent = dict(parse_qsl(urlsplit(control.get("hx-get", "")).query))
    for selector in (s.strip() for s in control.get("hx-include", "this").split(",") if s.strip()):
        if selector == "this":
            sent.update(_values(control))
        elif selector.startswith("closest "):
            sent.update(_values(control.find_parent(selector.removeprefix("closest ").strip())))
        else:
            for el in soup.select(selector):
                sent.update(_values(el))
    if control.get("hx-vals"):
        sent.update(json.loads(control["hx-vals"]))
    return sent


_DOC_TYPE = {"sales": "invoice", "purchases": "purchase_order"}
_BY_PARTY = {"sales": "customer", "purchases": "supplier"}


async def _dated_invoice(client, session, auth, day: str = "2026-01-15", doc_type: str = "invoice") -> str:
    """A document issued on ``day``, as the editor writes it, finalized."""
    lot = await _item(client, auth, 100.0)
    state = await _state(session, auth, lot)
    r = await client.post("/docs", headers=auth["headers"], json={
        "doc_type": doc_type, "ref_id": f"INV-{uuid.uuid4().hex[:6]}", "issue_date": day, "total": 500.0,
        "line_items": [{"sku": state["sku"], "name": "Lot", "quantity": 1, "unit_price": 500.0, "entity_id": lot}]})
    assert r.status_code == 200, r.text
    doc_id = r.json()["id"]
    assert (await client.post(f"/docs/{doc_id}/finalize", headers=auth["headers"])).status_code == 200
    return doc_id


@pytest.mark.parametrize("report, grouping", [("sales", "item"), ("sales", "price_range"), ("sales", "period"),
                                              ("purchases", "item"), ("purchases", "period")])
async def test_group_by_change_keeps_the_chosen_dates(client, auth, report, grouping):
    async with _browser(_token(auth)) as ui:
        page = _soup(await ui.get(f"/reports/{report}", params=DATES))
        select = page.find("select", attrs={"name": "group_by"})
        sent = {**_sent_by(page, select), "group_by": grouping}

        after = _soup(await ui.get(f"/reports/{report}", params=sent))

    assert {k: sent.get(k) for k in DATES} == DATES, sent
    assert after.find("input", attrs={"name": "from"})["value"] == FROM
    assert after.find("input", attrs={"name": "to"})["value"] == TO


@pytest.mark.parametrize("chosen", [{"group_by": "item"}, {"group_by": "period", "period": "weekly"}],
                         ids=["item", "period"])
async def test_sort_links_keep_grouping_and_dates(client, session, auth, chosen):
    await _dated_invoice(client, session, auth)
    async with _browser(_token(auth)) as ui:
        page = _soup(await ui.get("/reports/sales", params={**DATES, **chosen}))

    links = page.find_all("a", class_="sort-link")
    assert links, str(page)[:400]
    for link in links:
        query = dict(parse_qsl(urlsplit(link["href"]).query))
        assert {k: query.get(k) for k in {**DATES, **chosen}} == {**DATES, **chosen}, link["href"]


@pytest.mark.parametrize("report", ["sales", "purchases"])
async def test_period_grouping_offers_daily_weekly_monthly_and_sends_it(client, auth, report):
    real = getattr(api, f"get_{report}_report")
    asked: list[dict] = []

    async def recorded(token, params=None):
        asked.append(dict(params or {}))
        return await real(token, params)

    async with _browser(_token(auth)) as ui:
        page = _soup(await ui.get(f"/reports/{report}", params={**DATES, "group_by": "period"}))
        period = page.find("select", attrs={"name": "period"})
        assert period is not None, "no period control"
        assert {o.get("value") for o in period.find_all("option")} == {"daily", "weekly", "monthly"}
        sent = {**_sent_by(page, period), "period": "weekly"}
        assert sent.get("group_by") == "period" and {k: sent.get(k) for k in DATES} == DATES, sent

        with patch.object(api, f"get_{report}_report", recorded):
            after = _soup(await ui.get(f"/reports/{report}", params=sent))

    assert asked and asked[-1].get("period") == "weekly", asked
    chosen = after.find("select", attrs={"name": "period"}).find("option", selected=True)
    assert chosen is not None and chosen.get("value") == "weekly"


@pytest.mark.parametrize("report", ["sales", "purchases"])
async def test_a_document_issued_outside_the_range_is_left_out(client, session, auth, report):
    """An invoice or purchase order is in a range by the day it was issued: January's report
    counts the one issued on 15 January and not the one issued on 15 February."""
    await _dated_invoice(client, session, auth, "2026-01-15", doc_type=_DOC_TYPE[report])
    await _dated_invoice(client, session, auth, "2026-02-15", doc_type=_DOC_TYPE[report])

    r = await client.get(f"/reports/{report}", headers=auth["headers"],
                         params={"group_by": _BY_PARTY[report], "date_from": FROM, "date_to": TO})

    assert r.status_code == 200, r.text
    count = "invoice_count" if report == "sales" else "po_count"
    assert sum(l[count] for l in r.json()["lines"]) == 1, r.json()


async def test_preset_links_keep_grouping_and_period(client, auth):
    async with _browser(_token(auth)) as ui:
        page = _soup(await ui.get("/reports/sales", params={**DATES, "group_by": "period", "period": "weekly"}))

    presets = page.find_all("a", class_="preset-btn")
    assert presets, str(page)[:400]
    for link in presets:
        query = dict(parse_qsl(urlsplit(link["href"]).query))
        assert query.get("group_by") == "period" and query.get("period") == "weekly", link["href"]


async def test_date_controls_keep_the_sort(client, session, auth):
    """Picking a preset or typing dates keeps the column the report is sorted by."""
    await _dated_invoice(client, session, auth)
    async with _browser(_token(auth)) as ui:
        page = _soup(await ui.get("/reports/sales", params={**DATES, "group_by": "item", "sort": "count", "dir": "asc"}))

    for link in page.find_all("a", class_="preset-btn"):
        query = dict(parse_qsl(urlsplit(link["href"]).query))
        assert (query.get("sort"), query.get("dir")) == ("count", "asc"), link["href"]
    dates = page.find("input", attrs={"name": "from"}).find_parent("form")
    sent = _values(dates)
    assert (sent.get("sort"), sent.get("dir"), sent.get("group_by")) == ("count", "asc", "item"), sent
