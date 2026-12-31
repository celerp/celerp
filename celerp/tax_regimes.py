# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""
Country-based tax regime defaults.

Each country's regime comes from the release's country packs (``celerp.localization``), keyed by
ISO 3166-1 alpha-2 country code (uppercase); a company takes one by Update localization.

Each regime:
  currency: str          ISO 4217 code
  taxes: list[dict]      the pack's tax codes (celerp.localization.taxcodes.TaxCode dumps)

``DEFAULT_REGIME`` is the fallback for an unknown or unset country.
"""
from __future__ import annotations

import copy
import datetime as dt
import importlib.resources
import unicodedata
from collections.abc import Callable, Collection
from decimal import Decimal
from functools import lru_cache

from celerp.localization import applied_pack, lock_codes, missing, packs
from celerp.services.list_behavior import SUPPLIER_DOC_TYPES
from celerp.services.money import money_total, round_money, to_decimal, to_float, to_stored_float

# The sides a tax is for; a row stored without one, or with a blank one, is for both.
TAX_TYPES = ("sales", "purchase", "both")
# The settings page that edits each side's tax list.
TAX_LIST_PAGES = {"sales": "/settings/sales?tab=taxes", "purchase": "/settings/purchasing?tab=taxes"}

DEFAULT_REGIME: dict = {
    "currency": "USD",
    "taxes": [
        {"name": "Standard Tax", "versions": [{"rate": 0.0}], "tax_type": "both", "is_default": True,
         "description": "Set your local tax rate", "is_compound": False, "default_order": 0},
        {"name": "Exempt", "versions": [{"rate": 0.0}], "tax_type": "both", "is_default": False,
         "description": "Tax-exempt", "is_compound": False, "default_order": 0},
    ],
}


def tax_countries() -> tuple[str, ...]:
    """The countries a company can name to start with the tax rates in force there: the lock's
    countries whose pack loaded, in lock order."""
    return tuple(packs())


def _code(value: str | None) -> str:
    """``value`` as a pack code: upper case, a test pack's ``zz`` prefix kept as written."""
    code = str(value or "").strip()
    return "zz" + code[2:].upper() if code[:2].lower() == "zz" else code.upper()


def tax_country(value: str | None) -> str:
    """The country code ``value`` names when Celerp has its tax rates, else ""."""
    code = _code(value)
    return code if code in packs() else ""


def pack_missing(value: str | None) -> bool:
    """True when ``value`` names a country whose pack this installation lacks, or any country
    when the lock itself is unreadable: its stored taxes are kept, never replaced."""
    code = _code(value)
    if not code:
        return False
    return lock_codes() is None or code in missing()


def country_name(value: str, lang: str | None = None) -> str:
    """A country as people read it: the catalog name of a country code, else the value as
    written (an address may spell its country out)."""
    from ui.i18n import t
    key = f"country.{_code(value)}"
    name = t(key, lang)
    return value if name == key else name


# Names people write for a country that neither ISO's list nor the catalogs spell that way,
# compared without case (_country_key).
_COUNTRY_ALIASES = {
    "Great Britain": "GB", "England": "GB", "Scotland": "GB", "Wales": "GB", "Northern Ireland": "GB",
    "USA": "US", "United States of America": "US", "UAE": "AE",
    "The Netherlands": "NL", "Holland": "NL", "Republic of Korea": "KR", "North Korea": "KP",
    "Russian Federation": "RU", "Viet Nam": "VN", "Myanmar": "MM", "Eswatini": "SZ", "Cabo Verde": "CV",
    "Ivory Coast": "CI", "Congo": "CG", "Central African Republic": "CF", "Timor-Leste": "TL", "Samoa": "WS",
    "Saint Vincent and the Grenadines": "VC", "Kosovo": "XK",
}

# Two-letter codes in use for a country that are not its ISO code.
_CODE_ALIASES = {"UK": "GB", "EL": "GR"}


