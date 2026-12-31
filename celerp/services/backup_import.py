# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1

"""System Recovery from a .celerp-backup archive: replaces the whole installation.

``prepare_recovery`` stages and checks the archive, ``make_safety_archive`` saves the
current installation, and ``commit_recovery`` is the one destructive engine that local
upload, cloud recovery point and bootstrap restore all run. Works without a Cloud
subscription.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import tarfile
import uuid
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath

from ui.i18n import t

from celerp.config_store import fsync_dir
from celerp.modules.importer import ModuleImportError, _validate_name_chars
from celerp.accounting_roles import Refused, refusal_detail
from celerp.error_body import as_refusal

log = logging.getLogger(__name__)


# Archives from before backups recorded their version.
_UNRECORDED_VERSIONS = (None, "", "unknown")


def _refuse_newer_archive(recorded) -> None:
    """Refuse a backup made by a newer Celerp than this one: an older copy cannot
    know that backup's schema or data. Legacy backups that never recorded a version
    restore; a recorded version that cannot be read is refused."""
    from packaging.version import InvalidVersion
    from celerp.migrations.compatibility import is_newer_than_running, running_version
    if recorded in _UNRECORDED_VERSIONS:
        return
    try:
        newer = is_newer_than_running(recorded)
    except (InvalidVersion, TypeError):
        raise Refused("error.restore_version_unreadable", recorded=repr(recorded))
    if newer:
        raise ValueError(
            f"This backup was made with Celerp {recorded}, which is newer than this copy "
            f"({running_version()}). Nothing was changed. Update Celerp, then restore it."
        )


@dataclass
class ImportMeta:
    celerp_version: str
    pg_version: str
    created_at: str
    # Modules the source system had enabled at export time. Empty for old
    # backups (pre-2026-06-04). Used by the install pass to surface
    # missing modules to the user before they reach a broken dashboard.
    enabled_modules: list[str] = field(default_factory=list)
    # The start of the URLs recorded for attachments that were kept in cloud storage and
    # are among the backup's files; None when there were none.
    cloud_attachments_url: str | None = None
    # Records lead to attachments in cloud storage that are not among the backup's files. A
    # backup that does not say so is checked again once its records are restored.
    cloud_attachments_missing: bool = False


def _pg_major(version_text: str | None) -> int | None:
    """Major PostgreSQL version from a `pg_dump`/`pg_restore --version` string like
    'pg_dump (PostgreSQL) 17.2 (Ubuntu ...)'. None if unknown/unparseable."""
    if not version_text:
        return None
    m = re.search(r"PostgreSQL\)\s+(\d+)", version_text)
    return int(m.group(1)) if m else None


def _local_pg_restore_major() -> int | None:
    """Major version of the pg_restore that will run the restore, or None if it can't be
    determined (in which case the pre-check is skipped — we never block on inability to check)."""
    import subprocess
    from celerp.services.backup import _find_pg_tool
    try:
        out = subprocess.run([_find_pg_tool("pg_restore"), "--version"], capture_output=True, timeout=5)
        return _pg_major(out.stdout.decode(errors="replace"))
    except Exception:
        return None


def _member_path(name: str) -> str:
    """An archive member's name with forward slashes. Cloud backups made on Windows by
    earlier versions name their files with backslashes. Every check and the extraction
    read this one form, so a name means the same on every operating system."""
    return name.replace("\\", "/")


def validate_archive(path: Path) -> ImportMeta:
    """Check archive structure and read meta.json.

    Raises ValueError on invalid archive or version incompatibility.
    """
    if not tarfile.is_tarfile(str(path)):
        raise Refused("error.restore_not_backup")

    with tarfile.open(str(path), "r:gz") as tar:
        names = tar.getnames()

        if "database.dump" not in names:
            raise Refused("error.restore_incomplete")
        if "meta.json" not in names:
            raise Refused("error.restore_incomplete")

        # Security: check for path traversal.
        for name in map(_member_path, names):
            if name.startswith("/") or ".." in name:
                raise Refused("error.restore_unsafe")

        meta_file = tar.extractfile("meta.json")
        if meta_file is None:
            raise Refused("error.restore_damaged")
        meta_data = json.loads(meta_file.read())

    modules = meta_data.get("enabled_modules")
    if modules is None:
        modules = []
    if not isinstance(modules, list) or not all(isinstance(name, str) for name in modules):
        raise Refused("backup.err_meta_enabled_modules_invalid")
    try:
        for name in modules:
            _validate_name_chars(name)
    except ModuleImportError as exc:
        raise Refused("backup.err_meta_module_name_invalid", reason=as_refusal(exc.detail)) from exc

    meta = ImportMeta(
        celerp_version=meta_data.get("celerp_version") or "unknown",
        pg_version=meta_data.get("pg_version", "unknown"),
        created_at=meta_data.get("created_at", "unknown"),
        enabled_modules=modules,
        cloud_attachments_url=meta_data.get("cloud_attachments_url"),
        cloud_attachments_missing=bool(meta_data.get("cloud_attachments_missing")),
    )

    # PostgreSQL forward-compatibility: pg_restore cannot read a backup made by a NEWER
    # pg_dump. Fail early with an actionable message instead of the cryptic
    # "unsupported version (1.16) in file header" pg_restore emits mid-restore. Only block
    # when we can affirmatively determine backup_major > local_major; if either version is
    # unknown we skip the pre-check and let pg_restore decide.
    backup_major = _pg_major(meta.pg_version)
    local_major = _local_pg_restore_major()
    if backup_major is not None and local_major is not None and backup_major > local_major:
        raise Refused("error.restore_pg_newer", backup=backup_major, local=local_major)

    _refuse_newer_archive(meta_data.get("celerp_version"))
    return meta


async def _dispose_engine() -> None:
    """Dispose the SQLAlchemy engine connection pool before pg_restore."""
    try:
        from celerp.db import engine as _engine
        await _engine.dispose()
        log.info("Connection pool disposed before pg_restore")
    except Exception as pool_exc:
        log.warning("Pool dispose failed (non-fatal): %s", pool_exc)


async def _run_restore_script(script: Path, database_url: str) -> None:
    """Replace the database with the staged restore script off the event loop (blocking subprocess)."""
    import asyncio
    from celerp.services.backup import run_restore_script
    await asyncio.to_thread(run_restore_script, script, database_url)


async def _reconcile_schema() -> None:
    """Bring the restored database up to the current schema; raises on failure.

    A restored dump can be stamped behind (or ahead of) its actual DDL - a
    develop-origin source database, for example - and raw ``alembic upgrade head``
    then re-applies DDL that already exists and dies on DuplicateColumn, leaving the
    schema stale while the running code queries newer columns. Run the same
    stamp-repair walker, grants, and develop-to-release reconcile the CLI's
    ``celerp migrate`` uses. With a stale schema every data read fails, so a failure
    here fails the recovery.
    """
    import asyncio
    from celerp.config import settings

    def _sync() -> None:
        from celerp.cli import (
            _apply_migrations,
            _migration_lock,
            _post_migration_grants,
            _reconcile_after_migrate,
        )
        # Serialize under the shared migration advisory lock, the same one
        # `celerp migrate`/`celerp start` hold, so a restore reconcile cannot
        # run concurrently with a service migration or a second restore.
        with _migration_lock(settings.database_url):
            _apply_migrations(settings.database_url)
            _post_migration_grants(settings.database_url)
            _reconcile_after_migrate(settings.database_url)

    try:
        await asyncio.to_thread(_sync)
    except Exception as exc:
        raise RuntimeError(t("error.restore_schema_update", detail=exc)) from exc
    log.info("Schema reconcile completed after pg_restore")


def _is_protected_module_dir(
    module_root: Path,
    name: str,
    protected_names: frozenset[str],
) -> bool:
    """Whether *name* identifies a current first-party directory on this filesystem."""
    if name in protected_names:
        return True

    candidate = module_root / name
    if not candidate.exists():
        return False

    for protected_name in protected_names:
        protected = module_root / protected_name
        if not protected.exists():
            continue
        try:
            if candidate.samefile(protected):
                return True
        except OSError:
            continue
    return False


RESTORE_NOTICE_FILE = "restore-notice.json"
# The outcome of a recovery that failed after it started, kept for the installation
# owner's first signed-in page: every session ended with it (take_recovery_failure).
RECOVERY_FAILURE_FILE = "recovery-failure.json"


# Response header on a whole-installation restore that ended every session, so the
# UI drops the browser's session cookies.
SESSION_ENDED_HEADER = "X-Session-Ended"  # also read by _recoveryAnswered in ui/components/shell.py


def missing_modules_sentence(missing: list[str]) -> str:
    """The one user-facing sentence for modules the source had but this install lacks."""
    names = ", ".join(str(m) for m in missing)
    return (
        f"{len(missing)} module(s) enabled on the source are not installed on this "
        f"server: {names}. Those features stay unavailable until the module packages "
        f"are installed."
    )


RECOVERY_STAGING_DIR = "recovery-staging"
RECOVERY_SAFETY_DIR = "recovery-safety"
# Present from the first change to the installation until the recovery finishes or is undone.
RECOVERY_MARKER = "recovery-in-progress.json"
# Connections a finished recovery could not end yet (disconnect_outstanding).
OUTSTANDING_DISCONNECTS_FILE = "disconnects-outstanding.json"
OUTSTANDING_DISCONNECTS_INTERVAL_S = 60
# An archive restored without a safety archive, kept until its recovery finishes.
UNFINISHED_RECOVERY_ARCHIVE = "unfinished-recovery.celerp-backup"
# Safety archives kept in RECOVERY_SAFETY_DIR; older ones are removed.
SAFETY_KEEP = 3
# How long a recovery staged without a safety archive waits for the owner to continue.
CONFIRMATION_TTL = timedelta(minutes=15)
# A staging directory with no pending confirmation is an interrupted recovery once
# it is this old.
_ABANDONED_STAGING_AGE = timedelta(days=1)

_STAGED_ARCHIVE = "archive.celerp-backup"
_STAGED_DUMP = "database.dump"
_STAGED_SCRIPT = "restore.sql"
_STAGED_FILES = "files"
_STAGED_RECORD = "staged.json"
_PENDING_RECORD = "pending.json"
_STAGING_ID = re.compile(r"[0-9a-f]{32}")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _reason(exc: Exception) -> str:
    """The failure as a person reads it: a file error names its folders as written,
    not as Python quotes them (doubled backslashes on Windows)."""
    if isinstance(exc, OSError) and exc.strerror:
        if exc.filename is None:
            return exc.strerror
        if exc.filename2 is None:
            return f"{exc.strerror}: {exc.filename}"
        return f"{exc.strerror}: {exc.filename} -> {exc.filename2}"
    return str(exc) or repr(exc)


def _rename(src: Path, dst: Path) -> None:
    """Same-filesystem rename used for every root swap and roll-back."""
    os.rename(src, dst)


@dataclass
class PreparedRecovery:
    """A recovery archive staged under data_dir and checked, ready to commit.

    ``files`` maps every staged file (relative to the staging directory) to its size.
    """
    id: str
    root: Path
    digest: str
    meta: ImportMeta
    files: dict[str, int]

    @property
    def archive(self) -> Path:
        return self.root / _STAGED_ARCHIVE

    @property
    def dump(self) -> Path:
        return self.root / _STAGED_DUMP

    @property
    def script(self) -> Path:
        return self.root / _STAGED_SCRIPT


@dataclass
class SafetyResult:
    ok: bool
    path: Path | None = None
    error: str | None = None


def _staging_root() -> Path:
    from celerp.config import settings
    return settings.data_dir / RECOVERY_STAGING_DIR


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def _remove_staging(root: Path) -> None:
    shutil.rmtree(root, ignore_errors=True)


def _purge_expired_staging() -> None:
    """Remove staged recoveries whose confirmation expired or that were abandoned."""
    staging = _staging_root()
    if not staging.is_dir():
        return
    now = _now()
    for root in staging.iterdir():
        try:
            pending = root / _PENDING_RECORD
            if pending.exists():
                expired = datetime.fromisoformat(json.loads(pending.read_text())["expires_at"]) <= now
            else:
                modified = datetime.fromtimestamp(root.stat().st_mtime, timezone.utc)
                expired = now - modified > _ABANDONED_STAGING_AGE
        except (OSError, ValueError, KeyError):
            expired = True
        if expired:
            _remove_staging(root)


def _staged_files(root: Path) -> dict[str, int]:
    files = root / _STAGED_FILES
    out = {_STAGED_DUMP: (root / _STAGED_DUMP).stat().st_size}
    for p in files.rglob("*"):
        if p.is_file():
            out[str(p.relative_to(root))] = p.stat().st_size
    return out


def _stage_members(archive: Path, root: Path) -> None:
    """Extract the dump and every restore-owned file into *root*, refusing unsafe entries."""
    from celerp.config import settings
    from celerp.modules.loader import first_party_names
    from celerp.services.backup_export import restore_roots

    keys = set(restore_roots())
    files = root / _STAGED_FILES
    for key in keys:
        (files / key).mkdir(parents=True, exist_ok=True)
    files_root = files.resolve()
    protected = first_party_names()
    module_root = settings.data_dir / "modules"
    with tarfile.open(str(archive), "r:gz") as tar:
        for member in tar.getmembers():
            if member.name == "meta.json" or member.isdir():
                continue
            if not member.isfile():
                raise Refused("error.restore_unsafe")
            if member.name == _STAGED_DUMP:
                dest = root / _STAGED_DUMP
            else:
                parts = PurePosixPath(_member_path(member.name)).parts
                if parts[0] not in keys:
                    continue
                if len(parts) < 2:
                    raise Refused("error.restore_unsafe")
                if parts[0] == "modules" and _is_protected_module_dir(module_root, parts[1], protected):
                    # Bundled module directories belong to the application, not the backup.
                    continue
                dest = files.joinpath(*parts)
                if not dest.resolve().is_relative_to(files_root):
                    raise Refused("error.restore_unsafe")
            dest.parent.mkdir(parents=True, exist_ok=True)
            src = tar.extractfile(member)
            if src is None:
                raise Refused("error.restore_damaged")
            with src, dest.open("wb") as out:
                shutil.copyfileobj(src, out)
    if not (root / _STAGED_DUMP).is_file():
        raise Refused("error.restore_incomplete")


def _refuse_unrecorded_history(dump: Path) -> None:
    """ValueError for a dump whose migration history is missing or names a revision this
    copy does not have: its schema can then only be guessed, and a wrong guess fails the
    recovery after the installation has been replaced. A Celerp install records its
    history from its first start."""
    from alembic.script import ScriptDirectory
    from alembic.util import CommandError
    from celerp.alembic_config import build_alembic_config
    from celerp.services.backup import recorded_migrations
    revisions = recorded_migrations(dump)
    if not revisions:
        raise Refused("system_recovery.no_migration_history")
    script = ScriptDirectory.from_config(build_alembic_config())
    for revision in revisions:
        try:
            known = script.get_revision(revision) is not None
        except CommandError:
            known = False
        if not known:
            raise Refused("system_recovery.unknown_migration", revision=revision)


def _prepare_sync(path: Path) -> PreparedRecovery:
    from celerp.config import settings
    from celerp.services.backup import check_backup_dump, write_restore_script
    _purge_expired_staging()
    meta = validate_archive(path)
    staging_id = uuid.uuid4().hex
    root = _staging_root() / staging_id
    root.mkdir(parents=True)
    try:
        shutil.copyfile(path, root / _STAGED_ARCHIVE)
        digest = _sha256(root / _STAGED_ARCHIVE)
        _stage_members(root / _STAGED_ARCHIVE, root)
        check_backup_dump(root / _STAGED_DUMP, settings.database_url)
        _refuse_unrecorded_history(root / _STAGED_DUMP)
        try:
            write_restore_script(root / _STAGED_DUMP, root / _STAGED_SCRIPT)
        except RuntimeError as exc:
            raise Refused("backup.err_file_damaged", reason=str(exc)) from exc
        prepared = PreparedRecovery(id=staging_id, root=root, digest=digest, meta=meta,
                                    files=_staged_files(root))
        (root / _STAGED_RECORD).write_text(json.dumps({
            "digest": digest, "meta": asdict(meta), "files": prepared.files,
        }))
        return prepared
    except BaseException:
        _remove_staging(root)
        raise


async def prepare_recovery(path: Path) -> PreparedRecovery:
    """Stage and check a recovery archive before anything is changed.

    Validates the archive, copies it under data_dir and records its sha256, and
    extracts the database dump and every restore-owned file into a staging
    directory on the installation's filesystem, refusing links, devices and paths
    outside the restore roots, then writes the script that restores the dump
    (``backup.write_restore_script``), which reads all of its data. Raises ValueError
    for an archive that cannot be restored, including a dump holding objects a Celerp
    backup does not (``check_backup_dump``) or one that cannot be read; nothing is left
    staged on failure.
    """
    import asyncio
    return await asyncio.to_thread(_prepare_sync, path)


def _load_prepared(root: Path) -> PreparedRecovery:
    record = json.loads((root / _STAGED_RECORD).read_text())
    return PreparedRecovery(id=root.name, root=root, digest=record["digest"],
                            meta=ImportMeta(**record["meta"]), files=record["files"])


def _keep_newest_safety_archives(safety_dir: Path) -> None:
    for old in sorted(safety_dir.glob("pre-recovery-*.celerp-backup"))[:-SAFETY_KEEP]:
        old.unlink(missing_ok=True)


async def make_safety_archive() -> SafetyResult:
    """Archive the whole current installation into data_dir/recovery-safety. Never raises.

    Uses the canonical full exporter, then re-validates the archive: one that does not
    validate is no safety archive. The newest SAFETY_KEEP archives are kept.
    """
    import asyncio
    from celerp.config import settings
    from celerp.services import backup_export

    partial: Path | None = None
    try:
        # Files in cloud storage stay where they are: a restore does not touch them, and copying
        # them all would hold everyone's writes for as long as that takes.
        exported = await backup_export.export_full(cloud_files=False)
        try:
            await asyncio.to_thread(validate_archive, exported)
            safety_dir = settings.data_dir / RECOVERY_SAFETY_DIR
            safety_dir.mkdir(parents=True, exist_ok=True)
            final = safety_dir / f"pre-recovery-{_now():%Y%m%dT%H%M%S%fZ}.celerp-backup"
            partial = final.with_name(final.name + ".partial")
            await asyncio.to_thread(shutil.move, exported, partial)
            partial.replace(final)
        finally:
            exported.unlink(missing_ok=True)
        _keep_newest_safety_archives(safety_dir)
        log.info("Safety archive saved: %s", final)
        return SafetyResult(ok=True, path=final)
    except Exception as exc:
        if partial is not None:
            partial.unlink(missing_ok=True)
        log.warning("Safety archive failed: %s", exc)
        return SafetyResult(ok=False, error=_reason(exc))


async def _cloud_safety_snapshot() -> None:
    """An optional extra safety copy in the cloud, when a cloud key is configured."""
    from celerp.config import settings
    from celerp.services import backup_repo
    if not settings.backup_encryption_key or settings.cloud_disconnected:
        return
    result = await backup_repo.run_snapshot(label="pre-recovery")
    if not result.ok:
        log.warning("Cloud safety snapshot failed (the local safety archive was made): %s", result.error)


def _verify_staged(prepared: PreparedRecovery) -> None:
    if _staged_files(prepared.root) != prepared.files:
        raise RuntimeError("The staged recovery files changed before they could be put in place.")


def _swap_roots(prepared: PreparedRecovery) -> None:
    """Replace each restore-owned root with its staged root by same-filesystem renames.

    Bundled module directories are moved back into the new module root. On any
    failure every root already swapped is put back as it was, then the error is raised.
    """
    from celerp.modules.loader import first_party_names
    from celerp.services.backup_export import restore_roots

    _verify_staged(prepared)
    protected = first_party_names()
    old = prepared.root / "old"
    old.mkdir(exist_ok=True)
    swapped: list[tuple[str, Path, bool]] = []
    try:
        for key, dest in restore_roots().items():
            existed = dest.exists() or dest.is_symlink()
            if existed:
                _rename(dest, old / key)
            swapped.append((key, dest, existed))
            dest.parent.mkdir(parents=True, exist_ok=True)
            _rename(prepared.root / _STAGED_FILES / key, dest)
            if key == "modules" and existed:
                for entry in sorted((old / key).iterdir()):
                    if _is_protected_module_dir(old / key, entry.name, protected):
                        _rename(entry, dest / entry.name)
    except Exception:
        _roll_back_roots(prepared.root, swapped, protected)
        raise


def _roll_back_roots(root: Path, swapped: list[tuple[str, Path, bool]], protected: frozenset[str]) -> None:
    discard = root / "discard"
    discard.mkdir(exist_ok=True)
    for key, dest, existed in reversed(swapped):
        try:
            if key == "modules" and existed and dest.is_dir():
                for entry in sorted(dest.iterdir()):
                    kept = root / "old" / key / entry.name
                    if _is_protected_module_dir(dest, entry.name, protected) and not kept.exists():
                        _rename(entry, kept)
            if dest.exists():
                _rename(dest, discard / key)
            if existed:
                _rename(root / "old" / key, dest)
        except Exception:
            log.exception("Could not put back %s after a failed recovery", dest)


def _apply_modules(modules: list[str]) -> bool:
    """Make the enabled modules exactly *modules*; returns True when a restart was scheduled."""
    from celerp.config import replace_enabled_modules
    if not replace_enabled_modules(modules):
        log.info("Enabled modules unchanged - skipping restart")
        return False
    from celerp.modules.requirements import schedule_restart
    return schedule_restart()


def _missing_module_warnings(modules: list[str]) -> list[str]:
    try:
        from celerp.modules.audit import audit_missing_modules
        missing = audit_missing_modules(modules)
    except Exception as audit_exc:
        log.warning("Module audit failed (non-fatal): %s", audit_exc)
        return []
    if not missing:
        return []
    log.warning("Recovery enabled %d modules that are not installed on this server: %s",
                len(missing), missing)
    return [missing_modules_sentence(missing)]


def _missing_attachment_warnings(meta: ImportMeta) -> list[str]:
    return [t("backup.s3_attachments_missing")] if meta.cloud_attachments_missing else []


def _write_restore_notice(warnings: list[str], safety_archive: str | None,
                          restart_scheduled: bool) -> None:
    """Persist a one-shot restore notice for the installation owner's next signed-in page.

    The post-restore restart can replace the page that showed the result (the
    desktop shell reloads the window to the respawned server), so the outcome and
    any warnings must survive it. The login page, which anyone can open, only says
    that a backup was restored; the warnings and the safety copy's path wait for
    the owner, whose page shows and then clears this file.
    """
    try:
        _write_durably(_restore_notice_path(), {
            "warnings": warnings,
            "safety_archive": safety_archive,
            "restart_scheduled": restart_scheduled,
        })
    except Exception as exc:
        log.warning("Could not write restore notice: %s", exc)


async def _current_erasures() -> list[str]:
    """The Shopify customers erased on this installation, as the recovery marker carries them
    into the replacement."""
    from celerp.connectors.shopify_compliance import erased_customers
    from celerp.db import get_session_ctx
    async with get_session_ctx() as session:
        return await erased_customers(session)


async def _current_connectors() -> list[dict]:
    """Every connector of the installation, as the recovery marker records it to revoke."""
    import sqlalchemy as sa

    from celerp.db import get_session_ctx
    from celerp.models.connector_config import ConnectorConfig

    async with get_session_ctx() as session:
        configs = (await session.scalars(
            sa.select(ConnectorConfig).order_by(ConnectorConfig.id))).all()
        return [{"company_id": str(c.company_id), "connector": c.connector,
                 "webhook_ids": list(c.webhook_ids or []), "revision": None} for c in configs]


async def _reconcile_connectors() -> None:
    """Revoke the remote state of every connector the recovery marker still lists.

    The replacement discards every local connector config, so none may leave a live
    relay credential or store webhook behind. Each connector is attempted whatever
    happened to the others. The revision a disconnect is sent for is in the marker
    before the request leaves, so a retry after a lost response disconnects that same
    connection; a connection that changed since is read afresh. A connector leaves the
    marker only once its remote state is confirmed gone. One still listed after this never
    stops the recovery: a service that does not answer must not keep the books closed.
    """
    from celerp.connectors.remote_state import (
        ConnectorRemoteStateChangedError,
        connection_revision,
        revoke_connector_remote_state,
    )

    state = json.loads(_marker_path().read_text())
    for _ in range(2):
        for entry in list(state["connectors"]):
            try:
                if entry["revision"] is None:
                    entry["revision"] = await connection_revision(entry["connector"])
                    _write_marker(state)
                if entry["revision"] is not None:
                    await revoke_connector_remote_state(
                        entry["company_id"], entry["connector"],
                        webhook_ids=entry["webhook_ids"], revision=entry["revision"])
            except ConnectorRemoteStateChangedError:
                entry["revision"] = None
                _write_marker(state)
                continue
            except Exception:
                log.warning("Connector %s could not be disconnected", entry["connector"], exc_info=True)
                continue
            state["connectors"].remove(entry)
            _write_marker(state)


def _outstanding_path() -> Path:
    from celerp.config import settings
    return settings.data_dir / OUTSTANDING_DISCONNECTS_FILE


def _outstanding_disconnects() -> list[dict]:
    """The connections a finished recovery left to end, as its marker recorded them."""
    try:
        return json.loads(_outstanding_path().read_text())
    except FileNotFoundError:
        return []


def _write_outstanding(entries: list[dict]) -> None:
    if entries:
        _write_durably(_outstanding_path(), entries)
    else:
        _outstanding_path().unlink(missing_ok=True)


def _outstanding_warnings() -> list[str]:
    """What the owner is told about connections the recovery could not end; empty when none."""
    from celerp.connectors.registry import service_name
    names = sorted({service_name(e["connector"]) for e in _outstanding_disconnects()})
    return [t("error.restore_disconnect_failed", names=", ".join(names))] if names else []


async def disconnect_outstanding() -> None:
    """Try once to end the connections a finished recovery could not. Nothing is sent
    without a Connect session, which the relay requires. A service connected again since
    is left alone: its new connection replaced the old one at the relay."""
    import sqlalchemy as sa

    from celerp.connectors.ownership import connector_maintenance_guard
    from celerp.connectors.remote_state import (
        ConnectorRemoteStateChangedError,
        connection_revision,
        revoke_connector_remote_state,
    )
    from celerp.db import get_session_ctx
    from celerp.gateway.state import get_session_token
    from celerp.models.connector_config import ConnectorConfig

    if not get_session_token() or not _outstanding_disconnects():
        return
    async with connector_maintenance_guard():
        async with get_session_ctx() as session:
            connected = set((await session.scalars(sa.select(ConnectorConfig.connector))).all())
        entries = _outstanding_disconnects()
        for entry in list(entries):
            try:
                if entry["connector"] not in connected:
                    if entry["revision"] is None:
                        entry["revision"] = await connection_revision(entry["connector"])
                        _write_outstanding(entries)
                    if entry["revision"] is not None:
                        await revoke_connector_remote_state(
                            entry["company_id"], entry["connector"],
                            webhook_ids=entry["webhook_ids"], revision=entry["revision"])
            except ConnectorRemoteStateChangedError:
                log.info("Connector %s was connected again", entry["connector"])
            except Exception:
                log.warning("Connector %s could not be disconnected", entry["connector"], exc_info=True)
                continue
            entries.remove(entry)
            _write_outstanding(entries)


async def disconnect_outstanding_loop() -> None:
    """``disconnect_outstanding`` at start and every OUTSTANDING_DISCONNECTS_INTERVAL_S after."""
    import asyncio
    while True:
        try:
            await disconnect_outstanding()
        except Exception:
            log.exception("Ending the connections left by a recovery failed; trying again later")
        await asyncio.sleep(OUTSTANDING_DISCONNECTS_INTERVAL_S)


async def _clear_restored_connector_state(session) -> None:
    """Clear the restored connections, then the queued pushes, fencing each company's
    connectors until they are connected again, each in a transaction of its own. Each locks
    every restored company first, in id order, and deletes its rows by company, then the
    install's legacy rows (its instance id, which is no company's), then any row naming
    another id (a legacy row of the install the backup came from) by a last statement no lock
    follows."""
    import sqlalchemy as sa

    from celerp.connectors.ownership import ensure_instance_id, record_connector_reset
    from celerp.models.company import Company
    from celerp.models.connector_config import ConnectorConfig, OutboundQueue
    from celerp.services.company_lock import lock_company

    connectors = set((await session.scalars(
        sa.select(ConnectorConfig.connector)
    )).all())
    connectors.update((await session.scalars(
        sa.select(OutboundQueue.connector)
    )).all())
    company_ids = sorted((await session.scalars(sa.select(Company.id))).all(), key=str)
    owners = [*map(str, company_ids), ensure_instance_id()]
    for model in (ConnectorConfig, OutboundQueue):
        await lock_company(session, *company_ids)
        for owner in owners:
            await session.execute(sa.delete(model).where(model.company_id == owner))
        if model is OutboundQueue:
            for company_id in company_ids:
                for connector in sorted(connectors):
                    record_connector_reset(session, company_id, connector)
            await session.flush()
        await session.execute(sa.delete(model).where(model.company_id.not_in(owners)))
        await session.commit()


def _failed(error: str, **kw):
    from celerp.services.backup import BackupResult
    return BackupResult(ok=False, size_bytes=0, error=error, **kw)


def _commit_failure(detail: str, safety_archive: str | None, restored: bool) -> str:
    if restored:
        return (f"System Recovery did not complete: {detail}. The installation was put back "
                f"as it was before, from the safety archive {safety_archive}; connections to "
                "other services must be connected again and everyone must sign in again.")
    saved = (f" The installation as it was before is saved in the safety archive {safety_archive}."
             if safety_archive else "")
    return f"System Recovery did not complete: {detail}.{saved} {MAINTENANCE_MESSAGE}"


MAINTENANCE_MESSAGE = ("Celerp stays unavailable until the recovery is finished; "
                       "restart Celerp to try again.")


def _marker_path() -> Path:
    from celerp.config import settings
    return settings.data_dir / RECOVERY_MARKER


def recovery_incomplete(db_url: str | None = None) -> bool:
    """Whether a destructive recovery of this database (*db_url*, else the configured one)
    started and has not finished or been undone. One of another database waits for it.

    While true the installation serves nothing but its liveness and readiness
    probes: its database, files and modules may not agree, and no session from
    before the replacement may be honoured.
    """
    from celerp.config import settings
    from celerp.db_url import database_name
    try:
        started_on = json.loads(_marker_path().read_text()).get("database")
    except FileNotFoundError:
        return False
    except ValueError:
        return True
    return started_on in (None, database_name(db_url or settings.database_url))


def recovery_running() -> bool:
    """Whether the unfinished recovery (``recovery_incomplete``) is being worked on now by
    this process, which holds writes paused for it; False when only the marker of one that
    was cut off or failed is left, which the next start resolves."""
    from celerp.services import backup_state
    return backup_state.is_active() and recovery_incomplete()


def _mark_recovery_started(target: Path, connectors: list[dict], erased: list[str]) -> None:
    """Durably record that the installation is being replaced, what *target* archive
    brings it back to a whole state if the replacement does not finish, the
    *connectors* whose remote state must be revoked before it is replaced, and the
    *erased* Shopify customers, erased again in the replacement. The marker
    records this copy's version: an older copy never finishes a newer copy's recovery;
    and the database, as only a start on that one may finish it.
    The outcome of an earlier recovery, success or failure, is dropped: what the owner
    reads after signing in is this recovery's."""
    from celerp.config import settings
    from celerp.connectors.shopify_compliance import ERASED_CUSTOMERS
    from celerp.db_url import database_name
    from celerp.migrations.compatibility import running_version
    # A connection an earlier recovery still has to end is this one's to end too.
    current = {e["connector"] for e in connectors}
    connectors = connectors + [e for e in _outstanding_disconnects() if e["connector"] not in current]
    _write_marker({"target": str(target), "connectors": connectors, ERASED_CUSTOMERS: erased,
                   "celerp_version": running_version(), "database": database_name(settings.database_url)})
    _failure_path().unlink(missing_ok=True)
    _restore_notice_path().unlink(missing_ok=True)


