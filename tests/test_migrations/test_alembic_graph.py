# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

"""The revision graph is one line from the last release to head, and every way a
database reaches head ends with the same schema.

Two branches can each add a revision with the same ID and the same parent. Alembic
only warns that the ID is present more than once, and a database stamped at that ID
cannot say which of the two changes it holds. The ID check reads the files
themselves, not alembic's graph, so it names both files.

The schema checks run the real `celerp migrate` path (`_apply_migrations`) on empty
databases, never `Base.metadata.create_all`: a fresh install, an upgrade of a
populated database built at the last release's head, a downgrade back to that head,
and a database built from a branch that used the colliding ID for a different change.
"""

from __future__ import annotations

import ast
import uuid
from pathlib import Path

import pytest
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, text

from celerp.alembic_config import build_alembic_config
from celerp.migrations.compatibility import NEWEST_CELERP_KEY, running_version

from alembic_support import alembic_run, apply_migrations as _apply_migrations, history_by_hand

from .conftest import head_rev, schema_of, throwaway_db, upgrade_to

VERSIONS = Path(build_alembic_config().get_main_option("script_location")) / "versions"

# The head of the last release (main).
RELEASE_HEAD = "o2d3e4f5a6b7"

# What this release adds on top of it, oldest first: session companies, then the
# payment revisions, then per-company modules for companies from 2.5, then the invoice
# an unmatched payment is recorded on, then cash flow sections, notice translations and
# generated account codes, then import reversibility, then per-user notice reads, then
# the index on the asset a projection belongs to, then password resets.
RELEASE_CHAIN = ["p3e4f5a6b7c8", "q4f5a6b7c8d9", "r5g6b7c8d9e0", "s6h7c8d9e0f1", "t7i8j9k0l1m2",
                 "u8j9k0l1m2n3", "c7f1a2b3d4e5", "d8e9f0a1b2c3", "e9f0a1b2c3d4", "v0m1n2o3p4q5",
                 "w1n2o3p4q5r6", "x2o3p4q5r6s7", "y3p4q5r6s7t8"]

# The head 2.6.0 shipped. Released history never changes, so what comes after it follows
# it: company peer grants, then removing per-user API keys, then the firm view's key last
# use and refused records, then the revisions two-way sync sent or declined, then the
# account links two-way sync keeps, then the attachments a Xero migration fetches, then the
# firm name a company key carries, then the password reset method check a restore keeps,
# then the record of every AI charge, then the AI job table's question columns, then when a
# pending AI charge may be read back, then the label a bank account's currency correction
# replaced, then per-record connector directions, then connector execution leases and
# first-sync records, then the links a store fetches product images from, then the
# language an AI job is written in, then the line id of every line stored without one, then json
# stored as UTF-8 text on a SQL_ASCII database, then the index the GL Impact lookup reads, then
# the indexes a document number is looked up by, then private subscription email attempts, then
# the canonical number indexes, then the index the GL Impact cost-scope lookup reads, then json
# stored as UTF-8 text on every encoding, then what each issued invoice sold, then one usage
# row per AI service operation, then the index a conversation's messages are read in order by,
# then one default location per company, then column setup per user, then unmatched payments that
# name no invoice, then the indexes a Stripe balance move's source entries are looked up by, then
# refunds a person applied, then the day a person set for an unmatched payment Stripe never dated,
# then the card disputes an unmatched payment keeps, then the order of the newest allocation an
# online payment applied, then dated tax codes, then tax numbers as dated identity rows, then
# statutory operations, compliance credentials and records with per-period counters, then one
# fetch table for both Xero jobs, then a retried close of a Xero access at the relay, then a
# Xero read deleted with its company.
SHIPPED_HEAD = "y3p4q5r6s7t8"
AFTER_SHIPPED = ["x2p3q4r5s6t7", "y3q4r5s6t7u8", "z4r5s6t7u8v9", "a5t6u7v8w9x0", "b6u7v8w9x0y1",
                 "c7v8w9x0y1z2", "d8w9x0y1z2a3", "e9x0y1z2a3b4", "f0y1z2a3b4c5", "g1z2a3b4c5d6",
                 "h2a3b4c5d6e7", "h4c5d6e7f8a9", "i3b4c5d6e7f8", "j5d6e7f8a9b0", "k5e6f7a8b9c0",
                 "k6e7f8a9b0c1", "l7f8a9b0c1d2", "m8a9b0c1d2e3", "n9b0c1d2e3f4", "s2t3u4v5w6x7",
                 "p9q0r1s2t3u4", "q0r1s2t3u4v5", "o0c1d2e3f4a5", "r1s2t3u4v5w6",
                 "t3u4v5w6x7y8", "u4v5w6x7y8z9", "v5w6x7y8z9a0", "w6x7b8s9l0n1",
                 "x7c8d9e0f1a2", "y8d9e0f1a2b3", "c4d1e7a2f9b3", "e5c2b8d1f4a7", "d5e2f8a3b0c4",
                 "e6f3a9b4c1d5", "f7a4b0c5d2e6", "g9b1c6d3e8f7",
                 "h1d3e5f7a9b2", "i2e4f6a8b0c3", "j3f5a7c9d1e4", "t8k3m5p7q9r2", "u2n6p8r4s1t3",
                 "v3q7c9s1o2p4", "w4r8d2f6h0j3", "e7f4a9b1c2d5", "f8a5b2c6d3e7"]

