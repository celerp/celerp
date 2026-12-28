# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""A company backup is checked as business data, not only as a file: numbers compare by
value however they are spelled, a restore whose records disagree with the history they
come from is refused, a preview holds only for the exact file it was made from, and who
made each change travels with the history without bringing any user account along."""

from __future__ import annotations

import hashlib
import json
import uuid
from collections import Counter
from pathlib import Path

import pytest

from ui.i18n import t, refusal_text
from sqlalchemy import text

from company_backup_support import (
    confirm,
    download,
    members,
    owner,
    read,
    restore,
    rezip,
    settle,
    snapshot,
    token,
)
from migration_support import auth, count, real_client, real_engine  # noqa: F401
from test_company_backup import (  # noqa: F401 (_bk_modules_running: autouse, every bundled module runs)
    _bk_modules_running,
    _bk_seed_portable,
    _r_alter_rows,
    _r_created,
    _r_env,
    _r_refused,
    _r_rows,
    _r_set_data,
    _r_source,
    _r_table_lines,
    _r_with_rows,
)


def _cb():
    from celerp.services import company_backup
    return company_backup


def _ref(user_id) -> str:
    return hashlib.sha256(f"celerp-backup-actor:{user_id}".encode()).hexdigest()


def _staged_file(tmp_path, upload_token: str):
    (path,) = (tmp_path / "company_backups" / "uploads").glob(f"*-{upload_token}.upload")
    return path


async def _ledger_events(engine, cid, n: int, actor) -> None:
    """n more events by ``actor``, and the records they produce."""
    async with engine.begin() as conn:
        for i in range(n):
            await conn.execute(text(
                "INSERT INTO ledger (company_id, entity_id, entity_type, event_type, data, actor_id, source, "
                "idempotency_key) VALUES (:c, :e, 'item', 'item.created', CAST(:d AS json), :u, 'api', :k)"),
                {"c": cid, "e": f"item:a{i}", "d": json.dumps({"name": f"event-{i}"}), "u": actor, "k": f"a-{i}"})
    await settle(engine, cid)


# ── Numbers compare by value ─────────────────────────────────────────────────

def test_row_digest_compares_numbers_by_value():
    """0.00, 0.0, 0 and -0.0 are one value; 1.10 and 1.1 are one value; 1.1 and 1.2 are not;
    text, booleans and null stay what they are."""
    cb = _cb()
    num = lambda s: "\x00" + s + "\x00"  # noqa: E731 - a number as _parse_row keeps it
    same = [({"a": num("0.00")}, {"a": num("0.0")}), ({"a": num("0.0")}, {"a": 0}),
            ({"a": num("-0.0")}, {"a": 0}), ({"a": [num("1.10")]}, {"a": [num("1.1")]}),
            ({"a": {"b": num("100.0")}}, {"a": {"b": 100}}), ({"a": num("1e2")}, {"a": 100})]
    for left, right in same:
        assert cb._row_digest(left) == cb._row_digest(right), (left, right)
    different = [({"a": num("1.1")}, {"a": num("1.2")}), ({"a": "1"}, {"a": 1}), ({"a": True}, {"a": 1}),
                 ({"a": None}, {"a": 0}), ({"a": num("12345678901234567890.1")}, {"a": num("12345678901234567890.2")})]
    for left, right in different:
        assert cb._row_digest(left) != cb._row_digest(right), (left, right)


async def test_rewritten_number_spelling_restores(real_engine, real_client, tmp_path, monkeypatch):
    """A backup whose numbers were rewritten without changing their value (100.00 written as
    100.0) restores, and the restored amounts are the source's."""
    _r_env(tmp_path, monkeypatch)
    _, cid, tok = await _r_source(real_engine)
    await _bk_seed_portable(real_engine, cid, "alpha-marker")
    data = await download(real_client, tok)
    assert b'"statement_balance": 100.00' in b"\n".join(_r_table_lines(data, "reconciliation_sessions"))
    rewritten = _r_with_rows(data, "reconciliation_sessions", lambda row: row)
    assert b'"statement_balance": 100.0,' in b"\n".join(_r_table_lines(rewritten, "reconciliation_sessions"))
    body = _r_created(await restore(real_client, tok, rewritten, mode="new_company"))
    (session,) = await _r_rows(real_engine, "reconciliation_sessions", uuid.UUID(body["company_id"]))
    assert str(session["statement_balance"]) in ("100.00", "100.0", "100")
    assert float(session["statement_balance"]) == 100


