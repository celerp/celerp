# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Pure customer-facing document data fallback."""
from __future__ import annotations

from celerp.localization import applied_pack
from celerp.localization.identity import document_day, printed_identity
from celerp.localization.language import document_language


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
