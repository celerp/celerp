# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Every VAT group of a received e-invoice (its category, rate, taxable amount and tax) survives
receipt and booking, in UBL and CII alike, each document allowance in the group the file states
it in; a file whose groups a document cannot carry is refused,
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
        _invoice((("100.00", "E", 0), ("100.00", "Z", 0)), allowances=(("20.00", "E", 0),)), "kept"),
    "shipping partly taxed, the rest zero-rated": (
        _invoice((S21,), charges=(("10.00", "S", 21), ("5.00", "Z", 0))), "kept"),
    "shipping partly taxed, the rest exempt": (
        _invoice((S21,), charges=(("10.00", "S", 21), ("5.00", "E", 0))), ("mismatch", {"E", "Z"})),
    "a small allowance of one category over many lines": (
        _invoice(tuple(("10.00", c, 0) for c in "EZ" for _ in range(10)), allowances=(("0.05", "E", 0),)), "kept"),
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


async def _stored(client, auth, rid: str) -> dict:
    return ok(await client.get(f"/docs/received/{rid}", headers=auth["headers"]))


@pytest.mark.parametrize("fmt", ["ubl", "cii"])
@pytest.mark.parametrize("case", list(CASES))
async def test_every_vat_group_of_a_received_file_is_booked_as_stated_or_refused(client, session, fmt, case):
    """Imported through the app with no company code to match, a file's every (category, rate)
    group is held at its taxable amount and tax by the received document as stored and by the bill
    booking it makes, each tax the supplier's category as its code and nothing a code decides; a
    group the document cannot carry refuses the file naming the group's category, and nothing is
    filed."""
    from test_l10n_exchange import _refused_with_keyed_reason

    auth = await zz_company(client, session, "zzES", "EUR")
    invoice, expected = CASES[case]
    if expected == "kept":
        rid = await _imported(client, auth, _written(fmt, invoice))
        stored = (await _stored(client, auth, rid))["document"]
        bill = await _book(client, auth, rid)
        for document in (stored, bill):
            assert _booked_groups(document) == _source_groups(invoice)
            _uncoded_claim_nothing(document)
    else:
        r = await _import(client, auth, _written(fmt, invoice))
        assert _refused_with_keyed_reason(r) == f"exchange.unreadable.{expected[0]}"
        _assert_refused(r.json()["detail"]["params"]["reason"], *expected)
        assert await _received(client, auth) == []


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


@pytest.mark.parametrize("fmt", ["ubl", "cii"])
async def test_a_received_tax_on_a_share_never_takes_a_code_on_the_whole_amount(client, session, fmt):
    """Shipping taxed on 60% at 7%, the rest zero-rated, keeps its share against a company whose
    only 7% purchase code charges the whole amount: the shipping tax keeps no code (the user picks
    one) and the bill holds the file's groups; the line at 7% takes the code."""
    auth = await zz_company(client, session, "zzES", "EUR")
    saved = await codes(client, auth, [code("IVA 7", 7, "purchase")], "purchase")
    invoice = _invoice((("100.00", "S", 7),), charges=(("6.00", "S", 7), ("4.00", "Z", 0)))
    bill = await _book(client, auth, await _imported(client, auth, _written(fmt, invoice)))
    assert [t.get("code_id") for li in bill["line_items"] for t in li["taxes"]] == [saved["IVA 7"]["id"]]
    assert [(t.get("code_id"), t["code"]) for t in bill["shipping_taxes"]] == [(None, "S")]
    assert _booked_groups(bill) == _source_groups(invoice)
    assert D(str(bill["total"])) == invoice.payable


async def _original(client, session, auth, rid: str) -> dict | None:
    """The file a received record keeps as its original (its stored state)."""
    import uuid

    from celerp.models.projections import Projection

    company_id = uuid.UUID(ok(await client.get("/companies/me", headers=auth["headers"]))["id"])
    row = await session.get(Projection, {"company_id": company_id, "entity_id": rid}, populate_existing=True)
    return (row.state or {}).get("original")


