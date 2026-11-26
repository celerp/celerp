# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

"""What a list page on the shared kit (ui.components.list_page) renders: one .list-page wrapper
holding the header and one filters panel, each filter with its label above it."""

from __future__ import annotations

from bs4 import BeautifulSoup


def list_kit(html: str):
    """(soup, page, panel) for a list page; fails unless the page is on the kit."""
    soup = BeautifulSoup(html, "html.parser")
    pages = soup.select(".list-page")
    assert len(pages) == 1, f"{len(pages)} .list-page wrappers"
    page = pages[0]
    header = page.select_one(".page-header")
    assert header is not None, "no page header inside .list-page"
    panels = page.select("form.list-filters")
    assert len(panels) == 1, f"{len(panels)} filter panels inside .list-page"
    panel = panels[0]
    assert panel.get("method") == "get"
    assert panel in header.find_all_next("form"), "the filters panel must follow the header"
    for field in panel.select(".filter-field"):
        label = field.select_one("label.filter-field-label")
        assert label is not None, field
        control = soup.find(id=label["for"])
        assert control is not None and control.name in {"input", "select"}, label
        assert field in control.find_parents(class_="filter-field"), label
    return soup, page, panel


def search_field(panel, *, name: str = "q"):
    """The search input inside the panel, with its label."""
    control = panel.select_one(f".filter-field input[name={name}]")
    assert control is not None, f"no {name} search in the filters panel"
    return control
