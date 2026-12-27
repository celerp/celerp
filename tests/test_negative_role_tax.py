# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""A document accepted when it is written can post. Its taxes post by role (output tax on a sale or
a credit note, input tax on a bill, the tax a customer withholds on the whole document), and a role
whose taxes add up below zero cannot post: a positive rate on a discount line or an allowance larger
than what it sits beside gives that. Such a document is refused when it is written, at every door
that writes one (created, edited, converted from a list, imported, migrated, received as an
e-invoice), naming the tax and what to change, and nothing is kept. A negative group beside a larger
positive one on the same role adds up above zero and posts as before."""
import uuid
from decimal import Decimal as D

import pytest
from sqlalchemy import select

from l10n_b_support import zz_company
from l10n_compliance_support import zz_modules  # noqa: F401 (fixture)
from test_l10n_tax_returns import day, period
from tax_money_support import ISSUE, SUPPLIER, code, codes, company, get, line, ok, patch_doc, post, roles
from test_helpers import TAX_LIST_PATHS

REFUSED = "documents.err_tax_role_negative"
RATE = 1.1  # a foreign document's conversion rate to the books' currency (USD)
# Each case's lines as (price, code names): the role's taxes add up above zero, to zero, below zero,
# or hold a negative group beside a larger positive one (control).
NETS = {
    "above": [(100.0, "v")],
    "zero": [(10.0, "v"), (-10.0, "v"), (100.0, "e")],
    "below": [(10.0, "v"), (-20.0, "v"), (100.0, "e")],
    "control": [(100.0, "v"), (-20.0, "r")],
}
WITHHELD = {
    "below": [(100.0, "v"), (-30.0, "v", "w"), (10.0, "e")],
    "control": [(100.0, "v", "w"), (-30.0, "v", "w")],
}
# The role a document type's tax posts to, and the sign its balance (debit less credit) carries.
ROLE = {"invoice": ("tax_output", -1), "credit_note": ("tax_output", 1), "bill": ("tax_input", 1)}


async def _codes(client, auth, side: str, *extra: dict) -> dict:
    listed = ok(await client.get(f"/companies/me/{'purchasing' if side == 'purchase' else 'sales'}-taxes",
                                 headers=auth["headers"])) if side == "purchase" else []
    rows = [code("v", 12, side), code("r", 5, side), code("e", 0, side, "exempt"), *extra]
    if side == "sales":
        rows.append(code("w", 2, side, "withholding", withholding_point="document"))
    saved = await codes(client, auth, [*listed, *rows], side)
    return {name: row["id"] for name, row in saved.items()}


def _lines(rows: list[tuple], ids: dict) -> list[dict]:
    return [line(price, *(ids[n] for n in names)) for price, *names in rows]


def _body(doc_type: str, lines: list[dict], currency: str) -> dict:
    body = {"doc_type": doc_type, "issue_date": ISSUE, "line_items": lines, "currency": currency}
    if currency != "USD":
        body["conversion_rate"] = RATE
    if doc_type == "bill":
        body["contact_id"] = SUPPLIER
    return body


async def _docs(session, auth) -> list[dict]:
    from celerp.models.projections import Projection
    session.expire_all()
    rows = (await session.execute(select(Projection).where(
        Projection.company_id == auth["company_id"], Projection.entity_type == "doc"))).scalars().all()
    return [row.state for row in rows]


def _refused(r) -> None:
    assert r.status_code == 422, (r.status_code, r.text[:300])
    assert r.json()["detail"]["message_key"] == REFUSED, r.text[:300]


async def _posts(client, session, auth, doc_id: str, role: str, sign: int, figure: str = "tax") -> None:
    """Finalize answers 200 and the role's balance is the document's figure in the books' currency."""
    cur = await get(client, auth, doc_id)
    r = await post(client, auth, f"/docs/{doc_id}/finalize")
    assert r.status_code == 200, f"accepted when written, never posts: {r.text[:300]}"
    rate = float(cur.get("conversion_rate") or 1)
    expected = round(float(cur.get(figure) or 0) * rate, 2)
    assert abs(round((await roles(session, auth)).get(role, 0), 2) - sign * expected) <= 0.01, (
        role, await roles(session, auth), cur.get(figure))


@pytest.mark.parametrize("currency", ["USD", "EUR"])
@pytest.mark.parametrize("net", list(NETS))
@pytest.mark.parametrize("doc_type", list(ROLE))
async def test_a_written_document_posts_its_tax_on_each_role_or_is_refused(client, session, doc_type, net, currency):
    auth = await company(session, "USD")
    ids = await _codes(client, auth, "purchase" if doc_type == "bill" else "sales")
    r = await client.post("/docs", headers=auth["headers"], json=_body(doc_type, _lines(NETS[net], ids), currency))
    if net == "below":
        _refused(r)
        assert await _docs(session, auth) == []
        return
    assert r.status_code == 200, r.text[:300]
    await _posts(client, session, auth, r.json()["id"], *ROLE[doc_type])


@pytest.mark.parametrize("currency", ["USD", "EUR"])
@pytest.mark.parametrize("net", list(WITHHELD))
async def test_a_written_invoice_posts_the_tax_withheld_on_it_or_is_refused(client, session, net, currency):
    auth = await company(session, "USD")
    ids = await _codes(client, auth, "sales")
    r = await client.post("/docs", headers=auth["headers"], json=_body("invoice", _lines(WITHHELD[net], ids), currency))
    if net == "below":
        _refused(r)
        assert await _docs(session, auth) == []
        return
    assert r.status_code == 200, r.text[:300]
    await _posts(client, session, auth, r.json()["id"], "tax_withheld_credit", 1, "withheld")


async def test_a_tax_withheld_at_payment_whose_lines_net_below_zero_changes_nothing_the_document_books(client, session):
    """A withholding code at point payment on a line is no role of the document's entry: the payer
    records what was withheld with each payment, above zero. So its net over the lines, even below
    zero, leaves the document's tax, total, amount due and posted entry as they are without it."""
    figures = []
    for with_code in (True, False):
        auth = await company(session, "USD")
        ids = await _codes(client, auth, "sales", code("p", 2, "sales", "withholding", withholding_point="payment"))
        rows = [(100.0, "v"), (-30.0, "v", "p")] if with_code else [(100.0, "v"), (-30.0, "v")]
        r = await client.post("/docs", headers=auth["headers"], json=_body("invoice", _lines(rows, ids), "USD"))
        assert r.status_code == 200, r.text[:300]
        cur = await get(client, auth, r.json()["id"])
        if with_code:
            assert sum(t["amount"] for li in cur["line_items"] for t in li["taxes"] if t.get("code") == "p") < 0
        assert (await post(client, auth, f"/docs/{r.json()['id']}/finalize")).status_code == 200
        figures.append(({k: cur.get(k) for k in ("tax", "total", "withheld", "amount_due")},
                        {k: round(v, 2) for k, v in (await roles(session, auth)).items()}))
    assert figures[0] == figures[1], figures


