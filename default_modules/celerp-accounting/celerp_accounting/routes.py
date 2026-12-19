# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: MIT

from __future__ import annotations

import hashlib
import logging
import re
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from celerp.db import get_session
from celerp.events.engine import (
    emit_event, keyed_event, refuse_other_request, request_fingerprint, write_period_lock,
)
from celerp.importers.results import BatchImportResult, record_refused, row_n, row_refusal
from celerp.services.currencies import CURRENCY_CODES
from celerp.services.ledger_sources import SOURCE_KEYS, linked_events, record_entry_ids, source_meta
from celerp.services.periods import first_fiscal_year_end, fiscal_year_start_month, last_fiscal_year_end
from celerp_accounting import import_service
from celerp_accounting.account_tree import account_tree_lines
from celerp_accounting.chart_rules import (
    change_account,
    checked_account_code,
    checked_account_name,
    checked_account_type,
    cash_accounts,
    checked_code_length,
    parent_problem,
    posting_targets,
    removal_problem,
    remove_account,
    trimmed_text,
)
from celerp_accounting.funds import post_fund_movement
from celerp_accounting.import_service import AccImportRecord, ImportFundChoices
from celerp_accounting.ledger_accounts import bank_currency_refusal, banks_on, require_money_account
from celerp_accounting.models import (Account, BankAccount, BankStatementLine, ReconciliationRule,
                                      ReconciliationSession, stored_text)
from celerp.models.projections import Projection
from celerp.accounting_roles import AccountRole, catalog_refusal, refusal
from celerp.services.account_roles import current_settings, line_roles, merge_survivors, resolve, resolve_many
from celerp.services.ledger_rows import REVERSAL_SUFFIX, journal_rows
from celerp.services.business_time import company_today
from celerp.services.ledger_display import readable_memo
from celerp.services.lot_origin import rerun_after_placing
from celerp.services import peer_accounts, peer_attention, peer_journals
from celerp.services.peer_lines import UNRESTRICTED, held_accounts, waits_for_funds
from celerp.services.attachments import (
    company_file_name, delete_stored_file, stored_file_type, storing, upload_body, upload_mime, uploaded_form,
)
from celerp.services import peer_access
from celerp.services.auth import AuthContext, get_auth_context, get_current_company_id, get_current_user
from celerp.services.peer_import import SourceRevision, peer_batch
from celerp.services.company_lock import lock_company, locked_company
from celerp.services.doc_balance import canonical_doc_type
from celerp.services.je_keys import je_void_data
from celerp.services.journal_accounts import (
    YEAR_CLOSE, fund_account_balances, funds_by_id, hold_fund_ledger, pooled_split, require_destinations, split_lines_by_fund,
)
from celerp.services.line_measures import line_label
from celerp.services.money import (
    books_currency, checked_exchange_rate, currency_dp, implied_rate, line_moves, money_net, money_number, money_text, money_total, money_value, require_line_amount, round_money, SIDES,
    split_to_base, to_base, to_decimal, to_stored_float,
)
from celerp.services.permissions import locked_authority, require_permission
from celerp.schemas.numbers import ExactAmount, FiniteFloat, PositiveFloat
from ui.i18n import t
from celerp.agent_markers import agent_excluded
from celerp.events.types import EventType

logger = logging.getLogger(__name__)

router = APIRouter(dependencies=[Depends(get_current_user)])

# Default chart of accounts seeded on company creation.
# The default chart's structure follows the Thai Accounting Standards (TAS) layout.
DEFAULT_CHART_OF_ACCOUNTS: list[dict] = [
    # --- Assets ---
    {"code": "1000", "name": "Assets", "account_type": "asset", "parent_code": None},
    {"code": "1100", "name": "Current Assets", "account_type": "asset", "parent_code": "1000"},
    {"code": "1110", "name": "Cash and Cash Equivalents", "account_type": "asset", "parent_code": "1100"},
    {"code": "1120", "name": "Accounts Receivable", "account_type": "asset", "parent_code": "1100"},
    {"code": "1130", "name": "Inventory", "account_type": "asset", "parent_code": "1100"},
    {"code": "1130-P", "name": "Inventory - Purchased", "account_type": "asset", "parent_code": "1130"},
    {"code": "1130-OB", "name": "Inventory - Opening Balance", "account_type": "asset", "parent_code": "1130"},
    {"code": "1130-FRT", "name": "Inventory - Freight Clearing", "account_type": "asset", "parent_code": "1130"},
    {"code": "1130-INS", "name": "Inventory - Insurance Clearing", "account_type": "asset", "parent_code": "1130"},
    {"code": "1130-DTY", "name": "Inventory - Import Duty Clearing", "account_type": "asset", "parent_code": "1130"},
    {"code": "1130-IVT", "name": "Inventory - Non-Recoverable Import VAT Clearing", "account_type": "asset", "parent_code": "1130"},
    {"code": "1130-WIP", "name": "Inventory - Work in Progress", "account_type": "asset", "parent_code": "1130"},
    {"code": "1140", "name": "Prepaid Expenses", "account_type": "asset", "parent_code": "1100"},
    {"code": "1150", "name": "VAT Receivable (Input VAT)", "account_type": "asset", "parent_code": "1100"},
    {"code": "1160", "name": "Asset Sale Clearing", "account_type": "asset", "parent_code": "1100"},
    {"code": "1170", "name": "Disputed Payments", "account_type": "asset", "parent_code": "1100"},
    {"code": "1200", "name": "Non-Current Assets", "account_type": "asset", "parent_code": "1000", "cash_flow_category": "investing"},
    {"code": "1210", "name": "Property, Plant and Equipment", "account_type": "asset", "parent_code": "1200"},
    {"code": "1220", "name": "Accumulated Depreciation", "account_type": "asset", "parent_code": "1200"},
    {"code": "1230", "name": "Intangible Assets", "account_type": "asset", "parent_code": "1200"},
    {"code": "1240", "name": "Assets Under Construction", "account_type": "asset", "parent_code": "1200"},
    # --- Liabilities ---
    {"code": "2000", "name": "Liabilities", "account_type": "liability", "parent_code": None},
    {"code": "2100", "name": "Current Liabilities", "account_type": "liability", "parent_code": "2000"},
    {"code": "2110", "name": "Accounts Payable", "account_type": "liability", "parent_code": "2100"},
    {"code": "2115", "name": "Consignor Payable", "account_type": "liability", "parent_code": "2100"},
    {"code": "2120", "name": "VAT Payable (Output VAT)", "account_type": "liability", "parent_code": "2100"},
    {"code": "2130", "name": "Withholding Tax Payable", "account_type": "liability", "parent_code": "2100"},
    {"code": "2140", "name": "Accrued Expenses", "account_type": "liability", "parent_code": "2100"},
    {"code": "2150", "name": "Social Security Payable", "account_type": "liability", "parent_code": "2100"},
    {"code": "2160", "name": "Deferred Revenue", "account_type": "liability", "parent_code": "2100"},
    {"code": "2200", "name": "Non-Current Liabilities", "account_type": "liability", "parent_code": "2000", "cash_flow_category": "financing"},
    {"code": "2210", "name": "Long-term Loans", "account_type": "liability", "parent_code": "2200"},
    # --- Equity ---
    {"code": "3000", "name": "Equity", "account_type": "equity", "parent_code": None, "cash_flow_category": "financing"},
    {"code": "3100", "name": "Registered Capital", "account_type": "equity", "parent_code": "3000"},
    {"code": "3200", "name": "Retained Earnings", "account_type": "equity", "parent_code": "3000"},
    {"code": "3300", "name": "Current Year Earnings", "account_type": "equity", "parent_code": "3000"},
    {"code": "3400", "name": "Revaluation Surplus", "account_type": "equity", "parent_code": "3000"},
    # --- Revenue ---
    {"code": "4000", "name": "Revenue", "account_type": "revenue", "parent_code": None},
    {"code": "4100", "name": "Sales Revenue", "account_type": "revenue", "parent_code": "4000"},
    {"code": "4200", "name": "Service Revenue", "account_type": "revenue", "parent_code": "4000"},
    {"code": "4300", "name": "Other Income", "account_type": "revenue", "parent_code": "4000"},
    {"code": "4400", "name": "Interest Income", "account_type": "revenue", "parent_code": "4000"},
    # --- COGS ---
    {"code": "5000", "name": "Cost of Goods Sold", "account_type": "cogs", "parent_code": None},
    {"code": "5100", "name": "Cost of Goods Sold", "account_type": "cogs", "parent_code": "5000"},
    {"code": "5200", "name": "Direct Labor", "account_type": "cogs", "parent_code": "5000"},
    {"code": "5300", "name": "Manufacturing Overhead", "account_type": "cogs", "parent_code": "5000"},
    # --- Expenses ---
    {"code": "6000", "name": "Operating Expenses", "account_type": "expense", "parent_code": None},
    {"code": "6100", "name": "Salaries and Wages", "account_type": "expense", "parent_code": "6000"},
    {"code": "6200", "name": "Rent", "account_type": "expense", "parent_code": "6000"},
    {"code": "6300", "name": "Utilities", "account_type": "expense", "parent_code": "6000"},
    {"code": "6400", "name": "Depreciation", "account_type": "expense", "parent_code": "6000"},
    {"code": "6410", "name": "Impairment of Assets", "account_type": "expense", "parent_code": "6000"},
    {"code": "6500", "name": "Professional Fees", "account_type": "expense", "parent_code": "6000"},
    {"code": "6600", "name": "Marketing and Advertising", "account_type": "expense", "parent_code": "6000"},
    {"code": "6700", "name": "Insurance", "account_type": "expense", "parent_code": "6000"},
    {"code": "6800", "name": "Office Supplies", "account_type": "expense", "parent_code": "6000"},
    {"code": "6900", "name": "Travel and Transportation", "account_type": "expense", "parent_code": "6000"},
    {"code": "6940", "name": "Online Payment Fees", "account_type": "expense", "parent_code": "6000"},
    {"code": "6945", "name": "Payment Dispute Losses", "account_type": "expense", "parent_code": "6000"},
    {"code": "6950", "name": "Miscellaneous Expenses", "account_type": "expense", "parent_code": "6000"},
    {"code": "6960", "name": "Foreign Exchange Difference", "account_type": "expense", "parent_code": "6000"},
    {"code": "6970", "name": "Inventory Shrinkage & Write-offs", "account_type": "expense", "parent_code": "6000"},
    {"code": "6980", "name": "Gain or Loss on Disposal of Assets", "account_type": "expense", "parent_code": "6000"},
]


# The sections of the cash flow statement, and the values an account may be
# classified as. This endpoint module is the authoritative side; the chart of
# accounts screen holds the same list and a test keeps the two in lockstep.
CASH_FLOW_CATEGORIES = ("operating", "investing", "financing")



class AccountCreate(BaseModel):
    code: str
    name: str
    account_type: str  # asset|liability|equity|revenue|expense|cogs
    parent_code: str | None = None
    cash_flow_category: str | None = None  # unset means "the parent account's section"


class AccountPatch(BaseModel):
    name: str | None = None
    account_type: str | None = None
    parent_code: str | None = None
    is_active: bool | None = None
    # None leaves the override alone; "" clears it back to the derived default.
    cash_flow_category: str | None = None


class AccBatchImportRequest(BaseModel):
    records: list[AccImportRecord] = Field(..., max_length=500)
    fund_choices: ImportFundChoices | None = None


class ChartImportRequest(BaseModel):
    """Rows of a chart of accounts file. Each row is checked on its own, so one
    malformed row is reported instead of refusing the whole file."""

    model_config = ConfigDict(extra="forbid")

    # Sized in the handler: parents resolve across the whole file, so a chart
    # is imported in one request rather than split into batches.
    records: list[Any]
    # Accepted only so a client can state it; the import never updates.
    upsert: bool = False


class ChartImportResult(BaseModel):
    created: int
    skipped: int
    errors: list[str | dict]
    skipped_codes: list[str]


def _seeded_account(company_id: uuid.UUID, entry: dict) -> Account:
    return Account(
        id=uuid.uuid4(),
        company_id=company_id,
        code=entry["code"],
        name=entry["name"],
        account_type=entry["account_type"],
        parent_code=entry["parent_code"],
        cash_flow_category=entry.get("cash_flow_category"),
    )


async def seed_chart_of_accounts(session: AsyncSession, company_id: uuid.UUID) -> None:
    """Seed the default chart of accounts for a new company. Idempotent."""
    from sqlalchemy import select as _select

    await lock_company(session, company_id)
    existing_codes = set(
        (await session.execute(
            _select(Account.code).where(Account.company_id == company_id)
        )).scalars().all()
    )
    for entry in DEFAULT_CHART_OF_ACCOUNTS:
        if entry["code"] in existing_codes:
            continue
        session.add(_seeded_account(company_id, entry))


_DEFAULT_BANK_CODE = "1111"


async def _seed_default_bank_account(session: AsyncSession, company_id: uuid.UUID) -> None:
    """Create a default bank account, kept in the company's base currency, so
    reconciliation is never empty. Idempotent. It follows the books' currency while
    nothing on it was posted in another (``default_bank_follows_books_hook``)."""
    from sqlalchemy import select as _select

    currency = await _base_currency(session, company_id)

    code = _DEFAULT_BANK_CODE
    existing = (await session.execute(
        _select(Account.id).where(Account.company_id == company_id, Account.code == code)
    )).scalar_one_or_none()
    if existing:
        return

    await import_service.create_chart_account(
        session, company_id, code=code, name="Default Bank Account (Checking)",
        account_type="asset", parent_code="1110",
    )

    bank = BankAccount(
        id=uuid.uuid4(),
        company_id=company_id,
        chart_account_code=code,
        bank_name="Default Bank Account",
        account_number="",
        bank_type="checking",
        currency=currency,
        opening_balance=0.0,
    )
    session.add(bank)


# Per role added after charts were first seeded, the seeded accounts whose presence,
# exactly as seeded, shows a chart is Celerp's own and can take that role's account.
_SEEDED_ANCHORS: dict[AccountRole, tuple[str, ...]] = {
    AccountRole.WORK_IN_PROGRESS: ("1130", "1130-P", "1130-OB"),
    AccountRole.CONSIGNOR_PAYABLE: ("2100", "2110"),
    AccountRole.ONLINE_PAYMENT_FEES: ("6000", "6950"),
    AccountRole.INTANGIBLE_ASSETS: ("1200", "1210"),
    AccountRole.ACCUMULATED_DEPRECIATION: ("1200", "1210"),
    AccountRole.DEPRECIATION_EXPENSE: ("6000", "6950"),
    AccountRole.ASSETS_UNDER_CONSTRUCTION: ("1200", "1210"),
    AccountRole.ASSET_DISPOSAL_CLEARING: ("1100", "1120"),
    AccountRole.DISPOSAL_GAIN: ("6000", "6950"),
    AccountRole.DISPOSAL_LOSS: ("6000", "6950"),
    AccountRole.IMPAIRMENT_LOSS: ("6000", "6400"),
    AccountRole.REVALUATION_SURPLUS: ("3000", "3200"),
    AccountRole.DEFERRED_REVENUE: ("2100", "2110"),
    AccountRole.DISPUTED_PAYMENTS: ("1100", "1120"),
    AccountRole.PAYMENT_DISPUTE_LOSSES: ("6000", "6950"),
}

# Roles whose seeded account every seeded chart has always held, so the account found
# there exactly as seeded is the one to map. Any other role's code already in the chart
# belongs to the company.
_ALWAYS_SEEDED = frozenset({AccountRole.INTANGIBLE_ASSETS, AccountRole.ACCUMULATED_DEPRECIATION,
                            AccountRole.DEPRECIATION_EXPENSE})


async def _add_seeded_accounts(session: AsyncSession, company_id: uuid.UUID) -> frozenset:
    """Add the seeded account of each role added after the chart was written, only where
    the chart is provably Celerp's own seeded one: the role's anchor accounts are present
    exactly as seeded and nothing holds the role's code yet, or the role's account is
    one every seeded chart has held and is still there exactly as seeded. Roles
    sharing one account add it once. A chart from a migration or a restored backup is
    never extended; its company chooses the account in Posting Accounts. An existing
    account is never changed. Returns the roles whose account was added or found as
    seeded, which the caller may then map to it."""
    from celerp.accounting_roles import ROLES_KEY, SEEDED_TARGETS, chart_from_elsewhere
    from sqlalchemy import select as _select

    company = await locked_company(session, company_id)
    settings = dict(company.settings or {}) if company is not None else {}
    if company is None or chart_from_elsewhere(settings):
        return frozenset()
    mapped = settings.get(ROLES_KEY) or {}
    wanted = {role: anchors for role, anchors in _SEEDED_ANCHORS.items() if not mapped.get(role.value)}
    if not wanted:
        return frozenset()
    chart = {e["code"]: e for e in DEFAULT_CHART_OF_ACCOUNTS}
    codes = {code for role, anchors in wanted.items() for code in (*anchors, SEEDED_TARGETS[role])}
    rows = {a.code: a for a in (await session.execute(_select(Account).where(
        Account.company_id == company_id, Account.code.in_(codes)))).scalars()}

    def as_seeded(code: str) -> bool:
        row, want = rows.get(code), chart[code]
        return row is not None and row.is_active and (row.account_type, row.parent_code) == (
            want["account_type"], want["parent_code"])

    added, fresh = set(), set()
    for role, anchors in wanted.items():
        code = SEEDED_TARGETS[role]
        if not all(as_seeded(a) for a in anchors):
            continue
        if code not in rows:
            session.add(_seeded_account(company_id, chart[code]))
            rows[code] = None
            fresh.add(code)
        elif code not in fresh and not (role in _ALWAYS_SEEDED and as_seeded(code)):
            continue
        added.add(role)
    if fresh:
        await session.flush()
    return frozenset(added)


async def seed_chart_of_accounts_hook(*, session: AsyncSession, company_id: uuid.UUID) -> None:
    """Lifecycle hook called via on_company_created slot. A new company's lots record
    their inventory account from the start, so it is marked as never needing the
    older-stock upgrade."""
    from celerp.accounting_roles import INVENTORY_ORIGIN_KEY, INVENTORY_ORIGIN_SCHEMA, UNGUESSED_ROLES
    from celerp.models.company import Company
    from celerp.services.account_roles import reconcile_company

    await seed_chart_of_accounts(session, company_id)
    await _seed_default_bank_account(session, company_id)
    await reconcile_company(session, company_id, UNGUESSED_ROLES)
    company = await session.get(Company, company_id)
    company.settings = {**(company.settings or {}), INVENTORY_ORIGIN_KEY: INVENTORY_ORIGIN_SCHEMA}


async def default_bank_follows_books_hook(*, session: AsyncSession, company_id: uuid.UUID) -> None:
    """The on_books_currency_set slot, which runs under the company lock: the default bank
    account, seeded before the company chose its currency, is kept in the books' currency
    whenever ``set_bank_currency`` allows it. Every entry on it is then a books-currency
    amount, so it moves with them and nothing is revalued."""
    bank = (await session.execute(select(BankAccount).where(
        BankAccount.company_id == company_id, BankAccount.chart_account_code == _DEFAULT_BANK_CODE,
    ).with_for_update(key_share=True).execution_options(populate_existing=True))).scalar_one_or_none()
    if bank is None:
        return
    await set_bank_currency(session, company_id, bank, await _base_currency(session, company_id))


async def backfill_chart_of_accounts_hook(*, session: AsyncSession) -> None:
    """Lifecycle hook called via on_modules_ready slot.

    Seeds the chart of accounts for every company, active or deactivated, that has none
    yet. This handles the case where accounting is enabled after the company was already
    created (e.g. first-run with no modules, then preset applied), and a deactivated
    company then works when it is reactivated. A chart seeded by an older release gets
    the accounts seeded since, where it is provably Celerp's own (_add_seeded_accounts).
    Then every company's posting accounts are reconciled with its chart, a company left
    without an account its workflows need gets one notice pointing at the fix, and its
    stock recording no inventory account is placed (lot_origin.place_company_stock, the
    same entry every writer bringing such stock in while Celerp runs uses): as opening
    stock when Accounting is being turned on now, otherwise by the upgrade of older
    books, and on every later start once a posting account or period lock holding it
    back is fixed. A company that fails keeps none of that work, is logged, and is
    retried on the next start. A company
    staged for a migration is left alone: its chart and posting accounts come from the
    imported books when the migration is finalized.

    Every company is backfilled in one transaction, so it first takes the lock of every
    company it backfills, in lock_company's order; every later take is a retake.
    """
    from celerp.accounting_roles import UNGUESSED_ROLES
    from celerp.models.company import Company
    from celerp.services import migrations
    from celerp.services.company_lock import lock_company
    from celerp.services.lot_origin import place_company_stock
    from sqlalchemy import select as _select

    unseeded = set((await session.execute(
        _select(Company.id).where(~_select(Account.id).where(Account.company_id == Company.id).exists())
    )).scalars().all())
    companies = [company_id
                 for company_id in (await session.execute(_select(Company.id).order_by(Company.id))).scalars()
                 if not await migrations.is_company_migration_staged(session, company_id)]
    await lock_company(session, *companies)
    for company_id in companies:
        if company_id in unseeded:
            await seed_chart_of_accounts(session, company_id)
            await _seed_default_bank_account(session, company_id)
            claim = UNGUESSED_ROLES
        else:
            claim = await _add_seeded_accounts(session, company_id)
        await place_company_stock(session, company_id, claim=claim, opening=company_id in unseeded)


def _account_to_dict(acc: Account) -> dict:
    return {
        "id": str(acc.id),
        "code": acc.code,
        "name": acc.name,
        "account_type": acc.account_type,
        "parent_code": acc.parent_code,
        "is_active": acc.is_active,
        "cash_flow_category": acc.cash_flow_category,
        "code_generated": acc.code_generated,
    }


def _enum_labels(domain: str, values) -> str:
    """The choices a refusal offers, in the words the reader picks them by."""
    return ", ".join(t(f"enum.{domain}.{v}") for v in values)


def _checked_cash_flow_category(value: str | None) -> str | None:
    """The stored override, or None for "derive it". An empty value clears the
    override; anything else must name a section the statement actually has."""
    if not value:
        return None
    if value not in CASH_FLOW_CATEGORIES:
        raise HTTPException(
            status_code=422,
            detail=t("acct.err_cash_flow", categories=_enum_labels("cash_flow", CASH_FLOW_CATEGORIES)),
        )
    return value


_CHART_IMPORT_MAX = 2000  # accounts in one chart file


def _checked_parent_code(value: Any) -> str | None:
    """The parent account code, trimmed; missing or blank means no parent."""
    if value is None:
        return None
    return checked_code_length(trimmed_text(value, "parent_code"), "parent_code") or None




_ACTIVE_WORDS = {"true": True, "1": True, "yes": True, "false": False, "0": False, "no": False}


def _parsed_is_active(value: Any) -> bool:
    """A row's is_active. Missing or blank means active, as for a new account;
    anything that is not clearly yes or no is refused instead of guessed."""
    if value is None or isinstance(value, bool):
        return value is not False
    if isinstance(value, int) and value in (0, 1):
        return value == 1
    if isinstance(value, str):
        word = value.strip().lower()
        if not word:
            return True
        if word in _ACTIVE_WORDS:
            return _ACTIVE_WORDS[word]
    raise HTTPException(
        status_code=422, detail=t("acct.err_active_value"),
    )


@dataclass
class ChartImportPlan:
    """What a chart import will do: accounts to add, codes kept, rows refused."""

    to_create: list[dict]
    skipped_codes: list[str]
    errors: list[str | dict]


def plan_chart_import(records: list[Any], existing: dict[str, dict], targets: dict[str, list[str]]) -> ChartImportPlan:
    """Decide every row of a chart import against the chart it will produce.

    ``existing`` maps each code already in the chart to its row (parent_code,
    account_type, is_active); ``targets`` is posting_targets() of the company's
    settings, the accounts nothing can sit under. A row
    whose code is already there is kept as it is and listed once, whatever else
    the row says. A new row is added only if its fields are valid and its parent
    is in the chart or is another row being added, so the order of rows in the
    file never matters. A parent that is nowhere, or that could not be added
    itself, makes the row invalid, and so does a parent that is inactive or of a
    type the row cannot sit under, and a chain of parents that runs into a loop.
    """
    row_errors: dict[int, str | dict] = {}
    skipped_codes: list[str] = []
    valid: dict[int, dict] = {}

    for i, rec in enumerate(records):
        if not isinstance(rec, dict):
            row_errors[i] = record_refused(row_n(i), "not_a_chart_row")
            continue
        raw_code = rec.get("code")
        shown = raw_code.strip() if isinstance(raw_code, str) else None
        try:
            code = checked_account_code(raw_code)
        except HTTPException as exc:
            row_errors[i] = row_refusal(row_n(i, shown), exc)
            continue
        if code in existing:
            skipped_codes.append(code)
            continue
        try:
            valid[i] = {
                "code": code,
                "name": checked_account_name(rec.get("name")),
                "account_type": checked_account_type(rec.get("account_type")),
                "parent_code": _checked_parent_code(rec.get("parent_code")),
                "is_active": _parsed_is_active(rec.get("is_active")),
            }
        except HTTPException as exc:
            row_errors[i] = row_refusal(row_n(i, code), exc)

    in_file: dict[str, list[int]] = {}
    for i, rec in enumerate(records):
        if isinstance(rec, dict) and isinstance(rec.get("code"), str) and rec["code"].strip():
            in_file.setdefault(rec["code"].strip(), []).append(i)
    for code, rows in in_file.items():
        # Two new rows with one code would leave the file to decide which one wins.
        if len(rows) > 1 and code not in existing:
            for i in rows:
                valid.pop(i, None)
                row_errors.setdefault(i, record_refused(row_n(i, code), "code_repeated"))

    # Drop rows whose parent cannot exist, then rows caught in a loop of parents,
    # until every remaining row hangs off the chart it will produce.
    while True:
        adding = {row["code"]: i for i, row in valid.items()}
        bad: dict[int, str | dict] = {}
        for i, row in valid.items():
            parent = row["parent_code"]
            if parent is None:
                continue
            if parent in existing or parent in adding:
                problem = parent_problem(
                    row["account_type"], existing.get(parent) or valid[adding[parent]], parent, targets,
                )
                if problem:
                    bad[i] = row_refusal(row_n(i, row["code"]), problem)
                continue
            if parent in in_file:
                bad[i] = record_refused(row_n(i, row["code"]), "parent_not_added", parent=parent)
            else:
                bad[i] = record_refused(row_n(i, row["code"]), "parent_missing", parent=parent)
        if not bad:
            parents = {
                **{code: acc["parent_code"] for code, acc in existing.items()},
                **{row["code"]: row["parent_code"] for row in valid.values()},
            }
            for i, row in valid.items():
                chain = [row["code"]]
                seen = {row["code"]}
                node = row["parent_code"]
                while node is not None and node not in seen:
                    chain.append(node)
                    seen.add(node)
                    node = parents.get(node)
                if node is not None:
                    bad[i] = record_refused(row_n(i, row["code"]), "parent_loop", chain=" > ".join([*chain, node]))
        if not bad:
            break
        for i, message in bad.items():
            del valid[i]
            row_errors[i] = message

    return ChartImportPlan(
        to_create=[valid[i] for i in sorted(valid)],
        skipped_codes=list(dict.fromkeys(skipped_codes)),
        errors=[row_errors[i] for i in sorted(row_errors)],
    )


@router.get("/chart", openapi_extra={"x-celerp-agent": True}, summary="List the chart of accounts with each account's code, name and type.")
async def get_chart(
    company_id: uuid.UUID = Depends(get_current_company_id),
    session: AsyncSession = Depends(get_session),
    _: None = require_permission("view_financial_reports"),
) -> dict:
    """Return all accounts sorted by code."""
    rows = (
        await session.execute(
            select(Account).where(Account.company_id == company_id).order_by(Account.code)
        )
    ).scalars().all()
    items = [_account_to_dict(a) for a in rows]
    return {"items": items, "total": len(items)}


