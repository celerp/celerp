"""A seeded generative oracle for what a foreign journal line means.

A line carrying a foreign amount F at a rate R beside a books amount B means one figure: it is
accepted only when B is F x R up to what rounding each stored figure allows. Random lines go
through both doors a person uses, the journal import and the typed entry, and the test judges
each against its own reference predicate, computed here in Decimal from the stored precision of
each figure. It asserts:

- the import accepts a line exactly when the reference predicate holds: F given finer than its
  currency's minor unit is refused by name at both doors, never rounded into another figure;
- the typed door, which works out B itself, stores the line the import stores for the same figures;
- for each foreign currency, the books total (GL) of its lines and what the bank list reads from
  them (``_bank_amounts`` on a bank kept in that currency: each foreign amount at its stored rate)
  differ by no more than the lines' bounds;
- an amount from a few units up to 1e100, given to more digits than a stored float keeps, is
  stored exactly as given or the entry is refused by name: an entry is accepted exactly when each
  of its amounts is given to the books' unit, reads back from its stored float unchanged and below
  the books' bound, and balances;
- the accepted amounts, each in range, sum past the bound in one bank's account, and its ledger
  and the bank list read that balance as the exact sum of what is stored, never a refusal.
"""

from __future__ import annotations

import random
import re
import uuid
from decimal import ROUND_HALF_UP, Context, Decimal, localcontext

import pytest

from celerp.models.projections import Projection
from celerp.services.currencies import CURRENCIES
from celerp.services.money import money_text

pytestmark = pytest.mark.asyncio

SEED = 20261128
CASES_PER_BASE = 130
# Precision as ISO 4217 states it, written out here so the predicate does not lean on the product.
_DP = {**dict.fromkeys(("BIF", "CLP", "DJF", "GNF", "ISK", "JPY", "KMF", "KRW", "PYG", "RWF", "UGX", "VND", "VUV",
                         "XAF", "XOF", "XPF"), 0),
       **dict.fromkeys(("BHD", "IQD", "JOD", "KWD", "LYD", "OMR", "TND"), 3), "CLF": 4}
_RATE_DP = 12


def _dp(currency: str) -> int:
    return _DP.get(currency, 2)


def _q(value: Decimal, places: int) -> Decimal:
    return value.quantize(Decimal(10) ** -places, rounding=ROUND_HALF_UP)


def _unit(currency: str) -> Decimal:
    return Decimal(10) ** -_dp(currency)


def _sig(value: Decimal, places: int) -> int:
    """Places that keep *value* within 15 significant digits, so a float carries it exactly."""
    whole = len(str(int(abs(value)))) if abs(value) >= 1 else 0
    return max(0, min(places, 15 - whole))


def _bound(fx: Decimal, rate: Decimal, base: str, currency: str) -> Decimal:
    return _unit(base) + rate * _unit(currency) + fx * Decimal(10) ** -_RATE_DP / 2


def _finer(fx: Decimal, currency: str) -> bool:
    """F given finer than its currency's minor unit: refused by name, never rounded."""
    return _q(fx, _dp(currency)) != fx


def _means_one_figure(books: Decimal, fx: Decimal, rate: Decimal, base: str, currency: str) -> bool:
    """The reference predicate on the figures as they are stored."""
    stored_fx, stored_books, stored_rate = _q(fx, _dp(currency)), _q(books, _dp(base)), _q(rate, _RATE_DP)
    return (not _finer(fx, currency)
            and abs(stored_books - stored_fx * stored_rate) <= _bound(stored_fx, stored_rate, base, currency))


def _log_uniform(rng: random.Random, low: float, high: float) -> Decimal:
    import math

    return Decimal(repr(math.exp(rng.uniform(math.log(low), math.log(high)))))


