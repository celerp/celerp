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
from typing import get_args

from celerp.compliance.contracts import TaxComplianceKind
from celerp.modules.keyed_slot import KeyedSlot

_log = logging.getLogger(__name__)

NOT_CHECKED = type("NotChecked", (), {"__repr__": lambda self: "NOT_CHECKED"})()


def _not_callable(handler, kind: str, key: str) -> str | None:
    return None if callable(handler) else "Its handler cannot be called."


SLOT = KeyedSlot("tax_compliance", get_args(TaxComplianceKind), {},
                 create=lambda handler: handler, problem=_not_callable, noun="tax compliance entry")


def _rows(value, fields: tuple[str, ...]) -> bool:
    return isinstance(value, list) and all(
        isinstance(row, dict) and all(isinstance(row.get(f), str) for f in fields) for row in value)


# (kind, method) -> whether an answer has the contract's shape.
_SHAPES = {
    ("id_validator", None): lambda v: v is None or isinstance(v, str),
    ("legal_fields", None): lambda v: isinstance(v, dict) and all(
        isinstance(k, str) and isinstance(m, str) for k, m in v.items()),
    ("return_mapping", "types"): lambda v: _rows(v, ("type", "label")),
    ("return_mapping", "periods"): lambda v: _rows(v, ("period", "start", "end")),
    ("return_mapping", "boxes"): lambda v: _rows(v, ("box", "label")) and all(
        isinstance(r.get("tags"), list) and all(isinstance(t, str) for t in r["tags"]) for r in v),
    ("return_exporter", None): lambda v: isinstance(v, tuple) and len(v) == 2
        and isinstance(v[0], bytes) and isinstance(v[1], str),
    ("invoice_serializer", None): lambda v: isinstance(v, bytes),
}


def module_name(kind: str, key: str) -> str | None:
    """The display name of the module that fills (kind, key), or None."""
    owner = SLOT.module_of(kind, key)
    return owner[1] if owner else None


def module_version(module: str) -> str:
    """The loaded version of ``module``, or an empty string."""
    from celerp.modules.loader import loaded_modules

    return next((str(m.get("version", "")) for m in loaded_modules() if m.get("name") == module), "")


def ask(kind: str, key: str, settings: dict | None, method: str | None, *args):
    """The answer of the handler for (kind, key), its ``method`` when the kind's handler is
    an object; None when the company has none; ``NOT_CHECKED`` when it failed."""
    shape = _SHAPES[(kind, method)]
    if not SLOT.is_available(kind, key, settings):
        return None
    handler = SLOT.get(kind, key)
    try:
        answer = (getattr(handler, method) if method else handler)(*copy.deepcopy(args))
        failure = None if shape(answer) else "wrong shape"
    except Exception as exc:  # a module's own code: contained, never fatal
        failure = type(exc).__name__
    if failure is None:
        return answer
    module = SLOT.module_of(kind, key)[0]
    _log.warning("Tax compliance %s %r (%s) from %s %s failed: %s",
                 kind, key, method or "handler", module, module_version(module), failure)
    return NOT_CHECKED
