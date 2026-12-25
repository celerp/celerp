# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""A lot past its expiry date is counted as expired, never as expiring, and the
dashboard, the Expiring Items report and the expiring-stock notice agree."""
from __future__ import annotations

import uuid
from datetime import timedelta

import pytest

from celerp.models.company import Company
from celerp.services.business_time import company_today
from celerp.services.reorder import _detect_expiring, _exp_line
from test_posting_roles_kept_stock import _available, _ok, _write_off

async def _lot(client, auth, today, offset: int | None, name: str) -> str:
    lot = await _available(client, auth, 10.0, 5)
    fields = {"name": {"old": "Lot", "new": name}}
    if offset is not None:
        fields["expires_at"] = {"old": None, "new": (today + timedelta(days=offset)).isoformat()}
    await _ok(client, auth, "PATCH", f"/items/{lot}", {"fields_changed": fields})
    return lot


@pytest.mark.asyncio
async def test_past_expiry_lots_are_counted_as_expired_everywhere(session, client, auth):
    """Red statement: the lot 175 days past expiry was counted as expiring, and the dashboard counted 0."""
    today = await company_today(session, auth["company_id"])
    past = await _lot(client, auth, today, -175, "Past")
    soon = await _lot(client, auth, today, 10, "Soon")
    await _lot(client, auth, today, 60, "Later")
    marked = await _lot(client, auth, today, None, "Marked")
    await _ok(client, auth, "POST", f"/items/{marked}/expire")
    gone = await _lot(client, auth, today, -5, "Gone")
    await _write_off(client, auth, gone, 5)

    report = await _ok(client, auth, "GET", "/reports/expiring?days=30")
    assert {line["entity_id"]: line["expired"] for line in report["lines"]} == {past: True, marked: True, soon: False}
    assert (report["expired_count"], report["expiring_count"]) == (2, 1)
    assert [line["entity_id"] for line in report["lines"]] == [marked, past, soon], \
        "expired lots come first (an undated one before a dated one), then the soonest to expire"

    inventory = (await _ok(client, auth, "GET", "/dashboard/kpis"))["inventory"]
    assert (inventory["items_expired"], inventory["items_expiring_30d"]) == (2, 1)

    company = await session.get(Company, auth["company_id"])
    notice = {it["entity_id"]: _exp_line(it) for it in await _detect_expiring(session, company)}
    assert set(notice) == {past, marked, soon}
    assert "expired" in notice[past] and "expired" not in notice[soon]


def test_the_report_labels_an_overdue_lot_expired_and_splits_the_summary():
    from fasthtml.common import to_xml
    from ui.routes.reports import _expiring_view

    data = {"count": 2, "expired_count": 1, "expiring_count": 1, "days_threshold": 30, "lines": [
        {"entity_id": "item:a", "sku": "A", "name": "A", "status": "available", "expired": True,
         "days_remaining": -175, "expires_at": "2026-07-01"},
        {"entity_id": "item:b", "sku": "B", "name": "B", "status": "available", "expired": False,
         "days_remaining": 10, "expires_at": "2027-01-04"}]}
    html = to_xml(_expiring_view(data, days=30))
    assert "-175" not in html and "<td>Expired</td>" in html and "<td>10</td>" in html
    assert "1 expired, 1 expiring within 30 days" in html


@pytest.mark.parametrize("expired, sub, alert", [(2, "2 already expired", True), (0, "within 30 days", False)])
def test_the_dashboard_card_says_how_many_already_expired(expired, sub, alert):
    from ui.routes.dashboard import _kpi_values

    values = _kpi_values({"inventory": {"items_expiring_30d": 0, "items_expired": expired}}, {}, {}, {}, {}, {}, "USD")
    assert (values["within_30d_sub"], values["expiring_positive"]) == (sub, alert)


@pytest.mark.asyncio
async def test_a_lot_past_its_date_is_listed_and_counted_under_expired(session, client, auth):
    """Red statement: the inventory Expired tab showed 0 and counted the lot past its date under Available."""
    today = await company_today(session, auth["company_id"])
    past = await _lot(client, auth, today, -3, "Past")
    later = await _lot(client, auth, today, 60, "Later")

    async def listed(query: str) -> dict[str, str]:
        return {r["id"]: r["status"] for r in (await _ok(client, auth, "GET", f"/items?{query}limit=500"))["items"]}

    async def counted() -> int:
        return (await _ok(client, auth, "GET", "/items/valuation?status=expired"))["count_by_status"].get("expired", 0)

    before = await counted()
    expired = await listed("status=expired&")
    assert expired.get(past) == "expired", "the Expired tab did not list the lot past its date"
    assert later not in expired
    available = await listed("")
    assert later in available and past not in available, "the lot past its date was listed as Available"
    # The write-off starts from the Expired tab and takes the lot as it is.
    await _write_off(client, auth, past, 5)
    assert past not in await listed("status=expired&")
    assert await counted() == before - 1, "the Expired card did not count the lot past its date"


async def _memo(client, auth, lot: str, contact: str) -> str:
    memo = (await _ok(client, auth, "POST", "/docs", {"doc_type": "memo", "contact_id": contact, "line_items": [
        {"entity_id": lot, "name": "Lot", "quantity": 5, "unit_price": 15.0, "sell_by": "piece"}]}))["id"]
    await _ok(client, auth, "POST", f"/docs/{memo}/finalize")
    return memo


@pytest.mark.asyncio
async def test_a_lot_past_its_date_that_a_document_holds_stays_under_its_document(session, client, auth):
    """Red statement: a past-dated lot out on memo or reserved was listed only under Expired, so it
    left the memo and reserved tabs and the customer's memo holdings."""
    from test_cost_restatement import _state

    today = await company_today(session, auth["company_id"])
    customer = f"contact:{uuid.uuid4().hex[:8]}"
    out = await _lot(client, auth, today, -3, "Out")
    memo = await _memo(client, auth, out, customer)
    await _ok(client, auth, "POST", f"/docs/{memo}/fulfill-lines", {"line_entity_ids": [out]})
    kept = await _lot(client, auth, today, -3, "Kept")
    hold = await _memo(client, auth, kept, customer)
    [line] = (await _state(session, auth, hold))["line_items"]
    await _ok(client, auth, "POST", f"/docs/{hold}/reserve-lines", {"line_ids": [line["line_id"]], "new_status": "reserved"})

    async def listed(query: str) -> dict[str, str]:
        return {r["id"]: r["status"] for r in (await _ok(client, auth, "GET", f"/items?{query}&limit=500"))["items"]}

    assert (await listed("status=memo_out")).get(out) == "memo_out", "the past-dated lot out on memo left the memo tab"
    assert out in await listed(f"on_memo_to={customer}"), "the past-dated lot left the customer's memo holdings"
    assert (await listed("status=reserved")).get(kept) == "reserved", "the past-dated reserved lot left the reserved tab"
    assert {out, kept}.isdisjoint(await listed("status=expired")), "a lot a document holds was listed under Expired"
