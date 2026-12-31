# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Fingerprints of the product fields a store link last agreed on.

A store link keeps, per field, a fingerprint of the value both sides last held: the
value last imported from the store or last sent to it. A side whose value no longer
matches the fingerprint changed it since. Inbound applies a field only when the store
changed it; outbound sends a field only when Celerp changed it. A missing fingerprint
counts as changed, never as unchanged. A field both sides changed is held on the link
(``HELD_KEY``) while it waits on a person, and outbound never sends it until they decide.
"""
from __future__ import annotations

import hashlib
import json
from decimal import Decimal, InvalidOperation
from celerp.services.money import to_decimal

# Item fields a store link carries, by their item state key.
PRODUCT_FIELDS = ("sku", "name", "description", "sale_price")
LINK_KEY = "field_fingerprints"
HELD_KEY = "fields_held"


def outgoing_fields(state: dict) -> dict:
    """The value a store is sent for each of PRODUCT_FIELDS from an item's ``state``: its own,
    and for the price the Retail list's when the item has no sale price of its own."""
    return {**{key: state.get(key) for key in PRODUCT_FIELDS},
            "sale_price": state.get("sale_price", state.get("retail_price"))}


def _normal(value):
    if value is None:
        return ""
    if isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
        try:
            return str(to_decimal(value).normalize())
        except InvalidOperation:
            return str(value)
    if isinstance(value, str):
        return value.strip()
    return value


def fingerprint(value) -> str:
    """A short stable fingerprint of one field value."""
    raw = json.dumps(_normal(value), sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha1(raw.encode()).hexdigest()[:16]


def changed_since(link: dict, field: str, value) -> bool:
    """Whether ``value`` differs from what the link last agreed on for ``field``."""
    last = (link.get(LINK_KEY) or {}).get(field)
    return last is None or last != fingerprint(value)


def goes_out(link: dict, field: str, value) -> bool:
    """Whether outbound sends Celerp's ``value`` for ``field``: Celerp changed it since the
    link last agreed, and the field is not held in a conflict waiting on a person."""
    return field not in (link.get(HELD_KEY) or ()) and changed_since(link, field, value)


def _amount_text(value) -> str:
    return "" if value is None else _normal(to_decimal(value))


def statement_line_ident(line_date: str, amount, text: str, reference, balance) -> tuple:
    """What two identical lines of one statement share: the date, the amount in the bank's
    sign convention, the description with its spacing and case folded, the reference and the
    running balance."""
    return (line_date, _amount_text(amount), " ".join((text or "").upper().split()), (reference or "").strip(),
            _amount_text(balance))


def statement_line(line_date: str, amount, text: str, reference, balance, n: int) -> str:
    """The identity of one bank statement line on its bank: its ``statement_line_ident`` and
    ``n``, the line's place among identical lines of the same statement. The bank is not part
    of it (the unique index scopes it by bank), so a company restored with new bank ids still
    knows a line read again."""
    return fingerprint([*statement_line_ident(line_date, amount, text, reference, balance), n])


def statement_line_fitid(fitid: str, n: int) -> str:
    """The identity of a line its bank numbered itself (OFX FITID). ``n`` is the line's place
    among lines of the same statement that share the FITID (some banks repeat one); the first
    keeps the plain FITID identity."""
    return fingerprint(["FITID", fitid.strip()] + ([n] if n else []))
