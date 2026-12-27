# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""A company from before tax codes upgrades without its books moving. Its purchase withholding
row, saved as a negative rate, becomes a withholding code; a bill that withheld that way keeps
what it owes and what it posted, shows the withholding as withheld rather than as negative tax,
and is flagged until its entry is corrected, which posts on a date the user picks and can be
undone. The upgrade tells the company what it changed until an admin dismisses the notice, and
every new tax route checks the user's role and the company the record belongs to."""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from sqlalchemy import select

from celerp.models.projections import Projection
from l10n_compliance_support import zz_modules  # noqa: F401 (fixture)
from tax_legacy_support import (ledger_rows, old_bill, old_contact, old_invoice, old_item, old_shape_company,
                                upgrade, upgrade_identities)
from tax_money_support import (ISSUE, _key, doc, finalized, get, line, ok, pay, post, rebuild_divergence, role_funds,
                               roles, unbalanced_entries)
from l10n_b_support import ui
from test_company_settings_owners import _user_with_role
from test_helpers import save_taxes

_CORRECTIONS = "/settings/taxes/withholding-corrections"


async def _books_hold(session, auth) -> None:
    """Every posted entry balances, the roles sum to zero and a replay of the ledger builds
    exactly the stored projections."""
    assert await unbalanced_entries(session, auth) == []
    assert round(sum((await roles(session, auth)).values()), 2) == 0
    assert await rebuild_divergence(session, auth["company_id"]) == []


async def _journal(session, auth) -> dict:
    session.expire_all()
    rows = (await session.execute(select(Projection).where(
        Projection.company_id == auth["company_id"], Projection.entity_type == "journal_entry"))).scalars().all()
    return {row.entity_id: row.state for row in rows}


async def _settings(client, auth) -> dict:
    return ok(await client.get("/companies/me", headers=auth["headers"]))["settings"]


def _ref(doc_id: str) -> str:
    return doc_id.split(":", 1)[1]


async def test_legacy_wht_bill_paths_after_upgrade(client, session):
    """An upgraded old-shape bill goes through payment, voided payment, void, unvoid and
    re-finalizing; re-finalizing posts the new shape (input tax in full, the withholding owed to
    the tax office) and clears the flag. Issuing a supplier note against a flagged bill is refused
    with the way to the correction; once corrected it applies at most what the bill owes. The books
    balance and replay to the stored projections after every step."""
    auth = await old_shape_company(session)
    bill = await old_bill(session, auth)
    other = await old_bill(session, auth)
    await upgrade(session, auth)
    await _books_hold(session, auth)

    ok(await pay(client, auth, bill, 1040.0))
    assert (await get(client, auth, bill))["amount_outstanding"] == 0
    await _books_hold(session, auth)

    ok(await post(client, auth, f"/docs/{bill}/void-payment", {"payment_index": 0, "idempotency_key": _key()}))
    assert (await get(client, auth, bill))["amount_outstanding"] == 1040.0
    await _books_hold(session, auth)

    ok(await post(client, auth, f"/docs/{bill}/void"))
    assert (await roles(session, auth))["payable"] == -1040.0  # only the other bill is owed
    await _books_hold(session, auth)

    ok(await post(client, auth, f"/docs/{bill}/unvoid"))
    assert (await roles(session, auth))["payable"] == -2080.0
    await _books_hold(session, auth)

    ok(await post(client, auth, f"/docs/{bill}/revert-to-draft"))
    state = await finalized(client, auth, bill)
    assert not state.get("legacy_wht_entry")
    books = await roles(session, auth)
    assert (books["tax_input"], books["tax_withheld_payable"], books["payable"]) == (110.0, -30.0, -2080.0)
    await _books_hold(session, auth)

    note = {"doc_type": "debit_note", "contact_id": "supplier:1", "original_doc_id": other, "issue_date": "2026-10-01",
            "line_items": [line(1100.0)]}
    draft = ok(await client.post("/docs", headers=auth["headers"], json=note))["id"]
    r = await post(client, auth, f"/docs/{draft}/finalize")
    assert r.status_code == 409
    assert f"Post the withholding correction for bill {_ref(other)} first" in r.text and _CORRECTIONS in r.text
    await _books_hold(session, auth)

    ok(await post(client, auth, f"{_CORRECTIONS}/{other}", {"date": "2026-10-15"}))
    await finalized(client, auth, draft)
    assert (await get(client, auth, other))["amount_outstanding"] == 0  # applied 1040 of the 1100
    await _books_hold(session, auth)


