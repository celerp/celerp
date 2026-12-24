# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""The Manager.io source adapter: one business file in, one CIF manifest out."""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timezone

from celerp.importers.adapters.base import (
    ArtifactSet,
    ArtifactSpec,
    DetectionResult,
    MigrationDecisions,
    ScanError,
    single,
    SourceScan,
)
from celerp.importers.adapters.manager_io import attachments
from celerp.importers.adapters.manager_io.book import MERGED_CONTROLS, PAYSLIP_ITEMS, STARTING_TYPES, Book, read_book
from celerp.importers.adapters.manager_io.ledger import Ledger, Posting, build_ledger
from celerp.importers.adapters.manager_io.mappings import SOURCE_SYSTEM, build_bundle, carried
from celerp.importers.adapters.manager_io.reconcile import expectations_from
from celerp.importers.adapters.manager_io.sqlite_reader import ManagerReader, supported
from celerp.importers.schema import (
    CIFImportBundle,
    CIFImportManifest,
    CIFMode,
    CoverageClass,
    ReconciliationExpectations,
    shown_count,
)
from ui.i18n import t

ONE_FILE = "migration.err_one_business_file"

MAX_FILE_BYTES = 2 * 1024 * 1024 * 1024
MAPPED = (CoverageClass.MAPPED, CoverageClass.MAPPED_WITH_LOSS)
# Records carried only through others: the default location holds all stock, unit costs
# price the cost of sales on each invoice, starting balances post as one journal, a sub
# account arrives as the account each line places on it, and the customer, supplier and
# inventory control accounts fold into receivables, payables and inventory.
NOT_CARRIED = frozenset({"DefaultInventoryLocation", "ExchangeRate", "InventoryUnitCost", "InvestmentMarketPrice",
                         "LockDate", "SubAccount", *STARTING_TYPES, *MERGED_CONTROLS, *PAYSLIP_ITEMS})



def _representations(book: Book, key: str, postings: list[Posting], moved: dict[str, int]) -> set[str]:
    """Bundle source ids a mapped source record must reach, given the postings it imports
    and the number of stock lines it moves."""
    stock = {f"{key}:stock:{n}" for n in range(1, moved.get(key, 0) + 1)}
    if key in book.groups or book.names.get(key) in NOT_CARRIED:
        return set()                                    # chart grouping, or folded into other records
    if key in book.movements:
        return stock
    if not any(key in group for group in (book.documents, book.settlements, book.transfers, book.journals)):
        return {key} if key != book.company_key or book.company_name else set()
    parts = {p.part for p in postings}
    ids = {key} if parts & {"document", "settlement", "transfer"} else set()
    if any(p.amount for p in postings if p.part == "journal"):
        ids.add(key)
    if any(p.amount for p in postings if p.part == "fallback"):
        ids.add(f"{key}:journal")
    return ids | stock


def _refuse_gaps(book: Book, ledger: Ledger, bundle: CIFImportBundle) -> None:
    """Refuse a bundle missing a representation of a mapped source record: every record in
    full history or after the cutover, every pre-cutover document, quote and order it carries,
    every master."""
    by_record: dict[str, list[Posting]] = defaultdict(list)
    imported = ledger.imported_postings()
    for p in {*imported, *(p for p in ledger.postings if ledger.cutover is None or p.date > ledger.cutover)}:
        by_record[p.record].append(p)
    moved = {m.key: len(m.lines) for m in ledger.moves}
    present = {r.source_external_id for r in bundle.source_records()}
    missing: Counter = Counter()
    for key, verdict in book.verdicts.items():
        if verdict.coverage_class not in MAPPED or verdict.source_type == attachments.REJECTED:
            continue
        if key in book.orders and key not in ledger.orders:
            continue                                    # a quote or order converted or cancelled before the cutover
        if not _representations(book, key, by_record.get(key, []), moved) <= present:
            missing[verdict.source_type] += 1
    if missing:
        listed = ", ".join(f"{source_type} ({count})" for source_type, count in sorted(missing.items()))
        raise ScanError(t("migration.err_records_not_carried", listed=listed))


def _refuse_blockers(book: Book) -> None:
    blocking = book.blocking_rows
    if blocking:
        listed = ", ".join(f"{row.source_type} ({shown_count(row.count)})" for row in blocking)
        raise ScanError(t("migration.err_blocked", listed=listed))


