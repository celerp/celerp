# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
# CLASS money-leaving-money-py-by-another-rule (guard over every server, module and UI source).
"""money.py owns money on the way in, through the books and on the way out. A money value is read
(to_decimal), totalled (money_total), rounded (round_money) and leaves only through money.py's
exits: stored as a float (to_stored_float, stored_parts), answered by an API or a file as exact
text (money_text), shown on a screen or in a notice (money_display), or, for a float stored as it
was read, handed on as that float (to_float). Anything else outside money.py is a door: a second
reader (float(), Decimal()), a second rounder (round(), .quantize()), a second summer (sum(),
math.fsum), a cents conversion (int(amount * 100)), a figure worked out in floats, or a figure
worked out in Decimal leaving by float(), to_float(), round() or a format spec, which drops the
cents of an amount past about 9e13.

``exit_doors`` names each door by its rule. A call is left alone only for a reason the code shows:
its argument is a constant, it reads or counts something that is not money (a quantity, a rate, a
share, a length, a duration: a name, attribute or key in it says so), or it is to_float of a value
read back from storage rather than worked out. A Numeric column holds money only at a scale that
keeps every currency's minor units."""
from __future__ import annotations

import ast
import io
import re
import subprocess
import tarfile
from collections import Counter
from decimal import Decimal
from functools import lru_cache, reduce

import pytest

from celerp.services.money import CURRENCY_DP
from shipped_sources import APP_ROOTS, MODULE_ROOT, REPO, shipped_sources

# What money.py hands back as an exact money figure: a value worked out from one of these is
# money in Decimal until it leaves through an exit.
_MONEY_DECIMALS = {"to_decimal", "money_total", "round_money", "round_places", "document_line_amount", "require_line_amount",
                   "unit_price_from_total", "money_number", "document_discount_amount", "discount_from_inputs",
                   "received_share", "allocate_pro_rata", "split_to_base", "Decimal"}
# Words that say a value is not money: a quantity, a rate or share, a count, a length, a time or
# a part of a fingerprint (hashed, never shown or stored as an amount).
_NOT_MONEY = {"qty", "quantity", "quantities", "weight", "pct", "percent", "percentage", "rate", "rates", "ratio",
              "hours", "minutes", "seconds", "days", "months", "years", "time", "len", "count", "mm",
              "gb", "pieces", "width", "height", "dpi", "size", "step", "decimals", "dp", "page", "index", "idx",
              "version", "score", "progress", "elapsed", "duration", "bytes", "units", "factor", "multiplier",
              "margin", "markup", "received", "fulfilled", "returned", "shipped", "available", "taken",
              "remaining", "consumed", "produced", "yield", "capacity", "level", "points", "tokens", "lat", "lng",
              "counted", "cq", "onhand", "hand", "avail", "at", "expires", "mins", "tolerance", "scale", "dim",
              "after", "every", "picked", "seq", "queue", "depth", "needed", "needs", "unlotted", "holds", "retry", "discarded", "shortfall", "fingerprint", "fraction", "created", "skipped"}
_EXITS = {"float", "to_float", "round"}
_MONEY_PY = "celerp/services/money.py"
_NUMERIC_SCALE = max(CURRENCY_DP.values())


def _words(node: ast.AST) -> set[str]:
    out: set[str] = set()
    for n in ast.walk(node):
        if isinstance(n, ast.Name):
            out |= set(re.split(r"[^a-z]+", n.id.lower()))
        elif isinstance(n, ast.Attribute):
            out |= set(re.split(r"[^a-z]+", n.attr.lower()))
        elif isinstance(n, ast.Constant) and isinstance(n.value, str):
            out |= set(re.split(r"[^a-z]+", n.value.lower()))
        elif isinstance(n, ast.Call) and _name(n) == "len":
            out.add("len")
    return out - {""}


def _not_money(node: ast.AST) -> bool:
    """A value the code shows is not money: its words say so; arithmetic is not money when an
    operand is not and none is a money.py figure (a quantity times to_decimal(price) is money)."""
    if isinstance(node, ast.BinOp):
        sides = (node.left, node.right)
        return any(_not_money(side) for side in sides) and not any(_money_figure(side) for side in sides)
    if isinstance(node, ast.Call) and _name(node) in _MONEY_DECIMALS and node.args:
        return _not_money(node.args[0])
    return _says_not_money(_words(node))


@lru_cache(maxsize=None)
def _name_not_money(name: str) -> bool:
    """A name whose words say it is no money (the app's money function names, judged once)."""
    return _not_money(ast.Name(id=name))


def _says_not_money(words: set[str]) -> bool:
    """A word, or the singular of a plural word (counts, weights), that says not money."""
    return bool((words | {w[:-1] for w in words if w.endswith("s")}) & _NOT_MONEY)


def _fn_words(fn: ast.AST) -> set[str]:
    return set(fn.name.strip("_").split("_"))


def _counting(elt: ast.AST) -> bool:
    """A summed element that counts: a constant, a truth (a comparison, ``not``, ``and``/``or``,
    bool(), an is...() test) or a whole number (int(), len())."""
    if _constant(elt) or isinstance(elt, (ast.Compare, ast.BoolOp)) or (
            isinstance(elt, ast.UnaryOp) and isinstance(elt.op, ast.Not)):
        return True
    return isinstance(elt, ast.Call) and (_name(elt) in {"bool", "int", "len"} or _name(elt).startswith("is"))


def _held(tree: ast.AST) -> set[int]:
    """Values the code around them shows are not money: given a name that says so (a keyword
    argument, a literal dict key or an assignment's one name: ``count=sum(...)``), or added to,
    taken from or compared with such a value (``qty - sum(gives)``; a quantity times a price is
    money, so a product proves nothing), and every part
    of such a value (``on_hand = free + sum(reserved)``)."""
    held: set[int] = set()
    for n in ast.walk(tree):
        named = None
        if isinstance(n, ast.keyword) and n.arg:
            named = (_words(ast.Name(id=n.arg)), n.value)
        elif isinstance(n, ast.Dict):
            held.update(id(v) for k, v in zip(n.keys, n.values)
                        if isinstance(k, ast.Constant) and isinstance(k.value, str) and _says_not_money(_words(k)))
        elif isinstance(n, (ast.Assign, ast.AnnAssign)) and n.value is not None:
            targets = n.targets if isinstance(n, ast.Assign) else [n.target]
            target = targets[0] if len(targets) == 1 else None
            if isinstance(target, ast.Subscript):
                target = target.slice if isinstance(target.slice, ast.Constant) else None
            if isinstance(target, (ast.Name, ast.Attribute, ast.Constant)):
                named = (_words(target), n.value)
        elif (isinstance(n, ast.BinOp) and isinstance(n.op, (ast.Add, ast.Sub))) or isinstance(n, ast.Compare):
            sides = [n.left, n.right] if isinstance(n, ast.BinOp) else [n.left, *n.comparators]
            if any(_not_money(side) for side in sides) and not any(_money_figure(side) for side in sides):
                held.update(id(side) for side in sides)
        if named and _says_not_money(named[0]):
            held.add(id(named[1]))
    for n in ast.walk(tree):
        if id(n) in held and (isinstance(n, (ast.BinOp, ast.UnaryOp, ast.Compare, ast.IfExp))
                              or (isinstance(n, ast.Call) and _name(n) in {"abs", "min", "max"})):
            held.update(id(c) for c in ast.iter_child_nodes(n))
    return held


