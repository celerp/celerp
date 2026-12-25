# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Every source is read from its one native file: one base adapter with one artifact
spec, a scan store that takes one file per scan, a sources list without checklists, and
move and export requests that carry or name that one file."""

from __future__ import annotations

import uuid

import pytest

from company_backup_support import company, owner, token
from migration_support import (  # noqa: F401 - fixtures
    FAKE_KEY,
    FakeAdapter,
    auth,
    fake_bytes,
    migration_env,
    real_client,
    real_engine,
    upload_parts,
)
from test_migration_export_requests import FakeRelay as ExportRelay
from test_migration_move_requests import FakeRelay as MoveRelay
from ui.i18n import refusal_text

MOVES = "/migrations/move-requests"
EXPORTS = "/migrations/export-requests"


def _subclasses(cls) -> list[type]:
    out = []
    for sub in cls.__subclasses__():
        out += [sub, *_subclasses(sub)]
    return out


def _scan_dirs(data_dir) -> list:
    root = data_dir / "migration_scans"
    return [p for p in root.iterdir() if p.is_dir()] if root.exists() else []


# ── One base adapter ──────────────────────────────────────────────────────────

def test_book_source_adapter_has_one_artifact_spec():
    import celerp.importers.adapters  # noqa: F401 - registers every adapter module
    from celerp.importers.adapters.exports.adapter import BookSourceAdapter
    from celerp.importers.adapters.registry import list_adapters

    # the sources themselves: a shared base between them (one that asks the currency) names no source
    subclasses = [c for c in _subclasses(BookSourceAdapter) if "key" in vars(c)]
    assert subclasses, "no source is read through BookSourceAdapter"
    assert {type(a) for a in list_adapters() if isinstance(a, BookSourceAdapter)} <= set(subclasses)
    for cls in subclasses:
        specs = cls.artifact_specs
        assert isinstance(specs, tuple) and len(specs) == 1, cls.__name__
        assert all(not hasattr(cls, gone) for gone in ("check_files", "checklist", "check")), cls.__name__
    assert not isinstance(vars(BookSourceAdapter).get("artifact_specs"), property)


# ── One file per scan ─────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_scan_store_refuses_second_file(migration_env):
    from celerp.services import migration_scan_store as store

    owner_id = store.company_owner(uuid.uuid4(), uuid.uuid4())
    two = upload_parts(("a.fake", fake_bytes()), ("b.fake", fake_bytes()), source=FAKE_KEY)
    with pytest.raises(store.ScanStoreError) as refused:
        await store.create_scan(two, owner=owner_id)
    assert refused.value.status_code == 422
    assert "Upload the one file" in refusal_text(refused.value.detail)
    assert _scan_dirs(migration_env["data_dir"]) == []

    one = await store.create_scan(upload_parts(("a.fake", fake_bytes())), owner=owner_id)
    assert type(one) is store.ScanSession
    assert one.adapter_key == FAKE_KEY and len(one.artifacts) == 1


class _LosesItsFile(FakeAdapter):
    """Reads the stored upload after it vanished or became unreadable on disk."""

    def __init__(self, how: str) -> None:
        super().__init__()
        self.how = how

    def detect(self, artifacts):
        path = artifacts[0].path
        if self.how == "vanished":
            path.unlink()
        else:
            path.chmod(0)
        return super().detect(artifacts)


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["vanished", "unreadable"])
async def test_scan_refuses_unreadable_or_vanished_file(migration_env, monkeypatch, how):
    from celerp.importers.adapters import registry
    from celerp.importers.adapters.base import ScanError
    from celerp.services import migration_scan_store as store

    monkeypatch.setattr(registry, "_ADAPTERS", (_LosesItsFile(how),))
    with pytest.raises((store.ScanStoreError, ScanError)) as refused:
        await store.create_scan(upload_parts(("ledger-2026.fake", fake_bytes())), owner=store.company_owner(uuid.uuid4(), uuid.uuid4()))
    text = refusal_text(getattr(refused.value, "detail", None) or str(refused.value))
    assert "ledger-2026.fake" in text
    assert _scan_dirs(migration_env["data_dir"]) == []


# ── Sources list ──────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_sources_list_has_no_checklist(client):
    from celerp.importers.adapters.registry import list_adapters

    r = await client.get("/migrations/sources")
    assert r.status_code == 200
    listed = {s["key"]: s for s in r.json()}
    assert set(listed) == {a.key for a in list_adapters()}
    for adapter in list_adapters():
        entry = listed[adapter.key]
        assert "checklist" not in entry, adapter.key
        assert entry["display_name"] == adapter.display_name
        assert entry["accepts"] == adapter.accepts
        assert len(entry["artifacts"]) == 1, adapter.key


# ── Move and export requests ──────────────────────────────────────────────────

@pytest.fixture
def move_relay(monkeypatch, tmp_path):
    from celerp.config import settings
    from celerp.importers.adapters import registry
    from celerp.services import cloud_entitlement

    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(registry, "_ADAPTERS", (FakeAdapter(),))
    fake = MoveRelay()
    monkeypatch.setattr(cloud_entitlement, "authenticated_request", fake.request)
    return fake


async def _owner_headers(engine, slug: str) -> dict:
    user = await owner(engine)
    return auth(await token(engine, user, await company(engine, user, "Firm books", slug)))


def _move(scan_token: str, operation_id: str) -> dict:
    return {"operation_id": operation_id, "firm_name": "Example Accounting", "client_name": "Client Ltd",
            "reply_to": "firm@example.com", "scan_token": scan_token}


@pytest.mark.asyncio
async def test_move_request_sends_open_scan_file(real_engine, real_client, move_relay):
    headers = await _owner_headers(real_engine, "move-one-file")
    data = fake_bytes()
    scanned = await real_client.post("/migrations/scan", headers=headers,
                                     files=[("files", ("client-books.fake", data, "application/octet-stream"))])
    assert scanned.status_code == 200, scanned.text
    scan_token = scanned.json()["scan_token"]

    operation = str(uuid.uuid4())
    sent = await real_client.post(MOVES, json=_move(scan_token, operation), headers=headers)
    assert sent.status_code == 201, sent.text
    assert [c["source"] for c in move_relay.created] == [FAKE_KEY]
    assert [(name, body) for _, name, body in move_relay.uploads] == [("client-books.fake", data)]
    assert move_relay.submits == [sent.json()["id"]]

    again = await real_client.post(MOVES, json=_move(scan_token, operation), headers=headers)
    assert again.status_code == 201 and again.json()["id"] == sent.json()["id"]
    assert len(move_relay.uploads) == 1

    for no_scan in ("", "x" * 43):
        refused = await real_client.post(MOVES, json=_move(no_scan, str(uuid.uuid4())), headers=headers)
        assert refused.status_code in (410, 422), no_scan
        assert "Upload the file first" in refusal_text(refused.json()["detail"]), no_scan
    assert len(move_relay.created) == 2


@pytest.fixture
def export_relay(monkeypatch, tmp_path):
    from celerp.config import settings
    from celerp.services import cloud_entitlement

    monkeypatch.setattr(settings, "data_dir", tmp_path)
    fake = ExportRelay()
    monkeypatch.setattr(cloud_entitlement, "authenticated_request", fake.request)
    return fake


@pytest.mark.asyncio
async def test_export_request_names_one_file(real_engine, real_client, export_relay):
    from celerp.importers.adapters.registry import get_adapter

    headers = await _owner_headers(real_engine, "export-one-file")
    adapter = get_adapter("quickbooks_online")
    body = {"operation_id": str(uuid.uuid4()), "firm_name": "Example Accounting", "client_name": "Client Ltd",
            "recipient": "client@example.com", "reply_to": "firm@example.com", "source": adapter.key}
    sent = await real_client.post(EXPORTS, json=body, headers=headers)
    assert sent.status_code == 201, sent.text
    (spec,) = adapter.artifact_specs
    assert export_relay.posted[0]["items"] == [{"label": spec.label, "menu": adapter.accepts, "range": ""}]
