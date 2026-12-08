"""A Stripe payment a person recorded from the unmatched payments, and a kept refund a person
applied, through the destructive company operations: replace, restore as a new company, reset.
The rows name the live invoice whose books hold that posting, so applying or recording it again
changes nothing and Stripe's reversal takes the refund back from where it is held."""
from __future__ import annotations

import pytest
from sqlalchemy import text

from company_backup_support import _data_dir, download, read, released_backup, restore_as_new, work_in  # noqa: F401
from migration_support import maker, real_client, real_engine  # noqa: F401
from stripe_connector_support import doc_of, stripe_company, stripe_relay  # noqa: F401
from test_split_payment_import import _apply, _refund, _reset, _second_company, _split, _two_open_invoices

pytestmark = pytest.mark.asyncio

IN_A, IN_B = "doc:stripe:invoice:in_a", "doc:stripe:invoice:in_b"


async def _held_by_a_person(co) -> None:
    """$900 split: $600 on EX-A, $200 on EX-B, $100 kept and recorded by a person on EX-B; a
    refund of $100 naming no invoice, applied by a person to EX-A."""
    from celerp.services.payments import receive_payment, receive_refund
    await _two_open_invoices(co)
    assert await receive_payment(_split(co, 90000, shares=(("in_a", 60000), ("in_b", 20000)))) is True
    r = await co.api.post("/payments/unmatched/record", headers=co.headers,
                          json={"reference": "pi_split:balance", "entity_id": IN_B})
    assert r.status_code == 200, r.text
    assert await receive_refund(_refund(co, "re_open", None)) is True
    assert (await _apply(co, "re_open", IN_A)).status_code == 200
    assert float((await doc_of(co, "in_a"))["amount_outstanding"]) == 100.0
    assert float((await doc_of(co, "in_b"))["amount_outstanding"]) == 0


async def _links(co) -> tuple:
    async with maker(co.engine)() as s:
        payment = (await s.execute(text(
            "SELECT recorded_company, recorded_document FROM unmatched_payments "
            "WHERE reference = 'pi_split:balance'"))).one()
        refund = (await s.execute(text(
            "SELECT applied_company, applied_document, applications FROM unmatched_refunds "
            "WHERE refund_id = 're_open' AND transition = 'applied'"))).one()
    return tuple(payment), tuple(refund)


def _linked_to(cid) -> tuple:
    return (str(cid), IN_B), (str(cid), IN_A, 1)


async def _held_twice_is_once(co) -> None:
    """Applying the refund and recording the payment again where they are held changes nothing."""
    assert (await _apply(co, "re_open", IN_A)).status_code == 200
    r = await co.api.post("/payments/unmatched/record", headers=co.headers,
                          json={"reference": "pi_split:balance", "entity_id": IN_B})
    assert r.status_code == 200, r.text
    assert float((await doc_of(co, "in_a"))["amount_outstanding"]) == 100.0
    assert float((await doc_of(co, "in_b"))["amount_outstanding"]) == 0


async def _reversal_takes_it_back(co) -> None:
    from celerp.services.payments import receive_refund
    reversal = {**_refund(co, "re_open", None), "transition": "reversed", "occurred_at": "2026-03-07T10:00:00+00:00"}
    assert await receive_refund(reversal) is True
    assert float((await doc_of(co, "in_a"))["amount_outstanding"]) == 0
    async with maker(co.engine)() as s:
        assert (await s.execute(text(
            "SELECT bool_and(closed_at IS NOT NULL) FROM unmatched_refunds WHERE refund_id = 're_open'"))).scalar_one()


async def _replace(co, data: bytes) -> str:
    preview = (await read(co.api, co.tok, data)).json()
    r = await co.api.post("/company-backups/replace", headers=co.headers, json={
        "upload_token": preview["upload_token"], "mode": "settings",
        "plan_fingerprint": preview["plan_fingerprint"], "company_name": "Stripe Studio"})
    assert r.status_code == 200, r.text
    return r.json()["company_id"]


@pytest.mark.parametrize("then", ["again", "reversal"])
async def test_a_replace_links_what_a_person_allocated_to_the_restored_invoices_holding_it(
        stripe_company, _data_dir, then):
    co = stripe_company
    await _held_by_a_person(co)
    restored = await _replace(co, await released_backup(co))
    await work_in(co, restored)

    assert await _links(co) == _linked_to(restored)
    await (_held_twice_is_once if then == "again" else _reversal_takes_it_back)(co)


