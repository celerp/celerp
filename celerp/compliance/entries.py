# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""The ``tax_compliance`` slot reader (the contract is ``celerp.compliance.contracts``).

A handler belongs to the module that registers it: several country modules may fill the same
(kind, key) on one install, and a company is answered only by the module that serves it
(``serving``). ``ask`` calls that handler with copies of its arguments.
It returns None when no module serves the company for that key, and ``NOT_CHECKED`` when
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
from celerp.compliance import obligation
from celerp.compliance.obligation import KEY
from celerp.modules.keyed_slot import KeyedSlot, display_name, manifest_of

_log = logging.getLogger(__name__)

NOT_CHECKED = type("NotChecked", (), {"__repr__": lambda self: "NOT_CHECKED"})()


def _not_callable(handler, kind: str, key: str) -> str | None:
    return None if callable(handler) else "Its handler cannot be called."


SLOT = KeyedSlot(KEY, get_args(TaxComplianceKind), {},
                 create=lambda handler: handler, problem=_not_callable, noun="tax compliance entry", per_module=True)


def handler_of(module: str | None, kind: str, key: str):
    """``module``'s own handler for (kind, key), or None."""
    return SLOT.registered(kind, key).get(module)


def serving(kind: str, key: str, settings: dict | None, module: str | None = None) -> str | None:
    """The module whose handler for (kind, key) answers the company, or None. With ``module``
    (the one an operation or an obligation names) only that module, while the company uses it
    and it fills the key. Without, the module of the company's obligation when it fills the
    key, else the only module the company uses that does; several with none of them the
    obligation's is no answer, never a pick."""
    from celerp.modules.registry import uses_module

    used = [m for m in SLOT.registered(kind, key) if uses_module(settings or {}, m)]
    if module is None:
        module = (obligation.named(settings) or {}).get("module")
        if module not in used:
            module = used[0] if len(used) == 1 else None
    return module if module in used else None


def module_name(kind: str, key: str, settings: dict | None) -> str | None:
    """The display name of the module that answers the company for (kind, key), or None."""
    module = serving(kind, key, settings)
    return display_name(module) if module else None


def keys(kind: str) -> list[str]:
    """The keys of ``kind`` any module fills, sorted."""
    return sorted(key for (found, key), held in SLOT.registry().owned.items() if found == kind and held)


def keys_of(module: str, kind: str) -> list[str]:
    """The keys of ``kind`` that ``module`` fills, sorted."""
    return sorted(key for (found, key), held in SLOT.registry().owned.items() if found == kind and module in held)


def unavailable(module: str, kind: str, key: str | None = None) -> bool:
    """Whether ``module`` declares an entry of ``kind`` (``key``'s; with None, any) that is not
    registered: its handler could not be created or checked, or its pack was refused."""
    return any(p["module"] == module and p["kind"] == kind and key in (None, p["key"])
               and handler_of(module, kind, p["key"]) is None for p in SLOT.registry().problems)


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


def ask(kind: str, key: str, settings: dict | None, method: str | None, *args, module: str | None = None):
    """The answer of the handler that serves the company for (kind, key) (``serving``), its
    ``method`` when the kind's handler is an object; None when the company has none;
    ``NOT_CHECKED`` when it failed."""
    module = serving(kind, key, settings, module)
    if module is None:
        return None
    handler = handler_of(module, kind, key)
    try:
        return validate_answer(kind, (getattr(handler, method) if method else handler)(*copy.deepcopy(args)), method, key)
    except InvalidAnswer:
        failure = "wrong shape"
    except Exception as exc:  # a module's own code: contained, never fatal
        failure = type(exc).__name__
    _log.warning("Tax compliance %s %r (%s) from %s %s failed: %s",
                 kind, key, method or "handler", module, module_version(module), failure)
    return NOT_CHECKED