def _money_figure(node: ast.AST) -> bool:
    """A money.py figure read from money: to_decimal(price), money_total(amounts)."""
    return isinstance(node, ast.Call) and _name(node) in _MONEY_DECIMALS and bool(node.args) \
        and not _constant(node.args[0]) and not _not_money(node.args[0])


def _name(call: ast.Call) -> str:
    func = call.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return ast.unparse(func).split(".")[-1]


def _constant(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) or (isinstance(node, ast.UnaryOp) and _constant(node.operand))


def _stored_read(node: ast.AST) -> bool:
    """A value read back as it was stored or typed: a key, an item, an attribute, typed text or a
    regex group of it, or one of those with a blank-to-zero fallback (``row.get("amount") or 0``),
    never a figure worked out."""
    if isinstance(node, ast.BoolOp):
        return all(_stored_read(v) or _constant(v) for v in node.values)
    if isinstance(node, ast.Call):
        return isinstance(node.func, ast.Attribute) and node.func.attr in ("get", "group", "strip")
    return isinstance(node, (ast.Subscript, ast.Attribute, ast.Name))


def _targets(node: ast.AST) -> set[str]:
    """The names an assignment to ``node`` binds: an item set (``out[key] = ...``) binds the
    container, never the key it is set under."""
    if isinstance(node, (ast.Subscript, ast.Attribute, ast.Starred)):
        return _targets(node.value)
    if isinstance(node, (ast.Tuple, ast.List)):
        return set().union(*map(_targets, node.elts))
    return {node.id} if isinstance(node, ast.Name) else set()


_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)


def _own_nodes(scope: ast.AST) -> list[ast.AST]:
    """The nodes of ``scope`` itself: every node under it but those of a function nested in it,
    which is its own scope. Walked once per scope and kept on it: every rule reads it."""
    if (out := getattr(scope, "_own", None)) is not None:
        return out
    out, todo = [], list(ast.iter_child_nodes(scope))
    while todo:
        n = todo.pop()
        out.append(n)
        if not isinstance(n, _SCOPES):
            todo.extend(ast.iter_child_nodes(n))
    scope._own = out
    return out


def _decimal_names(scope: ast.AST, inherited: frozenset[str] = frozenset()) -> set[str]:
    """Names a scope binds to a money Decimal or to arithmetic on one, with those of the
    scopes around it."""
    names: set[str] = set(inherited)
    while True:
        before = len(names)
        for n in _own_nodes(scope):
            if isinstance(n, (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.NamedExpr)) and n.value is not None \
                    and _is_decimal(n.value, names):
                for target in (n.targets if isinstance(n, ast.Assign) else [n.target]):
                    names |= _targets(target)
            elif isinstance(n, (ast.For, ast.comprehension)) and _is_decimal(n.iter, names):
                names |= _targets(n.target)
        names = {name for name in names if not _name_not_money(name)}
        if len(names) == before:
            return names



# Calls that hand back the value they are given.
_PASS_THROUGH = {"abs", "min", "max", "sum"}


def _value_nodes(node: ast.AST):
    """The nodes whose value ``node`` carries: never inside a money.py exit (its result is not a
    Decimal), a subscript key or a method's arguments (they pick the value, they are not it), or
    the arguments of any other function (what it hands back is its own value: a status, a
    label, a flag), or the test of a conditional (it picks the value) or a comparison (a flag)."""
    todo = [node]
    while todo:
        n = todo.pop()
        yield n
        if isinstance(n, ast.IfExp):
            todo.extend((n.body, n.orelse))
        elif isinstance(n, ast.Compare):
            continue
        elif isinstance(n, ast.Subscript):
            todo.append(n.value)
        elif isinstance(n, ast.Call):
            name = _name(n)
            if isinstance(n.func, ast.Attribute):
                todo.append(n.func.value)
            if name in _PASS_THROUGH or (isinstance(n.func, ast.Name) and name in _MONEY_DECIMALS):
                todo.extend(n.args)
        else:
            todo.extend(ast.iter_child_nodes(n))


def _is_decimal(node: ast.AST, names: set[str]) -> bool:
    """``node`` holds a money Decimal: a money.py figure (a constant or a value that is not money
    read as a Decimal is none) or a name bound to one."""
    return any((isinstance(n, ast.Call) and _name(n) in _MONEY_DECIMALS and bool(n.args)
                and not _constant(n.args[0]) and not _not_money(n.args[0]))
               or (isinstance(n, ast.Call) and f"{_name(n)}()" in names and not hasattr(Decimal, _name(n)))
               or (isinstance(n, ast.Name) and n.id in names) for n in _value_nodes(node))


def _money_functions(tree: ast.AST) -> frozenset[str]:
    """Functions of ``tree`` that hand back a money Decimal (alone, in a tuple or either branch
    of a conditional), so a name bound from a call to one holds money too. Each is named "name()",
    apart from the names a scope binds."""
    fns: set[str] = set()

    def figure(value: ast.AST, decimals: set[str]) -> bool:
        if isinstance(value, ast.Tuple):
            return any(figure(v, decimals) for v in value.elts)
        if isinstance(value, ast.IfExp):
            return figure(value.body, decimals) or figure(value.orelse, decimals)
        return isinstance(value, (ast.Call, ast.BinOp, ast.UnaryOp, ast.Name)) and _is_decimal(value, decimals)

    while True:
        before = len(fns)
        for fn in ast.walk(tree):
            if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) and f"{fn.name}()" not in fns \
                    and not _says_not_money(_fn_words(fn)):
                decimals = _decimal_names(fn, frozenset(fns))
                if any(isinstance(r, ast.Return) and r.value is not None and figure(r.value, decimals)
                       for r in _own_nodes(fn)):
                    fns.add(f"{fn.name}()")
        if len(fns) == before:
            return frozenset(fns)


def _door(call: ast.Call, decimals: set[str], operand: bool) -> str | None:
    name, arg = _name(call), (call.args[0] if call.args else None)
    if name == "reduce" and len(call.args) >= 2:
        return None if _constant(call.args[1]) or _not_money(call.args[1]) else "summer reduce"
    if name == "quantize":
        return None if _not_money(call.func.value) else "rounder .quantize"
    if name == "fsum":
        return "summer math.fsum"
    if name == "Numeric" and len(call.args) == 2 and all(isinstance(a, ast.Constant) for a in call.args):
        return None if call.args[1].value >= _NUMERIC_SCALE else "column Numeric scale"
    if arg is None or _constant(arg) or _not_money(arg):
        return None
    if name == "to_float" and operand:
        return "float arithmetic on to_float"
    if name in _EXITS and _is_decimal(arg, decimals):
        return f"exit {name}"
    if name == "to_float":
        return None if _stored_read(arg) else "exit to_float"
    if isinstance(call.func, ast.Name) and name in {"float", "Decimal"}:
        return f"reader {name}"
    if isinstance(call.func, ast.Name) and name == "round":
        return "rounder round"
    if isinstance(call.func, ast.Name) and name == "sum" and not (
            isinstance(arg, (ast.GeneratorExp, ast.ListComp)) and _counting(arg.elt)):
        return "summer sum"
    if isinstance(call.func, ast.Name) and name == "int" and isinstance(arg, ast.BinOp) and isinstance(arg.op, ast.Mult):
        return "cents int"
    return None


