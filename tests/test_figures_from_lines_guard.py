# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""A document's figures come from its lines only when doc_money.figures_from_lines says so.

Every condition that decides whether a document's figures are worked out from its lines
(document_money, money_from_lines) or kept as typed (DOC_TOTAL_FIELDS) and asks about its lines
must ask that one predicate. The other ways of asking each break a document: ``"line_items" in
changes`` is true for an empty list and zeroes a typed total, and ``if lines`` keeps a total no
line supports once an edit takes every line away.
"""
from __future__ import annotations

import ast
import re

import pytest

from shipped_sources import APP_ROOTS, REPO, shipped_sources

FIGURE_DOORS = {"document_money", "money_from_lines", "DOC_TOTAL_FIELDS"}
PREDICATE = "figures_from_lines("
ASKS_LINES = re.compile(r"line")
_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)


def _name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Call):
        node = node.func
    return node.attr if isinstance(node, ast.Attribute) else node.id if isinstance(node, ast.Name) else None


def _bound(scope: ast.AST) -> dict[str, str]:
    """What each name assigned in ``scope`` holds, as source, so a condition that asks through a name
    (``has = bool(lines)``; ``if has:``) is read as what it asks."""
    out: dict[str, str] = {}
    for node in ast.walk(scope):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    out[target.id] = out.get(target.id, "") + " " + ast.unparse(node.value)
    return out


def gates_asking_lines_another_way(src: str) -> list[tuple[int, str]]:
    """(line, condition) of every condition gating a figure door that asks about lines without
    figures_from_lines."""
    tree = ast.parse(src)
    parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
    hits: set[tuple[int, str]] = set()
    for node in ast.walk(tree):
        if not ((isinstance(node, ast.Call) or isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load))
                and _name(node) in FIGURE_DOORS):
            continue
        child, scope, gates = node, None, []
        while child in parents and scope is None:
            parent = parents[child]
            if isinstance(parent, (ast.If, ast.IfExp, ast.While)) and child is not parent.test:
                gates.append(parent.test)
            if isinstance(parent, _SCOPES):
                scope = parent
            child = parent
        bound = _bound(scope or tree)
        for test in gates:
            text = ast.unparse(test)
            asked = text + "".join(bound.get(n.id, "") for n in ast.walk(test) if isinstance(n, ast.Name))
            if ASKS_LINES.search(asked) and PREDICATE not in asked:
                hits.add((test.lineno, text))
    return sorted(hits)


@pytest.mark.parametrize("src", [
    "if money_lines or 'line_items' in fields_changed:\n    money = document_money(merged, money_lines, c, keep_unrated_tax=True)",
    "values = {**(document_money(s, updated_lines, c, keep_unrated_tax=True) if updated_lines else {})}",
    "def f(state):\n    if not state.get('line_items'):\n        kept.update({k: state[k] for k in DOC_TOTAL_FIELDS})",
    "def f(lines):\n    has = bool(lines)\n    if has:\n        data.update(money_from_lines(data, c))",
])
def test_a_figure_door_that_asks_about_lines_another_way_is_caught(src):
    assert gates_asking_lines_another_way(src)


@pytest.mark.parametrize("src", [
    "if figures_from_lines(money_lines, state.get('line_items')):\n    money = document_money(merged, money_lines, c, keep_unrated_tax=True)",
    "if kind == 'doc' and (lines is not None or 'currency' in values) and figures_from_lines(state.get('line_items')):\n"
    "    values.update(document_money(merged, lines, c, keep_unrated_tax=True))",
    "if changed:\n    data.update(document_money(data, lines, c, keep_unrated_tax=False))",
])
def test_a_figure_door_that_asks_the_predicate_passes(src):
    assert not gates_asking_lines_another_way(src)


def test_every_figure_door_asks_figures_from_lines():
    hits = [f"{path.relative_to(REPO)}:{line} {test}"
            for rel, path in shipped_sources((*APP_ROOTS, "scripts")) if "/migrations/versions/" not in rel
            for line, test in gates_asking_lines_another_way(path.read_text(encoding="utf-8"))]
    assert not hits, "conditions deciding a document's figures by its lines without figures_from_lines:\n" + "\n".join(hits)