async def test_read_back_refusal_names_no_table(real_engine, real_client, tmp_path, monkeypatch):
    """A restore whose records do not read back as the backup holds them is refused in plain
    words, without naming a database table."""
    _r_env(tmp_path, monkeypatch)
    _, cid, tok = await _r_source(real_engine)
    data = await download(real_client, tok)
    before = await snapshot(real_engine)
    async with _r_alter_rows(real_engine):
        r = await restore(real_client, tok, data, mode="new_company")
    _r_refused(r)
    assert refusal_text(r.json()["detail"]) == t(_cb().MISMATCH)
    assert "projections" not in refusal_text(r.json()["detail"]) and "(" not in refusal_text(r.json()["detail"])
    assert await snapshot(real_engine) == before


# ── Records must agree with their history ────────────────────────────────────

async def test_record_disagreeing_with_history_is_restored_as_saved_and_named(
        real_engine, real_client, tmp_path, monkeypatch):
    """A record that no longer agrees with the events that produced it comes back as the copy
    saved it, and the restored company names it so its owner can check it."""
    _r_env(tmp_path, monkeypatch)
    _, cid, tok = await _r_source(real_engine)
    data = await download(real_client, tok)
    edited = _r_with_rows(data, "projections",
                          lambda row: {**row, "state": {**row["state"], "name": "edited total"}})
    body = _r_created(await restore(real_client, tok, edited, mode="new_company"))
    new = uuid.UUID(body["company_id"])
    rows = await _r_rows(real_engine, "projections", new)
    states = [json.loads(r["state"]) if isinstance(r["state"], str) else r["state"] for r in rows]
    assert states and all(state["name"] == "edited total" for state in states)
    restored = (await _settings_of(real_engine, new))["restored_backup"]
    assert restored["differing_count"] == len(rows) and "edited total" in restored["differing_records"]
    notices = [n["body"] for n in await _r_rows(real_engine, "notifications", new)]
    assert any("edited total" in said for said in notices), notices


async def test_a_copy_that_agrees_with_its_history_names_no_record(real_engine, real_client, tmp_path, monkeypatch):
    _r_env(tmp_path, monkeypatch)
    _, _, tok = await _r_source(real_engine)
    body = _r_created(await restore(real_client, tok, await download(real_client, tok), mode="new_company"))
    assert "differing_records" not in (await _settings_of(real_engine, body["company_id"]))["restored_backup"]


def _rules_of(data: bytes, rules) -> bytes:
    """The backup with its manifest's projection rules set to ``rules`` (None: unrecorded)."""
    parts = members(data)
    meta = json.loads(parts["manifest.json"])
    meta.pop("projection_semantics", None)
    if rules is not None:
        meta["projection_semantics"] = rules
    parts["manifest.json"] = json.dumps(meta).encode()
    return rezip(parts)


