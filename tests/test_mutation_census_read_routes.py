# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1

"""A read route no test requests is judged from its source: the census fails it when its
handler reaches a write through any number of calls, a mutating API request from the UI
included, unless the write is made only through a function READ_SAFE names or a function a
READ_ROUTE_WRITES note lets that route write through. READ_SAFE admits a function only while
every database write it reaches lands in an INFRASTRUCTURE table."""

from __future__ import annotations

import ast
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import mutation_census  # noqa: E402
import mutation_observer  # noqa: E402

CLIENT = '''\
async def create_list(token, data):
    async with _client(token) as c:
        return await c.post("/lists", json=data)


async def items_metadata(token, ids):
    async with _client(token) as c:
        return await c.post("/items/metadata", json={"ids": ids})
'''

ROUTES = '''\
import ui.api_client as api


def setup_routes(app):
    @app.get("/lists/new")
    async def lists_new(request):
        await _open(request)

    async def _open(request):
        await api.create_list("t", {})

    @app.get("/docs/{id}")
    async def doc(request, id):
        await api.items_metadata("t", [id])
'''


def _scan(tmp_path, monkeypatch, safe=()):
    (tmp_path / "ui" / "routes").mkdir(parents=True)
    (tmp_path / "ui" / "api_client.py").write_text(CLIENT)
    (tmp_path / "ui" / "routes" / "x.py").write_text(ROUTES)
    monkeypatch.setattr(mutation_census.static_calls, "ROOT", str(tmp_path))
    monkeypatch.setattr(mutation_census, "READ_SAFE", dict.fromkeys(safe, "reads"))
    rows = {("FastHTML", "GET", "/lists/new"): {"source": "ui/routes/x.py:5"},
            ("FastHTML", "GET", "/docs/{id}"): {"source": "ui/routes/x.py:12"}}
    found = mutation_census.routes_that_write(rows, mutation_census.static_calls.Graph())
    return {path: [mutation_census.static_calls.describe(c) for c in chains] for (_, _, path), chains in found.items()}


def test_a_read_route_reaching_a_mutating_request_through_a_helper_is_found(tmp_path, monkeypatch):
    found = _scan(tmp_path, monkeypatch)
    assert found["/lists/new"] == ["lists_new:7 _open -> _open:10 create_list -> create_list:3 api POST"]
    assert found["/docs/{id}"] == ["doc:14 items_metadata -> items_metadata:8 api POST"]


def test_a_write_made_only_through_a_read_safe_function_is_not_found(tmp_path, monkeypatch):
    assert list(_scan(tmp_path, monkeypatch, safe=["ui.api_client.items_metadata"])) == ["/lists/new"]


def _noted(monkeypatch, route):
    notes = mutation_census.mutation_read_notes
    monkeypatch.setattr(notes, "READ_ROUTE_WRITES", {("items", "UPDATE"): notes.ReadNote(
        ("seen_at",), ("ui/api_client.py items_metadata",), "a note of the read", route=route)})


def test_a_write_made_only_through_a_read_note_site_for_the_route_is_not_found(tmp_path, monkeypatch):
    _noted(monkeypatch, "GET /docs/{id}")
    assert list(_scan(tmp_path, monkeypatch)) == ["/lists/new"]


def test_a_read_note_scoped_to_another_route_does_not_cover_the_site(tmp_path, monkeypatch):
    _noted(monkeypatch, "GET /other")
    assert sorted(_scan(tmp_path, monkeypatch)) == ["/docs/{id}", "/lists/new"]


# READ_SAFE admits a function only while every database write it reaches lands in a table
# mutation_observer.INFRASTRUCTURE names: data that is no company's. A mutating API request
# is judged at the API route, which the census holds itself; a lock writes no data, and a
# commit writes no table of its own: each statement it commits is judged where it is made,
# in the function here or in a caller the route scan still holds.
_STATEMENTS = {"insert", "update", "delete"}
_ROW_WRITES = {"add", "merge", "delete"}


def _table(graph, held: str | None) -> str | None:
    """The table of a mapped class the source defines, from "type <key>" or "row <key>"."""
    key = (held or "").partition(" ")[2] if (held or "").startswith(("type ", "row ")) else None
    info = graph.classes.get(key) if key else None
    for stmt in info["node"].body if info else ():
        if isinstance(stmt, ast.Assign) and any(getattr(t, "id", None) == "__tablename__" for t in stmt.targets) \
                and isinstance(stmt.value, ast.Constant):
            return stmt.value.value
    return None


def _written_tables(graph, key: str, line: int) -> set[str | None]:
    """The tables the write calls of *key* on *line* write; None for one the source does not name."""
    fn, found = graph.functions[key], set()
    for node in ast.walk(fn.node):
        if isinstance(node, ast.Call) and node.lineno == line \
                and (graph.effect(node, fn, fn.module) or "").startswith("write "):
            named = {_table(graph, graph.kind(sub.args[0], fn, fn.module)) for sub in ast.walk(node)
                     if isinstance(sub, ast.Call) and sub.args and mutation_census._called(sub)
                     in (_ROW_WRITES if sub is node else _STATEMENTS)}
            found |= named - {None} or {None}
    return found


def writes_outside_infrastructure(graph, keys) -> list[str]:
    """Each database write the functions *keys* reach outside an INFRASTRUCTURE table."""
    return [f"{mutation_census.static_calls.describe(chain)} -> {table}"
            for chain in graph.doing(list(keys), lambda what: what.startswith("write "))
            for table in sorted(_written_tables(graph, *chain[-1][:2]), key=str)
            if table not in mutation_observer.INFRASTRUCTURE]


MODELS = '''\
from sqlalchemy import update
from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"


class Item(Base):
    __tablename__ = "items"


async def rehash(session):
    await session.execute(update(User).values(auth_hash="x"))


async def reprice(session):
    await session.execute(update(Item).values(price=1))


async def keep(session):
    session.add(Item())
    await session.commit()


async def rehash_and_commit(session):
    await rehash(session)
    await session.commit()
'''


def test_a_read_safe_function_writing_company_data_is_found(tmp_path, monkeypatch):
    (tmp_path / "celerp").mkdir()
    (tmp_path / "celerp" / "m.py").write_text(MODELS)
    monkeypatch.setattr(mutation_census.static_calls, "ROOT", str(tmp_path))
    graph = mutation_census.static_calls.Graph()
    assert writes_outside_infrastructure(graph, ["celerp.m.rehash", "celerp.m.rehash_and_commit"]) == []
    assert writes_outside_infrastructure(graph, ["celerp.m.reprice", "celerp.m.keep"]) == [
        "reprice:22 write update -> items", "keep:26 add -> items"]


@pytest.mark.timeout(600)  # reads the whole source into one call graph: about 35 s alone, 2 to 4 minutes under coverage on a busy runner
def test_every_read_safe_function_writes_only_infrastructure_tables():
    graph = mutation_census.static_calls.Graph()
    assert set(mutation_census.READ_SAFE) <= set(graph.functions)
    assert writes_outside_infrastructure(graph, mutation_census.READ_SAFE) == []