async def test_a_shared_document_cannot_revise_a_received_e_invoice(client, session):
    """A shared document whose source names a received e-invoice (the e-invoice installation, the
    seller and the invoice number) is refused before anything is kept: an e-invoice record is
    revised only by a file the e-invoice checks pass, so its document and original stay as filed."""
    auth = await zz_company(client, session, "zzES", "EUR")
    rid = await _imported(client, auth, _written("ubl", _MIXED))
    before, original = await _stored(client, auth, rid), await _original(client, session, auth, rid)
    bundle = {"version": 1,
              "source": {"installation": "en16931", "company": "ESB12345678", "document": _MIXED.number},
              "doc": {"doc_type": "invoice", "ref_id": _MIXED.number, "company_name": "Proveedor Fixture SL",
                      "currency": "EUR", "issue_date": "2026-10-05",
                      "line_items": [{"description": "Widget", "quantity": 1, "unit_price": 1.0}]}}
    r = await client.post("/docs/import-bundle", json=bundle, headers=auth["headers"], follow_redirects=False)
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["message_key"] == "documents.err_share_einvoice_source", r.text
    after = await _stored(client, auth, rid)
    assert (after["document"], after["revisions"], after["revision_count"]) == (
        before["document"], before["revisions"], before["revision_count"])
    assert await _original(client, session, auth, rid) == original
    assert original


# A value for each field only a company tax code sets: a claim a sender or writer may not make.
_CLAIMS = {"category": "exempt", "component": "state", "report_tags": ["es_303_28"], "version_from": "2026-01-01",
           "withholding_point": "payment", "cash_basis": True, "account": "4720"}


def _claims():
    from celerp_docs.doc_money import CODE_ONLY_FIELDS

    assert set(_CLAIMS) == set(CODE_ONLY_FIELDS), "every field only a code sets has a claim to refuse"
    return list(CODE_ONLY_FIELDS)


def _bundle_with(holder: str, tax: dict, ref: str) -> dict:
    line = {"description": "Widget", "quantity": 1, "unit_price": 100.0}
    doc = {"doc_type": "invoice", "ref_id": ref, "company_name": "Sender Ltd", "currency": "EUR",
           "issue_date": "2026-10-05", "line_items": [line]}
    if holder == "line":
        line["taxes"] = [tax]
    else:
        doc.update({"shipping": 10.0} if holder == "shipping_taxes" else {}, **{holder: [tax]})
    return {"version": 1, "source": {"installation": "inst-x", "document": ref, "revision": 1}, "doc": doc}


@pytest.mark.parametrize("field", _claims())
async def test_a_shared_document_claiming_what_only_a_code_decides_is_refused(client, session, field):
    """A shared document whose tax, on a line, the shipping or the document, sets a field only a
    company code decides is refused, whether or not it names a code id (a sender's code id is
    never one of this company's), as the document API refuses a tax with no code setting it, and
    nothing is filed: a sender never decides how the recipient's books classify a tax."""
    auth = await zz_company(client, session, "zzES", "EUR")
    claim = {field: _CLAIMS[field]}
    for holder in ("line", "shipping_taxes", "doc_taxes"):
        for code_id in ({}, {"code_id": "sender-code"}):
            tax = {"code": "E", "rate": 0, **code_id, **claim}
            r = await client.post("/docs/import-bundle", json=_bundle_with(holder, tax, f"S-{holder}"),
                                  headers=auth["headers"], follow_redirects=False)
            assert r.status_code == 422, (holder, code_id, r.text)
            assert r.json()["detail"]["message_key"] == "documents.err_tax_needs_code", (holder, code_id, r.text)
    api = await client.post("/docs", headers=auth["headers"], json={
        "doc_type": "invoice", "issue_date": "2026-10-05",
        "line_items": [{"description": "Widget", "quantity": 1, "unit_price": 100.0,
                        "taxes": [{"code": "E", "rate": 0, **claim}]}]})
    assert api.status_code == 422, api.text
    assert api.json()["detail"]["message_key"] == "documents.err_tax_needs_code", api.text
    assert await _received(client, auth) == []