@pytest.mark.parametrize("older", ["unrecorded", "previous"])
async def test_a_backup_built_by_older_projection_rules_restores(real_engine, real_client, tmp_path,
                                                                  monkeypatch, older):
    """A backup whose records an older Celerp built by older projection rules (an item
    holding the old weight_g / origin_country preset keys, from before they folded onto
    weight and country of origin) restores, its records rebuilt by the running rules as an
    upgrade rebuilds them."""
    from celerp.services.dev_release_guard import PROJECTION_SEMANTICS
    from celerp_inventory import projections

    _r_env(tmp_path, monkeypatch)
    _, cid, tok = await _r_source(real_engine)
    with monkeypatch.context() as old_rules:
        # The records as the older rules built them: the old keys were not folded.
        old_rules.setattr(projections, "_fold_legacy_category_fields", lambda current, written: None)
        await _r_set_data(real_engine, cid, {"name": "Ruby", "attributes": {
            "weight_g": "2.5", "origin_country": "Sri Lanka"}})
        data = await download(real_client, tok)
    (built,) = await _r_rows(real_engine, "projections", cid)
    assert built["state"]["attributes"]["weight_g"] == "2.5"
    rules = None if older == "unrecorded" else PROJECTION_SEMANTICS - 1
    body = _r_created(await restore(real_client, tok, _rules_of(data, rules), mode="new_company"))
    (restored,) = await _r_rows(real_engine, "projections", uuid.UUID(body["company_id"]))
    state = restored["state"]
    assert (state["weight"], state["weight_unit"]) == (2.5, "gram")
    assert state["attributes"] == {"country_of_origin": "Sri Lanka"}


async def test_steps_after_the_tax_upgrade_of_a_restore_read_the_upgraded_company(real_engine, real_client,
                                                                                 tmp_path, monkeypatch):
    """A backup recorded before tax identity rows holds the company's single free-text tax id:
    the restore moves it to an identity row, and every step after that upgrade reads the company
    as upgraded, never as the backup held it."""
    from celerp.models.company import Company
    from celerp.services import company_backup

    _r_env(tmp_path, monkeypatch)
    _, cid, tok = await _r_source(real_engine)
    parts = members(_rules_of(await download(real_client, tok), None))
    meta = json.loads(parts["manifest.json"])
    settings = {k: v for k, v in meta["company"]["settings"].items() if k != "tax_ids"}
    meta["company"]["settings"] = {**settings, "tax_id": "TIN-OLD"}
    parts["manifest.json"] = json.dumps(meta).encode()
    seen, turn_off = [], company_backup._turn_off_shop_sync

    async def reading(session, company_id, actor_id):
        seen.append((await session.get(Company, company_id)).settings)
        await turn_off(session, company_id, actor_id)

    monkeypatch.setattr(company_backup, "_turn_off_shop_sync", reading)
    body = _r_created(await restore(real_client, tok, rezip(parts), mode="new_company"))
    async with real_engine.connect() as conn:
        stored = (await conn.execute(text("SELECT settings FROM companies WHERE id = CAST(:c AS uuid)"),
                                     {"c": body["company_id"]})).scalar_one()
    assert [row["number"] for row in stored["tax_ids"]] == ["TIN-OLD"] and "tax_id" not in stored
    assert [(s.get("tax_ids"), "tax_id" in s) for s in seen] == [(stored["tax_ids"], False)]


async def test_a_backup_holding_a_stale_lot_weight_restores_it_as_recorded(real_engine, real_client, tmp_path,
                                                                           monkeypatch):
    """A backup a released Celerp made under projection rules 3, holding a carat lot counted
    down to 1.5 that still records 2 carat, restores with the lot as its history records it:
    the rebuild infers no weight, and the lot's net weight reads 1.5 carat (units.item_net_weight)."""
    from celerp.services.units import DEFAULT_UNITS, build_unit_map, item_net_weight

    _r_env(tmp_path, monkeypatch)
    _, cid, tok = await _r_source(real_engine)
    await _r_set_data(real_engine, cid, {"name": "Ruby", "sell_by": "carat", "weight_unit": "carat",
                                         "quantity": 1.5, "weight": 2})
    data = await download(real_client, tok)
    body = _r_created(await restore(real_client, tok, _rules_of(data, 3), mode="new_company"))
    (restored,) = await _r_rows(real_engine, "projections", uuid.UUID(body["company_id"]))
    assert (restored["state"]["quantity"], restored["state"]["weight"]) == (1.5, 2)
    assert item_net_weight(restored["state"], build_unit_map(DEFAULT_UNITS)) == (1.5, "carat")


