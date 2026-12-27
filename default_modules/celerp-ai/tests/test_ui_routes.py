# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

"""HTMX route coverage for the conversation-backed AI chat UI.

The chat page opens a conversation from the URL, the composer posts into that
conversation (creating one on the first turn), pending mutations render as action
cards the user confirms, and every visible string resolves from the catalog.
Malformed or missing conversation ids return to the canonical empty chat URL.
"""

from __future__ import annotations

import html
import json
import os
import re
import uuid

os.environ.setdefault("ALLOW_INSECURE_JWT", "true")

import pytest
import pytest_asyncio
from fasthtml.common import to_xml
from httpx import ASGITransport, AsyncClient
from unittest.mock import AsyncMock, patch

from celerp_ai.ui_routes import _action_dom_id
from ui.api_client import APIError
from ui.i18n import t
from test_helpers import assert_not_permitted_redirect, make_test_token


def _authed(role: str = "owner", lang: str | None = None) -> dict:
    cookies = {"celerp_token": make_test_token(role=role)}
    if lang:
        cookies["celerp_lang"] = lang
    return cookies


_CLOUD_STATUS = {"tier": "ai", "remaining": 50, "used": 10, "base_limit": 200}
_ACTION = {
    "id": "call-1",
    "name": "create_item_items_post",
    "shown": {"body": {"sku": "AGENT-1", "name": "Agent Widget"}},
}


@pytest_asyncio.fixture
async def ui_client():
    from ui.app import app as ui_app
    from celerp_ai.ui_routes import setup_ui_routes
    setup_ui_routes(ui_app)
    async with AsyncClient(
        transport=ASGITransport(app=ui_app),
        base_url="http://ui",
        follow_redirects=False,
    ) as c:
        yield c


def _patch_page(**overrides):
    """Patch the api calls GET /ai makes: company settings + cloud entitlement."""
    patches = {
        "get_company": AsyncMock(return_value={"settings": {}}),
        "ai_quota_status": AsyncMock(return_value=_CLOUD_STATUS),
    }
    patches.update(overrides)
    return [patch(f"celerp_ai.ui_routes.api.{name}", p) for name, p in patches.items()]


def _apply(patches):
    for p in patches:
        p.start()


def _stop(patches):
    for p in reversed(patches):
        p.stop()


# ── GET /ai ─────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_ai_page_empty_state_without_conversation(ui_client):
    patches = _patch_page()
    _apply(patches)
    ui_client.cookies.update(_authed())
    try:
        r = await ui_client.get("/ai")
    finally:
        _stop(patches)
    assert r.status_code == 200
    assert 'id="ai-empty-state"' in r.text
    assert 'id="ai-chat-form"' in r.text


@pytest.mark.asyncio
async def test_a_viewer_opening_ai_lands_on_the_dashboard_with_the_notice(ui_client):
    """The viewer role does not hold use_ai_assistant by default: /ai sends it to
    the dashboard, which says why."""
    company = {"settings": {}}
    patches = _patch_page(get_company=AsyncMock(return_value=company))
    dashboard = [
        patch("ui.routes.dashboard._load_dashboard", new=AsyncMock(return_value=(company, {}, {}, {}, []))),
        patch("ui.api_client.get_ar_aging", new=AsyncMock(return_value={"buckets": {}})),
        patch("ui.api_client.get_activity", new=AsyncMock(return_value=[])),
    ]
    _apply(patches + dashboard)
    ui_client.cookies.update(_authed(role="viewer"))
    try:
        refused = await ui_client.get("/ai")
        assert_not_permitted_redirect(refused)
        landed = await ui_client.get(refused.headers["location"])
    finally:
        _stop(patches + dashboard)
        ui_client.cookies.clear()
    assert "You do not have access to the page you opened." in landed.text


@pytest.mark.asyncio
async def test_ai_page_unknown_conversation_redirects_to_empty_chat(ui_client):
    """A missing/foreign thread returns to the canonical empty chat URL."""
    patches = _patch_page(
        ai_conversation_get=AsyncMock(side_effect=APIError(404, "Conversation not found")),
    )
    _apply(patches)
    ui_client.cookies.update(_authed())
    try:
        r = await ui_client.get(
            "/ai?conversation=11111111-1111-4111-8111-111111111111",
        )
    finally:
        _stop(patches)
    assert r.status_code == 302
    assert r.headers["location"] == "/ai"


@pytest.mark.asyncio
async def test_ai_page_malformed_conversation_redirects_without_api_call(ui_client):
    get_conversation = AsyncMock()
    patches = _patch_page(ai_conversation_get=get_conversation)
    _apply(patches)
    ui_client.cookies.update(_authed())
    try:
        r = await ui_client.get("/ai?conversation=not-a-uuid")
    finally:
        _stop(patches)
    assert r.status_code == 302
    assert r.headers["location"] == "/ai"
    get_conversation.assert_not_awaited()


@pytest.mark.asyncio
async def test_ai_page_renders_thread_with_action_card(ui_client):
    """An owned conversation renders its bubbles plus one action card per open
    pending action, and seeds the hidden conversation id."""
    detail = {
        "id": "11111111-1111-4111-8111-111111111111",
        "messages": [
            {"id": "m1", "role": "user", "content": "Add a widget"},
            {"id": "m2", "role": "assistant", "content": "I can add that.",
             "pending_actions": [_ACTION]},
        ],
    }
    patches = _patch_page(ai_conversation_get=AsyncMock(return_value=detail))
    _apply(patches)
    ui_client.cookies.update(_authed())
    try:
        r = await ui_client.get("/ai?conversation=11111111-1111-4111-8111-111111111111")
    finally:
        _stop(patches)
    assert r.status_code == 200
    assert "Add a widget" in r.text
    assert "I can add that." in r.text
    assert "ai-action__card" in r.text
    assert 'data-capability="create_item_items_post"' in r.text
    assert "create_item_items_post</" not in r.text  # the raw name is never visible text
    assert 'value="11111111-1111-4111-8111-111111111111"' in r.text  # hidden conversation_id seeded


@pytest.mark.asyncio
async def test_older_actions_are_reached_from_the_thread_page_by_page(ui_client):
    """A conversation whose older messages still carry actions beyond the first read opens
    with Show older actions; each click loads the next page's action cards in place, with
    the button for the page after it until none remain."""
    conv_id = "11111111-1111-4111-8111-111111111111"
    first = {"before_at": "2026-11-01T10:00:00+00:00", "before_id": "22222222-2222-4222-8222-222222222222"}
    second = {"before_at": "2026-10-01T10:00:00+00:00", "before_id": "33333333-3333-4333-8333-333333333333"}
    detail = {"id": conv_id, "older_actions": first,
              "messages": [{"id": "m9", "role": "assistant", "content": "Newest reply"}]}
    older = AsyncMock(side_effect=[
        {"messages": [{"id": "m5", "role": "assistant", "content": "Older proposal",
                       "pending_actions": [_ACTION]}], "older_actions": second},
        {"messages": [{"id": "m1", "role": "assistant", "content": "Oldest proposal",
                       "pending_actions": [_ACTION]}], "older_actions": None},
        APIError(500, "boom"),
    ])
    patches = _patch_page(ai_conversation_get=AsyncMock(return_value=detail), ai_older_actions=older)
    _apply(patches)
    ui_client.cookies.update(_authed())
    try:
        page = await ui_client.get(f"/ai?conversation={conv_id}")
        one = await ui_client.get("/ai/older-actions-ui", params={"conversation": conv_id, **first})
        two = await ui_client.get("/ai/older-actions-ui", params={"conversation": conv_id, **second})
        failed = await ui_client.get("/ai/older-actions-ui", params={"conversation": conv_id, **second})
    finally:
        _stop(patches)
    assert page.status_code == 200
    assert "Show older actions" in page.text and "/ai/older-actions-ui?" in page.text
    assert page.text.index("Show older actions") < page.text.index("Newest reply")
    assert [c.args[2:] for c in older.call_args_list[:2]] == [
        (conv_id, first["before_at"], first["before_id"]),
        (conv_id, second["before_at"], second["before_id"]),
    ]
    assert "Older proposal" in one.text and "ai-action__card" in one.text
    assert "Show older actions" in one.text and "before_id=33333333" in one.text
    assert "Oldest proposal" in two.text and "ai-action__card" in two.text
    assert "Show older actions" not in two.text
    # A failed load says so and keeps the button to try the same page again.
    assert "Show older actions" in failed.text and "before_id=33333333" in failed.text


