# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: MIT

"""Which chart accounts can take money, and which changes to the chart would leave a
bank account posting to an account that cannot."""

from __future__ import annotations

import uuid

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from celerp.accounting_roles import catalog_refusal
from celerp.services.company_lock import lock_company
from celerp_accounting.models import Account, BankAccount
from ui.i18n import t


def require_open_account(acc: Account | None, code: str) -> Account:
    """422 unless *acc* (the chart row for *code*) exists and is active."""
    if acc is None:
        raise HTTPException(status_code=422, detail=t("acct.err_account_unknown", code=code))
    if not acc.is_active:
        raise HTTPException(status_code=422, detail=t("acct.err_account_archived", code=code))
    return acc


async def require_money_account(session: AsyncSession, company_id: uuid.UUID, code: str) -> Account:
    """422 unless *code* is one of the company's active asset accounts. It is read under
    the company lock, so it cannot be archived or retyped until the caller's transaction
    ends."""
    await lock_company(session, company_id)
    acc = await session.scalar(select(Account).where(Account.company_id == company_id, Account.code == code))
    require_open_account(acc, code)
    if acc.account_type != "asset":
        raise HTTPException(status_code=422, detail=t(
            "acct.err_account_not_money", code=code, type=t(f"enum.account_type.{acc.account_type}")))
    return acc


async def check_account_change(
    session: AsyncSession, company_id: uuid.UUID, acc: Account, *,
    account_type: str | None, is_active: bool | None,
) -> None:
    """422 when archiving *acc* or changing its type away from asset would leave an active
    bank account posting to it. The caller holds *acc* FOR UPDATE."""
    archives = is_active is False and acc.is_active
    retypes = account_type is not None and account_type != acc.account_type and acc.account_type == "asset"
    if not (archives or retypes):
        return
    banks = (await session.scalars(
        select(BankAccount.bank_name).where(
            BankAccount.company_id == company_id, BankAccount.chart_account_code == acc.code,
            BankAccount.is_active.is_(True)).order_by(BankAccount.bank_name)
    )).all()
    if banks:
        raise HTTPException(status_code=422, detail=(
            t("acct.err_account_code_belongs_active_bank_account", code=acc.code, banks=', '.join(banks))))


def mixed_currency_refusal(code: str, banks: list[tuple[str, str]]) -> dict | None:
    """The refusal for ledger account *code* when the bank accounts on it, as ``(name,
    currency)`` pairs, are kept in more than one currency: its balance could then be read in
    none of them. ``None`` when they share one."""
    if len({currency for _, currency in banks}) < 2:
        return None
    return catalog_refusal("acct.err_bank_code_mixed_currencies", account=code,
             banks=", ".join(f"{name} ({currency})" for name, currency in sorted(banks)))


async def bank_currency_refusal(
    session: AsyncSession, company_id: uuid.UUID, code: str, name: str, currency: str,
    bank_id: uuid.UUID | None = None,
) -> dict | None:
    """Every writer of a bank account's currency or ledger account asks this first: the
    refusal when keeping bank *name* (*bank_id*, ``None`` for a new one) on *code* in
    *currency* would give that ledger account a second bank currency, else ``None``. Banks
    archived or not all count: their entries stay on the account."""
    others = (await session.execute(
        select(BankAccount.bank_name, BankAccount.currency).where(
            BankAccount.company_id == company_id, BankAccount.chart_account_code == code,
            *([BankAccount.id != bank_id] if bank_id else []))
    )).all()
    return mixed_currency_refusal(code, [(n, c) for n, c in others] + [(name, currency)])
