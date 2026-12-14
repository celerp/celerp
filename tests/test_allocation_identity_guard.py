# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Class closure for where a part of a split online payment is: every later delivery of
the payment follows each part under its own allocation key, where it is now
(payments.receipt_holdings), never under the payment's reference or the allocation
Stripe first sent. Checked on the source, so a new follow-on cannot skip it."""

from __future__ import annotations

import ast

from test_helpers import REPO_ROOT

_PAYMENTS = REPO_ROOT / "celerp" / "services" / "payments.py"
# The steps that write a follow-on onto one part of a payment, and the position of the
# allocation key they take it under.
_FOLLOWERS = {"_apply_release": 3, "_apply_parked_refunds": 3, "_apply_refund": 4}
# Later deliveries of a split payment that find its parts; receipt_holdings is the one
# reader of where they are.
_SPLIT_FOLLOW_ONS = {"_release_split", "_split_dispute_holder", "_put_disputes", "_place_receipt_disputes"}
_OTHER_READERS = {"recorded_homes", "recorded_on"}


def _functions():
    tree = ast.parse(_PAYMENTS.read_text(encoding="utf-8"))
    return {n.name: n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}


def _called(fn) -> set[str]:
    return {getattr(c.func, "id", None) or getattr(c.func, "attr", None)
            for c in ast.walk(fn) if isinstance(c, ast.Call)}


def test_a_split_payment_part_is_followed_under_its_own_key():
    """A function given a split's parts never hands a follow-on the payment's reference as
    the part's key, and nothing picks a part by its place in Stripe's first allocation."""
    wrong = []
    for name, fn in _functions().items():
        params = {a.arg for a in fn.args.args + fn.args.kwonlyargs}
        for node in ast.walk(fn):
            if (isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name) and node.value.id == "parts"
                    and isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, int)):
                wrong.append(f"{name}:{node.lineno} picks a part by its place")
            if "parts" in params and isinstance(node, ast.Call) and getattr(node.func, "id", None) in _FOLLOWERS:
                at = _FOLLOWERS[node.func.id]
                key = node.args[at] if len(node.args) > at else None
                if isinstance(key, ast.Name) and key.id == "reference":
                    wrong.append(f"{name}:{node.lineno} follows a part under the payment's reference")
    assert not wrong, wrong


def test_split_follow_ons_find_the_parts_where_they_are_now():
    """Releasing a split payment, finding the invoice a dispute of it is recorded on and putting
    the disputes a move carries where the payment is now read the parts from receipt_holdings
    only, each itself."""
    functions = _functions()
    for name in sorted(_SPLIT_FOLLOW_ONS):
        called = _called(functions[name])
        assert "receipt_holdings" in called, name
        assert not called & _OTHER_READERS, (name, sorted(called & _OTHER_READERS))


# Payment-level steps posted once for the whole payment; posting_home is the one place
# that names the books they post on, the first posting's books owning every later step.
_PAYMENT_LEVEL_STEPS = {"receive_fees", "receive_dispute"}


def test_fees_and_disputes_post_on_the_books_that_first_posted_them():
    """A fee or a dispute step finds its books through posting_home only, so a redelivery
    or a reinstatement never follows a part a person recorded after the first posting."""
    functions = _functions()
    for name in sorted(_PAYMENT_LEVEL_STEPS):
        called = _called(functions[name])
        assert "posting_home" in called, name
        assert not called & _OTHER_READERS, (name, sorted(called & _OTHER_READERS))
