# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

"""Tests for routes.py, filling coverage gaps.

Covers uncovered route lines:
  - POST /ai/upload: success, >20 files, >10MB file, unsupported type
  - GET /ai/file/{file_id}: success, 404, 403
  - GET /ai/quota-status: with status, local mode
  - POST /ai/conversations: create
  - GET /ai/conversations: list
  - GET /ai/conversations/{id}: get, 404
  - DELETE /ai/conversations/{id}: success, 404
  - PATCH /ai/conversations/{id}: rename, 404
  - POST /ai/conversations/{id}/query: agent reads, pending actions, 404, error, validation
  - POST /ai/conversations/{id}/confirm: execute pending, not-pending, capability-unavailable
  - POST /ai/batch: submit
  - GET /ai/batch/{id}: status, 404
"""

from __future__ import annotations

from decimal import Decimal
import functools

import json
import os
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault("ALLOW_INSECURE_JWT", "true")

import pytest

from celerp.config import settings
from celerp.ai import jobs
from celerp.ai.service import AgentResult, PendingAction
from ui.i18n import read_kept, refusal_text, t
from test_helpers import answered_continuation, asked_in_thread


# `session` (Postgres, rollback-isolated) comes from the root conftest.


# ── POST /ai/upload ──────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_upload_single_file(auth_client):
    c, h = auth_client
    r = await c.post("/ai/upload", headers=h, files={
        "files": ("receipt.jpg", b"fake jpeg data", "image/jpeg"),
    })
    assert r.status_code == 201
    data = r.json()
    assert len(data["file_ids"]) == 1
    assert data["file_ids"][0].startswith("ai_up_")


@pytest.mark.asyncio
async def test_upload_multiple_files(auth_client):
    c, h = auth_client
    files = [("files", (f"file{i}.jpg", b"data" * 10, "image/jpeg")) for i in range(3)]
    r = await c.post("/ai/upload", headers=h, files=files)
    assert r.status_code == 201
    assert len(r.json()["file_ids"]) == 3


@pytest.mark.asyncio
async def test_upload_too_many_files(auth_client):
    c, h = auth_client
    files = [("files", (f"f{i}.jpg", b"x", "image/jpeg")) for i in range(21)]
    r = await c.post("/ai/upload", headers=h, files=files)
    assert r.status_code == 400
    assert "20 files" in refusal_text(r.json()["detail"])


@pytest.mark.asyncio
async def test_upload_oversized_file(auth_client):
    c, h = auth_client
    big_data = b"x" * (10 * 1024 * 1024 + 1)  # 10MB + 1 byte
    r = await c.post("/ai/upload", headers=h, files={
        "files": ("big.jpg", big_data, "image/jpeg"),
    })
    # May be 400 (our check) or 413 (server body limit)
    assert r.status_code in (400, 413)


@pytest.mark.asyncio
async def test_upload_rejects_unsupported_type(auth_client):
    """A content type the agent cannot read is refused with 400."""
    c, h = auth_client
    r = await c.post("/ai/upload", headers=h, files={
        "files": ("payload.exe", b"MZ\x90\x00", "application/x-msdownload"),
    })
    assert r.status_code == 400
    assert refusal_text(r.json()["detail"]) == t("ai.err_file_type_named", name="payload.exe")


# ── GET /ai/file/{file_id} ──────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_get_file_success(auth_client):
    c, h = auth_client
    # Upload first
    r = await c.post("/ai/upload", headers=h, files={
        "files": ("test.png", b"\x89PNG\r\n", "image/png"),
    })
    fid = r.json()["file_ids"][0]
    # Retrieve
    r2 = await c.get(f"/ai/file/{fid}", headers=h)
    assert r2.status_code == 200
    assert r2.headers["content-type"].startswith("image/png")


@pytest.mark.asyncio
async def test_get_file_not_found(auth_client):
    c, h = auth_client
    r = await c.get("/ai/file/ai_up_nonexistent", headers=h)
    assert r.status_code == 404


@pytest.mark.asyncio
async def test_get_file_wrong_company(auth_client, session):
    """File from different company returns 403."""
    c, h = auth_client
    # Upload via another company
    upload_dir = settings.data_dir / "ai_uploads"
    upload_dir.mkdir(parents=True, exist_ok=True)
    fid = f"ai_up_{uuid.uuid4().hex}"
    (upload_dir / f"{fid}.bin").write_bytes(b"secret data")
    (upload_dir / f"{fid}.meta").write_text(json.dumps({
        "filename": "secret.jpg", "content_type": "image/jpeg",
        "size": 11, "company_id": str(uuid.uuid4()),
    }))
    r = await c.get(f"/ai/file/{fid}", headers=h)
    assert r.status_code == 403


# ── GET /ai/quota-status ────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_quota_status_local(auth_client):
    """No gateway configured returns local=True."""
    c, h = auth_client
    with patch("celerp.ai.quota.get_quota_status", AsyncMock(return_value=None)):
        r = await c.get("/ai/quota-status", headers=h)
    assert r.status_code == 200
    assert r.json()["local"] is True


@pytest.mark.asyncio
async def test_quota_status_with_data(auth_client):
    c, h = auth_client
    mock_status = {"used": 15, "limit": 200, "topup_credits": 50, "resets_at": "2026-05-01", "tier": "ai"}
    with patch("celerp.ai.quota.get_quota_status", AsyncMock(return_value=mock_status)):
        r = await c.get("/ai/quota-status", headers=h)
    data = r.json()
    assert data["remaining"] == 235  # 200 + 50 - 15
    assert data["tier"] == "ai"


# ── Conversations CRUD ───────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_conversation_lifecycle(auth_client):
    """Full CRUD: create, list, get, rename, delete."""
    c, h = auth_client

    # Create
    r = await c.post("/ai/conversations", headers=h, json={"title": "Test conv"})
    assert r.status_code == 201
    conv = r.json()
    conv_id = conv["id"]
    assert conv["title"] == "Test conv"

    # List
    r = await c.get("/ai/conversations", headers=h)
    assert r.status_code == 200
    convs = r.json()
    assert any(c_["id"] == conv_id for c_ in convs)

    # Get
    r = await c.get(f"/ai/conversations/{conv_id}", headers=h)
    assert r.status_code == 200
    detail = r.json()
    assert detail["id"] == conv_id
    assert detail["messages"] == []

    # Rename
    r = await c.patch(f"/ai/conversations/{conv_id}", headers=h, json={"title": "Renamed"})
    assert r.status_code == 200
    assert r.json()["title"] == "Renamed"

    # Delete
    r = await c.delete(f"/ai/conversations/{conv_id}", headers=h)
    assert r.status_code == 204


