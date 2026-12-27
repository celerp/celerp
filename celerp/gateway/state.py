# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Runtime state and HTTP helpers for Celerp Connect."""
from __future__ import annotations

import copy
import logging

log = logging.getLogger(__name__)

_session_token: str = ""
_subscription_tier: str = ""
_subscription_status: str = ""
_feature_flags: dict = {}
_commercial_context: dict = {}
_instance_id: str = ""
# The tunnel limits the relay advertised on this connection's hello_ack; empty when it
# advertised none.
_tunnel_limits: dict = {}

# The client understands commercial-context envelopes up to this schema_version.
# A higher one is rejected (last-known-good preserved) rather than partial-parsed,
# so partner identity is never misrepresented from an unknown shape.
_SUPPORTED_SCHEMA_VERSION = 1
_VALID_COMMERCIAL_MODES = ("celerp_direct", "partner_managed")

# Billing tiers above free, in offer order. Unknown entitlement is represented
# separately and must never be rendered as an authoritative Free account.
PAID_TIERS = ("cloud", "ai", "team")
# The tiers whose AI questions take several files. The AI service enforces the
# per-tier file limit (Free and Connect: one file); this mirrors it for what the
# app tells the user and must change with it.
MULTI_FILE_TIERS = ("ai", "team")


def get_instance_id() -> str:
    """Return the current connected instance id, if any."""
    return _instance_id


def set_instance_id(iid: str) -> None:
    """Update the current connected instance id."""
    global _instance_id, _commercial_context
    if _instance_id and iid != _instance_id:
        _commercial_context = {}
    _instance_id = iid


def set_tunnel_limits(limits) -> None:
    """Keep the limits a hello_ack advertised: positive whole numbers only, anything
    else is dropped."""
    global _tunnel_limits
    _tunnel_limits = {k: v for k, v in (limits or {}).items()
                      if isinstance(k, str) and type(v) is int and v > 0} if isinstance(limits, dict) else {}


def get_tunnel_limits() -> dict:
    """The limits the relay advertised on the current connection, or {}."""
    return dict(_tunnel_limits)


def get_session_token() -> str:
    """Return the current Connect session value, if any."""
    return _session_token


def set_session_token(token: str) -> None:
    """Update the current Connect session value."""
    global _session_token
    _session_token = token


def set_subscription_state(tier: str, status: str) -> None:
    """Update local subscription state from gateway WS push."""
    global _subscription_tier, _subscription_status
    _subscription_tier = tier
    _subscription_status = status


def get_subscription_state() -> tuple[str, str]:
    """Return (tier, status) of the current subscription."""
    return _subscription_tier, _subscription_status


def set_feature_flags(flags: dict) -> None:
    """Store feature flags received from gateway. Called by GatewayClient."""
    global _feature_flags
    _feature_flags = dict(flags)


def get_feature_flags() -> dict:
    """Return a copy of the current feature flags."""
    return dict(_feature_flags)


def _valid_int(value) -> bool:
    """A real JSON integer, not a bool (True/False are int subclasses and must
    never pass as a version or schema_version)."""
    return isinstance(value, int) and not isinstance(value, bool)


# A support_url is a relay-controlled string that reaches an href. urlparse
# silently strips leading/embedded whitespace and control characters and admits
# userinfo, so a boolean "looks like a URL" check is not enough: an attacker who
# controls the partner record could smuggle a javascript:/data: payload or a
# credentials-bearing host past a naive check. The validator below rejects any
# non-canonical value outright rather than trying to sanitise it.
MAX_SUPPORT_URL_LEN = 2048

# A support_email is likewise relay-controlled and reaches a mailto: href. The
# cap is generous but bounds a header-injection payload; the validator below
# rejects anything but a single clean addr-spec.
MAX_SUPPORT_EMAIL_LEN = 254

# The maximum retail_amount an offer may carry, in minor units. A value at or
# above this (or zero, negative, or a bool) is treated as malformed and drops
# the offer. Cloud is the source of truth for the bound; the app enforces the
# same 0 < amount < ceiling range on the values it consumes.
_MAX_RETAIL_AMOUNT = 10 ** 12


def safe_support_url(value) -> str:
    """Return a partner support URL only if it is a canonical, safe https URL;
    otherwise the empty string.

    Rejects: non-strings, anything longer than MAX_SUPPORT_URL_LEN, any value
    urlparse would silently alter (leading/embedded whitespace or C0 control
    characters), embedded userinfo (user:pass@host), any scheme other than
    https, and an empty host. A clean value is returned unchanged.

    The one public support-URL validator: every surface that lets a
    relay-controlled URL reach an href (ingress normalisation, the health
    identity, the settings claim preview) routes through this, so there is one
    source of truth for what counts as a safe support URL.
    """
    from urllib.parse import urlparse

    if not isinstance(value, str):
        return ""
    if len(value) > MAX_SUPPORT_URL_LEN:
        return ""
    # urlparse strips these silently, so a downstream re-parse would disagree
    # with the value we validated. Reject rather than canonicalise.
    if value != value.strip():
        return ""
    if any(ch.isspace() or ord(ch) < 0x20 for ch in value):
        return ""
    try:
        parsed = urlparse(value)
    except ValueError:
        return ""
    if parsed.scheme != "https":
        return ""
    if not parsed.hostname:
        return ""
    if parsed.username or parsed.password:
        return ""
    return value


