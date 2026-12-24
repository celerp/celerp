"""Decision table for the identity a recorded filing or amendment resolves to
(celerp/compliance/returns.py::_identify): which submission the return holds the information
is about, whether it is another submission, or whether the person is asked.

Distinctness is positive evidence only. A held submission is set aside only by an identifier it
holds that conflicts with the one stated (an acknowledgement that differs, or a reference that
differs while no stated identifier is shared); every other one, identifiers absent included, is
a candidate. Absence of an identifier is no evidence: a filing made here by hand, or sent and
rejected, holds none. Each row's verdict is written from that rule, never computed by the code
under test. The request's kind is not an input: it is not identity evidence.

Held identity by producer: filed or amended by hand, sent and rejected, sent and unanswered hold
neither; sent and accepted holds the authority's reference; recorded holds a reference or both;
information recorded later adds a reference or both; an acknowledgement alone comes from no
producer here, only from data made elsewhere."""
from __future__ import annotations

import pytest
from fastapi import HTTPException

from celerp.compliance.returns import _identify

DAY, OTHER_DAY = "2026-10-15", "2026-10-20"


def _held(sid, reference=None, ack=None, agrees=True, unresolved=False):
    """One submission as ``_every_submission`` reads it: recorded and accepted, its facts the ones
    stated (``agrees``) or another day than stated (a fact it would replace)."""
    return {"submission": sid, "kind": "filed", "amends": None, "provenance": "electronic" if unresolved else "recorded",
            "operation_id": None, "day": DAY if agrees else OTHER_DAY, "boxes": [], "reference": reference,
            "references": [reference] if reference else [], "acknowledgement": ack,
            "outcome": None if unresolved else "accepted", "stored": True, "unresolved": unresolved, "revision": 0}


def _stated(reference, ack=None):
    return {"reference": reference, "acknowledgement": ack, "outcome": "accepted", "submitted_on": DAY, "boxes": []}


def _verdict(held, stated, target):
    try:
        found, _ = _identify(held, stated, target)
    except HTTPException as e:
        assert e.status_code == 409 and e.detail["message_key"] == "tax_return.err_record_ambiguous", e.detail
        return "ask", tuple(sorted(h["submission"] for h in e.detail["held"]))
    return ("converge", found["submission"]) if found else ("new",)


# held identity x stated identifiers x target x facts, one held submission "H".
# R/A: the reference and acknowledgement stated; R2/A2: different ones held.
_H = "H"
CONVERGE, ASK, NEW = ("converge", _H), ("ask", (_H,)), ("new",)
ROWS = [
    # held,          stated,     target, agrees, verdict
    # neither identifier held (hand filed, sent and rejected): never excluded
    ((None, None),   ("R", None), None,  True,  CONVERGE),
    ((None, None),   ("R", None), None,  False, ASK),
    ((None, None),   ("R", "A"),  None,  True,  CONVERGE),
    ((None, None),   ("R", "A"),  None,  False, ASK),
    ((None, None),   ("R", None), "new", True,  CONVERGE),
    ((None, None),   ("R", None), "new", False, NEW),
    ((None, None),   ("R", "A"),  "new", True,  NEW),
    ((None, None),   ("R", "A"),  "new", False, NEW),
    # the reference stated held
    (("R", None),    ("R", None), None,  True,  CONVERGE),
    (("R", None),    ("R", None), None,  False, ASK),
    (("R", None),    ("R", "A"),  None,  True,  CONVERGE),
    (("R", None),    ("R", "A"),  None,  False, ASK),
    (("R", None),    ("R", "A"),  "new", True,  NEW),
    (("R", None),    ("R", None), "new", False, NEW),
    # another reference held, no acknowledgement: excluded
    (("R2", None),   ("R", None), None,  True,  NEW),
    (("R2", None),   ("R", "A"),  None,  True,  NEW),
    (("R2", None),   ("R", None), "new", True,  NEW),
    # an acknowledgement alone held
    ((None, "A"),    ("R", None), None,  True,  CONVERGE),
    ((None, "A"),    ("R", None), None,  False, ASK),
    ((None, "A"),    ("R", "A"),  None,  True,  CONVERGE),
    ((None, "A"),    ("R", "A"),  None,  False, ASK),
    ((None, "A"),    ("R", "A"),  "new", True,  CONVERGE),
    ((None, "A"),    ("R", "A"),  "new", False, NEW),
    ((None, "A2"),   ("R", None), None,  True,  CONVERGE),
    ((None, "A2"),   ("R", None), "new", False, NEW),
    ((None, "A2"),   ("R", "A"),  None,  True,  NEW),
    # both identifiers held
    (("R", "A"),     ("R", None), None,  True,  CONVERGE),
    (("R", "A"),     ("R", None), None,  False, ASK),
    (("R", "A"),     ("R", "A"),  None,  False, CONVERGE),
    (("R", "A"),     ("R", "A"),  "new", False, CONVERGE),
    (("R", "A2"),    ("R", None), None,  True,  CONVERGE),
    (("R", "A2"),    ("R", "A"),  None,  True,  NEW),
    (("R2", "A"),    ("R", None), None,  True,  NEW),
    (("R2", "A"),    ("R", "A"),  None,  True,  ASK),
    (("R2", "A"),    ("R", "A"),  "new", True,  ASK),
    (("R2", "A2"),   ("R", "A"),  None,  True,  NEW),
]