RELEASED = sorted((Path(__file__).parent / "fixtures" / "released_backups").glob("*/*.zip"))


def _totals(ledger: list[dict], records: list[dict]) -> tuple:
    """How many of each event a company's history holds, and each item's quantity."""
    items = sorted((r["entity_id"], r["state"].get("sku"), r["state"].get("quantity"))
                   for r in records if r["entity_type"] == "item")
    return Counter((e["entity_id"], e["event_type"]) for e in ledger), items


def _recorded_weights(records: list[dict], backup: list[dict]) -> dict:
    """Each item's (weight, weight unit), for every item the backup records a weight on."""
    weighed = {r["entity_id"] for r in backup if r["entity_type"] == "item" and r["state"].get("weight") is not None}
    return {r["entity_id"]: (r["state"].get("weight"), r["state"].get("weight_unit"))
            for r in records if r["entity_id"] in weighed}


@pytest.mark.parametrize("path", RELEASED, ids=lambda p: f"{p.parent.name}/{p.stem}")
async def test_a_backup_made_by_a_released_version_restores(real_engine, real_client, tmp_path,
                                                            monkeypatch, path):
    """Every demo company backup a released Celerp made (fixtures/released_backups/<version>/,
    captured from that release by capture.py there) restores at head as a new company with
    the history and item quantities it holds, and every weight an item records as recorded
    (a restore never replaces a recorded measurement with one it infers)."""
    import celerp
    from packaging.version import Version

    made_by = Version(path.parent.name)
    monkeypatch.setattr(celerp, "__version__", f"{made_by.major}.{made_by.minor}.{made_by.micro + 1}")
    _r_env(tmp_path, monkeypatch)
    _, _, tok = await _r_source(real_engine)
    data = path.read_bytes()
    ledger, records = ([json.loads(line) for line in _r_table_lines(data, table)]
                       for table in ("ledger", "projections"))
    held = _totals(ledger, records)
    body = _r_created(await restore(real_client, tok, data, mode="new_company"))
    cid = uuid.UUID(body["company_id"])
    restored = await _r_rows(real_engine, "projections", cid)
    assert _totals(await _r_rows(real_engine, "ledger", cid), restored) == held
    assert _recorded_weights(restored, records) == _recorded_weights(records, records)
    assert held[1], "a demo company holds items"


def _with_settings(data: bytes, **settings) -> bytes:
    """The backup with ``settings`` laid over its company settings."""
    parts = members(data)
    meta = json.loads(parts["manifest.json"])
    meta["company"]["settings"].update(settings)
    parts["manifest.json"] = json.dumps(meta).encode()
    return rezip(parts)


_OLD_TAXES = {"tax_id": "123456789",
              "taxes": [{"name": "VAT 7%", "rate": 7.0, "tax_type": "sales", "is_default": True, "description": ""}],
              "purchasing_taxes": [{"name": "WHT 3%", "rate": -3.0, "tax_type": "purchase", "is_default": False,
                                    "description": ""}]}


# The projection rules of the last build before tax codes: development builds ran rules 4 to 6
# without them, so a backup recorded under any of those holds the older shape.
_LAST_RULES_WITHOUT_TAX_CODES = 6