def _write_marker(state: dict) -> None:
    _write_durably(_marker_path(), state)


def _write_durably(path: Path, state: dict) -> None:
    """Write *state* as JSON to *path* so that it survives a crash once this returns."""
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(path.name + ".partial")
    with partial.open("w") as out:
        json.dump(state, out)
        out.flush()
        os.fsync(out.fileno())
    partial.replace(path)
    fsync_dir(path.parent, strict=True)


def _failure_path() -> Path:
    from celerp.config import settings
    return settings.data_dir / RECOVERY_FAILURE_FILE


def _keep_recovery_failure(message: str, detail: str | None = None) -> None:
    """Keep *message*, the outcome of a recovery that failed after it started, for
    the installation owner's next signed-in page. *detail* is the failure itself,
    for the start that later finishes or undoes the recovery to report again. A
    copy that cannot be kept is logged; the recovery's own result stands."""
    try:
        _write_durably(_failure_path(), {"message": message, "detail": detail})
    except OSError:
        log.exception("The outcome of the failed System Recovery could not be kept")


def recovery_failure_waiting() -> bool:
    return _failure_path().is_file()


def _take(path: Path) -> dict | None:
    """Read and remove the one-shot JSON notice at *path*; None when there is none.

    The file is claimed by an atomic rename before it is read, so of two pages
    loading at once exactly one shows it.
    """
    claimed = path.with_name(f"{path.name}.{uuid.uuid4().hex}.taken")
    try:
        os.replace(path, claimed)
    except OSError:
        return None
    try:
        notice = json.loads(claimed.read_text())
    except (OSError, ValueError):
        return None
    finally:
        claimed.unlink(missing_ok=True)
    return notice if isinstance(notice, dict) else None


