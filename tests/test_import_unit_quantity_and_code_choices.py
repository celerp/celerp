# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

"""An item sheet without units, with blank quantities or with a barcode the spreadsheet rounded
still goes in: the person answers once for the file, and what was chosen or left out is named."""

from __future__ import annotations

import re

import pytest

from celerp.services import import_stage
from test_import_leave_out_problem_rows import pages  # noqa: F401
from ui.i18n import t

pytestmark = pytest.mark.asyncio

_SHEET = ("name,sku,sell_by,quantity,gtin,location_name\n"
          "Ring,A-1,,2,,Shop\nChain,A-2,bx,,8.85E+12,Shop\nClasp,A-3,,,,Shop\nHook,A-4,piece,4,4006381333931,Shop\n")


async def _post(pages, ref, text, path="review", **choices):
    revision = re.search(r'name="revision" value="(\d+)"', text).group(1)
    shown = re.search(r'name="preview_hash" value="(\w+)"', text)
    return (await pages.post(f"/inventory/import/{path}", data={
        "csv_ref": ref, "revision": revision, "preview_hash": shown.group(1) if shown else "", **choices})).text


async def test_one_answer_for_the_file_settles_units_and_blank_quantities(pages, client, auth):  # noqa: F811
    company = (await client.get("/companies/me", headers=auth["headers"])).json()["id"]
    ref = import_stage.write_stage(company, _SHEET)
    review = (await pages.post("/inventory/import/review", data={"csv_ref": ref})).text
    assert t("import.unit_missing_decision", n=2) in review
    assert t("import.unit_unknown_decision", unit="bx", n=1) in review
    left_out = t("inventory.import_code_left_out", field="GTIN", codes="2 (8.85E+12)")
    assert left_out in review and 'name="preview_hash"' not in review

    units = {"unit_written": ["", "bx"], "unit_chosen": ["piece", "piece"]}
    review = await _post(pages, ref, review, **units)
    assert t("import.zero_quantity_decision", n=2) in review and 'name="preview_hash"' not in review
    review = await _post(pages, ref, review, **units, zero_quantity="1")
    said = [left_out, t("inventory.import_unit_chosen", unit="piece", rows="1, 3"),
            t("inventory.import_unit_chosen", unit="piece", rows="2"),
            t("inventory.import_quantity_zero", rows="2, 3")]
    assert [s for s in said if s not in review] == [] and 'name="preview_hash"' in review

    done = await _post(pages, ref, review, "confirm")
    assert [s for s in said if s not in done] == []
    items = {i["sku"]: i for i in (await client.get("/items", headers=auth["headers"])).json()["items"]}
    assert {s: (i["sell_by"], i["quantity"]) for s, i in items.items()} == {
        "A-1": ("piece", 2), "A-2": ("piece", 0), "A-3": ("piece", 0), "A-4": ("piece", 4)}
    assert (items["A-2"].get("gtin"), items["A-4"].get("gtin")) == (None, "4006381333931")


async def test_an_update_keeps_the_code_the_item_has(pages, client, auth):  # noqa: F811
    rows = [{"name": "Hook", "sku": "B-1", "sell_by": "piece", "quantity": "4", "gtin": "4006381333931",
             "location_name": "Shop"}]
    first = await client.post("/items/import/rows", json={"rows": rows}, headers=auth["headers"])
    assert first.status_code == 200, first.text
    rows[0].update(gtin="4.01E+12", name="Hook 2")
    again = (await client.post("/items/import/rows", json={"rows": rows, "upsert": True}, headers=auth["headers"])).json()
    assert (again["updated"], len(again["notes"])) == (1, 1)
    item = (await client.get("/items", headers=auth["headers"])).json()["items"][0]
    assert (item["name"], item["gtin"]) == ("Hook 2", "4006381333931")


async def test_a_unit_the_company_lacks_is_no_answer(client, auth):
    preview = (await client.post("/items/import/rows/preview", headers=auth["headers"], json={
        "rows": [{"name": "Ring", "quantity": "1", "location_name": "Shop"}], "decisions": {"sell_by": {"": "furlong"}}})).json()
    assert [e["code"] for e in preview["errors"]] == ["sell_by_unresolved"] and preview["notes"] == []
