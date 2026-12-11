# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1

"""The one boundary every journal line passes before it enters the ledger.

emit_event calls ``normalize_journal_entry`` then ``prepare_journal_entry`` for every acc.journal_entry.created,
whoever produced it: automatic postings, manual journals, imports, bank
reconciliation, repairs. Replay applies stored events directly and never comes
back through here, so history is never revalidated or rewritten.

The chart of accounts belongs to the accounting module. When its API starts it
registers a ``ChartAccess`` here (``register_chart``): reading account rows under
the company lock, listing the chart, adding an account, and judging a journal change
against the completed bank reconciliations. Core never touches its tables. Only the
bundled accounting module can register; with nothing registered,
or the module stopped, accounting is not running and only the role snapshot is
written.

Any module may post journal entries, and adds the accounts they post to through
``add_account``, which the registered chart checks as Settings does.
"""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Awaitable, Callable, NamedTuple

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from celerp.accounting_roles import (
    INCOME_ACCOUNT_FIELD,
    ROLE_LABELS,
    ROLE_TYPES,
    SCHEMA_KEY,
    STOCK_ROLES,
    AccountRole,
    Refused,
    catalog_refusal,
    is_role,
    refusal,
    unknown_role,
)
from celerp.models.company import Company
from celerp.services.account_roles import (
    PostingRoleError,
    role_map,
    roles_for_account,
    scope_codes,
    target_problems,
)
from celerp.services import peer_lines
from celerp.services.money import money_net, money_total

CHART_MODULE = "celerp-accounting"


@dataclass(frozen=True)
class ChartAccess:
    """The accounting module's chart, as core reads and extends it.

    lock_accounts(session, company_id, codes) -> {code: {"code", "account_type",
    "is_active", "has_children", "foreign_bank"}}, held as read by the company lock; list_accounts(session, company_id) ->
    the chart's rows, each with its id, code, name, account_type, parent_code,
    cash_flow_category, is_active, has_children and currency (a bank account's, else
    None); add_account(session, company_id, *, code, name, account_type, parent_code=None,
    cash_flow_category=None) -> the new account's id; guard_journal_change(session,
    company_id, entity_id, event_type, data) -> None, or ``ReconciledHistoryChanged``
    when the event would change what a bank reconciliation counts.
    """

    lock_accounts: Callable[..., Awaitable[dict[str, dict]]]
    list_accounts: Callable[..., Awaitable[list[dict]]]
    add_account: Callable[..., Awaitable[str]]
    guard_journal_change: Callable[..., Awaitable[None]]


class ReconciledHistoryChanged(HTTPException):
    """A journal change refused because it would change a bank reconciliation: an entry
    a reconciliation counts, or a day inside a completed one. Core callers catch it
    without importing accounting. The refusal carries its own code: 409 also answers
    other conflicts on the same routes."""

    CODE = "reconciled_history_changed"

    def __init__(self, refusal: dict):
        super().__init__(status_code=409, detail={"code": self.CODE, **refusal})


class UntrustedChartError(ValueError):
    """A chart offered by code that is not the bundled accounting module."""


class UnbalancedJournalEntry(Refused):
    """An automatic journal entry whose lines do not balance in the company currency."""
    status_code = 422
    fix: dict | None = None


class RestrictedFundMovement(UnbalancedJournalEntry):
    """A journal entry that moves money between funds other than through
    post_fund_movement, by an actor it was not granted to, or against its movement rules."""


class FundChoiceNeeded(UnbalancedJournalEntry):
    """An entry for a record that came from outside with a line no fund choice covers
    (peer_lines.check_outside_record). ``fix`` tells the reader what to choose: the
    document's fund and the numbers of the lines that have none of their own, each also
    named after the English message and, keyed, in ``also`` for a translated reading."""
    status_code = 409

    def __init__(self, record: str, source: dict, lines: list[int]):
        super().__init__("posting.fund.choice_needed", record=record, source=source)
        also = [catalog_refusal("posting.fund.line_without_choice", line=n) for n in lines]
        self.detail["message"] = " ".join([self.detail["message"], *(line["message"] for line in also)])
        if also:
            self.detail["also"] = also
        self.fix = {"kind": "funds", "document": True, "lines": lines}


_chart: ChartAccess | None = None


def register_chart(access: ChartAccess) -> None:
    """Accept ``access`` only when every one of its functions is code of the bundled,
    content-verified accounting module."""
    from celerp.modules.loader import first_party_owner

    global _chart
    for fn in (access.lock_accounts, access.list_accounts, access.add_account,
               access.guard_journal_change):
        code = getattr(fn, "__code__", None)
        if code is None or first_party_owner(Path(code.co_filename)) != CHART_MODULE:
            raise UntrustedChartError(
                "Only the bundled accounting module can provide the chart of accounts.")
    _chart = access


def chart_access() -> ChartAccess | None:
    """The registered chart, or None when the accounting module is not running."""
    from celerp.modules.loader import load_errors

    if _chart is None or CHART_MODULE in load_errors():
        return None
    return _chart


async def lock_accounts(session: AsyncSession, company_id, codes) -> dict[str, dict] | None:
    """The company's accounts among ``codes``, held as read until the transaction ends.

    Each value is {"code", "account_type", "is_active", "has_children", "foreign_bank"};
    a code the chart does not hold is absent. None when the accounting module is not running.
    """
    chart = chart_access()
    if chart is None:
        return None
    return await chart.lock_accounts(session, company_id, set(codes))


async def bank_currencies(session: AsyncSession, company_id) -> dict[str, str]:
    """{chart code: currency} of every bank account; empty when the accounting module is
    not running."""
    chart = chart_access()
    if chart is None:
        return {}
    return {a["code"]: a["currency"] for a in await chart.list_accounts(session, company_id) if a.get("currency")}


async def add_account(session: AsyncSession, company_id, code: str, name: str, account_type: str) -> None:
    """Add a top-level account to the company's chart, for any module to post to.

    The chart checks it as an account added in Settings: a blank or over-long code, a
    blank name, a type the reports cannot sign, or a code already in use is refused
    with an HTTPException carrying a keyed refusal. Refused too while the accounting
    module is not running, since there is no chart to add to. The caller commits.
    """
    chart = chart_access()
    if chart is None:
        raise HTTPException(status_code=409, detail=refusal(
            "chart.accounting_not_running",
            "Accounting is not running, so no account can be added to the chart of accounts."))
    await chart.add_account(session, company_id, code=code, name=name, account_type=account_type)




def _line_amounts(line: Mapping, *, swapped: bool = False) -> tuple:
    """What a journal line moves: its currency and rate, then its debit and credit in the books'
    currency and in its own (``swapped`` reads debit as credit, as a reversal writes it), each
    amount on its side (line_sides: a line kept as two legs moves what they move together)."""
    from celerp.services.money import AMOUNT_PREFIXES, SIDES, line_sides, to_decimal

    legs = line_sides(line)
    sides = SIDES[::-1] if swapped else SIDES
    rate = line.get("fx_rate")
    return ((line.get("fx_currency") or "").upper(), None if rate is None else to_decimal(rate),
            *(money_total(to_decimal(leg.get(prefix + side) or 0) for leg in legs)
              for prefix in AMOUNT_PREFIXES for side in sides))


async def posted_sources(session: AsyncSession, company_id, lines: list[Mapping]) -> dict[str, Mapping]:
    """The state of each posted or voided journal entry of these books that ``lines`` name in
    ``posted_from``, by entry id; an id that is no such entry here is absent."""
    from celerp.models.projections import Projection

    out: dict[str, Mapping] = {}
    for source_id in {line.get("posted_from") for line in lines} - {None}:
        row = await session.get(Projection, (company_id, source_id))
        state = (row.state or {}) if row is not None and row.entity_type == "journal_entry" else {}
        if state.get("status") in ("posted", "void"):
            out[source_id] = state
    return out


async def posted_copies(session: AsyncSession, company_id, entries: list[dict], base: str) -> list[bool]:
    """For each line, whether it carries a posted entry of these books as posted: the entry it
    names in ``posted_from`` holds a line moving the same amounts, in the books' currency and
    its own, either way round (posted_sources); or it is a part of that entry, as a split over
    funds writes one: every line naming the entry, together, moves each account they touch in
    each currency exactly as the entry did, one way round (*base* is the books' currency).
    A line naming an entry it neither copies nor conserves is no copy."""
    sources = await posted_sources(session, company_id, entries)
    posted = {source_id: {_line_amounts(line, swapped=swapped) for line in state.get("entries") or []
                          if isinstance(line, dict) for swapped in (False, True)}
              for source_id, state in sources.items()}
    parts = set()
    for source_id, state in sources.items():
        naming = [entry for entry in entries if entry.get("posted_from") == source_id]
        now = _moves(naming, base)
        accounts = {line.get("account") for line in naming}
        was = {key: net for key, net in _moves([line for line in state.get("entries") or []
                                                if isinstance(line, dict)], base).items() if key[0] in accounts}
        if any(now == {key: sign * net for key, net in was.items()} for sign in (1, -1)):
            parts.add(source_id)
    return [entry.get("posted_from") in parts or _line_amounts(entry) in posted.get(entry.get("posted_from"), ())
            for entry in entries]