def safe_support_email(value) -> str:
    """Return a partner support email only if it is a single clean addr-spec;
    otherwise the empty string.

    The one public support-email validator, mirroring safe_support_url: every
    surface that lets a relay-controlled email reach a mailto: href routes
    through this. Rejects non-strings, anything longer than
    MAX_SUPPORT_EMAIL_LEN, any whitespace or C0 control character (which blocks
    header-injection payloads carrying CR/LF), and anything without exactly one
    '@' separating a non-empty local part from a non-empty host containing a
    dot. A clean value is returned unchanged.
    """
    if not isinstance(value, str):
        return ""
    if not value or len(value) > MAX_SUPPORT_EMAIL_LEN:
        return ""
    if any(ch.isspace() or ord(ch) < 0x20 for ch in value):
        return ""
    local, sep, host = value.partition("@")
    if not sep or "@" in host:
        return ""
    if not local or not host or "." not in host:
        return ""
    return value


def _validated_offer(offer):
    """Return the offer dict when every field it carries is well-formed, else
    None. Degrades honestly: a malformed offer is dropped whole rather than
    partially trusted, so no fabricated price or currency can reach a surface.
    """
    if not isinstance(offer, dict):
        return None
    amount = offer.get("retail_amount")
    if amount is not None:
        if isinstance(amount, bool) or not isinstance(amount, int):
            return None
        # Cloud is the source of truth for the bound: a retail amount must be
        # strictly positive and below the ceiling. Zero is not a valid price, so
        # the lower bound rejects it rather than admitting a free offer.
        if amount <= 0 or amount >= _MAX_RETAIL_AMOUNT:
            return None
        # A priced offer must carry the minor-unit exponent and billing interval
        # the price renderer needs: the amount is meaningless without the
        # exponent (amount / 10 ** exponent) and the interval decides the /mo or
        # /yr suffix. A missing or malformed either drops the offer whole.
        exponent = offer.get("currency_exponent")
        if not _valid_int(exponent) or not (0 <= exponent <= 4):
            return None
        if offer.get("billing_interval") not in ("month", "year"):
            return None
    currency = offer.get("currency")
    if currency is not None and not isinstance(currency, str):
        return None
    bullets = offer.get("service_bullets")
    if bullets is not None and not isinstance(bullets, list):
        return None
    return offer


def _validated_subscription(sub):
    """Return the subscription dict when well-formed, else None (dropped whole).

    status is a required non-empty string of at most 64 characters;
    cancel_at_period_end, when present, must be a real bool (not an int);
    current_period_end, when present, must be an ISO-8601 string that parses
    after normalising a trailing Z, the same shape the grace handling reads. A
    malformed block is dropped whole so nothing grants on a half-trusted state.
    """
    if not isinstance(sub, dict):
        return None
    status = sub.get("status")
    if not isinstance(status, str) or not status or len(status) > 64:
        return None
    cancel_at_period_end = sub.get("cancel_at_period_end")
    if cancel_at_period_end is not None and not isinstance(cancel_at_period_end, bool):
        return None
    period_end = sub.get("current_period_end")
    if period_end is not None:
        if not isinstance(period_end, str):
            return None
        from datetime import datetime
        try:
            datetime.fromisoformat(period_end.replace("Z", "+00:00"))
        except ValueError:
            return None
    return sub


def _normalized_implementation(implementation):
    """Return the implementation dict with validated fields, or None when the
    block is unusable. partner_id is required and must be a non-empty string;
    display_name, support_email, and status are optional but must be strings
    when present. A present-but-invalid support_url, or any field of the wrong
    shape, drops the whole block (fail closed) so no malformed partner
    identity survives.
    """
    if not isinstance(implementation, dict):
        return None
    partner_id = implementation.get("partner_id")
    if not isinstance(partner_id, str) or not partner_id:
        return None
    for key in ("display_name", "support_email", "status"):
        value = implementation.get(key)
        if value is not None and not isinstance(value, str):
            return None
    raw = implementation.get("support_url")
    if raw is not None:
        safe = safe_support_url(raw)
        if not safe:
            return None
        implementation = dict(implementation)
        implementation["support_url"] = safe
    return implementation


