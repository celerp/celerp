# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""After a Xero snapshot is imported, the files attached to its invoices, bills and credit
notes in Xero are fetched through the relay and attached to the imported documents.

A snapshot carries no attachments, so the owner signs in to Xero through Celerp's read-only
Xero app; Celerp reads each document that has files and attaches them. These tests import
the demo Xero company's fetched snapshot through the real runner and stand in for the relay
with its route contract."""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy import or_, select

from company_backup_support import token
from fixtures.xero_snapshot import build
from migration_support import Interrupted, auth, interrupt_after, load_run, maker, real_client, real_engine  # noqa: F401
from test_migration_e2e import migrate_set
from ui.i18n import refusal_text, t

pytestmark = pytest.mark.timeout(480)  # each test imports three years of the demo company: up to 120 s alone under coverage

PDF = b"%PDF-1.4\n% receipt\n"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 24


def _first(kind: str):
    return next(d for d in build.simulate().documents if d.kind == kind)


def _in_xero(doc) -> dict:
    """The values Xero's API gives the document the snapshot was built from."""
    return {"DateString": f"{doc.issued.isoformat()}T00:00:00", "CurrencyCode": doc.currency,
            "Total": float(doc.total)}


DEMO_TENANT, OTHER_TENANT = "6f1c0d2e-0000-4000-8000-00000000d3e0", "6f1c0d2e-0000-4000-8000-0000000000a7"


class FakeRelay:
    """The relay's Xero attachment routes, with one organisation's documents behind them."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict | None]] = []
        self.fetches: dict[str, dict] = {}
        self.invoices: list[dict] = []
        self.credit_notes: list[dict] = []
        self.files: dict[str, list[tuple[str, str, str, bytes]]] = {}
        self.limited: httpx.Response | None = None
        self.too_large: set[str] = set()  # files past the relay's download limit
        self.no_account = False

    def document(self, kind: str, number: str, xero_type: str, contact: str,
                 *files: tuple[str, str, bytes], doc_id: str | None = None, **values) -> str:
        """A document of this organisation; by default it has the Xero id the snapshot gave the
        document of that number."""
        doc_id = doc_id or build.xero_id("document", number)
        key = "CreditNoteID" if kind == "CreditNotes" else "InvoiceID"
        number_key = "CreditNoteNumber" if kind == "CreditNotes" else "InvoiceNumber"
        (self.credit_notes if kind == "CreditNotes" else self.invoices).append(
            {key: doc_id, number_key: number, "Type": xero_type, "Contact": {"Name": contact},
             "HasAttachments": True, **values})
        self.files[doc_id] = [(str(uuid.uuid4()), name, mime, data) for name, mime, data in files]
        return doc_id

    def connect(self, fetch_id: str, organisation: str = "Demo Trading Ltd", tenant_id: str = DEMO_TENANT) -> None:
        self.fetches[fetch_id].update(status="connected", organisation=organisation, tenant_id=tenant_id)

    async def request(self, method, path, *, json=None, params=None, total_s=35, content=None):
        if self.no_account:
            return None
        self.calls.append((method, path, params))
        if (method, path) == ("POST", "/xero-attachments"):
            same = next((f for f in self.fetches.values() if f["operation_id"] == json["operation_id"]), None)
            if same is None:
                same = {"id": str(uuid.uuid4()), "operation_id": json["operation_id"], "status": "signing_in",
                        "organisation": "", "tenant_id": None, "error": ""}
                self.fetches[same["id"]] = same
            return httpx.Response(201, json=self._view(same))
        parts = path.strip("/").split("/")
        fetch = self.fetches.get(parts[1])
        if fetch is None:
            return httpx.Response(404, json={"detail": "Xero attachment fetch not found"})
        if method == "DELETE":
            fetch["status"] = "closed"
            return httpx.Response(200, json=self._view(fetch))
        if len(parts) == 2:
            return httpx.Response(200, json=self._view(fetch))
        if fetch["status"] != "connected":
            return httpx.Response(409, json={"detail": "Sign in to Xero first, from the link Celerp gave you."})
        if self.limited is not None:
            return self.limited
        resource = parts[3:]
        if len(resource) == 1:
            rows = self.credit_notes if resource[0] == "CreditNotes" else self.invoices
            page = int((params or {}).get("page", 1))
            return httpx.Response(200, json={resource[0]: rows[(page - 1) * 100:page * 100]})
        files = self.files[resource[1]]
        if len(resource) == 3:
            return httpx.Response(200, json={"Attachments": [
                {"AttachmentID": a, "FileName": n, "MimeType": m, "ContentLength": len(d)} for a, n, m, d in files]})
        a, n, m, d = next(f for f in files if f[0] == resource[3])
        if n in self.too_large:
            return httpx.Response(413, json={"detail": "Xero sent more data than expected."})
        return httpx.Response(200, content=d, headers={"content-type": m})

    @staticmethod
    def _view(fetch: dict) -> dict:
        out = {k: fetch[k] for k in ("id", "status", "organisation", "tenant_id", "error")}
        if fetch["status"] == "signing_in":
            out["authorize_url"] = f"https://login.xero.com/identity/connect/authorize?state={fetch['id']}"
        return out

    def reads(self) -> list[str]:
        return [p for m, p, _ in self.calls if "/api/" in p]


@pytest.fixture
def relay(monkeypatch):
    from celerp.services import cloud_entitlement
    fake = FakeRelay()
    monkeypatch.setattr(cloud_entitlement, "authenticated_request", fake.request)
    return fake


async def _imported(engine, monkeypatch, tmp_path):
    run, rejected = await migrate_set(engine, [("xero-snapshot.json", build.snapshot_bytes())], {"mode": "full_history"},
                                      monkeypatch, tmp_path, fetched=True)
    assert rejected == [] and run.status == "ready_to_finalize"
    return run, auth(await token(engine, run.created_by_user_id, run.company_id))


async def _doc_files(engine, run, doc) -> list[dict]:
    """The files on the document the fixture's *doc* was imported as, found by its Xero id."""
    from celerp.importers.adapters.exports.xero import document_key
    from celerp.models.migration import MigrationEntityMap
    from celerp.models.projections import Projection
    key = document_key("CreditNotes" if doc.credit else "Invoices", build.xero_id("document", doc.number))
    async with maker(engine)() as s:
        entity_id = await s.scalar(select(MigrationEntityMap.target_entity_id).where(
            MigrationEntityMap.migration_run_id == run.id, MigrationEntityMap.source_external_id == key))
        row = await s.get(Projection, {"company_id": run.company_id, "entity_id": entity_id})
        return row.state.get("files") or []


