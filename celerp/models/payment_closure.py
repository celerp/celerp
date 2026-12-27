# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1

from __future__ import annotations

import uuid
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from celerp.models.base import Base


class PaymentClosure(Base):
    """A request to Celerp Connect to close one company's online payments that has not
    been settled yet.

    Saved in its own transaction before Cloud is asked to prepare the closing, so it
    survives a crash at any later point. Once the reset that asked for it has
    committed or rolled back, the company is looked up: gone means Cloud is told to
    close the payments for good, still there means Cloud is told to reopen them. The
    row is removed once Cloud answers either for good. Until then Cloud refuses new
    payment pages for the company. Not company data: it must outlive the company it
    names, so the company is a plain value, not a reference."""

    __tablename__ = "payment_closures"

    operation_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid(as_uuid=True), primary_key=True)
    target_company: Mapped[uuid.UUID] = mapped_column(sa.Uuid(as_uuid=True), nullable=False, index=True)
    # The installation's payment generation when the request was made (PaymentRecovery).
    generation: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False)


class PaymentRecovery(Base):
    """A System Recovery restore of this installation, as Celerp Connect must learn of it.

    Written in the restore's own transaction, naming every company the restore brought
    back. Celerp Connect answers with the installation's new payment generation: closing
    requests from before the restore can no longer close payments for good, and the
    restored companies take payments again. Until Cloud has answered (``generation``
    is None) no company's payments can be closed. The generation of the latest restore
    is the current one: a restore drops the rows its backup held, which may be another
    computer's. Cloud delivers again every payment the installation ever recorded, so none is lost
    with the restore, and confirms the restore once they are recorded again."""

    __tablename__ = "payment_recoveries"

    recovery_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid(as_uuid=True), primary_key=True)
    company_ids: Mapped[list] = mapped_column(sa.JSON, nullable=False)
    generation: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False)


class UnmatchedPayment(Base):
    """An online payment Celerp Connect delivered that could not be recorded on its
    invoice: the company or the invoice no longer exists, or the invoice refused it.

    Kept so the money received is never lost from view; recorded before Cloud is told
    the payment arrived. Not company data: it must outlive the company it names, so
    the company and invoice are plain values, not references."""

    __tablename__ = "unmatched_payments"

    reference: Mapped[str] = mapped_column(sa.String(255), primary_key=True)
    amount_minor: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    currency: Mapped[str] = mapped_column(sa.String(8), nullable=False)
    former_company: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    # None for a payment that pays no invoice (one taken in Stripe outside an invoice).
    document: Mapped[str | None] = mapped_column(sa.String(255), nullable=True)
    received_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False)
    # When the customer paid, as the payment provider reported it; None when not reported.
    # A person sets it for a payment the provider never dated (``payments.set_unmatched_paid_date``).
    paid_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    # The user who set paid_at, None while it is the provider's: a time the provider
    # reports later replaces it.
    paid_at_set_by: Mapped[str | None] = mapped_column(sa.String(64), nullable=True)
    # When the payment stopped being linked to Stripe (Stripe was disconnected); applied
    # with the payment once it is recorded on its invoice. None while it is linked.
    released_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    # The company and invoice a person recorded it on from the unmatched payments
    # (``payments.record_unmatched_payment``); every later delivery of it, its refunds
    # and its release goes there. None while it is unmatched.
    recorded_company: Mapped[str | None] = mapped_column(sa.String(64), nullable=True, index=True)
    recorded_document: Mapped[str | None] = mapped_column(sa.String(255), nullable=True)


