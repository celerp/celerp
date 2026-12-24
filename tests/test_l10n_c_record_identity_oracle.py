"""Acceptance oracle for a record about a submission the return already holds.

Identity: distinctness is positive evidence only. A held submission that holds no reference or
acknowledgement (filed here by hand, or sent and rejected) is a candidate for a record that states
identifiers, never set aside for lacking them. One candidate whose facts agree is that submission
(no new filed or amended event); one whose facts differ is asked about, naming it, with storage
unchanged; a conflicting identifier held by every candidate, or the person's own choice of another
submission with an acknowledgement of its own, records another submission.

Supplement: a reference or acknowledgement added to a submission sent from here whose operation
already has its answer is kept beside that answer as a supplement; a stated answer that replaces it
is refused with nothing written."""
import json

import pytest

from l10n_c_support import data_dir  # noqa: F401 (fixture)
from l10n_compliance_support import zz_modules  # noqa: F401 (fixture)
from migration_support import code_config, real_client, real_engine  # noqa: F401 (fixture)
from tax_money_support import post
from test_l10n_c_backup_lifecycle import (_recorded_company, _prepared_at, _submission, _recovery, _shown, _storage,  # noqa: F401
                                          _recording, _stated, _held_events, _stored_submission, _run, _authority,
                                          _refused_key, _return_copy, _PATHS, RETURN, SUBMISSION)


def _asks_or_converges(r, before, after, held):
    if r.status_code == 409:
        body = r.json().get("detail") or {}
        assert "err_record_ambiguous" in str(body.get("key", body)), r.text[:300]
        assert held in [h["submission"] for h in body.get("held", [])], r.text[:300]
        assert after == before, "a refused record changed storage"
        return
    assert r.status_code == 200, r.text[:300]
    assert _held_events(after) == _held_events(before), \
        f"information about the held submission became another one: {r.json().get('result')}"


async def _hand_filed(real_client, company, path):
    await _prepared_at(real_client, company, path)
    body, r = await _submission(real_client, company, "file", path,
                                reconciled=(await _recovery(real_client, company, path))["fingerprint"])
    assert r.status_code == 200 and r.json()["operation_id"] is None, r.text[:300]
    return SUBMISSION + body["idempotency_key"]


# held: a hand-filed original (filing action takes no reference: neither identifier known)
@pytest.mark.parametrize("stated,kind", [
    ({"reference": "BIR-REF-1"}, None),                              # page default (amendment)
    ({"reference": "BIR-REF-1"}, "filed"),                           # stated as the original
    ({"reference": "BIR-REF-1", "acknowledgement": "ACK-1"}, None),  # both identifiers, page default
    ({"reference": "BIR-REF-1", "acknowledgement": "ACK-1"}, "filed"),
], ids=["ref-default", "ref-filed", "ref-ack-default", "ref-ack-filed"])
async def test_a_record_about_an_identifierless_held_submission_asks_or_converges(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority, stated, kind):
    path = _PATHS["zzPH"]
    company = await _recorded_company(real_engine, real_client, "zzPH")
    held = await _hand_filed(real_client, company, path)
    cid = company["company_id"]
    shown = await _shown(real_client, company, path)
    before = await _storage(real_engine, cid, path)
    extra = {k: v for k, v in stated.items() if k != "reference"}
    rec = _recording(shown, stated["reference"], kind=kind, **extra)
    if rec["kind"] == "filed":
        rec.pop("amends", None)
    r = await post(real_client, company, f"{path}/record", rec)
    after = await _storage(real_engine, cid, path)
    _asks_or_converges(r, before, after, held)


# held: an amendment sent from here and rejected (a rejection carries no id)
async def test_the_rejection_reference_of_a_sent_amendment_asks_or_converges(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority):
    import celerp_l10n_zzes.compliance as zzes
    path = _PATHS["zzES"]
    company = await _recorded_company(real_engine, real_client, "zzES")
    await _prepared_at(real_client, company, path)
    _, r = await _submission(real_client, company, "file", path,
                             reconciled=(await _recovery(real_client, company, path))["fingerprint"])
    assert r.status_code == 200 and await _run() == 1, r.text[:300]
    zzes.SCRIPT.update({"send": "rejected"})
    try:
        _, r = await _submission(real_client, company, "amend", path,
                                 reconciled=(await _recovery(real_client, company, path))["fingerprint"])
        assert r.status_code == 200 and await _run() == 1, r.text[:300]
    finally:
        zzes.SCRIPT.clear()
    cid = company["company_id"]
    shown = await _shown(real_client, company, path)
    assert shown["authority"]["state"] == "rejected" and len(shown["amendments"]) == 1, shown["authority"]
    held = shown["amendments"][0].get("submission") if isinstance(shown["amendments"][0], dict) else None
    before = await _storage(real_engine, cid, path)
    r = await post(real_client, company, f"{path}/record", _recording(shown, "REJ-NOTICE-1", outcome="rejected"))
    after = await _storage(real_engine, cid, path)
    if r.status_code == 409 and held is None:
        assert after == before
        return
    _asks_or_converges(r, before, after, held)