@pytest.mark.asyncio
async def test_conversation_list_include_protected_uses_history_surface(auth_client):
    c, h = auth_client
    history = AsyncMock(return_value=[])
    with patch("celerp.ai.conversations.list_conversation_history", history), \
         patch("celerp.ai.conversations.list_conversations", AsyncMock()) as ordinary:
        r = await c.get("/ai/conversations?limit=100&include_protected=true", headers=h)
    assert r.status_code == 200
    history.assert_awaited_once()
    ordinary.assert_not_awaited()


@pytest.mark.asyncio
async def test_include_protected_rejects_nonzero_offset(auth_client):
    c, h = auth_client
    r = await c.get("/ai/conversations?include_protected=true&offset=1", headers=h)
    assert r.status_code == 400
    assert r.json()["detail"]["message_key"] == "ai.err_include_protected_requires_offset_0"


@pytest.mark.asyncio
async def test_get_conversation_404(auth_client):
    c, h = auth_client
    fake_id = str(uuid.uuid4())
    r = await c.get(f"/ai/conversations/{fake_id}", headers=h)
    assert r.status_code == 404


@pytest.mark.asyncio
async def test_delete_conversation_404(auth_client):
    c, h = auth_client
    fake_id = str(uuid.uuid4())
    r = await c.delete(f"/ai/conversations/{fake_id}", headers=h)
    assert r.status_code == 404


@pytest.mark.asyncio
async def test_rename_conversation_404(auth_client):
    c, h = auth_client
    fake_id = str(uuid.uuid4())
    r = await c.patch(f"/ai/conversations/{fake_id}", headers=h, json={"title": "nope"})
    assert r.status_code == 404


@pytest.mark.asyncio
async def test_older_actions_404(auth_client):
    c, h = auth_client
    fake_id = str(uuid.uuid4())
    r = await c.get(f"/ai/conversations/{fake_id}/older-actions", headers=h,
                     params={"before_at": "2026-11-01T10:00:00+00:00", "before_id": str(uuid.uuid4())})
    assert r.status_code == 404


# ── POST /ai/conversations/{id}/query ────────────────────────────────────────

def _pending(name="create_contact", call_id="call_1"):
    """A PendingAction as run_agent would return one."""
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)
    return PendingAction(
        id=call_id, name=name, arguments={"body": {"name": "Acme"}},
        created_at=now.isoformat(), expires_at=(now + timedelta(minutes=15)).isoformat(),
        title="Create contact",
    )


@pytest.mark.asyncio
async def test_conversation_query_reads_only(auth_client):
    """A read-only agent turn stores both messages and returns no pending action."""
    c, h = auth_client
    r = await c.post("/ai/conversations", headers=h, json={"title": None})
    conv_id = r.json()["id"]

    result = AgentResult(
        answer="42 items in stock", model_used="glm", tools_called=["dashboard_kpis"],
        pending_actions=[],
    )
    reply = await asked_in_thread(c, h, conv_id, {"query": "how many items"}, AsyncMock(return_value=result))
    assert reply["content"] == "42 items in stock"
    assert reply["tools_called"] == ["dashboard_kpis"]
    assert reply["pending_actions"] == []

    r2 = await c.get(f"/ai/conversations/{conv_id}", headers=h)
    msgs = r2.json()["messages"]
    assert len(msgs) == 2
    assert msgs[0]["role"] == "user"
    assert msgs[1]["role"] == "assistant"


@pytest.mark.asyncio
async def test_conversation_query_returns_pending_action(auth_client):
    """A proposed mutation is kept on the question's assistant message as a pending action."""
    c, h = auth_client
    r = await c.post("/ai/conversations", headers=h, json={"title": None})
    conv_id = r.json()["id"]

    result = AgentResult(
        answer="I can create that contact.", model_used="glm", tools_called=[],
        pending_actions=[_pending()],
    )
    reply = await asked_in_thread(c, h, conv_id, {"query": "add Acme"}, AsyncMock(return_value=result))
    (pa,) = reply["pending_actions"]
    assert pa["name"] == "create_contact"
    assert pa["id"] == "call_1"

    # The stored assistant message projects the proposed action for the UI.
    r2 = await c.get(f"/ai/conversations/{conv_id}", headers=h)
    assistant = r2.json()["messages"][1]
    assert [p["name"] for p in assistant["pending_actions"]] == ["create_contact"]


@pytest.mark.asyncio
async def test_conversation_query_requires_query_or_files(auth_client):
    """An empty query with no files is rejected before the agent runs."""
    c, h = auth_client
    r = await c.post("/ai/conversations", headers=h, json={"title": None})
    conv_id = r.json()["id"]
    r = await c.post(f"/ai/conversations/{conv_id}/query", headers=h, json={"query": "   "})
    assert r.status_code == 422


@pytest.mark.asyncio
async def test_conversation_query_404(auth_client):
    c, h = auth_client
    fake_id = str(uuid.uuid4())
    r = await c.post(f"/ai/conversations/{fake_id}/query", headers=h, json={"query": "test"})
    assert r.status_code == 404


@pytest.mark.asyncio
async def test_conversation_query_error(auth_client):
    c, h = auth_client
    r = await c.post("/ai/conversations", headers=h, json={"title": None})
    conv_id = r.json()["id"]

    result = AgentResult(
        answer="", model_used="glm", tools_called=[], pending_actions=[],
        error="The AI service took too long to respond. Please try again.",
    )
    reply = await asked_in_thread(c, h, conv_id, {"query": "test"}, AsyncMock(return_value=result))
    assert (reply["error"], reply["content"]) == (True, result.error)

    # The failure is kept in the thread as an assistant message flagged as an error.
    thread = (await c.get(f"/ai/conversations/{conv_id}", headers=h)).json()
    roles = [(m["role"], m["error"]) for m in thread["messages"]]
    assert roles == [("user", False), ("assistant", True)]
    assert thread["messages"][1]["content"] == result.error
    assert thread["messages"][1]["pending_actions"] == []