@pytest.mark.parametrize("fmt", ["ubl", "cii"])
async def test_a_placed_allowance_books_its_group_tax_and_releases_it_as_paid(client, session, fmt):
    """A bill whose supplier states a 10.00 allowance in its 21% group only (beside a 10% group with none), the 21%
    tax on a cash-basis purchase code: booked, the input tax of each group is the file's (18.90 pending, 10.00
    reclaimed) and the bill owes the file's payable; a payment of half releases half the 21% group's tax, no line's
    share of the pending tax below 0, and the last payment releases the rest, so each group reclaims what the file
    states."""
    from celerp.services.auto_je import bill_line_charges, cash_basis_charged
    from tax_money_support import finalized, pay, roles

    auth = await zz_company(client, session, "zzES", "EUR")
    await codes(client, auth, [code("IVA caja", 21, "purchase", cash_basis=True),
                               code("IVA reducido", 10, "purchase", category="reduced")], "purchase")
    invoice = _invoice((S21, ("100.00", "S", 10)), allowances=(("10.00", "S", 21),))
    assert _source_groups(invoice) == {("S", D(21)): (D("90.00"), D("18.90")), ("S", D(10)): (D("100.00"), D("10.00"))}
    booked = await _book(client, auth, await _imported(client, auth, _written(fmt, invoice)))
    bill = await finalized(client, auth, booked["id"])
    assert D(str(bill["total"])) == invoice.payable == D("218.90")

    async def books() -> tuple[D, D, D]:
        held = await roles(session, auth)
        return tuple(D(str(held.get(role, 0))).quantize(_Q) for role in ("tax_input_pending", "tax_input", "payable"))

    assert await books() == (D("18.90"), D("10.00"), D("-218.90"))
    shares = [tax for _, _, tax in bill_line_charges(bill, cash_basis_charged)]
    assert min(shares) >= 0 and sum(shares) == D("18.90"), shares
    ok(await pay(client, auth, bill["id"], 109.45))
    assert await books() == (D("9.45"), D("19.45"), D("-109.45"))
    ok(await pay(client, auth, bill["id"], 109.45))
    assert await books() == (D("0.00"), D("28.90"), D("0.00"))


def _stating(invoice, rate: int, tax: str):
    """``invoice`` with the tax (BT-117) of its group at ``rate`` stated as ``tax`` and its totals to
    match: a tax the check's per-amount slack admits but the lines of the group may not carry."""
    from dataclasses import replace

    sub = next(s for s in invoice.tax_subtotals if s.rate == rate)
    shift = D(tax) - sub.tax
    total = invoice.total + shift
    return replace(invoice, tax_subtotals=tuple(replace(s, tax=D(tax)) if s is sub else s for s in invoice.tax_subtotals),
                   tax_total=invoice.tax_total + shift, total=total, payable=total)


_UNCARRIED = {"documents.err_stated_tax_uncarried"}

# name: (lines, charges, stated, refused). Lines and charges each (net, category, rate); ``stated`` the
# (rate, tax) a group's tax is stated as, else None (its rate of its taxable amount, rounded once over
# the group as _invoice states it); ``refused`` the refusal keys the import may answer, else None.
_GROUP_SHAPES = {
    "six lines of 0.03 at 21%": ((("0.03", "S", 21),) * 6, (), None, None),
    "ten lines of 0.08 at 7%": ((("0.08", "S", 7),) * 10, (), None, None),
    "ten lines of 0.02 at 21%": ((("0.02", "S", 21),) * 10, (), None, None),
    "one line of 100.00 at 21%": ((S21,), (), None, None),
    "five lines of 0.03 and one of -0.02 at 21%": ((("0.03", "S", 21),) * 5 + (("-0.02", "S", 21),), (), None, None),
    "six lines of 0.03 and shipping of 0.03 at 21%": ((("0.03", "S", 21),) * 6, (("0.03", "S", 21),), None, None),
    "a tax below zero on lines above zero": ((("0.01", "S", 21),) * 6, (), (21, "-0.02"),
                                             _UNCARRIED | {"documents.err_tax_role_negative"}),
    "a tax above zero on lines below zero": ((("-0.01", "S", 21),) * 6, (), (21, "0.02"),
                                             _UNCARRIED | {"exchange.err_unreadable"}),
    "a tax on a line of 0.00": ((("0.00", "S", 21),), (), (21, "0.01"), _UNCARRIED),
    "a tax below zero on lines above zero beside a larger group": (
        (("0.02", "S", 21),) * 3 + (("10.00", "S", 10),), (), (21, "-0.01"), _UNCARRIED),
}
_GROUP_CODES = {
    "company code": [code("IVA 21", 21, "purchase"), code("IVA 7", 7, "purchase"), code("IVA 10", 10, "purchase")],
    "no code": None,
}


