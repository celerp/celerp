# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Xero is read by one sign-in: the fetch reads every resource through the relay into the
scan store, writes one xero-snapshot.json and scans it.

The snapshot is the second job of the attachments fetch machine: one fetch row, one loop,
one relay client. A stand-in relay serves the fictitious company of the snapshot fixture the
way Xero's API pages it.

End conditions (test choices): a paged list, and the journal list, ends at the first read
giving fewer than PAGE_SIZE records; the next journal read starts at the highest
JournalNumber read so far; the trial balance is read once at each financial year end from
the year of the earliest journal through the last year end before the fetch. Progress is
saved after each read, so a pause resumes at the first unread page and never reads a stored
page again."""

from __future__ import annotations

import asyncio
import json
import re
import uuid
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import select

from company_backup_support import company, owner, token
from fixtures.manager_io.support import artifact
from celerp.importers.adapters.exports.xero import RECORD_IDS
from fixtures.xero_snapshot import build
from migration_support import FakeAdapter, Interrupted, assert_rebuilds_from_ledger, auth, count, fake_bytes, interrupt_after, maker, multipart, real_client, real_engine  # noqa: F401
from shipped_sources import shipped_sources, ui_sources
from test_company_reset_migration import _basic, _companyless
from ui.i18n import refusal_text, t

pytestmark = pytest.mark.timeout(240)

BASE = "/migrations/xero-snapshot"
R2 = "/migrations/start-company/xero-snapshot"
LIVE = ("signing_in", "fetching", "waiting")
NOT_GRANTED = "Xero access was not granted"
UPLOADED = "Xero is read by signing in, not from a file"


class FakeSnapshotRelay:
    """The relay's Xero routes with the fixture company behind them: create, status and
    close of the sign-in, and GET reads of each resource answered by `build.serve`."""

    def __init__(self, books: build.Books) -> None:
        self.books, self.held = books, build.records(books)
        self.fetches: dict[str, dict] = {}
        self.calls: list[tuple[str, str]] = []
        self.reads: list[tuple[str, dict]] = []
        self.limit_at: dict[tuple[str, str], httpx.Response] = {}   # (resource, page/offset/date) -> once
        self.status_for: dict[str, int] = {}
        self.on_read: dict[tuple[str, str], object] = {}            # (resource, cursor) -> async hook, once
        self.body_for: dict[str, object] = {}                       # resource -> body rewrite
        self.year_end = (12, 31)                                    # the organisation's, for its trial balances
        self.no_account = False
        self.down = False
        self.close_fails = False
        self.last: str | None = None

    def connect(self, fetch_id: str | None = None) -> None:
        self.fetches[fetch_id or self.last].update(status="connected", organisation=build.COMPANY,
                                                   tenant_id=build.ORGANISATION_ID)

    def decline(self, fetch_id: str | None = None) -> None:
        self.fetches[fetch_id or self.last].update(status="failed", error="access_denied")

    def expire(self, fetch_id: str | None = None) -> None:
        self.fetches[fetch_id or self.last].update(status="expired", error="")

    def creates(self) -> int:
        return sum(1 for c in self.calls if c == ("POST", "/xero-attachments"))

    async def request(self, method, path, *, json=None, params=None, total_s=35, content=None):
        if self.no_account:
            return None
        if self.down:
            raise httpx.ConnectError("relay unreachable")
        self.calls.append((method, path))
        if (method, path) == ("POST", "/xero-attachments"):
            fetch = {"id": str(uuid.uuid4()), "status": "signing_in", "organisation": "", "tenant_id": None,
                     "error": ""}
            self.fetches[fetch["id"]], self.last = fetch, fetch["id"]
            return httpx.Response(201, json=self._view(fetch))
        parts = path.strip("/").split("/", 3)
        fetch = self.fetches.get(parts[1])
        if fetch is None:
            return httpx.Response(404, json={"detail": "Xero fetch not found"})
        if method == "DELETE":
            if self.close_fails:
                raise httpx.ConnectError("relay unreachable")
            fetch["status"] = "closed"
            return httpx.Response(200, json=self._view(fetch))
        if len(parts) == 2:
            return httpx.Response(200, json=self._view(fetch))
        if fetch["status"] != "connected":
            return httpx.Response(409, json={"detail": f"Xero access {fetch['status']}"})
        resource = parts[3]
        read = {str(k): str(v) for k, v in (params or {}).items()}
        cursor = next(iter(read.values()), "")
        if (resource, cursor) in self.limit_at:
            return self.limit_at.pop((resource, cursor))
        if resource in self.status_for:
            return httpx.Response(self.status_for[resource], json={"Title": "Xero said no"})
        hook = self.on_read.pop((resource, cursor), None)
        if hook is not None:
            await hook()
        self.reads.append((resource, read))
        body = build.serve(resource, read, self.books, self.held, self.year_end)
        rewrite = self.body_for.get(resource)
        return httpx.Response(200, json=rewrite(body) if rewrite else body)

    @staticmethod
    def _view(fetch: dict) -> dict:
        out = {k: fetch[k] for k in ("id", "status", "organisation", "tenant_id", "error")}
        if fetch["status"] == "signing_in":
            out["authorize_url"] = f"https://login.xero.com/identity/connect/authorize?state={fetch['id']}"
        return out


def _every_read(books: build.Books, on: date | None = None) -> list[tuple[str, dict]]:
    """Every read a fetch makes on `on` (today unless given)."""
    on = on or datetime.now(timezone.utc).date()
    return [(resource, page["params"]) for resource, pages in build.pages(books, on).items() for page in pages]


@pytest.fixture
def books():
    return build.simulate()


@pytest.fixture
def relay(monkeypatch, books):
    from celerp.services import cloud_entitlement
    fake = FakeSnapshotRelay(books)
    monkeypatch.setattr(cloud_entitlement, "authenticated_request", fake.request)
    return fake


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    from celerp.config import settings
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    return tmp_path


@pytest.fixture
def scanned(monkeypatch):
    """Every scan the store makes, by `create_scan` or `scan_reserved`."""
    from celerp.services import migration_scan_store as store
    calls: list[str] = []
    for name in ("create_scan", "scan_reserved"):
        real = getattr(store, name)

        def spy(*a, _real=real, _name=name, **kw):
            calls.append(_name)
            return _real(*a, **kw)
        monkeypatch.setattr(store, name, spy)
    return calls


def _books_name(email: str | None) -> str:
    return f"Books of {email or 'the owner'}"


async def _company_owner(engine, email: str | None = None):
    """A user with a company and their token; the installation owner unless `email` is given."""
    boss = await owner(engine) if email is None else await owner(engine, email, "Other")
    co = await company(engine, boss, _books_name(email), (email or "owner").split("@")[0])
    return boss, co, auth(await token(engine, boss, co))


async def _reset_company(client, engine, boss, co, email: str | None = None) -> None:
    """Reset a company made by _company_owner, so a later _companyless finds no company."""
    r = await client.post("/companies/me/reset", json={"company_name": _books_name(email)},
                          headers=auth(await token(engine, boss, co)))
    assert r.status_code == 200, r.text


async def _advance(fetch_id: str, now: datetime | None = None) -> None:
    from celerp.services import migration_xero_attachments as fetching
    await fetching.advance(uuid.UUID(fetch_id), now=now)


async def _row(engine, fetch_id: str):
    from celerp.models.migration import MigrationAttachmentFetch
    async with maker(engine)() as s:
        return await s.get(MigrationAttachmentFetch, uuid.UUID(fetch_id))


async def _view(client, fetch_id: str, headers: dict, base: str = BASE) -> dict:
    r = await client.get(f"{base}/{fetch_id}", headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


async def _reviewed(client, fetch_id: str, headers: dict, base: str = BASE) -> dict:
    """The body of a confirm or stop: the operation the fetch shows now."""
    return {"operation_id": (await _view(client, fetch_id, headers, base))["operation_id"]}


async def _confirmed(client, relay, headers: dict, base: str = BASE) -> str:
    """Start, sign in at Xero, see the organisation and confirm: the fetch is reading."""
    started = await client.post(base, headers=headers)
    assert started.status_code in (200, 201), started.text
    view = started.json()
    assert view["status"] == "signing_in" and view["authorize_url"]
    fetch_id = view["fetch_id"]
    relay.connect()
    await _advance(fetch_id)
    seen = await _view(client, fetch_id, headers, base)
    assert seen["status"] == "confirming" and seen["organisation"] == build.COMPANY
    confirmed = await client.post(f"{base}/{fetch_id}/confirm", headers=headers, json={"operation_id": seen["operation_id"]})
    assert confirmed.status_code == 200 and confirmed.json()["status"] == "fetching", confirmed.text
    return fetch_id


async def _run_out(client, fetch_id: str, headers: dict, now: datetime, base: str = BASE) -> dict:
    for step in range(60):
        await _advance(fetch_id, now + timedelta(minutes=10 * step))
        view = await _view(client, fetch_id, headers, base)
        if view["status"] not in LIVE:
            return view
    raise AssertionError(f"the fetch never ended: {view}")


def _parts_gone(token: str | None) -> None:
    from celerp.services import migration_scan_store as store
    assert token and not (store._scans_root() / token).exists()


def _snapshot_files(root) -> list:
    return [p for p in root.rglob("*") if p.is_file() and b'"InvoiceID"' in p.read_bytes()]


# ── Starting a fetch ─────────────────────────────────────────────────────────


async def test_xero_fetch_requires_celerp_account(real_engine, real_client, relay, data_dir):
    relay.no_account = True
    await _companyless(real_client, real_engine)
    refused = await real_client.post(R2, headers=_basic())
    assert refused.status_code == 428
    assert t("migration.xero_att_account_needed") in refusal_text(refused.json()["detail"])
    _, _, headers = await _company_owner(real_engine, "other@example.com")
    refused = await real_client.post(BASE, headers=headers)
    assert refused.status_code == 428
    assert t("migration.xero_att_account_needed") in refusal_text(refused.json()["detail"])
    assert await count(real_engine, "migration_attachment_fetches") == 0


async def test_xero_snapshot_start_refusals(real_engine, real_client, relay, data_dir):
    _, _, headers = await _company_owner(real_engine)
    relay.no_account = True
    refused = await real_client.post(BASE, headers=headers)
    assert refused.status_code == 428
    assert t("migration.xero_att_account_needed") in refusal_text(refused.json()["detail"])
    relay.no_account, relay.down = False, True
    refused = await real_client.post(BASE, headers=headers)
    assert refused.status_code >= 400
    assert t("migration.xero_att_unconfirmed") in refusal_text(refused.json()["detail"])
    relay.down = False
    # Bootstrap and several mode offer no Xero fetch: the wizard states the reason (J4).
    for path in ("/migrations/bootstrap/xero-snapshot", "/migrations/several/xero-snapshot"):
        assert (await real_client.post(path)).status_code in (404, 405)
        assert (await real_client.post(path, headers=headers)).status_code in (404, 405)
    assert await count(real_engine, "migration_attachment_fetches") == 0

    # Two Starts at once by one user leave one fetch, and both answer with it.
    first, second = await asyncio.gather(real_client.post(BASE, headers=headers),
                                         real_client.post(BASE, headers=headers))
    assert first.status_code in (200, 201) and second.status_code in (200, 201), (first.text, second.text)
    assert first.json()["fetch_id"] == second.json()["fetch_id"]
    assert first.json()["operation_id"] == second.json()["operation_id"]  # one operation, so one sign-in to act on
    assert await count(real_engine, "migration_attachment_fetches") == 1


async def test_xero_snapshot_reserve_failure_refuses_start(real_engine, real_client, relay, data_dir, monkeypatch):
    from celerp.services import migration_scan_store as store
    _, _, headers = await _company_owner(real_engine)

    def unwritable(*args, **kwargs):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(store, "_write_json", unwritable)
    refused = await real_client.post(BASE, headers=headers)
    assert refused.status_code == 500
    assert t(store.STORE_FAILED) in refusal_text(refused.json()["detail"])
    assert await count(real_engine, "migration_attachment_fetches") == 0
    scans = data_dir / "migration_scans"
    assert not scans.exists() or not any(scans.iterdir())


async def test_xero_snapshot_owner_isolated(real_engine, real_client, relay, data_dir):
    _, _, headers = await _company_owner(real_engine)
    started = (await real_client.post(BASE, headers=headers)).json()
    _, _, stranger = await _company_owner(real_engine, "other@example.com")
    for method, suffix in (("GET", ""), ("POST", "/confirm"), ("POST", "/stop")):
        r = await real_client.request(method, f"{BASE}/{started['fetch_id']}{suffix}", headers=stranger,
                                      json={"operation_id": started["operation_id"]} if suffix else None)
        assert r.status_code == 404, (suffix, r.text)
    assert (await real_client.get(f"{BASE}/{uuid.uuid4()}", headers=headers)).status_code == 404
    assert (await _view(real_client, started["fetch_id"], headers))["status"] == "signing_in"


async def test_xero_read_belongs_to_the_company_it_was_started_in(real_engine, real_client, relay, data_dir, monkeypatch):
    """One login, two companies: a read started in company B, run to its end, and a file
    uploaded there never take over, replace or delete company A's read, open or finished,
    and each company sees only its own read and its own scans."""
    from celerp.importers.adapters import registry
    boss = await owner(real_engine)
    co_a = await company(real_engine, boss, "Books A", "a")
    co_b = await company(real_engine, boss, "Books B", "b")
    a, b = auth(await token(real_engine, boss, co_a)), auth(await token(real_engine, boss, co_b))

    fetch_a = await _confirmed(real_client, relay, a)
    open_b = (await real_client.post(BASE, headers=b)).json()
    assert open_b["fetch_id"] != fetch_a and open_b["status"] == "signing_in"
    assert open_b["operation_id"] != (await _view(real_client, fetch_a, a))["operation_id"]
    assert (await _view(real_client, fetch_a, a))["status"] == "fetching"
    for theirs, headers in ((fetch_a, b), (open_b["fetch_id"], a)):
        assert (await real_client.get(f"{BASE}/{theirs}", headers=headers)).status_code == 404

    now = datetime.now(timezone.utc)
    done = await _run_out(real_client, fetch_a, a, now)
    assert done["status"] == "done", done
    stopped = await real_client.post(f"{BASE}/{open_b['fetch_id']}/stop", headers=b,
                                     json={"operation_id": open_b["operation_id"]})
    assert stopped.status_code == 200, stopped.text
    assert await _confirmed(real_client, relay, b) == open_b["fetch_id"]  # started again in place
    done_b = await _run_out(real_client, open_b["fetch_id"], b, now)
    assert done_b["status"] == "done", done_b
    monkeypatch.setattr(registry, "_ADAPTERS", (*registry._ADAPTERS, FakeAdapter()))
    upload_b = await real_client.post("/migrations/scan", headers=b, files=multipart(("books.fake", fake_bytes())))
    assert upload_b.status_code == 200, upload_b.text

    async def scan_read(scan_token: str, headers: dict):
        return await real_client.post("/migrations/scan/read", headers=headers, json={"scan_token": scan_token})
    assert await _view(real_client, fetch_a, a) == done
    assert (await scan_read(done["scan_token"], a)).status_code == 200, "company B deleted company A's finished read"
    assert (await scan_read(upload_b.json()["scan_token"], b)).status_code == 200
    for theirs, headers in ((done["scan_token"], b), (upload_b.json()["scan_token"], a)):
        assert (await scan_read(theirs, headers)).status_code == 410


async def test_xero_snapshot_confirm_and_stop_act_only_on_the_read_reviewed(real_engine, real_client, relay, data_dir):
    """Confirm and Stop carry the operation the person reviewed. A tab left open on a read
    that was stopped and started again (same fetch, new operation) is refused with what to
    do next, and the read that replaced it is left exactly as it was."""
    _, _, headers = await _company_owner(real_engine)
    first = (await real_client.post(BASE, headers=headers)).json()
    fetch_id, reviewed = first["fetch_id"], first["operation_id"]
    relay.connect()
    await _advance(fetch_id)
    assert (await _view(real_client, fetch_id, headers))["status"] == "confirming"
    for action in ("confirm", "stop"):  # an action that names no operation is refused
        assert (await real_client.post(f"{BASE}/{fetch_id}/{action}", headers=headers)).status_code == 422
    stopped = await real_client.post(f"{BASE}/{fetch_id}/stop", headers=headers, json={"operation_id": reviewed})
    assert stopped.status_code == 200 and stopped.json()["status"] == "stopped", stopped.text
    second = (await real_client.post(BASE, headers=headers)).json()
    assert second["fetch_id"] == fetch_id and second["operation_id"] != reviewed
    relay.connect()
    await _advance(fetch_id)
    for action in ("confirm", "stop"):
        late = await real_client.post(f"{BASE}/{fetch_id}/{action}", headers=headers, json={"operation_id": reviewed})
        assert late.status_code == 409, late.text
        assert refusal_text(late.json()["detail"]) == t("migration.xero_att_operation_changed")
        row = await _row(real_engine, fetch_id)
        assert (str(row.operation_id), row.status, row.bound_tenant_id) == (second["operation_id"], "confirming", None)
    confirmed = await real_client.post(f"{BASE}/{fetch_id}/confirm", headers=headers,
                                       json={"operation_id": second["operation_id"]})
    assert confirmed.status_code == 200 and confirmed.json()["status"] == "fetching", confirmed.text


async def test_xero_routes_by_wizard_mode(real_engine, real_client, relay, data_dir):
    # R1 bootstrap: not offered, no user exists to own the fetch.
    assert (await real_client.post("/migrations/bootstrap/xero-snapshot")).status_code in (404, 405)
    # R2 start-company: basic credentials of a login with no company.
    boss = await _companyless(real_client, real_engine)
    assert (await real_client.post(R2)).status_code == 401
    assert (await real_client.post(R2, headers=_basic(password="not-the-password"))).status_code == 401
    started = await real_client.post(R2, headers=_basic())
    assert started.status_code in (200, 201), started.text
    fetch_id = started.json()["fetch_id"]
    assert (await _view(real_client, fetch_id, _basic(), R2))["status"] == "signing_in"
    row = await _row(real_engine, fetch_id)
    assert row.started_by_user_id == boss and row.migration_run_id is None and row.job == "snapshot"
    # R3 company: needs the signed-in owner.
    assert (await real_client.post(BASE)).status_code == 401
    _, _, company_headers = await _company_owner(real_engine, "other@example.com")
    in_company = (await real_client.post(BASE, headers=company_headers)).json()
    # Each route reads only the caller's own fetch.
    assert (await real_client.get(f"{BASE}/{fetch_id}", headers=company_headers)).status_code == 404
    assert (await real_client.get(f"{R2}/{in_company['fetch_id']}", headers=_basic())).status_code == 404
    # R4 several: not offered, several mode moves one file per client.
    assert (await real_client.post("/migrations/several/xero-snapshot", headers=company_headers)).status_code in (
        404, 405)
    # A company-less login stops its own read; a stop by the company owner finds nothing.
    reviewed = await _reviewed(real_client, fetch_id, _basic(), R2)
    assert (await real_client.post(f"{BASE}/{fetch_id}/stop", headers=company_headers, json=reviewed)).status_code == 404
    assert (await real_client.post(f"{R2}/{fetch_id}/stop", json=reviewed)).status_code == 401
    stopped = await real_client.post(f"{R2}/{fetch_id}/stop", headers=_basic(), json=reviewed)
    assert stopped.status_code == 200 and stopped.json()["status"] == "stopped", stopped.text
    assert (await _row(real_engine, fetch_id)).status == "stopped"


# ── Reading ──────────────────────────────────────────────────────────────────


async def test_xero_snapshot_fetch_pages_and_resumes_on_429(real_engine, real_client, relay, data_dir, books):
    _, _, headers = await _company_owner(real_engine)
    fetch_id = await _confirmed(real_client, relay, headers)
    relay.limit_at[("Invoices", "3")] = httpx.Response(429, headers={"retry-after": "120"},
                                                       json={"Title": "Rate limit exceeded"})
    now = datetime.now(timezone.utc)
    await _advance(fetch_id, now)
    assert relay.reads[-1] == ("Invoices", {"page": "2", **build.READ_PARAMS["Invoices"]})
    assert (await _view(real_client, fetch_id, headers))["status"] == "fetching"
    # Nothing is asked of Xero again before Retry-After runs out.
    reads = len(relay.reads)
    await _advance(fetch_id, now + timedelta(seconds=60))
    assert len(relay.reads) == reads
    # A second Start returns the fetch under way; no new sign-in is made.
    again = (await real_client.post(BASE, headers=headers)).json()
    assert again["fetch_id"] == fetch_id and again["status"] == "fetching" and relay.creates() == 1
    done = await _run_out(real_client, fetch_id, headers, now + timedelta(seconds=121))
    assert done["status"] == "done", done
    assert relay.reads == _every_read(books)  # every page once, in order, from page 3 on after the pause


async def test_a_xero_read_stores_and_assembles_its_pages_off_the_event_loop(real_engine, real_client, relay,
                                                                           data_dir, monkeypatch):
    """Storing a page, assembling the snapshot and hashing it to scan it read and write files of
    up to the snapshot limit; done on the event loop, every route of the app waits for them."""
    from celerp.services import migration_scan_store as store
    real_write, real_hash, on_loop = store.write_part, store.file_sha256, []

    def off_loop(what):
        try:
            asyncio.get_running_loop()
            on_loop.append(what)
        except RuntimeError:
            pass

    def write_part(token, name, data, *, owner):
        off_loop(name)
        return real_write(token, name, data, owner=owner)

    def file_sha256(path):
        off_loop(f"hash {path.name}")
        return real_hash(path)
    monkeypatch.setattr(store, "write_part", write_part)
    monkeypatch.setattr(store, "file_sha256", file_sha256)
    _, _, headers = await _company_owner(real_engine)
    fetch_id = await _confirmed(real_client, relay, headers)
    done = await _run_out(real_client, fetch_id, headers, datetime.now(timezone.utc))
    assert done["status"] == "done", done
    assert len(relay.reads) > 1
    assert on_loop == []


async def test_snapshot_refused_part_recorded_not_readable(real_engine, real_client, relay, data_dir, scanned):
    """Xero may refuse overpayments or prepayments under the granted access: the fetch
    records the part as not readable and goes on, and the scan still opens."""
    from celerp.services import migration_scan_store as store
    boss, co, headers = await _company_owner(real_engine)
    fetch_id = await _confirmed(real_client, relay, headers)
    relay.status_for["Prepayments"] = 403
    done = await _run_out(real_client, fetch_id, headers, datetime.now(timezone.utc))
    assert done["status"] == "done" and scanned == ["scan_reserved"], done
    assert not [r for r, _ in relay.reads if r == "Prepayments"]
    assert [r for r, _ in relay.reads if r == "Overpayments"]
    snapshot = json.loads(store.load_scan(done["scan_token"], owner=store.company_owner(boss, co)).artifacts[0].path.read_bytes())
    assert snapshot["unreadable"] == ["Prepayments"] and snapshot["pages"]["Prepayments"] == []


_UNSUPPORTED = "Unsupported query parameter for this Xero operation."


def _refusal_text(part: str, door: str) -> str:
    return {"403": t("migration.xero_read_refused", part=part),
            "400": t("migration.xero_read_blocked", part=part, detail=_UNSUPPORTED),
            "unusable": t("migration.xero_read_unusable", part=part)}[door]


@pytest.mark.parametrize("door, refusal, shown", [
    ("Xero 403", ("Payments", 403), "403"),
    ("Xero 403 on a report", ("Reports/TrialBalance", 403), "403"),
    ("relay 400", (("Payments", "1"), httpx.Response(400, json={"detail": _UNSUPPORTED})), "400"),
    ("200 without its list", (("Payments", "1"), httpx.Response(200, json={"Status": "OK"})), "unusable"),
    ("200 that is not JSON", (("Invoices", "2"), httpx.Response(200, content=b"<html>Service unavailable</html>")),
     "unusable"),
    ("200 that is not an object", (("Accounts", ""), httpx.Response(200, json=[])), "unusable"),
])
async def test_xero_refusal_ends_the_read_with_its_reason_and_next_step(real_engine, real_client, relay, data_dir,
                                                                        door, refusal, shown):
    """An answer asking again will not lift by itself (any 403 outside Overpayments and
    Prepayments, a relay 4xx, a 200 without the list asked for, not JSON or not an object)
    ends the read at once: the page names the part, why and what to do, offers to connect
    again, deletes what was read and never asks Xero again by itself."""
    _, _, headers = await _company_owner(real_engine)
    fetch_id = await _confirmed(real_client, relay, headers)
    target, answer = refusal
    if isinstance(answer, int):
        relay.status_for[target] = answer
        part = target
    else:
        relay.limit_at[target] = answer
        part = target[0]
    token = (await _row(real_engine, fetch_id)).scan_token
    now = datetime.now(timezone.utc)
    await _advance(fetch_id, now)
    view = await _view(real_client, fetch_id, headers)
    assert (view["status"], view["error"], view["next_action"]) == ("failed", _refusal_text(part, shown), "connect"), \
        (door, view)
    _parts_gone(token)
    asked = len(relay.calls)
    for day in (0, 3, 30):
        await _advance(fetch_id, now + timedelta(days=day, minutes=10))
    assert len(relay.calls) == asked and await _view(real_client, fetch_id, headers) == view, door


@pytest.mark.parametrize("door, shown", [
    ("relay older than the app", "migration.xero_snapshot_relay_behind"),
    ("relay no longer knows the read", "migration.xero_snapshot_not_granted"),
])
async def test_a_relay_404_on_a_books_read_says_why(real_engine, real_client, relay, data_dir, door, shown):
    """A relay released before the app does not serve the books reads (404) while it still
    knows the sign-in: the read says the online service is not updated yet, never that Xero
    access was not granted. A relay that no longer knows the sign-in at all keeps the
    not-granted reason."""
    _, _, headers = await _company_owner(real_engine)
    fetch_id = await _confirmed(real_client, relay, headers)
    if shown.endswith("relay_behind"):
        relay.status_for["Accounts"] = 404
    else:
        relay.fetches.pop((await _row(real_engine, fetch_id)).cloud_id)
    await _advance(fetch_id, datetime.now(timezone.utc))
    view = await _view(real_client, fetch_id, headers)
    assert (view["status"], view["error"]) == ("failed", t(shown)), (door, view)


@pytest.mark.parametrize("door, failure", [
    ("Xero 500", ("Payments", 500)),
    ("relay busy 503", ("Payments", 503)),
    ("no answer", ("down", True)),
])
async def test_xero_failure_that_may_pass_retries_quietly_and_carries_on(real_engine, real_client, relay, data_dir,
                                                                         books, door, failure):
    """A failure that may pass by itself (no answer, a 5xx) asks again every RETRY_S without
    a message, keeps the pages read, and the read carries on once it passes."""
    from celerp.services import migration_scan_store as store
    from celerp.services import migration_xero_attachments as fetching
    _, _, headers = await _company_owner(real_engine)
    fetch_id = await _confirmed(real_client, relay, headers)
    target, answer = failure
    if target == "down":
        relay.down = True
    else:
        relay.status_for[target] = answer
    now = datetime.now(timezone.utc)
    for n in range(1, fetching.RETRY_LIMIT):
        await _advance(fetch_id, now + timedelta(seconds=n * (fetching.RETRY_S + 1)))
        view = await _view(real_client, fetch_id, headers)
        assert (view["status"], view["error"]) == ("fetching", ""), (door, view)
    assert store._scans_root().joinpath((await _row(real_engine, fetch_id)).scan_token).exists()
    relay.status_for, relay.down = {}, False
    later = now + timedelta(days=1)
    done = await _run_out(real_client, fetch_id, headers, later)
    assert done["status"] == "done" and not done["error"], done
    assert relay.reads == _every_read(books, later.date())


async def test_xero_failure_that_never_passes_ends_the_read_after_its_bound(real_engine, real_client, relay,
                                                                           data_dir):
    """Retrying is bounded: after RETRY_LIMIT failures in a row the read ends, naming the
    part and what to do, and Xero is not asked again."""
    from celerp.services import migration_xero_attachments as fetching
    _, _, headers = await _company_owner(real_engine)
    fetch_id = await _confirmed(real_client, relay, headers)
    relay.status_for["Payments"] = 502
    now = datetime.now(timezone.utc)
    for n in range(fetching.RETRY_LIMIT + 1):
        await _advance(fetch_id, now + timedelta(seconds=n * (fetching.RETRY_S + 1)))
    view = await _view(real_client, fetch_id, headers)
    shown = t("migration.xero_read_no_answer", part="Payments", hours=fetching.RETRY_S * fetching.RETRY_LIMIT // 3600)
    assert (view["status"], view["error"], view["next_action"]) == ("failed", shown, "connect"), view
    asked = len(relay.calls)
    await _advance(fetch_id, now + timedelta(days=2))
    assert len(relay.calls) == asked


async def test_snapshot_refused_part_not_asked_again_after_a_pause(real_engine, real_client, relay, data_dir):
    """A part Xero refused stays passed over when the fetch pauses on the next part and
    resumes: it is asked for once and recorded once."""
    from celerp.services import migration_scan_store as store
    boss, co, headers = await _company_owner(real_engine)
    fetch_id = await _confirmed(real_client, relay, headers)
    relay.status_for["Overpayments"] = 403
    relay.limit_at[("Prepayments", "1")] = httpx.Response(429, headers={"retry-after": "30"})
    now = datetime.now(timezone.utc)
    await _advance(fetch_id, now)
    # One round read on past the refused part to the pause.
    assert (await _view(real_client, fetch_id, headers))["status"] == "fetching" and not relay.limit_at
    done = await _run_out(real_client, fetch_id, headers, now + timedelta(seconds=31))
    assert done["status"] == "done", done
    asked = [path for method, path in relay.calls if method == "GET" and path.endswith("/Overpayments")]
    assert len(asked) == 1
    snapshot = json.loads(store.load_scan(done["scan_token"], owner=store.company_owner(boss, co)).artifacts[0].path.read_bytes())
    assert snapshot["unreadable"] == ["Overpayments"]


async def test_snapshot_trial_balance_per_date(real_engine, real_client, relay, data_dir, books):
    _, _, headers = await _company_owner(real_engine)
    fetch_id = await _confirmed(real_client, relay, headers)
    relay.limit_at[("Reports/TrialBalance", "2024-12-31")] = httpx.Response(429, headers={"retry-after": "30"})
    now = datetime.now(timezone.utc)
    await _advance(fetch_id, now)
    assert relay.reads[-1] == ("Reports/TrialBalance", {"date": "2023-12-31"})
    assert (await _run_out(real_client, fetch_id, headers, now + timedelta(seconds=31)))["status"] == "done"
    dates = [p for r, p in relay.reads if r == "Reports/TrialBalance"]
    assert dates == [page["params"] for page in build.pages(books, now.date())["Reports/TrialBalance"]]


async def test_xero_books_equal_xeros_trial_balance_at_the_read(real_engine, real_client, relay, data_dir, books):
    """A read made during a financial year reads one more trial balance at the read, and one at
    the latest record when that is dated after the read (here on the year end, read once): the
    bank transfers since the last year end (counted, never posted from the records) are
    corrected, so the imported balances equal Xero's at the read, at the latest record and at
    every year end before them."""
    from celerp.importers.adapters.exports.xero import read_xero
    from celerp.services import migration_scan_store as store
    boss, co, headers = await _company_owner(real_engine)
    fetch_id = await _confirmed(real_client, relay, headers)
    read_on, last = date(2025, 12, 15), max(j.on for j in books.journals)
    assert last == date(2025, 12, 31)
    done = await _run_out(real_client, fetch_id, headers, datetime(2025, 12, 15, 12, tzinfo=timezone.utc))
    assert done["status"] == "done", done
    assert [p["date"] for r, p in relay.reads if r == "Reports/TrialBalance"] == ["2023-12-31", "2024-12-31",
                                                                                  "2025-12-15", "2025-12-31"]
    assert relay.reads == _every_read(books, read_on)
    assert any(j.source == "Bank Transfer" and date(2025, 1, 1) <= j.on <= read_on for j in books.journals)
    book = read_xero(store.load_scan(done["scan_token"], owner=store.company_owner(boss, co)).artifacts)
    for on in (date(2023, 12, 31), date(2024, 12, 31), read_on, last):
        assert _held(book, on) == {c: v for c, v in books.balances(on).items() if v}, on


def _held(book, on: date) -> dict[str, Decimal]:
    """Each account's balance in the imported ledger at *on*, zero balances left out."""
    held: dict[str, Decimal] = defaultdict(Decimal)
    for j in book.journals:
        if j.date <= on:
            for ln in j.lines:
                held[ln.account] += ln.amount
    return {c: v for c, v in held.items() if v}


