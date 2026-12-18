# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""
Connector registry — maps connector name → singleton instance.
Import connectors here; add new ones in one line.
"""
from __future__ import annotations

from celerp.connectors.base import ConnectorBase
from celerp.connectors.celerp import CelerpConnector
from celerp.connectors.quickbooks import QuickBooksConnector
from celerp.connectors.shopify import ShopifyConnector
from celerp.connectors.stripe import StripeConnector
from celerp.connectors.woocommerce import WooCommerceConnector
from celerp.connectors.xero import XeroConnector
from celerp.services.payments import STRIPE

_registry: dict[str, ConnectorBase] = {
    "quickbooks": QuickBooksConnector(),
    "shopify": ShopifyConnector(),
    "woocommerce": WooCommerceConnector(),
    "xero": XeroConnector(),
    STRIPE: StripeConnector(),
    "celerp": CelerpConnector(),
}


def get(name: str) -> ConnectorBase:
    connector = _registry.get(name)
    if not connector:
        available = ", ".join(_registry)
        raise KeyError(f"Unknown connector '{name}'. Available: {available}")
    return connector


def service_name(name: str) -> str:
    """The name a user knows connector *name* by, or *name* itself when unknown."""
    connector = _registry.get(name)
    return connector.display_name if connector else name


def all_connectors() -> list[ConnectorBase]:
    return list(_registry.values())