# ── POST /ai/chat ─────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_chat_returns_user_and_assistant_bubbles(ui_client):
    result = {"answer": "Here is your summary.", "model_used": "m",
              "tools_called": [], "pending_actions": []}
    ui_client.cookies.update(_authed())
    with patch("celerp_ai.ui_routes.api.ai_conversation_query",
               AsyncMock(return_value=result)):
        r = await ui_client.post("/ai/chat",
                                 data={"query": "summarize", "conversation_id": "conv-1"})
    assert r.status_code == 200
    assert "ai-msg--user" in r.text
    assert "Here is your summary." in r.text
    assert "ai-msg--error" not in r.text
    assert r.headers["HX-Push-Url"] == "/ai?conversation=conv-1"


_MARKDOWN_REPLY = (
    "**Totals** by month:\n\n"
    "| Month | Amount |\n|---|---:|\n| Oct | 1,200.00 |\n\n"
    "<script>alert(1)</script> [open](javascript:alert(1)) [help](/help/items)"
)


async def _ask(ui_client, answer: str, query: str = "summarize") -> str:
    result = {"answer": answer, "model_used": "m", "tools_called": [], "pending_actions": []}
    ui_client.cookies.update(_authed())
    with patch("celerp_ai.ui_routes.api.ai_conversation_query", AsyncMock(return_value=result)):
        r = await ui_client.post("/ai/chat", data={"query": query, "conversation_id": "conv-1"})
    assert r.status_code == 200
    return r.text


@pytest.mark.asyncio
async def test_reply_markdown_renders_tables_and_emphasis_with_raw_html_and_scripts_inert(ui_client):
    """A reply's Markdown table and bold render as a table and bold; raw HTML in the
    reply shows as text and a javascript: link is not a link."""
    page = await _ask(ui_client, _MARKDOWN_REPLY)
    reply = page[page.index("ai-msg--ai"):]
    assert "<table" in reply and "<th>Month</th>" in reply
    assert '<td style="text-align:right">1,200.00</td>' in reply
    assert "<strong>Totals</strong>" in reply
    assert "<script>" not in reply and "&lt;script&gt;" in reply
    assert 'href="javascript' not in reply
    assert 'href="/help/items"' in reply
    assert "| Month |" not in reply and "**Totals**" not in reply


@pytest.mark.asyncio
async def test_reply_markdown_never_loads_an_image(ui_client):
    """A reply cannot make the browser fetch anything: Markdown image syntax shows as
    text, never as an image, while a link stays a link the user chooses to click."""
    page = await _ask(ui_client, "![s](https://attacker.example/p.png?d=SECRET) and "
                                 "[doc](https://example.com/a)\n\n![local](/static/x.png)")
    reply = page[page.index("ai-msg--ai"):]
    assert "<img" not in reply and "src=" not in reply
    assert 'href="https://example.com/a"' in reply


def _continue_button(page: str) -> str | None:
    found = re.search(r'<button[^>]*ai-msg__continue[^>]*>', page)
    return html.unescape(found.group(0)) if found else None


@pytest.mark.asyncio
async def test_a_cut_reply_says_so_and_offers_continue_through_the_chat_send(ui_client):
    """A reply the service cut at the length limit carries a notice and a Continue button
    that asks the assistant to carry on through the chat's own send, as a new question in
    the same conversation; a whole reply carries neither."""
    result = {"answer": "The first half", "model_used": "m", "tools_called": [], "pending_actions": []}
    ui_client.cookies.update(_authed())
    pages = {}
    for cut in (True, False):
        with patch("celerp_ai.ui_routes.api.ai_conversation_query", AsyncMock(return_value={**result, "cut": cut})):
            r = await ui_client.post("/ai/chat", data={"query": "summarize", "conversation_id": "conv-1"})
        assert r.status_code == 200
        pages[cut] = r.text
    assert t("ai.reply_cut") in pages[True]
    button = _continue_button(pages[True])
    assert 'hx-post="/ai/chat"' in button and 'hx-target="#ai-messages"' in button
    sent = json.loads(re.search(r"hx-vals='([^']*)'", button).group(1))
    assert sent["query"] == t("ai.continue_request") and sent["conversation_id"] == "conv-1"
    assert uuid.UUID(sent["operation_id"])
    assert t("ai.reply_cut") not in pages[False] and _continue_button(pages[False]) is None


def test_a_cut_reply_in_the_thread_keeps_its_notice_and_only_the_last_offers_continue():
    """Reopened, a cut reply still says it was cut. Continue carries on from the end of
    the conversation, so only its last reply offers it."""
    from celerp_ai.ui_routes import _message_parts
    entry = {"id": "m1", "role": "assistant", "content": "The first half", "cut": True}
    last = to_xml(_message_parts(entry, "conv-1", None, "en", offer_again=True)[0])
    older = to_xml(_message_parts(entry, "conv-1", None, "en", offer_again=False)[0])
    assert t("ai.reply_cut") in last and _continue_button(last) is not None
    assert t("ai.reply_cut") in older and _continue_button(older) is None
    whole = to_xml(_message_parts({**entry, "cut": False}, "conv-1", None, "en", offer_again=True)[0])
    assert t("ai.reply_cut") not in whole and _continue_button(whole) is None


@pytest.mark.asyncio
async def test_composer_shows_the_prompt_limit_the_api_enforces(ui_client):
    """The composer counts the prompt against the limit the API refuses past, and does
    not cut a paste short: the text is kept and the refusal names the limit."""
    from celerp_ai.routes import MAX_PROMPT_CHARS
    patches = _patch_page()
    _apply(patches)
    ui_client.cookies.update(_authed())
    try:
        r = await ui_client.get("/ai")
    finally:
        _stop(patches)
    field = re.search(r'<textarea[^>]*id="ai-query-input"[^>]*>', r.text).group(0)
    assert "maxlength" not in field
    count = re.search(r'<[^>]*id="ai-query-count"[^>]*>', r.text).group(0)
    assert f'data-limit="{MAX_PROMPT_CHARS}"' in count


@pytest.mark.asyncio
async def test_user_question_shows_as_typed_not_as_markdown(ui_client):
    """Only the assistant's reply is Markdown: the question bubble shows the user's
    characters as typed."""
    page = await _ask(ui_client, "ok", query="**why** <b>this</b>")
    question = page[page.index("ai-msg--user"):page.index("ai-msg--ai")]
    assert "**why** &lt;b&gt;this&lt;/b&gt;" in question
    assert "<strong>" not in question


@pytest.mark.asyncio
async def test_chat_renders_agent_error_instead_of_blank_bubble(ui_client):
    message = (
        "Celerp AI is temporarily unavailable due to a service issue. "
        "Our team has already been notified of the issue. Please try again later."
    )
    result = {
        "answer": "", "error": message, "model_used": "m",
        "tools_called": [], "pending_actions": [],
    }
    ui_client.cookies.update(_authed())
    with patch("celerp_ai.ui_routes.api.ai_conversation_query",
               AsyncMock(return_value=result)):
        r = await ui_client.post("/ai/chat",
                                 data={"query": "summarize", "conversation_id": "conv-1"})
    assert r.status_code == 200
    assert "ai-msg--user" in r.text
    assert "ai-msg--error" in r.text
    assert message in r.text


@pytest.mark.asyncio
async def test_chat_creates_conversation_on_first_turn(ui_client):
    result = {"answer": "ok", "model_used": "m", "tools_called": [], "pending_actions": []}
    ui_client.cookies.update(_authed())
    with patch("celerp_ai.ui_routes.api.ai_conversation_create",
               AsyncMock(return_value={"id": "conv-new"})) as create, \
         patch("celerp_ai.ui_routes.api.ai_conversation_query",
               AsyncMock(return_value=result)) as query:
        r = await ui_client.post("/ai/chat",
                                 data={"query": "hi", "conversation_id": ""})
    create.assert_awaited_once()
    assert create.await_args.kwargs["title"] == "hi"
    assert query.await_args.args[2] == "conv-new"  # queried inside the new conversation
    assert r.headers["HX-Push-Url"] == "/ai?conversation=conv-new"


@pytest.mark.asyncio
async def test_first_turn_query_failure_keeps_created_conversation(ui_client):
    ui_client.cookies.update(_authed())
    with patch("celerp_ai.ui_routes.api.ai_conversation_create",
               AsyncMock(return_value={"id": "conv-new"})), \
         patch("celerp_ai.ui_routes.api.ai_conversation_query",
               AsyncMock(side_effect=APIError(502, "down"))):
        r = await ui_client.post(
            "/ai/chat",
            data={"query": "keep this question", "conversation_id": ""},
        )
    assert r.status_code == 200
    assert r.headers["HX-Push-Url"] == "/ai?conversation=conv-new"
    assert 'id="ai-conversation-id"' in r.text
    assert 'value="conv-new"' in r.text
    assert "keep this question" in r.text


