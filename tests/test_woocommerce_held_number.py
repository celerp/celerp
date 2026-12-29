# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""A WooCommerce order whose WOO- number a document already holds, stored under it for good
(renumbered or void) or showing it: the order waits on a person with two ways out, run here
through real syncs, the attention-list buttons and the API to their end state."""
from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock

import httpx
import pytest
import respx
from sqlalchemy import text

from celerp.connectors.base import ConnectorContext
from celerp.connectors.woocommerce import WooCommerceConnector
from company_backup_support import company, owner, token
from connector_test_support import connected
from migration_support import maker, real_client, real_engine  # noqa: F401 - fixtures
from test_helpers import ui_signed_in

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("connector_modules_running", "signed_in_to_cloud")]

_ORDER = {"id": 61, "number": "1001", "status": "pending", "total": "5.00",
          "line_items": [{"name": "Widget", "quantity": 1, "price": "5.00", "total": "5.00"}]}
_DOC = "doc:woocommerce:order:61"
_ATTENTION = "/settings/connectors/woocommerce/attention/61"

# A document stored under the order's number keeps it for good, renumbered or void.
_HOLDERS = {
    "draft": {"doc_type": "invoice", "ref_id": "WOO-1001", "status": "draft"},
    "void": {"doc_type": "invoice", "ref_id": "WOO-1001", "status": "void"},
    "renumbered": {"doc_type": "invoice", "ref_id": "MANUAL-1", "doc_number": "MANUAL-1", "status": "draft"},
}


@pytest.fixture
async def store(real_engine, real_client, monkeypatch):
    """A connected WooCommerce store returning order 1001, its sync counted by the order
    imports it tries. Yields an object with cid, tok, hold(entity_id, state), sync() (the
    attention list the sync left), attention() (the list as stored), imports and created()
    (the order's doc.created events)."""
    from types import SimpleNamespace

    import celerp.connectors.upsert as u
    from celerp import connectors
    from celerp.connectors.sync_runner import attention_entries, run_sync
    from celerp.models.projections import Projection

    user = await owner(real_engine)
    cid = str(await company(real_engine, user, "Woo Held", "woo-held"))
    connector = connectors.get("woocommerce")
    await connected(cid, connector, connector.default_directions)
    monkeypatch.setattr("celerp.connectors.ownership._lock_active_company", AsyncMock(return_value=None))
    monkeypatch.setattr("celerp.connectors.relay_token.fetch_context", AsyncMock(
        side_effect=lambda company_id, *_a, **_k: ConnectorContext(
            company_id=str(company_id), access_token="ck_k:cs_s", store_handle="https://store.example.com")))
    monkeypatch.setattr("celerp.connectors.woocommerce.validate_public_base_url", AsyncMock(return_value=None))
    imports: list[str] = []
    real_upsert = u.upsert_order_from_woocommerce

    async def counted(company_id, order, first_sync=None, **options):
        imports.append(str(order.get("id")))
        return await real_upsert(company_id, order, first_sync, **options)

    monkeypatch.setattr(u, "upsert_order_from_woocommerce", counted)

    async def hold(entity_id: str, state: dict) -> None:
        async with maker(real_engine)() as s:
            s.add(Projection(company_id=cid, entity_id=entity_id, entity_type="doc", version=1,
                             updated_at=datetime.now(timezone.utc), state=state))
            await s.commit()

    async def sync(order: dict = _ORDER, purpose: str = "manual_sync") -> list[dict]:
        with serving(order):
            await run_sync(connector, cid, "orders", purpose=purpose)
        return await attention_entries(cid, "woocommerce", "orders")

    async def attention() -> list[dict]:
        return await attention_entries(cid, "woocommerce", "orders")

    async def created() -> tuple[int, str | None]:
        async with maker(real_engine)() as s:
            count = await s.scalar(text(
                "SELECT count(*) FROM ledger WHERE company_id = :c AND event_type = 'doc.created' "
                "AND idempotency_key LIKE 'woocommerce:order:61:%'"), {"c": cid})
            ref_id = await s.scalar(text(
                "SELECT state ->> 'ref_id' FROM projections WHERE company_id = :c AND entity_id = :e"),
                {"c": cid, "e": _DOC})
        return count, ref_id

    return SimpleNamespace(cid=cid, tok=await token(real_engine, user, cid), hold=hold, sync=sync,
                           attention=attention, imports=imports, created=created)


def serving(order: dict | None = _ORDER):
    """The store answers the order list with ``order``, for a sync the test or a route runs
    (a refused route runs none); ``None`` answers a server error, so the sync fails."""
    mock = respx.mock(assert_all_called=False)
    mock.get("https://store.example.com/wp-json/wc/v3/orders").mock(
        return_value=httpx.Response(500) if order is None else httpx.Response(200, json=[order]))
    return mock


async def import_as(ui, signature: str, order: dict | None = _ORDER):
    """Import as, through the API, for the order state the person reviewed (``signature``)
    while the store serves ``order``."""
    with serving(order):
        return await ui.api.post("/connectors/woocommerce/orders/61/import-next", json={"signature": signature})


async def test_an_order_with_a_tax_below_zero_waits_and_is_never_stored(store):
    """An order's tax is written under the rule every document write keeps: a tax below zero
    is refused, so the order waits on the attention list with the reason and no document exists."""
    order = {**_ORDER, "total": "4.00", "total_tax": "-1.00"}
    entries = await store.sync(order)
    assert [entry["id"] for entry in entries] == ["61"], entries
    assert "below zero" in str(entries[0]["reason"]), entries
    assert await store.created() == (0, None)


@pytest.mark.parametrize("holder", sorted(_HOLDERS))
async def test_marked_reconciled_the_order_is_never_retried(store, holder):
    """The holder is this order, imported by hand: Mark reconciled takes it off the open
    list, and later syncs leave it alone (no import tried, nothing booked)."""
    await store.hold("doc:WOO-1001", _HOLDERS[holder])
    [entry] = await store.sync()
    assert entry["signature"] and entry["number_held"]["number"] == "WOO-1001", entry
    async with ui_signed_in(store.tok) as ui:
        r = await ui.post(f"{_ATTENTION}/reconciled", data={"signature": entry["signature"]},
                          headers={"HX-Request": "true"})
    assert r.status_code == 200, r.text
    assert 'class="flash' not in r.text, r.text
    assert f'hx-delete="{_ATTENTION}/reconciled"' in r.text, r.text
    store.imports.clear()
    [entry] = await store.sync()
    assert entry["reconciled"] is True, entry
    assert store.imports == []
    assert await store.created() == (0, None)


@pytest.mark.parametrize(("holder", "taken", "expected"), [
    *[(h, (), "WOO-1001-2") for h in sorted(_HOLDERS)],
    ("draft", ("WOO-1001-2",), "WOO-1001-3"),
])
async def test_import_as_books_the_order_once_under_the_next_free_suffix(store, holder, taken, expected):
    """The holder is another record: Import as WOO-<n>-<k> books the order once, under the
    first suffix no record holds, says which number it used, and later syncs keep it."""
    from html import unescape

    from ui.i18n import t

    await store.hold("doc:WOO-1001", _HOLDERS[holder])
    for number in taken:
        await store.hold(f"doc:{number}", {"doc_type": "invoice", "ref_id": number, "status": "draft"})
    [entry] = await store.sync()
    assert entry["number_held"]["next_number"] == expected, entry
    async with ui_signed_in(store.tok) as ui:
        page = await ui.get("/settings/connectors/woocommerce")
        assert t("connectors.attention_import_as", number=expected) in page.text, page.text
        assert f'"signature":"{entry["signature"]}"' in unescape(page.text), page.text
        with serving():
            r = await ui.post(f"{_ATTENTION}/import-next", headers={"HX-Request": "true"},
                              data={"signature": entry["signature"]})
    assert r.status_code == 200, r.text
    assert t("connectors.attention_imported_as", number=expected) in r.text, r.text
    assert f'href="/docs/{_DOC}"' in r.text, r.text
    assert await store.created() == (1, expected)
    assert await store.sync() == []
    assert await store.created() == (1, expected)


async def test_import_as_refuses_an_order_not_waiting_on_a_held_number(store):
    """Import as is the way out of a held number only: an order waiting on anything else is
    refused with that, and nothing is imported."""
    from ui.i18n import refusal_text, t

    unknown = {**_ORDER, "line_items": [{"name": "Widget", "sku": "NOPE", "product_id": 5,
                                         "quantity": 1, "price": "5.00", "total": "5.00"}]}
    [entry] = await store.sync(unknown)
    assert not entry.get("number_held"), entry
    store.imports.clear()
    async with ui_signed_in(store.tok) as ui:
        r = await import_as(ui, "any", unknown)
        with serving(unknown):
            line = await ui.post(f"{_ATTENTION}/import-next", headers={"HX-Request": "true"},
                                 data={"signature": "any"})
    assert r.status_code == 409, r.text
    assert refusal_text(r.json()["detail"]) == t("error.order_number_not_held")
    assert t("error.order_number_not_held") in line.text, line.text
    assert store.imports == []
    assert await store.created() == (0, None)


async def test_import_as_after_mark_reconciled_still_imports(store):
    """Mark reconciled then Import as: the person's later choice wins, and the order is
    booked once under the next free number."""
    await store.hold("doc:WOO-1001", _HOLDERS["draft"])
    [entry] = await store.sync()
    async with ui_signed_in(store.tok) as ui:
        r = await ui.api.post("/connectors/woocommerce/orders/61/reconciled", json={"signature": entry["signature"]})
        assert r.status_code == 200, r.text
        r = await import_as(ui, entry["signature"])
    assert r.status_code == 200, r.text
    assert r.json() == {"number": "WOO-1001-2", "doc_id": _DOC}
    assert await store.created() == (1, "WOO-1001-2")


async def test_an_imported_order_keeps_its_suffixed_number_when_it_changes(store):
    """An order imported as WOO-1001-2 keeps that number on later changes, while the
    holder still keeps WOO-1001: nothing returns to the attention list."""
    await store.hold("doc:WOO-1001", _HOLDERS["draft"])
    [entry] = await store.sync()
    async with ui_signed_in(store.tok) as ui:
        r = await import_as(ui, entry["signature"])
    assert r.status_code == 200, r.text
    store.imports.clear()
    assert await store.sync({**_ORDER, "status": "on-hold"}) == []
    assert store.imports == ["61"]
    assert (await store.created())[1] == "WOO-1001-2"


@pytest.mark.parametrize(("order_id", "status"), [("abc", 422), ("61x", 422), ("999", 404)])
async def test_import_as_refuses_an_order_it_cannot_name(store, order_id, status):
    """Import as takes a WooCommerce order number on the attention list: anything else is
    refused and nothing is imported."""
    await store.hold("doc:WOO-1001", _HOLDERS["draft"])
    [entry] = await store.sync()
    store.imports.clear()
    async with ui_signed_in(store.tok) as ui:
        with serving():
            r = await ui.api.post(f"/connectors/woocommerce/orders/{order_id}/import-next",
                                  json={"signature": entry["signature"]})
    assert r.status_code == status, r.text
    assert store.imports == []
    assert await store.created() == (0, None)


async def test_import_as_answers_the_reason_an_order_still_waits(store, monkeypatch):
    """When the sync Import as runs leaves the order waiting, the person gets the reason
    it waits on, not a number."""
    from ui.i18n import refusal_text, t

    await store.hold("doc:WOO-1001", _HOLDERS["draft"])
    [entry] = await store.sync()
    monkeypatch.setattr("celerp_connectors.routes._manual_sync", AsyncMock(return_value=None))
    async with ui_signed_in(store.tok) as ui:
        r = await ui.api.post("/connectors/woocommerce/orders/61/import-next", json={"signature": entry["signature"]})
    assert r.status_code == 409, r.text
    assert refusal_text(r.json()["detail"]) == t("connectors.err_order_still_refused", reason=refusal_text(entry["reason"]))
    assert await store.created() == (0, None)


# The order as WooCommerce has it after the person reviewed it: another total.
_CHANGED = {**_ORDER, "total": "7.00",
            "line_items": [{"name": "Widget", "quantity": 1, "price": "7.00", "total": "7.00"}]}


def _asks_again(entry: dict) -> bool:
    """The entry asks the person to confirm Import as again, for the order as it is now."""
    from celerp_docs.doc_service import woocommerce_reconciliation_signature
    from ui.i18n import refusal_text, t

    return (refusal_text(entry["reason"]) == t("connectors.import_as_order_changed", next="WOO-1001-2")
            and entry["signature"] == woocommerce_reconciliation_signature(_CHANGED)
            and entry["number_held"]["next_number"] == "WOO-1001-2" and "import_next" not in entry)


async def test_import_as_refuses_a_signature_the_order_no_longer_has(store):
    """Import as names the order state the person reviewed: one the attention list no longer
    shows is refused before anything is stored or imported."""
    from ui.i18n import refusal_text, t

    await store.hold("doc:WOO-1001", _HOLDERS["draft"])
    [entry] = await store.sync()
    store.imports.clear()
    async with ui_signed_in(store.tok) as ui:
        r = await import_as(ui, "0" * 64)
        missing = await ui.api.post("/connectors/woocommerce/orders/61/import-next")
    assert r.status_code == 409, r.text
    assert refusal_text(r.json()["detail"]) == t("connectors.order_changed_in_woocommerce")
    assert missing.status_code == 422, missing.text
    assert await store.attention() == [entry]
    assert store.imports == [] and await store.created() == (0, None)


async def test_import_as_never_imports_an_order_changed_since_review(store):
    """The order changes in WooCommerce between the review and the sync Import as runs: the
    sync drops the choice, imports nothing, and the entry asks the person to confirm again for
    the order as it is now; confirming again imports it once."""
    from html import unescape

    from ui.i18n import refusal_text, t

    await store.hold("doc:WOO-1001", _HOLDERS["draft"])
    [entry] = await store.sync()
    async with ui_signed_in(store.tok) as ui:
        r = await import_as(ui, entry["signature"], _CHANGED)
        assert r.status_code == 409, r.text
        assert refusal_text(r.json()["detail"]) == t("connectors.err_order_still_refused",
                                                     reason=t("connectors.import_as_order_changed", next="WOO-1001-2"))
        assert await store.created() == (0, None)
        [again] = await store.attention()
        assert _asks_again(again), again
        page = await ui.get("/settings/connectors/woocommerce")
        assert t("connectors.import_as_order_changed", next="WOO-1001-2") in unescape(page.text), page.text
        assert f'"signature":"{again["signature"]}"' in unescape(page.text), page.text
        r = await import_as(ui, again["signature"], _CHANGED)
    assert r.status_code == 200, r.text
    assert await store.created() == (1, "WOO-1001-2")


async def test_a_failed_sync_keeps_the_choice_with_its_signature(store):
    """The sync Import as runs fails: the choice stays with the order state it was made for.
    An automatic sync of that same state imports the order; it is never imported twice."""
    await store.hold("doc:WOO-1001", _HOLDERS["draft"])
    [entry] = await store.sync()
    async with ui_signed_in(store.tok) as ui:
        r = await import_as(ui, entry["signature"], None)
    assert r.status_code != 200, r.text
    assert [e.get("import_next") for e in await store.attention()] == [entry["signature"]]
    assert await store.created() == (0, None)
    assert await store.sync(purpose="schedule") == []
    assert await store.created() == (1, "WOO-1001-2")


async def test_a_failed_sync_then_a_changed_order_asks_again_on_the_automatic_retry(store):
    """The sync Import as runs fails, then the order changes before the automatic retry: the
    retry drops the choice, imports nothing, and asks the person to confirm again."""
    await store.hold("doc:WOO-1001", _HOLDERS["draft"])
    [entry] = await store.sync()
    async with ui_signed_in(store.tok) as ui:
        r = await import_as(ui, entry["signature"], None)
    assert r.status_code != 200, r.text
    [again] = await store.sync(_CHANGED, purpose="schedule")
    assert _asks_again(again), again
    assert await store.created() == (0, None)


async def test_undo_after_mark_reconciled_never_revives_an_earlier_import_as(store):
    """Import as (its sync fails), then Mark reconciled, then Undo: each decision replaces the
    one before, so after the Undo the order waits on a person again and no sync imports it
    under the next number until they choose Import as again."""
    await store.hold("doc:WOO-1001", _HOLDERS["draft"])
    [entry] = await store.sync()
    sig = entry["signature"]
    async with ui_signed_in(store.tok) as ui:
        r = await import_as(ui, sig, None)
        assert r.status_code != 200, r.text
        r = await ui.api.post("/connectors/woocommerce/orders/61/reconciled", json={"signature": sig})
        assert r.status_code == 200, r.text
        assert [e.get("import_next") for e in await store.attention()] == [None]
        await store.sync(purpose="schedule")
        assert await store.created() == (0, None)
        r = await ui.api.delete("/connectors/woocommerce/orders/61/reconciled")
        assert r.status_code == 200, r.text
        [waiting] = await store.attention()
        assert "import_next" not in waiting and not waiting.get("reconciled"), waiting
        await store.sync(purpose="schedule")
    assert await store.created() == (0, None)


async def test_a_mark_after_a_failed_import_as_holds_when_the_order_changes(store):
    """Import as (its sync fails), then Mark reconciled, then the order changes: the earlier
    Import as went with the mark, so the changed order is not imported under the next number."""
    await store.hold("doc:WOO-1001", _HOLDERS["draft"])
    [entry] = await store.sync()
    async with ui_signed_in(store.tok) as ui:
        r = await import_as(ui, entry["signature"], None)
        assert r.status_code != 200, r.text
        r = await ui.api.post("/connectors/woocommerce/orders/61/reconciled", json={"signature": entry["signature"]})
        assert r.status_code == 200, r.text
    await store.sync(_CHANGED, purpose="schedule")
    assert await store.created() == (0, None)


async def test_a_choice_dropped_at_a_change_stays_dropped_when_the_order_changes_back(store):
    """Import as (its sync fails), the order changes (the choice goes), then changes back to the
    reviewed state: the order still waits for the person to choose again."""
    await store.hold("doc:WOO-1001", _HOLDERS["draft"])
    [entry] = await store.sync()
    async with ui_signed_in(store.tok) as ui:
        r = await import_as(ui, entry["signature"], None)
    assert r.status_code != 200, r.text
    [again] = await store.sync(_CHANGED, purpose="schedule")
    assert "import_next" not in again
    await store.sync(_ORDER, purpose="schedule")
    assert await store.created() == (0, None)


async def test_one_writer_sets_a_persons_decision_on_an_attention_entry():
    """Mark reconciled, Undo and Import as are written by one function, which replaces every
    earlier decision; no other code in the app sets the decision keys on an existing entry."""
    import ast
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    writers = set()
    for path in [*root.glob("celerp/**/*.py"), *root.glob("default_modules/*/*/**/*.py")]:
        if "tests" in path.parts:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for node in ast.walk(fn):
                targets = node.targets if isinstance(node, ast.Assign) else []
                pops = [node.func.value] if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                                             and node.func.attr in ("pop", "setdefault", "update")) else []
                keys = [t.slice.value for t in targets if isinstance(t, ast.Subscript)
                        and isinstance(t.slice, ast.Constant)]
                keys += [a.value for p in pops for a in node.args[:1] if isinstance(a, ast.Constant)]
                keys += [k.value for p in pops for a in node.args[:1] if isinstance(a, ast.Dict)
                         for k in a.keys if isinstance(k, ast.Constant)]
                keys += [kw.arg for p in pops for kw in node.keywords]
                if {"reconciled", "import_next"} & set(keys):
                    writers.add((path.relative_to(root).as_posix(), fn.name))
    assert writers == {
        ("default_modules/celerp-connectors/celerp_connectors/routes.py", "_set_held_order_decision"),
        # A fresh entry for a vanished order, mirroring the mark stored on its document.
        ("default_modules/celerp-docs/celerp_docs/doc_service.py", "hold_missing_woocommerce_order"),
    }, writers


