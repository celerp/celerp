"""A cutover opening reproduces each foreign bank's two balances, in the books' currency and in the
bank's own, exactly as the source states them before the cutover, or the scan refuses naming the bank.
An unknown foreign balance is never migrated as zero, whatever mix of stated, unstated and cancelling
lines leads to it. Seeded generator over cutover ledgers on two foreign banks, each bank's currency either
stated by the source's account list or read from the ledger's lines (steps.bank_currencies): a bank its
lines leave open is asked of a person, never taken to be in the books' currency."""
import random
from datetime import date, timedelta
from decimal import Decimal

import pytest

from celerp.importers.adapters.base import MigrationDecisions, ScanError
from celerp.importers.adapters.exports.book import Account, Book, GLJournal, GLLine
from celerp.importers.adapters.exports import steps
from celerp.importers.adapters.exports.bundle import Source, _journals
from celerp.importers.adapters.exports.ledger import build_ledger
from celerp.importers.schema import CIFMode

CUTOVER = date(2025, 1, 31)
BANKS = {"090": "EUR", "091": "GBP"}


def _ledger_case(rng: random.Random, stated: bool = True) -> tuple[Book, dict[str, tuple[Decimal, Decimal | None]], set[str]]:
    """A book; per bank, the books' and the bank's own balance at the cutover (None: unknown); and the
    banks with a zero line not stating the bank's currency, which may be refused or read as moving nothing."""
    book = Book("xero", base="USD", unstated_balance=None)
    for code, cur in BANKS.items():
        book.accounts[code] = Account(code, f"{cur} bank", "bank", "bank", cur if stated else None)
    book.accounts["300"] = Account("300", "Capital", "equity")
    expected = {code: [Decimal(0), Decimal(0)] for code in BANKS}
    journals, n, unsure = [], 0, set()

    def add(on: date, code: str, base: Decimal, foreign: Decimal | None, currency: str) -> None:
        nonlocal n
        n += 1
        journals.append(GLJournal(f"J:{n}", str(n), on, "Manual Journal", "manual journal", "", str(n), "", currency,
                                  [GLLine(code, base, foreign, "", currency=currency),
                                   GLLine("300", -base, -foreign if foreign is not None else None, "", currency=currency)]))
        if on <= CUTOVER:
            expected[code][0] += base
            if foreign is not None and currency == BANKS[code]:
                if expected[code][1] is not None:
                    expected[code][1] += foreign
            elif base:
                expected[code][1] = None
            else:                                          # a zero line moves nothing at any rate
                unsure.add(code)

    for i in range(rng.randint(1, 6)):
        code = rng.choice(list(BANKS))
        before = i == 0 or rng.random() < 0.8              # a cutover falls after the first transaction
        on = CUTOVER - timedelta(days=rng.randint(0, 20)) if before else CUTOVER + timedelta(days=3)
        # After the cutover a record carries its own lines; only the opening is judged here.
        base = Decimal(rng.choice([0, 1, 50, 110, -110, 999] if before else [1, 50, -110]))
        shape = rng.random()
        if shape < 0.5:                                    # stated in the bank's currency
            foreign = Decimal(rng.choice([0, 1, 100, -100, -110]))
            add(on, code, base, foreign, BANKS[code])
        elif shape < 0.7:                                  # its foreign amount not stated
            add(on, code, base, None, BANKS[code])
        elif shape < 0.8:                                  # a journal kept in the books' currency
            add(on, code, base, None, "USD")
        else:                                              # a pair that cancels in both currencies
            foreign = rng.choice([None, Decimal(100)])
            add(on, code, base, foreign, BANKS[code])
            add(on, code, -base, -foreign if foreign is not None else None, BANKS[code])
    book.journals = journals
    return book, {code: (b, f) for code, (b, f) in expected.items()}, unsure


def _parsed(book: Book) -> bool:
    """The banks' currencies read from the ledger as a source with no currency in its account list is:
    a bank the lines settle is in its own currency, never the books'; every other one is asked, an import
    is refused until it is answered, and the person's answer is taken. Books with no journal in a foreign
    currency hold no foreign bank: nothing is asked and every bank is in the books' currency."""
    steps.bank_currencies(book)
    if not any(book.is_foreign(j.currency) for j in book.journals):
        assert not book.undecided_banks and all(book.accounts[c].currency is None for c in BANKS)
        return False
    for code, cur in BANKS.items():
        assert book.accounts[code].currency in (cur, None), (code, book.accounts[code].currency)
        assert (book.accounts[code].currency is None) == (code in book.undecided_banks), code
    if book.undecided_banks:
        with pytest.raises(ScanError):
            steps.require_decided_banks(book)
    steps.decide_banks(book, {steps.bank_question_key(code): cur for code, cur in BANKS.items()})
    assert not book.undecided_banks and all(book.accounts[c].currency == cur for c, cur in BANKS.items())
    return True