class ManagerIOAdapter:
    key = SOURCE_SYSTEM
    display_name = "Manager.io"
    # Raised whenever what the adapter builds from the same file changes: an interrupted run
    # resumes only under the version it started with (pinned in tests/test_adapter_output_pins.py).
    adapter_version = "3"
    artifact_specs = (ArtifactSpec("business_file", "Manager business file", (".manager",), MAX_FILE_BYTES),)

    @property
    def accepts(self) -> str:
        return supported()

    def detect(self, artifacts: ArtifactSet) -> DetectionResult:
        try:
            with ManagerReader(single(artifacts, ONE_FILE).path):
                return DetectionResult(True)
        except ScanError as exc:
            return DetectionResult(False, str(exc))

    def inspect(self, artifacts: ArtifactSet, answers: dict[str, str] | None = None) -> SourceScan:
        with ManagerReader(single(artifacts, ONE_FILE).path) as reader:
            book = read_book(reader)
            attachments.screen(book, reader)
        # Goods can move after the last invoice or payment; the period runs to the last movement.
        dated = sorted([day for day, _ in book.dated_records()] + [m.date for m in book.moves])
        features = [name for name, present in (
            ("foreign_currency", any(book.is_foreign(c) for c in book.currencies)),
            ("inventory", bool(book.items)), ("tax", bool(book.tax_codes)),
            ("attachments", bool(book.attachments)),
        ) if present]
        return SourceScan(
            source_system=self.key,
            source_schema_version=None if book.schema_version is None else str(book.schema_version),
            company_name=book.company_name, base_currency=book.base_code,
            period_start=dated[0] if dated else None, period_end=dated[-1] if dated else None,
            currencies=tuple(sorted({book.base_code or "", *(c.code for c in book.currencies.values())} - {""})),
            object_counts=dict(book.object_counts), features=tuple(features), coverage=tuple(book.coverage()),
            lock_date=book.lock_date,
        )

    def build_manifest(self, artifacts: ArtifactSet, decisions: MigrationDecisions) -> CIFImportManifest:
        artifact = single(artifacts, ONE_FILE)
        with ManagerReader(artifact.path) as reader:
            book = read_book(reader)
            screened = attachments.screen(book, reader)
        _refuse_blockers(book)
        ledger = build_ledger(book, decisions)
        attachments.drop_uncarried(book, screened, carried(book, ledger))
        bundle = build_bundle(book, ledger, screened)
        _refuse_gaps(book, ledger, bundle)
        summary: dict = {
            "audit_history": dict(book.history),
            "attachments": {
                "accepted": len(screened.accepted),
                "rejected": [{"source_external_id": key, "reason": reason}
                             for key, reason in sorted(screened.rejected.items())],
            },
        }
        if any(book.is_foreign(c) for c in book.currencies):
            summary["fx"] = {"realized": str(ledger.realized), "unrealized": ledger.unrealized}
        return CIFImportManifest(
            source=book.company_name or artifact.original_name,
            source_system=self.key,
            source_schema_version=None if book.schema_version is None else str(book.schema_version),
            adapter_version=self.adapter_version,
            mode=decisions.mode,
            cutover_date=decisions.cutover_date if decisions.mode == CIFMode.CUTOVER else None,
            exported_at=datetime.now(timezone.utc),
            bundle=bundle,
            coverage=book.coverage(),
            source_summary=summary,
            reconciliation_expectations=expectations_from(book, ledger),
            lock_date=book.lock_date,
        )

    def source_expectations(self, artifacts: ArtifactSet, decisions: MigrationDecisions) -> ReconciliationExpectations:
        with ManagerReader(single(artifacts, ONE_FILE).path) as reader:
            book = read_book(reader)
        _refuse_blockers(book)
        return expectations_from(book, build_ledger(book, decisions))

    def read_attachment(self, artifacts: ArtifactSet, decisions: MigrationDecisions, key: str) -> bytes:
        """The content of one attachment the scan accepts. Raises ScanError for any other key."""
        with ManagerReader(single(artifacts, ONE_FILE).path) as reader:
            return attachments.read_attachment(read_book(reader), reader, key)