# The newest revision a database can already carry from the module and payment work
# that reaches main before this release.
MODULE_WORK_HEAD = "u8j9k0l1m2n3"

# The newest revision main carries ahead of this release's own revisions.
MAIN_HEAD = "e9f0a1b2c3d4"


def _declared(path: Path) -> dict[str, object]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found = {}
    for node in tree.body:
        targets = node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(node, ast.AnnAssign) else []
        for target in targets:
            if isinstance(target, ast.Name) and target.id in ("revision", "down_revision") and node.value is not None:
                found[target.id] = ast.literal_eval(node.value)
    return found


def _revision_files() -> list[Path]:
    return sorted(p for p in VERSIONS.glob("*.py") if p.name != "__init__.py")


def test_every_revision_id_is_declared_by_exactly_one_file():
    owners: dict[str, list[str]] = {}
    for path in _revision_files():
        owners.setdefault(_declared(path)["revision"], []).append(path.name)
    assert {rev: files for rev, files in owners.items() if len(files) > 1} == {}


def test_every_revision_file_is_named_after_its_id():
    assert [p.name for p in _revision_files() if not p.name.startswith(f"{_declared(p)['revision']}_")] == []


def test_the_graph_has_one_head_and_no_merge_points():
    script = ScriptDirectory.from_config(build_alembic_config())
    assert script.get_heads() == [head_rev()]
    assert [r.revision for r in script.walk_revisions() if isinstance(r.down_revision, (tuple, list))] == []


def test_this_release_runs_in_order_after_the_last_release():
    script = ScriptDirectory.from_config(build_alembic_config())
    walked = [r.revision for r in script.walk_revisions(base=RELEASE_HEAD, head="heads")]
    assert list(reversed(walked)) == [RELEASE_HEAD, *RELEASE_CHAIN, *AFTER_SHIPPED]


def test_the_revision_2_6_0_shipped_keeps_its_parent():
    script = ScriptDirectory.from_config(build_alembic_config())
    assert script.get_revision(SHIPPED_HEAD).down_revision == "x2o3p4q5r6s7"


