# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""The slots a module may fill are exactly the slots Celerp reads.

Every read of the slot registry in Celerp and its bundled modules is found from
the source, and each slot read has its contract (slots.SLOT_NAMES and the
loader's entry rules). A name outside the contract is not a slot: a module
filling one changes nothing, and the loader says the name is unknown. The
accounting module's chart is not a slot at all; only the bundled module can
provide it.
"""
from __future__ import annotations

import ast
import functools
import sys
import uuid
from pathlib import Path

import pytest

from celerp.modules import loader, slots
from shipped_sources import CORE_ROOT, MODULE_ROOT, UI_ROOT

_ROOT = Path(__file__).resolve().parents[2]
# Readers that take slot names: the registry's own, and the page helpers that
# pass their first (visible_slot_contributions) or every (required_connectors)
# argument on to it.
_DIRECT = {"get", "get_slot", "fire_lifecycle"}
_INDIRECT = {"visible_slot_contributions": False, "required_connectors": True}
# The keyed slot reader reads the slot its constructor names (KeyedSlot("name", ...)).
_KEYED = ("celerp.modules.keyed_slot", "KeyedSlot", "celerp/modules/keyed_slot.py", "registry")
# The assistant's gate reads the slot a route names in this openapi_extra field
# (celerp.ai.tools._any_permission), so the route declaration is the read.
_ROUTE_SLOT_FIELD = "x-celerp-agent-any-permission"
_ROUTE_SLOT_READER = ("celerp/ai/tools.py", "_any_permission")


def _sources() -> list[Path]:
    files = [*(_ROOT / CORE_ROOT).rglob("*.py"), *(_ROOT / UI_ROOT).rglob("*.py"),
             *(_ROOT / MODULE_ROOT).glob("*/*/**/*.py")]
    return sorted(f for f in files if "tests" not in f.relative_to(_ROOT).parts
                  and f != _ROOT / "celerp" / "modules" / "slots.py")


def _constants(tree: ast.Module) -> dict[str, str]:
    """The names a source gives a string at its top level."""
    return {t.id: n.value.value for n in tree.body if isinstance(n, ast.Assign)
            and isinstance(n.value, ast.Constant) and isinstance(n.value.value, str)
            for t in n.targets if isinstance(t, ast.Name)}


@functools.cache
def _module_constants(module: str) -> dict[str, str]:
    """The string constants of celerp's source ``module``; none where it is not one file of the repo."""
    path = _ROOT / (module.replace(".", "/") + ".py")
    return _constants(ast.parse(path.read_text())) if path.is_file() else {}


def _named(arg: ast.expr, constants: dict[str, str], modules: dict[str, str]) -> str | None:
    """The slot name ``arg`` gives: a string, a constant of its source or of the source it is
    imported from (``NAME`` or ``module.NAME``); None where the source shows no name."""
    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
        return arg.value
    if isinstance(arg, ast.Name):
        return constants.get(arg.id)
    if isinstance(arg, ast.Attribute) and isinstance(arg.value, ast.Name):
        return _module_constants(modules.get(arg.value.id, "")).get(arg.attr)
    return None


def _slot_reads() -> tuple[dict[str, list[str]], list[str]]:
    """Slot name -> where it is read (a route naming one for the assistant's gate
    included), and every read whose name the source does not show (outside the
    indirect readers, which pass their caller's names on)."""
    reads: dict[str, list[str]] = {}
    unnamed: list[str] = []
    for path in _sources():
        tree = ast.parse(path.read_text())
        imports = [(n.module, a) for n in tree.body if isinstance(n, ast.ImportFrom) and n.module and not n.level
                   for a in n.names]
        modules = {a.asname or a.name: f"{module}.{a.name}" for module, a in imports}
        constants = {a.asname or a.name: _module_constants(module)[a.name] for module, a in imports
                     if a.name in _module_constants(module)} | _constants(tree)
        readers, registries = {}, set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module == "celerp.modules.slots":
                readers |= {(a.asname or a.name): False for a in node.names if a.name in _DIRECT}
            elif isinstance(node, ast.ImportFrom) and node.module == "celerp.modules":
                registries |= {a.asname or a.name for a in node.names if a.name == "slots"}
                readers |= {(a.asname or a.name): False for a in node.names if a.name == "get_slot"}
            elif isinstance(node, ast.ImportFrom) and node.module == _KEYED[0]:
                readers |= {(a.asname or a.name): False for a in node.names if a.name == _KEYED[1]}
            elif isinstance(node, ast.ImportFrom) and node.module == "ui.module_slots":
                readers |= {(a.asname or a.name): _INDIRECT[a.name]
                            for a in node.names if a.name in _INDIRECT}
            elif isinstance(node, ast.Import):
                registries |= {a.asname for a in node.names
                               if a.name == "celerp.modules.slots" and a.asname}
        helpers = {n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)
                   and ((n.name in _INDIRECT and path.name == "module_slots.py")
                        or (str(path.relative_to(_ROOT)), n.name) in (_ROUTE_SLOT_READER, _KEYED[2:]))}
        for node in ast.walk(tree):
            if isinstance(node, ast.Dict):
                for key, value in zip(node.keys, node.values):
                    if (isinstance(key, ast.Constant) and key.value == _ROUTE_SLOT_FIELD
                            and isinstance(value, ast.Constant) and isinstance(value.value, str)):
                        reads.setdefault(value.value, []).append(f"{path.relative_to(_ROOT)}:{node.lineno}")
        inside = {id(c) for h in helpers for c in ast.walk(h)}
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not node.args:
                continue
            fn = node.func
            if isinstance(fn, ast.Name) and fn.id in readers:
                every = readers[fn.id]
            elif (isinstance(fn, ast.Attribute) and fn.attr in _DIRECT
                    and isinstance(fn.value, ast.Name) and fn.value.id in registries):
                every = False
            else:
                continue
            where = f"{path.relative_to(_ROOT)}:{node.lineno}"
            for arg in node.args if every else node.args[:1]:
                if (name := _named(arg, constants, modules)) is not None:
                    reads.setdefault(name, []).append(where)
                elif id(node) not in inside:
                    unnamed.append(where)
    return reads, unnamed


