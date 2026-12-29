"""Acceptance checks for naming a held submission and for how the recovery panel shows the
evidence that tells held submissions apart.

Two submissions recorded under one reference differ only by their date (or only by their
figures). Naming the first while stating exactly what the second holds would leave two
submissions nobody can tell apart, so it is refused naming both, with nothing written; the same
correction to a date (or figures) neither holds is recorded on the one named.

The panel lists each held submission with the acknowledgement a person recorded for it and the
reference a person added to one sent from here, marked as theirs, beside the ids the authority
answered with; the correction-only choices carry the same acknowledgement."""
from __future__ import annotations

import datetime

import pytest

from celerp.services.business_time import business_today

from l10n_c_support import data_dir  # noqa: F401 (fixture)
from l10n_compliance_support import zz_modules  # noqa: F401 (fixture)
from migration_support import code_config, real_client, real_engine  # noqa: F401
from tax_money_support import post
from test_l10n_c_backup_lifecycle import (_recorded_company, _prepared_at, _shown, _storage,  # noqa: F401
                                          _recording, _stated, _held_events, _stored_submission, _authority,
                                          _refused_key, _PATHS, SUBMISSION)


def _days() -> list[str]:
    """Two days a record may state (the authority received it yesterday or today)."""
    today = business_today(None)
    return [(today - datetime.timedelta(days=1)).isoformat(), today.isoformat()]


async def _two_sharing_a_reference(real_client, company, path, facts):
    """A then B recorded under one reference, each from its own facts; answers their ids."""
    ids = []
    for i, fact in enumerate(facts):
        body = _recording(await _shown(real_client, company, path), "REF-SHARED", **fact,
                          **({"target": "new"} if i else {}))
        r = await post(real_client, company, f"{path}/record", body)
        assert r.status_code == 200 and r.json()["result"] == "new", r.text[:300]
        ids.append(SUBMISSION + body["idempotency_key"])
    return ids


@pytest.mark.parametrize("fact", ["date", "figures"])
async def test_naming_a_submission_with_only_another_one_s_date_or_figures_is_refused(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority, fact):
    path = _PATHS["zzES"]
    company = await _recorded_company(real_engine, real_client, "zzES")
    await _prepared_at(real_client, company, path)
    shown = await _shown(real_client, company, path)
    d1, d2 = _days()
    if fact == "date":
        facts = [{"submitted_on": d1}, {"submitted_on": d2}]
        # B's date with figures neither holds: still told apart by its figures.
        theirs, fresh = {"submitted_on": d2}, {"submitted_on": d2, "boxes": _stated(shown, 3)}
    else:
        facts = [{"submitted_on": d1, "boxes": _stated(shown, 1)}, {"submitted_on": d1, "boxes": _stated(shown, 2)}]
        theirs = {"submitted_on": d1, "boxes": _stated(shown, 2)}
        fresh = {"submitted_on": d1, "boxes": _stated(shown, 3)}
    a, b = await _two_sharing_a_reference(real_client, company, path, facts)
    cid = company["company_id"]
    before = await _storage(real_engine, cid, path)
    assert {a, b} <= {k for _, k in _held_events(before)}, _held_events(before)

    view = await _shown(real_client, company, path)
    r = await post(real_client, company, f"{path}/record", _recording(view, "REF-SHARED", target=a, **theirs))
    assert _refused_key(r, "tax_return.err_record_ambiguous"), r.text[:300]
    assert {h["submission"] for h in r.json()["detail"]["held"]} == {a, b}, r.json()["detail"]
    assert await _storage(real_engine, cid, path) == before, "a refused record changed storage"

    # Positive control: a named correction A and B do not both end up holding is recorded on A alone.
    r = await post(real_client, company, f"{path}/record", _recording(view, "REF-SHARED", target=a, **fresh))
    assert r.status_code == 200 and r.json()["result"] == "updated", r.text[:300]
    after = await _storage(real_engine, cid, path)
    assert _stored_submission(after, b) == _stored_submission(before, b), "the other submission changed"
    assert _stored_submission(after, a) != _stored_submission(before, a), "the named one was not corrected"
    assert _held_events(after)[:len(_held_events(before))] == _held_events(before)


def _panel(held, answers, refused: bool):
    from fasthtml.common import to_xml
    from celerp.compliance.returns import RECORD_REFUSED
    from ui.routes.tax_returns import _recovery_panel
    filed, *amendments = held
    ret = {"type": "303", "period": "2026-3T", "submitted": True, "digest": "d", "boxes": [],
           "filed": filed, "amendments": amendments, "authority": None,
           "refusal": {"message_key": sorted(RECORD_REFUSED)[0]} if refused else None,
           "recovery": {"day": "2026-11-01", "fingerprint": "fp", "accepted": None, "submissions": answers}}
    return to_xml(_recovery_panel(ret, "EUR"))


_ELSEWHERE = [{"submission": f"S-{x}", "date": "2026-10-0" + d, "boxes": [],
               "external": {"reference": "REF-SHARED", "acknowledgement": f"ACK-{x}", "outcome": "accepted"}}
              for x, d in (("A", "1"), ("B", "2"))]
_ELSEWHERE_ANSWERS = [{"operation": None, "state": "accepted", "message": "", "ids": {"reference": "REF-SHARED"},
                       "submission": f"S-{x}", "acknowledgement": f"ACK-{x}"} for x in "AB"]


def test_held_submissions_sharing_a_reference_show_their_own_acknowledgements():
    html = _panel(_ELSEWHERE, _ELSEWHERE_ANSWERS, refused=False)
    assert "data-history" in html, html[:400]
    assert "ACK-A" in html and "ACK-B" in html, html
    assert html.count("REF-SHARED") == 2, html


def test_correction_only_choices_carry_each_submission_s_acknowledgement():
    from ui.i18n import t
    html = _panel(_ELSEWHERE, _ELSEWHERE_ANSWERS, refused=True)
    choices = html[html.index('name="target"'):]
    assert 'value="S-A"' in choices and 'value="S-B"' in choices, choices[:600]
    assert "REF-SHARED, ACK-A" in choices and "REF-SHARED, ACK-B" in choices, choices[:600]
    assert t("tax_return.record_another") not in choices, "correction-only choices offered another submission"


def test_a_reference_a_person_added_to_a_sent_submission_is_shown_marked_as_theirs():
    from ui.i18n import t
    sent = {"submission": "S-SENT", "date": "2026-10-01", "boxes": [], "operation_id": "op-local-1",
            "supplement": {"reference": "REF-BY-HAND", "acknowledgement": "ACK-BY-HAND"}}
    answer = {"operation": "op-local-1", "state": "accepted", "message": "", "ids": {"csv": "AUTH-123"},
              "submission": "S-SENT", "acknowledgement": "ACK-BY-HAND"}
    html = _panel([sent], [answer], refused=False)
    mark = t("tax_return.source_recorded")
    assert "AUTH-123" in html, html
    assert f"REF-BY-HAND ({mark})" in html and f"ACK-BY-HAND ({mark})" in html, html
    assert "op-local-1" not in html, "a local operation was shown as an authority reference"
    # The authority's own id is never marked as a person's.
    assert f"AUTH-123 ({mark})" not in html
