# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Integration guard for the shared connector upsert layer (celerp/connectors/upsert.py).

These tests drive the REAL upsert shims against a REAL database — they do NOT
mock `celerp.connectors.upsert.*` the way the connector unit tests do. That mock
is exactly what hid a class of bugs where the shim imported a non-existent module
(`celerp.services.docs`) or delegated to a function that was never written: every
connector test was green while order/contact/invoice import raised at runtime.

The service functions open their own `celerp.db.SessionLocal`, so we point that at
the test's savepoint-isolated session (commits become savepoints, rolled back at
teardown) and seed a real company so the ledger FK is satisfied.
"""
from __future__ import annotations

import json
import uuid
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy import select, text

from celerp.services.company_lock import locked_company
from celerp.models.accounting import UserCompany
from celerp.models.company import Company, User
import celerp.connectors.upsert as u

from connector_test_support import add_item, inside_execution, shopify_from_rest, shopify_graphql_url  # noqa: F401
from test_helpers import make_authed_token, own_sessions_on, provision_company_books, ui_signed_in
from migration_support import real_engine  # noqa: F401 - fixture

pytestmark = pytest.mark.usefixtures("connector_modules_running")


async def _seed_companies(session, *names: str) -> list[uuid.UUID]:
    """One owned company per name; every owner is inserted before any company, as
    provisioning orders them."""
    seeds = [(name, uuid.uuid4(), uuid.uuid4()) for name in names]
    for name, _, uid in seeds:
        session.add(User(
            id=uid, email=f"{name.lower()}-{uid.hex[:8]}@example.test",
            name=f"{name} Owner", auth_hash=None,
        ))
    await session.flush()
    for name, cid, _ in seeds:
        session.add(Company(
            id=cid, name=name, slug=f"{name.lower()}-{cid.hex[:8]}",
            settings={"currency": "USD"},
        ))
    await session.flush()
    for _, cid, uid in seeds:
        session.add(UserCompany(
            user_id=uid, company_id=cid, role="owner", is_active=True,
        ))
    for _, cid, _ in seeds:
        await provision_company_books(session, cid)
    await session.commit()  # provisioning commits each company before any request uses it
    return [cid for _, cid, _ in seeds]


async def _seed_company(session, name: str) -> uuid.UUID:
    return (await _seed_companies(session, name))[0]


@pytest_asyncio.fixture
async def use_test_session(session, monkeypatch):
    """The connector services' own SessionLocal opens sessions of its own on the test's
    connection (own_sessions_on)."""
    monkeypatch.setattr("celerp.db.SessionLocal", await own_sessions_on(session))
    return session


# Connector events key the ledger on "{idem_key}:{content_hash}" so a changed re-import
# updates the same entity rather than dedup'ing; match all events for one external item.
async def _ledger_rows(session, cid, idem_key) -> int:
    return await session.scalar(text(
        "SELECT count(*) FROM ledger WHERE company_id = :c AND idempotency_key LIKE :k"
    ), {"c": cid, "k": idem_key + ":%"})


async def _state(session, cid, idem_key) -> dict:
    """The projection state for the entity imported under this idempotency key (latest event)."""
    row = (await session.execute(text(
        "SELECT entity_id FROM ledger WHERE company_id = :c AND idempotency_key LIKE :k "
        "ORDER BY id DESC LIMIT 1"
    ), {"c": cid, "k": idem_key + ":%"})).first()
    st = await session.scalar(text(
        "SELECT state FROM projections WHERE company_id = :c AND entity_id = :e"
    ), {"c": cid, "e": row[0]})
    return st or {}


async def woo_contact(company_id: str, customer: dict) -> str:
    """A WooCommerce order's customer, imported with the order."""
    from celerp_contacts.services import upsert_contact_from_woocommerce

    outcome, _ = await upsert_contact_from_woocommerce(company_id, customer)
    return outcome


# ── Orders / invoices ─────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_woocommerce_order_creates_doc(use_test_session):
    session = use_test_session
    cid = await _seed_company(session, "WooOrd")
    order = {
        "id": 55, "number": "1001", "status": "completed", "date_paid": "2024-06-01T10:00:00",
        "line_items": [{"name": "Widget", "quantity": 2, "price": "5.00", "total": "10.00"}],
        "total": "10.00",
    }
    assert await u.upsert_order_from_woocommerce(str(cid), order) == "created"
    assert await u.upsert_order_from_woocommerce(str(cid), order) == "noop"  # dedup
    assert await _ledger_rows(session, cid, "woocommerce:order:55") >= 1
    st = await _state(session, cid, "woocommerce:order:55")
    assert st["doc_type"] == "invoice"
    assert st["status"] == "paid"
    assert st["finalized"] is True
    assert st["total"] == 10.0
    assert st["line_items"][0]["unit_price"] == 5.0
    assert st["woocommerce_order_id"] == "55"


@pytest.mark.asyncio
async def test_a_woocommerce_order_not_yet_paid_owes_its_total(use_test_session):
    session = use_test_session
    cid = await _seed_company(session, "WooOwed")
    order = {"id": 56, "number": "1002", "status": "on-hold",
             "line_items": [{"name": "Widget", "quantity": 2, "price": "5.00", "total": "10.00"}], "total": "10.00"}
    assert await u.upsert_order_from_woocommerce(str(cid), order) == "created"
    st = await _state(session, cid, "woocommerce:order:56")
    assert (st["total"], st["amount_paid"], st["amount_outstanding"]) == (10.0, 0.0, 10.0)

    # Synced again with a changed total, the order owes the new total.
    order = {**order, "line_items": [{"name": "Widget", "quantity": 3, "price": "5.00", "total": "15.00"}],
             "total": "15.00"}
    await u.upsert_order_from_woocommerce(str(cid), order)
    st = await _state(session, cid, "woocommerce:order:56")
    assert (st["total"], st["amount_paid"], st["amount_outstanding"]) == (15.0, 0.0, 15.0)


@pytest.mark.parametrize("state", ["live", "merged", "deleted"])
async def test_a_woocommerce_order_names_the_live_contact_of_its_customer(use_test_session, state):
    """A registered customer's order names the contact the person kept after a merge, keeps the
    customer's snapshot alone when they deleted it, and never writes onto either."""
    from celerp.events.engine import emit_event

    session = use_test_session
    cid = await _seed_company(session, f"WooContact{state}")
    src = "contact:woocommerce:customer:7"
    customer = {"id": 7, "first_name": "Buyer", "last_name": "Co", "email": "buyer@example.com", "billing": {}}
    assert await woo_contact(str(cid), customer) == "created"
    kept = "contact:kept-7"

    async def emit(entity_id, event_type, data):
        await emit_event(session, company_id=cid, entity_id=entity_id, entity_type="contact", event_type=event_type,
                         data=data, actor_id=None, location_id=None, source="api",
                         idempotency_key=str(uuid.uuid4()), metadata_={})

    if state == "merged":
        await emit(kept, "crm.contact.created", {"name": "Buyer Company Ltd", "contact_type": "customer"})
        await emit(src, "crm.contact.updated", {"fields_changed": {"merged_into": {"new": kept}}})
    elif state == "deleted":
        await emit(src, "crm.contact.updated", {"fields_changed": {"deleted": {"new": True}}})
    await session.commit()
    before = await _ledger_rows_of(session, cid, src)
    order = {
        "id": 56, "number": "1002", "status": "completed", "date_paid": "2024-06-01T10:00:00", "customer_id": 7,
        "billing": {"first_name": "Buyer", "last_name": "Co", "email": "new@example.com"},
        "line_items": [{"name": "Widget", "quantity": 1, "price": "5.00", "total": "5.00"}], "total": "5.00",
    }
    assert await u.upsert_order_from_woocommerce(str(cid), order) == "created"
    st = await _state(session, cid, "woocommerce:order:56")
    assert st["contact_id"] == {"live": src, "merged": kept, "deleted": None}[state]
    assert st["contact_name"] == "Buyer Co"
    if state != "live":
        assert await _ledger_rows_of(session, cid, src) == before, "wrote onto the merged or deleted contact"


async def _ledger_rows_of(session, cid, entity_id) -> int:
    return (await session.execute(text(
        "SELECT count(*) FROM ledger WHERE company_id = :c AND entity_id = :e"), {"c": cid, "e": entity_id})).scalar_one()


@pytest.mark.asyncio
async def test_woocommerce_order_with_a_held_number_needs_attention(use_test_session, monkeypatch):
    """WOO- plus the order number is a number Celerp composes, so it is checked like every number
    Celerp issues: an order whose number another record holds lands on the attention list with
    the translated refusal naming the number, and the other orders sync under the number a
    record stores (a padded platform number stored stripped)."""
    from datetime import datetime, timezone

    import httpx
    import respx
    from fasthtml.common import to_xml

    from celerp.connectors.base import ConnectorContext
    from celerp.connectors.woocommerce import WooCommerceConnector
    from celerp.models.projections import Projection
    from celerp_docs.sequences import number_holder
    from ui.i18n import _current_lang, t
    from ui.routes.settings_connectors import _attention_item

    session = use_test_session
    cid = await _seed_company(session, "WooHeld")
    session.add(Projection(company_id=cid, entity_id="doc:typed", entity_type="doc", version=1,
                           updated_at=datetime.now(timezone.utc), state={"doc_type": "invoice", "ref_id": "WOO-1001", "status": "draft"}))
    await session.commit()

    def order(oid: int, number: str) -> dict:
        # A pending order stays a draft, so it keeps the number the upsert stored (finalizing an
        # invoice claims its INV number).
        return {"id": oid, "number": number, "status": "pending",
                "line_items": [{"name": "Widget", "quantity": 1, "price": "5.00", "total": "5.00"}],
                "total": "5.00"}

    ctx = ConnectorContext(company_id=str(cid), access_token="ck_testkey:cs_testsecret",
                           store_handle="https://store.example.com")
    monkeypatch.setattr("celerp.connectors.woocommerce.validate_public_base_url", AsyncMock(return_value=None))
    with respx.mock:
        respx.get("https://store.example.com/wp-json/wc/v3/orders").mock(return_value=httpx.Response(
            200, json=[order(61, "1001"), order(62, "1002 "), order(63, "1003")]))
        result = await WooCommerceConnector().sync_orders(ctx)

    assert [a["id"] for a in result.attention] == ["61"], result.attention
    for lang in ("en", "th"):
        token = _current_lang.set(lang)
        try:
            line = to_xml(_attention_item("woocommerce", result.attention[0], lang))
        finally:
            _current_lang.reset(token)
        assert t("documents.err_woo_number_held", lang, number="WOO-1001", holder="WOO-1001",
                 next="WOO-1001-2") in line, line
        assert "409:" not in line and "{'code'" not in line, line
        # The line names the holder as a link and offers both ways out.
        assert 'href="/docs/doc:typed"' in line, line
        assert 'hx-post="/settings/connectors/woocommerce/attention/61/reconciled"' in line, line
        assert 'hx-post="/settings/connectors/woocommerce/attention/61/import-next"' in line, line
        assert t("connectors.attention_import_as", lang, number="WOO-1001-2") in line, line
    assert await number_holder(session, str(cid), "WOO-1001", exclude_entity_id="doc:typed") is None
    assert (await _state(session, cid, "woocommerce:order:62"))["ref_id"] == "WOO-1002"
    written = await session.scalar(text(
        "SELECT data->>'ref_id' FROM ledger WHERE company_id = :c AND event_type = 'doc.created' "
        "AND idempotency_key LIKE 'woocommerce:order:62:%'"), {"c": cid})
    assert written == "WOO-1002"  # the event holds the number require_number_free returned
    assert (await _state(session, cid, "woocommerce:order:63"))["ref_id"] == "WOO-1003"


def _booked(state: dict) -> tuple:
    """(total, tax, revenue) the invoice posts, in its own currency."""
    from celerp.services.auto_je import _sale_totals

    return _sale_totals({**state, "conversion_rate": 1}, "USD")


@pytest.mark.asyncio
@pytest.mark.parametrize("calculation, amounts, discount, total", [
    ("TaxExcluded", [30.0, 60.0], 0, 108.0),
    ("TaxInclusive", [30.0, 60.0], 0, 108.0),  # QuickBooks answers the lines net of tax
    ("TaxInclusive", [36.0, 72.0], 0, 108.0),  # the lines hold their tax
    ("TaxInclusive", [36.0, 72.0], 54.0, 54.0),  # 45 sold plus 9 tax, lines before the discount
    ("TaxExcluded", [30.0, 60.0], 45.0, 54.0),  # the same sale with its tax on top
])
async def test_quickbooks_invoice_creates_doc(use_test_session, calculation, amounts, discount, total):
    from celerp.services.line_taxes import discounted_line_amounts

    session = use_test_session
    cid = await _seed_company(session, "QbInv")
    tax = 18.0 if not discount else 9.0
    inv = {
        "Id": "77", "DocNumber": "INV-77", "Balance": 0,
        "TotalAmt": total, "CurrencyRef": {"value": "USD"}, "ExchangeRate": 35.5,
        "GlobalTaxCalculation": calculation, "TxnTaxDetail": {"TotalTax": tax},
        "Line": [
            {"DetailType": "SalesItemLineDetail", "Amount": amounts[0], "Description": "Service",
             "SalesItemLineDetail": {"Qty": 3, "UnitPrice": amounts[0] / 3}},
            {"DetailType": "SalesItemLineDetail", "Amount": amounts[1], "Description": "Goods",
             "SalesItemLineDetail": {"Qty": 1, "UnitPrice": amounts[1]}},
            {"DetailType": "SubTotalLineDetail", "Amount": sum(amounts)},  # must be skipped
            *([{"DetailType": "DiscountLineDetail", "Amount": discount}] if discount else []),
        ],
    }
    assert await u.upsert_invoice_from_quickbooks(str(cid), inv) == "created"
    st = await _state(session, cid, "quickbooks:invoice:77")
    assert st["status"] == "closed"           # Balance 0 -> closed
    assert _booked(st) == (total, tax, total - tax)
    assert [li["line_total"] for li in st["line_items"]] == [30.0, 60.0]  # subtotal row skipped
    assert [li["unit_price"] for li in st["line_items"]] == [10.0, 60.0]
    # The discount row is the document's own discount: 90 less 45 is the 45 sold, 15 and 30 by line.
    assert st["discount_amount"] == st["discount"] == (45.0 if discount else 0)
    sold = discounted_line_amounts(st["line_items"], st["discount_amount"], "USD")
    assert [float(amount) for amount in sold] == ([15.0, 30.0] if discount else [30.0, 60.0])
    assert st["line_items"][0]["quantity"] == 3.0
    assert st["quickbooks_invoice_id"] == "77"
    assert st["conversion_rate"] == 35.5


@pytest.mark.asyncio
@pytest.mark.parametrize("calculation, amount, discount, tax", [
    ("TaxExcluded", 90.0, 45.0, 0), ("TaxInclusive", 108.0, 54.0, 18.0),
])
async def test_a_discount_removed_in_quickbooks_is_removed_here(use_test_session, calculation, amount, discount, tax):
    from celerp_docs.doc_money import money_from_lines

    session = use_test_session
    cid = await _seed_company(session, "QbDiscountRemoved")

    def invoice(discount, tax):
        return {"Id": "78", "DocNumber": "INV-78", "Balance": amount - discount, "TotalAmt": amount - discount,
                "CurrencyRef": {"value": "USD"}, "GlobalTaxCalculation": calculation,
                "TxnTaxDetail": {"TotalTax": tax},
                "Line": [{"DetailType": "SalesItemLineDetail", "Amount": amount, "Description": "Goods",
                          "SalesItemLineDetail": {"Qty": 1, "UnitPrice": amount}},
                         *([{"DetailType": "DiscountLineDetail", "Amount": discount}] if discount else [])]}

    assert await u.upsert_invoice_from_quickbooks(str(cid), invoice(discount, tax / 2)) == "created"
    assert await u.upsert_invoice_from_quickbooks(str(cid), invoice(0, tax)) == "updated"
    st = await _state(session, cid, "quickbooks:invoice:78")
    assert (st["discount"], st["discount_amount"], st["total"], st["tax"]) == (0, 0, amount, tax)
    # Saving the lines again charges what QuickBooks charges for them.
    assert money_from_lines({**st, "tax": 0}, "USD")["total"] == 90.0


async def _customer_known_there(session, cid, service: str, external_id: str) -> str:
    """A customer the service's contact sync brought in, as a document here names it."""
    from celerp_contacts import services as contacts

    record = ({"Id": external_id, "DisplayName": "Acme"} if service == "quickbooks"
              else {"ContactID": external_id, "Name": "Acme"})
    await getattr(contacts, f"upsert_contact_from_{service}")(str(cid), record)
    return await session.scalar(text(
        "SELECT entity_id FROM projections WHERE company_id = :c AND entity_type = 'contact' "
        f"AND state->'attributes'->>'{service}_id' = :x"), {"c": cid, "x": external_id})


async def _held_back(session, name: str, **changes) -> str:
    """A company with INV-9 issued here to Acme, 100 and 20 of tax, which no sync sends."""
    cid = str(await _seed_company(session, name))
    await _native_invoice(session, cid, **changes)
    return cid


async def _native_invoice(session, cid: str, **changes) -> None:
    from celerp.events.engine import emit_event

    await emit_event(
        session, company_id=uuid.UUID(cid), entity_id="doc:native-9", entity_type="doc", event_type="doc.created",
        data={"doc_type": "invoice", "ref_id": "INV-9", "status": "open", "currency": "USD", "contact_name": "Acme",
              "subtotal": 100.0, "tax": 20.0, "total": 120.0, "amount_outstanding": 120.0,
              "line_items": [{"name": "Goods", "quantity": 1, "unit_price": 100.0, "line_total": 100.0}], **changes},
        actor_id=None, location_id=None, source="api", idempotency_key="native-9", metadata_={},
    )
    await session.commit()


def _entered_there(service: str, *, net=100.0, customer="Acme", currency="USD", **changes) -> dict:
    """INV-9 as a person enters it in the accounting system, with its tax of 20."""
    if service == "xero":
        return {"InvoiceID": "31", "InvoiceNumber": "INV-9", "Type": "ACCREC", "Status": "AUTHORISED",
                "Total": net + 20, "TotalTax": 20.0, "AmountDue": net + 20, "CurrencyCode": currency,
                "LineAmountTypes": "Exclusive", "Contact": {"ContactID": "c-1", "Name": customer},
                "LineItems": [{"Description": "Goods", "Quantity": 1, "UnitAmount": net, "LineAmount": net,
                               "TaxAmount": 20.0}], **changes}
    return {"Id": "31", "DocNumber": "INV-9", "Balance": net + 20, "TotalAmt": net + 20,
            "CurrencyRef": {"value": currency}, "GlobalTaxCalculation": "TaxExcluded",
            "TxnTaxDetail": {"TotalTax": 20.0}, "CustomerRef": {"value": "1", "name": customer},
            "Line": [{"DetailType": "SalesItemLineDetail", "Amount": net, "Description": "Goods",
                      "SalesItemLineDetail": {"Qty": 1, "UnitPrice": net}}], **changes}