@pytest.mark.parametrize("held,stated,target,agrees,verdict", ROWS,
                         ids=[f"{h[0]}-{h[1]}|{s[0]}-{s[1]}|{t}|{'agree' if a else 'differ'}" for h, s, t, a, _ in ROWS])
def test_a_record_resolves_by_conflicting_evidence_against_one_held_submission(held, stated, target, agrees, verdict):
    assert _verdict([_held(_H, *held, agrees=agrees)], _stated(*stated), target) == verdict


# several held submissions: positive matches rank before absence, a unique one agreeing converges
SEVERAL = [
    # name, held, stated, target, verdict
    ("matched-differs-identifierless-agrees", [_held("A", "R", agrees=False), _held("O")], ("R", None), None,
     ("ask", ("A", "O"))),
    ("matched-differs-identifierless-agrees-new", [_held("A", "R", agrees=False), _held("O")], ("R", None), "new",
     ("new",)),
    ("matched-agrees-identifierless-agrees", [_held("A", "R"), _held("O")], ("R", None), None, ("converge", "A")),
    ("two-identifierless-agree", [_held("O1"), _held("O2")], ("R", None), None, ("ask", ("O1", "O2"))),
    ("identifierless-agrees-beside-excluded", [_held("O"), _held("X", "R2")], ("R", None), None, ("converge", "O")),
    ("identifierless-differs-beside-excluded", [_held("O", agrees=False), _held("X", "R2")], ("R", None), None,
     ("ask", ("O",))),
    ("every-held-excluded", [_held("X1", "R2"), _held("X2", "R3", "A2")], ("R", "A"), None, ("new",)),
    ("acknowledgement-held-under-another-reference", [_held("B", "R"), _held("C", "R2", "A")], ("R", "A"), None,
     ("ask", ("B", "C"))),
    ("unanswered-operation", [_held("U", agrees=False, unresolved=True)], ("R", None), None, ("ask", ("U",))),
    ("unanswered-operation-agrees", [_held("U", unresolved=True)], ("R", None), None, ("converge", "U")),
    ("unanswered-operation-agrees-new-acknowledged", [_held("U", unresolved=True)], ("R", "A"), "new", ("new",)),
    ("nothing-held", [], ("R", "A"), None, ("new",)),
]


@pytest.mark.parametrize("held,stated,target,verdict", [r[1:] for r in SEVERAL], ids=[r[0] for r in SEVERAL])
def test_a_record_resolves_among_several_held_submissions(held, stated, target, verdict):
    assert _verdict(held, _stated(*stated), target) == verdict


