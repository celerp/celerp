# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Unit tests for the in-house embedded-Postgres cluster manager
(celerp.embedded_pg internals). Fast: subprocess is mocked; no cluster,
no celerp-postgres needed."""

from __future__ import annotations

import errno
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from celerp import embedded_pg
from ui.i18n import t


# Original _env captured before the autouse fixture patches it, so the ICU test
# can exercise the real logic against a fake celerp_postgres module.
_REAL_ENV = embedded_pg._env


def _ok(*a, **k):
    return subprocess.CompletedProcess(a, 0, stdout="", stderr="")


def _fail(*a, **k):
    k["stdout"].write("boom-out")
    k["stderr"].write("boom-err")
    return subprocess.CompletedProcess(a, 1)


@pytest.fixture(autouse=True)
def _fake_provider(monkeypatch):
    """Manager units never touch real binaries or env-append logic."""
    monkeypatch.setattr(embedded_pg, "_tool", lambda n: f"/fake/bin/{n}")
    monkeypatch.setattr(embedded_pg, "_env", lambda: os.environ.copy())
    embedded_pg._STARTED.clear()


def test_socket_dir_deterministic_and_short(tmp_path):
    deep = tmp_path / ("d" * 60) / ("e" * 60) / "pgdata"
    s1, s2 = embedded_pg._socket_dir(deep), embedded_pg._socket_dir(deep)
    assert s1 == s2                                # same pgdata -> same dir
    assert s1 != embedded_pg._socket_dir(tmp_path / "other")
    # AF_UNIX limit is 107 chars incl. the socket filename (~25 chars)
    assert len(str(s1)) < 60


def test_win_port_persisted_and_reused(tmp_path):
    with patch("socket.socket") as ms:
        ms.return_value.__enter__.return_value.getsockname.return_value = ("127.0.0.1", 54321)
        assert embedded_pg._win_port(tmp_path) == 54321
    # Second call must NOT consult the OS again — the file wins.
    assert embedded_pg._win_port(tmp_path) == 54321
    assert (tmp_path / "celerp.port").read_text() == "54321"


def test_uri_shapes():
    assert (
        embedded_pg._uri("/tmp/celerp-pg-ab12", None, "celerp")
        == "postgresql+asyncpg://postgres@/celerp?host=/tmp/celerp-pg-ab12"
    )
    assert (
        embedded_pg._uri("127.0.0.1", 54321, "celerp")
        == "postgresql+asyncpg://postgres@127.0.0.1:54321/celerp"
    )
    assert ":5432" not in embedded_pg._uri("/s", None, "celerp")


def test_start_skipped_when_running(tmp_path):
    with patch.object(embedded_pg, "_is_running", return_value=True), \
         patch("subprocess.run", side_effect=_ok) as mrun:
        embedded_pg._start(tmp_path)
    started = [c for c in mrun.call_args_list if "start" in str(c)]
    assert not started, "pg_ctl start must not run when the cluster is up"


def test_start_registers_atexit_stop(tmp_path):
    with patch.object(embedded_pg, "_is_running", return_value=False), \
         patch("subprocess.run", side_effect=_ok), \
         patch("atexit.register") as mreg:
        embedded_pg._start(tmp_path)
    assert tmp_path in embedded_pg._STARTED
    mreg.assert_called_once_with(embedded_pg._stop_all)


def test_stop_while_pg_ctl_start_waits_still_stops_the_server_at_exit(tmp_path):
    """pg_ctl start forks the postmaster before it returns: a stop signal (the
    server's handler raises SystemExit) landing while it waits must leave the
    new postmaster owned, so the exit hook stops it."""
    def start_interrupted(cmd, *a, **k):
        if cmd[-1] == "start":
            raise SystemExit(0)
        return _ok(cmd, *a, **k)

    with patch.object(embedded_pg, "_is_running", return_value=False), \
         patch("subprocess.run", side_effect=start_interrupted), \
         patch("atexit.register") as mreg:
        with pytest.raises(SystemExit):
            embedded_pg._start(tmp_path)
    assert tmp_path in embedded_pg._STARTED
    mreg.assert_called_once_with(embedded_pg._stop_all)


@pytest.mark.parametrize("own", [False, True])
def test_ensure_cluster_takes_over_a_running_cluster_only_when_owning(tmp_path, own):
    """A cluster left running by a crashed server is stopped at exit by the
    next server (own=True); other commands leave it running."""
    pgdata = _cluster(embedded_pg.pgdata_dir(tmp_path.resolve()), "1", "4", "5")
    with patch.object(embedded_pg, "_is_running", return_value=True), \
         patch.object(embedded_pg, "_ensure_app_database"), \
         patch("subprocess.run", side_effect=_ok), \
         patch("atexit.register") as mreg:
        embedded_pg.ensure_cluster(tmp_path, own=own)
    assert (pgdata in embedded_pg._STARTED) is own
    assert mreg.called is own


def test_atexit_force_stops_when_pg_ctl_stop_fails(tmp_path):
    embedded_pg._STARTED.add(tmp_path)
    failed = subprocess.CompletedProcess(["pg_ctl"], 1, stdout="", stderr="stop failed")
    with patch.object(embedded_pg, "_exec", return_value=failed), \
         patch.object(embedded_pg, "_force_stop_postmaster") as force:
        embedded_pg._stop_all()

    force.assert_called_once_with(tmp_path)
    assert tmp_path not in embedded_pg._STARTED


def test_start_failure_surfaces_server_log(tmp_path):
    (tmp_path / "server.log").write_text("FATAL: broken pin\n")
    with patch.object(embedded_pg, "_is_running", return_value=False), \
         patch("subprocess.run", side_effect=_fail):
        with pytest.raises(RuntimeError) as ei:
            embedded_pg._start(tmp_path)
    msg = str(ei.value)
    assert "boom-err" in msg and "broken pin" in msg


def test_initdb_failure_surfaces_output(tmp_path):
    with patch("subprocess.run", side_effect=_fail):
        with pytest.raises(RuntimeError, match="initdb failed"):
            embedded_pg._initdb(tmp_path)


def test_wipe_stops_then_removes(tmp_path):
    pgdata = embedded_pg.pgdata_dir(tmp_path)
    pgdata.mkdir(parents=True)
    (pgdata / "PG_VERSION").write_text("17")
    calls = []
    with patch.object(embedded_pg, "_is_running", return_value=True), \
         patch("subprocess.run", side_effect=lambda *a, **k: calls.append(a[0]) or _ok()):
        embedded_pg.wipe(tmp_path)
    assert not pgdata.exists()
    assert any("stop" in c for c in calls[0]), "stop must precede rmtree"


def test_wipe_missing_is_noop(tmp_path):
    embedded_pg.wipe(tmp_path)  # must not raise


def test_env_sets_icu_data_when_bundled(monkeypatch):
    """The real _env must export ICU_DATA iff the provider bundles ICU data
    (musl wheels) — postmaster and initdb both need it there."""
    import sys as _sys

    class FakeCP:
        @staticmethod
        def icu_data_dir():
            return "/site/celerp_postgres/pginstall/share/icu"

    monkeypatch.setitem(_sys.modules, "celerp_postgres", FakeCP)
    assert _REAL_ENV()["ICU_DATA"].endswith("share/icu")

    class FakeCPNone:
        @staticmethod
        def icu_data_dir():
            return None

    monkeypatch.setitem(_sys.modules, "celerp_postgres", FakeCPNone)
    # No bundled data (glibc/mac/win wheels): ambient env passes through untouched.
    assert _REAL_ENV().get("ICU_DATA") == os.environ.get("ICU_DATA")


def test_force_stop_refuses_pid_for_another_process(tmp_path, monkeypatch):
    pgdata = tmp_path / "pgdata"
    pgdata.mkdir()
    (pgdata / "postmaster.pid").write_text("123\n")

    class Other:
        def name(self): return "python"
        def cmdline(self): return ["python", "-D", str(pgdata)]
        def terminate(self): raise AssertionError("unrelated process was terminated")

    import psutil
    monkeypatch.setattr(psutil, "Process", lambda pid: Other())
    embedded_pg._force_stop_postmaster(pgdata)


def test_tool_that_leaves_a_process_running_returns():
    """pg_ctl start leaves the server running with pg_ctl's handles; the call
    returns when pg_ctl does, not when the server exits."""
    leave_running = ("import subprocess, sys; "
                     "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(20)'])")
    began = time.monotonic()
    embedded_pg._run([sys.executable, "-c", leave_running], "start")
    assert time.monotonic() - began < 10


def test_tool_that_never_returns_fails_the_step(tmp_path, monkeypatch):
    with pytest.raises(RuntimeError, match="did not finish within 1s"):
        embedded_pg._run([sys.executable, "-c", "import time; time.sleep(30)"], "stuck", timeout=1)


def test_initdb_gets_its_own_longer_time_bound(tmp_path):
    """initdb on a slow disk under a virus scanner outlasts the other tools' bound; cutting it off
    is what left clusters a later start could not use."""
    with patch("subprocess.run", side_effect=_ok) as run:
        embedded_pg._initdb(tmp_path / "pgdata")
    assert run.call_args.kwargs["timeout"] == embedded_pg._INITDB_TIMEOUT > embedded_pg._TOOL_TIMEOUT


def _cluster(pgdata, *databases):
    """A cluster directory as initdb leaves it, holding `databases` (by OID directory)."""
    (pgdata / "base").mkdir(parents=True)
    (pgdata / "PG_VERSION").write_text("17")
    for oid in databases:
        (pgdata / "base" / oid).mkdir()
    return pgdata


@pytest.mark.parametrize("databases", [("1", "4", "5"), ("1", "4", "16384")],
                         ids=["finished", "holds-an-app-database"])
def test_a_cluster_initdb_finished_or_holding_data_is_never_rebuilt(tmp_path, monkeypatch, databases):
    pgdata = _cluster(embedded_pg.pgdata_dir(tmp_path.resolve()), *databases)
    (pgdata / "base" / databases[-1] / "keep").write_text("rows")
    monkeypatch.setattr(embedded_pg, "_initdb",
                        lambda *_: (_ for _ in ()).throw(AssertionError("initdb ran")))
    monkeypatch.setattr(embedded_pg, "_start", lambda p: ("/sock", None))
    monkeypatch.setattr(embedded_pg, "_ensure_app_database", lambda h, p: None)
    assert embedded_pg.ensure_cluster(tmp_path).endswith("/celerp?host=/sock")
    assert (pgdata / "base" / databases[-1] / "keep").read_text() == "rows"


def _boot_fakes(monkeypatch, initdb):
    monkeypatch.setattr(embedded_pg, "_initdb", initdb)
    monkeypatch.setattr(embedded_pg, "_start", lambda p: ("/sock", None))
    monkeypatch.setattr(embedded_pg, "_ensure_app_database", lambda h, p: None)
    monkeypatch.setattr(embedded_pg, "stop_cluster", lambda c: None)
    monkeypatch.setattr(embedded_pg, "_force_stop_postmaster", lambda p: None)


def _finished_initdb(built):
    def initdb(pgdata):
        built.append(pgdata)
        _cluster(pgdata, "1", "4", "5")
    return initdb


def _staging(pgdata):
    return pgdata.with_name(pgdata.name + "-initdb")


def test_a_first_setup_cut_off_in_place_is_built_again_beside_it_and_moved_in(tmp_path, monkeypatch):
    """An earlier release ran initdb in the data folder itself and was cut off (its start then wrote
    the server log there): the folder holds only initdb's files and no database, so it is replaced by
    a cluster built in a separate folder and moved into place."""
    pgdata = _cluster(embedded_pg.pgdata_dir(tmp_path.resolve()), "1", "4")
    (pgdata / "server.log").write_text("left by a start on a cut-off initdb")
    built = []
    _boot_fakes(monkeypatch, _finished_initdb(built))
    embedded_pg.ensure_cluster(tmp_path)
    assert built == [_staging(pgdata) / pgdata.name]
    assert not _staging(pgdata).exists() and (pgdata / "base" / "5").is_dir()
    assert not (pgdata / "server.log").exists()
    assert sorted(p.name for p in pgdata.parent.iterdir()) == ["pgdata"]


def test_a_first_setup_cut_off_while_building_is_built_again_on_the_next_start(tmp_path, monkeypatch):
    """initdb stopped part way (window closed, time bound) leaves only the separate folder: the data
    folder is never created, so the next start removes what was left and builds again."""
    pgdata = embedded_pg.pgdata_dir(tmp_path.resolve())

    def cut_off(target):
        (target / "base").mkdir(parents=True)
        (target / "partial").write_text("cut off")
        raise RuntimeError("embedded PostgreSQL initdb failed")

    _boot_fakes(monkeypatch, cut_off)
    with pytest.raises(RuntimeError, match="initdb failed"):
        embedded_pg.ensure_cluster(tmp_path)
    assert not pgdata.exists()
    built = []
    _boot_fakes(monkeypatch, _finished_initdb(built))
    embedded_pg.ensure_cluster(tmp_path)
    assert built and (pgdata / "base" / "5").is_dir() and not (pgdata / "partial").exists()
    assert sorted(p.name for p in pgdata.parent.iterdir()) == ["pgdata"]


def test_a_setup_folder_left_by_a_start_killed_mid_initdb_is_cleared_as_its_own(tmp_path, monkeypatch):
    """A start killed during initdb (no cleanup ran) leaves the setup folder with its owner file: the
    next start knows the folder as its own by identity, clears it and builds the cluster."""
    pgdata = embedded_pg.pgdata_dir(tmp_path.resolve())

    def killed(target):
        (target / "base").mkdir(parents=True)
        raise KeyboardInterrupt  # stands in for the process ending: cleanup is undone below

    _boot_fakes(monkeypatch, killed)
    owner = _staging(pgdata).with_name(_staging(pgdata).name + ".owner")
    with patch("shutil.rmtree"), pytest.raises(KeyboardInterrupt):
        embedded_pg.ensure_cluster(tmp_path)
    assert (_staging(pgdata) / pgdata.name / "base").is_dir() and owner.is_file()
    built = []
    _boot_fakes(monkeypatch, _finished_initdb(built))
    embedded_pg.ensure_cluster(tmp_path)
    assert built and (pgdata / "base" / "5").is_dir()
    assert sorted(p.name for p in pgdata.parent.iterdir()) == ["pgdata"]


@pytest.mark.parametrize("owner_text", [None, "1:2:not-this-folder"], ids=["no-owner-file", "other-identity"])
def test_a_setup_folder_this_code_did_not_make_is_kept_and_stops_the_start(tmp_path, monkeypatch, owner_text):
    """A folder at the setup path that is not positively this code's (no owner file, or one naming a
    different folder) and is not empty may be someone's data: the start stops, saying so, and
    deletes nothing."""
    pgdata = embedded_pg.pgdata_dir(tmp_path.resolve())
    staging = _staging(pgdata)
    staging.mkdir(parents=True)
    (staging / "theirs").write_text("keep me")
    if owner_text:
        staging.with_name(staging.name + ".owner").write_text(owner_text)
    _boot_fakes(monkeypatch, Mock(side_effect=AssertionError("initdb ran")))
    with pytest.raises(embedded_pg.ClusterSetupRefused) as refused:
        embedded_pg.ensure_cluster(tmp_path)
    assert str(refused.value) == t("error.database_setup_folder_foreign", folder=str(staging))
    assert (staging / "theirs").read_text() == "keep me"
    assert not staging.with_name(staging.name + ".lock").exists()


def test_an_empty_setup_folder_is_removed_and_the_cluster_built(tmp_path, monkeypatch):
    pgdata = embedded_pg.pgdata_dir(tmp_path.resolve())
    _staging(pgdata).mkdir(parents=True)
    built = []
    _boot_fakes(monkeypatch, _finished_initdb(built))
    embedded_pg.ensure_cluster(tmp_path)
    assert built and (pgdata / "base" / "5").is_dir() and not _staging(pgdata).exists()


def test_a_data_folder_holding_other_files_but_no_database_is_kept_and_stops_the_start(tmp_path, monkeypatch):
    """Only initdb's own files mark a cut-off setup; a data folder holding anything else (a backup
    copied in, a folder restored by hand) is never cleared: the start stops with every file kept."""
    pgdata = _cluster(embedded_pg.pgdata_dir(tmp_path.resolve()), "1", "4")
    (pgdata / "something-of-theirs").write_text("keep me")
    files = _files(pgdata)
    _boot_fakes(monkeypatch, Mock(side_effect=AssertionError("initdb ran")))
    with pytest.raises(embedded_pg.ClusterSetupRefused) as refused:
        embedded_pg.ensure_cluster(tmp_path)
    assert str(refused.value) == t("error.database_folder_not_a_cluster", folder=str(pgdata))
    assert _files(pgdata) == files and not _staging(pgdata).exists()


def _lock(pgdata):
    return _staging(pgdata).with_name(_staging(pgdata).name + ".lock")


@pytest.mark.parametrize("held_by", ["live-start", "half-written"])
def test_a_second_start_while_another_sets_up_the_database_stops_and_says_so(tmp_path, monkeypatch, held_by):
    """Two starts at once (the server and a command, two windows) never set up the same folder: the
    one finding a live setup lock stops, saying to wait, and touches nothing; the lock stays the
    other start's."""
    pgdata = embedded_pg.pgdata_dir(tmp_path.resolve())
    _lock(pgdata).write_text(f"{os.getppid()}\n" if held_by == "live-start" else "")
    _boot_fakes(monkeypatch, Mock(side_effect=AssertionError("initdb ran")))
    with pytest.raises(embedded_pg.ClusterSetupRefused) as refused:
        embedded_pg.ensure_cluster(tmp_path)
    assert str(refused.value) == t("error.database_setup_busy", folder=str(pgdata))
    assert _lock(pgdata).exists() and not pgdata.exists() and not _staging(pgdata).exists()


