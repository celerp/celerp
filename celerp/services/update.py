# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Self-update for pip installs run by `celerp start`.

The API decides whether an update is available and whether this install can
install it; the supervisor (`celerp start`) does the install, because the API
and UI must be stopped while packages change. The two talk through the restart
sentinel: an empty sentinel is a plain restart, `update <version>` is a request
to update. Every step is recorded in `update_state.json` in the config dir first,
so a supervisor killed mid-update finishes or undoes it on the next start.

The installed environment is never changed: the new release is installed into
its own directory and switched to only after it migrated and started
(`celerp.runtime`). An undo therefore only has to restore the database.

`run_update` owns the order of the steps and the undo rules; `Steps` does the
work. Tests drive `run_update` with fake steps; the supervisor uses
`SupervisorSteps`.
"""

from __future__ import annotations

import json
import logging
import os
import asyncio
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from datetime import datetime, timezone
from importlib import metadata
from pathlib import Path
from typing import Callable

from packaging.version import InvalidVersion, Version

from celerp import runtime

log = logging.getLogger(__name__)

STATE_FILE = "update_state.json"
_UPDATE_PREFIX = "update "
_MIN_PIP = Version("22.2")  # first release with `install --dry-run --report`
CHECK_TIMEOUT_SECONDS = 120
VERIFY_TIMEOUT_SECONDS = 120
STEP_TIMEOUT_SECONDS = 1800  # pip or a migration that has not finished by now is stuck, not slow
WINDOW_START_HOUR = 3
WINDOW_END_HOUR = 5

# Outcomes recorded in last_result["outcome"].
OK = "ok"
FAILED = "failed"            # nothing changed, or packages put back before the database changed
ROLLED_BACK = "rolled_back"  # the new version failed after the database changed; database and packages restored
ROLLBACK_FAILED = "rollback_failed"  # the database could not be restored; Celerp stays stopped until it is

# Why an attempt did not install, as recorded in last_result["reason"]. Error
# detail goes to the log only, except why the database could not be backed up for
# a rollback, which last_result["detail"] keeps for the install owner.
# Why an update did not go ahead; each code is the message ``update.reason.<code>``.
REASON_CODES = ("backup_failed", "install_failed", "migrate_failed", "verify_failed", "interrupted", "fiscal_held")
# How long the fiscal check of a staged release may run before the update is held.
GATE_TIMEOUT_SECONDS = 600


def reason_key(code: str) -> str:
    return f"update.reason.{code if code in REASON_CODES else 'unknown'}"


def reason_text(code: str) -> str:
    from ui.i18n import t
    return t(reason_key(code), "en")


class UpdateError(RuntimeError):
    """A step failed, or an update cannot go ahead."""


class UpdateStateError(UpdateError):
    """update_state.json exists but cannot be read. Nothing updates, and
    `celerp start` refuses to run, until it is repaired or removed."""


# ── Paths and state ───────────────────────────────────────────────────────────


def config_dir() -> Path:
    from celerp.config import config_path
    return config_path().parent


def sentinel_path() -> Path:
    from celerp.routers.system import _restart_sentinel_path
    return _restart_sentinel_path()


def dump_path() -> Path:
    """The database dump kept from the last update attempt."""
    return config_dir() / "backups" / "pre-update.dump"


def lock_path() -> Path:
    """Held by whichever process may update: a running `celerp start` or `celerp upgrade`."""
    return config_dir() / "update.lock"


def read_state() -> dict:
    """The update state; {} when there is none. Raises UpdateStateError when the
    file exists but cannot be read, so an unreadable record of an unfinished
    update is never taken for no update at all."""
    path = config_dir() / STATE_FILE
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise UpdateStateError(f"{path} cannot be read ({exc.__class__.__name__}); "
                               "repair or remove it") from exc
    if not isinstance(state, dict):
        raise UpdateStateError(f"{path} does not hold an update record; repair or remove it")
    pending = state.get("in_progress")
    if "in_progress" in state and not (isinstance(pending, dict)
                                       and all(isinstance(pending.get(k), str) for k in ("from", "to", "step"))):
        raise UpdateStateError(f"{path} records an unfinished update without its versions and step; "
                               "repair or remove it")
    return state


def write_state(state: dict) -> None:
    from celerp.config_store import atomic_write_text

    path = config_dir() / STATE_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(str(path), json.dumps(state, indent=2, sort_keys=True))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ── Versions and blockers ─────────────────────────────────────────────────────


def installed_version() -> str:
    """The version of the release this process runs."""
    try:
        return metadata.version("celerp")
    except metadata.PackageNotFoundError:
        return "0.0.0+dev"


def is_dev_build(version: str) -> bool:
    return ".dev" in version or "+dev" in version or version.startswith("0.0.0")


def validate_target(version: str) -> str:
    """A release version string safe to pass to pip, or UpdateError."""
    try:
        parsed = Version(version.strip())
    except (InvalidVersion, AttributeError) as exc:
        raise UpdateError(f"not a release version: {version!r}") from exc
    if parsed.local or parsed.is_devrelease:
        raise UpdateError(f"not a release version: {version!r}")
    return str(parsed)


def _pip_blocker() -> str | None:
    try:
        pip_version = Version(metadata.version("pip"))
    except metadata.PackageNotFoundError:
        return "pip_missing"
    except InvalidVersion:
        return "pip_old"
    return "pip_old" if pip_version < _MIN_PIP else None


# The blockers that also stop `celerp upgrade` (the rest only concern the in-app update).
PIP_BLOCKERS = ("pip_missing", "pip_old", "not_writable")

# Every reason the update card can show (`shell.update_blocked_<code>`): the
# blockers, "administrator" for everyone but the install owner, and the refusals
# a person can get from asking for an update.
CARD_REASONS = ("channel", "dev_build", "unsupervised", *PIP_BLOCKERS, "container",
                "administrator", "in_progress", "check_failed", "current")


def self_update_blockers() -> list[str]:
    """Reasons this install cannot update itself, as codes the card translates
    (`shell.update_blocked_<code>`). Empty means it can."""
    blockers = []
    if os.environ.get("CELERP_INSTALL_CHANNEL", "pypi") != "pypi":
        blockers.append("channel")
    if is_dev_build(installed_version()):
        blockers.append("dev_build")
    from celerp.config import is_supervised
    if not is_supervised():
        blockers.append("unsupervised")
    pip = _pip_blocker()
    if pip:
        blockers.append(pip)
    if not os.access(config_dir(), os.W_OK):  # new releases are installed under it
        blockers.append("not_writable")
    if Path("/.dockerenv").exists() or Path("/run/.containerenv").exists():
        blockers.append("container")
    return blockers


def available_update(timeout: float = CHECK_TIMEOUT_SECONDS) -> str | None:
    """The celerp version pip would install as an upgrade, or None when current.

    pip resolves the full dependency set, so a release that cannot install on
    this Python or platform is never offered; yanked and pre-releases are
    skipped and PIP_INDEX_URL / PIP_FIND_LINKS are honoured. An error or a
    timeout raises UpdateError, so callers say "could not check", never guess.
    """
    try:
        result = _python("-m", "pip", "install", "--upgrade", "--dry-run", "--quiet",
                         "--disable-pip-version-check", "--report", "-", "celerp", timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        log.warning("update check failed: %s", exc)
        raise UpdateError("could not reach the package index") from exc
    if result.returncode != 0:
        log.warning("update check failed: %s", result.stderr.strip()[-500:])
        raise UpdateError("could not reach the package index")
    try:
        report = json.loads(result.stdout)
    except ValueError as exc:
        raise UpdateError("the package index gave no answer") from exc
    for item in report.get("install", []):
        meta = item.get("metadata", {})
        if meta.get("name", "").lower() == "celerp":
            try:
                newer = Version(meta.get("version", "")) > Version(installed_version())
            except InvalidVersion as exc:
                raise UpdateError("the package index gave no answer") from exc
            return meta["version"] if newer else None
    return None


# ── Requests (API side) ───────────────────────────────────────────────────────


def requested_target(sentinel_text: str) -> str | None:
    """The version an `update <version>` sentinel asks for; None for a plain restart."""
    text = sentinel_text.strip()
    if not text.startswith(_UPDATE_PREFIX):
        return None
    return validate_target(text[len(_UPDATE_PREFIX):])


def update_in_progress() -> bool:
    try:
        if read_state().get("in_progress"):
            return True
    except UpdateStateError:
        return True
    try:
        return requested_target(sentinel_path().read_text(encoding="utf-8")) is not None
    except (OSError, UpdateError):
        return False


def request_update(target: str) -> None:
    """Ask the supervisor to update to `target` at the next API restart.

    The caller then restarts the API (`_send_sigterm`), which keeps the content.
    """
    path = sentinel_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_UPDATE_PREFIX + validate_target(target), encoding="utf-8")


def auto_enabled() -> bool:
    from celerp.config import read_config
    return bool(read_config().get("updates", {}).get("auto", True))


def in_install_window(now_utc: datetime, tz_name: str | None) -> bool:
    """True between 03:00 and 05:00 in `tz_name` (UTC when unset or unknown)."""
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    try:
        tz = ZoneInfo(tz_name) if tz_name else timezone.utc
    except (ZoneInfoNotFoundError, ValueError):
        tz = timezone.utc
    return WINDOW_START_HOUR <= now_utc.astimezone(tz).hour < WINDOW_END_HOUR


# ── Status, requests and the nightly loop (API side) ─────────────────────────

CHECK_INTERVAL_SECONDS = 3600  # hourly ticks always land inside the two-hour window
FIRST_CHECK_DELAY_SECONDS = 60  # startup stays light; a quick restart makes no index call

# The last check, kept in memory: one answer for every page view.
_check: dict = {"latest": None, "error": "", "checked_at": None}
_request_lock = threading.Lock()


class UpdateRefused(UpdateError):
    """An update request that cannot go ahead; `code` is shown via
    `shell.update_blocked_<code>` like the blockers."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def refresh_check() -> dict:
    """Ask the package index now and keep the answer. Blocking; run in a thread."""
    try:
        latest, error = available_update(), ""
    except UpdateError as exc:
        latest, error = None, str(exc)
    _check.update(latest=latest, error=error, checked_at=_now())
    return dict(_check)


