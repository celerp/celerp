# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

"""Guards that keep the UI on the shared kit.

1. Every button, filter, form input, status card and list page class the UI code uses is
   defined in the stylesheet. A class nothing styles renders as plain browser default (the
   Activity History filter drew its Search button that way).
2. Inline style pixel values per file never go up. Later batches move them onto the kit's
   classes and tokens and lower the numbers here."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCANNED = ("ui/routes", "ui/components")
PREFIXES = ("btn", "filter", "form-input", "status-card", "list-page")

# Used today and styled nowhere. Each one renders unstyled; remove an entry when its class is
# defined or its use replaced. TODO(batch 10-13): move these onto defined classes.
UNDEFINED_ALLOWED = {
    "btn--batch-submit",    # TODO ui/routes/inventory.py batch split submit
    "btn--success",         # TODO ui/routes/subscriptions.py
    "btn--warning",         # TODO ui/routes/documents.py, ui/routes/subscriptions.py
    "btn-secondary",        # TODO ui/routes/dashboard.py Activity History "Dashboard" link (btn--secondary)
    "form-input--inline",   # TODO ui/routes/documents.py void / revert reason inputs on the document page
    "filter-reset",         # a hook the tests select the panel's Reset link by; it needs no style
}

# Inline style px values per file after batch 09. Lower a number when a file drops some; never raise it.
INLINE_PX_BASELINE = {
    "ui/routes/settings.py": 46,
    "ui/routes/settings_cloud.py": 21,
    "ui/routes/documents.py": 18,
    "ui/components/shell.py": 17,
    "ui/components/files.py": 15,
    "ui/routes/modules_page.py": 11,
    "ui/routes/settings_connectors.py": 10,
    "ui/routes/settings_payments.py": 10,
    "ui/routes/settings_inventory.py": 8,
    "ui/routes/account.py": 7,
    "ui/routes/subscriptions.py": 7,
    "ui/routes/csv_import.py": 6,
    "ui/routes/docs_import.py": 4,
    "ui/routes/auth.py": 3,
    "ui/routes/settings_sales.py": 3,
    "ui/routes/inventory.py": 2,
    "ui/routes/stars.py": 2,
    "ui/components/table.py": 1,
    "ui/routes/reports.py": 1,
}

# cls="..." and {"cls": "..."}; an f-string's {...} parts are cut out, and a class written
# around one (status-card--{color}) is not checked.
_CLS = re.compile(r"""(?:\bcls\s*=\s*|["']cls["']\s*:\s*)(f?)("|')(.*?)(?<!\\)\2""")
_STYLE = re.compile(r"""\bstyle\s*=\s*f?("|')(.*?)(?<!\\)\1""")
_PX = re.compile(r"\d*\.?\d+px\b")


def _sources() -> list[Path]:
    return sorted(p for d in SCANNED for p in (ROOT / d).rglob("*.py"))


def _defined_classes() -> set[str]:
    css = "".join(p.read_text() for p in (ROOT / "ui" / "static").rglob("*.css"))
    return set(re.findall(r"\.(-?[A-Za-z_][\w-]*)", re.sub(r"/\*.*?\*/", "", css, flags=re.S)))


def _used_classes() -> dict[str, list[str]]:
    used: dict[str, list[str]] = {}
    for path in _sources():
        for n, line in enumerate(path.read_text().splitlines(), 1):
            for is_f, _, value in _CLS.findall(line):
                if is_f:
                    value = re.sub(r"\{[^{}]*\}", "\0", value)
                for token in value.split():
                    if token.startswith(PREFIXES) and "\0" not in token and re.fullmatch(r"[\w-]+", token):
                        used.setdefault(token, []).append(f"{path.relative_to(ROOT)}:{n}")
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