async def _reviewed(client, base: str, headers: dict) -> dict:
    """The body of a confirm or stop: the operation the fetch shows now."""
    return {"operation_id": (await client.get(base, headers=headers)).json()["operation_id"]}


async def _advance(run, now: datetime | None = None) -> None:
    from celerp.models.migration import MigrationAttachmentFetch
    from celerp.services import migration_xero_attachments as fetching
    async with fetching._maker()() as s:
        fetch_id = await s.scalar(select(MigrationAttachmentFetch.id).where(
            MigrationAttachmentFetch.migration_run_id == run.id))
    if fetch_id is not None:
        await fetching.advance(fetch_id, now=now)


def test_an_export_set_document_is_found_by_the_key_the_export_set_gave_it():
    from celerp.services.migration_xero_attachments import document_keys
    assert document_keys("Invoices", {"Type": "ACCREC", "InvoiceNumber": "INV-1", "Contact": {"Name": "A Ltd"}}) \
        == ["S:INV-1|A Ltd", "S:INV-1"]
    assert document_keys("Invoices", {"Type": "ACCPAY", "InvoiceNumber": "B-7", "Contact": {"Name": "B"}}) \
        == ["P:B-7|B", "P:B-7"]
    assert document_keys("CreditNotes", {"Type": "ACCRECCREDIT", "CreditNoteNumber": "CN-2",
                                         "Contact": {"Name": "A Ltd"}}) == ["S:CN-2|A Ltd", "S:CN-2"]
    assert document_keys("CreditNotes", {"Type": "ACCPAYCREDIT", "CreditNoteNumber": "9",
                                         "Contact": {"Name": "B"}}) == ["P:9|B", "P:9"]
    # A bill entered without a number was read without one: nothing can match it.
    assert document_keys("Invoices", {"Type": "ACCPAY", "InvoiceNumber": "", "Contact": {"Name": "B"}}) == []


async def test_files_in_xero_are_attached_to_the_imported_documents(real_engine, real_client, relay,
                                                                    monkeypatch, tmp_path):
    from celerp.models.notification import Notification
    run, headers = await _imported(real_engine, monkeypatch, tmp_path)
    base = f"/migrations/{run.id}/xero-attachments"
    invoice, bill, note = _first("Sales invoice"), _first("Bill"), _first("Sales credit note")
    relay.document("Invoices", invoice.number, "ACCREC", invoice.contact, ("receipt.pdf", "application/pdf", PDF),
                   **_in_xero(invoice))
    relay.document("Invoices", bill.number, "ACCPAY", bill.contact,
                   ("bill.pdf", "application/pdf", PDF), ("delivery.png", "image/png", PNG), **_in_xero(bill))
    relay.document("CreditNotes", note.number, "ACCRECCREDIT", note.contact, ("note.pdf", "application/pdf", PDF),
                   **_in_xero(note))
    gone = relay.document("Invoices", "INV-9999", "ACCREC", "Gone Customer", ("old.pdf", "application/pdf", PDF))

    assert (await real_client.get(base, headers=headers)).json()["status"] == "none"

    started = await real_client.post(base, headers=headers)
    assert started.status_code == 200, started.text
    view = started.json()
    assert view["status"] == "signing_in" and view["authorize_url"].startswith("https://login.xero.com/")
    # Starting again while signing in keeps the same sign-in link.
    again = await real_client.post(base, headers=headers)
    assert again.json()["authorize_url"] == view["authorize_url"] and len(relay.fetches) == 1

    await _advance(run)
    assert (await real_client.get(base, headers=headers)).json()["status"] == "signing_in"
    assert relay.reads() == []

    relay.connect(next(iter(relay.fetches)))
    await _advance(run)
    # Signed in: the owner sees which organisation and starts the fetch themselves.
    confirming = (await real_client.get(base, headers=headers)).json()
    assert (confirming["status"], confirming["organisation"]) == ("confirming", "Demo Trading Ltd")
    await _advance(run)
    assert relay.reads() == []
    assert (await real_client.post(f"{base}/confirm", headers=headers, json=await _reviewed(real_client, base, headers))).json()["status"] == "fetching"
    await _advance(run)
    done = (await real_client.get(base, headers=headers)).json()
    assert done["status"] == "done", done
    assert done["organisation"] == "Demo Trading Ltd"
    assert (done["attached"], done["total"]) == (4, 4)
    assert done["unmatched"] == [{"document": "INV-9999", "contact": "Gone Customer", "files": 1,
                                  "reason": "This document was not imported into Celerp."}]
    assert [f["filename"] for f in await _doc_files(real_engine, run, invoice)] == ["receipt.pdf"]
    assert sorted(f["filename"] for f in await _doc_files(real_engine, run, bill)) \
        == ["bill.pdf", "delivery.png"]
    assert [f["filename"] for f in await _doc_files(real_engine, run, note)] == ["note.pdf"]
    # The files of a document Celerp never imported are not downloaded.
    assert not any(p.endswith(relay.files[gone][0][0]) for p in relay.reads())
    # Finishing closes the Xero access and leaves a notice.
    assert relay.calls[-1][0] == "DELETE"
    async with maker(real_engine)() as s:
        notices = (await s.scalars(select(Notification.title).where(
            Notification.company_id == run.company_id))).all()
    assert "Xero attachments fetched" in notices

    # Fetching again reads Xero again but never attaches a file twice.
    reads = len(relay.reads())
    again = await real_client.post(base, headers=headers)
    assert again.json()["status"] == "signing_in" and len(relay.fetches) == 2
    relay.connect(again.json()["authorize_url"].rsplit("=", 1)[1])
    await _advance(run)
    await real_client.post(f"{base}/confirm", headers=headers, json=await _reviewed(real_client, base, headers))
    await _advance(run)
    assert len(relay.reads()) > reads
    assert (await real_client.get(base, headers=headers)).json()["attached"] == 4
    assert len(await _doc_files(real_engine, run, bill)) == 2


