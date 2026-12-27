# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""The one-time upgrade of a company from before tax codes.

Its tax lists gain ids, rate versions and a category; a purchase row an earlier version saved
with a negative rate becomes a withholding code taken at the document. Documents whose lines
withheld through a negative tax keep what they owe: the withholding moves out of ``tax`` into
``withheld`` (amount_due is unchanged), and an issued supplier document is flagged
(``legacy_wht_entry``) until its posted entry is corrected. An item tax code name matching
exactly one code becomes that code's id. Each document and item change is a keyed ledger event
written beside its projection, so a replay builds the same state. What needs the company's
attention is stored as ``settings.upgrade_notice``; a company that holds one has been upgraded
and is left as it is, so running the upgrade again writes nothing. A second step moves the
company's and contacts' single free-text tax id into dated identity rows and adds what it moved to
the same notice.

The core is synchronous on a SQLAlchemy connection, so the alembic revision and a session
(through ``run_sync``) share it. JSON is read and written as text in Python, never cast on the
server, so it works on SQL_ASCII and UTF8 databases alike.
"""
from __future__ import annotations

import hashlib

import sqlalchemy as sa

from celerp.json_text import dump_existing_json, dump_json
from celerp.migrations._json_compat import decode_json_value
from celerp.services.counter_upgrade import upgrade_counters_connection
from celerp.services.doc_balance import payment_balances
from celerp.services.record_quantities import TEMPLATE_DOC_TYPES

_LIST_KEYS = {"sales": "taxes", "purchase": "purchasing_taxes"}
_FLAGGED = frozenset({"bill", "debit_note"})


def _code_id(company_id, side: str, name: str) -> str:
    from celerp.tax_regimes import tax_name_key
    return "m-" + hashlib.sha256(f"{company_id}:{side}:{tax_name_key(name)}".encode()).hexdigest()[:12]


def _pack_category(pack: dict | None, name: str, rate: float):
    from celerp.tax_regimes import tax_name_key
    for code in (pack or {}).get("taxes") or ():
        if tax_name_key(code["name"]) == tax_name_key(name) and any(v["rate"] == rate for v in code["versions"]):
            return code["category"]
    return None


def _code_row(company_id, side: str, raw: dict, name: str, pack: dict | None) -> dict:
    """One list row of the earlier shape as a TaxCode row named ``name``. A row already holding
    versions is kept as it is. The earlier version stored any text as the side and charged a row
    whose side it did not know on no new line, so such a row serves both sides and is no default."""
    from celerp.localization.taxcodes import TaxCode
    from celerp.tax_regimes import TAX_TYPES
    if "versions" in raw:
        return dict(raw)
    row = {k: v for k, v in raw.items() if k in TaxCode.model_fields}
    rate = float(raw.get("rate") or 0)
    row["name"] = name
    row["id"] = raw.get("id") or _code_id(company_id, side, name)
    if (row.get("tax_type") or "both") not in TAX_TYPES:
        row.update(tax_type="both", is_default=False)
    if rate < 0:
        row.update(category="withholding", withholding_point="document")
        rate = -rate
    else:
        row["category"] = _pack_category(pack, raw.get("name"), rate)
    row["versions"] = [{"rate": rate}]
    return row


def _tax_list(company_id, side: str, rows: list[dict], pack: dict | None) -> list[dict]:
    """The stored list as normalized_list stores it, every row kept. A name finds the first row
    holding it, as in the earlier version; a later row of that name, or a row with a blank one, was
    still charged when it was a default, so it stays under a name of its own: the name and the rate,
    numbered when another row holds that too."""
    from celerp.localization.taxcodes import normalized_list
    from celerp.tax_regimes import tax_name_key
    held = {tax_name_key(raw.get("name")) for raw in rows}
    seen, kept = {""}, []
    for raw in rows:
        name = str(raw.get("name") or "")
        if tax_name_key(name) in seen and "versions" not in raw:
            base = name = f"{name.strip()} {abs(float(raw.get('rate') or 0)):g}%".strip()
            number = 2
            while tax_name_key(name) in seen | held:
                name, number = f"{base} ({number})", number + 1
        seen.add(tax_name_key(name))
        kept.append(_code_row(company_id, side, raw, name, pack))
    return normalized_list(kept)


def _chart(conn, company_id) -> dict[str, dict] | None:
    """The company's accounts as account_roles reads them, or None without a chart table."""
    if not sa.inspect(conn).has_table("accounts"):
        return None
    rows = conn.execute(sa.text(
        "SELECT a.code, a.account_type, a.is_active, EXISTS (SELECT 1 FROM accounts c WHERE "
        "c.company_id = a.company_id AND c.parent_code = a.code) AS has_children "
        "FROM accounts a WHERE a.company_id = CAST(:c AS uuid)"), {"c": str(company_id)}).mappings().all()
    return {r["code"]: dict(r) for r in rows}


