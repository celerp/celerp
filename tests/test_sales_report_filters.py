# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1

"""The sales and purchases reports keep every filter the user set.

Changing the grouping, sorting a column or picking a date preset keeps the dates, the
grouping and the period chosen before; grouping by period offers daily, weekly and monthly
and the report uses the one picked; an invoice with no date is not counted in a date range.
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


async def _dated_invoice(client, session, auth, day: str = "2026-01-15") -> str:
    lot = await _item(client, auth, 100.0)
    state = await _state(session, auth, lot)
    r = await client.post("/docs", headers=auth["headers"], json={
        "doc_type": "invoice", "ref_id": f"INV-{uuid.uuid4().hex[:6]}", "date": day, "total": 500.0,
        "line_items": [{"sku": state["sku"], "name": "Lot", "quantity": 1, "unit_price": 500.0, "entity_id": lot}]})
    assert r.status_code == 200, r.text
    doc_id = r.json()["id"]
    assert (await client.post(f"/docs/{doc_id}/finalize", headers=auth["headers"])).status_code == 200
    return doc_id


@pytest.mark.parametrize("report", ["sales", "purchases"])
async def test_group_by_change_keeps_the_chosen_dates(client, auth, report):
    async with _browser(_token(auth)) as ui:
        page = _soup(await ui.get(f"/reports/{report}", params=DATES))
        select = page.find("select", attrs={"name": "group_by"})
        sent = {**_sent_by(page, select), "group_by": "item"}

        after = _soup(await ui.get(f"/reports/{report}", params=sent))

    assert {k: sent.get(k) for k in DATES} == DATES, sent
    assert after.find("input", attrs={"name": "from"})["value"] == FROM
    assert after.find("input", attrs={"name": "to"})["value"] == TO


async def test_sort_links_keep_grouping_and_dates(client, session, auth):
    await _dated_invoice(client, session, auth)
    async with _browser(_token(auth)) as ui:
        page = _soup(await ui.get("/reports/sales", params={**DATES, "group_by": "item"}))

    links = page.find_all("a", class_="sort-link")
    assert links, str(page)[:400]
    for link in links:
        query = dict(parse_qsl(urlsplit(link["href"]).query))
        assert query.get("group_by") == "item" and {k: query.get(k) for k in DATES} == DATES, link["href"]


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


async def test_dateless_invoice_is_not_in_a_date_range(client, session, auth):
    """An invoice with no date cannot be said to fall in January; it is left out of it."""
    lot = await _item(client, auth, 100.0)
    state = await _state(session, auth, lot)
    r = await client.post("/docs", headers=auth["headers"], json={
        "doc_type": "invoice", "ref_id": f"INV-{uuid.uuid4().hex[:6]}", "total": 500.0,
        "line_items": [{"sku": state["sku"], "name": "Lot", "quantity": 1, "unit_price": 500.0, "entity_id": lot}]})
    assert r.status_code == 200, r.text
    doc_id = r.json()["id"]
    assert (await client.post(f"/docs/{doc_id}/finalize", headers=auth["headers"])).status_code == 200
    doc = await _state(session, auth, doc_id)
    assert not doc.get("date") and not doc.get("created_at"), doc
    await _dated_invoice(client, session, auth)

    r = await client.get("/reports/sales", headers=auth["headers"],
                         params={"group_by": "customer", "date_from": FROM, "date_to": TO})

    assert r.status_code == 200, r.text
    assert sum(l["invoice_count"] for l in r.json()["lines"]) == 1, r.json()


async def test_preset_links_keep_grouping_and_period(client, auth):
    async with _browser(_token(auth)) as ui:
        page = _soup(await ui.get("/reports/sales", params={**DATES, "group_by": "period", "period": "weekly"}))

    presets = page.find_all("a", class_="preset-btn")
    assert presets, str(page)[:400]
    for link in presets:
        query = dict(parse_qsl(urlsplit(link["href"]).query))
        assert query.get("group_by") == "period" and query.get("period") == "weekly", link["href"]
