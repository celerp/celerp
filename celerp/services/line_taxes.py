# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: MIT
"""What a document's lines are charged and what tax their prices hold, for the document's money,
its ledger entry and the tax return alike. The last two are read whether or not Documents runs."""
from __future__ import annotations

from decimal import Decimal

from celerp.localization.taxcodes import LineTaxSnapshot, combined_fraction
from celerp.services.money import Booked, booked_shares, document_line_amount, money_total, round_money, to_decimal
from celerp.tax_regimes import rate_tax, tax_entries


def tax_definition(entry) -> LineTaxSnapshot | None:
    """A stored tax entry as the tax definition its amount is computed from, or None when it is
    not one (not a tax object, or a rate that is not a number)."""
    if not isinstance(entry, dict):
        return None
    try:
        return LineTaxSnapshot.model_validate({**entry, "amount": 0.0})
    except ValueError:
        return None


def computable_tax(entry) -> bool:
    """Whether a stored tax entry is a tax a total can be computed from."""
    return tax_definition(entry) is not None


def line_tax_definition(line: dict) -> tuple[list[dict], Decimal]:
    """What a line's tax is charged from, by the one rule every reader of it follows: its
    ``taxes`` when they hold a tax a total can be computed from (computable_tax), else its
    ``tax_rate``, as an older version and a CSV import store a line's tax. The list editor saves
    the sum of the taxes' rates beside them, so that rate is never charged over them. Returns
    (taxes, 0) or ([], rate); ([], 0) is a line with no tax, and a 0% tax is a tax."""
    entries = [entry for entry in tax_entries(line.get("taxes")) if computable_tax(entry)]
    if entries:
        return entries, to_decimal(0)
    return [], to_decimal(line.get("tax_rate", 0) or 0)


def line_has_tax(line: dict) -> bool:
    """Whether a line has a tax of its own (line_tax_definition), so a header rate is not
    charged on it."""
    entries, rate = line_tax_definition(line)
    return bool(entries or rate)


def line_amount(line: dict, currency: str) -> Decimal:
    """A line's amount (document_line_amount: its own total, else quantity times its price less
    its discount_pct); a line with no price is 0."""
    return document_line_amount(line, currency) or to_decimal(0)


def discounted_line_amounts(lines: list, discount_amount, currency: str) -> list[Decimal]:
    """Each line's amount less its share of the header discount ``discount_amount``: in proportion
    to the lines' amounts and to the currency's smallest unit (booked_shares), so they add up
    to the subtotal less the discount exactly. The one spread of the header discount over the lines (document_money; the
    e-invoice states each VAT group's allowance from it); an entry that is no line is 0."""
    amounts = [line_amount(line, currency) if isinstance(line, dict) else to_decimal(0) for line in lines]
    subtotal, discount = round_money(money_total(amounts), currency), to_decimal(discount_amount)
    if subtotal <= 0 or not discount:
        return amounts
    return booked_shares([Booked(amount, 1) for amount in amounts], subtotal - discount, currency)


def _fraction(entries: list) -> Decimal:
    """What the stored tax *entries* add to a net of 1 (combined_fraction)."""
    return combined_fraction(sorted((tax_definition(entry) for entry in entries), key=lambda tax: tax.order))


def _line_fraction(line) -> Decimal:
    """What a line's own tax adds to a net of 1 (line_tax_definition)."""
    entries, rate = line_tax_definition(line) if isinstance(line, dict) else ([], to_decimal(0))
    return _fraction(entries) + rate / 100


def bare_rate_taxes(doc: dict, currency: str) -> list[Decimal]:
    """The tax each line of a document is charged from a bare rate (line_tax_definition), on its
    amount less its share of the header discount; 0 on a line with other taxes or none."""
    lines = doc.get("line_items") or []
    rates = [line_tax_definition(line)[1] if isinstance(line, dict) else to_decimal(0) for line in lines]
    if not any(rates):
        return rates
    inclusive = bool(doc.get("prices_include_tax"))
    bases = discounted_line_amounts(lines, doc.get("discount_amount") or 0, currency)
    if inclusive:
        bases = amounts_holding_line_tax(lines, bases, tax_entries(doc.get("doc_taxes")))
    return [rate_tax(base, rate, currency, inclusive) if rate else rate for base, rate in zip(bases, rates)]


def amounts_before_line_tax(lines: list, amounts: list[Decimal], doc_taxes: list) -> list[Decimal]:
    """Each line's part of *amounts*, prices holding their taxes, without the line's own tax. What
    the document's *doc_taxes* hold is the same share of every line's net, so it stays in."""
    beside = 1 + _fraction(doc_taxes)
    return [amount * beside / (beside + _line_fraction(line)) for line, amount in zip(lines, amounts, strict=True)]


def amounts_holding_line_tax(lines: list, amounts: list[Decimal], doc_taxes: list) -> list[Decimal]:
    """Each line's part of *amounts*, prices holding their taxes, that is its net and its own tax:
    the document's *doc_taxes* are charged on the net too, beside the line's tax and never on it,
    so the price is the net times one plus both (130 at 20% on the line and 10% on the document
    is 100, 20 and 10)."""
    on_document = _fraction(doc_taxes)
    held = []
    for line, amount in zip(lines, amounts, strict=True):
        own = 1 + _line_fraction(line)
        held.append(amount * own / (own + on_document) if on_document else amount)
    return held
