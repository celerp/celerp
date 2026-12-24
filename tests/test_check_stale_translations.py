# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""scripts/check_stale_translations.py accounts for every translated locale of a string whose English
changed: each locale is translated anew, still pending with the new English, or its unchanged translation
was reviewed for exactly that change. Any other locale is reported by name. A Git read that fails, a
missing base or a malformed catalog is an error, never an empty history."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from check_stale_translations import StaleCheckError, review_problems, stale  # noqa: E402

MOD = "default_modules/celerp-x/celerp_x/locales"
REVIEWED = "tests/i18n_reviewed_unchanged.json"


def _write(root: Path, d: str, catalogs: dict[str, object]) -> None:
    (root / d).mkdir(parents=True, exist_ok=True)
    for code, cat in catalogs.items():
        (root / d / f"{code}.json").write_text(json.dumps(cat), encoding="utf-8")


def _json(root: Path, rel: str, data: object) -> None:
    (root / rel).parent.mkdir(parents=True, exist_ok=True)
    (root / rel).write_text(json.dumps(data), encoding="utf-8")


def _git(root: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                          check=True, capture_output=True, text=True).stdout.strip()


def _commit(root: Path, msg: str) -> str:
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", msg)
    return _git(root, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path):
    """A base commit: core and one module catalog, each with English, German and Thai."""
    for d in ("ui/locales", MOD):
        _write(tmp_path, d, {"en": {"a": "List", "b": "Same"}, "de": {"a": "Liste", "b": "Gleich"},
                             "th": {"a": "รายการ", "b": "เหมือน"}})
    _git(tmp_path, "init", "-q")
    return tmp_path, _commit(tmp_path, "base")


def test_every_locale_left_as_it_was_is_reported_by_name(repo):
    root, base = repo
    for d in ("ui/locales", MOD):
        _write(root, d, {"en": {"a": "Quotation", "b": "Same"}})
    assert stale(base, root) == {"ui/locales": {"a": ["de", "th"]}, MOD: {"a": ["de", "th"]}}


def test_one_locale_translated_leaves_the_other_reported(repo):
    root, base = repo
    _write(root, "ui/locales", {"en": {"a": "Quotation", "b": "Same"}, "de": {"a": "Angebot", "b": "Gleich"}})
    assert stale(base, root) == {"ui/locales": {"a": ["th"]}}


def test_every_locale_translated_passes(repo):
    root, base = repo
    _write(root, "ui/locales", {"en": {"a": "Quotation", "b": "Same"}, "de": {"a": "Angebot", "b": "Gleich"},
                                "th": {"a": "ใบเสนอราคา", "b": "เหมือน"}})
    assert stale(base, root) == {}


def test_a_blank_or_missing_translation_never_accounts_for_a_change(repo):
    root, base = repo
    _write(root, "ui/locales", {"en": {"a": "Quotation", "b": "Same"}, "de": {"a": " ", "b": "Gleich"},
                                "th": {"b": "เหมือน"}})
    assert stale(base, root) == {"ui/locales": {"a": ["de", "th"]}}


def test_a_changed_translation_with_the_same_english_is_not_a_freshness_change(repo):
    root, base = repo
    _write(root, "ui/locales", {"de": {"a": "Aufstellung", "b": "Gleich"}})
    assert stale(base, root) == {}


def _pending(root: Path, keys: dict, modules: dict | None = None, locales=("de", "th")) -> None:
    _json(root, "tests/i18n_pending_translation.json",
          {"locales": list(locales), "keys": keys, "modules": modules or {}})


