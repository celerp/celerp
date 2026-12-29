# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

"""Tests for celerp/services/backup_repo.py — content-addressed cloud snapshots.

Covers:
  - dedup: identical file content uploads a single blob; an unchanged file is never
    re-uploaded on the next snapshot
  - round-trip: a snapshot reassembles into a valid .celerp-backup whose database dump
    and files match the originals
  - restore: restore_snapshot feeds the reassembled archive to run_recovery
  - daily schedule: one automatic backup a day however the computer is used
  - write-pause (#161): emit_event returns 503 while a backup is in progress, and is
    unaffected otherwise
"""

from __future__ import annotations

import base64
import contextlib
import io
import json
import os
import secrets
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path, PosixPath, PureWindowsPath
from types import SimpleNamespace
from unittest.mock import AsyncMock

os.environ.setdefault("ALLOW_INSECURE_JWT", "true")

import pytest

from celerp.config import settings
from celerp.migrations.compatibility import running_version
from celerp.services import backup_repo


# ── In-memory fake relay/blob store ───────────────────────────────────────────

class _FakeClient:
    """Stands in for the relay HTTP client used by run_snapshot/reassemble."""

    clock = staticmethod(lambda: datetime(2026, 6, 25, tzinfo=timezone.utc))

    def __init__(self, store: dict, snapshots: list):
        self._store = store
        self._snapshots = snapshots

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, path, json=None):
        assert path == "/repo/snapshot"
        snap_id = f"snap-{len(self._snapshots)}"
        self._snapshots.append({
            "id": snap_id,
            "manifest_hash": json["manifest_hash"],
            "label": json.get("label"),
            "size_bytes": sum(b["size"] for b in json["blobs"]),
            "created_at": self.clock().isoformat(),
        })
        return _FakeResp({"id": snap_id})

    async def get(self, path):
        assert path == "/repo/snapshots"
        return _FakeResp({"items": list(self._snapshots),
                          "total_bytes": 0, "quota_bytes": None})


class _FakeResp:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


@pytest.fixture
def fake_repo(monkeypatch, tmp_path):
    """Patch backup_repo's relay/blob layer with an in-memory store.

    Returns (store, snapshots, put_calls). ``store`` maps content-hash -> plaintext;
    ``put_calls`` records every uploaded hash (to assert dedup)."""
    store: dict[str, bytes] = {}
    snapshots: list[dict] = []
    put_calls: list[str] = []

    async def fake_missing(client, hashes):
        return {h for h in hashes if h not in store}

    async def fake_put(client, blob_hash, path, key):
        store[blob_hash] = path.read_bytes()
        put_calls.append(blob_hash)
        return len(store[blob_hash])

    async def fake_get(client, blob_hash, key, dest):
        dest.write_bytes(store[blob_hash])

    monkeypatch.setattr(backup_repo, "_relay", lambda: _FakeClient(store, snapshots))
    monkeypatch.setattr(backup_repo, "_missing", fake_missing)
    monkeypatch.setattr(backup_repo, "_put_blob", fake_put)
    monkeypatch.setattr(backup_repo, "_get_blob", fake_get)
    monkeypatch.setattr(backup_repo, "dump_database",
                        lambda url, dest: dest.write_bytes(b"PGDUMP-CUSTOM-FORMAT"))

    async def fake_meta():
        return {"celerp_version": running_version(), "pg_version": "16", "created_at": "2026-06-25T00:00:00Z",
                "enabled_modules": []}
    monkeypatch.setattr("celerp.services.backup_export.archive_meta", fake_meta)
    monkeypatch.setattr("celerp.services.attachments._companies_here", AsyncMock(return_value={"a", "b"}))
    monkeypatch.setattr("celerp.services.attachments.cloud_files_left_out", AsyncMock(return_value=False))

    settings.backup_encryption_key = base64.b64encode(secrets.token_bytes(32)).decode()

    # The restore-owned roots under data_dir, real files (hashed for real)
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    att = tmp_path / "static" / "attachments"
    att.mkdir(parents=True)
    return store, snapshots, put_calls, att


