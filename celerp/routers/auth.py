# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1

from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import delete, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.orm.attributes import set_committed_value

from celerp.db import get_session
from celerp.models.accounting import UserCompany
from celerp.models.auth import PasswordReset, PasswordResetNotice
from celerp.models.company import Company, User
from celerp.services import bootstrap, email_codes
from celerp.services.business_time import company_timezone
from celerp.services.email_codes import Outcome
from celerp.services.password_reset import reset_password, set_password, terminal_command, user_by_email
from celerp.services.provisioning import provision_additional_company, provision_registered_company
from celerp.services.auth import (
    AuthContext,
    CompanyUnavailable,
    decode_refresh_token,
    NO_COMPANY,
    HAS_COMPANY,
    first_usable_company_link,
    hold_companyless_login,
    get_auth_context,
    MIN_PASSWORD_LENGTH,
    get_current_company_id,
    get_current_user,
    hash_password,
    is_local_person,
    lock_issuance_company,
    usable_company_link,
    oauth2_scheme_optional,
    password_attempts,
    password_needs_rehash,
    request_caller,
    upload_ticket_claims,
    validate_access_token,
    validate_password,
)
from ui.i18n import t
from celerp.agent_markers import agent_excluded

router = APIRouter()


logger = logging.getLogger(__name__)


class RegisterRequest(BaseModel):
    company_name: str
    email: str
    name: str
    password: str
    setup_code: str | None = None


class LoginRequest(BaseModel):
    email: str
    password: str


@router.get("/bootstrap-status", openapi_extra=agent_excluded("session"))
async def bootstrap_status(session: AsyncSession = Depends(get_session)) -> dict:
    """Public endpoint: returns whether the system has been bootstrapped.

    UI uses this to decide whether to show the first-admin registration wizard
    (bootstrapped=false) or the normal login screen (bootstrapped=true).
    Once any user exists, registration is locked out from the public UI.
    """
    count = (await session.execute(select(User))).scalars().first()
    return {"bootstrapped": count is not None, "setup_code_required": bool(bootstrap.setup_code_hash())}


@router.post("/register", openapi_extra=agent_excluded("session"))
async def register(payload: RegisterRequest, session: AsyncSession = Depends(get_session)) -> dict:
    """Register first admin. Locked out after bootstrap (any user exists).

    A transaction-scoped advisory lock serializes concurrent first-admin
    registrations so exactly one wins: the second caller blocks until the first
    transaction finishes, then re-checks whether an owner exists. Core bootstrap
    rows and direct seed data commit once through the central token issuer, so
    those changes are all-or-nothing. Module lifecycle hooks retain their existing
    best-effort policy; the one-time setup code is consumed only after commit.
    """
    from celerp.credentials import issue_token_pair
    required = ""
    try:
        # Cheap post-bootstrap fast path. This is only an optimization: the same
        # check is repeated after the advisory lock and remains authoritative for
        # two callers racing on a genuinely fresh install.
        existing = (await session.execute(select(User))).scalars().first()
        if existing is not None:
            raise HTTPException(status_code=403, detail=t("auth.err_system_already_bootstrapped_contact_your_admin"))

        # Authenticate the headless setup capability before joining the bootstrap
        # lock queue. An unauthenticated caller must not be able to consume the one
        # global serialization point simply by submitting an invalid setup code.
        required = bootstrap.verify_setup_code(payload.setup_code)

        # Serialize first-admin bootstrap across workers BEFORE reading user state,
        # so two authenticated callers cannot both observe an empty install and
        # proceed. The production request lock_timeout bounds abnormal contention;
        # the lock is released automatically on commit or rollback.
        await bootstrap.lock_bootstrap(session)

        existing = (await session.execute(select(User))).scalars().first()
        if existing is not None:
            raise HTTPException(status_code=403, detail=t("auth.err_system_already_bootstrapped_contact_your_admin"))

        try:
            validate_password(payload.password)
        except ValueError:
            raise HTTPException(
                status_code=400,
                detail=t("auth.err_password_must_at_least_min_password", min_password_length=MIN_PASSWORD_LENGTH),
            )

        company, user = await provision_registered_company(
            session,
            company_name=payload.company_name,
            owner_name=payload.name,
            email=payload.email,
            password=payload.password,
        )
        # Single commit point: the central issuer locks the auth state, registers the
        # initial access JTI, and commits the whole bootstrap as one transaction.
        tokens = await issue_token_pair(session, user=user, company_id=company.id, expected_snonce=None)
    except HTTPException:
        await session.rollback()
        raise
    except Exception:
        await session.rollback()
        logger.exception("First-admin registration failed")
        raise HTTPException(status_code=500, detail=t("auth.err_registration_failed"))

    # Best-effort one-time cleanup AFTER the install has committed. The serialized
    # "any user exists" check permanently blocks a second bootstrap, so a cleanup
    # failure cannot claim a second admin: log it and still return the token pair.
    if required:
        try:
            await asyncio.to_thread(bootstrap.clear_setup_code)
        except Exception:
            logger.warning("Setup-code cleanup failed after first-admin bootstrap", exc_info=True)

    return tokens