async def test_legacy_wht_correction_entry_and_undo(client, session):
    """The correction for a flagged bill moves its withholding out of input tax into what is owed
    to the tax office, on the date the user picks, and clears the flag; a second try is refused
    and posts nothing. Undo reverses it and flags the bill again. A date in a locked period or
    before the bill is refused."""
    auth = await old_shape_company(session)
    bill = await old_bill(session, auth)
    await upgrade(session, auth)

    listed = ok(await client.get(_CORRECTIONS, headers=auth["headers"]))
    assert [row["doc_id"] for row in listed["bills"]] == [bill]

    before = await roles(session, auth)
    posted = ok(await post(client, auth, f"{_CORRECTIONS}/{bill}", {"date": "2026-10-15"}))
    after = await roles(session, auth)
    assert round(after["tax_input"] - before["tax_input"], 2) == 30.0
    assert round(after["tax_withheld_payable"] - before.get("tax_withheld_payable", 0), 2) == -30.0
    entries = {k: v for k, v in (await _journal(session, auth)).items() if f"{bill}:wht-fix:0" in k}
    assert len(entries) == 1 and next(iter(entries.values()))["ts"].startswith("2026-10-15")
    assert posted == {"entry_id": next(iter(entries))}
    assert next(iter(entries.values()))["memo"] == f"Withholding correction for {_ref(bill)}"
    state = await get(client, auth, bill)
    assert not state.get("legacy_wht_entry") and state["withholding_correction"] == next(iter(entries))

    r = await post(client, auth, f"{_CORRECTIONS}/{bill}", {"date": "2026-10-16"})
    assert r.status_code == 422
    assert len([k for k in await _journal(session, auth) if f"{bill}:wht-fix:" in k]) == 1

    ok(await post(client, auth, f"{_CORRECTIONS}/{bill}/undo"))
    assert await roles(session, auth) == before
    state = await get(client, auth, bill)
    assert state["legacy_wht_entry"] is True and "withholding_correction" not in state

    ok(await post(client, auth, "/accounting/period-lock", {"lock_date": "2026-10-31"}))
    assert (await post(client, auth, f"{_CORRECTIONS}/{bill}", {"date": "2026-10-20"})).status_code == 422
    ok(await post(client, auth, "/accounting/period-lock", {"lock_date": None}))
    assert (await post(client, auth, f"{_CORRECTIONS}/{bill}", {"date": "2026-09-01"})).status_code == 422
    ok(await post(client, auth, f"{_CORRECTIONS}/{bill}", {"date": "2026-11-05"}))
    assert any(f"{bill}:wht-fix:1" in k for k in await _journal(session, auth))
    await _books_hold(session, auth)


async def test_withholding_corrections_page_posts_and_undoes_the_ticked_bills(client, session):
    """The Withholding corrections page posts the ticked bills' corrections on the chosen date and
    lists them as corrected; ticking them there and choosing Undo flags them again."""
    auth = await old_shape_company(session)
    bill = await old_bill(session, auth)
    await upgrade(session, auth)
    before = await roles(session, auth)

    r = await ui(auth, "POST", f"{_CORRECTIONS}/post", data={"selected": bill, "date": "2026-10-15"})
    assert r.status_code == 200 and 'id="corrections-done"' in r.text and 'id="corrections-waiting"' not in r.text
    state = await get(client, auth, bill)
    assert not state.get("legacy_wht_entry") and state["withholding_correction"].endswith(f"{bill}:wht-fix:0")

    r = await ui(auth, "POST", f"{_CORRECTIONS}/undo", data={"selected": bill})
    assert r.status_code == 200 and 'id="corrections-waiting"' in r.text
    assert (await get(client, auth, bill))["legacy_wht_entry"] is True
    assert await roles(session, auth) == before


async def test_legacy_wht_correction_of_a_supplier_credit_note_runs_the_other_way(client, session):
    """A supplier credit note's old entry credited input tax net of the withholding, so its
    correction takes the withholding back out of input tax and off what is owed to the tax
    office; undo puts both back."""
    auth = await old_shape_company(session)
    note = await old_bill(session, auth, doc_type="debit_note")
    await upgrade(session, auth)
    before = await roles(session, auth)
    ok(await post(client, auth, f"{_CORRECTIONS}/{note}", {"date": "2026-10-15"}))
    after = await roles(session, auth)
    assert round(after["tax_input"] - before["tax_input"], 2) == -30.0
    assert round(after["tax_withheld_payable"] - before.get("tax_withheld_payable", 0), 2) == 30.0
    ok(await post(client, auth, f"{_CORRECTIONS}/{note}/undo"))
    assert await roles(session, auth) == before
    await _books_hold(session, auth)


