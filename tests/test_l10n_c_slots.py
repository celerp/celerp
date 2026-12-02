# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""The governed-issuance kinds of the tax_compliance slot: a module that is not Celerp's own
fills the transport, fixtures, record chain and submission kinds through the public slot path;
a module whose pack tags or minimum pack version the applied pack does not meet is refused at
install, and at start its entries are not read and governed issue is refused."""
from __future__ import annotations

import io
import zipfile
from pathlib import Path
from typing import get_args

import pytest

from l10n_b_support import zz_company
from l10n_compliance_support import MODULES, admit, zz_modules  # noqa: F401 (fixture)

GOVERNED_KINDS = ("authority_transport", "fiscal_fixtures", "record_chain", "submission_kinds")


def _module_zip(manifest_extra: str) -> bytes:
    """The zzPH fixture module, renamed as a module of the user's own, as a zip whose manifest
    gains ``manifest_extra`` keys."""
    buf = io.BytesIO()
    root = MODULES / "celerp_l10n_zzph"
    with zipfile.ZipFile(buf, "w") as zf:
        for path in root.glob("*.py"):
            text = path.read_text()
            if path.name == "__init__.py":
                text = text.replace('"version": "0.1.0",', '"version": "0.1.0",\n    ' + manifest_extra, 1)
            zf.writestr(f"zzph_compliance/{path.name}", text.replace("celerp_l10n_zzph", "zzph_compliance"))
    return buf.getvalue()


@pytest.fixture()
def module_dir(tmp_path, monkeypatch):
    d = tmp_path / "modules"
    d.mkdir()
    monkeypatch.setenv("MODULE_DIR", str(d))
    return d


def test_compliance_slots_open_to_non_first_party(zz_modules):
    """[S2] The four governed kinds come from non-first-party fixture modules through the slot
    reader, with the contract's answer shapes; the I-4 kinds and states are as frozen."""
    from celerp.compliance import contracts
    from celerp.compliance.answers import validate_answer
    from celerp.compliance.entries import SLOT
    from celerp.modules.slots import SLOT_NAMES

    assert "tax_compliance" in SLOT_NAMES
    assert get_args(contracts.TaxComplianceKind) == (
        "id_validator", "legal_fields", "return_mapping", "return_exporter", "invoice_serializer",
        "authority_transport", "fiscal_fixtures", "record_chain", "submission_kinds")
    assert get_args(contracts.StatutoryOperationState) == (
        "pending", "sent", "accepted", "rejected", "outcome_unknown", "cancel_pending", "cancelled", "voided")
    owners = {(kind, key): SLOT.module_of(kind, key)[0] for kind, key in (
        ("authority_transport", "invoice"), ("authority_transport", "void"), ("fiscal_fixtures", "zzPH"),
        ("submission_kinds", "zzPH"), ("record_chain", "zzES"), ("authority_transport", "return"))}
    assert owners == {
        ("authority_transport", "invoice"): "celerp_l10n_zzph", ("authority_transport", "void"): "celerp_l10n_zzph",
        ("fiscal_fixtures", "zzPH"): "celerp_l10n_zzph", ("submission_kinds", "zzPH"): "celerp_l10n_zzph",
        ("record_chain", "zzES"): "celerp_l10n_zzes", ("authority_transport", "return"): "celerp_l10n_zzes"}
    assert validate_answer("fiscal_fixtures", SLOT.get("fiscal_fixtures", "zzPH")())
    assert validate_answer("submission_kinds", SLOT.get("submission_kinds", "zzPH")())
    assert isinstance(validate_answer("record_chain", SLOT.get("record_chain", "zzES").hash_input({"n": 1}),
                                      "hash_input"), bytes)


def test_module_pack_tag_mismatch_installs_refused(module_dir):
    """[X8] [V10] A module whose pack tags or minimum pack version the applied pack does not
    meet is refused at install with the admission notice; every V10 manifest case is refused
    naming its key."""
    from celerp.modules.importer import ModuleImportError, install_from_zip

    notice = "This module needs pack tags or version"
    for extra in ('"pack_tags": ["zz-not-in-any-pack"],', '"min_pack_version": "99.0",'):
        with pytest.raises(ModuleImportError) as refused:
            install_from_zip(_module_zip(extra))
        assert notice in str(refused.value)
        assert not (module_dir / "zzph_compliance").exists()
    cases = {
        "pack_tags": '"pack_tags": "zz",',
        "min_pack_version": '"min_pack_version": "soon",',
        "rule_changes": '"rule_changes": [{"version": "2", "schema_version": "1", "summary": "x"}],',
        "summary": '"rule_changes": [{"version": "2", "schema_version": "1", "effective": "2026-01-01", '
                   '"summary": "' + "x" * 501 + '"}],',
        "effective": '"rule_changes": [{"version": "3", "schema_version": "1", "effective": "2026-01-01"}, '
                     '{"version": "2", "schema_version": "1", "effective": "2026-06-01"}],',
    }
    for key, extra in cases.items():
        with pytest.raises(ModuleImportError) as refused:
            install_from_zip(_module_zip(extra))
        assert key in str(refused.value), (key, str(refused.value))


async def test_module_pack_tag_mismatch_disables_slots(client, session, monkeypatch):
    """[X8] At start a mismatched module's entries are unread: the slot answers none of its keys,
    the modules page shows the notice and a governed issue is refused naming the module."""
    import sys

    from celerp.compliance.entries import SLOT
    from l10n_b_support import ui

    monkeypatch.syspath_prepend(str(MODULES))
    import celerp_l10n_zzph
    assert celerp_l10n_zzph.__name__ in sys.modules
    monkeypatch.setitem(celerp_l10n_zzph.PLUGIN_MANIFEST, "pack_tags", ["zz-not-in-any-pack"])
    for _ in admit(monkeypatch, "celerp_l10n_zzph"):
        auth = await zz_company(client, session, "zzPH")
        assert SLOT.get("authority_transport", "invoice") is None
        page = await ui(auth, "GET", "/settings/modules")
        assert "This module needs pack tags or version" in page.text
        from celerp.compliance.guard import mismatched_modules
        assert mismatched_modules() == ["celerp_l10n_zzph"]


def test_fixture_modules_on_public_path_only():
    """The fixture modules import nothing from celerp but the public modules api."""
    for path in Path(MODULES).glob("celerp_l10n_zz*/*.py"):
        text = path.read_text()
        for line in text.splitlines():
            if "import" in line and "celerp" in line and "celerp_l10n" not in line:
                assert "celerp.modules.api" in line, (path.name, line)