def status(*, owner: bool) -> dict:
    """What the update card shows. Only the install owner may install; everyone
    else sees reason "administrator"."""
    blockers = self_update_blockers()
    reason = (blockers[0] if blockers else "") if owner else "administrator"
    try:
        last_result = read_state().get("last_result")
    except UpdateStateError:
        last_result = None
    if last_result and not owner:
        last_result.pop("detail", None)
    return {
        "current": installed_version(),
        "latest": _check["latest"],
        "check_error": _check["error"],
        "checked_at": _check["checked_at"],
        "can_install": owner and not blockers,
        "reason": reason,
        "auto": auto_enabled(),
        "installing": update_in_progress(),
        "last_result": last_result,
    }


def request_available(*, automatic: bool = False) -> str:
    """Check the index, then ask the supervisor to install the newest version.

    The version always comes from this check, never from a caller. Returns the
    requested version; raises UpdateRefused. The caller restarts the API.
    Automatic requests skip a version that already failed here; a person can
    still ask for it.
    """
    with _request_lock:  # two requests at once produce one sentinel
        blockers = self_update_blockers()
        if blockers:
            raise UpdateRefused(blockers[0])
        if update_in_progress():
            raise UpdateRefused("in_progress")
        check = refresh_check()
        if check["error"]:
            raise UpdateRefused("check_failed")
        target = check["latest"]
        if not target:
            raise UpdateRefused("current")
        if automatic and target in read_state().get("failed_versions", []):
            raise UpdateRefused("failed_before")
        request_update(target)
        return target