async def _pull(monkeypatch, cid: str, service: str, invoice: dict, attention=None):
    """The service's own invoice sync, which reads ``invoice`` there."""
    from celerp.connectors.base import ConnectorContext

    if service == "xero":
        from celerp.connectors.xero import XeroConnector as Connector
        monkeypatch.setattr(Connector, "_paginate", AsyncMock(return_value=[invoice]))
    else:
        from celerp.connectors.quickbooks import QuickBooksConnector as Connector
        monkeypatch.setattr("celerp.connectors.quickbooks._query", AsyncMock(return_value=[invoice]))
    return await Connector().sync_orders(
        ConnectorContext(company_id=cid, access_token="t", store_handle="1"), attention=attention)


async def _invoices(session, cid: str) -> dict:
    return dict((await session.execute(text(
        "SELECT entity_id, state FROM projections WHERE company_id = :c AND entity_type = 'doc'"), {"c": cid})).all())


_BOTH = pytest.mark.parametrize("service", ["xero", "quickbooks"])


@pytest.mark.asyncio
@_BOTH
@pytest.mark.parametrize("changes", [{}, {"accounting_sync_excluded": True}], ids=["listed", "excluded"])
async def test_an_unsent_invoice_entered_by_hand_there_is_the_one_here(use_test_session, monkeypatch, service, changes):
    session = use_test_session
    cid = await _held_back(session, "HeldOnce", **changes)
    for _ in range(2):
        result = await _pull(monkeypatch, cid, service, _entered_there(service))
        assert (result.created, result.errors, result.attention) == (0, None, [])
    from celerp_docs.doc_service import list_unsynced_invoices
    assert await list_unsynced_invoices(cid, service) == []  # and the next sync out names it no more
    docs = await _invoices(session, cid)
    assert list(docs) == ["doc:native-9"]
    assert docs["doc:native-9"][f"{service}_invoice_id"] == "31"
    assert (docs["doc:native-9"]["total"], docs["doc:native-9"]["amount_outstanding"]) == (120.0, 120.0)


@pytest.mark.asyncio
@_BOTH
@pytest.mark.parametrize("other, theirs", [
    ({"net": 90.0}, "USD 110.00 (Acme)"), ({"customer": "Bolt"}, "USD 120.00 (Bolt)"),
    ({"currency": "EUR"}, "EUR 120.00 (Acme)"),
], ids=["total", "customer", "currency"])
async def test_an_invoice_that_only_shares_an_unsent_number_is_named_to_a_person(
        use_test_session, monkeypatch, service, other, theirs):
    session = use_test_session
    cid = await _held_back(session, "SameNumber")
    invoice = _entered_there(service, **other)
    result = await _pull(monkeypatch, cid, service, invoice)
    assert result.errors is None
    [entry] = result.attention
    assert entry["doc_id"] == "doc:native-9" and entry["signature"]
    assert theirs in str(entry["reason"]) and "USD 120.00 (Acme)" in str(entry["reason"]), entry
    # The same state again is the same entry, which a person can close.
    [again] = (await _pull(monkeypatch, cid, service, invoice, result.attention)).attention
    assert again["signature"] == entry["signature"]
    docs = await _invoices(session, cid)
    assert len(docs) == 2 and not docs["doc:native-9"].get(f"{service}_invoice_id")


@pytest.mark.asyncio
@_BOTH
async def test_an_invoice_with_the_same_total_and_another_tax_is_named_with_both_taxes(
        use_test_session, monkeypatch, service):
    session = use_test_session
    cid = await _held_back(session, "OtherTax")
    tax = {"TotalTax": 0.0} if service == "xero" else {"TxnTaxDetail": {"TotalTax": 0.0}}
    invoice = _entered_there(service, net=120.0, **tax)
    invoice.update({"Total": 120.0, "AmountDue": 120.0} if service == "xero" else {"TotalAmt": 120.0, "Balance": 120.0})
    if service == "xero":
        invoice["LineItems"][0]["TaxAmount"] = 0.0
    result = await _pull(monkeypatch, cid, service, invoice)
    assert result.errors is None
    [entry] = result.attention
    assert "USD 120.00 (Acme), of which USD 0.00 is tax" in str(entry["reason"]), entry
    assert "USD 120.00 (Acme), of which USD 20.00 is tax" in str(entry["reason"]), entry
    [again] = (await _pull(monkeypatch, cid, service, invoice, result.attention)).attention
    assert again["signature"] == entry["signature"]
    docs = await _invoices(session, cid)
    assert len(docs) == 2 and not docs["doc:native-9"].get(f"{service}_invoice_id")


@pytest.mark.asyncio
@_BOTH
async def test_the_second_copy_of_a_sale_stays_void_once_voided(use_test_session, monkeypatch, service):
    from celerp.events.engine import emit_event

    session = use_test_session
    cid = await _held_back(session, "VoidedCopy")
    first = await _pull(monkeypatch, cid, service, _entered_there(service, net=90.0))
    [copy] = [e for e in await _invoices(session, cid) if e != "doc:native-9"]
    await emit_event(
        session, company_id=uuid.UUID(cid), entity_id=copy, entity_type="doc", event_type="doc.voided", data={},
        actor_id=None, location_id=None, source="api", idempotency_key="void-copy", metadata_={})
    await session.commit()
    # Even once its total there is put right.
    result = await _pull(monkeypatch, cid, service, _entered_there(service), first.attention)
    assert (result.created, result.errors, result.attention) == (0, None, [])
    docs = await _invoices(session, cid)
    assert docs[copy]["status"] == "void" and docs["doc:native-9"]["status"] == "open"


@pytest.mark.asyncio
@_BOTH
async def test_an_invoice_voided_there_is_not_taken_for_the_unsent_one(use_test_session, monkeypatch, service):
    session = use_test_session
    cid = await _held_back(session, "VoidThere")
    voided = _entered_there(service, Status="VOIDED") if service == "xero" else _entered_there(
        service, TotalAmt=0, Balance=0, TxnTaxDetail={"TotalTax": 0}, Line=[])
    result = await _pull(monkeypatch, cid, service, voided)
    assert result.errors is None and "twice" not in str(result.attention)
    assert not (await _invoices(session, cid))["doc:native-9"].get(f"{service}_invoice_id")


@pytest.mark.asyncio
async def test_an_invoice_made_here_is_sent_to_the_customer_known_there(use_test_session):
    """Xero takes a customer by id or by name, QuickBooks only by id, so an invoice QuickBooks
    cannot place waits for a person, who enters it there and has the two linked."""
    from celerp.connectors.upsert import push_hold
    from celerp.connectors.xero import _invoice_request
    from celerp_docs.doc_service import invoice_for_push, list_unsynced_invoices

    session = use_test_session
    for service in ("quickbooks", "xero"):
        cid = str(await _seed_company(session, f"Known{service}"))
        contact_id = await _customer_known_there(session, uuid.UUID(cid), service, "42")
        await _native_invoice(session, cid, tax=0.0, total=100.0, contact_id=contact_id)
        [listed], one = await list_unsynced_invoices(cid, service), await invoice_for_push(cid, "doc:native-9", service)
        assert listed["customer_external_id"] == one["customer_external_id"] == "42"
        assert push_hold(listed, service) is None
    assert _invoice_request(one)["Invoices"][0]["Contact"] == {"ContactID": "42"}

    cid = str(await _seed_company(session, "Unknown"))
    await _native_invoice(session, cid, tax=0.0, total=100.0)
    [listed] = await list_unsynced_invoices(cid, "xero")
    assert push_hold(listed, "Xero") is None
    assert _invoice_request(listed)["Invoices"][0]["Contact"] == {"Name": "Acme"}
    [listed] = await list_unsynced_invoices(cid, "quickbooks")
    assert "customer is not linked" in push_hold(listed, "QuickBooks")
    assert "customer is not linked" in push_hold({**listed, "customer_name": ""}, "Xero")


@pytest.mark.asyncio
async def test_an_invoice_held_for_its_customer_is_linked_once_entered_there(use_test_session, monkeypatch):
    session = use_test_session
    cid = str(await _seed_company(session, "HeldForCustomer"))
    await _native_invoice(session, cid, tax=0.0, total=100.0)
    invoice = _entered_there("quickbooks", TotalAmt=100.0, Balance=100.0, TxnTaxDetail={"TotalTax": 0})
    result = await _pull(monkeypatch, cid, "quickbooks", invoice)
    assert (result.errors, result.attention) == (None, [])
    docs = await _invoices(session, cid)
    assert list(docs) == ["doc:native-9"] and docs["doc:native-9"]["quickbooks_invoice_id"] == "31"


def _voided_there(service: str) -> dict:
    """INV-9 as the service states it once voided: Xero by its status, QuickBooks by amounts and
    quantities of 0 and its note."""
    if service == "xero":
        return _entered_there(service, Status="VOIDED", AmountDue=0)
    return _entered_there(service, TotalAmt=0, Balance=0, TxnTaxDetail={"TotalTax": 0}, PrivateNote="Voided", Line=[
        {"DetailType": "SalesItemLineDetail", "Amount": 0, "Description": "Goods",
         "SalesItemLineDetail": {"Qty": 0}}])


@pytest.mark.asyncio
@_BOTH
@pytest.mark.parametrize("paid_here", [False, True], ids=["unpaid", "paid-here"])
async def test_an_invoice_voided_there_after_its_import_is_void_here_or_told(
        use_test_session, monkeypatch, service, paid_here):
    from celerp.events.engine import emit_event

    session = use_test_session
    cid = str(await _seed_company(session, "VoidLater"))
    await _pull(monkeypatch, cid, service, _entered_there(service))
    [doc_id] = await _invoices(session, cid)
    if paid_here:
        await emit_event(
            session, company_id=uuid.UUID(cid), entity_id=doc_id, entity_type="doc", event_type="doc.payment.received",
            data={"amount": 50.0, "payment_date": "2026-09-11"},
            actor_id=None, location_id=None, source="api", idempotency_key="paid-here", metadata_={})
        await session.commit()
    first = await _pull(monkeypatch, cid, service, _voided_there(service))
    again = await _pull(monkeypatch, cid, service, _voided_there(service), first.attention)
    assert (first.errors, again.errors) == (None, None)
    state = (await _invoices(session, cid))[doc_id]
    if paid_here:
        assert state["status"] == "partial" and state["amount_outstanding"] == 70.0
        [entry] = again.attention
        assert entry["doc_id"] == doc_id and entry["signature"] == first.attention[0]["signature"]
        assert "voided in" in str(entry["reason"]) and "payments" in str(entry["reason"])
    else:
        assert (state["status"], state["amount_outstanding"], state["total"]) == ("void", 0.0, 120.0)
        assert (first.updated, again.updated, again.attention) == (1, 0, [])


@pytest.mark.asyncio
@_BOTH
async def test_an_invoice_voided_there_before_it_was_read_brings_no_sale(use_test_session, monkeypatch, service):
    session = use_test_session
    cid = str(await _seed_company(session, "VoidFirst"))
    result = await _pull(monkeypatch, cid, service, _voided_there(service))
    assert (result.created, result.skipped, result.errors, result.attention) == (0, 1, None, [])
    assert await _invoices(session, cid) == {}


@pytest.mark.asyncio
async def test_a_quickbooks_invoice_given_away_is_not_taken_for_a_voided_one(use_test_session, monkeypatch):
    session = use_test_session
    cid = str(await _seed_company(session, "GivenAway"))
    await _pull(monkeypatch, cid, "quickbooks", _entered_there(
        "quickbooks", TotalAmt=0, Balance=0, TxnTaxDetail={"TotalTax": 0}, Line=[
            {"DetailType": "SalesItemLineDetail", "Amount": 0, "Description": "Sample",
             "SalesItemLineDetail": {"Qty": 2, "UnitPrice": 0}}]))
    [state] = (await _invoices(session, cid)).values()
    assert (state["status"], state["total"]) == ("closed", 0.0)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["DRAFT", "SUBMITTED"])
async def test_a_xero_draft_is_a_draft_here_until_it_is_approved_there(use_test_session, monkeypatch, status):
    session = use_test_session
    cid = str(await _seed_company(session, "XeroDraft"))
    result = await _pull(monkeypatch, cid, "xero", _entered_there("xero", Status=status))
    assert (result.created, result.errors, result.attention) == (1, None, [])
    [(doc_id, state)] = (await _invoices(session, cid)).items()
    assert (state["status"], state["total"]) == ("draft", 120.0)
    await _pull(monkeypatch, cid, "xero", _entered_there("xero"))
    assert (await _invoices(session, cid))[doc_id]["status"] == "open"


@pytest.mark.asyncio
async def test_a_xero_draft_deleted_there_is_void_here(use_test_session, monkeypatch):
    session = use_test_session
    cid = str(await _seed_company(session, "XeroDeleted"))
    await _pull(monkeypatch, cid, "xero", _entered_there("xero", Status="DRAFT"))
    await _pull(monkeypatch, cid, "xero", _entered_there("xero", Status="DELETED"))
    [state] = (await _invoices(session, cid)).values()
    assert (state["status"], state["amount_outstanding"]) == ("void", 0.0)


@pytest.mark.asyncio
async def test_an_unsent_invoice_still_a_draft_in_xero_is_linked_once_approved(use_test_session, monkeypatch):
    session = use_test_session
    cid = await _held_back(session, "DraftThere")
    draft = await _pull(monkeypatch, cid, "xero", _entered_there("xero", Status="DRAFT"))
    assert (draft.created, draft.skipped, draft.errors, draft.attention) == (0, 1, None, [])
    assert not (await _invoices(session, cid))["doc:native-9"].get("xero_invoice_id")
    await _pull(monkeypatch, cid, "xero", _entered_there("xero"))
    docs = await _invoices(session, cid)
    assert list(docs) == ["doc:native-9"] and docs["doc:native-9"]["xero_invoice_id"] == "31"


async def _pushed_by(what: str, cid: str, changed: bool) -> str:
    """One platform record of each kind, in its first state or after a change there."""
    from celerp_inventory.routes import ItemCreate

    if what in ("quickbooks", "xero"):
        paid = {"xero": {"Status": "PAID", "AmountDue": 0}, "quickbooks": {"Balance": 0}}[what]
        return await getattr(u, f"upsert_invoice_from_{what}")(cid, _entered_there(what, **(paid if changed else {})))
    if what == "shopify":
        return await u.upsert_order_from_shopify(cid, {
            "id": 31, "name": "#31", "financial_status": "paid" if changed else "pending", "currency": "USD",
            "line_items": [{"title": "T", "quantity": 1, "price": "3.00"}], "total_price": "3.00"})
    if what == "contact":
        return await u.upsert_contact_from_quickbooks(cid, {"Id": "31", "DisplayName": "Bolt" if changed else "Acme"})
    return await u.upsert_item(cid, ItemCreate(sku="S-31", name="Bolt" if changed else "Acme", sell_by="piece",
                                               quantity=2 if changed else 5, sale_price=1.0,
                                               idempotency_key="shopify:31"))


@pytest.mark.asyncio
@pytest.mark.parametrize("what, key, shown", [
    ("quickbooks", "quickbooks:invoice:31", {"status": "open", "amount_outstanding": 120.0}),
    ("xero", "xero:invoice:31", {"status": "open", "amount_outstanding": 120.0}),
    ("shopify", "shopify:order:31", {"status": "open", "amount_outstanding": 3.0}),
    ("contact", "quickbooks:customer:31", {"name": "Acme"}),
    ("item", "shopify:31", {"name": "Acme", "quantity": 5}),
])
async def test_a_change_taken_back_on_the_platform_is_taken_back_here(use_test_session, what, key, shown):
    """A payment reversed there leaves the invoice owed here again; each state is written once."""
    session = use_test_session
    cid = await _seed_company(session, f"BackAgain{what}")
    outcomes = []
    for changed in (False, True, True, False, False, True, False):
        outcomes.append(await _pushed_by(what, str(cid), changed))
        state = await _state(session, cid, key)
        assert ({k: state.get(k) for k in shown} == shown) is not changed
    assert outcomes == ["created", "updated", "noop", "updated", "noop", "updated", "updated"]


@pytest.mark.asyncio
async def test_duplicate_docnumber_does_not_collapse(use_test_session):
    """Two DIFFERENT invoices that share a DocNumber (QB allows it) must stay two
    distinct docs. Keyed on the human DocNumber they collapsed into one; keyed on the
    platform Id (via the idempotency key) they don't."""
    session = use_test_session
    cid = await _seed_company(session, "DupDoc")
    inv1 = {"Id": "101", "DocNumber": "1001", "Balance": 0, "TotalAmt": 10.0,
            "Line": [{"DetailType": "SalesItemLineDetail", "Amount": 10.0, "Description": "A",
                      "SalesItemLineDetail": {"Qty": 1, "UnitPrice": 10.0}}]}
    inv2 = {"Id": "102", "DocNumber": "1001", "Balance": 20.0, "TotalAmt": 20.0,
            "Line": [{"DetailType": "SalesItemLineDetail", "Amount": 20.0, "Description": "B",
                      "SalesItemLineDetail": {"Qty": 2, "UnitPrice": 10.0}}]}
    assert await u.upsert_invoice_from_quickbooks(str(cid), inv1) == "created"
    assert await u.upsert_invoice_from_quickbooks(str(cid), inv2) == "created"

    st1 = await _state(session, cid, "quickbooks:invoice:101")
    st2 = await _state(session, cid, "quickbooks:invoice:102")
    assert st1["total"] == 10.0 and st1["line_items"][0]["name"] == "A"   # not overwritten
    assert st2["total"] == 20.0 and st2["line_items"][0]["name"] == "B"


@pytest.mark.asyncio
async def test_reimport_with_changed_data_updates_the_doc(use_test_session):
    """Update propagation (blocker D): an unchanged re-import is a no-op; a changed one
    updates the same doc rather than creating a duplicate or silently skipping."""
    session = use_test_session
    cid = await _seed_company(session, "UpdProp")
    inv = {"Id": "300", "DocNumber": "INV-300", "Balance": 10.0, "TotalAmt": 10.0,
           "Line": [{"DetailType": "SalesItemLineDetail", "Amount": 10.0, "Description": "X",
                     "SalesItemLineDetail": {"Qty": 1, "UnitPrice": 10.0}}]}
    assert await u.upsert_invoice_from_quickbooks(str(cid), inv) == "created"    # created
    assert await u.upsert_invoice_from_quickbooks(str(cid), inv) == "noop"   # unchanged → no-op

    inv["TotalAmt"], inv["Balance"] = 25.0, 0
    assert await u.upsert_invoice_from_quickbooks(str(cid), inv) == "updated"  # changed → updated

    st = await _state(session, cid, "quickbooks:invoice:300")
    assert st["total"] == 25.0          # new value propagated
    assert st["status"] == "closed"     # Balance 0 → closed
    assert await _ledger_rows(session, cid, "quickbooks:invoice:300") == 2  # create + one update


