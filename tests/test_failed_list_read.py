"""A list that could not be read says why and offers Retry; it never says there is nothing yet."""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from test_helpers import perm_setup, ui_request
from ui.api_client import APIError
from ui.i18n import t

pytestmark = pytest.mark.asyncio

_REASON = "The list took too long to answer."
_PAGES = [
    ("/contacts/customers?q=harbor", "list_contacts"),
    ("/contacts/vendors", "list_contacts"),
    ("/docs?type=invoice", "list_docs"),
    ("/lists", "list_lists"),
    ("/payments", "list_docs"),
    ("/manufacturing", "manufacturing_to_make"),
    ("/manufacturing/production", "list_mfg_orders"),
    ("/accounting/reconcile/start", "get_bank_accounts"),
    ("/history", "search_activity"),
    ("/reports/sales", "get_sales_report"),
    ("/reports/expiring", "get_expiring"),
]
_SEARCHES = [
    ("/contacts/content?type=customer&q=a", "list_contacts"),
    ("/docs/search?type=invoice&q=a", "list_docs"),
    ("/lists/search?q=a", "list_lists"),
    ("/manufacturing/to-make-search?q=a", "manufacturing_to_make"),
    ("/manufacturing/search?q=a", "list_mfg_orders"),
]


async def _with_failed_read(client, session, url, read):
    admin = (await perm_setup(client, session))["admin_h"]
    with patch(f"ui.api_client.{read}", new=AsyncMock(side_effect=APIError(503, _REASON))) as failed:
        answer = await ui_request(admin, "GET", url)
    assert failed.await_count, "the page did not read the list this test fails"
    return answer


@pytest.mark.parametrize("url, read", _PAGES)
async def test_a_page_says_why_its_list_is_missing_and_offers_retry(client, session, url, read):
    page = await _with_failed_read(client, session, url, read)
    assert page.status_code == 200
    assert 'class="load-error"' in page.text and "empty-state" not in page.text
    shown = page.text.split('class="load-error"')[1]
    assert _REASON in shown and f'<a href="" class="btn btn--secondary btn--sm">{t("btn.retry")}</a>' in shown


@pytest.mark.parametrize("url, read", _SEARCHES)
async def test_a_failed_search_leaves_the_list_on_screen_and_says_why(client, session, url, read):
    answer = await _with_failed_read(client, session, url, read)
    assert answer.status_code == 503 and answer.text == _REASON
