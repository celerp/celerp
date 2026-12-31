"""A document of a governed type is issued only through the check before issuing: every other
entry point that could leave one issued is refused and the document stays as it was, a shop order
is issued through that check, and an invoice an accounting system issued keeps its number and
date and is never issued a second time."""

from __future__ import annotations

import datetime as dt
import json
import uuid

import pytest
from sqlalchemy import select

from l10n_b_support import zz_company
from l10n_c_support import data_dir, first_location, governed  # noqa: F401 (fixture)
from l10n_compliance_support import zz_modules  # noqa: F401 (fixture)
from migration_support import maker, real_client, real_engine  # noqa: F401 (fixture)
from tax_money_support import contact, doc, get, line, patch_doc, post, sale

pytestmark = pytest.mark.usefixtures("zz_modules", "data_dir")


async def _send_a_draft(client, auth, loc) -> None:
    doc_id = await doc(client, auth, "invoice", [line(100.0)], from_location_id=loc)
    r = await post(client, auth, f"/docs/{doc_id}/send", {"sent_via": "manual"})
    assert r.status_code == 409 and r.json()["detail"]["message_key"] == "compliance.issue_unchecked", r.text
    assert (await get(client, auth, doc_id))["status"] == "draft"


IMPORTED_INVOICE = {"doc_type": "invoice", "status": "final", "ref_id": "IMP-9001", "issue_date": "2026-09-10",
                    "contact_name": "Customer Co", "currency": "USD", "total": 100.0, "line_items": [line(100.0)]}
# What an invoice sent to the authority also needs: its customer's country. One already reported is
# recorded without it, as no file is made of it.
ANSWERS = {"reported": {}, "report": {"contact_billing_address": "2 Fixture Road, Paris, France"}}


async def _import_single(client, auth, doc_id: str, data: dict):
    return await post(client, auth, "/docs/import", {
        "entity_id": doc_id, "event_type": "doc.created", "source": "import",
        "idempotency_key": uuid.uuid4().hex, "data": data})


async def _import_batch(client, auth, doc_id: str, data: dict):
    return await post(client, auth, "/docs/import/batch", {"records": [{
        "entity_id": doc_id, "event_type": "doc.created", "source": "import",
        "idempotency_key": uuid.uuid4().hex, "data": data}]})


IMPORTS = {"single": _import_single, "batch": _import_batch}

SHOPIFY_ORDER = {"id": 9001, "name": "#9001", "financial_status": "pending", "currency": "USD",
                 "total_price": "100.00", "line_items": [{"title": "Service", "quantity": 1, "price": "100.00"}]}
QUICKBOOKS_INVOICE = {
    "Id": "qb-9001", "DocNumber": "QB-9001", "TxnDate": "2026-09-10", "TotalAmt": 100, "Balance": 100, "CurrencyRef": {"value": "USD"},
    "Line": [{"DetailType": "SalesItemLineDetail", "Amount": 100, "Description": "Service",
              "SalesItemLineDetail": {"Qty": 1, "UnitPrice": 100}}]}
XERO_INVOICE = {
    "InvoiceID": "xero-9001", "Type": "ACCREC", "InvoiceNumber": "XR-9001", "Status": "AUTHORISED",
    "DateString": "2026-09-10T00:00:00",
    "Total": 100, "AmountDue": 100, "CurrencyCode": "USD", "Contact": {"ContactID": "c-1"},
    "LineItems": [{"Description": "Service", "Quantity": 1.0, "UnitAmount": 100.0, "LineAmount": 100.0}]}


def _shopify_node(order: dict) -> dict:
    """``order`` as the Shopify Admin GraphQL Order node the connector reads. Each settlement
    figure the order leaves out is the one a store states with the others: nothing owing once
    paid, else the total; received, the total less what is owing; nothing refunded."""
    from decimal import Decimal
    money = (lambda amount: None if amount is None else {"shopMoney": {"amount": amount, "currencyCode": order["currency"]}})
    total = order["total_price"]
    owing = order.get("total_outstanding", "0.00" if order["financial_status"] == "paid" else total)
    received = order.get("total_received", str(Decimal(total) - Decimal(owing)))
    paid_on = order.get("paid_on")
    return {
        "id": f"gid://shopify/Order/{order['id']}", "legacyResourceId": str(order["id"]), "name": order["name"],
        "displayFinancialStatus": order["financial_status"].upper(), "currencyCode": order["currency"],
        "totalPriceSet": money(total), "totalOutstandingSet": money(owing),
        "currentTotalPriceSet": money(order.get("current_total_price", total)),
        "totalReceivedSet": money(received), "totalRefundedSet": money(order.get("total_refunded", "0.00")),
        "cancelledAt": order.get("cancelled_at"),
        "transactions": [{"kind": "SALE", "status": "SUCCESS", "processedAt": paid_on}] if paid_on else [],
        "refunds": [{"legacyResourceId": str(r["id"])} for r in order.get("refunds") or []],
        "taxesIncluded": bool(order.get("taxes_included")), "totalTaxSet": money(order.get("total_tax")),
        "shippingLines": {"nodes": [{"title": sl["title"], "discountedPriceSet": money(sl["discounted_price"]),
                                     "taxLines": [{"priceSet": money(t["price"])} for t in sl.get("tax_lines", [])]}
                                    for sl in order.get("shipping_lines", [])], "pageInfo": {"hasNextPage": False}},
        "lineItems": {"nodes": [{"title": li["title"], "quantity": li["quantity"],
                                 "originalUnitPriceSet": money(li["price"]),
                                 "discountAllocations": [{"allocatedAmountSet": money(d["amount"])}
                                                         for d in li.get("discount_allocations", [])],
                                 "taxLines": [{"priceSet": money(t["price"])} for t in li.get("tax_lines", [])]}
                                for li in order["line_items"]],
                      "pageInfo": {"hasNextPage": False}}}


async def _sync_orders(monkeypatch, auth, platform: str, records: list[dict], attention: list[dict] | None = None):
    """One orders sync of ``platform`` whose store answers ``records``; ``attention`` is the list
    the run before it left."""
    from celerp.connectors import quickbooks, shopify, xero
    from celerp.connectors.base import ConnectorContext

    async def answer(*args, **kwargs):
        return [_shopify_node(r) for r in records] if platform == "shopify" else records

    connector = {"shopify": shopify.ShopifyConnector, "quickbooks": quickbooks.QuickBooksConnector,
                 "xero": xero.XeroConnector}[platform]()
    if platform == "quickbooks":
        monkeypatch.setattr(quickbooks, "_query", answer)
    else:
        monkeypatch.setattr(connector, "_read_all" if platform == "shopify" else "_paginate", answer)
    return await connector.sync_orders(
        ConnectorContext(company_id=str(auth["company_id"]), access_token="t", store_handle="store"),
        attention=attention)