@pytest.mark.asyncio
async def test_chat_renders_action_card(ui_client):
    result = {"answer": "I'll add it once you confirm.", "model_used": "m",
              "tools_called": [], "pending_actions": [{**_ACTION, "message_id": "m2"}]}
    ui_client.cookies.update(_authed())
    with patch("celerp_ai.ui_routes.api.ai_conversation_query",
               AsyncMock(return_value=result)):
        r = await ui_client.post("/ai/chat",
                                 data={"query": "add widget", "conversation_id": "conv-1"})
    assert r.status_code == 200
    assert "ai-action__card" in r.text
    assert "AGENT-1" in r.text
    assert "/ai/confirm-action-ui" in r.text
    assert 'value="m2"' in r.text  # message_id threaded into the confirm form


@pytest.mark.asyncio
async def test_chat_quota_exceeded_renders_upgrade_card(ui_client):
    from ui.api_client import _api_error
    err = _api_error(402, {"detail": {"code": "quota_exceeded", "message": "AI credit limit reached.",
                                      "tier": "ai", "base_limit": 200}}, "")
    ui_client.cookies.update(_authed())
    with patch("celerp_ai.ui_routes.api.ai_conversation_query", AsyncMock(side_effect=err)):
        r = await ui_client.post("/ai/chat",
                                 data={"query": "hi", "conversation_id": "conv-1"})
    assert r.status_code == 200
    assert "ai-upgrade-cta" in r.text


@pytest.mark.asyncio
async def test_chat_rate_limited_renders_busy_message(ui_client):
    err = APIError(429, "rate limited")
    ui_client.cookies.update(_authed())
    with patch("celerp_ai.ui_routes.api.ai_conversation_query", AsyncMock(side_effect=err)):
        r = await ui_client.post("/ai/chat",
                                 data={"query": "hi", "conversation_id": "conv-1"})
    assert r.status_code == 200
    assert "The assistant is busy right now" in r.text


# ── POST /ai/conversations (new) ─────────────────────────────────────────────

@pytest.mark.asyncio
async def test_new_conversation_is_navigation_only(ui_client):
    ui_client.cookies.update(_authed())
    with patch("celerp_ai.ui_routes.api.ai_conversation_create", AsyncMock()) as create:
        r = await ui_client.post("/ai/conversations")
    create.assert_not_awaited()
    assert r.headers["HX-Redirect"] == "/ai"


# ── POST /ai/confirm-action-ui ───────────────────────────────────────────────

@pytest.mark.asyncio
async def test_confirm_success_names_entity(ui_client):
    result = {"ok": True, "status": 200, "title": "Create item",
              "data": {"name": "Agent Widget", "id": "item:9"}, "error": None}
    ui_client.cookies.update(_authed())
    with patch("celerp_ai.ui_routes.api.ai_confirm_action", AsyncMock(return_value=result)):
        r = await ui_client.post("/ai/confirm-action-ui", data={
            "conversation_id": "conv-1", "message_id": "m2", "tool_call_id": "call-1",
        })
    assert r.status_code == 200
    assert "ai-action__done" in r.text
    assert "Create item: Done." in r.text
    assert "Agent Widget" in r.text
    assert "item:9" in r.text


@pytest.mark.asyncio
async def test_confirm_expired_shows_neutral_panel(ui_client):
    err = APIError(409, {"code": "action_not_pending"})
    ui_client.cookies.update(_authed())
    with patch("celerp_ai.ui_routes.api.ai_confirm_action", AsyncMock(side_effect=err)):
        r = await ui_client.post("/ai/confirm-action-ui", data={
            "conversation_id": "conv-1", "message_id": "m2", "tool_call_id": "call-1",
        })
    assert r.status_code == 200
    assert "already handled or has expired" in r.text


@pytest.mark.asyncio
async def test_confirm_failure_shows_error(ui_client):
    result = {"ok": False, "status": 422,
              "data": None, "error": {"code": "validation_failed", "message": "sku is required"}}
    ui_client.cookies.update(_authed())
    with patch("celerp_ai.ui_routes.api.ai_confirm_action", AsyncMock(return_value=result)):
        r = await ui_client.post("/ai/confirm-action-ui", data={
            "conversation_id": "conv-1", "message_id": "m2", "tool_call_id": "call-1",
        })
    assert r.status_code == 200
    assert "ai-action__error" in r.text
    assert "sku is required" in r.text


# ── Catalog resolution in a non-English locale ───────────────────────────────

@pytest.mark.asyncio
async def test_action_card_strings_resolve_in_thai(ui_client):
    """Rendered strings come from the catalog: in Thai the card, its buttons, and
    the composer placeholder show the Thai text, not the English source."""
    result = {"answer": "ยืนยันไหม", "model_used": "m",
              "tools_called": [], "pending_actions": [{**_ACTION, "message_id": "m2"}]}
    ui_client.cookies.update(_authed(lang="th"))
    with patch("celerp_ai.ui_routes.api.ai_conversation_query",
               AsyncMock(return_value=result)):
        r = await ui_client.post("/ai/chat",
                                 data={"query": "เพิ่มสินค้า", "conversation_id": "conv-1"})
    assert r.status_code == 200
    assert "การดำเนินการที่เสนอ" in r.text   # ai.action_proposal (th)
    assert "ยืนยัน" in r.text                  # btn.confirm (th)
    assert "ยกเลิก" in r.text                  # btn.dismiss (th)
    assert "Proposed action" not in r.text     # English source must not leak


@pytest.mark.asyncio
async def test_busy_message_resolves_in_thai(ui_client):
    err = APIError(429, "rate limited")
    ui_client.cookies.update(_authed(lang="th"))
    with patch("celerp_ai.ui_routes.api.ai_conversation_query", AsyncMock(side_effect=err)):
        r = await ui_client.post("/ai/chat",
                                 data={"query": "hi", "conversation_id": "conv-1"})
    assert r.status_code == 200
    assert "ผู้ช่วยกำลังไม่ว่างในขณะนี้" in r.text  # ai.busy (th)
    assert "The assistant is busy right now" not in r.text


# ── Action cards: what a person reads ────────────────────────────────────────

def _card_html(action: dict, lang: str = "en") -> str:
    from fasthtml.common import to_xml
    from celerp_ai.ui_routes import _action_card
    return to_xml(_action_card("conv-1", "m2", action, lang))


def test_action_card_shows_title_fields_and_next_step():
    html = _card_html({**_ACTION, "title": "Create item"})
    assert "Create item" in html
    assert "SKU" in html and "AGENT-1" in html
    assert "Name" in html and "Agent Widget" in html
    assert "Check the details, then confirm" in html
    assert "Proposed action" in html


def test_action_card_falls_back_to_readable_name_without_title():
    html = _card_html(_ACTION)
    assert "Create item items post" in html
    assert "create_item_items_post</" not in html


def test_action_card_hides_id_when_name_sibling_present_and_nests_lines():
    action = {
        "id": "prop_1", "name": "create_bill_bills_post", "title": "Create bill from receipt.jpg",
        "shown": {"body": {
            "contact_id": "c-1", "contact_name": "Supplier Co", "total": 842.0,
            "lines": [{"item_name": "Widget", "quantity": 2, "amount": 10.5}],
            "notes": None,
        }},
    }
    html = _card_html(action)
    assert "c-1" not in html
    assert "Supplier Co" in html
    assert "ai-action__sublist" in html
    assert "Item name: Widget" in html
    assert "Quantity: 2" in html
    assert "Notes" in html and "--" in html


def test_action_card_reads_records_nested_at_any_depth():
    """A record inside a list inside a record reads as labelled lines, never as raw data."""
    action = {"id": "prop_1", "name": "import_statement", "title": "Import", "shown": {"body": {
        "statements": [{"header": {"period_start": "2026-03-01", "currency": "USD"},
                        "lines": [{"line_date": "2026-03-02", "raw_csv_row": {"memo": "BANK FEE"},
                                   "tags": ["a", "b"], "ticked": True}]}]}}}
    html = _card_html(action)
    assert "{" not in html.split("ai-action__lines", 1)[1] and "[" not in html.split("ai-action__lines", 1)[1]
    assert "Period start: 2026-03-01" in html and "Memo: BANK FEE" in html and "a, b" in html


