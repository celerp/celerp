# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""The document language: the language a document prints and is emailed in, which is the
reader's, not the session's. A contact's choice wins, else the company's, else English; an
issued document keeps the language it was issued in (``document_language`` on its state)."""
from __future__ import annotations

from fastapi import HTTPException

from celerp.accounting_roles import catalog_refusal

DEFAULT_LANGUAGE = "en"


def require_document_language(value) -> None:
    """Refuse (422, naming it) a language the app has no catalog for. None clears the choice."""
    from ui.i18n import available_langs

    if value is not None and value not in available_langs():
        raise HTTPException(status_code=422, detail=catalog_refusal("document_language.err_unknown", value=value))


def document_language(doc: dict, contact: dict | None, settings: dict) -> str:
    """The language ``doc`` reads in: the one it was issued in, else its contact's, else the
    company's, else English."""
    return (doc.get("document_language") or (contact or {}).get("document_language")
            or settings.get("document_language") or DEFAULT_LANGUAGE)
