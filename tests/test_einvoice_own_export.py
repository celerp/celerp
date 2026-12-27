"""Every issued invoice or credit note the product exports as EN 16931 is a file the product's own import accepts
and books at the issued money (en16931.exported: a file our own import refuses is never sent). The header discount
is spread once: the export states each VAT group's allowance from the same figures the import's check expects."""
import random
from decimal import Decimal

import pytest

from celerp.exchange import cii, ubl
from celerp.exchange import en16931 as en

CURRENCIES = {"EUR": 2, "JPY": 0, "BHD": 3}
CATEGORIES = [("standard", 21.0), ("reduced", 10.0), ("standard", 5.5), ("zero", 0.0), ("exempt", 0.0)]


def _priced(lines, currency="EUR", **fields):
    from celerp_docs.doc_money import document_money

    state = {"doc_type": "invoice", "ref_id": "INV-1", "issue_date": "2026-11-03", "currency": currency,
             "company_name": "Seller", "contact_company_name": "Buyer",
             "company_postal": {"country": "ES"}, "contact_postal": {"country": "FR"},
             "line_items": lines, **fields}
    state.update(document_money(state, lines, currency, keep_unrated_tax=False))
    return state


def _line(quantity, price, category, rate, pct=0):
    return {"name": "Item", "quantity": quantity, "unit_price": price, "discount_pct": pct,
            "taxes": [{"code": category.upper(), "category": category, "rate": rate}]}


def _round_trips(state) -> list[str]:
    """What goes wrong when the issued ``state`` is exported, read back as UBL and CII, imported and booked."""
    from celerp_docs.doc_money import document_money
    from celerp_docs.routes_share import einvoice_document

    unit = Decimal(1).scaleb(-CURRENCIES[state["currency"]])
    invoice = en.exported(state, "doc:INV-1")
    wrong = []
    for fmt in (ubl, cii):
        back = fmt.read(fmt.write(invoice))
        try:
            document = einvoice_document(back)
        except en.Unreadable as exc:
            wrong.append(f"{fmt.__name__} refused: {exc}")
            continue
        booked = {**document, "line_items": [{**li, "taxes": [dict(t) for t in li.get("taxes") or []]}
                                              for li in document["line_items"]]}
        booked.update(document_money(booked, booked["line_items"], booked["currency"], keep_unrated_tax=False))
        for field in ("total", "tax"):
            if Decimal(str(booked[field])).quantize(unit) != Decimal(str(state[field])).quantize(unit):
                wrong.append(f"{fmt.__name__} books {field} {booked[field]} for {state[field]}")
    return wrong


CASES = {
    "0.01 off a 21% and an exempt line": ([_line(1, 100, "standard", 21.0), _line(1, 100, "exempt", 0.0)],
                                          {"discount_type": "flat", "discount": 0.01}),
    "0.01 off 9.99 and 33.33": ([_line(1, 9.99, "standard", 21.0), _line(1, 33.33, "exempt", 0.0)],
                                {"discount_type": "flat", "discount": 0.01}),
    "5.00 off three groups": ([_line(1, 9.99, "standard", 21.0), _line(3, 0.07, "exempt", 0.0),
                               _line(2, 17.49, "reduced", 10.0)], {"discount_type": "flat", "discount": 5}),
    "10% off two groups": ([_line(1, 9.99, "standard", 21.0), _line(0.333, 1.005, "exempt", 0.0)],
                           {"discount_type": "percentage", "discount": 10}),
}


@pytest.mark.parametrize("name", list(CASES))
def test_an_exported_discounted_invoice_is_accepted_by_our_import(name):
    lines, fields = CASES[name]
    assert _round_trips(_priced(lines, **fields)) == []


def _generated(rng: random.Random, n: int) -> dict:
    currency = rng.choice(list(CURRENCIES))
    unit = float(Decimal(1).scaleb(-CURRENCIES[currency]))
    inclusive = rng.random() < 0.2
    lines = [_line(rng.choice([1, 2, 3, 0.5, 7, 1.25, 0.333]),
                   rng.choice([9.99, 0.07, 33.33, 100, 1.005, 249.5, 17.49, 263, 1.001]),
                   *rng.choice(CATEGORIES), pct=rng.choice([0, 0, 10, 15, 33.33]))
             for _ in range(rng.randint(2, 5))]
    fields: dict = {"prices_include_tax": True} if inclusive else {}
    if rng.random() < 0.5:
        fields |= {"discount_type": "flat", "discount": rng.choice([unit, 2 * unit, 1.11, 5, 12.34])}
    else:
        fields |= {"discount_type": "percentage", "discount": rng.choice([10, 2.5, 33.33])}
    if n % 7 == 6:
        fields["doc_type"] = "credit_note"
    return _priced(lines, currency, **fields)


@pytest.mark.parametrize("seed", [3, 11, 29])
def test_every_generated_discounted_document_round_trips_through_our_own_import(seed):
    """Prices including tax are an axis the generated documents reach (counted on the priced document), and the only
    export refused is a group whose line taxes, rounded one by one, leave it a whole unit from its rate (BR-CO-17),
    which EN 16931 cannot state: never a file our own import would refuse."""
    rng = random.Random(seed)
    failures, exported, inclusive = [], 0, 0
    for n in range(300):
        state = _generated(rng, n)
        inclusive += any(tx.get("inclusive") for li in state["line_items"] for tx in li["taxes"])
        try:
            wrong = _round_trips(state)
        except en.Unexportable as exc:
            if exc.key != "err_group_tax_rounding":
                failures.append((n, state["currency"], state.get("discount_type"), state.get("discount"), str(exc)))
            continue
        exported += 1
        if wrong:
            failures.append((n, state["currency"], state.get("discount_type"), state.get("discount"), wrong[0][:160]))
    assert inclusive >= 40
    assert exported > 250
    assert failures == []


def test_a_file_our_import_would_refuse_is_never_exported(monkeypatch):
    """exported holds the file it builds to our import's own check: an export whose discount lands in another VAT
    group than the document's tax took it from (the whole 50.00 on the exempt line here, so the 21% group states
    100.00 taxed 15.75) is a file our import refuses, so it is refused, not sent."""
    monkeypatch.setattr(en, "_discount_shares", lambda discount, items, gross, currency:
                        [Decimal(0)] * (len(items) - 1) + [discount])
    lines = [_line(1, 100, "standard", 21.0), _line(1, 100, "exempt", 0.0)]
    with pytest.raises(en.Unexportable) as refused:
        en.exported(_priced(lines, discount_type="flat", discount=50), "doc:INV-1")
    assert refused.value.key == "err_unexportable"
    assert refused.value.params["reason"]["params"]["term"] == "BT-117"
