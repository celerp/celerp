# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""The boot-time chart backfill reaches every company that needs a chart, active or
deactivated, and skips only a company staged for a migration, which it recognises by
the migration service's own staging predicate, never by the company being inactive."""

from __future__ import annotations

import importlib
import uuid
from pathlib import Path

from sqlalchemy import select, text

from migration_support import (
    OWNER_EMAIL,
    auth,
    creator_run,
    finalize_run,
    maker,
    migration_env,  # noqa: F401 - fixture
    real_client,  # noqa: F401 - fixture
    real_engine,  # noqa: F401 - fixture
    staged_run,
)


async def _owner(s):
    from celerp.models.company import User

    user = User(email=OWNER_EMAIL, name="Owner", is_install_owner=True)
    s.add(user)
    await s.flush()
    return user


async def _plain_company(s, name: str, *, active: bool):
    """An ordinary company with no chart, as one created before accounting was enabled."""
    from celerp.models.company import Company

    company = Company(name=name, slug=f"{name.lower().replace(' ', '-')}-{uuid.uuid4().hex[:6]}",
                      settings={}, is_active=active)
    s.add(company)
    await s.flush()
    return company


async def _backfill(engine) -> set:
    """Run the hook as startup does and return the companies that now hold a chart."""
    from celerp_accounting.models import Account
    from celerp_accounting.routes import backfill_chart_of_accounts_hook

    async with maker(engine)() as s:
        await backfill_chart_of_accounts_hook(session=s)
        await s.commit()
        return set((await s.execute(select(Account.company_id).distinct())).scalars())


async def _staged(engine, company_id) -> bool:
    from celerp.services import migrations

    async with maker(engine)() as s:
        return await migrations.is_company_migration_staged(s, company_id)


async def test_backfill_active_company_without_chart(real_engine):
    """An ordinary active company with no chart is seeded, and is not staged."""
    async with maker(real_engine)() as s:
        company = await _plain_company(s, "Active Co", active=True)
        await s.commit()
    assert await _staged(real_engine, company.id) is False
    assert company.id in await _backfill(real_engine)


async def test_backfill_inactive_company_without_chart(real_engine):
    """An ordinary deactivated company with no chart is seeded, so it works when reactivated."""
    async with maker(real_engine)() as s:
        company = await _plain_company(s, "Paused Co", active=False)
        await s.commit()
    assert await _staged(real_engine, company.id) is False
    assert company.id in await _backfill(real_engine)


async def test_backfill_skips_migration_staged_company(real_engine):
    """A company staged for a migration is never seeded: its chart comes from the imported books."""
    from celerp.services import provisioning

    async with maker(real_engine)() as s:
        staged = await provisioning.provision_migration_company(s, owner=await _owner(s), company_name="Staged Co")
        paused = await _plain_company(s, "Paused Co", active=False)
        await s.commit()
    assert await _staged(real_engine, staged.id) is True
    seeded = await _backfill(real_engine)
    assert staged.id not in seeded
    assert paused.id in seeded


async def test_inactive_company_without_staged_run_is_not_staged(real_engine):
    """Being inactive does not make a company staged; only the migration's own state does."""
    from celerp.services import provisioning

    async with maker(real_engine)() as s:
        owner = await _owner(s)
        paused = await _plain_company(s, "Paused Co", active=False)
        await s.commit()  # its own transaction, as every company is created
    async with maker(real_engine)() as s:
        staged = await provisioning.provision_migration_company(s, owner=owner, company_name="Staged Co")
        await s.commit()
    assert await _staged(real_engine, paused.id) is False
    assert await _staged(real_engine, staged.id) is True


async def test_backfill_uses_the_migration_staging_predicate(real_engine, monkeypatch):
    """The hook asks the migration service's staging predicate about every chartless company
    and skips exactly the companies it names, whatever their active flag says."""
    from celerp.services import migrations

    async with maker(real_engine)() as s:
        active = await _plain_company(s, "Active Co", active=True)
        paused = await _plain_company(s, "Paused Co", active=False)
        held = await _plain_company(s, "Held Co", active=True)
        await s.commit()

    asked = []

    async def predicate(session, company_id):
        asked.append(company_id)
        return company_id == held.id

    monkeypatch.setattr(migrations, "is_company_migration_staged", predicate)
    seeded = await _backfill(real_engine)
    assert {active.id, paused.id, held.id} <= set(asked)
    assert active.id in seeded and paused.id in seeded
    assert held.id not in seeded