def take_recovery_failure() -> str | None:
    """The kept outcome of the last recovery, when it failed after it started; read once."""
    message = (_take(_failure_path()) or {}).get("message")
    return message if isinstance(message, str) else None


def _restore_notice_path() -> Path:
    from celerp.config import settings
    return settings.data_dir / RESTORE_NOTICE_FILE


def restore_notice_waiting() -> bool:
    return _restore_notice_path().is_file()


def take_restore_notice() -> dict | None:
    """The one-shot notice of the last successful recovery (_write_restore_notice)."""
    return _take(_restore_notice_path())


def _mark_recovery_finished() -> None:
    """Clear the marker; the connections it still lists stay recorded to be ended later."""
    from celerp.config import settings
    _write_outstanding(json.loads(_marker_path().read_text())["connectors"])
    _marker_path().unlink(missing_ok=True)
    (settings.data_dir / RECOVERY_SAFETY_DIR / UNFINISHED_RECOVERY_ARCHIVE).unlink(missing_ok=True)
    fsync_dir(_marker_path().parent, strict=True)


def _keep_for_retry(prepared: PreparedRecovery) -> Path:
    """Move the staged archive out of staging so an unfinished recovery can be retried."""
    from celerp.config import settings
    safety_dir = settings.data_dir / RECOVERY_SAFETY_DIR
    safety_dir.mkdir(parents=True, exist_ok=True)
    kept = safety_dir / UNFINISHED_RECOVERY_ARCHIVE
    _rename(prepared.root / _STAGED_ARCHIVE, kept)
    return kept


