# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Structured invoice exchange: one EN 16931 model (en16931), written and read as UBL (ubl) and
UN/CEFACT CII (cii)."""
from __future__ import annotations

from celerp.exchange.en16931 import Invoice, Unreadable, parse


def read(data: bytes) -> Invoice:
    """The EN 16931 invoice in a received UBL Invoice, UBL CreditNote or CII
    CrossIndustryInvoice, by its root element; Unreadable names what is wrong."""
    from celerp.exchange import cii, ubl

    root = parse(data)
    if root.tag.endswith("}CrossIndustryInvoice"):
        return cii.from_root(root)
    if root.tag.endswith(("}Invoice", "}CreditNote")):
        return ubl.from_root(root)
    raise Unreadable("The file is not a UBL Invoice, UBL CreditNote or CII CrossIndustryInvoice.")