async def test_correction_of_a_foreign_draft_with_no_rate_is_refused_as_not_needed(client, session):
    """A draft bill in another currency with no exchange rate yet withheld nothing, so asking
    for its withholding correction is refused as not needed, never for the missing rate."""
    from ui.i18n import refusal_text

    auth = await old_shape_company(session)
    await upgrade(session, auth)
    bill = await doc(client, auth, "bill", [line(100)], currency="EUR")
    assert not (await get(client, auth, bill)).get("conversion_rate")
    r = await post(client, auth, f"{_CORRECTIONS}/{bill}", {"date": "2026-10-15"})
    assert r.status_code == 422, r.text
    assert "has no withholding correction to post" in refusal_text(r.json()["detail"])


async def test_legacy_wht_correction_keeps_the_line_fund(client, session):
    """With funds on, the correction moves the withholding within the fund of the line that
    withheld it, as a bill finalized today books its withheld tax, and undo moves it back."""
    from test_fund_movements import _setup

    auth = await old_shape_company(session)
    fund = (await _setup(client, auth))["R"]
    bill = await old_bill(session, auth, fund_id=fund)
    await upgrade(session, auth)
    taxes = ("tax_input", "tax_withheld_payable")
    ok(await post(client, auth, f"{_CORRECTIONS}/{bill}", {"date": "2026-10-15"}))
    assert await role_funds(session, auth, *taxes) == {("tax_input", fund): 70.0, ("tax_withheld_payable", fund): -30.0}
    ok(await post(client, auth, f"{_CORRECTIONS}/{bill}/undo"))
    assert await role_funds(session, auth, *taxes) == {("tax_input", fund): 40.0}
    await _books_hold(session, auth)


async def test_migration_negative_rates_to_withholding(client, session):
    """The negative purchase rate becomes a withholding code taken at the document, with a rate
    version of 3 and a migrated id; no negative rate is left. An issued bill now shows tax 70,
    total 1070 and withheld 30, owes the same 1040 and is flagged; a draft is converted without
    the flag; a bill without withholding and every posted entry stay as they were. Running the
    upgrade again writes nothing."""
    from celerp.services.doc_balance import amount_due

    auth = await old_shape_company(session)
    issued = await old_bill(session, auth)
    draft = await old_bill(session, auth, status="draft")
    plain = await old_invoice(session, auth)
    plain_before = await get(client, auth, plain)
    journal_before = await _journal(session, auth)

    await upgrade(session, auth)

    purchase = ok(await client.get("/companies/me/purchasing-taxes", headers=auth["headers"]))
    wht = next(c for c in purchase if c["name"] == "WHT 3%")
    assert (wht["category"], wht["withholding_point"]) == ("withholding", "document")
    assert [v["rate"] for v in wht["versions"]] == [3.0] and re.fullmatch(r"m-[0-9a-f]{12}", wht["id"])
    assert all(v["rate"] >= 0 for c in purchase for v in c["versions"])

    state = await get(client, auth, issued)
    taxes = state["line_items"][0]["taxes"]
    held = next(t for t in taxes if t.get("category") == "withholding")
    assert (held["rate"], held["amount"], held["withholding_point"]) == (3.0, 30.0, "document")
    assert all(t["rate"] >= 0 and t["amount"] >= 0 for t in taxes)
    assert (state["tax"], state["total"], state["withheld"]) == (70.0, 1070.0, 30.0)
    assert state["legacy_wht_entry"] is True
    assert amount_due(state) == 1040.0 == state["amount_outstanding"]

    converted = await get(client, auth, draft)
    assert all(t["rate"] >= 0 for t in converted["line_items"][0]["taxes"])
    assert converted["withheld"] == 30.0 and not converted.get("legacy_wht_entry")
    assert await get(client, auth, plain) == plain_before
    assert await _journal(session, auth) == journal_before

    rows, settings = await ledger_rows(session, auth), await _settings(client, auth)
    await upgrade(session, auth)
    assert await ledger_rows(session, auth) == rows
    assert await _settings(client, auth) == settings
    assert await rebuild_divergence(session, auth["company_id"]) == []


