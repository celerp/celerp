# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""What bringing a new database up to date prints: one summary line, not a line per revision."""
import subprocess
import sys

import pytest


@pytest.mark.timeout(300)
def test_migrating_a_new_database_prints_one_summary_line(fresh_db):
    url, _ = fresh_db
    run = subprocess.run(
        [sys.executable, "-c", "import sys; from celerp.cli import _migrate_to_head; _migrate_to_head(sys.argv[1])", url],
        capture_output=True, text=True, timeout=280,
    )
    assert run.returncode == 0, run.stderr[-2000:]
    lines = (run.stdout + run.stderr).splitlines()
    assert len(lines) == 1, f"{len(lines)} lines, first: {lines[:3]}"
    assert "Database migrated: base -> " in lines[0]
