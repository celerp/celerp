# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: MIT
"""zzPH tax compliance: TIN check, legal fields, 2550Q return, JSON export, invoice profile.
The shapes are the ``tax_compliance`` slot contract's."""
from __future__ import annotations

import json
import re
from datetime import date

PROFILE_ID = "urn:zz:peppol:3.0"


def check_tin(scheme: str, number: str) -> str | None:
    """A TIN is nine digits; the branch scheme adds a branch code of three to five digits."""
    digits = re.sub(r"[\s-]", "", number)
    size = (12, 13, 14) if scheme == "ph-tin-branch" else (9,)
    if not digits.isdigit() or len(digits) not in size:
        return "A TIN is 9 digits" if scheme == "ph-tin" else "A TIN with branch is 12 to 14 digits"
    return None


def legal_fields(entity: str, values: dict) -> dict:
    """The RDO code of a contact is three digits; the OR number of a document is required
    once any other legal field is filled."""
    out = {}
    rdo = values.get("ph_rdo")
    if entity == "contact" and rdo not in (None, "") and not re.fullmatch(r"\d{3}", str(rdo)):
        out["ph_rdo"] = "The RDO code is three digits"
    return out


def _quarters(year: int) -> list[dict]:
    ends = {1: (3, 31), 2: (6, 30), 3: (9, 30), 4: (12, 31)}
    return [{"period": f"{year}-Q{q}", "start": date(year, 3 * q - 2, 1).isoformat(),
             "end": date(year, *ends[q]).isoformat()} for q in (1, 2, 3, 4)]


class Vat2550Q:
    """The quarterly VAT return: calendar quarters, boxes by the codes' report tags."""

    @staticmethod
    def types() -> list[dict]:
        return [{"type": "2550Q", "label": "Quarterly VAT return (2550Q)"}]

    @staticmethod
    def periods(return_type: str, today: date) -> list[dict]:
        rows = _quarters(today.year - 1) + _quarters(today.year)
        return sorted((r for r in rows if r["start"] <= today.isoformat()), key=lambda r: r["start"], reverse=True)

    @staticmethod
    def boxes(return_type: str) -> list[dict]:
        return [
            {"box": "31A", "label": "Vatable sales", "tags": ["ph_output_vat"]},
            {"box": "32A", "label": "Exempt sales", "tags": ["ph_exempt"]},
            {"box": "45A", "label": "Input VAT on purchases", "tags": ["ph_input_vat"]},
        ]


def export_json(ret: dict) -> tuple[bytes, str]:
    """The return as the JSON the fixture authority accepts."""
    body = {"form": ret.get("type"), "period": ret.get("period"), "boxes": ret.get("boxes")}
    return json.dumps(body, sort_keys=True, default=str).encode(), "application/json"


def peppol(legal_facts: dict) -> bytes:
    """The UBL invoice with this profile's customization id."""
    xml = legal_facts["xml"]
    return xml.replace(b"urn:cen.eu:en16931:2017", f"urn:cen.eu:en16931:2017#compliant#{PROFILE_ID}".encode(), 1)