# held: a hand-filed original; the record states other figures and no choice: it is asked about
async def test_a_record_with_other_figures_than_an_identifierless_held_submission_asks_naming_it(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority):
    path = _PATHS["zzPH"]
    company = await _recorded_company(real_engine, real_client, "zzPH")
    held = await _hand_filed(real_client, company, path)
    cid = company["company_id"]
    shown = await _shown(real_client, company, path)
    before = await _storage(real_engine, cid, path)
    r = await post(real_client, company, f"{path}/record", _recording(shown, "BIR-REF-2", boxes=_stated(shown, 1)))
    after = await _storage(real_engine, cid, path)
    assert r.status_code == 409, r.text[:300]
    body = r.json().get("detail") or {}
    assert "err_record_ambiguous" in str(body.get("key", body)), r.text[:300]
    assert [h["submission"] for h in body.get("held", [])] == [held], r.text[:300]
    assert after == before, "a refused record changed storage"


# control: the person's own choice of another submission, with its own acknowledgement, records it
async def test_a_record_chosen_as_another_submission_with_its_own_acknowledgement_is_recorded(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority):
    path = _PATHS["zzPH"]
    company = await _recorded_company(real_engine, real_client, "zzPH")
    await _hand_filed(real_client, company, path)
    cid = company["company_id"]
    shown = await _shown(real_client, company, path)
    before = await _storage(real_engine, cid, path)
    r = await post(real_client, company, f"{path}/record", _recording(
        shown, "BIR-REF-2", boxes=_stated(shown, 1), target="new", acknowledgement="ACK-2"))
    after = await _storage(real_engine, cid, path)
    assert r.status_code == 200, r.text[:300]
    assert len(_held_events(after)) == len(_held_events(before)) + 1, r.text[:300]


# control: positive distinct evidence still records another submission
async def test_a_record_with_distinct_identifiers_from_every_held_one_is_another_submission(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority):
    path = _PATHS["zzPH"]
    company = await _recorded_company(real_engine, real_client, "zzPH")
    await _prepared_at(real_client, company, path)
    cid = company["company_id"]
    shown = await _shown(real_client, company, path)
    r = await post(real_client, company, f"{path}/record", _recording(shown, "BIR-A", acknowledgement="ACK-A"))
    assert r.status_code == 200, r.text[:300]
    shown = await _shown(real_client, company, path)
    before = await _storage(real_engine, cid, path)
    r = await post(real_client, company, f"{path}/record", _recording(shown, "BIR-B", acknowledgement="ACK-B"))
    after = await _storage(real_engine, cid, path)
    assert r.status_code == 200 and len(_held_events(after)) == len(_held_events(before)) + 1, r.text[:300]


async def _rejected_sent(real_engine, real_client, kind):
    import celerp_l10n_zzes.compliance as zzes
    company = await _recorded_company(real_engine, real_client, "zzES")
    await _prepared_at(real_client, company, RETURN)
    if kind == "amended":
        _, r = await _submission(real_client, company, "file", RETURN,
                                 reconciled=(await _recovery(real_client, company, RETURN))["fingerprint"])
        assert r.status_code == 200 and await _run() == 1, r.text[:300]
    zzes.SCRIPT.update({"send": "rejected"})
    try:
        body, r = await _submission(real_client, company, "file" if kind == "filed" else "amend", RETURN,
                                    reconciled=(await _recovery(real_client, company, RETURN))["fingerprint"])
        assert r.status_code == 200 and await _run() == 1, r.text[:300]
    finally:
        zzes.SCRIPT.clear()
    return company, SUBMISSION + body["idempotency_key"]


