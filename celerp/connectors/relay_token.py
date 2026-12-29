# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Build connector context for background synchronization."""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from celerp.accounting_roles import KeyedRefusal
from celerp.services.payments import STRIPE

log = logging.getLogger(__name__)

# Connectors whose API calls go through the relay. Their context carries the
# connected account but no credential.
_RELAY_CALL_CONNECTORS = frozenset({"xero", STRIPE})



class ConnectorUpgradeRequired(KeyedRefusal):
    """The relay serves this connector only to a newer Celerp."""


class ConnectRequired(KeyedRefusal):
    """Celerp Connect has ended, so the relay no longer serves this connector's credentials."""


class StoreSyncRefused(KeyedRefusal):
    """The relay holds the connection but does not serve its credentials until the person
    does what the refusal says (for a Shopify store: its plan, or the Connect scopes)."""


# The relay's codes for a linked store it does not sync yet, and the words for each, with
# what to do.
_SYNC_REFUSAL_KEYS = {
    "plan_needed": "connectors.shopify_plan_needed",
    "scopes_needed": "connectors.shopify_scopes_needed",
    "reinstall_needed": "connectors.shopify_reinstall_needed",
    "plan_moved": "connectors.shopify_plan_moved",
}


def store_sync_refusal(detail) -> StoreSyncRefused | None:
    """The refusal the relay's *detail* names: the words for its code, or the relay's own
    words quoted when it names no code this Celerp knows; None when it says nothing."""
    fields = detail if isinstance(detail, dict) else {"message": detail}
    if (code := fields.get("code")) in _SYNC_REFUSAL_KEYS:
        return StoreSyncRefused(_SYNC_REFUSAL_KEYS[code])
    words = fields.get("message")
    return StoreSyncRefused("error.cloud_said", reason=words) if isinstance(words, str) and words else None


class AccountShared(KeyedRefusal):
    """Card payments for another company of the installation go to the account this
    connection syncs, so syncing it here would book that company's money in this one."""


async def account_shared(company_id: str, connector_name: str, account: dict) -> dict | None:
    """The refusal for syncing ``account`` (the relay's context) in ``company_id`` while the
    relay names another company of the installation that takes card payments on it
    (``payment_companies``), naming each one this installation knows; None when there is none."""
    import uuid

    import sqlalchemy as sa

    from celerp.accounting_roles import catalog_refusal
    from celerp.connectors.registry import service_name
    from celerp.db import get_session_ctx
    from celerp.models.company import Company

    others = [c for c in account.get("payment_companies") or () if c != str(company_id)]
    if not others:
        return None
    ids = []
    for other in others:
        try:
            ids.append(uuid.UUID(other))
        except ValueError:
            pass
    async with get_session_ctx() as session:
        names = (await session.scalars(sa.select(Company.name).where(Company.id.in_(ids))
                                       .order_by(Company.name))).all() if ids else []
    return catalog_refusal("connectors.account_shared", service=service_name(connector_name),
                           companies=", ".join(names) or catalog_refusal("connectors.another_company"))


def import_not_before(account: dict | None):
    """The moment before which nothing is imported from ``account`` (the relay's context):
    a company that took card payments on it was retired then, and what it left there reaches
    another company only inside the balance carried. None when the relay names none."""
    from datetime import datetime

    at = (account or {}).get("import_not_before")
    return datetime.fromisoformat(at) if at else None


# Connectors a person connects with their own store key held on the relay; their
# syncing pauses while Connect has ended.
_CONNECT_PAUSES = frozenset({"woocommerce", STRIPE})