def _negative_rates(state: dict) -> list:
    """Every negative tax rate a document holds: line, document and shipping taxes, line and header tax_rate."""
    lines = [li for li in state.get("line_items") or () if isinstance(li, dict)]
    taxes = [t for held in (*(li.get("taxes") for li in lines), state.get("doc_taxes"), state.get("shipping_taxes"))
             for t in held or ()]
    rates = [*(t.get("rate") for t in taxes), *(li.get("tax_rate") for li in lines), state.get("tax_rate")]
    return [rate for rate in rates if float(rate or 0) < 0]


async def test_migration_moves_a_withholding_held_as_a_document_tax(client, session):
    """A bill whose earlier version held the withholding as a negative tax of the document is moved
    as one that held it on a line: tax 70, total 1070, withheld 30, still owing 1040 and flagged for
    its entry; no negative rate is left, so it can be paid and a draft can be edited."""
    from celerp.services.doc_balance import amount_due

    auth = await old_shape_company(session)
    issued = await old_bill(session, auth, wht="document")
    draft = await old_bill(session, auth, status="draft", wht="document")
    assert _negative_rates(await get(client, auth, issued)) == [-3.0]

    await upgrade(session, auth)

    state = await get(client, auth, issued)
    assert _negative_rates(state) == []
    assert (state["tax"], state["total"], state["withheld"]) == (70.0, 1070.0, 30.0)
    assert state.get("legacy_wht_entry") is True
    assert amount_due(state) == 1040.0 == state["amount_outstanding"]
    converted = await get(client, auth, draft)
    assert _negative_rates(converted) == [] and converted["withheld"] == 30.0
    assert not converted.get("legacy_wht_entry")

    ok(await pay(client, auth, issued, 1040.0))
    ok(await client.patch(f"/docs/{draft}", headers=auth["headers"], json={"notes": "checked"}))
    r = await client.patch(f"/docs/{draft}", headers=auth["headers"], json={"discount": 10.0})
    assert "err_tax_negative" not in r.text, r.text[:300]
    assert await unbalanced_entries(session, auth) == []
    assert await rebuild_divergence(session, auth["company_id"]) == []


async def test_migration_moves_a_withholding_held_as_a_line_tax_rate(client, session):
    """A draft bill whose line held the withholding as a negative ``tax_rate`` with no tax list: the
    3% of 1000 becomes 30 withheld, the bill charges no tax and no negative rate is left."""
    from tax_legacy_support import _emit_doc
    from tax_money_support import ISSUE, SUPPLIER

    auth = await old_shape_company(session)
    draft = "doc:OLD-BILL-RATE"
    await _emit_doc(session, auth, draft, {
        "doc_type": "bill", "status": "draft", "ref_id": "OLD-BILL-RATE", "contact_id": SUPPLIER, "issue_date": ISSUE,
        "currency": "USD", "subtotal": 1000.0, "tax": -30.0, "total": 970.0, "amount_paid": 0.0,
        "amount_outstanding": 0.0,
        "line_items": [{"description": "Service", "quantity": 1, "unit_price": 1000.0, "line_total": 1000.0,
                        "tax_rate": -3.0}]})
    await session.commit()

    await upgrade(session, auth)

    state = await get(client, auth, draft)
    assert _negative_rates(state) == []
    assert (state["tax"], state["total"], state["withheld"]) == (0.0, 1000.0, 30.0)


@pytest.mark.parametrize("discount, due, held", [(0.0, 970.0, 30.0), (100.0, 873.0, 27.0)])
async def test_migration_moves_a_withholding_held_as_a_header_tax_rate(client, session, discount, due, held):
    """A bill whose earlier version held the withholding as a negative header ``tax_rate``, with no
    line or document taxes: the 3% moves into a withholding on the taxable amount (1000, or 900
    after a flat discount of 100), so it still owes what the release computed and no negative rate
    is left."""
    from celerp.services.doc_balance import amount_due
    from tax_legacy_support import _emit_doc
    from tax_money_support import ISSUE, SUPPLIER

    auth = await old_shape_company(session)
    bill = "doc:OLD-BILL-HDR"
    await _emit_doc(session, auth, bill, {
        "doc_type": "bill", "status": "draft", "ref_id": "OLD-BILL-HDR", "contact_id": SUPPLIER, "issue_date": ISSUE,
        "currency": "USD", "subtotal": 1000.0, "tax_rate": -3.0, "discount": discount, "discount_type": "flat",
        "discount_amount": discount, "tax": -held, "total": due, "amount_paid": 0.0, "amount_outstanding": 0.0,
        "line_items": [{"description": "Service", "quantity": 1, "unit_price": 1000.0, "line_total": 1000.0}]})
    await session.commit()

    await upgrade(session, auth)

    state = await get(client, auth, bill)
    assert _negative_rates(state) == []
    withholding = [(t["rate"], t["amount"]) for t in state.get("doc_taxes") or () if t.get("category") == "withholding"]
    assert withholding == [(3.0, held)], state.get("doc_taxes")
    assert (state["total"] - state["withheld"], state["withheld"]) == (due, held)
    assert amount_due({**state, "status": "final"}) == due