def _validated_commercial_shape(new) -> dict | None:
    """Return the accepted snapshot (a deep copy with a sanitised
    implementation) when the WHOLE envelope shape is valid, else None. Judges
    shape only - it never consults or advances the held version, so it can
    answer both "would this apply" and "is this a valid already-converged
    shape".

    Validity is all-or-nothing. Any invalidity - a bad envelope shape, a
    partner_managed context without a valid implementation, a supplied offer or
    subscription that fails validation, or a celerp_direct context carrying an
    implementation or offer - rejects the whole envelope and logs a single
    reason line. Nothing is ever partial-applied.
    """
    if not isinstance(new, dict):
        log.warning("Commercial context rejected: payload is not an object.")
        return None
    version = new.get("version")
    if not _valid_int(version):
        log.warning("Commercial context rejected: version missing or not an integer.")
        return None
    schema_version = new.get("schema_version")
    if not _valid_int(schema_version):
        log.warning("Commercial context rejected: schema_version missing or not an integer.")
        return None
    if schema_version > _SUPPORTED_SCHEMA_VERSION:
        log.warning(
            "Commercial context schema_version %s exceeds the supported maximum %s; "
            "this client needs updating. Preserving last-known-good.",
            schema_version, _SUPPORTED_SCHEMA_VERSION)
        return None
    if schema_version < _SUPPORTED_SCHEMA_VERSION:
        log.warning(
            "Commercial context rejected: invalid schema_version %s (below the "
            "supported %s).",
            schema_version, _SUPPORTED_SCHEMA_VERSION)
        return None
    mode = new.get("commercial_mode")
    if mode not in _VALID_COMMERCIAL_MODES:
        log.warning("Commercial context rejected: unrecognised commercial_mode.")
        return None
    for key in ("implementation", "offer", "subscription"):
        value = new.get(key)
        if value is not None and not isinstance(value, dict):
            log.warning("Commercial context rejected: %s is neither null nor an object.", key)
            return None
    raw_offers = new.get("offers", {})
    if raw_offers is None:
        raw_offers = {}
    if not isinstance(raw_offers, dict):
        log.warning("Commercial context rejected: offers is not an object.")
        return None
    normalized_offers: dict[str, dict] = {}
    for tier, offer_value in raw_offers.items():
        if tier not in PAID_TIERS:
            log.warning("Commercial context rejected: unrecognised offer tier.")
            return None
        validated = _validated_offer(offer_value)
        if validated is None:
            log.warning("Commercial context rejected: target-tier offer failed validation.")
            return None
        normalized_offers[tier] = copy.deepcopy(validated)

    raw_impl = new.get("implementation")
    normalized_impl = _normalized_implementation(raw_impl) if raw_impl is not None else None
    if mode == "partner_managed":
        if normalized_impl is None:
            log.warning(
                "Commercial context rejected: partner_managed requires a valid "
                "implementation (mode=%s, version=%s).", mode, version)
            return None
    else:  # celerp_direct
        if raw_impl is not None or new.get("offer") is not None or normalized_offers:
            log.warning(
                "Commercial context rejected: celerp_direct must carry no "
                "implementation or offer (mode=%s, version=%s).", mode, version)
            return None
    raw_offer = new.get("offer")
    if raw_offer is not None and _validated_offer(raw_offer) is None:
        log.warning(
            "Commercial context rejected: offer failed validation (version=%s).", version)
        return None
    raw_subscription = new.get("subscription")
    if raw_subscription is not None and _validated_subscription(raw_subscription) is None:
        log.warning(
            "Commercial context rejected: subscription failed validation (version=%s).",
            version)
        return None

    accepted = copy.deepcopy(new)
    # Carry the normalized implementation (a sanitised support_url) into the
    # stored snapshot. The block is present and valid here for partner_managed;
    # celerp_direct carries none.
    if normalized_impl is not None:
        accepted["implementation"] = normalized_impl
    accepted["offers"] = normalized_offers
    return accepted


def set_commercial_context(new: dict) -> bool:
    """Validate a relay-pushed commercial context and, if the WHOLE envelope is
    valid and strictly newer, replace the held model. Returns whether it was
    accepted.

    This is the single acceptance gate: both inbound branches (hello_ack and
    commercial_updated) route through it. Acceptance is all-or-nothing (see
    ``_validated_commercial_shape``): the last-known-good model AND its version
    are preserved unchanged on any invalidity, so a rejected envelope never
    advances the held version and a corrected retransmission at the same version
    is accepted. Called by GatewayClient.
    """
    global _commercial_context
    accepted = _validated_commercial_shape(new)
    if accepted is None:
        return False

    # The whole envelope is valid; only now does the strictly-newer version gate
    # decide whether it supersedes the held snapshot.
    version = accepted["version"]
    current = _commercial_context.get("version")
    if _valid_int(current) and version <= current:
        log.warning(
            "Commercial context rejected: version %s is not newer than held %s.",
            version, current)
        return False

    _commercial_context = accepted
    return True


def _persist_commercial_context(ctx: dict) -> None:
    """Write the already-validated commercial context to whichever local store
    this platform uses, so an offline restart presents the last-known-good
    partner identity rather than the neutral default.

    Packaged (Electron, CELERP_DATA_DIR set): the 'commercial_context' key of
    celerp-config.json via the shared atomic writer. Self-hosted (no
    CELERP_DATA_DIR): the [cloud] commercial_context_json key of config.toml, the
    only cross-restart store a self-hosted install has. Both are best-effort: a
    write failure leaves the prior on-disk state untouched and never raises into
    the acceptance path.
    """
    import os
    if os.environ.get("CELERP_DATA_DIR", ""):
        from celerp.config_store import merge_packaged_config
        merge_packaged_config({"commercial_context": ctx})
        return
    import json
    from celerp.config import _update_cloud_config
    try:
        _update_cloud_config(lambda cloud: cloud.__setitem__(
            "commercial_context_json", json.dumps(ctx, separators=(",", ":"))))
    except Exception as exc:
        log.debug("Gateway: self-hosted commercial-context persist failed: %s", exc)


