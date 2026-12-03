# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""The records the projection handlers build from a fixed set of ledgers are pinned to the
PROJECTION_SEMANTICS they were built under. A handler that builds a different record from
the same events, a money amount worked out another way included, fails here until
PROJECTION_SEMANTICS is bumped, so an upgraded installation and a rebuilt one never hold
different records (run_upgrade_guard rebuilds, keeping the amounts already booked).

Regenerate after a bump: ``python tests/test_projection_semantics_pinned.py``."""
from __future__ import annotations

import hashlib
import json
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).parent
PINNED = HERE / "fixtures" / "projection_semantics" / "pinned.json"
LEDGERS = sorted((HERE / "fixtures" / "released_ledgers").glob("*.json")) + [HERE / "fixtures" / "pre366" / "mfg_runs.json"]
BACKUPS = sorted((HERE / "fixtures" / "released_backups").glob("*/*.zip"))

_BIG = "100000000000000.10"
# Money paths no released ledger above walks: fractional quantities, a third of a lot drawn
# down, landed cost by amount and by the older per-unit events, a cost restated and bought.
_MONEY = [
    ("item.created", {"sku": "M1", "quantity": 3, "cost_price": float(_BIG), "sell_by": "piece"}),
    ("item.landed_cost.allocated", {"source_bill_id": "b1", "kind": "freight", "amount": 100000000000000.1}),
    ("item.consumed", {"quantity_consumed": 1}),
    ("item.quantity.adjusted", {"new_qty": 0.3}),
    ("item.landed_cost.applied", {"source_bill_id": "b2", "kind": "duty", "unit_amount": 0.1}),
    ("item.reserved", {"quantity": 0.1}),
    ("item.fulfilled", {"quantity_fulfilled": 0.1, "source_doc_id": "d1"}),
    ("item.fulfillment_reversed", {"quantity_restored": 0.3, "source_doc_id": "d1"}),
    ("item.cost_adjusted", {"cost_total": 10.1}),
    ("item.pricing.set", {"price_type": "cost_price", "new_price": 33.33}),
    ("item.consignment.bought", {"consignment_doc_id": "c1", "inventory_account_code": "1130", "cost_total": 0.3}),
]
_LEGACY = [
    ("item.created", {"sku": "M2", "quantity": 0.3, "cost_price": 1 / 3, "sell_by": "piece",
                      "landed_contributions": {"b3::freight": 0.1}}),
    ("item.consumed", {"quantity_consumed": 0.1}),
]


def _ledgers() -> dict[str, list[tuple]]:
    """Every corpus ledger as (entity_id, entity_type, event_type, data, metadata), by source."""
    out: dict[str, list[tuple]] = {"money": [("item:m1", "item", e, d, {}) for e, d in _MONEY]
                                   + [("item:m2", "item", e, d, {}) for e, d in _LEGACY]}
    for path in LEDGERS:
        for name, company in json.loads(path.read_text())["companies"].items():
            out[f"{path.stem}/{name}"] = [(e["entity_id"], e["entity_type"], e["event_type"], e["data"],
                                           e.get("metadata") or {}) for e in company["ledger"]]
    for path in BACKUPS:
        with zipfile.ZipFile(path) as zf:
            rows = [json.loads(line) for line in zf.read("tables/ledger.jsonl").decode().splitlines() if line.strip()]
        out[f"{path.parent.name}/{path.stem}"] = [(e["entity_id"], e["entity_type"], e["event_type"], e["data"],
                                                   e.get("metadata") or {}) for e in rows]
    return out


def replayed() -> dict[str, str]:
    """Each corpus record, as the running handlers build it, by a digest of its states."""
    from celerp.projections.engine import ProjectionEngine

    digests: dict = {}
    for source, ledger in _ledgers().items():
        states: dict[str, dict] = {}
        for entity_id, entity_type, event_type, data, metadata in ledger:
            entry = SimpleNamespace(entity_id=entity_id, entity_type=entity_type, event_type=event_type,
                                    data=data, metadata_=metadata)
            states[entity_id] = ProjectionEngine.replay(dict(states.get(entity_id) or {}), entry)
            # Every state the record passes through, so an amount a later event replaces still counts.
            digests.setdefault(f"{source}/{entity_id}", hashlib.sha256()).update(
                json.dumps(states[entity_id], sort_keys=True, default=str).encode())
    return {key: digest.hexdigest() for key, digest in digests.items()}


def test_records_built_differently_need_a_projection_semantics_bump():
    from celerp.services.dev_release_guard import PROJECTION_SEMANTICS

    pinned = json.loads(PINNED.read_text())
    assert pinned["projection_semantics"] == PROJECTION_SEMANTICS, (
        "PROJECTION_SEMANTICS changed: regenerate the pinned records (python tests/test_projection_semantics_pinned.py)")
    now = replayed()
    changed = sorted(k for k in pinned["records"] if now.get(k) != pinned["records"][k])
    assert not changed, (
        "The projection handlers build these records differently from the same ledger events: bump "
        f"PROJECTION_SEMANTICS (celerp/services/dev_release_guard.py), then regenerate: {changed[:10]}")
    assert now.keys() == pinned["records"].keys(), "the corpus changed: regenerate the pinned records"


if __name__ == "__main__":
    sys.path[:0] = [str(HERE.parent), str(HERE)]
    import conftest  # noqa: F401  (registers the bundled modules' projection handlers)
    conftest._ensure_slots()
    from celerp.services.dev_release_guard import PROJECTION_SEMANTICS

    PINNED.write_text(json.dumps({"projection_semantics": PROJECTION_SEMANTICS, "records": replayed()},
                                 indent=1, sort_keys=True) + "\n")
    print(f"pinned {PINNED}")
