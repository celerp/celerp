# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: MIT

from __future__ import annotations

import re
from collections.abc import Collection, Iterable
from datetime import date
from typing import NamedTuple

from fastapi import HTTPException
import sqlalchemy as sa
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from celerp.accounting_roles import Refused, catalog_refusal
from celerp.models.company import Company
from celerp.models.projections import (
    KEY_NUMBER, NUMBER_KEPT, NUMBER_KEYED, NUMBER_SHOWN, Projection, canonical_number, strip_number,
)
from celerp.services.auto_je import SUPPLIER_NUMBERED
from celerp.services.business_time import business_today
from celerp.services.company_settings import NUMBERING_CONFIRMED as CONFIRMED
from celerp.services.company_lock import lock_company
from celerp.services.periods import CalendarError, financial_year, financial_year_basis

_PREFIX_BY_DOC_TYPE = {
    "invoice": "INV",
    "proforma": "PF",
    "purchase_order": "PO",
    "quotation": "QUO",
    "shipping_doc": "SHIP",
    "credit_note": "CN",
    "debit_note": "SCN",
    "bill": "BILL",
    "memo": "MEMO",
    "list": "LST",
    "transfer": "TRF",
    "consignment_in": "CI",
    "subscription_invoice": "SUBI",
    "subscription_po": "SUBP",
    "production_order": "PRD",
    "audit": "AUD",
    "writeoff": "WO",
}


# Every list type has its own numbering counter.
_LIST_PREFIX_KEYS = {"quotation", "transfer", "audit", "writeoff", "shipping_doc"}

# The List types the shared "list" counter (LST) numbered before each type had its own and
# still numbers in a company that has it: quotation (and untyped) and transfer Lists.
_LEGACY_SHARES = ("quotation", "transfer")


def _shares(entry: dict | None) -> tuple[str, ...]:
    """The List types the shared "list" counter numbers, read from that counter alone: the
    types it is saved with. Every save of this version stamps them (_store), so an entry
    without them was last saved before each List type had its own counter and numbers
    quotation, untyped and transfer Lists. No counter numbers none."""
    if not entry:
        return ()
    return tuple(entry["shares"]) if "shares" in entry else _LEGACY_SHARES


def list_sequence_key(list_type: str | None, settings: dict | None = None) -> str:
    """The counter a List of ``list_type`` draws: its type's own, or the shared "list" counter
    while that counter numbers the type (_shares). No other counter changes it, so writing a
    document of any type never moves List numbering."""
    key = list_type if list_type in _LIST_PREFIX_KEYS else "quotation"
    return "list" if key in _shares(((settings or {}).get("sequences") or {}).get("list")) else key


def _store(company: Company, writes: dict[str, dict], confirmation: dict | None = None) -> None:
    """Save ``writes`` ({counter: its state}) into the company's numbering: the one writer of
    it. The shared "list" counter keeps the List types it numbers, unless the write names them.
    ``confirmation`` (_confirmation) is saved into a restored company's confirmed series."""
    settings = dict(company.settings or {})
    if confirmation and settings.get(CONFIRMED) is not None:
        settings[CONFIRMED] = {**settings[CONFIRMED], **confirmation}
    sequences = dict(settings.get("sequences") or {})
    for counter, seq in writes.items():
        if counter == "list":
            seq = {"shares": list(_shares(sequences.get("list"))), **seq}
        sequences[counter] = seq
    settings["sequences"] = sequences
    company.settings = settings


# Default pattern for all new companies
DEFAULT_PATTERN = "{PREFIX}-{YY}{MM}-{####}"

# The financial-year tokens: the year the financial year starts in, two and four digits.
_FY_TOKENS = ("{FYYY}", "{FY}")


def _fy_pattern(pattern: str) -> bool:
    return any(token in pattern for token in _FY_TOKENS)


class _Day(NamedTuple):
    """The day a number is given on, and the financial year holding it when the pattern
    names one: (first day, year it starts in on the company's calendar)."""
    day: date
    fy: tuple[date, int] | None


def _numbering_day(settings: dict, pattern: str, day: date | None) -> _Day:
    """The document's own date, or the company's business day when it has none. The
    financial year is read only for a pattern that shows it, so only such a pattern meets a
    calendar the country pack names and Celerp cannot use (CalendarError)."""
    from celerp.localization import applied_pack

    day = day or business_today(settings.get("timezone"))
    return _Day(day, financial_year(day, settings, applied_pack(settings)) if _fy_pattern(pattern) else None)


def _expand_pattern(pattern: str, prefix: str, on: _Day, seq_num: int) -> str:
    """Expand a numbering pattern into a concrete document reference."""
    # Count # chars to determine padding width
    match = re.search(r"\{(#+)\}", pattern)
    pad = len(match.group(1)) if match else 2

    day, result = on.day, pattern
    if on.fy:
        result = result.replace("{FYYY}", f"{on.fy[1]:04d}").replace("{FY}", f"{on.fy[1] % 100:02d}")
    result = result.replace("{PREFIX}", prefix)
    result = result.replace("{YYYY}", str(day.year))
    result = result.replace("{YY}", f"{day.year % 100:02d}")
    result = result.replace("{MM}", f"{day.month:02d}")
    result = result.replace("{DD}", f"{day.day:02d}")
    # Replace the {##...} token with zero-padded number
    result = re.sub(r"\{#+\}", f"{seq_num:0{pad}d}", result)
    return result


def _period_inputs(pattern: str, fy: bool) -> tuple[str, ...]:
    """What the period key of ``pattern`` names of a day, in key order: the financial year
    (``fy``: the day is read in one), the year, the month, the day.

    No year token: one period forever. A financial-year token starts a period on the first day
    of each financial year. A month needs a year and a day needs the month, so {DD} without
    {MM} counts through the year and {MM} without a year never resets."""
    inputs = ["fy"] if fy else []
    if "{YYYY}" in pattern or "{YY}" in pattern:
        inputs.append("year")
    if inputs and "{MM}" in pattern:
        inputs.append("month")
        if "{DD}" in pattern:
            inputs.append("day")
    return tuple(inputs)