def _default_country(conn, company_id) -> str:
    from celerp.tax_regimes import tax_country
    address = decode_json_value(conn.execute(sa.text(
        "SELECT CAST(address AS text) FROM locations WHERE company_id = CAST(:c AS uuid) AND is_default"),
        {"c": str(company_id)}).scalar())
    return tax_country(address.get("country")) if isinstance(address, dict) else ""


def _settings(conn, company_id, settings: dict) -> dict:
    """The company's settings in the new shape (lists, localization, country, roles). A tax list
    never stored stays that way, so it is still read from the sales list or the generic one
    (sales_taxes, purchasing_taxes)."""
    from celerp.accounting_roles import chart_from_elsewhere
    from celerp.localization import packs
    from celerp.services.account_roles import reconciled_settings
    out = dict(settings)
    seeded = out.pop("taxes_seeded_for", None)
    pack = packs().get(seeded) if seeded else None
    for side, key in _LIST_KEYS.items():
        if out.get(key) is not None:
            out[key] = _tax_list(company_id, side, out[key], pack)
    if seeded and not out.get("localization"):
        out["localization"] = {"country": seeded}
    if not out.get("country") and (country := _default_country(conn, company_id)):
        out["country"] = country
    accounts = None if chart_from_elsewhere(out) else _chart(conn, company_id)
    return out if accounts is None else reconciled_settings(out, accounts)


