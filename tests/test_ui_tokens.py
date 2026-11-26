# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

"""The UI kit's sizes live in design tokens on :root (ui/static/app.css): the filter panel, its
fields and buttons, the status cards and the document card tables read them, so a page that uses
the kit gets the same control height, gaps and padding as the invoice list."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

CSS = (Path(__file__).resolve().parents[1] / "ui" / "static" / "app.css").read_text()

# The values the invoice list and document cards drew before the tokens existed.
KIT_TOKENS = {
    "--control-h": "35px",
    "--filter-gap": "12px 16px",
    "--panel-pad": "12px 14px",
    "--card-pad": "10px 14px",
    "--cell-pad": "6px 14px",
    "--radius": "6px",
    "--spacing-xs": "4px",
    "--spacing-sm": "8px",
    "--spacing-md": "16px",
    "--spacing-lg": "24px",
}


def _root_tokens() -> dict[str, str]:
    body = re.search(r"^:root\s*\{(.*?)^\}", CSS, re.S | re.M).group(1)
    body = re.sub(r"/\*.*?\*/", "", body, flags=re.S)
    return {name: value.strip() for name, value in re.findall(r"(--[\w-]+)\s*:\s*([^;]+);", body)}


def _rules(selector: str) -> list[str]:
    """Declaration blocks of every top-level rule listing a selector that ends in ``selector``
    (so ``.list-filters`` finds both ``.list-filters`` and ``.list-page .list-filters``)."""
    text = re.sub(r"/\*.*?\*/", "", CSS, flags=re.S)
    out = []
    for sels, body in re.findall(r"([^{}]+)\{([^{}]*)\}", text):
        if any(s.strip() == selector or s.strip().endswith(" " + selector) for s in sels.split(",")):
            out.append(body)
    return out


def _declaration(selector: str, prop: str) -> list[str]:
    values = []
    for body in _rules(selector):
        values += [v.strip() for v in re.findall(rf"(?:^|;|\s){re.escape(prop)}\s*:\s*([^;]+)", body)]
    return values


def test_kit_tokens_are_defined_with_the_values_the_invoice_list_uses():
    tokens = _root_tokens()
    assert {k: tokens.get(k) for k in KIT_TOKENS} == KIT_TOKENS


@pytest.mark.parametrize("selector, prop, token", [
    (".list-filters", "gap", "--filter-gap"),
    (".list-filters", "padding", "--panel-pad"),
    (".list-filters", "margin-bottom", "--spacing-md"),
    (".list-filters .form-input", "height", "--control-h"),
    (".list-filters .search-input", "height", "--control-h"),
    (".filter-actions .btn", "height", "--control-h"),
    (".filter-actions", "gap", "--spacing-sm"),
    (".filter-field", "gap", "--spacing-xs"),
    (".status-cards", "gap", "--spacing-sm"),
    (".status-cards", "margin-bottom", "--spacing-md"),
    (".status-card", "padding", "--card-pad"),
    (".doc-section .doc-card-table td", "padding", "--cell-pad"),
    (".doc-section .doc-card-table th", "padding", "--cell-pad"),
    (".doc-section .history-table td", "padding", "--cell-pad"),
    (".doc-section .history-table th", "padding", "--cell-pad"),
])
def test_kit_rules_read_the_tokens(selector, prop, token):
    values = _declaration(selector, prop)
    assert values, f"no {prop} on {selector}"
    assert all(v == f"var({token})" for v in values), (selector, prop, values)


def test_no_kit_rule_hard_codes_the_control_height():
    for selector in (".list-filters .form-input", ".list-filters .search-input", ".filter-actions .btn"):
        for body in _rules(selector):
            assert "35px" not in body, (selector, body)
