# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""A stored money amount is never rebuilt from a per-unit figure.

A lot's cost, its goods basis, a landed pool or a moved claim's amount is the exact absolute
figure, kept as computed. Product code that writes one of them from a per-unit figure times a
quantity, or from an amount scaled by a quantity, must pass the product through a primitive that
judges or rounds the exact figure (round_basis with its storage check, round_money,
received_share, allocate_pro_rata, money_value); written raw or through round_basis with the
check switched off, the stored figure can drift from the original by cents."""
from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
UNIT = re.compile(r"unit_cost|cost_price|unit_price|per_unit|unit_landed|landed_unit|unit_value|_unit\b", re.I)
QTY = re.compile(r"qty|quantity|units|received|take|taken|pieces", re.I)
ABS = re.compile(r"cost|value|amount|total|basis|landed|freight|share|charge", re.I)
KEY = re.compile(r"^(cost_total|cost_base|cost_landed|landed_\w+|amount|cost|value)$")
NAME = re.compile(r"(cost_total|cost_base|cost_landed)$")
SEAL = {"round_money", "received_share", "allocate_pro_rata", "money_value"}


def _called(call: ast.Call) -> str:
    return getattr(call.func, "id", getattr(call.func, "attr", ""))


def _seals(call: ast.Call) -> bool:
    if _called(call) in SEAL:
        return True
    if _called(call) == "round_basis":
        refuse = {k.arg: k.value for k in call.keywords}.get("refuse")
        return not (isinstance(refuse, ast.Constant) and refuse.value is False)
    return False


def _round_trip(node: ast.AST, sealed: bool = False) -> ast.AST | None:
    """The first per-unit x quantity product or amount-by-quantity division in ``node`` that
    no sealing primitive encloses."""
    if isinstance(node, ast.Call) and _seals(node):
        sealed = True
    if not sealed and isinstance(node, ast.BinOp):
        left, right = ast.unparse(node.left), ast.unparse(node.right)
        if isinstance(node.op, ast.Mult) and ((UNIT.search(left) and QTY.search(right))
                                              or (UNIT.search(right) and QTY.search(left))):
            return node
        if isinstance(node.op, ast.Div) and ABS.search(left) and QTY.search(right):
            return node
    for child in ast.iter_child_nodes(node):
        if not isinstance(child, (ast.Lambda, ast.GeneratorExp, ast.ListComp)):
            hit = _round_trip(child, sealed)
            if hit is not None:
                return hit
    return None


def round_trips(src: str) -> list[tuple[int, str]]:
    """(line, stored name) of every amount written from an unsealed per-unit round trip."""
    found = []
    for node in ast.walk(ast.parse(src)):
        pairs: list[tuple[str, ast.AST, re.Pattern]] = []
        if isinstance(node, ast.Dict):
            pairs = [(k.value, v, KEY) for k, v in zip(node.keys, node.values)
                     if isinstance(k, ast.Constant) and isinstance(k.value, str)]
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Subscript) and isinstance(target.slice, ast.Constant) \
                        and isinstance(target.slice.value, str):
                    pairs.append((target.slice.value, node.value, KEY))
                elif isinstance(target, ast.Name):
                    pairs.append((target.id, node.value, NAME))
        elif isinstance(node, ast.Call):
            pairs = [(k.arg, k.value, KEY) for k in node.keywords if k.arg]
        found += [(value.lineno, name) for name, value, rx in pairs
                  if rx.search(name) and _round_trip(value) is not None]
    return found


def _product_files() -> list[Path]:
    files = []
    for top in ("celerp", "default_modules", "ui", "scripts"):
        for path in (ROOT / top).rglob("*.py"):
            rel = path.relative_to(ROOT).as_posix()
            if "/tests/" in rel or path.name.startswith("test_") or "/migrations/versions/" in rel:
                continue
            files.append(path)
    return files


def test_no_stored_amount_is_rebuilt_from_a_per_unit_figure():
    hits = [f"{p.relative_to(ROOT)}:{line} {name}" for p in _product_files()
            for line, name in round_trips(p.read_text(encoding="utf-8"))]
    assert not hits, "amounts rebuilt from a per-unit figure outside the money primitives:\n" + "\n".join(hits)


@pytest.mark.parametrize("src", [
    "cost_base = round_basis(to_decimal(current['cost_price']) * to_decimal(qty), refuse=False)",
    "parent_cost_total = round_basis(to_decimal(p.get('cost_price')) * to_decimal(p.get('quantity')), refuse=False)",
    "UnshippedClaim(amount=claim.amount * qty / claim.qty if claim.qty else 0.0)",
    "row = {'cost_total': to_float(unit_cost * quantity)}",
    "state['landed_freight'] = to_stored_float(freight_share * taken / units)",
])
def test_a_planted_round_trip_is_caught(src):
    assert round_trips(src)


@pytest.mark.parametrize("src", [
    "cost_base = round_basis(to_decimal(current['cost_price']) * to_decimal(qty), refuse='live')",
    "row = {'cost_total': round_basis(lot_cost_of_sale(lot) * quantity / sold)}",
    "UnshippedClaim(amount=to_stored_float(received_share(claim.amount, 0, qty, claim.qty, currency)))",
    "row = {'amount': to_stored_float(round_money(unit_cost * qty, currency))}",
    "cost = money_total((cost, to_decimal(qty) * to_decimal(lot.get('unit_cost'))))",
])
def test_a_sealed_or_weighting_figure_passes(src):
    assert not round_trips(src)