def _doc_change(state: dict, settings: dict) -> dict:
    """``{field: new}`` moving each negative tax of ``state`` to a withholding taken at the
    document, wherever it is held: a tax of a line, of the shipping or of the document
    (doc_tax_lists), or a line or header ``tax_rate`` (doc_tax_rates), which becomes a tax of
    that line or of the document named by the side's one withholding code at that rate, else by
    the rate. A negative ``tax_rate`` beside taxes that charge in its place becomes the rate
    they charge. Empty when the document holds none."""
    from celerp.services.money import document_line_amount, money_total, round_money, to_decimal, to_stored_float
    from celerp.tax_regimes import (charged, doc_tax_lists, doc_tax_rates, rate_tax, side_taxes, tax_entries,
                                    tax_name_key)
    codes = side_taxes(settings, state.get("doc_type"))
    ids = {tax_name_key(c["name"]): c.get("id") for c in codes}
    currency = str(state.get("currency") or "USD")
    inclusive = bool(state.get("prices_include_tax"))
    held = to_decimal(0)

    def moved(taxes):
        nonlocal held
        if not isinstance(taxes, list):
            return taxes
        out = []
        for tax in taxes:
            if isinstance(tax, dict) and float(tax.get("rate") or 0) < 0:
                amount = abs(to_decimal(tax.get("amount") or 0))
                held = money_total((held, amount))
                tax = {**tax, "rate": -float(tax["rate"]), "amount": to_stored_float(amount),
                       "category": "withholding", "withholding_point": "document",
                       "code_id": ids.get(tax_name_key(tax.get("code")))}
            out.append(tax)
        return out

    def from_rate(rate, base) -> dict:
        nonlocal held
        amount = -rate_tax(base, rate, currency, inclusive)
        held = money_total((held, amount))
        at_rate = [c for c in codes if c.get("category") == "withholding"
                   and any(v["rate"] == -float(rate) for v in c["versions"])]
        code = at_rate[0] if len(at_rate) == 1 else None
        name = code["name"] if code else f"{-float(rate):g}%"
        return {"code": name, "rate": -float(rate), "amount": to_stored_float(amount), "order": 0,
                "is_compound": False, "label": name, "category": "withholding", "withholding_point": "document",
                "code_id": code.get("id") if code else None}

    *line_lists, shipping_taxes, doc_taxes = doc_tax_lists(state)
    *line_rates, header_rate = (to_decimal(rate or 0) for rate in doc_tax_rates(state))
    rows = [line for line in state.get("line_items") or () if isinstance(line, dict)]
    amounts = [document_line_amount(line, currency) or to_decimal(0) for line in rows]
    subtotal = money_total(amounts)
    taxable = subtotal - round_money(state.get("discount_amount") or 0, currency)
    ratio = taxable / subtotal if subtotal > 0 else to_decimal(1)
    new_rows = []
    for line, taxes, rate, amount in zip(rows, line_lists, line_rates, amounts):
        new = {**line, "taxes": moved(taxes)} if "taxes" in line else dict(line)
        if rate < 0:
            if entries := tax_entries(new.get("taxes")):
                new["tax_rate"] = sum(float(tax.get("rate") or 0) for tax in entries if charged(tax))
            else:
                new.update(taxes=[from_rate(rate, amount * ratio)], tax_rate=0.0)
        new_rows.append(new)
    new_rows = iter(new_rows)
    fields = {"line_items": [next(new_rows) if isinstance(line, dict) else line for line in state.get("line_items") or ()],
              "shipping_taxes": moved(shipping_taxes), "doc_taxes": moved(doc_taxes)}
    if header_rate < 0:
        fields["tax_rate"] = 0.0
        if not (tax_entries(doc_taxes) or tax_entries(shipping_taxes) or any(line_rates)
                or any(tax_entries(taxes) for taxes in line_lists)):
            fields["doc_taxes"] = [from_rate(header_rate, taxable)]
    change = {field: value for field, value in fields.items()
              if value != state.get(field) and (value or state.get(field))}
    if not held:
        return change
    for field in ("tax", "total", "withheld"):
        change[field] = to_stored_float(round_money(to_decimal(state.get(field) or 0) + held, currency))
    if (state.get("doc_type") in _FLAGGED and state.get("status") not in ("draft", "void")
            and state.get("doc_type") not in TEMPLATE_DOC_TYPES):
        change["legacy_wht_entry"] = True
    return change


def _item_change(state: dict, settings: dict) -> dict:
    """``{"tax_codes": new}`` where a value names exactly one code (by tax_name_key); empty
    when nothing changes."""
    from celerp.tax_regimes import tax_name_key
    by_name: dict[str, list[str]] = {}
    for code in (*(settings.get("taxes") or ()), *(settings.get("purchasing_taxes") or ())):
        by_name.setdefault(tax_name_key(code["name"]), []).append(code["id"])
    old = state.get("tax_codes")
    if not isinstance(old, list):
        return {}
    new = [ids[0] if len(ids := by_name.get(tax_name_key(v), [])) == 1 else v for v in old]
    return {"tax_codes": new} if new != old else {}


def _doc_held(state: dict, settings: dict) -> bool:
    """Whether a document holds what an older release misreads: it adds every tax snapshot it
    reads to the tax, so a tax that is not charged (withheld or self-assessed) or an amount
    withheld would be read as tax added."""
    from celerp.tax_regimes import charged, doc_tax_lists, tax_entries
    return bool(state.get("withheld")) or any(
        not charged(tax) for taxes in doc_tax_lists(state) for tax in tax_entries(taxes))


