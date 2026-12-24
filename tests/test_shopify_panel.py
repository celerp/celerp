# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""The Shopify panel in Settings > Connectors reads the store link from Celerp Connect
(GET /shopify/link): an unlinked install offers Connect Shopify and Link a Shopify store;
a linked one shows the store, its scopes and where the billing move stands, with Unlink.
A Stripe-paid install is told what moving Connect billing to Shopify means before
anything is linked, and one press of Link sends one request.

These run on the real database, through the app's own requests; Celerp Connect is the
relay's answers, mocked."""
from __future__ import annotations

import json
import re

import httpx
import pytest
import respx

from migration_support import maker, real_client, real_engine  # noqa: F401
from test_first_sync_requests import store_owner  # noqa: F401 - fixture

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("signed_in_to_cloud")]

PAGE = "/settings/connectors/shopify"
SHOP = "review-store.myshopify.com"
CODE = "K7PM-4QXD-9T"
PERIOD_END = "2027-01-15T00:00:00+00:00"
PERIOD_END_DISPLAY = "January 15, 2027"

CONNECT = "Connect Shopify"
LINK = "Link a Shopify store"
UNLINK = "Unlink"
CANCEL_MOVE = "Cancel the move"
S2_NOTICE = "Connect billing for this store moves to Shopify. Your Stripe subscription ends on"
MOVE_BUTTON = "Move Connect billing to Shopify"
NOT_NOW = "Not now"
WAITING = "Approve the Connect plan in Shopify to finish the move. Nothing has changed in Stripe yet."
MOVED = "Connect billing moved to Shopify."
X10 = ("Your billing moved to Shopify, but we couldn't update Stripe. We've been alerted and will "
       "finish it within one business day.")
UNLINK_WARNING = ("Connect for this workspace is billed through this store. Unlinking ends Connect for "
                  "the workspace; restart billing on celerp.com.")
UNLINK_AND_END = "Unlink and end Connect"


def _relay() -> str:
    from celerp.gateway.state import relay_http_url
    return relay_http_url()


def _link_state(shop=None, scopes=(), move=None) -> dict:
    return {"shop": shop, "scopes": list(scopes), "move": move or {"state": "none"}}


def _linked(move: dict) -> dict:
    return _link_state(SHOP, ["read_products", "read_inventory", "write_inventory"], move)


async def _page(owner, mock, state: dict) -> str:
    mock.get(f"{_relay()}/shopify/link").mock(return_value=httpx.Response(200, json=state))
    page = await owner.ui.get(PAGE)
    assert page.status_code == 200, page.text
    return page.text


async def test_shopify_panel_unlinked_shows_actions(store_owner):
    with respx.mock(assert_all_called=False) as mock:
        html = await _page(store_owner, mock, _link_state())
    assert CONNECT in html and LINK in html
    assert UNLINK not in html.replace(UNLINK_AND_END, "")
    assert CANCEL_MOVE not in html


async def test_shopify_panel_link_single_submit(store_owner):
    redeemed: list[dict] = []
    answers = iter([
        httpx.Response(409, json={"detail": {"reason": "stripe_paid", "stripe_period_end": PERIOD_END,
                                             "period_end_display": PERIOD_END_DISPLAY,
                                             "message": "stripe_paid"}}),
        httpx.Response(200, json={"linked": True}),
    ])

    def redeem(request: httpx.Request) -> httpx.Response:
        redeemed.append(json.loads(request.content))
        return next(answers)

    with respx.mock(assert_all_called=False) as mock:
        html = await _page(store_owner, mock, _link_state())
        # The Link button disables itself while its one request is out.
        form = re.search(r'<form[^>]*hx-post="/settings/connectors/shopify/link"[^>]*>', html)
        assert form and "hx-disabled-elt=" in form.group(0)
        mock.post(f"{_relay()}/shopify/link/redeem").mock(side_effect=redeem)

        # A Stripe-paid install: the S2 notice, nothing stored, one request sent.
        r = await store_owner.ui.post(f"{PAGE}/link", data={"code": CODE})
        assert r.status_code == 200, r.text
        assert redeemed == [{"code": CODE, "move_billing": False}]
        assert S2_NOTICE in r.text and PERIOD_END_DISPLAY in r.text and PERIOD_END[:10] not in r.text
        assert MOVE_BUTTON in r.text and NOT_NOW in r.text

        # Moving the billing is the merchant's own second press: one more request.
        r = await store_owner.ui.post(f"{PAGE}/link", data={"code": CODE, "move_billing": "true"})
        assert r.status_code == 200, r.text
        assert redeemed[1:] == [{"code": CODE, "move_billing": True}]
        assert len(redeemed) == 2