async def test_xero_read_before_a_future_dated_record_migrates(real_engine, monkeypatch, tmp_path, books):
    """Xero lets a user date an invoice or bill after the day of the read. The read holds those
    records and its last trial balance counts them, so a correct import passes every check."""
    from test_migration_e2e import _passing, migrate_set
    read_on = date(2025, 12, 15)
    assert any(j.on > read_on for j in books.journals)
    data = json.dumps(build.snapshot(books, read=build.pages(books, read_on))).encode()
    run, rejected = await migrate_set(real_engine, [("xero-snapshot.json", data)], {"mode": "full_history"},
                                      monkeypatch, tmp_path, fetched=True)
    assert [r for r in run.reconciliation["rows"] if r["result"] not in ("pass", "rounding")] == []
    _passing(run)


async def test_xero_document_paid_by_a_prepayment_is_as_open_in_celerp_as_in_xero(real_engine, monkeypatch, tmp_path):
    """An invoice and a bill each part paid in Xero from the contact's prepayment arrive in
    Celerp owing what Xero shows as still due, with every check of the import passing: nothing
    is left for the user to apply by hand."""
    from test_migration_e2e import _passing, _projections, migrate_set
    books = build.every_kind(build.simulate(transfers=False))
    paid = {number: amount for _, number, amount, _ in books.allocations}
    due = {d.number: d.total - d.paid for d in books.documents if d.number in paid}
    assert len(due) == 2 and all(due.values()) and {d.sales for d in books.documents if d.number in paid} == {True, False}
    run, rejected = await migrate_set(real_engine, [("xero-snapshot.json", build.snapshot_bytes(books))],
                                      {"mode": "full_history"}, monkeypatch, tmp_path, fetched=True)
    assert rejected == []
    _passing(run)
    docs = {state.get("doc_number"): state for state in (await _projections(real_engine, run, "doc")).values()}
    assert {number: Decimal(str(docs[number]["amount_outstanding"])) for number in due} == due
    assert all(any(Decimal(str(p["amount"])) == paid[number] for p in docs[number]["payments"]) for number in due)


def test_xero_read_mid_year_equals_xero_at_the_read_and_the_latest_record(tmp_path, books):
    """Two trial balances in one financial year (the read, then a record dated after it) are
    both that year so far: the imported balances equal Xero's at each, bank transfers since
    the last year end included."""
    from celerp.importers.adapters.exports.xero import read_xero
    read_on, last = date(2025, 12, 15), max(j.on for j in books.journals)
    read = build.pages(books, read_on)
    assert [p["params"]["date"] for p in read["Reports/TrialBalance"]][-2:] == [read_on.isoformat(), last.isoformat()]
    book = read_xero(_artifacts(tmp_path, build.snapshot(books, read=read)))
    for on in (read_on, last):
        assert _held(book, on) == {c: v for c, v in books.balances(on).items() if v}, on


@pytest.mark.parametrize("org_year_end", [None, (13, 31), (True, 31)])
def test_xero_trial_balances_without_a_year_end_use_the_company_fiscal_year(tmp_path, books, org_year_end):
    """An organisation that gives Xero no valid financial year end still imports: the trial
    balances are grouped by the company's fiscal year start the read used, every one ties to
    Xero, and the scan says which start was used and how to change it."""
    from celerp.importers.adapters.exports import xero
    from celerp.importers.adapters.exports.adapter import XeroAdapter
    from celerp.importers.adapters.exports.xero import read_xero
    payload = build.snapshot(books)
    organisation = payload["pages"]["Organisation"][0]["body"]["Organisations"][0]
    for field, value in zip(("FinancialYearEndMonth", "FinancialYearEndDay"), org_year_end or (None, None)):
        organisation[field] = value
    payload["fiscal_year_start"] = "01-01"
    book = read_xero(_artifacts(tmp_path, payload))
    assert book.year_start_assumed == 1
    for page in payload["pages"]["Reports/TrialBalance"]:
        on = date.fromisoformat(page["params"]["date"])
        assert _held(book, on) == {c: v for c, v in books.balances(on).items() if v}, on
    rows = [r for r in XeroAdapter().inspect(_artifacts(tmp_path, payload)).coverage if r.source_type == xero.YEAR_END]
    assert len(rows) == 1 and "January 1" in rows[0].note and "Settings after the import" in rows[0].note, rows


def test_xero_year_end_wins_over_the_company_fiscal_year(tmp_path, books):
    """Xero's own financial year end always groups the trial balances; the company setting the
    read carried is not used and the scan carries no year end notice."""
    from celerp.importers.adapters.exports import xero
    from celerp.importers.adapters.exports.adapter import XeroAdapter
    from celerp.importers.adapters.exports.xero import read_xero
    payload = {**build.snapshot(books), "fiscal_year_start": "07-01"}
    book = read_xero(_artifacts(tmp_path, payload))
    assert book.year_start_assumed is None
    for page in payload["pages"]["Reports/TrialBalance"]:
        on = date.fromisoformat(page["params"]["date"])
        assert _held(book, on) == {c: v for c, v in books.balances(on).items() if v}, on
    assert xero.YEAR_END not in {r.source_type for r in XeroAdapter().inspect(_artifacts(tmp_path, payload)).coverage}


@pytest.mark.parametrize(("organisation", "start", "ends"), [
    ({"FinancialYearEndMonth": 6, "FinancialYearEndDay": 30}, "01-01", ((6, 30), None)),
    ({}, None, ((12, 31), 1)),
    ({}, "07-01", ((6, 31), 7)),
    ({}, "03-01", ((2, 31), 3)),
    ({"FinancialYearEndMonth": 0, "FinancialYearEndDay": 31}, "01-01", ((12, 31), 1)),
    ({"FinancialYearEndMonth": 6, "FinancialYearEndDay": "30"}, "04-01", ((3, 31), 4)),
])
def test_xero_year_end_resolves_from_xero_else_the_company_setting(organisation, start, ends):
    from celerp.importers.adapters.exports.xero import year_end
    assert year_end(organisation, start) == ends


@pytest.mark.parametrize(("last", "dates"), [
    # No record after the read: year ends, then the read.
    ("2025-06-01", ["2023-12-31", "2024-12-31", "2025-12-15"]),
    # The latest record on the day of the read: one read there, never two.
    ("2025-12-15", ["2023-12-31", "2024-12-31", "2025-12-15"]),
    # A record after the read, inside the year: the read, then that record.
    ("2025-12-20", ["2023-12-31", "2024-12-31", "2025-12-15", "2025-12-20"]),
    # The latest record on the coming year end: one read there, never two.
    ("2025-12-31", ["2023-12-31", "2024-12-31", "2025-12-15", "2025-12-31"]),
    # The latest record past the coming year end: the read, that year end, then the record.
    ("2026-01-10", ["2023-12-31", "2024-12-31", "2025-12-15", "2025-12-31", "2026-01-10"]),
])
def test_xero_trial_balance_dates_reach_the_latest_record(last, dates):
    from types import SimpleNamespace
    from celerp.services.migration_xero_attachments import _Fetch
    fetch = SimpleNamespace(progress={"year_end": [12, 31], "first_date": "2023-03-01", "last_date": last},
                            now=datetime(2025, 12, 15, 12, tzinfo=timezone.utc))
    assert [on.isoformat() for on in _Fetch._balance_dates(fetch)] == dates


def test_xero_trial_balance_dates_hold_when_the_read_resumes_the_next_day():
    """A trial balance read paused at one date and resumed after midnight reads the same dates:
    the read's date is the day the trial balances were first asked for, so no date the paused
    read counted on is dropped or moved."""
    from types import SimpleNamespace
    from celerp.services.migration_xero_attachments import _Fetch
    fetch = SimpleNamespace(progress={"year_end": [12, 31], "first_date": "2023-03-01", "last_date": "2025-12-31"},
                            now=datetime(2025, 12, 30, 23, 50, tzinfo=timezone.utc))
    started = _Fetch._balance_dates(fetch)
    assert [on.isoformat() for on in started] == ["2023-12-31", "2024-12-31", "2025-12-30", "2025-12-31"]
    fetch.now = datetime(2025, 12, 31, 0, 10, tzinfo=timezone.utc)
    assert _Fetch._balance_dates(fetch) == started


async def test_xero_page_without_a_list_ends_that_part(real_engine, real_client, relay, data_dir, books):
    """A page whose list Xero sends as null holds no records: that part ends there and the
    fetch reads on to the next one."""
    _, _, headers = await _company_owner(real_engine)
    relay.body_for["Prepayments"] = lambda body: {**body, "Prepayments": None}
    fetch_id = await _confirmed(real_client, relay, headers)
    await _run_out(real_client, fetch_id, headers, datetime.now(timezone.utc))
    assert [p for r, p in relay.reads if r == "Prepayments"] == [{"page": "1", **build.READ_PARAMS["Prepayments"]}]
    assert relay.reads[-1][0] == "Reports/TrialBalance"


@pytest.mark.parametrize(("xero_end", "start", "year_ends"), [
    (None, None, ["2023-12-31", "2024-12-31", "2025-12-31"]),
    (None, "07-01", ["2023-06-30", "2024-06-30", "2025-06-30"]),
    ((6, 30), None, ["2023-06-30", "2024-06-30", "2025-06-30"]),
])
async def test_xero_trial_balances_are_read_at_the_xero_year_end_else_the_company_year(
        real_engine, real_client, relay, data_dir, books, xero_end, start, year_ends):
    """The fetch reads the trial balances at each year end the organisation gives in Xero,
    even when the company's fiscal year starts in January. Without a financial year end from
    Xero it reads them at each year end of the company's fiscal year, and the scan says which
    year was used."""
    from celerp.importers.adapters.exports import xero
    from celerp.services import migration_scan_store as store
    boss, co, headers = await _company_owner(real_engine)
    if start:
        from celerp.services.company_lock import locked_company
        async with maker(real_engine)() as s:
            row = await locked_company(s, co)
            row.settings = {**(row.settings or {}), "fiscal_year_start": start}
            await s.commit()

    def year_end(body):
        if xero_end:
            body["Organisations"][0].update(FinancialYearEndMonth=xero_end[0], FinancialYearEndDay=xero_end[1])
        else:
            body["Organisations"][0].pop("FinancialYearEndMonth", None)
        return body
    relay.body_for["Organisation"] = year_end
    relay.year_end = (6, 30) if xero_end or start else (12, 31)
    fetch_id = await _confirmed(real_client, relay, headers)
    view = await _run_out(real_client, fetch_id, headers, datetime.now(timezone.utc))
    assert view["status"] == "done" and view["pages"].get("Reports/TrialBalance"), view
    read = [p["date"] for r, p in relay.reads if r == "Reports/TrialBalance"]
    assert [d for d in read if d[5:] in ("06-30", "12-31") and d[:4] <= "2025"][:3] == year_ends, read
    rows = [r for r in store.load_scan(view["scan_token"], owner=store.company_owner(boss, co)).scan.coverage
            if r.source_type == xero.YEAR_END]
    if xero_end:
        assert rows == [], rows
    else:
        assert len(rows) == 1 and ("July 1" if start else "January 1") in rows[0].note, rows


async def test_xero_partial_snapshot_never_scanned(real_engine, real_client, relay, data_dir, books, scanned):
    from celerp.services import migration_xero_attachments as fetching
    _, _, headers = await _company_owner(real_engine)
    fetch_id = await _confirmed(real_client, relay, headers)
    relay.status_for["Payments"] = 500
    now = datetime.now(timezone.utc)
    await _advance(fetch_id, now)
    view = await _view(real_client, fetch_id, headers)
    assert view["status"] == "fetching" and not view.get("scan_token")
    assert scanned == []
    # Retry continues at the unread page; nothing read is read again.
    relay.status_for.clear()
    done = await _run_out(real_client, fetch_id, headers, now + timedelta(seconds=fetching.RETRY_S + 1))
    assert done["status"] == "done" and scanned == ["scan_reserved"]
    assert relay.reads == _every_read(books)


async def test_a_contact_archived_in_xero_is_read_with_its_details(real_engine, real_client, relay, data_dir):
    """Xero lists archived contacts only when asked: the fetch asks, so a supplier archived since
    its last bill keeps its email, tax number, currency and role in the snapshot."""
    from celerp.importers.adapters.exports.xero import read_xero
    from celerp.services import migration_scan_store as store
    archived = {"ContactID": build.xero_id("contact", "Old Supplier"), "Name": "Old Supplier",
                "ContactStatus": "ARCHIVED", "DefaultCurrency": "EUR", "EmailAddress": "ap@old-supplier.example",
                "TaxNumber": "EU123", "IsCustomer": False, "IsSupplier": True}
    relay.held["Contacts"] = [*relay.held["Contacts"], archived]
    boss, co, headers = await _company_owner(real_engine)
    fetch_id = await _confirmed(real_client, relay, headers)
    done = await _run_out(real_client, fetch_id, headers, datetime.now(timezone.utc))
    assert done["status"] == "done", done
    book = read_xero(store.load_scan(done["scan_token"], owner=store.company_owner(boss, co)).artifacts)
    contact = book.contacts["Old Supplier"]
    assert (contact.email, contact.tax_id, contact.currency, contact.roles) == (
        "ap@old-supplier.example", "EU123", "EUR", {"supplier"})


async def test_an_invoice_edited_during_the_read_moves_no_other_across_pages(real_engine, real_client, relay,
                                                                             data_dir):
    """Each list is read in the order of its records' ids: an invoice already read and edited in
    Xero before the next page keeps its place, so no invoice slides onto a page already read and
    the read imports every invoice."""
    from celerp.importers.adapters.exports.xero import document_key, read_xero
    from celerp.services import migration_scan_store as store

    async def edit_first_read():  # an invoice on the first page in either order
        held = relay.held["Invoices"]
        first_ids = sorted(r["InvoiceID"] for r in held)[:build.PAGE_SIZE]
        build.edit(relay.held, "Invoices", next(n for n in range(build.PAGE_SIZE) if held[n]["InvoiceID"] in first_ids))
    relay.on_read[("Invoices", "2")] = edit_first_read
    boss, co, headers = await _company_owner(real_engine)
    fetch_id = await _confirmed(real_client, relay, headers)
    done = await _run_out(real_client, fetch_id, headers, datetime.now(timezone.utc))
    assert done["status"] == "done", done
    book = read_xero(store.load_scan(done["scan_token"], owner=store.company_owner(boss, co)).artifacts)
    assert {k for k in book.documents if k.startswith(document_key("Invoices", ""))} == {
        document_key("Invoices", r["InvoiceID"]) for r in relay.held["Invoices"] if r["Status"] != "DELETED"}


async def test_xero_snapshot_finish_opens_scan_and_notifies(real_engine, real_client, relay, data_dir):
    from celerp.models.notification import Notification
    from celerp.services import migration_scan_store as store
    boss, co, headers = await _company_owner(real_engine, "other@example.com")
    fetch_id = await _confirmed(real_client, relay, headers)
    done = await _run_out(real_client, fetch_id, headers, datetime.now(timezone.utc))
    assert done["status"] == "done" and done["scan_token"], done
    assert relay.calls[-1][0] == "DELETE"  # Xero access closed once read
    scan = store.load_scan(done["scan_token"], owner=store.company_owner(boss, co))
    assert scan.adapter_key == "xero" and scan.scan.source_system == "xero"
    assert [a.original_name for a in scan.artifacts] == ["xero-snapshot.json"]
    assert scan.scan.company_name == build.COMPANY and scan.scan.coverage
    assert len(_snapshot_files(data_dir)) == 1  # the pages went once the file was written
    async with maker(real_engine)() as s:
        notices = (await s.scalars(select(Notification).where(Notification.company_id == co))).all()
    assert [n.i18n["title"] for n in notices] == ["notice.xero_snapshot_fetched.title"]

    # A login with no company gets the same scan on its fetch page, and no notice.
    await _reset_company(real_client, real_engine, boss, co, "other@example.com")
    boss = await _companyless(real_client, real_engine)
    second = await _confirmed(real_client, relay, _basic(), R2)
    done = await _run_out(real_client, second, _basic(), datetime.now(timezone.utc), R2)
    assert done["status"] == "done"
    assert store.load_scan(done["scan_token"], owner=("start_company", boss)).adapter_key == "xero"
    assert await count(real_engine, "notifications") == 0


async def _reset(client, headers: dict, email: str = "other@example.com"):
    return await client.post("/companies/me/reset", json={"company_name": _books_name(email)}, headers=headers)


async def _at(client, relay, headers: dict, status: str) -> str:
    """A snapshot read of the company held at *status*: signing in, confirming or fetching."""
    if status == "fetching":
        return await _confirmed(client, relay, headers)
    started = await client.post(BASE, headers=headers)
    assert started.status_code in (200, 201), started.text
    fetch_id = started.json()["fetch_id"]
    if status == "confirming":
        relay.connect()
        await _advance(fetch_id)
    assert (await _view(client, fetch_id, headers))["status"] == status
    return fetch_id


async def _company_reads(engine, co) -> list:
    from celerp.models.migration import MigrationAttachmentFetch
    async with maker(engine)() as s:
        return (await s.scalars(select(MigrationAttachmentFetch.id).where(
            MigrationAttachmentFetch.started_in_company_id == co))).all()


async def _second_owner(engine, co, email: str = "second@example.com") -> dict:
    """Another owner of company *co*; their token."""
    from celerp.models.accounting import UserCompany
    second = await owner(engine, email, "Second")
    async with maker(engine)() as s:
        s.add(UserCompany(user_id=second, company_id=co, role="owner", is_active=True))
        await s.commit()
    return auth(await token(engine, second, co))


async def _closes_owed(engine) -> list[str]:
    from celerp.models.migration import MigrationRelayClose
    async with maker(engine)() as s:
        return sorted((await s.scalars(select(MigrationRelayClose.cloud_id))).all())


@pytest.mark.parametrize("starter", ["self", "another owner"])
@pytest.mark.parametrize("status", ["signing_in", "confirming", "fetching"])
async def test_a_reset_ends_every_open_xero_read_of_the_company_and_closes_its_access(
        real_engine, real_client, relay, data_dir, status, starter):
    """Resetting a company never waits on a Xero read, whoever started it: the reset ends
    every open read of the company with it, nothing more is read from Xero, and each read's
    access is closed at the relay once the reset committed."""
    boss, co, headers = await _company_owner(real_engine, "other@example.com")
    starter_headers = headers if starter == "self" else await _second_owner(real_engine, co)
    fetch_id = await _at(real_client, relay, starter_headers, status)
    cloud_id = (await _row(real_engine, fetch_id)).cloud_id
    reads = len(relay.reads)
    # The confirm step names what the reset ends before anything is deleted.
    preview = await real_client.get("/companies/me/reset", headers=headers)
    assert preview.json() == {"open_xero_reads": [
        {"started_by": "Other" if starter == "self" else "Second", "count": 1}]}, preview.text
    reset = await _reset(real_client, headers)
    assert reset.status_code == 200, reset.text
    assert await _company_reads(real_engine, co) == [] and await _row(real_engine, fetch_id) is None
    # The access is closed once the reset committed, not left for the next loop round.
    assert relay.fetches[cloud_id]["status"] == "closed" and await _closes_owed(real_engine) == []
    await _advance(fetch_id)
    assert len(relay.reads) == reads and not _snapshot_files(data_dir)


async def test_a_refused_reset_owes_no_close_for_an_open_read(real_engine, real_client, relay, data_dir, monkeypatch):
    """A reset refused after the reads were looked at (here its online payments could not be
    closed) leaves the open read as it was: no close is owed for access it still uses."""
    from celerp.services import payments
    boss, co, headers = await _company_owner(real_engine, "other@example.com")
    fetch_id = await _at(real_client, relay, await _second_owner(real_engine, co), "confirming")

    async def not_closed(_company_id):
        raise payments.PaymentsNotClosed("unconfirmed")
    monkeypatch.setattr(payments, "prepare_company_closure", not_closed)
    refused = await _reset(real_client, headers)
    assert refused.status_code >= 400, refused.text
    assert (await _row(real_engine, fetch_id)).status == "confirming"
    assert await _closes_owed(real_engine) == []


async def test_a_restore_replacing_the_company_ends_another_owners_open_read(
        real_engine, real_client, relay, data_dir):
    """Restoring a backup over a company deletes it through the same reset: another owner's
    open read does not refuse it, it ends with the company and its close is owed."""
    from celerp.models.company import Company
    from celerp.services import company_backup
    from celerp.connectors.ownership import lock_connector_maintenance
    from celerp.services.company_lock import lock_company_for_deletion
    boss, co, headers = await _company_owner(real_engine, "other@example.com")
    fetch_id = await _at(real_client, relay, await _second_owner(real_engine, co), "confirming")
    cloud_id = (await _row(real_engine, fetch_id)).cloud_id
    async with maker(real_engine)() as s:  # the locks the restore holds when it replaces a company
        await lock_connector_maintenance(s)
        assert await lock_company_for_deletion(s, co)
        company = await s.get(Company, co)
        await company_backup._reset_replaced(s, company, company.name, boss, "owner")
        await s.commit()
    assert await _row(real_engine, fetch_id) is None and await _closes_owed(real_engine) == [cloud_id]


