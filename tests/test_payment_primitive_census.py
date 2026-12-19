# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Census of every reader and writer of an online payment's allocation, its refunds, its
fees and disputes, and the removal of a payment recorded from the unmatched payments.

Each fact has one owning primitive in celerp/services/payments.py. The census walks the
whole application source (tests and migrations aside) and classes every function that
touches a fact: the PRIMITIVE itself, a function that CALLS the primitive, a HOLD whose
reason is written here, or a DOOR. A DOOR fails the suite, so a new reader or writer
cannot skip its primitive without a stated reason.

``census()`` returns the rows; ``python tests/test_payment_primitive_census.py`` prints
them for a review."""

from __future__ import annotations

import ast
from dataclasses import dataclass

from shipped_sources import shipped_sources

from celerp.services.payments import STRIPE

# Writes to an unmatched payment row that change what it holds; released_at, paid_at and
# who set it change no amount and no place.
_HOLDING_COLUMNS = {"amount_minor", "recorded_company", "recorded_document", "reference", "currency"}


@dataclass(frozen=True)
class Fact:
    name: str
    invariant: str
    owner: str                   # the primitive every toucher calls
    primitives: frozenset[str]   # the primitive and the steps it is built from
    holds: dict                  # function name -> why it may touch the fact without the owner


FACTS = (
    Fact("allocation", "I1 posted + unmatched = received", "conserve_receipt",
         frozenset({"_allocate", "record_stripe_payment"}),
         {"record_unmatched_payment": "moves one unmatched row whole onto its invoice: posts the row's own "
                                      "amount (amount_minor=kept.amount_minor, checked below) and marks it recorded "
                                      "in the same transaction",
          "return_unmatched": "the payment was deleted from its document in the same transaction "
                              "(delete_doc_payment, refused by the removal predicate); the whole row goes back",
          "unrecord_company": "the company is reset in the same transaction, its postings go with it; each "
                              "whole row goes back, or follows the copy that holds it (_relink_held)",
          "_relink_held": "names a locked waiting row recorded on the live invoice that already holds its "
                          "posting (holds_allocation, read by _recorded_holders); posts nothing, moves no amount"}),
    Fact("refund", "I2 a refund's active postings net to its provider transitions", "refund_postings",
         frozenset({"stripe_refund_key", "record_stripe_refund", "refund_applied_on", "stripe_refund_landing"}), {}),
    Fact("fee/dispute", "I3 a payment-level step posts once, on the books that first posted it", "posting_home",
         frozenset({"online_fees_key", "dispute_step_key", "create_for_online_fees", "record_stripe_dispute"}),
         {"ask_about_fee": "asks whether this company already booked the fee; posts nothing",
          "_dispute_posting": "reads where a dispute step of the payment is already posted (_first_posting, "
                              "the ledger read posting_home owns); posts nothing",
          "_place_receipt_disputes": "records a step kept while no invoice held the payment through "
                                     "_record_dispute_step on the invoice holding it now, unless posting_home's own "
                                     "ledger read (_first_posting, over every company) finds it already posted",
          "_move_dispute": "moves a recorded dispute with the share Stripe moved, under its own 'moved' key; "
                           "posts nothing, its postings stay on the books that first posted them",
          "record_stripe_balance_move": "payout reconciliation reads the fee entry by its key in the payout's "
                                        "company; posts nothing on the payment's books"}),
    Fact("removal", "I4 a recorded payment leaves its invoice only with nothing following on it",
         "returnable_payments", frozenset(), {}),
    Fact("opening", "GL opening balances hold every payment paid on or before their date",
         "refuse_in_opening", frozenset(), {}),
)
_FACT = {f.name: f for f in FACTS}


@dataclass(frozen=True)
class Row:
    fact: str
    path: str
    line: int
    function: str
    verdict: str   # PRIMITIVE | CALLS | HOLD | DOOR
    reason: str


def _sources():
    for rel, path in shipped_sources():
        if "/migrations/" not in rel:
            yield rel, ast.parse(path.read_text(encoding="utf-8"))


def _name(node) -> str | None:
    return getattr(node, "id", None) or getattr(node, "attr", None)


def _called(fn) -> set[str]:
    return {_name(c.func) for c in ast.walk(fn) if isinstance(c, ast.Call)}


def _writes_holding(fn) -> bool:
    """Whether *fn* inserts, deletes or re-places an unmatched payment row."""
    for node in ast.walk(fn):
        if isinstance(node, ast.Call) and _name(node.func) in {"insert", "delete"} \
                and any(_name(a) == "UnmatchedPayment" for a in node.args):
            return True
        if isinstance(node, ast.Call) and _name(node.func) == "values":
            inner = node.func.value if isinstance(node.func, ast.Attribute) else None
            while isinstance(inner, ast.Call) and isinstance(inner.func, ast.Attribute) and _name(inner.func) != "update":
                inner = inner.func.value
            if (isinstance(inner, ast.Call) and _name(inner.func) == "update"
                    and any(_name(a) == "UnmatchedPayment" for a in inner.args)
                    and {k.arg for k in node.keywords} & _HOLDING_COLUMNS):
                return True
        if isinstance(node, ast.Assign):
            for target in node.targets:
                for t in (target.elts if isinstance(target, ast.Tuple) else [target]):
                    if isinstance(t, ast.Attribute) and t.attr in {"recorded_company", "recorded_document"}:
                        return True
    return False


def _is_stripe(value) -> bool:
    """The provider source, written as the literal or as payments.STRIPE imported by name."""
    if isinstance(value, ast.Constant):
        return value.value == STRIPE
    return _name(value) == "STRIPE"


def _touches(fn, called: set[str]) -> set[str]:
    names = {_name(n) for n in ast.walk(fn)}
    strings = {n.value for n in ast.walk(fn) if isinstance(n, ast.Constant) and isinstance(n.value, str)}
    facts = set()
    if _writes_holding(fn) or "record_stripe_payment" in called:
        facts.add("allocation")
    if "stripe_refund_key" in names or "refund_postings" in called or any(s.startswith("stripe-refund:") for s in strings):
        facts.add("refund")
    if names & {"online_fees_key", "dispute_step_key"} or called & {"posting_home"}:
        facts.add("fee/dispute")
    if called & {"return_unmatched", "returnable_payments", "refuse_stripe_payment_removal"}:
        facts.add("removal")
    for call in (n for n in ast.walk(fn) if isinstance(n, ast.Call) and _name(n.func) == "apply_doc_payment"):
        if any(k.arg == "source" and _is_stripe(k.value) for k in call.keywords):
            facts.add("opening")
    return facts


def _verdict(fact: Fact, fn, called: set[str]) -> tuple[str, str]:
    if fn.name == fact.owner or fn.name in fact.primitives:
        return "PRIMITIVE", ""
    if fact.name == "removal":
        # The removal guard: callers that put a payment back are refused by the guard,
        # and the guard reads the one predicate.
        if "return_unmatched" in called and "refuse_stripe_payment_removal" not in called:
            return "DOOR", "puts a payment back without the removal guard"
        if fn.name in {"refuse_stripe_payment_removal", "stripe_held_refusal", "get_doc"} \
                and "returnable_payments" not in called:
            return "DOOR", "decides removal without returnable_payments"
        return "CALLS", ""
    if fact.name == "opening":
        if fn.name == "record_stripe_payment" and "refuse_in_opening" in called:
            return "CALLS", ""
        return "DOOR", "posts a provider payment outside record_stripe_payment"
    if fact.owner in called:
        return "CALLS", ""
    if fn.name in fact.holds:
        return "HOLD", fact.holds[fn.name]
    return "DOOR", f"touches {fact.name} without {fact.owner}"


def census() -> list[Row]:
    rows = []
    for rel, tree in _sources():
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            called = _called(fn)
            for fact in sorted(_touches(fn, called)):
                verdict, reason = _verdict(_FACT[fact], fn, called)
                rows.append(Row(fact, rel, fn.lineno, fn.name, verdict, reason))
    return rows


def _row(rows, fact, function) -> Row | None:
    return next((r for r in rows if r.fact == fact and r.function == function), None)


def test_every_reader_and_writer_goes_through_its_primitive():
    doors = [r for r in census() if r.verdict == "DOOR"]
    assert not doors, doors


def test_the_census_sees_every_known_door_of_each_fact():
    """The census is not vacuous: each fact's known writers and consumers are found and
    classed, so a renamed marker cannot quietly empty it."""
    rows = census()
    expected = {
        ("allocation", "receive_payment"): "CALLS", ("allocation", "_receive_split"): "CALLS",
        ("allocation", "_allocate"): "PRIMITIVE", ("allocation", "record_unmatched_payment"): "HOLD",
        ("allocation", "return_unmatched"): "HOLD", ("allocation", "unrecord_company"): "HOLD",
        ("allocation", "_relink_held"): "HOLD",
        ("refund", "_source_entries"): "CALLS", ("refund", "_person_refund_pieces"): "CALLS",
        ("refund", "record_stripe_refund"): "PRIMITIVE",
        ("fee/dispute", "receive_fees"): "CALLS", ("fee/dispute", "receive_dispute"): "CALLS",
        ("fee/dispute", "create_for_online_fees"): "PRIMITIVE",
        ("removal", "refuse_stripe_payment_removal"): "CALLS", ("removal", "stripe_held_refusal"): "CALLS",
        ("removal", "get_doc"): "CALLS", ("removal", "delete_doc_payment"): "CALLS",
        ("opening", "record_stripe_payment"): "CALLS",
    }
    found = {key: (r.verdict if (r := _row(rows, *key)) else None) for key in expected}
    assert found == expected


def test_unmatched_payments_and_refunds_are_written_only_by_the_payment_primitives():
    """The rows the primitives read (an unmatched payment's place, a kept refund's
    application and its failure's marker) are written in payments.py and nowhere else."""
    tables = {"UnmatchedPayment", "UnmatchedRefund"}
    outside = []
    for rel, tree in _sources():
        if rel in {"celerp/services/payments.py", "celerp/models/payment_closure.py"}:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and _name(node.func) in {"insert", "update", "delete", "add"} \
                    and any(_name(a) in tables or (isinstance(a, ast.Call) and _name(a.func) in tables)
                            for a in node.args):
                outside.append(f"{rel}:{node.lineno}")
    assert not outside, outside


def test_a_person_record_posts_the_row_it_moves_whole():
    """record_unmatched_payment's HOLD rests on posting exactly the unmatched row's amount."""
    for rel, tree in _sources():
        if rel != "celerp/services/payments.py":
            continue
        fn = next(n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef)
                  and n.name == "record_unmatched_payment")
        call = next(c for c in ast.walk(fn) if isinstance(c, ast.Call) and _name(c.func) == "record_stripe_payment")
        amount = next(k.value for k in call.keywords if k.arg == "amount_minor")
        assert ast.unparse(amount) == "kept.amount_minor"


if __name__ == "__main__":
    import sys
    rows = census()
    out = sys.stdout
    for r in rows:
        out.write(f"{r.verdict:9} {r.fact:11} {r.path}:{r.line} {r.function}  {r.reason}\n")
    counts = {v: sum(r.verdict == v for r in rows) for v in ("PRIMITIVE", "CALLS", "HOLD", "DOOR")}
    out.write(f"rows {len(rows)} " + " ".join(f"{k} {v}" for k, v in counts.items()) + "\n")
