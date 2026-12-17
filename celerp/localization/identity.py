# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Tax identities: the dated tax numbers a company or a contact holds, as ``TaxIdentity`` rows.

``checked_rows`` is the one row rule both writers (company settings and contacts) apply;
``identity_messages`` asks the country module's validator about each number without ever
refusing it; ``printed_identity`` is the number a document, a contact copy or a report header
shows; ``legacy_identity_row`` turns a single free-text tax id into a row.
"""
from __future__ import annotations

import datetime as dt
import re

from fastapi import HTTPException

from celerp.accounting_roles import catalog_refusal
from celerp.localization import applied_pack
from celerp.localization.taxcodes import TaxIdentity, identity_on, list_fingerprint

OTHER = "other"
MAX_LENGTH = 64
_ISO_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


def schemes(settings: dict) -> list[str]:
    """The identity schemes the applied pack lists, in pack order ([] when it lists none)."""
    return [s["scheme"] for s in applied_pack(settings).get("identity_schemes") or []]


def default_scheme(settings: dict) -> str:
    """The applied pack's default identity scheme, else ``other``."""
    return next((s["scheme"] for s in applied_pack(settings).get("identity_schemes") or [] if s.get("default")),
                OTHER)


def _refuse(key: str, row: int, **params) -> None:
    raise HTTPException(status_code=422, detail=catalog_refusal(key, row=row, **params))


def iso_day(value) -> dt.date:
    """``value`` read as a calendar day written YYYY-MM-DD; ValueError for anything else."""
    if not isinstance(value, str) or not _ISO_DAY.fullmatch(value):
        raise ValueError(value)  # fromisoformat also reads week dates and basic forms
    return dt.date.fromisoformat(value)


def _valid_from(value, row: int) -> str | None:
    if value is None or value == "":
        return None
    try:
        return iso_day(value).isoformat()
    except ValueError:
        _refuse("tax_id.err_row_date", row, value=str(value))


def checked_rows(rows, current: list[dict], settings: dict) -> list[dict]:
    """``rows`` as stored, or 422 naming the first row that breaks a rule: a scheme the applied
    pack does not list (``other`` always passes; a pack listing none takes any scheme), a new or
    changed row's number outside 1 to 64 characters (a row stored unchanged keeps a longer
    migrated number), a label over 64 characters, a date that is not YYYY-MM-DD, or two rows of
    one scheme from one date."""
    if not isinstance(rows, list):
        raise HTTPException(status_code=422, detail=catalog_refusal("tax_id.err_list"))
    allowed = schemes(settings)
    stored, seen = [], set()
    for n, raw in enumerate(rows, start=1):
        if not isinstance(raw, dict) or set(raw) - {"scheme", "number", "label", "valid_from"}:
            raise HTTPException(status_code=422, detail=catalog_refusal("tax_id.err_list"))
        scheme, number, label = (raw.get(k) if raw.get(k) is not None else "" for k in ("scheme", "number", "label"))
        if not isinstance(scheme, str) or not scheme.strip() or (allowed and scheme not in (*allowed, OTHER)):
            _refuse("tax_id.err_row_scheme", n, scheme=str(scheme))
        if not isinstance(label, str) or len(label) > MAX_LENGTH:
            _refuse("tax_id.err_row_label", n)
        row = {"scheme": scheme, "number": number, "label": label, "valid_from": _valid_from(raw.get("valid_from"), n)}
        if row not in current and (not isinstance(number, str) or not number.strip() or len(number) > MAX_LENGTH):
            _refuse("tax_id.err_row_number", n)
        if (scheme, row["valid_from"]) in seen:
            _refuse("tax_id.err_row_duplicate", n, scheme=scheme)
        seen.add((scheme, row["valid_from"]))
        stored.append(TaxIdentity.model_validate(row).model_dump(mode="json"))
    return stored


def refuse_stale(current: list[dict] | dict, fingerprint: str | None, key: str) -> None:
    """409 (``key``) when the value was edited from one that has changed since (no fingerprint:
    written)."""
    if fingerprint is not None and list_fingerprint(current) != fingerprint:
        raise HTTPException(status_code=409, detail=catalog_refusal(key))


def identity_messages(rows: list[dict], settings: dict) -> list[str | None]:
    """Per row, the country module's validator message (None: the number reads as valid), or
    Not checked when no module the company uses checks that scheme or its check failed."""
    from celerp.compliance.entries import NOT_CHECKED, ask, serving
    from ui.i18n import english, t

    out: list[str | None] = []
    for row in rows:
        answer = ask("id_validator", row["scheme"], settings, None, row["scheme"], row["number"])
        if answer is NOT_CHECKED or (answer is None and serving("id_validator", row["scheme"], settings) is None):
            with english():
                answer = str(t("tax_id.not_checked"))
        out.append(answer)
    return out


def document_day(value, settings: dict) -> dt.date:
    """The day a document's tax numbers are read on: its date, else today where the company is."""
    from celerp.services.business_time import business_today

    try:
        return dt.date.fromisoformat(str(value)[:10])
    except ValueError:
        return business_today(settings.get("timezone"))


def printed_identity(rows: list[dict] | None, settings: dict, day: dt.date) -> str:
    """The number to print on ``day``: the row in force then under the applied pack's default
    scheme (``other`` when the pack names none); empty when there is none."""
    held = identity_on([TaxIdentity.model_validate(r) for r in rows or []], default_scheme(settings), day)
    return held.number if held else ""


def identity_days(lists: list[list[dict] | None], settings: dict, start: dt.date, end: dt.date) -> list[dt.date]:
    """The days from ``start`` to ``end`` on which ``printed_identity`` of any of ``lists`` can
    change: ``start`` and every ``valid_from`` of their rows under the default scheme after it,
    up to ``end``. Between two of these days each list prints one number."""
    scheme = default_scheme(settings)
    rows = [TaxIdentity.model_validate(r) for rows in lists for r in rows or []]
    return sorted({start} | {r.valid_from for r in rows if r.scheme == scheme and r.valid_from
                             and start < r.valid_from <= end})


def legacy_identity_row(number: str, country: str | None, settings: dict) -> tuple[dict, bool]:
    """A single free-text tax id as an identity row, and whether it had to be kept whole under
    ``other`` (over 64 characters or holding a line break). The row takes the applied pack's
    default scheme when ``country`` is the pack's country, else ``other``."""
    applied = (settings.get("localization") or {}).get("country")
    whole = len(number) > MAX_LENGTH or "\n" in number or "\r" in number
    scheme = default_scheme(settings) if country and country == applied and not whole else OTHER
    return {"scheme": scheme, "number": number, "label": "", "valid_from": None}, whole