@pytest.mark.asyncio
@pytest.mark.parametrize("service", ["xero", "quickbooks"])
@pytest.mark.parametrize("currency, total, tax, net, unit_price", [
    ("JPY", 1000.0, 91.0, 909.0, 129.8571),
    ("USD", 100.0, 16.67, 83.33, 11.904286),
    ("KWD", 10.0, 1.667, 8.333, 1.1904286),
])
async def test_tax_inclusive_invoice_whose_net_does_not_divide_evenly(
        use_test_session, service, currency, total, tax, net, unit_price):
    """Seven units at a price holding its tax: the unit price without it is rounded, the line's total is exact."""
    session = use_test_session
    cid = await _seed_company(session, "Uneven")
    inv = {
        "xero": {
            "InvoiceID": "i7", "InvoiceNumber": "X-7", "Status": "AUTHORISED", "Total": total, "TotalTax": tax,
            "AmountDue": total, "CurrencyCode": currency, "LineAmountTypes": "Inclusive",
            "LineItems": [{"Description": "Goods", "Quantity": 7, "UnitAmount": round(total / 7, 4),
                           "LineAmount": total, "TaxAmount": tax}]},
        "quickbooks": {
            "Id": "i7", "DocNumber": "Q-7", "Balance": total, "TotalAmt": total, "CurrencyRef": {"value": currency},
            "GlobalTaxCalculation": "TaxInclusive", "TxnTaxDetail": {"TotalTax": tax},
            "Line": [{"DetailType": "SalesItemLineDetail", "Amount": total, "Description": "Goods",
                      "SalesItemLineDetail": {"Qty": 7, "UnitPrice": total / 7}}]},
    }[service]
    upsert = getattr(u, f"upsert_invoice_from_{service}")
    assert await upsert(str(cid), inv) == "created"
    st = await _state(session, cid, f"{service}:invoice:i7")
    assert (st["total"], st["tax"]) == (total, tax)
    assert [(li["quantity"], li["unit_price"], li["line_total"]) for li in st["line_items"]] == [(7, unit_price, net)]
    assert await upsert(str(cid), inv) == "noop"
    assert await _state(session, cid, f"{service}:invoice:i7") == st


@pytest.mark.asyncio
async def test_line_totals_are_decimal_quantized(use_test_session):
    """P11: money amounts go through Decimal quantization — no 0.30000000000000004."""
    session = use_test_session
    cid = await _seed_company(session, "Money")
    inv = {"Id": "400", "DocNumber": "M-400", "Balance": 0, "TotalAmt": 0.30,
           "Line": [{"DetailType": "SalesItemLineDetail", "Description": "x",
                     "SalesItemLineDetail": {"Qty": 3, "UnitPrice": 0.1}}]}  # Amount absent → computed
    await u.upsert_invoice_from_quickbooks(str(cid), inv)
    st = await _state(session, cid, "quickbooks:invoice:400")
    assert st["line_items"][0]["line_total"] == 0.30   # raw float would be 0.30000000000000004
    assert st["total"] == 0.30


@pytest.mark.asyncio
@pytest.mark.parametrize("types, taxed, zero_rated", [
    ("Exclusive", (100.0, 20.0), (50.0, 0.0)),
    ("Inclusive", (120.0, 20.0), (50.0, 0.0)),
])
async def test_xero_invoice_creates_doc(use_test_session, types, taxed, zero_rated):
    session = use_test_session
    cid = await _seed_company(session, "XeroInv")
    inv = {
        "InvoiceID": "abc-123", "InvoiceNumber": "X-1", "Status": "AUTHORISED",
        "Total": 170.0, "TotalTax": 20.0, "AmountDue": 170.0, "CurrencyCode": "USD", "CurrencyRate": 0.025,
        "LineAmountTypes": types,
        "LineItems": [{"Description": "Item", "Quantity": 2, "UnitAmount": gross / 2, "LineAmount": gross,
                       "TaxAmount": tax} for gross, tax in (taxed, zero_rated)],
    }
    assert await u.upsert_invoice_from_xero(str(cid), inv) == "created"
    st = await _state(session, cid, "xero:invoice:abc-123")
    assert st["status"] == "open"             # AUTHORISED (not PAID) -> open
    assert st["amount_outstanding"] == 170.0
    assert _booked(st) == (170.0, 20.0, 150.0)
    assert [(li["unit_price"], li["line_total"]) for li in st["line_items"]] == [(50.0, 100.0), (25.0, 50.0)]
    assert st["xero_invoice_id"] == "abc-123"
    assert st["conversion_rate"] == 40.0


@pytest.mark.asyncio
async def test_shopify_order_still_works_after_import_fix(use_test_session):
    """Regression: the shim now points at celerp_docs.doc_service, not the
    non-existent celerp.services.docs."""
    session = use_test_session
    cid = await _seed_company(session, "ShopOrd")
    order = {"id": 9001, "name": "#1001", "financial_status": "paid",
             "line_items": [{"title": "T", "quantity": 1, "price": "3.00"}], "total_price": "3.00"}
    assert await u.upsert_order_from_shopify(str(cid), order) == "created"
    assert await _ledger_rows(session, cid, "shopify:order:9001") == 1


SHOP_ORDER = {"id": 9002, "name": "#1002", "currency": "USD", "total_price": "100.00",
              "current_total_price": "100.00", "total_refunded": "0.00",
              "line_items": [{"title": "T", "quantity": 1, "price": "100.00"}]}


@pytest.mark.asyncio
@pytest.mark.parametrize("status,received,owing,refunds,expect", [
    ("pending", "0.00", "100.00", [], ("open", 100.0)),
    ("partially_paid", "60.00", "40.00", [], ("open", 40.0)),
    ("paid", "100.00", "0.00", [], ("closed", 0.0)),
    ("refunded", "100.00", "0.00", [{"id": 1}], ("open", 0.0)),
])
async def test_an_ordinary_shop_invoice_owes_what_the_shop_says_is_owing(
        use_test_session, status, received, owing, refunds, expect):
    """Without a tax authority obligation a Shopify order is a snapshot that books nothing: its
    balance is the amount the store states is still owing (a part payment owes the rest, a
    refunded order owes nothing), never its total because the status is not paid, and no payment
    or journal is invented from it, also when the order comes again."""
    session = use_test_session
    cid = await _seed_company(session, f"ShopOwes{status}")
    order = SHOP_ORDER | {"financial_status": status, "total_received": received,
                          "total_outstanding": owing, "refunds": refunds}
    assert await u.upsert_order_from_shopify(str(cid), order) == "created"
    st = await _state(session, cid, "shopify:order:9002")
    assert (st["status"], float(st["amount_outstanding"])) == expect, st
    assert await u.upsert_order_from_shopify(str(cid), order) == "noop"
    assert await _ledger_rows(session, cid, "shopify:order:9002") == 1
    booked = (await session.execute(text(
        "SELECT count(*) FROM projections WHERE company_id = :c AND entity_type = 'journal_entry'"
        " AND entity_id LIKE 'je:auto:doc:shopify:order:9002:%'"), {"c": cid})).scalar_one()
    assert booked == 0