def _formatted(node: ast.AST) -> list[ast.AST]:
    """The values ``node`` writes through a format spec: f"{amount:.2f}", format(amount, ",.2f"),
    "%.2f" % amount, "{:.2f}".format(amount)."""
    if isinstance(node, ast.FormattedValue):
        return [node.value] if node.format_spec is not None else []
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod) and isinstance(node.left, ast.Constant) \
            and isinstance(node.left.value, str) and re.search(r"%[^%a-z]*[fFeEgG]", node.left.value):
        return list(node.right.elts) if isinstance(node.right, ast.Tuple) else [node.right]
    if not isinstance(node, ast.Call):
        return []
    if isinstance(node.func, ast.Name) and node.func.id == "format" and len(node.args) == 2:
        return node.args[:1]
    template = node.func.value if isinstance(node.func, ast.Attribute) and node.func.attr == "format" else None
    if isinstance(template, ast.Constant) and isinstance(template.value, str) and re.search(r"{[^{}]*:[^{}]*}", template.value):
        return [*node.args, *(k.value for k in node.keywords)]
    return []


def _fixed_point(node: ast.AST) -> list[ast.AST]:
    """The values ``node`` writes at a fixed number of places (f"{v:,.2f}", format(v, ".2f")):
    how an amount is shown; a "g" spec trims a quantity or a ratio."""
    if isinstance(node, ast.FormattedValue):
        spec = ast.unparse(node.format_spec).rstrip("'\"") if node.format_spec is not None else ""
        return [node.value] if spec.endswith(("f", "F")) else []
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "format" and len(node.args) == 2:
        spec = node.args[1]
        return node.args[:1] if isinstance(spec, ast.Constant) and str(spec.value).endswith(("f", "F")) else []
    return _formatted(node)


def _format_door(node: ast.AST, decimals: set[str]) -> bool:
    """A money Decimal written through a format spec."""
    return any(_is_decimal(value, decimals) and not _not_money(value) for value in _formatted(node))


# Values that are no figure: a collection or text added to another.
_NOT_FIGURES = (ast.List, ast.ListComp, ast.Tuple, ast.Set, ast.SetComp, ast.Dict, ast.DictComp, ast.GeneratorExp,
                ast.JoinedStr)


def _collection(node: ast.AST) -> bool:
    """A collection or text: a literal or comprehension, either branch of a choice, a slice of one."""
    if isinstance(node, ast.IfExp):
        return _collection(node.body) or _collection(node.orelse)
    if isinstance(node, ast.Subscript):
        return _collection(node.value)
    return isinstance(node, _NOT_FIGURES)


def _float_zero(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and type(node.value) is float


def _bindings(scope: ast.AST):
    """(target, value) of every plain binding of a scope (``=``, an annotated ``=``, ``:=``), a tuple
    unpacked from a tuple paired element by element (``a, b = x, y``)."""
    for n in _own_nodes(scope):
        if isinstance(n, (ast.Assign, ast.AnnAssign, ast.NamedExpr)) and n.value is not None:
            for target in (n.targets if isinstance(n, ast.Assign) else [n.target]):
                if isinstance(target, ast.Tuple) and isinstance(n.value, ast.Tuple) and len(target.elts) == len(n.value.elts):
                    yield from zip(target.elts, n.value.elts)
                else:
                    yield target, n.value


def _bound(scope: ast.AST, kind) -> set[str]:
    """Names a scope binds to a value of ``kind`` (``lines = []``, ``entries, bases = [], []``)."""
    return {t.id for t, v in _bindings(scope) if isinstance(t, ast.Name) and kind(v)}


def _keyed_add(node: ast.AST) -> tuple[ast.AST, ast.AST, bool] | None:
    """``totals[k] = totals.get(k, 0.0) + v`` (or ``+ a - b``) as (target, the values added, started
    at a float or a Decimal zero): a running total kept per key, the same add in place as ``+=``."""
    if not (isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Subscript)
            and isinstance(node.value, ast.BinOp) and isinstance(node.value.op, (ast.Add, ast.Sub))):
        return None
    get, target, added = node.value, node.targets[0], []
    while isinstance(get, ast.BinOp) and isinstance(get.op, (ast.Add, ast.Sub)):
        added.append(get.right)
        get = get.left
    if not (isinstance(get, ast.Call) and isinstance(get.func, ast.Attribute) and get.func.attr == "get"
            and ast.unparse(get.func.value) == ast.unparse(target.value)):
        return None
    start = get.args[1] if len(get.args) > 1 else None
    value = reduce(lambda a, b: ast.BinOp(left=a, op=ast.Add(), right=b), added[::-1])
    return target, value, start is not None and (_float_zero(start) or (
        isinstance(start, ast.Call) and _name(start) in {"Decimal", "_Dec"} and all(_constant(a) for a in start.args)))


def _element(node: ast.AST) -> bool:
    """A tuple element: a subscript by a whole-number constant (``before[1]``)."""
    return isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant) and type(node.slice.value) is int


def _running_sum(node: ast.AST, decimals: set[str], collections: set[str], floats: set[str]) -> bool:
    """Money added up in place: a Decimal (total += to_decimal(amount)), whose ambient context holds
    28 digits, so the total of amounts an earlier release could store depends on their order; or a
    float started at 0.0 (total += row["total"]), which loses cents past 15 digits; or a tuple
    element (pair[1] += value), whose start the scope cannot see. A total kept per key
    (_keyed_add) is the same add."""
    keyed = _keyed_add(node)
    if keyed:
        target, value, loose = keyed
    elif isinstance(node, ast.AugAssign) and isinstance(node.op, (ast.Add, ast.Sub)):
        target, value = node.target, node.value
        loose = (isinstance(target, ast.Name) and target.id in floats) or _element(target)
    else:
        return False
    named = target.id if isinstance(target, ast.Name) else None
    return not _constant(value) and not _collection(value) and named not in collections \
        and (_is_decimal(value, decimals) or _is_decimal(target, decimals) or loose) \
        and not _not_money(target) and not _not_money(value)


def _element_add(node: ast.AST, decimals: set[str], held: set[int]) -> bool:
    """Money added to a tuple element (``(n + q, before[1] + to_decimal(cost))``): a running total
    kept in a tuple, the same add as ``+=``."""
    return isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Sub)) and id(node) not in held \
        and any(_element(a) and not _not_money(a) and _is_decimal(b, decimals)
                for a, b in ((node.left, node.right), (node.right, node.left)))


