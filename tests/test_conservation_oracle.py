# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""The mechanism's proof (round 33's systemic ask): a seeded generator over mixed-currency,
sub-cent and signed-historical journal lines, run through the sealed boundaries a fund split
(journal_accounts.split_lines_by_fund/_fund_parts/require_conserved), a copy or reversal
(peer_lines.copy_posted_lines/money.line_sides) and the peer wire format
(peer_journals.transport_lines/_amounts) each touch, asserts that none of them changes what a
line moves, per currency, measured independently of the primitives under test. Reused instead
of a second generator: the historical/current split mirrors the signed-amount shapes
line_sides already normalizes (round 32/33), and allocate_pro_rata's own residue rule
(money.allocate_pro_rata) is exercised through _fund_parts, never re-implemented here."""
import random
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest
from fastapi import HTTPException

from celerp.importers.adapters.exports import steps
from celerp.importers.adapters.exports.book import Account, Book, GLJournal, GLLine
from celerp.models.projections import Projection
from celerp.services import peer_journals
from celerp.services.journal_accounts import normalize_journal_entry, posted_copies, split_lines_by_fund
from celerp.services.money import line_sides, to_decimal, to_stored_float
from celerp.services.peer_lines import copy_posted_lines

BASES = ("USD", "EUR", "JPY")
FUNDS = ("fund-a", "fund-b", "fund-c")
CODES = ("USD", "EUR", "GBP")


def _figure(rng: random.Random) -> Decimal:
    """A signed amount with up to 4 fractional digits (a sub-cent residue, EUR 100.004-shaped,
    well inside the 15 significant digits a float keeps exactly: money.to_stored_float)."""
    cents = rng.randint(-500_000, 500_000)
    extra = rng.choice([0, 4, 5, 19])
    return Decimal(cents) / 100 + Decimal(extra) / 10_000


def _signed_figure(rng: random.Random) -> Decimal:
    """A figure an older release could store on either side, either sign: often trillions of
    whole units, where a stored float keeps no finer than about a thousandth, so with a sub-cent
    figure on the other side the two add up to a net no stored float keeps (money.line_sides then
    keeps the two legs)."""
    if rng.random() < 0.5:
        return _figure(rng)
    return rng.choice((1, -1)) * Decimal(rng.randint(10 ** 12, 9 * 10 ** 12))


def _sides(rng: random.Random, net: Decimal, shape: str) -> tuple[float, float]:
    """A debit and a credit: ``current`` keeps the net on its side, ``one-sided`` stores it signed
    on the debit (an older batch import), ``two-legs`` stores a signed figure on each side."""
    if shape == "current":
        return to_stored_float(max(net, Decimal(0))), to_stored_float(max(-net, Decimal(0)))
    if shape == "one-sided":
        return to_stored_float(net), 0.0
    return (to_stored_float(_signed_figure(rng), posted=True), to_stored_float(_signed_figure(rng), posted=True))


def _line(rng: random.Random, base: str, foreign: str | None, shape: str) -> dict:
    """A journal line moving ``base`` and, when ``foreign`` is given, that currency too, its
    amounts stored as ``shape`` (_sides) says."""
    line = {"account": "6000"}
    line["debit"], line["credit"] = _sides(rng, _figure(rng), shape)
    if foreign:
        line["fx_currency"] = foreign
        line["fx_debit"], line["fx_credit"] = _sides(rng, _figure(rng), shape)
    return line


def _moved(lines: list[dict], base: str) -> dict[str, Decimal]:
    """What ``lines`` move, net, per currency: independent of journal_accounts._moves, the
    production reader this same invariant is checked against (require_conserved)."""
    moved: dict[str, Decimal] = {}
    for line in lines:
        for currency, dr, cr in ((base, "debit", "credit"), (line.get("fx_currency"), "fx_debit", "fx_credit")):
            if not currency:
                continue
            net = to_decimal(line.get(dr) or 0) - to_decimal(line.get(cr) or 0)
            if net:
                moved[currency] = moved.get(currency, Decimal(0)) + net
    return moved


def test_a_line_carried_by_one_fund_with_nothing_to_weigh_keeps_every_amount():
    """One fund holding a zero share (a zero-amount payment's only fund) still carries the whole
    line as posted, finer than cents included; nothing is divided by the zero weight."""
    line = {"account": "1000", "debit": 100.004, "credit": 0, "fx_currency": "EUR", "fx_debit": 50.004}
    [out] = split_lines_by_fund([line], [("f1", Decimal(0))], "USD")
    assert (out["debit"], out["fx_debit"], out["fund_id"]) == (100.004, 50.004, "f1")


@pytest.mark.parametrize("historical", ["current", "one-sided", "two-legs"])
@pytest.mark.parametrize("seed", range(400))
def test_a_lines_money_is_conserved_through_fund_split_copy_and_peer_transport(seed, historical):
    rng = random.Random(seed)
    base = rng.choice(BASES)
    foreign = rng.choice([c for c in BASES if c != base]) if rng.random() < 0.6 else None
    line = _line(rng, base, foreign, historical)
    before = _moved([line], base)

    legs = line_sides(line)
    assert _moved(legs, base) == before, (seed, historical, "sides")
    for leg in legs:
        for key in ("debit", "credit", "fx_debit", "fx_credit"):
            if leg.get(key) is not None:
                assert leg[key] >= 0 and to_stored_float(to_decimal(leg[key]), posted=True) == leg[key], (seed, key)

    shares = [(rng.choice(FUNDS), Decimal(rng.randint(1, 9))) for _ in range(rng.randint(1, 4))]
    parts = split_lines_by_fund([line], shares, base)
    assert _moved(parts, base) == before, (seed, historical, "fund split", shares)

    forward = copy_posted_lines("JE:orig", [line], reverse=False)
    assert _moved(forward, base) == before, (seed, historical, "copy")
    reversed_ = copy_posted_lines("JE:orig", [line], reverse=True)
    assert _moved(reversed_, base) == {c: -n for c, n in before.items()}, (seed, historical, "reverse")

    wire = peer_journals.transport_lines(forward)
    assert _moved(wire, base) == before, (seed, historical, "transport")
    shown = peer_journals._amounts(line)
    assert sum(amount if side == "Dr" else -amount for side, amount in shown) == before.get(base, Decimal(0)), (
        seed, historical, "amounts")


@pytest.mark.parametrize("seed", range(400))
def test_a_banks_currency_traces_only_to_metadata_or_a_persons_answer(seed):
    """steps.bank_currencies never reads a bank's currency off its lines; a bank the source's
    account list does not state is left for a person (bank_questions/decide_banks), suggested
    the one currency its lines show but never assigned it, whatever the book's other evidence
    of a foreign currency is (a foreign journal, a foreign line, or neither)."""
    rng = random.Random(seed)
    base = "USD"
    book = Book("xero", base=base, unstated_balance=None)
    stated = rng.random() < 0.5
    stated_currency = rng.choice(CODES)
    book.accounts["090"] = Account("090", "Bank", "bank", "bank", stated_currency if stated else None)
    foreign_evidence = rng.random() < 0.6
    lines_currency = rng.choice([c for c in CODES if c != base]) if foreign_evidence else base
    journal_currency = lines_currency if rng.random() < 0.5 else base
    # When the journal itself is in base, the line must carry the foreign evidence instead, so
    # `foreign_evidence` always lands at least one real foreign fact in the book.
    forced_foreign_line = foreign_evidence and journal_currency == base
    foreign_line = forced_foreign_line or (rng.choice([True, False]) if foreign_evidence else False)
    line_currency = lines_currency if foreign_line else journal_currency
    amount = Decimal(10)
    book.journals = [GLJournal("J:1", "1", date(2025, 1, 5), "Manual Journal", "manual journal", "", "1", "",
                                journal_currency,
                                [GLLine("090", amount, amount if line_currency != base else None, "", currency=line_currency),
                                 GLLine("090", -amount, -amount if line_currency != base else None, "", currency=line_currency)])] \
        if foreign_evidence else []

    steps.bank_currencies(book)

    if stated:
        assert book.accounts["090"].currency == stated_currency
        assert "090" not in book.undecided_banks
        return
    if not foreign_evidence:
        assert book.accounts["090"].currency is None
        assert "090" not in book.undecided_banks
        return
    assert "090" in book.undecided_banks, (seed, "a bank with no stated currency in a book holding "
                                            "a foreign currency must be asked, never inferred from its lines")
    answer = rng.choice(CODES)
    steps.decide_banks(book, {steps.bank_question_key("090"): answer})
    assert book.accounts["090"].currency == answer, (seed, "the answer, not the lines, decides")


# The persisted level (round 34): the same invariant judged on the entry as the journal
# boundary keeps it (normalize_journal_entry), called directly as any writer reaches it.

async def _company(client) -> uuid.UUID:
    r = await client.post("/auth/register", json={
        "company_name": "Conserved Co", "email": f"pc-{uuid.uuid4().hex[:8]}@test.example",
        "name": "Admin", "password": "pwvalid1"})
    assert r.status_code == 200, r.text
    h = {"Authorization": f"Bearer {r.json()['access_token']}"}
    return uuid.UUID((await client.get("/companies/me", headers=h)).json()["id"])


async def _posted(session, company_id, entries: list[dict]) -> str:
    """A journal entry an older release posted, stored as it was kept then."""
    je_id = f"je:hist:{uuid.uuid4().hex[:10]}"
    session.add(Projection(company_id=company_id, entity_id=je_id, entity_type="journal_entry", version=1,
                           state={"status": "posted", "entries": entries, "memo": "Older entry"},
                           updated_at=datetime.now(timezone.utc)))
    await session.flush()
    return je_id


def _by_account(lines: list[dict], base: str) -> dict:
    """What ``lines`` move per account, each per currency (_moved)."""
    return {account: moved for account in {line["account"] for line in lines}
            if (moved := _moved([line for line in lines if line["account"] == account], base))}


def _historical(books: Decimal, foreign: Decimal, signed: bool) -> list[dict]:
    """An older entry moving ``books`` USD and ``foreign`` EUR from 4000 to 1010, the second
    line signed on one side (an older batch import) or sided."""
    def amount(value: Decimal, on: bool) -> float:
        return to_stored_float(value if on else Decimal(0))
    return [{"account": "1010", "debit": to_stored_float(books), "credit": 0.0, "fx_currency": "EUR",
             "fx_debit": to_stored_float(foreign), "fx_credit": 0.0},
            {"account": "4000", "debit": amount(-books, signed), "credit": amount(books, not signed),
             "fx_currency": "EUR", "fx_debit": amount(-foreign, signed), "fx_credit": amount(foreign, not signed)}]


_TWO_FUNDS = [("fund:a", Decimal(1)), ("fund:b", Decimal(1))]


@pytest.mark.asyncio
async def test_a_sub_cent_foreign_amount_split_over_two_funds_is_stored_as_posted(client, session):
    """The owner's case: EUR 100.004 split 50.004 + 50.000 is stored 100.004, not 100.00."""
    company_id = await _company(client)
    historical = _historical(Decimal("110"), Decimal("100.004"), signed=False)
    source = await _posted(session, company_id, historical)
    data = {"entries": split_lines_by_fund(copy_posted_lines(source, historical, reverse=False), _TWO_FUNDS, "USD")}
    await normalize_journal_entry(session, company_id, data, books_currency="USD")
    assert _by_account(data["entries"], "USD") == _by_account(historical, "USD")


@pytest.mark.asyncio
async def test_a_line_naming_a_posted_entry_it_does_not_conserve_is_refused_not_rounded(client, session):
    """Parts of a posted entry that move another account than it did cannot keep the sub-cent
    figure they carry: the boundary refuses them instead of storing a rounded one."""
    company_id = await _company(client)
    historical = _historical(Decimal("110"), Decimal("100.004"), signed=False)
    source = await _posted(session, company_id, historical)
    parts = split_lines_by_fund(copy_posted_lines(source, historical, reverse=True), _TWO_FUNDS, "USD")
    moved = [{**line, "account": "6000"} if line["account"] == "4000" else line for line in parts]
    with pytest.raises(HTTPException) as refused:
        await normalize_journal_entry(session, company_id, {"entries": moved}, books_currency="USD")
    assert refused.value.status_code == 422
    assert refused.value.detail["message_key"] == "posting.split_not_conserved"


@pytest.mark.asyncio
async def test_a_copy_of_a_signed_line_is_read_as_what_that_line_moved(client, session):
    """A signed line an older release stored, copied with its net on one side, is a copy of it
    even when the entry beside it moves an account the posted entry never touched."""
    company_id = await _company(client)
    historical = _historical(Decimal("110"), Decimal("100"), signed=True)
    source = await _posted(session, company_id, historical)
    copy = {**line_sides(historical[1])[0], "posted_from": source}
    other = {"account": "6000", "debit": 5.0, "credit": 0.0, "posted_from": source}
    assert await posted_copies(session, company_id, [copy, other], "USD") == [True, False]


@pytest.mark.asyncio
@pytest.mark.parametrize("seed", range(40))
async def test_persisted_rows_conserve_what_the_posted_entry_moved(client, session, seed):
    """A generated older entry (sub-cent residues, signed or sided) copied forward, reversed
    and split over generated funds is stored moving exactly what it posted, per account and
    currency, each way round."""
    rng = random.Random(seed)
    company_id = await _company(client)
    historical = _historical(abs(_figure(rng)) + Decimal("0.01"), abs(_figure(rng)) + Decimal("0.01"),
                             signed=rng.random() < 0.5)
    source = await _posted(session, company_id, historical)
    expected = _by_account(historical, "USD")
    for reverse in (False, True):
        shares = [(f"fund:{i}", Decimal(rng.randint(1, 9))) for i in range(rng.randint(1, 4))]
        data = {"entries": split_lines_by_fund(copy_posted_lines(source, historical, reverse=reverse), shares, "USD")}
        await normalize_journal_entry(session, company_id, data, books_currency="USD")
        assert _by_account(data["entries"], "USD") == {
            account: {c: -n if reverse else n for c, n in moved.items()} for account, moved in expected.items()
        }, (seed, reverse)
