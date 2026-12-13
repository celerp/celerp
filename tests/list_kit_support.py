# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

"""Find the parts of a list page on the shared kit. The kit's own markup (labels tied to
controls, one GET filters form) is covered once, in test_list_page_kit."""

from __future__ import annotations

from bs4 import BeautifulSoup


def list_kit(html: str):
    """(soup, page, panel) for a list page."""
    soup = BeautifulSoup(html, "html.parser")
    page = soup.select_one(".list-page")
    assert page is not None, "no .list-page wrapper"
    panel = page.select_one("form.list-filters")
    assert panel is not None, "no filters panel inside .list-page"
    return soup, page, panel


def search_field(panel, *, name: str = "q"):
    """The search input inside the panel."""
    control = panel.select_one(f".filter-field input[name={name}]")
    assert control is not None, f"no {name} search in the filters panel"
    return control