def _case(rng: random.Random, base: str, currencies: list[str]) -> dict:
    """One random line: a currency, F, R given to 2..12 places, and B exact, rounded or perturbed."""
    while True:
        currency = rng.choice(currencies)
        raw_fx = _log_uniform(rng, 1e-2, 1e12)
        fx = _q(raw_fx, _sig(raw_fx, _dp(currency) + rng.choice((0, 0, 1, 2))))
        rate = _log_uniform(rng, 1e-6, 1e4)
        rate = _q(rate, _sig(rate, rng.randint(2, _RATE_DP)))
        stored_fx = _q(fx, _dp(currency))
        if not stored_fx or not rate or not Decimal("0.01") <= stored_fx * rate <= Decimal("1e11"):
            continue
        exact = stored_fx * rate
        bound = _bound(stored_fx, rate, base, currency)
        mode = rng.choice(("exact", "raw", "near", "near", "far"))
        if mode == "exact":
            books = exact
        elif mode == "raw":
            books = fx * rate
        elif mode == "near":  # around the bound, a few books' units either side of it
            books = exact + rng.choice((-1, 1)) * (bound + rng.randint(-2, 2) * _unit(base))
        else:
            books = exact * Decimal(repr(rng.choice((0.5, 0.9, 0.999, 1.001, 1.1, 2.0))))
        books = _q(books, _dp(base))
        typed_books = _q(stored_fx * rate, _dp(base))
        if books > 0 and typed_books > 0:
            return {"currency": currency, "fx": fx, "rate": rate, "books": books, "typed_books": typed_books,
                    "side": rng.choice(("debit", "credit"))}


def _lines(case: dict, books: Decimal, typed: bool) -> list[dict]:
    side, other = case["side"], "credit" if case["side"] == "debit" else "debit"
    if typed:
        foreign = {"account": "6100", side: float(case["fx"]), "currency": case["currency"], "rate": float(case["rate"])}
    else:
        foreign = {"account": "6100", side: float(books), f"fx_{side}": float(case["fx"]),
                   "fx_currency": case["currency"], "fx_rate": float(case["rate"])}
    return [foreign, {"account": "4100", other: float(books)}]


async def _stored_line(session, company_id, entity_id: str) -> dict | None:
    row = await session.get(Projection, (company_id, entity_id))
    return row.state["entries"][0] if row is not None else None


def _money(line: dict) -> dict:
    """A stored line's figures; an empty side is 0 typed and absent imported."""
    return {k: line.get(k) or None for k in ("debit", "credit", "fx_debit", "fx_credit", "fx_currency", "fx_rate")}


@pytest.mark.parametrize("base", ["USD", "JPY", "KWD", "THB"])
async def test_a_foreign_line_is_accepted_exactly_when_its_books_amount_is_its_amount_at_its_rate(
        client, session, auth, base):
    from celerp.services.company_lock import locked_company
    from celerp_accounting.routes import _bank_amounts

    company_id = uuid.UUID(str(auth["company_id"]))
    company = await locked_company(session, company_id)
    company.settings = {**(company.settings or {}), "currency": base}
    await session.commit()

    rng = random.Random(f"{SEED}:{base}")
    currencies = sorted({*CURRENCIES, "JPY", "VND", "KWD"} - {base})
    cases = [_case(rng, base, currencies) for _ in range(CASES_PER_BASE)]
    for case in cases:
        case["je"] = f"je:{uuid.uuid4()}"
    for start in range(0, len(cases), 50):
        r = await client.post("/accounting/import/batch", headers=auth["headers"], json={"records": [{
            "entity_id": case["je"], "event_type": "acc.journal_entry.created", "source": "csv",
            "idempotency_key": uuid.uuid4().hex,
            "data": {"status": "posted", "ts": "2026-03-01", "memo": "oracle",
                     "entries": _lines(case, case["books"], typed=False)}} for case in cases[start:start + 50]]})
        assert r.status_code == 200, r.text

    held: dict[str, list[dict]] = {}
    for case in cases:
        imported = await _stored_line(session, company_id, case["je"])
        expected = _means_one_figure(case["books"], case["fx"], case["rate"], base, case["currency"])
        assert (imported is not None) == expected, (base, case, imported)
        typed = await client.post("/accounting/journal-entries", headers=auth["headers"], json={
            "ts": "2026-03-01", "memo": "oracle", "idempotency_token": uuid.uuid4().hex,
            "entries": _lines(case, case["typed_books"], typed=True)})
        if _finer(case["fx"], case["currency"]):
            assert typed.status_code == 422, (base, case, typed.text)
            assert typed.json()["detail"]["message_key"] == "acct.err_amount_minor_unit", (base, case, typed.text)
            assert imported is None, (base, case, imported)
            continue
        assert typed.status_code == 200, (base, case, typed.text)
        typed_line = await _stored_line(session, company_id, typed.json()["je_id"])
        held.setdefault(case["currency"], []).append(typed_line)
        if imported is not None:
            held[case["currency"]].append(imported)
            if case["books"] == case["typed_books"]:
                assert _money(typed_line) == _money(imported), (base, case, typed_line, imported)

    for currency, lines in held.items():
        gl = sum(Decimal(str(ln.get("debit") or 0)) - Decimal(str(ln.get("credit") or 0)) for ln in lines)
        bank = slack = Decimal(0)
        for ln in lines:
            fx_in, fx_out = _bank_amounts(ln, currency, base)
            rate = Decimal(str(ln["fx_rate"]))
            bank += (fx_in - fx_out) * rate
            slack += _bound(fx_in + fx_out, rate, base, currency)
        assert abs(gl - bank) <= slack, (base, currency, gl, bank, slack)


