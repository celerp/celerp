# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

"""Tests for celerp.migrations._auto_stamp — the schema-aware stamp repair.

The dev startup path runs Base.metadata.create_all() which creates the schema
from the current SQLAlchemy models. If the alembic stamp is older than the
schema (common: someone wiped the DB then started the server), the next
`celerp migrate` runs N migrations' DDL against a schema that already has it.
The old catch-list approach took 30+ seconds and missed obscure error cases.

_auto_stamp walks revisions newest→oldest and checks, for each revision
with verifiable DDL, whether its signature is present in the live schema.
Signature-less revisions (data backfills) carry no evidence and never
justify a stamp on their own — a backfill at head cannot mask an unapplied
migration below it. The walker returns the newest revision the schema is
provably consistent with; alembic upgrade applies the rest.

The walker recognises these DDL signatures:
  - create_table: table exists
  - add_column: column exists in the table
  - drop_column: column no longer exists in the table
  - create_index: index exists on the table
  - create_unique_constraint: looks at indexes (unique impls differ)
  - alter_column / drop_table / data backfills: cannot introspect
    safely — we trust the stamp for these (caller skips the stamp repair
    and lets alembic run normally).

The walker never invents a stamp higher than what's in the DB. If a
revision's DDL is partially present (e.g. column added but not its index),
the walker conservatively stops and lets alembic handle the rest. False
negatives (saying "not applied" when it actually is) are safe; false
positives (saying "applied" when it isn't) would cause data loss.
"""

from __future__ import annotations

import collections
import os
from pathlib import Path

os.environ.setdefault("ALLOW_INSECURE_JWT", "true")

import pytest

import contextlib

from celerp.alembic_config import build_alembic_config
from celerp.migrations._auto_stamp import (
    RevisionSignature,
    extract_signatures,
    find_safe_stamp,
    load_kernel_metadata,
)


