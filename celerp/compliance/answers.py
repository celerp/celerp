# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""The shape every ``tax_compliance`` handler answer must have (the contract is
``celerp.compliance.contracts``). A module's answer is untrusted: the slot call checks it
here before core uses it.
"""
from __future__ import annotations

import re

AUTHORITY_ID_MAX = 100
MESSAGE_MAX_BYTES = 64 * 1024
_HEX64 = re.compile(r"[0-9a-f]{64}")

# The states a transport may answer to each call.
_TRANSPORT_STATES = {"send": ("accepted", "rejected"), "query": ("accepted", "rejected"),
                     "cancel": ("cancelled", "rejected")}


class InvalidAnswer(ValueError):
    """A handler answered in a shape the contract does not allow."""


def _rows(value, fields: tuple[str, ...]) -> bool:
    return isinstance(value, list) and all(
        isinstance(row, dict) and all(isinstance(row.get(f), str) for f in fields) for row in value)


def _transport(method: str):
    def valid(v) -> bool:
        if not (isinstance(v, dict) and v.get("state") in _TRANSPORT_STATES[method]):
            return False
        ids, message = v.get("authority_ids"), v.get("message")
        if not (isinstance(ids, dict) and all(
                isinstance(k, str) and isinstance(i, str) and len(i) <= AUTHORITY_ID_MAX for k, i in ids.items())):
            return False
        if v["state"] == "accepted" and not ids:
            return False
        return isinstance(message, str) and len(message.encode()) <= MESSAGE_MAX_BYTES
    return valid


# (kind, method) -> whether an answer has the contract's shape.
SHAPES = {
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
    **{("authority_transport", method): _transport(method) for method in _TRANSPORT_STATES},
    ("fiscal_fixtures", None): lambda v: _rows(v, ("name", "expected_digest")) and all(
        isinstance(r.get("record"), dict) and _HEX64.fullmatch(r["expected_digest"]) for r in v),
    ("record_chain", "hash_input"): lambda v: isinstance(v, bytes),
    ("record_chain", "sign"): lambda v: isinstance(v, bytes),
    ("submission_kinds", None): lambda v: _rows(v, ("key", "label")),
}


def validate_answer(kind: str, value, method: str | None = None):
    """``value`` when it has the contract's shape for (kind, method); raises InvalidAnswer."""
    if not SHAPES[(kind, method)](value):
        raise InvalidAnswer(f"{kind} {method or 'handler'} answered in the wrong shape")
    return value
