# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Connector routes - /connectors/*."""
from __future__ import annotations

import contextlib
import logging
import uuid
from datetime import date
from typing import Annotated, Literal

import httpx

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from celerp.accounting_roles import Refused, refusal, refusal_detail
from celerp.connectors.base import SyncEntity, ACCOUNT
from celerp.connectors.ownership import PRODUCT_CHANNEL_MODULES, PRODUCT_CHANNEL_PLATFORMS
from celerp.connectors.shopify import SETTINGS_PAGE
from celerp.db import get_session
from celerp.modules.boundary import company_settings, needs_modules_for, require_on
from celerp.services.auth import (
    get_current_company_id,
    get_current_role,
    get_current_user,
    require_install_owner,
)
from celerp.services.permissions import get_current_company_settings, require_permission
from ui.i18n import refusal_text, t
from ui.components.encode import inert_media_type
from celerp.agent_markers import agent_excluded
from celerp.services.journal_accounts import CHART_MODULE
from celerp.services.payments import STRIPE

log = logging.getLogger(__name__)


async def _require_session(request: Request) -> None:
    """Refuse connector routes while this installation has no active Connect session. A
    Shopify connection is billed through Shopify, not Connect: its routes pass, and the
    relay, asked with this installation's own sign-in, decides whether it syncs."""
    from celerp.connectors.shopify import ShopifyConnector
    from celerp.session_gate import require_session_token
    if request.path_params.get("connector_name") == ShopifyConnector.name:
        return
    await require_session_token(request)


router = APIRouter(
    prefix="/connectors",
    tags=["connectors"],
    dependencies=[Depends(get_current_user), Depends(_require_session)],
)
# Leaving a connection never needs Connect.
open_router = APIRouter(
    prefix="/connectors", tags=["connectors"],
    dependencies=[Depends(get_current_user)],
)
local_router = APIRouter(
    prefix="/connector-items", tags=["connectors"],
    dependencies=[Depends(get_current_user)],
)
# A store fetches the product images Celerp sends it here, through the relay's
# short-lived share address; the token is the only access (connector_media).
media_router = APIRouter(prefix="/connector-media", tags=["connectors"])
# A file is read and sent this much at a time, never held whole.
_MEDIA_READ_BYTES = 256 * 1024


# HEAD is the same operation as GET, so the schema lists it once.
@media_router.get("/{token}", openapi_extra=agent_excluded("machine"))
@media_router.head("/{token}", include_in_schema=False, openapi_extra=agent_excluded("machine"))
async def connector_media(token: str, request: Request):
    """One product image a sync sent a store, while its token is valid. HEAD answers
    from the file's size without reading it."""
    from fastapi.responses import Response, StreamingResponse

    from celerp.services.attachments import MAX_FILE_BYTES, company_file_chunks, company_file_size
    from celerp.services.connector_media import media_file

    media = await media_file(token)
    size = await company_file_size(media.company_id, media.url) if media else None
    if size is None or size > MAX_FILE_BYTES:
        raise HTTPException(status_code=404, detail=t("error.err_not_found"))
    headers = {"Cache-Control": "no-store", "Content-Length": str(size)}
    if request.method == "HEAD":
        return Response(media_type=inert_media_type(media.mime), headers=headers)
    return StreamingResponse(company_file_chunks(media.company_id, media.url, _MEDIA_READ_BYTES),
                             media_type=inert_media_type(media.mime), headers=headers)


# ── Request / Response schemas ────────────────────────────────────────────────

class SyncRequest(BaseModel):
    entity: SyncEntity


class ConnectorInfo(BaseModel):
    name: str
    display_name: str
    # Each kind of record the connector carries, with the directions it can be set to.
    entity_flows: dict[str, list[str]]
    default_directions: dict[str, str]


class SyncResponse(BaseModel):
    connector: str
    entity: SyncEntity
    direction: str
    created: int
    updated: int
    skipped: int
    errors: list[str] | None = None
    ok: bool


async def _relay_answer(call):
    """What a relay read answers, its refusals as the answer a person sees; with no usable
    relay session nothing is connected for this install."""
    from celerp.connectors.relay_token import (
        ConnectorUpgradeRequired, ConnectRequired, RelaySignedOut, RelayUnavailable, StoreSyncRefused)

    try:
        return await call
    except RelaySignedOut:
        return None
    except RelayUnavailable as exc:
        raise HTTPException(status_code=502, detail=t("error.relay_unreachable")) from exc
    except ConnectorUpgradeRequired as exc:
        raise HTTPException(status_code=426, detail=exc.detail) from exc
    except ConnectRequired as exc:
        raise HTTPException(status_code=402, detail=exc.detail) from exc
    except StoreSyncRefused as exc:
        raise HTTPException(status_code=403, detail=exc.detail) from exc


async def _connector_context(company_id: str, connector_name: str, **kwargs):
    from celerp.connectors.relay_token import fetch_context

    return await _relay_answer(fetch_context(company_id, connector_name, **kwargs))


@contextlib.contextmanager
def _execution_refusals(connector):
    """A person's connector work refused by its execution, as the answer they see."""
    from celerp.connectors.execution import ExecutionBusy, ExecutionRefused, execution_refusal
    from celerp.connectors.ownership import ConnectorOwnershipError
    from celerp.connectors.relay_token import ConnectorUpgradeRequired, ConnectRequired

    try:
        yield
    except ConnectorOwnershipError as exc:
        raise HTTPException(status_code=409, detail=refusal_detail(exc)) from exc
    except ExecutionBusy as exc:
        raise HTTPException(status_code=409, detail=t("connectors.fail_busy")) from exc
    except ExecutionRefused as exc:
        raise HTTPException(status_code=409, detail=execution_refusal(exc, connector.name)) from exc
    except ConnectorUpgradeRequired as exc:
        raise HTTPException(status_code=426, detail=exc.detail) from exc
    except ConnectRequired as exc:
        raise HTTPException(status_code=402, detail=exc.detail) from exc


@contextlib.asynccontextmanager
async def _products_work(session: AsyncSession, company_id, connector_name: str, purpose: str):
    """A person's change to the connection's products, run inside its execution of the
    products resource, as a products sync runs: refused as busy while one runs. The
    request's transaction ends first, so the work's own transactions begin inside it. Work
    that fails rolls the request's transaction back before the execution is released, so
    the release never waits on the rows the failed work still held."""
    from celerp import connectors
    from celerp.connectors.execution import connector_execution

    try:
        connector = connectors.get(connector_name)
    except KeyError:
        raise HTTPException(status_code=404, detail=t("connectors.unknown_connector", platform=connector_name))
    await session.commit()
    with _execution_refusals(connector):
        async with connector_execution(company_id, connector, purpose, ["products"]) as ex:
            try:
                yield ex
            except BaseException:
                await session.rollback()
                raise


async def _first_sync_row(session: AsyncSession, company_id, connector_name: str, *, for_update: bool = False):
    """The connection's first-sync record (ConnectorFirstSync), None without one."""
    from celerp.models.connector_first_sync import ConnectorFirstSync

    return await session.get(
        ConnectorFirstSync, (str(company_id), connector_name), with_for_update=for_update, populate_existing=True)


async def _ready_config(session: AsyncSession, company_id, connector, entity: str | None = None):
    """The company's connection, refused while it is not connected, its first sync was not
    started (always from its preview) or, until that completes, may not go on yet
    (execution.eligible) for ``entity``, or for any record it syncs."""
    from celerp.connectors.execution import ExecutionRefused, eligible, execution_resource, plan_resources
    from celerp.models.connector_config import ConnectorConfig
    from sqlalchemy import select

    config = await session.scalar(
        select(ConnectorConfig).where(
            ConnectorConfig.company_id == str(company_id),
            ConnectorConfig.connector == connector.name,
        )
    )
    if config is None:
        raise HTTPException(status_code=409, detail=t("error.connector_not_connected", service=connector.display_name))
    row = await _first_sync_row(session, company_id, connector.name)
    if row is None or row.state == "pending":
        raise HTTPException(status_code=409, detail=t("connectors.err_first_sync_needed", service=connector.display_name))
    if row.state != "completed":
        resources = (plan_resources(connector, config.entity_directions) if entity is None
                     else [execution_resource("entity", entity)])
        reasons = [eligible(connector, config, row, "manual_sync", r) for r in resources]
        if None not in reasons:
            reason = reasons[0] if reasons else "first_sync_not_finished"
            with _execution_refusals(connector):
                raise ExecutionRefused(reason)
    return config


async def _manual_sync(session: AsyncSession, company_id, connector, entity: str):
    """Sync ``entity`` now for a person, after the request's transaction ends (the sync's
    transactions begin inside its execution), answering a failure as the person sees it."""
    from celerp.connectors.sync_runner import run_sync

    await session.commit()
    try:
        with _execution_refusals(connector):
            result = await run_sync(connector, company_id, entity, purpose="manual_sync")
            if result.refusal is not None:
                raise result.refusal  # answered as the refusal, never as an error line
            return result
    except HTTPException:
        raise
    except Refused as exc:
        raise HTTPException(status_code=400, detail=refusal_detail(exc))
    except ValueError as exc:
        # A sync engine refuses in its own words (a store's validation errors, a missing SKU).
        raise HTTPException(status_code=400, detail=t(
            "connectors.err_sync_refused", service=connector.display_name, reason=str(exc)))
    except Exception as exc:
        log.exception("connector sync error: %s/%s", connector.name, entity)
        raise HTTPException(status_code=502, detail=t("error.connector_sync_error", service=connector.display_name, detail=exc))


# ── Routes ────────────────────────────────────────────────────────────────────

@router.get("/", response_model=list[ConnectorInfo], openapi_extra={"x-celerp-agent": True, "x-celerp-agent-any-role": True}, summary="List the online stores and apps connected to this company, with their sync status.")
async def list_connectors(
    _company_id: Annotated[str, Depends(get_current_company_id)],
) -> list[ConnectorInfo]:
    from celerp import connectors
    return [
        ConnectorInfo(
            name=c.name,
            display_name=c.display_name,
            entity_flows={
                key: [d.value for d in flow.allowed()] for key, flow in c.entity_flows.items()
            },
            default_directions=c.default_directions,
        )
        for c in connectors.all_connectors()
    ]