# ── dedup ─────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_identical_content_uploads_one_blob(fake_repo):
    store, snapshots, put_calls, att = fake_repo
    (att / "a.txt").write_bytes(b"SAME CONTENT")
    (att / "b.txt").write_bytes(b"SAME CONTENT")  # identical → one blob

    result = await backup_repo.run_snapshot(label="t")
    assert result.ok, result.error
    # one shared file blob + db dump + manifest = 3 uploads, not 4
    same_hash = __import__("hashlib").sha256(b"SAME CONTENT").hexdigest()
    assert put_calls.count(same_hash) == 1
    assert len(put_calls) == 3


@pytest.mark.asyncio
async def test_unchanged_file_not_reuploaded(fake_repo):
    store, snapshots, put_calls, att = fake_repo
    (att / "keep.txt").write_bytes(b"UNCHANGED")
    await backup_repo.run_snapshot(label="first")
    put_calls.clear()

    # change nothing but the db dump differs each run (global) — only the db dump and
    # the new manifest should upload; the unchanged file must be skipped.
    (att / "new.txt").write_bytes(b"BRAND NEW")
    await backup_repo.run_snapshot(label="second")

    unchanged_hash = __import__("hashlib").sha256(b"UNCHANGED").hexdigest()
    assert unchanged_hash not in put_calls, "unchanged file was re-uploaded"
    new_hash = __import__("hashlib").sha256(b"BRAND NEW").hexdigest()
    assert new_hash in put_calls, "changed/new file should upload"


# ── round-trip ─────────────────────────────────────────────────────────────────

class _WindowsPath(PosixPath):
    """A file on this disk whose relative path reads as Windows writes it."""

    def relative_to(self, *other):
        return PureWindowsPath(super().relative_to(*other))


@pytest.mark.asyncio
@pytest.mark.parametrize("path_class", [Path, _WindowsPath], ids=["posix", "windows"])
async def test_snapshot_round_trip_brings_every_file_back(fake_repo, monkeypatch, path_class):
    """A snapshot made on any operating system names its files the same way, passes the
    restore's checks and stages the original bytes."""
    from celerp.services import backup, backup_export, backup_import

    store, snapshots, put_calls, att = fake_repo
    (att / "a").mkdir()
    (att / "a" / "doc.pdf").write_bytes(b"PDF-BYTES")
    roots = {key: path_class(root) for key, root in backup_export.restore_roots().items()}
    monkeypatch.setattr(backup_export, "restore_roots", lambda: roots)
    result = await backup_repo.run_snapshot(label="rt")
    assert result.ok, result.error
    manifest = json.loads(store[snapshots[0]["manifest_hash"]])
    assert [entry["path"] for entry in manifest["files"]] == ["attachments/a/doc.pdf"]

    monkeypatch.setattr(backup, "check_backup_dump", lambda path, url: None)
    monkeypatch.setattr(backup_import, "_refuse_unrecorded_history", lambda path: None)
    monkeypatch.setattr(backup, "write_restore_script", shutil.copyfile)
    path = await backup_repo.reassemble_snapshot(snapshots[0]["id"])
    try:
        prepared = await backup_import.prepare_recovery(path)
    finally:
        path.unlink(missing_ok=True)
    assert prepared.meta.created_at == "2026-06-25T00:00:00Z"
    assert (prepared.root / "database.dump").read_bytes() == b"PGDUMP-CUSTOM-FORMAT"
    assert (prepared.root / "files" / "attachments" / "a" / "doc.pdf").read_bytes() == b"PDF-BYTES"


