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


async def _listed(client, auth, query: str) -> dict[str, str]:
    return {r["id"]: r["status"] for r in (await _ok(client, auth, "GET", f"/items?{query}&limit=500"))["items"]}


async def _expired_count(client, auth) -> int:
    return (await _ok(client, auth, "GET", "/items/valuation?status=expired"))["count_by_status"].get("expired", 0)


@pytest.mark.asyncio
async def test_an_archived_lot_past_its_date_stays_under_archived(session, client, auth):
    """Red statement: an archived lot past its date was listed and counted under Expired, where the
    write-off then refused it as sold, moved or deleted."""
    today = await company_today(session, auth["company_id"])
    before = await _expired_count(client, auth)
    lot = await _lot(client, auth, today, -3, "Arch")
    await _ok(client, auth, "POST", f"/items/{lot}/status", {"new_status": "archived"})

    assert lot not in await _listed(client, auth, "status=expired"), "the archived lot was listed under Expired"
    assert (await _listed(client, auth, "status=archived")).get(lot) == "archived"
    assert await _expired_count(client, auth) == before, "the Expired card counted the archived lot"


@pytest.mark.asyncio
async def test_every_status_card_counts_the_list_it_opens_whatever_status_is_open(session, client, auth):
    """Red statement: with a lot under Expired, the inventory page's Expired card showed 0."""
    today = await company_today(session, auth["company_id"])
    await _lot(client, auth, today, -3, "CardPast")
    await _lot(client, auth, today, 60, "CardLater")
    for opened in ("", "status=expired", "status=archived", "status=all"):
        cards = (await _ok(client, auth, "GET", f"/items/valuation?{opened}"))["card_counts"]
        assert cards["expired"] >= 1 and cards["available"] >= 1, (opened, cards)
        assert cards == {s: len(await _listed(client, auth, f"status={s}" if s else "")) for s in cards}, opened


@pytest.mark.parametrize("opened, last, count", [("expired", "Drafts", "0"), ("sold", "Sold", "7"),
                                                 ("available,reserved", "Total", "7")])
def test_the_status_cards_stay_while_a_status_is_open(opened, last, count):
    """Red statement: opening a status replaced every card with one Total card."""
    import re

    from fasthtml.common import to_xml

    from ui.routes.inventory import _inventory_status_cards

    html = to_xml(_inventory_status_cards({"": 5, "available": 4, "reserved": 1, "expired": 1}, opened,
                                          "food_beverage", listed=7))
    cards = re.findall(r'class="(status-card status-card--[^"]+)".*?card-label">([^<]+)<.*?card-count">([^<]+)<', html, re.S)
    assert [c[1:] for c in cards[:5]] == [
        ("All except sold, expired and archived", "5"), ("Available", "4"), ("Reserved", "1"), ("Expired", "1"), ("Drafts", "0")]
    assert cards[-1][1:] == (last, count)
    assert len([c for c in cards if "status-card--active" in c[0]]) == 1, cards


def test_a_status_card_opens_the_items_it_counted():
    """A card counts the rows of the current search and filters, so its link keeps them all."""
    import html as _html
    import re
    from urllib.parse import parse_qs, urlsplit

    from fasthtml.common import to_xml

    from ui.routes.inventory import _inventory_status_cards

    found = {"q": "Rice", "skus": "RICE-1,RICE-2", "tax_codes": "VAT7", "status": "reserved", "category": "Food"}
    page = to_xml(_inventory_status_cards({"": 1, "available": 1}, "reserved", "", found))
    links = [_html.unescape(h) for h in re.findall(r'href="([^"]+)"', page)]
    assert any("status=available" in link for link in links)
    for link in links:
        kept = {k: v[0] for k, v in parse_qs(urlsplit(link).query).items() if k != "status"}
        assert kept == {k: v for k, v in found.items() if k != "status"}, link