@pytest.mark.parametrize("net", ["below", "control"])
async def test_an_edited_draft_whose_tax_adds_up_below_zero_is_refused(client, session, net):
    auth = await company(session, "USD")
    ids = await _codes(client, auth, "sales")
    r = await client.post("/docs", headers=auth["headers"], json=_body("invoice", _lines(NETS["above"], ids), "USD"))
    assert r.status_code == 200, r.text[:300]
    doc_id = r.json()["id"]
    before = await get(client, auth, doc_id)
    r = await patch_doc(client, auth, doc_id, "line_items", _lines(NETS[net], ids))
    if net == "below":
        _refused(r)
        after = await get(client, auth, doc_id)
        assert (after["tax"], after["line_items"]) == (before["tax"], before["line_items"])
        return
    assert r.status_code == 200, r.text[:300]
    await _posts(client, session, auth, doc_id, *ROLE["invoice"])


@pytest.mark.parametrize("net", ["below", "control"])
async def test_a_list_whose_tax_adds_up_below_zero_never_becomes_an_invoice(client, session, net):
    auth = await company(session, "USD")
    rates = {"v": 12.0, "r": 5.0}
    lines = [{"description": "Service", "quantity": 1, "unit_price": price,
              "taxes": [{"code": n, "rate": rates[n], "amount": round(price * rates[n] / 100, 2)} for n in names
                        if n in rates]} for price, *names in NETS[net]]
    made = await client.post("/lists", headers=auth["headers"], json={
        "list_type": "quotation", "currency": "USD", "line_items": lines})
    if made.status_code == 422:
        assert net == "below", made.text[:300]
        _refused(made)
        return
    assert made.status_code in (200, 201), made.text[:300]
    list_id = made.json().get("id") or made.json().get("entity_id")
    assert (await client.post(f"/lists/{list_id}/finalize", headers=auth["headers"])).status_code == 200
    r = await client.post(f"/lists/{list_id}/convert", headers=auth["headers"], json={"target_type": "invoice"})
    if net == "below":
        _refused(r)
        assert await _docs(session, auth) == []
        return
    assert r.status_code == 200, r.text[:300]
    await _posts(client, session, auth, r.json()["target_doc_id"], *ROLE["invoice"])


def _imported_line(price: float, amount: float | None) -> dict:
    taxes = [{"code": "VAT", "rate": 12.0, "amount": amount}] if amount is not None else []
    return {"description": "Service", "quantity": 1, "unit_price": price, "line_total": price, "taxes": taxes}


@pytest.mark.parametrize("door", ["single", "batch"])
@pytest.mark.parametrize("net", ["below", "control"])
async def test_an_imported_document_whose_tax_adds_up_below_zero_is_refused(client, session, zz_modules, door, net):
    auth = await zz_company(client, session, "zzPH", "USD")
    lines = ([_imported_line(10.0, 1.2), _imported_line(-20.0, -2.4), _imported_line(100.0, None)] if net == "below"
             else [_imported_line(100.0, 12.0), _imported_line(-20.0, -2.4)])
    tax = sum(t["amount"] for li in lines for t in li["taxes"])
    total = sum(li["line_total"] for li in lines) + tax
    rec = {"entity_id": f"doc:INV-IMP-{uuid.uuid4().hex[:6]}", "event_type": "doc.created", "source": "test",
           "idempotency_key": uuid.uuid4().hex,
           "data": {"doc_type": "invoice", "status": "draft", "currency": "USD", "issue_date": ISSUE,
                    "line_items": lines, "subtotal": total - tax, "tax": tax, "total": total,
                    "amount_outstanding": total}}
    if door == "batch":
        r = await client.post("/docs/import/batch", headers=auth["headers"], json={"records": [rec]})
        assert r.status_code == 200, r.text[:300]
        if net == "below":
            assert r.json()["created"] == 0 and REFUSED in r.text, r.text[:300]
    else:
        r = await client.post("/docs/import", headers=auth["headers"], json=rec)
        if net == "below":
            _refused(r)
    if net == "below":
        assert (await client.get(f"/docs/{rec['entity_id']}", headers=auth["headers"])).status_code == 404
        return
    assert r.status_code == 200, r.text[:300]
    await _posts(client, session, auth, rec["entity_id"], *ROLE["invoice"])


def _received(case: str):
    from test_einvoice_category_conservation import _invoice

    return {
        "allowance above its group": _invoice((("10.00", "S", 21), ("100.00", "E", 0)), allowances=(("20.00", "S", 21),)),
        "allowance in a group with no line": _invoice((("100.00", "E", 0),), allowances=(("20.00", "S", 21),)),
        "control: allowance above every line, inside its group": _invoice(
            (("10.00", "S", 21), ("5.00", "S", 21), ("100.00", "E", 0)), allowances=(("12.00", "S", 21),)),
        "control: allowance equal to its group": _invoice(
            (("10.00", "S", 21), ("100.00", "E", 0)), allowances=(("10.00", "S", 21),)),
        "control: zero-rate allowance above its group": _invoice(
            (("10.00", "Z", 0), ("100.00", "S", 21)), allowances=(("20.00", "Z", 0),)),
    }[case]


@pytest.mark.parametrize("fmt", ["ubl", "cii"])
@pytest.mark.parametrize("case", ["allowance above its group", "allowance in a group with no line",
                                  "control: allowance above every line, inside its group",
                                  "control: allowance equal to its group",
                                  "control: zero-rate allowance above its group"])
async def test_a_received_e_invoice_whose_tax_adds_up_below_zero_is_refused_at_receipt(client, session, fmt, case):
    from test_einvoice_category_conservation import _book, _import, _written

    auth = await zz_company(client, session, "zzES", "EUR")
    r = await _import(client, auth, _written(fmt, _received(case)))
    if not case.startswith("control"):
        _refused(r)
        assert ok(await client.get("/docs/received", headers=auth["headers"]))["items"] == []
        return
    assert r.status_code == 302, r.text[:300]
    bill = await _book(client, auth, r.headers["location"].rsplit("/", 1)[-1])
    await _posts(client, session, auth, bill["id"], *ROLE["bill"])


# A received reverse-charge (AE) group: the reader holds it at 0% (a rate on it is refused as
# unreadable), so the bill it books carries no self-assessed tax until the user picks the company's
# reverse-charge code for it. An allowance above the group then nets that tax below zero.
AE_GROUPS = {"below": ((("10.00", "AE", 0), ("100.00", "E", 0)), (("20.00", "AE", 0),)),
             "control": ((("100.00", "AE", 0),), (("20.00", "AE", 0),))}


@pytest.mark.parametrize("net", list(AE_GROUPS))
@pytest.mark.parametrize("fmt", ["ubl", "cii"])
async def test_a_received_reverse_charge_group_is_refused_when_its_self_assessed_tax_nets_below_zero(
        client, session, fmt, net):
    from test_einvoice_category_conservation import _book, _import, _invoice, _written

    auth = await zz_company(client, session, "zzES", "EUR")
    lines, allowances = AE_GROUPS[net]
    charged_ae = _invoice(tuple((a, c, 21 if c == "AE" else r) for a, c, r in lines),
                          allowances=tuple((a, c, 21) for a, c, _ in allowances))
    r = await _import(client, auth, _written(fmt, charged_ae))
    assert (r.status_code, r.json()["detail"]["message_key"]) == (422, "exchange.err_unreadable"), r.text[:300]
    assert ok(await client.get("/docs/received", headers=auth["headers"]))["items"] == []
    r = await _import(client, auth, _written(fmt, _invoice(lines, allowances=allowances)))
    assert r.status_code == 302, r.text[:300]
    bill = await _book(client, auth, r.headers["location"].rsplit("/", 1)[-1])
    listed = ok(await client.get(TAX_LIST_PATHS["purchase"], headers=auth["headers"]))
    rc = next(row["id"] for row in listed if row.get("category") == "reverse_charge")
    picked = [{**li, "taxes": [{"code_id": rc}] if any(t.get("code") == "AE" for t in li["taxes"]) else li["taxes"]}
              for li in bill["line_items"]]
    r = await patch_doc(client, auth, bill["id"], "line_items", picked)
    if net == "below":
        _refused(r)
        assert (await get(client, auth, bill["id"]))["line_items"] == bill["line_items"]
        return
    assert r.status_code == 200, r.text[:300]
    done = await post(client, auth, f"/docs/{bill['id']}/finalize")
    assert done.status_code == 200, done.text[:300]
    held = await roles(session, auth)
    assert (round(held.get("tax_input", 0), 2), round(held.get("tax_output", 0), 2)) == (16.8, -16.8), held