async def test_projection_rebuild_matches_stored(client, session, zz_modules):
    """After the upgrade's events, the tax identity move included, and after a tax return is
    prepared and filed, a replay of the ledger builds the stored projections; a projection changed
    behind the ledger's back is reported."""
    from celerp.services.company_lock import lock_company
    from test_l10n_tax_returns import _file, _issued, _ph, _prepare, day, period

    auth = await old_shape_company(session)
    bill = await old_bill(session, auth)
    await old_invoice(session, auth)
    await old_contact(session, auth, "Buyer", "TIN-1")
    await upgrade(session, auth)
    await upgrade_identities(session, auth)
    assert await rebuild_divergence(session, auth["company_id"]) == []

    filer, c = await _ph(client, session)
    per = period("zzPH")
    await _issued(client, filer, "invoice", [line(100.0, c["vat"])], day())
    ok(await _file(client, filer, "2550Q", per, (await _prepare(client, filer, "2550Q", per))["digest"]))
    assert await rebuild_divergence(session, filer["company_id"]) == []

    await lock_company(session, auth["company_id"])
    row = (await session.execute(select(Projection).where(
        Projection.company_id == auth["company_id"], Projection.entity_id == bill))).scalar_one()
    row.state = {**row.state, "withheld": 0.0}
    await session.commit()
    assert await rebuild_divergence(session, auth["company_id"]) == [bill]


async def test_upgrade_keeps_the_seeded_country_and_dated_rows(client, session):
    """A company an earlier version seeded from a country pack keeps that country as its
    localization, takes its country from its default location's address, and gives a row the
    category of the pack code with its name and rate; a row already holding dated rates is kept
    as it is."""
    from celerp.models.company import Location
    from celerp.services.company_lock import locked_company

    auth = await old_shape_company(session)
    row = await locked_company(session, auth["company_id"])
    session.add(Location(company_id=auth["company_id"], name="Head office", type="office",
                         address={"country": "th"}, is_default=True))
    dated = {"id": "kept-1", "name": "Import VAT", "tax_type": "purchase", "category": "standard",
             "versions": [{"rate": 7.0, "valid_to": "2026-12-31"}, {"rate": 8.0, "valid_from": "2027-01-01"}]}
    row.settings = {**row.settings, "taxes_seeded_for": "TH", "taxes": [*row.settings["taxes"], {
                        "name": "Exempt", "rate": 1.0, "tax_type": "sales", "is_default": False, "description": ""}],
                    "purchasing_taxes": [*row.settings["purchasing_taxes"], dated]}
    await session.commit()
    await upgrade(session, auth)

    settings = await _settings(client, auth)
    assert settings["localization"] == {"country": "TH"} and "taxes_seeded_for" not in settings
    assert settings["country"] == "TH"
    categories = {c["name"]: c["category"] for c in settings["taxes"] + settings["purchasing_taxes"]}
    assert categories["VAT 7%"] == "standard"  # the pack's VAT 7% at 7
    assert categories["Exempt"] is None  # the pack's Exempt is at 0, not 1
    assert categories["Input VAT 7%"] is None and categories["Mystery 5%"] is None  # no pack code by that name
    kept = next(c for c in settings["purchasing_taxes"] if c["name"] == "Import VAT")
    assert (kept["id"], kept["category"]) == ("kept-1", "standard")
    assert [(v["rate"], v["valid_from"], v["valid_to"]) for v in kept["versions"]] == [
        (7.0, None, "2026-12-31"), (8.0, "2027-01-01", None)]


# The tax settings v2.10.0's own settings API stored, and the total it gave a new invoice and a new
# bill of one 100.00 line starting with that company's default taxes.
_V2100 = json.loads((Path(__file__).parent / "fixtures" / "v2100_tax_settings.json").read_text(encoding="utf-8"))