@pytest.mark.parametrize("source", ["stated", "parsed"])
@pytest.mark.parametrize("seed", range(400))
def test_a_cutover_reproduces_each_foreign_bank_balance_or_refuses_naming_it(seed, source):
    book, expected, unsure = _ledger_case(random.Random(seed), stated=source == "stated")
    if source == "parsed" and not _parsed(book):
        return                                         # no foreign bank to migrate
    try:
        ledger = build_ledger(book, MigrationDecisions(mode=CIFMode.CUTOVER, cutover_date=CUTOVER))
    except ScanError as refused:
        named = [code for code in BANKS if f"{code} {BANKS[code]} bank" in str(refused)]
        assert named, str(refused)
        base, own = expected[named[0]]
        # Refused only for a balance it cannot carry: unknown in the bank's currency, or foreign with no books' amount.
        assert own is None or named[0] in unsure or (own and not base), (seed, expected, str(refused))
        return
    [opening] = [e for e in _journals(ledger, Source("xero")) if e.source_external_id == ledger.opening_key] or [None]
    for code, (base, own) in expected.items():
        assert own is not None, (seed, code, "an unknown balance in the bank's own currency was migrated")
        lines = [ln for ln in (opening.lines if opening else []) if ln.account_external_id == code]
        got_base = sum((ln.debit - ln.credit for ln in lines), Decimal(0))
        got_own = sum(((ln.fx_debit or 0) - (ln.fx_credit or 0) for ln in lines if ln.fx_currency == BANKS[code]),
                      Decimal(0))
        assert (got_base, got_own) == (base, own), (seed, code, expected)


def test_the_owners_example_refuses_naming_the_bank():
    """USD books, EUR bank 090: +USD 110 / EUR 100, then -USD 110 with no EUR stated. Its EUR balance
    at the cutover is unknown and its USD balance zero: the scan refuses naming 090."""
    book = Book("xero", base="USD", unstated_balance=None)
    book.accounts["090"] = Account("090", "EUR bank", "bank", "bank", "EUR")
    book.accounts["300"] = Account("300", "Capital", "equity")
    D = Decimal
    book.journals = [GLJournal(f"J:{n}", n, on, "Manual Journal", "manual journal", "", n, "", "EUR",
                               [GLLine("090", D(b), f, "", currency="EUR"), GLLine("300", -D(b), -f if f is not None else None, "", currency="EUR")])
                     for n, on, b, f in (("A", date(2025, 1, 5), "110", D(100)), ("W", date(2025, 1, 6), "-110", None))]
    with pytest.raises(ScanError) as refused:
        build_ledger(book, MigrationDecisions(mode=CIFMode.CUTOVER, cutover_date=CUTOVER))
    assert "090 EUR bank" in str(refused.value)


def test_the_journal_csv_leaves_an_unrecorded_exchange_rate_blank():
    """A foreign line that stores its foreign amounts but no rate exports a blank rate, never 0."""
    from ui.components.journal import journal_csv_rows

    entry = {"ts": "2025-01-05", "je_id": "JE-1", "memo": "", "lines": [
        {"account": "090", "debit": 110, "credit": 0, "fx_currency": "EUR", "fx_debit": 100, "fx_credit": None}]}
    header, *rows = journal_csv_rows({"entries": [entry]}, items=False)
    [row] = [r for r in rows if r[4] == "090"]
    assert row[header.index("fx_debit")] == 100 and row[header.index("exchange_rate")] == ""


def test_the_owners_example_read_from_the_ledger_asks_the_bank_currency():
    """USD books, bank 090 with no currency in the account list: +USD 110 / EUR 100, then -USD 110 with no
    EUR stated. The lines do not settle its currency, so it is asked (EUR suggested) and an import is
    refused until it is answered; answered EUR, the cutover refuses its unknown EUR balance by name."""
    book = Book("xero", base="USD", unstated_balance=None)
    book.accounts["090"] = Account("090", "EUR bank", "bank", "bank")
    book.accounts["300"] = Account("300", "Capital", "equity")
    D = Decimal
    book.journals = [GLJournal(f"J:{n}", n, on, "Manual Journal", "manual journal", "", n, "", "EUR",
                               [GLLine("090", D(b), f, "", currency="EUR"), GLLine("300", -D(b), -f if f is not None else None, "", currency="EUR")])
                     for n, on, b, f in (("A", date(2025, 1, 5), "110", D(100)), ("W", date(2025, 1, 6), "-110", None))]
    steps.bank_currencies(book)
    assert book.accounts["090"].currency is None
    [question] = steps.bank_questions(book)
    assert (question.key, question.source_external_id, question.suggested) == ("bank_currency:090", "090", "EUR")
    assert {"EUR", "USD"} <= set(question.options)
    assert "090 EUR bank" in question.label
    with pytest.raises(ScanError):
        steps.require_decided_banks(book)
    steps.decide_banks(book, {question.key: "EUR"})
    assert book.accounts["090"].currency == "EUR"
    with pytest.raises(ScanError) as refused:
        build_ledger(book, MigrationDecisions(mode=CIFMode.CUTOVER, cutover_date=CUTOVER))
    assert "090 EUR bank" in str(refused.value)
