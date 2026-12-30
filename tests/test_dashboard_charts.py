# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Render tests for the dashboard chart empty-states and the activity 'See All' link.

The dashboard is the first page a customer lands on, so every chart must read as
complete even with no data yet (empty-state copy) instead of a blank/missing chart.
Pure render — no server.
"""
from __future__ import annotations

import re

import pytest
from fasthtml.common import to_xml

from test_helpers import script_cfg
from ui.components.activity import activity_table
from ui.routes.dashboard import _charts_section

_ALL_CHARTS = {"charts": ["ar_aging", "inventory_cat"]}


def test_charts_show_empty_states_when_no_data():
    xml = to_xml(_charts_section(
        _ALL_CHARTS, {"category_counts": {}}, {"buckets": {}},
        revenue_trend=[], currency="USD",
    ))
    # Each chart shows its empty-state copy instead of a blank canvas.
    assert "No revenue in the last 6 months" in xml
    assert "No outstanding receivables" in xml
    assert "No inventory yet" in xml
    # The canvas elements themselves are NOT rendered when empty (no blank charts).
    assert 'id="chart-revenue-trend"' not in xml
    assert 'id="chart-ar-aging"' not in xml
    assert 'id="chart-inventory-cat"' not in xml


def test_charts_render_real_charts_when_data_present():
    xml = to_xml(_charts_section(
        {"charts": ["ar_aging", "inventory_cat"]},
        {"category_counts": {"Rings": 4}},
        {"buckets": {"Current": 500.0, "31-60": 100.0}},
        revenue_trend=[{"month": "2026-01", "total": 1000.0}], currency="USD",
    ))
    assert 'id="chart-revenue-trend"' in xml
    assert 'id="chart-ar-aging"' in xml
    assert 'id="chart-inventory-cat"' in xml
    assert "No revenue" not in xml and "No outstanding receivables" not in xml


def test_ar_all_zero_buckets_is_treated_as_empty():
    # Buckets present but all zero (no real receivables) -> empty state, not a chart.
    xml = to_xml(_charts_section(
        {"charts": ["ar_aging"]}, {}, {"buckets": {"Current": 0, "31-60": 0}},
        revenue_trend=[], currency="USD",
    ))
    assert "No outstanding receivables" in xml
    assert 'id="chart-ar-aging"' not in xml


def _ar_chart_js(xml: str) -> str:
    start = xml.index("getElementById('chart-ar-aging')")
    return xml[start:xml.index("chart-inventory-cat", start)]


def _chart_cfg(html: str) -> dict:
    """The values the dashboard chart script reads from its data-cfg."""
    return script_cfg(html, "initDashboardCharts")


def test_ar_has_data_with_net_negative_bucket():
    # Open credits make a bucket negative; the chart still shows, as bars from zero.
    xml = to_xml(_charts_section(
        {"charts": ["ar_aging"]}, {}, {"buckets": {"current": -40.0, "1-30": 0.0, "31-60": 0.0, "61-90": 0.0, "90+": 0.0}},
        revenue_trend=[], currency="USD",
    ))
    assert 'id="chart-ar-aging"' in xml
    assert "No outstanding receivables" not in xml
    js = _ar_chart_js(xml)
    assert "type: 'bar'" in js and "doughnut" not in xml
    assert "beginAtZero: true" in js
    assert _chart_cfg(xml)["arData"][0] == -40.0


def test_ar_chart_legend_is_translated():
    from ui.i18n import _current_lang

    buckets = {"current": 10.0, "1-30": 5.0, "31-60": 0.0, "61-90": 0.0, "90+": 0.0}
    xml = to_xml(_charts_section({"charts": ["ar_aging"]}, {}, {"buckets": buckets}, revenue_trend=[], currency="USD"))
    assert _chart_cfg(xml)["arLabels"] == ["Current", "1-30", "31-60", "61-90", "90+"]
    tok = _current_lang.set("de")
    try:
        de = to_xml(_charts_section({"charts": ["ar_aging"]}, {}, {"buckets": buckets}, revenue_trend=[], currency="USD"))
    finally:
        _current_lang.reset(tok)
    assert _chart_cfg(de)["arLabels"][:2] == ["Aktuell", "1-30"]


def test_ar_chart_card_is_omitted_without_aging():
    # None: the user may not see the aging report, so the card is not shown at all.
    xml = to_xml(_charts_section({"charts": ["ar_aging", "inventory_cat"]}, {}, None, revenue_trend=[], currency="USD"))
    assert 'id="chart-ar-aging"' not in xml
    assert "No outstanding receivables" not in xml
    assert "No inventory yet" in xml


@pytest.mark.asyncio
async def test_dashboard_hides_ar_chart_without_report_permission(client, session):
    """A user whose role cannot view financial reports gets a dashboard without the AR
    aging card; one who can sees it."""
    from test_helpers import perm_setup, ui_get
    from ui.i18n import t

    ctx = await perm_setup(client, session)

    async def _dash(headers) -> str:
        r = await ui_get(headers, "/dashboard")
        assert r.status_code == 200, r.text
        return r.text

    title = f'<h3 class="chart-title">{t("page.ar_aging")}</h3>'
    assert title in await _dash(ctx["manager_h"])
    staff = await _dash(ctx["operator_h"])
    assert 'id="chart-ar-aging"' not in staff and title not in staff
    assert t("page.charts") in staff


def test_activity_footer_has_see_all_link():
    rows = [
        {"event_type": "item.created", "entity_type": "item", "entity_id": str(i),
         "created_at": "2026-06-01T00:00:00Z", "data": {}}
        for i in range(20)
    ]
    xml = to_xml(activity_table(rows, max_display=15, history_url="/history"))
    assert "Showing last 15 events - " in xml
    assert ">See All<" in xml
    assert 'href="/history"' in xml


def test_activity_footer_no_see_all_without_history_url():
    rows = [
        {"event_type": "item.created", "entity_type": "item", "entity_id": str(i),
         "created_at": "2026-06-01T00:00:00Z", "data": {}}
        for i in range(20)
    ]
    xml = to_xml(activity_table(rows, max_display=15))
    assert "Showing last 15 events" in xml
    assert "See All" not in xml


# The inventory list names its categories in the Category filter, each with its count (GEN-069).
_TAB_LABEL = re.compile(r'<option value="[^"]+"(?: selected)?>([^<(]+?) \(\d+\)</option>')


@pytest.mark.asyncio
async def test_inventory_by_category_chart_uses_the_inventory_tab_labels(owner_ui):
    """The chart's bars carry the same category names as the inventory page's tabs
    ("Colored Stone"), never the schema keys ("colored_stone")."""
    assert (await owner_ui.api.post("/companies/me/business-type", json={"vertical": "gemstones"})).status_code == 200
    assert (await owner_ui.api.post("/companies/me/demo/reseed")).status_code == 200
    names = (await owner_ui.api.get("/companies/me/category-display-names")).json()
    inv = await owner_ui.get("/inventory")
    tabs = [s for s in _TAB_LABEL.findall(inv.text) if s != "All"]
    assert "Colored Stone" in tabs, tabs
    dash = await owner_ui.get("/dashboard")
    assert dash.status_code == 200
    assert 'id="chart-inventory-cat"' in dash.text, "the category chart is on the dashboard"
    chart = _chart_cfg(dash.text)
    assert chart["catLabel"] == "Items"
    labels = chart["catLabels"]
    assert set(tabs) <= set(labels), (tabs, labels)
    assert not set(names) & set(labels), labels
    de = await owner_ui.get("/dashboard", headers={"Accept-Language": "de"})
    assert _chart_cfg(de.text)["catLabel"] == "Artikel", "the bar tooltip label is translated"


def test_inventory_by_category_counts_whole_items():
    # A few items per category must not draw 0.2, 0.4 ... on the count axis.
    xml = to_xml(_charts_section(
        {"charts": ["inventory_cat"]}, {"category_counts": {"Rings": 1}}, {},
        revenue_trend=[], currency="USD",
    ))
    js = xml[xml.index("getElementById('chart-inventory-cat')"):]
    count_axis = js[js.index("x: {"):js.index("y: {")]
    assert "precision: 0" in count_axis and "beginAtZero: true" in count_axis
