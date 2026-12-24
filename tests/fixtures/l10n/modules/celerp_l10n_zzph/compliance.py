# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: MIT
"""zzPH tax compliance: TIN check, legal fields, 2550Q return, JSON export, invoice profile,
clearance transport, fiscal fixtures and submission kinds. The shapes are the
``tax_compliance`` slot contract's."""
from __future__ import annotations

import hashlib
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


# The authority's next answers, set by a test: {"send": ..., "query": ..., "cancel": ...}, each
# "accepted", "rejected", "cancelled", "refused" (a refused cancellation, answered as rejected),
# "timeout" or "raise"; unset, the call succeeds (a cancel answers "cancelled", any other call
# "accepted"). Any answer can be given to any call, so a test can send one the call does not allow.
SCRIPT: dict[str, str] = {}
# Every transport call as (method, operation_id, idempotency_key, handle).
CALLS: list[tuple[str, str, str, str]] = []
# A second build of this module changes every expected fixture digest by setting this.
DIGEST_SALT = ""


def _answer(method: str, operation: dict, handle: str) -> dict:
    CALLS.append((method, operation["operation_id"], operation["idempotency_key"], handle))
    outcome = SCRIPT.get(method, "cancelled" if method == "cancel" else "accepted")
    if outcome == "timeout":
        raise TimeoutError("the authority did not answer")
    if outcome == "raise":
        raise RuntimeError("the transport failed")
    if outcome in ("accepted", "cancelled"):
        ids = {"control_number": f"ZZ-{operation['number']}", "receipt": operation["idempotency_key"][:12]}
        return {"state": outcome, "authority_ids": ids, "message": ""}
    if outcome == "refused":
        return {"state": "rejected", "authority_ids": {}, "message": "The authority refused the cancellation"}
    return {"state": "rejected", "authority_ids": {}, "message": "Buyer TIN not registered"}


class Clearance:
    """Clearance and cancellation with the fixture authority."""

    @staticmethod
    def send(operation: dict, handle: str) -> dict:
        return _answer("send", operation, handle)

    @staticmethod
    def query(operation: dict, handle: str) -> dict:
        return _answer("query", operation, handle)

    @staticmethod
    def cancel(operation: dict, handle: str) -> dict:
        return _answer("cancel", operation, handle)


def _digest(record: dict) -> str:
    return hashlib.sha256((json.dumps(record, sort_keys=True) + DIGEST_SALT).encode()).hexdigest()


def _sale(price: float, rate: float, quantity: float = 1, **document) -> dict:
    return {"currency": "PHP", "line_items": [{"quantity": quantity, "unit_price": price,
                                               "taxes": [{"code": "VAT", "rate": rate}]}], **document}


# The documents of the authority's test environment and the money it expects of each.
FIXTURES = {
    "invoice": (_sale(1000.99, 12),
                {"subtotal": 1000.99, "discount_amount": 0.0, "tax": 120.12, "withheld": 0.0, "total": 1121.11}),
    "journal": (_sale(333.33, 12, 3, prices_include_tax=True, shipping=50),
                {"subtotal": 892.85, "discount_amount": 0.0, "tax": 107.14, "withheld": 0.0, "total": 1049.99}),
    "book": (_sale(0.55, 12),
             {"subtotal": 0.55, "discount_amount": 0.0, "tax": 0.07, "withheld": 0.0, "total": 0.62}),
    "return": (_sale(500, 0),
               {"subtotal": 500.0, "discount_amount": 0.0, "tax": 0.0, "withheld": 0.0, "total": 500.0}),
}


def fixtures() -> list[dict]:
    """One invoice, journal, book and return document, each with the digest of the document
    and the money the authority expects of it."""
    return [{"name": name, "record": {"document": document},
             "expected_digest": _digest({"document": document, "money": money})}
            for name, (document, money) in FIXTURES.items()]


def submissions() -> list[dict]:
    """The notifications the fixture authority accepts for a changed system."""
    return [{"key": "cas_notification", "label": "CAS notification"},
            {"key": "pti_amendment", "label": "PTI amendment"},
            {"key": "eis_retesting", "label": "EIS retesting"}]