@pytest.mark.parametrize("rules", ["released", _LAST_RULES_WITHOUT_TAX_CODES])
async def test_a_released_backup_restores_with_its_taxes_upgraded(real_engine, real_client, tmp_path, monkeypatch,
                                                                  rules):
    """A backup a released Celerp made holds tax codes and the company's tax number in the shape
    that release kept; restored at head they go through the same upgrade the database migrations
    run (code ids, rate versions, a negative purchase rate as withholding, the tax number as an
    identity row). So does one a later build without tax codes recorded under its own projection
    rules. A backup this Celerp made is restored as it is, never upgraded again."""
    import celerp
    from packaging.version import Version

    path = next(p for p in RELEASED if p.stem == "blank")
    made_by = Version(path.parent.name)
    monkeypatch.setattr(celerp, "__version__", f"{made_by.major}.{made_by.minor}.{made_by.micro + 1}")
    _r_env(tmp_path, monkeypatch)
    _, source, tok = await _r_source(real_engine)
    backup = _with_settings(path.read_bytes(), **_OLD_TAXES)
    if rules != "released":
        backup = _rules_of(backup, rules)
    body = _r_created(await restore(real_client, tok, backup, mode="new_company"))
    settings = await _settings_of(real_engine, body["company_id"])
    assert [(c["name"], bool(c["id"]), c["versions"][-1]["rate"]) for c in settings["taxes"]] == [("VAT 7%", True, 7.0)]
    (wht,) = settings["purchasing_taxes"]
    assert (wht["category"], wht["versions"][-1]["rate"]) == ("withholding", 3.0)
    assert "tax_id" not in settings
    assert [row["number"] for row in settings["tax_ids"]] == ["123456789"]

    assert "upgrade_notice" not in await _settings_of(real_engine, source)
    copy = _r_created(await restore(real_client, tok, await download(real_client, tok), mode="new_company"))
    assert "upgrade_notice" not in await _settings_of(real_engine, copy["company_id"])


async def test_released_backup_restore_keeps_the_next_number(real_engine, real_client, tmp_path, monkeypatch):
    """A backup a released Celerp made holds each document counter as that release kept it
    (next, year, month, day). The database migration converts it to the per-period shape and keeps
    the next number; a company restore of the same backup numbers on from the same place."""
    import datetime as dt

    import celerp
    from celerp_docs import sequences
    from packaging.version import Version

    today = dt.date.today()
    # As v2.10.0 stores a counter that has numbered this month up to 0456 (sequences._first_free there).
    old = {"invoice": {"prefix": "INV", "pattern": "{PREFIX}-{YY}{MM}-{####}", "next": 457,
                       "year": today.year, "month": today.month, "day": today.day},
           "bill": {"prefix": "BILL", "pattern": "{PREFIX}-{####}", "next": 1000,
                    "year": today.year - 1, "month": 3, "day": 9}}
    path = next(p for p in RELEASED if p.stem == "blank")
    made_by = Version(path.parent.name)
    monkeypatch.setattr(celerp, "__version__", f"{made_by.major}.{made_by.minor}.{made_by.micro + 1}")
    _r_env(tmp_path, monkeypatch)
    _, _source, tok = await _r_source(real_engine)
    body = _r_created(await restore(real_client, tok, _with_settings(path.read_bytes(), sequences=old),
                                    mode="new_company"))
    restored = await _settings_of(real_engine, body["company_id"])

    migrated = {"sequences": sequences.convert_counters(old, today)}
    want = {c: sequences._first_free(migrated, c, ())[0] for c in old}
    got = {c: sequences._first_free(restored, c, ())[0] for c in old}
    assert got == want


async def test_a_released_demo_company_restored_numbers_on_from_its_counter(real_engine, real_client, tmp_path,
                                                                              monkeypatch):
    """The released consulting demo company numbered its bills up to BILL-2611-0004 and kept the
    next one, 5, in that release's counter shape. Restored at head as a new company, its next bill
    in that month is BILL-2611-0005, its counter held only in the per-period shape."""
    import datetime as dt

    import celerp
    from celerp_docs import sequences
    from packaging.version import Version

    path = next(p for p in RELEASED if p.stem == "consulting")
    made_by = Version(path.parent.name)
    held = json.loads(members(path.read_bytes())["manifest.json"])["company"]["settings"]["sequences"]["bill"]
    assert (held["next"], held["year"], held["month"]) == (5, 2026, 11), "the released counter this test reads"
    monkeypatch.setattr(celerp, "__version__", f"{made_by.major}.{made_by.minor}.{made_by.micro + 1}")
    _r_env(tmp_path, monkeypatch)
    _, _source, tok = await _r_source(real_engine)
    body = _r_created(await restore(real_client, tok, path.read_bytes(), mode="new_company"))
    restored = await _settings_of(real_engine, body["company_id"])
    assert sequences._first_free(restored, "bill", (), dt.date(2026, 11, 30))[0] == "BILL-2611-0005"
    assert not {"next", "year", "month", "day"} & set(restored["sequences"]["bill"])


