# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""A slot entry carries what the page or service reading it needs, in the type
it reads it as, and a module whose entry does not is refused before any of its
code runs.

Each rule comes from the code that reads the slot: the sidebar sorts nav by
"order" and groups it by "group", the inventory page offers catalog channels by
"id" and send-to targets by "doc_type", the category defaults are read as a
list of field definitions, and so on.
"""
from __future__ import annotations

import ast
import sys
import uuid
from pathlib import Path

import pytest

from celerp.modules import loader, slots

_CODE = {
    "hooks.py": "async def hook(*a):\n    return None\nasync def loop():\n    return None\n",
    "search.py": "async def find(*a):\n    return {'items': []}\n",
    "render.py": "def render(doc):\n    return None\n",
    "rules.py": "class Rate:\n    key = 'acme_rate'\ndef check(scheme, number):\n    return None\n",
    "events.py": "def handle(state, event_type, data):\n    return state\n",
    "lineage.py": (
        "async def guard(*, session, entry, transition):\n    return None\n"
        "async def in_production(session, company_id):\n    return 0\n"
        "def sync_guard(*, session, entry, transition):\n    return None\n"
        "async def short_guard(*, session, entry):\n    return None\n"
        "async def loose_guard(*, session, entry, transition, **more):\n    return None\n"
        "async def positional_guard(session, entry, transition, /):\n    return None\n"
        "async def misnamed_in_production(*, db, company_id):\n    return 0\n"
        "async def extra_in_production(*, session, company_id, when=None):\n    return 0\n"
        "async def demo(*, session, company_id, user_id):\n    return None\n"
        "async def asset_lines(*, session, company_id, user_id, doc_id, doc, change):\n    return None\n"
        "async def dependents(*, session, company_id, user_id, doc_id, relabel):\n    return None\n"
        "async def periodic(*, session, company_id, today, budget):\n    return None\n"
        "async def label_rows(*, session, company_id, ids):\n    return []\n"
        "async def loose_label_rows(*, session, company_id):\n    return []\n"
        "async def import_rows(*, session, company_id, user_id, rows, as_at, source, body):\n    return {}\n"
        "async def short_import_rows(*, session, company_id, user_id, rows, as_at, source):\n    return {}\n"
        "async def preflight(*, session, company_id):\n    return {'blocking': [], 'listed': []}\n"
        "async def loose_preflight(*, session):\n    return {}\n"
        "async def record_names(*, session, company_id, settings, role, ids):\n    return {}\n"
    ),
}

# One correct entry for every slot. "{inner}" names the module's own package.
_VALID = {
    "nav": [{"key": "acme", "label": "Acme", "href": "/acme", "order": 40.5, "group": None},
            {"key": "acme-more", "label_key": "nav.acme", "href": "/acme/more", "order": 41,
             "group": "Acme", "help": "acme.more", "settings_href": "/settings/acme",
             "settings_help": "acme.settings"},
            {"key": "acme-mine", "label": "Mine", "href": "/acme/mine", "order": 42,
             "probe_href": "/acme/mine/nav"}],
    "search_provider": {"handler": "{inner}.search:find", "result_key": "items",
                        "permission": "view_inventory"},
    "bulk_action": [{"label": "Go", "form_action": "/acme/go", "action_type": "navigate",
                     "requires_connector": ""}],
    "item_action": [{"label": "Open", "href_template": "/acme/{entity_id}"}],
    "doc_detail_actions": [{"render": "{inner}.render:render"}],
    "doc_detail_badges": [{"render": "{inner}.render:render"}],
    "category_schema": [{"category": "Rings", "fields": [
        {"key": "size", "label": "Size", "type": "select", "options": ["5", "6"]}]}],
    "on_company_created": [{"handler": "{inner}.hooks:hook"}],
    "on_company_restored": [{"handler": "{inner}.hooks:hook"}],
    "on_company_module_enabled": [{"handler": "{inner}.hooks:hook"}],
    "on_modules_ready": [{"handler": "{inner}.hooks:hook"}],
    "on_books_currency_set": [{"handler": "{inner}.hooks:hook"}],
    "send_to_targets": [{"label": "Quote", "doc_type": "quotation", "statuses": ["in_stock"]}],
    "catalog_channel": [{"id": "shop", "label": "Shop", "marker": "S", "can_create": True,
                         "write_permission": "edit_inventory", "requires_connector": "shop"}],
    "projection_handler": [{"prefix": "acme.", "handler": "{inner}.events:handle",
                            "permission": "view_inventory"}],
    "pricing_action": [{"label": "Set", "href_template": "/acme/{entity_id}/{price_list}",
                        "show_on": ["sell"]}],
    "doc_finalize_hook": [{"handler": "{inner}.hooks:hook"}],
    "statutory_outcome": [{"handler": "{inner}.hooks:hook"}],
    "on_doc_payment": [{"handler": "{inner}.hooks:hook"}],
    "item_lineage_guard": [{"handler": "{inner}.lineage:guard"}],
    "doc_status_guard": [{"handler": "{inner}.lineage:guard"}],
    "inventory_in_production": [{"handler": "{inner}.lineage:in_production"}],
    "demo_records": [{"handler": "{inner}.lineage:demo"}],
    "background_loop": [{"handler": "{inner}.hooks:loop"}],
    "periodic_operation": [{"handler": "{inner}.lineage:periodic", "module": "acme"}],
    "doc_asset_lines": [{"handler": "{inner}.lineage:asset_lines"}],
    "doc_posting_dependents": [{"handler": "{inner}.lineage:dependents"}],
    "fixed_asset_rules": [{"kind": "method", "key": "acme_rate", "handler": "{inner}.rules:Rate"}],
    "tax_compliance": [{"kind": "id_validator", "key": "acme-tin", "handler": "{inner}.rules:check"}],
    "label_source": [{"entity_type": "acme_box", "handler": "{inner}.lineage:label_rows",
                      "permission": "view_inventory", "label_key": "nav.acme", "keys": ["number", "name"],
                      "preset": {"name": "Box tag", "width_mm": 50, "height_mm": 25,
                                 "fields": [{"key": "number", "type": "text"}]}}],
    "import_target": [{"kind": "acme_register", "handler": "{inner}.lineage:import_rows",
                       "href": "/acme/import"}],
    "turn_off_preflight": [{"handler": "{inner}.lineage:preflight"}],
    "record_names": [{"handler": "{inner}.lineage:record_names"}],
}

# (slot, the entry's wrong key and value, the text the refusal names).
_WRONG = [
    ("nav", {"order": "1"}, "order"),
    ("nav", {"order": True}, "order"),
    ("nav", {"order": None}, "order"),
    ("nav", {"key": ["acme"]}, "key"),
    ("nav", {"key": 7}, "key"),
    ("nav", {"group": {"a": 1}}, "group"),
    ("nav", {"group": 3}, "group"),
    ("nav", {"help": ["acme.more"]}, "help"),
    ("nav", {"settings_help": 7}, "settings_help"),
    ("nav", {"label": 5}, "label"),
    ("nav", {"label_key": ["nav.acme"]}, "label_key"),
    ("bulk_action", {"action_type": "navgate"}, "action_type"),
    ("bulk_action", {"requires_connector": ["shop"]}, "requires_connector"),
    ("bulk_action", {"requires_connector": 0}, "requires_connector"),
    ("catalog_channel", {"requires_connector": False}, "requires_connector"),
    ("bulk_action", {"label": {"en": "Go"}}, "label"),
    ("send_to_targets", {"doc_type": None}, "doc_type"),
    ("send_to_targets", {"doc_type": ""}, "doc_type"),
    ("send_to_targets", {"doc_type": 3}, "doc_type"),
    ("catalog_channel", {"id": None}, "id"),
    ("catalog_channel", {"id": 7}, "id"),
    ("catalog_channel", {"marker": 1}, "marker"),
    ("catalog_channel", {"can_create": "yes"}, "can_create"),
    ("category_schema", {"category": None}, "category"),
    ("category_schema", {"category": ["Rings"]}, "category"),
    ("category_schema", {"fields": None}, "fields"),
    ("category_schema", {"fields": {"key": "size"}}, "fields"),
    ("category_schema", {"fields": ["size"]}, "fields"),
    ("category_schema", {"fields": [{"label": "Size"}]}, "fields"),
    ("category_schema", {"fields": [{"key": 3}]}, "fields"),
    ("category_schema", {"fields": [{"key": "size", "options": "5,6"}]}, "fields"),
    ("item_action", {"label": 3}, "label"),
    ("pricing_action", {"show_on": [{}]}, "show_on"),
    ("pricing_action", {"show_on": [["sell"]]}, "show_on"),
    ("projection_handler", {"prefix": 1}, "prefix"),
    ("doc_detail_actions", {"render": None}, "module.path:function"),
    ("on_doc_payment", {"handler": 5}, "module.path:function"),
    ("fixed_asset_rules", {"kind": 3}, "kind"),
    ("fixed_asset_rules", {"key": ""}, "key"),
    ("tax_compliance", {"kind": 3}, "kind"),
    ("tax_compliance", {"key": ""}, "key"),
    ("nav", {"probe_href": "https://elsewhere.example/nav"}, "probe_href"),
    ("label_source", {"entity_type": ""}, "entity_type"),
    ("label_source", {"keys": "number"}, "keys"),
    ("label_source", {"preset": None}, "preset"),
    ("label_source", {"handler": "{inner}.lineage:loose_label_rows"}, "session, company_id, ids"),
    ("import_target", {"kind": ""}, "kind"),
    ("import_target", {"href": "https://elsewhere.example/import"}, "href"),
    ("import_target", {"handler": "{inner}.lineage:short_import_rows"},
     "session, company_id, user_id, rows, as_at, source, body"),
    ("turn_off_preflight", {"handler": "{inner}.lineage:loose_preflight"}, "session, company_id"),
    ("record_names", {"handler": "{inner}.lineage:label_rows"}, "session, company_id, settings, role, ids"),
    ("periodic_operation", {"module": 3}, "module"),
    ("periodic_operation", {"handler": "{inner}.lineage:loose_preflight"}, "session, company_id, today, budget"),
    ("item_lineage_guard", {"handler": "{inner}.lineage:sync_guard"}, "must be async"),
    ("item_lineage_guard", {"handler": "{inner}.lineage:short_guard"}, "session, entry, transition"),
    ("item_lineage_guard", {"handler": "{inner}.lineage:loose_guard"}, "session, entry, transition"),
    ("item_lineage_guard", {"handler": "{inner}.lineage:positional_guard"}, "session, entry, transition"),
    ("inventory_in_production", {"handler": "{inner}.lineage:misnamed_in_production"}, "session, company_id"),
    ("inventory_in_production", {"handler": "{inner}.lineage:extra_in_production"}, "session, company_id"),
]


@pytest.fixture
def module_dir(tmp_path, monkeypatch):
    base = tmp_path / "modules"
    base.mkdir()
    monkeypatch.setenv("MODULE_DIR", str(base))
    # A module filling a first-party slot stands in for one of Celerp's own (the
    # first-party rule itself: test_admission).
    monkeypatch.setattr(loader, "_first_party_lock", lambda: {
        p.name: loader.module_content_digest(p) for p in base.iterdir()
        if set(loader.read_manifest(p).get("slots") or {}) & slots.FIRST_PARTY_SLOTS})
    # Not one of the listed defaults, so a bad entry is refused rather than stopping startup.
    monkeypatch.setattr(loader, "first_party_names", lambda: frozenset())
    before_path, before_mods = list(sys.path), dict(sys.modules)
    slots.clear()
    yield base
    slots.clear()
    loader._loaded.clear()
    loader._load_errors.clear()
    sys.path[:] = before_path
    for key in set(sys.modules) - set(before_mods):
        sys.modules.pop(key, None)


def _write(base: Path, slots_manifest: dict) -> str:
    name, inner = f"acme-{uuid.uuid4().hex[:8]}", f"acme_{uuid.uuid4().hex[:8]}"
    manifest = {"name": name, "version": "1.0.0",
                "slots": ast.literal_eval(repr(slots_manifest).replace("{inner}", inner))}
    pkg = base / name
    (pkg / inner).mkdir(parents=True)
    (pkg / "__init__.py").write_text(f"PLUGIN_MANIFEST = {manifest!r}\n")
    (pkg / inner / "__init__.py").write_text("")
    for rel, body in _CODE.items():
        (pkg / inner / rel).write_text(body)
    return name


def test_every_slot_has_its_entry_rules():
    assert set(loader._SLOT_ENTRY_KEYS) == slots.SLOT_NAMES
    assert set(_VALID) == slots.SLOT_NAMES


def test_module_filling_every_slot_correctly_loads(module_dir):
    name = _write(module_dir, _VALID)

    admission = loader.admit_modules(str(module_dir), {name})
    assert admission.refused == {}
    loader.load_all(str(module_dir), {name}, admission=admission)
    assert loader.is_running(name), loader.load_errors()


@pytest.mark.parametrize("slot,wrong,reason", _WRONG,
                         ids=[f"{s}-{next(iter(w))}={next(iter(w.values()))!r}" for s, w, _ in _WRONG])
def test_entry_a_slot_cannot_read_is_refused_before_module_code_runs(module_dir, slot, wrong, reason):
    contribution = _VALID[slot]
    if isinstance(contribution, list):
        contribution = [{**contribution[0], **wrong}]
    else:
        contribution = {**contribution, **wrong}
    name = _write(module_dir, {slot: contribution})

    admission = loader.admit_modules(str(module_dir), {name})

    assert admission.admitted == []
    assert reason in admission.refused[name], admission.refused


@pytest.mark.parametrize("slot,shown,wrapped", [
    ("item_lineage_guard", "async def handler(session, entry, transition):\n    return None\n",
     "async def target(session, entry):\n    return None\n"),
    ("inventory_in_production", "async def handler(session, company_id):\n    return 0\n",
     "async def target(*, session):\n    return 0\n"),
])
def test_handler_whose_signature_only_loading_shows_is_refused_at_load(module_dir, slot, shown, wrapped,
                                                                    files_unchecked):
    """Admission read the right signature, but the source changed before load
    to rebind the name; loading refuses the wrong one before it is
    registered."""
    name = _write(module_dir, {slot: [{"handler": "{inner}.wrapped:handler"}]})
    inner = next(p.name for p in (module_dir / name).iterdir() if p.is_dir())
    wrapped_file = module_dir / name / inner / "wrapped.py"
    wrapped_file.write_text(shown)

    admission = loader.admit_modules(str(module_dir), {name})
    assert admission.refused == {}
    wrapped_file.write_text(shown + wrapped + "handler = target\n")
    if slot in slots.FIRST_PARTY_SLOTS:
        # Celerp's own module failing to load stops startup.
        with pytest.raises(loader.ModuleLoadError, match="keyword arguments"):
            loader.load_all(str(module_dir), {name}, admission=admission)
    else:
        loader.load_all(str(module_dir), {name}, admission=admission)
        assert "keyword arguments" in loader.load_errors()[name]

    assert not loader.is_running(name)
    assert slots.get(slot) == []
