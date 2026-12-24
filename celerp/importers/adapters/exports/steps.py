# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Reading steps every source shares once its files are in a `Book`: the books' and each bank
account's currency (asked of a person whenever the source does not state it), contact roles,
tax rates, the trial balances rolled up from the first record, the aged balances' date checked
against the ledger, every amount checked against its currency's minor units, and a document's tax
spread over its lines."""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal

from celerp.importers.adapters.base import CURRENCY_QUESTION, MappingQuestion, MigrationDecisions, ScanError
from celerp.importers.adapters.exports.book import PROFIT_AND_LOSS, ZERO, Book, DocLine, GLJournal, GLLine, LineTax
from celerp.services import currencies
from celerp.services.money import allocate_pro_rata, currency_dp, money_total, round_money, to_decimal
from ui.i18n import t


def show(on: date) -> str:
    return f"{on.day} {on:%b %Y}"


def month_end(on: date) -> date:
    following = date(on.year + on.month // 12, on.month % 12 + 1, 1)
    return date.fromordinal(following.toordinal() - 1)


def suggested_base(book: Book) -> str:
    """The currency most journals that state no foreign amount are in, offered as the books' currency
    (currency_question) and never applied: a transaction's currency is no proof of the books'. "" when
    no journal suggests one."""
    found = Counter(j.currency for j in book.journals if j.currency and all(ln.foreign is None for ln in j.lines))
    return found.most_common(1)[0][0] if found else ""


def currency_question(suggested: str | None) -> MappingQuestion:
    return MappingQuestion(CURRENCY_QUESTION, t("migration.books_currency_source"), "",
                           t("migration.books_currency_question"), currencies.CURRENCIES, suggested)


def chosen_currency(decisions: MigrationDecisions) -> str:
    """The currency the person chose for the books: an import is built only in a chosen one."""
    currency = decisions.mappings.get(CURRENCY_QUESTION)
    if not currency:
        raise ScanError(t("migration.err_books_currency"))
    return currency


def bank_currencies(book: Book) -> None:
    """Each bank account whose currency the source's account list does not state, in books that hold any
    currency besides their own (a journal's, a document's, an account's, a contact's, or a line's), is
    left for a person to choose (bank_questions), with the one currency its lines show suggested: a
    line's currency is a suggestion, never proof of the account's. In books that hold no other currency
    every bank is in the books' currency."""
    foreign = any(book.is_foreign(c) for c in book.currencies) or \
        any(book.is_foreign(ln.currency) for j in book.journals for ln in j.lines)
    if not foreign:
        return
    seen: dict[str, set[str]] = defaultdict(set)
    for j in book.journals:
        for ln in j.lines:
            seen[ln.account].add(ln.currency or j.currency or book.base)
    for code, account in book.accounts.items():
        if account.control == "bank" and not account.currency:
            shown = seen.get(code, set())
            book.undecided_banks[code] = next(iter(shown)) if len(shown) == 1 else None


def bank_question_key(code: str) -> str:
    return f"bank_currency:{code}"


def bank_questions(book: Book) -> tuple[MappingQuestion, ...]:
    """The currency of each bank account the source leaves open, asked of the person importing it (as
    the books' currency is: any currency Celerp keeps, with the one the lines suggest)."""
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


# A charging tax rate with no tax account, for a source whose only way out is asking on GitHub.
SOURCE_TAX_ACCOUNT = "migration.err_source_tax_account"


def tax_rates(book: Book, refusal: str) -> None:
    """A tax code's rate from a leading percentage in its name, otherwise from the lines that use it.
    *refusal* is the source's message for a charging rate with no tax account to post to."""
    for code in book.tax_codes.values():
        head = code.name.split("%", 1)[0].strip()
        if "%" in code.name and head.replace(".", "", 1).isdigit():
            code.rate = to_decimal(head)
        else:
            pcts = (x.amount * 100 / ln.net for d in book.documents.values()
                    for ln in d.lines for x in ln.taxes if x.code == code.name and ln.net)
            rates = {pct.quantize(Decimal("0.1")) for pct in pcts}
            code.rate = rates.pop() if len(rates) == 1 else ZERO
        if code.rate:
            # A source that names each rate's own account keeps it; others post to the tax account.
            code.account = code.account or book.tax_account
            if code.account is None:
                raise ScanError(t(refusal, tax=code.name))


def roll_up_trial_balances(book: Book, years: list[dict[date, dict[str, Decimal]]]) -> None:
    """Balances from the first record at each date a trial balance states. Each year's
    trial balances state profit and loss for that financial year so far and carry earlier
    years' profit in retained earnings. A year whose closing balances have no evidence
    (book.unevidenced) carries none: every later year's day joins book.unevidenced too, so
    nothing is adjusted on the strength of that year and the verification fails for each day."""
    earlier: dict[str, Decimal] = defaultdict(lambda: ZERO)
    retained = book.control("retained_earnings")
    unevidenced, carried_unevidenced = set(book.unevidenced), False
    for year in sorted(years, key=min):
        for on, balances in sorted(year.items()):
            if carried_unevidenced:
                unevidenced.add(on)
            out = dict(balances)
            for code, carried in earlier.items():
                out[code] = money_total((out.get(code, ZERO), carried))
            profit = money_total(earlier.values())
            for code in retained[:1]:
                out[code] = money_total((out.get(code, ZERO), to_decimal(profit).copy_negate()))
            book.trial_balances[on] = out
        for code, value in year[max(year)].items():
            if book.accounts[code].account_type in PROFIT_AND_LOSS:
                earlier[code] += value
        carried_unevidenced = carried_unevidenced or max(year) in unevidenced
    book.unevidenced = sorted(unevidenced)


def account_label(book: Book, code: str) -> str:
    """An account as a message names it: its code and name, or the code alone when the chart has no such account."""
    return f"{code} {book.accounts[code].name}".strip() if code in book.accounts else code


def stated_balances(book: Book, on: date, running: dict[str, Decimal]) -> dict[str, Decimal | None]:
    """The trial balance at *on* over every account of the book. A source's trial balance
    leaves out an account with no balance, so an account it does not state is zero only where
    the ledger, as *running* holds it at that day, holds none there either. An account the
    ledger carries a balance in that the trial balance does not state is missing evidence,
    never a zero: the read is refused naming the accounts, the day and the source's own way out
    (Book.unstated_balance). Only a source whose report lists just the accounts with a balance
    states it as the report's zero, with the ledger's balance recorded in book.unstated for the
    person to review."""
    stated = book.trial_balances[on]
    unstated = {code: value for code, value in sorted(running.items()) if value and code not in stated}
    if unstated and book.unstated_balance is not None:
        raise ScanError(t(book.unstated_balance, date=show(on), accounts=", ".join(
            account_label(book, code) for code in unstated)))
    if unstated:
        book.unstated[on] = unstated
    complete: dict[str, Decimal | None] = {code: ZERO for code in book.accounts}
    complete.update(stated)
    book.trial_balances[on] = complete
    return complete


def held_trial_balances(book: Book):
    """Each trial balance date in order, with its balances over every account of the book
    (stated_balances) and the ledger's running balances up to that day. A caller may add to the
    running balances (an adjustment it posts), and later days are checked against them."""
    running: dict[str, Decimal] = defaultdict(lambda: ZERO)
    journals = sorted(book.journals, key=lambda j: j.date)
    done = 0
    for on in sorted(book.trial_balances):
        for j in journals[done:]:
            if j.date > on:
                break
            done += 1
            for ln in j.lines:
                running[ln.account] += ln.amount
        yield on, stated_balances(book, on, running), running


def check_trial_balances(book: Book) -> None:
    """Every trial balance the book holds states every account the ledger carries a balance in
    at its day, and states the rest as zero (held_trial_balances)."""
    for _ in held_trial_balances(book):
        pass


def refuse_stale_aged(book: Book, label: str, as_at: date) -> None:
    """An aged report must state the balances as at the last ledger date or later."""
    last = book.journals[-1].date if book.journals else None
    if last and as_at < last:
        raise ScanError(t("migration.err_export_aged_stale", label=label, as_at=show(as_at), last=show(last)))


def check_precision(book: Book, currency_refusal: str, precision_refusal: str) -> None:
    """Every amount the set states fits the minor units of its currency: each is imported as the
    source printed it, never rounded to fit, in a currency Celerp knows. One that does not
    refuses the set by name; *currency_refusal* and *precision_refusal* are the source's messages
    for an unknown currency and for an amount finer than its currency keeps,
    naming the base currency itself when that is the code Celerp does not know."""
    if book.base and book.base not in currencies.KNOWN_CURRENCY_CODES:
        raise ScanError(t(currency_refusal, where=t("migration.base_currency"), currency=book.base))

    def fits(value: Decimal | None, currency: str, where: str) -> None:
        currency = currency or book.base
        if currency not in currencies.KNOWN_CURRENCY_CODES:
            raise ScanError(t(currency_refusal, where=where, currency=currency))
        if value is not None and value != round_money(value, currency):
            raise ScanError(t(precision_refusal, where=where, value=f"{value:,f}", currency=currency,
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
            fits(ln.foreign, ln.currency, where)
    for a in book.accounts.values():
        fits(None, a.currency, a.label)
    for c in book.contacts.values():
        fits(None, c.currency, c.name)
    for on, balances in book.trial_balances.items():
        for code, value in balances.items():
            fits(value, book.base, f"{book.accounts[code].label}, {show(on)}")
    for on, owed in book.aged.values():
        for contact, value in owed.items():
            fits(value, book.base, f"{contact}, {show(on)}")


def opening_journal(book: Book) -> GLJournal | None:
    """The balances the first trial balance states, as a journal on its date: what the books held
    before the first period they keep."""
    opened = min(book.trial_balances, default=None)
    lines = [GLLine(code, value, None, "", currency=book.base) for code, value in book.trial_balances.get(opened, {}).items() if value]
    if not lines:
        return None
    return GLJournal("J:opening", "0", opened, "Beginning balances", "beginning balances", "", "", "", book.base, lines)


def spread_taxes(lines: list[DocLine], taxes: dict[str, Decimal], currency: str) -> None:
    """Each tax code's amount spread over the document's charged lines in proportion to them."""
    weights = [ln.net if ln.net > 0 else ZERO for ln in lines]
    for code, tax in taxes.items():
        if not tax:
            continue
        if not any(weights):
            lines.append(DocLine(None, code, ZERO, ZERO, None, ZERO, [LineTax(code, tax)], ""))
            continue
        for ln, share in zip(lines, allocate_pro_rata(tax, weights, currency)):
            if share:
                ln.taxes.append(LineTax(code, share))
