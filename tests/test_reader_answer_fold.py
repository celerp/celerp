"""Recovery proof (DIAGNOSIS-20261224-0144) for celerp/compliance/returns.py::_reconcile @RECORD-SUPPLEMENT-ANSWERED.

DECISION-TABLE over the axis neither earlier attempt reached: where the answer the historical reader
holds for a submission comes from. A recorded submission (zzES: it has an operation) is corrected and
is, or becomes, one the return no longer stores; the record is then read back by an identical
restatement and by a correction back to the first value. Owner 12-23 07:31 sec 1-2 and 12-21 15:17
sec 4, 6, 8: repeated recording converges on one accurate record irrespective of restoration history;
newer human-recorded information supersedes older. So every route (the company that recorded it, a
portable copy, a copy of that copy) answers alike. Expectations are the contract's, not the code's."""
import pytest

from test_l10n_c_backup_lifecycle import (_authority, _run, code_config, data_dir, governed, maker, real_client,  # noqa: F401
                                          real_engine, zz_modules, post)
from test_l10n_c_backup_lifecycle import (_PATHS, _held_events, _prepared_at, _recorded, _recorded_company, _recording,
                                          _return_copy, _shown, _storage, _stored_submission)

ROUTES = ["same company", "portable copy", "copy of a copy"]


async def _route(real_engine, real_client, company, route):
    for _ in range({"same company": 0, "portable copy": 1, "copy of a copy": 2}[route]):
        company = await _return_copy(real_engine, real_client, company, country="zzES")
    return company


@pytest.mark.parametrize("route", ROUTES)
async def test_an_outcome_corrected_then_replaced_reads_as_corrected(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority, route):
    """Row: outcome corrected (accepted -> rejected) after the copy, then replaced; identical restatement."""
    path = _PATHS["zzES"]
    company = await _recorded_company(real_engine, real_client, "zzES")
    await _prepared_at(real_client, company, path)
    original = await _recorded(real_client, company, path, "ORG-1", kind="filed")
    company = await _route(real_engine, real_client, company, route)
    body = _recording(await _shown(real_client, company, path), "ORG-1", kind="filed", outcome="rejected", target=original)
    r = await post(real_client, company, f"{path}/record", body)
    assert r.status_code == 200 and r.json()["result"] == "updated", r.text[:300]
    await _recorded(real_client, company, path, "FIL-9", kind="filed")
    assert _stored_submission(await _storage(real_engine, company["company_id"], path), original) is None
    seen = []
    for extra in ({}, {"target": original}):
        body = _recording(await _shown(real_client, company, path), "ORG-1", kind="filed", outcome="rejected", **extra)
        r = await post(real_client, company, f"{path}/record", body)
        seen.append((r.status_code, r.json().get("result") if r.status_code == 200 else str(r.json().get("detail"))[:160]))
    print("PROBE outcome", route, seen)
    assert seen == [(200, "unchanged"), (200, "unchanged")], seen


@pytest.mark.parametrize("route", ROUTES)
async def test_a_replaced_record_s_reference_corrected_back_is_updated(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority, route):
    """Row: replaced before the copy, reference corrected REJ-1 -> REJ-2 -> REJ-1 -> REJ-2 in it."""
    path = _PATHS["zzES"]
    company = await _recorded_company(real_engine, real_client, "zzES")
    await _prepared_at(real_client, company, path)
    rejected = await _recorded(real_client, company, path, "REJ-1", outcome="rejected")
    await _recorded(real_client, company, path, "FIL-9", kind="filed")
    company = await _route(real_engine, real_client, company, route)
    cid = company["company_id"]
    start = await _storage(real_engine, cid, path)
    assert _stored_submission(start, rejected) is None
    results = []
    for reference in ("REJ-2", "REJ-1", "REJ-2"):
        body = _recording(await _shown(real_client, company, path), reference, kind="filed", outcome="rejected",
                          target=rejected)
        r = await post(real_client, company, f"{path}/record", body)
        assert r.status_code == 200, r.text[:300]
        results.append(r.json()["result"])
    end = await _storage(real_engine, cid, path)
    assert _held_events(end) == _held_events(start)
    print("PROBE reference", route, results)
    assert results == ["updated", "updated", "updated"], results
