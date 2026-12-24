# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""The CI translation freshness job compares each event with the commit before it: a pull request's merge
commit with its main parent, a push with the commit the push landed on (every commit it lands, not only
the last), a manual run with the base it is given. A baseline that is missing fails the job; it is never
replaced by another commit or an empty catalog."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"


def _job() -> dict:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["translations"]


def _step() -> dict:
    return next(s for s in _job()["steps"] if "check_stale_translations.py" in s.get("run", ""))


def _git(root: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                          check=True, capture_output=True, text=True).stdout.strip()


def _catalogs(root: Path, en: str, de: str) -> None:
    (root / "ui/locales").mkdir(parents=True, exist_ok=True)
    (root / "ui/locales/en.json").write_text(json.dumps({"a": en}), encoding="utf-8")
    (root / "ui/locales/de.json").write_text(json.dumps({"a": de}), encoding="utf-8")


def _commit(root: Path, msg: str) -> str:
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", msg)
    return _git(root, "rev-parse", "HEAD")


@pytest.fixture
def history(tmp_path):
    """before -> English changed, German left -> an unrelated commit (HEAD)."""
    (tmp_path / "scripts").mkdir()
    shutil.copy(ROOT / "scripts" / "check_stale_translations.py", tmp_path / "scripts")
    _catalogs(tmp_path, "List", "Liste")
    _git(tmp_path, "init", "-q")
    before = _commit(tmp_path, "before")
    _catalogs(tmp_path, "Quotation", "Liste")
    _commit(tmp_path, "English changed")
    (tmp_path / "README").write_text("x", encoding="utf-8")
    _commit(tmp_path, "unrelated")
    return tmp_path, before


def _run(root: Path, event: str, **values: str) -> subprocess.CompletedProcess:
    step = _step()
    env = {**os.environ, "PATH": f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}"}
    for name, expr in (step.get("env") or {}).items():
        field = {"${{ github.event_name }}": event, "${{ github.event.before }}": values.get("before", ""),
                 "${{ inputs.translations_base }}": values.get("base", "")}[expr]
        env[name] = field
    shim = root / ".bin"
    shim.mkdir(exist_ok=True)
    (shim / "python").unlink(missing_ok=True)
    (shim / "python").symlink_to(sys.executable)
    env["PATH"] = f"{shim}{os.pathsep}{env['PATH']}"
    return subprocess.run(["bash", "-e", "-c", step["run"]], cwd=root, env=env, capture_output=True, text=True)


def test_event_data_reaches_the_script_as_data_never_as_shell_code():
    assert "${{" not in _step()["run"]


def test_a_push_is_compared_across_every_commit_it_lands(history):
    root, before = history
    r = _run(root, "push", before=before)
    assert r.returncode == 1 and "a: de" in r.stdout


@pytest.mark.parametrize("before", ["", "0" * 40, "1" * 40])
def test_a_push_without_its_baseline_fails(history, before):
    root, _ = history
    assert _run(root, "push", before=before).returncode != 0


def test_a_pull_request_merge_commit_is_compared_with_its_main_parent(history):
    root, _ = history
    assert _run(root, "pull_request").returncode == 0  # HEAD^1 to HEAD changed no English


def test_a_manual_run_compares_with_the_base_it_is_given(history):
    root, before = history
    assert _run(root, "workflow_dispatch", base=before).returncode == 1
    assert _run(root, "workflow_dispatch").returncode == 0  # documented default: the commit before


def test_the_checkout_holds_every_baseline_the_job_compares_with():
    depth = next(s for s in _job()["steps"] if "checkout" in s.get("uses", ""))["with"]["fetch-depth"]
    assert depth == "${{ github.event_name == 'pull_request' && 2 || 0 }}"


def test_a_manual_run_documents_its_base_input():
    inputs = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))[True]["workflow_dispatch"]["inputs"]
    assert inputs["translations_base"]["description"]


def test_a_manual_base_is_never_read_as_a_git_option(history):
    root, _ = history
    _git(root, "remote", "add", "origin", str(root))
    r = _run(root, "workflow_dispatch", base="--upload-pack=touch injected;")
    assert r.returncode == 1 and not (root / "injected").exists()