@pytest.mark.parametrize("left_by", ["ended-start", "aged-out"])
def test_a_setup_lock_left_by_a_start_that_ended_is_taken_over(tmp_path, monkeypatch, left_by):
    pgdata = embedded_pg.pgdata_dir(tmp_path.resolve())
    lock = _lock(pgdata)
    if left_by == "ended-start":
        child = subprocess.run([sys.executable, "-c", "import os; print(os.getpid())"],
                               capture_output=True, text=True, check=True)
        lock.write_text(child.stdout)
    else:
        lock.write_text(f"{os.getppid()}\n")
        old = time.time() - embedded_pg._LOCK_STALE_S - 1
        os.utime(lock, (old, old))
    built = []
    _boot_fakes(monkeypatch, _finished_initdb(built))
    embedded_pg.ensure_cluster(tmp_path)
    assert built and (pgdata / "base" / "5").is_dir() and not lock.exists()


def test_two_starts_taking_over_the_same_ended_setup_lock_never_both_hold_it(tmp_path, monkeypatch):
    """Two first starts judge the same lock, left by a start that ended, as stale. The other one
    takes it over before this one acts on its judgement: this one never removes the other's
    fresh lock, so only one of them sets up the database and this one says to wait."""
    import psutil
    pgdata = embedded_pg.pgdata_dir(tmp_path.resolve())
    lock = _lock(pgdata)
    child = subprocess.run([sys.executable, "-c", "import os; print(os.getpid())"],
                           capture_output=True, text=True, check=True)
    lock.write_text(child.stdout)
    old = time.time() - 60
    os.utime(lock, (old, old))
    real_exists, other = psutil.pid_exists, []

    def pid_exists(pid):
        alive = real_exists(pid)
        if not other:  # this start has judged the lock; the other start now runs whole
            other.append(pid)
            with patch.object(os, "getpid", os.getppid):
                embedded_pg._take_setup_lock(lock, pgdata)
        return alive
    monkeypatch.setattr(psutil, "pid_exists", pid_exists)
    with pytest.raises(embedded_pg.ClusterSetupRefused):
        embedded_pg._take_setup_lock(lock, pgdata)
    assert other and lock.read_text() == f"{os.getppid()}\n", "this start removed the other start's lock"