async def _docs(engine, auth) -> list[dict]:
    from celerp.models.projections import Projection
    async with maker(engine)() as s:
        rows = (await s.execute(select(Projection).where(
            Projection.company_id == auth["company_id"], Projection.entity_type == "doc"))).scalars().all()
    return [r.state | {"entity_id": r.entity_id} for r in rows
            if r.state.get("doc_type") in ("invoice", "credit_note")]


async def _operations(engine, auth) -> int:
    from sqlalchemy import func

    from celerp.models.compliance import StatutoryOperationRow
    async with maker(engine)() as s:
        return (await s.execute(select(func.count()).select_from(StatutoryOperationRow).where(
            StatutoryOperationRow.company_id == auth["company_id"]))).scalar_one()


async def _governed_company(client, engine) -> dict:
    async with maker(engine)() as s:
        auth = await zz_company(client, s, "zzPH")
    await governed(client, auth, "zzPH")
    # A shop sale is issued in the owner's name, and every company has one.
    from sqlalchemy import update

    from celerp.models.accounting import UserCompany
    async with maker(engine)() as s:
        made = await s.execute(update(UserCompany).where(UserCompany.company_id == auth["company_id"])
                               .values(role="owner"))
        await s.commit()
    assert made.rowcount == 1
    return auth


async def _customer_added(client, engine, auth) -> None:
    """A person adds a customer to the one synced draft: the platform's record names none, and
    every e-invoice a governed issue sends names its buyer."""
    [draft] = await _docs(engine, auth)
    cid = await contact(client, auth, "Customer Co", "customer")
    assert (await patch_doc(client, auth, draft["entity_id"], "contact_id", cid)).status_code == 200


async def _shop_order_issued(client, engine, monkeypatch, auth) -> None:
    """SHOPIFY_ORDER synced into the governed company: the first run keeps it a draft listed as
    waiting for its customer, with nothing opened for the authority; once a person adds the
    customer, the next run issues it."""
    first = await _sync_orders(monkeypatch, auth, "shopify", [SHOPIFY_ORDER])
    [waiting] = first.attention
    assert first.errors is None, first
    assert waiting["reason"]["message_key"] == "exchange.err_no_customer", waiting
    [draft] = await _docs(engine, auth)
    assert draft["status"] == "draft" and not draft.get("legal_facts") and await _operations(engine, auth) == 0
    await _customer_added(client, engine, auth)
    issued = await _sync_orders(monkeypatch, auth, "shopify", [SHOPIFY_ORDER])
    assert issued.errors is None and issued.attention == [], issued


def _unchecked(docs: list[dict]) -> list[tuple]:
    return [(d["entity_id"], d.get("status")) for d in docs
            if d.get("status") not in ("draft", "void") and not d.get("legal_facts")]


@pytest.mark.asyncio
async def test_governed_type_is_issued_only_through_the_check_before_issuing(real_client, real_engine):
    """Sending a draft leaves no invoice issued in a governed company: it is refused."""
    auth = await _governed_company(real_client, real_engine)
    await _send_a_draft(real_client, auth, await first_location(real_client, auth))
    assert _unchecked(await _docs(real_engine, auth)) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("way", ["reported", "report"])
@pytest.mark.parametrize("door", sorted(IMPORTS))
async def test_invoice_issued_before_it_is_imported_is_never_issued_again(real_client, real_engine, door, way):
    """An issued invoice in an import file arrives with its own number and date and is held,
    with nothing opened for the authority, until a person says where it stands, as one an
    accounting system issued is. Issue, which would number and date it anew, is refused."""
    auth = await _governed_company(real_client, real_engine)
    loc = await first_location(real_client, auth)
    doc_id = f"doc:{uuid.uuid4().hex[:8]}"
    r = await IMPORTS[door](real_client, auth, doc_id, IMPORTED_INVOICE | ANSWERS[way] | {"from_location_id": loc})
    assert r.status_code in (200, 201) and not r.json().get("errors"), r.text
    [invoice] = await _docs(real_engine, auth)
    assert (invoice["entity_id"], invoice["status"], invoice["ref_id"], invoice.get("issue_date"),
            invoice.get("issued_in")) == (doc_id, "draft", "IMP-9001", "2026-09-10", "import"), invoice
    assert not invoice.get("legal_facts") and await _operations(real_engine, auth) == 0

    url = f"/docs/{doc_id}/finalize"
    r = await post(real_client, auth, url)
    assert r.status_code == 409 and r.json()["detail"]["message_key"] == "compliance.issue_issued_before_import", r.text
    assert await _docs(real_engine, auth) == [invoice] and await _operations(real_engine, auth) == 0

    r = await post(real_client, auth, url, {"provenance": way, "authority_reference": "AUTH-77"})
    assert r.status_code == 200, r.text
    if way == "report":
        assert await _operations(real_engine, auth) == 1 and r.json().get("issuing"), r.text
        from celerp.compliance.scheduler import send_due
        await send_due(dt.datetime.now(dt.timezone.utc))
    [final] = await _docs(real_engine, auth)
    assert (final["status"] != "draft", final["ref_id"], final["issue_date"], final["legal_facts"]["number"]) == (
        True, "IMP-9001", "2026-09-10", "IMP-9001"), final
    if way == "reported":
        assert await _operations(real_engine, auth) == 0
        assert (final["legal_facts"]["reported_in"], final["legal_facts"]["authority"]) == (
            "import", {"reference": "AUTH-77"}), final
    else:
        assert "reported_in" not in final["legal_facts"], final
    assert _unchecked(await _docs(real_engine, auth)) == []


async def _journal_entries(engine, auth, doc_id: str) -> list[str]:
    """The journal entries booked for the document, by their id."""
    from celerp.models.projections import Projection
    async with maker(engine)() as s:
        return sorted((await s.execute(select(Projection.entity_id).where(
            Projection.company_id == auth["company_id"], Projection.entity_type == "journal_entry",
            Projection.entity_id.startswith(f"je:auto:{doc_id}:", autoescape=True)))).scalars())