def test_every_slot_celerp_reads_has_its_contract():
    reads, unnamed = _slot_reads()
    assert unnamed == []
    assert set(reads) <= slots.SLOT_NAMES, {s: reads[s] for s in set(reads) - slots.SLOT_NAMES}
    assert set(loader._SLOT_ENTRY_KEYS) == slots.SLOT_NAMES


def test_manufacturing_slots_are_public_with_their_keyword_contracts():
    assert {"inventory_in_production", "item_lineage_guard"} <= slots.SLOT_NAMES
    assert loader._HANDLER_KEYWORDS == {
        "inventory_in_production": ("session", "company_id"),
        "item_lineage_guard": ("session", "entry", "transition"),
        "doc_status_guard": ("session", "entry", "transition"),
        "demo_records": ("session", "company_id", "user_id"),
        "background_loop": (),
        "doc_asset_lines": ("session", "company_id", "user_id", "doc_id", "doc", "change"),
        "doc_posting_dependents": ("session", "company_id", "user_id", "doc_id", "relabel"),
        "label_source": ("session", "company_id", "ids"),
        "import_target": ("session", "company_id", "user_id", "rows", "as_at", "source", "body"),
        "turn_off_preflight": ("session", "company_id"),
        "record_names": ("session", "company_id", "settings", "role", "ids"),
        "periodic_operation": ("session", "company_id", "today", "budget"),
    }
    assert set(loader._HANDLER_KEYWORDS) <= set(loader._SLOT_VALIDATORS)
    assert all(loader._CALLABLE_SLOTS[s] == ("handler", True) for s in loader._HANDLER_KEYWORDS)


def test_document_asset_lines_slot_is_first_party():
    assert "doc_asset_lines" in slots.FIRST_PARTY_SLOTS
    assert loader._CALLABLE_SLOTS["doc_asset_lines"] == ("handler", True)


def test_document_posting_dependents_slot_is_first_party():
    assert "doc_posting_dependents" in slots.FIRST_PARTY_SLOTS
    assert loader._CALLABLE_SLOTS["doc_posting_dependents"] == ("handler", True)


