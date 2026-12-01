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
second guard fails on a float operand of money arithmetic: a ``float()`` of a money-named value,
a ``money.to_float`` result, or the result of a money-named function that returns a float.

money.py owns money: the third guard fails on a money value made a Decimal, a float or a rounded
figure (``Decimal()``, ``float()``, ``round()``) and on money totalled by ``sum()`` anywhere
else in the app (server, modules and UI), so a second reader, rounder or summer written with a
different body than money.to_decimal, to_float, round_money or money_total cannot sit beside
them."""
from __future__ import annotations

import ast
import re

from shipped_sources import APP_ROOTS, shipped_sources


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
_NOT_MONEY = {"mm", "share", "pct", "percent", "qty", "quantity", "weight", "pieces", "rate", "gb", "time",
              "hours"}


def _words(text: str) -> set[str]:
    return {w for w in re.split(r"[^a-z]+", text.lower()) if w}


def _names_money(node: ast.AST, generic: frozenset[str] = frozenset()) -> bool:
    """A name, attribute or key in ``node`` names money; a variable named in ``generic`` does not."""
    words = set()
    for n in ast.walk(node):
        words |= _words(n.id if isinstance(n, ast.Name) and n.id not in generic else "" if isinstance(n, ast.Name)
                        else n.attr if isinstance(n, ast.Attribute)
                        else n.value if isinstance(n, ast.Constant) and isinstance(n.value, str) else "")
    return bool(words & _MONEY) and not words & _NOT_MONEY


def _function_names_money(name: str) -> bool:
    words = _words(name)
    return bool(words & (_MONEY | {"money"})) and not words & _NOT_MONEY


def _returns_float(node: ast.AST) -> bool:
    return isinstance(node.returns, ast.Name) and node.returns.id == "float"


def _float_functions(trees) -> set[str]:
    """Money-named functions the app defines outside money.py that return a float."""
    return {n.name for tree in trees for n in ast.walk(tree)
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and _returns_float(n)
            and _function_names_money(n.name)}


def _called(node: ast.AST) -> str:
    return ast.unparse(node.func).split(".")[-1] if isinstance(node, ast.Call) else ""


def _money_float(node: ast.AST, float_functions: frozenset[str] = frozenset()) -> bool:
    return (_called(node) == "float" and isinstance(node.func, ast.Name) and bool(node.args)
            and _names_money(node.args[0])) or _called(node) == "to_float" or _called(node) in float_functions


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


def _inexact(node: ast.AST):
    """``node`` and what it holds, short of a money.to_decimal call: what that reads is exact."""
    yield node
    if _called(node) != "to_decimal":
        for child in ast.iter_child_nodes(node):
            yield from _inexact(child)


def _float_arithmetic(tree: ast.AST, float_functions: frozenset[str] = frozenset()) -> set[int]:
    """Lines of money arithmetic with a float operand; a function the module defines itself is
    judged by its own definition, not by another module's function of the same name."""
    own = {n.name: _returns_float(n) for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    float_functions = frozenset({f for f in float_functions if own.get(f, True)}
                                | {f for f, floats in own.items() if floats and _function_names_money(f)})
    return {node.lineno for node in ast.walk(tree)
            if any(_money_float(x, float_functions) for operand in _operands(node) for x in _inexact(operand))}


def _app_trees() -> dict[str, ast.AST]:
    return {rel: ast.parse(path.read_text(encoding="utf-8")) for rel, path in shipped_sources(APP_ROOTS)
            if path.name != "money.py"}


def test_no_money_is_summed_or_multiplied_as_a_float():
    trees = _app_trees()
    floats = frozenset(_float_functions(trees.values()))
    sites = [f"{rel}:{line}" for rel, tree in trees.items() for line in sorted(_float_arithmetic(tree, floats))]
    assert not sites, ("money is worked out in binary floats instead of money.to_decimal/money_total: "
                       + ", ".join(sites))


def test_the_guard_sees_float_arithmetic_on_money():
    hit = ast.parse('a = float(state["cost_total"]) / qty\n'
                    'b = sum(float(e.get("debit") or 0) for e in entries)\n'
                    'c += float(row.amount)\n'
                    'd = round(float(value_mm) / dot, 0) + float(x["cost_share"]) * 2\n'
                    'e = float(to_decimal(cost) * qty)\n'
                    'f += [{"amount": float(a)}]\n'
                    'g = lot_cost_of_sale(after) - lot_cost_of_sale(before)\n'
                    'h = to_float(row["amount"]) * 2\n'
                    'i = to_decimal(lot_cost_of_sale(after)) - to_decimal(to_float(row["amount"]))\n'
                    'def _money(v) -> Decimal: ...\n'
                    'j = _money(a) * _money(b)')
    assert _float_arithmetic(hit, frozenset({"lot_cost_of_sale"})) == {1, 2, 3, 7, 8}
    assert _float_functions([ast.parse("def lot_cost_of_sale(x) -> float: ...\ndef weight_total() -> float: ...")]) \
        == {"lot_cost_of_sale"}


_CONVERTERS = {"float", "Decimal", "round"}
# A parameter called only ``value`` is any value; it names money through its function's name.
_GENERIC = frozenset({"value"})


def _constant(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) or (isinstance(node, ast.UnaryOp) and isinstance(node.operand, ast.Constant))


def _converts_money(call: ast.Call, function: str) -> bool:
    """float(), Decimal() or round() of a money value, or map(float/Decimal, money): a money
    value named as such (a bare ``value`` is not), or any value in a function whose name names
    money."""
    name = call.func.id if isinstance(call.func, ast.Name) else ""
    if name == "map" and len(call.args) == 2 and isinstance(call.args[0], ast.Name):
        name, arg = call.args[0].id, call.args[1]
    else:
        arg = call.args[0] if call.args else None
    if name not in _CONVERTERS or arg is None or _constant(arg):
        return False
    return _names_money(arg, _GENERIC) or (_function_names_money(function) and not _words(ast.unparse(arg)) & _NOT_MONEY)


def _sums_money(call: ast.Call) -> bool:
    return (isinstance(call.func, ast.Name) and call.func.id == "sum" and bool(call.args)
            and isinstance(call.args[0], (ast.GeneratorExp, ast.ListComp)) and _names_money(call.args[0].elt))


def _unowned_money(tree: ast.AST) -> set[int]:
    """Lines outside money.py that convert, round or total money themselves."""
    found: set[int] = set()

    def visit(node: ast.AST, function: str) -> None:
        for child in ast.iter_child_nodes(node):
            inner = child.name if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else function
            if isinstance(child, ast.Call) and (_converts_money(child, function) or _sums_money(child)):
                found.add(child.lineno)
            visit(child, inner)

    visit(tree, "")
    return found


def test_money_is_converted_rounded_and_totalled_only_by_money_py():
    sites = [f"{rel}:{line}" for rel, tree in _app_trees().items() for line in sorted(_unowned_money(tree))]
    assert not sites, ("money converted, rounded or totalled outside money.py (use to_decimal, to_float, "
                       "round_money or money_total): " + ", ".join(sites))


def test_the_ownership_guard_sees_a_second_reader_rounder_or_summer():
    hit = ast.parse('def coerce_price(v):\n'
                    '    return float(v)\n'
                    'book = sum(round(e["amount"], 2) for e in rows)\n'
                    'x = Decimal(str(line.get("unit_price")))\n'
                    'y = list(map(float, amount_list))\n'
                    'z = Decimal(0) + float(weight_total) + Decimal(str(qty))\n'
                    'def count(rows):\n'
                    '    return float(len(rows)) + float(value) + Decimal(str(value)) + float(lot.value)\n'
                    'def fmt_money(value):\n'
                    '    return float(value)')
    assert _unowned_money(hit) == {2, 3, 4, 5, 8, 10}
