# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

"""Every call to accounting_roles.refusal() in production code names a key that
ui/locales/en.json, or the bundled module's own locales/en.json, actually defines. A typo'd or renamed-but-not-migrated key
renders the raw key string to the user instead of a message; nothing else in the
suite catches that, because test_i18n.py only checks the catalog's internal
consistency (placeholder parity, keyset completeness across the 12 shipped
locales), never whether the call sites actually use what the catalog has.

Once a key is confirmed present here, test_i18n.py's
test_release_complete_locales_have_full_keyset and
test_every_shipped_locale_placeholder_parity (and, for a bundled module's catalog,
test_bundled_module_locales_keyset_exact_for_complete_locales) already guarantee it
exists with matching {placeholder} sets in all 12 shipped locales (en is in
_COMPLETE_LOCALES there), so this file does not re-check locales itself."""

from __future__ import annotations

import ast
import functools
import json
from pathlib import Path

from celerp.services import migration_export_requests as export_requests
from celerp.services import migration_move_requests as move_requests
from celerp_fixed_assets.calc.rules import CORE
from celerp_fixed_assets.operations import _DISPOSITIONS
from celerp_labels.service import LABEL_NUMBERS
from shipped_sources import SHIPPED_ROOTS

_ROOT = Path(__file__).resolve().parents[1]
_ROOTS = [_ROOT / root for root in SHIPPED_ROOTS]


def _en_keys() -> set[str]:
    """The English catalog as the app merges it: the central file plus every bundled
    module's own catalog, which the module registers at startup."""
    keys: set[str] = set()
    for path in (_ROOT / "ui" / "locales" / "en.json", *_ROOT.glob("default_modules/*/*/locales/en.json")):
        keys |= set(json.loads(path.read_text(encoding="utf-8")))
    return keys