# A submission the person names keeps its own identity: a change that would leave it holding
# another held submission's identifying facts (that one's reference and every fact it holds, no
# distinct acknowledgement of its own) is asked about, naming both; an unchanged record against
# it, or a change that stays distinguishable, is recorded on it. "A" and "B" share every fact
# but their references; "C" is an older submission of its own beside them.
_BOX_1 = [{"box": "1", "base": "100.00", "tax": "7.00"}]
_BOX_2 = [{"box": "1", "base": "200.00", "tax": "14.00"}]


def _submission(sid, references, ack=None, day=DAY, boxes=_BOX_1):
    return {**_held(sid, ack=ack), "day": day, "boxes": boxes, "reference": references[0], "references": references}


def _record(reference, ack=None, day=DAY, boxes=_BOX_1):
    return {**_stated(reference, ack), "submitted_on": day, "boxes": boxes}


_C = _submission("C", ["REF-C"], "ACK-C", day=OTHER_DAY, boxes=_BOX_2)
NAMED = [
    # name, held, stated, target, verdict
    ("automatic-b-converges-on-b", [_submission("A", ["REF-A"]), _submission("B", ["REF-B"]), _C],
     _record("REF-B"), None, ("converge", "B")),
    ("new-b-converges-on-b", [_submission("A", ["REF-A"]), _submission("B", ["REF-B"]), _C],
     _record("REF-B"), "new", ("converge", "B")),
    ("a-corrected-to-b-identical-facts-asks", [_submission("A", ["REF-A"]), _submission("B", ["REF-B"]), _C],
     _record("REF-B"), "A", ("ask", ("A", "B"))),
    ("a-corrected-to-b-by-an-alias-of-its-reference-asks",
     [_submission("A", ["REF-A"]), _submission("B", ["AUTH-B", "REF-B"]), _C],
     _record("AUTH-B"), "A", ("ask", ("A", "B"))),
    ("figures-only-correction-making-a-b-asks",
     [_submission("A", ["REF-X"], boxes=_BOX_2), _submission("B", ["REF-X"]), _C],
     _record("REF-X"), "A", ("ask", ("A", "B"))),
    ("date-only-correction-making-a-b-asks",
     [_submission("A", ["REF-X"], day=OTHER_DAY), _submission("B", ["REF-X"]), _C],
     _record("REF-X"), "A", ("ask", ("A", "B"))),
    ("correction-to-an-unused-reference-is-recorded", [_submission("A", ["REF-A"]), _submission("B", ["REF-B"]), _C],
     _record("REF-NEW"), "A", ("converge", "A")),
    ("shared-reference-distinguishable-facts-is-recorded",
     [_submission("A", ["REF-X"], day=OTHER_DAY), _submission("B", ["REF-X"]), _C],
     _record("REF-X", boxes=_BOX_2), "A", ("converge", "A")),
    ("shared-reference-distinct-acknowledgements-is-recorded",
     [_submission("A", ["REF-X"], "ACK-A", day=OTHER_DAY), _submission("B", ["REF-X"], "ACK-B"), _C],
     _record("REF-X"), "A", ("converge", "A")),
    ("omitted-acknowledgement-matching-another-without-one-retained-asks",
     [_submission("A", ["REF-A"]), _submission("B", ["REF-B"], "ACK-B"), _C],
     _record("REF-B"), "A", ("ask", ("A", "B"))),
    ("acquiring-another-submission-s-acknowledgement-asks",
     [_submission("A", ["REF-A"]), _submission("B", ["REF-B"], "ACK-B"), _C],
     _record("REF-A", "ACK-B"), "A", ("ask", ("A", "B"))),
    ("identical-named-record-is-recorded-unchanged", [_submission("A", ["REF-A"]), _submission("B", ["REF-B"]), _C],
     _record("REF-B"), "B", ("converge", "B")),
    ("identical-named-record-sharing-every-fact-is-recorded-unchanged",
     [_submission("A", ["REF-X"]), _submission("B", ["REF-X"]), _C], _record("REF-X"), "A", ("converge", "A")),
]


@pytest.mark.parametrize("held,stated,target,verdict", [r[1:] for r in NAMED], ids=[r[0] for r in NAMED])
def test_a_named_submission_never_takes_another_one_s_identity(held, stated, target, verdict):
    assert _verdict(held, stated, target) == verdict
