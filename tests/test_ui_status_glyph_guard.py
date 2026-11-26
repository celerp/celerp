# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary

"""Status artwork in Python templates and embedded JavaScript uses the SVG kit."""

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STATUS_GLYPH = re.compile(r"[✓✔✗✘✕✖○◌★☆]|\\u\{?(?:271[345678]|25c[bc]|260[56])\}?", re.I)

SHELL = Path("ui/components/shell.py")
# The Founders links, footer CTA, and supporter badge use a gold star as branding.
BRANDING_TEMPLATE_LINES = {
    'A(Span("★ ", style=gold), Span("", id="star-card-headline"),',
    'A(Span("★ ", style=gold), t("shell.see_founders_wall"),',
}
BRANDING_JS_LINES = {
    r"var label = '\u2605 ' + window.__shellI18n.starOnGithub;",
    r"if (d.show_count && d.count != null) label = '\u2605 ' + d.count;",
    r"el.textContent = '\u2605';",
}


def test_ui_templates_use_icons_for_status_glyphs():
    violations = []
    for group in ("routes", "components"):
        for path in (ROOT / "ui" / group).rglob("*.py"):
            relative = path.relative_to(ROOT)
            source = path.read_text()
            source_lines = source.splitlines()
            for node in ast.walk(ast.parse(source, filename=str(relative))):
                if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
                    continue
                if relative == SHELL and source_lines[node.lineno - 1].strip() in BRANDING_TEMPLATE_LINES:
                    continue
                for offset, line in enumerate(node.value.splitlines()):
                    if not STATUS_GLYPH.search(line):
                        continue
                    if relative == SHELL and node.value.startswith("\n// Decorative supporter chrome"):
                        if line.partition("//")[0].strip() in BRANDING_JS_LINES:
                            continue
                    violations.append(f"{relative}:{node.lineno + offset}")
    assert not violations, "Use icon() for status marks: " + ", ".join(violations)
