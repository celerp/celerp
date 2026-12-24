"""The standing rule (at most one return of a type stands as submitted over any date) holds however
the other return came to stand and over the dates each return was filed with. A return made to
stand by a correction holds its dates against the next correction exactly as a new filing does;
the dates that count are the ones a return was filed with, not the ones the module's calendar
gives its period now; and a correction that keeps a return standing is never refused for meeting
its own dates."""
import pytest

from test_l10n_c_backup_lifecycle import (code_config, real_engine, real_client, zz_modules, data_dir,  # noqa: F401
                                          ui_client, post)
from test_l10n_c_backup_lifecycle import (_authority, _calendar, _prepared_at, _recorded, _recorded_company,  # noqa: F401
                                          _recording, _return_copy, _shown, _lock, MANUAL_RETURN, RETURN)
from test_l10n_c_standing_overlap import _effects, _overlap_refused, _path

_MONTH = {"period": "2026-09", "start": "2026-09-01", "end": "2026-09-30"}
_CASES = [("zzPH", False), ("zzES", False), ("zzPH", True)]


async def _correct(real_client, company, path: str, reference: str, target: str, outcome: str, kind: str = "filed"):
    return await post(real_client, company, f"{path}/record",
                      _recording(await _shown(real_client, company, path), reference, outcome=outcome, kind=kind,
                                 target=target))


async def _standing(real_client, company, *paths) -> dict:
    return {p: (await _shown(real_client, company, p))["submitted"] for p in paths}


@pytest.mark.parametrize("country,copy", _CASES, ids=[f"{c}{'-copy' if k else ''}" for c, k in _CASES])
async def test_a_return_made_standing_by_a_correction_holds_its_dates_against_the_next_one(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority, monkeypatch, country, copy):
    company = await _recorded_company(real_engine, real_client, country)
    quarter = {"zzPH": MANUAL_RETURN, "zzES": RETURN}[country]
    await _prepared_at(real_client, company, quarter)
    q = await _recorded(real_client, company, quarter, "Q-REF", outcome="rejected")
    _calendar(monkeypatch, country, rows=[_MONTH])
    month = _path(quarter, _MONTH["period"])
    await _prepared_at(real_client, company, month)
    m = await _recorded(real_client, company, month, "M-REF", outcome="rejected")
    if copy:
        company = await _return_copy(real_engine, real_client, company, country=country)
    cid = company["company_id"]
    assert await _standing(real_client, company, quarter, month) == {quarter: False, month: False}

    # positive control: nothing stands over September, so the month's correction is taken
    r = await _correct(real_client, company, month, "M-REF", m, "accepted")
    assert r.status_code == 200 and r.json()["result"] == "updated", r.text[:300]
    assert await _standing(real_client, company, quarter, month) == {quarter: False, month: True}
    assert await _lock(real_engine, cid) == "2026-09-30"

    before = await _effects(real_engine, cid, quarter, month)
    r = await _correct(real_client, company, quarter, "Q-REF", q, "accepted")
    assert _overlap_refused(r, _MONTH["period"]), r.text[:300]
    assert await _effects(real_engine, cid, quarter, month) == before, "a refused correction wrote something"
    assert await _standing(real_client, company, quarter, month) == {quarter: False, month: True}


# the other return, and the dates the module's calendar gives the quarter after it was filed
# with 2026-07-01..09-30: (case, other period, other start, other end, quarter moved to, refused)
_MOVED = [
    ("filed-dates-meet", "2026-09", "2026-09-01", "2026-09-30", ("2026-04-01", "2026-06-30"), True),
    ("only-calendar-meets", "2026-06", "2026-06-01", "2026-06-30", ("2026-06-01", "2026-08-31"), False),
]


@pytest.mark.parametrize("case,period,start,end,moved,refused", _MOVED, ids=[c[0] for c in _MOVED])
async def test_a_correction_is_judged_over_the_dates_the_return_was_filed_with(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority, monkeypatch,
        case, period, start, end, moved, refused):
    company = await _recorded_company(real_engine, real_client, "zzPH")
    cid = company["company_id"]
    quarter = MANUAL_RETURN
    await _prepared_at(real_client, company, quarter)
    q = await _recorded(real_client, company, quarter, "Q-REF", outcome="rejected")
    _calendar(monkeypatch, "zzPH", rows=[{"period": period, "start": start, "end": end}],
              moved={quarter.rsplit("/", 1)[1]: {"start": moved[0], "end": moved[1]}})
    other = _path(quarter, period)
    await _prepared_at(real_client, company, other)
    await _recorded(real_client, company, other, "O-REF", outcome="accepted")
    assert await _standing(real_client, company, quarter, other) == {quarter: False, other: True}

    before = await _effects(real_engine, cid, quarter, other)
    r = await _correct(real_client, company, quarter, "Q-REF", q, "accepted")
    if refused:
        assert _overlap_refused(r, period), r.text[:300]
        assert await _effects(real_engine, cid, quarter, other) == before, "a refused correction wrote something"
        assert await _standing(real_client, company, quarter, other) == {quarter: False, other: True}
    else:
        assert r.status_code == 200 and r.json()["result"] == "updated", r.text[:300]
        assert await _standing(real_client, company, quarter, other) == {quarter: True, other: True}
        assert await _lock(real_engine, cid) == "2026-09-30"


async def test_a_correction_that_keeps_a_return_standing_is_never_refused_for_its_own_dates(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority):
    company = await _recorded_company(real_engine, real_client, "zzPH")
    quarter = MANUAL_RETURN
    await _prepared_at(real_client, company, quarter)
    await _recorded(real_client, company, quarter, "Q-REF", outcome="accepted")
    a = await _recorded(real_client, company, quarter, "A-REF", outcome="rejected", kind="amended")
    assert await _standing(real_client, company, quarter) == {quarter: True}
    r = await _correct(real_client, company, quarter, "A-REF", a, "accepted", kind="amended")
    assert r.status_code == 200 and r.json()["result"] == "updated", r.text[:300]
    assert await _standing(real_client, company, quarter) == {quarter: True}