# ── POST /ai/conversations/{id}/confirm ──────────────────────────────────────

async def _propose_action(c, h, conv_id, name="create_contact", call_id="call_1"):
    """Run a query that yields a pending action; return (message_id, tool_call_id)."""
    result = AgentResult(
        answer="I can create that contact.", model_used="glm", tools_called=[],
        pending_actions=[_pending(name=name, call_id=call_id)],
    )
    reply = await asked_in_thread(c, h, conv_id, {"query": "add Acme"}, AsyncMock(return_value=result))
    return reply["id"], reply["pending_actions"][0]["id"]


@pytest.mark.asyncio
async def test_confirm_action_executes_pending(auth_client):
    """Confirming a pending action executes it once; a second confirm is 409."""
    c, h = auth_client
    r = await c.post("/ai/conversations", headers=h, json={"title": None})
    conv_id = r.json()["id"]
    message_id, tool_call_id = await _propose_action(c, h, conv_id)

    exec_mock = AsyncMock(return_value={"ok": True, "status": 201, "data": {"id": "new"}, "error": None})
    async with answered_continuation():
        with patch("celerp.ai.tools.compile_agent_capabilities", return_value={"create_contact": {"method": "POST"}}), \
             patch("celerp.ai.tools.execute_agent_capability", exec_mock):
            r = await c.post(
                f"/ai/conversations/{conv_id}/confirm", headers=h,
                json={"message_id": message_id, "tool_call_id": tool_call_id},
            )
    assert r.status_code == 200
    assert r.json()["ok"] is True
    assert r.json()["status"] == 201
    assert exec_mock.await_count == 1

    # Re-confirming the same action finds nothing pending.
    with patch("celerp.ai.tools.compile_agent_capabilities", return_value={"create_contact": {"method": "POST"}}), \
         patch("celerp.ai.tools.execute_agent_capability", exec_mock):
        r = await c.post(
            f"/ai/conversations/{conv_id}/confirm", headers=h,
            json={"message_id": message_id, "tool_call_id": tool_call_id},
        )
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "action_not_pending"
    assert exec_mock.await_count == 1  # never executed twice


@pytest.mark.asyncio
async def test_confirm_action_names_action_and_route_rejection(auth_client):
    """The reply carries the action title, and a route that rejects the write
    with a plain detail string becomes the error message the user reads."""
    c, h = auth_client
    r = await c.post("/ai/conversations", headers=h, json={"title": None})
    conv_id = r.json()["id"]
    message_id, tool_call_id = await _propose_action(c, h, conv_id)

    rejected = {"ok": False, "status": 422, "data": {"detail": "Invalid currency code: ZZZZ"}}
    with patch("celerp.ai.tools.compile_agent_capabilities", return_value={"create_contact": {"method": "POST"}}), \
         patch("celerp.ai.tools.execute_agent_capability", AsyncMock(return_value=rejected)):
        r = await c.post(
            f"/ai/conversations/{conv_id}/confirm", headers=h,
            json={"message_id": message_id, "tool_call_id": tool_call_id},
        )
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is False
    assert body["title"] == "Create contact"
    assert body["error"] == {"code": "route_error", "message": "Invalid currency code: ZZZZ"}


@pytest.mark.asyncio
async def test_confirm_action_capability_unavailable(auth_client):
    """A confirmed action whose capability is gone fails closed with 409."""
    c, h = auth_client
    r = await c.post("/ai/conversations", headers=h, json={"title": None})
    conv_id = r.json()["id"]
    message_id, tool_call_id = await _propose_action(c, h, conv_id)

    with patch("celerp.ai.tools.compile_agent_capabilities", return_value={}):
        r = await c.post(
            f"/ai/conversations/{conv_id}/confirm", headers=h,
            json={"message_id": message_id, "tool_call_id": tool_call_id},
        )
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "capability_unavailable"

    # The action is finalized (failed), so it is no longer pending or claimable.
    r2 = await c.get(f"/ai/conversations/{conv_id}", headers=h)
    assert r2.json()["messages"][1]["pending_actions"] == []


@pytest.mark.asyncio
async def test_confirm_action_unknown_message(auth_client):
    """Confirming against a message that holds no such action is 409, not a 500."""
    c, h = auth_client
    r = await c.post("/ai/conversations", headers=h, json={"title": None})
    conv_id = r.json()["id"]
    r = await c.post(
        f"/ai/conversations/{conv_id}/confirm", headers=h,
        json={"message_id": str(uuid.uuid4()), "tool_call_id": "call_missing"},
    )
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "action_not_pending"


# ── GET /ai/batch/{id} ───────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_batch_submit_and_status(auth_client, session):
    """Batch status returns job info, 404 for an unknown job."""
    c, h = auth_client

    # Test batch status 404 for unknown job (covers the GET route)
    fake_id = str(uuid.uuid4())
    r = await c.get(f"/ai/batch/{fake_id}", headers=h)
    assert r.status_code == 404

    # Status 200: the counts are read from the job's steps.
    conv_id = (await c.post("/ai/conversations", headers=h, json={"title": None})).json()["id"]
    job_id = await _finished_job(session, c, h, conv_id, [
        {"file_id": "ai_up_1", "filename": "r1.jpg", "status": "success", "answer": "", "credits": 1},
        {"file_id": "ai_up_2", "filename": "r2.jpg", "status": "success", "answer": "", "credits": 1},
        {"file_id": "ai_up_3", "filename": "r3.jpg", "status": "error", "error": "The file could not be read."},
    ])
    r = await c.get(f"/ai/batch/{job_id}", headers=h)
    assert r.status_code == 200
    data = r.json()
    assert (data["status"], data["total_files"], data["completed_files"], data["failed_files"],
            data["credits_consumed"]) == ("completed", 3, 2, 1, 2)


@pytest.mark.asyncio
async def test_batch_status_404(auth_client):
    c, h = auth_client
    fake_id = str(uuid.uuid4())
    r = await c.get(f"/ai/batch/{fake_id}", headers=h)
    assert r.status_code == 404


# ── Attachments route to a reading job ───────────────────────────────────────

async def _upload(c, h, name, data, content_type):
    r = await c.post("/ai/upload", headers=h, files={"files": (name, data, content_type)})
    assert r.status_code == 201
    return r.json()["file_ids"][0]