SHOP_PARTS = {
    "discount, shipping and tax": (
        {"total_price": "100.00", "total_tax": "5.00",
         "line_items": [{"title": "Mug", "quantity": 2, "price": "50.00", "discount_allocations": [{"amount": "10.00"}]}],
         "shipping_lines": [{"title": "Post", "discounted_price": "5.00"}]},
        [("Mug", 2.0, 45.0, 90.0)], (90.0, 5.0, 5.0, 100.0)),
    "taxes included": (
        {"total_price": "115.50", "total_tax": "10.50", "taxes_included": True,
         "line_items": [{"title": "Mug", "quantity": 2, "price": "55.00", "tax_lines": [{"price": "10.00"}]}],
         "shipping_lines": [{"title": "Post", "discounted_price": "5.50", "tax_lines": [{"price": "0.50"}]}]},
        [("Mug", 2.0, 50.0, 100.0)], (100.0, 5.0, 10.5, 115.5)),
    "duties and fees": (
        {"total_price": "100.00", "total_duties": "12.00", "total_additional_fees": "8.00",
         "line_items": [{"title": "Mug", "quantity": 1, "price": "80.00"}]},
        [("Mug", 1.0, 80.0, 80.0), ("Duties", 1.0, 12.0, 12.0), ("Additional fees", 1.0, 8.0, 8.0)],
        (100.0, 0.0, 0.0, 100.0)),
    "not itemized": (
        {"total_price": "103.00", "line_items": [{"title": "Mug", "quantity": 1, "price": "100.00"}]},
        [("Mug", 1.0, 100.0, 100.0), ("Difference not itemized by Shopify", 1.0, 3.0, 3.0)],
        (103.0, 0.0, 0.0, 103.0)),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", sorted(SHOP_PARTS))
async def test_an_ordinary_shop_invoice_adds_up_to_the_order_total(use_test_session, kind):
    """A Shopify order's invoice states what the order charged, part by part: each line after
    every discount the shop gave on it, net of tax when the shop's prices include it, the shipping
    after its discount, the tax, duties and other fees, so its lines, shipping and tax add up to
    the order total. A part the store does not itemize is carried as one line saying so, never
    dropped and never folded into a line the shop stated. Reading the order again changes nothing."""
    session = use_test_session
    cid = await _seed_company(session, f"ShopParts{kind}")
    fields, lines, (subtotal, shipping, tax, total) = SHOP_PARTS[kind]
    order = {"id": 9003, "name": "#1003", "currency": "USD", "financial_status": "pending"} | fields
    assert await u.upsert_order_from_shopify(str(cid), order) == "created"
    st = await _state(session, cid, "shopify:order:9003")
    assert [(li["name"], li["quantity"], li["unit_price"], li["line_total"]) for li in st["line_items"]] == lines, st
    assert (st["subtotal"], st["shipping"], st["tax"], st["total"]) == (subtotal, shipping, tax, total), st
    assert round(sum(li["line_total"] for li in st["line_items"]) + st["shipping"] + st["tax"], 2) == st["total"]
    assert await u.upsert_order_from_shopify(str(cid), order) == "noop"


# ── Contacts ──────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_contacts_create_for_all_platforms(use_test_session):
    session = use_test_session
    cid = await _seed_company(session, "Contacts")

    assert await woo_contact(str(cid), {
        "id": 1, "first_name": "Ada", "last_name": "Lovelace", "email": "ada@x.test",
        "billing": {"phone": "+44 20 7946 0001", "city": "London", "country": "GB"}}) == "created"
    assert await u.upsert_contact_from_quickbooks(str(cid), {
        "Id": "2", "DisplayName": "Bob Co", "PrimaryEmailAddr": {"Address": "bob@x.test"},
        "PrimaryPhone": {"FreeFormNumber": "+1 212 555 0100"}, "BillAddr": {"City": "NYC", "Country": "US"}}) == "created"
    assert await u.upsert_contact_from_xero(str(cid), {
        "ContactID": "x-3", "Name": "Carol", "EmailAddress": "carol@x.test",
        "Phones": [{"PhoneType": "DEFAULT", "PhoneNumber": "+61 2 9374 4000"}],
        "Addresses": [{"City": "Sydney", "Country": "AU"}]}) == "created"
    assert await u.upsert_contact_from_shopify(str(cid), {
        "id": 4, "first_name": "Dan", "email": "dan@x.test", "addresses": [{"city": "LA"}]},
        store="test-store.myshopify.com") == "created"

    for key in ("woocommerce:customer:1", "quickbooks:customer:2", "xero:contact:x-3", "shopify:customer:4"):
        assert await _ledger_rows(session, cid, key) == 1

    st = await _state(session, cid, "xero:contact:x-3")
    assert st["name"] == "Carol"
    assert st["phone"] == "+61 2 9374 4000"
    assert st["attributes"]["country"] == "AU"


@pytest.mark.asyncio
async def test_contact_dedup_is_per_company(use_test_session):
    """Two companies importing the same WooCommerce customer id both succeed."""
    session = use_test_session
    a, b = await _seed_companies(session, "CoA", "CoB")
    cust = {"id": 99, "first_name": "Same", "email": "same@x.test", "billing": {}}
    assert await woo_contact(str(a), cust) == "created"
    assert await woo_contact(str(b), cust) == "created"   # NOT blocked by A
    assert await woo_contact(str(a), cust) == "noop"  # A's own dedup
    assert await _ledger_rows(session, a, "woocommerce:customer:99") == 1
    assert await _ledger_rows(session, b, "woocommerce:customer:99") == 1


# ── Outbound list helpers ─────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_watermark_only_advances_on_full_success(session, monkeypatch):
    """A partial run must NOT advance the incremental cursor (its errored records
    would be skipped forever); only a fully successful run does."""
    from datetime import datetime, timezone

    from celerp.connectors import sync_runner
    from celerp.models.sync_run import SyncRun

    monkeypatch.setattr("celerp.db.get_session_ctx", await own_sessions_on(session))

    co = "wm-co-1"
    t_partial = datetime(2026, 6, 2, tzinfo=timezone.utc)
    session.add(SyncRun(company_id=co, connector="shopify", entity="orders", direction="inbound", started_at=t_partial, finished_at=t_partial, status="partial"))
    await session.flush()
    # partial alone -> no watermark (next run does a full pull and retries failures)
    assert await sync_runner._last_success_watermark(co, "shopify", "orders") is None

    t_ok = datetime(2026, 6, 1, tzinfo=timezone.utc)
    session.add(SyncRun(company_id=co, connector="shopify", entity="orders", direction="inbound", started_at=t_ok, finished_at=t_ok, status="success"))
    await session.flush()
    # now the cursor is the successful run's start, not the later partial's
    assert await sync_runner._last_success_watermark(co, "shopify", "orders") == t_ok


    t_reset = datetime(2026, 6, 3, tzinfo=timezone.utc)
    session.add(SyncRun(
        company_id=co, connector="shopify",
        entity=sync_runner.CONNECTOR_RESET_ENTITY,
        direction="inbound", started_at=t_reset, finished_at=t_reset,
        status="reset",
    ))
    await session.flush()
    assert await sync_runner._last_success_watermark(co, "shopify", "orders") is None

    t_new = datetime(2026, 6, 4, tzinfo=timezone.utc)
    session.add(SyncRun(
        company_id=co, connector="shopify", entity="orders", direction="inbound",
        started_at=t_new, finished_at=t_new, status="success",
    ))
    await session.flush()
    assert await sync_runner._last_success_watermark(co, "shopify", "orders") == t_new


@pytest.mark.asyncio
async def test_woocommerce_pull_product_files(use_test_session, monkeypatch):
    """A store product's files (each image and certificate) are pulled onto the resolved item."""
    import json
    from unittest.mock import AsyncMock

    from celerp.connectors.base import ConnectorContext
    from celerp.connectors.images import pull_store_files
    from celerp.connectors.woocommerce import WooCommerceConnector
    from celerp_inventory.routes import ItemCreate

    session = use_test_session
    cid = await _seed_company(session, "WooFiles")
    await u.upsert_item(str(cid), ItemCreate(
        sku="WID-1", name="Widget", sell_by="piece", sale_price=1.0, idempotency_key="woocommerce:900"))
    from sqlalchemy import select
    from celerp.models.projections import Projection
    entity_id = (await session.execute(select(Projection.entity_id).where(
        Projection.company_id == cid, Projection.entity_type == "item"))).scalar_one()

    monkeypatch.setattr("celerp.db.get_session_ctx", await own_sessions_on(session))
    emit = AsyncMock(return_value="attached")
    monkeypatch.setattr("celerp.connectors.images.download_and_emit_file", emit)

    product = {
        "images": [{"src": "https://i.test/h.jpg", "name": "h.jpg"}],
        "meta_data": [{"key": "certificates",
                       "value": json.dumps([{"url": "https://c.test/c.pdf", "name": "c.pdf"}])}],
    }
    ctx = ConnectorContext(company_id=str(cid), access_token="k:s", store_handle="https://shop.test")
    woo, files = WooCommerceConnector(), WooCommerceConnector._product_files(product)

    async def pull(entity_id):
        pending: dict = {}
        await pull_store_files(ctx, woo, key="900", label="Widget", entity_id=entity_id, files=files,
                               pending=pending, processed=set(), operation=None)
        return pending

    assert await pull(entity_id) == {}
    assert emit.await_count == 2  # the hero image + the certificate

    emit.reset_mock()
    assert await pull("WID-1") == {}
    assert emit.await_count == 0  # a SKU is not an item id


@pytest.mark.asyncio
async def test_connector_item_upsert_rejects_comma_sku(use_test_session):
    """A connector pushing a comma-bearing SKU is rejected at the event/schema boundary, not just at
    the interactive route: the invariant lives on the item event itself, so every emitter (import,
    connector, direct) is covered. A comma is Celerp's OR operator; a SKU with one is unscannable."""
    from celerp_inventory.routes import ItemCreate

    session = use_test_session
    cid = await _seed_company(session, "CommaConn")
    with pytest.raises(ValueError, match="comma"):
        await u.upsert_item(str(cid), ItemCreate(
            sku="BAD,SKU", name="Bad", sell_by="piece", sale_price=1.0,
            idempotency_key="woocommerce:comma-1"))


@pytest.mark.asyncio
async def test_reimport_updates_legacy_uuid_projection_not_duplicate(use_test_session):
    """Finding: a record imported under the pre-deterministic-id scheme (random-uuid
    entity_id, but idempotency_key present in state — as the backfill migration stamps it)
    must UPDATE in place on re-import, not spawn a duplicate under the new deterministic
    entity_id."""
    from celerp.events.engine import emit_event

    session = use_test_session
    cid = await _seed_company(session, "Legacy")
    # A legacy import: a doc projection under a random entity_id whose state carries the
    # stable idempotency_key (what the e4f5a6b7c8d9 backfill stamps onto old rows).
    await emit_event(
        session, company_id=cid, entity_id="doc:legacy-uuid-xyz", entity_type="doc",
        event_type="doc.created",
        data={"doc_type": "invoice", "ref_id": "#1001", "status": "open", "total": 10.0,
              "shopify_order_id": "555", "idempotency_key": "shopify:order:555"},
        actor_id=None, location_id=None, source="connector",
        idempotency_key="shopify:order:555", metadata_={},
    )
    await session.commit()  # the legacy row was saved before the re-import after upgrade
    # A changed re-import of the same Shopify order after upgrade.
    order = {"id": 555, "name": "#1001", "financial_status": "paid",
             "line_items": [{"title": "X", "quantity": 1, "price": "20.00"}], "total_price": "20.00"}
    assert await u.upsert_order_from_shopify(str(cid), order) == "updated"  # not "created"

    n = await session.scalar(text(
        "SELECT count(*) FROM projections WHERE company_id = :c AND entity_type='doc' "
        "AND state->>'idempotency_key' = 'shopify:order:555'"), {"c": cid})
    assert n == 1  # exactly one doc — no duplicate
    eid = await session.scalar(text(
        "SELECT entity_id FROM projections WHERE company_id = :c AND entity_type='doc' "
        "AND state->>'idempotency_key' = 'shopify:order:555'"), {"c": cid})
    assert eid == "doc:legacy-uuid-xyz"  # updated in place under the legacy id


@pytest.mark.asyncio
async def test_invoice_push_writeback_prevents_duplicate(use_test_session, monkeypatch):
    """Outbound invoice push stamps the returned external id (doc.pushed), so the doc
    drops off list_unsynced_invoices and is never created on the platform twice — the
    fix for the create-without-write-back duplication."""
    from unittest.mock import AsyncMock, MagicMock

    from celerp.connectors.base import ConnectorContext
    from celerp.connectors.quickbooks import QuickBooksConnector
    from celerp.events.engine import emit_event
    from celerp_docs.doc_service import list_unsynced_invoices

    session = use_test_session
    cid = await _seed_company(session, "QbPush")
    # A native Celerp invoice (no quickbooks_invoice_id marker) — an outbound candidate.
    await emit_event(
        session, company_id=cid, entity_id="doc:native-1", entity_type="doc",
        event_type="doc.created",
        data={"doc_type": "invoice", "ref_id": "INV-100", "status": "open", "total": 45.0,
              "contact_id": await _customer_known_there(session, cid, "quickbooks", "42"),
              "line_items": [{"description": "X", "quantity": 4, "unit_price": 12.5, "discount_pct": 10,
                              "line_total": 45.0}]},
        actor_id=None, location_id=None, source="api", idempotency_key="native-1", metadata_={},
    )
    await session.commit()  # the invoice was saved by its own request before the push

    before = await list_unsynced_invoices(str(cid), "quickbooks")
    assert any(i["ref_id"] == "INV-100" for i in before)  # a push candidate before the push

    # Mock the QuickBooks POST to return a created invoice Id.
    resp = MagicMock()
    resp.raise_for_status = MagicMock()
    resp.json = MagicMock(return_value={"Invoice": {"Id": "QB-555"}})
    client = MagicMock()
    client.post = AsyncMock(return_value=resp)

    async def query(_url, *, params, **_kwargs):
        # QuickBooks answers with the records asked for, and with neither a list nor a count for none.
        items = {"Item": [{"Id": "7"}]} if " FROM Item " in params["query"] else {}
        return MagicMock(json=MagicMock(return_value={"QueryResponse": items}))

    client.get = query
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    monkeypatch.setattr("celerp.connectors.quickbooks.RateLimitedClient", lambda *a, **k: client)

    ctx = ConnectorContext(company_id=str(cid), access_token="t", store_handle="123456789")
    connector = QuickBooksConnector()
    first = await connector.sync_invoices_out(ctx)
    assert first.created == 1 and not first.errors
    assert client.post.await_args.kwargs["json"]["CustomerRef"] == {"value": "42"}
    # QuickBooks holds no line discount and refuses an Amount other than Qty x UnitPrice.
    [line] = client.post.await_args.kwargs["json"]["Line"]
    assert (line["Amount"], line["SalesItemLineDetail"]) == (
        45.0, {"ItemRef": {"value": "7"}, "Qty": 4.0, "UnitPrice": 11.25})

    # After push: stamped, and no longer a candidate.
    after = await list_unsynced_invoices(str(cid), "quickbooks")
    assert not any(i["ref_id"] == "INV-100" for i in after)
    st = await session.scalar(text(
        "SELECT state FROM projections WHERE company_id = :c AND entity_id = 'doc:native-1'"), {"c": cid})
    assert st["quickbooks_invoice_id"] == "QB-555"

    # The regression that matters: a SECOND run must NOT create the invoice again.
    # Without the doc.pushed write-back this POSTs twice → a duplicate invoice in QB.
    second = await connector.sync_invoices_out(ctx)
    assert second.created == 0                    # nothing left to push
    assert client.post.await_count == 1           # exactly one create on the platform, ever


@pytest.mark.asyncio
async def test_woocommerce_processing_order_reserves_across_lots(use_test_session):
    from datetime import datetime, timezone

    from celerp.models.projections import Projection

    session = use_test_session
    cid = await _seed_company(session, "WooLots")
    now = datetime.now(timezone.utc)
    from celerp_inventory.services import upsert_external_product

    outcome, root_id = await upsert_external_product(
        str(cid),
        platform="woocommerce",
        product_id="501",
        variation_id=None,
        sku="LOT-SKU",
        name="Lot Product",
        seed_quantity=False,
        link_fields={"manage_stock": True},
    )
    assert outcome == "created"
    for suffix, qty in (("a", 2), ("b", 3)):
        session.add(Projection(
            company_id=cid, entity_id=f"item:lot-{suffix}", entity_type="item",
            version=1, created_at=now, updated_at=now,
            state={
                "sku": "LOT-SKU", "name": "Lot Product", "quantity": qty,
                "status": "available", "sell_by": "piece", "lot": True,
                "parent_item_id": root_id, "allow_splitting": True,
            },
        ))
    await session.commit()

    order = {
        "id": 991,
        "number": "991",
        "status": "processing",
        "currency": "USD",
        "total": "40.00",
        "total_tax": "0",
        "line_items": [{
            "product_id": 501,
            "variation_id": 0,
            "sku": "LOT-SKU",
            "name": "Lot Product",
            "quantity": 4,
            "total": "40.00",
            "total_tax": "0",
        }],
        "shipping_lines": [],
        "fee_lines": [],
    }

    assert await u.upsert_order_from_woocommerce(str(cid), order) == "created"
    rows = (await session.execute(
        select(Projection).where(
            Projection.company_id == cid,
            Projection.entity_type == "item",
        )
    )).scalars().all()
    reserved = [
        row for row in rows
        if (row.state or {}).get("status") == "reserved"
        and (row.state or {}).get("status_doc_id") == "doc:woocommerce:order:991"
    ]
    assert sum(float((row.state or {}).get("quantity") or 0) for row in reserved) == 4
    assert len(reserved) == 2


@pytest.mark.asyncio
async def test_woocommerce_line_over_lots_is_shared_by_the_one_allocation(use_test_session):
    """A line drawn from several lots shares its total by the books' one allocation: 1.00 over
    three single pieces is 0.34 / 0.33 / 0.33, never a unit price rounded per lot with the
    remainder on the last."""
    from datetime import datetime, timezone

    from celerp.models.projections import Projection
    from celerp.services.money import allocate_pro_rata, to_decimal
    from celerp_inventory.services import upsert_external_product

    session = use_test_session
    cid = await _seed_company(session, "WooLotShares")
    now = datetime.now(timezone.utc)
    _, root_id = await upsert_external_product(
        str(cid), platform="woocommerce", product_id="511", variation_id=None, sku="SHARE-SKU",
        name="Share Product", seed_quantity=False, link_fields={"manage_stock": True},
    )
    for suffix in "abc":
        session.add(Projection(
            company_id=cid, entity_id=f"item:share-{suffix}", entity_type="item",
            version=1, created_at=now, updated_at=now,
            state={
                "sku": "SHARE-SKU", "name": "Share Product", "quantity": 1,
                "status": "available", "sell_by": "piece", "lot": True,
                "parent_item_id": root_id, "allow_splitting": True,
            },
        ))
    await session.commit()
    order = {
        "id": 992, "number": "992", "status": "processing", "currency": "USD",
        "total": "1.00", "total_tax": "0",
        "line_items": [{
            "product_id": 511, "variation_id": 0, "sku": "SHARE-SKU", "name": "Share Product",
            "quantity": 3, "total": "1.00", "total_tax": "0",
        }],
        "shipping_lines": [], "fee_lines": [],
    }

    assert await u.upsert_order_from_woocommerce(str(cid), order) == "created"
    doc = (await session.execute(select(Projection).where(
        Projection.company_id == cid, Projection.entity_id == "doc:woocommerce:order:992",
    ))).scalar_one()
    lines = doc.state["line_items"]
    assert [line["quantity"] for line in lines] == [1, 1, 1]
    assert [to_decimal(line["line_total"]) for line in lines] == allocate_pro_rata("1.00", [1, 1, 1], "USD")


@pytest.mark.asyncio
async def test_woocommerce_same_sku_keeps_the_live_external_link(use_test_session):
    cid = await _seed_company(use_test_session, "WooIdentity")
    from celerp_inventory.services import upsert_external_product
    await upsert_external_product(
        str(cid), platform="woocommerce", product_id="701", variation_id=None,
        sku="IDENTITY-SKU", name="Identity Product", link_fields={"manage_stock": True},
    )
    with pytest.raises(ValueError, match="already linked to a different"):
        await upsert_external_product(
            str(cid), platform="woocommerce", product_id="702", variation_id=None,
            sku="IDENTITY-SKU", name="Other Remote Product", link_fields={"manage_stock": True},
        )


@pytest.mark.asyncio
async def test_disabled_remote_relink_repairs_identity_without_overwriting_product(
    use_test_session,
):
    from celerp.models.projections import Projection
    from celerp.connectors.product_links import external_link_for_state
    from celerp_inventory.services import set_external_link_state, upsert_external_product

    session = use_test_session
    cid = await _seed_company(session, "WooDisabledRelink")
    _, entity_id = await upsert_external_product(
        str(cid),
        platform="woocommerce",
        product_id="701",
        variation_id=None,
        sku="KEEP-SKU",
        name="Local Name",
        description="Local Description",
        sale_price=10.0,
        link_fields={"manage_stock": True},
    )
    await set_external_link_state(
        session,
        cid,
        entity_id,
        "woocommerce",
        sync_enabled=False,
        remote_deleted=True,
    )
    await session.commit()

    outcome, relinked_id = await upsert_external_product(
        str(cid),
        platform="woocommerce",
        product_id="702",
        variation_id=None,
        sku="KEEP-SKU",
        name="Remote Name",
        description="Remote Description",
        sale_price=99.0,
        link_fields={"manage_stock": False},
    )

    assert outcome == "disabled"
    assert relinked_id == entity_id
    row = await session.get(
        Projection,
        {"company_id": cid, "entity_id": entity_id},
        populate_existing=True,
    )
    state = row.state or {}
    assert state["name"] == "Local Name"
    assert state["description"] == "Local Description"
    assert state["sale_price"] == 10.0
    link = external_link_for_state(state, "woocommerce")
    assert link["product_id"] == "702"
    assert link["sync_enabled"] is False
    assert link["remote_deleted"] is False
    assert link["manage_stock"] is False


@pytest.mark.asyncio
async def test_historical_barcoded_parcel_is_not_a_catalog_anchor(use_test_session):
    from datetime import datetime, timezone
    from celerp.models.projections import Projection
    from celerp_inventory.services import resolve_catalog_anchor_for_item, upsert_external_product
    session = use_test_session
    cid = await _seed_company(session, "WooAnchor")
    _, root_id = await upsert_external_product(
        str(cid), platform="woocommerce", product_id="711", variation_id=None,
        sku="ANCHOR-SKU", name="Anchor Product", link_fields={"manage_stock": True},
    )
    now = datetime.now(timezone.utc)
    parcel_id = "item:historical-receipt"
    session.add(Projection(
        company_id=cid, entity_id=parcel_id, entity_type="item", version=1,
        created_at=now, updated_at=now,
        state={"sku": "ANCHOR-SKU", "name": "Received Parcel", "quantity": 1,
               "status": "available", "sell_by": "piece", "barcode": "900001"},
    ))
    await session.commit()
    anchor = await resolve_catalog_anchor_for_item(session, cid, parcel_id)
    assert anchor.entity_id == root_id


@pytest.mark.parametrize("release_status", ["pending", "cancelled", "failed"])
@pytest.mark.asyncio
async def test_woocommerce_on_hold_reservation_releases_on_woo_restore_status(
    use_test_session, release_status
):
    from datetime import datetime, timezone
    from celerp.models.projections import Projection
    from celerp_inventory.services import upsert_external_product
    session = use_test_session
    cid = await _seed_company(session, f"WooHold-{release_status}")
    _, root_id = await upsert_external_product(
        str(cid), platform="woocommerce", product_id="721", variation_id=None,
        sku=f"HOLD-{release_status}", name="Hold Product",
        link_fields={"manage_stock": True},
    )
    now = datetime.now(timezone.utc)
    session.add(Projection(
        company_id=cid, entity_id=f"item:hold-lot-{release_status}", entity_type="item",
        version=1, created_at=now, updated_at=now,
        state={"sku": f"HOLD-{release_status}", "name": "Hold Product", "quantity": 2,
               "status": "available", "sell_by": "piece", "lot": True,
               "parent_item_id": root_id, "allow_splitting": True},
    ))
    await session.commit()
    order = {
        "id": {"pending": 722, "cancelled": 723, "failed": 724}[release_status],
        "number": release_status,
        "status": "on-hold", "currency": "USD",
        "total": "10.00", "total_tax": "0",
        "line_items": [{
            "product_id": 721, "variation_id": 0, "sku": f"HOLD-{release_status}",
            "name": "Hold Product", "quantity": 1, "total": "10.00", "total_tax": "0",
        }],
        "shipping_lines": [], "fee_lines": [],
    }
    assert await u.upsert_order_from_woocommerce(str(cid), order) == "created"
    doc_id = f"woocommerce:order:{order['id']}"
    doc = await _state(session, cid, doc_id)
    assert doc.get("finalized") is not True

    assert await u.upsert_order_from_woocommerce(
        str(cid), {**order, "status": release_status}
    ) == "updated"
    session.expire_all()
    rows = (await session.execute(select(Projection).where(
        Projection.company_id == cid, Projection.entity_type == "item"
    ))).scalars().all()
    assert not [r for r in rows if (r.state or {}).get("status") == "reserved"]
    assert sum(float((r.state or {}).get("quantity") or 0) for r in rows
               if (r.state or {}).get("status") == "available"
               and (r.state or {}).get("sku") == f"HOLD-{release_status}") == 2


@pytest.mark.asyncio
async def test_woocommerce_cancel_releases_every_hold_of_the_order(use_test_session):
    """Cancelling gives back everything the order holds, as voiding a document does,
    including a hold no current line accounts for."""
    import uuid as _uuid
    from datetime import datetime, timezone
    from celerp.models.projections import Projection
    from celerp_inventory.services import upsert_external_product
    session = use_test_session
    cid = await _seed_company(session, "WooHoldAll")
    _, root_id = await upsert_external_product(
        str(cid), platform="woocommerce", product_id="731", variation_id=None,
        sku="HOLD-ALL", name="Hold Product", link_fields={"manage_stock": True},
    )
    now = datetime.now(timezone.utc)
    session.add(Projection(
        company_id=cid, entity_id="item:hold-all-lot", entity_type="item",
        version=1, created_at=now, updated_at=now,
        state={"sku": "HOLD-ALL", "name": "Hold Product", "quantity": 2,
               "status": "available", "sell_by": "piece", "lot": True,
               "parent_item_id": root_id, "allow_splitting": True},
    ))
    await session.commit()
    order = {
        "id": 732, "number": "732", "status": "on-hold", "currency": "USD",
        "total": "10.00", "total_tax": "0",
        "line_items": [{
            "product_id": 731, "variation_id": 0, "sku": "HOLD-ALL",
            "name": "Hold Product", "quantity": 1, "total": "10.00", "total_tax": "0",
        }],
        "shipping_lines": [], "fee_lines": [],
    }
    assert await u.upsert_order_from_woocommerce(str(cid), order) == "created"
    doc_id = "doc:woocommerce:order:732"
    session.add(Projection(
        company_id=cid, entity_id="item:hold-all-stray", entity_type="item",
        version=1, created_at=now, updated_at=now,
        state={"sku": "HOLD-ALL", "name": "Hold Product", "quantity": 1,
               "status": "reserved", "sell_by": "piece", "lot": True,
               "parent_item_id": root_id, "status_doc_id": doc_id,
               "status_line_entity_id": str(_uuid.uuid4())},
    ))
    await session.commit()
    assert await u.upsert_order_from_woocommerce(str(cid), {**order, "status": "cancelled"}) == "updated"
    session.expire_all()
    rows = (await session.execute(select(Projection).where(
        Projection.company_id == cid, Projection.entity_type == "item"
    ))).scalars().all()
    assert not [r.entity_id for r in rows if (r.state or {}).get("status") == "reserved"]


@pytest.mark.asyncio
async def test_woocommerce_pending_defers_stock_binding_until_processing(use_test_session):
    from datetime import datetime, timezone
    from celerp.models.projections import Projection
    from celerp_inventory.services import upsert_external_product

    session = use_test_session
    cid = await _seed_company(session, "WooPending")
    _, root_id = await upsert_external_product(
        str(cid), platform="woocommerce", product_id="751", variation_id=None,
        sku="PENDING-SKU", name="Pending Product", link_fields={"manage_stock": True},
    )
    now = datetime.now(timezone.utc)
    session.add(Projection(
        company_id=cid, entity_id="item:pending-lot", entity_type="item",
        version=1, created_at=now, updated_at=now,
        state={"sku": "PENDING-SKU", "name": "Pending Product", "quantity": 1,
               "status": "available", "sell_by": "piece", "lot": True,
               "parent_item_id": root_id, "allow_splitting": True},
    ))
    await session.commit()
    order = {
        "id": 752, "number": "752", "status": "pending", "currency": "USD",
        "total": "10.00", "total_tax": "0",
        "line_items": [{
            "product_id": 751, "variation_id": 0, "sku": "PENDING-SKU",
            "name": "Pending Product", "quantity": 1, "total": "10.00", "total_tax": "0",
        }],
        "shipping_lines": [], "fee_lines": [],
    }

    assert await u.upsert_order_from_woocommerce(str(cid), order) == "created"
    pending = await _state(session, cid, "woocommerce:order:752")
    assert pending["line_items"][0].get("item_id") is None

    assert await u.upsert_order_from_woocommerce(
        str(cid), {**order, "status": "processing"}
    ) == "updated"
    session.expire_all()
    processing = await _state(session, cid, "woocommerce:order:752")
    assert processing["finalized"] is True
    assert processing["line_items"][0].get("item_id")
    bound = await session.get(
        Projection,
        {"company_id": cid, "entity_id": processing["line_items"][0]["item_id"]},
        populate_existing=True,
    )
    assert (bound.state or {}).get("status") == "reserved"
    assert (bound.state or {}).get("status_doc_id") == "doc:woocommerce:order:752"


@pytest.mark.asyncio
async def test_woocommerce_refund_does_not_guess_restock_and_pauses_outbound_stock(use_test_session):
    from datetime import datetime, timezone
    from celerp.models.projections import Projection
    from celerp.connectors.product_links import external_link_for_state
    from celerp_inventory.services import upsert_external_product
    session = use_test_session
    cid = await _seed_company(session, "WooRefund")
    _, root_id = await upsert_external_product(
        str(cid), platform="woocommerce", product_id="741", variation_id=None,
        sku="REFUND-SKU", name="Refund Product", link_fields={"manage_stock": True},
    )
    now = datetime.now(timezone.utc)
    session.add(Projection(
        company_id=cid, entity_id="item:refund-lot", entity_type="item",
        version=1, created_at=now, updated_at=now,
        state={"sku": "REFUND-SKU", "name": "Refund Product", "quantity": 2,
               "status": "available", "sell_by": "piece", "lot": True,
               "parent_item_id": root_id, "allow_splitting": True},
    ))
    await session.commit()
    order = {
        "id": 742, "number": "742", "status": "on-hold", "currency": "USD",
        "total": "10.00", "total_tax": "0",
        "line_items": [{
            "product_id": 741, "variation_id": 0, "sku": "REFUND-SKU",
            "name": "Refund Product", "quantity": 1, "total": "10.00", "total_tax": "0",
        }],
        "shipping_lines": [], "fee_lines": [],
    }
    assert await u.upsert_order_from_woocommerce(str(cid), order) == "created"

    with pytest.raises(ValueError, match="manual financial/inventory reconciliation") as refund:
        await u.upsert_order_from_woocommerce(str(cid), {**order, "status": "refunded"})

    session.expire_all()
    rows = (await session.execute(select(Projection).where(
        Projection.company_id == cid, Projection.entity_type == "item"
    ))).scalars().all()
    assert sum(float((r.state or {}).get("quantity") or 0) for r in rows
               if (r.state or {}).get("status") == "reserved") == 1
    root = await session.get(
        Projection, {"company_id": cid, "entity_id": root_id},
        populate_existing=True,
    )
    assert external_link_for_state(root.state or {}, "woocommerce").get(
        "inventory_sync_paused"
    ) is True

    # Once a person marks the refund reconciled, stock sync resumes.
    from celerp_connectors.routes import _set_order_reconciled

    await _attention_run(session, cid, [_entry("742", refund.value)])
    await _set_order_reconciled(session, cid, "woocommerce", "742", refund.value.signature, None)
    session.expire_all()
    root = await session.get(
        Projection, {"company_id": cid, "entity_id": root_id},
        populate_existing=True,
    )
    assert external_link_for_state(root.state or {}, "woocommerce").get(
        "inventory_sync_paused"
    ) is False


@pytest.mark.asyncio
async def test_woocommerce_stock_stays_paused_while_any_refund_on_the_product_is_open(use_test_session):
    """Two refunded orders share one product. Reconciling one leaves stock
    paused for the other, and undoing a reconciliation pauses it again at once."""
    from datetime import datetime, timezone
    from celerp.models.projections import Projection
    from celerp_connectors.routes import _set_order_reconciled
    from celerp.connectors.product_links import external_link_for_state
    from celerp_inventory.services import upsert_external_product

    session = use_test_session
    cid = await _seed_company(session, "WooSharedRefund")
    _, root_id = await upsert_external_product(
        str(cid), platform="woocommerce", product_id="761", variation_id=None,
        sku="SHARED-SKU", name="Shared Product", link_fields={"manage_stock": True},
    )
    now = datetime.now(timezone.utc)
    session.add(Projection(
        company_id=cid, entity_id="item:shared-lot", entity_type="item",
        version=1, created_at=now, updated_at=now,
        state={"sku": "SHARED-SKU", "name": "Shared Product", "quantity": 4,
               "status": "available", "sell_by": "piece", "lot": True,
               "parent_item_id": root_id, "allow_splitting": True},
    ))
    await session.commit()

    def _order(order_id):
        return {
            "id": order_id, "number": str(order_id), "status": "on-hold", "currency": "USD",
            "total": "10.00", "total_tax": "0",
            "line_items": [{
                "product_id": 761, "variation_id": 0, "sku": "SHARED-SKU",
                "name": "Shared Product", "quantity": 1, "total": "10.00", "total_tax": "0",
            }],
            "shipping_lines": [], "fee_lines": [],
        }

    refunds = {}
    for order_id in (762, 763):
        assert await u.upsert_order_from_woocommerce(str(cid), _order(order_id)) == "created"
        with pytest.raises(ValueError, match="reconciliation") as refund:
            await u.upsert_order_from_woocommerce(
                str(cid), {**_order(order_id), "status": "refunded"}
            )
        refunds[str(order_id)] = refund.value
    await _attention_run(session, cid, [_entry(k, v) for k, v in refunds.items()])

    async def _paused():
        session.expire_all()
        root = await session.get(
            Projection, {"company_id": cid, "entity_id": root_id}, populate_existing=True,
        )
        return external_link_for_state(root.state or {}, "woocommerce").get(
            "inventory_sync_paused"
        )

    await _set_order_reconciled(session, cid, "woocommerce", "762", refunds["762"].signature, None)
    assert await _paused() is True

    await _set_order_reconciled(session, cid, "woocommerce", "763", refunds["763"].signature, None)
    assert await _paused() is False

    await _set_order_reconciled(session, cid, "woocommerce", "763", None, None)
    assert await _paused() is True


@pytest.mark.asyncio
async def test_woocommerce_unmanaged_product_order_does_not_invent_stock(use_test_session):
    cid = await _seed_company(use_test_session, "WooUnmanaged")
    from celerp_inventory.services import upsert_external_product
    await upsert_external_product(
        str(cid), platform="woocommerce", product_id="731", variation_id=None,
        sku="UNMANAGED-SKU", name="Unmanaged Product", link_fields={"manage_stock": False},
    )
    order = {
        "id": 732, "number": "732", "status": "processing", "currency": "USD",
        "total": "15.00", "total_tax": "0",
        "line_items": [{"product_id": 731, "variation_id": 0, "sku": "UNMANAGED-SKU",
                        "name": "Unmanaged Product", "quantity": 1, "total": "15.00",
                        "total_tax": "0"}],
        "shipping_lines": [], "fee_lines": [],
    }
    assert await u.upsert_order_from_woocommerce(str(cid), order) == "created"
    doc = await _state(use_test_session, cid, "woocommerce:order:732")
    assert doc["finalized"] is True
    assert doc["line_items"][0].get("item_id") is None


@pytest.mark.asyncio
async def test_explicit_catalog_relation_accepts_barcoded_catalog_template(use_test_session):
    from datetime import datetime, timezone
    from celerp.models.projections import Projection
    from celerp_inventory.services import resolve_catalog_anchor_for_item

    session = use_test_session
    cid = await _seed_company(session, "ExplicitCatalog")
    now = datetime.now(timezone.utc)
    root_id = "item:barcoded-catalog-root"
    child_id = "item:barcoded-catalog-child"
    session.add_all([
        Projection(
            company_id=cid, entity_id=root_id, entity_type="item",
            version=1, created_at=now, updated_at=now,
            state={
                "sku": "BARCODED-CATALOG", "name": "Catalog Product",
                "quantity": 0, "status": "available", "sell_by": "piece",
                "barcode": "CATALOG-REFERENCE-CODE",
            },
        ),
        Projection(
            company_id=cid, entity_id=child_id, entity_type="item",
            version=1, created_at=now, updated_at=now,
            state={
                "sku": "BARCODED-CATALOG", "name": "Physical Parcel",
                "quantity": 1, "status": "available", "sell_by": "piece",
                "barcode": "PHYSICAL-PARCEL-CODE", "catalog_item_id": root_id,
            },
        ),
    ])
    await session.commit()
    anchor = await resolve_catalog_anchor_for_item(session, cid, child_id)
    assert anchor.entity_id == root_id


@pytest.mark.asyncio
async def test_external_product_identity_has_one_catalog_owner(use_test_session):
    from celerp_inventory.services import (
        ExternalLinkConflictError,
        set_external_link,
    )

    session = use_test_session
    cid = await _seed_company(session, "ExternalIdentityOwner")
    for entity_id, sku in (("item:left", "LEFT-1"), ("item:right", "RIGHT-1")):
        await add_item(session, cid, entity_id, sku)

    link = {
        "product_id": "9901",
        "sync_enabled": True,
        "remote_deleted": False,
    }
    await set_external_link(
        session, cid, "item:left", "woocommerce", link, expected_sku="LEFT-1"
    )
    with pytest.raises(ExternalLinkConflictError, match="already linked"):
        await set_external_link(
            session, cid, "item:right", "woocommerce", link,
            expected_sku="RIGHT-1",
        )


@pytest.mark.asyncio
async def test_external_link_rejects_stale_sku_selection(use_test_session):
    from celerp_inventory.services import (
        ExternalLinkConflictError,
        set_external_link,
    )

    session = use_test_session
    cid = await _seed_company(session, "ExternalIdentityCas")
    await add_item(session, cid, "item:cas", "NEW-SKU", name="CAS")

    with pytest.raises(ExternalLinkConflictError, match="SKU changed"):
        await set_external_link(
            session,
            cid,
            "item:cas",
            "woocommerce",
            {
                "product_id": "9902",
                "sync_enabled": True,
                "remote_deleted": False,
            },
            expected_sku="OLD-SKU",
        )


@pytest.mark.asyncio
async def test_external_link_compare_and_set_rejects_stale_writers(use_test_session):
    from celerp_inventory.services import (
        ExternalLinkConflictError,
        set_external_link,
    )

    session = use_test_session
    cid = await _seed_company(session, "LinkCas")
    entity_id = "item:link-cas"
    await add_item(session, cid, entity_id, "CAS-1", name="CAS")

    await set_external_link(
        session, cid, entity_id, "woocommerce",
        {"product_id": "1", "sync_enabled": True},
    )
    await set_external_link(
        session, cid, entity_id, "woocommerce",
        {"product_id": "2", "sync_enabled": True},
    )

    with pytest.raises(ExternalLinkConflictError):
        await set_external_link(
            session, cid, entity_id, "woocommerce",
            {"product_id": "3", "sync_enabled": True},
            expected_identity=("1", None),
        )

    with pytest.raises(ExternalLinkConflictError):
        await set_external_link(
            session, cid, entity_id, "woocommerce",
            {"product_id": "3", "sync_enabled": True},
            require_unlinked=True,
        )


_WOO_PLAIN_ORDER = {
    "number": "2001", "status": "completed", "currency": "USD",
    "total": "10.00", "total_tax": "0",
    "line_items": [{"name": "Widget", "quantity": 2, "price": "5.00", "total": "10.00", "total_tax": "0"}],
    "shipping_lines": [], "fee_lines": [],
}


@pytest.mark.asyncio
async def test_woocommerce_payment_applies_the_outstanding_balance_not_the_total(use_test_session):
    """A payment recorded by hand before the store reports the order paid must not
    be booked twice: the connector settles what is still outstanding."""
    from celerp_docs.routes import apply_doc_payment

    session = use_test_session
    cid = await _seed_company(session, "WooOutstanding")
    order = {**_WOO_PLAIN_ORDER, "id": 2001}
    assert await u.upsert_order_from_woocommerce(str(cid), order) == "created"
    doc_id = "doc:woocommerce:order:2001"
    await apply_doc_payment(
        session, cid, doc_id,
        {"amount": 4.0, "payment_date": "2024-06-01", "currency": "USD",
         "method": "cash", "reference": "hand-4", "bank_account": "1111"},
        source="api", actor_id=None, idempotency_key="manual:2001", commit=False,
    )
    await session.commit()

    assert await u.upsert_order_from_woocommerce(
        str(cid), {**order, "date_paid": "2024-06-02T10:00:00", "transaction_id": "txn-2001"}
    ) == "updated"
    session.expire_all()
    st = await _state(session, cid, "woocommerce:order:2001")
    connector_payment = next(p for p in st["payments"] if p.get("reference") == "txn-2001")
    assert connector_payment["amount"] == 6.0
    assert st["amount_outstanding"] == 0.0
    assert st["status"] == "paid"


@pytest.mark.asyncio
async def test_woocommerce_paid_order_with_a_balance_again_goes_to_a_person(use_test_session):
    """Once the store's payment is booked, a balance that shows up again because a
    person changed the payments is not quietly left open or silently re-paid: the
    order waits for a person."""
    from types import SimpleNamespace

    from celerp_docs.doc_service import WooCommerceReconciliationRequired
    from celerp_docs.routes import VoidPaymentBody, apply_doc_payment, void_payment

    session = use_test_session
    cid = await _seed_company(session, "WooBalanceAgain")
    order = {**_WOO_PLAIN_ORDER, "id": 2002}
    assert await u.upsert_order_from_woocommerce(str(cid), order) == "created"
    doc_id = "doc:woocommerce:order:2002"
    await apply_doc_payment(
        session, cid, doc_id,
        {"amount": 4.0, "payment_date": "2024-06-01", "currency": "USD",
         "method": "cash", "reference": "hand-4", "bank_account": "1111"},
        source="api", actor_id=None, idempotency_key="manual:2002", commit=False,
    )
    await session.commit()
    paid = {**order, "date_paid": "2024-06-02T10:00:00", "transaction_id": "txn-2002"}
    assert await u.upsert_order_from_woocommerce(str(cid), paid) == "updated"

    session.expire_all()
    st = await _state(session, cid, "woocommerce:order:2002")
    hand = next(p for p in st["payments"] if p.get("reference") == "hand-4")
    await void_payment(
        doc_id, VoidPaymentBody(payment_index=hand["index"], void_reason="bounced"),
        company_id=cid, _=None, user=SimpleNamespace(id=None), session=session,
    )
    session.expire_all()
    assert (await _state(session, cid, "woocommerce:order:2002"))["amount_outstanding"] == 4.0

    with pytest.raises(WooCommerceReconciliationRequired, match="balance again"):
        await u.upsert_order_from_woocommerce(str(cid), paid)
    session.expire_all()
    st = await _state(session, cid, "woocommerce:order:2002")
    assert "balance again" in st["woocommerce_reconciliation_required"]
    assert st["amount_outstanding"] == 4.0


@pytest.mark.asyncio
async def test_woocommerce_balance_put_right_in_celerp_releases_the_order(use_test_session):
    """A paid order held because its balance reopened is released by the next
    import once the balance is settled again in Celerp: the note goes and
    stock sync resumes for its products."""
    from datetime import datetime, timezone
    from types import SimpleNamespace

    from celerp.models.projections import Projection
    from celerp_docs.doc_service import WooCommerceReconciliationRequired
    from celerp_docs.routes import VoidPaymentBody, apply_doc_payment, void_payment
    from celerp.connectors.product_links import external_link_for_state
    from celerp_inventory.services import upsert_external_product

    session = use_test_session
    cid = await _seed_company(session, "WooBalanceFixed")
    _, root_id = await upsert_external_product(
        str(cid), platform="woocommerce", product_id="771", variation_id=None,
        sku="FIXED-SKU", name="Fixed Product", link_fields={"manage_stock": True},
    )
    now = datetime.now(timezone.utc)
    session.add(Projection(
        company_id=cid, entity_id="item:fixed-lot", entity_type="item",
        version=1, created_at=now, updated_at=now,
        state={"sku": "FIXED-SKU", "name": "Fixed Product", "quantity": 2,
               "status": "available", "sell_by": "piece", "lot": True,
               "parent_item_id": root_id, "allow_splitting": True},
    ))
    await session.commit()
    order = {
        "id": 772, "number": "772", "status": "processing", "currency": "USD",
        "total": "10.00", "total_tax": "0",
        "line_items": [{
            "product_id": 771, "variation_id": 0, "sku": "FIXED-SKU",
            "name": "Fixed Product", "quantity": 1, "total": "10.00", "total_tax": "0",
        }],
        "shipping_lines": [], "fee_lines": [],
    }
    assert await u.upsert_order_from_woocommerce(str(cid), order) == "created"
    doc_id = "doc:woocommerce:order:772"
    await apply_doc_payment(
        session, cid, doc_id,
        {"amount": 4.0, "payment_date": "2024-06-01", "currency": "USD",
         "method": "cash", "reference": "hand-4", "bank_account": "1111"},
        source="api", actor_id=None, idempotency_key="manual:772", commit=False,
    )
    await session.commit()
    paid = {**order, "date_paid": "2024-06-02T10:00:00",
            "transaction_id": "txn-772"}
    assert await u.upsert_order_from_woocommerce(str(cid), paid) == "updated"

    session.expire_all()
    st = await _state(session, cid, "woocommerce:order:772")
    hand = next(p for p in st["payments"] if p.get("reference") == "hand-4")
    await void_payment(
        doc_id, VoidPaymentBody(payment_index=hand["index"], void_reason="bounced"),
        company_id=cid, _=None, user=SimpleNamespace(id=None), session=session,
    )
    with pytest.raises(WooCommerceReconciliationRequired, match="balance again") as held:
        await u.upsert_order_from_woocommerce(str(cid), paid)

    async def _paused():
        session.expire_all()
        root = await session.get(
            Projection, {"company_id": cid, "entity_id": root_id}, populate_existing=True,
        )
        return external_link_for_state(root.state or {}, "woocommerce").get(
            "inventory_sync_paused"
        )

    assert await _paused() is True
    assert held.value.signature

    await apply_doc_payment(
        session, cid, doc_id,
        {"amount": 4.0, "payment_date": "2024-06-03", "currency": "USD",
         "method": "bank_transfer", "reference": "hand-4-again", "bank_account": "1111"},
        source="api", actor_id=None, idempotency_key="manual:772:again", commit=False,
    )
    await session.commit()
    assert await u.upsert_order_from_woocommerce(str(cid), paid) == "updated"

    session.expire_all()
    st = await _state(session, cid, "woocommerce:order:772")
    assert st["amount_outstanding"] == 0.0
    assert st.get("woocommerce_reconciliation_required") is None
    assert st.get("woocommerce_reconciliation_signature") is None
    assert await _paused() is False

    # The same source state can be held again if the balance reopens once more.
    st = await _state(session, cid, "woocommerce:order:772")
    again = next(p for p in st["payments"] if p.get("reference") == "hand-4-again")
    await void_payment(
        doc_id, VoidPaymentBody(payment_index=again["index"], void_reason="bounced"),
        company_id=cid, _=None, user=SimpleNamespace(id=None), session=session,
    )
    with pytest.raises(WooCommerceReconciliationRequired, match="balance again"):
        await u.upsert_order_from_woocommerce(str(cid), paid)
    session.expire_all()
    st = await _state(session, cid, "woocommerce:order:772")
    assert "balance again" in st["woocommerce_reconciliation_required"]
    assert await _paused() is True


@pytest.mark.asyncio
@pytest.mark.parametrize("settings, expected", [
    ({"woocommerce_deposit_account": "1191", "stripe_deposit_account": "1192"}, "1191"),
    ({"stripe_deposit_account": "1192"}, "1192"),
    ({}, "1111"),
])
async def test_woocommerce_payment_books_to_the_chosen_deposit_account(use_test_session, settings, expected):
    """Store payments land on the connector's own deposit account, else the
    company's online-payments default, else the default deposit account."""
    session = use_test_session
    cid = await _seed_company(session, "WooDeposit")
    for code in ("1191", "1192"):
        await _bank_on(session, cid, code)
    company = await locked_company(session, cid)
    company.settings = {**(company.settings or {}), **settings}
    await session.commit()  # set by its own request, committed before an import reads it
    order = {**_WOO_PLAIN_ORDER, "id": 2002, "date_paid": "2024-06-02T10:00:00"}
    assert await u.upsert_order_from_woocommerce(str(cid), order) == "created"
    st = await _state(session, cid, "woocommerce:order:2002")
    assert st["status"] == "paid"
    assert [p["bank_account"] for p in st["payments"]] == [expected]


async def _bank_on(session, cid, code: str, *, active: bool = True, currency: str = "USD") -> None:
    """An active asset chart account *code* with a bank account on it kept in *currency*
    (archived when not *active*)."""
    from celerp_accounting.models import Account, BankAccount
    session.add(Account(company_id=cid, code=code, name=f"Bank {code}", account_type="asset"))
    session.add(BankAccount(
        company_id=cid, chart_account_code=code, bank_name=f"Bank {code}", account_number="",
        bank_type="checking", currency=currency, opening_balance=0, is_active=active,
    ))
    await session.commit()  # set up by its own request, committed before an import reads it


async def _deposit_case(session, cid, other, case: str) -> str:
    """Set up one way the WooCommerce deposit account cannot take a payment (``other`` is
    another company); its code."""
    from celerp_accounting.models import Account
    code = {"archived_cash": "1112", "missing": "1199", "not_asset": "4100"}.get(case, "1190")
    if case == "archived_cash":
        session.add(Account(company_id=cid, code=code, name="Petty cash", account_type="asset",
                            parent_code="1110", is_active=False))
        await session.commit()  # archived by its own request
    elif case == "archived_bank":
        await _bank_on(session, cid, code, active=False)
    elif case == "third_currency":
        await _bank_on(session, cid, code, currency="EUR")
    elif case == "other_company":
        await _bank_on(session, other, code)
    company = await locked_company(session, cid)
    company.settings = {**(company.settings or {}), "woocommerce_deposit_account": code}
    await session.commit()
    return code


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["missing", "archived_cash", "archived_bank", "not_asset", "other_company",
                                  "third_currency"])