async def _new_total(client, auth, settings: dict, doc_type: str) -> float:
    """The total of a new document of one 100.00 line carrying the company's default taxes."""
    from celerp.tax_regimes import default_line_taxes, side_taxes, tax_day

    taxes = default_line_taxes(side_taxes(settings, doc_type), doc_type, tax_day({"issue_date": ISSUE}), doc=None)
    new = await doc(client, auth, doc_type, [
        {"description": "Service", "quantity": 1, "unit_price": 100, "taxes": taxes}], currency="USD")
    return (await get(client, auth, new))["total"]


@pytest.mark.parametrize("case", list(_V2100))
async def test_a_company_v2100_wrote_charges_the_same_tax_after_the_upgrade(client, session, case):
    """Whatever tax list v2.10.0 stored, the company upgrades, keeps every tax with its full name,
    description and rate, charges a new invoice and a new bill what v2.10.0 charged, and can save
    its lists again."""
    from celerp.services.company_lock import locked_company
    from celerp.tax_regimes import purchasing_taxes, sales_taxes

    stored, totals = _V2100[case]["settings"], _V2100[case]["totals"]
    auth = await old_shape_company(session)
    row = await locked_company(session, auth["company_id"])
    row.settings = {**{k: v for k, v in row.settings.items() if k not in ("taxes", "purchasing_taxes")}, **stored}
    await session.commit()
    await upgrade(session, auth)

    settings = await _settings(client, auth)
    assert {kind: await _new_total(client, auth, settings, kind) for kind in totals} == totals
    old_sales = stored["taxes"]
    for old, new, side in ((old_sales, sales_taxes(settings), "sales"),
                           (stored.get("purchasing_taxes", old_sales), purchasing_taxes(settings), "purchase")):
        assert [(t["rate"], t["description"]) for t in old] == [
            (t["versions"][0]["rate"], t["description"]) for t in new]
        assert all(t["name"].startswith(o["name"]) for o, t in zip(old, new))
        assert (await save_taxes(client, auth["headers"], new, side)).status_code == 200


async def test_a_company_that_never_stored_a_tax_list_upgrades_with_its_bills(client, session):
    """It keeps reading the generic list, whose rows hold no id, and its withholding still moves."""
    from celerp.services.company_lock import locked_company

    auth = await old_shape_company(session)
    row = await locked_company(session, auth["company_id"])
    row.settings = {k: v for k, v in row.settings.items() if k not in ("taxes", "purchasing_taxes")}
    await session.commit()
    bill = await old_bill(session, auth)
    await upgrade(session, auth)

    settings = await _settings(client, auth)
    assert "taxes" not in settings and "purchasing_taxes" not in settings
    state = await get(client, auth, bill)
    assert (state["withheld"], state["total"], state["amount_outstanding"]) == (30.0, 1070.0, 1040.0)


async def test_a_reference_by_name_follows_its_tax_through_the_upgrade(client, session):
    """An item naming a tax keeps it: the first tax of that name, which is the one a name meant,
    also when the name is long and when purchases use the sales list."""
    from celerp.services.company_lock import locked_company

    auth = await old_shape_company(session)
    name = "V" * 65
    row = await locked_company(session, auth["company_id"])
    row.settings = {**{k: v for k, v in row.settings.items() if k != "purchasing_taxes"}, "taxes": [
        {"name": name, "rate": 7.0}, {"name": "VAT", "rate": 5.0}, {"name": "VAT", "rate": 7.0, "is_default": True},
        {"name": "VAT 7%", "rate": 1.0}]}
    await session.commit()
    item = await old_item(client, auth, "OLD-1", [name, "VAT", "VAT 7%"])
    notice = await upgrade(session, auth)

    taxes = (await _settings(client, auth))["taxes"]
    assert [(t["name"], t["versions"][0]["rate"], t["is_default"]) for t in taxes] == [
        (name, 7.0, False), ("VAT", 5.0, False), ("VAT 7% (2)", 7.0, True), ("VAT 7%", 1.0, False)]
    state = (await session.get(Projection, (auth["company_id"], item))).state
    assert state["tax_codes"] == [taxes[0]["id"], taxes[1]["id"], taxes[3]["id"]]
    assert notice["unmatched_item_tax_codes"] == 0 and notice["codes_without_category"] == 4


