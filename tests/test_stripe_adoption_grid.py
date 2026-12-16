"""Money Stripe took on an invoice is recorded once in Celerp: on the invoice's document when it
can take it, otherwise as exactly one unmatched payment, never neither; and the outcome does not
depend on whether the document stopped taking payments before or after the sync asked for them.
An invoice credit settled or still open with nothing paid needs nothing.

Grid: Celerp document {absent (its number is held), absent in another currency (its number is
held), unfinalized (another currency, no rate yet), void, final} x Stripe {paid, partly paid,
credit settled, open} x order. For a void document the order is whether it was voided before the
sync asked for the payment or after the ask and before the relay delivered it; for the others,
whether Stripe's state was there at the first sync or came on a later event. The oracle is read
once the relay has delivered, and again after an unfinalized document gets its rate entered, as
its listing says, and two more syncs: the money stays recorded once, never on both."""
from __future__ import annotations

import pytest

from celerp.services.payments import unmatched_payments
from migration_support import maker, real_client, real_engine  # noqa: F401
from stripe_connector_support import (  # noqa: F401  (fixtures)
    doc_of, invoice, stripe_company, stripe_relay, sync, turned_on,
)

pytestmark = pytest.mark.asyncio

DOCS = ("absent", "absent_foreign", "unfinalized", "void", "final")
STRIPE = ("paid", "partly_paid", "credit_settled", "open")
ORDERS = ("before", "after")
NUMBER = "EX-1501"


def _stripe_invoice(state: str, currency: str) -> dict:
    """The invoice as Stripe holds it in *state*, and the payment ids Stripe took on it."""
    if state == "paid":
        return invoice("in_g", number=NUMBER, currency=currency)
    if state == "partly_paid":
        return invoice("in_g", number=NUMBER, status="open", currency=currency,
                       paid_parts=[("pi_part", 4000, "2026-03-05T10:00:00")])
    if state == "credit_settled":
        inv = invoice("in_g", number=NUMBER, status="open", currency=currency)
        inv.update({"status": "paid", "amount_paid": 0, "amount_remaining": 0, "paid_out_of_band": False})
        inv["status_transitions"]["paid_at"] = inv["status_transitions"]["finalized_at"]
        return inv
    return invoice("in_g", number=NUMBER, status="open", currency=currency)


def _taken(inv: dict) -> dict[str, int]:
    return {p["payment"]["payment_intent"]: p["amount_paid"] for p in inv["payments"]["data"]}


async def _cycle(co) -> None:
    await sync(co)
    await co.relay.deliver()


async def _void(co) -> None:
    doc = await doc_of(co, "in_g")
    r = await co.api.post(f"/docs/{doc['entity_id']}/void", headers=co.headers, json={"reason": "Sent twice"})
    assert r.status_code == 200, r.text


async def _recorded(co) -> dict[str, list[tuple[str, int]]]:
    """Where each Stripe payment is: ('doc', minor) per payment on the document, ('unmatched',
    minor) per waiting unmatched payment."""
    where: dict[str, list[tuple[str, int]]] = {}
    doc = await doc_of(co, "in_g")
    for p in (doc or {}).get("payments") or []:
        if p.get("reference"):
            where.setdefault(p["reference"], []).append(("doc", round(float(p["amount"]) * 100)))
    async with maker(co.engine)() as session:
        for row in await unmatched_payments(session):
            if row.former_company == co.cid:
                where.setdefault(row.reference, []).append(("unmatched", row.amount_minor))
    return where


@pytest.mark.parametrize("order", ORDERS)
@pytest.mark.parametrize("stripe_state", STRIPE)
@pytest.mark.parametrize("doc_state", DOCS)
async def test_money_stripe_took_is_recorded_once(stripe_company, doc_state, stripe_state, order):
    co = stripe_company
    await turned_on(co)
    currency = "eur" if doc_state in ("absent_foreign", "unfinalized") else "usd"
    final = _stripe_invoice(stripe_state, currency)
    if doc_state.startswith("absent"):
        r = await co.api.post("/docs", headers=co.headers, json={
            "doc_type": "invoice", "ref_id": NUMBER, "contact_name": "Walk-in",
            "line_items": [{"description": "Item", "quantity": 1, "unit_price": 5.0}], "total": 5.0})
        assert r.status_code in (200, 201), r.text

    if order == "before" and doc_state != "void":
        co.relay.add(final)
        await _cycle(co)
    else:
        co.relay.add(invoice("in_g", number=NUMBER, status="open", currency=currency))
        await _cycle(co)
        if doc_state == "void" and order == "before":
            await _void(co)
        co.relay.change("invoice.paid" if stripe_state != "open" else "invoice.updated", final)
        await sync(co)
        if doc_state == "void" and order == "after":
            await _void(co)
        await co.relay.deliver()

    await _recorded_once(co, final, f"{doc_state}/{stripe_state}/{order}, delivered")
    doc = await doc_of(co, "in_g")
    if doc_state == "unfinalized" and doc is not None and not doc.get("finalized"):
        r = await co.api.patch(f"/docs/{doc['entity_id']}", headers=co.headers,
                               json={"fields_changed": {"conversion_rate": {"new": 1.1}}})
        assert r.status_code == 200, r.text
    # Later runs change nothing that is already recorded.
    await _cycle(co)
    await _cycle(co)
    await _recorded_once(co, final, f"{doc_state}/{stripe_state}/{order}, two runs on")


async def _recorded_once(co, final: dict, label: str) -> None:
    """Every payment Stripe took is recorded once, whole, on the document or unmatched; a void
    document holds none."""
    taken = _taken(final)
    where = await _recorded(co)
    case = f"{label}: taken {taken}, recorded {where}"
    assert set(where) == set(taken), case
    for ref, minor in taken.items():
        assert len(where[ref]) == 1 and where[ref][0][1] == minor, case
    doc = await doc_of(co, "in_g")
    if doc is not None and doc.get("status") == "void":
        assert not doc.get("payments"), case
