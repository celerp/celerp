# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: MIT
"""A document's money derived from its lines and header inputs, in one place.

The header discount (flat or a percentage of the subtotal) reduces the taxable
base, and every tax, per line or on the whole document, is computed on that
reduced base. This is the same rule the document editor applies on screen, and
lists (quotations) follow it too (list_money).
"""
from __future__ import annotations

from decimal import Decimal

from fastapi import HTTPException

from celerp.services.doc_balance import MEMO_DRAW_STATUSES
from celerp.services.list_behavior import FINALIZED
from celerp.services.money import Booked, allocate_pro_rata, booked_shares, discount_from_inputs, document_line_amount, figure_text, money_display, money_net, money_total, money_value, round_money, to_decimal, to_stored_float, to_float
from celerp.tax_regimes import (charged, doc_side, doc_tax_lists, doc_tax_rates, line_tax_unset, rate_tax, tax_entries, tax_text,
                                unreadable_tax, withheld_on_document)
from celerp_docs.doc_constants import (DRAFT_REVERT_RETURNED, DRAFT_REVERT_STATUSES, INBOUND_DOC_TYPES,
                                      INBOUND_DRAFT_REVERT_STATUSES)
from celerp.localization.taxcodes import LineTaxSnapshot, combined_fraction
from celerp_docs.taxes import compute_tax_amounts
from celerp.accounting_roles import AccountRole as R, catalog_refusal

# The header fields a document's money comes from besides its lines: the inputs
# document_money reads, the currency, and the rate that values it in the base currency.
# A document made from another (an agreement's bill) carries every one of them.
HEADER_MONEY_FIELDS = ("currency", "conversion_rate", "discount", "discount_type", "shipping", "tax", "tax_rate",
                       "doc_taxes", "shipping_taxes", "prices_include_tax")
# The tax a received e-invoice states for each rate (BT-117), set only by its import (its
# check_recomputed bounds it): a list of {"rate", "base", "tax"}, "base" being what the
# document's charged taxes at that rate apply to (stated_tax_groups).
STATED_TAXES_FIELD = "stated_taxes"
# The money inputs document_money reads that a document made from another never carries:
# the stated tax belongs to the received file it was read from, so a document built from
# this one (an agreement's bill, a conversion) computes its tax from its own lines.
NON_CARRIED_MONEY_INPUTS = frozenset({STATED_TAXES_FIELD})


class UnratedTaxError(ValueError):
    """The document holds a tax amount with no rate to recompute it from."""


def _past_draft(state: dict | None) -> bool:
    """Whether a document *state* is past draft, where its taxes can no longer be changed."""
    return (state or {}).get("status") not in (None, "draft")


def draft_route(state: dict) -> list[str]:
    """The message keys, one sentence per step, of the way a document *state* past draft gets
    back to a draft, where its taxes can be changed, as Revert to Draft and Void allow it.
    Payments and credit notes go first, then received goods by Return Goods and lines out on
    memo or sold by Set as available. A purchase order that received goods never reverts, so
    it is voided and made again; a bill made from an order may only revert into the order,
    which is then voided. A status Revert to Draft never takes leaves only a new document; a
    list reverts only from finalized."""
    doc_type, status = state.get("doc_type", ""), state.get("status")
    if state.get("entity_type") == "list":
        return ["documents.tax_route_revert" if status == FINALIZED else "documents.tax_route_new"]
    inbound = doc_type in INBOUND_DOC_TYPES
    paid = bool(to_decimal(state.get("amount_paid") or 0)) or to_decimal(state.get("credited") or 0) > 0
    received = bool(state.get("received_items"))
    steps = (["documents.tax_route_payments"] if paid else []) + (["documents.tax_route_return"] if received else [])
    if any(isinstance(fi, dict) and fi.get("item_id") is not None for fi in state.get("fulfilled_items") or []):
        steps.append("documents.tax_route_available")
    revertible = (INBOUND_DRAFT_REVERT_STATUSES | (DRAFT_REVERT_RETURNED if received else frozenset())
                  if inbound else DRAFT_REVERT_STATUSES) | ({"paid", "partial"} if paid else frozenset())
    if received and doc_type == "purchase_order":
        last = "documents.tax_route_void"
    elif received and doc_type == "bill" and state.get("source_po_ref"):
        last = "documents.tax_route_void_order"
    elif status in revertible:
        last = "documents.tax_route_revert"
    else:
        last = "documents.tax_route_new"
    return steps + [last]


def _issued_detail(key: str, state: dict, /, **values) -> dict:
    """A past-draft refusal *key* ending with the way back to a draft (draft_route)."""
    return catalog_refusal(key, route=[catalog_refusal(step) for step in draft_route(state)], **values)


def unreadable_tax_refusal(tax: str, state: dict | None = None) -> HTTPException:
    """The 422 refusing a tax it cannot read, named. Only a draft's taxes can be changed, so on a
    document *state* past draft the message names the way back to one (draft_route)."""
    if _past_draft(state):
        return HTTPException(status_code=422, detail=_issued_detail("documents.err_tax_unreadable_issued", state, tax=tax))
    return HTTPException(status_code=422, detail=catalog_refusal("documents.err_tax_unreadable", tax=tax))


def refuse_unset_line_tax(lines, state: dict | None = None, numbers: list[int] | None = None, *,
                          receiving: bool = False) -> None:
    """Refuse (422, naming the line) issuing *lines*, or *receiving* goods on them, while one's tax
    is still for the user to set (line_tax_unset): it would be charged none, and a receipt takes a
    draft past the point where the tax can be chosen. Each line is numbered by its position, or by
    *numbers* (counted from 0) when they are a selection of the document's lines. On a document
    *state* past draft the message names the way back to one, as unreadable_tax_refusal does."""
    for i, line in enumerate(lines or []):
        if isinstance(line, dict) and line_tax_unset(line):
            number = (numbers[i] if numbers else i) + 1
            if _past_draft(state):
                detail = _issued_detail("documents.err_line_tax_unset_issued", state, line=number)
            else:
                detail = catalog_refusal("documents.err_line_tax_unset_receive" if receiving else "documents.err_line_tax_unset",
                                         line=number)
            raise HTTPException(status_code=422, detail=detail)