async def test_upgrade_notice_lists_migration_outcomes(client, session):
    """The upgrade notice counts what needs the company's attention: no country chosen, codes
    no category fits, posting roles it could not map, bills awaiting their withholding
    correction and item tax codes that match no code."""
    auth = await old_shape_company(session, restored_elsewhere=True)
    await old_bill(session, auth)
    await old_item(client, auth, "KNOWN", ["VAT 7%"])
    await old_item(client, auth, "GONE", ["Gone 9%"])
    counts = await upgrade(session, auth)

    expected = {"country_missing": True, "codes_without_category": 3, "unmapped_roles": ["tax_withheld_payable"],
                "bills_awaiting_correction": 1, "unmatched_item_tax_codes": 1}
    assert counts == expected
    settings = await _settings(client, auth)
    assert settings["upgrade_notice"] == expected and not settings.get("upgrade_notice_dismissed")


async def test_upgrade_notice_dismiss_sets_company_flag(client, session):
    """An operator cannot dismiss the notice; an admin's dismiss hides it for every user of the
    company and keeps the counts for the localization page."""
    auth = await old_shape_company(session)
    await old_bill(session, auth)
    counts = await upgrade(session, auth)
    operator = await _user_with_role(client, session, auth["headers"], "operator")

    r = await client.post("/settings/taxes/upgrade-notice/dismiss", headers=operator)
    assert r.status_code == 403
    assert not (await _settings(client, auth)).get("upgrade_notice_dismissed")

    ok(await post(client, auth, "/settings/taxes/upgrade-notice/dismiss"))
    settings = await _settings(client, auth)
    assert settings["upgrade_notice_dismissed"] is True and settings["upgrade_notice"] == counts

    # Undo shows it again, to every user of the company.
    ok(await post(client, auth, "/settings/taxes/upgrade-notice/dismiss", {"dismissed": False}))
    settings = await _settings(client, auth)
    assert settings["upgrade_notice_dismissed"] is False and settings["upgrade_notice"] == counts



async def test_upgrade_banner_close_on_the_dashboard_dismisses_it_for_the_company(client, session):
    """Closing the tax upgrade banner on the dashboard records the dismissal on the company and
    leaves an Undo in its place, which brings the banner back with its links."""
    auth = await old_shape_company(session)
    await old_bill(session, auth)
    await upgrade(session, auth)

    r = await ui(auth, "POST", "/settings/taxes/upgrade-notice/dismiss")
    assert r.status_code == 200 and 'id="tax-upgrade-banner"' in r.text
    assert 'hx-post="/settings/taxes/upgrade-notice/undo"' in r.text
    assert (await _settings(client, auth))["upgrade_notice_dismissed"] is True

    r = await ui(auth, "POST", "/settings/taxes/upgrade-notice/undo")
    assert r.status_code == 200 and 'href="/settings/taxes/withholding-corrections"' in r.text
    assert 'hx-post="/settings/taxes/upgrade-notice/dismiss"' in r.text
    assert (await _settings(client, auth))["upgrade_notice_dismissed"] is False


async def _identity_company(client, session) -> dict:
    """A zzPH company (default scheme ph-tin) whose settings and contacts are in the earlier
    shape: one free-text tax id each."""
    from celerp.services.company_lock import locked_company
    from l10n_b_support import zz_company

    auth = await zz_company(client, session)
    row = await locked_company(session, auth["company_id"])
    row.settings = {**row.settings, "tax_id": "123456789"}
    await session.commit()
    return auth


async def test_migration_tax_id_to_default_scheme(client, session):
    """Each non-empty tax id becomes one row: under the pack's default scheme for the company and
    for a contact in the pack country or with no address country, whole under "other" for a
    foreign contact or a value over 64 characters; an empty one gives no row. The key leaves the
    settings and the contacts, a replay of the ledger builds the stored contacts and a re-run
    adds nothing."""
    auth = await _identity_company(client, session)
    long_value = "9" * 70
    contacts = {
        "domestic": await old_contact(session, auth, "Domestic", "987654321", "zzPH"),
        "no address": await old_contact(session, auth, "No address", "111222333"),
        "foreign": await old_contact(session, auth, "Foreign", "B12345678", "zzES"),
        "long": await old_contact(session, auth, "Long", long_value, "zzPH"),
        "empty": await old_contact(session, auth, "Empty", ""),
    }
    await upgrade_identities(session, auth)

    def _one(scheme: str, number: str) -> list[dict]:
        return [{"scheme": scheme, "number": number, "label": "", "valid_from": None}]

    settings = await _settings(client, auth)
    assert "tax_id" not in settings
    assert settings["tax_ids"] == _one("ph-tin", "123456789")
    expected = {"domestic": _one("ph-tin", "987654321"), "no address": _one("ph-tin", "111222333"),
                "foreign": _one("other", "B12345678"), "long": _one("other", long_value), "empty": []}
    for case, cid in contacts.items():
        state = ok(await client.get(f"/crm/contacts/{cid}", headers=auth["headers"]))
        assert (state.get("tax_ids") or []) == expected[case], case
        assert "tax_id" not in state, case
    assert await rebuild_divergence(session, auth["company_id"]) == []

    rows = await ledger_rows(session, auth)
    await upgrade_identities(session, auth)
    assert await ledger_rows(session, auth) == rows
    assert (await _settings(client, auth))["tax_ids"] == settings["tax_ids"]