from slowapi import Limiter

# Celerp's one rate limiter, counted per caller: the sign-in, setup and recovery routes and
# every module route that limits its callers. Tests reset it via conftest:
# celerp.routers.auth.limiter._storage.reset()
limiter = Limiter(key_func=request_caller)


@router.post("/setup-code/check", openapi_extra=agent_excluded("session"))
@limiter.limit("5/minute")
async def setup_code_check(request: Request, x_setup_code: str | None = Header(None)) -> dict:
    """Check the setup code a first-run page asks for before it takes an upload, without
    using it up: a wrong or missing code gets the refusal the setup routes give."""
    return {"setup_code_required": bootstrap.verify_setup_code(x_setup_code)}


# A sign-in picks again only when a company it picked was removed meanwhile.
_PICK_ATTEMPTS = 3


async def authenticate(session: AsyncSession, email: str, password: str, caller: str) -> User:
    """The active login these credentials belong to, offered by *caller*; a neutral 401
    otherwise, or 429 while the account or the caller must wait (password_attempts)."""
    user = await user_by_email(session, email)
    auth_hash = user.auth_hash if user else None
    if not password_attempts.check(email, password, auth_hash, caller):
        raise HTTPException(status_code=401, detail=t("auth.invalid_credentials"))
    # A password stored the older way is stored the current way now, unless it is shorter
    # than the policy. A password changed meanwhile stands and this sign-in fails.
    if password_needs_rehash(user.auth_hash) and len(password) >= MIN_PASSWORD_LENGTH:
        upgraded = hash_password(password)
        replaced = await session.execute(
            update(User).where(User.id == user.id, User.auth_hash == user.auth_hash)
            .values(auth_hash=upgraded).execution_options(synchronize_session=False))
        if replaced.rowcount != 1:
            raise HTTPException(status_code=401, detail=t("auth.invalid_credentials"))
        set_committed_value(user, "auth_hash", upgraded)
    return user


async def companyless_login(session: AsyncSession, email: str, password: str, caller: str) -> User:
    """The login these credentials belong to, when it has no company left; 409 otherwise."""
    user = await authenticate(session, email, password, caller)
    if await first_usable_company_link(session, user.id) is not None:
        raise HTTPException(status_code=409, detail=t(HAS_COMPANY))
    return user


async def companyless_ticket(session: AsyncSession, ticket: str | None) -> User:
    """The login an upload ticket was given to (companyless_login, then
    credentials.issue_upload_ticket), when it is active and still has no company; 401
    for a missing, made-up or expired ticket or one whose sessions ended since (a password
    reset), 409 once the login has a company."""
    from celerp.services.session_tracker import get_nonce
    claims = upload_ticket_claims(ticket)
    try:
        user = await session.get(User, uuid.UUID(claims["sub"])) if claims else None
    except ValueError:
        user = None
    if user is None or not user.is_active or claims["snonce"] != await get_nonce(session, str(user.id)):
        raise HTTPException(status_code=401, detail=t("auth.session_expired_signin"))
    if await first_usable_company_link(session, user.id) is not None:
        raise HTTPException(status_code=409, detail=t(HAS_COMPANY))
    return user


