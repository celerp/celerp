# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""INV-017: a list's browser tab is named by its own list type, as its heading is: a transfer
reads "Transfer Order TRF-1", never "Quotation TRF-1"."""
from __future__ import annotations

import re
from unittest.mock import AsyncMock, patch

import pytest

from test_ui import (_authed, _list_page_stub, _mock_category_schemas, _mock_column_prefs,  # noqa: F401  (fixtures)
                     _mock_get_company, _mock_get_locations, _mock_get_modules, ui_client)
from ui.routes.documents import _list_type_label

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("list_type, ref", [("transfer", "TRF-1"), ("quotation", "Q-1")])
@pytest.mark.usefixtures("_mock_get_company", "_mock_category_schemas", "_mock_column_prefs", "_mock_get_locations",
                         "_mock_get_modules")
async def test_a_list_page_title_names_its_own_list_type(ui_client, list_type, ref):
    stored = {"entity_id": f"list:{ref}", "ref_id": ref, "list_type": list_type, "status": "draft",
              "line_items": []}
    ui_client.cookies.update(_authed())
    with patch("ui.api_client.get_list_page", create=True, new=AsyncMock(side_effect=_list_page_stub(stored).side_effect)):
        r = await ui_client.get(f"/lists/list:{ref}")
    assert r.status_code == 200, r.text
    title = re.search(r"<title>(.*?)</title>", r.text, re.S).group(1).strip()
    assert title == f"{_list_type_label(list_type)} {ref} - Celerp"
