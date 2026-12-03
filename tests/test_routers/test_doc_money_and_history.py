# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Money precision in the doc ledger + semantic history for header-discount edits.

Covers two reported defects:
  1. Tax/totals were recorded with raw IEEE-754 floats (e.g. ``346.50000000000006``) because the
     browser computes them as JS floats and the patch endpoint stored them verbatim.
  2. A header-discount edit logged "Subtotal/Tax/Total ... Lines edited" noise instead of a clean
     "Discount Applied: $X, Total: a -> b" (the lines are re-sent unchanged on a discount save).
"""
from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select

from celerp.models.ledger import LedgerEntry
from celerp_docs.doc_money import list_totals
from ui.components.activity import _fields_changed_summary


async def _register(client) -> str:
    addr = f"admin-{uuid.uuid4().hex[:8]}@money.test"
    r = await client.post("/auth/register", json={"company_name": "Money Co", "email": addr, "name": "Admin", "password": "pwvalid1"})
    assert r.status_code == 200
    return r.json()["access_token"]


def _h(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


# ── Issue 1: money precision ──────────────────────────────────────────────────

class TestListTotalsRound:
    """list_totals must round every monetary result to currency precision."""

    def test_usd_tax_has_no_float_tail(self):
        state = list_totals({"currency": "USD", "line_items": [{"line_total": 4950, "tax_rate": 7}]})
        assert state["tax_amount"] == 346.5
        assert state["total"] == 5296.5
        # No IEEE-754 residue once stored.
        assert "0000000" not in repr(state["tax_amount"])
        assert "0000000" not in repr(state["total"])

    def test_zero_decimal_currency_rounds_to_whole_units(self):
        state = list_totals({"currency": "JPY", "line_items": [{"line_total": 4950, "tax_rate": 7}]})
        assert state["tax_amount"] == 347.0  # 346.5 -> 347 at 0 dp (HALF_UP)
        assert state["total"] == 5297.0

    def test_percentage_discount_reduces_taxable_base(self):
        # Header tax rate (no per-line tax_rate) applies to the post-discount base.
        state = list_totals({
            "currency": "USD",
            "line_items": [{"line_total": 1000}],
            "tax": 10,  # header rate 10%
            "discount": 10, "discount_type": "percentage",
        })
        assert state["discount_amount"] == 100.0       # 10% of 1000
        assert state["tax_amount"] == 90.0             # 10% of (1000 - 100)
        assert state["total"] == 990.0


@pytest.mark.asyncio
async def test_patch_doc_rounds_money_in_ledger_and_projection(client, session):
    """A discount save sends the inputs (the discount editor never sends totals); the figures
    worked out from them carry no float tail in the immutable event record or the projection,
    and a typed figure finer than the currency is refused by name, never rounded."""
    token = await _register(client)
    eid = (await client.post("/docs", headers=_h(token), json={
        "doc_type": "invoice",
        "contact_id": "contact:1",
        "line_items": [{"name": "A", "quantity": 3, "unit_price": 1666.67, "line_total": 5000.01}],
        "doc_taxes": [{"code": "VAT", "rate": 7.0, "order": 1, "is_compound": False, "label": "VAT"}],
        "currency": "USD",
    })).json()["id"]

    tail = {"tax": {"old": 350.0, "new": 315.00000000000006}}
    r = await client.patch(f"/docs/{eid}", headers=_h(token), json={"fields_changed": tail})
    assert r.status_code == 422 and r.json()["detail"]["message_key"] == "acct.err_amount_minor_unit", r.text

    fields_changed = {"discount": {"old": 0, "new": 500.01}, "discount_type": {"old": "flat", "new": "flat"}}
    r = await client.patch(f"/docs/{eid}", headers=_h(token), json={"fields_changed": fields_changed})
    assert r.status_code == 200, r.text

    # Projection: 4500.00 after the discount, 7% VAT 315.00, total 4815.00, with no tail.
    doc = (await client.get(f"/docs/{eid}", headers=_h(token))).json()
    assert (doc["subtotal"], doc["tax"], doc["total"]) == (5000.01, 315.0, 4815.0), doc
    assert "0000000" not in repr(doc["tax"]) and "0000000" not in repr(doc["total"])

    # Event record: the immutable ledger entry is clean too (auditors never see the tail).
    rows = (await session.execute(
        select(LedgerEntry).where(LedgerEntry.entity_id == eid, LedgerEntry.event_type == "doc.updated")
    )).scalars().all()
    assert len(rows) == 1, "the refused edit records nothing"
    fc = rows[-1].data["fields_changed"]
    assert fc["tax"]["new"] == 315.0
    assert fc["total"]["new"] == 4815.0
    assert "0000000" not in repr(fc["tax"]["new"])


@pytest.mark.asyncio
async def test_a_draft_with_no_lines_keeps_the_total_typed(client):
    """A draft created with a total and no lines keeps the total an edit types, never one
    worked out from lines it does not have; a total finer than its currency is refused."""
    token = await _register(client)
    eid = (await client.post("/docs", headers=_h(token), json={
        "doc_type": "bill", "contact_id": "contact:1", "total": 250, "currency": "USD",
    })).json()["id"]
    r = await client.patch(f"/docs/{eid}", headers=_h(token),
                           json={"fields_changed": {"total": {"old": 250, "new": 300}}})
    assert r.status_code == 200, r.text
    assert (await client.get(f"/docs/{eid}", headers=_h(token))).json()["total"] == 300.0
    r = await client.patch(f"/docs/{eid}", headers=_h(token),
                           json={"fields_changed": {"total": {"old": 300, "new": 300.005}}})
    assert r.status_code == 422 and r.json()["detail"]["message_key"] == "acct.err_amount_minor_unit", r.text
    assert (await client.get(f"/docs/{eid}", headers=_h(token))).json()["total"] == 300.0


@pytest.mark.asyncio
async def test_a_draft_with_no_lines_keeps_its_total_through_convert_and_reprice(client):
    """A quotation with a total and no lines converts to an invoice charging that total, and
    repricing a draft with no lines leaves its total as it is: no lines means nothing to work
    a total out from."""
    token = await _register(client)
    quote = (await client.post("/docs", headers=_h(token), json={
        "doc_type": "quotation", "contact_id": "contact:1", "total": 250, "currency": "USD",
    })).json()["id"]
    r = await client.post(f"/docs/{quote}/convert", headers=_h(token), json={})
    assert r.status_code == 200, r.text
    invoice = (await client.get(f"/docs/{r.json()['target_doc_id']}", headers=_h(token))).json()
    assert invoice["total"] == 250.0
    for kind in ("invoice", "purchase_order"):
        eid = (await client.post("/docs", headers=_h(token), json={
            "doc_type": kind, "contact_id": "contact:1", "total": 250, "currency": "USD",
        })).json()["id"]
        version = (await client.get(f"/docs/{eid}", headers=_h(token))).json()["version"]
        r = await client.post(f"/docs/{eid}/reprice", headers=_h(token),
                              json={"price_list": "Retail", "expected_version": version})
        assert r.status_code == 200, r.text
        assert (await client.get(f"/docs/{eid}", headers=_h(token))).json()["total"] == 250.0, kind


async def _bare_draft(client, token, kind="bill", **extra) -> str:
    r = await client.post("/docs", headers=_h(token), json={
        "doc_type": kind, "total": 250, "subtotal": 250, "currency": "USD", **extra})
    assert r.status_code == 200, r.text
    return r.json()["id"]


async def _patch(client, token, eid: str, **changes):
    version = (await client.get(f"/docs/{eid}", headers=_h(token))).json()["version"]
    return await client.patch(f"/docs/{eid}", headers=_h(token), json={
        "expected_version": version, "fields_changed": {k: {"new": v} for k, v in changes.items()}})


@pytest.mark.asyncio
async def test_a_draft_with_no_lines_keeps_its_typed_total_when_an_edit_names_an_empty_line_list(client):
    """The line section always sends its lines, here none, beside a discount or a document tax: a
    draft that has no lines keeps the total typed into it, and a total typed in the same edit is
    the one stored."""
    token = await _register(client)
    eid = await _bare_draft(client, token)
    r = await _patch(client, token, eid, total=300, line_items=[])
    assert r.status_code == 200, r.text
    assert (await client.get(f"/docs/{eid}", headers=_h(token))).json()["total"] == 300.0
    eid = await _bare_draft(client, token)
    r = await _patch(client, token, eid, line_items=[])
    assert r.status_code == 200, r.text
    assert (await client.get(f"/docs/{eid}", headers=_h(token))).json()["total"] == 250.0


@pytest.mark.asyncio
async def test_a_draft_that_gains_lines_then_loses_them_is_worth_its_lines(client):
    """Figures worked out from lines follow the lines: a draft that gains a line is worth it, and
    when that line goes again nothing is left to be worth, so it stands at zero, never at a total
    no line supports."""
    token = await _register(client)
    eid = await _bare_draft(client, token, kind="invoice")
    r = await _patch(client, token, eid, line_items=[
        {"name": "A", "quantity": 2, "unit_price": 40, "sell_by": "piece"}])
    assert r.status_code == 200, r.text
    assert (await client.get(f"/docs/{eid}", headers=_h(token))).json()["total"] == 80.0
    r = await _patch(client, token, eid, line_items=[])
    assert r.status_code == 200, r.text
    doc = (await client.get(f"/docs/{eid}", headers=_h(token))).json()
    assert (doc["total"], doc["subtotal"]) == (0.0, 0.0)


@pytest.mark.asyncio
async def test_choosing_a_contact_in_another_currency_keeps_a_lines_less_drafts_total(client):
    """Choosing a contact who trades in another currency moves a draft to that currency. With lines
    its money is worked out again; with none the typed total stays, and one the new currency cannot
    hold is refused by name, never stored."""
    token = await _register(client)
    eur = (await client.post("/crm/contacts", headers=_h(token), json={
        "name": "EUR Co", "contact_type": "customer", "currency": "EUR"})).json()["id"]
    jpy = (await client.post("/crm/contacts", headers=_h(token), json={
        "name": "JPY Co", "contact_type": "customer", "currency": "JPY"})).json()["id"]
    eid = await _bare_draft(client, token, kind="invoice")
    r = await _patch(client, token, eid, contact_id=eur)
    assert r.status_code == 200, r.text
    doc = (await client.get(f"/docs/{eid}", headers=_h(token))).json()
    assert (doc["currency"], doc["total"]) == ("EUR", 250.0)
    r = await client.post("/docs", headers=_h(token), json={
        "doc_type": "invoice", "total": 250.5, "subtotal": 250.5, "currency": "USD"})
    eid = r.json()["id"]
    r = await _patch(client, token, eid, contact_id=jpy)
    assert r.status_code == 422 and "minor_unit" in r.text, r.text
    assert (await client.get(f"/docs/{eid}", headers=_h(token))).json()["total"] == 250.5
    r = await _patch(client, token, eid, currency="JPY")
    assert r.status_code == 422 and "minor_unit" in r.text, r.text
    r = await client.post("/docs", headers=_h(token), json={
        "doc_type": "invoice", "total": 250.5, "subtotal": 250.5, "contact_id": jpy})
    assert r.status_code == 422 and "minor_unit" in r.text, r.text


# ── Issue 2: semantic history for header-discount edits ───────────────────────

class TestDiscountHistorySummary:
    """A header-discount save renders semantically, not as a dump of recomputed totals."""

    def test_discount_applied_shows_amount_and_total_effect(self):
        # The discount editor re-sends the (unchanged) lines plus every recomputed total.
        summary = _fields_changed_summary({
            "discount": {"old": 0, "new": 500},
            "discount_type": {"old": "flat", "new": "flat"},
            "discount_amount": {"old": 0.0, "new": 500.0},
            "subtotal": {"old": 5500.0, "new": 5500.0},
            "tax": {"old": 385.0, "new": 350.0},
            "total": {"old": 5885.0, "new": 5350.0},
            "line_items": {
                "old": [{"sku": "A", "quantity": 1, "unit_price": 5500, "line_total": 5500}],
                "new": [{"sku": "A", "quantity": 1, "unit_price": 5500, "line_total": 5500}],
            },
        }, "USD")
        assert summary == "Discount Applied: $500.00, Total: $5,885.00 → $5,350.00"
        # None of the noise the user complained about.
        assert "Subtotal" not in summary
        assert "Tax" not in summary
        assert "Lines edited" not in summary

    def test_changing_an_existing_discount_shows_old_to_new(self):
        # Updating 275 -> 550 must show the prior amount too, matching every other field.
        summary = _fields_changed_summary({
            "discount": {"old": 275, "new": 550},
            "discount_type": {"old": "flat", "new": "flat"},
            "discount_amount": {"old": 275.0, "new": 550.0},
            "tax": {"old": 367.06, "new": 346.5},
            "total": {"old": 5590.75, "new": 5296.50},
        }, "USD")
        assert summary == "Discount Applied: $275.00 → $550.00, Total: $5,590.75 → $5,296.50"

    def test_first_discount_application_omits_zero_from_value(self):
        # A brand-new discount (no prior amount) reads as a single figure, not "$0.00 -> $X".
        summary = _fields_changed_summary({
            "discount": {"old": 0, "new": 275},
            "discount_amount": {"old": 0.0, "new": 275.0},
            "total": {"old": 5885.0, "new": 5590.75},
        }, "USD")
        assert summary == "Discount Applied: $275.00, Total: $5,885.00 → $5,590.75"

    def test_discount_removed(self):
        summary = _fields_changed_summary({
            "discount": {"old": 500, "new": 0},
            "discount_amount": {"old": 500.0, "new": 0.0},
            "total": {"old": 5350.0, "new": 5885.0},
        }, "USD")
        assert summary == "Discount Removed, Total: $5,350.00 → $5,885.00"

    def test_unchanged_lines_resend_does_not_say_lines_edited(self):
        # A save that re-sends identical line_items must report nothing for them.
        summary = _fields_changed_summary({
            "subtotal": {"old": 5500.0, "new": 5500.0},
            "tax": {"old": 385.0, "new": 385.0},
            "total": {"old": 5885.0, "new": 5885.0},
            "line_items": {
                "old": [{"sku": "A", "quantity": 1, "line_total": 5500}],
                "new": [{"sku": "A", "quantity": 1, "line_total": 5500}],
            },
        }, "USD")
        assert summary == ""

    def test_line_edit_with_existing_percentage_discount_is_not_a_discount_event(self):
        # Editing a line shifts a percentage discount's *amount* but is not a discount action;
        # it must not be mislabelled "Discount Applied".
        summary = _fields_changed_summary({
            "discount": {"old": 10, "new": 10},
            "discount_type": {"old": "percentage", "new": "percentage"},
            "discount_amount": {"old": 495.0, "new": 550.0},
            "subtotal": {"old": 4950.0, "new": 5500.0},
            "tax": {"old": 346.5, "new": 385.0},
            "total": {"old": 5296.5, "new": 5885.0},
            "line_items": {
                "old": [{"sku": "A", "quantity": 1, "unit_price": 4950, "line_total": 4950}],
                "new": [{"sku": "A", "quantity": 2, "unit_price": 2750, "line_total": 5500}],
            },
        }, "USD")
        assert "Discount Applied" not in summary
        assert "A ×1→2" in summary  # the genuine line change is what is reported

    def test_tax_float_tail_is_formatted_clean(self):
        # Even when tax is shown (non-discount context), the IEEE-754 tail never reaches the user.
        summary = _fields_changed_summary({"tax": {"old": 346.50000000000006, "new": 385.00000000000006}}, "USD")
        assert summary == "Tax: $346.50 → $385.00"


# ── Document-level tax edits read as what the user did ───────────────────────

class TestDocTaxHistorySummary:
    """Removing or adding a document tax names the tax, not a discount or an internal key."""

    # The changeset a line-save writes when the user removes the only document tax: the save
    # also stamps discount_type on a document that never had one.
    _REMOVE_LEVY = {
        "tax": {"old": 10.0, "new": 0.0},
        "total": {"old": 210.0, "new": 200.0},
        "doc_taxes": {
            "old": [{"code": "Levy 5%", "rate": 5.0, "label": "", "order": 1, "amount": 10.0,
                     "is_compound": False}],
            "new": [],
        },
        "discount_type": {"old": None, "new": "flat"},
    }

    def test_removing_a_doc_tax_names_it_and_the_total_effect(self):
        summary = _fields_changed_summary(self._REMOVE_LEVY, "USD")
        assert summary == "Removed Levy 5%, Total: $210.00 → $200.00"

    def test_adding_a_doc_tax_names_it(self):
        summary = _fields_changed_summary({
            "tax": {"old": 0.0, "new": 7.0},
            "total": {"old": 100.0, "new": 107.0},
            "doc_taxes": {"old": [], "new": [{"code": "VAT", "rate": 7.0, "amount": 7.0}]},
        }, "USD")
        assert summary == "Added VAT 7%, Total: $100.00 → $107.00"

    def test_changing_a_doc_tax_rate_names_old_and_new(self):
        summary = _fields_changed_summary({
            "doc_taxes": {"old": [{"code": "VAT", "rate": 7.0}], "new": [{"code": "VAT", "rate": 10.0}]},
        }, "USD")
        assert summary == "Changed VAT 7% → 10%"

    def test_discount_type_stamped_without_any_discount_is_not_a_discount_event(self):
        summary = _fields_changed_summary({
            "discount_type": {"old": None, "new": "flat"},
            "discount": {"old": None, "new": 0},
            "total": {"old": 210.0, "new": 200.0},
        }, "USD")
        assert "Discount" not in summary

    def test_every_list_field_on_a_document_has_a_readable_summary(self):
        # Guard: a list-valued document field must never fall back to its title-cased key
        # ("Doc Taxes updated", "Line Items updated").
        import typing
        from celerp_docs.routes import DocCreatePayload
        from ui.components.activity import _field_name
        list_fields = [name for name, f in DocCreatePayload.model_fields.items()
                       if typing.get_origin(f.annotation) is list]
        assert "doc_taxes" in list_fields
        for name in list_fields:
            entry = {"code": "X", "rate": 1.0, "sku": "X", "name": "X", "quantity": 1}
            summary = _fields_changed_summary({name: {"old": [entry], "new": []}}, "USD")
            assert summary, name
            assert _field_name(name) not in summary, (name, summary)