async def _receivables_in_opening(client, auth) -> str:
    """What the opening balance tie-out expects the imported documents to leave receivable."""
    r = await client.patch("/companies/me/books", headers=auth["headers"], json={"opening_balance_date": "2026-09-30"})
    assert r.status_code == 200, r.text
    r = await client.get("/accounting/opening-tie-out", headers=auth["headers"])
    assert r.status_code == 200, r.text
    return next(c for c in r.json()["checks"] if c["key"] == "receivables")["expected"]


@pytest.mark.asyncio
@pytest.mark.parametrize("way", ["reported", "report"])
@pytest.mark.parametrize("treatment,booked", [("opening_balances", 0), ("record_now", 1), (None, 1)])
async def test_held_import_books_what_the_person_chose_for_it(real_client, real_engine, treatment, booked, way):
    """How an issued invoice or credit note enters the books is chosen once, at import, and holds
    while it waits as a draft: one the opening balances already hold books nothing when a person
    says where it stands with the authority, and one recorded now is booked then, once."""
    auth = await _governed_company(real_client, real_engine)
    loc = await first_location(real_client, auth)
    chosen = {"import_treatment": treatment} if treatment else {}
    invoice_id, note_id = (f"doc:{uuid.uuid4().hex[:8]}" for _ in range(2))
    for doc_id, data in ((invoice_id, IMPORTED_INVOICE | {"amount_outstanding": 100.0}),
                         (note_id, IMPORTED_INVOICE | {"doc_type": "credit_note", "ref_id": "IMP-CN-9001",
                                                       "total": 40.0, "amount_outstanding": 40.0,
                                                       "line_items": [line(40.0)], "original_doc_id": invoice_id})):
        r = await _import_single(real_client, auth, doc_id, data | chosen | ANSWERS[way] | {"from_location_id": loc})
        assert r.status_code in (200, 201), r.text
        held = next(d for d in await _docs(real_engine, auth) if d["entity_id"] == doc_id)
        assert (held["status"], held.get("issued_in"), held.get("import_treatment")) == ("draft", "import", treatment), held
        assert await _journal_entries(real_engine, auth, doc_id) == []
        r = await post(real_client, auth, f"/docs/{doc_id}/finalize", {"provenance": way})
        assert r.status_code == 200, r.text
        if way == "report":
            await _accept()
        final = next(d for d in await _docs(real_engine, auth) if d["entity_id"] == doc_id)
        assert final["status"] != "draft" and final["legal_facts"], final
        assert len(await _journal_entries(real_engine, auth, doc_id)) == booked, (doc_id, treatment)
    if treatment == "opening_balances":
        assert await _receivables_in_opening(real_client, auth) == "60.00"


@pytest.mark.asyncio
@pytest.mark.parametrize("company", ["no obligation", "reported", "report"])
@pytest.mark.parametrize("treatment", ["opening_balances", "record_now"])
@pytest.mark.parametrize("invoice_open,note_open,credited,statuses", [
    (60.0, 0.0, 40.0, ("partial", "paid")),   # the credit note settled 40 of the invoice and has nothing left
    (70.0, 10.0, 30.0, ("partial", "partial")),  # it settled 30 and keeps 10 open as the customer's credit
    (100.0, 40.0, 0.0, ("final", "final")),    # it settled nothing: both stay open in full
])
async def test_imported_credit_note_settles_what_the_file_records_once(
        real_client, real_engine, company, treatment, invoice_open, note_open, credited, statuses):
    """What an imported issued credit note settled on its invoice is recorded once, as the file
    gives it, whether or not a tax authority obligation held the two as drafts first: nothing
    while they are held, and what the file says once a person has said where each stands with
    the authority, the same as in a company under no obligation."""
    if company == "no obligation":
        async with maker(real_engine)() as s:
            auth = await zz_company(real_client, s, "zzPH")
    else:
        auth = await _governed_company(real_client, real_engine)
    loc = await first_location(real_client, auth)
    invoice_id, note_id = (f"doc:{uuid.uuid4().hex[:8]}" for _ in range(2))

    async def stands() -> tuple:
        docs = {d["entity_id"]: d for d in await _docs(real_engine, auth)}
        return tuple((d.get("status"), float(d.get("credited") or 0), float(d.get("amount_outstanding") or 0))
                     for d in (docs[invoice_id], docs[note_id]))

    for doc_id, data in ((invoice_id, IMPORTED_INVOICE | {"amount_outstanding": invoice_open}),
                         (note_id, IMPORTED_INVOICE | {"doc_type": "credit_note", "ref_id": "IMP-CN-9002",
                                                       "total": 40.0, "amount_outstanding": note_open,
                                                       "line_items": [line(40.0)], "original_doc_id": invoice_id})):
        r = await _import_single(real_client, auth, doc_id, data | ANSWERS.get(company, {}) | {
            "import_treatment": treatment, "from_location_id": loc})
        assert r.status_code in (200, 201), r.text
        if company == "no obligation":
            continue
        held = {d["entity_id"]: d for d in await _docs(real_engine, auth)}
        assert (held[doc_id]["status"], float(held[doc_id].get("credited") or 0)) == ("draft", 0.0), held[doc_id]
        assert float(held[invoice_id].get("credited") or 0) == 0.0, held[invoice_id]
        r = await post(real_client, auth, f"/docs/{doc_id}/finalize", {"provenance": company})
        assert r.status_code == 200, r.text
        if company == "report":
            await _accept()
    assert await stands() == ((statuses[0], credited, invoice_open), (statuses[1], credited, note_open))
    booked = 1 if treatment == "record_now" else 0
    assert [len(await _journal_entries(real_engine, auth, d)) for d in (invoice_id, note_id)] == [booked, booked]
    r = await post(real_client, auth, f"/docs/{note_id}/void", {"reason": "entered twice"})
    if company == "reported":
        # The authority has it under a report Celerp did not send, so it is not voided here.
        assert r.status_code == 409 and r.json()["detail"]["message_key"] == "compliance.issue_issued", r.text
        assert await stands() == ((statuses[0], credited, invoice_open), (statuses[1], credited, note_open))
        return
    assert r.status_code == 200, r.text
    if company == "report":
        await _accept()
    # Voiding the credit note puts back what it settled, and only that.
    invoice, note = await stands()
    assert (note[0], invoice[1:]) == ("void", (0.0, invoice_open + credited))


