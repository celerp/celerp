"""A Stripe invoice or payment in a currency the books have no rate for is never refused with no
way out. The invoice is imported unfinalized with Stripe's lines and currency and listed with a
step that opens that document; once a rate is on it, the next sync finalizes it under Stripe's
number and the payment Stripe took lands on it, once. A payment that pays no invoice is kept among
the unmatched payments, whole and in its own currency, where the invoice a person records it on
carries the rate. Control: the same in the books' currency."""
from __future__ import annotations

import pytest

from celerp.services.payments import unmatched_payments
from migration_support import maker, real_client, real_engine  # noqa: F401
from stripe_connector_support import (  # noqa: F401  (fixtures)
    doc_of, epoch, invoice, reasons, stripe_company, stripe_relay, sync, turned_on,
)

pytestmark = pytest.mark.asyncio


async def _waiting(co) -> list[tuple[str, int, str]]:
    async with maker(co.engine)() as session:
        return [(p.reference, p.amount_minor, p.currency) for p in await unmatched_payments(session)
                if p.former_company == co.cid]


@pytest.mark.parametrize("currency", ["eur", "usd"])
async def test_the_listed_step_exists_and_the_next_sync_imports(stripe_company, currency):
    co = stripe_company
    await turned_on(co)
    co.relay.add(invoice("in_fx", number="EX-0902", amount=10000, currency=currency))
    first = await sync(co)
    await co.relay.deliver()
    doc = await doc_of(co, "in_fx")
    assert doc is not None, "refused with no document to enter the rate on: " + repr(reasons(first))
    assert doc["ref_id"] == "EX-0902" and doc["currency"] == currency.upper()
    if not doc.get("finalized"):
        entry = next(e for e in first.attention if e.get("id") == "in_fx")
        assert entry.get("entity_id") == doc["entity_id"], entry
        r = await co.api.patch(f"/docs/{doc['entity_id']}", headers=co.headers,
                               json={"fields_changed": {"conversion_rate": {"new": 1.1}}})
        assert r.status_code == 200, f"the rate cannot be entered on the document: {r.status_code} {r.text}"
    second = await sync(co)
    await co.relay.deliver()
    await sync(co)
    await co.relay.deliver()
    doc = await doc_of(co, "in_fx")
    assert not [x for x in reasons(second) if "exchange rate" in x], reasons(second)
    assert doc["finalized"] and doc["ref_id"] == "EX-0902", doc.get("status")
    assert [p["reference"] for p in doc.get("payments") or []] == ["pi_fx"]
    assert doc["status"] == "paid" and await _waiting(co) == []


@pytest.mark.parametrize("currency", ["eur", "usd"])
async def test_an_unlinked_payment_in_another_currency_waits_unmatched(stripe_company, currency):
    co = stripe_company
    await turned_on(co)
    co.relay.unlinked = [{"id": "pi_fxu", "object": "payment_intent", "amount_received": 2500,
                          "currency": currency, "created": epoch("2026-03-10T10:00:00")}]
    co.relay.add(co.relay.unlinked[0])
    result = await sync(co)
    await co.relay.deliver()
    assert not [x for x in reasons(result) if "exchange rate" in x], reasons(result)
    assert await _waiting(co) == [("pi_fxu", 2500, currency.upper())]


async def _drafted(co, inv: dict) -> dict:
    """``inv`` (in EUR, which the books have no rate for) imported by a sync: the draft it is kept as."""
    co.relay.add(inv)
    await sync(co)
    await co.relay.deliver()
    doc = await doc_of(co, inv["id"])
    assert doc is not None and not doc.get("finalized"), doc
    return doc


async def _rate_entered(co, doc: dict) -> None:
    r = await co.api.patch(f"/docs/{doc['entity_id']}", headers=co.headers,
                           json={"fields_changed": {"conversion_rate": {"new": 1.1}}})
    assert r.status_code == 200, r.text


async def _versions(co, entity_id: str) -> int:
    import sqlalchemy as sa
    from celerp.models.projections import Projection
    async with maker(co.engine)() as s:
        return await s.scalar(sa.select(Projection.version).where(Projection.entity_id == entity_id))


