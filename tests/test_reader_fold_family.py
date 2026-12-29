"""The decision table of celerp/compliance/returns.py::_reconcile @RECORD-SUPPLEMENT-ANSWERED: what
the historical record of a return (``_every_submission``) says of a submission, read beside the
projection's stored submission, over the restore routes (the same company is the control), the
fact corrected, the order of the correction against the replacement and the copy, an identical
restatement and a correction back, a supplement on a submission sent from here, and a carried
operation's submission. Every value is read from storage, never through the record request's
verdict alone."""
import uuid

import pytest

from test_l10n_c_backup_lifecycle import (_authority, _run, code_config, data_dir, governed, maker, real_client,  # noqa: F401
                                          real_engine, zz_modules, post)
from test_l10n_c_backup_lifecycle import (RETURN, SUBMISSION, _PATHS, _governed_company, _prepared, _prepared_at,
                                          _recorded, _recorded_company, _recording, _return_copy, _shown, _storage,
                                          _stored_submission)
from test_l10n_c_record_identity_oracle import _rejected_sent
from test_reader_fold_challenge import ROUTES, _READ, _reader_row, _route


def _ref(value: str) -> str:
    from celerp.compliance.returns import canonical_reference

    return canonical_reference(value)


async def _projection(real_engine, company, submission) -> dict | None:
    return _stored_submission(await _storage(real_engine, company["company_id"], _PATHS["zzES"]), submission)


@pytest.mark.parametrize("route", ROUTES)
async def test_a_reference_corrected_before_the_copy_reads_alike_once_replaced_in_the_copy(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority, route):
    """Corrected in the company, copied, then replaced in the copy."""
    path = _PATHS["zzES"]
    company = await _recorded_company(real_engine, real_client, "zzES")
    await _prepared_at(real_client, company, path)
    rejected = await _recorded(real_client, company, path, "REJ-1", kind="filed", outcome="rejected")
    body = _recording(await _shown(real_client, company, path), "REJ-2", kind="filed", outcome="rejected", target=rejected)
    r = await post(real_client, company, f"{path}/record", body)
    assert r.status_code == 200 and r.json()["result"] == "updated", r.text[:300]
    company = await _route(real_engine, real_client, company, route)
    held = await _projection(real_engine, company, rejected)
    assert (held["authority"]["state"], held["external"]["reference"], len(held["corrections"])) == ("rejected", "REJ-2", 1)
    expected = {"outcome": "rejected", "reference": "REJ-2", "references": [_ref("REJ-2")], "revision": 1}
    assert {k: (await _reader_row(real_engine, company, rejected))[k] for k in _READ} == expected
    await _recorded(real_client, company, path, "FIL-9", kind="filed")
    assert await _projection(real_engine, company, rejected) is None
    after = await _reader_row(real_engine, company, rejected)
    assert ({k: after[k] for k in _READ}, after["stored"], after["unresolved"]) == (expected, False, False), after


@pytest.mark.parametrize("route", ["portable copy", "copy of a copy"])
async def test_a_copy_reads_a_submission_corrected_and_replaced_before_it_as_the_company_did(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority, route):
    """Corrected and replaced in the company, then copied: the copy's record of it is the company's."""
    path = _PATHS["zzES"]
    company = await _recorded_company(real_engine, real_client, "zzES")
    await _prepared_at(real_client, company, path)
    original = await _recorded(real_client, company, path, "ORG-1", kind="filed")
    body = _recording(await _shown(real_client, company, path), "ORG-1", kind="filed", outcome="rejected", target=original)
    r = await post(real_client, company, f"{path}/record", body)
    assert r.status_code == 200 and r.json()["result"] == "updated", r.text[:300]
    await _recorded(real_client, company, path, "FIL-9", kind="filed")
    there = await _reader_row(real_engine, company, original)
    assert (there["outcome"], there["reference"], there["references"], there["revision"], there["stored"]) == (
        "rejected", "ORG-1", [_ref("ORG-1")], 1, False), there
    copy = await _route(real_engine, real_client, company, route)
    here = await _reader_row(real_engine, copy, original)
    assert {k: here[k] for k in (*_READ, "stored", "unresolved")} == {k: there[k] for k in (*_READ, "stored", "unresolved")}