def test_bulk_preview_keeps_a_field_name_that_two_sections_share():
    """The same field name in the path and the body is two columns, each headed with its
    section; names held by one section keep the plain header."""
    records = [{"path": {"warehouse": "Path Shelf"}, "body": {"warehouse": "Body Shelf", "note": "n1"}},
               {"path": {"warehouse": "Path Two"}, "body": {"warehouse": "Body Two", "note": "n2"}}]
    html = _card_html({"id": "p", "name": "t", "title": "T", "for_each": True, "shown": {"records": records}})
    for value in ("Path Shelf", "Body Shelf", "Path Two", "Body Two"):
        assert value in html
    assert "Warehouse (Record)" in html and "Warehouse (Change)" in html
    assert "<th>Notes</th>" in html


def test_action_card_lists_warnings_before_the_buttons():
    action = {**_ACTION, "title": "Create bill",
              "warnings": ["The tax does not match the line totals."]}
    html = _card_html(action)
    assert "Check before confirming" in html
    assert "The tax does not match the line totals." in html
    assert html.index("ai-action__warnings") < html.index("/ai/confirm-action-ui")


def test_failed_record_card_has_no_buttons_and_says_why():
    action = {**_ACTION, "title": "Create item", "status": "failed",
              "error": "The action did not finish."}
    html = _card_html(action)
    assert "ai-action--failed" in html
    assert "The action did not finish." in html
    assert "This change was not applied." not in html
    assert "/ai/confirm-action-ui" not in html
    assert "Dismiss" not in html
    bare = _card_html({**_ACTION, "title": "Create item", "status": "failed"})
    assert t("ai.action_failed", "en") in bare


def test_action_card_formats_amounts_and_quantities():
    action = {
        "id": "prop_1", "name": "create_doc_docs_post", "title": "Create bill from Quick Parts Ltd",
        "shown": {"body": {
            "currency": "THB", "subtotal": 15.0, "tax": 1.5, "total": 20.0,
            "line_items": [{"name": "Bolt M6", "quantity": 1.0, "unit_price": 10.0, "line_total": 10.0}],
        }},
    }
    html = _card_html(action)
    assert "฿15.00" in html and "฿1.50" in html and "฿20.00" in html
    assert "Quantity: 1," in html
    assert f"{t('th.unit_price')}: ฿10.00" in html and f"{t('th.total')}: ฿10.00" in html
    assert ">15.0<" not in html and "1.0," not in html


def test_action_group_offers_confirm_all_only_for_several_open_cards():
    from fasthtml.common import to_xml
    from celerp_ai.ui_routes import _action_group
    one = to_xml(_action_group("conv-1", "m2", [_ACTION], "en"))
    assert "/ai/confirm-all-ui" not in one
    two = to_xml(_action_group("conv-1", "m2", [_ACTION, {**_ACTION, "id": "call-2"}], "en"))
    assert "/ai/confirm-all-ui" in two
    assert "Confirm all (2)" in two
    failed = {**_ACTION, "id": "call-3", "status": "failed", "error": "x"}
    mixed = to_xml(_action_group("conv-1", "m2", [_ACTION, failed], "en"))
    assert "/ai/confirm-all-ui" not in mixed


# ── The review table for a large proposal set ────────────────────────────────

def _bills(n: int, *, flagged: set[int] = frozenset()) -> list[dict]:
    return [{
        "id": f"p{i}", "name": "create_bill_docs_post", "title": f"Create bill from r{i}.jpg",
        "shown": {"body": {"contact_name": f"Vendor {i}", "issue_date": f"2026-09-0{i}",
                               "currency": "THB", "total": 10 * i}},
        "warnings": ["No date was found."] if i in flagged else [],
    } for i in range(1, n + 1)]


def _dom(n: int) -> str:
    return _action_dom_id("m2", f"p{n}")


