# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

"""AI router: /ai/*

AI routes require an authenticated user, an active Connect session, and the
``use_ai_assistant`` permission.

Endpoints:
  POST   /ai/query                                   One-off question, no conversation
  POST   /ai/upload                                  Upload files for the assistant
  GET    /ai/file/{file_id}                          Retrieve an uploaded file
  POST   /ai/estimate-credits                        Credit cost of uploaded files
  GET    /ai/memory                                  Per-company assistant memory
  DELETE /ai/memory                                  Clear assistant memory
  POST   /ai/memory/notes                            Append a memory note
  POST   /ai/memory/kv                               Set a memory fact
  GET    /ai/quota                                   Credit balance and reset date
  POST   /ai/conversations                           Start a conversation
  GET    /ai/conversations                           List conversations
  GET    /ai/conversations/{id}                      Thread with messages and jobs
  GET    /ai/conversations/{id}/older-actions        Older messages still carrying actions, a page
  PATCH  /ai/conversations/{id}                      Rename
  DELETE /ai/conversations/{id}                      Delete
  POST   /ai/conversations/{id}/query                Ask, or hand receipts to a job
  POST   /ai/conversations/{id}/confirm              Run one proposed change
  POST   /ai/conversations/{id}/confirm-all          Run every proposed change on a message
  POST   /ai/conversations/{id}/jobs/{job}/proposals Turn read receipts into bill proposals
  GET    /ai/batch/{job_id}                          Job status and per-file results
  POST   /ai/jobs/{job_id}/cancel                    Stop a job; finished files are kept
  POST   /ai/jobs/{job_id}/resume                    Send the files a stopped job did not send
  POST   /ai/jobs/{job_id}/retry-failed              Send again the files that got no answer
  GET    /ai/usage-stats                             Per-user questions this month or all time
"""

from __future__ import annotations

import copy
import secrets
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request, UploadFile, File
from fastapi.responses import FileResponse, JSONResponse
from pydantic import AwareDatetime, BaseModel, Field, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from celerp.accounting_roles import refusal_detail
from celerp.ai.files import XLSX_CONTENT_TYPE
from celerp.ai.service import PROPOSAL_TTL_S
from celerp.agent_markers import agent_excluded
from celerp.ai.tools import SHOWN_ONCE
from celerp.config import settings
from celerp.db import get_session
from celerp.routers.auth import limiter as _limiter
from celerp.services.auth import (
    AuthContext, get_auth_context, get_current_company_id, get_current_role, get_current_user,
)
from celerp.services.money import (currency_dp, money_number, money_text, money_net, money_total, round_money, to_decimal, to_float,
                                   typed_float)
from celerp.services.permissions import get_current_company_settings, require_permission
from ui.i18n import kept, read_kept, refusal_text, t
from ui.components.encode import inert_media_type
from celerp.accounting_roles import Refused, refused
from celerp_ai import MAX_PROMPT_CHARS

# AI routes count on Celerp's one limiter, per caller: tighter limits than the global
# 60/min default, as LLM queries are expensive and uploads have file-size costs.


async def _require_ai_access(request: Request) -> None:
    """Refuse AI routes unless this install has a Connect session or an account key."""
    from celerp.session_gate import require_ai_access
    await require_ai_access(request)


router = APIRouter(
    dependencies=[Depends(get_current_user), Depends(_require_ai_access), require_permission("use_ai_assistant")],
)

# Settings endpoints are authenticated separately from AI execution routes.
settings_router = APIRouter(
    dependencies=[Depends(get_current_user)],
)


# ── Request / Response schemas ────────────────────────────────────────────────

_OPERATION_ID_DESCRIPTION = (
    "The question's id, chosen by the caller (a UUID). Send the same id with the same "
    "question to ask it again after a failure: a question is charged at most once. The id "
    "is never replaced; an id already used for another question is refused."
)


def _require_prompt_length(query: str) -> None:
    """A question past the limit refused naming the limit and its own length. The models
    take any length so this refusal, not a field validation list, is what the user reads."""
    if len(query) > MAX_PROMPT_CHARS:
        raise refused(422, "ai.err_prompt_too_long", limit=MAX_PROMPT_CHARS, length=len(query))


class QueryRequest(BaseModel):
    query: str = Field(..., min_length=1, description="Natural language question")
    file_ids: list[str] | None = Field(default=None, description="List of file IDs returned from /ai/upload")
    operation_id: uuid.UUID | None = Field(default=None, description=_OPERATION_ID_DESCRIPTION)


class QueryResponse(BaseModel):
    answer: str
    model_used: str
    tools_called: list[str]
    pending_actions: list[dict] = []
    error: str | None = None
    error_code: str | None = None
    retryable: bool = False         # ask again under the same question id
    new_question: bool = False      # only a new question, under a new id, can follow
    help_pages: list[str] | None = None
    downloads: list[str] = []       # links to the files the answer offers
    cut: bool = False               # the answer stopped at the length limit
    message_id: str | None = None   # the question's id in its conversation
    asked_again: bool = False       # the question was already in the conversation


class EstimateRequest(BaseModel):
    file_ids: list[str] = Field(..., description="List of file IDs to estimate credit cost for")


class FileEstimate(BaseModel):
    file_id: str
    filename: str
    pages: int
    credits: int


class EstimateResponse(BaseModel):
    total_credits: int
    files: list[FileEstimate]


class MemoryResponse(BaseModel):
    notes: list[dict]
    kv: dict


class NoteRequest(BaseModel):
    content: str = Field(..., min_length=1, max_length=1000)


class KVRequest(BaseModel):
    key: str = Field(..., min_length=1, max_length=200)
    value: str = Field(..., min_length=0, max_length=1000)


# ── Helpers ───────────────────────────────────────────────────────────────────

def _load_file_http(fid: str, company_id, user_id) -> tuple[bytes, dict]:
    """Wrap load_file with HTTP error mapping."""
    from celerp.ai.files import load_file
    try:
        return load_file(fid, company_id, user_id)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail=t("error.file_not_found"))
    except PermissionError:
        raise HTTPException(status_code=403, detail=t("error.file_not_accessible"))


_TABLE_TYPES = frozenset({"text/csv", XLSX_CONTENT_TYPE})


def _attachment_kinds(file_ids: list[str] | None, company_id, user_id) -> set[str]:
    """Classify attachments as ``document`` (images, PDFs) or ``table`` (CSV, XLSX).

    Every id is loaded first, so a missing or foreign file fails the request
    before anything is stored.
    """
    kinds: set[str] = set()
    for fid in file_ids or []:
        _, meta = _load_file_http(fid, company_id, user_id)
        kinds.add("table" if meta.get("content_type") in _TABLE_TYPES else "document")
    return kinds


def _conflict(code: str, key: str, /) -> HTTPException:
    from celerp.ai.tools import keyed_error
    return HTTPException(status_code=409, detail=keyed_error(code, key))


async def _find_question(session: AsyncSession, conversation_id: uuid.UUID, question_id: uuid.UUID, request):
    """``find_question`` for this send, its id conflict refused as ``operation_conflict``
    and an id that names no question as not found."""
    from celerp.ai.conversations import QuestionIdConflict, QuestionNotFound, find_question
    try:
        return await find_question(session, conversation_id, question_id, request)
    except QuestionIdConflict:
        raise _conflict("operation_conflict", "ai.err_operation_conflict") from None
    except QuestionNotFound:
        await session.commit()      # the job a missing question ended
        raise HTTPException(status_code=404, detail=t("ai.err_question_not_found")) from None


# ── Routes ────────────────────────────────────────────────────────────────────

@router.post("/query", response_model=QueryResponse, openapi_extra=agent_excluded("assistant"))
@_limiter.limit("20/minute")
async def ai_query(
    request: Request,
    body: QueryRequest,
    company_id=Depends(get_current_company_id),
    user=Depends(get_current_user),
    auth: AuthContext = Depends(get_auth_context),
) -> QueryResponse:
    """Run a one-off read-only agent query against live canonical ERP APIs.

    The question runs as a job: its answer when it ends within the synchronous wait,
    else 202 ``{"status": "running", "job_id"}`` and it keeps working in the background.
    The same ``operation_id`` asks it again and returns the answer it already has."""
    import time

    _require_prompt_length(body.query)
    from celerp.ai import jobs
    started = time.monotonic()
    out = await jobs.ask(company_id=company_id, user_id=user.id, query=body.query, file_ids=body.file_ids,
                         job_id=body.operation_id, auth_nonce=auth.snonce, started=started)
    if out["status"] in ("running", "interrupted"):
        return JSONResponse(status_code=202, content={"status": out["status"], "job_id": out["job_id"]})
    if "refusal" in out:
        refusal = out["refusal"]
        raise HTTPException(status_code=refusal["status"], detail=refusal["detail"], headers=refusal["headers"])
    if out["error"]:
        raise HTTPException(status_code=502, detail=out["error"])
    return QueryResponse(
        answer=out["answer"], model_used=out["model_used"],
        tools_called=out["tools_called"], pending_actions=[],
        help_pages=out["help_pages"], downloads=out["downloads"], cut=bool(out.get("cut")),
    )


@router.post("/estimate-credits", response_model=EstimateResponse, openapi_extra=agent_excluded("assistant"))
async def estimate_credits(
    body: EstimateRequest,
    company_id=Depends(get_current_company_id),
    user=Depends(get_current_user),
) -> EstimateResponse:
    """Preview the relay's current per-file credit cost.

    Page counts remain informational; the cloud gateway charges one credit per
    model request/file, so local estimates must not maintain a second pricing
    formula that can drift from the authoritative meter.
    """
    from celerp.ai.page_count import count_pages
    file_estimates: list[FileEstimate] = []
    # Batch execution deduplicates repeated attachment IDs while preserving
    # order, so the estimate must use that same canonical file set.
    for fid in dict.fromkeys(body.file_ids):
        data, meta = _load_file_http(fid, company_id, user.id)
        pages = count_pages(data, meta.get("content_type", "application/octet-stream"))
        file_estimates.append(FileEstimate(
            file_id=fid,
            filename=meta.get("filename", fid),
            pages=pages,
            credits=1,
        ))

    total = len(file_estimates)
    return EstimateResponse(total_credits=total, files=file_estimates)


