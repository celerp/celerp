# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""What a printed document says, in its document language: the labels the print view, the
share page and the PDF read, the tax summary rows and the withheld amounts."""
from __future__ import annotations

from functools import partial

from celerp.services.doc_balance import amount_due
from celerp.services.money import round_money
from celerp.tax_regimes import tax_entries, tax_summary

# The printed name of each document type. A type with no entry prints by doc_type_label.
DOC_TITLE_KEYS: dict[str, str] = {
    "invoice": "label.invoice",
    "purchase_order": "label.purchase_order",
    "bill": "label.vendor_bill",
    "credit_note": "doc.credit_note",
    "debit_note": "doc.debit_note",
    "memo": "settings.doc_type_memo",
    "consignment_in": "settings.doc_type_consignment_in",
    "receipt": "documents.doc_receipt",
    "proforma": "print.doc_proforma",
}

# The printed name of the document's contact; any other type prints "Bill To".
CONTACT_LABEL_KEYS: dict[str, str] = {
    "invoice": "print.party_bill_to",
    "purchase_order": "documents.party_vendor",
    "bill": "documents.party_vendor",
    "credit_note": "print.party_credit_to",
    "debit_note": "field.from",
    "memo": "print.party_consignee",
    "consignment_in": "print.party_consignor",
    "receipt": "print.party_received_from",
}


def printed(doc: dict):
    """``t`` bound to the document's language (``document_language``; the request language
    when the document has none)."""
    from ui.i18n import t

    return partial(t, lang=doc.get("document_language"))


def pack_text(doc: dict, by_lang) -> str | None:
    """A country pack's legal text (``{lang: text}``) in the document's language, else English,
    else None."""
    if not isinstance(by_lang, dict):
        return None
    return by_lang.get(doc.get("document_language") or "") or by_lang.get("en")


def legal(doc: dict) -> dict:
    """The country pack's ``legal`` block the document prints under ({} with none)."""
    return doc.get("legal") or {}


def doc_title(doc: dict) -> str:
    """The document type's printed name in the document's language: the country pack's legal
    title for the type when it has one."""
    from ui.i18n import doc_type_label

    raw = doc.get("doc_type") or ""
    if raw == "list":
        return list_type_label(doc.get("list_type"), doc.get("document_language"))
    title = pack_text(doc, (legal(doc).get("title") or {}).get(raw))
    if title:
        return title
    key = DOC_TITLE_KEYS.get(raw)
    if key:
        return printed(doc)(key)
    return doc_type_label(raw, lang=doc.get("document_language")) if raw else printed(doc)("th.document")


# The list types whose name has its own key; any other reads enum.list_type.<type>.
LIST_TYPE_LABEL_KEYS: dict[str, str] = {"quotation": "settings_sales.doc_type_quotation",
                                        "shipping_doc": "settings_sales.doc_type_shipping_doc"}


def list_type_label(list_type: str | None, lang: str | None = None) -> str:
    """A list type's name, on screen and on paper, in ``lang`` (the request language when
    None); a type no catalog names reads as its behavior's English label."""
    from celerp.services.list_behavior import behavior
    from ui.i18n import t_or

    return t_or(LIST_TYPE_LABEL_KEYS.get(list_type or "", f"enum.list_type.{list_type}"), behavior(list_type).label,
                lang=lang)


def contact_label(doc: dict) -> str:
    """The printed name of the document's contact, in the document's language."""
    return printed(doc)(CONTACT_LABEL_KEYS.get(doc.get("doc_type") or "", "print.party_bill_to"))


def status_label(doc: dict) -> str:
    """The document's status as it prints, in the document's language ("" with none)."""
    from ui.i18n import t_or

    status = doc.get("status") or ""
    return t_or(f"enum.doc_status.{status}", status.replace("_", " ").title(),
                lang=doc.get("document_language")) if status else ""


def tax_row_label(row: dict, lang: str | None = None) -> str:
    """A tax_summary row as it is labelled: its name (else "Tax") and its rate when it has one."""
    from ui.i18n import t

    name = row.get("name") or t("documents.tax", lang=lang)
    return name if row.get("rate") is None else f"{name} ({float(row['rate']):g}%)"


def withheld_amounts(doc: dict, total, currency: str) -> dict | None:
    """What is withheld on the document (its ``withheld``) and what is left to pay, its amount
    due on ``total`` (``amount_due``), both as Decimals at ``currency``'s places:
    ``{"withheld", "payable"}``; None when nothing is withheld at those places."""
    withheld = round_money(doc.get("withheld") or 0, currency)
    if withheld <= 0:
        return None
    return {"withheld": withheld, "payable": round_money(amount_due({**doc, "total": total}), currency)}


def legal_notes(doc: dict) -> list[str]:
    """The country pack's wording the document must carry, in its language: the reverse charge
    sentence when a line or the shipping is taxed by a reverse charge code."""
    applied = [tx for li in doc.get("line_items") or [] for tx in tax_entries(li.get("taxes"))]
    applied += tax_entries(doc.get("shipping_taxes"))
    notes = []
    if any(tx.get("category") == "reverse_charge" for tx in applied):
        notes.append(pack_text(doc, (legal(doc).get("strings") or {}).get("reverse_charge")))
    return [note for note in notes if note]


def document_layout(doc: dict, total: float, currency: str) -> dict:
    """The blocks every printed form of a document renders, in order: its title, its tax rows
    (``tax_summary`` with each row's label), what is withheld (``withheld_amounts``) and the
    pack's legal wording. ``doc`` is prepared (prepare_document_output); ``total`` is the
    document total the withheld amount comes off, in ``currency``."""
    lang = doc.get("document_language")
    return {"title": doc_title(doc),
            "tax_rows": [{**row, "label": tax_row_label(row, lang)} for row in tax_summary(doc)],
            "withheld": withheld_amounts(doc, total, currency),
            "notes": legal_notes(doc)}