@pytest.mark.asyncio
async def test_imported_issued_invoice_that_says_it_was_paid_is_refused_whole(real_client, real_engine):
    """A held invoice holds no payment, so one the file says was paid is refused with the way
    to bring it in, and nothing of it is written."""
    auth = await _governed_company(real_client, real_engine)
    loc = await first_location(real_client, auth)
    r = await _import_single(real_client, auth, f"doc:{uuid.uuid4().hex[:8]}", IMPORTED_INVOICE | {
        "from_location_id": loc, "status": "partial", "amount_paid": 40.0})
    assert r.status_code == 422 and r.json()["detail"]["message_key"] == "doc_import.settlement_held", r.text
    assert await _docs(real_engine, auth) == []


@pytest.mark.asyncio
async def test_shop_order_in_a_governed_company_is_issued_through_the_check(real_client, real_engine, monkeypatch):
    """A Shopify order arrives as a draft and is issued the way Issue does it: the invoice carries
    its legal facts with a number of the governed series, its operation is opened for the
    authority, and the run reports no error and nothing waiting, also when the order comes again."""
    auth = await _governed_company(real_client, real_engine)
    await _shop_order_issued(real_client, real_engine, monkeypatch, auth)
    [invoice] = await _docs(real_engine, auth)
    assert invoice["legal_facts"]["number"] not in (None, "", SHOPIFY_ORDER["name"]), invoice
    assert await _operations(real_engine, auth) == 1
    assert _unchecked([invoice]) == []

    again = await _sync_orders(monkeypatch, auth, "shopify", [SHOPIFY_ORDER])
    assert again.errors is None and again.attention == [] and again.skipped == 1, again
    assert [d["legal_facts"] for d in await _docs(real_engine, auth)] == [invoice["legal_facts"]]
    assert await _operations(real_engine, auth) == 1


async def _accept() -> None:
    """The tax authority answers every invoice it was sent: accepted."""
    from celerp.compliance.scheduler import send_due
    await send_due(dt.datetime.now(dt.timezone.utc))


async def _payments(engine, auth, entity_id: str) -> list[float]:
    from celerp.models.ledger import LedgerEntry
    async with maker(engine)() as s:
        rows = (await s.execute(select(LedgerEntry).where(
            LedgerEntry.company_id == auth["company_id"], LedgerEntry.entity_id == entity_id,
            LedgerEntry.event_type == "doc.payment.received").order_by(LedgerEntry.id))).scalars().all()
    return [float(r.data["amount"]) for r in rows]


async def _issued_shop_invoice(client, engine, monkeypatch, when: str) -> tuple[dict, dict]:
    """A governed company and its invoice of SHOPIFY_ORDER, sent to the authority (``before``
    its answer) or accepted (``after``)."""
    auth = await _governed_company(client, engine)
    await _shop_order_issued(client, engine, monkeypatch, auth)
    if when == "after":
        await _accept()
    [invoice] = await _docs(engine, auth)
    assert bool(invoice["legal_facts"].get("issuing")) == (when == "before"), invoice
    return auth, invoice


