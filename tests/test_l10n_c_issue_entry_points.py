"""A document of a governed type is issued only through the check before issuing: every other
entry point that could leave one issued is refused and the document stays as it was, a shop order
is issued through that check, and an invoice an accounting system issued waits as a draft."""

from __future__ import annotations

import datetime as dt
import uuid

import pytest
from sqlalchemy import select

from l10n_b_support import zz_company
from l10n_c_support import data_dir, first_location, governed  # noqa: F401 (fixture)
from l10n_compliance_support import zz_modules  # noqa: F401 (fixture)
from migration_support import maker, real_client, real_engine  # noqa: F401 (fixture)
from tax_money_support import doc, get, line, post

pytestmark = pytest.mark.usefixtures("zz_modules", "data_dir")


async def _send_a_draft(client, auth, loc) -> None:
    doc_id = await doc(client, auth, "invoice", [line(100.0)], from_location_id=loc)
    r = await post(client, auth, f"/docs/{doc_id}/send", {"sent_via": "manual"})
    assert r.status_code == 409 and r.json()["detail"]["message_key"] == "compliance.issue_unchecked", r.text
    assert (await get(client, auth, doc_id))["status"] == "draft"


async def _import_as_issued(client, auth, loc) -> None:
    r = await post(client, auth, "/docs/import", {
        "entity_id": f"doc:{uuid.uuid4().hex[:8]}", "event_type": "doc.created", "source": "import",
        "idempotency_key": uuid.uuid4().hex,
        "data": {"doc_type": "invoice", "status": "final", "ref_id": "IMP-9001", "issue_date": "2026-09-10",
                 "currency": "USD", "total": 100.0, "line_items": [line(100.0)]}})
    assert r.status_code == 409 and r.json()["detail"]["message_key"] == "compliance.issue_import_draft", r.text


REFUSED = {"send_a_draft": _send_a_draft, "import_as_issued": _import_as_issued}

SHOPIFY_ORDER = {"id": 9001, "name": "#9001", "financial_status": "pending", "currency": "USD",
                 "total_price": "100.00", "line_items": [{"title": "Service", "quantity": 1, "price": "100.00"}]}
QUICKBOOKS_INVOICE = {
    "Id": "qb-9001", "DocNumber": "QB-9001", "TotalAmt": 100, "Balance": 100, "CurrencyRef": {"value": "USD"},
    "Line": [{"DetailType": "SalesItemLineDetail", "Amount": 100, "Description": "Service",
              "SalesItemLineDetail": {"Qty": 1, "UnitPrice": 100}}]}
XERO_INVOICE = {
    "InvoiceID": "xero-9001", "Type": "ACCREC", "InvoiceNumber": "XR-9001", "Status": "AUTHORISED",
    "Total": 100, "AmountDue": 100, "CurrencyCode": "USD", "Contact": {"ContactID": "c-1"},
    "LineItems": [{"Description": "Service", "Quantity": 1.0, "UnitAmount": 100.0, "LineAmount": 100.0}]}


async def _sync_orders(monkeypatch, auth, platform: str, records: list[dict]):
    """One orders sync of ``platform`` whose store answers ``records``."""
    from celerp.connectors import quickbooks, shopify, xero
    from celerp.connectors.base import ConnectorContext

    async def answer(*args, **kwargs):
        return records

    connector = {"shopify": shopify.ShopifyConnector, "quickbooks": quickbooks.QuickBooksConnector,
                 "xero": xero.XeroConnector}[platform]()
    if platform == "quickbooks":
        monkeypatch.setattr(quickbooks, "_query", answer)
    else:
        monkeypatch.setattr(connector, "_paginate", answer)
    return await connector.sync_orders(
        ConnectorContext(company_id=str(auth["company_id"]), access_token="t", store_handle="store"))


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


def _unchecked(docs: list[dict]) -> list[tuple]:
    return [(d["entity_id"], d.get("status")) for d in docs
            if d.get("status") not in ("draft", "void") and not d.get("legal_facts")]


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", sorted(REFUSED))
async def test_governed_type_is_issued_only_through_the_check_before_issuing(real_client, real_engine, entry):
    """Sending a draft and an import as issued leave no invoice issued in a governed company:
    each is refused."""
    auth = await _governed_company(real_client, real_engine)
    await REFUSED[entry](real_client, auth, await first_location(real_client, auth))
    assert _unchecked(await _docs(real_engine, auth)) == []