async def _settings_of(engine, company_id) -> dict:
    async with engine.connect() as conn:
        return json.loads((await conn.execute(text("SELECT CAST(settings AS text) FROM companies WHERE id = CAST(:c AS uuid)"),
                                              {"c": str(company_id)})).scalar())


@pytest.mark.parametrize("rules", [-1, "3", True, 1.5, "PROJECTION_SEMANTICS + 1"])
async def test_a_backup_with_unreadable_or_newer_projection_rules_is_refused(
        real_engine, real_client, tmp_path, monkeypatch, rules):
    from celerp.services.dev_release_guard import PROJECTION_SEMANTICS

    _r_env(tmp_path, monkeypatch)
    _, cid, tok = await _r_source(real_engine)
    if rules == "PROJECTION_SEMANTICS + 1":
        rules = PROJECTION_SEMANTICS + 1
    before = await snapshot(real_engine)
    r = await restore(real_client, tok, _rules_of(await download(real_client, tok), rules), mode="new_company")
    _r_refused(r)
    assert await snapshot(real_engine) == before


@pytest.mark.parametrize("emptied", ["ledger", "projections"])
async def test_record_without_its_history_refused(real_engine, real_client, tmp_path, monkeypatch, emptied):
    """Records with no history behind them, or history with its records missing, are refused."""
    _r_env(tmp_path, monkeypatch)
    _, cid, tok = await _r_source(real_engine)
    data = await download(real_client, tok)
    parts = members(data)
    meta = json.loads(parts["manifest.json"])
    parts[f"tables/{emptied}.jsonl"] = b""
    meta["tables"][emptied].update(rows=0, sha256=hashlib.sha256(b"").hexdigest())
    parts["manifest.json"] = json.dumps(meta).encode()
    before = await snapshot(real_engine)
    r = await restore(real_client, tok, rezip(parts), mode="new_company")
    _r_refused(r)
    assert refusal_text(r.json()["detail"]) == t(_cb().DISAGREE)
    assert await snapshot(real_engine) == before


async def test_restored_records_keep_their_own_times(real_engine, real_client, tmp_path, monkeypatch):
    """Checking the records against their history leaves the restored records exactly as
    the backup holds them, times and versions included."""
    _r_env(tmp_path, monkeypatch)
    _, cid, tok = await _r_source(real_engine)
    data = await download(real_client, tok)
    body = _r_created(await restore(real_client, tok, data, mode="new_company"))
    (source,) = await _r_rows(real_engine, "projections", cid)
    (restored,) = await _r_rows(real_engine, "projections", uuid.UUID(body["company_id"]))
    for column in ("created_at", "updated_at", "version", "state"):
        if column == "state":
            assert set(restored[column]) == set(source[column])
        else:
            assert restored[column] == source[column], column


# ── A preview holds for the exact file ───────────────────────────────────────

async def test_file_replaced_after_preview_is_stale(real_engine, real_client, tmp_path, monkeypatch):
    """Confirming a preview after its uploaded file was replaced by different bytes of the
    same backup writes nothing and asks for a fresh preview."""
    _r_env(tmp_path, monkeypatch)
    _, cid, tok = await _r_source(real_engine)
    data = await download(real_client, tok)
    preview = await read(real_client, tok, data, mode="new_company")
    assert preview.status_code == 200, preview.text
    staged = _staged_file(tmp_path, preview.json()["upload_token"])
    staged.write_bytes(_r_with_rows(data, "ledger", lambda row: row))
    before = await snapshot(real_engine)
    r = await real_client.post("/company-backups/restore", json=confirm(preview, "new_company"), headers=auth(tok))
    assert r.status_code == 409, r.text
    assert r.json()["code"] == "stale_preview"
    assert await snapshot(real_engine) == before


