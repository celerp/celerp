# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary
"""ACC-001: the journal is read a page at a time, newest first; the page and the filters are in
the address, so a page can be shared and Back returns to the one before."""
import re
import uuid

import pytest

pytestmark = pytest.mark.browser


def _entries(api, n: int) -> None:
    for i in range(n):
        r = api.post("/accounting/journal-entries", json={
            "ts": f"2026-03-{i + 1:02d}", "memo": f"paged {i + 1:02d}", "idempotency_token": uuid.uuid4().hex,
            "entries": [{"account": "1120", "debit": 10 + i, "credit": 0},
                        {"account": "4100", "debit": 0, "credit": 10 + i}]})
        assert r.status_code == 200, r.text


def _memos(page) -> list[str]:
    return [m for m in page.locator("#journal-table tr.data-row td:nth-child(5)").all_inner_texts()]


def test_journal_pages_keep_their_place_and_filters_in_the_address(page, ui_server, fresh_company):
    # A company of its own: on the shared one other tests post entries in the same month.
    _entries(fresh_company, 7)
    qs = "from=2026-03-01&to=2026-03-31&status=posted&limit=3"
    page.goto(f"{ui_server}/accounting?{qs}", wait_until="load")
    page.locator("#journal-table tr.data-row").first.wait_for()
    first = _memos(page)
    assert [m.strip() for m in first] == ["paged 07", "paged 06", "paged 05"]
    pager = page.locator("nav.pagination")
    assert "1-3 of 7" in pager.inner_text()
    pager.get_by_role("link", name="Next").click()
    page.wait_for_url(re.compile(r"offset=3"))
    assert "status=posted" in page.url and "from=2026-03-01" in page.url and "limit=3" in page.url
    assert [m.strip() for m in _memos(page)] == ["paged 04", "paged 03", "paged 02"]
    page.go_back()
    page.wait_for_url(re.compile(r"limit=3$"))
    assert [m.strip() for m in _memos(page)] == ["paged 07", "paged 06", "paged 05"]
    # Totals are of all 7 entries, not of the three on screen.
    page.goto(f"{ui_server}/accounting?{qs}&offset=6", wait_until="load")
    assert [m.strip() for m in _memos(page)] == ["paged 01"]
    assert "91.00" in page.locator("main").inner_text()  # 10 + 11 + ... + 16, every entry