def test_a_migrated_document_whose_tax_adds_up_below_zero_is_refused():
    from datetime import date
    from types import SimpleNamespace

    from celerp.importers.schema import CIFDocument, CIFLineItem, CIFLineTax
    from celerp_docs.migration_sink import DocImportRecord, _doc_record

    vat = {"name": "VAT", "tax_type": "purchase", "category": "standard", "versions": [{"rate": 12.0}]}

    def taxed(price: str, tax: str | None) -> CIFLineItem:
        return CIFLineItem(account_external_id="5000", description="Consulting", quantity=D("1"), unit_price=D(price),
                           total_price=D(price), taxes=[CIFLineTax(tax_code_external_id="t1", tax_account_external_id="2100", amount=D(tax))]
                           if tax else [])

    def migrated(lines: list[CIFLineItem]):
        tax = sum((t.amount for li in lines for t in li.taxes), D(0))
        total = sum((li.total_price for li in lines), D(0)) + tax
        record = CIFDocument(
            source_system="odoo", source_type="Bill", source_external_id="bill-1", doc_type="bill",
            status="awaiting_payment", ref="BILL-1", issue_date="2024-03-04", total=total, tax_total=tax,
            amount_paid=D("0"), amount_outstanding=total, line_items=lines)
        context = SimpleNamespace(run_id=uuid.uuid4(), company_id=uuid.uuid4(), idempotency_key=lambda r, op: f"k:{op}")
        return _doc_record(context, record, "USD", {}, {}, {}, {"5000": "5000", "2100": "2100"}, {"t1": vat}, date(2024, 3, 4), {})

    assert isinstance(migrated([taxed("100.00", "12.00"), taxed("-20.00", "-2.40")]), DocImportRecord)
    refused = migrated([taxed("10.00", "1.20"), taxed("-20.00", "-2.40"), taxed("100.00", None)])
    assert isinstance(refused, dict) and refused["message_key"] == REFUSED, refused


# One posting target below zero while the document's tax is above zero: an accrual code beside a
# cash-basis code (its own pending role) or a code naming its own account, below zero on its own.
TARGETS = {
    "cash basis": {"cash_basis": True},
    "own account": {"output_account": "4100", "input_account": "5100"},
}


@pytest.mark.parametrize("net", ["below", "control"])
@pytest.mark.parametrize("target", list(TARGETS))
@pytest.mark.parametrize("doc_type", ["invoice", "bill"])
async def test_a_target_below_zero_beside_a_larger_tax_elsewhere_is_refused(client, session, zz_modules, doc_type,
                                                                            target, net):
    side = "purchase" if doc_type == "bill" else "sales"
    auth = await zz_company(client, session, "zzES", "EUR")
    listed = ok(await client.get(TAX_LIST_PATHS[side], headers=auth["headers"]))
    saved = await codes(client, auth, [*listed, code("v", 21, side), code("t", 10, side, **TARGETS[target])], side)
    ids = {name: saved[name]["id"] for name in ("v", "t")}
    rows = [(100.0, "v"), (10.0, "t"), (-30.0, "t")] if net == "below" else [(100.0, "v"), (30.0, "t"), (-10.0, "t")]
    r = await client.post("/docs", headers=auth["headers"], json={**_body(doc_type, _lines(rows, ids), "USD"),
                                                                     "conversion_rate": RATE})
    if net == "below":
        _refused(r)
        assert "t" in r.json()["detail"]["message"], r.text[:300]
        assert await _docs(session, auth) == []
        return
    assert r.status_code == 200, r.text[:300]
    done = await post(client, auth, f"/docs/{r.json()['id']}/finalize")
    assert done.status_code == 200, done.text[:300]


@pytest.mark.parametrize("net", list(WITHHELD))
async def test_a_credit_note_whose_tax_withheld_adds_up_below_zero_is_refused(client, session, net):
    auth = await company(session, "USD")
    ids = await _codes(client, auth, "sales")
    r = await client.post("/docs", headers=auth["headers"], json=_body("credit_note", _lines(WITHHELD[net], ids), "USD"))
    if net == "below":
        _refused(r)
        assert await _docs(session, auth) == []
        return
    assert r.status_code == 200, r.text[:300]
    await _posts(client, session, auth, r.json()["id"], "tax_withheld_credit", -1, "withheld")


@pytest.mark.parametrize("doc_type", ["invoice", "bill"])
async def test_finalize_of_a_stored_draft_whose_tax_adds_up_below_zero_names_the_tax(client, session, doc_type):
    """A draft stored before the refusal (or by a door that keeps the money as given) is refused
    at Finalize by the same refusal, naming the tax, and posts nothing."""
    from tax_legacy_support import _emit_doc

    auth = await company(session, "USD")
    lines = [_imported_line(10.0, 1.2), _imported_line(-20.0, -2.4), _imported_line(100.0, None)]
    doc_id = f"doc:OLD-{uuid.uuid4().hex[:6]}"
    data = {"doc_type": doc_type, "status": "draft", "currency": "USD", "issue_date": ISSUE, "line_items": lines,
            "subtotal": 90.0, "tax": -1.2, "total": 88.8, "amount_outstanding": 88.8}
    if doc_type == "bill":
        data["contact_id"] = SUPPLIER
    await _emit_doc(session, auth, doc_id, data)
    await session.commit()
    r = await post(client, auth, f"/docs/{doc_id}/finalize")
    _refused(r)
    assert "VAT" in r.json()["detail"]["message"], r.text[:300]
    assert await roles(session, auth) == {}


@pytest.mark.parametrize("doc_type, note", [("invoice", "credit_note"), ("bill", "debit_note")])
async def test_the_way_out_a_refusal_names_posts(client, session, doc_type, note):
    """The way out: the document without the part taken off, and that part as a credit note (a
    supplier credit note on a purchase). Both post, and the role holds the tax of one less the other."""
    auth = await company(session, "USD")
    ids = await _codes(client, auth, "purchase" if doc_type == "bill" else "sales")
    role, sign = ROLE["bill" if doc_type == "bill" else "invoice"]
    figures = []
    for kind, rows in ((doc_type, [(10.0, "v"), (100.0, "e")]), (note, [(20.0, "v")])):
        r = await client.post("/docs", headers=auth["headers"], json=_body(kind, _lines(rows, ids), "USD"))
        assert r.status_code == 200, r.text[:300]
        assert (await post(client, auth, f"/docs/{r.json()['id']}/finalize")).status_code == 200, kind
        figures.append(float((await get(client, auth, r.json()["id"]))["tax"]))
    assert abs((await roles(session, auth)).get(role, 0) - sign * (figures[0] - figures[1])) <= 0.01, (
        await roles(session, auth), figures)


