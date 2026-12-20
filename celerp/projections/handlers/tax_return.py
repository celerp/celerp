# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""The state of one tax return (celerp/compliance/returns.py) from its ``tax_return.*`` events."""
from __future__ import annotations

from copy import deepcopy

# Every tax return event type starts with it.
PREFIX = "tax_return."


def _rejected(submission: dict) -> bool:
    """Whether the tax authority rejected a submission (a restored company drops it)."""
    return (submission.get("authority") or {}).get("state") == "rejected"


def apply_tax_return_event(state: dict, event_type: str, data: dict) -> dict:
    current = deepcopy(state)
    kind = event_type.removeprefix(PREFIX)
    marks = current.setdefault("marks", {})
    key = f"{data.get('doc_id')}:{data.get('line_index')}"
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
    elif kind == "answered":
        # The authority's answer, kept on the submission whose operation it answers.
        for submission in (current.get("filed") or {}, *current.get("amendments", [])):
            if submission.get("operation_id") == data["operation"]:
                submission["authority"] = {k: data[k] for k in ("operation", "state", "message", "ids")}
    elif kind == "carried":
        # A restored company's own operation for a submission its backup left with no answer, naming
        # the operation the authority knows: the one a copy's backup was itself carried from, if any.
        for submission in (current.get("filed") or {}, *current.get("amendments", [])):
            if submission.get("operation_id") == data["source"]:
                submission.pop("authority", None)
                submission.update({"operation_id": data["operation"],
                                   "restored_from": submission.get("restored_from") or data["source"]})
    elif kind == "restored":
        # A restored company: a submission the authority rejected was never filed.
        current["amendments"] = [a for a in current.get("amendments", []) if not _rejected(a)]
        if _rejected(current.get("filed") or {}):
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