def _period(pattern: str, on: _Day) -> str:
    """The key of the numbering period ``on`` falls in, as far as the pattern can tell periods
    apart (_period_inputs); each period keeps its own counter (``period_counters``)."""
    value = {"fy": lambda: on.fy[0].isoformat(), "year": lambda: str(on.day.year),
             "month": lambda: f"{on.day.month:02d}", "day": lambda: f"{on.day.day:02d}"}
    return "/".join(value[name]() for name in _period_inputs(pattern, on.fy is not None)) or "*"


def _frame(settings: dict, pattern: str) -> dict:
    """The numbering frame of ``pattern``: everything _period reads to cut days into periods,
    which is what the pattern names of a day and, for a financial-year pattern, the calendar and
    start month of the company's financial year. A period key names a period only in its frame."""
    from celerp.localization import applied_pack

    inputs = _period_inputs(pattern, _fy_pattern(pattern))
    frame: dict = {"period": "/".join(inputs)}
    if "fy" in inputs:
        frame["calendar"], frame["start"] = financial_year_basis(settings, applied_pack(settings))
    return frame


def _first_day(key: str) -> date | None:
    """The first day of the period ``key`` (_period) names, None for one period forever or a
    key _period does not write."""
    parts = key.split("/")
    try:
        fy = date.fromisoformat(parts.pop(0)) if len(parts[0]) == 10 else None
        year = int(parts.pop(0)) if parts and len(parts[0]) == 4 else None
        month = int(parts.pop(0)) if parts else None
        day = int(parts.pop(0)) if parts else 1
        if parts or (fy is None and year is None):
            return None
        if month is None:
            return max(fy, date(year, 1, 1)) if fy and year else fy or date(year, 1, 1)
        if year is None:
            year = fy.year if month >= fy.month else fy.year + 1
        return date(year, month, day)
    except (ValueError, TypeError):
        return None


def _in_frame(settings: dict, pattern: str, key: str) -> bool:
    """Whether the period ``key`` is one of ``pattern``'s frame (_frame): the key _period gives in
    it to the first day ``key`` names is ``key``. A counter keeps no frame, so a key named under
    another pattern, financial-year start or calendar is not a period of this frame."""
    if key == "*":
        return not _period_inputs(pattern, _fy_pattern(pattern))
    first = _first_day(key)
    return first is not None and _period(pattern, _numbering_day(settings, pattern, first)) == key


def _calendar_period(pattern: str, day: date) -> str:
    """The period key of ``day`` under a pattern without financial-year tokens, the only kind
    a counter could hold before financial-year numbering."""
    return _period(pattern, _Day(day, None))


# ── Counters from before per-period counting (celerp.services.counter_upgrade) ──
# A counter used to keep one ``next`` with the ``year``, ``month`` and ``day`` it last numbered
# on; now ``period_counters`` {period key: next}. A counter that never numbered keeps its saved
# next number in the period of the upgrade day. Going back a release restores the old shape from
# the latest period; branch series, authority ranges and financial-year patterns have none.

_OLD_KEYS = frozenset({"next", "year", "month", "day"})


def _last_day(counter: dict) -> date | None:
    try:
        year = int(counter.get("year") or 0)
        return date(year, int(counter.get("month") or 1), int(counter.get("day") or 1)) if year else None
    except (TypeError, ValueError):
        return None


def _next(counter: dict) -> int | None:
    try:
        number = int(counter.get("next"))
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def convert_counters(sequences: dict, today: date) -> dict:
    """``sequences`` with every old-shape counter in the per-period shape; ``today`` is the
    upgrade day (the company's business day) for a counter that never numbered. The input is
    not changed."""
    out = {}
    for name, counter in sequences.items():
        if not isinstance(counter, dict) or "period_counters" in counter or not _OLD_KEYS & set(counter):
            out[name] = counter
            continue
        converted = {k: v for k, v in counter.items() if k not in _OLD_KEYS}
        number = _next(counter)
        key = _calendar_period(str(counter.get("pattern") or DEFAULT_PATTERN),
                              _last_day(counter) or today)
        converted["period_counters"] = {key: number} if number else {}
        out[name] = converted
    return out


def _old_release_cannot_number(sequences: dict) -> bool:
    """Whether any counter uses numbering an older release cannot read."""
    for name, counter in sequences.items():
        if not isinstance(counter, dict):
            continue
        patterns = [str(counter.get("pattern") or ""), *map(str, (counter.get("branch_series") or {}).values())]
        if "@" in name or counter.get("branch_series") or counter.get("authority_range") \
                or any(token in pattern for token in _FY_TOKENS for pattern in patterns):
            return True
    return False


def restore_counters(sequences: dict) -> dict:
    """``sequences`` with every per-period counter back in the old shape: the next number of the
    latest period its pattern in force numbered, with that period's year, month and day. A
    counter an earlier pattern left (a month's under a pattern that now counts by year, say) is
    not continued from, and a pattern that has not numbered yet restores no number. The input is
    not changed."""
    out = {}
    for name, counter in sequences.items():
        if not isinstance(counter, dict) or "period_counters" not in counter:
            out[name] = counter
            continue
        restored = {k: v for k, v in counter.items() if k != "period_counters"}
        periods = counter.get("period_counters") or {}
        # The pattern's own keys have as many parts as the key it gives any day, each a number.
        shape = _calendar_period(str(counter.get("pattern") or DEFAULT_PATTERN), date.min).split("/")
        in_force = [key for key in periods if (parts := key.split("/")) == shape or (
            len(parts) == len(shape) and "*" not in shape and all(part.isdigit() for part in parts))]
        if in_force:
            key = max(in_force)
            restored["next"] = periods[key]
            parts = [int(part) for part in key.split("/")] if key != "*" else []
            if parts:
                restored.update(year=parts[0], month=parts[1] if len(parts) > 1 else 1,
                                day=parts[2] if len(parts) > 2 else 1)
        out[name] = restored
    return out