def set_auto(enabled: bool) -> None:
    from celerp.config import _update_config

    def _set(cfg: dict) -> None:
        cfg["updates"] = {"auto": enabled}
    _update_config(_set)


async def _owner_timezone(session) -> str | None:
    """The time zone of the install owner's first company, if set."""
    from sqlalchemy import select

    from celerp.models.accounting import UserCompany
    from celerp.models.company import Company
    from celerp.services.auth import installation_root_user_id

    owner_id = await installation_root_user_id(session)
    if owner_id is None:
        return None
    settings = await session.scalar(
        select(Company.settings)
        .join(UserCompany, UserCompany.company_id == Company.id)
        .where(UserCompany.user_id == owner_id)
        .order_by(Company.created_at)
        .limit(1)
    )
    return (settings or {}).get("timezone")


def result_message(result: dict) -> tuple[str, dict]:
    """(message key, parameters) for the notification about an update attempt."""
    if result.get("ok"):
        return "notif.update_ok", {"to": result["to"]}
    params = {"to": result["to"], "from": result["from"],
              "reason": {"key": reason_key(result.get("reason", ""))}}
    if result.get("outcome") == ROLLBACK_FAILED:
        return "notif.update_rollback_failed", params
    return "notif.update_failed", params


async def notify_last_result(session) -> int:
    """One high-priority notification per company about the last update attempt,
    once. The state is marked only after the commit, so a crash in between can
    repeat the notice, never lose it. Returns the number created."""
    from sqlalchemy import select

    from celerp.models.company import Company
    from celerp.notifications import service as notif_service

    try:
        state = read_state()
    except UpdateStateError as exc:
        log.error("update result not reported: %s", exc)
        return 0
    result = state.get("last_result")
    if not result or result.get("notified"):
        return 0
    key, params = result_message(result)
    company_ids = (await session.execute(
        select(Company.id).where(Company.is_active.is_(True)))).scalars().all()
    for company_id in company_ids:
        await notif_service.create_keyed(session, company_id, "system", key, params, priority="high")
    await session.commit()
    result["notified"] = True
    write_state(state)
    return len(company_ids)


