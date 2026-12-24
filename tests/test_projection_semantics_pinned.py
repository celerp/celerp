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
RELEASED = sorted((HERE / "fixtures" / "released_ledgers").glob("*.json"))
LEDGERS = RELEASED + [HERE / "fixtures" / "pre366" / "mfg_runs.json"]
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
# A lot sold by the carat and weighed in carats, counted down by an event recorded before the
# event writer sealed the weight into it (engine._seal_net_weight): it replays as recorded.
_BY_WEIGHT = [
    ("item.created", {"sku": "M3", "quantity": 10, "sell_by": "carat", "weight": 10, "weight_unit": "carat",
                      "cost_price": 5}),
    ("item.quantity.adjusted", {"new_qty": 7}),
]
# A lot sold by the carat switched to pieces with no piece count, as a release before the switch
# was refused at command time recorded it: replaying it must never apply that refusal.
_SWITCHED = [
    ("item.created", {"sku": "M4", "quantity": 10, "sell_by": "carat", "weight": 10, "weight_unit": "carat"}),
    ("item.updated", {"fields_changed": {"sell_by": {"old": "carat", "new": "piece"}}}),
]
# A lot whose item data named the lots a merge came from, as a release before that name was
# kept to the merge event's metadata recorded it: the name never lands in the lot's state.
_LINEAGE = [
    ("item.created", {"sku": "M5", "quantity": 1, "sell_by": "piece", "merged_from": ["item:x"]}),
    ("item.updated", {"fields_changed": {"attributes": {"old": {}, "new": {"merged_from": ["item:y"]}}}}),
    ("item.updated", {"fields_changed": {"merged_from": {"old": None, "new": ["item:z"]}}}),
]


def _ledgers() -> dict[str, list[tuple]]:
    """Every corpus ledger as (entity_id, entity_type, event_type, data, metadata), by source."""
    out: dict[str, list[tuple]] = {"money": [("item:m1", "item", e, d, {}) for e, d in _MONEY]
                                   + [("item:m2", "item", e, d, {}) for e, d in _LEGACY]
                                   + [("item:m3", "item", e, d, {}) for e, d in _BY_WEIGHT]
                                   + [("item:m4", "item", e, d, {}) for e, d in _SWITCHED]
                                   + [("item:m5", "item", e, d, {}) for e, d in _LINEAGE]}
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


def _replay(ledger: list[tuple]):
    """Each state the running handlers build from ``ledger``, in order, as (entity_id, state)."""
    from celerp.projections.engine import ProjectionEngine

    states: dict[str, dict] = {}
    for entity_id, entity_type, event_type, data, metadata in ledger:
        entry = SimpleNamespace(entity_id=entity_id, entity_type=entity_type, event_type=event_type,
                                data=data, metadata_=metadata)
        states[entity_id] = ProjectionEngine.replay(dict(states.get(entity_id) or {}), entry)
        yield entity_id, states[entity_id]


def replayed() -> dict[str, str]:
    """Each corpus record, as the running handlers build it, by a digest of its states."""
    digests: dict = {}
    for source, ledger in _ledgers().items():
        # Every state the record passes through, so an amount a later event replaces still counts.
        for entity_id, state in _replay(ledger):
            digests.setdefault(f"{source}/{entity_id}", hashlib.sha256()).update(
                json.dumps(state, sort_keys=True, default=str).encode())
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


def test_a_recorded_switch_with_no_amount_of_the_new_kind_replays_as_recorded():
    """The refusal of a switch between kinds of unit with no amount of the new kind is a
    command-time rule: a ledger that recorded one replays it, the lot keeping its quantity."""
    (*_, (_, state)) = _replay([("item:m4", "item", e, d, {}) for e, d in _SWITCHED])
    assert (state["sell_by"], state["quantity"], state["weight"], state["weight_unit"]) == ("piece", 10, 10, "carat")



def test_released_fixed_asset_and_manufacturing_records_replay_as_the_release_stored_them():
    """A released ledger replayed by this build gives the fixed-asset and manufacturing records
    the release stored, amounts included (the items whose amounts this build works out another
    way keep the booked figure on upgrade: test_rebuild_keeps_booked_values). The pre-3.6.6 runs
    are left out: this build marks the work in progress those releases never tracked, for the
    upgrade to settle (test_pre366_runs)."""
    ledgers = _ledgers()
    checked = 0
    for path in RELEASED:
        for name, company in json.loads(path.read_text())["companies"].items():
            final = dict(_replay(ledgers[f"{path.stem}/{name}"]))
            for row in company.get("projections") or []:
                if row["entity_type"] == "mfg_order" or row["entity_id"].startswith("fa:"):
                    assert final.get(row["entity_id"]) == row["state"], (path.stem, name, row["entity_id"])
                    checked += 1
    assert checked, "no released fixed-asset or manufacturing record in the corpus"


if __name__ == "__main__":
    sys.path[:0] = [str(HERE.parent), str(HERE)]
    import conftest  # noqa: F401  (registers the bundled modules' projection handlers)
    conftest._ensure_slots()
    from celerp.services.dev_release_guard import PROJECTION_SEMANTICS

    PINNED.write_text(json.dumps({"projection_semantics": PROJECTION_SEMANTICS, "records": replayed()},
                                 indent=1, sort_keys=True) + "\n")
    print(f"pinned {PINNED}")
