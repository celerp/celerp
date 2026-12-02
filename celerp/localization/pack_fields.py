# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Pack fields: the per-entity fields a country pack declares (``fields``) and the commodity
code rule (``legal.hs_code``).

A value never refuses: ``pack_field_messages`` gives a message per key beside a value that
breaks the pack's type or pattern, then the country module's ``legal_fields`` answer;
``hs_code_message`` states the pack's digit rule; ``hs_code_label`` is the label the code
reads under (the service label for a chapter 99 code when the pack names one).
"""
from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation

from celerp.localization import applied_pack


def pack_fields(settings: dict, entity: str) -> list[dict]:
    """The pack's field rows for ``entity`` (item, contact, document), [] when none."""
    return list((applied_pack(settings).get("fields") or {}).get(entity) or [])


def _is_number(value) -> bool:
    try:
        return Decimal(str(value)).is_finite()
    except InvalidOperation:
        return False


def _rule_message(row: dict, value) -> str | None:
    from ui.i18n import t

    if row.get("type") == "number" and not _is_number(value):
        return str(t("pack_field.err_number", label=row["label"]))
    if row.get("pattern") and not re.fullmatch(row["pattern"], str(value)):
        return str(t("pack_field.err_pattern", label=row["label"]))
    return None


def pack_field_messages(entity: str, values: dict, settings: dict) -> dict[str, str]:
    """{key: message} for the pack fields of ``entity`` set in ``values`` (blank values are
    unset): the pack rule first, then the country module's ``legal_fields`` check; a pack
    field the module could not check reads Not checked. {} when every value reads clean."""
    from celerp.compliance.entries import NOT_CHECKED, ask
    from ui.i18n import english, t

    rows = {row["key"]: row for row in pack_fields(settings, entity)}
    given = {k: v for k, v in (values or {}).items() if k in rows and v not in (None, "")}
    if not given:
        return {}
    with english():
        out = {k: m for k, v in given.items() if (m := _rule_message(rows[k], v))}
        country = (settings.get("localization") or {}).get("country") or ""
        answer = ask("legal_fields", country, settings, None, entity, given)
        if answer is NOT_CHECKED:
            answer = {k: str(t("tax_id.not_checked")) for k in given}
        for key, message in (answer or {}).items():
            if key in given:
                out.setdefault(key, message)
    return out


def hs_code_label(settings: dict, code: str | None = None) -> str | None:
    """The pack's label for the commodity code ``code`` (its service label for a chapter 99
    code), None when the pack names no label."""
    rule = applied_pack(settings).get("legal", {}).get("hs_code") or {}
    if code and str(code).startswith("99") and rule.get("service_label"):
        return rule["service_label"]
    return rule.get("label")


def hs_code_message(code: str | None, settings: dict) -> str | None:
    """The pack's digit rule message for ``code``, None when it holds, the code is blank or
    the pack sets no digit count."""
    from ui.i18n import english, t

    digits = (applied_pack(settings).get("legal", {}).get("hs_code") or {}).get("digits") or []
    if not code or not digits or (str(code).isdigit() and len(str(code)) in digits):
        return None
    with english():
        return str(t("hs_code.err_digits", label=hs_code_label(settings, code) or t("field.label.hs_code"),
                     digits=" / ".join(str(d) for d in digits)))
