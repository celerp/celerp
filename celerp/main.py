# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1

from contextlib import asynccontextmanager
import asyncio
import importlib
import logging
import math
import sys
import uuid

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from slowapi.errors import RateLimitExceeded
from sqlalchemy.exc import DBAPIError
from starlette.exceptions import HTTPException as StarletteHTTPException

from celerp import __version__, runtime as _runtime
_runtime.watch_supervisor_pipe()
from celerp.accounting_roles import KeyedRefusal, catalog_refusal
from celerp.error_body import error_response, money_refusal
from celerp.db import create_tables, engine, get_lifecycle_session_ctx, lifecycle_engine, mask_db_credentials, sqlstate
from celerp.modules.boundary import LOCK_TIMEOUT, CompanyBusy
from celerp.openapi_parameters import describe_parameters
from celerp.services.account_roles import PostingRoleError
from celerp.services.business_time import InvalidTimezoneError
from celerp.services.journal_accounts import UnbalancedJournalEntry
from celerp.services.money import holding
from celerp.config import settings, assert_secure_jwt, ensure_instance_id, load_cloud_config, load_backup_config
load_cloud_config()
load_backup_config()
importlib.import_module("celerp.gateway.state").load_commercial_context()
assert_secure_jwt()
# Read before ensure_instance_id() writes the id.
_FIRST_BOOT = not settings.gateway_instance_id
_BOOT_ID = uuid.uuid4().hex
ensure_instance_id()
from celerp.held_back import (
    NOT_CURRENT,
    SAVING_STEP,
    TITLE as HELD_BACK_TITLE,
    UNOWNED_STEP,
    UPDATE_STEP,
    Failure,
    HeldBack,
    module_start_step,
    unowned_error,
)
from celerp.middleware import DrainMiddleware, MaxBodySizeMiddleware, ModuleStartupMiddleware, OlderStockMiddleware, RecoveryMaintenanceMiddleware, SecurityHeadersMiddleware, SlidingTokenRefreshMiddleware, log_unhandled_exception, notify_refused
from ui.i18n import I18nMiddleware

from celerp.routers import auth, companies, company_backup, company_peers, ledger, localization, migrations, tax_compliance, tax_returns
from celerp.routers import health, notifications, system, events as events_router_mod
from celerp.routers import stars as stars_router_mod
from celerp.importers.sinks import register_sink
from celerp.services.migration_core_sink import SINK as CORE_SINK
from celerp.routers import search as search_router_mod
from celerp.routers import help as help_router_mod

import celerp.models  # noqa: F401 - ensures kernel models (UserCompany, ImportBatch, DocShareToken) are registered