class _Killed(BaseException):
    """A start's process ending at this point: nothing after it runs, not even its cleanup."""


def _count_takeover_changes(monkeypatch, files, after_change):
    """Call `after_change()` after each change the setup lock takeover makes to a file under
    `files` (create, write, flush, remove). Once it raises _Killed the start makes no further
    change, as a process that ended makes none."""
    real_open, real_write, real_fsync, real_unlink = os.open, os.write, os.fsync, Path.unlink
    fds, dead = set(), []

    def change(do):
        if dead:
            return None
        out = do()
        try:
            after_change()
        except _Killed:
            dead.append(True)
            raise
        return out

    def open_(path, flags, *a):
        if not (str(path).startswith(str(files)) and flags & os.O_CREAT):
            return real_open(path, flags, *a)
        fd = real_open(path, flags, *a)
        fds.add(fd)
        change(lambda: None)
        return fd

    def unlink(self, missing_ok=False):
        if not str(self).startswith(str(files)):
            return real_unlink(self, missing_ok=missing_ok)
        return change(lambda: real_unlink(self, missing_ok=missing_ok))
    monkeypatch.setattr(os, "open", open_)
    monkeypatch.setattr(os, "write", lambda fd, b: change(lambda: real_write(fd, b)) if fd in fds
                        else real_write(fd, b))
    monkeypatch.setattr(os, "fsync", lambda fd: change(lambda: real_fsync(fd)) if fd in fds
                        else real_fsync(fd))
    monkeypatch.setattr(Path, "unlink", unlink)


