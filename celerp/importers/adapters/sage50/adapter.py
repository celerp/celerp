# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""The Sage 50 / Peachtree source: one company backup (.ptb) read into a Book."""

from __future__ import annotations

from celerp.importers.adapters.base import (
    ArtifactSet,
    ArtifactSpec,
    MappingQuestion,
    MigrationDecisions,
)
from celerp.importers.adapters.exports import steps
from celerp.importers.adapters.exports.adapter import BookSourceAdapter
from celerp.importers.adapters.exports.book import Book
from celerp.importers.adapters.exports.ledger import Ledger
from celerp.importers.adapters.sage50 import book as ptb
from celerp.importers.schema import CIFCoverageEntry, CIFImportManifest, CoverageClass, ReconciliationExpectations
from ui.i18n import t

BLOCKER = CoverageClass.UNSUPPORTED_FINANCIAL_BLOCKER


class Sage50Adapter(BookSourceAdapter):
    key = ptb.SOURCE_SYSTEM
    display_name = ptb.SOURCE_NAME
    accepts_key = "migration.sage50_accepts"
    skipped = {ptb.QUOTE: CoverageClass.UNSUPPORTED_NONFINANCIAL, ptb.BEGINNING: BLOCKER, ptb.VOIDED: BLOCKER,
               ptb.RETAINAGE: BLOCKER, ptb.PREPAYMENT: BLOCKER, ptb.UNMATCHED: BLOCKER}
    notes = {ptb.QUOTE: "migration.sage50_quote_note", ptb.BEGINNING: "migration.sage50_beginning_note",
             ptb.VOIDED: "migration.sage50_voided_note", ptb.RETAINAGE: "migration.sage50_retainage_note",
             ptb.PREPAYMENT: "migration.sage50_prepayment_note", ptb.UNMATCHED: "migration.sage50_unmatched_note"}
    artifact_specs = (ArtifactSpec("backup", "Sage 50 backup (.ptb)", (".ptb",), ptb.MAX_MEMBER_BYTES),)

    @staticmethod
    def matches(artifacts: ArtifactSet) -> bool:
        return len(artifacts) == 1 and ptb.matches(artifacts[0])

    def _book(self, artifacts: ArtifactSet, decisions: MigrationDecisions) -> Book:
        """The books in the chosen currency, every amount checked against it, with the beginning
        balances as the journal that opens them; before a currency is chosen, in none."""
        currency = decisions.mappings.get(ptb.CURRENCY_QUESTION)
        book = ptb.read_ptb(artifacts[0], currency)
        if opening := ptb.opening_journal(book):
            book.journals.insert(0, opening)
        if currency:
            steps.check_precision(book)
        return book

    def _questions(self, book: Book) -> tuple[MappingQuestion, ...]:
        return (ptb.question(book.base or None),)

    def _coverage(self, ledger: Ledger) -> list[CIFCoverageEntry]:
        """The shared coverage, and each field of a type the reader does not know, with the
        records holding it (each record is still read)."""
        unread = [CIFCoverageEntry(source_type=label, count=count, coverage_class=CoverageClass.UNSUPPORTED_NONFINANCIAL,
                                   note=t("migration.sage50_unread_note"))
                  for label, count in ledger.book.unread.items()]
        return sorted(super()._coverage(ledger) + unread, key=lambda r: r.source_type)

    def build_manifest(self, artifacts: ArtifactSet, decisions: MigrationDecisions) -> CIFImportManifest:
        ptb.chosen_currency(decisions)
        return super().build_manifest(artifacts, decisions)

    def source_expectations(self, artifacts: ArtifactSet, decisions: MigrationDecisions) -> ReconciliationExpectations:
        ptb.chosen_currency(decisions)
        return super().source_expectations(artifacts, decisions)