@pytest.mark.asyncio
async def test_shop_order_in_a_governed_company_is_issued_through_the_check(real_client, real_engine, monkeypatch):
    """A Shopify order arrives as a draft and is issued the way Issue does it: the invoice carries
    its legal facts with a number of the governed series, its operation is opened for the
    authority, and the run reports no error and nothing waiting, also when the order comes again."""
    auth = await _governed_company(real_client, real_engine)
    result = await _sync_orders(monkeypatch, auth, "shopify", [SHOPIFY_ORDER])
    assert result.errors is None and result.created == 1 and result.attention == [], result
    [invoice] = await _docs(real_engine, auth)
    assert invoice["legal_facts"]["number"] not in (None, "", SHOPIFY_ORDER["name"]), invoice
    assert await _operations(real_engine, auth) == 1
    assert _unchecked([invoice]) == []

    again = await _sync_orders(monkeypatch, auth, "shopify", [SHOPIFY_ORDER | {"financial_status": "paid"}])
    assert again.errors is None and again.attention == [] and again.skipped == 1, again
    assert [d["legal_facts"] for d in await _docs(real_engine, auth)] == [invoice["legal_facts"]]
    assert await _operations(real_engine, auth) == 1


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
    result = await _sync_orders(monkeypatch, auth, "shopify", [SHOPIFY_ORDER])
    [invoice] = await _docs(real_engine, auth)
    assert result.errors is None and result.attention == [] and invoice["legal_facts"]["number"], (result, invoice)


@pytest.mark.asyncio
@pytest.mark.parametrize("platform, record, ref", [
    ("quickbooks", QUICKBOOKS_INVOICE, "QB-9001"), ("xero", XERO_INVOICE, "XR-9001")])
async def test_accounting_system_invoice_in_a_governed_company_waits_for_issue(
        real_client, real_engine, monkeypatch, platform, record, ref):
    """An invoice QuickBooks or Xero already issued is never issued by the sync: it arrives as a
    draft, nothing is opened for the authority, and every run lists it as waiting for Issue until
    a person issues it, also a run that did not fetch it again."""
    auth = await _governed_company(real_client, real_engine)
    result = await _sync_orders(monkeypatch, auth, platform, [record])
    [invoice] = await _docs(real_engine, auth)
    assert (invoice["status"], invoice["ref_id"]) == ("draft", ref) and not invoice.get("legal_facts"), invoice
    assert result.errors is None and result.created == 1, result
    assert await _operations(real_engine, auth) == 0
    [waiting] = result.attention
    assert (waiting["label"], waiting["doc_id"]) == (ref, invoice["entity_id"])
    assert waiting["reason"]["message_key"] == "connectors.attention_awaits_issue", waiting

    again = await _sync_orders(monkeypatch, auth, platform, [])
    assert again.errors is None and again.attention == [waiting], again

    r = await post(real_client, auth, f"/docs/{invoice['entity_id']}/finalize")
    assert r.status_code == 200, r.text
    # The record came without a date: the invoice is issued on its tax point, which the issue
    # it froze for the authority states.
    [sent] = await _docs(real_engine, auth)
    assert not invoice.get("issue_date"), invoice
    day = sent.get("issue_date") or sent["statutory_issue"]["issue_date"]
    assert dt.date.fromisoformat(day) and len(day) == 10, sent
    issued = await _sync_orders(monkeypatch, auth, platform, [])
    assert issued.attention == [], issued
    assert _unchecked(await _docs(real_engine, auth)) == []
    # Once the authority accepts it, the issued document itself states that day.
    from celerp.compliance.scheduler import send_due
    await send_due(dt.datetime.now(dt.timezone.utc))
    [final] = await _docs(real_engine, auth)
    assert (final["status"] != "draft", final.get("issue_date")) == (True, day), final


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
