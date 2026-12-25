# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""A thread question runs as a job: the send returns 202 at once and the browser polls
the question's state, so no request waits on the model and a remote-access proxy's
timeout never cuts a long question. The state read never reports a finished question
as interrupted, whatever order the job's end and the read take.

Asking again under the same id is answered by the question alone: memory, language,
tools and history assembled afresh may differ, the last user message does not, so the
service replays its stored reply; a replayed proposal still waits for the user.
"""
from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import uuid

import pytest

from ai_fake_cloud import answer, cloud, tool_turn, until  # noqa: F401
from celerp.ai import jobs, service
from test_ai_usage import _conversation, _settled, _state, owner  # noqa: F401

pytestmark = pytest.mark.usefixtures("tools_open_when_called")
AUTH = lambda token: {"Authorization": f"Bearer {token}"}  # noqa: E731


def _cap(name: str, method: str, *, confirm: bool) -> dict:
    return {"name": name, "method": method, "path": f"/{name}", "path_names": (), "query_names": (),
            "expects_body": method != "GET", "key_field": None, "keyed": False, "requires_confirmation": confirm,
            "result_permissions": (), "field_visibility": False, "summary": name,
            "tool": {"type": "function", "function": {"name": name, "description": name, "parameters": {}}}}


async def _ask(client, token, conv, qid, query="How do I add a supplier?"):
    return await client.post(f"/ai/conversations/{conv}/query", headers=AUTH(token),
                             json={"query": query, "operation_id": str(qid)})


def _fingerprint(body: dict) -> str:
    last_user = [m for m in body["messages"] if m["role"] == "user"][-1]
    return hashlib.sha256(json.dumps(last_user, sort_keys=True).encode()).hexdigest()


# ── Red 20: start and poll, nothing waits on the model ────────────────────────

async def test_a_question_longer_than_the_proxy_timeout_is_started_and_polled_within_it(client, owner, cloud):
    """The question takes longer than the proxy allows a request; the send and every
    poll return well inside it, and the thread shows the answer once the job ends."""
    proxy_timeout = 2  # the cloud is held: a request that waited on the model would never return
    token, *_ = owner
    conv = await _conversation(client, token)
    qid = uuid.uuid4()
    cloud.held(str(qid))
    cloud.script = lambda identity, body: answer("Open Contacts and choose New.")

    r = await asyncio.wait_for(_ask(client, token, conv, qid), proxy_timeout)
    assert r.status_code == 202, r.text
    assert r.json()["message_id"] == str(qid)
    for _ in range(3):
        state = await asyncio.wait_for(_state(client, token, conv, qid), proxy_timeout)
        assert state["state"] == "running"
        await asyncio.sleep(proxy_timeout / 2)
    cloud.release(str(qid))
    state = await _settled(client, token, conv, qid)
    assert state["state"] == "answered"
    assert state["message"]["content"] == "Open Contacts and choose New."


async def _held_question(client, token, cloud):
    conv = await _conversation(client, token)
    qid = uuid.uuid4()
    cloud.held(str(qid))
    assert (await _ask(client, token, conv, qid)).status_code == 202
    await until(lambda: str(qid) in cloud.arrived)
    return conv, qid


async def test_a_question_read_while_it_ends_is_running_then_answered_never_interrupted(
        client, owner, cloud, monkeypatch):
    """V2: the state is read from the job's row alone (``jobs.liveness``), and a job
    stores its answer and lets its lease go in one commit, so a read never finds it
    run by nobody on its way to the answer."""
    token, *_ = owner
    conv, qid = await _held_question(client, token, cloud)
    seen: list[str] = []

    async def _read_until_done():
        while True:
            state = (await _state(client, token, conv, qid))["state"]
            seen.append(state)
            if state != "running":
                return
    reader = asyncio.create_task(_read_until_done())
    await asyncio.sleep(0.05)
    cloud.release(str(qid))
    await asyncio.wait_for(reader, 10)
    assert "interrupted" not in seen and seen[-1] == "answered"


async def test_the_job_owns_its_sessions_and_carries_plain_ids():
    """V3: a job task never holds the request's session or ORM objects."""
    for fn in (jobs.start_job, jobs.recover_on_start):
        for p in inspect.signature(fn).parameters.values():
            assert "Session" not in str(p.annotation) and p.name not in ("session", "db_session")
    src = inspect.getsource(jobs)
    assert "SessionLocal" in src