async def auto_update_tick(session, now_utc: datetime, restart: Callable[[], None]) -> str | None:
    """One loop tick: refresh the check, and inside the install window with
    automatic updates on, request the update and restart. Returns the version
    requested, if any."""
    if not auto_enabled() or not in_install_window(now_utc, await _owner_timezone(session)):
        await asyncio.to_thread(refresh_check)
        return None
    from celerp.compliance import records
    if await records.approvals(session):
        log.info("automatic update skipped: a taxpayer has an approved baseline")
        return None
    try:
        target = await asyncio.to_thread(request_available, automatic=True)
    except UpdateRefused as exc:
        log.info("automatic update skipped: %s", exc.code)
        return None
    log.info("automatic update to %s requested", target)
    await asyncio.to_thread(restart)
    return target


async def update_loop(restart: Callable[[], None]) -> None:
    """Background loop started from the API lifespan: report the last update,
    then tick hourly."""
    from celerp.db import get_session_ctx

    try:
        async with get_session_ctx() as session:
            await notify_last_result(session)
    except Exception:
        log.exception("update result notification failed")
    await asyncio.sleep(FIRST_CHECK_DELAY_SECONDS)
    while True:
        try:
            async with get_session_ctx() as session:
                await auto_update_tick(session, datetime.now(timezone.utc), restart)
        except Exception:
            log.exception("update check failed")
        await asyncio.sleep(CHECK_INTERVAL_SECONDS)


# ── The update (supervisor side) ──────────────────────────────────────────────


