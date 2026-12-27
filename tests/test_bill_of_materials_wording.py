# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary
"""What the manufacturing pages call a production order and a bill of materials."""
import json
from pathlib import Path

from ui.i18n import doc_type_label, t

_EN = json.loads((Path(__file__).parents[1] / "ui/locales/en.json").read_text(encoding="utf-8"))


def test_production_order_count_is_spelled_once_plural():
    label = doc_type_label("production_order", "en")
    assert t("documents.doc_type_count", "en", type=label, count=0) == "Production Orders: 0"


def test_the_pages_say_bill_of_materials_not_recipe():
    """The tool.* texts describe the API to an assistant; every other text is read on a page."""
    assert [k for k, v in _EN.items() if not k.startswith("tool.") and "recipe" in v.lower()] == []
