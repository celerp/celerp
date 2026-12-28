# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Shopify's privacy requests reach the desktop as Celerp Connect deliveries of type
``shopify.compliance``. The install declares the type in its hello, and each topic does
what the merchant's customers are owed: customers/redact anonymizes the contact,
customers/data_request gives the company a download of what it holds for that customer, and
shop/redact removes the store link and what the store's customers gave, while the imported
records stay in the books.
Each delivery is acknowledged once handled.

These run on the real database, through the app's own sessions."""
from __future__ import annotations

import asyncio
import json
import uuid

import httpx
import pytest
import respx
import sqlalchemy as sa

from company_backup_support import company
from connector_test_support import connected
from migration_support import maker, real_client, real_engine  # noqa: F401
from test_first_sync_requests import store_owner  # noqa: F401 - fixture
from test_shopify_link_ownership import _cloud, _relay

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("connector_modules_running", "signed_in_to_cloud")]

SHOP = "review-store.myshopify.com"
ERASED = f"{SHOP} uninstalled Celerp, so Shopify asked for its data to be erased."
CUSTOMER = {"id": 7001, "first_name": "Ada", "last_name": "Buyer", "email": "ada@example.com",
            "phone": "+15550100", "addresses": [{"city": "Springfield", "country": "United States"}]}


def _client():
    from celerp.gateway.client import GatewayClient
    client = GatewayClient.__new__(GatewayClient)
    sent: list[dict] = []

    async def send(ws, msg):
        sent.append(msg)

    client._ws = object()
    client._send = send
    client._spawn = lambda coro: coro  # awaited by the test
    return client, sent


async def _deliver(topic: str, data: dict) -> list[dict]:
    client, sent = _client()
    payload = {"delivery_id": str(uuid.uuid4()), "topic": topic, "data": {"shop_domain": SHOP, **data}}
    await client._handle_shopify_compliance(payload)
    return [m for m in sent if m.get("type") == "event.ack" and m["payload"]["delivery_id"] == payload["delivery_id"]]


async def _contacts(owner) -> list[dict]:
    r = await owner.api.get("/crm/contacts", headers={"Authorization": f"Bearer {owner.tok}"})
    assert r.status_code == 200, r.text
    return r.json()["items"]


async def _notes(engine, cid: str) -> list[str]:
    from celerp.models.notification import Notification
    async with engine.connect() as conn:
        rows = (await conn.execute(sa.select(Notification.title, Notification.body).where(
            Notification.company_id == uuid.UUID(cid)))).all()
    return [f"{title} {body}" for title, body in rows]


UNREACHABLE, REFUSED, EXPIRED = "unreachable", "refused", "expired"


@pytest.fixture
def relay_links():
    """Celerp Connect mocked at HTTP only, giving the answers its own code gives:
    ``relay_links(store, state)`` sets what it answers now. ``store`` is the linked store, None
    for none; REFUSED is a linked store it does not sync yet, EXPIRED one whose access must be
    granted again, UNREACHABLE no answer at all. It serves no Shopify account context."""
    with respx.mock(assert_all_called=False) as mock:
        def answer(store, state=None):
            refusal = {"code": "scopes_needed", "message": "Allow Connect to sync your store"}
            token = {
                None: (200, {"platform": "shopify", "access_token": "shpat_live", "store_handle": store}),
                REFUSED: (403, {"detail": refusal}),
                EXPIRED: (409, {"detail": "Open the app from Shopify Admin"}),
            }
            answers = {
                "/shopify/link": (200, {
                    "shop": store, "instance_id": str(uuid.uuid4()) if store else None,
                    "scopes": ["read_customers", "read_products"] if store else [],
                    "sync_refused": refusal if state == REFUSED else None}),
                "/tokens/shopify/access-token": token[state] if store else (
                    404, {"detail": "No shopify connection found"}),
                "/tokens/shopify/context": (404, {"detail": "Not Found"}),
            } if state != UNREACHABLE else {}
            _cloud(mock)
            mock.get(url__startswith=f"{_relay()}/").mock(side_effect=lambda request: (
                httpx.Response(answers[request.url.path][0], json=answers[request.url.path][1])
                if answers else _unreachable()))
            return mock
        yield answer


def _unreachable():
    raise httpx.ConnectError("down")


async def _held(engine, cid: str) -> list[dict]:
    """The company's contacts as its projections hold them."""
    from celerp.models.projections import Projection
    async with engine.connect() as conn:
        rows = (await conn.execute(sa.select(Projection.state).where(
            Projection.company_id == uuid.UUID(cid), Projection.entity_type == "contact"))).all()
    return [dict(r[0]) for r in rows]


async def _requests(engine, cid: str) -> list[str]:
    """The links of the company's notices that a Shopify customer asked for their data."""
    from celerp.models.notification import Notification
    async with engine.connect() as conn:
        return list((await conn.execute(sa.select(Notification.action_url).where(
            Notification.company_id == uuid.UUID(cid),
            Notification.i18n["title"].as_string() == "notice.shopify_data_request.title"))).scalars())


async def _export(owner, link: str) -> str:
    """The download a data request notice links to, as the API serves it to the owner."""
    from urllib.parse import parse_qsl, urlsplit
    from celerp.connectors.shopify import SETTINGS_PAGE
    url = urlsplit(link)
    assert url.path == f"{SETTINGS_PAGE}/privacy-export"
    r = await owner.api.get("/crm/contacts/shopify-privacy-export", params=parse_qsl(url.query),
                            headers={"Authorization": f"Bearer {owner.tok}"})
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("text/csv")
    return r.text