async def test_xero_limits_pause_the_fetch_and_stop_ends_it(real_engine, real_client, relay, monkeypatch, tmp_path):
    run, headers = await _imported(real_engine, monkeypatch, tmp_path)
    base = f"/migrations/{run.id}/xero-attachments"
    invoice = _first("Sales invoice")
    relay.document("Invoices", invoice.number, "ACCREC", invoice.contact, ("receipt.pdf", "application/pdf", PDF),
                   **_in_xero(invoice))

    # Only the owner of the migration sees or starts it.
    from company_backup_support import company, owner
    other = await owner(real_engine, "other@example.com", "Other")
    stranger = auth(await token(real_engine, other, await company(real_engine, other, "Other Co", "other")))
    assert (await real_client.post(base, headers=stranger)).status_code == 404
    assert (await real_client.get(base, headers=stranger)).status_code == 404

    relay.no_account = True
    refused = await real_client.post(base, headers=headers)
    assert refused.status_code == 428 and "free Celerp account" in refusal_text(refused.json()["detail"])
    relay.no_account = False

    started = (await real_client.post(base, headers=headers)).json()
    relay.connect(next(iter(relay.fetches)))
    await _advance(run)
    await real_client.post(f"{base}/confirm", headers=headers, json=await _reviewed(real_client, base, headers))
    relay.limited = httpx.Response(429, headers={"retry-after": "7200", "x-rate-limit-problem": "day"},
                                   json={"Title": "Rate limit exceeded"})
    now = datetime.now(timezone.utc)
    await _advance(run, now)
    waiting = (await real_client.get(base, headers=headers)).json()
    assert waiting["status"] == "waiting", waiting
    assert "daily limit" in waiting["error"]
    resume = datetime.fromisoformat(waiting["resume_at"])
    assert now + timedelta(seconds=7190) <= resume <= now + timedelta(seconds=7300)
    # Nothing is asked of Xero again before the limit resets.
    reads = len(relay.reads())
    await _advance(run, now + timedelta(minutes=30))
    assert len(relay.reads()) == reads

    relay.limited = None
    await _advance(run, now + timedelta(hours=3))
    assert (await real_client.get(base, headers=headers)).json()["status"] == "done"
    assert started["status"] == "signing_in"

    # Stop ends a fetch in progress and closes its Xero access; nothing more is read.
    relay.document("Invoices", "INV-0002", "ACCREC", invoice.contact, ("second.pdf", "application/pdf", PDF))
    second = (await real_client.post(base, headers=headers)).json()
    stopped = await real_client.post(f"{base}/stop", headers=headers, json=await _reviewed(real_client, base, headers))
    assert stopped.status_code == 200 and stopped.json()["status"] == "stopped"
    assert relay.calls[-1][0] == "DELETE" and second["status"] == "signing_in"
    reads = len(relay.reads())
    await _advance(run, now + timedelta(hours=4))
    assert len(relay.reads()) == reads

    # A sign-in Xero refused or that ran out ends the fetch with the relay's reason.
    third = (await real_client.post(base, headers=headers)).json()
    fetch = relay.fetches[third["authorize_url"].rsplit("=", 1)[1]]
    fetch.update(status="failed", error="Choose exactly one organisation when you sign in to Xero.")
    await _advance(run, now + timedelta(hours=5))
    failed = (await real_client.get(base, headers=headers)).json()
    assert failed["status"] == "failed" and "exactly one organisation" in failed["error"]


@pytest.mark.parametrize("door, answer, shown", [
    ("Xero 403", httpx.Response(403, json={"Title": "Forbidden"}), "migration.xero_read_refused"),
    ("list past the relay's size limit", httpx.Response(413, json={"detail": "Xero sent more data than expected."}),
     "migration.xero_read_too_large"),
    ("200 without its list", httpx.Response(200, json={"Status": "OK"}), "migration.xero_read_unusable"),
    ("200 that is not JSON", httpx.Response(200, content=b"<html>busy</html>"), "migration.xero_read_unusable"),
])
async def test_an_answer_xero_will_not_change_ends_the_fetch_with_its_reason(real_engine, real_client, relay,
                                                                            monkeypatch, tmp_path, door, answer,
                                                                            shown):
    """A list of documents Xero refuses or answers without is never read as no documents:
    the fetch ends naming the part and what to do, and Xero is not asked again."""
    from ui.i18n import t
    run, headers = await _imported(real_engine, monkeypatch, tmp_path)
    base = f"/migrations/{run.id}/xero-attachments"
    await real_client.post(base, headers=headers)
    relay.connect(next(iter(relay.fetches)))
    await _advance(run)
    await real_client.post(f"{base}/confirm", headers=headers, json=await _reviewed(real_client, base, headers))
    relay.limited = answer
    now = datetime.now(timezone.utc)
    await _advance(run, now)
    failed = (await real_client.get(base, headers=headers)).json()
    assert (failed["status"], failed["error"]) == ("failed", t(shown, part="Invoices")), (door, failed)
    reads = len(relay.reads())
    await _advance(run, now + timedelta(days=1))
    assert len(relay.reads()) == reads


async def test_a_file_too_large_to_download_is_left_unattached_at_once(real_engine, real_client, relay,
                                                                    monkeypatch, tmp_path):
    """A file past the relay's download limit is an answer asking again will not lift: that
    file is listed unattached with why and what to do, Xero is not asked for it again, and
    the other files still attach."""
    from ui.i18n import t
    run, headers = await _imported(real_engine, monkeypatch, tmp_path)
    base = f"/migrations/{run.id}/xero-attachments"
    bill = _first("Bill")
    relay.document("Invoices", bill.number, "ACCPAY", bill.contact,
                   ("bill.pdf", "application/pdf", PDF), ("scan.pdf", "application/pdf", PDF), **_in_xero(bill))
    relay.too_large.add("scan.pdf")
    await real_client.post(base, headers=headers)
    relay.connect(next(iter(relay.fetches)))
    await _advance(run)
    await real_client.post(f"{base}/confirm", headers=headers, json=await _reviewed(real_client, base, headers))
    await _advance(run)
    done = (await real_client.get(base, headers=headers)).json()
    assert done["status"] == "done", done
    assert (done["attached"], done["total"]) == (1, 2)
    assert done["unmatched"] == [{"document": bill.number, "contact": bill.contact, "files": 1,
                                  "reason": t("migration.xero_att_too_large", file="scan.pdf")}]
    assert [f["filename"] for f in await _doc_files(real_engine, run, bill)] == ["bill.pdf"]
    scan_id = relay.files[next(iter(relay.files))][1][0]
    assert sum(p.endswith(scan_id) for p in relay.reads()) == 1


async def _confirmed_bill(engine, client, relay, monkeypatch, tmp_path):
    """An imported run with one bill file in Xero, signed in and confirmed, not yet fetched."""
    run, headers = await _imported(engine, monkeypatch, tmp_path)
    base = f"/migrations/{run.id}/xero-attachments"
    bill = _first("Bill")
    relay.document("Invoices", bill.number, "ACCPAY", bill.contact, ("bill.pdf", "application/pdf", PDF),
                   **_in_xero(bill))
    await client.post(base, headers=headers)
    relay.connect(next(iter(relay.fetches)))
    await _advance(run)
    await client.post(f"{base}/confirm", headers=headers, json=await _reviewed(client, base, headers))
    return run, headers, base, bill


