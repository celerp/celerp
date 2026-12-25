# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Statutory numbering: each period keeps its own counter and a document draws from the period
of its own date; financial-year tokens follow the company's financial year on the calendar its
country pack names; each branch or point of sale draws its own series; an authority range
refuses a number past its end or after it expires; every new numbering setting is checked
where it is saved."""
from __future__ import annotations

from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from celerp_docs.sequences import ending_ranges, next_doc_ref, update_sequence
from company_today_support import freeze
from l10n_b_support import zz_company
from l10n_c_support import FROM, data_dir, first_location, governed, obliged  # noqa: F401 (fixture)
from l10n_compliance_support import zz_modules  # noqa: F401 (fixture)
from tax_money_support import company, doc, finalized, line, ok
from ui.i18n import refusal_text

MONTHLY = "{PREFIX}-{YY}{MM}-{####}"
PERMIT = {"reference": "PTU-0001", "scope": "invoices", "from": FROM, "to": None}
BRANCHES = [{"branch_id": "B1", "location_id": "L1", "pos": "POS-1", "permit": PERMIT},
            {"branch_id": "B2", "location_id": "L2", "pos": "POS-2", "permit": PERMIT}]
OBLIGATION = {"obligation": {"country": "zzPH", "module": "celerp_l10n_zzph", "from": FROM, "to": None},
              "branches": BRANCHES}


def _company(**settings) -> SimpleNamespace:
    return SimpleNamespace(settings=settings)


def _calendar(monkeypatch, country: str, calendar: str) -> None:
    """Give the loaded pack of ``country`` the calendar ``calendar``."""
    import celerp.localization as localization
    loaded = localization.packs()
    monkeypatch.setattr(localization, "packs", lambda: {
        **loaded, country: {**loaded.get(country, {}), "calendar": calendar}})


def _refused_field(call) -> str:
    """The setting a refused numbering change names."""
    from celerp.accounting_roles import Refused
    with pytest.raises(Refused) as refused:
        call()
    return refused.value.detail["params"]["field"]


# ── Numbering day ───────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_numbering_uses_document_date(monkeypatch, client, session):
    freeze(monkeypatch, datetime(2026, 11, 5, 9, 0, tzinfo=timezone.utc))
    co = _company(sequences={"invoice": {"prefix": "INV", "pattern": MONTHLY}})
    assert next_doc_ref(co, "invoice", (), day=date(2026, 11, 5)) == "INV-2611-0001"
    assert next_doc_ref(co, "invoice", (), day=date(2026, 11, 5)) == "INV-2611-0002"
    # A document dated in October draws from October's counter; November's is untouched.
    assert next_doc_ref(co, "invoice", (), day=date(2026, 10, 20)) == "INV-2610-0001"
    assert next_doc_ref(co, "invoice", (), day=date(2026, 11, 6)) == "INV-2611-0003"
    stored = co.settings["sequences"]["invoice"]
    assert not {"next", "year", "month", "day"} & set(stored), stored
    assert sorted(stored["period_counters"].values()) == [2, 4]

    # Undated, the company's own calendar day decides: 18:00 UTC on 31 October is November in Bangkok.
    freeze(monkeypatch, datetime(2026, 10, 31, 18, 0, tzinfo=timezone.utc))
    assert next_doc_ref(_company(timezone="Asia/Bangkok"), "invoice", ()) == "INV-2611-0001"

    # Through finalize: an invoice dated in September is numbered in September.
    auth = await company(session)
    ok(await client.patch("/docs/sequences/invoice", headers=auth["headers"], json={"pattern": MONTHLY}))
    doc_id = await doc(client, auth, "invoice", [line(100)], issue_date="2026-09-15")
    assert (await finalized(client, auth, doc_id))["ref_id"] == "INV-2609-0001"


# ── Year reset and financial-year tokens ────────────────────────────────────────

def test_numbering_year_reset_and_fy_tokens(monkeypatch):
    freeze(monkeypatch, datetime(2026, 12, 31, 9, 0, tzinfo=timezone.utc))
    plain = _company(fiscal_year_start="01-01", sequences={"invoice": {"prefix": "INV", "pattern": "{PREFIX}-{####}"}})
    assert next_doc_ref(plain, "invoice", (), day=date(2026, 12, 31)) == "INV-0001"
    assert next_doc_ref(plain, "invoice", (), day=date(2027, 1, 1)) == "INV-0002"

    # India: the financial year runs April to March.
    india = _company(fiscal_year_start="04-01", localization={"country": "IN"},
                     sequences={"invoice": {"prefix": "INV", "pattern": "{PREFIX}/{FY}/{####}"},
                                "credit_note": {"prefix": "CN", "pattern": "{PREFIX}-{FYYY}-{###}"}})
    assert next_doc_ref(india, "invoice", (), day=date(2026, 3, 31)) == "INV/25/0001"
    assert next_doc_ref(india, "invoice", (), day=date(2026, 4, 1)) == "INV/26/0001"
    assert next_doc_ref(india, "invoice", (), day=date(2026, 3, 30)) == "INV/25/0002"
    assert next_doc_ref(india, "invoice", (), day=date(2027, 3, 31)) == "INV/26/0002"
    assert next_doc_ref(india, "credit_note", (), day=date(2027, 1, 15)) == "CN-2026-001"

    # Ethiopia: the financial year starts on Hamle 1 (8 July), numbered by the Ethiopian year it starts in.
    _calendar(monkeypatch, "zzET", "ethiopian")
    ethiopia = _company(fiscal_year_start="11-01", localization={"country": "zzET"},
                        sequences={"invoice": {"prefix": "INV", "pattern": "{PREFIX}-{FYYY}-{####}"}})
    assert next_doc_ref(ethiopia, "invoice", (), day=date(2026, 7, 7)) == "INV-2017-0001"
    assert next_doc_ref(ethiopia, "invoice", (), day=date(2026, 7, 8)) == "INV-2018-0001"
    assert next_doc_ref(ethiopia, "invoice", (), day=date(2026, 7, 9)) == "INV-2018-0002"
    update_sequence(ethiopia, "invoice", pattern="{PREFIX}/{FY}/{####}")
    assert next_doc_ref(ethiopia, "invoice", (), day=date(2026, 7, 9)) == "INV/18/0003"

    # A financial-year token with no financial year to read is refused where it is saved.
    unset = _company()
    for pattern in ("{PREFIX}/{FY}/{####}", "{PREFIX}/{FYYY}/{####}"):
        assert _refused_field(lambda: update_sequence(unset, "invoice", pattern=pattern)) == "pattern"
    assert "sequences" not in unset.settings


@pytest.mark.asyncio
async def test_fy_token_without_financial_year_refused_through_the_api(client, session):
    from celerp.models.company import Company
    from celerp.services.company_lock import locked_company

    auth = await company(session)
    session.expire_all()
    row = await locked_company(session, auth["company_id"])
    row.settings = {k: v for k, v in (row.settings or {}).items() if k != "fiscal_year_start"}
    await session.commit()
    r = await client.patch("/docs/sequences/invoice", headers=auth["headers"],
                           json={"pattern": "{PREFIX}/{FY}/{####}"})
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["params"]["field"] == "pattern"
    session.expire_all()
    assert "invoice" not in ((await session.get(Company, auth["company_id"])).settings.get("sequences") or {})


# ── BC1: the financial year from core, on the pack's calendar ───────────────────

def test_financial_year_gregorian_calendar():
    from celerp.services.periods import financial_year_start
    india = {"fiscal_year_start": "04-01"}
    assert financial_year_start(date(2026, 3, 31), india, {}) == date(2025, 4, 1)
    assert financial_year_start(date(2026, 4, 1), india, {}) == date(2026, 4, 1)
    assert financial_year_start(date(2026, 4, 1), india, {"calendar": "gregorian"}) == date(2026, 4, 1)
    assert financial_year_start(date(2026, 12, 31), {"fiscal_year_start": "01-01"}, {}) == date(2026, 1, 1)


def test_financial_year_ethiopian_calendar():
    from celerp.services.periods import financial_year_start
    pack = {"calendar": "ethiopian"}
    hamle = {"fiscal_year_start": "11-01", "localization": {"country": "zzET"}}
    # Sene 30 2017 and Hamle 1 2018 (Ethiopian years).
    assert financial_year_start(date(2026, 7, 7), hamle, pack) == date(2025, 7, 8)
    assert financial_year_start(date(2026, 7, 8), hamle, pack) == date(2026, 7, 8)
    # Hamle 1 2016 falls on 8 July 2024 although Ethiopian 2016 began a day later in September.
    assert financial_year_start(date(2024, 7, 8), hamle, pack) == date(2024, 7, 8)
    # A financial year starting on Meskerem 1, the Ethiopian new year.
    meskerem = {"fiscal_year_start": "01-01", "localization": {"country": "zzET"}}
    assert financial_year_start(date(2026, 9, 10), meskerem, pack) == date(2025, 9, 11)
    assert financial_year_start(date(2026, 9, 11), meskerem, pack) == date(2026, 9, 11)
    assert financial_year_start(date(2023, 9, 12), meskerem, pack) == date(2023, 9, 12)


@pytest.mark.asyncio
async def test_pack_calendar_unknown_refuses_numbering(monkeypatch, client, session):
    from celerp.services.periods import CalendarError, financial_year_start
    settings = {"fiscal_year_start": "11-01", "localization": {"country": "zzET"}}
    with pytest.raises(CalendarError) as raised:
        financial_year_start(date(2026, 7, 8), settings, {"calendar": "mayan"})
    assert "zzET" in str(raised.value)

    _calendar(monkeypatch, "zzET", "mayan")
    co = _company(**settings, sequences={"invoice": {"prefix": "INV", "pattern": "{PREFIX}-{FYYY}-{####}"}})
    with pytest.raises(CalendarError):
        next_doc_ref(co, "invoice", (), day=date(2026, 7, 8))
    assert "period_counters" not in co.settings["sequences"]["invoice"]
    # A pattern with no financial-year token never asks the calendar.
    plain = _company(**settings, sequences={"invoice": {"prefix": "INV", "pattern": MONTHLY}})
    assert next_doc_ref(plain, "invoice", (), day=date(2026, 7, 8)) == "INV-2607-0001"

    # Ungoverned issue: refused naming the pack; the draft stays a draft.
    auth = await zz_company(client, session, "zzET", "USD")
    ok(await client.patch("/companies/me/books", headers=auth["headers"], json={"fiscal_year_start": "11-01"}))
    ok(await client.patch("/docs/sequences/invoice", headers=auth["headers"],
                          json={"pattern": "{PREFIX}-{FYYY}-{####}"}))
    doc_id = await doc(client, auth, "invoice", [line(100)])
    r = await client.post(f"/docs/{doc_id}/finalize", headers=auth["headers"])
    assert r.status_code == 422, r.text
    assert "zzET" in refusal_text(r.json()["detail"])
    assert ok(await client.get(f"/docs/{doc_id}", headers=auth["headers"]))["status"] == "draft"


@pytest.mark.asyncio
async def test_pack_calendar_unknown_refuses_governed_issue(monkeypatch, client, session, zz_modules, data_dir):
    _calendar(monkeypatch, "zzET", "mayan")
    auth = await zz_company(client, session, "zzET", "USD")
    found = await governed(client, auth, "zzET")
    location = await first_location(client, auth)
    doc_id = await doc(client, auth, "invoice", [line(100)], from_location_id=location)
    r = await client.post(f"/docs/{doc_id}/finalize", headers=auth["headers"])
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["params"]["reason"] == "calendar"
    assert "zzET" in refusal_text(r.json()["detail"])
    assert ok(await client.get(f"/docs/{doc_id}", headers=auth["headers"]))["status"] == "draft"
    ops = ok(await client.get("/compliance/operations", headers=auth["headers"]))
    assert not [o for o in ops if o.get("document_id") == doc_id], (found, ops)


# ── Branch series and authority ranges ──────────────────────────────────────────

def _range_refusal(call) -> dict:
    with pytest.raises(HTTPException) as refused:
        call()
    assert refused.value.status_code == 409
    return refused.value.detail


@pytest.mark.asyncio
async def test_branch_series_and_authority_range(monkeypatch, client, session, zz_modules):
    freeze(monkeypatch, datetime(2026, 11, 5, 9, 0, tzinfo=timezone.utc))
    co = _company(fiscal_year_start="01-01", tax_compliance=OBLIGATION,
                  sequences={"invoice": {"prefix": "INV", "pattern": "{PREFIX}-{####}"}})
    update_sequence(co, "invoice", branch_series={"B1": "{PREFIX}-A-{####}", "B2": "{PREFIX}-B-{####}"})
    day = date(2026, 11, 5)
    assert next_doc_ref(co, "invoice", (), day=day, branch="B1") == "INV-A-0001"
    assert next_doc_ref(co, "invoice", (), day=day, branch="B2") == "INV-B-0001"
    assert next_doc_ref(co, "invoice", (), day=day, branch="B1") == "INV-A-0002"
    assert next_doc_ref(co, "invoice", (), day=day) == "INV-0001"
    assert {"invoice@B1", "invoice@B2"} <= set(co.settings["sequences"])

    # B1's range ends at 3; B2's starts at 5 and expires at the end of November.
    update_sequence(co, "invoice", authority_range={
        "invoice@B1": {"from": 1, "to": 3, "expires": "2027-06-30", "reference": "ATP-A"},
        "invoice@B2": {"from": 5, "to": 9, "expires": "2026-11-30", "reference": "ATP-B"}})
    assert next_doc_ref(co, "invoice", (), day=day, branch="B1") == "INV-A-0003"
    ended = _range_refusal(lambda: next_doc_ref(co, "invoice", (), day=day, branch="B1"))
    assert ended["params"]["series"] == "invoice@B1" and "ATP-A" in refusal_text(ended)
    assert next_doc_ref(co, "invoice", (), day=date(2026, 11, 30), branch="B2") == "INV-B-0005"
    expired = _range_refusal(lambda: next_doc_ref(co, "invoice", (), day=date(2026, 12, 1), branch="B2"))
    assert expired["params"]["series"] == "invoice@B2" and "ATP-B" in refusal_text(expired)

    # Every V5 and V6 case is refused naming the setting, and nothing is saved.
    good = {"from": 1, "to": 100, "expires": "2027-06-30", "reference": "ATP-1"}
    v5 = [{"invoice": {**good, "from": 0}}, {"invoice": {**good, "from": 10, "to": 9}},
          {"invoice": {**good, "expires": "2027-13-40"}}, {"invoice": {**good, "reference": ""}},
          {"invoice": {**good, "reference": "R" * 101}},
          {"invoice": good, "invoice@B1": {**good, "from": 50, "to": 150, "reference": "ATP-2"}}]
    v6 = [({"branch_series": {"B9": "{PREFIX}-C-{####}"}}, "branch_series"),
          ({"branch_series": {"B1": "{PREFIX}-{BAD}-{####}"}}, "branch_series"),
          ({"branch_series": {"B1": "{PREFIX}-A"}}, "branch_series")]
    before = co.settings["sequences"]
    for ranges in v5:
        assert _refused_field(lambda: update_sequence(co, "invoice", authority_range=ranges)) == "authority_range"
    for change, field in v6:
        assert _refused_field(lambda: update_sequence(co, "invoice", **change)) == field
    no_year = _company(tax_compliance=OBLIGATION)
    assert _refused_field(lambda: update_sequence(
        no_year, "invoice", branch_series={"B1": "{PREFIX}/{FY}/{####}"})) == "branch_series"
    assert co.settings["sequences"] == before

    # A governed series never moves back to or below a number it gave; an ungoverned one may.
    for _ in range(3):
        next_doc_ref(co, "invoice", (), day=day)
    assert _refused_field(lambda: update_sequence(co, "invoice", next_num=4)) == "next"
    assert _refused_field(lambda: update_sequence(co, "invoice", next_num=2)) == "next"
    update_sequence(co, "invoice", next_num=5)
    assert next_doc_ref(co, "invoice", (), day=day) == "INV-0005"
    free = _company(sequences={"invoice": {"prefix": "INV", "pattern": "{PREFIX}-{####}"}})
    for _ in range(3):
        next_doc_ref(free, "invoice", (), day=day)
    update_sequence(free, "invoice", next_num=2)
    assert next_doc_ref(free, "invoice", (), day=day) == "INV-0002"

    # Through the numbering API: a branch series saves, every V5 and V6 case answers 422 naming the setting.
    auth = await zz_company(client, session, "zzPH", "USD")
    await obliged(client, auth, "zzPH")
    location = await first_location(client, auth)
    r = await client.post("/compliance/branches", headers=auth["headers"],
                          json={"location_id": location, "pos": "POS-1", "permit": PERMIT})
    assert r.status_code == 200, r.text
    branch = r.json()["branch_id"]
    r = await client.patch("/docs/sequences/invoice", headers=auth["headers"],
                           json={"branch_series": {branch: "{PREFIX}-A-{####}"}})
    assert r.status_code == 200, r.text
    api_v5 = [{k.replace("B1", branch): v for k, v in ranges.items()} for ranges in v5]
    api_v6 = [({"branch_series": {"B9": "{PREFIX}-C-{####}"}}, "branch_series"),
              ({"branch_series": {branch: "{PREFIX}-{BAD}-{####}"}}, "branch_series")]
    for body, field in [*[({"authority_range": ranges}, "authority_range") for ranges in api_v5], *api_v6]:
        r = await client.patch("/docs/sequences/invoice", headers=auth["headers"], json=body)
        assert r.status_code == 422, (body, r.text)
        assert r.json()["detail"]["params"]["field"] == field, (body, r.text)


RANGE = {"invoice": {"from": 1, "to": 100, "expires": "2026-12-20", "reference": "ATP-1"}}


@pytest.fixture
def _in_range(monkeypatch):
    """Today is a day inside ``RANGE``, so a setting saved without a day is not past its expiry."""
    freeze(monkeypatch, datetime(2026, 11, 5, 9, 0, tzinfo=timezone.utc))


def _number(ref: str) -> int:
    return int(ref.rsplit("-", 1)[1])


def test_an_authority_range_gives_each_number_once_across_periods(_in_range):
    """A series holding an authority range keeps counting through a new period of a pattern that
    starts each period at 1, and the range's numbers left are counted from what it gave in all of them."""
    co = _company(timezone="UTC", sequences={"invoice": {"prefix": "INV", "pattern": MONTHLY}})
    update_sequence(co, "invoice", authority_range=RANGE)
    given = [next_doc_ref(co, "invoice", (), day=date(2026, 11, 5)) for _ in range(2)]
    given.append(next_doc_ref(co, "invoice", (), day=date(2026, 12, 1)))
    assert [_number(ref) for ref in given] == [1, 2, 3], given
    assert [r["left"] for r in ending_ranges(co.settings, date(2026, 12, 2))] == [97]
    assert _number(next_doc_ref(co, "invoice", (), day=date(2026, 11, 20))) == 4  # an earlier period's date too