def test_action_dom_id_is_css_safe_and_unique_per_message_and_call():
    ids = {_action_dom_id(m, c) for m in ("m1", "m 2#.:") for c in ("a b#c.d:e", "a b#c.d:f", "p1", "")}
    assert len(ids) == 8
    assert all(re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", i) for i in ids)
    assert _action_dom_id("m1", "p1") == _action_dom_id("m1", "p1")


def _group_html(actions: list[dict]) -> str:
    from fasthtml.common import to_xml
    from celerp_ai.ui_routes import _action_group
    return to_xml(_action_group("conv-1", "m2", actions, "en"))


def test_action_group_renders_review_table_past_five_proposals():
    html = _group_html(_bills(6, flagged={2}))
    assert 'id="ai-actions-m2"' in html and "ai-action-table" in html
    assert html.count('class="bulk-select"') == 6
    # Flagged rows start unticked with the reason in the Checks column.
    row2 = html[html.index(f'id="{_dom(2)}"'):html.index(f'id="{_dom(3)}"')]
    assert "checked" not in row2 and "No date was found." in row2
    row1 = html[html.index(f'id="{_dom(1)}"'):html.index(f'id="{_dom(2)}"')]
    assert "checked" in row1
    assert "Vendor 3" in html and "฿30.00" in html and "2026-09-03" in html
    # The shared bulk toolbar posts the ticked ids to the chunked confirm route.
    assert "/ai/confirm-all-ui/conv-1/m2?view=table" in html
    assert "Confirm selected" in html and "bulk-select-all" in html
    assert 'id="ai-tail-m2"' in html
    assert "ai-action__card" not in html


def test_action_group_keeps_cards_up_to_five_proposals():
    html = _group_html(_bills(5))
    assert "ai-action-table" not in html
    assert html.count('class="ai-action ai-action__card"') == 5
    assert "Confirm all (5)" in html
    assert "/ai/confirm-all-ui/conv-1/m2?view=cards" in html
    assert html.count('name="selected"') == 5


def test_action_table_failed_record_has_no_checkbox():
    actions = _bills(6)
    actions[0] = {**actions[0], "status": "failed", "error": "The model stopped."}
    html = _group_html(actions)
    assert html.count('class="bulk-select"') == 5
    row = html[html.index(f'id="{_dom(1)}"'):html.index(f'id="{_dom(2)}"')]
    assert "Failed" in row and "The model stopped." in row


def test_action_table_retryable_is_actionable_but_not_preselected():
    actions = _bills(6)
    actions[0] = {**actions[0], "status": "retryable", "error": "Result was uncertain."}
    html = _group_html(actions)
    row = html[html.index(f'id="{_dom(1)}"'):html.index(f'id="{_dom(2)}"')]
    assert 'class="bulk-select"' in row
    assert "checked" not in row
    assert "Retry" in row and "Result was uncertain." in row
    assert "Dismiss selected" in html
    assert "/ai/dismiss-all-ui/conv-1/m2" in html


# ── POST /ai/confirm-all-ui/{conversation}/{message}: chunked bulk confirm ───

def _ok(i: int) -> dict:
    return {"tool_call_id": f"p{i}", "name": "create_bill_docs_post", "title": f"Create bill from r{i}.jpg",
            "ok": True, "status": 201, "data": {"id": f"doc:{i}", "doc_number": f"BILL-{i}"}, "error": None}


@pytest.mark.asyncio
async def test_confirm_all_runs_the_first_chunk_and_chains_the_rest(ui_client):
    ids = [f"p{i}" for i in range(1, 13)]
    result = {"results": [_ok(i) for i in range(1, 11)], "completed": 10, "failed": 0}
    ui_client.cookies.update(_authed())
    with patch("celerp_ai.ui_routes.api.ai_confirm_all", AsyncMock(return_value=result)) as call:
        r = await ui_client.post("/ai/confirm-all-ui/conv-1/m2?view=table",
                                 data={"selected": ids})
    assert r.status_code == 200, r.text
    assert call.await_args.args[2:] == ("conv-1", "m2")
    assert call.await_args.kwargs["tool_call_ids"] == ids[:10]
    # Progress line plus a form that fires on load with the remaining ids and the tally.
    assert "Applying 10 of 12." in r.text
    assert 'hx-trigger="load"' in r.text
    assert 'hx-post="/ai/confirm-all-ui/conv-1/m2?view=table"' in r.text
    assert 'name="selected" value="p11"' in r.text and 'name="selected" value="p12"' in r.text
    assert 'name="selected" value="p1"' not in r.text
    assert 'name="completed" value="10"' in r.text
    assert 'name="doc_ids" value="doc:1,doc:2,doc:3,doc:4,doc:5,doc:6,doc:7,doc:8,doc:9,doc:10"' in r.text
    # Each finished row loses its checkbox and gains a status badge with a record link.
    assert f'hx-swap-oob="true" id="{_dom(1)}-pick"' in r.text
    assert f'id="{_dom(1)}-status"' in r.text and "Applied" in r.text
    assert 'href="/docs/doc:1"' in r.text and 'href="/docs/doc:10"' in r.text
    assert _dom(11) not in r.text


@pytest.mark.asyncio
async def test_confirm_all_last_chunk_shows_tally_and_drafts_link(ui_client):
    result = {"results": [_ok(11), _ok(12)], "completed": 2, "failed": 0}
    ui_client.cookies.update(_authed())
    with patch("celerp_ai.ui_routes.api.ai_confirm_all", AsyncMock(return_value=result)):
        r = await ui_client.post("/ai/confirm-all-ui/conv-1/m2?view=table", data={
            "selected": ["p11", "p12"], "completed": "10", "failed": "0",
            "doc_ids": ",".join(f"doc:{i}" for i in range(1, 11)),
        })
    assert r.status_code == 200, r.text
    assert t("ai.confirm_all_done", "en", completed=12) in r.text
    assert "not applied" not in r.text and "marked Failed" not in r.text
    assert "hx-trigger" not in r.text
    assert "Open these 12 drafts" in r.text
    assert 'href="/docs?view=drafts&amp;ids=' + ",".join(f"doc:{i}" for i in range(1, 13)) + '"' in r.text


@pytest.mark.asyncio
async def test_confirm_all_cards_view_replaces_each_card(ui_client):
    result = {
        "results": [
            {"tool_call_id": "p1", "name": "create_contact_crm_contacts_post", "title": "Add vendor Supplier Co",
             "ok": True, "status": 201, "data": {"name": "Supplier Co", "id": "contact:1"}, "error": None},
            {"tool_call_id": "p2", "name": "create_bill_docs_post", "title": "Create bill from receipt.jpg",
             "ok": False, "status": 422, "data": None,
             "error": {"code": "validation_failed", "message": "total is required"}},
        ],
        "completed": 1, "failed": 1,
    }
    ui_client.cookies.update(_authed())
    with patch("celerp_ai.ui_routes.api.ai_confirm_all", AsyncMock(return_value=result)) as call:
        r = await ui_client.post("/ai/confirm-all-ui/conv-1/m2?view=cards",
                                 data={"selected": ["p1", "p2"]})
    assert call.await_args.kwargs["tool_call_ids"] == ["p1", "p2"]
    assert r.status_code == 200
    assert t("ai.confirm_all_result", "en", completed=1, failed=1) in r.text
    assert f'hx-swap-oob="true" id="{_dom(1)}"' in r.text
    assert "Add vendor Supplier Co" in r.text and "ai-action__done" in r.text
    assert 'href="/contacts/contact:1"' in r.text
    assert "Create bill from receipt.jpg" in r.text and "total is required" in r.text
    assert "Open these" not in r.text


@pytest.mark.asyncio
async def test_confirm_all_nothing_pending_shows_expired_tail(ui_client):
    err = APIError(409, "Nothing is pending.", {"code": "action_not_pending"})
    ui_client.cookies.update(_authed())
    with patch("celerp_ai.ui_routes.api.ai_confirm_all", AsyncMock(side_effect=err)):
        r = await ui_client.post("/ai/confirm-all-ui/conv-1/m2?view=cards",
                                 data={"selected": "p1"})
    assert r.status_code == 200
    assert "already handled or has expired" in r.text
    assert "hx-trigger" not in r.text
    empty = await ui_client.post("/ai/confirm-all-ui/conv-1/m2?view=table", data={})
    assert "already handled or has expired" in empty.text


@pytest.mark.asyncio
async def test_confirm_all_pending_dependency_stays_actionable(ui_client):
    result = {
        "results": [{
            "tool_call_id": "p1", "name": "create_doc_docs_post",
            "title": "Create bill", "ok": False, "status": 409,
            "action_status": "pending", "data": None,
            "error": {"code": "action_dependency_not_ready",
                      "message": "Confirm the required earlier action first."},
        }],
        "completed": 0, "failed": 0, "attention": 1,
    }
    ui_client.cookies.update(_authed())
    with patch("celerp_ai.ui_routes.api.ai_confirm_all", AsyncMock(return_value=result)):
        r = await ui_client.post(
            "/ai/confirm-all-ui/conv-1/m2?view=table",
            data={"selected": ["p1"]},
        )
    assert "0 applied, 0 failed, 1 need attention." in r.text
    assert "Confirm the required earlier action first." in r.text
    assert 'class="bulk-select"' in r.text


@pytest.mark.asyncio
async def test_dismiss_all_refreshes_canonical_thread(ui_client):
    ui_client.cookies.update(_authed())
    with patch("celerp_ai.ui_routes.api.ai_dismiss_all",
               AsyncMock(return_value={"dismissed": ["p1", "p2"]})) as dismiss:
        r = await ui_client.post(
            "/ai/dismiss-all-ui/conv-1/m2",
            data={"selected": ["p1", "p2"]},
        )
    assert r.headers["HX-Refresh"] == "true"
    assert dismiss.await_args.args[-1] == ["p1", "p2"]


@pytest.mark.asyncio
async def test_confirm_all_api_failure_stops_the_run_with_the_tally(ui_client):
    err = APIError(502, "The API is down.", {"code": "upstream_unavailable", "message": "The API is down."})
    ui_client.cookies.update(_authed())
    with patch("celerp_ai.ui_routes.api.ai_confirm_all", AsyncMock(side_effect=err)):
        r = await ui_client.post("/ai/confirm-all-ui/conv-1/m2?view=table", data={
            "selected": ["p11", "p12"], "completed": "9", "failed": "1", "doc_ids": "doc:1",
        })
    assert t("ai.confirm_all_result", "en", completed=9, failed=1) in r.text
    assert "The API is down." in r.text
    assert "hx-trigger" not in r.text
    assert "Open these 1 drafts" in r.text


# ── Sidebar: conversations with open proposals ───────────────────────────────

@pytest.mark.asyncio
async def test_conversations_list_failure_is_not_empty_state(ui_client):
    ui_client.cookies.update(_authed())
    with patch("celerp_ai.ui_routes.api.ai_conversations_list",
               AsyncMock(side_effect=APIError(502, "down"))):
        r = await ui_client.get("/ai/conversations-list")
    assert t("ai.conversations_load_failed", "en") in r.text
    assert "Retry" in r.text
    assert "No conversations yet." not in r.text


@pytest.mark.asyncio
async def test_memory_failure_has_retry_and_no_clear(ui_client):
    ui_client.cookies.update(_authed())
    with patch("celerp_ai.ui_routes.api.ai_memory_get",
               AsyncMock(side_effect=APIError(502, "down"))):
        r = await ui_client.get("/ai/memory-panel")
    assert t("ai.memory_load_failed", "en") in r.text
    assert "Retry" in r.text
    assert "Clear All Memory" not in r.text


@pytest.mark.asyncio
async def test_conversations_list_shows_pending_count(ui_client):
    convs = [{"id": "c1", "title": "Receipts", "pending_count": 7},
             {"id": "c2", "title": "Questions", "pending_count": 0}]
    ui_client.cookies.update(_authed())
    with patch("celerp_ai.ui_routes.api.ai_conversations_list", AsyncMock(return_value=convs)):
        r = await ui_client.get("/ai/conversations-list")
    assert r.status_code == 200
    assert r.text.count("ai-sidebar__badge") == 1
    assert '>7</span>' in r.text and "7 open proposals" in r.text


# ── Reading jobs: /ai/chat 202 and /ai/proposals-ui ──────────────────────────

@pytest.mark.asyncio
async def test_ai_page_status_failure_is_not_showcase(ui_client):
    patches = _patch_page(ai_quota_status=AsyncMock(side_effect=APIError(502, "down")))
    _apply(patches)
    ui_client.cookies.update(_authed())
    try:
        r = await ui_client.get("/ai")
    finally:
        _stop(patches)
    assert t("ai.service_unavailable", "en") in r.text
    assert "ai-showcase__terminal" not in r.text


@pytest.mark.asyncio
async def test_quota_status_proxy_failure_is_unknown(ui_client):
    ui_client.cookies.update(_authed())
    with patch("celerp_ai.ui_routes.api.ai_quota_status",
               AsyncMock(side_effect=APIError(502, "down"))):
        r = await ui_client.get("/ai/quota-status")
    assert r.status_code == 200
    assert r.json() == {"unknown": True}


@pytest.mark.asyncio
async def test_chat_with_receipts_renders_progress_bubble(ui_client):
    ui_client.cookies.update(_authed())
    with patch("celerp_ai.ui_routes.api.ai_conversation_query",
               AsyncMock(return_value={"job_id": "job-1", "message_id": "m1"})):
        r = await ui_client.post("/ai/chat", data={
            "query": "", "conversation_id": "conv-1", "file_ids": "f1,f2,f3", "document_mode": "receipts",
        })
    assert r.status_code == 200
    assert 'data-job-id="job-1"' in r.text
    assert "Reading files: 0 of 3 finished." in r.text
    assert 'hx-post="/ai/proposals-ui?conversation=conv-1&amp;job=job-1"' in r.text
    assert "You can keep working." in r.text


@pytest.mark.asyncio
async def test_proposals_ui_keeps_polling_while_running(ui_client):
    job = {"id": "job-1", "status": "running", "total_files": 4,
           "completed_files": 1, "failed_files": 1, "proposal_message_id": None}
    ui_client.cookies.update(_authed())
    with patch("celerp_ai.ui_routes.api.ai_batch_status", AsyncMock(return_value=job)), \
         patch("celerp_ai.ui_routes.api.ai_job_proposals", AsyncMock()) as proposals:
        r = await ui_client.post("/ai/proposals-ui?conversation=conv-1&job=job-1")
    proposals.assert_not_awaited()
    assert "Reading files: 2 of 4 finished." in r.text
    assert "load delay:5s" in r.text
    assert "width:50%" in r.text


@pytest.mark.asyncio
async def test_proposals_ui_renders_summary_and_cards_when_done(ui_client):
    job = {"id": "job-1", "status": "completed", "total_files": 2,
           "completed_files": 2, "failed_files": 0, "proposal_message_id": None}
    proposals = {"message_id": "m9", "answer": "Two bills are ready to confirm.",
                 "pending_actions": [
                     {"id": "prop_1", "name": "create_bill_bills_post", "title": "Create bill from a.jpg",
                      "arguments": {"body": {"total": 10}}, "warnings": [], "file_id": "f1"},
                     {"id": "prop_2", "name": "create_bill_bills_post", "title": "Create bill from b.jpg",
                      "arguments": {"body": {"total": 20}}, "warnings": ["No date was found."], "file_id": "f2"},
                 ]}
    ui_client.cookies.update(_authed())
    with patch("celerp_ai.ui_routes.api.ai_batch_status", AsyncMock(return_value=job)), \
         patch("celerp_ai.ui_routes.api.ai_job_proposals", AsyncMock(return_value=proposals)):
        r = await ui_client.post("/ai/proposals-ui?conversation=conv-1&job=job-1")
    assert r.status_code == 200
    assert "2 of 2 files were read." in r.text
    assert "Two bills are ready to confirm." in r.text
    assert "Create bill from a.jpg" in r.text and "Create bill from b.jpg" in r.text
    assert "No date was found." in r.text
    assert "/ai/confirm-all-ui/conv-1/m9?view=cards" in r.text
    assert "Confirm all (2)" in r.text


@pytest.mark.asyncio
async def test_proposals_ui_failed_job_is_an_error_bubble(ui_client):
    job = {"id": "job-1", "status": "failed", "total_files": 2, "completed_files": 0,
           "failed_files": 2, "error": "Every file failed to read."}
    ui_client.cookies.update(_authed())
    with patch("celerp_ai.ui_routes.api.ai_batch_status", AsyncMock(return_value=job)):
        r = await ui_client.post("/ai/proposals-ui?conversation=conv-1&job=job-1")
    assert "ai-msg--error" in r.text
    assert "Every file failed to read." in r.text
    assert "Attach files and try again" in r.text
    assert "hx-post" not in r.text


@pytest.mark.asyncio
async def test_proposals_ui_api_error_shows_message(ui_client):
    job = {"id": "job-1", "status": "completed", "total_files": 1,
           "completed_files": 1, "failed_files": 0, "proposal_message_id": None}
    err = APIError(409, "The bill capability is not available.", {"code": "capability_unavailable"})
    ui_client.cookies.update(_authed())
    with patch("celerp_ai.ui_routes.api.ai_batch_status", AsyncMock(return_value=job)), \
         patch("celerp_ai.ui_routes.api.ai_job_proposals", AsyncMock(side_effect=err)):
        r = await ui_client.post("/ai/proposals-ui?conversation=conv-1&job=job-1")
    assert "1 of 1 files were read." in r.text
    assert ">The bill capability is not available.<" in r.text


@pytest.mark.asyncio
async def test_thread_orders_jobs_between_messages_and_marks_errors(ui_client):
    detail = {
        "id": "conv-1",
        "messages": [
            {"id": "m1", "role": "user", "content": "", "file_ids": ["f1"],
             "created_at": "2026-09-20T10:00:00"},
            {"id": "m2", "role": "assistant", "content": "The model timed out.", "error": True,
             "created_at": "2026-09-20T10:03:00"},
        ],
        "jobs": [{"id": "job-1", "status": "completed", "total_files": 1, "completed_files": 1,
                  "failed_files": 0, "proposal_message_id": "m2",
                  "created_at": "2026-09-20T10:01:00"}],
    }
    patches = _patch_page(ai_conversation_get=AsyncMock(return_value=detail))
    _apply(patches)
    ui_client.cookies.update(_authed())
    try:
        r = await ui_client.get("/ai?conversation=11111111-1111-4111-8111-111111111111")
    finally:
        _stop(patches)
    assert r.status_code == 200
    assert t("ai.attached_files") in r.text
    assert "1 of 1 files were read." in r.text
    assert "ai-msg--error" in r.text
    assert r.text.index(t("ai.attached_files")) < r.text.index("1 of 1 files") < r.text.index("timed out")


def test_chat_view_has_no_gif_and_an_upload_error_slot():
    from fasthtml.common import to_xml
    from celerp_ai.ui_routes import _chat_view
    html = to_xml(_chat_view(lang="en"))
    assert "image/gif" not in html
    assert 'id="ai-upload-error"' in html
    from test_helpers import script_cfg
    assert script_cfg(html, "var CELERP_AI_TEXT")["upload_failed"] == t("ai.upload_failed", "en")


# ── AI settings: per-user usage ─────────────────────────────────────────────

_USAGE = {
    "period": {"kind": "month", "start": "2026-10-01"},
    "users": [
        {"user_id": "u2", "user_name": "Staff", "query_count": 1, "credits_used": 2,
         "last_query_at": "2026-10-20T09:00:00+00:00"},
        {"user_id": "u1", "user_name": "Owner", "query_count": 3, "credits_used": 4, "last_query_at": None},
    ],
}


async def _settings_content(ui_client, *, role="owner", status=None, usage=None, company=None):
    status_mock = (status if isinstance(status, AsyncMock)
                   else AsyncMock(return_value=_CLOUD_STATUS if status is None else status))
    usage_mock = usage if isinstance(usage, AsyncMock) else AsyncMock(return_value=usage or _USAGE)
    patches = _patch_page(
        ai_quota_status=status_mock, ai_usage_stats=usage_mock,
        get_company=AsyncMock(return_value=company or {"settings": {}}),
    )
    _apply(patches)
    ui_client.cookies.update(_authed(role))
    try:
        r = await ui_client.get("/ai/settings-content")
    finally:
        _stop(patches)
    return r, status_mock, usage_mock


@pytest.mark.asyncio
async def test_usage_table_states_period_and_right_aligns_numbers(ui_client):
    r, status_mock, usage_mock = await _settings_content(ui_client)
    assert r.status_code == 200
    html = r.text
    assert usage_mock.await_args.kwargs.get("period") == "month"
    assert status_mock.await_count == 1
    assert t("page.this_months_usage", "en") in html
    assert t("ai.usage_period_month", "en", date="2026-10-01") in html
    assert t("ai.usage_scope_note", "en") in html
    assert 'class="data-table' in html
    for cls in ("td-right", "td-left", "th-center"):
        assert cls not in html
    assert html.count("cell--number") == 9  # three headers, three figures per row
    assert ">--<" in html  # missing last question
    assert html.index("Staff") < html.index("Owner")


@pytest.mark.asyncio
async def test_usage_table_marks_questions_not_yet_confirmed(ui_client):
    """Questions whose charge is not confirmed are shown beside confirmed usage,
    never folded into it; those the service can no longer confirm are named."""
    users = [{**_USAGE["users"][0], "pending_count": 2, "unresolved_count": 1},
             {**_USAGE["users"][1], "pending_count": 0, "unresolved_count": 0}]
    r, _, _ = await _settings_content(ui_client, usage={**_USAGE, "users": users})
    html = r.text
    assert t("th.unconfirmed", "en") in html
    assert ">3<" in html  # 2 awaiting + 1 unresolved, its own column
    assert t("ai.usage_unconfirmed_note", "en") in html
    assert t("ai.usage_unresolved_note", "en", count=1) in html


@pytest.mark.asyncio
async def test_usage_table_without_unconfirmed_questions_adds_no_note(ui_client):
    r, _, _ = await _settings_content(ui_client)
    assert t("ai.usage_unconfirmed_note", "en") not in r.text
    assert t("ai.usage_unresolved_note", "en", count=1).removeprefix("1") not in r.text


@pytest.mark.asyncio
async def test_usage_table_free_all_time(ui_client):
    usage = {"period": {"kind": "all", "start": None}, "users": _USAGE["users"]}
    r, _, usage_mock = await _settings_content(
        ui_client, status={**_CLOUD_STATUS, "tier": "free", "base_limit": 30}, usage=usage)
    assert usage_mock.await_args.kwargs.get("period") == "all"
    assert t("ai.usage_all_time", "en") in r.text
    assert t("ai.usage_period_all", "en") in r.text
    assert t("ai.usage_scope_note", "en") in r.text
    assert t("page.this_months_usage", "en") not in r.text


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [
    AsyncMock(side_effect=APIError(502, "down")),
    AsyncMock(return_value={"unknown": True}),
    AsyncMock(return_value={"disconnected": True}),
])
async def test_usage_period_falls_back_to_month_when_status_unknown(ui_client, status):
    r, _, usage_mock = await _settings_content(ui_client, status=status)
    assert r.status_code == 200
    assert usage_mock.await_args.kwargs.get("period") == "month"
    assert t("page.this_months_usage", "en") in r.text


