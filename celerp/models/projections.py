# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1

from __future__ import annotations

import sys
import uuid

import sqlalchemy as sa
from sqlalchemy import BigInteger, Boolean, DateTime, ForeignKey, PrimaryKeyConstraint, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from celerp.models.base import Base


# The asset a projection belongs to (an asset's movements carry it), as the index on it
# reads it: a query that filters on this expression uses ix_projections_asset.
ASSET_ID = sa.literal_column("(projections.state ->> 'asset_id')")
# Every character Python reads as a space (str.isspace()). A number is stored without them
# around it (strip_number), the only place this set is used: SQL never names it.
NUMBER_SPACE = "".join(c for c in map(chr, range(sys.maxunicode + 1)) if c.isspace())
# The ASCII spaces SQL trims, written as escapes so every statement and index definition is the
# same ASCII text in every server encoding and after a dump restored into any other.
_ASCII_SPACE = sa.literal_column(r"E' \t\n\r\f\x0b'", sa.Text)


def strip_number(number: str) -> str:
    """``number`` as a record stores it: without NUMBER_SPACE around it. Every writer of a
    number field stores it so, and the candidate a check reads is stripped the same, since it is
    the value that would be stored."""
    return number.strip(NUMBER_SPACE)


# The fields a Document or List holds a number in. Every write of one goes through
# require_number_free and stores the number it returns.
NUMBER_FIELDS = ("ref_id", "doc_number")


# The state field that holds the number a Document or List storage key holds, stripped, when
# the key carries spaces around it (an earlier version stored a record under its number as
# sent). Only strip_numbers writes it; no user surface shows it (JSON bodies drop it via shown_state).
KEY_FIELD = "key_number"


# What returned goods cost, as a Document holds it: the cost keys (is_cost_key) of each item of
# these lists, the COGS a note reversed, and the value of each excess it names.
_RETURN_COST_LISTS = ("received_items", "return_received_items")


def shown_state(state: dict, settings: dict | None, role: str | None) -> dict:
    """``state`` (a Document's or a List's, or what a return operation answers) as a JSON body
    shows it to ``role``: without KEY_FIELD, which numbering alone reads, and, for a role without
    view_inventory_costs, without what returned goods cost (_RETURN_COST_LISTS,
    total_cogs_reversed, each return_excess value), as every cost reader hides it. Every external
    representation of a document (list, read, search, export, the assistant's tools and every
    other route answer) passes here."""
    from celerp.services.activity_redaction import can_see_costs, is_cost_key
    shown = {f: v for f, v in state.items() if f != KEY_FIELD}
    if can_see_costs(settings, role):
        return shown
    shown.pop("total_cogs_reversed", None)
    for got in _RETURN_COST_LISTS:
        if isinstance(shown.get(got), list):
            shown[got] = [{k: v for k, v in x.items() if not is_cost_key(k)} if isinstance(x, dict) else x
                          for x in shown[got]]
    if isinstance(shown.get("return_excess"), list):
        shown["return_excess"] = [{k: v for k, v in x.items() if k != "value"} if isinstance(x, dict) else x
                                  for x in shown["return_excess"]]
    return shown


def _key_text(key: str) -> str:
    """The number the storage key ``key`` holds as written: the text after its first colon, or
    the whole key when it has none (key_number reads it so in SQL)."""
    head, colon, number = key.partition(":")
    return number if colon else key


def strip_numbers(state: dict, entity_id: str) -> bool:
    """Give each number ``state`` holds (NUMBER_FIELDS) as a record stores it (strip_number),
    and KEY_FIELD the number its storage key ``entity_id`` holds, stripped, when the key carries
    spaces around it (no KEY_FIELD otherwise); True when the state changed. Every replay of a
    Document or List event applies it, so whatever the event or an earlier version stored, the
    record holds its numbers stripped, and the upgrade's backfill and a restored backup store
    what a replay does. A key is never rewritten, so KEY_FIELD is how numbering reads its number."""
    wanted = {f: strip_number(v) for f in NUMBER_FIELDS if isinstance(v := state.get(f), str)}
    if (number := _key_text(entity_id)) != strip_number(number):
        wanted[KEY_FIELD] = strip_number(number)
    changed = {f: v for f, v in wanted.items() if state.get(f) != v}
    dropped = KEY_FIELD in state and KEY_FIELD not in wanted
    if dropped:
        del state[KEY_FIELD]
    state.update(changed)
    return bool(changed) or dropped


