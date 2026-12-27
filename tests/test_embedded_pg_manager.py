# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Unit tests for the in-house embedded-Postgres cluster manager
(celerp.embedded_pg internals). Fast: subprocess is mocked; no cluster,
no celerp-postgres needed."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from unittest.mock import patch

import pytest

from celerp import embedded_pg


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


@pytest.fixture()
def taken_port():
    """A loopback port another program listens on."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen()
        yield s.getsockname()[1]


def _assert_bindable(port):
    with socket.socket() as s:
        s.bind(("127.0.0.1", port))


def test_win_port_persisted_and_reused(tmp_path):
    port = embedded_pg._win_port(tmp_path, False)
    _assert_bindable(port)
    assert (tmp_path / "celerp.port").read_text() == str(port)
    assert embedded_pg._win_port(tmp_path, False) == port


@pytest.mark.parametrize("saved", ["", "54a", "0", "70000", None], ids=["empty", "damaged", "zero", "too-high", "taken"])
def test_win_port_that_cannot_be_used_is_replaced_and_saved(tmp_path, taken_port, saved):
    """A port file cut off while it was written, or a saved port another program now listens on,
    never stops the server from starting: a free port is chosen and saved whole."""
    (tmp_path / "celerp.port").write_text(str(taken_port) if saved is None else saved)
    port = embedded_pg._win_port(tmp_path, False)
    assert port != taken_port
    _assert_bindable(port)
    assert (tmp_path / "celerp.port").read_text() == str(port)


def test_win_port_of_a_running_cluster_is_the_one_it_listens_on(tmp_path, taken_port):
    """The cluster itself holds the port, so a taken port is right here, whatever the file says."""
    _running_on(tmp_path, taken_port)
    (tmp_path / "celerp.port").write_text("")
    assert embedded_pg._win_port(tmp_path, True) == taken_port


def _running_on(pgdata, port):
    """What a running postmaster keeps in its data folder: pid, folder, start time, port."""
    (pgdata / "postmaster.pid").write_text(f"4321\n{pgdata}\n1766800000\n{port}\n\n127.0.0.1\n")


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
    _running_on(tmp_path, 54321)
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
    pgdata = embedded_pg.pgdata_dir(tmp_path.resolve())
    pgdata.mkdir(parents=True)
    (pgdata / "PG_VERSION").write_text("17")
    _running_on(pgdata, 54321)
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


def test_ensure_cluster_skips_initdb_when_initialized(tmp_path, monkeypatch):
    pgdata = embedded_pg.pgdata_dir(tmp_path)
    pgdata.mkdir(parents=True)
    (pgdata / "PG_VERSION").write_text("17")
    monkeypatch.setattr(embedded_pg, "_initdb",
                        lambda *_: (_ for _ in ()).throw(AssertionError("initdb ran")))
    monkeypatch.setattr(embedded_pg, "_start", lambda p: ("/sock", None))
    monkeypatch.setattr(embedded_pg, "_ensure_app_database", lambda h, p: None)
    uri = embedded_pg.ensure_cluster(tmp_path)
    assert uri.endswith("/celerp?host=/sock")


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
    monkeypatch.setattr(embedded_pg, "_TOOL_TIMEOUT", 1)
    with pytest.raises(RuntimeError, match="did not finish within 1s"):
        embedded_pg._run([sys.executable, "-c", "import time; time.sleep(30)"], "stuck")
