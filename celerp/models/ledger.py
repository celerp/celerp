# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1

from __future__ import annotations

import uuid

import sqlalchemy as sa
from sqlalchemy import DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from celerp.models.base import Base


# The reference a payment event names and the source key a journal entry is posted under, as
# the lookup indexes below hold them: a query compares ledger_field(...) so the index serves it.
PAYMENT_REFERENCE = "(data ->> 'reference')"
SOURCE_KEY = "(metadata ->> 'source_key')"


def ledger_field(expression: str):
    """*expression* (PAYMENT_REFERENCE or SOURCE_KEY) as a text column of a ledger select."""
    return sa.literal_column(expression, sa.Text)


class LedgerEntry(Base):
    __tablename__ = "ledger"
    __table_args__ = (
        Index("idx_ledger_company_entity", "company_id", "entity_id"),
        Index("idx_ledger_company_event_type", "company_id", "event_type"),
        Index("idx_ledger_company_ts", "company_id", "ts"),
        Index("idx_ledger_entity_type", "entity_type"),
        Index("idx_ledger_ts", "ts"),
        # The journal entries that name a document (GL Impact's lookup). Declared here so a
        # schema without it is never stamped past p9q0r1s2t3u4, which builds it concurrently.
        Index("ix_ledger_je_doc_refs_gin", sa.text("(metadata::jsonb) jsonb_path_ops"),
              postgresql_using="gin",
              postgresql_where=sa.text("event_type = 'acc.journal_entry.created'")),
        # The journal entries a record's cost postings are keyed under, by prefix (GL Impact's
        # cost-scope lookup). text_pattern_ops serves the prefix match under any collation.
        # Declared here so a schema without it is never stamped past t3u4v5w6x7y8.
        Index("ix_ledger_je_cost_scope", "company_id", "entity_id",
              postgresql_ops={"entity_id": "text_pattern_ops"},
              postgresql_where=sa.text("event_type = 'acc.journal_entry.created'")),
        # The payment events that recorded an online payment, by its reference, and the journal
        # entries keyed under a source key, by prefix (the Stripe balance move lookups of the
        # import that posted a move). text_pattern_ops serves the prefix match under any
        # collation. Declared here so a schema without them is never stamped past e6f3a9b4c1d5.
        Index("ix_ledger_payment_reference", "company_id", sa.text(PAYMENT_REFERENCE),
              postgresql_where=sa.text("event_type = 'doc.payment.received'")),
        Index("ix_ledger_je_source_key", "company_id", sa.text(f"{SOURCE_KEY} text_pattern_ops"),
              postgresql_where=sa.text("event_type = 'acc.journal_entry.created'")),
        # The entries that recorded what they moved on other documents' cost of sales, in the order
        # they are read, which is what makes the planner choose this index over the primary key.
        Index("ix_ledger_cogs_taken", "id",
              postgresql_where=sa.text("(metadata -> 'cogs_taken') IS NOT NULL")),
        # Idempotency is per-company: different companies legitimately reuse the
        # same key (e.g. doc numbers reset per company), so this must NOT be a
        # global unique — otherwise the second company to emit collides.
        UniqueConstraint("company_id", "idempotency_key", name="uq_ledger_company_idempotency"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    company_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid(as_uuid=True), ForeignKey("companies.id"), nullable=False)
    entity_id: Mapped[str] = mapped_column(Text, nullable=False)
    entity_type: Mapped[str] = mapped_column(String(64), nullable=False)
    event_type: Mapped[str] = mapped_column(String(128), nullable=False)
    data: Mapped[dict] = mapped_column(sa.JSON, nullable=False)
    actor_id: Mapped[uuid.UUID | None] = mapped_column(sa.Uuid(as_uuid=True), ForeignKey("users.id"), nullable=True)
    location_id: Mapped[uuid.UUID | None] = mapped_column(sa.Uuid(as_uuid=True), ForeignKey("locations.id"), nullable=True)
    source: Mapped[str] = mapped_column(String(128), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(255), nullable=False)
    metadata_: Mapped[dict | None] = mapped_column("metadata", sa.JSON, nullable=True)
    ts: Mapped[object] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
