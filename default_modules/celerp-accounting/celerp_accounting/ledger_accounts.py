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


async def banks_on(session: AsyncSession, company_id: uuid.UUID, code: str, *, lock: bool = False) -> list[BankAccount]:
    """Every bank account on ledger account *code*, archived or not, by name; *lock*: their
    rows locked for update, taken in id order and read again."""
    query = select(BankAccount).where(BankAccount.company_id == company_id, BankAccount.chart_account_code == code)
    if lock:
        query = query.order_by(BankAccount.id).with_for_update(key_share=True).execution_options(populate_existing=True)
    else:
        query = query.order_by(BankAccount.bank_name, BankAccount.id)
    return list((await session.execute(query)).scalars())


async def bank_currency_refusal(
    session: AsyncSession, company_id: uuid.UUID, code: str, name: str, currency: str,
    bank_id: uuid.UUID | None = None, together: dict[uuid.UUID, str] | None = None,
) -> dict | None:
    """Every writer of a bank account's currency or ledger account asks this first: the
    refusal when keeping bank *name* (*bank_id*, ``None`` for a new one) on *code* in
    *currency* would give that ledger account a currency none of its other banks is kept in,
    else ``None``: its balance can be read in one currency only. Banks archived or not all
    count: their entries stay on the account. *together* is the currency each bank changed in
    the same action will be kept in, which the others are judged by."""
    together = together or {}
    others = [(b.bank_name, together.get(b.id, b.currency))
              for b in await banks_on(session, company_id, code) if b.id != bank_id]
    if not others or any(c == currency for _, c in others):
        return None
    return catalog_refusal("acct.err_bank_code_mixed_currencies", account=code,
                           banks=", ".join(f"{n} ({c})" for n, c in sorted([*others, (name, currency)])))