def _country_key(name: str) -> str:
    """A country's name as it is compared: no accents, case or full stops, "and" for
    "&", "Saint" for "St"."""
    plain = "".join(c for c in unicodedata.normalize("NFKD", name) if not unicodedata.combining(c))
    words = plain.casefold().replace("&", " and ").replace("\u2019", "'").replace(".", "").split()
    return " ".join("saint" if word == "st" else word for word in words)


@lru_cache(maxsize=1)
def _countries() -> dict[str, str]:
    """Every country code in capitals and name as compared (_country_key), to its code: ISO 3166-1's
    list as the timezone data carries it, the catalogs' names in every language, and the aliases."""
    from ui.i18n import available_langs, t

    table = importlib.resources.files("tzdata").joinpath("zoneinfo", "iso3166.tab").read_text(encoding="utf-8")
    iso = dict(row.split("\t") for row in table.splitlines() if row and not row.startswith("#"))
    names = {_country_key(name): code for code, name in iso.items()}
    for lang in available_langs():
        for code in iso:
            if (name := t(f"country.{code}", lang)) != f"country.{code}":
                names[_country_key(name)] = code
    names |= {_country_key(name): code for name, code in _COUNTRY_ALIASES.items()}
    return names | {code: code for code in {*iso, *names.values()}} | _CODE_ALIASES


def two_letters(value: str) -> str:
    """``value`` in capitals when it is written as a two-letter code, in plain letters with or
    without full stops ("uk", "U.K."), else "": a name of two letters with an accent (Áo) is none."""
    letters = value.replace(".", "").strip()
    return letters.upper() if len(letters) == 2 and letters.isascii() and letters.isalpha() else ""


def country_code(value: str | None) -> str:
    """The ISO 3166-1 alpha-2 code of the country ``value`` names, by its code or by its name in
    any catalog language, else "" (country_name the other way round)."""
    value = str(value or "")
    return _countries().get(two_letters(value) or _country_key(value), "")


def country_names(codes, lang: str | None = None) -> str:
    """Several countries as people read them, in one line."""
    return ", ".join(country_name(code, lang) for code in codes)


def missing_pack_refusal(value: str | None) -> str | None:
    """Why ``value`` cannot be chosen when its country's pack is missing, else None."""
    if not pack_missing(value):
        return None
    from ui.i18n import t
    if lock_codes() is None:
        return t("l10n.pack_lock_missing.body")
    return t("l10n.pack_missing.body", countries=country_name(value))


def country_refusal(value: str | None) -> str | None:
    """Why ``value`` cannot be the company's country, else None (no country is a choice too:
    Other country)."""
    if refusal := missing_pack_refusal(value):
        return refusal
    if _code(value) and not tax_country(value):
        from ui.i18n import t
        return t("setup.invalid_country", value=repr(_code(value)))
    return None


def get_regime(country_code: str | None) -> dict:
    """Return the tax regime for a country code (case-insensitive). Falls back to DEFAULT_REGIME."""
    return packs().get(_code(country_code), DEFAULT_REGIME)


# Categories the buyer accounts for itself: the tax is computed on the line and posted both as
# output and input on a purchase, but never charged, so it is in no tax or total.
SELF_ASSESSED = ("reverse_charge", "self_assessed_import")


def _field(tax, name: str):
    return tax.get(name) if isinstance(tax, dict) else getattr(tax, name)


def charged(tax) -> bool:
    """Whether a tax snapshot (a LineTaxSnapshot or its stored dict) is charged on the document,
    in its ``tax`` and total: every tax but a self-assessed one (SELF_ASSESSED), which the buyer
    accounts for itself, and a withholding one, which is kept back from what is owed instead."""
    return _field(tax, "category") not in (*SELF_ASSESSED, "withholding")


def cash_basis_key(tax: dict) -> tuple[str | None, str | None]:
    """What a cash-basis tax is held pending for, the grain its tax falls due and is reported at:
    its code (the snapshot's code id, else its name) and the account the code names (None: the
    side's tax account)."""
    return tax.get("code_id") or tax.get("code") or None, tax.get("account") or None


def self_assessed(tax) -> bool:
    """Whether a tax snapshot is self-assessed (SELF_ASSESSED): computed and booked by the buyer,
    never charged."""
    return _field(tax, "category") in SELF_ASSESSED


