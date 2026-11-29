# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: MIT
"""Stripe payouts as transfers from the Stripe balance bank account to the bank account
payouts arrive in, both chosen in the books (stripe_deposit_account, stripe_payout_bank)."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

CHOOSE_BANKS = "Choose bank accounts for Stripe payouts"
_REVERSED = ("failed", "canceled")


async def _bank(session, company_id: uuid.UUID, code: str | None):
    """The company's active bank account behind chart account ``code``, or None."""
    from sqlalchemy import select

    from celerp_accounting.models import BankAccount

    if not code:
        return None
    return (await session.execute(select(BankAccount).where(
        BankAccount.company_id == company_id, BankAccount.chart_account_code == code,
        BankAccount.is_active.is_(True)))).scalars().first()


async def record_stripe_payout(company_id: str, payout: dict) -> str:
    """Post one Stripe payout once ("created", or "noop" when already posted or not paid yet):
    a paid payout moves its amount from the Stripe balance bank to the payout bank on the UTC
    day it arrives (key stripe-payout:{id}); one that fails or is canceled after it posted is
    moved back on the company's business day (key stripe-payout:{id}:reversed). Banks not
    chosen, a payout currency a bank does not hold, or a refusal of the transfer raise ValueError with
    the reason the sync lists; nothing is written then."""
    from celerp.accounting_roles import refusals_as
    from celerp.db import SessionLocal
    from celerp.models.company import Company
    from celerp.services.business_time import company_today
    from celerp.services.payments import from_stripe_amount
    from celerp_accounting.models import BankAccount
    from celerp_accounting.routes import TransferCreate, post_transfer, posted_transfer

    cid = uuid.UUID(str(company_id))
    po = str(payout["id"])
    status = payout.get("status")
    paid_key, reversed_key = f"stripe-payout:{po}", f"stripe-payout:{po}:reversed"
    with refusals_as(ValueError):
        async with SessionLocal() as session:
            if await posted_transfer(session, cid, reversed_key) is not None:
                return "noop"
            paid = await posted_transfer(session, cid, paid_key)
            if status == "paid" and paid is None:
                # The banks chosen in the books when the payout arrives.
                settings = (await session.get(Company, cid)).settings or {}
                source = await _bank(session, cid, settings.get("stripe_deposit_account"))
                target = await _bank(session, cid, settings.get("stripe_payout_bank"))
                key = paid_key
                day = datetime.fromtimestamp(int(payout["arrival_date"]), timezone.utc).date()
            elif status in _REVERSED and paid is not None:
                # Moved back between the banks the payout was posted between.
                source = await session.get(BankAccount, uuid.UUID(paid.data["to_bank_account_id"]))
                target = await session.get(BankAccount, uuid.UUID(paid.data["from_bank_account_id"]))
                key = reversed_key
                day = await company_today(session, cid)
            else:
                return "noop"
            if source is None or target is None:
                raise ValueError(CHOOSE_BANKS)
            currency = str(payout.get("currency") or "").upper()
            for bank in (source, target):
                if bank.currency != currency:
                    raise ValueError(f"Payout in {currency}, bank holds {bank.currency}")
            amount = from_stripe_amount(int(payout["amount"]), currency)
            await post_transfer(session, cid, None, TransferCreate(
                from_bank_id=source.id, to_bank_id=target.id, amount=float(amount), date=day,
                description=f"Stripe payout {po}", reference=po, idempotency_key=key))
            await session.commit()
            return "created"