async def _record_shopify_store(cid: str, store: str) -> None:
    """Record the store the company's connection syncs with, as its first sync does."""
    from celerp.connectors.ownership import _record_store
    from celerp.db import get_session_ctx
    async with get_session_ctx() as session:
        await _record_store(session, cid, "shopify", store)
        await session.commit()


async def _shopify_link(engine, cid: str) -> list:
    from celerp.models.connector_config import ConnectorConfig
    async with engine.connect() as conn:
        return (await conn.execute(sa.select(ConnectorConfig.id).where(
            ConnectorConfig.company_id == cid, ConnectorConfig.connector == "shopify"))).all()


async def test_desktop_shopify_compliance_delivery(store_owner, real_engine, relay_links):
    from celerp.connectors.upsert import upsert_contact_from_shopify
    from celerp.gateway.client import GatewayClient
    from celerp.models.connector_config import ConnectorConfig

    # The hello declares the delivery type, so Celerp Connect sends it to this install.
    assert "shopify.compliance" in GatewayClient._DELIVERIES
    assert GatewayClient._DELIVERIES["shopify.compliance"] == "_handle_shopify_compliance"

    await connected(store_owner.cid, "shopify", {"customers": "inbound"})
    await upsert_contact_from_shopify(store_owner.cid, CUSTOMER, store=SHOP)
    [held] = [c for c in await _contacts(store_owner) if c.get("email") == "ada@example.com"]

    # customers/data_request: the company is given what it holds for the customer to download.
    acks = await _deliver("customers/data_request", {"customer": {"id": 7001, "email": "ada@example.com"},
                                                     "data_request": {"id": 9001}})
    assert len(acks) == 1
    [link] = await _requests(real_engine, store_owner.cid)
    assert "Ada Buyer" in await _export(store_owner, link)

    # customers/redact: the contact stays as a record but no longer names the customer.
    acks = await _deliver("customers/redact", {"customer": {"id": 7001, "email": "ada@example.com"},
                                               "orders_to_redact": []})
    assert len(acks) == 1
    after = {c["id"]: c for c in await _contacts(store_owner)}
    assert held["id"] in after
    redacted = after[held["id"]]
    assert "Ada" not in str(redacted.get("name")) and not redacted.get("email") and not redacted.get("phone")

    # shop/redact: the relay links this install to no store now, so the store link is
    # removed, the records stay, and the company is told.
    relay_links(None)
    acks = await _deliver("shop/redact", {"shop_id": 42})
    assert len(acks) == 1
    async with real_engine.connect() as conn:
        left = (await conn.execute(sa.select(ConnectorConfig.id).where(
            ConnectorConfig.company_id == store_owner.cid, ConnectorConfig.connector == "shopify"))).all()
    assert left == []
    assert held["id"] in {c["id"] for c in await _contacts(store_owner)}
    assert any(ERASED in n for n in await _notes(real_engine, store_owner.cid))


async def test_a_customer_request_reaches_every_company_holding_the_customers_record(
        store_owner, real_engine):
    """The request follows the records imported for the customer: a company that holds
    them with no Shopify connection now is redacted, and a connected company that holds
    only another customer of the same name is not touched or told anything."""
    from celerp.connectors.upsert import upsert_contact_from_shopify
    from company_backup_support import owner

    await connected(store_owner.cid, "shopify", {"customers": "inbound"})
    await upsert_contact_from_shopify(store_owner.cid, {**CUSTOMER, "id": 8002}, store=SHOP)
    user = await owner(real_engine, email="former-link@example.com", name="Former")
    former = str(await company(real_engine, user, "Former Link Trading", "former-marker"))
    await upsert_contact_from_shopify(former, CUSTOMER, store=SHOP)

    acks = await _deliver("customers/data_request", {"customer": {"id": 7001}, "data_request": {"id": 9002}})
    assert len(acks) == 1
    assert await _requests(real_engine, store_owner.cid) == []
    assert len(await _requests(real_engine, former)) == 1

    acks = await _deliver("customers/redact", {"customer": {"id": 7001}, "orders_to_redact": []})
    assert len(acks) == 1
    [gone] = await _held(real_engine, former)
    assert "Ada" not in str(gone.get("name")) and not gone.get("email") and not gone.get("phone")
    assert any(c.get("email") == "ada@example.com" and c.get("name") == "Ada Buyer"
               for c in await _held(real_engine, store_owner.cid))


@pytest.mark.parametrize("linked", ["other-store.myshopify.com", SHOP])
async def test_a_shop_erasure_keeps_a_connection_the_relay_links_now(
        store_owner, real_engine, relay_links, linked):
    """A shop/redact that arrives after the install was linked to another store, or to the
    same store reinstalled, is for the ended link only: the connection the relay links now
    stays, the request is acknowledged and the company is not told its link was removed."""
    await connected(store_owner.cid, "shopify", {"customers": "inbound"})
    relay_links(linked)
    acks = await _deliver("shop/redact", {"shop_id": 42})
    assert len(acks) == 1
    assert len(await _shopify_link(real_engine, store_owner.cid)) == 1
    assert not any(ERASED in n for n in await _notes(real_engine, store_owner.cid))