def withheld_on_document(tax) -> bool:
    """Whether a tax snapshot is withheld on the document itself (a withholding code at point
    ``document``): it is in the document's ``withheld``, never its ``tax``. A code withheld at
    payment is recorded with the payment instead."""
    return _field(tax, "category") == "withholding" and _field(tax, "withholding_point") == "document"

# Categories whose tax is settled when the document is, never when the cash moves (V36).
_NOT_CASH_BASIS = ("withholding", "perception", *SELF_ASSESSED)


def cash_basis_cutoff(settings: dict) -> dict | None:
    """The cash basis cut-off (``month``, ``day``, ``years_after`` the issue year) the pack of the
    localization applied declares, or None."""
    return applied_pack(settings).get("cash_basis_cutoff") or None


def with_taxes(settings: dict, side: str, taxes: list[dict]) -> dict:
    """``settings`` with the company's ``side`` ("sales" or "purchase") tax list set to ``taxes``
    as normalized_list stores it. Cash basis codes are refused (TaxListRefused, naming every such
    code) on a category settled with the document, and when the pack of the localization applied
    has no cash basis cut-off."""
    from celerp.localization.taxcodes import TaxListRefused, normalized_list
    stored = normalized_list(taxes)
    cutoff = cash_basis_cutoff(settings)
    cash_basis = [code for code in stored if code["cash_basis"]]
    wrong_kind = [code["name"] for code in cash_basis if code["category"] in _NOT_CASH_BASIS]
    if wrong_kind:
        raise TaxListRefused("company.err_tax_cash_basis_category", names=", ".join(wrong_kind))
    if cash_basis and not cutoff:
        raise TaxListRefused("company.err_tax_cash_basis_cutoff", names=", ".join(code["name"] for code in cash_basis))
    return {**settings, "purchasing_taxes" if side == "purchase" else "taxes": stored}


def tax_day(doc: dict | None, timezone_name: str | None = None) -> dt.date:
    """The day a document's taxes are charged on: its issue date, else today in the business
    timezone (a new document, or one with no date yet)."""
    from celerp.services.business_time import business_date_of
    return dt.date.fromisoformat(business_date_of((doc or {}).get("issue_date"), timezone_name))


def taxes_on(taxes: list[dict], day: dt.date) -> list[dict]:
    """A stored tax list as it charges on ``day``: each code in force that day with its ``rate``
    (rate_on); a code with no version in force that day is left out.
    Every reader of a list row's rate reads it here."""
    from celerp.localization.taxcodes import NoRateInForce, rate_on
    rows = []
    for row in taxes:
        try:
            rate = rate_on(_tax_code(row), day)
        except NoRateInForce:
            continue
        rows.append({**row, "rate": rate})
    return rows


def _tax_code(row: dict):
    """A stored tax list row as a TaxCode. A row of taxes_on also carries its ``rate`` on the day;
    the rate is read from its versions, never from that copy."""
    from celerp.localization.taxcodes import TaxCode
    return TaxCode.model_validate({key: value for key, value in row.items() if key != "rate"})


def outdated_line_tax(tax: dict, codes: dict[str, dict], day: dt.date) -> bool:
    """Whether a line tax built from a company code (``codes`` by id, rows of the document's
    side) holds a version other than the one in force on ``day``: the document's date moved
    past a rate change, or to a day the code has no rate. A tax with no code id, or whose code
    is gone, is not."""
    from celerp.localization.taxcodes import NoRateInForce, version_on
    row = codes.get(tax.get("code_id") or "")
    if row is None:
        return False
    code = _tax_code(row)
    try:
        start = code.versions[version_on(code, day)].valid_from
    except NoRateInForce:
        return True
    return (start.isoformat() if start else None) != tax.get("version_from")


def generic_taxes() -> list[dict]:
    """The neutral tax list a company starts from until it configures its own."""
    return copy.deepcopy(DEFAULT_REGIME["taxes"])