def _kept(value: Decimal, base: str) -> bool:
    """The reference: *value* as typed is read back exactly from its float (else it is refused as
    typed, never changed on the way in) and, rounded to the books' unit, is below 10**15 and its
    stored float reads back as it."""
    rounded = _q(value, _dp(base))
    return (Decimal(str(float(value))) == value and abs(rounded) < Decimal(10) ** 15
            and Decimal(str(float(rounded))) == rounded)


def _wide_amount(rng: random.Random, base: str) -> Decimal:
    """An amount of 1 to 100 digits before the point, given to the books' unit and a digit more at times."""
    whole = rng.choice((rng.randint(1, 13), rng.randint(14, 18), rng.randint(14, 18), rng.randint(19, 100)))
    places = _dp(base) + rng.choice((0, 0, 1))
    digits = str(rng.randint(1, 9)) + "".join(rng.choice("0123456789") for _ in range(whole + places - 1))
    return Decimal(digits).scaleb(-places)


@pytest.mark.parametrize("base", ["USD", "JPY", "KWD"])
async def test_an_amount_is_stored_exactly_as_given_or_refused(client, session, auth, base):
    from celerp.services.company_lock import locked_company

    company_id = uuid.UUID(str(auth["company_id"]))
    company = await locked_company(session, company_id)
    company.settings = {**(company.settings or {}), "currency": base}
    await session.commit()

    bank = await client.post("/accounting/bank-accounts", headers=auth["headers"], json={
        "bank_name": "Oracle", "bank_type": "checking", "currency": base})
    assert bank.status_code == 200, bank.text
    cash = bank.json()["chart_account_code"]

    rng = random.Random(f"{SEED}:wide:{base}")
    cases = []
    with localcontext(Context(prec=150)):  # the reference only; never around a request
        for n in range(62):
            total = _wide_amount(rng, base)
            # The owner's case among them: a debit and the same split over two credits, one of a single unit.
            # A split one digit finer than the currency is refused by name, balanced or not: never rounded.
            pick, share = rng.random(), total * Decimal(repr(rng.uniform(0.1, 0.9)))
            part = total - _unit(base) if pick < 0.4 else _q(share, _dp(base) + (pick >= 0.7))
            amounts = (total, part, total - part)
            if n >= 60:   # two amounts near the bound, each storable: together they pass it in one account
                amounts = (Decimal("900000000000000"), Decimal("400000000000000"), Decimal("500000000000000"))
            rounded = [_q(a, _dp(base)) for a in amounts]
            storable = all(_kept(a, base) for a in amounts)
            finer = list(amounts) != rounded
            cases.append({"je": f"je:{uuid.uuid4()}", "amounts": amounts, "rounded": rounded,
                          "expected": storable and not finer and rounded[0] == rounded[1] + rounded[2],
                          "finer_but_balanced": storable and finer and amounts[0] == amounts[1] + amounts[2]})
    r = await client.post("/accounting/import/batch", headers=auth["headers"], json={"records": [{
        "entity_id": case["je"], "event_type": "acc.journal_entry.created", "source": "csv",
        "idempotency_key": uuid.uuid4().hex,
        "data": {"status": "posted", "ts": "2026-03-01", "memo": "oracle", "entries": [
            {"account": cash, "debit": str(case["amounts"][0])}, {"account": "4100", "credit": str(case["amounts"][1])},
            {"account": "4100", "credit": str(case["amounts"][2])}]}} for case in cases]})
    assert r.status_code == 200, r.text
    accepted, held = 0, Decimal(0)
    for case in cases:
        row = await session.get(Projection, (company_id, case["je"]))
        rounded = case["rounded"]
        assert (row is not None) == case["expected"], (base, case, row and row.state["entries"])
        if row is None:
            continue
        accepted += 1
        stored = [Decimal(str(ln.get("debit") or ln.get("credit"))) for ln in row.state["entries"]]
        assert stored == rounded, (base, case, stored)
        assert stored[0] == stored[1] + stored[2], (base, case, stored)
        held += stored[0]
    assert 0 < accepted < len(cases), accepted   # the cases reach both sides of the rule
    assert any(c["finer_but_balanced"] for c in cases), base   # a balanced journal finer than the unit, refused

    # Reading never refuses: the bank's balance, each amount in range, sums past the bound and reads
    # exactly as the sum of what is stored, in its ledger and in the bank list.
    assert held >= Decimal(10) ** 15, held
    ledger = await client.get(f"/accounting/ledger/{cash}", headers=auth["headers"])
    assert ledger.status_code == 200, ledger.text
    assert Decimal(ledger.json()["closing_balance"]) == held, (held, ledger.json()["closing_balance"])
    banks = await client.get("/accounting/bank-accounts", headers=auth["headers"])
    assert banks.status_code == 200, banks.text
    assert [b["balance"] for b in banks.json()["items"] if b["chart_account_code"] == cash] == [money_text(held, base)], held

    # The typed door refuses an amount past the books' bound as invalid input, never a server error.
    for amount in (1e15, 1e16 + 2, 1e100):
        typed = await client.post("/accounting/journal-entries", headers=auth["headers"], json={
            "ts": "2026-03-01", "memo": "oracle", "idempotency_token": uuid.uuid4().hex,
            "entries": [{"account": "6100", "debit": amount}, {"account": "4100", "credit": amount}]})
        assert typed.status_code == 422, (amount, typed.text)