def test_a_database_from_2_6_0_runs_every_revision_after_it():
    """A 2.6.0 database is stamped at the head 2.6.0 shipped, so every revision after it
    still runs on upgrade: the per-user API key is dropped and keys issued before the firm
    name existed take the name their client was shown."""
    with throwaway_db("from_2_6_0") as (_, sync_url):
        upgrade_to(sync_url, SHIPPED_HEAD)
        eng = create_engine(sync_url)
        company_id, grant_id = str(uuid.uuid4()), str(uuid.uuid4())
        try:
            with eng.begin() as conn:
                assert conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == SHIPPED_HEAD
                conn.execute(text(
                    "INSERT INTO users (id, email, name, auth_hash, is_active, created_at, api_key) "
                    "VALUES (:u, 'owner@example.com', 'Owner', 'hash', true, now(), 'old-key')"),
                    {"u": str(uuid.uuid4())})
                conn.execute(text(
                    "INSERT INTO companies (id, name, slug, settings, is_active, created_at) "
                    "VALUES (:id, 'Firm Copy', 'firm-copy', "
                    "CAST('{\"restored_backup\": {\"opened_from\": \"Lakeside\"}}' AS json), true, now())"),
                    {"id": company_id})
            # A key issued by a build between the peer grants and the firm name.
            upgrade_to(sync_url, AFTER_SHIPPED[AFTER_SHIPPED.index("f0y1z2a3b4c5") - 1])
            with eng.begin() as conn:
                conn.execute(text(
                    "INSERT INTO company_peer_grants (id, company_id, source_company_id, token_hash, "
                    "label, scopes, created_at, expires_at) VALUES (:id, :c, :s, :h, 'Key', "
                    "CAST('[]' AS json), now(), now() + interval '1 day')"),
                    {"id": grant_id, "c": company_id, "s": str(uuid.uuid4()), "h": "c" * 64})
            upgrade_to(sync_url, head_rev())
            with eng.connect() as conn:
                version = conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
                firm = conn.execute(text("SELECT firm FROM company_peer_grants WHERE id = :id"),
                                    {"id": grant_id}).scalar_one()
        finally:
            eng.dispose()
        user_columns = {column for table, column, *_ in schema_of(sync_url)["columns"] if table == "users"}
    assert version == head_rev() == AFTER_SHIPPED[-1]
    assert "api_key" not in user_columns
    assert firm == "Lakeside"


@pytest.mark.parametrize("table", ["company_peer_grants", "company_peer_identities"])
def test_peer_downgrade_preserves_persisted_records(table):
    with throwaway_db("peer_rollback") as (_, sync_url):
        upgrade_to(sync_url, head_rev())
        eng = create_engine(sync_url)
        company_id = str(uuid.uuid4())
        try:
            with eng.begin() as conn:
                conn.execute(text(
                    "INSERT INTO companies (id, name, slug, settings, is_active, created_at) "
                    "VALUES (:id, 'Peer', 'peer', '{}', true, now())"),
                    {"id": company_id})
                if table == "company_peer_grants":
                    conn.execute(text(
                        "INSERT INTO company_peer_grants "
                        "(id, company_id, source_company_id, token_hash, label, firm, scopes, "
                        "created_at, expires_at) VALUES "
                        "(:id, :company, :source, :digest, 'Firm', 'Firm', '[\"contacts\"]', "
                        "now(), now() + interval '1 day')"), {
                            "id": str(uuid.uuid4()), "company": company_id,
                            "source": str(uuid.uuid4()), "digest": "a" * 64,
                        })
                else:
                    conn.execute(text(
                        "INSERT INTO company_peer_identities "
                        "(id, company_id, source_company_id, entity_type, source_entity_id, "
                        "source_key_hash, target_entity_id, last_revision) "
                        "VALUES (:id, :company, :source, 'contact', 'old', :digest, 'contact:new', 1)"), {
                            "id": str(uuid.uuid4()), "company": company_id,
                            "source": str(uuid.uuid4()), "digest": "b" * 64,
                        })
        finally:
            eng.dispose()
        with pytest.raises(RuntimeError, match="Cannot downgrade while company integrations exist"):
            _downgrade_to(sync_url, SHIPPED_HEAD)
        eng = create_engine(sync_url)
        try:
            with eng.connect() as conn:
                assert conn.execute(text(f"SELECT count(*) FROM {table}")).scalar_one() == 1
                assert conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == head_rev()
        finally:
            eng.dispose()


def _company(conn) -> str:
    company = str(uuid.uuid4())
    conn.execute(text("INSERT INTO companies (id, name, slug, settings, is_active, created_at) "
                      "VALUES (:id, 'Kept', :slug, '{}', true, now())"), {"id": company, "slug": company[:8]})
    return company


def _a_kept_payment_naming_no_invoice(conn) -> None:
    conn.execute(text("INSERT INTO unmatched_payments (reference, amount_minor, currency, former_company) "
                      "VALUES ('pi_kept', 1000, 'USD', '')"))


def _a_kept_payment_holding_a_dispute(conn) -> None:
    conn.execute(text("INSERT INTO unmatched_payments (reference, amount_minor, currency, former_company, disputes) "
                      "VALUES ('pi_kept', 1000, 'USD', 'c', CAST(:d AS json))"), {"d": '{"dp_1": {"steps": []}}'})


