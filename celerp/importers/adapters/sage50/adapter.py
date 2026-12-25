# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""The Sage 50 / Peachtree source: one company backup (.ptb) read into a Book."""

from __future__ import annotations

from celerp.importers.adapters.base import Artifact, ArtifactSet, ArtifactSpec
from celerp.importers.adapters.exports import steps
from celerp.importers.adapters.exports.adapter import ChosenCurrencyAdapter
from celerp.importers.adapters.exports.book import Book
from celerp.importers.adapters.exports.ledger import Ledger
from celerp.importers.adapters.sage50 import book as ptb
from celerp.importers.schema import CIFCoverageEntry, CoverageClass
from ui.i18n import t

BLOCKER = CoverageClass.UNSUPPORTED_FINANCIAL_BLOCKER


class Sage50Adapter(ChosenCurrencyAdapter):
    key = ptb.SOURCE_SYSTEM
    display_name = ptb.SOURCE_NAME
    damaged_refusal = ptb.DAMAGED
    accepts_key = "migration.sage50_accepts"
    skipped = {ptb.QUOTE: CoverageClass.UNSUPPORTED_NONFINANCIAL, ptb.BEGINNING: BLOCKER, ptb.VOIDED: BLOCKER,
               ptb.RETAINAGE: BLOCKER, ptb.PREPAYMENT: BLOCKER, ptb.UNMATCHED: BLOCKER}
    notes = {ptb.QUOTE: "migration.sage50_quote_note", ptb.BEGINNING: "migration.sage50_beginning_note",
             ptb.VOIDED: "migration.sage50_voided_note", ptb.RETAINAGE: "migration.sage50_retainage_note",
             ptb.PREPAYMENT: "migration.sage50_prepayment_note", ptb.UNMATCHED: "migration.sage50_unmatched_note"}
    artifact_specs = (ArtifactSpec("backup", "Sage 50 backup", (".ptb",), ptb.MAX_BACKUP_BYTES),)

    @staticmethod
    def matches(artifacts: ArtifactSet) -> bool:
        return len(artifacts) == 1 and ptb.matches(artifacts[0])

    @staticmethod
    def read_in(artifact: Artifact, currency: str | None) -> Book:
        """The books, with the beginning balances as the journal that opens them."""
        book = ptb.read_ptb(artifact, currency)
        if opening := steps.opening_journal(book):
            book.journals.insert(0, opening)
        return book

    def _coverage(self, ledger: Ledger) -> list[CIFCoverageEntry]:
        """The shared coverage, and each field of a type the reader does not know, with the
        records holding it (each record is still read)."""
        unread = [CIFCoverageEntry(source_type=label, count=count, coverage_class=CoverageClass.UNSUPPORTED_NONFINANCIAL,
                                   note=t("migration.sage50_unread_note"))
                  for label, count in ledger.book.unread.items()]
        return sorted(super()._coverage(ledger) + unread, key=lambda r: r.source_type)
