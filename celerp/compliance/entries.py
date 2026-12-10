# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""The ``tax_compliance`` slot reader (the contract is ``celerp.compliance.contracts``).

``ask`` calls the handler a company may use for (kind, key) with copies of its arguments.
It returns None when no module the company uses fills that key, and ``NOT_CHECKED`` when
the handler raises or answers in the wrong shape; the caller applies its own outcome to
either. A failure is logged with the module, its version, the kind, key and method, and
never with the arguments or the error text, which can carry a tax number.
"""
from __future__ import annotations

import copy
import logging
from datetime import date
from typing import get_args

from celerp.compliance.answers import InvalidAnswer, validate_answer
from celerp.compliance.contracts import TaxComplianceKind
from celerp.modules.keyed_slot import KeyedSlot, manifest_of

_log = logging.getLogger(__name__)

NOT_CHECKED = type("NotChecked", (), {"__repr__": lambda self: "NOT_CHECKED"})()


def _not_callable(handler, kind: str, key: str) -> str | None:
    return None if callable(handler) else "Its handler cannot be called."


SLOT = KeyedSlot("tax_compliance", get_args(TaxComplianceKind), {},
                 create=lambda handler: handler, problem=_not_callable, noun="tax compliance entry")


def module_name(kind: str, key: str) -> str | None:
    """The display name of the module that fills (kind, key), or None."""
    owner = SLOT.module_of(kind, key)
    return owner[1] if owner else None


def keys_of(module: str, kind: str) -> list[str]:
    """The keys of ``kind`` that ``module`` fills, sorted."""
    return sorted(k for (found, k), (owner, _name) in SLOT.registry().modules.items() if found == kind and owner == module)


def handles(kind: str, key: str, method: str) -> bool:
    """Whether the handler registered for (kind, key) has ``method``."""
    return callable(getattr(SLOT.get(kind, key), method, None))


def module_version(module: str) -> str:
    """The loaded version of ``module``, or an empty string."""
    return str(manifest_of(module).get("version", ""))


def rule_version(module: str, day: date) -> dict | None:
    """``{"version", "schema_version"}`` of the newest rule change in ``module``'s manifest
    in force on ``day``; None when it declares none in force. Install and the slot reader
    refuse a manifest whose changes are malformed (``celerp.modules.pack_admission``)."""
    changes = [c for c in manifest_of(module).get("rule_changes") or []
               if date.fromisoformat(c["effective"]) <= day]
    if not changes:
        return None
    newest = max(changes, key=lambda c: c["effective"])
    return {"version": newest["version"], "schema_version": newest["schema_version"]}


def ask(kind: str, key: str, settings: dict | None, method: str | None, *args):
    """The answer of the handler for (kind, key), its ``method`` when the kind's handler is
    an object; None when the company has none; ``NOT_CHECKED`` when it failed."""
    if not SLOT.is_available(kind, key, settings):
        return None
    handler = SLOT.get(kind, key)
    try:
        return validate_answer(kind, (getattr(handler, method) if method else handler)(*copy.deepcopy(args)), method, key)
    except InvalidAnswer:
        failure = "wrong shape"
    except Exception as exc:  # a module's own code: contained, never fatal
        failure = type(exc).__name__
    module = SLOT.module_of(kind, key)[0]
    _log.warning("Tax compliance %s %r (%s) from %s %s failed: %s",
                 kind, key, method or "handler", module, module_version(module), failure)
    return NOT_CHECKED