async def _use_restored_attachments(session, cloud_url: str) -> None:
    """Point every record of an attachment that was kept in cloud storage at the file the
    backup restores into the local folder: the storage may be gone, or belong to another
    computer's settings. *cloud_url* is the start of the recorded URLs. A stop part way
    repeats the whole recovery."""
    import sqlalchemy as sa

    from celerp.models.company import Company
    from celerp.services.attachments import LOCAL_URL_PREFIX, text_columns
    from celerp.services.company_lock import lock_company

    companies = (await session.scalars(sa.select(Company.id))).all()
    quote = session.get_bind().dialect.identifier_preparer.quote
    for table, column, kind in await text_columns(session):
        name = quote(column)
        holding = f"WHERE strpos(CAST({name} AS text), :cloud) > 0"
        if not await session.scalar(sa.text(f"SELECT EXISTS (SELECT 1 FROM {quote(table)} {holding})"),
                                    {"cloud": cloud_url}):
            continue
        await lock_company(session, *companies)
        await session.execute(
            sa.text(f"UPDATE {quote(table)} SET {name} = CAST(replace(CAST({name} AS text), :cloud, :local) AS {kind}) "
                    f"{holding}"),
            {"cloud": cloud_url, "local": LOCAL_URL_PREFIX})
        await session.commit()  # rows of one table are held at a time


