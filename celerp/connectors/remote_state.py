# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Remote connector cleanup shared by disconnect and lifecycle operations."""
from __future__ import annotations

import logging
import re

import httpx

from celerp.connectors.base import ConnectorContext
from ui.i18n import t

log = logging.getLogger(__name__)


class ConnectorRemoteCleanupError(RuntimeError):
    """Remote connector cleanup could not be confirmed."""


class ConnectorRemoteStateChangedError(ConnectorRemoteCleanupError):
    """The remote connection changed during cleanup."""


def _unconfirmed(connector_name: str) -> ConnectorRemoteCleanupError:
    from celerp.connectors.registry import service_name
    return ConnectorRemoteCleanupError(
        t("error.connector_disconnect_unconfirmed", service=service_name(connector_name))
    )


def _changed() -> ConnectorRemoteStateChangedError:
    return ConnectorRemoteStateChangedError(t("error.connector_changed_while_disconnecting"))


def _safe_connector_name(value: str) -> str:
    name = str(value)
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", name) is None:
        raise ConnectorRemoteCleanupError("Connector name is invalid.")
    return name


def _not_asked(connector_name: str, exc: Exception) -> ConnectorRemoteCleanupError:
    """Why the relay was not asked: this installation cannot sign in to it
    (relay_auth_headers), or it did not answer."""
    if isinstance(exc, RuntimeError):
        return ConnectorRemoteCleanupError(t("error.relay_signed_out"))
    return _unconfirmed(connector_name)


async def connection_revision(connector_name: str) -> str | None:
    """The relay's current revision of the connection, or None when there is none."""
    from celerp.gateway.state import relay_auth_headers, relay_http_url

    try:
        async with httpx.AsyncClient(
            timeout=10.0, follow_redirects=False
        ) as client:
            response = await client.get(
                f"{relay_http_url()}/tokens/{connector_name}/revision",
                headers=await relay_auth_headers(client),
            )
    except Exception as exc:
        raise _not_asked(connector_name, exc) from exc
    if response.status_code == 404:
        return None
    if response.status_code != 200:
        raise _unconfirmed(connector_name)
    try:
        data = response.json()
    except Exception as exc:
        raise _unconfirmed(connector_name) from exc
    revision = data.get("revision") if isinstance(data, dict) else None
    if not isinstance(revision, str) or not revision:
        raise _unconfirmed(connector_name)
    return revision


async def _woocommerce_credential() -> tuple[str, str | None] | None:
    from celerp.gateway.state import relay_auth_headers, relay_http_url

    try:
        async with httpx.AsyncClient(
            timeout=10.0, follow_redirects=False
        ) as client:
            response = await client.get(
                f"{relay_http_url()}/tokens/woocommerce/access-token",
                headers=await relay_auth_headers(client),
            )
    except Exception:
        log.warning(
            "WooCommerce webhook cleanup could not fetch credentials",
            exc_info=True,
        )
        return None
    if response.status_code != 200:
        log.warning(
            "WooCommerce webhook cleanup skipped after credential lookup returned %d",
            response.status_code,
        )
        return None

    try:
        data = response.json()
    except Exception:
        log.warning("WooCommerce webhook cleanup received an invalid credential response")
        return None
    if not isinstance(data, dict):
        return None
    access_token = data.get("access_token")
    store_handle = data.get("store_handle")
    if not isinstance(access_token, str) or not access_token:
        return None
    if store_handle is not None and not isinstance(store_handle, str):
        return None
    return access_token, store_handle


async def _remove_woocommerce_webhooks(
    company_id: str, webhook_ids: list[str], *, force: bool
) -> None:
    """Remove every Celerp hook from the store while its credential still
    exists. Unconfirmed removal fails unless the disconnect is forced."""
    from celerp.connectors.execution import store_teardown
    from celerp.connectors.registry import get as get_connector
    from celerp.connectors.woocommerce import webhook_delivery_url

    try:
        credential = await _woocommerce_credential()
        if credential is None:
            raise ConnectorRemoteCleanupError("Store credentials were not available.")
        with store_teardown():
            await get_connector("woocommerce").deregister_webhooks(
                ConnectorContext(
                    company_id=str(company_id),
                    access_token=credential[0],
                    store_handle=credential[1],
                ),
                webhook_delivery_url(),
                webhook_ids,
            )
    except Exception as exc:
        if not force:
            raise ConnectorRemoteCleanupError(
                t("error.connector_webhooks_not_removed", service=get_connector("woocommerce").display_name)
            ) from exc
        log.warning("WooCommerce webhook cleanup failed during a forced disconnect", exc_info=True)


async def revoke_connector_remote_state(
    company_id: str,
    connector_name: str,
    *,
    webhook_ids: list[str] | None = None,
    force: bool = False,
    revision: str | None = None,
) -> None:
    """Disconnect one connector only if its remote state is unchanged. Store
    webhooks are removed first, while the credential still exists; `force`
    continues when that removal cannot be confirmed. Given the *revision* an
    earlier attempt read, a retry disconnects exactly that connection: done when
    it is gone, refused when it has changed. With no Shopify store linked, the relay
    is still asked: that ends the link code this installation was given, and unlinks
    a store that used it just now."""
    from celerp.gateway.state import relay_auth_headers, relay_http_url

    connector_name = _safe_connector_name(connector_name)
    current = await connection_revision(connector_name)
    if current is None and (connector_name != "shopify" or revision is not None):
        return
    if revision is not None and current != revision:
        raise _changed()
    revision = current

    if connector_name == "woocommerce":
        await _remove_woocommerce_webhooks(
            str(company_id), list(webhook_ids or []), force=force
        )
        if await connection_revision(connector_name) != revision:
            raise _changed()

    try:
        async with httpx.AsyncClient(
            timeout=10.0, follow_redirects=False
        ) as client:
            response = await client.delete(
                f"{relay_http_url()}/tokens/{connector_name}",
                headers={**await relay_auth_headers(client),
                         **({"X-Celerp-Connector-Revision": revision} if revision else {})},
            )
    except Exception as exc:
        raise _not_asked(connector_name, exc) from exc

    if response.status_code == 409:
        raise _changed()
    if response.status_code not in (200, 404):
        from celerp.connectors.registry import service_name
        raise ConnectorRemoteCleanupError(t(
            "error.connector_disconnect_refused",
            service=service_name(connector_name), status=response.status_code,
        ))