class _Bucket:
    """S3 storage holding *objects*, listed a page of one at a time."""

    def __init__(self, monkeypatch, objects: dict[str, bytes]):
        from celerp.services import attachments
        self.objects, self.read, self.on_list = dict(objects), [], lambda: None
        monkeypatch.setattr(attachments, "s3_client", lambda *_: contextlib.nullcontext(self))
        monkeypatch.setattr(attachments, "_backend",
                            attachments.S3Backend("https://s3.example.test", "files", "k", "s"))

    async def list_objects_v2(self, Bucket, Prefix, ContinuationToken="0"):
        self.on_list()
        keys, at = sorted(k for k in self.objects if k.startswith(Prefix)), int(ContinuationToken)
        return {"Contents": [{"Key": k} for k in keys[at:at + 1]], "IsTruncated": at + 1 < len(keys),
                "NextContinuationToken": str(at + 1)}

    async def get_object(self, Bucket, Key):
        self.read.append(Key)
        stream = io.BytesIO(self.objects[Key])

        class _Body:
            async def read(self, n):
                return stream.read(n)

        return {"Body": contextlib.nullcontext(_Body())}


@pytest.mark.asyncio
async def test_attachments_kept_in_s3_are_in_the_backup(fake_repo, monkeypatch):
    """Files in S3 storage are backed up with the local ones, one added while the others
    are copied too, each read once and none that is already on this computer."""
    from celerp.services.backup_state import is_active

    store, snapshots, _, att = fake_repo
    (att / "a").mkdir()
    (att / "a" / "old.pdf").write_bytes(b"LOCAL")
    bucket = _Bucket(monkeypatch, {"attachments/a/old.pdf": b"LOCAL", "attachments/a/one.pdf": b"ONE",
                                   "attachments/b/two.pdf": b"TWO", "other/notes.txt": b"NOT OURS",
                                   "attachments/c/another-installation.pdf": b"NOT OURS"})

    def _added_meanwhile():
        if is_active():
            bucket.objects["attachments/b/three.pdf"] = b"THREE"

    bucket.on_list = _added_meanwhile
    result = await backup_repo.run_snapshot()

    assert result.ok, result.error
    manifest = json.loads(store[snapshots[0]["manifest_hash"]])
    assert {f["path"]: store[f["hash"]] for f in manifest["files"]} == {
        "attachments/a/old.pdf": b"LOCAL", "attachments/a/one.pdf": b"ONE",
        "attachments/b/two.pdf": b"TWO", "attachments/b/three.pdf": b"THREE"}
    assert manifest["meta"]["cloud_attachments_url"] == "https://s3.example.test/files/attachments/"
    assert sorted(bucket.read) == ["attachments/a/one.pdf", "attachments/b/three.pdf", "attachments/b/two.pdf"]


@pytest.mark.asyncio
@pytest.mark.parametrize("left_out", [True, False])
async def test_a_backup_says_when_attachments_stay_in_s3(fake_repo, monkeypatch, left_out):
    """The snapshot, the file rebuilt from it and the result of the backup all say so."""
    from celerp.services.backup_import import validate_archive

    _, snapshots, _, _ = fake_repo
    monkeypatch.setattr("celerp.services.attachments.cloud_files_left_out", AsyncMock(return_value=left_out))
    result = await backup_repo.run_snapshot()

    assert result.ok, result.error
    assert ["S3 storage" in w for w in result.warnings] == [True] * left_out
    path = await backup_repo.reassemble_snapshot(snapshots[0]["id"])
    try:
        assert ("-without-s3-attachments" in path.name) is left_out
        assert validate_archive(path).cloud_attachments_missing is left_out
    finally:
        path.unlink()


@pytest.mark.asyncio
async def test_a_backup_that_cannot_read_the_s3_attachments_is_not_reported_as_made(fake_repo, monkeypatch):
    _, snapshots, _, _ = fake_repo
    bucket = _Bucket(monkeypatch, {"attachments/a/one.pdf": b"ONE"})

    def _unreachable():
        raise OSError("storage unavailable")

    bucket.on_list = _unreachable
    result = await backup_repo.run_snapshot()

    assert result.ok is False and "S3 storage" in result.error
    assert snapshots == []