async def test_shopify_panel_move_states(store_owner):
    with respx.mock(assert_all_called=False) as mock:
        waiting = await _page(store_owner, mock, _linked({"state": "waiting", "stripe_period_end": PERIOD_END}))
    assert SHOP in waiting and "read_inventory" in waiting
    assert WAITING in waiting and CANCEL_MOVE in waiting and UNLINK in waiting

    with respx.mock(assert_all_called=False) as mock:
        moved = await _page(store_owner, mock, _linked({
            "state": "moved", "stripe_period_end": PERIOD_END, "refund_amount_cents": 1234, "refund_currency": "usd",
            "refund_display": "12.34 USD", "refund_failed": False}))
    assert MOVED in moved and "12.34" in moved and CANCEL_MOVE not in moved

    with respx.mock(assert_all_called=False) as mock:
        failed = await _page(store_owner, mock, _linked({"state": "error", "stripe_period_end": PERIOD_END}))
    assert X10 in failed

    # Cancel the move: one request to Celerp Connect.
    with respx.mock(assert_all_called=False) as mock:
        mock.get(f"{_relay()}/shopify/link").mock(
            return_value=httpx.Response(200, json=_link_state(SHOP, ["read_products"])))
        cancel = mock.delete(f"{_relay()}/shopify/link/move").mock(return_value=httpx.Response(200, json={}))
        r = await store_owner.ui.post(f"{PAGE}/cancel-move")
        assert r.status_code == 200, r.text
        assert cancel.call_count == 1

    # Unlink after a move: the first press only warns; the confirmed press ends Connect.
    with respx.mock(assert_all_called=False) as mock:
        mock.get(f"{_relay()}/shopify/link").mock(return_value=httpx.Response(200, json=_linked({"state": "moved"})))
        sent: list[httpx.Request] = []

        def unlink(request: httpx.Request) -> httpx.Response:
            sent.append(request)
            if request.url.params.get("confirm_billing_loss") == "1":
                return httpx.Response(200, json={})
            return httpx.Response(409, json={"detail": {"message": UNLINK_WARNING,
                                                        "actions": [UNLINK_AND_END, "Keep"]}})

        mock.delete(url__startswith=f"{_relay()}/tokens/shopify").mock(side_effect=unlink)
        r = await store_owner.ui.post(f"{PAGE}/unlink")
        assert r.status_code == 200, r.text
        assert UNLINK_WARNING in r.text and UNLINK_AND_END in r.text
        assert [q.url.params.get("confirm_billing_loss") for q in sent] == [None]
        r = await store_owner.ui.post(f"{PAGE}/unlink", data={"confirm_billing_loss": "1"})
        assert r.status_code == 200, r.text
        assert [q.url.params.get("confirm_billing_loss") for q in sent] == [None, "1"]



BAD_CODE = "This code isn't valid or has expired. Get a new code."
LINKED_ELSEWHERE = "This store is linked to another Celerp workspace. Unlink it there or from this screen first."


@pytest.mark.parametrize("status,detail,words", [
    (400, BAD_CODE, BAD_CODE),
    (409, {"reason": "linked_elsewhere", "message": LINKED_ELSEWHERE}, LINKED_ELSEWHERE),
])
async def test_a_refused_link_keeps_the_panel_to_try_again(store_owner, status, detail, words):
    """A mistyped, used or taken code is refused with its reason, and the panel stays whole
    under it: the code field to try again and the store field to get a new code, in one panel."""
    with respx.mock(assert_all_called=False) as mock:
        await _page(store_owner, mock, _link_state())
        mock.post(f"{_relay()}/shopify/link/redeem").mock(return_value=httpx.Response(status, json={"detail": detail}))
        r = await store_owner.ui.post(f"{PAGE}/link", data={"code": CODE})
    assert r.status_code == 200, r.text
    assert words.replace("'", "&#x27;") in r.text or words in r.text
    assert 'name="code"' in r.text and 'name="shop"' in r.text
    assert r.text.count('id="shopify-panel"') == 1


async def test_a_refusal_without_words_says_so_and_keeps_the_panel(store_owner):
    """Celerp Connect refuses with no words of its own (the move ran between the page load
    and the press): the merchant reads a plain refusal with what to do next above the redrawn
    panel, never a bad-reply error."""
    from ui.i18n import t
    with respx.mock(assert_all_called=False) as mock:
        mock.get(f"{_relay()}/shopify/link").mock(
            return_value=httpx.Response(200, json=_linked({"state": "moved", "stripe_period_end": PERIOD_END})))
        mock.delete(f"{_relay()}/shopify/link/move").mock(
            return_value=httpx.Response(409, json={"detail": {"reason": "no_open_move"}}))
        r = await store_owner.ui.post(f"{PAGE}/cancel-move")
    assert r.status_code == 200, r.text
    said = t("error.cloud_refused_unsaid", "en")
    assert said != "error.cloud_refused_unsaid"
    assert said.replace("'", "&#x27;") in r.text
    assert t("error.relay_bad_reply", "en").replace("'", "&#x27;") not in r.text
    assert MOVED in r.text and r.text.count('id="shopify-panel"') == 1