async def _item(client, auth, retail: float) -> str:
    r = await client.post("/items", headers=auth["headers"], json={
        "sku": f"NRT-{uuid.uuid4().hex[:6]}", "name": "Beads", "quantity": 0, "sell_by": "piece",
        "category": "Beads", "status": "available", "retail_price": retail})
    assert r.status_code == 200, r.text[:300]
    return r.json()["id"]


async def _priced_lines(client, auth, ids: dict, net: str) -> list[dict]:
    """A catalog line typed at 30.00 beside a discount of 20.00 on the same code and an exempt line:
    above zero as typed; the item's price list takes it to 5.00 (below) or 25.00 (control)."""
    item = await _item(client, auth, 5.0 if net == "below" else 25.0)
    return [{**line(30.0, ids["v"]), "item_id": item}, *_lines([(-20.0, "v"), (100.0, "e")], ids)]


@pytest.mark.parametrize("net", ["below", "control"])
async def test_a_contact_whose_prices_take_the_tax_below_zero_is_refused_when_created(client, session, net):
    """Choosing a customer prices the catalog lines from the customer's price list; the tax is
    checked on the money as priced, so the document is refused when that takes a role below zero."""
    from tax_money_support import contact
    auth = await company(session, "USD")
    ids = await _codes(client, auth, "sales")
    buyer = await contact(client, auth, "Buyer", "customer")
    lines = await _priced_lines(client, auth, ids, net)
    del lines[0]["unit_price"]  # a price typed on the line would be kept
    body = {**_body("invoice", lines, "USD"), "contact_id": buyer}
    r = await client.post("/docs", headers=auth["headers"], json=body)
    if net == "below":
        _refused(r)
        assert await _docs(session, auth) == []
        return
    assert r.status_code == 200, r.text[:300]
    await _posts(client, session, auth, r.json()["id"], *ROLE["invoice"])


@pytest.mark.parametrize("net", ["below", "control"])
async def test_a_reprice_that_takes_the_tax_below_zero_is_refused(client, session, net):
    auth = await company(session, "USD")
    ids = await _codes(client, auth, "sales")
    r = await client.post("/docs", headers=auth["headers"],
                          json=_body("invoice", await _priced_lines(client, auth, ids, net), "USD"))
    assert r.status_code == 200, r.text[:300]
    doc_id = r.json()["id"]
    from celerp.models.projections import Projection
    before = await get(client, auth, doc_id)
    session.expire_all()
    version = (await session.execute(select(Projection.version).where(
        Projection.company_id == auth["company_id"], Projection.entity_id == doc_id))).scalar_one()
    r = await post(client, auth, f"/docs/{doc_id}/reprice", {"price_list": "Retail", "expected_version": version})
    if net == "below":
        _refused(r)
        after = await get(client, auth, doc_id)
        assert (after["tax"], after["line_items"]) == (before["tax"], before["line_items"])
        return
    assert r.status_code == 200, r.text[:300]
    await _posts(client, session, auth, doc_id, *ROLE["invoice"])


@pytest.mark.parametrize("net", ["below", "control"])
async def test_a_quotation_whose_tax_adds_up_below_zero_never_becomes_an_invoice(client, session, net):
    """A quotation stored before the refusal converts only when its tax can post; refused, no
    invoice is kept."""
    from tax_legacy_support import _emit_doc

    auth = await company(session, "USD")
    ids = await _codes(client, auth, "sales")
    quote = f"doc:Q-{uuid.uuid4().hex[:6]}"
    lines = _lines(NETS[net], ids)
    for li, (price, *names) in zip(lines, NETS[net]):
        li["taxes"] = [{"code": n, "code_id": ids[n], "rate": {"v": 12.0, "r": 5.0, "e": 0.0}[n],
                        "amount": round(price * {"v": 12.0, "r": 5.0, "e": 0.0}[n] / 100, 2)} for n in names]
        li["line_total"] = price
    tax = sum(t["amount"] for li in lines for t in li["taxes"])
    sub = sum(li["line_total"] for li in lines)
    await _emit_doc(session, auth, quote, {"doc_type": "quotation", "status": "draft", "currency": "USD",
                                           "issue_date": ISSUE, "line_items": lines, "subtotal": sub,
                                           "tax": round(tax, 2), "total": round(sub + tax, 2)})
    await session.commit()
    r = await post(client, auth, f"/docs/{quote}/convert")
    if net == "below":
        _refused(r)
        assert [d["doc_type"] for d in await _docs(session, auth)] == ["quotation"]
        return
    assert r.status_code == 200, r.text[:300]
    await _posts(client, session, auth, r.json()["target_doc_id"], *ROLE["invoice"])


@pytest.mark.parametrize("net", ["below", "control"])
async def test_a_consignment_whose_kept_lines_take_the_tax_below_zero_is_never_bought(client, session, net):
    """Buying a consignment bills only what was kept: when the goods sent back leave the bill's tax
    below zero, the purchase is refused with nothing bought; otherwise the bill posts its tax."""
    auth = await company(session, "USD")
    ids = await _codes(client, auth, "purchase")
    h = auth["headers"]
    sku = f"CS-{uuid.uuid4().hex[:6]}"
    item = ok(await client.post("/items", headers=h, json={
        "sku": sku, "name": "Lot", "quantity": 0, "sell_by": "piece", "status": "available"}))["id"]
    credit = {"below": -150.0, "control": -50.0}[net]
    lines = [{**line(100.0, ids["v"], quantity=2), "item_id": item, "sku": sku, "name": "Lot"},
             line(credit, ids["v"], description="Allowance"), line(100.0, ids["e"], description="Freight")]
    con = ok(await client.post("/docs", headers=h, json={**_body("consignment_in", lines, "USD"),
                                                          "contact_id": SUPPLIER}))["id"]
    ok(await post(client, auth, f"/docs/{con}/finalize"))
    ok(await post(client, auth, f"/docs/{con}/receive", {"location_id": "", "received_items": [
        {"item_id": item, "sku": sku, "name": "Lot", "quantity_received": 2, "po_line_index": 0,
         "receive_as": "stock"}]}))
    lot = (await get(client, auth, con))["received_item_ids"][0]
    ok(await post(client, auth, f"/docs/{con}/return-items",
                  {"items": [{"item_id": lot, "quantity_returned": 1}]}))
    r = await post(client, auth, f"/docs/{con}/convert")
    if net == "below":
        _refused(r)
        assert [d["doc_type"] for d in await _docs(session, auth)] == ["consignment_in"]
        from celerp.models.ledger import LedgerEntry
        assert not (await session.execute(select(LedgerEntry.id).where(
            LedgerEntry.company_id == auth["company_id"],
            LedgerEntry.event_type == "item.consignment.bought"))).first()
        return
    assert r.status_code == 200, r.text[:300]
    bill = await get(client, auth, r.json()["target_doc_id"])
    assert bill["tax"] > 0
    assert abs(round((await roles(session, auth)).get("tax_input", 0), 2) - bill["tax"]) <= 0.01


