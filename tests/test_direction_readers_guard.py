# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Each connector names its own records ("orders" on a store, "invoices" on Stripe), so
product code reads a per-record direction map only through the readers in
celerp.connectors.base (entity_allowed, flow_direction), which name a sync. A branch
that indexes a direction map by a literal record key works for one connector and goes
silent for the next."""
from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PRODUCT = [ROOT / "celerp", ROOT / "ui", *sorted((ROOT / "default_modules").glob("*/celerp_*"))]


def _names_directions(node: ast.AST) -> bool:
    name = node.id if isinstance(node, ast.Name) else node.attr if isinstance(node, ast.Attribute) else ""
    if isinstance(node, ast.BoolOp):  # (directions or {})
        return any(_names_directions(v) for v in node.values)
    if isinstance(node, ast.IfExp):  # (config.entity_directions if config else {})
        return _names_directions(node.body) or _names_directions(node.orelse)
    return name.endswith("directions")


def _literal_reads(tree: ast.AST):
    for node in ast.walk(tree):
        if isinstance(node, ast.Subscript) and _names_directions(node.value) \
                and isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, str):
            yield node.lineno, node.slice.value
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                and node.func.attr == "get" and _names_directions(node.func.value) \
                and node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
            yield node.lineno, node.args[0].value


def _hits(paths):
    for path in paths:
        for file in sorted(path.rglob("*.py")):
            if "tests" in file.relative_to(ROOT).parts:
                continue
            for line, key in _literal_reads(ast.parse(file.read_text(), str(file))):
                yield f"{file.relative_to(ROOT)}:{line} reads direction {key!r} by name"


def test_no_product_code_reads_a_direction_by_a_literal_record_key():
    assert list(_hits(PRODUCT)) == []


def test_the_guard_sees_each_spelling_of_a_literal_direction_read(tmp_path):
    (tmp_path / "x.py").write_text(
        'a = directions.get("orders", "off")\n'
        'b = config.entity_directions["products"]\n'
        'c = (directions or {}).get("invoices")\n'
        'd = directions.get(key)\n'
        'e = (config.entity_directions if config else {}).get("products")\n'
    )
    tree = ast.parse((tmp_path / "x.py").read_text())
    assert sorted(_literal_reads(tree)) == [(1, "orders"), (2, "products"), (3, "invoices"), (5, "products")]