def test_turn_off_preflight_slot_is_first_party():
    assert "turn_off_preflight" in slots.FIRST_PARTY_SLOTS
    assert loader._CALLABLE_SLOTS["turn_off_preflight"] == ("handler", True)


def test_books_currency_slot_is_first_party():
    assert "on_books_currency_set" in slots.FIRST_PARTY_SLOTS


@pytest.mark.parametrize("slot", sorted(slots.FIRST_PARTY_SLOTS))
def test_a_module_not_celerps_own_filling_a_first_party_slot_is_refused(slot, tmp_path):
    with pytest.raises(loader.ModuleLoadError, match="filled by Celerp's own modules only"):
        loader._check_slot_contracts(tmp_path, {slot: {"handler": "acme.hooks:handler"}}, first_party=False)


def test_celerps_accounting_module_fills_the_books_currency_slot():
    """Control: the bundled accounting module passes the same check as Celerp's own."""
    package = loader.BUNDLED_SOURCE_DIR / "celerp-accounting"
    manifest = loader.read_manifest(package)
    assert "on_books_currency_set" in manifest["slots"]
    assert loader.is_first_party(package)
    loader._check_slot_contracts(package, manifest["slots"], first_party=True)


def test_fixed_asset_rules_slot_is_open_to_every_module():
    assert "fixed_asset_rules" in slots.SLOT_NAMES and "fixed_asset_rules" not in slots.FIRST_PARTY_SLOTS
    # A rule is a class or plain function core calls without awaiting.
    assert loader._CALLABLE_SLOTS["fixed_asset_rules"] == ("handler", False)


def test_label_source_slot_is_open_to_every_module():
    assert "label_source" in slots.SLOT_NAMES and "label_source" not in slots.FIRST_PARTY_SLOTS
    # Labels awaits the handler for the rows it prints.
    assert loader._CALLABLE_SLOTS["label_source"] == ("handler", True)


def test_import_target_slot_is_open_to_every_module():
    assert "import_target" in slots.SLOT_NAMES and "import_target" not in slots.FIRST_PARTY_SLOTS
    # An import page sends the company to the module's own page, which it must name.
    assert loader._DESTINATION_KEYS["import_target"] == {"href": True}
    assert loader._CALLABLE_SLOTS["import_target"] == ("handler", True)


def test_the_chart_of_accounts_is_not_a_slot():
    assert not {"journal_accounts", "chart_accounts", "add_chart_account"} & slots.SLOT_NAMES


@pytest.fixture
def module_dir(tmp_path, monkeypatch):
    base = tmp_path / "modules"
    base.mkdir()
    monkeypatch.setenv("MODULE_DIR", str(base))
    before_path, before_mods = list(sys.path), set(sys.modules)
    slots.clear()
    yield base
    slots.clear()
    loader._loaded.clear()
    loader._load_errors.clear()
    sys.path[:] = before_path
    for key in set(sys.modules) - before_mods:
        sys.modules.pop(key, None)


def test_a_name_celerp_does_not_read_refuses_the_module(module_dir):
    """A slot Celerp never reads is a manifest mistake (a misspelt or retired
    name), so the module is refused with the reason rather than run with part
    of its manifest silently ignored."""
    name, inner = f"acme-{uuid.uuid4().hex[:8]}", f"acme_{uuid.uuid4().hex[:8]}"
    pkg = module_dir / name
    (pkg / inner).mkdir(parents=True)
    (pkg / inner / "__init__.py").write_text("")
    (pkg / inner / "books.py").write_text("async def lock(session, company_id, codes):\n    return {}\n")
    manifest = {"name": name, "version": "1.0.0", "slots": {
        "journal_accounts": {"handler": f"{inner}.books:lock"},
        "nav": [{"key": "acme", "label": "Acme", "href": "/acme"}]}}
    (pkg / "__init__.py").write_text(f"PLUGIN_MANIFEST = {manifest!r}\n")

    admission = loader.admit_modules(str(module_dir), {name})
    loader.load_all(str(module_dir), {name}, admission=admission)

    assert not loader.is_running(name)
    assert "unknown slot 'journal_accounts'" in admission.refused[name]
    assert slots.get("journal_accounts") == []
    assert slots.get("nav") == []
