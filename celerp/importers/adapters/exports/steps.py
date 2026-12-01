# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Reading steps every source shares once its files are in a `Book`: the base currency,
foreign bank accounts, contact roles, tax rates, the trial balances rolled up from the
first record, the aged balances' date checked against the ledger, and every amount checked
against its currency's minor units."""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal

from celerp.importers.adapters.base import MappingQuestion, ScanError
from celerp.importers.adapters.exports.book import PROFIT_AND_LOSS, ZERO, Book
from celerp.services import currencies
from celerp.services.money import currency_dp, round_money
from ui.i18n import t


def show(on: date) -> str:
    return f"{on.day} {on:%b %Y}"


def month_end(on: date) -> date:
    following = date(on.year + on.month // 12, on.month % 12 + 1, 1)
    return date.fromordinal(following.toordinal() - 1)


def base_currency(book: Book) -> str:
    """The currency of the journals that state no foreign amount on any line."""
    found = Counter(j.currency for j in book.journals if j.currency and all(ln.foreign is None for ln in j.lines))
    if not found:
        raise ScanError(t("migration.err_export_no_base"))
    return found.most_common(1)[0][0]


def bank_currencies(book: Book) -> None:
    """Each bank account's currency the source's account list does not state, read from its lines. In
    books that hold no foreign currency every bank is in the books' currency. Otherwise a bank is in a
    foreign currency when every line on it states its amount in that one currency; any other bank (a line
    in the books' currency, a foreign line stating no amount, or no lines) is left for a person to choose
    (bank_questions), with the one currency its lines show suggested: a missing foreign amount is no
    evidence of the books' currency."""
    if not any(book.is_foreign(j.currency) for j in book.journals):
        return
    seen: dict[str, set[str]] = defaultdict(set)
    unstated: set[str] = set()
    for j in book.journals:
        for ln in j.lines:
            seen[ln.account].add(j.currency if book.is_foreign(j.currency) else book.base)
            if ln.foreign is None or not book.is_foreign(j.currency):
                unstated.add(ln.account)
    for code, account in book.accounts.items():
        if account.control != "bank" or account.currency:
            continue
        shown = seen.get(code, set())
        if len(shown) == 1 and code not in unstated:
            account.currency = next(iter(shown))
        else:
            book.undecided_banks[code] = next(iter(shown)) if len(shown) == 1 else None


def bank_question_key(code: str) -> str:
    return f"bank_currency:{code}"


def bank_questions(book: Book) -> tuple[MappingQuestion, ...]:
    """The currency of each bank account the source leaves open, asked of the person importing it (as
    Sage 50's books' currency is: any currency Celerp keeps, with the one the lines suggest)."""
    return tuple(MappingQuestion(bank_question_key(code), t("migration.bank_currency_source"), code,
                                 t("migration.bank_currency_question", account=f"{code} {book.accounts[code].name}"),
                                 currencies.CURRENCIES, suggested)
                 for code, suggested in sorted(book.undecided_banks.items()))


def decide_banks(book: Book, mappings: dict[str, str]) -> None:
    """Each open bank account in the currency the person chose for it (services.migrations refuses an
    answer the question does not offer)."""
    for code in list(book.undecided_banks):
        if (chosen := mappings.get(bank_question_key(code))) in currencies.CURRENCIES:
            book.accounts[code].currency = chosen
            del book.undecided_banks[code]


def require_decided_banks(book: Book) -> None:
    """An import is built only once every bank account's currency is known."""
    if questions := bank_questions(book):
        raise ScanError(t("migration.err_answer_missing", question=questions[0].label))


def roles_from_ledger(book: Book) -> None:
    receivable, payable = book.controlled("receivable"), book.controlled("payable")
    for j in book.journals:
        for ln in j.lines:
            contact = ln.contact or j.contact
            if contact and ln.account in receivable:
                book.contact(contact).roles.add("customer")
            elif contact and ln.account in payable:
                book.contact(contact).roles.add("supplier")


def tax_rates(book: Book) -> None:
    """A tax code's rate from a leading percentage in its name, otherwise from the lines that use it."""
    for code in book.tax_codes.values():
        head = code.name.split("%", 1)[0].strip()
        if "%" in code.name and head.replace(".", "", 1).isdigit():
            code.rate = Decimal(head)
        else:
            rates = {(x.amount * 100 / ln.net).quantize(Decimal("0.1")) for d in book.documents.values()
                     for ln in d.lines for x in ln.taxes if x.code == code.name and ln.net}
            code.rate = rates.pop() if len(rates) == 1 else ZERO
        if code.rate:
            # A source that names each rate's own account keeps it; others post to the tax account.
            code.account = code.account or book.tax_account
            if code.account is None:
                raise ScanError(t("migration.err_export_tax_account", tax=code.name))


def roll_up_trial_balances(book: Book, years: list[dict[date, dict[str, Decimal]]]) -> None:
    """Balances from the first record at each date a trial balance states. Each year's
    trial balances state profit and loss for that financial year so far and carry earlier
    years' profit in retained earnings."""
    earlier: dict[str, Decimal] = defaultdict(lambda: ZERO)
    retained = book.control("retained_earnings")
    for year in sorted(years, key=min):
        for on, balances in sorted(year.items()):
            out = dict(balances)
            for code, carried in earlier.items():
                out[code] = out.get(code, ZERO) + carried
            profit = sum(earlier.values(), ZERO)
            for code in retained[:1]:
                out[code] = out.get(code, ZERO) - profit
            book.trial_balances[on] = out
        for code, value in year[max(year)].items():
            if book.accounts[code].account_type in PROFIT_AND_LOSS:
                earlier[code] += value


def refuse_stale_aged(book: Book, label: str, as_at: date) -> None:
    """An aged report must state the balances as at the last ledger date or later."""
    last = book.journals[-1].date if book.journals else None
    if last and as_at < last:
        raise ScanError(t("migration.err_export_aged_stale", label=label, as_at=show(as_at), last=show(last)))


def check_precision(book: Book) -> None:
    """Every amount the set states fits the minor units of its currency: each is imported as the
    source printed it, never rounded to fit. One that does not refuses the set by name."""
    def fits(value: Decimal | None, currency: str, where: str) -> None:
        currency = currency or book.base
        if value is not None and value != round_money(value, currency):
            raise ScanError(t("migration.err_export_precision", where=where, value=f"{value:,f}", currency=currency,
                              places=currency_dp(currency)))

    for doc in book.documents.values():
        where = " ".join(filter(None, (doc.file, doc.number)))
        for value in (doc.total, doc.tax_total, doc.paid, doc.amount_due, *doc.applied.values(),
                      *doc.withheld.values(), *(v for ln in doc.lines for v in (ln.net, *(x.amount for x in ln.taxes)))):
            fits(value, doc.currency, where)
    for j in book.journals:
        where = " ".join(filter(None, (j.source, j.reference or j.number)))
        for ln in j.lines:
            fits(ln.amount, book.base, where)
            fits(ln.foreign, j.currency, where)
    for on, balances in book.trial_balances.items():
        for code, value in balances.items():
            fits(value, book.base, f"{book.accounts[code].label}, {show(on)}")
    for on, owed in book.aged.values():
        for contact, value in owed.items():
            fits(value, book.base, f"{contact}, {show(on)}")
