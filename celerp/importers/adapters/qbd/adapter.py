# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""The QuickBooks Desktop source: one company file (.QBW) or QuickBooks backup (.QBB) read into a Book."""

from __future__ import annotations

from celerp.importers.adapters.base import ArtifactSet, ArtifactSpec
from celerp.importers.adapters.exports import files
from celerp.importers.adapters.exports.adapter import ChosenCurrencyAdapter
from celerp.importers.adapters.exports.ledger import Ledger
from celerp.importers.adapters.qbd import book as qbd
from celerp.importers.schema import CIFCoverageEntry, CoverageClass
from ui.i18n import t


class QbdAdapter(ChosenCurrencyAdapter):
    key = qbd.SOURCE_SYSTEM
    display_name = qbd.SOURCE_NAME
    accepts_key = "migration.qbd_accepts"
    skipped = {qbd.NON_POSTING: CoverageClass.UNSUPPORTED_NONFINANCIAL}
    notes = {qbd.NON_POSTING: "migration.qbd_non_posting_note"}
    artifact_specs = (ArtifactSpec("company_file", "QuickBooks Desktop company file or backup", (".qbw", ".qbb"),
                                   files.LIMITS.file_bytes),)
    read_in = staticmethod(qbd.read_qbd)

    @staticmethod
    def matches(artifacts: ArtifactSet) -> bool:
        return len(artifacts) == 1 and qbd.matches(artifacts[0])

    def _coverage(self, ledger: Ledger) -> list[CIFCoverageEntry]:
        """The shared coverage, and each table's records openqbw could not read, as blockers."""
        rejected = [CIFCoverageEntry(source_type=t("migration.qbd_rejected_label", table=table), count=count,
                                     coverage_class=CoverageClass.UNSUPPORTED_FINANCIAL_BLOCKER,
                                     note=t("migration.qbd_rejected_note"))
                    for table, count in ledger.book.rejected.items()]
        return sorted(super()._coverage(ledger) + rejected, key=lambda r: r.source_type)
