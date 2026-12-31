# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1

"""Backup scheduler - one daily cloud snapshot (database + files) as an asyncio
background task. A snapshot missed while the computer was off or asleep is made soon
after Celerp runs again.

Usage:
    from celerp.services import backup_scheduler
    backup_scheduler.start()   # called in main.py lifespan
    backup_scheduler.stop()    # called on shutdown

Last-run status is exposed via last_db_result for the UI.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

log = logging.getLogger(__name__)

# How often the clock is read: a wait does not count the time a computer sleeps. The first
# reading comes this long after the start too, so a missed snapshot never slows the start.
_CHECK_SECONDS = 300
_RETRY_SECONDS = 3600

_db_task: asyncio.Task | None = None


@dataclass
class SchedulerStatus:
    """Snapshot of the scheduler's last result."""
    last_run: datetime | None = None
    ok: bool | None = None
    error: str | None = None
    size_bytes: int = 0
    warnings: list[str] = field(default_factory=list)


_last_db = SchedulerStatus()


def last_db_result() -> SchedulerStatus:
    return _last_db


def record_db_result(ok: bool, error: str | None = None, size_bytes: int = 0,
                     warnings: Sequence[str] = ()) -> None:
    """Update last snapshot status (called by manual triggers and the scheduler)."""
    global _last_db
    _last_db = SchedulerStatus(last_run=datetime.now(timezone.utc), ok=ok, error=error, size_bytes=size_bytes,
                               warnings=list(warnings))


def _seconds_until(target_hour: int, target_minute: int = 0) -> float:
    """Seconds from now until the next occurrence of target_hour:target_minute UTC."""
    now = datetime.now(timezone.utc)
    target = now.replace(hour=target_hour, minute=target_minute, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return (target - now).total_seconds()


def db_backup_running() -> bool:
    return _db_task is not None and not _db_task.done()


def next_db_run_utc() -> datetime | None:
    """Return the next scheduled snapshot time (UTC), or None if not running."""
    if not db_backup_running():
        return None
    from celerp.config import settings
    secs = _seconds_until(settings.backup_hour)
    return datetime.now(timezone.utc) + timedelta(seconds=secs)


async def _backed_up_since(moment: datetime) -> bool:
    """Whether Celerp Connect holds a snapshot made at *moment* (UTC) or later. Raises when
    it does not answer."""
    from celerp.services.backup_repo import list_snapshots
    return any(datetime.fromisoformat(snap["created_at"].replace("Z", "+00:00")) >= moment
               for snap in (await list_snapshots())["items"])


async def _db_backup_loop() -> None:
    """Daily cloud snapshot at the configured hour, or as soon as Celerp runs after it,
    with a 1-hour retry on failure."""
    from celerp.config import settings
    from celerp.services.backup_repo import run_snapshot
    settled: datetime | None = None  # the last scheduled moment whose snapshot was made or given up
    while True:
        await asyncio.sleep(min(_CHECK_SECONDS, _seconds_until(settings.backup_hour)))
        now = datetime.now(timezone.utc)
        due = now.replace(hour=settings.backup_hour, minute=0, second=0, microsecond=0)
        if due > now:
            due -= timedelta(days=1)
        if due == settled:
            continue
        try:
            done = await _backed_up_since(due)
        except Exception as exc:
            record_db_result(False, str(exc))
            log.warning("Could not check for the daily snapshot: %s - checking again in 1 hour", exc)
            await asyncio.sleep(_RETRY_SECONDS)
            continue
        settled = due
        if done:
            continue

        result = await run_snapshot(label="daily")
        record_db_result(result.ok, result.error, result.size_bytes or 0, result.warnings)
        if result.ok:
            log.info("Daily snapshot succeeded (%d bytes uploaded)", result.size_bytes)
        else:
            log.error("Daily snapshot failed: %s - retrying in 1 hour", result.error)
            await asyncio.sleep(_RETRY_SECONDS)
            result = await run_snapshot(label="daily-retry")
            record_db_result(result.ok, result.error, result.size_bytes or 0, result.warnings)
            if result.ok:
                log.info("Daily snapshot retry succeeded (%d bytes uploaded)", result.size_bytes)
            else:
                log.error("Daily snapshot retry also failed: %s", result.error)


def start() -> None:
    """Start the backup scheduler task. Idempotent."""
    global _db_task
    if _db_task is None or _db_task.done():
        _db_task = asyncio.create_task(_db_backup_loop())
        log.debug("Backup scheduler started")


def stop() -> asyncio.Task | None:
    """Stop the backup scheduler task. Returns the cancelled task, for a caller that
    waits for it to finish (shutdown), or None when none was running."""
    global _db_task
    task = _db_task if _db_task and not _db_task.done() else None
    if task:
        task.cancel()
    _db_task = None
    log.debug("Backup scheduler stopped")
    return task
