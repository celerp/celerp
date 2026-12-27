# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Tests for StorageBackend abstraction in services/attachments.py."""

from __future__ import annotations

import io
import re
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from celerp.services.attachments import (
    LocalBackend,
    S3Backend,
    _build_backend,
    delete_stored_file,
    get_backend,
    infer_attachment_type,
    merge_attachments,
    remove_attachment,
    resolve_preview_image_id,
    store_upload,
)
from ui.i18n import t


# ── infer_attachment_type ─────────────────────────────────────────────────────

def test_infer_image():
    assert infer_attachment_type("image/jpeg") == "image"
    assert infer_attachment_type("image/png") == "image"


def test_infer_video():
    assert infer_attachment_type("video/mp4") == "video"


def test_infer_certificate_default():
    assert infer_attachment_type("application/pdf") == "certificate"
    assert infer_attachment_type("text/plain") == "certificate"
    assert infer_attachment_type("application/octet-stream") == "certificate"


# ── LocalBackend ──────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_local_backend_stores_file(tmp_path, monkeypatch):
    backend = LocalBackend()
    monkeypatch.setattr(type(backend), "_root", property(lambda self: tmp_path))
    content = b"fake image data"
    url = await backend.store("company-1", "att-123", content, "image/png")
    assert url.startswith("/static/attachments/company-1/att-123")
    stored = next((tmp_path / "company-1").glob("att-123*"))
    assert stored.read_bytes() == content


@pytest.mark.asyncio
async def test_local_backend_creates_company_dir(tmp_path, monkeypatch):
    backend = LocalBackend()
    monkeypatch.setattr(type(backend), "_root", property(lambda self: tmp_path))
    await backend.store("new-company", "id1", b"data", "application/pdf")
    assert (tmp_path / "new-company").is_dir()


# ── S3Backend ─────────────────────────────────────────────────────────────────

def _make_s3_mock():
    """Inject a fake aiobotocore module so tests run without the real package."""
    import sys
    import types

    mock_client = AsyncMock()
    mock_client.put_object = AsyncMock()
    mock_context = MagicMock()
    mock_context.__aenter__ = AsyncMock(return_value=mock_client)
    mock_context.__aexit__ = AsyncMock(return_value=False)

    mock_session_instance = MagicMock()
    mock_session_instance.create_client.return_value = mock_context

    mock_get_session = MagicMock(return_value=mock_session_instance)

    # Build a minimal fake aiobotocore package
    aio_mod = types.ModuleType("aiobotocore")
    aio_session_mod = types.ModuleType("aiobotocore.session")
    aio_session_mod.get_session = mock_get_session
    aio_mod.session = aio_session_mod

    sys.modules.setdefault("aiobotocore", aio_mod)
    sys.modules.setdefault("aiobotocore.session", aio_session_mod)

    return mock_client, mock_get_session


@pytest.mark.asyncio
async def test_s3_backend_calls_put_object():
    mock_client, _ = _make_s3_mock()
    backend = S3Backend(
        endpoint="https://minio.example.com",
        bucket="test-bucket",
        access_key="key",
        secret_key="secret",
    )
    url = await backend.store("company-1", "att-456", b"data", "image/jpeg")

    mock_client.put_object.assert_awaited_once()
    call_kwargs = mock_client.put_object.call_args.kwargs
    assert call_kwargs["Bucket"] == "test-bucket"
    assert "company-1/att-456" in call_kwargs["Key"]
    assert call_kwargs["ContentType"] == "image/jpeg"


@pytest.mark.asyncio
async def test_s3_backend_url_with_custom_endpoint():
    _make_s3_mock()
    backend = S3Backend(
        endpoint="https://minio.example.com",
        bucket="mybucket",
        access_key="k",
        secret_key="s",
    )
    url = await backend.store("co", "id1", b"", "image/png")

    assert url.startswith("https://minio.example.com/mybucket/")


@pytest.mark.asyncio
async def test_s3_backend_url_without_endpoint():
    """When no custom endpoint, URL should use standard AWS S3 format."""
    _make_s3_mock()
    backend = S3Backend(endpoint="", bucket="mybucket", access_key="k", secret_key="s")
    url = await backend.store("co", "id1", b"", "image/png")

    assert "mybucket.s3.amazonaws.com" in url


# ── _build_backend factory ────────────────────────────────────────────────────

def test_build_backend_local_by_default(monkeypatch):
    monkeypatch.setenv("STORAGE_BACKEND", "local")
    # Reload settings to pick up env
    from celerp import config as cfg
    original = cfg.settings.storage_backend
    cfg.settings.storage_backend = "local"
    backend = _build_backend()
    cfg.settings.storage_backend = original
    assert isinstance(backend, LocalBackend)


