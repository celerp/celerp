"""The first sync's review page against the API preview, on the real database, for every
connector and every single record a person can switch on. The page keeps no direction
rule of its own: it shows the import-from day, any raised-day notice and Start exactly when
the API preview gives them, and says the first sync reads nothing only when no record is on.
Stripe with only payouts or only subscriptions on imports from the same raised day as its
invoices (stripe.sync_journals/_sync_each orders_from), so the page must name it."""
from __future__ import annotations

import json

import pytest
import sqlalchemy as sa

from celerp import connectors
from celerp.connectors.base import DirectionError, SyncDirection, entity_flow_label, validate_directions
from connector_test_support import connected
from migration_support import maker, real_client, real_engine  # noqa: F401
from test_first_sync_requests import _set_company_zone, store_answers, store_owner  # noqa: F401
from ui.i18n import t

pytestmark = pytest.mark.asyncio


def _single_direction_sets(connector) -> list[dict]:
    """Every map with one record on in one of its directions, the rest Off, that the
    connector accepts (a record that needs another record on is left out)."""
    off = {key: SyncDirection.OFF.value for key in connector.entity_flows}
    out = [off]
    for key, flow in connector.entity_flows.items():
        for direction in flow.allowed():
            if direction == SyncDirection.OFF:
                continue
            try:
                out.append(validate_directions(connector, off | {key: direction.value}))
            except DirectionError:
                continue
    return out


async def _opening_balance(engine, cid, day: str) -> None:
    async with maker(engine)() as s:
        await s.execute(sa.text(
            "UPDATE companies SET settings = (settings::jsonb "
            "|| jsonb_build_object('opening_balance_date', CAST(:d AS text)))::json WHERE id = :c"),
            {"c": cid, "d": day})
        await s.commit()


async def _set_directions(engine, cid, name: str, directions: dict) -> None:
    async with maker(engine)() as s:
        await s.execute(sa.text(
            "UPDATE connector_configs SET entity_directions = CAST(:d AS json) "
            "WHERE company_id = :c AND connector = :n"),
            {"c": str(cid), "n": name, "d": json.dumps(directions)})
        await s.commit()


def _reads_nothing_anywhere(monkeypatch) -> None:
    async def _none(self, *_a, **_k):
        return []
    for connector in connectors.all_connectors():
        monkeypatch.setattr(type(connector), "preview_products", _none)
        monkeypatch.setattr(type(connector), "preview_orders", _none)


async def _api_and_page(store_owner, name: str) -> tuple[int, dict, str]:
    headers = {"Authorization": f"Bearer {store_owner.tok}"}
    r = await store_owner.api.get(f"/connectors/{name}/first-sync/preview",
                                  params={"orders_from": "2026-05-20"}, headers=headers)
    page = (await store_owner.ui.get(f"/settings/connectors/{name}/first-sync",
                                     params={"orders_from": "2026-05-20", "fragment": "1"})).text
    return r.status_code, r.json(), page


def _assert_agrees(status: int, api: dict, page: str, label: str) -> None:
    assert ("first-sync-start" in page) is (status == 200), f"{label}: Start offered {status=}"
    if status != 200:
        return
    day = str(api["orders_from"])[:10]
    assert 'id="first-sync-orders-from"' in page and f'value="{day}"' in page, f"{label}: no day {day}"
    assert api["start_notice"] and api["start_notice"] in page, f"{label}: notice missing"
    on = any(v != SyncDirection.OFF.value for v in api["directions"].values())
    assert (t("connectors.preview_nothing") in page) is (not on), f"{label}: reads-nothing line"
    for key in api["sent"]:
        assert api["directions"][key] == SyncDirection.OUTBOUND.value, f"{label}: {key} imports"
        assert t("connectors.preview_sends_only", kind=entity_flow_label(key)) in page, f"{label}: {key} sends"


@pytest.mark.parametrize("on", ["payouts", "subscriptions"])
async def test_stripe_with_only_a_non_invoice_record_on_shows_the_raised_day_and_its_notice(
        on, store_owner, store_answers, real_engine, monkeypatch):
    await _set_company_zone(real_engine, store_owner.cid, "UTC")
    await _opening_balance(real_engine, store_owner.cid, "2026-05-25")
    stripe = connectors.get("stripe")
    await connected(store_owner.cid, "stripe", {k: "off" for k in stripe.entity_flows} | {on: "inbound"},
                    first_sync="pending")
    _reads_nothing_anywhere(monkeypatch)
    status, api, page = await _api_and_page(store_owner, "stripe")
    assert status == 200 and str(api["orders_from"])[:10] == "2026-05-26"
    _assert_agrees(status, api, page, f"stripe {on}")
    assert t("connectors.preview_uncounted", kind=t(f"connectors.flow_{on}")) in page


async def test_every_connector_page_agrees_with_its_api_preview_for_every_single_record(
        store_owner, store_answers, real_engine, monkeypatch):
    """Guard: a page that decides a direction on its own (a hard-coded tab) disagrees with
    the API preview for some connector and record here."""
    await _set_company_zone(real_engine, store_owner.cid, "UTC")
    await _opening_balance(real_engine, store_owner.cid, "2026-05-25")
    _reads_nothing_anywhere(monkeypatch)
    checked = 0
    for connector in connectors.all_connectors():
        sets = _single_direction_sets(connector)
        await connected(store_owner.cid, connector.name, sets[0], first_sync="pending")
        for directions in sets:
            await _set_directions(real_engine, store_owner.cid, connector.name, directions)
            status, api, page = await _api_and_page(store_owner, connector.name)
            _assert_agrees(status, api, page, f"{connector.name} {directions}")
            checked += status == 200
    assert checked > len(connectors.all_connectors())