@pytest.mark.asyncio
async def test_usage_table_load_error_shows_message(ui_client):
    r, _, _ = await _settings_content(ui_client, usage=AsyncMock(side_effect=APIError(500, "boom")))
    assert r.status_code == 200
    assert t("msg.could_not_load_usage_data", "en") in r.text
    assert t("page.quota", "en") in r.text


@pytest.mark.asyncio
async def test_usage_table_hidden_without_manage_users(ui_client):
    r, _, usage_mock = await _settings_content(ui_client, role="viewer")
    assert r.status_code == 200
    assert usage_mock.await_count == 0
    assert t("page.this_months_usage", "en") not in r.text


@pytest.mark.asyncio
async def test_a_started_question_shows_a_pending_bubble_that_polls_its_state(ui_client):
    ui_client.cookies.update(_authed())
    with patch("celerp_ai.ui_routes.api.ai_conversation_query",
               AsyncMock(return_value={"job_id": "q-1", "message_id": "q-1"})):
        r = await ui_client.post("/ai/chat", data={"query": "How do I add a supplier?", "conversation_id": "conv-1"})
    assert r.status_code == 200
    assert "ai-msg--pending" in r.text
    assert "/ai/question-ui?conversation=conv-1&amp;question=q-1" in r.text
    assert r.headers.get("X-AI-Clear-Composer") == "1"


