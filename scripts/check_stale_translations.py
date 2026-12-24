# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Fail when an English string changed and a locale's translation did not follow it.

    python scripts/check_stale_translations.py --base <commit>

For every string whose English differs from <commit>, each translated locale of ui/locales and of every
bundled module's locales is accounted for on its own:

- translated anew: a nonempty value that differs from the one it held at <commit>;
- still pending: the new English, queued in tests/i18n_pending_translation.json with that English and its
  {parameters} for that locale, and reviewed as identical where the catalog requires it (central catalogs:
  tests/i18n_source_identical_allowlist.json; a module template with no words outside its {parameters}
  needs no review);
- reviewed identical with the change: the new English, its (locale, key) added to
  tests/i18n_source_identical_allowlist.json since <commit> (an entry already there reviewed the old English);
- reviewed unchanged: an entry in tests/i18n_reviewed_unchanged.json naming the catalog, key, locale, the
  English before and after, the unchanged translation and the reason it still fits. The entry excuses
  that one change only, and is removed once the English or the translation moves on.

Any other locale is reported by name. A base that does not resolve, a Git read that fails, a catalog
that is not a JSON object of strings, or a pending list, allowlist or review record of the wrong shape is
an error (exit 2), never an empty history; a catalog that did not exist at <commit> has nothing to compare.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PENDING = Path("tests/i18n_pending_translation.json")
ALLOWLIST = Path("tests/i18n_source_identical_allowlist.json")
REVIEWED = Path("tests/i18n_reviewed_unchanged.json")
REVIEW_FIELDS = ("catalog", "key", "locale", "old", "new", "target", "reason")


class StaleCheckError(Exception):
    """The check could not read what it compares: a base, a Git object or a catalog."""


def _git(root: Path, *args: str) -> str:
    r = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True)
    if r.returncode:
        raise StaleCheckError(f"git {' '.join(args)}: {r.stderr.strip()}")
    return r.stdout


def _load(text: str, where: str) -> object:
    try:
        return json.loads(text)
    except ValueError as e:
        raise StaleCheckError(f"{where}: not JSON ({e})") from None


def _object(text: str, where: str) -> dict:
    data = _load(text, where)
    if not isinstance(data, dict):
        raise StaleCheckError(f"{where}: not a JSON object")
    return data


def _codes(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(v, str) for v in value)


def _entries(value: object) -> bool:
    return isinstance(value, dict) and all(isinstance(e, dict) for e in value.values())


def _pending_list(text: str, where: str) -> dict:
    data = _object(text, where)
    if not (_codes(data.get("locales", [])) and _entries(data.get("keys", {}))
            and isinstance(data.get("modules", {}), dict) and all(map(_entries, data.get("modules", {}).values()))):
        raise StaleCheckError(f"{where}: needs locales as a list of codes, keys and each module's strings as "
                              "objects of entries")
    return data


def _allowlist(text: str, where: str) -> dict[str, list[str]]:
    data = _object(text, where)
    if not all(map(_codes, data.values())):
        raise StaleCheckError(f"{where}: each locale needs a list of keys")
    return data


def _review_list(text: str, where: str) -> list:
    data = _load(text, where)
    if not isinstance(data, list):
        raise StaleCheckError(f"{where}: not a list")
    return data


def _catalog(text: str, where: str) -> dict[str, str]:
    data = _object(text, where)
    if not all(isinstance(v, str) for v in data.values()):
        raise StaleCheckError(f"{where}: not an object of strings")
    return data


def _read(root: Path, path: Path) -> dict[str, str]:
    return _catalog((root / path).read_text(encoding="utf-8"), path.as_posix())


def _file(root: Path, path: Path, parse, empty: object) -> object:
    """A support file of the working tree, parsed; absent is its empty value."""
    if not (root / path).exists():
        return empty
    return parse((root / path).read_text(encoding="utf-8"), path.as_posix())


def _at(sha: str, path: Path, root: Path, parse=_catalog):
    """The file at <sha> parsed, or None when the path did not exist there."""
    if not _git(root, "ls-tree", sha, "--", path.as_posix()).strip():
        return None
    return parse(_git(root, "show", f"{sha}:{path.as_posix()}"), f"{sha[:12]}:{path.as_posix()}")


def _catalog_dirs(root: Path) -> list[Path]:
    return [Path("ui/locales"), *sorted(p.relative_to(root) for p in root.glob("default_modules/*/*/locales"))]


def params(text: str) -> list[str]:
    """The {parameters} a translation of <text> must keep, sorted."""
    return sorted(set(re.findall(r"\{(\w+)\}", text)))


def wordless(text: str) -> bool:
    """A template with no words outside its {parameters}: no prose to translate."""
    return not re.search(r"[^\W\d_]", re.sub(r"\{\w+\}", "", text))