def _typed_amount(rng: random.Random) -> str:
    """A figure as a user types it: 14 to 15 digits before the point and 1 or 2 after, so 15 to 17
    significant digits, some of which no float keeps exactly."""
    whole = str(rng.randint(1, 9)) + "".join(rng.choice("0123456789") for _ in range(rng.randint(13, 14)))
    return f"{whole}.{rng.randint(0, 99):02d}" if rng.random() < 0.8 else f"{whole}.{rng.randint(1, 9)}"


def _as_json_number(payload: dict, text: str) -> str:
    """The request body with every "AMOUNT" placeholder written as the JSON number *text*."""
    import json

    return json.dumps(payload).replace('"AMOUNT"', text)


@pytest.mark.parametrize("door", ["journal", "document_line", "payment", "opening_balance", "import_row",
                                  "item_import_cell", "ai_argument"])
async def test_a_typed_amount_sent_as_a_json_number_is_stored_as_typed_or_refused_naming_it(client, auth, door):
    """Every typed door reads a number from its text: a figure a stored float keeps exactly is
    accepted, one it would change (99999999999999.99 stored as ...98) is refused naming it as typed.
    The doors are a request's JSON number, an item file's price cell and the assistant's tool
    arguments (read by _parse_call, then sent to the API as the assistant sends them)."""
    from celerp.ai.service import LIST_TOOLS, _parse_call

    rng = random.Random(f"{SEED}:typed:{door}")
    texts = ["99999999999999.99", "99999999999999.98", *(_typed_amount(rng) for _ in range(8))]
    headers = {**auth["headers"], "content-type": "application/json"}
    for text in texts:
        kept = Decimal(repr(float(text))) == Decimal(text)
        journal = {"ts": "2026-03-01", "memo": "typed", "idempotency_token": uuid.uuid4().hex,
                   "entries": [{"account": "6100", "debit": "AMOUNT"}, {"account": "4100", "credit": "AMOUNT"}]}
        if door == "ai_argument":
            *_, args, error = _parse_call(
                {"id": "c1", "function": {"name": LIST_TOOLS, "arguments": _as_json_number(journal, text)}}, {}, set())
            if args is None:
                assert not kept and text in str(error), (door, text, error)
                continue
            r = await client.post("/accounting/journal-entries", headers=auth["headers"], json=args)
        elif door == "item_import_cell":
            r = await client.post("/items/import/rows", headers=auth["headers"], json={
                "rows": [{"sku": f"T{uuid.uuid4().hex[:8]}", "name": "typed", "quantity": "1", "sell_by": "piece", "location_name": "Main",
                          "cost_price": text, "retail_price": text}], "idempotency_key": uuid.uuid4().hex})
        elif door == "journal":
            url, body = "/accounting/journal-entries", journal
        elif door == "document_line":
            url, body = "/docs", {"doc_type": "invoice", "line_items": [{"name": "S", "quantity": 1, "unit_price": "AMOUNT"}]}
        elif door == "payment":
            r = await client.post("/docs", headers=auth["headers"], json={
                "doc_type": "invoice", "line_items": [{"name": "S", "quantity": 1, "unit_price": 99999999999999.0}]})
            assert r.status_code == 200, r.text
            doc = r.json()["id"]
            assert (await client.post(f"/docs/{doc}/finalize", headers=auth["headers"])).status_code == 200
            url, body = f"/docs/{doc}/payment", {"amount": "AMOUNT", "payment_date": "2026-03-02", "bank_account": "1111"}
        elif door == "opening_balance":
            url, body = "/accounting/bank-accounts", {"bank_name": f"B{uuid.uuid4().hex[:6]}",
                                                      "account_number": uuid.uuid4().hex[:8], "bank_type": "checking",
                                                      "currency": "USD", "opening_balance": "AMOUNT"}
        else:
            url, body = "/accounting/import/batch", {"records": [{
                "entity_id": f"je:{uuid.uuid4()}", "event_type": "acc.journal_entry.created", "source": "csv",
                "idempotency_key": uuid.uuid4().hex, "data": {"status": "posted", "ts": "2026-03-01", "memo": "typed",
                "entries": [{"account": "6100", "debit": "AMOUNT"}, {"account": "4100", "credit": "AMOUNT"}]}}]}
        if door not in ("ai_argument", "item_import_cell"):
            r = await client.post(url, headers=headers, content=_as_json_number(body, text))
        if kept:
            # Accepted where nothing else refuses it (a payment past what is owed is refused as that).
            assert "money.err_amount_unstorable" not in r.text, (door, text, r.text)
            assert door == "payment" or r.status_code == 200, (door, text, r.text)
            continue
        assert r.status_code == 422, (door, text, r.status_code, r.text)
        assert text in r.text, (door, text, r.text)