def test_a_pending_string_with_the_new_english_in_every_locale_passes(repo):
    root, base = repo
    for d in ("ui/locales", MOD):
        _write(root, d, {"en": {"a": "Quotation {n}", "b": "Same"}, "de": {"a": "Quotation {n}", "b": "Gleich"},
                         "th": {"a": "Quotation {n}", "b": "เหมือน"}})
    _pending(root, {"a": {"en": "Quotation {n}", "params": ["n"]}},
             {"celerp-x": {"a": {"en": "Quotation {n}", "params": ["n"]}}})
    _json(root, "tests/i18n_source_identical_allowlist.json", {"de": ["a"], "th": ["a"]})
    assert stale(base, root) == {}


@pytest.mark.parametrize("entry, allow, locales", [
    (None, {"de": ["a"], "th": ["a"]}, ("de", "th")),                                 # not queued
    ({"en": "Quotation", "params": []}, {"de": ["a"], "th": ["a"]}, ("de", "th")),    # queued with the old text
    ({"en": "Quotation {n}", "params": []}, {"de": ["a"], "th": ["a"]}, ("de", "th")),  # parameters wrong
    ({"en": "Quotation {n}", "params": ["n"]}, {"de": ["a"]}, ("de", "th")),          # th not reviewed identical
    ({"en": "Quotation {n}", "params": ["n"]}, {"de": ["a"], "th": ["a"]}, ("de",)),  # th not a pending locale
])
def test_english_in_a_locale_passes_only_as_a_valid_pending_entry(repo, entry, allow, locales):
    """The allowlist entries were there before the change: they reviewed the old English, not this one."""
    root, _ = repo
    _json(root, "tests/i18n_source_identical_allowlist.json", allow)
    base = _commit(root, "allowlist")
    _write(root, "ui/locales", {"en": {"a": "Quotation {n}", "b": "Same"}, "de": {"a": "Liste", "b": "Gleich"},
                                "th": {"a": "Quotation {n}", "b": "เหมือน"}})
    _pending(root, {"a": entry} if entry else {}, locales=locales)
    assert stale(base, root) == {"ui/locales": {"a": ["de", "th"]}}


def test_english_reviewed_identical_with_the_change_passes_for_the_reviewed_locales(repo):
    root, base = repo
    _write(root, "ui/locales", {"en": {"a": "{kind} ({n})", "b": "Same"}, "de": {"a": "{kind} ({n})", "b": "Gleich"},
                                "th": {"a": "{kind} ({n})", "b": "เหมือน"}})
    _json(root, "tests/i18n_source_identical_allowlist.json", {"de": ["a"]})
    assert stale(base, root) == {"ui/locales": {"a": ["th"]}}


def test_a_module_template_with_no_words_may_equal_its_english(repo):
    root, base = repo
    _write(root, MOD, {"en": {"a": "{n} / {m}", "b": "Same"}, "de": {"a": "{n} / {m}", "b": "Gleich"},
                       "th": {"a": "{n} / {m}", "b": "เหมือน"}})
    assert stale(base, root) == {}


def test_a_queued_module_template_with_no_words_is_checked_as_pending(repo):
    """A pending entry is read before the wordless rule, as for the central catalog."""
    root, base = repo
    _write(root, MOD, {"en": {"a": "{n} / {m}", "b": "Same"}, "de": {"a": "{n} / {m}", "b": "Gleich"},
                       "th": {"a": "{n} / {m}", "b": "เหมือน"}})
    _pending(root, {}, {"celerp-x": {"a": {"en": "{n} / {m}", "params": []}}})
    assert stale(base, root) == {MOD: {"a": ["de", "th"]}}


def _review(old="List", new="Quotation", target="Liste", locale="de", catalog="ui/locales", reason="Same word"):
    return {"catalog": catalog, "key": "a", "locale": locale, "old": old, "new": new, "target": target,
            "reason": reason}


def test_an_unchanged_translation_reviewed_for_exactly_this_change_passes_for_that_locale_only(repo):
    root, base = repo
    _write(root, "ui/locales", {"en": {"a": "Quotation", "b": "Same"}})
    _json(root, REVIEWED, [_review()])
    assert review_problems(root) == []
    assert stale(base, root) == {"ui/locales": {"a": ["th"]}}