def test_a_start_stopped_after_any_change_of_the_lock_takeover_never_refuses_later_starts(
        tmp_path, monkeypatch):
    """A first start takes over the lock an ended start left and is stopped right after each
    change it makes to the lock or a takeover mark, in turn, until a run makes every change.
    After each stop the next start takes the lock (at once, or once a half-written file the
    stopped start left has aged out, as a half-written lock does), and of two next starts, the
    second running whole right after each change of the first, exactly one holds the lock."""
    ended = int(subprocess.run([sys.executable, "-c", "import os; print(os.getpid())"],
                               capture_output=True, text=True, check=True).stdout)
    pids = [os.getpid()]
    monkeypatch.setattr(os, "getpid", lambda: pids[-1])
    old = time.time() - embedded_pg._LOCK_STALE_S - 60

    def take(lock, pid):
        pids.append(pid)
        try:
            embedded_pg._take_setup_lock(lock, lock.parent / "pg")
            return True
        except embedded_pg.ClusterSetupRefused:
            return False
        finally:
            pids.pop()

    def run(root, stop_at, other_at):
        """Changes the stopped start made, changes the first next start made, lock holders."""
        root.mkdir()
        lock = root / "pg-initdb.lock"
        lock.write_text(f"{ended}\n")
        os.utime(lock, (old + 60, old + 60))
        stopped = [0]

        def stop():
            stopped[0] += 1
            if stopped[0] == stop_at:
                raise _Killed
        with monkeypatch.context() as m:
            _count_takeover_changes(m, root, stop)
            try:
                take(lock, ended)
            except _Killed:
                pass
        if stopped[0] < stop_at:
            return stopped[0], 0, []  # it made every change and took the lock
        left = list(root.iterdir())
        half_written = [f for f in left if f.read_text() == ""]
        if other_at < 0:  # the next start alone
            if not take(lock, os.getppid()):
                assert half_written, f"refused with nothing half-written: {left}"
                for f in half_written:  # held until it ages out, as a half-written lock is
                    os.utime(f, (old, old))
                assert take(lock, os.getppid()), "refused once the half-written file aged out"
            return stopped[0], 0, [os.getppid()]
        for f in half_written:
            os.utime(f, (old, old))
        holders, first = [], [0]

        def other_start():
            first[0] += 1
            if first[0] == other_at:
                holders.extend([os.getppid()] if take(lock, os.getppid()) else [])
        with monkeypatch.context() as m:
            _count_takeover_changes(m, root, other_start)
            holders.extend([pids[0]] if take(lock, pids[0]) else [])
        if holders:
            assert lock.read_text() == f"{holders[0]}\n"
        return stopped[0], first[0], holders

    stop_at = 0
    while True:
        stop_at += 1
        other_at = -1
        while True:
            made, first_made, holders = run(tmp_path / f"{stop_at}-{other_at}", stop_at, other_at)
            if made < stop_at or first_made < other_at:
                break
            assert len(holders) == 1, f"stopped after change {stop_at}, other at {other_at}: {holders}"
            other_at += 1
        if made < stop_at:
            break
    assert stop_at > 8, f"the takeover made only {stop_at - 1} changes"