def configured(settings: dict, key: str, default: list[dict]) -> list[dict]:
    """The list saved under ``key``, an explicitly saved empty list included; a copy
    of ``default`` only when nothing was ever saved."""
    value = settings.get(key)
    return value if value is not None else copy.deepcopy(default)


def sales_taxes(settings: dict) -> list[dict]:
    """The company's sales taxes: what it saved, else the generic list."""
    return configured(settings, "taxes", generic_taxes())


def purchasing_taxes(settings: dict) -> list[dict]:
    """The company's purchasing taxes: what it saved, else a copy of its sales taxes."""
    return configured(settings, "purchasing_taxes", sales_taxes(settings))


def doc_side(doc_type: str | None) -> str:
    """The side a document's taxes apply to: "purchase" for a supplier document
    (SUPPLIER_DOC_TYPES), else "sales"."""
    return "purchase" if doc_type in SUPPLIER_DOC_TYPES else "sales"


# The documents that reverse their side's tax: a credit note a sale's, a debit note a purchase's.
NOTE_TYPES = frozenset({"credit_note", "debit_note"})


def doc_sign(doc_type: str | None) -> int:
    """How a document's taxes count on its side: -1 for a note (NOTE_TYPES), which reverses
    them, else 1."""
    return -1 if doc_type in NOTE_TYPES else 1


def side_taxes(settings: dict, doc_type: str | None) -> list[dict]:
    """The tax list a document of this type draws from: purchasing taxes for a purchase
    document, sales taxes for any other."""
    return purchasing_taxes(settings) if doc_side(doc_type) == "purchase" else sales_taxes(settings)


def taxes_for(taxes: list[dict], doc_type: str | None) -> list[dict]:
    """The taxes a document of this type can carry: those for its side and those for both."""
    side = doc_side(doc_type)
    return [x for x in taxes if (x.get("tax_type") or "both") in (side, "both")]


def default_line_taxes(taxes: list[dict], doc_type: str | None, day: dt.date, *,
                       doc: dict | None, component: str | None = None) -> list[dict] | None:
    """The taxes list a new line starts with, whichever way it is added (scan, from items, append,
    reorder, the editor). `doc` is the target document's stored state, None for a new one; `day`
    is the day its taxes are charged on (tax_day).

    On a document with no document tax: every company default for the document's side with a
    rate in force on `day` that is not zero, in list order (a company may hold two, such as CGST
    9% and SGST 9%), each as line_tax builds it on `day`; a default with no rate that day is left
    out. When the pack's subdivision rules name a `component` for the document's parties
    (celerp.localization.subdivision.line_tax_component), the line takes that component's
    defaults instead, else its first code in force, in place of the company defaults; a
    component with no code in force leaves the company defaults. On a draft that already charges a tax as a whole, its taxation
    stands: a new line takes the taxes its lines all carry (as line_tax_key), copied whole but for
    the amount and base the server computes for the new line, never a company default; a line saved with only a rate carries what legacy_line_taxes reads. When
    they differ or there are none, None: the line carries no tax of its own until the user sets one
    (the editor shows "--"); so does a line whose tax is itself still to be set or can't be read.
    Stored taxes are never matched by name, so a tax renamed or changed in settings since is never
    charged next to the one the document holds. The editor mirrors this live
    (_celerpApplyDefaultTaxes in ui/routes/documents.py)."""
    if doc and tax_entries(doc.get("doc_taxes")):
        lines = [line for line in doc.get("line_items") or [] if isinstance(line, dict)]
        carried = [None if line_tax_unset(line) else tax_entries(line.get("taxes"))
                   or legacy_line_taxes(line, taxes, doc_type, day) for line in lines]
        if not carried or None in carried or len({line_tax_key(each) for each in carried}) != 1:
            return None
        return [{**{key: None if key == "base" else value for key, value in tax.items()}, "amount": 0}
                for tax in carried[0]]
    side = doc_side(doc_type)
    in_force = [tax for tax in taxes_on(taxes_for(taxes, doc_type), day) if tax["rate"]]
    if picked := [tax for tax in in_force if component and tax.get("component") == component]:
        in_force = [tax for tax in picked if tax.get("is_default")] or picked[:1]
    else:
        in_force = [tax for tax in in_force if tax.get("is_default")]
    return [line_tax(tax, day, side) for tax in in_force]


