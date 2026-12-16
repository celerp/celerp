# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1

"""An online payment keeps its release and its card disputes no invoice holds

Revision ID: j3f5a7c9d1e4
Revises: i2e4f6a8b0c3
Create Date: 2026-12-14

receipt_allocations keeps, by payment reference, when Stripe released the payment and the
card disputes of it no invoice holds, so a reallocation, a deletion or a company that is
gone never drops them. A release or a dispute step can arrive before any allocation, so
seq may be NULL. The disputes kept on unmatched payments move to their payment's row,
each dispute's steps merged by step (_merge_dispute_step), so no part's account of a step
is lost and two different accounts of one step refuse the upgrade, naming the payment;
unmatched_payments.disputes is dropped. unmatched_refunds.allocation_seq keeps which
allocation a refund's routing came from; a refund kept before it has none. follow_up names
the companies a reset or a restore moved a part of the payment to whose own transaction has
not yet recorded what follows it there. A downgrade refuses, naming them, while any payment
keeps a release, a dispute or a follow-up here or has a row no allocation wrote, or a refund
keeps its allocation (the old schema has nowhere to keep them).
"""

from __future__ import annotations

import json

import sqlalchemy as sa
from alembic import op

from celerp.json_text import dump_json
from celerp.migrations._locks import lock_tables
from celerp.services.payments import DISPUTE_STATES, Refused, _merge_dispute_step

revision = "j3f5a7c9d1e4"
down_revision = "i2e4f6a8b0c3"
branch_labels = None
depends_on = None


def _merged(receipt: str, dispute_id: str, parts: list[dict]) -> dict:
    """One dispute of *receipt* as its parts kept it: every pending step merged by step
    (_merge_dispute_step), in the order a dispute goes through them, and where it stands as the
    furthest part has it. Two accounts of one step, or two outcomes where it stands, refuse."""
    pending: list[dict] = []
    try:
        for part in parts:
            for step in part.get("pending") or []:
                pending = _merge_dispute_step(pending, step, receipt, dispute_id)
    except Refused:
        raise RuntimeError(f"Cannot upgrade: payment {receipt} keeps two different accounts of one step "
                           f"of card dispute {dispute_id}") from None
    order = DISPUTE_STATES.index
    furthest = max(order(p["state"]) for p in parts)
    standing = {(p["state"], p.get("outcome")) for p in parts if order(p["state"]) == furthest}
    if len(standing) > 1:
        raise RuntimeError(f"Cannot upgrade: payment {receipt} keeps two outcomes of card dispute {dispute_id}")
    (state, outcome), = standing
    return {"pending": sorted(pending, key=lambda s: order(s["state"])), "state": state, "outcome": outcome}


def upgrade() -> None:
    bind = op.get_bind()
    lock_tables(bind, "unmatched_payments", "receipt_allocations")
    parts: dict[str, dict[str, list[dict]]] = {}
    for reference, disputes in bind.execute(sa.text(
            "SELECT reference, disputes FROM unmatched_payments WHERE disputes IS NOT NULL ORDER BY reference")):
        held = json.loads(disputes) if isinstance(disputes, str) else disputes
        for dispute_id, dispute in (held or {}).items():
            parts.setdefault(reference.split(":", 1)[0], {}).setdefault(dispute_id, []).append(dispute)
    kept = {receipt: {d: _merged(receipt, d, p) for d, p in sorted(disputes.items())}
            for receipt, disputes in parts.items()}
    op.alter_column("receipt_allocations", "seq", existing_type=sa.BigInteger, nullable=True)
    op.add_column("receipt_allocations", sa.Column("released_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("receipt_allocations", sa.Column("disputes", sa.JSON, nullable=True))
    op.add_column("receipt_allocations", sa.Column("follow_up", sa.JSON, nullable=True))
    op.add_column("unmatched_refunds", sa.Column("allocation_seq", sa.BigInteger, nullable=True))
    for receipt, disputes in sorted(kept.items()):
        bind.execute(sa.text(
            "INSERT INTO receipt_allocations (reference, disputes) VALUES (:r, CAST(:d AS JSON)) "
            "ON CONFLICT (reference) DO UPDATE SET disputes = EXCLUDED.disputes"),
            {"r": receipt, "d": dump_json(disputes)})
    op.drop_column("unmatched_payments", "disputes")


def downgrade_refusal(bind) -> str | None:
    """Any payment keeping a release, a dispute or a follow-up here, or with a row no allocation wrote, and
    any refund keeping the allocation its routing came from, stops the downgrade, naming it."""
    held = [f"payment {r}" for r in bind.execute(sa.text(
        "SELECT reference FROM receipt_allocations WHERE disputes IS NOT NULL OR seq IS NULL "
        "OR released_at IS NOT NULL OR follow_up IS NOT NULL ORDER BY reference")).scalars()]
    held += [f"refund {r}" for r in bind.execute(sa.text(
        "SELECT DISTINCT refund_id FROM unmatched_refunds WHERE allocation_seq IS NOT NULL "
        "ORDER BY refund_id")).scalars()]
    if not held:
        return None
    return ("Cannot downgrade online payments keeping a release, a card dispute no invoice holds, a "
            "follow-up owed to a company or the allocation a refund follows: " + "; ".join(held))


def downgrade() -> None:
    bind = op.get_bind()
    lock_tables(bind, "unmatched_payments", "receipt_allocations")
    refusal = downgrade_refusal(bind)
    if refusal:
        raise RuntimeError(refusal)
    op.add_column("unmatched_payments", sa.Column("disputes", sa.JSON, nullable=True))
    op.drop_column("unmatched_refunds", "allocation_seq")
    op.drop_column("receipt_allocations", "follow_up")
    op.drop_column("receipt_allocations", "disputes")
    op.drop_column("receipt_allocations", "released_at")
    op.alter_column("receipt_allocations", "seq", existing_type=sa.BigInteger, nullable=False)
