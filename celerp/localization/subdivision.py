# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Structured subdivisions: the ISO 3166-2 code an address or a location carries, checked
against the subdivisions the applied country pack lists for the address country.

``check_subdivision`` is the one rule both writers (contact addresses and company locations)
apply; ``subdivisions`` is the list a picker offers (``subdivision_label`` shows a code); ``subdivision_rule`` is the tax component a
new line takes by the pack's subdivision rules (``line_tax_component`` reads seller and buyer).
"""
from __future__ import annotations

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from celerp.accounting_roles import catalog_refusal
from celerp.localization import applied_pack
from celerp.models.company import Location
from celerp.models.projections import Projection
from celerp.output.document_context import primary_address
from celerp.tax_regimes import doc_side


def subdivisions(settings: dict) -> list[dict]:
    """The subdivisions the applied pack lists, as pack rows ``{code, name}``."""
    return list(applied_pack(settings).get("subdivisions") or [])


def subdivision_names(settings: dict) -> dict[str, str]:
    """The applied pack's subdivision names by code."""
    return {s["code"]: s["name"] for s in subdivisions(settings)}


def subdivision_label(code: str, names: dict[str, str]) -> str:
    """How a picker or a cell shows a code: "Name (CODE)", the bare code when the pack lists none."""
    return f"{names[code]} ({code})" if code in names else code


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


def subdivision_rule(pack: dict, seller: str | None, buyer: str | None) -> str | None:
    """The tax component the first of the pack's subdivision rules that holds names, None when
    none holds. ``buyer_subdivision_differs`` holds only when both subdivisions are known."""
    for rule in pack.get("subdivision_rules") or []:
        when = rule["when"]
        if "subdivision_in" in when:
            holds = buyer in when["subdivision_in"]
        else:
            holds = bool(seller and buyer) and (seller != buyer) == when["buyer_subdivision_differs"]
        if holds:
            return rule.get("prefer_component") or rule.get("territory")
    return None


async def line_tax_component(session: AsyncSession, company_id, settings: dict,
                             contact_id: str | None, doc_type: str | None) -> str | None:
    """The tax component a new line on a document of this type to ``contact_id`` takes
    (subdivision_rule): the company's subdivision is its default location's, the contact's its
    default billing address's; the contact is the buyer on a sales document, the seller on a
    purchase one."""
    pack = applied_pack(settings)
    if not pack.get("subdivision_rules"):
        return None
    own = (await session.scalar(select(Location.address).where(
        Location.company_id == company_id, Location.is_default)) or {}).get("subdivision")
    contact = await session.get(Projection, (company_id, contact_id)) if contact_id else None
    party = primary_address((contact.state if contact else None) or {}, "billing").get("subdivision")
    seller, buyer = (party, own) if doc_side(doc_type) == "purchase" else (own, party)
    return subdivision_rule(pack, seller, buyer)