# ---------------------------------------------------------------------------
# Suppress CancelledError tracebacks from uvicorn on graceful shutdown.
# When the graceful-shutdown timeout fires, uvicorn cancels in-flight SSE
# tasks. Starlette's listen_for_disconnect coroutine raises CancelledError
# which uvicorn logs as "Exception in ASGI application". This is harmless
# but noisy - filter it out.
# ---------------------------------------------------------------------------
class _SuppressShutdownCancelledError(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if record.exc_info and record.exc_info[0] is asyncio.CancelledError:
            return False
        return True

logging.getLogger("uvicorn.error").addFilter(_SuppressShutdownCancelledError())

# Suppress all API-process access logs (this port is internal; UI process is
# what users connect to). Also suppress httpx relay noise and port 8000 startup
# line so the visible startup message is only the UI's port 8080.
_orig_logger_handle = logging.Logger.handle

def _filtered_logger_handle(self, record):
    try:
        msg = record.getMessage()
        # Drop all uvicorn.access lines (internal API, not user-facing)
        if self.name == "uvicorn.access":
            return
        # Drop httpx logs for relay/billing calls (chatty 401s etc.)
        if self.name in ("httpx", "httpcore") or self.name.startswith("httpx.") or self.name.startswith("httpcore."):
            return
        # Drop "Uvicorn running on http://0.0.0.0:8000" startup line
        if self.name == "uvicorn.error" and "0.0.0.0:8000" in msg:
            return
    except Exception:
        pass
    _orig_logger_handle(self, record)

logging.Logger.handle = _filtered_logger_handle

# Module system. An unset MODULE_DIR means the bundled trees and an empty one means
# none; a MODULE_DIR whose first entry is the bundled default_modules/ tree is
# corrected so imports land in a writable drop-in, never among first-party modules
# (the dev/bare-run footgun).
import os as _os
from pathlib import Path as _Path
from celerp.modules.loader import with_writable_module_dir as _with_writable_module_dir
_os.environ["MODULE_DIR"] = _with_writable_module_dir(_os.environ.get("MODULE_DIR"))
_MODULE_DIR = _os.environ["MODULE_DIR"]


async def _try_auto_activate() -> None:
    """Check in with the relay at startup, or finish a pending activation."""
    _log = logging.getLogger(__name__)
    try:
        from celerp.config import settings as _s, ensure_instance_id
        if _s.cloud_disconnected:
            return
        iid = await asyncio.to_thread(ensure_instance_id)
        from celerp.gateway.state import (
            activate_payload, relay_http_url as _rhu, relay_post_with_retry)
        relay_base = _rhu()
        verifier = _s.activation_verifier or ""

        if not verifier:
            await relay_post_with_retry(
                f"{relay_base}/auth/checkin",
                activate_payload(iid, first_boot=_FIRST_BOOT, boot_id=_BOOT_ID))
            return
        r = await relay_post_with_retry(
            f"{relay_base}/auth/activate",
            activate_payload(
                iid, first_boot=_FIRST_BOOT, activation_verifier=verifier,
                boot_id=_BOOT_ID, include_handoff=True))

        if r is None or r.status_code != 200:
            return
        data = r.json()
        token = data.get("gateway_token", "")
        if not token:
            return
        public_url = data.get("public_url")
        from celerp.services.cloud_entitlement import apply_activation_state
        await apply_activation_state(
            token, iid, public_url=public_url,
            tos_version=data.get("tos_version"),
            backup_encryption_key=data.get("backup_encryption_key"),
            tier=data.get("tier"), status=data.get("status"),
            expected_verifier=verifier if verifier else None,
            acknowledged_copy_id=data.get("acknowledged_copy_id"))
        _log.info("Recovered cloud relay activation (instance_id=%s)", iid)
    except Exception as exc:
        logging.getLogger(__name__).debug(
            "Activation recovery/check-in failed (expected for self-hosted): %s", exc)


async def _try_sync_existing_entitlement() -> None:
    """Best-effort boot convergence for an already-persisted relay credential."""
    try:
        from celerp.services.cloud_entitlement import sync_existing_entitlement
        await sync_existing_entitlement(
            require_persisted_key=True, first_boot=_FIRST_BOOT, boot_id=_BOOT_ID)
    except Exception as exc:
        logging.getLogger(__name__).debug(
            "Cloud startup reconciliation failed (non-fatal): %s", exc)



async def _verify_runtime_dependencies() -> None:
    """Validate later startup seams without starting external/background work."""
    from celerp.gateway.bootstrap import associate_partner_deployment
    from celerp.gateway import ensure_running, needs_connection
    from celerp.services import backup_scheduler
    from celerp.ai import jobs
    from celerp.ai.usage import reconcile_usage_loop
    from celerp.ai.cleanup import run_cleanup_loop
    from celerp.services.session_tracker import run_jti_cleanup_loop
    from celerp.connectors.outbound_queue import (
        adopt_legacy_connector_configs,
        outbound_queue_loop,
    )
    from celerp.connectors.daily_scheduler import scheduler_loop_all
    from celerp.connectors.execution import rerun_sweeper_loop
    from celerp.services.peer_access import expiry_warning_loop
    from celerp.services.migration_xero_attachments import fetch_loop as xero_attachment_loop
    from celerp.services.reorder import reorder_alert_loop
    from celerp.compliance.scheduler import statutory_loop
    from celerp.services.update import update_loop

    # Keep imports live so packaging/signature regressions surface in verification.
    _ = (
        associate_partner_deployment,
        ensure_running,
        backup_scheduler.start,
        jobs.recover_on_start,
        reconcile_usage_loop,
        run_cleanup_loop,
        run_jti_cleanup_loop,
        outbound_queue_loop,
        scheduler_loop_all,
        rerun_sweeper_loop,
        reorder_alert_loop,
        statutory_loop,
        expiry_warning_loop,
        xero_attachment_loop,
        update_loop,
    )
    if settings.gateway_token and not settings.celerp_public_url:
        await needs_connection()
    # This is local DB maintenance only; it is covered by the pre-update dump.
    await adopt_legacy_connector_configs()


async def _hold_back(app: FastAPI, cause: HeldBack) -> bool:
    """Record why this start held the records back and tell every company, in the
    notification bell. Returns False (the records are not current)."""
    app.state.held_back = cause
    try:
        from celerp.db import LifecycleSessionLocal as _NoticeSession
        from celerp.notifications.service import notify_every_company
        async with _NoticeSession() as _sess:
            await notify_every_company(_sess, "system", HELD_BACK_TITLE, cause.notice()["message"],
                                       action_url=cause.action_url, i18n=cause.notice_keys())
            await _sess.commit()
    except Exception:
        logging.getLogger(__name__).exception("Could not post the held-back notice")
    return False


@holding
async def _bring_data_current(app: FastAPI, *, modules_ready: bool) -> bool:
    """Startup data steps, in order: projections are rebuilt when the handlers that
    wrote them computed state differently (the upgrade guard), then the loaded
    modules' on_modules_ready hooks and the one-time backfills change data, reading
    those projections. A step that ran on stale projections would change the wrong
    state, so the order is fixed here and nowhere else, and those steps run only once
    the projections are current.

    Returns whether the stored records are current, and records it as
    ``app.state.data_current``: while it is False, changes to records are refused
    (``DrainMiddleware``) and nothing that reads the projections to change data runs.
    ``app.state.held_back`` records why (``celerp.held_back``). Every step works from the
    records the books hold, with no amount coming in (money.holding): a figure an older
    release stored past today's ceiling is carried, never refused."""
    # Upgrade guard: after a develop build, or a change in projection semantics,
    # rebuild projections with this build's handlers (now that all handlers are
    # registered). Gated by markers so it runs once per change. A failure must not
    # block boot: the markers stay as they were and the next boot retries.
    app.state.data_current = False
    try:
        from celerp.db import LifecycleSessionLocal as _GuardSession
        from celerp.modules.loader import event_owners
        from celerp.services.dev_release_guard import run_upgrade_guard
        async with _GuardSession() as _guard_sess:
            guard = await run_upgrade_guard(_guard_sess)
            await _guard_sess.commit()
    except Exception as exc:
        logging.getLogger(__name__).exception("Projection upgrade failed; the next start retries")
        return await _hold_back(app, HeldBack((Failure(UPDATE_STEP, f"{type(exc).__name__}: {exc}"),)))
    if not guard["current"]:
        disabled, unowned = event_owners(set(guard.get("unknown_event_types") or ()))
        failures: tuple[Failure, ...] = ()
        if unowned:
            failures = (Failure(UNOWNED_STEP, unowned_error(unowned)),)
        elif not disabled:
            failures = (Failure(UPDATE_STEP, NOT_CURRENT),)
        return await _hold_back(app, HeldBack(failures, tuple(disabled)))

    if modules_ready:
        # Allow modules to backfill data for existing companies (e.g. seed
        # chart of accounts when accounting module is first enabled on an
        # instance that already has companies).
        from celerp.modules.loader import module_label
        from celerp.modules.slots import fire_lifecycle as _fire
        from celerp.db import LifecycleSessionLocal as _LifecycleSession
        # Each hook runs in its own savepoint (fire_lifecycle), so one that
        # fails rolls back only its own work and never takes the app down. Until
        # a start runs every hook the records are not current: changes stay
        # refused and the next start runs the hooks again. Seed hooks can replay
        # large ledgers, so they run on the unbounded lifecycle engine, not the
        # timeout-bounded request pool.
        async with _LifecycleSession() as _sess:
            try:
                failed = [Failure(module_start_step(module_label(module)), error)
                          for module, error in await _fire("on_modules_ready", session=_sess)]
                await _sess.commit()
            except Exception as exc:
                await _sess.rollback()
                logging.getLogger(__name__).exception("on_modules_ready hooks could not be saved")
                failed = [Failure(SAVING_STEP, f"{type(exc).__name__}: {exc}")]
        if failed:
            return await _hold_back(app, HeldBack(tuple(failed)))
        # Every module has started: the journals modules post are fixed from here on.
        from celerp.services.module_journals import freeze_operation_types
        freeze_operation_types()

    # One-time backfill: stamp the status→document pairing on items sold, memo'd,
    # or consigned in before that field shipped, so their inventory status links
    # to its document. Marker-gated (runs once); non-fatal like the guard above.
    try:
        from celerp.db import LifecycleSessionLocal as _BackfillSession
        from celerp.services.status_doc_backfill import run_status_doc_backfill
        async with _BackfillSession() as _bf_sess:
            await run_status_doc_backfill(_bf_sess)
            await _bf_sess.commit()
    except Exception:
        logging.getLogger(__name__).exception(
            "Status-doc backfill failed (non-fatal); pre-existing sold/memo items "
            "may show their status without a document link until a later boot"
        )

    # One-time backfill: post the missing COGS JE for invoices finalized before
    # COGS moved into the finalize JE and never fulfilled since. Marker-gated
    # (runs once; retries stragglers while any doc is locked or errored);
    # non-fatal like the backfill above.
    try:
        from celerp.db import LifecycleSessionLocal as _CogsSession
        from celerp.services.cogs_backfill import run_cogs_backfill
        async with _CogsSession() as _cogs_sess:
            await run_cogs_backfill(_cogs_sess)
            await _cogs_sess.commit()
    except Exception:
        logging.getLogger(__name__).exception(
            "COGS backfill failed (non-fatal); affected invoices keep their "
            "missing COGS until a later boot retries"
        )

    # Tell each company its saved taxes still hold a row an earlier seed wrote that is no
    # longer right; reads only, non-fatal like the backfills above.
    try:
        from celerp.db import LifecycleSessionLocal as _TaxSeedSession
        from celerp.services.tax_seed_notice import run_tax_seed_notice
        async with _TaxSeedSession() as _tax_sess:
            await run_tax_seed_notice(_tax_sess)
            await _tax_sess.commit()
    except Exception:
        logging.getLogger(__name__).exception(
            "Tax seed notice failed (non-fatal); companies are told at a later boot"
        )

    # Tell each company when this installation lacks country tax rates; non-fatal like the above.
    try:
        from celerp.db import LifecycleSessionLocal as _PackNoticeSession
        from celerp.localization.notice import sync_pack_notice
        async with _PackNoticeSession() as _pack_sess:
            await sync_pack_notice(_pack_sess)
            await _pack_sess.commit()
    except Exception:
        logging.getLogger(__name__).exception(
            "Country pack notice failed (non-fatal); companies are told at a later boot"
        )

    # Tell each company whose extra default locations an upgrade cleared; non-fatal like the above.
    try:
        from celerp.db import LifecycleSessionLocal as _LocationSession
        from celerp.services.location_default_notice import run_location_default_notice
        async with _LocationSession() as _loc_sess:
            await run_location_default_notice(_loc_sess)
            await _loc_sess.commit()
    except Exception:
        logging.getLogger(__name__).exception(
            "Default location notice failed (non-fatal); companies are told at a later boot"
        )

    app.state.data_current, app.state.held_back = True, None
    try:
        from celerp.db import LifecycleSessionLocal as _NoticeSession
        from celerp.notifications.service import clear_every_company
        async with _NoticeSession() as _sess:
            await clear_every_company(_sess, "system", HELD_BACK_TITLE)
            await _sess.commit()
    except Exception:
        logging.getLogger(__name__).exception("Could not clear the held-back notice")
    return True

_SHUTDOWN_GRACE_S = 10


async def _stop_background_tasks(tasks: list[asyncio.Task | None], finishing: list[asyncio.Task] = ()) -> None:
    """Cancel the background tasks boot started and wait for each to finish, so none
    is left with a connection open in a transaction (holding its table locks) after
    shutdown. ``finishing`` tasks stop their own work and are waited for with the rest,
    never cancelled. A task still running after _SHUTDOWN_GRACE_S ends the process there
    and then: shutdown never returns with work of this process still able to write."""
    tasks = [t for t in tasks if t is not None]
    for task in tasks:
        task.cancel()
    tasks += finishing
    if not tasks:
        return
    _done, pending = await asyncio.wait(tasks, timeout=_SHUTDOWN_GRACE_S)
    if pending:
        log.critical("%d background task(s) did not stop within %ss of shutdown: %s; stopping now",
                     len(pending), _SHUTDOWN_GRACE_S, ", ".join(t.get_name() for t in pending))
        _os._exit(1)


def _refuse_start(exc: BaseException) -> None:
    """Exit with the reason this copy cannot open the database."""
    from celerp.migrations.compatibility import IncompatibleDatabase
    if isinstance(exc, IncompatibleDatabase):
        print(f"\n{exc}\n", file=sys.stderr)
        sys.exit(1)
    masked_url = mask_db_credentials(settings.database_url)
    print(
        f"\nFATAL: Cannot connect to database at {masked_url}\n"
        f"  → {type(exc).__name__}: {exc}\n\n"
        "Fix: check DATABASE_URL in .env and make sure Postgres is running.\n"
        "  Ubuntu: sudo systemctl start postgresql\n"
        "  macOS:  brew services start postgresql@15\n",
        file=sys.stderr,
    )
    sys.exit(1)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # The version fence is held from before the first change (recovery included)
    # until the process stops, so no other Celerp version writes alongside this one.
    from celerp.db_url import sync_url
    from celerp.migrations.compatibility import Fence
    try:
        held = await asyncio.to_thread(
            Fence.join, sync_url(lifecycle_engine.url.render_as_string(hide_password=False)))
    except Exception as exc:
        _refuse_start(exc)
    # Every request and background transaction goes through these two engines.
    held.guard(engine, lifecycle_engine)
    try:
        async with _serve(_app, held):
            yield
    finally:
        await asyncio.to_thread(held.release)


def module_loops() -> list[asyncio.Task]:
    """Start every module's own background loop (the background_loop slot). Their work is
    nobody's by hand, so each runs unattended (its events read "Automatically")."""
    from celerp.events.engine import unattended
    from celerp.modules.slots import get as _get_slot, resolve_handler as _resolve
    return [asyncio.create_task(unattended(_resolve(c["handler"]))) for c in _get_slot("background_loop")]


@asynccontextmanager
async def _serve(_app: FastAPI, held):
    update_verify = _os.environ.get(_runtime.UPDATE_VERIFY_ENV) == "1"
    (settings.data_dir / "static" / "attachments").mkdir(parents=True, exist_ok=True)

    # A System Recovery that stopped part way is finished (or undone from its safety
    # archive) before anything initializes or reads the installation: the database it
    # left may be one the current schema cannot be created on. While it stays
    # unfinished nothing else starts and only the health probes answer.
    from celerp.services.backup_import import finish_incomplete_recovery, recovery_incomplete
    await finish_incomplete_recovery()
    if recovery_incomplete():
        yield
        return

    # This copy is admitted, and recorded as having opened the database, in a
    # transaction of its own before its first change, so even a start that fails or
    # stops early below leaves an older copy refusing the database.
    try:
        await asyncio.to_thread(held.admit)
        await create_tables(lifecycle_engine)
    except Exception as exc:
        _refuse_start(exc)

    # Load modules (none when no module tree exists)
    _loaded_modules = []
    _enabled: set[str] = set()
    if _MODULE_DIR:
        from celerp.modules.importer import recover_candidates
        from celerp.modules.loader import load_all, register_api_routes
        # A module swap a stop interrupted is put back before any module is read.
        recover_candidates()
        from celerp.config import read_config as _read_config
        if not update_verify:
            # Registration's starter records are kept by the starter modules, which are
            # enabled here before the module list is read (once per install). A failure
            # must not block boot; the next start retries.
            try:
                from celerp.db import LifecycleSessionLocal as _StarterSession
                from celerp.services.starter_modules import enable_starter_modules
                async with _StarterSession() as _starter_sess:
                    await enable_starter_modules(_starter_sess)
            except Exception:
                logging.getLogger(__name__).exception("Enabling the starter modules failed (non-fatal)")
            # The list then takes in any module a company chose that it lacks.
            try:
                from celerp.modules.registry import reconcile_load_set
                async with _StarterSession() as _load_set_sess:
                    await reconcile_load_set(_load_set_sess)
            except Exception:
                logging.getLogger(__name__).exception("Reconciling the module list failed (non-fatal)")
            # Fetch the free verdict of every installed celerp- module that has
            # none, in the background while online, so it loads later without
            # the relay.
            import threading
            from celerp.modules.loader import fetch_missing_free_verdicts
            threading.Thread(target=fetch_missing_free_verdicts, args=(_MODULE_DIR,),
                             name="free-verdicts", daemon=True).start()
        _enabled_env = _os.environ.get("ENABLED_MODULES", "")
        if _enabled_env:
            _enabled = set(_enabled_env.split(","))
        else:
            # Fall back to the module list saved in config.toml.
            _cfg = _read_config()
            _enabled = set(_cfg.get("modules", {}).get("enabled") or [])
        if _enabled:
            # Admit every enabled module before any of its code runs, apply the
            # admitted modules' runtime migrations under the shared migration
            # advisory lock, then load the survivors. A refused module, or a
            # third-party module whose migration fails, runs nothing further and
            # shows its reason as a load error; a first-party failure re-raises.
            # The migration phase is a no-op on non-Postgres.
            from celerp.modules.loader import admit_modules
            from celerp.modules.migrations_runner import run_migration_phase
            _admission = await run_migration_phase(
                engine, admit_modules(_MODULE_DIR, _enabled))
            _loaded_modules = load_all(_MODULE_DIR, _enabled, admission=_admission)
            register_api_routes(_app, _loaded_modules)
            # Module models register on Base.metadata at import time (a module
            # that is not running has its tables taken off again). Run
            # create_all again so module tables are created (idempotent).
            await create_tables(lifecycle_engine)
        # The UI process offers only the modules recorded here as running; with none
        # enabled the record says so.
        from celerp.modules.outcome import publish as _publish_outcome
        async with lifecycle_engine.begin() as conn:
            await conn.run_sync(_publish_outcome)
        if _loaded_modules:
            # A module that fails in the UI process stops here before any
            # module route answers.
            from celerp.modules.outcome import await_ui_report
            await_ui_report()
    if update_verify:
        await _verify_runtime_dependencies()
        yield
        return

    # The running compliance modules' fixture outputs are checked at every start, and the
    # modules an approved baseline names are read for the installer.
    from celerp.compliance import gate as _gate, records as _records
    _gate.STARTUP = _gate.startup_check()
    async with get_lifecycle_session_ctx() as _session:
        await _records.refresh_pins(_session)

    data_current = await _bring_data_current(_app, modules_ready=bool(_enabled))

    if _enabled:
        # A bundled default whose content no longer matches the first-party
        # lock is demoted to untrusted. Surface that in the notification bell
        # (deduped, company-wide) so it is visible from any page rather than
        # only on /modules. Best-effort - a notify failure must never block boot.
        try:
            from celerp.modules.loader import demoted_first_party
            _demoted = demoted_first_party(_enabled)
            if _demoted:
                from celerp.db import LifecycleSessionLocal as _DemotionSession
                from celerp.modules.demotion import notify_demoted_modules
                async with _DemotionSession() as _dsess:
                    await notify_demoted_modules(_dsess, _demoted)
                    await _dsess.commit()
        except Exception:
            logging.getLogger(__name__).debug(
                "Demoted-module notification skipped (non-fatal)", exc_info=True)

        # A module table its manifest does not place in or out of a company backup
        # blocks the backups of companies holding its rows; say so in the bell.
        try:
            from celerp.db import LifecycleSessionLocal as _UndeclaredSession
            from celerp.services.company_backup import notify_undeclared_module_tables
            async with _UndeclaredSession() as _usess:
                await notify_undeclared_module_tables(_usess)
                await _usess.commit()
        except Exception:
            logging.getLogger(__name__).warning(
                "Company backup declaration check skipped (non-fatal)", exc_info=True)

    # Expired backup uploads and downloads a stopped process left behind are removed, and
    # so are the attachment files of a company restore that stopped before it committed,
    # so stored files and restored companies agree after a crash. Each is non-fatal and
    # independent of the other: a later boot or the next restore retries.
    try:
        from celerp.services.company_backup_files import sweep_transient_files
        await asyncio.to_thread(sweep_transient_files)
    except Exception:
        logging.getLogger(__name__).exception("Removing leftover backup files failed (non-fatal)")
    try:
        from celerp.services.company_backup import reconcile_landings
        await reconcile_landings()
    except Exception:
        logging.getLogger(__name__).exception("Cleaning up after unfinished company restores failed (non-fatal)")
    # A Shopify customer's erasure left unfinished (Contacts was off, or the process stopped)
    # is finished. Non-fatal: the next start retries.
    try:
        from celerp.connectors.shopify_compliance import reapply_erasures
        await reapply_erasures()
    except Exception:
        logging.getLogger(__name__).exception("Finishing Shopify customer erasures failed (non-fatal)")

    # In the background, and again every few minutes: a System Recovery restore Celerp
    # Connect has not confirmed is reported, and a company reset that stopped after Cloud
    # began closing the company's online payments is settled (a deleted company's
    # payments close for good, a kept one's reopen). Until then they stay closed.
    from celerp.services.payments import reconcile_payments_loop
    # A connection a restore could not end, because the service or Celerp Connect did not
    # answer, is ended the same way.
    from celerp.services.backup_import import disconnect_outstanding_loop
    background = [asyncio.create_task(reconcile_payments_loop()),
                  asyncio.create_task(disconnect_outstanding_loop())]

    # A partner-packaged install with an unconsumed deployment credential
    # associates with its partner through the explicit relay seam before the
    # gateway starts. No-op for a direct install or one already associated.
    from celerp.gateway.bootstrap import associate_partner_deployment
    await associate_partner_deployment()

    # Bring up the relay tunnel per the lazy free-tier lifecycle (3.1). A token-holder
    # is past first activation and never re-enters it. Paid instances (public_url set)
    # keep the tunnel always-on; a free instance opens it at boot only when it needs it
    # (needs_connection), and otherwise stays down until a share is created.
    if settings.gateway_token:
        from celerp.gateway import ensure_running, needs_connection
        if settings.celerp_public_url or await needs_connection():
            ensure_running()
        # Authenticated activation is the canonical durable reconciliation path.
        # It is bounded, idempotent for established credentials, and runs in the
        # background so tunnel startup is never delayed.
        background.append(asyncio.create_task(_try_sync_existing_entitlement()))
    else:
        # Auto-activate: probe relay for an existing subscription (silent, no-op on failure)
        background.append(asyncio.create_task(_try_auto_activate()))

    # Start backup scheduler - paid tiers only (public_url is the paid signal;
    # a free instance is not entitled to backups at all).
    if settings.celerp_public_url and settings.backup_encryption_key and settings.backup_enabled:
        from celerp.services import backup_scheduler
        backup_scheduler.start()
        log.debug("Backup scheduler started")

    # AI jobs left by the last process resume first; only then does the usage
    # reconcile loop start, so it never asks about a step a job is about to send.
    try:
        from celerp.ai import jobs
        resumed = await jobs.recover_on_start()
        if resumed:
            logging.getLogger(__name__).info("Resumed %d AI job(s) left by the last process", resumed)
    except Exception:
        logging.getLogger(__name__).exception("AI job recovery failed (non-fatal)")
    from celerp.ai.usage import reconcile_usage_loop
    from celerp.db import SessionLocal as _UsageSession
    background.append(asyncio.create_task(reconcile_usage_loop(_UsageSession)))

    # Company migrations: finish interrupted starts, delete expired scans, mark runs whose
    # runner died with the last process as interrupted, and delete sources past retention.
    try:
        from celerp.db import LifecycleSessionLocal as _MigrationSweepSession
        from celerp.services import migrations as migration_service
        async with _MigrationSweepSession() as _migration_session:
            await migration_service.housekeeping(_migration_session)
    except Exception:
        logging.getLogger(__name__).exception("Migration housekeeping failed (non-fatal)")

    # Start AI file cleanup background task
    from celerp.ai.cleanup import run_cleanup_loop
    background.append(asyncio.create_task(run_cleanup_loop()))

    # Start JTI cleanup background task (runs hourly, advisory lock prevents duplicates)
    from celerp.services.session_tracker import run_jti_cleanup_loop
    background.append(asyncio.create_task(run_jti_cleanup_loop()))

    # Adopt legacy connector rows only when ownership is
    # unambiguous, then start near-real-time outbound stock delivery.
    from celerp.connectors.outbound_queue import (
        adopt_legacy_connector_configs,
        outbound_queue_loop,
    )
    await adopt_legacy_connector_configs()
    from celerp.connectors.daily_scheduler import scheduler_loop_all
    from celerp.connectors.execution import rerun_sweeper_loop
    from celerp.services.reorder import reorder_alert_loop
    from celerp.compliance.scheduler import statutory_loop
    # Outbound stock delivery, the daily connector reconciliation and the reorder
    # alerts all read the projections to change data or tell other systems, so
    # none starts while they are not current; the next start that brings them
    # current starts them.
    if data_current:
        background += [
            # Near-real-time outbound stock delivery.
            asyncio.create_task(outbound_queue_loop()),
            # Connector reconciliation: a daily incremental sync per connector,
            # backstopping any realtime webhooks missed while offline.
            asyncio.create_task(scheduler_loop_all()),
            # Reruns a busy webhook or schedule recorded that no live sync holds.
            asyncio.create_task(rerun_sweeper_loop()),
            # Reorder low-stock alerts: a daily per-company scan that notifies once
            # per dip when items reach their reorder point (no-op for companies with
            # alerts disabled or no reorder points set).
            asyncio.create_task(reorder_alert_loop()),
            # Statutory operations: sends each governed issue to the tax authority,
            # queries an unanswered one and records the answer on its document.
            asyncio.create_task(statutory_loop()),
        ]
        # Modules' own background loops (the background_loop slot), on the same rule.
        background += module_loops()

    # Company key expiry: an hourly check that keeps one notice standing while a key
    # this company issued to a client company expires within a week.
    from celerp.services.peer_access import expiry_warning_loop
    background.append(asyncio.create_task(expiry_warning_loop()))

    # Xero attachments: once a minute, takes each fetch the owner started from a Xero
    # migration as far as it can go (sign-in, then reading and attaching files).
    from celerp.services.migration_xero_attachments import fetch_loop as xero_attachment_loop
    background.append(asyncio.create_task(xero_attachment_loop()))

    # Update checks: reports the last update attempt once, then checks hourly and,
    # when automatic updates are on, installs overnight in the owner's time zone.
    from celerp.services.update import update_loop
    background.append(asyncio.create_task(update_loop(restart=system._send_sigterm)))

    yield

    # Terminate all active SSE connections so Uvicorn doesn't hang on shutdown
    from celerp.notifications.sse import shutdown_all as _sse_shutdown
    _sse_shutdown()

    # Stop background tasks, the backup scheduler and migration runs included, and wait for
    # them. AI jobs stop by their own rule in the same wait: their tasks are cancelled, a
    # lease renewal already sent is left to finish.
    from celerp.ai import jobs as _ai_jobs
    from celerp.services import backup_scheduler
    from celerp.services import migrations as _migration_runs
    background.append(backup_scheduler.stop())
    await _stop_background_tasks(background + _migration_runs.running_tasks(),
                                 finishing=[asyncio.create_task(_ai_jobs.shutdown(), name="ai-jobs-shutdown")])

    # Close the tunnel and its run task, whoever started it (boot gate, auto-activate,
    # or a runtime share-create) - the gateway package owns that lifecycle now.
    from celerp.gateway import shutdown as _gateway_shutdown
    await _gateway_shutdown()

    # Close every pooled connection last, once nothing is left to use one.
    import celerp.db
    await celerp.db.engine.dispose()
    await celerp.db.lifecycle_engine.dispose()


logging.basicConfig(level=settings.log_level.upper())
log = logging.getLogger(__name__)

_OPENAPI_TAGS = [
    {"name": "auth", "description": "Authenticate users and manage sessions and access tokens."},
    {"name": "companies", "description": "Manage companies, members, and roles."},
    {"name": "items", "description": "Manage inventory items, stock levels, and valuation."},
    {"name": "docs", "description": "Create and manage invoices, purchase orders, quotations, and credit notes."},
    {"name": "lists", "description": "Create and manage shipping documents and packing lists."},
    {"name": "accounting", "description": "Manage the chart of accounts and journal entries."},
    {"name": "ledger", "description": "Work with the event-sourced ledger and its projections."},
    {"name": "reports", "description": "Generate financial statements and aging reports."},
    {"name": "manufacturing", "description": "Manage bills of materials and production orders."},
    {"name": "labels", "description": "Manage label templates, barcodes, and printing."},
    {"name": "crm", "description": "Manage contacts, pipeline, and activity."},
    {"name": "subscriptions", "description": "Manage recurring billing templates and generate each document when it is due."},
    {"name": "connectors", "description": "Configure and operate external integrations."},
    {"name": "payments", "description": "Manage payment collection."},
    {"name": "backup", "description": "Export and import Celerp data."},
    {"name": "notifications", "description": "Read and manage in-app notifications."},
    {"name": "events", "description": "Consume server-sent events for live updates."},
    {"name": "system", "description": "Inspect health, status, and instance metadata."},
]

_OPENAPI_SUMMARY = (
    "Self-hosted ERP API for inventory, accounting, CRM, documents, manufacturing, "
    "reporting, and automation."
)

_OPENAPI_DESCRIPTION = (
    "The Celerp REST API provides programmatic access to the business operations "
    "used to integrate and automate a self-hosted Celerp ERP instance, including "
    "inventory, accounting, CRM, invoices and purchasing documents, manufacturing, "
    "reporting, and related workflows. Requests use Celerp authentication and "
    "role-based permissions. API documentation: https://celerp.com/docs/api"
)


def _openapi_settings() -> dict:
    """FastAPI OpenAPI kwargs for the current settings. Production keeps the schema
    unserved (openapi_url=None); the press-kit capture harness turns
    expose_openapi_schema on to publish it for the API reference shot, and that
    non-default state is logged so it is never silent. Isolated so the exposure
    boundary is unit-testable without reconstructing the whole app."""
    expose = settings.expose_openapi_schema
    if expose:
        log.warning("expose_openapi_schema is on: serving the public OpenAPI schema at /openapi.json")
    return {
        "summary": _OPENAPI_SUMMARY,
        "description": _OPENAPI_DESCRIPTION,
        "version": __version__,
        "contact": {
            "name": "Celerp",
            "url": "https://celerp.com/about",
            "email": "hello@celerp.com",
        },
        "openapi_tags": _OPENAPI_TAGS,
        "openapi_url": "/openapi.json" if expose else None,
    }


app = FastAPI(title="Celerp REST API", docs_url=None, redoc_url=None, lifespan=lifespan, **_openapi_settings())

# Serve and export the same documented schema, even when routes register later.
_raw_openapi = app.openapi


def _documented_openapi():
    return describe_parameters(_raw_openapi())


app.openapi = _documented_openapi

# Innermost, so a request it runs again passes every check below once more.
app.add_middleware(OlderStockMiddleware)
app.add_middleware(DrainMiddleware)
app.add_middleware(RecoveryMaintenanceMiddleware)
app.add_middleware(ModuleStartupMiddleware)
app.add_middleware(SecurityHeadersMiddleware)
app.add_middleware(SlidingTokenRefreshMiddleware)
app.add_middleware(MaxBodySizeMiddleware)
# Outermost, so every message the API returns, the other middleware's included,
# reads in the language the request asks for.
app.add_middleware(I18nMiddleware)

if settings.celerp_public_url:
    from fastapi.middleware.cors import CORSMiddleware
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[settings.celerp_public_url],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )


