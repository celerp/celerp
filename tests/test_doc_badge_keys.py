# Every document type and status a list can show has a translation key in every locale (GEN-061).
from __future__ import annotations

import json
from pathlib import Path

import pytest

LOCALES = sorted(Path("ui/locales").glob("*.json"))
KEYS = [f"enum.doc_type.{x}" for x in ("invoice", "bill", "credit_note", "debit_note", "purchase_order", "receipt", "memo", "consignment_in")] + [
    "enum.doc_status.overdue"]


@pytest.mark.parametrize("path", LOCALES, ids=lambda p: p.stem)
def test_doc_badge_keys_present(path):
    data = json.loads(path.read_text(encoding="utf-8"))
    assert [k for k in KEYS if not data.get(k)] == []