def _accept_commercial_context(ctx: dict) -> tuple[str, dict | None]:
    """Apply only in-memory state; return a snapshot when disk persistence is needed."""
    if _validated_commercial_shape(ctx) is None:
        return "rejected", None
    if set_commercial_context(ctx):
        return "applied", get_commercial_context()
    return "converged", None


def apply_commercial_context(ctx: dict) -> str:
    """Synchronous adapter for non-async callers and tests."""
    status, snapshot = _accept_commercial_context(ctx)
    if snapshot is not None:
        _persist_commercial_context(snapshot)
    return status


_commercial_apply_lock = None
_commercial_apply_loop = None


def _async_commercial_apply_lock():
    """One serialization lock per event loop, created lazily for test-loop safety."""
    import asyncio
    global _commercial_apply_lock, _commercial_apply_loop
    loop = asyncio.get_running_loop()
    if _commercial_apply_loop is not loop:
        _commercial_apply_loop = loop
        _commercial_apply_lock = asyncio.Lock()
    return _commercial_apply_lock


async def apply_commercial_context_async(ctx: dict) -> str:
    """Apply and persist in version order without blocking the event loop."""
    import asyncio
    async with _async_commercial_apply_lock():
        status, snapshot = _accept_commercial_context(ctx)
        if snapshot is not None:
            await asyncio.to_thread(_persist_commercial_context, snapshot)
        return status


def get_commercial_context() -> dict:
    """Return a copy of the current commercial-context model (empty when none
    has been accepted)."""
    return copy.deepcopy(_commercial_context)


def get_commercial_mode() -> str:
    """Return the current commercial mode, defaulting to the neutral
    'celerp_direct' when no context has been accepted."""
    return _commercial_context.get("commercial_mode", "celerp_direct")


def get_partner_identity() -> dict | None:
    """Return a copy of the partner implementation object, or None when the
    install is not partner-managed."""
    implementation = _commercial_context.get("implementation")
    return copy.deepcopy(implementation) if isinstance(implementation, dict) else None


def get_offer(tier: str | None = None) -> dict | None:
    """Return the current or a target-tier partner offer."""
    if tier is not None:
        offers = _commercial_context.get("offers")
        offer = offers.get(tier) if isinstance(offers, dict) else None
    else:
        offer = _commercial_context.get("offer")
    return copy.deepcopy(offer) if isinstance(offer, dict) else None


def _commercial_store_path() -> str:
    """The file that holds the persisted commercial context on this platform:
    <CELERP_DATA_DIR>/celerp-config.json when packaged, config.toml otherwise."""
    import os
    data_dir = os.environ.get("CELERP_DATA_DIR", "")
    if data_dir:
        return os.path.join(data_dir, "celerp-config.json")
    from celerp.config import config_path
    return str(config_path())


def _read_stored_commercial_context() -> dict | None:
    """The commercial context as last persisted, decoded but not yet validated, or
    None when the store, the key or its JSON is missing or unreadable.

    Packaged (Electron, CELERP_DATA_DIR set): the 'commercial_context' key of
    celerp-config.json. Self-hosted (no CELERP_DATA_DIR): the [cloud]
    commercial_context_json key of config.toml, compact JSON of the
    already-validated context.
    """
    import os
    import json
    try:
        if os.environ.get("CELERP_DATA_DIR", ""):
            path = _commercial_store_path()
            if not os.path.exists(path):
                return None
            with open(path) as f:
                cached = json.load(f).get("commercial_context")
        else:
            from celerp.config import read_config
            raw = read_config().get("cloud", {}).get("commercial_context_json", "")
            cached = json.loads(raw) if raw else None
    except Exception as exc:
        log.debug("Gateway: commercial-context cache unreadable; using neutral default: %s", exc)
        return None
    return cached if isinstance(cached, dict) else None


def load_commercial_context() -> None:
    """Load the last-known-good commercial context from the local cache at
    startup, ungated by the relay connection so an offline restart still
    presents the cached partner_managed identity instead of the neutral default.

    The decoded object routes through set_commercial_context(), so a missing
    store, missing key, corrupt JSON, or an invalid/stale shape leaves the
    neutral empty model in place; it never fabricates a partner.
    """
    cached = _read_stored_commercial_context()
    if cached is not None:
        set_commercial_context(cached)


# The identity of the store file the UI process last mirrored.
_mirrored_store_stamp: tuple | None = None


def mirror_stored_commercial_context() -> None:
    """Make this process's model the persisted one: the UI process's view of the
    commercial context.

    The UI runs in its own process and never receives the relay push; the API
    persists every context it accepts (``_persist_commercial_context``), so the
    UI reads that store. The file is re-read only when its identity (inode,
    size, mtime) changes, and every re-read rebuilds the model from what the
    store holds, so nothing that cleared the model in between can outlast a
    store change. A stored context that fails validation, or none at all, reads as the
    neutral model: a direct install, never a fabricated partner.
    """
    import os
    global _commercial_context, _mirrored_store_stamp
    try:
        st = os.stat(_commercial_store_path())
        stamp = (st.st_ino, st.st_size, st.st_mtime_ns)
    except OSError:
        stamp = None
    if stamp is not None and stamp == _mirrored_store_stamp:
        return
    _mirrored_store_stamp = stamp
    stored = _read_stored_commercial_context() if stamp is not None else None
    _commercial_context = (_validated_commercial_shape(stored) or {}) if stored is not None else {}