def item_line_taxes(item: dict, taxes: list[dict], doc_type: str | None, day: dt.date, *,
                    doc: dict | None, component: str | None = None) -> list[dict] | None:
    """The taxes a new line for catalog *item* (its state) starts with: the codes its
    ``tax_codes`` names on the document's side with a rate in force on *day*, each as line_tax
    builds it, in the item's order; when it names none (or none of them is in force that day),
    default_line_taxes (for the subdivision rule's `component`)."""
    by_id = {tax.get("id"): tax for tax in taxes_on(taxes_for(taxes, doc_type), day)}
    side = doc_side(doc_type)
    own = [line_tax(by_id[code_id], day, side) for code_id in item.get("tax_codes") or [] if code_id in by_id]
    return own or default_line_taxes(taxes, doc_type, day, doc=doc, component=component)


def matching_tax(taxes: list[dict], code: str, rate: float, day: dt.date,
                 categories: Collection[str] | None = None, share: Decimal = Decimal(1)) -> dict | None:
    """The company tax a line charging *rate* under *code* is: the first in *taxes* whose rate in
    force on *day* is *rate* named *code*, or with no code the first at that rate that charges the
    same tax: a rate that is not zero under any category charged on the document (charged), on the
    whole amount by the version in force (no base fraction below 1: a line with only a rate
    charges it on all of its amount, so a tax on part of it is another tax). A rate alone is never
    a tax the buyer accounts for itself or one kept back from what is owed.

    With *categories* (a received tax, which states its category) it is the one tax at *rate*, a
    zero rate too, under one of them, charging *share* of the amount (its base fraction, None as
    the whole) by the version in force; None when no tax or several do, so nothing picks one
    classification among others for the user."""
    if categories is not None:
        found = [tax for tax in taxes_on(taxes, day)
                 if tax["rate"] == rate and tax.get("category") in categories and _share_on(tax, day) == share]
        return found[0] if len(found) == 1 else None

    def same_tax(tax: dict) -> bool:
        if code:
            return tax.get("name", "") == code
        return rate != 0 and charged(tax) and _share_on(tax, day) == 1

    return next((tax for tax in taxes_on(taxes, day) if tax["rate"] == rate and same_tax(tax)), None)


def _share_on(row: dict, day: dt.date) -> Decimal:
    """The share of the amount the version of a stored tax list row in force on ``day`` charges
    its rate on: its base fraction, 1 when None."""
    from celerp.localization.taxcodes import tax_share, version_on
    code = _tax_code(row)
    return tax_share(code.versions[version_on(code, day)].base_fraction)


def legacy_line_taxes(line: dict, taxes: list[dict], doc_type: str | None, day: dt.date) -> list[dict] | None:
    """The taxes a line with no taxes list charges through its ``tax_rate`` (and ``tax_code``),
    as an older version and a CSV import with tax columns store them, and as the editor shows
    them: the company tax it matches on ``day`` (matching_tax) as line_tax builds it on that
    day, else its own code and rate. No tax at a zero rate; None when the rate can't be read."""
    try:
        rate = float(line.get("tax_rate") or 0)
    except (TypeError, ValueError):
        return None
    if not rate:
        return []
    code = line.get("tax_code") or ""
    match = matching_tax(taxes_for(taxes, doc_type), code, rate, day)
    if match is not None:
        return [line_tax(match, day, doc_side(doc_type))]
    return [{"code": code, "rate": rate, "amount": 0, "order": 0, "is_compound": False, "label": ""}]


def set_new_line_taxes(line: dict, taxes: list[dict] | None) -> None:
    """Give a new line the taxes default_line_taxes chose: each its own copy, or None (stored as
    it is) when the user sets the line's tax. A line with no taxes to start with is left as built."""
    if taxes is None:
        line["taxes"] = None
    elif taxes:
        line["taxes"] = [dict(tax) for tax in taxes]