@pytest.mark.asyncio
async def test_restore_snapshot_invokes_run_recovery(fake_repo, monkeypatch):
    store, snapshots, put_calls, att = fake_repo
    (att / "f.txt").write_bytes(b"X")
    await backup_repo.run_snapshot(label="r")
    snap_id = snapshots[0]["id"]

    called = {}

    async def fake_run_recovery(path):
        from celerp.services.backup import BackupResult
        called["path"] = str(path)
        assert path.exists()
        return BackupResult(ok=True, size_bytes=0)

    monkeypatch.setattr("celerp.services.backup_import.run_recovery", fake_run_recovery)
    result = await backup_repo.restore_snapshot(snap_id)
    assert result.ok, result.error
    assert called["path"].endswith(".celerp-backup")


# ── daily schedule ────────────────────────────────────────────────────────────

class _Closed(BaseException):
    """The computer was shut down."""


class _Computer:
    """The scheduler's clock on a computer that is only awake part of the day. A wait
    counts awake time alone, as it does on a computer that sleeps with its lid closed."""

    def __init__(self, monkeypatch, opens: int, closes: int):
        from celerp.services import backup_scheduler
        self.scheduler, self.opens, self.closes = backup_scheduler, opens, closes
        self.now = datetime(2026, 3, 2, opens, tzinfo=timezone.utc)
        self.shut_at: datetime | None = None
        computer = self

        class _Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return computer.now

        monkeypatch.setattr(backup_scheduler, "datetime", _Clock)
        monkeypatch.setattr(backup_scheduler, "asyncio", SimpleNamespace(sleep=self.sleep))
        monkeypatch.setattr(_FakeClient, "clock", staticmethod(lambda: self.now))

    async def sleep(self, seconds: float) -> None:
        left = timedelta(seconds=seconds)
        while True:
            closing = self.now.replace(hour=0) + timedelta(hours=self.closes)
            end = min(closing, self.shut_at or closing)
            if self.now + left < end:
                self.now += left
                return
            left -= end - self.now
            self.now = end
            if self.shut_at and end >= self.shut_at:
                raise _Closed
            self.now = self.now.replace(hour=0) + timedelta(days=self.closes < 24, hours=self.opens)

    async def run_until(self, day: int, hour: int) -> None:
        """Start Celerp now and shut it down at *hour* on *day* of the month."""
        self.shut_at = datetime(2026, 3, day, hour, tzinfo=timezone.utc)
        with pytest.raises(_Closed):
            await self.scheduler._db_backup_loop()


def _days(snapshots) -> list[int]:
    return [datetime.fromisoformat(snap["created_at"]).day for snap in snapshots]


@pytest.mark.asyncio
async def test_a_computer_shut_down_every_night_is_backed_up_every_day(fake_repo, monkeypatch):
    """The backup missed overnight is made after the next start, and a second start the
    same day makes no second one."""
    _store, snapshots, _puts, _att = fake_repo
    office = _Computer(monkeypatch, opens=8, closes=24)
    for day in range(2, 9):
        for opens, closes in ((8, 12), (13, 18)):
            office.now = datetime(2026, 3, day, opens, tzinfo=timezone.utc)
            await office.run_until(day, closes)
    assert _days(snapshots) == [2, 3, 4, 5, 6, 7, 8]


@pytest.mark.asyncio
async def test_a_computer_that_sleeps_every_night_is_backed_up_every_day(fake_repo, monkeypatch):
    """Celerp stays open while the computer sleeps from 18:00 to 08:00."""
    _store, snapshots, _puts, _att = fake_repo
    await _Computer(monkeypatch, opens=8, closes=18).run_until(8, 18)
    assert _days(snapshots) == [2, 3, 4, 5, 6, 7, 8]