@pytest.mark.parametrize("record", [
    _review(old="Lists"),           # a different earlier English
    _review(catalog=MOD),           # another catalog
    _review(locale="th", target="รายการ"),  # another locale
])
def test_a_review_of_another_change_never_excuses_this_one(repo, record):
    root, base = repo
    _write(root, "ui/locales", {"en": {"a": "Quotation", "b": "Same"}})
    _json(root, REVIEWED, [record])
    assert stale(base, root)["ui/locales"]["a"][0] == "de"


@pytest.mark.parametrize("record, change", [
    (_review(new="Quote"), "new English no longer current"),
    (_review(target="Angebot"), "target no longer current"),
    (_review(old="Quotation"), "reverted: old equals new"),
])
def test_a_review_that_no_longer_matches_the_catalogs_is_a_problem(repo, record, change):
    root, _ = repo
    _write(root, "ui/locales", {"en": {"a": "Quotation", "b": "Same"}})
    _json(root, REVIEWED, [record])
    assert review_problems(root), change


@pytest.mark.parametrize("record", [
    _review(reason=" "),                                          # no reason
    {k: v for k, v in _review().items() if k != "reason"},        # a field missing
    _review(target=["Liste"]),                                    # a field not a string
    "a",                                                          # not a record
])
def test_a_review_record_of_the_wrong_shape_is_an_error(repo, record):
    root, base = repo
    _write(root, "ui/locales", {"en": {"a": "Quotation", "b": "Same"}})
    _json(root, REVIEWED, [record])
    with pytest.raises(StaleCheckError, match="i18n_reviewed_unchanged.json"):
        stale(base, root)
    r = _main(root, base)
    assert r.returncode == 2 and "Traceback" not in r.stderr and "i18n_reviewed_unchanged.json" in r.stdout


def test_a_duplicate_review_is_a_problem(repo):
    root, _ = repo
    _write(root, "ui/locales", {"en": {"a": "Quotation", "b": "Same"}})
    _json(root, REVIEWED, [_review(), _review(reason="Again")])
    assert review_problems(root)


def test_a_catalog_new_since_the_base_has_nothing_to_compare(repo):
    root, base = repo
    _write(root, "default_modules/celerp-y/celerp_y/locales", {"en": {"a": "New"}, "de": {"a": "New"}})
    assert stale(base, root) == {}


def test_an_unknown_base_is_an_error(repo):
    root, _ = repo
    with pytest.raises(StaleCheckError):
        stale("0" * 40, root)


def test_a_malformed_catalog_at_the_base_is_an_error(repo):
    root, _ = repo
    (root / "ui/locales/de.json").write_text("{", encoding="utf-8")
    base = _commit(root, "broken")
    _write(root, "ui/locales", {"en": {"a": "Quotation", "b": "Same"}, "de": {"a": "Angebot", "b": "Gleich"}})
    with pytest.raises(StaleCheckError):
        stale(base, root)


@pytest.mark.parametrize("bad", ["{", json.dumps(["a"]), json.dumps({"a": 1, "b": "Same"})])
def test_a_malformed_catalog_in_the_tree_is_an_error(repo, bad):
    root, base = repo
    _write(root, "ui/locales", {"en": {"a": "Quotation", "b": "Same"}})
    (root / "ui/locales/th.json").write_text(bad, encoding="utf-8")
    with pytest.raises(StaleCheckError):
        stale(base, root)


def test_a_later_unrelated_commit_does_not_hide_an_earlier_english_change(repo):
    root, base = repo
    _write(root, "ui/locales", {"en": {"a": "Quotation", "b": "Same"}})
    _commit(root, "English changed")
    (root / "README").write_text("x", encoding="utf-8")
    _commit(root, "unrelated")
    assert stale(base, root) == {"ui/locales": {"a": ["de", "th"]}}