async def test_woocommerce_payment_waits_for_a_person_when_its_deposit_account_cannot_take_it(
        use_test_session, case):
    """A paid store order whose deposit account is missing, archived, another company's or
    not a money account is kept unpaid and waits for a person, naming the account; once the
    setting points at a bank account the next import books the payment and releases it."""
    from celerp_docs.doc_service import WooCommerceReconciliationRequired

    session = use_test_session
    cid, other = await _seed_companies(session, "WooBadDeposit", "WooOther")
    code = await _deposit_case(session, cid, other, case)
    order = {**_WOO_PLAIN_ORDER, "id": 2003, "date_paid": "2024-06-02T10:00:00"}

    with pytest.raises(WooCommerceReconciliationRequired, match=code):
        await u.upsert_order_from_woocommerce(str(cid), order)
    session.expire_all()
    st = await _state(session, cid, "woocommerce:order:2003")
    assert st.get("payments") in (None, [])
    assert st["amount_outstanding"] == 10.0
    assert code in st["woocommerce_reconciliation_required"]

    await _bank_on(session, cid, "1191")
    company = await locked_company(session, cid)
    company.settings = {**(company.settings or {}), "woocommerce_deposit_account": "1191"}
    await session.commit()
    assert await u.upsert_order_from_woocommerce(str(cid), order) == "updated"
    session.expire_all()
    st = await _state(session, cid, "woocommerce:order:2003")
    assert [p["bank_account"] for p in st["payments"]] == ["1191"]
    assert st["status"] == "paid"
    assert st.get("woocommerce_reconciliation_required") is None