def _a_user_in_no_company(conn) -> None:
    conn.execute(text("INSERT INTO users (id, email, name, is_active, created_at) "
                      "VALUES (:u, 'nobody@example.test', 'Nobody', true, now())"), {"u": str(uuid.uuid4())})


def _a_ledger_key_two_companies_hold(conn) -> None:
    for _ in range(2):
        conn.execute(text(
            "INSERT INTO ledger (company_id, entity_id, entity_type, event_type, data, source, idempotency_key) "
            "VALUES (:c, 'item:1', 'item', 'item.created', '{}', 'test', 'restored-key')"), {"c": _company(conn)})


@pytest.mark.parametrize(("revision", "arrives", "refusal"), [
    ("d5e2f8a3b0c4", _a_kept_payment_naming_no_invoice, "kept payments that name no invoice: payment pi_kept"),
    ("h1d3e5f7a9b2", _a_kept_payment_holding_a_dispute,
     "unmatched payments holding a card dispute: payment pi_kept"),
    ("s4t5u6v7w8x9", _a_user_in_no_company, "users who belong to no company: user "),
    ("y8z9a0b1c2d3", _a_ledger_key_two_companies_hold, "ledger keys held by more than one company: restored-key"),
])
def test_a_revision_asks_again_when_its_own_downgrade_runs(revision, arrives, refusal):
    """A row the old schema cannot hold can arrive after the run asked every revision and
    before this revision's turn. The revision's own downgrade asks again under its locks and
    stops with the same reason, the schema and the row as they were, not with the
    database's error from the first statement the row breaks."""
    module = ScriptDirectory.from_config(build_alembic_config()).get_revision(revision).module
    with throwaway_db("asks_again") as (_, sync_url):
        upgrade_to(sync_url, revision)
        eng = create_engine(sync_url)
        try:
            with eng.begin() as conn:
                arrives(conn)
            before = schema_of(sync_url)
            with pytest.raises(RuntimeError, match="Cannot downgrade " + refusal), eng.begin() as conn:
                with Operations.context(MigrationContext.configure(conn)):
                    module.downgrade()
        finally:
            eng.dispose()
        assert schema_of(sync_url) == before


def test_a_downgrade_refused_below_the_top_revision_changes_nothing():
    """Each revision commits on its own, so a refusal met part-way down the chain would
    leave the revisions above it undone. Every refusal is asked before the first runs: a
    connection whose directions no single old direction holds stops the run with the
    first-sync and media tables of the revisions above it still in place."""
    directions = "connector_entity_directions"
    target = next(_declared(p)["down_revision"] for p in _revision_files() if directions in p.name)
    off = '{"products": "off", "stock": "off", "orders": "off", "customers": "off"}'
    with throwaway_db("refusal_first") as (_, sync_url):
        upgrade_to(sync_url, head_rev())
        before = schema_of(sync_url)
        eng = create_engine(sync_url)
        try:
            with eng.begin() as conn:
                conn.execute(text("INSERT INTO connector_configs (company_id, connector, entity_directions) "
                                  "VALUES (:c, 'woocommerce', CAST(:d AS json))"),
                             {"c": str(uuid.uuid4()), "d": off})
        finally:
            eng.dispose()
        with pytest.raises(RuntimeError, match="Cannot downgrade connector directions"):
            _downgrade_to(sync_url, target)
        eng = create_engine(sync_url)
        try:
            with eng.connect() as conn:
                version = conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
        finally:
            eng.dispose()
        after = schema_of(sync_url)
    assert version == head_rev()
    assert after == before


def test_a_downgrade_with_a_kept_payment_naming_no_invoice_is_refused_before_anything_changes():
    """The old unmatched_payments.document needs an invoice: a kept Stripe payment that names
    none stops a downgrade to main's schema before any revision above it is undone."""
    target = next(_declared(p)["down_revision"] for p in _revision_files() if p.name.startswith("d5e2f8a3b0c4_"))
    with throwaway_db("kept_no_invoice") as (_, sync_url):
        upgrade_to(sync_url, head_rev())
        eng = create_engine(sync_url)
        try:
            with eng.begin() as conn:
                _insert_required(conn, "unmatched_payments", reference="'pi_kept'")
        finally:
            eng.dispose()
        before = schema_of(sync_url)
        with pytest.raises(RuntimeError, match="name no invoice: payment pi_kept"):
            _downgrade_to(sync_url, target)
        assert schema_of(sync_url) == before