# held: a submission sent from here and rejected; the ids a person adds are a supplement
@pytest.mark.parametrize("kind", ["filed", "amended"])
async def test_a_rejected_sent_submission_takes_the_reference_and_acknowledgement_recorded(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority, kind):
    company, held = await _rejected_sent(real_engine, real_client, kind)
    cid = company["company_id"]
    shown = await _shown(real_client, company, RETURN)
    assert shown["authority"]["state"] == "rejected" and not shown["authority"]["ids"], json.dumps(shown["authority"])
    before = await _storage(real_engine, cid, RETURN)
    assert _stored_submission(before, held) is not None
    rec = _recording(shown, "REJ-NOTICE-1", kind=kind, outcome="rejected", acknowledgement="ACK-R", target=held)
    r = await post(real_client, company, f"{RETURN}/record", rec)
    assert r.status_code == 200 and r.json()["result"] == "updated", r.text[:300]
    after = await _storage(real_engine, cid, RETURN)
    stored = _stored_submission(after, held)
    assert stored["supplement"] == {"reference": "REJ-NOTICE-1", "acknowledgement": "ACK-R"}, stored
    assert (await _shown(real_client, company, RETURN))["authority"]["state"] == "rejected", "the answer changed"
    assert _held_events(after) == _held_events(before)


# refusal: a stated answer that replaces the authority's answer is refused with nothing written
async def test_an_answer_that_replaces_a_sent_submission_s_rejection_is_refused_with_nothing_written(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority):
    company, held = await _rejected_sent(real_engine, real_client, "filed")
    cid = company["company_id"]
    shown = await _shown(real_client, company, RETURN)
    before = await _storage(real_engine, cid, RETURN)
    r = await post(real_client, company, f"{RETURN}/record",
                   _recording(shown, "REJ-NOTICE-1", kind="filed", outcome="accepted", target=held))
    assert r.status_code == 409 and "err_record_contradicts" in r.text, r.text[:300]
    assert await _storage(real_engine, cid, RETURN) == before, "a refused record changed storage"


# Two submissions recorded alike but for their references, no acknowledgement on either: naming
# the first while stating the second's reference would leave two submissions indistinguishable,
# so it is asked about naming both with nothing written, in the company and in a restored copy of
# it; the second named, or found by its reference, is the one recorded.
@pytest.mark.parametrize("country", ["zzES", "zzPH"])
async def test_a_named_submission_never_takes_the_identity_of_another_one_recorded(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority, country):
    path = _PATHS[country]
    company = await _recorded_company(real_engine, real_client, country)
    await _prepared_at(real_client, company, path)
    first = _recording(await _shown(real_client, company, path), "REF-A")
    assert (await post(real_client, company, f"{path}/record", first)).json()["result"] == "new"
    second = _recording(await _shown(real_client, company, path), "REF-B", submitted_on=first["submitted_on"])
    r = await post(real_client, company, f"{path}/record", second)
    assert r.status_code == 200 and r.json()["result"] == "new", r.text[:300]
    a, b = SUBMISSION + first["idempotency_key"], SUBMISSION + second["idempotency_key"]

    for held in (company, await _return_copy(real_engine, real_client, company, country=country)):
        cid = held["company_id"]
        shown = await _shown(real_client, held, path)
        before = await _storage(real_engine, cid, path)
        assert {a, b} <= {k for _, k in _held_events(before)}, _held_events(before)
        taking = _recording(shown, "REF-B", submitted_on=first["submitted_on"], target=a)
        r = await post(real_client, held, f"{path}/record", taking)
        assert _refused_key(r, "tax_return.err_record_ambiguous"), r.text[:300]
        assert {h["submission"] for h in r.json()["detail"]["held"]} == {a, b}, r.json()["detail"]
        assert await _storage(real_engine, cid, path) == before, "a refused record changed storage"
        for target in (None, "new", b):
            again = _recording(shown, "REF-B", submitted_on=first["submitted_on"],
                               **({"target": target} if target else {}))
            r = await post(real_client, held, f"{path}/record", again)
            assert r.status_code == 200 and r.json()["result"] == "unchanged", (target, r.text[:300])
        after = await _storage(real_engine, cid, path)
        assert _held_events(after) == _held_events(before)
        assert _stored_submission(after, a)["external"]["reference"] == "REF-A"
        assert _stored_submission(after, b)["external"]["reference"] == "REF-B"
        assert tuple(after[k] for k in ("operations", "sends", "journal", "lock")) == \
            tuple(before[k] for k in ("operations", "sends", "journal", "lock"))
