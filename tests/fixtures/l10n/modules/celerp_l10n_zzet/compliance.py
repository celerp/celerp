# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: MIT
"""zzET tax compliance: TIN check, legal fields, monthly VAT return in Ethiopian months, JSON
export. The shapes are the ``tax_compliance`` slot contract's."""
from __future__ import annotations

import json
import re
from datetime import date, timedelta


def check_tin(scheme: str, number: str) -> str | None:
    """A TIN is ten digits."""
    return None if re.fullmatch(r"\d{10}", re.sub(r"[\s-]", "", number)) else "A TIN is 10 digits"


def legal_fields(entity: str, values: dict) -> dict:
    return {}


def ethiopian_to_gregorian(year: int, month: int, day: int) -> date:
    """The Gregorian day of Ethiopian ``year``-``month``-``day`` (12 months of 30 days, then
    Pagume of 5 or 6)."""
    jdn = 1723856 + 365 + 365 * (year - 1) + year // 4 + 30 * month + day - 31
    return date.fromordinal(jdn - 1721425)


def _months(year: int) -> list[dict]:
    rows = []
    for month in range(1, 14):
        start = ethiopian_to_gregorian(year, month, 1)
        end = ethiopian_to_gregorian(year + 1, 1, 1) if month == 13 else ethiopian_to_gregorian(year, month + 1, 1)
        rows.append({"period": f"{year}-{month:02d}", "start": start.isoformat(),
                     "end": (end - timedelta(days=1)).isoformat()})
    return rows


class MonthlyVat:
    """The monthly VAT return, one per Ethiopian month (Pagume joins as month 13)."""

    @staticmethod
    def types() -> list[dict]:
        return [{"type": "et-vat-m", "label": "Monthly VAT return"}]

    @staticmethod
    def periods(return_type: str, today: date) -> list[dict]:
        year = today.year - 8
        rows = _months(year - 1) + _months(year) + _months(year + 1)
        return sorted((r for r in rows if r["start"] <= today.isoformat()), key=lambda r: r["start"], reverse=True)

    @staticmethod
    def boxes(return_type: str) -> list[dict]:
        return [
            {"box": "10", "label": "Taxable sales", "tags": ["et_output_vat"]},
            {"box": "20", "label": "Taxable purchases", "tags": ["et_input_vat"]},
        ]


def export_json(ret: dict) -> tuple[bytes, str]:
    body = {"return": ret.get("type"), "period": ret.get("period"), "boxes": ret.get("boxes")}
    return json.dumps(body, sort_keys=True, default=str).encode(), "application/json"