class Steps:
    """The work behind each update step. Every method raises on failure; `dump`
    raises ValueError, in words for the install owner, for a database it could not
    back up so that a rollback restores it exactly."""

    def preflight(self) -> None: ...
    def dump(self, path: Path) -> None: ...
    def stage(self, target: str) -> None: ...

    def fiscal_gate(self, target: str) -> dict | None:
        """The fiscal check of the staged release against every approved taxpayer
        (``celerp.compliance.gate``): ``{held, taxpayers, differences, reason}``, or None when
        no taxpayer has an approved baseline."""

    def migrate(self, target: str) -> None: ...
    def verify(self, target: str) -> tuple: ...
    def stop_children(self, children: tuple) -> None: ...
    def restore(self, path: Path, target: str) -> None: ...


def _mark(state: dict, current: str, target: str, step: str, reason: str = "") -> None:
    state["in_progress"] = {"from": current, "to": target, "step": step,
                            "started_at": state.get("in_progress", {}).get("started_at") or _now()}
    if reason:
        state["in_progress"]["reason"] = reason
    write_state(state)


def _result(current: str, target: str, outcome: str, reason: str) -> dict:
    return {"ok": outcome == OK, "outcome": outcome, "from": current, "to": target,
            "reason": reason, "at": _now(), "notified": False}


def _finish(state: dict, current: str, target: str, outcome: str, reason: str = "", detail: str = "",
            extra: dict | None = None) -> dict:
    """Record the outcome. A failed rollback keeps the update in progress, so
    every start retries it and nothing serves the half-restored database. A
    refusal with a detail names what to change in the database, so automatic
    updates try the version again."""
    result = {**_result(current, target, outcome, reason), **(extra or {})}
    if detail:
        result["detail"] = detail
    if outcome != ROLLBACK_FAILED:
        state.pop("in_progress", None)
    state["last_result"] = result
    if outcome != OK and not detail:
        failed = state.setdefault("failed_versions", [])
        if target not in failed:
            failed.append(target)
    write_state(state)
    level = logging.INFO if outcome == OK else logging.ERROR
    log.log(level, "update %s -> %s: %s %s %s", current, target, outcome, reason, detail)
    return result


def _undo(steps: Steps, state: dict, current: str, target: str, reason: str) -> dict:
    """Restore the database from the dump and drop the staged release. The
    installed release never changed, so nothing else needs undoing."""
    dump = dump_path()
    _mark(state, current, target, "rollback", reason)
    try:
        steps.restore(dump, target)
    except Exception:
        log.exception("Restoring the database failed; it is retried at every start. The "
                      "pre-update database is at %s.", dump)
        return _finish(state, current, target, ROLLBACK_FAILED, reason)
    runtime.discard(target)
    return _finish(state, current, target, ROLLED_BACK, reason)


def run_update(target: str, steps: Steps) -> tuple[dict, tuple]:
    """Update to `target`. Returns (last_result, children).

    `children` are the new API and UI processes, already verified; empty unless
    the update succeeded. The release switch is the last step, so until then the
    installed release is untouched, and the database is restored from the dump
    once a migration may have touched it.
    """
    target = validate_target(target)
    current = installed_version()
    # Not the release's fault, so the same version is tried again: a refusal names
    # what to change in this database, and a missing tool records nothing.
    try:
        steps.preflight()
    except ValueError as exc:
        return _finish(read_state(), current, target, FAILED, "backup_failed", str(exc).rstrip(".")), ()
    except Exception:
        log.exception("update backup cannot start")
        return _result(current, target, FAILED, "backup_failed"), ()
    state = read_state()
    dump = dump_path()
    dump.parent.mkdir(parents=True, exist_ok=True)

    _mark(state, current, target, "backup")
    try:
        steps.dump(dump)
    except ValueError as exc:
        return _finish(state, current, target, FAILED, "backup_failed", str(exc).rstrip(".")), ()
    except Exception:
        log.exception("update backup failed")
        return _finish(state, current, target, FAILED, "backup_failed"), ()

    _mark(state, current, target, "install")
    try:
        steps.stage(target)
    except Exception:
        log.exception("update install failed")
        runtime.discard(target)
        return _finish(state, current, target, FAILED, "install_failed"), ()

    # Before the database changes: a release whose regulated outputs differ for an approved
    # taxpayer, or cannot be compared, is dropped like a failed install; the old one runs on.
    _mark(state, current, target, "fiscal_check")
    try:
        check = steps.fiscal_gate(target)
    except Exception:
        log.exception("the fiscal check of %s failed", target)
        from celerp.compliance.gate import COULD_NOT_COMPARE
        check = {"held": True, "taxpayers": [], "differences": [COULD_NOT_COMPARE]}
    if check and check.get("held"):
        runtime.discard(target)
        from ui.i18n import t
        return _finish(state, current, target, FAILED, "fiscal_held", extra={
            "taxpayers": check["taxpayers"], "differences": check["differences"],
            "next_step": t("update.fiscal_held_next", "en")}), ()

    _mark(state, current, target, "migrate")
    try:
        steps.migrate(target)
    except Exception:
        log.exception("update migration failed")
        return _undo(steps, state, current, target, "migrate_failed"), ()

    _mark(state, current, target, "verify")
    try:
        children = steps.verify(target)
    except Exception:
        log.exception("updated version did not start")
        return _undo(steps, state, current, target, "verify_failed"), ()

    try:
        runtime.switch(target)
    except Exception:
        log.exception("switching to the new version failed")
        steps.stop_children(children)
        return _undo(steps, state, current, target, "install_failed"), ()
    runtime.prune({target, current})
    return _finish(state, current, target, OK), children