# Where a code of each category moves the books when a document of each side posts it, as (role,
# sign of debit less credit on an invoice or a bill; a note books the other way): a charged tax on
# the side's tax role, a self-assessed tax both ways on a supplier document and nowhere on a sale,
# a tax withheld on the document on the withheld tax role of its side, and a tax withheld at
# payment nowhere when the document posts. Keyed by every TaxCategory and WithholdingPoint, so a
# category this table does not place is a KeyError.
_CHARGED = {"sales": (("tax_output", -1),), "purchase": (("tax_input", 1),)}
MOVES = {
    **{category: _CHARGED for category in ("standard", "reduced", "zero", "exempt", "out_of_scope", "perception")},
    **{category: {"sales": (), "purchase": (("tax_input", 1), ("tax_output", -1))}
       for category in ("reverse_charge", "self_assessed_import")},
    "withholding:document": {"sales": (("tax_withheld_credit", 1),), "purchase": (("tax_withheld_payable", -1),)},
    "withholding:payment": {"sales": (), "purchase": ()},
}
SIDE_OF = {"invoice": ("sales", 1), "credit_note": ("sales", -1), "bill": ("purchase", 1), "debit_note": ("purchase", -1)}
RATE_X = 7.0
# Where the role's tax comes from, for each net: (lines as (price, taxed), shipping taxed, the whole
# document taxed). Each net holds a line that takes money off on the role; the untaxed line keeps the
# document above zero. Net 7% of: above 70.00, zero 0.00, below -100.00 (line); 70.00, 0, -20.00
# (shipping); 40.00, 0, -20.00 (document tax on the subtotal plus the line's own).
ORIGINS = {
    "line": {"above": ([(100.0, True), (-30.0, True)], 0.0, False),
             "zero": ([(30.0, True), (-30.0, True), (100.0, False)], 0.0, False),
             "below": ([(300.0, False), (100.0, True), (-200.0, True)], 0.0, False)},
    "shipping": {"above": ([(100.0, False), (-30.0, True)], 100.0, False),
                 "zero": ([(100.0, False), (-30.0, True)], 30.0, False),
                 "below": ([(100.0, False), (-30.0, True)], 10.0, False)},
    "document": {"above": ([(100.0, False), (-30.0, True)], 0.0, True),
                 "zero": ([(100.0, False), (-50.0, True)], 0.0, True),
                 "below": ([(100.0, False), (-60.0, True)], 0.0, True)},
}


def _variants() -> list[tuple[str, dict]]:
    """Every kind of code the tax list can hold: each TaxCategory, a withholding one at each point."""
    from typing import get_args

    from celerp.localization.taxcodes import TaxCategory, WithholdingPoint

    return [(category, {"withholding_point": point})
            for category in get_args(TaxCategory)
            for point in (get_args(WithholdingPoint) if category == "withholding" else (None,))]


def _variant_id(variant) -> str:
    category, fields = variant
    return f"{category}:{fields['withholding_point']}" if fields.get("withholding_point") else category


def _expected_net(origin: str, net: str) -> float:
    """The role's tax as the contract computes it: the code's rate on each taxed amount, from the
    cell's own figures, never from the document or the ledger."""
    rows, shipping, whole = ORIGINS[origin][net]
    taxed = sum(p for p, t in rows if t) + shipping + (sum(p for p, _ in rows) if whole else 0.0)
    return round(taxed * RATE_X / 100, 2)


def _role_snapshots(doc: dict, category: str) -> float:
    holders = [li.get("taxes") for li in doc.get("line_items") or []] + [doc.get("shipping_taxes"),
                                                                         doc.get("doc_taxes")]
    return round(sum(float(t.get("amount") or 0) for taxes in holders for t in taxes or []
                     if t.get("category") == category), 2)


def _tax_moves(before: dict, after: dict) -> dict:
    """What one entry moved on every tax role (debit less credit), from the balances around it."""
    return {k: round(after.get(k, 0) - before.get(k, 0), 2) for k in {*before, *after}
            if k.startswith("tax_") and round(after.get(k, 0) - before.get(k, 0), 2)}


@pytest.mark.parametrize("currency", ["USD", "EUR"])
@pytest.mark.parametrize("doc_type", list(SIDE_OF))
@pytest.mark.parametrize("variant", _variants(), ids=_variant_id)
async def test_every_role_a_document_books_posts_its_net_over_every_line_or_is_refused(client, session, variant,
                                                                                      doc_type, currency):
    """For every kind of code on every side: each tax role the posted entry moves is moved by the
    net of the code's snapshots over every line, shipping and document tax (the code's rate on the
    cell's own figures), and is one the posting primitive yields (auto_je.tax_roles); a role that
    nets below zero is refused when written, naming the code, with nothing stored; a net of zero
    moves nothing. Every line holds one that takes money off."""
    from celerp.services.auto_je import tax_roles

    category, fields = variant
    side, sign = SIDE_OF[doc_type]
    books = MOVES[_variant_id(variant)][side]
    auth = await company(session, "USD")
    listed = ok(await client.get(TAX_LIST_PATHS[side], headers=auth["headers"])) if side == "purchase" else []
    x = (await codes(client, auth, [*listed, code("x", RATE_X, side, category,
                                                   **{k: v for k, v in fields.items() if v})], side))["x"]["id"]
    rate = RATE if currency != "USD" else 1
    for origin in ORIGINS:
        for net in ("above", "zero", "below"):
            rows, shipping, whole = ORIGINS[origin][net]
            body = {**_body("bill" if side == "purchase" else "invoice", [line(p, *([x] if t else [])) for p, t in rows],
                            currency), "doc_type": doc_type}
            if side == "purchase":
                body["contact_id"] = SUPPLIER
            if shipping:
                body.update(shipping=shipping, shipping_taxes=[{"code_id": x}])
            if whole:
                body["doc_taxes"] = [{"code_id": x, "code": "x", "rate": RATE_X}]
            expected = _expected_net(origin, net)
            stored = len(await _docs(session, auth))
            r = await client.post("/docs", headers=auth["headers"], json=body)
            if net == "below" and books:
                assert expected < 0, (origin, expected)
                _refused(r)
                assert "x" in r.json()["detail"]["message"], r.text[:300]
                assert len(await _docs(session, auth)) == stored, (origin, net)
                continue
            assert r.status_code == 200, (origin, net, r.text[:300])
            doc = await get(client, auth, r.json()["id"])
            assert _role_snapshots(doc, category) == expected, (origin, net, doc.get("line_items"))
            yielded = tax_roles(doc)
            before = await roles(session, auth)
            done = await post(client, auth, f"/docs/{doc['id']}/finalize")
            assert done.status_code == 200, (origin, net, done.text[:300])
            moved = _tax_moves(before, await roles(session, auth))
            want = {role: round(sign * s * expected * rate, 2) for role, s in books} if expected else {}
            assert moved.keys() == want.keys() and all(abs(moved[k] - want[k]) <= 0.01 for k in want), (
                origin, net, moved, want)
            named = {str(getattr(b, "value", b)) for role in yielded for b in role.books}
            assert set(moved) <= named, (origin, net, moved, yielded)
            assert all(abs(float(role.amount) - expected) <= 0.005 for role in yielded), (origin, net, yielded)


# The doors that write a bill (or its supplier credit note) for a self-assessed code, each with a
# line that takes money off: below zero refused naming the code with nothing changed, above zero
# (control) posts the net both ways.
SA_ROWS = {"below": [(300.0, False), (100.0, True), (-200.0, True)], "control": [(100.0, True), (-30.0, True)]}


