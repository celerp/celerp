# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""ACC-013: posting a manual journal entry lands on the journal with that entry on screen
and marked, whether the form was opened from the journal (carrying its range) or directly,
and however far back the entry's date is."""
from __future__ import annotations

import uuid
from datetime import date, timedelta
from urllib.parse import parse_qs, urlsplit

import pytest

pytestmark = pytest.mark.asyncio


def _form(ts: str, memo: str, **extra) -> dict:
    return {"ts": ts, "memo": memo, "idempotency_token": uuid.uuid4().hex,
            "account_0": "6200", "debit_0": "7", "credit_0": "",
            "account_1": "1111", "debit_1": "", "credit_1": "7", **extra}


async def _post_and_follow(ui, form: dict) -> tuple[dict, str]:
    r = await ui.post("/accounting/journal/new", data=form)
    assert r.status_code == 303, r.text
    location = r.headers["location"]
    query = {k: v[0] for k, v in parse_qs(urlsplit(location).query).items()}
    page = await ui.get(location.split("#")[0])
    assert page.status_code == 200, page.text
    return query, page.text


def _posted_row(body: str) -> str:
    start = body.find('id="journal-posted-entry"')
    assert start != -1, "no row is marked as the entry just posted"
    return body[start:body.find("</tr>", start)]


async def test_a_prior_year_entry_posted_from_the_form_opened_directly_is_on_screen(owner_ui):
    """Opened directly the form carries no range, and the journal's own default is this fiscal
    year: the redirect names a range that holds the entry, so it is not lost behind the default."""
    ts = (date.today() - timedelta(days=400)).isoformat()
    query, body = await _post_and_follow(owner_ui, _form(ts, "Prior year adjustment"))
    assert "Prior year adjustment" in _posted_row(body)
    assert query["from"] <= ts <= query["to"] and query.get("entry"), query


async def test_an_entry_posted_from_the_journal_keeps_its_range_widened_to_the_date(owner_ui):
    """Opened from the journal's New entry button the form carries the journal's range; the
    landing keeps it, widened only as far as the entry's date."""
    query, body = await _post_and_follow(owner_ui, _form(
        "2026-03-10", "Carried range entry", date_from="2026-04-01", date_to="2026-06-30"))
    assert (query["from"], query["to"]) == ("2026-03-10", "2026-06-30"), query
    assert "Carried range entry" in _posted_row(body)