def reconcile(steps: Steps) -> dict | None:
    """Finish or undo an update the supervisor did not live to finish.

    Runs at `celerp start`, which by then runs the release `runtime` points at:
    the target when the switch happened (the update is done), the previous one
    otherwise (the database is restored when a migration may have touched it).
    Safe to repeat: a restore is exact however far the last attempt got.
    """
    state = read_state()
    pending = state.get("in_progress")
    if not pending:
        return None
    current, target, step = pending["from"], pending["to"], pending["step"]
    log.warning("Resuming an interrupted update to %s (last step: %s)", target, step)
    if installed_version() == target:
        runtime.prune({target})
        return _finish(state, current, target, OK)
    if step in ("backup", "install", "fiscal_check"):
        runtime.discard(target)
        return _finish(state, current, target, FAILED, "interrupted")
    return _undo(steps, state, current, target, pending.get("reason") or "interrupted")


# ── Real steps ────────────────────────────────────────────────────────────────



_PARENT_BOUND_RUNNER = r"""
import os
import signal
import subprocess
import sys
import threading

command = sys.argv[1:]
spawn = {"stdin": subprocess.DEVNULL}
if os.name == "nt":
    spawn["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
else:
    spawn["start_new_session"] = True
child = subprocess.Popen(command, **spawn)

def _stop_tree():
    if child.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(child.pid), "/T", "/F"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if child.poll() is None:
            child.kill()
    else:
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

def _watch_parent():
    try:
        while os.read(0, 1):
            pass
    except OSError:
        pass
    _stop_tree()
    try:
        child.wait(timeout=5)
    except Exception:
        pass
    os._exit(125)

threading.Thread(target=_watch_parent, name="update-parent-watch", daemon=True).start()
raise SystemExit(child.wait())
"""


def _bound_run(command, *, env: dict | None = None, capture_output: bool = False,
               timeout: float, cwd: Path | None = None) -> subprocess.CompletedProcess:
    """Run a command whose process tree cannot outlive this supervisor."""
    env = dict(os.environ if env is None else env)
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        proc = subprocess.Popen(
            [sys.executable, "-E", "-S", "-c", _PARENT_BOUND_RUNNER, *map(str, command)],
            env=env,
            cwd=cwd,
            stdin=subprocess.PIPE,
            stdout=out if capture_output else None,
            stderr=err if capture_output else None,
        )
        try:
            code = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            if proc.stdin and not proc.stdin.closed:
                proc.stdin.close()
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            if capture_output:
                out.seek(0); err.seek(0)
                stdout, stderr = out.read(), err.read()
            else:
                stdout = stderr = None
            raise subprocess.TimeoutExpired(
                command, timeout, output=stdout, stderr=stderr
            ) from exc
        finally:
            if proc.stdin and not proc.stdin.closed:
                proc.stdin.close()
        if capture_output:
            out.seek(0); err.seek(0)
            stdout, stderr = out.read(), err.read()
        else:
            stdout = stderr = None
        return subprocess.CompletedProcess(command, code, stdout, stderr)