async def test_a_shop_erasure_keeps_a_connection_made_while_the_relay_was_asked(
        store_owner, real_engine, relay_links, monkeypatch):
    """While Celerp Connect is asked which store is linked, the person disconnects Shopify and
    connects it again: the new connection is not the one that was checked, so it stays and the
    company is not told it was removed."""
    from celerp.connectors import execution
    from celerp.connectors.ownership import release_connector_ownership
    from celerp.db import get_session_ctx

    await connected(store_owner.cid, "shopify", {"customers": "inbound"})
    [before] = await _shopify_link(real_engine, store_owner.cid)
    relay_links(None)
    ask = execution.store_context

    async def _made_again_meanwhile(*args, **kwargs):
        answer = await ask(*args, **kwargs)
        async with get_session_ctx() as session:
            await release_connector_ownership(session, store_owner.cid, "shopify")
            await session.commit()
        await connected(store_owner.cid, "shopify", {"customers": "inbound"})
        return answer

    monkeypatch.setattr(execution, "store_context", _made_again_meanwhile)
    assert len(await _deliver("shop/redact", {"shop_id": 42})) == 1
    [after] = await _shopify_link(real_engine, store_owner.cid)
    assert after != before
    assert not any(ERASED in n for n in await _notes(real_engine, store_owner.cid))


OTHER_CUSTOMER = {"id": 7002, "first_name": "Grace", "last_name": "Shopper", "email": "grace@example.com"}


async def _names(engine, cid: str) -> set:
    return {c.get("name") for c in await _held(engine, cid)}


@pytest.mark.parametrize("linked", [None, "other-store.myshopify.com"])
async def test_a_shop_erasure_reaches_the_customers_kept_after_a_disconnect(
        store_owner, real_engine, relay_links, linked):
    """The company disconnected Shopify before the store's erasure arrived, whatever store is
    linked now: what the store's customers gave is erased from its contacts and their history,
    the contact stays, a customer of another store and a contact of the company's own are not
    touched, and the company is told."""
    from celerp.connectors.ownership import release_connector_ownership
    from celerp.connectors.upsert import upsert_contact_from_shopify
    from celerp.db import get_session_ctx

    await connected(store_owner.cid, "shopify", {"customers": "inbound"})
    await upsert_contact_from_shopify(store_owner.cid, CUSTOMER, store=SHOP)
    await upsert_contact_from_shopify(store_owner.cid, OTHER_CUSTOMER, store="other-store.myshopify.com")
    r = await store_owner.api.post("/crm/contacts", headers={"Authorization": f"Bearer {store_owner.tok}"},
                                   json={"name": "Own Contact"})
    assert r.status_code in (200, 201), r.text
    async with get_session_ctx() as session:
        await release_connector_ownership(session, store_owner.cid, "shopify")
        await session.commit()

    relay_links(linked)
    assert len(await _deliver("shop/redact", {"shop_id": 42})) == 1
    _holds_none(await _history(real_engine, store_owner.cid))
    names = await _names(real_engine, store_owner.cid)
    assert "Ada Buyer" not in names and {"shopify:7001", "Grace Shopper", "Own Contact"} <= names
    await _replay_matches(real_engine, store_owner.cid)
    assert any(ERASED in n for n in await _notes(real_engine, store_owner.cid))


@pytest.mark.parametrize("state", [None, REFUSED, EXPIRED])
@pytest.mark.parametrize("connection", [True, False])
async def test_a_shop_erasure_keeps_the_customers_of_a_store_linked_again(
        store_owner, real_engine, relay_links, connection, state):
    """The store installed the app again and is linked now, whether or not it may sync yet and
    whether or not the company holds its connection: its customers and its connection stay,
    the request is done and the company is not told a link was removed."""
    from celerp.connectors.upsert import upsert_contact_from_shopify

    if connection:
        await connected(store_owner.cid, "shopify", {"customers": "inbound"})
    await upsert_contact_from_shopify(store_owner.cid, CUSTOMER, store=SHOP)
    relay_links(SHOP, state)
    assert len(await _deliver("shop/redact", {"shop_id": 42})) == 1
    assert "Ada Buyer" in await _names(real_engine, store_owner.cid)
    assert len(await _shopify_link(real_engine, store_owner.cid)) == connection
    assert not any(ERASED in n for n in await _notes(real_engine, store_owner.cid))


async def test_a_shop_erasure_that_waited_for_contacts_keeps_what_the_new_link_imported(
        store_owner, real_engine, relay_links):
    """Contacts was off when the erasure came, so it waits and comes again. The person links
    the store again, turns Contacts on as the notice says and imports: nothing is erased."""
    from celerp.connectors.upsert import upsert_contact_from_shopify
    from celerp.models.company import Company
    from celerp.modules.registry import disable_for_company

    async def settings(value=None):
        async with real_engine.begin() as conn:
            this = Company.id == uuid.UUID(store_owner.cid)
            if value is not None:
                await conn.execute(sa.update(Company).where(this).values(settings=value))
            return await conn.scalar(sa.select(Company.settings).where(this))

    await connected(store_owner.cid, "shopify", {"customers": "inbound"})
    await upsert_contact_from_shopify(store_owner.cid, CUSTOMER, store=SHOP)
    was = await settings()
    await settings(disable_for_company(was, "celerp-contacts"))
    relay_links(None)
    assert await _deliver("shop/redact", {"shop_id": 42}) == []

    await connected(store_owner.cid, "shopify", {"customers": "inbound"})
    await settings(was)
    await upsert_contact_from_shopify(store_owner.cid, OTHER_CUSTOMER, store=SHOP)
    relay_links(SHOP)
    assert len(await _deliver("shop/redact", {"shop_id": 42})) == 1
    assert await _names(real_engine, store_owner.cid) >= {"Ada Buyer", "Grace Shopper"}


@pytest.mark.parametrize("answer", [
    httpx.ConnectError("down"), httpx.Response(401), httpx.Response(404, json={"detail": "Not Found"}),
    httpx.Response(500), httpx.Response(200, text="<html>"), httpx.Response(200, json={}),
    httpx.Response(200, json=[])],
    ids=["unreachable", "signed-out", "not-served", "error", "not-json", "names-no-link", "not-an-object"])
