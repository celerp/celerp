# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary

import pytest
from bs4 import BeautifulSoup
from fasthtml.common import to_xml

from ui.routes.reports import _expiring_view
from ui.routes.settings_accounting import _move_all_form, _older_stock_filters


@pytest.mark.parametrize("items", [[], [{"sku": "ABC-1", "name": "Test lot", "days_remaining": 7}]])
def test_expiring_uses_shared_panel_without_changing_days_filter(items):
    soup = BeautifulSoup(to_xml(_expiring_view({"lines": items}, days=14)), "html.parser")
    form = soup.select_one('form.list-filters[action="/reports/expiring"]')
    assert form is not None
    days = form.select_one('select[name="days"]')
    assert days["hx-get"] == "/reports/expiring"
    assert days.select_one("option[selected]")["value"] == "14"
    assert form.select_one(f'label[for="{days["id"]}"]') is not None
    assert bool(soup.select_one("table.data-table")) == bool(items)


@pytest.mark.parametrize("accounts", [["1130"], [str(a) for a in range(1100, 1120)]])
def test_older_stock_filter_keeps_url_and_labelled_fields(accounts):
    soup = BeautifulSoup(to_xml(_older_stock_filters({"account": accounts[0], "q": "test"}, accounts)), "html.parser")
    form = soup.select_one('form.list-filters[action="/settings/accounting"]')
    assert form is not None
    assert form.select_one('input[name="tab"]')["value"] == "older-stock"
    assert form.select_one('input[name="q"]')["value"] == "test"
    picker = form.select_one('input[role="combobox"], select[name="account"]')
    assert form.select_one(f'label[for="{picker["id"]}"]') is not None


def test_move_all_panel_keeps_confirmation_and_fingerprint():
    form = _move_all_form({"matching": {"count": 1, "value": 8, "selection": "fingerprint"}}, {"q": "test"})
    soup = BeautifulSoup(to_xml(form), "html.parser")
    panel = soup.select_one("form#older-stock-move-all.list-filters")
    assert panel is not None
    assert panel["hx-post"] == "/settings/accounting/older-stock/move-all?q=test"
    assert panel["hx-target"] == "#older-stock-card"
    assert panel["hx-confirm"]
    assert panel.select_one('input[name="selection"]')["value"] == "fingerprint"
    assert panel.select_one('input[name="code"]') is not None
    assert panel.select_one(".filter-reset") is None