async def _set_run_status(engine, run, status: str) -> None:
    from sqlalchemy import update
    from celerp.models.migration import MigrationRun
    async with maker(engine)() as s:
        await s.execute(update(MigrationRun).where(MigrationRun.id == run.id).values(status=status))
        await s.commit()


async def test_files_wait_while_the_import_is_busy_or_running_again(real_engine, real_client, relay,
                                                                    monkeypatch, tmp_path):
    """A run held by a re-run, discard or cleanup, or an import running again, holds the file
    back for a later round; once the import is finished again the file attaches exactly once."""
    from celerp.services.migrations import _try_xact_lock
    run, headers, base, bill = await _confirmed_bill(real_engine, real_client, relay, monkeypatch, tmp_path)

    async def still_waiting() -> None:
        view = (await real_client.get(base, headers=headers)).json()
        assert view["status"] == "fetching", view
        assert await _doc_files(real_engine, run, bill) == []

    async with maker(real_engine)() as holder:
        assert await _try_xact_lock(holder, run.id)
        await _advance(run)
        await holder.rollback()
    await still_waiting()
    await _set_run_status(real_engine, run, "running")
    await _advance(run)
    await still_waiting()
    await _set_run_status(real_engine, run, "ready_to_finalize")
    await _advance(run)
    done = (await real_client.get(base, headers=headers)).json()
    assert (done["status"], done["attached"], done["total"]) == ("done", 1, 1), done
    assert [f["filename"] for f in await _doc_files(real_engine, run, bill)] == ["bill.pdf"]


async def test_files_stop_with_why_once_the_import_has_ended(real_engine, real_client, relay, monkeypatch,
                                                             tmp_path):
    """An import that failed after the fetch began ends the fetch with why and what to do; no
    file is attached to it."""
    run, headers, base, bill = await _confirmed_bill(real_engine, real_client, relay, monkeypatch, tmp_path)
    await _set_run_status(real_engine, run, "failed")
    await _advance(run)
    view = (await real_client.get(base, headers=headers)).json()
    assert (view["status"], view["error"]) == ("failed", t("migration.xero_att_import_ended")), view
    assert await _doc_files(real_engine, run, bill) == []


async def test_discarding_an_import_closes_its_open_xero_access_at_the_relay(real_engine, real_client, relay,
                                                                              monkeypatch, tmp_path):
    """Discarding an import whose files are still being fetched removes the fetch and closes
    its Xero access at the relay once the discard committed."""
    run, headers, base, bill = await _confirmed_bill(real_engine, real_client, relay, monkeypatch, tmp_path)
    cloud_id = next(iter(relay.fetches))
    discarded = await real_client.post(f"/migrations/{run.id}/discard", headers=headers)
    assert discarded.status_code == 200, discarded.text
    assert relay.fetches[cloud_id]["status"] == "closed"


async def test_a_reset_by_another_owner_ends_the_imports_open_xero_fetch(real_engine, real_client, relay,
                                                                        monkeypatch, tmp_path):
    """An import's files still being fetched from Xero never hold up resetting its company,
    even when the person resetting is another owner who cannot reach that fetch: the reset
    ends it with the company and closes its Xero access at the relay once the reset committed."""
    from sqlalchemy import update
    from celerp.models.accounting import UserCompany
    from celerp.models.company import Company
    from celerp.models.migration import MigrationAttachmentFetch
    from company_backup_support import owner
    run, headers, base, bill = await _confirmed_bill(real_engine, real_client, relay, monkeypatch, tmp_path)
    cloud_id = next(iter(relay.fetches))
    second = await owner(real_engine, "second@example.com", "Second")
    async with maker(real_engine)() as s:
        await s.execute(update(Company).where(Company.id == run.company_id).values(is_migration_staged=False))
        s.add(UserCompany(user_id=second, company_id=run.company_id, role="owner", is_active=True))
        name = await s.scalar(select(Company.name).where(Company.id == run.company_id))
        await s.commit()
    reset = await real_client.post("/companies/me/reset", json={"company_name": name},
                                   headers=auth(await token(real_engine, second, run.company_id)))
    assert reset.status_code == 200, reset.text
    async with maker(real_engine)() as s:
        assert await s.scalar(select(MigrationAttachmentFetch.id).where(
            MigrationAttachmentFetch.migration_run_id == run.id)) is None
    assert relay.fetches[cloud_id]["status"] == "closed"  # asked once the reset committed


async def test_only_a_xero_migration_fetches_from_xero(real_engine, real_client, relay, monkeypatch, tmp_path):
    from celerp.models.migration import MigrationRun
    run, headers = await _imported(real_engine, monkeypatch, tmp_path)
    async with maker(real_engine)() as s:
        row = await s.get(MigrationRun, run.id)
        row.source_system = "quickbooks_online"
        await s.commit()
    refused = await real_client.post(f"/migrations/{run.id}/xero-attachments", headers=headers)
    assert refused.status_code == 409 and "Xero" in refusal_text(refused.json()["detail"])
    assert relay.calls == []
    assert (await load_run(real_engine, run.id)).status == "ready_to_finalize"


async def _fetch_from(client, run, headers, relay, organisation: str, tenant_id: str) -> dict:
    """Sign in to one organisation, confirm it and fetch; the fetch as the owner then sees it."""
    base = f"/migrations/{run.id}/xero-attachments"
    started = (await client.post(base, headers=headers)).json()
    relay.connect(started["authorize_url"].rsplit("=", 1)[1], organisation, tenant_id)
    await _advance(run)
    confirm = await client.post(f"{base}/confirm", headers=headers, json={"operation_id": started["operation_id"]})
    if confirm.status_code == 200:
        await _advance(run)
    return (await client.get(base, headers=headers)).json()


async def test_a_fetch_interrupted_as_it_ends_still_sends_its_notice(real_engine, real_client, relay, monkeypatch,
                                                                     tmp_path):
    """The process stopping as a fetch ends leaves it to end on the next round: the fetch
    is marked done in the same transaction as its notice, so the owner gets exactly one."""
    from celerp.models.notification import Notification
    from celerp.notifications import service as notices
    run, headers = await _imported(real_engine, monkeypatch, tmp_path)
    interrupt_after(monkeypatch, notices, "create_keyed")
    with pytest.raises(Interrupted):
        await _fetch_from(real_client, run, headers, relay, "Demo Trading Ltd", DEMO_TENANT)
    base = f"/migrations/{run.id}/xero-attachments"
    assert (await real_client.get(base, headers=headers)).json()["status"] == "fetching"
    await _advance(run)
    assert (await real_client.get(base, headers=headers)).json()["status"] == "done"
    async with maker(real_engine)() as s:
        sent = (await s.scalars(select(Notification))).all()
    assert [n.i18n["title"] for n in sent] == ["notice.xero_attachments_fetched.title"]