async def normalize_journal_entry(session: AsyncSession, company_id, data: dict, *, restored: bool = False,
                                  books_currency: str | None = None) -> None:
    """Judge a new entry's lines and keep their amounts as they will be stored, in place.

    emit_event runs this before any other judge of the entry, which then reads what is
    persisted. Every line names an account and any foreign currency is one Celerp recognises;
    a person's entry has two lines at least, each a positive amount on one side (the same side
    in the books' currency and in its own), and balances in the books' currency (*books_currency*
    when an automatic posting names its books, else the company's). Takes no locks.
    """
    from celerp.services.currencies import require_currency_code
    from celerp.services import money
    from celerp.services.money import line_moves, money_value, round_money, to_decimal, to_stored_float

    entries = data.get("entries") or []
    # A line copying a posted entry of these books (``posted_from``) is one when that entry
    # holds a line moving the same amounts, in the books' currency and its own, either way
    # round: it keeps them as posted (the entry was kept at the books it was posted on, which
    # may have had a finer unit, and under the ceiling of its day: money.to_stored_float), and
    # one that moves nothing is kept as posted. So is a part of such an entry, as a split over
    # funds writes one, when the lines naming it together move what it moved (posted_copies).
    # A line that names an entry it neither copies nor conserves is judged as any other, and
    # refused when keeping it would round what it carries from that entry.
    company = await session.get(Company, company_id)
    settings = dict(company.settings or {}) if company is not None else {}
    base = (books_currency or money.books_currency(settings)).upper()
    copies = await posted_copies(session, company_id, entries, base)
    # A person's entry (typed, imported, an agent's or a peer's) has two lines at least. Code
    # writes the others: an automatic posting (it names its *books_currency*) may be one line of
    # a foreign amount too small for the books, or none when it records a move at no cost; a
    # restored entry or a copy of posted lines is what was posted.
    if len(entries) < 2 and not (books_currency or restored or (entries and all(copies))):
        raise HTTPException(status_code=422, detail=catalog_refusal("acct.err_je_two_lines"))
    if not entries:
        return
    for entry in entries:
        if not entry.get("account"):
            raise HTTPException(status_code=422, detail=refusal(
                "posting.destination.not_in_chart", _DESTINATION_PROBLEMS["not_in_chart"].format(code=""), code=""))
        require_currency_code(entry.get("fx_currency"))
    # A person's line means one thing: a positive amount on one side, the same side in the books'
    # currency and in any currency it was typed in (_judge_line_rate, _judge_line_amounts).
    # The amounts as given are judged, then each is kept at its currency's precision, so
    # what is stored is what was checked; the entry
    # balances in the books' currency both as given and as kept: a gap smaller than the books'
    # smallest unit is still a gap, and many of them add up. A judged line that keeps no amount
    # at all is refused, as it would post nothing.
    given = {"debit": Decimal(0), "credit": Decimal(0)}
    kept = {"debit": Decimal(0), "credit": Decimal(0)}
    # A restored line or a copy of a posted one is what was posted, each amount on its side
    # (money.line_sides, which keeps it as two legs when its net is no amount a float keeps);
    # a person's line is judged.
    held = [(leg, copy) for entry, copy in zip(entries, copies)
            for leg in ([entry] if not (restored or copy) else money.line_sides(entry))]
    entries[:] = [leg for leg, _ in held]
    for index, (entry, copy) in enumerate(held):
        judged = not (restored or copy)
        where = catalog_refusal("acct.field_line", n=index + 1)
        if judged:
            _judge_line_rate(entry, base, where)
        amounts = {(prefix, side): to_decimal(entry[prefix + side])
                   for prefix in money.AMOUNT_PREFIXES for side in kept if entry.get(prefix + side) is not None}
        if any(amount < 0 for amount in amounts.values()):
            raise HTTPException(status_code=422, detail=catalog_refusal("acct.err_je_negative"))
        moving = {side for (_, side), amount in amounts.items() if amount > 0}
        if judged and len(moving) > 1:
            raise HTTPException(status_code=422, detail=catalog_refusal("acct.err_je_both_sides"))
        # A person's amount (typed, imported, an agent's or a peer's) is money as given: one finer
        # than its currency's minor unit is refused by name (money_value) before the line is
        # judged, never rounded into another figure. An automatic posting's is kept at its
        # currency's precision.
        typed = judged and books_currency is None and not entry.get("posted_from")
        kept_amounts = {}
        for (prefix, side), amount in amounts.items():
            currency = (entry.get("fx_currency") or "").upper() if prefix else ""
            # A new amount is held to the ceiling as given, before it is rounded (to_stored_float).
            held_amount = amount if copy else to_decimal(to_stored_float(amount, amount))
            kept_amounts[prefix, side] = (amount if copy else money_value(held_amount, currency or base, zero_ok=True)
                                          if typed else round_money(held_amount, currency or base))
        if judged and moving:
            _judge_line_amounts(entry, amounts, moving.pop(), base, where)
        for (prefix, side), amount in amounts.items():
            currency = (entry.get("fx_currency") or "").upper() if prefix else ""
            rounded = kept_amounts[prefix, side]
            if rounded != amount and entry.get("posted_from"):
                raise HTTPException(status_code=422, detail=catalog_refusal(
                    "posting.split_not_conserved", account=entry["account"], currency=currency or base,
                    before=str(amount), after=str(rounded)))
            entry[prefix + side] = to_stored_float(rounded, amount, posted=copy)
            if not prefix:
                given[side] = money_total((given[side], amount))
                kept[side] = money_total((kept[side], rounded))  # what is stored: to_stored_float above refused what a float would not keep
        if judged and not line_moves(entry):
            raise HTTPException(status_code=422, detail=catalog_refusal("acct.err_je_no_amount"))
    for debits, credits in ((kept["debit"], kept["credit"]), (given["debit"], given["credit"])):
        if debits != credits:
            raise HTTPException(status_code=422, detail=catalog_refusal(
                "acct.err_je_unbalanced_credit" if debits > credits else "acct.err_je_unbalanced_debit",
                base=base, debits=debits, credits=credits, gap=abs(debits - credits)))


async def prepare_journal_entry(session: AsyncSession, company_id, data: dict, *, restored: bool = False,
                                keep_gifts: bool = False, actor_id=None, entity_id=None) -> None:
    """Check every line's account and write its immutable role snapshot in place.

    It reads the lines normalize_journal_entry kept; every line's account is in the chart. A line that names roles was chosen for them: its account must be the role's
    current target (then active and of a compatible type) or an account that has
    served the role before (then it only has to exist, as when a payment settles a
    receivable recognized before a remap). A line naming no roles is classified by
    every role whose target or scope holds its account; an explicit empty list stays
    deliberately unclassified. Before the company has posting roles at all (a company
    still being migrated), such a line is left without a snapshot, so readers classify
    it by the scopes the company's roles are given later. A *restored* copy of an entry
    (an unvoid) keeps each line's snapshot as the original recorded it, so a line that
    recorded none stays without one, never classified by today's roles. Every line is then
    classified gift or not by the company's rules (_stamp_named_gifts), unless the entry is a
    restored copy or its writer passes ``keep_gifts`` (a document's posting, or a copy of posted
    lines, whose answers these books gave). Then the fund rules (check_fund_rules), judged on the entry's content and on ``actor_id``, the user
    the event is emitted by, for the entry ``entity_id``.
    """
    entries = data.get("entries") or []
    if not entries:
        return
    company = await session.get(Company, company_id)
    settings = dict(company.settings or {}) if company is not None else {}
    current = role_map(settings)
    accounts = await lock_accounts(session, company_id, {e["account"] for e in entries})
    for entry in entries:
        code = entry["account"]
        if accounts is not None and code not in accounts:
            raise HTTPException(status_code=422, detail=refusal(
                "posting.destination.not_in_chart", _DESTINATION_PROBLEMS["not_in_chart"].format(code=code), code=code))
        roles = entry.get("account_roles")
        if roles is None:
            if SCHEMA_KEY in settings and not restored:
                entry["account_roles"] = roles_for_account(settings, code)
            continue
        for role in roles:
            if not is_role(role):
                raise HTTPException(status_code=422, detail=unknown_role(role))
            if current.get(role) == code:
                problems = target_problems([role], current, accounts)
                if problems:
                    raise PostingRoleError([problems[role]])
            elif code not in scope_codes(settings, role):
                label = ROLE_LABELS[AccountRole(role)].lower()
                raise HTTPException(
                    status_code=422,
                    detail=refusal(
                        "posting.account_never_had_role",
                        f"Account {code} has never been the {label} account.",
                        code=code, role=label),
                )
    if not (restored or keep_gifts):
        await _stamp_named_gifts(session, company_id, settings, entries)
    await check_fund_rules(session, company_id, data, entries, accounts,
                           restored=restored, actor_id=actor_id, entity_id=entity_id)


def _judge_line_rate(entry: dict, base: str, where: dict) -> None:
    """A person's line names the currency its rate converts from; the books' own currency
    *base* converts at 1, and any other rate is one ``checked_exchange_rate`` accepts, kept
    as it stores it. *where* names the line in each refusal."""
    from celerp.services.money import checked_exchange_rate, to_stored_float

    currency, rate = (entry.get("fx_currency") or "").upper(), entry.get("fx_rate")
    if rate is None:
        return
    if not currency:
        raise HTTPException(status_code=422, detail=catalog_refusal("acct.err_fx_rate_no_currency", line=where))
    try:
        rate = checked_exchange_rate(rate)
    except ValueError as exc:
        if currency == base:
            raise HTTPException(status_code=422, detail=catalog_refusal(
                "acct.err_fx_base_rate", line=where, currency=currency)) from exc
        raise HTTPException(status_code=422, detail=catalog_refusal("acct.err_fx_rate_invalid", line=where)) from exc
    if currency == base and rate != 1:
        raise HTTPException(status_code=422, detail=catalog_refusal(
            "acct.err_fx_base_rate", line=where, currency=currency))
    entry["fx_rate"] = float(rate)


def _judge_line_amounts(entry: dict, amounts: dict, side: str, base: str, where: dict) -> None:
    """The meaning of a person's line moving *side*, its *amounts* keyed (prefix, side).

    A line in the books' currency *base* (no currency named, or that one) may repeat its
    amounts as foreign ones: equal, they say nothing more and are dropped, so it is stored as
    every books-currency line is; any other figure would restate the line and is refused. A
    line in another currency carries a positive amount in it on the line's side, judged as it
    is kept (each amount at its currency's precision, the rate as ``_judge_line_rate`` kept it).
    Its books' side may be empty only when that amount at its rate shows as zero in the books'
    currency. A books' amount B beside a foreign amount F means one figure: with no rate, the
    rate stored is the one they imply; with a rate R, B must be F x R up to what rounding each
    figure allows (one unit of the books' currency, R units of the foreign one, and half the
    last place of the rate on F), else the line is refused."""
    from celerp.services.money import (EXCHANGE_RATE_DP, currency_dp, implied_rate, money_text,
                                       round_money, to_decimal, to_stored_float)

    currency = (entry.get("fx_currency") or "").upper()
    if currency in ("", base):
        foreign = [key for key in amounts if key[0]]
        if any(amounts[key] != amounts.get(("", key[1]), 0) for key in foreign):
            raise HTTPException(status_code=422, detail=catalog_refusal(
                "acct.err_fx_base_rate", line=where, currency=base))
        for key in foreign:
            del amounts[key]
        for field in ("fx_currency", "fx_rate", "fx_debit", "fx_credit"):
            entry.pop(field, None)
        return
    amount = round_money(amounts.get(("fx_", side), 0), currency)
    if not amount:
        raise HTTPException(status_code=422, detail=catalog_refusal(
            "acct.err_fx_no_amount", line=where, currency=currency))
    books = round_money(amounts.get(("", side), 0), base)
    if entry.get("fx_rate") is None:
        if not books:
            raise HTTPException(status_code=422, detail=catalog_refusal(
                "acct.err_fx_no_rate", line=where, currency=currency))
        try:
            entry["fx_rate"] = float(implied_rate(books, amount))
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=catalog_refusal(
                "acct.err_fx_rate_invalid", line=where)) from exc
        return
    rate = to_decimal(entry["fx_rate"])
    converted = amount * rate
    if not books:
        if round_money(converted, base):
            raise HTTPException(status_code=422, detail=catalog_refusal(
                "acct.err_fx_no_books_amount", line=where, currency=currency, base=base))
        return
    gap = abs(books - converted)
    if gap > (Decimal(10) ** -currency_dp(base) + rate * Decimal(10) ** -currency_dp(currency)
              + amount * Decimal(10) ** -EXCHANGE_RATE_DP / 2):
        raise HTTPException(status_code=422, detail=catalog_refusal(
            "acct.err_fx_books_disagree", line=where, books=money_text(books, base), base=base,
            amount=money_text(amount, currency), currency=currency, rate=rate,
            converted=money_text(converted, base), gap=money_text(gap, base)))