def _field_arithmetic(node: ast.AST, held: set[int]) -> bool:
    """An answer field worked out from two stored values ({"balance": doc.debit - doc.credit}):
    floats added or taken away lose cents past 15 digits; money_total adds them exactly."""
    return isinstance(node, ast.Dict) and any(
        isinstance(k, ast.Constant) and isinstance(k.value, str) and isinstance(v, ast.BinOp)
        and isinstance(v.op, (ast.Add, ast.Sub)) and id(v) not in held and not _not_money(v)
        and all(isinstance(side, (ast.Attribute, ast.Subscript)) for side in (v.left, v.right))
        for k, v in zip(node.keys, node.values))


# What turns an amount into the text a screen, a printed page, an export or an input shows.
_SHOWN = frozenset({"fmt_money", "_fmt_money", "money_display", "money_text", "input_money", "totals_chips", "csv_amount"})


def _float_read(node: ast.AST, floats: set[str]) -> bool:
    """``node`` carries a float of an amount: float() or to_float() of a value that is no constant
    and not shown to be no money, or a name bound to one."""
    return any((isinstance(n, ast.Call) and _name(n) in ("float", "to_float") and bool(n.args)
                and not _constant(n.args[0]) and not _not_money(n.args[0]))
               or (isinstance(n, ast.Name) and n.id in floats) for n in _value_nodes(node))


def _float_names(scope: ast.AST, inherited: frozenset[str]) -> set[str]:
    """Names a scope binds to a float of an amount, with those of the scopes around it: a dict
    holding one is bound too, so the float is followed through a key it is kept under."""
    names = set(inherited)
    while True:
        before = len(names)
        for target, value in _bindings(scope):
            if _float_read(value, names) if not _collection(value) else \
                    isinstance(value, ast.Dict) and any(_float_read(v, names) for v in value.values):
                names |= {t for t in _targets(target) if not _name_not_money(t)}
        if len(names) == before:
            return names


def _walked(node: ast.AST) -> list[ast.AST]:
    """``ast.walk(node)``, walked once and kept on the node: the reach rules read it again per sink."""
    if (out := node.__dict__.get("_walked")) is None:
        out = node.__dict__["_walked"] = list(ast.walk(node))
    return out


def _same_value(node: ast.AST) -> set[str]:
    """The names whose own value ``node`` is, under another form: a name, either side of ``or``, either
    branch of a choice, or the argument of a call that hands its value back (to_decimal, abs)."""
    if isinstance(node, ast.Name):
        return {node.id}
    if isinstance(node, ast.BoolOp):
        return set().union(*map(_same_value, node.values))
    if isinstance(node, ast.IfExp):
        return _same_value(node.body) | _same_value(node.orelse)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in _PASS_THROUGH | _MONEY_DECIMALS:
        return set().union(*map(_same_value, node.args))
    return set()


def _reaching(tree: ast.AST, sinks: set[str], first_only: bool = False,
              seed: dict[str, set[int | str]] | None = None) -> dict[str, set[int | str]]:
    """The functions of ``tree`` that hand one of their parameters to a sink (every argument of it,
    or only its first), directly or through another such function (one of ``tree``'s own, or one
    of ``seed``, those it imports): name -> the positions and names of those parameters."""
    reach: dict[str, set[int | str]] = {name: set(params) for name, params in (seed or {}).items()}

    def reaches(fn: ast.AST, call: ast.Call, param: str) -> bool:
        if _name(call) in sinks:
            args = call.args[:1] if first_only else [*call.args, *(k.value for k in call.keywords)]
        else:
            args = [a for i, a in enumerate(call.args) if i in reach[_name(call)]] \
                + [k.value for k in call.keywords if k.arg in reach[_name(call)]]
        return any(isinstance(v, ast.Name) and v.id in carried(fn, param) for a in args for v in _value_nodes(a))

    aliases: dict[tuple[int, str], set[str]] = {}

    def carried(fn: ast.AST, param: str) -> set[str]:     # the parameter and the names fn binds to its value
        if (key := (id(fn), param)) not in aliases:
            names = {param}
            while True:
                before = len(names)
                for target, value in _bindings(fn):
                    if _same_value(value) & names:
                        names |= _targets(target)
                if len(names) == before:
                    break
            aliases[key] = names
        return aliases[key]

    while True:
        before = sum(map(len, reach.values()))
        for fn in _walked(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) or fn.name in sinks:
                continue
            calls = [c for c in _walked(fn) if isinstance(c, ast.Call) and (_name(c) in sinks or _name(c) in reach)]
            params = [*enumerate(fn.args.posonlyargs + fn.args.args), *((None, a) for a in fn.args.kwonlyargs)]
            for i, param in params:
                if any(reaches(fn, c, param.arg) for c in calls):
                    reach.setdefault(fn.name, set()).update({param.arg} if i is None else {i, param.arg})
        if sum(map(len, reach.values())) == before:
            return reach


def _module_name(rel: str) -> str:
    """The import name of an app source (a bundled module's package sits two folders down)."""
    parts = rel.removesuffix(".py").split("/")
    parts = (parts[2:] or parts) if parts[0] == MODULE_ROOT else parts
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


@lru_cache(maxsize=None)
def _app_modules() -> dict[str, tuple[str, object]]:
    return {_module_name(rel): (rel, path) for rel, path in shipped_sources(APP_ROOTS)}


@lru_cache(maxsize=None)
def _parsed(path) -> ast.AST:
    return ast.parse(path.read_text(encoding="utf-8"))


_WORKING: set[tuple[str, str]] = set()     # (module, sinks) being worked out: an import cycle


@lru_cache(maxsize=None)
def _module_reach(module: str, sinks: frozenset[str], first_only: bool) -> dict[str, set[int | str]]:
    entry = _app_modules().get(module)             # money.py's own functions are the primitives
    if entry is None or entry[0] == _MONEY_PY or (module, sinks) in _WORKING:
        return {}
    _WORKING.add((module, sinks))
    try:
        return _reach(_parsed(entry[1]), sinks, first_only)
    finally:
        _WORKING.discard((module, sinks))


def _imported_reach(tree: ast.AST, sinks: frozenset[str], first_only: bool) -> dict[str, set[int | str]]:
    """The functions ``tree`` imports from another app module that hand one of their parameters to
    a sink, under the name ``tree`` calls them by (a module imported whole: its functions' names)."""
    out: dict[str, set[int | str]] = {}
    for n in _walked(tree):
        if isinstance(n, ast.ImportFrom) and n.module and not n.level:
            reach = _module_reach(n.module, sinks, first_only)
            for a in n.names:
                if f"{n.module}.{a.name}" in _app_modules():
                    out.update(_module_reach(f"{n.module}.{a.name}", sinks, first_only))
                elif a.name in reach:
                    out[a.asname or a.name] = reach[a.name]
        elif isinstance(n, ast.Import):
            for a in n.names:
                out.update(_module_reach(a.name, sinks, first_only))
    return out


