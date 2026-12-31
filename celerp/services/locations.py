# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""A location reference resolves in the caller's company.

One rule for every writer: a location id named by a request, an import row or an event
must be one of the company's own locations. Another company's location, or a value that
is not a location id at all, is refused with ``location.not_found``. ``emit_event`` applies
it to every event it writes, so a route, import, batch, conversion or migration cannot
place anything at a location the company does not hold.

A company has at most one default location (a partial unique index holds it), and
``make_default_location`` is the one way a location becomes the default: under the company's
lock it clears the previous default in the same transaction, for a location created, edited,
imported or restored.
"""
from __future__ import annotations

import uuid
from collections.abc import Sequence

from fastapi import HTTPException
from sqlalchemy import select, update

from celerp.accounting_roles import refusal
from celerp.models.company import Location
from celerp.services.company_lock import lock_company

# The event-data keys that name a local location. ``from_location_id`` is history the
# writer reads from the item itself, so it is never a caller's choice.
LOCATION_REFERENCE_KEYS = ("location_id", "to_location_id")


def _not_found(value) -> HTTPException:
    return HTTPException(status_code=422, detail=refusal(
        "location.not_found",
        f"{value} is not one of this company's locations. Choose a location from "
        "Settings > Inventory > Locations, or add it there first.",
        value=str(value)))


async def require_ship_from(session, company_id, location_id) -> uuid.UUID | None:
    """require_company_location for a document's ship-from location, refused naming that
    location rather than the value given, which may be another company's id."""
    try:
        return await require_company_location(session, company_id, location_id)
    except HTTPException:
        raise HTTPException(status_code=422, detail=refusal(
            "location.ship_from_not_found",
            "The ship-from location is not one of this company's locations. Choose a location from "
            "Settings > Inventory > Locations, or add it there first.")) from None


async def require_company_location(session, company_id, location_id) -> uuid.UUID | None:
    """The location's id when it belongs to the company; None when none is named."""
    if location_id is None or location_id == "":
        return None
    try:
        parsed = location_id if isinstance(location_id, uuid.UUID) else uuid.UUID(str(location_id))
        company = company_id if isinstance(company_id, uuid.UUID) else uuid.UUID(str(company_id))
    except (TypeError, ValueError, AttributeError):
        raise _not_found(location_id)
    found = (await session.execute(
        select(Location.id).where(Location.id == parsed, Location.company_id == company)
    )).scalar_one_or_none()
    if found is None:
        raise _not_found(location_id)
    return parsed


def event_location_references(location_id, data: dict | None) -> list:
    """Every location an event names: its ledger location and the location keys of its
    data, including the new value of a changed location field."""
    data = data or {}
    refs = [location_id, *(data.get(k) for k in LOCATION_REFERENCE_KEYS)]
    changed = data.get("fields_changed")
    if isinstance(changed, dict):
        for key in LOCATION_REFERENCE_KEYS:
            change = changed.get(key)
            if isinstance(change, dict):
                refs.append(change.get("new"))
    seen: list = []
    for ref in refs:
        if ref not in (None, "") and str(ref) not in {str(s) for s in seen}:
            seen.append(ref)
    return seen


async def require_event_locations(session, company_id, location_id, data: dict | None) -> None:
    for ref in event_location_references(location_id, data):
        await require_company_location(session, company_id, ref)


def default_location(locations: Sequence[Location]) -> Location | None:
    """Where stock goes when nothing names a place: the company's only location, else the one
    marked as its default."""
    if len(locations) == 1:
        return locations[0]
    return next((loc for loc in locations if loc.is_default), None)


async def make_default_location(session, company_id, location: Location) -> None:
    """Make ``location`` the company's one default: clear the previous default, then mark this one,
    in the caller's transaction. Taken under the company's lock (already held by a caller that
    read the locations under it), so two of them run one after the other."""
    await lock_company(session, company_id)
    await session.flush()
    await session.execute(
        update(Location).where(Location.company_id == company_id, Location.is_default.is_(True),
                               Location.id != location.id).values(is_default=False)
        .execution_options(synchronize_session="fetch"))
    location.is_default = True
    await session.flush()