def line_tax_unset(line: dict) -> bool:
    """Whether a line's tax is still for the user to set: its ``taxes`` is stored as None
    (set_new_line_taxes). It charges nothing until then, and the editor shows it as "--"."""
    return "taxes" in line and line["taxes"] is None


def line_tax(code: dict, day: dt.date, side: str) -> dict:
    """A company tax code as a line on a ``side`` ("sales" or "purchase") document carries it on
    ``day`` (LineTaxSnapshot): its name as ``code``, its id, the version in force that day (its
    rate, start and base fraction; every rate is positive and the category gives
    the direction), its category, component, report tags,
    withholding point, cash basis and the account of that side (None posts to the role default),
    its saved calculation order and compounding, with no amount yet. NoRateInForce when no
    version is in force that day. Posting reads this copy, never the live code."""
    from celerp.localization.taxcodes import LineTaxSnapshot, rate_on, version_on
    tax = _tax_code(code)
    version = tax.versions[version_on(tax, day)]
    return LineTaxSnapshot(
        code=tax.name, rate=rate_on(tax, day), order=tax.default_order, is_compound=tax.is_compound,
        code_id=tax.id, base_fraction=version.base_fraction, category=tax.category, component=tax.component,
        report_tags=tax.report_tags, version_from=version.valid_from, withholding_point=tax.withholding_point,
        cash_basis=tax.cash_basis, account=tax.input_account if side == "purchase" else tax.output_account,
    ).model_dump(mode="json")


def line_tax_key(value) -> tuple:
    """What a line's ``taxes`` value charges, for telling whether two lines carry the same taxes:
    each tax's code, rate, order, compounding and label, amounts aside."""
    return tuple((tax.get("code"), float(tax.get("rate") or 0), int(tax.get("order") or 0),
                  bool(tax.get("is_compound")), tax.get("label") or "") for tax in tax_entries(value))


def tax_entries(value) -> list[dict]:
    """The taxes a stored ``doc_taxes`` or line ``taxes`` value holds: its tax objects when it
    is a list, else none. Every write refuses another shape, so one stored by an older version
    shows as no taxes on a page or printout rather than failing it; every path that recalculates
    or rewrites money refuses it instead (unreadable_tax)."""
    return [tax for tax in value if isinstance(tax, dict)] if isinstance(value, list) else []


# The tax lists a document holds beside its lines' own: the shipping's and the document's,
# each with the catalog key of the name a reader gives it.
CHARGE_TAX_LISTS = {"shipping_taxes": "field.shipping", "doc_taxes": "tax_return.line_document_tax"}


def doc_tax_holders(doc: dict) -> list[tuple[int | str, object]]:
    """Every tax list a document holds with where it sits: each line's taxes under the line's
    index in ``line_items``, then the shipping and document taxes under their key."""
    return [*((i, li.get("taxes")) for i, li in enumerate(doc.get("line_items") or []) if isinstance(li, dict)),
            *((key, doc.get(key)) for key in CHARGE_TAX_LISTS)]


def doc_tax_lists(doc: dict) -> list:
    """Every tax list a document holds: each line's taxes, then the shipping and document taxes."""
    return [taxes for _, taxes in doc_tax_holders(doc)]


def outdated_tax_holders(doc: dict, codes: dict[str, dict], day: dt.date) -> list[int | str]:
    """Where a document holds a tax on a rate version other than the one in force on ``day``
    (outdated_line_tax), as doc_tax_holders names them, ``codes`` being the company codes of
    its side by id."""
    return [holder for holder, taxes in doc_tax_holders(doc)
            if any(outdated_line_tax(tax, codes, day) for tax in tax_entries(taxes))]


def tax_holder_name(doc: dict, holder: int | str, label: Callable[[str], object]):
    """How a reader names where a tax sits: a line by its description, else its SKU, else its
    position; the shipping or document taxes by ``label`` of their catalog key."""
    if holder in CHARGE_TAX_LISTS:
        return label(CHARGE_TAX_LISTS[holder])
    line = doc["line_items"][holder]
    return line.get("description") or line.get("sku") or str(holder + 1)