def grace_ends_in_future(value) -> bool:
    """True when an ISO-8601 grace_period_ends timestamp is still in the future.

    A missing or unparseable value is treated as expired (False), so a corrupt
    flag can never keep a lapsed install in grace.
    """
    if not value:
        return False
    from datetime import datetime, timezone
    try:
        ends = datetime.fromisoformat(value)
    except (ValueError, TypeError):
        return False
    if ends.tzinfo is None:
        ends = ends.replace(tzinfo=timezone.utc)
    return ends > datetime.now(timezone.utc)


def get_packaged_db_state() -> dict:
    """Read the packaged app's database mode straight from celerp-config.json on
    disk, mirroring load_commercial_context's read pattern.

    This deliberately does NOT use the in-memory get_feature_flags(): those are
    empty until the relay pushes flags, which is exactly wrong for the cold-boot,
    after-grace, and relay-disconnected cases this state must serve. Only a
    has_external_url boolean is exposed, never the URL string, which holds the
    database password.

    Returns {db_mode, has_external_url, external_db_entitled, in_grace,
    grace_period_ends, storage_mode, has_external_storage,
    external_storage_entitled, storage_in_grace}. A missing data dir, missing
    file, or corrupt JSON degrades to the neutral local state, never an
    exception. Only booleans are exposed for the external targets, never the URL
    or the S3 secret, both of which hold credentials.
    """
    import os
    import json
    db_mode = "local"
    external_db_url = ""
    storage_mode = "local"
    has_external_storage = False
    flags: dict = {}
    data_dir = os.environ.get("CELERP_DATA_DIR", "")
    if data_dir:
        config_path = os.path.join(data_dir, "celerp-config.json")
        if os.path.exists(config_path):
            try:
                with open(config_path) as f:
                    existing = json.load(f)
                db_mode = existing.get("db_mode", "local") or "local"
                external_db_url = existing.get("external_db_url", "") or ""
                storage_mode = existing.get("storage_mode", "local") or "local"
                has_external_storage = storage_mode == "s3" or any(
                    existing.get(k)
                    for k in ("storage_s3_endpoint", "storage_s3_bucket", "storage_s3_access_key")
                )
                raw_flags = existing.get("feature_flags")
                if isinstance(raw_flags, dict):
                    flags = raw_flags
            except Exception as exc:
                log.debug("Gateway: packaged db-state unreadable; using neutral default: %s", exc)
    external_db_entitled = bool(flags.get("external_db"))
    external_storage_entitled = bool(flags.get("external_storage"))
    grace_period_ends = flags.get("grace_period_ends")
    # Grace only applies to a resource this install actually configured: a
    # DB-only install is never classed as storage grace (and vice versa), and an
    # install with neither external target never enters grace at all.
    in_grace = (bool(external_db_url) and grace_ends_in_future(grace_period_ends)
                and not external_db_entitled)
    storage_in_grace = (bool(has_external_storage) and grace_ends_in_future(grace_period_ends)
                        and not external_storage_entitled)
    return {
        "db_mode": db_mode,
        "has_external_url": bool(external_db_url),
        "external_db_entitled": external_db_entitled,
        "in_grace": in_grace,
        "grace_period_ends": grace_period_ends,
        "storage_mode": storage_mode,
        "has_external_storage": bool(has_external_storage),
        "external_storage_entitled": external_storage_entitled,
        "storage_in_grace": storage_in_grace,
    }


def get_local_infra_state() -> dict:
    """Return the non-secret Team infrastructure state for the UI, on both
    packaged and self-hosted installs, exposing only booleans and dates.

    Keys, and only these keys:
        has_external_url, has_external_storage, external_db_entitled,
        external_storage_entitled, grace_period_ends, in_grace, storage_in_grace

    Packaged (Electron, CELERP_DATA_DIR set): projected from
    get_packaged_db_state(), which reads celerp-config.json straight from disk so
    the cold-boot and relay-disconnected cases are served without waiting on a
    relay flag push. Self-hosted (no CELERP_DATA_DIR): the configured external
    DB/storage booleans come from the runtime Settings object, and the
    entitlement/grace flags from the same feature-flags cache the packaged branch
    reads (get_feature_flags()), so there is one entitlement source, not a third.

    Never exposes a DB URL, password, S3 endpoint, access key, or secret key -
    only whether an external target is configured. This is the visibility/
    recovery source; establishing or probing paid infra keeps a live-entitlement
    gate elsewhere.
    """
    import os
    if os.environ.get("CELERP_DATA_DIR", ""):
        packaged = get_packaged_db_state()
        return {
            "has_external_url": packaged["has_external_url"],
            "has_external_storage": packaged["has_external_storage"],
            "external_db_entitled": packaged["external_db_entitled"],
            "external_storage_entitled": packaged["external_storage_entitled"],
            "grace_period_ends": packaged["grace_period_ends"],
            "in_grace": packaged["in_grace"],
            "storage_in_grace": packaged["storage_in_grace"],
        }
    # Self-hosted: configured targets from runtime settings (booleans only),
    # entitlement/grace from the shared feature-flags cache. The external-DB
    # signal is the explicit, default-off external_db opt-in, never inferred from
    # database_url: every ordinary install points database_url at its own
    # Postgres, which is not the same as opting into customer-owned Team
    # infrastructure, and inferring it there both fabricates Team-infra
    # visibility and depends on the exact runtime DB URL.
    from celerp.config import settings
    has_external_url = bool(settings.external_db)
    has_external_storage = settings.storage_backend == "s3" or bool(
        settings.storage_s3_endpoint or settings.storage_s3_bucket
        or settings.storage_s3_access_key)
    flags = get_feature_flags()
    external_db_entitled = bool(flags.get("external_db"))
    external_storage_entitled = bool(flags.get("external_storage"))
    grace_period_ends = flags.get("grace_period_ends")
    # Grace only applies to a resource this install actually configured (see the
    # packaged branch): the external-DB and external-storage windows are
    # independent, and neither opens for a resource this install never set up.
    in_grace = (bool(has_external_url) and grace_ends_in_future(grace_period_ends)
                and not external_db_entitled)
    storage_in_grace = (bool(has_external_storage) and grace_ends_in_future(grace_period_ends)
                        and not external_storage_entitled)
    return {
        "has_external_url": bool(has_external_url),
        "has_external_storage": bool(has_external_storage),
        "external_db_entitled": external_db_entitled,
        "external_storage_entitled": external_storage_entitled,
        "grace_period_ends": grace_period_ends,
        "in_grace": in_grace,
        "storage_in_grace": storage_in_grace,
    }


