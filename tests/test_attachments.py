# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Tests for attachment endpoints (upload, delete, bulk ZIP, preview_image_id)."""

from __future__ import annotations

import io
import zipfile

import pytest
from httpx import AsyncClient
from ui.i18n import refusal_text


async def _token(client: AsyncClient) -> str:
    r = await client.post(
        "/auth/register",
        json={"company_name": "AttachCo", "email": "att@test.example", "name": "Admin", "password": "pwvalid1"},
    )
    return r.json()["access_token"]


def _h(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


async def _seed_item(client: AsyncClient, token: str, sku: str) -> str:
    r = await client.post(
        "/items",
        json={"sku": sku, "name": f"Item {sku}", "quantity": 1, "sell_by": "piece"},
        headers=_h(token),
    )
    assert r.status_code == 200
    return r.json()["id"]


@pytest.fixture
def small_png() -> bytes:
    """Minimal valid 1x1 PNG."""
    return (
        b"\x89PNG\r\n\x1a\n"
        b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02"
        b"\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\x0f\x00"
        b"\x00\x01\x01\x00\x05\x18\xd8N\x00\x00\x00\x00IEND\xaeB`\x82"
    )


@pytest.fixture
def small_pdf() -> bytes:
    return b"%PDF-1.0\n1 0 obj<</Type/Catalog>>endobj\n"


@pytest.fixture
def small_mp4() -> bytes:
    # Minimal ftyp box header — enough for content-type dispatch
    return b"\x00\x00\x00\x1cftypisom\x00\x00\x02\x00isomiso2avc1mp41"


def _make_zip(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return buf.getvalue()


# ── Upload: type inference ─────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_upload_image_returns_metadata(client: AsyncClient, small_png: bytes):
    token = await _token(client)
    item_id = await _seed_item(client, token, "ATT-IMG-001")
    resp = await client.post(
        f"/items/{item_id}/attachments",
        files={"file": ("photo.png", small_png, "image/png")},
        headers=_h(token),
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["type"] == "image"
    assert data["filename"] == "photo.png"
    assert "/static/attachments/" in data["url"]
    assert data["size"] == len(small_png)


@pytest.mark.asyncio
async def test_upload_pdf_yields_certificate(client: AsyncClient, small_pdf: bytes):
    token = await _token(client)
    item_id = await _seed_item(client, token, "ATT-CERT-001")
    resp = await client.post(
        f"/items/{item_id}/attachments",
        files={"file": ("cert.pdf", small_pdf, "application/pdf")},
        headers=_h(token),
    )
    assert resp.status_code == 200
    assert resp.json()["type"] == "certificate"


@pytest.mark.asyncio
async def test_upload_video_type(client: AsyncClient, small_mp4: bytes):
    token = await _token(client)
    item_id = await _seed_item(client, token, "ATT-VID-001")
    resp = await client.post(
        f"/items/{item_id}/attachments",
        files={"file": ("clip.mp4", small_mp4, "video/mp4")},
        headers=_h(token),
    )
    assert resp.status_code == 200
    assert resp.json()["type"] == "video"


@pytest.mark.asyncio
async def test_upload_view360_via_query_param(client: AsyncClient, small_png: bytes):
    """An image MIME can be explicitly tagged as view_360."""
    token = await _token(client)
    item_id = await _seed_item(client, token, "ATT-360-001")
    resp = await client.post(
        f"/items/{item_id}/attachments?attachment_type=view_360",
        files={"file": ("panorama.jpg", small_png, "image/jpeg")},
        headers=_h(token),
    )
    assert resp.status_code == 200
    assert resp.json()["type"] == "view_360"


@pytest.mark.asyncio
async def test_upload_invalid_attachment_type_returns_422(client: AsyncClient, small_png: bytes):
    token = await _token(client)
    item_id = await _seed_item(client, token, "ATT-BAD-TYPE")
    resp = await client.post(
        f"/items/{item_id}/attachments?attachment_type=banana",
        files={"file": ("x.png", small_png, "image/png")},
        headers=_h(token),
    )
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_upload_unsupported_mime_returns_422(client: AsyncClient):
    token = await _token(client)
    item_id = await _seed_item(client, token, "ATT-BAD-001")
    resp = await client.post(
        f"/items/{item_id}/attachments",
        files={"file": ("script.sh", b"#!/bin/sh", "application/x-sh")},
        headers=_h(token),
    )
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_upload_to_missing_item_returns_404(client: AsyncClient, small_png: bytes):
    token = await _token(client)
    resp = await client.post(
        "/items/item:does-not-exist/attachments",
        files={"file": ("x.png", small_png, "image/png")},
        headers=_h(token),
    )
    assert resp.status_code == 404


# ── preview_image_id auto-management ──────────────────────────────────────────

@pytest.mark.asyncio
async def test_first_image_sets_preview_image_id(client: AsyncClient, small_png: bytes):
    token = await _token(client)
    item_id = await _seed_item(client, token, "ATT-PREV-001")
    att = (await client.post(
        f"/items/{item_id}/attachments",
        files={"file": ("cover.png", small_png, "image/png")},
        headers=_h(token),
    )).json()
    item = (await client.get(f"/items/{item_id}", headers=_h(token))).json()
    assert item.get("preview_image_id") == att["id"]


@pytest.mark.asyncio
async def test_non_image_does_not_set_preview(client: AsyncClient, small_pdf: bytes):
    token = await _token(client)
    item_id = await _seed_item(client, token, "ATT-PREV-002")
    await client.post(
        f"/items/{item_id}/attachments",
        files={"file": ("cert.pdf", small_pdf, "application/pdf")},
        headers=_h(token),
    )
    item = (await client.get(f"/items/{item_id}", headers=_h(token))).json()
    assert item.get("preview_image_id") is None


@pytest.mark.asyncio
async def test_delete_preview_falls_back_to_next_image(client: AsyncClient, small_png: bytes):
    token = await _token(client)
    item_id = await _seed_item(client, token, "ATT-PREV-003")

    att1 = (await client.post(
        f"/items/{item_id}/attachments",
        files={"file": ("first.png", small_png, "image/png")},
        headers=_h(token),
    )).json()
    att2 = (await client.post(
        f"/items/{item_id}/attachments",
        files={"file": ("second.png", small_png, "image/png")},
        headers=_h(token),
    )).json()

    # att1 should be the preview
    item = (await client.get(f"/items/{item_id}", headers=_h(token))).json()
    assert item["preview_image_id"] == att1["id"]

    # Delete att1; preview should fall back to att2
    await client.delete(f"/items/{item_id}/attachments/{att1['id']}", headers=_h(token))
    item = (await client.get(f"/items/{item_id}", headers=_h(token))).json()
    assert item["preview_image_id"] == att2["id"]


@pytest.mark.asyncio
async def test_delete_last_image_clears_preview(client: AsyncClient, small_png: bytes):
    token = await _token(client)
    item_id = await _seed_item(client, token, "ATT-PREV-004")

    att = (await client.post(
        f"/items/{item_id}/attachments",
        files={"file": ("img.png", small_png, "image/png")},
        headers=_h(token),
    )).json()
    await client.delete(f"/items/{item_id}/attachments/{att['id']}", headers=_h(token))
    item = (await client.get(f"/items/{item_id}", headers=_h(token))).json()
    assert item.get("preview_image_id") is None


# ── PUT /preview endpoint ──────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_set_preview_image_explicit(client: AsyncClient, small_png: bytes):
    token = await _token(client)
    item_id = await _seed_item(client, token, "ATT-SETPREV-001")

    att1 = (await client.post(
        f"/items/{item_id}/attachments",
        files={"file": ("a.png", small_png, "image/png")},
        headers=_h(token),
    )).json()
    att2 = (await client.post(
        f"/items/{item_id}/attachments",
        files={"file": ("b.png", small_png, "image/png")},
        headers=_h(token),
    )).json()

    # Explicitly switch preview to att2
    resp = await client.put(
        f"/items/{item_id}/attachments/{att2['id']}/preview",
        headers=_h(token),
    )
    assert resp.status_code == 200
    assert resp.json()["preview_image_id"] == att2["id"]

    item = (await client.get(f"/items/{item_id}", headers=_h(token))).json()
    assert item["preview_image_id"] == att2["id"]


@pytest.mark.asyncio
async def test_set_preview_non_image_returns_422(client: AsyncClient, small_png: bytes, small_pdf: bytes):
    token = await _token(client)
    item_id = await _seed_item(client, token, "ATT-SETPREV-002")

    await client.post(
        f"/items/{item_id}/attachments",
        files={"file": ("cover.png", small_png, "image/png")},
        headers=_h(token),
    )
    cert = (await client.post(
        f"/items/{item_id}/attachments",
        files={"file": ("cert.pdf", small_pdf, "application/pdf")},
        headers=_h(token),
    )).json()

    resp = await client.put(
        f"/items/{item_id}/attachments/{cert['id']}/preview",
        headers=_h(token),
    )
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_set_preview_missing_attachment_returns_404(client: AsyncClient, small_png: bytes):
    token = await _token(client)
    item_id = await _seed_item(client, token, "ATT-SETPREV-003")
    await client.post(
        f"/items/{item_id}/attachments",
        files={"file": ("img.png", small_png, "image/png")},
        headers=_h(token),
    )
    resp = await client.put(
        f"/items/{item_id}/attachments/does-not-exist/preview",
        headers=_h(token),
    )
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_set_preview_missing_item_returns_404(client: AsyncClient):
    token = await _token(client)
    resp = await client.put(
        "/items/item:ghost/attachments/att-id/preview",
        headers=_h(token),
    )
    assert resp.status_code == 404


# ── Multiple uploads accumulate ────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_multiple_uploads_accumulate(client: AsyncClient, small_png: bytes, small_pdf: bytes):
    token = await _token(client)
    item_id = await _seed_item(client, token, "ATT-MULTI-001")
    await client.post(
        f"/items/{item_id}/attachments",
        files={"file": ("img.png", small_png, "image/png")},
        headers=_h(token),
    )
    await client.post(
        f"/items/{item_id}/attachments",
        files={"file": ("cert.pdf", small_pdf, "application/pdf")},
        headers=_h(token),
    )
    item = (await client.get(f"/items/{item_id}", headers=_h(token))).json()
    atts = item.get("attachments") or []
    assert len(atts) == 2
    types = {a["type"] for a in atts}
    assert types == {"image", "certificate"}


# ── Delete ─────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_delete_removes_from_item(client: AsyncClient, small_png: bytes):
    token = await _token(client)
    item_id = await _seed_item(client, token, "ATT-DEL-001")
    att = (await client.post(
        f"/items/{item_id}/attachments",
        files={"file": ("x.png", small_png, "image/png")},
        headers=_h(token),
    )).json()
    att_id = att["id"]

    resp = await client.delete(f"/items/{item_id}/attachments/{att_id}", headers=_h(token))
    assert resp.status_code == 204

    item = (await client.get(f"/items/{item_id}", headers=_h(token))).json()
    atts = item.get("attachments") or []
    assert all(a["id"] != att_id for a in atts)


@pytest.mark.asyncio
async def test_delete_missing_item_returns_404(client: AsyncClient):
    token = await _token(client)
    resp = await client.delete(
        "/items/item:ghost/attachments/some-id",
        headers=_h(token),
    )
    assert resp.status_code == 404


# ── Bulk ZIP ───────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_bulk_matches_by_sku(client: AsyncClient, small_png: bytes):
    token = await _token(client)
    await _seed_item(client, token, "BULK-A")
    await _seed_item(client, token, "BULK-B")
    zip_data = _make_zip({"BULK-A.png": small_png, "BULK-B.png": small_png})
    resp = await client.post(
        "/items/attachments/bulk",
        files={"file": ("batch.zip", zip_data, "application/zip")},
        headers=_h(token),
    )
    assert resp.status_code == 200
    result = resp.json()
    assert result["matched"] == 2
    assert result["unmatched"] == 0


@pytest.mark.asyncio
async def test_bulk_reports_unmatched(client: AsyncClient, small_png: bytes):
    token = await _token(client)
    zip_data = _make_zip({"GHOST-999.png": small_png})
    resp = await client.post(
        "/items/attachments/bulk",
        files={"file": ("batch.zip", zip_data, "application/zip")},
        headers=_h(token),
    )
    assert resp.status_code == 200
    result = resp.json()
    assert result["unmatched"] == 1
    assert result["matched"] == 0


@pytest.mark.asyncio
async def test_bulk_cert_label_preserved(client: AsyncClient, small_pdf: bytes):
    token = await _token(client)
    sku = "BULK-CERT"
    item_id = await _seed_item(client, token, sku)
    zip_data = _make_zip({f"{sku}-cert-gia.pdf": small_pdf})
    resp = await client.post(
        "/items/attachments/bulk",
        files={"file": ("batch.zip", zip_data, "application/zip")},
        headers=_h(token),
    )
    assert resp.status_code == 200
    item = (await client.get(f"/items/{item_id}", headers=_h(token))).json()
    files = item.get("files") or []
    cert = next((f for f in files if f.get("document_tag") == "certificates"), None)
    assert cert is not None
    assert cert.get("description") == "gia"


@pytest.mark.asyncio
async def test_bulk_doc_label_backward_compat(client: AsyncClient, small_pdf: bytes):
    """-doc- suffix still works as certificate alias."""
    token = await _token(client)
    sku = "BULK-DOC"
    item_id = await _seed_item(client, token, sku)
    zip_data = _make_zip({f"{sku}-doc-cert.pdf": small_pdf})
    resp = await client.post(
        "/items/attachments/bulk",
        files={"file": ("batch.zip", zip_data, "application/zip")},
        headers=_h(token),
    )
    assert resp.status_code == 200
    item = (await client.get(f"/items/{item_id}", headers=_h(token))).json()
    files = item.get("files") or []
    doc = next((f for f in files if f.get("document_tag") == "certificates"), None)
    assert doc is not None
    assert doc.get("description") == "cert"


@pytest.mark.asyncio
async def test_bulk_360_typed_correctly(client: AsyncClient, small_png: bytes):
    token = await _token(client)
    sku = "BULK-360"
    item_id = await _seed_item(client, token, sku)
    zip_data = _make_zip({f"{sku}-360-front.jpg": small_png})
    resp = await client.post(
        "/items/attachments/bulk",
        files={"file": ("batch.zip", zip_data, "application/zip")},
        headers=_h(token),
    )
    assert resp.status_code == 200
    item = (await client.get(f"/items/{item_id}", headers=_h(token))).json()
    files = item.get("files") or []
    att_360 = next((f for f in files if f.get("document_tag") == "view_360"), None)
    assert att_360 is not None
    assert att_360.get("description") == "front"


@pytest.mark.asyncio
async def test_bulk_invalid_zip_returns_422(client: AsyncClient):
    token = await _token(client)
    resp = await client.post(
        "/items/attachments/bulk",
        files={"file": ("notazip.zip", b"this is not a zip", "application/zip")},
        headers=_h(token),
    )
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_bulk_skips_directories(client: AsyncClient, small_png: bytes):
    token = await _token(client)
    await _seed_item(client, token, "BULK-A2")
    zip_data = _make_zip({"subdir/": b"", "BULK-A2.png": small_png})
    resp = await client.post(
        "/items/attachments/bulk",
        files={"file": ("batch.zip", zip_data, "application/zip")},
        headers=_h(token),
    )
    assert resp.status_code == 200
    report = resp.json().get("report", [])
    assert all(r["file"] != "subdir/" for r in report)
    assert resp.json()["matched"] == 1


def _deflated_zip(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return buf.getvalue()


async def _item_files(client: AsyncClient, token: str, item_id: str) -> list:
    r = await client.get(f"/items/{item_id}", headers=_h(token))
    return r.json().get("files") or []


@pytest.mark.asyncio
async def test_bulk_refuses_an_oversized_file_without_unpacking_it(
    client: AsyncClient, small_png: bytes, monkeypatch
):
    token = await _token(client)
    big_id = await _seed_item(client, token, "BULK-BIG")
    ok_id = await _seed_item(client, token, "BULK-OK")
    zip_data = _deflated_zip({"BULK-BIG.png": b"\0" * (51 * 1024 * 1024), "BULK-OK.png": small_png})

    opened: list[str] = []
    real_open = zipfile.ZipFile.open

    def spy_open(self, name, *args, **kwargs):
        opened.append(getattr(name, "filename", name))
        return real_open(self, name, *args, **kwargs)

    monkeypatch.setattr(zipfile.ZipFile, "open", spy_open)
    resp = await client.post(
        "/items/attachments/bulk",
        files={"file": ("batch.zip", zip_data, "application/zip")},
        headers=_h(token),
    )
    assert resp.status_code == 200
    by_file = {r["file"]: r for r in resp.json()["report"]}
    assert by_file["BULK-BIG.png"]["status"] == "error"
    assert "Choose a smaller file" in by_file["BULK-BIG.png"]["detail"]
    assert by_file["BULK-OK.png"]["status"] == "ok"
    assert "BULK-BIG.png" not in opened
    assert await _item_files(client, token, big_id) == []
    assert len(await _item_files(client, token, ok_id)) == 1


@pytest.mark.parametrize(
    "limit, value, message",
    [("MAX_BULK_ARCHIVE_BYTES", 100, ("inventory.err_zip_too_large", {"gb": 0})),
     ("_BULK_MAX_ENTRIES", 1, ("inventory.err_zip_too_many_files", {"max": 1}))],
)
@pytest.mark.asyncio
async def test_bulk_refuses_an_archive_over_the_limits_before_attaching_anything(
    client: AsyncClient, monkeypatch, limit: str, value: int, message: tuple[str, dict]
):
    from celerp_inventory import routes_attachments
    from ui.i18n import t

    monkeypatch.setattr(routes_attachments, limit, value, raising=False)
    token = await _token(client)
    item_id = await _seed_item(client, token, "BULK-CAP")
    zip_data = _deflated_zip({"BULK-CAP.pdf": b"%PDF-1.0\n" + b"x" * 200, "BULK-CAP-img-2.pdf": b"%PDF-1.0\n"})
    resp = await client.post(
        "/items/attachments/bulk",
        files={"file": ("batch.zip", zip_data, "application/zip")},
        headers=_h(token),
    )
    assert resp.status_code == 422
    assert refusal_text(resp.json()["detail"]) == t(message[0], **message[1])
    assert await _item_files(client, token, item_id) == []


@pytest.mark.asyncio
async def test_bulk_image_that_fails_to_attach_leaves_the_hero_slot_for_the_next(
        client: AsyncClient, small_png: bytes, monkeypatch):
    from celerp.services import attachments

    token = await _token(client)
    item_id = await _seed_item(client, token, "BULK-HERO")
    real_emit = attachments.emit_event

    async def failing_first(session, **kw):
        if kw.get("event_type") == "item.file.attached" and kw["data"]["filename"] == "BULK-HERO.jpg":
            raise RuntimeError("the file could not be recorded")
        return await real_emit(session, **kw)

    monkeypatch.setattr(attachments, "emit_event", failing_first)
    zip_data = _make_zip({"BULK-HERO.jpg": small_png, "BULK-HERO.png": small_png})
    resp = await client.post(
        "/items/attachments/bulk",
        files={"file": ("batch.zip", zip_data, "application/zip")},
        headers=_h(token),
    )
    assert resp.status_code == 200, resp.text
    assert {r["file"]: r["status"] for r in resp.json()["report"]} == {"BULK-HERO.jpg": "error", "BULK-HERO.png": "ok"}
    files = (await client.get(f"/items/{item_id}", headers=_h(token))).json().get("files") or []
    assert [(f["filename"], f.get("is_hero")) for f in files] == [("BULK-HERO.png", True)]