@pytest.mark.parametrize("held", list(_GROUP_CODES))
@pytest.mark.parametrize("fmt", ["ubl", "cii"])
@pytest.mark.parametrize("shape", list(_GROUP_SHAPES))
async def test_accepted_file_books_for_any_line_count_in_a_group(client, session, fmt, shape, held):
    """A group's tax is stated once over the group, so it may differ from its lines' taxes each
    rounded on its own by up to a cent a line: however many lines (and shipping) carry it, a file
    the import accepts keeps each group's taxable amount and tax as stated, every line's tax of its
    line's sign, and books as a draft bill that finalizes with the same groups and the file's
    payable. A group tax the group's lines cannot carry with their own signs is refused before
    anything is kept."""
    auth = await zz_company(client, session, "zzES", "EUR")
    if _GROUP_CODES[held]:
        await codes(client, auth, _GROUP_CODES[held], "purchase")
    lines, charges, stated, refused = _GROUP_SHAPES[shape]
    invoice = _invoice(lines, charges=charges)
    if stated is not None:
        invoice = _stating(invoice, *stated)
    if refused:
        r = await _import(client, auth, _written(fmt, invoice))
        assert r.status_code == 422, r.text
        assert r.json()["detail"]["message_key"] in refused, r.text
        assert await _received(client, auth) == []
        return
    rid = await _imported(client, auth, _written(fmt, invoice))
    stored = (await _stored(client, auth, rid))["document"]
    _held_as_stated(stored, invoice)
    r = await client.post(f"/docs/received/{rid}/book", headers=auth["headers"])
    assert r.status_code == 200, r.text
    f = await client.post(f"/docs/{r.json()['id']}/finalize", headers=auth["headers"])
    assert f.status_code == 200, f.text
    bill = ok(await client.get(f"/docs/{r.json()['id']}", headers=auth["headers"]))
    _held_as_stated(bill, invoice)
    assert D(str(bill["total"])) == invoice.payable


@pytest.mark.parametrize("fmt", ["ubl", "cii"])
async def test_a_draft_refuses_an_edit_its_stated_group_cannot_carry(client, session, fmt):
    """A bill booked from a file whose 21% group (five lines of 0.03, one of -0.02) states -0.01,
    the difference carried by the line below zero: an edit that keeps the group's taxable amount
    but leaves it one line of 0.13 has no line the stated tax can go on with the line's sign, so it
    is refused by name (422, not a server error) and the draft keeps its lines."""
    from tax_money_support import patch_doc

    auth = await zz_company(client, session, "zzES", "EUR")
    invoice = _stating(_invoice((("0.03", "S", 21),) * 5 + (("-0.02", "S", 21), ("10.00", "S", 10))), 21, "-0.01")
    bill = await _book(client, auth, await _imported(client, auth, _written(fmt, invoice)))
    _held_as_stated(bill, invoice)
    at21 = [li for li in bill["line_items"] if D(str(li["taxes"][0]["rate"])) == 21]
    one = {**at21[0], "quantity": 1, "unit_price": 0.13, "line_total": 0.13}
    edited = [one] + [li for li in bill["line_items"] if li not in at21]
    r = await patch_doc(client, auth, bill["id"], "line_items", edited)
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["message_key"] == "documents.err_stated_tax_uncarried", r.text
    after = ok(await client.get(f"/docs/{bill['id']}", headers=auth["headers"]))
    assert after["line_items"] == bill["line_items"]


