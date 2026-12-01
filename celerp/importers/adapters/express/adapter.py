# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""The Express source: one backup (.5) or a zip of the company folder, read into a Book."""

from __future__ import annotations

import zipfile
from pathlib import PurePosixPath

from celerp.importers import tabular
from celerp.importers.adapters.base import Artifact, ArtifactSet, ArtifactSpec, MigrationDecisions, ScanError, single
from celerp.importers.adapters.exports import files as export_files, steps
from celerp.importers.adapters.exports.adapter import BookSourceAdapter
from celerp.importers.adapters.exports.book import Book
from celerp.importers.adapters.exports.bundle import coverage
from celerp.importers.adapters.exports.ledger import Ledger
from celerp.importers.adapters.express import book as express, container, dbf, mapping
from celerp.importers.schema import CIFCoverageEntry, CIFImportManifest, CIFInventoryAdjustment, CoverageClass
from ui.i18n import t

TABLE = ".DBF"
REQUIRED = ("GLACC.DBF", "ISINFO.DBF")  # what every Express company folder holds
NOT_BACKUP, NOT_FOLDER = "migration.err_express_not_backup", "migration.err_express_not_folder"


def _is_backup(artifact: Artifact) -> bool:
    with open(artifact.path, "rb") as file:
        return file.read(len(container.MAGIC)) == container.MAGIC


def _required(names, refusal: str) -> None:
    if not all(name in names for name in REQUIRED):
        raise ScanError(t(refusal))


def _backup_files(artifact: Artifact) -> dict[str, bytes]:
    files = {name.upper(): data for name, data in container.walk(artifact.path.read_bytes()).items()}
    _required(files, NOT_BACKUP)
    return files


def _folder_names(archive: zipfile.ZipFile) -> dict[str, zipfile.ZipInfo]:
    """Each file of the zip by its name in upper case, without its folder. Refuses a zip that is
    not one company folder: two files of one name, or no chart or company record."""
    infos = [i for i in archive.infolist() if not i.is_dir()]
    names = {PurePosixPath(i.filename).name.upper(): i for i in infos}
    if len(names) != len(infos):
        raise ScanError(t(NOT_FOLDER))
    _required(names, NOT_FOLDER)
    return names


def _zip_files(artifact: Artifact) -> dict[str, bytes]:
    """The tables of a zipped company folder, every other file by name with no content. Each
    table's declared size is checked against the shared unpack limits before any is opened."""
    with open(artifact.path, "rb") as file:
        if not tabular.zip_directory_fits(file):
            raise ScanError(t("migration.err_export_archive_too_large", name=artifact.original_name))
        try:
            with zipfile.ZipFile(file) as archive:
                names = _folder_names(archive)
                tables = {name: info for name, info in names.items() if name.endswith(TABLE)}
                held = 0
                for info in tables.values():
                    held += info.file_size
                    if info.file_size > tabular.MAX_RATIO * info.compress_size or held > tabular.MAX_HELD:
                        raise ScanError(t("migration.err_express_member_too_large", name=info.filename))
                return {name: tabular.read_zip_member(archive, tables[name]) if name in tables else b""
                        for name in names}
        except tabular.ZIP_ERRORS as exc:
            raise ScanError(t(NOT_FOLDER)) from exc


def _files(artifacts: ArtifactSet) -> dict[str, bytes]:
    artifact = single(artifacts, NOT_BACKUP)
    return _backup_files(artifact) if _is_backup(artifact) else _zip_files(artifact)


def _tables(files: dict[str, bytes]) -> tuple[express.Tables, int]:
    """The live records of each table by its name, and how many files are not tables."""
    tables = {name[:-len(TABLE)]: dbf.read(data, name[:-len(TABLE)])
              for name, data in files.items() if name.endswith(TABLE)}
    return tables, len(files) - len(tables)


class ExpressAdapter(BookSourceAdapter):
    key = express.SOURCE_SYSTEM
    display_name = express.SOURCE_NAME
    accepts_key = "migration.express_accepts"
    artifact_specs = (ArtifactSpec("backup", "Express backup or company folder zip", (".5", ".zip"),
                                   export_files.LIMITS.file_bytes),)

    @staticmethod
    def matches(artifacts: ArtifactSet) -> bool:
        """A backup by its header, or a zip of a folder holding the chart and company record."""
        if len(artifacts) != 1:
            return False
        artifact = artifacts[0]
        if _is_backup(artifact):
            return True
        try:
            with open(artifact.path, "rb") as file:
                if file.read(2) != b"PK" or not tabular.zip_directory_fits(file):
                    return False
                with zipfile.ZipFile(file) as archive:
                    _folder_names(archive)
        except (ScanError, *tabular.ZIP_ERRORS):
            return False
        return True

    def read_tables(self, artifact: Artifact) -> express.Tables:
        return _tables(_files([artifact]))[0]

    def read(self, artifacts: ArtifactSet) -> Book:
        """The books, with what the files hold beyond them counted by coverage label."""
        tables, other_files = _tables(_files(artifacts))
        book = express.read_express(tables)
        book.skipped.update(express.coverage_counts(tables, book, other_files))
        return book

    def _coverage(self, ledger: Ledger) -> list[CIFCoverageEntry]:
        classes = {label: mapping.COVERAGE.get(label, CoverageClass.UNCLASSIFIED) for label in ledger.book.skipped}
        return coverage(ledger, classes, {**{label: mapping.DETAIL_NOTE for label in mapping.DETAIL},
                                          mapping.LINE_ACCOUNT_UNSTATED: mapping.LINE_ACCOUNT_NOTE})

    def _book(self, artifacts: ArtifactSet, decisions: MigrationDecisions) -> Book:
        """The books with the balances they open with as the first journal."""
        book = super()._book(artifacts, decisions)
        if opening := steps.opening_journal(book):
            book.journals.insert(0, opening)
        return book

    def _manifest(self, artifacts: ArtifactSet, decisions: MigrationDecisions, book: Book, ledger: Ledger) -> CIFImportManifest:
        manifest = super()._manifest(artifacts, decisions, book, ledger)
        manifest.bundle.inventory_adjustments = _stock(book, ledger)
        return manifest


def _stock(book: Book, ledger: Ledger) -> list[CIFInventoryAdjustment]:
    """The stock Express states on hand, as each item's and each holding's position on the last
    day the books cover: an item's own is what its holdings do not hold."""
    on = max(book.trial_balances, default=None) or max((j.date for j in book.journals), default=None)
    own = {code: list(figures) for code, figures in book.stock.items() if code in book.items}
    for h in book.holdings.values():
        quantity, value = book.stock[h.key]
        own[h.item][0] -= quantity
        own[h.item][1] = None if own[h.item][1] is None or value is None else own[h.item][1] - value
    held = {**{code: tuple(f) for code, f in own.items()}, **{k: book.stock[k] for k in book.holdings}}
    return [CIFInventoryAdjustment(source_system=book.source_system, source_type="Stock on hand",
                                   source_external_id=f"{ledger.opening_key}:{key}", kind="opening",
                                   adjustment_date=on, item_external_id=key, quantity=quantity, value=value)
            for key, (quantity, value) in sorted(held.items()) if quantity or value]

