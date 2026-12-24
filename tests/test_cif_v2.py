# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""The migration Celerp Import Format, version 2: strict Decimal money, balanced
journals, unambiguous dates, provenance on every entity, one migration version,
and explicit precision-aware reconciliation tolerances."""

from __future__ import annotations

import re
import subprocess
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import BaseModel, ValidationError

from celerp.importers.adapters.base import MigrationDecisions
from celerp.importers.schema import (
    MIGRATION_CIF_VERSION,
    CIFAccount,
    CIFCompanyProfile,
    CIFDocument,
    CIFImportBundle,
    CIFImportManifest,
    CIFInventoryAdjustment,
    CIFJournalEntry,
    CIFMode,
    CIFSourceRecord,
    CIFTolerance,
    ReconciliationExpectation,
    ReconciliationMeasure,
)
from fixtures.manager_io.support import BASIC, adapter, artifact

REPO = Path(__file__).resolve().parents[1]
FULL = MigrationDecisions(mode=CIFMode.FULL_HISTORY)
PROVENANCE = {"source_system": "manager_io", "source_type": "Journal", "source_external_id": "j-1"}


def _journal(**overrides) -> dict:
    return {**PROVENANCE, "entry_date": "2026-01-31", "lines": [
        {"account_external_id": "cash", "debit": "10.00"},
        {"account_external_id": "sales", "credit": "10.00"},
    ], **overrides}


def _manifest(**overrides) -> dict:
    return {"source": "books", "source_system": "manager_io", "adapter_version": "1",
            "exported_at": "2026-04-01T00:00:00+00:00", "bundle": {}, **overrides}


def _bundle_entity_models() -> list[type[BaseModel]]:
    models = []
    for name, field in CIFImportBundle.model_fields.items():
        annotation = field.annotation
        args = getattr(annotation, "__args__", ())
        model = next((a for a in args if isinstance(a, type) and issubclass(a, BaseModel)), annotation)
        models.append(model)
    return models


def test_cif_v2_decimal_and_balanced_journal_validation():
    entry = CIFJournalEntry.model_validate(_journal())
    assert entry.lines[0].debit == Decimal("10.00")
    assert isinstance(entry.lines[0].debit, Decimal)

    for bad in (float("nan"), float("inf"), "NaN", "Infinity", "-Infinity", 10.0, True):
        with pytest.raises(ValidationError):
            CIFJournalEntry.model_validate(_journal(lines=[
                {"account_external_id": "cash", "debit": bad},
                {"account_external_id": "sales", "credit": "10.00"},
            ]))

    with pytest.raises(ValidationError, match="unbalanced"):
        CIFJournalEntry.model_validate(_journal(lines=[
            {"account_external_id": "cash", "debit": "10.00"},
            {"account_external_id": "sales", "credit": "9.99"},
        ]))
    with pytest.raises(ValidationError, match="exactly one of debit or credit"):
        CIFJournalEntry.model_validate(_journal(lines=[
            {"account_external_id": "cash", "debit": "10.00", "credit": "10.00"},
            {"account_external_id": "sales", "credit": "0"},
        ]))

    for ambiguous in ("01/02/2026", "2026/01/31", "31-01-2026", "Jan 31 2026", "2026-01-31T10:00"):
        with pytest.raises(ValidationError):
            CIFJournalEntry.model_validate(_journal(entry_date=ambiguous))
    with pytest.raises(ValidationError):
        CIFInventoryAdjustment.model_validate({**PROVENANCE, "kind": "opening", "adjustment_date": "02/01/2026",
                                               "item_external_id": "i-1", "quantity": "1"})
    with pytest.raises(ValidationError):
        CIFImportManifest.model_validate(_manifest(exported_at="04/01/2026"))

    models = _bundle_entity_models()
    assert CIFCompanyProfile in models and CIFDocument in models and CIFJournalEntry in models
    for model in models:
        assert issubclass(model, CIFSourceRecord), model
        for name in ("source_system", "source_type", "source_external_id"):
            assert model.model_fields[name].is_required(), (model, name)
    for name in ("source_system", "source_type", "source_external_id"):
        with pytest.raises(ValidationError):
            CIFAccount.model_validate({**{k: v for k, v in PROVENANCE.items() if k != name},
                                       "name": "Cash", "account_type": "asset"})
        with pytest.raises(ValidationError):
            CIFAccount.model_validate({**PROVENANCE, name: "", "name": "Cash", "account_type": "asset"})


def _python_sources() -> list[Path]:
    listed = subprocess.run(["git", "ls-files", "*.py"], cwd=REPO, capture_output=True, text=True, check=True)
    return [REPO / p for p in listed.stdout.split() if "/migrations/versions/" not in p]


def test_the_migration_manifest_is_cif_v3_and_each_version_is_defined_once():
    manifest = adapter().build_manifest([artifact(BASIC)], FULL)
    assert manifest.cif_version == MIGRATION_CIF_VERSION == "3"
    assert CIFImportManifest.model_validate(manifest.model_dump()).bundle == manifest.bundle

    # The CIF v1 bundle entities keyed themselves by a bare `external_id`; migration entities have none.
    for model in _bundle_entity_models():
        assert "external_id" not in model.model_fields, model

    for constant in ("CIF_VERSION", "MIGRATION_CIF_VERSION"):
        definition = re.compile(rf"^\s*{constant}\s*=", re.M)
        defined_in = [path.relative_to(REPO).as_posix() for path in _python_sources()
                      if definition.search(path.read_text(encoding="utf-8", errors="replace"))]
        assert defined_in == ["celerp/importers/schema.py"], constant


def test_reconciliation_requires_explicit_tolerance_rule():
    from celerp.services.migrations import _row

    with pytest.raises(ValidationError):
        ReconciliationExpectation(measure="ar_control", expected=Decimal("1"))
    for generic in ({"kind": "percent", "percent": "0.5"}, {"kind": "exact", "percent": "0.5"},
                    {"kind": "currency_rounding", "currency": "USD", "precision": 2, "percent": "1"}):
        with pytest.raises(ValidationError):
            CIFTolerance.model_validate(generic)
    with pytest.raises(ValidationError, match="names its currency and precision"):
        CIFTolerance(kind="currency_rounding", max_units=1)
    with pytest.raises(ValidationError, match="names its currency and precision"):
        CIFTolerance(kind="currency_rounding", currency="USD", max_units=1)
    with pytest.raises(ValidationError, match="takes no currency, precision or allowance"):
        CIFTolerance(kind="exact", max_units=1)

    rounding = CIFTolerance(kind="currency_rounding", currency="JPY", precision=0, max_units=1)

    def expectation(expected: str, tolerance: CIFTolerance) -> ReconciliationExpectation:
        return ReconciliationExpectation(measure=ReconciliationMeasure.BANK_CASH, key="bank-1",
                                         currency="JPY", expected=Decimal(expected), tolerance=tolerance)

    accepted = _row(expectation("1000", rounding), Decimal("1001"))
    assert accepted["result"] == "rounding"
    assert accepted["rule"] == "within 1 JPY"
    assert accepted["difference"] == "1"
    assert _row(expectation("1000", rounding), Decimal("1002"))["result"] == "fail"
    assert _row(expectation("1000", rounding), Decimal("1000"))["result"] == "pass"
    cents = CIFTolerance(kind="currency_rounding", currency="USD", precision=2, max_units=1)
    row = _row(expectation("10.00", cents), Decimal("10.01"))
    assert (row["result"], row["rule"], row["difference"]) == ("rounding", "within 0.01 USD", "0.01")
    exact = _row(expectation("10.00", CIFTolerance(kind="exact")), Decimal("10.01"))
    assert (exact["result"], exact["rule"]) == ("fail", "exact")

    rows = adapter().source_expectations([artifact(BASIC)], FULL).expectations
    assert rows
    for row in rows:
        tol = row.tolerance
        assert tol.kind in ("exact", "currency_rounding"), row
        if tol.kind == "currency_rounding":
            assert tol.currency == row.currency and tol.precision is not None, row


def test_a_migration_item_starts_only_in_a_status_the_item_writer_accepts():
    # One allowlist decides both what a manifest may carry and what the inventory writer
    # imports, so a manifest never holds an item the writer would reject mid-run.
    from celerp.importers.schema import IMPORT_ITEM_STATUSES, CIFItem
    from celerp_inventory import services

    assert services.IMPORT_ITEM_STATUSES is IMPORT_ITEM_STATUSES
    item = {**PROVENANCE, "source_type": "InventoryItem", "name": "Widget"}
    assert [CIFItem.model_validate({**item, "status": s}).status for s in IMPORT_ITEM_STATUSES] == [
        "available", "draft", "archived"]
    for lifecycle in ("memo_out", "production", "sold", "void", "merged"):
        with pytest.raises(ValidationError, match="status"):
            CIFItem.model_validate({**item, "status": lifecycle})


@pytest.mark.parametrize("expected,actual,shown", [
    ("57.00", "57.0", ("57.00", "57.00", "0.00")),
    ("57.0", "57.125", ("57.000", "57.125", "0.125")),
    ("12", "12", ("12", "12", "0")),
])
def test_a_verify_row_writes_its_three_figures_to_the_same_decimal_places(expected, actual, shown):
    """The source figure, Celerp's figure and their difference are written to one
    number of decimal places, the most any of them carries, so the verify table never
    shows 57.00 beside 57.0 and never hides a difference by rounding it away."""
    from celerp.services.migrations import _row

    row = _row(ReconciliationExpectation(measure=ReconciliationMeasure.BANK_CASH, key="bank-1",
                                         currency="USD", expected=Decimal(expected),
                                         tolerance=CIFTolerance(kind="exact")), Decimal(actual))
    assert (row["source"], row["celerp"], row["difference"]) == shown


@pytest.mark.parametrize("expected,actual,reported", [
    (None, Decimal("10"), True),    # the source does not state the figure
    (None, None, False),
    (Decimal("0"), None, True),     # Celerp holds the record but cannot state the figure
    (Decimal("10"), None, True),
])
def test_a_figure_either_side_cannot_state_fails_and_cannot_be_accepted(expected, actual, reported):
    """An unknown figure is never a pass, never not-applicable, and never a difference a person may accept."""
    from celerp.services.migrations import _row, reviewable_differences

    row = _row(ReconciliationExpectation(measure=ReconciliationMeasure.BANK_NATIVE, key="bank-1", currency="EUR",
                                         expected=expected, tolerance=CIFTolerance(kind="exact")), actual, reported)
    assert row["result"] == "fail"
    assert not reviewable_differences({"rows": [row], "blockers": 1})