async def test_finalized_company_not_classified_staged(real_engine, migration_env):
    """A migration company is staged until its run is finalized, and normal afterwards."""
    from celerp.services import migrations

    run_id, company_id, _ = await staged_run(real_engine)
    assert await _staged(real_engine, company_id) is True
    await migrations.run_migration(run_id)
    assert await _staged(real_engine, company_id) is True
    async with maker(real_engine)() as s:
        await finalize_run(s, await creator_run(s, run_id))
    assert await _staged(real_engine, company_id) is False


async def test_backfilled_inactive_company_reactivated_accounting_works(real_client, real_engine):
    """A company deactivated before accounting reached it is backfilled at startup, and
    once reactivated its owner can post to the ledger."""
    r = await real_client.post("/auth/register", json={
        "company_name": "Paused Co", "email": "paused@example.com", "name": "Admin", "password": "validpass1"})
    assert r.status_code == 200, r.text
    from celerp.services.auth import decode_access_token

    token = r.json()["access_token"]
    headers = auth(token)
    company_id = uuid.UUID(str(decode_access_token(token)["company_id"]))

    # The company as it stood before accounting was enabled: no chart, no bank account.
    for table in ("bank_accounts", "accounts"):
        async with real_engine.begin() as conn:
            await conn.execute(text(f"DELETE FROM {table} WHERE company_id = :c"), {"c": str(company_id)})

    r = await real_client.delete("/companies/me", headers=headers)
    assert r.status_code == 200, r.text
    assert company_id in await _backfill(real_engine)

    r = await real_client.post("/companies/me/reactivate", headers=headers)
    assert r.status_code == 200, r.text
    r = await real_client.post("/accounting/journal-entries", headers=headers, json={
        "ts": "2026-01-15", "memo": "Adjustment", "idempotency_token": uuid.uuid4().hex,
        "entries": [{"account": "1111", "debit": 80.0, "credit": 0},
                    {"account": "4100", "debit": 0, "credit": 80.0}],
    })
    assert r.status_code == 200, r.text



# ── Every on_modules_ready backfill ──────────────────────────────────────────

PHONE = "+66 2 123 4567"


async def _drop_chart(s, company_id) -> None:
    from celerp.services.company_lock import lock_company

    await lock_company(s, company_id)  # as every chart writer, the company first
    for table in ("bank_accounts", "accounts"):
        await s.execute(text(f"DELETE FROM {table} WHERE company_id = :c"), {"c": str(company_id)})


async def _has_chart(s, company_id) -> bool:
    from celerp_accounting.models import Account

    return await s.scalar(select(Account.id).where(Account.company_id == company_id).limit(1)) is not None


async def _drop_work_centers(s, company_id) -> None:
    await s.execute(text("DELETE FROM work_centers WHERE company_id = :c"), {"c": str(company_id)})


async def _has_default_work_center(s, company_id) -> bool:
    from celerp.models.company import WorkCenter

    return await s.scalar(select(WorkCenter.id).where(
        WorkCenter.company_id == company_id, WorkCenter.is_default.is_(True)).limit(1)) is not None


async def _self_contact_without_phone(s, company_id) -> None:
    """A self-contact missing the phone the company's settings hold."""
    from celerp.events.engine import emit_event
    from celerp.services.company_lock import locked_company

    sid = f"contact:{uuid.uuid4()}"
    await emit_event(s, company_id=company_id, entity_id=sid, entity_type="contact",
                     event_type="crm.contact.created", data={"name": "Own Co", "contact_type": "both"},
                     actor_id=None, location_id=None, source="test",
                     idempotency_key=f"test:self:{company_id}", metadata_={})
    company = await locked_company(s, company_id)
    company.settings = {**(company.settings or {}), "self_contact_id": sid, "phone": PHONE}


async def _self_contact_has_phone(s, company_id) -> bool:
    from celerp.models.company import Company
    from celerp.models.projections import Projection

    sid = ((await s.get(Company, company_id)).settings or {})["self_contact_id"]
    return (await s.get(Projection, {"company_id": company_id, "entity_id": sid})).state.get("phone") == PHONE


