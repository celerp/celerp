# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Where each card dispute on a payment stands, one line each, under the payment's reference:
on an invoice's payment history and on a payment kept among the unmatched payments."""
from __future__ import annotations

from fasthtml.common import Div

from celerp.services.payments import dispute_status_key
from ui.i18n import t


def dispute_notes(disputes: dict | None) -> list:
    """One muted line per dispute in *disputes* (a payment's ``disputes``) saying where it stands."""
    return [Div(t("documents.dispute_status", status=t(dispute_status_key(d))), cls="text-muted small")
            for d in (disputes or {}).values()]