async def _reading_with_pages(engine, client, relay, headers) -> tuple[str, object]:
    """A snapshot read fetching with pages stored, a Xero 500 keeping it waiting on the rest:
    the read and its scan directory."""
    from celerp.services import migration_scan_store as store
    fetch_id = await _confirmed(client, relay, headers)
    relay.status_for["Payments"] = 500
    await _advance(fetch_id, datetime.now(timezone.utc))
    scan = store._scans_root() / (await _row(engine, fetch_id)).scan_token
    assert any(p.is_file() for p in scan.rglob("*"))
    return fetch_id, scan


async def _replace_by_restore(engine, co, boss) -> None:
    """Delete company *co* as a restore over it does, holding the locks the restore holds, and
    settle what it leaves once it committed."""
    from celerp.connectors.ownership import lock_connector_maintenance
    from celerp.models.company import Company
    from celerp.services import company_backup
    from celerp.services.company_lock import lock_company_for_deletion
    async with maker(engine)() as s:
        await lock_connector_maintenance(s)
        assert await lock_company_for_deletion(s, co)
        company = await s.get(Company, co)
        done = await company_backup._reset_replaced(s, company, company.name, boss, "owner")
        await s.commit()
        await company_backup._settle_replaced(s, done.closure, done.task_id, done.scans)


@pytest.mark.parametrize("ender", ["reset", "restore over the company"])
async def test_ending_a_company_ends_its_reads_and_deletes_the_pages_they_stored(
        real_engine, real_client, relay, data_dir, books, ender):
    """Another owner is reading the books from Xero, some pages stored. Resetting the company,
    or restoring a backup over it, ends the read as its Stop does: its access is closed at the
    relay and the pages it stored are deleted, not left on disk for the reserved-scan purge."""
    from celerp.services.migration_xero_attachments import forget_scans
    boss, co, headers = await _company_owner(real_engine, "other@example.com")
    fetch_id, scan = await _reading_with_pages(real_engine, real_client, relay, await _second_owner(real_engine, co))
    cloud_id = (await _row(real_engine, fetch_id)).cloud_id
    await forget_scans([scan.name])
    assert scan.exists(), "a read still open lost its pages"
    if ender == "reset":
        assert (await _reset(real_client, headers)).status_code == 200
    else:
        await _replace_by_restore(real_engine, co, boss)
    assert await _row(real_engine, fetch_id) is None
    assert relay.fetches[cloud_id]["status"] == "closed" and await _closes_owed(real_engine) == []
    assert not scan.exists(), f"{ender} ended the read but left its pages on disk"


async def test_a_reset_rolled_back_leaves_the_read_its_pages(real_engine, real_client, relay, data_dir, books):
    """A reset whose transaction does not commit ends nothing: the read keeps fetching with
    its pages, even when the scans it would have ended are forgotten after the rollback."""
    from celerp.connectors.ownership import lock_connector_maintenance
    from celerp.models.company import Company
    from celerp.services import company_reset, payments
    from celerp.services.company_lock import lock_company_for_deletion
    from celerp.services.migration_xero_attachments import forget_scans
    boss, co, headers = await _company_owner(real_engine, "other@example.com")
    fetch_id, scan = await _reading_with_pages(real_engine, real_client, relay, await _second_owner(real_engine, co))
    async with maker(real_engine)() as s:
        await lock_connector_maintenance(s)
        assert await lock_company_for_deletion(s, co)
        company = await s.get(Company, co)
        done = await company_reset.reset(s, company, company.name)
        assert done.scans == [scan.name]
        await s.rollback()
        await payments.settle_company_closure(done.closure)
    await forget_scans(done.scans)
    assert (await _row(real_engine, fetch_id)).status == "fetching" and scan.exists()
    assert await _closes_owed(real_engine) == []


async def test_a_reset_deletes_the_scan_a_finished_read_assembled(real_engine, real_client, relay, data_dir, books):
    """A finished read's assembled scan is the company's data too: it goes with the reset."""
    from celerp.services import migration_scan_store as store
    boss, co, headers = await _company_owner(real_engine, "other@example.com")
    fetch_id = await _confirmed(real_client, relay, headers)
    done = await _run_out(real_client, fetch_id, headers, datetime.now(timezone.utc))
    assert done["status"] == "done" and (store._scans_root() / done["scan_token"]).exists()
    assert (await _reset(real_client, headers)).status_code == 200
    assert not (store._scans_root() / done["scan_token"]).exists()


def test_a_xero_read_row_is_deleted_or_stopped_only_through_end_reads():
    """Class guard: rows of migration_attachment_fetches are deleted, or stopped by their
    owner, only by end_reads, which owes the relay close and returns the scans to forget; and
    every delete of a company or a login, whose keys would cascade to the reads, ends them
    through it first (end_company_reads, end_login_reads). Schema migrations run alone and
    make no network or file calls, so they are left out."""
    import ast
    from pathlib import Path
    repo = Path(__file__).resolve().parent.parent
    sources = sorted({*(p for _, p in shipped_sources()), *ui_sources()})
    ends = (re.compile(r"delete\(\s*MigrationAttachmentFetch\b"),
            re.compile(r"DELETE\s+FROM\s+\"?migration_attachment_fetches", re.I), re.compile(r"status\s*=\s*\"stopped\""))
    cascades = {re.compile(r"DELETE FROM companies\b|_company_deletes\("): "end_company_reads(",
                re.compile(r"delete_users_left_without_a_company\("): "end_login_reads("}
    sites, deleters, wrong = [], [], []
    for path in sources:
        if "versions" in path.parts or "tests" in path.parts:
            continue
        text = path.read_text(encoding="utf-8")
        if "MigrationAttachmentFetch" not in text and "companies" not in text and "delete_users" not in text:
            continue
        lines = text.splitlines()
        for fn in ast.walk(ast.parse(text)):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) or any(
                    isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) for n in fn.body):
                continue
            body = lines[fn.lineno - 1:fn.end_lineno]
            for i, line in enumerate(body):
                where = f"{path.relative_to(repo)}:{fn.lineno + i} {fn.name}"
                if any(p.search(line) for p in ends):
                    sites.append(where)
                    if fn.name != "end_reads":
                        wrong.append(f"{where}: ends a Xero read outside end_reads")
                for pattern, ender in cascades.items():
                    if not pattern.search(line) or fn.name == "_company_deletes":
                        continue
                    deleters.append(where)
                    if ender not in "\n".join(body[:i]):
                        wrong.append(f"{where}: deletes what Xero reads hang on before {ender}...)")
    print(f"Xero read enders: {len(sites)} site(s) {sites}; company or login deletes: {len(deleters)} {deleters}")
    assert sites and deleters and not wrong, wrong


async def test_a_reset_removes_a_finished_xero_read_and_asks_the_relay_to_close_it(
        real_engine, real_client, relay, data_dir):
    """A finished read whose close the relay never confirmed is removed with the company,
    and the close stays owed until the relay answers."""
    from celerp.models.migration import MigrationRelayClose
    boss, co, headers = await _company_owner(real_engine, "other@example.com")
    fetch_id = await _confirmed(real_client, relay, headers)
    relay.close_fails = True
    done = await _run_out(real_client, fetch_id, headers, datetime.now(timezone.utc))
    assert done["status"] == "done"
    cloud_id = (await _row(real_engine, fetch_id)).cloud_id
    async with maker(real_engine)() as s:  # as if the process stopped before the close was owed
        await s.execute(MigrationRelayClose.__table__.delete())
        await s.commit()
    assert (await _reset(real_client, headers)).status_code == 200
    assert await _company_reads(real_engine, co) == []
    async with maker(real_engine)() as s:
        assert (await s.scalars(select(MigrationRelayClose.cloud_id))).all() == [cloud_id]