async def _sa_code(client, auth, category: str = "reverse_charge") -> str:
    listed = ok(await client.get(TAX_LIST_PATHS["purchase"], headers=auth["headers"]))
    return (await codes(client, auth, [*listed, code("x", RATE_X, "purchase", category)], "purchase"))["x"]["id"]


async def _sa_posts(client, session, auth, doc_id: str, sign: int = 1) -> None:
    done = await post(client, auth, f"/docs/{doc_id}/finalize")
    assert done.status_code == 200, done.text[:300]
    held = await roles(session, auth)
    assert (round(held.get("tax_input", 0), 2), round(held.get("tax_output", 0), 2)) == (sign * 4.9, -sign * 4.9), held


@pytest.mark.parametrize("net", list(SA_ROWS))
@pytest.mark.parametrize("door", ["edit", "debit_note", "import", "stored draft"])
async def test_a_self_assessed_role_below_zero_is_refused_at_every_door(client, session, door, net):
    from tax_legacy_support import _emit_doc

    auth = await company(session, "USD")
    x = await _sa_code(client, auth)
    lines = [line(p, *([x] if t else [])) for p, t in SA_ROWS[net]]
    if door == "edit":
        r = await client.post("/docs", headers=auth["headers"], json=_body("bill", [line(100.0, x)], "USD"))
        assert r.status_code == 200, r.text[:300]
        doc_id = r.json()["id"]
        before = await get(client, auth, doc_id)
        r = await patch_doc(client, auth, doc_id, "line_items", lines)
        if net == "below":
            _refused(r)
            after = await get(client, auth, doc_id)
            assert after["line_items"] == before["line_items"]
            return
    elif door == "debit_note":
        r = await client.post("/docs", headers=auth["headers"], json={**_body("bill", lines, "USD"),
                                                                       "doc_type": "debit_note"})
        if net == "below":
            _refused(r)
            assert await _docs(session, auth) == []
            return
        doc_id = r.json()["id"]
        assert r.status_code == 200, r.text[:300]
        return await _sa_posts(client, session, auth, doc_id, -1)
    else:
        made = [{"description": "Service", "quantity": 1, "unit_price": p, "line_total": p,
                 "taxes": [{"code_id": x, "code": "x", "rate": RATE_X, "category": "reverse_charge",
                            "amount": round(p * RATE_X / 100, 2)}] if t else []} for p, t in SA_ROWS[net]]
        subtotal = sum(li["line_total"] for li in made)
        doc_id = f"doc:BILL-SA-{uuid.uuid4().hex[:6]}"
        data = {"doc_type": "bill", "status": "draft", "currency": "USD", "issue_date": ISSUE, "line_items": made,
                "contact_id": SUPPLIER, "subtotal": subtotal, "tax": 0.0, "total": subtotal,
                "amount_outstanding": subtotal}
        if door == "import":
            r = await client.post("/docs/import", headers=auth["headers"], json={
                "entity_id": doc_id, "event_type": "doc.created", "source": "test",
                "idempotency_key": uuid.uuid4().hex, "data": data})
            if net == "below":
                _refused(r)
                assert (await client.get(f"/docs/{doc_id}", headers=auth["headers"])).status_code == 404
                return
            assert r.status_code == 200, r.text[:300]
        else:
            await _emit_doc(session, auth, doc_id, data)
            await session.commit()
            if net == "below":
                _refused(await post(client, auth, f"/docs/{doc_id}/finalize"))
                assert await roles(session, auth) == {}
                return
    if door == "edit":
        assert r.status_code == 200, r.text[:300]
    await _sa_posts(client, session, auth, doc_id)


async def test_a_return_reports_the_net_of_a_self_assessed_role(client, session, zz_modules):
    """The return's boxes for a self-assessed tax are its net over the document's lines (the sum of
    its snapshots: 24.00 less 6.00), on both roles, and agree with the ledger."""
    from test_l10n_return_reconcile import _issued, _ph, _prepare, day, line as ph_line, period

    auth, c = await _ph(client, session)
    bill = await _issued(client, auth, "bill", [ph_line(200.0, c["rc"]), ph_line(-50.0, c["rc"])], day())
    net = round(sum(t["amount"] for li in bill["line_items"] for t in li["taxes"]), 2)
    assert net == 18.0, bill["line_items"]
    rec = (await _prepare(client, auth, "2550Q", period("zzPH")))["reconciliation"]
    assert [rec[role][k] for role in ("tax_output", "tax_input") for k in ("boxes", "ledger")] == [net] * 4, rec


# Conservation grid. Every document the grid writes and finalizes (or imports as issued) moves, on
# each tax role, what the role primitive yields for the document as stored (auto_je.tax_roles, sign
# by side: a charged tax on the side's role, a self-assessed one both ways, a withheld one on the
# withheld role of the side; a note the other way round), and the figures the code's rate gives
# on the cell's own lines (MOVES); a document refused when written leaves nothing. The total is an
# axis of its own: a self-assessed or withheld role never enters the total, so it books at any.
GRID_RATE = 10.0
GRID_KINDS = {"charged": "standard", "reverse_charge": "reverse_charge", "import": "self_assessed_import",
              "withheld": "withholding:document"}
# The taxed lines of each role net: 10.00, 0.00 and -5.00 at 10%.
GRID_NETS = {"above": [100.0], "zero": [50.0, -50.0], "below": [50.0, -100.0]}
# The document total each cell aims at, with one untaxed line. A subtotal below zero has its
# discount clamped when the money is worked out, so no written total is below zero; an import
# stores the file's own figures.
GRID_TOTALS = {"above": 100.0, "zero": 0.0, "below": -50.0}
GRID_DOORS = ["create", "record_now", "opening_balances"]
ISSUED_AS = {"invoice": "final", "credit_note": "final", "bill": "awaiting_payment", "debit_note": "final"}


def _grid_lines(kind: str, net: str, total: str) -> list[tuple[float, bool]]:
    taxed = GRID_NETS[net]
    charged = GRID_RATE / 100 * sum(taxed) if kind == "charged" else 0.0
    rest = round(GRID_TOTALS[total] - sum(taxed) - charged, 2)
    return [(p, True) for p in taxed] + ([(rest, False)] if rest else [])


def _conserved(doc: dict, note: int, rate: float) -> dict:
    """What the entry of ``doc`` (as stored) moves on each tax role, debit less credit in the books'
    currency, read off the role primitive."""
    from celerp.services.auto_je import tax_roles

    purchase = doc["doc_type"] in ("bill", "debit_note")
    signs = {"charged": (1 if purchase else -1,), "self_assessed": (1, -1), "withheld": (-1 if purchase else 1,)}
    out: dict = {}
    for role in tax_roles(doc):
        for book, s in zip(role.books, signs[role.kind], strict=True):
            key = str(getattr(book, "value", book))
            out[key] = round(out.get(key, 0) + note * s * float(role.amount) * rate, 2)
    return {k: v for k, v in out.items() if v}


def _close(moved: dict, want: dict) -> bool:
    return moved.keys() == want.keys() and all(abs(moved[k] - want[k]) <= 0.01 for k in want)


