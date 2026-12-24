# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Book source adapters: one source file in, one CIF manifest out. Each source names its
one artifact spec, its reader, the records its reader counts but does not carry, and its
display name.

Every step that reads the file passes one conversion boundary: a value the reader cannot
convert (CONVERSION_ERRORS) refuses the file as damaged, in the user's language, never as a
server error."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timezone
from typing import TypeVar

from celerp.importers.adapters.base import (
    CONVERSION_ERRORS,
    Artifact,
    ArtifactSet,
    ArtifactSpec,
    CURRENCY_QUESTION,
    DetectionResult,
    MappingQuestion,
    MigrationDecisions,
    ScanError,
    SourceRevisionError,
    SourceScan,
)
from celerp.importers.adapters.exports import files, qbo, steps, xero
from celerp.importers.adapters.exports.book import Book
from celerp.importers.adapters.exports.bundle import Source, build_bundle, coverage
from celerp.importers.adapters.exports.ledger import Ledger, build_ledger
from celerp.importers.adapters.exports.reconcile import expectations_from
from celerp.importers.schema import (
    CIFCoverageEntry,
    CIFImportManifest,
    CIFMode,
    CoverageClass,
    ReconciliationExpectations,
)
from celerp.services.periods import FISCAL_YEAR_START_LABELS, FISCAL_YEAR_STARTS
from ui.i18n import t

DAMAGED = "migration.err_export_damaged"
SOURCE_CURRENCY = "migration.err_source_currency"
SOURCE_PRECISION = "migration.err_source_precision"
T = TypeVar("T")


class BookSourceAdapter:
    """One source read into a Book from its one native file. A subclass names the source."""
    key: str
    display_name: str
    accepts_key: str
    # Each refusal a source shares with the others, worded with that source's own way out: a file
    # that does not convert, a currency Celerp does not know, an amount finer than its currency keeps.
    damaged_refusal = DAMAGED
    currency_refusal = "migration.err_export_currency"
    precision_refusal = SOURCE_PRECISION
    read: Callable[[ArtifactSet], Book]            # the source's reader
    matches: Callable[[ArtifactSet], bool]         # whether the uploaded file is laid out as this source's
    artifact_specs: tuple[ArtifactSpec, ...]       # the source's one native file
    # Raised whenever what the adapter builds from the same file changes: an interrupted run
    # resumes only under the version it started with (pinned in tests/test_adapter_output_pins.py).
    adapter_version = "2"
    # Records the export counts but no migration carries, by coverage label, and the catalog
    # note that says why for any of them.
    skipped: dict[str, CoverageClass] = {}
    notes: dict[str, str] = {}

    @property
    def accepts(self) -> str:
        return t(self.accepts_key)

    def _guarded(self, step: Callable[[], T]) -> T:
        """The conversion boundary every step that reads the set passes."""
        try:
            return step()
        except CONVERSION_ERRORS as exc:
            raise SourceRevisionError(t(self.damaged_refusal, source=self.display_name)) from exc

    def _book(self, artifacts: ArtifactSet, decisions: MigrationDecisions) -> Book:
        """The set's books as the decisions read them, every amount checked against its currency.
        A source that asks a question reads its answer here."""
        book = self.read(artifacts)
        steps.check_precision(book, self.currency_refusal, self.precision_refusal)
        return book

    def _questions(self, book: Book) -> tuple[MappingQuestion, ...]:
        """What the user must decide about the set before it is imported; most sources ask nothing."""
        return ()

    def _decided(self, artifacts: ArtifactSet, decisions: MigrationDecisions) -> tuple[Book, Ledger]:
        """The set read with every decision an import needs made; most sources need none."""
        return self._read(artifacts, decisions)

    def _read(self, artifacts: ArtifactSet, decisions: MigrationDecisions) -> tuple[Book, Ledger]:
        def read() -> tuple[Book, Ledger]:
            book = self._book(artifacts, decisions)
            return book, build_ledger(book, decisions)
        return self._guarded(read)

    def _coverage(self, ledger: Ledger) -> list[CIFCoverageEntry]:
        return coverage(ledger, self.skipped, self.notes)

    def detect(self, artifacts: ArtifactSet) -> DetectionResult:
        return DetectionResult(self._guarded(lambda: self.matches(artifacts)))

    def inspect(self, artifacts: ArtifactSet, answers: dict[str, str] | None = None) -> SourceScan:
        # A source that asks a question reads the file under the answers given so far.
        book, ledger = self._read(artifacts, MigrationDecisions(CIFMode.FULL_HISTORY, mappings=dict(answers or {})))
        dated = sorted(j.date for j in book.journals)
        features = [name for name, present in (
            ("foreign_currency", any(book.is_foreign(c) for c in book.currencies)),
            ("inventory", bool(book.items)), ("tax", bool(book.tax_codes)),
        ) if present]
        return SourceScan(
            source_system=self.key, source_schema_version=None,
            company_name=book.company_name or None, base_currency=book.base or None,
            period_start=dated[0] if dated else None, period_end=dated[-1] if dated else None,
            currencies=tuple(sorted(book.currencies)), object_counts=dict(book.object_counts),
            features=tuple(features), coverage=tuple(self._coverage(ledger)), questions=self._questions(book),
        )

    def build_manifest(self, artifacts: ArtifactSet, decisions: MigrationDecisions) -> CIFImportManifest:
        book, ledger = self._decided(artifacts, decisions)
        return self._guarded(lambda: self._manifest(artifacts, decisions, book, ledger))

    def _manifest(self, artifacts: ArtifactSet, decisions: MigrationDecisions, book: Book,
                  ledger: Ledger) -> CIFImportManifest:
        return CIFImportManifest(
            source=book.company_name or artifacts[0].original_name,
            source_system=self.key,
            source_schema_version=None,
            adapter_version=self.adapter_version,
            mode=decisions.mode,
            cutover_date=decisions.cutover_date if decisions.mode == CIFMode.CUTOVER else None,
            exported_at=datetime.now(timezone.utc),
            bundle=build_bundle(ledger, Source(self.key)),
            coverage=self._coverage(ledger),
            reconciliation_expectations=expectations_from(book, ledger),
        )

    def source_expectations(self, artifacts: ArtifactSet, decisions: MigrationDecisions) -> ReconciliationExpectations:
        book, ledger = self._decided(artifacts, decisions)
        return self._guarded(lambda: expectations_from(book, ledger))

    def read_attachment(self, artifacts: ArtifactSet, decisions: MigrationDecisions, key: str) -> bytes:
        """A book source file carries no attachments."""
        raise ScanError(t("migration.err_attachment_not_found"))