@pytest.mark.asyncio
async def test_query_missing_file_is_404_before_store(auth_client):
    """An unknown file id fails before any message is stored."""
    c, h = auth_client
    conv_id = (await c.post("/ai/conversations", headers=h, json={"title": None})).json()["id"]
    r = await c.post(
        f"/ai/conversations/{conv_id}/query", headers=h,
        json={"query": "read this", "file_ids": ["ai_up_missing"]},
    )
    assert r.status_code == 404
    thread = (await c.get(f"/ai/conversations/{conv_id}", headers=h)).json()
    assert thread["messages"] == []


@pytest.mark.asyncio
async def test_mixed_attachments_run_agent_in_chat_mode(auth_client):
    """Mixed files are valid chat context; only explicit receipt mode starts a batch."""
    c, h = auth_client
    conv_id = (await c.post("/ai/conversations", headers=h, json={"title": None})).json()["id"]
    jpg = await _upload(c, h, "receipt.jpg", b"fake jpeg", "image/jpeg")
    csv = await _upload(c, h, "statement.csv", b"date,amount\n2026-09-01,10\n", "text/csv")
    mocked = AsyncMock(return_value=AgentResult(
        answer="Reviewed both files.", model_used="fake", tools_called=[], pending_actions=[],
    ))
    await asked_in_thread(c, h, conv_id, {"query": "review these together", "file_ids": [jpg, csv]}, mocked)
    assert mocked.await_args.kwargs["file_ids"] == [jpg, csv]
    thread = (await c.get(f"/ai/conversations/{conv_id}", headers=h)).json()
    assert [m["role"] for m in thread["messages"]] == ["user", "assistant"]


@pytest.mark.asyncio
async def test_query_with_images_creates_job(auth_client):
    """Images go to a reading job: 202 with the job id, the job listed on the thread."""
    c, h = auth_client
    conv_id = (await c.post("/ai/conversations", headers=h, json={"title": None})).json()["id"]
    ids = [await _upload(c, h, f"r{i}.jpg", b"fake jpeg", "image/jpeg") for i in range(2)]
    start_job = MagicMock()
    with patch("celerp.ai.jobs.start_job", start_job), \
         patch("celerp.ai.service.run_agent", AsyncMock(side_effect=AssertionError("agent must not run"))):
        r = await c.post(
            f"/ai/conversations/{conv_id}/query", headers=h,
            json={"query": "", "file_ids": ids, "document_mode": "receipts"},
        )
    assert r.status_code == 202
    job_id = r.json()["job_id"]
    start_job.assert_called_once_with(uuid.UUID(job_id))

    thread = (await c.get(f"/ai/conversations/{conv_id}", headers=h)).json()
    assert [m["role"] for m in thread["messages"]] == ["user"]
    assert thread["messages"][0]["file_ids"] == ids
    assert [j["id"] for j in thread["jobs"]] == [job_id]
    assert thread["jobs"][0]["status"] == "running"     # held by this process from its creation
    assert thread["jobs"][0]["total_files"] == 2

    status = (await c.get(f"/ai/batch/{job_id}", headers=h)).json()
    assert status["conversation_id"] == conv_id
    assert status["proposal_message_id"] is None


# ── Bill proposals from a finished job ───────────────────────────────────────

_RECEIPT = {
    "document_kind": "receipt", "vendor_name": "Acme Supplies", "date": "2026-09-14",
    "currency": "USD", "total": 27.5, "tax": 2.5, "reference": "R-1001",
    "line_items": [
        {"description": "Paper A4", "quantity": 2, "unit_price": 10},
        {"description": "Stapler", "quantity": 1, "unit_price": 5},
    ],
}


async def _finished_job(session, c, h, conv_id, files):
    """A completed reading job on the conversation, with the given per-file results."""
    from celerp.ai.batch import create_batch_job
    from celerp.models.ai import AIConversation
    conv = await session.get(AIConversation, uuid.UUID(conv_id))
    job = await create_batch_job(
        session, conv.company_id, conv.user_id, "", [f["file_id"] for f in files],
        conversation_id=conv.id,
    )
    await session.commit()
    job.status = "completed"    # a runner writes its job's row before the job's steps
    await session.flush()
    state_of = {"success": "done", "error": "failed"}
    steps = (await jobs.job_steps(session, [job.id]))[job.id]
    for step, f in zip(steps, files):
        step.state, step.credits = state_of[f["status"]], f.get("credits", 0)
        step.result = {k: f[k] for k in ("filename", "answer", "extraction", "error") if k in f}
    await session.commit()
    return str(job.id)


def _capabilities(*names):
    """The app's own compiled capabilities named ``names``."""
    return {n: _compiled()[n] for n in names}


@functools.cache
def _compiled() -> dict:
    from celerp.ai.tools import compile_agent_capabilities
    from test_helpers import real_agent_app

    return compile_agent_capabilities(real_agent_app(), {})


def _executor(contacts=(), items=()):
    """An execute_agent_capability stand-in answering list lookups from fixtures."""
    calls = []

    async def _exec(app, authorization, capability, arguments, tool_call_id, **kw):
        calls.append((capability["name"], arguments))
        name = capability["name"]
        if name == "list_contacts_crm_contacts_get":
            return {"ok": True, "status": 200, "data": {"items": list(contacts), "total": len(contacts)}}
        if name == "list_items_items_get":
            q = arguments["query"]
            rows = [i for i in items if i.get("sku") == q.get("sku") or q.get("q")]
            return {"ok": True, "status": 200, "data": {"items": rows, "total": len(rows)}}
        return {"ok": True, "status": 201, "data": {"id": "created"}, "error": None}
    _exec.calls = calls
    return _exec


