# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""The governed-issuance kinds of the tax_compliance slot: a module that is not Celerp's own
fills the transport, fixtures, record chain and submission kinds through the public slot path;
a module whose pack tags or minimum pack version the applied pack does not meet is refused at
install, and at start its entries are not read and governed issue is refused."""
from __future__ import annotations

from pathlib import Path
from typing import get_args

import pytest

from l10n_b_support import zz_company
from l10n_c_support import _mock_get_modules_default, module_dir, module_zip  # noqa: F401 (fixtures)
from l10n_compliance_support import MODULES, admit, zz_modules  # noqa: F401 (fixture)

GOVERNED_KINDS = ("authority_transport", "fiscal_fixtures", "record_chain", "submission_kinds")


def test_compliance_slots_open_to_non_first_party(zz_modules):
    """[S2] The four governed kinds come from non-first-party fixture modules through the slot
    reader, with the contract's answer shapes; the I-4 kinds and states are as frozen."""
    from celerp.compliance import contracts
    from celerp.compliance.answers import validate_answer
    from celerp.compliance.entries import SLOT, handler_of
    from celerp.modules.slots import SLOT_NAMES

    assert "tax_compliance" in SLOT_NAMES
    assert get_args(contracts.TaxComplianceKind) == (
        "id_validator", "legal_fields", "return_mapping", "return_exporter", "invoice_serializer",
        "authority_transport", "fiscal_fixtures", "record_chain", "submission_kinds")
    assert get_args(contracts.StatutoryOperationState) == (
        "pending", "sent", "accepted", "rejected", "outcome_unknown", "cancel_pending", "cancelled", "voided")
    owners = {(kind, key): next(iter(SLOT.registered(kind, key))) for kind, key in (
        ("authority_transport", "invoice"), ("authority_transport", "void"), ("fiscal_fixtures", "zzPH"),
        ("submission_kinds", "zzPH"), ("record_chain", "zzES"), ("authority_transport", "return"))}
    assert owners == {
        ("authority_transport", "invoice"): "celerp_l10n_zzph", ("authority_transport", "void"): "celerp_l10n_zzph",
        ("fiscal_fixtures", "zzPH"): "celerp_l10n_zzph", ("submission_kinds", "zzPH"): "celerp_l10n_zzph",
        ("record_chain", "zzES"): "celerp_l10n_zzes", ("authority_transport", "return"): "celerp_l10n_zzes"}
    assert validate_answer("fiscal_fixtures", handler_of("celerp_l10n_zzph", "fiscal_fixtures", "zzPH")())
    assert validate_answer("submission_kinds", handler_of("celerp_l10n_zzph", "submission_kinds", "zzPH")())
    assert isinstance(validate_answer("record_chain", handler_of("celerp_l10n_zzes", "record_chain", "zzES").hash_input({"n": 1}),
                                      "hash_input"), bytes)


def test_entry_handler_that_cannot_be_called_is_skipped():
    """A tax_compliance entry whose handler names a value that cannot be called is skipped with
    that reason; a callable one beside it registers."""
    from celerp.compliance.entries import SLOT

    entry = {"_module": "celerp_l10n_zzqq", "kind": "fiscal_fixtures"}
    registry = SLOT._build(({**entry, "key": "zzQQ", "handler": "math:pi"},
                            {**entry, "key": "zzQR", "handler": "math:floor"}), {})
    assert set(registry.owned) == {("fiscal_fixtures", "zzQR")}
    assert [(p["key"], p["reason"]) for p in registry.problems] == [("zzQQ", "Its handler cannot be called.")]


