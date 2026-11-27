# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

"""The Activity History page (/history, opened from the dashboard) filters with the shared
filter panel (ui.components.list_page.filter_panel): a label above Search, From and To, the
controls at the kit's height, and a primary Search button. The query keeps its parameters
(q, date_from, date_to) and still narrows what the activity search returns."""

from __future__ import annotations

import os
import re
from pathlib import Path
from unittest.mock import AsyncMock, patch

os.environ.setdefault("ALLOW_INSECURE_JWT", "true")

import pytest
from bs4 import BeautifulSoup
from fasthtml.common import Input, to_xml
from httpx import ASGITransport, AsyncClient

from test_helpers import make_test_token
from ui.components.list_page import filter_field, filter_panel

ROOT = Path(__file__).resolve().parents[1]

_EARLY = {"id": "e1", "entity_id": "item:early", "entity_type": "item", "event_type": "item.created",
          "ts": "2026-01-05T10:00:00", "actor_name": "Ann", "data": {}}
_LATE = {**_EARLY, "id": "e2", "entity_id": "item:late", "ts": "2026-06-05T10:00:00"}


def _search(token, q="", date_from="", date_to="", page=1, per_page=50):
    rows = [a for a in (_EARLY, _LATE)
            if (not date_from or a["ts"][:10] >= date_from) and (not date_to or a["ts"][:10] <= date_to)]
    return {"activities": rows, "total": len(rows), "page": 1, "per_page": per_page, "pages": 1}


async def _history(params: dict | None = None):
    from ui.app import app as ui_app
    search = AsyncMock(side_effect=_search)
    with patch("ui.api_client.search_activity", new=search), \
         patch("ui.api_client.get_company", new=AsyncMock(return_value={"id": "c1", "settings": {}, "current_role": "owner"})), \
         patch("ui.api_client.get_category_labels", new=AsyncMock(return_value={})):
        async with AsyncClient(transport=ASGITransport(app=ui_app), base_url="http://ui") as client:
            client.cookies.update({"celerp_token": make_test_token(role="owner")})
            r = await client.get("/history", params=params or {})
    assert r.status_code == 200, r.text[:500]
    return BeautifulSoup(r.text, "html.parser"), search


@pytest.mark.asyncio
async def test_history_filters_use_the_shared_panel():
    soup, _ = await _history({"q": "abc", "date_from": "2026-01-01", "date_to": "2026-12-31"})
    panel = soup.select_one("form.list-filters")
    assert panel is not None and panel["method"] == "get" and panel["action"] == "/history"
    fields = panel.select(".filter-field")
    assert [f.select_one("input")["name"] for f in fields] == ["q", "date_from", "date_to"]
    for field in fields:
        label, control = field.select_one("label.filter-field-label"), field.select_one("input")
        assert label["for"] == control["id"]
    assert panel.select_one("input[name=q]")["value"] == "abc"
    assert panel.select_one("input[name=date_from]")["value"] == "2026-01-01"
    assert panel.select_one("input[name=date_to]")["value"] == "2026-12-31"
    for name in ("date_from", "date_to"):
        assert {"form-input", "date-input"} <= set(panel.select_one(f"input[name={name}]")["class"])
    assert "search-input" in panel.select_one("input[name=q]")["class"]
    submit = panel.select_one(".filter-actions button[type=submit]")
    assert submit is not None and {"btn", "btn--primary"} <= set(submit["class"]) and not submit.has_attr("hidden")
    assert panel.select_one(".filter-actions a.filter-reset")["href"] == "/history"


@pytest.mark.asyncio
async def test_history_filters_have_no_inline_sizes_or_undefined_classes():
    soup, _ = await _history()
    panel = soup.select_one("form.list-filters")
    assert panel is not None
    assert not [el for el in panel.find_all(True) if el.has_attr("style")]
    classes = {c for el in soup.find_all(True) for c in el.get("class", [])}
    assert not classes & {"filter-input", "filter-bar", "btn-primary"}


@pytest.mark.asyncio
async def test_history_date_inputs_have_no_cross_field_limits():
    soup, _ = await _history({"date_from": "2026-10-01", "date_to": "2026-10-31"})
    date_from = soup.select_one("form.list-filters input[name=date_from]")
    date_to = soup.select_one("form.list-filters input[name=date_to]")
    assert date_from is not None and date_to is not None
    assert not date_from.has_attr("max") and not date_from.has_attr("min")
    assert not date_to.has_attr("min") and not date_to.has_attr("max")


@pytest.mark.asyncio
async def test_history_date_filter_still_narrows_the_results():
    soup, search = await _history({"date_from": "2026-03-01"})
    assert search.await_args.kwargs["date_from"] == "2026-03-01"
    assert search.await_args.kwargs["date_to"] == ""
    text = str(soup)
    assert "item:late" in text and "item:early" not in text
    soup, search = await _history({"date_to": "2026-03-01"})
    assert search.await_args.kwargs["date_to"] == "2026-03-01"
    text = str(soup)
    assert "item:early" in text and "item:late" not in text


def test_filter_panel_submit_label_shows_a_primary_submit_instead_of_apply():
    soup = BeautifulSoup(to_xml(filter_panel(
        "/x", filter_field("Search", Input(name="q"), field_id="f-q"), reset_href="/x", submit_label="Search")),
        "html.parser")
    buttons = soup.select(".filter-actions button")
    assert len(buttons) == 1
    assert buttons[0].get_text() == "Search" and "btn--primary" in buttons[0]["class"]
    assert not buttons[0].has_attr("hidden")


def test_filter_panel_without_submit_label_keeps_apply_with_the_custom_period():
    soup = BeautifulSoup(to_xml(filter_panel("/x", reset_href="/x")), "html.parser")
    apply = soup.select_one(".filter-actions button")
    assert "btn--secondary" in apply["class"] and "period-custom" in apply["class"] and apply.has_attr("hidden")


@pytest.mark.asyncio
async def test_filter_input_and_filter_bar_classes_are_gone_and_history_uses_filter_panel():
    css = (ROOT / "ui" / "static" / "app.css").read_text()
    sources = "\n".join(p.read_text(errors="ignore") for p in (ROOT / "ui").rglob("*.py"))
    assert "filter-input" not in sources and ".filter-input" not in css
    assert not re.search(r"""['"\s]filter-bar['"\s]""", sources)
    assert not re.search(r"(?<![\w-])\.filter-bar(?![\w-])", css)
    soup, _ = await _history()
    panel = soup.select_one("form.list-filters")
    assert panel is not None and panel.select(".filter-field") and panel.select_one(".filter-actions")


def test_subscriptions_use_a_defined_input_size():
    source = (ROOT / "ui" / "routes" / "subscriptions.py").read_text()
    assert "form-input--inline" not in source
    assert source.count("form-input form-input--sm") >= 6