async def _emit_item(session, cid, entity_id, state):
    from celerp.events.engine import emit_event
    await emit_event(
        session, company_id=cid, entity_id=entity_id, entity_type="item",
        event_type="item.created", data=state, actor_id=None, location_id=None,
        source="api", idempotency_key=f"create:{entity_id}", metadata_={},
    )
    await session.commit()  # a person's create is its own request


@pytest.mark.asyncio
async def test_set_external_link_unchanged_is_a_noop_even_when_identity_is_contested(use_test_session):
    """Re-sending the link an item already holds changes nothing, so it cannot
    fail on a conflict that a different row introduced in the meantime."""
    from celerp_inventory.services import set_external_link

    session = use_test_session
    cid = await _seed_company(session, "LinkNoop")
    link = {"product_id": "500", "sync_enabled": True, "remote_deleted": False}
    await _emit_item(session, cid, "item:first", {
        "sku": "NOOP-A", "name": "First", "sell_by": "piece", "external_links": {"woocommerce": link},
    })
    await _emit_item(session, cid, "item:second", {
        "sku": "NOOP-B", "name": "Second", "sell_by": "piece", "external_links": {"woocommerce": dict(link)},
    })
    assert await set_external_link(session, cid, "item:first", "woocommerce", link) == link


@pytest.mark.asyncio
async def test_resolve_external_product_point_lookups(use_test_session):
    """Identity resolves by external link first, then by one catalog SKU
    compared case- and whitespace-insensitively, and an ambiguous SKU is refused."""
    from celerp_inventory.services import resolve_external_product

    session = use_test_session
    cid = await _seed_company(session, "ResolveLookup")
    await _emit_item(session, cid, "item:linked", {
        "sku": "Linked-1", "name": "Linked", "sell_by": "piece",
        "external_links": {"woocommerce": {"product_id": "600", "sync_enabled": True, "remote_deleted": False}},
    })
    await _emit_item(session, cid, "item:plain", {"sku": "Plain-2", "name": "Plain", "sell_by": "piece"})
    await _emit_item(session, cid, "item:dup-a", {"sku": "Dup-3", "name": "Dup A", "sell_by": "piece"})
    await _emit_item(session, cid, "item:dup-b", {"sku": "dup-3", "name": "Dup B", "sell_by": "piece"})
    await session.flush()

    by_link = await resolve_external_product(session, cid, "woocommerce", "600", sku="something-else")
    assert by_link.entity_id == "item:linked"
    by_sku = await resolve_external_product(session, cid, "woocommerce", "601", sku="  PLAIN-2 ")
    assert by_sku.entity_id == "item:plain"
    assert await resolve_external_product(session, cid, "woocommerce", "602", sku="missing") is None
    with pytest.raises(ValueError, match="multiple catalog products"):
        await resolve_external_product(session, cid, "woocommerce", "603", sku="DUP-3")


@pytest.mark.asyncio
async def test_load_catalog_family_rows_matches_the_whole_catalog_inference(use_test_session):
    """Loading only the rows that can share the anchor's family yields the same
    family a scan of the whole catalog infers, and leaves unrelated items out."""
    from celerp.models.projections import Projection
    from celerp_inventory.services import catalog_family_rows, load_catalog_family_rows

    session = use_test_session
    cid = await _seed_company(session, "FamilyLoad")
    await _emit_item(session, cid, "item:fam-root", {
        "sku": "FAM-1", "name": "Family Root", "sell_by": "piece", "_catalog_sku_aliases": ["OLD-FAM"],
    })
    await _emit_item(session, cid, "item:fam-pinned", {
        "sku": "FAM-1", "name": "Pinned Lot", "sell_by": "piece", "lot": True, "catalog_item_id": "item:fam-root",
    })
    await _emit_item(session, cid, "item:fam-legacy", {
        "sku": "fam-1", "name": "Legacy Lot", "sell_by": "piece", "lot": True,
    })
    await _emit_item(session, cid, "item:fam-alias", {
        "sku": "OLD-FAM", "name": "Alias Lot", "sell_by": "piece", "lot": True,
    })
    for n in range(5):
        await _emit_item(session, cid, f"item:other-{n}", {"sku": f"OTHER-{n}", "name": f"Other {n}", "sell_by": "piece"})
    await session.flush()

    rows = (await session.execute(select(Projection).where(
        Projection.company_id == cid, Projection.entity_type == "item"
    ))).scalars().all()
    anchor = next(r for r in rows if r.entity_id == "item:fam-root")
    expected = {r.entity_id for r in catalog_family_rows(list(rows), anchor)}
    loaded = {r.entity_id for r in await load_catalog_family_rows(session, cid, anchor)}
    assert loaded == expected
    assert "item:fam-root" in loaded and "item:fam-pinned" in loaded
    assert not any(e.startswith("item:other-") for e in loaded)


@pytest.mark.asyncio
async def test_sku_lookups_stay_exact_when_sql_cannot_narrow(use_test_session):
    """A SKU whose case folding differs from SQL lower() (on either side of the
    comparison), or one padded with whitespace SQL trim() leaves alone, still
    resolves and still lands in its catalog family: narrowing never drops a row
    the exact check would keep."""
    from celerp.models.projections import Projection
    from celerp_inventory.services import (
        catalog_family_rows, load_catalog_family_rows, resolve_external_product,
    )

    session = use_test_session
    cid = await _seed_company(session, "SkuExact")
    await _emit_item(session, cid, "item:sharp-root", {
        "sku": "GRÖSSE-L", "name": "Sharp Root", "sell_by": "piece",
    })
    await _emit_item(session, cid, "item:sharp-lot", {
        "sku": "Größe-L", "name": "Sharp Lot", "sell_by": "piece", "lot": True,
    })
    await _emit_item(session, cid, "item:tabbed", {
        "sku": "Tab-9\t", "name": "Tabbed", "sell_by": "piece",
    })
    await _emit_item(session, cid, "item:gross-root", {
        "sku": "GROß-1", "name": "Gross Root", "sell_by": "piece",
    })
    await _emit_item(session, cid, "item:gross-lot", {
        "sku": "gross-1", "name": "Gross Lot", "sell_by": "piece", "lot": True,
    })
    await session.flush()

    by_sharp = await resolve_external_product(session, cid, "woocommerce", "700", sku="Größe-L")
    assert by_sharp is not None and by_sharp.entity_id == "item:sharp-root"
    by_tab = await resolve_external_product(session, cid, "woocommerce", "701", sku="tab-9")
    assert by_tab is not None and by_tab.entity_id == "item:tabbed"
    by_gross = await resolve_external_product(session, cid, "woocommerce", "702", sku="gross-1")
    assert by_gross is not None and by_gross.entity_id == "item:gross-root"

    rows = (await session.execute(select(Projection).where(
        Projection.company_id == cid, Projection.entity_type == "item"
    ))).scalars().all()
    anchor = next(r for r in rows if r.entity_id == "item:sharp-root")
    expected = {r.entity_id for r in catalog_family_rows(list(rows), anchor)}
    assert "item:sharp-lot" in expected
    loaded = {r.entity_id for r in await load_catalog_family_rows(session, cid, anchor)}
    assert loaded == expected

    lot = next(r for r in rows if r.entity_id == "item:gross-lot")
    expected = {r.entity_id for r in catalog_family_rows(list(rows), lot)}
    assert "item:gross-root" in expected
    loaded = {r.entity_id for r in await load_catalog_family_rows(session, cid, lot)}
    assert loaded == expected


async def _attention_run(session, cid, entries, connector="woocommerce"):
    """The latest orders sync of ``connector`` left these orders waiting on a person."""
    import json
    from datetime import datetime, timezone

    from celerp.models.sync_run import SyncRun

    now = datetime.now(timezone.utc)
    session.add(SyncRun(
        company_id=str(cid), connector=connector, entity="orders",
        started_at=now, finished_at=now, created_count=0, updated_count=0,
        skipped_count=0, status="success", attention_json=json.dumps(entries),
    ))
    await session.flush()


def _entry(order_id, exc):
    return {"id": order_id, "label": f"Order {order_id}", "reason": str(exc),
            "signature": exc.signature}


@pytest.mark.asyncio
async def test_woocommerce_partial_refund_on_issued_order_needs_reconciliation(use_test_session):
    """A partial refund leaves status, lines and total unchanged; the refunds
    list is its only trace. It still stops for a person."""
    from celerp_docs.doc_service import WooCommerceReconciliationRequired

    session = use_test_session
    cid = await _seed_company(session, "WooPartialRefund")
    order = {**_WOO_PLAIN_ORDER, "id": 2101}
    assert await u.upsert_order_from_woocommerce(str(cid), order) == "created"

    with pytest.raises(WooCommerceReconciliationRequired, match="has a refund") as exc:
        await u.upsert_order_from_woocommerce(
            str(cid), {**order, "refunds": [{"id": 55, "total": "-4.00"}]}
        )
    assert exc.value.signature
    session.expire_all()
    st = await _state(session, cid, "woocommerce:order:2101")
    assert st["woocommerce_reconciliation_required"] == str(exc.value)
    assert st["woocommerce_reconciliation_signature"] == exc.value.signature


@pytest.mark.asyncio
async def test_woocommerce_change_after_issue_is_recorded_on_the_order(use_test_session):
    """A change to an issued order stops for a person and the order itself
    records which change is waiting."""
    from celerp_docs.doc_service import WooCommerceReconciliationRequired

    session = use_test_session
    cid = await _seed_company(session, "WooChangedAfterIssue")
    order = {**_WOO_PLAIN_ORDER, "id": 2105}
    assert await u.upsert_order_from_woocommerce(str(cid), order) == "created"

    with pytest.raises(WooCommerceReconciliationRequired, match="after the Celerp invoice") as exc:
        await u.upsert_order_from_woocommerce(str(cid), {**order, "total": "99.00"})
    session.expire_all()
    st = await _state(session, cid, "woocommerce:order:2105")
    assert st["woocommerce_reconciliation_required"] == str(exc.value)
    assert st["woocommerce_reconciliation_signature"] == exc.value.signature


@pytest.mark.asyncio
async def test_marking_a_change_that_was_replaced_is_refused(use_test_session):
    """The order changed again in WooCommerce after the list was built: marking
    the earlier change is refused and the newer change still waits."""
    from fastapi import HTTPException

    from celerp_connectors.routes import _set_order_reconciled
    from celerp_docs.doc_service import WooCommerceReconciliationRequired

    session = use_test_session
    cid = await _seed_company(session, "WooReplacedChange")
    order = {**_WOO_PLAIN_ORDER, "id": 2106}
    await u.upsert_order_from_woocommerce(str(cid), order)
    refunded = {**order, "refunds": [{"id": 59, "total": "-4.00"}]}
    with pytest.raises(WooCommerceReconciliationRequired) as first:
        await u.upsert_order_from_woocommerce(str(cid), refunded)
    await _attention_run(session, cid, [_entry("2106", first.value)])
    with pytest.raises(WooCommerceReconciliationRequired) as second:
        await u.upsert_order_from_woocommerce(str(cid), {
            **refunded, "refunds": [*refunded["refunds"], {"id": 60, "total": "-1.00"}],
        })

    with pytest.raises(HTTPException) as refused:
        await _set_order_reconciled(session, cid, "woocommerce", "2106", first.value.signature, None)
    assert refused.value.status_code == 409
    session.expire_all()
    st = await _state(session, cid, "woocommerce:order:2106")
    assert st.get("woocommerce_reconciled_signature") is None
    assert st["woocommerce_reconciliation_required"] == str(second.value)


@pytest.mark.asyncio
async def test_woocommerce_refund_on_new_order_is_not_issued_or_paid(use_test_session):
    """A paid order that already carries a refund when first seen is imported
    as a draft for a person to reconcile, never issued or paid in full."""
    from celerp_docs.doc_service import WooCommerceReconciliationRequired

    session = use_test_session
    cid = await _seed_company(session, "WooRefundFirstSeen")
    order = {
        **_WOO_PLAIN_ORDER, "id": 2102, "status": "processing",
        "date_paid": "2024-06-02T10:00:00", "refunds": [{"id": 56, "total": "-4.00"}],
    }
    with pytest.raises(WooCommerceReconciliationRequired, match="has a refund"):
        await u.upsert_order_from_woocommerce(str(cid), order)
    session.expire_all()
    st = await _state(session, cid, "woocommerce:order:2102")
    assert not st.get("finalized")
    assert not st.get("payments")


@pytest.mark.asyncio
async def test_woocommerce_reconciled_order_is_left_alone_until_it_changes(use_test_session):
    """Mark reconciled clears the order's note and the import leaves exactly that
    source state alone; Undo puts the note back, and any later change in
    WooCommerce needs a person again."""
    from celerp_connectors.routes import _set_order_reconciled
    from celerp_docs.doc_service import WooCommerceReconciliationRequired

    session = use_test_session
    cid = await _seed_company(session, "WooReconciled")
    order = {**_WOO_PLAIN_ORDER, "id": 2103}
    await u.upsert_order_from_woocommerce(str(cid), order)
    refunded = {**order, "refunds": [{"id": 57, "total": "-4.00"}]}
    with pytest.raises(WooCommerceReconciliationRequired) as first:
        await u.upsert_order_from_woocommerce(str(cid), refunded)
    await _attention_run(session, cid, [_entry("2103", first.value)])

    marked = await _set_order_reconciled(session, cid, "woocommerce", "2103", first.value.signature, None)
    assert marked["entry"]["reconciled"] is True
    session.expire_all()
    st = await _state(session, cid, "woocommerce:order:2103")
    assert st["woocommerce_reconciliation_required"] is None
    assert await u.upsert_order_from_woocommerce(str(cid), refunded) == "noop"

    undone = await _set_order_reconciled(session, cid, "woocommerce", "2103", None, None)
    assert undone["entry"]["reconciled"] is False
    session.expire_all()
    st = await _state(session, cid, "woocommerce:order:2103")
    assert st["woocommerce_reconciliation_required"] == str(first.value)
    with pytest.raises(WooCommerceReconciliationRequired):
        await u.upsert_order_from_woocommerce(str(cid), refunded)

    await _set_order_reconciled(session, cid, "woocommerce", "2103", first.value.signature, None)
    with pytest.raises(WooCommerceReconciliationRequired) as second:
        await u.upsert_order_from_woocommerce(str(cid), {
            **refunded, "refunds": [*refunded["refunds"], {"id": 58, "total": "-1.00"}],
        })
    assert second.value.signature != first.value.signature


@pytest.mark.asyncio
@pytest.mark.parametrize("order_id, entry, signature, status", [
    ("abc", None, "sig", 422),
    ("2104", None, "sig", 404),
    ("2104", {"id": "2104", "reason": "no stock"}, "sig", 409),
    ("2104", {"id": "2104", "reason": "refund", "signature": "current"}, "stale", 409),
])
async def test_mark_reconciled_refusals(use_test_session, order_id, entry, signature, status):
    """Only an order on the list, carrying a change a person reconciles, at the
    state the person reviewed, can be marked."""
    from fastapi import HTTPException

    from celerp_connectors.routes import _set_order_reconciled

    session = use_test_session
    cid = await _seed_company(session, "WooMarkRefused")
    if entry is not None:
        await _attention_run(session, cid, [entry])
    with pytest.raises(HTTPException) as exc:
        await _set_order_reconciled(session, cid, "woocommerce", order_id, signature, None)
    assert exc.value.status_code == status


async def _woo_stocked_product(session, cid, product_id, sku):
    """A WooCommerce-linked catalog product with one available lot."""
    from datetime import datetime, timezone

    from celerp.models.projections import Projection
    from celerp_inventory.services import upsert_external_product

    _, root_id = await upsert_external_product(
        str(cid), platform="woocommerce", product_id=str(product_id), variation_id=None,
        sku=sku, name=f"Product {sku}", link_fields={"manage_stock": True},
    )
    now = datetime.now(timezone.utc)
    session.add(Projection(
        company_id=cid, entity_id=f"item:{sku.lower()}-lot", entity_type="item",
        version=1, created_at=now, updated_at=now,
        state={"sku": sku, "name": f"Product {sku}", "quantity": 4,
               "status": "available", "sell_by": "piece", "lot": True,
               "parent_item_id": root_id, "allow_splitting": True},
    ))
    await session.commit()
    return root_id


