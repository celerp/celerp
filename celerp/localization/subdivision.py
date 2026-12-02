# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Structured subdivisions: the ISO 3166-2 code an address or a location carries, checked
against the subdivisions the applied country pack lists for the address country.

``check_subdivision`` is the one rule both writers (contact addresses and company locations)
apply; ``subdivisions`` is the list a picker offers.
"""
from __future__ import annotations

from fastapi import HTTPException

from celerp.accounting_roles import catalog_refusal
from celerp.localization import applied_pack


def subdivisions(settings: dict) -> list[dict]:
    """The subdivisions the applied pack lists, as pack rows ``{code, name}``."""
    return list(applied_pack(settings).get("subdivisions") or [])


def check_subdivision(address: dict | None, settings: dict) -> None:
    """Refuse an address whose ``subdivision`` is not listed for its country (ISO alpha-2) by
    the applied pack (422); a pack of another country lists none for it. An empty code clears
    it and always passes."""
    code = (address or {}).get("subdivision")
    if not code:
        return
    country = (address or {}).get("country")
    if not country:
        raise HTTPException(status_code=422, detail=catalog_refusal("subdivision.err_no_country"))
    # A pack's code is its country, test packs prefixed "zz"; the company with no pack lists none.
    pack_country = ((settings.get("localization") or {}).get("country") or "").removeprefix("zz")
    if pack_country != country.upper() or code not in {s["code"] for s in subdivisions(settings)}:
        raise HTTPException(status_code=422, detail=catalog_refusal(
            "subdivision.err_not_listed", code=code, country=country))