@app.exception_handler(404)
async def not_found_handler(request: Request, exc):
    # A route that raised its own 404 keeps its message; an unknown address gets the generic one.
    detail = getattr(exc, "detail", None)
    if not detail or detail == "Not Found":
        detail = catalog_refusal("error.api_not_found")
    return error_response(request, 404, detail, headers=getattr(exc, "headers", None))


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request: Request, exc: StarletteHTTPException):
    return error_response(request, exc.status_code, exc.detail, headers=exc.headers)


@app.exception_handler(DBAPIError)
async def lock_timeout_handler(request: Request, exc: DBAPIError):
    """A lock wait that gave up at the request lock timeout, in any route: other work for
    the company held the rows longer, and the transaction rolled back, so it is refused as
    busy, to try again. Any other database error stays a server error."""
    if sqlstate(exc) == LOCK_TIMEOUT:
        return await http_exception_handler(request, CompanyBusy())
    log_unhandled_exception(request, exc)
    return error_response(request, 500, catalog_refusal("error.server_error"))


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    log_unhandled_exception(request, exc)
    return error_response(request, 500, catalog_refusal("error.server_error"))


def _finite_or_text(value: float) -> float | str:
    return value if math.isfinite(value) else str(value)


@app.exception_handler(RequestValidationError)
async def request_validation_handler(request: Request, exc: RequestValidationError):
    # A figure past what the books store reads as money's own refusal, as at every other money
    # door; any other field error is the field list (error_body.keyed), a rejected NaN or
    # Infinity echoed back as text, since JSON cannot carry it as a number.
    if (money := money_refusal(exc.errors())) is not None:
        return error_response(request, 422, money.detail)
    return error_response(request, 422, jsonable_encoder(exc.errors(), custom_encoder={float: _finite_or_text}))