def _literal_or_prefix(node: ast.expr):
    """A refusal() first argument: an exact string literal, or - for an f-string
    whose leading parts are literal text - the literal prefix before the first
    interpolated value."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value, "exact"
    if isinstance(node, ast.JoinedStr):
        parts = []
        for value in node.values:
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                parts.append(value.value)
            else:
                break
        if parts:
            return "".join(parts), "prefix"
    return None, None


def _branches(node: ast.expr, constants: dict[str, list[ast.expr]] | None = None) -> list[ast.expr]:
    """The keys a key argument may be: each branch of a conditional; a module constant's
    string, or every value of a module dict it is looked up in; else the argument."""
    constants = constants or {}
    if isinstance(node, ast.IfExp):
        return [*_branches(node.body, constants), *_branches(node.orelse, constants)]
    if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name):
        return constants.get(f"{node.value.id}[]", [node])
    if isinstance(node, ast.Name):
        return constants.get(node.id, [node])
    return [node]


@functools.cache
def _constants(tree: ast.Module) -> dict[str, list[ast.expr]]:
    """A module's string constants by name, and its dicts of strings as ``name[]``: a value
    may name a string constant defined above it, and ``**other`` spreads a dict above it."""
    found = {}
    for stmt in tree.body:
        target = stmt.targets[0] if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 else (
            stmt.target if isinstance(stmt, ast.AnnAssign) else None)
        value = getattr(stmt, "value", None)
        if not isinstance(target, ast.Name) or value is None:
            continue
        if isinstance(value, ast.Constant) and isinstance(value.value, str):
            found[target.id] = [value]
        elif isinstance(value, ast.Dict) and value.values:
            values = [_dict_values(k, v, found) for k, v in zip(value.keys, value.values)]
            if all(v is not None for v in values):
                found[f"{target.id}[]"] = [s for v in values for s in v]
    return found


def _dict_values(key: ast.expr | None, value: ast.expr, found: dict[str, list[ast.expr]]) -> list[ast.expr] | None:
    """The string keys one entry of a module dict holds, or None when it holds another kind."""
    if isinstance(value, ast.Constant) and isinstance(value.value, str):
        return [value]
    if isinstance(value, ast.Name):
        return found.get(f"{value.id}[]" if key is None else value.id)
    return None


def _module(path: Path) -> str:
    """The dotted module a production file imports as."""
    rel = path.relative_to(_ROOT).with_suffix("")
    parts = rel.parts[2:] if rel.parts[0] == "default_modules" and len(rel.parts) > 2 else rel.parts
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


@functools.cache
def _trees() -> dict[str, tuple[Path, ast.Module]]:
    """Every production file (celerp/ and default_modules/, excluding tests) by module."""
    trees = {}
    for root in _ROOTS:
        for path in root.rglob("*.py"):
            text = str(path)
            if "/tests/" in text or path.name.startswith("test_"):
                continue
            trees[_module(path)] = (path, ast.parse(path.read_text(encoding="utf-8"), filename=text))
    return trees


@functools.cache
def _imports(tree: ast.Module) -> tuple[ast.ImportFrom, ...]:
    """Every ``from ... import`` of a module, walked once (the maker search reads them on
    every pass)."""
    return tuple(n for n in ast.walk(tree) if isinstance(n, ast.ImportFrom))


@functools.cache
def _calls(node: ast.AST) -> tuple[ast.Call, ...]:
    """Every call inside ``node``, walked once."""
    return tuple(n for n in ast.walk(node) if isinstance(n, ast.Call))


def _visible(module: str, tree: ast.Module, makers: dict[str, dict[str, int]]) -> dict[str, int]:
    """The makers a module calls by name: its own, and those it imports from another."""
    seen = dict(makers.get(module, {}))
    for node in _imports(tree):
        if node.module in makers and not node.level:
            seen.update({a.asname or a.name: makers[node.module][a.name]
                         for a in node.names if a.name in makers[node.module]})
    return seen


def _key_index(node: ast.FunctionDef, skip: int = 0) -> int | None:
    """Where ``node`` takes a positional-only ``key``, after ``skip`` leading parameters."""
    names = [a.arg for a in node.args.posonlyargs][skip:]
    return names.index("key") if "key" in names else None


def _hands_on_key(node: ast.FunctionDef, seen: dict[str, int]) -> bool:
    """Whether ``node`` passes its ``key``, as it is, to a maker it sees."""
    return any(isinstance(c.func, ast.Name) and c.func.id in seen
               and len(c.args) > seen[c.func.id] and isinstance(c.args[seen[c.func.id]], ast.Name)
               and c.args[seen[c.func.id]].id == "key" for c in _calls(node))


def _makers(trees) -> dict[str, dict[str, int]]:
    """Per module, every name that builds a refusal from the key it is given, by the key's
    position: refusal(), every KeyedRefusal subclass whose constructor takes the key, and
    every helper taking a positional-only ``key`` it hands on, as it is, to one of these
    (keyed_error, a module's refuse(key, /, **params), a factory returning a Refused
    subclass). Its callers name the key, so a call to one is a refusal call site."""
    makers: dict[str, dict[str, int]] = {"celerp.accounting_roles": {"refusal": 0}}
    refusal_classes = {"KeyedRefusal"}
    changed = True
    while changed:
        changed = False
        for module, (_path, tree) in trees.items():
            seen = _visible(module, tree, makers)
            own = makers.setdefault(module, {})
            for node in tree.body:
                index = None
                if isinstance(node, ast.ClassDef) and (node.name in refusal_classes or any(
                        (b.id if isinstance(b, ast.Name) else getattr(b, "attr", None)) in refusal_classes
                        for b in node.bases)):
                    if node.name not in refusal_classes:
                        refusal_classes.add(node.name)
                        changed = True
                    init = next((f for f in node.body if isinstance(f, ast.FunctionDef) and f.name == "__init__"), None)
                    parent = next((seen[b.id] for b in node.bases if isinstance(b, ast.Name) and b.id in seen), None)
                    index = parent if init is None else (_key_index(init, 1) if _hands_on_key(init, seen) else None)
                elif isinstance(node, ast.FunctionDef) and _hands_on_key(node, seen):
                    index = _key_index(node)
                if index is not None and own.get(node.name) != index:
                    own[node.name] = index
                    changed = True
    return makers


def _visible_constants(tree: ast.Module, trees: dict) -> dict[str, list[ast.expr]]:
    """The string constants a module reads by name: its own, and those it imports by name from
    another production module, so a key defined once and imported is read where it is used."""
    found = {}
    for node in _imports(tree):
        if node.module in trees and not node.level:
            theirs = _constants(trees[node.module][1])
            found |= {a.asname or a.name: theirs[a.name] for a in node.names if a.name in theirs}
    return found | _constants(tree)


@functools.cache
def _refusal_calls() -> tuple:
    """Every refusal call site in production code, as (file:line, key_or_prefix, kind): a
    call naming the key of a maker (_makers) it sees, outside the makers themselves."""
    trees = _trees()
    makers = _makers(trees)
    calls = []
    for module, (path, tree) in trees.items():
        seen = _visible(module, tree, makers)
        constants = _visible_constants(tree, trees)
        modules = {a.asname or a.name: f"{n.module}.{a.name}" for n in _imports(tree)
                   if n.module and not n.level for a in n.names}
        wrapped = {id(n) for f in tree.body if isinstance(f, (ast.FunctionDef, ast.ClassDef))
                   and f.name in makers[module] for n in ast.walk(f)}
        for node in _calls(tree):
            if id(node) in wrapped:
                continue
            fn = node.func
            if isinstance(fn, ast.Name):
                position = seen.get(fn.id)
            elif isinstance(fn, ast.Attribute) and isinstance(fn.value, ast.Name):
                position = makers.get(modules.get(fn.value.id, ""), {}).get(fn.attr)
            else:
                position = None
            if position is None or len(node.args) <= position:
                continue
            calls += [(f"{path.relative_to(_ROOT)}:{node.lineno}", *_literal_or_prefix(arg))
                      for arg in _branches(node.args[position], constants)]
    return tuple(calls)


def test_every_kind_of_maker_is_found():
    """The makers are found, not listed: a helper, a subclass and a factory each count."""
    makers = _makers(_trees())
    assert makers["celerp.ai.tools"]["keyed_error"] == 1 and makers["celerp.ai.tools"]["_agent_error"] == 1
    assert makers["celerp.accounting_roles"]["Refused"] == 0
    assert makers["celerp_fixed_assets.setup"]["refuse"] == 0 and makers["celerp.accounting_roles"]["refused"] == 1
    assert "refuse" not in makers["celerp_manufacturing.movements"]  # it prefixes "mfg." to the key
    assert any(site.startswith("default_modules/celerp-inventory/celerp_inventory/services.py:")
               and key == "inventory.err_restate_lineage_missing" for site, key, _kind in _refusal_calls())


# A handful of call sites build their key from a variable, not a literal, so static
# AST extraction sees neither an exact string nor an f-string literal prefix. Each is
# resolved by hand against the dict or call graph that actually supplies the key, so a
# rename of the source dict/constant without updating this list fails loudly here
# rather than silently passing an unchecked key.
def _schedule_error_keys() -> list[str]:
    """The literal key of every ScheduleError the subscriptions module raises, and of every
    declared Term (a ScheduleError raised with ``term.key`` carries one of those); one built
    from anything else fails here, so the keys a schedule refusal can carry are all checked."""
    keys = []
    for path in sorted((_ROOT / "default_modules" / "celerp-subscriptions" / "celerp_subscriptions").glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            name = getattr(node.func, "id", None) if isinstance(node, ast.Call) else None
            if name == "Term":
                key = node.args[1] if len(node.args) > 1 else next(k.value for k in node.keywords if k.arg == "key")
                assert isinstance(key, ast.Constant), f"{path.name}:{node.lineno} Term key is not a literal"
                keys.append(key.value)
            elif name == "ScheduleError":
                key = node.args[0] if node.args else None
                if isinstance(key, ast.Attribute) and key.attr == "key" and isinstance(key.value, ast.Name) \
                        and key.value.id == "term":
                    continue
                options = [key.body, key.orelse] if isinstance(key, ast.IfExp) else [key]
                assert all(isinstance(k, ast.Constant) for k in options), \
                    f"{path.name}:{node.lineno} ScheduleError key is not a literal"
                keys += [k.value for k in options]
    assert keys
    return sorted(set(keys))


def _peer_lines_keys() -> list[str]:
    """The key of every refused call in peer_lines, and of every peer_lines.checked call in any
    file importing it (checked passes its key on to refused). A key passed through by name is
    allowed only inside checked itself; one built from anything else fails here."""
    keys = []
    for root in _ROOTS:
        for path in sorted(root.rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            own = path.as_posix().endswith("celerp/services/peer_lines.py")
            imports = own or any(isinstance(n, ast.ImportFrom) and n.module == "celerp.services.peer_lines"
                                 and any(a.name == "checked" for a in n.names) for n in ast.walk(tree))
            if not imports:
                continue
            passing = {id(c) for f in ast.walk(tree) if isinstance(f, ast.FunctionDef) and f.name == "checked"
                       for c in ast.walk(f)}
            for node in ast.walk(tree):
                name = getattr(node.func, "id", None) if isinstance(node, ast.Call) else None
                at = {"checked": 2, **({"refused": 1} if own else {})}.get(name)
                if at is None or id(node) in passing:
                    continue
                key = node.args[at]
                options = [key.body, key.orelse] if isinstance(key, ast.IfExp) else [key]
                assert all(isinstance(k, ast.Constant) for k in options), \
                    f"{path.name}:{node.lineno} {name} key is not a literal"
                keys += [k.value for k in options]
    assert keys
    return sorted(set(keys))


_DYNAMIC_KEY_SITES = {
    # celerp/localization/identity.py: _refuse(key, row, ...) wraps refusal(key, row=...) for
    # the tax number row rule
    "celerp/localization/identity.py": [
        "tax_id.err_row_date", "tax_id.err_row_scheme", "tax_id.err_row_label",
        "tax_id.err_row_number", "tax_id.err_row_duplicate",
    ],
    # doc_service.py: _figure(value, service, name) names the figure an invoice lacks
    "default_modules/celerp-docs/celerp_docs/doc_service.py": [
        "connectors.figure_line", "connectors.figure_total", "connectors.figure_balance",
    ],
    # statement_reader.py: _too_long names each over-long field by its label key from _LINE_LIMITS
    # and _HEADER_LIMITS
    "default_modules/celerp-accounting/celerp_accounting/statement_reader.py": [
        "field.line_date", "label.reference", "field.fitid", "field.counterparty_account",
        "field.period_start", "field.period_end",
    ],
    # celerp/services/lot_origin.py: _refused(status, key, message) wraps refusal(key, ...)
    # for the older-stock move, undo and adjustment refusals
    "celerp/services/lot_origin.py": [
        "older_stock.move.cannot_take", "older_stock.move.invoiced", "older_stock.move.no_key",
        "older_stock.move.nothing_selected", "older_stock.move.not_placed", "older_stock.move.too_many",
        "older_stock.correct.changed_since", "older_stock.correct.no_kind",
        "older_stock.correct.no_placement", "older_stock.correct.nothing_selected", "older_stock.correct.too_many",
        "older_stock.correct.unbalanced", "older_stock.undo.done", "older_stock.undo.moved_since",
        "older_stock.undo.no_move", "posting.older_stock.never_inventory", "posting.older_stock.no_item",
        "posting.older_stock.not_in_chart",
    ],
    # celerp_backup/routes.py: export_local repeats the export's own reason, with a link to the
    # download without the cloud attachments
    "default_modules/celerp-backup/celerp_backup/routes.py": [
        "error.backup_cloud_files_unreadable", "error.backup_disk_full",
    ],
    # celerp/services/module_journals.py: _refuse(status, key, message) wraps refusal(key, ...)
    "celerp/services/module_journals.py": [
        "module_journal.accounting_off", "module_journal.caller", "module_journal.key",
        "module_journal.key_reused", "module_journal.module_off",
        "module_journal.moves_more_than_recognized", "module_journal.not_found",
        "module_journal.source", "module_journal.unbalanced", "module_journal.unknown_operation",
        "posting.destination.not_in_chart",
    ],
    # celerp/services/account_roles.py: map_added_role(..., refusal_key) refuses a turn-on under
    # the key its caller passes; every caller passes one of these literals
    "celerp/services/account_roles.py": [
        "tax.turn_on_role_unmapped", "acct.err_suspense_unmapped", "fund.turn_on_role_unmapped",
    ],
    # celerp/error_body.py: as_refusal answers a t() text as its own key's refusal; t()
    # read that key from the catalog, so there is no key here to check
    "celerp/error_body.py": [],
    # celerp/services/document_lines.py: key, text = _PROTECTED_MESSAGES[why]
    "celerp/services/document_lines.py": ["line.protected_held", "line.protected_received"],
    # default_modules/celerp-accounting/celerp_accounting/statement_lines.py: scoped(state_key=...)
    # refuses a line's status under the caller's state_key; every caller either leaves the
    # default or passes this one literal
    "default_modules/celerp-accounting/celerp_accounting/statement_lines.py": [
        "acct.err_recon_line_state", "acct.err_recon_already_unmatched",
    ],
    # default_modules/celerp-inventory/celerp_inventory/services.py: each CostRefused
    # subclass passes its literal key to Refused through super().__init__
    "default_modules/celerp-inventory/celerp_inventory/services.py": [
        "inventory.cost_total_below_landed", "inventory.cost_text_invalid",
        "inventory.cost_unit_needs_quantity", "inventory.cost_version_stale",
    ],
    # celerp/services/cogs_backfill.py: _outcome(key) for key in ("posted_one",
    # "posted_many") + _OPTIONAL_PARTS, key is f"{_NOTICE}.{key}" with _NOTICE a
    # module-level constant (non-literal first f-string segment)
    "celerp/services/cogs_backfill.py": [
        "notice.cogs_backfill.posted_one", "notice.cogs_backfill.posted_many",
        "notice.cogs_backfill.zero_cost", "notice.cogs_backfill.deferred",
        "notice.cogs_backfill.older_stock", "notice.cogs_backfill.errored",
        "notice.cogs_backfill.skipped",
    ],
    # default_modules/celerp-docs/celerp_docs/legacy_credit_notes.py: _outcome(key)
    # for key in ("settled", "restored", "voided", "double_credit", "open_credit",
    # "title", "body"), same _NOTICE-prefixed pattern
    "default_modules/celerp-docs/celerp_docs/legacy_credit_notes.py": [
        "notice.legacy_credit_notes.settled", "notice.legacy_credit_notes.restored",
        "notice.legacy_credit_notes.voided", "notice.legacy_credit_notes.double_credit",
        "notice.legacy_credit_notes.open_credit", "notice.legacy_credit_notes.title",
        "notice.legacy_credit_notes.body",
    ],
    # default_modules/celerp-docs/celerp_docs/routes.py: _undo_blocked(key, lead,
    # reasons) is called with a literal key, but the literal is at the call site of
    # the wrapper, one frame away from the refusal() call AST sees
    "default_modules/celerp-docs/celerp_docs/routes.py": [
        "docs.undo_return_blocked", "docs.undo_receipt_blocked",
    ],
    # celerp/ai/jobs.py: Job._refused(refusal) for the key _refusal() returns
    "celerp/ai/jobs.py": ["ai.job_permission_lost", "ai.job_ai_unavailable"],
    # celerp/services/auto_je.py: key = one of two literals by the document's side
    "celerp/services/auto_je.py": ["documents.err_tax_purchase_only", "documents.err_tax_sales_only"],
    # celerp_accounting/routes.py: _refuse_ineligible(reasons) for the reasons
    # _eligible_entries maps each entry to
    "default_modules/celerp-accounting/celerp_accounting/routes.py": [
        "acct.err_recon_book_entry_missing", "acct.err_recon_book_entry_no_amount",
        "acct.err_recon_book_entry_matched",
    ],
    # celerp_docs/doc_money.py: each step draft_route(state) names, nested in a refusal
    "default_modules/celerp-docs/celerp_docs/doc_money.py": [
        "documents.tax_route_available", "documents.tax_route_new", "documents.tax_route_payments",
        "documents.tax_route_return", "documents.tax_route_revert", "documents.tax_route_void",
        "documents.tax_route_void_order",
    ],
    # celerp_fixed_assets/calc/rules.py: the label of the rule a turned-off module provides,
    # nested in a refusal; the core rules' labels (a module's own are its own catalog's)
    "default_modules/celerp-fixed-assets/celerp_fixed_assets/calc/rules.py": [
        entry.label_key for entries in CORE.values() for entry in entries],
    # celerp_subscriptions/billing.py: schedule_refusal(status, exc) for the key of each
    # ScheduleError the module raises
    "default_modules/celerp-subscriptions/celerp_subscriptions/billing.py": _schedule_error_keys(),
    # celerp/services/peer_lines.py: checked(..., key) passes its key on to accounting_roles.refused
    # for the fund choice, arrival and Change fund refusals
    "celerp/services/peer_lines.py": _peer_lines_keys(),
    # celerp/services/company_handoff_sender.py: cloud_json(unconfirmed=, account_needed=) raises
    # the keys each caller passes it
    "celerp/services/company_handoff_sender.py": [
        move_requests.UNCONFIRMED, move_requests.ACCOUNT_NEEDED, export_requests.UNCONFIRMED,
        export_requests.ACCOUNT_NEEDED, "migration.xero_att_unconfirmed", "migration.xero_att_account_needed",
        "handoff.copy_unconfirmed", "handoff.account_needed"],
    # celerp/importers/results.py: a row refusal keeps the key of the refusal it already carries,
    # checked where that refusal is raised
    "celerp/importers/results.py": [],
    # celerp_fixed_assets/runs.py: _month(value, refusal) and its callers' month and period keys
    "default_modules/celerp-fixed-assets/celerp_fixed_assets/runs.py": [
        "fixed_assets.err_month_yyyy_mm", "fixed_assets.err_period_yyyy_mm"],
    # celerp_fixed_assets/upkeep.py: _whole(value, low, high, refusal) for each whole-number field
    "default_modules/celerp-fixed-assets/celerp_fixed_assets/upkeep.py": [
        "fixed_assets.err_repeat_every_months", "fixed_assets.err_lead_days_whole"],
    # celerp_fixed_assets/operations.py: disposition() refuses with the keys of its _DISPOSITIONS row
    "default_modules/celerp-fixed-assets/celerp_fixed_assets/operations.py": [
        key for no_reason, wrong_line, _kinds in _DISPOSITIONS.values() for key in (no_reason, wrong_line)],
    # celerp/services/money.py: unstorable_refusal() names a computed figure by the label key its
    # caller passes to to_stored_float (what=)
    "celerp/services/money.py": [
        "label.amount", "label.subtotal", "label.discount", "label.tax", "label.total",
        "received.th_line_total", "documents.memo_still_on_memo", "opening_tie_out.col_base_amount"],
    # celerp/ai/service.py: _parse_call passes on money.typed_float's refusal of a figure the
    # model wrote (unstorable_refusal of a typed figure)
    "celerp/ai/service.py": ["money.err_amount_too_large", "money.err_amount_unstorable"],
    # celerp_labels/service.py: label_number() names the field by its LABEL_NUMBERS label key
    "default_modules/celerp-labels/celerp_labels/service.py": [what for what, _lo, _hi in LABEL_NUMBERS.values()],
}


def test_every_exact_refusal_key_is_in_the_catalog():
    en = _en_keys()
    missing = {
        site: key for site, key, kind in _refusal_calls()
        if kind == "exact" and key not in en
    }
    assert not missing, f"refusal() call sites naming a key absent from en.json: {missing}"


def test_every_dynamic_refusal_key_is_in_the_catalog():
    en = _en_keys()
    missing = {
        site: [key for key in keys if key not in en]
        for site, keys in _DYNAMIC_KEY_SITES.items()
        if any(key not in en for key in keys)
    }
    assert not missing, f"dynamically-built refusal() keys absent from en.json: {missing}"


def test_every_prefix_refusal_key_matches_at_least_one_catalog_key():
    """An f-string key built as f"{prefix}{suffix}" can't be resolved to an exact
    string by AST alone, but a prefix with zero matching en.json keys means the
    source of the suffix and the catalog have drifted apart - at least one key
    under the prefix must exist."""
    en = _en_keys()
    dead = {
        site: prefix for site, prefix, kind in _refusal_calls()
        if kind == "prefix" and not any(k.startswith(prefix) for k in en)
    }
    assert not dead, f"refusal() key prefixes with no matching en.json key: {dead}"


def test_no_refusal_call_site_is_unresolved():
    """Every refusal() call site is accounted for by exactly one of: an exact
    literal, a literal f-string prefix, or an explicit entry in
    _DYNAMIC_KEY_SITES. A new call site with a fully dynamic key (no literal
    prefix at all) must be added to _DYNAMIC_KEY_SITES by hand, same as the four
    existing ones, so it's checked instead of silently skipped."""
    unresolved = {
        site for site, key, kind in _refusal_calls()
        if key is None and site.split(":")[0] not in _DYNAMIC_KEY_SITES
    }
    assert not unresolved, f"refusal() call sites with no resolvable key: {unresolved}"


