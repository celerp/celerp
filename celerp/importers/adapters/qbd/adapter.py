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
    damaged_refusal = qbd.DAMAGED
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
        """The shared coverage, each table's records openqbw could not read and the accounts whose
        balance the file does not state as blockers, and the row pages it could not decode as
        carried with loss: their records may belong to any table, and only the transactions that
        net to zero on every account could be missing from the books without a balance showing it."""
        book = ledger.book
        rows = [CIFCoverageEntry(source_type=t("migration.qbd_rejected_label", table=qbd.record_type(table)), count=count,
                                 note=t("migration.qbd_rejected_note"),
                                 coverage_class=CoverageClass.UNSUPPORTED_FINANCIAL_BLOCKER)
                for table, count in book.rejected.items()]
        if book.unstated:
            rows.append(CIFCoverageEntry(source_type=t("migration.qbd_unstated_label"), count=len(book.unstated),
                                         note=t("migration.qbd_unstated_note", accounts=", ".join(book.unstated)),
                                         coverage_class=CoverageClass.UNSUPPORTED_FINANCIAL_BLOCKER))
        if book.unread_pages:
            rows.append(CIFCoverageEntry(source_type=t(qbd.UNREAD_PAGES), count=book.unread_pages,
                                         note=t("migration.qbd_unread_pages_note"),
                                         coverage_class=CoverageClass.MAPPED_WITH_LOSS))
        return sorted(super()._coverage(ledger) + rows, key=lambda r: r.source_type)