@app.exception_handler(RateLimitExceeded)
async def rate_limit_handler(request: Request, _exc: RateLimitExceeded):
    return error_response(request, 429, catalog_refusal("error.rate_limited"))


@app.exception_handler(KeyedRefusal)
async def keyed_refusal_handler(request: Request, exc: KeyedRefusal):
    # A keyed refusal no route answered itself (a physical code another item holds, a rebuild
    # with events no handler knows, books that cannot be read safely) refuses the request as
    # a conflict with its own message, never a server error. The route's session closes
    # without committing, so the request stores nothing. Refusals answered otherwise keep
    # their own handlers below.
    return error_response(request, 409, exc.detail)


@app.exception_handler(InvalidTimezoneError)
async def invalid_timezone_handler(request: Request, exc: InvalidTimezoneError):
    # Any request that needs the business day (numbering a document, previewing a counter)
    # is refused before it stores anything, without a try in every route. The message names
    # the page that sets the time zone, and the code lets a page link there.
    return error_response(request, 422, catalog_refusal("error.company_timezone_unknown"), code="company_timezone")


@app.exception_handler(PostingRoleError)
async def posting_refused_handler(request: Request, exc: PostingRoleError):
    # Those who manage accounting are notified of the roles refused (notify_refused);
    # the refusal is returned whether or not that succeeds.
    company_id = getattr(request.state, "company_id", None)
    if company_id is not None:
        try:
            await notify_refused(company_id, [p["params"]["role"] for p in exc.detail["params"]["problems"]])
        except Exception:
            logging.getLogger(__name__).exception("Could not notify a refused posting")
    return error_response(request, exc.status_code, exc.detail, headers=exc.headers)


