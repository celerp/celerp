# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""The migration scan store: bounded streaming uploads, source detection, the
scan token, and how long an uploaded source file is kept."""

from __future__ import annotations

import json
import re
import stat
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select, text
from ui.i18n import refusal_text, t

from migration_support import (
    creator_run,
    FAKE_KEY,
    code_config,  # noqa: F401 - fixture
    count,
    fake_bytes,
    fake_spec,
    finalize_run,
    load_run,
    maker,
    migration_env,  # noqa: F401 - fixture
    multipart,
    real_engine,  # noqa: F401 - fixture
    save_decisions,
    scan_upload,
    sha256,
    staged_run,
    upload_parts,
)

EXPIRED = "This scan has expired. Upload the file again."


def _scan_dirs(env) -> set[str]:
    root = env["data_dir"] / "migration_scans"
    return {p.name for p in root.iterdir()} if root.exists() else set()


def _run_dir(env, run_id):
    return env["data_dir"] / "migration_runs" / str(run_id)


@pytest.mark.timeout(120)
def test_app_imports_without_posix_only_modules():
    """The app starts on Windows, where the POSIX-only fcntl, termios, pwd and grp do not exist."""
    blocked = ("fcntl", "termios", "pwd", "grp")
    code = ("import sys\n"
            f"sys.modules.update(dict.fromkeys({blocked!r}))\n"
            "import celerp.main\n")
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stderr


@pytest.mark.asyncio
async def test_migration_scan_streams_and_bounds_upload(client, session, migration_env, monkeypatch):
    from celerp.importers.adapters.base import ArtifactSpec
    from celerp.middleware import MaxBodySizeMiddleware
    from celerp.models.company import Company, User
    from celerp.models.migration import MigrationRun
    from celerp.services import migration_scan_store as store

    adapter = migration_env["adapter"]
    data = fake_bytes()
    r = await scan_upload(client, data)
    assert r.status_code == 200, r.text
    scan = r.json()["scan"]
    assert scan["size_bytes"] == len(data)
    stored = json.loads((migration_env["data_dir"] / "migration_scans" / r.json()["scan_token"] / "scan.json").read_text())
    assert [a["sha256"] for a in stored["artifacts"]] == [sha256(data)]
    baseline = _scan_dirs(migration_env)
    inspected = adapter.inspect_calls

    async def rejected(files, status, detail=None, source=FAKE_KEY):
        resp = await client.post("/migrations/bootstrap/scan", files=files or None, data={"source": source})
        assert resp.status_code == status, resp.text
        if detail is not None:
            assert refusal_text(resp.json()["detail"]) == detail
        assert _scan_dirs(migration_env) == baseline, "a rejected upload left files behind"
        assert adapter.inspect_calls == inspected, "a rejected upload reached the source parser"

    await rejected([], 422, t("migration.choose_file"))
    await rejected(multipart(("empty.fake", b"")), 422, t("migration.err_upload_empty", "en"))
    await rejected(multipart(("a.fake", data), ("b.fake", data)), 422, t("migration.err_upload_one_file", "en"))

    specs = adapter.artifact_specs
    monkeypatch.setattr(adapter, "artifact_specs", (ArtifactSpec("source_file", "Source file", (".fake",), 100),))
    await rejected(multipart(("big.fake", data + b" " * 200)), 413, t("migration.err_file_too_large", "en"))
    monkeypatch.setattr(adapter, "artifact_specs", specs)

    monkeypatch.setattr(store, "MAX_AGGREGATE_BYTES", len(data) - 1)
    await rejected(multipart(("a.fake", data)), 413, t("migration.err_upload_too_large", "en"))
    monkeypatch.setattr(store, "MAX_AGGREGATE_BYTES", 2 * 1024**3)

    real_open = store._open_artifact

    class _FailingFile:
        def __init__(self, path):
            self._fh = real_open(path)
            self.writes = 0

        def write(self, chunk):
            self.writes += 1
            if self.writes > 1:
                raise OSError("disk full")
            return self._fh.write(chunk)

        def close(self):
            self._fh.close()

    monkeypatch.setattr(store, "_open_artifact", _FailingFile)
    await rejected(multipart(("books.fake", data + b" " * 5000)), 500, t("migration.err_store_failed", "en"))
    monkeypatch.setattr(store, "_open_artifact", real_open)
    assert (await session.execute(select(func.count()).select_from(Company))).scalar_one() == 0
    assert (await session.execute(select(func.count()).select_from(User))).scalar_one() == 0
    assert (await session.execute(select(func.count()).select_from(MigrationRun))).scalar_one() == 0

    # The generic body cap lets only the two scan uploads stream through to their own route caps.
    reached: list[str] = []

    async def inner(scope, receive, send):
        reached.append(scope["path"])

    capped = MaxBodySizeMiddleware(inner, 10)
    sent: list[dict] = []

    async def send(message):
        sent.append(message)

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    for path in ("/migrations/bootstrap/scan", "/migrations/scan", "/migrations/scan/decisions"):
        scope = {"type": "http", "method": "POST", "path": path, "headers": [(b"content-length", b"1000")]}
        await capped(scope, receive, send)
    assert reached == ["/migrations/bootstrap/scan", "/migrations/scan"]
    assert any(m.get("status") == 413 for m in sent)


@pytest.mark.asyncio
async def test_migration_rejects_unknown_or_mismatched_source(client, migration_env):
    from celerp.importers.adapters import registry
    from celerp.importers.adapters.base import Artifact

    r = await client.get("/migrations/sources")
    assert r.status_code == 200
    by_key = {s["key"]: s for s in r.json()}
    assert set(by_key) == {FAKE_KEY, "manager_io"}
    assert by_key["manager_io"]["display_name"] == "Manager.io"
    assert by_key[FAKE_KEY]["artifacts"][0]["extensions"] == [".fake"]

    cases = [
        (fake_bytes(), "not_a_source", t("migration.err_source_unavailable", "en")),
        (fake_bytes(), "manager_io",
         '"books.fake" is not a Manager.io file. Accepted: Manager business file (.manager).'),
        (b"PK\x03\x04 a spreadsheet", None,
         {f'Celerp cannot read "books.fake" yet. Accepted: {first}, {second}.'
          for first, second in (("Source file (.fake)", "Manager business file (.manager)"),
                                ("Manager business file (.manager)", "Source file (.fake)"))}),
        (fake_bytes(fake_spec(unreadable=True)), FAKE_KEY, "This file is damaged."),
    ]
    for data, source, detail in cases:
        r = await scan_upload(client, data, source=source)
        assert r.status_code == 422, r.text
        assert refusal_text(r.json()["detail"]) in (detail if isinstance(detail, set) else {detail})
        assert _scan_dirs(migration_env) == set()

    assert registry.get_adapter("not_a_source") is None
    path = migration_env["data_dir"] / "probe.fake"
    path.write_bytes(fake_bytes())
    probe = [Artifact(path, "probe.fake", path.stat().st_size, sha256(path.read_bytes()))]
    assert registry.detect_adapter(probe) is migration_env["adapter"]


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["detect", "inspect"])
async def test_upload_unreadable_on_disk_is_refused_by_name(client, migration_env, monkeypatch, stage):
    """A stored upload that the disk stops serving while it is recognised or read is refused as
    unreadable, naming the file, and leaves no scan behind."""
    from celerp.importers.adapters import registry

    def gone(*args, **kwargs):
        raise OSError("device removed")
    if stage == "detect":
        monkeypatch.setattr(registry, "detect_adapter", gone)
    else:
        monkeypatch.setattr(migration_env["adapter"], "inspect", gone)
    r = await scan_upload(client, fake_bytes())
    assert r.status_code == 422, r.text
    assert refusal_text(r.json()["detail"]) == t("migration.err_export_unreadable", name='"books.fake"')
    assert _scan_dirs(migration_env) == set()


@pytest.mark.asyncio
async def test_scan_token_is_scoped_expiring_and_tamper_safe(client, session, migration_env, code_config, monkeypatch):
    from celerp.models.migration import MigrationRun
    from celerp.services import migration_scan_store as store

    data = fake_bytes()
    r = await scan_upload(client, data, headers={"X-Setup-Code": code_config})
    assert r.status_code == 200, r.text
    token = r.json()["scan_token"]
    assert re.fullmatch(r"[A-Za-z0-9_-]{43}", token)
    assert token not in json.dumps(dict(r.headers))
    directory = migration_env["data_dir"] / "migration_scans" / token
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    files = [p for p in directory.iterdir() if p.is_file()]
    assert files and all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in files)
    raw = (directory / "scan.json").read_text()
    for secret in (code_config, "access_token", "refresh_token"):
        assert secret not in raw

    bootstrap = ("bootstrap", None)
    assert store.load_scan(token, owner=bootstrap).token == token
    for bad_token, owner in ((token, store.company_owner(uuid.uuid4(), uuid.uuid4())), ("../" + token[3:], bootstrap), ("x" * 43, bootstrap)):
        with pytest.raises(store.ScanStoreError) as exc:
            store.load_scan(bad_token, owner=owner)
        assert (exc.value.status_code, exc.value.detail) == (410, EXPIRED)

    # Replacing the file issues a new token and removes the previous scan.
    r = await scan_upload(client, data, headers={"X-Setup-Code": code_config})
    new_token = r.json()["scan_token"]
    assert new_token != token and not directory.exists()
    with pytest.raises(store.ScanStoreError):
        store.load_scan(token, owner=bootstrap)
    token, directory = new_token, migration_env["data_dir"] / "migration_scans" / new_token

    # Concurrent updates to one token are serialized by the per-token lock.
    real_write = store._write_json
    active, overlaps = [0], [0]
    guard = threading.Lock()

    def slow_write(path, payload):
        with guard:
            active[0] += 1
            overlaps[0] = max(overlaps[0], active[0])
        time.sleep(0.2)
        real_write(path, payload)
        with guard:
            active[0] -= 1

    monkeypatch.setattr(store, "_write_json", slow_write)
    from celerp.importers.adapters.base import MigrationDecisions
    saved_scan = store.load_scan(token, owner=bootstrap)
    threads = [threading.Thread(target=store.save_decisions, args=(saved_scan, MigrationDecisions(mode="full_history")))
               for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert overlaps[0] == 1
    monkeypatch.setattr(store, "_write_json", real_write)

    # A token held by another request past the lock budget is refused, and the scan is kept.
    # Only the contending save runs the real lock with a 0.5 second budget.
    from celerp import config_store
    real_hold_lock = config_store.hold_lock

    def _hold_with_test_budget(lock_path, budget=0.5):
        return real_hold_lock(lock_path, budget)

    saved = (directory / "scan.json").read_bytes()
    release = real_hold_lock(str(directory / ".lock"))
    try:
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(config_store, "hold_lock", _hold_with_test_budget)
            t0 = time.monotonic()
            with pytest.raises(store.ScanStoreError) as exc:
                store.save_decisions(saved_scan, MigrationDecisions(mode="full_history"))
            waited = time.monotonic() - t0
    finally:
        release()
    assert (exc.value.status_code, exc.value.detail) == (409, "This scan is being updated. Try again in a moment.")
    assert 0.4 <= waited < 2.0, f"did not wait for the test budget (waited {waited:.2f}s)"
    assert (directory / "scan.json").read_bytes() == saved
    assert store.load_scan(token, owner=bootstrap).token == token
    assert not (directory / ".lock").exists()

    # A stored path pointing outside the scan directory is refused and the scan removed.
    payload = json.loads((directory / "scan.json").read_text())
    good = json.loads(json.dumps(payload))
    payload["artifacts"][0]["stored_name"] = "../../outside"
    (directory / "scan.json").write_text(json.dumps(payload))
    with pytest.raises(store.ScanStoreError) as exc:
        store.load_scan(token, owner=bootstrap)
    assert exc.value.status_code == 410 and not directory.exists()

    # An artifact changed after the scan is refused when a run is created from it.
    r = await scan_upload(client, data, headers={"X-Setup-Code": code_config})
    token = r.json()["scan_token"]
    directory = migration_env["data_dir"] / "migration_scans" / token
    artifact = directory / good["artifacts"][0]["stored_name"]
    artifact.write_bytes(artifact.read_bytes() + b"tampered")
    with pytest.raises(store.ScanStoreError) as exc:
        store.verify_unchanged(token, owner=bootstrap)
    assert exc.value.status_code == 409 and not directory.exists()

    # Expiry.
    r = await scan_upload(client, data, headers={"X-Setup-Code": code_config})
    token = r.json()["scan_token"]
    now = time.time()
    monkeypatch.setattr(store, "_now", lambda: now + store.SCAN_TTL_SECONDS + 1)
    with pytest.raises(store.ScanStoreError) as exc:
        store.load_scan(token, owner=bootstrap)
    assert (exc.value.status_code, exc.value.detail) == (410, EXPIRED)
    monkeypatch.setattr(store, "_now", time.time)

    # Neither the run row nor the run's files hold the scan token, the setup code or auth tokens.
    r = await scan_upload(client, data, headers={"X-Setup-Code": code_config})
    token = r.json()["scan_token"]
    assert (await save_decisions(client, token)).status_code == 200
    r = await client.post("/migrations/bootstrap/start", headers={"X-Setup-Code": code_config}, json={
        "scan_token": token, "company_name": "Moved Co", "timezone": "UTC", "name": "Owner",
        "email": "owner@example.com", "password": "ownerpw123"})
    assert r.status_code == 201, r.text
    body = r.json()
    row = (await session.execute(text(
        "SELECT row_to_json(m)::text FROM migration_runs m WHERE id = :id"), {"id": body["run_id"]})).scalar_one()
    run_files = "".join(p.read_text(errors="ignore") for p in _run_dir(migration_env, body["run_id"]).rglob("*.json"))
    for secret in (token, code_config, body["access_token"], body["refresh_token"]):
        assert secret not in row and secret not in run_files
    assert (await session.execute(select(func.count()).select_from(MigrationRun))).scalar_one() == 1


async def test_reserved_scan_refuses_another_owner_and_a_token_it_did_not_reserve(migration_env):
    """A reserved scan takes parts only from the login that reserved it; another login, or the
    token of an uploaded scan (never reserved), is told the scan has expired."""
    from celerp.services import migration_scan_store as store

    owner, other = store.company_owner(uuid.uuid4(), uuid.uuid4()), store.company_owner(uuid.uuid4(), uuid.uuid4())
    token = store.reserve(owner)
    store.write_part(token, "Invoices.json", [b"[]"], owner=owner)
    uploaded = (await store.create_scan(upload_parts(("books.fake", fake_bytes())), owner=owner)).token
    for refused_token, refused_owner in ((token, other), (uploaded, owner)):
        for call in (lambda: store.write_part(refused_token, "Invoices.json", [b"[]"], owner=refused_owner),
                     lambda: store.read_part(refused_token, "Invoices.json", owner=refused_owner)):
            with pytest.raises(store.ScanStoreError) as exc:
                call()
            assert (exc.value.status_code, exc.value.detail) == (410, EXPIRED)
    assert store.read_part(token, "Invoices.json", owner=owner) == b"[]"


async def test_reserved_scan_part_refused_past_the_cap_by_its_own_chunks(migration_env, monkeypatch):
    """The cap counts every chunk of the part being written, not only the parts already stored:
    one part whose chunks together pass it is refused and leaves nothing behind; a part never
    written reads as none."""
    from celerp.services import migration_scan_store as store

    owner = store.company_owner(uuid.uuid4(), uuid.uuid4())
    token = store.reserve(owner)
    monkeypatch.setattr(store, "MAX_AGGREGATE_BYTES", 10)
    assert store.write_part(token, "a.json", [b"12345", b"12345"], owner=owner) == 10
    with pytest.raises(store.ScanStoreError) as exc:
        store.write_part(token, "b.json", [b"1"], owner=owner)
    assert (exc.value.status_code, exc.value.detail) == (413, t("migration.err_upload_too_large"))
    with pytest.raises(store.ScanStoreError) as exc:
        store.write_part(token, "a.json", [b"123456", b"12345"], owner=owner)
    assert exc.value.status_code == 413
    assert store.read_part(token, "a.json", owner=owner) == b"1234512345"
    assert store.read_part(token, "b.json", owner=owner) is None
    assert sorted(p.name for p in (store._scans_root() / token / store._PARTS).iterdir()) == ["a.json"]


async def test_a_scanned_file_the_disk_does_not_answer_for_is_not_read_and_a_missing_one_expires(migration_env, monkeypatch):
    """Checking a scan's files before a run starts: a file the disk does not answer for is refused
    as not read (try again, the scan kept), never as a failed save; a file that is gone expires
    the scan."""
    from celerp.services import migration_scan_store as store

    owner = store.company_owner(uuid.uuid4(), uuid.uuid4())
    token = (await store.create_scan(upload_parts(("books.fake", fake_bytes())), owner=owner)).token
    directory = store._scans_root() / token

    def disk_fails(*args, **kwargs):
        raise OSError(5, "Input/output error")
    with monkeypatch.context() as mp:
        mp.setattr(store, "file_sha256", disk_fails)
        with pytest.raises(store.ScanStoreError) as exc:
            store.verify_unchanged(token, owner=owner)
    assert (exc.value.status_code, exc.value.detail) == (503, t(store.NOT_READ))
    assert store.verify_unchanged(token, owner=owner).token == token

    artifact = store.load_scan(token, owner=owner).artifacts[0].path
    artifact.unlink()
    with pytest.raises(store.ScanStoreError) as exc:
        store.verify_unchanged(token, owner=owner)
    assert (exc.value.status_code, exc.value.detail) == (410, t(store.EXPIRED)) and not directory.exists()


async def test_a_scan_whose_record_cannot_be_read_for_a_moment_is_kept(migration_env, monkeypatch):
    """A recorded scan whose record cannot be read from disk for a moment is kept: opening it is
    refused as not read (never as expired), the startup purge leaves it, and once the disk answers
    it opens again. It is purged only once no scan could still be kept by its record."""
    import pathlib

    from celerp.services import migration_scan_store as store

    owner = store.company_owner(uuid.uuid4(), uuid.uuid4())
    token = (await store.create_scan(upload_parts(("books.fake", fake_bytes())), owner=owner)).token
    directory = store._scans_root() / token
    real_read_text = pathlib.Path.read_text

    def record_unreadable(path, *args, **kwargs):
        if path == directory / "scan.json":
            raise OSError(5, "Input/output error")
        return real_read_text(path, *args, **kwargs)
    with monkeypatch.context() as mp:
        mp.setattr(pathlib.Path, "read_text", record_unreadable)
        with pytest.raises(store.ScanStoreError) as exc:
            store.load_scan(token, owner=owner)
        assert (exc.value.status_code, exc.value.detail) == (503, t(store.NOT_READ))
        assert store.purge_expired() == 0
        assert directory.is_dir()
    assert store.load_scan(token, owner=owner).token == token
    now = time.time()
    with monkeypatch.context() as mp:
        mp.setattr(pathlib.Path, "read_text", record_unreadable)
        mp.setattr(store, "_now", lambda: now + store.LONGEST_TTL_SECONDS - 60)
        assert store.purge_expired() == 0 and directory.is_dir()
        mp.setattr(store, "_now", lambda: now + store.LONGEST_TTL_SECONDS + 60)
        assert store.purge_expired() == 1 and not directory.exists()


def test_an_upload_still_being_written_is_kept_past_the_scan_ttl(migration_env):
    """A directory with no record yet is an upload being received: one appended to for longer
    than SCAN_TTL (a large file over a slow link) is kept while it is still written, though the
    directory itself has not changed, and let go once nothing in it was written for SCAN_TTL."""
    import os
    from celerp.services import migration_scan_store as store

    _, directory = store._new_directory()
    upload = directory / "books.qbw"
    upload.write_bytes(b"x" * 1024)
    now = time.time()
    began = now - 2 * store.SCAN_TTL_SECONDS
    os.utime(directory, (began, began))
    assert store.purge_expired() == 0 and upload.is_file()
    os.utime(upload, (now - store.SCAN_TTL_SECONDS - 60,) * 2)
    os.utime(directory, (began, began))
    assert store.purge_expired() == 1 and not directory.exists()


async def test_a_scan_belongs_to_the_company_it_was_started_in(migration_env):
    """One login, two companies: a scan recorded in one company, a Xero read finishing or a
    file uploaded, never reads, replaces or deletes the other company's scan, while in one
    company a new scan still replaces the previous one. An in-company owner that names no
    company is refused before anything is written."""
    from celerp.services import migration_scan_store as store

    login = uuid.uuid4()
    in_a, in_b = store.company_owner(login, uuid.uuid4()), store.company_owner(login, uuid.uuid4())

    async def finished_read(owner) -> str:
        token = store.reserve(owner)
        store.write_part(token, "books.fake", [fake_bytes()], owner=owner)
        return (await store.scan_reserved(token, "books.fake", owner=owner)).token

    async def uploaded(owner) -> str:
        return (await store.create_scan(upload_parts(("books.fake", fake_bytes())), owner=owner)).token

    read_a = await finished_read(in_a)
    read_b = await finished_read(in_b)
    upload_b = await uploaded(in_b)
    assert store.recorded(read_a, owner=in_a), "company B's scans deleted company A's finished read"
    assert not store.recorded(read_b, owner=in_b)  # in company B the upload replaced its read
    for token, owner in ((read_a, in_b), (upload_b, in_a)):
        with pytest.raises(store.ScanStoreError) as exc:
            store.load_scan(token, owner=owner)
        assert (exc.value.status_code, exc.value.detail) == (410, EXPIRED)
    upload_a = await uploaded(in_a)
    assert not store.recorded(read_a, owner=in_a) and store.recorded(upload_a, owner=in_a)
    assert store.load_scan(upload_b, owner=in_b).token == upload_b
    before = _scan_dirs(migration_env)
    for nameless in (("user", login), ("user", login, None), ("user", None, uuid.uuid4())):
        with pytest.raises(ValueError):
            store.reserve(nameless)
        with pytest.raises(ValueError):
            await uploaded(nameless)
    assert _scan_dirs(migration_env) == before


async def test_reserved_scan_disk_failures_refused_and_a_damaged_reservation_purged(migration_env, monkeypatch):
    """A part that cannot be written, parts that cannot be read back and a part that cannot
    be moved in to be scanned are each refused as a storage failure, leaving no half-written
    part; a reservation whose record cannot be read is purged once no scan could still be kept
    by it, a sound one kept."""
    import pathlib

    from celerp.services import migration_scan_store as store

    owner = store.company_owner(uuid.uuid4(), uuid.uuid4())
    token = store.reserve(owner)
    store.write_part(token, "Invoices.json", [b"[]"], owner=owner)
    parts = store._scans_root() / token / "parts"

    def disk_fails(*args, **kwargs):
        raise OSError(5, "Input/output error")
    # A write the disk refuses is a store failure; a read it does not answer is not read, the part kept.
    for patched, call, refused in (((store.os, "replace"), lambda: store.write_part(token, "Contacts.json", [b"[]"], owner=owner),
                                    (500, t(store.STORE_FAILED))),
                                   ((pathlib.Path, "read_bytes"), lambda: store.read_part(token, "Invoices.json", owner=owner),
                                    (503, t(store.NOT_READ)))):
        with monkeypatch.context() as mp:
            mp.setattr(*patched, disk_fails)
            with pytest.raises(store.ScanStoreError) as exc:
                call()
        assert (exc.value.status_code, exc.value.detail) == refused
    assert sorted(p.name for p in parts.iterdir()) == ["Invoices.json"]
    with monkeypatch.context() as mp:
        mp.setattr(store.os, "replace", disk_fails)
        with pytest.raises(store.ScanStoreError) as exc:
            await store.scan_reserved(token, "Invoices.json", owner=owner)
    assert (exc.value.status_code, exc.value.detail) == (500, t(store.STORE_FAILED))
    assert not (store._scans_root() / token).exists()
    token = store.reserve(owner)  # the scan is read, then recording it fails: refused, nothing kept
    store.write_part(token, "books.fake", [fake_bytes()], owner=owner)
    real_write_json = store._write_json

    def scan_json_fails(path, payload):
        if path.name == "scan.json":
            raise OSError(28, "No space left on device")
        real_write_json(path, payload)
    with monkeypatch.context() as mp:
        mp.setattr(store, "_write_json", scan_json_fails)
        with pytest.raises(store.ScanStoreError) as exc:
            await store.scan_reserved(token, "books.fake", owner=owner)
    assert (exc.value.status_code, exc.value.detail) == (500, t(store.STORE_FAILED))
    assert not (store._scans_root() / token).exists()

    damaged, sound = store.reserve(owner), store.reserve(owner)
    (store._scans_root() / damaged / "reserved.json").write_text("not a reservation")
    assert store.purge_expired() == 0  # no scan is let go before its record could have kept it
    assert (store._scans_root() / damaged).is_dir()
    assert store.read_part(sound, "Invoices.json", owner=owner) is None
    now = time.time()
    monkeypatch.setattr(store, "_now", lambda: now + store.LONGEST_TTL_SECONDS + 60)
    store.purge_expired()
    assert not (store._scans_root() / damaged).exists()


@pytest.mark.asyncio
async def test_migration_source_retention_and_cleanup(real_engine, migration_env, monkeypatch):
    from celerp.services import migration_scan_store as store
    from celerp.services import migrations

    owner = store.company_owner(uuid.uuid4(), uuid.uuid4())

    # Unusable scan: nothing is kept.
    with pytest.raises(store.ScanStoreError) as exc:
        await store.create_scan(upload_parts(("bad.fake", fake_bytes(fake_spec(unreadable=True)))), owner=owner)
    assert exc.value.status_code == 422 and _scan_dirs(migration_env) == set()

    # A valid scan survives Back within its TTL, then expires and is purged.
    scan = await store.create_scan(upload_parts(("books.fake", fake_bytes())), owner=owner)
    store.save_decisions(*migrations.decide(scan, {"mode": "full_history"}))
    again = store.load_scan(scan.token, owner=owner)
    assert again.decisions is not None and all(a.path.exists() for a in again.artifacts)
    now = time.time()
    monkeypatch.setattr(store, "_now", lambda: now + store.SCAN_TTL_SECONDS + 1)
    assert store.purge_expired() == 1
    assert _scan_dirs(migration_env) == set()
    monkeypatch.setattr(store, "_now", time.time)

    async def view(run_id):
        async with maker(real_engine)() as s:
            run = await creator_run(s, run_id)
            return await migrations.run_view(s, run)

    async def finish(run_id):
        async with maker(real_engine)() as s:
            await finalize_run(s, await creator_run(s, run_id))

    # Completion deletes the source.
    done, _, _ = await staged_run(real_engine, email="done@example.com")
    assert _run_dir(migration_env, done).exists()
    await migrations.run_migration(done)
    await finish(done)
    assert not _run_dir(migration_env, done).exists()
    assert (await view(done))["source_deleted"] is True

    # Discard deletes the source.
    dropped, _, _ = await staged_run(real_engine, email="dropped@example.com")
    async with maker(real_engine)() as s:
        run = await creator_run(s, dropped)
        await migrations.discard(s, run)
    assert not _run_dir(migration_env, dropped).exists()

    # A failed run keeps its source only within the retention limit shown to the user.
    migration_env["sink"].fail_on = {"loc-1": 1}
    failed, _, _ = await staged_run(real_engine, email="failed@example.com")
    await migrations.run_migration(failed)
    run = await load_run(real_engine, failed)
    assert run.status == "failed"
    shown = await view(failed)
    assert shown["retention_until"] == (run.heartbeat_at + timedelta(days=migrations.RETENTION_DAYS)).isoformat()
    async with maker(real_engine)() as s:
        await migrations.purge_run_sources(s)
    assert _run_dir(migration_env, failed).exists()
    async with real_engine.begin() as conn:
        await conn.execute(text("UPDATE migration_runs SET heartbeat_at = :t WHERE id = :id"), {
            "t": datetime.now(timezone.utc) - timedelta(days=migrations.RETENTION_DAYS + 1), "id": failed})
    async with maker(real_engine)() as s:
        assert await migrations.purge_run_sources(s) == 1
    assert not _run_dir(migration_env, failed).exists()
    assert (await view(failed))["source_deleted"] is True

    # A deletion that fails is recorded on the run, never reported as deleted, and retried.
    stuck, _, _ = await staged_run(real_engine, email="stuck@example.com")
    await migrations.run_migration(stuck)

    def refuse(path):
        raise OSError("device busy")

    real_remove = store._remove_tree
    monkeypatch.setattr(store, "_remove_tree", refuse)
    await finish(stuck)
    run = await load_run(real_engine, stuck)
    assert run.status == "completed"
    assert "device busy" in run.source_summary["source_cleanup"]
    shown = await view(stuck)
    assert shown["source_deleted"] is False
    monkeypatch.setattr(store, "_remove_tree", real_remove)
    async with maker(real_engine)() as s:
        assert await migrations.purge_run_sources(s) == 1
    run = await load_run(real_engine, stuck)
    assert "source_cleanup" not in run.source_summary
    assert not _run_dir(migration_env, stuck).exists()
    assert await count(real_engine, "migration_runs") == 3


@pytest.mark.asyncio
async def test_save_decisions_storage_failure_is_reported_and_keeps_the_scan(migration_env, monkeypatch):
    from celerp import config_store
    from celerp.importers.adapters.base import MigrationDecisions
    from celerp.services import migration_scan_store as store

    owner = store.company_owner(uuid.uuid4(), uuid.uuid4())
    scan = await store.create_scan(upload_parts(("books.fake", fake_bytes())), owner=owner)
    directory = migration_env["data_dir"] / "migration_scans" / scan.token
    before = (directory / "scan.json").read_bytes()
    decisions = MigrationDecisions(mode="full_history")

    def refuse(*args, **kwargs):
        raise OSError("disk full")

    real_replace = store.os.replace
    for target, name, replacement in ((store.os, "replace", refuse),
                                      (config_store, "hold_lock", refuse)):
        with monkeypatch.context() as patched, pytest.raises(store.ScanStoreError) as exc:
            patched.setattr(target, name, replacement)
            store.save_decisions(scan, decisions)
        assert (exc.value.status_code, exc.value.detail) == (500, t("migration.err_store_failed", "en")), name
        assert (directory / "scan.json").read_bytes() == before, name
        kept = sorted(p.name for p in directory.iterdir())
        assert kept == sorted([a.path.name for a in scan.artifacts] + ["scan.json"]), name
        assert store.load_scan(scan.token, owner=owner).decisions is None
    assert store.os.replace is real_replace

    # A scan removed while the request waits for its lock is reported as expired, not as a crash.
    real_hold = config_store.hold_lock

    def removed_first(path, *args, **kwargs):
        store._discard(directory)
        return real_hold(path, *args, **kwargs)

    monkeypatch.setattr(config_store, "hold_lock", removed_first)
    with pytest.raises(store.ScanStoreError) as exc:
        store.save_decisions(scan, decisions)
    assert (exc.value.status_code, exc.value.detail) == (410, EXPIRED)