@router.post("/{connector_name}/sync", response_model=SyncResponse, openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/connectors/{platform}"}, summary="Sync a connected store or app now.")
async def trigger_sync(
    connector_name: str,
    payload: SyncRequest,
    company_id: Annotated[str, Depends(get_current_company_id)],
    _: None = require_permission("manage_integrations"),
    session: AsyncSession = Depends(get_session),
) -> SyncResponse:
    from celerp import connectors
    try:
        connector = connectors.get(connector_name)
    except KeyError:
        raise HTTPException(status_code=404, detail=t("connectors.unknown_connector", platform=connector_name))

    from celerp.connectors.sync_runner import implements
    if not implements(connector, payload.entity.value):
        raise HTTPException(
            status_code=400,
            detail=t("connectors.err_display_name_does_not_support_entity", display_name=connector.display_name, entity=payload.entity),
        )

    await _ready_config(session, company_id, connector, payload.entity.value)
    result = await _manual_sync(session, company_id, connector, payload.entity.value)
    return SyncResponse(
        connector=connector_name,
        entity=result.entity,
        direction=result.direction.value,
        created=result.created,
        updated=result.updated,
        skipped=result.skipped,
        errors=result.errors,
        ok=result.ok,
    )


@router.post("/{connector_name}/sync-plan", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/connectors/{platform}"}, summary="Start a full sync of a connected store or app in the background, bringing records in and sending them out in every direction it syncs.")
async def trigger_sync_plan(
    connector_name: str,
    company_id: Annotated[str, Depends(get_current_company_id)],
    _: None = require_permission("manage_integrations"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    from celerp import connectors
    try:
        connector = connectors.get(connector_name)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=t("connectors.unknown_connector", platform=connector_name)) from exc

    await _ready_config(session, company_id, connector)

    from celerp.connectors.execution import ExecutionError
    from celerp.connectors.relay_token import ConnectorUpgradeRequired, ConnectRequired
    from celerp.connectors.sync_runner import run_connector_sync
    from celerp.services.background import spawn_background

    async def _run() -> None:
        try:
            await run_connector_sync(connector, company_id, purpose="manual_sync")
        except (ExecutionError, ConnectRequired, ConnectorUpgradeRequired) as exc:
            log.info("connector sync plan not run: %s: %s", connector_name, exc)
        except Exception:
            log.exception("connector sync plan failed: %s", connector_name)

    spawn_background(_run())
    return {"ok": True}


class DirectionRequest(BaseModel):
    entity: str
    direction: str


@open_router.post("/{connector_name}/directions", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/connectors/{platform}"}, summary="Choose the direction one kind of record syncs in with a connected store or app.")
async def set_connector_direction(
    connector_name: str,
    payload: DirectionRequest,
    company_id: Annotated[str, Depends(get_current_company_id)],
    _: None = require_permission("manage_integrations"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Set the direction one kind of record syncs in, under the company lock and the
    connection's row lock taken after the ownership fence. A direction the connector cannot
    sync that record in is refused, naming both. A store whose webhooks follow the
    directions has them marked for reconciling; the execution holding the webhooks
    changes them, never this request."""
    from celerp import connectors
    from celerp.connectors.base import DirectionError, validate_directions
    from celerp.connectors.execution import first_sync_state
    from celerp.connectors.ownership import (
        ConnectorOwnershipError, lock_connection_row, lock_connector_operation,
    )
    from celerp.connectors.registry import service_name
    from celerp.connectors.webhook_reconcile import mark_webhooks_dirty

    try:
        connector = connectors.get(connector_name)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=t("connectors.unknown_connector", platform=connector_name)) from exc
    try:
        await lock_connector_operation(session, company_id, connector_name, require_owner=True)
        config = await lock_connection_row(session, company_id, connector_name)
        if config is None:
            raise ConnectorOwnershipError(t("error.connector_not_here", service=service_name(connector_name)))
    except ConnectorOwnershipError as exc:
        await session.rollback()
        raise HTTPException(status_code=409, detail=refusal_detail(exc)) from exc
    try:
        directions = validate_directions(
            connector, {**(config.entity_directions or {}), payload.entity: payload.direction}
        )
    except DirectionError as exc:
        await session.rollback()
        raise HTTPException(status_code=422, detail=refusal_detail(exc)) from exc
    changed = directions != config.entity_directions
    config.entity_directions = directions
    if changed and config.webhook_secret and await first_sync_state(
            session, company_id, connector_name) not in (None, "pending"):
        await mark_webhooks_dirty(session, config)
    await session.commit()
    return {"entity_directions": directions}


class FrequencyRequest(BaseModel):
    sync_frequency: Literal["manual", "daily"]


@open_router.post("/{connector_name}/frequency", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/connectors/{platform}"}, summary="Choose whether a connected accounting app syncs once a day or only when asked.")
async def set_connector_frequency(
    connector_name: str,
    payload: FrequencyRequest,
    company_id: Annotated[str, Depends(get_current_company_id)],
    _: None = require_permission("manage_integrations"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Set how often a connection syncs on its own, under the connection's ownership fence
    and the company lock."""
    from celerp.connectors.ownership import ConnectorOwnershipError, lock_connector_operation
    from celerp.services.company_lock import lock_company

    try:
        config = await lock_connector_operation(session, company_id, connector_name, require_owner=True)
        await lock_company(session, uuid.UUID(str(company_id)))
    except ConnectorOwnershipError as exc:
        await session.rollback()
        raise HTTPException(status_code=409, detail=refusal_detail(exc)) from exc
    config.sync_frequency = payload.sync_frequency
    await session.commit()
    return {"sync_frequency": config.sync_frequency}


# ── Credential management (API-key platforms) ────────────────────────────────

class ApiKeyCredentials(BaseModel):
    consumer_key: str
    consumer_secret: str
    store_url: str | None = None


def _relay_https_error() -> dict | None:
    """Refuse to send credentials to a non-HTTPS relay (dev escape via env)."""
    import os
    from celerp.gateway.state import relay_http_url

    if relay_http_url().startswith("https://") or os.environ.get("CELERP_ALLOW_HTTP_RELAY"):
        return None
    return {"ok": False, "error": "relay_not_https",
            "detail": t("connectors.err_relay_not_https")}


@router.post("/{connector_name}/credentials", openapi_extra=agent_excluded("secret"))
@needs_modules_for("connector_name", PRODUCT_CHANNEL_MODULES)
async def store_credentials(
    connector_name: str,
    payload: ApiKeyCredentials,
    company_id: Annotated[str, Depends(get_current_company_id)],
    _: None = require_permission("manage_integrations"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Validate API-key credentials against the store, then store them on the relay.

    Returns {"ok": True} on success, else {"ok": False, "error": <code>, "detail": str}
    with error codes: store_rejected, store_unreachable, store_changed,
    subscription_required, relay_not_https, relay_error.
    """
    from celerp import connectors
    from celerp.connectors.execution import stored_refusal

    try:
        connector = connectors.get(connector_name)
    except KeyError:
        raise HTTPException(status_code=404, detail=t("connectors.unknown_connector", platform=connector_name))

    if (err := _relay_https_error()) is not None:
        return err

    # Canonicalise (no trailing slash) so the stored handle matches the store
    # URL WooCommerce sends in webhook deliveries (X-WC-Webhook-Source).
    store_url = (payload.store_url or "").strip().rstrip("/")

    # Validate the credentials against the store BEFORE storing them, so a bad
    # key/secret/URL fails here with a clear message instead of silently failing
    # on the first background sync.
    if connector_name == "woocommerce":
        import os
        if not store_url:
            return {"ok": False, "error": "store_unreachable", "detail": "Store URL is required."}
        allow_http = bool(os.environ.get("CELERP_ALLOW_HTTP_STORE"))
        try:
            from celerp.services.outbound_url import validate_public_base_url
            store_url = await validate_public_base_url(
                store_url,
                allow_http=allow_http,
                reject_query=True,
                reject_fragment=True,
            )
        except ValueError as exc:
            return {"ok": False, "error": "store_unreachable", "detail": stored_refusal(exc, connector_name)}
        try:
            from celerp.services.outbound_url import fetch_public_bytes
            probe = await fetch_public_bytes(
                f"{store_url}/wp-json/wc/v3/products",
                max_bytes=64 * 1024,
                timeout=8.0,
                allow_http=allow_http,
                auth=(payload.consumer_key, payload.consumer_secret),
                params={"per_page": 1, "_fields": "id"},
            )
            if probe.status_code == 401:
                return {"ok": False, "error": "store_rejected",
                        "detail": "store rejected the consumer key/secret (401)"}
            if probe.status_code >= 400:
                return {
                    "ok": False,
                    "error": "store_unreachable",
                    "detail": f"store returned {probe.status_code}",
                }
        except Exception as exc:
            return {"ok": False, "error": "store_unreachable", "detail": stored_refusal(exc, connector_name)}

    elif connector_name == "celerp":
        import json
        from urllib.parse import urlsplit
        from celerp.services.outbound_url import validate_public_base_url, fetch_public_bytes
        try:
            parsed = urlsplit(store_url)
            if (not store_url or parsed.scheme != "https" or not parsed.hostname
                    or parsed.port not in (None, 443) or parsed.path not in ("", "/")
                    or parsed.username is not None or parsed.password is not None
                    or parsed.query or parsed.fragment or payload.consumer_secret):
                return {"ok": False, "error": "store_unreachable",
                        "detail": "Enter the receiving installation's HTTPS address and company key."}
            store_url = await validate_public_base_url(
                store_url, reject_query=True, reject_fragment=True)
            response = await fetch_public_bytes(
                f"{store_url}/company-peers/verify",
                max_bytes=4096, timeout=10.0,
                headers={"Authorization": "Peer " + payload.consumer_key},
                params={"source_company_id": str(company_id)},
            )
            if response.status_code != 200:
                return {"ok": False, "error": "store_rejected",
                        "detail": "The receiving installation rejected this company key."}
            info = json.loads(response.content)
            if (not isinstance(info, dict) or not info.get("scopes")
                    or not info.get("company_id")):
                return {"ok": False, "error": "store_rejected",
                        "detail": "The receiving company did not confirm which records it accepts."}
        except Exception:
            return {"ok": False, "error": "store_unreachable",
                    "detail": "The receiving Celerp installation could not be verified."}

    from celerp.connectors.base import ConnectorCategory, ConnectorContext, SyncFrequency
    from celerp.connectors.ownership import (
        ConnectorOwnershipError,
        ConnectorStoreChangedError,
        bind_connector_store,
        claim_connector_ownership,
        lock_connector_operation,
        prove_store,
        release_connector_ownership,
    )
    category = getattr(connector.category, "value", connector.category)
    default_frequency = (
        SyncFrequency.REALTIME.value
        if category == ConnectorCategory.WEBSITE.value
        else SyncFrequency.MANUAL.value
    )
    store_ctx = ConnectorContext(
        company_id=str(company_id),
        access_token=(payload.consumer_key if connector_name == "celerp"
                      else f"{payload.consumer_key}:{payload.consumer_secret}"),
        store_handle=store_url or None,
    )
    # The store is asked about the company's records before any lock is taken.
    try:
        proven = await prove_store(session, company_id, connector, store_ctx)
    except ConnectorStoreChangedError as exc:
        await session.rollback()
        return {"ok": False, "error": "store_changed", "detail": stored_refusal(exc, connector_name)}

    try:
        config, ownership_created = await claim_connector_ownership(
            session,
            company_id,
            connector_name,
            default_sync_frequency=default_frequency,
            report_created=True,
        )
    except ConnectorOwnershipError as exc:
        await session.rollback()
        raise HTTPException(status_code=409, detail=refusal_detail(exc)) from exc

    if not ownership_created:
        await session.rollback()
        return {
            "ok": False,
            "error": "already_connected",
            "detail": "Disconnect the existing connector before changing credentials.",
        }

    # The proven store is bound, and its old product links become history, in the same
    # commit that makes the company its owner.
    try:
        await bind_connector_store(session, company_id, connector, store_ctx, proven=proven)
    except ConnectorStoreChangedError as exc:
        await session.rollback()
        return {"ok": False, "error": "store_changed", "detail": stored_refusal(exc, connector_name)}

    try:
        if connector_name in PRODUCT_CHANNEL_PLATFORMS:
            from celerp.connectors.product_links import detach_product_links
            await detach_product_links(session, company_id, connector_name)
        await session.commit()
        config = await lock_connector_operation(
            session, company_id, connector_name, require_owner=True, exclusive=True
        )
    except ConnectorOwnershipError as exc:
        await session.rollback()
        raise HTTPException(status_code=409, detail=refusal_detail(exc)) from exc
    except Exception as exc:
        await session.rollback()
        return {"ok": False, "error": "local_cleanup_failed", "detail": str(exc)}

    from celerp.connectors.remote_state import (
        ConnectorRemoteCleanupError,
        revoke_connector_remote_state,
    )

    async def _failure(error: str, detail: str) -> dict:
        try:
            await revoke_connector_remote_state(company_id, connector_name)
        except ConnectorRemoteCleanupError:
            await session.rollback()
            suffix = (
                " The connection could not be cleaned up automatically; "
                "disconnect it before retrying."
            )
            return {"ok": False, "error": error, "detail": (detail + suffix).strip()}

        await session.rollback()
        try:
            await release_connector_ownership(
                session, company_id, connector_name
            )
            await session.commit()
        except Exception as exc:
            await session.rollback()
            return {
                "ok": False,
                "error": "local_cleanup_failed",
                "detail": str(exc),
            }
        return {"ok": False, "error": error, "detail": detail}

    try:
        # Remove any stale remote state before starting the new generation.
        await revoke_connector_remote_state(company_id, connector_name)
    except ConnectorRemoteCleanupError as exc:
        await session.rollback()
        return {
            "ok": False,
            "error": "relay_error",
            "detail": f"{exc} Disconnect it before retrying.",
        }

    from celerp.connectors.relay_token import RelayStoreError, store_api_key
    try:
        await store_api_key(connector_name, payload.consumer_key, payload.consumer_secret, store_url)
    except RelayStoreError as exc:
        if exc.status == 402:
            return await _failure("subscription_required", "")
        return await _failure("relay_error", str(exc))

    if connector_name == "woocommerce":
        import secrets

        # Connecting writes nothing to the store: the first sync creates the webhooks,
        # signed with this secret, and retires any an earlier connection left.
        config.webhook_secret = secrets.token_hex(32)
        config.webhook_hooks = {}

    try:
        await session.commit()
    except Exception as exc:
        return await _failure("local_cleanup_failed", str(exc))
    return {"ok": True}


@router.get("/stripe/account", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/connectors/{platform}"}, summary="Show the Stripe account connected for card payments, which Stripe sync uses.")
async def stripe_account(
    company_id: Annotated[str, Depends(get_current_company_id)],
    _: None = require_permission("manage_integrations"),
) -> dict:
    """The Stripe account the relay holds for card payments: its id and, when Stripe could
    say it now, its name; ``shared`` is why Stripe sync cannot run in this company while
    card payments for another company go to the account (relay_token.account_shared), else
    None. 404 when no Stripe account is connected."""
    from celerp.connectors.relay_token import account_context, account_shared

    account = await _relay_answer(account_context(STRIPE))
    if account is None:
        raise HTTPException(status_code=404, detail=t("connectors.stripe_connect_intro"))
    return {ACCOUNT: account.get("store_handle"), "name": account.get("display_name"),
            "shared": await account_shared(company_id, STRIPE, account)}


@router.get("/stripe/opening-balance", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/connectors/{platform}"}, summary="Show the Stripe balance at the start of the first import day beside the books, with the opening figure that makes them agree.")
async def stripe_opening_balance(
    company_id: Annotated[str, Depends(get_current_company_id)],
    _: None = require_permission("manage_integrations"),
) -> dict:
    """Per currency Stripe holds, its balance on the day before the connection's first import
    day (the company's opening balance date, or the day before a later import-from date) and,
    for the Stripe balance bank account's currency, that bank's books on the date and the
    opening figure that makes them equal Stripe from then on. ``balances`` is None when
    Stripe cannot say now, and empty with no opening balance date."""
    from celerp.connectors import upsert

    require_on(await company_settings(company_id), CHART_MODULE)
    return await upsert.stripe_opening_balance(company_id)


@router.post("/stripe/connect", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/connectors/{platform}"}, summary="Turn on Stripe sync for the Stripe account already connected for card payments.")
async def connect_stripe(
    company_id: Annotated[str, Depends(get_current_company_id)],
    _: None = require_permission("manage_integrations"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Claim Stripe sync for this company. The relay holds the Stripe account connected for
    card payments; with none, with Connect ended, or while card payments for another company
    go to it (relay_token.account_shared), nothing is claimed. Turning it on
    imports nothing: the first sync waits for the person to start it."""
    from celerp.connectors.ownership import ConnectorOwnershipError, claim_connector_ownership
    from celerp.connectors.relay_token import account_context, account_shared

    account = await _relay_answer(account_context(STRIPE))
    if account is None:
        raise HTTPException(status_code=404, detail=t("connectors.stripe_connect_intro"))
    if (shared := await account_shared(company_id, STRIPE, account)) is not None:
        raise HTTPException(status_code=409, detail=shared)
    try:
        await claim_connector_ownership(session, company_id, STRIPE, default_sync_frequency="manual")
    except ConnectorOwnershipError as exc:
        await session.rollback()
        raise HTTPException(status_code=409, detail=refusal_detail(exc)) from exc
    await session.commit()
    return {"ok": True, ACCOUNT: account.get("store_handle"), "name": account.get("display_name")}


@open_router.delete("/{connector_name}/credentials", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/connectors/{platform}"}, summary="Disconnect a connected store or app from this company.")
async def revoke_credentials(
    connector_name: str,
    company_id: Annotated[str, Depends(get_current_company_id)],
    _: None = require_permission("manage_integrations"),
    session: AsyncSession = Depends(get_session),
    force: bool = False,
) -> dict:
    """Disconnect one company-owned connector and clear its local sync state.

    A normal disconnect first confirms the store's webhooks are removed. With
    `force`, it disconnects even when that cannot be confirmed and records
    that it was forced. Imported records keep their store of origin either way.
    ``kept_store_values`` counts the items still holding values the first sync took
    from the store, whose undo record goes with the connection.
    """
    from celerp.connectors.ownership import (
        RESET_STATUS_DISCONNECTED,
        RESET_STATUS_FORCED,
        ConnectorOwnershipAmbiguousError,
        ConnectorOwnershipError,
        connector_release_scope,
        lock_connector_operation,
        release_connector_ownership,
    )

    try:
        try:
            config = await lock_connector_operation(
                session, company_id, connector_name, require_owner=True, exclusive=True
            )
            webhook_ids = list(config.webhook_ids or [])
        except ConnectorOwnershipAmbiguousError:
            rows = await connector_release_scope(session, company_id, connector_name)
            webhook_ids = list(dict.fromkeys(
                wid for row in rows for wid in (row.webhook_ids or [])
            ))
    except ConnectorOwnershipError as exc:
        await session.rollback()
        raise HTTPException(status_code=409, detail=refusal_detail(exc)) from exc

    # Refused before the store forgets anything, while product links are left
    # that only Inventory can turn into history.
    from celerp.connectors.product_links import refuse_while_links_cannot_detach
    await refuse_while_links_cannot_detach(session, company_id, connector_name)

    # The accountant connection is this company's own: when the relay cannot be
    # reached to drop its copy of the key, it disconnects anyway.
    if failure := await _revoke_remote(
        session, company_id, connector_name, webhook_ids, force=force,
        best_effort=connector_name == "celerp",
    ):
        return failure

    # Read before the release forgets the first sync's undo record with the connection.
    first_sync = await _first_sync_row(session, company_id, connector_name)
    kept = first_sync.links_holding_store_values if first_sync is not None else 0
    try:
        await release_connector_ownership(
            session, company_id, connector_name,
            status=RESET_STATUS_FORCED if force else RESET_STATUS_DISCONNECTED,
        )
        await session.commit()
    except Exception as exc:
        await session.rollback()
        return {"ok": False, "error": "local_cleanup_failed", "detail": str(exc)}
    return {"ok": True, "kept_store_values": kept}


async def _revoke_remote(
    session: AsyncSession, company_id: str, connector_name: str,
    webhook_ids: list[str], *, force: bool, best_effort: bool = False,
) -> dict | None:
    """Disconnect the connector remotely. Returns the failure response, with
    the local transaction rolled back, or None when it is disconnected. With
    `best_effort`, a cleanup that cannot be confirmed is logged, not refused."""
    from celerp.connectors.remote_state import (
        ConnectorRemoteCleanupError,
        ConnectorRemoteStateChangedError,
        revoke_connector_remote_state,
    )

    try:
        await revoke_connector_remote_state(
            company_id, connector_name, webhook_ids=webhook_ids, force=force,
        )
    except ConnectorRemoteStateChangedError as exc:
        await session.rollback()
        return {"ok": False, "error": "connection_changed", "detail": str(exc)}
    except ConnectorRemoteCleanupError as exc:
        if best_effort:
            log.warning("%s remote cleanup unconfirmed; disconnecting locally", connector_name)
            return None
        await session.rollback()
        return {"ok": False, "error": "relay_error", "detail": str(exc)}
    return None


# The Shopify store link lives on Celerp Connect (one store to one installation); these
# routes pass its answers through. They sign in through relay_auth_headers, which falls
# back to the installation's own credential, so a store on a Shopify-billed plan links (and
# unlinks) a free Celerp. The
# company that starts a link (asks for a code or pastes one) owns the Shopify connection
# here before any code is spent; no other company reads, starts or ends the link.
_SHOPIFY_CHECK = {"x-celerp-agent-check": SETTINGS_PAGE}


class _LinkAnswerLost(HTTPException):
    """Celerp Connect may have done what a link call asked: its answer never came, or could
    not be read."""


async def _shopify_link_call(method: str, path: str, **kwargs) -> dict:
    """One call of the Shopify store link on Celerp Connect: its answer, or its refusal
    (bad or used code, store linked elsewhere) as it came."""
    from celerp.accounting_roles import refused
    from celerp.gateway.state import RelayCredentialError, relay_auth_headers, relay_http_url, relay_timeout

    try:
        async with httpx.AsyncClient(timeout=relay_timeout(15.0), follow_redirects=False) as client:
            r = await client.request(method, f"{relay_http_url()}{path}",
                                     headers=await relay_auth_headers(client), **kwargs)
        body = r.json()
    except httpx.ConnectError as exc:
        raise HTTPException(status_code=502, detail=t("error.relay_unreachable")) from exc
    except httpx.HTTPError as exc:
        raise _LinkAnswerLost(status_code=502, detail=t("error.relay_unreachable")) from exc
    except RelayCredentialError as exc:
        raise refused(401, "error.relay_signed_out") from exc
    except ValueError:
        raise _LinkAnswerLost(status_code=502, detail=t("error.relay_bad_reply")) from None
    except RuntimeError as exc:  # no credential: this installation never signed in
        raise refused(401, "error.connect_account_first") from exc
    if r.is_success and isinstance(body, dict):
        return body
    detail = body.get("detail") if isinstance(body, dict) else None
    if r.status_code == 422 and isinstance(detail, list) and any("shop" in e.get("loc", ()) for e in detail):
        # The one address Celerp Connect takes is the store's myshopify.com one.
        raise refused(422, "connectors.shopify_address_needed")
    fields = detail if isinstance(detail, dict) else {"message": detail}
    words = fields.get("message")
    if r.status_code in (400, 409, 422, 429) and isinstance(words, str) and words:
        # A workspace linked to another store is told in Celerp's own words which store and
        # where to free it; any other refusal is Celerp Connect's words, quoted, beside its reason.
        from celerp.accounting_roles import catalog_refusal
        refused = (catalog_refusal("connectors.shopify_workspace_linked_elsewhere", store=fields["store"])
                   if fields.get("reason") == "workspace_linked_elsewhere" and fields.get("store")
                   else catalog_refusal("error.cloud_said", reason=words))
        raise HTTPException(status_code=r.status_code, detail={
            **{k: v for k, v in fields.items() if k != "message"}, **refused})
    lost = r.is_success or r.status_code >= 500
    raise (_LinkAnswerLost if lost else HTTPException)(status_code=502, detail=t("error.relay_bad_reply"))


async def _claim_shopify_then(session: AsyncSession, company_id: str, method: str, path: str, **kwargs) -> dict:
    """The company claims the Shopify connection here (first sync waiting for review, old
    product links history), then the link call. A refused call connects nothing and a claim
    refused spends no code; a call whose answer was lost keeps the claim, since the store
    may be linked now and no other company here may take it."""
    from celerp import connectors
    from celerp.connectors.base import SyncFrequency
    from celerp.connectors.ownership import (
        ConnectorOwnershipError, claim_connector_ownership, follow_linked_store)
    from celerp.connectors.shopify_compliance import SHOPIFY

    try:
        _config, created = await claim_connector_ownership(
            session, company_id, SHOPIFY, default_sync_frequency=SyncFrequency.REALTIME.value,
            report_created=True)
        if created:
            from celerp.connectors.product_links import detach_product_links
            await detach_product_links(session, company_id, SHOPIFY)
    except ConnectorOwnershipError as exc:
        await session.rollback()
        raise HTTPException(status_code=409, detail=refusal_detail(exc)) from exc
    try:
        answer = await _shopify_link_call(method, path, **kwargs)
    except _LinkAnswerLost:
        await session.commit()
        raise
    except BaseException:
        await session.rollback()
        raise
    await session.commit()
    await follow_linked_store(session, company_id, connectors.get(SHOPIFY), answer.get("shop"))
    return answer


async def _refuse_unless_shopify_is_ours(session: AsyncSession, company_id: str) -> str:
    """This company's standing on the Shopify connection here (owned or none), refused
    (409) when another company owns it or ownership is unclear."""
    from celerp.connectors.ownership import (
        OWNERSHIP_NONE, OWNERSHIP_OWNED, connector_ownership_state)
    from celerp.connectors.registry import service_name
    from celerp.connectors.shopify_compliance import SHOPIFY

    state = await connector_ownership_state(session, company_id, SHOPIFY)
    if state not in (OWNERSHIP_OWNED, OWNERSHIP_NONE):
        raise HTTPException(status_code=409, detail=t("error.connector_other_company", service=service_name(SHOPIFY)))
    return state


class ShopifyCodeRequest(BaseModel):
    """A code for the store at *shop*."""
    shop: str = Field(max_length=255)


class ShopifyRedeemRequest(BaseModel):
    """A code the Shopify app showed."""
    code: str = Field(max_length=32)


@open_router.get("/shopify/link", openapi_extra={"x-celerp-agent": True, **_SHOPIFY_CHECK}, summary="Show the Shopify store linked to this installation, and its granted access.")
async def shopify_link(
    company_id: Annotated[str, Depends(get_current_company_id)],
    _: None = require_permission("manage_integrations"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    return await _shopify_link_view(session, company_id)


async def _shopify_link_view(session: AsyncSession, company_id: str) -> dict:
    """The link as Celerp Connect has it, and whether it names another store than the one
    the company's connection has synced with (``other_store``)."""
    from celerp import connectors
    from celerp.connectors.ownership import linked_store_replaced
    from celerp.connectors.shopify_compliance import SHOPIFY

    await _refuse_unless_shopify_is_ours(session, company_id)
    view = await _shopify_link_call("GET", "/shopify/link")
    return {**view, "other_store": await linked_store_replaced(
        session, company_id, connectors.get(SHOPIFY), view.get("shop"))}


@open_router.post("/shopify/link/follow", openapi_extra={"x-celerp-agent": True, **_SHOPIFY_CHECK}, summary="Start the Shopify connection over with the store linked now, when it is another store: its first sync waits for review.")
async def shopify_link_follow(
    company_id: Annotated[str, Depends(get_current_company_id)],
    _: None = require_permission("manage_integrations"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """The link, after the connection followed it. ``other_store`` stays true while a sync
    runs or the old product links cannot become history yet."""
    from celerp import connectors
    from celerp.connectors.ownership import follow_linked_store, linked_store_replaced
    from celerp.connectors.shopify_compliance import SHOPIFY

    view = await _shopify_link_view(session, company_id)
    if not view["other_store"]:
        return view
    connector = connectors.get(SHOPIFY)
    await follow_linked_store(session, company_id, connector, view["shop"])
    return {**view, "other_store": await linked_store_replaced(session, company_id, connector, view["shop"])}


@open_router.post("/shopify/link/codes", openapi_extra=agent_excluded("secret"))
async def shopify_link_code(
    body: ShopifyCodeRequest,
    company_id: Annotated[str, Depends(get_current_company_id)],
    _: None = require_permission("manage_integrations"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """A one-use code for the store, and the app's connect screen in its Shopify Admin. The
    company owns the Shopify connection here from now, so a code redeemed in Shopify leaves
    it connected with its first sync waiting for review."""
    return await _claim_shopify_then(session, company_id, "POST", "/shopify/link/codes", json=body.model_dump())


@open_router.post("/shopify/link/redeem", openapi_extra=agent_excluded("secret"))
async def shopify_link_redeem(
    body: ShopifyRedeemRequest,
    company_id: Annotated[str, Depends(get_current_company_id)],
    _: None = require_permission("manage_integrations"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Link the store whose Shopify app showed the code, and connect it to this company
    as an OAuth connect does: the company owns the Shopify connection here, its first
    sync waits for review, and old product links become history. A refused code
    connects nothing."""
    return await _claim_shopify_then(session, company_id, "POST", "/shopify/link/redeem", json=body.model_dump())


@open_router.delete("/shopify/link", openapi_extra={"x-celerp-agent": True, **_SHOPIFY_CHECK}, summary="Unlink the Shopify store from this installation.")
async def shopify_unlink(
    company_id: Annotated[str, Depends(get_current_company_id)],
    _: None = require_permission("manage_integrations"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Unlink the store. The owning company's Shopify connection is disconnected as
    Disconnect does; a link no company here owns is only unlinked."""
    from celerp.connectors.ownership import OWNERSHIP_OWNED, lock_connector_key
    from celerp.connectors.shopify_compliance import SHOPIFY

    await lock_connector_key(session, SHOPIFY, exclusive=True)
    if await _refuse_unless_shopify_is_ours(session, company_id) == OWNERSHIP_OWNED:
        return await revoke_credentials(SHOPIFY, company_id, session=session)
    answer = await _shopify_link_call("DELETE", "/tokens/shopify")
    await session.commit()
    return answer


@router.delete("/{connector_name}/unassigned", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/connectors/{platform}"}, summary="Disconnect a store or app that was connected before each company had its own connections.")
async def reset_unassigned_connector(
    connector_name: str,
    _owner=Depends(require_install_owner),
    session: AsyncSession = Depends(get_session),
    force: bool = False,
) -> dict:
    """Disconnect a connector set up before companies had their own
    connectors, for the whole installation. No company becomes its owner;
    the company that should use it reconnects it afterwards."""
    from celerp import connectors
    from celerp.config import ensure_instance_id
    from celerp.connectors.ownership import (
        RESET_STATUS_DISCONNECTED,
        RESET_STATUS_FORCED,
        ConnectorOwnershipError,
        lock_unassigned_connector,
        release_unassigned_connector,
    )

    try:
        connectors.get(connector_name)
    except KeyError:
        raise HTTPException(status_code=404, detail=t("connectors.unknown_connector", platform=connector_name))

    try:
        rows = await lock_unassigned_connector(session, connector_name)
    except ConnectorOwnershipError as exc:
        await session.rollback()
        raise HTTPException(status_code=409, detail=refusal_detail(exc)) from exc
    webhook_ids = list(dict.fromkeys(
        wid for row in rows for wid in (row.webhook_ids or [])
    ))

    if failure := await _revoke_remote(
        session, ensure_instance_id(), connector_name, webhook_ids, force=force
    ):
        return failure

    try:
        await release_unassigned_connector(
            session, connector_name,
            status=RESET_STATUS_FORCED if force else RESET_STATUS_DISCONNECTED,
        )
        await session.commit()
    except Exception as exc:
        await session.rollback()
        return {"ok": False, "error": "local_cleanup_failed", "detail": str(exc)}
    return {"ok": True}


def _order_changed(connector=None) -> dict:
    """The refusal for marking an order reconciled after its platform changed it again
    (``connector``; WooCommerce when None)."""
    if connector is None or connector.name == "woocommerce":
        return refusal("connectors.order_changed_in_woocommerce",
                       "This order changed in WooCommerce. Select Try again to review the change.")
    from celerp.accounting_roles import catalog_refusal
    return catalog_refusal("connectors.order_changed", service=connector.display_name)


class ReconciledRequest(BaseModel):
    signature: str


def _set_held_order_decision(entry: dict, *, reconciled: bool = False, import_next: str | None = None) -> None:
    """The one writer of a person's decision on an attention entry (Mark reconciled, Undo,
    Import as). Each decision replaces every earlier one, so the sync acts only on the last
    thing the person chose: an Undo or a mark never leaves an older Import as waiting."""
    entry["reconciled"] = reconciled
    entry.pop("import_next", None)
    if import_next is not None:
        entry["import_next"] = import_next


async def _mark_attention_entry(
    session: AsyncSession, company_id, platform: str, entity: str, record_id: str,
    signature: str | None, *, unsigned, changed, missing, marked: bool | None = None,
) -> tuple[dict, bool]:
    """Mark (signature) or unmark (None) one entry of a connector's attention list as
    reconciled by hand, in the caller's transaction, under the company lock the sync takes,
    as (the entry, whether this turned its mark on or off). ``marked`` (when given) is whether
    a mark on the record counts afterwards (reconciled_marks), which the entry keeps so the page
    offers the mark's Undo. Refused with ``unsigned`` for an entry that clears by itself,
    ``changed`` when the record changed since the person saw it, and ``missing`` when it is no
    longer on the list."""
    from celerp.connectors.sync_runner import update_attention_entry
    from celerp.services.company_lock import lock_company
    await lock_company(session, uuid.UUID(str(company_id)))

    def _apply(entry: dict) -> None:
        if not entry.get("signature"):
            raise HTTPException(status_code=409, detail=unsigned)
        if signature is not None and entry["signature"] != signature:
            raise HTTPException(status_code=409, detail=changed)
        flipped.append(bool(entry.get("reconciled")) != (signature is not None))
        _set_held_order_decision(entry, reconciled=signature is not None)
        if marked is not None:
            entry["marked"] = marked

    flipped: list[bool] = []
    entry = await update_attention_entry(session, str(company_id), platform, entity, record_id, _apply)
    if entry is None:
        raise HTTPException(status_code=404, detail=missing)
    return entry, flipped[0]


async def _set_order_reconciled(
    session: AsyncSession, company_id, connector_name: str, order_id: str, signature: str | None, actor_id,
) -> dict:
    """Mark (signature) or unmark (None) one order on ``connector_name``'s attention list as
    reconciled by hand. A WooCommerce order carries the mark too, on the list and on the order
    together; an issued invoice another platform changed is never written, so the list holds it."""
    from celerp import connectors
    try:
        connector = connectors.get(connector_name)
    except KeyError:
        raise HTTPException(status_code=404, detail=t("connectors.unknown_connector", platform=connector_name))
    from celerp.connectors.upsert import STOCK_HELD, held_stock, send_freed_stock

    woocommerce = connector_name == "woocommerce"
    require_on(await company_settings(company_id), "celerp-docs")
    from celerp_docs.doc_service import (
        WooCommerceReconciliationChanged,
        set_woocommerce_order_reconciled,
    )

    if woocommerce and not order_id.isdigit():
        raise HTTPException(status_code=422, detail=t("connectors.err_order_id_must_woocommerce_order_number"))
    entry, _ = await _mark_attention_entry(
        session, company_id, connector_name, SyncEntity.ORDERS.value, order_id, signature,
        unsigned=t("error.order_clears_itself"), changed=_order_changed(connector),
        missing=t("error.order_no_attention"),
    )
    try:
        # An order whose number another record holds, or that could not come in, was never
        # imported in this state: the list holds its mark.
        if woocommerce and not (entry.get("number_held") or entry.get(STOCK_HELD)):
            await set_woocommerce_order_reconciled(
                session, str(company_id), order_id,
                signature=entry["signature"], reconciled=signature is not None,
                reason=entry.get("reason"), actor_id=actor_id,
            )
    except WooCommerceReconciliationChanged as exc:
        await session.rollback()
        raise HTTPException(status_code=409, detail=_order_changed()) from exc
    except Refused as exc:
        await session.rollback()
        raise HTTPException(status_code=404, detail=refusal_detail(exc)) from exc
    await session.commit()
    await send_freed_stock(company_id, connector_name, set(entry.get(STOCK_HELD) or ()) - held_stock([entry]))
    return {"entry": entry}


@router.post("/{connector_name}/orders/{order_id}/reconciled", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/connectors/{platform}"}, summary="Mark a changed order of a connected store or accounting system as reconciled by hand so the import leaves it alone.")
async def mark_order_reconciled(
    connector_name: str,
    order_id: str,
    payload: ReconciledRequest,
    company_id: Annotated[str, Depends(get_current_company_id)],
    user=Depends(get_current_user),
    _: None = require_permission("manage_integrations"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """A person reconciled this order change by hand; the import leaves the
    order alone until the platform changes it again."""
    return await _set_order_reconciled(session, company_id, connector_name, order_id, payload.signature, user.id)


@router.post("/woocommerce/orders/{order_id}/import-next", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/connectors/woocommerce"}, summary="Import a WooCommerce order whose number is already taken under the next free number.")
async def import_order_under_next_number(
    order_id: str,
    payload: ReconciledRequest,
    company_id: Annotated[str, Depends(get_current_company_id)],
    _: None = require_permission("manage_integrations"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Import an order whose number another record holds under the next free WOO-<n>-<k>,
    now, answering the number it took and its document; the order's own reason when it still
    waits on a person. ``payload.signature`` is the order state the person reviewed: the choice
    is stored with it, and the sync imports under the next number only while the order in
    WooCommerce still has that state."""
    from celerp import connectors
    from celerp.connectors.sync_runner import attention_entries, update_attention_entry
    from celerp.models.projections import Projection
    from celerp.services.company_lock import lock_company

    connector = connectors.get("woocommerce")
    # Refused before the choice is saved, by the modules the import it runs declares.
    require_on(await company_settings(company_id), *connector.sync_orders.needs_modules)
    if not order_id.isdigit():
        raise HTTPException(status_code=422, detail=t("connectors.err_order_id_must_woocommerce_order_number"))
    await _ready_config(session, company_id, connector, SyncEntity.ORDERS.value)
    await lock_company(session, uuid.UUID(str(company_id)))

    def _apply(entry: dict) -> None:
        if not entry.get("number_held"):
            raise HTTPException(status_code=409, detail=t("error.order_number_not_held"))
        if entry.get("signature") != payload.signature:
            raise HTTPException(status_code=409, detail=_order_changed())
        _set_held_order_decision(entry, import_next=payload.signature)

    if await update_attention_entry(
        session, str(company_id), "woocommerce", SyncEntity.ORDERS.value, order_id, _apply
    ) is None:
        raise HTTPException(status_code=404, detail=t("error.order_no_attention"))
    await _manual_sync(session, company_id, connector, SyncEntity.ORDERS.value)
    entity_id = f"doc:woocommerce:order:{order_id}"
    doc = await session.get(Projection, {"company_id": uuid.UUID(str(company_id)), "entity_id": entity_id})
    if doc is not None:
        return {"number": (doc.state or {}).get("ref_id"), "doc_id": entity_id}
    waiting = next((e for e in await attention_entries(str(company_id), "woocommerce", SyncEntity.ORDERS.value)
                    if str(e.get("id")) == order_id), None)
    raise HTTPException(status_code=409, detail=t("connectors.err_order_still_refused", reason=refusal_text(waiting["reason"]))
                        if waiting else t("error.order_no_attention"))


@router.delete("/{connector_name}/orders/{order_id}/reconciled", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/connectors/{platform}"}, summary="Clear the reconciled mark of an order so it needs reconciling again.")
async def unmark_order_reconciled(
    connector_name: str,
    order_id: str,
    company_id: Annotated[str, Depends(get_current_company_id)],
    user=Depends(get_current_user),
    _: None = require_permission("manage_integrations"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Undo a mark: the order needs reconciliation again."""
    return await _set_order_reconciled(session, company_id, connector_name, order_id, None, user.id)


async def _set_stripe_balance_move_reconciled(
    session: AsyncSession, company_id, txn_id: str, signature: str | None,
) -> dict:
    """Mark (signature) or unmark (None) a Stripe balance move the sync listed for a person
    to record. Nothing is posted for the move: the mark lives in the books
    (reconciled_marks, through mark_stripe_balance_move), naming the hand entry the person recorded it with, so
    it moves with the books wherever they go and a void of that entry lists the move again;
    the list shows it at once. A mark with no such entry is refused with its way out, and
    nothing is stored. A mark says the person recorded what the listing showed, which held the
    move's fee either as a line of its own or inside the whole amount, so the fee counts as
    asked of them (auto_je.ask_about_fee, nothing when it is in the books) in the same
    transaction: no notice asks for it again and its fee report does not book it a second
    time. An unmark takes back the newest mark that counts, whether the list showed the move
    reconciled or listed it again with an older mark still counting (reconciled_marks.unmark),
    and, once no mark on the move counts, that ask (auto_je.withdraw_fee_ask), so the fee is
    booked or asked again."""
    from celerp.connectors.upsert import mark_stripe_balance_move
    from celerp.services import reconciled_marks
    from celerp.services.auto_je import ask_about_fee, withdraw_fee_ask
    from celerp.services.company_lock import lock_company

    require_on(await company_settings(company_id), CHART_MODULE)
    not_listed = refusal("connectors.stripe_balance_not_listed",
                         "This Stripe balance move is not waiting to be marked reconciled. "
                         "Select Try again to see where it stands.")
    cid = uuid.UUID(str(company_id))
    marked = True
    if signature is None:
        await lock_company(session, cid)
        marked = await reconciled_marks.unmark(session, cid, STRIPE, txn_id)
    entry, flipped = await _mark_attention_entry(
        session, company_id, STRIPE, SyncEntity.JOURNALS.value, txn_id, signature,
        unsigned=not_listed, changed=not_listed, missing=not_listed, marked=marked,
    )
    if signature is None:
        await withdraw_fee_ask(session, cid, txn_id)
    else:
        if flipped:
            await mark_stripe_balance_move(session, cid, entry)
        if int((entry.get("move") or {}).get("fee") or 0):
            await ask_about_fee(session, cid, txn_id, "listing")
    await session.commit()
    return {"entry": entry}


@router.post("/stripe/balance-moves/{txn_id}/reconciled", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/connectors/{platform}"}, summary="Mark a Stripe balance move Celerp does not post as recorded by hand, after recording it in the books.")
async def mark_stripe_balance_move_reconciled(
    txn_id: str,
    payload: ReconciledRequest,
    company_id: Annotated[str, Depends(get_current_company_id)],
    _: None = require_permission("manage_integrations"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """A person recorded this Stripe balance move in the books; the list keeps it under
    Reconciled."""
    return await _set_stripe_balance_move_reconciled(session, company_id, txn_id, payload.signature)


@router.delete("/stripe/balance-moves/{txn_id}/reconciled", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/connectors/{platform}"}, summary="Clear the reconciled mark of a Stripe balance move so it needs recording again.")
async def unmark_stripe_balance_move_reconciled(
    txn_id: str,
    company_id: Annotated[str, Depends(get_current_company_id)],
    _: None = require_permission("manage_integrations"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Undo a mark: the balance move needs recording again."""
    return await _set_stripe_balance_move_reconciled(session, company_id, txn_id, None)


async def _set_stripe_payment_reconciled(
    session: AsyncSession, company_id, payment_id: str, signature: str | None,
) -> dict:
    """Mark (signature) or unmark (None) a Stripe payment the relay refused for good (no
    Celerp action clears it). A marked payment is not asked of the relay again until it is
    unmarked. The mark lives in the books (reconciled_marks), so it moves with the books
    wherever they go; the list shows it at once."""
    from celerp.services import reconciled_marks

    not_listed = refusal("connectors.stripe_payment_not_listed",
                         "This Stripe payment is not waiting to be marked reconciled. "
                         "Select Try again to see where it stands.")
    entry, flipped = await _mark_attention_entry(
        session, company_id, STRIPE, SyncEntity.ORDERS.value, payment_id, signature,
        unsigned=not_listed, changed=not_listed, missing=not_listed,
    )
    cid = uuid.UUID(str(company_id))
    if flipped and signature is None:
        await reconciled_marks.unmark(session, cid, STRIPE, payment_id)
    elif flipped:
        await reconciled_marks.mark(session, cid, STRIPE, payment_id, je_id=None, missing=0,
                                    entry=entry)
    await session.commit()
    return {"entry": entry}


@router.post("/stripe/payments/{payment_id}/reconciled", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/connectors/{platform}"}, summary="Mark a Stripe payment Celerp can never record here as reconciled, after checking it in the books.")
async def mark_stripe_payment_reconciled(
    payment_id: str,
    payload: ReconciledRequest,
    company_id: Annotated[str, Depends(get_current_company_id)],
    _: None = require_permission("manage_integrations"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """A person checked this Stripe payment in the books; the list keeps it under Reconciled
    and the sync stops asking the relay for it."""
    return await _set_stripe_payment_reconciled(session, company_id, payment_id, payload.signature)


@router.delete("/stripe/payments/{payment_id}/reconciled", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/connectors/{platform}"}, summary="Clear the reconciled mark of a Stripe payment so the sync asks for it again.")
async def unmark_stripe_payment_reconciled(
    payment_id: str,
    company_id: Annotated[str, Depends(get_current_company_id)],
    _: None = require_permission("manage_integrations"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Undo a mark: the next sync asks the relay for the payment again."""
    return await _set_stripe_payment_reconciled(session, company_id, payment_id, None)


@router.get("/{connector_name}/first-sync/preview", openapi_extra={"x-celerp-agent": True}, summary="Show what the first sync of a connected store or app would bring in and send out, before it starts.")
async def preview_first_sync(
    connector_name: str,
    company_id: Annotated[str, Depends(get_current_company_id)],
    orders_from: date | None = None,
    _: None = require_permission("manage_integrations"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """What starting the first sync in the connection's current directions would do,
    importing orders from ``orders_from`` (the company's today when not given). Reads both sides and
    writes to neither."""
    import dataclasses

    from fastapi.encoders import jsonable_encoder

    from celerp import connectors

    try:
        connector = connectors.get(connector_name)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=t("connectors.unknown_connector", platform=connector_name)) from exc
    config = await _owned_config(session, company_id, connector)
    row = await _first_sync_row(session, company_id, connector_name)
    if row is None or row.state != "pending":
        raise HTTPException(status_code=409, detail=t("connectors.err_first_sync_done"))
    preview = await _read_preview(session, connector, company_id, config.id, dict(config.entity_directions), orders_from)
    return jsonable_encoder(dataclasses.asdict(preview))


async def _read_preview(session: AsyncSession, connector, company_id, config_id: int, directions: dict,
                        orders_from: date | None):
    """The first sync's preview read from the store, outside any lock: what the preview
    page shows and what Start compares the person's receipt with. Orders start where the
    import starts them (first_sync.orders_start_day) from the day ``orders_from``, the
    company's today when not given; a day the opening balance date or a retired company's
    payments on the account (floor_day) moved later is the day shown and saved, with a line
    saying why. Ends the session's transaction before the
    store is read."""
    from datetime import timedelta

    from celerp.connectors.first_sync import build_preview, day_start, floor_day, orders_start_day
    from celerp.services.business_time import company_today

    await session.commit()
    ctx = await _connector_context(str(company_id), connector.name)
    if ctx is None:
        raise HTTPException(status_code=409, detail=t("error.connector_not_connected", service=connector.display_name))
    picked = orders_from or await company_today(session, company_id)
    day = await orders_start_day(session, company_id, picked, not_before=ctx.not_before)
    start = await day_start(session, company_id, day)
    floor = await floor_day(session, company_id, ctx.not_before)
    await session.commit()
    try:
        preview = await build_preview(connector, ctx, directions, day, start, config_id)
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(status_code=502, detail=t(
            "connectors.err_preview", service=connector.display_name, detail=exc)) from exc
    if day == floor and day != picked:
        preview.start_notice = t("connectors.preview_orders_from_retired", service=connector.display_name,
                                 start=day)
    elif day != picked:
        preview.start_notice = t("connectors.preview_orders_from_opening",
                                 opening=day - timedelta(days=1), start=day)
    return preview


@router.get("/{connector_name}/first-sync/summary", openapi_extra={"x-celerp-agent": True}, summary="Show what the first sync of a connection did and how to undo it.")
async def first_sync_summary(
    connector_name: str,
    company_id: Annotated[str, Depends(get_current_company_id)],
    _: None = require_permission("manage_integrations"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """What the first sync did and how to undo it: its state (with the reason when it needs
    attention), the import of the products it created,
    each link it made (with its undo's outcome and what that undo kept), and the
    invoices whose creation names it (first_sync_metadata), newest first. Invoices are voided one by one, which keeps their audit trail."""
    import uuid

    import sqlalchemy as sa

    from celerp import connectors
    from celerp.connectors.base import FIRST_SYNC_METADATA_KEY
    from celerp.models.import_batch import ImportBatch
    from celerp.models.ledger import LedgerEntry
    from celerp.models.projections import Projection

    try:
        connector = connectors.get(connector_name)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=t("connectors.unknown_connector", platform=connector_name)) from exc
    await _owned_config(session, company_id, connector)
    first_sync = await _first_sync_row(session, company_id, connector_name)
    undo = dict((first_sync.undo if first_sync is not None else None) or {})
    batch = None
    if first_sync is not None and first_sync.batch_id:
        row = await session.get(ImportBatch, uuid.UUID(first_sync.batch_id))
        if row is not None:
            batch = {"id": str(row.id), "rows": row.row_count, "status": row.status}
    links = list(undo.get("links") or [])
    items = {row.entity_id: row.state or {} for row in (await session.execute(sa.select(Projection).where(
        Projection.company_id == uuid.UUID(str(company_id)),
        Projection.entity_id.in_([link["entity_id"] for link in links])))).scalars()} if links else {}
    invoices = []
    if first_sync is not None and first_sync.operation_id:
        # The documents whose creation names this first sync (first_sync_metadata).
        cid = uuid.UUID(str(company_id))
        created = sa.select(LedgerEntry.entity_id).where(
            LedgerEntry.company_id == cid, LedgerEntry.entity_type == "doc",
            LedgerEntry.event_type == "doc.created",
            LedgerEntry.metadata_[FIRST_SYNC_METADATA_KEY].as_string() == first_sync.operation_id)
        rows = (await session.execute(sa.select(Projection).where(
            Projection.company_id == cid, Projection.entity_type == "doc", Projection.entity_id.in_(created),
        ).order_by(Projection.created_at.desc(), Projection.entity_id.desc()))).scalars().all()
        invoices = [{"entity_id": r.entity_id,
                     "number": (r.state or {}).get("doc_number") or (r.state or {}).get("ref_id"),
                     "total": (r.state or {}).get("total"), "status": (r.state or {}).get("status")}
                    for r in rows]
    return {
        "started_at": first_sync.started_at.isoformat() if first_sync is not None and first_sync.started_at else None,
        "state": first_sync.state if first_sync is not None else None,
        "error": first_sync.error if first_sync is not None else None,
        "next_attempt_at": first_sync.next_attempt_at.isoformat()
        if first_sync is not None and first_sync.next_attempt_at else None,
        "batch": batch,
        "links": [_link_summary(link, items.get(link["entity_id"])) for link in links],
        "invoices": invoices,
        "outbound": await _outbound_waiting(session, company_id, connector_name),
    }


async def _outbound_waiting(session: AsyncSession, company_id, connector_name: str) -> dict:
    """The changes waiting to be sent to the store (parked, or backing off after a failed
    attempt) and the reason the latest of them gave."""
    import sqlalchemy as sa

    from celerp.models.connector_config import OutboundQueue

    waiting = (OutboundQueue.company_id == str(company_id), OutboundQueue.connector == connector_name,
               OutboundQueue.status == "pending", OutboundQueue.next_retry_at > sa.func.now())
    return {
        "waiting": await session.scalar(sa.select(sa.func.count()).where(*waiting)),
        "reason": await session.scalar(sa.select(OutboundQueue.error_message).where(*waiting)
                                       .order_by(OutboundQueue.id.desc()).limit(1)),
    }


def _link_summary(link: dict, item: dict | None) -> dict:
    """One link on the first sync's summary: the item (its SKU and name now; None once it
    is gone), its undo outcome (None while still to undo), the fields and files its undo
    kept because they changed since, and how many files the first sync pulled onto it."""
    kept = link.get("kept") or {}
    return {"entity_id": link["entity_id"], "sku": (item or {}).get("sku"), "name": (item or {}).get("name"),
            "outcome": link.get("outcome"),
            "fields": kept.get("fields") or {}, "kept_files": kept.get("files") or [],
            "files": len(link.get("files") or [])}


async def _owned_config(session: AsyncSession, company_id, connector):
    from celerp.connectors.ownership import ConnectorOwnershipError, lock_connector_operation

    try:
        config = await lock_connector_operation(session, company_id, connector.name, require_owner=True)
    except ConnectorOwnershipError as exc:
        await session.rollback()
        raise HTTPException(status_code=409, detail=refusal_detail(exc)) from exc
    await session.commit()
    return config


class FirstSyncRequest(BaseModel):
    """The choices a person made on the first sync's preview."""
    directions: dict[str, str]
    match: Literal["keep", "take"]
    # The earliest order date to import, a day in the company's business time zone; none starts
    # at the start of the company's today, as the preview reads it.
    orders_from: date | None = None
    # The version of the preview the person reviewed: Start refuses once it changed, and
    # without one (the preview never loaded) as if it had.
    preview_version: str = Field(default="", max_length=64)


@router.post("/{connector_name}/first-sync", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/connectors/{platform}"}, summary="Start the first sync of a connected store or app with the choices reviewed on its preview.")
async def start_first_sync(
    connector_name: str,
    payload: FirstSyncRequest,
    company_id: Annotated[str, Depends(get_current_company_id)],
    user=Depends(get_current_user),
    _: None = require_permission("manage_integrations"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Start a connection's first sync with the choices reviewed on its preview: the
    directions, the earliest order date and how SKU matches link. The preview is read
    again, outside every lock, with those choices; when it is no longer the version the
    person reviewed (the store, the catalog or the connection changed since), Start is
    refused and the page shows the preview again. It runs once, in the background, and
    only on the store products the person reviewed: it first sets up the store's
    webhooks, and when the store refuses, the first sync needs attention with the store's
    reason."""
    import uuid
    from datetime import datetime, timezone

    from celerp import connectors
    from celerp.connectors.base import DirectionError, entity_allowed, validate_directions
    from celerp.connectors.ownership import (
        ConnectorOwnershipError, bind_reviewed_store, lock_connector_operation)
    from celerp.connectors.webhook_reconcile import mark_webhooks_dirty
    from celerp.models.import_batch import ImportBatch

    try:
        connector = connectors.get(connector_name)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=t("connectors.unknown_connector", platform=connector_name)) from exc
    try:
        directions = validate_directions(connector, payload.directions)
    except DirectionError as exc:
        raise HTTPException(status_code=422, detail=refusal_detail(exc)) from exc
    previewed = await _owned_config(session, company_id, connector)
    row = await _first_sync_row(session, company_id, connector_name)
    if row is None or row.state != "pending":
        raise HTTPException(status_code=409, detail=t("connectors.err_first_sync_done"))
    config_id = previewed.id
    preview = await _read_preview(session, connector, company_id, config_id, directions, payload.orders_from)
    if preview.version != payload.preview_version:
        raise HTTPException(status_code=409, detail=t("connectors.err_preview_changed", service=connector.display_name))

    try:
        config = await lock_connector_operation(
            session, company_id, connector_name, require_owner=True, exclusive=True)
    except ConnectorOwnershipError as exc:
        await session.rollback()
        raise HTTPException(status_code=409, detail=refusal_detail(exc)) from exc
    first_sync = await _first_sync_row(session, company_id, connector_name, for_update=True)
    if first_sync is None or first_sync.state != "pending":
        await session.rollback()
        raise HTTPException(status_code=409, detail=t("connectors.err_first_sync_done"))
    if config.id != config_id:  # reconnected since the preview was read
        await session.rollback()
        raise HTTPException(status_code=409, detail=t("connectors.err_preview_changed", service=connector.display_name))

    now = datetime.now(timezone.utc)
    await bind_reviewed_store(session, company_id, connector, preview.store)
    config.entity_directions = directions
    config.orders_from = preview.orders_from  # the day the person reviewed, never a second default
    batch_id = None
    if entity_allowed(connector, "products", directions):
        batch = ImportBatch(
            company_id=uuid.UUID(str(company_id)), entity_type="item",
            filename=t("connectors.first_sync_batch", service=connector.display_name),
            row_count=0, entity_ids=[], idempotency_keys=[], reversible=True,
        )
        session.add(batch)
        await session.flush()
        batch_id = str(batch.id)
    first_sync.state = "starting"
    first_sync.directions = directions
    first_sync.match = payload.match
    first_sync.preview_version = preview.version
    first_sync.reviewed = preview.reviewed
    first_sync.reviewed_stock = preview.reviewed_stock
    first_sync.watermark = now
    first_sync.started_by = str(user.id)
    first_sync.started_at = now
    first_sync.batch_id = batch_id
    first_sync.operation_id = str(uuid.uuid4())
    first_sync.undo = {"links": []}
    first_sync.error = None
    if config.webhook_secret:
        await mark_webhooks_dirty(session, config)
    if connector_name == "shopify":
        # A Shopify item sends its stock only once its sync is on: the person just approved these.
        from celerp.services.company_lock import lock_projections

        sending = [r["entity_id"] for r in preview.matches if r["sends_stock"]]
        for item in (await lock_projections(session, company_id, sending)).values():
            await _set_shopify_sync(session, company_id, item, True, user.id)
    await session.commit()
    _spawn_first_sync(company_id, connector_name)
    return {"ok": True}


async def _set_shopify_sync(session: AsyncSession, company_id, item, on: bool, actor_id) -> bool:
    """Turn an item's outbound Shopify sync on or off; False when a person already did. The caller
    holds the Shopify fence (emit_event)."""
    import uuid

    from celerp.events.engine import emit_event
    from celerp_inventory.services import shop_sync_unset

    if item.is_sync_to_shopify is on and item.entity_id not in await shop_sync_unset(session, company_id, [item]):
        return False
    await emit_event(session, company_id=company_id, entity_id=item.entity_id, entity_type="item",
                     event_type="shop.sync.enabled" if on else "shop.sync.disabled", data={},
                     actor_id=actor_id, location_id=None, source="connector_ui",
                     idempotency_key=str(uuid.uuid4()), metadata_={})
    return True


def _spawn_first_sync(company_id, connector_name: str) -> None:
    """Run a started first sync in the background (sync_runner.execute_first_sync); one a
    stopped process leaves behind is resumed by the execution sweeper."""
    from celerp.connectors.sync_runner import execute_first_sync
    from celerp.services.background import spawn_background

    async def _run() -> None:
        try:
            await execute_first_sync(company_id, connector_name)
        except Exception:
            log.exception("first sync failed: %s", connector_name)

    spawn_background(_run())


@router.post("/{connector_name}/first-sync/retry", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/connectors/{platform}"}, summary="Start again a first sync that needs attention.")
async def retry_first_sync(
    connector_name: str,
    company_id: Annotated[str, Depends(get_current_company_id)],
    _: None = require_permission("manage_integrations"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Start a first sync that needs attention again, with the choices, import batch and
    order cutoff it started with; it runs only what did not complete."""
    from celerp import connectors
    from celerp.connectors import sync_runner
    from celerp.connectors.ownership import ConnectorOwnershipError, lock_connector_operation

    try:
        connectors.get(connector_name)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=t("connectors.unknown_connector", platform=connector_name)) from exc
    try:
        await lock_connector_operation(session, company_id, connector_name, require_owner=True, exclusive=True)
        await sync_runner.retry_first_sync(session, company_id, connector_name)
    except ConnectorOwnershipError as exc:
        await session.rollback()
        raise HTTPException(status_code=409, detail=refusal_detail(exc)) from exc
    except ValueError as exc:
        await session.rollback()
        raise HTTPException(status_code=409, detail=t("connectors.err_first_sync_not_failed")) from exc
    await session.commit()
    _spawn_first_sync(company_id, connector_name)
    return {"ok": True}


@router.post("/{connector_name}/outbound/retry", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/connectors/{platform}"}, summary="Send the changes waiting for a connected store now.")
async def retry_outbound(
    connector_name: str,
    company_id: Annotated[str, Depends(get_current_company_id)],
    _: None = require_permission("manage_integrations"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Try the changes waiting to be sent to the store now: every wait of the connection's
    deferred work ends (execution.resume_reruns), and the queue sends them at its next pass."""
    from celerp import connectors
    from celerp.connectors import execution

    try:
        connector = connectors.get(connector_name)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=t("connectors.unknown_connector", platform=connector_name)) from exc
    await _owned_config(session, company_id, connector)
    await execution.resume_reruns(company_id, connector_name)
    return {"ok": True}


@router.post("/{connector_name}/first-sync/undo-links", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/connectors/{platform}", "x-celerp-agent-result-permissions": ["edit_inventory_amounts", "set_inventory_prices"]}, summary="Undo the links the first sync made between store products and existing items.")
async def undo_first_sync_links(
    connector_name: str,
    company_id: Annotated[str, Depends(get_current_company_id)],
    user=Depends(get_current_user),
    role: str = Depends(get_current_role),
    settings: dict = Depends(get_current_company_settings),
    _: None = require_permission("manage_integrations"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Undo the links the first sync made to items Celerp already had, as far as each is
    still the first sync's (celerp_inventory.services.undo_external_link): a value or file
    changed since, or a link the item no longer holds, is kept and listed in ``kept``. Each
    link's outcome is saved on the undo record in the same transaction, so a failed undo
    changes nothing and its repeat settles only the links still open. The items the first
    sync created are undone in Import History."""
    require_on(await company_settings(company_id), "celerp-inventory")
    from celerp_inventory import services as inventory

    from celerp.services.company_lock import lock_company

    async with _products_work(session, company_id, connector_name, "undo"):
        # The company before the first-sync row, as every company write takes it (lock order).
        await lock_company(session, uuid.UUID(str(company_id)))
        first_sync = await _first_sync_row(session, company_id, connector_name, for_update=True)
        undo = dict((first_sync.undo if first_sync is not None else None) or {})
        if all("outcome" in link for link in undo.get("links") or []):
            await session.rollback()
            raise HTTPException(status_code=409, detail=t("connectors.err_no_links_to_undo"))
        undone, kept, links = 0, [], []
        for link in sorted(undo["links"], key=lambda link: link["entity_id"]):
            if "outcome" not in link:
                result = await inventory.undo_external_link(
                    session, company_id, connector_name, link, role=role, settings=settings,
                    actor_id=user.id, source="connector_ui")
                link = {**link, "outcome": result["outcome"], "kept": {
                    "fields": result["kept"], "files": result["files"]}}
                undone += result["outcome"] == "undone"
                if result["outcome"] != "undone" or result["kept"] or result["files"]:
                    kept.append({"entity_id": link["entity_id"], "outcome": result["outcome"],
                                 "fields": result["kept"], "files": result["files"]})
            links.append(link)
        first_sync.undo = {**undo, "links": links}
        await session.commit()
        return {"undone": undone, "kept": kept}


class ConflictChoice(BaseModel):
    keep: str  # "store": take the store's values; "celerp": keep Celerp's


@router.post("/{connector_name}/products/{record_id}/resolve", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/connectors/{platform}"}, summary="Choose which value to keep for a product field changed both in Celerp and in the store.")
async def resolve_product_conflict(
    connector_name: str,
    record_id: str,
    payload: ConflictChoice,
    company_id: Annotated[str, Depends(get_current_company_id)],
    user=Depends(get_current_user),
    _: None = require_permission("manage_integrations"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """A person chose between the two values of a product field changed in both
    systems. Either way the link now agrees on the store's value and no longer holds the
    field, so a later pull leaves it alone; keeping Celerp's value sends it out at the next sync when
    products go out. Taking the store's is an ordinary item edit, undone by editing
    the item back."""
    from celerp.connectors.sync_runner import remove_attention_entry
    from celerp.events.engine import emit_event
    from celerp.services.field_fingerprints import HELD_KEY, LINK_KEY, fingerprint
    require_on(await company_settings(company_id), "celerp-inventory")
    from celerp_inventory.services import (
        lock_external_identity_namespace,
        resolve_catalog_anchor_for_item,
        set_external_link_state,
    )
    from celerp.connectors.product_links import external_link_for_state

    if connector_name not in PRODUCT_CHANNEL_PLATFORMS or payload.keep not in ("store", "celerp"):
        raise HTTPException(status_code=422, detail=t("connectors.err_conflict_choice"))
    async with _products_work(session, company_id, connector_name, "resolve"):
        entry = await remove_attention_entry(
            session, str(company_id), connector_name, SyncEntity.PRODUCTS.value, record_id)
        if entry is None or entry.get("kind") != "conflict":
            await session.rollback()
            raise HTTPException(status_code=404, detail=t("connectors.err_conflict_gone"))
        entity_id, fields = entry["entity_id"], entry["fields"]
        # The store's links before the item row the store-value edit writes (lock order).
        await lock_external_identity_namespace(session, company_id, connector_name)
        anchor = await resolve_catalog_anchor_for_item(session, company_id, entity_id)
        link = external_link_for_state(anchor.state or {}, connector_name)
        if not link:
            await session.rollback()
            raise HTTPException(status_code=404, detail=t("connectors.err_conflict_gone"))
        if payload.keep == "store":
            state = anchor.state or {}
            changed = {key: {"old": state.get(key), "new": both["remote"]} for key, both in fields.items()}
            if "sale_price" in fields:
                changed["retail_price"] = {"old": state.get("retail_price"), "new": fields["sale_price"]["remote"]}
            await emit_event(
                session, company_id=company_id, entity_id=entity_id, entity_type="item",
                event_type="item.updated", data={"fields_changed": changed}, actor_id=user.id,
                location_id=None, source="connector_ui",
                idempotency_key=f"conflict:{connector_name}:{entity_id}:v{anchor.version}", metadata_={},
            )
        agreed = {**(link.get(LINK_KEY) or {}),
                  **{key: fingerprint(both["remote"]) for key, both in fields.items()}}
        await set_external_link_state(
            session, company_id, entity_id, connector_name, link_updates={
                LINK_KEY: agreed, HELD_KEY: [key for key in link.get(HELD_KEY) or () if key not in fields]},
            actor_id=user.id, source="connector_ui",
        )
        await session.commit()
        return {"entry": entry, "kept": payload.keep}


_ITEM_SYNC_LIMIT = 200


class ItemSyncRequest(BaseModel):
    entity_ids: list[str]
    # publish: link or create the product, published; unpublish: set it to draft in the
    # store, keeping the link; stop / resume: stop or resume syncing it, in Celerp only.
    action: Literal["publish", "unpublish", "stop", "resume"]
    # Item -> the existing store product (same SKU) a person agreed to link it to.
    confirm_link: dict[str, str] = {}


@local_router.post("/{connector_name}/sync", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/connectors/{platform}"}, summary="Publish, unpublish, stop or resume syncing chosen items with a connected store.")
@needs_modules_for("connector_name", PRODUCT_CHANNEL_MODULES)
async def set_item_sync(
    connector_name: str, payload: ItemSyncRequest,
    company_id: Annotated[str, Depends(get_current_company_id)],
    user=Depends(get_current_user), _: None = require_permission("adjust_inventory"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Publish, unpublish, stop or resume catalog products on one connected channel.

    Publishing an item whose SKU the store already has asks first: the item is listed
    under ``needs_confirmation`` with the store product's id and name, and is linked when
    sent again in ``confirm_link`` with that product's id. Unpublish sets the store product
    to draft and keeps the link, so Publish undoes it; nothing is ever deleted in the store."""
    if connector_name not in PRODUCT_CHANNEL_PLATFORMS:
        raise HTTPException(status_code=404, detail=t("connectors.err_unsupported_catalog_connector"))
    if not payload.entity_ids:
        raise HTTPException(status_code=422, detail=t("error.sync_none_selected"))
    if len(payload.entity_ids) > _ITEM_SYNC_LIMIT:
        raise HTTPException(
            status_code=422,
            detail=t("error.sync_too_many", count=len(payload.entity_ids), limit=_ITEM_SYNC_LIMIT),
        )
    if connector_name == "shopify" and payload.action == "unpublish":
        raise HTTPException(status_code=422, detail=t("connectors.err_unpublish_shopify"))
    # Publishing and unpublishing change the store; the rest changes only Celerp's records.
    store_change = connector_name == "woocommerce" and payload.action in ("publish", "unpublish")
    async with _products_work(session, company_id, connector_name,
                              "item_publish" if store_change else "item_flags") as ex:
        from celerp.connectors.product_links import external_link_for_state
        from celerp_inventory.services import resolve_catalog_anchor_for_item, set_external_link_state
        from celerp.accounting_roles import catalog_refusal
        from celerp.importers.results import keyed_reason, row_refusal
        if connector_name == "shopify":
            from celerp.connectors.ownership import lock_connector_operation

            # The sync flag's event needs the Shopify fence in its transaction, ahead of
            # the company lock (emit_event).
            await lock_connector_operation(session, company_id, "shopify", require_owner=True)
        anchors: dict[str, object] = {}
        # Each refused item as a keyed refusal naming it, so it reads in each reader's language.
        errors: list = []
        for entity_id in dict.fromkeys(payload.entity_ids):
            try:
                anchor = await resolve_catalog_anchor_for_item(session, company_id, entity_id)
                anchors[anchor.entity_id] = anchor
            except ValueError as exc:
                errors.append(row_refusal(entity_id, keyed_reason(exc)))
        updated = 0
        needs_confirmation: list[dict] = []
        action = payload.action
        if connector_name == "shopify":
            desired = action in ("publish", "resume")
            for anchor_id, anchor in anchors.items():
                state = anchor.state or {}
                linked = external_link_for_state(state, "shopify")
                if desired and not linked:
                    errors.append(row_refusal(state.get("sku") or anchor_id,
                                              catalog_refusal("connectors.err_item_not_linked_shopify")))
                    continue
                updated += await _set_shopify_sync(session, company_id, anchor, desired, user.id)
            await session.commit()
        elif action in ("stop", "resume"):
            for anchor_id, anchor in anchors.items():
                link = external_link_for_state(anchor.state or {}, "woocommerce")
                if not link or link.get("sync_enabled") is (action == "resume"):
                    continue
                await set_external_link_state(session, company_id, anchor_id, "woocommerce",
                    sync_enabled=action == "resume", actor_id=user.id, source="connector_ui")
                updated += 1
            await session.commit()
        else:
            from celerp.connectors.woocommerce import LinkNeedsConfirmation, WooCommerceConnector
            # No transaction stays open across a store call.
            await session.commit()
            ctx = ex.ctx
            woo = WooCommerceConnector()
            for anchor_id, anchor in anchors.items():
                sku = (anchor.state or {}).get("sku") or anchor_id
                try:
                    if action == "unpublish":
                        await woo.set_product_status(ctx, anchor_id, "draft", actor_id=user.id)
                    else:
                        await woo.ensure_product_link(
                            ctx, anchor_id, actor_id=user.id,
                            confirm_remote=payload.confirm_link.get(anchor_id),
                        )
                    updated += 1
                except LinkNeedsConfirmation as ask:
                    needs_confirmation.append({"entity_id": anchor_id, "sku": sku, "remote_id": ask.remote_id,
                                               "remote_name": ask.remote_name, "message": str(ask)})
                except Exception as exc:
                    errors.append(row_refusal(sku, keyed_reason(exc)))
        return {"updated": updated, "action": action, "errors": errors,
                "needs_confirmation": needs_confirmation}


# ── Module entry point ────────────────────────────────────────────────────────

def setup_api_routes(app) -> None:
    """Called by the module loader to register connector routes."""
    app.include_router(router)
    app.include_router(open_router)
    app.include_router(local_router)
    app.include_router(media_router)
