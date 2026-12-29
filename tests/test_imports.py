# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

"""Import-coverage tests for modules that are hard to exercise via integration tests."""

import os

from celerp.events.types import EventType
from celerp.models.marketplace import MarketplaceConfig


def test_event_type_values() -> None:
    assert EventType.ITEM_CREATED == "item.created"
    assert EventType.CRM_CONTACT_CREATED == "crm.contact.created"
    assert EventType.MFG_ORDER_CREATED == "mfg.order.created"
    assert EventType.DOC_CREATED == "doc.created"
    assert EventType.MP_LISTING_CREATED == "mp.listing.created"
    assert EventType.ACC_JOURNAL_ENTRY_CREATED == "acc.journal_entry.created"
    assert EventType.SYS_COMPANY_CREATED == "sys.company.created"
    assert EventType.ITEM_WORKFLOW_SET == "item.workflow.set"
    assert EventType.ITEM_SPLIT_FROM == "item.split_from"
    assert EventType.ITEM_TRANSFORM == "item.transform"
    assert EventType.ITEM_TRANSFORMED_FROM == "item.transformed_from"
    # Spot-check total count
    assert EventType.DOC_PAYMENT_REFUND_REVERSED == "doc.payment.refund_reversed"
    assert EventType.DOC_PAYMENT_STRIPE_RELEASED == "doc.payment.stripe_released"
    assert EventType.DOC_PAYMENT_DISPUTE_MOVED == "doc.payment.dispute_moved"
    assert EventType.ACC_RECONCILIATION_REOPENED == "acc.reconciliation.reopened"
    assert EventType.ACC_BANK_STATEMENT_DONE == "acc.bank_statement.done"
    assert EventType.ITEM_SUPPLIER_RETURN_UNDONE == "item.supplier_return_undone"
    assert EventType.DOC_SUPPLIER_RETURN_UNDONE == "doc.supplier_return_undone"
    assert EventType.ITEM_INVENTORY_ACCOUNT_MOVED == "item.inventory_account.moved"
    assert EventType.SYS_OLDER_STOCK_PLACED == "sys.older_stock.placed"
    assert EventType.SYS_OLDER_STOCK_CORRECTED == "sys.older_stock.corrected"
    assert EventType.SYS_LOCALIZATION_APPLIED == "sys.localization.applied"
    assert EventType.DOC_STATUTORY == "doc.statutory"
    assert EventType.SYS_ONLINE_FEE_NOTICED == "sys.online_fee.noticed"
    assert EventType.SYS_ONLINE_FEE_WITHDRAWN == "sys.online_fee.withdrawn"
    assert EventType.SYS_RECONCILED_MARK_MARKED == "sys.reconciled_mark.marked"
    assert EventType.SYS_RECONCILED_MARK_UNMARKED == "sys.reconciled_mark.unmarked"
    assert EventType.DOC_LINES_INVOICED == "doc.lines_invoiced"
    assert EventType.DOC_LINES_RETURNED == "doc.lines_returned"
    assert EventType.LIST_FILE_DESCRIPTION_UPDATED == "list.file_description_updated"
    assert len(EventType) == 150


def test_log_level_default_is_info() -> None:
    """Settings.log_level defaults to INFO when LOG_LEVEL env var is unset."""
    # Ensure env var is not set for this test
    env_val = os.environ.pop("LOG_LEVEL", None)
    try:
        # Re-instantiate to pick up clean env
        from pydantic_settings import BaseSettings
        from celerp.config import Settings
        s = Settings()
        assert s.log_level.upper() == "INFO"
    finally:
        if env_val is not None:
            os.environ["LOG_LEVEL"] = env_val


def test_log_level_env_override() -> None:
    """LOG_LEVEL env var is picked up by Settings."""
    os.environ["LOG_LEVEL"] = "debug"
    try:
        from celerp.config import Settings
        s = Settings()
        assert s.log_level.lower() == "debug"
    finally:
        del os.environ["LOG_LEVEL"]



def test_marketplace_config_model_is_importable() -> None:
    assert MarketplaceConfig.__tablename__ == "marketplace_configs"