def _reviews(root: Path) -> list:
    return _file(root, REVIEWED, _review_list, [])


def review_problems(root: Path = ROOT) -> list[str]:
    """Each reviewed-unchanged entry that no longer holds: a field missing or blank, a change that is no
    change, a duplicate, or an English or translation that has moved on since the review."""
    problems, seen = [], set()
    for i, r in enumerate(_reviews(root)):
        if not isinstance(r, dict) or sorted(r) != sorted(REVIEW_FIELDS) or \
                not all(isinstance(r[f], str) and r[f].strip() for f in REVIEW_FIELDS):
            problems.append(f"entry {i}: needs exactly {', '.join(REVIEW_FIELDS)}, each nonempty")
            continue
        ident = (r["catalog"], r["key"], r["locale"])
        if ident in seen:
            problems.append(f"entry {i}: {ident} reviewed twice")
        seen.add(ident)
        d = Path(r["catalog"])
        if d not in _catalog_dirs(root) or not (root / d / f"{r['locale']}.json").exists():
            problems.append(f"entry {i}: no catalog {r['catalog']}/{r['locale']}.json")
            continue
        if r["old"] == r["new"]:
            problems.append(f"entry {i}: {ident} the English before and after are the same")
        if _read(root, d / "en.json").get(r["key"]) != r["new"]:
            problems.append(f"entry {i}: {ident} the English is no longer {r['new']!r}")
        if _read(root, d / f"{r['locale']}.json").get(r["key"]) != r["target"]:
            problems.append(f"entry {i}: {ident} the translation is no longer {r['target']!r}")
    return problems


def stale(base: str, root: Path = ROOT) -> dict[str, dict[str, list[str]]]:
    """Each catalog directory with its changed keys and, for each, the locales left unaccounted for, from
    <base> to the working tree."""
    sha = _git(root, "rev-parse", "--verify", "--quiet", f"{base}^{{commit}}").strip()
    pending = _file(root, PENDING, _pending_list, {})
    allow = _file(root, ALLOWLIST, _allowlist, {})
    allow_base = _at(sha, ALLOWLIST, root, _allowlist) or {}
    reviewed = {(r.get("catalog"), r.get("key"), r.get("locale"), r.get("old"), r.get("new"), r.get("target"))
                for r in _reviews(root) if isinstance(r, dict)}
    out: dict[str, dict[str, list[str]]] = {}
    for d in _catalog_dirs(root):
        if not (root / d / "en.json").exists():
            continue
        en, en_base = _read(root, d / "en.json"), _at(sha, d / "en.json", root)
        changed = sorted(k for k in en if en_base and k in en_base and en_base[k] != en[k])
        codes = sorted(p.stem for p in (root / d).glob("*.json") if p.stem != "en")
        if not changed or not codes:
            continue
        core = d == Path("ui/locales")
        queued = pending.get("keys", {}) if core else pending.get("modules", {}).get(d.parts[1], {})
        catalogs = {c: (_read(root, d / f"{c}.json"), _at(sha, d / f"{c}.json", root) or {}) for c in codes}

        def accounted(k: str, code: str) -> bool:
            now, then = catalogs[code][0].get(k), catalogs[code][1].get(k)
            if not isinstance(now, str) or not now.strip():
                return False
            if (d.as_posix(), k, code, en_base[k], en[k], now) in reviewed:
                return True
            if now == en[k]:
                if not core and wordless(en[k]):
                    return True
                entry = queued.get(k)
                if entry is None:  # reviewed identical with the change, or not at all
                    return core and k in allow.get(code, []) and k not in allow_base.get(code, [])
                return (entry.get("en") == en[k] and entry.get("params") == params(en[k])
                        and code in pending.get("locales", []) and (not core or k in allow.get(code, [])))
            return now != then

        left = {k: [c for c in codes if not accounted(k, c)] for k in changed}
        if any(left.values()):
            out[d.as_posix()] = {k: v for k, v in left.items() if v}
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", required=True, help="the commit the change is compared with")
    try:
        problems, found = review_problems(), stale(ap.parse_args().base)
    except StaleCheckError as e:
        print(f"Cannot check translations: {e}")
        return 2
    for p in problems:
        print(f"{REVIEWED.as_posix()} {p}")
    for d, keys in found.items():
        print(f"{d}: {len(keys)} English string(s) changed with translations left as before:")
        for k, codes in keys.items():
            print(f"  {k}: {' '.join(codes)}")
    if found:
        print(f"Translate them, queue them in {PENDING.as_posix()} with the English in every locale (for "
              f"ui/locales also reviewed identical in {ALLOWLIST.as_posix()}), or record a reviewed unchanged "
              f"translation in {REVIEWED.as_posix()}.")
    return 1 if found or problems else 0


if __name__ == "__main__":
    sys.exit(main())
