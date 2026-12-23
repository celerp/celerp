# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""The state of one tax return (celerp/compliance/returns.py) from its ``tax_return.*`` events."""
from __future__ import annotations

from copy import deepcopy

# Every tax return event type starts with it.
PREFIX = "tax_return."


def dropped_at_restore(submission: dict) -> bool:
    """Whether a restored company drops a submission as never filed: one sent from here that the
    tax authority rejected, so it is filed again from the copy. One a person recorded as made
    elsewhere (``external``) stays, rejected, so its answer can still be corrected."""
    return (submission.get("authority") or {}).get("state") == "rejected" and submission.get("external") is None


def recorded_message(outcome: str, reference: str) -> str:
    """The authority's message on an answer a person records: the reference of a rejection."""
    return reference if outcome == "rejected" else ""


# The facts a person states of a submission made elsewhere, kept on its ``external`` record; of a
# submission sent from here only the authority's ids it did not give back are added, as a supplement.
RECORDED_FACTS = ("submitted_on", "reference", "acknowledgement", "outcome")
# The recorded facts the authority's answer to a submission reads (its state and ids).
ANSWER_FACTS = ("outcome", "reference")
# The figures a correction states of a recorded submission, kept on the submission itself.
_FIGURE_FACTS = ("boxes", "calculated")


def apply_record_correction(submission: dict, data: dict) -> None:
    """Apply a ``record_reconciled`` event to the submission it names (``data["submission"]``),
    in place (``fold_submission_event``). A receipt (no ``facts``) changes nothing. Its immutable id, kind, predecessor and
    operation never change. A recorded submission takes the newer facts, its figures with no
    digest and no marks (they were not produced by the marks in force now), and keeps what each
    replaced, with who recorded it and when, in ``corrections``, and the answer the return keeps
    for it (``authority``) reads its corrected outcome and reference; a submission sent from here
    keeps its frozen figures and the authority's answer, and takes the added ids as ``supplement``."""
    facts = data.get("facts") or {}
    if not facts:
        return
    external = submission.get("external")
    target = external if external is not None else submission.setdefault("supplement", {})
    previous = {k: deepcopy(submission.get(k) if k in _FIGURE_FACTS else target.get(k)) for k in facts}
    for k, value in facts.items():
        if k in _FIGURE_FACTS:
            submission[k] = deepcopy(value)
        else:
            target[k] = value
    if "submitted_on" in facts:
        submission["date"] = facts["submitted_on"]
    if "boxes" in facts:
        submission.update({"digest": None, "marks": None})
    answer = submission.get("authority")
    if external is not None and answer is not None and any(k in facts for k in ANSWER_FACTS):
        submission["authority"] = {**answer, "state": external["outcome"],
                                   "message": recorded_message(external["outcome"], external["reference"]),
                                   "ids": {**answer.get("ids", {}), "reference": external["reference"]}}
    submission.setdefault("corrections", []).append(
        {"previous": previous, "recorded_on": data["recorded_on"], "recorded_by": data.get("recorded_by")})


# The events besides submissions that change what is known of a submission (``fold_submission_event``).
HISTORY_EVENTS = ("answered", "carried", "record_reconciled")


def fold_submission_event(submissions: list[dict], kind: str, data: dict) -> None:
    """Apply one history event of a return to the submissions given, in place: the projection's
    stored ones (``apply_tax_return_event``) or every submission the return was ever given
    (celerp/compliance/returns._every_submission), so both read a submission alike. ``answered``
    keeps the authority's answer (``authority``) on the submission whose operation it answers;
    ``carried`` (a restored company's own operation for a submission its backup left with no
    answer, naming the operation the authority knows: the one a copy's backup was itself carried
    from, if any) moves the submission to that operation with no answer yet, keeping the first one
    it was carried from; ``record_reconciled`` corrects the submission it names
    (``apply_record_correction``)."""
    for submission in submissions:
        if kind == "answered" and submission.get("operation_id") == data["operation"]:
            submission["authority"] = {k: data[k] for k in ("operation", "state", "message", "ids")}
        elif kind == "carried" and submission.get("operation_id") == data["source"]:
            submission.pop("authority", None)
            submission.update({"operation_id": data["operation"],
                               "restored_from": submission.get("restored_from") or data["source"]})
        elif kind == "record_reconciled" and submission.get("submission") == data["submission"]:
            apply_record_correction(submission, data)


def apply_tax_return_event(state: dict, event_type: str, data: dict) -> dict:
    current = deepcopy(state)
    kind = event_type.removeprefix(PREFIX)
    marks = current.setdefault("marks", {})
    key = f"{data.get('doc_id')}:{data.get('line')}"
    if kind == "prepared":
        # A later prepare never takes a filed return back to prepared.
        current.update({k: data[k] for k in ("type", "period", "start", "end", "digest", "boxes",
                                             "module", "module_name")})
        current["status"] = current.get("status") or "prepared"
    elif kind == "filed":
        # The filing establishes the return's period by itself; one that carries none keeps it.
        current.update({k: data[k] for k in ("type", "period", "start", "end") if data.get(k) is not None})
        current.update({"status": "filed", "filed": dict(data), "module": data["module"],
                        "module_name": data["module_name"]})
    elif kind == "amended":
        current.update({"status": "amended", "amendments": [*current.get("amendments", []), dict(data)]})
    elif kind in HISTORY_EVENTS:
        # Applied to the submissions the return holds; one it no longer holds (rejected and
        # replaced, or dropped by a restore) is not brought back.
        fold_submission_event([s for s in (current.get("filed"), *current.get("amendments", [])) if s], kind, data)
    elif kind == "restored":
        # A restored company: a submission sent from here the authority rejected was never filed.
        current["amendments"] = [a for a in current.get("amendments", []) if not dropped_at_restore(a)]
        if current.get("filed") and dropped_at_restore(current["filed"]):
            del current["filed"]
        current["status"] = ("amended" if current["amendments"] else "filed") if current.get("filed") else "prepared"
    elif kind == "line_classified":
        marks[key] = {"kind": "classify", "code_id": data["code_id"], "report_tags": data["report_tags"]}
    elif kind == "line_excluded":
        marks[key] = {"kind": "exclude", "reason": data["reason"]}
    elif kind == "line_unmarked":
        marks.pop(key, None)
    else:
        raise ValueError(f"Unsupported tax return event: {event_type}")
    return current