async def test_a_second_send_while_the_question_runs_is_refused_in_progress(client, owner, cloud):
    token, *_ = owner
    conv = await _conversation(client, token)
    qid = uuid.uuid4()
    cloud.held(str(qid))
    assert (await _ask(client, token, conv, qid)).status_code == 202
    await until(lambda: str(qid) in cloud.arrived)
    again = await _ask(client, token, conv, qid)
    assert again.status_code == 409 and again.json()["detail"]["code"] == "question_in_progress"
    assert cloud.sends[str(qid)] == 1


async def test_the_old_answering_hold_and_whole_run_kill_are_gone():
    from celerp_ai import routes
    assert not hasattr(routes, "_ANSWERING") and not hasattr(routes, "_answering")
    assert not hasattr(routes, "_refuse_if_answering")
    assert not hasattr(service, "AGENT_RUN_TIMEOUT_S") and not hasattr(service, "ask_unattended")


# ── Red 10 (app half): replay by the question ─────────────────────────────────

async def _interrupted(client, token, conv, qid, cloud) -> None:
    """Ask, let the service answer and store it, but lose the reply: the restart ends
    the interactive question interrupted, so the next send is answered by replay."""
    cloud.held(str(qid), end="store")
    assert (await _ask(client, token, conv, qid)).status_code == 202
    await until(lambda: str(qid) in cloud.arrived)
    await jobs.shutdown()
    await jobs.recover_on_start()
    assert (await _state(client, token, conv, qid))["state"] == "interrupted"


async def test_ask_again_after_memory_language_and_tools_changed_sends_the_same_question(
        client, owner, cloud, monkeypatch):
    token, *_ = owner
    conv = await _conversation(client, token)
    qid = uuid.uuid4()
    await _interrupted(client, token, conv, qid, cloud)

    r = await client.post("/ai/memory/notes", headers=AUTH(token), json={"content": "We buy from Bangkok suppliers."})
    assert r.status_code == 201, r.text
    monkeypatch.setattr(service, "compile_agent_capabilities",
                        lambda app, settings, role=None, **_gates: {"contacts_search": _cap("contacts_search", "GET",
                                                                                   confirm=False)})
    r = await client.post(f"/ai/conversations/{conv}/query", headers={**AUTH(token), "Accept-Language": "th"},
                          json={"query": "How do I add a supplier?", "operation_id": str(qid)})
    assert r.status_code == 202, r.text
    state = await _settled(client, token, conv, qid)
    assert state["state"] == "answered"
    first, again = [b for b in cloud.bodies if b.get("operation_id") == str(qid)]
    assert first["messages"][0] != again["messages"][0]      # the system message changed
    assert _fingerprint(first) == _fingerprint(again)        # the question did not
    assert cloud.executions[str(qid)] == 1


async def test_a_replayed_proposal_still_waits_for_the_user(client, owner, cloud, monkeypatch):
    """A first-turn reply that proposed a change is replayed with its original tool call
    id; the change is proposed again, never run."""
    token, *_ = owner
    conv = await _conversation(client, token)
    qid = uuid.uuid4()
    caps = {"contacts_create": _cap("contacts_create", "POST", confirm=True)}
    monkeypatch.setattr(service, "compile_agent_capabilities", lambda app, settings, role=None, **_gates: caps)
    ran: list = []

    async def _exec(*a, **k):
        ran.append(a)
        return {"ok": True, "status": 201, "data": {}}
    monkeypatch.setattr(service, "execute_agent_capability", _exec)
    cloud.script = lambda identity, body: tool_turn(("contacts_create", {"body": {"name": "Acme"}}, "call-7"))
    await _interrupted(client, token, conv, qid, cloud)

    assert (await _ask(client, token, conv, qid)).status_code == 202
    state = await _settled(client, token, conv, qid)
    assert state["state"] == "answered"
    assert [a["id"] for a in state["message"]["pending_actions"]] == ["call-7"]
    assert ran == []
    assert cloud.executions[str(qid)] == 1