def test_build_backend_s3(monkeypatch):
    from celerp import config as cfg
    original = cfg.settings.storage_backend
    cfg.settings.storage_backend = "s3"
    cfg.settings.storage_s3_endpoint = "https://r2.example.com"
    cfg.settings.storage_s3_bucket = "bucket"
    cfg.settings.storage_s3_access_key = "key"
    cfg.settings.storage_s3_secret_key = "secret"
    backend = _build_backend()
    cfg.settings.storage_backend = original
    assert isinstance(backend, S3Backend)


# ── store_upload dispatches to backend ───────────────────────────────────────

@pytest.mark.asyncio
async def test_store_upload_uses_backend(monkeypatch):
    """store_upload should call the active backend and return correct metadata."""
    from fastapi import UploadFile
    from starlette.datastructures import Headers

    captured = {}

    class FakeBackend:
        async def store(self, company_id, att_id, content, mime):
            captured.update({"company_id": company_id, "mime": mime})
            return f"/fake/{att_id}.png"

    import celerp.services.attachments as _mod
    original = _mod._backend
    _mod._backend = FakeBackend()

    content = b"\x89PNG\r\n"
    upload = UploadFile(
        file=io.BytesIO(content),
        filename="test.png",
        headers=Headers({"content-type": "image/png"}),
    )
    result = await store_upload("co-1", upload)

    _mod._backend = original

    assert result["type"] == "image"
    assert result["size"] == len(content)
    assert "/fake/" in result["url"]
    assert captured["company_id"] == "co-1"
    assert captured["mime"] == "image/png"


@pytest.mark.asyncio
async def test_store_upload_rejects_oversized():
    from fastapi import UploadFile
    from starlette.datastructures import Headers

    big = b"x" * (51 * 1024 * 1024)
    upload = UploadFile(
        file=io.BytesIO(big),
        filename="big.png",
        headers=Headers({"content-type": "image/png"}),
    )
    with pytest.raises(ValueError, match=re.escape(t("error.file_too_large", "en", mb=50))):
        await store_upload("co-1", upload)


@pytest.mark.asyncio
async def test_store_upload_rejects_bad_mime():
    from fastapi import UploadFile
    from starlette.datastructures import Headers

    upload = UploadFile(
        file=io.BytesIO(b"#!/bin/sh"),
        filename="script.sh",
        headers=Headers({"content-type": "application/x-sh"}),
    )
    with pytest.raises(ValueError, match=re.escape(t("error.file_type_unsupported", "en", mime="application/x-sh"))):
        await store_upload("co-1", upload)


# ── stored extension derives from the validated type, not the filename ────────

async def _upload(filename: str, content_type: str, content: bytes = b"data"):
    from fastapi import UploadFile
    from starlette.datastructures import Headers

    upload = UploadFile(
        file=io.BytesIO(content),
        filename=filename,
        headers=Headers({"content-type": content_type}),
    )
    return await store_upload("co-1", upload)


@pytest.mark.asyncio
async def test_stored_extension_comes_from_validated_mime(tmp_path, monkeypatch):
    """A part declaring a text type with an HTML filename is stored under the
    text extension. The name the user chose never reaches the stored path."""
    backend = LocalBackend()
    monkeypatch.setattr(type(backend), "_root", property(lambda self: tmp_path))
    import celerp.services.attachments as _mod
    original = _mod._backend
    _mod._backend = backend
    try:
        result = await _upload("payload.html", "text/plain")
    finally:
        _mod._backend = original

    assert Path(result["url"]).suffix == ".txt"
    assert not result["url"].endswith(".html")


@pytest.mark.asyncio
async def test_stored_path_is_never_served_as_html(tmp_path, monkeypatch):
    """No allowlisted upload, whatever its filename, produces a path a static
    mount would serve as text/html."""
    import mimetypes

    from celerp.services.attachments import _ALLOWED_MIMES
    import celerp.services.attachments as _mod

    backend = LocalBackend()
    monkeypatch.setattr(type(backend), "_root", property(lambda self: tmp_path))
    original = _mod._backend
    _mod._backend = backend
    try:
        for mime in sorted(_ALLOWED_MIMES):
            result = await _upload("payload.html", mime)
            guessed = mimetypes.guess_type(result["url"])[0]
            assert guessed != "text/html", f"{mime} upload served as html: {result['url']}"
    finally:
        _mod._backend = original


@pytest.mark.asyncio
async def test_s3_backend_key_uses_validated_extension():
    """The S3 object key for a text upload with an HTML filename ends in the
    text extension, so the same defect cannot ride the S3 path either. The key
    is embedded in the returned URL."""
    _make_s3_mock()
    backend = S3Backend(
        endpoint="https://minio.example.com",
        bucket="test-bucket",
        access_key="key",
        secret_key="secret",
    )
    import celerp.services.attachments as _mod
    original = _mod._backend
    _mod._backend = backend
    try:
        result = await _upload("payload.html", "text/plain")
    finally:
        _mod._backend = original

    key = result["url"].split("test-bucket/", 1)[1]
    assert key.endswith(".txt")
    assert not key.endswith(".html")