async def _legacy_import(s, company_id) -> None:
    """An earlier import that nothing depends on, with the one-time move not yet run."""
    from celerp.events.engine import emit_event
    from celerp.migrations._data_reconcile import set_meta
    from celerp_docs.received_legacy import LEGACY_RECEIVED_KEY

    await emit_event(s, company_id=company_id, entity_id=f"doc:{uuid.uuid4().hex}", entity_type="doc",
                     event_type="doc.shared_import",
                     data={"doc_type": "invoice", "ref_id": "OLD-1", "company_name": "Old Sender",
                           "total": 50.0, "line_items": []},
                     actor_id=None, location_id=None, source="share_import",
                     idempotency_key=f"share:{uuid.uuid4().hex}:{company_id}", metadata_={})
    conn = await s.connection()
    await conn.run_sync(lambda c: set_meta(c, LEGACY_RECEIVED_KEY, ""))


async def _legacy_import_moved(s, company_id) -> bool:
    from celerp.models.ledger import LedgerEntry

    return await s.scalar(select(LedgerEntry.id).where(
        LedgerEntry.company_id == company_id, LedgerEntry.event_type == "doc.shared_import").limit(1)) is None


async def _receipt_without_its_record(s, company_id) -> None:
    """A draft bill with goods in, as an earlier release left it: no record of what the receipt found."""
    from celerp.events.engine import emit_event
    from celerp.migrations._data_reconcile import set_meta
    from celerp.models.projections import Projection
    from celerp_docs.legacy_receipts import LEGACY_RECEIPTS_KEY

    from celerp.models.company import Location

    location = Location(id=uuid.uuid4(), company_id=company_id, name="Main", type="warehouse", is_default=True)
    s.add(location)
    await s.flush()
    bill = f"doc:{uuid.uuid4().hex}"
    for event_type, data in (("doc.created", {"doc_type": "bill", "total": 0.0, "line_items": []}),
                             ("doc.received", {"received_items": [], "location_id": str(location.id)})):
        await emit_event(s, company_id=company_id, entity_id=bill, entity_type="doc", event_type=event_type,
                         data=data, actor_id=None, location_id=None, source="test",
                         idempotency_key=f"test:{event_type}:{bill}", metadata_={})
    row = await s.get(Projection, {"company_id": company_id, "entity_id": bill})
    row.state = {k: v for k, v in row.state.items() if k != "pre_receipt_status"}
    conn = await s.connection()
    await conn.run_sync(lambda c: set_meta(c, LEGACY_RECEIPTS_KEY, ""))


async def _receipt_recorded(s, company_id) -> bool:
    from celerp.models.projections import Projection

    rows = (await s.execute(select(Projection.state).where(
        Projection.company_id == company_id, Projection.entity_type == "doc"))).scalars().all()
    return any(state.get("pre_receipt_status") == "draft" for state in rows)


async def _run_issued_by_older_release(s, company_id) -> None:
    """A production run open from an older release, which issued materials without their value."""
    from celerp.events.engine import emit_event

    order = f"mfg:{uuid.uuid4().hex}"
    for event_type, data in (("mfg.order.created", {"description": "Run", "inputs": [], "outputs": []}),
                             ("mfg.order.started", {}),
                             ("mfg.order.issued", {"items": [], "issued_by": None})):
        await emit_event(s, company_id=company_id, entity_id=order, entity_type="mfg_order", event_type=event_type,
                         data=data, actor_id=None, location_id=None, source="test",
                         idempotency_key=f"test:{event_type}:{order}", metadata_={})


async def _run_settled(s, company_id) -> bool:
    from celerp.models.projections import Projection

    rows = (await s.execute(select(Projection.state).where(
        Projection.company_id == company_id, Projection.entity_type == "mfg_order"))).scalars().all()
    return bool(rows) and not any(state.get("wip_untracked") for state in rows)


async def _delivered_lot_without_its_product(s, company_id) -> None:
    """Goods a migration recorded an invoice delivering, as an earlier release left them: a sold
    lot of a product that names no product."""
    from celerp.events.engine import emit_event

    product, lot = f"item:{uuid.uuid4()}", f"item:{uuid.uuid4()}"
    for entity_id, event_type, data, metadata, source in (
            (product, "item.created", {"sku": "P", "name": "P", "quantity": 0}, {}, "test"),
            (lot, "item.created", {"sku": "P", "name": "P", "quantity": 1}, {"parent_id": product}, "migration"),
            (lot, "item.fulfilled", {"source_doc_id": f"doc:{uuid.uuid4()}", "quantity_fulfilled": 1,
                                     "fulfilled_by": "migration"}, {}, "migration")):
        await emit_event(s, company_id=company_id, entity_id=entity_id, entity_type="item", event_type=event_type,
                         data=data, actor_id=None, location_id=None, source=source,
                         idempotency_key=f"test:{event_type}:{entity_id}", metadata_=metadata)


