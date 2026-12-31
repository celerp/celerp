# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Pure customer-facing document data fallback."""
from __future__ import annotations

import re

from celerp.localization import applied_pack
from celerp.localization.identity import document_day, printed_identity
from celerp.localization.language import document_language
from celerp.tax_regimes import country_code, country_name, two_letters


def _company_value(company: dict, key: str):
    value = company.get(key)
    if value not in (None, ""):
        return value
    return (company.get("settings") or {}).get(key)


def _address_text(raw) -> str:
    if not raw:
        return ""
    if isinstance(raw, dict):
        if raw.get("text"):
            return str(raw["text"])
        return ", ".join(
            str(raw.get(key) or "")
            for key in ("line1", "line2", "city", "state", "postal_code", "country")
            if raw.get(key)
        )
    return str(raw)


def primary_address(contact: dict, address_type: str) -> dict:
    """The contact's default address of this type, else its first, else {}."""
    addresses = [
        a for a in (contact.get("addresses") or [])
        if isinstance(a, dict) and a.get("address_type") == address_type
    ]
    return next((a for a in addresses if a.get("is_default")), None) or (addresses[0] if addresses else {})


_ADDRESS_LINES = ("line1", "line2", "city", "state", "postal_code")


def _address_key(text: str) -> str:
    """An address text as it is compared: its line breaks, commas and case do not count."""
    return " ".join(re.split(r"[\s,]+", text.casefold())).strip()


def _address_parts(record) -> dict:
    """A stored address (a record of parts, a location's text and country, or a plain text) as
    its lines and ``country``, the country as the record writes it."""
    record = record if isinstance(record, dict) else {"text": record}
    parts = {key: str(record.get(key) or "").strip() for key in (*_ADDRESS_LINES, "country")}
    if text := record.get("text") or record.get("full_address") or record.get("address"):
        parts |= dict.fromkeys(_ADDRESS_LINES, "") | {"line1": str(text)}
    return parts


# A country whose name is also a state's, to the country that state is in: Georgia.
_NAMED_AS_STATE_OF = {"GE": "US"}


def _split_country(text: str, home: str) -> tuple[str, str]:
    """``text`` without the country its last part names, and that country's code ("" when it
    names none). Two letters there are a country only after a postal code, as a US address ends in
    its state, and so is a name a state shares (_NAMED_AS_STATE_OF) for a party whose own country
    is not known; for one at home in that state's country it is the state."""
    *lines, last = [part.strip() for part in re.split(r"[,\n]+", text) if part.strip()] or [""]
    code = country_code(last)
    after_postal_code = bool(lines) and len(lines[-1]) <= 10 and any(c.isdigit() for c in lines[-1])
    state_of = _NAMED_AS_STATE_OF.get(code)
    may_be_state = two_letters(last) or (state_of and not home)
    if not code or (may_be_state and not after_postal_code) or (state_of and home == state_of):
        return ", ".join([*lines, last]), ""
    return ", ".join(lines), code


def postal_address(printed, records: list, home: str | None = None) -> dict:
    """The address a document prints for a party, as the parts an e-invoice states: line1, line2,
    city, state, postal_code and ``country``, an ISO code. ``records`` are the party's stored
    addresses, its main one first: the one the document prints gives the parts (whether or not the
    text names the country, so a country added to it later counts), and the main one when the
    document prints none. A text that is none of them is line 1 as printed. The country is the one
    the address names, else the main one's, else ``home``, the party's own setting. It is "" when
    none is stated, or when the stored address names one that is no country."""
    text = _address_text(printed).strip()
    stored = [parts for parts in map(_address_parts, records) if any(parts.values())]

    def prints(parts: dict) -> bool:
        lines = [parts[key] for key in _ADDRESS_LINES if parts[key]]
        named = {"", parts["country"], country_name(parts["country"]) if parts["country"] else ""}
        return bool(lines) and _address_key(text) in {_address_key(" ".join([*lines, name])) for name in named}

    def stated(parts: dict, home: str) -> dict:
        if parts["country"]:
            return parts | {"country": country_code(parts["country"])}
        if parts["line1"] and not any(parts[key] for key in _ADDRESS_LINES[1:]):
            line1, country = _split_country(parts["line1"], home)
            return parts | {"line1": line1, "country": country or home}
        return parts | {"country": home}

    home = country_code(home)
    if stored:
        home = stated(stored[0], home)["country"] or home
    found = next(filter(prints, stored), None) if text else next(iter(stored), None)
    return stated(found or _address_parts(text), home)


def prepare_document_output(
    document: dict,
    *,
    company: dict | None = None,
    self_contact: dict | None = None,
    contact: dict | None = None,
) -> dict:
    """Fill only missing customer-facing fields; stored document values always win."""
    out = dict(document or {})
    company = company or {}
    self_contact = self_contact or {}
    contact = contact or {}
    settings = company.get("settings") or {}
    day = document_day(out.get("issue_date"), settings)
    out["document_language"] = document_language(out, contact, settings)
    # The country pack's legal title and wording, read by celerp.output.layout.
    if "legal" not in out and settings:
        out["legal"] = applied_pack(settings).get("legal") or {}

    # "terms" is the historical customer-facing field. Internal "notes" is
    # deliberately never a fallback here.
    if "terms_text" not in out and out.get("terms"):
        out["terms_text"] = out["terms"]

    # Historical contact_address is a stored customer-facing snapshot too. Canonicalize
    # it by key presence so an explicit contact_billing_address="" remains an override.
    if "contact_billing_address" not in out and "contact_address" in out:
        out["contact_billing_address"] = out["contact_address"]

    self_billing = primary_address(self_contact, "billing")
    seller = {
        "company_name": (
            self_contact.get("company_name")
            or _company_value(company, "name")
            or self_contact.get("name")
            or ""
        ),
        "company_address": (
            self_contact.get("billing_address")
            or _address_text(self_billing)
            or _address_text(_company_value(company, "address"))
        ),
        "company_phone": self_contact.get("phone") or _company_value(company, "phone") or "",
        "company_tax_id": printed_identity(self_contact.get("tax_ids") or settings.get("tax_ids"), settings, day),
        "company_email": self_contact.get("email") or _company_value(company, "email") or "",
        "company_website": self_contact.get("website") or _company_value(company, "website") or "",
    }
    for key, value in seller.items():
        if key not in out and value:
            out[key] = value

    billing = primary_address(contact, "billing")
    shipping = primary_address(contact, "shipping")
    customer = {
        "contact_name": contact.get("name") or "",
        "contact_company_name": contact.get("company_name") or "",
        "contact_email": contact.get("email") or "",
        "contact_phone": contact.get("phone") or "",
        "contact_tax_id": printed_identity(contact.get("tax_ids"), settings, day),
        "contact_billing_address": contact.get("billing_address") or contact.get("address") or _address_text(billing),
        "contact_shipping_address": contact.get("shipping_address") or _address_text(shipping),
        "contact_billing_attn": billing.get("attn") or "",
        "shipping_attn": shipping.get("attn") or "",
    }
    for key, value in customer.items():
        if key not in out and value:
            out[key] = value

    return out


def letterhead_fields(prepared: dict) -> dict:
    """The issuer's fields a letterhead shows, out of a prepared output: each a text, empty
    where the company has none."""
    return {key: prepared.get(key) or ""
            for key in ("company_name", "company_address", "company_phone", "company_tax_id", "company_email",
                        "company_website", "legal")}
