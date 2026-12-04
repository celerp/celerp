# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""A selling quantity the server derives (a sell unit change that takes the item's own weight
or piece count as the new quantity) is checked exactly as a typed quantity: a finite number,
not negative, no finer than the new unit allows. A malformed stored weight or count is refused
naming the quantity, and nothing is written."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm.attributes import flag_modified

from celerp.models.ledger import LedgerEntry
from celerp.models.projections import Projection

ROOT = Path(__file__).resolve().parents[1]


async def _item(client, auth, session, sku: str, sell_by: str, stored: dict) -> str:
    r = await client.post("/items", headers=auth["headers"], json={
        "sku": sku, "name": sku, "quantity": 3, "sell_by": sell_by, "status": "draft"})
    assert r.status_code == 200, r.text
    item = r.json()["id"]
    # The stored measurement as a record an older release or an import left it.
    row = await session.get(Projection, (auth["company_id"], item))
    state = dict(row.state)
    attributes = dict(state.get("attributes") or {})
    if "pieces" in stored:
        attributes["pieces"] = stored["pieces"]
    state["attributes"] = attributes
    state.update({k: v for k, v in stored.items() if k != "pieces"})
    row.state = state
    flag_modified(row, "state")
    await session.commit()
    return item


async def _entries(session, auth, item: str) -> int:
    return await session.scalar(select(func.count()).select_from(LedgerEntry).where(
        LedgerEntry.company_id == auth["company_id"], LedgerEntry.entity_id == item))


@pytest.mark.parametrize("sell_by,new_unit,stored", [
    ("piece", "carat", {"weight": 1e300, "weight_unit": "carat"}),
    ("piece", "carat", {"weight": "NaN", "weight_unit": "carat"}),
    ("piece", "carat", {"weight": -1, "weight_unit": "carat"}),
    ("piece", "carat", {"weight": 1.23456, "weight_unit": "carat"}),
    ("carat", "piece", {"pieces": 1e300}),
    ("carat", "piece", {"pieces": "NaN"}),
    ("carat", "piece", {"pieces": -1}),
    ("carat", "piece", {"pieces": 2.5}),
], ids=["weight-1e300", "weight-nan", "weight-negative", "weight-finer", "pieces-1e300",
        "pieces-nan", "pieces-negative", "pieces-finer"])
async def test_a_derived_quantity_is_checked_as_a_typed_one(client, auth, session, sell_by, new_unit, stored):
    item = await _item(client, auth, session, "DQ-1", sell_by, stored)
    before = await _entries(session, auth, item)
    r = await client.patch(f"/items/{item}", headers=auth["headers"],
                           json={"fields_changed": {"sell_by": {"new": new_unit}}})
    assert r.status_code == 422, r.text
    detail = r.json()["detail"]
    assert detail["message"].startswith("Qty") or "quantity" in detail["message"], detail
    session.expire_all()
    state = (await session.get(Projection, (auth["company_id"], item))).state
    assert (state["sell_by"], state["quantity"]) == (sell_by, 3)
    assert await _entries(session, auth, item) == before


@pytest.mark.parametrize("sell_by,new_unit,stored,expected", [
    ("piece", "carat", {"weight": 1.25, "weight_unit": "carat"}, 1.25),
    ("carat", "piece", {"pieces": 4}, 4),
], ids=["weight", "pieces"])
async def test_a_well_formed_derived_quantity_is_written(client, auth, session, sell_by, new_unit, stored, expected):
    item = await _item(client, auth, session, "DQ-2", sell_by, stored)
    r = await client.patch(f"/items/{item}", headers=auth["headers"],
                           json={"fields_changed": {"sell_by": {"new": new_unit}}})
    assert r.status_code == 200, r.text
    session.expire_all()
    state = (await session.get(Projection, (auth["company_id"], item))).state
    assert (state["sell_by"], state["quantity"]) == (new_unit, expected)


def _quantity_change_writers():
    """Every write of a quantity into an item edit (fields_changed["quantity"] = ...) in the
    app and its modules, with the function it sits in."""
    for path in [*ROOT.glob("celerp/**/*.py"), *ROOT.glob("ui/**/*.py"), *ROOT.glob("default_modules/*/celerp_*/**/*.py")]:
        tree = ast.parse(path.read_text())
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for node in ast.walk(fn):
                if isinstance(node, ast.Assign) and any(
                        isinstance(t, ast.Subscript) and isinstance(t.slice, ast.Constant)
                        and t.slice.value == "quantity" and isinstance(t.value, ast.Attribute)
                        and t.value.attr == "fields_changed" for t in node.targets):
                    yield path.relative_to(ROOT).as_posix(), fn, node.lineno


def test_every_derived_quantity_is_written_before_the_quantity_checks():
    """A writer that derives an item's quantity puts it into the edit before the amount and
    precision checks run on it (_check_amount, validate_quantity), never after them."""
    writers = list(_quantity_change_writers())
    assert writers, "no derived quantity writer found: the scan no longer sees the edit"
    late = []
    for path, fn, line in writers:
        checks = [n.lineno for n in ast.walk(fn) if isinstance(n, ast.Call)
                  and getattr(n.func, "id", getattr(n.func, "attr", None)) in {"_check_amount", "validate_quantity"}]
        if not checks or min(checks) < line:
            late.append(f"{path}:{line} ({fn.name})")
    assert not late, f"derived quantity written after (or without) the quantity checks: {late}"