def test_a_start_that_waited_on_the_lock_finds_the_cluster_built_and_builds_nothing(tmp_path, monkeypatch):
    """The cluster is checked again once the lock is held: a start that found no cluster, then took
    the lock after another start finished, runs no initdb and leaves the cluster as it is."""
    pgdata = embedded_pg.pgdata_dir(tmp_path.resolve())
    real_take = embedded_pg._take_setup_lock

    def take_after_other_start_finished(lock, folder):
        _cluster(pgdata, "1", "4", "5", "16384")
        (pgdata / "base" / "16384" / "keep").write_text("rows")
        real_take(lock, folder)

    monkeypatch.setattr(embedded_pg, "_take_setup_lock", take_after_other_start_finished)
    _boot_fakes(monkeypatch, Mock(side_effect=AssertionError("initdb ran")))
    embedded_pg.ensure_cluster(tmp_path)
    assert (pgdata / "base" / "16384" / "keep").read_text() == "rows"
    assert sorted(p.name for p in pgdata.parent.iterdir()) == ["pgdata"]


@pytest.mark.skipif(os.name == "nt", reason="POSIX links and permissions")
@pytest.mark.parametrize("storage", ["missing-mount", "no-access"])
def test_a_data_folder_on_storage_that_is_missing_or_closed_is_never_set_up_again(tmp_path, monkeypatch, storage):
    """A data folder linked to a disk that is not mounted, or one the account cannot open, may hold
    data: the start stops with the reason, builds nothing and leaves the link and folder as they
    are (a setup would otherwise replace the link with a new, empty cluster)."""
    pgdata = embedded_pg.pgdata_dir(tmp_path.resolve())
    if storage == "missing-mount":
        pgdata.symlink_to(tmp_path / "unmounted" / "pgdata")
    else:
        _cluster(pgdata, "1", "4", "5", "16384")
        pgdata.chmod(0)
    _boot_fakes(monkeypatch, Mock(side_effect=AssertionError("initdb ran")))
    try:
        with pytest.raises(embedded_pg.DataDirUnreadable):
            embedded_pg.ensure_cluster(tmp_path)
    finally:
        if storage == "no-access":
            pgdata.chmod(0o700)
    if storage == "missing-mount":
        assert pgdata.is_symlink() and os.readlink(pgdata) == str(tmp_path / "unmounted" / "pgdata")
    else:
        assert (pgdata / "base" / "16384").is_dir()
    assert not _staging(pgdata).exists() and not _lock(pgdata).exists()


