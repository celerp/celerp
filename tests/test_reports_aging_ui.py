# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""The AR and AP aging, sales and purchases pages: a user without the financial reports
permission sees the no-access banner naming the missing permission instead of an empty
report, and a credit (a negative amount) links to the party's
statement, where the credit and what it settles are shown. Sorting an aging column keeps the
dates the user chose, and picking dates keeps the sort."""
from __future__ import annotations

from datetime import date
from html import escape

import pytest
from fasthtml.common import to_xml

from celerp.services.permissions import missing_permission_text
from test_helpers import perm_setup, ui_get
from ui.i18n import t


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/reports/ar-aging", "/reports/ap-aging", "/reports/sales", "/reports/purchases"])
async def test_financial_report_page_without_permission_says_no_access(client, session, path):
    ctx = await perm_setup(client, session)
    refusal = escape(missing_permission_text("view_financial_reports"), quote=False)
    staff = await ui_get(ctx["operator_h"], path)
    assert staff.status_code == 200
    assert refusal in staff.text
    assert 'href="/dashboard"' in staff.text and escape(t("error.back_to_dashboard"), quote=False) in staff.text
    assert '<table class="data-table"' not in staff.text
    manager = await ui_get(ctx["manager_h"], path)
    assert refusal not in manager.text


def _line(party_key: str) -> dict:
    return {f"{party_key}_id": "contact:abc", f"{party_key}_name": "Party", "current": -40.0,
            "d30": 100.0, "d60": 0.0, "d90": 0.0, "d90plus": 0.0, "total": 60.0}


@pytest.mark.parametrize("label, party_key, doc_type", [("AR", "customer", "invoice"), ("AP", "supplier", "purchase_order")])
def test_aging_credit_cell_links_statement(label, party_key, doc_type):
    from ui.routes.reports import _aging_view

    data = {"as_of": date.today().isoformat(), "lines": [_line(party_key)], "buckets": {}}
    html = to_xml(_aging_view(data, label))
    assert 'href="/reports/statement?account=c:contact:abc"' in html
    # The owed amount keeps its document drilldown.
    assert f"doc_type={doc_type}" in html
    assert html.count("/reports/statement?") == 1


def _aging_page(monkeypatch, path: str, params: dict):
    """The aging page rendered from one stubbed company and one outstanding line."""
    from bs4 import BeautifulSoup
    from fasthtml.common import fast_app
    from starlette.testclient import TestClient

    import ui.api_client as api
    import ui.routes.reports as reports

    async def company(token):
        return {"currency": "THB", "settings": {}}

    async def aging(token, params=None):
        return {"as_of": "2026-01-31", "buckets": {}, "lines": [{
            "contact_id": "c1", "contact_name": "Demo Customer", "outstanding": 500.0, "current": 500.0,
            "d30": 0, "d60": 0, "d90": 0, "d90plus": 0}]}

    monkeypatch.setattr(reports, "_token", lambda request: "t")
    monkeypatch.setattr(reports, "_get_company", company)
    monkeypatch.setattr(api, "get_ar_aging", aging)
    monkeypatch.setattr(api, "get_ap_aging", aging)
    app, _ = fast_app()
    reports.setup_routes(app)
    return BeautifulSoup(TestClient(app).get(path, params=params).text, "html.parser")


@pytest.mark.parametrize("path", ["/reports/ar-aging", "/reports/ap-aging"])
@pytest.mark.parametrize("dates", [{"from": "2026-01-01", "to": "2026-01-31"}, {"preset": "last_3m"}],
                         ids=["custom", "preset"])
def test_aging_sort_links_keep_the_chosen_dates(monkeypatch, path, dates):
    from urllib.parse import parse_qsl, urlsplit

    page = _aging_page(monkeypatch, path, dates)
    links = page.find_all("a", class_="sort-link")
    assert links, str(page)[:400]
    for link in links:
        query = dict(parse_qsl(urlsplit(link["href"]).query))
        assert {k: query.get(k) for k in dates} == dates, link["href"]


@pytest.mark.parametrize("path", ["/reports/ar-aging", "/reports/ap-aging"])
def test_aging_date_controls_keep_the_sort(monkeypatch, path):
    """Picking a preset or typing dates keeps the column the aging report is sorted by."""
    from urllib.parse import parse_qsl, urlsplit

    page = _aging_page(monkeypatch, path, {"from": "2026-01-01", "to": "2026-01-31", "sort": "contact", "dir": "asc"})
    presets = page.find_all("a", class_="preset-btn")
    assert presets, str(page)[:400]
    for link in presets:
        query = dict(parse_qsl(urlsplit(link["href"]).query))
        assert (query.get("sort"), query.get("dir")) == ("contact", "asc"), link["href"]
    form = page.find("input", attrs={"name": "from"}).find_parent("form")
    sent = {i["name"]: i.get("value") for i in form.find_all("input", attrs={"type": "hidden"})}
    assert (sent.get("sort"), sent.get("dir")) == ("contact", "asc"), sent
