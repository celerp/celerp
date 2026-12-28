# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""celerp.services.vertical_presets: locating the preset library through the module
loader, and the pure merge/reconcile rules business type and Apply preset share."""
from __future__ import annotations

import json
import shutil
import uuid
from pathlib import Path
from unittest.mock import patch

import pytest

from celerp.modules import loader
from celerp.services import vertical_presets as vp


def _library(tmp_path, presets=(), categories=()):
    for kind, rows in (("presets", presets), ("categories", categories)):
        d = tmp_path / kind
        d.mkdir()
        for row in rows:
            (d / f"{row['name']}.json").write_text(json.dumps(row))
    return patch.object(vp, "_data_dir", return_value=tmp_path)


def test_library_resolves_through_module_loader_when_not_enabled():
    """The shipped catalog is found whether or not celerp-verticals is enabled."""
    names = {p["name"] for p in vp.list_presets()}
    assert {"gemstones", "agricultural", "blank"} <= names
    assert vp.load_category("diamond") is not None


@pytest.mark.parametrize("user_folder", ["García Ana", "García, Ana"])
def test_the_shipped_catalog_is_found_under_any_user_folder(tmp_path, monkeypatch, user_folder):
    """The desktop app's folders, as it names them to the servers: the modules it copied
    into the person's data folder and the ones it was installed with. A comma in the path
    does not end it, also when the part before the comma is another person's folder."""
    (tmp_path / "García").mkdir()
    seeded = tmp_path / user_folder / "celerp-data" / "modules"
    installed = tmp_path / user_folder / "resources" / "app" / "default_modules"
    shipped = Path(loader.BUNDLED_SOURCE_DIR) / "celerp-verticals"
    for modules in (seeded, installed):
        shutil.copytree(shipped, modules / "celerp-verticals")
    monkeypatch.setenv("MODULE_DIR", str(seeded))
    monkeypatch.setenv("CELERP_TRUSTED_MODULE_DIRS", str(installed))
    # Only what the two lists name: the checkout's own copy would hide a list read wrong.
    monkeypatch.setattr(loader, "BUNDLED_SOURCE_DIR", tmp_path / "none")
    monkeypatch.setattr(loader, "_BUNDLED_MODULES_DIRS", loader._resolve_bundled_dirs())
    assert vp._data_dir() == seeded / "celerp-verticals" / "celerp_verticals"
    assert "retail" in {p["name"] for p in vp.list_presets()}
    assert loader.is_bundled_dir(installed)


def test_presets_enable_fixed_assets():
    """Every preset that keeps books keeps a fixed asset register beside them."""
    presets = [json.loads(f.read_text()) for f in sorted((vp._data_dir() / "presets").glob("*.json"))]
    books = [p for p in presets if "celerp-accounting" in p.get("modules", [])]
    assert len(books) == 20
    assert [p["name"] for p in books if "celerp-fixed-assets" not in p["modules"]] == []


def test_missing_package_gives_empty_catalog():
    with patch.object(vp, "_data_dir", return_value=None):
        assert vp.list_presets() == []
        assert vp.load_preset("gemstones") is None


def test_hidden_presets_only_on_request():
    assert vp.load_preset("property_rental") is None
    assert vp.load_preset("property_rental", allow_hidden=True) is not None
    assert "property_rental" not in {p["name"] for p in vp.list_presets()}


def test_saas_is_offered():
    assert "saas" in {p["name"] for p in vp.list_presets()}
    assert "celerp-subscriptions" in vp.load_preset("saas")["modules"]


def test_unreadable_and_nameless_files_skipped(tmp_path):
    with _library(tmp_path, presets=[{"name": "ok"}]):
        (tmp_path / "presets" / "bad.json").write_text("{nope")
        (tmp_path / "presets" / "anon.json").write_text(json.dumps({"display_name": "x"}))
        assert [p["name"] for p in vp.list_presets()] == ["ok"]


def test_merge_adds_missing_and_keeps_existing(tmp_path):
    cats = [{"name": "a", "display_name": "A", "fields": [{"key": "x"}]},
            {"name": "b", "display_name": "B", "fields": [{"key": "y"}], "default_sell_by": "carat"}]
    with _library(tmp_path, categories=cats):
        settings = {"category_schemas": {"a": [{"key": "mine"}]}, "category_display_names": {"a": "Mine"},
                    "units": [{"name": "piece", "label": "Piece", "decimals": 0, "unit_type": "pieces"}]}
        out, added = vp.merge_missing_preset_categories(settings, {"name": "p", "categories": ["a", "b", "zz"]})
    assert out["category_schemas"]["a"] == [{"key": "mine"}]
    assert out["category_display_names"]["a"] == "Mine"
    assert out["category_schemas"]["b"] == [{"key": "y"}]
    assert added == ["b"], "only the category added now is named"
    assert any(u["name"] == "carat" for u in out["units"])
    assert settings["category_schemas"] == {"a": [{"key": "mine"}]}, "input is not mutated"


def test_reconcile_moves_only_system_owned_values():
    prev = {"company_settings": {"inventory_method": "fefo", "kept": 1}}
    target = {"company_settings": {"kept": 2, "new_key": "n"}}
    out = vp.reconcile_preset_settings({"inventory_method": "fefo", "kept": 5}, prev, target)
    assert "inventory_method" not in out
    assert out["kept"] == 5, "a user-changed value is kept"
    assert out["new_key"] == "n"


@pytest.mark.asyncio
async def test_item_create_applies_category_unit_defaults(client):
    """Inventory reads category unit defaults from this library (diamond: gram)."""
    r = await client.post("/auth/register", json={
        "company_name": "CatCo", "email": f"cat-{uuid.uuid4().hex[:8]}@test.example",
        "name": "Owner", "password": "pwvalid1",
    })
    h = {"Authorization": f"Bearer {r.json()['access_token']}"}
    r = await client.post("/items", headers=h, json={
        "sku": "CAT-1", "name": "Stone", "sell_by": "piece", "quantity": 1, "category": "diamond"})
    assert r.status_code == 200, r.text
    item = (await client.get(f"/items/{r.json()['id']}", headers=h)).json()
    assert item["purchase_unit"] == "gram"
    assert item["weight_unit"] == "gram"


def test_installed_preset_modules_skips_uninstalled():
    mods = vp.installed_preset_modules({"name": "p", "modules": ["celerp-inventory", "celerp-not-a-module"]})
    assert mods == ["celerp-inventory"]


def test_catalog_is_read_once_per_process():
    def read_catalog():
        vp.list_presets()
        vp.load_preset("gemstones")
        vp.load_category("diamond")

    read_catalog()
    with patch.object(vp, "resolve_runtime_module_path", wraps=vp.resolve_runtime_module_path) as resolve, \
         patch.object(vp.json, "loads", wraps=json.loads) as parse:
        read_catalog()
    assert resolve.call_count == 0
    assert parse.call_count == 0


def test_a_category_is_looked_up_without_copying_the_library():
    """An item import looks a category up for every row, on the thread that serves every other page."""
    with patch.object(vp, "deepcopy", wraps=vp.deepcopy) as copied:
        found = vp.load_category("diamond")
        assert vp.load_category("not a category") is None
    assert [call.args[0] for call in copied.call_args_list] == [found, None]
    found["name"] = "changed"
    assert vp.load_category("diamond")["name"] == "diamond"


def test_cached_catalog_cannot_be_mutated_by_callers():
    vp.load_preset("gemstones")["categories"].append("not-a-category")
    assert "not-a-category" not in vp.load_preset("gemstones")["categories"]