async def _stamp_named_gifts(session: AsyncSession, company_id, settings: dict, entries: list[dict]) -> None:
    """A gift taken straight into the books (a bank transfer posted by hand or imported): every line
    of a new entry is classified once, at posting, by the company's rules, whatever ``gift`` the
    caller wrote on it: a line naming a contact is a gift when its account is a gift income account
    then (the account a gift category or an item in one is credited to), and a line naming none is
    no gift, as auto_je classifies a document's revenue lines. A copy of a posted line carries its
    answer (copy_posted_lines, written with ``keep_gifts``), so later settings never reclassify it."""
    from celerp.models.projections import Projection
    from celerp.services.recognition import gift_categories

    for entry in entries:
        if not entry.get("contact"):
            entry.pop("gift", None)
    named = [e for e in entries if e.get("contact")]
    if not named:
        return
    gifts = gift_categories(settings)
    accounts = {code for key in gifts if (code := (settings.get("category_income_accounts") or {}).get(key))}
    if gifts:
        items = (await session.execute(select(Projection.state).where(
            Projection.company_id == company_id, Projection.entity_type == "item",
            Projection.state["category"].as_string().in_(sorted(gifts))))).scalars().all()
        accounts |= {code for item in items if (code := income_account_of(settings, item or {}))}
    for entry in named:
        entry["gift"] = entry["account"] in accounts


FUNDS_ENABLED = "funds_enabled"  # company setting: whether journal lines carry funds


def funds_enabled(settings: dict) -> bool:
    return bool(settings.get(FUNDS_ENABLED))


async def funds_by_id(session: AsyncSession, company_id, ids=None) -> dict[str, dict]:
    """The company's funds (their projected state), or those among ``ids``."""
    from celerp.models.projections import Projection

    query = select(Projection.entity_id, Projection.state).where(
        Projection.company_id == company_id, Projection.entity_type == "fund")
    if ids is not None:
        query = query.where(Projection.entity_id.in_(sorted(ids)))
    return {entity_id: state or {} for entity_id, state in await session.execute(query)}


async def hold_fund_ledger(session: AsyncSession, company_id, entity_id=None, actor_id=None) -> dict:
    """Lock the company, read its settings under that lock and, when it has funds turned
    on, hold its fund ledger once in this transaction (lock_fund_ledger): exclusively for
    the entry a movement grant is open for (``entity_id`` emitted by ``actor_id``), whose
    cap reads fund balances, shared for every other posting; return the settings. A
    posting calls it before it locks any other row."""
    from celerp.services.company_lock import lock_company

    await lock_company(session, company_id)
    return await held_fund_ledger(session, company_id, entity_id, actor_id)


async def held_fund_ledger(session: AsyncSession, company_id, entity_id=None, actor_id=None) -> dict:
    """hold_fund_ledger for a caller that already holds the company lock (the event engine)."""
    from celerp.services.company_lock import hold_fund_lock, noted

    settings = await session.scalar(select(Company.settings).where(Company.id == company_id)) or {}
    if funds_enabled(settings) and not any(c == str(company_id) for c, _ in noted(session, "funds")):
        await hold_fund_lock(session, company_id, shared=_open_grant(company_id, entity_id, actor_id) is None)
    return settings


FUND_MOVEMENT_TYPES = frozenset({"fund_transfer", "fund_release", "fund_reallocation", "fund_opening"})
YEAR_CLOSE = "year_close"
# Account types whose lines are what a fund holds or owes (rule 4's BS measure); income
# and expense lines are neither.
_BALANCE_SHEET_TYPES = frozenset({"asset", "liability", "equity"})


@dataclass
class _MovementGrant:
    """One movement's permission to post: the company, the entity post_fund_movement minted
    and the user acting. One mutable object, so every task copying the context shares it
    and the first entry that matches spends it for all of them."""
    company_id: str
    entity_id: str
    actor_id: str | None
    used: bool = False
    authority: tuple[str, dict] | None = None  # the actor's role and settings (hold_movement_actor)


_movement_grant: ContextVar[_MovementGrant | None] = ContextVar("fund_movement_grant", default=None)


def _actor_key(actor_id) -> str | None:
    return str(actor_id) if actor_id is not None else None


@asynccontextmanager
async def fund_movement_grant(company_id, entity_id, actor_id):
    """Let exactly one movement-shaped entry post: the entry ``entity_id`` of ``company_id``
    emitted by ``actor_id``. Only post_fund_movement enters it; nothing an entry carries can."""
    grant = _MovementGrant(str(company_id), str(entity_id), _actor_key(actor_id))
    token = _movement_grant.set(grant)
    try:
        yield
    finally:
        grant.used = True
        _movement_grant.reset(token)


def _open_grant(company_id, entity_id, actor_id) -> _MovementGrant | None:
    grant = _movement_grant.get()
    if grant is None or grant.used or (grant.company_id, grant.entity_id, grant.actor_id) != (
            str(company_id), str(entity_id), _actor_key(actor_id)):
        return None
    return grant


async def hold_movement_actor(session: AsyncSession, company_id, entity_id, actor_id) -> None:
    """When a movement grant is open for this entry, read the acting user's role under the
    company lock now, before the posting locks any other row, so the membership row keeps
    its place in the lock order. emit_event calls it right after held_fund_ledger."""
    from celerp.services.permissions import read_authority

    grant = _open_grant(company_id, entity_id, actor_id)
    if grant is not None and actor_id is not None:
        grant.authority = await read_authority(session, company_id, actor_id)


def fund_measures(entries: list[dict], accounts: dict[str, dict], net_assets: set[str]) -> tuple[dict, dict]:
    """Per fund (None for the unrestricted group): NA, the credits minus debits on the
    net-assets accounts, and BS, the debits minus credits on every other balance-sheet
    account, that is, the fund's net change in what it holds."""
    from celerp.services.money import to_decimal

    na: dict[str | None, Decimal] = {}
    bs: dict[str | None, Decimal] = {}
    for e in entries:
        fund_id = e.get("fund_id") or None
        amount = money_net(e.get("debit"), e.get("credit"))
        if e["account"] in net_assets:
            na[fund_id] = money_total((na.get(fund_id, Decimal(0)), to_decimal(amount).copy_negate()))
        elif (accounts.get(e["account"]) or {}).get("account_type") in _BALANCE_SHEET_TYPES:
            bs[fund_id] = money_total((bs.get(fund_id, Decimal(0)), amount))
    return na, bs


def _movement_shape(data: dict, entries: list[dict], accounts: dict[str, dict], settings: dict,
                    funds: dict[str, dict], restricted_na: set[str], retained: set[str]) -> str | None:
    """Which movement shape the entry has, judged on its content alone, or None:
    (a) a restricted net assets line; (b) a fund movement or year close type; (c) the net
    assets of two or more funds change; (d) value leaves a restricted fund and arrives in
    another. (a) and (b) are judged whenever the company has the restricted net assets
    account, even with funds turned off."""
    from celerp.services.money import round_money

    currency = str(settings.get("currency") or "USD")
    if role_map(settings).get(AccountRole.RESTRICTED_NET_ASSETS):
        if any(e["account"] in restricted_na for e in entries):
            return "a"
        if data.get("je_type") in FUND_MOVEMENT_TYPES or data.get("je_type") == YEAR_CLOSE:
            return "b"
    na, bs = fund_measures(entries, accounts, restricted_na | retained)
    if sum(1 for v in na.values() if round_money(v, currency)) >= 2:
        return "c"
    senders = [f for f, v in bs.items() if round_money(v, currency) < 0 and (funds.get(f or "") or {}).get("restricted")]
    if senders and any(round_money(v, currency) > 0 for f, v in bs.items() if f not in senders):
        return "d"
    return None


def _moving_fund(entries: list[dict], funds: dict[str, dict]) -> str:
    """The fund a movement refusal names: a restricted fund on the entry, else any fund,
    else the unrestricted group."""
    named = [funds[e["fund_id"]] for e in entries if e.get("fund_id") in funds]
    chosen = next((f for f in named if f.get("restricted")), named[0] if named else None)
    return chosen["name"] if chosen else unrestricted_label()


async def _authorize_movement(session: AsyncSession, company_id, data: dict, entries: list[dict],
                              funds: dict[str, dict], na: dict, *, actor_id, entity_id) -> None:
    """A movement-shaped entry posts only inside the grant for this entity and actor, from a
    user whose role, read under the company lock (hold_movement_actor), may manage accounting.
    A reallocation, and a reversal that takes money out of a restricted fund, also needs
    reallocate_restricted_funds; reversing a year close does not, as each fund's results
    return to that same fund. The actor is recorded on the entry as ``authorized_by``."""
    from celerp.services.permissions import missing_permission_refusal, role_has_permission

    fund = _moving_fund(entries, funds)
    grant = _open_grant(company_id, entity_id, actor_id)
    if grant is None:
        raise RestrictedFundMovement("posting.fund.movement_outside", fund=fund)
    grant.used = True
    if actor_id is None or grant.authority is None:
        raise RestrictedFundMovement("posting.fund.movement_needs_user", fund=fund)
    role, authority = grant.authority
    needed = ["manage_accounting"]
    if data.get("je_type") == "fund_reallocation" or (data.get("reverses") and data.get("je_type") != YEAR_CLOSE and any(
            v < 0 and _restricted(funds, f) for f, v in na.items())):
        needed.append("reallocate_restricted_funds")
    for permission in needed:
        if not role_has_permission(authority, role, permission):
            raise RestrictedFundMovement(
                "posting.fund.movement_permission", fund=fund,
                permission=missing_permission_refusal(permission)["params"]["label"])
    data["authorized_by"] = str(actor_id)


