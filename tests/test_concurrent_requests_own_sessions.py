# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

"""Requests a test sends at once each have a session of their own, as production gives them:
they go through real_client (migration_support), never the `client` fixture, whose requests
share the test's one session and transaction. Two requests on one session see each other's
locks as their own, and one's commit ends the other's transaction, so a race test there
proves nothing and fails at random."""

from __future__ import annotations

import ast

from shipped_sources import REPO

_AT_ONCE = {"gather", "TaskGroup"}

# Files that pass for a stated reason.
_ALLOWED: dict[str, str] = {
    "tests/test_request_transaction_scope.py": "tests the shared session's own rules for requests in flight",
}


def _test_files() -> list[str]:
    files = [*REPO.glob("tests/**/*.py"), *REPO.glob("default_modules/*/tests/**/*.py")]
    return sorted(p.relative_to(REPO).as_posix() for p in files if "__pycache__" not in p.parts)


def _at_once_over_client(fn) -> bool:
    for node in ast.walk(fn):
        call = node.func if isinstance(node, ast.Call) else None
        name = getattr(call, "attr", None) or getattr(call, "id", None)
        if name in _AT_ONCE and any(isinstance(n, ast.Name) and n.id == "client" for n in ast.walk(node)):
            return True
        if isinstance(node, (ast.AsyncWith, ast.With)) and any(
                "TaskGroup" in ast.unparse(item.context_expr) for item in node.items) and any(
                isinstance(n, ast.Name) and n.id == "client" for n in ast.walk(node)):
            return True
    return False


def test_requests_sent_at_once_have_sessions_of_their_own():
    flagged = []
    for rel in _test_files():
        if rel in _ALLOWED:
            continue
        tree = ast.parse((REPO / rel).read_text(encoding="utf-8"))
        for fn in ast.walk(tree):
            if (isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) and fn.name.startswith("test")
                    and "client" in {a.arg for a in fn.args.args} and _at_once_over_client(fn)):
                flagged.append(f"{rel}::{fn.name}")
    assert not flagged, "send requests at once through real_client:\n" + "\n".join(flagged)
    assert all(_ALLOWED.values())