async def test_upgrade_notice_counts_identities(client, session):
    """The identity move adds its counts to the upgrade notice, moved and to check (the rows put
    under "other"), and the banner lists them linking to the contacts even when the earlier
    notice was dismissed."""
    from ui.routes.dashboard import _tax_upgrade_banner
    from fasthtml.common import to_xml

    auth = await _identity_company(client, session)
    await old_contact(session, auth, "Domestic", "987654321", "zzPH")
    await old_contact(session, auth, "Foreign", "B12345678", "zzES")
    await old_contact(session, auth, "Empty", "")
    ok(await post(client, auth, "/settings/taxes/upgrade-notice/dismiss"))

    counts = await upgrade_identities(session, auth)
    assert counts == {"tax_identities_moved": 3, "tax_identities_to_check": 1}
    settings = await _settings(client, auth)
    assert {k: settings["upgrade_notice"][k] for k in counts} == counts
    banner = to_xml(_tax_upgrade_banner(settings, "admin"))
    assert 'href="/contacts"' in banner
    assert re.search(r">[^<]*\b3\b[^<]*</a>", banner) and re.search(r">[^<]*\b1\b[^<]*</a>", banner), banner

_ROUTES = [  # (method, path, minimum role, body)
    ("post", "/settings/taxes/localization/preview", "admin", None),
    ("post", "/settings/taxes/localization/confirm", "admin", {"binding": "x", "idempotency_key": "k"}),
    ("post", "/settings/taxes/localization/undo", "admin", {"operation_id": "op"}),
    ("post", "/settings/taxes/upgrade-notice/dismiss", "admin", None),
    ("get", "/settings/taxes/rate-review/op", "operator", None),
    ("post", "/settings/taxes/rate-review/op/apply", "operator", {"item_ids": [], "binding": "x"}),
    ("post", "/settings/taxes/rate-review/op/undo", "operator", None),
    ("post", "/settings/taxes/cash-basis/preview", "manager", None),
    ("post", "/settings/taxes/cash-basis/confirm", "manager", {"binding": "x", "idempotency_key": "k"}),
    ("get", _CORRECTIONS, "manager", None),
    ("post", f"{_CORRECTIONS}/doc:none", "manager", {"date": "2026-10-15"}),
    ("post", f"{_CORRECTIONS}/doc:none/undo", "manager", None),
]
_BELOW = {"operator": "viewer", "manager": "operator", "admin": "manager"}


async def test_permissions_new_routes(client, session):
    """Each new tax route refuses the role one below its minimum and lets its minimum through;
    another company's operation and bill are not found."""
    auth = await old_shape_company(session)
    users = {role: await _user_with_role(client, session, auth["headers"], role)
             for role in ("viewer", "operator", "manager")}
    users["admin"] = auth["headers"]
    for method, path, role, body in _ROUTES:
        kw = {"json": body} if body is not None else {}
        below = await getattr(client, method)(path, headers=users[_BELOW[role]], **kw)
        assert below.status_code == 403, (path, below.status_code)
        at = await getattr(client, method)(path, headers=users[role], **kw)
        assert at.status_code != 403, (path, at.text)

    other = await old_shape_company(session)
    foreign_bill = await old_bill(session, other)
    await upgrade(session, other)
    r = await client.patch("/companies/me", headers=other["headers"], json={"settings": {"country": "TH"}})
    assert r.status_code == 200, r.text
    preview = ok(await post(client, other, "/settings/taxes/localization/preview"))
    applied = ok(await post(client, other, "/settings/taxes/localization/confirm",
                            {"binding": preview["fingerprint"], "idempotency_key": _key()}))
    r = await client.get(f"/settings/taxes/rate-review/{applied['operation_id']}", headers=auth["headers"])
    assert r.status_code == 404
    r = await post(client, auth, f"{_CORRECTIONS}/{foreign_bill}", {"date": "2026-10-15"})
    assert r.status_code == 404
