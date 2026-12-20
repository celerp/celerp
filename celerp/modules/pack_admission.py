# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Pack admission: what a module's manifest says about the country packs it works with.

A manifest may declare ``pack_tags`` (tags a country pack must carry), ``min_pack_version``
(the oldest pack version it works with) and ``rule_changes`` (the dated rule versions it
carries, ``[{version, schema_version, effective, summary}]``). Install refuses a manifest
whose keys are malformed or whose needs no loaded pack meets; at every start the keyed slot
reader leaves the entries of such a module unread, so it fills no slot.
"""
from __future__ import annotations

import re
from datetime import date

from ui.i18n import t

SUMMARY_MAX = 500
_VERSION = re.compile(r"\d+(\.\d+)*")


def is_version(value) -> bool:
    return isinstance(value, str) and _VERSION.fullmatch(value) is not None


def version_tuple(value: str) -> tuple[int, ...]:
    return tuple(int(part) for part in value.split("."))


def _day(value) -> date | None:
    try:
        return date.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None


def _in_force_order(changes: list[dict]) -> list[dict]:
    """``changes`` by effective day, then in declared order: the one order admission accepts
    rule changes in and every reader reads them in."""
    return sorted(changes, key=lambda c: _day(c["effective"]))


def _rule_changes_problem(changes) -> str | None:
    if not isinstance(changes, list) or not all(isinstance(c, dict) for c in changes):
        return "rule_changes"
    for change in changes:
        if not (is_version(change.get("version")) and is_version(change.get("schema_version"))
                and _day(change.get("effective"))):
            return "rule_changes"
        summary = change.get("summary", "")
        if not isinstance(summary, str) or len(summary) > SUMMARY_MAX:
            return "rule_changes.summary"
    ordered = _in_force_order(changes)
    versions = [version_tuple(c["version"]) for c in ordered]
    if any(later <= earlier for earlier, later in zip(versions, versions[1:])):
        return "rule_changes.effective"
    return None


def manifest_problem(manifest: dict) -> str | None:
    """The first malformed pack admission key of ``manifest``, or None."""
    tags = manifest.get("pack_tags", [])
    if not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags):
        return "pack_tags"
    if "min_pack_version" in manifest and not is_version(manifest["min_pack_version"]):
        return "min_pack_version"
    return _rule_changes_problem(manifest.get("rule_changes", []))


def rule_changes(manifest: dict) -> list[dict]:
    """The manifest's rule changes in force order (by day, then in declared order), each day
    spelled YYYY-MM-DD; none when its admission keys are malformed, so a refused manifest is
    never read."""
    if manifest_problem(manifest) is not None:
        return []
    return [{**c, "effective": _day(c["effective"]).isoformat()}
            for c in _in_force_order(manifest.get("rule_changes", []))]


def unmet_needs(manifest: dict) -> str | None:
    """The tags and version the module needs, when no loaded pack carries every tag at or
    above the minimum version; None when one does or the module declares neither."""
    from celerp.localization import packs

    tags, minimum = manifest.get("pack_tags") or [], manifest.get("min_pack_version")
    if not tags and not minimum:
        return None

    def meets(pack: dict) -> bool:
        version = pack.get("version")
        return set(tags) <= set(pack.get("tags") or []) and (
            not minimum or (is_version(version) and version_tuple(version) >= version_tuple(minimum)))

    if any(meets(pack) for pack in packs().values()):
        return None
    return ", ".join([*tags, *([minimum] if minimum else [])])


def refusal(manifest: dict) -> str | None:
    """Why the module cannot fill a slot here, in words; None when it can."""
    if key := manifest_problem(manifest):
        return t("module_import.manifest_key_bad", key=key)
    if needs := unmet_needs(manifest):
        return t("module_import.needs_pack", needs=needs)
    return None