def taxes_in_force(doc: dict, codes: dict[str, dict], day: dt.date) -> dict:
    """The document fields that put every tax it holds on a superseded rate version
    (outdated_tax_holders) back on the version in force: each such tax is sent as its code id
    alone, which the server builds from the code on the document's day; every other tax is kept
    as it is, where it is."""
    def in_force(taxes: list) -> list:
        return [{"code_id": tax["code_id"]} if isinstance(tax, dict) and outdated_line_tax(tax, codes, day) else tax
                for tax in taxes]
    holders = outdated_tax_holders(doc, codes, day)
    fields = {key: in_force(doc[key]) for key in CHARGE_TAX_LISTS if key in holders}
    if any(isinstance(holder, int) for holder in holders):
        fields["line_items"] = [{**li, "taxes": in_force(li["taxes"])} if i in holders else li
                                for i, li in enumerate(doc["line_items"])]
    return fields


def doc_tax_rates(doc: dict) -> list:
    """Every tax rate a document holds outside its tax lists (doc_tax_lists): each line's
    ``tax_rate``, then the header's."""
    return [*(li.get("tax_rate") for li in doc.get("line_items") or [] if isinstance(li, dict)), doc.get("tax_rate")]


def rate_tax(base, rate, currency: str, inclusive: bool):
    """The tax at *rate* percent on *base*; with *inclusive*, the part of *base* that is that tax."""
    if inclusive:
        return round_money(base, currency) - round_money(base / (1 + rate / 100), currency)
    return round_money(base * rate / 100, currency)


def tax_text(entry) -> str:
    """A stored tax entry as text that names it: a tax object's code or label, anything else
    as it is written, at most 60 characters."""
    if isinstance(entry, dict):
        entry = entry.get("code") or entry.get("label") or entry
    return str(entry)[:60]


def unreadable_tax(value) -> str | None:
    """The first entry of a ``doc_taxes`` or line ``taxes`` value that is not a tax object, as
    tax_text, or the whole value when it is not a list; None when it is absent or a list of
    tax objects."""
    if value is None:
        return None
    if not isinstance(value, list):
        return tax_text(value)
    return next((tax_text(entry) for entry in value if not isinstance(entry, dict)), None)


def tax_summary(doc: dict) -> list[dict]:
    """The taxes a document charges, as the screen and the printout list them: one row
    ``{"name", "rate", "amount", "document"}`` per code and rate charged on the lines and the
    shipping, then one per document-level tax (``document`` True); only charged taxes are listed
    (charged: a self-assessed or withheld tax is not), whichever list holds them. When those rows do not add up to the stored tax (doc_tax: a line or
    header rate with no per-line amounts; compared at the document currency's places), the stored tax is the one row, with no name and the
    rate when the lines share one; a document tax that cannot be read keeps the rows instead."""
    from celerp.services.doc_balance import doc_tax

    line_items = doc.get("line_items") or []
    grouped: dict[tuple, dict] = {}
    applied = [tx for li in line_items for tx in tax_entries(li.get("taxes"))] + tax_entries(doc.get("shipping_taxes"))
    for item in filter(charged, applied):
        rate = float(item.get("rate", 0) or 0)
        name = item.get("code") or item.get("label") or None
        row = grouped.setdefault((item.get("code") or "", rate if not item.get("code") else None),
                                 {"name": name, "rate": rate, "amount": 0.0, "document": False})
        row["amount"] = to_stored_float(money_total((row["amount"], item.get("amount") or 0)))
    rows = list(grouped.values()) + [
        {"name": dtax.get("code") or dtax.get("label") or None, "rate": float(dtax.get("rate", 0) or 0),
         "amount": to_float(dtax.get("amount") or 0), "document": True}
        for dtax in filter(charged, tax_entries(doc.get("doc_taxes")))]
    stored = to_stored_float(to_decimal(doc_tax(doc)))
    cur = doc.get("currency") or ""
    if (money_total((row["amount"] for row in rows), cur) == round_money(stored, cur)
            or unreadable_tax(doc.get("doc_taxes")) is not None):
        return rows
    rates = {float(li.get("tax_rate") or 0) for li in line_items if float(li.get("tax_rate") or 0)}
    return [{"name": None, "rate": next(iter(rates)) if len(rates) == 1 else None, "amount": stored,
             "document": False}] if stored else []