class ChosenCurrencyAdapter(BookSourceAdapter):
    """A source whose file names no currency Celerp can rely on: the scan asks which currency the
    books are kept in, and the currency of each bank account the file leaves open; nothing is built
    until every one is answered, and every amount is checked against its currency."""
    read_in: Callable[[Artifact, str | None], Book]  # the file's books in a currency, "" or None before one is chosen
    currency_refusal = SOURCE_CURRENCY
    precision_refusal = "migration.err_export_precision"  # the way out is choosing the currency the books are kept in

    def _book(self, artifacts: ArtifactSet, decisions: MigrationDecisions) -> Book:
        """The books in the currency chosen for them, each open bank in the one chosen for it; before
        the books' currency is chosen, in the one the file suggests, whose places decide nothing."""
        currency = decisions.mappings.get(CURRENCY_QUESTION)
        book = self.read_in(artifacts[0], currency)
        steps.decide_banks(book, decisions.mappings)
        if currency:
            steps.check_precision(book, self.currency_refusal, self.precision_refusal)
        return book

    def _questions(self, book: Book) -> tuple[MappingQuestion, ...]:
        return (steps.currency_question(book.base or None), *steps.bank_questions(book))

    def _decided(self, artifacts: ArtifactSet, decisions: MigrationDecisions) -> tuple[Book, Ledger]:
        steps.chosen_currency(decisions)
        book, ledger = self._read(artifacts, decisions)
        steps.require_decided_banks(book)
        return book, ledger