@pytest.mark.parametrize("cell", ["1000000000000000.5", "1,000,000,000,000,000.50 USD"])
async def test_an_item_price_cell_past_the_books_bound_is_refused_at_its_cell_naming_it(client, auth, cell):
    """A price a float keeps but the books cannot hold (past MAX_AMOUNT) is refused at its cell, row
    and column named with the figure as typed, as a figure no float keeps is; never later as a
    worked-out amount without its row."""
    sku = f"T{uuid.uuid4().hex[:8]}"
    r = await client.post("/items/import/rows", headers=auth["headers"], json={
        "rows": [{"sku": sku, "name": "bound", "quantity": "1", "sell_by": "piece", "location_name": "Main",
                  "retail_price": cell}], "idempotency_key": uuid.uuid4().hex})
    assert r.status_code == 422, r.text
    errors = r.json()["detail"]["errors"]
    figure = format(Decimal(cell.removesuffix(" USD").replace(",", "")), "f")   # as money's refusal writes it
    assert [(e["row"], e["field"], e["code"]) for e in errors] == [(1, "retail_price", "amount_unstorable")], errors
    assert figure in errors[0]["message"], errors
    items = await client.get(f"/items?q={sku}", headers=auth["headers"])
    assert sku not in items.text, items.text


def _grouped(text: str) -> str:
    """*text* with its whole digits grouped in threes by commas, as a statement or a file prints it."""
    whole, _, frac = text.partition(".")
    return f"{int(whole):,}" + (f".{frac}" if frac else "")


