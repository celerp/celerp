# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""The tax_compliance slot: the fixture country modules load through the public slot path and
every kind answers; a handler that raises or answers in the wrong shape is logged and gives its
outcome, never a half-written record; one memoised slot reader in the codebase."""
from __future__ import annotations

import datetime as dt
import json
import logging
import re
from pathlib import Path

import pytest

from celerp.services.business_time import business_today
from l10n_compliance_support import COUNTRY_MODULE, admit, zz_modules  # noqa: F401 (fixture)
from tax_money_support import company, contact, doc, finalized, line

REPO = Path(__file__).resolve().parent.parent
PACKS = REPO / "tests" / "fixtures" / "l10n" / "packs"
B_BLOCKS = ("identity_schemes", "subdivisions", "subdivision_rules", "fields", "legal")
NUMBER = "123456789"


async def _zz_company(client, session, country: str = "zzPH") -> dict:
    from test_l10n_country_update import _apply_country
    auth = await company(session)
    await _apply_country(client, auth, country)
    return auth


async def _return_events(session, company_id: str) -> int:
    from sqlalchemy import func, select

    from celerp.models.ledger import LedgerEntry
    return (await session.execute(select(func.count()).select_from(LedgerEntry).where(
        LedgerEntry.company_id == company_id, LedgerEntry.entity_type == "tax_return"))).scalar_one()


def test_contract_b_seams_zz(zz_modules):
    from celerp.compliance.entries import NOT_CHECKED, ask
    from celerp.localization import packs
    from celerp.routers.companies import CountryPack

    loaded = packs()
    for country in COUNTRY_MODULE:
        CountryPack.model_validate(json.loads((PACKS / f"{country}.json").read_text(encoding="utf-8")))
        for block in B_BLOCKS:
            assert block in loaded[country], (country, block)
        assert [s["scheme"] for s in loaded[country]["identity_schemes"] if s.get("default")], country

    today = dt.date(2026, 12, 2)
    answers = {
        ("id_validator", "ph-tin"): ask("id_validator", "ph-tin", {}, None, "ph-tin", "12"),
        ("id_validator", "es-nif"): ask("id_validator", "es-nif", {}, None, "es-nif", "12345678Z"),
        ("id_validator", "et-tin"): ask("id_validator", "et-tin", {}, None, "et-tin", "0012345678"),
        ("legal_fields", "zzPH"): ask("legal_fields", "zzPH", {}, None, "contact", {"ph_rdo": "12"}),
        ("legal_fields", "zzES"): ask("legal_fields", "zzES", {}, None, "contact", {"es_cnae": "4711"}),
        ("return_mapping", "2550Q"): ask("return_mapping", "2550Q", {}, "types"),
        ("return_mapping", "303"): ask("return_mapping", "303", {}, "periods", "303", today),
        ("return_mapping", "et-vat-m"): ask("return_mapping", "et-vat-m", {}, "boxes", "et-vat-m"),
        ("return_exporter", "2550Q"): ask("return_exporter", "2550Q", {}, None,
                                          {"type": "2550Q", "period": "2025-Q4", "boxes": []}),
        ("invoice_serializer", "zz-peppol"): ask("invoice_serializer", "zz-peppol", {}, None,
                                                 {"invoice": {}, "xml": b"<x>urn:cen.eu:en16931:2017</x>"}),
    }
    assert NOT_CHECKED not in answers.values()
    assert answers[("id_validator", "ph-tin")] == "A TIN is 9 digits"
    assert answers[("id_validator", "es-nif")] is None
    assert answers[("id_validator", "et-tin")] is None
    assert answers[("legal_fields", "zzPH")] == {"ph_rdo": "The RDO code is three digits"}
    assert answers[("legal_fields", "zzES")] == {}
    assert answers[("return_mapping", "2550Q")] == [{"type": "2550Q", "label": "Quarterly VAT return (2550Q)"}]
    assert answers[("return_mapping", "303")][0] == {"period": "2026-4T", "start": "2026-10-01", "end": "2026-12-31"}
    assert [b["box"] for b in answers[("return_mapping", "et-vat-m")]] == ["10", "20"]
    body, media = answers[("return_exporter", "2550Q")]
    assert media == "application/json" and json.loads(body)["form"] == "2550Q"
    assert b"urn:zz:peppol:3.0" in answers[("invoice_serializer", "zz-peppol")]
    # A key no module fills has no handler: the caller shows "Not checked" by its own rule.
    assert ask("id_validator", "no-such-scheme", {}, None, "no-such-scheme", "1") is None


async def test_slot_failure_is_contained(client, session, monkeypatch, caplog):
    from celerp.compliance.entries import NOT_CHECKED, ask

    broken = {("id_validator", "ph-tin"): "broken_handlers:raising",
              ("legal_fields", "zzPH"): "broken_handlers:misshapen",
              ("return_mapping", "2550Q"): "broken_handlers:RaisingMapping",
              ("return_mapping", "303"): "broken_handlers:BoxesRaise",
              ("return_exporter", "et-vat-m"): "broken_handlers:raising",
              ("invoice_serializer", "zz-peppol"): "broken_handlers:misshapen"}
    gen = admit(monkeypatch, *COUNTRY_MODULE.values(), handlers=broken)
    next(gen)
    try:
        caplog.set_level(logging.WARNING)
        # The entries reader turns every failure into Not checked and logs it without the value.
        assert ask("id_validator", "ph-tin", {}, None, "ph-tin", NUMBER) is NOT_CHECKED
        assert ask("legal_fields", "zzPH", {}, None, "contact", {"ph_rdo": "123"}) is NOT_CHECKED
        assert ask("return_mapping", "2550Q", {}, "types") is NOT_CHECKED
        logged = caplog.text
        for word in ("celerp_l10n_zzph", "0.1.0", "id_validator", "ph-tin", "legal_fields", "return_mapping"):
            assert word in logged, word
        assert NUMBER not in logged

        auth = await _zz_company(client, session)
        h = auth["headers"]

        # X1: the number saves and its row reads Not checked.
        cid = await contact(client, auth, "Buyer PH", "customer")
        rows = [{"scheme": "ph-tin", "number": NUMBER, "label": "TIN", "valid_from": None}]
        r = await client.patch(f"/crm/contacts/{cid}", headers=h, json={"fields_changed": {"tax_ids": {"new": rows}}})
        assert r.status_code == 200, r.text
        assert r.json()["tax_id_messages"] == ["Not checked"]
        state = (await client.get(f"/crm/contacts/{cid}", headers=h)).json()
        assert [row["number"] for row in state["tax_ids"]] == [NUMBER]

        # X2: the pack field saves and reads Not checked.
        r = await client.patch(f"/crm/contacts/{cid}", headers=h,
                               json={"fields_changed": {"attributes": {"new": {"ph_rdo": "123"}}}})
        assert r.status_code == 200, r.text
        assert r.json()["field_messages"] == {"ph_rdo": "Not checked"}
        assert (await client.get(f"/crm/contacts/{cid}", headers=h)).json()["attributes"]["ph_rdo"] == "123"

        # X3: types and periods fail: the list says which module could not list them.
        r = await client.get("/tax-returns", headers=h)
        assert r.status_code == 200, r.text
        assert "The compliance module zzPH compliance could not list return types" in r.json()["problems"]

        # X4: a failing profile serializer refuses that download naming the module; plain UBL stays.
        inv = await finalized(client, auth, await doc(client, auth, "invoice", [line(100.0)], contact_id=cid))
        r = await client.get(f"/docs/{inv['id']}/ubl", headers=h, params={"profile": "zz-peppol"})
        assert r.status_code == 409 and "zzPH compliance" in r.text, r.text
        r = await client.get(f"/docs/{inv['id']}/ubl", headers=h)
        assert r.status_code == 200 and r.content.startswith(b"<?xml"), r.text

        # X3 at prepare: boxes fail: refused naming the module, nothing recorded.
        es = await _zz_company(client, session, "zzES")
        r = await client.post(f"/tax-returns/303/{business_today(None).year - 1}-4T/prepare", headers=es["headers"])
        assert r.status_code == 409 and "zzES compliance" in r.text, r.text
        assert await _return_events(session, es["company_id"]) == 0

        # X4 at export: refused naming the module; the prepared return is unchanged and fileable.
        et = await _zz_company(client, session, "zzET")
        [period, *_] = [p["period"] for p in (await client.get("/tax-returns/et-vat-m/periods", headers=et["headers"])).json()["periods"]
                        if p["end"] < business_today(None).isoformat()]
        base = f"/tax-returns/et-vat-m/{period}"
        assert (await client.post(f"{base}/prepare", headers=et["headers"])).status_code == 200
        before = (await client.get(base, headers=et["headers"])).json()
        r = await client.get(f"{base}/export", headers=et["headers"])
        assert r.status_code == 409 and "zzET compliance" in r.text, r.text
        assert "Update or reinstall the module, then try again" in r.text, r.text
        after = (await client.get(base, headers=et["headers"])).json()
        assert after == before and after["status"] == "prepared" and after["fileable"] is True
    finally:
        gen.close()


def test_check_no_second_slot_memo():
    """(C) Only the shared keyed slot reader memoises on ``slots.get``: no other product file
    both reads a slot and keeps a module-level memo of what it built from it."""
    offenders = []
    for path in [*REPO.glob("celerp/**/*.py"), *REPO.glob("default_modules/*/*/**/*.py")]:
        rel = path.relative_to(REPO).as_posix()
        if "/tests/" in rel or rel in ("celerp/modules/keyed_slot.py", "celerp/modules/slots.py"):
            continue
        text = path.read_text(encoding="utf-8")
        reads_slot = re.search(r"\bslots\.get\(|from celerp\.modules\.slots import [^\n]*\bget\b", text)
        memo = re.search(r"^_memo\b|^\s*global _memo\b|@(functools\.)?(lru_)?cache\b[^\n]*\n\s*def [^\n]*\n(?:[^\n]*\n){0,6}?[^\n]*slots\.get\(", text, re.M)
        if reads_slot and memo:
            offenders.append(rel)
    assert offenders == [], offenders


@pytest.mark.parametrize("bad", [["303"], {"k": "303"}, 303, None], ids=["list", "dict", "int", "none"])
@pytest.mark.parametrize("field", ["key", "kind"])
def test_an_entry_whose_key_or_kind_is_not_a_name_is_skipped_and_named(field, bad):
    """The shared keyed slot reader skips an entry it cannot register and names it in ``problems``,
    so one module's malformed entry never stops the slot loading the others."""
    from celerp.modules import slots
    from celerp.modules.keyed_slot import KeyedSlot

    slot = KeyedSlot("tax_compliance", ["return_mapping"], {}, create=lambda h: h, problem=lambda *a: None, noun="entry")
    good = {"_module": "m1", "kind": "return_mapping", "key": "303", "handler": "json:dumps"}
    entry = {**good, "_module": "m2", field: bad}
    if bad is not None:
        slots.check("tax_compliance", entry)
    registry = slot._build((entry, good), {})
    assert registry.modules == {("return_mapping", "303"): ("m1", "m1")}, registry.modules
    assert [(p["module"], p[field]) for p in registry.problems] == [("m2", bad)], registry.problems