async def _delivered_lot_linked(s, company_id) -> bool:
    from celerp.models.ledger import LedgerEntry
    from celerp.models.projections import Projection

    lots = (await s.execute(select(LedgerEntry.entity_id).where(
        LedgerEntry.company_id == company_id, LedgerEntry.event_type == "item.fulfilled"))).scalars().all()
    rows = (await s.execute(select(Projection.state).where(
        Projection.company_id == company_id, Projection.entity_id.in_(lots)))).scalars().all()
    return bool(rows) and all(state.get("catalog_item_id") for state in rows)


async def _bill_imported_by_earlier_release(s, company_id) -> None:
    """An imported bill as an earlier release left it: its import booked it again on top of
    the opening balances. The two accounts it posted to are removed again afterwards when the
    company did not hold them, so the company's chart is as it was."""
    from celerp.events.engine import emit_event
    from celerp.services import auto_je
    from celerp.services.journal_accounts import add_account, lock_accounts

    accounts = {"5100": ("Cost of goods sold", "expense"), "2110": ("Accounts payable", "liability")}
    added = sorted(set(accounts) - set(await lock_accounts(s, company_id, set(accounts)) or {}))
    for code in added:
        await add_account(s, company_id, code, *accounts[code])
    bill = f"doc:{uuid.uuid4().hex}"
    await emit_event(s, company_id=company_id, entity_id=bill, entity_type="doc", event_type="doc.created",
                     data={"doc_type": "bill", "status": "awaiting_payment", "total": 10.0, "line_items": [
                         {"description": "Service", "quantity": 1, "unit_price": 10.0}]},
                     actor_id=None, location_id=None, source="test", idempotency_key=f"test:doc.created:{bill}",
                     metadata_={auto_je.IMPORTED_SNAPSHOT: True})
    await auto_je._emit_auto_posted_je(
        s, company_id=company_id, user_id=None, je_id=f"je:auto:{bill}:bill", record_id=bill,
        idem_create=auto_je.je_idempotency_key(bill, "po.converted_to_bill:0", "c"),
        idem_posted=auto_je.je_idempotency_key(bill, "po.converted_to_bill:0", "p"),
        memo="Imported bill", ts="2026-01-01",
        entries=[{"account": "5100", "debit": 10.0, "credit": 0.0}, {"account": "2110", "debit": 0.0, "credit": 10.0}],
        metadata_={"trigger": "doc.converted_to_bill", "doc_id": bill})
    if added:
        await s.execute(text("DELETE FROM accounts WHERE company_id = :c AND code = ANY(:codes)"),
                        {"c": str(company_id), "codes": added})


async def _imported_bill_corrected(s, company_id) -> bool:
    from celerp.models.projections import Projection

    rows = (await s.execute(select(Projection.state).where(
        Projection.company_id == company_id, Projection.entity_type == "journal_entry",
        Projection.entity_id.like("je:auto:doc:%:bill")))).scalars().all()
    return bool(rows) and all(state.get("status") == "void" for state in rows)


async def _credit_note_issued_by_earlier_release(s, company_id) -> None:
    """A credit note as an earlier release left it: it took its amount off the invoice's
    balance, recorded nothing on itself and posted no entry."""
    from celerp.events.engine import emit_event

    inv, cn = f"doc:{uuid.uuid4().hex}", f"doc:{uuid.uuid4().hex}"
    line = [{"description": "Service", "quantity": 1, "unit_price": 80.0, "line_total": 80.0}]
    for entity_id, data in (
            (inv, {"doc_type": "invoice", "status": "final", "total": 80.0, "subtotal": 80.0, "amount_paid": 0.0,
                   "amount_outstanding": 80.0, "line_items": line}),
            (cn, {"doc_type": "credit_note", "status": "final", "total": 40.0, "subtotal": 40.0,
                  "amount_paid": 0.0, "amount_outstanding": 40.0, "original_doc_id": inv,
                  "issue_date": "2026-01-01", "line_items": [{**line[0], "unit_price": 40.0, "line_total": 40.0}]})):
        await emit_event(s, company_id=company_id, entity_id=entity_id, entity_type="doc", event_type="doc.created",
                         data=data, actor_id=None, location_id=None, source="test",
                         idempotency_key=f"test:doc.created:{entity_id}", metadata_={})
    await emit_event(s, company_id=company_id, entity_id=inv, entity_type="doc", event_type="doc.updated",
                     data={"fields_changed": {"amount_outstanding": {"old": 80.0, "new": 40.0}}},
                     actor_id=None, location_id=None, source="test", idempotency_key=f"test:legacy-credit:{cn}",
                     metadata_={"source_credit_note": cn})


