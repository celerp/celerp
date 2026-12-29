"""SUBMISSION-IDENTITY grid (DIAGNOSIS-20261222-0920). Owner 2026-12-21 15:17 sec 2 resolves a
record by every submission-specific identifier it states, not by the reference alone: the
reference and the acknowledgement are each evidence of which held submission is meant. Each cell
records held submissions as the return page builds them, then records the stated pair from the
page and judges storage: "same" writes no statutory submission, "new" writes exactly one, "ask"
writes none (a 409 naming the held one, or convergence on it). A cell is named by the stated
reference/acknowledgement against the held ones."""
import pytest

from test_l10n_c_backup_lifecycle import (_PATHS, _authority, _held_events, _prepared_at,  # noqa: F401
                                          _recorded_company, _recording, _shown, _storage, code_config,
                                          data_dir, post, real_client, real_engine, zz_modules)

# (held [(reference, acknowledgement)], stated (reference, acknowledgement), expected)
CELLS = {
    "same-ref-same-ack": ([("REC-1", "ACK-1")], ("REC-1", "ACK-1"), "same"),
    "same-ref-ack-omitted": ([("REC-1", "ACK-1")], ("REC-1", None), "same"),
    "same-ref-other-ack": ([("REC-1", "ACK-1")], ("REC-1", "ACK-2"), "new"),
    "other-ref-other-ack": ([("REC-1", "ACK-1")], ("REC-9", "ACK-2"), "new"),
    "other-ref-held-ack": ([("REC-1", "ACK-1")], ("REC-9", "ACK-1"), "ask"),
    "ref-of-one-ack-of-another": ([("REC-1", "ACK-1"), ("REC-2", "ACK-2")], ("REC-1", "ACK-2"), "ask"),
}


@pytest.mark.parametrize("country", ["zzPH", "zzES"])
@pytest.mark.parametrize("cell", list(CELLS))
async def test_a_record_is_resolved_by_every_identifier_it_states(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority, country, cell):
    held, (ref, ack), expected = CELLS[cell]
    path = _PATHS[country]
    company = await _recorded_company(real_engine, real_client, country)
    cid = company["company_id"]
    await _prepared_at(real_client, company, path)
    for h_ref, h_ack in held:
        body = _recording(await _shown(real_client, company, path), h_ref, acknowledgement=h_ack)
        r = await post(real_client, company, f"{path}/record", body)
        assert r.status_code == 200 and r.json()["result"] == "new", f"setup {h_ref}: {r.text[:300]}"
    before = _held_events(await _storage(real_engine, cid, path))
    stated = _recording(await _shown(real_client, company, path), ref, **({"acknowledgement": ack} if ack else {}))
    r = await post(real_client, company, f"{path}/record", stated)
    added = len(_held_events(await _storage(real_engine, cid, path))) - len(before)
    want = {"same": 0, "ask": 0, "new": 1}[expected]
    assert added == want, f"{cell}: {added} statutory submissions written, expected {want} ({expected}); {r.status_code} {r.text[:200]}"
    if expected == "same":
        assert r.status_code == 200, r.text[:300]
