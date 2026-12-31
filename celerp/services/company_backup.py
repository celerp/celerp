# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Company backups.

A company backup is one company's records, settings and attachment files in a single
``.celerp-company`` file, restored elsewhere as a new, independent company. It never
carries users, sign-in data, connector credentials, share links or anything else of
the installation it came from.

The file is a zip holding ``manifest.json``, one ``tables/<table>.jsonl`` per backed-up
table (one row per line, as Postgres renders it with ``to_jsonb``) and
``attachments/<name>``. Every member carries its sha256 in the manifest.

Which tables are backed up is read from the database itself: every table with a
``company_id`` column, and every table named with an installed module's table prefix,
is either backed up or listed in ``EXCLUDED_TABLES``. A module says in its manifest's
``company_backup`` which of its tables belong to the company (``"include"``) and which
to this installation (``"exclude"``, such as credentials or caches). A company table
nobody classified, or a module table its module does not name, stops the export only of
a company that holds rows in it; one that cannot be scoped to a company stops every export.
Tables are written and restored in foreign-key order, a batch at a time.

Restoring creates a new company with fresh ids for the company and every backed-up
row, remaps every value that exactly equals an old id or attachment URL, inserts the
rows, reads them back and checks every table against the backup before committing.
Any failure rolls everything back, including attachment files already stored. A restore
that never finishes, because the process or host stopped, leaves a landing marker for its
new company; ``reconcile_landings`` removes the attachment files of every such company that
was never committed.

