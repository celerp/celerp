"""Creating a document from selected inventory items (ui/routes/documents.py _line_items_from_inventory,
used by /docs/from-items/new|add, /lists/from-items/*, inventory bulk "add to invoice/memo/list") reads
the selection in bulk (api.get_items over POST /items/metadata), never one GET /items/{id} per item,
and refuses a selection with an item it cannot find, creating nothing."""
import os, sys
from unittest.mock import AsyncMock, patch

import pytest, pytest_asyncio
from httpx import ASGITransport, AsyncClient
from test_helpers import make_test_token

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def ui_client():
    from ui.app import app as ui_app
    async with AsyncClient(transport=ASGITransport(app=ui_app), base_url="http://ui") as c:
        yield c


async def test_invoice_from_300_selected_items_reads_them_in_bulk(ui_client):
    items = {f"item:{n}": {"entity_id": f"item:{n}", "sku": f"SKU-{n}", "name": f"Ruby {n}", "quantity": 1,
                           "sell_by": "piece", "retail_price": 10.0} for n in range(300)}
    per_item = AsyncMock(side_effect=lambda _t, eid: items[eid])
    bulk = AsyncMock(return_value=items)
    create = AsyncMock(return_value={"entity_id": "doc:new"})
    ui_client.cookies.update({"celerp_token": make_test_token(role="owner")})
    with patch("ui.api_client.get_item", new=per_item), \
         patch("ui.api_client.get_items_metadata", new=bulk), \
         patch("ui.api_client.create_doc", new=create), \
         patch("ui.routes.documents._new_line_taxes", new=AsyncMock(return_value=lambda item: None)):
        r = await ui_client.post("/docs/from-items/new", data={"selected": list(items)})
    assert create.await_count == 1, r.text[:300]
    assert per_item.await_count == 0, f"{per_item.await_count} sequential GET /items/{{id}} for 300 selected items"


async def test_a_selection_with_a_missing_item_creates_nothing(ui_client):
    items = {"item:1": {"entity_id": "item:1", "sku": "S1", "name": "Ruby", "quantity": 1, "sell_by": "piece"}}
    create = AsyncMock(return_value={"entity_id": "doc:new"})
    ui_client.cookies.update({"celerp_token": make_test_token(role="owner")})
    with patch("ui.api_client.get_items_metadata", new=AsyncMock(return_value=items)), \
         patch("ui.api_client.create_doc", new=create), \
         patch("ui.routes.documents._new_line_taxes", new=AsyncMock(return_value=lambda item: None)):
        await ui_client.post("/docs/from-items/new", data={"selected": ["item:1", "item:gone"]})
    assert create.await_count == 0