async def test_confirm_and_stop_act_only_on_the_organisation_reviewed(real_engine, real_client, relay, monkeypatch,
                                                                        tmp_path):
    """Signing in to another organisation is a new operation: a confirm or stop still carrying
    the operation of the organisation the person saw first is refused with what to do next,
    so it never binds these books to, or stops, the organisation chosen after it."""
    run, headers = await _imported(real_engine, monkeypatch, tmp_path)
    base = f"/migrations/{run.id}/xero-attachments"
    first = (await real_client.post(base, headers=headers)).json()
    relay.connect(first["authorize_url"].rsplit("=", 1)[1], "Demo Trading Ltd", DEMO_TENANT)
    await _advance(run)
    seen = (await real_client.get(base, headers=headers)).json()
    assert (seen["status"], seen["organisation"]) == ("confirming", "Demo Trading Ltd")
    other = (await real_client.post(base, headers=headers)).json()  # "another organisation", in a second tab
    assert other["operation_id"] != seen["operation_id"]
    relay.connect(other["authorize_url"].rsplit("=", 1)[1], "Other Trading Ltd", OTHER_TENANT)
    await _advance(run)
    for action in ("confirm", "stop"):
        late = await real_client.post(f"{base}/{action}", headers=headers, json={"operation_id": seen["operation_id"]})
        assert late.status_code == 409, late.text
        assert refusal_text(late.json()["detail"]) == t("migration.xero_att_operation_changed")
        now = (await real_client.get(base, headers=headers)).json()
        assert (now["status"], now["organisation"], now["operation_id"]) == (
            "confirming", "Other Trading Ltd", other["operation_id"])
    stopped = await real_client.post(f"{base}/stop", headers=headers, json={"operation_id": other["operation_id"]})
    assert stopped.status_code == 200 and stopped.json()["status"] == "stopped", stopped.text


async def test_files_of_another_organisation_with_the_same_numbers_are_never_attached(
        real_engine, real_client, relay, monkeypatch, tmp_path):
    """Two Xero organisations can both have an INV-0001 for a customer of the same name, with
    the same date and total. A document is found only by the Xero id it was imported with, so
    the other organisation's files are never attached; signed in to the right organisation,
    its files are attached once Xero's date, currency, total and contact match the document."""
    run, headers = await _imported(real_engine, monkeypatch, tmp_path)
    invoice, note = _first("Sales invoice"), _first("Sales credit note")
    other = relay.document("Invoices", invoice.number, "ACCREC", invoice.contact,
                           ("theirs.pdf", "application/pdf", PDF), doc_id=str(uuid.uuid4()), **_in_xero(invoice))
    relay.document("CreditNotes", note.number, "ACCRECCREDIT", note.contact, ("their-note.pdf", "application/pdf", PDF),
                   doc_id=str(uuid.uuid4()), **_in_xero(note))

    wrong = await _fetch_from(real_client, run, headers, relay, "Other Trading Ltd", OTHER_TENANT)
    assert wrong["status"] == "done" and wrong["organisation"] == "Other Trading Ltd"
    assert (wrong["attached"], wrong["total"]) == (0, 0)
    assert {row["document"]: row["reason"] for row in wrong["unmatched"]} == {
        invoice.number: t("migration.xero_att_not_imported_doc"), note.number: t("migration.xero_att_not_imported_doc")}
    assert await _doc_files(real_engine, run, invoice) == []
    assert await _doc_files(real_engine, run, note) == []
    # Nothing of the other organisation's files was downloaded.
    assert not any(p.endswith(relay.files[other][0][0]) for p in relay.reads())

    # Signed in to the right organisation, the true matches are attached and the rest still are not.
    relay.invoices.clear()
    relay.credit_notes.clear()
    relay.document("Invoices", invoice.number, "ACCREC", invoice.contact, ("receipt.pdf", "application/pdf", PDF),
                   **_in_xero(invoice))
    # The note carries only Xero's JSON date form, which still matches the imported date.
    when = int(datetime(note.issued.year, note.issued.month, note.issued.day, tzinfo=timezone.utc).timestamp() * 1000)
    note_values = {k: v for k, v in _in_xero(note).items() if k != "DateString"}
    relay.document("CreditNotes", note.number, "ACCRECCREDIT", note.contact, ("note.pdf", "application/pdf", PDF),
                   **{**note_values, "Date": f"/Date({when}+0000)/"})
    bill = _first("Bill")
    relay.document("Invoices", bill.number, "ACCPAY", bill.contact, ("bill.pdf", "application/pdf", PDF),
                   **{**_in_xero(bill), "CurrencyCode": "USD" if bill.currency != "USD" else "EUR",
                      "DateString": "2019-02-03T00:00:00", "Total": 12.5})
    right = await _fetch_from(real_client, run, headers, relay, "Demo Trading Ltd", DEMO_TENANT)
    assert right["status"] == "done", right
    assert (right["attached"], right["total"]) == (2, 2)
    assert [row["document"] for row in right["unmatched"]] == [bill.number]
    assert all(field in right["unmatched"][0]["reason"] for field in ("currency", "date", "total", "fetch again"))
    assert [f["filename"] for f in await _doc_files(real_engine, run, invoice)] == ["receipt.pdf"]
    assert [f["filename"] for f in await _doc_files(real_engine, run, note)] == ["note.pdf"]
    assert await _doc_files(real_engine, run, bill) == []