def _reach(tree: ast.AST, sinks: frozenset[str], first_only: bool = False) -> dict[str, set[int | str]]:
    """``_reaching`` through the module's own functions and those it imports, worked out once per tree."""
    cache = tree.__dict__.setdefault("_reach", {})
    if (sinks, first_only) not in cache:
        cache[sinks, first_only] = _reaching(tree, sinks, first_only, _imported_reach(tree, sinks, first_only))
    return cache[sinks, first_only]


def _shown(tree: ast.AST) -> dict[str, set[int | str]]:
    """The formatters (every argument shown), with the module's own functions, and those it
    imports from another app module, that show one of their parameters through one."""
    return _reach(tree, _SHOWN)


def _args_to(call: ast.Call, reach: dict[str, set[int | str]]) -> list[ast.AST]:
    """The arguments of ``call`` that a function of ``reach`` hands on to its sink."""
    name = _name(call)
    return [a for i, a in enumerate(call.args) if i in reach.get(name, ())] \
        + [k.value for k in call.keywords if k.arg in reach.get(name, ())]


def _shown_args(call: ast.Call, shown: dict[str, set[int | str]]) -> list[ast.AST]:
    """The arguments of ``call`` that end up shown as money text."""
    if _name(call) in _SHOWN:
        return [*call.args, *(k.value for k in call.keywords)]
    return _args_to(call, shown)


# A parameter that is a request's body: named so, or typed by a request model. A field of it is
# text a person, an API client, an agent or an import typed.
_REQUEST_NAMES = {"payload", "body", "form"}
_REQUEST_MODEL = re.compile(r"(Body|In|Payload|Request|Create|Update|Patch)$")


def _request_params(fn: ast.AST) -> set[str]:
    if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return set()
    args = fn.args.posonlyargs + fn.args.args + fn.args.kwonlyargs
    return {a.arg for a in args if a.arg in _REQUEST_NAMES
            or (a.annotation is not None and _REQUEST_MODEL.search(ast.unparse(a.annotation).split("|")[0].strip()))}


def _request_field(node: ast.AST, params: set[str], local: dict[str, ast.AST]) -> bool:
    """Whether ``node`` is a field of a request parameter (``payload.amount``, ``body["total"]``,
    ``payload.get("fee")``, ``payload.fee or 0``), directly or through a name bound to one."""
    if isinstance(node, ast.BoolOp):
        return _request_field(node.values[0], params, local)
    if isinstance(node, ast.Name):
        return node.id in local and _request_field(local[node.id], params, {})
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "get":
        node = node.func
    if not isinstance(node, (ast.Attribute, ast.Subscript)):
        return False
    owner = node.value
    return isinstance(owner, ast.Name) and (owner.id in params or (owner.id in local and _request_field(local[owner.id], params, {})))


_ROUNDERS = frozenset({"round_money", "to_stored_float"})


def _request_rounded(scope: ast.AST, rounding: dict[str, set[int | str]]) -> list[ast.Call]:
    """round_money or to_stored_float of a request's amount, or a call handing one to a function
    that rounds that parameter: a figure finer than its currency's minor unit is stored as another
    figure. money_value refuses it by name instead."""
    params = _request_params(scope)
    if not params:
        return []
    nodes = _own_nodes(scope)
    local = {n.targets[0].id: n.value for n in nodes if isinstance(n, ast.Assign) and len(n.targets) == 1
             and isinstance(n.targets[0], ast.Name)}
    local.update({g.target.id: g.iter for n in nodes if isinstance(n, ast.comprehension | ast.For)
                  for g in [n] if isinstance(g.target, ast.Name)})

    def handed(call: ast.Call) -> list[ast.AST]:
        return call.args[:1] if _name(call) in _ROUNDERS else _args_to(call, rounding)
    def money_field(node: ast.AST) -> bool:                # the field's own name judges it:
        while isinstance(node, ast.BoolOp):                # ``share.amount`` is an amount
            node = node.values[0]
        if isinstance(node, ast.Attribute):
            return not _name_not_money(node.attr)
        return not _not_money(node)
    return [n for n in nodes if isinstance(n, ast.Call)
            and any(money_field(a) and _request_field(a, params, local) for a in handed(n))]


def exit_doors(tree: ast.AST, shared: frozenset[str] | None = None) -> list[tuple[int, str]]:
    """(line, rule) of every door in ``tree``: each node judged in its own scope, with the names
    that scope and the scopes around it bind to money Decimals (and the functions that hand one
    back: the module's own, or ``shared``, those of the whole app)."""
    found: set[tuple[int, str]] = set()
    operands = {id(side) for n in ast.walk(tree) if isinstance(n, ast.BinOp) for side in (n.left, n.right)}
    held = _held(tree)
    shown = _shown(tree)
    rounding = _reach(tree, _ROUNDERS, first_only=True)
    todo: list[tuple[ast.AST, frozenset[str], frozenset[str]]] = [
        (tree, _money_functions(tree) if shared is None else shared, frozenset())]
    while todo:
        scope, inherited, inherited_reads = todo.pop()
        decimals, collections, floats = _decimal_names(scope, inherited), _bound(scope, _collection), _bound(scope, _float_zero)
        reads = _float_names(scope, inherited_reads)
        found.update((n.lineno, "request amount rounded, not refused (money_value)") for n in _request_rounded(scope, rounding))
        for node in _own_nodes(scope):
            if isinstance(node, _SCOPES):
                todo.append((node, frozenset(decimals), frozenset(reads)))
            if isinstance(node, ast.Call):
                rule = None if id(node) in held else _door(node, decimals, id(node) in operands)
                if rule:
                    found.add((node.lineno, rule))
                if any(_float_read(a, reads) for a in _shown_args(node, shown)):
                    found.add((node.lineno, "float shown as money"))
            if any(_float_read(v, reads) and not _not_money(v) for v in _fixed_point(node)):
                found.add((node.lineno, "float shown as money"))
            if _format_door(node, decimals):
                found.add((node.lineno, "exit format spec"))
            if _field_arithmetic(node, held):
                found.add((node.lineno, "float arithmetic in a field"))
            if _running_sum(node, decimals, collections, floats):
                found.add((node.lineno, "summer +="))
            if _element_add(node, decimals, held):
                found.add((node.lineno, "summer + element"))
    return sorted(found)


def _declared_money(tree: ast.AST) -> set[str]:
    """Functions of ``tree`` declared to hand back a Decimal whose name does not say it is no money
    (a rate, a factor), called from anywhere."""
    return {f"{fn.name}()" for fn in ast.walk(tree) if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef))
            and fn.returns is not None and re.search(r"\bDecimal\b", ast.unparse(fn.returns))
            and not _says_not_money(_fn_words(fn))}