# ── Connect HTTP helpers ─────────────────────────────────────────────────────

def relay_http_url() -> str:
    """Return the configured Connect HTTP base URL."""
    from celerp.config import settings
    if settings.gateway_http_url:
        return settings.gateway_http_url.rstrip("/")
    url = settings.gateway_url
    url = url.replace("wss://", "https://").replace("ws://", "http://")
    if "/ws/" in url:
        url = url.rsplit("/ws/", 1)[0]
    return url.rstrip("/")


# Bounded connection settings shared by Connect HTTP calls.
RELAY_CONNECT_TIMEOUT_S = 2.0
RELAY_CONNECT_ATTEMPTS = 3


def relay_timeout(total_s: float, connect_s: float = RELAY_CONNECT_TIMEOUT_S):
    """Build the timeout used for one Connect HTTP operation."""
    import httpx

    return httpx.Timeout(total_s, connect=connect_s)


def relay_connect_deadline(total_s: float, attempt: int) -> float:
    """Return the connect timeout for one attempt."""
    if attempt < RELAY_CONNECT_ATTEMPTS:
        return RELAY_CONNECT_TIMEOUT_S
    spent = RELAY_CONNECT_TIMEOUT_S * (RELAY_CONNECT_ATTEMPTS - 1)
    return max(RELAY_CONNECT_TIMEOUT_S, total_s - spent)


async def with_relay_client(total_s: float, op):
    """Run one Connect HTTP operation within a bounded timeout."""
    import asyncio

    import httpx

    async def _run():
        for attempt in range(1, RELAY_CONNECT_ATTEMPTS + 1):
            connect_s = min(
                relay_connect_deadline(total_s, attempt), total_s)
            try:
                timeout = relay_timeout(total_s, connect_s=connect_s)
                async with httpx.AsyncClient(timeout=timeout) as client:
                    return await op(client)
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                if attempt == RELAY_CONNECT_ATTEMPTS:
                    raise
                log.debug("Relay connect attempt %d failed (%s); reopening.",
                          attempt, type(exc).__name__)

    try:
        return await asyncio.wait_for(_run(), timeout=total_s)
    except asyncio.TimeoutError as exc:
        raise httpx.ReadTimeout(
            f"relay operation exceeded {total_s:.1f}s wall-clock budget") from exc


# Shared retry settings for idempotent Connect setup calls.
_RELAY_POST_RETRY_DELAYS = (0, 5, 30)
_RELAY_POST_TIMEOUT_S = 10.0


async def relay_post_with_retry(url: str, json_body: dict):
    """POST JSON with bounded transport retries."""
    import asyncio

    import httpx

    async def _post(client):
        return await client.post(url, json=json_body)

    httpx_log = logging.getLogger("httpx")
    prev_level = httpx_log.level
    httpx_log.setLevel(logging.WARNING)
    try:
        for delay in _RELAY_POST_RETRY_DELAYS:
            if delay:
                await asyncio.sleep(delay)
            try:
                return await with_relay_client(_RELAY_POST_TIMEOUT_S, _post)
            except httpx.HTTPError as exc:
                log.debug("Relay POST transient transport error (%s); retrying.",
                          type(exc).__name__)
                continue
    finally:
        httpx_log.setLevel(prev_level)
    return None


class RelayCredentialError(RuntimeError):
    """A definitive HTTP rejection while exchanging a relay API key."""

    def __init__(self, status_code: int):
        self.status_code = status_code
        super().__init__(f"relay auth failed ({status_code})")

    @property
    def refused(self) -> bool:
        """The relay refused the credential itself; any other status is the relay failing,
        so whether the credential is good is not known."""
        return self.status_code in (401, 403)