async def test_each_document_gets_its_own_files_even_when_another_shares_every_detail(
        real_engine, real_client, relay, monkeypatch, tmp_path):
    """Xero lets a credit note share an invoice's number, contact, date, currency and total, and
    lets a document have no number. Each is imported under its Xero id and its files are
    attached to it by that id, never to the other document that looks the same."""
    import copy
    payload = build.snapshot()
    invoices = payload["pages"]["Invoices"][0]["body"]["Invoices"]
    first = next(r for r in invoices if r["Status"] == "AUTHORISED" and r["Type"] == "ACCREC" and r["LineItems"])
    numberless = {**copy.deepcopy(first), "InvoiceID": str(uuid.uuid4()), "Status": "DRAFT",
                  "AmountDue": first["Total"], "AmountPaid": 0}
    numberless.pop("InvoiceNumber")
    numberless.pop("Payments", None)
    twin = {k: v for k, v in copy.deepcopy(first).items()
            if k not in ("InvoiceID", "InvoiceNumber", "AmountDue", "AmountPaid", "Payments")}
    twin.update(CreditNoteID=str(uuid.uuid4()), CreditNoteNumber=first["InvoiceNumber"], Type="ACCRECCREDIT",
                Status="DRAFT", RemainingCredit=first["Total"])
    invoices.append(numberless)
    payload["pages"]["CreditNotes"][0]["body"]["CreditNotes"].append(twin)
    run, rejected = await migrate_set(real_engine, [("xero-snapshot.json", json.dumps(payload).encode())],
                                      {"mode": "full_history"}, monkeypatch, tmp_path, fetched=True)
    assert rejected == [] and run.status == "ready_to_finalize"
    headers = auth(await token(real_engine, run.created_by_user_id, run.company_id))
    values = _in_xero(next(d for d in build.simulate().documents if d.number == first["InvoiceNumber"]))
    placed = (("Invoices", first, "InvoiceID", "first.pdf"), ("CreditNotes", twin, "CreditNoteID", "twin.pdf"),
              ("Invoices", numberless, "InvoiceID", "numberless.pdf"))
    for kind, row, id_field, name in placed:
        relay.document(kind, row.get("InvoiceNumber", row.get("CreditNoteNumber", "")), row["Type"],
                       row["Contact"]["Name"], (name, "application/pdf", PDF), doc_id=row[id_field], **values)

    done = await _fetch_from(real_client, run, headers, relay, "Demo Trading Ltd", DEMO_TENANT)
    assert done["status"] == "done", done
    assert (done["attached"], done["total"], done["unmatched"]) == (3, 3, [])
    from celerp.importers.adapters.exports.xero import document_key
    from celerp.models.migration import MigrationEntityMap
    from celerp.models.projections import Projection
    async with maker(real_engine)() as s:
        for kind, row, id_field, name in placed:
            entity_id = await s.scalar(select(MigrationEntityMap.target_entity_id).where(
                MigrationEntityMap.migration_run_id == run.id,
                MigrationEntityMap.source_external_id == document_key(kind, row[id_field])))
            projection = await s.get(Projection, {"company_id": run.company_id, "entity_id": entity_id})
            assert [f["filename"] for f in projection.state.get("files") or []] == [name]


async def _as_export_set_run(engine, run, keys: dict[str, str]) -> None:
    """Re-key the run's documents as an import from a Xero export set keyed them, by number:
    *keys* maps a fixture number to its export-set key; every other document gets a number of
    its own, so no document keeps a Xero id."""
    from celerp.models.migration import MigrationEntityMap
    by_id = {build.xero_id("document", number): key for number, key in keys.items()}
    async with maker(engine)() as s:
        rows = (await s.scalars(select(MigrationEntityMap).where(
            MigrationEntityMap.migration_run_id == run.id, or_(
                MigrationEntityMap.source_external_id.startswith("Invoices:"),
                MigrationEntityMap.source_external_id.startswith("CreditNotes:"))))).all()
        for n, row in enumerate(rows):
            row.source_external_id = by_id.get(row.source_external_id.partition(":")[2], f"P:export-set-{n}")
        await s.commit()


@pytest.mark.parametrize("copy_first", [False, True], ids=["copy-listed-second", "copy-listed-first"])
async def test_an_export_set_run_matches_by_number_only_where_it_finds_exactly_one_document(
        real_engine, real_client, relay, monkeypatch, tmp_path, copy_first):
    """A run imported from an export set before snapshots kept no Xero id. Its documents are
    found by side, number and contact only where those find exactly one imported document that
    no other Xero document has files on; anything else is refused with why, never guessed.
    Which Xero document is listed first decides nothing: two Xero bills that find the same
    imported bill both go to review, in either order, while a bill only one finds is attached."""
    run, headers = await _imported(real_engine, monkeypatch, tmp_path)
    invoice, note = _first("Sales invoice"), _first("Sales credit note")
    bill, lone = [d for d in build.simulate().documents if d.kind == "Bill"][:2]
    # The note was keyed by the invoice's number for another contact: that number finds two documents.
    await _as_export_set_run(real_engine, run, {invoice.number: f"S:{invoice.number}|{invoice.contact}",
                                                note.number: f"S:{invoice.number}",
                                                bill.number: f"P:{bill.number}",
                                                lone.number: f"P:{lone.number}"})
    relay.document("Invoices", invoice.number, "ACCREC", invoice.contact, ("receipt.pdf", "application/pdf", PDF),
                   **_in_xero(invoice))
    bills = [lambda: relay.document("Invoices", bill.number, "ACCPAY", bill.contact,
                                    ("bill.pdf", "application/pdf", PDF), **_in_xero(bill)),
             lambda: relay.document("Invoices", bill.number, "ACCPAY", bill.contact,
                                    ("other-bill.pdf", "application/pdf", PDF), doc_id=str(uuid.uuid4()),
                                    **_in_xero(bill))]
    for add in reversed(bills) if copy_first else bills:
        add()
    relay.document("Invoices", lone.number, "ACCPAY", lone.contact, ("lone.pdf", "application/pdf", PDF),
                   **_in_xero(lone))
    relay.document("Invoices", "", "ACCPAY", bill.contact, ("loose.pdf", "application/pdf", PDF),
                   doc_id=str(uuid.uuid4()), **_in_xero(bill))

    done = await _fetch_from(real_client, run, headers, relay, "Demo Trading Ltd", DEMO_TENANT)
    assert done["status"] == "done", done
    assert (done["attached"], done["total"]) == (1, 1)
    ambiguous = t("migration.xero_att_ambiguous")
    assert sorted((row["document"], row["reason"]) for row in done["unmatched"]) == sorted(
        [(invoice.number, ambiguous), (bill.number, ambiguous), (bill.number, ambiguous), ("", ambiguous)])
    from celerp.models.migration import MigrationEntityMap
    from celerp.models.projections import Projection

    async def files(number: str) -> list[str]:
        async with maker(real_engine)() as s:
            entity_id = await s.scalar(select(MigrationEntityMap.target_entity_id).where(
                MigrationEntityMap.migration_run_id == run.id,
                MigrationEntityMap.source_external_id == f"P:{number}"))
            projection = await s.get(Projection, {"company_id": run.company_id, "entity_id": entity_id})
        return [f["filename"] for f in projection.state.get("files") or []]
    assert await files(bill.number) == []
    assert await files(lone.number) == ["lone.pdf"]


async def _files_by_number(engine, run, number: str) -> list[str]:
    """The files on the document an export-set run keyed by its bill *number*."""
    from celerp.models.migration import MigrationEntityMap
    from celerp.models.projections import Projection
    async with maker(engine)() as s:
        entity_id = await s.scalar(select(MigrationEntityMap.target_entity_id).where(
            MigrationEntityMap.migration_run_id == run.id, MigrationEntityMap.source_external_id == f"P:{number}"))
        projection = await s.get(Projection, {"company_id": run.company_id, "entity_id": entity_id})
    return [f["filename"] for f in projection.state.get("files") or []]


