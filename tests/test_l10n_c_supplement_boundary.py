"""What a person recorded beside a submission made from here (its supplement) is human evidence:
a later statement naming the submission replaces it, keeping the earlier value in its
corrections. The authority's own ids, the frozen figures and the day stay refused, also when the
same statement corrects a supplement value, and a refusal writes nothing. An amendment sent
after a corrected acknowledgement cites the corrected one."""
import datetime

import pytest

from celerp.services.business_time import business_today
from test_l10n_c_backup_lifecycle import (code_config, real_engine, real_client, zz_modules, data_dir,  # noqa: F401
                                          _authority, post)
from migration_support import maker
from test_l10n_c_backup_lifecycle import (_ENTITY, _PATHS, _cites, _recorded_company, _recording, _prepared_at, _recovery,
                                          _refused_key, _run, _shown, _stated, _storage, _stored_submission,
                                          _submission, SUBMISSION)

_YESTERDAY = (business_today(None) - datetime.timedelta(days=1)).isoformat()

# country, what the second statement says beside the submission named, expected result
_TABLE = [
    ("zzPH", {"acknowledgement": "ACK-RIGHT"}, {"acknowledgement": "ACK-RIGHT"}),
    ("zzPH", {"reference": "REF-RIGHT"}, {"reference": "REF-RIGHT"}),
    ("zzPH", {"reference": "REF-RIGHT", "acknowledgement": "ACK-RIGHT"},
     {"reference": "REF-RIGHT", "acknowledgement": "ACK-RIGHT"}),
    ("zzPH", {"acknowledgement": "ACK-RIGHT", "submitted_on": _YESTERDAY}, None),
    ("zzPH", {"acknowledgement": "ACK-RIGHT", "boxes": 7}, None),
    ("zzES", {"acknowledgement": "ACK-RIGHT"}, {"acknowledgement": "ACK-RIGHT"}),
    ("zzES", {"reference": "ES-NOT-THE-AUTHORITY-S"}, None),
    ("zzES", {"reference": "ES-NOT-THE-AUTHORITY-S", "acknowledgement": "ACK-RIGHT"}, None),
    ("zzES", {"acknowledgement": "ACK-RIGHT", "boxes": 7}, None),
]


@pytest.mark.parametrize("country,second,taken", _TABLE)
async def test_a_supplement_is_corrected_while_verified_facts_stay_refused(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority, country, second, taken):
    path = _PATHS[country]
    company = await _recorded_company(real_engine, real_client, country)
    await _prepared_at(real_client, company, path)
    body, r = await _submission(real_client, company, "file", path,
                                reconciled=(await _recovery(real_client, company, path))["fingerprint"])
    assert r.status_code == 200, r.text[:300]
    if country == "zzES":
        assert await _run() == 1
    held = SUBMISSION + body["idempotency_key"]
    cid = company["company_id"]
    shown = await _shown(real_client, company, path)
    verified = (shown.get("authority") or {}).get("ids") or {}
    reference = next(iter(verified.values()), None) or "REF-TYPO"
    r = await post(real_client, company, f"{path}/record",
                   _recording(shown, reference, kind="filed", acknowledgement="ACK-TYPO"))
    assert r.status_code == 200 and r.json()["result"] == "updated", r.text[:300]
    before = await _storage(real_engine, cid, path)
    kept = _stored_submission(before, held)
    assert kept["supplement"].get("acknowledgement") == "ACK-TYPO", kept
    shown = await _shown(real_client, company, path)
    stated = {k: v for k, v in second.items() if k not in ("reference", "boxes")}
    if "boxes" in second:
        stated["boxes"] = _stated(shown, second["boxes"])
    r = await post(real_client, company, f"{path}/record", _recording(
        shown, second.get("reference", reference), kind="filed", target=held, **stated))
    after = await _storage(real_engine, cid, path)
    if taken is None:
        assert _refused_key(r, "tax_return.err_record_contradicts"), (r.status_code, r.text[:300])
        assert after == before, "a refused record wrote"
        return
    assert r.status_code == 200 and r.json()["result"] == "updated", (r.status_code, r.text[:400])
    stored = _stored_submission(after, held)
    assert {k: stored["supplement"].get(k) for k in taken} == taken, stored
    assert "external" not in stored and stored["boxes"] == kept["boxes"] and stored["date"] == kept["date"], stored
    assert stored.get("authority") == kept.get("authority"), ("the authority's answer changed", stored)
    typed = {"acknowledgement": "ACK-TYPO", "reference": "REF-TYPO"}
    assert stored["corrections"][-1]["previous"] == {k: typed[k] for k in taken}, stored["corrections"]
    assert after["operations"] == before["operations"], "a supplement correction touched an operation"