async def test_a_shop_erasure_of_kept_customers_waits_until_the_linked_store_is_known(
        store_owner, real_engine, relay_links, answer):
    """An answer that does not say which store is linked now leaves it possible that the erased
    store is linked again: nothing is erased, and the request is not reported as done but
    comes again."""
    from celerp.connectors.upsert import upsert_contact_from_shopify

    await upsert_contact_from_shopify(store_owner.cid, CUSTOMER, store=SHOP)
    mock = relay_links(None)
    mock.routes.clear()
    _cloud(mock)
    mock.get(f"{_relay()}/shopify/link").mock(side_effect=[answer])
    mock.get(f"{_relay()}/tokens/shopify/context").mock(return_value=httpx.Response(404, json={"detail": "Not Found"}))
    assert await _deliver("shop/redact", {"shop_id": 42}) == []
    assert "Ada Buyer" in await _names(real_engine, store_owner.cid)


@pytest.mark.parametrize("recorded, erased", [(None, True), (SHOP, True), ("other-store.myshopify.com", False)])
async def test_a_shop_erasure_of_a_customer_imported_before_stores_were_recorded(
        store_owner, real_engine, relay_links, recorded, erased):
    """A contact naming no store came from the store recorded for its company. With none
    recorded either, it came from the one store Celerp Connect knows this install held."""
    from celerp.connectors.upsert import upsert_contact_from_shopify

    await upsert_contact_from_shopify(store_owner.cid, CUSTOMER, store=SHOP)
    async with real_engine.begin() as conn:
        await conn.execute(sa.text(
            "UPDATE projections SET state = (state::jsonb #- '{attributes,shopify_store}')::json "
            "WHERE company_id = :c AND entity_type = 'contact'"), {"c": uuid.UUID(store_owner.cid)})
    if recorded:
        await _record_shopify_store(store_owner.cid, recorded)
    relay_links(None)
    assert len(await _deliver("shop/redact", {"shop_id": 42})) == 1
    assert ("Ada Buyer" not in await _names(real_engine, store_owner.cid)) is erased


async def test_a_store_linked_again_after_its_erasure_imports_its_customers_again(
        store_owner, real_engine, relay_links):
    """A store erasure ends with the uninstall: when the store comes back, the same customer,
    unchanged at Shopify, is imported with their details."""
    from celerp.connectors.upsert import upsert_contact_from_shopify

    await upsert_contact_from_shopify(store_owner.cid, CUSTOMER, store=SHOP)
    relay_links(None)
    assert len(await _deliver("shop/redact", {"shop_id": 42})) == 1
    assert await _names(real_engine, store_owner.cid) == {"shopify:7001"}
    assert await upsert_contact_from_shopify(store_owner.cid, CUSTOMER, store=SHOP) == "updated"
    [back] = await _held(real_engine, store_owner.cid)
    assert (back["name"], back["email"], back["phone"]) == ("Ada Buyer", "ada@example.com", "+15550100")


async def test_a_shop_erasure_waits_while_the_relay_cannot_say_which_store_is_linked(
        store_owner, real_engine, relay_links):
    """With the relay unreachable the erasure is not decided: nothing is removed and the
    delivery is not acknowledged, so Celerp Connect sends it again."""
    await connected(store_owner.cid, "shopify", {"customers": "inbound"})
    relay_links(None, UNREACHABLE)
    assert await _deliver("shop/redact", {"shop_id": 42}) == []
    assert len(await _shopify_link(real_engine, store_owner.cid)) == 1


@pytest.mark.parametrize("session", ["expired", "none"])
async def test_shop_redact_with_expired_session_keeps_connection(store_owner, real_engine, monkeypatch, session):
    """A relay session the relay refuses (401), or no way to sign in at all (no session and
    no installation credential), cannot say which store the install is linked to now: the
    erasure waits, the connection stays and the company is not told its link was removed."""
    from celerp.config import settings

    await connected(store_owner.cid, "shopify", {"customers": "inbound"})
    monkeypatch.setattr("celerp.gateway.state.relay_http_url", lambda: "https://relay.test")
    if session == "none":
        monkeypatch.setattr("celerp.gateway.state._session_token", "")
        monkeypatch.setattr(settings, "gateway_token", "")
    with respx.mock:
        asked = respx.get("https://relay.test/tokens/shopify/access-token").mock(return_value=httpx.Response(401))
        assert await _deliver("shop/redact", {"shop_id": 42}) == []
    assert asked.called == (session == "expired")
    assert len(await _shopify_link(real_engine, store_owner.cid)) == 1
    assert not any(ERASED in n for n in await _notes(real_engine, store_owner.cid))


async def _merge_into_own_contact(owner, keyed_email: str, own: dict) -> tuple[str, str]:
    """The person merges the imported contact into a contact of their own: (keyed, kept)."""
    h = {"Authorization": f"Bearer {owner.tok}"}
    r = await owner.api.post("/crm/contacts", headers=h, json=own)
    assert r.status_code in (200, 201), r.text
    kept = r.json()["id"]
    [keyed] = [c["id"] for c in await _contacts(owner) if c.get("email") == keyed_email]
    r = await owner.api.post("/crm/contacts/merge", headers=h,
                             json={"target_contact_id": kept, "source_contact_ids": [keyed]})
    assert r.status_code == 200, r.text
    return keyed, kept