class RelayProtocolError(RuntimeError):
    """The relay answered successfully but violated the token response contract."""


async def fetch_relay_auth(
    http_client, api_key: str | None = None,
) -> tuple[str, str | None]:
    """Authenticate this installation and return the response bearer and instance id."""
    from celerp.config import settings
    from ui.i18n import t

    key = api_key or settings.gateway_token
    if not key:
        raise RuntimeError(t("error.relay_signed_out"))
    resp = await http_client.post(
        f"{relay_http_url()}/auth/token", json={"api_key": key})
    if resp.status_code != 200:
        raise RelayCredentialError(resp.status_code)
    data = resp.json()
    token = data.get("access_token") if isinstance(data, dict) else None
    if not token:
        raise RelayProtocolError(t("error.relay_bad_reply"))
    iid_raw = data.get("instance_id") if isinstance(data, dict) else None
    iid = str(iid_raw).strip() if iid_raw else ""
    return str(token), (iid or None)

async def fetch_relay_bearer(http_client, api_key: str | None = None) -> str:
    """Authenticate this installation and return the response bearer."""
    bearer, _ = await fetch_relay_auth(http_client, api_key=api_key)
    return bearer


def _relay_words(resp) -> str | None:
    """The relay's own error message, when it sent one."""
    try:
        d = resp.json().get("detail")
    except Exception:
        return None
    return d if isinstance(d, str) and d else None


def relay_error_detail(resp, fallback: str) -> str:
    """The relay's own error message when it sent one, else the fallback."""
    return _relay_words(resp) or fallback


def cloud_refusal(resp, key: str, /, **params) -> dict:
    """The refusal a route answers a relay refusal with: the relay's own words, quoted as
    what Celerp Connect answered, else the catalog refusal ``key``."""
    from celerp.accounting_roles import catalog_refusal

    words = _relay_words(resp)
    return catalog_refusal("error.cloud_said", reason=words) if words else catalog_refusal(key, **params)


def is_foreign_relay_identity(
    authenticated_iid: str | None, local_iid: str,
) -> bool:
    """Return whether the authenticated id conflicts with the expected local id."""
    return bool(authenticated_iid and authenticated_iid != local_iid)


def _launch_mode() -> str | None:
    """Return the configured launch channel, if any."""
    import os
    return os.environ.get("CELERP_MODE")


def activate_payload(
    instance_id: str, *, first_boot: bool | None = None,
    activation_verifier: str | None = None, boot_id: str | None = None,
    include_handoff: bool = False,
) -> dict:
    """Build Connect activation and check-in metadata."""
    import platform as _platform

    from celerp import __version__

    payload = {
        "instance_id": instance_id,
        "version": __version__,
        "platform": _platform.system(),
        "mode": _launch_mode(),
    }
    if first_boot is not None:
        payload["first_boot"] = first_boot
    if activation_verifier:
        payload["activation_verifier"] = activation_verifier
    if boot_id:
        payload["boot_id"] = boot_id
    from celerp.config import settings as _settings
    if _settings.backup_encryption_key:
        payload["backup_encryption_key"] = _settings.backup_encryption_key
    if include_handoff:
        try:
            from celerp.services.company_backup_files import pending_handoffs
            pending = pending_handoffs()
        except OSError:
            pending = []
        if pending:
            receipt = pending[0][1]
            payload["copy_id"] = receipt["copy_id"]
            payload["copy_receipt"] = receipt["proof"]
    return payload


def relay_session_headers() -> dict[str, str]:
    """Return request headers for the current Connect session."""
    from celerp.config import settings
    return {
        "X-Session-Token": _session_token,
        "X-Instance-ID": _instance_id or settings.gateway_instance_id,
    }


async def relay_auth_headers(http_client) -> dict[str, str]:
    """Request headers that sign this installation in to Celerp Connect: its live Connect
    session when it has one, else its own credential (the bearer from /auth/token), which
    the relay accepts with or without a Connect plan. RuntimeError when this installation
    cannot sign in: it holds no credential, or the relay refused it (RelayCredentialError).
    httpx.HTTPError when the relay could not be asked: no connection, or a sign-in answer
    that neither accepts nor refuses the credential."""
    import httpx

    session = relay_session_headers()
    if session["X-Session-Token"]:
        return session
    try:
        bearer = await fetch_relay_bearer(http_client)
    except (RelayCredentialError, RelayProtocolError) as exc:
        if isinstance(exc, RelayCredentialError) and exc.refused:
            raise
        from ui.i18n import t
        raise httpx.RemoteProtocolError(t("error.relay_unreachable")) from exc
    return {"Authorization": f"Bearer {bearer}"}


HANDOFF_BASE = "https://celerp.com"


def build_handoff_url(path: str, *, medium: str = "inapp", lead: str = "", extra: str = "") -> str:
    """Single source of truth for celerp.com handoff links (subscribe, github, ...).

    Keeps the format identical everywhere: an optional ``lead`` param first (e.g.
    ``instance_id=...``, so attribution tags never bury it), then the UTM tags
    (``utm_source=app`` + the caller's ``medium``), then any ``extra`` params.
    Everything travels as query params, never fragments - fragments are invisible
    to the server, so they can't attribute which CTA drove the click.
    """
    params = ([lead] if lead else []) + [f"utm_source=app&utm_medium={medium}"]
    if extra:
        params.append(extra.lstrip("?&"))
    return f"{HANDOFF_BASE}{path}?{'&'.join(params)}"