@router.post("/chart/seed", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/accounting"}, summary="Set up the default chart of accounts for the company.")
async def seed_chart_endpoint(
    company_id: uuid.UUID = Depends(get_current_company_id), _: None = require_permission("manage_accounting"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Seed the default chart of accounts for this company. Only adds missing accounts,
    each as one added by hand is; a default account whose parent cannot take it now
    (inactive, or posted to by a role) is left out and listed."""
    await lock_company(session, company_id)
    existing_codes = set(
        (await session.execute(
            select(Account.code).where(Account.company_id == company_id)
        )).scalars().all()
    )
    added = 0
    not_added: list[str] = []

    async def seeded(code: str, create) -> bool:
        """Run ``create``; an account the chart refuses now is listed instead."""
        try:
            await create
        except HTTPException as exc:
            if exc.status_code != 422:
                raise
            not_added.append(code)
            return False
        return True

    for entry in DEFAULT_CHART_OF_ACCOUNTS:
        if entry["code"] not in existing_codes:
            added += await seeded(entry["code"], import_service.create_chart_account(
                session, company_id, code=entry["code"], name=entry["name"], account_type=entry["account_type"],
                parent_code=entry["parent_code"], cash_flow_category=entry.get("cash_flow_category")))
    # Ensure at least one bank account exists (backfill for existing companies)
    existing_bank = (
        await session.execute(
            select(BankAccount.id).where(BankAccount.company_id == company_id).limit(1)
        )
    ).scalar_one_or_none()
    if not existing_bank:
        await seeded(_DEFAULT_BANK_CODE, _seed_default_bank_account(session, company_id))

    await session.commit()
    return {"added": added, "already_existed": len(existing_codes), "not_added": not_added}


@router.post("/accounts", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/accounting"}, summary="Add a new account to the chart of accounts.")
async def create_account(
    payload: AccountCreate,
    company_id: uuid.UUID = Depends(get_current_company_id), _: None = require_permission("manage_accounting"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    acc = await import_service.create_chart_account(
        session, company_id,
        code=checked_account_code(payload.code),
        name=checked_account_name(payload.name),
        account_type=checked_account_type(payload.account_type),
        parent_code=_checked_parent_code(payload.parent_code),
        cash_flow_category=_checked_cash_flow_category(payload.cash_flow_category),
    )
    await session.commit()
    return _account_to_dict(acc)


@router.patch("/accounts/{code}", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/accounting"}, summary="Change an account's name, type or parent, or archive it.")
async def patch_account(
    code: str,
    payload: AccountPatch,
    company_id: uuid.UUID = Depends(get_current_company_id), _: None = require_permission("manage_accounting"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    acc = await change_account(
        session, company_id, code,
        name=None if payload.name is None else checked_account_name(payload.name),
        account_type=None if payload.account_type is None else checked_account_type(payload.account_type),
        parent_code=... if payload.parent_code is None else _checked_parent_code(payload.parent_code),
        is_active=payload.is_active,
        cash_flow_category=(
            ... if payload.cash_flow_category is None
            else _checked_cash_flow_category(payload.cash_flow_category)
        ),
    )
    await session.commit()
    return _account_to_dict(acc)


async def _planned_chart_import(
    request: Request, body: ChartImportRequest, company_id: uuid.UUID, session: AsyncSession,
) -> ChartImportPlan:
    """Check the request and decide every row against the company's chart."""
    if request.query_params:
        raise HTTPException(status_code=422, detail=t("acct.err_chart_import_takes_no_query_parameters"))
    if body.upsert:
        raise HTTPException(
            status_code=422,
            detail=t("acct.err_chart_import_adds_only"),
        )
    if len(body.records) > _CHART_IMPORT_MAX:
        raise HTTPException(
            status_code=422,
            detail=t("acct.err_chart_import_too_many", count=len(body.records), max=_CHART_IMPORT_MAX),
        )
    rows = (await session.execute(select(Account).where(Account.company_id == company_id))).scalars()
    existing = {
        a.code: {"parent_code": a.parent_code, "account_type": a.account_type, "is_active": a.is_active}
        for a in rows
    }
    return plan_chart_import(body.records, existing, posting_targets(await current_settings(session, company_id)))


def _parents_first(rows: list[dict]) -> list[dict]:
    """The rows of a planned import ordered so each one comes after its parent when
    the parent is being added too; otherwise in file order."""
    ordered: list[dict] = []
    pending = list(rows)
    while pending:
        waiting = {row["code"] for row in pending}
        ordered += [row for row in pending if row["parent_code"] not in waiting]
        pending = [row for row in pending if row["parent_code"] in waiting]
    return ordered


def _chart_import_result(plan: ChartImportPlan) -> ChartImportResult:
    return ChartImportResult(
        created=len(plan.to_create), skipped=len(plan.skipped_codes),
        errors=plan.errors, skipped_codes=plan.skipped_codes,
    )


@router.post("/accounts/import/preview", response_model=ChartImportResult, openapi_extra={"x-celerp-agent": True, "x-celerp-agent-confirm": False}, summary="Check chart of accounts rows before importing, showing what would be added or changed.")
async def preview_chart_import(
    request: Request,
    body: ChartImportRequest,
    company_id: uuid.UUID = Depends(get_current_company_id),
    _: None = require_permission("manage_accounting"),
    __: None = require_permission("import_export_data"),
    session: AsyncSession = Depends(get_session),
) -> ChartImportResult:
    """What importing these rows would do now; nothing is written."""
    return _chart_import_result(await _planned_chart_import(request, body, company_id, session))


@router.post("/accounts/import/batch", response_model=ChartImportResult, openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/accounting", "x-celerp-agent-selection": "records"}, summary="Add accounts to the chart of accounts from a chart file.")
async def import_chart_accounts(
    request: Request,
    body: ChartImportRequest,
    company_id: uuid.UUID = Depends(get_current_company_id),
    user=Depends(get_current_user),
    _: None = require_permission("manage_accounting"),
    __: None = require_permission("import_export_data"),
    session: AsyncSession = Depends(get_session),
) -> ChartImportResult:
    """Add accounts from a chart file. Existing codes are kept exactly as they are
    and listed, so running the same file again adds nothing."""
    # Hold the company lock so two imports of one file cannot both see a code as new,
    # and judge the caller's authority as it stands once nothing can change it.
    await locked_authority(session, company_id, user.id, ("manage_accounting", "import_export_data"))
    plan = await _planned_chart_import(request, body, company_id, session)
    # Each account goes in as one added by hand does, so its parent is locked against a
    # posting that has just checked it has nothing under it.
    for row in _parents_first(plan.to_create):
        await import_service.create_chart_account(session, company_id, **row)
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise HTTPException(
            status_code=409, detail=t("acct.err_chart_changed"),
        )
    return _chart_import_result(plan)


@router.get("/import/template", response_class=PlainTextResponse, openapi_extra={"x-celerp-agent": True, "x-celerp-agent-download": "/accounting/import/template"}, summary="Download the spreadsheet template for importing accounting records.")
async def import_accounting_template(
    _: None = require_permission("manage_accounting"),
):
    return PlainTextResponse(
        "entity_id,event_type,idempotency_key,code,name,account_type,parent_code,is_active\n",
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=accounting.csv"},
    )


@router.post("/import/batch", response_model=BatchImportResult, openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "records[].idempotency_key", "x-celerp-agent-selection": "records"}, summary="Import a batch of accounting records from a spreadsheet.")
async def batch_import_accounting(
    body: AccBatchImportRequest,
    company_id: uuid.UUID = Depends(get_current_company_id),
    _: None = require_permission("manage_accounting"),
    __: None = require_permission("import_export_data"),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> BatchImportResult:
    # Hold the company lock so two imports naming one entry cannot both see it as new,
    # and judge the caller's authority as it stands once nothing can change it.
    await locked_authority(session, company_id, user.id, ("manage_accounting", "import_export_data"))
    outcome = await import_service.import_journal_records(session, company_id, user.id, body.records,
                                                         origin="file_import", fund_choices=body.fund_choices)
    await session.commit()
    return BatchImportResult(**outcome.route_counts())


# ---------------------------------------------------------------------------
# Accounting reports - derived from journal_entry projections
# ---------------------------------------------------------------------------

def _require_iso_date(value: str | None, field: str) -> None:
    """Reject anything that is not a strict YYYY-MM-DD date.

    Reports filter and sort by lexical string compare, so variants
    fromisoformat tolerates (basic 20260105, week dates) would sort outside
    their real period and vanish from date-bounded reports. An unparsable
    filter is refused rather than silently yielding an empty report, which
    reads as "no activity" when it really means "the question was malformed".
    """
    if value is None:
        return
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise HTTPException(
            status_code=422,
            detail=t("acct.err_date_invalid", field=field),
        )
    try:
        date.fromisoformat(value)
    except ValueError:
        raise HTTPException(
            status_code=422,
            detail=t("acct.err_date_invalid", field=field),
        )


def _require_date_range(date_from: str | None, date_to: str | None) -> None:
    """Check the date filter pair every report takes, in one place.

    Both ends must be strict ISO dates and the range must run forwards. A
    backwards range matches nothing, so answering it produces a confident
    empty report that reads as a quiet period instead of as a question that
    cannot be answered. Refused here so every report refuses it alike.
    """
    _require_iso_date(date_from, t("label.start_date"))
    _require_iso_date(date_to, t("acct.field_end_date"))
    if date_from and date_to and date_from > date_to:
        raise HTTPException(
            status_code=422,
            detail=t("acct.err_date_range", start=date_from, end=date_to),
        )


async def open_period(session: AsyncSession, company_id, date_from: str | None,
                      date_to: str | None) -> tuple[str, str]:
    """The period of a report asked for "All time" or with one end open: a missing start is
    the day of the first posted journal entry, a missing end the business today. A given end
    is checked by _require_date_range."""
    _require_date_range(date_from, date_to)
    end = date_to or (await company_today(session, company_id)).isoformat()
    if date_from:
        return date_from, end
    first = min((day for _, _, day in await journal_rows(session, company_id) if day), default=end)
    return min(first, end), end


# The longest free-text search the journal accepts. Long enough for a memo or a
# document reference, short enough that the value cannot be used to make the
# server read every entry against a pathological pattern.
_JOURNAL_Q_MAX = 200


@dataclass(frozen=True)
class _JournalFilter:
    """What the journal was asked to narrow itself to, and the rule that does it.

    One home for the matching rule, because the journal, the extended journal and
    both of their exports all narrow through this and a second copy of the rule
    would eventually disagree with the first.

    The reader gets one search box, not three. A comma separates terms and widens
    the answer (an OR): "1200, coffee, 90.00" returns every entry touching account
    1200, or naming coffee, or posting 90.00. Each term is tried against the three
    things a term could mean - an account code, free text, or a figure - so the
    reader never has to say which of them they meant.

    The other filters each narrow the answer further (an AND): an account, the kind of
    record behind the entry (_journal_kind), posted or voided, and a smallest and largest
    posting. An amount is a posting's figure, as in the search box, and with an account
    chosen it is that account's postings that are measured.
    """

    terms: tuple[str, ...] = ()
    account: str = ""
    doc_type: str = ""
    status: str = ""
    min_amount: Decimal | None = None
    max_amount: Decimal | None = None

    @property
    def active(self) -> bool:
        return self != _JournalFilter()

    def matches(self, entry: dict, ref: dict | None = None) -> bool:
        """Whether an entry belongs in a filtered journal.

        Any one term matching keeps the entry (the commas are ORs), and a term
        matches on any one of the entry's lines. The entry is then emitted whole:
        emitting only the matching lines would print half an entry, which does not
        balance and is not a journal.
        """
        lines = entry.get("lines") or []
        if self.status and entry.get("status") != {"posted": "posted", "voided": "void"}.get(self.status):
            return False
        if self.doc_type and _journal_kind(entry, ref) != self.doc_type:
            return False
        if not self._posting_matches(lines):
            return False
        if not self.terms:
            return True
        haystack = [(entry.get("memo") or "").lower(),
                    ((entry.get("source_doc") or {}).get("doc_ref") or "").lower(),
                    (entry.get("entry_no") or "").lower()]
        figures: list[Decimal] = []
        for l in lines:
            haystack += [(l.get("account") or "").lower(), (l.get("name") or "").lower()]
            figures += [to_decimal(l.get("debit") or 0), to_decimal(l.get("credit") or 0)]
        # An old link may carry the entry's internal id: only the whole id finds it, so a piece
        # of one (an amount like -5, part of a uuid) never matches ids the reader cannot see.
        je_id = (entry.get("je_id") or "").lower()
        return any(term == je_id or self._term_matches(term, haystack, figures) for term in self.terms)

    def _posting_matches(self, lines: list[dict]) -> bool:
        """Whether some posting is on the chosen account and within the chosen amounts."""
        if not (self.account or self.min_amount is not None or self.max_amount is not None):
            return True
        for line in lines:
            if self.account and line.get("account") != self.account:
                continue
            # One side of a posting is zero; its figure is the other.
            figure = to_decimal(line.get("debit") or 0) or to_decimal(line.get("credit") or 0)
            if ((self.min_amount is None or figure >= self.min_amount)
                    and (self.max_amount is None or figure <= self.max_amount)):
                return True
        return False

    @staticmethod
    def _term_matches(term: str, haystack: list[str], figures: list[Decimal]) -> bool:
        if any(term in h for h in haystack):
            return True
        figure = _parse_amount(term)
        return figure is not None and any(f == figure for f in figures)


def _require_q(q: str) -> None:
    """Refuse a search longer than the journal reads."""
    if len(q) > _JOURNAL_Q_MAX:
        raise HTTPException(
            status_code=422,
            detail=t("acct.err_search_too_long", length=len(q), max=_JOURNAL_Q_MAX),
        )


def _parse_amount(term: str) -> Decimal | None:
    """A search term as a positive, finite figure, or None if it is not one.

    Quiet by design: a term that is not a number is simply not tried as one, it
    is still tried as text. The term is read through money's one reader
    (money.money_number), so "12_50", "1e3", `nan` and `inf` are no figure, and a
    negative reads as nothing, since journal figures are posted positive on one
    side; all of them fall back to a text-only term.
    """
    figure = money_number(term)
    if figure is None or figure < 0:
        return None
    return figure


def _journal_filter(q: str | None, account: str | None = None, doc_type: str | None = None,
                    status: str | None = None, min_amount: str | None = None,
                    max_amount: str | None = None) -> _JournalFilter:
    """Parse what the journal was asked for into the rule that matches.

    In the search box a comma separates terms; blank terms (a trailing comma, a double
    comma) are dropped rather than matching everything. The whole string is length-guarded
    before it is split, so a pathological query is refused once, not per term. Clearing a
    field submits it empty, which is no filter, never a refusal. An amount that is not a
    figure is refused: ignoring it would show a book the reader did not ask for.
    """
    q = (q or "").strip()
    _require_q(q)
    terms = tuple(t for t in (part.strip().lower() for part in q.split(",")) if t)
    low = _filter_amount(min_amount, "acct.filter_min_amount")
    high = _filter_amount(max_amount, "acct.filter_max_amount")
    if low is not None and high is not None and low > high:
        raise HTTPException(status_code=422, detail=t("acct.err_filter_amount_range"))
    return _JournalFilter(terms=terms, account=(account or "").strip(), doc_type=(doc_type or "").strip(),
                          status=(status or "").strip(), min_amount=low, max_amount=high)


def _filter_amount(value: str | None, label_key: str) -> Decimal | None:
    value = (value or "").strip()
    if not value:
        return None
    figure = _parse_amount(value)
    if figure is None:
        raise HTTPException(status_code=422, detail=t("acct.err_filter_amount", field=t(label_key)))
    return figure


def _journal_kind(entry: dict, ref: dict | None) -> str:
    """What the journal's document type filter calls an entry: the type of the document
    behind it (never read from its number), "payment" for anything a payment posted, or
    "manual" for an entry a person typed."""
    if ref:
        if str(ref.get("trigger") or "").startswith("doc.payment"):
            return "payment"
        return _statement_kind(ref)
    return "manual" if entry.get("je_type") == "manual" else ""


def _journal_query(
    q: str | None = None,
    account: str | None = None,
    doc_type: str | None = None,
    status: str | None = None,
    min_amount: str | None = None,
    max_amount: str | None = None,
) -> _JournalFilter:
    return _journal_filter(q, account, doc_type, status, min_amount, max_amount)


def _journal_page(limit: int | None = Query(None, ge=1, le=500), offset: int = Query(0, ge=0),
                  entry: str | None = Query(None, max_length=200, description=(
                      "A journal entry id: answer the page (of `limit` entries) that holds this "
                      "entry instead of the page at `offset`; ignored when no entry matches."))
                  ) -> tuple[int | None, int, str | None]:
    return limit, offset, entry


def _paged(payload: dict, page: tuple[int | None, int, str | None]) -> dict:
    """The page of a journal answer a reader asked for, or the whole answer when no limit was given.

    Pages run newest first, as the journal reads; the entries of a page keep the answer's own
    oldest-first order. The totals and ``total_entries`` stay those of every entry that matched,
    so a page never reads as the whole book, and an export or a print sheet (which ask for no
    limit) never loses an entry. Asked for one ``entry`` (ACC-013: the entry just posted, which a
    back-dated one puts pages behind the newest), the answer is the page that holds it, and its
    ``offset`` says where that page starts; an entry the answer does not hold leaves the page
    asked for. The order is (date, entry id), so the page an entry is on is the same every time."""
    limit, offset, entry = page
    if limit is None:
        return payload
    entries = payload["entries"]
    if entry:
        newest_first = [e["je_id"] for e in reversed(entries)]
        if entry in newest_first:
            offset = newest_first.index(entry) // limit * limit
    return {**payload, "entries": entries[::-1][offset:offset + limit][::-1],
            "total_entries": len(entries), "limit": limit, "offset": offset}


# Account types whose balance is credit-normal. Every other type, including the
# unknown type of a code with no chart entry, is reported on the debit side.
_CREDIT_NORMAL_TYPES = frozenset({"liability", "equity", "revenue"})


def _is_debit_normal(account_type: str) -> bool:
    """Whether an account's balance is signed positive on the debit side.

    One rule for the general ledger and the account ledger, so a drilldown can
    never contradict the sign of the report row it was opened from. A type the
    chart does not use, including the unknown type of a code that has posted
    lines but no chart entry, keeps the raw debit-minus-credit figure rather
    than having a sign guessed for it.
    """
    return account_type not in _CREDIT_NORMAL_TYPES


async def _require_contact(
    session: AsyncSession, company_id: uuid.UUID, contact_id: str
) -> Projection:
    """The contact a statement was asked for, or 404 for a contact that is not there."""
    row = await import_service.contact_row(session, company_id, contact_id)
    if row is None:
        raise HTTPException(status_code=404, detail=t("acct.err_contact_pick"))
    return row


async def _require_contact_filter(
    session: AsyncSession, company_id: uuid.UUID, contact_id: str | None
) -> None:
    """Check a report's contact filter before it can silence the report.

    The empty string is the reports' own bucket for lines with no resolvable
    party, so it is a real filter value rather than a missing contact. Any
    other id has to name a contact: a mistyped one would otherwise return an
    empty subledger, which reads as "this party owes nothing".

    Refused as 422 rather than 404, like the date filters: the account being
    reported on is there, it is the filter that cannot be applied, and 422 is
    the status whose message reaches the reader intact.
    """
    if contact_id is None or contact_id == "":
        return
    if await import_service.contact_row(session, company_id, contact_id) is None:
        raise HTTPException(
            status_code=422,
            detail=t("acct.err_contact_pick"),
        )


async def _base_currency(session: AsyncSession, company_id: uuid.UUID) -> str:
    """Company base currency for report amounts."""
    from celerp.models.company import Company

    company = await session.get(Company, company_id)
    return books_currency(company.settings or {} if company else {})


def _id_chunks(ids: list[str], size: int = 10_000):
    """Slices for IN() clauses: asyncpg caps a statement at 32767 bind
    arguments, and a mature company's id lists can exceed that."""
    for i in range(0, len(ids), size):
        yield ids[i:i + size]


def _je_memo(memo: str, ref: dict | None) -> str:
    """A journal memo as people read it: a system memo names its document by Celerp's
    internal id, which is shown as the document's number, and a production run by its
    reference. The stored memo is unchanged."""
    memo = readable_memo(memo)
    for entity_id, number in ((ref or {}).get("numbers") or {}).items():
        memo = memo.replace(entity_id, number)
    return memo


async def _je_doc_refs(session: AsyncSession, company_id: uuid.UUID, je_ids: list[str]) -> dict[str, dict]:
    """Source-doc display info per journal entry: {je_id: {"doc_id", "doc_ref", "fx"}}.

    Only JEs whose creation event carries a document id (a List's postings carry
    list_id) in its ledger metadata appear; doc_ref falls back to the raw doc_id when the doc projection is gone.
    fx is {"currency", "rate"} when the linked doc was recorded in a foreign
    currency with a stored conversion rate, else None - a missing rate leaves fx
    empty rather than guessing. Payment JEs (metadata carries payment_index)
    resolve currency/rate from that specific payment, since a payment may
    legitimately use a different rate than its invoice.

    The document's own figures - its line items, its currency, its rate and its
    total - travel with the ref so the extended journal can name what was bought
    or sold on each posting. The projection row is already loaded whole here, so
    carrying them costs no extra read.

    The reversal row of an entry voided out of a locked period has no creation
    event of its own; it is the same document's posting undone, so it resolves to
    the ref of the entry it reverses: same document, party and currency.
    """
    from celerp.models.ledger import LedgerEntry

    if not je_ids:
        return {}
    reverses = {je_id: je_id.removesuffix(REVERSAL_SUFFIX) for je_id in je_ids}
    ledger_events = []
    for chunk in _id_chunks(sorted(set(reverses.values()))):
        ledger_events.extend((
            await session.execute(
                select(LedgerEntry).where(
                    LedgerEntry.company_id == company_id,
                    LedgerEntry.event_type == "acc.journal_entry.created",
                    LedgerEntry.entity_id.in_(chunk),
                )
            )
        ).scalars().all())
    # An unvoid re-posts the entry the void took out, under its own id; it is the
    # same posting, so it is classified by the trigger of the entry it restores.
    creation_trigger = {ev.entity_id: (ev.metadata_ or {}).get("trigger") for ev in ledger_events}
    restores = {ev.entity_id: (ev.metadata_ or {})["restores"]
                for ev in ledger_events if (ev.metadata_ or {}).get("restores")}
    looked_up = set(creation_trigger)
    pending = set(restores.values()) - looked_up
    while pending:
        looked_up |= pending
        for chunk in _id_chunks(sorted(pending)):
            for ev in (await session.execute(
                select(LedgerEntry).where(
                    LedgerEntry.company_id == company_id,
                    LedgerEntry.event_type == "acc.journal_entry.created",
                    LedgerEntry.entity_id.in_(chunk),
                )
            )).scalars().all():
                creation_trigger[ev.entity_id] = (ev.metadata_ or {}).get("trigger")
                if (ev.metadata_ or {}).get("restores"):
                    restores[ev.entity_id] = ev.metadata_["restores"]
        pending = set(restores.values()) - looked_up

    def _posting_trigger(je_id: str) -> str | None:
        seen = set()
        while je_id in restores and je_id not in seen:
            seen.add(je_id)
            je_id = restores[je_id]
        return creation_trigger.get(je_id)

    je_meta: dict[str, dict] = {}
    je_ts: dict[str, str] = {}
    for ev in ledger_events:
        meta = source_meta(ev.entity_id, ev.metadata_ or {})
        source_id = meta.get("doc_id") or meta.get("cn_id") or meta.get("dn_id") or meta.get("list_id")
        if source_id:
            je_meta[ev.entity_id] = {**meta, "doc_id": source_id}
            je_ts[ev.entity_id] = str((ev.data or {}).get("ts") or "")[:10]

    # A note application carries both ids: the document it settles and the note.
    doc_ids = sorted(
        {m["doc_id"] for m in je_meta.values()}
        | {note_id for m in je_meta.values() if (note_id := _applied_note(m)[1])}
    )
    doc_states: dict[str, dict] = {}
    for chunk in _id_chunks(doc_ids):
        doc_rows = (
            await session.execute(
                select(Projection).where(
                    Projection.company_id == company_id,
                    Projection.entity_id.in_(chunk),
                )
            )
        ).scalars().all()
        doc_states.update({dr.entity_id: dr.state for dr in doc_rows})

    base = await _base_currency(session, company_id)
    refs: dict[str, dict] = {}
    for je_id, meta in je_meta.items():
        doc_id = meta["doc_id"]
        state = doc_states.get(doc_id, {})
        currency = state.get("currency")
        rate = state.get("conversion_rate")
        payment_index = meta.get("payment_index")
        if isinstance(payment_index, int) and meta.get("trigger") in ("doc.payment.received", "doc.payment.voided", "doc.payment.refunded", "doc.payment.refund_reversed"):
            payments = state.get("payments", [])
            # Payments are identified by their index FIELD (stable since
            # deletions tombstone in place). Projections compacted before that
            # change may hold rewritten fields pointing at a different payment,
            # so the JE's date (the payment date it was posted for) is checked;
            # on mismatch fall back to the doc-level rate rather than show
            # another payment's.
            payment = next((p for p in payments if p.get("index") == payment_index), None)
            if payment is not None:
                ev_ts = je_ts.get(je_id, "")
                p_date = str(payment.get("payment_date") or "")[:10]
                if not ev_ts or not p_date or ev_ts == p_date:
                    currency = payment.get("currency") or currency
                    rate = payment.get("conversion_rate") or rate
        fx = None
        if currency and currency != base and rate:
            fx = {"currency": currency, "rate": float(rate)}
        # The party this entry belongs to, resolved from the document that caused
        # it. Every document-driven posting records its doc_id, so no separate
        # party field has to be stored or backfilled for them.
        note_kind, note_id = _applied_note(meta)
        party_state = doc_states.get(note_id, state) if note_id else state
        contact_id = _doc_party(party_state)
        doc_type = party_state.get("doc_type") or party_state.get("type") or ""
        numbers = {
            entity_id: number
            for entity_id, number in (
                (doc_id, state.get("ref_id") or state.get("doc_number")),
                (note_id, party_state.get("ref_id") or party_state.get("doc_number")),
            )
            if entity_id and number
        }
        refs[je_id] = {
            "doc_id": doc_id,
            "doc_ref": state.get("ref_id") or state.get("doc_number") or doc_id,
            "related_doc_ids": {str(meta[k]) for k in SOURCE_KEYS if meta.get(k)},
            "numbers": numbers,
            "fx": fx,
            "contact_id": contact_id,
            "doc_type": canonical_doc_type(doc_type),
            "is_payment": isinstance(payment_index, int),
            "is_cost_posting": _posting_trigger(je_id) == "doc.fulfilled",
            # Other posting kinds may happen to equal a document's net price.
            "is_item_posting": _posting_trigger(je_id) in (
                "doc.finalized", "doc.imported", "doc.converted_to_bill", "doc.received",
            ),
            "trigger": _posting_trigger(je_id),
            # What one receipt of a purchase order booked, as its entry recorded it.
            "booked_items": meta.get("items") or None,
            "doc": state,
        }
        if note_kind:
            # An application moves two balances: the settled document's and the
            # note's. Each line belongs to the party of the balance it moves, told
            # apart by direction (a receivable is credited on the document's side, a
            # payable debited), so a note with no party still pays down the
            # document's party exactly as it pays down the document.
            doc_side = "credit" if note_kind == "cn" else "debit"
            note_side = "debit" if doc_side == "credit" else "credit"
            refs[je_id]["side_parties"] = {doc_side: _doc_party(state), note_side: contact_id}
    out = {}
    for je_id, original in reverses.items():
        if original not in refs:
            continue
        ref = refs[original]
        if je_id != original:
            # A reversal undoes the whole entry on the party line; it names no items, and is headed
            # by its own memo rather than the event of the entry it undoes.
            ref = {**ref, "is_item_posting": False, "trigger": None}
            if "side_parties" in ref:
                # A reversal swaps every line's debit and credit, so the sides swap too.
                ref["side_parties"] = {_SWAPPED_SIDE[side]: party for side, party in ref["side_parties"].items()}
        out[je_id] = ref
    return out


_SWAPPED_SIDE = {"debit": "credit", "credit": "debit"}


def _applied_note(meta: dict) -> tuple[str, str]:
    """(kind, note id) of a note application entry's metadata ("cn" or "dn"), or
    ("", "") for any other entry."""
    for kind in ("cn", "dn"):
        if meta.get("trigger") == f"{kind}.applied" and meta.get(f"{kind}_id"):
            return kind, meta[f"{kind}_id"]
    return "", ""


def _doc_party(state: dict) -> str | None:
    """The party a document names, or None when it names none."""
    return state.get("contact_id") or state.get("customer_id") or state.get("supplier_id")


def _line_party(refs: dict[str, dict], je_id: str, entry: dict, survivors: dict[str, str]) -> str:
    """The party a journal entry line belongs to, or "" when none resolves.

    A line may name its own contact, which is how a manual posting to a control
    account reaches that party's statement. Everything else inherits the party of
    the document that caused the entry, resolved from the doc refs every report
    already loads. One rule for the account ledger, the general ledger and the
    statement, so a line can never sit in one party's bucket on one report and
    another's on the next. Lines that resolve to nothing are reported under the
    empty string, so a filtered view can never quietly drop them from the
    account's total. A party merged into another contact reads as the contact that
    survives it (merge_survivors), so merged contacts are one party on every report.
    """
    named = entry.get("contact")
    ref = refs.get(je_id) or {}
    if isinstance(named, str) and named:
        party = named
    elif "side_parties" in ref:
        amounts = _line_amounts(entry)
        party = ref["side_parties"].get("debit" if amounts and amounts[0] > 0 else "credit") or ""
    else:
        party = ref.get("contact_id") or ""
    return survivors.get(party, party)


def _statement_kind(ref: dict) -> str:
    """What a statement row calls the entry behind it.

    A posting the books made for a document is named after that document; a
    payment against one is a payment whatever the document was; anything a
    person posted by hand is a journal entry, which is exactly what the reader
    needs to know to go looking for it.
    """
    if ref.get("is_payment"):
        return "payment"
    return ref.get("doc_type") or "journal"


def _line_amounts(entry: dict) -> tuple[Decimal, Decimal] | None:
    """(debit, credit) of a JE line as Decimals, or None for a line that is skipped.

    One rule for every report: a line whose amounts cannot be parsed, or a line that
    moves nothing (``line_moves``), is skipped the same way everywhere, so the trial
    balance, journal, ledger, and general ledger always agree on which lines count. A
    foreign amount too small to show in the books' currency counts at zero there and
    is still a line. Entries posted before automatic postings stopped writing lines that
    move nothing still store such lines; they are read past here and never rewritten.
    """
    try:
        amounts = (to_decimal(entry.get("debit") or 0), to_decimal(entry.get("credit") or 0))
        moves = line_moves(entry)
    except Exception:
        return None
    return amounts if moves else None


def _build_balances(posted: list[tuple[str, dict, str]], date_from: str | None, date_to: str | None) -> dict[str, Decimal]:
    """Aggregate net balance per account_code from posted journal entries (journal_rows output).

    Returns {account_code: net_balance} where net_balance = total_debit - total_credit.
    Asset/Expense accounts are debit-normal (positive = debit balance).
    Liability/Equity/Revenue accounts are credit-normal (positive = credit balance, stored as positive here).
    We store the raw difference and let the report layer interpret sign conventions.
    """
    balances: dict[str, Decimal] = {}
    for _, state, ts in posted:
        if date_from and ts < date_from:
            continue
        if date_to and ts > date_to:
            continue
        for entry in state.get("entries", []):
            code = entry.get("account")
            amounts = _line_amounts(entry)
            if not code or amounts is None:
                continue
            balances[code] = balances.get(code, Decimal(0)) + amounts[0] - amounts[1]
    return balances


# The source keys an entry's number counts under, first one set wins (_je_source).
_NUMBER_SOURCE_KEYS = ("doc_id", "cn_id", "dn_id", "list_id")
# Past this many entries a whole-ledger read is cheaper than reading each one's record.
_SCOPED_NUMBERING_MAX = 500


def _je_source(entity_id: str, meta: dict | None) -> str:
    """The record a journal entry's number counts under: "" for an entry posted for none."""
    found = source_meta(entity_id, meta or {})
    return str(next((found[k] for k in _NUMBER_SOURCE_KEYS if found.get(k)), ""))


async def _je_ordinals(session: AsyncSession, company_id: uuid.UUID,
                       je_ids: list[str] | None = None) -> dict[str, tuple[str, int]]:
    """Where each journal entry stands in the order it was made: {je_id: (source, n)}.

    ``source`` is the record the entry was posted for (a document, note or list; "" for any
    other) and ``n`` counts that source's entries, oldest first, in ledger order (an entry
    counts once, at its first created event). The ledger only ever grows, so an entry's place
    never moves; nothing is stored, and the same read answers the same way every time.

    Given ``je_ids`` (a page of the journal), only those entries are placed (ACC-012), and the
    read stays as small as the page: each entry's first created event, then one count over the
    plain entries made before it and the entries of the records it was posted for. The places
    are exactly those of the whole-ledger reading."""
    from celerp.models.ledger import LedgerEntry

    created = (LedgerEntry.company_id == company_id, LedgerEntry.event_type == "acc.journal_entry.created")
    wanted = sorted({je_id.removesuffix(REVERSAL_SUFFIX) for je_id in je_ids or ()})
    if je_ids is None or len(wanted) > _SCOPED_NUMBERING_MAX:
        rows = (await session.execute(
            select(LedgerEntry.entity_id, LedgerEntry.metadata_).where(*created).order_by(LedgerEntry.id)
        )).all()
        counts: dict[str, int] = {}
        out: dict[str, tuple[str, int]] = {}
        for entity_id, meta in rows:
            if entity_id in out:
                continue
            source = _je_source(entity_id, meta)
            counts[source] = counts.get(source, 0) + 1
            out[entity_id] = (source, counts[source])
        return out
    if not wanted:
        return {}

    async def first_sources(condition) -> dict[str, tuple[int, str]]:
        """{entry: (its first created event, its source)} for the entries ``condition`` names:
        every created event of theirs is read, so the first one is the first one made."""
        found: dict[str, tuple[int, dict | None]] = {}
        for entity_id, row_id, meta in (await session.execute(
            select(LedgerEntry.entity_id, LedgerEntry.id, LedgerEntry.metadata_).where(*created, condition)
        )).all():
            if entity_id not in found or row_id < found[entity_id][0]:
                found[entity_id] = (row_id, meta)
        return {e: (row_id, _je_source(e, meta)) for e, (row_id, meta) in found.items()}

    sources = {e: source for e, (_, source) in (await first_sources(LedgerEntry.entity_id.in_(wanted))).items()}
    out: dict[str, tuple[str, int]] = {}
    plain = sorted(e for e, source in sources.items() if not source)
    if plain:
        # A plain entry's place among the plain ones, counted in the database in one pass over the
        # created events (window functions, no join, whatever the table's statistics say); only the
        # page's rows come back. No source key set is exactly _je_source's "": source_meta only
        # rewrites a list_id that is already set.
        events = select(
            LedgerEntry.entity_id, LedgerEntry.id,
            (func.row_number().over(partition_by=LedgerEntry.entity_id, order_by=LedgerEntry.id) == 1).label("first"),
            and_(*(func.coalesce(LedgerEntry.metadata_[k].as_string(), "") == "" for k in _NUMBER_SOURCE_KEYS)).label("plain"),
        ).where(*created).subquery()
        counted = select(
            events.c.entity_id, events.c.first, events.c.plain,
            func.sum(case((and_(events.c.first, events.c.plain), 1), else_=0)).over(order_by=events.c.id).label("n"),
        ).subquery()
        for entity_id, n in (await session.execute(
            select(counted.c.entity_id, counted.c.n).where(counted.c.first, counted.c.plain, counted.c.entity_id.in_(plain))
        )).all():
            out[entity_id] = ("", int(n))
    named = sorted({source for source in sources.values() if source})
    if named:
        # A record's entries are few: read every entry that can name one of the records
        # (linked_events), take each one's first created event, and count them per record in the
        # order they were made, as the whole-ledger reading does.
        dialect = session.get_bind().dialect.name
        linked = {e for e, in (await session.execute(
            select(LedgerEntry.entity_id).where(*created, or_(*(linked_events(source, dialect) for source in named)))
        )).all()}
        counts: dict[str, int] = {}
        for entity_id, (_, source) in sorted((await first_sources(LedgerEntry.entity_id.in_(sorted(linked)))).items(),
                                             key=lambda item: item[1][0]):
            if source in named:
                counts[source] = counts.get(source, 0) + 1
                if sources.get(entity_id) == source:
                    out[entity_id] = (source, counts[source])
    return out


def _entry_number(je_id: str, ref: dict | None, ordinals: dict[str, tuple[str, int]]) -> str:
    """The number a journal entry is known by. An entry posted for a document reads as that
    document's number (its later entries -2, -3, ...); any other reads JE-nnnnn. The row that
    reverses an entry voided out of a locked period takes the entry's number with -R."""
    original = je_id.removesuffix(REVERSAL_SUFFIX)
    suffix = "-R" if original != je_id else ""
    placed = ordinals.get(original)
    if placed is None:
        # An entry whose creation is not in the ledger rows read (an older import): a number
        # worked out from its id alone, so it is still the same every time.
        return "JE-" + hashlib.sha1(original.encode()).hexdigest()[:8].upper() + suffix
    source, n = placed
    if source and ref:
        base = str(ref.get("doc_ref") or source)
        return (base if n == 1 else f"{base}-{n}") + suffix
    return f"JE-{n:05d}{suffix}"


async def _journal_payload(
    session: AsyncSession, company_id: uuid.UUID,
    date_from: str | None, date_to: str | None,
    filt: _JournalFilter | None = None,
    survivors: dict[str, str] | None = None,
    entry_ids: list[str] | None = None,
    page: tuple[int | None, int, str | None] | None = None,
) -> tuple[dict, dict, str]:
    """The journal, its source-doc refs and the base currency.

    The classical journal is the whole of this. The extended journal is this plus
    item detail attached afterwards, so the two can never show different entries,
    different lines or different totals for the same period. The filter is applied
    here for the same reason: both books, and both of their exports, narrow alike.
    Given the merge survivors, each line also carries its ``party_id`` (_line_party),
    read from the stored line it was built from, so a reader never has to line the
    stored lines up with these again. Given a ``page`` (_paged), the answer is that page,
    and only its entries are numbered (ACC-012), unless a search term needs every number to
    match against.
    """
    _require_date_range(date_from, date_to)
    rows = await journal_rows(session, company_id, include_void=True, entry_ids=entry_ids)
    # Dateless JEs count as pre-period, exactly like the trial balance,
    # general ledger, and per-account ledger: excluded once a start date is
    # set, included otherwise, so period totals cross-foot between reports.
    rows = [
        r for r in rows
        if not (date_from and (not r[2] or r[2] < date_from))
        and not (r[2] and date_to and r[2] > date_to)
    ]
    # By date; entries of one day keep journal_rows' posting order (a stable sort).
    rows.sort(key=lambda r: r[2])

    accounts = (
        await session.execute(
            select(Account).where(Account.company_id == company_id)
        )
    ).scalars().all()
    account_names = {a.code: a.name for a in accounts}
    refs = await _je_doc_refs(session, company_id, [je_id for je_id, _, _ in rows])
    # A search can find an entry by its number, so it numbers every entry first; otherwise
    # only the entries answered are numbered, once the filter and the page have cut them.
    ordinals = await _je_ordinals(session, company_id) if filt is not None and filt.terms else None
    base = await _base_currency(session, company_id)

    total_debit = Decimal(0)
    total_credit = Decimal(0)
    entries_out = []
    for je_id, state, ts in rows:
        posted = state.get("status") == "posted"
        ref = refs.get(je_id)
        # A document-linked entry carries its rate on the source doc, which is
        # one currency for the whole document; a manual entry carries a currency
        # and rate on each line. Manual entries posted before per-line currency
        # existed carry one `fx` for the entry instead, so their lines inherit it
        # here. This is the only place the older shape is read: stored events are
        # immutable, so an entry posted then still has to render now.
        entry_fx = ref["fx"] if ref else state.get("fx")
        lines = []
        # Kept per entry and folded into the running totals only once the entry
        # has passed the filter, so the totals are the totals of the entries
        # shown by construction rather than by a second pass over them.
        entry_debit = Decimal(0)
        entry_credit = Decimal(0)
        for entry in state.get("entries", []):
            code = entry.get("account")
            amounts = _line_amounts(entry)
            # Same rule as every other report: a line with no account code or
            # unparsable amounts is skipped, so the journal never shows a row
            # the trial balance and general ledger do not count.
            if not code or amounts is None:
                continue
            if posted:
                entry_debit = money_total((entry_debit, amounts[0]))
                entry_credit = money_total((entry_credit, amounts[1]))
            line_currency = entry.get("fx_currency") or (entry_fx or {}).get("currency")
            line_rate = entry.get("fx_rate") or (entry_fx or {}).get("rate")
            lines.append({
                "account": code,
                "name": account_names.get(code, code),
                "debit": money_text(amounts[0], base),
                "credit": money_text(amounts[1], base),
                # Present only on a foreign-currency line. A base-currency line
                # carries None, which the view renders as an empty cell rather
                # than a guessed figure.
                "fx_debit": entry.get("fx_debit"),
                "fx_credit": entry.get("fx_credit"),
                "fx_currency": line_currency,
                "fx_rate": float(line_rate) if line_rate else None,
            })
            if survivors is not None:
                lines[-1]["party_id"] = _line_party(refs, je_id, entry, survivors)
        out = {
            "je_id": je_id,
            # The number it is read by (ACC-004): derived from the ledger, never stored.
            "entry_no": _entry_number(je_id, ref, ordinals) if ordinals is not None else None,
            "ts": ts,
            "memo": _je_memo(state.get("memo", ""), ref),
            "status": state.get("status"),
            "je_type": state.get("je_type"),
            # Set on an entry that came from outside (an import, the accountant): once
            # posted, its funds are changed with Change fund.
            "origin": state.get("origin"),
            "void_reason": state.get("void_reason"),
            # Set on an entry voided out of a locked period and on its reversal row.
            "reversed_on": state.get("reversed_on"),
            "source_doc": {"doc_id": ref["doc_id"], "doc_ref": ref["doc_ref"]} if ref else None,
            "module_source": _module_source(state),
            "lines": lines,
            "fx": entry_fx,
        }
        if filt is not None and not filt.matches(out, ref):
            continue
        total_debit = money_total((total_debit, entry_debit))
        total_credit = money_total((total_credit, entry_credit))
        entries_out.append(out)

    payload = {
        "date_from": date_from,
        "date_to": date_to,
        "entries": entries_out,
        "total_debit": money_text(total_debit, base),
        "total_credit": money_text(total_credit, base),
        # Stated by the payload rather than worked out again by each reader, so
        # the page, the print sheet and the CSV cannot disagree about whether
        # what they are showing is the whole book.
        "filtered": bool(filt and filt.active),
    }
    if page is not None:
        payload = _paged(payload, page)
    if ordinals is None:
        shown = payload["entries"]
        ordinals = await _je_ordinals(session, company_id, [e["je_id"] for e in shown])
        for e in shown:
            e["entry_no"] = _entry_number(e["je_id"], refs.get(e["je_id"]), ordinals)
    return payload, refs, base


@router.get("/journal", openapi_extra={"x-celerp-agent": True}, summary="List journal entries with their lines, source documents and currency details, filtered by date or account.")
async def journal(
    date_from: str | None = None,
    date_to: str | None = None,
    company_id: uuid.UUID = Depends(get_current_company_id),
    _: None = require_permission("view_financial_reports"),
    filt: _JournalFilter = Depends(_journal_query),
    page: tuple[int | None, int, str | None] = Depends(_journal_page),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Journal: every entry with its lines, source-doc link, and FX info.

    Voided entries stay visible flagged status="void" - a journal is a record, and
    hiding voids would misstate it - but they are excluded from the period totals.

    `q` is the one search box: comma-separated terms that OR together, each tried
    against an account code, free text, or a figure. `account`, `doc_type` (a document
    type, "payment" or "manual"), `status` ("posted" or "voided"), `min_amount` and
    `max_amount` each narrow further. A narrowed answer says so in `filtered` and its
    totals are the totals of what it returned. `limit` (1 to 500) and `offset` cut the
    answer into pages, newest first; without a limit the answer is the whole journal.
    `entry` (a journal entry id) asks for the page that holds that entry instead of `offset`.
    """
    payload, _refs, _base = await _journal_payload(
        session, company_id, date_from, date_to, filt, page=page)
    return payload


# Which side of the books a document's items post to: a sale credits what it
# earned, a purchase debits what it bought, and a credit note reverses the sale
# it cancels. A document type absent here is one the books do not post item by
# item, so its entries are shown exactly as the classical journal shows them.
_ITEM_SIDE: dict[str, str] = {
    "invoice": "credit",
    "credit_note": "debit",
    "bill": "debit",
    "purchase_order": "debit",
}


def _doc_item_lines(doc: dict, base: str) -> list[dict]:
    """A document's items, each with what it is worth in its own currency and in
    the books'.

    Both figures are derived exactly as `celerp/services/auto_je.py` derived them
    when it posted the entry, down to the same rounding and the same skipping of
    lines worth nothing, so a line that footed there foots here. A line the
    arithmetic cannot read abandons the whole document rather than reporting a
    partial set of items as if it were the full one.
    """
    currency = doc.get("currency") or base
    rate = doc.get("conversion_rate") or 1
    out: list[dict] = []
    for li in doc.get("line_items") or []:
        try:
            line_total = require_line_amount(li, currency)
        except (ArithmeticError, TypeError, ValueError):
            return []
        if line_total <= 0:
            continue
        out.append({
            "item": line_label(li),
            "quantity": li.get("quantity"),
            "unit": li.get("unit") or li.get("sell_by"),
            "unit_price": li.get("unit_price"),
            "fx_amount": money_text(line_total, currency),
            "amount": split_to_base([line_total], rate, base)[0],
        })
    return out


def _booked_item_lines(booked: list[dict], base: str) -> list[dict]:
    """The items one receipt booked, as its entry recorded them: each at its own cost in the
    books' currency, rounded the way the receipt rounded its debits."""
    return [{"item": b["item"], "quantity": b["quantity"], "unit_price": None, "fx_amount": None,
             "amount": round_money(to_decimal(b["cost"]), base)}
            for b in booked if to_decimal(b["cost"]) > 0]


def _doc_net_posted(doc: dict, base: str) -> Decimal:
    """What a document's items are posted for in one line, in the books' currency:
    its total less its tax, converted the way auto_je converts it."""
    currency = doc.get("currency") or base
    rate = doc.get("conversion_rate") or 1
    try:
        net = round_money(to_decimal(doc.get("total") or 0), currency) - round_money(
            to_decimal(doc.get("tax") or 0), currency)
    except (ArithmeticError, TypeError, ValueError):
        return Decimal(0)
    return split_to_base([round_money(net, currency)], rate, base)[0]  # a read: converted, never refused


def _item_row(line: dict, side: str, doc_line: dict, amount: Decimal, base: str) -> dict:
    """One extended-journal row: the posting, narrowed to the one item it is for.

    The foreign figure is the document line's own total, which is the figure the
    supplier or the customer sees, rather than the book amount divided back out.
    """
    other = "credit" if side == "debit" else "debit"
    return {
        **line,
        side: money_text(amount, base),
        other: money_text(Decimal(0), base),
        f"fx_{side}": doc_line["fx_amount"] if line.get("fx_currency") else None,
        f"fx_{other}": None,
        "item": doc_line["item"],
        "quantity": doc_line["quantity"],
        "unit": doc_line.get("unit"),
        "unit_price": doc_line["unit_price"],
    }


def _expand_item_lines(lines: list[dict], ref: dict | None, base: str) -> tuple[list[dict], str]:
    """The entry's lines with the item each one is for attached, and what became of
    the attempt.

    The status is one of four, because "no item detail" covers four different
    facts and a reader has to be able to tell them apart:

    - `expanded`: the items are on the lines below.
    - `no_items`: there was never item detail to show. A manual entry, a payment
      moving cash against a control account, a fulfilment posting that moves
      inventory to cost of sales as one figure, or a document kind that does not
      carry items.
    - `no_document`: the document the entry was posted for is not in the books
      any more, so there is nothing left to read items from.
    - `untied`: the document is there and it has items, but its lines do not
      account for what was posted, so no item was attached.

    Two shapes are recognised, and the money is checked before anything is
    attached: one posting covering the whole document, which becomes a row per
    item, and one posting per document line in document order, which is already a
    row per item. Anything else is left as the classical journal shows it, because
    item detail that does not tie to the posting is worse than no item detail. A
    purchase order receipt is read against the items its own entry recorded, not the
    whole order, so each receipt of an order received in parts ties on its own.

    Where a single posting splits, the rows are the document's own line totals
    converted one by one; converting each and converting their sum can differ by
    a unit, so that difference lands on the last row and the rows always foot to
    the posting they came from. Only a difference that small is absorbed. A wider
    gap is a posting the lines do not account for, most often a document-level
    charge that is not one of its lines, and it refuses rather than inflating an
    item to swallow it.
    """
    if not ref:
        return lines, "no_items"
    doc = ref.get("doc") or {}
    # Checked before the payment exit: an entry pointing at a document that is no
    # longer readable is worth saying out loud whatever the entry was for, and it
    # is the one case here that means something is missing rather than absent.
    if not doc:
        return lines, "no_document"
    if ref.get("is_payment") or not ref.get("is_item_posting", True):
        return lines, "no_items"
    if ref.get("is_cost_posting"):
        # The fulfilment posting moves inventory to cost of sales at cost, as a
        # single figure, not a line per item. It has no item breakdown to attach,
        # and its cost basis is not meant to equal the document's sale-price lines,
        # so tie-checking it against them would flag every sale as untied. The
        # items are named on the same document's revenue posting; this entry stands
        # as the classical journal shows it.
        return lines, "no_items"
    side = _ITEM_SIDE.get(ref.get("doc_type") or "")
    booked = ref.get("booked_items")
    doc_lines = _booked_item_lines(booked, base) if booked else _doc_item_lines(doc, base)
    if not side or not doc_lines:
        return lines, "no_items"
    other = "credit" if side == "debit" else "debit"

    posted = (round_money(money_total(b["cost"] for b in booked), base) if booked
              else _doc_net_posted(doc, base))
    amounts = [d["amount"] for d in doc_lines]
    residual = posted - money_total(amounts)
    rounding_room = (Decimal(10) ** -currency_dp(base)) * len(doc_lines)
    if posted > 0 and abs(residual) <= rounding_room:
        for i, line in enumerate(lines):
            if to_decimal(line.get(side) or 0) == posted and not to_decimal(line.get(other) or 0):
                amounts[-1] = money_total((amounts[-1], residual))
                rows = [_item_row(line, side, d, a, base) for d, a in zip(doc_lines, amounts)]
                return lines[:i] + rows + lines[i + 1:], "expanded"

    on_side = [l for l in lines if to_decimal(l.get(side) or 0) > 0]
    head = on_side[:len(doc_lines)]
    if len(head) == len(doc_lines) and all(
            to_decimal(h.get(side) or 0) == d["amount"] for h, d in zip(head, doc_lines)):
        paired = {id(h): d for h, d in zip(head, doc_lines)}
        return [_item_row(l, side, paired[id(l)], paired[id(l)]["amount"], base) if id(l) in paired else l
                for l in lines], "expanded"

    return lines, "untied"


@router.get("/extended-journal", openapi_extra={"x-celerp-agent": True}, summary="List journal entries with the inventory item behind each posting named where it can be.")
async def extended_journal(
    date_from: str | None = None,
    date_to: str | None = None,
    company_id: uuid.UUID = Depends(get_current_company_id),
    _: None = require_permission("view_financial_reports"),
    filt: _JournalFilter = Depends(_journal_query),
    page: tuple[int | None, int, str | None] = Depends(_journal_page),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """The journal with the item behind each posting named, where it can be.

    The same entries, the same lines and the same totals as the classical
    journal: nothing is posted, stored or recomputed here. A sale posted as one
    revenue line becomes a row per item sold, a purchase already posted line by
    line gains the item on each, and an entry whose figures do not tie to its
    document is shown as it stands. Every entry carries an `items_status` of
    `expanded`, `no_items`, `no_document` or `untied` (see `_expand_item_lines`),
    so a reader can tell "no item here" from "the item detail was not
    trustworthy" from "the document is gone".

    The search is the classical journal's, applied to the same entries before
    any item detail is derived, so a search can never give the two books
    different entry sets.
    """
    payload, refs, base = await _journal_payload(
        session, company_id, date_from, date_to, filt, page=page)
    for entry in payload["entries"]:
        lines, status = _expand_item_lines(entry["lines"], refs.get(entry["je_id"]), base)
        entry["lines"] = lines
        entry["items_status"] = status
    return payload


async def _party_names(session: AsyncSession, company_id: uuid.UUID, ids: set[str]) -> dict[str, str]:
    """Display names for contact ids, read from the contact projections. A contact
    that no longer resolves is absent: it has no name to show, and its id is not one."""
    if not ids:
        return {}
    rows = (await session.execute(
        select(Projection).where(Projection.company_id == company_id,
                                 Projection.entity_id.in_(sorted(ids)))
    )).scalars().all()
    return {r.entity_id: str((r.state or {}).get("name") or "") for r in rows}


@router.get("/journal/by-doc/{doc_id:path}", openapi_extra={"x-celerp-agent": True}, summary="Show every journal entry one document posted to the books.")
async def journal_by_doc(
    doc_id: str,
    company_id: uuid.UUID = Depends(get_current_company_id),
    _: None = require_permission("view_financial_reports"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """What one document did to the books: every journal entry posted for it, with
    its lines, the party each line belongs to and the item detail the extended
    journal attaches.

    Cut from the same payload the journal and extended journal read, so the lines
    here are exactly the lines there; nothing is posted, stored or recomputed. The
    cost-of-sales and inventory legs of a fulfilment, a payment and a void's
    reversal are the document's own entries and appear with the rest. A document
    that posted nothing (a draft, a quotation) returns no entries; the document's
    `doc_type` and `status` are returned so the caller can say which it is.
    """
    doc = (await session.execute(
        select(Projection).where(Projection.company_id == company_id,
                                 Projection.entity_id == doc_id)
    )).scalar_one_or_none()
    if doc is None or doc.entity_type not in ("doc", "list"):
        raise HTTPException(status_code=404, detail=t("documents.document_not_found"))
    state = doc.state or {}
    # Each line's party is the one every ledger and statement files it under
    # (_line_party): a line's own contact wins over the document's.
    entry_ids = await record_entry_ids(session, company_id, doc_id)
    survivors = await merge_survivors(session, company_id)
    payload, refs, base = await _journal_payload(
        session, company_id, None, None, survivors=survivors, entry_ids=entry_ids
    )
    own_party = state.get("contact_id") or state.get("customer_id") or state.get("supplier_id") or ""
    own_party = survivors.get(own_party, own_party)

    entries = [
        e for e in payload["entries"]
        if doc_id in (refs.get(e["je_id"]) or {}).get("related_doc_ids", ())
    ]
    for entry in entries:
        lines, status = _expand_item_lines(entry["lines"], refs.get(entry["je_id"]), base)
        entry["lines"] = lines
        entry["items_status"] = status
        # What happened, so a reader sees "Payment received" rather than an entry id.
        entry["trigger"] = refs[entry["je_id"]].get("trigger")
    names = await _party_names(session, company_id,
                               {ln["party_id"] for e in entries for ln in e["lines"] if ln["party_id"]})
    # A party that no longer resolves keeps its id (the bucket the ledgers file it
    # under) but has no name; the document's own party falls back to the name the
    # document recorded.
    for entry in entries:
        for ln in entry["lines"]:
            ln["party_name"] = names.get(ln["party_id"]) or (
                (state.get("contact_name") or "") if ln["party_id"] == own_party else "")
    return {
        "doc_id": doc_id,
        "doc_ref": state.get("ref_id") or state.get("doc_number") or doc_id,
        "doc_type": canonical_doc_type(state.get("doc_type") or state.get("type") or ""),
        "status": state.get("status"),
        "list_type": state.get("list_type") if doc.entity_type == "list" else None,
        "currency": base,
        "entries": entries,
        "total_debit": money_text(money_total(l["debit"] for e in entries if e["status"] == "posted" for l in e["lines"]), base),
        "total_credit": money_text(money_total(l["credit"] for e in entries if e["status"] == "posted" for l in e["lines"]), base),
    }


class ManualJELine(BaseModel):
    account: str
    debit: FiniteFloat = 0
    credit: FiniteFloat = 0
    # The party this line belongs to. Document-driven postings derive their party
    # from the document, so this is for the entries that have no document: a
    # write-off, an opening balance, an adjustment posted straight to a control
    # account. Without it those lines can only ever sit in the unattributed
    # bucket, and the party's statement would not show a movement its own
    # balance includes.
    contact: str | None = None
    # The currency this line's amounts were typed in, and what one unit of it is
    # worth in base currency. Both absent on an ordinary base-currency line,
    # which is every line of most entries. Carried per line rather than per entry
    # because settling an invoice in one currency with cash in another is one
    # transaction, and the books already store every posting in base currency.
    currency: str | None = None
    rate: FiniteFloat | None = None
    # The fund the line belongs to; none puts it in the unrestricted group. The journal
    # boundary judges it (check_fund_rules).
    fund_id: str | None = None


class ManualJECreate(BaseModel):
    ts: str  # ISO date "YYYY-MM-DD"
    memo: str = ""
    entries: list[ManualJELine]
    idempotency_token: str


# The request fields a retry under the same token may change; the token is bound to every
# other field of the request (keyed_event).
_NOT_FINGERPRINTED = {"idempotency_token"}


def _manual_entry_answer(event) -> dict:
    """What creating a manual entry answers: the entry as its event posted it, so the same
    request sent again answers exactly what the first did."""
    data = event.data or {}
    return {"je_id": event.entity_id, **{name: data.get(name) for name in ("ts", "memo", "entries", "je_type", "status")}}


class ManualJEVoidPayload(BaseModel):
    reason: str | None = None
    # When the entry sits in a locked period, the open date its reversal posts on;
    # the company's business date today when not given (posting_dates.correction_day).
    reversal_date: str | None = None


# A ceiling on how much writing one request can ask for, so a hand-built or mis-clicked
# selection cannot turn into an unbounded write loop holding a connection. A larger
# selection is refused with the count and the limit, not silently truncated.
_BULK_VOID_LIMIT = 200


class BulkJEVoidPayload(BaseModel):
    je_ids: list[str]
    reason: str | None = None
    reversal_date: str | None = None


@router.post("/journal-entries", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "idempotency_token"}, summary="Post a manual journal entry with its debit and credit lines.")
async def create_manual_journal_entry(
    payload: ManualJECreate,
    company_id: uuid.UUID = Depends(get_current_company_id),
    _: None = require_permission("manage_accounting"),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Post a manual journal entry. Validates accounts and balance; the period
    lock is enforced by the event engine on the entry's date."""
    await hold_fund_ledger(session, company_id)  # before any row lock: a line may name a fund
    _require_iso_date(payload.ts or "", t("acct.field_entry_date"))
    if not payload.idempotency_token:
        raise HTTPException(status_code=422, detail=t("acct.err_idempotency_token_required"))
    # The token is bound to the whole request: sent again unchanged it answers with the
    # entry it posted (even once the period is locked), with any change it is refused.
    request = payload.model_dump(mode="json", exclude=_NOT_FINGERPRINTED)
    if (stored := await keyed_event(session, company_id, f"je:manual:{payload.idempotency_token}:c", request)) is not None:
        return _manual_entry_answer(stored)
    await import_service.check_line_contacts(
        session, company_id, [{"contact": line.contact} for line in payload.entries])

    await require_destinations(session, company_id, {line.account for line in payload.entries}, foreign_amounts=True)

    # A line typed in a currency carries its amounts at that currency's precision (money_value
    # refuses a finer figure by name, as the journal boundary does) and what those convert to in the books' currency at
    # the rate typed (to_base, as an importer's books amount is; the books' own currency is as
    # typed, another one with no rate converts to nothing yet). The journal boundary judges what
    # each line means and the balance exactly as it does for an imported entry, so the same
    # figures typed or imported store the same line or meet the same refusal.
    base = await _base_currency(session, company_id)
    entries: list[dict] = []
    for line in payload.entries:
        stored = {"account": line.account, "debit": line.debit, "credit": line.credit}
        currency = (line.currency or "").upper() or None
        if currency or line.rate is not None:
            typed = {side: money_value(getattr(line, side) or 0, currency, zero_ok=True) for side in SIDES}
            if currency != base:
                converted = line.rate is not None
                stored.update({side: to_base(amount, line.rate, base) if converted else None for side, amount in typed.items()})
            stored.update(fx_debit=line.debit or None, fx_credit=line.credit or None,
                          fx_currency=currency, fx_rate=line.rate)
        # Only lines that name a party carry the key, so an entry with no party
        # stores exactly what it stored before.
        if line.contact:
            stored["contact"] = line.contact
        if line.fund_id:
            stored["fund_id"] = line.fund_id
        entries.append(stored)

    created = await emit_event(
        session,
        company_id=company_id,
        entity_id=f"je:manual:{uuid.uuid4()}",
        entity_type="journal_entry",
        event_type="acc.journal_entry.created",
        data={
            "memo": payload.memo, "ts": payload.ts, "entries": entries,
            "je_type": "manual", "status": "posted",
        },
        actor_id=user.id,
        location_id=None,
        source="manual",
        idempotency_key=f"je:manual:{payload.idempotency_token}:c",
        metadata_={"request": request_fingerprint(request)},
    )
    if getattr(created, "was_deduped", False):
        # A concurrent send of the same token committed first: the same request answers
        # with its entry, any other is refused.
        refuse_other_request((created.metadata_ or {}).get("request"), request)
    await emit_event(
        session,
        company_id=company_id,
        entity_id=created.entity_id,
        entity_type="journal_entry",
        event_type="acc.journal_entry.posted",
        data={"ts": payload.ts},
        actor_id=user.id,
        location_id=None,
        source="manual",
        idempotency_key=f"je:manual:{payload.idempotency_token}:p",
        metadata_={},
    )
    await session.commit()
    return _manual_entry_answer(created)


def _module_source(state: dict) -> dict | None:
    """The module record a module's journal belongs to: its page and the label the
    journal kept for it, so the link reads the same while the module is off."""
    source = state.get("source")
    if not isinstance(source, dict) or not source.get("module"):
        return None
    from celerp.modules.loader import module_label

    return {"label": f"{module_label(source['module'])}: {source.get('label') or source.get('entity_id')}",
            "href": source.get("href")}


async def _void_one(session, *, company_id, actor_id, entity_id: str, reason: str | None,
                    reversal_date: str | None = None) -> dict:
    """Void one manual journal entry, committing it. Raises the refusal as HTTPException.

    Both the single-entry route and the bulk route go through here, so a rule about
    what may be voided cannot hold on one and not the other.

    The actor arrives as an id rather than the user object because the bulk route
    rolls a refused entry back, and a rollback expires every instance the session
    holds - including the authenticated user, whose next attribute read would then
    try to load lazily and fail outside the async context.
    """
    row = await session.get(Projection, (company_id, entity_id))
    if not row or row.entity_type != "journal_entry":
        raise HTTPException(status_code=404, detail=t("acct.err_je_not_found"))
    state = row.state
    if state.get("je_type") != "manual":
        # Auto-posted entries mirror their source document; voiding one here would
        # desync the books from the document. Undoing the document reverses its JEs.
        raise HTTPException(
            status_code=422,
            detail=t("acct.err_je_not_manual"),
        )
    # A journal a connected company sent is that company's to void; this company answers
    # it with a journal entry of its own. One the accountant posted here is reversed, so
    # the accountant sees the reversal.
    if (sender := await peer_journals.synced_source(session, company_id, "journal_entry",
                                                    entity_id)) is not None:
        raise HTTPException(status_code=422, detail=t("acct.err_je_from_peer", company=sender))
    if state.get("peer_origin"):
        raise HTTPException(status_code=422, detail=t("acct.err_je_peer_origin"))
    if state.get("status") == "void":
        return {"je_id": entity_id, "status": "void", "void_reason": state.get("void_reason")}

    data = je_void_data(reason, state)
    if reversal_date:
        data["reversed_on"] = reversal_date
    await emit_event(
        session,
        company_id=company_id,
        entity_id=entity_id,
        entity_type="journal_entry",
        event_type="acc.journal_entry.voided",
        data=data,
        actor_id=actor_id,
        location_id=None,
        source="manual",
        idempotency_key=f"{entity_id}:void",
        metadata_={},
    )
    await session.commit()
    return {"je_id": entity_id, "status": "void", "void_reason": reason, "reversed_on": data.get("reversed_on")}


@router.post("/journal-entries/bulk-void", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/accounting", "x-celerp-agent-selection": "je_ids", "x-celerp-agent-bulk-of": "POST /accounting/journal-entries/{entity_id}/void"}, summary="Void several manual journal entries at once.")
async def bulk_void_journal_entries(
    payload: BulkJEVoidPayload,
    company_id: uuid.UUID = Depends(get_current_company_id),
    _: None = require_permission("manage_accounting"),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Void several manual journal entries, reporting each one's outcome.

    Every entry is voided by the same code the single-entry route uses, one at a
    time, and each one commits on its own. A refusal is recorded against the entry
    it belongs to and the rest of the selection carries on: refusing four valid
    voids because the fifth sits in a locked period would leave the reader to
    re-tick the four and try again, having been told nothing about which was which.
    """
    je_ids = list(dict.fromkeys(x.strip() for x in payload.je_ids if x.strip()))
    if not je_ids:
        raise HTTPException(status_code=422, detail=t("acct.err_void_none_selected"))
    if len(je_ids) > _BULK_VOID_LIMIT:
        raise HTTPException(
            status_code=422,
            detail=t("acct.err_void_too_many", count=len(je_ids), max=_BULK_VOID_LIMIT),
        )

    actor_id = user.id
    results = []
    for entity_id in je_ids:
        try:
            results.append(await _void_one(
                session, company_id=company_id, actor_id=actor_id,
                entity_id=entity_id, reason=payload.reason, reversal_date=payload.reversal_date,
            ))
        except HTTPException as exc:
            # Every entry starts from a clean session, whatever the one before it
            # left behind. Today's refusals are all raised before anything is
            # written - the period lock is checked ahead of the insert
            # (celerp/events/engine.py:130) and the insert itself is nested
            # (:139) - so this discards nothing. It is here so that the next
            # entry's commit can never carry a refused entry's half-written work
            # into the books along with its own.
            await session.rollback()
            results.append({"je_id": entity_id, "status": "refused", "detail": exc.detail})

    voided = sum(1 for r in results if r["status"] == "void")
    return {"results": results, "voided": voided, "refused": len(results) - voided}


@router.post("/journal-entries/{entity_id}/void", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/accounting"}, summary="Void a manual journal entry, reversing it in the books.")
async def void_manual_journal_entry(
    entity_id: str,
    payload: ManualJEVoidPayload | None = None,
    company_id: uuid.UUID = Depends(get_current_company_id),
    _: None = require_permission("manage_accounting"),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Void a manual journal entry. The voided entry stays on the record - accounting
    requires the full trail, so entries are never deleted."""
    return await _void_one(
        session, company_id=company_id, actor_id=user.id,
        entity_id=entity_id, reason=payload.reason if payload else None,
        reversal_date=payload.reversal_date if payload else None,
    )


@router.get("/ledger/{account_code}", openapi_extra={"x-celerp-agent": True}, summary="Show one account's postings with its opening balance and running balance.")
async def account_ledger(
    account_code: str,
    date_from: str | None = None,
    date_to: str | None = None,
    contact_id: str | None = None,
    company_id: uuid.UUID = Depends(get_current_company_id),
    _: None = require_permission("view_financial_reports"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Account ledger: posted JE lines for one account, with opening balance,
    running balance, closing balance and source doc links.

    contact_id narrows the account to one party, which is what turns a control
    account into that party's subledger: the receivable filtered to a customer is that
    customer's receivable, and every such line sums back to the control account.
    Lines with no resolvable party are reported under the empty string so a
    filtered view can never quietly exclude them from the account's total.
    """
    _require_date_range(date_from, date_to)
    await _require_contact_filter(session, company_id, contact_id)

    # Fetch account metadata for name + type (sign convention)
    account = (
        await session.execute(
            select(Account).where(Account.company_id == company_id, Account.code == account_code)
        )
    ).scalar_one_or_none()

    posted = await journal_rows(session, company_id)
    base = await _base_currency(session, company_id)

    # Lines are matched by the literal account code, exactly like the trial
    # balance, journal, and general ledger bucket them, so the drilldown always
    # reconciles with the report row it was opened from. Legacy entries posted
    # directly to a parent code appear on the parent's own ledger.
    match_codes = {account_code}

    # A code with no chart entry still has a ledger while the books hold lines
    # for it: the general ledger lists such codes, and a drilldown must open on
    # a row the report just showed. A code the chart and the books both know
    # nothing about is a question about an account that does not exist, and
    # answering it would invent a chart entry the company never created.
    # The scan ignores the date and contact filters on purpose: a filter that
    # matches nothing is an empty period, not a missing account.
    if account is None and not any(
        entry.get("account") in match_codes
        for _, state, _ in posted
        for entry in state.get("entries", [])
    ):
        raise HTTPException(status_code=404, detail=t("settings_accounting.account_not_found"))

    refs = await _je_doc_refs(session, company_id, [je_id for je_id, _, _ in posted])
    survivors = await merge_survivors(session, company_id)

    account_type = account.account_type if account else "unknown"
    debit_normal = _is_debit_normal(account_type)

    def _signed(d: Decimal, c: Decimal) -> Decimal:
        return (d - c) if debit_normal else (c - d)

    # Filter to lines that touch this account, apply date filter
    lines = []
    opening = Decimal(0)
    for je_id, state, ts in posted:
        ref = refs.get(je_id) or {}
        for entry in state.get("entries", []):
            if entry.get("account") not in match_codes:
                continue
            line_contact = _line_party(refs, je_id, entry, survivors)
            if contact_id is not None and line_contact != contact_id:
                continue
            amounts = _line_amounts(entry)
            if amounts is None:
                continue
            # Dateless JEs (ts="") count as pre-period, exactly as the trial
            # balance, journal, and general ledger treat them: excluded once a
            # start date is set, included otherwise.
            if date_from and (not ts or ts < date_from):
                opening = money_total((opening, _signed(amounts[0], amounts[1])))
                continue
            if ts and date_to and ts > date_to:
                continue
            lines.append({
                "date": ts,
                "je_id": je_id,
                "memo": _je_memo(state.get("memo", ""), ref),
                "doc_id": ref.get("doc_id"),
                "doc_ref": ref.get("doc_ref"),
                "contact_id": line_contact,
                "debit": money_text(amounts[0], base),
                "credit": money_text(amounts[1], base),
            })

    # Sort chronologically for running balance
    lines.sort(key=lambda x: x["date"])

    # The running balance continues from what the account already held. Starting
    # a date-filtered view at zero would report a balance that ignores every
    # prior period and never ties to the general ledger's closing figure.
    running = opening
    for line in lines:
        d, c = to_decimal(line["debit"]), to_decimal(line["credit"])
        running = money_total((running, _signed(d, c)))
        line["balance"] = money_text(running, base)

    return {
        "account_code": account_code,
        "account_name": account.name if account else account_code,
        # A8: how each connected company names this account, where that differs.
        "elsewhere": await peer_accounts.elsewhere(session, company_id, account_code, account.name)
        if account else [],
        "account_type": account_type,
        # The sign convention is decided here, once; consumers (UI, CSV) must
        # use this flag rather than re-deriving it from account_type.
        "debit_normal": debit_normal,
        "contact_id": contact_id,
        "date_from": date_from,
        "date_to": date_to,
        "opening_balance": money_text(opening, base),
        "lines": lines,
        "closing_balance": money_text(running, base),
    }


@router.get("/trial-balance", openapi_extra={"x-celerp-agent": True}, summary="Show the trial balance with the debit and credit total of every account.")
async def trial_balance(
    date_from: str | None = None,
    date_to: str | None = None,
    company_id: uuid.UUID = Depends(get_current_company_id),
    _: None = require_permission("view_financial_reports"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Trial balance: one row per account with debit/credit totals.

    Reads posted journal_entry projections. Each journal entry stores
    entries: [{account, debit?, credit?}] in its state.
    """
    _require_date_range(date_from, date_to)
    posted = await journal_rows(session, company_id)
    base = await _base_currency(session, company_id)
    accounts = (
        await session.execute(
            select(Account).where(Account.company_id == company_id).order_by(Account.code)
        )
    ).scalars().all()
    account_map = {a.code: a for a in accounts}

    # Accumulate raw debit/credit per account code
    raw: dict[str, tuple[Decimal, Decimal]] = {}  # code -> (total_debit, total_credit)
    for _, state, ts in posted:
        if date_from and ts < date_from:
            continue
        if date_to and ts > date_to:
            continue
        for entry in state.get("entries", []):
            code = entry.get("account")
            amounts = _line_amounts(entry)
            if not code or amounts is None:
                continue
            d, c = raw.get(code, (Decimal(0), Decimal(0)))
            raw[code] = (d + amounts[0], c + amounts[1])

    lines = []
    total_debit = Decimal(0)
    total_credit = Decimal(0)
    for code in sorted(raw):
        acc = account_map.get(code)
        d, c = raw[code]
        total_debit = money_total((total_debit, d))
        total_credit = money_total((total_credit, c))
        lines.append({
            "code": code,
            "name": acc.name if acc else code,
            "account_type": acc.account_type if acc else "unknown",
            "total_debit": money_text(d, base),
            "total_credit": money_text(c, base),
            "net": money_text(d - c, base),
        })

    return {
        "date_from": date_from,
        "date_to": date_to,
        "lines": lines,
        "total_debit": money_text(total_debit, base),
        "total_credit": money_text(total_credit, base),
        "balanced": abs(total_debit - total_credit) < Decimal("0.01"),
    }


@router.get("/general-ledger", openapi_extra={"x-celerp-agent": True}, summary="Show each account's opening balance, debits, credits and closing balance for a period.")
async def general_ledger(
    date_from: str | None = None,
    date_to: str | None = None,
    include_lines: bool = False,
    contact_id: str | None = None,
    company_id: uuid.UUID = Depends(get_current_company_id),
    _: None = require_permission("view_financial_reports"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """General ledger summary: opening balance, period debits/credits, and closing
    balance per account. Balances are signed by the account's normal side,
    matching the per-account ledger's running balance. Detail rows live at
    /ledger/{code}.

    contact_id narrows every account to one party, the same filter and the same
    party resolution the account ledger drills down with, so the report and the
    drilldown always show the same figure. Lines with no resolvable party are
    reported under the empty string, so the per-party views plus that one add
    back up to the unfiltered report.
    """
    _require_date_range(date_from, date_to)
    await _require_contact_filter(session, company_id, contact_id)
    posted = await journal_rows(session, company_id)
    base = await _base_currency(session, company_id)
    # The party filter resolves every entry before the scan; unfiltered runs
    # never pay for the doc lookup.
    party_refs = (
        await _je_doc_refs(session, company_id, [je_id for je_id, _, _ in posted])
        if contact_id is not None else {}
    )
    survivors = await merge_survivors(session, company_id) if contact_id is not None else {}
    accounts = (
        await session.execute(
            select(Account).where(Account.company_id == company_id)
        )
    ).scalars().all()
    account_map = {a.code: a for a in accounts}

    opening_raw: dict[str, Decimal] = {}
    period_debit: dict[str, Decimal] = {}
    period_credit: dict[str, Decimal] = {}
    detail: dict[str, list] = {}
    detail_jes: set[str] = set()
    for je_id, state, ts in posted:
        for entry in state.get("entries", []):
            code = entry.get("account")
            amounts = _line_amounts(entry)
            if not code or amounts is None:
                continue
            if contact_id is not None and _line_party(party_refs, je_id, entry, survivors) != contact_id:
                continue
            d, c = amounts
            if date_from and ts < date_from:
                opening_raw[code] = opening_raw.get(code, Decimal(0)) + d - c
                continue
            if date_to and ts > date_to:
                continue
            period_debit[code] = money_total((period_debit.get(code, Decimal(0)), d))
            period_credit[code] = money_total((period_credit.get(code, Decimal(0)), c))
            if include_lines:
                detail.setdefault(code, []).append({
                    "date": ts, "je_id": je_id, "memo": state.get("memo", ""),
                    "debit": money_text(d, base), "credit": money_text(c, base),
                })
                detail_jes.add(je_id)

    detail_refs: dict[str, dict] = {}
    if include_lines and detail_jes:
        detail_refs = await _je_doc_refs(session, company_id, sorted(detail_jes))
        for rows_for_code in detail.values():
            rows_for_code.sort(key=lambda l: l["date"])
            for line in rows_for_code:
                ref = detail_refs.get(line["je_id"]) or {}
                line["source_ref"] = ref.get("doc_ref")
                line["memo"] = _je_memo(line["memo"], ref)

    rows_out = []
    tot_debit = tot_credit = Decimal(0)
    raw_closing_total = Decimal(0)
    # Sorted by account code: stable across replays, unlike dict encounter order.
    for code in sorted(set(opening_raw) | set(period_debit) | set(period_credit)):
        opening = opening_raw.get(code, Decimal(0))
        d = period_debit.get(code, Decimal(0))
        c = period_credit.get(code, Decimal(0))
        if opening == 0 and d == 0 and c == 0:
            continue
        acc = account_map.get(code)
        account_type = acc.account_type if acc else "unknown"
        debit_normal = _is_debit_normal(account_type)
        raw_closing = opening + d - c
        raw_closing_total = money_total((raw_closing_total, raw_closing))
        signed_opening = opening if debit_normal else -opening
        signed_closing = raw_closing if debit_normal else -raw_closing
        tot_debit = money_total((tot_debit, d))
        tot_credit = money_total((tot_credit, c))
        row_out = {
            "code": code,
            "name": acc.name if acc else code,
            "account_type": account_type,
            # The sign convention is decided here, once; consumers (UI, CSV)
            # must use this flag rather than re-deriving it from account_type.
            "debit_normal": debit_normal,
            "opening": money_text(signed_opening, base),
            "debit": money_text(d, base),
            "credit": money_text(c, base),
            "closing": money_text(signed_closing, base),
        }
        if include_lines:
            row_out["lines"] = detail.get(code, [])
        rows_out.append(row_out)

    return {
        "date_from": date_from,
        "date_to": date_to,
        "contact_id": contact_id,
        "rows": rows_out,
        "totals": {
            "debit": money_text(tot_debit, base),
            "credit": money_text(tot_credit, base),
        },
        "balanced": abs(raw_closing_total) < Decimal("0.01"),
    }


@router.get("/pnl", openapi_extra={"x-celerp-agent": True}, summary="Show the profit and loss statement for a period.")
async def profit_and_loss(
    date_from: str | None = None,
    date_to: str | None = None,
    company_id: uuid.UUID = Depends(get_current_company_id), _: None = require_permission("view_financial_reports"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Profit and Loss statement for the period.

    Revenue accounts (4xxx) = credit-normal -> positive net credit = revenue.
    COGS accounts (5xxx) = debit-normal -> positive net debit = cost.
    Expense accounts (6xxx) = debit-normal -> positive net debit = expense.
    """
    _require_date_range(date_from, date_to)
    posted = await journal_rows(session, company_id)
    base = await _base_currency(session, company_id)
    accounts = (
        await session.execute(
            select(Account).where(Account.company_id == company_id).order_by(Account.code)
        )
    ).scalars().all()
    account_map = {a.code: a for a in accounts}

    balances = _build_balances(posted, date_from, date_to)

    def _section(types: list[str]) -> tuple[list[dict], Decimal]:
        """The section's account lines and their exact total."""
        lines, amounts = [], []
        for code in sorted(balances):
            acc = account_map.get(code)
            if not acc or acc.account_type not in types:
                continue
            net = balances[code]
            # Revenue is credit-normal: net = debit - credit, so revenue = -net
            amount = -net if acc.account_type == "revenue" else net
            amounts.append(amount)
            lines.append({"code": code, "name": acc.name, "account_type": acc.account_type, "amount": money_text(amount, base)})
        return lines, money_total(amounts)

    revenue_lines, total_revenue = _section(["revenue"])
    cogs_lines, total_cogs = _section(["cogs"])
    expense_lines, total_expenses = _section(["expense"])
    gross_profit = total_revenue - total_cogs

    return {
        "date_from": date_from,
        "date_to": date_to,
        "revenue": {"lines": revenue_lines, "total": money_text(total_revenue, base)},
        "cogs": {"lines": cogs_lines, "total": money_text(total_cogs, base)},
        "gross_profit": money_text(gross_profit, base),
        "expenses": {"lines": expense_lines, "total": money_text(total_expenses, base)},
        "net_profit": money_text(gross_profit - total_expenses, base),
    }


@router.get("/balance-sheet", openapi_extra={"x-celerp-agent": True}, summary="Show the balance sheet on a date.")
async def balance_sheet(
    as_of: str | None = None,
    company_id: uuid.UUID = Depends(get_current_company_id),
    _: None = require_permission("view_financial_reports"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Balance sheet as of a given date (default: all posted entries to date). Read only:
    stock the books do not carry is reported by the books check (stock_on_books), never
    booked here."""
    _require_iso_date(as_of, t("acct.field_as_of_date"))

    posted = await journal_rows(session, company_id)
    base = await _base_currency(session, company_id)
    accounts = (
        await session.execute(
            select(Account).where(Account.company_id == company_id).order_by(Account.code)
        )
    ).scalars().all()

    # Balance sheet uses all entries up to as_of
    balances = _build_balances(posted, date_from=None, date_to=as_of)

    def _section(types: set[str], credit_normal: bool) -> tuple[list[dict], Decimal]:
        return account_tree_lines(accounts, balances, types, credit_normal=credit_normal, currency=base)

    asset_lines, total_assets = _section({"asset"}, credit_normal=False)
    liability_lines, total_liabilities = _section({"liability"}, credit_normal=True)
    equity_lines, total_equity = _section({"equity"}, credit_normal=True)

    # Net income not yet closed to the retained earnings account (all revenue - COGS -
    # expenses since the last year-end close). This equals Assets - Liabilities -
    # explicit Equity by the accounting equation. It is named apart from the retained
    # earnings account, which has its own line once a year has been closed into it.
    unclosed_income = total_assets - total_liabilities - total_equity
    if unclosed_income:
        equity_lines.append({
            "code": "RE",
            "name": "Net income not yet closed",
            "account_type": "equity",
            "amount": money_text(unclosed_income, base),
            "synthetic": True,
            "href_pnl": True,
        })
        total_equity = money_total((total_equity, unclosed_income))

    total_l_e = total_liabilities + total_equity

    return {
        "as_of": as_of,
        "assets": {"lines": asset_lines, "total": money_text(total_assets, base)},
        "liabilities": {"lines": liability_lines, "total": money_text(total_liabilities, base)},
        "equity": {"lines": equity_lines, "total": money_text(total_equity, base)},
        "total_liabilities_equity": money_text(total_l_e, base),
        "balanced": total_assets == total_l_e,
    }


# The opening balance tie-out's checks, in reading order, with the document types each
# one reads. Goods are the goods a bill billed and had not received; a purchase order's
# received goods are opening stock, so an order counts in payables only.
_TIE_OUT_CHECKS: tuple[tuple[str, frozenset[str]], ...] = (
    ("goods", frozenset({"bill"})),
    ("payables", frozenset({"bill", "purchase_order"})),
    ("receivables", frozenset({"invoice", "credit_note"})),
)


def _tie_out_check(key: str, ledger: Decimal, documents: list[tuple], base: str,
                   statuses: dict[str, str], by_account: list[dict] | None = None) -> dict:
    """One row of the tie-out. documents: (OpeningHeld, amount in its currency or None,
    amount in base) per document the check expects. The difference is ledger - expected,
    matched within half a base minor unit per foreign-currency document (each conversion
    rounds once), exactly for the rest."""
    expected = money_total(b for _, _, b in documents)
    difference = round_money(ledger - expected, base)
    foreign = sum(1 for h, _, _ in documents if h.currency != base)
    tolerance = foreign * Decimal("0.5") * Decimal(10) ** -currency_dp(base)
    by_currency: dict[str, Decimal] = {}
    for h, amount, _ in documents:
        if amount is not None:
            by_currency[h.currency] = by_currency.get(h.currency, Decimal(0)) + amount
    return {
        "key": key,
        "label_key": f"opening_tie_out.{key}",
        "ledger": money_text(ledger, base),
        "expected": money_text(expected, base),
        "difference": money_text(difference, base),
        "tolerance": float(tolerance),
        "matches": abs(difference) <= tolerance,
        "by_account": by_account,
        "by_currency": {cur: money_text(v, cur) for cur, v in sorted(by_currency.items())},
        "documents": [{
            "doc_id": h.doc_id, "doc_type": h.doc_type, "number": h.doc_number, "date": h.date,
            "currency": h.currency, "amount": None if amount is None else money_text(amount, h.currency),
            "base_amount": money_text(b, base), "status": statuses.get(h.doc_id, ""),
        } for h, amount, b in sorted(documents, key=lambda d: (d[0].date, d[0].doc_number), reverse=True)],
    }


@router.get("/opening-tie-out", openapi_extra={"x-celerp-agent": True}, summary="Compare the documents imported as opening balances with what the ledger holds for them.")
async def opening_tie_out(
    company_id: uuid.UUID = Depends(get_current_company_id),
    _: None = require_permission("view_financial_reports"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """The documents imported as already in the opening balances against what the ledger
    holds on the opening balance date. Read only: a difference is a fact to explain, never
    corrected here.

    The ledger side is the posted lines dated on or before the opening balance date (an
    undated line counts, as in every report): per goods account a bill holds, and the whole
    payables and receivables controls by the role each line was posted for, as the
    statements read them. The documents side is each document's import snapshot, which is
    what the file said was open at cutover. With no opening balance date there is nothing
    to compare to, so no checks."""
    from celerp.models.company import Company
    from celerp.services.auto_je import opening_held_documents

    company = await session.get(Company, company_id)
    as_of = ((company.settings or {}) if company else {}).get("opening_balance_date") or None
    base = await _base_currency(session, company_id)
    if not as_of:
        return {"as_of": None, "base_currency": base, "checks": []}
    held = await opening_held_documents(session, company_id)
    settings = await current_settings(session, company_id)
    goods_accounts = {code for h in held for code in h.goods_by_account}
    ledger_goods = {code: Decimal(0) for code in goods_accounts}
    payable = receivable = Decimal(0)
    for _je_id, state, ts in await journal_rows(session, company_id):
        if ts and ts > as_of:
            continue
        for entry in state.get("entries", []):
            amounts = _line_amounts(entry)
            if amounts is None:
                continue
            net = amounts[0] - amounts[1]
            if entry.get("account") in goods_accounts:
                ledger_goods[entry["account"]] = money_total((ledger_goods[entry["account"]], net))
            roles = line_roles(settings, entry)
            if AccountRole.PAYABLE.value in roles:
                payable = money_total((payable, to_decimal(net).copy_negate()))
            if AccountRole.RECEIVABLE.value in roles:
                receivable = money_total((receivable, net))

    ids = sorted(h.doc_id for h in held)
    statuses = {row.entity_id: str(row.state.get("status") or "") for row in (await session.execute(
        select(Projection).where(Projection.company_id == company_id, Projection.entity_id.in_(ids))
    )).scalars()} if ids else {}
    of = {key: [h for h in held if h.doc_type in types] for key, types in _TIE_OUT_CHECKS}
    expected_goods = {code: money_total(h.goods_by_account.get(code, Decimal(0)) for h in of["goods"])
                      for code in sorted(goods_accounts)}
    by_account = [{
        "account": code,
        "ledger": money_text(ledger_goods[code], base),
        "expected": money_text(expected_goods[code], base),
        "difference": money_text(ledger_goods[code] - expected_goods[code], base),
    } for code in sorted(goods_accounts)]
    # Goods are only ever booked in base, so a goods document has no amount in its own currency.
    goods = [(h, None, money_total(h.goods_by_account.values())) for h in of["goods"] if h.goods_by_account]

    def owed(key: str) -> list[tuple]:
        return [(h, h.amount, h.base_amount) for h in of[key]]

    return {"as_of": as_of, "base_currency": base, "checks": [
        _tie_out_check("goods", money_total(ledger_goods.values()), goods, base, statuses, by_account),
        _tie_out_check("payables", payable, owed("payables"), base, statuses),
        _tie_out_check("receivables", receivable, owed("receivables"), base, statuses),
    ]}


# The control accounts a party's balance lives on: receivable and payable. A
# statement is the lines posted to them filtered to one party, which is what makes
# the statements sum back to the balance sheet. A line is a control line by the role
# it was posted for, or for an older line, by the accounts that have served the
# role, so a statement keeps its history when the company changes the account.
_CONTROL_ROLES = frozenset({AccountRole.RECEIVABLE.value, AccountRole.PAYABLE.value})


@router.get("/soa/{contact_id}", openapi_extra={"x-celerp-agent": True}, summary="Show the statement of account of one customer or vendor with a running balance.")
async def statement_of_account(
    contact_id: str,
    date_from: str | None = None,
    date_to: str | None = None,
    company_id: uuid.UUID = Depends(get_current_company_id),
    _: None = require_permission("view_financial_reports"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Statement of account for one contact: opening balance, dated rows with a
    running balance, closing balance.

    The statement is the receivable and payable control accounts filtered to one
    party, so every customer's statement plus the unattributed bucket sums back
    to the control account and the balance sheet, by construction rather than by
    coincidence. Reading the ledger is also what puts a manual adjustment,
    write-off or opening conversion on the party's statement: anything posted to
    a control account for them shows up, whether a document caused it or a person
    typed it.

    Amounts are the posted figures, which are stored in base currency at each
    entry's own date, so a mixed-currency party reads on one statement with no
    rate applied here. Only posted entries count; drafts and voids never post.

    The sign convention is the party's net position, debits positive: what a
    customer owes reads positive, what the company owes a supplier reads
    negative, and a party that is both nets to one figure.
    """
    _require_date_range(date_from, date_to)
    contact_row = await _require_contact(session, company_id, contact_id)
    # Merge tombstones carry both deleted and merged_into, so the merge check
    # must come first or merged contacts would 404 instead of redirecting.
    survivors = await merge_survivors(session, company_id)
    if contact_id in survivors:
        # Bookmarked statements land on the surviving contact.
        return {"merged_into": survivors[contact_id]}
    if contact_row.state.get("deleted"):
        raise HTTPException(status_code=404, detail=t("acct.err_contact_pick"))

    base = await _base_currency(session, company_id)
    settings = await current_settings(session, company_id)
    posted = await journal_rows(session, company_id)
    refs = await _je_doc_refs(session, company_id, [je_id for je_id, _, _ in posted])

    # (date, je_id, seq, line) so same-day entries keep the order they were
    # posted in and a replay reads the same way twice.
    events: list[tuple[str, str, int, dict]] = []
    for je_id, state, ts in posted:
        ref = refs.get(je_id) or {}
        for seq, entry in enumerate(state.get("entries", [])):
            if not _CONTROL_ROLES.intersection(line_roles(settings, entry)):
                continue
            if _line_party(refs, je_id, entry, survivors) != contact_id:
                continue
            amounts = _line_amounts(entry)
            if amounts is None:
                continue
            events.append((ts, je_id, seq, {
                "date": ts,
                "je_id": je_id,
                "doc_id": ref.get("doc_id"),
                "doc_ref": ref.get("doc_ref") or state.get("memo", ""),
                "kind": _statement_kind(ref),
                "debit": money_text(amounts[0], base),
                "credit": money_text(amounts[1], base),
                "_net": money_total((amounts[0], amounts[1].copy_negate())),
            }))

    # Ascending: a statement's running balance reads down the page.
    events.sort(key=lambda e: (e[0], e[1], e[2]))

    opening = Decimal(0)
    in_range = []
    for date, _je_id, _seq, line in events:
        # Dateless entries count as pre-period, exactly as every other report
        # treats them, so a statement can never disagree with the ledger it is
        # a slice of.
        if date_from and (not date or date < date_from):
            opening = money_total((opening, line["_net"]))
            continue
        if date and date_to and date > date_to:
            continue
        in_range.append(line)

    running = opening
    rows_out = []
    for line in in_range:
        running = money_total((running, line.pop("_net")))
        line["balance"] = money_text(running, base)
        rows_out.append(line)

    cstate = contact_row.state
    return {
        "contact": {
            "id": contact_id,
            "name": cstate.get("name") or contact_id,
            "type": cstate.get("contact_type") or "customer",
        },
        "date_from": date_from,
        "date_to": date_to,
        "opening_balance": money_text(opening, base),
        "rows": rows_out,
        "closing_balance": money_text(running, base),
    }


# ---------------------------------------------------------------------------
# Bank Accounts CRUD
# ---------------------------------------------------------------------------

_BANK_TYPES = frozenset({"checking", "savings", "credit_card", "cash"})


class BankAccountCreate(BaseModel):
    bank_name: stored_text(BankAccount.bank_name)
    account_number: stored_text(BankAccount.account_number) = ""  # a cash box, or a bank read from a statement that prints none
    bank_type: stored_text(BankAccount.bank_type)  # checking|savings|credit_card|cash
    currency: stored_text(BankAccount.currency)
    opening_balance: FiniteFloat = 0.0
    # The day the opening balance stands on; the company's today when not given.
    opening_date: date | None = None
    # Converts an opening balance in another currency than the books' into them.
    rate: PositiveFloat | None = None
    account_code: str | None = None  # optional override; auto-assigned if None


class BankAccountPatch(BaseModel):
    bank_name: stored_text(BankAccount.bank_name) | None = None
    account_number: stored_text(BankAccount.account_number) | None = None
    bank_type: stored_text(BankAccount.bank_type) | None = None
    currency: stored_text(BankAccount.currency) | None = None
    # The currency goes to every bank account on the same ledger account at once, or to none.
    together: bool = False
    is_active: bool | None = None


def _bank_to_dict(b: BankAccount) -> dict:
    return {
        "id": str(b.id),
        "chart_account_code": b.chart_account_code,
        "bank_name": b.bank_name,
        "account_number": b.account_number,
        "bank_type": b.bank_type,
        "currency": b.currency,
        "opening_balance": money_text(b.opening_balance, b.currency),
        "is_active": b.is_active,
        "created_at": b.created_at.isoformat(),
    }


def _opening_je_id(bank_id: uuid.UUID) -> str:
    """The journal entry that carries a bank account's opening balance.

    Written when the account is created and read by the health check below, from
    this one place, so the two can never disagree about which entry backs which
    opening balance.
    """
    return f"je:opening:{bank_id}"


async def _bank_dicts(
    session: AsyncSession, company_id: uuid.UUID, banks: list[BankAccount],
) -> list[dict]:
    """Bank accounts with their balance and the health of their opening balance.

    The balance is the ledger's, and only the ledger's, in the account's own currency
    and read line by line exactly as its reconciliation reads it (``_bank_line_amounts``),
    so the two always agree. A line with no amount in the account's currency makes the
    balance unknown (None) rather than a books-currency figure under the account's
    currency. Creating an account with an opening balance posts that balance as a
    journal entry, so adding the column on top of the entries would count it twice. An
    opening balance with no entry behind it is reported as `opening_unbacked` rather
    than folded back into the figure, which would put the bank screen back out of step
    with the books.
    """
    rows = await journal_rows(session, company_id)
    posted_ids = {je_id for je_id, _state, _ts in rows}
    base = await _base_currency(session, company_id)
    peers = await bank_peers(session, company_id)
    names = {bank_id: name for bank_id, name in (await session.execute(
        select(BankAccount.id, BankAccount.bank_name).where(BankAccount.company_id == company_id))).all()}
    out = []
    for b in banks:
        lines = _bank_lines(rows, b, base, peers)
        net = bank_balance(b, base, lines)
        d = _bank_to_dict(b)
        d["balance"] = None if net is None else money_text(net, b.currency)
        d["opening_unbacked"] = bool(b.opening_balance) and _opening_je_id(b.id) not in posted_ids
        d["relabel_to"] = _mislabelled_as(b, base, lines)
        d["shares_with"] = sorted(names[i] for i, _ in peers.get(b.chart_account_code, []) if i != b.id)
        d["books_currency"] = base
        out.append(d)
    return out


def bank_balance(bank: BankAccount, base: str, lines: list[tuple[str, dict]]) -> Decimal | None:
    """*bank*'s balance in its own currency over its *lines* (``_bank_lines``), each read by
    ``_bank_line_amounts``; None when a line has no amount in that currency."""
    nets = []
    for je_id, entry in lines:
        amounts = _bank_line_amounts(bank, base, je_id, entry)
        if amounts is None:
            return None
        nets.append(money_net(amounts[0], amounts[1]))
    return money_total(nets, bank.currency)


async def _company_bank(
    session: AsyncSession, company_id: uuid.UUID, bank_id: uuid.UUID, *, for_update: bool = False,
) -> BankAccount:
    """The company's bank account *bank_id*, read again as committed and row-locked when
    *for_update*; 404 when the company has no such account."""
    query = select(BankAccount).where(BankAccount.id == bank_id, BankAccount.company_id == company_id)
    if for_update:
        query = query.with_for_update(key_share=True).execution_options(populate_existing=True)
    bank = (await session.execute(query)).scalar_one_or_none()
    if not bank:
        raise HTTPException(status_code=404, detail=catalog_refusal("acct.err_bank_account_not_found"))
    return bank


@router.get(
    "/bank-accounts",
    summary="List the company's bank accounts with their balances.",
    openapi_extra={"x-celerp-agent": True},
)
async def list_bank_accounts(
    include_inactive: bool = False,
    company_id: uuid.UUID = Depends(get_current_company_id),
    session: AsyncSession = Depends(get_session),
    _: None = require_permission("manage_accounting"),
) -> dict:
    q = select(BankAccount).where(BankAccount.company_id == company_id)
    if not include_inactive:
        q = q.where(BankAccount.is_active.is_(True))
    q = q.order_by(BankAccount.created_at)
    rows = (await session.execute(q)).scalars().all()
    items = await _bank_dicts(session, company_id, list(rows))
    return {"items": items, "total": len(items)}


@router.get("/bank-accounts/{bank_id}", openapi_extra={"x-celerp-agent": True}, summary="Read one bank account in full.")
async def get_bank_account(
    bank_id: uuid.UUID,
    company_id: uuid.UUID = Depends(get_current_company_id),
    session: AsyncSession = Depends(get_session),
    _: None = require_permission("manage_accounting"),
) -> dict:
    b = await _company_bank(session, company_id, bank_id)
    return (await _bank_dicts(session, company_id, [b]))[0]


@router.get("/bank-accounts/{bank_id}/reconciliations", openapi_extra={"x-celerp-agent": True}, summary="List every reconciliation of one bank account, newest statement first.")
async def list_bank_reconciliations(
    bank_id: uuid.UUID,
    company_id: uuid.UUID = Depends(get_current_company_id),
    session: AsyncSession = Depends(get_session),
    _: None = require_permission("manage_accounting"),
) -> dict:
    """Every reconciliation of one bank account, newest statement date first."""
    bank = await _company_bank(session, company_id, bank_id)
    rows = (await session.execute(
        select(ReconciliationSession)
        .where(ReconciliationSession.company_id == company_id, ReconciliationSession.bank_account_id == bank.id)
        .order_by(ReconciliationSession.statement_date.desc(), ReconciliationSession.created_at.desc())
    )).scalars().all()
    all_entries = await _je_entries_for_account(session, company_id, bank)
    items = [{**_recon_to_dict(r, bank.currency), **_review_fields(r, bank, all_entries)} for r in rows]
    return {"items": items, "total": len(items)}


async def post_opening(session: AsyncSession, company_id: uuid.UUID, actor_id, bank: BankAccount, je_id: str,
                       amount: Decimal, when: str, rate: Decimal | None, memo: str) -> None:
    """Post ``amount`` onto the bank against equity (the retained earnings account) as
    entry ``je_id`` dated ``when``: the opening balance, or a later change to it."""
    await refuse_mislabelled_bank(session, company_id, bank)
    base = await _base_currency(session, company_id)
    retained = await resolve(session, company_id, AccountRole.RETAINED_EARNINGS)
    entries = _bank_entries(bank, base, rate, [({"account": retained}, abs(amount))], inflow=amount > 0)
    for event_type, data, suffix in (("acc.journal_entry.created", {"memo": memo, "ts": when, "entries": entries}, "c"),
                                     ("acc.journal_entry.posted", {"ts": when}, "p")):
        await emit_event(session, company_id=company_id, entity_id=je_id, entity_type="journal_entry",
                         event_type=event_type, data=data, actor_id=actor_id, location_id=None,
                         source="bank_account_opening", idempotency_key=f"{je_id}:{suffix}",
                         metadata_={"bank_account_id": str(bank.id)} if suffix == "c" else {})


async def add_bank(session: AsyncSession, company_id: uuid.UUID, actor_id, payload: BankAccountCreate) -> BankAccount:
    """Add a bank account and post its opening balance; the caller commits (a statement
    import adds its bank in the same transaction as its statements)."""
    await hold_fund_ledger(session, company_id)  # before any row lock: its opening balance posts
    if payload.bank_type not in _BANK_TYPES:
        raise HTTPException(status_code=422, detail=t("acct.err_bank_type", types=_enum_labels("bank_type", sorted(_BANK_TYPES))))
    currency = payload.currency.upper()
    if currency not in CURRENCY_CODES:
        raise HTTPException(status_code=422, detail=t("acct.err_currency_unknown", currency=payload.currency))

    opening_balance = money_value(payload.opening_balance, currency, zero_ok=True)
    opening = bool(opening_balance)
    base = await _base_currency(session, company_id)
    cash_header = await resolve(session, company_id, AccountRole.CASH_AND_EQUIVALENTS)
    # Resolve or auto-assign chart account code
    code = (
        checked_account_code(payload.account_code) if (payload.account_code or "").strip()
        else await import_service.next_bank_account_code(session, company_id, cash_header)
    )

    bank = await import_service.add_bank_account(
        session, company_id,
        code=code,
        parent_code=cash_header,
        account_name=f"{payload.bank_name} ({payload.bank_type.replace('_', ' ').title()})",
        bank_name=payload.bank_name,
        account_number=payload.account_number,
        bank_type=payload.bank_type,
        currency=currency,
        opening_balance=opening_balance,
    )

    if opening:
        if payload.opening_date is not None:
            when = payload.opening_date.isoformat()
        else:   # the balance is as of the company's today, in its own timezone
            from celerp.models.company import Company
            from celerp.services.business_time import business_date_at
            company = await session.get(Company, company_id)
            when = business_date_at(datetime.now(timezone.utc), (company.settings or {}).get("timezone"))
        await post_opening(session, company_id, actor_id, bank, _opening_je_id(bank.id), opening_balance,
                           when, _bank_rate(bank, base, payload.rate), f"Opening balance for {payload.bank_name}")

    return bank


@router.post("/bank-accounts", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/accounting"}, summary="Add a new bank account, with its name, currency and ledger account.")
async def create_bank_account(
    payload: BankAccountCreate,
    company_id: uuid.UUID = Depends(get_current_company_id),
    _: None = require_permission("manage_accounting"),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    bank = await add_bank(session, company_id, user.id, payload)
    await session.commit()
    return (await _bank_dicts(session, company_id, [bank]))[0]


def _carries_foreign_amount(entry: dict, base: str) -> bool:
    """Whether a journal line carries an amount in a currency other than the books'. A line
    naming the books' own currency is a books-currency line, as the journal boundary reads it."""
    return (entry.get("fx_currency") or base).upper() != base and bool(entry.get("fx_debit") or entry.get("fx_credit"))


def _moves_on_bank(lines: list[dict], read, base: str) -> list[dict]:
    """Of one entry's *lines* on a bank's ledger account, those that move the bank. *read*
    gives a line's amounts in the bank's currency (None: the bank cannot read it). Lines the
    bank cannot read that are all in the books' currency and net to zero there between them
    change nothing the bank holds (money moved between funds on the one account), so they are
    left out. Any other unread line stays, for the caller to refuse or show as unknown: one
    carrying an amount in a further currency moves money the bank cannot weigh, whatever its
    books' figures add up to."""
    unread = [line for line in lines if read(line) is None]
    if (unread and not any(_carries_foreign_amount(line, base) for line in unread)
            and money_total(d - c for d, c in map(_line_amounts, unread)) == 0):
        return [line for line in lines if read(line) is not None]
    return lines


BankPeers = dict[str, list[tuple[uuid.UUID, str]]]


async def bank_peers(session: AsyncSession, company_id: uuid.UUID) -> BankPeers:
    """``(id, currency)`` of every bank account, archived or not, by its ledger account, in
    currency order."""
    peers: BankPeers = {}
    for bank_id, code, currency in (await session.execute(
        select(BankAccount.id, BankAccount.chart_account_code, BankAccount.currency)
        .where(BankAccount.company_id == company_id).order_by(BankAccount.currency, BankAccount.id)
    )).all():
        peers.setdefault(code, []).append((bank_id, currency))
    return peers


def line_readers(je_id: str, line: dict, peers: list[tuple[uuid.UUID, str]], base: str) -> tuple[str, ...]:
    """The currencies of the bank accounts on a ledger account (*peers*, ``(id, currency)`` of
    every one on it) that read a line on it in entry *je_id*. A bank kept in the books'
    currency reads every line on its ledger account, as every release has, so what its
    completed reconciliations counted never changes. A bank in another currency reads its own
    opening entry and the lines stating its currency (a foreign amount's, else the books'); a
    line stating a currency no bank on it is kept in is read by every bank, or by none that
    can. Where the banks on an account share one currency, as every bank writer keeps them,
    every bank on it reads every line; on an account an older release left shared by banks in
    two currencies, a foreign bank holds only the lines that are its own."""
    currencies = tuple(dict.fromkeys(currency for _, currency in peers))
    owner = next((currency for bank_id, currency in peers if je_id == _opening_je_id(bank_id)), None)
    if owner is None:
        stated = line["fx_currency"].upper() if _carries_foreign_amount(line, base) else base
        owner = stated if stated in currencies else None
    if owner is None:
        return currencies
    return tuple(dict.fromkeys([owner, *([base] if base in currencies else [])]))


def _bank_lines(rows: list, bank: BankAccount, base: str, peers: BankPeers) -> list[tuple[str, dict]]:
    """(entry id, line) of every posted line on the account's ledger account that is the
    bank reads (``line_readers``, *peers* from ``bank_peers``) and moves it (``_moves_on_bank``)."""
    code = bank.chart_account_code
    return [(je_id, entry) for je_id, state, _ts in rows for entry in _moves_on_bank(
        [e for e in state.get("entries", []) if e.get("account") == code and _line_amounts(e) is not None
         and bank.currency in line_readers(je_id, e, peers.get(code, []), base)],
        lambda e, je_id=je_id: _bank_line_amounts(bank, base, je_id, e), base)]


def _relabel_to(bank: BankAccount, base: str, lines: list[tuple[str, dict]]) -> str | None:
    """The currency the account can be corrected to: one labelled in another currency
    than the books', whose postings carry books-currency amounts only, reads none of
    them, and setting it to the books' currency makes every one readable."""
    return base if bank.currency != base and not any(_carries_foreign_amount(e, base) for _, e in lines) else None


def _mislabelled_as(bank: BankAccount, base: str, lines: list[tuple[str, dict]]) -> str | None:
    """The correction the account's entries call for (``_relabel_to``). An account with no
    entries, or with only its opening balance (read as the figure typed for it in the
    account's currency, ``_bank_line_amounts``), has nothing that disagrees with its label, so
    none is called for."""
    opening = _opening_je_id(bank.id)
    return _relabel_to(bank, base, lines) if any(je_id != opening for je_id, _ in lines) else None


async def refuse_mislabelled_bank(session: AsyncSession, company_id: uuid.UUID, bank: BankAccount) -> None:
    """Refuse a write that imports onto or posts from *bank* while its label and its entries
    disagree (``_mislabelled_as``): every amount on it would be read in the wrong currency, so
    nothing goes through until the account is set to the books' currency. Every journal change
    meets it at the journal boundary (``recon_guard.guard_journal_change``). A transfer and an
    opening balance call it first too, before they ask for an exchange rate the correction makes
    moot, and a statement import and its decisions, which read the account's lines without
    posting, call it themselves."""
    base = await _base_currency(session, company_id)
    if bank.currency == base:
        return
    lines = _bank_lines(await journal_rows(session, company_id, account=bank.chart_account_code), bank, base,
                        await bank_peers(session, company_id))
    relabel = _mislabelled_as(bank, base, lines)
    if relabel:
        raise HTTPException(status_code=422, detail=catalog_refusal(
            "acct.err_bank_mislabelled", currency=bank.currency, base=relabel))


async def set_bank_currency(session: AsyncSession, company_id: uuid.UUID, bank: BankAccount, target: str,
                            *, together: bool = False) -> str | dict | None:
    """Keep *bank* in *target*, or say why it can't be (the refusal, nothing written,
    ``_currency_change``). *together*: every bank account on its ledger account in one action,
    each judged against the others as they will be before any is changed, so banks an older
    release left labelled so that each blocks the other's correction are corrected, and the
    correction undone, at once."""
    banks = [bank]
    if together:
        banks += [b for b in await banks_on(session, company_id, bank.chart_account_code, lock=True) if b.id != bank.id]
    judged = {b.id: target for b in banks} if together else None
    changes = []
    for b in banks:
        refused, relabelled_from = await _currency_change(session, company_id, b, target, judged)
        if refused:
            return refused
        changes.append((b, relabelled_from))
    for b, relabelled_from in changes:
        if b.currency != target:
            b.currency, b.relabelled_from = target, relabelled_from
    return None


async def _currency_change(session: AsyncSession, company_id: uuid.UUID, bank: BankAccount, target: str,
                           together: dict[uuid.UUID, str] | None = None) -> tuple[str | dict | None, str | None]:
    """Whether *bank* may be kept in *target*: (the refusal, None) or (None, the label it
    corrects, kept to undo the correction). Nothing is written.

    Every writer of an existing account's currency comes here, under the company lock and
    the account's row lock. No currency goes that another bank account on the same ledger
    account is not kept in (``bank_currency_refusal``; *together*, the currency of each bank
    changed in the same action, ``set_bank_currency``). Before the account has any
    history (a posted line or a reconciliation session) any currency goes. After, the label is
    what its entries and statements are read in, so the only changes are the correction
    ``_relabel_to`` names and its undo (back to the label it corrected, while the entries still
    carry books-currency amounts only), and neither while a completed reconciliation of the
    account would be read again in another currency. A correction or undo the other banks on
    the ledger account block, alone, is refused naming the way out: change them together."""
    if target == bank.currency:
        return None, bank.relabelled_from
    base = await _base_currency(session, company_id)
    lines = _bank_lines(await journal_rows(session, company_id, account=bank.chart_account_code), bank, base,
                        await bank_peers(session, company_id))
    correction = target == _relabel_to(bank, base, lines)
    undo = (bank.currency == base and target == bank.relabelled_from
            and not any(_carries_foreign_amount(e, base) for _, e in lines))
    shared = await bank_currency_refusal(session, company_id, bank.chart_account_code, bank.bank_name, target,
                                         bank.id, together)
    if shared:
        if together is None and (correction or undo):
            return catalog_refusal("acct.err_bank_code_change_together", account=bank.chart_account_code, currency=target,
                                   together=catalog_refusal("settings_accounting.bank_currency_together"),
                                   banks=", ".join(f"{b.bank_name} ({b.currency})" for b in await banks_on(
                                       session, company_id, bank.chart_account_code))), None
        return shared, None
    statuses = set((await session.execute(select(ReconciliationSession.status).where(
        ReconciliationSession.company_id == company_id, ReconciliationSession.bank_account_id == bank.id,
    ))).scalars())
    relabelled_from = None
    if lines or statuses:
        if not (correction or undo):
            return t("acct.err_bank_currency_has_history", currency=bank.currency), None
        if "completed" in statuses:
            return t("acct.err_bank_currency_reconciled", currency=bank.currency), None
        relabelled_from = bank.currency if correction else None
    return None, relabelled_from


@router.patch("/bank-accounts/{bank_id}", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/accounting"}, summary="Change a bank account's name, number or currency.")
async def patch_bank_account(
    bank_id: uuid.UUID,
    payload: BankAccountPatch,
    company_id: uuid.UUID = Depends(get_current_company_id),
    _: None = require_permission("manage_accounting"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    # Under the company lock and the account row lock, so a first posting on the
    # account commits before its history is counted below.
    await lock_company(session, company_id)
    b = await _company_bank(session, company_id, bank_id, for_update=True)
    if payload.bank_type is not None and payload.bank_type not in _BANK_TYPES:
        raise HTTPException(status_code=422, detail=t("acct.err_bank_type", types=_enum_labels("bank_type", sorted(_BANK_TYPES))))

    if payload.bank_name is not None:
        b.bank_name = payload.bank_name
    if payload.account_number is not None:
        b.account_number = payload.account_number
    if payload.bank_type is not None:
        b.bank_type = payload.bank_type
    if payload.currency is not None:
        normed = payload.currency.upper()
        # An account kept in a currency ISO 4217 has since withdrawn keeps it; none is moved to one.
        if normed not in CURRENCY_CODES and normed != b.currency:
            raise HTTPException(status_code=422, detail=t("acct.err_currency_unknown", currency=payload.currency))
        refused = await set_bank_currency(session, company_id, b, normed, together=payload.together)
        if refused:
            raise HTTPException(status_code=409, detail=refused)
    if payload.is_active and not b.is_active:
        await require_money_account(session, company_id, b.chart_account_code)
    if payload.is_active is not None:
        b.is_active = payload.is_active

    await session.commit()
    return (await _bank_dicts(session, company_id, [b]))[0]


# ---------------------------------------------------------------------------
# Transfers
# ---------------------------------------------------------------------------

class FundShare(BaseModel):
    fund: str | None
    amount: PositiveFloat


class TransferCreate(BaseModel):
    from_bank_id: uuid.UUID
    to_bank_id: uuid.UUID
    amount: PositiveFloat
    date: date
    description: str = Field("", max_length=500)
    reference: str = Field("", max_length=128)
    # Converts the amount, in the source account's currency, into the books' currency
    # when that account is kept in another.
    rate: PositiveFloat | None = None
    # What the destination account receives in its own currency, when it is kept in
    # another currency than both the source account and the books.
    to_amount: PositiveFloat | None = None
    # Each fund's share of the amount, in the books' currency, replacing the split pro rata
    # to what each fund holds on the source account.
    allocation: list[FundShare] | None = None
    idempotency_key: str = Field(min_length=8, max_length=200)


async def transfer_entries(session: AsyncSession, company_id: uuid.UUID, from_bank: BankAccount, to_bank: BankAccount,
                           amount: Decimal, when: str, *, rate: float | None, to_amount: Decimal | float | None,
                           allocation: list[tuple[str | None, Decimal]] | None = None) -> list[dict]:
    """The lines of one transfer of ``amount`` (in the source account's currency) between two
    of the company's bank accounts, the one way ``POST /transfers`` and a statement line's
    transfer or cash decision build it. Neither account may be one whose label and entries
    disagree (``refuse_mislabelled_bank``). A destination kept in another currency than both the
    source and the books receives ``to_amount`` of its own currency."""

    if from_bank.id == to_bank.id:
        raise HTTPException(status_code=422, detail=catalog_refusal("acct.err_transfer_same_bank"))
    for bank in (from_bank, to_bank):
        await refuse_mislabelled_bank(session, company_id, bank)
    money_value(amount, from_bank.currency)
    await require_destinations(session, company_id, {from_bank.chart_account_code, to_bank.chart_account_code},
                               foreign_amounts=True)
    base = await _base_currency(session, company_id)
    to_fields = {"account": to_bank.chart_account_code}
    entries = _bank_entries(from_bank, base, _bank_rate(from_bank, base, rate), [(to_fields, amount)], inflow=False)
    if to_bank.currency != from_bank.currency:
        # The destination moves the same books-currency amount, held in its own currency.
        moved = to_decimal(entries[0]["credit"])
        if to_bank.currency == base:
            entries[1] = _money_line(to_fields, base, None, moved, moved, debit=True)
        else:
            if not to_amount:
                raise HTTPException(status_code=422, detail=t("acct.err_transfer_to_amount", currency=to_bank.currency))
            received = money_value(to_amount, to_bank.currency)
            try:
                if moved <= 0:
                    raise ValueError("nothing moved")
                rate = implied_rate(moved, received)
            except ValueError:
                # Nothing received, or a received amount no usable rate turns into what moved.
                raise HTTPException(status_code=422, detail=t("acct.err_transfer_to_amount", currency=to_bank.currency)) from None
            entries[1] = _money_line(to_fields, to_bank.currency, rate, received, moved, debit=True)
    moved = to_decimal(entries[0]["credit"])
    if allocation is not None:
        allocation = [(fund, money_value(share, base)) for fund, share in allocation]
    return split_lines_by_fund(entries, await pooled_split(
        session, company_id, from_bank.chart_account_code, moved, base, as_of=when, allocation=allocation), base)


@router.post("/transfers", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True,
                                          "x-celerp-agent-key": "idempotency_key"},
             summary="Record a transfer of money between two of the company's bank accounts.")
async def create_transfer(
    payload: TransferCreate,
    company_id: uuid.UUID = Depends(get_current_company_id),
    _: None = require_permission("manage_accounting"),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    answer = await post_transfer(session, company_id, user.id, payload)
    await session.commit()
    return answer


def transfer_journal_id(company_id: uuid.UUID, key: str, *, provider: bool = False) -> str:
    """The journal entry a transfer posted under ``key`` is. A person's request key is unique
    only within its company, so it is read with the company. A provider object's id (a Stripe
    payout) is unique everywhere and is read alone, so a company restored under a new id, or
    moved to another machine, still finds the transfer it already posted for that object."""
    scope = key if provider else f"{company_id}:{key}"
    return f"je:transfer:{uuid.uuid5(uuid.NAMESPACE_URL, f'celerp:transfer:{scope}')}"


async def posted_transfer(session: AsyncSession, company_id: uuid.UUID, key: str, *, provider: bool = False):
    """The event of the transfer posted under ``key`` (transfer_journal_id), or None."""
    from celerp.events.engine import find_event_by_idempotency

    je_id = transfer_journal_id(company_id, key, provider=provider)
    return await find_event_by_idempotency(session, company_id, f"transfer:{je_id}:c")


async def post_transfer(session: AsyncSession, company_id: uuid.UUID, actor_id, payload: TransferCreate,
                        *, provider: bool = False) -> dict:
    """Post one transfer between two of the company's bank accounts under its key, without
    committing: the one posting a person's transfer and a Stripe payout (``provider``: the key
    is the payout's own id, transfer_journal_id) make. The same key with the same request
    answers what the first did; with another it is refused."""
    from celerp_accounting.migration_sink import JOURNAL
    from celerp_accounting.statement_lines import scoped

    await lock_company(session, company_id)
    from_bank, = await scoped(session, company_id, "bank", [payload.from_bank_id])
    to_bank, = await scoped(session, company_id, "bank", [payload.to_bank_id])
    when = payload.date.isoformat()
    je_id = transfer_journal_id(company_id, payload.idempotency_key, provider=provider)
    idem_c = f"transfer:{je_id}:c"
    idem_p = f"transfer:{je_id}:p"
    request = payload.model_dump(mode="json")
    if (stored := await keyed_event(session, company_id, idem_c, request)) is not None:
        return _transfer_answer(je_id, payload, stored.data)
    memo = payload.description or f"Transfer {str(payload.from_bank_id)[:8]} to {str(payload.to_bank_id)[:8]}"
    base = await _base_currency(session, company_id)
    allocation = None if payload.allocation is None else [
        (share.fund, to_decimal(share.amount)) for share in payload.allocation]
    entries = await transfer_entries(session, company_id, from_bank, to_bank, to_decimal(payload.amount), when,
                                     rate=payload.rate, to_amount=payload.to_amount, allocation=allocation)
    await emit_event(
        session,
        company_id=company_id,
        entity_id=je_id,
        entity_type=JOURNAL,
        event_type=EventType.ACC_JOURNAL_ENTRY_CREATED,
        data={
            "memo": memo,
            "ts": when,
            "entries": entries,
            "je_type": "transfer",
            "reference": payload.reference,
            "from_bank_account_id": str(payload.from_bank_id),
            "to_bank_account_id": str(payload.to_bank_id),
        },
        actor_id=actor_id,
        location_id=None,
        source="transfer",
        idempotency_key=idem_c,
        metadata_={"request": request_fingerprint(request)},
    )
    await emit_event(
        session,
        company_id=company_id,
        entity_id=je_id,
        entity_type=JOURNAL,
        event_type="acc.journal_entry.posted",
        data={"ts": when},
        actor_id=actor_id,
        location_id=None,
        source="transfer",
        idempotency_key=idem_p,
        metadata_={},
    )
    return _transfer_answer(je_id, payload, {"ts": when, "memo": memo, "entries": entries})


def _transfer_answer(je_id: str, payload: TransferCreate, data: dict) -> dict:
    """What a transfer answers, first time and on a retry under its key."""
    return {
        "je_id": je_id,
        "from_bank_id": str(payload.from_bank_id),
        "to_bank_id": str(payload.to_bank_id),
        "amount": payload.amount,
        "date": data["ts"],
        "memo": data["memo"],
        "entries": data["entries"],
    }


# ---------------------------------------------------------------------------
# Reconciliation
# ---------------------------------------------------------------------------

class ReconciliationStart(BaseModel):
    bank_account_id: uuid.UUID
    statement_date: date
    statement_balance: ExactAmount


class ReconciliationMatch(BaseModel):
    je_ids: list[str]


async def _get_recon(
    db: AsyncSession,
    session_id: uuid.UUID,
    company_id: uuid.UUID,
    *,
    for_update: bool = False,
) -> ReconciliationSession:
    """The company's reconciliation; with *for_update*, the one way a reconciliation
    writer enters: the company lock (judging the request again), then the session row."""
    query = select(ReconciliationSession).where(
        ReconciliationSession.id == session_id,
        ReconciliationSession.company_id == company_id,
    )
    if for_update:
        # A writer takes the company's lock before its reconciliation rows, the lock its
        # postings and chart reads take too, so it never waits for the company holding one.
        await lock_company(db, company_id)
        query = query.with_for_update().execution_options(populate_existing=True)
    recon = (await db.execute(query)).scalar_one_or_none()
    if not recon:
        raise HTTPException(status_code=404, detail=catalog_refusal("acct.err_recon_not_found"))
    return recon


async def _lock_recon(
    db: AsyncSession, session_id: uuid.UUID, company_id: uuid.UUID, *, editable: bool,
) -> tuple[ReconciliationSession, BankAccount]:
    """The one way a reconciliation writer takes its locks, in the one order every path
    uses: the company and its fund ledger (a writer may post), then the session's bank
    account row, then the session itself, read again as committed. An *editable* writer
    is refused on a completed session."""
    await hold_fund_ledger(db, company_id)
    recon = await _get_recon(db, session_id, company_id)
    bank = (await db.execute(
        select(BankAccount).where(BankAccount.id == recon.bank_account_id,
                                  BankAccount.company_id == company_id)
        .with_for_update(key_share=True).execution_options(populate_existing=True)
    )).scalar_one_or_none()
    if not bank:
        raise HTTPException(status_code=404, detail=catalog_refusal("acct.err_bank_account_not_found"))
    recon = await _get_recon(db, session_id, company_id, for_update=True)
    if editable and recon.status == "completed":
        raise HTTPException(status_code=409, detail=catalog_refusal("error.recon_completed"))
    return recon, bank


async def _recon_bank_and_entries(
    db: AsyncSession, recon: ReconciliationSession, company_id: uuid.UUID
) -> tuple[BankAccount, list[dict]]:
    bank = (await db.execute(select(BankAccount).where(BankAccount.id == recon.bank_account_id))).scalar_one_or_none()
    if not bank:
        raise HTTPException(status_code=404, detail=catalog_refusal("acct.err_bank_account_not_found"))
    return bank, await _je_entries_for_account(db, company_id, bank)


def _cleared_je_ids(recon: ReconciliationSession, bank: BankAccount) -> set[str]:
    """Book entries a session counts as cleared: those matched on it, plus the entry
    that posted the bank's opening balance.

    The opening balance is the balance brought forward, so it is cleared from the
    start and never offered for matching. Its one source is that ledger entry, the
    same one the bank list reads; the bank account's opening_balance column is never
    added on top, so the balance cannot count twice, and an opening balance with no
    posted entry counts nowhere (the bank list flags it as opening_unbacked).
    """
    return set(recon.reconciled_je_ids or []) | {_opening_je_id(bank.id)}


def _recon_balance(
    recon: ReconciliationSession, bank: BankAccount, all_entries: list[dict]
) -> tuple[Decimal, Decimal] | None:
    """(matched balance, remaining difference) for a session in the account's currency,
    rounded to its minor unit. None when an entry the session counts has no amount in
    that currency: the balance is then unknown, never guessed."""
    cleared = [e for e in all_entries if e["je_id"] in _cleared_je_ids(recon, bank)]
    matched = entries_total(cleared, bank.currency)
    if matched is None:
        return None
    if recon.status == "completed" and _stated_entries(recon, bank, all_entries):
        # Completed while an older release counted a contradicting line at its stated
        # amount: the session keeps the balance it was completed with (``_review_fields``
        # names those entries).
        stated = entries_total(cleared, bank.currency, "stated_net")
        if stated == round_money(recon.statement_balance, bank.currency):
            matched = stated
    return matched, round_money(to_decimal(recon.statement_balance) - matched, bank.currency)


def _stated_entries(recon: ReconciliationSession, bank: BankAccount, all_entries: list[dict]) -> list[dict]:
    """The rows a session counts whose stated amount contradicts their books' amount
    (``_stated_bank_amounts``), oldest first. Each row is selected by its own identity, never
    by its entry alone: an entry moving money both ways on the bank reads as two rows, and only
    the contradicting one is named."""
    cleared = _cleared_je_ids(recon, bank)
    return [e for e in all_entries if e["je_id"] in cleared and "stated_amount" in e]


async def _settled_difference(
    db: AsyncSession, recon: ReconciliationSession, bank: BankAccount, all_entries: list[dict]
) -> Decimal:
    """The difference left to reconcile, refusing when it cannot be known."""
    balance = _recon_balance(recon, bank, all_entries)
    if balance is None:
        relabel = (await _bank_dicts(db, recon.company_id, [bank]))[0]["relabel_to"]
        raise HTTPException(status_code=422, detail=catalog_refusal(
            "acct.err_recon_amount_unknown_relabel", currency=bank.currency, base=relabel) if relabel else catalog_refusal(
            "acct.err_recon_amount_unknown", currency=bank.currency))
    return balance[1]


def _difference_fields(balance: tuple[Decimal, Decimal] | None, currency: str) -> dict:
    """The difference as the workspace reads it: rounded at the account currency, None
    when unknown, and whether the session balances. The screen branches on
    ``balanced`` alone, so it judges exactly as completion does."""
    return {"difference": None if balance is None else money_text(balance[1], currency),
            "balanced": balance is not None and balance[1] == 0}


def _review_fields(recon: ReconciliationSession, bank: BankAccount, all_entries: list[dict]) -> dict:
    """Whether a session asks to be checked: it counts an entry that is no longer one of the
    account's posted entries, it is completed and no longer balances with its statement, or
    it counts entries whose stated amount contradicts their books' amount (``stated_entries``,
    each with both amounts). Computed on read and stored nowhere; nothing the session holds
    is ever corrected, and reopening it is the way to match again."""
    posted = {e["je_id"] for e in all_entries}
    stated = _stated_entries(recon, bank, all_entries)
    balance = _recon_balance(recon, bank, all_entries)
    return {"needs_review": bool(set(recon.reconciled_je_ids or []) - posted or stated) or (
                recon.status == "completed" and (balance is None or balance[1] != 0)),
            "stated_entries": [_shown_entry({k: e[k] for k in ("je_id", "ts", "memo", "amount", "stated_amount")}, bank.currency)
                               for e in stated]}


def _recon_to_dict(r: ReconciliationSession, currency: str) -> dict:
    return {
        "id": str(r.id),
        "bank_account_id": str(r.bank_account_id),
        "statement_date": r.statement_date,
        "statement_balance": money_text(r.statement_balance, currency),
        "status": r.status,
        "reconciled_je_ids": list(r.reconciled_je_ids or []),
        "csv_filename": r.csv_filename,
        "csv_row_count": r.csv_row_count or 0,
        "manual_matched_count": r.manual_matched_count or 0,
        "created_count": r.created_count or 0,
        "tolerance": float(r.tolerance) if r.tolerance is not None else 1.0,
        "imported_at": r.imported_at.isoformat() if r.imported_at else None,
        "created_at": r.created_at.isoformat(),
        "completed_at": r.completed_at.isoformat() if r.completed_at else None,
    }


def _line_attachment(company_id, url: str) -> dict:
    """One attachment a statement line holds: its stored file name as the id, with the URL
    the company's attachment store serves it at. An entry that is not a file of this
    company's store has no URL, so nothing outside the store is ever offered."""
    name = company_file_name(company_id, url)
    return {"id": name or url, "url": url if name else None}


def _stmt_line_to_dict(l: BankStatementLine, currency: str) -> dict:
    return {
        "id": str(l.id),
        "reconciliation_id": str(l.reconciliation_id),
        "company_id": str(l.company_id),
        "line_date": l.line_date,
        "description": l.description,
        "amount": money_text(l.amount, currency),
        "raw_balance": money_text(l.raw_balance, currency) if l.raw_balance is not None else None,
        "reference": l.reference,
        "status": l.status,
        "matched_je_ids": list(l.matched_je_ids or []),
        "attachments": [_line_attachment(l.company_id, url) for url in l.attachment_ids or []],
        "raw_csv_row": dict(l.raw_csv_row or {}),
        "created_at": l.created_at.isoformat(),
    }


def _rule_to_dict(r: ReconciliationRule) -> dict:
    return {
        "id": str(r.id),
        "company_id": str(r.company_id),
        "bank_account_id": None if r.bank_account_id is None else str(r.bank_account_id),
        "match_field": r.match_field,
        "match_pattern": r.match_pattern,
        "match_type": r.match_type,
        "match_amount": None if r.match_amount is None else str(r.match_amount),
        "target_account_code": r.target_account_code,
        "target_bank_id": None if r.target_bank_id is None else str(r.target_bank_id),
        "contact_id": r.contact_id,
        "origin": r.origin,
        "default_memo": r.default_memo,
        "is_active": r.is_active,
        "times_applied": r.times_applied or 0,
        "created_at": r.created_at.isoformat(),
    }


def _bank_amounts(line: dict, bank_currency: str, base: str) -> tuple[Decimal, Decimal] | None:
    """(debit, credit) of a bank account's journal line in the account's own currency:
    the line's foreign amounts when it was written in that currency, its base amounts
    when the account is kept in base currency. A line naming the books' own currency is a
    books-currency line, as the journal boundary reads it. None otherwise: the line was
    posted in another currency with no rate to the account's, so no figure is guessed."""
    if bank_currency != base and (line.get("fx_currency") or "").upper() == bank_currency and (
            line.get("fx_debit") or line.get("fx_credit")):
        return to_decimal(line.get("fx_debit") or 0), to_decimal(line.get("fx_credit") or 0)
    return _line_amounts(line) if bank_currency == base else None


def _stated_bank_amounts(line: dict, bank_currency: str, base: str) -> tuple[Decimal, Decimal] | None:
    """The (debit, credit) an older release read for a line on a books-currency bank that
    states a foreign amount in that same currency which contradicts its books' amount (an
    older journal boundary stored such lines unjudged): that stated amount, which
    reconciliations completed then counted. None for every other line, whose one reading is
    ``_bank_amounts``."""
    if bank_currency != base or (line.get("fx_currency") or "").upper() != base or not (
            line.get("fx_debit") or line.get("fx_credit")):
        return None
    stated = (to_decimal(line.get("fx_debit") or 0), to_decimal(line.get("fx_credit") or 0))
    return None if stated == _line_amounts(line) else stated


def _bank_line_amounts(bank: BankAccount, base: str, je_id: str, line: dict) -> tuple[Decimal, Decimal] | None:
    """``_bank_amounts`` of a line on *bank*'s ledger account in entry *je_id*. An opening
    balance posted before it carried its own amount was posted as the figure typed in the
    account's currency, which the account keeps, so that figure is its amount."""
    amounts = _bank_amounts(line, bank.currency, base)
    if amounts is None and je_id == _opening_je_id(bank.id):
        typed = to_decimal(bank.opening_balance or 0)
        amounts = (typed, Decimal(0)) if typed > 0 else (Decimal(0), -typed)
    return amounts


def _bank_rate(bank: BankAccount, base: str, rate: float | None) -> Decimal | None:
    """The rate converting *bank*'s currency into the books' *base*: None for an account
    kept in the books' currency, otherwise the one entered, which is then required."""
    if bank.currency == base:
        return None
    if rate is None:
        raise HTTPException(status_code=422, detail=catalog_refusal("acct.err_bank_rate_required", currency=bank.currency, base=base))
    try:
        return checked_exchange_rate(rate)
    except ValueError:
        raise HTTPException(status_code=422, detail=catalog_refusal("acct.err_bank_rate_invalid", raw=rate)) from None


def _money_line(fields: dict, currency: str, rate: Decimal | None, amount: Decimal, base_amount: Decimal,
                *, debit: bool) -> dict:
    """One journal line moving *amount* of *currency*, *base_amount* in the books'
    currency, with the foreign amount and *rate* when the currency is not the books'."""
    line = {**fields, "debit": to_stored_float(base_amount) if debit else 0.0,
            "credit": 0.0 if debit else to_stored_float(base_amount)}
    if rate is not None:
        line.update({"fx_debit": to_stored_float(amount) if debit else None,
                     "fx_credit": None if debit else to_stored_float(amount),
                     "fx_currency": currency, "fx_rate": float(rate)})
    return line


async def _pooled_offsets(db: AsyncSession, company_id, bank: BankAccount, base: str, rate: Decimal | None,
                          offsets: list[tuple[dict, Decimal]], *, inflow: bool, as_of: str,
                          ) -> list[tuple[dict, Decimal]]:
    """A statement line's *offsets* by fund (rule M/B). An offset moving value off an asset
    (credited, the bank taking money in) or a liability (debited) moves a pooled balance:
    with no fund it splits pro rata to what each fund holds there on *as_of* (pooled_split),
    and a named fund is an explicit allocation, at most what that fund holds there. Every
    other offset keeps the fund it names, none being the unrestricted group's."""
    from celerp.services.money import allocate_pro_rata

    kinds = dict((await db.execute(select(Account.code, Account.account_type).where(
        Account.company_id == company_id, Account.code.in_({f["account"] for f, _ in offsets})))).all())
    out: list[tuple[dict, Decimal]] = []
    for fields, amount in offsets:
        kind = kinds.get(fields["account"])
        if not ((kind == "asset" and inflow) or (kind == "liability" and not inflow)):
            out.append((fields, amount))
            continue
        based = round_money(amount if rate is None else amount * rate, base)
        fund = fields.get("fund_id")
        shares = await pooled_split(db, company_id, fields["account"], based, base, as_of=as_of,
                                    allocation=[(fund, based)] if fund else None, credit=kind == "liability")
        plain = {k: v for k, v in fields.items() if k != "fund_id"}
        out += [({**plain, **({"fund_id": f} if f else {})}, part) for (f, _), part in
                zip(shares, allocate_pro_rata(amount, [share for _, share in shares], bank.currency)) if part]
    return out


def _bank_entries(bank: BankAccount, base: str, rate: Decimal | None, offsets: list[tuple[dict, Decimal]],
                  *, inflow: bool) -> list[dict]:
    """Every line of an entry moving money on *bank*, the one way any writer builds it:
    the bank line, into the account when *inflow*, and the *offsets*, each a line's
    fields with its amount in the account's currency. Amounts are written in the
    account's currency, so the reconciliation always reads them; on an account kept in
    another currency than the books' they carry that amount and *rate* (``_bank_rate``),
    and their books-currency amounts are converted once so the entry balances. Offsets
    naming a fund (``fund_id``) get a bank line of their own carrying it, one per fund in
    the order they first appear, so each fund balances on its own."""
    parts = [round_money(a, bank.currency) for _, a in offsets]
    based = parts if rate is None else split_to_base(parts, rate, base)
    by_fund: dict[str | None, list] = {}
    for (fields, _), part, b in zip(offsets, parts, based):
        by_fund.setdefault(fields.get("fund_id"), []).append((fields, part, b))
    return [
        line
        for fund, rows in by_fund.items()
        for line in (
            _money_line({"account": bank.chart_account_code, **({"fund_id": fund} if fund else {})},
                        bank.currency, rate, money_total(p for _, p, _ in rows),
                        money_total(b for _, _, b in rows), debit=inflow),
            *(_money_line(fields, bank.currency, rate, part, b, debit=not inflow) for fields, part, b in rows),
        )
    ]


def _shown_entry(entry: dict, currency: str) -> dict:
    """An entry of ``_je_entries_for_account`` as a response shows it: its rounded amounts
    leave as the exact figures in the account's currency, once every decision on them is made;
    the unrounded ones stay inside."""
    return {**{k: v for k, v in entry.items() if k not in ("net", "stated_net")},
            **{k: money_text(entry[k], currency) for k in ("debit", "credit", "amount", "stated_amount") if entry.get(k) is not None}}


def entries_total(entries: list[dict], currency: str, key: str = "net") -> Decimal | None:
    """What *entries* (rows of ``_je_entries_for_account``) move together: their exact amounts
    (``key``) added and rounded once (money_total), as the bank balance totals the same lines;
    None when one has no amount in the account's currency."""
    exact = [e.get(key, e["net"]) for e in entries]
    return None if None in exact else money_total(exact, currency)


async def _je_entries_for_account(
    session: AsyncSession, company_id: uuid.UUID, bank: BankAccount, *, days: tuple[str, str] | None = None,
    entry_ids: list[str] | None = None, skip_ids=None,
) -> list[dict]:
    """Posted JE lines on a bank account's ledger account as {je_id, ts, memo, amount,
    debit, credit, net}, the amounts in the bank account's currency rounded to its minor unit for showing and
    matching one row, ``net`` (and ``stated_net``) exact for every total (``entries_total``) (None when unknown, see
    ``_bank_line_amounts``), only those dated within ``days``, of the entries ``entry_ids``
    and not skipped by ``skip_ids`` (see ``journal_rows``) when given. An entry's lines
    moving money the same way are one row, so an entry split by fund reads as the single
    amount the bank moved."""
    base = await _base_currency(session, company_id)
    rows: dict[tuple, dict] = {}
    posted = await journal_rows(session, company_id, account=bank.chart_account_code, days=days,
                                entry_ids=entry_ids, skip_ids=skip_ids)
    states = {je_id: state for je_id, state, _ in posted}
    for je_id, entry in _bank_lines(posted, bank, base, await bank_peers(session, company_id)):
        state = states[je_id]
        amounts = _bank_line_amounts(bank, base, je_id, entry)
        stated = _stated_bank_amounts(entry, bank.currency, base)
        inflow = None if amounts is None else amounts[0] > amounts[1]
        row = rows.setdefault((je_id, inflow), {
            "je_id": je_id,
            "ts": state.get("ts") or state.get("created_at") or "",
            "memo": state.get("memo", ""),
            "amounts": (Decimal(0), Decimal(0)),
            "stated": None,
        })
        row["amounts"] = None if amounts is None or row["amounts"] is None else (
            money_total((row["amounts"][0], amounts[0])), money_total((row["amounts"][1], amounts[1])))
        if stated is not None:
            row["stated"] = money_total((row["stated"] or 0, money_net(stated[0], stated[1]),
                                         money_net(amounts[1], amounts[0]) if amounts else 0))
    result = []
    for row in rows.values():
        amounts, stated = row.pop("amounts"), row.pop("stated")
        debit, credit = (round_money(a, bank.currency) for a in amounts) if amounts else (None, None)
        net = None if amounts is None else money_net(amounts[0], amounts[1])
        amount = None if net is None else round_money(net, bank.currency)
        result.append({**row, "debit": debit, "credit": credit, "amount": amount, "net": net,
                       **({"stated_amount": round_money(net + stated, bank.currency), "stated_net": net + stated}
                          if stated and net is not None else {})})
    refs = await _je_doc_refs(session, company_id, sorted({r["je_id"] for r in result}))
    for r in result:
        r["memo"] = _je_memo(r["memo"], refs.get(r["je_id"]))
    result.sort(key=lambda x: x["ts"])
    return result


async def _eligible_entries(
    db: AsyncSession, company_id: uuid.UUID, bank: BankAccount, recon: ReconciliationSession,
    je_ids: list[str], *, line_ids: list[uuid.UUID] | None = None,
) -> dict[str, str | None]:
    """Whether each book entry may be matched on *recon* (by its statement lines *line_ids*
    when given, which may share it): None when it may, otherwise the reason key. An entry must be one of the
    account's posted entries, never the opening entry, carry an amount in the account's
    currency (nothing else can be matched or balanced), and not be counted already by
    another line of this session or by another session of the same statement. Sessions
    of other statement dates and of other accounts may count it too: each statement
    counts every entry cleared up to its date, and a transfer is reconciled on both
    accounts."""
    amounts: dict[str, Decimal | None] = {}
    for e in await _je_entries_for_account(db, company_id, bank, entry_ids=je_ids):
        # An entry moving money both ways is two rows: it has an amount only when every row does.
        known = amounts.get(e["je_id"], Decimal(0))
        amounts[e["je_id"]] = None if known is None or e["net"] is None else known + e["net"]
    amounts.pop(_opening_je_id(bank.id), None)
    taken: set[str] = set()
    if line_ids is not None:
        own: set[str] = set()
        for line_id in line_ids:
            line = await db.get(BankStatementLine, line_id)
            if line is not None and line.status in ("matched", "posted"):
                own.update(line.matched_je_ids or [])
        taken = set(recon.reconciled_je_ids or []) - own
    for other in (await db.execute(select(ReconciliationSession.reconciled_je_ids).where(
        ReconciliationSession.company_id == company_id,
        ReconciliationSession.bank_account_id == bank.id,
        ReconciliationSession.statement_date == recon.statement_date,
        ReconciliationSession.id != recon.id,
    ))).scalars():
        taken.update(other or [])
    return {je_id: ("acct.err_recon_book_entry_missing" if je_id not in amounts
                    else "acct.err_recon_book_entry_no_amount" if amounts[je_id] is None
                    else "acct.err_recon_book_entry_matched" if je_id in taken else None)
            for je_id in je_ids}


def _refuse_ineligible(reasons: dict[str, str | None]) -> None:
    """400 for an entry that is not the account's, 409 for one that cannot be matched
    here (counted elsewhere, or with no amount in the account's currency)."""
    for reason in reasons.values():
        if reason == "acct.err_recon_book_entry_missing":
            raise HTTPException(status_code=400, detail=catalog_refusal(reason))
    for reason in reasons.values():
        if reason:
            raise HTTPException(status_code=409, detail=catalog_refusal(reason))


@router.post(
    "/reconciliation/start",
    summary="Start reconciling a bank or card statement.",
    openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True},
)
async def start_reconciliation(
    payload: ReconciliationStart,
    company_id: uuid.UUID = Depends(get_current_company_id),
    _: None = require_permission("manage_accounting"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    await lock_company(session, company_id)
    bank = await _company_bank(session, company_id, payload.bank_account_id, for_update=True)

    # One session per statement: starting a statement again continues the one in
    # progress, or returns the completed one to read. Rows from before this rule may
    # hold a statement twice: work in progress first, then the latest completion.
    statement_date = payload.statement_date.isoformat()
    # The balance is stored as typed, so it must fit the bank currency's minor unit: one finer
    # is refused by name (money.money_value), never rounded by the column into another figure.
    balance = money_value(payload.statement_balance, bank.currency, zero_ok=True)
    existing = (await session.execute(
        select(ReconciliationSession).where(
            ReconciliationSession.company_id == company_id,
            ReconciliationSession.bank_account_id == bank.id,
            ReconciliationSession.statement_date == statement_date,
        ).execution_options(populate_existing=True)
    )).scalars().all()
    if existing:
        current = max(existing, key=lambda r: (r.status == "open", r.completed_at or datetime.min.replace(tzinfo=timezone.utc), str(r.id)))
        if current.status == "open" and round_money(current.statement_balance, bank.currency) != balance:
            raise HTTPException(
                status_code=409,
                detail=catalog_refusal("acct.err_recon_open_exists"),
            )
        return _recon_to_dict(current, bank.currency)

    recon = ReconciliationSession(
        id=uuid.uuid4(),
        company_id=company_id,
        bank_account_id=bank.id,
        statement_date=statement_date,
        statement_balance=balance,
        status="open",
        reconciled_je_ids=[],
    )
    session.add(recon)
    await session.commit()
    return _recon_to_dict(recon, bank.currency)


@router.get("/reconciliation/{session_id}", summary="One imported statement: its bank, the book entries it covers, "
            "which are matched, and the balance and difference.", openapi_extra={"x-celerp-agent": True})
async def get_reconciliation(
    session_id: uuid.UUID,
    company_id: uuid.UUID = Depends(get_current_company_id),
    db: AsyncSession = Depends(get_session),
    _: None = require_permission("manage_accounting"),
) -> dict:
    from celerp_accounting.bank_statements import read_counted

    recon = await _get_recon(db, session_id, company_id)

    bank, all_entries = await _recon_bank_and_entries(db, recon, company_id)
    await read_counted(db, company_id, bank, recon)
    cleared = _cleared_je_ids(recon, bank)
    unreconciled = [e for e in all_entries if e["je_id"] not in cleared]
    reconciled = [e for e in all_entries if e["je_id"] in cleared]
    balance = _recon_balance(recon, bank, all_entries)
    book = entries_total(all_entries, bank.currency)

    d = _recon_to_dict(recon, bank.currency)
    d.update({
        "bank_account": (await _bank_dicts(db, company_id, [bank]))[0],
        "all_entries": [_shown_entry(e, bank.currency) for e in all_entries],
        "unreconciled_entries": [_shown_entry(e, bank.currency) for e in unreconciled],
        "reconciled_entries": [_shown_entry(e, bank.currency) for e in reconciled],
        "book_balance": None if book is None else money_text(book, bank.currency),
        "matched_balance": None if balance is None else money_text(balance[0], bank.currency),
        **_difference_fields(balance, bank.currency),
        **_review_fields(recon, bank, all_entries),
    })
    return d


@router.post("/reconciliation/{session_id}/match", summary="Mark book entries as matched on a statement.",
             openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True})
async def match_reconciliation(
    session_id: uuid.UUID,
    payload: ReconciliationMatch,
    company_id: uuid.UUID = Depends(get_current_company_id),
    _: None = require_permission("manage_accounting"),
    db: AsyncSession = Depends(get_session),
) -> dict:
    recon, bank = await _lock_recon(db, session_id, company_id, editable=True)
    _refuse_ineligible(await _eligible_entries(db, company_id, bank, recon, payload.je_ids))
    existing = list(recon.reconciled_je_ids or [])
    existing.extend(j for j in dict.fromkeys(payload.je_ids) if j not in existing)
    recon.reconciled_je_ids = existing
    await db.commit()
    return _recon_to_dict(recon, bank.currency)


@router.post(
    "/reconciliation/{session_id}/unmatch",
    summary="Undo matching book entries that no statement line holds.",
    openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True},
)
async def unmatch_reconciliation(
    session_id: uuid.UUID,
    payload: ReconciliationMatch,
    company_id: uuid.UUID = Depends(get_current_company_id),
    _: None = require_permission("manage_accounting"),
    db: AsyncSession = Depends(get_session),
) -> dict:
    """The undo of ``match_reconciliation``. An entry a statement line holds is let go
    of by undoing that line, so the line and the session never disagree."""
    recon, bank = await _lock_recon(db, session_id, company_id, editable=True)
    on_lines = {je for ids in (await db.execute(select(BankStatementLine.matched_je_ids).where(
        BankStatementLine.reconciliation_id == recon.id))).scalars() for je in ids or []}
    if on_lines & set(payload.je_ids):
        raise HTTPException(status_code=409, detail=catalog_refusal("acct.err_recon_book_entry_matched"))
    drop = set(payload.je_ids)
    recon.reconciled_je_ids = [j for j in (recon.reconciled_je_ids or []) if j not in drop]
    await db.commit()
    return _recon_to_dict(recon, bank.currency)


@router.post(
    "/reconciliation/{session_id}/reopen",
    summary="Put a completed reconciliation back in progress.",
    openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True},
)
async def reopen_reconciliation(
    session_id: uuid.UUID,
    company_id: uuid.UUID = Depends(get_current_company_id),
    user=Depends(get_current_user),
    _: None = require_permission("manage_accounting"),
    db: AsyncSession = Depends(get_session),
) -> dict:
    """Reopen a completed reconciliation so its matches can be changed. Its matches stay
    as they are and no journal entry is written; the reopening is recorded as an event.
    Reopening one that is already in progress changes nothing."""
    # One open reconciliation per statement: the bank account is locked before the
    # session, as start_reconciliation locks it, so a start or another reopen of the
    # same statement waits for this one, and the status is read as committed.
    recon, bank = await _lock_recon(db, session_id, company_id, editable=False)
    if recon.status != "completed":
        return _recon_to_dict(recon, bank.currency)
    other = (await db.execute(select(ReconciliationSession.id).where(
        ReconciliationSession.company_id == company_id,
        ReconciliationSession.bank_account_id == recon.bank_account_id,
        ReconciliationSession.statement_date == recon.statement_date,
        ReconciliationSession.status == "open",
    ).limit(1))).scalar_one_or_none()
    if other is not None:
        raise HTTPException(status_code=409, detail=catalog_refusal("error.recon_reopen_other_open"))
    completed_at = recon.completed_at.isoformat() if recon.completed_at else None
    await emit_event(
        db, company_id=company_id, entity_id=f"recon:{recon.id}", entity_type="reconciliation",
        event_type="acc.reconciliation.reopened",
        data={"bank_account_id": str(recon.bank_account_id), "statement_date": recon.statement_date,
              "completed_at": completed_at},
        actor_id=user.id, location_id=None, source="reconciliation",
        idempotency_key=f"recon:{recon.id}:reopened:{completed_at}", metadata_={},
    )
    recon.status = "open"
    recon.completed_at = None
    await db.commit()
    return _recon_to_dict(recon, bank.currency)


AGENT_WORKBENCH_CAP = 500


def _capped(rows: list, cap: int = AGENT_WORKBENCH_CAP) -> tuple[list, bool]:
    return rows[:cap], len(rows) > cap


@router.get(
    "/reconciliation/{session_id}/workbench",
    summary="Statement lines still to resolve, unreconciled book entries, and the remaining difference.",
    openapi_extra={"x-celerp-agent": True},
)
async def reconciliation_workbench(
    session_id: uuid.UUID,
    company_id: uuid.UUID = Depends(get_current_company_id),
    db: AsyncSession = Depends(get_session),
    _: None = require_permission("manage_accounting"),
) -> dict:
    recon = await _get_recon(db, session_id, company_id)
    bank, all_entries = await _recon_bank_and_entries(db, recon, company_id)
    lines = (await db.execute(
        select(BankStatementLine).where(
            BankStatementLine.reconciliation_id == session_id,
            BankStatementLine.status.in_(("unmatched", "suggested")),
        ).order_by(BankStatementLine.line_date, BankStatementLine.created_at)
    )).scalars().all()
    cleared = _cleared_je_ids(recon, bank)
    balance = _recon_balance(recon, bank, all_entries)

    open_lines, lines_truncated = _capped([_stmt_line_to_dict(l, bank.currency) for l in lines])
    entries, entries_truncated = _capped([e for e in all_entries if e["je_id"] not in cleared])
    return {
        "session": _recon_to_dict(recon, bank.currency),
        "bank_account": _bank_to_dict(bank),
        "statement_lines": open_lines,
        "statement_lines_truncated": lines_truncated,
        "book_entries": entries,
        "book_entries_truncated": entries_truncated,
        **_difference_fields(balance, bank.currency),
    }


# ── Reconciliation: statement lines, write-off, rules ────────

class WriteOffPayload(BaseModel):
    account_code: str | None = None  # unset: the company's general expense account
    memo: str = "Bank reconciliation adjustment"
    rate: FiniteFloat | None = None  # the account's currency into the books', when they differ


_RULE_FIELDS = Literal["description", "reference", "counterparty_account", "counterparty_key"]
_RULE_TYPES = Literal["contains", "exact", "starts_with"]


class ReconRuleCreate(BaseModel):
    """A rule on one bank, or every bank when ``bank_account_id`` is empty. A rule on a
    sparse counterparty key (a bare WITHDRAWAL or TRANSFER) names its amount too."""
    bank_account_id: uuid.UUID | None = None
    match_field: _RULE_FIELDS = "description"
    match_pattern: stored_text(ReconciliationRule.match_pattern, min_length=1)
    match_type: _RULE_TYPES = "contains"
    match_amount: FiniteFloat | None = None
    target_account_code: stored_text(ReconciliationRule.target_account_code, min_length=1)
    contact_id: stored_text(ReconciliationRule.contact_id) | None = None
    default_memo: stored_text(ReconciliationRule.default_memo) | None = None


class ReconRulePatch(BaseModel):
    match_field: _RULE_FIELDS | None = None
    match_pattern: stored_text(ReconciliationRule.match_pattern, min_length=1) | None = None
    match_type: _RULE_TYPES | None = None
    match_amount: FiniteFloat | None = None
    target_account_code: stored_text(ReconciliationRule.target_account_code, min_length=1) | None = None
    contact_id: stored_text(ReconciliationRule.contact_id) | None = None
    default_memo: stored_text(ReconciliationRule.default_memo) | None = None
    is_active: bool | None = None


async def _rule_amount(db: AsyncSession, company_id: uuid.UUID, bank_id, pattern: str, amount) -> Decimal | None:
    """The rule's amount as money in its bank's currency (the books' for an every-bank
    rule); a sparse key without one is refused, since the key alone names nobody."""
    if amount is None:
        if pattern.startswith("SPARSE:"):
            raise HTTPException(status_code=422, detail=catalog_refusal("acct.err_rule_sparse_amount"))
        return None
    currency = None
    if bank_id is not None:
        currency = (await db.execute(select(BankAccount.currency).where(
            BankAccount.id == bank_id, BankAccount.company_id == company_id))).scalar_one_or_none()
    return money_value(amount, currency or await _base_currency(db, company_id))


@router.get("/reconciliation/{session_id}/statement-lines", summary="The lines of one imported statement, oldest first.",
            openapi_extra={"x-celerp-agent": True})
async def get_statement_lines(
    session_id: uuid.UUID,
    company_id: uuid.UUID = Depends(get_current_company_id),
    db: AsyncSession = Depends(get_session),
    _: None = require_permission("manage_accounting"),
) -> dict:
    bank, _ = await _recon_bank_and_entries(db, await _get_recon(db, session_id, company_id), company_id)

    lines = (await db.execute(
        select(BankStatementLine).where(
            BankStatementLine.reconciliation_id == session_id
        ).order_by(BankStatementLine.line_date, BankStatementLine.created_at)
    )).scalars().all()

    return {"items": [_stmt_line_to_dict(l, bank.currency) for l in lines], "total": len(lines)}


@router.post("/reconciliation/{session_id}/lines/{line_id}/attach", summary="Attach a receipt or document to a "
             "statement line.", openapi_extra={**upload_body(), "x-celerp-agent": True, "x-celerp-agent-check": "/accounting/reconcile/start"})
async def attach_to_line(
    session_id: uuid.UUID,
    line_id: uuid.UUID,
    request: Request,
    company_id: uuid.UUID = Depends(get_current_company_id),
    _: None = require_permission("manage_accounting"),
    db: AsyncSession = Depends(get_session),
) -> dict:
    """Attach a document to a statement line, stored in the company's attachment store.

    The stored id is derived from the line and the content, so attaching the same file to
    the same line again returns the attachment it already holds, and the same file on two
    lines is two files that are removed independently."""
    from celerp_accounting.statement_lines import attach_file

    async with uploaded_form(request, db) as form:
        file = form["file"]
        content = await file.read()
    async with storing(db, company_id) as store:
        _, sl = await _get_recon_and_line(db, session_id, line_id, company_id)
        meta = await attach_file(store, company_id, sl, content, file.filename, upload_mime(file))
    return {"attachment_id": company_file_name(company_id, meta["url"]), "url": meta["url"],
            "filename": meta["filename"]}


@router.delete("/reconciliation/{session_id}/lines/{line_id}/attach/{att_id}", summary="Remove an attachment from a "
               "statement line and delete its file.", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/accounting/reconcile/start"})
async def remove_line_attachment(
    session_id: uuid.UUID,
    line_id: uuid.UUID,
    att_id: str,
    company_id: uuid.UUID = Depends(get_current_company_id),
    _: None = require_permission("manage_accounting"),
    db: AsyncSession = Depends(get_session),
) -> dict:
    """Remove an attachment from a statement line and delete its stored file."""
    _, sl = await _get_recon_and_line(db, session_id, line_id, company_id)
    held = next((u for u in sl.attachment_ids or [] if _line_attachment(company_id, u)["id"] == att_id), None)
    if held is None:
        raise HTTPException(status_code=404, detail=refusal(
            "accounting.statement_attachment_not_found",
            "This statement line has no such attachment. Select Try again to see the "
            "attachments it holds, then remove one of those."))
    name = company_file_name(company_id, held)
    if name is not None:
        try:
            await delete_stored_file(str(company_id), name.rpartition(".")[0], stored_file_type(name))
        except Exception:
            logger.warning("could not delete statement line attachment %s", name)
            raise HTTPException(status_code=503, detail=refusal(
                "accounting.statement_attachment_not_removed",
                "The attachment file could not be deleted, so it is still on the line. "
                "Try removing it again in a moment."))
    sl.attachment_ids = [u for u in sl.attachment_ids if u != held]
    await db.commit()
    return {"removed": att_id}


@router.post(
    "/reconciliation/{session_id}/write-off",
    summary="Write off a remaining difference within tolerance.",
    openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True},
)
async def write_off_difference(
    session_id: uuid.UUID,
    payload: WriteOffPayload,
    company_id: uuid.UUID = Depends(get_current_company_id),
    user=Depends(get_current_user),
    _m: None = require_permission("manage_accounting"),
    db: AsyncSession = Depends(get_session),
) -> dict:
    """Create a small adjustment JE to zero out the remaining difference."""
    from celerp.services.je_keys import je_idempotency_key

    recon, bank = await _lock_recon(db, session_id, company_id, editable=True)

    bank, all_entries = await _recon_bank_and_entries(db, recon, company_id)
    je_id = f"je:recon:writeoff:{session_id}"
    existing_writeoff = await db.get(
        Projection, {"company_id": company_id, "entity_id": je_id}
    )
    if existing_writeoff is not None and existing_writeoff.entity_type == "journal_entry":
        bank_entry = next(
            (e for e in (existing_writeoff.state or {}).get("entries", [])
             if e.get("account") == bank.chart_account_code),
            {},
        )
        amounts = _bank_amounts(bank_entry, bank.currency, await _base_currency(db, company_id))
        return {"je_id": je_id, "amount": None if amounts is None else to_stored_float(amounts[0] - amounts[1])}

    remaining = await _settled_difference(db, recon, bank, all_entries)

    tol = round_money(recon.tolerance if recon.tolerance is not None else 1, bank.currency)
    if abs(remaining) > tol:
        raise HTTPException(
            status_code=422,
            detail=catalog_refusal("acct.err_writeoff_too_large", difference=money_text(remaining, bank.currency),
                     tolerance=money_text(tol, bank.currency)),
        )
    if remaining == 0:
        raise HTTPException(status_code=422, detail=catalog_refusal("acct.err_writeoff_nothing"))
    difference = to_stored_float(remaining)
    if payload.account_code:
        account_code = payload.account_code
        await require_destinations(db, company_id, {account_code})
    else:
        account_code = await resolve(db, company_id, AccountRole.GENERAL_EXPENSE)

    idem_c = je_idempotency_key(recon.statement_date, f"recon_wo_{session_id}", "c")
    idem_p = je_idempotency_key(recon.statement_date, f"recon_wo_{session_id}", "p")

    base = await _base_currency(db, company_id)
    rate = _bank_rate(bank, base, payload.rate)
    offsets = await _pooled_offsets(db, company_id, bank, base, rate, [({"account": account_code}, abs(remaining))],
                                    inflow=remaining > 0, as_of=recon.statement_date)
    entries = _bank_entries(bank, base, rate, offsets, inflow=remaining > 0)

    await emit_event(
        db, company_id=company_id, entity_id=je_id, entity_type="journal_entry",
        event_type="acc.journal_entry.created",
        data={"memo": payload.memo, "ts": recon.statement_date, "entries": entries, "je_type": "recon_writeoff"},
        actor_id=user.id, location_id=None, source="reconciliation",
        idempotency_key=idem_c, metadata_={"recon_session_id": str(session_id)},
    )
    await emit_event(
        db, company_id=company_id, entity_id=je_id, entity_type="journal_entry",
        event_type="acc.journal_entry.posted",
        data={"ts": recon.statement_date}, actor_id=user.id, location_id=None, source="reconciliation",
        idempotency_key=idem_p, metadata_={},
    )

    existing = list(recon.reconciled_je_ids or [])
    if je_id not in existing:
        existing.append(je_id)
        recon.reconciled_je_ids = existing
    await db.commit()
    return {"je_id": je_id, "amount": difference}


# ── Reconciliation Rules ───────────────────────────────────────────────────────

@router.get("/rules", openapi_extra={"x-celerp-agent": True}, summary="List the rules that match bank transactions to accounts automatically.")
async def get_recon_rules(
    bank_account_id: uuid.UUID | None = None,
    company_id: uuid.UUID = Depends(get_current_company_id),
    db: AsyncSession = Depends(get_session),
    _: None = require_permission("manage_accounting"),
) -> dict:
    q = select(ReconciliationRule).where(ReconciliationRule.company_id == company_id)
    if bank_account_id:
        q = q.where(ReconciliationRule.bank_account_id == bank_account_id)
    rows = (await db.execute(q.order_by(ReconciliationRule.created_at))).scalars().all()
    return {"items": [_rule_to_dict(r) for r in rows], "total": len(rows)}


@router.post("/rules", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/accounting"}, summary="Add a rule that matches bank transactions to an account automatically.")
async def create_recon_rule(
    payload: ReconRuleCreate,
    company_id: uuid.UUID = Depends(get_current_company_id),
    _: None = require_permission("manage_accounting"),
    db: AsyncSession = Depends(get_session),
) -> dict:
    await lock_company(db, company_id)
    await require_destinations(db, company_id, {payload.target_account_code})
    if payload.bank_account_id is not None:
        bank = (await db.execute(select(BankAccount.id).where(
            BankAccount.id == payload.bank_account_id, BankAccount.company_id == company_id,
        ))).scalar_one_or_none()
        if bank is None:
            raise HTTPException(status_code=404, detail=refusal(
                "accounting.bank_not_found",
                "That bank account was not found in this company. Choose one of the company's bank accounts."))
    amount = await _rule_amount(db, company_id, payload.bank_account_id, payload.match_pattern, payload.match_amount)
    rule = ReconciliationRule(
        id=uuid.uuid4(),
        company_id=company_id,
        bank_account_id=payload.bank_account_id,
        match_field=payload.match_field,
        match_pattern=payload.match_pattern,
        match_type=payload.match_type,
        match_amount=amount,
        target_account_code=payload.target_account_code,
        contact_id=payload.contact_id,
        default_memo=payload.default_memo,
        origin="user",
        is_active=True,
        times_applied=0,
    )
    db.add(rule)
    await db.commit()
    return _rule_to_dict(rule)


async def _locked_rule(db: AsyncSession, company_id: uuid.UUID, rule_id: uuid.UUID) -> ReconciliationRule:
    """The company's rule, read under the company lock its writers take."""
    await lock_company(db, company_id)
    rule = (await db.execute(
        select(ReconciliationRule).where(
            ReconciliationRule.id == rule_id,
            ReconciliationRule.company_id == company_id,
        ).execution_options(populate_existing=True)
    )).scalar_one_or_none()
    if not rule:
        raise HTTPException(status_code=404, detail=t("acct.err_rule_not_found"))
    return rule


@router.patch("/rules/{rule_id}", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/accounting"}, summary="Change a bank matching rule.")
async def patch_recon_rule(
    rule_id: uuid.UUID,
    payload: ReconRulePatch,
    company_id: uuid.UUID = Depends(get_current_company_id),
    _: None = require_permission("manage_accounting"),
    db: AsyncSession = Depends(get_session),
) -> dict:
    rule = await _locked_rule(db, company_id, rule_id)
    if payload.target_account_code is not None:
        await require_destinations(db, company_id, {payload.target_account_code})
    for field in ("match_field", "match_pattern", "match_type", "target_account_code",
                  "contact_id", "default_memo", "is_active"):
        val = getattr(payload, field)
        if val is not None:
            setattr(rule, field, val)
    if payload.match_amount is not None or rule.match_amount is None:
        rule.match_amount = await _rule_amount(db, company_id, rule.bank_account_id, rule.match_pattern,
                                               payload.match_amount)
    await db.commit()
    return _rule_to_dict(rule)


@router.delete("/rules/{rule_id}", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/accounting"}, summary="Delete a bank matching rule.")
async def delete_recon_rule(
    rule_id: uuid.UUID,
    company_id: uuid.UUID = Depends(get_current_company_id),
    _: None = require_permission("manage_accounting"),
    db: AsyncSession = Depends(get_session),
) -> dict:
    rule = await _locked_rule(db, company_id, rule_id)
    await db.delete(rule)
    await db.commit()
    return {"deleted": str(rule_id)}


# ── Helper ────────────────────────────────────────────────────────────────────

async def _get_recon_and_line(
    db: AsyncSession,
    session_id: uuid.UUID,
    line_id: uuid.UUID,
    company_id: uuid.UUID,
) -> tuple[ReconciliationSession, BankStatementLine]:
    recon, bank = await _lock_recon(db, session_id, company_id, editable=True)
    sl = (await db.execute(
        select(BankStatementLine).where(
            BankStatementLine.id == line_id,
            BankStatementLine.reconciliation_id == session_id,
            BankStatementLine.company_id == company_id,
        ).with_for_update()
    )).scalar_one_or_none()
    if not sl:
        raise HTTPException(status_code=404, detail=catalog_refusal("acct.err_statement_line_not_found"))
    return recon, sl


# ── Period Lock + Fiscal Year Close ──────────────────────────────────────────


# ---------------------------------------------------------------------------
# Cash flow statement
# ---------------------------------------------------------------------------

def _cash_flow_category(account_map: dict[str, Account], code: str) -> str:
    """The account's own section, else the nearest parent account's, else operating.
    Cycle-safe."""
    seen: set[str] = set()
    acc = account_map.get(code)
    while acc is not None and acc.code not in seen:
        if acc.cash_flow_category in CASH_FLOW_CATEGORIES:
            return acc.cash_flow_category
        seen.add(acc.code)
        acc = account_map.get(acc.parent_code) if acc.parent_code else None
    return "operating"


def _split_cash_movement(
    cash_delta: Decimal, contras: list[tuple[str, Decimal]], base: str,
) -> list[tuple[str, Decimal]]:
    """Apportion one entry's cash movement across the accounts it moved against.

    An entry may touch cash once and several other accounts at once (one payment
    settling several invoices, a bill paid net of a discount), so the movement is
    split in proportion to each contra leg. The rounding residual lands on the
    largest leg, ties broken by account code, so the same entry always splits the
    same way on replay.
    """
    total = money_total(abs(v) for _, v in contras)
    if not contras or total == 0:
        return []
    out: list[tuple[str, Decimal]] = []
    for code, val in contras:
        out.append((code, round_money(cash_delta * (abs(val) / total), base)))
    residual = cash_delta - money_total(v for _, v in out)
    if residual != 0:
        biggest = max(range(len(out)), key=lambda i: (abs(contras[i][1]), contras[i][0]))
        out[biggest] = (out[biggest][0], out[biggest][1] + residual)
    return out


@router.get("/cash-flow", openapi_extra={"x-celerp-agent": True}, summary="Show the cash flow statement for a period.")
async def cash_flow(
    date_from: str | None = None,
    date_to: str | None = None,
    company_id: uuid.UUID = Depends(get_current_company_id),
    _: None = require_permission("view_financial_reports"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Cash flow statement, direct and indirect, over the same posted entries.

    Direct reads every entry that moved cash and sorts the movement by what it
    moved against. Indirect starts from the period's profit and adjusts for the
    movement in every other non-cash account.

    The two agree by construction rather than by tolerance: a balanced entry set
    means the change in cash is exactly the negative of the change in everything
    else, which is what the indirect side computes. There is no exchange-rate
    reconciling item because every posting is stored in base currency at its own
    date, so a cash balance is never restated after the fact.

    Cash comes from the ledger. A bank account holding an opening balance that no
    journal entry carries is listed in `unbacked_bank_openings`, so the gap between
    that account and the books is reported rather than closed behind the reader's
    back with a figure the ledger does not support.
    """
    _require_date_range(date_from, date_to)

    accounts = (
        await session.execute(select(Account).where(Account.company_id == company_id))
    ).scalars().all()
    account_map = {a.code: a for a in accounts}

    banks = (
        await session.execute(select(BankAccount).where(BankAccount.company_id == company_id))
    ).scalars().all()
    cash_codes = cash_accounts(accounts, banks, await current_settings(session, company_id))

    base = await _base_currency(session, company_id)
    posted = await journal_rows(session, company_id)

    opening_cash = Decimal(0)
    by_category: dict[str, dict[str, Decimal]] = {c: {} for c in ("operating", "investing", "financing")}
    non_cash_movement: dict[str, Decimal] = {}
    profit_movement = Decimal(0)
    period_cash = Decimal(0)

    for _je_id, state, ts in posted:
        cash_delta = Decimal(0)
        contras: list[tuple[str, Decimal]] = []
        for entry in state.get("entries", []):
            code = entry.get("account")
            amounts = _line_amounts(entry)
            if not code or amounts is None:
                continue
            signed = amounts[0] - amounts[1]
            if code in cash_codes:
                cash_delta = money_total((cash_delta, signed))
            else:
                contras.append((code, signed))
        if cash_delta == 0 and not contras:
            continue
        # Dateless entries count as pre-period, matching every other report.
        if date_from and (not ts or ts < date_from):
            opening_cash = money_total((opening_cash, cash_delta))
            continue
        if ts and date_to and ts > date_to:
            continue
        period_cash = money_total((period_cash, cash_delta))
        if cash_delta != 0:
            for code, share in _split_cash_movement(cash_delta, sorted(contras), base):
                cat = _cash_flow_category(account_map, code)
                by_category[cat][code] = by_category[cat].get(code, Decimal(0)) + share
        for code, signed in contras:
            acc = account_map.get(code)
            atype = acc.account_type if acc else "unknown"
            if atype in ("revenue", "expense", "cogs"):
                profit_movement = money_total((profit_movement, signed))
            else:
                non_cash_movement[code] = money_total((non_cash_movement.get(code, Decimal(0)), signed))

    def _lines(cat: str) -> list[dict]:
        # Sorted by code: stable across replays, unlike dict encounter order.
        return [
            {
                "code": code,
                "name": account_map[code].name if code in account_map else code,
                "amount": money_text(amount, base),
            }
            for code, amount in sorted(by_category[cat].items())
            if amount != 0
        ]

    direct_sections = {}
    direct_total = Decimal(0)
    for cat in ("operating", "investing", "financing"):
        lines = _lines(cat)
        subtotal = money_total(l["amount"] for l in lines)
        direct_total = money_total((direct_total, subtotal))
        direct_sections[cat] = {"lines": lines, "total": money_text(subtotal, base)}

    # Revenue and expenses are credit-normal and debit-normal respectively, so the
    # summed debit-credit movement across them is the negative of the profit.
    net_profit = -profit_movement
    adjustments = [
        {
            "code": code,
            "name": account_map[code].name if code in account_map else code,
            # Cash moves opposite to a non-cash balance: stock bought (a debit)
            # consumes cash, a supplier balance taken on (a credit) preserves it.
            "amount": money_text(-amount, base),
        }
        for code, amount in sorted(non_cash_movement.items())
        if amount != 0
    ]
    indirect_total = net_profit - money_total(non_cash_movement.values())

    closing_cash = opening_cash + period_cash
    posted_ids = {je_id for je_id, _s, _t in posted}
    unbacked = [
        {
            "bank_account_id": str(b.id),
            "bank_name": b.bank_name,
            "chart_account_code": b.chart_account_code,
            "opening_balance": money_text(to_decimal(b.opening_balance), base),
        }
        for b in banks
        if b.opening_balance and _opening_je_id(b.id) not in posted_ids
    ]
    return {
        "date_from": date_from,
        "date_to": date_to,
        "cash_accounts": sorted(cash_codes),
        # Named per bank account, not a bare count: fixing one means knowing which.
        "unbacked_bank_openings": sorted(unbacked, key=lambda u: u["chart_account_code"]),
        "opening_cash": money_text(opening_cash, base),
        "closing_cash": money_text(closing_cash, base),
        "net_change": money_text(period_cash, base),
        "direct": {
            **direct_sections,
            "total": money_text(direct_total, base),
        },
        "indirect": {
            "net_profit": money_text(net_profit, base),
            "adjustments": adjustments,
            "total": money_text(indirect_total, base),
        },
        # Exact, not approximate: a reconciling item here would mean an entry
        # whose sides do not sum to zero, which is a data fault worth surfacing.
        "balanced": (round_money(direct_total, base) == round_money(period_cash, base)
                     and round_money(indirect_total, base) == round_money(period_cash, base)),
    }


class PeriodLockPayload(BaseModel):
    lock_date: str | None  # ISO date or None to unlock


class PostingAccountIn(BaseModel):
    code: str


async def _posting_accounts(session: AsyncSession, company_id) -> dict:
    from celerp.services.posting_readiness import panel

    return await panel(session, company_id) or {"roles": [], "older_stock": {"candidates": []}}


@router.get("/posting-accounts", openapi_extra={"x-celerp-agent": True}, summary="List the account each posting role uses, such as sales, stock and receivables.")
async def get_posting_accounts(
    company_id: uuid.UUID = Depends(get_current_company_id),
    session: AsyncSession = Depends(get_session),
    _: None = require_permission("manage_accounting"),
) -> dict:
    """Each posting role's account and whether it can take new postings."""
    return await _posting_accounts(session, company_id)


@router.put("/posting-accounts/{role}", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/accounting"}, summary="Choose the account a posting role uses for new postings.")
async def set_posting_account(
    role: str,
    payload: PostingAccountIn,
    company_id: uuid.UUID = Depends(get_current_company_id),
    user=Depends(get_current_user),
    _: None = require_permission("manage_accounting"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Point a role at another account for new postings. Balances already posted stay
    where they are; the earlier account stays with the role for them. Fixing Purchased
    inventory or Retained earnings places older stock that waited on it at once, and
    the notice of missing posting accounts follows what is still missing."""
    from celerp.services.account_roles import set_role
    from celerp.services.lot_origin import place_for_posting_account
    from celerp.services.posting_readiness import notify_unmapped

    await set_role(session, company_id, role, payload.code, user.id)
    await notify_unmapped(session, company_id)
    if role in ("inventory_purchased", "retained_earnings"):
        await place_for_posting_account(session, company_id)
    await session.commit()
    return await _posting_accounts(session, company_id)


class OlderStockMoveIn(BaseModel):
    item_ids: list[str] = []
    code: str = ""
    key: str | None = None


class OlderStockMoveAllIn(BaseModel):
    account: str | None = None
    q: str | None = None
    selection: str = Field(default="", max_length=64)
    code: str = ""
    key: str | None = None


class PlacementCorrectionIn(BaseModel):
    placements: list[str] = []
    kind: str = ""


@router.get("/older-stock", openapi_extra={"x-celerp-agent": True}, summary="List the opening inventory lots placed on inventory accounts automatically, with their moves and corrections.")
async def get_older_stock(
    account: str | None = None,
    q: str | None = None,
    lots_offset: int = Query(0, ge=0),
    placements_offset: int = Query(0, ge=0),
    moves_offset: int = Query(0, ge=0),
    corrections_offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=500),
    company_id: uuid.UUID = Depends(get_current_company_id),
    session: AsyncSession = Depends(get_session),
    _: None = require_permission("manage_accounting"),
) -> dict:
    """Older stock placed automatically: a page of its lots, placements, moves and
    corrections, a summary per inventory account, and the move targets."""
    from celerp.services.lot_origin import older_stock_view

    offsets = {"lots": lots_offset, "placements": placements_offset, "moves": moves_offset,
               "corrections": corrections_offset}
    return await older_stock_view(session, company_id, account, q, offsets, limit)


@router.post("/older-stock/move", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/accounting"}, summary="Move chosen opening inventory lots onto another inventory account, with their value.")
@rerun_after_placing
async def move_older_stock(
    payload: OlderStockMoveIn,
    company_id: uuid.UUID = Depends(get_current_company_id),
    user=Depends(get_current_user),
    _: None = require_permission("manage_accounting"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Move older lots onto another inventory account, their value with them."""
    from celerp.services.lot_origin import move_lot_accounts, older_stock_view

    result = await move_lot_accounts(session, company_id, payload.item_ids, payload.code, payload.key, user.id)
    await session.commit()
    return {**await older_stock_view(session, company_id), "result": result}


@router.post("/older-stock/move-all", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/accounting"}, summary="Move every opening inventory lot that matches the filters onto another inventory account.")
async def move_all_older_stock(
    payload: OlderStockMoveAllIn,
    company_id: uuid.UUID = Depends(get_current_company_id),
    user=Depends(get_current_user),
    _: None = require_permission("manage_accounting"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Move every older lot matching the Older stock filters (``account``, ``q``) onto
    another inventory account as one move, ``selection`` being the fingerprint of the lots
    the user confirmed."""
    from celerp.services.lot_origin import move_matching_lots, older_stock_view

    result = await move_matching_lots(session, company_id, payload.account, payload.q, payload.selection, payload.code,
                                      payload.key, user.id)
    await session.commit()
    return {**await older_stock_view(session, company_id), "result": result}


@router.post("/older-stock/moves/{move_id}/undo", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/accounting"}, summary="Undo an opening inventory move, putting its lots back on the accounts they came from.")
async def undo_older_stock_move(
    move_id: str,
    company_id: uuid.UUID = Depends(get_current_company_id),
    user=Depends(get_current_user),
    _: None = require_permission("manage_accounting"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Put the lots of one move back on the accounts they came from."""
    from celerp.services.lot_origin import older_stock_view, undo_lot_move

    await undo_lot_move(session, company_id, move_id, user.id)
    await session.commit()
    return await older_stock_view(session, company_id)


@router.post("/older-stock/retry", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/accounting"}, summary="Try again to place the opening inventory still waiting for an account.")
async def retry_older_stock(
    company_id: uuid.UUID = Depends(get_current_company_id),
    _: None = require_permission("manage_accounting"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Try placing the older stock still awaiting an account again, after a failure."""
    from celerp.services.lot_origin import older_stock_view, place_unplaced_stock

    placed = await place_unplaced_stock(session, company_id)
    await session.commit()
    return {**await older_stock_view(session, company_id), "result": {"placed": placed}}


@router.post("/older-stock/corrections", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/accounting"}, summary="Correct how opening inventory placements booked their difference.")
async def correct_older_stock(
    payload: PlacementCorrectionIn,
    company_id: uuid.UUID = Depends(get_current_company_id),
    user=Depends(get_current_user),
    _: None = require_permission("manage_accounting"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Correct how placements treated their difference: book it against retained
    earnings, or leave it unresolved."""
    from celerp.services.lot_origin import correct_placements, older_stock_view

    corrected = await correct_placements(session, company_id, payload.placements, payload.kind, user.id)
    await session.commit()
    return {**await older_stock_view(session, company_id), "result": {"corrected": corrected}}


class CloseYearPayload(BaseModel):
    fiscal_year_end: str  # ISO date, e.g. "2025-12-31"


@router.get("/period-lock", openapi_extra={"x-celerp-agent": True}, summary="Show the date the books are locked through.")
async def get_period_lock(
    company_id: uuid.UUID = Depends(get_current_company_id),
    session: AsyncSession = Depends(get_session),
    _: None = require_permission("manage_accounting"),
) -> dict:
    from celerp.models.company import Company
    company = await session.get(Company, company_id)
    return _period_lock_state(company.settings or {})


def _period_lock_state(settings: dict) -> dict:
    return {
        "lock_date": settings.get("lock_date"),
        "lock_date_set_by": settings.get("lock_date_set_by"),
        "lock_date_set_at": settings.get("lock_date_set_at"),
        # The accountant's lock date that binds these books, beside their own.
        "firm_lock": peer_journals.firm_lock(settings),
    }


class PeerJournalRecord(BaseModel):
    entity_id: str = Field(min_length=1, max_length=512)
    event_type: str = Field(max_length=64)
    data: dict
    source: str = Field(max_length=32)
    idempotency_key: str = Field(max_length=1024)
    source_revision: SourceRevision = None


class PeerJournalBatch(BaseModel):
    records: list[PeerJournalRecord] = Field(..., max_length=500)


@router.get("/peer/journals", openapi_extra=agent_excluded("machine"))
async def peer_journal_feed(
    after: str = Query("", max_length=512),
    auth: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """This company's own journal entries, for the client its key belongs to; a
    connected company's key only."""
    return await peer_journals.journal_feed(session, auth, after)


@router.post("/peer/journals", openapi_extra=agent_excluded("machine"))
async def peer_journal_receive(
    body: PeerJournalBatch,
    auth: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """A client's journal entries and its answers to this company's; a connected
    company's key only."""
    if auth.peer is None:
        raise HTTPException(status_code=403, detail=t(peer_access.UNAVAILABLE))
    return await peer_batch(auth, session, body.records)


@router.get("/peer/lock", openapi_extra=agent_excluded("machine"))
async def peer_lock(
    auth: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """This company's lock date, for the client its key belongs to."""
    return await peer_journals.lock_feed(session, auth)


@router.get("/journal-entries/from-accountant", openapi_extra={"x-celerp-agent": True}, summary="List the journal entries the accountant posted in these books, newest first.")
async def journals_from_accountant(
    company_id: uuid.UUID = Depends(get_current_company_id),
    _: None = require_permission("manage_accounting"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """The journal entries the accountant posted in these books, newest first."""
    return {"items": await peer_journals.from_accountant(session, company_id)}


@router.post("/journal-entries/{entity_id}/reverse", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/accounting"}, summary="Reverse a journal entry the accountant posted, or undo that reversal.")
async def reverse_from_accountant(
    entity_id: str,
    company_id: uuid.UUID = Depends(get_current_company_id),
    _: None = require_permission("manage_accounting"),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Reverse a journal entry the accountant posted, or undo that reversal."""
    return await peer_journals.reverse(session, company_id, user.id, entity_id)


@router.get("/journal-entries/{entity_id}/prefill", openapi_extra={"x-celerp-agent": True}, summary="Copy a journal entry's fields into a new entry dated on the first open day.")
async def prefill_journal(
    entity_id: str,
    company_id: uuid.UUID = Depends(get_current_company_id),
    _: None = require_permission("manage_accounting"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """A new journal entry's fields copied from this one, dated on the first open day."""
    return await peer_journals.prefill(session, company_id, entity_id)


class PeerHoldFix(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: str = Field(pattern="^(use|add|unarchive)$")
    account: str | None = Field(default=None, min_length=1, max_length=64)
    code: str | None = Field(default=None, min_length=1, max_length=64)


class PeerFundChoices(BaseModel):
    """``all`` the fund of the entry and of every line ``lines`` (line number -> choice) does
    not choose for; a choice is a fund id or "unrestricted", and none is no choice."""
    model_config = ConfigDict(extra="forbid")
    all: str | None = Field(default=None, max_length=128)
    lines: dict[str, str | None] = Field(default_factory=dict, max_length=1000)


class PeerHeldFunds(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int
    choices: PeerFundChoices
    request_key: str = Field(min_length=1, max_length=128)


class PeerReviewAnswer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account: str = Field(min_length=1, max_length=64)
    use: str | None = Field(default=None, min_length=1, max_length=64)
    add: str | None = Field(default=None, min_length=1, max_length=64)


class PeerReview(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_company_id: uuid.UUID
    finish: bool = False
    answers: list[PeerReviewAnswer] = Field(default_factory=list, max_length=1000)


async def _held_fund_lines(session: AsyncSession, company_id: uuid.UUID, items: list[dict]) -> None:
    """Give each listed item held for funds ``fund_lines``: per line, the account it posts to
    and that account's posted balance per fund id (UNRESTRICTED for the unrestricted group)
    from the fund balance sheet's query, signed on the account's normal side as the ledger
    reports it."""
    held = [item for item in items if waits_for_funds(item.get("fix"))]
    if not held:
        return
    types = dict((await session.execute(select(Account.code, Account.account_type).where(
        Account.company_id == company_id))).all())
    base = await _base_currency(session, company_id)
    by_account: dict[str, dict[str, str]] = {}
    for fund, accounts in (await fund_account_balances(session, company_id)).items():
        for code, amount in accounts.items():
            normal = amount if _is_debit_normal(types.get(code, "unknown")) else -amount
            by_account.setdefault(code, {})[fund or UNRESTRICTED] = money_text(normal, base)
    for item in held:
        item["fund_lines"] = [{"account": code, "balances": by_account.get(code, {}) if code else {}}
                              for code in held_accounts(item["fix"])]


@router.get("/peer/holds", openapi_extra={"x-celerp-agent": True}, summary="List the records a connected company sent that wait for one of their accounts to be fixed.")
async def peer_holds(
    company_id: uuid.UUID = Depends(get_current_company_id),
    _: None = require_permission("manage_accounting"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Records a connected company sent that wait for one of their accounts to be fixed or
    for a fund on each line (each such line with its account's balance per fund), and the
    accounts sync added here, newest first; each added account says whether it can still be
    removed, or why it can only be archived."""
    added = await peer_accounts.added(session, company_id)
    for item in added:
        item["why"] = await removal_problem(session, company_id, item["code"])
        item["removable"] = item["why"] is None
    items = await peer_accounts.holds(session, company_id)
    await _held_fund_lines(session, company_id, items)
    return {"items": items, "added": added}


class PeerAddedAction(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: str = Field(pattern="^(keep|archive|remove)$")


@router.post("/peer/added/{item_id}", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/accounting"}, summary="Keep, archive or remove an account the accountant sync added.")
async def settle_peer_added(
    item_id: str,
    body: PeerAddedAction,
    company_id: uuid.UUID = Depends(get_current_company_id),
    _: None = require_permission("manage_accounting"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Keep an account sync added, archive it, or remove it while it is unused; each
    closes its notice. Remove also drops the link, so a later record adds it again."""
    item = await peer_accounts.added_item(session, company_id, item_id)
    code = (item.fix or {}).get("code")
    if body.action == "archive":
        await change_account(session, company_id, code, is_active=False)
    elif body.action == "remove":
        await remove_account(session, company_id, code)
    await peer_accounts.close_added(session, item, removed=body.action == "remove")
    await session.commit()
    return {"ok": True}


@router.post("/peer/holds/{item_id}/fix", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/accounting"}, summary="Fix a record held by the accountant sync by choosing another account or adding a new one.")
async def fix_peer_hold(
    item_id: str,
    body: PeerHoldFix,
    company_id: uuid.UUID = Depends(get_current_company_id),
    _: None = require_permission("manage_accounting"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Use another account for a held record's account, add it under a free code, or
    unarchive the account it posts to; the record posts on the next sync, and until then
    it shows as fixed (a sync that holds it again replaces its fix)."""
    item = await peer_accounts.held_item(session, company_id, item_id)
    if body.action == "unarchive":
        if (item.fix or {}).get("kind") != "archived" or not item.fix.get("local"):
            raise HTTPException(status_code=422, detail=t("acct.err_record_not_held_by_archived_account"))
        await change_account(session, company_id, item.fix["local"], is_active=True)
    else:
        await peer_accounts.fix_hold(session, company_id, item, action=body.action,
                                     account=body.account, code=body.code)
    item.fix = {**item.fix, "fixed": True}
    item.reason = peer_attention.stored(catalog_refusal("sync_accounts.fixed"))
    await session.commit()
    return {"ok": True}


@router.post("/peer/holds/{item_id}/funds", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "request_key", "x-celerp-agent-result-permissions": ["edit_inventory_amounts", "finalize_documents", "fulfill_documents", "record_payments", "set_inventory_prices", "set_sales_doc_prices", "view_contacts", "view_inventory_costs"]}, summary="Post a record held by the accountant sync once its funds are chosen.")
async def post_peer_hold_funds(
    item_id: str,
    body: PeerHeldFunds,
    company_id: uuid.UUID = Depends(get_current_company_id),
    user=Depends(get_current_user),
    _: None = require_permission("manage_accounting"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Post a record held for funds (a journal from the accountant or the client, or a
    connected company's document) with the fund chosen for it and each line; the posting is
    judged as this user's, and nothing posts while it is refused."""
    await locked_authority(session, company_id, user.id, ("manage_accounting",))
    posted = await peer_journals.post_held(
        session, company_id, item_id, revision=body.revision, every=body.choices.all,
        lines=body.choices.lines, request_key=body.request_key, actor_id=user.id)
    await session.commit()
    return posted


@router.get("/peer/review", openapi_extra={"x-celerp-agent": True}, summary="List each client whose accounts wait for review by this company, with the accounts.")
async def peer_review(
    company_id: uuid.UUID = Depends(get_current_company_id),
    _: None = require_permission("manage_accounting"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Each client whose accounts wait for this company's review, with the accounts."""
    return {"companies": await peer_accounts.review(session, company_id)}


@router.post("/peer/review", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/accounting"}, summary="Link or add a client's reviewed accounts, or finish the review.")
async def answer_peer_review(
    body: PeerReview,
    company_id: uuid.UUID = Depends(get_current_company_id),
    _: None = require_permission("manage_accounting"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Link or add a client's reviewed accounts; ``finish`` ends the review."""
    await peer_accounts.answer_review(
        session, company_id, body.source_company_id,
        [a.model_dump(exclude_none=True) for a in body.answers], body.finish)
    await session.commit()
    return {"ok": True}


@router.post("/period-lock", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/accounting"}, summary="Lock the books through a date so nothing earlier can change, or unlock them.")
async def set_period_lock(
    payload: PeriodLockPayload,
    company_id: uuid.UUID = Depends(get_current_company_id),
    user: object = Depends(get_current_user),
    _: None = require_permission("manage_accounting"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Lock the books through ``lock_date``, or unlock them. Older stock a lock held back
    is placed at once when the lock no longer covers today; placing never fails the
    lock change (place_after_lock_change)."""
    from celerp.services.lot_origin import place_after_lock_change

    company = await locked_company(session, company_id)
    if payload.lock_date:
        _require_iso_date(payload.lock_date, t("migration.lock_date"))
    write_period_lock(company, payload.lock_date, user.id)
    await place_after_lock_change(session, company_id)
    company = await locked_company(session, company_id)  # placing rolled back expires the row
    settings = company.settings
    await session.commit()
    return _period_lock_state(settings)


@router.post("/close-year", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/accounting", "x-celerp-agent-result-permissions": "*"}, summary="Close a fiscal year, moving the year's net income to retained earnings.")
async def close_fiscal_year(
    payload: CloseYearPayload,
    company_id: uuid.UUID = Depends(get_current_company_id),
    user: object = Depends(get_current_user),
    _: None = require_permission("manage_accounting"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Close a fiscal year: zero revenue + expense accounts, transfer net income to Retained Earnings."""
    year_end = payload.fiscal_year_end
    try:
        _require_iso_date(year_end, "fiscal_year_end")
    except HTTPException:
        raise HTTPException(status_code=422, detail=refusal(
            "accounting.year_end_invalid",
            f"{year_end} is not a date. Enter the last day of the year to close as YYYY-MM-DD.",
            value=year_end)) from None
    company = await locked_company(session, company_id)
    stored_start = (company.settings or {}).get("fiscal_year_start")
    try:
        start_month = fiscal_year_start_month(stored_start)
    except ValueError:
        raise HTTPException(status_code=422, detail=refusal(
            "accounting.fiscal_year_start_invalid",
            f"This company's fiscal year start {stored_start} is not the first day of a month. "
            "Set Fiscal year start in Company Details, then close the year.",
            value=str(stored_start))) from None
    last_end = last_fiscal_year_end(date.fromisoformat(year_end), start_month)
    if last_end is None:
        first_end = first_fiscal_year_end(start_month).isoformat()
        raise HTTPException(status_code=422, detail=refusal(
            "accounting.year_end_before_first",
            f"No fiscal year ends on or before {year_end}. With this company's fiscal year start, "
            f"the first year end is {first_end}.",
            value=year_end, year_end=first_end))
    if last_end.isoformat() != year_end:
        # The last fiscal year end on or before the entered date, so following it never
        # closes the open year.
        suggested = last_end.isoformat()
        raise HTTPException(status_code=422, detail=refusal(
            "accounting.year_end_not_fiscal",
            f"{year_end} is not the last day of a fiscal year. With this company's fiscal year "
            f"start, the last year end on or before that date is {suggested}. To close that year, "
            f"enter {suggested}, or change Fiscal year start in Company Details.",
            value=year_end, year_end=suggested))
    settings = company.settings or {}
    currency = books_currency(settings)
    results = {code for code, kind in (await session.execute(
        select(Account.code, Account.account_type).where(Account.company_id == company_id))).all()
        if kind in ("revenue", "expense", "cogs")}
    held = await fund_account_balances(session, company_id, as_of=year_end)
    funds = await funds_by_id(session, company_id, {f for f in held if f})

    # Each fund (None: the unrestricted group) closes on its own lines: whatever balance an
    # income or expense account carries is reversed so it starts the new year at zero, and
    # the fund's net income (balance = debit - credit, so negating it nets income less
    # costs) goes to its own net assets: restricted net assets for a restricted fund,
    # retained earnings otherwise. A profit is credited, a loss debited.
    closing_entries: list[dict] = []
    net_assets: list[tuple[dict, AccountRole]] = []  # each fund's net income line, then its role
    net_income = Decimal("0")
    for fund_id, by_account in held.items():
        tag = {"fund_id": fund_id} if fund_id else {}
        fund_net = Decimal("0")
        for code in sorted(results & by_account.keys()):
            balance = round_money(by_account[code], currency)
            if not balance:
                continue
            closing_entries.append({"account": code, "debit": to_stored_float(max(-balance, Decimal(0))),
                                    "credit": to_stored_float(max(balance, Decimal(0))), **tag})
            fund_net = money_total((fund_net, to_decimal(balance).copy_negate()))
        if fund_net:
            restricted = (funds.get(fund_id or "") or {}).get("restricted")
            closing_entries.append({"account": None, "debit": to_stored_float(max(-fund_net, Decimal(0))),
                                    "credit": to_stored_float(max(fund_net, Decimal(0))), **tag})
            net_assets.append((closing_entries[-1], AccountRole.RESTRICTED_NET_ASSETS if restricted
                               else AccountRole.RETAINED_EARNINGS))
        net_income = money_total((net_income, fund_net))

    if not closing_entries:
        raise HTTPException(status_code=422, detail=t("acct.err_close_nothing"))
    roles = await resolve_many(session, company_id, {role for _, role in net_assets})
    for line, role in net_assets:
        line["account"] = roles[role]

    # Cycle-aware: re-closing the same year after an unlock-edit cycle posts a NEW residual
    # entry under the next cycle, never the first close's id answering with nothing posted.
    cycle = len(await _year_closes(session, company_id, year_end))
    je_id = f"je:close:{year_end}{f':{cycle}' if cycle else ''}"
    await post_fund_movement(
        session, company_id, je_id=je_id, kind=YEAR_CLOSE, entries=closing_entries,
        ts=date.fromisoformat(year_end), reason=f"Fiscal year close {year_end}", actor=user.id,
        details={"year_end": year_end})
    write_period_lock(company, year_end, user.id)
    await session.commit()

    return {
        "je_id": je_id,
        "year_end": year_end,
        "net_income": money_text(net_income, currency),
        "currency": currency,
        "entries_count": len(closing_entries),
        "lock_date": year_end,
    }


async def _year_closes(session: AsyncSession, company_id: uuid.UUID, year_end: str) -> list[str]:
    """The closes posted for ``year_end`` (je:close:<year end>, then :1, :2 for each re-close),
    in cycle order."""
    ids = (await session.execute(select(Projection.entity_id).where(
        Projection.company_id == company_id, Projection.entity_type == "journal_entry",
        (Projection.entity_id == f"je:close:{year_end}")
        | Projection.entity_id.startswith(f"je:close:{year_end}:", autoescape=True)))).scalars().all()
    return sorted(ids, key=lambda je: int(je.rsplit(":", 1)[1]) if je.count(":") > 2 else 0)


class ReverseClosePayload(BaseModel):
    reason: str = Field(min_length=1)


@router.post("/close-year/{year_end}/reverse", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/accounting", "x-celerp-agent-result-permissions": "*"}, summary="Undo the latest close of a fiscal year.")
async def reverse_year_close(
    year_end: str,
    payload: ReverseClosePayload,
    company_id: uuid.UUID = Depends(get_current_company_id),
    user: object = Depends(get_current_user),
    _: None = require_permission("manage_accounting"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Undo the latest close of ``year_end`` by its reversal on the year end, so every fund's
    income and expense balances return. The year must be open again (unlocked) first.
    Repeat-safe: the same reversal sent again answers with the reversal it posted; one with
    another reason is refused."""
    await locked_company(session, company_id)
    closes = await _year_closes(session, company_id, year_end)
    if not closes:
        raise HTTPException(status_code=404, detail=catalog_refusal("accounting.close_not_found", year_end=year_end))
    posted = await post_fund_movement(
        session, company_id, request_key=f"reverse:{closes[-1]}", request=payload.model_dump(mode="json"),
        kind=YEAR_CLOSE, reverses=closes[-1], ts=date.fromisoformat(year_end), reason=payload.reason, actor=user.id)
    await session.commit()
    return posted