def _item_held(state: dict, settings: dict) -> bool:
    """Whether an item names a tax code by its id, which an older release reads as a name."""
    ids = {c.get("id") for c in (*(settings.get("taxes") or ()), *(settings.get("purchasing_taxes") or ()))}
    return any(v in ids for v in state.get("tax_codes") or ())


# Every projection the upgrade moves, by entity type: how it moves one (its change) and whether one
# holds the shape an older release cannot read (held). upgrade_connection moves through this table
# and codes_downgrade_refusal reads the same table, so a holder the upgrade gains is refused by
# construction; the company's own tax lists are the one other holder.
_HOLDERS = {"doc": (_doc_change, _doc_held), "item": (_item_change, _item_held)}


def _unmatched_count(state: dict, settings: dict) -> int:
    known = {c["id"] for c in (*(settings.get("taxes") or ()), *(settings.get("purchasing_taxes") or ()))}
    return sum(1 for v in state.get("tax_codes") or () if v not in known)


def _write_event(conn, company_id, entity_id: str, entity_type: str, event_type: str, state: dict,
                 change: dict, removed: frozenset = frozenset(), key: str | None = None) -> None:
    """The ``event_type`` row keyed ``key`` (default ``tax-upgrade:<entity_id>``) moving ``change``
    onto ``state`` and taking the ``removed`` keys off it, and the projection as its handler builds
    it: fields set, keys removed and, for a document, amount_outstanding recomputed from what it
    owes (amount_due, unchanged by the move) less what was paid or credited."""
    new_state = {k: v for k, v in {**state, **change}.items() if k not in removed}
    if entity_type == "doc":
        from celerp.services.money import to_stored_float
        new_state["amount_outstanding"] = to_stored_float(
            payment_balances(new_state, new_state.get("amount_paid", 0))[1])
    fields = {k: {"old": state.get(k), "new": v} for k, v in change.items()}
    fields.update({k: {"old": state.get(k), "removed": True} for k in removed})
    conn.execute(sa.text(
        "INSERT INTO ledger (company_id, entity_id, entity_type, event_type, data, source, idempotency_key, "
        "metadata, ts) VALUES (CAST(:c AS uuid), :e, :t, :ev, CAST(:d AS json), :s, :k, CAST(:m AS json), now()) "
        "ON CONFLICT (company_id, idempotency_key) DO NOTHING"),
        {"c": str(company_id), "e": entity_id, "t": entity_type, "ev": event_type,
         "d": dump_existing_json({"fields_changed": fields}), "s": "migration", "k": key or f"tax-upgrade:{entity_id}",
         "m": dump_json({"reason": "tax_upgrade"})})
    conn.execute(sa.text(
        "UPDATE projections SET state = CAST(:s AS json), version = version + 1, updated_at = now() "
        "WHERE company_id = CAST(:c AS uuid) AND entity_id = :e"),
        {"s": dump_existing_json(new_state), "c": str(company_id), "e": entity_id})


def _projections(conn, company_id, entity_type: str):
    rows = conn.execute(sa.text(
        "SELECT entity_id, CAST(state AS text) AS state FROM projections "
        "WHERE company_id = CAST(:c AS uuid) AND entity_type = :t ORDER BY entity_id"),
        {"c": str(company_id), "t": entity_type}).mappings().all()
    return [(r["entity_id"], decode_json_value(r["state"])) for r in rows]


