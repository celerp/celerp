# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Goods sent back to the supplier of a bill that withholds tax: the return takes off accounts
payable what the bill put there (its total less the tax withheld) and takes back the same share of
the withheld tax owed to the tax office. A bill of 140.00 with 12% input tax and 2% withheld puts
154.00 on accounts payable and 2.80 on withheld tax payable."""
import uuid

import pytest

from l10n_b_support import zz_company
from l10n_compliance_support import zz_modules  # noqa: F401 (fixture)
from tax_money_support import code, codes, get, ok, roles, unbalanced_entries
from test_l10n_tax_returns import _issued, day, line
from test_receipt_accounting import _receive, _return


@pytest.mark.parametrize("returned, payable, withheld", [(10, 0.0, 0.0), (5, -77.0, -1.4)])
async def test_a_return_to_a_supplier_settles_what_the_bill_put_on_payable(client, session, zz_modules, returned,
                                                                         payable, withheld):
    auth = await zz_company(client, session, "zzPH", "USD")
    buy = await codes(client, auth, [
        code("Input VAT 12", 12, "purchase", report_tags=["ph_input_vat"]),
        code("WHT buy 2", 2, "purchase", "withholding", withholding_point="document",
             report_tags=["ph_input_vat"])], "purchase")
    sku = f"RW-{uuid.uuid4().hex[:6]}"
    before = await roles(session, auth)

    def moved(now: dict, role: str) -> float:
        return round(now.get(role, 0) - before.get(role, 0), 2)

    bill = await _issued(client, auth, "bill", [{**line(140.0, buy["Input VAT 12"]["id"], buy["WHT buy 2"]["id"]),
                                                 "sku": sku, "name": "Beads", "quantity": 10, "unit_price": 14.0}],
                         day(0))
    issued = await roles(session, auth)
    assert (moved(issued, "payable"), moved(issued, "tax_withheld_payable")) == (-154.0, -2.8)
    ok(await _receive(client, auth, bill["id"], {"po_line_index": 0, "sku": sku, "name": "Beads",
                                                 "quantity_received": 10}))
    received = (await get(client, auth, bill["id"]))["received_item_ids"][0]
    ok(await _return(client, auth, bill["id"], received, returned))

    after = await roles(session, auth)
    assert (moved(after, "payable"), moved(after, "tax_withheld_payable")) == (payable, withheld)
    assert await unbalanced_entries(session, auth) == []
