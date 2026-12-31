# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""The AR and AP aging, sales and purchases pages: a user without the financial reports
permission sees the no-access banner naming the missing permission instead of an empty
report, and a credit (a negative amount) links to the party's
statement, where the credit and what it settles are shown."""
from __future__ import annotations

import re
from datetime import date, timedelta
from html import escape, unescape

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


@pytest.mark.parametrize("label, party_key, doc_type", [("AR", "customer", "invoice"), ("AP", "supplier", "")])
def test_aging_credit_cell_links_statement(label, party_key, doc_type):
    from ui.routes.reports import _aging_view

    data = {"as_of": date.today().isoformat(), "lines": [_line(party_key)], "buckets": {}}
    html = to_xml(_aging_view(data, label))
    assert 'href="/reports/statement?account=c:contact:abc"' in html
    # The owed amount keeps its document drilldown.
    assert f'href="/docs?{doc_type and "type=invoice&amp;"}awaiting_only=1&amp;preset=all&amp;contact_id=contact:abc' in html
    assert html.count("/reports/statement?") == 1


async def _aged_books(ui, due: str) -> tuple[str, str]:
    """A customer's invoice due long ago and one due today, both issued on their due dates."""
    contact = (await ui.api.post("/crm/contacts", json={"name": "Aged Buyer", "contact_type": "customer"})).json()["id"]
    made = []
    for day in (due, date.today().isoformat()):
        r = await ui.api.post("/docs", json={
            "doc_type": "invoice", "contact_id": contact, "issue_date": day, "due_date": day,
            "line_items": [{"name": "Work", "quantity": 1, "unit_price": 100, "line_total": 100}],
            "subtotal": 100, "total": 100})
        assert r.status_code == 200, r.text
        made.append(r.json()["id"])
        issued = await ui.api.post(f"/docs/{made[-1]}/finalize")
        assert issued.status_code == 200, issued.text
    return made[0], made[1]


@pytest.mark.asyncio
async def test_aging_amount_opens_the_documents_it_counts(owner_ui):
    """The 90+ link opens the old invoice, past the list's default period, and not the new one."""
    old, new = await _aged_books(owner_ui, (date.today() - timedelta(days=800)).isoformat())
    page = (await owner_ui.get("/reports/ar-aging")).text
    link = [h for h in re.findall(r'href="(/docs\?[^"]+)" class="drilldown-link"', page) if "due_from" not in h]
    assert len(link) == 1, link
    listed = (await owner_ui.get(unescape(link[0]))).text
    assert f"/docs/{old}" in listed and f"/docs/{new}" not in listed


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/reports/ar-aging", "/reports/ap-aging"])
async def test_aging_names_its_day_and_offers_no_period(owner_ui, path):
    """Aging counts from today whatever period is asked for, so the page offers none."""
    page = (await owner_ui.get(path)).text
    assert t("label.as_of_date") in page and "preset-btn" not in page
    assert t("reports.aging_empty") in page