def _as_issued(doc: dict) -> tuple:
    return doc["legal_facts"]["number"], doc["total"], doc["currency"], [
        (li["name"], li["quantity"], li["unit_price"]) for li in doc["line_items"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("when", ["before", "after"])
async def test_payment_in_the_shop_is_recorded_on_the_issued_invoice(real_client, real_engine, monkeypatch, when):
    """The shop reports the order paid. On an accepted invoice the payment is recorded once, as a
    payment, and the invoice stays as issued. While the authority has yet to answer, the run
    lists the order as waiting, and a later run records the payment once the answer is in, also
    a run that does not read the order again."""
    auth, invoice = await _issued_shop_invoice(real_client, real_engine, monkeypatch, when)
    paid = SHOPIFY_ORDER | {"financial_status": "paid"}
    run = await _sync_orders(monkeypatch, auth, "shopify", [paid])
    if when == "before":
        [waiting] = run.attention
        assert (waiting["id"], waiting["doc_id"]) == ("9001", invoice["entity_id"]), waiting
        assert waiting["reason"]["message_key"] == "connectors.attention_payment_waits", waiting
        assert run.errors is None and await _payments(real_engine, auth, invoice["entity_id"]) == []
        await _accept()
        run = await _sync_orders(monkeypatch, auth, "shopify", [], attention=run.attention)
    assert run.errors is None and run.attention == [], run
    assert await _payments(real_engine, auth, invoice["entity_id"]) == [100.0]
    [final] = await _docs(real_engine, auth)
    assert float(final["amount_outstanding"]) == 0 and _as_issued(final) == _as_issued(invoice), final

    again = await _sync_orders(monkeypatch, auth, "shopify", [paid])
    assert again.errors is None and again.attention == [], again
    assert await _payments(real_engine, auth, invoice["entity_id"]) == [100.0]


@pytest.mark.asyncio
async def test_part_payment_in_the_shop_then_the_rest_are_two_payments(real_client, real_engine, monkeypatch):
    """The shop reports 40 of 100 paid, then the rest: each is recorded once, for its amount."""
    auth, invoice = await _issued_shop_invoice(real_client, real_engine, monkeypatch, "after")
    part = SHOPIFY_ORDER | {"financial_status": "partially_paid", "total_outstanding": "60.00"}
    for _ in range(2):
        run = await _sync_orders(monkeypatch, auth, "shopify", [part])
        assert run.errors is None and run.attention == [], run
        assert await _payments(real_engine, auth, invoice["entity_id"]) == [40.0]
    [owed] = await _docs(real_engine, auth)
    assert float(owed["amount_outstanding"]) == 60.0, owed
    run = await _sync_orders(monkeypatch, auth, "shopify", [SHOPIFY_ORDER | {"financial_status": "paid"}])
    assert run.errors is None and run.attention == [], run
    assert await _payments(real_engine, auth, invoice["entity_id"]) == [40.0, 60.0]


async def _payment_days(engine, auth, entity_id: str) -> list[str]:
    from celerp.models.ledger import LedgerEntry
    async with maker(engine)() as s:
        rows = (await s.execute(select(LedgerEntry).where(
            LedgerEntry.company_id == auth["company_id"], LedgerEntry.entity_id == entity_id,
            LedgerEntry.event_type == "doc.payment.received").order_by(LedgerEntry.id))).scalars().all()
    return [str(r.data.get("payment_date")) for r in rows]


@pytest.mark.asyncio
async def test_a_paid_shop_order_is_issued_and_paid_in_the_same_run(real_client, real_engine, monkeypatch):
    """A Shopify order already paid in the shop is issued owing nothing: the run that issues it
    also records the payment, on the day the shop took it, once the authority has answered, also
    when no later run reads the order again; the order coming again records nothing more."""
    auth = await _governed_company(real_client, real_engine)
    paid = SHOPIFY_ORDER | {"financial_status": "paid", "paid_on": "2026-11-09T03:00:00Z"}
    first = await _sync_orders(monkeypatch, auth, "shopify", [paid])
    assert [w["reason"]["message_key"] for w in first.attention] == ["exchange.err_no_customer"], first
    await _customer_added(real_client, real_engine, auth)
    issuing = await _sync_orders(monkeypatch, auth, "shopify", [paid])
    [waiting] = issuing.attention
    assert issuing.errors is None and waiting["reason"]["message_key"] == "connectors.attention_payment_waits"
    [invoice] = await _docs(real_engine, auth)
    assert invoice["legal_facts"]["number"] and await _payments(real_engine, auth, invoice["entity_id"]) == []
    await _accept()
    run = await _sync_orders(monkeypatch, auth, "shopify", [], attention=issuing.attention)
    assert run.errors is None and run.attention == [], run
    assert await _payments(real_engine, auth, invoice["entity_id"]) == [100.0]
    assert await _payment_days(real_engine, auth, invoice["entity_id"]) == ["2026-11-09"]
    [final] = await _docs(real_engine, auth)
    assert float(final["amount_outstanding"]) == 0 and _as_issued(final) == _as_issued(invoice), final
    again = await _sync_orders(monkeypatch, auth, "shopify", [paid])
    assert again.errors is None and again.attention == [], again
    assert await _payments(real_engine, auth, invoice["entity_id"]) == [100.0]


BEFORE_ISSUE = {
    "refund": SHOPIFY_ORDER | {"financial_status": "refunded", "refunds": [{"id": 1}], "total_received": "100.00",
                               "total_refunded": "100.00", "current_total_price": "0.00", "total_outstanding": "0.00"},
    "cancel": SHOPIFY_ORDER | {"financial_status": "voided", "cancelled_at": "2026-11-09T03:00:00Z",
                               "current_total_price": "0.00", "total_outstanding": "0.00", "total_received": "0.00"},
    "edit": SHOPIFY_ORDER | {"current_total_price": "120.00", "total_outstanding": "120.00", "total_received": "0.00"},
    "unbalanced": SHOPIFY_ORDER | {"financial_status": "partially_paid", "total_received": "60.00",
                                   "total_outstanding": "30.00"},
    "overpaid": SHOPIFY_ORDER | {"financial_status": "paid", "total_received": "120.00", "total_outstanding": "0.00"},
    "not itemized": SHOPIFY_ORDER | {"total_price": "103.00"},
}


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", sorted(BEFORE_ISSUE))
async def test_an_order_refunded_cancelled_or_changed_before_issue_stays_a_draft(
        real_client, real_engine, monkeypatch, kind):
    """An order the shop refunded, cancelled or edited before Celerp issued its invoice, or whose
    figures do not add up to a plain sale, is never issued as if it were one: it stays a draft
    the run lists with what to do, nothing goes to the authority, no payment is inferred, and the
    other orders of the run are issued as usual."""
    auth = await _governed_company(real_client, real_engine)
    plain = SHOPIFY_ORDER | {"id": 9002, "name": "#9002"}
    first = await _sync_orders(monkeypatch, auth, "shopify", [BEFORE_ISSUE[kind], plain])
    assert first.errors is None, first
    await _customer_added_to_each(real_client, real_engine, auth)
    run = await _sync_orders(monkeypatch, auth, "shopify", [BEFORE_ISSUE[kind], plain])
    assert run.errors is None, run
    [held] = run.attention
    assert (held["id"], held["reason"]["message_key"]) == ("9001", "connectors.attention_changed_before_issue")
    docs = {d["entity_id"]: d for d in await _docs(real_engine, auth)}
    assert docs[held["doc_id"]]["status"] == "draft" and not docs[held["doc_id"]].get("legal_facts")
    assert await _payments(real_engine, auth, held["doc_id"]) == []
    assert await _operations(real_engine, auth) == 1  # the plain order only


SHOP_ORDER_PARTS = SHOPIFY_ORDER | {
    "total_price": "95.00", "shipping_lines": [{"title": "Post", "discounted_price": "5.00"}],
    "line_items": [{"title": "Mug", "quantity": 2, "price": "50.00", "discount_allocations": [{"amount": "10.00"}]}]}


@pytest.mark.asyncio
async def test_a_shop_order_with_discount_and_shipping_is_issued_as_charged(real_client, real_engine, monkeypatch):
    """A Shopify order with a discount and shipping is issued under the obligation the way the
    shop charged it: the line after its discount and the shipping add up to the order total,
    which is what the invoice owes, and nothing waits for a person."""
    auth = await _governed_company(real_client, real_engine)
    first = await _sync_orders(monkeypatch, auth, "shopify", [SHOP_ORDER_PARTS])
    assert first.errors is None, first
    await _customer_added(real_client, real_engine, auth)
    run = await _sync_orders(monkeypatch, auth, "shopify", [SHOP_ORDER_PARTS])
    assert run.errors is None and run.attention == [], run
    [invoice] = await _docs(real_engine, auth)
    assert invoice["legal_facts"]["number"], invoice
    assert [(li["name"], li["quantity"], li["unit_price"]) for li in invoice["line_items"]] == [("Mug", 2.0, 45.0)]
    assert (invoice["shipping"], invoice["total"]) == (5.0, 95.0), invoice
    assert float(invoice["amount_outstanding"]) == 95.0


@pytest.mark.asyncio
async def test_a_shop_order_with_tax_but_no_tax_breakdown_waits_as_a_draft(real_client, real_engine, monkeypatch):
    """A Shopify order charging tax arrives with the tax the shop charged, but the shop does not
    say which of the company's taxes it is, so the e-invoice cannot break it down: the draft
    waits on the run's list with the authority's own reason and where to fix it, nothing is
    sent to the authority, and the other orders of the run are issued as usual."""
    auth = await _governed_company(real_client, real_engine)
    taxed = SHOP_ORDER_PARTS | {"total_price": "100.00", "total_tax": "5.00"}
    plain = SHOPIFY_ORDER | {"id": 9002, "name": "#9002"}
    await _sync_orders(monkeypatch, auth, "shopify", [taxed, plain])
    await _customer_added_to_each(real_client, real_engine, auth)
    run = await _sync_orders(monkeypatch, auth, "shopify", [taxed, plain])
    assert run.errors is None, run
    [held] = run.attention
    assert (held["id"], held["reason"]["message_key"]) == ("9001", "exchange.err_unexportable"), held
    draft = {d["entity_id"]: d for d in await _docs(real_engine, auth)}[held["doc_id"]]
    assert draft["status"] == "draft" and (draft["tax"], draft["total"]) == (5.0, 100.0), draft
    assert await _operations(real_engine, auth) == 1  # the plain order only


async def _customer_added_to_each(client, engine, auth) -> None:
    cid = await contact(client, auth, "Customer Co", "customer")
    for draft in await _docs(engine, auth):
        assert (await patch_doc(client, auth, draft["entity_id"], "contact_id", cid)).status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("figures", [
    {"financial_status": "partially_paid", "total_received": "60.00", "total_outstanding": "30.00"},
    {"financial_status": "paid", "total_received": "120.00", "total_outstanding": "0.00"},
    {"financial_status": "paid", "total_received": "100.00", "total_outstanding": "0.00",
     "current_total_price": "80.00"},
])
async def test_figures_that_do_not_add_up_on_an_issued_invoice_wait_for_a_person(
        real_client, real_engine, monkeypatch, figures):
    """What the shop says it received is the payment only when its figures reconcile with the
    issued invoice (total less received is what is owing, with no edit): otherwise nothing is
    recorded and the order waits for a person, never a payment guessed from what is owing."""
    auth, invoice = await _issued_shop_invoice(real_client, real_engine, monkeypatch, "after")
    run = await _sync_orders(monkeypatch, auth, "shopify", [SHOPIFY_ORDER | figures])
    [held] = run.attention
    assert run.errors is None and held["reason"]["message_key"] == "connectors.attention_issued_changed", run
    assert await _payments(real_engine, auth, invoice["entity_id"]) == []


@pytest.mark.asyncio
async def test_a_shop_record_without_settlement_figures_records_no_payment(real_client, real_engine, monkeypatch):
    """A record saying paid without the store's figures (the shape older callers send) proves no
    payment: the issued invoice keeps its balance and nothing is booked from the word paid."""
    from celerp_docs import doc_service

    auth, invoice = await _issued_shop_invoice(real_client, real_engine, monkeypatch, "after")
    told = SHOPIFY_ORDER | {"financial_status": "paid"}
    assert await doc_service.upsert_order_from_shopify(str(auth["company_id"]), told) == "noop"
    assert await _payments(real_engine, auth, invoice["entity_id"]) == []
    [same] = await _docs(real_engine, auth)
    assert float(same["amount_outstanding"]) == 100.0


SHOP_CHANGES = {
    "refund": ("connectors.attention_issued_refund",
               SHOPIFY_ORDER | {"financial_status": "refunded", "refunds": [{"id": 1}]},
               SHOPIFY_ORDER | {"financial_status": "refunded", "refunds": [{"id": 1}, {"id": 2}]}),
    "change": ("connectors.attention_issued_changed",
               SHOPIFY_ORDER | {"total_price": "120.00",
                                "line_items": [{"title": "Service", "quantity": 1, "price": "120.00"}]},
               SHOPIFY_ORDER | {"total_price": "130.00",
                                "line_items": [{"title": "Service", "quantity": 1, "price": "130.00"}]}),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("when", ["before", "after"])
@pytest.mark.parametrize("kind", sorted(SHOP_CHANGES))
async def test_refund_or_change_in_the_shop_waits_for_a_person_on_the_issued_invoice(
        real_client, real_engine, monkeypatch, kind, when):
    """A refund or a changed order never rewrites the issued invoice and is never dropped: the
    run lists the order with what to do, every later run keeps it, also one that does not read
    the order, a person's Mark reconciled holds while the order stays as they saw it, and the
    order's next change lists it again."""
    key, changed, later = SHOP_CHANGES[kind]
    auth, invoice = await _issued_shop_invoice(real_client, real_engine, monkeypatch, when)
    run = await _sync_orders(monkeypatch, auth, "shopify", [changed])
    [held] = run.attention
    assert run.errors is None and held["reason"]["message_key"] == key, run
    assert (held["id"], held["doc_id"], bool(held["signature"])) == ("9001", invoice["entity_id"], True), held
    [same] = await _docs(real_engine, auth)
    assert same == invoice and await _payments(real_engine, auth, invoice["entity_id"]) == []

    unread = await _sync_orders(monkeypatch, auth, "shopify", [], attention=run.attention)
    assert unread.attention == [held], unread
    marked = held | {"reconciled": True}
    kept = await _sync_orders(monkeypatch, auth, "shopify", [changed], attention=[marked])
    assert kept.errors is None and kept.attention == [marked], kept
    moved = await _sync_orders(monkeypatch, auth, "shopify", [later], attention=[marked])
    [anew] = moved.attention
    assert not anew.get("reconciled") and anew["signature"] != held["signature"], anew
    assert await _docs(real_engine, auth) == [invoice]


@pytest.mark.asyncio
async def test_shop_order_whose_issue_is_refused_waits_as_a_draft_with_the_reason(
        real_client, real_engine, monkeypatch):
    """The check before issuing refuses (the credential cannot be read): the order stays a draft,
    the run lists it with that refusal and no error, and the next run issues it once the cause is gone."""
    from celerp.compliance import credentials
    auth = await _governed_company(real_client, real_engine)
    readable = credentials.readable_handle

    async def unreadable(*args, **kwargs):
        return None

    monkeypatch.setattr(credentials, "readable_handle", unreadable)
    result = await _sync_orders(monkeypatch, auth, "shopify", [SHOPIFY_ORDER])
    [invoice] = await _docs(real_engine, auth)
    assert invoice["status"] == "draft" and not invoice.get("legal_facts"), invoice
    assert result.errors is None, result
    [waiting] = result.attention
    assert (waiting["id"], waiting["doc_id"]) == ("9001", invoice["entity_id"])
    assert waiting["reason"]["message_key"] == "compliance.issue_credential", waiting
    assert await _operations(real_engine, auth) == 0

    monkeypatch.setattr(credentials, "readable_handle", readable)
    await _customer_added(real_client, real_engine, auth)
    result = await _sync_orders(monkeypatch, auth, "shopify", [SHOPIFY_ORDER])
    [invoice] = await _docs(real_engine, auth)
    assert result.errors is None and result.attention == [] and invoice["legal_facts"]["number"], (result, invoice)


@pytest.mark.asyncio
@pytest.mark.parametrize("way", ["reported", "report"])
@pytest.mark.parametrize("platform, record, ref", [
    ("quickbooks", QUICKBOOKS_INVOICE, "QB-9001"), ("xero", XERO_INVOICE, "XR-9001")])
async def test_invoice_issued_in_an_accounting_system_is_never_issued_again(
        real_client, real_engine, monkeypatch, platform, record, ref, way):
    """An invoice QuickBooks or Xero already issued arrives with its own number and date and is
    held, with nothing opened for the authority, until a person says where it stands: recorded
    as already reported (nothing is sent) or reported now. Either way it keeps its number and
    date; Issue, which would number and date it anew, is refused."""
    auth = await _governed_company(real_client, real_engine)
    result = await _sync_orders(monkeypatch, auth, platform, [record])
    [invoice] = await _docs(real_engine, auth)
    assert (invoice["status"], invoice["ref_id"], invoice.get("issue_date"), invoice.get("issued_in")) == (
        "draft", ref, "2026-09-10", platform) and not invoice.get("legal_facts"), invoice
    assert result.errors is None and result.created == 1, result
    assert await _operations(real_engine, auth) == 0
    [waiting] = result.attention
    assert (waiting["label"], waiting["doc_id"]) == (ref, invoice["entity_id"])
    assert waiting["reason"]["message_key"] == "connectors.attention_issued_elsewhere", waiting
    again = await _sync_orders(monkeypatch, auth, platform, [])
    assert again.errors is None and again.attention == [waiting], again

    url = f"/docs/{invoice['entity_id']}/finalize"
    r = await post(real_client, auth, url)
    assert r.status_code == 409 and r.json()["detail"]["message_key"] == "compliance.issue_issued_elsewhere", r.text
    assert await _docs(real_engine, auth) == [invoice] and await _operations(real_engine, auth) == 0
    await _customer_added(real_client, real_engine, auth)

    r = await post(real_client, auth, url, {"provenance": way, "authority_reference": "AUTH-77"})
    assert r.status_code == 200, r.text
    if way == "report":
        # Sent to the authority as the invoice it is, then posted once the authority accepts.
        assert await _operations(real_engine, auth) == 1 and r.json().get("issuing"), r.text
        from celerp.compliance.scheduler import send_due
        await send_due(dt.datetime.now(dt.timezone.utc))
    [final] = await _docs(real_engine, auth)
    assert (final["status"] != "draft", final["ref_id"], final["issue_date"], final["legal_facts"]["number"]) == (
        True, ref, "2026-09-10", ref), final
    if way == "reported":
        assert await _operations(real_engine, auth) == 0
        assert (final["legal_facts"]["reported_in"], final["legal_facts"]["authority"]) == (
            platform, {"reference": "AUTH-77"}), final
    else:
        assert "reported_in" not in final["legal_facts"], final
    issued = await _sync_orders(monkeypatch, auth, platform, [record])
    assert issued.errors is None and issued.attention == [], issued
    assert _unchecked(await _docs(real_engine, auth)) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("platform, record, voided", [
    ("quickbooks", QUICKBOOKS_INVOICE, {"TotalAmt": 0, "Balance": 0, "PrivateNote": "Voided", "Line": []}),
    ("xero", XERO_INVOICE, {"Status": "VOIDED", "AmountDue": 0})])
async def test_an_issued_invoice_voided_in_the_accounting_system_waits_for_a_person(
        real_client, real_engine, monkeypatch, platform, record, voided):
    """Once the authority has it, the invoice stays as issued and a person is told."""
    auth = await _governed_company(real_client, real_engine)
    await _sync_orders(monkeypatch, auth, platform, [record])
    await _customer_added(real_client, real_engine, auth)
    [held] = await _docs(real_engine, auth)
    r = await post(real_client, auth, f"/docs/{held['entity_id']}/finalize",
                   {"provenance": "reported", "authority_reference": "AUTH-77"})
    assert r.status_code == 200, r.text
    before = await _docs(real_engine, auth)
    result = await _sync_orders(monkeypatch, auth, platform, [{**record, **voided}])
    [entry] = result.attention
    assert result.errors is None and entry["signature"], result
    assert entry["reason"]["message_key"] == "connectors.attention_issued_changed", entry
    assert await _docs(real_engine, auth) == before


@pytest.mark.asyncio
async def test_a_xero_draft_is_not_named_for_issue_under_an_obligation(real_client, real_engine, monkeypatch):
    """Nobody issued it yet, in Xero or here, so nothing asks for it to go to the authority."""
    auth = await _governed_company(real_client, real_engine)
    result = await _sync_orders(monkeypatch, auth, "xero", [{**XERO_INVOICE, "Status": "DRAFT"}])
    [invoice] = await _docs(real_engine, auth)
    assert (invoice["status"], invoice.get("issued_in"), result.errors, result.attention) == ("draft", None, None, [])
    result = await _sync_orders(monkeypatch, auth, "xero", [XERO_INVOICE])
    [invoice] = await _docs(real_engine, auth)
    assert (invoice["status"], invoice["issued_in"], len(result.attention)) == ("draft", "xero", 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("platform, record", [
    ("shopify", SHOPIFY_ORDER), ("quickbooks", QUICKBOOKS_INVOICE), ("xero", XERO_INVOICE)])
async def test_sync_outside_an_obligation_imports_the_invoice_as_issued(
        real_client, real_engine, monkeypatch, platform, record):
    """With no obligation the synchronized invoice arrives open, as before, and nothing waits."""
    async with maker(real_engine)() as s:
        auth = await zz_company(real_client, s, "zzPH")
    result = await _sync_orders(monkeypatch, auth, platform, [record])
    [invoice] = await _docs(real_engine, auth)
    assert invoice["status"] == "open" and result.errors is None and not result.attention, (invoice, result)


STATUTORY_FIELDS = {"legal_facts": {"operation": "op_forged", "posting_refused": True},
                    "statutory_issue": {"ref_id": "FORGED-1"}, "void_numbers": ["FORGED-1"],
                    "statutory_message": "forged"}


@pytest.mark.asyncio
@pytest.mark.parametrize("field", sorted(STATUTORY_FIELDS))
async def test_statutory_facts_are_written_by_the_app_only(real_client, real_engine, field):
    """What the tax authority's record of a document holds is written at issue and by the
    authority's answers, never taken from a request: an import, a batch import, a create and an
    edit that send one of those fields are refused by name and store nothing."""
    auth = await _governed_company(real_client, real_engine)
    loc = await first_location(real_client, auth)
    sent = {field: STATUTORY_FIELDS[field]}

    def record() -> dict:
        return {"entity_id": f"doc:{uuid.uuid4().hex[:8]}", "event_type": "doc.created", "source": "import",
                "idempotency_key": uuid.uuid4().hex,
                "data": {"doc_type": "invoice", "status": "draft", "currency": "USD", "line_items": [line(100.0)],
                         **sent}}

    def refused(r) -> bool:
        return r.status_code == 422 and "documents.err_server_only_fields" in r.text and field in r.text

    assert refused(await post(real_client, auth, "/docs/import", record())), field
    assert refused(await post(real_client, auth, "/docs/import/batch", {"records": [record()]})), field
    assert refused(await post(real_client, auth, "/docs", {
        "doc_type": "invoice", "issue_date": "2026-09-10", "line_items": [line(100.0)], **sent})), field
    assert await _docs(real_engine, auth) == []
    doc_id = await doc(real_client, auth, "invoice", [line(100.0)], from_location_id=loc)
    r = await real_client.patch(f"/docs/{doc_id}", headers=auth["headers"],
                                json={"fields_changed": {field: {"old": None, "new": sent[field]}}})
    assert refused(r), r.text
    assert field not in await get(real_client, auth, doc_id)


def _assistant_tool(monkeypatch, app, method: str, path: str) -> dict:
    """The assistant's tool for one documents route, compiled as for a company that uses the
    documents module."""
    from celerp.ai import tools

    loaded = tools.loaded_modules()
    monkeypatch.setattr(tools, "loaded_modules", lambda: [
        m | {"api_routes": "celerp_docs.routes", "first_party": True} if m.get("name") == "celerp-docs" else m
        for m in loaded])
    [tool] = [c for c in tools.compile_agent_capabilities(app, {}, "owner").values()
              if (c["method"], c["path"]) == (method, path)]
    return tool


@pytest.mark.asyncio
async def test_the_assistant_issues_through_the_same_door_as_the_screen(real_client, real_engine, monkeypatch):
    """The assistant's Issue tool takes what the document screen takes: nothing for a draft
    written in Celerp, and for an invoice issued before it was imported the same two answers,
    without which it is refused as the screen's Issue is."""
    from celerp.ai import tools

    app = real_client._transport.app
    tool = _assistant_tool(monkeypatch, app, "POST", "/docs/{entity_id}/finalize")
    assert tool["required_permissions"] == ("finalize_documents",) and tool["requires_confirmation"]
    answers = tool["tool"]["function"]["parameters"]["properties"]["body"]["properties"]
    assert '"reported", "report"' in json.dumps(answers["provenance"]) and "authority_reference" in answers, answers

    auth = await _governed_company(real_client, real_engine)
    loc = await first_location(real_client, auth)
    bearer = auth["headers"]["Authorization"]

    held = f"doc:{uuid.uuid4().hex[:8]}"
    r = await _import_single(real_client, auth, held, IMPORTED_INVOICE | {"from_location_id": loc})
    assert r.status_code in (200, 201), r.text
    refused = await tools.execute_agent_capability(app, bearer, tool, {"path": {"entity_id": held}}, "call-1")
    assert not refused["ok"] and "compliance.issue_issued_before_import" in str(refused), refused
    assert await _operations(real_engine, auth) == 0
    done = await tools.execute_agent_capability(app, bearer, tool, {
        "path": {"entity_id": held}, "body": {"provenance": "reported", "authority_reference": "AUTH-77"}}, "call-2")
    assert done["ok"], done
    final = await get(real_client, auth, held)
    assert (final["status"] != "draft", final["ref_id"], final["legal_facts"]["reported_in"],
            final["legal_facts"]["authority"]) == (True, "IMP-9001", "import", {"reference": "AUTH-77"}), final
    assert await _operations(real_engine, auth) == 0

    plain = await sale(real_client, auth, [line(100.0)], from_location_id=loc)
    issued = await tools.execute_agent_capability(app, bearer, tool, {"path": {"entity_id": plain}}, "call-3")
    assert issued["ok"] and await _operations(real_engine, auth) == 1, issued


@pytest.mark.asyncio
async def test_stripe_invoice_and_its_credit_note_wait_for_a_person_under_an_obligation(real_client, real_engine):
    """Stripe issued both its invoice and its credit note (``issued_in``): under an obligation
    each arrives as a draft with Stripe's number and is listed with that draft, for a person to
    say where it stands with the authority; nothing is issued anew, and once the person has
    said so the next sync finds nothing to do."""
    from celerp.accounting_roles import refusal_detail
    from celerp.connectors import upsert
    from celerp_docs.doc_service import StripeListed
    from stripe_connector_support import epoch, invoice

    auth = await _governed_company(real_client, real_engine)
    cid = str(auth["company_id"])
    note = {"id": "cn_ob", "object": "credit_note", "invoice": "in_ob", "amount": 4000, "total": 4000,
            "currency": "usd", "status": "issued", "created": epoch("2026-03-05T10:00:00"),
            "number": "EX-OB-CN-1", "type": "post_payment", "pre_payment_amount": 0,
            "post_payment_amount": 4000, "out_of_band_amount": 0, "refunds": [],
            "lines": {"object": "list", "data": [{"description": "Credit", "quantity": 1, "amount": 4000}]}}
    for record, importer, ref in ((invoice("in_ob", number="EX-OB-1", status="open"),
                                   upsert.upsert_invoice_from_stripe, "EX-OB-1"),
                                  (note, upsert.upsert_credit_note_from_stripe, "EX-OB-CN-1")):
        with pytest.raises(StripeListed) as listed:
            await importer(cid, record)
        [held] = [d for d in await _docs(real_engine, auth) if d["ref_id"] == ref]
        assert listed.value.entity_id == held["entity_id"], refusal_detail(listed.value)
        assert refusal_detail(listed.value)["message_key"] == "compliance.issue_issued_elsewhere"
        assert (held["status"], held.get("issued_in"), held.get("finalized")) == ("draft", "stripe", None), held
        assert await _operations(real_engine, auth) == 0
        r = await post(real_client, auth, f"/docs/{held['entity_id']}/finalize",
                       {"provenance": "reported", "authority_reference": "AUTH-OB"})
        assert r.status_code == 200, r.text
        assert await importer(cid, record) == "noop"