@pytest.mark.parametrize("route", ROUTES)
async def test_a_replaced_submission_restated_alike_is_unchanged_and_corrected_back_holds_only_the_first(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority, route):
    path = _PATHS["zzES"]
    company = await _recorded_company(real_engine, real_client, "zzES")
    await _prepared_at(real_client, company, path)
    rejected = await _recorded(real_client, company, path, "REJ-1", kind="filed", outcome="rejected")
    await _recorded(real_client, company, path, "FIL-9", kind="filed")
    company = await _route(real_engine, real_client, company, route)

    async def stating(reference):
        body = _recording(await _shown(real_client, company, path), reference, kind="filed", outcome="rejected",
                          target=rejected)
        r = await post(real_client, company, f"{path}/record", body)
        assert r.status_code == 200, r.text[:300]
        return r.json()["result"], await _reader_row(real_engine, company, rejected)

    result, corrected = await stating("REJ-2")
    assert (result, corrected["references"], corrected["revision"]) == ("updated", [_ref("REJ-2")], 1), corrected
    result, again = await stating("REJ-2")
    assert (result, again) == ("unchanged", corrected)
    result, back = await stating("REJ-1")
    assert (result, back["outcome"], back["reference"], back["references"], back["revision"], back["stored"]) == (
        "updated", "rejected", "REJ-1", [_ref("REJ-1")], 2, False), back


@pytest.mark.parametrize("route", ROUTES)
async def test_an_acknowledgement_added_to_a_sent_submission_reads_whether_it_is_stored_or_not(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority, route):
    """A submission sent from here and rejected, an acknowledgement added beside it, then replaced
    (same company) or dropped by the restore (a copy): its record keeps the acknowledgement and the
    authority's answer."""
    company, held = await _rejected_sent(real_engine, real_client, "filed")
    body = _recording(await _shown(real_client, company, RETURN), "REJ-NOTICE", kind="filed", outcome="rejected",
                      acknowledgement="ACK-1", target=held)
    r = await post(real_client, company, f"{RETURN}/record", body)
    assert r.status_code == 200 and r.json()["result"] == "updated", r.text[:300]
    stored = await _projection(real_engine, company, held)
    assert (stored["supplement"]["acknowledgement"], stored["authority"]["state"]) == ("ACK-1", "rejected"), stored
    expected = {"acknowledgement": _ref("ACK-1"), "outcome": "rejected", "reference": "REJ-NOTICE",
                "references": [_ref("REJ-NOTICE")], "revision": 1, "provenance": "electronic"}
    row = await _reader_row(real_engine, company, held)
    assert ({k: row[k] for k in expected}, row["stored"]) == (expected, True), row
    if route == "same company":
        await _recorded(real_client, company, RETURN, "FIL-9", kind="filed")
    else:
        company = await _route(real_engine, real_client, company, route)
    assert await _projection(real_engine, company, held) is None
    row = await _reader_row(real_engine, company, held)
    assert ({k: row[k] for k in expected}, row["stored"], row["unresolved"]) == (expected, False, False), row


@pytest.mark.parametrize("route", ["portable copy", "copy of a copy"])
async def test_a_carried_submission_reads_unanswered_in_the_record_and_the_projection_alike(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority, route):
    """A filing the authority never answered, carried by the restore to the copy's own operation."""
    company = await _governed_company(real_engine, real_client, "zzES")
    key = uuid.uuid4().hex
    r = await post(real_client, company, f"{RETURN}/file", {"idempotency_key": key, "digest": await _prepared(real_client, company)})
    assert r.status_code == 200, r.text
    source = r.json()["operation_id"]
    copy = await _route(real_engine, real_client, company, route)
    storage = await _storage(real_engine, copy["company_id"], RETURN)
    held = _stored_submission(storage, SUBMISSION + key)
    assert held is not None and "authority" not in held, held
    assert held["operation_id"] != source and held["restored_from"] == source, held
    assert (held["operation_id"], "outcome_unknown") in {(o[0], o[2]) for o in storage["operations"]}, storage["operations"]
    row = await _reader_row(real_engine, copy, SUBMISSION + key)
    assert (row["operation_id"], row["outcome"], row["unresolved"], row["stored"], row["revision"]) == (
        held["operation_id"], "outcome_unknown", True, True, 0), row
