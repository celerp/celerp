# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""What the tax codes and tax numbers upgrades left the company to check, each linked to the
page that resolves it: listed on the dashboard banner until an admin closes it, and on the
Taxes settings page while anything is left."""
from __future__ import annotations

from fasthtml.common import A, FT

from celerp.accounting_roles import POSTING_ACCOUNTS_PATH, WITHHOLDING_CORRECTIONS_PATH
from ui.components.encode import safe_url
from ui.i18n import t

# (notice key, catalog key, page that resolves it)
_OUTCOMES = (
    ("country_missing", "dashboard.tax_upgrade_country", "/settings/general?tab=company"),
    ("codes_without_category", "dashboard.tax_upgrade_categories", "/settings/sales?tab=taxes"),
    ("unmapped_roles", "dashboard.tax_upgrade_roles", POSTING_ACCOUNTS_PATH),
    ("bills_awaiting_correction", "dashboard.tax_upgrade_bills", WITHHOLDING_CORRECTIONS_PATH),
    ("unmatched_item_tax_codes", "dashboard.tax_upgrade_items", "/inventory"),
    ("tax_identities_moved", "dashboard.tax_upgrade_identities_moved", "/contacts"),
    ("tax_identities_to_check", "dashboard.tax_upgrade_identities_to_check", "/contacts"),
)


def tax_upgrade_links(settings: dict) -> list[FT]:
    """One link per outcome of the company's upgrade notice left to check, separators between."""
    notice = settings.get("upgrade_notice") or {}
    links = []
    for key, label, href in _OUTCOMES:
        value = notice.get(key)
        if value:
            n = len(value) if isinstance(value, list) else value
            links.append(A(t(label) if value is True else t(label, n=n), href=safe_url(href)))
    return [part for i, link in enumerate(links) for part in (" " if i == 0 else " · ", link)]