class FundChangeAction:
    """One Change fund action as it runs: every journal event emit_event writes in its session
    while it is open (``events``, entity id and event type), with each event's lines as they
    count toward the action (a void's reversed), and who acts. ``authorized_by`` is set once
    judge_fund_change needed the reallocation authority."""

    def __init__(self, company_id, actor_id):
        self.company_id = str(company_id)
        self.actor_id = actor_id
        self.events: list[tuple[str, str]] = []
        self.lines: list[dict] = []
        self.dates: list[str] = []
        self.voided: list[str] = []
        self.authorized_by: str | None = None
        self.holdings: dict[str, str] = {}

    def hold_as_one(self, codes) -> None:
        """Judge *codes* as one holding: an asset's cost account with its contra (accumulated
        depreciation), so a contra's credit counts against the cost it reduces, never alone."""
        codes = {c for c in codes if c}
        joined = {self.holdings.get(c, c) for c in codes}  # classes sharing a contra are one holding
        group = codes | {c for c, key in self.holdings.items() if key in joined}
        for code in group:
            self.holdings[code] = min(group)

    def record(self, entity_id: str, event_type: str, state: Mapping) -> None:
        """Count one journal event: a created entry's lines, a voided entry's reversed."""
        self.events.append((entity_id, event_type))
        void = event_type == "acc.journal_entry.voided"
        if void:
            self.voided.append(entity_id)
        for line in state.get("entries") or ():
            if isinstance(line, dict) and line.get("account"):
                self.lines.append({**line, "debit": line.get("credit") or 0, "credit": line.get("debit") or 0}
                                  if void else line)
        if state.get("ts"):
            self.dates.append(str(state["ts"])[:10])

    def moves(self) -> bool:
        """Whether the action changes any fund's amount on any account: a void and repost
        putting every amount back on the fund it was on moves nothing."""
        from celerp.services.money import to_decimal

        net: dict[tuple[str | None, str], Decimal] = {}
        for e in self.lines:
            key = (e.get("fund_id") or None, e["account"])
            net[key] = money_total((net.get(key, Decimal(0)), money_net(e.get("debit"), e.get("credit"))))
        return any(net.values())


def open_fund_change(session) -> FundChangeAction | None:
    """The fund change open in this session, if any."""
    return session.info.get(FundChangeAction.__name__)


@asynccontextmanager
async def fund_change_action(session, company_id, actor_id):
    """Run a Change fund action as one unit (db.one_unit: no step inside can commit part of
    it) that counts every journal event written in this session while open
    (FundChangeAction.record, called by emit_event) and, on leaving without an error, judges
    them once (judge_fund_change). The company's fund ledger is held exclusively from the
    start (lock_fund_ledger), as for every fund cap, so no posting lands between the action's
    entries and its judgement. The caller commits after."""
    from celerp.db import one_unit
    from celerp.services.company_lock import holds_fund_ledger, lock_fund_ledger

    if open_fund_change(session) is not None:
        raise RuntimeError("A fund change is already open in this session")
    if not holds_fund_ledger(session, company_id):
        await lock_fund_ledger(session, company_id, shared=False)
    action = FundChangeAction(company_id, actor_id)
    session.info[FundChangeAction.__name__] = action
    try:
        with one_unit(session):
            yield action
            await judge_fund_change(session, action)
    finally:
        session.info.pop(FundChangeAction.__name__, None)


async def judge_fund_change(session: AsyncSession, action: FundChangeAction) -> None:
    """The fund rule over everything a Change fund action voided or posted, judged once.

    Each fund's change in what it holds (rule 4's BS) is summed over the action's lines.
    Senders are the restricted funds it lowers, receivers the funds it raises. No sender:
    nothing more is needed. Otherwise: the actor, re-read under the lock, may manage
    accounting; a restricted receiver also needs reallocate_restricted_funds and the sender's
    purpose, the actor then recorded as ``authorized_by``; and each sender's holdings (assets
    less liabilities over every account it holds, not only those the action touches), and its
    balance on every asset account the action lowers for it, stay at zero or above at the
    latest date in the action and today; accounts the action holds as one (an asset's cost and its
    contra, FundChangeAction.hold_as_one) are judged on their net. A line backing a standing
    release never moves at all (check_backing_cancel refuses the void)."""
    from celerp.services.business_time import company_today
    from celerp.services.money import round_money, to_decimal
    from celerp.services.permissions import missing_permission_refusal, read_authority, role_has_permission

    company_id = action.company_id
    settings = await session.scalar(select(Company.settings).where(Company.id == company_id)) or {}
    currency = str(settings.get("currency") or "USD")
    lines = action.lines
    funds = await funds_by_id(session, company_id, {e["fund_id"] for e in lines if e.get("fund_id")})
    accounts = await lock_accounts(session, company_id, {e["account"] for e in lines}) or {}
    net_assets = set().union(*(scope_codes(settings, role) for role in (
        AccountRole.RESTRICTED_NET_ASSETS, AccountRole.RETAINED_EARNINGS)))
    _, bs = fund_measures(lines, accounts, net_assets)
    bs = {f: round_money(v, currency) for f, v in bs.items()}
    senders = sorted((f for f, v in bs.items() if v < 0 and _restricted(funds, f)), key=lambda f: f or "")
    if not senders:
        return
    receivers = [f for f, v in bs.items() if v > 0]

    role, authority = await read_authority(session, company_id, action.actor_id)
    sender = fund_name(funds, senders[0])
    if not role_has_permission(authority, role, "manage_accounting"):
        raise RestrictedFundMovement("posting.fund.movement_permission", fund=sender,
                                     permission=missing_permission_refusal("manage_accounting")["params"]["label"])
    for receiver in (f for f in receivers if _restricted(funds, f)):
        purposes = {str(funds[f].get("purpose") or "").strip() for f in (*senders, receiver)}
        if not role_has_permission(authority, role, "reallocate_restricted_funds") or len(purposes) != 1:
            raise RestrictedFundMovement("posting.fund.change_needs_reallocation", fund=sender,
                                         to=fund_name(funds, receiver))
        action.authorized_by = str(action.actor_id)

    delta: dict[tuple[str | None, str], Decimal] = {}
    for e in lines:
        key = (e.get("fund_id") or None, e["account"])
        delta[key] = money_total((delta.get(key, Decimal(0)), money_net(e.get("debit"), e.get("credit"))))
    held_types = {"asset", "liability"}
    for as_of in sorted({max(action.dates, default=""), (await company_today(session, company_id)).isoformat()} - {""}):
        held = await fund_account_balances(session, company_id, as_of=as_of)
        unread = {code for fund_id in senders for code in held.get(fund_id, {})} - accounts.keys()
        accounts.update(await lock_accounts(session, company_id, unread) or {})
        for fund_id in senders:
            balances = held.get(fund_id, {})
            given = -sum((v for (f, code), v in delta.items() if f == fund_id
                          and (accounts.get(code) or {}).get("account_type") in held_types), Decimal(0))
            holdings = sum((v for code, v in balances.items()
                            if (accounts.get(code) or {}).get("account_type") in held_types), Decimal(0))
            held_as: dict[str, tuple[Decimal, Decimal]] = {}
            for code in {code for (f, code) in delta if f == fund_id} | balances.keys():
                if (accounts.get(code) or {}).get("account_type") == "asset":
                    key = action.holdings.get(code, code)
                    balance, moved = held_as.get(key, (Decimal(0), Decimal(0)))
                    held_as[key] = (money_total((balance, balances.get(code, Decimal(0)))),
                                    money_total((moved, delta.get((fund_id, code), Decimal(0)))))
            checks = [(holdings, given)] + [(balance, -moved) for _, (balance, moved) in sorted(held_as.items())
                                            if moved < 0]
            for after, taken in checks:
                if round_money(after, currency) < 0:
                    raise RestrictedFundMovement(
                        "posting.fund.change_exceeds_balance", fund=fund_name(funds, fund_id),
                        available=str(round_money(after + taken, currency)), amount=str(round_money(taken, currency)),
                        currency=currency)


async def _standing_releases(session: AsyncSession, company_id) -> list[tuple[str, dict]]:
    """The releases from restriction still standing (posted, not a reversal, not reversed),
    with their states."""
    from celerp.models.projections import Projection
    from celerp.services.journal_reversals import standing_reversals

    rows = await session.execute(select(Projection.entity_id, Projection.state).where(
        Projection.company_id == company_id, Projection.entity_type == "journal_entry",
        Projection.state["je_type"].as_string() == "fund_release"))
    return [(str(eid), state or {}) for eid, state in rows
            if (state or {}).get("status") == "posted" and not (state or {}).get("reverses")
            and not await standing_reversals(session, company_id, str(eid))]


async def released_by_line(session: AsyncSession, company_id) -> dict[tuple[str, int], Decimal]:
    """What the releases still standing took from each line they name as backing, by
    (entry, line index)."""
    from celerp.services.money import to_decimal

    taken: dict[tuple[str, int], Decimal] = {}
    for _, state in await _standing_releases(session, company_id):
        for item in state.get("backing") or ():
            key = (str(item.get("je_id")), item.get("line_index"))
            taken[key] = taken.get(key, Decimal(0)) + to_decimal(item.get("amount") or 0)
    return taken


async def check_backing_cancel(session: AsyncSession, company_id, je_id: str) -> None:
    """The spending a standing release names as backing stays posted while the release
    stands: refuse a void or a reversal of ``je_id`` when a standing release names it,
    Change fund's void included (its repost regroups the lines, so the release could not
    follow its line to the copy). Every void and reversal passes here (events.engine.emit_event)."""
    for eid, state in await _standing_releases(session, company_id):
        if any(isinstance(item, dict) and item.get("je_id") == je_id for item in state.get("backing") or ()):
            raise RestrictedFundMovement("posting.fund.change_backing", release=str(state.get("memo") or eid))


def _restricted(funds: dict[str, dict], fund_id) -> bool:
    return bool((funds.get(fund_id or "") or {}).get("restricted"))


def fund_name(funds: dict[str, dict], fund_id) -> str:
    """The name a refusal shows for ``fund_id`` (``funds`` from funds_by_id)."""
    return funds[fund_id]["name"] if fund_id in funds else (fund_id or unrestricted_label())


def line_fund(funds: dict[str, dict], line: Mapping) -> str | None:
    """The fund a journal line counts in: the fund it names when that is a fund of this
    company (``funds`` from funds_by_id), else None, the unrestricted group."""
    return line.get("fund_id") if line.get("fund_id") in funds else None


def line_change(line: Mapping) -> Decimal:
    """A journal line's debit less its credit."""
    from celerp.services.money import to_decimal

    return money_net(line.get("debit"), line.get("credit"))


async def fund_day_changes(session: AsyncSession, company_id) -> dict[str, dict[tuple[str | None, str], Decimal]]:
    """Each day's posted change, debit less credit, per (fund, account), None for the
    unrestricted group (line_fund). It reads the journal as the ledger does
    (ledger_rows.journal_rows), so an entry voided out of a locked period still counts on its
    own day and its reversal on reversed_on."""
    from celerp.services.ledger_rows import journal_rows

    funds = await funds_by_id(session, company_id)
    days: dict[str, dict[tuple[str | None, str], Decimal]] = {}
    for _, state, day in await journal_rows(session, company_id):
        changes = days.setdefault(day, {})
        for line in state.get("entries") or ():
            if isinstance(line, dict) and line.get("account"):
                key = (line_fund(funds, line), line["account"])
                changes[key] = money_total((changes.get(key, Decimal(0)), line_change(line)))
    return days