async def test_a_customer_erasure_keeps_what_the_merged_contact_holds_from_elsewhere(store_owner, real_engine):
    """The person merged the customer's imported contact into one of their own: the
    erasure clears what came from Shopify and leaves the kept contact's own name, email
    and phone as they were."""
    from celerp.connectors.upsert import upsert_contact_from_shopify

    await upsert_contact_from_shopify(store_owner.cid, CUSTOMER, store=SHOP)
    own = {"name": "Buyer Holdings", "email": "accounts@holdings.example.com", "phone": "+15550199"}
    _, kept = await _merge_into_own_contact(store_owner, "ada@example.com", own)

    assert len(await _deliver("customers/redact", {"customer": {"id": 7001}, "orders_to_redact": []})) == 1
    states = await _held(real_engine, store_owner.cid)
    [after] = [s for s in states if s.get("name") == "Buyer Holdings"]
    assert (after.get("email"), after.get("phone")) == (own["email"], own["phone"])
    assert not any("Ada" in str(s.get("name")) or s.get("email") == "ada@example.com" for s in states)


async def test_a_customer_erasure_clears_what_shopify_wrote_onto_the_kept_contact(store_owner, real_engine):
    """After the merge Shopify updated the customer, so the kept contact now holds the
    customer's details: those are cleared."""
    from celerp.connectors.upsert import upsert_contact_from_shopify

    await upsert_contact_from_shopify(store_owner.cid, CUSTOMER, store=SHOP)
    await _merge_into_own_contact(store_owner, "ada@example.com", {"name": "Buyer Holdings"})
    await upsert_contact_from_shopify(store_owner.cid, {**CUSTOMER, "phone": "+15550111"}, store=SHOP)

    assert len(await _deliver("customers/redact", {"customer": {"id": 7001}, "orders_to_redact": []})) == 1
    for state in await _held(real_engine, store_owner.cid):
        assert "Ada" not in str(state.get("name")), state
        assert state.get("email") != "ada@example.com" and state.get("phone") not in ("+15550100", "+15550111")
        assert not {"city", "country"} & set(state.get("attributes") or {}), state


async def test_a_customer_request_waits_for_contacts_and_says_so(store_owner, real_engine):
    """With Contacts turned off the request is not acknowledged, so it comes again, and
    the company is told once that a privacy request waits for Contacts, naming no one."""
    from celerp.connectors.upsert import upsert_contact_from_shopify
    from celerp.models.company import Company
    from celerp.modules.registry import disable_for_company

    await upsert_contact_from_shopify(store_owner.cid, CUSTOMER, store=SHOP)
    async with real_engine.begin() as conn:
        settings = await conn.scalar(sa.select(Company.settings).where(Company.id == uuid.UUID(store_owner.cid)))
        await conn.execute(sa.update(Company).where(Company.id == uuid.UUID(store_owner.cid))
                           .values(settings=disable_for_company(settings, "celerp-contacts")))

    for _ in range(2):
        assert await _deliver("customers/redact", {"customer": {"id": 7001}, "orders_to_redact": []}) == []
    notes = await _notes(real_engine, store_owner.cid)
    waits = [n for n in notes if "Contacts" in n and "privacy" in n.lower()]
    assert len(waits) == 1, notes
    assert not any(word in waits[0] for word in ("Ada", "ada@example.com", "7001"))
    [held] = [s for s in await _held(real_engine, store_owner.cid) if s.get("email") == "ada@example.com"]
    assert held.get("name") == "Ada Buyer"


ORDER = {"id": 5001, "name": "#1001", "financial_status": "paid", "currency": "USD", "total_price": "12.50",
         "line_items": [{"title": "Tea", "quantity": 1, "price": "12.50"}]}


async def test_a_data_request_is_a_download_of_what_is_held_and_its_notice_names_no_one(store_owner, real_engine):
    """customers/data_request gives the company a download of every field it holds for the
    customer and the orders the request names, behind the contact export's permissions; the
    notice every user of the company sees names no one."""
    from celerp.connectors.upsert import upsert_contact_from_shopify, upsert_order_from_shopify

    await connected(store_owner.cid, "shopify", {"customers": "inbound", "orders": "inbound"})
    await upsert_contact_from_shopify(store_owner.cid, CUSTOMER, store=SHOP)
    await upsert_order_from_shopify(store_owner.cid, ORDER)
    await upsert_order_from_shopify(store_owner.cid, {**ORDER, "id": 5002, "name": "#1002"})

    acks = await _deliver("customers/data_request", {"customer": {"id": 7001}, "orders_requested": [5001],
                                                     "data_request": {"id": 9003}})
    assert len(acks) == 1
    [link] = await _requests(real_engine, store_owner.cid)
    [note] = [n for n in await _notes(real_engine, store_owner.cid) if "9003" in n]
    assert not any(word in note + link for word in ("Ada", "ada@example.com", "5550100", "Springfield"))
    exported = await _export(store_owner, link)
    for held in ("Ada Buyer", "ada@example.com", "+15550100", "Springfield", "United States", "#1001", "12.5"):
        assert held in exported, exported
    assert "#1002" not in exported

    # A second request for the same customer is a notice of its own.
    await _deliver("customers/data_request", {"customer": {"id": 7001}, "data_request": {"id": 9004}})
    assert len(await _requests(real_engine, store_owner.cid)) == 2