def _definition(entry) -> LineTaxSnapshot | None:
    """A stored tax entry as the tax definition its amount is computed from, or None when it is
    not one (not a tax object, or a rate that is not a number)."""
    if not isinstance(entry, dict):
        return None
    try:
        return LineTaxSnapshot.model_validate({**entry, "amount": 0.0})
    except ValueError:
        return None


# The snapshot fields a line tax copies from its code and version (line_tax); a write never sets them.
# ``base`` and ``amount`` are not among them: the server computes both from the line (compute_taxes),
# so a sent one, as a document's taxes read back carry it, is no claim and is dropped.
_FROM_CODE_FIELDS = ("code", "rate", "base_fraction", "category", "component", "report_tags", "version_from",
                     "withholding_point", "cash_basis", "account")
# Of those, the ones only a code decides: where the tax posts, whether it is withheld or self-assessed,
# and how it is reported. A tax with no code_id is its name and rate, and carries none of them.
CODE_ONLY_FIELDS = ("category", "component", "report_tags", "version_from", "withholding_point", "cash_basis",
                    "account")


def code_claims(tax: dict) -> dict:
    """The fields only a code decides (CODE_ONLY_FIELDS) a tax sets: a field left empty (no report
    tags, no cash basis) sets nothing."""
    return {field: tax[field] for field in CODE_ONLY_FIELDS if tax.get(field)}


def _side_codes(settings: dict, doc_type: str | None) -> dict[str, dict]:
    """The company tax codes a document of this type can carry (taxes_for), by id."""
    from celerp.tax_regimes import side_taxes, taxes_for
    return {code.get("id"): code for code in taxes_for(side_taxes(settings, doc_type), doc_type)}


def _code_tax(codes: dict[str, dict], code_id: str, day, side: str) -> dict:
    """line_tax of the code *code_id* names among *codes* on *day*. Refused (422): a code the
    document's tax list does not hold, and a code with no rate in force on the day."""
    from celerp.localization.taxcodes import NoRateInForce
    from celerp.tax_regimes import TAX_LIST_PAGES, line_tax
    code = codes.get(code_id)
    if code is None:
        raise unreadable_tax_refusal(str(code_id))
    try:
        return line_tax(code, day, side)
    except NoRateInForce as gap:
        raise HTTPException(status_code=422, detail=catalog_refusal(
            "documents.err_no_rate_in_force", name=gap.code.name, day=day.isoformat(),
            url=TAX_LIST_PAGES[side])) from None


def build_line_taxes(doc: dict, lines: list, stored_lines: list, settings: dict) -> None:
    """Build in place each tax on a draft's *lines* that names a ``code_id`` into the snapshot
    posting reads (LineTaxSnapshot), so a write never sets what a tax code decides. *doc* is the
    document as written (its type, issue date and prices_include_tax), *stored_lines* its lines
    before this write.

    A tax sent as its ``code_id`` alone is line_tax of that code on the document's day (tax_day)
    for the document's side. A tax sending any snapshot field keeps what the same line already
    stored for that code and version, so a code renamed or retagged since changes nothing on
    it; with nothing stored, it is built from the code. Only ``order``, ``is_compound`` and
    ``label`` are the writer's; the amount and base are computed from the line (document_money); a
    sent base is dropped and a sent amount only has its sign checked. A tax with no ``code_id`` is kept as sent. Refused (422): a code_id the
    document's tax list does not hold, a code with no rate in force on the day, a sent
    snapshot field, ``inclusive`` or amount sign that differs from what the code gives on the line, and a tax
    with no ``code_id`` setting a field only a code decides (CODE_ONLY_FIELDS) other than as the
    same line already stored it for that name. A field left empty (no report tags, no cash basis)
    sets nothing, so a company tax without a code id, as a page sends it (line_tax), is kept."""
    from celerp.tax_regimes import tax_day

    doc_type = doc.get("doc_type")
    side = doc_side(doc_type)
    day = tax_day(doc, settings.get("timezone"))
    codes = _side_codes(settings, doc_type)
    stored = {line["line_id"]: line for line in stored_lines or [] if isinstance(line, dict) and line.get("line_id")}

    def _uncoded_as_stored(entry: dict, line: dict) -> bool:
        claimed = code_claims(entry)
        return not claimed or any(
            not tax.get("code_id") and tax.get("code") == entry.get("code")
            and all(tax.get(field) == value for field, value in claimed.items())
            for tax in tax_entries((stored.get(line.get("line_id")) or {}).get("taxes")))

    def _reference(line: dict, entry: dict, sent: dict) -> dict:
        if sent.keys() - {"code_id"}:
            kept = next((tax for tax in tax_entries((stored.get(line.get("line_id")) or {}).get("taxes"))
                         if tax.get("code_id") == entry["code_id"]
                         and str(tax.get("version_from")) == str(sent.get("version_from", tax.get("version_from")))), None)
            if kept is not None:
                return LineTaxSnapshot.model_validate(kept).model_dump(mode="json")
        return _code_tax(codes, entry["code_id"], day, side)

    for line in lines:
        if not isinstance(line, dict) or not isinstance(line.get("taxes"), list):
            continue
        built = []
        for entry in line["taxes"]:
            if not (isinstance(entry, dict) and entry.get("code_id")):
                if isinstance(entry, dict) and not _uncoded_as_stored(entry, line):
                    raise HTTPException(status_code=422, detail=catalog_refusal(
                        "documents.err_tax_needs_code", name=tax_text(entry)))
                built.append(entry)
                continue
            sent = {key: value for key, value in entry.items() if value is not None}
            ref = _reference(line, entry, sent)
            try:
                merged = LineTaxSnapshot.model_validate({**ref, **sent}).model_dump(mode="json")
            except ValueError:
                raise unreadable_tax_refusal(tax_text(entry)) from None
            # The code gives a line below 0 (an allowance as its own line) a tax below 0 at a rate above it.
            # Only the line's sign is read, so no currency precision is needed (the default places).
            sign = to_decimal(merged["amount"]) * to_decimal(ref["rate"]) * _line_amount(line, None)
            if (any(field in sent and merged[field] != ref[field] for field in _FROM_CODE_FIELDS)
                    or ("inclusive" in sent and merged["inclusive"] != bool(doc.get("prices_include_tax")))
                    or sign < 0):
                raise HTTPException(status_code=422, detail=catalog_refusal(
                    "documents.err_tax_from_code", name=ref["code"]))
            built.append({**ref, "amount": 0.0, **{key: merged[key] for key in ("order", "is_compound", "label")
                                                   if key in sent}})
        line["taxes"] = built


