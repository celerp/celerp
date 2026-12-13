# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""ACC-013: posting a manual journal entry lands on the journal with that entry on screen
and marked, whether the form was opened from the journal (carrying its range) or directly,
and however far back the entry's date is."""
from __future__ import annotations

import re
import uuid
from datetime import date, timedelta
from urllib.parse import parse_qs, urlsplit

import pytest

from ui.api_client import _flatten_company
from ui.routes.reports import _resolve_preset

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


async def test_an_entry_dated_this_fiscal_year_lands_on_the_journal_default_view(owner_ui):
    """Opened directly with an entry inside This FY, the journal's own default already holds it:
    the redirect names no range, so the reader lands on This FY, the entry's row marked."""
    company = _flatten_company((await owner_ui.api.get("/companies/me")).json())
    fy_from, fy_to = _resolve_preset("this_fy", company)
    query, body = await _post_and_follow(owner_ui, _form(fy_from, "This year adjustment"))
    assert "from" not in query and "to" not in query and query.get("entry"), query
    assert re.search(r'<a href="/accounting\?preset=this_fy[^"]*" class="preset-btn preset-btn--active', body)
    assert "This year adjustment" in _posted_row(body)


async def test_an_entry_posted_from_the_journal_keeps_its_range_widened_to_the_date(owner_ui):
    """Opened from the journal's New entry button the form carries the journal's range; the
    landing keeps it, widened only as far as the entry's date."""
    query, body = await _post_and_follow(owner_ui, _form(
        "2026-03-10", "Carried range entry", date_from="2026-04-01", date_to="2026-06-30"))
    assert (query["from"], query["to"]) == ("2026-03-10", "2026-06-30"), query
    assert "Carried range entry" in _posted_row(body)


async def test_a_failed_company_read_posts_nothing_and_keeps_the_form(owner_ui, monkeypatch):
    """Opened directly, the landing needs the company's This FY window. It is read before the
    entry posts, so a failed read refuses the post on the form with what was typed kept: never
    an error page for an entry that did post."""
    from ui import api_client
    from ui.api_client import APIError
    from ui.i18n import t

    async def unreadable(token):
        raise APIError(503, "company store unavailable")

    monkeypatch.setattr(api_client, "get_company", unreadable)
    ts = (date.today() - timedelta(days=400)).isoformat()
    r = await owner_ui.post("/accounting/journal/new", data=_form(ts, "Unconfirmed adjustment"))
    assert r.status_code == 200, r.text
    assert t("error.company_settings_unavailable") in r.text.replace("&#x27;", "'")
    assert 'value="Unconfirmed adjustment"' in r.text
    monkeypatch.undo()
    journal = (await owner_ui.api.get("/accounting/journal")).json()
    assert not [e for e in journal["entries"] if e.get("memo") == "Unconfirmed adjustment"]