async def _replace_installation(prepared: PreparedRecovery) -> list[str]:
    """Replace the database and file roots with *prepared*'s.

    Clears the restored connectors, records the restore for Celerp Connect
    (``payments.record_recovery``), holds the statutory operations the backup left waiting
    to be sent (``scheduler.hold_unsent``), every company's governed numbering until it is
    confirmed and the recovery of its past return periods (``company_backup.written_from_copy``), and ends every session. Returns the modules
    to enable: the caller, which holds the recovery locks and the recovery marker, applies them
    (``_apply_modules``) and keeps the outcome without giving up control in between, so the
    restart they may need finds it kept.
    """
    import asyncio
    import sqlalchemy as sa
    from celerp.config import settings
    from celerp.db import get_session_ctx
    from celerp.models.company import Company
    from celerp.modules.outcome import kept_through_replacement
    from celerp.modules.registry import load_set
    from celerp.compliance import scheduler
    from celerp.services import payments, session_tracker
    from celerp.services.attachments import cloud_files_left_out
    from celerp.connectors.shopify_compliance import ERASED_CUSTOMERS, record_erased
    from celerp.services.company_backup import written_from_copy
    from celerp.services.company_lock import lock_company, locked_company

    async with kept_through_replacement():
        await _dispose_engine()
        await _run_restore_script(prepared.script, settings.database_url)
        await _reconcile_schema()
    async with get_session_ctx() as session:
        await _clear_restored_connector_state(session)
        if prepared.meta.cloud_attachments_url:
            await _use_restored_attachments(session, prepared.meta.cloud_attachments_url)
        companies = (await session.scalars(sa.select(Company.id))).all()
        # Released versions made backups without these files that do not say so.
        if not prepared.meta.cloud_attachments_missing:
            prepared.meta.cloud_attachments_missing = await cloud_files_left_out(prepared.meta.cloud_attachments_url)
        # The restored companies take online payments again, closings from before the
        # restore can no longer finish, companies it did not bring back stay closed, and
        # every payment it ever recorded is delivered again.
        await payments.record_recovery(session, companies)
        # Backups without module metadata take the set from every restored company.
        modules = prepared.meta.enabled_modules or await load_set(session)
        # No session from before the replacement stays valid; this also
        # commits the recorded restore (the connector cleanup committed on its own).
        await session_tracker.end_all_sessions(session)
    async with get_session_ctx() as session:
        # What the backup held waiting to be sent may have reached the authority since, and so
        # may later numbers of its governed series (each waits for a person to confirm it) and
        # filings or amendments of any return period that has ended (confirmed against the
        # authority's records at the next filing or amendment of the period, or recorded).
        # A Shopify customer erased after the backup was made is erased in it again, once the
        # recovery locks are released; registered first, the runtime state's lock order.
        await record_erased(session, json.loads(_marker_path().read_text()).get(ERASED_CUSTOMERS, []))
        ids = (await session.scalars(sa.select(Company.id))).all()
        await lock_company(session, *ids)
        for company_id in ids:
            company = await locked_company(session, company_id)
            company.settings = written_from_copy(company.settings or {}, prepared.meta.created_at)
        await scheduler.hold_unsent(session)
        await session.commit()
    await asyncio.to_thread(_swap_roots, prepared)
    return modules