class ReceiptAllocation(Base):
    """The newest allocation of an online payment the installation applied, by the order
    the relay read it from Stripe (the delivery's allocation_seq): a delivery of an older
    allocation that arrives later, after its lease ran out or on a retry, changes nothing.
    Kept by the payment's reference, not company data, like the unmatched payments: it
    holds while the payment is posted, unmatched, moved or its company is gone.

    It also keeps what follows on the payment as a whole, so no allocation change drops it:
    when Stripe released it, the card disputes of it no invoice holds, and the companies a
    part of it was moved to whose books have not yet recorded what follows it."""

    __tablename__ = "receipt_allocations"

    reference: Mapped[str] = mapped_column(sa.String(255), primary_key=True)
    # None while no allocation was applied: a release or dispute step arrived first.
    seq: Mapped[int | None] = mapped_column(sa.BigInteger, nullable=True)
    # When Stripe released the payment (Stripe was disconnected); every part of it written
    # from then on is released with it (``payments._allocate``). None while it is linked.
    released_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    # The card disputes of the payment no invoice holds, keyed by dispute: one taken off the
    # share Stripe moved, in the shape a payment entry holds it, and the steps not recorded
    # on any invoice yet (``pending``: a step that arrived while the payment was unmatched or
    # its company gone, or the steps of a company that was reset). They go on the invoice
    # that holds the payment next (``payments._place_receipt_disputes``). None when none.
    disputes: Mapped[dict | None] = mapped_column(sa.JSON(none_as_null=True), nullable=True)
    # The companies (ids, sorted) a company reset or a restore moved a part of the payment to,
    # in its own transaction, whose own transaction has not yet recorded what follows that part
    # there (``payments._follow_up``); each is cleared only by that transaction. None when none.
    follow_up: Mapped[list | None] = mapped_column(sa.JSON(none_as_null=True), nullable=True)


class UnmatchedRefund(Base):
    """A change to a Stripe refund of an online payment, delivered by Celerp Connect, that
    could not be applied to the payment yet: the payment is among the unmatched
    payments or has not arrived, its company or invoice no longer exists, or the
    payment cannot take it. Kept with the unmatched payments under the payment's
    reference, with the books the payment was recorded on, and applied in the order
    Stripe reported, as soon as its payment is on its invoice.

    ``transition`` is "applied" (the refund succeeded) or "reversed" (an applied refund
    later failed or was canceled). ``cycle`` counts the times Stripe put the refund
    through: a refund undone and put through again is applied again in its next cycle,
    and a reversal undoes the refund applied in its own cycle."""

    __tablename__ = "unmatched_refunds"

    refund_id: Mapped[str] = mapped_column(sa.String(255), primary_key=True)
    cycle: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    transition: Mapped[str] = mapped_column(sa.String(16), primary_key=True)
    reference: Mapped[str] = mapped_column(sa.String(255), nullable=False, index=True)
    amount_minor: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    currency: Mapped[str] = mapped_column(sa.String(8), nullable=False)
    former_company: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    document: Mapped[str] = mapped_column(sa.String(255), nullable=False)
    # The order of the payment's allocation the delivery read its company and document from
    # (the relay's allocation_seq), None from a relay before it: a delivery read from a newer
    # allocation replaces them while the refund waits (``payments.receive_refund``).
    allocation_seq: Mapped[int | None] = mapped_column(sa.BigInteger, nullable=True)
    # When Stripe reported the change; None when not reported.
    occurred_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    context: Mapped[dict | None] = mapped_column(sa.JSON, nullable=True)
    received_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False)
    # The invoice and its company a person applied the refund to from the unmatched
    # payments (``payments.apply_unmatched_refund``), both None while it waits: Stripe's
    # reversal and a person's undo go there, and the company's deletion puts it back to
    # waiting. ``applications`` counts the times it was applied, so applying it again after
    # an undo is a new entry.
    applied_document: Mapped[str | None] = mapped_column(sa.String(255), nullable=True)
    applied_company: Mapped[str | None] = mapped_column(sa.String(64), nullable=True)
    applications: Mapped[int] = mapped_column(sa.Integer, nullable=False, server_default="0", default=0)
    # When Stripe's reversal and the refund it reverses (same refund and cycle) had both
    # arrived for a refund that names no invoice: the cycle is over, both rows are kept
    # closed so a delivery of either again changes nothing. None while it waits.
    closed_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)


# The kept refunds still in their cycle: every reader that applies, lists or counts a kept
# refund reads only these.
REFUND_OPEN = UnmatchedRefund.closed_at.is_(None)