def _import_data(doc_type: str, rows: list[tuple[float, bool]], snap: dict, currency: str, rate: float,
                 on: str = ISSUE) -> dict:
    """The file's snapshot of an issued document: each taxed line with its code's snapshot and
    amount, and the totals those lines give."""
    lines = [{"description": "Service", "quantity": 1, "unit_price": p, "line_total": p,
              "taxes": [{**snap, "amount": round(p * GRID_RATE / 100, 2)}] if t else []} for p, t in rows]
    taxed = [round(p * GRID_RATE / 100, 2) for p, t in rows if t]
    subtotal = round(sum(p for p, _ in rows), 2)
    tax = round(sum(taxed), 2) if snap["category"] not in ("withholding", "reverse_charge", "self_assessed_import") else 0.0
    withheld = round(sum(taxed), 2) if snap["category"] == "withholding" else 0.0
    total = round(subtotal + tax, 2)
    data = {"doc_type": doc_type, "status": ISSUED_AS[doc_type], "currency": currency, "issue_date": on,
            "line_items": lines, "subtotal": subtotal, "tax": tax, "total": total, "amount_paid": 0.0,
            "amount_outstanding": round(total - withheld, 2)}
    if withheld:
        data["withheld"] = withheld
    if rate != 1:
        data["conversion_rate"] = rate
    if doc_type in ("bill", "debit_note"):
        data["contact_id"] = SUPPLIER
    return data


# The return the grid is read through (the zzES fixture's modelo 303) and the boxes its codes reach:
# a charged tax its side's box, a self-assessed one both; a withheld tax has no box.
GRID_RETURN = "303"
GRID_TAGS = {"sales": ["es_303_03"], "purchase": ["es_303_28"], "both": ["es_303_03", "es_303_28"]}


@pytest.mark.parametrize("door", GRID_DOORS)
@pytest.mark.parametrize("currency", ["USD", "EUR"])
@pytest.mark.parametrize("doc_type", list(SIDE_OF))
async def test_ledger_conserves_tax_roles_on_every_cell(client, session, zz_modules, doc_type, currency, door):
    """doc type x role kind x role net x document total x currency x door: the ledger moves on each
    tax role what auto_je.tax_roles yields for the stored document and what the code's rate gives
    on the cell's lines, or the write is refused naming the tax and nothing is kept. A document
    the opening balances hold moves nothing. After every cell the period's return opens and reads
    (_return_reads)."""
    side, note = SIDE_OF[doc_type]
    on = day()
    auth = await zz_company(client, session, "zzES", "USD")
    listed = ok(await client.get(TAX_LIST_PATHS[side], headers=auth["headers"])) if side == "purchase" else []
    tags = {"charged": GRID_TAGS[side], "reverse_charge": GRID_TAGS["both"], "import": GRID_TAGS["both"], "withheld": []}
    rows = [code(kind, GRID_RATE, side, variant.split(":")[0], report_tags=tags[kind],
                 **({"withholding_point": "document"} if ":" in variant else {}))
            for kind, variant in GRID_KINDS.items()]
    saved = await codes(client, auth, [*listed, *rows], side)
    rate = RATE if currency != "USD" else 1
    red: list = []
    for kind, variant in GRID_KINDS.items():
        x = saved[kind]
        books = MOVES[variant][side]
        snap = {"code_id": x["id"], "code": kind, "rate": GRID_RATE, "category": variant.split(":")[0], "report_tags": tags[kind],
                **({"withholding_point": "document"} if ":" in variant else {})}
        for net in GRID_NETS:
            for total in GRID_TOTALS:
                cell = (kind, net, total)
                spec = _grid_lines(kind, net, total)
                stored = len(await _docs(session, auth))
                before = await roles(session, auth)
                doc_id = None
                if door == "create":
                    body = {**_body("bill" if side == "purchase" else "invoice",
                                    [line(p, *([x["id"]] if t else [])) for p, t in spec], currency),
                            "doc_type": doc_type, "issue_date": on}
                    r = await client.post("/docs", headers=auth["headers"], json=body)
                else:
                    data = {**_import_data(doc_type, spec, snap, currency, rate, on), "import_treatment": door}
                    doc_id = f"doc:GRID-{uuid.uuid4().hex[:8]}"
                    r = await client.post("/docs/import", headers=auth["headers"], json={
                        "entity_id": doc_id, "event_type": "doc.created", "source": "csv",
                        "idempotency_key": uuid.uuid4().hex, "data": data})
                refusals = _write_refusals(doc_type, door, kind, net, total) | ({REFUSED} if net == "below" and books else set())
                red.extend(f"{cell}: {why}" for why in await _cell(client, session, auth, r, doc_id, door, net, total,
                                                                  books, kind, stored, before, note, rate, refusals))
                kept = doc_id or (r.json().get("id") if door == "create" and r.status_code == 200 else None)
                red.extend(f"{cell}: return: {why}" for why in await _return_reads(
                    client, auth, kept if r.status_code == 200 else None, door == "opening_balances"))
    assert not red, "\n".join(red)


async def _box_lines(client, auth, path: str, view: dict) -> list[dict]:
    """Every line of every box of the return ``view`` shows (read box by box)."""
    return [li for b in view["boxes"] for li in ok(await client.get(path, headers=auth["headers"], params={"box": b["box"]}))["lines"]]


async def _return_reads(client, auth, doc_id: str | None, held: bool) -> list:
    """What the period's return breaks after one cell (empty: nothing): it is prepared and read
    without a server error; a document the opening balances hold is on none of its rows; and its
    figures reconcile to the tax accounts, or the refusal to file names the document (its way out)."""
    path = f"/tax-returns/{GRID_RETURN}/{period('zzES')}"
    try:
        answers = [await post(client, auth, f"{path}/prepare"), await client.get(path, headers=auth["headers"])]
    except Exception as exc:  # the test client raises what the server did not handle
        return [f"{type(exc).__name__}: {exc}"]
    out = [f"{r.request.method} {r.status_code} {r.text[:200]}" for r in answers if r.status_code != 200]
    if out or doc_id is None:
        return out
    view = answers[1].json()
    rows = [*await _box_lines(client, auth, path, view), *view["unclassified"], *view["excluded"], *view["unboxed"]]
    if held and any(row.get("doc_id") == doc_id for row in rows):
        out.append("a document the opening balances hold is on the return")
    if view["unreconciled"] and doc_id not in str(view["refusal"]):
        ref = (await get(client, auth, doc_id)).get("ref_id")
        if not ref or ref not in str(view["refusal"]):
            out.append(f"unreconciled {view['unreconciled']} and the refusal names no document: {view['refusal']}")
    return out


def _write_refusals(doc_type: str, door: str, kind: str, net: str, total: str) -> set[str]:
    """The refusals a cell's write may answer with, each naming its way out (empty: it is accepted). A
    withheld tax above the total leaves an amount due below zero; a file's invoice or credit note with a
    total below zero says more was paid (refunded) than it totals; a file's document with a tax
    role to book whose total is below its tax takes off more than its lines charge; an issued vendor credit memo can only be held by the opening balances."""
    out = set()
    if kind == "withheld" and net == "above" and total != "above":
        out.add("documents.err_amount_due_negative")
    if door != "create" and total == "below":
        out |= {"invoice": {"doc_import.paid_over_total"}, "credit_note": {"doc_import.refunded_over_total"}}.get(doc_type, set())
    if door != "create" and net == "above" and (total == "below" or kind == "charged" and total == "zero"):
        out.add("documents.err_total_below_tax")
    if door == "record_now" and doc_type == "debit_note":
        out.add("doc_import.debit_note_issued")
    return out