@pytest.mark.asyncio
async def test_proposals_idempotent_and_vendor_resolved(auth_client, session):
    """A known vendor becomes contact_id, a matched line carries item_id, and a
    second call returns the same proposals without rebuilding them."""
    c, h = auth_client
    conv_id = (await c.post("/ai/conversations", headers=h, json={"title": None})).json()["id"]
    job_id = await _finished_job(session, c, h, conv_id, [
        {"file_id": "ai_up_1", "filename": "r1.jpg", "status": "success", "answer": "", "extraction": _RECEIPT, "credits": 1},
        {"file_id": "ai_up_2", "filename": "r2.jpg", "status": "error", "error": "The file could not be read."},
    ])
    caps = _capabilities(
        "create_doc_docs_post", "list_contacts_crm_contacts_get",
        "create_contact_crm_contacts_post", "list_items_items_get",
    )
    executor = _executor(
        contacts=[{"id": "c-1", "name": "acme supplies", "contact_type": "vendor"}],
        items=[{"id": "i-1", "name": "Paper A4", "sku": "PAP-A4"}],
    )
    with patch("celerp.ai.tools.compile_agent_capabilities", return_value=caps), \
         patch("celerp.ai.tools.execute_agent_capability", executor):
        r = await c.post(f"/ai/conversations/{conv_id}/jobs/{job_id}/proposals", headers=h)
        assert r.status_code == 200, r.text
        first = r.json()
        r2 = await c.post(f"/ai/conversations/{conv_id}/jobs/{job_id}/proposals", headers=h)
    assert r2.status_code == 200
    assert r2.json() == first

    actions = first["pending_actions"]
    assert [a["name"] for a in actions] == ["create_doc_docs_post"]
    bill = actions[0]["arguments"]["body"]
    assert bill["doc_type"] == "bill"
    assert bill["contact_id"] == "c-1"
    assert bill["contact_name"] == "Acme Supplies"
    assert bill["issue_date"] == "2026-09-14"
    assert bill["currency"] == "USD"
    assert Decimal(bill["total"]) == Decimal("27.5") and Decimal(bill["tax"]) == Decimal("2.5") and Decimal(bill["subtotal"]) == Decimal("25.0")
    assert bill["line_items"][0]["item_id"] == "i-1"
    assert "item_id" not in bill["line_items"][1]
    assert bill["notes"] == "Vendor reference: R-1001"
    assert actions[0]["file_id"] == "ai_up_1"
    assert "ai_up_1" not in str(bill)
    assert actions[0]["warnings"] == []
    assert read_kept(actions[0]["title"]) == "Create bill from Acme Supplies"
    assert actions[0]["message_id"] == first["message_id"]
    assert "r2.jpg: could not be read." in first["answer"]
    # No write ran while proposing: every capability call was a list lookup.
    assert all(n.startswith("list_") for n, _ in executor.calls)

    status = (await c.get(f"/ai/batch/{job_id}", headers=h)).json()
    assert status["proposal_message_id"] == first["message_id"]


async def _proposals_setup(session, c, h):
    """A finished one-receipt job, and a proposals call that builds its proposals (patched in)."""
    conv_id = (await c.post("/ai/conversations", headers=h, json={"title": None})).json()["id"]
    job_id = await _finished_job(session, c, h, conv_id, [
        {"file_id": "ai_up_1", "filename": "r1.jpg", "status": "success", "answer": "", "extraction": _RECEIPT, "credits": 1},
    ])
    caps = _capabilities("create_doc_docs_post", "list_contacts_crm_contacts_get",
                         "create_contact_crm_contacts_post", "list_items_items_get")

    async def propose():
        with patch("celerp.ai.tools.compile_agent_capabilities", return_value=caps), \
             patch("celerp.ai.tools.execute_agent_capability", _executor()):
            r = await c.post(f"/ai/conversations/{conv_id}/jobs/{job_id}/proposals", headers=h)
        assert r.status_code == 200, r.text
        return r.json()
    return conv_id, job_id, propose


async def _set_proposal_message(session, job_id, message_id) -> None:
    from celerp.models.ai import AIBatchJob
    job = await session.get(AIBatchJob, uuid.UUID(job_id))
    await session.refresh(job)
    job.results = {**(job.results or {}), "proposal_message_id": message_id}
    await session.commit()


async def _expire(session, message_id) -> None:
    from celerp.models.ai import AIMessage
    msg = await session.get(AIMessage, uuid.UUID(message_id))
    await session.refresh(msg)
    msg.tools_called = [{**r, "expires_at": "2000-01-01T00:00:00+00:00"} if r.get("name") else r
                        for r in msg.tools_called]
    await session.commit()


async def _message_count(session, conv_id) -> int:
    from sqlalchemy import func, select
    from celerp.models.ai import AIMessage
    return await session.scalar(select(func.count()).select_from(AIMessage)
                                .where(AIMessage.conversation_id == uuid.UUID(conv_id)))


def _recorded_meanwhile(monkeypatch, message_id):
    """Another request records ``message_id`` as the job's proposals while this one builds its own."""
    from celerp_ai import routes
    real = routes._proposals_locked

    async def other_first(session, job, seen_id):
        await jobs.lock_for_ai(session, job.company_id)  # the other request writes under the same lock
        job.results = {**(job.results or {}), "proposal_message_id": message_id}
        await session.flush()
        return await real(session, job, seen_id)
    monkeypatch.setattr(routes, "_proposals_locked", other_first)


@pytest.mark.asyncio
async def test_expired_proposals_are_proposed_again_under_new_ids(auth_client, session):
    c, h = auth_client
    _, job_id, propose = await _proposals_setup(session, c, h)
    first = await propose()
    await _expire(session, first["message_id"])
    again = await propose()
    assert again["message_id"] != first["message_id"]
    assert [a["name"] for a in again["pending_actions"]] == [a["name"] for a in first["pending_actions"]]
    assert not {a["id"] for a in again["pending_actions"]} & {a["id"] for a in first["pending_actions"]}
    assert (await c.get(f"/ai/batch/{job_id}", headers=h)).json()["proposal_message_id"] == again["message_id"]


@pytest.mark.asyncio
async def test_proposals_another_request_recorded_first_are_returned_not_built_twice(
        auth_client, session, monkeypatch):
    c, h = auth_client
    conv_id, job_id, propose = await _proposals_setup(session, c, h)
    first = await propose()
    count = await _message_count(session, conv_id)
    await _set_proposal_message(session, job_id, None)  # this request read the job before the first one wrote it
    _recorded_meanwhile(monkeypatch, first["message_id"])
    assert await propose() == first
    assert await _message_count(session, conv_id) == count


