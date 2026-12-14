# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Every VAT group of a received e-invoice (its category, rate, taxable amount and tax) survives
receipt and booking, in UBL and CII alike; a file whose groups a document cannot carry is refused,
naming the group, before anything is kept. The supplier's category stays a fact of the file: only
a company tax code decides how a tax books, and a code is picked only when exactly one charges the
same tax under the category the file states."""
from __future__ import annotations

from decimal import Decimal

import pytest

from l10n_b_support import zz_company
from tax_money_support import code, codes, ok

D = Decimal
_Q = D("0.01")

# A tax snapshot's category as the VAT category code (UNCL 5305) it books under, written out here
# so the expected groups do not come from the code under test.
_LETTER = {"standard": "S", "reduced": "S", "zero": "Z", "exempt": "E", "out_of_scope": "O",
           "reverse_charge": "AE", "self_assessed_import": "K"}


def _invoice(lines: tuple, charges: tuple = (), allowances: tuple = (), number: str = "SUP-7001"):
    """A supplier's invoice: ``lines`` as (net, category, rate), document ``charges`` and
    ``allowances`` as (amount, category, rate); its VAT breakdown is each (category, rate)'s
    taxable amount and that rate of it, so the file is valid by construction."""
    from celerp.exchange.en16931 import AllowanceCharge, Invoice, Line, Party, TaxSubtotal

    groups: dict[tuple[str, D], D] = {}
    for net, category, rate in lines:
        groups[(category, D(rate))] = groups.get((category, D(rate)), D(0)) + D(net)
    for sign, rows in ((1, charges), (-1, allowances)):
        for amount, category, rate in rows:
            groups[(category, D(rate))] = groups.get((category, D(rate)), D(0)) + sign * D(amount)
    subtotals = tuple(TaxSubtotal(c, r, base, (base * r / 100).quantize(_Q)) for (c, r), base in groups.items())
    line_total = sum((D(net) for net, _, _ in lines), D(0))
    charge_total = sum((D(a) for a, _, _ in charges), D(0))
    allowance_total = sum((D(a) for a, _, _ in allowances), D(0))
    exclusive = line_total - allowance_total + charge_total
    tax = sum((s.tax for s in subtotals), D(0))
    return Invoice(
        number, "2026-10-05", "380", "EUR", Party("Proveedor Fixture SL", "ESB12345678"), Party("Buyer", None),
        tuple(Line(str(n), D(1), D(net), f"Item {n}", category, D(rate), D(net))
              for n, (net, category, rate) in enumerate(lines, 1)),
        subtotals, line_total, exclusive, tax, exclusive + tax, exclusive + tax, due_date="2026-11-04",
        allowance_total=allowance_total, charge_total=charge_total,
        allowances=tuple(AllowanceCharge(False, D(a), c, D(r)) for a, c, r in allowances)
        + tuple(AllowanceCharge(True, D(a), c, D(r)) for a, c, r in charges))


S21 = ("100.00", "S", 21)

# name: (invoice, expected). Expected is "kept", or the refusal key and the VAT categories it may
# name: a group the document cannot carry differs on both sides of what it was merged into.
CASES = {
    "exempt shipping": (_invoice((S21,), charges=(("10.00", "E", 0),)), "kept"),
    "zero-rated shipping": (_invoice((S21,), charges=(("10.00", "Z", 0),)), "kept"),
    "out-of-scope shipping": (_invoice((("100.00", "O", 0),), charges=(("10.00", "O", 0),)), "kept"),
    "distinct categories at 0% on lines": (
        _invoice((S21, ("100.00", "E", 0), ("50.00", "Z", 0), ("40.00", "AE", 0))), "kept"),
    "distinct categories at 0% on the shipping": (
        _invoice((S21,), charges=(("10.00", "E", 0), ("5.00", "Z", 0))), ("mismatch", {"E", "Z"})),
    "shipping taxed at two rates": (
        _invoice((S21,), charges=(("10.00", "S", 21), ("5.00", "S", 10))), ("mismatch", {"S", "Z"})),
    "allowances spread as each category's share": (
        _invoice((("100.00", "E", 0), ("100.00", "Z", 0)), allowances=(("10.00", "E", 0), ("10.00", "Z", 0))),
        "kept"),
    "allowance of one category only": (
        _invoice((("100.00", "E", 0), ("100.00", "Z", 0)), allowances=(("20.00", "E", 0),)), ("mismatch", {"E", "Z"})),
    "shipping partly taxed, the rest zero-rated": (
        _invoice((S21,), charges=(("10.00", "S", 21), ("5.00", "Z", 0))), "kept"),
    "shipping partly taxed, the rest exempt": (
        _invoice((S21,), charges=(("10.00", "S", 21), ("5.00", "E", 0))), ("mismatch", {"E", "Z"})),
    "unknown category": (_invoice((("100.00", "XX", 0),)), ("category", {"XX"})),
    "category with no local equivalent": (_invoice((("100.00", "G", 0),)), ("category", {"G"})),
}


def _written(fmt: str, invoice) -> bytes:
    from celerp.exchange import cii, ubl

    return {"ubl": ubl, "cii": cii}[fmt].write(invoice)


def _source_groups(invoice) -> dict:
    return {(s.category, s.rate): (s.taxable, s.tax) for s in invoice.tax_subtotals}


def _letter(tax: dict) -> str:
    """The VAT category a stored tax books under: its company code's category, else the category
    the supplier's file stated, kept as the tax's code."""
    return _LETTER[tax["category"]] if tax.get("category") else tax["code"]


def _booked_groups(document: dict) -> dict:
    """Each (category, rate)'s taxable amount and tax over every tax the document holds: the base
    and amount each line and shipping tax records, and the shipping its taxes leave untaxed as
    zero-rated (the one share a document's shipping can leave untaxed)."""
    out: dict[tuple[str, D], list[D]] = {}

    def add(key, base, tax):
        group = out.setdefault(key, [D(0), D(0)])
        group[0] += base
        group[1] += tax

    for li in document.get("line_items") or []:
        taxes = li.get("taxes") or []
        assert taxes, li
        for tax in taxes:
            add((_letter(tax), D(str(tax["rate"]))), D(str(tax["base"])), D(str(tax["amount"])))
    shipping, taxed = D(str(document.get("shipping") or 0)), D(0)
    for tax in document.get("shipping_taxes") or []:
        add((_letter(tax), D(str(tax["rate"]))), D(str(tax["base"])), D(str(tax["amount"])))
        taxed += D(str(tax["base"]))
    if shipping - taxed:
        add(("Z", D(0)), shipping - taxed, D(0))
    return {key: (base.quantize(_Q), tax.quantize(_Q)) for key, (base, tax) in out.items()}


def _assert_refused(refusal: dict, key: str, categories: set[str]) -> None:
    assert refusal["message_key"] == f"exchange.unreadable.{key}", refusal
    named = refusal["params"].get("what", {}).get("params", {}) if key == "mismatch" else refusal["params"]
    assert named.get("category") in categories, refusal


def _uncoded_claim_nothing(document: dict) -> None:
    """A tax no company code charges claims none of what only a code decides."""
    from celerp.tax_regimes import doc_tax_lists, tax_entries
    from celerp_docs.doc_money import CODE_ONLY_FIELDS

    for taxes in doc_tax_lists(document):
        for tax in tax_entries(taxes):
            if not tax.get("code_id"):
                assert not any(tax.get(field) for field in CODE_ONLY_FIELDS), tax


@pytest.mark.parametrize("fmt", ["ubl", "cii"])
@pytest.mark.parametrize("case", list(CASES))
def test_every_vat_group_of_a_received_file_is_booked_as_stated_or_refused(fmt, case):
    """The document a received file books as (einvoice_document, with no company code to match)
    holds every (category, rate) group of the file at its taxable amount and tax, each tax the
    supplier's category as its code and nothing a code decides; a group it cannot carry refuses
    the file naming the group's category."""
    from celerp.exchange import read
    from celerp.exchange.en16931 import Unreadable
    from celerp_docs.routes_share import einvoice_document

    invoice, expected = CASES[case]
    if expected == "kept":
        document = einvoice_document(read(_written(fmt, invoice)), {"timezone": "UTC"})
        assert _booked_groups(document) == _source_groups(invoice)
        _uncoded_claim_nothing(document)
    else:
        with pytest.raises(Unreadable) as refused:
            einvoice_document(read(_written(fmt, invoice)), {"timezone": "UTC"})
        _assert_refused(refused.value.refusal, *expected)


_MIXED = _invoice((S21, ("100.00", "E", 0), ("50.00", "Z", 0)), charges=(("10.00", "E", 0),))


async def _import(client, auth, data: bytes):
    return await client.post("/docs/import-einvoice", headers=auth["headers"], follow_redirects=False,
                             files={"file": ("invoice.xml", data, "application/xml")})


async def _imported(client, auth, data: bytes) -> str:
    r = await _import(client, auth, data)
    assert r.status_code == 302, r.text
    return r.headers["location"].rsplit("/", 1)[-1]


async def _book(client, auth, rid: str) -> dict:
    r = await client.post(f"/docs/received/{rid}/book", headers=auth["headers"])
    assert r.status_code == 200, r.text
    return ok(await client.get(f"/docs/{r.json()['id']}", headers=auth["headers"]))


async def _received(client, auth) -> list[dict]:
    return ok(await client.get("/docs/received", headers=auth["headers"]))["items"]


@pytest.mark.parametrize("fmt", ["ubl", "cii"])
async def test_a_booked_bill_keeps_each_category_of_the_file(client, session, fmt):
    """Imported and booked through the app, a file with a 21% line, an exempt and a zero-rated
    line and exempt shipping gives a bill whose taxes hold each (category, rate) at the file's
    taxable amount and tax, and owes what the file states."""
    auth = await zz_company(client, session, "zzES", "EUR")
    bill = await _book(client, auth, await _imported(client, auth, _written(fmt, _MIXED)))
    assert _booked_groups(bill) == _source_groups(_MIXED)
    assert D(str(bill["total"])) == _MIXED.payable
    _uncoded_claim_nothing(bill)


@pytest.mark.parametrize("fmt", ["ubl", "cii"])
async def test_a_refused_file_keeps_nothing(client, session, fmt):
    """A file whose shipping holds two categories at 0% is refused naming the category it cannot
    keep, and no received document is filed for it."""
    from test_l10n_exchange import _refused_with_keyed_reason

    auth = await zz_company(client, session, "zzES", "EUR")
    invoice, expected = CASES["distinct categories at 0% on the shipping"]
    r = await _import(client, auth, _written(fmt, invoice))
    assert _refused_with_keyed_reason(r) == "exchange.unreadable.mismatch"
    _assert_refused(r.json()["detail"]["params"]["reason"], *expected)
    assert await _received(client, auth) == []


# Purchase codes a company may hold: which of them a received tax books under, by its category.
_CODES = {
    "one per category": [code("IVA 21", 21, "purchase"), code("Exento", 0, "purchase", "exempt")],
    "two per category": [code("IVA 21", 21, "purchase"), code("IVA 21 bienes", 21, "purchase"),
                         code("Exento", 0, "purchase", "exempt"), code("Exento sanidad", 0, "purchase", "exempt")],
    "another category only": [code("Tipo cero", 0, "purchase", "zero")],
}
# What each category of _MIXED books under: the code's name, or None for no code (the user picks).
_BOOKED_UNDER = {
    "one per category": {"S": "IVA 21", "E": "Exento", "Z": None},
    "two per category": {"S": None, "E": None, "Z": None},
    "another category only": {"S": None, "E": None, "Z": "Tipo cero"},
}


@pytest.mark.parametrize("held", list(_CODES))
async def test_a_received_tax_takes_the_one_company_code_of_its_category(client, session, held):
    """Each received tax, on a line or on the shipping, books under the company's purchase code
    that charges it at the same rate under the file's category when exactly one does, a 0% rate
    too; with none, or with several to choose from, it keeps the supplier's category as its code
    and no code, for the user to pick. The groups and the amount owed are the file's either way."""
    auth = await zz_company(client, session, "zzES", "EUR")
    saved = await codes(client, auth, _CODES[held], "purchase")
    bill = await _book(client, auth, await _imported(client, auth, _written("ubl", _MIXED)))

    expected = _BOOKED_UNDER[held]
    for tax in [t for li in bill["line_items"] for t in li["taxes"]] + bill["shipping_taxes"]:
        name = expected[_letter(tax)]
        assert tax.get("code_id") == (saved[name]["id"] if name else None), tax
    assert _booked_groups(bill) == _source_groups(_MIXED)
    assert D(str(bill["total"])) == _MIXED.payable
    _uncoded_claim_nothing(bill)


async def test_a_revision_of_a_received_file_keeps_its_categories_or_is_refused(client, session):
    """A later file with the same seller and number is a revision held to the same rule: one that
    moves the shipping to another category is kept as stated; one whose groups the document cannot
    carry is refused and leaves the revision kept before it as it was."""
    auth = await zz_company(client, session, "zzES", "EUR")
    rid = await _imported(client, auth, _written("ubl", _invoice((S21,), charges=(("10.00", "E", 0),))))

    unkept, expected = CASES["distinct categories at 0% on the shipping"]
    r = await _import(client, auth, _written("ubl", unkept))
    assert r.status_code == 422, r.text
    _assert_refused(r.json()["detail"]["params"]["reason"], *expected)
    assert [row["revision_count"] for row in await _received(client, auth)] == [1]

    zero = _invoice((S21,), charges=(("10.00", "Z", 0),))
    assert await _imported(client, auth, _written("ubl", zero)) == rid
    assert [row["revision_count"] for row in await _received(client, auth)] == [2]
    bill = await _book(client, auth, rid)
    assert _booked_groups(bill) == _source_groups(zero)


async def test_a_shared_document_claiming_what_only_a_code_decides_is_refused(client, session):
    """A shared document whose tax has no company code but states a category (or any other field
    only a code decides) is refused, as the document API refuses it, and nothing is filed: a sender
    never decides how the recipient's books classify a tax."""
    from celerp_docs.doc_money import CODE_ONLY_FIELDS

    auth = await zz_company(client, session, "zzES", "EUR")
    claims = {"category": "exempt", "report_tags": ["es_303_28"], "cash_basis": True, "account": "4720"}
    assert set(claims) <= set(CODE_ONLY_FIELDS)
    for field, value in claims.items():
        taxes = [{"code": "E", "rate": 0, field: value}]
        bundle = {"version": 1, "source": {"installation": "inst-x", "document": f"doc:{field}", "revision": 1},
                  "doc": {"doc_type": "invoice", "ref_id": f"S-{field}", "company_name": "Sender Ltd",
                          "currency": "EUR", "issue_date": "2026-10-05",
                          "line_items": [{"description": "Widget", "quantity": 1, "unit_price": 100.0,
                                          "taxes": taxes}]}}
        r = await client.post("/docs/import-bundle", json=bundle, headers=auth["headers"], follow_redirects=False)
        assert r.status_code == 422, (field, r.text)
        assert r.json()["detail"]["message_key"] == "documents.err_tax_needs_code", (field, r.text)
        api = await client.post("/docs", headers=auth["headers"], json={
            "doc_type": "invoice", "issue_date": "2026-10-05",
            "line_items": [{"description": "Widget", "quantity": 1, "unit_price": 100.0, "taxes": taxes}]})
        assert api.status_code == 422, (field, api.text)
        assert api.json()["detail"]["message_key"] == "documents.err_tax_needs_code", (field, api.text)
    assert await _received(client, auth) == []
