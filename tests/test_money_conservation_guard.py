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
QTY = re.compile(r"qty|quantity|units|received|take|taken|pieces|\b[nq]\b", re.I)
ABS = re.compile(r"cost|value|amount|total|basis|landed|freight|share|charge", re.I)
KEY = re.compile(r"^(cost_total|cost_base|cost_landed|landed_\w+|amount|cost|value)$")
NAME = re.compile(r"(cost_total|cost_base|cost_landed)$")
SEAL = {"round_money", "received_share", "allocate_pro_rata", "money_value", "_kept_share"}


def _called(call: ast.Call) -> str:
    return getattr(call.func, "id", getattr(call.func, "attr", ""))


def _product(node: ast.AST, aliases: frozenset[str]) -> bool:
    """A per-unit figure times a quantity, written out (``state["unit_cost"] * n``)."""
    if isinstance(node, ast.Call) and _called(node) in ("to_decimal", "to_float", "max", "abs") and node.args:
        return any(_product(a, aliases) for a in node.args)
    if not (isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mult)):
        return False
    left, right = ast.unparse(node.left), ast.unparse(node.right)
    return bool((_per_unit(left, aliases) and QTY.search(right)) or (_per_unit(right, aliases) and QTY.search(left)))


def _seals(call: ast.Call, aliases: frozenset[str] = frozenset()) -> bool:
    if _called(call) == "round_money":
        # Rounding a per-unit figure times a quantity rounds the round trip, it does not undo it.
        return not (call.args and _product(call.args[0], aliases))
    if _called(call) in SEAL:
        return True
    if _called(call) == "round_basis":
        refuse = {k.arg: k.value for k in call.keywords}.get("refuse")
        return not (isinstance(refuse, ast.Constant) and refuse.value is False)
    return False


def _per_unit(text: str, aliases: frozenset[str]) -> bool:
    return bool(UNIT.search(text)) or any(re.search(rf"\b{a}\b", text) for a in aliases)


def _round_trip(node: ast.AST, aliases: frozenset[str] = frozenset(), sealed: bool = False,
                held: frozenset[str] = frozenset()) -> ast.AST | None:
    """The first per-unit x quantity product or amount-by-quantity division in ``node`` that
    no sealing primitive encloses. ``aliases`` are names a per-unit figure was copied to;
    ``held`` are names such a product was put in first."""
    if isinstance(node, ast.Call) and _seals(node, aliases):
        sealed = True
    if not sealed and isinstance(node, ast.Name) and node.id in held:
        return node
    if not sealed and isinstance(node, ast.BinOp):
        left, right = ast.unparse(node.left), ast.unparse(node.right)
        if _product(node, aliases):
            return node
        if isinstance(node.op, ast.Div) and ABS.search(left) and QTY.search(right):
            return node
    for child in ast.iter_child_nodes(node):
        if not isinstance(child, (ast.Lambda, ast.GeneratorExp, ast.ListComp)):
            hit = _round_trip(child, aliases, sealed, held)
            if hit is not None:
                return hit
    return None


_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)


def _scope(root: ast.AST):
    """Every node of one function (or the module), not of the functions inside it."""
    stack = list(ast.iter_child_nodes(root))
    while stack:
        node = stack.pop()
        yield node
        if not isinstance(node, _SCOPES):
            stack.extend(ast.iter_child_nodes(node))


def _scope_trips(root: ast.AST) -> list[tuple[int, str]]:
    nodes = list(_scope(root))
    assigns = [n for n in nodes if isinstance(n, ast.Assign)]
    # Names a per-unit figure is copied to (``per = lot["cost_price"]``), and names whose last
    # value is an unsealed product stored under another name (``owed = cost_price * q``).
    aliases = frozenset(t.id for n in assigns if UNIT.search(ast.unparse(n.value))
                        and not isinstance(n.value, ast.BinOp)
                        for t in n.targets if isinstance(t, ast.Name) and not UNIT.search(t.id))
    last = {t.id: n.value for n in sorted(assigns, key=lambda n: n.lineno)
            for t in n.targets if isinstance(t, ast.Name)}
    held = frozenset(name for name, value in last.items()
                     if isinstance(hit := _round_trip(value, aliases), ast.BinOp) and _product(hit, aliases))
    found = []
    for node in nodes:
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
                  if rx.search(name) and _round_trip(value, aliases, held=held) is not None]
    return found


def round_trips(src: str) -> list[tuple[int, str]]:
    """(line, stored name) of every amount written from an unsealed per-unit round trip."""
    tree = ast.parse(src)
    return [hit for root in (tree, *(n for n in ast.walk(tree) if isinstance(n, _SCOPES)))
            for hit in _scope_trips(root)]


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
    "state['cost_total'] = to_stored_float(round_money(state['unit_cost'] * n, currency))",
    "per = lot['cost_price']\nlot['cost_total'] = per * q",
    "def f(cost_price, q):\n    owed = cost_price * q\n    return {'amount': owed}",
])
def test_a_planted_round_trip_is_caught(src):
    assert round_trips(src)


@pytest.mark.parametrize("src", [
    "cost_base = round_basis(to_decimal(current['cost_price']) * to_decimal(qty), refuse='live')",
    "row = {'cost_total': round_basis(lot_cost_of_sale(lot) * quantity / sold)}",
    "UnshippedClaim(amount=to_stored_float(received_share(claim.amount, 0, qty, claim.qty, currency)))",
    "row = {'amount': to_stored_float(round_money(lot_cost_of_sale(lot), currency))}",
    "def f(lot):\n    owed = lot_cost_of_sale(lot)\n    return {'amount': round_money(owed, 'USD')}",
    "cost = money_total((cost, to_decimal(qty) * to_decimal(lot.get('unit_cost'))))",
])
def test_a_sealed_or_weighting_figure_passes(src):
    assert not round_trips(src)
