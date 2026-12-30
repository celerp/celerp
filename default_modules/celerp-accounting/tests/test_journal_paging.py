# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: MIT
"""ACC-001: the journal's filters narrow the answer on the server, then it is cut into pages.

Pages run newest first, as the journal reads; each page's entries come back oldest first like
the unpaged answer. The totals and the count are of every entry that matched, not of the page,
and no limit means the whole answer, so print and export never lose entries."""

from __future__ import annotations

import pytest

from test_journal_gl_soa import _h, _journal, _post_manual_je, _reg


async def _entries(client, tok, amounts):
    """One manual entry per amount, a day apart, oldest first: Dr 1120 / Cr 4100."""
    ids = []
    for day, amount in enumerate(amounts, start=1):
        r = await _post_manual_je(client, tok, [
            {"account": "1120", "debit": amount, "credit": 0},
            {"account": "4100", "debit": 0, "credit": amount}], ts=f"2026-02-{day:02d}", memo=f"e{day}")
        assert r.status_code == 200, r.text
        ids.append(r.json()["je_id"])
    return ids


async def _page(client, tok, **params):
    data = await _journal(client, tok, date_from="2026-02-01", date_to="2026-02-28", **params)
    return [e["je_id"] for e in data["entries"]], data


@pytest.mark.asyncio
async def test_pages_run_newest_first_and_the_totals_cover_every_match(client):
    tok = await _reg(client)
    ids = await _entries(client, tok, [10, 20, 30, 40, 50])
    whole, data = await _page(client, tok)
    assert whole == ids and "limit" not in data and "total_entries" not in data
    first, p1 = await _page(client, tok, limit=2)
    second, p2 = await _page(client, tok, limit=2, offset=2)
    last, p3 = await _page(client, tok, limit=2, offset=4)
    beyond, p4 = await _page(client, tok, limit=2, offset=6)
    assert first == [ids[3], ids[4]] and second == [ids[1], ids[2]] and last == [ids[0]] and beyond == []
    for p in (p1, p2, p3, p4):
        assert p["total_entries"] == 5 and p["limit"] == 2
        assert p["total_debit"] == data["total_debit"] == "150.00"
    assert (p2["offset"], p4["offset"]) == (2, 6)


@pytest.mark.asyncio
async def test_a_filter_narrows_before_the_pages_are_cut(client):
    tok = await _reg(client)
    ids = await _entries(client, tok, [10, 20, 30, 40, 50])
    got, data = await _page(client, tok, min_amount="20", max_amount="40", limit=2)
    assert got == [ids[2], ids[3]] and data["total_entries"] == 3 and data["filtered"] is True
    got, data = await _page(client, tok, min_amount="20", max_amount="40", limit=2, offset=2)
    assert got == [ids[1]]
    assert data["total_debit"] == "90.00"  # of the three that matched, not of the page


@pytest.mark.asyncio
async def test_amount_range_with_only_a_minimum_only_a_maximum_or_one_equal_figure(client):
    tok = await _reg(client)
    ids = await _entries(client, tok, [10, 20, 30, 40, 50])
    assert (await _page(client, tok, min_amount="40"))[0] == ids[3:]
    assert (await _page(client, tok, max_amount="20"))[0] == ids[:2]
    assert (await _page(client, tok, min_amount="30", max_amount="30"))[0] == [ids[2]]
    assert (await _page(client, tok, min_amount="31", max_amount="39"))[0] == []


@pytest.mark.asyncio
async def test_every_filter_combines_with_paging(client):
    tok = await _reg(client)
    ids = await _entries(client, tok, [10, 20, 30])
    r = await client.post(f"/accounting/journal-entries/{ids[0]}/void", headers=_h(tok), json={"reason": "typo"})
    assert r.status_code == 200, r.text
    got, data = await _page(client, tok, account="4100", doc_type="manual", status="posted",
                            min_amount="15", max_amount="30", limit=1)
    assert got == [ids[2]] and data["total_entries"] == 2
    got, _ = await _page(client, tok, status="voided", limit=5)
    assert got == [ids[0]]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/accounting/journal", "/accounting/extended-journal"])
@pytest.mark.parametrize("params", [{"limit": 0}, {"limit": 501}, {"limit": -1}, {"offset": -1}])
async def test_a_page_the_api_cannot_cut_is_refused(client, path, params):
    tok = await _reg(client)
    assert (await client.get(path, headers=_h(tok), params=params)).status_code == 422


@pytest.mark.asyncio
async def test_the_extended_journal_pages_the_same_entries(client):
    tok = await _reg(client)
    ids = await _entries(client, tok, [10, 20, 30])
    r = await client.get("/accounting/extended-journal", headers=_h(tok),
                         params={"date_from": "2026-02-01", "date_to": "2026-02-28", "limit": 2})
    assert r.status_code == 200, r.text
    body = r.json()
    assert [e["je_id"] for e in body["entries"]] == [ids[1], ids[2]]
    assert body["total_entries"] == 3 and all("items_status" in e for e in body["entries"])


@pytest.mark.asyncio
async def test_asked_for_one_entry_the_journal_answers_the_page_that_holds_it(client):
    """ACC-013: a back-dated entry sits pages behind the newest; asked for it (`entry`), the
    journal answers with the page it is on, and says where that page starts."""
    tok = await _reg(client)
    ids = await _entries(client, tok, [10, 20, 30, 40, 50])
    got, data = await _page(client, tok, limit=2, entry=ids[0])
    assert got == [ids[0]] and data["offset"] == 4 and data["total_entries"] == 5
    got, data = await _page(client, tok, limit=2, entry=ids[2])
    assert got == [ids[1], ids[2]] and data["offset"] == 2
    # An entry the answer does not hold (another period, or no such entry) leaves the page asked for.
    got, data = await _page(client, tok, limit=2, offset=2, entry="je:not-here")
    assert got == [ids[1], ids[2]] and data["offset"] == 2
    whole, data = await _page(client, tok, entry=ids[0])
    assert whole == ids and "limit" not in data