async def fund_account_balances(session: AsyncSession, company_id, *, as_of: str | None = None,
                                ) -> dict[str | None, dict[str, Decimal]]:
    """Each fund's (None: the unrestricted group's) non-zero posted balance, debit less
    credit, by account, counting the entries dated on or before ``as_of`` when given."""
    sums: dict[tuple[str | None, str], Decimal] = {}
    for day, changes in (await fund_day_changes(session, company_id)).items():
        if not (as_of and day > as_of):
            for key, amount in changes.items():
                sums[key] = money_total((sums.get(key, Decimal(0)), amount))
    held: dict[str | None, dict[str, Decimal]] = {}
    for (fund, code), amount in sums.items():
        if amount:
            held.setdefault(fund, {})[code] = amount
    return held


async def fund_balance_range(session: AsyncSession, company_id, *, as_of: str,
                             ) -> dict[tuple[str | None, str], tuple[Decimal, Decimal]]:
    """Per (fund, account): the least and the greatest balance, debit less credit, it carries
    from ``as_of`` on (its balance that day, then after each later day), so what a fund gives
    on a date is what it still holds once every later entry has posted."""
    days = await fund_day_changes(session, company_id)
    running: dict[tuple[str | None, str], Decimal] = {}
    for day in sorted(d for d in days if d <= as_of):
        for key, amount in days[day].items():
            running[key] = running.get(key, Decimal(0)) + amount
    span = {key: (amount, amount) for key, amount in running.items()}
    for day in sorted(d for d in days if d > as_of):
        for key, amount in days[day].items():
            running[key] = balance = running.get(key, Decimal(0)) + amount
            low, high = span.get(key, (Decimal(0), Decimal(0)))
            span[key] = (min(low, balance), max(high, balance))
    return span


async def pooled_split(session: AsyncSession, company_id, account: str, amount: Decimal, currency: str, *,
                       as_of: str, allocation: list[tuple[str | None, Decimal]] | None = None,
                       credit: bool = False) -> list[tuple[str | None, Decimal]]:
    """Each fund's share (None: the unrestricted group's) of ``amount`` moved off the pooled
    ``account`` (rule B): pro rata to what each holds there on ``as_of``, none above what it
    holds, the unrestricted group taking any amount beyond what the funds hold together. An
    explicit ``allocation`` replaces the split: each share at most what its fund holds there,
    adding up to ``amount``. What a fund holds there is the least it holds from ``as_of`` on
    (fund_balance_range); on a ``credit`` account (a liability a debit moves off) it is the
    least it owes there. Funds off: the unrestricted group moves it all."""
    from celerp.services.money import allocate_pro_rata, round_money

    settings = await session.scalar(select(Company.settings).where(Company.id == company_id)) or {}
    if not funds_enabled(settings):
        if allocation:
            raise HTTPException(status_code=422, detail=catalog_refusal("fund.not_enabled"))
        return [(None, amount)]
    held = {fund: round_money(-high if credit else low, currency)
            for (fund, code), (low, high) in (await fund_balance_range(session, company_id, as_of=as_of)).items()
            if code == account}
    if allocation is not None:
        funds = await funds_by_id(session, company_id)
        for fund, share in allocation:
            if share > held.get(fund, Decimal(0)):
                raise HTTPException(status_code=422, detail=catalog_refusal(
                    "posting.fund.movement_exceeds_balance", fund=fund_name(funds, fund), code=account,
                    available=str(max(held.get(fund, Decimal(0)), Decimal(0))), amount=str(round_money(share, currency)),
                    currency=currency))
        allocated = round_money(sum((share for _, share in allocation), Decimal(0)), currency)
        if allocated != amount:
            raise HTTPException(status_code=422, detail=catalog_refusal(
                "fund.transfer_allocation_total", allocated=str(allocated), amount=str(amount), currency=currency))
        return [(fund, share) for fund, share in allocation if share]
    return _shares_within(held, amount, currency)


def _shares_within(held: Mapping[str | None, Decimal], amount: Decimal, currency: str,
                   ) -> list[tuple[str | None, Decimal]]:
    """``amount`` split over the funds of ``held`` pro rata to what each holds, none above what
    it holds, the unrestricted group (None) taking any amount beyond what they hold together."""
    from celerp.services.money import allocate_pro_rata

    holders = sorted((fund for fund, balance in held.items() if balance > 0), key=lambda f: f or "")
    covered = sum((held[fund] for fund in holders), Decimal(0))
    if covered >= amount:
        return [(fund, share) for fund, share in zip(holders, allocate_pro_rata(
            amount, [held[fund] for fund in holders], currency)) if share]
    shares = {fund: held[fund] for fund in holders}
    shares[None] = shares.get(None, Decimal(0)) + amount - covered
    return list(shares.items())


# The je id suffixes of a note applied to a document: its lines settle two records.
_NOTE_APPLIED = ("cnapply:", "dnapply:")


async def fund_open_amounts(session: AsyncSession, company_id, record_id: str, codes: set[str],
                            ) -> dict[str | None, tuple[Decimal, str, Decimal]]:
    """Each fund's open part (None: the unrestricted group's) of the balance ``record_id``
    holds on its control accounts ``codes``, with the posted entry that put the most of it
    there and what the record posted to the fund in all (its open part plus what settlements
    took off it, a settlement given back, whose lines name the settling entry in
    ``posted_from``, taking back what it took). Read from every posted automatic entry of the
    record and every note application naming it as the note: a note application's line
    settles the record its ``posted_from`` names (one written before funds were in use: its
    first line the document's, its second the note's). Every fund the record posted to is
    listed, one settled in full with nothing open."""
    from sqlalchemy import or_

    from celerp.models.projections import Projection
    from celerp.services.money import line_no, to_decimal

    prefix = f"je:auto:{record_id}:"
    rows = (await session.execute(select(Projection.entity_id, Projection.state).where(
        Projection.company_id == company_id, Projection.entity_type == "journal_entry",
        or_(Projection.entity_id.startswith(prefix, autoescape=True),
            *(Projection.entity_id.contains(f":{kind}{record_id}:", autoescape=True) for kind in _NOTE_APPLIED)),
    ))).all()
    moved: dict[str | None, dict[str, Decimal]] = {}
    follows: dict[str, set[str | None]] = {}
    for entity_id, state in rows:
        if (state or {}).get("status") != "posted":
            continue
        own = entity_id.startswith(prefix)
        applied = not own or entity_id[len(prefix):].startswith(_NOTE_APPLIED)
        for i, line in enumerate(state.get("entries") or []):
            if line.get("account") not in codes:
                continue
            source = line.get("posted_from")
            if applied and not (source.startswith(prefix) if source else line_no(line, i) == (0 if own else 1)):
                continue
            by_entry = moved.setdefault(line.get("fund_id") or None, {})
            by_entry[entity_id] = by_entry.get(entity_id, Decimal(0)) + to_decimal(line.get("debit") or 0) \
                - to_decimal(line.get("credit") or 0)
            follows.setdefault(entity_id, set()).add(source)
    sign = 1 if money_total(v for by_entry in moved.values() for v in by_entry.values()) >= 0 else -1
    settling = {entity_id for by_entry in moved.values() for entity_id, v in by_entry.items() if sign * v < 0}
    out = {}
    for fund, by_entry in moved.items():
        amount = sign * money_total(by_entry.values())
        posted = money_total(sign * v for entity_id, v in by_entry.items()
                             if sign * v > 0 and not follows[entity_id] <= settling)
        if amount > 0 or posted > 0:
            out[fund] = (amount, max(by_entry, key=lambda entity_id: (sign * by_entry[entity_id], entity_id)), posted)
    return out


async def fund_open_shares(session: AsyncSession, company_id, record_id: str, codes: set[str], entries: list[dict],
                           base: str, *, amount: Decimal, allocation: list[tuple[str | None, Decimal]] | None = None,
                           ) -> tuple[list[dict], dict | None]:
    """A settlement of ``amount`` (books currency, what its control line moves) of the balance
    ``record_id`` holds on ``codes``, written once per fund (attribution rule S): pro rata to
    each fund's posted figure as a running share (fund_open_amounts, money.booked_shares: at
    every running total of the settlements each fund stands where one settlement of that total
    leaves it, in whatever pieces it came), the unrestricted group taking any amount beyond
    what is open; or by an explicit ``allocation`` of weights by fund, the caller having
    checked they add up to the settlement, each fund's share at most its open part. Each line
    names in ``posted_from`` the entry that put its fund's balance there. Returns the lines and
    the split as recorded on the entry, or the lines unchanged and None with funds off."""
    from celerp.services.money import Booked, allocate_pro_rata, booked_shares, round_money, to_stored_float

    settings = await session.scalar(select(Company.settings).where(Company.id == company_id)) or {}
    if not funds_enabled(settings):
        if allocation:
            raise HTTPException(status_code=422, detail=catalog_refusal("fund.not_enabled"))
        return entries, None
    held = await fund_open_amounts(session, company_id, record_id, codes)
    if allocation:
        shares = [(fund, share) for (fund, _), share in zip(allocation, allocate_pro_rata(
            amount, [weight for _, weight in allocation], base)) if share]
        funds = await funds_by_id(session, company_id)
        for fund, share in shares:
            open_ = held[fund][0] if fund in held else Decimal(0)
            if share > open_:
                raise HTTPException(status_code=422, detail=catalog_refusal(
                    "posting.fund.allocation_exceeds_open", fund=fund_name(funds, fund),
                    open=str(round_money(open_, base)), amount=str(share), currency=base))
    else:
        funds = sorted(held, key=lambda f: f or "")
        within = min(amount, max(money_total(held[f][0] for f in funds), Decimal(0)))
        parts = [Booked(held[f][2], 1, money_net(held[f][2], held[f][0])) for f in funds]
        split = dict(zip(funds, booked_shares(parts, within, base))) if within > 0 else {}
        if amount > within:
            split[None] = money_total((split.get(None, 0), money_net(amount, within)))
        shares = [(fund, share) for fund, share in split.items() if share]
    lines = copy_fund_split(entries, shares, base, {fund: source for fund, (_, source, _) in held.items()})
    return lines, {"rule": "explicit" if allocation else "open_share",
                   "shares": {fund or peer_lines.UNRESTRICTED: to_stored_float(share) for fund, share in shares}}