@app.exception_handler(UnbalancedJournalEntry)
async def unbalanced_je_handler(request: Request, exc: UnbalancedJournalEntry):
    # An automatic journal entry that would not balance is refused, and the write that
    # produced it rolls back with it; the message names the document and the amounts, and
    # ``fix`` what the reader can choose to let it post (FundChoiceNeeded).
    return error_response(request, exc.status_code, exc.detail, **({"fix": exc.fix} if exc.fix else {}))


# Kernel routes — always present regardless of module configuration
app.include_router(health.router, tags=["system"])
app.include_router(health.settings_router, tags=["settings"])
app.include_router(auth.router, prefix="/auth", tags=["auth"])
app.include_router(ledger.router, prefix="/ledger", tags=["ledger"])
app.include_router(companies.router, prefix="/companies", tags=["companies"])
app.include_router(system.router, prefix="/system", tags=["system"])
app.include_router(stars_router_mod.router, prefix="/stars", tags=["stars"])
app.include_router(notifications.router)
app.include_router(events_router_mod.router)
app.include_router(search_router_mod.router, tags=["search"])
app.include_router(help_router_mod.router, tags=["help"])
app.include_router(migrations.router)
app.include_router(company_backup.router)
app.include_router(company_peers.router)
app.include_router(localization.router)
app.include_router(tax_returns.router)
app.include_router(tax_compliance.router)
register_sink(CORE_SINK)

