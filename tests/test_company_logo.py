# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""A company's own logo: uploaded, replaced and removed by those who may edit the company, read
only inside that company, and shown beside the Celerp logo with the company's name."""
from __future__ import annotations

import io
import uuid

import pytest
from bs4 import BeautifulSoup
from PIL import Image

from celerp.services.attachments import company_attachment_dir
from test_helpers import invite_user
from ui import api_client

pytestmark = pytest.mark.asyncio

_LOGO = "/companies/me/logo"


def picture(width: int = 120, height: int = 80, fmt: str = "PNG") -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (width, height), (20, 120, 80)).save(out, fmt)
    return out.getvalue()


def _file(content: bytes, name: str = "logo.png", mime: str = "image/png") -> dict:
    return {"file": (name, content, mime)}


async def _stored(api) -> set[str]:
    company = (await api.get("/companies/me")).json()
    folder = company_attachment_dir(company["id"])
    return {p.name for p in folder.iterdir()} if folder.is_dir() else set()


@pytest.mark.parametrize("fmt, name, mime", [("PNG", "a.png", "image/png"), ("JPEG", "a.jpg", "image/jpeg"),
                                             ("WEBP", "a.webp", "image/webp")])
async def test_a_logo_is_stored_read_back_and_kept_in_the_settings(owner_ui, fmt, name, mime):
    api, content = owner_ui.api, picture(fmt=fmt)
    r = await api.post(_LOGO, files=_file(content, name, mime))
    assert r.status_code == 200, r.text
    logo = (await api.get("/companies/me")).json()["settings"]["logo"]
    assert logo == r.json()["logo"] and logo["mime"] == mime
    got = await api.get(_LOGO)
    assert got.status_code == 200 and got.content == content
    assert got.headers["content-type"] == mime and got.headers["x-content-type-options"] == "nosniff"


@pytest.mark.parametrize("content, name, mime", [
    (b"<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>", "logo.svg", "image/svg+xml"),
    (b"<svg xmlns='http://www.w3.org/2000/svg'/>", "logo.png", "image/png"),  # named as a picture
    (b"%PDF-1.4 %%EOF", "logo.pdf", "application/pdf"),
    (picture(fmt="GIF"), "logo.gif", "image/gif"),
    (b"\x89PNG\r\n\x1a\nnot really", "logo.png", "image/png"),
    (b"", "logo.png", "image/png"),
    (picture(5000, 5000), "logo.png", "image/png"),  # small to send, large to open
])
async def test_anything_but_a_png_jpg_or_webp_picture_is_refused(owner_ui, content, name, mime):
    r = await owner_ui.api.post(_LOGO, files=_file(content, name, mime))
    assert r.status_code == 422, r.text
    assert "PNG" in r.text and "WebP" in r.text
    assert "logo" not in (await owner_ui.api.get("/companies/me")).json()["settings"]
    assert not await _stored(owner_ui.api)


async def test_a_logo_over_two_megabytes_is_refused(owner_ui):
    r = await owner_ui.api.post(_LOGO, files=_file(picture() + b"\0" * (2 * 1024 * 1024)))
    assert r.status_code == 413 and "2 MB" in r.text
    assert (await owner_ui.api.get(_LOGO)).status_code == 404


async def test_replacing_and_removing_leave_no_old_file_behind(owner_ui):
    api = owner_ui.api
    await api.post(_LOGO, files=_file(picture()))
    first = await _stored(api)
    assert (await api.post(_LOGO, files=_file(picture(300, 100)))).status_code == 200
    second = await _stored(api)
    assert first and second and not first & second
    r = await api.delete(_LOGO)
    assert r.status_code == 200, r.text
    assert not await _stored(api) and (await api.get(_LOGO)).status_code == 404
    assert "logo" not in (await api.get("/companies/me")).json()["settings"]
    assert (await api.delete(_LOGO)).status_code == 200  # nothing left to remove is no error


async def test_the_general_settings_route_never_sets_a_logo(owner_ui):
    r = await owner_ui.api.patch("/companies/me", json={"settings": {"logo": {"url": "/static/attachments/x/y.png"}}})
    assert r.status_code == 422 and "/companies/me/logo" in r.text