async def test_two_import_as_requests_at_once_book_the_order_once(store):
    """Two Import as requests for the same review at the same time make one choice and one
    import: the order is booked once, under one number, and the other request is refused
    (the sync was busy, or the order was already off the list)."""
    import asyncio

    await store.hold("doc:WOO-1001", _HOLDERS["draft"])
    [entry] = await store.sync()
    async with ui_signed_in(store.tok) as ui:
        with serving():
            first, second = await asyncio.gather(*[
                ui.api.post("/connectors/woocommerce/orders/61/import-next", json={"signature": entry["signature"]})
                for _ in range(2)])
    statuses = sorted([first.status_code, second.status_code])
    assert statuses[0] == 200 and statuses[1] in (404, 409), (first.text, second.text)
    assert await store.created() == (1, "WOO-1001-2")
    assert store.imports.count("61") == 2, "the first sync found the held number; one more booked it"
    assert await store.attention() == []




@pytest.mark.parametrize("module", WooCommerceConnector.sync_orders.needs_modules)
async def test_import_as_with_a_module_the_order_sync_needs_off_refuses_before_saving_the_choice(store, module):
    """Import as with a module the order import relies on turned off answers the module's
    keyed refusal and keeps nothing: the choice is not saved and the order is not imported,
    so turning the module back on leaves the person where they were."""
    import uuid

    from celerp.db import get_session_ctx
    from celerp.modules.loader import loaded_modules
    from celerp.modules.registry import set_enabled
    from celerp.services.company_lock import locked_company

    await store.hold("doc:WOO-1001", _HOLDERS["draft"])
    [entry] = await store.sync()
    async with get_session_ctx() as session:
        held = await locked_company(session, uuid.UUID(store.cid))
        held.settings = set_enabled(held.settings or {}, {m["name"] for m in loaded_modules()} - {module})
        await session.commit()
    async with ui_signed_in(store.tok) as ui:
        r = await import_as(ui, entry["signature"])
    assert r.status_code == 403 and r.json()["detail"]["message_key"] == "modules.off_for_company", r.text
    assert [e.get("import_next") for e in await store.attention()] == [None]
    assert store.imports == ["61"] and await store.created() == (0, None)