# The documents a payment can have tax withheld from: the payer keeps it back and pays it to the
# tax authority, so it settles the document as cash would.
WITHHOLDING_PAYMENT_DOC_TYPES = ("invoice", "bill")


def payment_withheld(doc_state: dict, entries: list[dict], day, settings: dict) -> list[dict]:
    """The tax a payer withheld from a payment of the document *doc_state* on *day*, as the
    payment keeps it: for each entry its code, amount, rate in force that day, base (the amount
    the rate gives it), report tags and certificate file, at the document's currency precision.
    Refused (422): a document that is not an invoice or bill, a code the document's tax list
    does not hold or with no rate that day, a code that is not withholding or is withheld on the
    document already, an amount not above zero, a certificate that is not one of the
    document's files, and any amount under a code at 0% that day (it withholds nothing). Whether
    cash and withheld together fit what is owed is the caller's."""
    doc_type = doc_state.get("doc_type")
    if doc_type not in WITHHOLDING_PAYMENT_DOC_TYPES:
        raise HTTPException(status_code=422, detail=catalog_refusal("documents.err_withheld_doc_type"))
    currency = str(doc_state.get("currency") or "USD").upper()
    side = doc_side(doc_type)
    codes = _side_codes(settings, doc_type)
    files = {f.get("id") for f in doc_state.get("files") or [] if isinstance(f, dict)}
    withheld = []
    for entry in entries:
        tax = _code_tax(codes, entry["code_id"], day, side)
        if tax["category"] != "withholding":
            raise HTTPException(status_code=422, detail=catalog_refusal(
                "documents.err_withheld_not_withholding", name=tax["code"]))
        if withheld_on_document(tax):
            raise HTTPException(status_code=422, detail=catalog_refusal(
                "documents.err_withheld_on_document", name=tax["code"]))
        amount = round_money(entry["amount"], currency)
        if amount <= 0:
            raise HTTPException(status_code=422, detail=catalog_refusal(
                "documents.err_withheld_amount_positive", name=tax["code"]))
        if not tax["rate"]:
            raise HTTPException(status_code=422, detail=catalog_refusal(
                "documents.err_withheld_zero_rate", name=tax["code"]))
        certificate = entry.get("certificate_file_id")
        if certificate is not None and certificate not in files:
            raise HTTPException(status_code=422, detail=catalog_refusal("documents.err_withheld_certificate"))
        withheld.append({
            "code_id": tax["code_id"], "amount": to_stored_float(amount), "rate": tax["rate"],
            "base": to_stored_float(round_money(amount * 100 / to_decimal(tax["rate"]), currency)),
            "report_tags": tax["report_tags"], "certificate_file_id": certificate})
    return withheld


def main_supply_taxes(lines: list, currency: str | None) -> list[dict]:
    """The taxes shipping takes by default: each tax code of the main supply, the line with the
    largest amount (the first on a tie), as a ``code_id`` to build (build_line_taxes)."""
    priced = [line for line in lines if isinstance(line, dict)]
    if not priced:
        return []
    main = max(priced, key=lambda line: _line_amount(line, currency))
    return [{"code_id": tax["code_id"]} for tax in tax_entries(main.get("taxes")) if tax.get("code_id")]


def _build_charge_taxes(doc: dict, key: str, taxes, stored: dict | None, settings: dict) -> None:
    """Build in place the document charge *key*'s *taxes* by the rule a line's taxes follow
    (build_line_taxes), against what the document held under *key* before this write (*stored*)."""
    if not isinstance(taxes, list):
        return
    charge = {"line_id": key, "taxes": list(taxes)}
    build_line_taxes(doc, [charge], [{"line_id": key, "taxes": (stored or {}).get(key)}], settings)
    doc[key] = charge["taxes"]


def build_shipping_taxes(doc: dict, stored: dict | None, settings: dict) -> None:
    """Build in place a draft's ``shipping_taxes`` (_build_charge_taxes). Left out on a document
    with shipping, they are the main supply's (main_supply_taxes); an empty list leaves the
    shipping untaxed."""
    taxes = doc.get("shipping_taxes")
    if taxes is None and to_decimal(doc.get("shipping") or 0) > 0:
        taxes = main_supply_taxes(doc.get("line_items") or [], doc.get("currency"))
    _build_charge_taxes(doc, "shipping_taxes", taxes, stored, settings)


def build_doc_taxes(doc: dict, stored: dict | None, settings: dict) -> None:
    """Build in place a draft's own ``doc_taxes`` (_build_charge_taxes)."""
    _build_charge_taxes(doc, "doc_taxes", doc.get("doc_taxes"), stored, settings)