# Money totals the release before this guard already worked out by another rule, frozen as
# (path, rule, source line). The list may only shrink: a site fixed is taken off it, and a site
# not on it fails the guard.
_BASELINE = (
    ('celerp/importers/adapters/manager_io/book.py', 'summer + element',
     'keys = [sb.target, *(sb.target + WRITTEN_OFF[want][0] for _ in sb.amounts[1:])]'),  # PR 438 owns the importers
    ('celerp/importers/adapters/odoo/book.py', 'summer +=',
     'held.amount += amount'),  # PR 438 owns the importers
    ('celerp/importers/adapters/odoo/book.py', 'summer +=',
     'held[target][1] += value or ZERO'),  # PR 438 owns the importers
    ('celerp/services/auto_je.py', 'summer +=',
     'own[code] = own.get(code, _Dec(0)) + to_decimal(share["base"])'),
    ('celerp/services/auto_je.py', 'summer sum',
     'params = {"sku": after.get("sku") or before.get("sku") or lot_id, "qty": f"{sum(held_here.values()):g}",'),
    ('celerp/services/auto_je.py', 'summer +=',
     'catalog_total += value'),
    ('celerp/services/auto_je.py', 'summer +=',
     'by_lot_account[row.state[LOT_ACCOUNT_FIELD]] = by_lot_account.get(row.state[LOT_ACCOUNT_FIELD], _Dec("0")) + value'),
    ('celerp/services/auto_je.py', 'summer +=',
     'catalog_total += in_production'),
    ('celerp/services/auto_je.py', 'summer +=',
     'left -= share'),
    ('celerp/services/auto_je.py', 'summer +=',
     'split[target] = split.get(target, _Dec("0")) + left'),
    ('celerp/services/journal_accounts.py', 'summer sum',
     'given = -sum((v for (f, code), v in delta.items() if f == fund_id'),
    ('celerp/services/journal_accounts.py', 'summer sum',
     'holdings = sum((v for code, v in balances.items()'),
    ('celerp/services/journal_accounts.py', 'summer sum',
     'allocated = round_money(sum((share for _, share in allocation), Decimal(0)), currency)'),
    ('celerp/services/journal_accounts.py', 'summer sum',
     'covered = sum((held[fund] for fund in holders), Decimal(0))'),
    ('default_modules/celerp-accounting/celerp_accounting/donors.py', 'summer + element',
     'given[party] = given.get(party, Decimal(0)) + amounts[1] - amounts[0]'),
    ('default_modules/celerp-accounting/celerp_accounting/fund_reports.py', 'summer + element',
     'on_day[line["account"]] = on_day.get(line["account"], Decimal(0)) + amounts[0] - amounts[1]'),
    ('default_modules/celerp-accounting/celerp_accounting/migration_sink.py', 'summer + element',
     'party_totals[bucket] = party_totals.get(bucket, Decimal(0)) + amounts[0] - amounts[1]'),
    ('default_modules/celerp-accounting/celerp_accounting/recognition.py', 'summer +=',
     'bucket["liability"] += held'),
    ('default_modules/celerp-accounting/celerp_accounting/recognition.py', 'summer +=',
     'bucket["opening"] += held'),
    ('default_modules/celerp-accounting/celerp_accounting/recognition.py', 'summer +=',
     'bucket[flow] += held if flow == "deferred" else -held'),
    ('default_modules/celerp-accounting/celerp_accounting/recognition.py', 'summer +=',
     'totals[fund]["closing"] += held - recognized[sid]'),
    ('default_modules/celerp-accounting/celerp_accounting/routes.py', 'summer + element',
     'balances[code] = balances.get(code, Decimal(0)) + amounts[0] - amounts[1]'),
    ('default_modules/celerp-accounting/celerp_accounting/routes.py', 'summer + element',
     'raw[code] = (d + amounts[0], c + amounts[1])'),
    ('default_modules/celerp-accounting/celerp_accounting/routes.py', 'summer + element',
     'net = amounts[0] - amounts[1]'),
    ('default_modules/celerp-accounting/celerp_accounting/routes.py', 'summer + element',
     'return {"je_id": je_id, "amount": None if amounts is None else to_stored_float(amounts[0] - amounts[1])}'),
    ('default_modules/celerp-accounting/celerp_accounting/routes.py', 'summer + element',
     'out[biggest] = (out[biggest][0], out[biggest][1] + residual)'),
    ('default_modules/celerp-accounting/celerp_accounting/routes.py', 'summer + element',
     'signed = amounts[0] - amounts[1]'),
    ('default_modules/celerp-accounting/celerp_accounting/routes.py', 'summer +=',
     'by_category[cat][code] = by_category[cat].get(code, Decimal(0)) + share'),
    ('default_modules/celerp-docs/celerp_docs/routes.py', 'summer sum',
     'allocated = sum((share for _, share in shares), Decimal(0))'),
    ('default_modules/celerp-docs/celerp_docs/routes.py', 'summer sum',
     'take = freight.sent_back(kind, sum(held.values(), Decimal(0)), units, before, line, line_before, currency)'),
    ('default_modules/celerp-docs/celerp_docs/routes.py', 'summer sum',
     'take = freight.sent_back(k, own + sum(held.values(), Decimal(0)), units, own_done, line,'),
    ('default_modules/celerp-docs/celerp_docs/routes.py', 'summer +=',
     'left -= within'),
    ('default_modules/celerp-docs/celerp_docs/routes.py', 'summer +=',
     'held[reason] = held.get(reason, 0.0) + take'),
    ('default_modules/celerp-docs/celerp_docs/routes.py', 'summer +=',
     'moved -= to_decimal(share)'),
    ('default_modules/celerp-fixed-assets/celerp_fixed_assets/calc/methods.py', 'summer +=',
     'share += digit / total'),
    ('default_modules/celerp-subscriptions/celerp_subscriptions/billing.py', 'summer sum',
     'await notify(session, company_id, "notice_catchup", "/subscriptions/catch-up", n=len(held), m=sum(held))'),
    ('celerp/importers/adapters/manager_io/book.py', 'summer +=',
     'paid[sb.target] = paid.get(sb.target, Decimal(0)) + sb.paid'),  # PR 438 owns the importers
    ('celerp/services/auto_je.py', 'summer +=',
     'backed_by_account[code] = backed_by_account.get(code, _Dec("0")) + net'),
    ('celerp/services/journal_accounts.py', 'summer +=',
     'running[key] = running.get(key, Decimal(0)) + amount'),
    ('default_modules/celerp-accounting/celerp_accounting/routes.py', 'summer +=',
     'by_currency[h.currency] = by_currency.get(h.currency, Decimal(0)) + amount'),
    ('default_modules/celerp-docs/celerp_docs/consignment_buy.py', 'summer +=',
     'back[row.entity_id] = back.get(row.entity_id, Decimal(0)) + take'),
    ('default_modules/celerp-docs/celerp_docs/consignment_buy.py', 'summer +=',
     'kept[group.line] = kept.get(group.line, Decimal(0)) + held * group.basis'),
    ('default_modules/celerp-docs/celerp_docs/routes.py', 'summer +=',
     'held[kind] = held.get(kind, Decimal(0)) + part'),
    ('default_modules/celerp-docs/celerp_docs/routes.py', 'summer +=',
     'lot_moved[code] = lot_moved.get(code, Decimal(0)) + given'),
    ('default_modules/celerp-fixed-assets/celerp_fixed_assets/fixaccount.py', 'summer +=',
     'used[key] = used.get(key, Decimal(0)) + take'),
    ('default_modules/celerp-fixed-assets/celerp_fixed_assets/recon.py', 'summer +=',
     'out[account] = out.get(account, Decimal(0)) + amount'),
    ('default_modules/celerp-fixed-assets/celerp_fixed_assets/recon.py', 'summer +=',
     'totals[base(u)] = totals.get(base(u), Decimal(0)) + u["amount"]'),
    ('default_modules/celerp-fixed-assets/celerp_fixed_assets/runs.py', 'summer +=',
     'credits[credit] = credits.get(credit, Decimal(0)) + it["amount"]'),
    ('default_modules/celerp-fixed-assets/celerp_fixed_assets/runs.py', 'summer +=',
     'debits[debit] = debits.get(debit, Decimal(0)) + it["amount"]'),
    ('celerp/services/auto_je.py', 'summer +=',
     'on_lots[e["account"]] = (on_lots.get(e["account"], _Dec(0)) + to_decimal(e.get("debit") or 0)'),
    ('celerp/services/journal_accounts.py', 'summer +=',
     'by_entry[entity_id] = by_entry.get(entity_id, Decimal(0)) + to_decimal(line.get("debit") or 0) \\'),
    ('celerp/services/journal_accounts.py', 'summer +=',
     'shares[None] = shares.get(None, Decimal(0)) + amount - covered'),
    ('default_modules/celerp-accounting/celerp_accounting/donors.py', 'summer +=',
     'given[party] = given.get(party, Decimal(0)) + amounts[1] - amounts[0]'),
    ('default_modules/celerp-accounting/celerp_accounting/fund_reports.py', 'summer +=',
     'on_day[line["account"]] = on_day.get(line["account"], Decimal(0)) + amounts[0] - amounts[1]'),
    ('default_modules/celerp-accounting/celerp_accounting/migration_sink.py', 'summer +=',
     'party_totals[bucket] = party_totals.get(bucket, Decimal(0)) + amounts[0] - amounts[1]'),
    ('default_modules/celerp-accounting/celerp_accounting/routes.py', 'summer +=',
     'balances[code] = balances.get(code, Decimal(0)) + amounts[0] - amounts[1]'),
    ('default_modules/celerp-accounting/celerp_accounting/routes.py', 'summer +=',
     'opening_raw[code] = opening_raw.get(code, Decimal(0)) + d - c'),
)