# Files this review round converted raw-English HTTPException details to t()/refusal().
# Guards against a regression reintroducing raw English in exactly these files; it is not
# a repo-wide sweep (most of celerp/modules/*, the CLI, and other untouched files still
# raise raw English by design - module-author contract errors, internal invariants, CLI
# output - and are out of scope here).
_TOUCHED_FILES = [
    "celerp/credentials.py", "celerp/events/engine.py", "celerp/importers/tabular.py",
    "celerp/routers/auth.py", "celerp/routers/companies.py", "celerp/services/account_roles.py",
    "celerp/services/backup.py", "celerp/services/backup_import.py", "celerp/services/business_time.py",
    "celerp/services/currencies.py", "celerp/services/journal_accounts.py", "celerp/services/lot_origin.py",
    "celerp/services/payments.py",
    "default_modules/celerp-accounting/celerp_accounting/chart_rules.py",
    "default_modules/celerp-accounting/celerp_accounting/migration_sink.py",
    "default_modules/celerp-docs/celerp_docs/consignment_buy.py",
    "default_modules/celerp-docs/celerp_docs/routes.py",
    "default_modules/celerp-docs/celerp_docs/routes_payments.py",
    "default_modules/celerp-inventory/celerp_inventory/routes.py",
    "default_modules/celerp-inventory/celerp_inventory/services.py",
    "default_modules/celerp-manufacturing/celerp_manufacturing/movements.py",
    "default_modules/celerp-manufacturing/celerp_manufacturing/routes.py",
]