def strip_key(key: str) -> str:
    """``key`` as a record is stored under it: the number it holds (key_number) stripped
    (strip_number), so a key written now never carries spaces around its number."""
    number = _key_text(key)
    return key[:len(key) - len(number)] + strip_number(number)


def canonical_number(number: sa.ColumnElement) -> sa.ColumnElement:
    """The canonical form of ``number``, a stored number or a bound candidate: lowercase as the
    database lowers it, without ASCII spaces around it. Numbering compares numbers only in this
    form, so one engine decides both sides of every comparison. Stored numbers and candidates
    are already stripped (strip_number). On a SQL_ASCII database lower() folds ASCII letters only, on both
    sides alike, so there an accented capital and its small letter are two numbers."""
    return sa.func.lower(sa.func.btrim(number, _ASCII_SPACE))


def key_number(key: sa.ColumnElement) -> sa.ColumnElement:
    """The number the storage key ``key`` holds: the text after its first colon, or the whole key
    when it has none. The writer that checks a key and every reader parse it here."""
    return sa.func.substr(key, sa.func.strpos(key, sa.literal_column("':'")) + sa.literal_column("1"))


KEY_NUMBER = key_number(sa.literal_column("projections.entity_id", sa.Text))
# The numbers a Document or List shows, keeps (an imported one's own number) and is stored
# under, in their canonical form, as the ix_projections_canonical_number_* indexes read them.
NUMBER_SHOWN = canonical_number(sa.literal_column("projections.state ->> 'ref_id'", sa.Text))
NUMBER_KEPT = canonical_number(sa.literal_column("projections.state ->> 'doc_number'", sa.Text))
# A padded key is read through the number strip_numbers keeps for it (KEY_FIELD).
NUMBER_KEYED = canonical_number(sa.func.coalesce(
    sa.literal_column(f"projections.state ->> '{KEY_FIELD}'", sa.Text), KEY_NUMBER))


class Projection(Base):
    __tablename__ = "projections"
    __table_args__ = (
        PrimaryKeyConstraint("company_id", "entity_id"),
        sa.Index("ix_projections_asset", "company_id", "entity_type", sa.text("(state ->> 'asset_id')")),
        # The reads of a document's cost of sales (auto_je.cogs_legs): the notes issued on it, its
        # automatic entries by id prefix (any collation), and the entries that moved cost.
        sa.Index("ix_projections_original_doc", "company_id", sa.text("(state ->> 'original_doc_id')"),
                 postgresql_where=sa.text("entity_type = 'doc'")),
        sa.Index("ix_projections_id_prefix", "company_id", "entity_id",
                 postgresql_ops={"entity_id": "text_pattern_ops"}),
        sa.Index("ix_projections_cost_moves", "company_id",
                 postgresql_where=sa.text(r"entity_id LIKE 'je\:auto\:%\:cost-move\:%'")),
        # Built on PostgreSQL only, the database numbering runs on: btrim and strpos are its own.
        *(sa.Index(f"ix_projections_canonical_number_{name}", "company_id", number).ddl_if(dialect="postgresql")
          for name, number in (("shown", NUMBER_SHOWN), ("kept", NUMBER_KEPT), ("key", NUMBER_KEYED))),
    )

    entity_id: Mapped[str] = mapped_column(Text, nullable=False)
    company_id: Mapped[uuid.UUID] = mapped_column(sa.Uuid(as_uuid=True), ForeignKey("companies.id"), nullable=False)
    entity_type: Mapped[str] = mapped_column(String(64), nullable=False)
    state: Mapped[dict] = mapped_column(sa.JSON, nullable=False)
    version: Mapped[int] = mapped_column(BigInteger, nullable=False)
    location_id: Mapped[uuid.UUID | None] = mapped_column(sa.Uuid(as_uuid=True), ForeignKey("locations.id"), nullable=True)
    created_at: Mapped[object] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[object] = mapped_column(DateTime(timezone=True), nullable=False)
    is_available: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    is_on_memo: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    is_on_marketplace: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    is_sync_to_shopify: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    is_in_production: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    is_expired: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    expires_at: Mapped[object | None] = mapped_column(DateTime(timezone=True), nullable=True)
    consignment_flag: Mapped[str | None] = mapped_column(String(16), nullable=True)