@pytest.mark.asyncio
async def test_expired_proposals_another_request_refreshed_first_are_returned_not_refreshed_twice(
        auth_client, session, monkeypatch):
    c, h = auth_client
    conv_id, job_id, propose = await _proposals_setup(session, c, h)
    first = await propose()
    await _expire(session, first["message_id"])
    refreshed = await propose()
    count = await _message_count(session, conv_id)
    await _set_proposal_message(session, job_id, first["message_id"])  # read before the refresh was recorded
    _recorded_meanwhile(monkeypatch, refreshed["message_id"])
    assert await propose() == refreshed
    assert await _message_count(session, conv_id) == count


@pytest.mark.asyncio
async def test_a_proposed_bill_card_shows_its_supplier_by_name(auth_client, session):
    c, h = auth_client
    r = await c.post("/crm/contacts", headers=h, json={"name": "acme supplies", "contact_type": "vendor"})
    assert r.status_code in (200, 201), r.text
    contact_id = r.json()["id"]
    conv_id = (await c.post("/ai/conversations", headers=h, json={"title": None})).json()["id"]
    job_id = await _finished_job(session, c, h, conv_id, [
        {"file_id": "ai_up_1", "filename": "r1.jpg", "status": "success", "answer": "", "extraction": _RECEIPT, "credits": 1},
    ])
    caps = _capabilities("create_doc_docs_post", "list_contacts_crm_contacts_get",
                         "create_contact_crm_contacts_post", "list_items_items_get")
    executor = _executor(contacts=[{"id": contact_id, "name": "acme supplies", "contact_type": "vendor"}], items=[])
    with patch("celerp.ai.tools.compile_agent_capabilities", return_value=caps), \
         patch("celerp.ai.tools.execute_agent_capability", executor):
        r = await c.post(f"/ai/conversations/{conv_id}/jobs/{job_id}/proposals", headers=h)
    assert r.status_code == 200, r.text
    [bill] = r.json()["pending_actions"]
    assert bill["arguments"]["body"]["contact_id"] == contact_id
    assert bill["names"] == {contact_id: "acme supplies"}


@pytest.mark.asyncio
async def test_a_file_holding_several_bills_says_so_beside_its_proposal(auth_client, session):
    """A file the reader counted several bills in gets a line saying only one was read,
    right after its own summary; a file of one bill, or with no count, gets none."""
    c, h = auth_client
    conv_id = (await c.post("/ai/conversations", headers=h, json={"title": None})).json()["id"]
    job_id = await _finished_job(session, c, h, conv_id, [
        {"file_id": "ai_up_1", "filename": "stack.pdf", "status": "success", "answer": "",
         "extraction": {**_RECEIPT, "bill_count": 3}, "credits": 1},
        {"file_id": "ai_up_2", "filename": "one.jpg", "status": "success", "answer": "",
         "extraction": {**_RECEIPT, "bill_count": 1}, "credits": 1},
        {"file_id": "ai_up_3", "filename": "old.jpg", "status": "success", "answer": "",
         "extraction": _RECEIPT, "credits": 1},
    ])
    caps = _capabilities("create_doc_docs_post", "list_contacts_crm_contacts_get",
                         "create_contact_crm_contacts_post")
    with patch("celerp.ai.tools.compile_agent_capabilities", return_value=caps), \
         patch("celerp.ai.tools.execute_agent_capability", _executor()):
        r = await c.post(f"/ai/conversations/{conv_id}/jobs/{job_id}/proposals", headers=h)
    assert r.status_code == 200, r.text
    body = r.json()
    lines = body["answer"].split("\n")
    notice = t("ai.receipt_file_many_bills", filename="stack.pdf", count=3)
    assert lines[0].startswith("stack.pdf:") and lines[1] == notice
    assert sum("only one was read" in line for line in lines) == 1
    # Only the one bill that was read is proposed; nothing is made up for the rest.
    assert sum(a["name"] == "create_doc_docs_post" for a in body["pending_actions"]) == 3


@pytest.mark.asyncio
async def test_proposal_flags_total_mismatch(auth_client, session):
    """An unknown vendor becomes a vendor proposal followed by a bound draft bill;
    total mismatch, missing date and a non-receipt file are all still surfaced."""
    c, h = auth_client
    conv_id = (await c.post("/ai/conversations", headers=h, json={"title": None})).json()["id"]
    receipt = {**_RECEIPT, "vendor_name": "New Vendor", "total": 30, "date": None}
    job_id = await _finished_job(session, c, h, conv_id, [
        {"file_id": "ai_up_1", "filename": "r1.jpg", "status": "success", "answer": "", "extraction": receipt, "credits": 1},
        {"file_id": "ai_up_3", "filename": "photo.jpg", "status": "success", "answer": "", "extraction": {"document_kind": "other"}, "credits": 1},
    ])
    caps = _capabilities(
        "create_doc_docs_post", "list_contacts_crm_contacts_get",
        "create_contact_crm_contacts_post",
    )
    with patch("celerp.ai.tools.compile_agent_capabilities", return_value=caps), \
         patch("celerp.ai.tools.execute_agent_capability", _executor()):
        r = await c.post(f"/ai/conversations/{conv_id}/jobs/{job_id}/proposals", headers=h)
    assert r.status_code == 200, r.text
    actions = r.json()["pending_actions"]
    assert [a["name"] for a in actions] == [
        "create_contact_crm_contacts_post", "create_doc_docs_post",
    ]
    vendor, bill_action = actions
    assert vendor["arguments"]["body"] == {"name": "New Vendor", "contact_type": "vendor"}
    bill = bill_action["arguments"]["body"]
    assert "contact_id" not in bill and bill["contact_name"] == "New Vendor"
    assert bill_action["bindings"] == [{
        "source_action_id": vendor["id"],
        "source_result_key": "id",
        "target_path": ["body", "contact_id"],
    }]
    assert "issue_date" not in bill
    warnings = [read_kept(w) for w in bill_action["warnings"]]
    assert any("27.50" in w and "30.00" in w for w in warnings)
    assert any("No date" in w for w in warnings)
    assert "photo.jpg: read as a document that is not a receipt or invoice" in r.json()["answer"]


