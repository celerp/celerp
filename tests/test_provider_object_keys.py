# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""A provider object's id (a Stripe payout, refund or invoice) is unique everywhere, so the key
the books dedupe it by is that id alone: a company restored under a new id, or moved to another
machine, keeps its ledger as it was and must still find what it already posted for the object.
A person's request key is unique only within its company and is keyed with it.

The census reads every shipped source: a key built from a provider-named string (a literal
starting with a provider's name, or a name assigned one in the same function, or a loop's
name over a list given one, or a TransferCreate carrying one) never goes into a uuid5 together
with a company id, and every
transfer posted or looked up under such a key says ``provider=True`` (transfer_journal_id),
while a person's transfer does not."""

from __future__ import annotations

import ast

from shipped_sources import shipped_sources

PROVIDERS = ("stripe", "shopify", "woocommerce", "xero", "quickbooks")
COMPANY = frozenset({"company_id", "cid"})
# The transfer doors and where each takes its key: (positional index, keyword).
TRANSFER_KEYS = {"transfer_journal_id": (1, "key"), "posted_transfer": (2, "key"), "post_transfer": (3, "payload")}


def _name(node) -> str | None:
    return getattr(node, "attr", getattr(node, "id", None))


def _provider_literal(node) -> bool:
    head = node.values[0] if isinstance(node, ast.JoinedStr) and node.values else node
    return (isinstance(head, ast.Constant) and isinstance(head.value, str)
            and head.value.lower().startswith(PROVIDERS))


def _unpack(target, value):
    """(name, value) for each name a target binds, pairing a tuple target with a tuple value."""
    if isinstance(target, ast.Tuple) and isinstance(value, ast.Tuple):
        for pair in zip(target.elts, value.elts):
            yield from _unpack(*pair)
    elif isinstance(target, ast.Name):
        yield target, value


def _bindings(fn):
    """(name, value) for every name a function binds: by an assignment, and by a loop over a list
    written in the function, from each item the list is given (in its literal or appended to it)."""
    given: dict[str, list] = {}
    for node in ast.walk(fn):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                yield from _unpack(target, node.value)
                if isinstance(target, ast.Name) and isinstance(node.value, ast.List):
                    given.setdefault(target.id, []).extend(node.value.elts)
        elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "append"
              and isinstance(node.func.value, ast.Name) and len(node.args) == 1):
            given.setdefault(node.func.value.id, []).append(node.args[0])
    for node in ast.walk(fn):
        if isinstance(node, (ast.For, ast.AsyncFor)):
            listed = node.iter.elts if isinstance(node.iter, ast.List) else given.get(_name(node.iter), ())
            for item in listed:
                yield from _unpack(node.target, item)


class _Scope:
    """The names a function binds a provider-named string to, through tuples and loops as well."""

    def __init__(self, fn):
        self.provider: set[str] = set()
        pairs = list(_bindings(fn))
        while grown := {t.id for t, v in pairs if t.id not in self.provider and self.derived(v)}:
            self.provider |= grown

    def derived(self, node) -> bool:
        if node is None:
            return False
        if _provider_literal(node) or (isinstance(node, ast.Name) and node.id in self.provider):
            return True
        if isinstance(node, ast.JoinedStr):
            return any(self.derived(v.value) for v in node.values if isinstance(v, ast.FormattedValue))
        if isinstance(node, ast.Call) and _name(node.func) == "TransferCreate":
            return any(k.arg == "idempotency_key" and self.derived(k.value) for k in node.keywords)
        if isinstance(node, ast.IfExp):
            return self.derived(node.body) or self.derived(node.orelse)
        return False


def _key_arg(call: ast.Call, index: int, keyword: str):
    if len(call.args) > index:
        return call.args[index]
    return next((k.value for k in call.keywords if k.arg == keyword), None)


def _says_provider(call: ast.Call) -> bool:
    return any(k.arg == "provider" and isinstance(k.value, ast.Constant) and k.value.value is True
               for k in call.keywords)


def _census() -> tuple[list[str], dict[str, list[str]]]:
    wrong, seen = [], {"provider": [], "person": []}
    for rel, path in shipped_sources():
        if "/migrations/" in rel:
            continue
        for fn in ast.walk(ast.parse(path.read_text(), rel)):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            scope = _Scope(fn)
            for call in (n for n in ast.walk(fn) if isinstance(n, ast.Call)):
                where = f"{rel}:{call.lineno} {fn.name}"
                name = _name(call.func)
                if name == "uuid5":
                    names = {_name(n) for n in ast.walk(call)}
                    if names & COMPANY and any(scope.derived(a) for a in call.args):
                        wrong.append(f"{where}: a provider object's key minted with the company id")
                elif name in TRANSFER_KEYS:
                    provider = scope.derived(_key_arg(call, *TRANSFER_KEYS[name]))
                    seen["provider" if provider else "person"].append(where)
                    if provider != _says_provider(call):
                        wrong.append(f"{where}: {name} under a {'provider' if provider else 'person'}'s key "
                                     f"{'without' if provider else 'with'} provider=True")
    return wrong, seen


def test_a_provider_objects_key_never_holds_the_company_id():
    wrong, seen = _census()
    assert wrong == []
    # The census sees both kinds of transfer: the Stripe payout's and a person's.
    assert any("stripe_payouts.py" in w for w in seen["provider"]), seen
    assert any("create_transfer" in w for w in seen["person"]), seen


def test_the_census_reads_a_payout_key_through_its_names_and_its_transfer_request():
    fn = ast.parse(
        "async def f(session, cid, po, key):\n"
        "    paid_key, other = f'stripe-payout:{po}', 1\n"
        "    chosen = paid_key\n"
        "    await post_transfer(session, cid, None, TransferCreate(idempotency_key=chosen))\n"
        "    await posted_transfer(session, cid, key)\n").body[0]
    scope = _Scope(fn)
    calls = [n for n in ast.walk(fn) if isinstance(n, ast.Call) and _name(n.func) in TRANSFER_KEYS]
    assert [scope.derived(_key_arg(c, *TRANSFER_KEYS[_name(c.func)])) for c in calls] == [True, False]


def test_the_census_reads_a_key_through_a_loop_over_the_moves_it_was_listed_in():
    fn = ast.parse(
        "async def f(session, cid, po, key, day):\n"
        "    paid_key, reversed_key = f'stripe-payout:{po}', f'stripe-payout:{po}:reversed'\n"
        "    moves = []\n"
        "    moves.append((paid_key, day))\n"
        "    moves.append((reversed_key, day))\n"
        "    for move, when in moves:\n"
        "        await post_transfer(session, cid, None, TransferCreate(date=when, idempotency_key=move))\n"
        "    for back, when in [(reversed_key, day)]:\n"
        "        await post_transfer(session, cid, None, TransferCreate(date=when, idempotency_key=back))\n"
        "    asked = [(key, day)]\n"
        "    for mine, when in asked:\n"
        "        await posted_transfer(session, cid, mine)\n"
        "        await posted_transfer(session, cid, when)\n").body[0]
    scope = _Scope(fn)
    calls = [n for n in ast.walk(fn) if isinstance(n, ast.Call) and _name(n.func) in TRANSFER_KEYS]
    assert ([scope.derived(_key_arg(c, *TRANSFER_KEYS[_name(c.func)])) for c in calls]
            == [True, True, False, False])