async def test_a_close_the_relay_did_not_answer_is_sent_once_it_answers_without_a_restart(
        real_engine, real_client, relay, data_dir, monkeypatch):
    """The relay was down when a finished read closed its access; the running app's own
    rounds close it at the relay once the relay answers again."""
    from celerp.services import migration_xero_attachments as fetching
    boss, co, headers = await _company_owner(real_engine, "close@example.com")
    fetch_id = await _confirmed(real_client, relay, headers)
    cloud_id = (await _row(real_engine, fetch_id)).cloud_id
    relay.close_fails = True
    assert (await _run_out(real_client, fetch_id, headers, datetime.now(timezone.utc)))["status"] == "done"
    assert relay.fetches[cloud_id]["status"] != "closed"
    relay.close_fails = False
    rounds = 0

    async def sleep(_s):
        nonlocal rounds
        rounds += 1
        if rounds > 2:
            raise asyncio.CancelledError
    monkeypatch.setattr(fetching.asyncio, "sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        await fetching.fetch_loop()
    assert relay.fetches[cloud_id]["status"] == "closed"


async def test_a_read_started_as_its_company_is_reset_closes_its_xero_access(real_engine, real_client, relay, data_dir):
    """A start that reaches the database after its company was reset keeps nothing: the
    sign-in it opened at the relay is closed and the start is refused."""
    from fastapi import HTTPException
    from celerp.services import migration_scan_store as store
    from celerp.services import migration_xero_attachments as fetching
    boss, co, headers = await _company_owner(real_engine, "other@example.com")
    assert (await _reset(real_client, headers)).status_code == 200
    async with maker(real_engine)() as s:
        with pytest.raises(HTTPException) as refused:
            await fetching.start_snapshot(s, store.company_owner(boss, co), co)
    assert refused.value.status_code == 409
    assert relay.creates() == 1 and relay.fetches[relay.last]["status"] == "closed"
    assert await _company_reads(real_engine, co) == []


def _named(name: str):
    return lambda *args, **kwargs: any(getattr(a, "name", a) == name for a in (*args, *kwargs.values()))


@pytest.mark.parametrize("boundary", ["Xero access closed", "snapshot file written", "file moved into the scan",
                                      "file being inspected", "scan recorded", "pages deleted",
                                      "scan opened", "notice written"])
async def test_xero_snapshot_finish_survives_an_interruption_at_every_step(
        real_engine, real_client, relay, data_dir, books, monkeypatch, boundary):
    """The process stopping at any step of finishing a read leaves what the next round
    completes: the read ends done with its one scan and one notice, nothing read again."""
    from celerp.models.notification import Notification
    from celerp.notifications import service as notices
    from celerp.services import migration_scan_store as store
    from celerp.services import migration_xero_attachments as fetching
    boss, co, headers = await _company_owner(real_engine)
    fetch_id = await _confirmed(real_client, relay, headers)
    snapshot_file = fetching.SNAPSHOT_FILE
    {"Xero access closed": lambda: interrupt_after(monkeypatch, fetching, "close_owed"),
     "snapshot file written": lambda: interrupt_after(monkeypatch, store, "write_part", _named(snapshot_file)),
     "file moved into the scan": lambda: interrupt_after(monkeypatch, store, "file_sha256", before=True),
     "file being inspected": lambda: interrupt_after(monkeypatch, store, "_inspect", before=True),
     "scan recorded": lambda: interrupt_after(monkeypatch, store, "_write_json", _named("scan.json")),
     "pages deleted": lambda: interrupt_after(monkeypatch, store, "_discard", _named("parts")),
     "scan opened": lambda: interrupt_after(monkeypatch, store, "scan_reserved"),
     "notice written": lambda: interrupt_after(monkeypatch, notices, "create_keyed")}[boundary]()
    now = datetime.now(timezone.utc)
    with pytest.raises(Interrupted):
        for step in range(60):
            await _advance(fetch_id, now + timedelta(minutes=10 * step))
    done = await _run_out(real_client, fetch_id, headers, now + timedelta(days=1))
    assert done["status"] == "done" and not done["error"] and done["scan_token"], (boundary, done)
    scan = store.load_scan(done["scan_token"], owner=store.company_owner(boss, co))
    assert scan.adapter_key == "xero" and [a.original_name for a in scan.artifacts] == [snapshot_file]
    assert len(_snapshot_files(data_dir)) == 1, boundary
    assert relay.reads == _every_read(books, now.date()), boundary
    async with maker(real_engine)() as s:
        sent = (await s.scalars(select(Notification).where(Notification.company_id == co))).all()
    assert [n.i18n["title"] for n in sent] == ["notice.xero_snapshot_fetched.title"], boundary


@pytest.mark.parametrize("record", ["reservation", "page", "recorded scan"])
async def test_xero_snapshot_read_waits_while_its_store_cannot_be_read_for_a_moment(
        real_engine, real_client, relay, data_dir, books, monkeypatch, record):
    """The disk not answering for a while, for the read's reservation while a page is stored,
    for a stored page while the file is put together, or for the recorded scan when a finish
    is taken again, never ends the read or deletes what it stored, however many rounds it
    lasts: the read waits and, once the disk answers, ends done with that scan."""
    import pathlib

    from celerp.services import migration_scan_store as store
    from celerp.services import migration_xero_attachments as fetching
    boss, co, headers = await _company_owner(real_engine)
    fetch_id = await _confirmed(real_client, relay, headers)
    directory = store._scans_root() / (await _row(real_engine, fetch_id)).scan_token
    now = datetime.now(timezone.utc)
    if record == "recorded scan":  # the scan was recorded and its pages let go; the round stopped there
        interrupt_after(monkeypatch, store, "_discard", _named("parts"))
        with pytest.raises(Interrupted):
            for step in range(60):
                await _advance(fetch_id, now + timedelta(minutes=10 * step))
    failing = {"reservation": lambda path: path == directory / store._RESERVED,
               "page": lambda path: path.parent == directory / store._PARTS,
               "recorded scan": lambda path: path == directory / "scan.json"}[record]

    def unreadable(real):
        def read(path, *args, **kwargs):
            if failing(path):
                raise OSError(5, "Input/output error")
            return real(path, *args, **kwargs)
        return read
    with monkeypatch.context() as mp:
        mp.setattr(pathlib.Path, "read_text", unreadable(pathlib.Path.read_text))
        mp.setattr(pathlib.Path, "read_bytes", unreadable(pathlib.Path.read_bytes))
        for step in range(fetching.RETRY_LIMIT + 2):
            await _advance(fetch_id, now + timedelta(days=1, minutes=10 * step))
        row = await _row(real_engine, fetch_id)
        assert row.status in LIVE and not row.error, (record, row.status, row.error)
        assert (directory / "scan.json").is_file() if record == "recorded scan" else directory.is_dir(), record
    done = await _run_out(real_client, fetch_id, headers, now + timedelta(days=2))
    assert done["status"] == "done" and done["scan_token"] == directory.name, (record, done)
    assert store.load_scan(directory.name, owner=store.company_owner(boss, co)).adapter_key == "xero"


# ── Ending a fetch ───────────────────────────────────────────────────────────


async def test_xero_snapshot_stop_deletes_parts(real_engine, real_client, relay, data_dir, scanned):
    _, _, headers = await _company_owner(real_engine)
    for close_fails in (False, True):
        fetch_id = await _confirmed(real_client, relay, headers)
        relay.limit_at[("Invoices", "3")] = httpx.Response(429, headers={"retry-after": "600"})
        await _advance(fetch_id, datetime.now(timezone.utc))
        token = (await _row(real_engine, fetch_id)).scan_token
        assert _snapshot_files(data_dir), "pages were stored before the pause"
        relay.close_fails = close_fails
        stopped = await real_client.post(f"{BASE}/{fetch_id}/stop", headers=headers, json=await _reviewed(real_client, fetch_id, headers))
        assert stopped.status_code == 200 and stopped.json()["status"] == "stopped", stopped.text
        assert relay.calls[-1][0] == "DELETE"
        _parts_gone(token)
        assert _snapshot_files(data_dir) == []
        reads = len(relay.reads)
        await _advance(fetch_id, datetime.now(timezone.utc) + timedelta(hours=1))
        assert len(relay.reads) == reads
        relay.close_fails = False
    assert scanned == []


async def test_xero_snapshot_stopped_as_the_last_page_is_read_ends_cleanly(real_engine, real_client, relay,
                                                                          data_dir, monkeypatch, scanned):
    """A Stop that lands after the last page is read, while the file is being put together,
    ends the round without a scan and leaves nothing stored."""
    from celerp.services import migration_xero_attachments as fetching
    _, _, headers = await _company_owner(real_engine)
    fetch_id = await _confirmed(real_client, relay, headers)
    token = (await _row(real_engine, fetch_id)).scan_token
    real_assemble, stopped = fetching._Fetch.assemble_snapshot, []

    async def stop_first(self):
        if not stopped:
            stopped.append(self)
            r = await real_client.post(f"{BASE}/{fetch_id}/stop", headers=headers, json=await _reviewed(real_client, fetch_id, headers))
            assert r.json()["status"] == "stopped"
        await real_assemble(self)
    monkeypatch.setattr(fetching._Fetch, "assemble_snapshot", stop_first)
    await _advance(fetch_id, datetime.now(timezone.utc))
    assert stopped and (await _row(real_engine, fetch_id)).status == "stopped"
    assert [m for m, _ in relay.calls].count("DELETE") == 1  # the Stop's close: the round it ended owes none
    _parts_gone(token)
    assert _snapshot_files(data_dir) == [] and scanned == []


async def test_xero_snapshot_401_asks_sign_in(real_engine, real_client, relay, data_dir, scanned):
    _, _, headers = await _company_owner(real_engine)
    fetch_id = await _confirmed(real_client, relay, headers)
    relay.status_for["Invoices"] = 401
    await _advance(fetch_id, datetime.now(timezone.utc))
    view = await _view(real_client, fetch_id, headers)
    assert view["status"] == "failed" and view["error"] == t("migration.xero_att_account_needed")
    assert view["next_action"] == "sign_in"  # the page shows "Sign in to Celerp"
    assert scanned == []
    _parts_gone((await _row(real_engine, fetch_id)).scan_token)


async def test_xero_snapshot_consent_declined_or_expired(real_engine, real_client, relay, data_dir, scanned):
    _, _, headers = await _company_owner(real_engine)
    started = (await real_client.post(BASE, headers=headers)).json()
    relay.decline()
    await _advance(started["fetch_id"])
    view = await _view(real_client, started["fetch_id"], headers)
    assert view["status"] == "failed" and NOT_GRANTED in view["error"] and view["next_action"] == "connect"

    # Consent that ran out between the organisation shown and the owner's confirm.
    fetch_id = (await real_client.post(BASE, headers=headers)).json()["fetch_id"]
    relay.connect()
    await _advance(fetch_id)
    relay.expire()
    await real_client.post(f"{BASE}/{fetch_id}/confirm", headers=headers, json=await _reviewed(real_client, fetch_id, headers))
    await _advance(fetch_id, datetime.now(timezone.utc))
    view = await _view(real_client, fetch_id, headers)
    assert view["status"] == "failed" and NOT_GRANTED in view["error"] and view["next_action"] == "connect"
    assert scanned == []


async def test_xero_snapshot_write_failure_fails_fetch(real_engine, real_client, relay, data_dir, monkeypatch,
                                                       scanned):
    from celerp.services import migration_scan_store as store
    _, _, headers = await _company_owner(real_engine)
    real_write, cap = store.write_part, store.MAX_AGGREGATE_BYTES

    async def ends_with(reason: str) -> None:
        fetch_id = await _confirmed(real_client, relay, headers)
        view = await _run_out(real_client, fetch_id, headers, datetime.now(timezone.utc))
        assert view["status"] == "failed" and reason in view["error"], view
        _parts_gone((await _row(real_engine, fetch_id)).scan_token)
        assert _snapshot_files(data_dir) == []

    def failing(token, name, data, *, owner):
        raise store.ScanStoreError(507, t(store.STORE_FAILED))
    monkeypatch.setattr(store, "write_part", failing)
    await ends_with(t(store.STORE_FAILED))

    monkeypatch.setattr(store, "write_part", real_write)
    monkeypatch.setattr(store, "MAX_AGGREGATE_BYTES", 200_000)
    await ends_with(t("migration.err_upload_too_large"))
    monkeypatch.setattr(store, "MAX_AGGREGATE_BYTES", cap)

    def snapshot_unwritable(token, name, data, *, owner):
        if name == "xero-snapshot.json":
            raise store.ScanStoreError(507, t(store.STORE_FAILED))
        return real_write(token, name, data, owner=owner)
    monkeypatch.setattr(store, "write_part", snapshot_unwritable)
    await ends_with(t(store.STORE_FAILED))
    monkeypatch.setattr(store, "write_part", real_write)

    # A stored page that cannot be read back when the file is assembled.
    async def lose_stored_invoices():
        for path in _snapshot_files(data_dir):
            path.unlink()
    relay.on_read[("Reports/TrialBalance", build.YEAR_ENDS[-1].isoformat())] = lose_stored_invoices
    await ends_with("Invoices")
    assert scanned == []

    # A stored page that reads back whole but is not the page that was stored.
    async def damage_stored_invoices():
        for path in _snapshot_files(data_dir):
            path.write_bytes(b'{"params": {}, "InvoiceID": "x"}')
    relay.on_read[("Reports/TrialBalance", build.YEAR_ENDS[-1].isoformat())] = damage_stored_invoices
    await ends_with("Invoices")
    assert scanned == []

    # Stored pages the disk cannot give back when the file is assembled.
    def unreadable(token, name, *, owner):
        raise store.ScanStoreError(507, t(store.STORE_FAILED))
    monkeypatch.setattr(store, "read_part", unreadable)
    await ends_with(t(store.STORE_FAILED))
    assert scanned == []


def _no_parse(monkeypatch) -> None:
    """The snapshot reader may not parse a snapshot: its size alone refuses it."""
    import types
    from celerp.importers.adapters.exports import xero

    def parsed(*_a, **_k):
        raise AssertionError("the snapshot was parsed")
    monkeypatch.setattr(xero, "json", types.SimpleNamespace(loads=parsed))


async def test_a_xero_read_past_the_snapshot_limit_is_refused_while_reading(real_engine, real_client, relay,
                                                                           data_dir, books, monkeypatch, scanned):
    """The stored pages pass the snapshot limit part way through the invoices: the read ends
    there with the reason, before the rest of Xero's daily limit is spent, and never assembles."""
    from celerp.importers.adapters.exports import xero
    from celerp.services import migration_xero_attachments as fetching
    _, _, headers = await _company_owner(real_engine)
    monkeypatch.setattr(xero, "MAX_SNAPSHOT_BYTES", 200_000)
    assembled = []
    monkeypatch.setattr(fetching._Fetch, "assemble_snapshot", lambda self: assembled.append(self))
    fetch_id = await _confirmed(real_client, relay, headers)
    view = await _run_out(real_client, fetch_id, headers, datetime.now(timezone.utc))
    assert view["status"] == "failed" and t("migration.err_xero_snapshot_too_large", limit="0.2") in view["error"]
    read = [resource for resource, _ in relay.reads]
    assert read.count("Invoices") < 4 and "Payments" not in read, read
    assert assembled == [] and scanned == []
    _parts_gone((await _row(real_engine, fetch_id)).scan_token)
    assert _snapshot_files(data_dir) == []


async def test_the_fetch_stops_by_the_measure_the_reader_refuses_by(real_engine, real_client, relay, data_dir, books,
                                                                       monkeypatch):
    """The snapshot file a read writes never comes to more than the fetch measured from its stored
    pages, so a read the fetch lets finish is never refused by size at the scan."""
    from celerp.importers.adapters.exports import xero
    from celerp.services import migration_scan_store as store
    from celerp.services import migration_xero_attachments as fetching
    _, _, headers = await _company_owner(real_engine)
    writes, real_write = [], store.write_part

    def write_part(token, name, data, **kw):
        writes.append((name, real_write(token, name, data, **kw)))
        return writes[-1][1]
    monkeypatch.setattr(store, "write_part", write_part)
    fetch_id = await _confirmed(real_client, relay, headers)
    view = await _run_out(real_client, fetch_id, headers, datetime.now(timezone.utc))
    assert view["status"] != "failed", view
    at = [n for n, (name, _) in enumerate(writes) if name == fetching.SNAPSHOT_FILE][0]
    pages_bytes, assembled = writes[at - 1][1], writes[at][1] - writes[at - 1][1]
    pages = len({name for name, _ in writes[:at]})
    assert pages > 1 and assembled <= xero.snapshot_bytes(pages_bytes, pages)


def test_a_snapshot_that_would_build_more_than_memory_holds_is_refused_unparsed(tmp_path, monkeypatch):
    """What a snapshot builds is charged by the values it opens, whatever their shape: a file of
    nothing but empty objects or nested lists, well under the byte limit, is refused as too large
    once the values it would build pass MAX_HELD, before it is parsed; one value fewer is parsed.
    Detection still recognises it by its leading bytes: only the read applies the limit."""
    from celerp.importers.adapters.base import SourceRevisionError
    from celerp.importers import tabular
    from celerp.importers.adapters.exports import xero
    for item in ({}, [[]]):
        artifacts = _artifacts(tmp_path, {"kind": xero.KIND, "progress": {}, "pages": {"Invoices": [item] * 50}})
        values = sum(map(artifacts[0].path.read_bytes().count, xero.VALUE_MARKS))
        monkeypatch.setattr(tabular, "MAX_HELD", values * xero.HELD_PER_VALUE)
        assert xero.matches(artifacts)
        monkeypatch.setattr(tabular, "MAX_HELD", values * xero.HELD_PER_VALUE - 1)
        _no_parse(monkeypatch)
        assert xero.matches(artifacts)
        with pytest.raises(SourceRevisionError) as refused:
            xero.read_xero(artifacts)
        assert str(refused.value) == t("migration.err_file_too_large")
        monkeypatch.undo()


def test_a_snapshot_is_charged_by_the_bytes_it_is_held_in_before_it_is_parsed(tmp_path, monkeypatch):
    """The bytes a snapshot is read into are charged to the read's one Holding with what parsing
    them builds, by the larger of the two measures: a file of one long text, with few values, is
    refused as too large once its bytes times HELD_PER_BYTE pass MAX_HELD, before it is parsed; one
    byte of budget more and it is parsed."""
    from celerp.importers.adapters.base import SourceRevisionError
    from celerp.importers import tabular
    from celerp.importers.adapters.exports import xero
    artifacts = _artifacts(tmp_path, {"kind": xero.KIND, "progress": {}, "pages": {"Invoices": ["x" * 5000]}})
    raw = artifacts[0].path.read_bytes()
    assert sum(map(raw.count, xero.VALUE_MARKS)) * xero.HELD_PER_VALUE < len(raw) * xero.HELD_PER_BYTE
    monkeypatch.setattr(tabular, "MAX_HELD", len(raw) * xero.HELD_PER_BYTE)
    assert xero._load(artifacts) is not None
    monkeypatch.setattr(tabular, "MAX_HELD", len(raw) * xero.HELD_PER_BYTE - 1)
    _no_parse(monkeypatch)
    with pytest.raises(SourceRevisionError) as refused:
        xero.read_xero(artifacts)
    assert str(refused.value) == t("migration.err_file_too_large")


async def test_a_read_whose_stored_pages_pass_the_limit_is_refused_once_without_parsing(
        real_engine, real_client, relay, data_dir, books, monkeypatch):
    """Pages stored under a larger limit (a read begun before an upgrade) are refused at the
    finish by their size, without the snapshot being parsed, and the refusal ends the read:
    the next round neither assembles nor reads again."""
    from celerp.importers.adapters.exports import xero
    from celerp.services import migration_xero_attachments as fetching
    _, _, headers = await _company_owner(real_engine)
    fetch_id = await _confirmed(real_client, relay, headers)
    real_assemble = fetching._Fetch.assemble_snapshot
    interrupt_after(monkeypatch, fetching._Fetch, "assemble_snapshot", before=True)  # every page stored, none assembled
    now = datetime.now(timezone.utc)
    with pytest.raises(Interrupted):
        for step in range(60):
            await _advance(fetch_id, now + timedelta(minutes=10 * step))
    monkeypatch.setattr(xero, "MAX_SNAPSHOT_BYTES", 200_000)
    _no_parse(monkeypatch)
    assembled = []

    async def assemble(self):
        assembled.append(self)
        await real_assemble(self)
    monkeypatch.setattr(fetching._Fetch, "assemble_snapshot", assemble)
    await _advance(fetch_id, now + timedelta(days=1))
    view = await _view(real_client, fetch_id, headers)
    assert view["status"] == "failed" and t("migration.err_xero_snapshot_too_large", limit="0.2") in view["error"]
    reads = len(relay.reads)
    await _advance(fetch_id, now + timedelta(days=2))
    assert len(assembled) == 1 and len(relay.reads) == reads
    assert (await _view(real_client, fetch_id, headers))["status"] == "failed"
    _parts_gone((await _row(real_engine, fetch_id)).scan_token)
    assert _snapshot_files(data_dir) == []


async def test_assembling_the_snapshot_holds_one_page_at_a_time(real_engine, data_dir, monkeypatch):
    """The snapshot file is written from the stored pages one page at a time: what the
    assembly holds stays near one page, not the sum of the pages."""
    import tracemalloc
    from types import SimpleNamespace
    from celerp.services import migration_scan_store as store
    from celerp.services import migration_xero_attachments as fetching
    owner = store.company_owner(uuid.uuid4(), uuid.uuid4())
    token = store.reserve(owner)
    page = {"params": {"page": "1"}, "body": {"Invoices": [{"InvoiceID": "x" * 1000}] * 1000}}  # ~1 MB
    pages = 32
    for n in range(1, pages + 1):
        store.write_part(token, fetching._part_name("Invoices", n), [json.dumps(page).encode()], owner=owner)
    row = SimpleNamespace(job=fetching.SNAPSHOT, id=uuid.uuid4(), operation_id="op", cloud_id="c", status="fetching",
                          progress={"Invoices": pages}, started_by_user_id=None, started_in_company_id=None,
                          scan_token=token, scan_owner=list(owner), organisation="", tenant_id="t",
                          bound_tenant_id="t", bound_organisation="")
    fetch = fetching._Fetch(None, row, datetime.now(timezone.utc))
    tracemalloc.start()
    try:
        await fetch.assemble_snapshot()
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    written = store._reserved(token, owner) / store._PARTS / fetching.SNAPSHOT_FILE
    snapshot = json.loads(written.read_bytes())
    assert snapshot["pages"]["Invoices"] == [page] * pages and snapshot["progress"] == {
        **{r: 0 for r in xero_resources()}, "Invoices": pages}
    size = len(json.dumps(page))
    assert peak < 6 * size < written.stat().st_size / 4, (peak, size)
    store.delete_scan(token)


def xero_resources():
    from celerp.importers.adapters.exports.xero import SNAPSHOT_RESOURCES
    return SNAPSHOT_RESOURCES


# ── The snapshot's content ───────────────────────────────────────────────────


def _artifacts(tmp_path, payload: dict, name: str = "xero-snapshot.json"):
    path = tmp_path / name
    path.write_bytes(json.dumps(payload).encode("utf-8"))
    return [artifact(path)]


def test_xero_snapshot_reads_to_book(tmp_path, books):
    from celerp.importers.adapters.exports.adapter import XeroAdapter
    from celerp.importers.adapters.exports import xero
    from celerp.importers.adapters.exports.xero import read_xero
    held = build.records(books)
    book = read_xero(_artifacts(tmp_path, build.snapshot(books)))
    assert book.source_system == "xero" and book.company_name == build.COMPANY and book.base == build.BASE
    assert len(book.accounts) == len(build.CHART)
    assert len(book.contacts) == len(held["Contacts"]) and len(book.items) == len(build.ITEMS)
    assert {name: c.roles for name, c in book.contacts.items() if c.roles} == {
        **{name: {"customer"} for name, *_ in build.CUSTOMERS}, **{name: {"supplier"} for name, _ in build.SUPPLIERS}}
    assert {code: (i.name, i.price) for code, i in book.items.items()} == {
        code: (name, price) for code, name, price in build.ITEMS}
    assert len(book.tax_codes) == len(held["TaxRates"])
    deleted = sum(d.status == "Deleted" for d in books.documents)
    assert deleted and book.skipped[xero.DELETED] == deleted
    assert len(book.documents) + deleted == len(books.documents)  # voided and draft ones carried
    # Every record posts its own journal but a transfer, which the trial balance adjustment
    # at each year end carries instead; the read after the last record needs no adjustment.
    transfers = sum(j.source == "Bank Transfer" for j in books.journals)
    assert transfers and book.skipped[xero.TRANSFER] == 2 * transfers
    assert len(book.journals) == len(books.journals) - transfers + len(build.YEAR_ENDS)
    dates = [*build.YEAR_ENDS, date.fromisoformat(build.FETCHED_AT[:10])]
    assert sorted(book.trial_balances) == dates
    for on in dates:
        # Balances from the first record: Xero's year-to-date figures rolled up, equal to the ledger's.
        assert {c: v for c, v in book.trial_balances[on].items() if v} == \
            {c: v for c, v in books.balances(on).items() if v}
    assert XeroAdapter().detect(_artifacts(tmp_path, build.snapshot(books))).matched
    assert not XeroAdapter().detect(_artifacts(tmp_path, build.snapshot(books, kind="qbo-export"))).matched


ADJUSTMENT = "Xero balance adjustment"


def _adjustments(book) -> dict[date, list[tuple[str, Decimal]]]:
    out = {}
    for j in book.journals:
        if j.source == ADJUSTMENT:
            assert j.date not in out and j.reference == ADJUSTMENT and sum(ln.amount for ln in j.lines) == 0
            out[j.date] = sorted((ln.account, ln.amount) for ln in j.lines)
    return out


def _rebuilt(book, on: date) -> dict[str, Decimal]:
    out: dict[str, Decimal] = defaultdict(Decimal)
    for j in book.journals:
        if j.date <= on:
            for ln in j.lines:
                out[ln.account] += ln.amount
    return {c: v for c, v in out.items() if v}


def test_fully_explained_snapshot_needs_no_adjustment(tmp_path):
    """Books whose every line comes from a record the API lists rebuild to Xero's trial
    balance at each year end with no adjustment: the adjustment never hides a record read wrong."""
    from celerp.importers.adapters.exports.xero import read_xero
    books = build.simulate(transfers=False)
    book = read_xero(_artifacts(tmp_path, build.snapshot(books)))
    assert _adjustments(book) == {}
    for on in build.YEAR_ENDS:
        assert _rebuilt(book, on) == {c: v for c, v in books.balances(on).items() if v}


def _tb_pages(payload: dict) -> list[dict]:
    return [page["body"]["Reports"][0] for page in payload["pages"]["Reports/TrialBalance"]]


def _header_only(payload: dict) -> None:
    """Every trial balance as Xero gives one listing no account: its header and nothing else."""
    for report in _tb_pages(payload):
        report["Rows"] = report["Rows"][:1]


def _only(payload: dict, keep=lambda resource, row: False) -> dict:
    """*payload* with each paged list holding only the rows *keep* passes, read as one page."""
    from celerp.importers.adapters.exports.xero import PAGED, collection
    for resource in PAGED:
        rows = [r for page in payload["pages"][resource] for r in collection(resource, page["body"]) if keep(resource, r)]
        payload["pages"][resource] = [{"params": payload["pages"][resource][0]["params"], "body": {resource: rows}}]
        payload["progress"][resource] = 1
    return payload


def test_an_empty_trial_balance_under_books_with_activity_is_left_for_review_never_read_as_zero(tmp_path, books):
    """A trial balance listing no account on days the records have activity up to is no evidence of
    the balances: nothing is adjusted to it, each such day is named for review, and every balance
    the ledger carries then is a difference the person reviews, never a zero accepted."""
    from celerp.importers.adapters.exports.xero import read_xero
    payload = build.snapshot(books)
    _header_only(payload)
    book = read_xero(_artifacts(tmp_path, payload))
    assert book.unevidenced == sorted(book.trial_balances) and _adjustments(book) == {}
    assert set(book.unstated) == set(book.unevidenced)


def test_an_empty_organisation_reads_with_zero_balances_and_nothing_to_review(tmp_path, books):
    """An organisation with no records: its empty trial balances are its genuine zero, read as such."""
    from celerp.importers.adapters.exports.xero import read_xero
    payload = _only(build.snapshot(books))
    _header_only(payload)
    book = read_xero(_artifacts(tmp_path, payload))
    assert book.journals == [] and book.unevidenced == [] and book.unstated == {}
    assert all(not any(balances.values()) for balances in book.trial_balances.values())


def test_records_carried_only_by_the_adjustment_are_activity_an_empty_report_cannot_zero(tmp_path, books):
    """Bank transfers post no journal of their own, the trial balance adjustment carries them: with a
    report listing them the adjustment posts them, with an empty report the day is left for review."""
    from celerp.importers.adapters.exports.xero import TRANSFERS, read_xero
    transfer = lambda resource, row: resource == "BankTransactions" and row.get("Type") in TRANSFERS  # noqa: E731
    moved = build.Books()  # books whose only activity is the transfers, as Xero's own report lists them
    moved.journals = [j for j in books.journals if j.source == "Bank Transfer"]
    listed = read_xero(_artifacts(tmp_path, _only(build.snapshot(moved), transfer), "listed.json"))
    assert _adjustments(listed) and listed.unevidenced == []
    payload = _only(build.snapshot(books), transfer)
    _header_only(payload)
    first = min(datetime.fromtimestamp(int(r["Date"][6:16]), timezone.utc).date()
                for r in payload["pages"]["BankTransactions"][0]["body"]["BankTransactions"])
    empty = read_xero(_artifacts(tmp_path, payload, "empty.json"))
    assert _adjustments(empty) == {} and empty.unevidenced == [on for on in sorted(empty.trial_balances) if on >= first]


@pytest.mark.parametrize("change, field", [
    (lambda report: report.update(ReportDate="1 January 1999"), "ReportDate"),
    (lambda report: report.update(ReportID="ProfitAndLoss"), "ReportID"),
    (lambda report: report["Rows"].pop(0), "Rows"),
    (lambda report: report["Rows"][1]["Rows"].pop(0), "Rows"),  # a row left out under Xero's own total
], ids=["other-date", "other-report", "no-header", "row-left-out-of-total"])
def test_a_trial_balance_report_of_the_wrong_shape_is_refused(tmp_path, books, change, field):
    """Each read holds Xero's Trial Balance at the day asked for, its header first, its rows adding up
    to its total row: any other report is no evidence and is refused naming the field."""
    from celerp.importers.adapters.exports import xero
    payload = build.snapshot(books)
    change(_tb_pages(payload)[0])
    assert _refused(tmp_path, payload) == t(xero.FIELD, resource=xero.TRIAL_BALANCE, index=1, field=field)


def test_a_snapshot_with_two_trial_balance_reports_in_one_read_is_refused(tmp_path, books):
    from celerp.importers.adapters.exports import xero
    payload = build.snapshot(books)
    reports = payload["pages"][xero.TRIAL_BALANCE][0]["body"]["Reports"]
    reports.append(reports[0])
    assert _refused(tmp_path, payload) == t(xero.FIELD, resource=xero.TRIAL_BALANCE, index=1, field="Reports")


@pytest.mark.parametrize("resource, change", [
    ("Reports/TrialBalance", lambda pages: pages.insert(1, pages[0])),
    ("Reports/TrialBalance", lambda pages: pages.reverse()),
    ("Invoices", lambda pages: pages.append({"params": {"page": str(len(pages) + 1)}, "body": pages[-1]["body"]})),
    ("Invoices", lambda pages: pages[0]["params"].update(page="2")),
    ("Invoices", lambda pages: pages.pop(0)),
    ("Organisation", lambda pages: pages.append(pages[0])),
], ids=["tb-date-twice", "tb-dates-out-of-order", "page-repeated", "page-out-of-sequence", "first-page-missing",
        "single-read-twice"])
def test_pages_read_twice_out_of_order_or_missing_are_refused_even_when_counted(tmp_path, books, resource, change):
    """The pages count matching the progress is not enough: a paged list holds pages 1 to n, each full
    but the last and none the same as another, the trial balance one read per rising date, any
    other part one read. Otherwise the snapshot is refused naming the part."""
    from celerp.importers.adapters.exports.xero import PAGES
    payload = build.snapshot(books)
    pages = payload["pages"][resource]
    change(pages)
    payload["progress"][resource] = len(pages)
    assert _refused(tmp_path, payload) == t(PAGES, resource=resource)


def _left_out(tmp_path, books):
    """A snapshot whose last trial balance leaves out one account the ledger carries a balance
    in, as Xero's report does for an account it shows no balance in: its artifacts and the code."""
    payload = build.snapshot(books)
    rows = _tb_pages(payload)[-1]["Rows"][1]["Rows"]
    label = rows.pop(0)["Cells"][0]["Value"]
    build.retotal(_tb_pages(payload)[-1])
    return _artifacts(tmp_path, payload), label[label.rindex("(") + 1:-1]


def test_an_account_xeros_trial_balance_leaves_out_is_a_named_difference_left_for_review(tmp_path, books):
    """Xero lists only the accounts with a balance, so an account its trial balance leaves out
    while the ledger carries a balance in it is read, never refused and never adjusted: no
    journal moves any account that day, the coverage names the account with the ledger's
    balance, and its check is a measured difference, which no review accepts."""
    from celerp.importers.adapters.base import MigrationDecisions
    from celerp.importers.adapters.exports.adapter import XeroAdapter
    from celerp.importers.adapters.exports.xero import UNSTATED, UNSTATED_NOTE, read_xero
    from celerp.importers.schema import CIFMode, CoverageClass
    from celerp.importers.schema import ReconciliationMeasure as M
    from celerp.services.migrations import _reviewable, _row
    artifacts, code = _left_out(tmp_path, books)
    book = read_xero(artifacts)
    [(on, held)] = book.unstated.items()
    assert list(held) == [code] and held[code] == _rebuilt(book, on)[code] != 0
    assert on not in _adjustments(book)
    row = next(r for r in XeroAdapter().inspect(artifacts).coverage if r.source_type == UNSTATED)
    assert (row.count, row.coverage_class) == (1, CoverageClass.MAPPED_WITH_LOSS)
    name = book.accounts[code].name
    assert row.note == t(UNSTATED_NOTE, lines=f"{on.isoformat()}: {code} {name} {held[code]}")
    expected = XeroAdapter().source_expectations(artifacts, MigrationDecisions(mode=CIFMode.FULL_HISTORY))
    check = next(e for e in expected.expectations
                 if e.measure == M.TRIAL_BALANCE_AT and e.key == f"{code}@{on.isoformat()}")
    assert check.expected == 0
    failed = _row(check, held[code])
    assert failed["result"] == "fail" and not _reviewable(failed)


def test_fx_revaluation_adjusts_exact_lines(tmp_path):
    """A revaluation Xero posts but does not list is carried by one adjustment at the year
    end it falls in, with exactly its lines, and nothing at any other year end."""
    from celerp.importers.adapters.exports.xero import read_xero
    books = build.simulate(transfers=False)
    on = date(2024, 12, 31)
    books.post(on, "Currency Revaluation", [build.Posting("091", Decimal("-37.21"), "Unrealised currency loss"),
                                            build.Posting("497", Decimal("37.21"), "Unrealised currency loss")])
    book = read_xero(_artifacts(tmp_path, build.snapshot(books)))
    assert _adjustments(book) == {on: [("091", Decimal("-37.21")), ("497", Decimal("37.21"))]}


def _without_record(payload: dict, resource: str, missed) -> dict:
    """*payload* as a read of *resource* that missed the one record *missed* is true of (it moved
    between pages while the list was read): the same records less that one, packed into full
    pages but the last, which is empty when that one was the only record."""
    from celerp.importers.adapters.exports.xero import PAGE_SIZE
    out = json.loads(json.dumps(payload))
    pages = out["pages"][resource]
    rows = [r for p in pages for r in p["body"][resource] if not missed(r)]
    assert len(rows) == sum(len(p["body"][resource]) for p in pages) - 1
    chunks = [rows[i:i + PAGE_SIZE] for i in range(0, len(rows), PAGE_SIZE)] or [[]]
    if len(chunks[-1]) == PAGE_SIZE:
        chunks.append([])
    first = pages[0]
    out["pages"][resource] = [{"params": {**first["params"], "page": str(n)}, "body": {**first["body"], resource: chunk}}
                              for n, chunk in enumerate(chunks, 1)]
    out["progress"][resource] = len(chunks)
    return out


def _open_sales_invoice(payload: dict) -> dict:
    return next(r for p in payload["pages"]["Invoices"] for r in p["body"]["Invoices"]
                if r["Type"] == "ACCREC" and r["Status"] == "AUTHORISED" and not r.get("Payments")
                and not r.get("CreditNotes") and r["CurrencyCode"] == build.BASE)


def test_xero_invoice_missing_from_the_read_is_refused_not_adjusted(tmp_path):
    """A read that missed an open invoice ties every customer to Xero (both lack it), so only
    Xero's receivable balance shows the gap: the read is refused naming the account and both
    balances, never carried by a contactless adjustment that leaves the customer owing less."""
    books = build.simulate(transfers=False)
    payload = build.snapshot(books)
    invoice = _open_sales_invoice(payload)
    refused = _refused(tmp_path, _without_record(payload, "Invoices", lambda r: r.get("InvoiceNumber") == invoice["InvoiceNumber"]))
    xero, read = re.search(r"610 Accounts Receivable at (-?[\d.]+), .* come to (-?[\d.]+)\.", refused).groups()
    assert Decimal(xero) - Decimal(read) == Decimal(str(invoice["Total"])), refused


@pytest.mark.parametrize("exempt", ["revaluation", "refused-prepayments", "refused-overpayment-refund"])
def test_xero_invoice_missing_from_the_read_is_refused_beside_what_the_adjustment_may_carry(tmp_path, exempt):
    """The adjustment may carry on a receivable or payable account only the amount Xero keeps
    there without listing it: a revaluation the day's currency gains line balances, or a refund
    of an overpayment or prepayment Xero would not share. An open invoice the read missed on such
    a day is still refused naming the account, the difference being the invoice alone."""
    from celerp.connectors.xero import xero_when
    books = build.simulate(transfers=False)
    year_end = lambda day: next(d for d in build.YEAR_ENDS if d >= day)  # noqa: E731
    carried = Decimal(0)
    if exempt == "refused-overpayment-refund":
        payload, over = _refunded_overpayment(books)
    invoice = _open_sales_invoice(build.snapshot(books))
    on = year_end(xero_when(invoice["Date"]).date())
    if exempt == "refused-overpayment-refund" and year_end(over.on + timedelta(days=5)) == on:
        carried = -next(p.amount for p in over.postings if p.account == "610")
    if exempt == "revaluation":
        carried = Decimal("12.40")
        books.post(on, "Currency Revaluation", [build.Posting("610", carried, "Unrealised currency gain"),
                                                build.Posting("499", -carried, "Unrealised currency gain")])
    if exempt != "refused-overpayment-refund":
        payload = build.snapshot(books)
    part = "Overpayments" if exempt == "refused-overpayment-refund" else "Prepayments"
    if exempt != "revaluation":
        payload["pages"][part], payload["progress"][part], payload["unreadable"] = [], 0, [part]
    refused = _refused(tmp_path, _without_record(payload, "Invoices",
                                                 lambda r: r.get("InvoiceNumber") == invoice["InvoiceNumber"]))
    xero, read = re.search(r"610 Accounts Receivable at (-?[\d.]+), .* come to (-?[\d.]+)\.", refused).groups()
    assert Decimal(xero) - Decimal(read) == Decimal(str(invoice["Total"])) + carried, refused


def _named_record(payload: dict, resource: str, field: str, missed_id: str) -> int:
    """The 1-based position among *resource*'s records of the first one whose *field* names *missed_id*."""
    rows = [r for p in payload["pages"][resource] for r in p["body"][resource]]
    return next(n for n, r in enumerate(rows, 1) if (r.get(field) or {}).get(f"{field}ID") == missed_id)


@pytest.mark.parametrize("missed, field, by", [("Contacts", "Contact", "Invoices"), ("Invoices", "Invoice", "Payments")],
                         ids=["contact-named-by-an-invoice", "invoice-named-by-a-payment"])
def test_a_record_the_read_missed_that_another_names_is_refused_naming_that_one(tmp_path, missed, field, by):
    """A record the read missed (it moved between pages) is still named by the records that point
    to it: an invoice names its contact, a payment its invoice. Xero lists every one of them, so
    the read is refused naming the record that points to the missing one, never carried under the
    name the pointer quotes or dropped with the payment, the money then left to the adjustment."""
    from celerp.importers.adapters.exports.xero import FIELD, NO_ACTIVITY, RECORD_IDS
    payload = build.snapshot(build.simulate(transfers=False))
    pointers = [r for p in payload["pages"][by] for r in p["body"][by] if r.get("Status") not in NO_ACTIVITY]
    target = pointers[len(pointers) // 2][field][f"{field}ID"]
    index = _named_record(payload, by, field, target)
    refused = _refused(tmp_path, _without_record(payload, missed, lambda r: r[RECORD_IDS[missed]] == target))
    assert refused == t(FIELD, resource=by, index=index, field=field), refused


def test_xero_revaluation_of_receivables_is_adjusted_not_refused(tmp_path):
    """A revaluation Xero keeps on the receivable account but does not list moves a currency
    gains account the same day, so it is carried by the adjustment, not taken for a missed record."""
    from celerp.importers.adapters.exports.xero import read_xero
    books = build.simulate(transfers=False)
    on = date(2024, 12, 31)
    books.post(on, "Currency Revaluation", [build.Posting("610", Decimal("12.40"), "Unrealised currency gain"),
                                            build.Posting("499", Decimal("-12.40"), "Unrealised currency gain")])
    book = read_xero(_artifacts(tmp_path, build.snapshot(books)))
    assert _adjustments(book) == {on: [("499", Decimal("-12.40")), ("610", Decimal("12.40"))]}


def test_xero_revaluation_beside_bank_transfers_is_adjusted_not_refused(tmp_path):
    """Money moved between bank accounts is carried by the same day's adjustment as a
    revaluation of the receivables: the bank lines are no part of what the receivable account
    may move by, so the read goes on and the receivable line is the revaluation alone."""
    from celerp.importers.adapters.exports.xero import read_xero
    books = build.simulate()
    on = build.YEAR_ENDS[-1]
    books.post(on, "Currency Revaluation", [build.Posting("610", Decimal("12.40"), "Unrealised currency gain"),
                                            build.Posting("499", Decimal("-12.40"), "Unrealised currency gain")])
    carried = dict(_adjustments(read_xero(_artifacts(tmp_path, build.snapshot(books))))[on])
    assert carried["610"] == Decimal("12.40") and carried.keys() & build.BANKS, carried


@pytest.mark.parametrize("revalued", [False, True], ids=["plain-day", "revaluation-day"])
@pytest.mark.parametrize("refused_part", [False, True], ids=["missed-in-both-lists", "prepayments-refused"])
@pytest.mark.parametrize("sales", [True, False], ids=["customer", "supplier"])
def test_xero_prepayment_missing_from_the_read_is_refused_whatever_the_day_carries(tmp_path, sales, refused_part, revalued):
    """A prepayment the read missed moves a bank account and the receivable or payable account,
    and no customer or supplier shows it: both of Xero's lists lack it, or Xero would not share
    Prepayments and the bank list lacks it. A revaluation of the receivables on the same trial
    balance day explains its own amount there and nothing more, so the read is refused naming the
    account, the difference being the prepayment beside the revaluation."""
    amount, gain = Decimal("55.55"), Decimal("12.40")
    books = build.simulate(transfers=False)
    on = build.YEAR_ENDS[-1]
    contact = "Keystone Imports Inc" if sales else build.SUPPLIERS[0][0]
    books.prepay(contact, sales, amount, on - timedelta(days=3), "090")
    if revalued:
        books.post(on, "Currency Revaluation", [build.Posting("610", gain, "Unrealised currency gain"),
                                                build.Posting("499", -gain, "Unrealised currency gain")])
    is_missed = lambda r: r["Type"].endswith("-PREPAYMENT") and Decimal(str(r["Total"])) == amount  # noqa: E731
    payload = _without_record(build.snapshot(books), "BankTransactions", is_missed)
    if refused_part:
        payload["pages"]["Prepayments"], payload["progress"]["Prepayments"], payload["unreadable"] = [], 0, ["Prepayments"]
    else:
        payload = _without_record(payload, "Prepayments", is_missed)
    account = "610 Accounts Receivable" if sales else "800 Accounts Payable"
    refused = _refused(tmp_path, payload)
    assert _control_difference(refused, on, account) == -amount + (gain if sales and revalued else 0), refused


def _open_foreign_bill(books: build.Books, on: date) -> None:
    """A supplier's bill in a foreign currency, still unpaid on *on*: the payable account then
    holds a foreign balance that day, as the receivable account does."""
    issued = on - timedelta(days=10)
    books.issue(build.Document("BILL-USD", "Bill", build.SUPPLIERS[0][0], "USD", issued, issued + timedelta(days=30),
                               [build.Line(None, "Imported timber", Decimal(1), Decimal("400.00"), "429", "No VAT",
                                           "North", "Alpha")], reference="SUSD"))


def _prepayments_missed(books: build.Books, on: date, amount: Decimal, *sides: bool) -> dict:
    """The snapshot of *books* after a prepayment of *amount* on each of *sides* (a customer's
    when true, a supplier's when not), read without any of them in either of Xero's lists."""
    for sales in sides:
        books.prepay("Keystone Imports Inc" if sales else build.SUPPLIERS[0][0], sales, amount,
                     on - timedelta(days=3), "090")
    payload = build.snapshot(books)
    for sales in sides:
        kind = ("RECEIVE" if sales else "SPEND") + "-PREPAYMENT"
        is_missed = lambda r: r["Type"] == kind and Decimal(str(r["Total"])) == amount  # noqa: E731
        payload = _without_record(_without_record(payload, "BankTransactions", is_missed), "Prepayments", is_missed)
    return payload


def _control_difference(refused: str, on: date, account: str) -> Decimal:
    found = re.search(rf"on {on.isoformat()} .* shows {account} at (-?[\d.]+), .* come to (-?[\d.]+)\.", refused)
    assert found, refused
    xero, read = map(Decimal, found.groups())
    return xero - read


def test_xero_supplier_prepayment_missing_from_the_read_is_refused_beside_a_revaluation(tmp_path):
    """A supplier's prepayment the read missed, with the payable account holding a foreign balance
    on a day the receivables are revalued: the payable account moves by the prepayment, which no
    currency gains line carries, so the read is refused naming one of the two accounts and what
    it differs by: the prepayment, or the revaluation the prepayment keeps from being carried."""
    amount, gain = Decimal("55.55"), Decimal("12.40")
    books = build.simulate(transfers=False)
    on = build.YEAR_ENDS[-1]
    _open_foreign_bill(books, on)
    books.post(on, "Currency Revaluation", [build.Posting("610", gain, "Unrealised currency gain"),
                                            build.Posting("499", -gain, "Unrealised currency gain")])
    refused = _refused(tmp_path, _prepayments_missed(books, on, amount, False))
    assert _control_difference(refused, on, "(?:610 Accounts Receivable|800 Accounts Payable)") in (gain, -amount), refused


def test_xero_prepayments_missing_on_both_sides_are_refused_without_a_revaluation(tmp_path):
    """A customer's and a supplier's prepayment of the same amount, both missed by the read, move
    the receivable and the payable account by equal and opposite amounts. Both accounts hold
    foreign balances, but no currency gains account moved that day, so nothing was revalued and
    the read is refused naming the first of them."""
    amount = Decimal("55.55")
    books = build.simulate(transfers=False)
    on = build.YEAR_ENDS[-1]
    _open_foreign_bill(books, on)
    refused = _refused(tmp_path, _prepayments_missed(books, on, amount, True, False))
    assert _control_difference(refused, on, "610 Accounts Receivable") == -amount, refused


def _gain_against_bank(books: build.Books, on: date) -> Decimal:
    """A line Xero lists no record for, moving a currency gains account against a bank account."""
    books.post(on, "Realised gain", [build.Posting("090", Decimal("5.00"), "gain"),
                                     build.Posting("499", Decimal("-5.00"), "gain")])
    return Decimal("-5.00")


def _prepayment_a_revaluation_hides(books: build.Books, on: date, sales: bool) -> tuple[dict, Decimal]:
    """The snapshot of *books* after a prepayment the read missed and a revaluation of exactly its
    amount on the same account and day, and what the currency gains account then differs by: the
    account ties to Xero's, only the bank account and the gains account differ."""
    amount = Decimal("12.40")
    _open_foreign_bill(books, on)
    account, hides = ("610", amount) if sales else ("800", -amount)
    books.post(on, "Currency Revaluation", [build.Posting(account, hides, "Unrealised currency gain"),
                                            build.Posting("499", -hides, "Unrealised currency gain")])
    return _prepayments_missed(books, on, amount, sales), -hides


@pytest.mark.parametrize("case", ["gain-against-bank", "customer-prepayment-hidden", "supplier-prepayment-hidden"])
def test_xero_currency_gain_no_record_explains_is_left_for_review_never_adjusted_or_refused(tmp_path, case):
    """A currency gains line on a day the receivable or payable account holds a foreign balance,
    with every such account equal to Xero's: a gain Xero booked against a bank account, or a
    prepayment the read missed that a revaluation of exactly its amount hides. The records cannot
    tell the two apart, so the day is neither refused naming an account that ties, nor adjusted
    with the prepayment gone unseen: no account is adjusted that day, and no later day adjusts the
    gain its trial balance still carries. The coverage names the gains account with its amount
    once, on the day it arose, and the verification fails for that day with a check the person
    may accept on review."""
    from celerp.importers.adapters.base import MigrationDecisions
    from celerp.importers.adapters.exports.adapter import XeroAdapter
    from celerp.importers.adapters.exports.book import UNEXPLAINED_DAY
    from celerp.importers.adapters.exports.xero import UNEXPLAINED, UNEXPLAINED_NOTE, read_xero
    from celerp.importers.schema import CIFMode, CoverageClass
    from celerp.services.migrations import _reviewable, _unread_row
    books = build.simulate(transfers=False)
    on = build.YEAR_ENDS[-1]
    if case == "gain-against-bank":
        gain = _gain_against_bank(books, on)
        payload = build.snapshot(books)
    else:
        payload, gain = _prepayment_a_revaluation_hides(books, on, case.startswith("customer"))
    artifacts = _artifacts(tmp_path, payload)
    book = read_xero(artifacts)
    days = [day for day in sorted(book.trial_balances) if day >= on]
    assert len(days) > 1 and book.unexplained == {on: {"499": gain}}
    assert not set(days) & set(_adjustments(book))
    row = next(r for r in XeroAdapter().inspect(artifacts).coverage if r.source_type == UNEXPLAINED)
    assert (row.count, row.coverage_class) == (1, CoverageClass.MAPPED_WITH_LOSS)
    assert row.note == t(UNEXPLAINED_NOTE, lines=f"{on.isoformat()}: 499 {book.accounts['499'].name} {gain}")
    assert row.note != UNEXPLAINED_NOTE and "Accounts Receivable" not in row.note and "Accounts Payable" not in row.note
    expected = XeroAdapter().source_expectations(artifacts, MigrationDecisions(mode=CIFMode.FULL_HISTORY))
    assert [key for key in expected.unread if key.startswith(UNEXPLAINED_DAY)] == [f"{UNEXPLAINED_DAY} {on.isoformat()}"]
    failed = _unread_row(*next((key, count) for key, count in expected.unread.items() if key.startswith(UNEXPLAINED_DAY)))
    assert failed["result"] == "fail" and _reviewable(failed)


def _differences(book) -> dict[date, dict[str, Decimal]]:
    """Where the rebuilt ledger, adjustments included, differs from Xero's trial balance, by day."""
    from celerp.importers.adapters.exports import steps
    return {on: found for on, stated, running in steps.held_trial_balances(book)
            if (found := {code: stated[code] - running[code] for code in sorted(stated)
                          if stated[code] != running[code]})}


def test_xero_currency_gain_no_record_explains_holds_only_itself_beside_the_days_refund(tmp_path):
    """The refund of an overpayment Xero would not share names its bank account and its amount,
    so the records explain what it moves: on a day left for review it is adjusted exactly as in
    the same books without the gain. Only the gain is held: the ledger differs from Xero's on
    that day and every later one by the gain alone, on the gains account and the bank account,
    never on the receivable account, and the coverage names exactly that amount."""
    from celerp.importers.adapters.exports.adapter import XeroAdapter
    from celerp.importers.adapters.exports.xero import UNEXPLAINED, UNEXPLAINED_NOTE, read_xero
    read = {}
    for name in ("plain", "gain"):
        each = build.simulate(transfers=False)
        payload, over = _refunded_overpayment(each)
        on = min(day for day in build.YEAR_ENDS if day >= over.on + timedelta(days=5))
        _open_foreign_bill(each, on)
        gain = _gain_against_bank(each, on) if name == "gain" else None
        refund = payload["pages"]["Payments"][-1]["body"]["Payments"][-1]
        payload = build.snapshot(each)
        payload["pages"]["Payments"][-1]["body"]["Payments"].append(refund)
        payload["pages"]["Overpayments"], payload["progress"]["Overpayments"] = [], 0
        payload["unreadable"] = ["Overpayments"]
        read[name] = _artifacts(tmp_path, payload, f"{name}.json")
    without, book = read_xero(read["plain"]), read_xero(read["gain"])
    refunded = _adjustments(without)[on]
    assert not _differences(without) and "610" in dict(refunded) and book.unexplained == {on: {"499": gain}}
    assert _adjustments(book).get(on) == refunded
    later = [day for day in sorted(book.trial_balances) if day >= on]
    assert len(later) > 1
    assert _differences(book) == {day: {"090": -gain, "499": gain} for day in later}
    row = next(r for r in XeroAdapter().inspect(read["gain"]).coverage if r.source_type == UNEXPLAINED)
    assert row.note == t(UNEXPLAINED_NOTE, lines=f"{on.isoformat()}: 499 {book.accounts['499'].name} {gain}")


def _revalued(books: build.Books, on: date) -> list[tuple[str, Decimal]]:
    """A revaluation of the customers' foreign balances on *on*, and the adjustment that carries it."""
    gain = Decimal("12.40")
    books.post(on, "Currency Revaluation", [build.Posting("610", gain, "Unrealised currency gain"),
                                            build.Posting("499", -gain, "Unrealised currency gain")])
    return [("499", -gain), ("610", gain)]


@pytest.mark.parametrize("later", ["revaluation", "nothing"])
def test_xero_currency_gain_no_record_explains_is_kept_out_of_every_later_day(tmp_path, later):
    """A trial balance is cumulative, so a gain left for review at one year end is still in every
    later one. It is named once, on the day it arose, and each later day is judged and adjusted on
    what that day adds: a revaluation of the customers' balances at the next year end is adjusted
    exactly as in the same books without the gain, never refused as a record the read missed."""
    from celerp.importers.adapters.exports.adapter import XeroAdapter
    from celerp.importers.adapters.exports.xero import UNEXPLAINED, read_xero
    earlier, on = build.YEAR_ENDS[-2], build.YEAR_ENDS[-1]
    plain, books = build.simulate(transfers=False), build.simulate(transfers=False)
    gain = _gain_against_bank(books, earlier)
    revaluation = [_revalued(each, on) for each in (plain, books)][0] if later == "revaluation" else None
    without = _adjustments(read_xero(_artifacts(tmp_path, build.snapshot(plain), "plain.json")))
    artifacts = _artifacts(tmp_path, build.snapshot(books))
    book = read_xero(artifacts)
    assert book.unexplained == {earlier: {"499": gain}}
    assert earlier not in _adjustments(book)
    assert {day: lines for day, lines in _adjustments(book).items() if day > earlier} == \
        {day: lines for day, lines in without.items() if day > earlier}
    assert _adjustments(book).get(on) == revaluation
    row = next(r for r in XeroAdapter().inspect(artifacts).coverage if r.source_type == UNEXPLAINED)
    assert row.count == 1 and row.note.count(str(gain)) == 1 and on.isoformat() not in row.note


def test_xero_revaluation_is_adjusted_on_the_day_of_a_currency_gain_no_record_explains(tmp_path):
    """A year end that revalues the customers' balances and also carries a gain no record
    explains: the revaluation moves the receivable account by less than the gains lines carry,
    so it is adjusted against them as it is alone, and what the gains lines carry beyond it is
    left for review with every other difference of the day. The read is not refused."""
    from celerp.importers.adapters.exports.xero import read_xero
    books = build.simulate(transfers=False)
    on = build.YEAR_ENDS[-1]
    gain = _gain_against_bank(books, on)
    revaluation = _revalued(books, on)
    book = read_xero(_artifacts(tmp_path, build.snapshot(books)))
    assert book.unexplained == {on: {"499": gain}}
    assert _adjustments(book).get(on) == revaluation
    assert not any(day > on for day in _adjustments(book))


def _unrealised_gains_account(monkeypatch) -> str:
    """The books' chart with an Unrealised Currency Gains account of its own, as Xero keeps it:
    apart from Realised Currency Gains. Returns its code."""
    monkeypatch.setitem(build.SYSTEM_ACCOUNTS, "430", "UNREALISEDCURRENCYGAIN")
    return "430"


def test_xero_revaluation_is_adjusted_beside_a_currency_loss_no_record_explains(tmp_path, monkeypatch):
    """Xero books a revaluation to Unrealised Currency Gains and a realised loss to Realised
    Currency Gains. A year end with a revaluation gain on the customers' balances and a larger
    realised loss against a bank account that no record explains: the unrealised gains line
    carries the revaluation whole, so it is adjusted as it is alone, and the loss is left for
    review on its own account. The read is not refused as a record it missed."""
    from celerp.importers.adapters.exports.xero import read_xero
    unrealised = _unrealised_gains_account(monkeypatch)
    books = build.simulate(transfers=False)
    on = build.YEAR_ENDS[-1]
    loss, gain = Decimal("20.00"), Decimal("12.40")
    books.post(on, "Realised loss", [build.Posting("090", -loss, "loss"), build.Posting("499", loss, "loss")])
    books.post(on, "Currency Revaluation", [build.Posting("610", gain, "Unrealised currency gain"),
                                            build.Posting(unrealised, -gain, "Unrealised currency gain")])
    book = read_xero(_artifacts(tmp_path, build.snapshot(books)))
    assert book.unexplained == {on: {"499": loss}}
    assert _adjustments(book).get(on) == [(unrealised, -gain), ("610", gain)]
    assert _differences(book)[on] == {"090": -loss, "499": loss}


def test_xero_revaluation_carried_by_two_gains_accounts_leaves_only_the_gain_beyond_it(tmp_path, monkeypatch):
    """A year end whose revaluation gain on the customers' balances is carried partly by
    Unrealised Currency Gains and partly by Realised Currency Gains, which also holds a gain
    against a bank account that no record explains: each gains account carries its part of the
    revaluation, in order of code and no more than is left of it, so the adjustment balances
    and only the gain beyond the revaluation is left for review."""
    from celerp.importers.adapters.exports.xero import read_xero
    unrealised = _unrealised_gains_account(monkeypatch)
    books = build.simulate(transfers=False)
    on = build.YEAR_ENDS[-1]
    first, second, beyond = Decimal("7.00"), Decimal("5.40"), Decimal("4.00")
    books.post(on, "Currency Revaluation", [build.Posting("610", first, "Unrealised currency gain"),
                                            build.Posting(unrealised, -first, "Unrealised currency gain")])
    books.post(on, "Currency Revaluation", [build.Posting("610", second, "Currency gain"),
                                            build.Posting("499", -second, "Currency gain")])
    books.post(on, "Gain", [build.Posting("090", beyond, "gain"), build.Posting("499", -beyond, "gain")])
    book = read_xero(_artifacts(tmp_path, build.snapshot(books)))
    assert book.unexplained == {on: {"499": -beyond}}
    assert _adjustments(book).get(on) == [(unrealised, -first), ("499", -second), ("610", first + second)]
    assert _differences(book)[on] == {"090": beyond, "499": -beyond}


def test_xero_record_missed_beside_a_currency_loss_no_record_explains_is_refused(tmp_path, monkeypatch):
    """The realised loss carries nothing against a receivable that rose: with no unrealised gain
    that day, a customer's refund the read missed is refused naming the receivable account,
    whatever the realised gains account moved against the bank account."""
    unrealised = _unrealised_gains_account(monkeypatch)
    books = build.simulate(transfers=False)
    on = build.YEAR_ENDS[-1]
    _open_foreign_bill(books, on)
    amount, short = Decimal("12.40"), Decimal("3.00")
    books.post(on, "Realised loss", [build.Posting("090", Decimal("-20.00"), "loss"),
                                     build.Posting("499", Decimal("20.00"), "loss")])
    books.post(on, "Missed", [build.Posting("610", amount, "missed"), build.Posting("090", -amount, "missed")])
    refused = _refused(tmp_path, build.snapshot(books))
    assert _control_difference(refused, on, "610 Accounts Receivable") == amount, refused
    books.post(on, "Currency Revaluation", [build.Posting("610", short, "Unrealised currency gain"),
                                            build.Posting(unrealised, -short, "Unrealised currency gain")])
    refused = _refused(tmp_path, build.snapshot(books))
    assert _control_difference(refused, on, "610 Accounts Receivable") == amount + short, refused


def test_xero_record_missed_after_a_currency_gain_no_record_explains_is_still_refused(tmp_path):
    """The gain left for review at an earlier year end excuses nothing later: a customer's
    prepayment the read missed before the next year end is refused naming the receivable account
    and what the records read come to there, which differ from Xero's by the prepayment alone."""
    amount = Decimal("55.55")
    books = build.simulate(transfers=False)
    _gain_against_bank(books, build.YEAR_ENDS[-2])
    on = build.YEAR_ENDS[-1]
    refused = _refused(tmp_path, _prepayments_missed(books, on, amount, True))
    assert _control_difference(refused, on, "610 Accounts Receivable") == -amount, refused


@pytest.mark.parametrize("beside", ["bank-revaluation", "payables-revalued-the-other-way"])
def test_xero_revaluation_of_receivables_is_adjusted_beside_another_revaluation(tmp_path, beside):
    """The day's revaluation of the receivables is carried by the adjustment whatever else Xero
    revalued that day: a foreign bank account, which Xero revalues against its Bank Revaluations
    account, or the payables, which move the other way against the same currency gains account."""
    from celerp.importers.adapters.exports.xero import read_xero
    books = build.simulate(transfers=False)
    on = build.YEAR_ENDS[-1]
    if beside == "bank-revaluation":
        books.post(on, "Currency Revaluation", [build.Posting("610", Decimal("12.40"), "Unrealised currency gain"),
                                                build.Posting("499", Decimal("-12.40"), "Unrealised currency gain")])
        books.post(on, "Currency Revaluation", [build.Posting("091", Decimal("-37.21"), "Unrealised currency loss"),
                                                build.Posting("497", Decimal("37.21"), "Unrealised currency loss")])
        carried = [("091", Decimal("-37.21")), ("497", Decimal("37.21")), ("499", Decimal("-12.40")),
                   ("610", Decimal("12.40"))]
    else:
        _open_foreign_bill(books, on)
        books.post(on, "Currency Revaluation", [build.Posting("610", Decimal("12.40"), "Unrealised currency gain"),
                                                build.Posting("800", Decimal("-9.10"), "Unrealised currency loss"),
                                                build.Posting("499", Decimal("-3.30"), "Unrealised currency gain")])
        carried = [("499", Decimal("-3.30")), ("610", Decimal("12.40")), ("800", Decimal("-9.10"))]
    assert _adjustments(read_xero(_artifacts(tmp_path, build.snapshot(books))))[on] == carried


def test_transfers_reconcile_by_adjustment(tmp_path, books):
    """Transfers between bank accounts are not readable as a whole: each year end's
    adjustment carries that year's per account, and the findings name every line."""
    from celerp.importers.adapters.exports.adapter import XeroAdapter
    from celerp.importers.adapters.exports.xero import read_xero
    from celerp.importers.schema import CoverageClass
    artifacts = _artifacts(tmp_path, build.snapshot(books))
    book = read_xero(artifacts)
    expected, start = {}, date.min
    for on in build.YEAR_ENDS:
        moved: dict[str, Decimal] = defaultdict(Decimal)
        for j in books.journals:
            if j.source == "Bank Transfer" and start < j.on <= on:
                for p in j.postings:
                    moved[p.account] += p.amount
        expected[on], start = sorted((c, v) for c, v in moved.items() if v), on
    assert _adjustments(book) == expected
    for on in build.YEAR_ENDS:
        assert _rebuilt(book, on) == {c: v for c, v in books.balances(on).items() if v}
    row = next(r for r in XeroAdapter().inspect(artifacts).coverage if r.source_type == ADJUSTMENT)
    names = {c: n for c, n, _, _ in build.CHART}
    assert row.coverage_class == CoverageClass.MAPPED_WITH_LOSS and row.count == len(build.YEAR_ENDS)
    assert "do not share" in row.note or "does not share" in row.note
    for on, lines in expected.items():
        for code, amount in lines:
            assert f"{on.isoformat()}: {code} {names[code]} {amount}" in row.note
    halves = next(r for r in XeroAdapter().inspect(artifacts).coverage if r.source_type == "Bank transfer")
    assert halves.coverage_class == CoverageClass.MAPPED_WITH_LOSS and halves.count == book.skipped["Bank transfer"]
    assert halves.note == t("migration.coverage_xero_transfer_note")


def test_archived_account_with_a_balance_imports_active_and_is_named(tmp_path, books):
    """An account archived in Xero that still holds a balance comes in active, so the balance
    stays reachable, and the findings name it; an archived account with nothing on it stays
    archived."""
    from celerp.importers.adapters.exports.adapter import XeroAdapter
    from celerp.importers.adapters.base import MigrationDecisions
    from celerp.importers.schema import CIFMode, CoverageClass
    held = books.balances(build.YEAR_ENDS[-1])
    names = {c: n for c, n, _, _ in build.CHART}
    used = {p.account for j in books.journals for p in j.postings}
    kept = next(c for c in names if held.get(c))
    idle = next(c for c in names if c not in used)
    payload = build.snapshot(books)
    for page in payload["pages"]["Accounts"]:
        for row in page["body"]["Accounts"]:
            if row["Code"] in (kept, idle):
                row["Status"] = "ARCHIVED"
    artifacts = _artifacts(tmp_path, payload)
    row = next(r for r in XeroAdapter().inspect(artifacts).coverage
               if r.source_type == "Inactive account with a balance")
    assert row.coverage_class == CoverageClass.MAPPED_WITH_LOSS and row.count == 1
    balance = books.balances(date.max)[kept]
    assert row.note == t("migration.coverage_inactive_balance_note",
                         accounts=f"{kept} {names[kept]} ({'-' if balance < 0 else ''}£{abs(balance):,.2f})")
    bundle = XeroAdapter().build_manifest(artifacts, MigrationDecisions(mode=CIFMode.FULL_HISTORY)).bundle
    active = {a.code: a.is_active for a in bundle.accounts}
    assert active[kept] is True and active[idle] is False


def _first_invoice(payload: dict) -> dict:
    return payload["pages"]["Invoices"][0]["body"]["Invoices"][0]


@pytest.mark.parametrize("damage", [
    lambda p: _first_invoice(p).update(InvoiceID=5),
    lambda p: _first_invoice(p).pop("InvoiceID"),
    lambda p: _first_invoice(p).update(Total=["abc"]),
    lambda p: _first_invoice(p).update(Date="/Date(x)/"),
    lambda p: _first_invoice(p).update(Status="SHIPPED"),
    lambda p: p["progress"].update(Invoices=p["progress"]["Invoices"] - 1),
    lambda p: p["pages"]["Invoices"][0]["body"].update(Invoices=5),
    lambda p: p["pages"]["Invoices"][0]["body"]["Invoices"].__setitem__(0, "invoice"),
], ids=["id-not-string", "id-missing", "amount-not-number", "date-unparseable", "status-unlisted",
        "pages-short", "page-not-a-list", "record-not-an-object"])
def test_xero_snapshot_invalid_content_refused(tmp_path, books, damage):
    from celerp.importers.adapters.base import ScanError
    from celerp.importers.adapters.exports.xero import read_xero
    payload = build.snapshot(books)
    damage(payload)
    with pytest.raises(ScanError) as refused:
        read_xero(_artifacts(tmp_path, payload))
    assert "Invoices" in str(refused.value)
    if "progress" not in str(refused.value).lower():
        assert "1" in str(refused.value)  # the record's position


def test_a_snapshot_past_the_limit_is_refused_by_its_size_unparsed(tmp_path, books, monkeypatch):
    """The snapshot reader charges what it holds to the import memory budget: a snapshot one
    byte past the limit is refused by its size, before it is parsed; one at the limit is read.
    Detection still recognises it by its leading bytes: only the read applies the limit."""
    from celerp.importers.adapters.base import SourceRevisionError
    from celerp.importers.adapters.exports import xero
    artifacts = _artifacts(tmp_path, build.snapshot(books))
    size = artifacts[0].size_bytes
    monkeypatch.setattr(xero, "MAX_SNAPSHOT_BYTES", size)
    assert xero.matches(artifacts) and xero.read_xero(artifacts).company_name == build.COMPANY
    monkeypatch.setattr(xero, "MAX_SNAPSHOT_BYTES", size - 1)
    _no_parse(monkeypatch)
    assert xero.matches(artifacts)
    with pytest.raises(SourceRevisionError) as refused:
        xero.read_xero(artifacts)
    assert str(refused.value) == t("migration.err_xero_snapshot_too_large", limit=f"{(size - 1) / 10 ** 6:.3g}")


def test_the_snapshot_limit_charges_the_read_to_the_import_memory_budget():
    """The limit is the Xero file's declared per-file limit, and a read of a snapshot that size
    stays within what one import may hold in memory."""
    from celerp.importers import tabular
    from celerp.importers.adapters.exports import xero
    from celerp.importers.adapters.exports.adapter import XeroAdapter
    from celerp.services.migration_scan_store import _per_file_limit
    assert _per_file_limit(XeroAdapter) == xero.MAX_SNAPSHOT_BYTES
    assert xero.MAX_SNAPSHOT_BYTES * xero.HELD_PER_BYTE <= tabular.MAX_HELD
    assert xero.MAX_HELD is tabular.MAX_HELD


def test_xero_snapshot_of_another_kind_or_without_its_organisation_refused(tmp_path, books):
    """A file that is not a Xero snapshot is refused as unreadable, and a snapshot whose
    organisation read came back empty is refused naming that read."""
    from celerp.importers.adapters.base import ScanError
    from celerp.importers.adapters.exports.xero import read_xero
    with pytest.raises(ScanError) as refused:
        read_xero(_artifacts(tmp_path, build.snapshot(books, kind="qbo-export")))
    assert str(refused.value) == t("migration.err_xero_snapshot_unreadable")
    payload = build.snapshot(books)
    payload["pages"]["Organisation"][0]["body"]["Organisations"] = []
    with pytest.raises(ScanError) as refused:
        read_xero(_artifacts(tmp_path, payload))
    assert str(refused.value) == t("migration.err_xero_snapshot_field", resource="Organisation", index=1,
                                   field="Organisations")
    assert "https://github.com/celerp/celerp/issues" in str(refused.value), "Xero returns the same record on a fresh read"


def test_xero_snapshot_amount_past_the_money_limit_refused(tmp_path, books):
    """A number too large to be money refuses the snapshot naming the record and its field."""
    from celerp.importers.adapters.base import ScanError
    from celerp.importers.adapters.exports import xero
    from celerp.importers.adapters.exports.xero import read_xero
    payload = build.snapshot(books)
    _first_invoice(payload)["Total"] = 1e20
    with pytest.raises(ScanError) as refused:
        read_xero(_artifacts(tmp_path, payload))
    assert str(refused.value) == t(xero.FIELD, resource="Invoices", index=1, field="Total")


def test_xero_snapshot_reads_without_a_base_rate_or_due_date(tmp_path, books):
    """A record in the base currency is its own amount, whether or not it states a rate, and an
    document without a due date reads with none."""
    from celerp.importers.adapters.exports.xero import read_xero
    stated = read_xero(_artifacts(tmp_path, build.snapshot(books)))
    payload = build.snapshot(books)
    for pages in payload["pages"].values():
        for page in pages:
            for rows in page["body"].values():
                for row in rows if isinstance(rows, list) else []:
                    row.pop("DueDate", None)
                    if row.get("CurrencyCode") == build.BASE:
                        row.pop("CurrencyRate", None)
    bare = read_xero(_artifacts(tmp_path, payload))
    assert bare.journals == stated.journals
    assert {k: d.total for k, d in bare.documents.items()} == {k: d.total for k, d in stated.documents.items()}
    assert {d.due for d in bare.documents.values()} == {None}


def test_xero_snapshot_document_without_a_number_or_listed_item(tmp_path, books):
    """An invoice with no number reads by its Xero id, and an item code missing from the item list
    is added from its line."""
    from celerp.importers.adapters.exports.xero import document_key, read_xero
    payload = build.snapshot(books)
    row = next(r for r in payload["pages"]["Invoices"][0]["body"]["Invoices"]
               if r["Status"] != "DELETED" and r["LineItems"])
    row.pop("InvoiceNumber", None)
    row["LineItems"][0]["ItemCode"] = "LOOSE-1"
    row["LineItems"][0]["Description"] = "Loose part"
    book = read_xero(_artifacts(tmp_path, payload))
    doc = book.documents[document_key("Invoices", row["InvoiceID"])]
    assert doc.number == row["InvoiceID"]
    assert (book.items["LOOSE-1"].name, book.items["LOOSE-1"].price) == ("Loose part", None)
    assert doc.lines[0].item == "LOOSE-1"


@pytest.mark.parametrize("resource", ["Invoices", "BankTransactions"])
def test_xero_record_naming_a_contact_the_read_lacks_is_refused(tmp_path, books, resource):
    """Xero lists every contact, archived ones too, so a record naming a contact the read does not
    hold is refused naming that record, never imported under the name it quotes."""
    from celerp.importers.adapters.exports.xero import FIELD
    payload = build.snapshot(books)
    rows = payload["pages"][resource][0]["body"][resource]
    index, row = next((n, r) for n, r in enumerate(rows, 1) if r["Status"] != "DELETED" and r.get("Contact"))
    row["Contact"] = {"ContactID": "walk-in-id", "Name": "Walk-in Buyer"}
    assert _refused(tmp_path, payload) == t(FIELD, resource=resource, index=index, field="Contact")


def test_xero_snapshot_rate_too_small_to_convert_refused(tmp_path, books):
    """A foreign record whose rate puts its amount past what money holds refuses the snapshot
    naming the record and the rate."""
    from celerp.importers.adapters.base import ScanError
    from celerp.importers.adapters.exports import xero
    from celerp.importers.adapters.exports.xero import read_xero
    payload = build.snapshot(books)
    rows = payload["pages"]["Invoices"][0]["body"]["Invoices"]
    index, row = next((i, r) for i, r in enumerate(rows, 1) if r["CurrencyCode"] != build.BASE and r["Status"] != "DELETED")
    row["CurrencyRate"] = 1e-300
    with pytest.raises(ScanError) as refused:
        read_xero(_artifacts(tmp_path, payload))
    assert str(refused.value) == t(xero.FIELD, resource="Invoices", index=index, field="CurrencyRate")


@pytest.mark.parametrize("resource", ["Invoices", "BankTransactions"])
def test_xero_snapshot_lines_not_adding_to_the_total_refused(tmp_path, books, resource):
    """A record whose lines and tax do not add up to the total Xero states refuses the snapshot,
    naming the resource and the record's number or reference."""
    from celerp.importers.adapters.base import ScanError
    from celerp.importers.adapters.exports import xero
    from celerp.importers.adapters.exports.xero import read_xero
    payload = build.snapshot(books)
    rows = payload["pages"][resource][0]["body"][resource]
    if resource == "Invoices":
        row = next(r for r in rows if r["Status"] != "DELETED")
        number = row["InvoiceNumber"]
    else:
        row = next(r for r in rows if r["Type"] not in xero.TRANSFERS and r["Status"] == "AUTHORISED")
        number = row["Reference"] or row["BankTransactionID"]
    row["Total"] += 1
    with pytest.raises(ScanError) as refused:
        read_xero(_artifacts(tmp_path, payload))
    assert str(refused.value) == t(xero.TOTAL, resource=resource, number=number)


def test_xero_snapshot_one_contact_two_documents_of_one_number_each_kept(tmp_path, books):
    """A contact with two invoices of the same number (Xero allows it) keeps both, each with its
    own total and its own ledger journal."""
    import copy
    from celerp.importers.adapters.exports.ledger import build_ledger
    from celerp.importers.adapters.exports.xero import read_xero
    from celerp.importers.adapters.base import MigrationDecisions
    from celerp.importers.schema import CIFMode
    payload = build.snapshot(books)
    rows = payload["pages"]["Invoices"][0]["body"]["Invoices"]
    first = next(r for r in rows if r["Status"] == "AUTHORISED" and r["Type"] == "ACCREC" and r["LineItems"]
                 and not r["AmountPaid"] and r["CurrencyCode"] == build.BASE)
    second = copy.deepcopy(first)
    second["InvoiceID"] = "repeat-number-id"
    for ln in second["LineItems"]:
        for name in ("LineAmount", "TaxAmount"):
            if ln.get(name):
                ln[name] *= 2
    for name in ("Total", "TotalTax", "SubTotal", "AmountDue", "AmountPaid"):
        if second.get(name):
            second[name] *= 2
    rows.append(second)
    # Xero's trial balance carries the second invoice too.
    moved = defaultdict(Decimal, {"610": Decimal(str(second["Total"])), "820": -Decimal(str(second["TotalTax"]))})
    for ln in second["LineItems"]:
        moved[ln["AccountCode"]] -= Decimal(str(ln["LineAmount"]))
    _restate_trial_balances(payload, datetime.fromtimestamp(int(second["Date"][6:16]), timezone.utc).date(), moved)
    book = read_xero(_artifacts(tmp_path, payload))
    docs = [d for d in book.documents.values() if d.number == first["InvoiceNumber"] and d.sales]
    assert sorted(d.total for d in docs) == sorted(Decimal(str(r["Total"])) for r in (first, second))
    build_ledger(book, MigrationDecisions(mode=CIFMode.FULL_HISTORY))
    assert all(d.journal for d in docs) and len({d.journal for d in docs}) == 2


def _read_twice(payload: dict, resource: str, row) -> None:
    """*row* read again on the resource's last page, as a paged read returns a record that moved
    between two page reads."""
    from celerp.importers.adapters.exports.xero import collection
    collection(resource, payload["pages"][resource][-1]["body"]).append(row)


def _book_facts(book) -> tuple:
    return (book.documents, [(j.key, j.date, j.lines, j.settles) for j in book.journals], book.contacts,
            book.accounts, book.items, book.tax_codes, book.object_counts, book.skipped, book.company_name)


@pytest.mark.parametrize("resource", sorted(RECORD_IDS))
def test_xero_snapshot_record_read_twice_is_one_record(tmp_path, books, resource):
    """One Xero record is at most one record of the books: read twice unchanged (a paged read can
    return it on two pages), it is kept once and the books are those of a single read; changed
    between the two reads, the snapshot is refused saying the record changed during the read, with
    the record's number in the books, never imported twice."""
    import copy
    from celerp.importers.adapters.base import ScanError
    from celerp.importers.adapters.exports.xero import _body_key, collection, read_xero
    payload = build.snapshot(build.every_kind(books))
    once = read_xero(_artifacts(tmp_path, payload, "once.json"))
    rows = [r for page in payload["pages"][resource] for r in collection(resource, page["body"])]
    first = next(r for r in rows if r.get(RECORD_IDS[resource]))
    _read_twice(payload, resource, copy.deepcopy(first))
    assert _book_facts(read_xero(_artifacts(tmp_path, payload, "twice.json"))) == _book_facts(once)
    # Records are numbered once each: a last page missing its list after the repeat names the next
    # record of the books after the earlier pages'.
    last = payload["pages"][resource][-1]
    body, last["body"] = last["body"], {}
    earlier = {r.get(RECORD_IDS[resource]) or id(r) for page in payload["pages"][resource][:-1]
               for r in collection(resource, page["body"])}
    with pytest.raises(ScanError) as refused:
        read_xero(_artifacts(tmp_path, payload, "unlisted.json"))
    assert str(refused.value) == t("migration.err_xero_snapshot_field", resource=resource, index=len(earlier) + 1,
                                   field=_body_key(resource))
    last["body"] = body
    collection(resource, payload["pages"][resource][-1]["body"])[-1]["UpdatedDateUTC"] = "/Date(1767225600000+0000)/"
    with pytest.raises(ScanError) as refused:
        read_xero(_artifacts(tmp_path, payload, "changed.json"))
    assert str(refused.value) == t("migration.err_xero_snapshot_changed", resource=resource,
                                   index=rows.index(first) + 1)


async def test_xero_invoice_read_twice_imports_its_open_amount_once(real_engine, monkeypatch, tmp_path, books):
    """An open invoice read on two pages imports as one document: the open sales documents in the
    company equal the open sales documents Xero holds, so they tie to the receivable control."""
    import copy
    from celerp.models.projections import Projection
    from test_migration_e2e import _passing, migrate_set
    read = build.pages(books)
    first = next(r for p in read["Invoices"] for r in p["body"]["Invoices"]
                 if r["Status"] == "AUTHORISED" and r["Type"] == "ACCREC" and r["AmountDue"] > 0)
    xero_open: dict[str, Decimal] = defaultdict(Decimal)
    for resource, kind, field, sign in (("Invoices", "ACCREC", "AmountDue", 1),
                                        ("CreditNotes", "ACCRECCREDIT", "RemainingCredit", -1)):
        for r in (r for p in read[resource] for r in p["body"][resource]):
            if r["Type"] == kind and r["Status"] in ("AUTHORISED", "PAID"):
                xero_open[r["CurrencyCode"]] += sign * Decimal(str(r[field]))
    _read_twice({"pages": read}, "Invoices", copy.deepcopy(first))
    data = json.dumps(build.snapshot(books, read=read)).encode()
    run, rejected = await migrate_set(real_engine, [("xero-snapshot.json", data)], {"mode": "full_history"},
                                      monkeypatch, tmp_path, fetched=True)
    assert rejected == []
    _passing(run)
    async with maker(real_engine)() as s:
        docs = [p.state for p in (await s.execute(select(Projection).where(
            Projection.company_id == run.company_id, Projection.entity_type == "doc"))).scalars()]
    open_ar: dict[str, Decimal] = defaultdict(Decimal)
    for doc in docs:
        if doc.get("doc_type") in ("invoice", "credit_note") and doc.get("status") not in ("draft", "void"):
            sign = 1 if doc["doc_type"] == "invoice" else -1
            open_ar[doc.get("currency") or build.BASE] += sign * Decimal(str(doc.get("amount_outstanding") or 0))
    assert {c: v for c, v in open_ar.items() if v} == {c: v for c, v in xero_open.items() if v}
    assert sum(1 for doc in docs if doc.get("doc_type") == "invoice"
               and first["InvoiceNumber"] in (doc.get("ref_id"), doc.get("doc_number"))) == 1


def test_xero_snapshot_bank_transaction_tax_posts_to_its_tax_account(tmp_path, books):
    """A bank transaction line carrying tax posts the tax to its rate's account, the bank line
    taking the whole total."""
    from celerp.importers.adapters.exports import xero
    from celerp.importers.adapters.exports.xero import read_xero
    payload = build.snapshot(books)
    row = next(r for r in payload["pages"]["BankTransactions"][0]["body"]["BankTransactions"]
               if r["Type"] not in xero.TRANSFERS and r["Status"] == "AUTHORISED" and r["CurrencyCode"] == build.BASE)
    row["LineAmountTypes"] = "Exclusive"
    row["LineItems"][0].update(TaxType="OUTPUT2", TaxAmount=10.0)
    row["Total"] += 10.0
    sign = 1 if row["Type"].startswith("RECEIVE") else -1
    book = read_xero(_artifacts(tmp_path, payload))
    journal = next(j for j in book.journals if j.key == f"J:BankTransactions:{row['BankTransactionID']}")
    name = next(r["Name"] for r in payload["pages"]["TaxRates"][0]["body"]["TaxRates"] if r["TaxType"] == "OUTPUT2")
    tax_account = book.tax_account_for(name)
    assert tax_account and (tax_account, Decimal(-sign * 10)) in {(ln.account, ln.amount) for ln in journal.lines}
    assert journal.lines[-1].amount == sign * Decimal(str(row["Total"]))


@pytest.mark.parametrize("code, damage", [
    ("ZZZ", lambda p, c: _first_invoice(p).update(CurrencyCode=c)),
    ("SLL", lambda p, c: p["pages"]["Organisation"][0]["body"]["Organisations"][0].update(BaseCurrency=c)),
    ("ZZZ", lambda p, c: _first_contact(p).update(DefaultCurrency=c)),
], ids=["invoice", "base", "contact"])
def test_xero_snapshot_in_an_unknown_currency_refused_by_name(tmp_path, books, code, damage):
    """A currency code Celerp does not know is refused naming the record that carries it, never
    carried into the import. Xero never lets an organisation change its base currency and locks the
    currency of approved records, so the refusal sends no one back to Xero: it points to where the
    code can be asked for."""
    from celerp.importers.adapters.base import MigrationDecisions, ScanError
    from celerp.importers.adapters.exports.adapter import XeroAdapter
    from celerp.importers.schema import CIFMode
    payload = build.snapshot(books)
    damage(payload, code)
    with pytest.raises(ScanError) as refused:
        XeroAdapter().build_manifest(_artifacts(tmp_path, payload), MigrationDecisions(mode=CIFMode.FULL_HISTORY))
    tail = t("migration.err_source_currency", where="", currency=code).strip()
    assert "github.com/celerp/celerp/issues" in tail and "in Xero" not in tail and "file" not in tail
    where = str(refused.value).removesuffix(tail).strip()
    assert str(refused.value).endswith(tail) and where
    if _first_invoice(payload)["CurrencyCode"] == "ZZZ":
        assert where == f"Invoices {_first_invoice(payload)['InvoiceNumber']}"
    if _first_contact(payload).get("DefaultCurrency") == "ZZZ":
        assert where == _first_contact(payload)["Name"]
    if code == "SLL":
        assert where == t("migration.base_currency"), "the base currency is the cause, not the first record in it"


def _first_contact(payload: dict) -> dict:
    return payload["pages"]["Contacts"][0]["body"]["Contacts"][0]


def _refused(tmp_path, payload) -> str:
    from celerp.importers.adapters.base import ScanError
    from celerp.importers.adapters.exports.xero import read_xero
    with pytest.raises(ScanError) as refused:
        read_xero(_artifacts(tmp_path, payload))
    return str(refused.value)


def _first_journal(payload: dict) -> dict:
    return payload["pages"]["ManualJournals"][0]["body"]["ManualJournals"][0]


def _trial_balance_rows(payload: dict) -> list[dict]:
    return payload["pages"]["Reports/TrialBalance"][0]["body"]["Reports"][0]["Rows"][1]["Rows"]


def test_xero_snapshot_manual_journal_not_balancing_refused(tmp_path, books):
    """A manual journal whose lines do not sum to zero refuses the snapshot naming the record."""
    from celerp.importers.adapters.exports import xero
    payload = build.snapshot(books)
    _first_journal(payload)["JournalLines"][0]["LineAmount"] += 1
    assert _refused(tmp_path, payload) == t(xero.FIELD, resource="ManualJournals", index=1, field="JournalLines")


def test_xero_snapshot_unnarrated_journal_past_the_currency_places_refused_by_number(tmp_path, books):
    """A manual journal with no narration whose amount carries more decimal places than the
    base currency keeps is refused naming the journal by its number in the books."""
    import re
    journal = _first_journal(payload := build.snapshot(books))
    journal["Narration"] = ""
    journal["JournalLines"][0]["LineAmount"] = 10.005
    journal["JournalLines"][1]["LineAmount"] = -10.005
    for line in journal["JournalLines"][2:]:
        line["LineAmount"] = 0
    from celerp.importers.adapters.base import ScanError
    from celerp.importers.adapters.exports.adapter import XeroAdapter
    with pytest.raises(ScanError) as refused:
        XeroAdapter().inspect(_artifacts(tmp_path, payload))
    assert re.match(r"Manual Journal \d+: 10\.005 ", str(refused.value))


def test_xero_snapshot_taxed_rates_post_to_the_tax_account_or_are_refused_without_one(tmp_path, books):
    """Every tax rate that charges tax posts to the chart's tax control account and a rate of
    nothing posts nowhere; a chart with no tax control account is refused naming a taxed rate."""
    from celerp.importers.adapters.exports.xero import read_xero
    payload = build.snapshot(books)
    book = read_xero(_artifacts(tmp_path, payload))
    assert {c.name: c.account for c in book.tax_codes.values()} == {
        name: "820" if rate else None for name, (_, rate) in build.TAX_TYPES.items()}
    for row in payload["pages"]["Accounts"][0]["body"]["Accounts"]:
        if row.get("SystemAccount") == "GST":
            del row["SystemAccount"]
    refused = _refused(tmp_path, payload)
    assert refused in {t("migration.err_source_tax_account", tax=name) for name, (_, rate) in build.TAX_TYPES.items() if rate}


def test_xero_snapshot_journal_line_on_an_account_not_in_the_chart_refused(tmp_path, books):
    """A journal line posting to an account code the chart does not hold refuses the snapshot naming it."""
    lines = _first_journal(payload := build.snapshot(books))["JournalLines"]
    lines[0]["AccountCode"] = lines[1]["AccountCode"] = "999"
    assert _refused(tmp_path, payload) == t("migration.err_xero_account_missing", accounts="999")


def test_xero_snapshot_trial_balance_row_short_of_cells_refused(tmp_path, books):
    """A trial balance row with fewer than its five cells refuses the snapshot naming the report."""
    from celerp.importers.adapters.exports import xero
    payload = build.snapshot(books)
    _trial_balance_rows(payload)[0]["Cells"].pop()
    assert _refused(tmp_path, payload) == t(xero.FIELD, resource="Reports/TrialBalance", index=1, field="Cells")


def test_xero_snapshot_trial_balance_account_read_from_its_label_and_missing_refused(tmp_path, books):
    """A trial balance row without an account id is read by the code in its label; a code the
    chart does not hold refuses the snapshot, listing the code and the label."""
    payload = build.snapshot(books)
    row = _trial_balance_rows(payload)[0]
    row["Cells"][0] = {"Value": "Old suspense (999)"}
    assert _refused(tmp_path, payload) == t("migration.err_xero_account_missing", accounts="999 Old suspense (999)")


async def test_xero_snapshot_invalid_content_fails_fetch(real_engine, real_client, relay, data_dir, scanned):
    _, _, headers = await _company_owner(real_engine)

    def bad_id(body):
        body["Invoices"][0] = {**body["Invoices"][0], "InvoiceID": 5}
        return body
    relay.body_for["Invoices"] = bad_id
    fetch_id = await _confirmed(real_client, relay, headers)
    view = await _run_out(real_client, fetch_id, headers, datetime.now(timezone.utc))
    assert view["status"] == "failed" and "Invoices" in view["error"] and "1" in view["error"], view
    _parts_gone((await _row(real_engine, fetch_id)).scan_token)
    assert scanned == ["scan_reserved"] or scanned == []  # the scan refused, nothing kept
    assert _snapshot_files(data_dir) == []


def _xero_export_zip() -> bytes:
    import io
    import zipfile
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("Chart of Accounts.csv", "*Code,*Name,*Type\n200,Sales,Revenue\n")
    return buf.getvalue()


async def test_uploaded_xero_snapshot_refused(real_engine, real_client, data_dir, books):
    """A Xero file uploaded on any path is refused with the sign-in step, whether the source
    was detected or picked: a snapshot made by hand, or an export someone made from Xero before."""
    uploads = [(("xero-snapshot.json", build.snapshot_bytes(books)), None),
               (("xero-snapshot.json", build.snapshot_bytes(books)), "xero"),
               (("Xero export.zip", _xero_export_zip()), "xero")]

    async def refused(path: str, **kw) -> None:
        for upload, source in uploads:
            data = {"source": source} if source else None
            r = await real_client.post(path, files=multipart(upload), data=data, **kw)
            if path.endswith("several"):  # each file of a Move several companies upload is answered on its own
                newest = r.json()["items"][0]  # the list holds every file sent so far, newest first
                assert r.status_code == 201 and newest["file_name"] == upload[0], r.text
                assert UPLOADED in refusal_text(newest["error"]), r.text
                continue
            assert r.status_code >= 400 and UPLOADED in refusal_text(r.json()["detail"]), (path, source, r.text)

    await refused("/migrations/bootstrap/scan")
    boss, co, headers = await _company_owner(real_engine, "other@example.com")
    await refused("/migrations/scan", headers=headers)
    await refused("/migrations/several", headers=headers)
    await _reset_company(real_client, real_engine, boss, co, "other@example.com")
    await _companyless(real_client, real_engine)
    await refused("/migrations/start-company/scan", headers=_basic())
    assert _snapshot_files(data_dir) == []


@pytest.mark.parametrize("picked", [True, False], ids=["chosen", "detected"])
def test_every_fetched_source_is_refused_as_an_upload_chosen_or_detected(tmp_path, monkeypatch, picked):
    """The recogniser itself refuses an upload of any source Celerp fetches by sign-in, before
    it matches the file to a chosen source, so no upload path depends on its caller to check."""
    from celerp.importers.adapters import registry
    from celerp.importers.adapters.base import Artifact
    from celerp.services import migration_scan_store as store

    fetched = [a for a in registry.list_adapters() if store.is_fetched(a.key)]
    assert fetched, "no source is fetched by sign-in"
    path = tmp_path / "anything.bin"
    path.write_bytes(b"not a file any reader knows")
    artifacts = [Artifact(path, path.name, path.stat().st_size, "0" * 64)]
    for adapter in fetched:
        monkeypatch.setattr(registry, "detect_adapter", lambda _a, adapter=adapter: adapter)
        with pytest.raises(store.ScanStoreError) as refused:
            store._recognise(artifacts, adapter if picked else None, fetched=False)
        assert UPLOADED in refusal_text(refused.value.detail), refused.value.detail


async def test_files_accepted_for_an_upload_leave_out_the_xero_snapshot(real_client, data_dir):
    """An upload no reader knows lists what can be uploaded: each file once, and never the Xero
    snapshot, which Celerp only ever fetches by the Xero sign-in."""
    r = await real_client.post("/migrations/bootstrap/scan", files=multipart(("notes.txt", b"call the bank\n")))
    assert r.status_code == 422, r.text
    detail = refusal_text(r.json()["detail"])
    assert "QuickBooks Online export (.zip)" in detail and "(.zip) (.zip)" not in detail, detail
    assert "Xero" not in detail, detail


# ── One machine ──────────────────────────────────────────────────────────────


async def test_one_xero_fetch_machine(real_engine, real_client, relay, data_dir, monkeypatch, scanned):
    import re

    from celerp.models.migration import MigrationAttachmentFetch
    from celerp.services import migration_scan_store as store
    from celerp.services import migration_xero_attachments as fetching
    from migration_support import staged_run

    sources = [p for _, p in shipped_sources()] + ui_sources()
    loops = [p for p in sources if re.search(r"create_task\([^)]*fetch_loop", p.read_text())]
    assert len(loops) == 1, loops
    callers = [p.name for p in sources if re.search(r"""["']/xero-attachments""", p.read_text())]
    assert callers == ["migration_xero_attachments.py"]

    # due_fetches gives the fetch ids of both jobs; ended and paused fetches are not due.
    from celerp.importers.adapters import registry
    monkeypatch.setattr(registry, "_ADAPTERS", (*registry._ADAPTERS, FakeAdapter()))
    run_id, _, run_user = await staged_run(real_engine, start=False)
    boss, co, headers = await _company_owner(real_engine, "other@example.com")
    now = datetime.now(timezone.utc)
    async with maker(real_engine)() as s:
        attachments = MigrationAttachmentFetch(migration_run_id=run_id, started_by_user_id=run_user,
                                               operation_id=uuid.uuid4(), status="fetching")
        snapshot = MigrationAttachmentFetch(job="snapshot", started_by_user_id=boss, operation_id=uuid.uuid4(),
                                            status="waiting", next_attempt_at=now - timedelta(seconds=1),
                                            scan_owner=store.owner_json(store.company_owner(boss, co)), scan_token=store.reserve(store.company_owner(boss, co)))
        s.add_all([attachments, snapshot])
        await s.commit()
        assert set(await fetching.due_fetches(s, now)) == {attachments.id, snapshot.id}
        snapshot.next_attempt_at = now + timedelta(minutes=5)
        attachments.status = "stopped"
        await s.commit()
        assert await fetching.due_fetches(s, now) == []
        snapshot_id = snapshot.id
        await s.delete(snapshot)
        await s.commit()

    ran: list[uuid.UUID] = []
    real_run = fetching._Fetch.run

    async def recorded(self):
        ran.append(self.row_id)
        return await real_run(self)
    monkeypatch.setattr(fetching._Fetch, "run", recorded)

    # A Stop written while a round reads a page wins over the round's write of that page.
    fetch_id = await _confirmed(real_client, relay, headers)
    token = (await _row(real_engine, fetch_id)).scan_token

    async def stop_now():
        r = await real_client.post(f"{BASE}/{fetch_id}/stop", headers=headers, json=await _reviewed(real_client, fetch_id, headers))
        assert r.json()["status"] == "stopped"
    relay.on_read[("Invoices", "2")] = stop_now
    await _advance(fetch_id, now)
    assert ran and ran[-1] == uuid.UUID(fetch_id) and snapshot_id not in ran
    row = await _row(real_engine, fetch_id)
    assert row.status == "stopped" and row.progress.get("Invoices", 0) <= 1
    assert [m for m, _ in relay.calls].count("DELETE") == 1  # closed by the Stop alone
    _parts_gone(token)
    assert _snapshot_files(data_dir) == [] and "scan_reserved" not in scanned


async def test_fetch_loop_advances_every_due_fetch_past_one_that_fails(real_engine, monkeypatch):
    """Each round advances every due fetch; one fetch failing never stops the others."""
    from celerp.services import migration_xero_attachments as fetching
    first, second = uuid.uuid4(), uuid.uuid4()
    advanced: list[uuid.UUID] = []
    both = asyncio.Event()

    async def due(session, now):
        return [first, second]

    async def advance(fetch_id, now=None):
        advanced.append(fetch_id)
        if len(advanced) >= 2:
            both.set()
        if fetch_id == first:
            raise RuntimeError("this fetch failed")
    monkeypatch.setattr(fetching, "LOOP_S", 0)
    monkeypatch.setattr(fetching, "due_fetches", due)
    monkeypatch.setattr(fetching, "advance", advance)
    loop = asyncio.create_task(fetching.fetch_loop())
    try:
        await asyncio.wait_for(both.wait(), timeout=10)
    finally:
        loop.cancel()
        with pytest.raises(asyncio.CancelledError):
            await loop
    assert advanced[:2] == [first, second]


# ── End to end ───────────────────────────────────────────────────────────────


@pytest.mark.timeout(240)  # three years of trading through the real runner
@pytest.mark.parametrize("decisions", [{"mode": "full_history"}, {"mode": "cutover", "cutover_date": "2025-06-30"}])
async def test_fetched_xero_snapshot_migrates_and_rebuilds_from_the_ledger(real_engine, monkeypatch, tmp_path,
                                                                          decisions):
    """A fetched snapshot migrates through the real runner with nothing rejected and every
    reconciliation check passing, what each contact owes and is owed included; replaying the
    ledger gives back exactly the records the import stored."""
    from test_migration_e2e import _passing, migrate_set

    run, rejected = await migrate_set(real_engine, [("xero-snapshot.json", build.snapshot_bytes())], decisions,
                                      monkeypatch, tmp_path, fetched=True)
    assert rejected == []
    _passing(run)
    rows = run.reconciliation["rows"]
    assert {"trial_balance_at", "ar_by_customer", "ap_by_supplier"} <= {r["check"] for r in rows}
    owed = {r["key"] for r in rows if r["check"] == "ar_by_customer"}
    assert owed and owed <= {name for name, *_ in build.CUSTOMERS}

    await assert_rebuilds_from_ledger(real_engine, run.company_id)


async def test_xero_snapshot_start_replaces_an_earlier_fetch_and_yields_to_a_racing_start(
        real_engine, real_client, relay, data_dir):
    from celerp.models.migration import MigrationAttachmentFetch
    from celerp.routers.migrations import START_COMPANY
    from celerp.services import cloud_entitlement
    from celerp.services import migration_scan_store as store
    from celerp.services import migration_xero_attachments as fetching

    boss, co, headers = await _company_owner(real_engine)
    owner_key = store.company_owner(boss, co)

    # A sign-in started before the login had a company is replaced by a start from the
    # company: its Xero access is closed and the scan it reserved deleted. The new sign-in
    # link comes with the start even when the relay cannot be asked for it again.
    await relay.request("POST", "/xero-attachments")
    earlier = relay.last
    left = store.reserve((START_COMPANY, boss))
    async with maker(real_engine)() as s:
        open_fetch = MigrationAttachmentFetch(job="snapshot", started_by_user_id=boss, operation_id=uuid.uuid4(),
                                              status="signing_in", cloud_id=earlier, scan_token=left,
                                              scan_owner=store.owner_json((START_COMPANY, boss)))
        s.add(open_fetch)
        await s.commit()
        fetch_id = str(open_fetch.id)

    async def no_status_read(method, path, **kw):
        if method == "GET":
            raise httpx.ConnectError("relay unreachable")
        return await relay.request(method, path, **kw)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(cloud_entitlement, "authenticated_request", no_status_read)
        started = await real_client.post(BASE, headers=headers)
    assert started.status_code in (200, 201), started.text
    assert started.json()["fetch_id"] == fetch_id and started.json()["status"] == "signing_in"
    assert started.json()["authorize_url"].endswith(f"state={relay.last}")
    assert relay.fetches[earlier]["status"] == "closed" and relay.fetches[relay.last]["status"] == "signing_in"
    _parts_gone(left)
    stopped = await real_client.post(f"{BASE}/{fetch_id}/stop", headers=headers, json=await _reviewed(real_client, fetch_id, headers))
    assert stopped.json()["status"] == "stopped", stopped.text

    # Another start takes the fetch while ours asks the relay: ours closes the Xero access
    # it opened, deletes the scan it reserved and shows the winner's fetch.
    reserved: list[str] = []
    winners: list[dict] = []
    real_reserve, real_cloud = store.reserve, fetching._cloud

    def reserve(owner):
        reserved.append(real_reserve(owner))
        return reserved[-1]

    async def cloud(method, path, **kw):
        if method == "POST" and not winners:
            winners.append({})
            won = await real_client.post(BASE, headers=headers)
            assert won.status_code in (200, 201), won.text
            winners[0] = won.json()
        return await real_cloud(method, path, **kw)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(store, "reserve", reserve)
        mp.setattr(fetching, "_cloud", cloud)
        lost = await real_client.post(BASE, headers=headers)
    assert lost.status_code == 200, lost.text
    ours, theirs = reserved
    winner = (await _row(real_engine, fetch_id))
    assert lost.json()["fetch_id"] == winners[0]["fetch_id"] == fetch_id and lost.json()["status"] == "signing_in"
    assert relay.last != winner.cloud_id and relay.fetches[relay.last]["status"] == "closed"
    assert relay.fetches[winner.cloud_id]["status"] == "signing_in"
    _parts_gone(ours)
    assert winner.scan_token == theirs and not any((store._reserved(theirs, owner_key) / store._PARTS).iterdir())


# A finished read is never lost without the owner choosing it: it outlives every expiry on
# its path for as long as a read may run, and starting again returns it until it is moved
# in or discarded.

async def test_xero_snapshot_finished_read_outlives_every_expiry_on_its_path(
        real_engine, real_client, relay, data_dir, monkeypatch):
    from celerp.services import cloud_entitlement
    from celerp.services import migration_scan_store as store
    import time
    from celerp.services import migration_xero_attachments as fetching
    boss, co, headers = await _company_owner(real_engine)
    fetch_id = await _confirmed(real_client, relay, headers)
    done = await _run_out(real_client, fetch_id, headers, datetime.now(timezone.utc))
    assert done["status"] == "done" and done["scan_token"], done

    async def relay_forgot(method, path, **kw):  # the relay's own fetch has long expired
        return httpx.Response(404, json={"detail": "not found"})
    monkeypatch.setattr(cloud_entitlement, "authenticated_request", relay_forgot)
    finished = time.time()
    for aged in sorted({store.SCAN_TTL_SECONDS + 1, store.SEVERAL_TTL_SECONDS + 1, store.LONGEST_TTL_SECONDS - 60}):
        monkeypatch.setattr(store, "_now", lambda aged=aged: finished + aged)
        store.purge_expired()
        await fetching.advance(uuid.UUID(fetch_id), now=datetime.now(timezone.utc) + timedelta(seconds=aged))
        assert await _view(real_client, fetch_id, headers) == done, aged
        read = await real_client.post("/migrations/scan/read", headers=headers, json={"scan_token": done["scan_token"]})
        assert read.status_code == 200, (aged, read.text)
        again = await real_client.post(BASE, headers=headers)
        assert again.status_code == 200 and again.json() == done, (aged, again.text)


async def test_xero_snapshot_start_on_a_finished_read_returns_it_until_moved_in_or_discarded(
        real_engine, real_client, relay, data_dir, monkeypatch):
    from celerp.importers.adapters import registry
    from celerp.models.notification import Notification
    from celerp.services import migration_scan_store as store
    boss, co, headers = await _company_owner(real_engine)
    fetch_id = await _confirmed(real_client, relay, headers)
    done = await _run_out(real_client, fetch_id, headers, datetime.now(timezone.utc))
    assert done["status"] == "done" and done["scan_token"], done
    async with maker(real_engine)() as s:
        notice = await s.scalar(select(Notification).where(Notification.company_id == co))
    assert notice.action_url == f"/setup/new-company/migrate/xero/{fetch_id}"  # the notice opens this read

    # Starting again, from the notice's page or anywhere, returns the finished read: no new
    # sign-in, and the scan it assembled is kept.
    creates = relay.creates()
    again = await real_client.post(BASE, headers=headers)
    assert again.status_code == 200 and again.json() == done, again.text
    assert relay.creates() == creates
    owner_key = store.company_owner(boss, co)
    assert store.load_scan(done["scan_token"], owner=owner_key).adapter_key == "xero"

    # Another file the owner uploads meanwhile keeps the finished read, and a read that
    # finishes keeps the file they uploaded.
    monkeypatch.setattr(registry, "_ADAPTERS", (*registry._ADAPTERS, FakeAdapter()))
    upload = await real_client.post("/migrations/scan", headers=headers, files=multipart(("books.fake", fake_bytes())))
    assert upload.status_code == 200, upload.text
    assert (await real_client.post(BASE, headers=headers)).json() == done

    # Discard is the owner's: the read and its scan go, and the next start signs in again.
    discarded = await real_client.post(f"{BASE}/{fetch_id}/stop", headers=headers,
                                       json={"operation_id": done["operation_id"]})
    assert discarded.status_code == 200 and discarded.json()["status"] == "stopped", discarded.text
    _parts_gone(done["scan_token"])
    fresh = await real_client.post(BASE, headers=headers)
    assert fresh.json()["status"] == "signing_in" and relay.creates() == creates + 1

    # A finished read that was moved in (its scan claimed by the import) is not offered again.
    relay.connect()
    await _advance(fetch_id)
    seen = await _view(real_client, fetch_id, headers)
    await real_client.post(f"{BASE}/{fetch_id}/confirm", headers=headers, json={"operation_id": seen["operation_id"]})
    second = await _run_out(real_client, fetch_id, headers, datetime.now(timezone.utc))
    assert second["status"] == "done" and second["scan_token"], second
    store.claim_for_run(second["scan_token"], run_id=uuid.uuid4(), stored_names=["artifact-1"])
    assert (await _view(real_client, fetch_id, headers))["scan_token"] is None
    assert (await real_client.post(BASE, headers=headers)).json()["status"] == "signing_in"


async def test_xero_snapshot_start_while_a_finished_read_cannot_be_read_for_a_moment_keeps_it(
        real_engine, real_client, relay, data_dir, monkeypatch):
    """A start while the finished read's record cannot be read from disk for a moment is refused
    as not read: no new sign-in replaces the read, and once the disk answers the start returns it."""
    import pathlib

    from celerp.services import migration_scan_store as store
    boss, co, headers = await _company_owner(real_engine)
    fetch_id = await _confirmed(real_client, relay, headers)
    done = await _run_out(real_client, fetch_id, headers, datetime.now(timezone.utc))
    assert done["status"] == "done" and done["scan_token"], done
    record = store._scans_root() / done["scan_token"] / "scan.json"
    real_read_text = pathlib.Path.read_text

    def record_unreadable(path, *args, **kwargs):
        if path == record:
            raise OSError(5, "Input/output error")
        return real_read_text(path, *args, **kwargs)
    creates = relay.creates()
    with monkeypatch.context() as mp:
        mp.setattr(pathlib.Path, "read_text", record_unreadable)
        refused = await real_client.post(BASE, headers=headers)
    assert refused.status_code == 503 and refused.json()["detail"]["message_key"] == store.NOT_READ, refused.text
    assert relay.creates() == creates
    again = await real_client.post(BASE, headers=headers)
    assert again.status_code == 200 and again.json() == done, again.text
    assert store.load_scan(done["scan_token"], owner=store.company_owner(boss, co)).adapter_key == "xero"


async def test_xero_snapshot_background_finish_keeps_a_file_the_owner_uploaded(
        real_engine, real_client, relay, data_dir, monkeypatch):
    from celerp.importers.adapters import registry
    from celerp.services import migration_scan_store as store
    boss, co, headers = await _company_owner(real_engine)
    fetch_id = await _confirmed(real_client, relay, headers)
    monkeypatch.setattr(registry, "_ADAPTERS", (*registry._ADAPTERS, FakeAdapter()))
    upload = await real_client.post("/migrations/scan", headers=headers, files=multipart(("books.fake", fake_bytes())))
    assert upload.status_code == 200, upload.text
    done = await _run_out(real_client, fetch_id, headers, datetime.now(timezone.utc))
    assert done["status"] == "done", done
    read = await real_client.post("/migrations/scan/read", headers=headers, json={"scan_token": upload.json()["scan_token"]})
    assert read.status_code == 200, "a read finishing in the background deleted the file the owner uploaded"
    assert store.load_scan(done["scan_token"], owner=store.company_owner(boss, co)).adapter_key == "xero"


# Every state of a read meets time passing and a start again: each says what it is and what
# comes next, and nothing the owner did not choose is lost.

READ_STATES = ("signing_in", "confirming", "fetching", "waiting", "done", "failed", "stopped")


async def _in_state(client, relay, headers: dict, state: str) -> str:
    """A read of this company's owner brought to *state* through its own actions."""
    if state in ("fetching", "waiting", "done"):
        fetch_id = await _confirmed(client, relay, headers)
        if state == "waiting":
            relay.limit_at[("Invoices", "1")] = httpx.Response(
                429, headers={"retry-after": "3600", "x-rate-limit-problem": "day"}, json={"Title": "Rate limit exceeded"})
            await _advance(fetch_id)
        elif state == "done":
            await _run_out(client, fetch_id, headers, datetime.now(timezone.utc))
    else:
        fetch_id = (await client.post(BASE, headers=headers)).json()["fetch_id"]
        if state == "confirming":
            relay.connect()
            await _advance(fetch_id)
        elif state == "failed":
            relay.decline()
            await _advance(fetch_id)
        elif state == "stopped":
            await client.post(f"{BASE}/{fetch_id}/stop", headers=headers, json=await _reviewed(client, fetch_id, headers))
    assert (await _view(client, fetch_id, headers))["status"] == state
    return fetch_id


@pytest.mark.parametrize("state", READ_STATES)
async def test_xero_snapshot_time_passes_past_every_ttl_from_each_state(
        state, real_engine, real_client, relay, data_dir, monkeypatch):
    """Every window on the read's path runs out: the relay's sign-in (a day), then the store's
    (as long as a read may run) and the relay's fetch. An open read ends saying Xero access ran
    out and to connect again, a finished one says it is no longer kept, and an ended one stays
    as it ended; none leaves anything stored."""
    import time
    from celerp.services import migration_scan_store as store
    _, _, headers = await _company_owner(real_engine)
    fetch_id = await _in_state(real_client, relay, headers, state)
    before = await _view(real_client, fetch_id, headers)
    token = (await _row(real_engine, fetch_id)).scan_token
    started, now = time.time(), datetime.now(timezone.utc)
    if state == "signing_in":
        aged = int(timedelta(days=1).total_seconds()) + 60
        relay.expire()
    else:
        aged = store.RESERVED_TTL_SECONDS + 60
    monkeypatch.setattr(store, "_now", lambda: started + aged)
    store.purge_expired()  # at startup or the next reserve
    if state == "confirming":  # the owner confirms only now: the relay's fetch has run out too
        relay.expire()
        await real_client.post(f"{BASE}/{fetch_id}/confirm", headers=headers, json=await _reviewed(real_client, fetch_id, headers))
    await _advance(fetch_id, now + timedelta(seconds=aged))
    view = await _view(real_client, fetch_id, headers)
    if state in ("signing_in", "confirming", "fetching", "waiting"):
        assert view["status"] == "failed" and view["next_action"] == "connect", view
        assert view["error"] == t("migration.xero_snapshot_not_granted"), view
    elif state == "done":
        assert view["status"] == "done" and view["scan_token"] is None and view["kept_until"] is None, view
    else:
        assert view == before
    assert token is None or not (store._scans_root() / token).exists()


@pytest.mark.parametrize("state", READ_STATES)
async def test_xero_snapshot_start_again_from_each_state(state, real_engine, real_client, relay, data_dir):
    """Starting again returns an open or finished read as it is, with no new sign-in and its
    scan kept; only a read that stopped or failed is replaced by a new sign-in."""
    from celerp.services import migration_scan_store as store
    _, _, headers = await _company_owner(real_engine)
    fetch_id = await _in_state(real_client, relay, headers, state)
    before, creates = await _view(real_client, fetch_id, headers), relay.creates()
    token = (await _row(real_engine, fetch_id)).scan_token
    again = await real_client.post(BASE, headers=headers)
    assert again.status_code in (200, 201), again.text
    now = again.json()
    assert now["fetch_id"] == fetch_id
    if state in ("failed", "stopped"):
        assert now["status"] == "signing_in" and now["operation_id"] != before["operation_id"], now
        assert relay.creates() == creates + 1
        assert (await _row(real_engine, fetch_id)).scan_token != token
    else:
        assert {k: now[k] for k in before} == before and relay.creates() == creates, now
        assert (store._scans_root() / token).exists()


# Evidence, never assumed: what Xero did not give is refused or named, never read as nothing.

def test_xero_collection_tells_missing_from_empty():
    from celerp.importers.adapters.exports.xero import collection
    assert collection("Payments", {"Payments": [{"a": 1}]}) == [{"a": 1}]
    assert collection("Payments", {"Payments": None}) == []
    assert collection("Payments", {"Status": "OK"}) is None
    assert collection("Payments", {"Payments": 5}) is None
    assert collection("Organisation", {"Organisations": []}) == []
    assert collection("Reports/TrialBalance", {"Reports": [{}]}) == [{}]
    assert collection("Reports/TrialBalance", {}) is None


@pytest.mark.parametrize("resource, key", [("Payments", "Payments"), ("Reports/TrialBalance", "Reports")])
def test_xero_snapshot_page_missing_its_list_refused(tmp_path, books, resource, key):
    """A stored page without its list is refused naming the part, never read as no records."""
    payload = build.snapshot(books)
    payload["pages"][resource][0]["body"].pop(key)
    assert _refused(tmp_path, payload) == t("migration.err_xero_snapshot_field", resource=resource, index=1, field=key)


def test_xero_snapshot_page_with_a_null_list_reads_as_empty(tmp_path, books):
    """Xero sends an empty list as null: the reader takes it as the fetch does, no records."""
    from celerp.importers.adapters.exports.xero import read_xero
    payload = build.snapshot(books)
    payload["pages"]["Prepayments"][0]["body"]["Prepayments"] = None
    assert read_xero(_artifacts(tmp_path, payload)).object_counts["Prepayment"] == 0


@pytest.mark.parametrize("unreadable", [[], ["Payments"]])
def test_xero_snapshot_lacking_a_resource_refused(tmp_path, books, unreadable):
    """Every part of a snapshot was read, or Xero refused one it may refuse: a part with no read,
    or listed unreadable when Xero must share it, refuses the snapshot naming the part."""
    payload = build.snapshot(books)
    payload["pages"]["Payments"], payload["progress"]["Payments"] = [], 0
    payload["unreadable"] = unreadable
    assert _refused(tmp_path, payload) == t("migration.err_xero_snapshot_pages", resource="Payments")


def _without_balances(payload: dict, dropped) -> dict:
    tb = "Reports/TrialBalance"
    payload["pages"][tb] = [p for p in payload["pages"][tb] if not dropped(date.fromisoformat(p["params"]["date"]))]
    payload["progress"][tb] = len(payload["pages"][tb])
    return payload


def test_xero_snapshot_without_a_trial_balance_at_the_latest_record_refused(tmp_path, books):
    """The records up to the latest one are checked against a trial balance at or after it: a
    snapshot whose trial balances stop before it is refused naming the day."""
    payload = build.snapshot(books)
    last = max(j.on for j in books.journals)
    _without_balances(payload, lambda on: on >= last)
    refusal = _refused(tmp_path, payload)
    assert refusal.startswith(t("migration.err_xero_snapshot_balances", date="X").split("X")[0]), refusal
    assert last.isoformat() in refusal


def test_xero_snapshot_without_a_year_end_trial_balance_refused(tmp_path, books):
    end = date(build.YEARS[0], 12, 31)
    payload = _without_balances(build.snapshot(books), lambda on: on == end)
    assert _refused(tmp_path, payload) == t("migration.err_xero_snapshot_balances", date=end.isoformat())


def test_xero_snapshot_with_no_trial_balance_refused(tmp_path, books):
    payload = _without_balances(build.snapshot(books), lambda on: True)
    assert _refused(tmp_path, payload) == t("migration.err_xero_snapshot_pages", resource="Reports/TrialBalance")


def test_xero_trial_balance_read_at_the_read_date_without_dated_records():
    """A read whose records carry no date still asks for the trial balance at the read's date:
    the balances are evidence of their own, never left unread."""
    from types import SimpleNamespace
    from celerp.services.migration_xero_attachments import _Fetch
    fetch = SimpleNamespace(progress={"year_end": [12, 31]}, now=datetime(2025, 12, 15, 12, tzinfo=timezone.utc))
    assert [on.isoformat() for on in _Fetch._balance_dates(fetch)] == ["2025-12-15"]


def test_xero_refused_resource_named_in_coverage_without_a_count(tmp_path, books):
    """Overpayments Xero would not share are named in the coverage as not counted, never as 0,
    and the books still tie to Xero's trial balance through the adjustment."""
    from celerp.importers.adapters.exports.adapter import XeroAdapter
    from celerp.importers.schema import CoverageClass
    payload = build.snapshot(books)
    payload["pages"]["Overpayments"], payload["progress"]["Overpayments"] = [], 0
    payload["unreadable"] = ["Overpayments"]
    scan = XeroAdapter().inspect(_artifacts(tmp_path, payload))
    row = next(r for r in scan.coverage if r.source_type == "Overpayment")
    assert (row.count, row.coverage_class) == (None, CoverageClass.MAPPED_WITH_LOSS)
    assert row.note == t("migration.coverage_xero_refused_note")
    assert "Overpayment" not in scan.object_counts and scan.object_counts["Prepayment"] == 0


# ── Each contact owes what Xero says they owe ────────────────────────────────


def _owed_in_fixture(books: build.Books) -> dict[str, dict[str, Decimal]]:
    """What each customer and supplier owes in the simulated books: their lines on the
    receivable and payable accounts."""
    out = {"receivable": defaultdict(Decimal), "payable": defaultdict(Decimal)}
    for j in books.journals:
        for p in j.postings:
            if j.contact and p.account in ("610", "800"):
                out["receivable" if p.account == "610" else "payable"][j.contact] += p.amount
    return {side: {c: v for c, v in owed.items() if v} for side, owed in out.items()}


def _owed_in_book(book) -> dict[str, dict[str, Decimal]]:
    return {side: {c: v for c, v in book.aged[side][1].items() if v} for side in ("receivable", "payable")}


def _refunded_overpayment(books: build.Books):
    """The books with one overpayment refunded by a payment naming it; returns the snapshot and
    the overpayment's journal."""
    over = next(j for j in books.journals if j.source == "Receivable Overpayment")
    bank = next(p for p in over.postings if p.account in build.BANKS)
    party = next(p for p in over.postings if p.account not in build.BANKS)
    on = over.on + timedelta(days=5)
    books.post(on, "Receivable Overpayment Refund",
               [build.Posting(party.account, -party.amount, "Refund", None if party.foreign is None else -party.foreign),
                build.Posting(bank.account, -bank.amount, "Refund", None if bank.foreign is None else -bank.foreign)],
               reference="refund", contact=over.contact, currency=over.currency)
    payload = build.snapshot(books)
    op_id = build.xero_id("overpayment", over.number)
    for page in payload["pages"]["Overpayments"]:
        for row in page["body"]["Overpayments"]:
            if row["OverpaymentID"] == op_id:
                row["RemainingCredit"] = 0.0
    payload["pages"]["Payments"][-1]["body"]["Payments"].append({
        "PaymentID": "refund-1", "Date": build.xero_date(on), "Status": "AUTHORISED",
        "PaymentType": "AROVERPAYMENTPAYMENT", "Reference": "refund",
        "Amount": float(abs(bank.foreign if bank.foreign is not None else bank.amount)),
        "CurrencyRate": float(build.RATES[(on.year, on.month)]) if over.currency != build.BASE else 1.0,
        "Overpayment": {"OverpaymentID": op_id},
        "Account": {"AccountID": build.xero_id("account", bank.account), "Code": bank.account}})
    return payload, over


def test_xero_refunded_overpayment_leaves_the_customer_owing_what_xero_says(tmp_path, books):
    """A customer overpays and Xero refunds the overpayment (a payment naming the overpayment):
    the customer owes in Celerp exactly what they owe in Xero, and no contact-less adjustment
    absorbs the refund."""
    from celerp.importers.adapters.exports.xero import read_xero
    payload, over = _refunded_overpayment(books)
    book = read_xero(_artifacts(tmp_path, payload))
    assert book.aged["receivable"][1].get(over.contact, Decimal(0)) == _owed_in_fixture(books)["receivable"].get(
        over.contact, Decimal(0))
    assert not [ln for j in book.journals if j.source == ADJUSTMENT for ln in j.lines if ln.account == "610"]


def test_xero_refund_listed_before_any_invoice_payment_is_read_the_same(tmp_path, books):
    """Xero lists payments in no set order: a refund of an overpayment listed first, before
    any payment of an invoice, is read exactly as the same refund listed last."""
    import copy
    from dataclasses import replace

    from celerp.importers.adapters.exports.xero import read_xero
    payload, _ = _refunded_overpayment(books)
    first = copy.deepcopy(payload)
    pages = first["pages"]["Payments"]
    pages[0]["body"]["Payments"].insert(0, pages[-1]["body"]["Payments"].pop())
    (tmp_path / "last").mkdir()
    (tmp_path / "first").mkdir()
    books_read = [read_xero(_artifacts(tmp_path / n, p)) for n, p in (("last", payload), ("first", first))]
    refunds = [replace(next(j for j in b.journals if j.key == "J:Payments:refund-1"), number="")
               for b in books_read]  # numbered in the order read
    assert refunds[0] == refunds[1] and refunds[0].settles == refunds[1].settles == {}
    assert books_read[0].aged == books_read[1].aged


def test_xero_refund_of_a_refused_overpayment_is_left_to_the_trial_balance(tmp_path, books):
    """Xero would not share Overpayments, so the read goes on without them: a refund of one is
    left to the trial balance like the overpayment itself, never a refusal of the whole read."""
    from celerp.importers.adapters.exports.xero import read_xero
    payload, _ = _refunded_overpayment(books)
    payload["pages"]["Overpayments"], payload["progress"]["Overpayments"] = [], 0
    payload["unreadable"] = ["Overpayments"]
    book = read_xero(_artifacts(tmp_path, payload))
    assert "J:Payments:refund-1" not in {j.key for j in book.journals}
    assert {j.source for j in book.journals} >= {"Receivable Overpayment", ADJUSTMENT}


def test_xero_refund_of_an_overpayment_the_read_part_lacks_refused_naming_the_payment(tmp_path, books):
    """Overpayments were read and the refunded one is not among them: the snapshot contradicts
    itself, so the read is refused naming the payment and the overpayment."""
    payload, _ = _refunded_overpayment(books)
    payload["pages"]["Payments"][-1]["body"]["Payments"][-1]["Overpayment"]["OverpaymentID"] = "not-listed"
    refusal = _refused(tmp_path, payload)
    assert refusal.startswith(t("migration.err_xero_snapshot_field", resource="Payments", index=0,
                                field="Overpayment").split(" record ")[0]), refusal
    assert refusal.endswith("has a missing or unexpected Overpayment. Connect to Xero again to start over. If the "
                            "same record is named again, ask on GitHub Issues (https://github.com/celerp/celerp/issues)."), refusal


def test_xero_every_payment_kind_leaves_each_contact_owing_what_xero_says(tmp_path):
    """Books holding every payment and bank transaction kind Xero lists (overpayments and
    prepayments each way, their refunds, and prepayments applied to documents) import with
    every customer and supplier owing exactly their balance in the books."""
    from celerp.importers.adapters.exports.adapter import XeroAdapter
    from celerp.importers.adapters.exports.xero import read_xero
    books = build.every_kind(build.simulate(transfers=False))
    payload = build.snapshot(books)
    held = build.records(books)
    assert {p["PaymentType"] for p in held["Payments"]} >= {
        "ACCRECPAYMENT", "ACCPAYPAYMENT", *build.REFUND_TYPES.values()}
    assert {b["Type"] for b in held["BankTransactions"]} >= set(build.BANK_TYPES.values())
    assert any(c["Allocations"] for c in held["Prepayments"])
    book = read_xero(_artifacts(tmp_path, payload))
    assert _owed_in_book(book) == _owed_in_fixture(books)
    assert _adjustments(book) == {}
    assert XeroAdapter().inspect(_artifacts(tmp_path, payload)).object_counts["Prepayment"] == 2


def test_xero_record_celerp_does_not_read_is_refused_naming_the_contact(tmp_path):
    """A record that moves a contact's balance in Xero but that Celerp does not read (here a
    refund missing from the payments) is refused naming the contact and both figures, never
    carried by a contact-less adjustment; a refund naming a credit the read does not hold is
    refused naming the payment."""
    books = build.every_kind(build.simulate(transfers=False))
    payload = build.snapshot(books)
    refund = next(p for page in payload["pages"]["Payments"] for p in page["body"]["Payments"]
                  if p["PaymentType"] == "ARPREPAYMENTPAYMENT")
    contact = next(j.contact for j in books.journals if j.source == "Receivable Prepayment")
    owed = _owed_in_fixture(books)["receivable"].get(contact, Decimal(0))
    assert _refused(tmp_path, _without_record(payload, "Payments", lambda p: p == refund)) == t("migration.err_xero_snapshot_contact_balance", contact=contact,
                                             currency=build.BASE, xero=owed, read=owed - Decimal("25.00"))
    payload = build.snapshot(books)
    for page in payload["pages"]["Prepayments"]:
        page["body"]["Prepayments"] = []
    message = _refused(tmp_path, payload)
    assert "Payments" in message and "Prepayment" in message


# ── Allocations: a credit applies to the documents Xero applied it to ────────


def _notes(payload: dict) -> list[dict]:
    return payload["pages"]["CreditNotes"][0]["body"]["CreditNotes"]


def _ledger_of(tmp_path, payload):
    from celerp.importers.adapters.base import MigrationDecisions
    from celerp.importers.adapters.exports.ledger import build_ledger
    from celerp.importers.adapters.exports.xero import read_xero
    from celerp.importers.schema import CIFMode
    book = read_xero(_artifacts(tmp_path, payload))
    build_ledger(book, MigrationDecisions(mode=CIFMode.FULL_HISTORY))
    return book


def _allocation(invoice: dict, amount) -> dict:
    return {"Amount": float(amount), "Date": invoice["Date"],
            "Invoice": {"InvoiceID": invoice["InvoiceID"], "InvoiceNumber": invoice["InvoiceNumber"]}}


def test_xero_credit_note_applies_what_xero_allocated_by_document_identity(tmp_path, books):
    """A credit note applies exactly what Xero's allocations name, by each invoice's own Xero id:
    part of it to one invoice and the rest to another of the same contact, whatever its
    reference says. A note Xero allocated nowhere applies nothing, even when its reference is an
    invoice number of its contact."""
    payload = build.snapshot(books)
    notes = _notes(payload)
    invoices = [i for page in payload["pages"]["Invoices"] for i in page["body"]["Invoices"]]
    note = next(n for n in notes if n["Type"] == "ACCRECCREDIT" and n["Allocations"])
    [first] = [i for i in invoices if i["InvoiceID"] == note["Allocations"][0]["Invoice"]["InvoiceID"]]
    second = next(i for i in invoices if i["Contact"]["ContactID"] == note["Contact"]["ContactID"]
                  and i["Type"] == "ACCREC" and i is not first and i["Status"] in ("AUTHORISED", "PAID")
                  and i["CurrencyCode"] == note["CurrencyCode"])
    total = Decimal(str(note["Total"]))
    note["Reference"] = "Goodwill"
    note["Allocations"] = [_allocation(first, total - 1), _allocation(second, 1)]
    unallocated = next(n for n in notes if n["Type"] == "ACCPAYCREDIT" and n["Allocations"])
    [bill] = [i for i in invoices if i["InvoiceID"] == unallocated["Allocations"][0]["Invoice"]["InvoiceID"]]
    bill.update(AmountDue=bill["AmountDue"] + unallocated["Total"], Status="AUTHORISED")
    unallocated.update(Allocations=[], RemainingCredit=unallocated["Total"], Status="AUTHORISED")
    book = _ledger_of(tmp_path, payload)
    by_number = {d.number: d for d in book.documents.values()}
    applied = by_number[note["CreditNoteNumber"]].applications
    assert applied == {by_number[first["InvoiceNumber"]].key: total - 1, by_number[second["InvoiceNumber"]].key: Decimal(1)}
    kept = by_number[unallocated["CreditNoteNumber"]]
    assert kept.reference and kept.applications == {} and kept.amount_due == kept.total


def test_xero_credit_note_allocation_to_a_document_not_read_or_past_its_used_credit_refused(tmp_path, books):
    """An allocation naming an invoice the snapshot does not hold, one to another contact's
    invoice, and allocations that do not account for the credit Xero says was used are
    refused by the note, never dropped or guessed from the reference."""
    from celerp.importers.adapters.exports import xero

    def damaged(change) -> str:
        payload = build.snapshot(books)
        notes = _notes(payload)
        index, note = next((i, n) for i, n in enumerate(notes, 1) if n["Allocations"])
        change(payload, note)
        return _refused(tmp_path, payload), index

    def unknown(payload, note):
        note["Allocations"][0]["Invoice"]["InvoiceID"] = "not-in-the-snapshot"

    def other_contact(payload, note):
        invoices = payload["pages"]["Invoices"][0]["body"]["Invoices"]
        other = next(i for i in invoices if i["Contact"]["ContactID"] != note["Contact"]["ContactID"]
                     and i["Status"] in ("AUTHORISED", "PAID"))
        note["Allocations"][0]["Invoice"]["InvoiceID"] = other["InvoiceID"]

    def short(payload, note):
        note["Allocations"][0]["Amount"] -= 1

    def missing(payload, note):
        note.pop("Allocations")

    def no_remaining(payload, note):
        note.pop("RemainingCredit")

    for change in (unknown, other_contact, short, missing):
        message, index = damaged(change)
        assert message == t(xero.FIELD, resource="CreditNotes", index=index, field="Allocations"), change.__name__
    message, index = damaged(no_remaining)
    assert message == t(xero.FIELD, resource="CreditNotes", index=index, field="RemainingCredit")


def _restate_trial_balances(payload: dict, since: date, moved: dict[str, Decimal]) -> None:
    """Moves each trial balance Xero gave on or after *since* by *moved* (account code to debit
    positive amount), as Xero's own report shows records a test adds or changes."""
    for page in payload["pages"]["Reports/TrialBalance"]:
        if date.fromisoformat(page["params"]["date"]) < since:
            continue
        rows = page["body"]["Reports"][0]["Rows"][1]["Rows"]
        for code, amount in moved.items():
            row = next((r for r in rows if r["Cells"][0]["Value"].endswith(f"({code})")), None)
            if row is None:
                name = next(n for c, n, _, _ in build.CHART if c == code)
                row = {"RowType": "Row", "Cells": [{"Value": f"{name} ({code})", "Attributes": [
                    {"Value": build.xero_id("account", code), "Id": "account"}]}] + [{"Value": ""} for _ in range(4)]}
                rows.append(row)
            cells = row["Cells"]
            balance = sum((Decimal(cells[i]["Value"] or "0") * sign for i, sign in ((3, 1), (4, -1))), Decimal(0))
            balance += amount
            for i in (1, 3):
                cells[i]["Value"] = f"{max(balance, Decimal(0)):.2f}" if balance > 0 else ""
            for i in (2, 4):
                cells[i]["Value"] = f"{-balance:.2f}" if balance < 0 else ""
        build.retotal(page["body"]["Reports"][0])


def test_xero_credit_note_refunded_in_two_parts_counts_both_and_needs_its_allocations(tmp_path, books):
    """A credit note Xero refunded in two payments and allocated nowhere: both refunds count, to
    the cent, toward the credit Xero says was used. The same note with no Allocations field at
    all is refused, never read as allocated nowhere."""
    from celerp.importers.adapters.exports import xero
    from celerp.importers.adapters.exports.xero import read_xero

    def refunded(drop_allocations: bool) -> tuple[dict, dict, int]:
        payload = build.snapshot(books)
        index, note = next((i, n) for i, n in enumerate(_notes(payload), 1)
                           if n["Allocations"] and n["Type"] == "ACCPAYCREDIT" and n["CurrencyCode"] == build.BASE)
        payments = payload["pages"]["Payments"][-1]["body"]["Payments"]
        bill_payment = next(p for p in payments if p["PaymentType"] == "ACCPAYPAYMENT" and p["Account"]["Code"] == "090")
        total = Decimal(str(note["Total"]))
        for n, amount in enumerate((Decimal("0.10"), total - Decimal("0.10"))):
            payments.append({**bill_payment, "PaymentID": f"refund-{n}", "Date": note["Date"], "Amount": float(amount),
                             "CurrencyRate": note.get("CurrencyRate", 1), "Invoice": None,
                             "CreditNote": {"CreditNoteID": note["CreditNoteID"],
                                            "CreditNoteNumber": note["CreditNoteNumber"]}})
        paid = note["Allocations"][0]["Invoice"]["InvoiceID"]
        for page in payload["pages"]["Invoices"]:
            for invoice in page["body"]["Invoices"]:
                if invoice["InvoiceID"] == paid:
                    invoice.update(AmountDue=invoice["AmountDue"] + note["Total"], Status="AUTHORISED")
        # Xero's trial balance shows the bill open again and the refunds received in the bank.
        refunded_on = datetime.fromtimestamp(int(note["Date"][6:16]), timezone.utc).date()
        _restate_trial_balances(payload, refunded_on, {"800": -total, "090": total})
        if drop_allocations:
            note.pop("Allocations")
        else:
            note["Allocations"] = []
        return payload, note, index

    payload, note, _ = refunded(drop_allocations=False)
    book = read_xero(_artifacts(tmp_path, payload))
    doc = next(d for d in book.documents.values() if d.number == note["CreditNoteNumber"])
    assert doc.applied == {}
    assert sum(1 for j in book.journals if j.invoice == doc.number and "Credit Note Payment" in j.source) == 2
    payload, note, index = refunded(drop_allocations=True)
    assert _refused(tmp_path, payload) == t(xero.FIELD, resource="CreditNotes", index=index, field="Allocations")


def test_xero_overpayment_allocations_settle_their_documents_and_coverage_lists_them_as_imported(tmp_path, books):
    """An overpayment Xero applied to an invoice settles that invoice in the import, each
    allocation for its amount. Coverage lists the allocations as imported, with nothing for the
    user to do."""
    from celerp.importers.adapters.exports.adapter import XeroAdapter
    from celerp.importers.adapters.exports.xero import read_xero
    payload = build.snapshot(books)
    over = payload["pages"]["Overpayments"][0]["body"]["Overpayments"][0]
    invoices = payload["pages"]["Invoices"][0]["body"]["Invoices"]
    target = next(i for i in invoices if i["Contact"]["ContactID"] == over["Contact"]["ContactID"])
    over["Allocations"] = [_allocation(target, 1), _allocation(target, 2)]
    book = read_xero(_artifacts(tmp_path, payload))
    settled = [amount for j in book.journals if j.key.startswith("J:Allocations:Overpayments:")
               for key, amount in j.settles.items() if book.documents[key].number == target["InvoiceNumber"]]
    assert settled == [Decimal(1), Decimal(2)]
    coverage = XeroAdapter().inspect(_artifacts(tmp_path, payload)).coverage
    assert [(r.source_type, r.count, r.coverage_class.value, r.note) for r in coverage
            if "allocation" in r.source_type.lower()] == [("Receivable Allocation", 2, "mapped", None)]


async def test_xero_read_that_breaks_unexpectedly_ends_with_its_reason(real_engine, real_client, relay, data_dir,
                                                                       monkeypatch):
    """A round that fails in a way Celerp did not foresee is never retried silently every
    minute: the read ends saying so and how to start again, and Xero is not asked again."""
    from celerp.services import migration_xero_attachments as fetching
    _, _, headers = await _company_owner(real_engine)
    fetch_id = await _confirmed(real_client, relay, headers)

    async def broken(self) -> None:
        raise KeyError("Invoices")
    monkeypatch.setattr(fetching._Fetch, "read_snapshot", broken)
    now = datetime.now(timezone.utc)
    await _advance(fetch_id, now)
    view = await _view(real_client, fetch_id, headers)
    assert (view["status"], view["error"], view["next_action"]) == \
        ("failed", t("migration.xero_read_failed"), "connect"), view
    asked = len(relay.calls)
    await _advance(fetch_id, now + timedelta(days=1))
    assert len(relay.calls) == asked


def _split_note(payload: dict, kind: str, target: str) -> dict[str, Decimal]:
    """Splits the last note of *kind* Xero allocated: part to the document it settled, which stays
    open by the rest, a little to an open document of the same contact, and some left as credit.
    Returns what each document number and the note still owe."""
    invoices = [i for page in payload["pages"]["Invoices"] for i in page["body"]["Invoices"]]
    note = [n for n in _notes(payload) if n["Type"] == kind and n["Allocations"]][-1]
    [first] = [i for i in invoices if i["InvoiceID"] == note["Allocations"][0]["Invoice"]["InvoiceID"]]
    second = next(i for i in invoices if i["Type"] == target and i["Status"] == "AUTHORISED" and i["AmountDue"] > 5
                  and i["Contact"]["ContactID"] == note["Contact"]["ContactID"]
                  and i["CurrencyCode"] == note["CurrencyCode"])
    total = Decimal(str(note["Total"]))
    note["Allocations"] = [_allocation(first, total - 8), {**_allocation(second, 5), "Date": second["Date"]}]
    note.update(RemainingCredit=3.0, Status="AUTHORISED")
    first.update(AmountDue=float(Decimal(str(first["AmountDue"])) + 8), Status="AUTHORISED")
    second.update(AmountDue=float(Decimal(str(second["AmountDue"])) - 5))
    return {first["InvoiceNumber"]: Decimal(str(first["AmountDue"])),
            second["InvoiceNumber"]: Decimal(str(second["AmountDue"])), note["CreditNoteNumber"]: Decimal(3)}


async def test_xero_credit_notes_applied_in_part_and_across_documents_import_as_applied(
        real_engine, monkeypatch, tmp_path, books):
    """A supplier credit note Xero applied in part to one bill and in part to another, with credit
    left over, imports as a supplier credit note applied to both bills: each bill still owes what
    Xero says it owes and the note keeps its remaining credit, never re-booked as a bare journal
    that leaves the bills open. A customer credit note split the same way imports the same way."""
    from celerp.models.projections import Projection
    from test_migration_e2e import _passing, migrate_set
    payload = build.snapshot(books)
    owed = {**_split_note(payload, "ACCPAYCREDIT", "ACCPAY"), **_split_note(payload, "ACCRECCREDIT", "ACCREC")}
    run, rejected = await migrate_set(real_engine, [("xero-snapshot.json", json.dumps(payload).encode())],
                                      {"mode": "full_history"}, monkeypatch, tmp_path, fetched=True)
    assert rejected == []
    _passing(run)
    async with maker(real_engine)() as s:
        docs = [p.state for p in (await s.execute(select(Projection).where(
            Projection.company_id == run.company_id, Projection.entity_type == "doc"))).scalars()]
    held = {d.get("doc_number"): (d.get("doc_type"), Decimal(str(d.get("amount_outstanding") or 0)))
            for d in docs if d.get("doc_number") in owed}
    assert {k: v for k, (_, v) in held.items()} == owed
    assert sorted(t for t, _ in held.values()) == ["bill", "bill", "credit_note", "debit_note", "invoice", "invoice"]



# ── Missing trial balance evidence in the verification ─────────────────────


def _transfers_only(books) -> dict:
    from celerp.importers.adapters.exports.xero import TRANSFERS
    return _only(build.snapshot(books), lambda resource, row: resource == "BankTransactions"
                 and row.get("Type") in TRANSFERS)


async def _migrated_xero(real_engine, monkeypatch, tmp_path, payload: dict):
    from test_migration_e2e import migrate_set
    run, rejected = await migrate_set(real_engine, [("xero-snapshot.json", json.dumps(payload).encode())],
                                      {"mode": "full_history"}, monkeypatch, tmp_path, fetched=True)
    assert rejected == []
    return run


def _history_days(run, named: str) -> dict[str, str]:
    """The verification's history check for each trial balance day it names as *named* -> its result."""
    return {r["key"].removeprefix(named).strip(): r["result"] for r in run.reconciliation["rows"]
            if r["check"] == "history_complete" and r["key"].startswith(named)}


def _unevidenced_days(run) -> dict[str, str]:
    """The verification's history check for each trial balance day with no evidence -> its result."""
    from celerp.importers.adapters.exports.book import UNEVIDENCED_DAY
    return _history_days(run, UNEVIDENCED_DAY)


async def _accept_incomplete(real_engine, run):
    """Finish *run* as the person who reviewed its differences and accepted the history as incomplete."""
    from celerp.models.company import User
    from celerp.services import migrations
    from celerp.services.posting_readiness import readiness
    from migration_support import load_run, posting_choices_from
    from scripts.smoke_records import STOCK_ROLES
    async with maker(real_engine)() as s:
        roles = await readiness(s, run.company_id) or []
        # The fixture's chart holds no inventory account: the stock roles take the one proposed.
        stock = [r for r in roles if r["role"] in STOCK_ROLES and r["required"] and not r["current"]]
        choices = posting_choices_from([r for r in roles if r not in stock])
        if stock:
            proposal = stock[0]["proposal"]
            choices["add_accounts"] += [{**proposal, "role": stock[0]["role"]}]
            choices["roles"].update({r["role"]: proposal["code"] for r in stock[1:]})
        held = await s.get(type(run), run.id)
        await migrations.finalize(s, held, choices, reviewed_by=await s.get(User, held.created_by_user_id))
    return await load_run(real_engine, run.id)


@pytest.mark.timeout(240)
async def test_transfers_whose_trial_balance_is_missing_fail_the_verification_until_accepted(
        real_engine, monkeypatch, tmp_path, books):
    """Bank transfers the trial balance adjustment alone carries, under reports that list no
    account: the verification fails for each day with no evidence, never passing with nothing
    expected and nothing measured, and the failure is one the person may accept on review."""
    from celerp.services import migrations
    payload = _transfers_only(books)
    _header_only(payload)
    first = min(datetime.fromtimestamp(int(r["Date"][6:16]), timezone.utc).date()
                for r in payload["pages"]["BankTransactions"][0]["body"]["BankTransactions"])
    run = await _migrated_xero(real_engine, monkeypatch, tmp_path, payload)
    days = sorted(r["params"]["date"] for r in payload["pages"]["Reports/TrialBalance"])
    assert _unevidenced_days(run) == {on: "fail" for on in days if date.fromisoformat(on) >= first}
    assert run.reconciliation["blockers"] == len(_unevidenced_days(run)) > 0
    assert run.status == "ready_to_finalize" and migrations.reviewable_differences(run.reconciliation)
    assert not any(r["check"] == "trial_balance" for r in run.reconciliation["rows"])


@pytest.mark.timeout(240)
async def test_a_currency_gain_no_record_explains_fails_verification_and_cannot_finish(real_engine, monkeypatch,
                                                                                       tmp_path):
    """Books whose trial balance carries a currency gain Xero booked against a bank account, on a
    day a customer account holds a foreign balance: the import is not refused, and it fails one
    history check, for the day the gain arose. Nothing is adjusted to hide the gain: the bank and
    gains accounts alone differ from Xero's, on that day and on every later one, while the
    revaluation of the customers' balances at the next year end is adjusted, so the receivable
    account equals Xero's throughout. Those are money that differs from Xero's, so the run fails
    verification and cannot be finished on review."""
    from celerp.importers.adapters.exports.book import UNEXPLAINED_DAY
    from celerp.services import migrations
    books = build.simulate(transfers=False)
    on = build.YEAR_ENDS[-2]
    _gain_against_bank(books, on)
    _revalued(books, build.YEAR_ENDS[-1])
    payload = build.snapshot(books)
    carried = [r["params"]["date"] for r in payload["pages"]["Reports/TrialBalance"]
               if r["params"]["date"] >= on.isoformat()]
    run = await _migrated_xero(real_engine, monkeypatch, tmp_path, payload)
    assert _history_days(run, UNEXPLAINED_DAY) == {on.isoformat(): "fail"} and len(carried) > 1
    failed = {(r["check"], r["key"]) for r in run.reconciliation["rows"]
              if r["result"] != "pass" and r["check"] != "history_complete"}
    assert failed == ({("trial_balance", "090"), ("trial_balance", "499"), ("bank_cash", "090"), ("bank_native", "090")}
                      | {("trial_balance_at", f"{code}@{day}") for code in ("090", "499") for day in carried})
    assert run.status == "failed" and not migrations.reviewable_differences(run.reconciliation)
    assert run.error_summary["message_key"] == "migration.err_differences_not_exact"
    assert run.error_summary["params"] == {"n": sum(1 for r in run.reconciliation["rows"]
                                                    if r["result"] == "fail" and r["check"] != "history_complete")}
    with pytest.raises(migrations.MigrationError):
        await _accept_incomplete(real_engine, run)
    from migration_support import load_run
    assert (await load_run(real_engine, run.id)).status == "failed"


@pytest.mark.timeout(240)
async def test_a_missing_year_end_report_leaves_every_later_year_unverified(real_engine, monkeypatch, tmp_path,
                                                                          books):
    """A year end whose report lists no account carries no profit into later years: no later
    day is adjusted on the strength of it, each fails the verification as history not read, and
    the person may accept the history as incomplete."""
    from celerp.services import migrations
    payload = build.snapshot(books)
    reports = payload["pages"]["Reports/TrialBalance"]
    first_end = build.YEAR_ENDS[0].isoformat()
    for page in reports:
        if page["params"]["date"] == first_end:
            page["body"]["Reports"][0]["Rows"] = page["body"]["Reports"][0]["Rows"][:1]
    from celerp.importers.adapters.exports.xero import read_xero
    book = read_xero(_artifacts(tmp_path, payload))
    assert book.unevidenced == [on for on in sorted(book.trial_balances) if on >= build.YEAR_ENDS[0]]
    assert _adjustments(book) == {}
    run = await _migrated_xero(real_engine, monkeypatch, tmp_path, payload)
    assert _unevidenced_days(run) == {on.isoformat(): "fail" for on in book.unevidenced}
    assert not any(r["check"] == "trial_balance_at" and r["key"].rsplit("@", 1)[1] >= first_end
                   for r in run.reconciliation["rows"])
    assert migrations.reviewable_differences(run.reconciliation)
    finished = await _accept_incomplete(real_engine, run)
    assert finished.status == "completed" and finished.reconciliation["reviewed_differences"]


@pytest.mark.timeout(240)
async def test_an_empty_organisation_verifies_with_nothing_to_accept(real_engine, monkeypatch, tmp_path, books):
    """An organisation with no records: its empty trial balances are its genuine zero and it verifies."""
    from test_migration_e2e import _passing
    payload = _only(build.snapshot(books))
    _header_only(payload)
    run = await _migrated_xero(real_engine, monkeypatch, tmp_path, payload)
    _passing(run)
    assert _unevidenced_days(run) == {}


# ── One Xero invoice is one Celerp document, whichever door brought it in ─────


@pytest.mark.asyncio
async def test_xero_records_imported_from_a_snapshot_are_the_connectors_own(
        real_engine, connector_modules_running, monkeypatch, tmp_path, books):
    """A company imported from a Xero snapshot that then connects Xero keeps each invoice and each
    contact once. The connector's sync finds the imported invoice by its Xero id and leaves it as
    it is, so what the customer owes is counted once and the invoice is not offered to push back
    to Xero. It finds the imported contact by its Xero id and updates it, keeping what the import
    knew of it, and adds no second contact of the same name."""
    import celerp.db
    from celerp.connectors.upsert import (
        list_unsynced_invoices, upsert_contact_from_xero, upsert_invoice_from_xero,
    )
    from celerp.models.projections import Projection
    from test_migration_e2e import _passing
    payload = build.snapshot(books)
    invoice = _open_sales_invoice(payload)
    wanted = invoice["Contact"]["ContactID"]
    contact = next(r for p in payload["pages"]["Contacts"] for r in p["body"]["Contacts"]
                   if r["ContactID"] == wanted)
    run = await _migrated_xero(real_engine, monkeypatch, tmp_path, payload)
    _passing(run)
    monkeypatch.setattr(celerp.db, "SessionLocal", maker(real_engine))

    async def held(entity_type: str) -> list[dict]:
        async with maker(real_engine)() as s:
            return list((await s.execute(select(Projection.state).where(
                Projection.company_id == run.company_id, Projection.entity_type == entity_type))).scalars().all())

    async def invoices() -> list[dict]:
        return [d for d in await held("doc")
                if d.get("doc_type") == "invoice" and d.get("ref_id") == invoice["InvoiceNumber"]]

    before = await invoices()
    assert len(before) == 1
    assert await upsert_invoice_from_xero(str(run.company_id), invoice) == "noop"
    assert await invoices() == before
    assert Decimal(str(before[0]["amount_outstanding"])) == Decimal(str(invoice["AmountDue"]))
    assert await list_unsynced_invoices(str(run.company_id), platform="xero") == []

    contacts = await held("contact")
    mine = [c for c in contacts if c["name"] == contact["Name"]]
    assert len(mine) == 1
    assert await upsert_contact_from_xero(str(run.company_id), contact) == "updated"
    after = await held("contact")
    assert len(after) == len(contacts)
    (now,) = [c for c in after if c["name"] == contact["Name"]]
    assert now["contact_type"] == mine[0]["contact_type"]
    assert now["attributes"]["xero_id"] == wanted


@pytest.mark.asyncio
async def test_xero_items_imported_from_a_snapshot_are_the_product_syncs_own(
        real_engine, connector_modules_running, monkeypatch, tmp_path, books):
    """A company imported from a Xero snapshot that then turns on the Xero product sync keeps each
    item once: the sync finds the imported item by its Xero id and adds no second item of its code."""
    import celerp.db
    from celerp.connectors.base import ConnectorContext
    from celerp.connectors.xero import XeroConnector
    from celerp.models.projections import Projection
    from test_migration_e2e import _passing
    payload = build.snapshot(books)
    xero_items = [r for p in payload["pages"]["Items"] for r in p["body"]["Items"]]
    assert xero_items
    run = await _migrated_xero(real_engine, monkeypatch, tmp_path, payload)
    _passing(run)
    monkeypatch.setattr(celerp.db, "SessionLocal", maker(real_engine))

    async def skus() -> list[str]:
        async with maker(real_engine)() as s:
            return sorted(state["sku"] for state in (await s.execute(select(Projection.state).where(
                Projection.company_id == run.company_id, Projection.entity_type == "item"))).scalars().all())

    async def items(self, ctx, path, key, **_kw):
        assert (path, key) == ("/Items", "Items")
        return xero_items

    monkeypatch.setattr(XeroConnector, "_paginate", items)
    before = await skus()
    assert {i["Code"] for i in xero_items} <= set(before)
    result = await XeroConnector().sync_products(
        ConnectorContext(company_id=str(run.company_id), access_token="", store_handle="t"))
    assert result.errors is None
    assert (result.created, result.updated + result.skipped) == (0, len(xero_items))
    assert await skus() == before