# Raw-English HTTPException(detail=...) texts already present in the touched files above
# before this review round, outside the scope of this round's fix (predates the merge
# base this round triaged against). Allowlisted explicitly, by file and exact text, rather
# than silently skipped, so a NEW raw detail added to one of these files - not one of
# these pre-existing lines - still fails the guard below.
_PRE_EXISTING_RAW_HTTPEXCEPTION = {
    "celerp/routers/auth.py": {
        "direct_connection_limit",
        "Invalid refresh token",
    },
}


def _httpexception_raw_details(rel_path: str):
    """Every HTTPException(detail=...) call in *rel_path* whose detail is a raw string
    or f-string literal (not a call to t()/refusal()/refuse()), as (line, text)."""
    path = _ROOT / rel_path
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel_path)
    found = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id == "HTTPException"):
            continue
        detail = next((kw.value for kw in node.keywords if kw.arg == "detail"), None)
        if detail is None:
            continue
        if isinstance(detail, ast.Call):
            fn = detail.func
            name = fn.id if isinstance(fn, ast.Name) else (
                fn.attr if isinstance(fn, ast.Attribute) else None)
            if name in ("t", "refusal", "refuse"):
                continue
        if isinstance(detail, ast.Constant) and isinstance(detail.value, str):
            text = detail.value
        elif isinstance(detail, ast.JoinedStr):
            text = "".join(v.value for v in detail.values
                           if isinstance(v, ast.Constant) and isinstance(v.value, str))
        else:
            text = None
        if text is not None and text.strip():
            found.append((node.lineno, text))
    return found