def upgrade_connection(conn, company_id) -> dict:
    """Upgrade one company on ``conn`` and return its upgrade notice (the stored one, writing
    nothing, when the company was upgraded before)."""
    from celerp.services.account_roles import unmapped_roles
    raw = decode_json_value(conn.execute(sa.text(
        "SELECT CAST(settings AS text) FROM companies WHERE id = CAST(:c AS uuid) FOR NO KEY UPDATE"),
        {"c": str(company_id)}).scalar()) or {}
    if "upgrade_notice" in raw:
        return raw["upgrade_notice"]
    settings = _settings(conn, company_id, raw)
    moved: dict[str, list[tuple[dict, dict]]] = {}
    for entity_type, (change_of, _held) in _HOLDERS.items():
        for entity_id, state in _projections(conn, company_id, entity_type):
            if change := change_of(state, settings):
                _write_event(conn, company_id, entity_id, entity_type, f"{entity_type}.updated", state, change)
            moved.setdefault(entity_type, []).append((state, change))
    awaiting = sum(bool(change.get("legacy_wht_entry")) for _state, change in moved.get("doc", ()))
    unmatched = sum(_unmatched_count({**state, **change}, settings) for state, change in moved.get("item", ()))
    lists = [code for key in _LIST_KEYS.values() for code in settings.get(key) or ()]
    settings["upgrade_notice"] = notice = {
        "country_missing": not settings.get("country"),
        "codes_without_category": sum(1 for c in lists if c["category"] is None),
        "unmapped_roles": unmapped_roles(settings),
        "bills_awaiting_correction": awaiting,
        "unmatched_item_tax_codes": unmatched}
    conn.execute(sa.text("UPDATE companies SET settings = CAST(:s AS json) WHERE id = CAST(:c AS uuid)"),
                 {"s": dump_existing_json(settings), "c": str(company_id)})
    return notice


async def upgrade_company(session, company_id) -> dict:
    """upgrade_connection on the session's connection; the caller commits."""
    return await session.run_sync(lambda s: upgrade_connection(s.connection(), company_id))


# The projection rules (dev_release_guard.PROJECTION_SEMANTICS) of the first Celerp holding tax
# codes and identity rows: a company backup recorded under older rules holds the earlier shape.
TAX_CODES_RULES = 7


async def upgrade_restored(session, company_id, rules: int) -> bool:
    """Run on a company just restored from a backup recorded under projection ``rules`` the
    upgrades the database migrations run on a company's data, and return whether any wrote: the
    document counters (upgrade_counters_connection, which converts only a counter still in the
    released shape, so a backup in the new shape is left as it is), then, for a backup recorded
    before tax codes, upgrade_connection and upgrade_identities_connection."""
    await session.flush()

    def run(sync_session) -> bool:
        conn = sync_session.connection()
        moved = bool(upgrade_counters_connection(conn, company_id))
        if rules >= TAX_CODES_RULES:
            return moved
        upgrade_connection(conn, company_id)
        upgrade_identities_connection(conn, company_id)
        return True
    return await session.run_sync(run)


def _contact_country(state: dict) -> str | None:
    """The country of a contact's default billing address (its first billing address when none is
    marked default), or None."""
    billing = [a for a in state.get("addresses") or () if a.get("address_type") == "billing"]
    chosen = next((a for a in billing if a.get("is_default")), billing[0] if billing else None)
    return (chosen or {}).get("country") or None