async def note_fund_lines(session: AsyncSession, company_id, *, doc_id: str, doc_codes: set[str], note_id: str,
                          note_codes: set[str], doc_lines: list[dict], note_lines: list[dict], amount: Decimal,
                          doc_rate: Decimal, note_rate: Decimal, base: str, currency: str) -> list[dict]:
    """A note applied to a document (attribution rule SM): ``amount`` (the document's
    currency) settles only the funds both still hold open, each at most the smaller of the
    two open parts, split pro rata to them; more is refused naming the fund the document
    holds less of. The document's lines (``doc_lines``, its control line and any exchange
    difference) name the document's entry for each fund, the note's lines the note's. With
    funds off: the lines unchanged."""
    from celerp.services.money import round_money

    settings = await session.scalar(select(Company.settings).where(Company.id == company_id)) or {}
    if not funds_enabled(settings):
        return [*doc_lines, *note_lines]
    doc_open = await fund_open_amounts(session, company_id, doc_id, doc_codes)
    note_open = await fund_open_amounts(session, company_id, note_id, note_codes)
    in_doc = {fund: round_money(open_ / doc_rate, currency) for fund, (open_, _, _) in doc_open.items() if open_ > 0}
    in_note = {fund: round_money(open_ / note_rate, currency) for fund, (open_, _, _) in note_open.items()
               if open_ > 0}
    applicable = {fund: min(in_doc.get(fund, Decimal(0)), open_) for fund, open_ in in_note.items()}
    if amount > money_total(applicable.values()):
        short = sorted(in_note, key=lambda f: (in_doc.get(f, Decimal(0)) >= in_note[f], f or ""))
        fund = short[0] if short else None
        funds = await funds_by_id(session, company_id)
        raise HTTPException(status_code=422, detail=catalog_refusal(
            "posting.fund.note_exceeds_open", fund=fund_name(funds, fund),
            open=str(in_doc.get(fund, Decimal(0))), applicable=str(money_total(applicable.values())),
            currency=currency))
    shares = _shares_within(applicable, amount, currency)
    return [*copy_fund_split(doc_lines, shares, base, {fund: source for fund, (_, source, _) in doc_open.items()}),
            *copy_fund_split(note_lines, shares, base, {fund: source for fund, (_, source, _) in note_open.items()})]


def _fund_parts(amount: Decimal, weights: list, currency: str) -> list[Decimal]:
    """``amount`` split over ``weights`` (allocate_pro_rata), the parts summing to the exact
    amount: a figure finer than the currency's cents (EUR 100.004) leaves its sub-cent residue
    on the largest part, the earlier part first on a tie. One part is the whole amount as it
    stands, so a line carried by one fund keeps every amount it posted with."""
    from celerp.services.money import allocate_pro_rata

    if len(weights) == 1:
        return [amount]
    parts = allocate_pro_rata(amount, weights, currency)
    largest = max(range(len(parts)), key=lambda i: (abs(parts[i]), -i))
    parts[largest] = money_total((parts[largest], amount - money_total(parts)))
    return parts


def _moves(lines: list[dict], base: str) -> dict[tuple[str, str], Decimal]:
    """What ``lines`` move, net, per account and currency: the books' currency from debit and
    credit, a line's foreign currency from fx_debit and fx_credit."""
    from celerp.services.money import to_decimal

    moved: dict[tuple[str, str], Decimal] = {}
    for line in lines:
        for currency, dr, cr in ((base, "debit", "credit"), (line.get("fx_currency"), "fx_debit", "fx_credit")):
            net = money_net(line.get(dr), line.get(cr))
            if net:
                key = (line.get("account"), currency)
                moved[key] = money_total((moved.get(key, Decimal(0)), net))
    return {key: net for key, net in moved.items() if net}


def require_conserved(before: list[dict], after: list[dict], base: str) -> list[dict]:
    """``after`` (lines copied, split or carried again from ``before``) when it moves every
    account in every currency exactly as ``before`` did; otherwise refused naming the first
    account it would change, so nothing is written. The one conservation check of a rewrite,
    whatever divided the amounts."""
    was, now = _moves(before, base), _moves(after, base)
    changed = sorted({key for key in (*was, *now) if was.get(key, Decimal(0)) != now.get(key, Decimal(0))},
                     key=lambda key: (str(key[0]), str(key[1])))
    if changed:
        from celerp.accounting_roles import catalog_refusal

        account, currency = changed[0]
        raise HTTPException(status_code=422, detail=catalog_refusal(
            "posting.split_not_conserved", account=account, currency=currency,
            before=str(was.get(changed[0], Decimal(0))), after=str(now.get(changed[0], Decimal(0)))))
    return after


def split_lines_by_fund(entries: list[dict], shares: list[tuple[str | None, Decimal]], base: str) -> list[dict]:
    """``entries`` written once per fund, each line carrying that fund's part of its amounts
    in proportion to ``shares``, so every fund's lines balance as the whole entry did. Each part
    names the entry its line copies (``posted_from``), so the journal boundary keeps the parts as
    posted when together they move what that entry moved (posted_copies)."""
    from celerp.services.money import to_decimal, to_stored_float

    weights = [share for _, share in shares]
    parts: list[list[dict]] = [[] for _ in shares]
    for line in entries:
        split = {field: _fund_parts(to_decimal(line[field]), weights, currency)
                 for field, currency in (("debit", base), ("credit", base),
                                         ("fx_debit", line.get("fx_currency")), ("fx_credit", line.get("fx_currency")))
                 if line.get(field)}
        for i, (fund, _) in enumerate(shares):
            parts[i].append({**line, **{field: to_stored_float(amounts[i]) for field, amounts in split.items()},
                             **({"fund_id": fund} if fund else {})})
    return require_conserved(entries, [line for part in parts for line in part], base)


def posted_fund_shares(posted: list[dict], codes: set[str]) -> list[tuple[str | None, Decimal]]:
    """Each fund's part of what a posted entry moved on ``codes``, in the order its lines name them."""
    from celerp.services.money import to_decimal

    net: dict[str | None, Decimal] = {}
    for line in posted:
        if line.get("account") in codes:
            fund = line.get("fund_id") or None
            net[fund] = money_total((net.get(fund, Decimal(0)), money_net(line.get("debit"), line.get("credit"))))
    return [(fund, abs(amount)) for fund, amount in net.items() if amount]


def copy_fund_split(entries: list[dict], shares: list[tuple[str | None, Decimal]], base: str,
                    sources: Mapping[str | None, str] | str) -> list[dict]:
    """``entries`` split by ``shares`` (split_lines_by_fund), each line naming in
    ``posted_from`` the posted entry its fund's part follows: ``sources`` by fund, or one entry
    for all (attribution rules S, SM, P and V). No shares: the lines unchanged."""
    if not shares:
        return entries
    return [{**line, **({"posted_from": source} if (source := sources if isinstance(sources, str)
                                                    else sources.get(line.get("fund_id") or None)) else {})}
            for line in split_lines_by_fund(entries, shares, base)]


# How fund_legs gives a line its fund, besides a basis of document lines.
CONTROL = "control"  # the receivable or payable: each fund's balancing figure
HEADER = "header"    # the document's own fund (a line no document line stands behind)


class Funded(NamedTuple):
    """A line carried by the fund of what it takes back, not by the lines behind it (a credit
    note's revenue on the (account, fund) cell its invoice booked it on): ``fund``, None for
    no fund, and the document lines behind it (line number -> weight), named as its source."""
    fund: str | None
    lines: Mapping


def line_legs(leg: dict, weights: Mapping, base: str) -> list[dict]:
    """``leg``, one fund's part of an entry line, written once per document line behind it
    (``weights``: line n, numbered from 1 -> what that line has of the leg), each part naming
    its one line in ``source_lines``: so Change fund on one line moves what that line had and
    nothing of another's (document_relabel). A line with no weight has no part; where no line
    has one, nothing says how they share the leg and it names them all."""
    from celerp.services.money import LINE_AMOUNT_KEYS, to_decimal

    held = [(n, to_decimal(w)) for n, w in sorted(weights.items()) if to_decimal(w) > 0]
    if len(held) < 2:
        return [{**leg, "source_lines": [n for n, _ in held] or sorted(weights)}]
    parts = [{**part, "source_lines": [n]} for part, (n, _) in zip(
        split_lines_by_fund([leg], [(leg.get("fund_id") or None, w) for _, w in held], base), held)]
    return [part for part in parts if any(part.get(key) for key in LINE_AMOUNT_KEYS)] or parts[:1]


def fund_legs(entries: list[dict], bases: list, funds: Mapping[int, str | None], header_fund: str | None,
              base: str) -> list[dict]:
    """A document's entry with each line carried by the funds of the document lines behind it
    (attribution rule LG), in the order given.

    ``bases[i]`` says where ``entries[i]`` belongs: a mapping {document line n (1-based):
    weight} splits it over those lines' funds (``funds`` gives each line's fund, None for no
    fund) in proportion to the weights, each fund's part once per line (line_legs); ``HEADER`` gives
    it ``header_fund``; a ``Funded`` basis gives it that fund; ``CONTROL`` writes it once per
    fund as the figure that balances that fund's other legs, with that fund's lines as its
    source; None leaves it without a fund (a stock or cost line). So every fund balances on its own as the whole entry did."""
    from celerp.services.money import SIDE_PAIRS, to_decimal, to_stored_float

    legs: list[dict | None] = []
    control: dict | None = None
    for line, basis in zip(entries, bases):
        if basis == CONTROL:
            control = line
            legs.append(None)
        elif isinstance(basis, Funded):
            legs.append({**line, "source_lines": sorted(basis.lines), **({"fund_id": basis.fund} if basis.fund else {})})
        elif basis == HEADER:
            legs.append({**line, "source_lines": [], **({"fund_id": header_fund} if header_fund else {})})
        elif not basis:
            legs.append(line)
        else:
            groups: dict[str | None, tuple[Decimal, list[int]]] = {}
            for n, weight in sorted(basis.items()):
                total, lines = groups.get(funds.get(n), (Decimal(0), []))
                groups[funds.get(n)] = (total + max(to_decimal(weight), Decimal(0)), [*lines, n])
            shares = [(fund, weight if any(w for w, _ in groups.values()) else Decimal(1))
                      for fund, (weight, _) in groups.items()]
            for leg, (_, lines) in zip(split_lines_by_fund([line], shares, base), groups.values()):
                legs += line_legs(leg, {n: basis[n] for n in lines}, base)
    if control is None:
        return [leg for leg in legs if leg is not None]

    net: dict[str | None, Decimal] = {}
    sources: dict[str | None, set[int]] = {}
    for leg in legs:
        if leg is not None:
            fund = leg.get("fund_id")
            net[fund] = money_total((net.get(fund, Decimal(0)), money_net(leg.get("debit"), leg.get("credit"))))
            sources.setdefault(fund, set()).update(leg.get("source_lines") or [])
    owed = {fund: -amount for fund, amount in net.items() if amount}
    fx = {field: _fund_parts(to_decimal(control[field]), [abs(a) for a in owed.values()], control.get("fx_currency"))
          for field in SIDE_PAIRS[1] if control.get(field) and owed}
    # Written for several funds, each balancing figure still names the entry it carries, which
    # the journal boundary judges by what all its parts move (posted_copies).
    dropped = ("fx_debit", "fx_credit", "fund_id")
    split = [{**{k: v for k, v in control.items() if k not in dropped},
              "debit": to_stored_float(max(amount, Decimal(0))), "credit": to_stored_float(max(-amount, Decimal(0))),
              **{field: to_stored_float(abs(parts[i])) for field, parts in fx.items()},
              "source_lines": sorted(sources[fund]), **({"fund_id": fund} if fund else {})}
             for i, (fund, amount) in enumerate(owed.items())]
    at = legs.index(None)
    return require_conserved(entries, [leg for leg in legs[:at] + split + legs[at + 1:] if leg is not None], base)