async def _credit_note_settled(s, company_id) -> bool:
    from celerp.models.projections import Projection

    rows = (await s.execute(select(Projection.state).where(
        Projection.company_id == company_id, Projection.entity_type == "doc"))).scalars().all()
    notes = [state for state in rows if state.get("doc_type") == "credit_note"]
    return bool(notes) and all(float(state.get("credited") or 0) == 40.0 for state in notes)


async def _shipping_doc_issued_by_earlier_release(s, company_id) -> None:
    """An issued shipping document as an earlier release stored it: its line links an item
    with customs codes but carries none itself."""
    from celerp.events.engine import emit_event

    item, ship = f"item:{uuid.uuid4().hex}", f"list:{uuid.uuid4().hex}"
    for entity_id, entity_type, data in (
            (item, "item", {"sku": f"CF-{item[-6:]}", "name": "Teak bowl", "quantity": 5.0, "sell_by": "piece",
                            "hs_code": "4419", "country_of_origin": "TH"}),
            (ship, "list", {"list_type": "shipping_doc", "status": "finalized", "contact_name": "Buyer",
                            "line_items": [{"name": "Teak bowl", "quantity": 1, "item_id": item}]})):
        await emit_event(s, company_id=company_id, entity_id=entity_id, entity_type=entity_type,
                         event_type=f"{entity_type}.created", data=data, actor_id=None, location_id=None,
                         source="test", idempotency_key=f"test:{entity_type}.created:{entity_id}", metadata_={})


async def _shipping_doc_codes_saved(s, company_id) -> bool:
    from celerp.models.projections import Projection

    rows = (await s.execute(select(Projection.state).where(
        Projection.company_id == company_id, Projection.entity_type == "list"))).scalars().all()
    lines = [li for state in rows for li in state.get("line_items") or []]
    return bool(lines) and all(li.get("hs_code") == "4419" for li in lines)


async def _template_from_earlier_release(s, company_id) -> None:
    """A subscription template as an earlier release stored it: a next run date, no schedule."""
    from celerp.events.engine import emit_event

    tid = f"doc:{uuid.uuid4().hex}"
    await emit_event(s, company_id=company_id, entity_id=tid, entity_type="doc", event_type="doc.created",
                     data={"doc_type": "subscription_invoice", "status": "active", "frequency": "monthly",
                           "start_date": "2026-01-01", "next_run_date": "2026-03-01", "generated_doc_ids": [],
                           "line_items": [{"name": "Plan", "quantity": 1, "unit_price": 10}]},
                     actor_id=None, location_id=None, source="test", idempotency_key=f"test:doc.created:{tid}",
                     metadata_={})


async def _template_on_a_schedule(s, company_id) -> bool:
    from celerp.models.projections import Projection

    rows = (await s.execute(select(Projection.state).where(
        Projection.company_id == company_id, Projection.entity_type == "doc"))).scalars().all()
    templates = [st for st in rows if st.get("doc_type") == "subscription_invoice"]
    return bool(templates) and all(st.get("anchor_date") == "2026-03-01" for st in templates)