def test_the_reviews_shipped_with_the_app_match_its_catalogs():
    assert review_problems(ROOT) == []


@pytest.mark.parametrize("entry", [
    {"en": "Quotation", "params": []},        # queued with the old text
    {"en": "Quotation {n}", "params": []},    # parameters wrong
])
def test_a_pending_entry_is_checked_even_when_its_identical_review_is_new(repo, entry):
    """A string queued with this change is reviewed identical with it too: the pending entry still has to
    state the new English and its parameters."""
    root, base = repo
    _write(root, "ui/locales", {"en": {"a": "Quotation {n}", "b": "Same"}, "de": {"a": "Quotation {n}", "b": "Gleich"},
                                "th": {"a": "Quotation {n}", "b": "เหมือน"}})
    _json(root, "tests/i18n_source_identical_allowlist.json", {"de": ["a"], "th": ["a"]})
    _pending(root, {"a": entry})
    assert stale(base, root) == {"ui/locales": {"a": ["de", "th"]}}


@pytest.mark.parametrize("rel, data", [
    ("tests/i18n_pending_translation.json", ["a"]),
    ("tests/i18n_pending_translation.json", {"locales": ["de"], "keys": []}),
    ("tests/i18n_pending_translation.json", {"locales": "de", "keys": {}}),
    ("tests/i18n_pending_translation.json", {"locales": ["de"], "keys": {"a": "Quotation"}}),
    ("tests/i18n_pending_translation.json", {"locales": ["de"], "keys": {}, "modules": []}),
    ("tests/i18n_pending_translation.json", {"locales": ["de"], "keys": {}, "modules": {"celerp-x": []}}),
    ("tests/i18n_source_identical_allowlist.json", ["a"]),
    ("tests/i18n_source_identical_allowlist.json", {"de": "a"}),
    ("tests/i18n_source_identical_allowlist.json", {"de": [1]}),
])
def test_a_malformed_pending_list_or_identical_allowlist_is_an_error(repo, rel, data):
    root, base = repo
    _write(root, "ui/locales", {"en": {"a": "Quotation", "b": "Same"}})
    _json(root, rel, data)
    with pytest.raises(StaleCheckError):
        stale(base, root)


def test_a_malformed_identical_allowlist_at_the_base_is_an_error(repo):
    root, _ = repo
    _json(root, "tests/i18n_source_identical_allowlist.json", {"de": "a"})
    base = _commit(root, "allowlist")
    _json(root, "tests/i18n_source_identical_allowlist.json", {})
    _write(root, "ui/locales", {"en": {"a": "Quotation", "b": "Same"}})
    with pytest.raises(StaleCheckError):
        stale(base, root)


def _main(root: Path, base: str) -> subprocess.CompletedProcess:
    (root / "scripts").mkdir(exist_ok=True)
    (root / "scripts/check_stale_translations.py").write_bytes((ROOT / "scripts/check_stale_translations.py").read_bytes())
    return subprocess.run([sys.executable, "scripts/check_stale_translations.py", "--base", base], cwd=root,
                          capture_output=True, text=True)


def test_a_malformed_support_file_exits_with_a_message_not_a_traceback(repo):
    root, base = repo
    _write(root, "ui/locales", {"en": {"a": "Quotation", "b": "Same"}})
    _json(root, "tests/i18n_pending_translation.json", {"locales": ["de"], "keys": []})
    r = _main(root, base)
    assert r.returncode == 2 and "Traceback" not in r.stderr and "i18n_pending_translation.json" in r.stdout


def test_the_remediation_names_every_file_a_queued_string_needs(repo):
    root, base = repo
    _write(root, "ui/locales", {"en": {"a": "Quotation", "b": "Same"}})
    r = _main(root, base)
    assert r.returncode == 1
    for rel in ("tests/i18n_pending_translation.json", "tests/i18n_source_identical_allowlist.json", REVIEWED):
        assert rel in r.stdout