@router.post("/upload", status_code=201, openapi_extra=agent_excluded("assistant"))
@_limiter.limit("30/minute")
async def ai_upload(
    request: Request,
    files: list[UploadFile] = File(...),
    company_id=Depends(get_current_company_id),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Upload files for AI batch processing. Returns list of file IDs."""
    from celerp.ai.files import keep_uploads
    return {"file_ids": await keep_uploads(session, company_id, user.id, files)}


@router.get("/file/{file_id}", openapi_extra=agent_excluded("assistant"))
async def ai_file(file_id: str, company_id=Depends(get_current_company_id), user=Depends(get_current_user)):
    """Retrieve a previously uploaded file."""
    from celerp.ai.files import upload_dir
    data, meta = _load_file_http(file_id, company_id, user.id)
    bin_path = upload_dir() / f"{file_id}.bin"
    return FileResponse(bin_path, media_type=inert_media_type(meta.get("content_type")))


@router.get("/memory", response_model=MemoryResponse, openapi_extra={"x-celerp-agent": True}, summary="Show the notes and facts the assistant keeps for this company.")
async def get_ai_memory(
    company_id=Depends(get_current_company_id),
    session: AsyncSession = Depends(get_session),
) -> MemoryResponse:
    """Return the per-company AI memory (notes and key-value facts)."""
    from celerp.ai import memory as ai_memory
    mem = await ai_memory.get_memory(session, company_id)
    return MemoryResponse(
        notes=mem.get("notes", []),
        kv=mem.get("kv", {}),
    )


@router.delete("/memory", status_code=204, openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/ai/settings"}, summary="Clear every note and fact the assistant keeps for this company.")
async def clear_ai_memory(
    company_id=Depends(get_current_company_id),
    _: None = require_permission("manage_company_settings"),
    session: AsyncSession = Depends(get_session),
) -> None:
    """Wipe all AI memory for this company."""
    from celerp.ai import memory as ai_memory
    await ai_memory.clear_memory(session, company_id)
    await session.commit()


@router.post("/memory/notes", status_code=201, openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/ai/settings"}, summary="Add a note for the assistant to keep for this company.")
async def add_ai_memory_note(
    body: NoteRequest,
    company_id=Depends(get_current_company_id),
    _: None = require_permission("manage_company_settings"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Append a note to AI memory (max 50 notes, oldest trimmed)."""
    from celerp.ai import memory as ai_memory
    await ai_memory.add_note(session, company_id, body.content)
    await session.commit()
    return {"ok": True}


@router.post("/memory/kv", status_code=201, openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/ai/settings"}, summary="Set a named fact for the assistant to keep for this company.")
async def set_ai_memory_kv(
    body: KVRequest,
    company_id=Depends(get_current_company_id),
    _: None = require_permission("manage_company_settings"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Set a key-value fact in AI memory (max 100 keys)."""
    from celerp.ai import memory as ai_memory
    await ai_memory.set_kv(session, company_id, body.key, body.value)
    await session.commit()
    return {"ok": True}


# ── Quota status (settings_router - no session token required) ────────────────

@settings_router.get("/quota-status", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-any-role": True}, summary="Show how many assistant credits are used and left.")
async def quota_status() -> dict:
    """Return current AI quota usage for the UI badge.

    Returns used/limit/topup/remaining/tier. Never raises: ``{"local": True}``
    when the install has no account, and the ``disconnected`` / ``unknown``
    sentinels unchanged so the page can show those states.
    """
    from celerp.ai.quota import get_quota_status
    status = await get_quota_status()
    if not status:
        return {"local": True}
    if status.get("disconnected") or status.get("unknown"):
        return status
    used = int(status.get("used", 0) or 0)
    legacy_limit = int(status.get("limit", 0) or 0)
    legacy_topup = int(status.get("topup_credits", 0) or 0)
    remaining_raw = status.get("remaining")
    remaining = (
        int(remaining_raw or 0)
        if remaining_raw is not None
        else max(0, legacy_limit + legacy_topup - used)
    )
    return {
        "allowed": bool(status.get("allowed", remaining > 0)),
        "used": used,
        "base_limit": int(status.get("base_limit", legacy_limit) or 0),
        "topup_balance": int(status.get("topup_balance", legacy_topup) or 0),
        "remaining": remaining,
        "resets_at": status.get("resets_at", ""),
        "tier": status.get("tier", ""),
        # Rolling-deploy compatibility for an older UI process.
        "limit": legacy_limit,
        "topup_credits": legacy_topup,
        "instance_id": settings.gateway_instance_id or "",
    }


# ── Conversation schemas ──────────────────────────────────────────────────────

class CreateConversationRequest(BaseModel):
    title: str | None = None


class RenameConversationRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=200)


class ConversationQueryRequest(BaseModel):
    query: str = ""
    file_ids: list[str] | None = None
    document_mode: Literal["chat", "receipts"] = "chat"
    operation_id: uuid.UUID | None = Field(default=None, description=_OPERATION_ID_DESCRIPTION)

    @model_validator(mode="after")
    def _require_query_or_files(self) -> "ConversationQueryRequest":
        if not self.query.strip() and not self.file_ids:
            raise Refused("ai.question_or_file_required")
        return self


class ConfirmActionRequest(BaseModel):
    message_id: uuid.UUID
    tool_call_id: str = Field(..., min_length=1, max_length=128)
    run_again: bool = False         # repeat a change whose outcome is unknown, after its warning


class ConfirmAllRequest(BaseModel):
    message_id: uuid.UUID
    tool_call_ids: list[str] | None = Field(default=None, max_length=200)


class DismissAllRequest(BaseModel):
    message_id: uuid.UUID
    tool_call_ids: list[str] | None = Field(default=None, min_length=1, max_length=200)


class MessageOut(BaseModel):
    id: uuid.UUID
    role: str
    content: str
    model_used: str | None = None
    tools_called: list[str] | None = None
    pending_actions: list[dict] = []
    file_ids: list[str] | None = None
    credits_used: int = 0
    error: bool = False
    error_code: str | None = None
    retryable: bool = False
    new_question: bool = False
    refusal: dict | None = None         # the AI service's refusal, for a refused question
    refusal_status: int | None = None
    help_pages: list[str] | None = None
    downloads: list[str] = []
    cut: bool = False                   # the answer stopped at the length limit
    continuation: bool = False          # the app's own question that carried a request on
    created_at: str

    model_config = {"from_attributes": True}


class BatchJobOut(BaseModel):
    id: uuid.UUID
    conversation_id: uuid.UUID | None = None
    status: str
    total_files: int
    completed_files: int
    failed_files: int
    credits_consumed: int
    files: list[dict]
    retry_failed: dict | None = None
    results: dict | None = None
    error: str | None = None
    proposal_message_id: str | None = None
    created_at: str
    completed_at: str | None = None

    model_config = {"from_attributes": True}


class ConversationOut(BaseModel):
    id: uuid.UUID
    title: str | None
    created_at: str
    updated_at: str
    pending_count: int = 0

    model_config = {"from_attributes": True}


class OlderActions(BaseModel):
    """Where the next older page of messages carrying actions starts (older-actions)."""
    before_at: datetime
    before_id: uuid.UUID


def _older(cursor) -> OlderActions | None:
    return None if cursor is None else OlderActions(before_at=cursor[0], before_id=cursor[1])


class ConversationDetail(ConversationOut):
    messages: list[MessageOut]
    jobs: list[BatchJobOut] = []
    older_actions: OlderActions | None = None


class ActionsPage(BaseModel):
    messages: list[MessageOut]
    older_actions: OlderActions | None = None


def _failure_next(code: str | None) -> dict:
    """What can follow a failed question: asking it again under its id, or a new question."""
    from celerp.ai.service import NEW_QUESTION_ERRORS, RETRYABLE_ERRORS
    return {"retryable": code in RETRYABLE_ERRORS, "new_question": code in NEW_QUESTION_ERRORS}


async def _open_actions(session: AsyncSession, company_id, user_id, msg) -> list[dict]:
    """The message's open proposals, each naming its records for this reader as they stand now."""
    from celerp.ai.conversations import pending_actions
    from celerp.ai.names import named_for_reader
    return await named_for_reader(session, company_id, user_id,
                                  [{**r, "message_id": str(msg.id)} for r in pending_actions(msg.tools_called)])


async def _message_out(session: AsyncSession, company_id, user_id, m) -> MessageOut:
    from celerp.ai.conversations import answer_cut, downloads, help_pages, is_continuation, message_failure, tool_names
    failure = message_failure(m.tools_called) or {}
    return MessageOut(
        id=m.id, role=m.role, content=m.content,
        model_used=m.model_used, tools_called=tool_names(m.tools_called),
        pending_actions=await _open_actions(session, company_id, user_id, m),
        file_ids=m.file_ids, credits_used=m.credits_used,
        error=bool(failure), error_code=failure.get("code"), **_failure_next(failure.get("code")),
        refusal=failure.get("refusal"), refusal_status=failure.get("status"),
        help_pages=help_pages(m.tools_called), downloads=downloads(m.tools_called),
        cut=answer_cut(m.tools_called), continuation=is_continuation(m.tools_called),
        created_at=m.created_at.isoformat(),
    )


async def _answer_response(session: AsyncSession, company_id, user_id, msg, *, question_id: uuid.UUID,
                           asked_again: bool) -> QueryResponse:
    """The response for a stored assistant message: an answer, or the failure it records."""
    from celerp.ai.conversations import answer_cut, downloads, help_pages, message_failure, tool_names
    failure = message_failure(msg.tools_called)
    common = dict(
        model_used=msg.model_used or "", tools_called=tool_names(msg.tools_called),
        message_id=str(question_id), asked_again=asked_again,
    )
    if failure is not None:
        return QueryResponse(
            answer="", error=msg.content, error_code=failure.get("code"),
            **_failure_next(failure.get("code")), **common,
        )
    return QueryResponse(
        answer=msg.content,
        pending_actions=await _open_actions(session, company_id, user_id, msg),
        help_pages=help_pages(msg.tools_called), downloads=downloads(msg.tools_called),
        cut=answer_cut(msg.tools_called), **common,
    )


# A reading job as its user is told it stands: running while its runner holds it,
# interrupted once nobody runs it (Continue sends the rest), else how it ended.
JOB_STATUS = {"running": "running", "unheld": "interrupted"}


def _job_out(job, steps: list) -> BatchJobOut:
    """A reading job as its user sees it; its progress is read from its steps."""
    from celerp.ai import jobs
    done = sum(1 for s in steps if jobs.answered(s))
    return BatchJobOut(
        id=job.id,
        conversation_id=job.conversation_id,
        status=JOB_STATUS.get(jobs.liveness(job), job.status),
        total_files=len(steps),
        completed_files=done,
        failed_files=sum(1 for s in steps if s.state in jobs.RETRYABLE_STEPS),
        credits_consumed=sum(s.credits for s in steps),
        files=[jobs.file_view(s) for s in steps],
        retry_failed=jobs.retry_offer(steps),
        results=job.results,
        error=job.error,
        proposal_message_id=(job.results or {}).get("proposal_message_id"),
        created_at=job.created_at.isoformat(),
        completed_at=job.completed_at.isoformat() if job.completed_at else None,
    )


async def _jobs_out(session: AsyncSession, rows: list) -> list[BatchJobOut]:
    from celerp.ai import jobs
    steps = await jobs.job_steps(session, [job.id for job in rows])
    return [_job_out(job, steps[job.id]) for job in rows]


# ── Conversation endpoints ────────────────────────────────────────────────────

@router.post("/conversations", status_code=201, openapi_extra=agent_excluded("assistant"))
@_limiter.limit("60/minute")
async def create_conv(
    request: Request,
    body: CreateConversationRequest,
    company_id=Depends(get_current_company_id),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> ConversationOut:
    """Create a new conversation."""
    from celerp.ai.conversations import create_conversation
    conv = await create_conversation(session, company_id, user.id, title=body.title)
    await session.commit()
    await session.refresh(conv)
    return ConversationOut(
        id=conv.id, title=conv.title,
        created_at=conv.created_at.isoformat(), updated_at=conv.updated_at.isoformat(),
    )


@router.get("/conversations", openapi_extra={"x-celerp-agent": True}, summary="List the person's assistant conversations, newest first.")
@_limiter.limit("60/minute")
async def list_convs(
    request: Request,
    limit: int = 20,
    offset: int = 0,
    include_protected: bool = False,
    company_id=Depends(get_current_company_id),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> list[ConversationOut]:
    """List conversations, newest first, each with its count of open proposals."""
    from celerp.ai.conversations import list_conversation_history, list_conversations, pending_action_counts
    if include_protected:
        if offset:
            raise HTTPException(status_code=400, detail=t("ai.err_include_protected_requires_offset_0"))
        convs = await list_conversation_history(
            session, company_id, user.id, limit=limit,
        )
    else:
        convs = await list_conversations(
            session, company_id, user.id, limit=limit, offset=offset,
        )
    open_counts = await pending_action_counts(session, [c.id for c in convs])
    return [
        ConversationOut(
            id=c.id, title=c.title,
            created_at=c.created_at.isoformat(), updated_at=c.updated_at.isoformat(),
            pending_count=open_counts.get(c.id, 0),
        )
        for c in convs
    ]


# Confirm card names are read per reader by role (celerp.ai.names), so a kept read
# depends on every permission of the asker.
@router.get("/conversations/{conversation_id}", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-result-permissions": "*"}, summary="Show one assistant conversation with its messages.")
async def get_conv(
    conversation_id: uuid.UUID,
    company_id=Depends(get_current_company_id),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> ConversationDetail:
    """Get a conversation with its messages and the reading jobs started from it."""
    from celerp.ai import jobs
    from celerp.ai.conversations import get_conversation, get_messages
    conv = await get_conversation(session, conversation_id, company_id, user.id)
    if conv is None:
        raise HTTPException(status_code=404, detail=t("ai.err_conversation_not_found"))
    msgs, older = await get_messages(session, conversation_id)
    rows = await jobs.conversation_jobs(session, conversation_id, company_id=company_id, user_id=user.id,
                                        shape="documents")
    return ConversationDetail(
        id=conv.id, title=conv.title,
        created_at=conv.created_at.isoformat(), updated_at=conv.updated_at.isoformat(),
        messages=[await _message_out(session, company_id, user.id, m) for m in msgs],
        jobs=await _jobs_out(session, rows),
        older_actions=_older(older),
    )


@router.get("/conversations/{conversation_id}/older-actions", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-result-permissions": "*"}, summary="Show the next page of older messages in an assistant conversation that still carry actions.")
async def get_older_actions(
    conversation_id: uuid.UUID,
    before_at: AwareDatetime,
    before_id: uuid.UUID,
    company_id=Depends(get_current_company_id),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> ActionsPage:
    """The messages older than the cursor a conversation read or the previous page gave
    (older_actions) that still carry an action awaiting the user or being run, a page at a
    time, with the cursor of the next older page."""
    from celerp.ai.conversations import get_conversation, protected_before
    if await get_conversation(session, conversation_id, company_id, user.id) is None:
        raise HTTPException(status_code=404, detail=t("ai.err_conversation_not_found"))
    page, older = await protected_before(session, conversation_id, (before_at, before_id))
    return ActionsPage(messages=[await _message_out(session, company_id, user.id, m) for m in page],
                       older_actions=_older(older))


@router.delete("/conversations/{conversation_id}", status_code=204, openapi_extra=agent_excluded("assistant"))
@_limiter.limit("60/minute")
async def delete_conv(
    request: Request,
    conversation_id: uuid.UUID,
    company_id=Depends(get_current_company_id),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> None:
    """Delete a conversation and all its messages; its open jobs end as stopped. Refused
    while a job runs in it."""
    from celerp.ai.conversations import ConversationBusy, delete_conversation
    try:
        found = await delete_conversation(session, conversation_id, company_id, user.id)
    except ConversationBusy:
        raise _conflict("conversation_busy", "ai.err_conversation_busy") from None
    if not found:
        raise HTTPException(status_code=404, detail=t("ai.err_conversation_not_found"))
    await session.commit()


@router.patch("/conversations/{conversation_id}", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/ai/conversations"}, summary="Rename an assistant conversation.")
@_limiter.limit("60/minute")
async def rename_conv(
    request: Request,
    conversation_id: uuid.UUID,
    body: RenameConversationRequest,
    company_id=Depends(get_current_company_id),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> ConversationOut:
    """Rename a conversation."""
    from celerp.ai.conversations import rename_conversation
    conv = await rename_conversation(session, conversation_id, company_id, user.id, body.title)
    if conv is None:
        raise HTTPException(status_code=404, detail=t("ai.err_conversation_not_found"))
    await session.commit()
    await session.refresh(conv)
    return ConversationOut(
        id=conv.id, title=conv.title,
        created_at=conv.created_at.isoformat(), updated_at=conv.updated_at.isoformat(),
    )


@router.post("/conversations/{conversation_id}/query", openapi_extra=agent_excluded("assistant"))
@_limiter.limit("20/minute")
async def query_in_conversation(
    request: Request,
    conversation_id: uuid.UUID,
    body: ConversationQueryRequest,
    company_id=Depends(get_current_company_id),
    user=Depends(get_current_user),
    auth: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_session),
):
    """Ask the assistant within a conversation.

    Every send that is not answered yet returns 202 ``{job_id, message_id}`` and runs
    as a job: a question (images and PDFs included) runs the agent, polled at
    ``GET .../questions/{message_id}``; receipt extraction is an explicit
    ``document_mode=receipts`` reading job. Reads execute against the app the user
    sees and changes come back as pending actions to confirm. A failed or refused
    run is stored as an assistant message so the thread keeps its history.

    ``operation_id`` names the question and becomes the id of its user message; it
    is never replaced. Sent again with the same text and files it never adds a new
    question: a question that already has an answer returns it, and the latest one
    whose run failed or was interrupted runs again from the steps that ended, charged
    at most once in all. Sent again while its job runs, it is refused as in progress.
    An id that names another question, or one that can no longer be asked, is refused as
    ``operation_conflict``: a new question needs a new id.
    """
    _require_prompt_length(body.query)
    from sqlalchemy.exc import IntegrityError

    from celerp.ai import jobs
    from celerp.ai.batch import create_batch_job
    from celerp.ai.conversations import add_message, get_conversation
    await jobs.lock_for_ai(session, company_id)
    conv = await get_conversation(session, conversation_id, company_id, user.id)
    if conv is None:
        raise HTTPException(status_code=404, detail=t("ai.err_conversation_not_found"))

    kinds = _attachment_kinds(body.file_ids, company_id, user.id)
    if body.document_mode == "receipts" and (not body.file_ids or kinds != {"document"}):
        raise HTTPException(status_code=400, detail=t("ai.err_receipt_type"))

    # A caller that sends no id gets a new question; it is not promised a single charge.
    question_id = body.operation_id or uuid.uuid4()
    receipts = body.document_mode == "receipts"
    request = (jobs.JobRequest(company_id=company_id, user_id=user.id, kind="documents",
                               conversation_id=conversation_id, query=body.query, file_ids=tuple(body.file_ids or ()))
               if receipts else jobs.JobRequest.question(company_id=company_id, user_id=user.id, query=body.query,
                                                          file_ids=body.file_ids, conversation_id=conversation_id))
    job, asked, answered = await _find_question(session, conversation_id, question_id, request)

    if receipts:
        # A reading job takes its question's id, so sending the question again
        # returns the job already started for it.
        if job is None:
            try:
                await add_message(session, conversation_id, "user", body.query,
                                  file_ids=body.file_ids, message_id=question_id)
                job = await create_batch_job(
                    session, company_id, user.id, body.query, body.file_ids or [],
                    conversation_id=conversation_id, job_id=question_id,
                )
                await session.commit()
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=refusal_detail(exc))
            except IntegrityError:
                await session.rollback()
                raise _conflict("question_in_progress", "ai.err_question_in_progress")
            await session.refresh(job)
            jobs.start_job(job.id)
        return JSONResponse(
            status_code=202,
            content={"job_id": str(job.id), "message_id": str(question_id), "asked_again": asked is not None},
        )

    if answered is not None:
        return await _answer_response(session, company_id, user.id, answered, question_id=question_id, asked_again=True)
    try:
        if asked is None:
            await add_message(session, conversation_id, "user", body.query,
                              file_ids=body.file_ids, message_id=question_id)
        reopened = True
        if job is None:
            session.add(jobs.question_job(job_id=question_id, request=request, auth_nonce=auth.snonce))
        else:
            reopened = await jobs.reopen_question(session, question_id, auth.snonce)
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise _conflict("question_in_progress", "ai.err_question_in_progress")
    if not reopened:
        # A runner holds it, or answered it after this send read the thread: that
        # answer, never a second run. Or the conversation was deleted meanwhile.
        await session.refresh(job)
        if job.conversation_id is None:
            raise HTTPException(status_code=404, detail=t("ai.err_conversation_not_found"))
        if jobs.outcome(job) != "completed":
            raise _conflict("question_in_progress", "ai.err_question_in_progress")
        answer = await jobs.answer_message(session, job)
        if answer is None:
            raise HTTPException(status_code=404, detail=t("ai.err_question_not_found"))
        return await _answer_response(session, company_id, user.id, answer, question_id=question_id, asked_again=True)
    jobs.start_job(question_id)
    return JSONResponse(
        status_code=202,
        content={"job_id": str(question_id), "message_id": str(question_id), "asked_again": asked is not None},
    )


@router.get("/conversations/{conversation_id}/questions/{question_id}", openapi_extra=agent_excluded("assistant"))
async def question_state(
    conversation_id: uuid.UUID,
    question_id: uuid.UUID,
    company_id=Depends(get_current_company_id),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    """Where a question of the conversation stands: ``running`` (with what it waits
    for, or that it was moved to the background), ``answered`` or ``failed`` with its
    assistant message, or ``interrupted`` (a restart ended it; asking again under its
    id resumes it). ``asked`` is the question's own message, so it can be asked again."""
    from celerp.ai import jobs
    from celerp.ai.conversations import get_conversation
    if await get_conversation(session, conversation_id, company_id, user.id) is None:
        raise HTTPException(status_code=404, detail=t("ai.err_conversation_not_found"))
    stored = await jobs.stored_question_state(session, question_id, company_id=company_id, user_id=user.id,
                                              conversation_id=conversation_id)
    if stored is None:
        raise HTTPException(status_code=404, detail=t("ai.err_question_not_found"))
    held = stored["state"] == "running"
    waiting = jobs.waiting_for(question_id) if held else None
    notice = None
    if waiting:
        notice = t(f"ai.waiting_{waiting}")
    elif held and stored["promoted"]:
        notice = t("ai.question_promoted")
    message = stored["message"]
    return {
        "asked": (await _message_out(session, company_id, user.id, stored["asked"])).model_dump(mode="json"),
        "state": "running" if held else stored["state"], "promoted": stored["promoted"], "waiting": waiting,
        "notice": notice, "message": None if held or message is None else (
            await _message_out(session, company_id, user.id, message)).model_dump(mode="json"),
    }


def _resolve_action_arguments(records: list, record: dict) -> tuple[dict | None, dict | None]:
    """Resolve server-authored action-result bindings into a fresh arguments dict.

    Bindings are never model-controlled. A dependent action stays pending until each
    source action has completed and persisted the requested result key; until then the
    error says why.
    """
    from celerp.ai.tools import keyed_error
    arguments = copy.deepcopy(record.get("arguments") or {})
    by_id = {r.get("id"): r for r in records if isinstance(r, dict) and r.get("id")}
    for binding in record.get("bindings") or []:
        if not isinstance(binding, dict):
            return None, keyed_error("action_dependency_not_ready", "ai.action_dependency_invalid")
        source = by_id.get(binding.get("source_action_id"))
        key = binding.get("source_result_key")
        path = binding.get("target_path")
        if not isinstance(source, dict):
            return None, keyed_error("action_dependency_not_ready", "ai.action_dependency_invalid")
        if source.get("status") in {"dismissed", "failed"}:
            return None, keyed_error("action_dependency_not_ready", "ai.action_dependency_not_applied")
        if source.get("status") != "completed":
            return None, keyed_error("action_dependency_not_ready", "ai.action_dependency_confirm_first")
        summary = source.get("result_summary")
        if not isinstance(summary, dict) or key not in summary:
            return None, keyed_error("action_dependency_not_ready", "ai.action_dependency_no_result")
        if not isinstance(path, list) or not path or not all(isinstance(p, str) and p for p in path):
            return None, keyed_error("action_dependency_not_ready", "ai.action_dependency_invalid_target")
        target = arguments
        for part in path[:-1]:
            child = target.get(part)
            if not isinstance(child, dict):
                child = {}
                target[part] = child
            target = child
        target[path[-1]] = summary[key]
    return arguments, None


async def _resolved_action_arguments(
    session: AsyncSession, *, conversation_id: uuid.UUID, message_id: uuid.UUID,
    tool_call_id: str, company_id, user_id,
) -> tuple[dict | None, dict | None, dict | None]:
    """Return resolved arguments, or an action-style dependency error.

    This runs before the claim so an unmet dependency never consumes or fails the
    dependent proposal. Ownership is checked through the conversation itself.
    """
    from celerp.ai.conversations import get_conversation, get_message
    from celerp.ai.tools import keyed_error
    conv = await get_conversation(session, conversation_id, company_id, user_id)
    if conv is None:
        return None, keyed_error("action_not_pending", "ai.action_not_pending"), None
    msg = await get_message(session, message_id, conversation_id)
    if msg is None or not msg.tools_called:
        return None, keyed_error("action_not_pending", "ai.action_not_pending"), None
    record = next((r for r in msg.tools_called if isinstance(r, dict) and r.get("id") == tool_call_id), None)
    if record is None:
        return None, keyed_error("action_not_pending", "ai.action_not_pending"), None
    arguments, error = _resolve_action_arguments(msg.tools_called, record)
    if error:
        return None, error, record
    return arguments, None, record


def _confirmed_action_identity(message_id: uuid.UUID, tool_call_id: str) -> str:
    """Stable mutation identity scoped to the persisted proposal message.

    Provider tool-call ids are correlation ids, not a company-wide uniqueness
    guarantee. Namespacing them here keeps retries stable without allowing an
    unrelated conversation to collide in the canonical event ledger.
    """
    return f"{message_id}:{tool_call_id}"


async def _attach_confirmed_bill_receipt(
    session: AsyncSession, *, company_id, user_id,
    message_id: uuid.UUID, record: dict, result: dict,
) -> None:
    """Keep the source receipt on its confirmed bill through ordinary file attachment."""
    from celerp.ai.files import load_file
    from celerp.events.engine import find_event_by_idempotency
    from celerp.services.attachments import attach_file, storing
    from celerp.services.company_lock import lock_projections

    data = result.get("data")
    doc_id = data.get("id") if isinstance(data, dict) else None
    if not isinstance(doc_id, str) or not doc_id.startswith("doc:"):
        raise ValueError("Confirmed bill returned no document identity")
    source_id = record.get("file_id")
    if not isinstance(source_id, str):
        raise ValueError("Confirmed bill has no source receipt")
    operation = f"ai-receipt:{message_id}:{record['id']}"
    idem = f"ai:receipt:{uuid.uuid5(uuid.NAMESPACE_URL, operation)}"
    replay = await find_event_by_idempotency(session, company_id, idem)
    if replay is not None:
        if replay.event_type != "doc.file_attached" or replay.entity_id != doc_id:
            raise ValueError("Receipt identity was already used for another document")
        return
    content, source = load_file(source_id, company_id, user_id)
    mime = str(source.get("content_type") or "")
    filename = source.get("filename") or "Receipt"
    stable_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{company_id}:{operation}"))
    async with storing(session, company_id) as files:
        meta = await files.file(content, filename, mime, att_id=stable_id)
        # Read under the company lock after storing, so a bill deleted meanwhile, or a
        # user who has lost access, leaves no file behind.
        original = (await lock_projections(session, company_id, [doc_id])).get(doc_id)
        if original is None or original.entity_type != "doc" or original.state.get("doc_type") != "bill":
            raise ValueError("Confirmed bill is no longer available")
        await attach_file(
            session, company_id, "doc", doc_id, meta, user_id,
            source="api", idempotency_key=idem, document_tag="receipt",
        )


async def _run_confirmed_action(
    request: Request,
    session: AsyncSession,
    capabilities: dict,
    *,
    conversation_id: uuid.UUID,
    message_id: uuid.UUID,
    tool_call_id: str,
    company_id,
    user_id,
    company_settings: dict,
    run_again: bool = False,
) -> dict:
    """Claim, execute and finalize one pending action; never raises for action state.

    The action is claimed under a row lock and committed before execution. A
    crash/transport ambiguity on a keyed tool becomes retryable; the retry reuses the
    immutable tool-call id and so the canonical key. On an unkeyed tool it becomes
    unknown and runs again only when the confirm carries run_again.
    The capability re-enters the app with the user's bearer token, so the target
    route enforces every module permission.
    """
    from celerp.ai.conversations import (
        ActionOutcomeUnknown, claim_tool_call, finalize_tool_call, outcome_unknown_error,
    )
    from celerp.ai.tools import keyed_error
    resolved_arguments, dependency_error, dependency_record = await _resolved_action_arguments(
        session, conversation_id=conversation_id, message_id=message_id,
        tool_call_id=tool_call_id, company_id=company_id, user_id=user_id,
    )
    if dependency_error is not None:
        outcome = {
            "tool_call_id": tool_call_id,
            "name": (dependency_record or {}).get("name"),
            "title": (dependency_record or {}).get("title") or (dependency_record or {}).get("name"),
            "ok": False, "status": 409, "data": None,
            "error": dependency_error,
        }
        if dependency_error.get("code") == "action_dependency_not_ready":
            outcome["action_status"] = "pending"
        return outcome
    # Held to the rule it was proposed under, before the claim, so the card stays pending
    # and confirms once the currency is set.
    from celerp.ai.service import books_currency_refusal
    refused = books_currency_refusal(capabilities.get(dependency_record["name"]), company_settings)
    if refused is not None:
        return {"tool_call_id": tool_call_id, "name": dependency_record["name"],
                "title": dependency_record.get("title") or dependency_record["name"],
                "ok": False, "status": 409, "action_status": "pending", "data": None,
                "error": refused["error"]}

    try:
        record = await claim_tool_call(
            session,
            conversation_id=conversation_id,
            message_id=message_id,
            tool_call_id=tool_call_id,
            company_id=company_id,
            user_id=user_id,
            run_again=run_again,
        )
    except ActionOutcomeUnknown as exc:
        await session.commit()      # nothing changed; releases the row lock
        return {
            "tool_call_id": tool_call_id, "name": exc.record.get("name"),
            "title": exc.record.get("title") or exc.record.get("name"),
            "ok": False, "status": 409, "action_status": "unknown", "data": None,
            "error": outcome_unknown_error(exc.record),
        }
    if record is None:
        return {
            "tool_call_id": tool_call_id, "ok": False, "status": 409, "data": None,
            "error": keyed_error("action_not_pending", "ai.action_not_pending"),
        }
    await session.commit()

    capability = capabilities.get(record["name"])
    if capability is None:
        unavailable = keyed_error("capability_unavailable", "ai.action_unavailable")
        await finalize_tool_call(
            session, message_id=message_id, tool_call_id=tool_call_id,
            status="failed", result=None, error=unavailable,
        )
        await session.commit()
        return {
            "tool_call_id": tool_call_id, "ok": False, "status": 409, "data": None,
            "error": unavailable,
        }

    identity = _confirmed_action_identity(message_id, record["id"])
    keyed = record.get("keyed") is True
    outcomes = None
    if record.get("for_each"):
        result, outcomes = await _run_for_each(
            request, session, capability, resolved_arguments or {}, identity, record.get("outcomes"),
            keyed=keyed, company_id=company_id, user_id=user_id, message_id=message_id,
            tool_call_id=tool_call_id)
        action_status = result["action_status"]
    else:
        result = await _execute(request, capability, resolved_arguments or {}, identity,
                                company_id=company_id, user_id=user_id)
        if result["ok"] and record["name"] == _DOCS_CREATE and record.get("file_id"):
            try:
                await _attach_confirmed_bill_receipt(
                    session, company_id=company_id, user_id=user_id,
                    message_id=message_id, record=record, result=result,
                )
            except Exception:
                result = {
                    "ok": False, "status": 503, "data": None,
                    "error": keyed_error("receipt_attachment_pending", "ai.action_receipt_not_attached"),
                }
        action_status = _action_status(result, keyed)
    action_error = (outcome_unknown_error(record) if action_status == "unknown"
                    else _action_error(result))
    shown_once = result.get("shown_once")
    await finalize_tool_call(
        session, message_id=message_id, tool_call_id=tool_call_id,
        status=action_status, result=result, error=action_error, outcomes=outcomes,
        kept={field: SHOWN_ONCE for field in shown_once} if shown_once else None,
    )
    await session.commit()
    outcome = {
        "tool_call_id": tool_call_id,
        "name": record["name"],
        "title": record.get("title") or record["name"],
        "ok": result["ok"],
        "status": result["status"],
        "action_status": action_status,
        "data": result.get("data"),
        "error": action_error,
    }
    if shown_once:
        # Only the person who confirmed sees it, once; every stored copy holds SHOWN_ONCE.
        outcome["shown_once"] = shown_once
    return outcome


async def _execute(request: Request, capability: dict, arguments: dict, identity: str, *,
                   company_id, user_id) -> dict:
    """One run of a confirmed change under the user's own token."""
    from celerp.ai import tools as ai_tools
    from celerp.ai.files import load_file
    return await ai_tools.execute_agent_capability(
        request.app,
        request.headers.get("authorization", ""),
        capability,
        arguments,
        identity,
        load_file=lambda file_id: load_file(file_id, company_id, user_id),
    )


async def _run_for_each(request: Request, session: AsyncSession, capability: dict, arguments: dict, identity: str,
                        earlier: list | None, *, keyed: bool, company_id, user_id, message_id,
                        tool_call_id: str) -> tuple[dict, list[dict]]:
    """Run one propose_for_each card: the tool once per record, each under its own key.
    Records are independent, so one refusal never stops the others. Each record's outcome
    is stored before and after it runs, so a run that stops leaves only the record in
    flight open: a record that completed or failed is never run again."""
    from celerp.ai.conversations import note_outcomes

    async def note() -> None:
        await note_outcomes(session, message_id=message_id, tool_call_id=tool_call_id, outcomes=outcomes)
        await session.commit()

    records = arguments.get("records") or []
    outcomes = [dict(o) for o in (earlier or [])] + [{} for _ in range(len(records) - len(earlier or []))]
    for index, one in enumerate(records):
        if outcomes[index].get("status") in {"completed", "failed"}:
            continue
        outcomes[index] = {"status": "executing"}
        await note()
        result = await _execute(request, capability, one if isinstance(one, dict) else {},
                                f"{identity}:{index}", company_id=company_id, user_id=user_id)
        status = _action_status(result, keyed)
        outcomes[index] = {"status": status, "http_status": result.get("status")}
        if status == "failed":
            outcomes[index]["error"] = _action_error(result)
        await note()
    statuses = {o.get("status") for o in outcomes}
    action_status = next((s for s in ("unknown", "retryable", "failed") if s in statuses), "completed")
    done = action_status == "completed"
    return ({"ok": done, "status": 200 if done else 207, "action_status": action_status,
             "data": {"outcomes": outcomes}}, outcomes)


def _action_status(result: dict, keyed: bool) -> str:
    """completed, failed, or for an answer that never came: retryable when the route looks
    up the card's key (the retry answers the first result), otherwise unknown."""
    if result["ok"]:
        return "completed"
    if _retryable_action_result(result):
        return "retryable" if keyed else "unknown"
    return "failed"


def _retryable_action_result(result: dict) -> bool:
    """True only when execution did not produce a definitive business response."""
    try:
        status = int(result.get("status") or 0)
    except (TypeError, ValueError):
        status = 0
    if status == 0:
        # The executor's own refusal (a missing file, a bad argument) came before anything
        # was sent; only a timeout or an answer that never came leaves the outcome open.
        code = (result.get("error") or {}).get("code")
        return code in (None, "capability_timeout")
    return status in {408, 425, 429} or status >= 500


def _action_error(result: dict) -> dict | None:
    """Why a confirmed action failed: the executor's own keyed error, or the rejecting
    route's refusal kept whole (code, message, message_key, params, errors), which the
    routes the AI calls key where they raise it (or translate there, kept as written).
    Field validation gets its catalog text, a 401 (the session, not the request) reads
    as signed out, as a read's does (jobs.caller_refusal),
    and a reply no text explains (none, or a bare code) reads as the keyed request
    failure, so the reply always says the reason in the reader's language."""
    from celerp.ai.tools import keyed_error
    if result.get("ok"):
        return None
    if result.get("error"):
        return result["error"]
    if result.get("status") == 401:
        return keyed_error("session_expired", "error.session_expired")
    data = result.get("data")
    detail = data.get("detail") if isinstance(data, dict) else None
    if isinstance(detail, dict) and (detail.get("message_key") or detail.get("errors")):
        return {"code": detail.get("code") or "route_error", **detail}
    if isinstance(detail, list):
        return keyed_error("invalid_arguments", "ai.err_invalid_arguments",
                           "; ".join(str(e.get("msg") if isinstance(e, dict) else e) for e in detail))
    if isinstance(detail, str) and detail:
        return {"code": "route_error", "message": detail}
    code = detail.get("code") if isinstance(detail, dict) else None
    return keyed_error(code or "route_error", "ai.action_request_failed", status=result.get("status"))


_ACTION_STATE_CODES = frozenset({"action_not_pending", "capability_unavailable", "action_outcome_unknown"})
_CONTINUE_QUESTION = "Continue the request with these results."


async def _continue_request(session: AsyncSession, *, conversation_id: uuid.UUID, message_id: uuid.UUID,
                            company_id, user_id, auth: AuthContext) -> str | None:
    """Carry the request on once its cards are answered: when the message has no action
    left open or running and at least one change completed, the same question job an ask
    starts runs with the outcomes in its history. It only reads or proposes; every change
    is still a card. Nothing continues when every card was dismissed or failed. The job
    is claimed once per message, so a later completer or a retry gets the same job id."""
    from celerp.ai import jobs
    from celerp.ai.conversations import CONTINUATION, add_message, claim_continuation
    question_id = uuid.uuid4()
    claimed = await claim_continuation(session, conversation_id=conversation_id, message_id=message_id,
                                       company_id=company_id, user_id=user_id, job_id=question_id)
    if claimed is None or not claimed[1]:
        await session.commit()  # releases the locks the claim took
        return claimed[0] if claimed else None
    request = jobs.JobRequest.question(company_id=company_id, user_id=user_id, query=_CONTINUE_QUESTION,
                                       file_ids=None, conversation_id=conversation_id)
    await add_message(session, conversation_id, "user", _CONTINUE_QUESTION, message_id=question_id,
                      tools_called=[CONTINUATION])
    session.add(jobs.question_job(job_id=question_id, request=request, auth_nonce=auth.snonce))
    await session.commit()
    jobs.start_job(question_id)
    return str(question_id)


@router.post("/conversations/{conversation_id}/confirm", openapi_extra=agent_excluded("assistant"))
@_limiter.limit("60/minute")
async def confirm_action(
    request: Request,
    conversation_id: uuid.UUID,
    body: ConfirmActionRequest,
    company_id=Depends(get_current_company_id),
    user=Depends(get_current_user),
    role: str = Depends(get_current_role),
    company_settings: dict = Depends(get_current_company_settings),
    auth: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Execute one pending action the user has confirmed.

    ``run_again`` repeats a change whose outcome is unknown, after the card's warning.
    When it was the message's last open action, the request carries on as a job
    (``continued_job_id``). An action that is no longer pending, whose outcome is
    unknown (without ``run_again``), whose outcome is known (with ``run_again``), or whose
    module is not enabled, is 409.
    """
    # The action run may roll the session back, which expires the user row: read its id once.
    user_id = user.id
    from celerp.ai.tools import compile_agent_capabilities, gates_of_caller
    outcome = await _run_confirmed_action(
        request, session, compile_agent_capabilities(
        request.app, company_settings, role, caller_gates=await gates_of_caller(session, user_id, role)),
        conversation_id=conversation_id, message_id=body.message_id,
        tool_call_id=body.tool_call_id, company_id=company_id, user_id=user_id,
        company_settings=company_settings, run_again=body.run_again,
    )
    error = outcome.get("error") or {}
    # A refused claim is 409; a run that just ended unknown is the card's outcome (200).
    if outcome.get("status") == 409 and error.get("code") in _ACTION_STATE_CODES:
        raise HTTPException(status_code=409, detail=error)
    outcome["continued_job_id"] = await _continue_request(
        session, conversation_id=conversation_id, message_id=body.message_id,
        company_id=company_id, user_id=user_id, auth=auth)
    return outcome


@router.post("/conversations/{conversation_id}/dismiss", openapi_extra=agent_excluded("assistant"))
@_limiter.limit("60/minute")
async def dismiss_action(
    request: Request,
    conversation_id: uuid.UUID,
    body: ConfirmActionRequest,
    company_id=Depends(get_current_company_id),
    user=Depends(get_current_user),
    auth: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Persist dismissal of one proposal so it stays gone after reload; when another
    card of the message completed, the request carries on (``continued_job_id``)."""
    from celerp.ai.conversations import dismiss_tool_call
    user_id = user.id
    dismissed = await dismiss_tool_call(
        session, conversation_id=conversation_id, message_id=body.message_id,
        tool_call_id=body.tool_call_id, company_id=company_id, user_id=user_id,
    )
    if not dismissed:
        raise _conflict("action_not_pending", "ai.action_not_pending")
    await session.commit()
    continued = await _continue_request(
        session, conversation_id=conversation_id, message_id=body.message_id,
        company_id=company_id, user_id=user_id, auth=auth)
    return {"dismissed": True, "tool_call_id": body.tool_call_id, "continued_job_id": continued}


@router.post("/conversations/{conversation_id}/dismiss-all", openapi_extra=agent_excluded("assistant"))
@_limiter.limit("60/minute")
async def dismiss_all(
    request: Request,
    conversation_id: uuid.UUID,
    body: DismissAllRequest,
    company_id=Depends(get_current_company_id),
    user=Depends(get_current_user),
    auth: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Persist dismissal of a selected proposal set (every open one without
    ``tool_call_ids``) under one message-row lock."""
    from celerp.ai.conversations import dismiss_tool_calls, get_message, pending_actions
    ids = body.tool_call_ids
    if ids is None:
        msg = await get_message(session, body.message_id, conversation_id)
        ids = [r["id"] for r in pending_actions(msg.tools_called if msg else None)]
    dismissed = await dismiss_tool_calls(
        session, conversation_id=conversation_id, message_id=body.message_id,
        tool_call_ids=ids, company_id=company_id, user_id=user.id,
    )
    await session.commit()
    continued = await _continue_request(
        session, conversation_id=conversation_id, message_id=body.message_id,
        company_id=company_id, user_id=user.id, auth=auth) if dismissed else None
    return {"dismissed": dismissed, "continued_job_id": continued}


def _selected_action_ids(records: list[dict], selection: list[str] | None) -> list[str]:
    """The action ids one confirm-all call runs, in proposal order.

    Without a selection every pending action runs. With one, the pending
    actions it names run first in proposal order, then any selected id that is
    not pending, so its row reports ``action_not_pending`` instead of vanishing.
    An empty result means nothing selected is pending.
    """
    # records comes from pending_actions(): fresh proposals and keyed retryable claims,
    # which are treated like pending ones because their retry reuses the canonical key.
    # Unknown records are skipped and reported: confirm-all never re-runs an unknown outcome.
    pending = [r["id"] for r in records]
    if selection is None:
        return pending
    wanted = list(dict.fromkeys(selection))
    chosen = [i for i in pending if i in wanted]
    if not chosen:
        return []
    return chosen + [i for i in wanted if i not in pending]


def _action_groups(records: list[dict]) -> dict[str, int]:
    """Group of each action, in proposal order: two actions share a group when they name
    the same record (a path value) or the later one says ``after_previous``."""
    group_of: dict[str, int] = {}
    by_value: dict[str, int] = {}
    merged: dict[int, int] = {}

    def root(group: int) -> int:
        while merged.get(group, group) != group:
            group = merged[group]
        return group

    previous: str | None = None
    for index, record in enumerate(records):
        arguments = record.get("arguments") or {}
        joined = {root(by_value[v]) for v in _target_values(arguments) if v in by_value}
        if arguments.get("after_previous") is True and previous is not None:
            joined.add(root(group_of[previous]))
        group = min(joined) if joined else index
        for other in joined:
            merged[other] = group
        for value in _target_values(arguments):
            by_value[value] = group
        group_of[record["id"]] = group
        previous = record["id"]
    return {action_id: root(group) for action_id, group in group_of.items()}


def _target_values(arguments: dict) -> set[str]:
    path = arguments.get("path")
    return {str(v) for v in path.values() if v not in (None, "")} if isinstance(path, dict) else set()


@router.post("/conversations/{conversation_id}/confirm-all", openapi_extra=agent_excluded("assistant"))
@_limiter.limit("5/minute")
async def confirm_all(
    request: Request,
    conversation_id: uuid.UUID,
    body: ConfirmAllRequest,
    company_id=Depends(get_current_company_id),
    user=Depends(get_current_user),
    role: str = Depends(get_current_role),
    company_settings: dict = Depends(get_current_company_settings),
    auth: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Execute the pending actions on one message, in the order they were proposed.

    ``tool_call_ids`` narrows the run to a selection; without it every pending
    action runs. Each action is claimed and finalized on its own, so one
    failure never rolls back the others; the reply lists the outcome per action.
    At the first failure in a group of dependent actions (same record, or
    ``after_previous``) the rest of that group stays pending with the reason; other
    groups keep running. An unknown outcome never runs and counts as a failure.
    """
    # The action run may roll the session back, which expires the user row: read its id once.
    user_id = user.id
    from celerp.ai.conversations import get_conversation, get_message, note_pending, pending_actions
    from celerp.ai.tools import compile_agent_capabilities, gates_of_caller, keyed_error
    conv = await get_conversation(session, conversation_id, company_id, user_id)
    if conv is None:
        raise HTTPException(status_code=404, detail=t("ai.err_conversation_not_found"))
    msg = await get_message(session, body.message_id, conversation_id)
    if msg is None:
        raise HTTPException(status_code=404, detail=t("ai.err_message_not_found"))
    open_records = pending_actions(msg.tools_called)
    ids = _selected_action_ids(open_records, body.tool_call_ids)
    if not ids:
        raise _conflict("action_not_pending", "ai.action_none_pending")
    groups = _action_groups(open_records)

    capabilities = compile_agent_capabilities(
        request.app, company_settings, role, caller_gates=await gates_of_caller(session, user_id, role))
    results = []
    stopped: dict[int, str] = {}
    for tool_call_id in ids:
        group = groups.get(tool_call_id)
        if group in stopped:
            reason = keyed_error("not_run_dependent", "ai.not_run_dependent", title=stopped[group])
            await note_pending(session, message_id=body.message_id, tool_call_id=tool_call_id, error=reason)
            await session.commit()
            record = next(r for r in open_records if r["id"] == tool_call_id)
            results.append({"tool_call_id": tool_call_id, "name": record.get("name"),
                            "title": record.get("title") or record.get("name"), "ok": False,
                            "status": 409, "action_status": "pending", "data": None, "error": reason})
            continue
        outcome = await _run_confirmed_action(
            request, session, capabilities,
            conversation_id=conversation_id, message_id=body.message_id,
            tool_call_id=tool_call_id, company_id=company_id, user_id=user_id,
            company_settings=company_settings,
        )
        results.append(outcome)
        if not outcome["ok"] and group is not None:
            stopped[group] = read_kept(outcome.get("title")) or outcome.get("name") or tool_call_id
    completed = sum(1 for r in results if r["ok"])
    attention = sum(
        1 for r in results
        if not r["ok"] and r.get("action_status") in {"pending", "retryable", "unknown"}
    )
    failed = len(results) - completed - attention
    continued = await _continue_request(
        session, conversation_id=conversation_id, message_id=body.message_id,
        company_id=company_id, user_id=user_id, auth=auth)
    return {
        "results": results, "completed": completed,
        "failed": failed, "attention": attention, "continued_job_id": continued,
    }


# ── Bill proposals from a reading job ─────────────────────────────────────────
#
# Every lookup and every proposed change goes through the compiled capabilities,
# the same routes the agent and the confirm button use, so module permissions
# and idempotency apply exactly as they do for a typed question.

_BILL_KINDS = frozenset({"receipt", "invoice"})
_CONTACTS_LIST = "list_contacts_crm_contacts_get"
_CONTACTS_CREATE = "create_contact_crm_contacts_post"
_ITEMS_LIST = "list_items_items_get"
_DOCS_CREATE = "create_doc_docs_post"


def _num(value) -> float | None:
    """A number from an extracted value, or None when it is not numeric. A figure the model wrote
    as text is read as money text (money.money_number: comma grouping in threes, point decimal),
    so "12,50" is no number rather than 1250; it is kept as written (money.typed_float): a figure
    no float keeps exactly is refused naming it."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        number = money_number(value)
        return None if number is None else typed_float(str(number))
    try:
        to_float(value)
    except (TypeError, ValueError):
        return None
    return typed_float(str(value))


def _iso_date(value) -> str | None:
    """An ISO calendar date from an extracted value, or None."""
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value.strip()[:10]).isoformat()
    except ValueError:
        return None


def _same_text(a, b: str) -> bool:
    return str(a or "").strip().casefold() == b.strip().casefold()


def _proposal_record(capability: dict, arguments: dict, *, title: str, warnings: list[str],
                     file_id: str, now: datetime, bindings: list[dict] | None = None) -> dict:
    from celerp.ai.card import card_arguments

    record = {
        "id": f"prop_{secrets.token_hex(12)}",
        "name": capability["name"],
        "arguments": arguments,
        "shown": card_arguments(capability, arguments),
        "created_at": now.isoformat(),
        "expires_at": (now + timedelta(seconds=PROPOSAL_TTL_S)).isoformat(),
        "title": kept(title),
        "warnings": [kept(w) for w in warnings],
        "file_id": file_id,
    }
    if bindings:
        # Server-authored result bindings let one confirmed canonical action feed a
        # later canonical action without exposing placeholders to the model or user.
        record["bindings"] = bindings
    return record


class _Lookups:
    """Read-only capability calls used while building proposals."""

    def __init__(self, app, authorization: str, capabilities: dict) -> None:
        self._app = app
        self._authorization = authorization
        self._capabilities = capabilities

    def has(self, name: str) -> bool:
        return name in self._capabilities

    def capability(self, name: str) -> dict:
        return self._capabilities[name]

    async def rows(self, name: str, query: dict) -> list[dict] | dict:
        """Result rows of a list capability, or why it failed (``_action_error``)."""
        from celerp.ai.tools import execute_agent_capability
        result = await execute_agent_capability(
            self._app, self._authorization, self._capabilities[name],
            {"query": query}, f"lookup_{secrets.token_hex(8)}",
        )
        if not result["ok"]:
            return _action_error(result)
        data = result.get("data") or {}
        return [r for r in (data.get("items") or []) if isinstance(r, dict)]

    async def contact_id(self, vendor: str, warnings: list[str]) -> str | None | bool:
        """The single contact matching ``vendor`` exactly.

        Returns the id on one match, None when several match or the lookup is
        unavailable, and False when the contact does not exist yet.
        """
        if not self.has(_CONTACTS_LIST):
            return None
        rows = await self.rows(_CONTACTS_LIST, {"q": vendor, "limit": 20})
        if isinstance(rows, dict):
            warnings.append(t("ai.receipt_contact_lookup_failed", reason=refusal_text(rows)))
            return None
        matches = [r for r in rows if _same_text(r.get("name"), vendor)]
        if len(matches) == 1:
            return str(matches[0].get("id"))
        if matches:
            warnings.append(t("ai.receipt_contacts_same_name", count=len(matches), vendor=vendor))
            return None
        return False

    async def item_id(self, description: str) -> str | None:
        """The item whose SKU or name equals ``description``, if any."""
        if not self.has(_ITEMS_LIST):
            return None
        for query in ({"sku": description}, {"q": description, "limit": 20}):
            rows = await self.rows(_ITEMS_LIST, query)
            if isinstance(rows, dict):
                return None
            for row in rows:
                if _same_text(row.get("sku"), description) or _same_text(row.get("name"), description):
                    return str(row.get("id"))
        return None


async def _bill_proposals(lookups: _Lookups, entry: dict, extraction: dict, now: datetime,
                          company_settings: dict) -> tuple[list[dict], str]:
    """Proposal records for one read receipt plus a one-line summary in the asker's
    language; each proposal's title and warnings are kept (ui.i18n.kept), so its card
    reads in the language of whoever opens it."""
    from celerp.ai.service import other_currency_warnings

    file_id = str(entry.get("file_id"))
    filename = entry.get("filename") or file_id
    warnings: list[str] = []
    records: list[dict] = []

    vendor = str(extraction.get("vendor_name") or "").strip()
    contact_id = None
    vendor_create: dict | None = None
    vendor_unlinked = False
    if vendor:
        found = await lookups.contact_id(vendor, warnings)
        if found is False:
            if lookups.has(_CONTACTS_CREATE):
                vendor_create = _proposal_record(
                    lookups.capability(_CONTACTS_CREATE),
                    {"body": {"name": vendor, "contact_type": "vendor"}},
                    title=t("ai.receipt_create_vendor", vendor=vendor), warnings=[], file_id=file_id, now=now,
                )
                records.append(vendor_create)
            else:
                vendor_unlinked = True
                warnings.append(t("ai.receipt_vendor_cannot_create"))
        elif found:
            contact_id = found
    else:
        warnings.append(t("ai.receipt_no_vendor"))

    currency = str(extraction.get("currency") or "").strip().upper()
    currency = currency if len(currency) == 3 and currency.isalpha() else ""
    line_items: list[dict] = []
    for raw in extraction.get("line_items") or []:
        if not isinstance(raw, dict):
            continue
        description = str(raw.get("description") or "").strip()
        quantity = _num(raw.get("quantity"))
        unit_price = _num(raw.get("unit_price"))
        if not description or quantity is None or unit_price is None:
            warnings.append(t("ai.receipt_line_unreadable", line=raw))
            continue
        line = {
            "name": description, "description": description,
            "quantity": quantity, "unit_price": unit_price,
            "line_total": money_text(to_decimal(quantity) * to_decimal(unit_price), currency),
        }
        item_id = await lookups.item_id(description)
        if item_id:
            line["item_id"] = item_id
        line_items.append(line)
    subtotal = money_total((to_decimal(li["quantity"]) * to_decimal(li["unit_price"]) for li in line_items), currency)
    if not line_items:
        warnings.append(t("ai.receipt_no_lines"))

    tax = _num(extraction.get("tax")) or 0.0
    total = _num(extraction.get("total"))
    lines_total = round_money(subtotal + to_decimal(tax), currency)
    if total is None:
        total = money_text(lines_total, currency)
        warnings.append(t("ai.receipt_no_total"))
    elif line_items and abs(lines_total - to_decimal(total)) > Decimal(1).scaleb(-currency_dp(currency)):
        warnings.append(t(
            "ai.receipt_total_mismatch", lines_total=money_text(lines_total, currency), total=money_text(total, currency),
        ))
    if not line_items and total:
        subtotal = round_money(money_net(total, tax), currency)

    issue_date = _iso_date(extraction.get("date"))
    if issue_date is None:
        warnings.append(t("ai.receipt_no_date"))

    reference = str(extraction.get("reference") or "").strip()
    notes = t("ai.receipt_vendor_reference", reference=reference) if reference else ""

    body: dict = {
        "doc_type": "bill",
        "contact_name": vendor or None,
        "contact_id": contact_id,
        "issue_date": issue_date,
        "line_items": line_items,
        "subtotal": money_text(subtotal, currency),
        "tax": tax,
        "total": total,
        "notes": notes,
    }
    if currency:
        body["currency"] = currency
    warnings += other_currency_warnings(body, company_settings)
    body = {k: v for k, v in body.items() if v is not None}

    label = vendor or filename
    bindings = None
    if vendor_create is not None:
        bindings = [{
            "source_action_id": vendor_create["id"],
            "source_result_key": "id",
            "target_path": ["body", "contact_id"],
        }]
    records.append(_proposal_record(
        lookups.capability(_DOCS_CREATE), {"body": body},
        title=t("ai.receipt_create_bill", label=label), warnings=warnings, file_id=file_id, now=now,
        bindings=bindings,
    ))
    amount = f"{money_text(total, currency)} {currency}".strip()
    summary = t("ai.receipt_summary_one" if len(line_items) == 1 else "ai.receipt_summary",
                filename=filename, label=label, amount=amount, count=len(line_items))
    if vendor_unlinked:
        summary += " " + t("ai.receipt_summary_unlinked")
    if warnings:
        key = "ai.receipt_summary_attention_one" if len(warnings) == 1 else "ai.receipt_summary_attention"
        summary += " " + t(key, count=len(warnings))
    return records, summary


def _unproposed_line(entry: dict) -> str | None:
    """Why a read file got no bill proposal, as its line in the reply; None when
    it is a receipt or invoice to propose a bill from."""
    filename = entry.get("filename") or entry.get("file_id")
    extraction = entry.get("extraction")
    if entry.get("status") != "success":
        return " ".join(filter(None, (t("ai.receipt_file_unreadable", filename=filename), entry.get("error"))))
    if not isinstance(extraction, dict):
        return t("ai.receipt_file_no_details", filename=filename)
    if extraction.get("document_kind") not in _BILL_KINDS:
        kind = "statement" if extraction.get("document_kind") == "statement" else "other"
        return t(f"ai.receipt_file_{kind}", filename=filename)
    return None


def _refresh_expired_proposals(records: list, now: datetime) -> list:
    """Refresh expired pending actions while preserving dependency context.

    Completed source actions stay in the copied audit records so a refreshed
    dependent action can still resolve their result. When both source and
    dependent actions expired, bindings are remapped to the source's fresh id.
    """
    copied = copy.deepcopy(records or [])
    id_map: dict[str, str] = {}
    refreshed = False
    for item in copied:
        # Only proposals carry a tool name; marker and citation records are kept as they are.
        if not isinstance(item, dict) or not item.get("name") or item.get("status", "pending") != "pending":
            continue
        try:
            is_expired = datetime.fromisoformat(str(item.get("expires_at") or "")) <= now
        except (TypeError, ValueError):
            is_expired = True
        if not is_expired:
            continue
        old_id = item.get("id")
        new_id = f"proposal_{uuid.uuid4().hex}"
        if isinstance(old_id, str) and old_id:
            id_map[old_id] = new_id
        item["id"] = new_id
        item["created_at"] = now.isoformat()
        item["expires_at"] = (now + timedelta(seconds=PROPOSAL_TTL_S)).isoformat()
        for key in ("status", "finished_at", "executing_since", "error", "result_summary"):
            item.pop(key, None)
        refreshed = True

    if not refreshed:
        return []

    for item in copied:
        if not isinstance(item, dict):
            continue
        for binding in item.get("bindings") or []:
            if not isinstance(binding, dict):
                continue
            source_id = binding.get("source_action_id")
            if source_id in id_map:
                binding["source_action_id"] = id_map[source_id]
    return copied


async def _proposals_locked(session: AsyncSession, job, seen_id: str | None):
    """Take the company's lock, which every writer of a job's results holds, and read the job
    again under it, before proposals are recorded on it. Returns the proposal message another
    request recorded since this one read the job (its proposals stand), else None."""
    from celerp.ai import jobs
    from celerp.ai.conversations import get_message
    await jobs.lock_for_ai(session, job.company_id)
    await session.refresh(job)
    current = (job.results or {}).get("proposal_message_id")
    if current is None or current == seen_id:
        return None
    return await get_message(session, uuid.UUID(current), job.conversation_id)


async def _proposals_out(session: AsyncSession, company_id, user_id, msg) -> dict:
    return {"message_id": str(msg.id), "answer": msg.content,
            "pending_actions": await _open_actions(session, company_id, user_id, msg)}


@router.post("/conversations/{conversation_id}/jobs/{job_id}/proposals", openapi_extra=agent_excluded("assistant"))
@_limiter.limit("20/minute")
async def propose_from_job(
    request: Request,
    conversation_id: uuid.UUID,
    job_id: uuid.UUID,
    company_id=Depends(get_current_company_id),
    user=Depends(get_current_user),
    role: str = Depends(get_current_role),
    company_settings: dict = Depends(get_current_company_settings),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Turn a finished reading job into bill proposals the user confirms.

    Vendors are matched to existing contacts and lines to items by exact name
    or SKU. When a vendor is missing and the user may create contacts, proposal order
    is vendor first, bill second; the bill stores a server-side result binding to the
    vendor action and resolves its returned id only when confirmation executes. Nothing
    is written until the user confirms a card. Calling again returns the same proposals.
    """
    from celerp.ai import jobs
    from celerp.ai.conversations import add_message, get_conversation, get_message, pending_actions
    from celerp.ai.tools import compile_agent_capabilities, gates_of_caller
    conv = await get_conversation(session, conversation_id, company_id, user.id)
    if conv is None:
        raise HTTPException(status_code=404, detail=t("ai.err_conversation_not_found"))
    job = await jobs.owned_job(session, job_id, company_id=company_id, user_id=user.id, shape="documents",
                               conversation_id=conversation_id)
    if job is None:
        raise HTTPException(status_code=404, detail=t("ai.err_job_not_found"))
    if jobs.liveness(job) != "ended":
        raise _conflict("job_not_finished", "ai.receipt_files_reading")
    result_files = [jobs.file_view(step) for step in (await jobs.job_steps(session, [job.id]))[job.id]]
    if jobs.outcome(job) == "failed" and not any(entry.get("status") == "success" for entry in result_files):
        if job.error:  # written in its asker's language when the job failed
            raise HTTPException(status_code=409, detail={"code": "job_failed", "message": job.error})
        raise _conflict("job_failed", "ai.receipt_files_none_read")

    existing_id = (job.results or {}).get("proposal_message_id")
    if existing_id:
        msg = await get_message(session, uuid.UUID(existing_id), conversation_id)
        if msg is not None:
            open_actions = pending_actions(msg.tools_called)
            if open_actions:
                return await _proposals_out(session, company_id, user.id, msg)
            now = datetime.now(timezone.utc)
            refreshed = _refresh_expired_proposals(msg.tools_called or [], now)
            if refreshed:
                if (other := await _proposals_locked(session, job, existing_id)) is not None:
                    return await _proposals_out(session, company_id, user.id, other)
                refreshed_msg = await add_message(
                    session, conversation_id, "assistant", msg.content, tools_called=refreshed,
                )
                job.results = {**(job.results or {}), "proposal_message_id": str(refreshed_msg.id)}
                await session.commit()
                return await _proposals_out(session, company_id, user.id, refreshed_msg)
            return {
                "message_id": str(msg.id), "answer": msg.content,
                "pending_actions": [],
            }

    capabilities = compile_agent_capabilities(
        request.app, company_settings, role, caller_gates=await gates_of_caller(session, user.id, role))
    if _DOCS_CREATE not in capabilities:
        raise _conflict("capability_unavailable", "ai.receipt_documents_off")

    lookups = _Lookups(request.app, request.headers.get("authorization", ""), capabilities)
    now = datetime.now(timezone.utc)
    records: list[dict] = []
    lines: list[str] = []
    for entry in result_files:
        line = _unproposed_line(entry)
        if line is not None:
            lines.append(line)
        else:
            new_records, summary = await _bill_proposals(lookups, entry, entry["extraction"], now, company_settings)
            records.extend(new_records)
            lines.append(summary)
        if entry["bill_count"] > 1:
            lines.append(t("ai.receipt_file_many_bills", filename=entry["filename"], count=entry["bill_count"]))

    if (other := await _proposals_locked(session, job, existing_id)) is not None:
        return await _proposals_out(session, company_id, user.id, other)
    msg = await add_message(session, conversation_id, "assistant", "\n".join(lines), tools_called=records)
    job.results = {**(job.results or {}), "proposal_message_id": str(msg.id)}
    await session.commit()
    return await _proposals_out(session, company_id, user.id, msg)


@settings_router.get("/usage-stats", openapi_extra={"x-celerp-agent": True}, summary="Show how many questions each person asked the assistant this month or in all, and the credits used.")
async def usage_stats(
    period: Literal["month", "all"] = "month",
    company_id=Depends(get_current_company_id),
    _: None = require_permission("manage_users"),
    company_settings: dict = Depends(get_current_company_settings),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Per-user AI questions in the period: the company's current calendar month, or all time.

    Read from the usage record only, one row per question with what the AI service
    charged for it; the background reconcile pass settles pending rows. A question
    counts when its charge is confirmed; ``pending_count`` is the user's questions
    still awaiting confirmation and ``unresolved_count`` those the service can no
    longer confirm. Returns ``period`` {kind, start} (start is the ISO month start,
    null for all time) and ``users``, a list of {user_id, user_name, query_count,
    credits_used, pending_count, unresolved_count, last_query_at} with the latest
    question first.
    """
    from datetime import datetime
    from sqlalchemy import func, or_, select
    from celerp.models.ai import AIUsage
    from celerp.models.company import User
    from celerp.services.business_time import business_timezone, business_today

    tz = company_settings.get("timezone")
    today = business_today(tz)
    month_start = datetime(today.year, today.month, 1, tzinfo=business_timezone(tz))
    since = month_start if period == "month" else None

    rows = (await session.execute(
        select(
            AIUsage.user_id,
            func.count().filter(~AIUsage.pending).label("query_count"),
            func.sum(AIUsage.credits).filter(~AIUsage.pending).label("credits_used"),
            func.count().filter(AIUsage.pending, ~AIUsage.unresolved).label("pending_count"),
            func.count().filter(AIUsage.unresolved).label("unresolved_count"),
            func.max(AIUsage.created_at).label("last_query_at"),
        )
        .where(AIUsage.company_id == company_id, or_(AIUsage.pending, AIUsage.credits > 0),
               *([AIUsage.created_at >= since] if since else []))
        .group_by(AIUsage.user_id)
    )).all()
    metrics: dict = {
        r.user_id: {
            "query_count": int(r.query_count or 0),
            "credits_used": int(r.credits_used or 0),
            "pending_count": int(r.pending_count or 0),
            "unresolved_count": int(r.unresolved_count or 0),
            "last_query_at": r.last_query_at,
        }
        for r in rows
    }

    user_ids = list(metrics)
    users = {}
    if user_ids:
        user_rows = (await session.execute(
            select(User.id, User.name).where(User.id.in_(user_ids))
        )).all()
        users = {u.id: u.name for u in user_rows}

    # Newest first: by last question descending, user id ascending as the tie-break.
    ordered = sorted(metrics.items(), key=lambda item: str(item[0]))
    ordered.sort(key=lambda item: item[1]["last_query_at"], reverse=True)
    return {
        "period": {"kind": period, "start": month_start.date().isoformat() if since else None},
        "users": [
            {
                "user_id": str(user_id),
                "user_name": users.get(user_id, str(user_id)),
                "query_count": row["query_count"],
                "credits_used": row["credits_used"],
                "pending_count": row["pending_count"],
                "unresolved_count": row["unresolved_count"],
                "last_query_at": row["last_query_at"].isoformat() if row["last_query_at"] else None,
            }
            for user_id, row in ordered
        ]
    }


@router.get("/batch/{job_id}", openapi_extra=agent_excluded("assistant"))
async def batch_status(
    job_id: uuid.UUID,
    company_id=Depends(get_current_company_id),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> BatchJobOut:
    """Get batch job status and results."""
    from celerp.ai import jobs
    job = await jobs.owned_job(session, job_id, company_id=company_id, user_id=user.id, shape="documents")
    if job is None:
        raise HTTPException(status_code=404, detail=t("ai.err_batch_not_found"))
    return (await _jobs_out(session, [job]))[0]


async def _job_action(action, job_id: uuid.UUID, company_id, user, session: AsyncSession) -> JSONResponse:
    from celerp.ai import jobs
    if await jobs.owned_job(session, job_id, company_id=company_id, user_id=user.id) is None:
        raise HTTPException(status_code=404, detail=t("ai.err_job_not_found"))
    if await action(job_id, company_id, user.id) in (None, False):
        raise _conflict("job_not_open", "ai.err_job_not_open")
    return JSONResponse(status_code=202, content={"job_id": str(job_id)})


@router.post("/jobs/{job_id}/cancel", openapi_extra=agent_excluded("assistant"))
async def cancel_job(job_id: uuid.UUID, company_id=Depends(get_current_company_id),
                     user=Depends(get_current_user),
                     session: AsyncSession = Depends(get_session)) -> JSONResponse:
    """Stop a running job: files not yet sent wait for Resume, the files in the model finish."""
    from celerp.ai import jobs
    return await _job_action(jobs.cancel, job_id, company_id, user, session)


@router.post("/jobs/{job_id}/resume", openapi_extra=agent_excluded("assistant"))
async def resume_job(job_id: uuid.UUID, company_id=Depends(get_current_company_id),
                     user=Depends(get_current_user),
                     session: AsyncSession = Depends(get_session)) -> JSONResponse:
    """Send the files a cancelled job did not send, each under its own id."""
    from celerp.ai import jobs
    return await _job_action(jobs.resume, job_id, company_id, user, session)


@router.post("/jobs/{job_id}/retry-failed", openapi_extra=agent_excluded("assistant"))
async def retry_failed_job(job_id: uuid.UUID, company_id=Depends(get_current_company_id),
                           user=Depends(get_current_user),
                           session: AsyncSession = Depends(get_session)) -> JSONResponse:
    """Send again, each as a new question, the files that ended without an answer."""
    from celerp.ai import jobs
    return await _job_action(jobs.retry_failed, job_id, company_id, user, session)