async def _note_connect(company_id: str, connector_name: str, *, lapsed: bool) -> None:
    """Record on the connection whether Connect has ended, telling the company once per
    lapse and withdrawing the notice when Connect is renewed."""
    import uuid
    from datetime import datetime, timezone

    from celerp.connectors.ownership import lock_connection_row
    from celerp.connectors.registry import service_name
    from celerp.db import get_session_ctx
    from celerp.notifications import service as notifications
    from ui.i18n import t

    service = service_name(connector_name)
    title_key = "connectors.connect_lapsed_title"
    async with get_session_ctx() as session:
        config = await lock_connection_row(session, company_id, connector_name)
        if config is None or (config.connect_lapsed_at is not None) == lapsed:
            return
        cid = uuid.UUID(str(company_id))
        if lapsed:
            config.connect_lapsed_at = datetime.now(timezone.utc)
            await notifications.notify_standing(
                session, cid, "integrations", t(title_key, "en", service=service),
                t("connectors.connect_lapsed", "en", service=service),
                action_url=f"/settings/connectors/{connector_name}",
                i18n={"title": title_key, "body": "connectors.connect_lapsed",
                      "params": {"service": service}},
            )
        else:
            config.connect_lapsed_at = None
            await notifications.clear_standing(
                session, cid, "integrations", t(title_key, "en", service=service))
        await session.commit()


class RelayUnavailable(Exception):
    """The relay could not be reached or answered with an error, so whether the connection
    can run is not known now: the work is kept and retried, never dropped."""


class RelaySignedOut(RelayUnavailable):
    """This install cannot ask the relay now: it holds no credential, or the relay refused
    the one it signed in with (401). Not an answer that the connection is missing."""


# Relay answers that the connection itself is missing or must be authorized again: final.
# A 403 that says why is the relay holding the connection but refusing its sync
# (store_sync_refusal). A 401 refuses the install's sign-in (RelaySignedOut).
_NOT_CONNECTED = frozenset({400, 403, 404})


class RelayStoreError(Exception):
    """The relay did not store a connector's API key; ``status`` is its reply, 0 if unreachable."""

    def __init__(self, status: int, detail: str = "") -> None:
        super().__init__(detail or f"relay returned {status}")
        self.status = status


async def store_api_key(connector_name: str, consumer_key: str, consumer_secret: str,
                        store_url: str | None) -> None:
    """Store a connector's API key on the relay, replacing the one it holds."""
    import httpx

    from celerp.gateway.state import relay_auth_headers, relay_http_url

    try:
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
            r = await client.post(
                f"{relay_http_url()}/tokens/{connector_name}",
                json={"consumer_key": consumer_key, "consumer_secret": consumer_secret,
                      "store_url": store_url or None},
                headers=await relay_auth_headers(client),
            )
    except RuntimeError as exc:  # no credential, or the relay refused it
        raise RelayStoreError(401, str(exc)) from exc
    except Exception as exc:
        raise RelayStoreError(0, str(exc)) from exc
    if r.status_code != 200:
        raise RelayStoreError(r.status_code)


async def _relay_read(connector_name: str, path: str) -> dict | None:
    """The relay's answer about a connector at ``path``. None when the relay answers that
    the connection is missing or must be authorized again; ConnectorUpgradeRequired when it
    serves the connector only to a newer Celerp; ConnectRequired when Connect has ended for a
    connector that pauses then; StoreSyncRefused when it holds the connection but refuses
    its sync, saying why, or a Shopify store whose token must be granted again from Shopify
    Admin (409); RelaySignedOut when this installation cannot sign in (no credential, or the
    relay refused it: relay_auth_headers); RelayUnavailable when it
    could not be reached or erred."""
    import httpx

    from celerp.connectors.registry import service_name
    from celerp.gateway.state import relay_auth_headers, relay_http_url

    try:
        async with httpx.AsyncClient(timeout=15.0) as c:
            r = await c.get(f"{relay_http_url()}{path}",
                            headers=await relay_auth_headers(c))
    except RuntimeError as exc:  # no credential, or the relay refused it
        raise RelaySignedOut(f"relay refused this installation for {connector_name}") from exc
    except Exception as exc:
        log.warning("relay token fetch for %s failed: %s", connector_name, exc)
        raise RelayUnavailable(str(exc)) from exc
    if r.status_code == 426:
        raise ConnectorUpgradeRequired("error.connector_update_needed", service=service_name(connector_name))
    if r.status_code == 402 and connector_name in _CONNECT_PAUSES:
        raise ConnectRequired("connectors.connect_lapsed", service=service_name(connector_name))
    if r.status_code == 403 and (refused := store_sync_refusal(_detail(r))) is not None:
        raise refused
    if r.status_code == 409 and connector_name == "shopify":
        raise StoreSyncRefused("connectors.shopify_reconnect")
    if r.status_code == 401:
        raise RelaySignedOut(f"relay refused the session for {connector_name}")
    if r.status_code in _NOT_CONNECTED:
        log.debug("relay token fetch for %s returned %d", connector_name, r.status_code)
        return None
    if r.status_code != 200:
        log.warning("relay token fetch for %s returned %d", connector_name, r.status_code)
        raise RelayUnavailable(f"relay returned {r.status_code}")
    try:
        return r.json()
    except ValueError as exc:
        log.warning("relay token fetch for %s failed: %s", connector_name, exc)
        raise RelayUnavailable(str(exc)) from exc