def upgrade_identities_connection(conn, company_id) -> dict:
    """Move one company's free-text tax ids into identity rows on ``conn`` and return this run's
    counts: entities given a row and rows kept whole under ``other`` for the company to check.

    The settings ``tax_id`` becomes one row through ``legacy_identity_row`` (the applied pack's
    country; an empty value gives no row) and leaves the settings. Each contact holding ``tax_id``
    gets a keyed ``crm.contact.updated`` event setting ``tax_ids`` and removing ``tax_id``, its
    country taken from the default billing address, else the company's. Non-zero counts are added
    to ``upgrade_notice`` and clear ``upgrade_notice_dismissed`` so the banner shows them. A run
    after the move finds no ``tax_id`` and writes nothing."""
    from celerp.localization import identity
    from celerp.localization.identity import OTHER
    settings = decode_json_value(conn.execute(sa.text(
        "SELECT CAST(settings AS text) FROM companies WHERE id = CAST(:c AS uuid) FOR NO KEY UPDATE"),
        {"c": str(company_id)}).scalar()) or {}
    applied = (settings.get("localization") or {}).get("country")
    counts = {"tax_identities_moved": 0, "tax_identities_to_check": 0}

    def rows_for(value, country) -> list[dict]:
        number = str(value or "").strip()
        if not number:
            return []
        row, _ = identity.legacy_identity_row(number, country or applied, settings)
        counts["tax_identities_moved"] += 1
        counts["tax_identities_to_check"] += row["scheme"] == OTHER
        return [row]

    had_company_id = "tax_id" in settings
    if had_company_id:
        rows = rows_for(settings.pop("tax_id"), applied)
        if rows:
            settings["tax_ids"] = rows
    for entity_id, state in _projections(conn, company_id, "contact"):
        if "tax_id" in state:
            _write_event(conn, company_id, entity_id, "contact", "crm.contact.updated", state,
                         {"tax_ids": rows_for(state["tax_id"], _contact_country(state))},
                         removed=frozenset({"tax_id"}), key=f"tax-ids:{entity_id}")
    if any(counts.values()):
        settings.setdefault("upgrade_notice", {}).update(counts)
        settings.pop("upgrade_notice_dismissed", None)
    if had_company_id or any(counts.values()):
        conn.execute(sa.text("UPDATE companies SET settings = CAST(:s AS json) WHERE id = CAST(:c AS uuid)"),
                     {"s": dump_existing_json(settings), "c": str(company_id)})
    return counts


async def upgrade_identities(session, company_id) -> dict:
    """upgrade_identities_connection on the session's connection; the caller commits."""
    return await session.run_sync(lambda s: upgrade_identities_connection(s.connection(), company_id))


def _company_settings(conn):
    """(company id, settings) of every company."""
    for company_id, text in conn.execute(sa.text("SELECT id, CAST(settings AS text) FROM companies ORDER BY id")).all():
        yield company_id, decode_json_value(text) or {}


def codes_downgrade_refusal(conn) -> str | None:
    """Why a release from before tax codes cannot read this database, or None: it reads a code's
    rate at the top of the row, so a list row holding rate versions would lose its rate, and a
    record of every type the upgrade moves (_HOLDERS) holding the new shape, whoever wrote it,
    would be misread there."""
    for company_id, settings in _company_settings(conn):
        if any(isinstance(row, dict) and "versions" in row
               for key in _LIST_KEYS.values() for row in settings.get(key) or ()):
            return (f"Cannot downgrade: the tax codes of company {company_id} hold rate versions, which the "
                    "older release cannot read. Stay on this release, or keep one rate on each of those tax "
                    "codes and try again.")
        holders = [entity_id for entity_type, (_change, held) in _HOLDERS.items()
                   for entity_id, state in _projections(conn, company_id, entity_type) if held(state, settings)]
        if holders:
            return (f"Cannot downgrade: {len(holders)} documents or items of company {company_id} hold "
                    f"withholding or tax code ids (first: {', '.join(holders[:5])}), which the older release "
                    "would misread. Stay on this release, or remove the withholding and tax codes from them "
                    "and try again.")
    return None


def identities_downgrade_refusal(conn) -> str | None:
    """Why a release from before tax identity rows cannot read this database, or None: it reads
    the single free-text ``tax_id``, so a company or contact holding identity rows would lose its
    tax number there."""
    def refused(holder: str) -> str:
        return (f"Cannot downgrade: {holder} holds tax identity rows, which the older release would lose. "
                "Stay on this release, or remove those tax identity rows and try again.")

    for company_id, settings in _company_settings(conn):
        if settings.get("tax_ids"):
            return refused(f"company {company_id}")
    for entity_id, text in conn.execute(sa.text(
            "SELECT entity_id, CAST(state AS text) FROM projections WHERE entity_type = 'contact' "
            "AND CAST(state AS text) LIKE '%tax_ids%' ORDER BY entity_id")).all():
        if (decode_json_value(text) or {}).get("tax_ids"):
            return refused(f"contact {entity_id}")
    return None