def computable_tax(entry) -> bool:
    """Whether a stored tax entry is a tax a total can be computed from."""
    return _definition(entry) is not None


def _recompute_tax_applications(entries: list, base, currency: str, inclusive: bool = False):
    """Recompute stored tax definitions against a new base, never stale amounts; with
    *inclusive*, *base* already holds them (compute_tax_amounts). The entries were checked first
    (refuse_malformed_taxes). Returns the snapshots and what they charge (a self-assessed tax
    keeps its amount on the snapshot and charges nothing) and what they withhold on the document
    (withheld_on_document)."""
    resolved = compute_tax_amounts([_definition(value) for value in entries],
                                   to_stored_float(round_money(base, currency)), currency, inclusive=inclusive)

    def total(keep) -> Decimal:
        return money_total(item.amount for item in resolved if keep(item))
    return [item.model_dump() for item in resolved], total(charged), total(withheld_on_document)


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


def line_tax_rate(line: dict) -> Decimal:
    """The rate a line is taxed at, as its tax choice shows it: the sum of its taxes' rates
    (line_tax_definition), else its ``tax_rate``."""
    entries, rate = line_tax_definition(line)
    return sum((to_decimal(entry.get("rate") or 0) for entry in entries), rate)


def uncomputable_tax(values: dict) -> str | None:
    """The first entry of ``doc_taxes`` or a line's ``taxes`` in *values* that is not a tax a
    total can be computed from (computable_tax), as tax_text, or the whole value when it is not
    a list; None when every one is."""
    lines = values.get("line_items")
    held = [values.get("doc_taxes"), values.get("shipping_taxes")]
    if isinstance(lines, list):
        held += [line.get("taxes") for line in lines if isinstance(line, dict)]
    for value in held:
        named = unreadable_tax(value)
        if named is not None:
            return named
        named = next((tax_text(entry) for entry in value or [] if not computable_tax(entry)), None)
        if named is not None:
            return named
    return None


def refuse_malformed_taxes(values: dict, state: dict | None = None) -> None:
    """Refuse (422, naming the entry; unreadable_tax_refusal on the document *state*)
    ``doc_taxes`` or a line's ``taxes`` in *values* holding anything but a list of taxes a total
    can be computed from (uncomputable_tax). Every write of a document's or a list's taxes checks
    it, and so does every recalculation of a document's money (document_money), so a value an
    older version stored is never dropped from a total or charged at another rate in silence."""
    named = uncomputable_tax(values)
    if named is not None:
        raise unreadable_tax_refusal(named, state)


def refuse_negative_rates(state: dict) -> None:
    """Refuse (422, naming it) a document written with a tax below zero: a rate of a line,
    document or shipping tax, a line or header ``tax_rate``, or a ``tax`` amount no rate gives.
    A negative tax cannot say who pays it or when; tax withheld is a withholding code, kept
    positive. Checked before a document's money is worked out from its rates (a tax-inclusive
    line at -100% has no price), and again with the money (refuse_negative_taxes)."""
    rated = [tax for taxes in doc_tax_lists(state) for tax in tax_entries(taxes)]
    named = next((tax.get("code") or tax.get("label") or f"{float(tax['rate']):g}%" for tax in rated
                  if isinstance(tax.get("rate"), (int, float)) and tax["rate"] < 0), None)
    for rate in doc_tax_rates(state):
        if named is None and to_decimal(rate or 0) < 0:
            named = f"{float(rate):g}%"
    if named is None and not _has_rate(state) and to_decimal(state.get("tax") or 0) < 0:
        named = f"{to_float(state['tax']):g}"
    if named is not None:
        raise HTTPException(status_code=422, detail=catalog_refusal("documents.err_tax_negative", tax=named))


def refuse_negative_taxes(state: dict) -> None:
    """Refuse (422, naming it) a document whose money is worked out with a tax below zero
    (refuse_negative_rates), or whose taxes on a posting role add up below zero
    (negative_tax_role), which a positive rate on a line that takes money off gives, or that books a
    tax role (auto_je.tax_roles) on a total below its tax, whose lines take off more than they charge,
    or whose tax withheld is more than its total, which leaves an amount due below zero
    (doc_balance.amount_due): no entry can post it. Every write of a document's money checks it once
    the money is worked out, and Finalize checks the document as stored, so a document accepted can post."""
    from celerp.services.auto_je import role_amount, tax_roles
    from celerp.services.doc_balance import amount_due

    refuse_negative_rates(state)
    if (named := negative_tax_role(state)) is not None:
        raise HTTPException(status_code=422, detail=catalog_refusal("documents.err_tax_role_negative", tax=named))
    currency = state.get("currency")
    tax, total = (round_money(to_decimal(state.get(f) or 0), currency) for f in ("tax", "total"))
    if total < tax and tax_roles(state):
        raise HTTPException(status_code=422, detail=catalog_refusal(
            "documents.err_total_below_tax", total=money_display(total, currency), tax=money_display(tax, currency)))
    if (withheld := role_amount(state, "withheld")) and amount_due(state) < 0:
        raise HTTPException(status_code=422, detail=catalog_refusal(
            "documents.err_amount_due_negative", withheld=money_display(withheld, currency),
            total=money_display(state.get("total") or 0, currency)))


def negative_tax_role(state: dict) -> str | None:
    """The first tax role the entry of the document *state* books (auto_je.tax_roles: each charged
    part, the self-assessed tax of a supplier document, the tax withheld on it) whose net over every
    line is below zero, by the names of its codes (else the figure), or None. No entry can post a
    role below zero on its side."""
    from celerp.services.auto_je import role_codes, tax_roles

    for role in tax_roles(state):
        if role.amount < 0:
            return ", ".join(role_codes(state, role)) or money_display(role.amount, state.get("currency"))
    return None


