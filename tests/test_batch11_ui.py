# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary

from pathlib import Path

from bs4 import BeautifulSoup
from fasthtml.common import A, to_xml

from ui.components.list_page import list_page_header
from ui.components.shell import page_header

ROOT = Path(__file__).resolve().parents[1]
CSS = ROOT / "ui/static/app.css"


def test_shared_header_actions_slot():
    action = A("Back", href="/reports", cls="btn btn--secondary")
    for header in (page_header("Reports", actions=(action,)), list_page_header("Reports", action)):
        soup = BeautifulSoup(to_xml(header), "html.parser")
        assert soup.select_one(".page-header > .page-actions > a.btn.btn--secondary")["href"] == "/reports"
    css = CSS.read_text()
    assert ".page-actions { display: flex; gap: var(--spacing-sm)" in css
    assert ".page-header > .page-actions > .btn { min-height: 29px; }" in css