def _held_as_stated(document: dict, invoice) -> None:
    """Each group of ``document`` is the file's, and every line's tax has its line's sign."""
    assert _booked_groups(document) == _source_groups(invoice)
    for li in document["line_items"]:
        for tax in li["taxes"]:
            assert D(str(tax["amount"])) * D(str(tax["base"])) >= 0, li


# A received e-invoice whose taxes match company purchase codes books with the file's groups after
# those codes are renamed, retagged or removed, and a refusal never strands the document.
_CHANGED_ROWS = [code("IVA 21", 21, "purchase"), code("Exento", 0, "purchase", "exempt")]


def _changed(saved: dict, change: str) -> list[dict]:
    rows = list(saved.values())
    if change == "rename":
        return [{**r, "name": r["name"] + " (compras)"} for r in rows]
    if change == "retag":
        return [{**r, "report_tags": ["box1"]} if r["name"] == "IVA 21" else r for r in rows]
    if change == "remove":
        return [r for r in rows if r["name"] != "Exento"]
    return rows


@pytest.mark.parametrize("change", ["rename", "retag", "remove", "none"])
async def test_book_after_code_change(client, session, change):
    from test_helpers import save_taxes

    auth = await zz_company(client, session, "zzES", "EUR")
    saved = await codes(client, auth, _CHANGED_ROWS, "purchase")
    rid = await _imported(client, auth, _written("ubl", _MIXED))
    if change != "none":
        r = await save_taxes(client, auth["headers"], _changed(saved, change), "purchase")
        assert r.status_code == 200, r.text
    r = await client.post(f"/docs/received/{rid}/book", headers=auth["headers"])
    assert r.status_code == 200, r.text
    bill = ok(await client.get(f"/docs/{r.json()['id']}", headers=auth["headers"]))
    assert _booked_groups(bill) == _source_groups(_MIXED)
    assert D(str(bill["total"])) == _MIXED.payable


@pytest.mark.parametrize("change", ["rename", "retag", "remove"])
async def test_wayout(client, session, change):
    from test_helpers import save_taxes

    auth = await zz_company(client, session, "zzES", "EUR")
    saved = await codes(client, auth, _CHANGED_ROWS, "purchase")
    rid = await _imported(client, auth, _written("ubl", _MIXED))
    r = await save_taxes(client, auth["headers"], _changed(saved, change), "purchase")
    assert r.status_code == 200, r.text
    r = await client.post(f"/docs/received/{rid}/book", headers=auth["headers"])
    first = r.status_code
    await _import(client, auth, _written("ubl", _MIXED))
    await _stored(client, auth, rid)
    r3 = await client.post(f"/docs/received/{rid}/book", headers=auth["headers"])
    assert first == 200, f"first booking refused {first}; after re-import {r3.status_code}"


# A code is taken exactly when it charges the declared tax with the same figures; its shape never
# decides. A received line holds the one tax of its VAT group, so a code made compound (nothing before
# it on the line to compound on) or given a new calculation order charges that tax as before and is
# taken, the groups and the total the file's. Where a code would charge other figures the tax books
# uncoded: driven at received.classified in test_einvoice_door_exit (a line holding two taxes).
_RECODED = {
    "compound": {"is_compound": True},
    "compound_reordered": {"is_compound": True, "default_order": 3},
    "reordered": {"default_order": 3},
}


@pytest.mark.parametrize("fmt", ["ubl", "cii"])
@pytest.mark.parametrize("change", list(_RECODED))
async def test_a_code_changed_after_receipt_is_taken_while_it_charges_the_declared_figures(client, session, change, fmt):
    from test_helpers import save_taxes

    auth = await zz_company(client, session, "zzES", "EUR")
    saved = await codes(client, auth, _CHANGED_ROWS, "purchase")
    rid = await _imported(client, auth, _written(fmt, _MIXED))
    rows = [{**r, **_RECODED[change]} if r["name"] == "IVA 21" else r for r in saved.values()]
    r = await save_taxes(client, auth["headers"], rows, "purchase")
    assert r.status_code == 200, r.text
    bill = await _book(client, auth, rid)
    standard = [t for li in bill["line_items"] for t in li["taxes"] if _letter(t) == "S"]
    assert standard and all(t.get("code_id") == saved["IVA 21"]["id"] for t in standard), standard
    assert _booked_groups(bill) == _source_groups(_MIXED)
    assert D(str(bill["total"])) == _MIXED.payable
    _uncoded_claim_nothing(bill)


