# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CSS = ROOT / "ui/static/app.css"
DOCUMENTS = ROOT / "ui/routes/documents.py"


def test_action_variants_have_rules():
    css = CSS.read_text()
    assert ".btn--warning {" in css
    assert ".btn--success {" in css
    assert "form-input--inline" not in DOCUMENTS.read_text()