class XeroAdapter(BookSourceAdapter):
    key = xero.SOURCE_SYSTEM
    display_name = xero.SOURCE_NAME
    accepts_key = "migration.xero_accepts"
    damaged_refusal = xero.DAMAGED
    currency_refusal = SOURCE_CURRENCY
    skipped = {xero.DELETED: CoverageClass.IGNORED_NON_BUSINESS, xero.TRANSFER: CoverageClass.MAPPED_WITH_LOSS}
    notes = {xero.TRANSFER: "migration.coverage_xero_transfer_note"}
    read = staticmethod(xero.read_xero)
    matches = staticmethod(xero.matches)
    artifact_specs = (ArtifactSpec("snapshot", "Xero snapshot", (".json",), xero.MAX_SNAPSHOT_BYTES),)

    def _coverage(self, ledger: Ledger) -> list[CIFCoverageEntry]:
        """The adjustment row names every account it brings to Xero's trial balance, by date and
        amount. When Xero gave no financial year end, a row says which fiscal year start the trial
        balances were read under and how to change it. Records Xero would not share are named
        without a count. Accounts Xero's trial balance left out while the ledger carries a balance
        in them are named with that balance and day, left for the person to review, as are the days
        whose trial balance lists no account while the records have activity up to them, and the
        currency gains no record explains, by day, account and amount."""
        accounts = ledger.book.accounts
        lines = "; ".join(f"{j.date.isoformat()}: {ln.account} {accounts[ln.account].name} {ln.amount}"
                          for j in ledger.journals.values() if j.source == xero.ADJUSTMENT for ln in j.lines)
        rows = [row.model_copy(update={"coverage_class": CoverageClass.MAPPED_WITH_LOSS,
                                       "note": t("migration.coverage_xero_adjustment_note", lines=lines)})
                if row.source_type == xero.ADJUSTMENT else row for row in super()._coverage(ledger)]
        if start := ledger.book.year_start_assumed:
            label = t(FISCAL_YEAR_START_LABELS[FISCAL_YEAR_STARTS[start - 1]])
            rows.append(CIFCoverageEntry(source_type=xero.YEAR_END, count=1,
                                         coverage_class=CoverageClass.MAPPED_WITH_LOSS,
                                         note=t(xero.YEAR_END_NOTE, start=label)))
        for label, note, days in ((xero.UNSTATED, xero.UNSTATED_NOTE, ledger.book.unstated),
                                  (xero.UNEXPLAINED, xero.UNEXPLAINED_NOTE, ledger.book.unexplained)):
            if days:
                lines = "; ".join(f"{on.isoformat()}: {steps.account_label(ledger.book, code)} {amount}"
                                  for on, held in sorted(days.items()) for code, amount in held.items())
                rows.append(CIFCoverageEntry(source_type=label, count=sum(map(len, days.values())),
                                             coverage_class=CoverageClass.MAPPED_WITH_LOSS, note=t(note, lines=lines)))
        if unevidenced := ledger.book.unevidenced:
            rows.append(CIFCoverageEntry(source_type=xero.UNEVIDENCED, count=len(unevidenced),
                                         coverage_class=CoverageClass.MAPPED_WITH_LOSS,
                                         note=t(xero.UNEVIDENCED_NOTE, dates=", ".join(on.isoformat() for on in unevidenced))))
        rows += [CIFCoverageEntry(source_type=name, count=None, coverage_class=CoverageClass.MAPPED_WITH_LOSS,
                                  note=t(xero.REFUSED_NOTE)) for name in ledger.book.unreadable]
        return sorted(rows, key=lambda r: r.source_type)


class QuickBooksOnlineAdapter(ChosenCurrencyAdapter):
    key = qbo.SOURCE_SYSTEM
    display_name = qbo.SOURCE_NAME
    accepts_key = "migration.qbo_accepts"
    currency_refusal = BookSourceAdapter.currency_refusal  # a code in an export: export it again, or ask
    matches = staticmethod(qbo.matches)
    artifact_specs = (ArtifactSpec("export_zip", "QuickBooks Online export", (".zip",), files.LIMITS.file_bytes),)

    @staticmethod
    def read_in(artifact: Artifact, currency: str | None) -> Book:
        return qbo.read_qbo([artifact], currency)