async def test_only_those_who_may_edit_the_company_change_its_logo(client, session, owner_ui):
    owner = {"Authorization": owner_ui.api.headers["Authorization"]}
    assert (await client.post(_LOGO, headers=owner, files=_file(picture()))).status_code == 200
    token = await invite_user(client, session, owner, "logo-viewer@example.com", "viewer")
    viewer = {"Authorization": f"Bearer {token}"}
    assert (await client.post(_LOGO, headers=viewer, files=_file(picture(50, 50)))).status_code == 403
    assert (await client.delete(_LOGO, headers=viewer)).status_code == 403
    assert (await client.get(_LOGO, headers=viewer)).content == picture()  # everyone in it sees it


async def test_another_company_and_a_signed_out_reader_never_get_it(client, owner_ui):
    await owner_ui.api.post(_LOGO, files=_file(picture()))
    url = (await owner_ui.api.get("/companies/me")).json()["settings"]["logo"]["url"]
    r = await client.post("/auth/register", json={"company_name": "Nosy Co", "email": f"nosy-{uuid.uuid4().hex[:6]}@test.example",
                                                  "name": "N", "password": "pwvalid1"})
    if r.status_code != 200:  # one installation, one owner: a second company of the same one
        r = await client.post("/companies", json={"name": "Nosy Co"}, headers={"Authorization": owner_ui.api.headers["Authorization"]})
    assert r.status_code == 200, r.text
    other = {"Authorization": f"Bearer {r.json()['access_token']}"}
    assert (await client.get(_LOGO, headers=other)).status_code == 404
    assert (await client.get(url, headers=other)).status_code == 404
    client.cookies.clear()
    assert (await client.get(_LOGO)).status_code == 401


# ── The pages ─────────────────────────────────────────────────────────────────

def _header(html: str):
    return BeautifulSoup(html, "html.parser").select_one(".sidebar .sidebar-logo-wrap")


async def test_the_header_is_unchanged_without_a_logo_and_gains_one_with_it(owner_ui):
    bare = _header((await owner_ui.get("/dashboard")).text)
    assert [i["class"] for i in bare.select("img")] == [["sidebar-logo"]]
    await owner_ui.api.post(_LOGO, files=_file(picture()))
    for path in ("/dashboard", "/inventory", "/help"):
        header = _header((await owner_ui.get(path)).text)
        celerp, company = header.select("img")
        assert celerp == bare.select_one("img") and company["alt"] == "Owner UI Co", path
    served = await owner_ui.get(company["src"])
    assert served.content == picture() and "private" in served.headers["cache-control"]
    stale = await owner_ui.get("/company-logo/of-another-company.png")
    assert stale.headers["cache-control"] == "no-store"  # never kept under another logo's address
    await owner_ui.api.delete(_LOGO)
    assert str(_header((await owner_ui.get("/dashboard")).text)) == str(bare)


async def test_the_card_uploads_replaces_and_removes_with_the_header_following(owner_ui, monkeypatch):
    monkeypatch.setattr(api_client, "_bulk_api_client", api_client._api_client)  # owner_ui joins only this one
    page = BeautifulSoup((await owner_ui.get("/finance/company-details")).text, "html.parser")
    card = page.select_one("#company-logo-card")
    assert card.select_one("img") is None and "2 MB" in card.get_text()
    assert card.select_one("label").get_text(strip=True) == "Upload"
    assert card.select_one("input[type=file]")["accept"] == "image/png,image/jpeg,image/webp"
    r = await owner_ui.post("/finance/company-logo", files=_file(picture()))
    reply = BeautifulSoup(r.text, "html.parser")
    assert r.status_code == 200 and reply.select_one("#company-logo-card img")["alt"] == "Owner UI Co"
    assert reply.select_one("#company-logo-card label").get_text(strip=True) == "Replace"
    assert len(reply.select(".sidebar-logo-wrap[hx-swap-oob] img")) == 2
    refused = await owner_ui.post("/finance/company-logo", files=_file(b"<svg/>", "x.svg", "image/svg+xml"))
    reply = BeautifulSoup(refused.text, "html.parser")
    assert "PNG" in reply.select_one("#company-logo-card [role=alert]").get_text()
    assert reply.select_one("#company-logo-card img") is not None  # the logo in use stays
    r = await owner_ui.delete("/finance/company-logo")
    reply = BeautifulSoup(r.text, "html.parser")
    assert reply.select_one("#company-logo-card img") is None
    assert len(reply.select(".sidebar-logo-wrap[hx-swap-oob] img")) == 1
