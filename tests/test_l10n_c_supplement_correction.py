"""Owner 12-21 sec 1: newer human-recorded information supersedes older human-recorded
information. An identifier a person added beside a submission made from here (a supplement: it
is no verified electronic fact) must stay correctable by naming the submission."""
import pytest

from test_l10n_c_backup_lifecycle import (code_config, real_engine, real_client, zz_modules, data_dir,  # noqa: F401
                                          _authority, governed, maker, post)
from test_l10n_c_backup_lifecycle import (_IDENTITY, _PATHS, _recorded_company, _recording, _prepared_at, _recovery,
                                          _refused_key, _run, _shown, _storage, _stored_submission, _submission,
                                          SUBMISSION)


@pytest.mark.parametrize("country,fact", [("zzPH", "reference"), ("zzPH", "acknowledgement"),
                                          ("zzES", "acknowledgement")])
async def test_a_mistyped_supplement_is_corrected_on_the_named_submission(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority, country, fact):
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
    ids = (shown.get("authority") or {}).get("ids") or {}
    reference = next(iter(ids.values()), None) or "REF-TYPO"
    first = {"acknowledgement": "ACK-TYPO"} if fact == "acknowledgement" else {}
    r = await post(real_client, company, f"{path}/record", _recording(shown, reference, kind="filed", **first))
    assert r.status_code == 200 and r.json()["result"] == "updated", r.text[:300]
    stored = _stored_submission(await _storage(real_engine, cid, path), held)
    assert stored["supplement"].get(fact) in ("ACK-TYPO", "REF-TYPO"), stored
    # the person sees the typo and records the right identifier, naming the submission
    shown = await _shown(real_client, company, path)
    right = {"acknowledgement": "ACK-RIGHT"} if fact == "acknowledgement" else {}
    r = await post(real_client, company, f"{path}/record", _recording(
        shown, reference if fact == "acknowledgement" else "REF-RIGHT", kind="filed", target=held, **right))
    assert r.status_code == 200, (r.status_code, r.text[:400])
    stored = _stored_submission(await _storage(real_engine, cid, path), held)
    assert stored["supplement"][fact] in ("ACK-RIGHT", "REF-RIGHT"), stored