async def test_same_backup_with_different_contents_refused(real_engine, real_client, tmp_path, monkeypatch):
    """Once a backup is restored, a file carrying the same backup but different contents is
    refused rather than treated as that backup; the original file still opens the company."""
    _r_env(tmp_path, monkeypatch)
    _, cid, tok = await _r_source(real_engine)
    data = await download(real_client, tok)
    first = _r_created(await restore(real_client, tok, data, mode="new_company"))
    changed = _r_with_rows(data, "ledger", lambda row: {**row, "data": {**row["data"], "name": "other"}})
    before = await snapshot(real_engine)
    r = await read(real_client, tok, changed, mode="new_company")
    assert r.status_code == 409, r.text
    assert refusal_text(r.json()["detail"]) == t(_cb().CHANGED_COPY)
    assert await snapshot(real_engine) == before
    again = await restore(real_client, tok, data, mode="new_company")
    assert again.status_code == 200, again.text
    assert (again.json()["company_id"], again.json()["outcome"]) == (first["company_id"], "opened_existing")


async def test_company_restored_before_file_hash_kept_still_opens(real_engine, real_client, tmp_path, monkeypatch):
    """A company restored before the file's hash was kept is found again by its backup, so
    restoring that backup again opens it instead of making a copy."""
    _r_env(tmp_path, monkeypatch)
    _, cid, tok = await _r_source(real_engine)
    data = await download(real_client, tok)
    first = _r_created(await restore(real_client, tok, data, mode="new_company"))
    async with real_engine.begin() as conn:
        await conn.execute(text(
            "UPDATE companies SET settings = CAST(CAST(settings AS jsonb) #- '{restored_backup,sha256}' AS json) "
            "WHERE id = :c"), {"c": uuid.UUID(first["company_id"])})
    again = await restore(real_client, tok, _r_with_rows(data, "ledger", lambda row: row), mode="new_company")
    assert again.status_code == 200, again.text
    assert (again.json()["company_id"], again.json()["outcome"]) == (first["company_id"], "opened_existing")


async def test_restored_company_records_file_hash(real_engine, real_client, tmp_path, monkeypatch):
    _r_env(tmp_path, monkeypatch)
    _, cid, tok = await _r_source(real_engine)
    data = await download(real_client, tok)
    body = _r_created(await restore(real_client, tok, data, mode="new_company"))
    async with real_engine.connect() as conn:
        kept = (await conn.execute(text(
            "SELECT settings -> 'restored_backup' ->> 'sha256' FROM companies WHERE id = :c"),
            {"c": uuid.UUID(body["company_id"])})).scalar()
    assert kept == hashlib.sha256(data).hexdigest()


# ── Who made each change ─────────────────────────────────────────────────────

async def test_backup_carries_author_label_for_every_event(real_engine, real_client, tmp_path, monkeypatch):
    """Every event with an author carries that author's name and a one-way reference to
    their account, never the account's id, email or password."""
    _r_env(tmp_path, monkeypatch)
    user, cid, tok = await _r_source(real_engine)
    await _ledger_events(real_engine, cid, 146, user)
    data = await download(real_client, tok)
    rows = [json.loads(line) for line in _r_table_lines(data, "ledger")]
    assert len(rows) == 147
    for row in rows:
        assert row["actor_id"] is None
        assert row["metadata"]["backup_actor"] == {"name": "Owner", "user_ref": _ref(user)}
    body = b"".join(members(data).values())
    assert str(user).encode() not in body