async def test_a_fetch_resumed_from_an_older_version_surveys_every_document_before_attaching(
        real_engine, real_client, relay, monkeypatch, tmp_path):
    """A fetch an older version left part way through attaching kept its attachment cursor and
    counts, files it attached name no Xero document, and it kept no survey. Resumed, it surveys
    every document from the first, so two Xero bills that find the same imported bill both go to
    review; a file the older version attached is recognised by its Xero id and counted once; and
    a bill whose older file came from a Xero document no longer there is not given a second
    document's files, because nothing shows the file was this document's."""
    from celerp.models.ledger import LedgerEntry
    from celerp.models.migration import MigrationAttachmentFetch
    run, headers = await _imported(real_engine, monkeypatch, tmp_path)
    bill, lone, gone = [d for d in build.simulate().documents if d.kind == "Bill"][:3]
    await _as_export_set_run(real_engine, run, {bill.number: f"P:{bill.number}", lone.number: f"P:{lone.number}",
                                                gone.number: f"P:{gone.number}"})
    relay.document("Invoices", lone.number, "ACCPAY", lone.contact, ("lone.pdf", "application/pdf", PDF),
                   **_in_xero(lone))
    relay.document("Invoices", gone.number, "ACCPAY", gone.contact, ("gone.pdf", "application/pdf", PDF),
                   **_in_xero(gone))
    first = await _fetch_from(real_client, run, headers, relay, "Demo Trading Ltd", DEMO_TENANT)
    assert (first["status"], first["attached"], first["total"]) == ("done", 2, 2), first

    # Since then the gone bill's Xero document was replaced by another with the same number.
    relay.invoices = [d for d in relay.invoices if d["InvoiceNumber"] != gone.number]
    relay.document("Invoices", gone.number, "ACCPAY", gone.contact, ("replaced.pdf", "application/pdf", PDF),
                   doc_id=str(uuid.uuid4()), **_in_xero(gone))
    for name in ("bill.pdf", "other-bill.pdf"):
        relay.document("Invoices", bill.number, "ACCPAY", bill.contact, (name, "application/pdf", PDF),
                       doc_id=str(uuid.uuid4()), **_in_xero(bill))
    # As an older version saved it: two files attached naming no Xero document, and the fetch
    # past the invoices with no phase and no claims.
    async with maker(real_engine)() as s:
        for entry in (await s.scalars(select(LedgerEntry).where(
                LedgerEntry.idempotency_key.startswith(f"xero-attachment:{run.id}:")))).all():
            entry.metadata_ = {}
        await s.commit()
    async with maker(real_engine)() as s:
        row = await s.scalar(select(MigrationAttachmentFetch).where(MigrationAttachmentFetch.migration_run_id == run.id))
        relay.fetches[row.cloud_id]["status"] = "connected"
        row.status, row.next_attempt_at = "fetching", None
        row.progress = {"kind": 1, "page": 1, "attached": 2, "total": 2, "unmatched": []}
        await s.commit()
    await _advance(run)

    done = (await real_client.get(f"/migrations/{run.id}/xero-attachments", headers=headers)).json()
    assert done["status"] == "done", done
    assert (done["attached"], done["total"]) == (1, 1)
    ambiguous = t("migration.xero_att_ambiguous")
    assert sorted((row["document"], row["reason"]) for row in done["unmatched"]) == sorted(
        [(bill.number, ambiguous)] * 2 + [(gone.number, ambiguous)])
    assert await _files_by_number(real_engine, run, bill.number) == []
    assert await _files_by_number(real_engine, run, lone.number) == ["lone.pdf"]
    assert await _files_by_number(real_engine, run, gone.number) == ["gone.pdf"]


async def test_a_document_the_survey_never_saw_is_not_matched_by_number(
        real_engine, real_client, relay, monkeypatch, tmp_path):
    """A document that appears in Xero after the survey has no survey record that its number
    finds only it, so it goes to review with why; a document the survey found alone is attached."""
    run, headers = await _imported(real_engine, monkeypatch, tmp_path)
    bill, late = [d for d in build.simulate().documents if d.kind == "Bill"][:2]
    await _as_export_set_run(real_engine, run, {bill.number: f"P:{bill.number}", late.number: f"P:{late.number}"})
    relay.document("Invoices", bill.number, "ACCPAY", bill.contact, ("bill.pdf", "application/pdf", PDF),
                   **_in_xero(bill))
    request = relay.request

    async def added_after_the_survey(method, path, **kw):
        if path.endswith("/api/CreditNotes") and not any(d["InvoiceNumber"] == late.number for d in relay.invoices):
            relay.document("Invoices", late.number, "ACCPAY", late.contact, ("late.pdf", "application/pdf", PDF),
                           **_in_xero(late))
        return await request(method, path, **kw)
    monkeypatch.setattr(relay, "request", added_after_the_survey)
    from celerp.services import cloud_entitlement
    monkeypatch.setattr(cloud_entitlement, "authenticated_request", added_after_the_survey)

    done = await _fetch_from(real_client, run, headers, relay, "Demo Trading Ltd", DEMO_TENANT)
    assert done["status"] == "done", done
    assert (done["attached"], done["total"]) == (1, 1)
    assert [(row["document"], row["reason"]) for row in done["unmatched"]] == [
        (late.number, t("migration.xero_att_not_surveyed"))]
    assert await _files_by_number(real_engine, run, bill.number) == ["bill.pdf"]
    assert await _files_by_number(real_engine, run, late.number) == []


async def test_once_files_are_attached_a_fetch_from_another_organisation_is_refused(
        real_engine, real_client, relay, monkeypatch, tmp_path):
    run, headers = await _imported(real_engine, monkeypatch, tmp_path)
    base = f"/migrations/{run.id}/xero-attachments"
    invoice = _first("Sales invoice")
    relay.document("Invoices", invoice.number, "ACCREC", invoice.contact, ("receipt.pdf", "application/pdf", PDF),
                   **_in_xero(invoice))
    first = await _fetch_from(real_client, run, headers, relay, "Demo Trading Ltd", DEMO_TENANT)
    assert (first["status"], first["attached"]) == ("done", 1)

    # Another organisation whose document matches in every value is still refused: these
    # books' files come from the organisation they were first fetched from.
    reads = len(relay.reads())
    refused = await _fetch_from(real_client, run, headers, relay, "Other Trading Ltd", OTHER_TENANT)
    assert refused["status"] == "failed", refused
    assert "Other Trading Ltd" in refused["error"] and "Demo Trading Ltd" in refused["error"]
    assert len(relay.reads()) == reads
    assert relay.calls[-1][0] == "DELETE"
    # Confirming a sign-in that is no longer waiting for it is refused too.
    assert (await real_client.post(f"{base}/confirm", headers=headers, json=await _reviewed(real_client, base, headers))).status_code == 409

    again = await _fetch_from(real_client, run, headers, relay, "Demo Trading Ltd", DEMO_TENANT)
    assert (again["status"], again["attached"]) == ("done", 1)


