# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""A missing or wrong backup key is named as such: never shown as an empty list of backups,
an offer to upgrade, or a damaged backup."""

from __future__ import annotations

import base64
import hashlib
import html
import json
import secrets
from unittest.mock import AsyncMock

import pytest

from celerp.config import settings
from celerp.services import backup, backup_repo, cloud_entitlement
from company_backup_support import auth
from migration_support import real_client, real_engine  # noqa: F401
from test_backup_memory import _Relay, object_store  # noqa: F401
from test_system_recovery import _install_owner
from ui.i18n import t

pytestmark = pytest.mark.asyncio


def _key() -> str:
    return base64.b64encode(secrets.token_bytes(32)).decode()


@pytest.fixture
def snapshot(monkeypatch, object_store):  # noqa: F811
    """One cloud backup made with the key set here; returns a way to damage one of its blobs."""
    monkeypatch.setattr(settings, "backup_encryption_key", _key())
    key = backup._parse_key(settings.backup_encryption_key)

    def put(plain: bytes) -> str:
        source = object_store.root / "plain"
        source.write_bytes(plain)
        digest = hashlib.sha256(plain).hexdigest()
        (object_store.root / digest).write_bytes(b"".join(backup.encrypt_chunks(source, key)))
        return digest

    dump = put(b"DUMP")
    manifest = put(json.dumps({"meta": {}, "db_dump": dump, "files": []}).encode())
    monkeypatch.setattr(backup_repo, "_relay", lambda: _Relay([{"id": "snap-0", "manifest_hash": manifest}]))
    return object_store.root / dump


async def test_a_backup_made_with_another_key_says_so(snapshot, monkeypatch):
    monkeypatch.setattr(settings, "backup_encryption_key", _key())
    result = await backup_repo.restore_snapshot("snap-0")
    assert result.ok is False and result.error == t("error.backup_key_mismatch", "en")


async def test_a_damaged_part_is_still_called_damaged(snapshot):
    blob = bytearray(snapshot.read_bytes())
    blob[-1] ^= 1
    snapshot.write_bytes(bytes(blob))
    result = await backup_repo.restore_snapshot("snap-0")
    assert result.ok is False and result.error == t("error.backup_damaged", "en")


@pytest.mark.parametrize("act", [lambda: backup_repo.restore_snapshot("snap-0"), backup_repo.run_snapshot])
async def test_no_key_is_explained_in_plain_words(monkeypatch, act):
    monkeypatch.setattr(settings, "backup_encryption_key", "")
    assert (await act()).error == t("error.backup_key_missing", "en")


@pytest.mark.parametrize("key, said", [("", "error.backup_key_missing"), ("c2hvcnQ=", "error.backup_key_invalid")])
async def test_the_list_without_a_usable_key_is_not_an_empty_list(real_client, real_engine, monkeypatch, key, said):
    _, _, tok = await _install_owner(real_engine)
    monkeypatch.setattr(cloud_entitlement, "stored_api_key", AsyncMock(return_value="account-key"))
    monkeypatch.setattr(settings, "backup_encryption_key", key)
    page = await real_client.get("/backup/list", headers={**auth(tok), "HX-Request": "true"})
    assert page.status_code == 200 and t(said, "en") in html.unescape(page.text)
    answer = (await real_client.get("/backup/list", headers=auth(tok))).json()
    assert answer == {"items": [], "detail": t(said, "en")}


async def test_a_connected_account_without_a_key_is_not_offered_an_upgrade():
    from fasthtml.common import to_xml
    from ui.routes.settings import _system_recovery_content
    page = to_xml(_system_recovery_content("en", {
        "enc_ok": False, "gateway_token_set": True, "subscription_tier": "cloud", "subscription_status": "active"}))
    assert t("error.backup_key_missing", "en") in html.unescape(page)
    assert t("cloud.backup_desc", "en") not in page
    assert "/backup/import" in page