def _movement_template(funds: dict[str, dict], fund_id) -> RestrictedFundMovement:
    return RestrictedFundMovement("posting.fund.movement_template", fund=fund_name(funds, fund_id))


async def _check_movement(session: AsyncSession, company_id, data: dict, entries: list[dict],
                          accounts: dict[str, dict], settings: dict, funds: dict[str, dict],
                          net_assets: set[str]) -> None:
    """The template and the cap a movement meets, once _authorize_movement let it post.

    Only a fund movement type or a year close moves money. A year close carries no
    balance-sheet line but net assets. Every other movement carries no income or expense
    line (receivables and payables only in an opening), and on each account it only
    moves the balance between funds (the funds' changes add up to zero). A transfer,
    release or reallocation has one fund giving net assets and one receiving them, the
    original orientation read reversed on a reversal: a transfer between two unrestricted
    funds, a release from a restricted fund to an unrestricted one, a reallocation between
    restricted funds of one purpose with a reason and a donor authorization. An opening
    assigns the unrestricted group's balances to funds (a reversal gives them back) and
    leaves no restricted fund's net assets negative. A fund never gives more of an account
    than it holds on it from the entry's date on (fund_balance_range), nor gives the
    opposite side of it. A release
    names the purpose spending it pays for (_release_backing)."""
    from celerp.services.money import round_money, to_decimal

    je_type = data.get("je_type")
    if je_type not in FUND_MOVEMENT_TYPES and je_type != YEAR_CLOSE:
        raise RestrictedFundMovement("posting.fund.movement_outside", fund=_moving_fund(entries, funds))
    currency = str(settings.get("currency") or "USD")
    reverses = bool(data.get("reverses"))
    moved = [e for e in entries if e["account"] not in net_assets]
    if je_type == YEAR_CLOSE:
        for e in moved:
            if (accounts.get(e["account"]) or {}).get("account_type") in _BALANCE_SHEET_TYPES:
                raise _movement_template(funds, e.get("fund_id"))
        return

    parties = set().union(*(scope_codes(settings, role) for role in (AccountRole.RECEIVABLE, AccountRole.PAYABLE)))
    delta: dict[str, dict[str | None, Decimal]] = {}
    for e in moved:
        if (accounts.get(e["account"]) or {}).get("account_type") not in _BALANCE_SHEET_TYPES:
            raise RestrictedFundMovement("posting.fund.movement_income_expense", code=e["account"])
        if e["account"] in parties and je_type != "fund_opening":
            raise _movement_template(funds, e.get("fund_id"))
        by_fund = delta.setdefault(e["account"], {})
        fund_id = e.get("fund_id") or None
        by_fund[fund_id] = money_total((by_fund.get(fund_id, Decimal(0)), money_net(e.get("debit"), e.get("credit"))))
    for code, by_fund in delta.items():
        by_fund = {f: v for f, v in by_fund.items() if round_money(v, currency)}
        delta[code] = by_fund
        if round_money(money_total(by_fund.values()), currency):
            raise _movement_template(funds, next(iter(by_fund), None))

    na, _ = fund_measures(entries, accounts, net_assets)
    na = {f: v for f, v in na.items() if round_money(v, currency)}
    if je_type == "fund_opening":
        for code, by_fund in delta.items():
            if not by_fund.get(None) or any(v * by_fund[None] > 0 for f, v in by_fund.items() if f is not None):
                raise _movement_template(funds, next(iter(by_fund), None))
        if not reverses:
            for fund_id, v in na.items():
                if v < 0 and _restricted(funds, fund_id):
                    raise RestrictedFundMovement("posting.fund.opening_restricted_negative", fund=fund_name(funds, fund_id))
        givers = {f for by_fund in delta.values() for f in by_fund if (f is not None) == reverses}
    else:
        senders = [f for f, v in na.items() if v < 0]
        receivers = [f for f, v in na.items() if v > 0]
        involved = {e.get("fund_id") or None for e in entries}
        if len(senders) != 1 or len(receivers) != 1 or involved != {senders[0], receivers[0]}:
            raise _movement_template(funds, (senders or receivers or [None])[0])
        source, target = (receivers[0], senders[0]) if reverses else (senders[0], receivers[0])
        if je_type == "fund_transfer":
            allowed = not _restricted(funds, source) and not _restricted(funds, target)
        elif je_type == "fund_release":
            allowed = _restricted(funds, source) and not _restricted(funds, target)
        else:
            allowed = _restricted(funds, source) and _restricted(funds, target) and (
                str(funds[source].get("purpose") or "").strip() == str(funds[target].get("purpose") or "").strip())
        if not allowed:
            raise _movement_template(funds, source)
        if je_type == "fund_reallocation" and not (
                str(data.get("reason") or "").strip() and (reverses or str(data.get("donor_authorization") or "").strip())):
            raise RestrictedFundMovement("posting.fund.reallocation_needs_authorization", fund=fund_name(funds, source))
        givers = {senders[0]}
        if je_type == "fund_release" and not reverses:
            await _release_backing(session, company_id, data, round_money(na[target], currency), funds,
                                   fund_name(funds, source), currency)

    span = await fund_balance_range(session, company_id, as_of=str(data.get("ts") or "")[:10] or "9999-12-31")
    for code, by_fund in sorted(delta.items()):
        for fund_id in sorted((f for f in by_fund if f in givers), key=lambda f: f or ""):
            change = by_fund[fund_id]
            low, high = span.get((fund_id, code), (Decimal(0), Decimal(0)))
            available = max(round_money(low if change < 0 else -high, currency), Decimal(0))
            if available < abs(change):
                raise RestrictedFundMovement(
                    "posting.fund.movement_exceeds_balance", fund=fund_name(funds, fund_id), code=code,
                    available=str(round_money(available, currency)), amount=str(round_money(abs(change), currency)),
                    currency=currency)


async def _release_backing(session: AsyncSession, company_id, data: dict, amount: Decimal,
                          funds: dict[str, dict], fund: str, currency: str) -> None:
    """A release of ``amount`` from ``fund`` names, in ``data["backing"]``, the purpose
    spending it pays for: posted lines on expense accounts, charged to no fund, adding up
    to the amount, each line released no further than its own amount less what the
    releases still standing (not reversed) already took from it. Spending a standing
    reversal undid backs nothing."""
    from celerp.models.projections import Projection
    from celerp.services.journal_reversals import standing_reversals
    from celerp.services.money import round_money, to_decimal

    backing = data.get("backing") or []
    missing = RestrictedFundMovement("posting.fund.release_backing_missing", fund=fund)
    if not isinstance(backing, list) or not backing:
        raise missing
    claims: dict[tuple[str, int], Decimal] = {}
    for item in backing:
        if not isinstance(item, dict) or not isinstance(item.get("line_index"), int):
            raise missing
        key = (str(item.get("je_id") or ""), item["line_index"])
        claims[key] = money_total((claims.get(key, Decimal(0)), to_decimal(item.get("amount") or 0)))
    if any(v <= 0 for v in claims.values()) or round_money(money_total(claims.values()) - amount, currency):
        raise missing

    rows = await session.execute(select(Projection.entity_id, Projection.state).where(
        Projection.company_id == company_id, Projection.entity_type == "journal_entry",
        Projection.entity_id.in_(sorted({je for je, _ in claims}))))
    states = {str(eid): state or {} for eid, state in rows}
    lines = {}
    for je_id, index in claims:
        entries = states.get(je_id, {}).get("entries") or []
        if (states.get(je_id, {}).get("status") != "posted" or not 0 <= index < len(entries)
                or await standing_reversals(session, company_id, je_id)):
            raise missing
        lines[(je_id, index)] = entries[index]
    accounts = await lock_accounts(session, company_id, {line.get("account") for line in lines.values()}) or {}
    for line in lines.values():
        if (accounts.get(line.get("account")) or {}).get("account_type") != "expense":
            raise missing
        if line.get("fund_id"):
            raise RestrictedFundMovement("posting.fund.release_backing_charged", fund=fund)

    taken = await released_by_line(session, company_id)
    for key, claim in claims.items():
        line = lines[key]
        spent = money_net(line.get("debit"), line.get("credit"))
        if round_money(claim + taken.get(key, Decimal(0)) - spent, currency) > 0:
            raise RestrictedFundMovement("posting.fund.release_backing_used", fund=fund, code=line.get("account"))


async def check_fund_void(session: AsyncSession, company_id, entity_id: str) -> None:
    """A movement between funds is undone by its reversal, never voided: refuse a void of a
    stored entry that has a movement shape (_movement_shape). Every void path passes here
    (events.engine.emit_event)."""
    from celerp.models.projections import Projection

    state = await session.scalar(select(Projection.state).where(
        Projection.company_id == company_id, Projection.entity_id == entity_id)) or {}
    entries = [e for e in (state.get("entries") or []) if isinstance(e, dict) and e.get("account")]
    settings = await session.scalar(select(Company.settings).where(Company.id == company_id)) or {}
    if not entries or not (funds_enabled(settings) or role_map(settings).get(AccountRole.RESTRICTED_NET_ASSETS)):
        return
    funds = await funds_by_id(session, company_id, {e["fund_id"] for e in entries if e.get("fund_id")})
    accounts = await lock_accounts(session, company_id, {e["account"] for e in entries}) or {}
    restricted_na = set(scope_codes(settings, AccountRole.RESTRICTED_NET_ASSETS))
    retained = set(scope_codes(settings, AccountRole.RETAINED_EARNINGS))
    if _movement_shape(state, entries, accounts, settings, funds, restricted_na, retained):
        raise HTTPException(status_code=422, detail=catalog_refusal(
            "posting.fund.movement_void", fund=_moving_fund(entries, funds)))


def stock_codes(settings: dict) -> set[str]:
    """The accounts of stock and its cost (STOCK_ROLES), which never carry a restricted fund."""
    return set().union(*(scope_codes(settings, role) for role in STOCK_ROLES))


def for_no_line(leg: Mapping, stock: set[str]) -> bool:
    """Whether ``leg`` of a document's entry stands behind no document line and not behind the
    document either, so no fund choice reaches it and it keeps the fund it was booked on: a
    line on a stock account (``stock``, stock_codes), or landed cost (it names the goods that
    took it, ``goods_lot`` or ``goods_lines``) booked for no line (it has no ``source_lines``;
    auto_je._as_booked). A line the document itself stands behind names an empty list."""
    return leg["account"] in stock or ("source_lines" not in leg and bool(leg.get("goods_lot") or leg.get("goods_lines")))