def build_written_taxes(doc: dict, settings: dict) -> None:
    """Check and build in place the taxes of a new document as written: no rate below zero
    (refuse_negative_rates), then every line, shipping and document tax by the one rule
    (build_line_taxes). Creating a document and importing one both pass through here, then
    check the money they store (refuse_negative_taxes), so an import stores no tax that creating
    the document refuses."""
    refuse_negative_rates(doc)
    build_line_taxes(doc, doc.get("line_items") or [], [], settings)
    build_shipping_taxes(doc, None, settings)
    build_doc_taxes(doc, None, settings)


def _line_amount(line: dict, currency: str) -> Decimal:
    """A line's amount (document_line_amount: its own total, else quantity times its price less
    its discount_pct); a line with no price is 0."""
    return document_line_amount(line, currency) or to_decimal(0)


def discounted_line_amounts(lines: list, discount_amount, currency: str) -> list[Decimal]:
    """Each line's amount less its share of the header discount ``discount_amount``: in proportion
    to the lines' amounts and to the currency's smallest unit (booked_shares), so they add up
    to the subtotal less the discount exactly. The one spread of the header discount over the lines (document_money; the
    e-invoice states each VAT group's allowance from it); an entry that is no line is 0."""
    amounts = [_line_amount(line, currency) if isinstance(line, dict) else to_decimal(0) for line in lines]
    subtotal, discount = round_money(money_total(amounts), currency), to_decimal(discount_amount)
    if subtotal <= 0 or not discount:
        return amounts
    return booked_shares([Booked(amount, 1) for amount in amounts], subtotal - discount, currency)


def _fraction(entries: list) -> Decimal:
    """What the stored tax *entries* add to a net of 1 (combined_fraction)."""
    return combined_fraction(sorted((_definition(entry) for entry in entries), key=lambda tax: tax.order))


def _line_fraction(line) -> Decimal:
    """What a line's own tax adds to a net of 1 (line_tax_definition)."""
    entries, rate = line_tax_definition(line) if isinstance(line, dict) else ([], to_decimal(0))
    return _fraction(entries) + rate / 100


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


def _has_rate(state: dict) -> bool:
    """Whether a document's tax comes from a rate: a line's ``taxes`` or ``tax_rate``, a
    document tax, a shipping tax or a header ``tax_rate``."""
    if (tax_entries(state.get("doc_taxes")) or tax_entries(state.get("shipping_taxes"))
            or to_decimal(state.get("tax_rate", 0) or 0)):
        return True
    return any(isinstance(line, dict) and line_has_tax(line) for line in state.get("line_items") or [])


def fixed_discount(state: dict) -> Decimal:
    """A document's header discount when it is a fixed amount; 0 for a percentage."""
    if state.get("discount_type") == "percentage":
        return to_decimal(0)
    return max(to_decimal(0), to_decimal(state.get("discount", 0) or 0))


def unrated_tax(state: dict) -> Decimal:
    """A document's tax amount when nothing gives it a rate (_has_rate); otherwise 0."""
    return to_decimal(0) if _has_rate(state) else to_decimal(state.get("tax", 0) or 0)


def memo_draws(state: dict) -> list[dict]:
    """The takes that still count on a memo *state*, each with its lines not yet back on the memo.

    A take is what one draw put on an invoice (``invoiced_on``, written only by the memo's
    ``doc.lines_invoiced`` and ``doc.lines_returned`` events). It counts until a release names
    its draw, whatever happened to the invoice since; a released take's lines count for nothing.
    A memo converted before draws existed holds no takes: its invoice ``converted_to`` holds
    every fixed amount of the memo, as one take with no lines, until that invoice's void
    reopens the memo.
    """
    if state.get("status") == "converted" and state.get("converted_to"):
        return [{"draw_id": None, "invoice_id": state["converted_to"], "doc_number": None, "lines": [],
                 "shipping": to_float(state.get("shipping") or 0), "discount": to_stored_float(fixed_discount(state)),
                 "tax": to_stored_float(unrated_tax(state)), "released": False, "legacy": True}]
    return [{**take, "lines": [ln for ln in take["lines"] if not ln.get("returned")]}
            for take in state.get("invoiced_on") or [] if not take.get("released")]


def drawn_line_money(memo_line: dict, n, take_lines: list[dict], currency: str) -> Decimal:
    """The amount *n* units of a memo line bill when drawn onto an invoice.

    *take_lines* are the unreturned take lines of this memo line (memo_draws). The draw that
    brings them to the line's whole quantity, all taken at the line's present amount, takes the
    remainder, so the drawn amounts sum to the memo line's amount exactly; every other draw is
    its share of that amount, rounded once. Units set as available never change the quantity,
    so later draws stay proportional.
    """
    amount = _line_amount(memo_line, currency)
    quantity = to_decimal(memo_line.get("quantity", 0) or 0)
    n = to_decimal(n)
    taken = sum((to_decimal(ln["quantity"]) for ln in take_lines), to_decimal(0))
    if taken + n == quantity and all(to_decimal(ln["memo_line_amount"]) == amount for ln in take_lines):
        return amount - money_total(ln["memo_amount"] for ln in take_lines)
    if not quantity:
        return to_decimal(0)
    return round_money(amount * n / quantity, currency)


