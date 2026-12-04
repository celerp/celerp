# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""A projection handler cannot change what it computes without PROJECTION_SEMANTICS changing.

Restore and upgrade compare the stored records with this build's replay of the ledger, and
rebuild them only when they were written under other projection semantics
(dev_release_guard.PROJECTION_SEMANTICS). A handler that computes different state from the
same events without a bump makes every older company backup and install disagree with its
own ledger. So the source of every file that defines a replay handler (the kernel's
celerp/projections package and the file of each bundled module's projection_handler) is
pinned here next to the semantics it was computed under: a change to any of them fails until
the pin is updated, and whoever updates it decides whether the change needs a bump.
"""
from __future__ import annotations

import ast
import hashlib
from pathlib import Path

from celerp.modules.loader import read_manifest
from celerp.services.dev_release_guard import PROJECTION_SEMANTICS

from shipped_sources import CORE_ROOT, MODULE_ROOT, REPO as ROOT, shipped_sources

PINNED_SEMANTICS = 4
PINNED = {
    "celerp/projections/__init__.py": "3543b4693a36a109",
    "celerp/projections/engine.py": "3f46b4883d8bc07c",
    "celerp/projections/handlers/__init__.py": "3543b4693a36a109",
    "celerp/projections/handlers/marketplace.py": "98ff33bfb0ef7424",
    "celerp/projections/handlers/shopify.py": "04bf7a0fc1c1884d",
    "celerp/projections/handlers/system.py": "3590802aa6175471",
    "celerp/projections/retired.py": "35625c0a72500f26",
    "default_modules/celerp-accounting/celerp_accounting/projections.py": "db0b848e3b69b6ba",
    "default_modules/celerp-contacts/celerp_contacts/projections.py": "f8b2fc734de9d2ae",
    "default_modules/celerp-docs/celerp_docs/doc_projections.py": "c6c65a37b80856aa",
    "default_modules/celerp-docs/celerp_docs/received.py": "d5c87e1f42350cf1",
    "default_modules/celerp-fixed-assets/celerp_fixed_assets/projections.py": "9103e835f9a4cc3f",
    "default_modules/celerp-inventory/celerp_inventory/projections.py": "a388fa91bd97f0bf",
    "default_modules/celerp-manufacturing/celerp_manufacturing/projection_handler.py": "f6ae6697fb8c3a12",
}


def _handler_files() -> list[Path]:
    """The kernel projection package and the file of every bundled projection handler, all
    read from shipped_sources: a handler file outside it is refused, never left unpinned."""
    shipped = dict(shipped_sources())
    files = {path for rel, path in shipped.items() if rel.startswith(f"{CORE_ROOT}/projections/")}
    packages = {ROOT / MODULE_ROOT / rel.split("/")[1] for rel in shipped if rel.startswith(f"{MODULE_ROOT}/")}
    for pkg in sorted(packages):
        for contrib in (read_manifest(pkg).get("slots") or {}).get("projection_handler") or []:
            module = Path(*contrib["handler"].split(":")[0].split(".")).with_suffix(".py")
            path = pkg / module if (pkg / module).exists() else ROOT / module
            assert path.relative_to(ROOT).as_posix() in shipped, f"{pkg.name}: {path} is not shipped source"
            files.add(path)
    return sorted(files)


def _fingerprint(path: Path) -> str:
    """The file's code without comments, formatting or docstrings."""
    tree = ast.parse(path.read_text())
    for node in ast.walk(tree):
        body = getattr(node, "body", None)
        if isinstance(body, list) and body and isinstance(body[0], ast.Expr) \
                and isinstance(body[0].value, ast.Constant) and isinstance(body[0].value.value, str):
            node.body = body[1:] or [ast.Pass()]
    return hashlib.sha256(ast.dump(tree).encode()).hexdigest()[:16]


def test_a_projection_handler_change_comes_with_its_semantics():
    current = {str(p.relative_to(ROOT)): _fingerprint(p) for p in _handler_files()}
    changed = sorted(set(current.items()) ^ set(PINNED.items()))
    assert (PROJECTION_SEMANTICS, current) == (PINNED_SEMANTICS, PINNED), (
        "A projection handler file changed (" + ", ".join(sorted({f for f, _ in changed})) + "). If it computes "
        "different state from the same ledger events, bump PROJECTION_SEMANTICS in "
        "celerp/services/dev_release_guard.py; either way update the pin in tests/test_projection_semantics_pin.py "
        f"(PINNED_SEMANTICS = {PROJECTION_SEMANTICS}, PINNED = {current!r})")
