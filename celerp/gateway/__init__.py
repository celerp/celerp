# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
# celerp.gateway is a protected BSL internal — 3P modules must not import it.
"""Core gateway lifecycle.

The relay tunnel is lazy for a free instance: it comes up only while it is needed (a
share link is live, or a Shopify store's data is held) and drops after a grace window with
nothing to serve. This module owns the single place the client is constructed
(`ensure_running`), the teardown (`shutdown`), and the one answer to whether a free
instance needs the tunnel (`needs_connection`), which every gate asks.

MIT default modules must not import this package; they reach the tunnel through the
`celerp.services.relay_share` seam instead.
"""
from __future__ import annotations

import asyncio
import logging

log = logging.getLogger(__name__)

# The run() task owned by ensure_running(), so shutdown() can cancel whichever caller
# (boot gate, auto-activate, or a share-create) brought the tunnel up.
_run_task: asyncio.Task | None = None


def ensure_running() -> None:
    """Bring the relay tunnel up if it is not already. Idempotent: a no-op when a
    client is already set. The single construction site for GatewayClient; the boot
    gate, auto-activate, the reaper's restart path, and the docs share seam all route
    here. A no-op without a configured gateway_token (self-hosted, never contacts the
    relay)."""
    global _run_task
    from celerp.config import settings
    from celerp.gateway import client as _client

    if not settings.gateway_token:
        return
    if settings.cloud_disconnected:
        # A sticky Cloud disconnect holds the tunnel down through every construction
        # path - boot gate, auto-activate, the reaper's restart, the docs share seam -
        # no matter how gateway_token got set. A GATEWAY_TOKEN env var populates
        # settings at construction, before load_cloud_config, so that loader's
        # disconnect suppression never sees the token; the guard has to live here at
        # the single construction site too. Reconnect clears the flag before it reaches
        # here, so a deliberate reconnect is unaffected.
        return
    if _client.get_client() is not None:
        return
    import uuid

    instance_id = settings.gateway_instance_id or str(uuid.uuid4())
    gw = _client.GatewayClient(
        gateway_token=settings.gateway_token,
        instance_id=instance_id,
        gateway_url=settings.gateway_url,
    )
    _client.set_client(gw)
    _run_task = asyncio.create_task(_run_after(_run_task, gw))
    log.info("Gateway client started (instance_id=%s)", instance_id)


async def _run_after(previous: asyncio.Task | None, gw) -> None:
    """Run ``gw`` once the client before it has ended. One that let go by itself may still
    be closing: its end clears the session the two share, and the relay admits one
    connection per installation."""
    if previous is not None and not previous.done():
        await asyncio.wait({previous})
    await gw.run()


async def shutdown(*, expected_client=None) -> bool:
    """Close exactly the current gateway generation, or refuse a stale request."""
    global _run_task
    from celerp.gateway import client as _client

    gw = _client.get_client()
    if expected_client is not None and gw is not expected_client:
        return False
    run_task = _run_task
    if gw is not None:
        await gw.close()
    if run_task is not None:
        run_task.cancel()
        try:
            await asyncio.wait_for(run_task, timeout=5.0)
        except (asyncio.CancelledError, asyncio.TimeoutError):
            pass
    if _run_task is run_task:
        _run_task = None
    if _client.get_client() is gw:
        _client.set_client(None)
    return True


async def has_active_share() -> bool:
    """True if any share link currently resolves (not revoked, not expired). One
    SELECT."""
    from sqlalchemy import select

    from celerp.db import SessionLocal
    from celerp.models.share import DocShareToken, active_filter

    async with SessionLocal() as session:
        row = (await session.execute(
            select(DocShareToken.id).where(active_filter()).limit(1)
        )).first()
    return row is not None


async def needs_connection() -> bool:
    """Whether an instance with no Connect address needs the tunnel: to serve a live share,
    or, while it holds a Shopify store's data, to receive Shopify's privacy requests, which
    reach it no other way. Drives the boot gate, the entitlement answer and the reaper."""
    from celerp.connectors.shopify_compliance import holds_store_data
    return await has_active_share() or await holds_store_data()