async def _replace_from(target: Path) -> ImportMeta:
    """Replace the installation with the archive *target*, then clear the marker. The caller
    keeps the outcome at once, before it awaits anything."""
    import asyncio
    prepared = await prepare_recovery(target)
    try:
        modules = await _replace_installation(prepared)
    finally:
        await asyncio.to_thread(_remove_staging, prepared.root)
    _apply_modules(modules)
    _mark_recovery_finished()
    return prepared.meta


async def finish_incomplete_recovery() -> None:
    """At startup, bring back to a whole state an installation whose recovery did not finish.

    Replaces it with the archive the marker names: the safety archive of the
    installation as it was, or, when the owner restored without one, the archive
    being restored. On failure the marker stays and the installation stays
    unavailable; the next start tries again.
    """
    if not recovery_incomplete():
        return
    try:
        marker = json.loads(_marker_path().read_text())
        target = Path(marker["target"])
        _refuse_newer_archive(marker.get("celerp_version"))
        async with _recovery_locks():
            _report_finished_at_start(target, await _replace_from(target))
        log.info("Unfinished System Recovery completed from %s", target)
    except Exception:
        log.exception("Unfinished System Recovery could not be completed; Celerp stays unavailable")


def _report_finished_at_start(target: Path, meta: ImportMeta) -> None:
    """Keep, as the outcome of a recovery that failed or was cut off by a stop, what
    the start that just resolved it did: put the installation back, or finish
    restoring the backup."""
    try:
        detail = json.loads(_failure_path().read_text()).get("detail")
    except (OSError, ValueError, AttributeError):
        detail = None
    detail = detail or "Celerp stopped before the recovery finished"
    if target.name == UNFINISHED_RECOVERY_ARCHIVE:
        message = (f"System Recovery did not complete: {detail}. Celerp finished restoring the "
                   "backup when Celerp started again; connections to other services must be "
                   "connected again and everyone must sign in again.")
        message = " ".join([message, *_missing_attachment_warnings(meta)])
    else:
        message = _commit_failure(detail, str(target), restored=True)
    message = " ".join([message, *_outstanding_warnings()])
    _keep_recovery_failure(message, detail)