def build_subscribe_url(instance_id: str = "", *, topup: bool = False, extra: str = "") -> str:
    """In-app celerp.com/subscribe handoff URL. Thin caller of build_handoff_url.

    ``topup=True`` selects the /subscribe/topup variant. Callers resolve the instance
    id however they need (the gateway id, ``ensure_instance_id()``, or a payload value).
    """
    path = "/subscribe/topup" if topup else "/subscribe"
    lead = f"instance_id={instance_id}" if instance_id else ""
    return build_handoff_url(path, medium="inapp", lead=lead, extra=extra)


def build_commercial_handoff(instance_id: str, intent: str, sku: str = "") -> str:
    """Single policy point resolving every core-app commercial CTA to its correct
    destination, layered above the URL builders (never changing their signatures).

    Keyed on the install's commercial mode and the requested sku:
      - partner_managed: the partner's support URL when set, else the Enterprise
        acquisition route. Never a direct Celerp checkout, so a partner-managed
        install can never be sent to self-serve billing.
      - a team sku (direct install, no partner): the Enterprise route; the app
        never emits a direct plan=team checkout.
      - celerp_direct with a cloud/ai sku: the same direct subscribe URL the app
        has always produced for that plan (behavior-preserving).
      - celerp_direct with an empty or unknown sku: the generic subscribe URL.

    ``intent`` is the acquisition intent the CTA carries: "subscribe" for an
    upgrade/subscribe CTA, "topup" for a credit top-up. It selects the direct
    variant only on the celerp_direct path; a partner-managed or unknown mode
    never reaches a direct checkout regardless of intent.

    Fails closed: only the explicit ``celerp_direct`` mode reaches a direct
    subscribe URL. partner_managed routes to the partner support URL (re-validated
    at egress) or the Enterprise route; any other or unknown mode routes to
    Enterprise. The returned URL is always non-empty, so callers need no per-site
    empty-href guard.
    """
    mode = get_commercial_mode()
    if mode == "partner_managed":
        # Egress re-validation: an auto-updated binary may read an on-disk cache
        # written by a prior binary that predates the ingress guard, so trust the
        # stored support_url only after re-checking it here too.
        support_url = safe_support_url((get_partner_identity() or {}).get("support_url"))
        if support_url:
            return support_url
        return _enterprise_handoff(instance_id)
    if mode != "celerp_direct":
        return _enterprise_handoff(instance_id)
    if sku == "team":
        return _enterprise_handoff(instance_id)
    if intent == "topup":
        return build_subscribe_url(instance_id, topup=True)
    if sku in ("cloud", "ai"):
        return build_subscribe_url(instance_id, extra=f"plan={sku}")
    return build_subscribe_url(instance_id)


def _enterprise_handoff(instance_id: str) -> str:
    """The Enterprise/partner acquisition route, attributed to the instance."""
    lead = f"instance_id={instance_id}" if instance_id else ""
    return build_handoff_url("/enterprise", medium="inapp", lead=lead)


def enterprise_url(instance_id: str = "") -> str:
    """Public entry point for the Enterprise/partner acquisition route."""
    return _enterprise_handoff(instance_id)


def build_public_acquisition_url(sku: str = "") -> str:
    """Resolve a pre-auth / external acquisition URL - the destination an
    unauthenticated screen or a backend API error message points at, where the
    click-time /commercial/checkout mint route (which needs an authenticated app
    session) is unavailable.

    Keyed on the install's commercial mode and the requested sku:
      - partner_managed: the partner support URL, then a mailto: to the support
        email, then the Enterprise route - never a direct Celerp checkout;
      - celerp_direct with a cloud/ai sku: the anonymous celerp.com/subscribe URL
        with NO instance_id, so the website opens an anonymous self-serve
        purchase and never posts a named instance without a handoff token;
      - a team sku, a top-up, or any unknown mode: the Enterprise route.

    Fails closed like build_commercial_handoff: only the explicit celerp_direct
    mode with a cloud/ai sku reaches a direct subscribe URL, and it is always
    anonymous. A top-up must never resolve here (a named credit purchase needs a
    handoff token this pre-auth path cannot mint), so it degrades to Enterprise.
    The returned URL is always non-empty.
    """
    mode = get_commercial_mode()
    if mode == "partner_managed":
        identity = get_partner_identity() or {}
        support_url = safe_support_url(identity.get("support_url"))
        if support_url:
            return support_url
        support_email = safe_support_email(identity.get("support_email"))
        if support_email:
            return f"mailto:{support_email}"
        return enterprise_url()
    if mode != "celerp_direct":
        return enterprise_url()
    if sku in ("cloud", "ai"):
        # Anonymous: no instance_id, so the website never posts a named instance
        # without a handoff token this pre-auth path cannot mint.
        return build_subscribe_url("", extra=f"plan={sku}")
    # Team, top-up, or an empty/unknown sku: Enterprise, never a named or
    # anonymous direct checkout.
    return enterprise_url()