async def test_a_replayed_call_to_a_tool_no_longer_offered_gets_the_tool_error(client, owner, cloud, monkeypatch):
    token, *_ = owner
    conv = await _conversation(client, token)
    qid = uuid.uuid4()
    caps = {"contacts_search": _cap("contacts_search", "GET", confirm=False)}
    monkeypatch.setattr(service, "compile_agent_capabilities", lambda app, settings, role=None, **_gates: caps)
    ran: list = []

    async def _exec(*a, **k):
        ran.append(a)
        return {"ok": True, "status": 200, "data": {}}
    monkeypatch.setattr(service, "execute_agent_capability", _exec)
    cloud.script = lambda identity, body: (tool_turn(("contacts_search", {}, "call-9"))
                                           if identity == str(qid) else answer("Done."))
    await _interrupted(client, token, conv, qid, cloud)

    monkeypatch.setattr(service, "compile_agent_capabilities", lambda app, settings, role=None, **_gates: {})
    assert (await _ask(client, token, conv, qid)).status_code == 202
    await _settled(client, token, conv, qid)
    assert ran == []
    continuation = [b for b in cloud.bodies if b.get("step_id")][-1]
    (tool_msg,) = [m for m in continuation["messages"] if m.get("role") == "tool"]
    assert tool_msg["tool_call_id"] == "call-9"
    assert json.loads(tool_msg["content"])["error"]["code"] == "unknown_capability"


async def test_a_stopped_question_sends_no_further_step_and_ask_again_continues_it(
        client, owner, cloud, monkeypatch):
    """Stop while a model step runs: that step ends and is kept, no further step is
    sent, and the question fails as stopped, retryable. Asking it again continues it
    from the kept step, so the first step is never sent again."""
    token, *_ = owner
    caps = {"contacts_search": _cap("contacts_search", "GET", confirm=False)}
    monkeypatch.setattr(service, "compile_agent_capabilities", lambda app, settings, role=None, **_gates: caps)

    async def _exec(*a, **k):
        return {"ok": True, "status": 200, "data": {}}
    monkeypatch.setattr(service, "execute_agent_capability", _exec)
    conv = await _conversation(client, token)
    qid = uuid.uuid4()
    cloud.script = lambda identity, body: (tool_turn(("contacts_search", {}, "call-3"))
                                           if identity == str(qid) else answer("Found 2 suppliers."))
    cloud.held(str(qid))
    assert (await _ask(client, token, conv, qid)).status_code == 202
    await until(lambda: str(qid) in cloud.arrived)

    r = await client.post(f"/ai/jobs/{qid}/cancel", headers=AUTH(token))
    assert r.status_code == 202, r.text
    cloud.release(str(qid))
    state = await _settled(client, token, conv, qid)
    assert state["state"] == "failed"
    assert state["message"]["error_code"] == "stopped"
    assert state["message"]["retryable"] is True
    assert not [b for b in cloud.bodies if b.get("step_id")]

    assert (await _ask(client, token, conv, qid)).status_code == 202
    state = await _settled(client, token, conv, qid)
    assert state["state"] == "answered"
    assert state["message"]["content"] == "Found 2 suppliers."
    assert cloud.executions[str(qid)] == 1


@pytest.mark.parametrize("finish_reason, cut", [("length", True), ("stop", False), (None, False)])
async def test_a_reply_cut_at_the_length_limit_is_stored_as_cut(client, owner, cloud, finish_reason, cut):
    """The service names why the model stopped. A reply that stopped at the length limit
    is stored as cut, and the question's state and the thread both say so; a reply that
    ended by itself, or one from a service that names no reason, is never marked."""
    token, *_ = owner
    conv = await _conversation(client, token)
    qid = uuid.uuid4()
    cloud.finish_reason = finish_reason
    cloud.script = lambda identity, body: answer("The first half of a long")

    assert (await _ask(client, token, conv, qid)).status_code == 202
    state = await _settled(client, token, conv, qid)
    assert state["message"]["content"] == "The first half of a long"
    assert state["message"]["cut"] is cut
    r = await client.get(f"/ai/conversations/{conv}", headers=AUTH(token))
    assert r.status_code == 200, r.text
    assert [m["cut"] for m in r.json()["messages"]] == [False, cut]
    again = await _ask(client, token, conv, qid)
    assert again.status_code == 200, again.text
    assert again.json()["cut"] is cut