def app_doors() -> list[tuple[str, str, str]]:
    """Every door in the app outside money.py, as (path, rule, source line): a money function of
    any module is followed into every other one. A file it cannot read or parse fails it."""
    trees = {rel: (path, _parsed(path)) for rel, path in shipped_sources(APP_ROOTS)}
    shared = frozenset().union(*(_declared_money(t) | _money_functions(t)     # money.py's own figures are
                                 for rel, (_p, t) in trees.items() if rel != _MONEY_PY))  # _MONEY_DECIMALS
    out = []
    for rel, (path, tree) in trees.items():
        if rel != _MONEY_PY and (doors := exit_doors(tree, shared)):
            lines = path.read_text(encoding="utf-8").splitlines()
            out += [(rel, rule, lines[line - 1].strip()) for line, rule in doors]
    return out


@pytest.mark.timeout(240)  # reads every source file of the app: about 40 s of processor time
def test_no_money_leaves_money_py_by_another_rule():
    doors, frozen = Counter(app_doors()), Counter(_BASELINE)
    new, fixed = doors - frozen, frozen - doors
    assert not new, f"{sum(new.values())} money values read, rounded, totalled or sent out past money.py:\n" + \
        "\n".join(f"{p} {r}: {t}" for p, r, t in new)
    assert not fixed, "sites fixed or changed: take them off _BASELINE:\n" + "\n".join(f"{p} {r}: {t}" for p, r, t in fixed)


def _git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(REPO), *args], capture_output=True, text=True)


def test_baseline_holds_only_lines_main_already_had():
    """_BASELINE may freeze only what the release before the guard already had: every entry's line
    must stand, byte for byte, in its file at the merge base with main, so a line a branch wrote or
    changed can never be frozen."""
    if _git("rev-parse", "--verify", "-q", "origin/main").returncode:
        pytest.skip("needs origin/main to name the release before the guard")
    base = _git("merge-base", "HEAD", "origin/main")
    assert base.returncode == 0, base.stderr
    sha = base.stdout.strip()
    paths = sorted({path for path, _, _ in _BASELINE})
    # One git process for all of them: each start can take seconds on a slow disk.
    kept = subprocess.run(["git", "-C", str(REPO), "archive", sha, *paths], capture_output=True)
    assert kept.returncode == 0, f"the files could not be read at {sha[:12]}: {kept.stderr.decode()}"
    with tarfile.open(fileobj=io.BytesIO(kept.stdout)) as tar:
        at_base = {path: {ln.strip() for ln in tar.extractfile(path).read().decode().splitlines()} for path in paths}
    missing = [f"{path} {rule}: {text}" for path, rule, text in sorted(set(_BASELINE)) if text not in at_base[path]]
    assert not missing, f"lines not on main at {sha[:12]}: fix them, do not freeze them:\n" + "\n".join(missing)