def _state(**kw) -> dict:
    return {"state": "running", "promoted": False, "waiting": None, "notice": None, "message": None,
            "asked": {"id": "q-1", "content": "How many open invoices?", "file_ids": None}, **kw}


async def _poll(ui_client, state=None, error=None):
    ui_client.cookies.update(_authed())
    mock = AsyncMock(side_effect=error) if error else AsyncMock(return_value=state)
    with patch("celerp_ai.ui_routes.api.ai_question_state", mock), \
            patch("celerp_ai.ui_routes._plan_counts", AsyncMock(return_value={})):
        return await ui_client.get("/ai/question-ui?conversation=conv-1&question=q-1")


@pytest.mark.asyncio
async def test_a_running_question_keeps_polling_and_shows_stop_once_promoted(ui_client):
    r = await _poll(ui_client, _state())
    assert "ai-msg--pending" in r.text and "load delay:2s" in r.text
    assert t("ai.stop", "en") not in r.text
    r = await _poll(ui_client, _state(promoted=True, notice="Keeps working"))
    assert "Keeps working" in r.text
    assert "/ai/jobs-ui/q-1/cancel" in r.text


@pytest.mark.asyncio
async def test_an_interrupted_question_offers_ask_again_with_its_own_text(ui_client):
    r = await _poll(ui_client, _state(state="interrupted"))
    assert t("ai.question_interrupted", "en") in r.text
    assert "ai-msg__again" in r.text and "How many open invoices?" in r.text and "q-1" in r.text


@pytest.mark.asyncio
async def test_an_ended_question_is_swapped_for_its_reply(ui_client):
    message = {"id": "a-1", "role": "assistant", "content": "You have 3.", "error": False,
               "pending_actions": [], "help_pages": None}
    r = await _poll(ui_client, _state(state="answered", message=message))
    assert "You have 3." in r.text and "ai-msg--pending" not in r.text
    failed = {**message, "content": "You stopped this question.", "error": True, "retryable": True}
    r = await _poll(ui_client, _state(state="failed", message=failed))
    assert "ai-msg--error" in r.text and "ai-msg__again" in r.text


@pytest.mark.asyncio
async def test_a_question_refused_in_its_job_is_shown_as_a_refused_send_is(ui_client):
    message = {"id": "a-1", "role": "assistant", "content": "", "error": True,
               "refusal": {"code": "quota_exceeded", "tier": "ai", "base_limit": 200}, "refusal_status": 402}
    r = await _poll(ui_client, _state(state="failed", message=message))
    assert "ai-upgrade-cta" in r.text
    busy = {**message, "refusal": {"message": "rate limited"}, "refusal_status": 429}
    r = await _poll(ui_client, _state(state="failed", message=busy))
    assert t("ai.busy", "en") in r.text


@pytest.mark.asyncio
async def test_a_failed_state_read_keeps_the_bubble_polling_and_says_why(ui_client):
    r = await _poll(ui_client, error=APIError(502, "The AI service is down"))
    assert "ai-msg--pending" in r.text and "The AI service is down" in r.text
    r = await _poll(ui_client, error=APIError(404, "gone"))
    assert r.text == ""


@pytest.mark.asyncio
async def test_a_reading_job_has_stop_while_it_runs_and_continue_once_stopped(ui_client):
    from fasthtml.common import to_xml

    from celerp_ai.ui_routes import _job_bubble
    running = {"id": "j-1", "status": "running", "total_files": 5, "completed_files": 1, "failed_files": 0}
    html = to_xml(_job_bubble(running, "conv-1"))
    assert "/ai/jobs-ui/j-1/cancel" in html and "/ai/jobs-ui/j-1/resume" not in html
    html = to_xml(_job_bubble({**running, "status": "cancelled"}, "conv-1"))
    assert "/ai/jobs-ui/j-1/resume" in html and "hx-get" not in html
    assert t("ai.job_stopped", "en", done=1, total=5) in html


# ── One bill per file: the plan's tip before upload and after a multi-bill read ──

def _tip_texts(tier: str) -> dict:
    """The bills tip each plan should read, from the catalog."""
    from ui.components.cloud_gate import subscribe_url
    return {
        "rule": t("ai.bills_each_file_free" if tier == "free" else "ai.bills_each_file"),
        "many": t("ai.bills_many_at_once"),
        "upsell": t("ai.bills_upsell", plan="Connect + AI"),
        "action": f'href="{html.escape(subscribe_url("ai"))}"',
    }


@pytest.mark.parametrize("tier,many,upsell", [
    ("free", False, True), ("cloud", False, True), ("ai", True, False), ("team", True, False),
])
@pytest.mark.asyncio
async def test_composer_tells_the_bills_rule_for_the_plan(ui_client, tier, many, upsell):
    """Under the drop zone: each bill in its own file at 1 credit a file. A plan that
    reads several files says so; a one-file plan is offered Connect + AI instead."""
    patches = _patch_page(ai_quota_status=AsyncMock(return_value={**_CLOUD_STATUS, "tier": tier}))
    _apply(patches)
    ui_client.cookies.update(_authed())
    try:
        r = await ui_client.get("/ai")
    finally:
        _stop(patches)
    text = _tip_texts(tier)
    composer = r.text[r.text.index('id="ai-chat-form"'):]
    assert text["rule"] in composer
    assert (text["many"] in composer) is many
    assert (text["upsell"] in composer) is upsell
    assert (text["action"] in composer) is upsell
    if upsell:
        assert t("msg.get_the_ai_plan") in composer and 'target="_blank"' in composer


@pytest.mark.parametrize("tier", [None, "", "enterprise"])
def test_a_plan_not_known_gets_the_rule_alone(tier):
    from celerp_ai.ui_routes import _bills_tip
    page = to_xml(_bills_tip(tier, "en", "form-hint"))
    assert t("ai.bills_each_file") in page
    assert t("ai.bills_many_at_once") not in page
    assert "ai-upgrade-cta" not in page