def _check_fund_lines(settings: dict, entries: list[dict], named: set[str], funds: dict[str, dict],
                      restricted_na: set[str], retained: set[str], *, new: bool) -> None:
    """Rules 1, 2, 3 and 7 of check_fund_rules, for a company with funds turned on."""
    from celerp.services.money import round_money, to_decimal

    for fund_id in sorted(named):
        fund = funds.get(fund_id)
        if fund is None:
            raise HTTPException(status_code=422, detail=catalog_refusal("posting.fund.unknown", fund=fund_id))
        if fund.get("archived") and new:
            raise HTTPException(status_code=422, detail=catalog_refusal("posting.fund.archived", fund=fund["name"]))

    currency = str(settings.get("currency") or "USD")
    net: dict[str | None, Decimal] = {}
    for e in entries:
        fund_id = e.get("fund_id") or None
        net[fund_id] = money_total((net.get(fund_id, Decimal(0)), money_net(e.get("debit"), e.get("credit"))))
    for fund_id, difference in sorted(net.items(), key=lambda kv: (kv[0] is None, kv[0] or "")):
        if round_money(difference, currency):
            raise UnbalancedJournalEntry(
                "posting.fund.unbalanced", fund=funds[fund_id]["name"] if fund_id else unrestricted_label(),
                difference=str(round_money(abs(difference), currency)), currency=currency)

    stock = stock_codes(settings)
    for e in entries:
        fund = funds.get(e.get("fund_id") or "")
        restricted = bool(fund and fund.get("restricted"))
        if e["account"] in restricted_na and not restricted:
            raise HTTPException(status_code=422, detail=catalog_refusal(
                "posting.fund.restricted_net_assets_needs_fund", code=e["account"]))
        if e["account"] in retained and restricted:
            raise HTTPException(status_code=422, detail=catalog_refusal(
                "posting.fund.retained_earnings_restricted", code=e["account"], fund=fund["name"]))
        if e["account"] in stock and restricted:
            raise HTTPException(status_code=422, detail=catalog_refusal(
                "posting.fund.stock_unrestricted", code=e["account"], fund=fund["name"]))


async def check_fund_rules(session: AsyncSession, company_id, data: dict, entries: list[dict],
                           accounts: dict[str, dict] | None, *, restored: bool = False,
                           actor_id=None, entity_id=None) -> None:
    """The fund rules every journal entry meets, whoever produced it.

    A company that has funds turned on holds its fund ledger (held_fund_ledger, under the company lock emit_event takes) and reads the setting, so a fund cap or turning funds off
    never interleaves with a posting. Then: (1) each fund named exists, and an archived
    one takes no new posting, though a reversal or a restored entry still lands; (2) each
    fund balances on its own, the lines without a fund counting as one; (3) a restricted
    net assets line carries a restricted fund and a retained earnings line never does;
    (7) a line on a stock or stock cost account (STOCK_ROLES) never carries a restricted
    fund; (4, 5, 6) a movement-shaped entry (_movement_shape), restored copies included,
    posts only as _authorize_movement allows and meets its type's template and cap
    (_check_movement). With funds off, a new line carrying a fund
    is refused, unless the entry came from outside (its ``origin``), whose lines are kept as
    sent (peer_lines), and only the movement shapes are judged. With funds on, an entry for a
    record or journal that came from outside, a reversal included, is judged first by rule R
    (peer_lines.check_outside_record): every line it posts is covered by a fund choice or
    copies a line the record posted."""
    named = {e["fund_id"] for e in entries if e.get("fund_id")}
    new = not (restored or data.get("reverses"))
    settings = await held_fund_ledger(session, company_id)
    if not funds_enabled(settings) and named and new and not data.get("origin"):
        raise HTTPException(status_code=422, detail=catalog_refusal("posting.fund.funds_off"))
    if not funds_enabled(settings) and not role_map(settings).get(AccountRole.RESTRICTED_NET_ASSETS):
        return
    funds = await funds_by_id(session, company_id, named) if named else {}
    restricted_na = set(scope_codes(settings, AccountRole.RESTRICTED_NET_ASSETS))
    retained = set(scope_codes(settings, AccountRole.RETAINED_EARNINGS))
    if funds_enabled(settings):
        if not restored:
            await peer_lines.check_outside_record(session, company_id, data, entries, settings)
        _check_fund_lines(settings, entries, named, funds, restricted_na, retained, new=new)

    if _movement_shape(data, entries, accounts or {}, settings, funds, restricted_na, retained):
        na, _ = fund_measures(entries, accounts or {}, restricted_na | retained)
        await _authorize_movement(session, company_id, data, entries, funds, na, actor_id=actor_id, entity_id=entity_id)
        await _check_movement(session, company_id, data, entries, accounts or {}, settings, funds, restricted_na | retained)


def unrestricted_label() -> str:
    """How the lines carrying no fund are named, in the reader's language."""
    from ui.i18n import t

    return t("posting.fund.unrestricted")


async def require_destinations(session: AsyncSession, company_id, codes, *,
                               foreign_amounts: bool = False) -> dict[str, dict] | None:
    """Refuse a new posting a user directed to any of ``codes`` unless each is an account
    in the chart, active, with nothing under it (a header only sums the accounts below it),
    and not a bank kept in another currency than the books' unless the form it was chosen on
    carries each line's amount in that currency and its rate (``foreign_amounts``): any
    other form posts books-currency amounts the bank could never read.

    The accounts stay as read until the transaction ends (the company lock), so switching one off or
    putting an account under it waits for the posting, and a posting that waited for such
    a change sees it and is refused. Returns the locked accounts, for the caller's own
    rule on their type; None when the accounting module is not running, so there is no
    chart to check against. Only a destination the user picks for a new posting is
    checked: reversing or settling what the books hold posts through the accounts it was
    recorded on, even if they are now inactive.
    """
    accounts = await lock_accounts(session, company_id, codes)
    if accounts is None:
        return None
    for code in sorted(set(codes)):
        problem = _destination_problem(accounts.get(code), foreign_amounts=foreign_amounts)
        if problem is not None:
            raise HTTPException(status_code=422, detail=destination_refusal(problem, code, accounts.get(code)))
    return accounts


def destination_refusal(problem: str, code: str, account: dict | None, /, **params) -> dict:
    """The refusal for ``problem`` (a key of _DESTINATION_PROBLEMS) on account ``code``;
    ``params`` add what the caller's page names (such as the role)."""
    if problem == "foreign_bank":
        params["currency"] = account["foreign_bank"]
    return refusal(f"posting.destination.{problem}",
                   _DESTINATION_PROBLEMS[problem].format(code=code, **params), code=code, **params)


_DESTINATION_PROBLEMS = {
    "not_in_chart": "Account {code} is not in the chart of accounts.",
    "inactive": "Account {code} is inactive. Choose an active account.",
    "header": "Account {code} is a header account. Choose one of the accounts under it.",
    "foreign_bank": "Account {code} is a bank account kept in {currency}, another currency than the books'. "
                    "Choose an account that is not a bank account kept in another currency.",
}

_INCOME_ACCOUNT_PROBLEMS = {
    "not_in_chart": "{item} is sold on account {code}, which is not in the chart of accounts.",
    "inactive": "{item} is sold on account {code}, which is inactive. Choose an active revenue account for it.",
    "header": "{item} is sold on account {code}, which is a header account. Choose one of the accounts under it.",
    "not_revenue": "{item} is sold on account {code}, which is not a revenue account. Choose a revenue account for it.",
}


def _destination_problem(account: dict | None, *, foreign_amounts: bool = False) -> str | None:
    """Why ``require_destinations`` refuses an account (a key of _DESTINATION_PROBLEMS),
    or None when a new posting may go to it."""
    if account is None:
        return "not_in_chart"
    if not account["is_active"]:
        return "inactive"
    if account["has_children"]:
        return "header"
    if account.get("foreign_bank") and not foreign_amounts:
        return "foreign_bank"
    return None


CATEGORY_INCOME_ACCOUNTS = "category_income_accounts"  # company setting {category key: account code}


def income_account_of(settings: dict, item: dict | None) -> str | None:
    """The account a sale of ``item`` (its state) is credited to: the item's own income
    account, else its category's, else None for the sales revenue account."""
    if not item:
        return None
    return item.get(INCOME_ACCOUNT_FIELD) or (settings.get(CATEGORY_INCOME_ACCOUNTS) or {}).get(
        str(item.get("category") or "")) or None


async def require_income_account(session: AsyncSession, company_id, code: str, *, item: str | None = None) -> None:
    """Refuse ``code`` as the account a sale is credited to: a destination
    ``require_destinations`` accepts whose type is revenue. Saving an item's or a
    category's income account checks it plainly; finalizing a sale checks it again
    for each line, naming the ``item`` that line sells, since the account may have
    changed since it was saved. Nothing is checked while the accounting module is off."""
    accounts = await lock_accounts(session, company_id, {code})
    if accounts is None:
        return
    account = accounts.get(code)
    problem = _destination_problem(account)
    if problem in (None, "foreign_bank") and account["account_type"] not in ROLE_TYPES[AccountRole.SALES_REVENUE]:
        problem = "not_revenue"
    if problem is None:
        return
    if item is not None and problem in _INCOME_ACCOUNT_PROBLEMS:
        detail = refusal(f"posting.income_account.{problem}",
                         _INCOME_ACCOUNT_PROBLEMS[problem].format(item=item, code=code), item=item, code=code)
    elif problem == "not_revenue":
        detail = refusal("posting.destination.not_revenue",
                         f"Account {code} is of type {account['account_type']}. Sales are credited to a revenue account.",
                         code=code, type=account["account_type"])
    else:
        detail = destination_refusal(problem, code, account)
    raise HTTPException(status_code=422, detail=detail)


async def require_line_destinations(session: AsyncSession, company_id, line_items) -> None:
    """Refuse a bill or purchase order whose lines name an account of their own that
    ``require_destinations`` would refuse: the bill posts each such line there."""
    await require_destinations(session, company_id, {
        li["account_code"] for li in line_items or [] if isinstance(li, dict) and li.get("account_code")})


async def require_settlement_account(session: AsyncSession, company_id, code: str) -> None:
    """Refuse a new payment or refund through ``code`` unless it can hold money: a
    destination ``require_destinations`` accepts that is an asset account, such as a bank
    or a clearing account.

    Only a new settlement is checked. Giving back money already recorded posts
    through the account it came in through, even if that account is now inactive.
    """
    accounts = await require_destinations(session, company_id, {code}, foreign_amounts=True)
    account_type = (accounts or {}).get(code, {}).get("account_type")
    if accounts is not None and account_type != "asset":
        raise HTTPException(status_code=422, detail=refusal(
            "posting.destination.not_money",
            f"Account {code} is of type {account_type}. Money is paid or refunded through an asset "
            "account, such as a bank or a clearing account.", code=code, type=account_type))