async def _writes_off(client, auth, lot: str) -> bool:
    """Whether the Expired tab's write-off of the whole lot goes through."""
    r = await client.post("/lists/writeoff", headers=auth["headers"], json={"entity_ids": [lot]})
    if r.status_code != 200:
        return False
    wo = r.json()["id"]
    r = await client.post(f"/lists/{wo}/writeoff-line", headers=auth["headers"],
                          json={"item_id": lot, "qty_out": 5, "account": "6950"})
    if r.status_code != 200:
        return False
    return (await client.post(f"/lists/{wo}/write-off", headers=auth["headers"])).status_code == 200


async def _past_dated(status: str, session, client, auth, today) -> str:
    """A lot 3 days past its date that ends in the stored ``status`` the way a user gets it there."""
    from test_helpers import sell_item
    from test_posting_roles_merge import _merged

    if status in ("draft", "deleted"):
        lot = (await _ok(client, auth, "POST", "/items", {
            "sku": f"KS-{uuid.uuid4().hex[:6]}", "name": "Lot", "quantity": 5, "sell_by": "piece", "cost_total": 10.0}))["id"]
        await _ok(client, auth, "PATCH", f"/items/{lot}", {"fields_changed": {
            "expires_at": {"old": None, "new": (today - timedelta(days=3)).isoformat()}}})
        if status == "deleted":
            # A record still names it (an older release's quotation), so Delete keeps it as Deleted.
            from test_item_deleted_status import _legacy_doc
            await _legacy_doc(session, auth, lot)
            await _ok(client, auth, "POST", "/items/bulk/delete", {"entity_ids": [lot]})
        return lot
    lot = await _lot(client, auth, today, -3, status)
    if status in ("active", "archived", "returned"):
        await _ok(client, auth, "POST", f"/items/{lot}/status", {"new_status": status})
    elif status == "expired":
        await _ok(client, auth, "POST", f"/items/{lot}/expire")
    elif status == "disposed":
        await _write_off(client, auth, lot, 5)
    elif status == "sold":
        await sell_item(client, auth["headers"], lot)
    elif status == "merged":
        await _merged(client, auth, [lot, await _lot(client, auth, today, -3, "Other")])
    elif status in ("memo_out", "reserved"):
        memo = await _memo(client, auth, lot, f"contact:{uuid.uuid4().hex[:8]}")
        if status == "memo_out":
            await _ok(client, auth, "POST", f"/docs/{memo}/fulfill-lines", {"line_entity_ids": [lot]})
        else:
            from test_cost_restatement import _state
            [line] = (await _state(session, auth, memo))["line_items"]
            await _ok(client, auth, "POST", f"/docs/{memo}/reserve-lines",
                      {"line_ids": [line["line_id"]], "new_status": "reserved"})
    return lot


def test_the_walk_covers_every_stored_status():
    from celerp_inventory.routes import ITEM_STATUSES

    assert set(_WALKED) == set(ITEM_STATUSES), "a stored status the Expired walk below does not reach"


_WALKED = ("draft", "available", "active", "reserved", "sold", "archived", "merged", "expired",
           "memo_out", "returned", "disposed", "deleted")


@pytest.mark.asyncio
@pytest.mark.parametrize("status", _WALKED)
async def test_a_past_dated_lot_is_listed_under_expired_iff_its_write_off_goes_through(
        session, client, auth, status):
    """Red statement: an archived lot past its date was listed under Expired, yet the write-off
    from that tab refused it."""
    from test_cost_restatement import _state

    today = await company_today(session, auth["company_id"])
    lot = await _past_dated(status, session, client, auth, today)
    stored = (await _state(session, auth, lot))["status"]
    assert stored == {"memo_out": "memo_out"}.get(status, status), f"the setup left the lot {stored}"
    listed = lot in await _listed(client, auth, "status=expired")
    assert listed == await _writes_off(client, auth, lot), \
        f"a past-dated {status} lot: listed under Expired {listed}, but the write-off disagreed"