async def _cell(client, session, auth, r, doc_id, door, net, total, books, kind, stored, before, note, rate,
                refusals) -> list:
    """What one grid cell breaks of the contract (empty: none): a cell with ``refusals`` is refused when
    written with one of them and keeps nothing (a tax role below zero naming its tax); any other is
    booked as tax_roles reads it."""
    if refusals:
        key = r.json().get("detail", {}).get("message_key") if r.status_code == 422 else None
        if key not in refusals:
            return [f"accepted or refused otherwise (want {sorted(refusals)}): {r.status_code} {r.text[:200]}"]
        kept = len(await _docs(session, auth)) != stored or await roles(session, auth) != before
        return ["refused but kept something"] * kept + ["refusal names no tax"] * (key == REFUSED and kind not in r.json()["detail"]["message"])
    if r.status_code != 200:
        return [f"write refused: {r.text[:200]}"]
    if door == "create":
        doc_id = r.json()["id"]
        done = await post(client, auth, f"/docs/{doc_id}/finalize")
        if done.status_code != 200:
            return [f"accepted when written, finalize answers {done.status_code} {done.text[:200]}"]
    doc = await get(client, auth, doc_id)
    out = []
    if door == "create" and total == "below" and float(doc.get("total") or 0) < 0:
        out.append(f"a written total below zero: {doc.get('total')}")
    moved = _tax_moves(before, await roles(session, auth))
    held = door == "opening_balances"
    want = {} if held else _conserved(doc, note, rate)
    if not _close(moved, want):
        out.append(f"ledger {moved} != tax_roles {want}")
    expected = GRID_RATE / 100 * sum(GRID_NETS[net])
    figures = {} if held or not expected else {role: round(note * s * expected * rate, 2) for role, s in books}
    if not _close(moved, figures):
        out.append(f"ledger {moved} != the rate on the lines {figures}")
    return out


async def test_a_return_names_an_issued_document_whose_tax_never_reached_the_books(client, session, zz_modules):
    """An issued invoice whose tax no entry booked (written issued by an earlier version, with no
    record of how it entered the books, so nothing posts for it) leaves its period's return open:
    its tax is on no row, and filing is refused naming the document and its way out, which is to
    void it and issue it again. Voided, the refusal no longer names it."""
    from tax_legacy_support import _emit_doc

    auth = await zz_company(client, session, "zzES", "USD")
    saved = await codes(client, auth, [code("IVA 21", 21, "sales", report_tags=GRID_TAGS["sales"])])
    doc_id, ref = f"doc:OLD-{uuid.uuid4().hex[:8]}", f"INV-OLD-{uuid.uuid4().hex[:4]}"
    await _emit_doc(session, auth, doc_id, {
        "doc_type": "invoice", "status": "final", "ref_id": ref, "issue_date": day(), "currency": "USD",
        "line_items": [{"description": "Service", "quantity": 1, "unit_price": 100.0, "line_total": 100.0,
                        "taxes": [{"code_id": saved["IVA 21"]["id"], "code": "IVA 21", "rate": 21.0, "order": 0,
                                   "amount": 21.0}]}],
        "subtotal": 100.0, "tax": 21.0, "total": 121.0, "amount_paid": 0.0, "amount_outstanding": 121.0})
    await session.commit()
    assert not (await roles(session, auth)).get("tax_output")
    path = f"/tax-returns/{GRID_RETURN}/{period('zzES')}"
    view = ok(await post(client, auth, f"{path}/prepare"))
    rows = [*await _box_lines(client, auth, path, view), *view["unclassified"], *view["unboxed"]]
    assert not [row for row in rows if row["doc_id"] == doc_id], rows
    assert view["unposted"] == [ref] and not view["fileable"], view
    assert view["refusal"]["message_key"] == "tax_return.err_unposted" and ref in view["refusal"]["message"], view["refusal"]
    filed = await post(client, auth, f"{path}/file", {"idempotency_key": uuid.uuid4().hex, "digest": view["digest"]})
    assert filed.status_code == 409 and filed.json()["detail"]["message_key"] == "tax_return.err_unposted", filed.text
    ok(await post(client, auth, f"/docs/{doc_id}/void"))
    view = ok(await post(client, auth, f"{path}/prepare"))
    assert view["unposted"] == [] and ref not in str(view["refusal"]), view


@pytest.mark.parametrize("known", ["before issue", "after issue"])
async def test_a_return_names_a_synced_invoice_issued_before_its_tax_was_known(client, session, zz_modules, known):
    """A synced invoice states its tax on the document alone: 100 of goods, 20 tax, 120 in all, no
    code and no rate. Issued by a version that did not read the tax, its entry booked 120 of sales,
    and a later sync states the 20: the return names it and cannot be filed, and the way out it
    gives works to the end. Issued with the tax known, the 20 is in the books to classify."""
    from celerp_docs.doc_service import _emit_doc

    auth = await zz_company(client, session, "zzES", "USD")
    saved = await codes(client, auth, [code("IVA 20", 20, "sales", report_tags=GRID_TAGS["sales"])])
    ref = f"X-{uuid.uuid4().hex[:6]}"
    doc_id = f"doc:xero:invoice:{ref}"
    goods = {"name": "Service", "quantity": 1, "unit_price": 100.0, "line_total": 100.0}

    async def sync(**stated) -> None:
        await _emit_doc(session, str(auth["company_id"]), {
            "doc_type": "invoice", "status": "open", "ref_id": ref, "issue_date": day(), "currency": "USD",
            "line_items": [dict(goods)], "total": 120.0, "amount_outstanding": 120.0, "xero_invoice_id": ref, **stated},
            f"xero:invoice:{ref}", external_identity=("xero_invoice_id", ref), origin="accounting_system", platform="xero")

    await sync(**({"tax": 20.0} if known == "before issue" else {}))
    ok(await post(client, auth, f"/docs/{doc_id}/finalize"))
    if known == "after issue":
        await sync(tax=20.0)
    session.expire_all()
    path = f"/tax-returns/{GRID_RETURN}/{period('zzES')}"
    view = ok(await post(client, auth, f"{path}/prepare"))
    if known == "before issue":
        assert view["unposted"] == [] and [row["tax"] for row in view["unclassified"]] == [20.0], view
        return
    assert (await get(client, auth, doc_id))["tax"] == 20 and not (await roles(session, auth)).get("tax_output")
    assert view["unposted"] == [ref] and not view["fileable"], view
    assert view["refusal"]["message_key"] == "tax_return.err_unposted" and "new number" in view["refusal"]["message"], view

    ok(await post(client, auth, f"/docs/{doc_id}/void"))
    again = {"doc_type": "invoice", "ref_id": ref, "issue_date": day(), "currency": "USD",
             "line_items": [{**goods, "taxes": [{"code_id": saved["IVA 20"]["id"]}]}]}
    taken = await post(client, auth, "/docs", again)
    assert taken.status_code == 409 and taken.json()["detail"]["message_key"] == "documents.err_doc_number_taken", taken.text
    made = ok(await post(client, auth, "/docs", {**again, "ref_id": f"{ref}-2"}))
    ok(await post(client, auth, f"/docs/{made['id']}/finalize"))
    view = ok(await post(client, auth, f"{path}/prepare"))
    assert view["unposted"] == view["unclassified"] == view["unboxed"] == [], view
    assert view["unreconciled"] is None, view
    assert [row["tax"] for row in await _box_lines(client, auth, path, view)] == [20.0], view
