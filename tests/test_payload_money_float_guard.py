# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
# CLASS money-stored-as-an-inexact-float (guard over every event payload and every money sum,
# difference, product and quotient).
"""An amount is stored only through the one storage check, money.to_stored_float (or
money.typed_float for a figure as typed), which refuses a figure the stored float would not read
back as exactly. This reads every event payload written in shipped code (the ``data=`` of any
call, and a dict handed to an ``emit`` call) and fails on a bare ``float(...)`` inside it, so an
amount cannot reach the books past that check. A quantity is not money: a ``float()`` stored
under a key that names a quantity is left alone.

An amount is also worked out exactly before it is stored: a sum, difference, product or quotient
of money is taken in Decimal (money.to_decimal, money.money_total) and converted once, so the
second guard fails on a ``float()`` of a money-named value used as an operand of arithmetic."""
from __future__ import annotations

import ast
import re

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


# A value is money when a name, attribute or key in it names money; a length, a share or a
# percentage of a cost is not.
_MONEY = {"amount", "cost", "price", "total", "balance", "debit", "credit", "subtotal", "tax", "discount",
          "fee", "value", "cogs", "paid", "due", "spend", "net"}
_NOT_MONEY = {"mm", "share", "pct", "percent", "qty", "quantity"}


def _names_money(node: ast.AST) -> bool:
    words = set()
    for n in ast.walk(node):
        text = (n.id if isinstance(n, ast.Name) else n.attr if isinstance(n, ast.Attribute)
                else n.value if isinstance(n, ast.Constant) and isinstance(n.value, str) else "")
        words.update(w for w in re.split(r"[^a-z]+", text.lower()) if w)
    return bool(words & _MONEY) and not words & _NOT_MONEY


def _money_float(node: ast.AST) -> bool:
    return (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "float"
            and bool(node.args) and _names_money(node.args[0]))


_ARITHMETIC = (ast.Add, ast.Sub, ast.Mult, ast.Div)


def _operands(node: ast.AST) -> list[ast.AST]:
    if isinstance(node, ast.BinOp) and isinstance(node.op, _ARITHMETIC):
        return [node.left, node.right]
    if isinstance(node, ast.AugAssign) and isinstance(node.op, _ARITHMETIC) and not isinstance(
            node.value, (ast.List, ast.ListComp, ast.Tuple)):
        return [node.value]
    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "sum" and node.args
            and isinstance(node.args[0], (ast.GeneratorExp, ast.ListComp))):
        return [node.args[0].elt]
    return []


def _float_arithmetic(tree: ast.AST) -> set[int]:
    return {node.lineno for node in ast.walk(tree)
            if any(_money_float(x) for operand in _operands(node) for x in ast.walk(operand))}


def test_no_money_is_summed_or_multiplied_as_a_float():
    sites = [f"{rel}:{line}" for rel, path in shipped_sources() if path.name != "money.py"
             for line in sorted(_float_arithmetic(ast.parse(path.read_text(encoding="utf-8"))))]
    assert not sites, ("money is worked out in binary floats instead of money.to_decimal/money_total: "
                       + ", ".join(sites))


def test_the_guard_sees_float_arithmetic_on_money():
    hit = ast.parse('a = float(state["cost_total"]) / qty\n'
                    'b = sum(float(e.get("debit") or 0) for e in entries)\n'
                    'c += float(row.amount)\n'
                    'd = round(float(value_mm) / dot, 0) + float(x["cost_share"]) * 2\n'
                    'e = float(to_decimal(cost) * qty)\n'
                    'f += [{"amount": float(a)}]')
    assert _float_arithmetic(hit) == {1, 2, 3}
