# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
# CLASS money-stored-as-an-inexact-float (guard over every event payload).
"""An amount is stored only through the one storage check, money.to_stored_float (or
money.typed_float for a figure as typed), which refuses a figure the stored float would not read
back as exactly. This reads every event payload written in shipped code (the ``data=`` of any
call, and a dict handed to an ``emit`` call) and fails on a bare ``float(...)`` inside it, so an
amount cannot reach the books past that check. A quantity is not money: a ``float()`` stored
under a key that names a quantity is left alone."""
from __future__ import annotations

import ast

from shipped_sources import shipped_sources


def _is_quantity(key: ast.AST | None) -> bool:
    name = key.value.lower() if isinstance(key, ast.Constant) and isinstance(key.value, str) else ""
    return "qty" in name or "quantity" in name


def _payloads(call: ast.Call) -> list[ast.AST]:
    name = ast.unparse(call.func).split(".")[-1]
    found = [k.value for k in call.keywords if k.arg == "data"]
    return found + ([a for a in call.args if isinstance(a, ast.Dict)] if "emit" in name else [])


def _floats_in(node: ast.AST) -> set[int]:
    """Lines of a bare float() in a payload value, a quantity key's value left out."""
    if isinstance(node, ast.Dict):
        return {line for key, value in zip(node.keys, node.values) if not _is_quantity(key)
                for line in _floats_in(value)}
    here = {node.lineno} if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                             and node.func.id == "float") else set()
    return here.union(*(_floats_in(child) for child in ast.iter_child_nodes(node)))


def _bare_floats(tree: ast.AST) -> set[int]:
    return {line for call in ast.walk(tree) if isinstance(call, ast.Call)
            for payload in _payloads(call) for line in _floats_in(payload)}


def test_no_event_payload_stores_an_amount_through_a_bare_float():
    sites = [f"{rel}:{line}" for rel, path in shipped_sources()
             for line in sorted(_bare_floats(ast.parse(path.read_text(encoding="utf-8"))))]
    assert not sites, ("an event payload stores a float() past money.to_stored_float: " + ", ".join(sites))


def test_the_guard_sees_a_bare_float_in_a_payload():
    hit = ast.parse('emit_event(s, data={"quantity": float(qty), "cost": float(qty * price)})\n'
                    'await op.emit(i, "item", "e", {"value": {"rooms": float(v)}}, k)\n'
                    'emit_event(s, data={"new_qty": float(q)})')
    assert _bare_floats(hit) == {1, 2}