# ── merge / remove / resolve_preview ─────────────────────────────────────────

def test_merge_adds_new():
    existing = [{"id": "a", "type": "image"}]
    result = merge_attachments(existing, {"id": "b", "type": "certificate"})
    assert len(result) == 2


def test_merge_replaces_existing():
    existing = [{"id": "a", "type": "image", "url": "/old"}]
    result = merge_attachments(existing, {"id": "a", "type": "image", "url": "/new"})
    assert len(result) == 1
    assert result[0]["url"] == "/new"


def test_remove_attachment():
    existing = [{"id": "a"}, {"id": "b"}]
    result = remove_attachment(existing, "a")
    assert len(result) == 1
    assert result[0]["id"] == "b"


def test_resolve_preview_keeps_existing():
    atts = [{"id": "a", "type": "image"}, {"id": "b", "type": "image"}]
    assert resolve_preview_image_id("a", atts) == "a"


def test_resolve_preview_falls_back_on_removal():
    atts = [{"id": "b", "type": "image"}]
    assert resolve_preview_image_id("a", atts, removed_id="a") == "b"


def test_resolve_preview_none_when_no_images():
    atts = [{"id": "c", "type": "certificate"}]
    assert resolve_preview_image_id("a", atts) is None


@pytest.mark.asyncio
async def test_local_backend_delete_company_removes_only_that_company(tmp_path, monkeypatch):
    backend = LocalBackend()
    monkeypatch.setattr(type(backend), "_root", property(lambda self: tmp_path))
    await backend.store("co-a", "id1", b"a", "image/png")
    await backend.store("co-b", "id1", b"b", "image/png")
    await backend.delete_company("co-a")
    await backend.delete_company("co-a")  # nothing left to delete is not an error
    assert not (tmp_path / "co-a").exists() and (tmp_path / "co-b").is_dir()
    with pytest.raises(ValueError):
        await backend.delete_company("..")


@pytest.mark.asyncio
async def test_a_file_on_this_computer_is_deleted_when_new_files_go_to_the_cloud(tmp_path, monkeypatch):
    """Files restored from a backup, or kept before cloud storage was set up, are in the local folder."""
    monkeypatch.setattr(LocalBackend, "_root", property(lambda self: tmp_path))
    for stored_id, mime in (("id1", "image/png"), ("id1_thumb", "image/jpeg"), ("id2", "image/png")):
        await LocalBackend().store("co-a", stored_id, b"x", mime)
    cloud = AsyncMock()
    monkeypatch.setattr("celerp.services.attachments._backend", cloud)
    await delete_stored_file("co-a", "id1", "image/png")
    assert [p.stem for p in (tmp_path / "co-a").iterdir()] == ["id2"]
    assert [c.args[1] for c in cloud.delete.await_args_list] == ["id1", "id1_thumb"]


@pytest.mark.asyncio
async def test_s3_backend_delete_company_deletes_every_page_and_reports_errors(monkeypatch):
    from celerp.services import attachments

    mock_client = AsyncMock()
    context = MagicMock()
    context.__aenter__ = AsyncMock(return_value=mock_client)
    context.__aexit__ = AsyncMock(return_value=False)
    monkeypatch.setattr(attachments, "s3_client", lambda *args: context)
    mock_client.list_objects_v2 = AsyncMock(side_effect=[
        {"Contents": [{"Key": "attachments/co/a.png"}], "IsTruncated": True, "NextContinuationToken": "t1"},
        {"Contents": [{"Key": "attachments/co/b.png"}], "IsTruncated": False},
    ])
    mock_client.delete_objects = AsyncMock(return_value={})
    backend = S3Backend(endpoint="", bucket="bucket", access_key="k", secret_key="s")
    await backend.delete_company("co")
    listed = [c.kwargs for c in mock_client.list_objects_v2.call_args_list]
    assert listed == [{"Bucket": "bucket", "Prefix": "attachments/co/"},
                      {"Bucket": "bucket", "Prefix": "attachments/co/", "ContinuationToken": "t1"}]
    deleted = [k["Key"] for c in mock_client.delete_objects.call_args_list for k in c.kwargs["Delete"]["Objects"]]
    assert deleted == ["attachments/co/a.png", "attachments/co/b.png"]

    mock_client.list_objects_v2 = AsyncMock(return_value={"Contents": [{"Key": "attachments/co/a.png"}]})
    mock_client.delete_objects = AsyncMock(return_value={"Errors": [{"Key": "attachments/co/a.png"}]})
    with pytest.raises(OSError):
        await backend.delete_company("co")