def _woo_stocked_order(order_id, product_id, sku, **fields):
    return {
        "id": order_id, "number": str(order_id), "status": "on-hold", "currency": "USD",
        "total": "10.00", "total_tax": "0",
        "line_items": [{
            "product_id": product_id, "variation_id": 0, "sku": sku,
            "name": f"Product {sku}", "quantity": 1, "total": "10.00", "total_tax": "0",
        }],
        "shipping_lines": [], "fee_lines": [],
        **fields,
    }


async def _woo_stock_paused(session, cid, root_id):
    from celerp.models.projections import Projection
    from celerp.connectors.product_links import external_link_for_state

    session.expire_all()
    root = await session.get(
        Projection, {"company_id": cid, "entity_id": root_id}, populate_existing=True,
    )
    return external_link_for_state(root.state or {}, "woocommerce").get("inventory_sync_paused")


@pytest.mark.asyncio
async def test_woocommerce_change_reverted_to_the_reconciled_state_releases_its_hold(use_test_session):
    """A person reconciles a refund, the store changes the order again, then
    the store puts it back exactly as reconciled. The later hold no longer
    applies: the order is reconciled again, stock sync resumes and Undo still
    works."""
    from celerp_connectors.routes import _set_order_reconciled
    from celerp_docs.doc_service import WooCommerceReconciliationRequired

    session = use_test_session
    cid = await _seed_company(session, "WooRevertedChange")
    root_id = await _woo_stocked_product(session, cid, 781, "REVERT-SKU")
    order = _woo_stocked_order(782, 781, "REVERT-SKU")
    assert await u.upsert_order_from_woocommerce(str(cid), order) == "created"
    refunded = {**order, "refunds": [{"id": 70, "total": "-4.00"}]}
    with pytest.raises(WooCommerceReconciliationRequired) as first:
        await u.upsert_order_from_woocommerce(str(cid), refunded)
    await _attention_run(session, cid, [_entry("782", first.value)])
    await _set_order_reconciled(session, cid, "woocommerce", "782", first.value.signature, None)
    assert await _woo_stock_paused(session, cid, root_id) is False

    with pytest.raises(WooCommerceReconciliationRequired):
        await u.upsert_order_from_woocommerce(str(cid), {
            **refunded, "refunds": [*refunded["refunds"], {"id": 71, "total": "-1.00"}],
        })
    assert await _woo_stock_paused(session, cid, root_id) is True

    assert await u.upsert_order_from_woocommerce(str(cid), refunded) == "noop"
    st = await _state(session, cid, "woocommerce:order:782")
    assert st["woocommerce_reconciliation_required"] is None
    assert st["woocommerce_reconciliation_signature"] == first.value.signature
    assert st["woocommerce_reconciled_signature"] == first.value.signature
    assert await _woo_stock_paused(session, cid, root_id) is False

    undone = await _set_order_reconciled(session, cid, "woocommerce", "782", None, None)
    assert undone["entry"]["reconciled"] is False
    assert await _woo_stock_paused(session, cid, root_id) is True


@pytest.mark.asyncio
async def test_woocommerce_order_refunded_when_first_seen_pauses_its_products(use_test_session):
    """An order already refunded the first time Celerp sees it still pauses
    outbound stock for its products until a person reconciles it, and the
    order line records the catalog product without claiming a physical unit."""
    from celerp_docs.doc_service import WooCommerceReconciliationRequired

    session = use_test_session
    cid = await _seed_company(session, "WooRefundedFirstSeen")
    root_id = await _woo_stocked_product(session, cid, 791, "FIRST-SKU")
    order = _woo_stocked_order(
        792, 791, "FIRST-SKU", status="refunded",
        refunds=[{"id": 72, "total": "-10.00"}],
    )
    with pytest.raises(WooCommerceReconciliationRequired):
        await u.upsert_order_from_woocommerce(str(cid), order)
    st = await _state(session, cid, "woocommerce:order:792")
    line = st["line_items"][0]
    assert line.get("catalog_item_id") == root_id
    assert not line.get("item_id")
    assert await _woo_stock_paused(session, cid, root_id) is True


@pytest.mark.asyncio
async def test_woocommerce_order_missing_from_the_store_waits_on_a_person(use_test_session):
    """An imported order WooCommerce no longer returns is held for a person and
    never voided: its products pause, a mark on it stays while the order is
    still missing, and the order restored in the store clears the hold and the
    mark, so a later deletion needs a person again."""
    from celerp_connectors.routes import _set_order_reconciled

    session = use_test_session
    cid = await _seed_company(session, "WooMissingOrder")
    root_id = await _woo_stocked_product(session, cid, 801, "GONE-SKU")
    order = _woo_stocked_order(802, 801, "GONE-SKU")
    assert await u.upsert_order_from_woocommerce(str(cid), order) == "created"
    assert "802" in await u.list_imported_woocommerce_order_ids(str(cid))

    entry = await u.hold_missing_woocommerce_order(str(cid), "802")
    assert entry == {
        "id": "802", "label": "Order 802", "signature": "gone",
        "reason": "WooCommerce Order 802 no longer exists in the store; reconcile it by hand",
    }
    st = await _state(session, cid, "woocommerce:order:802")
    assert st["status"] != "void"
    assert st["woocommerce_reconciliation_required"] == entry["reason"]
    assert await _woo_stock_paused(session, cid, root_id) is True

    await _attention_run(session, cid, [entry])
    await _set_order_reconciled(session, cid, "woocommerce", "802", "gone", None)
    assert await _woo_stock_paused(session, cid, root_id) is False
    assert await u.hold_missing_woocommerce_order(str(cid), "802") == {**entry, "reconciled": True}
    assert await _woo_stock_paused(session, cid, root_id) is False

    await u.upsert_order_from_woocommerce(str(cid), order)
    st = await _state(session, cid, "woocommerce:order:802")
    assert st["woocommerce_reconciliation_required"] is None
    assert st["woocommerce_reconciliation_signature"] is None
    assert st["woocommerce_reconciled_signature"] is None
    assert await _woo_stock_paused(session, cid, root_id) is False
    assert "reconciled" not in await u.hold_missing_woocommerce_order(str(cid), "802")


@pytest.mark.asyncio
async def test_shopify_import_relinks_a_product_after_disconnect(use_test_session):
    """Reconnecting a store and importing again gives the same item back its Shopify link."""
    import httpx
    import respx

    from celerp.connectors.base import ConnectorContext
    from celerp.connectors.shopify import ShopifyConnector
    from celerp.models.projections import Projection
    from celerp.connectors.product_links import external_link_for_state
    from celerp_inventory.services import (
        detach_external_links_for_platform,
        upsert_external_product,
    )

    session = use_test_session
    cid = await _seed_company(session, "ShopifyRelink")
    _, entity_id = await upsert_external_product(
        str(cid), platform="shopify", product_id="1", variation_id="10",
        sku="SHOP-RELINK", name="Widget", sale_price=9.99,
    )
    await detach_external_links_for_platform(session, cid, "shopify")
    await session.commit()

    ctx = ConnectorContext(
        company_id=str(cid), access_token="shpat_test", store_handle="relink-store.myshopify.com",
    )
    with respx.mock:
        respx.post(shopify_graphql_url("relink-store")).mock(
            side_effect=shopify_from_rest(httpx.Response(200, json={"products": [
                {"id": 1, "title": "Widget", "images": [], "variants": [
                    {"id": 10, "sku": "SHOP-RELINK", "title": "Default Title", "price": "9.99"},
                ]},
            ]})))
        result = await ShopifyConnector().sync_products(ctx)

    assert not result.errors
    rows = (await session.execute(
        select(Projection).where(
            Projection.company_id == cid,
            Projection.entity_type == "item",
        ).execution_options(populate_existing=True)
    )).scalars().all()
    assert [row.entity_id for row in rows] == [entity_id]
    link = external_link_for_state(rows[0].state or {}, "shopify")
    assert link["product_id"] == "1"
    assert link["variant_id"] == "10"


@pytest.mark.asyncio
@pytest.mark.usefixtures("inside_execution")
async def test_queued_woocommerce_stock_push_reads_only_that_product(
    use_test_session, monkeypatch
):
    """A queued stock push for one WooCommerce product reads that product's
    rows, not the whole catalog, and still sends the family's sellable stock."""
    import datetime as dt
    from unittest.mock import AsyncMock

    import httpx
    import respx
    from sqlalchemy import event

    from celerp.connectors.base import ConnectorContext
    from celerp.connectors.woocommerce import WooCommerceConnector
    from celerp.models.projections import Projection

    session = use_test_session
    cid = await _seed_company(session, "Pointstock")
    now = dt.datetime.now(dt.timezone.utc)

    def item(entity_id, state):
        session.add(Projection(
            company_id=cid, entity_id=entity_id, entity_type="item",
            state={"status": "available", **state}, version=1, updated_at=now,
        ))

    item("item:shirt", {
        "sku": "SHIRT", "quantity": 2,
        "external_links": {"woocommerce": {"product_id": "10", "manage_stock": True}},
    })
    item("item:shirt-lot", {"sku": "SHIRT", "quantity": 3, "catalog_item_id": "item:shirt"})
    item("item:hat", {
        "sku": "HAT", "quantity": 9,
        "external_links": {"woocommerce": {"product_id": "11", "manage_stock": True}},
    })
    item("item:sock", {"sku": "SOCK", "quantity": 4})
    await session.commit()
    session.expunge_all()

    loaded: list[str] = []

    def on_load(target, _context):
        loaded.append(target.entity_id)

    monkeypatch.setattr(
        "celerp.connectors.upsert.list_items_with_external_id",
        AsyncMock(side_effect=AssertionError("whole catalog loaded")),
    )
    monkeypatch.setattr(
        "celerp.services.outbound_url._resolve_public_addresses",
        AsyncMock(return_value=["93.184.216.34"]),
    )
    ctx = ConnectorContext(
        company_id=str(cid),
        access_token="ck_testkey:cs_testsecret",
        store_handle="https://store.example.com",
    )
    event.listen(Projection, "load", on_load)
    try:
        with respx.mock:
            shirt = respx.put(
                "https://store.example.com/wp-json/wc/v3/products/10"
            ).mock(return_value=httpx.Response(200, json={}))
            result = await WooCommerceConnector().sync_inventory_identity_out(ctx, "10")
    finally:
        event.remove(Projection, "load", on_load)

    assert result.errors is None
    assert result.updated == 1
    assert shirt.calls.last.request.content == b'{"stock_quantity":5}'
    assert set(loaded) == {"item:shirt", "item:shirt-lot"}


