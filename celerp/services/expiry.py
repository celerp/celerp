"""A lot's expiry standing: expired, expiring within a window, or neither.

The one rule the dashboard, the Expiring Items report and the expiring-stock notice
share. Only stock on hand counts (``lot_origin.in_stock`` with a quantity above zero).
A lot marked Expired is expired whatever its date; otherwise a lot whose date has
passed is expired, and one whose date falls between today and the end of the window
is expiring. A lot that expires today is still expiring. Nothing here changes a
lot's status.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from celerp.services.lot_origin import in_stock

EXPIRING_DAYS = 30


@dataclass(frozen=True)
class Expiry:
    expires_on: date | None
    days_left: int | None
    expired: bool


def _expiry_date(value) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10]) if value else None
    except ValueError:
        return None


def lot_expiry(state: dict | None, today: date, days: int = EXPIRING_DAYS) -> Expiry | None:
    """The lot's standing on ``today``, or None when it is neither expired nor expiring."""
    s = state or {}
    if not in_stock(s) or float(s.get("quantity", 0) or 0) <= 0:
        return None
    expires_on = _expiry_date(s.get("expires_at"))
    days_left = (expires_on - today).days if expires_on else None
    if str(s.get("status") or "").lower() == "expired" or (days_left is not None and days_left < 0):
        return Expiry(expires_on, days_left, True)
    if days_left is not None and days_left <= days:
        return Expiry(expires_on, days_left, False)
    return None