def test_only_the_relay_classifier_asks_xero_again():
    """One door: every read goes through _Fetch.relay, the one place an answer is classed as
    one that may pass by itself (retry_later) or one asking again will not lift (refused).
    No other code asks again, so a new reader cannot leave a read waiting without a bound.
    Every pause site (a raise _Pause, or a next try set for later) is pinned to the function
    that holds it and how many it holds: a hand-rolled wait anywhere else turns this red."""
    import ast
    import inspect
    from collections import Counter

    from celerp.services import migration_xero_attachments as fetching
    tree = ast.parse(inspect.getsource(fetching))
    functions = [fn for fn in ast.walk(tree) if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef))]
    callers = {fn.name for fn in functions for node in ast.walk(fn) if isinstance(node, ast.Call)
               and isinstance(node.func, ast.Attribute) and node.func.attr == "retry_later"}
    assert callers == {"relay"}, callers
    reads = {fn.name for fn in functions for node in ast.walk(fn)
             if isinstance(node, ast.Attribute) and node.attr == "authenticated_request"
             and isinstance(node.ctx, ast.Load)}
    assert reads <= {"relay", "_relay_fetch_status"}, reads

    later = {"next_attempt_at", "resume_at"}

    def is_none(value) -> bool:
        return isinstance(value, ast.Constant) and value.value is None

    def sites(fn) -> list[str]:
        found = []
        for node in ast.walk(fn):
            if isinstance(node, ast.Raise) and node.exc is not None and "_Pause" in ast.unparse(node.exc):
                found.append("pause")
            elif isinstance(node, ast.keyword) and node.arg in later and not is_none(node.value):
                found.append("later")
            elif isinstance(node, ast.Assign):
                for target in node.targets:
                    pairs = (zip(target.elts, node.value.elts) if isinstance(target, ast.Tuple)
                             and isinstance(node.value, ast.Tuple) else [(target, node.value)])
                    found += ["later" for t, v in pairs
                              if isinstance(t, ast.Attribute) and t.attr in later and not is_none(v)]
        return found

    pinned = Counter((fn.name, site) for fn in functions for site in sites(fn))
    assert pinned == Counter({
        ("relay", "later"): 2, ("relay", "pause"): 1,        # a Xero limit: wait until it resets
        ("retry_later", "later"): 1, ("retry_later", "pause"): 1,  # bounded by RETRY_LIMIT, then refused
        ("fail", "pause"): 1,                                # the fetch has ended with its reason
        ("store", "pause"): 1,                               # the run lock, held one transaction
        ("page", "pause"): 1,                                # a stop won: the stop is what shows
        ("not_read", "later"): 1, ("not_read", "pause"): 1,  # the disk did not answer: bounded by the scan's window
        ("attach", "pause"): 3,                              # run lock, the import running again, or the fetch ended
    }), pinned


def _timed_out(*_a, **_k):
    raise httpx.ConnectTimeout("no answer")


@pytest.mark.parametrize("answer", [
    pytest.param(lambda: httpx.Response(500), id="500"),
    pytest.param(lambda: httpx.Response(503), id="503"),
    pytest.param(lambda: httpx.Response(401), id="401"),
    # The relay answered but could not remove the connection at Xero: the access is still open.
    pytest.param(lambda: httpx.Response(200, json={"status": "connected"}), id="still-open"),
    pytest.param(lambda: httpx.Response(204), id="unconfirmed"),
    pytest.param(lambda: None, id="no-account-key"),
    pytest.param(_timed_out, id="timeout"),
])
async def test_a_close_the_relay_does_not_confirm_is_asked_again_until_it_does(real_engine, monkeypatch, answer):
    """Whatever kept the relay from confirming a close, the running app's loop asks again each
    round and the access is closed at the relay once it answers; the startup sweep asks too."""
    from celerp.services import cloud_entitlement
    from celerp.services import migration_xero_attachments as fetching
    from celerp.services.migrations import sweep_cleanup_tasks

    held = {"fetch-1": "connected"}
    asked, answers = [], [answer, answer, answer, lambda: httpx.Response(200, json={"status": "closed"})]

    async def request(method, path, **_kw):
        asked.append((method, path))
        response = answers.pop(0)() if answers else httpx.Response(404)
        if response is not None and response.status_code == 200 and response.json().get("status") == "closed":
            held["fetch-1"] = "closed"
        return response

    rounds = 0

    async def sleep(_s):
        nonlocal rounds
        rounds += 1
        if rounds > 4:
            raise asyncio.CancelledError

    monkeypatch.setattr(cloud_entitlement, "authenticated_request", request)
    monkeypatch.setattr(fetching.asyncio, "sleep", sleep)
    async with maker(real_engine)() as s:                 # a stop or a discard owes the close
        await fetching.owe_closes(["fetch-1"], s)
        await s.commit()
    assert await fetching.close_owed(["fetch-1"]) == 1   # never raises: stop and discard go on
    async with maker(real_engine)() as s:
        assert await sweep_cleanup_tasks(s) == 1          # the startup sweep asks too
    assert held == {"fetch-1": "connected"}
    with pytest.raises(asyncio.CancelledError):
        await fetching.fetch_loop()                       # the running app, no restart
    assert held == {"fetch-1": "closed"}
    assert asked == [("DELETE", "/xero-attachments/fetch-1")] * 4  # never asked once closed


@pytest.mark.parametrize("answer", [httpx.Response(200, json={"status": "closed"}), httpx.Response(404)],
                         ids=["closed", "unknown"])
async def test_a_close_the_relay_confirms_or_no_longer_knows_leaves_nothing_to_retry(real_engine, monkeypatch, answer):
    from celerp.models.migration import MigrationRelayClose
    from celerp.services import cloud_entitlement
    from celerp.services import migration_xero_attachments as fetching

    async def request(method, path, **_kw):
        return answer

    monkeypatch.setattr(cloud_entitlement, "authenticated_request", request)
    async with maker(real_engine)() as s:
        await fetching.owe_closes(["fetch-1"], s)
        await s.commit()
    assert await fetching.close_owed(["fetch-1"]) == 0
    async with maker(real_engine)() as s:
        assert (await s.scalars(select(MigrationRelayClose))).all() == []