def _detail(r) -> object:
    """The ``detail`` of a relay answer, None when its body is not JSON."""
    try:
        body = r.json()
    except ValueError:
        return None
    return body.get("detail") if isinstance(body, dict) else None


async def account_context(connector_name: str) -> dict | None:
    """The account the relay holds for a connector whose calls go through it, read whether
    or not this company owns the connection yet (turning it on reads it first): its
    ``store_handle`` and ``display_name``, the name None when the platform could not say it
    now. None when the relay holds no such account; the refusals of _relay_read."""
    return await _relay_read(connector_name, f"/tokens/{connector_name}/context")


async def linked_shopify_store() -> str | None:
    """The Shopify store the relay links this installation to now, whether or not it may sync
    yet; None when the relay says it links none. An answer that does not say which is
    RelayUnavailable, beside the refusals of _relay_read."""
    link = await _relay_read("shopify", "/shopify/link")
    if not isinstance(link, dict) or "shop" not in link:
        raise RelayUnavailable("the relay did not say which Shopify store is linked")
    return link["shop"]


if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from celerp.connectors.base import ConnectorContext


async def fetch_context(
    company_id: str,
    connector_name: str,
    *,
    ownership_session: "AsyncSession | None" = None,
) -> "ConnectorContext | None":
    """The store context the relay holds for this connection. None when it cannot run: a
    connection the company does not own, or a relay answer that the connection is missing or
    must be authorized again. RelaySignedOut when this installation cannot sign in to the
    relay, so whether the relay holds the connection is not known; RelayUnavailable when
    the relay could not be reached or answered with an error, so the work is retried rather
    than dropped."""
    from celerp.connectors.base import ConnectorContext
    from celerp.connectors.ownership import connector_owned_by_company
    from celerp.db import get_session_ctx

    if ownership_session is None:
        async with get_session_ctx() as session:
            owned = await connector_owned_by_company(
                session, company_id, connector_name
            )
    else:
        owned = await connector_owned_by_company(
            ownership_session, company_id, connector_name
        )
    if not owned:
        log.warning(
            "connector context unavailable for %s and company %s",
            connector_name, company_id,
        )
        return None
    relay_calls = connector_name in _RELAY_CALL_CONNECTORS
    try:
        data = await _relay_read(
            connector_name, f"/tokens/{connector_name}/{'context' if relay_calls else 'access-token'}")
    except ConnectRequired:
        await _note_connect(company_id, connector_name, lapsed=True)
        raise
    if data is None:
        return None
    if connector_name in _CONNECT_PAUSES:
        await _note_connect(company_id, connector_name, lapsed=False)
    if (shared := await account_shared(company_id, connector_name, data)) is not None:
        raise AccountShared.of(shared)

    return ConnectorContext(
        company_id=company_id,
        access_token="" if relay_calls else data["access_token"],
        store_handle=data.get("store_handle"),
        extra=data.get("extra"),
        not_before=import_not_before(data),
    )
