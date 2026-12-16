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