def memo_fixed_amounts(state: dict, out_by_line: dict[str, float]) -> dict:
    """What is left on a memo *state* of its fixed amounts, and each take that holds some.

    Shipping and a tax amount with no rate go whole with the first take and come back when it
    is released; a fixed discount is taken in parts. ``still_on_memo`` is what the units still
    out (*out_by_line*, by memo line id) would bill by drawn_line_money, plus the fixed amounts
    left, on a memo a draw can come from; None on any other.
    """
    currency = state.get("currency")
    takes = memo_draws(state)
    shipping = to_decimal(0) if any(t["shipping"] for t in takes) else to_decimal(state.get("shipping") or 0)
    discount = max(to_decimal(0), fixed_discount(state) - money_total(t["discount"] for t in takes))
    tax = to_decimal(0) if any(t["tax"] for t in takes) else unrated_tax(state)
    still = None
    if state.get("status") in MEMO_DRAW_STATUSES:
        goods = money_total(drawn_line_money(line, out_by_line.get(line.get("line_id"), 0),
                                [ln for t in takes for ln in t["lines"]
                                 if ln["memo_line_id"] == line.get("line_id")], currency)
               for line in state.get("line_items") or [] if isinstance(line, dict))
        still = to_stored_float(round_money(goods + shipping + tax - discount, currency),
                                what="documents.memo_still_on_memo")
    return {"shipping": to_stored_float(round_money(shipping, currency)),
            "discount": to_stored_float(round_money(discount, currency)),
            "tax": to_stored_float(round_money(tax, currency)),
            "takes": [{"invoice_id": t["invoice_id"], "doc_number": t["doc_number"], "shipping": t["shipping"],
                       "discount": t["discount"], "tax": t["tax"]} for t in takes],
            "still_on_memo": still}


def released_header_money(state: dict, released: list[dict]) -> dict:
    """The header fields of an invoice *state* lowered by the memo takes *released* in one return:
    shipping and a tax amount with no rate each lose ``min(take, current)``, and a fixed discount
    likewise while the invoice's discount is still a fixed amount (a percentage the user set is
    left as it is). Only fields that change are returned; nothing goes below 0."""
    currency = state.get("currency")
    pct = state.get("discount_type") == "percentage"
    current = {"shipping": to_decimal(state.get("shipping") or 0), "discount": fixed_discount(state),
               "tax": unrated_tax(state)}
    fields = {}
    for key, now in current.items():
        if key == "discount" and pct:
            continue
        taken = money_total(t.get(key) or 0 for t in released)
        if taken and now:
            fields[key] = to_stored_float(round_money(now - min(taken, now), currency))
    return fields


def document_terms(state: dict, *, own_unrated_tax) -> dict:
    """The terms that apply to every line of a document *state*, which a draw's target must share
    with the memo: a percentage header discount, the document taxes, the header rate, and
    *own_unrated_tax*, a tax amount with no rate that is the document's own (0 on a memo; on a
    draft, what none of this memo's takes put there). A fixed discount is not a term, nor is a
    percentage of 0, which discounts nothing."""
    pct = state.get("discount_type") == "percentage" and to_decimal(state.get("discount", 0) or 0)
    taxes = tuple((d.code, to_decimal(d.rate), d.order, d.is_compound)
                  for d in (_definition(e) for e in tax_entries(state.get("doc_taxes"))) if d is not None)
    return {"discount_pct": to_decimal(state.get("discount", 0) or 0) if pct else None,
            "doc_taxes": taxes,
            "tax_rate": to_decimal(state.get("tax_rate", 0) or 0),
            "unrated_tax": max(to_decimal(0), to_decimal(own_unrated_tax or 0))}


def memo_tax_rate_money(memo: dict, rate) -> dict:
    """A memo's money with its tax worked out at *rate* (document_money), the rule every invoice
    drawn from it is then taxed by; the rate correction's preview and write both read it."""
    lines = [dict(line) for line in memo.get("line_items") or [] if isinstance(line, dict)]
    return document_money({**memo, "tax_rate": rate}, lines, memo.get("currency"), keep_unrated_tax=False)


def document_money(state: dict, lines: list[dict], currency: str, *, keep_unrated_tax: bool,
                   stored: dict | None = None) -> dict:
    """Subtotal, discount, taxes and total of a document with these lines.

    Line ``taxes`` are recomputed from their rates, as are a line ``tax_rate``,
    ``doc_taxes``, ``shipping_taxes`` (on the shipping) and a header ``tax_rate``. A document with none of those but a
    ``tax`` amount has nothing to recompute it from: with *keep_unrated_tax* that
    amount stands as it is, otherwise UnratedTaxError is raised so the caller can
    refuse rather than change the amount. When *stored* (the document before this
    change) had a rate, its ``tax`` was computed from it, so an edit that removes the
    last rate leaves no tax rather than that amount. A tax entry it cannot read is
    refused (refuse_malformed_taxes, by the status of *stored* when given), never left out of
    the total.
    """
    refuse_malformed_taxes({"doc_taxes": state.get("doc_taxes"), "shipping_taxes": state.get("shipping_taxes"),
                            "line_items": lines},
                           stored if stored is not None else state)
    return _derived_money(state, lines, currency, keep_unrated_tax=keep_unrated_tax, stored=stored)


def list_money(state: dict, lines: list[dict], currency: str) -> dict:
    """A list's subtotal, discount_amount, tax_amount and total by the document rule
    (document_money): its header ``tax`` is the rate a document holds as ``tax_rate``, and a list
    has no document taxes or shipping. A tax an older version stored that cannot be computed is
    not charged (line_tax_definition), so recomputing a list never fails on it; every list write
    refuses one (refuse_malformed_taxes)."""
    if discount_from_inputs(state, 0, currency) is None:
        raise ValueError("Discount must be a number")
    inputs = {"discount": state.get("discount"), "discount_type": state.get("discount_type"),
              "tax_rate": state.get("tax")}
    money = _derived_money(inputs, lines, currency, keep_unrated_tax=True, stored=None)
    return {"subtotal": money["subtotal"], "discount_amount": money["discount_amount"],
            "tax_amount": money["tax"], "total": money["total"]}


LIST_TOTAL_FIELDS = ("subtotal", "discount_amount", "tax_amount", "total")
# What a document's money is worked out from, and the figures worked out (document_money).
DOC_MONEY_INPUTS = frozenset({"line_items", "discount", "discount_type", "shipping", "doc_taxes", "shipping_taxes",
                              "tax_rate", "currency", "prices_include_tax"})
