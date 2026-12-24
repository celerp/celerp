# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""The Shopify panel names the Shopify app's paid plan as the merchant sees it in
Shopify admin: "Inventory Sync", in every language. "Celerp Connect" names only
the celerp.com subscription, never the screen inside the Shopify app."""
from __future__ import annotations

import json
from pathlib import Path

LOCALES = Path(__file__).resolve().parents[1] / "ui" / "locales"
KEY = "connectors.shopify_paste_code"


def test_paste_code_step_names_the_inventory_sync_screen():
    en = json.loads((LOCALES / "en.json").read_text(encoding="utf-8"))
    assert en[KEY] == "After installing, open Inventory Sync in the app and paste this code."
    wrong = {}
    for path in sorted(LOCALES.glob("*.json")):
        text = json.loads(path.read_text(encoding="utf-8"))[KEY]
        if "Inventory Sync" not in text or "Connect" in text:
            wrong[path.stem] = text
    assert wrong == {}