# How long the answer to a recovery waits for Celerp Connect when a restart is scheduled, which
# ends open requests about 3 seconds after it begins: the answer goes out before that.
_RECONCILE_BEFORE_RESTART_S = 2


async def commit_recovery(prepared: PreparedRecovery, safety_archive: Path | None):
    """The one destructive recovery engine; the caller holds the recovery locks.

    Under a durable recovery marker, revokes the current connectors' remote state
    (`_reconcile_connectors`), then replaces the installation (`_replace_installation`).
    A connector that could not be revoked is carried past the recovery and revoked later
    (`disconnect_outstanding`). When the replacement fails, the installation is put back
    from the safety archive; with no safety archive, or when putting it back fails too, the
    marker stays and the installation serves nothing until a start finishes the
    recovery. The staging directory is removed either way.
    """
    import asyncio
    import anyio
    from celerp.services.backup import BackupResult

    safety = str(safety_archive) if safety_archive else None
    try:
        # Marked before the first remote revoke: a revoke cannot be undone, so from here a
        # failure is a started recovery, finished or put back like any other.
        _mark_recovery_started(safety_archive or await asyncio.to_thread(_keep_for_retry, prepared),
                               await _current_connectors(), await _current_erasures())
        try:
            await _reconcile_connectors()
            modules = await _replace_installation(prepared)
            restart_scheduled = _apply_modules(modules)
        except Exception as exc:
            log.exception("System Recovery failed")
            restored = False
            if safety_archive is not None:
                try:
                    await _replace_from(safety_archive)
                    restored = True
                except Exception:
                    log.exception("The installation could not be put back from %s", safety_archive)
            detail = _reason(exc).rstrip(".")
            message = _commit_failure(detail, safety, restored)
            if restored:
                message = " ".join([message, *_outstanding_warnings()])
            # Every session has ended, or the installation stays closed until a start
            # resolves the recovery: the page that started it may never show this.
            _keep_recovery_failure(message, detail)
            return _failed(message, safety_archive=safety, session_ended=True)
        # Nothing is awaited until the outcome is kept: a restart or a lost request ends what follows.
        _mark_recovery_finished()
        warnings = (_missing_attachment_warnings(prepared.meta) + _missing_module_warnings(modules)
                    + _outstanding_warnings())
        _write_restore_notice(warnings, safety, restart_scheduled)
        # Celerp Connect learns of the restore now; until it has, no company can be reset,
        # and the reconciliation at start and every few minutes keeps trying.
        from celerp.services.payments import reconcile_payments
        try:
            with anyio.move_on_after(_RECONCILE_BEFORE_RESTART_S if restart_scheduled else None):
                await reconcile_payments()
        except Exception:
            log.warning("Online payments are reconciled later", exc_info=True)
        return BackupResult(ok=True, size_bytes=prepared.files[_STAGED_DUMP], warnings=warnings,
                            restart_scheduled=restart_scheduled, safety_archive=safety)
    finally:
        await asyncio.to_thread(_remove_staging, prepared.root)