async def test_same_company_restore_relinks_exact_authors(real_engine, real_client, tmp_path, monkeypatch):
    """A Settings restore of the same company links each event back to the exact user who
    made it, and gives no one a membership because they appear in the history."""
    _r_env(tmp_path, monkeypatch)
    user, cid, tok = await _r_source(real_engine)
    clerk = await owner(real_engine, email="clerk@example.com", name="Clerk")
    await _ledger_events(real_engine, cid, 2, clerk)
    data = await download(real_client, tok)
    body = _r_created(await restore(real_client, tok, data))
    new = uuid.UUID(body["company_id"])
    actors = sorted(str(row["actor_id"]) for row in await _r_rows(real_engine, "ledger", new))
    assert actors == sorted([str(user), str(clerk), str(clerk)])
    assert await count(real_engine, "user_companies", "company_id = :c AND user_id = :u", c=new, u=clerk) == 0


async def test_other_company_restore_keeps_names_without_linking_users(real_engine, real_client, tmp_path,
                                                                       monkeypatch):
    """Restored as a separate company, history links to no user, and the activity list shows
    each author's name marked as coming from a backup."""
    _r_env(tmp_path, monkeypatch)
    user, cid, tok = await _r_source(real_engine)
    data = await download(real_client, tok)
    body = _r_created(await restore(real_client, tok, data, mode="new_company"))
    new = uuid.UUID(body["company_id"])
    assert [row["actor_id"] for row in await _r_rows(real_engine, "ledger", new)] == [None]
    new_tok = await token(real_engine, user, new)
    r = await real_client.get("/ledger", params={"resolve": "true"}, headers=auth(new_tok))
    assert r.status_code == 200, r.text
    (item,) = r.json()["items"]
    assert (item["actor_name"], item["actor_historical"]) == ("Owner", True)


async def test_same_name_never_links_an_author(real_engine, real_client, tmp_path, monkeypatch):
    """Another user with the author's name, here or elsewhere, is never linked to the history."""
    _r_env(tmp_path, monkeypatch)
    user, cid, tok = await _r_source(real_engine)
    namesake = await owner(real_engine, email="namesake@example.com", name="Owner")
    data = await download(real_client, tok)
    body = _r_created(await restore(real_client, tok, data, mode="new_company"))
    rows = await _r_rows(real_engine, "ledger", uuid.UUID(body["company_id"]))
    assert [row["actor_id"] for row in rows] == [None]
    assert str(namesake) not in json.dumps(rows)


async def test_author_unknown_here_keeps_readable_label(real_engine, real_client, tmp_path, monkeypatch):
    """An author who is not a user of this installation is left unlinked, with their name kept."""
    _r_env(tmp_path, monkeypatch)
    user, cid, tok = await _r_source(real_engine)
    data = await download(real_client, tok)
    elsewhere = _r_with_rows(data, "ledger", lambda row: {**row, "metadata": {
        "backup_actor": {"name": "Former clerk", "user_ref": _ref(uuid.uuid4())}}})
    body = _r_created(await restore(real_client, tok, elsewhere))
    (row,) = await _r_rows(real_engine, "ledger", uuid.UUID(body["company_id"]))
    assert row["actor_id"] is None
    assert row["metadata"]["backup_actor"]["name"] == "Former clerk"


async def test_backup_of_restored_company_keeps_author_labels(real_engine, real_client, tmp_path, monkeypatch):
    """Backing up a company restored from another backup carries the original authors on."""
    _r_env(tmp_path, monkeypatch)
    user, cid, tok = await _r_source(real_engine)
    data = await download(real_client, tok)
    body = _r_created(await restore(real_client, tok, data, mode="new_company"))
    again = await download(real_client, await token(real_engine, user, uuid.UUID(body["company_id"])))
    (row,) = [json.loads(line) for line in _r_table_lines(again, "ledger")]
    assert row["metadata"]["backup_actor"] == {"name": "Owner", "user_ref": _ref(user)}


def test_actor_label_marks_names_from_a_backup():
    from ui.components.activity import actor_label
    assert actor_label({"actor_name": "Owner"}) == "Owner"
    assert actor_label({"actor_name": "Owner", "actor_historical": True}) == "Owner (from a company copy)"
    assert actor_label({"actor_name": str(uuid.uuid4())}) == "--"
    assert actor_label({}) == "--"