HOLDS_CLUSTER_CASES = json.loads((Path(__file__).parent / "fixtures" / "holds_cluster_cases.json").read_text())["cases"]


def _layout(pgdata: Path, case: dict, monkeypatch) -> dict[str, bytes]:
    """Lay out `case` (shared with electron/tests/cluster-setup.test.js) in `pgdata`; returns every file."""
    if case["folder"]:
        pgdata.mkdir(parents=True)
        (pgdata / "PG_VERSION").write_text("17\n")
        if case["base"] == "file":
            (pgdata / "base").write_text("")
        elif case["base"] == "dangling":
            (pgdata / "base").symlink_to(pgdata.parent / "unmounted" / "base")
        elif case["base"] is not None:
            for name in case["base"]:
                (pgdata / "base" / name).mkdir(parents=True)
                (pgdata / "base" / name / "PG_VERSION").write_text("17\n")
    if case["fault"]:
        iterdir, base = Path.iterdir, pgdata / "base"

        def faulty(self):
            if self == base:
                raise OSError(getattr(errno, case["fault"]), os.strerror(getattr(errno, case["fault"])), str(self))
            return iterdir(self)

        monkeypatch.setattr(Path, "iterdir", faulty)
    return _files(pgdata)


def _files(pgdata: Path) -> dict[str, bytes]:
    """Every file under the data folder with its bytes, to prove a refused start kept them all."""
    return {str(p.relative_to(pgdata)): p.read_bytes() for p in pgdata.rglob("*") if p.is_file()} if pgdata.exists() else {}


