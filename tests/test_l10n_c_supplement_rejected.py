"""A submission sent from here that the authority rejected with no ids holds its reference and
acknowledgement only as a person added them (its supplement): a later statement naming it
replaces them, keeping the earlier values in its corrections, and leaves the authority's answer
and the operation as they were. A statement that also replaces the authority's answer is refused
whole, with nothing written."""
import pytest

from l10n_c_support import data_dir  # noqa: F401 (fixture)
from l10n_compliance_support import zz_modules  # noqa: F401 (fixture)
from migration_support import code_config, real_client, real_engine  # noqa: F401 (fixture)
from tax_money_support import post
from test_l10n_c_backup_lifecycle import (_authority, _held_events, _recording, _refused_key, _shown,  # noqa: F401
                                          _storage, _stored_submission, RETURN)
from test_l10n_c_record_identity_oracle import _rejected_sent

_TYPED = {"reference": "REJ-NOTICE-TYPO", "acknowledgement": "ACK-TYPO"}

# what the second statement says beside the submission named, and whether it is taken
_TABLE = [
    ({"reference": "REJ-NOTICE-RIGHT"}, True),
    ({"acknowledgement": "ACK-RIGHT"}, True),
    ({"reference": "REJ-NOTICE-RIGHT", "acknowledgement": "ACK-RIGHT"}, True),
    ({"reference": "REJ-NOTICE-RIGHT", "outcome": "accepted"}, False),
    ({"acknowledgement": "ACK-RIGHT", "outcome": "accepted"}, False),
]


@pytest.mark.parametrize("second,taken", _TABLE)
async def test_a_rejected_sent_submission_s_supplement_is_corrected_while_its_answer_stays(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority, second, taken):
    company, held = await _rejected_sent(real_engine, real_client, "filed")
    cid = company["company_id"]
    r = await post(real_client, company, f"{RETURN}/record", _recording(
        await _shown(real_client, company, RETURN), _TYPED["reference"], kind="filed", outcome="rejected",
        acknowledgement=_TYPED["acknowledgement"], target=held))
    assert r.status_code == 200 and r.json()["result"] == "updated", r.text[:300]
    before = await _storage(real_engine, cid, RETURN)
    kept = _stored_submission(before, held)
    assert kept["supplement"] == _TYPED, kept
    statement = {"outcome": "rejected", "acknowledgement": _TYPED["acknowledgement"], **second}
    reference = statement.pop("reference", _TYPED["reference"])
    r = await post(real_client, company, f"{RETURN}/record", _recording(
        await _shown(real_client, company, RETURN), reference, kind="filed", target=held, **statement))
    after = await _storage(real_engine, cid, RETURN)
    if not taken:
        assert _refused_key(r, "tax_return.err_record_contradicts"), (r.status_code, r.text[:300])
        assert after == before, "a refused record wrote"
        return
    assert r.status_code == 200 and r.json()["result"] == "updated", (r.status_code, r.text[:400])
    stored = _stored_submission(after, held)
    corrected = {k: v for k, v in second.items() if k in _TYPED}
    assert stored["supplement"] == {**_TYPED, **corrected}, stored
    assert stored["corrections"][-1]["previous"] == {k: _TYPED[k] for k in corrected}, stored["corrections"]
    assert (stored.get("authority"), stored["boxes"], stored["date"]) == (
        kept.get("authority"), kept["boxes"], kept["date"]), ("a verified fact changed", stored)
    assert after["operations"] == before["operations"], "a supplement correction touched an operation"
    assert _held_events(after) == _held_events(before), "the correction became another submission"
    assert (await _shown(real_client, company, RETURN))["authority"]["state"] == "rejected", "the answer changed"
