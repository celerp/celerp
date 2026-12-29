# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Fail when the callers of ``finalize_document`` differ from the closed list of issue writers.

    python scripts/check_issue_writers_closed.py [root]

Every issue of a document runs through ``finalize_document``, which holds a governed issue
(under a tax authority obligation) before a number is claimed. Each caller under celerp/ or
default_modules/ (tests excluded) is named by file and enclosing function; a caller that is
not in ``WRITERS``, or a writer no longer calling, is reported, so a new issue path is
reviewed before it ships.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCANNED = ("celerp", "default_modules")
CALLEE = "finalize_document"

WRITERS = (
    ("celerp/services/peer_documents.py", "receive_document"),
    ("default_modules/celerp-docs/celerp_docs/doc_service.py", "_emit_doc"),
    ("default_modules/celerp-docs/celerp_docs/doc_service.py", "_issue_from_stripe"),
    ("default_modules/celerp-docs/celerp_docs/doc_service.py", "upsert_order_from_woocommerce"),
    ("default_modules/celerp-docs/celerp_docs/routes.py", "finalize_doc"),
    ("default_modules/celerp-fixed-assets/celerp_fixed_assets/demo.py", "seed_demo_assets"),
    ("default_modules/celerp-subscriptions/celerp_subscriptions/billing.py", "issue_document"),
)


def _calls(tree: ast.AST, scope: str = ""):
    for node in ast.iter_child_nodes(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield from _calls(node, f"{scope}.{node.name}" if scope else node.name)
            continue
        if isinstance(node, ast.Call):
            func = node.func
            if (func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)) == CALLEE:
                yield scope
        yield from _calls(node, scope)


def callers(root: Path) -> list[tuple[str, str]]:
    """Each (file relative to *root*, enclosing function) that calls ``finalize_document``."""
    root = Path(root)
    found = set()
    for scanned in SCANNED:
        for path in sorted((root / scanned).rglob("*.py")):
            rel = path.relative_to(root)
            if "tests" in rel.parts:
                continue
            source = path.read_text(encoding="utf-8")
            if CALLEE not in source:
                continue
            found.update((rel.as_posix(), scope) for scope in _calls(ast.parse(source, filename=str(path))))
    return sorted(found)


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    found = set(callers(Path(args[0]) if args else ROOT))
    for path, fn in sorted(found - set(WRITERS)):
        print(f"{path}: {fn} issues documents through {CALLEE}; add it to WRITERS once reviewed")
    for path, fn in sorted(set(WRITERS) - found):
        print(f"{path}: {fn} no longer calls {CALLEE}; remove it from WRITERS")
    return 1 if found != set(WRITERS) else 0


if __name__ == "__main__":
    sys.exit(main())
