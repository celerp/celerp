# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Every refusal a connector keeps or answers stays keyed: inside an ``except`` handler,
an error, reason or detail that formats the caught exception as text (``str(exc)``,
``f"... {exc}"``) loses a keyed refusal's code and next step, so the card shows its
English or a dict's repr. Such a value goes through execution.stored_refusal or
stored_line instead. The few that format text no refusal ever reaches are listed below,
each with why."""
from __future__ import annotations

import ast
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCANNED = [ROOT / "celerp/connectors", ROOT / "default_modules/celerp-connectors/celerp_connectors"]
SINKS = {"errors", "error_message", "error", "detail", "reason"}
LISTS = {"errors", "problems"}

_HTTP = "an HTTP error from the store's API: the remote text, never a keyed refusal"
_LOCAL = "local_cleanup_failed: the card shows its own words for that code, never the detail"
_REMOTE = "ConnectorRemoteCleanupError: plain text the relay cleanup raised, never keyed"
# (file, caught type, value) -> how many such values there are, and why each is text.
TEXT_ONLY = {
    ("celerp/connectors/quickbooks.py", "httpx.HTTPStatusError", "[f'QuickBooks API error: {exc}']"): (3, _HTTP),
    ("celerp/connectors/xero.py", "httpx.HTTPStatusError", "[f'Xero API error: {exc}']"): (3, _HTTP),
    ("celerp/connectors/woocommerce.py", "Exception", "f'{webhook_id}: {exc}'"): (
        1, "webhook cleanup failures, joined into the RuntimeError that cleanup raises"),
    ("default_modules/celerp-connectors/celerp_connectors/routes.py", "ValueError",
     "t('connectors.err_sync_refused', service=connector.display_name, reason=str(exc))"): (
        1, "a Refused is answered by the handler before this one; what is left is a plain ValueError"),
    ("default_modules/celerp-connectors/celerp_connectors/routes.py", "ValueError", "str(exc)"): (
        1, "the same plain ValueError, as the reason inside the keyed text above"),
    ("default_modules/celerp-connectors/celerp_connectors/routes.py", "Exception", "str(exc)"): (4, _LOCAL),
    ("default_modules/celerp-connectors/celerp_connectors/routes.py", "ConnectorRemoteCleanupError",
     "f'{exc} Disconnect it before retrying.'"): (1, _REMOTE),
    ("default_modules/celerp-connectors/celerp_connectors/routes.py", "ConnectorRemoteCleanupError",
     "str(exc)"): (1, _REMOTE),
    ("default_modules/celerp-connectors/celerp_connectors/routes.py", "ConnectorRemoteStateChangedError",
     "str(exc)"): (1, _REMOTE),
}


def _formats(value: ast.AST, name: str) -> bool:
    for node in ast.walk(value):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id in ("str", "repr") and node.args
                and isinstance(node.args[0], ast.Name) and node.args[0].id == name):
            return True
        if isinstance(node, ast.FormattedValue) and isinstance(node.value, ast.Name) and node.value.id == name:
            return True
    return False


def _sunk(node: ast.AST) -> list[ast.AST]:
    """The values ``node`` keeps as an error, reason or detail."""
    values = []
    if isinstance(node, ast.Call):
        values += [k.value for k in node.keywords if k.arg in SINKS]
        func = node.func
        if (isinstance(func, ast.Attribute) and func.attr in ("append", "extend")
                and isinstance(func.value, (ast.Name, ast.Attribute))
                and getattr(func.value, "id", getattr(func.value, "attr", None)) in LISTS):
            values += node.args
    elif isinstance(node, ast.Dict):
        values += [v for k, v in zip(node.keys, node.values)
                   if isinstance(k, ast.Constant) and k.value in SINKS]
    elif isinstance(node, ast.Assign):
        values += [node.value for target in node.targets
                   if getattr(target, "attr", getattr(target, "id", None)) in SINKS]
    return values


def text_kept_refusals(files) -> Counter:
    found = Counter()
    for path in files:
        tree = ast.parse(path.read_text())
        for handler in ast.walk(tree):
            if not (isinstance(handler, ast.ExceptHandler) and handler.name):
                continue
            caught = ast.unparse(handler.type) if handler.type else ""
            for node in ast.walk(handler):
                for value in _sunk(node):
                    if _formats(value, handler.name):
                        found[(str(path.relative_to(ROOT)), caught, ast.unparse(value))] += 1
    return found


def test_no_connector_keeps_a_caught_refusal_as_text():
    files = [p for root in SCANNED for p in sorted(root.glob("*.py"))]
    found = text_kept_refusals(files)
    allowed = {key: n for key, (n, _why) in TEXT_ONLY.items()}
    assert {k: n for k, n in found.items() if allowed.get(k) != n} == {}, (
        "keep a caught refusal through execution.stored_refusal or stored_line")
    assert set(allowed) <= set(found), "a TEXT_ONLY entry no longer matches any code: remove it"


def test_the_guard_sees_a_refusal_kept_as_text(tmp_path):
    """The scan finds each way a caught exception is written as text."""
    probe = tmp_path / "probe.py"
    probe.write_text(
        "try:\n    pass\nexcept ValueError as exc:\n"
        "    result.errors.append(f'SKU 1: {exc}')\n"
        "    run.error_message = str(exc)\n"
        "    problems.append({'reason': repr(exc)})\n")
    global ROOT
    saved, ROOT = ROOT, tmp_path
    try:
        kept = {value for _file, _caught, value in text_kept_refusals([probe])}
        assert {"f'SKU 1: {exc}'", "str(exc)", "repr(exc)"} <= kept
    finally:
        ROOT = saved


def test_no_page_shows_an_api_refusal_as_its_text():
    """An APIError's text is "API 409: {...}": a page that shows ``str(e)`` (or
    ``e.detail or str(e)``) prints a keyed refusal as a dict. Pages show it through
    ui.routes.settings._refusal_message, in the reader's language."""
    found = []
    for root in ("ui", "default_modules"):
        for path in sorted((ROOT / root).rglob("*.py")):
            if "/tests/" in str(path):
                continue
            for handler in ast.walk(ast.parse(path.read_text())):
                if not (isinstance(handler, ast.ExceptHandler) and handler.name and handler.type is not None
                        and "APIError" in ast.unparse(handler.type)):
                    continue
                found += [f"{path.relative_to(ROOT)}:{node.lineno}" for node in ast.walk(handler)
                          if _formats(node, handler.name) and isinstance(node, (ast.Call, ast.FormattedValue))]
    assert found == []