async def hold_direct_slot(session: AsyncSession, *, taking_over: bool = False) -> bool:
    """Without the cloud relay only one person may be signed in at a time.

    Takes the sign-in place for this transaction, held until the new session is saved,
    so two sign-ins cannot both find it free. A sign-in that is *taking_over* ends
    everyone else's sessions instead of being refused. With the relay nothing is held
    and nobody has to leave. Returns whether only one person may be signed in."""
    from celerp.gateway.state import get_session_token as _get_session_token
    from celerp.services.session_tracker import active_user_ids as _active_ids
    if _get_session_token():
        return False
    if session.get_bind().dialect.name != "sqlite":
        await session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
                              {"k": "direct-sign-in"})
    if not taking_over and await _active_ids(session):
        raise HTTPException(status_code=409, detail="direct_connection_limit")
    return True


@router.post("/login", openapi_extra=agent_excluded("session"))
async def login(request: Request, payload: LoginRequest, session: AsyncSession = Depends(get_session)) -> dict:
    from celerp.credentials import issue_token_pair
    user = await authenticate(session, payload.email, payload.password, request_caller(request))
    await hold_direct_slot(session)
    # Signs in to the company first_usable_company_link picks. A company removed
    # between the pick and the issuance issues nothing; the pick is made again
    # from what is left.
    for _ in range(_PICK_ATTEMPTS):
        link = await first_usable_company_link(session, user.id)
        if link is None:
            raise HTTPException(status_code=401, detail=NO_COMPANY)
        try:
            return await issue_token_pair(session, user=user, company_id=link.company_id, expected_snonce=None)
        except CompanyUnavailable:
            continue
    raise CompanyUnavailable()


@router.post("/login-force", openapi_extra=agent_excluded("session"))
async def login_force(request: Request, payload: LoginRequest, session: AsyncSession = Depends(get_session)) -> dict:
    """Like /login but takes over the one sign-in place there is without the cloud relay:
    every other session ends, in the same transaction as the new session. With the relay
    back, as when the sign-in page was opened before it was, nobody is signed out."""
    from celerp.credentials import issue_token_pair
    user = await authenticate(session, payload.email, payload.password, request_caller(request))
    only_one = await hold_direct_slot(session, taking_over=True)
    link = await first_usable_company_link(session, user.id)
    if link is None:
        raise HTTPException(status_code=401, detail=NO_COMPANY)
    # The company is held before the auth state rows, the order every issuance keeps.
    await lock_issuance_company(session, user.id, link.company_id)

    if only_one:
        from celerp.services.session_tracker import invalidate_all_sessions as _invalidate_all
        # An IPv6 caller is counted by its network; the message names it as an address.
        evicting_ip = request_caller(request).partition("/")[0]
        await _invalidate_all(session, str(user.id), evicting_ip=evicting_ip)
    return await issue_token_pair(session, user=user, company_id=link.company_id, expected_snonce=None)


class StartCompanyRequest(BaseModel):
    email: str
    password: str
    company_name: str


@router.post("/start-company", openapi_extra=agent_excluded("session"))
async def start_company(request: Request, payload: StartCompanyRequest,
                        session: AsyncSession = Depends(get_session)) -> dict:
    """Create a company for a login that has none left, after its last company was reset,
    and sign it in as that company's owner."""
    from celerp.credentials import issue_token_pair
    user = await authenticate(session, payload.email, payload.password, request_caller(request))
    name = payload.company_name.strip()
    if not name:
        raise HTTPException(status_code=422, detail=t("error.company_name_blank"))
    await hold_direct_slot(session)
    if not await hold_companyless_login(session, user.id):
        raise HTTPException(status_code=409, detail=t(HAS_COMPANY))
    company = await provision_additional_company(session, user=user, company_name=name)
    return await issue_token_pair(session, user=user, company_id=company.id, expected_snonce=None)


class RefreshRequest(BaseModel):
    refresh_token: str