@pytest.mark.asyncio
async def test_unknown_vendor_dependency_resolves_across_confirmations(auth_client, session):
    """The bill cannot run before its vendor, then resolves the persisted vendor id
    after that canonical create succeeds, including across separate confirm calls."""
    c, h = auth_client
    conv_id = (await c.post("/ai/conversations", headers=h, json={"title": None})).json()["id"]
    receipt = {**_RECEIPT, "vendor_name": "New Vendor"}
    job_id = await _finished_job(session, c, h, conv_id, [
        {"file_id": "ai_up_1", "filename": "r1.jpg", "status": "success",
         "answer": "", "extraction": receipt, "credits": 1},
    ])
    caps = _capabilities(
        "create_doc_docs_post", "list_contacts_crm_contacts_get",
        "create_contact_crm_contacts_post",
    )
    calls = []

    async def _exec(app, authorization, capability, arguments, tool_call_id, **kw):
        calls.append((capability["name"], arguments, tool_call_id))
        if capability["name"] == "list_contacts_crm_contacts_get":
            return {"ok": True, "status": 200, "data": {"items": [], "total": 0}}
        if capability["name"] == "create_contact_crm_contacts_post":
            return {"ok": True, "status": 201, "data": {"id": "contact:new-vendor"}}
        if capability["name"] == "create_doc_docs_post":
            return {"ok": True, "status": 201, "data": {"id": "doc:bill-1"}}
        raise AssertionError(capability["name"])

    async with answered_continuation():
        with patch("celerp.ai.tools.compile_agent_capabilities", return_value=caps), \
             patch("celerp.ai.tools.execute_agent_capability", _exec), \
             patch("celerp_ai.routes._attach_confirmed_bill_receipt", new_callable=AsyncMock) as attached:
            proposed = (await c.post(
                f"/ai/conversations/{conv_id}/jobs/{job_id}/proposals", headers=h,
            )).json()
            vendor, bill = proposed["pending_actions"]
            # Out-of-order single confirmation is non-terminal: the bill remains pending.
            early = await c.post(
                f"/ai/conversations/{conv_id}/confirm", headers=h,
                json={"message_id": proposed["message_id"], "tool_call_id": bill["id"]},
            )
            assert early.status_code == 200
            assert early.json()["action_status"] == "pending"
            assert early.json()["error"]["code"] == "action_dependency_not_ready"
            vendor_done = await c.post(
                f"/ai/conversations/{conv_id}/confirm", headers=h,
                json={"message_id": proposed["message_id"], "tool_call_id": vendor["id"]},
            )
            assert vendor_done.status_code == 200
            bill_done = await c.post(
                f"/ai/conversations/{conv_id}/confirm", headers=h,
                json={"message_id": proposed["message_id"], "tool_call_id": bill["id"]},
            )
            assert bill_done.status_code == 200

    writes = [(name, args) for name, args, _ in calls if not name.startswith("list_")]
    assert [name for name, _ in writes] == [
        "create_contact_crm_contacts_post", "create_doc_docs_post",
    ]
    assert writes[1][1]["body"]["contact_id"] == "contact:new-vendor"
    thread = (await c.get(f"/ai/conversations/{conv_id}", headers=h)).json()
    assert thread["messages"][-1]["pending_actions"] == []
    attached.assert_awaited_once()


@pytest.mark.asyncio
async def test_proposals_require_finished_job_and_documents(auth_client, session):
    """A running job is 409 job_not_finished; a foreign job is 404; no documents module is 409."""
    c, h = auth_client
    conv_id = (await c.post("/ai/conversations", headers=h, json={"title": None})).json()["id"]
    job_id = await _finished_job(session, c, h, conv_id, [
        {"file_id": "ai_up_1", "filename": "r1.jpg", "status": "success", "answer": "", "extraction": _RECEIPT, "credits": 1},
    ])
    from celerp.models.ai import AIBatchJob
    job = await session.get(AIBatchJob, uuid.UUID(job_id))
    job.status = "running"
    await session.commit()
    r = await c.post(f"/ai/conversations/{conv_id}/jobs/{job_id}/proposals", headers=h)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "job_not_finished"

    job.status = "completed"
    await session.commit()
    other = (await c.post("/ai/conversations", headers=h, json={"title": None})).json()["id"]
    r = await c.post(f"/ai/conversations/{other}/jobs/{job_id}/proposals", headers=h)
    assert r.status_code == 404

    with patch("celerp.ai.tools.compile_agent_capabilities", return_value={}):
        r = await c.post(f"/ai/conversations/{conv_id}/jobs/{job_id}/proposals", headers=h)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "capability_unavailable"


@pytest.mark.asyncio
async def test_dismiss_all_is_atomic_and_idempotent(auth_client):
    c, h = auth_client
    conv_id = (await c.post("/ai/conversations", headers=h, json={"title": None})).json()["id"]
    result = AgentResult(
        answer="Three changes.", model_used="glm", tools_called=[],
        pending_actions=[_pending(call_id="call_a"), _pending(call_id="call_b"), _pending(call_id="call_c")],
    )
    message_id = (await asked_in_thread(c, h, conv_id, {"query": "do all"}, AsyncMock(return_value=result)))["id"]
    url = f"/ai/conversations/{conv_id}/dismiss-all"
    first = await c.post(url, headers=h, json={
        "message_id": message_id, "tool_call_ids": ["call_a", "call_c"],
    })
    again = await c.post(url, headers=h, json={
        "message_id": message_id, "tool_call_ids": ["call_a", "call_c"],
    })
    assert first.status_code == 200
    assert first.json()["dismissed"] == ["call_a", "call_c"]
    assert again.status_code == 200 and again.json()["dismissed"] == []
    thread = (await c.get(f"/ai/conversations/{conv_id}", headers=h)).json()
    assert [a["id"] for a in thread["messages"][-1]["pending_actions"]] == ["call_b"]


@pytest.mark.asyncio
async def test_dismiss_one_action_persists_and_a_second_dismiss_is_409(auth_client):
    """Dismissing one proposal removes it from the reloaded thread and runs nothing."""
    c, h = auth_client
    conv_id = (await c.post("/ai/conversations", headers=h, json={"title": None})).json()["id"]
    message_id, call_id = await _propose_action(c, h, conv_id)
    url = f"/ai/conversations/{conv_id}/dismiss"
    first = await c.post(url, headers=h, json={"message_id": message_id, "tool_call_id": call_id})
    assert first.status_code == 200
    assert first.json() == {"dismissed": True, "tool_call_id": call_id, "continued_job_id": None}
    thread = (await c.get(f"/ai/conversations/{conv_id}", headers=h)).json()
    assert thread["messages"][-1]["pending_actions"] == []
    again = await c.post(url, headers=h, json={"message_id": message_id, "tool_call_id": call_id})
    assert again.status_code == 409
    confirm = await c.post(f"/ai/conversations/{conv_id}/confirm", headers=h,
                           json={"message_id": message_id, "tool_call_id": call_id})
    assert confirm.status_code == 409
    contacts = (await c.get("/crm/contacts", headers=h)).json()["items"]
    assert [x for x in contacts if x.get("name") == "Acme"] == []


