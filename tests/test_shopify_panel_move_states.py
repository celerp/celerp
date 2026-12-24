"""The desktop panel tells a Shopify billing move from the cloud's view alone,
over every state the view gives the move: waiting, error, and moved with the
refund made, with the refund never made (refund_failed) and with no refund.
A refund the cloud reads as never made is never shown issued, and the amount
is the cloud's own formatted refund."""
import httpx
import pytest
import respx

from migration_support import maker, real_client, real_engine  # noqa: F401
from test_first_sync_requests import store_owner  # noqa: F401 - fixture
from test_shopify_panel import PERIOD_END, _linked, _page

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("signed_in_to_cloud")]

MOVED = {"state": "moved", "stripe_period_end": PERIOD_END}
REFUND = {"refund_amount_cents": 600, "refund_currency": "usd", "refund_display": "6.00 USD"}
STATES = {
    "waiting": ({"state": "waiting", "stripe_period_end": PERIOD_END}, ["Nothing has changed in Stripe yet"],
                ["issued", "business day"]),
    "error": ({"state": "error", "stripe_period_end": PERIOD_END}, ["couldn't update Stripe"], ["issued"]),
    "moved-refund-made": ({**MOVED, **REFUND, "refund_failed": False},
                          ["Connect billing moved to Shopify.", "refund of 6.00 USD issued"], ["business day"]),
    "moved-refund-failed": ({**MOVED, **REFUND, "refund_failed": True},
                            ["Connect billing moved to Shopify.", "couldn't make the refund of 6.00 USD",
                             "business day"], ["issued"]),
    "moved-no-refund": ({**MOVED, "refund_amount_cents": 0, "refund_currency": "usd", "refund_display": None,
                         "refund_failed": False}, ["Connect billing moved to Shopify."], ["issued", "refund of"]),
}


@pytest.mark.parametrize("name", sorted(STATES))
async def test_the_panel_tells_the_move_from_the_cloud_view(store_owner, name):
    move, shown, never = STATES[name]
    with respx.mock(assert_all_called=False) as mock:
        page = await _page(store_owner, mock, _linked(move))
    for words in shown:
        assert words in page, (name, words)
    for words in never:
        assert words not in page, (name, words)


async def test_a_refund_never_made_is_not_shown_issued(store_owner):
    with respx.mock(assert_all_called=False) as mock:
        page = await _page(store_owner, mock, _linked({
            "state": "moved", "stripe_period_end": PERIOD_END, "refund_amount_cents": 600,
            "refund_currency": "usd", "refund_display": "6.00 USD", "refund_failed": True}))
    assert "issued" not in page, "the panel tells the merchant a refund was issued that Stripe never made"
    assert "couldn't make the refund" in page and "business day" in page