async def test_privacy_export_needs_view_documents(store_owner, real_engine):
    """The download holds the orders the request names, so a manager from whom viewing
    documents was taken away is refused it; the same manager with it gets the file."""
    from company_backup_support import member, owner, token

    user = await owner(real_engine, email="privacy-manager@example.com", name="Manager")
    await member(real_engine, user, uuid.UUID(store_owner.cid), "manager")
    headers = {"Authorization": f"Bearer {await token(real_engine, user, store_owner.cid, 'manager')}"}

    async def _status(grants: dict) -> int:
        async with maker(real_engine)() as s:
            await s.execute(sa.text("UPDATE companies SET settings = (settings::jsonb || jsonb_build_object("
                                    "'role_grants', CAST(:g AS jsonb)))::json WHERE id = :c"),
                            {"g": json.dumps(grants), "c": store_owner.cid})
            await s.commit()
        r = await store_owner.api.get("/crm/contacts/shopify-privacy-export",
                                      params={"customer": "7001", "order": "5001"}, headers=headers)
        return r.status_code

    assert await _status({}) == 200
    assert await _status({"view_documents": ["admin", "owner"]}) == 403


async def test_data_request_naming_an_imported_order_notifies_its_company(store_owner, real_engine):
    """A company that imports the store's orders but not its customers still holds the orders a
    data request names: it is told, and its download holds those orders."""
    from celerp.connectors.upsert import upsert_order_from_shopify

    await connected(store_owner.cid, "shopify", {"orders": "inbound"})
    await upsert_order_from_shopify(store_owner.cid, ORDER)

    acks = await _deliver("customers/data_request", {"customer": {"id": 7001}, "orders_requested": [5001],
                                                     "data_request": {"id": 9021}})
    assert len(acks) == 1
    [link] = await _requests(real_engine, store_owner.cid)
    assert "order=5001" in link
    assert "#1001" in await _export(store_owner, link)


async def test_an_erasure_of_a_customer_no_company_holds_yet_keeps_a_later_import_out(store_owner, real_engine):
    """A customer page read from Shopify before the erasure can be written after it. The
    erased customer is recorded although no company held them, so the page brings in the
    others and leaves the erased one out."""
    from celerp.connectors.upsert import upsert_contact_from_shopify

    assert len(await _deliver("customers/redact", {"customer": {"id": 7001}, "orders_to_redact": []})) == 1
    assert await upsert_contact_from_shopify(store_owner.cid, CUSTOMER, store=SHOP) == "noop"
    other = {**CUSTOMER, "id": 7002, "email": "bea@example.com"}
    assert await upsert_contact_from_shopify(store_owner.cid, other, store=SHOP) == "created"
    assert [c.get("email") for c in await _held(real_engine, store_owner.cid)] == ["bea@example.com"]


async def test_erasure_during_import_keeps_customer_out(store_owner, real_engine, monkeypatch):
    """The erasure arrives while the import is writing the customer and has not committed:
    whichever finishes first, nothing of the customer is left."""
    from celerp.connectors.upsert import upsert_contact_from_shopify
    from celerp.events import engine as events

    writing, go_on = asyncio.Event(), asyncio.Event()
    write = events.connector_upsert

    async def paused(*args, **kwargs):
        outcome = await write(*args, **kwargs)
        writing.set()
        await go_on.wait()
        return outcome

    monkeypatch.setattr(events, "connector_upsert", paused)
    importing = asyncio.create_task(upsert_contact_from_shopify(store_owner.cid, CUSTOMER, store=SHOP))
    await asyncio.wait_for(writing.wait(), 20)
    erasing = asyncio.create_task(_deliver("customers/redact", {"customer": {"id": 7001}, "orders_to_redact": []}))
    # An erasure that does not wait for the import finishes here, having found no contact.
    await asyncio.wait({erasing}, timeout=2)
    go_on.set()
    await asyncio.wait_for(importing, 20)
    assert len(await asyncio.wait_for(erasing, 20)) == 1
    [held] = await _held(real_engine, store_owner.cid)
    _holds_none(json.dumps(held))


async def test_a_customer_request_naming_only_an_email_is_matched_by_the_email(store_owner, real_engine):
    """The cloud sends a customer's id or email: a request with the email alone reaches the
    contacts imported with that email, in any letter case, and leaves another customer's be."""
    from celerp.connectors.upsert import upsert_contact_from_shopify

    await connected(store_owner.cid, "shopify", {"customers": "inbound"})
    await upsert_contact_from_shopify(store_owner.cid, CUSTOMER, store=SHOP)
    await upsert_contact_from_shopify(store_owner.cid, {**CUSTOMER, "id": 7002, "first_name": "Bea",
                                                        "email": "bea@example.com", "phone": "+15550199"},
                                      store=SHOP)

    acks = await _deliver("customers/data_request", {"customer": {"email": "ADA@Example.com"},
                                                     "data_request": {"id": 9005}})
    assert len(acks) == 1
    [link] = await _requests(real_engine, store_owner.cid)
    exported = await _export(store_owner, link)
    assert "Ada Buyer" in exported and "Bea" not in exported

    acks = await _deliver("customers/redact", {"customer": {"email": "ADA@Example.com"}, "orders_to_redact": []})
    assert len(acks) == 1
    held = {s.get("phone"): s for s in await _held(real_engine, store_owner.cid)}
    assert "+15550100" not in held
    assert held["+15550199"].get("name") == "Bea Buyer"
    assert not any("Ada" in str(s.get("name")) for s in held.values())



async def test_a_customer_erased_by_email_alone_stays_out_of_the_next_import(store_owner, real_engine):
    """The request names only the email, the next customer sync names the customer by id: the
    customer the email found is remembered as erased, so the import brings nothing back."""
    from celerp.connectors.upsert import upsert_contact_from_shopify

    await upsert_contact_from_shopify(store_owner.cid, CUSTOMER, store=SHOP)
    assert len(await _deliver("customers/redact", {"customer": {"email": "ada@example.com"},
                                                   "orders_to_redact": []})) == 1
    await upsert_contact_from_shopify(store_owner.cid, CUSTOMER, store=SHOP)
    _holds_none(repr(await _held(real_engine, store_owner.cid)))
    _holds_none(await _history(real_engine, store_owner.cid))


