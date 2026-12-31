# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""The first start of a new command-line install: the API and the UI start together while the
module list is still empty, the API turns on Inventory and Contacts, and both open without a
restart. An install whose module list is empty on purpose starts too."""
from __future__ import annotations

import os
import re
import signal
import subprocess
import sys
import time
from contextlib import contextmanager

import httpx
import pytest

from test_module_off_boot import REPO, _database, _free_port

_CLI = [sys.executable, "-c", "from celerp.cli import main; main()"]


class _Install:
    """A new install in ``tmp_path`` on its own empty database, driven by the ``celerp`` command."""

    def __init__(self, tmp_path, db: str) -> None:
        self.tmp, self.api_port, self.ui_port = tmp_path, _free_port(), _free_port()
        self.config = tmp_path / "config" / "config.toml"
        self.log, self.cwd = tmp_path / "servers.log", REPO
        self.env = {k: v for k, v in os.environ.items()
                    if k not in ("ENABLED_MODULES", "MODULE_DIR", "DATABASE_URL", "API_URL", "CELERP_API_URL")}
        self.env |= {"CELERP_CONFIG": str(self.config), "DATA_DIR": str(tmp_path / "data")}
        self.init = ["init", "--db-url", db, "--api-port", str(self.api_port), "--ui-port", str(self.ui_port)]

    def run(self, *args: str) -> None:
        done = subprocess.run([*_CLI, *args], cwd=self.cwd, env=self.env, capture_output=True, text=True, timeout=120)
        assert done.returncode == 0, (done.stdout + done.stderr)[-3000:]

    @contextmanager
    def running(self, *args: str):
        """The servers ``celerp <args>`` starts, once both answer."""
        with open(self.log, "w") as out:
            proc = subprocess.Popen([*_CLI, *args], cwd=self.cwd, env=self.env, stdout=out, stderr=subprocess.STDOUT)
        try:
            for url in (f"http://127.0.0.1:{self.api_port}/health", f"http://127.0.0.1:{self.ui_port}/login"):
                self._wait(proc, url)
            with httpx.Client(base_url=f"http://127.0.0.1:{self.api_port}", timeout=30) as api, \
                 httpx.Client(base_url=f"http://127.0.0.1:{self.ui_port}", timeout=30) as ui:
                yield api, ui
        finally:
            proc.send_signal(signal.SIGTERM)
            try:
                proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                proc.kill()

    def _wait(self, proc, url: str) -> None:
        for _ in range(240):
            assert proc.poll() is None, self.log.read_text()[-3000:]
            try:
                if httpx.get(url, timeout=2).status_code < 400:
                    return
            except httpx.HTTPError:
                pass
            time.sleep(0.5)
        pytest.fail(f"{url} did not answer: " + self.log.read_text()[-3000:])


@pytest.fixture
def install(tmp_path):
    with _database() as db:
        yield _Install(tmp_path, db)


@pytest.mark.timeout(300)
@pytest.mark.parametrize("starts_itself", [False, True], ids=["init then start", "init alone"])
def test_the_first_start_opens_items_and_contacts_without_a_restart(install, starts_itself):
    if starts_itself:
        command = install.init
    else:
        install.run(*install.init, "--no-start")
        command = ["start"]
    with install.running(*command) as (api, ui):
        # 401 is the module answering a visitor who has not signed in; 503 is "still starting".
        assert {p: api.get(p).status_code for p in ("/items", "/crm/contacts")} == {"/items": 401, "/crm/contacts": 401}
        code = (install.config.parent / "setup-code").read_text().strip()
        r = api.post("/auth/register", json={"company_name": "Shop", "email": "owner@shop.example",
                                             "name": "Owner", "password": "password123", "setup_code": code})
        assert r.status_code == 200, r.text
        token = r.json()["access_token"]
        for path in ("/items", "/crm/contacts"):
            r = api.get(path, headers={"Authorization": f"Bearer {token}"})
            assert r.status_code == 200, (path, r.text)
        ui.cookies.set("celerp_token", token)
        for path in ("/inventory", "/contacts/customers"):
            r = ui.get(path)
            assert r.status_code == 200, (path, r.status_code, r.headers.get("location"))


@pytest.mark.timeout(300)
def test_an_install_with_no_module_on_starts_and_serves_none(install):
    install.run(*install.init, "--no-start")
    with install.running("start"):
        pass  # the once-per-install turning on of the starter modules is behind it
    config = install.config.read_text()
    emptied = re.sub(r"(?m)^enabled = \[.+\]$", "enabled = []", config)
    assert emptied != config
    install.config.write_text(emptied)
    with install.running("start") as (api, ui):
        assert api.get("/items").status_code == 404
        assert ui.get("/login").status_code < 400
    assert "recorded no module outcome" not in install.log.read_text()