# Backup router — always registered; individual endpoints gate on cloud connection.
# celerp_backup lives in default_modules/celerp-backup/ which is not on sys.path
# until the module loader runs during lifespan. We add it explicitly here so the
# router is registered at app-construction time (not lifespan), which is required
# for FastAPI to include the routes in its route table before any request arrives.
_backup_pkg = _Path(__file__).parent.parent / "default_modules" / "celerp-backup"
if _backup_pkg.exists() and str(_backup_pkg) not in sys.path:
    sys.path.insert(0, str(_backup_pkg))
from celerp_backup.setup import setup_api_routes as _setup_backup  # noqa: E402
_setup_backup(app)

# AI and Connectors are proprietary cloud-gated core (not pluggable modules): wire them directly at
# app-construction time and register their slots, the same way backup is wired. They are not loaded via
# the module loader, so they cannot be replaced by a user-supplied module of the same name.
_ai_pkg = _Path(__file__).parent.parent / "default_modules" / "celerp-ai"
if _ai_pkg.exists() and str(_ai_pkg) not in sys.path:
    sys.path.insert(0, str(_ai_pkg))
from celerp_ai.setup import setup_api_routes as _setup_ai  # noqa: E402
_setup_ai(app)

_connectors_pkg = _Path(__file__).parent.parent / "default_modules" / "celerp-connectors"
if _connectors_pkg.exists() and str(_connectors_pkg) not in sys.path:
    sys.path.insert(0, str(_connectors_pkg))
from celerp_connectors.routes import setup_api_routes as _setup_connectors  # noqa: E402
_setup_connectors(app)
from celerp.modules.loader import register_core_folded_slots  # noqa: E402
register_core_folded_slots(_Path(__file__).parent.parent / "default_modules")

# Debug router — only active when CELERP_DEBUG=1 (never in production by default)
if _os.environ.get("CELERP_DEBUG") == "1":
    from celerp.routers import debug as _debug
    _debug.install_pool_listeners()
    app.add_middleware(_debug.DebugMiddleware)
    app.include_router(_debug.router)

from celerp.routers import attachments as _attachments  # noqa: E402
app.include_router(_attachments.router)
