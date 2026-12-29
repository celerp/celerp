"""Recovery proof (DIAGNOSIS-20261224-0612) for celerp/compliance/returns.py::_reconcile @RECORD-SUPPLEMENT-ANSWERED.

Asserts on the cause, not the symptom: the historical reader's own row
(celerp/compliance/returns.py::_every_submission) for a submission the return no longer stores,
after a person corrected it, in the company that recorded it and in restored copies. The owner's
contract (12-21 15:17 sec 4, 6, 8; 12-23 07:31 sec 1-2): a corrected outcome or reference reads
alike from the projection, the reconstructed historical submission and the effective answer,
whatever restore it passed. The same-company route is the control."""
import pytest

from test_l10n_c_backup_lifecycle import (_authority, _run, code_config, data_dir, governed, maker, real_client,  # noqa: F401
                                          real_engine, zz_modules, post)
from test_l10n_c_backup_lifecycle import (_PATHS, _recorded, _recorded_company, _prepared_at, _recording,
                                          _return_copy, _shown, _storage, _stored_submission)

ROUTES = ["same company", "portable copy", "copy of a copy"]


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
async def test_the_reader_row_of_a_replaced_submission_carries_its_corrected_outcome(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority, route):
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
    row = await _reader_row(real_engine, company, original)
    print("PROBE reader outcome", route, row["outcome"], row["references"], row["revision"])
    assert (row["outcome"], row["stored"], row["revision"]) == ("rejected", False, 1), row


@pytest.mark.parametrize("route", ROUTES)
async def test_the_reader_row_of_a_replaced_submission_holds_only_its_corrected_reference(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority, route):
    from celerp.compliance.returns import canonical_reference

    path = _PATHS["zzES"]
    company = await _recorded_company(real_engine, real_client, "zzES")
    await _prepared_at(real_client, company, path)
    rejected = await _recorded(real_client, company, path, "REJ-1", outcome="rejected")
    await _recorded(real_client, company, path, "FIL-9", kind="filed")
    company = await _route(real_engine, real_client, company, route)
    body = _recording(await _shown(real_client, company, path), "REJ-2", kind="filed", outcome="rejected", target=rejected)
    r = await post(real_client, company, f"{path}/record", body)
    assert r.status_code == 200 and r.json()["result"] == "updated", r.text[:300]
    row = await _reader_row(real_engine, company, rejected)
    print("PROBE reader reference", route, row["reference"], row["references"], row["outcome"])
    assert (row["reference"], row["references"], row["outcome"]) == ("REJ-2", [canonical_reference("REJ-2")], "rejected"), row