# ── POST /ai/conversations/{id}/confirm-all ──────────────────────────────────

@pytest.mark.asyncio
async def test_confirm_all_executes_in_order(auth_client):
    """Every pending action on the message runs in proposal order; one failure
    does not stop the others, and a second call finds nothing pending."""
    c, h = auth_client
    conv_id = (await c.post("/ai/conversations", headers=h, json={"title": None})).json()["id"]
    result = AgentResult(
        answer="Two changes.", model_used="glm", tools_called=[],
        pending_actions=[_pending(name="create_contact", call_id="call_a"),
                         _pending(name="create_doc", call_id="call_b")],
    )
    message_id = (await asked_in_thread(c, h, conv_id, {"query": "do both"}, AsyncMock(return_value=result)))["id"]

    from celerp_ai.routes import _confirmed_action_identity
    expected_a = _confirmed_action_identity(uuid.UUID(message_id), "call_a")
    expected_b = _confirmed_action_identity(uuid.UUID(message_id), "call_b")
    seen = []

    async def _exec(app, authorization, capability, arguments, tool_call_id, **kw):
        seen.append(tool_call_id)
        if tool_call_id == expected_a:
            return {"ok": False, "status": 422, "error": {"code": "invalid", "message": "Name is required."}}
        return {"ok": True, "status": 201, "data": {"id": "doc-1"}}

    caps = {"create_contact": {"method": "POST"}, "create_doc": {"method": "POST"}}
    async with answered_continuation():
        with patch("celerp.ai.tools.compile_agent_capabilities", return_value=caps), \
             patch("celerp.ai.tools.execute_agent_capability", _exec):
            r = await c.post(f"/ai/conversations/{conv_id}/confirm-all", headers=h, json={"message_id": message_id})
            assert r.status_code == 200, r.text
            body = r.json()
            r2 = await c.post(f"/ai/conversations/{conv_id}/confirm-all", headers=h, json={"message_id": message_id})
    assert seen == [expected_a, expected_b]
    assert body["completed"] == 1 and body["failed"] == 1
    assert [x["tool_call_id"] for x in body["results"]] == ["call_a", "call_b"]
    assert body["results"][0]["error"]["message"] == "Name is required."
    assert body["results"][1]["data"] == {"id": "doc-1"}
    assert r2.status_code == 409 and r2.json()["detail"]["code"] == "action_not_pending"
    thread = (await c.get(f"/ai/conversations/{conv_id}", headers=h)).json()
    assert thread["messages"][1]["pending_actions"] == []


@pytest.mark.asyncio
async def test_confirm_all_selection_runs_only_selected_in_order(auth_client):
    """A selection runs only those ids, in proposal order; an id that is not
    pending is reported as a failed row without stopping the others; a
    selection with nothing pending is 409."""
    c, h = auth_client
    conv_id = (await c.post("/ai/conversations", headers=h, json={"title": None})).json()["id"]
    result = AgentResult(
        answer="Three changes.", model_used="glm", tools_called=[],
        pending_actions=[_pending(call_id="call_a"), _pending(call_id="call_b"), _pending(call_id="call_c")],
    )
    message_id = (await asked_in_thread(c, h, conv_id, {"query": "do all"}, AsyncMock(return_value=result)))["id"]

    from celerp_ai.routes import _confirmed_action_identity
    expected_a = _confirmed_action_identity(uuid.UUID(message_id), "call_a")
    expected_b = _confirmed_action_identity(uuid.UUID(message_id), "call_b")
    expected_c = _confirmed_action_identity(uuid.UUID(message_id), "call_c")
    seen = []

    async def _exec(app, authorization, capability, arguments, tool_call_id, **kw):
        seen.append(tool_call_id)
        return {"ok": True, "status": 201, "data": {"id": f"doc-{tool_call_id}"}}

    caps = {"create_contact": {"method": "POST"}}
    url = f"/ai/conversations/{conv_id}/confirm-all"
    async with answered_continuation():
        with patch("celerp.ai.tools.compile_agent_capabilities", return_value=caps), \
             patch("celerp.ai.tools.execute_agent_capability", _exec):
            r = await c.post(url, headers=h, json={"message_id": message_id, "tool_call_ids": ["call_c", "call_a", "ghost"]})
            assert r.status_code == 200, r.text
            body = r.json()
            r2 = await c.post(url, headers=h, json={"message_id": message_id, "tool_call_ids": ["call_b"]})
            r3 = await c.post(url, headers=h, json={"message_id": message_id, "tool_call_ids": ["ghost"]})
    assert seen == [expected_a, expected_c, expected_b]
    assert [x["tool_call_id"] for x in body["results"]] == ["call_a", "call_c", "ghost"]
    assert body["results"][0]["name"] == "create_contact"
    assert body["results"][2]["ok"] is False
    assert body["results"][2]["error"]["code"] == "action_not_pending"
    assert body["completed"] == 2 and body["failed"] == 1
    assert r2.status_code == 200 and r2.json()["completed"] == 1
    assert r3.status_code == 409 and r3.json()["detail"]["code"] == "action_not_pending"


@pytest.mark.asyncio
async def test_list_conversations_reports_pending_count(auth_client):
    """The list carries how many proposals each conversation still has open."""
    c, h = auth_client
    quiet = (await c.post("/ai/conversations", headers=h, json={"title": "quiet"})).json()["id"]
    busy = (await c.post("/ai/conversations", headers=h, json={"title": "busy"})).json()["id"]
    result = AgentResult(
        answer="Two changes.", model_used="glm", tools_called=[],
        pending_actions=[_pending(call_id="call_a"), _pending(call_id="call_b")],
    )
    await asked_in_thread(c, h, busy, {"query": "do both"}, AsyncMock(return_value=result))
    counts = {x["id"]: x["pending_count"] for x in (await c.get("/ai/conversations", headers=h)).json()}
    assert counts[busy] == 2 and counts[quiet] == 0
