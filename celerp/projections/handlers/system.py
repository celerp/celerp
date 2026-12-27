# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1

from __future__ import annotations

from copy import deepcopy

from celerp.services.reconciled_marks import ENTITY_TYPE as RECONCILED_MARK


def apply_system_event(state: dict, event_type: str, data: dict) -> dict:
    current = deepcopy(state)

    # System events are primarily for audit; projections are optional.
    if event_type == "sys.company.created":
        current.update({"entity_type": "company", **data})
    elif event_type == "sys.user.created":
        current.update({"entity_type": "user", **data, "is_active": True})
    elif event_type == "sys.user.deactivated":
        current.update({"entity_type": "user", "is_active": False, **data})
    elif event_type == "sys.api_key.created":
        current.update({"entity_type": "api_key", "status": "active", **data})
    elif event_type == "sys.api_key.revoked":
        current.update({"entity_type": "api_key", "status": "revoked", **data})
    elif event_type == "sys.backup.created":
        current.update({"entity_type": "backup", **data})
    elif event_type == "sys.migration.applied":
        current.update({"entity_type": "migration", **data})
    elif event_type == "sys.older_stock.placed":
        current.update({"entity_type": "older_stock_placement", **data})
    elif event_type == "sys.older_stock.corrected":
        current.update({"recognized": data["recognized"], "unresolved": data["unresolved"],
                        "corrections": [*current.get("corrections", []), data]})
    elif event_type == "sys.localization.applied":
        current.update({"entity_type": "localization_operation", **data})
    elif event_type == "sys.online_fee.noticed":
        current.update({"entity_type": "online_fee_notice", **data, "asks": current.get("asks", 0) + 1})
    elif event_type == "sys.online_fee.withdrawn":
        current.update({"by": None})
    elif event_type == "sys.reconciled_mark.marked":
        mark = {k: data.get(k) for k in ("je_id", "fee_je_id", "missing", "entry")}
        current.update({"entity_type": RECONCILED_MARK, "platform": data["platform"], "record_id": data["record_id"],
                        "marks": [*current.get("marks", []), mark], "seq": current.get("seq", 0) + 1})
    elif event_type == "sys.reconciled_mark.unmarked":
        marks = current.get("marks", [])
        current.update({"marks": [m for i, m in enumerate(marks) if i != data["mark"]], "seq": current.get("seq", 0) + 1})
    else:
        raise ValueError(f"Unsupported system event: {event_type}")

    return current