def _start_failed(prepared: PreparedRecovery, exc: Exception):
    """The recovery locks could not be taken or the safety step broke: nothing was restored."""
    log.exception("System Recovery failed before the restore began")
    _remove_staging(prepared.root)
    return _failed(f"System Recovery did not start: {_reason(exc)}")


@asynccontextmanager
async def _recovery_locks():
    """Exclude connector work, then pause writes, for a coherent safety archive and restore;
    once writes resume, the statutory operations the restore held are shown as unanswered."""
    from celerp.compliance.scheduler import announce_unanswered
    from celerp.connectors.ownership import connector_maintenance_guard
    from celerp.services.backup_state import writes_paused
    async with connector_maintenance_guard():
        with writes_paused():
            yield
        await announce_unanswered()


@asynccontextmanager
async def _recovery_locks_on_a_replaceable_database(prepared: PreparedRecovery):
    """The recovery locks, then ValueError, before anything is changed, for a database the
    restore would not replace exactly (``backup.check_restore_target``) or a staged dump it
    can no longer restore (``backup.check_backup_dump``). Once the locks are released, the
    Shopify customers erased before or since the backup are erased again (reapply_erasures;
    while the locks are held every change is paused); what is left is finished at the next
    start."""
    import asyncio
    from celerp.config import settings
    from celerp.connectors.shopify_compliance import reapply_erasures
    from celerp.services.backup import check_backup_dump, check_restore_target
    async with _recovery_locks():
        await asyncio.to_thread(check_restore_target, settings.database_url)
        await asyncio.to_thread(check_backup_dump, prepared.root / _STAGED_DUMP, settings.database_url)
        yield
    try:
        await reapply_erasures()
    except Exception:
        log.warning("Erasing Shopify customers after System Recovery failed", exc_info=True)


def _restore_tools_missing():
    """The failed result when the database restore tools cannot be found, before anything is changed."""
    from celerp.services.backup import restore_tools
    try:
        restore_tools()
    except RuntimeError as exc:
        log.error("System Recovery refused: %s", exc)
        return _failed(f"System Recovery did not start: {exc}")
    return None


async def _prepare_or_fail(path: Path):
    """(prepared, None) or (None, failed result) for an archive that cannot be restored."""
    missing = _restore_tools_missing()
    if missing is not None:
        return None, missing
    try:
        return await prepare_recovery(path), None
    except ValueError as exc:
        log.error("Recovery archive refused: %s", exc)
        return None, _failed(str(exc))
    except Exception as exc:
        log.exception("Recovery archive could not be staged")
        return None, _failed(f"The backup could not be prepared for restoring: {_reason(exc)}")


async def run_recovery(path: Path):
    """System Recovery from a .celerp-backup: replaces the whole installation.

    The archive is staged and checked first; then, holding the recovery locks and with
    the database checked, a local safety archive of the current installation is made
    and checked like the archive before anything is overwritten. When no safety archive can
    be made, or the one made fails its check, nothing is changed: the result has
    ``needs_confirmation`` and the staged recovery waits CONFIRMATION_TTL for
    ``continue_recovery``.
    """
    prepared, failure = await _prepare_or_fail(path)
    if failure is not None:
        return failure
    try:
        async with _recovery_locks_on_a_replaceable_database(prepared):
            safety = await make_safety_archive()
            if safety.ok:
                try:
                    _remove_staging((await prepare_recovery(safety.path)).root)
                except Exception as exc:
                    log.warning("Safety archive %s failed its check: %s", safety.path, exc)
                    reason = refusal_detail(exc) if isinstance(exc, ValueError) else _reason(exc)
                    safety = SafetyResult(ok=False, error=t("backup.err_safety_restore_failed", reason=reason))
            if safety.ok:
                await _cloud_safety_snapshot()
                return await commit_recovery(prepared, safety.path)
    except Exception as exc:
        return _start_failed(prepared, exc)

    expires_at = _now() + CONFIRMATION_TTL
    (prepared.root / _PENDING_RECORD).write_text(json.dumps({
        "digest": prepared.digest, "expires_at": expires_at.isoformat(),
    }))
    detail = (safety.error or "").rstrip(".")
    return _failed(t("system_recovery.safety_failed", detail=detail), needs_confirmation=True,
                   confirmation_id=prepared.id, archive_digest=prepared.digest)


async def continue_recovery(confirmation_id: str, digest: str):
    """Restore a staged recovery without a safety archive, on the owner's explicit confirmation.

    The confirmation must name the staged recovery and the sha256 of its staged
    archive, within CONFIRMATION_TTL; the staged archive must still have that digest.
    """
    import asyncio
    if not isinstance(confirmation_id, str) or not _STAGING_ID.fullmatch(confirmation_id):
        return _failed("This recovery is not available. Start the recovery again.")
    root = _staging_root() / confirmation_id
    pending_path = root / _PENDING_RECORD
    try:
        pending = json.loads(pending_path.read_text())
        expires_at = datetime.fromisoformat(pending["expires_at"])
    except (OSError, ValueError, KeyError):
        return _failed("This recovery is not available. Start the recovery again.")
    if _now() >= expires_at:
        _remove_staging(root)
        return _failed("The confirmation to restore without a safety copy has expired. "
                       "Start the recovery again.")
    if digest != pending["digest"]:
        return _failed("This confirmation does not match the staged backup.")
    try:
        prepared = _load_prepared(root)
        intact = prepared.digest == digest and await asyncio.to_thread(_sha256, prepared.archive) == digest
    except (OSError, ValueError, KeyError, TypeError):
        intact = False
    if not intact:
        _remove_staging(root)
        return _failed("The staged backup changed after it was checked. Start the recovery again.")
    missing = _restore_tools_missing()
    if missing is not None:
        return missing
    # The confirmation is used once.
    pending_path.unlink()
    try:
        async with _recovery_locks_on_a_replaceable_database(prepared):
            return await commit_recovery(prepared, None)
    except Exception as exc:
        return _start_failed(prepared, exc)


async def bootstrap_recovery(path: Path):
    """Restore into an installation with no users yet: nothing to protect, so no safety archive."""
    prepared, failure = await _prepare_or_fail(path)
    if failure is not None:
        return failure
    try:
        async with _recovery_locks_on_a_replaceable_database(prepared):
            return await commit_recovery(prepared, None)
    except Exception as exc:
        return _start_failed(prepared, exc)