DOC_TOTAL_FIELDS = ("subtotal", "discount_amount", "tax", "total")


def refuse_finer_document_money(values: dict, currency: str, discount_type: str | None) -> None:
    """Refuse by name (money_value) a typed document amount in ``values`` that is finer than
    ``currency``'s minor unit or larger than the books hold: shipping, a flat discount and the
    figures of DOC_TOTAL_FIELDS, never rounded into another figure. A percentage discount is a
    rate, not money."""
    for field in ("shipping", "discount", *DOC_TOTAL_FIELDS):
        if values.get(field) in (None, "") or (field == "discount" and discount_type == "percentage"):
            continue
        money_value(values[field], currency, zero_ok=True)
# What a conversion (a quotation to an invoice or memo, a consignment bought) keeps of its source beyond
# a copy's parties and lines (record_copy.conversion_of): every key document_money reads of it (the money
# inputs and a tax amount with no rate, which stands when there is no rate to recompute it from). The term
# it is paid on travels with every copy (record_copy.RECORD_KEYS).
CONVERSION_KEYS = (DOC_MONEY_INPUTS - {"line_items"}) | {"tax"}


def stored_list_totals(state: dict) -> dict:
    """The totals a list holds, by LIST_TOTAL_FIELDS, as numbers; an absent one is zero."""
    return {k: to_float(state.get(k) or 0) for k in LIST_TOTAL_FIELDS}


def list_totals(state: dict) -> dict:
    """The totals the document rule (list_money) gives a list as it stands, its lines untouched."""
    lines = [dict(i) for i in state.get("line_items") or [] if isinstance(i, dict)]
    return list_money(state, lines, state.get("currency"))


def list_totals_differ(state: dict) -> tuple[str, str] | None:
    """The total a list holds and the one the document rule gives it, as money text, when they
    differ: a list an earlier version totalled by its own rule. None when they agree or the list
    cannot be totalled."""
    currency = state.get("currency")
    try:
        derived = list_totals(state)
    except (ArithmeticError, TypeError, ValueError):
        return None
    held = {k: round_money(to_decimal(state.get(k) or 0), currency) for k in LIST_TOTAL_FIELDS}
    if all(held[k] == round_money(derived[k], currency) for k in LIST_TOTAL_FIELDS):
        return None
    return str(held["total"]), str(round_money(derived["total"], currency))


def _charged_at(lines: list, shipping_taxes) -> dict[Decimal, list[tuple[dict, bool]]]:
    """The charged tax entries of *lines* and of the shipping at each rate above 0, each with
    whether it is the shipping's."""
    entries = [(tax, False) for line in lines if isinstance(line, dict) for tax in tax_entries(line.get("taxes"))]
    out: dict[Decimal, list[tuple[dict, bool]]] = {}
    for tax, on_shipping in entries + [(tax, True) for tax in tax_entries(shipping_taxes)]:
        rate = to_decimal(tax.get("rate") or 0)
        if rate and charged(tax):
            out.setdefault(rate, []).append((tax, on_shipping))
    return out


def _entries_base(entries: list[tuple[dict, bool]]) -> Decimal:
    return money_total(to_decimal(tax.get("base") or 0) for tax, _ in entries)


def stated_tax_groups(document: dict, stated: dict[Decimal, Decimal]) -> list[dict]:
    """The STATED_TAXES_FIELD of a document whose money was just computed: the tax *stated* for
    each rate the document charges, with the base its taxes at that rate apply to."""
    groups = _charged_at(document.get("line_items") or [], document.get("shipping_taxes"))
    return [{"rate": float(rate), "base": to_stored_float(_entries_base(entries)), "tax": to_stored_float(stated[rate])}
            for rate, entries in sorted(groups.items()) if rate in stated]


def _stated_difference(state: dict, lines: list, shipping_taxes, currency: str) -> tuple[Decimal, Decimal]:
    """Give each rate the tax its document states (STATED_TAXES_FIELD) while the base its taxes
    apply to is still the stated one. A group's tax is rounded once over the group, so it may
    differ from its entries' amounts, each rounded on its own; the difference is shared over the
    entries (allocate_pro_rata) so that every entry's tax keeps its base's sign: by base over the
    entries whose base has the difference's sign, else taken off the entries by their amounts,
    never past zero. A difference the entries cannot carry either way (a stated tax of the sign
    no entry has, or on bases of zero) is refused by name, at every door the document's money is
    computed at. An edit that changes the base drops the stated tax, so the tax recomputes from
    the rate. Returns what it adds to the line tax and the shipping's."""
    groups = _charged_at(lines, shipping_taxes)
    added = {False: to_decimal(0), True: to_decimal(0)}
    for group in state.get(STATED_TAXES_FIELD) or []:
        entries = groups.get(to_decimal(group["rate"]))
        if not entries or round_money(_entries_base(entries), currency) != round_money(group["base"], currency):
            continue
        stated = round_money(group["tax"], currency)
        amounts = [to_decimal(tax.get("amount") or 0) for tax, _ in entries]
        difference = money_net(stated, money_total(amounts))
        if not difference:
            continue
        signed = [to_decimal(tax.get("base") or 0) * to_decimal(1).copy_sign(difference) for tax, _ in entries]
        if any(base > 0 for base in signed):
            weights = [max(base, to_decimal(0)) for base in signed]
        elif abs(difference) <= money_total(abs(amount) for amount in amounts):
            weights = [abs(amount) for amount in amounts]
        else:
            raise HTTPException(status_code=422, detail=catalog_refusal(
                "documents.err_stated_tax_uncarried", rate=figure_text(to_decimal(group["rate"]).normalize()),
                tax=money_display(stated, currency)))
        for (tax, on_shipping), share in zip(entries, allocate_pro_rata(difference, weights, currency), strict=True):
            tax["amount"] = to_stored_float(to_decimal(tax.get("amount") or 0) + share)
            added[on_shipping] = money_total((added[on_shipping], share))
    return added[False], added[True]