async def _carat_item_with_a_stale_weight(s, company_id) -> None:
    """A carat-sold item as an earlier release stored it, with a weight a sale left behind its
    quantity (a stale number in the sell unit), and the repair's once-per-database marker cleared, as on a database that never ran it."""
    from celerp.events.engine import emit_event
    from celerp.migrations._data_reconcile import get_meta
    from celerp.models.projections import Projection
    from celerp_inventory.weight_unit_repair import WEIGHT_UNIT_REPAIR_KEY

    item = f"item:{uuid.uuid4().hex}"
    await emit_event(s, company_id=company_id, entity_id=item, entity_type="item", event_type="item.created",
                     data={"sku": f"WU-{item[-6:]}", "name": "Ruby", "quantity": 12.0, "sell_by": "carat"},
                     actor_id=None, location_id=None, source="test", idempotency_key=f"test:item.created:{item}",
                     metadata_={})
    row = await s.get(Projection, (company_id, item))
    row.state = {**row.state, "weight": 2.4, "weight_unit": "carat"}
    conn = await s.connection()
    await conn.run_sync(lambda c: get_meta(c, WEIGHT_UNIT_REPAIR_KEY))  # creates the table on a fresh database
    await s.execute(text("DELETE FROM instance_meta WHERE key = :k"), {"k": WEIGHT_UNIT_REPAIR_KEY})


async def _carat_items_store_carats(s, company_id) -> bool:
    from celerp.models.projections import Projection

    rows = (await s.execute(select(Projection.state).where(
        Projection.company_id == company_id, Projection.entity_type == "item"))).scalars().all()
    carats = [st for st in rows if st.get("sell_by") == "carat"]
    return bool(carats) and all((st.get("weight_unit"), st.get("weight")) == ("carat", st.get("quantity"))
                                for st in carats)


# Each backfill, with what makes a company need it and whether the backfill reached it.
LIFECYCLE_BACKFILLS = {
    "celerp_accounting.routes:backfill_chart_of_accounts_hook": (_drop_chart, _has_chart),
    "celerp_manufacturing.routes:backfill_default_work_center_hook": (_drop_work_centers, _has_default_work_center),
    "celerp_contacts.migrations:backfill_self_contacts_hook": (_self_contact_without_phone, _self_contact_has_phone),
    "celerp_docs.received_legacy:move_legacy_imports_hook": (_legacy_import, _legacy_import_moved),
    "celerp_docs.legacy_receipts:record_legacy_receipts_hook": (_receipt_without_its_record, _receipt_recorded),
    "celerp_manufacturing.routes:settle_open_runs_hook": (_run_issued_by_older_release, _run_settled),
    "celerp_docs.historical_lots:link_historical_lots_hook": (_delivered_lot_without_its_product, _delivered_lot_linked),
    "celerp_docs.imported_cutover:imported_cutover_hook": (_bill_imported_by_earlier_release, _imported_bill_corrected),
    "celerp_docs.legacy_credit_notes:legacy_credit_notes_hook": (_credit_note_issued_by_earlier_release,
                                                                 _credit_note_settled),
    "celerp_docs.customs_freeze:customs_freeze_hook": (_shipping_doc_issued_by_earlier_release,
                                                       _shipping_doc_codes_saved),
    "celerp_subscriptions.migration:migrate_schedules_hook": (_template_from_earlier_release,
                                                              _template_on_a_schedule),
    "celerp_inventory.weight_unit_repair:weight_unit_repair_hook": (_carat_item_with_a_stale_weight,
                                                                    _carat_items_store_carats),
}
# Needs a staged company cannot have: only the migration writes to it, and it never
# emits doc.shared_import, which nothing but imports from before Received wrote.
NOT_REACHABLE_WHEN_STAGED = {"celerp_docs.received_legacy:move_legacy_imports_hook"}


def _declared_lifecycle_backfills() -> set[str]:
    """Every on_modules_ready handler the default modules declare in their manifests."""
    from celerp.modules.loader import read_manifest

    handlers = set()
    for pkg in sorted(p for p in (Path(__file__).resolve().parents[1] / "default_modules").iterdir()
                      if (p / "__init__.py").exists() and p.name.startswith("celerp-")):
        manifest = read_manifest(pkg)
        assert manifest, f"{pkg.name} declares no readable PLUGIN_MANIFEST"
        slot = manifest.get("slots", {}).get("on_modules_ready")
        for entry in (slot if isinstance(slot, list) else [slot] if slot else []):
            handlers.add(entry["handler"])
    return handlers


async def _company_rows(engine, company_id) -> dict:
    """A fingerprint of every row the company owns, across every company-scoped table."""
    from celerp.services.migrations import company_tables

    async with maker(engine)() as s:
        rows = {"companies": await s.scalar(text("SELECT c::text FROM companies c WHERE id = :c"),
                                            {"c": str(company_id)})}
        for table in await company_tables(s):
            rows[table] = await s.scalar(text(
                f'SELECT md5(coalesce(string_agg(t::text, \'|\' ORDER BY t::text), \'\')) '
                f'FROM "{table}" t WHERE company_id::text = :c'), {"c": str(company_id)})
    return rows