def convert_stored_counters(company, today: date) -> int:
    """Convert ``company``'s stored counters (any object with ``settings``) in place through
    _store and return how many changed."""
    stored = dict((company.settings or {}).get("sequences") or {})
    converted = convert_counters(stored, today)
    changed = {name: c for name, c in converted.items() if c is not stored[name]}
    if changed:
        _store(company, changed)
    return len(changed)


def cannot_go_back(company) -> bool:
    """Whether ``company``'s counters use numbering an older release cannot read."""
    return _old_release_cannot_number(dict((company.settings or {}).get("sequences") or {}))


def restore_stored_counters(company) -> int | None:
    """Turn ``company``'s counters back into the old shape through _store and return how many
    changed, or None when they use numbering an older release cannot read (nothing written)."""
    if cannot_go_back(company):
        return None
    stored = dict((company.settings or {}).get("sequences") or {})
    restored = restore_counters(stored)
    changed = {name: c for name, c in restored.items() if c is not stored[name]}
    if changed:
        _store(company, changed)
    return len(changed)


# The tokens Celerp fills in a numbering pattern, besides the sequence token ({#}, {##}, ...).
_PATTERN_TOKENS = frozenset({"PREFIX", "YYYY", "YY", "FYYY", "FY", "MM", "DD"})


def require_pattern(pattern: str, field: str = "pattern") -> str:
    """Return ``pattern`` when it numbers documents, else refuse it naming ``field``. A pattern
    is text and whole tokens: exactly one sequence token, any of the tokens Celerp fills in,
    and no curly bracket outside a token, so every number it gives is filled in completely."""
    pieces = re.split(r"(\{[^{}]*\})", pattern)
    text, tokens = pieces[0::2], [piece[1:-1] for piece in pieces[1::2]]
    sequence = [token for token in tokens if re.fullmatch(r"#+", token)]
    if not sequence:
        raise Refused("documents.err_numbering_no_sequence_token", example="{####}", field=field)
    unknown = [f"{{{token}}}" for token in tokens if token not in _PATTERN_TOKENS and token not in sequence]
    if unknown:
        raise Refused("documents.err_numbering_unknown_tokens", tokens=", ".join(unknown), field=field)
    if len(sequence) > 1:
        raise Refused("documents.err_numbering_many_sequence_tokens", example="{####}", field=field)
    if any("{" in part or "}" in part for part in text):
        raise Refused("documents.err_numbering_stray_brace", example="{YYYY}", field=field)
    return pattern


def _require_company_pattern(settings: dict, pattern: str, field: str) -> str:
    """require_pattern, and a financial-year token only once the company has a financial year."""
    require_pattern(pattern, field)
    if _fy_pattern(pattern) and not settings.get("fiscal_year_start"):
        raise Refused("documents.err_numbering_fy_unset", field=field)
    return pattern


# The longest number a record can have: a record is stored under its number, and a longer
# one would not fit the index of the keys records are stored under.
MAX_NUMBER_LENGTH = 100


def require_storable_number(number: str) -> str:
    """Return ``number`` when a record can be stored under it, else refuse it (422): a NUL
    character, which the database cannot hold, or a number past the limit, whether the number
    was typed or generated by a counter."""
    if "\x00" in number:
        raise HTTPException(status_code=422, detail=catalog_refusal("documents.err_number_nul"))
    if len(number) > MAX_NUMBER_LENGTH:
        raise HTTPException(status_code=422, detail=catalog_refusal(
            "documents.err_number_too_long", max=MAX_NUMBER_LENGTH, length=len(number)))
    return number


def require_doc_type(doc_type: str) -> str:
    """Return ``doc_type`` when it is a document type this app numbers, else refuse it, echoing
    the value sent as written (a label made up from it would name a type that does not exist)."""
    if doc_type not in _PREFIX_BY_DOC_TYPE:
        raise Refused("documents.err_numbering_unknown_type", value=str(doc_type),
                      types=", ".join(sorted(_PREFIX_BY_DOC_TYPE)))
    return doc_type


# The next number a series draws from the authority range it holds, kept in the series' state
# from the first number the range gives until the range is removed or starts elsewhere.
_RANGE_NEXT = "range_next"


class _Series(NamedTuple):
    """One numbering series of a counter: the company's own, or a branch's (``branch_series``),
    whose state is kept under ``<counter>@<branch_id>`` and which takes the counter's prefix."""
    key: str
    state: dict
    prefix: str
    pattern: str
    range: dict | None


def _series(settings: dict, counter: str, branch: str | None) -> _Series:
    sequences = settings.get("sequences") or {}
    base = dict(sequences.get(counter) or {})
    prefix = str(base.get("prefix") or _PREFIX_BY_DOC_TYPE[counter])
    key, state, pattern = counter, base, str(base.get("pattern") or DEFAULT_PATTERN)
    if branch and (branch_pattern := (base.get("branch_series") or {}).get(branch)):
        key = f"{counter}@{branch}"
        state, pattern = dict(sequences.get(key) or {}), str(branch_pattern)
    return _Series(key, state, prefix, pattern, (base.get("authority_range") or {}).get(key))


def series_key(settings: dict, counter: str, branch: str | None = None) -> str:
    """The key of the numbering series a document of ``counter`` numbered in ``branch`` draws:
    the counter, or ``<counter>@<branch_id>`` for a branch's own series."""
    return _series(settings, counter, branch).key