@router.post("/token/refresh", openapi_extra=agent_excluded("session"))
async def refresh_token(payload: RefreshRequest, session: AsyncSession = Depends(get_session)) -> dict:
    """Exchange a valid refresh token for a new access token + rotated refresh token.

    Fully DB-authoritative: the refresh token is decoded strictly (v2, type,
    non-empty snonce), then re-bound to current DB state - active user, active
    membership, company-validity rule, and exact nonce equality. The new pair's
    role and email come from current DB membership, never from the refresh JWT.
    Every failure mode returns the same neutral "Invalid refresh token" so the
    caller learns nothing about which element failed.
    """
    from celerp.credentials import issue_token_pair
    claims = decode_refresh_token(payload.refresh_token)

    try:
        user_uuid = uuid.UUID(str(claims["sub"]))
        company_uuid = uuid.UUID(str(claims["company_id"]))
    except (ValueError, AttributeError, KeyError) as e:
        raise HTTPException(status_code=401, detail="Invalid refresh token") from e

    user = await session.get(User, user_uuid)
    if user is None or not user.is_active:
        raise HTTPException(status_code=401, detail="Invalid refresh token")

    if await usable_company_link(session, user.id, company_uuid) is None:
        raise HTTPException(status_code=401, detail="Invalid refresh token")

    # Nonce equality and the company are re-checked once, under the issuance locks:
    # the refresh is a continuation, so it presents the snonce it decoded. If a
    # concurrent revocation advanced the generation, or the company was removed,
    # issue_token_pair rejects it (401) before minting - no unlocked read that could race.
    return await issue_token_pair(
        session, user=user, company_id=company_uuid, expected_snonce=claims["snonce"]
    )