Every backup names its company's lineage: an opaque id derived from the company it was
first made from (never that company's id), kept by each company restored from it. A copy of a company opened where that company,
or another restored from the same lineage, already exists can replace it
(``replace_company``): its owner types its name, a backup of it is kept first, and the
copy takes its place in one transaction.
"""

from __future__ import annotations

import asyncio
import errno
import hashlib
import json
import logging
import re
import uuid
import zipfile
import zlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Context
from pathlib import Path

from fastapi import HTTPException
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from packaging.version import InvalidVersion

import celerp.db
from celerp import db_catalog
from celerp.json_text import dump_json
from celerp.importers.tabular import ZIP_ERRORS, open_zip_member, zip_directory_fits
from celerp.localization.upgrade import upgrade_restored
from celerp.migrations.compatibility import is_newer_than_running, running_version
from celerp.services.dev_release_guard import PROJECTION_SEMANTICS
from celerp.services.money import to_decimal
from celerp.models.accounting import UserCompany
from celerp.models.company import Company, Location, User
from celerp.modules.importer import TABLE_NAME, InstalledModules, installed_modules
from celerp.help.schema import module_prefix
from celerp.modules import requirements
from celerp.modules.boundary import take_company_locks
from celerp.modules.loader import module_label, modules_holding_events, unidentified_events
from celerp.modules.registry import commit_with_load_set, company_modules, hold_module_state, set_enabled
from celerp.notifications.service import create_keyed
from celerp.services import attachments, bootstrap, company_lifecycle, location_default_notice, payments
from celerp.services.auth import HAS_COMPANY, hold_companyless_login, password_attempts
from celerp.services.business_time import business_today
from celerp.services.company_settings import NUMBERING_CONFIRMED, RETURNS_HELD, SET_BY_KEYS
from celerp.services import company_backup_files as files
from celerp.services.company_backup_files import TRY_AGAIN, private_file
from celerp.services.company_lock import hold_company, lock_company, lock_company_for_deletion, locked_company
from celerp.services.locations import make_default_location
from celerp.services.lot_origin import place_company_stock
from celerp.services.migrations import COMPANY_NAME_MAX, company_name_error
from celerp.services.permissions import act_for
from celerp.services.provisioning import create_install_owner, hold_owner, provision_restored_company
from celerp.services import statement_line_upgrade as line_upgrade
from celerp.services.field_fingerprints import fingerprint
from ui.i18n import t

logger = logging.getLogger(__name__)

FORMAT = "celerp-company-backup"
FORMAT_VERSION = 2
EXTENSION = ".celerp-company"

# The core and bundled-module company tables a backup carries, each with the module that
# creates it (None: Celerp's own). A copy holding rows in a module's table needs that module,
# whatever module list the copy records: older copies record none.
PORTABLE_TABLES: dict[str, str | None] = {
    "locations": None, "work_centers": None, "ledger": None, "projections": None,
    "accounts": "celerp-accounting", "bank_accounts": "celerp-accounting",
    "reconciliation_sessions": "celerp-accounting", "reconciliation_rules": "celerp-accounting",
    "bank_statement_lines": "celerp-accounting", "label_templates": "celerp-labels",
    "compliance_records": None,
}

# Company tables that stay with the installation, and why.
EXCLUDED_TABLES = {
    "user_companies": "people and their roles belong to the installation",
    "connector_configs": "connector credentials",
    "connector_sources": "connector links to outside services",
    "company_peer_grants": "company integration credentials",
    "compliance_credentials": "tax authority credentials, encrypted under this installation's key",
    "statutory_operations": "what this company sent to the tax authority; a restored copy is a new company that has sent nothing",
    "company_peer_identities": "company integration identity mappings",
    "company_peer_attention": "records a connected company sent that were not applied",
    "company_peer_deliveries": "records sent to or declined from a connected company",
    "company_peer_accounts": "accounts linked to a connected company's chart",
    "marketplace_configs": "marketplace connection settings and credentials",
    "sync_runs": "connector sync history",
    "connector_first_syncs": "connector first-sync state",
    "connector_execution_leases": "connector sync runs in progress",
    "connector_execution_heartbeats": "connector sync runs in progress",
    "outbound_queue": "messages waiting to leave this installation",
    "doc_share_tokens": "share links issued by this installation",
    "subscription_email_attempts": "in-flight email messages belong to this installation",
    "connector_media_tokens": "image links issued by this installation",
    "notifications": "per-user notices",
    "ai_conversations": "per-user assistant history",
    "ai_batch_jobs": "assistant job state",
    "ai_usage": "per-user assistant usage",
    "import_batches": "import job state",
    "migration_runs": "migration run state",
    "migration_cleanup_tasks": "migration cleanup state",
    "session_registry": "sign-in sessions issued by this installation",
}


def written_from_copy(settings: dict, made: str | None = None) -> dict:
    """``settings`` of a company whose data was just written from a copy: its governed numbering
    series confirmed for none, whatever the copy held (celerp_docs.sequences._unconfirmed), and
    the recovery its return periods ending before today are filed or amended under
    (``RETURNS_HELD``, read by celerp.compliance.returns._recovery): the day of the write, the
    day the copy was made when ``made`` (its creation time) reads as one, else None, and a new
    generation for every write, so a confirmation given before a second write names neither."""
    try:
        made_on = datetime.fromisoformat(made).date().isoformat() if made else None
    except ValueError:
        made_on = None
    return {**settings, NUMBERING_CONFIRMED: {},
            RETURNS_HELD: {"before": business_today(settings.get("timezone")).isoformat(), "made": made_on,
                           "generation": uuid.uuid4().hex}}


# Settings that describe this installation or its people, not the business.
DROPPED_SETTINGS = frozenset({
    "ai_memory", "reorder_alert_email", "column_prefs",
    "pay_tip_shown", "reorder_last_scan_at", "restored_backup", "lineage_id", "firm_locks",
    "subscription_summary_ack", NUMBERING_CONFIRMED, RETURNS_HELD,
}) | SET_BY_KEYS

# The company a restored company descends from, carried in the manifest, never remapped.
LINEAGE_SETTING = "lineage_id"

# What role permissions allow is installation policy. A backup carries the company's own
# customizations, but a restore applies them only to a copy beside the company it came
# from, where the same people work under them; anywhere else the restored company works
# under this installation's role permissions.
ROLE_PERMISSIONS_SETTING = "role_grants"
# The permission a restore that creates or replaces a company acts under there.
LIFECYCLE = "manage_company_lifecycle"

# What a backup carries and what stays with the installation, as the preview states it.
INCLUDED = ("records", "settings", "attachments")
EXCLUDED = ("users", "passwords", "sessions", "connections", "share_links")

# Missing files kept with the restored company, and named in its notice.
FILES_SHOWN, _FILES_NAMED = 50, 10
# Records whose difference from their history can be one of amounts.
_AMOUNT_RECORDS = ("journal_entry", "doc")
# How storing a file fails when this computer cannot hold its name.
_UNUSABLE_NAME = {errno.EINVAL, errno.ENAMETOOLONG, errno.EILSEQ}
# Columns every reader expects to hold a JSON object.
OBJECT_COLUMNS = {"ledger": "data", "projections": "state"}

MODES = frozenset({"settings", "new_company", "start_company", "bootstrap"})

MAX_UPLOAD_BYTES = 2 * 1024 ** 3
MAX_MEMBERS = 200_000
# One table's rows as JSON lines, streamed. 512 MB holds about a million ledger events
# at their usual half a kilobyte each, well past the largest company a copy is made of.
MAX_MEMBER_BYTES = 512 * 1024 ** 2
MAX_TOTAL_BYTES = 8 * 1024 ** 3
# Members read whole: the manifest, one table row, one attachment (the ordinary attachment limit).
MAX_MANIFEST_BYTES = 64 * 1024 ** 2
# One row as JSON. Item and document state is a few kilobytes; the largest real rows are
# documents with thousands of lines and company settings, a few megabytes at most.
MAX_ROW_BYTES = 8 * 1024 ** 2
# One row's values (objects, arrays, keys and scalars). Parsed JSON takes about a hundred
# bytes per value (a row of empty objects is fifty times its text), and a string written
# with escapes about twenty times its text, so with the byte limit a row's memory stays
# under about 200 MB. A document line is about a dozen values, so a row holds a document
# of some 20,000 lines.
MAX_ROW_NODES = 250_000
# How deeply one row's values nest. Real rows nest a handful of levels, and a restore
# walks each row recursively.
MAX_ROW_DEPTH = 100
# Rows are read and written in batches that end at BATCH_ROWS rows or BATCH_BYTES of
# JSON, whichever comes first, so wide rows cannot make one batch large.
BATCH_ROWS = 1000
BATCH_BYTES = 1024 ** 2

_NO_COPY_MADE = " No copy was made."
# Refusals, as locale keys: each is translated where the BackupError is raised.
NOT_A_BACKUP = "company_backup.err_not_a_backup"
SYSTEM_BACKUP = "company_backup.err_system_backup"
DAMAGED = "company_backup.err_damaged"
INCOMPLETE = "company_backup.err_incomplete"
NEWER = "company_backup.err_newer"
TOO_LARGE = "company_backup.err_too_large"
TOO_LARGE_UPLOAD = "company_backup.err_too_large_upload"
TOO_LARGE_TO_BACK_UP = "company_backup.err_too_large_to_back_up"
ROW_TOO_LARGE_TO_BACK_UP = "company_backup.err_row_too_large"
UNDECLARED = "company_backup.err_undeclared"
UNSUPPORTED_MODULE = "company_backup.err_unsupported_module"
UNSUPPORTED = "company_backup.err_unsupported"
UNSAVABLE = "company_backup.err_unsavable"
DISK_FULL = "company_backup.err_disk_full"
_DISK_FULL = "53100"  # the SQLSTATE of a server whose disk is full
ATTACHMENT_FAILED = "company_backup.err_attachment_failed"
MISMATCH = "company_backup.err_mismatch"
DISAGREE = "company_backup.err_disagree"
CHANGED_COPY = "company_backup.err_changed_copy"
FOREIGN = "company_backup.err_foreign"
ALREADY_SET_UP = "company_backup.err_already_set_up"
NOT_A_MEMBER = "company_backup.err_not_a_member"
DEACTIVATED = "company_backup.err_deactivated"
STALE_PREVIEW = "company_backup.err_stale_preview"
FILES_MISSING = "company_backup.err_files_missing"
MODULES_REQUIRED = "company_backup.err_modules_required"
UNIDENTIFIED_EVENTS = "company_backup.err_unidentified_events"
NAME_TAKEN = "company_backup.err_name_taken"
OLDER = "company_backup.err_older"
RESHAPED = "company_backup.err_reshaped"
RESTORE_RUNNING = "company_backup.err_restore_running"
OTHER_RESTORE_RUNNING = "company_backup.err_other_restore_running"
REPLACE_OWNER_ONLY = "company_backup.err_replace_owner_only"
REPLACE_NAME = "company_backup.err_replace_name"
REPLACE_CHANGED = "company_backup.err_replace_changed"
REPLACE_NOT_BACKED_UP = "company_backup.err_replace_not_backed_up"
KEPT_NOT_FOUND = "company_backup.err_kept_not_found"
REPLACE_GONE = "company_backup.err_replace_gone"
REPLACE_UNFINISHED = "company_backup.err_replace_unfinished"

_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_RAW_NUL = re.compile(rb"(?<!\\)(?:\\\\)*\\u0000")
_JSON_STRING = re.compile(rb'"[^"\\]*(?:\\.[^"\\]*)*"')
_BRACKET = re.compile(rb"[\[\]{}]")
_NUMBER = re.compile(r'"\\u0000([^"\\]*)\\u0000"')
_KEY_TYPES = frozenset({"uuid", "text", "varchar"})
_CHUNK = 1024 * 1024


class BackupError(Exception):
    """A refusal, with nothing restored. One with a ``code`` is one the owner can put right
    and continue with the same upload (``TRY_AGAIN``: a temporary problem, so the same request
    works later); any other ends the restore of that upload. ``upload_token`` names an upload
    kept although its preview could not be made yet."""

    upload_token: str | None = None

    def __init__(self, status_code: int, detail: str, code: str | None = None) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail
        self.code = code


class StalePreview(BackupError):
    """The restore confirmed a preview that no longer holds; ``plan`` is the current one."""

    def __init__(self, plan: RestorePlan) -> None:
        super().__init__(409, t(STALE_PREVIEW), "stale_preview")
        self.plan = plan


class FilesMissing(BackupError):
    """A copy would be made without ``files``, which cannot be read; asked before it is."""

    def __init__(self, files: list[dict]) -> None:
        super().__init__(409, t(FILES_MISSING), "files_missing")
        self.files = files


class ReplaceUnfinished(BackupError):
    """Not a refusal: the replace committed, then a follow-up step failed. The backup kept
    of the replaced company stays; ``finish_restore`` completes the follow-up."""

    def __init__(self, company_id: str, company_name: str) -> None:
        super().__init__(500, t(REPLACE_UNFINISHED, company=company_name), "replaced_unfinished")
        self.company_id = company_id


class ModulesRequired(BackupError):
    """Modules the backup needs are not ready here; ``modules`` says what each needs."""

    def __init__(self, modules: requirements.RequirementPlan) -> None:
        waiting = ", ".join(r.label for r in modules.requirements if r.status is not requirements.Status.READY)
        super().__init__(409, t(MODULES_REQUIRED, labels=waiting), "modules_required")
        self.modules = modules


# ── Schema ───────────────────────────────────────────────────────────────────

def _literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


@dataclass
class _Plan:
    order: list[str]
    schema: dict[str, db_catalog.Table]
    owners: dict[str, str]
    # Company tables not carried because of their shape here.
    refused: set[str]
    # Company tables a backup cannot carry: they stop the export of a company holding rows in them.
    blocked: dict[str, BackupError] = field(default_factory=dict)

    def outside_fks(self, table: str) -> list[tuple[str, ...]]:
        """Foreign keys of ``table`` pointing at a table the backup does not carry."""
        carried = set(self.order)
        return [fk.cols for fk in self.schema[table].fks
                if fk.target != "companies" and fk.target not in carried]


def _owner(table: str, prefixes: dict[str, str]) -> str | None:
    """The installed module whose table prefix names ``table``; the longest prefix wins."""
    hits = [(len(prefix), module) for module, prefix in prefixes.items() if table.startswith(prefix)]
    return max(hits)[1] if hits else None


def _module_shape_ok(table: db_catalog.Table) -> bool:
    if "company_id" not in table.columns:
        return False
    if len(table.pk) == 1:
        col = table.columns[table.pk[0]]
        return col.udt in _KEY_TYPES and not col.generated
    if len(table.pk) == 2 and table.pk[0] == "company_id":
        return table.columns[table.pk[1]].udt in ("text", "varchar")
    return False


INCLUDE, EXCLUDE = "include", "exclude"


def _declared(modules: InstalledModules, module: str) -> dict:
    """How the module's manifest says each of its tables travels with a company backup."""
    declared = modules.manifests.get(module, {}).get("company_backup")
    return declared if isinstance(declared, dict) else {}


def _refusal(table: str, owners: dict[str, str]) -> BackupError:
    """Why ``table`` stops an export, by module name; the table itself goes to the log only."""
    if table in owners:
        return BackupError(409, t(UNSUPPORTED_MODULE, label=module_label(owners[table])))
    return BackupError(409, t(UNSUPPORTED))


def _unsupported(label: str, owner: str | None, *, restoring: bool) -> BackupError:
    status = 422 if restoring else 409
    if owner:
        return BackupError(status, t("company_backup.err_module_form_restore", owner=owner, label=label) if restoring
                           else t("company_backup.err_module_form_copy", owner=owner, label=label))
    return BackupError(status, t("company_backup.err_data_form_restore", label=label) if restoring
                       else t("company_backup.err_data_form_copy", label=label))


async def _pin(session: AsyncSession, *, restoring: bool) -> None:
    try:
        await db_catalog.pin(session)
    except db_catalog.TableElsewhere as exc:
        raise _unsupported(exc.table, None, restoring=restoring) from None


async def _classify(session: AsyncSession, modules: InstalledModules, *, strict: bool) -> _Plan:
    """The tables a backup carries, parents first, as ``modules`` attribute and declare
    them. A company table it cannot carry is simply not carried on restore. On export
    (strict) a company table nobody classified, a module table its module does not name,
    and a table whose parent is not carried are recorded in ``blocked`` and stop the export
    of any company holding rows in them; a module table its module includes in a shape the
    backup cannot carry, or that cannot be scoped to a company, stops every export."""
    schema = await db_catalog.read(session)
    inherited = await db_catalog.inheriting(session)
    hidden = set(await db_catalog.hidden(session))
    # Only prefixes that pass the install check attribute tables: a hand-copied
    # module claiming a core or another module's table must not take it over.
    prefixes = dict(modules.prefixes)
    declarations = {module: _declared(modules, module) for module in prefixes}
    owners: dict[str, str] = {}
    carried: list[str] = []
    refused: set[str] = set()
    blocked: dict[str, BackupError] = {}

    def refuse(name: str, error: BackupError, *, scoped: bool) -> None:
        if not strict:
            return
        logger.warning("A company backup cannot carry %s", name)
        if not scoped or "company_id" not in schema[name].columns:
            raise error
        blocked[name] = error
    for name in sorted(schema):
        table = schema[name]
        owner = _owner(name, prefixes)
        if name in EXCLUDED_TABLES or (owner is None and "company_id" not in table.columns):
            continue
        if owner is not None and name not in PORTABLE_TABLES:
            if modules.manifests.get(owner, {}).get("table_prefix") != prefixes[owner]:
                # The prefix came from another installed copy of the module than the one
                # whose declarations and version a backup records.
                if strict:
                    raise BackupError(409, t("company_backup.err_module_twice", owner=owner))
                refused.add(name)
                continue
            how = declarations[owner].get(name)
            if how == EXCLUDE:
                continue
            owners[name] = owner
            if how != INCLUDE:
                refuse(name, BackupError(409, t(UNDECLARED, label=module_label(owner))), scoped=True)
                continue
            ok = _module_shape_ok(table)
        else:
            ok = name in PORTABLE_TABLES and bool(table.pk)
        # Reading a table another inherits from reads that table's rows too, which none of
        # its keys bind and which a key can name apart from it. A table this connection
        # cannot read every row of (``hidden``) cannot be carried whole, and a restore
        # takes only the tables a backup can name.
        if ok and name not in inherited and name not in hidden and TABLE_NAME.fullmatch(name):
            carried.append(name)
        else:
            refused.add(name)
            refuse(name, _refusal(name, owners), scoped=owner is None)
    changed = True
    while changed:
        changed = False
        keep = set(carried)
        order, unordered = db_catalog.fk_order(carried, schema)
        # A key one partition holds binds only that partition's rows, so the other rows'
        # values in its columns are data of their own that neither clearing nor remapping
        # may touch, wherever the key points.
        for name in list(carried):
            fks = schema[name].fks
            if (name in unordered or any(fk.partial for fk in fks)
                    or any(schema[name].columns[c].notnull for fk in fks
                           if fk.target != "companies" and fk.target not in keep for c in fk.cols)):
                refuse(name, _refusal(name, owners), scoped=True)
                carried.remove(name)
                refused.add(name)
                changed = True
    return _Plan(order=order, schema=schema, owners=owners, refused=refused, blocked=blocked)


async def undeclared_module_tables(session: AsyncSession) -> dict[str, list[str]]:
    """Each installed module's tables in this database that its manifest does not say how
    to back up, by module. Tables are attributed exactly as the backup attributes them."""
    schema = await db_catalog.read(session)
    modules = installed_modules()
    prefixes = dict(modules.prefixes)
    found: dict[str, list[str]] = {}
    for module in sorted(prefixes):
        declared = _declared(modules, module)
        tables = [name for name in sorted(schema) if _owner(name, prefixes) == module
                  and name not in PORTABLE_TABLES and name not in EXCLUDED_TABLES
                  and declared.get(name) not in (INCLUDE, EXCLUDE)]
        if tables:
            found[module] = tables
    return found


async def notify_undeclared_module_tables(session: AsyncSession) -> None:
    """A bell notice in every company for each installed module keeping data its manifest
    does not place in or out of a company backup, deduped while it stands. Caller commits."""
    from celerp.notifications import service as notif_service

    for module, tables in (await undeclared_module_tables(session)).items():
        logger.warning("The %s module does not declare how %s travel with a company backup", module, tables)
        label = module_label(module)
        await notif_service.notify_every_company(
            session, "modules", f"The {label} module needs an update",
            f"The {label} module keeps data it has not said belongs in a company copy. No company "
            "copy can be made of a company holding that data until the module is updated.",
            action_url="/modules")


async def classify(session: AsyncSession) -> list[str]:
    """The tables a backup of this database carries, in foreign-key insertion order."""
    return (await _classify(session, installed_modules(), strict=True)).order


# ── Values ───────────────────────────────────────────────────────────────────

def remap(value, id_map: dict[str, str]):
    """A copy of a parsed JSON value with every string that exactly equals a key of
    ``id_map`` replaced by its value. Dict keys and substrings are never replaced."""
    if isinstance(value, str):
        return id_map.get(value, value)
    if isinstance(value, dict):
        return {k: remap(v, id_map) for k, v in value.items()}
    if isinstance(value, list):
        return [remap(v, id_map) for v in value]
    return value


def _uuids(value, found: set[str]) -> None:
    """Add every string in a parsed JSON value that remap() would treat as an id."""
    if isinstance(value, str):
        if _UUID.fullmatch(value):
            found.add(value)
    elif isinstance(value, dict):
        for v in value.values():
            _uuids(v, found)
    elif isinstance(value, list):
        for v in value:
            _uuids(v, found)


def _refuse_constant(name: str):
    raise ValueError(name)


def _row_too_large(line: bytes) -> bool:
    """Whether a row of JSON would parse to more than MAX_ROW_NODES values or nest deeper
    than MAX_ROW_DEPTH. Every value past the first follows a comma, colon or opening
    bracket outside a string."""
    bare = _JSON_STRING.sub(b"", line)
    if 1 + sum(bare.count(c) for c in (b",", b":", b"[", b"{")) > MAX_ROW_NODES:
        return True
    depth = 0
    for bracket in _BRACKET.findall(bare):
        depth += 1 if bracket in b"[{" else -1
        if depth > MAX_ROW_DEPTH:
            return True
    return False


def _parse_row(line: bytes | str):
    """One row, with every non-integer number kept as its exact text so it is written
    back digit for digit. A row too large to parse (_row_too_large) is refused before it
    is parsed."""
    if _row_too_large(line.encode() if isinstance(line, str) else line):
        raise BackupError(422, t(TOO_LARGE))
    return json.loads(line, parse_float=lambda s: "\x00" + s + "\x00", parse_constant=_refuse_constant)


def _dump_rows(rows: list[dict]) -> str:
    return _NUMBER.sub(r"\1", dump_json(rows))


def _number(spelled: str) -> str:
    """A number by its exact value, whatever its spelling: 0.00, 0.0 and 0 are one value."""
    value = to_decimal(spelled)
    if not value:
        return "\x000"
    return "\x00" + str(value.normalize(Context(prec=max(len(value.as_tuple().digits), 1))))


def _canonical(value):
    """A parsed row with every number in one exact spelling (_number), for comparing
    records by value rather than by how their numbers were written."""
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, int):
        return _number(str(value))
    if isinstance(value, str):
        return _number(value[1:-1]) if len(value) > 1 and value[0] == value[-1] == "\x00" else value
    if isinstance(value, dict):
        return {k: _canonical(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_canonical(v) for v in value]
    return value


def _row_digest(row: dict) -> int:
    return int(hashlib.sha256(json.dumps(_canonical(row), sort_keys=True).encode()).hexdigest(), 16)


def _has_nul(value) -> bool:
    """Whether any text in a value holds a NUL character, which the database cannot store."""
    if isinstance(value, str):
        return "\x00" in value
    if isinstance(value, dict):
        return any(_has_nul(k) or _has_nul(v) for k, v in value.items())
    if isinstance(value, list):
        return any(_has_nul(v) for v in value)
    return False


def _kept_settings(settings: dict | None) -> dict:
    return {k: v for k, v in (settings or {}).items()
            if k not in DROPPED_SETTINGS and k != ROLE_PERMISSIONS_SETTING}


_LINEAGE_NAMESPACE = uuid.UUID("8c1f6a52-3b7e-4d0a-9f25-6e4b1d7c2a90")


def _first_lineage(company_id) -> str:
    """The lineage of a company not restored from a copy: derived from its id, so the copies
    of it share a lineage while no restored company holds the id itself."""
    return str(uuid.uuid5(_LINEAGE_NAMESPACE, str(company_id)))


def lineage_of(company: Company) -> str:
    """The lineage of the company ``company`` was first made from."""
    lineage = (company.settings or {}).get(LINEAGE_SETTING)
    return lineage if _is_uuid(lineage) else _first_lineage(company.id)


async def _of_lineage(session: AsyncSession, company_ids, lineage: str) -> bool:
    """Whether every one of these companies is of ``lineage``."""
    if any(not _is_uuid(c) for c in company_ids):
        return False
    found = (await session.scalars(select(Company).where(Company.id.in_([uuid.UUID(c) for c in company_ids])))).all()
    return len(found) == len(set(company_ids)) and all(lineage_of(c) == lineage for c in found)


def _copy_lineage(manifest_company: dict) -> str:
    """The lineage a copy names; one made before copies named it is of its own company's."""
    return manifest_company.get("lineage_id") or _first_lineage(manifest_company["id"])


async def _batches(session: AsyncSession, table: db_catalog.Table, company_id, expr: str):
    """The company's rows of one table as JSON text, in primary-key order, in batches of at
    most BATCH_ROWS rows and BATCH_BYTES of JSON (a batch always holds at least one row).

    The byte cut is made in the database, so rows past it are never sent. After a cut the
    next fetch asks for twice as many rows as fitted, growing back to BATCH_ROWS."""
    q = db_catalog.ident(table.name)
    udt = {c: table.columns[c].udt for c in table.pk}
    keys = ", ".join(f"t.{db_catalog.ident(c)}::text AS k{i}" for i, c in enumerate(table.pk))
    natives = ", ".join(f"t.{db_catalog.ident(c)} AS o{i}" for i, c in enumerate(table.pk))
    picked = ", ".join(f"k{i}" for i in range(len(table.pk)))
    ordered = ", ".join(f"o{i}" for i in range(len(table.pk)))
    order = ", ".join(f"t.{db_catalog.ident(c)}" for c in table.pk)
    company = f"CAST(CAST(:c AS text) AS {db_catalog.ident(table.columns['company_id'].udt)})"
    after = (f" AND ({order}) > ("
             + ", ".join(f"CAST(CAST(:k{i} AS text) AS {db_catalog.ident(udt[c])})" for i, c in enumerate(table.pk)) + ")")
    params: dict = {"c": str(company_id), "n": BATCH_ROWS, "b": BATCH_BYTES}
    first = True
    while True:
        rows = (await session.execute(text(
            f"SELECT {picked}, j, fetched FROM (SELECT s.*, count(*) OVER () AS fetched, "
            f"sum(octet_length(s.j)) OVER (ORDER BY {ordered} ROWS UNBOUNDED PRECEDING) "
            f"- octet_length(s.j) AS before FROM ("
            f"SELECT {keys}, {natives}, ({expr})::text AS j FROM {q} t WHERE t.company_id = {company}"
            f"{'' if first else after} ORDER BY {order} LIMIT :n) s) w "
            f"WHERE w.before < :b ORDER BY {ordered}"), params)).all()
        if not rows:
            return
        yield [r[-2] for r in rows]
        fetched, asked = rows[0][-1], params["n"]
        if fetched < asked and len(rows) == fetched:
            return
        params["n"] = min(BATCH_ROWS, 2 * (asked if len(rows) == fetched else len(rows)))
        first = False
        params.update({f"k{i}": v for i, v in enumerate(rows[-1][:-2])})


def _without(columns: list[str]) -> str:
    expr = "to_jsonb(t)"
    if columns:
        expr = f"({expr} - ARRAY[{', '.join(_literal(c) for c in columns)}]::text[])"
    return expr


# ── Export ───────────────────────────────────────────────────────────────────

class _Files:
    """The attachment files a company's values refer to: each URL's stored name, what is
    recorded beside it (its type and the name it was uploaded with), and its record."""

    def __init__(self, company_id) -> None:
        self.company_id = company_id
        self.found: dict[str, str] = {}
        self.facts: dict[str, dict] = {}
        self.records: dict[str, str] = {}

    def collect(self, value, record: str = "") -> None:
        if isinstance(value, str):
            name = attachments.company_file_name(self.company_id, value)
            if name is not None:
                self.found[value] = name
                if record:
                    self.records.setdefault(value, record)
        elif isinstance(value, dict):
            if isinstance(value.get("url"), str) and (value.get("mime") or value.get("filename")):
                self.facts.setdefault(value["url"], value)
            for v in value.values():
                self.collect(v, record)
        elif isinstance(value, list):
            for v in value:
                self.collect(v, record)

    def backup_name(self, url: str, taken) -> str | None:
        """The name a stored file travels under: its own when it ends in its type's stored
        extension, otherwise renamed to the stored extension of the type recorded beside it
        (files stored before extensions were derived from the type), and a fresh one when
        another file has it. None when neither gives an allowed type, since a restore would
        not store the file."""
        name = self.found[url]
        mime = attachments.stored_file_type(name) or self.facts.get(url, {}).get("mime")
        backup_name = attachments.stored_file_name(name, mime) if isinstance(mime, str) else None
        if backup_name in taken:
            return attachments.stored_file_name(uuid.uuid4().hex, mime)
        return backup_name

    def missing(self, url: str) -> dict:
        """How a file left out of the copy is listed: by the name it was uploaded with and
        its record's."""
        return {"url": url, "name": str(self.facts.get(url, {}).get("filename") or self.found[url]),
                "record": self.records.get(url, "")}


def _record_name(table: str, row: dict) -> str:
    """What a person knows a record by; "" for a row that is not one."""
    if table != "projections":
        return ""
    state = row.get("state") or {}
    return str(state.get("ref_id") or state.get("name") or state.get("memo") or row.get("entity_id") or "")


async def _share_schema(session: AsyncSession, *, restoring: bool) -> None:
    """Hold the schema key shared until the transaction ends, so no schema change runs
    meanwhile; refused at once while one runs or waits."""
    if not await celerp.db.share_schema(session):
        raise BackupError(409, t("company_backup.err_updating_restore") if restoring
                          else t("company_backup.err_updating_copy"), TRY_AGAIN)


# Who made each change travels as a label in the event's metadata: the person's name, and
# a one-way reference to their account that only recognises them when the backup returns
# to the installation it came from. User accounts and their ids never travel, so the
# event's own link to its author is cleared on export.
_USER_REF = "encode(sha256(convert_to('celerp-backup-actor:' || CAST(u.id AS text), 'UTF8')), 'hex')"
_ACTOR_LABEL = (
    "COALESCE((SELECT jsonb_build_object('metadata', COALESCE(CAST(t.metadata AS jsonb), '{}'::jsonb) "
    f"|| jsonb_build_object('backup_actor', jsonb_build_object('name', u.name, 'user_ref', {_USER_REF}))) "
    "FROM users u WHERE u.id = t.actor_id "
    "AND jsonb_typeof(COALESCE(CAST(t.metadata AS jsonb), '{}'::jsonb)) = 'object'), '{}'::jsonb)")


async def export_company_snapshot(company_id, out: Path, *, provenance: dict | None = None) -> dict:
    """Write a backup of one company to ``out``; returns its manifest.

    Everything the backup holds is read through its own session in one read-only
    repeatable-read transaction, so the company, its settings, every table and every
    attachment reference come from the same moment: a write committed meanwhile is either
    wholly in the backup or wholly absent from it. Writers are never blocked, but a
    carried table's partitions cannot be detached until the backup is written; a carried
    table joined to another or changed meanwhile refuses the backup. SQLite has one
    writer at a time, so there one plain transaction reads the same moment.

    Refused, with nothing written, when the company holds data Celerp cannot back up or is
    deleted before its backup is finished."""
    partial = out.with_name(out.name + ".partial")
    try:
        async with celerp.db.engine.connect() as conn:
            if conn.dialect.name != "sqlite":
                # Set on the connection, not with SET TRANSACTION: the version fence's
                # check is the first statement of every transaction.
                conn = await conn.execution_options(
                    isolation_level="REPEATABLE READ", postgresql_readonly=True)
            async with AsyncSession(bind=conn, expire_on_commit=False) as session, session.begin():
                if conn.dialect.name != "sqlite":
                    await session.execute(text("SET LOCAL TimeZone = 'UTC'"))
                    await _share_schema(session, restoring=False)
                    await _pin(session, restoring=False)
                manifest = await _export_company(session, company_id, partial, provenance=provenance)
        # The snapshot does not hold the company, so it can be reset meanwhile. The file is
        # published only while the company is held: a reset that already committed leaves
        # nothing behind, and a later one deletes the published file with the company.
        async with AsyncSession(bind=celerp.db.engine) as session, session.begin():
            if not await hold_company(session, company_id):
                raise BackupError(404, t("error.company_unavailable"))
            partial.replace(out)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
    return manifest


async def _committed_shape(plan: _Plan) -> str | None:
    """The first table ``plan`` carries whose columns or keys, as now committed, differ
    from those ``plan`` was made from, as the catalog names it, or None. Read through a
    connection of its own: the backup's transaction reads the catalog as it was when the
    transaction began."""
    async with AsyncSession(bind=celerp.db.engine) as session, session.begin():
        await _pin(session, restoring=False)
        name = db_catalog.changed_schema(plan.schema, await db_catalog.read(session), plan.order)
        return name and await db_catalog.label(session, name)


async def _unchanged(session: AsyncSession, plan: _Plan, lock) -> None:
    """Lock the tables ``plan`` carries with ``lock`` (``db_catalog.hold`` or
    ``db_catalog.fence``), then refuse the backup when any of them was replaced,
    reshaped, or given other columns or keys since ``plan`` was made."""
    changed = await lock(session, plan.order) or await _committed_shape(plan)
    if changed:
        raise BackupError(409, t(RESHAPED, table=changed))


def _row_expr(plan: _Plan, name: str) -> str:
    """The JSON a backup carries for each row of table ``name``."""
    table = plan.schema[name]
    expr = _without([c for c, col in table.columns.items() if col.generated])
    if name == "ledger":
        expr = f"({expr} || {_ACTOR_LABEL})"
    for cols in plan.outside_fks(name):
        expr = f"({expr} || jsonb_build_object({', '.join(f'{_literal(c)}, NULL' for c in cols)}))"
    return expr


async def _export_company(session: AsyncSession, company_id, partial: Path, *, provenance: dict | None) -> dict:
    """Write the backup to ``partial``; the caller publishes it or deletes it."""
    company = await session.get(Company, company_id)
    if company is None:
        raise BackupError(404, t("error.company_unavailable"))
    modules = installed_modules()
    plan = await _classify(session, modules, strict=True)
    await _unchanged(session, plan, db_catalog.hold)
    try:
        async def holds_rows(name: str) -> bool:
            return bool(await session.scalar(text(
                f"SELECT 1 FROM {db_catalog.ident(name)} t WHERE t.company_id = "
                f"CAST(CAST(:c AS text) AS {db_catalog.ident(plan.schema[name].columns['company_id'].udt)}) LIMIT 1"),
                {"c": str(company_id)}))

        for name, error in sorted(plan.blocked.items()):
            if await holds_rows(name):
                raise error
        tables = [name for name in plan.order if name not in plan.owners or await holds_rows(name)]
        settings = _kept_settings(company.settings)
        found = _Files(company_id)
        found.collect(settings)
        # A module enabled in settings but not installed here is not something this company's
        # data depends on, so it is not a requirement of the backup.
        enabled = {name for name in company_modules(settings) if name in modules.manifests}
        owners = {plan.owners[t] for t in tables if t in plan.owners}
        for owner in sorted(owners):
            if modules.version(owner) is None:
                raise BackupError(409, t("company_backup.err_module_no_version", owner=owner))
        manifest: dict = {
            "format": FORMAT, "format_version": FORMAT_VERSION, "celerp_version": running_version(),
            "projection_semantics": PROJECTION_SEMANTICS,
            "backup_id": str(uuid.uuid4()),
            "created_at": datetime.now(timezone.utc).isoformat(),
            "company": {"id": str(company.id), "lineage_id": lineage_of(company), "name": company.name,
                        "settings": settings},
            **({"provenance": provenance} if provenance else {}),
            "modules": {"enabled": sorted(enabled),
                        "versions": {name: modules.version(name) for name in sorted(enabled | owners)
                                     if modules.version(name) is not None}},
            "tables": {}, "attachments": [],
        }
        partial.parent.mkdir(parents=True, exist_ok=True)
        partial.unlink(missing_ok=True)
        with private_file(partial) as raw, zipfile.ZipFile(raw, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for name in tables:
                table = plan.schema[name]
                digest, rows = hashlib.sha256(), 0
                with zf.open(f"tables/{name}.jsonl", "w", force_zip64=True) as fh:
                    async for batch in _batches(session, table, company_id, _row_expr(plan, name)):
                        for line in batch:
                            body = line.encode()
                            if len(body) > MAX_ROW_BYTES or _row_too_large(body):
                                logger.warning("Company backup refused: a row of %s is too large", name)
                                raise BackupError(409, t(ROW_TOO_LARGE_TO_BACK_UP))
                            row = json.loads(line)
                            found.collect(row, _record_name(name, row))
                            body += b"\n"
                            digest.update(body)
                            fh.write(body)
                        rows += len(batch)
                manifest["tables"][name] = {"columns": table.insertable, "rows": rows, "sha256": digest.hexdigest()}
            names: set[str] = set()
            cloud_down = False
            for url in sorted(found.found):
                backup_name, in_cloud = found.backup_name(url, names), url.startswith("http")
                body = None
                if backup_name is not None and not (in_cloud and cloud_down):
                    try:
                        body = await attachments.read_company_file(company_id, url,
                                                                  _member_limit(f"attachments/{backup_name}"))
                    except Exception as exc:
                        logger.warning("Reading an attachment for a company backup failed", exc_info=True)
                        # Storage that gave no answer is not asked again for every other file.
                        cloud_down = in_cloud and not hasattr(exc, "response")
                if body is None:
                    manifest.setdefault("missing_attachments", []).append(found.missing(url))
                    continue
                names.add(backup_name)
                zf.writestr(f"attachments/{backup_name}", body)
                manifest["attachments"].append({"url": url, "name": backup_name, "size": len(body),
                                                "sha256": hashlib.sha256(body).hexdigest()})
            body = json.dumps(manifest, indent=1).encode()
            if len(body) > MAX_MANIFEST_BYTES:
                raise BackupError(409, t(TOO_LARGE_TO_BACK_UP))
            zf.writestr("manifest.json", body)
        await _unchanged(session, plan, db_catalog.fence)
        # The same limits a restore applies, so no backup is made that restore would refuse.
        if not _within_limits(partial):
            raise BackupError(409, t(TOO_LARGE_TO_BACK_UP))
    except BaseException as exc:
        # A table whose columns changed meanwhile can fail to read, e.g. once a type it
        # uses is renamed; that is answered as the change it is.
        if isinstance(exc, DBAPIError) and (changed := await _committed_shape(plan)):
            raise BackupError(409, t(RESHAPED, table=changed)) from None
        raise
    return manifest


# ── Reading a backup file ────────────────────────────────────────────────────

@dataclass(frozen=True)
class BackupFile:
    """A backup file whose manifest and every member have been checked, with the SHA-256
    of the whole file."""
    path: Path
    manifest: dict
    sha256: str
    # The kinds of event the copy's ledger records: they name the modules its data belongs to.
    event_types: frozenset[str] = frozenset()
    # The attached files it refers to but does not hold whole, as _Files.missing gives them.
    missing_files: tuple[dict, ...] = ()

    def summary(self) -> dict:
        m = self.manifest
        row_counts = {t: meta["rows"] for t, meta in m["tables"].items()}
        return {
            "backup_id": m["backup_id"], "company_name": m["company"]["name"], "created_at": m["created_at"],
            "records": sum(row_counts.values()), "tables": row_counts, "attachments": len(m["attachments"]),
            "provenance": m.get("provenance"), "missing_files": list(self.missing_files),
        }


def _looks_like_system_backup(path: Path) -> bool:
    """A whole-installation backup is a gzip-compressed tar archive."""
    with open(path, "rb") as f:
        return f.read(2) == b"\x1f\x8b"


def _is_uuid(value) -> bool:
    return isinstance(value, str) and _UUID.fullmatch(value) is not None


def _is_count(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _check_manifest(m) -> None:
    """Every manifest field a restore reads, of the type the export writes."""
    if not isinstance(m, dict) or m.get("format") != FORMAT:
        raise BackupError(422, t(NOT_A_BACKUP))
    version = m.get("format_version")
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        raise BackupError(422, t(DAMAGED))
    if version > FORMAT_VERSION:
        raise BackupError(422, t(NEWER))
    # A newer Celerp's records may mean something this copy cannot read, even when
    # every table and column exists here. Backups made before the version was
    # recorded come from an older Celerp.
    if "celerp_version" in m:
        try:
            newer = is_newer_than_running(m["celerp_version"])
        except (InvalidVersion, TypeError):
            raise BackupError(422, t(DAMAGED))
        if newer:
            raise BackupError(422, t(NEWER))
    # The projection rules the backup's records were built by; backups made before they
    # were recorded were built by older rules.
    rules = m.get("projection_semantics", 0)
    if not isinstance(rules, int) or isinstance(rules, bool) or rules < 0:
        raise BackupError(422, t(DAMAGED))
    if rules > PROJECTION_SEMANTICS:
        raise BackupError(422, t(NEWER))
    company, modules, tables, files = m.get("company"), m.get("modules"), m.get("tables"), m.get("attachments")
    ok = (_is_uuid(m.get("backup_id")) and isinstance(m.get("created_at"), str)
          and isinstance(company, dict) and _is_uuid(company.get("id"))
          and ("lineage_id" not in company or _is_uuid(company["lineage_id"]))
          and isinstance(company.get("name"), str) and company["name"].strip()
          and len(company["name"]) <= COMPANY_NAME_MAX and isinstance(company.get("settings"), dict)
          and isinstance(m.get("provenance", {}), dict)
          and isinstance(modules, dict) and isinstance(modules.get("enabled"), list)
          and all(isinstance(n, str) for n in modules["enabled"])
          and isinstance(modules.get("versions"), dict)
          and all(isinstance(v, str) for v in modules["versions"].values())
          and isinstance(tables, dict) and isinstance(files, list) and not _has_nul(m))
    if ok:
        for name, meta in tables.items():
            ok = ok and (TABLE_NAME.fullmatch(name) is not None and isinstance(meta, dict)
                         and isinstance(meta.get("columns"), list)
                         and all(isinstance(c, str) for c in meta["columns"])
                         and len(set(meta["columns"])) == len(meta["columns"])
                         and _is_count(meta.get("rows")) and isinstance(meta.get("sha256"), str))
        names = [f.get("name") if isinstance(f, dict) else None for f in files]
        ok = ok and len(set(names)) == len(names) and all(
            isinstance(f, dict) and isinstance(f.get("url"), str) and isinstance(f.get("name"), str)
            and attachments.is_plain_name(f["name"]) and _is_count(f.get("size"))
            and isinstance(f.get("sha256"), str)
            and attachments.company_file_name(company["id"], f["url"]) is not None for f in files)
    if not ok:
        raise BackupError(422, t(DAMAGED))


def _member_limit(name: str) -> int:
    """Uncompressed size a member may have: members read whole into memory are held to
    their own smaller limits."""
    if name == "manifest.json":
        return min(MAX_MEMBER_BYTES, MAX_MANIFEST_BYTES)
    if name.startswith("attachments/"):
        return min(MAX_MEMBER_BYTES, attachments.MAX_FILE_BYTES)
    return MAX_MEMBER_BYTES


class _Budget:
    """Uncompressed bytes read so far, against the per-member and total limits."""

    def __init__(self) -> None:
        self.total = 0

    def chunks(self, zf: zipfile.ZipFile, name: str):
        size, limit = 0, _member_limit(name)
        with open_zip_member(zf, name) as fh:
            while chunk := fh.read(_CHUNK):
                size += len(chunk)
                self.total += len(chunk)
                if size > limit or self.total > MAX_TOTAL_BYTES:
                    raise BackupError(422, t(TOO_LARGE))
                yield chunk


def _check_member(budget: _Budget, zf: zipfile.ZipFile, name: str, sha256: str, *,
                  rows: int | None = None, size: int | None = None) -> bool:
    """Whether a member reads back as the manifest lists it."""
    digest, length, lines, pending, row = hashlib.sha256(), 0, 0, False, 0
    for chunk in budget.chunks(zf, name):
        digest.update(chunk)
        length += len(chunk)
        if rows is not None:
            parts = chunk.split(b"\n")
            for i, part in enumerate(parts):
                pending = pending or bool(part.strip())
                row += len(part)
                if row > MAX_ROW_BYTES:
                    raise BackupError(422, t(TOO_LARGE))
                if i < len(parts) - 1:
                    lines += pending
                    pending, row = False, 0
    lines += pending
    return digest.hexdigest() == sha256 and (rows is None or lines == rows) and (size is None or length == size)


def _usable_file(budget: _Budget, zf: zipfile.ZipFile, f: dict) -> bool:
    """Whether a restore can store this attachment: of a type Celerp stores, in the copy,
    and whole."""
    name = f"attachments/{f['name']}"
    if attachments.stored_file_type(f["name"]) is None or name not in zf.NameToInfo:
        return False
    try:
        return _check_member(budget, zf, name, f["sha256"], size=f["size"])
    except (zlib.error, EOFError, *ZIP_ERRORS):
        return False


def _read_member(zf: zipfile.ZipFile, name: str) -> bytes:
    """A member read whole, within its limit."""
    return b"".join(_Budget().chunks(zf, name))


def _within_limits(path: Path) -> bool:
    """Whether a backup file fits every size limit a restore applies: the upload size,
    the member count, each member's uncompressed size and the total. Shared by export
    and read_backup so the two cannot disagree."""
    if path.stat().st_size > MAX_UPLOAD_BYTES:
        return False
    with zipfile.ZipFile(path) as zf:
        infos = zf.infolist()
    return (len(infos) <= MAX_MEMBERS and all(i.file_size <= _member_limit(i.filename) for i in infos)
            and sum(i.file_size for i in infos) <= MAX_TOTAL_BYTES)


def _starts_like_zip(path: Path) -> bool:
    with open(path, "rb") as f:
        return f.read(4) == b"PK\x03\x04"


def read_backup(path: Path) -> BackupFile:
    """Check a backup file: its format, its size against the limits, and every member
    against its hash. A zip cut short or broken is told apart from a file that never was
    one, and from one whose contents changed. An attached file that cannot be used is left
    out of the manifest and listed; anything else wrong refuses the backup."""
    if not zipfile.is_zipfile(path):
        if _starts_like_zip(path):
            raise BackupError(422, t(INCOMPLETE))
        raise BackupError(422, t(SYSTEM_BACKUP if _looks_like_system_backup(path) else NOT_A_BACKUP))
    with open(path, "rb") as raw:
        if not zip_directory_fits(raw):
            raise BackupError(422, t(TOO_LARGE))
    try:
        with zipfile.ZipFile(path) as zf:
            infos = zf.infolist()
            if not _within_limits(path):
                raise BackupError(422, t(TOO_LARGE))
            names = [i.filename for i in infos]
            if len(set(names)) != len(names):
                raise BackupError(422, t(DAMAGED))
            if "manifest.json" not in names:
                raise BackupError(422, t(NOT_A_BACKUP))
            budget = _Budget()
            try:
                manifest = json.loads(b"".join(budget.chunks(zf, "manifest.json")))
            except ValueError:
                raise BackupError(422, t(NOT_A_BACKUP)) from None
            _check_manifest(manifest)
            required = {"manifest.json", *(f"tables/{t}.jsonl" for t in manifest["tables"])}
            listed = manifest["attachments"]
            if not required <= set(names) <= required | {f"attachments/{f['name']}" for f in listed}:
                raise BackupError(422, t(DAMAGED))
            for table, meta in manifest["tables"].items():
                if not _check_member(budget, zf, f"tables/{table}.jsonl", meta["sha256"], rows=meta["rows"]):
                    raise BackupError(422, t(DAMAGED))
            manifest["attachments"] = [f for f in listed if _usable_file(budget, zf, f)]
            event_types, found = _contents(zf, manifest)
            for f in listed:
                found.found.setdefault(f["url"], f["name"])
            usable = {f["url"] for f in manifest["attachments"]}
            missing_files = tuple(found.missing(url) for url in sorted(found.found) if url not in usable)
            _upgrade_columns(manifest)
    except (zlib.error, EOFError):
        raise BackupError(422, t(INCOMPLETE)) from None
    except (zipfile.LargeZipFile, KeyError, *ZIP_ERRORS):
        raise BackupError(422, t(DAMAGED)) from None
    whole = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(_CHUNK):
            whole.update(chunk)
    return BackupFile(path=path, manifest=manifest, sha256=whole.hexdigest(), event_types=event_types,
                      missing_files=missing_files)


def _contents(zf: zipfile.ZipFile, manifest: dict) -> tuple[frozenset[str], _Files]:
    """The kinds of event the backup's ledger records, and the files its values refer to."""
    types: set[str] = set()
    found = _Files(manifest["company"]["id"])
    found.collect(manifest["company"]["settings"])
    for table in manifest["tables"]:
        for line in _lines(zf, f"tables/{table}.jsonl"):
            try:
                row = _parse_row(line)
            except ValueError:
                raise BackupError(422, t(DAMAGED)) from None
            if not isinstance(row, dict) or (
                    table in OBJECT_COLUMNS and not isinstance(row.get(OBJECT_COLUMNS[table]), dict)):
                raise BackupError(422, t(DAMAGED))
            if table == "ledger":
                types.add(str(row.get("event_type")))
            found.collect(row, _record_name(table, row))
    return frozenset(types), found


# ── Checking a backup against this installation ──────────────────────────────

@dataclass
class _Checked:
    plan: _Plan
    order: list[str]
    ids: set[str]
    digests: dict[str, int]


def _saved_settings(name: str, settings: dict) -> bool:
    """Whether the company settings hold something under the module's own name."""
    own = tuple(n.replace("-", "_") for n in (name, module_prefix(name)))
    return any(value not in (None, "", [], {}) and key.replace("-", "_").startswith(own)
               for key, value in settings.items())


def _holding_modules(backup: BackupFile) -> set[str]:
    """Every module the backup holds something of: rows of its tables, events its handlers
    own, or what it saved in the company settings, and the modules those depend on. Rows of
    a table no module here owns may belong to any module that is not installed, so each of
    those counts."""
    m = backup.manifest
    enabled, installed = set(m["modules"]["enabled"]), installed_modules()
    holding = (set(m["modules"]["versions"]) - enabled) | modules_holding_events(set(backup.event_types))
    holding |= {name for name in enabled if _saved_settings(name, m["company"]["settings"])}
    for table in (name for name, meta in m["tables"].items() if meta["rows"]):
        if table in PORTABLE_TABLES:
            holding |= {PORTABLE_TABLES[table]} - {None}
        elif owner := _owner(table, installed.prefixes):
            holding.add(owner)
        else:
            holding |= enabled - set(installed.manifests)
    waiting = list(holding)
    while waiting:  # a module that is kept needs the modules it depends on
        needs = set(installed.manifests.get(waiting.pop(), {}).get("depends_on") or ()) & enabled - holding
        holding |= needs
        waiting += needs
    return holding


def requirement_plan(backup: BackupFile) -> requirements.RequirementPlan:
    """Every module the backup needs, with what stands between it and running here at a
    version that will do. One that was on but holds nothing is kept on where it can run
    here, at any version, and is otherwise left off. A backup whose ledger records events
    core does not apply and no module installed here owns is refused: which module they need
    cannot be known, and restoring without it would leave those records unread."""
    if unknown := unidentified_events(set(backup.event_types)):
        raise BackupError(422, t(UNIDENTIFIED_EVENTS, events=", ".join(unknown)))
    modules, holding = backup.manifest["modules"], _holding_modules(backup)
    plan = requirements.plan_requirements({name: modules["versions"].get(name) if name in holding else None
                                           for name in holding | set(modules["enabled"])})
    left_off = tuple(r for r in plan.blocked if r.name not in holding)
    return requirements.RequirementPlan(tuple(r for r in plan.requirements if r not in left_off), left_off)


def _lines(zf: zipfile.ZipFile, name: str):
    with open_zip_member(zf, name) as fh:
        while line := fh.readline(MAX_ROW_BYTES + 1):
            if len(line) > MAX_ROW_BYTES and not line.endswith(b"\n"):
                raise BackupError(422, t(TOO_LARGE))
            if line.strip():
                yield line


# ── Rows of an older shape ───────────────────────────────────────────────────

@dataclass(frozen=True)
class _Upgrade:
    """A table whose backup still holds ``retired``: its rows move to the shape the
    schema upgrade gave the table, with ``added`` columns, through ``rows`` (called with a
    reader of any table's stored rows)."""
    retired: str
    added: tuple[str, ...]
    rows: object


def _plain(value):
    """A stored number by its text, so a fingerprint reads it as the database held it."""
    return value[1:-1] if isinstance(value, str) and len(value) > 1 and value[0] == value[-1] == "\x00" else value


def _bank_lines(read):
    """Each line on its statement's bank, with the fingerprint, status, entry list and
    suggestion the schema upgrade gives it. A line whose statement is missing is damage."""
    statements = {s.get("id"): (s.get("bank_account_id"), s.get("statement_date"))
                  for s in read("reconciliation_sessions")}
    keys = []
    for r in read("bank_statement_lines"):
        if r.get("reconciliation_id") not in statements:
            raise BackupError(422, t(DAMAGED))
        bank, date = statements[r["reconciliation_id"]]
        line = {"bank_account_id": bank, **{k: _plain(r.get(k)) for k in line_upgrade.BASE}}
        # The first read keeps a line's order and a digest of what it shares with identical
        # lines, not its text; the second read makes its fingerprint.
        keys.append({"id": r.get("id"), "bank_account_id": bank, "statement_date": date, "created_at": r.get("created_at"),
                     "line_date": line["line_date"], "amount": line["amount"],
                     "same": fingerprint(list(line_upgrade.ident(line)))})
    keys.sort(key=line_upgrade.order)
    place = {k["id"]: n for k, n in line_upgrade.places(keys, ident_of=lambda k: k["same"])}
    del keys
    for r in read("bank_statement_lines"):
        moved = line_upgrade.migrated_line(r)
        row = {k: v for k, v in r.items() if k != "matched_je_id"}
        line = {k: _plain(r.get(k)) for k in line_upgrade.BASE}
        yield {**row, "bank_account_id": statements[r["reconciliation_id"]][0],
               "fingerprint": line_upgrade.fingerprint_of(line, place[r.get("id")]), **moved}


def _drop(table: str, column: str) -> _Upgrade:
    def rows(read):
        for row in read(table):
            yield {k: v for k, v in row.items() if k != column}
    return _Upgrade(column, (), rows)


ROW_UPGRADES = {
    "bank_statement_lines": _Upgrade("matched_je_id", ("bank_account_id", "fingerprint", "matched_je_ids", "suggestion"),
                                     _bank_lines),
    "reconciliation_sessions": _drop("reconciliation_sessions", "auto_matched_count"),
    "reconciliation_rules": _drop("reconciliation_rules", "default_tax"),
}


def _upgrade_columns(manifest: dict) -> None:
    """Give each table a backup holds in an older shape the columns its rows are upgraded
    to (_table_lines); the stored list stays in ``stored_columns``."""
    for name, up in ROW_UPGRADES.items():
        meta = manifest["tables"].get(name)
        if meta is not None and up.retired in meta["columns"]:
            meta["stored_columns"] = meta["columns"]
            meta["columns"] = [c for c in meta["columns"] if c != up.retired] + [
                c for c in up.added if c not in meta["columns"]]


def _stored_rows(zf: zipfile.ZipFile, manifest: dict, name: str):
    meta = manifest["tables"].get(name)
    if meta is None:
        raise BackupError(422, t(DAMAGED))
    stored = set(meta.get("stored_columns", meta["columns"]))
    for line in _lines(zf, f"tables/{name}.jsonl"):
        if _RAW_NUL.search(line):
            raise BackupError(422, t(DAMAGED))
        row = _parse_row(line)
        if not isinstance(row, dict) or set(row) != stored:
            raise BackupError(422, t(DAMAGED))
        yield row


def _table_lines(zf: zipfile.ZipFile, manifest: dict, name: str):
    """The backup's rows of ``name`` as JSON lines in the shape its manifest columns name."""
    if "stored_columns" not in manifest["tables"][name]:
        yield from _lines(zf, f"tables/{name}.jsonl")
        return
    for row in ROW_UPGRADES[name].rows(lambda table: _stored_rows(zf, manifest, table)):
        yield _NUMBER.sub(r"\1", dump_json(row)).encode() + b"\n"


def _older(m: dict) -> bool:
    """Whether the backup was written in a format this Celerp no longer writes, so it may
    hold what this Celerp has since stopped backing up."""
    return m["format_version"] < FORMAT_VERSION


def _scan_rows(backup: BackupFile, order: list[str], plan: _Plan) -> tuple[set[str], dict[str, int], set[str]]:
    """Check every row before anything is written: its shape, its keys, and that every
    reference points at the backup's own company, at a row the backup carries, or nowhere.
    Returns the ids to replace, each table's row digest, and every other id-shaped value
    the backup holds, in its rows or its company settings."""
    m = backup.manifest
    source = m["company"]["id"]
    carried = set(order)
    unreadable = t(OLDER) if _older(m) else t(DAMAGED)
    ids: set[str] = set()
    seen: set[str] = set()
    _uuids(m["company"]["settings"], seen)
    digests: dict[str, int] = {}
    refs: dict[tuple[str, tuple[str, ...]], set[tuple]] = {}
    keys: dict[tuple[str, tuple[str, ...]], set[tuple]] = {}
    wanted = {(fk.target, fk.tcols) for t in order for fk in plan.schema[t].fks
              if fk.target in carried and set(fk.cols) <= set(m["tables"][t]["columns"])}
    with zipfile.ZipFile(backup.path) as zf:
        for name in order:
            table, columns = plan.schema[name], m["tables"][name]["columns"]
            present = set(columns)
            fks = [fk[:3] for fk in table.fks if set(fk.cols) <= present]
            own_keys = [(tcols, keys.setdefault((name, tcols), set())) for target, tcols in wanted if target == name]
            if any(not set(tcols) <= present for tcols, _ in own_keys):
                raise BackupError(422, t(DAMAGED))
            single = table.pk[0] if len(table.pk) == 1 and not table.columns[table.pk[0]].generated else None
            total = 0
            for line in _table_lines(zf, m, name):
                if _RAW_NUL.search(line):
                    raise BackupError(422, t(DAMAGED))
                row = _parse_row(line)
                if not isinstance(row, dict) or set(row) != present or row.get("company_id") != source:
                    raise BackupError(422, t(DAMAGED))
                if name in OBJECT_COLUMNS and not isinstance(row.get(OBJECT_COLUMNS[name]), dict):
                    raise BackupError(422, t(DAMAGED))
                if single is not None and single in present:
                    value = row[single]
                    if table.columns[single].udt == "uuid" and not _is_uuid(value):
                        raise BackupError(422, t(DAMAGED))
                    if _is_uuid(value):
                        ids.add(value)
                _uuids(row, seen)
                for tcols, bucket in own_keys:
                    bucket.add(tuple(row[c] for c in tcols))
                for cols, target, tcols in fks:
                    values = tuple(row[c] for c in cols)
                    if any(v is None for v in values):
                        continue
                    if target == "companies":
                        if values != (source,):
                            raise BackupError(422, t(DAMAGED))
                    elif target in carried:
                        refs.setdefault((target, tcols), set()).add(values)
                    else:
                        raise BackupError(422, unreadable)
                total += _row_digest(row)
            digests[name] = total % (1 << 256)
    for key, values in refs.items():
        if not values <= keys.get(key, set()):
            raise BackupError(422, t(DAMAGED))
    return ids, digests, seen - ids - {source}


async def _check_foreign(session: AsyncSession, plan: _Plan, source: str, lineage: str, values: set[str]) -> None:
    """Refuse a backup holding the id of another company here, or of a record another
    company owns. Ids in tables that stay with the installation, of the source company or
    of a company of the same lineage (a copy coming back to where it was first made), name
    nothing the restored company can reach, so they are left as they are."""
    if not values:
        return
    wanted = sorted(values)
    if await session.scalar(text("SELECT 1 FROM companies WHERE id = ANY(CAST(:v AS uuid[])) "
                                 "AND id <> CAST(:s AS uuid) LIMIT 1"), {"v": wanted, "s": source}):
        raise BackupError(422, t(FOREIGN))
    for name, table in plan.schema.items():
        if len(table.pk) != 1 or "company_id" not in table.columns:
            continue
        key = table.columns[table.pk[0]].udt
        if key not in _KEY_TYPES:
            continue
        owners = (await session.execute(text(
            f"SELECT DISTINCT CAST(company_id AS text) FROM {db_catalog.ident(name)} "
            f"WHERE {db_catalog.ident(table.pk[0])} = ANY(CAST(:v AS {key}[])) "
            f"AND CAST(company_id AS text) IS DISTINCT FROM :s"), {"v": wanted, "s": source})).scalars().all()
        if owners and (name not in EXCLUDED_TABLES or not await _of_lineage(session, owners, lineage)):
            raise BackupError(422, t(FOREIGN))


async def check_backup(session: AsyncSession, backup: BackupFile) -> _Checked:
    """Refuse a backup this installation cannot restore exactly: a module that is not
    ready, a table or column it does not have, a table it holds in a form a backup cannot
    carry, or rows that do not hold together. The session's transaction is held to
    Celerp's own tables and every row of them (``db_catalog.pin``) from here on."""
    await _share_schema(session, restoring=True)
    modules = requirement_plan(backup)
    if not modules.ready:
        raise ModulesRequired(modules)
    await _pin(session, restoring=True)
    plan = await _classify(session, installed_modules(), strict=False)
    # An empty table of a module that never ran here carries nothing, so it is not restored.
    tables = {name: meta for name, meta in backup.manifest["tables"].items()
              if name in plan.schema or meta["rows"] or not PORTABLE_TABLES.get(name)}
    for name, meta in tables.items():
        if name not in plan.schema or not set(meta["columns"]) <= set(plan.schema[name].insertable):
            raise BackupError(422, t(NEWER))
        if name in plan.refused:
            raise _unsupported(await db_catalog.label(session, name), plan.owners.get(name), restoring=True)
        if name not in plan.order:
            raise BackupError(422, t(OLDER) if _older(backup.manifest) else t(NEWER))
    order = [t for t in plan.order if t in tables]
    ids, digests, others = await asyncio.to_thread(_scan_rows, backup, order, plan)
    await _check_foreign(session, plan, backup.manifest["company"]["id"], _copy_lineage(backup.manifest["company"]),
                         others)
    return _Checked(plan=plan, order=order, ids=ids, digests=digests)


# ── Restoring ────────────────────────────────────────────────────────────────

CREATED = "created"
OPENED_EXISTING = "opened_existing"
TEAM_ADDED = "opened_existing_team_added"
REACTIVATED = "reactivated"
REPLACED = "replaced"


@dataclass(frozen=True)
class RestoreResult:
    company_id: str
    company_name: str
    outcome: str
    backup_created_at: str
    user_id: str
    team_members: int
    # Whose role permissions a newly created company's team works under: "source" or "destination".
    role_permissions: str | None = None


# The restore's advisory locks, each named for what it holds: a claim of a backup, or of
# the company a backup was made from, ranks before any company lock (_claim, _lock); an
# owner's company names and a new company's landing files are narrower, taken after it.
CLAIM = "restore-claim:"


def _advisory(function: str):
    return text(f"SELECT {function}(hashtextextended(:k, 0))")


def _landing_key(company_id) -> str:
    return f"restore-landing:{company_id}"


async def _land(session: AsyncSession, company_id) -> None:
    """Mark the new company's attachment files as landing, held by this transaction: the
    mark outlives a crash, and the lock ends with the transaction, whether it commits,
    rolls back or its connection is lost. The id was just drawn and reconciling only tries
    its key, so the key is free; it is tried, never waited on, while this restore holds
    its other locks."""
    if not await session.scalar(_advisory("pg_try_advisory_xact_lock"), {"k": _landing_key(company_id)}):
        raise RuntimeError("A new company's landing mark is already held.")
    await asyncio.to_thread(attachments.mark_landing, str(company_id))


async def reconcile_landings() -> None:
    """Remove the attachment files of every company restore that stopped before it committed,
    then its landing mark. A restore still in progress is left alone."""
    for name in await asyncio.to_thread(attachments.landing_companies):
        try:
            company_id = uuid.UUID(name)
        except ValueError:
            continue
        async with AsyncSession(bind=celerp.db.engine) as session:
            if not await session.scalar(_advisory("pg_try_advisory_xact_lock"), {"k": _landing_key(company_id)}):
                continue
            try:
                if await session.get(Company, company_id) is None:
                    await attachments.delete_company_files(name)
                await asyncio.to_thread(attachments.clear_landing, name)
            except Exception:
                logger.warning("Removing the files of an unfinished company restore failed", exc_info=True)
            await session.rollback()


async def _wait_for(session: AsyncSession, lock) -> None:
    """Take ``lock(session)``, waiting as long as its holder runs."""
    await session.execute(text("SET LOCAL lock_timeout = 0"))
    await session.execute(text("SET LOCAL statement_timeout = 0"))
    await lock(session)
    await session.execute(text("SET LOCAL lock_timeout TO DEFAULT"))
    await session.execute(text("SET LOCAL statement_timeout TO DEFAULT"))


async def _lock(session: AsyncSession, backup_id: str) -> None:
    """Wait for any other restore or reactivation of this backup to finish."""
    await _wait_for(session, lambda s: s.execute(_advisory("pg_advisory_xact_lock"), {"k": CLAIM + backup_id}))


async def _claim(session: AsyncSession, backup_id: str, source: str) -> None:
    """Claim this backup and the company it was made from for this transaction's restore,
    refusing at once while another restore of either runs: two of them would create the
    same company twice, or one under the same web address the other is creating."""
    for key, refusal_key in ((backup_id, RESTORE_RUNNING), (f"source:{source}", OTHER_RESTORE_RUNNING)):
        if not await session.scalar(_advisory("pg_try_advisory_xact_lock"), {"k": CLAIM + key}):
            raise BackupError(409, t(refusal_key), TRY_AGAIN)


async def _is_member(session: AsyncSession, user_id, company_id) -> bool:
    return await session.scalar(select(UserCompany.id).where(
        UserCompany.user_id == user_id, UserCompany.company_id == company_id,
        UserCompany.is_active.is_(True)).limit(1)) is not None


def _restored_as(backup_id: str):
    """Companies this backup was restored as, active or deactivated, active first."""
    return (select(Company)
            .where(text("companies.settings -> 'restored_backup' ->> 'backup_id' = :b").bindparams(b=backup_id))
            .order_by(Company.is_active.desc(), Company.created_at, Company.id).limit(1))


def _same_file(backup: BackupFile, restored: Company | None) -> None:
    """Refuse a file that claims to be a backup already restored here but holds different
    bytes. A company restored before its file's hash was kept is not compared."""
    kept = ((restored.settings or {}).get("restored_backup") or {}).get("sha256") if restored is not None else None
    if kept is not None and kept != backup.sha256:
        raise BackupError(409, t(CHANGED_COPY))


async def _signed_in_owner(session: AsyncSession, owner_account: dict, caller: str | None) -> User:
    """The user ``owner_account`` signs in as, checked as sign-in checks it: a wrong password
    or unknown email is refused (401) in sign-in's words and counted against the same
    slowdown, and the upload stays usable for another try."""
    user = await session.scalar(select(User).where(User.email == owner_account["email"]).limit(1))
    if not password_attempts.check(owner_account["email"], owner_account["password"], user and user.auth_hash, caller):
        raise HTTPException(status_code=401, detail=t("auth.invalid_credentials"))
    return user


async def _bootstrap_existing(session: AsyncSession, backup: BackupFile,
                              owner_account: dict, caller: str | None) -> tuple[Company, User] | None:
    """The company a bootstrap restore of this backup already created, with its owner, when
    the same account repeats it. A wrong password is refused as sign-in refuses it; another
    account, or a deactivated company, gets the installation's already-set-up refusal."""
    company = await session.scalar(_restored_as(backup.manifest["backup_id"]))
    if company is None:
        return None
    user = await _signed_in_owner(session, owner_account, caller)
    if not company.is_active or not await _is_member(session, user.id, company.id):
        raise BackupError(409, t(ALREADY_SET_UP))
    _same_file(backup, company)
    return company, user


CREATE = "create"
RETURN_EXISTING = "return_existing"
ADD_TEAM = "return_existing_and_add_team"
OFFER_REACTIVATE = "offer_reactivate"
REFUSE = "refuse"


@dataclass(frozen=True)
class RestorePlan:
    """What restoring a backup does for one caller: the action, the company it lands in
    (named only to a caller entitled to it; for a new company, the name it gets unless the
    owner chooses another), the team members it gives access and whose role permissions
    they work under, with the source's role permissions carried, and the modules it needs.
    ``fingerprint`` identifies these facts, so a restore can tell whether the preview it
    confirms still holds; ``confirmed`` identifies all of them but the modules, so an
    owner who turned the modules on to open the backup can be held to the rest."""
    action: str
    destination_id: str | None
    destination_name: str | None
    team_to_add: tuple[tuple[str, str], ...]
    team_blocked: int
    role_permissions: str
    modules: requirements.RequirementPlan
    fingerprint: str
    confirmed: str = ""
    role_grants: dict | None = None
    # The caller's company of the same lineage a new company could replace instead.
    replace_id: str | None = None

    def public(self) -> dict:
        return {"action": self.action, "destination_id": self.destination_id,
                "destination_name": self.destination_name, "team_members": len(self.team_to_add),
                "team_blocked": self.team_blocked,
                "scope": {"included": list(INCLUDED), "excluded": list(EXCLUDED),
                          "role_permissions": self.role_permissions},
                "modules": self.modules.public(), "modules_ready": self.modules.ready,
                "modules_left_off": [{"name": r.name, "label": r.label} for r in self.modules.left_off],
                "plan_fingerprint": self.fingerprint}


def _planned(backup: BackupFile, mode: str, action: str, destination: Company | None = None, *,
             name: str | None = None, team: tuple[tuple[str, str], ...] = (), blocked: int = 0,
             carry: bool = False, grants: dict | None = None, replace: Company | None = None) -> RestorePlan:
    modules = requirement_plan(backup)
    facts = {"backup_id": backup.manifest["backup_id"], "file_sha256": backup.sha256, "mode": mode, "action": action,
             "destination_id": str(destination.id) if destination is not None else None,
             "name": destination.name if destination is not None else name,
             "team": [list(m) for m in team], "blocked": blocked,
             "policy": "source" if carry else "destination", "grants": grants if carry else None,
             "modules": modules.public(),
             "replace": [str(replace.id), replace.name] if replace is not None else None}
    def digest(of: dict) -> str:
        return hashlib.sha256(json.dumps(of, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return RestorePlan(action=action, destination_id=facts["destination_id"], destination_name=facts["name"],
                       team_to_add=team, team_blocked=blocked, role_permissions=facts["policy"], modules=modules,
                       fingerprint=digest(facts), confirmed=digest({**facts, "modules": None}),
                       role_grants=facts["grants"],
                       replace_id=str(replace.id) if replace is not None else None)


def _name_key(name: str) -> str:
    return name.strip().casefold()


async def _taken_names(session: AsyncSession, user_id) -> set[str]:
    """The names of the caller's active companies, as they are compared."""
    names = await session.scalars(
        select(Company.name).join(UserCompany, UserCompany.company_id == Company.id)
        .where(UserCompany.user_id == uuid.UUID(str(user_id)), UserCompany.is_active.is_(True),
               Company.is_active.is_(True)))
    return {_name_key(n) for n in names}


def _default_name(source_name: str, taken: set[str]) -> str:
    """The backup's company name when the caller has no company of that name, otherwise
    the first free of "<name> (Restored)", "<name> (Restored 2)", ..."""
    base = source_name.strip()
    n = 0
    name = base
    while _name_key(name) in taken:
        n += 1
        suffix = " (Restored)" if n == 1 else f" (Restored {n})"
        name = base[:COMPANY_NAME_MAX - len(suffix)].rstrip() + suffix
    return name


def plan_bootstrap_restore(backup: BackupFile) -> RestorePlan:
    """What restoring a backup on a fresh installation does: create its company, under its
    own name, with this installation's role permissions."""
    return _planned(backup, "bootstrap", CREATE, name=backup.manifest["company"]["name"].strip())


async def _missing_team(session: AsyncSession, source: str, user_id: uuid.UUID,
                        destination_id: uuid.UUID | None) -> tuple[tuple[str, str], ...]:
    """The source company's other active members, with their roles, who have no membership
    of the destination at all (an inactive one counts: removed access stays removed)."""
    rows = await session.execute(text(
        "SELECT CAST(s.user_id AS text), s.role FROM user_companies s "
        "WHERE s.company_id = CAST(:src AS uuid) AND s.is_active AND s.user_id <> :me "
        "AND NOT EXISTS (SELECT 1 FROM user_companies d WHERE d.user_id = s.user_id "
        "AND d.company_id = CAST(:dest AS uuid)) ORDER BY s.user_id"),
        {"src": source, "me": user_id, "dest": str(destination_id) if destination_id else None})
    return tuple((uid, role) for uid, role in rows.all())


def _same_lineage(mode: str, current_company_id, source: str) -> bool:
    """A Settings restore of a backup of the company the caller is working in."""
    return mode == "settings" and current_company_id is not None and str(current_company_id) == source


async def _replaceable(session: AsyncSession, backup: BackupFile, mode: str, user_id: uuid.UUID) -> Company | None:
    """The caller's active company this backup is a copy of: the company it was made from,
    else the newest of the same lineage. None for another company's copy."""
    if mode not in ("settings", "new_company"):
        return None
    source, lineage = backup.manifest["company"]["id"], _copy_lineage(backup.manifest["company"])
    mine = (await session.scalars(
        select(Company).join(UserCompany, UserCompany.company_id == Company.id)
        .where(UserCompany.user_id == user_id, UserCompany.is_active.is_(True), Company.is_active.is_(True),
               Company.is_migration_staged.is_(False))
        .order_by((Company.id != uuid.UUID(source)), Company.created_at.desc(), Company.id))).all()
    return next((c for c in mine if str(c.id) == source or lineage_of(c) == lineage), None)


async def _plan(session: AsyncSession, backup: BackupFile, mode: str, user_id, current_company_id, *,
                lock: bool) -> tuple[RestorePlan, Company | None]:
    """The plan and the destination company. With ``lock`` the source and destination
    companies (in id order) and the caller's membership of the
    destination are locked, so the plan, including the name it picks and the source team
    and role permissions it carries, holds until the transaction ends."""
    m = backup.manifest
    backup_id, source = m["backup_id"], m["company"]["id"]
    me = uuid.UUID(str(user_id))
    same_lineage = _same_lineage(mode, current_company_id, source)
    found = await session.scalar(_restored_as(backup_id))
    _same_file(backup, found)
    if lock:
        for cid in sorted({*([source] if same_lineage else []), *([str(found.id)] if found is not None else [])}):
            await lock_company(session, uuid.UUID(cid))
    if found is None:
        team = await _missing_team(session, source, me, None) if same_lineage else ()
        grants = await _source_grants(session, source) if same_lineage else None
        name = _default_name(m["company"]["name"], await _taken_names(session, me))
        replace = await _replaceable(session, backup, mode, me)
        return _planned(backup, mode, CREATE, name=name, team=team, carry=same_lineage, grants=grants,
                        replace=replace), None
    destination = await locked_company(session, found.id) if lock else found
    membership = select(UserCompany.role, UserCompany.is_active).where(
        UserCompany.user_id == me, UserCompany.company_id == destination.id)
    row = (await session.execute(membership.with_for_update(read=True) if lock else membership)).first()
    role = row.role if row is not None and row.is_active else None
    if not destination.is_active:
        if role == "owner":
            return _planned(backup, mode, OFFER_REACTIVATE, destination), destination
        return _planned(backup, mode, REFUSE), None
    if role is None:
        return _planned(backup, mode, REFUSE), None
    missing = await _missing_team(session, source, me, destination.id) if same_lineage else ()
    if not missing:
        return _planned(backup, mode, RETURN_EXISTING, destination), destination
    if role != "owner":
        return _planned(backup, mode, RETURN_EXISTING, destination, blocked=len(missing)), destination
    settings = destination.settings or {}
    carry = not (settings.get("restored_backup") or {}).get("team_policy_carried") and not settings.get("role_grants")
    grants = await _source_grants(session, source) if carry else None
    return _planned(backup, mode, ADD_TEAM, destination, team=missing, carry=carry, grants=grants), destination


async def plan_existing_restore(session: AsyncSession, backup: BackupFile, mode: str, user_id,
                                current_company_id) -> RestorePlan:
    """What restoring this backup would do for the caller, read without writing or locking.
    ``settings`` restores from the caller's current company; only a backup of that same
    company gives its team access."""
    return (await _plan(session, backup, mode, user_id, current_company_id, lock=False))[0]


async def _add_team(session: AsyncSession, company_id, team: tuple[tuple[str, str], ...]) -> int:
    """Give each (user id, role) access to the company unless they already have a membership
    of it, active or not, which is left as it is. Returns how many were added."""
    rows = await session.execute(text(
        "INSERT INTO user_companies (id, user_id, company_id, role, is_active) "
        "SELECT gen_random_uuid(), t.u, CAST(:c AS uuid), t.r, true "
        "FROM unnest(CAST(:u AS uuid[]), CAST(:r AS text[])) AS t(u, r) "
        "ON CONFLICT (user_id, company_id) DO NOTHING RETURNING id"),
        {"c": str(company_id), "u": [u for u, _ in team], "r": [r for _, r in team]})
    return len(rows.all())


async def _source_grants(session: AsyncSession, source: str):
    current = await session.get(Company, uuid.UUID(source), populate_existing=True)
    return ((current.settings or {}) if current is not None else {}).get("role_grants")


def _row_batches(lines, limit: int):
    """Parsed rows in batches of up to ``limit`` rows and BATCH_BYTES of JSON. The budget
    is checked before a row is parsed, so a batch never holds more than BATCH_BYTES of
    rows (or one row, which MAX_ROW_NODES and MAX_ROW_DEPTH bound)."""
    rows, size = [], 0
    for line in lines:
        if rows and (len(rows) >= limit or size + len(line) > BATCH_BYTES):
            yield rows
            rows, size = [], 0
        rows.append(_parse_row(line))
        size += len(line)
    if rows:
        yield rows


async def _insert(session: AsyncSession, zf: zipfile.ZipFile, manifest: dict, table: str,
                  id_map: dict[str, str], schema: db_catalog.Table, company_id) -> set[str]:
    """Insert the backup's rows of ``table``. Its company column is the restored company,
    bound once for the whole statement: the source company every row was checked to name
    maps to it, so no restored row can name another company.

    A copy from an earlier version can mark more than one location default. Its locations are
    written undefaulted, then the oldest it marked becomes the default (make_default_location)
    and the company is told which it kept and which it cleared (location_default_notice); the ids
    of the others are returned, for _verify to read them as the copy holds them."""
    columns = manifest["tables"][table]["columns"]
    cols = ", ".join(db_catalog.ident(c) for c in columns)
    company = f"CAST(CAST(:company AS text) AS {db_catalog.ident(schema.columns['company_id'].udt)})" \
        if "company_id" in columns else ""
    picked = ", ".join(company if c == "company_id" else f"r.{db_catalog.ident(c)}" for c in columns)
    statement = text(
        f"INSERT INTO {db_catalog.ident(table)} ({cols}) SELECT {picked} "
        f"FROM jsonb_array_elements(CAST(:rows AS jsonb)) WITH ORDINALITY AS e(v, n), "
        f"jsonb_populate_record(NULL::{db_catalog.ident(table)}, e.v) AS r ORDER BY e.n")
    batches = _row_batches(_table_lines(zf, manifest, table), BATCH_ROWS)
    defaults: list[str] = []
    while rows := await asyncio.to_thread(next, batches, None):
        rows = remap(rows, id_map)
        if table == "locations":
            for row in rows:
                if row.get("is_default") is True:
                    defaults.append(str(row["id"]))
                    row["is_default"] = False
        await session.execute(statement, {"rows": _dump_rows(rows), "company": str(company_id)})
    if not defaults:
        return set()
    kept = (await session.execute(
        select(Location).where(Location.company_id == company_id, Location.id.in_([uuid.UUID(d) for d in defaults]))
        .order_by(Location.created_at, Location.id).limit(1))).scalar_one()
    await make_default_location(session, company_id, kept)
    cleared = [d for d in defaults if d != str(kept.id)]
    if cleared:
        await location_default_notice.tell(session, company_id, {"kept": str(kept.id), "cleared": cleared})
    return set(cleared)


async def _verify(session: AsyncSession, checked: _Checked, manifest: dict, company_id,
                  back: dict[str, str], cleared: set[str]) -> None:
    """Read every restored table back, map the ids back and compare it with the backup. The
    locations _insert cleared as extra defaults are read as the backup holds them."""
    for name in checked.order:
        table, meta = checked.plan.schema[name], manifest["tables"][name]
        expr = _without([c for c in table.columns if c not in set(meta["columns"])])
        total, rows = 0, 0
        async for batch in _batches(session, table, company_id, expr):
            for line in batch:
                row = _parse_row(line)
                if name == "locations" and str(row.get("id")) in cleared:
                    row["is_default"] = True
                total += _row_digest(remap(row, back))
            rows += len(batch)
        if rows != meta["rows"] or total % (1 << 256) != checked.digests[name]:
            logger.warning("Company restore refused: %s did not read back as the backup holds it", name)
            raise BackupError(422, t(MISMATCH), TRY_AGAIN)


async def _projection_states(session: AsyncSession, company_id) -> dict[str, tuple[str, object]]:
    rows = await session.execute(text(
        "SELECT entity_id, entity_type, state::text FROM projections WHERE company_id = :c"), {"c": company_id})
    return {eid: (etype, _canonical(_parse_row(state))) for eid, etype, state in rows.all()}


async def _as_replayed(session: AsyncSession, company_id) -> None:
    """Give each restored Document and List what a replay derives and an earlier version did
    not store: the id of each line stored without one, and its numbers stripped
    (strip_numbers), so a backup made before either agrees with its ledger."""
    from celerp.models.projections import Projection, strip_numbers
    from celerp.services.document_lines import fill_line_ids
    for proj in (await session.scalars(select(Projection).where(
            Projection.company_id == company_id, Projection.entity_type.in_(("doc", "list"))))).all():
        state = dict(proj.state or {})
        if fill_line_ids(state, proj.entity_id) | strip_numbers(state, proj.entity_id):
            proj.state = state
    await session.flush()


async def _check_replay(session: AsyncSession, company_id, *, rebuild: bool) -> list[str]:
    """Replay the restored ledger with the running modules and name the records it does not
    produce exactly as the backup holds them, those that carry amounts first. The replay
    itself is undone, so every restored record stays as the backup saved it, with its own
    times and versions. A backup whose ledger produces none of its records is not whole and
    is refused. A backup whose records were built
    by older projection rules (``rebuild``) keeps the replay instead, as an upgraded
    database does (run_upgrade_guard), each record keeping the amounts its journal was
    booked from (ProjectionEngine.rebuild keep_booked)."""
    from celerp.projections.engine import ProjectionEngine
    restored = await _projection_states(session, company_id)
    # Taken outside the savepoint, so the replay's rollback keeps the lock.
    await lock_company(session, company_id)
    if rebuild:
        await ProjectionEngine.rebuild(session, company_id, keep_booked=True)
        await session.flush()
        return []
    savepoint = await session.begin_nested()
    try:
        await ProjectionEngine.rebuild(session, company_id)
        await session.flush()
        replayed = await _projection_states(session, company_id)
    finally:
        await savepoint.rollback()
    if replayed == restored:
        return []
    if not restored.keys() & replayed.keys():
        logger.warning("Company restore refused: none of its records agree with the ledger")
        raise BackupError(422, t(DISAGREE))
    saved = replayed | restored
    differ = sorted((k for k in saved if restored.get(k) != replayed.get(k)),
                    key=lambda k: (saved[k][0] not in _AMOUNT_RECORDS, k))
    logger.warning("Company restore: %d records do not agree with the ledger (first: %s)", len(differ), differ[0])
    return [_record_name("projections", {"entity_id": k, "state": saved[k][1]}) for k in differ]


async def _rebind_actors(session: AsyncSession, company_id) -> None:
    """Point restored history back at the people who made it, where each is the exact user
    of this installation the backup's reference names."""
    await session.execute(text(
        "UPDATE ledger l SET actor_id = u.id FROM users u WHERE l.company_id = :c AND l.actor_id IS NULL "
        f"AND CAST(l.metadata AS jsonb) -> 'backup_actor' ->> 'user_ref' = {_USER_REF}"), {"c": company_id})


async def _apply_existing(session: AsyncSession, plan: RestorePlan, destination: Company, source: str,
                          user_id) -> int:
    """Give the missing team access to the company the backup was already restored as,
    acting there as the owner _plan found the caller to be, judged again under its lock.
    The first time a team is carried into it, the source's role permissions come along
    unless it has its own; after that restoring never writes them again."""
    if plan.action != ADD_TEAM:
        return 0
    act_for(session, destination.id, user_id, "owner", "manage_users")
    if plan.role_grants:
        act_for(session, destination.id, user_id, "owner", "manage_permissions")
    await lock_company(session, destination.id)
    added = await _add_team(session, destination.id, plan.team_to_add)
    settings = dict(destination.settings or {})
    if plan.role_grants:
        settings["role_grants"] = plan.role_grants
    settings["restored_backup"] = {**(settings.get("restored_backup") or {}), "team_policy_carried": True}
    destination.settings = settings
    return added


async def _turn_off_shop_sync(session: AsyncSession, company_id, actor_id) -> None:
    """A restored company pushes no item to a store until its owner opts the item in
    again. Recorded as events, so a projection rebuild keeps the items opted out."""
    from celerp.events.engine import emit_event
    from celerp.models.projections import Projection

    opted_in = (await session.scalars(
        select(Projection.entity_id)
        .where(Projection.company_id == company_id, Projection.entity_type == "item",
               Projection.is_sync_to_shopify.is_(True))
        .order_by(Projection.entity_id)
    )).all()
    for entity_id in opted_in:
        await emit_event(session, company_id=company_id, entity_id=entity_id, entity_type="item",
                         event_type="shop.sync.disabled", data={}, actor_id=actor_id, location_id=None,
                         source="restore", idempotency_key=f"company-restore:shop-sync-off:{entity_id}",
                         metadata_={})


async def _store_file(company_id, name: str, content: bytes) -> str:
    """Store a copy's file for the new company, under a fresh name when this computer cannot
    hold a file of its own name."""
    try:
        return await attachments.store_company_file(str(company_id), name, content)
    except OSError as exc:
        if exc.errno not in _UNUSABLE_NAME:
            raise
        fresh = attachments.stored_file_name(uuid.uuid4().hex, attachments.stored_file_type(name))
        return await attachments.store_company_file(str(company_id), fresh, content)


async def _notify_missing(session: AsyncSession, company_id, missing: tuple[dict, ...]) -> None:
    """Tell the restored company which attached files did not come with it."""
    names = [f"{f['name']} ({f['record']})" if f["record"] else f["name"] for f in missing[:_FILES_NAMED]]
    await _notify_names(session, company_id, "company_backup.files_missing", names, len(missing))


async def _notify_names(session: AsyncSession, company_id, key: str, names: list[str], count: int) -> None:
    """The restored company's notice ``key``, naming the first of ``count`` things."""
    shown = names[:_FILES_NAMED]
    await create_keyed(session, company_id, "system", key,
                       {"count": count, "names": ", ".join(shown) + ("..." if count > len(shown) else "")},
                       priority="high")


def _chosen_name(name: str) -> str:
    name = name.strip()
    if (error := company_name_error(name)) is not None:
        raise BackupError(422, t("company_backup.err_name_invalid", reason=error), "name_invalid")
    return name


async def restore_company(path: Path, *, mode: str, user_id=None, current_company_id=None,
                          owner_account: dict | None = None, plan_fingerprint: str | None = None,
                          company_name: str | None = None, caller: str | None = None,
                          retain_peer_identities: bool = False,
                          replacing: _Replacing | None = None) -> RestoreResult:
    """Restore a backup file as a new company and commit it.

    ``settings`` and ``new_company`` restore it for the signed-in ``user_id`` as the
    preview identified by ``plan_fingerprint`` showed it; a preview that no longer holds
    raises StalePreview. ``start_company`` does the same for a login left with no company,
    and refuses once it has one. ``bootstrap`` creates the installation's first owner from
    ``owner_account`` ({name, email, password}) in the same transaction. A new company
    takes ``company_name`` when given, which must not be the name of another of the
    caller's companies, else the preview's name. Restoring a backup that was already
    restored here opens that company for its members, unrenamed (outcome
    ``opened_existing``, or ``opened_existing_team_added`` when it gave its team access),
    never reactivating it when it is deactivated. Restored stock recording no inventory
    account is placed before the commit (lot_origin.place_company_stock). With
    ``replacing`` the new company takes the place of the company it names, in the same
    transaction (``replace_company``)."""
    if mode not in MODES:
        raise ValueError(f"Unknown restore mode: {mode}")
    if mode == "bootstrap" and not (isinstance(owner_account, dict)
                                    and {"name", "email", "password"} <= set(owner_account)):
        raise ValueError("A bootstrap restore needs the first owner's name, email and password.")
    backup = await asyncio.to_thread(read_backup, path)
    m = backup.manifest
    backup_id, source = m["backup_id"], m["company"]["id"]
    new_id = uuid.uuid4()
    stored = False
    closure = task_id = None
    await reconcile_landings()
    async with AsyncSession(bind=celerp.db.engine, expire_on_commit=False) as session:
        try:
            await session.execute(text("SET LOCAL TimeZone = 'UTC'"))
            # Before any lock that waits, so a restore started twice is refused at once.
            await _claim(session, backup_id, source)
            if mode == "bootstrap":
                await _wait_for(session, bootstrap.lock_bootstrap)  # any other first-owner setup
            await hold_module_state(session)
            checked = await check_backup(session, backup)
            from celerp.connectors.ownership import lock_connector_key, lock_connector_maintenance
            if mode == "bootstrap":
                plan = plan_bootstrap_restore(backup)
                found = await _bootstrap_existing(session, backup, owner_account, caller)
                if found is not None:
                    company, user = found
                    result = RestoreResult(company_id=str(company.id), company_name=company.name,
                                           outcome=OPENED_EXISTING, backup_created_at=m["created_at"],
                                           user_id=str(user.id), team_members=0)
                    await session.rollback()
                    return result
                name = plan.destination_name if company_name is None else _chosen_name(company_name)
            else:
                # One restore at a time per owner, so two cannot both take the same free name.
                # Before the login's row: another restore by this owner holds this lock while
                # it adds rows that reference the login.
                await session.execute(_advisory("pg_advisory_xact_lock"), {"k": f"restore-names:{user_id}"})
                if mode == "start_company" and not await hold_companyless_login(session, user_id):
                    raise BackupError(409, t(HAS_COMPANY))
                await hold_owner(session, user_id)  # the create's login lock, before _plan locks companies
                if replacing is not None:
                    # As a company reset takes them: before any other lock on the company, after
                    # the owner's locks, which another restore by this owner takes before it.
                    await lock_connector_maintenance(session)
                    # The new company's row before the replaced company's lock, as every create
                    # takes it (its web address is unique, so its insert can wait). Its name is
                    # the replaced company's, checked below; its settings come with the plan.
                    owner = await session.get(User, uuid.UUID(str(user_id)))
                    company = await provision_restored_company(session, owner=owner, company_name=replacing.typed_name,
                                                               company_id=new_id, settings={})
                    # Waited on under the module-state boundary, so the wait is bounded.
                    [found] = await take_company_locks(
                        session, lambda: lock_company_for_deletion(session, replacing.company_id))
                    if not found:
                        raise BackupError(404, t("company_backup.err_company_gone_replace"))
                else:
                    # Restored items are opted out of Shopify (_turn_off_shop_sync) under its fence.
                    await lock_connector_key(session, "shopify")
                plan, destination = await _plan(session, backup, mode, user_id, current_company_id, lock=True)
                if plan.action == REFUSE:
                    raise BackupError(409, t(NOT_A_MEMBER))
                if plan.action == OFFER_REACTIVATE:
                    raise BackupError(409, t(DEACTIVATED), "deactivated")
                # Opening the existing company with nothing to add is what any preview of it
                # led to, so it needs no matching preview.
                settled = plan.action == RETURN_EXISTING and not plan.team_blocked
                if not settled and plan.fingerprint != plan_fingerprint:
                    raise StalePreview(plan)
                if replacing is not None:
                    if plan.action != CREATE or plan.replace_id != str(replacing.company_id):
                        raise StalePreview(plan)
                    target, target_role = await _check_replacing(session, replacing, user_id)
                if destination is not None:
                    team = await _apply_existing(session, plan, destination, source, user_id)
                    result = RestoreResult(company_id=str(destination.id), company_name=destination.name,
                                           outcome=TEAM_ADDED if team else OPENED_EXISTING,
                                           backup_created_at=m["created_at"], user_id=str(user_id),
                                           team_members=team)
                    await session.commit()
                    return result
                name = plan.destination_name
                if replacing is not None:
                    name = target.name
                elif company_name is not None:
                    name = _chosen_name(company_name)
                    if _name_key(name) in await _taken_names(session, user_id):
                        raise BackupError(409, t(NAME_TAKEN), "name_taken")
            if mode == "bootstrap":
                if await session.scalar(select(User.id).limit(1)) is not None:
                    raise BackupError(409, t(ALREADY_SET_UP))
                user = await create_install_owner(session, name=owner_account["name"],
                                                  email=owner_account["email"], password=owner_account["password"])
                await hold_owner(session, user.id)  # the create's login lock, before the fence
                # Restored items are opted out of Shopify (_turn_off_shop_sync) under its fence.
                await lock_connector_key(session, "shopify")
            else:
                user = await session.get(User, uuid.UUID(str(user_id)))
                if user is None:
                    raise ValueError("The restoring user does not exist.")
            url_map: dict[str, str] = {}
            with zipfile.ZipFile(path) as zf:
                await _land(session, new_id)
                stored = True
                for f in m["attachments"]:
                    content = await asyncio.to_thread(_read_member, zf, f"attachments/{f['name']}")
                    try:
                        url_map[f["url"]] = await _store_file(new_id, f["name"], content)
                    except Exception:
                        logger.warning("Storing an attachment from a company backup failed", exc_info=True)
                        raise BackupError(422, t(ATTACHMENT_FAILED), TRY_AGAIN) from None
                missing = backup.missing_files
                url_map |= {f["url"]: attachments.missing_file_url(new_id) for f in missing}
                id_map = {source: str(new_id), **{old: str(uuid.uuid4()) for old in checked.ids}, **url_map}
                settings = remap(_kept_settings(m["company"]["settings"]), id_map)
                # The checked list, never the copied key.
                settings = set_enabled(settings, {r.name for r in plan.modules.requirements})
                left_off = [r.label for r in plan.modules.left_off]
                settings[LINEAGE_SETTING] = _copy_lineage(m["company"])
                team_to_add, grants = plan.team_to_add, plan.role_grants
                if replacing is not None:
                    # The team of the company replaced keeps its access, roles and role permissions.
                    team_to_add = await _missing_team(session, str(target.id), user.id, None)
                    grants = (target.settings or {}).get(ROLE_PERMISSIONS_SETTING)
                settings["restored_backup"] = {
                    "backup_id": backup_id, "sha256": backup.sha256, "created_at": m["created_at"],
                    "source_company_name": m["company"]["name"],
                    "restored_at": datetime.now(timezone.utc).isoformat(),
                    **({"provenance": m["provenance"]} if m.get("provenance") else {}),
                    "team_policy_carried": plan.role_permissions == "source" or replacing is not None,
                    # Settings are read on every request, so a long list is kept short.
                    **({"missing_files": [{"name": f["name"], "record": f["record"]} for f in missing[:FILES_SHOWN]],
                        "missing_count": len(missing)} if missing else {}),
                    **({"modules_left_off": left_off} if left_off else {}),
                }
                settings = written_from_copy(settings, m["created_at"])
                # The carried team keeps what its roles may do in the current company.
                if grants:
                    settings["role_grants"] = grants
                if replacing is not None:
                    # The row this transaction inserted above, so the lock waits on nothing.
                    [company] = await take_company_locks(session, lambda: locked_company(session, new_id))
                    company.name, company.settings = name, settings
                else:
                    company = await provision_restored_company(session, owner=user, company_name=name,
                                                               company_id=new_id, settings=settings)
                # Its rows are written as the new company's, whose owner the caller now is.
                act_for(session, new_id, user.id, "owner", LIFECYCLE)
                cleared: set[str] = set()
                try:
                    for name in checked.order:
                        cleared |= await _insert(session, zf, m, name, id_map,
                                                 checked.plan.schema[name], new_id)
                except DBAPIError as exc:
                    if getattr(exc.orig, "sqlstate", None) == _DISK_FULL:
                        raise BackupError(409, t(DISK_FULL), TRY_AGAIN) from None
                    raise BackupError(422, t(UNSAVABLE)) from None
            await _verify(session, checked, m, new_id, {new: old for old, new in id_map.items()}, cleared)
            await _as_replayed(session, new_id)
            differing = await _check_replay(session, new_id,
                                            rebuild=m.get("projection_semantics", 0) < PROJECTION_SEMANTICS)
            if await upgrade_restored(session, new_id, m.get("projection_semantics", 0)):
                await session.refresh(company)
            if differing:
                [company] = await take_company_locks(session, lambda: locked_company(session, new_id))
                company.settings = {**company.settings, "restored_backup": {
                    **company.settings["restored_backup"],
                    "differing_records": differing[:FILES_SHOWN], "differing_count": len(differing)}}
                await _notify_names(session, new_id, "company_backup.records_differ", differing, len(differing))
            if retain_peer_identities:
                from celerp.services.peer_identity import seed_restored_identities
                await seed_restored_identities(
                    session, target_company=new_id, source_company=uuid.UUID(source), id_map=id_map)
                from celerp.services.peer_accounts import seed_copy
                await seed_copy(session, target_company=new_id, source_company=uuid.UUID(source), id_map=id_map)
            if replacing is not None or _same_lineage(mode, current_company_id, source):
                await _rebind_actors(session, new_id)
            await _turn_off_shop_sync(session, new_id, user.id)
            if missing:
                await _notify_missing(session, new_id, missing)
            if left_off:
                await create_keyed(session, new_id, "system", "company_backup.modules_left_off",
                                   {"names": ", ".join(left_off)}, priority="high")
            await place_company_stock(session, new_id)
            # Restored data must satisfy each enabled first-party module's current schema
            # before this new company is committed or can replace an existing one.
            from celerp.compliance import returns
            from celerp.modules.slots import fire_lifecycle
            await returns.end_unsent(session, company)
            failures = await fire_lifecycle("on_company_restored", session=session, company_id=new_id)
            if failures:
                raise BackupError(422, t(UNSAVABLE))
            team = await _add_team(session, new_id, team_to_add) if team_to_add else 0
            if replacing is not None:
                # Last, once its team has the new company, so no one is signed out by it.
                done = await _reset_replaced(session, target, replacing.typed_name, user.id, target_role)
                closure, task_id = done.closure, done.task_id
            # Last, once the replaced company's payments went back to the unmatched list.
            await payments.relink_restored(session, new_id)
            await session.commit()
            if replacing is not None:
                replacing.committed = True
        except BaseException as exc:
            await session.rollback()
            await _settle_replaced(session, getattr(exc, "closure", None) or closure, task_id)
            if stored:
                try:
                    await attachments.delete_company_files(str(new_id))
                    await asyncio.to_thread(attachments.clear_landing, str(new_id))
                except Exception:
                    logger.warning("Removing attachment files of a failed company restore failed", exc_info=True)
            raise
        try:
            await _settle_replaced(session, closure, task_id)
            await payments.release_relinked()
            # The restore has committed: rewriting the load set's mirror never undoes it.
            await commit_with_load_set(session, activated=[])
            if stored:
                await asyncio.to_thread(attachments.clear_landing, str(new_id))
        except Exception:
            if replacing is None:
                raise
            logger.exception("A follow-up step of the replace of company %s failed", replacing.company_id)
            raise ReplaceUnfinished(str(company.id), company.name) from None
    # A Shopify customer erased here after the backup was made is erased in the copy again;
    # what is left is finished at the next start.
    try:
        from celerp.connectors.shopify_compliance import reapply_erasures
        await reapply_erasures()
    except Exception:
        logger.warning("Erasing Shopify customers in restored company %s failed", company.id, exc_info=True)
    return RestoreResult(company_id=str(company.id), company_name=company.name,
                         outcome=CREATED if replacing is None else REPLACED,
                         backup_created_at=m["created_at"], user_id=str(user.id), team_members=team,
                         role_permissions=plan.role_permissions)


async def finish_restore() -> None:
    """Complete what a committed restore left unfinished: its attachment landing mark and
    the load set's mirror. Safe to repeat. A replaced company's payments and files are
    settled by their own retries."""
    await reconcile_landings()
    async with AsyncSession(bind=celerp.db.engine) as session:
        await commit_with_load_set(session, activated=[])


async def reopen_restored(company_id, *, user_id=None, owner_account: dict | None = None,
                          caller: str | None = None) -> RestoreResult | None:
    """The company a finished restore opened, for a retry whose response was lost: for the
    signed-in ``user_id``, or for the first owner's ``owner_account`` on a fresh
    installation, when they are still an active member of it and it is active. None
    otherwise. A wrong password for ``owner_account`` is refused (401) as sign-in refuses
    it, so the owner can try again with the same upload."""
    if not _is_uuid(company_id):
        return None
    async with AsyncSession(bind=celerp.db.engine) as session:
        company = await session.get(Company, uuid.UUID(company_id))
        if owner_account is not None:
            user_id = (await _signed_in_owner(session, owner_account, caller)).id
        if (company is None or not company.is_active or user_id is None
                or not await _is_member(session, uuid.UUID(str(user_id)), company.id)):
            return None
        kept = (company.settings or {}).get("restored_backup") or {}
        return RestoreResult(company_id=company_id, company_name=company.name, outcome=OPENED_EXISTING,
                             backup_created_at=kept.get("created_at") or "", user_id=str(user_id), team_members=0)


async def reactivate_restored(path: Path, *, mode: str, user_id, current_company_id,
                              plan_fingerprint: str | None) -> company_lifecycle.Reactivated:
    """Reactivate the deactivated company this backup was already restored as, for one of
    its owners, as the preview identified by ``plan_fingerprint`` offered it; commits.

    Repeating it once the company is active again returns that company unchanged to its
    members. Anyone else gets the same refusal as for any company they may not open."""
    backup = await asyncio.to_thread(read_backup, path)
    async with AsyncSession(bind=celerp.db.engine, expire_on_commit=False) as session:
        await _lock(session, backup.manifest["backup_id"])
        plan, destination = await _plan(session, backup, mode, user_id, current_company_id, lock=True)
        if plan.action == REFUSE:
            raise BackupError(409, t(NOT_A_MEMBER))
        if plan.action != OFFER_REACTIVATE:
            if destination is None:  # nothing was restored from it yet, so there is nothing to reactivate
                raise StalePreview(plan)
            done = company_lifecycle.Reactivated(company_id=destination.id, company_name=destination.name,
                                                 reactivated=False, connectors_to_reconnect=[])
            await session.rollback()
            return done
        if plan.fingerprint != plan_fingerprint:
            raise StalePreview(plan)
        try:
            return await company_lifecycle.reactivate_company(session, destination.id, user_id)
        except company_lifecycle.NotAnOwner:
            raise BackupError(409, t(NOT_A_MEMBER)) from None


# ── Replacing a company with a copy of it ────────────────────────────────────

# What the preview compares: records by kind, as the owner knows them.
_COMPARED = {"doc": "documents", "journal_entry": "journals", "item": "items"}


@dataclass
class _Replacing:
    """The company a restore replaces, the name its owner typed, the manifest of the
    backup of it kept first, and whether the replace has committed."""
    company_id: uuid.UUID
    typed_name: str
    kept: dict
    committed: bool = False


def _when(value) -> str | None:
    """A time as the preview states it: ISO 8601 in UTC."""
    if value is None:
        return None
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    return value.astimezone(timezone.utc).isoformat()


def _copy_facts(backup: BackupFile) -> dict:
    """How many documents, journals and items the copy holds, and when one last changed."""
    facts: dict = {**dict.fromkeys(_COMPARED.values(), 0), "last_changed": None}
    if "projections" not in backup.manifest["tables"]:
        return facts
    latest = None
    with zipfile.ZipFile(backup.path) as zf:
        for line in _lines(zf, "tables/projections.jsonl"):
            row = json.loads(line)
            kind = _COMPARED.get(row.get("entity_type"))
            if kind is None:
                continue
            facts[kind] += 1
            changed = datetime.fromisoformat(row["updated_at"])
            latest = changed if latest is None or changed > latest else latest
    facts["last_changed"] = _when(latest)
    return facts


async def _company_facts(session: AsyncSession, company_id, *, since: str | None, made: str) -> tuple[dict, dict, int]:
    """The same facts for a company here; what of it changed after ``since`` (the copy's
    last change), by kind; and how many records changed after ``made`` (when the copy
    was made)."""
    rows = (await session.execute(text(
        "SELECT entity_type, count(*), max(updated_at), "
        "count(*) FILTER (WHERE updated_at > :since), count(*) FILTER (WHERE updated_at > :made) "
        "FROM projections WHERE company_id = :c AND entity_type IN ('doc', 'journal_entry', 'item') "
        "GROUP BY entity_type"),
        {"c": company_id, "since": since and datetime.fromisoformat(since), "made": datetime.fromisoformat(made)})).all()
    current: dict = {**dict.fromkeys(_COMPARED.values(), 0), "last_changed": None}
    newer: dict = dict.fromkeys(_COMPARED.values(), 0)
    latest, after = None, 0
    for kind, count, changed, newer_count, after_count in rows:
        current[_COMPARED[kind]] = count
        newer[_COMPARED[kind]] = newer_count
        latest = changed if latest is None or (changed is not None and changed > latest) else latest
        after += after_count
    current["last_changed"] = _when(latest)
    return current, newer, after


async def replace_offer(session: AsyncSession, backup: BackupFile, plan: RestorePlan, user_id) -> dict | None:
    """What replacing the caller's company of the same lineage with this copy would mean,
    side by side, for the preview: None when the copy opens as a company of its own
    only. ``older`` (what of the company would be lost because the copy is older) and
    ``changed_after_copy`` (records changed here since the copy was made) are what the
    owner is warned of; ``connected`` names the services to disconnect first."""
    if plan.replace_id is None:
        return None
    company = await session.get(Company, uuid.UUID(plan.replace_id))
    if company is None:
        return None
    from celerp.services.company_reset import connected_services
    from celerp.services.permissions import read_authority, role_has_permission
    role, settings = await read_authority(session, company.id, uuid.UUID(str(user_id)))
    incoming = await asyncio.to_thread(_copy_facts, backup)
    current, newer, after = await _company_facts(
        session, company.id, since=incoming["last_changed"], made=backup.manifest["created_at"])
    older = None
    if incoming["last_changed"] is not None and any(newer.values()):
        older = {**newer, "since": incoming["last_changed"]}
    return {"company_id": str(company.id), "company_name": company.name,
            "can_replace": role_has_permission(settings, role, LIFECYCLE),
            "current": current, "incoming": incoming, "older": older, "changed_after_copy": after,
            "connected": await connected_services(session, company.id)}


async def _check_replacing(session: AsyncSession, replacing: _Replacing, user_id) -> tuple[Company, str]:
    """The company to replace and the caller's role there, once its owner typed its name
    and it is as it was backed up, under the deletion lock the caller holds. The request
    then acts for that company and holds its lock, which judges that authority again."""
    from celerp.services.permissions import read_authority, role_has_permission
    company = await session.get(Company, replacing.company_id, populate_existing=True)
    role, settings = await read_authority(session, company.id, uuid.UUID(str(user_id)))
    if not role_has_permission(settings, role, LIFECYCLE):
        raise BackupError(403, t(REPLACE_OWNER_ONLY, company=company.name), "not_owner")
    act_for(session, company.id, user_id, role, LIFECYCLE)
    await lock_company(session, company.id)
    # Put back by the replace, and those waiting the restored company may hold (relink_restored), before its rows.
    await payments.lock_recorded_unmatched(session, company.id, waiting=True)
    from celerp.services.company_reset import hold_member_sessions
    await hold_member_sessions(session, company.id)  # the replace's reset takes them before its rows
    if replacing.typed_name != company.name:
        raise BackupError(422, t(REPLACE_NAME, company=company.name), "name_mismatch")
    canonical = lambda value: json.dumps(value, sort_keys=True)  # noqa: E731
    if (canonical(_kept_settings(company.settings)) != canonical(replacing.kept["company"]["settings"])
            or not await _as_kept(session, company, replacing.kept)):
        raise BackupError(409, t(REPLACE_CHANGED, company=company.name), "changed")
    return company, role


async def _as_kept(session: AsyncSession, company: Company, kept: dict) -> bool:
    """Whether every table a backup carries holds the company's rows exactly as the kept
    backup ``kept`` (its manifest) holds them, and every attachment file it references is
    the one kept. Read as the backup reads them, so the digests are the manifest's.

    The caller holds the company for deletion, which keeps out new rows and file writes;
    the rows read are held here until the transaction ends, so none of them changes
    between this check and the replace."""
    plan = await _classify(session, installed_modules(), strict=True)
    tables: dict[str, str] = {}
    found = _Files(company.id)
    found.collect(_kept_settings(company.settings))
    for name in plan.order:
        table = plan.schema[name]
        where = (f"t.company_id = CAST(CAST(:c AS text) AS "
                 f"{db_catalog.ident(table.columns['company_id'].udt)})")
        await session.execute(text(
            f"SELECT count(*) FROM (SELECT 1 FROM {db_catalog.ident(name)} t WHERE {where} FOR SHARE) s"),
            {"c": str(company.id)})
        digest, rows = hashlib.sha256(), 0
        async for batch in _batches(session, table, company.id, _row_expr(plan, name)):
            for line in batch:
                found.collect(json.loads(line))
                digest.update(line.encode() + b"\n")
            rows += len(batch)
        if rows:
            tables[name] = digest.hexdigest()
    if tables != {name: m["sha256"] for name, m in kept["tables"].items() if m["rows"]}:
        return False
    kept_files = {a["url"]: a for a in kept["attachments"]}
    missing = [f["url"] for f in kept.get("missing_attachments", [])]
    if set(found.found) != {*kept_files, *missing}:
        return False
    if any([await _still_stored(company.id, url) for url in missing]):
        return False
    for url, entry in kept_files.items():
        try:
            body = await attachments.read_company_file(company.id, url,
                                                      _member_limit(f"attachments/{entry['name']}"))
        except OSError:
            return False
        if body is None or hashlib.sha256(body).hexdigest() != entry["sha256"]:
            return False
    return True


async def _reset_replaced(session: AsyncSession, company: Company, typed_name: str, user_id, role: str):
    """Delete the replaced company in the restore's transaction, acting for it again as
    the caller whose *role* _check_replacing judged; its payment closure and cleanup task
    (company_reset.Reset), for after the transaction ends."""
    from celerp.services import company_reset
    act_for(session, company.id, user_id, role, LIFECYCLE)
    try:
        done = await company_reset.reset(session, company, typed_name)
    except company_reset.ResetRefused as exc:
        refused = BackupError(exc.status, exc.detail, "not_replaced")
        refused.closure = exc.closure
        raise refused from exc
    return done


async def _settle_replaced(session: AsyncSession, closure, task_id) -> None:
    """Once the transaction ended: reopen or close the replaced company's online payments,
    and delete its files when its deletion committed. Nothing for a plain restore."""
    if closure is None and task_id is None:
        return
    from celerp.services import payments
    from celerp.services.migrations import run_cleanup_task
    await payments.settle_company_closure(closure)
    if task_id is not None:
        session.expunge_all()
        await run_cleanup_task(session, task_id)


async def _still_stored(company_id, url: str) -> bool:
    """Whether a file may still be in storage; storage that does not answer may hold it."""
    try:
        return await attachments.company_file_size(company_id, url) is not None
    except Exception:
        return True


async def _keep_backup(company_id, name: str) -> tuple[str, dict]:
    """Back up the company about to be replaced into its lineage's kept backups. A file
    already gone is listed there; one still stored that could not be saved stops the
    replace, which would delete it."""
    async with AsyncSession(bind=celerp.db.engine) as session:
        company = await session.get(Company, company_id)
        lineage = lineage_of(company) if company is not None else _first_lineage(company_id)
    kept_id, path = files.new_kept(lineage)
    try:
        manifest = await export_company_snapshot(company_id, path)
        for file in manifest.get("missing_attachments", []):
            if await _still_stored(company_id, file["url"]):
                files.discard_kept(lineage, kept_id)
                raise BackupError(409, t("company_backup.err_file_not_saved", name=file["name"]))
    except BackupError as exc:
        reason = exc.detail if isinstance(exc.detail, str) else t("company_backup.err_damaged")
        raise BackupError(409, t(REPLACE_NOT_BACKED_UP, company=name,
                                 reason=reason.removesuffix(_NO_COPY_MADE).strip()), "not_backed_up") from None
    files.remember_kept(lineage, kept_id, {
        "company_name": name, "created_at": manifest["created_at"],
        "kept_at": datetime.now(timezone.utc).isoformat(), "size": path.stat().st_size,
        "missing_files": manifest.get("missing_attachments", [])})
    return kept_id, manifest


async def replace_company(path: Path, *, mode: str, user_id, current_company_id, plan_fingerprint: str | None,
                          typed_name: str, retain_peer_identities: bool = False) -> tuple[RestoreResult, str]:
    """Replace the caller's company of the same lineage with this copy, as the preview
    identified by ``plan_fingerprint`` offered it (None: as it is offered now, for Undo).
    Only its owner replaces it, typing its name exactly; a backup of it is kept first.
    A failure before the replace commits replaces nothing and drops that backup; once it
    has committed the backup always stays, and a follow-up step that fails raises
    ReplaceUnfinished. Returns the result and the kept backup's id."""
    backup = await asyncio.to_thread(read_backup, path)
    async with AsyncSession(bind=celerp.db.engine) as session:
        plan, _ = await _plan(session, backup, mode, user_id, current_company_id, lock=False)
        offer = await replace_offer(session, backup, plan, user_id)
    if plan_fingerprint is None and (plan.action != CREATE or offer is None):
        raise BackupError(409, t(REPLACE_GONE))
    if plan.action != CREATE or offer is None or plan.fingerprint != (plan_fingerprint or plan.fingerprint):
        raise StalePreview(plan)
    if not offer["can_replace"]:
        raise BackupError(403, t(REPLACE_OWNER_ONLY, company=offer["company_name"]), "not_owner")
    if typed_name != offer["company_name"]:
        raise BackupError(422, t(REPLACE_NAME, company=offer["company_name"]), "name_mismatch")
    target = uuid.UUID(offer["company_id"])
    kept_id, kept = await _keep_backup(target, offer["company_name"])
    lineage = kept["company"]["lineage_id"]
    replacing = _Replacing(target, typed_name, kept)
    try:
        result = await restore_company(path, mode=mode, user_id=user_id, current_company_id=current_company_id,
                                       plan_fingerprint=plan.fingerprint,
                                       retain_peer_identities=retain_peer_identities, replacing=replacing)
    except BaseException:
        if not replacing.committed:
            files.discard_kept(lineage, kept_id)
        raise
    return result, kept_id


async def company_lineage(company_id) -> str:
    async with AsyncSession(bind=celerp.db.engine) as session:
        company = await session.get(Company, company_id)
        if company is None:
            raise BackupError(404, t("error.company_unavailable"))
        return lineage_of(company)


async def kept_backups(company_id) -> list[dict]:
    """The backups kept of this company's lineage when a copy replaced it, newest first."""
    return await asyncio.to_thread(files.kept_backups, await company_lineage(company_id))


async def kept_backup(company_id, kept_id: str) -> Path:
    """The file of one kept backup of this company's lineage."""
    path = files.kept_path(await company_lineage(company_id), kept_id)
    if path is None:
        raise BackupError(404, t(KEPT_NOT_FOUND))
    return path


async def forget_kept_backup(company_id, kept_id: str) -> None:
    lineage = await company_lineage(company_id)
    if files.kept_path(lineage, kept_id) is None:
        raise BackupError(404, t(KEPT_NOT_FOUND))
    files.discard_kept(lineage, kept_id)
