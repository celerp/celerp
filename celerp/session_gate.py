# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Require an active Celerp Connect session for cloud-gated routes."""
from __future__ import annotations

import hmac

from fastapi import HTTPException, Request, status

from celerp.gateway.state import get_session_token

# The refusals this gate answers with 401: this install has no Connect session, or the
# session proof is stale. Neither is an ended sign-in (ui.api_client.connect_refused).
CONNECT_REFUSALS = frozenset({"error.connect_account_first", "error.relay_signed_out"})


def _not_connected() -> dict:
    """No Connect session: the refusal names Web Access, where it is connected."""
    from celerp.accounting_roles import catalog_refusal
    return catalog_refusal("error.connect_account_first")


def validate_session_token(session_token: str) -> None:
    """Validate an explicit session proof against the current Connect session."""
    current = get_session_token()
    supplied = (session_token or "").strip()
    if not current:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=_not_connected(),
        )
    if not supplied or not hmac.compare_digest(supplied, current):
        from celerp.accounting_roles import catalog_refusal
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=catalog_refusal("error.relay_signed_out"),
        )


async def require_session_token(request: Request) -> None:
    """Reject requests when this installation has no active Connect session."""
    supplied = request.headers.get("X-Session-Token", "").strip()
    if supplied:
        validate_session_token(supplied)
        return
    await require_active_session()


async def require_ai_access(request: Request) -> None:
    """Admit AI routes on a Connect session or on this install's stored account key.

    A supplied session header must still validate. Without one, an active
    session admits; otherwise a connected install holding an account key is
    admitted, so a free account (which has no Connect session) can ask
    questions. No relay call here: the relay meters and refuses each question.
    """
    supplied = request.headers.get("X-Session-Token", "").strip()
    if supplied:
        validate_session_token(supplied)
        return
    if await ai_access_available():
        return
    raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=_not_connected())


async def ai_access_available() -> bool:
    """Whether this install may reach the AI service without a request: an active
    session, or a connected install holding an account key. AI routes and every step
    of a running AI job are admitted by this one rule."""
    if get_session_token():
        return True
    from celerp.config import settings
    from celerp.services.cloud_entitlement import stored_api_key
    return not settings.cloud_disconnected and bool(await stored_api_key())


async def require_active_session() -> None:
    """Reject unless this installation has an active Connect session."""
    if get_session_token():
        return

    from celerp.config import settings
    if not settings.cloud_disconnected:
        from celerp.services.cloud_entitlement import sync_existing_entitlement
        await sync_existing_entitlement(require_persisted_key=True)
        if get_session_token():
            return

    raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=_not_connected())
