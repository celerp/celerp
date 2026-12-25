# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: MIT
"""zzES tax compliance: NIF check, legal fields, modelo 303, JSON export, record chain and
return connector. The shapes are the ``tax_compliance`` slot contract's."""
from __future__ import annotations

import hashlib
import hmac
import json
import re
from datetime import date

_LETTERS = "TRWAGMYFPDXBNJZSQVHLCKE"


def check_nif(scheme: str, number: str) -> str | None:
    """A NIF is eight digits and the control letter of their remainder by 23."""
    value = re.sub(r"[\s-]", "", number).upper()
    if not re.fullmatch(r"\d{8}[A-Z]", value):
        return "A NIF is 8 digits and a letter"
    if _LETTERS[int(value[:8]) % 23] != value[8]:
        return "The NIF control letter does not match"
    return None


def legal_fields(entity: str, values: dict) -> dict:
    """The CNAE activity code of a contact is four digits."""
    cnae = values.get("es_cnae")
    if entity == "contact" and cnae not in (None, "") and not re.fullmatch(r"\d{4}", str(cnae)):
        return {"es_cnae": "The CNAE code is four digits"}
    return {}


class Modelo303:
    """The quarterly VAT return: quarters 1T to 4T, boxes by the codes' report tags."""

    @staticmethod
    def types() -> list[dict]:
        return [{"type": "303", "label": "Modelo 303"}]

    @staticmethod
    def periods(return_type: str, today: date) -> list[dict]:
        ends = {1: (3, 31), 2: (6, 30), 3: (9, 30), 4: (12, 31)}
        rows = [{"period": f"{y}-{q}T", "start": date(y, 3 * q - 2, 1).isoformat(), "end": date(y, *ends[q]).isoformat()}
                for y in (today.year - 1, today.year) for q in (1, 2, 3, 4)]
        return sorted((r for r in rows if r["start"] <= today.isoformat()), key=lambda r: r["start"], reverse=True)

    @staticmethod
    def boxes(return_type: str) -> list[dict]:
        return [
            {"box": "03", "label": "Output VAT 21%", "tags": ["es_303_03"]},
            {"box": "28", "label": "Input VAT", "tags": ["es_303_28"]},
        ]


def export_json(ret: dict) -> tuple[bytes, str]:
    body = {"modelo": ret.get("type"), "periodo": ret.get("period"), "casillas": ret.get("boxes")}
    return json.dumps(body, sort_keys=True, default=str).encode(), "application/json"


# Every return connector call as (method, operation_id, handle, company_id): a restored copy carries its
# source's operation ids, so a call is told apart by the company that made it.
CALLS: list[tuple[str, str, str, str]] = []


class Verifactu:
    """Each record's hash input is its canonical JSON; the signature is an HMAC under the
    stored credential, read only inside the scope core opens for the issue."""

    @staticmethod
    def hash_input(record: dict) -> bytes:
        return json.dumps(record, sort_keys=True, default=str).encode()

    @staticmethod
    def sign(record_hash: bytes, handle: str) -> bytes:
        from celerp.modules.api import credential
        return hmac.new(credential(handle), record_hash, hashlib.sha256).digest()


# The authority's next answers, set by a test: {"send": ..., "query": ...}, each "accepted",
# "rejected", "cancelled" (an answer a return call does not allow) or "timeout".
SCRIPT: dict[str, str] = {}


def _answer(method: str, operation: dict, handle: str) -> dict:
    CALLS.append((method, operation["operation_id"], handle, operation["company_id"]))
    outcome = SCRIPT.get(method, "accepted")
    if outcome == "timeout":
        raise TimeoutError("the authority did not answer")
    if outcome == "rejected":
        return {"state": "rejected", "authority_ids": {}, "message": "Box 27 does not match the records"}
    return {"state": outcome, "authority_ids": {"csv": f"ES-{operation['number']}"}, "message": ""}


class ReturnConnector:
    """Files a return with the fixture authority, which answers as ``SCRIPT`` says."""

    @staticmethod
    def send(operation: dict, handle: str) -> dict:
        return _answer("send", operation, handle)

    @staticmethod
    def query(operation: dict, handle: str) -> dict:
        return _answer("query", operation, handle)