def _derived_money(state: dict, lines: list[dict], currency: str, *, keep_unrated_tax: bool,
                   stored: dict | None) -> dict:
    """document_money's figures. With ``prices_include_tax`` the line prices hold the taxes
    computed on the lines (line taxes, a line or header rate, document taxes): each is
    back-calculated from its gross on its own (compute_tax_amounts), the subtotal is net of
    them and the total is the prices less the discount. Shipping is a charge, not a price: its
    taxes are added to it either way. ``withheld`` is what the taxes withheld on the document
    keep back from what is owed (withheld_on_document): it is in no tax or total, and what is
    owed is the total less it (amount_due)."""
    inclusive = bool(state.get("prices_include_tax"))
    subtotal = round_money(
        money_total(_line_amount(line, currency) for line in lines if isinstance(line, dict)),
        currency,
    )
    discount = max(to_decimal(0), to_decimal(state.get("discount", 0) or 0))
    if state.get("discount_type") == "percentage":
        discount_amount = subtotal * discount / 100
    else:
        discount_amount = discount
    discount_amount = round_money(min(max(discount_amount, to_decimal(0)), subtotal), currency)
    taxable = subtotal - discount_amount

    line_tax_total = to_decimal(0)
    withheld = to_decimal(0)
    has_line_tax = False
    doc_taxes = tax_entries(state.get("doc_taxes"))
    bases = discounted_line_amounts(lines, discount_amount, currency)
    if inclusive:
        bases = amounts_holding_line_tax(lines, bases, doc_taxes)
    for line, base in zip(lines, bases, strict=True):
        if not isinstance(line, dict):
            continue
        line_taxes, rate = line_tax_definition(line)
        if line_taxes:
            resolved, amount, kept = _recompute_tax_applications(line_taxes, base, currency, inclusive)
            line["taxes"] = resolved
            line_tax_total = money_total((line_tax_total, amount))
            withheld = money_total((withheld, kept))
            has_line_tax = True
        elif rate:
            line_tax_total += rate_tax(base, rate, currency, inclusive)
            has_line_tax = True

    result: dict = {"discount_amount": to_stored_float(discount_amount, what="label.discount")}
    # Shipping is taxed on its own amount by its own taxes (shipping_taxes); the header
    # discount applies to the lines only.
    shipping = round_money(state.get("shipping", 0) or 0, currency)
    shipping_taxes = tax_entries(state.get("shipping_taxes"))
    shipping_tax = to_decimal(0)
    if shipping_taxes:
        result["shipping_taxes"], shipping_tax, kept = _recompute_tax_applications(shipping_taxes, shipping, currency)
        withheld = money_total((withheld, kept))
    if not inclusive:
        on_lines, on_shipping = _stated_difference(state, lines, result.get("shipping_taxes"), currency)
        line_tax_total = money_total((line_tax_total, on_lines))
        shipping_tax = money_total((shipping_tax, on_shipping))
    if doc_taxes:
        resolved_doc_taxes, doc_tax_total, kept = _recompute_tax_applications(
            doc_taxes, taxable - line_tax_total if inclusive else taxable, currency, inclusive)
        withheld = money_total((withheld, kept))
        result["doc_taxes"] = resolved_doc_taxes
        tax_total = line_tax_total + doc_tax_total
    elif has_line_tax:
        tax_total = line_tax_total
    elif to_decimal(state.get("tax_rate", 0) or 0):
        tax_total = rate_tax(taxable, to_decimal(state.get("tax_rate", 0) or 0), currency, inclusive)
    elif shipping_taxes:
        tax_total = line_tax_total
    elif stored is not None and _has_rate(stored):
        tax_total = to_decimal(0)
    else:
        tax_total = round_money(state.get("tax", 0) or 0, currency)
        if tax_total and not keep_unrated_tax:
            raise UnratedTaxError("tax amount has no rate")

    # An unrated tax amount (the last branch) was never part of the prices.
    rated = bool(doc_taxes) or has_line_tax or bool(to_decimal(state.get("tax_rate", 0) or 0))
    included = round_money(tax_total, currency) if inclusive and rated else to_decimal(0)
    tax_total = round_money(tax_total + shipping_tax, currency)
    result["subtotal"] = to_stored_float(subtotal - included, what="label.subtotal")
    result["tax"] = to_stored_float(tax_total, what="label.tax")
    result["total"] = to_stored_float(round_money(taxable - included + tax_total + shipping, currency), what="label.total")
    result["withheld"] = to_stored_float(withheld, what="documents.withheld")
    return result


def figures_from_lines(*line_lists) -> bool:
    """Whether a document's money is worked out from its lines: it has a line, or (given the lines
    it held before an edit) it had lines the edit takes away, whose figures then come to nothing. A
    document that never had a line keeps the figures typed into it through every edit. The one
    answer every door that works money out from lines asks."""
    return any(isinstance(line, dict) for lines in line_lists for line in lines or [])


def money_from_lines(data: dict, currency: str) -> dict:
    """A document given its lines, with its money taken from those lines, never from a total
    sent beside them: each line's total (its own, or quantity times unit price) and the
    document's subtotal, discount, taxes and total (document_money). The one rule for a
    document created in the app, a draft imported without totals and a conversion. With no lines there is nothing to work
    the money out from, so the figures given stand (figures_from_lines)."""
    if not figures_from_lines(data.get("line_items")):
        return dict(data)
    lines = [{**line, "line_total": to_stored_float(_line_amount(line, currency), what="received.th_line_total")}
             for line in data.get("line_items") or [] if isinstance(line, dict)]
    return {**data, **document_money(data, lines, currency, keep_unrated_tax=True), "line_items": lines}