async def test_email_only_redact_erases_only_requesting_store_contacts(store_owner, real_engine):
    """A request naming only an email is for the store that sent it: of two companies each
    holding a contact with that email, imported from two stores, only the company that
    imported it from the requesting store is told of the data request and has the contact
    erased; the other company's contact keeps its email."""
    from celerp.connectors.upsert import upsert_contact_from_shopify
    from company_backup_support import owner

    await connected(store_owner.cid, "shopify", {"customers": "inbound"})
    await upsert_contact_from_shopify(store_owner.cid, CUSTOMER, store=SHOP)
    user = await owner(real_engine, email="other-store@example.com", name="Other")
    other = str(await company(real_engine, user, "Other Store Trading", "other-store-marker"))
    await upsert_contact_from_shopify(other, {**CUSTOMER, "id": 7101}, store="other-store.myshopify.com")

    acks = await _deliver("customers/data_request", {"customer": {"email": "ada@example.com"},
                                                     "data_request": {"id": 9011}})
    assert len(acks) == 1
    assert len(await _requests(real_engine, store_owner.cid)) == 1
    assert await _requests(real_engine, other) == []

    acks = await _deliver("customers/redact", {"customer": {"email": "ada@example.com"}, "orders_to_redact": []})
    assert len(acks) == 1
    [gone] = await _held(real_engine, store_owner.cid)
    assert not gone.get("email") and "Ada" not in str(gone.get("name"))
    [kept] = await _held(real_engine, other)
    assert kept.get("email") == "ada@example.com" and kept.get("name") == "Ada Buyer"


async def _export_of(owner, customer: str) -> str:
    """The privacy export asked for one customer, as the API serves it to the owner."""
    from urllib.parse import urlencode

    from celerp.connectors.shopify_compliance import EXPORT_PAGE
    return await _export(owner, f"{EXPORT_PAGE}?{urlencode({'customer': customer})}")


@pytest.mark.parametrize("named", ["7001", "ada@example.com", " ADA@Example.com "])
@pytest.mark.parametrize("recorded", [SHOP, None])
async def test_a_privacy_export_names_a_customer_by_id_or_email(store_owner, named, recorded):
    """The export finds a customer by Shopify id or by email in any letter case, and gives
    no other customer's data, also when the company records no store."""
    from celerp.connectors.upsert import upsert_contact_from_shopify

    await connected(store_owner.cid, "shopify", {"customers": "inbound"})
    if recorded:
        await _record_shopify_store(store_owner.cid, recorded)
    await upsert_contact_from_shopify(store_owner.cid, CUSTOMER, store=SHOP)
    await upsert_contact_from_shopify(store_owner.cid, {**CUSTOMER, "id": 7002, "first_name": "Bea",
                                                        "email": "bea@example.com"}, store=SHOP)
    exported = await _export_of(store_owner, named)
    assert "Ada Buyer" in exported and "Bea" not in exported


@pytest.mark.parametrize("recorded, given", [(SHOP, "Ada"), ("other-store.myshopify.com", "Bea"), (None, None)])
async def test_a_privacy_export_by_email_gives_only_this_stores_customer(store_owner, real_engine, recorded, given):
    """An email two stores' customers share names the customer of the company's own store, and
    no one when the company records no store to tell them apart. Another company's customer
    with that email is never in it."""
    from celerp.connectors.upsert import upsert_contact_from_shopify
    from company_backup_support import owner

    await connected(store_owner.cid, "shopify", {"customers": "inbound"})
    if recorded:
        await _record_shopify_store(store_owner.cid, recorded)
    await upsert_contact_from_shopify(store_owner.cid, CUSTOMER, store=SHOP)
    await upsert_contact_from_shopify(store_owner.cid, {**CUSTOMER, "id": 7101, "first_name": "Bea"},
                                      store="other-store.myshopify.com")
    user = await owner(real_engine, email="other-company@example.com", name="Other")
    other = str(await company(real_engine, user, "Other Company Trading", "other-company-marker"))
    await upsert_contact_from_shopify(other, {**CUSTOMER, "id": 7201, "first_name": "Cleo"}, store=SHOP)

    exported = await _export_of(store_owner, "ada@example.com")
    assert [name for name in ("Ada", "Bea", "Cleo") if f"{name} Buyer" in exported] == ([given] if given else [])


# What the customer gave, in every form the import and its later update stored it.
ERASED_VALUES = ("Ada Buyer", "ada@example.com", "+15550100", "+15550111", "Springfield", "United States")


async def _history(engine, cid: str) -> str:
    """Every contact event the company's ledger holds, as one text, which History and a
    replay read."""
    import json
    from celerp.models.ledger import LedgerEntry
    async with engine.connect() as conn:
        rows = (await conn.execute(sa.select(LedgerEntry.data, LedgerEntry.metadata_).where(
            LedgerEntry.company_id == uuid.UUID(cid), LedgerEntry.entity_type == "contact"))).all()
    return json.dumps([list(r) for r in rows])


async def _replay_matches(engine, cid: str) -> None:
    """Rebuilding the company's records from its ledger gives back the contacts it holds."""
    from celerp.projections.engine import ProjectionEngine
    from celerp.services.company_lock import lock_company
    before = sorted(map(repr, await _held(engine, cid)))
    async with maker(engine)() as s:
        await lock_company(s, uuid.UUID(cid))
        await ProjectionEngine.rebuild(s, uuid.UUID(cid))
        await s.commit()
    assert sorted(map(repr, await _held(engine, cid))) == before