def test_an_authority_range_gives_each_number_once_across_a_pattern_change(_in_range):
    co = _company(timezone="UTC", sequences={"invoice": {"prefix": "INV", "pattern": "{PREFIX}-{####}"}})
    update_sequence(co, "invoice", authority_range=RANGE)
    given = [next_doc_ref(co, "invoice", (), day=date(2026, 11, 5)) for _ in range(2)]
    update_sequence(co, "invoice", pattern="{PREFIX}-{YYYY}-{####}")
    after = next_doc_ref(co, "invoice", (), day=date(2026, 11, 6))
    assert ([_number(ref) for ref in given], after) == ([1, 2], "INV-2026-0003")


def test_an_authority_range_counts_only_the_numbers_it_gave(_in_range):
    """Numbers a series gave before a range, in another period or under an earlier range, never
    move the range: it starts at its own first number, with no number skipped."""
    co = _company(timezone="UTC", sequences={"invoice": {"prefix": "INV", "pattern": MONTHLY}})
    for _ in range(5):
        next_doc_ref(co, "invoice", (), day=date(2026, 11, 5))
    update_sequence(co, "invoice", authority_range=RANGE, day=date(2026, 12, 1))
    assert _number(next_doc_ref(co, "invoice", (), day=date(2026, 12, 1))) == 1
    later = {"invoice": {**RANGE["invoice"], "from": 200, "to": 300, "reference": "ATP-2"}}
    update_sequence(co, "invoice", authority_range=later, day=date(2026, 12, 1))
    assert [_number(next_doc_ref(co, "invoice", (), day=date(2026, 12, d))) for d in (1, 2)] == [200, 201]
    update_sequence(co, "invoice", authority_range={"invoice": {**RANGE["invoice"], "from": 10}}, day=date(2026, 12, 2))
    assert _number(next_doc_ref(co, "invoice", (), day=date(2026, 12, 2))) == 10
    # The range's end or expiry changing keeps its place.
    update_sequence(co, "invoice", authority_range={"invoice": {**RANGE["invoice"], "from": 10, "to": 500}})
    assert _number(next_doc_ref(co, "invoice", (), day=date(2026, 12, 3))) == 11