async def test_a_copy_restored_as_a_new_company_takes_over_what_a_person_allocated_once_the_original_is_reset(
        stripe_company, _data_dir, monkeypatch):
    co = stripe_company
    await _held_by_a_person(co)
    original = co.cid
    copy = await restore_as_new(co, await released_backup(co))
    assert await _links(co) == _linked_to(original)  # the original still holds it

    await _reset(co, monkeypatch)
    await work_in(co, copy)

    assert await _links(co) == _linked_to(copy)
    await _held_twice_is_once(co)
    await _reversal_takes_it_back(co)


async def test_a_backup_restored_after_its_company_is_reset_takes_back_what_a_person_allocated(
        stripe_company, _data_dir, monkeypatch):
    co = stripe_company
    await _held_by_a_person(co)
    data, other = await released_backup(co), await _second_company(co)
    await _reset(co, monkeypatch)
    assert await _links(co) == ((None, None), (None, None, 1))  # nothing holds it now

    await work_in(co, other.cid)
    restored = await restore_as_new(co, data)
    await work_in(co, restored)

    assert await _links(co) == _linked_to(restored)
    await _held_twice_is_once(co)
    await _reversal_takes_it_back(co)


async def test_a_copy_restored_after_a_reset_names_the_application_its_own_books_hold(
        stripe_company, _data_dir, monkeypatch):
    """Undone and applied again after the backup (the person's second application), then the
    company is reset: the copy holds the first application, so the refund names that one and a
    reversal takes back what the copy holds."""
    co = stripe_company
    await _held_by_a_person(co)
    data, other = await released_backup(co), await _second_company(co)
    assert (await _apply(co, "re_open", None)).status_code == 200
    assert (await _apply(co, "re_open", IN_A)).status_code == 200
    assert (await _links(co))[1] == (co.cid, IN_A, 2)
    await _reset(co, monkeypatch)
    await work_in(co, other.cid)
    restored = await restore_as_new(co, data)
    await work_in(co, restored)

    assert await _links(co) == _linked_to(restored)
    await _held_twice_is_once(co)
    await _reversal_takes_it_back(co)


async def test_a_copy_restored_while_the_original_stands_leaves_a_payment_put_back_waiting_for_its_people(
        stripe_company, _data_dir):
    """The recorded payment is taken off its invoice after the backup, so it waits again. A copy
    restored as a new company still holds it, but the payment was made to the original, which
    still exists: it stays waiting for the original's people to record."""
    from celerp.services.payments import allocation_of
    co = stripe_company
    await _held_by_a_person(co)
    data = await released_backup(co)
    index = next(p["index"] for p in (await doc_of(co, "in_b"))["payments"]
                 if allocation_of(p) == "pi_split:balance")
    r = await co.api.delete(f"/docs/{IN_B}/payments/{index}", headers=co.headers)
    assert r.status_code < 300, r.text
    assert (await _links(co))[0] == (None, None)

    await restore_as_new(co, data)

    assert (await _links(co))[0] == (None, None)


async def test_two_copies_restored_as_new_companies_hand_what_a_person_allocated_to_the_oldest_once_the_original_is_reset(
        stripe_company, _data_dir, monkeypatch):
    """Two backups restored as new companies hold the payment and the refund on invoices of
    the same numbers. Once the
    original is reset they follow the copy restored first, and only that copy's invoices
    change when they are recorded and applied again."""
    co = stripe_company
    await _held_by_a_person(co)
    older, newer = await released_backup(co), await download(co.api, co.tok)
    first = await restore_as_new(co, older)
    second = await restore_as_new(co, newer)

    await _reset(co, monkeypatch)

    assert await _links(co) == _linked_to(first)
    await work_in(co, first)
    await _held_twice_is_once(co)
    await work_in(co, second)
    r = await co.api.post("/payments/unmatched/record", headers=co.headers,
                          json={"reference": "pi_split:balance", "entity_id": IN_B})
    assert r.status_code >= 400, r.text  # recorded where the first copy holds it, not here too
    assert await _links(co) == _linked_to(first)
