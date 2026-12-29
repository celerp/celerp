# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""A database from a released version, on either encoding Celerp creates, upgrades its tax
codes without moving its books. A bill that withheld through a negative rate owes what it owed
and every posted entry keeps its figures; a company whose list came from a country's seed keeps
its names and rates; every code gains an id, rate versions and a category key; an item's tax
code name that matches one code now holds that code's id, and one that matches none is kept. The
company's and each contact's free-text tax id becomes one row of a tax identity list."""
from __future__ import annotations

import json
import uuid
from collections import defaultdict

import pytest

from celerp.cli import _migrate_to_head
from celerp.json_text import dump_json
from .conftest import throwaway_db, upgrade_to
from .test_r1s2t3u4v5w6_projections_canonical_number_lookup import ENCODINGS
from .test_s2t3u4v5w6x7_json_text_utf8 import RELEASED_HEAD, _sql

_OLD = {"tax_id": "TIN-OLD", "taxes": [{"name": "VAT 7%", "rate": 7.0, "tax_type": "sales", "is_default": True, "description": ""}],
        "purchasing_taxes": [
            {"name": "Input VAT 7%", "rate": 7.0, "tax_type": "purchase", "is_default": True, "description": ""},
            {"name": "WHT 3%", "rate": -3.0, "tax_type": "purchase", "is_default": False, "description": ""}]}
_PT = [{"name": "IVA 23%", "rate": 23.0, "tax_type": "sales", "is_default": True, "description": ""},
       {"name": "IVA 13%", "rate": 13.0, "tax_type": "sales", "is_default": False, "description": ""},
       {"name": "IVA 6%", "rate": 6.0, "tax_type": "sales", "is_default": False, "description": ""}]


def _tax(name: str, rate: float) -> dict:
    return {"code": name, "rate": rate, "amount": round(10 * rate, 2), "order": 0, "is_compound": False,
            "label": name}


def _entry(*lines: tuple) -> dict:
    return {"status": "posted", "entry_date": "2026-10-01",
            "entries": [{"account": a, "account_roles": [r], "debit": d, "credit": c} for a, r, d, c in lines]}


_ROWS = {  # entity id: (type, state)
    "doc:OLD-BILL": ("doc", {"doc_type": "bill", "status": "final", "ref_id": "OLD-BILL", "subtotal": 1000.0,
                             "tax": 40.0, "total": 1040.0, "amount_paid": 0.0, "amount_outstanding": 1040.0,
                             "line_items": [{"description": "Service", "quantity": 1, "unit_price": 1000.0,
                                             "line_total": 1000.0,
                                             "taxes": [_tax("Input VAT 7%", 7.0), _tax("WHT 3%", -3.0)]}]}),
    "doc:OLD-INV": ("doc", {"doc_type": "invoice", "status": "final", "ref_id": "OLD-INV", "subtotal": 1000.0,
                            "tax": 70.0, "total": 1070.0, "amount_paid": 0.0, "amount_outstanding": 1070.0,
                            "line_items": [{"description": "Service", "quantity": 1, "unit_price": 1000.0,
                                            "line_total": 1000.0, "taxes": [_tax("VAT 7%", 7.0)]}]}),
    "je:auto:doc:OLD-BILL:fin": ("journal_entry", _entry(("6950", "general_expense", 1000.0, 0.0),
                                                         ("1150", "tax_input", 40.0, 0.0),
                                                         ("2110", "payable", 0.0, 1040.0))),
    "je:auto:doc:OLD-INV:fin": ("journal_entry", _entry(("1120", "receivable", 1070.0, 0.0),
                                                        ("4100", "sales_revenue", 0.0, 1000.0),
                                                        ("2120", "tax_output", 0.0, 70.0))),
    "item:known": ("item", {"sku": "KNOWN", "name": "Known", "tax_codes": ["VAT 7%"]}),
    "item:gone": ("item", {"sku": "GONE", "name": "Gone", "tax_codes": ["Gone 9%"]}),
    "contact:old": ("contact", {"name": "Comprador", "contact_type": "customer", "tax_id": "NIF-\u00d11"}),
}


def _seed(sync_url: str) -> tuple[str, str]:
    ids = []
    for slug, settings in (("old", _OLD), ("pt", {"taxes": _PT, "purchasing_taxes": [], "taxes_seeded_for": "PT"})):
        ids.append(str(_sql(sync_url, "INSERT INTO companies (id, name, slug, settings, created_at) VALUES "
                                      "(gen_random_uuid(), :n, :n, CAST(:s AS json), now()) RETURNING id",
                            {"n": f"{slug}-{uuid.uuid4().hex[:6]}", "s": json.dumps(settings)})[0][0]))
    for entity_id, (kind, state) in _ROWS.items():
        _sql(sync_url, "INSERT INTO projections (company_id, entity_id, entity_type, state, version, updated_at) "
                       "VALUES (CAST(:c AS uuid), :e, :t, CAST(:s AS json), 1, now())",
             {"c": ids[0], "e": entity_id, "t": kind, "s": dump_json(state)})
    return ids[0], ids[1]


def _states(sync_url: str, cid: str, kind: str) -> dict:
    return {e: json.loads(s) for e, s in _sql(
        sync_url, "SELECT entity_id, CAST(state AS text) FROM projections "
                  "WHERE company_id = CAST(:c AS uuid) AND entity_type = :t", {"c": cid, "t": kind})}


def _trial_balance(sync_url: str, cid: str) -> dict:
    net = defaultdict(float)
    for state in _states(sync_url, cid, "journal_entry").values():
        if state.get("status") == "posted":
            for e in state["entries"]:
                net[e["account"]] += float(e.get("debit") or 0) - float(e.get("credit") or 0)
    return {k: round(v, 2) for k, v in net.items()}


def _settings(sync_url: str, cid: str) -> dict:
    return json.loads(_sql(sync_url, "SELECT CAST(settings AS text) FROM companies WHERE id = CAST(:c AS uuid)",
                           {"c": cid})[0][0])


@pytest.mark.parametrize("encoding", ENCODINGS)
@pytest.mark.parametrize("start", [RELEASED_HEAD, "c4d1e7a2f9b3"])
def test_upgrade_from_released_heads_sql_ascii_utf8(encoding, start):
    with throwaway_db("taxup", encoding) as (async_url, sync_url):
        upgrade_to(sync_url, start)
        old, pt = _seed(sync_url)
        balance = _trial_balance(sync_url, old)
        owed = {e: s["total"] for e, s in _states(sync_url, old, "doc").items()}

        _migrate_to_head(async_url)
        from celerp.services.doc_balance import amount_due

        assert _trial_balance(sync_url, old) == balance
        assert {e: amount_due(s) for e, s in _states(sync_url, old, "doc").items()} == owed
        pt_list = _settings(sync_url, pt)["taxes"]
        assert [(c["name"], c["versions"][-1]["rate"]) for c in pt_list] == [(c["name"], c["rate"]) for c in _PT]
        settings = _settings(sync_url, old)
        for c in [*pt_list, *settings["taxes"], *settings["purchasing_taxes"]]:
            assert c["id"] and c["versions"] and "category" in c, c
        vat = next(c for c in settings["taxes"] if c["name"] == "VAT 7%")
        items = _states(sync_url, old, "item")
        assert items["item:known"]["tax_codes"] == [vat["id"]]
        assert items["item:gone"]["tax_codes"] == ["Gone 9%"]
        # No country is applied, so each tax id lands whole under "other".
        assert "tax_id" not in settings
        assert settings["tax_ids"] == [{"scheme": "other", "number": "TIN-OLD", "label": "", "valid_from": None}]
        assert not _settings(sync_url, pt).get("tax_ids")
        buyer = _states(sync_url, old, "contact")["contact:old"]
        assert "tax_id" not in buyer
        assert buyer["tax_ids"] == [{"scheme": "other", "number": "NIF-\u00d11", "label": "", "valid_from": None}]


_IDENTITY_WAY_OUT = r"(company|contact) \S+ holds tax identity rows.*Stay on this release, or remove those"


def test_downgrade_below_tax_codes_refused_while_the_new_shape_is_held():
    """A release from before tax codes reads a code's rate at the top of the row and the
    single free-text tax id: going back below either step is refused while the database
    holds rate versions or tax identity rows, and leaves every company as it was."""
    from importlib import import_module

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from alembic_support import alembic_run
    from sqlalchemy import create_engine

    with throwaway_db("taxdown") as (async_url, sync_url):
        upgrade_to(sync_url, RELEASED_HEAD)
        old, pt = _seed(sync_url)
        _migrate_to_head(async_url)
        before = {cid: _settings(sync_url, cid) for cid in (old, pt)}
        contacts = _states(sync_url, old, "contact")
        for target in ("t8k3m5p7q9r2", RELEASED_HEAD):
            with pytest.raises(RuntimeError, match=_IDENTITY_WAY_OUT):
                alembic_run(sync_url, "downgrade", target)
        assert {cid: _settings(sync_url, cid) for cid in (old, pt)} == before
        assert _states(sync_url, old, "contact") == contacts
        # A record written after the run's first check: each revision asks again under its locks.
        for name, match in (("u2n6p8r4s1t3_tax_ids_upgrade", _IDENTITY_WAY_OUT),
                            ("t8k3m5p7q9r2_tax_codes_upgrade",
                             r"tax codes of company \S+ hold rate versions.*Stay on this release, or keep one rate")):
            revision = import_module(f"celerp.migrations.versions.{name}")
            engine = create_engine(sync_url)
            try:
                with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
                    with pytest.raises(RuntimeError, match=match):
                        revision.downgrade()
            finally:
                engine.dispose()

        def put(cid: str, settings: dict) -> None:
            _sql(sync_url, "UPDATE companies SET settings = CAST(:s AS json) WHERE id = CAST(:c AS uuid)",
                 {"s": json.dumps(settings), "c": cid})

        put(old, {k: v for k, v in before[old].items() if k != "tax_ids"})
        with pytest.raises(RuntimeError, match=_IDENTITY_WAY_OUT):  # the contact still holds one
            alembic_run(sync_url, "downgrade", "t8k3m5p7q9r2")
        _sql(sync_url, "DELETE FROM projections WHERE entity_type = 'contact'")
        put(old, before[old])
        with pytest.raises(RuntimeError, match=_IDENTITY_WAY_OUT):  # the company alone holds one
            alembic_run(sync_url, "downgrade", "t8k3m5p7q9r2")
        put(old, {k: v for k, v in before[old].items() if k != "tax_ids"})
        with pytest.raises(RuntimeError, match="rate versions"):
            alembic_run(sync_url, "downgrade", RELEASED_HEAD)
        for cid in (old, pt):
            put(cid, {**_settings(sync_url, cid), "taxes": [], "purchasing_taxes": []})
        with pytest.raises(RuntimeError, match="withholding or tax code ids"):  # OLD-BILL now withholds
            alembic_run(sync_url, "downgrade", RELEASED_HEAD)
        _sql(sync_url, "DELETE FROM projections WHERE entity_type IN ('doc', 'item')")
        alembic_run(sync_url, "downgrade", RELEASED_HEAD)


@pytest.mark.parametrize("held", ["line", "doc_taxes", "shipping_taxes", "withheld", "item"])
def test_downgrade_below_tax_codes_refused_while_a_record_made_since_holds_the_new_shape(held):
    """A document or item this release wrote itself, never touched by the upgrade, holds what an
    older release misreads: a withholding tax (read as tax added), an amount withheld, or an item
    naming its tax code by id. Going back is refused until no such record is left."""
    from alembic_support import alembic_run

    with throwaway_db("taxheld") as (_async_url, sync_url):
        upgrade_to(sync_url, "head")
        codes = [{"id": "u-vat", "name": "VAT 7%", "tax_type": "sales", "category": None}]
        cid = str(_sql(sync_url, "INSERT INTO companies (id, name, slug, settings, created_at) VALUES "
                                 "(gen_random_uuid(), :n, :n, CAST(:s AS json), now()) RETURNING id",
                       {"n": f"held-{uuid.uuid4().hex[:6]}",
                        "s": json.dumps({"taxes": codes, "purchasing_taxes": []})})[0][0])
        wht = {"code_id": "u-wht", "code": "WHT 15", "rate": 15.0, "category": "withholding", "amount": 15.0}
        line = {"quantity": 1, "unit_price": 100.0, "line_total": 100.0, "taxes": []}
        state = {"doc": {"doc_type": "invoice", "status": "final", "total": 100.0, "line_items": [line]}}
        kind = "item" if held == "item" else "doc"
        if held == "line":
            state["doc"]["line_items"] = [{**line, "taxes": [wht]}]
        elif held in ("doc_taxes", "shipping_taxes"):
            state["doc"][held] = [wht]
        elif held == "withheld":
            state["doc"]["withheld"] = 15.0
        else:
            state["item"] = {"sku": "S", "name": "S", "tax_codes": ["u-vat"]}
        _sql(sync_url, "INSERT INTO projections (company_id, entity_id, entity_type, state, version, updated_at) "
                       "VALUES (CAST(:c AS uuid), :e, :t, CAST(:s AS json), 1, now())",
             {"c": cid, "e": f"{kind}:HELD", "t": kind, "s": dump_json(state[kind])})
        with pytest.raises(RuntimeError, match="withholding or tax code ids"):
            alembic_run(sync_url, "downgrade", RELEASED_HEAD)
        _sql(sync_url, "DELETE FROM projections WHERE entity_id = :e", {"e": f"{kind}:HELD"})
        _sql(sync_url, "UPDATE companies SET settings = CAST(:s AS json) WHERE id = CAST(:c AS uuid)",
             {"s": json.dumps({"taxes": [], "purchasing_taxes": []}), "c": cid})
        alembic_run(sync_url, "downgrade", RELEASED_HEAD)