def _counter(settings: dict, counter: str, day: date | None = None,
             branch: str | None = None) -> tuple[_Series, _Day, str, int]:
    """(series, numbering day, period key, next number) of ``counter``: the counter of the
    period the day falls in. A series holding an authority range counts through the range
    instead (``range_next``, from the range's first number), whatever the period or the
    pattern, so the range gives each of its numbers once. Numbers the series gave outside the
    range never move it."""
    series = _series(settings, counter, branch)
    on = _numbering_day(settings, series.pattern, day)
    period = _period(series.pattern, on)
    if series.range:
        number = max(int(series.state.get(_RANGE_NEXT) or 0), int(series.range["from"]))
    else:
        number = int((series.state.get("period_counters") or {}).get(period) or 1)
    return series, on, period, number


def _moved(series: _Series, period: str, number: int) -> dict:
    """The state of ``series`` once its next number in ``period`` is ``number``."""
    state = {**series.state, "period_counters": {**(series.state.get("period_counters") or {}), period: number}}
    if series.range:
        state[_RANGE_NEXT] = number
    return state


# An authority range is running out once under a tenth of its numbers, or under this many days, are left.
RANGE_DAYS_WARNING = 30


def ending_ranges(settings: dict, day: date) -> list[dict]:
    """The authority ranges running out on ``day``, soonest to expire first: under a tenth of
    their numbers or under RANGE_DAYS_WARNING days left, each ``{series, reference, from, to,
    expires, left}``, ``left`` the numbers still to give from the series' next one."""
    found = []
    for counter, base in (settings.get("sequences") or {}).items():
        if counter not in _PREFIX_BY_DOC_TYPE or not isinstance(base, dict):
            continue
        for key, rng in (base.get("authority_range") or {}).items():
            _, _, _, number = _counter(settings, counter, day, key.partition("@")[2] or None)
            left = max(int(rng["to"]) - number + 1, 0)
            if left * 10 < int(rng["to"]) - int(rng["from"]) + 1 \
                    or (date.fromisoformat(rng["expires"]) - day).days < RANGE_DAYS_WARNING:
                found.append({"series": key, **rng, "left": left})
    return sorted(found, key=lambda r: (r["expires"], r["series"]))


def _first_free(settings: dict, counter: str, held: Collection[str], day: date | None = None,
                branch: str | None = None) -> tuple[str, str, dict]:
    """(the reference the next document of ``counter`` takes, the key of its series, the
    series once it is taken): the first number from the series' next one that is not in
    ``held`` (held_numbers). The preview and the number given both read this one rule; a number
    past the series' authority range, or a day after the range expires, is refused naming the
    series and the range's reference (409), and a number too long to store is refused
    (require_storable_number), before the series it returns moves."""
    series, on, period, number = _counter(settings, counter, day, branch)
    while (ref := _expand_pattern(series.pattern, series.prefix, on, number)) in held:
        number += 1
    if (rng := series.range) and (number > int(rng["to"]) or on.day > date.fromisoformat(rng["expires"])):
        raise HTTPException(status_code=409, detail=catalog_refusal(
            "documents.err_numbering_range_used" if number > int(rng["to"]) else "documents.err_numbering_range_expired",
            series=series.key, reference=rng["reference"], expires=rng["expires"]))
    require_storable_number(ref)
    state = _moved(series, period, number + 1)
    if series.key == counter:
        state.update(prefix=series.prefix, pattern=series.pattern)
    return ref, series.key, state


def next_doc_ref(company: Company, doc_type: str, held: Collection[str], day: date | None = None,
                 branch: str | None = None) -> str:
    """Take the next reference of ``doc_type``'s counter that is not in ``held`` and advance
    the counter past it: the counter of the period ``day`` (the document's date; the company's
    business day when None) falls in, in ``branch``'s series when it has one.

    ``company`` must come from locked_company(), taken before any document row lock;
    a counter change on any other company object is refused at flush."""
    require_doc_type(doc_type)
    ref, key, state = _first_free(dict(company.settings or {}), doc_type, held, day, branch)
    _store(company, {key: state})
    return ref


def branch_numbered(settings: dict, counter: str) -> bool:
    """Whether ``counter`` has branch series, so a document numbered from it needs a branch."""
    return bool(((settings.get("sequences") or {}).get(counter) or {}).get("branch_series"))


def governed(settings: dict, doc_type: str) -> bool:
    """Whether ``doc_type`` is numbered under the company's tax authority obligation today:
    its numbers go without gaps and never back."""
    from celerp.compliance import obligation

    return obligation.governs(settings, doc_type, business_today(settings.get("timezone"))) is not None


def draft_counter(doc_type: str, settings: dict) -> str:
    """The counter a new draft of ``doc_type`` is numbered from. A draft invoice, and a draft
    credit note under an obligation, is numbered from the proforma counter; finalize gives it
    its own number, so a deleted draft leaves no gap in the series."""
    return "proforma" if doc_type == "invoice" or doc_type == "credit_note" and governed(settings, doc_type) else doc_type


# The numbers a Document or List shows, keeps and is stored under.
_NUMBERS = (NUMBER_SHOWN, NUMBER_KEPT, NUMBER_KEYED)


class Holder(NamedTuple):
    """The record holding a number: its kind ("doc" or "list"), the number it shows and its id."""
    kind: str
    shown: str
    entity_id: str


def of_contact(contact: str):
    """Whether a Document names ``contact``, by the name it holds or the one its contact has
    now, whatever the case and spacing. A Document that names nobody may be anyone's."""
    from celerp_contacts.references import party_name_sql  # a migration loads this file without Contacts

    def same(name):
        return sa.func.lower(sa.func.btrim(sa.func.regexp_replace(name, r"\s+", " ", "g")))

    held, shown = Projection.state["contact_name"].as_string(), party_name_sql()
    wanted = same(sa.literal(contact, sa.Text))
    return or_(same(held) == wanted, same(shown) == wanted, sa.func.coalesce(shown, "") == "")