@pytest.mark.asyncio
async def test_a_computer_that_stays_on_is_backed_up_at_the_set_hour(fake_repo, monkeypatch):
    """The first start, two hours before the set one, makes the backup of the day before; it
    does not stand for the one due at the set hour."""
    _store, snapshots, _puts, _att = fake_repo
    monkeypatch.setattr(settings, "backup_hour", 2)
    await _Computer(monkeypatch, opens=0, closes=24).run_until(6, 12)
    assert _days(snapshots) == [2, 2, 3, 4, 5, 6]
    assert {snap["created_at"][11:16] for snap in snapshots[1:]} == {"02:00"}


@pytest.mark.asyncio
async def test_a_backup_made_by_hand_before_the_set_hour_does_not_replace_the_daily_one(fake_repo, monkeypatch):
    """Backed up by hand at 09:00 with the daily backup set for 12:00: that one is made too,
    and one made by hand after 12:00 stands for it."""
    _store, snapshots, _puts, _att = fake_repo
    monkeypatch.setattr(settings, "backup_hour", 12)
    office = _Computer(monkeypatch, opens=9, closes=24)
    assert (await backup_repo.run_snapshot()).ok
    await office.run_until(2, 18)
    office.now = datetime(2026, 3, 3, 12, 30, tzinfo=timezone.utc)
    assert (await backup_repo.run_snapshot()).ok
    await office.run_until(3, 18)
    assert [snap["created_at"][8:16] for snap in snapshots] == ["02T09:00", "02T12:00", "03T12:30"]


@pytest.mark.asyncio
async def test_a_missed_backup_waits_for_a_connection(fake_repo, monkeypatch):
    """While Celerp Connect cannot be reached it is unknown whether today's backup exists:
    the failure is shown, and the backup is made once it answers."""
    _store, snapshots, _puts, _att = fake_repo
    office = _Computer(monkeypatch, opens=8, closes=24)
    answers, relay = [], backup_repo._relay

    def _offline_at_first():
        answers.append(office.now.hour)
        if office.now.hour < 10:
            raise RuntimeError("offline")
        return relay()

    monkeypatch.setattr(backup_repo, "_relay", _offline_at_first)
    await office.run_until(2, 9)
    assert office.scheduler.last_db_result().ok is False
    assert snapshots == []
    await office.run_until(2, 18)
    assert office.scheduler.last_db_result().ok is True
    assert _days(snapshots) == [2]


@pytest.mark.asyncio
async def test_the_database_copy_is_sent_with_writes_allowed(fake_repo, monkeypatch):
    """Work can be saved again once the copy is made: sending the database, the large part
    of a daily backup, does not hold anyone up."""
    from celerp.services.backup_state import is_active

    _store, _snapshots, _puts, att = fake_repo
    (att / "doc.pdf").write_bytes(b"PDF-BYTES")
    paused: dict[bytes, bool] = {}
    put = backup_repo._put_blob

    async def _watched(client, blob_hash, path, key):
        paused[path.read_bytes()] = is_active()
        return await put(client, blob_hash, path, key)

    monkeypatch.setattr(backup_repo, "_put_blob", _watched)
    result = await backup_repo.run_snapshot()
    assert result.ok, result.error
    assert paused[b"PGDUMP-CUSTOM-FORMAT"] is False
    assert paused[b"PDF-BYTES"] is True


# ── write-pause (#161) ──────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_emit_event_blocked_while_backup_active():
    from fastapi import HTTPException
    from celerp.events.engine import emit_event
    from celerp.services.backup_state import writes_paused, is_active

    assert not is_active()
    with writes_paused():
        assert is_active()
        with pytest.raises(HTTPException) as ei:
            await emit_event(None, event_type="anything", data={})
        assert ei.value.status_code == 503
    assert not is_active()