@pytest.mark.asyncio
async def test_mark_and_undo_reconciled_through_the_routes(client, use_test_session, monkeypatch):
    """The two attention-list routes reach the shared mark: the order's note
    clears on mark and returns on undo."""
    import secrets

    from jose import jwt
    import celerp.gateway.state as gw_state
    from celerp.config import settings
    from celerp_docs.doc_service import WooCommerceReconciliationRequired

    session = use_test_session
    r = await client.post("/auth/register", json={
        "company_name": "WooRouteMark", "email": f"woo-{uuid.uuid4().hex[:8]}@example.test",
        "name": "Admin", "password": "pwvalid1",
    })
    assert r.status_code == 200, r.text
    token = r.json()["access_token"]
    gateway_token = secrets.token_hex(32)
    monkeypatch.setattr(gw_state, "_session_token", gateway_token, raising=False)
    h = {"Authorization": f"Bearer {token}", "X-Session-Token": gateway_token}
    cid = jwt.decode(token, settings.jwt_secret, algorithms=[settings.jwt_algorithm])["company_id"]

    order = {**_WOO_PLAIN_ORDER, "id": 2190}
    await u.upsert_order_from_woocommerce(cid, order)
    with pytest.raises(WooCommerceReconciliationRequired) as first:
        await u.upsert_order_from_woocommerce(cid, {**order, "refunds": [{"id": 90, "total": "-4.00"}]})
    await _attention_run(session, cid, [_entry("2190", first.value)])

    r = await client.post("/connectors/woocommerce/orders/2190/reconciled", headers=h,
                          json={"signature": first.value.signature})
    assert r.status_code == 200, r.text
    assert r.json()["entry"]["reconciled"] is True
    session.expire_all()
    assert (await _state(session, cid, "woocommerce:order:2190"))["woocommerce_reconciliation_required"] is None

    r = await client.delete("/connectors/woocommerce/orders/2190/reconciled", headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["entry"]["reconciled"] is False
    session.expire_all()
    assert (await _state(session, cid, "woocommerce:order:2190"))["woocommerce_reconciliation_required"] == str(first.value)


@pytest.mark.asyncio
async def test_mark_and_undo_reconciled_for_an_order_of_another_platform(client, use_test_session, monkeypatch):
    """An order a Shopify sync listed for a person (an issued invoice the shop changed) takes
    Mark reconciled and Undo through the same routes: the list holds the mark, a mark for a
    state the order no longer has is refused naming Shopify, and an entry that clears by
    itself (no signature) takes none."""
    import secrets

    from jose import jwt
    import celerp.gateway.state as gw_state
    from celerp.config import settings

    session = use_test_session
    r = await client.post("/auth/register", json={
        "company_name": "ShopRouteMark", "email": f"shop-{uuid.uuid4().hex[:8]}@example.test",
        "name": "Admin", "password": "pwvalid1",
    })
    assert r.status_code == 200, r.text
    token = r.json()["access_token"]
    gateway_token = secrets.token_hex(32)
    monkeypatch.setattr(gw_state, "_session_token", gateway_token, raising=False)
    h = {"Authorization": f"Bearer {token}", "X-Session-Token": gateway_token}
    cid = jwt.decode(token, settings.jwt_secret, algorithms=[settings.jwt_algorithm])["company_id"]
    await _attention_run(session, cid, [
        {"id": "9001", "label": "#9001", "doc_id": "doc:shopify:order:9001", "reason": "refunded",
         "signature": "sig-1"},
        {"id": "9002", "label": "#9002", "doc_id": "doc:shopify:order:9002", "reason": "paid",
         "payment": {"paid": "100", "paid_on": None}},
    ], connector="shopify")
    path = "/connectors/shopify/orders/9001/reconciled"

    r = await client.post(path, headers=h, json={"signature": "sig-0"})
    assert r.status_code == 409 and r.json()["detail"]["message_key"] == "connectors.order_changed", r.text
    assert "Shopify" in r.json()["detail"]["message"], r.text
    r = await client.post(path, headers=h, json={"signature": "sig-1"})
    assert r.status_code == 200 and r.json()["entry"]["reconciled"] is True, r.text
    r = await client.delete(path, headers=h)
    assert r.status_code == 200 and r.json()["entry"]["reconciled"] is False, r.text
    r = await client.post("/connectors/shopify/orders/9002/reconciled", headers=h, json={"signature": "sig-1"})
    assert r.status_code == 409, r.text
    r = await client.post("/connectors/nowhere/orders/9001/reconciled", headers=h, json={"signature": "sig-1"})
    assert r.status_code == 404, r.text


# ── First sync: linking matched products ──────────────────────────────────────

@pytest.mark.asyncio
async def test_sku_match_link_only_keeps_celerp_fields(use_test_session):
    from celerp_inventory.services import upsert_external_product
    from celerp.connectors.product_links import external_link_for_state
    from connector_test_support import item_state

    session = use_test_session
    cid = await _seed_company(session, "LinkKeep")
    await add_item(session, cid, "item:keep", "KEEP-1", name="Celerp name",
                   description="Celerp words", sale_price=10.0)

    outcome, entity_id = await upsert_external_product(
        str(cid), platform="woocommerce", product_id="900", variation_id=None, sku="KEEP-1",
        name="Store name", description="Store words", sale_price=99.0, link_only=True,
    )

    state = await item_state(session, cid, "item:keep")
    assert entity_id == "item:keep" and outcome == "updated"
    assert external_link_for_state(state, "woocommerce")["product_id"] == "900"
    assert (state["name"], state["description"], state["sale_price"]) == (
        "Celerp name", "Celerp words", 10.0)


@pytest.mark.asyncio
async def test_sku_match_taking_store_values_overwrites(use_test_session):
    from celerp_inventory.services import upsert_external_product
    from connector_test_support import item_state

    session = use_test_session
    cid = await _seed_company(session, "LinkTake")
    await add_item(session, cid, "item:take", "TAKE-1", name="Celerp name", sale_price=10.0)

    await upsert_external_product(
        str(cid), platform="woocommerce", product_id="901", variation_id=None, sku="TAKE-1",
        name="Store name", sale_price=99.0, link_only=False,
    )

    state = await item_state(session, cid, "item:take")
    assert (state["name"], state["sale_price"]) == ("Store name", 99.0)


async def _edit(session, cid, entity_id: str, **changes) -> None:
    from celerp.events.engine import emit_event
    from connector_test_support import item_state

    state = await item_state(session, cid, entity_id)
    await emit_event(
        session, company_id=cid, entity_id=entity_id, entity_type="item", event_type="item.updated",
        data={"fields_changed": {k: {"old": state.get(k), "new": v} for k, v in changes.items()}},
        actor_id=None, location_id=None, source="api",
        idempotency_key=f"edit:{entity_id}:{uuid.uuid4()}", metadata_={},
    )
    await session.commit()  # a person's edit is its own request


@pytest.mark.asyncio
async def test_reconcile_does_not_revert_unpushed_celerp_edit(use_test_session):
    from celerp.connectors.base import ExternalImportRecord
    from celerp_inventory.services import upsert_external_product
    from connector_test_support import item_state

    session = use_test_session
    cid = await _seed_company(session, "NoRevert")

    async def pull(**remote):
        record = ExternalImportRecord()
        fields = {"name": "Store v1", "description": "Store words", "sale_price": 20.0, **remote}
        _, entity_id = await upsert_external_product(
            str(cid), platform="woocommerce", product_id="950", variation_id=None, sku="NR-1",
            record=record, **fields)
        return entity_id, record

    entity_id, _ = await pull()
    await _edit(session, cid, entity_id, name="Celerp v2")

    # The store did not change it: the daily pass leaves the Celerp edit alone.
    _, record = await pull()
    assert (await item_state(session, cid, entity_id))["name"] == "Celerp v2"
    assert record.conflicts == []

    # Changed in both: Celerp keeps its value and the conflict waits on a person.
    _, record = await pull(name="Store v3")
    assert (await item_state(session, cid, entity_id))["name"] == "Celerp v2"
    assert record.conflicts == [{"entity_id": entity_id, "fields": {
        "name": {"celerp": "Celerp v2", "remote": "Store v3"}}}]

    # Changed in the store only: applied.
    _, record = await pull(name="Store v3", description="New store words")
    state = await item_state(session, cid, entity_id)
    assert state["description"] == "New store words" and state["name"] == "Celerp v2"
    assert record.conflicts and set(record.conflicts[0]["fields"]) == {"name"}


@pytest.mark.parametrize("keep,name", [("store", "Store v3"), ("celerp", "Celerp v2")])
@pytest.mark.asyncio
async def test_conflict_choice_settles_the_field(use_test_session, client, signed_in_to_cloud, monkeypatch, keep, name):
    """Either choice, made on the settings page, settles the field: the next pull of the
    same store value leaves it."""
    from datetime import datetime, timezone

    from celerp.models.sync_run import SyncRun
    from celerp.connectors.base import ExternalImportRecord
    from celerp.connectors.product_links import external_link_for_state
    from celerp.services.field_fingerprints import HELD_KEY, goes_out
    from celerp_inventory.services import upsert_external_product
    from connector_test_support import connect, item_state

    session = use_test_session
    monkeypatch.setattr("celerp.db.get_session_ctx", await own_sessions_on(session))
    cid = await _seed_company(session, f"Settle{keep}")
    await connect(session, cid, "woocommerce", first_sync="completed")

    async def pull(name):
        record = ExternalImportRecord()
        _, entity_id = await upsert_external_product(
            str(cid), platform="woocommerce", product_id="960", variation_id=None, sku="ST-1",
            name=name, record=record)
        return entity_id, record

    entity_id, _ = await pull("Store v1")
    await _edit(session, cid, entity_id, name="Celerp v2")
    _, record = await pull("Store v3")
    held = external_link_for_state(await item_state(session, cid, entity_id), "woocommerce")
    assert held[HELD_KEY] == ["name"] and not goes_out(held, "name", "Celerp v2")
    entry = {"id": "960", "label": "Store v3", "kind": "conflict", "reason": "both",
             "entity_id": entity_id, "fields": record.conflicts[0]["fields"]}
    now = datetime.now(timezone.utc)
    session.add(SyncRun(company_id=str(cid), connector="woocommerce", entity="products",
                        direction="inbound", started_at=now, finished_at=now, status="success",
                        attention_json=json.dumps([entry])))
    await session.commit()  # the sync's transaction ends before a person resolves the conflict

    user_id = await session.scalar(select(UserCompany.user_id).where(UserCompany.company_id == cid))
    async with ui_signed_in(await make_authed_token(session, str(user_id), str(cid), "owner")) as ui:
        r = await ui.post("/settings/connectors/woocommerce/attention/960/resolve", data={"keep": keep},
                          headers={"HX-Request": "true"})
    assert r.status_code == 200, r.text
    assert 'class="flash' not in r.text, r.text
    session.expire_all()
    assert (await item_state(session, cid, entity_id))["name"] == name
    settled = external_link_for_state(await item_state(session, cid, entity_id), "woocommerce")
    assert not settled.get(HELD_KEY)
    assert goes_out(settled, "name", name) is (keep == "celerp")  # Celerp's kept value goes out
    _, record = await pull("Store v3")
    assert record.conflicts == []
    assert (await item_state(session, cid, entity_id))["name"] == name


@pytest.mark.asyncio
async def test_first_sync_import_is_undoable(real_engine, signed_in_to_cloud, monkeypatch):
    """A first sync records the items it creates as an import batch that Import History
    undoes with their opening stock, and its links can be undone, restoring the values
    it took from the store."""
    from celerp.db import get_session_ctx

    async with get_session_ctx() as session:
        await _first_sync_then_undo(session, monkeypatch)


async def _first_sync_then_undo(session, monkeypatch) -> None:
    from datetime import datetime, timezone
    from unittest.mock import AsyncMock

    import httpx
    import respx

    from celerp.connectors.base import ConnectorContext
    from celerp.connectors.execution import connector_execution, plan_resources
    from celerp.connectors.sync_runner import run_first_sync
    from celerp.connectors.woocommerce import WooCommerceConnector
    from celerp.models.accounting import UserCompany
    from celerp.models.import_batch import ImportBatch
    from celerp.connectors.product_links import external_link_for_state
    from connector_test_support import connect, item_state, ungated_connector_takes

    with ungated_connector_takes("celerp/connectors/sync_runner.py") as ungated:
        monkeypatch.setattr("celerp.connectors.woocommerce.validate_public_base_url",
                            AsyncMock(side_effect=lambda value, **_kw: value.rstrip("/")))
        cid = await _seed_company(session, "FirstUndo")
        user_id = await session.scalar(select(UserCompany.user_id).where(UserCompany.company_id == cid))
        await add_item(session, cid, "item:match", "MATCH-1", name="Celerp name", sale_price=10.0)
        config = await connect(session, cid, "woocommerce",
                               {"products": "inbound", "stock": "off", "orders": "off", "customers": "off"},
                               first_sync="starting")
        batch = ImportBatch(id=uuid.uuid4(), company_id=cid, entity_type="item", filename="WooCommerce first sync",
                            row_count=0, entity_ids=[], idempotency_keys=[], reversible=True)
        config.first_sync.directions = dict(config.entity_directions)
        config.first_sync.batch_id, config.first_sync.match = str(batch.id), "take"
        config.first_sync.started_at = datetime.now(timezone.utc)
        config.first_sync.operation_id = str(uuid.uuid4())
        config.first_sync.undo = {"links": []}
        config.first_sync.reviewed = {"1": "item:match", "2": None}  # as its preview showed the store
        await session.flush()
        session.add(batch)  # after the first-sync record is locked, as starting a first sync does
        await session.commit()
        ctx = ConnectorContext(company_id=str(cid), access_token="ck:cs", store_handle="https://store.example.com")
        monkeypatch.setattr("celerp.connectors.relay_token.fetch_context", AsyncMock(return_value=ctx))

        with respx.mock:
            respx.get("https://store.example.com/wp-json/wc/v3/products").mock(return_value=httpx.Response(
                200, json=[
                    {"id": 1, "sku": "MATCH-1", "name": "Store name", "regular_price": "99.00"},
                    {"id": 2, "sku": "NEW-1", "name": "New in store", "regular_price": "5.00",
                     "manage_stock": True, "stock_quantity": 3,
                     "images": [{"id": 31, "src": "https://cdn.example.com/new.jpg", "name": "new"}]},
                ]))
            respx.get("https://cdn.example.com/new.jpg").mock(return_value=httpx.Response(
                200, content=b"img", headers={"content-type": "image/jpeg"}))
            monkeypatch.setattr("celerp.services.outbound_url.validate_public_base_url",
                                AsyncMock(side_effect=lambda value, **_kw: value))
            monkeypatch.setattr("celerp.services.attachments.store_upload", AsyncMock(return_value={
                "id": "pulled1", "filename": "new", "mime": "image/jpeg", "size": 3,
                "url": f"/static/attachments/{cid}/pulled1.jpg"}))
            async with connector_execution(cid, "woocommerce", "first_sync", plan_resources(
                    WooCommerceConnector(), config.entity_directions)) as ex:
                results = await run_first_sync(WooCommerceConnector(), ex.ctx)

        assert [r.entity for r in results] and all(r.ok for r in results), results
    assert ungated == set()
    await session.refresh(batch)
    created = [e for e in batch.entity_ids]
    assert len(created) == 1 and (await item_state(session, cid, created[0]))["sku"] == "NEW-1"
    assert [f["id"] for f in (await item_state(session, cid, created[0]))["files"]] == ["pulled1"]
    assert (await item_state(session, cid, "item:match"))["name"] == "Store name"

    # The owner undoes both from the settings pages, through the app's own requests.
    await session.commit()
    deleted = AsyncMock()
    monkeypatch.setattr("celerp.services.attachments.delete_stored_file", deleted)
    async with ui_signed_in(await make_authed_token(session, str(user_id), str(cid), "owner")) as ui:
        r = await ui.post(f"/settings/import-history/{batch.id}/undo", headers={"HX-Request": "true"})
        assert r.status_code == 204, r.text
        assert r.headers["HX-Redirect"].endswith("msg=1+undone")
        session.expire_all()
        assert await item_state(session, cid, created[0]) == {}
        deleted.assert_awaited_once_with(str(cid), "pulled1", "image/jpeg")

        r = await ui.post("/settings/connectors/woocommerce/first-sync/undo-links", headers={"HX-Request": "true"})
        assert r.status_code == 200, r.text
        assert 'class="flash' not in r.text, r.text
    session.expire_all()
    state = await item_state(session, cid, "item:match")
    assert not external_link_for_state(state, "woocommerce")
    assert (state["name"], state["sale_price"]) == ("Celerp name", 10.0)


@pytest.mark.asyncio
async def test_syncing_an_item_with_woocommerce_needs_only_inventory_and_keeps_a_held_refund_paused(
        use_test_session, monkeypatch):
    """A refund on the product waits for a person, then the company turns Documents
    off. Turning WooCommerce sync on for the item needs Inventory only: it still links
    the product, and outbound stock stays paused while the refund waits."""
    from sqlalchemy import update

    from celerp.connectors.base import ConnectorContext
    from celerp.connectors.woocommerce import WooCommerceConnector
    from celerp.modules.registry import set_enabled, uses_module
    from celerp_docs.doc_service import WooCommerceReconciliationRequired
    from celerp_inventory.services import set_external_link_state

    session = use_test_session

    monkeypatch.setattr("celerp.modules.boundary.get_session_ctx", await own_sessions_on(session))

    cid = await _seed_company(session, "WooDocsOff")
    root_id = await _woo_stocked_product(session, cid, 791, "DOCSOFF-SKU")
    order = _woo_stocked_order(792, 791, "DOCSOFF-SKU")
    assert await u.upsert_order_from_woocommerce(str(cid), order) == "created"
    with pytest.raises(WooCommerceReconciliationRequired):
        await u.upsert_order_from_woocommerce(str(cid), {**order, "status": "refunded"})
    # A link that lost its pause, so only the refund still waiting can set it again.
    await set_external_link_state(session, cid, root_id, "woocommerce",
                                  link_updates={"inventory_sync_paused": False}, source="connector")
    settings = await session.scalar(select(Company.settings).where(Company.id == cid))
    await session.execute(update(Company).where(Company.id == cid)
                          .values(settings=set_enabled(dict(settings or {}), {"celerp-inventory"})))
    await session.commit()
    assert not uses_module(await session.scalar(select(Company.settings).where(Company.id == cid)),
                           "celerp-docs")

    class _Store:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get(self, url, **kwargs):
            import httpx
            return httpx.Response(200, json={"id": 791, "type": "simple", "sku": "DOCSOFF-SKU", "manage_stock": True},
                                  request=httpx.Request("GET", url))
    monkeypatch.setattr("celerp.connectors.woocommerce._http_client", lambda **_: _Store())

    ctx = ConnectorContext(company_id=str(cid), access_token="ck_x:cs_x", store_handle="https://shop.test")
    assert await WooCommerceConnector().ensure_product_link(ctx, root_id) == root_id
    assert await _woo_stock_paused(session, cid, root_id) is True


# A store sync never moves a linked item onto another sell unit when the move needs the
# item's quantity in the new unit (units.sell_unit_needs_quantity): a store has no quantity
# in a Celerp weight unit. The item keeps its unit, takes the store's other changes, and
# the sync records the unit as a conflict a person resolves.
async def _carat_item_linked_to_the_store(session, cid, platform="woocommerce"):
    from celerp.events.engine import emit_event
    from celerp_inventory.services import upsert_external_product
    _, eid = await upsert_external_product(str(cid), platform=platform, product_id="9001", variation_id=None,
                                           sku="CT-1", name="Ruby", sale_price=100.0)
    st = await session.scalar(text("SELECT state FROM projections WHERE company_id=:c AND entity_id=:e"),
                              {"c": cid, "e": eid})
    await emit_event(session, company_id=cid, entity_id=eid, entity_type="item", event_type="item.updated",
                     data={"fields_changed": {"sell_by": {"old": st.get("sell_by"), "new": "carat"},
                                              "quantity": {"old": st.get("quantity"), "new": 2.5}}},
                     actor_id=None, location_id=None, source="api", idempotency_key=f"ct:{eid}", metadata_={})
    await session.commit()
    return eid


async def _sync(cid, connector, display, **fields):
    from types import SimpleNamespace
    from celerp.connectors.base import SyncEntity, SyncResult
    errors, pending = [], {}
    await u.import_store_product(
        SimpleNamespace(company_id=str(cid)), SimpleNamespace(name=connector, display_name=display),
        key="9001", label="Ruby", result=SyncResult(entity=SyncEntity.PRODUCTS), pending=pending, errors=errors, failed=set(),
        product_id="9001", variation_id=None, sku="CT-1", name="Ruby", **fields)
    return errors, pending


async def _item(session, cid, eid) -> dict:
    session.expire_all()
    return await session.scalar(text("SELECT state FROM projections WHERE company_id=:c AND entity_id=:e"),
                                {"c": cid, "e": eid})


@pytest.mark.asyncio
async def test_a_store_sync_keeps_a_weight_sell_unit_takes_the_price_and_asks_a_person(use_test_session):
    session = use_test_session
    cid = await _seed_company(session, "StoreCarat")
    eid = await _carat_item_linked_to_the_store(session, cid)
    errors, pending = await _sync(cid, "woocommerce", "WooCommerce", sale_price=120.0,
                                  inventory_type="service", sell_by="service")
    st = await _item(session, cid, eid)
    assert errors == []
    assert (st["sell_by"], float(st["quantity"]), float(st["retail_price"])) == ("carat", 2.5, 120.0)
    assert st.get("inventory_type") != "service"
    [entry] = pending.values()
    assert entry["kind"] == "conflict" and entry["fields"] == {"sell_by": {"celerp": "carat", "remote": "service"}}
    assert "Sell Unit" in entry["reason"]


@pytest.mark.asyncio
async def test_a_store_sync_moving_a_weight_item_to_another_weight_unit_is_a_unit_correction(use_test_session):
    """A move between two weight units needs no quantity (units.sell_unit_needs_quantity): the
    store's unit is taken with the numbers kept, and nothing waits on a person."""
    session = use_test_session
    cid = await _seed_company(session, "StoreGram")
    eid = await _carat_item_linked_to_the_store(session, cid)
    errors, pending = await _sync(cid, "woocommerce", "WooCommerce", sale_price=120.0, sell_by="gram")
    st = await _item(session, cid, eid)
    assert (errors, pending) == ([], {})
    assert (st["sell_by"], float(st["quantity"]), float(st["weight"]), st["weight_unit"]) == ("gram", 2.5, 2.5, "gram")


@pytest.mark.asyncio
async def test_keeping_celerps_sell_unit_is_not_asked_again(use_test_session):
    from celerp.services.field_fingerprints import LINK_KEY, fingerprint
    from celerp_inventory.services import set_external_link_state
    session = use_test_session
    cid = await _seed_company(session, "StoreCaratKept")
    eid = await _carat_item_linked_to_the_store(session, cid)
    st = await _item(session, cid, eid)
    # What the conflict's "keep Celerp's" choice stores: the link agrees on the store's value.
    agreed = {**st["external_links"]["woocommerce"][LINK_KEY], "sell_by": fingerprint("service")}
    await set_external_link_state(session, cid, eid, "woocommerce", link_updates={LINK_KEY: agreed})
    await session.commit()
    errors, pending = await _sync(cid, "woocommerce", "WooCommerce", sale_price=130.0,
                                  inventory_type="service", sell_by="service")
    st = await _item(session, cid, eid)
    assert (errors, pending) == ([], {})
    assert (st["sell_by"], float(st["retail_price"])) == ("carat", 130.0)


@pytest.mark.asyncio
async def test_a_shopify_sync_keeps_the_sell_unit_a_person_chose(use_test_session):
    """Shopify has no sell unit: a sync of a linked product takes its price and leaves the
    item's own unit (10 meters never become 10 pieces)."""
    import httpx
    import respx
    from celerp.connectors.base import ConnectorContext
    from celerp.connectors.shopify import ShopifyConnector
    from celerp.events.engine import emit_event
    from celerp_inventory.services import upsert_external_product
    session = use_test_session
    cid = await _seed_company(session, "ShopifyMeter")
    _, eid = await upsert_external_product(str(cid), platform="shopify", product_id="1", variation_id="10",
                                           sku="ROPE-1", name="Rope", sale_price=5.0)
    st = await _item(session, cid, eid)
    await emit_event(session, company_id=cid, entity_id=eid, entity_type="item", event_type="item.updated",
                     data={"fields_changed": {"sell_by": {"old": st.get("sell_by"), "new": "meter"},
                                              "quantity": {"old": st.get("quantity"), "new": 10}}},
                     actor_id=None, location_id=None, source="api", idempotency_key=f"m:{eid}", metadata_={})
    await session.commit()
    ctx = ConnectorContext(company_id=str(cid), access_token="shpat_test", store_handle="meter.myshopify.com")
    with respx.mock:
        respx.post(shopify_graphql_url("meter")).mock(
            side_effect=shopify_from_rest(httpx.Response(200, json={"products": [
                {"id": 1, "title": "Rope", "images": [], "variants": [
                    {"id": 10, "sku": "ROPE-1", "title": "Default Title", "price": "6.00"}]}]})))
        result = await ShopifyConnector().sync_products(ctx)
    st = await _item(session, cid, eid)
    assert not result.errors
    assert (st["sell_by"], float(st["quantity"]), float(st["retail_price"])) == ("meter", 10.0, 6.0)


# -- a store figure past what the books store ---------------------------------------------

async def _item_rows(session, cid) -> list:
    from celerp.models.projections import Projection
    return (await session.execute(select(Projection.state).where(
        Projection.company_id == cid, Projection.entity_type == "item"))).scalars().all()


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["sale_price", "cost_price"])
async def test_an_accounting_item_past_the_ceiling_is_refused_and_nothing_stored(use_test_session, field):
    """A synced item's price or cost past money.MAX_AMOUNT is refused in money's words, on a
    new item and on a re-import of one already brought in, and nothing is stored."""
    from types import SimpleNamespace

    from fastapi import HTTPException

    session = use_test_session
    cid = await _seed_company(session, "SyncCeiling")
    item = SimpleNamespace(sku="BIG-1", name="Big", description=None, sale_price=10.0, quantity=None,
                           cost_price=4.0, idempotency_key="xero:item:big")
    for value in (5e15, "5000000000000000"):
        with pytest.raises(HTTPException) as refused:
            await u.upsert_item(str(cid), SimpleNamespace(**{**vars(item), field: value}))
        assert refused.value.status_code == 422
        assert refused.value.detail["message_key"] == "money.err_amount_too_large"
    assert await _item_rows(session, cid) == []
    assert await u.upsert_item(str(cid), item) == "created"
    before = await _item_rows(session, cid)
    with pytest.raises(HTTPException):
        await u.upsert_item(str(cid), SimpleNamespace(**{**vars(item), field: 5e15}))
    assert await _item_rows(session, cid) == before


@pytest.mark.asyncio
async def test_a_store_product_price_past_the_ceiling_is_refused_and_nothing_stored(use_test_session):
    from fastapi import HTTPException

    from celerp_inventory.services import upsert_external_product

    session = use_test_session
    cid = await _seed_company(session, "StoreCeiling")
    with pytest.raises(HTTPException) as refused:
        await upsert_external_product(str(cid), platform="woocommerce", product_id="77", variation_id=None,
                                      sku="BIG-2", name="Big", sale_price=5e15)
    assert refused.value.detail["message_key"] == "money.err_amount_too_large"
    assert await _item_rows(session, cid) == []