def test_a_downgrade_with_one_idempotency_key_in_two_companies_is_refused_before_anything_changes():
    """The old ledger holds each idempotency key once across all companies: a key two companies
    hold (a restored copy beside its original, a provider object's key) stops a downgrade below
    the per-company constraint before any revision above it is undone."""
    target = next(_declared(p)["down_revision"] for p in _revision_files() if p.name.startswith("y8z9a0b1c2d3_"))
    with throwaway_db("shared_ledger_key") as (_, sync_url):
        upgrade_to(sync_url, head_rev())
        eng = create_engine(sync_url)
        try:
            with eng.begin() as conn:
                for slug in ("original", "copy"):
                    company = f"'{uuid.uuid4()}'"
                    _insert_required(conn, "companies", id=company, slug=f"'{slug}'")
                    _insert_required(conn, "ledger", company_id=company, idempotency_key="'transfer:po_1'")
        finally:
            eng.dispose()
        before = schema_of(sync_url)
        with pytest.raises(RuntimeError, match="held by more than one company: transfer:po_1"):
            _downgrade_to(sync_url, target)
        assert schema_of(sync_url) == before


def _insert_required(conn, table: str, **values: str) -> None:
    """One row of *table* with every required column filled: *values* (SQL literals) by name,
    the rest with a value of the column's type."""
    required = conn.execute(text(
        "SELECT column_name, data_type FROM information_schema.columns WHERE table_name = :t "
        "AND is_nullable = 'NO' AND column_default IS NULL"), {"t": table}).all()
    fill = {"uuid": "gen_random_uuid()", "integer": "1", "bigint": "1", "numeric": "1",
            "boolean": "false", "json": "'{}'", "jsonb": "'{}'"}
    columns = {name: fill.get(kind, "now()" if kind.startswith("timestamp") else "'x'") for name, kind in required}
    columns.update(values)
    conn.execute(text(f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({', '.join(columns.values())})"))


def _module_functions(tree: ast.Module) -> dict[str, ast.FunctionDef]:
    return {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}


def _tightens(node: ast.AST) -> bool:
    """An ``alter_column(..., nullable=False)`` or raw ``SET NOT NULL``, which fails on a row
    holding NULL, or a unique constraint or index created (``create_unique_constraint``,
    ``create_index(..., unique=True)``, raw ``UNIQUE``), which fails on rows sharing its key:
    either can refuse like a raise."""
    if isinstance(node, ast.Call):
        attr = getattr(node.func, "attr", None)
        flag = {"alter_column": ("nullable", False), "create_index": ("unique", True)}.get(attr)
        return attr == "create_unique_constraint" or flag is not None and any(
            k.arg == flag[0] and isinstance(k.value, ast.Constant) and k.value.value is flag[1]
            for k in node.keywords)
    return isinstance(node, ast.Constant) and isinstance(node.value, str) and any(
        word in node.value.upper() for word in ("SET NOT NULL", "UNIQUE"))


# Downgrades whose unique constraint cannot fail on any data the upgraded schema can hold.
_UNIQUE_CANNOT_FAIL = {
    "x7c8d9e0f1a2": "(company, user, operation) is wider than the upgrade's (company, operation)",
    "y3q4r5s6t7u8": "the unique column is added empty in the same downgrade",
}


def _can_refuse(functions: dict[str, ast.FunctionDef], name: str, seen: set[str]) -> bool:
    seen.add(name)
    for node in ast.walk(functions[name]):
        if isinstance(node, ast.Raise) or _tightens(node):
            return True
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) \
                and node.func.id in functions and node.func.id not in seen \
                and _can_refuse(functions, node.func.id, seen):
            return True
    return False


def test_every_downgrade_that_can_refuse_declares_its_refusal():
    """A downgrade that can raise, tighten a column to NOT NULL or create a unique constraint,
    itself or through its module's helpers, says why in ``downgrade_refusal(bind)``, which the
    migration env asks before any revision of the run changes the schema
    (celerp/migrations/env.py _refusals_first). A unique constraint no data can break is named in
    _UNIQUE_CANNOT_FAIL with the reason; an entry that no longer names such a downgrade fails."""
    undeclared, cannot_fail = [], set()
    for path in _revision_files():
        functions = _module_functions(ast.parse(path.read_text(encoding="utf-8")))
        if "downgrade" not in functions or "downgrade_refusal" in functions \
                or not _can_refuse(functions, "downgrade", set()):
            continue
        revision = _declared(path)["revision"]
        (cannot_fail.add(revision) if revision in _UNIQUE_CANNOT_FAIL else undeclared.append(path.name))
    assert undeclared == []
    assert cannot_fail == set(_UNIQUE_CANNOT_FAIL)


def test_ai_charges_from_before_the_usage_record_are_carried_over():
    """The assistant's tables are created at startup, so a database that has started the
    app holds them before the usage record exists; each charged question and receipts
    job becomes one final usage row, and nothing that was not charged does."""
    from celerp.models.base import Base

    ai = [Base.metadata.tables[t] for t in ("ai_conversations", "ai_messages", "ai_batch_jobs")]
    ids = {k: uuid.uuid4() for k in ("company", "user", "conversation", "asked", "free", "answer", "job", "idle")}
    with throwaway_db("ai_usage") as (_, sync_url):
        upgrade_to(sync_url, AFTER_SHIPPED[AFTER_SHIPPED.index("h2a3b4c5d6e7") - 1])
        eng = create_engine(sync_url)
        try:
            with eng.begin() as conn:
                conn.execute(text("INSERT INTO users (id, email, name, auth_hash, is_active, created_at) "
                                  "VALUES (:u, 'owner@example.test', 'Owner', 'x', true, now())"),
                             {"u": ids["user"]})
                conn.execute(text("INSERT INTO companies (id, name, slug, settings, is_active, created_at) "
                                  "VALUES (:c, 'Kept', 'kept', '{}', true, now())"), {"c": ids["company"]})
                for table in ai:
                    table.create(conn)
                # The jobs table as the app of that time created it, with its counters.
                conn.execute(text("ALTER TABLE ai_batch_jobs ADD COLUMN total_files integer NOT NULL DEFAULT 0, "
                                  "ADD COLUMN completed_files integer NOT NULL DEFAULT 0, "
                                  "ADD COLUMN failed_files integer NOT NULL DEFAULT 0, "
                                  "ADD COLUMN credits_consumed integer NOT NULL DEFAULT 0"))
                conversations, messages, jobs = ai
                conn.execute(conversations.insert().values(
                    id=ids["conversation"], company_id=ids["company"], user_id=ids["user"]))
                conn.execute(messages.insert(), [
                    {"id": ids["asked"], "conversation_id": ids["conversation"], "role": "user",
                     "content": "q", "credits_used": 2},
                    {"id": ids["free"], "conversation_id": ids["conversation"], "role": "user",
                     "content": "q", "credits_used": 0},
                    {"id": ids["answer"], "conversation_id": ids["conversation"], "role": "assistant",
                     "content": "a", "credits_used": 5},
                ])
                conn.execute(jobs.insert(), [
                    {"id": ids["job"], "company_id": ids["company"], "user_id": ids["user"], "status": "done",
                     "query": "q", "file_ids": []},
                    {"id": ids["idle"], "company_id": ids["company"], "user_id": ids["user"], "status": "failed",
                     "query": "q", "file_ids": []},
                ])
                # The counters are not columns of today's model, so they are written as that app wrote them.
                conn.execute(text("UPDATE ai_batch_jobs SET total_files = :n, credits_consumed = :c WHERE id = :j"),
                             [{"j": ids["job"], "n": 3, "c": 3}, {"j": ids["idle"], "n": 1, "c": 0}])
            carried = []
            for _ in range(2):  # carried over again (down, then up): the same rows, once each
                upgrade_to(sync_url, head_rev())
                with eng.connect() as conn:
                    carried.append(conn.execute(text(
                        "SELECT operation_id, company_id, user_id, credits, pending FROM ai_usage")).all())
                _downgrade_to(sync_url, "h4c5d6e7f8a9")  # below the usage record's reconcile column
        finally:
            eng.dispose()
    expected = [(ids["asked"], ids["company"], ids["user"], 2, False), (ids["job"], ids["company"], ids["user"], 3, False)]
    assert [sorted(rows) for rows in carried] == [sorted(expected)] * 2


def _without_instance_meta(schema: dict[str, set]) -> dict[str, set]:
    return {kind: {row for row in rows if not (isinstance(row, tuple) and row[0] == "instance_meta")}
            for kind, rows in schema.items()}


def _newest_celerp(sync_url: str) -> str | None:
    eng = create_engine(sync_url)
    try:
        with eng.connect() as conn:
            return conn.execute(text("SELECT value FROM instance_meta WHERE key = :k"),
                                {"k": NEWEST_CELERP_KEY}).scalar()
    finally:
        eng.dispose()


def _downgrade_to(sync_url: str, revision: str) -> None:
    alembic_run(sync_url, "downgrade", revision)


def _populate(sync_url: str) -> dict[str, str]:
    """One company with a user, a signed-in session, an item and an import, as the
    last release stores them."""
    ids = {k: str(uuid.uuid4()) for k in ("company", "user", "batch")}
    eng = create_engine(sync_url)
    try:
        with eng.begin() as conn:
            conn.execute(text("INSERT INTO users (id, email, name, auth_hash, is_active, created_at) "
                              "VALUES (:u, 'owner@example.test', 'Owner', 'x', true, now())"), {"u": ids["user"]})
            conn.execute(text("INSERT INTO companies (id, name, slug, settings, is_active, created_at) "
                              "VALUES (:c, 'Kept', 'kept', '{}', true, now())"), {"c": ids["company"]})
            conn.execute(text("INSERT INTO user_companies (id, user_id, company_id, role, is_active) "
                              "VALUES (gen_random_uuid(), :u, :c, 'owner', true)"),
                         {"u": ids["user"], "c": ids["company"]})
            conn.execute(text("INSERT INTO user_auth_state (user_id, nonce) VALUES (:u, 'before')"),
                         {"u": ids["user"]})
            conn.execute(text("INSERT INTO session_registry (jti, user_id, expiry, created_at) "
                              "VALUES ('old-session', :u, now() + interval '1 day', now())"), {"u": ids["user"]})
            conn.execute(text(
                "INSERT INTO ledger (company_id, entity_id, entity_type, event_type, data, source, "
                "idempotency_key, ts) VALUES (:c, 'item:kept', 'item', 'item.created', "
                "'{\"sku\": \"KEPT\"}', 'test', 'kept-1', now())"), {"c": ids["company"]})
            conn.execute(text(
                "INSERT INTO projections (company_id, entity_id, entity_type, state, version, updated_at) "
                "VALUES (:c, 'item:kept', 'item', '{\"sku\": \"KEPT\"}', 1, now())"), {"c": ids["company"]})
            conn.execute(text(
                "INSERT INTO import_batches (id, company_id, entity_type, filename, row_count, entity_ids, "
                "idempotency_keys) VALUES (:b, :c, 'item', 'items.csv', 1, '[\"item:kept\"]', '[\"kept-1\"]')"),
                {"b": ids["batch"], "c": ids["company"]})
    finally:
        eng.dispose()
    return ids


def _business_data(sync_url: str, ids: dict[str, str]) -> dict[str, object]:
    eng = create_engine(sync_url)
    try:
        with eng.connect() as conn:
            return {
                "ledger": conn.execute(text("SELECT entity_id, data::text FROM ledger WHERE company_id = :c"),
                                       {"c": ids["company"]}).all(),
                "projections": conn.execute(text(
                    "SELECT entity_id, state::text FROM projections WHERE company_id = :c"),
                    {"c": ids["company"]}).all(),
                "batches": conn.execute(text("SELECT id::text, entity_ids::text FROM import_batches")).all(),
                "members": conn.execute(text("SELECT user_id::text, role FROM user_companies")).all(),
            }
    finally:
        eng.dispose()


def test_upgrade_downgrade_and_fresh_install_agree_on_the_schema():
    with throwaway_db("graph_up") as (up_async, up_sync), throwaway_db("graph_new") as (new_async, _new_sync):
        upgrade_to(up_sync, RELEASE_HEAD)
        at_release = schema_of(up_sync)
        ids = _populate(up_sync)
        kept = _business_data(up_sync, ids)

        _apply_migrations(up_async)
        upgraded = schema_of(up_sync)
        _apply_migrations(new_async)
        fresh = schema_of(_new_sync)

        assert upgraded["stamp"] == fresh["stamp"] == {head_rev()}
        assert upgraded == fresh
        assert _business_data(up_sync, ids) == kept
        eng = create_engine(up_sync)
        try:
            with eng.connect() as conn:
                # An import from before this release cannot be shown to be undoable.
                assert conn.execute(text("SELECT reversible FROM import_batches")).scalars().all() == [False]
                # Sessions that name no company are signed out, and so are the tokens behind them.
                assert conn.execute(text("SELECT count(*) FROM session_registry")).scalar_one() == 0
                assert conn.execute(text("SELECT nonce FROM user_auth_state")).scalar_one() != "before"
        finally:
            eng.dispose()

        _downgrade_to(up_sync, RELEASE_HEAD)
        # The record of the newest Celerp that opened the database is not part of any
        # revision, so going back a release keeps it: that copy is still refused.
        assert _without_instance_meta(schema_of(up_sync)) == at_release
        assert _newest_celerp(up_sync) == running_version()
        assert _business_data(up_sync, ids) == kept

        _apply_migrations(up_async)
        assert schema_of(up_sync) == fresh
        assert _business_data(up_sync, ids) == kept


@pytest.mark.parametrize("start", [MODULE_WORK_HEAD, MAIN_HEAD])
def test_a_database_at_an_earlier_head_reaches_head(start):
    with throwaway_db("graph_mod") as (mod_async, mod_sync), throwaway_db("graph_new") as (new_async, new_sync):
        upgrade_to(mod_sync, start)
        _apply_migrations(mod_async)
        _apply_migrations(new_async)

        assert schema_of(mod_sync)["stamp"] == {head_rev()}
        assert schema_of(mod_sync) == schema_of(new_sync)


def test_a_database_from_before_the_revisions_were_reordered_reaches_the_same_schema():
    """A database built while import reversibility still carried the ID that the
    unmatched refunds revision now has: stamped at that ID with only the import column
    present. Migrating it must add the refunds table rather than trust the stamp."""
    with throwaway_db("graph_old") as (old_async, old_sync), throwaway_db("graph_new") as (new_async, new_sync):
        upgrade_to(old_sync, "r5g6b7c8d9e0")
        with history_by_hand(old_sync) as conn:
            conn.execute(text("ALTER TABLE import_batches ADD COLUMN reversible BOOLEAN DEFAULT false NOT NULL"))
            conn.execute(text("UPDATE alembic_version SET version_num = 's6h7c8d9e0f1'"))

        _apply_migrations(old_async)
        _apply_migrations(new_async)

        assert schema_of(old_sync) == schema_of(new_sync)


# Tables this release adds that belong to no company and outlive one: each records something
# about a company's online payments, or a Xero access close still owed to the relay, that has
# to outlive the company, so a company backup never carries them.
OUTLIVES_ITS_COMPANY = {"migration_relay_closes", "payment_closures", "payment_recoveries", "unmatched_payments",
                        "unmatched_refunds", "receipt_allocations"}

# Tables this release adds that belong to a person on this installation, never to a
# company, so no company backup carries them.
BELONGS_TO_A_PERSON = {"migration_templates", "migration_batch_files"}


def test_every_table_and_column_this_release_adds_is_placed_for_company_backups():
    from celerp.migrations._auto_stamp import extract_signatures
    from celerp.models.base import Base
    from celerp.services import company_backup as cb

    script = ScriptDirectory.from_config(build_alembic_config())
    added = {sig.table
             for rev in script.walk_revisions(base=RELEASE_HEAD, head="heads") if rev.revision != RELEASE_HEAD
             for sig in extract_signatures(Path(rev.path)) if sig.kind in ("create_table", "add_column")}
    tables = Base.metadata.tables

    assert added >= OUTLIVES_ITS_COMPANY | BELONGS_TO_A_PERSON
    for table in sorted(added):
        if "company_id" in tables[table].c:
            assert (table in cb.PORTABLE_TABLES) != (table in cb.EXCLUDED_TABLES), table
        else:
            # Without a company column a table is either one of those above or hangs
            # off a table that stays with the installation (a notice's read receipts,
            # a user's password resets).
            parents = {fk.column.table.name for fk in tables[table].foreign_keys}
            assert table not in cb.PORTABLE_TABLES, table
            assert table in OUTLIVES_ITS_COMPANY or parents & {*cb.EXCLUDED_TABLES, "users"}, table