async def test_an_amendment_sent_after_a_corrected_acknowledgement_cites_the_corrected_one(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority):
    path = _PATHS["zzES"]
    company = await _recorded_company(real_engine, real_client, "zzES")
    await _prepared_at(real_client, company, path)
    body, r = await _submission(real_client, company, "file", path,
                                reconciled=(await _recovery(real_client, company, path))["fingerprint"])
    assert r.status_code == 200 and await _run() == 1, r.text[:300]
    held = SUBMISSION + body["idempotency_key"]
    shown = await _shown(real_client, company, path)
    verified = shown["authority"]["ids"]
    reference = next(iter(verified.values()))
    for ack, target in (("ACK-TYPO", {}), ("ACK-RIGHT", {"target": held})):
        r = await post(real_client, company, f"{path}/record",
                       _recording(await _shown(real_client, company, path), reference, kind="filed",
                                  acknowledgement=ack, **target))
        assert r.status_code == 200 and r.json()["result"] == "updated", r.text[:300]
    _, r = await _submission(real_client, company, "amend", path,
                             reconciled=(await _recovery(real_client, company, path))["fingerprint"])
    assert r.status_code == 200, r.text[:300]
    cited = await _cites(real_engine, company["company_id"])
    assert (cited["state"], cited["authority_ids"], cited.get("acknowledgement")) == (
        "accepted", verified, "ACK-RIGHT"), cited


async def _readers(real_engine, company_id, path: str, state: dict) -> tuple:
    """What every reader of where a return's submissions stand answers from ``state``."""
    from types import SimpleNamespace

    from celerp.compliance import returns

    entity = _ENTITY[path]
    async with maker(real_engine)() as s:
        sent = await returns._sent(s, company_id, entity, state)
        return (sent, returns._accepted(sent), await returns._authority(s, company_id, entity, state),
                await returns._every_submission(s, company_id, SimpleNamespace(entity_id=entity, stored=state)))


async def test_a_hand_filing_recorded_as_rejected_stays_refused_deliberately(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority):
    """Deliberate: a filing made here by hand holds no outcome of its own (its supplement is the
    reference and acknowledgement a person added), so a statement naming it as rejected replaces
    no stored human fact; it is refused, writes nothing and changes no reader."""
    path = _PATHS["zzPH"]
    company = await _recorded_company(real_engine, real_client, "zzPH")
    await _prepared_at(real_client, company, path)
    body, r = await _submission(real_client, company, "file", path,
                                reconciled=(await _recovery(real_client, company, path))["fingerprint"])
    assert r.status_code == 200, r.text[:300]
    held = SUBMISSION + body["idempotency_key"]
    cid = company["company_id"]
    r = await post(real_client, company, f"{path}/record",
                   _recording(await _shown(real_client, company, path), "REF-1", kind="filed", acknowledgement="ACK-1"))
    assert r.status_code == 200 and r.json()["result"] == "updated", r.text[:300]
    before = await _storage(real_engine, cid, path)
    read = await _readers(real_engine, cid, path, before["state"])
    assert read[1]["submission"] == held and read[2] is None, read
    r = await post(real_client, company, f"{path}/record", _recording(
        await _shown(real_client, company, path), "REF-1", kind="filed", outcome="rejected",
        acknowledgement="ACK-1", target=held))
    assert _refused_key(r, "tax_return.err_record_contradicts"), (r.status_code, r.text[:300])
    after = await _storage(real_engine, cid, path)
    assert after == before, "a refused record wrote"
    assert await _readers(real_engine, cid, path, after["state"]) == read, "a refused record changed a reader"
