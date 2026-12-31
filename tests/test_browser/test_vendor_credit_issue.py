"""Issuing a vendor credit memo in the browser saves its rows first; the save keeps what the
charge it credits was booked as."""
from __future__ import annotations

import pytest

pytestmark = pytest.mark.browser


def test_browser_issue_vendor_credit_preserves_expense_and_account(page, ui_server, api):
    """A charge with a SKU and its own expense account is still that charge once issued."""
    chart = api.get("/accounting/chart").json()["items"]
    parents = {a.get("parent_code") for a in chart}
    account = [a["code"] for a in chart if a["account_type"] == "expense" and a["code"] not in parents][-1]
    supplier = api.post("/crm/contacts", json={"name": "Supplier", "contact_type": "vendor"}).json()["id"]
    r = api.post("/docs", json={"doc_type": "bill", "contact_id": supplier, "line_items": [
        {"sku": "VCI-GOODS", "name": "Goods", "quantity": 1, "unit_price": 50.0, "receive_as": "stock"},
        {"sku": "FEE", "description": "Courier", "quantity": 1, "unit_price": 25.0, "receive_as": "expense",
         "account_code": account}]})
    assert r.status_code == 200, r.text
    bill = r.json()["id"]
    assert api.post(f"/docs/{bill}/finalize", json={}).status_code == 200
    made = page.request.post(f"{ui_server}/docs/{bill}/action/create-supplier-credit-note")
    assert "hx-redirect" in made.headers, (made.status, made.headers, made.text()[:600])
    note = made.headers["hx-redirect"].rsplit("/", 1)[-1]

    page.goto(f"{ui_server}/docs/{note}", wait_until="domcontentloaded")
    with page.expect_response(lambda r: r.url.endswith("/action/finalize")) as issued:
        page.locator("button[onclick*='action/finalize']").first.click()
    assert "hx-redirect" in issued.value.headers, issued.value.headers

    state = api.get(f"/docs/{note}").json()
    assert state["status"] != "draft", state["status"]
    [line] = state["line_items"]
    assert (line["sku"], line["receive_as"], line["account_code"]) == ("FEE", "expense", account)