@contextlib.contextmanager
def _pg_inspector_for_models(drop_tables=(), drop_indexes=(), invalid_indexes=()):
    """create_all the full model schema into an isolated Postgres schema and
    yield an inspector over it. Mirrors the production dev-startup path
    (create_all on Postgres), so the stamp walker is tested against real
    Postgres introspection rather than SQLite's."""
    import uuid

    from sqlalchemy import create_engine, inspect, text

    metadata = load_kernel_metadata()

    base_url = os.environ["DATABASE_URL"].replace("+asyncpg", "+psycopg2")
    schema = f"stamptest_{uuid.uuid4().hex[:8]}"

    admin = create_engine(base_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as c:
        c.execute(text(f'CREATE SCHEMA "{schema}"'))
    admin.dispose()

    engine = create_engine(base_url, connect_args={"options": f"-csearch_path={schema}"})
    try:
        metadata.create_all(engine)
        with engine.begin() as conn:
            for table in drop_tables:
                conn.execute(text(f'DROP TABLE IF EXISTS "{table}" CASCADE'))
            for index in drop_indexes:
                conn.execute(text(f'DROP INDEX IF EXISTS "{index}"'))
            for index in invalid_indexes:
                # What a cancelled CREATE INDEX CONCURRENTLY leaves behind.
                conn.execute(text("UPDATE pg_index SET indisvalid = false "
                                  "WHERE indexrelid = to_regclass(:name)"), {"name": index})
        yield inspect(engine)
    finally:
        engine.dispose()
        admin = create_engine(base_url, isolation_level="AUTOCOMMIT")
        with admin.connect() as c:
            c.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()


# ── extract_signatures ────────────────────────────────────────────────────────

class TestExtractSignatures:
    """AST-based extraction of DDL signatures from a migration file."""

    def test_extracts_add_column(self, tmp_path):
        """A migration that does op.add_column('users', 'email') yields
        a column-added signature for the (table, column) pair."""
        mig_dir = tmp_path / "migrations" / "versions"
        mig_dir.mkdir(parents=True)
        mig = mig_dir / "abc123_add_email.py"
        mig.write_text('''
revision = "abc123"
down_revision = "base"

def upgrade():
    op.add_column("users", sa.Column("email", sa.String))

def downgrade():
    op.drop_column("users", "email")
''')
        sigs = extract_signatures(mig)
        assert RevisionSignature(rev="abc123", kind="add_column",
                                 table="users", column="email") in sigs

    def test_extracts_drop_column(self, tmp_path):
        """op.drop_column in an upgrade yields a column-dropped signature;
        the same call in a downgrade yields nothing."""
        mig = tmp_path / "abc124_drop_flag.py"
        mig.write_text('''
revision = "abc124"
down_revision = "abc123"

def upgrade():
    op.drop_column("notices", "read")

def downgrade():
    op.drop_column("notices", "seen")
''')
        assert extract_signatures(mig) == [
            RevisionSignature(rev="abc124", kind="drop_column", table="notices", column="read")]

    def test_extracts_from_annotated_revision(self, tmp_path):
        """Newer alembic templates emit `revision: str = "..."` (AnnAssign).
        Signatures must still be extracted — otherwise find_safe_stamp would
        advance past such a revision unverified (e.g. our initial_schema)."""
        mig_dir = tmp_path / "migrations" / "versions"
        mig_dir.mkdir(parents=True)
        mig = mig_dir / "ann001_initial.py"
        mig.write_text('''
revision: str = "ann001"
down_revision: str | None = None

def upgrade():
    op.create_table("foo", sa.Column("id", sa.Integer, primary_key=True))
''')
        sigs = extract_signatures(mig)
        assert RevisionSignature(rev="ann001", kind="create_table",
                                 table="foo", column=None) in sigs

    def test_extracts_create_table(self, tmp_path):
        mig_dir = tmp_path / "migrations" / "versions"
        mig_dir.mkdir(parents=True)
        mig = mig_dir / "def456_create_foo.py"
        mig.write_text('''
revision = "def456"
down_revision = "abc123"

def upgrade():
    op.create_table("foo", sa.Column("id", sa.Integer, primary_key=True))

def downgrade():
    op.drop_table("foo")
''')
        sigs = extract_signatures(mig)
        assert RevisionSignature(rev="def456", kind="create_table",
                                 table="foo", column=None) in sigs

    def test_extracts_create_index(self, tmp_path):
        mig_dir = tmp_path / "migrations" / "versions"
        mig_dir.mkdir(parents=True)
        mig = mig_dir / "ghi789_add_index.py"
        mig.write_text('''
revision = "ghi789"
down_revision = "def456"

def upgrade():
    op.create_index("ix_users_email", "users", ["email"])

def downgrade():
    op.drop_index("ix_users_email", table_name="users")
''')
        sigs = extract_signatures(mig)
        assert RevisionSignature(
            rev="ghi789", kind="create_index", table="users", column=None,
            extra="ix_users_email", columns=("email",),
        ) in sigs

    def test_extracts_multiple_signatures(self, tmp_path):
        """A migration that adds a column AND an index on it yields both."""
        mig_dir = tmp_path / "migrations" / "versions"
        mig_dir.mkdir(parents=True)
        mig = mig_dir / "jkl012_add_email_with_index.py"
        mig.write_text('''
revision = "jkl012"
down_revision = "ghi789"

def upgrade():
    op.add_column("users", sa.Column("email", sa.String))
    op.create_index("ix_users_email", "users", ["email"])

def downgrade():
    op.drop_index("ix_users_email", table_name="users")
    op.drop_column("users", "email")
''')
        sigs = extract_signatures(mig)
        kinds = {(s.kind, s.table, s.column, s.extra) for s in sigs}
        assert ("add_column", "users", "email", None) in kinds
        assert ("create_index", "users", None, "ix_users_email") in kinds

    def test_no_signatures_for_data_backfill(self, tmp_path):
        """A pure-data migration (only op.execute) yields no signatures.

        The walker cannot introspect data state safely, so these migrations
        are trusted: the caller does NOT stamp past them based on signatures
        alone (the stamp is left as-is for data migrations).
        """
        mig_dir = tmp_path / "migrations" / "versions"
        mig_dir.mkdir(parents=True)
        mig = mig_dir / "mno345_backfill.py"
        mig.write_text('''
revision = "mno345"
down_revision = "jkl012"

def upgrade():
    op.execute("UPDATE users SET email = lower(email) WHERE email IS NOT NULL")

def downgrade():
    pass
''')
        sigs = extract_signatures(mig)
        assert sigs == []

    def test_handles_unparseable_file(self, tmp_path):
        """A migration file with a syntax error yields an empty signature list,
        not an exception. The walker degrades gracefully."""
        mig_dir = tmp_path / "migrations" / "versions"
        mig_dir.mkdir(parents=True)
        mig = mig_dir / "broken.py"
        mig.write_text("def upgrade(:\n  this is not valid python")
        sigs = extract_signatures(mig)
        assert sigs == []

    def test_real_migration_files_parse(self):
        """Sanity: the AST extractor works on the real migrations in the repo.
        Catches any regression in the walker for actual production files."""
        from celerp.alembic_config import build_alembic_config as _build
        # Use the real alembic config so we get the actual script directory
        cfg = _build()
        script_dir = Path(cfg.get_main_option("script_location"))
        versions_dir = script_dir / "versions"
        if not versions_dir.is_dir():
            pytest.skip("alembic script_location not available")

        # Every migration file should parse and yield at least one signature
        # UNLESS it's a pure data backfill (some are).
        for mig in sorted(versions_dir.glob("*.py")):
            if mig.name == "__init__.py":
                continue
            sigs = extract_signatures(mig)
            # Just confirm we get a list back without error
            assert isinstance(sigs, list)
            for s in sigs:
                assert s.rev != ""
                assert s.kind in ("add_column", "create_table", "drop_column",
                                  "create_index", "create_unique_constraint")


# ── find_safe_stamp ───────────────────────────────────────────────────────────

class TestFindSafeStamp:
    """find_safe_stamp walks revisions newest→oldest and returns the newest
    revision the live schema is provably consistent with. Signature-less
    revisions are skipped as evidence-free; the decision comes from the
    newest revision with verifiable DDL.
    """

    def _make_inspector(self, *tables_with_cols):
        """Build a fake inspector that reports the given tables+columns."""
        from unittest.mock import MagicMock
        inspector = MagicMock()
        # get_table_names returns list of strings
        inspector.get_table_names.return_value = [t for t, _ in tables_with_cols]
        # get_columns returns a list of dicts with 'name' key
        def _cols(table_name, schema=None):
            for t, cols in tables_with_cols:
                if t == table_name:
                    return [{"name": c} for c in cols]
            return []
        inspector.get_columns.side_effect = _cols
        # get_indexes returns list of dicts with 'name' key
        inspector.get_indexes.return_value = []
        return inspector

    def test_stamps_to_base_when_no_signatures_match(self):
        """If the live schema has none of the migration's signatures, the
        revision is NOT applied. find_safe_stamp should return base."""
        from unittest.mock import MagicMock
        inspector = self._make_inspector()  # empty schema
        revs = [
            MagicMock(revision="rev1"),
        ]
        revs[0].revision = "rev1"
        sigs_for_rev1 = [RevisionSignature(rev="rev1", kind="create_table",
                                            table="users", column=None)]
        sigs_by_rev = {"rev1": sigs_for_rev1}
        result = find_safe_stamp(revs, sigs_by_rev, inspector)
        # Nothing applied → no revision is safe to stamp
        assert result == "base"

    def test_walks_past_fully_applied_revision(self):
        """A revision whose create_table is in the schema is fully applied."""
        from unittest.mock import MagicMock
        inspector = self._make_inspector(("users", ["id", "email"]))
        rev = MagicMock(revision="rev1")
        revs = [rev]
        sigs_by_rev = {
            "rev1": [RevisionSignature(rev="rev1", kind="create_table",
                                        table="users", column=None)],
        }
        result = find_safe_stamp(revs, sigs_by_rev, inspector)
        # rev1 is fully applied → safe to advance past it
        # The function returns the highest applied revision (so caller can
        # advance the stamp). Let's define: return value is the rev to
        # stamp (i.e. the last rev we are confident is applied, or "base"
        # if none).
        assert result == "rev1"

    def test_stops_at_first_partially_applied_revision(self):
        """If a revision has TWO signatures and only one is in the schema,
        stop — don't claim it's fully applied. False negative is safe."""
        from unittest.mock import MagicMock
        # Schema has the table but NOT the new column
        inspector = self._make_inspector(("users", ["id"]))
        rev = MagicMock(revision="rev1")
        revs = [rev]
        sigs_by_rev = {
            "rev1": [
                RevisionSignature(rev="rev1", kind="create_table",
                                   table="users", column=None),
                RevisionSignature(rev="rev1", kind="add_column",
                                   table="users", column="email"),
            ],
        }
        result = find_safe_stamp(revs, sigs_by_rev, inspector)
        # Only one of two signatures present → rev1 is NOT applied
        # → safe stamp is "base"
        assert result == "base"

    def test_data_only_revisions_carry_no_evidence(self):
        """A revision with no DDL signatures (pure data backfill) never
        justifies a stamp on its own — with nothing verifiable in the
        whole chain, the walker returns base and the stamp is left alone."""
        from unittest.mock import MagicMock
        inspector = self._make_inspector()  # empty schema
        rev = MagicMock(revision="rev1")
        revs = [rev]
        sigs_by_rev = {"rev1": []}  # no DDL signatures
        result = find_safe_stamp(revs, sigs_by_rev, inspector)
        assert result == "base"

    def test_backfill_above_applied_ddl_is_stamped_past(self):
        """A signature-less backfill at head above a fully-applied DDL
        revision is stamped past: the schema is provably at head, and
        backfills are deliberately skipped on create_all schemas."""
        from unittest.mock import MagicMock
        inspector = self._make_inspector(("users", ["id", "email"]))
        revs = [MagicMock(revision=r) for r in ("backfill", "ddl")]
        sigs_by_rev = {
            "ddl": [RevisionSignature(rev="ddl", kind="add_column",
                                       table="users", column="email")],
            # "backfill": no verifiable DDL
        }
        result = find_safe_stamp(revs, sigs_by_rev, inspector)
        assert result == "backfill"

    def test_walks_multiple_revisions_in_order(self):
        """A chain of fully-applied revisions is stamped past in one pass."""
        from unittest.mock import MagicMock
        # Schema has BOTH tables, BOTH columns
        inspector = self._make_inspector(
            ("users", ["id", "email"]),
            ("orders", ["id"]),
        )
        revs = [MagicMock(revision=f"rev{i}") for i in (3, 2, 1)]  # newest first
        sigs_by_rev = {
            "rev1": [RevisionSignature(rev="rev1", kind="create_table",
                                        table="users", column=None)],
            "rev2": [RevisionSignature(rev="rev2", kind="add_column",
                                        table="users", column="email")],
            "rev3": [RevisionSignature(rev="rev3", kind="create_table",
                                        table="orders", column=None)],
        }
        result = find_safe_stamp(revs, sigs_by_rev, inspector)
        # All fully applied → safe stamp is the newest
        assert result == "rev3"

    def test_current_kernel_filter_ignores_obsolete_historical_index(self):
        """A historical index absent from the current model is not a gap."""
        from unittest.mock import MagicMock
        import sqlalchemy as sa

        metadata = sa.MetaData()
        sa.Table("users", metadata, sa.Column("id", sa.Integer),
                 sa.Column("email", sa.String))
        inspector = self._make_inspector(("users", ["id", "email"]))
        revs = [MagicMock(revision=f"rev{i}") for i in (3, 2, 1)]
        sigs_by_rev = {
            "rev1": [RevisionSignature(rev="rev1", kind="create_table", table="users")],
            "rev2": [RevisionSignature(rev="rev2", kind="add_column",
                                        table="users", column="email")],
            "rev3": [RevisionSignature(rev="rev3", kind="create_index",
                                        table="users", extra="obsolete_idx",
                                        columns=("id",))],
        }
        assert find_safe_stamp(
            revs, sigs_by_rev, inspector, expected_metadata=metadata) == "rev3"

    def test_current_kernel_filter_still_finds_older_missing_current_column(self):
        """A newer obsolete object cannot mask a missing current column below it."""
        from unittest.mock import MagicMock
        import sqlalchemy as sa

        metadata = sa.MetaData()
        sa.Table("users", metadata, sa.Column("id", sa.Integer),
                 sa.Column("email", sa.String))
        inspector = self._make_inspector(("users", ["id"]))
        revs = [MagicMock(revision=f"rev{i}") for i in (3, 2, 1)]
        sigs_by_rev = {
            "rev1": [RevisionSignature(rev="rev1", kind="create_table", table="users")],
            "rev2": [RevisionSignature(rev="rev2", kind="add_column",
                                        table="users", column="email")],
            "rev3": [RevisionSignature(rev="rev3", kind="create_index",
                                        table="users", extra="obsolete_idx",
                                        columns=("id",))],
        }
        assert find_safe_stamp(
            revs, sigs_by_rev, inspector, expected_metadata=metadata) == "rev1"

    def test_backfill_at_head_does_not_mask_missing_ddl_below(self):
        """Regression: a signature-less backfill at head must not be trusted
        while a DDL revision below it is unapplied. (The old walker
        "trusted" the backfill, set safe_stamp=head before finding the gap,
        and over-stamped the DB — skipping the missing migration forever:
        the is_sync_to_shopify incident.)"""
        from unittest.mock import MagicMock
        # Table exists, but the column rev2 adds is missing
        inspector = self._make_inspector(("projections", ["entity_id"]))
        revs = [MagicMock(revision=f"rev{i}") for i in (3, 2, 1)]  # newest first
        sigs_by_rev = {
            "rev1": [RevisionSignature(rev="rev1", kind="create_table",
                                        table="projections", column=None)],
            "rev2": [RevisionSignature(rev="rev2", kind="add_column",
                                        table="projections",
                                        column="is_sync_to_shopify")],
            # rev3: pure data backfill — no verifiable DDL
        }
        result = find_safe_stamp(revs, sigs_by_rev, inspector)
        assert result == "rev1"

    def test_applied_revision_between_two_gaps_does_not_cover_the_older_gap(self):
        """A database holding one revision's change while missing a newer and an
        older one is safe only up to the older gap. Stamping at the applied
        revision would mark the older missing revision as done and never run it."""
        from unittest.mock import MagicMock
        inspector = self._make_inspector(("users", ["id", "email"]))
        revs = [MagicMock(revision=f"rev{i}") for i in (4, 3, 2, 1)]  # newest first
        sigs_by_rev = {
            "rev1": [RevisionSignature(rev="rev1", kind="create_table", table="users")],
            "rev2": [RevisionSignature(rev="rev2", kind="create_table", table="runs")],
            "rev3": [RevisionSignature(rev="rev3", kind="add_column",
                                        table="users", column="email")],
            "rev4": [RevisionSignature(rev="rev4", kind="create_table", table="refunds")],
        }
        assert find_safe_stamp(revs, sigs_by_rev, inspector) == "rev1"

    def test_a_column_still_present_stops_its_drop(self):
        """A revision that drops a column is applied only once the column is
        gone, even when the table it creates already exists."""
        from unittest.mock import MagicMock
        inspector = self._make_inspector(("notices", ["id", "read"]), ("notice_reads", ["notice_id"]))
        revs = [MagicMock(revision=f"rev{i}") for i in (2, 1)]
        sigs_by_rev = {
            "rev1": [RevisionSignature(rev="rev1", kind="create_table", table="notices")],
            "rev2": [RevisionSignature(rev="rev2", kind="create_table", table="notice_reads"),
                     RevisionSignature(rev="rev2", kind="drop_column", table="notices", column="read")],
        }
        assert find_safe_stamp(revs, sigs_by_rev, inspector) == "rev1"

    def test_a_dropped_column_is_applied_once_gone(self):
        from unittest.mock import MagicMock
        inspector = self._make_inspector(("notices", ["id"]), ("notice_reads", ["notice_id"]))
        revs = [MagicMock(revision=f"rev{i}") for i in (2, 1)]
        sigs_by_rev = {
            "rev1": [RevisionSignature(rev="rev1", kind="create_table", table="notices")],
            "rev2": [RevisionSignature(rev="rev2", kind="create_table", table="notice_reads"),
                     RevisionSignature(rev="rev2", kind="drop_column", table="notices", column="read")],
        }
        assert find_safe_stamp(revs, sigs_by_rev, inspector) == "rev2"

    def test_a_missing_table_is_no_proof_its_column_was_dropped(self):
        """A table absent from the live schema proves nothing about a column
        drop on it: a damaged or partly created schema must not stamp past it."""
        from unittest.mock import MagicMock
        import sqlalchemy as sa
        metadata = sa.MetaData()
        sa.Table("users", metadata, sa.Column("id", sa.Integer))
        sa.Table("notices", metadata, sa.Column("id", sa.Integer))
        inspector = self._make_inspector(("users", ["id"]))
        revs = [MagicMock(revision=f"rev{i}") for i in (2, 1)]
        sigs_by_rev = {
            "rev1": [RevisionSignature(rev="rev1", kind="create_table", table="users")],
            "rev2": [RevisionSignature(rev="rev2", kind="drop_column", table="notices", column="read")],
        }
        assert find_safe_stamp(revs, sigs_by_rev, inspector) == "rev1"
        # Against the kernel schema a table no revision creates is one only the
        # startup creates (test_startup_tables_stamp), so here a revision creates it.
        revs = [MagicMock(revision=f"rev{i}") for i in (3, 2, 1)]
        sigs_by_rev = {
            "rev1": [RevisionSignature(rev="rev1", kind="create_table", table="users")],
            "rev2": [RevisionSignature(rev="rev2", kind="create_table", table="notices")],
            "rev3": [RevisionSignature(rev="rev3", kind="drop_column", table="notices", column="read")],
        }
        assert find_safe_stamp(revs, sigs_by_rev, inspector, expected_metadata=metadata) == "rev1"

    def test_an_unreadable_column_list_is_no_proof_a_column_was_dropped(self):
        """A live column read that fails proves nothing: the walk must not stamp
        past a column drop it could not check."""
        from unittest.mock import MagicMock
        import sqlalchemy as sa
        metadata = sa.MetaData()
        sa.Table("notices", metadata, sa.Column("id", sa.Integer))
        inspector = self._make_inspector(("notices", ["id", "read"]))
        inspector.get_columns.side_effect = RuntimeError("column read failed")
        revs = [MagicMock(revision=f"rev{i}") for i in (2, 1)]
        sigs_by_rev = {
            "rev1": [RevisionSignature(rev="rev1", kind="create_table", table="notices")],
            "rev2": [RevisionSignature(rev="rev2", kind="drop_column", table="notices", column="read")],
        }
        assert find_safe_stamp(revs, sigs_by_rev, inspector, expected_metadata=metadata) == "rev1"

    def test_a_drop_of_a_column_the_kernel_still_has_is_no_evidence(self):
        """A column dropped long ago and added back by the current models is not
        expected to be absent."""
        from unittest.mock import MagicMock
        import sqlalchemy as sa
        metadata = sa.MetaData()
        sa.Table("notices", metadata, sa.Column("id", sa.Integer), sa.Column("read", sa.Boolean))
        inspector = self._make_inspector(("notices", ["id", "read"]))
        revs = [MagicMock(revision=f"rev{i}") for i in (2, 1)]
        sigs_by_rev = {
            "rev1": [RevisionSignature(rev="rev1", kind="create_table", table="notices")],
            "rev2": [RevisionSignature(rev="rev2", kind="drop_column", table="notices", column="read")],
        }
        assert find_safe_stamp(revs, sigs_by_rev, inspector, expected_metadata=metadata) == "rev2"

    def test_an_expression_index_does_not_stand_for_a_column_index(self):
        """A current index over columns plus an expression is a different index from a
        historical one over the columns alone: it does not make that one expected."""
        from unittest.mock import MagicMock
        import sqlalchemy as sa
        metadata = sa.MetaData()
        sa.Table("projections", metadata, sa.Column("company_id", sa.String),
                 sa.Column("entity_type", sa.String), sa.Column("state", sa.JSON),
                 sa.Index("ix_projections_asset", "company_id", "entity_type",
                          sa.text("(state ->> 'asset_id')")))
        inspector = self._make_inspector(("projections", ["company_id", "entity_type", "state"]))
        revs = [MagicMock(revision=f"rev{i}") for i in (2, 1)]
        sigs_by_rev = {
            "rev1": [RevisionSignature(rev="rev1", kind="create_table", table="projections")],
            "rev2": [RevisionSignature(rev="rev2", kind="create_index", table="projections",
                                        extra="ix_projections_company_entity_type",
                                        columns=("company_id", "entity_type"))],
        }
        assert find_safe_stamp(revs, sigs_by_rev, inspector, expected_metadata=metadata) == "rev2"


class TestRealMigrationsVsSchema:
    """Integration: run the walker against every real migration in the repo
    against a fresh Postgres schema that Base.metadata.create_all has populated.

    This is the test that would have caught the original bug: if a migration
    has a column-add signature, and create_all produced that column, the
    walker should consider the migration applied.
    """

    def test_walker_against_fresh_schema_stamps_to_head(self):
        """When the schema is at head (all model columns present), the walker
        should stamp every DDL migration as applied."""
        cfg = build_alembic_config()
        from alembic.script import ScriptDirectory
        script = ScriptDirectory.from_config(cfg)
        revs = list(script.walk_revisions())  # head→base, the walker's order
        # Build signatures for every migration
        versions_dir = Path(cfg.get_main_option("script_location")) / "versions"
        sigs_by_rev = {}
        for mig in versions_dir.glob("*.py"):
            if mig.name == "__init__.py":
                continue
            sigs = extract_signatures(mig)
            if sigs:
                sigs_by_rev[sigs[0].rev] = sigs

        with _pg_inspector_for_models() as inspector:
            result = find_safe_stamp(
                revs, sigs_by_rev, inspector, expected_metadata=load_kernel_metadata())

        # Result should be the latest revision (i.e. head) or close to it.
        # We don't assert exact equality because model vs migration drift
        # is the entire point of the project — but the result should be
        # high in the chain, not stuck at "base".
        assert result != "base", (
            f"Walker stuck at base against a fully-create_all'd schema. "
            f"signatures found: {list(sigs_by_rev.keys())[:5]}..."
        )


    def test_module_models_loaded_in_the_app_do_not_move_the_stamp(self):
        """System Recovery reconciles inside the running app, where modules have
        registered their tables on the shared Base. A backup whose modules never
        created those tables must get the same stamp as a bare kernel schema."""
        import celerp_accounting.models  # noqa: F401
        import celerp_labels.models  # noqa: F401
        from alembic.script import ScriptDirectory
        cfg = build_alembic_config()
        revs = list(ScriptDirectory.from_config(cfg).walk_revisions())
        versions_dir = Path(cfg.get_main_option("script_location")) / "versions"
        sigs_by_rev = {s[0].rev: s for s in map(extract_signatures, versions_dir.glob("*.py")) if s}
        module_tables = ("accounts", "bank_accounts", "bank_statement_lines", "label_templates",
                         "marketplace_configs", "reconciliation_rules", "reconciliation_sessions")

        with _pg_inspector_for_models() as ins:
            with_module_tables = find_safe_stamp(
                revs, sigs_by_rev, ins, expected_metadata=load_kernel_metadata())
        with _pg_inspector_for_models(drop_tables=module_tables) as ins:
            kernel_only = find_safe_stamp(
                revs, sigs_by_rev, ins, expected_metadata=load_kernel_metadata())

        assert kernel_only == with_module_tables


class TestCliStampsBehindOnDevSchema:
    """Integration: a DB whose schema is at head but whose stamp is several
    revisions behind (the canonical dev scenario) gets stamped forward
    by the cli.py walker wiring.

    We exercise the walker directly here (not the click command) because
    the click command needs a full init cycle. The wiring code in cli.py
    is exercised by reading the source to confirm it imports the walker.
    """

    def test_cli_imports_walker(self):
        """Regression: celerp.cli must import the new walker module."""
        from pathlib import Path as _P
        src = (_P(__file__).parent.parent / "celerp" / "cli.py").read_text()
        assert "from celerp.migrations._auto_stamp import" in src
        assert "find_safe_stamp" in src
        assert "extract_signatures" in src

    def test_walker_handles_dev_db_just_create_all_ed(self):
        """The whole point: a freshly-create_all'd DB → walker stamps to
        (or near) head, not stuck at 'base'."""
        from alembic.script import ScriptDirectory
        cfg = build_alembic_config()
        script = ScriptDirectory.from_config(cfg)
        revs = list(script.walk_revisions())  # head→base, the walker's order
        versions_dir = Path(cfg.get_main_option("script_location")) / "versions"
        sigs_by_rev = {}
        for mig in versions_dir.glob("*.py"):
            if mig.name == "__init__.py":
                continue
            sigs = extract_signatures(mig)
            if sigs:
                sigs_by_rev[sigs[0].rev] = sigs

        with _pg_inspector_for_models() as ins:
            result = find_safe_stamp(
                revs, sigs_by_rev, ins, expected_metadata=load_kernel_metadata())

        head = script.get_current_head()
        # Result should be head, OR a recent revision if some columns
        # haven't been added to models yet. Either way: not "base".
        assert result != "base", f"Walker returned 'base' on a fresh dev DB"
        # And it should be at or close to head (within 3 revisions)
        head_idx = next(i for i, r in enumerate(revs) if r.revision == head)
        result_idx = next(
            (i for i, r in enumerate(revs) if r.revision == result),
            len(revs),
        )
        # Lower index = newer. We expect result to be at most 3 positions
        # behind head (so within the last 3 revisions).
        assert result_idx - head_idx <= 3, (
            f"Walker returned {result} which is {result_idx - head_idx} "
            f"revisions behind head {head}. The dev schema should be "
            f"near head, not far behind."
        )


# ── work-center default split: schema migration is now verifiable ────────────


@contextlib.contextmanager
def _inspector_missing_wc_default_columns():
    """Full model schema, then drop is_default/hours_per_day and the partial
    index from work_centers - a restore-of-old-backup DB whose stamp claims
    head but whose schema predates the work-center default columns."""
    import uuid

    from sqlalchemy import create_engine, inspect, text

    metadata = load_kernel_metadata()

    base_url = os.environ["DATABASE_URL"].replace("+asyncpg", "+psycopg2")
    schema = f"stampmiss_{uuid.uuid4().hex[:8]}"

    admin = create_engine(base_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as c:
        c.execute(text(f'CREATE SCHEMA "{schema}"'))
    admin.dispose()

    engine = create_engine(base_url, connect_args={"options": f"-csearch_path={schema}"})
    try:
        metadata.create_all(engine)
        with engine.begin() as conn:
            conn.execute(text("DROP INDEX IF EXISTS uq_work_center_one_default"))
            conn.execute(text("ALTER TABLE work_centers DROP COLUMN IF EXISTS is_default"))
            conn.execute(text("ALTER TABLE work_centers DROP COLUMN IF EXISTS hours_per_day"))
        yield inspect(engine)
    finally:
        engine.dispose()
        admin = create_engine(base_url, isolation_level="AUTOCOMMIT")
        with admin.connect() as c:
            c.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()


def _real_sigs_by_rev():
    from celerp.alembic_config import build_alembic_config as _build
    versions_dir = Path(_build().get_main_option("script_location")) / "versions"
    out = {}
    for mig in versions_dir.glob("*.py"):
        if mig.name == "__init__.py":
            continue
        sigs = extract_signatures(mig)
        if sigs:
            out[sigs[0].rev] = sigs
    return out


def test_schema_migration_detected():
    """The rewritten e7c9a1b3d5f2 carries verifiable DDL: two add_column
    signatures (hours_per_day, is_default) and one create_index
    (uq_work_center_one_default), so find_safe_stamp can verify real column
    presence instead of trusting the stamp."""
    from alembic.script import ScriptDirectory

    from celerp.alembic_config import build_alembic_config

    script = ScriptDirectory.from_config(build_alembic_config())
    sc = script.get_revision("e7c9a1b3d5f2")
    sigs = extract_signatures(Path(sc.path))

    added_cols = {(s.table, s.column) for s in sigs if s.kind == "add_column"}
    indexes = {(s.table, s.extra) for s in sigs if s.kind == "create_index"}
    assert ("work_centers", "hours_per_day") in added_cols
    assert ("work_centers", "is_default") in added_cols
    assert ("work_centers", "uq_work_center_one_default") in indexes
    assert len(sigs) == 3


def test_stamped_but_columns_absent_stamped_behind():
    """On a DB stamped at head but missing the work-center default columns,
    the walker verifies e7c9a1b3d5f2's signatures, finds them absent, and
    returns a revision below it so `alembic upgrade` re-adds the columns."""
    from alembic.script import ScriptDirectory

    from celerp.alembic_config import build_alembic_config

    script = ScriptDirectory.from_config(build_alembic_config())
    revs = list(script.walk_revisions())  # newest → oldest
    sigs_by_rev = _real_sigs_by_rev()

    with _inspector_missing_wc_default_columns() as inspector:
        stamp = find_safe_stamp(
            revs, sigs_by_rev, inspector, expected_metadata=load_kernel_metadata())

    assert stamp != script.get_current_head()
    e7c9 = script.get_revision("e7c9a1b3d5f2")
    below = {r.revision for r in script.iterate_revisions(e7c9.down_revision, "base")}
    assert stamp in below


def test_journal_ref_index_is_recognized_as_schema_ddl_not_data_backfill():
    migration = (
        Path(__file__).resolve().parent.parent
        / "celerp/migrations/versions/p9q0r1s2t3u4_ledger_doc_lookup.py"
    )
    signatures = extract_signatures(migration)
    assert [(sig.kind, sig.table, sig.extra) for sig in signatures] == [
        ("create_index", "ledger", "ix_ledger_je_doc_refs_gin")
    ]


def test_numbering_lookup_indexes_are_recognized_as_schema_ddl_not_data_backfill():
    migration = (
        Path(__file__).resolve().parent.parent
        / "celerp/migrations/versions/q0r1s2t3u4v5_projections_number_lookup.py"
    )
    assert [(sig.kind, sig.table, sig.extra) for sig in extract_signatures(migration)] == [
        ("create_index", "projections", name)
        for name in ("ix_projections_number_shown", "ix_projections_number_kept", "ix_projections_number_key")
    ]


def test_trimmed_numbering_lookup_indexes_are_recognized_as_schema_ddl_not_data_backfill():
    migration = (
        Path(__file__).resolve().parent.parent
        / "celerp/migrations/versions/r1s2t3u4v5w6_projections_canonical_number_lookup.py"
    )
    assert [(sig.kind, sig.table, sig.extra) for sig in extract_signatures(migration)] == [
        ("create_index", "projections", f"ix_projections_canonical_number_{name}") for name in ("shown", "kept", "key")
    ]


def test_cost_scope_index_is_recognized_as_schema_ddl():
    migration = (
        Path(__file__).resolve().parent.parent
        / "celerp/migrations/versions/t3u4v5w6x7y8_ledger_cost_scope_lookup.py"
    )
    assert [(sig.kind, sig.table, sig.extra) for sig in extract_signatures(migration)] == [
        ("create_index", "ledger", "ix_ledger_je_cost_scope")
    ]


def test_balance_move_lookup_indexes_are_recognized_as_schema_ddl():
    migration = (
        Path(__file__).resolve().parent.parent
        / "celerp/migrations/versions/e6f3a9b4c1d5_ledger_balance_move_lookup.py"
    )
    assert [(sig.kind, sig.table, sig.extra) for sig in extract_signatures(migration)] == [
        ("create_index", "ledger", name) for name in ("ix_ledger_payment_reference", "ix_ledger_je_source_key")
    ]


@pytest.mark.parametrize("missing", [
    "ix_projections_original_doc", "ix_projections_id_prefix", "ix_projections_cost_moves", "ix_ledger_cogs_taken"])
def test_an_upgraded_database_without_a_cost_of_sales_index_is_stamped_below_it(missing):
    """Any one of the cost of sales indexes missing leaves h5c8d1e4f7a2 to run again."""
    from alembic.script import ScriptDirectory

    script = ScriptDirectory.from_config(build_alembic_config())
    with _pg_inspector_for_models(drop_indexes=(missing,), invalid_indexes=()) as inspector:
        stamp = find_safe_stamp(list(script.walk_revisions()), _real_sigs_by_rev(), inspector,
                                expected_metadata=load_kernel_metadata())
    assert stamp == "v3q7c9s1o2p4"


@pytest.mark.parametrize(("drop_indexes", "invalid_indexes", "expected"), [
    (("ix_ledger_payment_reference",), (), "c4d1e7a2f9b3"),
    ((), ("ix_ledger_je_source_key",), "c4d1e7a2f9b3"),
    ((), (), None),
])
def test_an_upgraded_database_without_a_balance_move_lookup_index_is_stamped_below_it(
        drop_indexes, invalid_indexes, expected):
    """A missing or invalid balance move lookup index leaves e6f3a9b4c1d5 to run again; with
    both valid the revision is proven and the stamp is the head (``None``)."""
    from alembic.script import ScriptDirectory

    script = ScriptDirectory.from_config(build_alembic_config())
    expected = expected or script.get_current_head()
    with _pg_inspector_for_models(drop_indexes=drop_indexes, invalid_indexes=invalid_indexes) as inspector:
        stamp = find_safe_stamp(list(script.walk_revisions()), _real_sigs_by_rev(), inspector,
                                expected_metadata=load_kernel_metadata())
    assert stamp == expected


@pytest.mark.parametrize(("drop_indexes", "invalid_indexes", "expected"), [
    (("ix_ledger_je_cost_scope",), (), "r1s2t3u4v5w6"),
    ((), ("ix_ledger_je_cost_scope",), "r1s2t3u4v5w6"),
    ((), (), None),
])
def test_an_upgraded_database_without_the_cost_scope_index_is_stamped_below_it(
        drop_indexes, invalid_indexes, expected):
    """A missing or invalid cost-scope lookup index (a build that failed and was dropped at an
    earlier start) leaves t3u4v5w6x7y8 to run again; with the index valid the revision is proven
    and the stamp walks past the revisions after it to the head (``None``); the replay applies
    their data steps."""
    from alembic.script import ScriptDirectory

    script = ScriptDirectory.from_config(build_alembic_config())
    expected = expected or script.get_current_head()
    with _pg_inspector_for_models(drop_indexes=drop_indexes, invalid_indexes=invalid_indexes) as inspector:
        stamp = find_safe_stamp(list(script.walk_revisions()), _real_sigs_by_rev(), inspector,
                                expected_metadata=load_kernel_metadata())
    assert stamp == expected


@pytest.mark.parametrize(("drop_indexes", "invalid_indexes", "expected"), [
    (("ix_ledger_je_doc_refs_gin",), (), "m8a9b0c1d2e3"),
    ((), ("ix_ledger_je_doc_refs_gin",), "m8a9b0c1d2e3"),
    (("ix_projections_canonical_number_kept",), (), "o0c1d2e3f4a5"),
    ((), ("ix_projections_canonical_number_key",), "o0c1d2e3f4a5"),
    ((), (), None),
])
def test_an_upgraded_database_without_the_journal_ref_index_is_stamped_below_it(
        drop_indexes, invalid_indexes, expected):
    """A database upgraded to m8a9b0c1d2e3 has every table but not the GIN index: the restamp
    before an upgrade must leave p9q0r1s2t3u4 to run, never claim it from the rest of the
    schema. An invalid index, left by a cancelled concurrent build, is not there either: the
    revision drops and rebuilds it. Once a valid index is there, the revision is proven. The
    numbering lookup indexes of r1s2t3u4v5w6 are proven the same way, and with every index valid
    the whole schema is: the stamp is the head (``None``), whatever revisions sit above them."""
    from alembic.script import ScriptDirectory

    script = ScriptDirectory.from_config(build_alembic_config())
    expected = expected or script.get_current_head()
    with _pg_inspector_for_models(drop_indexes=drop_indexes, invalid_indexes=invalid_indexes) as inspector:
        stamp = find_safe_stamp(list(script.walk_revisions()), _real_sigs_by_rev(), inspector,
                                expected_metadata=load_kernel_metadata())
    assert stamp == expected


class _Reflection20:
    """An inspector reporting indexes as SQLAlchemy 2.0 does (the Python 3.10 pin): no
    ``postgresql_invalid`` flag, so an invalid index reads like a valid one."""

    def __init__(self, inspector):
        self._inspector = inspector

    def __getattr__(self, name):
        return getattr(self._inspector, name)

    def get_indexes(self, table, *args, **kwargs):
        indexes = self._inspector.get_indexes(table, *args, **kwargs)
        return [{k: v for k, v in item.items() if k != "dialect_options"} for item in indexes]


def test_an_invalid_journal_ref_index_is_not_proven_whatever_the_reflection_reports():
    """The invalid index of a cancelled concurrent build leaves p9q0r1s2t3u4 to run even where
    reflection does not flag it invalid."""
    from alembic.script import ScriptDirectory

    script = ScriptDirectory.from_config(build_alembic_config())
    with _pg_inspector_for_models(invalid_indexes=("ix_ledger_je_doc_refs_gin",)) as inspector:
        stamp = find_safe_stamp(list(script.walk_revisions()), _real_sigs_by_rev(), _Reflection20(inspector),
                                expected_metadata=load_kernel_metadata())
    assert stamp == "m8a9b0c1d2e3"


# The kinds of schema change the walker reads. A call of one of these in a
# revision's upgrade that it cannot read (a table or column named by a variable)
# leaves that change invisible, and the walker takes the revision as applied
# while the change is still missing.
_READ_KINDS = ("create_table", "add_column", "drop_column", "create_index", "create_unique_constraint")
# Revisions whose upgrade makes schema changes the walker cannot read, with why that
# is safe. Each is read as a data backfill: the reconcile replays one a stamp skips.
_UNREAD_SCHEMA_CHANGES = {
    # Adds whichever job columns the table lacks and drops whichever counters it
    # still has, so it leaves the same schema run on any table, any number of times.
    "h4c5d6e7f8a9_ai_jobs.py": "converges on any table",
}


def _schema_calls(migration_file: Path) -> collections.Counter:
    import ast

    tree = ast.parse(migration_file.read_text())
    return collections.Counter(
        node.func.attr
        for func in ast.walk(tree) if isinstance(func, ast.FunctionDef) and func.name == "upgrade"
        for node in ast.walk(func)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in _READ_KINDS
    )


_MIGRATIONS = sorted(
    f for f in Path(build_alembic_config().get_main_option("script_location"), "versions").glob("*.py")
    if f.name != "__init__.py"
)


@pytest.mark.parametrize("migration", _MIGRATIONS, ids=lambda f: f.stem)
def test_every_schema_change_in_a_revision_is_read_by_the_walker(migration):
    calls = _schema_calls(migration)
    read = collections.Counter(sig.kind for sig in extract_signatures(migration))
    if migration.name in _UNREAD_SCHEMA_CHANGES:
        assert calls != read, f"{migration.name} is read in full now; take it off the list"
        assert not read, f"{migration.name} is listed as a backfill but has changes the walker reads"
    else:
        assert calls == read, f"{migration.name}: schema calls {dict(calls)}, read {dict(read)}"

