# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Country packs: each country's currency and tax rates, shipped inside the release.

The pack root holds ``packs.lock.json`` (country code to version, schema version and sha256)
and ``packs/<CC>.json``. A pack is read only when its bytes match the lock's digest; an absent
or changed pack is skipped and logged, never fetched. The root is ``CELERP_L10N_DIR`` when set,
else this package's directory.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
from functools import lru_cache
from pathlib import Path

log = logging.getLogger(__name__)

# A pack's country: an ISO country code, or zz and a code for a test pack.
COUNTRY_CODE = r"(zz)?[A-Z]{2}"


def _root() -> Path:
    return Path(os.environ.get("CELERP_L10N_DIR") or Path(__file__).resolve().parent)


def _lock() -> dict | None:
    """The lock as ``{code: {"sha256": str, ...}}``, or None when it is missing or has any
    other shape; every reader of the lock goes through here."""
    path = _root() / "packs.lock.json"
    try:
        lock = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(lock, dict):
            raise ValueError("not an object")
        for code, entry in lock.items():
            if not (isinstance(entry, dict) and isinstance(entry.get("sha256"), str)):
                raise ValueError(f"entry {code!r} has no sha256")
        return lock
    except (OSError, ValueError) as exc:
        log.error("Country pack lock %s is unreadable: %s", path, exc)
        return None


@lru_cache(maxsize=1)
def lock_codes() -> tuple[str, ...] | None:
    """The lock's country codes in order, or None when the lock is missing or unreadable."""
    lock = _lock()
    return None if lock is None else tuple(lock)


# The pack blocks the compliance readers take (identities, subdivisions, fields, legal text),
# each with its value when a pack leaves it out.
COMPLIANCE_BLOCKS = {"identity_schemes": [], "subdivisions": [], "subdivision_rules": [], "fields": {}, "legal": {}}


@lru_cache(maxsize=1)
def packs() -> dict[str, dict]:
    """``{code: {"currency", "taxes", "cash_basis_cutoff", "retired", "item_rate_table", the
    COMPLIANCE_BLOCKS, "tags", "calendar", "version", "sha256"}}`` for every lock entry whose pack matches its digest: ``taxes`` are the pack's tax
    codes, each a validated TaxCode dump keeping the pack's id."""
    from celerp.localization.taxcodes import TaxCode
    loaded: dict[str, dict] = {}
    absent: list[str] = []
    for code, entry in (_lock() or {}).items():
        path = _root() / "packs" / f"{code}.json"
        try:
            data = path.read_bytes()
        except OSError:
            absent.append(code)
            continue
        if hashlib.sha256(data).hexdigest() != entry.get("sha256"):
            log.error("Country pack %s does not match its digest in the lock", path.name)
            continue
        try:
            pack = json.loads(data)
            loaded[code] = {"currency": pack["company_defaults"]["currency"],
                            "taxes": [TaxCode.model_validate(c).model_dump(mode="json") for c in pack["taxes"]],
                            "cash_basis_cutoff": pack.get("cash_basis_cutoff"), "retired": pack.get("retired", []),
                            "item_rate_table": pack.get("item_rate_table", []),
                            **{block: pack.get(block, empty) for block, empty in COMPLIANCE_BLOCKS.items()},
                            "tags": pack.get("tags", []), "calendar": pack.get("calendar", "gregorian"), "version": entry.get("version"), "sha256": entry["sha256"]}
        except (ValueError, KeyError, TypeError) as exc:  # NoRateInForce and pydantic errors are ValueErrors
            log.error("Country pack %s does not have the pack format: %s", path.name, exc)
    if absent:
        log.error("Country packs missing from this build (%d): %s", len(absent), ", ".join(absent))
    return loaded


def applied_pack(settings: dict) -> dict:
    """The loaded pack of the localization the company last applied, {} when there is none."""
    return packs().get((settings.get("localization") or {}).get("country") or "", {})


def missing() -> tuple[str, ...]:
    """Lock codes with no loaded pack, in lock order; () when the lock is unreadable."""
    loaded = packs()
    return tuple(code for code in lock_codes() or () if code not in loaded)