def _holds_none(text: str) -> None:
    left = [v for v in ERASED_VALUES if v in text]
    assert not left, left


async def test_a_customer_erasure_leaves_no_erased_value_in_the_contacts_history(store_owner, real_engine):
    """The erasure reaches the contact's earlier events too: no event the ledger holds keeps
    a value the customer gave, a rebuild from the ledger brings none back, and what this
    installation keeps to finish the erasure later is the customer's Shopify id alone."""
    import json
    from celerp.connectors.upsert import upsert_contact_from_shopify
    from celerp.models.auth import SystemRuntimeState

    await upsert_contact_from_shopify(store_owner.cid, CUSTOMER, store=SHOP)
    await upsert_contact_from_shopify(store_owner.cid, {**CUSTOMER, "phone": "+15550111"}, store=SHOP)
    assert "ada@example.com" in await _history(real_engine, store_owner.cid)

    assert len(await _deliver("customers/redact", {"customer": {"id": 7001}, "orders_to_redact": []})) == 1
    _holds_none(await _history(real_engine, store_owner.cid))
    await _replay_matches(real_engine, store_owner.cid)
    _holds_none(repr(await _held(real_engine, store_owner.cid)))
    async with real_engine.connect() as conn:
        kept = json.dumps(await conn.scalar(sa.select(SystemRuntimeState.value)))
    assert "7001" in kept
    _holds_none(kept)


async def test_a_merged_contacts_history_loses_only_what_shopify_gave(store_owner, real_engine):
    """On the contact the person merged the import into, the earlier events lose the values
    Shopify gave and keep the contact's own, and a rebuild from the ledger agrees."""
    from celerp.connectors.upsert import upsert_contact_from_shopify

    await upsert_contact_from_shopify(store_owner.cid, CUSTOMER, store=SHOP)
    own = {"name": "Buyer Holdings", "email": "accounts@holdings.example.com"}
    await _merge_into_own_contact(store_owner, "ada@example.com", own)
    await upsert_contact_from_shopify(store_owner.cid, {**CUSTOMER, "phone": "+15550111"}, store=SHOP)

    assert len(await _deliver("customers/redact", {"customer": {"id": 7001}, "orders_to_redact": []})) == 1
    history = await _history(real_engine, store_owner.cid)
    _holds_none(history)
    assert own["email"] in history and own["name"] in history
    await _replay_matches(real_engine, store_owner.cid)


async def test_a_company_backup_from_before_an_erasure_restores_without_the_erased_customer(
        store_owner, real_engine):
    """A company backup taken before the erasure, restored after it, comes back with the
    customer's contact anonymized and no erased value in its history."""
    from types import SimpleNamespace
    from company_backup_support import download, restore_as_new
    from celerp.connectors.upsert import upsert_contact_from_shopify

    await upsert_contact_from_shopify(store_owner.cid, CUSTOMER, store=SHOP)
    backup = await download(store_owner.api, store_owner.tok)
    assert len(await _deliver("customers/redact", {"customer": {"id": 7001}, "orders_to_redact": []})) == 1

    co = SimpleNamespace(api=store_owner.api, tok=store_owner.tok,
                         headers={"Authorization": f"Bearer {store_owner.tok}"})
    restored = await restore_as_new(co, backup)
    held = await _held(real_engine, restored)
    assert any(s.get("name") == "shopify:7001" for s in held), held
    _holds_none(repr(held))
    _holds_none(await _history(real_engine, restored))


async def test_a_system_recovery_to_before_an_erasure_erases_the_customer_again(
        store_owner, real_engine, tmp_path, monkeypatch):
    """A whole-installation recovery from a backup taken before the erasure brings the
    database back as it was then; the erasure is carried across it and done again."""
    from celerp.connectors.upsert import upsert_contact_from_shopify
    from celerp.models.auth import SystemRuntimeState
    from celerp.models.ledger import LedgerEntry
    from celerp.models.projections import Projection
    from celerp.services import backup_import
    from test_system_recovery import _archive, _import_internals

    cid = uuid.UUID(store_owner.cid)
    await upsert_contact_from_shopify(store_owner.cid, CUSTOMER, store=SHOP)
    tables = (Projection, LedgerEntry)
    async with real_engine.connect() as conn:
        earlier = {t: [dict(r._mapping) for r in (await conn.execute(
            sa.select(t.__table__).where(t.company_id == cid))).all()] for t in tables}
        state = await conn.scalar(sa.select(SystemRuntimeState.value))
    assert len(await _deliver("customers/redact", {"customer": {"id": 7001}, "orders_to_redact": []})) == 1

    _import_internals(monkeypatch, tmp_path)

    async def _write_back():
        # The backup's database: the company's records and the runtime state as they were.
        async with real_engine.begin() as conn:
            await conn.execute(sa.update(SystemRuntimeState).values(value=state or {}))
            for t in tables:
                await conn.execute(sa.delete(t).where(t.company_id == cid))
                await conn.execute(sa.insert(t.__table__), earlier[t])

    async def _back_to_before(dump_path, url):
        # In a task of its own: the restore script writes from its own process, so the lock
        # graph must not charge these rows to the recovery that waits for it.
        await asyncio.create_task(_write_back())

    monkeypatch.setattr(backup_import, "_run_restore_script", _back_to_before)
    result = await backup_import.run_recovery(_archive(tmp_path / "whole.celerp-backup"))
    assert result.ok is True, result.error
    held = await _held(real_engine, store_owner.cid)
    assert any(s.get("name") == "shopify:7001" for s in held), held
    _holds_none(repr(held))
    _holds_none(await _history(real_engine, store_owner.cid))