# Money worked out outside money.py in ways a guard by money-named values missed.
_SCRATCH = {
    "float of a stored price": "def f(row):\n    return float(row['price'])\n",
    "sum of a list": "def f(line_amounts):\n    return sum(line_amounts)\n",
    "sum over a generic element": "def f(lines):\n    return sum(x for x in lines)\n",
    "quantize of a cost": "def f(cost):\n    return cost.quantize(Decimal('0.01'))\n",
    "math.fsum": "def f(rows):\n    return math.fsum(r['amount'] for r in rows)\n",
    "Decimal of text in a function named for a step":
        "def to_step(value, inc):\n    return float((Decimal(str(value)) / inc).quantize(Decimal(1)) * inc)\n",
    "abbreviated names": "def f(r):\n    return float(r['amt']) + float(r['tot'])\n",
    "cents by int": "def f(row):\n    return int(row['amount'] * 100)\n",
    "a Decimal total sent out as a float": "def f(rows):\n    net = money_total(rows)\n    return {'balance': to_float(net)}\n",
    "a Decimal total printed at a fixed precision": "def f(a):\n    return f\"{to_decimal(a):.2f}\"\n",
    "a column that cuts cents": "x = mapped_column(Numeric(20, 2))\n",
    "float arithmetic": "def f(row):\n    return to_float(row['amount']) * 2\n",
    "a price times a quantity": "def f(unit, qty):\n    pools = {}\n    pools['k'] = to_float(unit) * qty\n",
    "a running Decimal total": "def f(rows):\n    t = Decimal(0)\n    for r in rows:\n        t += to_decimal(r['a'])\n    return t\n",
    "a reduce over amounts": "def f(rows):\n    return functools.reduce(operator.add, (to_decimal(r['amount']) for r in rows))\n",
    "a float total started at zero": "def f(rows):\n    t = 0.0\n    for r in rows:\n        t += r['total']\n    return t\n",
    "a float total kept per key": "def f(rows):\n    t = {}\n    for r in rows:\n        t[r['k']] = t.get(r['k'], 0.0) + r['total']\n    return t\n",
    "a field worked out from two stored values": "def f(doc):\n    return {'balance': doc.debit - doc.credit}\n",
    "a Decimal total in a percent format": "def f(rows):\n    total = money_total(rows)\n    return '%.2f' % total\n",
    "a Decimal total in a format template": "def f(rows):\n    total = money_total(rows)\n    return '{:.2f}'.format(total)\n",
    "a total a helper hands back by name": "def _s(r):\n    t = to_decimal(r['a'])\n    return t\ndef f(r):\n    return to_float(_s(r))\n",
    "a float of an amount shown as money": "def f(row):\n    return fmt_money(to_float(row['total']), 'USD')\n",
    "a float of an amount shown through a name": "def f(row):\n    v = to_float(row.get('total') or 0)\n    return fmt_money(v, 'USD')\n",
    "a float of an amount shown through a module helper":
        "def _cell(val, c):\n    return fmt_money(val, c) if val else ''\ndef f(row):\n    return _cell(to_float(row['debit']), 'USD')\n",
    "a float of an amount shown through a helper's later parameter":
        "def _row(doc, discount, c):\n    return Span(fmt_money(discount, c))\ndef f(doc):\n    return _row(doc, to_float(doc['discount_amount']), 'USD')\n",
    "a float of an amount written at its currency's places": "def f(value, c):\n    return f\"{to_float(value):.{currency_dp(c)}f}\"\n",
    "a total handed back by a helper":
        "def _s(r):\n    return [], to_decimal(r['a'])\ndef f(r):\n    _l, t = _s(r)\n    return to_float(t)\n",
    "a request amount rounded": "def f(payload: PaymentIn):\n    return round_money(payload.amount, 'JPY')\n",
    "a request share's amount rounded":
        "def f(payload: TransferCreate):\n    return [round_money(s.amount, 'USD') for s in payload.allocation]\n",
    "a request amount handed to a function that rounds it":
        "def g(x, *, amount):\n    return round_money(amount, 'USD')\ndef f(payload):\n    return g(1, amount=payload.amount)\n",
    "a float of an amount kept in a dict, then shown":
        "def f(r, c):\n    d = {'v': to_float(r['total'])}\n    return fmt_money(d['v'], c)\n",
    "a float of an amount unpacked from a tuple, then shown":
        "def f(r, c):\n    a, b = to_float(r['debit']), to_float(r['credit'])\n    return fmt_money(a, c)\n",
    "a float of an amount bound by :=, then shown":
        "def f(r, c):\n    if (v := to_float(r['total'])):\n        return fmt_money(v, c)\n",
    "a float of an amount shown by another module's helper":
        "from ui.components.bank_groups import money\ndef f(r, c):\n    return money(to_float(r['balance']), c)\n",
    "a float of an amount shown by another module's helper, renamed":
        "from ui.components.journal import posting_money as cell\ndef f(r, c):\n    return cell(to_float(r['debit']), c)\n",
    "a request amount rounded through a name":
        "def f(body):\n    amount = body.get('amount') or 0\n    return to_stored_float(amount, 'USD')\n",
    "a share of an amount added per key":
        "def f(by, code, share):\n    by[code] = by.get(code, Decimal(0)) + to_decimal(share)\n",
    "an amount held added in place": "def f(held, rows):\n    held += money_total(r['amount'] for r in rows)\n",
    "an amount held sent out by float": "def f(held, fund, c):\n    return float(round_money(held[fund], c))\n",
    "a stock move's value added in place": "def f(by_move, r):\n    by_move[r['stock_move_id']] += to_decimal(r['value'])\n",
    "money added to a tuple element":
        "def f(back, k, q, cost):\n    before = back[k]\n    back[k] = (before[0] + q, before[1] + to_decimal(cost))\n",
    "money added to a tuple element in place": "def f(held, k, value):\n    held[k][1] += value\n",
    "a Decimal total kept per key": "def f(t, rows):\n    for k, v in rows:\n        t[k] = t.get(k, Decimal(0)) + v\n",
    "a net kept per key": "def f(t, e):\n    t[e['a']] = t.get(e['a'], 0.0) + to_decimal(e['credit']) - to_decimal(e['debit'])\n",
}


def test_the_guard_sees_every_scratch_money_computation():
    missed = [name for name, src in _SCRATCH.items() if not exit_doors(ast.parse(src))]
    assert not missed, f"the money exit guard misses: {missed}"


def test_the_guard_leaves_alone_what_the_code_shows_is_not_a_door():
    held = ("def f(row, lines, rate):\n"
            "    a = to_float(row.get('amount') or 0)\n"
            "    b = float(row['quantity'])\n"
            "    c = sum(1 for x in lines if x)\n"
            "    d = round(rate * 100, 2)\n"
            "    e = len(lines) + float('inf')\n"
            "    g = money_text(money_total(lines), 'USD')\n"
            "    h = sum(c.isdigit() for c in row) + sum(not c.isascii() for c in row)\n"
            "    i = {'count': sum(counts.values()), 'files': sum(1 for r in lines)}\n"
            "    open_steps = sum(counts.get(s, 0) for s in lines)\n"
            "    j = abs(qty - sum(gives[x] for x in lines)) + row['on_hand'] - sum(d['r'] for d in lines)\n"
            "    k = ('%d lines' % len(lines), '{} of {}'.format(row['name'], 3), {'created': row.created + c.created})\n"
            "x = mapped_column(Numeric(20, 4))\n")
    assert exit_doors(ast.parse(held)) == []


def test_the_guard_follows_a_money_function_of_another_module():
    """An amount another module hands back (declared a Decimal, or worked out as one) leaving by
    float is a door; a Decimal's own method of the same name is not that function."""
    helpers = ast.parse("def from_minor(a, c) -> Decimal:\n    return to_decimal(a)\n"
                        "def booked(r):\n    return money_total(r['lines'])\n"
                        "def normalize(r) -> Decimal:\n    return to_decimal(r)\n")
    shared = frozenset(_declared_money(helpers) | _money_functions(helpers))
    caller = ("def f(r, rates):\n"
              "    a = pay.from_minor(r['m'], 'USD')\n"
              "    b = to_float(booked(r))\n"
              "    t = money_total(rates)\n"
              "    return {'a': to_float(a), 'b': b, 's': f\"{t.normalize():f}\"}\n")
    assert [line for line, _ in exit_doors(ast.parse(caller), shared)] == [3, 5]
