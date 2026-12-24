# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
# CLASS denomination-from-transactions (guard over every importer that sets an account's or the books' currency).
"""A company's and a bank account's currency come only from what the source's own records state
(its company settings, its account list) or from a person's answer: a transaction's currency is a
suggestion, never proof. This reads every importer for a place that sets an account's currency or
the books' currency (an assignment, or an account or book built with one) and fails on any place
outside the readers reviewed below, so a new inference cannot ship unseen."""
from __future__ import annotations

import ast
import dataclasses
import importlib

from shipped_sources import CORE_ROOT, REPO

ROOT = REPO / CORE_ROOT / "importers"

# function -> where the currency it sets comes from.
REVIEWED: dict[str, str] = {
    "celerp/importers/adapters/exports/qbo.py::_accounts": "each account's Currency column in QuickBooks' account list",
    "celerp/importers/adapters/exports/qbo.py::read_qbo": "the books' currency answered (the suggestion only shows the scan)",
    "celerp/importers/adapters/exports/xero.py::read_xero": "the books' currency answered (the suggestion only shows the scan)",
    "celerp/importers/adapters/exports/sage50.py::__init__": "the books' currency answered (the suggestion only shows the scan)",
    "celerp/importers/adapters/exports/steps.py::decide_banks": "each open bank's currency answered",
    "celerp/importers/adapters/exports/xero.py::_accounts": "each account record's CurrencyCode in the snapshot",
    "celerp/importers/adapters/qbd/book.py::__init__": "the books' currency answered (the company file names none)",
    "celerp/importers/adapters/sage50/book.py::__init__": "the books' currency answered (the backup names none)",
    "celerp/importers/adapters/express/book.py::__init__": "Express keeps its books in baht only; its tables carry no currency field",
    "celerp/importers/adapters/odoo/book.py::__init__": "the company record's currency_id",
    "celerp/importers/adapters/odoo/book.py::read_chart": "each bank account record's currency_id",
    "celerp/importers/adapters/manager_io/book.py::_decode_object": "the BaseCurrency object and each account object's currency",
    "celerp/importers/adapters/manager_io/book.py::_decode_holder": "each bank or cash account object's currency",
    "celerp/importers/adapters/manager_io/book.py::_place": "a sub-account, in its parent account's own currency",
}


def _currency_at(module: str, cls: str) -> int | None:
    """The position of a dataclass's currency field, as the module the call sits in imports it."""
    target = getattr(importlib.import_module(module), cls, None)
    names = [f.name for f in dataclasses.fields(target)] if dataclasses.is_dataclass(target) else []
    return names.index("currency") if "currency" in names else None


def _sets_currency(node: ast.AST, module: str) -> bool:
    if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        flat = [e for t in targets for e in (t.elts if isinstance(t, ast.Tuple) else [t])]
        return any(isinstance(t, ast.Attribute) and (
            (t.attr in ("base", "base_code") and ast.unparse(t.value).endswith("book"))
            or (t.attr == "currency" and "account" in ast.unparse(t.value).lower())) for t in flat)
    if isinstance(node, ast.Call):
        name = ast.unparse(node.func).split(".")[-1]
        if name == "Account":
            at = _currency_at(module, name)
            return any(k.arg == "currency" for k in node.keywords) or (at is not None and len(node.args) > at)
        return name.endswith("Book") and any(k.arg in ("base", "base_code") for k in node.keywords)
    return False


def _sites() -> set[str]:
    found = set()
    for path in sorted(ROOT.rglob("*.py")):
        rel = path.relative_to(REPO).as_posix()
        module = rel[:-3].replace("/", ".")

        def walk(node: ast.AST, fn: str) -> None:
            for child in ast.iter_child_nodes(node):
                name = child.name if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else fn
                if _sets_currency(child, module):
                    found.add(f"{rel}::{name}")
                walk(child, name)

        walk(ast.parse(path.read_text(encoding="utf-8")), "<module>")
    return found


def test_only_source_records_or_an_answer_set_an_account_or_the_books_currency():
    sites = _sites()
    assert sites - REVIEWED.keys() == set(), "a currency set from something other than the source's records or an answer"
    assert REVIEWED.keys() - sites == set(), "a reviewed reader that no longer sets a currency: drop it"


def test_every_answer_a_scan_depends_on_is_rescanned_before_its_dependents_are_checked(tmp_path):
    """The books' currency and the company are answers the scan's other questions depend on: for
    each option of each, in either order, the questions asked are the ones then accepted
    (migration_support.every_dependency_answer_is_asked_and_accepted)."""
    import test_export_set_adapters as exports
    import test_odoo_adapter as odoo
    from fixtures.odoo_backup import build as odoo_build
    from migration_support import every_dependency_answer_is_asked_and_accepted

    (tmp_path / "q").mkdir()
    (tmp_path / "o").mkdir()
    assert every_dependency_answer_is_asked_and_accepted(exports._qbo_adapter(), exports._one_currency_set(tmp_path / "q")) > 1
    backup = odoo._file(tmp_path / "o", odoo_build.backup(17, odoo._second_company()))
    assert every_dependency_answer_is_asked_and_accepted(odoo._adapter(), backup) == 2