@pytest.mark.parametrize("delivered", ["before the rate", "after the finalize"])
async def test_the_draft_follows_stripe_until_it_has_a_rate(stripe_company, delivered):
    """Stripe changes the invoice before the rate is entered (here: it is paid, for more): the
    draft is rewritten from Stripe, never finalized with the lines it first had, and a sync with
    nothing changed writes nothing. The money Stripe took lands on it once finalized when it
    arrived before; arriving after, it waits as one unmatched payment a person records on it."""
    co = stripe_company
    await turned_on(co)
    doc = await _drafted(co, invoice("in_fa", number="EX-0911", status="open", currency="eur"))
    version = await _versions(co, doc["entity_id"])
    await sync(co)
    assert await _versions(co, doc["entity_id"]) == version, "an unchanged draft was written again"
    co.relay.add(invoice("in_fa", number="EX-0911", amount=12500, currency="eur"))
    await sync(co)
    if delivered == "before the rate":
        await co.relay.deliver()
    await _rate_entered(co, await doc_of(co, "in_fa"))
    await sync(co)
    await co.relay.deliver()
    doc = await doc_of(co, "in_fa")
    assert doc["finalized"] and doc["total"] == 125.0 and doc["ref_id"] == "EX-0911"
    if delivered == "after the finalize":
        assert not doc.get("payments") and await _waiting(co) == [("pi_fa", 12500, "EUR")]
        r = await co.api.post("/payments/unmatched/record", headers=co.headers,
                              json={"reference": "pi_fa", "entity_id": doc["entity_id"]})
        assert r.status_code == 200, r.text
        doc = await doc_of(co, "in_fa")
    assert [p["reference"] for p in doc.get("payments") or []] == ["pi_fa"]
    assert doc["status"] == "paid" and await _waiting(co) == []


async def test_a_draft_voided_in_stripe_is_voided(stripe_company):
    """Stripe voids the invoice before the rate is entered: its draft is voided, never left
    as a draft nothing explains."""
    co = stripe_company
    await turned_on(co)
    await _drafted(co, invoice("in_fv", number="EX-0912", status="open", currency="eur"))
    co.relay.add(invoice("in_fv", number="EX-0912", status="void", currency="eur"))
    result = await sync(co)
    doc = await doc_of(co, "in_fv")
    assert doc["status"] == "void", doc.get("status")
    assert not [e for e in result.attention if e.get("id") == "in_fv"], reasons(result)


async def test_an_edited_draft_is_never_finalized_with_totals_stripe_did_not_bill(stripe_company):
    """A person edits the draft's lines before entering the rate: the sync lists the draft with a
    link to it and leaves it a draft; once the lines are back as Stripe billed them, the next
    sync finalizes it and the payment Stripe took lands on it whole."""
    co = stripe_company
    await turned_on(co)
    doc = await _drafted(co, invoice("in_fe", number="EX-0913", currency="eur"))
    stripe_lines = doc["line_items"]

    async def lines(new: list[dict]) -> None:
        r = await co.api.patch(f"/docs/{doc['entity_id']}", headers=co.headers,
                               json={"fields_changed": {"line_items": {"new": new}, "total": {"new": sum(
                                   line["line_total"] for line in new)}},
                                     "expected_version": await _versions(co, doc["entity_id"])})
        assert r.status_code == 200, r.text

    await lines([{**line, "quantity": 2, "line_total": 200.0} for line in stripe_lines])
    await _rate_entered(co, doc)
    edited = await sync(co)
    entry = next(e for e in edited.attention if e.get("id") == "in_fe")
    assert entry["entity_id"] == doc["entity_id"] and entry["reason"]["message_key"] == "connectors.stripe_draft_edited"
    assert not (await doc_of(co, "in_fe")).get("finalized")
    await lines(stripe_lines)
    await sync(co)
    await co.relay.deliver()
    doc = await doc_of(co, "in_fe")
    assert doc["finalized"] and doc["total"] == 100.0
    assert [p["reference"] for p in doc.get("payments") or []] == ["pi_fe"]
    assert doc["status"] == "paid" and await _waiting(co) == []


async def test_the_listing_opens_the_draft_a_person_finishes():
    """A listed invoice the import kept as a draft links to that draft; a conflict's record does not."""
    from fasthtml.common import to_xml
    from ui.routes.settings_connectors import _attention_item

    entry = {"id": "in_fx", "label": "EX-0902", "entity_id": "doc:stripe:invoice:in_fx",
             "reason": {"message_key": "error.rate_required", "message": "x",
                        "params": {"currency": "EUR", "base": "USD"}}}
    html = to_xml(_attention_item("stripe", entry, "en"))
    assert 'href="/docs/doc:stripe:invoice:in_fx"' in html and "Open EX-0902" in html
    conflict = {**entry, "kind": "conflict", "entity_id": "item:1", "fields": {}}
    assert "/docs/" not in to_xml(_attention_item("stripe", conflict, "en"))
