# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""The rule version in force, and the rule changes coming, read the way pack admission accepts a
manifest's rule changes: by day, then in declared order, whichever ISO spelling a day is written in;
a manifest admission refuses is never read."""
from datetime import date

import pytest

from celerp.compliance import checklist, entries
from celerp.modules import pack_admission


def _c(version, effective):
    return {"version": version, "schema_version": "1", "effective": effective, "summary": ""}


@pytest.mark.parametrize("changes, day, newest", [
    ([_c("1", "2026-01-01"), _c("2", "2026-01-01")], date(2026, 6, 1), "2"),        # two changes on one day
    ([_c("1", "20260201"), _c("2", "2026-03-01")], date(2026, 6, 1), "2"),          # two spellings of a day
])
def test_admitted_changes_give_the_newest_in_force(monkeypatch, changes, day, newest):
    manifest = {"name": "m", "version": "1.0", "rule_changes": changes}
    assert pack_admission.manifest_problem(manifest) is None       # admitted
    monkeypatch.setattr(entries, "manifest_of", lambda module: manifest)
    assert entries.rule_version("m", day)["version"] == newest


def test_refused_manifest_does_not_break_the_checklist(monkeypatch):
    manifest = {"name": "m", "version": "1.0", "rule_changes": [{"version": "1"}]}
    assert pack_admission.manifest_problem(manifest) == "rule_changes"
    monkeypatch.setattr(checklist, "manifest_of", lambda module: manifest)
    assert checklist.rule_changes("m", date(2026, 6, 1)) == []


def test_coming_changes_are_listed_soonest_first_each_day_in_one_spelling(monkeypatch):
    """The checklist lists the admitted changes after the day by day, then in declared order, each
    day spelled the one way (YYYY-MM-DD) whatever spelling the manifest used."""
    manifest = {"name": "m", "version": "1.0", "rule_changes": [
        _c("1", "20260101"), _c("2", "20260301"), _c("3", "2026-02-01"), _c("4", "2026-03-01")]}
    assert pack_admission.manifest_problem(manifest) == "rule_changes.effective"   # 3 after 2 by day: refused
    manifest["rule_changes"] = [_c("1", "20260101"), _c("2", "2026-02-01"), _c("3", "20260301"), _c("4", "2026-03-01")]
    assert pack_admission.manifest_problem(manifest) is None
    monkeypatch.setattr(checklist, "manifest_of", lambda module: manifest)
    coming = checklist.rule_changes("m", date(2026, 1, 15))
    assert [(c["version"], c["effective"]) for c in coming] == [
        ("2", "2026-02-01"), ("3", "2026-03-01"), ("4", "2026-03-01")]