def test_no_new_raw_english_httpexception_detail_in_touched_files():
    """A raw-English HTTPException detail reaches the user in every locale verbatim.
    Review round 1 (repair) converted every one main's recent work introduced in these
    files to t()/refusal(); this guards against reintroducing one, while leaving
    pre-existing debt (_PRE_EXISTING_RAW_HTTPEXCEPTION) and untouched files (module
    loader/slots/api.py, the CLI, and similar developer-only surfaces) alone."""
    new_raw = {}
    for rel in _TOUCHED_FILES:
        allowed = _PRE_EXISTING_RAW_HTTPEXCEPTION.get(rel, set())
        bad = [(line, text) for line, text in _httpexception_raw_details(rel) if text not in allowed]
        if bad:
            new_raw[rel] = bad
    assert not new_raw, f"new raw-English HTTPException detail(s), not yet keyed: {new_raw}"


def test_the_raw_detail_allowlist_only_shrinks():
    """A pre-existing raw detail that is keyed or gone leaves the allowlist with it, so the list
    names only the debt still raised and a keyed refusal cannot slide back to raw English."""
    stale = {rel: sorted(texts - {text for _line, text in _httpexception_raw_details(rel)})
             for rel, texts in _PRE_EXISTING_RAW_HTTPEXCEPTION.items()}
    stale = {rel: texts for rel, texts in stale.items() if texts}
    assert not stale, f"allowlisted raw details no longer raised; remove them: {stale}"