def _multi_bill_job(count) -> dict:
    return {"id": "job-1", "status": "completed", "total_files": 2, "completed_files": 2,
            "failed_files": 0, "proposal_message_id": None,
            "files": [{"file_id": "f1", "bill_count": count}, {"file_id": "f2", "bill_count": 1}]}


_PROPOSALS = {"message_id": "m9", "answer": "stack.pdf seems to hold 3 bills.", "pending_actions": []}


@pytest.mark.parametrize("status,many,upsell", [
    ({"tier": "free"}, False, True), ({"tier": "cloud"}, False, True),
    ({"tier": "ai"}, True, False), ({"unknown": True}, False, False), (APIError(502, "down"), False, False),
])
@pytest.mark.asyncio
async def test_a_multi_bill_read_carries_the_plans_tip(ui_client, status, many, upsell):
    """A finished job with a file of several bills shows the tip as a notice beneath the
    reply: the rule, then what the plan allows; an unknown plan gets the rule alone."""
    quota = AsyncMock(side_effect=status) if isinstance(status, Exception) else AsyncMock(return_value=status)
    ui_client.cookies.update(_authed())
    with patch("celerp_ai.ui_routes.api.ai_batch_status", AsyncMock(return_value=_multi_bill_job(3))), \
         patch("celerp_ai.ui_routes.api.ai_job_proposals", AsyncMock(return_value=_PROPOSALS)), \
         patch("celerp_ai.ui_routes.api.ai_quota_status", quota):
        r = await ui_client.post("/ai/proposals-ui?conversation=conv-1&job=job-1")
    assert r.status_code == 200
    text = _tip_texts(status.get("tier", "") if isinstance(status, dict) else "")
    reply = r.text.index(_PROPOSALS["answer"])
    notice = r.text.index("flash--warning")
    assert notice > reply
    assert text["rule"] in r.text[notice:]
    assert (text["many"] in r.text) is many
    assert (text["upsell"] in r.text) is upsell
    assert (text["action"] in r.text) is upsell


@pytest.mark.parametrize("count", [1, None])
@pytest.mark.asyncio
async def test_no_multi_bill_notice_when_every_file_held_one_bill(ui_client, count):
    quota = AsyncMock(return_value={"tier": "free"})
    ui_client.cookies.update(_authed())
    with patch("celerp_ai.ui_routes.api.ai_batch_status", AsyncMock(return_value=_multi_bill_job(count))), \
         patch("celerp_ai.ui_routes.api.ai_job_proposals", AsyncMock(return_value=_PROPOSALS)), \
         patch("celerp_ai.ui_routes.api.ai_quota_status", quota):
        r = await ui_client.post("/ai/proposals-ui?conversation=conv-1&job=job-1")
    assert "flash--warning" not in r.text
    assert t("ai.bills_each_file_free") not in r.text
    quota.assert_not_awaited()


def test_a_reloaded_thread_keeps_the_multi_bill_notice_under_the_reply():
    from celerp_ai.ui_routes import _thread
    job = {**_multi_bill_job(2), "proposal_message_id": "m9", "created_at": "2026-11-08T10:00:00"}
    reply = {"id": "m9", "role": "assistant", "content": "stack.pdf seems to hold 2 bills.",
             "created_at": "2026-11-08T10:01:00",
             "pending_actions": [{"id": "p1", "name": "create_doc_docs_post", "title": "Create bill",
                                  "arguments": {"body": {}}, "warnings": []}]}
    page = "".join(to_xml(ft) for ft in _thread([reply], [job], "conv-1", "en", "cloud"))
    text = _tip_texts("cloud")
    assert page.index(reply["content"]) < page.index("flash--warning") < page.index("ai-action-group")
    assert text["upsell"] in page and text["action"] in page
    other = {**reply, "id": "m10"}
    assert "flash--warning" not in "".join(to_xml(ft) for ft in _thread([other], [job], "conv-1", "en", "cloud"))


# ── The edges of the routes: session, refusals, what is sent on ─────────────

@pytest.mark.asyncio
async def test_older_actions_follow_the_session_and_say_why_a_load_failed(ui_client):
    """No session: sign-in, and nothing is read. A session the API no longer takes is
    never shown as a failed load. Any other failure says why above the button."""
    older = AsyncMock(side_effect=[APIError(401, "Session expired"), APIError(500, "The read failed")])
    ui_client.cookies.clear()
    with patch("celerp_ai.ui_routes.api.ai_older_actions", older):
        away = await ui_client.get("/ai/older-actions-ui", params={"conversation": "c1"})
        assert away.status_code in (302, 401) and "/login" in (away.headers.get("HX-Redirect") or away.headers["location"])
        older.assert_not_called()
        ui_client.cookies.update(_authed())
        ended = await ui_client.get("/ai/older-actions-ui", params={"conversation": "c1"})
        failed = await ui_client.get("/ai/older-actions-ui", params={"conversation": "c1"})
    assert ended.status_code != 200 and "Show older actions" not in ended.text
    assert failed.status_code == 200 and "Show older actions" in failed.text
    assert 'class="ai-older-actions__notice">The read failed<' in failed.text


def test_the_older_actions_button_carries_its_cursor_whole():
    """The cursor's time has a + and a conversation may be named in any script: the
    address the button loads reads back as the same three values."""
    import html
    from urllib.parse import parse_qs, urlsplit
    from celerp_ai.ui_routes import _older_actions_button
    cursor = {"before_at": "2026-11-01T10:00:00+00:00", "before_id": "ก&b#1"}
    address = re.search(r'hx-get="([^"]+)"', to_xml(_older_actions_button("c é&1", cursor, "en"))).group(1)
    assert parse_qs(urlsplit(html.unescape(address)).query) == {
        "conversation": ["c é&1"], "before_at": [cursor["before_at"]], "before_id": [cursor["before_id"]]}


@pytest.mark.asyncio
@pytest.mark.parametrize("form,again", [({}, False), ({"run_again": "1"}, True)])
async def test_confirm_runs_a_change_again_only_when_the_form_says_so(ui_client, form, again):
    confirm = AsyncMock(return_value={"ok": True, "status": 200, "title": "Create item", "data": {}, "error": None})
    ui_client.cookies.update(_authed())
    with patch("celerp_ai.ui_routes.api.ai_confirm_action", confirm):
        r = await ui_client.post("/ai/confirm-action-ui", data={
            "conversation_id": "conv-1", "message_id": "m2", "tool_call_id": "call-1", **form})
    assert r.status_code == 200
    assert confirm.await_args.kwargs == {"run_again": again}


def test_the_run_button_reads_retry_only_for_a_retryable_change():
    from celerp_ai.ui_routes import _action_buttons
    first = to_xml(_action_buttons("c", "m", "call-1", "pending", "en"))
    retry = to_xml(_action_buttons("c", "m", "call-1", "retryable", "en"))
    assert f'>{t("btn.confirm")}<' in first and f'>{t("btn.retry")}<' not in first
    assert f'>{t("btn.retry")}<' in retry and f'>{t("btn.confirm")}<' not in retry


@pytest.mark.asyncio
async def test_chat_links_each_file_the_answer_offers(ui_client):
    result = {"answer": "Here is the template.", "model_used": "m", "tools_called": [], "pending_actions": [],
              "downloads": ["/accounting/import/template"]}
    ui_client.cookies.update(_authed())
    with patch("celerp_ai.ui_routes.api.ai_conversation_query", AsyncMock(return_value=result)):
        r = await ui_client.post("/ai/chat", data={"query": "template?", "conversation_id": "conv-1"})
    assert r.status_code == 200
    assert re.search(rf'<a [^>]*href="/accounting/import/template"[^>]*>{re.escape(t("ai.download_file"))}<', r.text)


@pytest.mark.asyncio
async def test_an_upload_is_kept_by_the_kind_its_name_says_not_the_one_the_browser_sent(ui_client):
    sent = AsyncMock(return_value={"file_ids": ["f1"]})
    ui_client.cookies.update(_authed())
    with patch("celerp_ai.ui_routes.api.ai_upload", sent):
        r = await ui_client.post("/ai/upload", files=[("files", ("bill.PDF", b"%PDF-1.4", "application/octet-stream")),
                                                      ("files", ("note.bin", b"x", "application/x-thing"))])
    assert r.status_code == 201, r.text
    assert [(name, kind) for name, _, kind in sent.await_args.args[2]] == [
        ("bill.PDF", "application/pdf"), ("note.bin", "application/x-thing")]