async def number_holder(session: AsyncSession, company_id, number: str, *,
                        exclude_entity_id: str | None = None,
                        doc_type: str | None = None, contact: str | None = None) -> Holder | None:
    """The Holder (kind, number shown, id) for the Document or List other than
    ``exclude_entity_id`` that shows, keeps or is stored under ``number``, both sides compared in
    their canonical form; None when the number is free. A number a record is stored under stays
    its own for good, so no other record takes it even after that record is renumbered. Documents
    and Lists share one number space, so every number is checked against this one rule.
    ``doc_type`` narrows only the Documents whose shown or kept number counts to that type, for
    imported books, where another system's bill and invoice may carry the same number; every List
    still counts. ``contact`` narrows them further to that contact's (of_contact), for a type
    the supplier numbers (SUPPLIER_NUMBERED). A number any record is stored under counts whatever its type, since its
    storage key can hold one record only. The holder is named by the first number it has, without
    the spaces it may be stored with."""
    candidate = canonical_number(sa.literal(strip_number(number), sa.Text))
    shown_or_kept = or_(NUMBER_SHOWN == candidate, NUMBER_KEPT == candidate)
    if doc_type:
        same_series = Projection.state["doc_type"].as_string() == doc_type
        if contact and doc_type in SUPPLIER_NUMBERED:
            same_series = and_(same_series, of_contact(contact))
        shown_or_kept = and_(shown_or_kept, or_(Projection.entity_type == "list", same_series))
    query = select(Projection.entity_type, Projection.entity_id, Projection.state["ref_id"].as_string(),
                   Projection.state["doc_number"].as_string(), KEY_NUMBER).where(
        Projection.company_id == company_id,
        Projection.entity_type.in_(("doc", "list")),
        or_(NUMBER_KEYED == candidate, shown_or_kept),
    )
    if exclude_entity_id:
        # A record may take back its own number, shown or stored under.
        query = query.where(Projection.entity_id != exclude_entity_id)
    row = (await session.execute(query.limit(1))).first()
    if row is None:
        return None
    kind, entity_id, *numbers = row
    return Holder(kind, next(n for n in (strip_number(str(n or "")) for n in numbers) if n), entity_id)


async def require_number_free(session: AsyncSession, company_id, number: object, *,
                              exclude_entity_id: str | None = None, doc_type: str | None = None,
                              contact: str | None = None) -> str:
    """Return ``number`` as a record stores it (strip_number) once no other
    Document or List holds it (number_holder); refuse it while one does, naming which kind holds
    it and the number as that record shows it. Every writer stores the returned number. The
    company lock serializes the check with every other numbering write. A number that is not
    text or is blank, or one no record can be stored under, is refused first."""
    if not isinstance(number, str) or not (number := strip_number(number)):
        raise HTTPException(status_code=422, detail=catalog_refusal("documents.err_number_required"))
    require_storable_number(number)
    await lock_company(session, company_id)
    holder = await number_holder(session, company_id, number, exclude_entity_id=exclude_entity_id,
                                 doc_type=doc_type, contact=contact)
    if holder is not None:
        raise HTTPException(status_code=409, detail=catalog_refusal(
            "documents.err_doc_number_taken" if holder.kind == "doc" else "documents.err_list_number_taken",
            number=holder.shown))
    return number


async def free_number(session: AsyncSession, company_id, number: object, **check) -> object:
    """``number`` as a record stores it: none stays none, a text blank once stripped is
    stored as empty and needs no check, and any other goes through require_number_free."""
    if number is None or isinstance(number, str) and not strip_number(number):
        return number and ""
    return await require_number_free(session, company_id, number, **check)


# The first numbers of a counter held_numbers reads; each further read doubles.
_WINDOW = 16


async def held_numbers(session: AsyncSession, company_id, settings: dict, counters: Iterable[str],
                       day: date | None = None, branch: str | None = None) -> frozenset[str]:
    """The numbers, as ``counters`` give them on ``day`` in ``branch``'s series, that a
    Document or List holds among those the counters give next, as number_holder decides, read
    until each counter reaches a free one. The window doubles, so a long run of taken numbers
    costs a few indexed reads, never one per number."""
    held: set[str] = set()
    size, todo = _WINDOW, set(counters)
    while todo:
        windows = {counter: _candidates(settings, counter, size, day, branch) for counter in todo}
        wanted = sa.values(sa.column("number", sa.Text), name="wanted").data(
            [(ref,) for ref in sorted({ref for refs in windows.values() for ref in refs})])
        # One join per number, so each candidate is read through that number's index.
        held.update((await session.execute(sa.union(*(select(wanted.c.number).join(Projection, sa.and_(
            Projection.company_id == company_id, Projection.entity_type.in_(("doc", "list")),
            number == canonical_number(wanted.c.number))) for number in _NUMBERS)))).scalars())
        todo = {counter for counter, refs in windows.items() if held.issuperset(refs)}
        size *= 2
    return frozenset(held)


def _candidates(settings: dict, counter: str, count: int, day: date | None, branch: str | None) -> list[str]:
    """The ``count`` references ``counter`` gives from its next number, taken or not."""
    series, on, _period, number = _counter(settings, counter, day, branch)
    return [_expand_pattern(series.pattern, series.prefix, on, n) for n in range(number, number + count)]