@router.get("/my-companies", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-any-role": True}, summary="List every company the signed-in user can open.")
async def my_companies(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    current_company_id: uuid.UUID = Depends(get_current_company_id),
) -> dict:
    """List all companies the current user has access to."""
    links = (
        await session.execute(
            select(UserCompany).where(UserCompany.user_id == user.id, UserCompany.is_active == True)  # noqa: E712
        )
    ).scalars().all()
    company_ids = [link.company_id for link in links]
    if not company_ids:
        return {"items": [], "total": 0, "deactivated": []}
    companies_rows = (
        await session.execute(select(Company).where(Company.id.in_(company_ids)))
    ).scalars().all()
    role_by_id = {link.company_id: link.role for link in links}
    result = [
        {
            "company_id": str(c.id),
            "company_name": c.name,
            "slug": c.slug,
            "role": role_by_id[c.id],
            "is_current": c.id == current_company_id,
        }
        for c in companies_rows
        if c.is_active
    ]
    # Listed apart so each can be reactivated by its owner (POST /companies/me/reactivate
    # after switching in), never offered as a company to work in.
    deactivated = [
        {"company_id": str(c.id), "company_name": c.name, "role": role_by_id[c.id]}
        for c in companies_rows
        if not c.is_active
    ]
    return {"items": result, "total": len(result), "deactivated": deactivated}


@router.get("/firm-view", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-any-role": True}, summary="List every company the user can open with its accountant sync status and what needs attention.")
async def firm_view(
    q: str | None = None,
    sync: str | None = None,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Every company the user can open, with its accountant sync, last sync and what
    needs attention, newest activity first; ``q`` searches names, ``sync`` filters."""
    from celerp.services.firm_view import firm_view as rows
    items = await rows(session, user.id, q=q, sync=sync)
    return {"items": items, "total": len(items)}


@router.post("/switch-company/{company_id}", openapi_extra=agent_excluded("session"))
async def switch_company(
    company_id: uuid.UUID,
    ctx: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Switch the active company. Returns a new JWT scoped to the target company.

    Only succeeds if the user has an active entry in user_companies for that company.
    """
    from celerp.credentials import issue_token_pair
    user = ctx.user
    link = (
        await session.execute(
            select(UserCompany).where(
                UserCompany.user_id == user.id,
                UserCompany.company_id == company_id,
                UserCompany.is_active == True,  # noqa: E712
            )
        )
    ).scalar_one_or_none()
    if not link:
        raise HTTPException(status_code=403, detail=t("auth.company_access_denied"))
    company = await session.get(Company, company_id)
    # An owner may enter their deactivated company, as at sign-in, to reactivate it.
    if company is None or (not company.is_active and link.role != "owner"):
        raise HTTPException(status_code=403, detail=t("error.company_deactivated_ask_owner"))
    # A company switch is a continuation of the current session: pass the snonce
    # it authenticated on so a concurrent revocation cannot be jumped over.
    return await issue_token_pair(session, user=user, company_id=company.id, expected_snonce=ctx.snonce)


# ── Password recovery ────────────────────────────────────────────────────────
#
# The relay emails a code and confirms it (celerp.services.email_codes); this install
# matches the email to a user exactly as sign-in does.

# Every recovery send and reset answers at the same pace, no sooner than this.
RECOVERY_FLOOR_S = 4.0
_CODE = re.compile(r"[0-9]{8}")


class RecoverySendBody(BaseModel):
    email: str
    # The requester's recovery from an earlier send, to resend its code; none starts one.
    handle: str | None = None


class RecoveryResetBody(BaseModel):
    email: str
    handle: str
    code: str
    new_password: str


def _code_refused() -> HTTPException:
    return HTTPException(status_code=400, detail=t("recovery.code_refused"))


# Per requester; the hourly limit leaves most of the relay's mail allowance for this
# install (60 an hour per network) to everyone else.
@router.post("/password-recovery/send", openapi_extra=agent_excluded("session"))
@limiter.limit("3/minute;20/hour")
async def recovery_send(
    request: Request, payload: RecoverySendBody, session: AsyncSession = Depends(get_session),
) -> dict:
    """Email a recovery code to the user whose email this is, if there is one here, and
    answer the handle the requester holds this recovery by, alike for any address.
    "unavailable" says no code is coming: the relay is down, or it could not deliver it.
    "undeliverable" says the relay never mails such an address, for any address alike."""
    if not email_codes.mailable(payload.email):
        return {"outcome": "undeliverable"}
    if await email_codes.status() is not Outcome.OK:
        return {"outcome": "unavailable"}
    attempt = email_codes.attempt(payload.email, payload.handle)
    started = time.monotonic()
    try:
        user = await user_by_email(session, payload.email)
        sent = await email_codes.send(user.email, attempt) if user else Outcome.OK
    finally:
        await asyncio.sleep(max(0.0, started + RECOVERY_FLOOR_S - time.monotonic()))
    return {"outcome": "unavailable" if sent is Outcome.UNAVAILABLE else "sent", "handle": attempt.handle}


@router.post("/password-recovery/reset", openapi_extra=agent_excluded("session"))
@limiter.limit("10/minute")
async def recovery_reset(
    request: Request, payload: RecoveryResetBody, session: AsyncSession = Depends(get_session),
):
    """Reset the password of the user whose email this is, when the relay confirms the
    code it emailed them for the requester's recovery. A handle that holds no live
    recovery of this email has no right code and never reaches the relay."""
    try:
        validate_password(payload.new_password)
    except ValueError:
        raise HTTPException(status_code=422, detail=t("auth.password_too_short"))
    attempt = email_codes.live(payload.handle, payload.email)
    if attempt is None or not _CODE.fullmatch(payload.code):
        raise _code_refused()
    outcome = await email_codes.status()
    started = time.monotonic()
    try:
        if outcome is Outcome.OK:
            user = await user_by_email(session, payload.email)
            outcome = await email_codes.verify(user.email, attempt, payload.code) if user else Outcome.REFUSED
        if outcome is Outcome.OK:
            try:
                await reset_password(session, user, payload.new_password, method="email_code")
            except Exception:
                # The relay has spent the code; nothing here changed, so a new code is the way on.
                await session.rollback()
                logger.exception("Password reset by emailed code failed")
                outcome = Outcome.REFUSED
    finally:
        await asyncio.sleep(max(0.0, started + RECOVERY_FLOOR_S - time.monotonic()))
    if outcome is Outcome.UNAVAILABLE:
        return JSONResponse(status_code=503, content={"detail": t("recovery.unavailable"), "outcome": "unavailable"})
    if outcome is Outcome.REFUSED:
        raise _code_refused()
    return {"ok": True}


@router.get("/password-recovery/terminal", openapi_extra=agent_excluded("session"))
async def recovery_terminal(request: Request) -> dict:
    """The terminal reset command, for the person at this computer only: it names this
    computer's folders."""
    return {"command": terminal_command() if is_local_person(request) else None}


@router.get("/password-reset-notices", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-any-role": True}, summary="List the password resets of the user's account that they have not acknowledged yet, newest first.")
async def reset_notices(
    user: User = Depends(get_current_user), company_id: uuid.UUID = Depends(get_current_company_id),
    session: AsyncSession = Depends(get_session),
) -> list[dict]:
    """The password resets the caller has not acknowledged yet, newest first, timed in the
    company's timezone. ``own`` marks a reset of the caller's own password. Reading them
    changes nothing: each stays until it is acknowledged."""
    zone = await company_timezone(session, company_id)
    by = aliased(User)
    rows = (await session.execute(
        select(PasswordReset, User, by.name).join(User, User.id == PasswordReset.user_id)
        .join(PasswordResetNotice, PasswordResetNotice.reset_id == PasswordReset.id)
        .outerjoin(by, by.id == PasswordReset.by_user_id)
        .where(PasswordResetNotice.recipient_id == user.id)
        .order_by(PasswordReset.created_at.desc()))).all()
    return [{"id": str(reset.id), "own": subject.id == user.id, "user_name": subject.name,
             "user_email": subject.email, "method": reset.method, "by_name": by_name, "os_user": reset.os_user,
             "created_at": reset.created_at.astimezone(zone).isoformat(), "timezone": zone.key}
            for reset, subject, by_name in rows]


class NoticeIds(BaseModel):
    ids: list[uuid.UUID]


@router.post("/password-reset-notices/acknowledge", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/members", "x-celerp-agent-any-role": True}, summary="Mark the user's password reset notices as seen so they stop showing.")
async def acknowledge_reset_notices(
    payload: NoticeIds, user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session),
) -> dict:
    """The caller has seen these resets: their notices are gone. Ids already acknowledged,
    or not the caller's, change nothing."""
    await session.execute(delete(PasswordResetNotice).where(
        PasswordResetNotice.recipient_id == user.id, PasswordResetNotice.reset_id.in_(payload.ids)))
    await session.commit()
    return {"ok": True}


class ChangePasswordBody(BaseModel):
    current_password: str
    new_password: str


@router.post("/change-password", openapi_extra=agent_excluded("secret"))
async def change_password(
    request: Request,
    payload: ChangePasswordBody,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Change password for the currently authenticated user."""
    if not password_attempts.check(user.email, payload.current_password, user.auth_hash, request_caller(request)):
        raise HTTPException(status_code=400, detail=t("auth.current_password_wrong"))
    # Every access and refresh token minted before the change dies, the caller's too.
    try:
        await set_password(session, user, payload.new_password)
    except ValueError:
        raise HTTPException(status_code=400, detail=t("auth.password_too_short"))
    return {"detail": "Password changed successfully."}


class LogoutRequest(BaseModel):
    refresh_token: str | None = None


@router.post("/logout", openapi_extra=agent_excluded("session"))
async def logout(
    payload: LogoutRequest | None = None,
    token: str | None = Depends(oauth2_scheme_optional),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Revoke the caller's session, then rotate their nonce so every existing
    access AND refresh token for this user is immediately rejected.

    Accepts EITHER a current access token (Authorization header) or a current v2
    refresh token (JSON body), so a browser whose access cookie has expired but
    whose refresh cookie is still live can still log out server-side (F3).
    Revocation only happens after the presented credential's snonce is confirmed
    current under the ``UserAuthState`` row lock: a stale credential cannot
    rotate a newer session generation, and logout stays idempotent (always 200).
    """
    from celerp.services.session_tracker import invalidate_sessions as _invalidate

    # Access-token path: validate fully, then revoke on its authenticated snonce.
    if token:
        try:
            ctx = await validate_access_token(session, token)
        except HTTPException:
            ctx = None
        if ctx is not None:
            await _invalidate(session, str(ctx.user.id), expected_snonce=ctx.snonce)
            return {"detail": "Logged out."}

    # Refresh-only path: strictly decode the v2 refresh token, then revoke on the
    # snonce it carries. A stale snonce is skipped by the locked revocation.
    if payload is not None and payload.refresh_token:
        try:
            claims = decode_refresh_token(payload.refresh_token)
        except HTTPException:
            claims = None
        if claims is not None:
            await _invalidate(
                session, str(claims["sub"]), expected_snonce=claims["snonce"]
            )

    return {"detail": "Logged out."}
