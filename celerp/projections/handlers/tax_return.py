# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""The state of one tax return (celerp/compliance/returns.py) from its ``tax_return.*`` events."""
from __future__ import annotations

from copy import deepcopy


def apply_tax_return_event(state: dict, event_type: str, data: dict) -> dict:
    current = deepcopy(state)
    kind = event_type.removeprefix("tax_return.")
    marks = current.setdefault("marks", {})
    key = f"{data.get('doc_id')}:{data.get('line_index')}"
    if kind == "prepared":
        # A later prepare never takes a filed return back to prepared.
        current.update({k: data[k] for k in ("type", "period", "start", "end", "digest", "boxes",
                                             "module", "module_name")})
        current["status"] = current.get("status") or "prepared"
    elif kind == "filed":
        current.update({"status": "filed", "filed": dict(data), "module": data["module"],
                        "module_name": data["module_name"]})
    elif kind == "amended":
        current.update({"status": "amended", "amendments": [*current.get("amendments", []), dict(data)]})
    elif kind == "line_classified":
        marks[key] = {"kind": "classify", "code_id": data["code_id"], "report_tags": data["report_tags"]}
    elif kind == "line_excluded":
        marks[key] = {"kind": "exclude", "reason": data["reason"]}
    elif kind == "line_unmarked":
        marks.pop(key, None)
    else:
        raise ValueError(f"Unsupported tax return event: {event_type}")
    return current
