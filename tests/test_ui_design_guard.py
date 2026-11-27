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
from itertools import product
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCANNED = ("ui/routes", "ui/components")
PREFIXES = ("btn", "filter", "form-input", "status-card", "list-page", "badge")

# Test hook with no separate styling.
UNDEFINED_ALLOWED = {
    "filter-reset",
    # TODO GEN-054: legacy visual variants currently inherit the base badge/button style.
    "badge--amber", "badge--muted", "badge--no", "badge--primary", "badge--yes", "btn--hero-active",
}

# Inline style px values per file after batch 09. Lower a number when a file drops some; never raise it.
INLINE_PX_BASELINE = {
    "ui/routes/documents.py": 11,
    "default_modules/celerp-labels/celerp_labels/ui_routes.py": 3,
    "ui/components/shell.py": 17,
    "ui/components/files.py": 15,
    "ui/routes/modules_page.py": 11,
    "ui/routes/csv_import.py": 6,
    "ui/routes/docs_import.py": 4,
    "ui/routes/auth.py": 3,
    "ui/routes/settings_sales.py": 3,
    "ui/routes/stars.py": 2,
}

_STYLE = re.compile(r"""\bstyle\s*=\s*f?("|')(.*?)(?<!\\)\1""")
_PX = re.compile(r"\d*\.?\d+px\b")


def _sources() -> list[Path]:
    return sorted([p for d in SCANNED for p in (ROOT / d).rglob("*.py")]
                  + list((ROOT / "default_modules").glob("*/*/ui*.py")))


def _defined_classes() -> set[str]:
    css = "".join(p.read_text() for p in (ROOT / "ui" / "static").rglob("*.css"))
    return set(re.findall(r"\.(-?[A-Za-z_][\w-]*)", re.sub(r"/\*.*?\*/", "", css, flags=re.S)))


def _class_values(expr: ast.expr) -> tuple[str, ...]:
    """Static alternatives, with a sentinel for interpolated parts of a class."""
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        return (expr.value,)
    if isinstance(expr, ast.JoinedStr):
        return tuple("".join(parts) for parts in product(*map(_class_values, expr.values)))
    if isinstance(expr, ast.FormattedValue):
        return _class_values(expr.value)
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
        source = path.read_text()
        # Embedded HTML/JS can contain inline styles too. Count Python literals
        # through the AST so implicit concatenation and multiline styles survive.
        legacy = sum(len(_PX.findall(v)) for line in source.splitlines() for _, v in _STYLE.findall(line))
        extra = 0
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.keyword) and node.arg == "style":
                segment = ast.get_source_segment(source, node) if node.lineno != node.end_lineno else None
                if segment is None:
                    segment = source.splitlines()[node.lineno - 1][node.col_offset:node.end_col_offset]
                old = sum(len(_PX.findall(v)) for line in segment.splitlines() for _, v in _STYLE.findall(line))
                count = max(len(_PX.findall(v)) for v in _class_values(node.value))
                extra += max(0, count - old)
        n = legacy + extra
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


def test_module_conditional_families_and_joined_style(tmp_path, monkeypatch):
    module = tmp_path / "default_modules/example/example/ui_routes.py"
    module.parent.mkdir(parents=True)
    module.write_text("""Div(cls=f"btn--{'missing' if enabled else 'primary'}",
        style=("width:" "317px"))
""")
    monkeypatch.setattr("test_ui_design_guard.ROOT", tmp_path)
    assert set(_used_classes()) == {"btn--missing", "btn--primary"}
    assert _inline_px() == {str(module.relative_to(tmp_path)): 1}


def test_interpolated_kit_families_have_styles():
    from celerp.services.list_behavior import LIST_TYPES
    from ui.components.table import _STATUS_CARD_COLORS
    from ui.routes.accounting_import import ACCOUNT_TYPES
    from ui.routes.manufacturing import RUN_STATUS_HELP
    from ui.routes.settings_accounting import _POSTING_BADGE

    work_order_states = {value.replace("_", "-") for value in RUN_STATUS_HELP}
    families = {
        ("status-card--", "color_cls"): _STATUS_CARD_COLORS,
        ("badge--", "_current_lt"): LIST_TYPES,
        ("badge--", "raw.replace('_', '-')"): work_order_states,
        ("badge--", "s.replace('_', '-')"): work_order_states,
        ("badge--", "_POSTING_BADGE.get(status, 'overdue')"): {*_POSTING_BADGE.values(), "overdue"},
        ("badge--", "a.get('account_type', '')"): ACCOUNT_TYPES,
        ("badge--", "cls"): {"status-ok", "status-warn", "status-error"},
        ("btn--", "btn_size"): set(),  # Both local_backup_buttons callers use its empty default.
    }
    # TODO GEN-054: these generic renderers receive values from records or plugins.
    runtime = {
        ("ui/components/table.py", "key"), ("ui/components/table.py", "s.lower().replace(' ', '-')"),
        ("ui/routes/reports.py", "i.get('status', '')"), ("ui/routes/settings.py", "str(value or '').lower()"),
    }
    defined = _defined_classes()
    missing = set()
    for path in _sources():
        for node in ast.walk(ast.parse(path.read_text())):
            if not isinstance(node, ast.JoinedStr):
                continue
            for prefix, part in zip(node.values, node.values[1:]):
                if not isinstance(prefix, ast.Constant) or not isinstance(part, ast.FormattedValue):
                    continue
                match = re.search(r"(?:^|\s)(status-card--|btn--|badge--)$", prefix.value)
                if not match:
                    continue
                family, expr = match[1], ast.unparse(part.value)
                values = _class_values(part.value)
                if "\0" in values:
                    if (str(path.relative_to(ROOT)), expr) in runtime:
                        continue
                    assert (family, expr) in families, (path, family, expr)
                    values = families[family, expr]
                missing.update(family + v for v in values if family + v not in defined)
    # TODO GEN-054: these existing variants currently use the plain badge appearance.
    assert missing == {"badge--other", "badge--shipping_doc", "badge--status-error",
                       "badge--status-ok", "badge--status-warn", "badge--writeoff"}, sorted(missing)