# A company restored from a backup (a company restore or System Recovery) holds the backup's
# counters, while the tax authority may since have accepted later numbers from the same
# taxpayer, dated in any period: a back-dated or a post-dated one included. Every such restore
# lists nothing as confirmed (company_backup.written_from_copy, in a setting no backup carries):
# {series key: {"periods": [period keys], "after": period key}}. A person confirms a series
# against the authority's record (update_sequence ``confirm``), one period at a time, with that
# period's next number. A confirmation vouches for the period it names and nothing after it,
# unless the person also names the latest period the authority's record has numbers in: every
# period after that one is then covered, since the authority holds no number there. A copy
# cannot know a post-dated number the authority accepted after the backup, so coverage of a
# later period is never inferred from today's date or the copy's counters. The latest period
# named most recently is the one in force; it is refused when the series holds a counter in a
# period after it, a period confirmed with next number 1 aside. Every other period
# stays held until its own confirmation. An authority range counts one counter in every period
# (_counter), so one confirmation made while it is in force covers them all; the entry records
# the range's first number ("range"). A range set, moved to start elsewhere or removed afterwards
# ends that (update_sequence), as its count ends with it: a range set again, the same one
# included, is unconfirmed until its own confirmation. A latest period named while a range is in force is
# checked as without one, so it holds nothing back once the range is removed.
def _order(period: str) -> tuple[str, ...]:
    """A period key (_period) as the calendar orders it. A financial year's month with no year
    token ("<first day>/<MM>") counts from the year's first month, so in an April year January
    comes after October; every other key orders part by part as it reads."""
    parts = period.split("/")
    if len(parts) > 1 and len(parts[0]) == 10 and len(parts[1]) == 2:
        parts[1] = f"{(int(parts[1]) - int(parts[0][5:7])) % 12:02d}"
    return tuple(parts)


def _latest_held(settings: dict, series: _Series) -> str | None:
    """The latest period of the frame in force ``series`` holds a counter for, or None while it
    holds none."""
    return max((p for p in series.state.get("period_counters") or {} if _in_frame(settings, series.pattern, p)),
               key=_order, default=None)


def _after_in_force(settings: dict, series: _Series, entry: dict) -> str | None:
    """The latest period confirmation ``entry`` named, while the frame it was named in (_frame) is
    ``series``' frame; None otherwise, so after a change of pattern, financial-year start or
    calendar no period is covered until a latest is named in the new frame."""
    return entry.get("after") if entry.get("frame") == _frame(settings, series.pattern) else None


def _confirmation(settings: dict, series: _Series, period: str, latest: str | None, state: dict) -> dict:
    """The confirmation of ``series`` for ``period`` (saved by _store), added to the periods its
    earlier confirmations name. ``latest``, the latest period the authority's record has numbers
    in, replaces the one named before (None keeps it): the most recent statement is the one in
    force. It is refused when ``state``, the series once this call is saved, holds a counter in a
    later period of the frame in force (_in_frame), other than a confirmed period whose next number
    is 1. The latest is stored with its frame (_frame); one kept keeps the frame it was named in."""
    entry = (settings.get(CONFIRMED) or {}).get(series.key)
    periods = sorted({*(entry["periods"] if entry else ()), period})
    after, frame = (entry["after"], entry.get("frame")) if entry else (None, None)
    if latest is not None:
        counters = state.get("period_counters") or {}
        held = [p for p, n in counters.items()
                if _in_frame(settings, series.pattern, p) and _order(p) > _order(latest)
                and not (p in periods and int(n or 1) <= 1)]
        if held:
            raise Refused("documents.err_numbering_latest_held", series=series.key,
                          period=max(held, key=_order), field="latest")
        after, frame = latest, _frame(settings, series.pattern)
    return {series.key: {"periods": periods, "after": after, "frame": frame,
                         "range": series.range["from"] if series.range else None}}


def _range_unconfirmed(entry: dict, series: _Series) -> bool:
    """Whether ``series`` holds an authority range its confirmation ``entry`` was not made under."""
    return bool(series.range) and entry.get("range") != series.range["from"]


def _unconfirmed(settings: dict, series: _Series, period: str) -> bool:
    """Whether a restored company's ``series`` may not give a governed number in ``period``:
    no confirmation names it, or names an earlier period of the frame in force as the latest the
    authority's record has numbers in (_after_in_force); an authority range is unconfirmed until a
    confirmation made while it is in force."""
    confirmed = settings.get(CONFIRMED)
    if confirmed is None:
        return False
    entry = confirmed.get(series.key)
    if entry is None or _range_unconfirmed(entry, series):
        return True
    after = _after_in_force(settings, series, entry)
    return not (series.range or period in entry["periods"] or after is not None and _order(period) > _order(after))


async def claim_number(session: AsyncSession, company: Company, counter: str, day: date | None = None,
                       branch: str | None = None) -> str:
    """The next number of ``counter`` (next_doc_ref) that no Document or List holds. A number
    a user, an import or another counter already gave is skipped, never reused, and nothing is
    renumbered; a governed type (governed) skips nothing: a held number is refused naming it,
    and the refusal rolls the counter back with the transaction, so its series has no gap. A
    governed series a restored company has not confirmed for the period of ``day``
    (_unconfirmed) is refused (409), naming the day.
    ``company`` comes from locked_company(), as for next_doc_ref()."""
    settings = dict(company.settings or {})
    if governed(settings, counter):
        series, on, period, _number = _counter(settings, counter, day, branch)
        if _unconfirmed(settings, series, period):
            raise HTTPException(status_code=409, detail=catalog_refusal(
                "documents.err_numbering_unconfirmed", series=series.key, date=on.day.isoformat(), field="next"))
        return await require_number_free(session, company.id, next_doc_ref(company, counter, (), day, branch))
    held = await held_numbers(session, company.id, settings, [counter], day, branch)
    return next_doc_ref(company, counter, held, day, branch)