def _bound_python(*args: str, env: dict | None = None, timeout: float) -> subprocess.CompletedProcess:
    env = {**(os.environ if env is None else env), "PYTHONIOENCODING": "utf-8"}
    result = _bound_run(
        [sys.executable, *args], env=env, capture_output=True, timeout=timeout
    )
    return subprocess.CompletedProcess(
        result.args,
        result.returncode,
        (result.stdout or b"").decode("utf-8", errors="replace"),
        (result.stderr or b"").decode("utf-8", errors="replace"),
    )

def _python(*args: str, env: dict | None = None, timeout: float) -> subprocess.CompletedProcess:
    """Run this interpreter with args, its output read as UTF-8. The child is told
    to write UTF-8 too: on Windows its piped output otherwise uses the legacy
    code page, and pip fails on the first character outside it."""
    env = {**(os.environ if env is None else env), "PYTHONIOENCODING": "utf-8"}
    return subprocess.run([sys.executable, *args], env=env, stdin=subprocess.DEVNULL,
                          capture_output=True,
                          encoding="utf-8", errors="replace", timeout=timeout)


def _step(*args: str, env: dict | None = None) -> str:
    """Run `python <args>` as one update step; any failure, or no end within
    STEP_TIMEOUT_SECONDS, raises UpdateError so the update is undone. The
    step's output goes to the log."""
    name = " ".join(args[:3])
    try:
        result = _bound_python(*args, env=env, timeout=STEP_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired as exc:
        raise UpdateError(f"{name} took longer than {STEP_TIMEOUT_SECONDS // 60} minutes and was stopped") from exc
    if result.returncode != 0:
        log.error("%s failed:\n%s", name, (result.stderr or result.stdout).strip()[-4000:])
        raise UpdateError(f"{name} stopped with an error (code {result.returncode})")
    return result.stdout


def stop_process(proc: subprocess.Popen) -> None:
    """Ask a server to stop; kill it if it has not stopped within 15 seconds."""
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def _free_loopback_port(exclude: set[int] | None = None) -> int:
    """Choose a private verification port, never one used by the live service."""
    exclude = exclude or set()
    while True:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = int(sock.getsockname()[1])
        if port not in exclude:
            return port


def get_json(url: str) -> dict | None:
    try:
        with urllib.request.urlopen(url, timeout=2) as resp:
            if resp.status != 200:
                return None
            return json.loads(resp.read())
    except (OSError, ValueError):
        return None


async def _with_session(db_url: str, work: Callable):
    """``work(session)`` on a session of its own to ``db_url``, committed when it returns."""
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
    from sqlalchemy.pool import NullPool

    from celerp.json_text import dump_json

    engine = create_async_engine(db_url, poolclass=NullPool, json_serializer=dump_json)
    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            answer = await work(session)
            await session.commit()
            return answer
    finally:
        await engine.dispose()


class SupervisorSteps(Steps):
    """Real steps, run by `celerp start` (or `celerp upgrade`) with the API and
    UI stopped. The database, embedded or not, keeps running throughout.

    `env_for(root)` is the environment for a process running the release at
    `root`; the new release only ever runs in child processes.
    """

    def __init__(self, cfg: dict, env_for: Callable[[Path], dict], *, spawn_api: Callable,
                 spawn_ui: Callable, wait_ready: Callable) -> None:
        from celerp.config import settings
        from celerp.services import backup

        self.cfg = cfg
        self._env_for = env_for
        self.embedded = bool(cfg.get("database", {}).get("embedded"))
        self.api_port = cfg["server"]["api_port"]
        self.ui_port = cfg["server"]["ui_port"]
        self._spawn_api = spawn_api
        self._spawn_ui = spawn_ui
        self._wait_ready = wait_ready
        self._backup = backup
        if not settings.pg_bin_dir:
            settings.pg_bin_dir = cfg.get("backup", {}).get("pg_bin_dir", "")

    @property
    def db_url(self) -> str:
        return self.cfg["database"]["url"]

    def preflight(self) -> None:
        self._backup.restore_tools()
        # A rollback restores the dump taken next into this database.
        self._backup.check_restore_target(self.db_url)
        self._backup.check_database_extensions(self.db_url)
        # The last update's dump, which the next one replaces, shows whether there is room.
        if dump_path().exists():
            self._backup.check_free_space(dump_path())

    def dump(self, path: Path) -> None:
        self._backup.dump_database(self.db_url, path, runner=_bound_run)
        os.chmod(path, 0o600)
        self._backup.check_free_space(path)
        self._backup.check_backup_dump(path, self.db_url, "this database")

    def stage(self, target: str) -> None:
        """Install `target` and its dependencies into a directory of its own,
        renamed into place only once pip finished."""
        staging, release = runtime.staging_dir(target), runtime.release_dir(target)
        for path in (staging, release):
            shutil.rmtree(path, ignore_errors=True)
        staging.parent.mkdir(parents=True, exist_ok=True)
        _step("-m", "pip", "install", "--target", str(staging), "--no-warn-script-location",
              "--disable-pip-version-check", f"celerp=={target}", env=runtime.base_env())
        os.replace(staging, release)

    def fiscal_gate(self, target: str) -> dict | None:
        from celerp.compliance.gate import check_release

        return asyncio.run(_with_session(self.db_url, lambda session: check_release(
            session, self._env_for(runtime.release_dir(target)), GATE_TIMEOUT_SECONDS)))

    def migrate(self, target: str) -> None:
        _step("-m", "celerp", "migrate", "--db-url", self.db_url,
              env=self._env_for(runtime.release_dir(target)))

    def verify(self, target: str) -> tuple:
        """Start the new API alone and require it healthy on the target
        version before the UI starts, so no user reaches it until it passed."""
        api_port = _free_loopback_port({self.api_port, self.ui_port})
        ui_port = _free_loopback_port({self.api_port, self.ui_port, api_port})
        env = self._env_for(runtime.release_dir(target))
        env[runtime.UPDATE_VERIFY_ENV] = "1"
        base = env["API_URL"] = runtime.api_url(api_port)
        api = self._spawn_api(env, api_port)
        deadline = time.time() + VERIFY_TIMEOUT_SECONDS
        version = None
        while time.time() < deadline and api.poll() is None:
            if get_json(base + "/health/ready") is not None:
                version = (get_json(base + "/health") or {}).get("version")
                if version is not None:
                    break
            time.sleep(0.5)
        if version != target:
            stop_process(api)
            raise UpdateError(f"reported version {version}" if version else "not healthy")
        ui = self._spawn_ui(env, ui_port)
        if not self._wait_ready((api, api_port), (ui, ui_port), VERIFY_TIMEOUT_SECONDS):
            self.stop_children((api, ui))
            raise UpdateError("Celerp's screens did not start after the update")
        return api, ui

    def stop_children(self, children: tuple) -> None:
        for proc in children:
            stop_process(proc)

    def restore(self, path: Path, target: str) -> None:
        """Restore the pre-update dump. `target` may already be recorded as having
        opened the database, so this copy is let in under that record; the fence
        still waits for every process of the target version to have stopped."""
        from celerp.db_url import sync_url
        from celerp.migrations.compatibility import mutating_scope

        with mutating_scope(sync_url(self.db_url), accept=target):
            self._backup.restore_database_file(path, self.db_url, runner=_bound_run)

    def stop_cluster(self) -> None:
        """Stop the embedded database, so the next supervisor starts it with
        the binaries of the release it runs."""
        if self.embedded:
            from celerp import embedded_pg
            embedded_pg.stop_cluster(config_dir())