async def test_no_lifecycle_backfill_filters_on_is_active_alone(real_engine):
    """Every on_modules_ready backfill a default module declares reaches a deactivated company
    that is not staged, and leaves a company staged for a migration exactly as it was."""
    from celerp.services import provisioning

    declared = _declared_lifecycle_backfills()
    assert declared == set(LIFECYCLE_BACKFILLS), "declare each on_modules_ready backfill's need and coverage here"

    async with maker(real_engine)() as s:
        owner = await _owner(s)
        paused = await _plain_company(s, "Paused Co", active=False)
        await s.commit()  # its own transaction, as every company is created
    async with maker(real_engine)() as s:
        staged = await provisioning.provision_migration_company(s, owner=owner, company_name="Staged Co")
        for handler, (need, _) in sorted(LIFECYCLE_BACKFILLS.items()):
            await need(s, paused.id)
            if handler not in NOT_REACHABLE_WHEN_STAGED:
                await need(s, staged.id)
        await s.commit()
    before = await _company_rows(real_engine, staged.id)

    for handler in sorted(declared):
        module, name = handler.split(":")
        async with maker(real_engine)() as s:
            await getattr(importlib.import_module(module), name)(session=s)
            await s.commit()

    async with maker(real_engine)() as s:
        missed = [h for h, (_, covered) in sorted(LIFECYCLE_BACKFILLS.items()) if not await covered(s, paused.id)]
    assert missed == [], f"backfills that skipped a deactivated company: {missed}"
    assert await _company_rows(real_engine, staged.id) == before
    assert await _staged(real_engine, staged.id) is True


async def test_backfilling_several_companies_takes_their_locks_in_one_order(real_engine):
    """Startup backfills every company in one transaction. Taking one company's lock, then
    working through its chart, then the next company's lock, holds a company's rows while it
    waits on another company: a request posting for the second company then waits on the
    backfill while the backfill waits on it. Any such order shows as a violation the lock
    checker reports (and the suite fails)."""
    import sys

    from celerp.models.company import Company

    ids = [uuid.uuid4(), uuid.uuid4()]
    async with maker(real_engine)() as s:
        await _owner(s)
        for n, company_id in enumerate(ids):
            s.add(Company(id=company_id, name=f"Shop {n}", slug=f"shop-{n}-{uuid.uuid4().hex[:6]}",
                          settings={}, is_active=True))
        await s.commit()
    recorder = sys.modules["lock_rank"].RECORDER
    recorder.take_violations()
    assert set(ids) <= await _backfill(real_engine)
    found = [v for v in recorder.take_violations() if {v["cls"], v["held"]} & {"row:companies", "row:accounts"}]
    assert found == [], [sys.modules["lock_rank"].violation_key(v) + " at " + v["site"] for v in found]


async def test_the_weight_repair_takes_every_company_lock_before_any_item(real_engine):
    """The startup weight repair corrects every company in one transaction. Correcting one
    company's items (its item rows locked) and then taking the next company's lock holds a
    company's rows while it waits on another company; every company's lock is taken first,
    in rank order, so the lock checker sees no such order."""
    import sys

    from celerp.models.company import Company
    from celerp_inventory.weight_unit_repair import weight_unit_repair_hook

    ids = [uuid.uuid4(), uuid.uuid4()]
    async with maker(real_engine)() as s:
        await _owner(s)
        for n, company_id in enumerate(ids):
            s.add(Company(id=company_id, name=f"Gems {n}", slug=f"gems-{n}-{uuid.uuid4().hex[:6]}",
                          settings={}, is_active=True))
        await s.commit()
        for company_id in ids:
            await _carat_item_with_a_stale_weight(s, company_id)
        await s.commit()
    recorder = sys.modules["lock_rank"].RECORDER
    recorder.take_violations()
    async with maker(real_engine)() as s:
        await weight_unit_repair_hook(session=s)
        await s.commit()
    found = [v for v in recorder.take_violations() if {v["cls"], v["held"]} & {"row:companies", "row:projections"}]
    assert found == [], [sys.modules["lock_rank"].violation_key(v) + " at " + v["site"] for v in found]
    async with maker(real_engine)() as s:
        for company_id in ids:
            assert await _carat_items_store_carats(s, company_id)
