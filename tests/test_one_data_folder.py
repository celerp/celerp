# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""An installation has one data folder, whatever folder the ``celerp`` command is run from, and
files an earlier version kept in ``./data`` stay in use."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from test_first_start import _CLI, install  # noqa: F401  (fixture)

# A test starts Celerp up to four times and gives each start 120 s.
pytestmark = pytest.mark.timeout(480)

_API = "from celerp.config import settings; print(settings.data_dir)"
_UI = "from ui.marketplace_catalog import _data_dir; print(_data_dir())"
_START = ("from celerp import cli, config; cli._settle_data_dir(); print(config.settings.data_dir)")


@pytest.fixture
def run(tmp_path):
    """``run(folder, code)``: what a Celerp process started in *folder* prints, last line first."""
    env = {k: v for k, v in os.environ.items() if k not in ("DATA_DIR", "CELERP_DATA_DIR")}
    env["CELERP_CONFIG"] = str(tmp_path / "config" / "config.toml")

    def _run(folder: Path, code: str = _START, **extra: str) -> list[str]:
        folder.mkdir(parents=True, exist_ok=True)
        done = subprocess.run([sys.executable, "-c", code], cwd=folder, env=env | extra,
                              capture_output=True, text=True, timeout=120)
        assert done.returncode == 0, done.stderr[-3000:]
        return done.stdout.splitlines()[::-1]

    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "config.toml").write_text('[modules]\nenabled = []\n')
    return _run


def _stored(data: Path, name: str = "photo.jpg") -> Path:
    """A data folder as an earlier version left it, with one attachment."""
    folder = data / "static" / "attachments" / "company"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_bytes(b"x")
    return data


def test_two_starts_from_two_folders_use_the_same_folder(run, tmp_path):
    own = str(tmp_path / "config" / "data")
    for folder in ("a", "b"):
        assert run(tmp_path / folder)[0] == own
        assert not (tmp_path / folder / "data").exists()


def test_files_of_an_earlier_version_are_kept_and_found_from_another_folder(run, tmp_path):
    old = str(_stored(tmp_path / "old" / "data"))
    assert run(tmp_path / "old")[0] == old
    assert run(tmp_path / "elsewhere")[0] == old
    assert "enabled = []" in (tmp_path / "config" / "config.toml").read_text()


def test_a_first_start_elsewhere_does_not_hide_the_earlier_files(run, tmp_path):
    old, own = _stored(tmp_path / "old" / "data"), tmp_path / "config" / "data"
    first = run(tmp_path / "elsewhere")
    assert first[0] == str(own)
    assert any("start Celerp once from the folder" in line for line in first)

    _stored(own, "added-since.jpg")
    second = run(tmp_path / "old")
    assert second[0] == str(old)
    assert any(str(own) in line and "not in use" in line for line in second)

    _stored(old, "added-since.jpg")  # copied over, as the message says
    assert not any("not in use" in line for line in run(tmp_path / "old"))


def test_files_in_a_second_earlier_folder_are_named(run, tmp_path):
    first = _stored(tmp_path / "first" / "data")
    second = _stored(tmp_path / "second" / "data", "other.jpg")
    run(tmp_path / "first")
    lines = run(tmp_path / "second")
    assert lines[0] == str(first)
    assert any(str(second) in line and "not in use" in line for line in lines)


@pytest.mark.parametrize("files", [
    ["modules/app.py", "table.csv"],                       # another program's folder
    ["static/attachments/", "modules/.install.lock"],      # a start of Celerp that stored nothing
    ["static/attachments/", "marketplace-catalog-v2.json"],
])
def test_a_data_folder_without_celerp_files_is_not_taken(run, tmp_path, files):
    for name in files:
        path = tmp_path / "here" / "data" / name
        (path if name.endswith("/") else path.parent).mkdir(parents=True, exist_ok=True)
        if not name.endswith("/"):
            path.write_text("x")
    assert run(tmp_path / "here")[0] == str(tmp_path / "config" / "data")


def test_a_folder_that_was_moved_is_found_where_it_is_now(run, tmp_path):
    _stored(tmp_path / "shop" / "data")
    run(tmp_path / "shop")
    (tmp_path / "shop").rename(tmp_path / "work")
    assert run(tmp_path / "work")[0] == str(tmp_path / "work" / "data")


@pytest.mark.parametrize("name", ["DATA_DIR", "CELERP_DATA_DIR"])
def test_an_explicit_setting_wins(run, tmp_path, name):
    _stored(tmp_path / "old" / "data")
    config = (tmp_path / "config" / "config.toml").read_text()
    assert run(tmp_path / "old", **{name: str(tmp_path / "chosen")})[0] == str(tmp_path / "chosen")
    assert (tmp_path / "config" / "config.toml").read_text() == config


def test_the_folder_in_the_config_file_wins(run, tmp_path):
    _stored(tmp_path / "old" / "data")
    chosen = tmp_path / "chosen"
    with open(tmp_path / "config" / "config.toml", "a") as f:
        f.write(f"[data_folder]\npath = '{chosen}'\n")
    assert run(tmp_path / "old")[0] == str(chosen)


@pytest.mark.parametrize("earlier", [False, True])
def test_the_api_and_the_ui_agree(run, tmp_path, earlier):
    if earlier:
        _stored(tmp_path / "here" / "data")
    assert run(tmp_path / "here", _API)[0] == run(tmp_path / "here", _UI)[0]
    run(tmp_path / "here")
    assert run(tmp_path / "elsewhere", _API)[0] == run(tmp_path / "elsewhere", _UI)[0]


@pytest.mark.timeout(300)
def test_a_new_install_starts_from_a_folder_that_cannot_be_written(install, tmp_path):  # noqa: F811
    install.env.pop("DATA_DIR")
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0o555)
    install.cwd = locked
    try:
        install.run(*install.init, "--no-start")
        with install.running("start"):
            pass
    finally:
        locked.chmod(0o755)
    own = install.config.parent / "data"
    assert (own / "static" / "attachments").is_dir()
    log = install.log.read_text()
    assert f"Data folder: {own}" in log
    assert "start Celerp once from the folder" not in log  # a new install has no earlier files