async def peek_draft_ref(session: AsyncSession, company: Company, doc_type: str) -> str:
    """The reference the next new draft of ``doc_type`` would take, without taking it."""
    settings = dict(company.settings or {})
    counter = draft_counter(doc_type, settings)
    return _first_free(settings, counter, await held_numbers(session, company.id, settings, [counter]))[0]


def _row_counter(doc_type: str, settings: dict) -> str | None:
    """The counter the Numbering row for ``doc_type`` shows, or None when nothing draws it:
    the transfer row shows the shared counter while transfers draw it, and the shared
    counter has its own row only while the company has it."""
    if doc_type == "list":
        return "list" if (settings.get("sequences") or {}).get("list") else None
    return list_sequence_key(doc_type, settings) if doc_type == "transfer" else doc_type


def _row_counters(settings: dict) -> dict[str, str]:
    """{doc type: the counter its Numbering row shows} for every counter something draws."""
    return {doc_type: counter for doc_type in _PREFIX_BY_DOC_TYPE if (counter := _row_counter(doc_type, settings))}


def get_all_sequences(company: Company, held: Collection[str]) -> list[dict]:
    """The numbering config of every counter something draws, one row per doc type, with the
    current period's next number and the reference its next document takes past the numbers in
    ``held`` (held_numbers), or the refusal its next document meets (a number too long to store,
    an authority range used up or expired, a calendar the country pack names that Celerp cannot
    use)."""
    settings = dict(company.settings or {})
    rows = []
    for doc_type, counter in _row_counters(settings).items():
        series = _series(settings, counter, None)
        try:
            number = _counter(settings, counter)[3]
            preview, refusal = _first_free(settings, counter, held)[0], None
        except HTTPException as e:
            preview, refusal = None, e.detail
        except CalendarError as e:
            number, preview, refusal = None, None, e.detail
        rows.append({"doc_type": doc_type, "prefix": series.prefix, "pattern": series.pattern,
                     "next": number, "preview": preview, "refusal": refusal,
                     "confirmation": _confirmations(settings, doc_type, counter)})
    return rows


def _confirmations(settings: dict, doc_type: str, counter: str) -> list[dict] | None:
    """The series a restored company confirms on the governed Numbering row of ``doc_type``:
    the type's own (branch None) and each branch's own, with its pattern, whether one
    confirmation covers every period (an authority range, or a pattern with one period), the
    periods it was confirmed for (None while unconfirmed, as is an authority range set or moved
    since its confirmation), the period after which it vouches for every period (None
    while no confirmation named the latest period the authority has numbers in, in the frame in
    force: _after_in_force), and the latest period of that frame the series holds a counter for
    (None while it holds none). None for any
    other row."""
    if settings.get(CONFIRMED) is None or not governed(settings, doc_type):
        return None
    branches = ((settings.get("sequences") or {}).get(counter) or {}).get("branch_series") or {}
    rows = []
    for branch in (None, *branches):
        series = _series(settings, counter, branch)
        entry = (settings.get(CONFIRMED) or {}).get(series.key) or {}
        if _range_unconfirmed(entry, series):
            entry = {}
        one = _period(series.pattern, _numbering_day(settings, series.pattern, None)) == "*"
        rows.append({"branch": branch, "pattern": series.pattern, "every_period": bool(series.range) or one,
                     "periods": entry.get("periods"), "after": _after_in_force(settings, series, entry),
                     "latest_held": _latest_held(settings, series)})
    return rows


async def numbering_rows(session: AsyncSession, company: Company) -> list[dict]:
    """The Numbering tab's rows (get_all_sequences), each preview the number its next
    document gets."""
    settings = dict(company.settings or {})
    counters = set(_row_counters(settings).values())
    try:
        held = await held_numbers(session, company.id, settings, counters)
    except CalendarError:
        # Each row whose pattern needs the calendar shows its refusal (get_all_sequences).
        held = await held_numbers(session, company.id, settings, {
            c for c in counters if not _fy_pattern(_series(settings, c, None).pattern)})
    return get_all_sequences(company, held)


def _namespace(counter: str, seq: dict) -> str:
    """The numbers a counter can give, as its pattern with its prefix filled in."""
    pattern = str(seq.get("pattern") or DEFAULT_PATTERN)
    return pattern.replace("{PREFIX}", str(seq.get("prefix") or _PREFIX_BY_DOC_TYPE[counter]))


def _branch_series(settings: dict, raw) -> dict[str, str]:
    """``raw`` as the branch series of a type ({branch_id: pattern}), each branch one the
    company's obligation names and each pattern one require_pattern accepts (V6)."""
    from celerp.compliance import obligation

    if not isinstance(raw, dict):
        raise Refused("documents.err_numbering_branch_unknown", branch=str(raw), field="branch_series")
    known = {b["branch_id"] for b in obligation.branches(settings)}
    for branch, pattern in raw.items():
        if branch not in known:
            raise Refused("documents.err_numbering_branch_unknown", branch=str(branch), field="branch_series")
        if not isinstance(pattern, str):
            raise Refused("documents.err_numbering_no_sequence_token", example="{####}", field="branch_series")
        _require_company_pattern(settings, pattern, "branch_series")
    return dict(raw)


_RANGE_KEYS = frozenset({"from", "to", "expires", "reference"})


def _refuse_range(key: str, /, series: str, **params):
    raise Refused(key, series=series, field="authority_range", **params)


