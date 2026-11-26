# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

"""Guards that keep the UI on the shared kit.

1. Every button, filter, form input, status card and list page class the UI code uses is
   defined in the stylesheet. A class nothing styles renders as plain browser default (the
   Activity History filter drew its Search button that way).
2. Inline style pixel values per file never go up. Later batches move them onto the kit's
   classes and tokens and lower the numbers here."""

from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCANNED = ("ui/routes", "ui/components")
PREFIXES = ("btn", "filter", "form-input", "status-card", "list-page")

# Test hook with no separate styling.
UNDEFINED_ALLOWED = {"filter-reset"}

# Inline style px values per file after batch 09. Lower a number when a file drops some; never raise it.
INLINE_PX_BASELINE = {
    "ui/routes/documents.py": 11,
    "ui/components/shell.py": 17,
    "ui/components/files.py": 15,
    "ui/routes/modules_page.py": 11,
    "ui/routes/csv_import.py": 6,
    "ui/routes/docs_import.py": 4,
    "ui/routes/auth.py": 3,
    "ui/routes/settings_sales.py": 3,
    "ui/routes/stars.py": 2,
    "ui/routes/reports.py": 1,
}

_STYLE = re.compile(r"""\bstyle\s*=\s*f?("|')(.*?)(?<!\\)\1""")
_PX = re.compile(r"\d*\.?\d+px\b")


def _sources() -> list[Path]:
    return sorted(p for d in SCANNED for p in (ROOT / d).rglob("*.py"))


def _defined_classes() -> set[str]:
    css = "".join(p.read_text() for p in (ROOT / "ui" / "static").rglob("*.css"))
    return set(re.findall(r"\.(-?[A-Za-z_][\w-]*)", re.sub(r"/\*.*?\*/", "", css, flags=re.S)))


def _class_values(expr: ast.expr) -> tuple[str, ...]:
    """Static alternatives, with a sentinel for interpolated parts of a class."""
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        return (expr.value,)
    if isinstance(expr, ast.JoinedStr):
        return ("".join(part.value if isinstance(part, ast.Constant) else "\0" for part in expr.values),)
    if isinstance(expr, ast.IfExp):
        return (*_class_values(expr.body), *_class_values(expr.orelse))
    if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Add):
        return tuple(left + right for left in _class_values(expr.left) for right in _class_values(expr.right))
    if isinstance(expr, ast.BoolOp):
        return tuple(value for part in expr.values for value in _class_values(part))
    return ("\0",)


def _class_expressions(tree: ast.AST):
    for node in ast.walk(tree):
        if isinstance(node, ast.keyword) and node.arg == "cls":
            yield node.value
        elif isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "cls" for target in node.targets
        ):
            yield node.value
        elif isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values):
                if isinstance(key, ast.Constant) and key.value == "cls":
                    yield value


def _used_classes() -> dict[str, list[str]]:
    used: dict[str, list[str]] = {}
    for path in _sources():
        for expr in _class_expressions(ast.parse(path.read_text(), filename=str(path))):
            for value in _class_values(expr):
                for token in value.split():
                    if token.startswith(PREFIXES) and re.fullmatch(r"[\w-]+", token):
                        used.setdefault(token, []).append(f"{path.relative_to(ROOT)}:{expr.lineno}")
    return used


def _inline_px() -> dict[str, int]:
    counts = {}
    for path in _sources():
        n = sum(len(_PX.findall(value)) for line in path.read_text().splitlines() for _, value in _STYLE.findall(line))
        if n:
            counts[str(path.relative_to(ROOT))] = n
    return counts


def test_kit_classes_used_by_the_ui_are_defined_in_the_stylesheet():
    defined = _defined_classes()
    undefined = {cls: where for cls, where in _used_classes().items()
                 if cls not in defined and cls not in UNDEFINED_ALLOWED}
    assert undefined == {}, "define these in app.css or use a kit class instead"


def test_the_undefined_allowlist_only_names_classes_still_undefined_and_used():
    defined, used = _defined_classes(), _used_classes()
    stale = {cls for cls in UNDEFINED_ALLOWED if cls in defined or cls not in used}
    assert stale == set(), "drop these from UNDEFINED_ALLOWED"


def test_the_class_scan_sees_the_kit():
    # The scanner itself: it finds the kit's classes, including dict-held and f-string ones.
    used = _used_classes()
    assert {"btn", "btn--primary", "filter-field", "form-input", "status-card", "status-cards"} <= set(used)
    assert "status-card--" not in used


def test_inline_style_pixels_never_go_up():
    counts = _inline_px()
    grown = {f: (INLINE_PX_BASELINE.get(f, 0), n) for f, n in counts.items() if n > INLINE_PX_BASELINE.get(f, 0)}
    assert grown == {}, "file: (baseline, now). Use a kit class or token instead of a new inline px value"


def test_the_inline_px_scan_counts_what_it_should():
    assert _PX.findall("width:160px;margin:0 8px 1.5px") == ["160px", "8px", "1.5px"]
    assert _STYLE.findall('Input(style="width:160px", x=1)') == [('"', "width:160px")]


def test_app_css_custom_properties_are_defined():
    css = (ROOT / "ui/static/app.css").read_text()
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    used = set(re.findall(r"var\(\s*(--[\w-]+)", css))
    defined = set(re.findall(r"(--[\w-]+)\s*:", css))
    assert used <= defined, sorted(used - defined)


def test_the_class_scan_reads_all_conditional_branches(tmp_path, monkeypatch):
    source = tmp_path / "example.py"
    source.write_text(
        'Div(cls="btn btn--primary" if ready else "btn btn--secondary")\n'
        'Div(**{"cls": "form-input " + ("form-input--xs" if compact else "form-input--sm")})\n'
        'Div(cls=f"filter-field filter-field--{size}")\n'
    )
    monkeypatch.setattr("test_ui_design_guard.ROOT", tmp_path)
    monkeypatch.setattr("test_ui_design_guard._sources", lambda: [source])
    assert set(_used_classes()) == {
        "btn", "btn--primary", "btn--secondary", "form-input", "form-input--xs",
        "form-input--sm", "filter-field",
    }