def _decimal_comma(text: str) -> str:
    """*text* as a decimal-comma locale prints it: points group the thousands, a comma marks the decimals."""
    return _grouped(text).translate(str.maketrans(",.", ".,"))


@pytest.mark.parametrize("door", ["bank_csv", "bank_debit", "item_price_cell", "ai_receipt", "fair_value_file",
                                  "cost_cell"])
async def test_a_money_text_is_read_as_typed_or_refused_never_as_another_number(door):
    """Every door that reads money from text reads it one way (money.money_number): grouping in
    threes by commas or by spaces (plain, no-break or thin) and a point decimal are the figure as
    typed; a decimal comma or any other grouping ("12,50", "1.234,56", "12,5", "12 50") is refused
    as no number, never read as 1250 or 1.23456. A grouped figure no float keeps is refused naming
    it where the door keeps a float. A door that takes no negative (a debit cell, a fair value, a
    cost) is not given one to read."""
    from fastapi import HTTPException

    from celerp_accounting.csv_parser import parse_bank_csv
    from celerp_ai.routes import _num
    from celerp_fixed_assets.ui_routes import _fair_value
    from celerp_inventory.services import CostTextInvalid, parse_cost, parse_import_money

    rng = random.Random(f"{SEED}:text:{door}")
    typed = [_typed_amount(rng) for _ in range(6)]
    spaced = [_grouped(t).replace(",", sep) for t, sep in zip(typed, " \u00a0\u2009 \u00a0\u2009")]
    readable = ["1,234.56", "-12.50", "12", ".5", "7.", "1 234.56", *(_grouped(t) for t in typed), *spaced]
    unreadable = ["-12,50", "1.234,56", "12,5", "12,50", "1,23,456.00", "1,2345.00", "12 50", "1 2345",
                  "1 23 456", "1,234 567", *(_decimal_comma(t) for t in typed)]
    if door in ("bank_debit", "fair_value_file", "cost_cell"):
        readable = [text for text in readable if not text.startswith("-")]

    def read(text):
        if door in ("bank_csv", "bank_debit"):
            head, cells = ("Amount", f'"{text}"') if door == "bank_csv" else ("Debit,Credit", f'"{text}",')
            line = parse_bank_csv(f"Date,Description,{head}\n2026-01-02,X,{cells}\n".encode())["lines"][0]
            return None if "no_amount" in line["flags"] else Decimal(line["amount"]) * (1 if door == "bank_csv" else -1)
        if door == "item_price_cell":
            amount, code = parse_import_money(f"{text} USD", "USD")
            assert (amount is None) == (code == "invalid_value"), (text, amount, code)
            return amount
        if door == "fair_value_file":
            value = _fair_value(text)
            return None if value is None else Decimal(value)
        if door == "cost_cell":
            try:
                return parse_cost(text)
            except CostTextInvalid:
                return None
        return _num(text)

    for text in readable:
        figure = Decimal(re.sub(r"[,\s]", "", text))
        kept = Decimal(repr(float(figure))) == figure
        if door in ("item_price_cell", "ai_receipt") and not kept:
            with pytest.raises(HTTPException) as refused:
                read(text)
            assert format(figure, "f") in str(refused.value.detail), (door, text, refused.value.detail)
            continue
        got = read(text)
        assert got is not None and Decimal(repr(got) if isinstance(got, float) else got) == figure, (door, text, got)
    for text in unreadable:
        assert read(text) is None, (door, text)