def _authority_ranges(doc_type: str, seq: dict, raw) -> dict[str, dict]:
    """``raw`` as the authority ranges of a type ({series key: {from, to, expires, reference}}),
    each series the type's own or one of its branch series, each range whole and valid, and no
    two ranges sharing a number (V5)."""
    from celerp.localization.identity import iso_day

    series_keys = {doc_type, *(f"{doc_type}@{b}" for b in seq.get("branch_series") or {})}
    if not isinstance(raw, dict):
        _refuse_range("documents.err_range_series", str(raw))
    ranges: dict[str, dict] = {}
    for series, rng in raw.items():
        if series not in series_keys:
            _refuse_range("documents.err_range_series", str(series))
        if not isinstance(rng, dict) or set(rng) != _RANGE_KEYS:
            _refuse_range("documents.err_range_numbers", series)
        first, last = rng["from"], rng["to"]
        if not all(type(n) is int for n in (first, last)) or first < 1 or last < first:
            _refuse_range("documents.err_range_numbers", series)
        try:
            expires = iso_day(rng["expires"]).isoformat()
        except (TypeError, ValueError):
            _refuse_range("documents.err_range_expires", series)
        reference = rng["reference"].strip() if isinstance(rng["reference"], str) else ""
        if not 1 <= len(reference) <= 100:
            _refuse_range("documents.err_range_reference", series)
        ranges[series] = {"from": first, "to": last, "expires": expires, "reference": reference}
    ordered = sorted(ranges.items(), key=lambda item: item[1]["from"])
    for (one, a), (other, b) in zip(ordered, ordered[1:]):
        if b["from"] <= a["to"]:
            _refuse_range("documents.err_range_overlap", one, other=other)
    return ranges


def update_sequence(company: Company, doc_type: str, prefix: str | None = None,
                    pattern: str | None = None, next_num: int | None = None,
                    branch_series: dict | None = None, authority_range: dict | None = None,
                    branch: str | None = None, day: date | None = None, confirm: bool = False,
                    latest: date | None = None) -> None:
    """Update numbering config for a single doc type. ``branch_series`` and ``authority_range``
    replace the type's whole map; ``next_num`` sets the counter of the period ``day`` (default
    today) falls in, of the type's series or of ``branch``'s own series; a governed type
    (governed) never goes back to or below a number it already gave. ``confirm`` confirms
    the period ``day`` falls in, of that series in a restored company, and with ``latest`` every
    period after the one ``latest`` falls in (_confirmation).

    ``company`` must come from locked_company(), as for next_doc_ref()."""
    require_doc_type(doc_type)

    settings = dict(company.settings or {})
    sequences = dict(settings.get("sequences") or {})
    shared = sequences.get("list")
    # Saving the transfer row while transfers draw the shared counter gives them their own.
    split = doc_type == "transfer" and _row_counter(doc_type, settings) == "list"
    inherited = shared if split and not sequences.get(doc_type) else None
    seq = dict(sequences.get(doc_type) or inherited or {})
    if inherited is not None:
        # A split counter must not mint the same references as the shared one.
        seq["prefix"] = _PREFIX_BY_DOC_TYPE[doc_type]

    if prefix is not None:
        prefix = prefix.strip()
        if "{" in prefix or "}" in prefix:
            raise Refused("documents.err_numbering_prefix_braces")
        seq["prefix"] = prefix
    if pattern is not None:
        seq["pattern"] = _require_company_pattern(settings, pattern, "pattern")
    if branch_series is not None:
        seq["branch_series"] = _branch_series(settings, branch_series)
    writes, confirmation = {doc_type: seq}, {}
    if authority_range is not None:
        earlier, ranges = seq.pop("authority_range", None) or {}, _authority_ranges(doc_type, seq, authority_range)
        unranged = {**settings, "sequences": {**sequences, doc_type: seq}}
        # A range that is removed or starts at another number is a new range. It counts from its
        # own start, or goes on from the series' next number where the series is already inside it.
        for key in {*earlier, *ranges}:
            first = (ranges.get(key) or {}).get("from")
            if first == (earlier.get(key) or {}).get("from"):
                continue
            state = seq if key == doc_type else dict(sequences.get(key) or {})
            state.pop(_RANGE_NEXT, None)
            if first is not None:
                try:
                    number = _counter(unranged, doc_type, day, key.partition("@")[2] or None)[3]
                except CalendarError:
                    number = first
                if first <= number <= ranges[key]["to"] + 1:
                    state[_RANGE_NEXT] = number
            writes[key] = state
            if entry := (settings.get(CONFIRMED) or {}).get(key):
                confirmation[key] = {**entry, "range": None}
        seq["authority_range"] = ranges
    if next_num is not None and next_num < 1:
        raise Refused("documents.err_numbering_next_min", field="next")
    if next_num is not None or confirm:
        series, _on, period, number = _counter({**settings, "sequences": {**sequences, **writes}},
                                               doc_type, day, branch)
        if branch is not None and series.key == doc_type:
            raise Refused("documents.err_numbering_branch_unknown", branch=str(branch), field="branch")
        if next_num is not None:
            if governed(settings, doc_type) and next_num < number:
                raise Refused("documents.err_numbering_next_given", given=number - 1, next=number, field="next")
            writes[series.key] = _moved(series, period, next_num)
        if confirm:
            confirmation |= _confirmation(settings, series, period, None if latest is None else _period(
                series.pattern, _numbering_day(settings, series.pattern, latest)), writes.get(series.key, series.state))

    # The counter's next number must be one a record can be stored under. A calendar the
    # country pack names that Celerp cannot use is refused where a number is given, not here,
    # so the pattern can be saved before the pack is updated.
    try:
        _first_free({**settings, "sequences": {**sequences, **writes}}, doc_type, (), None, branch)
    except CalendarError:
        pass

    # Two counters with one format would give the same numbers, so the second is refused.
    target = _namespace(doc_type, seq)
    for kind in _PREFIX_BY_DOC_TYPE:
        counter = _row_counter(kind, settings)
        if counter and doc_type not in (kind, counter) and target == _namespace(counter, sequences.get(counter) or {}):
            raise Refused("documents.err_numbering_overlap", doc_type=kind)

    if split:
        writes["list"] = {**shared, "shares": [t for t in _shares(shared) if t != doc_type]}
    _store(company, writes, confirmation)