def test_module_pack_tag_mismatch_installs_refused(module_dir):
    """[X8] [V10] A module whose pack tags or minimum pack version the applied pack does not
    meet is refused at install with the admission notice; every V10 manifest case is refused
    naming its key."""
    from celerp.modules.importer import ModuleImportError, install_from_zip

    notice = "This module needs pack tags or version"
    for extra in ('"pack_tags": ["zz-not-in-any-pack"],', '"min_pack_version": "99.0",'):
        with pytest.raises(ModuleImportError) as refused:
            install_from_zip(module_zip(extra))
        assert notice in str(refused.value)
        assert not (module_dir / "zzph_compliance").exists()
    cases = [
        ("pack_tags", '"pack_tags": "zz",'),
        ("min_pack_version", '"min_pack_version": "soon",'),
        ("rule_changes", '"rule_changes": {},'),
        ("rule_changes", '"rule_changes": [{"version": "2", "schema_version": "1", "summary": "x"}],'),
        ("summary", '"rule_changes": [{"version": "2", "schema_version": "1", "effective": "2026-01-01", '
                    '"summary": "' + "x" * 501 + '"}],'),
        ("effective", '"rule_changes": [{"version": "3", "schema_version": "1", "effective": "2026-01-01"}, '
                      '{"version": "2", "schema_version": "1", "effective": "2026-06-01"}],'),
    ]
    for key, extra in cases:
        with pytest.raises(ModuleImportError) as refused:
            install_from_zip(module_zip(extra))
        assert key in str(refused.value), (key, str(refused.value))


def test_module_pack_needs_met_by_a_loaded_pack(monkeypatch):
    """A module whose tags and minimum version one loaded pack meets is admitted; the same
    needs above that pack's version are named."""
    from celerp import localization
    from celerp.modules.pack_admission import refusal, unmet_needs

    monkeypatch.setattr(localization, "packs", lambda: {"ZZ": {"version": "2.1", "tags": ["zz-e", "zz-x"]}})
    needs = {"pack_tags": ["zz-e"], "min_pack_version": "2.0"}
    assert unmet_needs(needs) is None and refusal(needs) is None
    assert unmet_needs({**needs, "min_pack_version": "2.2"}) == "zz-e, 2.2"


def test_a_module_that_needs_no_pack_is_admitted_with_no_pack_loaded(monkeypatch):
    """A module that declares neither pack tags nor a minimum pack version needs nothing, also on
    an install with no country pack loaded."""
    from celerp import localization
    from celerp.modules.pack_admission import refusal, unmet_needs

    monkeypatch.setattr(localization, "packs", lambda: {})
    assert unmet_needs({}) is None and refusal({}) is None
    assert unmet_needs({"pack_tags": ["zz-e"]}) == "zz-e"


async def test_module_pack_tag_mismatch_disables_slots(client, session, module_dir, monkeypatch):
    """[X8] At start a mismatched module's entries are unread: the slot answers none of its keys,
    the modules page shows the notice and a governed issue is refused naming the module."""
    import shutil

    from celerp.compliance.entries import handler_of
    from celerp.modules import loader
    from l10n_b_support import ui

    shutil.copytree(MODULES / "celerp_l10n_zzph", module_dir / "celerp_l10n_zzph",
                    ignore=shutil.ignore_patterns("__pycache__"))
    for _ in admit(monkeypatch, "celerp_l10n_zzph"):
        auth = await zz_company(client, session, "zzPH")
        assert handler_of("celerp_l10n_zzph", "authority_transport", "invoice") is not None
        manifest = next(m for m in loader._loaded if m["name"] == "celerp_l10n_zzph")
        monkeypatch.setitem(manifest, "pack_tags", ["zz-not-in-any-pack"])
        assert handler_of("celerp_l10n_zzph", "authority_transport", "invoice") is None
        page = await ui(auth, "GET", "/modules")
        assert "This module needs pack tags or version zz-not-in-any-pack" in page.text
        from celerp.compliance.guard import mismatched_modules
        assert mismatched_modules() == ["celerp_l10n_zzph"]


def test_fixture_modules_on_public_path_only():
    """The fixture modules import nothing from celerp but the public modules api."""
    for path in Path(MODULES).glob("celerp_l10n_zz*/*.py"):
        text = path.read_text()
        for line in text.splitlines():
            if "import" in line and "celerp" in line and "celerp_l10n" not in line:
                assert "celerp.modules.api" in line, (path.name, line)