@pytest.mark.parametrize("case", HOLDS_CLUSTER_CASES, ids=[c["name"] for c in HOLDS_CLUSTER_CASES])
def test_a_data_folder_is_held_by_the_rule_electron_shares(tmp_path, monkeypatch, case):
    """Only a folder proven to hold no cluster counts as empty; a base/ that cannot be read stops
    the start with every file kept, never a folder cleared and set up again."""
    pgdata = embedded_pg.pgdata_dir(tmp_path)
    files = _layout(pgdata, case, monkeypatch)
    if case["holds"] != "error":
        assert embedded_pg._holds_cluster(pgdata) is case["holds"]
        return
    with pytest.raises(embedded_pg.DataDirUnreadable) as refused:
        embedded_pg._holds_cluster(pgdata)
    assert refused.value.pgdata == pgdata and str(refused.value) == t(
        "error.database_folder_unreadable", folder=str(pgdata))
    with patch.object(embedded_pg, "_initdb", side_effect=AssertionError("initdb ran")), \
            patch.object(embedded_pg, "_start", side_effect=AssertionError("started")), \
            pytest.raises(embedded_pg.DataDirUnreadable):
        embedded_pg.ensure_cluster(tmp_path)
    monkeypatch.undo()
    assert _files(pgdata) == files


def test_a_command_on_an_unreadable_database_folder_says_what_to_check(tmp_path, monkeypatch, capsys):
    """A command that boots the embedded database on a folder it cannot read prints the plain
    reason and what to check, and exits 1 without a traceback."""
    from celerp import cli

    pgdata = embedded_pg.pgdata_dir(tmp_path)
    monkeypatch.setattr(cli, "_config_path", lambda: tmp_path / "config.toml")
    monkeypatch.setattr(embedded_pg, "ensure_cluster",
                        Mock(side_effect=embedded_pg.DataDirUnreadable(pgdata)))
    with pytest.raises(SystemExit) as stopped:
        cli.ensure_database({"database": {"embedded": True}})
    assert stopped.value.code == 1
    err = capsys.readouterr().err
    assert t("error.database_folder_unreadable", folder=str(pgdata)) in err and "Traceback" not in err


def test_embedded_mode_is_unavailable_when_its_package_cannot_be_imported(monkeypatch):
    """Without the celerp-postgres package the embedded backend says it cannot run and has no
    tools, so callers fall back to the external database guidance."""
    monkeypatch.setitem(sys.modules, "celerp_postgres", None)  # its import now fails
    assert embedded_pg.is_available() is False
    assert embedded_pg.bin_dir() is None
