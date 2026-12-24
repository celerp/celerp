# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Adding, renaming and deleting a managed contact tag shows what happened: a refusal reaches
the page's error banner with its reason, a vocabulary that could not be read is never written
back as empty, and a rename saves the renamed tag."""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fasthtml.common import to_xml

from ui import api_client
from ui.api_client import APIError
from ui.routes import settings_contacts as routes

VOCAB = [{"name": "VIP", "color": "#ffd700", "category": None}, {"name": "Wholesale", "color": None, "category": None}]


class Request:
    def __init__(self, data=None):
        self.state = SimpleNamespace()
        self._form = dict(data or {})

    async def form(self):
        return self._form


def _endpoints(monkeypatch, *, read, write):
    monkeypatch.setattr(routes, "_token", lambda request: "test-token")
    monkeypatch.setattr(api_client, "get_contact_tags_vocabulary", read)
    monkeypatch.setattr(api_client, "patch_contact_tags_vocabulary", write)
    app = FastAPI()
    routes.setup_routes(app)
    return {(m, r.path): r.endpoint for r in app.routes for m in getattr(r, "methods", ())}


def _calls(ends):
    add = ends[("POST", "/settings/contacts/tags")]
    edit = ends[("PATCH", "/settings/contacts/tags/{tag_name}")]
    delete = ends[("DELETE", "/settings/contacts/tags/{tag_name}")]
    return {
        "add": lambda: add(Request({"name": "New"})),
        "rename": lambda: edit(Request({"name": "Gold"}), "VIP"),
        "delete": lambda: delete(Request(), "VIP"),
    }


async def _vocab(token):
    return [dict(t) for t in VOCAB]


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["add", "rename", "delete"])
async def test_a_refused_tag_change_shows_its_reason(monkeypatch, action):
    async def refuse(token, tags):
        raise APIError(422, "Tag names must be unique.")
    response = await _calls(_endpoints(monkeypatch, read=_vocab, write=refuse))[action]()
    assert response.status_code == 422
    assert response.body.decode() == "Tag names must be unique."


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["add", "rename", "delete"])
async def test_a_vocabulary_that_could_not_be_read_is_never_written_back(monkeypatch, action):
    async def unreadable(token):
        raise APIError(503, "The server is busy. Try again.")
    written = []
    async def write(token, tags):
        written.append(tags)
    response = await _calls(_endpoints(monkeypatch, read=unreadable, write=write))[action]()
    assert written == []
    assert response.status_code == 503
    assert response.body.decode() == "The server is busy. Try again."


@pytest.mark.asyncio
async def test_a_rename_saves_the_renamed_tag(monkeypatch):
    written = []
    async def write(token, tags):
        written.append(tags)
    response = await _calls(_endpoints(monkeypatch, read=_vocab, write=write))["rename"]()
    assert [t["name"] for t in written[0]] == ["Gold", "Wholesale"]
    assert "Gold" in to_xml(response)