def tax_name_key(name) -> str:
    """A tax name as a lookup key: the same name in another case or with spaces around it
    is the same tax."""
    return str(name or "").strip().casefold()


def holds_tax(taxes: list[dict], name: str) -> bool:
    """Whether the tax list holds a tax named ``name`` (as tax_name_key)."""
    return any(tax_name_key(x.get("name")) == tax_name_key(name) for x in taxes)


def misplaced_tax(settings: dict, doc_type: str | None, applied: list[dict]) -> str | None:
    """The name of the first tax in ``applied`` (each with its ``code``) a document of
    this type cannot carry, else None. A tax takes its side from the company's tax lists by
    name, ignoring case and surrounding spaces, the document's own side's list deciding a name
    both lists hold."""
    side = doc_side(doc_type)
    other = sales_taxes(settings) if side == "purchase" else purchasing_taxes(settings)
    sides = {tax_name_key(x.get("name")): x.get("tax_type") or "both"
             for x in [*other, *side_taxes(settings, doc_type)]}
    for tax in applied:
        code = str(tax.get("code") or "").strip()
        if sides.get(tax_name_key(code), "both") not in (side, "both"):
            return code
    return None


def retired_taxes() -> list[dict]:
    """The rows earlier seeds wrote that are no longer right, as the loaded country packs list them
    (each pack's ``retired``, in lock order; the RetiredTax schema in routers/companies.py), each
    with its pack's ``country``: an id is unique within one pack only, so an entry is known by its
    country and id together. A company keeps the taxes it saved, so each entry is told to it as a
    notice (services/tax_seed_notice.py) and never changed for it."""
    return [{**entry, "country": code} for code, pack in packs().items() for entry in pack["retired"]]


def _row_matches(row: dict, want: dict, day: dt.date) -> bool:
    """Whether a stored tax row is the retired row ``want`` describes on ``day``: its rate is the
    one in force that day (rate_on); a row that is not a valid tax code, or has no rate in force,
    matches no rate."""
    from celerp.localization.taxcodes import TaxCode, rate_on
    for field, value in want.items():
        if field == "name":
            if tax_name_key(row.get("name")) != tax_name_key(value):
                return False
        elif field == "rate":
            try:
                if rate_on(TaxCode.model_validate(row), day) != value:
                    return False
            except ValueError:  # not a valid code (pydantic's ValidationError), or NoRateInForce
                return False
        elif field == "category":
            if row.get("category") != value:
                return False
        elif bool(row.get(field)) != value:
            return False
    return True


def retired_seed_rows(settings: dict) -> list[dict]:
    """The retired_taxes entries a company's saved tax lists still hold, in that order, each
    ``{"country", "id", "lists"}`` naming the lists ("sales", "purchase") it was found in. Only lists the
    company saved are read: a purchasing list never saved is a copy of the sales list, not a
    second place to find the same row. An entry of another currency than the saved one is not
    read. A list or row of the wrong shape holds nothing. Rates are compared as they stand today
    in the business timezone."""
    day = tax_day(None, settings.get("timezone"))
    saved = {"sales": settings.get("taxes"), "purchase": settings.get("purchasing_taxes")}
    lists = {side: [r for r in rows if isinstance(r, dict)]
             for side, rows in saved.items() if isinstance(rows, list)}
    found, books = [], settings.get("currency")
    for entry in retired_taxes():
        if books and entry.get("currency", books) != books:
            continue
        test = all if entry["match"] == "all" else any
        sides = {side for side, rows in lists.items()
                 if test(any(_row_matches(r, want, day) for r in rows) for want in entry["rows"])}
        if sides:
            found.append({"country": entry["country"], "id": entry["id"], "lists": sides})
    return found