@pytest.mark.parametrize("fmt", ["ubl", "cii"])
async def test_a_compound_code_second_in_order_at_receipt_is_taken_and_books_as_stated(client, session, fmt):
    """The company's purchase code for the file's standard group compounds and comes second in order
    when the file arrives: every standard line takes it and the bill books the file's groups and
    total exactly."""
    auth = await zz_company(client, session, "zzES", "EUR")
    rows = [code("IVA 21", 21, "purchase", is_compound=True, default_order=2), code("Exento", 0, "purchase", "exempt")]
    saved = await codes(client, auth, rows, "purchase")
    bill = await _book(client, auth, await _imported(client, auth, _written(fmt, _MIXED)))
    standard = [t for li in bill["line_items"] for t in li["taxes"] if _letter(t) == "S"]
    assert standard and all(t.get("code_id") == saved["IVA 21"]["id"] for t in standard), standard
    assert _booked_groups(bill) == _source_groups(_MIXED)
    assert D(str(bill["total"])) == _MIXED.payable
    _uncoded_claim_nothing(bill)


async def test_a_sender_revision_after_a_code_rename_updates_the_draft_under_the_renamed_code(client, session):
    """A booked draft follows the sender's revision after the matching code was renamed: the update
    goes through, the groups the revision's, each tax under the code as it is named today."""
    from test_helpers import save_taxes

    auth = await zz_company(client, session, "zzES", "EUR")
    saved = await codes(client, auth, _CHANGED_ROWS, "purchase")
    rid = await _imported(client, auth, _written("ubl", _MIXED))
    await _book(client, auth, rid)
    r = await save_taxes(client, auth["headers"], _changed(saved, "rename"), "purchase")
    assert r.status_code == 200, r.text
    revised = _invoice((S21, ("120.00", "E", 0), ("50.00", "Z", 0)), charges=(("10.00", "E", 0),))
    await _import(client, auth, _written("ubl", revised))
    r = await client.post(f"/docs/received/{rid}/update-draft", headers=auth["headers"])
    assert r.status_code == 200, r.text
    bill = ok(await client.get(f"/docs/{r.json()['id']}", headers=auth["headers"]))
    assert _booked_groups(bill) == _source_groups(revised)
    assert D(str(bill["total"])) == revised.payable
    names = {t.get("code") for li in bill["line_items"] for t in li["taxes"] if t.get("code_id")}
    assert names == {"IVA 21 (compras)", "Exento (compras)"}, names


@pytest.mark.parametrize("category", ["AE", "K"])
@pytest.mark.parametrize("where", ["line", "allowance", "charge", "control"])
def test_a_self_assessed_group_with_a_rate_is_unreadable(category, where):
    """Reverse charge (AE) and self-assessed import (K) are the buyer's to assess: the supplier
    charges none, so the file states them at 0% (EN 16931 BR-AE-05, BR-AE-06, BR-AE-08). A rate
    on one is refused naming the term, never read as tax the supplier charged."""
    from celerp.exchange.en16931 import Unreadable, check

    rate = 0 if where == "control" else 21
    lines = ((D("100.00"), category, rate),) if where in ("line", "control") else ((D("100.00"), "S", 21),)
    extra = ((D("10.00"), category, rate),)
    invoice = _invoice(lines, charges=extra if where == "charge" else (),
                       allowances=extra if where == "allowance" else ())
    if where == "control":
        check(invoice)
        return
    with pytest.raises(Unreadable) as refused:
        check(invoice)
    term = {"line": "BT-152", "allowance": "BT-96", "charge": "BT-103"}[where]
    assert refused.value.refusal["message_key"] == "exchange.unreadable.self_assessed_rate", refused.value.refusal
    assert term in str(refused.value) and category in str(refused.value), str(refused.value)
