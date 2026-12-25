"""Acceptance cells for celerp/compliance/returns.py::_reconcile @RECORD-SUPPLEMENT-ANSWERED that the
recovery files leave open: a reference corrected while the return still stores the submission and
replaced afterwards, and the refused cell (an outcome stated anew for a submission the return no
longer stores). Owner 12-21 15:17 sec 4, 6, 8 and 12-23 07:31 sec 1-2: a correction reads alike from
the projection and the historical reader in every route, and replacing a submission changes nothing
of what the record says about it. The same-company route is the control."""
import pytest

from test_l10n_c_backup_lifecycle import (_authority, _run, code_config, data_dir, governed, maker, real_client,  # noqa: F401
                                          real_engine, zz_modules, post)
from test_l10n_c_backup_lifecycle import (_PATHS, _prepared_at, _recorded, _recorded_company, _recording,
                                          _return_copy, _shown, _storage, _stored_submission)

ROUTES = ["same company", "portable copy", "copy of a copy"]
_READ = ("outcome", "reference", "references", "revision")


async def _route(real_engine, real_client, company, route):
    for _ in range({"same company": 0, "portable copy": 1, "copy of a copy": 2}[route]):
        company = await _return_copy(real_engine, real_client, company, country="zzES")
    return company


async def _reader_row(real_engine, company, submission):
    import uuid

    from celerp.compliance import returns
    from celerp.models.company import Company

    async with maker(real_engine)() as s:
        row = await s.get(Company, uuid.UUID(str(company["company_id"])))
        ret = await returns.resolve(s, row, "303", "2026-3T", live=False)
        rows = await returns._every_submission(s, row.id, ret)
    return next(r for r in rows if r["submission"] == submission)


@pytest.mark.parametrize("route", ROUTES)
async def test_a_reference_corrected_while_stored_reads_alike_after_it_is_replaced(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority, route):
    from celerp.compliance.returns import canonical_reference

    path = _PATHS["zzES"]
    company = await _recorded_company(real_engine, real_client, "zzES")
    await _prepared_at(real_client, company, path)
    rejected = await _recorded(real_client, company, path, "REJ-1", kind="filed", outcome="rejected")
    company = await _route(real_engine, real_client, company, route)
    body = _recording(await _shown(real_client, company, path), "REJ-2", kind="filed", outcome="rejected", target=rejected)
    r = await post(real_client, company, f"{path}/record", body)
    assert r.status_code == 200 and r.json()["result"] == "updated", r.text[:300]
    held = _stored_submission(await _storage(real_engine, company["company_id"], path), rejected)
    assert held is not None
    projection = (held["authority"]["state"], held["external"]["reference"], held["authority"]["ids"]["reference"])
    assert projection == ("rejected", "REJ-2", "REJ-2"), held
    before = await _reader_row(real_engine, company, rejected)
    await _recorded(real_client, company, path, "FIL-9", kind="filed")
    assert _stored_submission(await _storage(real_engine, company["company_id"], path), rejected) is None
    after = await _reader_row(real_engine, company, rejected)
    print("PROBE corrected-then-replaced", route, [before[k] for k in _READ], [after[k] for k in _READ])
    assert (after["outcome"], after["reference"], after["references"], after["revision"], after["stored"]) == (
        "rejected", "REJ-2", [canonical_reference("REJ-2")], 1, False), after
    assert {k: after[k] for k in _READ} == {k: before[k] for k in _READ}


@pytest.mark.parametrize("route", ROUTES)
async def test_an_outcome_stated_anew_for_a_replaced_submission_is_refused_and_leaves_its_record(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority, route):
    path = _PATHS["zzES"]
    company = await _recorded_company(real_engine, real_client, "zzES")
    await _prepared_at(real_client, company, path)
    rejected = await _recorded(real_client, company, path, "REJ-1", kind="filed", outcome="rejected")
    await _recorded(real_client, company, path, "FIL-9", kind="filed")
    company = await _route(real_engine, real_client, company, route)
    cid = company["company_id"]
    start, row = await _storage(real_engine, cid, path), await _reader_row(real_engine, company, rejected)
    body = _recording(await _shown(real_client, company, path), "REJ-1", kind="filed", outcome="accepted", target=rejected)
    r = await post(real_client, company, f"{path}/record", body)
    assert r.status_code == 409, r.text[:300]
    assert (await _storage(real_engine, cid, path))["events"] == start["events"]
    assert await _reader_row(real_engine, company, rejected) == row
    # Positive control: the same submission still takes a reference correction in this route.
    body = _recording(await _shown(real_client, company, path), "REJ-2", kind="filed", outcome="rejected", target=rejected)
    r = await post(real_client, company, f"{path}/record", body)
    assert r.status_code == 200 and r.json()["result"] == "updated", r.text[:300]
