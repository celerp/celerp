# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

"""Tabular file parsing shared by the CSV import UI and the agent importer.

CSV helpers (column mapping, cell validation, error reports) are defined here
once and re-imported by ``ui/routes/csv_import.py`` so both the UI and the
capability agent read the same source of truth. ``read_csv``/``read_xlsx``/
``read_table`` turn an uploaded file into ``(header, rows)`` with the same
string shape whatever the source format, so a single ``validate_cell`` applies.
"""

from __future__ import annotations

import codecs
import csv
import datetime
import io
import itertools
import lzma
import math
import re
import unicodedata
import zipfile
import zlib
from dataclasses import dataclass
from itertools import islice
from pathlib import Path
from typing import IO, Any, Callable, Collection, Iterable, Iterator, Mapping

import openpyxl
from fastapi import HTTPException
from openpyxl.utils.exceptions import InvalidFileException

from celerp.accounting_roles import catalog_refusal
from celerp.services.money import figure_text, money_number, typed_float, to_float
from ui.i18n import refusal_text, t


ValidateFn = Callable[[str, str, dict], bool]

# Size guards. MAX_TABLE_BYTES bounds every uploaded table, CSV or workbook,
# before it is read into memory; the uncompressed and entry-count guards stop a
# zip bomb before openpyxl ever parses the workbook.
# Importing 50,000 items of 20 columns added about 1.4 GB to the memory of the two processes
# together; these sizes keep an import under 1 GB.
MAX_ROWS = 30_000
MAX_CELLS = 600_000
MAX_TABLE_BYTES = 25 * 1024 * 1024
MAX_XLSX_UNCOMPRESSED = 150 * 1024 * 1024
MAX_XLSX_ENTRIES = 4096
# Every way the zipfile module fails on a damaged archive, opening it or unpacking a file from
# it: an index or header it cannot parse, a zip version or method it cannot unpack, a name
# flagged UTF-8 that is not, a file packed with a password, or a stream that does not
# decompress, ends early or fails its checksum.
ZIP_ERRORS = (zipfile.BadZipFile, NotImplementedError, RuntimeError, ValueError, EOFError, OSError,
              lzma.LZMAError, zlib.error)
# What opening an uploaded zip may hold before anything in it is checked. zipfile reads the whole
# central directory and builds an object for every entry it lists, about 600 bytes beside the
# entry's name, which it holds twice (the directory read and the name decoded). The directory's
# size is declared at the end of the file and its entry count is not trusted (zipfile ignores it),
# but an entry takes at least 46 bytes of the directory, so its size bounds both. The budget
# admits about 130,000 files of the roughly 100 bytes an Odoo filestore file takes, more than a
# 2 GB backup holds, and refuses a file made of hundreds of thousands of empty entries.
ZIP_METADATA_BUDGET = 192 * 1024 ** 2
ZIP_ENTRY_BYTES = 600
# What a file in an uploaded zip may be packed with to be read: every zip the app reads (an Odoo
# backup, a company copy, a module, a workbook, an export set, an attachment zip) is stored or
# deflated by the tools that make it. LZMA keeps as much of the unpacked file resident as the
# dictionary its entry declares, up to 4 GB, outside any budget a reader counts.
ZIP_METHODS = (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
ZIP_PASSWORD = 0x1  # the zip flag of a file packed with a password


class ZipMemberRefused(zipfile.BadZipFile):
    """A file of a zip packed with a password, or with a method outside ZIP_METHODS. One of
    ZIP_ERRORS, so a reader refuses it as a zip it cannot read."""

    def __init__(self, info: zipfile.ZipInfo) -> None:
        super().__init__(info.filename)
        self.password = bool(info.flag_bits & ZIP_PASSWORD)


def check_zip_member(info: zipfile.ZipInfo) -> None:
    """Raises ZipMemberRefused unless the file `info` lists may be unpacked."""
    if info.flag_bits & ZIP_PASSWORD or info.compress_type not in ZIP_METHODS:
        raise ZipMemberRefused(info)


def open_zip_member(archive: zipfile.ZipFile, member: str | zipfile.ZipInfo) -> IO[bytes]:
    """One file of `archive`, open for reading once check_zip_member admits it. Every read of a
    file from a zip goes through here."""
    info = member if isinstance(member, zipfile.ZipInfo) else archive.getinfo(member)
    check_zip_member(info)
    return archive.open(info)


def read_zip_member(archive: zipfile.ZipFile, member: str | zipfile.ZipInfo) -> bytes:
    """One file of `archive`, read whole through open_zip_member."""
    with open_zip_member(archive, member) as file:
        return file.read()


def zip_directory_fits(file: IO[bytes]) -> bool:
    """Whether opening the zip `file` holds within ZIP_METADATA_BUDGET, from the end-of-directory
    records alone (ZIP64 included), read as zipfile reads them. A file without them, or with
    records zipfile cannot parse, is not ruled on: zipfile refuses it on its own when the caller
    opens it, without reading a directory. Nor is a directory larger than the file: zipfile reads
    no more than the file holds and refuses it as damaged, so it is charged at the file's size."""
    try:
        end = zipfile._EndRecData(file)  # the records zipfile itself parses, in a bounded read of the tail
    except ZIP_ERRORS:
        return True
    if end is None:
        return True
    size = min(end[zipfile._ECD_SIZE], file.seek(0, 2))
    return 2 * size + size // zipfile.sizeCentralDir * ZIP_ENTRY_BYTES <= ZIP_METADATA_BUDGET


@dataclass(frozen=True)
class Limits:
    """The bounds one read enforces. A single table import reads at the module's
    bounds; a source export set reads whole ledgers and states its own."""
    rows: int
    cells: int
    file_bytes: int
    uncompressed: int


def _limits(limits: Limits | None) -> Limits:
    return limits or Limits(MAX_ROWS, MAX_CELLS, MAX_TABLE_BYTES, MAX_XLSX_UNCOMPRESSED)


# What a TabularError can ask for before a file is read, by its attribute.
SOURCE_CHOICES = ("encodings", "sheets", "header_lines")


class TabularError(ValueError):
    """A file that cannot be turned into a table. Carries the offending cell
    position (``row``/``column``) for formula errors and the available sheet
    names (``sheets``) or the leading lines (``header_lines``) when the caller
    must choose a sheet or a header row, the ways a text can be read
    (``encodings``: name to sample words) when the caller must choose one, and for a header that would lose
    values a ``code``: ``no_header``, ``extra_columns`` or ``duplicate_header``.
    ``detail`` is the keyed refusal (catalog_refusal); its text is the refusal in the
    language of the request that met it."""

    def __init__(
        self,
        detail: dict,
        *,
        row: int | None = None,
        column: str | None = None,
        sheets: list[str] | None = None,
        code: str | None = None,
        header_lines: list[list[str]] | None = None,
        encodings: dict[str, str] | None = None,
    ) -> None:
        super().__init__(refusal_text(detail))
        self.detail = detail
        self.row = row
        self.column = column
        self.sheets = sheets
        self.code = code
        self.header_lines = header_lines
        self.encodings = encodings


# Columns always shown in the error table (identifiers), even if they have no errors.
_IDENTIFIER_COLS = {"sku", "name", "id", "email", "code"}


# Columns every importer maps to Skip by default: the app stamps them itself.
SYSTEM_SKIP_COLS: frozenset[str] = frozenset({"created_at", "updated_at"})


@dataclass(frozen=True)
class CsvImportSpec:
    cols: list[str]
    required: set[str]
    type_map: dict[str, Callable[[str], Any]]
    # The file's columns this importer maps to Skip by default (normalized headers).
    skip_cols: frozenset[str] = SYSTEM_SKIP_COLS


def finite_float(value: str) -> float:
    """The number a cell holds, read through money's one reader (money.money_number) and kept as
    typed (money.typed_float). Text that is no money number (NaN, infinities, "12_50", "1e3") is
    refused like any non-number (ValueError); a figure no float keeps exactly raises money's
    refusal naming it (HTTPException), never stored short."""
    number = money_number(value)
    if number is None:
        raise ValueError(f"{value!r} is not a number")
    return typed_float(number)


def cell_error_code(spec: CsvImportSpec, col: str, value: str) -> str | None:
    """Why a cell is invalid under ``spec``, or None when it is valid.

    ``required`` for a blank required cell, ``not_finite`` for a number that is
    NaN or infinite, ``amount_unstorable`` for a figure the column's type refuses as
    money refuses it (no float keeps it exactly), ``invalid_value`` for anything else
    the column's type refuses.
    """
    if col in spec.required and not value.strip():
        return "required"
    cast = spec.type_map.get(col)
    if cast and value.strip():
        try:
            cast(value)
        except HTTPException:
            return "amount_unstorable"
        except (ValueError, TypeError):
            return unread_number_code(value)
    return None


def unread_number_code(value: str) -> str:
    """The code for a cell no number reader takes: ``not_finite`` for a NaN or infinite
    word, ``invalid_value`` for anything else. float() only names the refusal here; the
    figure itself is never read from it."""
    try:
        return "invalid_value" if math.isfinite(to_float(value)) else "not_finite"
    except ValueError:
        return "invalid_value"


def validate_cell(spec: CsvImportSpec, col: str, value: str, row: dict | None = None) -> bool:
    return cell_error_code(spec, col, value) is None


# ---------------------------------------------------------------------------
# Column mapping
# ---------------------------------------------------------------------------

# Header separators and the punctuation that never changes what a header names.
_HEADER_SEPARATORS = re.compile(r"[\s_\-./\\:|,;]+")
_HEADER_PUNCTUATION = re.compile(r"[()\[\]{}#*?!'\"`]+")


def normalize_header(header: str) -> str:
    """The one comparable form of a column header.

    Unicode-normalized (NFKC), case-folded and trimmed; runs of whitespace,
    underscores, hyphens and other separators become one ``_``; brackets,
    quotes, currency symbols and similar punctuation are dropped. ``Qty On-Hand``, ``qty_on_hand``
    and ``QTY (on hand)`` all read ``qty_on_hand``. No fuzzy matching: two
    headers match only when this form is equal. The original header is kept
    wherever its wording matters (currency, unit and total annotations).
    """
    text = unicodedata.normalize("NFKC", str(header or "")).casefold()
    text = "".join(" " if unicodedata.category(ch) == "Sc" else ch for ch in _HEADER_PUNCTUATION.sub(" ", text))
    return _HEADER_SEPARATORS.sub("_", text).strip("_")


# Common aliases: normalized CSV header -> Celerp target field.
# Used to pre-fill the mapping dropdown. Not auto-committed - user always sees
# and confirms the suggestion.
_COMMON_ALIASES: dict[str, str] = {normalize_header(k): v for k, v in {
    "item_type": "category",
    "type": "category",
    "product_type": "category",
    "price": "retail_price",
    "selling_price": "retail_price",
    "sale_price": "retail_price",
    "cost": "cost_price",
    "unit_cost": "cost_price",
    "purchase_price": "cost_price",
    "total_cost": "cost_price_total",
    "cost_total": "cost_price_total",
    "wholesale": "wholesale_price",
    "weight_ct": "weight",
    "weight_g": "weight",
    "location": "location_name",
    "warehouse": "location_name",
    "upc": "barcode",
    "ean": "barcode",
    "isbn": "barcode",
    "code": "sku",
    "sku code": "sku",
    "item_code": "sku",
    "product_code": "sku",
    "product_name": "name",
    "item_name": "name",
    "title": "name",
    "desc": "description",
    "qty": "quantity",
    "stock": "quantity",
    "on_hand": "quantity",
    "qty on hand": "quantity",
    "quantity on hand": "quantity",
    "stock on hand": "quantity",
    "unit": "sell_by",
    "uom": "sell_by",
    "unit of measure": "sell_by",
}.items()}

# Aliases for category attribute keys (normalized header → attr key).
# Used in suggest_mapping Pass 2b to bridge common spreadsheet column names
# to their canonical category attribute counterparts.
_COMMON_ATTR_ALIASES: dict[str, str] = {normalize_header(k): v for k, v in {
    "stone_color": "color",
    "stone_colour": "color",
    "stone_shape": "shape",
    "stone_treatment": "treatment",
    "stone_origin": "origin",
    "color_grade": "grade",
    "colour_grade": "grade",
    "clarity_grade": "clarity",
    "certificate_number": "certificate_no",
    "cert_number": "certificate_no",
    "cert_no": "certificate_no",
}.items()}

# Sentinel values for the mapping dropdown
MAPPING_ATTRIBUTE = "__attr__"
MAPPING_SKIP = "__skip__"
MAPPING_ATTR_PREFIX = "__catattr:"  # Category attribute: "__catattr:stone_type"


def suggest_mapping(
    csv_cols: list[str],
    target_cols: list[str],
    category_attrs: list[str] | None = None,
    *,
    skip_cols: Collection[str] = SYSTEM_SKIP_COLS,
    aliases: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Return {csv_col: suggested_target} for each CSV column.

    Every comparison is between normalized headers (``normalize_header``), so
    ``Qty On-Hand``, ``qty_on_hand`` and ``QTY  ON HAND`` are one name.

    Priority:
    0. ``skip_cols``, the columns the importer manages itself → always MAPPING_SKIP
    1. Exact match to a core target column
    2. ``aliases`` (the caller's own header names, such as its field labels), then
       known alias match to a core target column
    2b. Known alias match to a category attribute key
    3. Exact match to a category attribute key (prefixed with MAPPING_ATTR_PREFIX)
    4. Default to MAPPING_ATTRIBUTE (import as custom field)

    Each target field is claimed at most once (first match wins).
    """
    mapping: dict[str, str] = {}
    claimed: set[str] = set()
    target_norm = {normalize_header(item): item for item in target_cols}
    attrs = category_attrs or []
    attr_norm = {normalize_header(a): a for a in attrs}

    # Pass 0: the columns the importer manages itself
    for csv_col in csv_cols:
        if normalize_header(csv_col) in skip_cols:
            mapping[csv_col] = MAPPING_SKIP

    # Pass 1: exact matches to core fields
    for csv_col in csv_cols:
        if csv_col in mapping:
            continue
        match = target_norm.get(normalize_header(csv_col))
        if match and match not in claimed:
            mapping[csv_col] = match
            claimed.add(match)

    # Pass 2: alias matches to core fields
    own = {normalize_header(name): target for name, target in (aliases or {}).items()}
    for csv_col in csv_cols:
        if csv_col in mapping:
            continue
        norm = normalize_header(csv_col)
        alias_target = own.get(norm) or _COMMON_ALIASES.get(norm)
        if alias_target and alias_target in target_norm.values() and alias_target not in claimed:
            mapping[csv_col] = alias_target
            claimed.add(alias_target)

    # Pass 2b: alias matches to category attribute keys
    claimed_attrs: set[str] = set()
    for csv_col in csv_cols:
        if csv_col in mapping:
            continue
        alias_attr = _COMMON_ATTR_ALIASES.get(normalize_header(csv_col))
        if alias_attr and alias_attr in attr_norm.values() and alias_attr not in claimed_attrs:
            mapping[csv_col] = f"{MAPPING_ATTR_PREFIX}{alias_attr}"
            claimed_attrs.add(alias_attr)

    # Pass 3: exact match to category attribute keys
    for csv_col in csv_cols:
        if csv_col in mapping:
            continue
        attr = attr_norm.get(normalize_header(csv_col))
        if attr and attr not in claimed_attrs:
            mapping[csv_col] = f"{MAPPING_ATTR_PREFIX}{attr}"
            claimed_attrs.add(attr)

    # Pass 4: everything else defaults to custom
    for csv_col in csv_cols:
        if csv_col not in mapping:
            mapping[csv_col] = MAPPING_ATTRIBUTE

    return mapping


@dataclass(frozen=True)
class MappingResult:
    """The effective ``{source column: target}`` mapping and its mapping errors.

    Each error is ``{"row": None, "field", "code", "message"}``: a mapping error
    belongs to the file as a whole, never to one row.
    """
    mapping: dict[str, str]
    errors: list[dict]

    @property
    def applicable(self) -> bool:
        """True when rows can still be read under the mapping, so they can be
        checked row by row. A unit price and a total mapped for one list only
        make the mapping unimportable; every column still has one target."""
        return all(e["code"] == "price_target_conflict" for e in self.errors)


def _target_label(target: str) -> str:
    return target.replace("_", " ").title()


def _quoted_cols(cols: list[str]) -> str:
    return " and ".join(f'"{c}"' for c in cols)


def normalize_and_validate_mapping(
    source_cols: list[str],
    suggested: dict[str, str],
    overrides: dict[str, str] | None,
    *,
    allowed_targets: Collection[str],
    required_targets: Collection[str],
    allowed_category_attrs: Collection[str] | None,
    is_reserved_field: Callable[[str], bool] | None,
    mutex_groups: Collection[Collection[str]],
    attr_names: dict[str, str] | None = None,
) -> MappingResult:
    """Resolve the effective column mapping and every reason it cannot be applied.

    The one mapping check for every import transport. The caller's ``overrides``
    are applied on top of ``suggested``, so a column the caller does not mention
    keeps its suggestion. The mapping is refused when:

    - an override names a column the file does not have;
    - a target is neither a sentinel nor one of ``allowed_targets``;
    - a category attribute key is empty or not in ``allowed_category_attrs``
      (``None`` when the importer has no category schema to check against);
    - a custom or category attribute is named like an allowed target
      (``reserved_field_conflict``) or like any other key ``is_reserved_field``
      says the importer reads as a field (``reserved_field_unsupported``),
      case-insensitive; ``None`` when no other key is reserved;
    - two columns resolve to the same destination after the sentinels are
      normalized (``attr_names`` holds the custom attribute names chosen for
      ``MAPPING_ATTRIBUTE`` columns);
    - a required target has no column;
    - more than one target of a ``mutex_groups`` group is mapped.

    ``required_targets`` is keyword-only and has no default so every importer
    states which targets it cannot work without (an empty set when none).
    """
    attr_names = attr_names or {}
    overrides = overrides or {}
    errors: list[dict] = []

    def _error(field: str, code: str, message: str) -> None:
        errors.append({"row": None, "field": field, "code": code, "message": message})

    for key in overrides:
        if key not in source_cols:
            _error(key, "unknown_source_column", t("import.err_unknown_source_column", col=key))

    mapping = {col: str(overrides.get(col, suggested.get(col, MAPPING_ATTRIBUTE))) for col in source_cols}
    allowed = set(allowed_targets)
    allowed_folded = {f.casefold() for f in allowed}

    core_sources: dict[str, list[str]] = {}
    attr_sources: dict[str, list[str]] = {}
    for col, target in mapping.items():
        dest = mapped_field_name(col, target, attr_names.get(col))
        if dest is None:
            continue
        if target == MAPPING_ATTRIBUTE or target.startswith(MAPPING_ATTR_PREFIX):
            if target.startswith(MAPPING_ATTR_PREFIX) and (
                not dest or (allowed_category_attrs is not None and dest not in allowed_category_attrs)
            ):
                _error(col, "invalid_category_attribute",
                       t("import.err_invalid_category_attribute", col=col, name=dest))
                continue
            if dest.casefold() in allowed_folded:
                _error(col, "reserved_field_conflict", t("import.err_custom_name_conflict", name=dest, col=col))
                continue
            if is_reserved_field is not None and is_reserved_field(dest.casefold()):
                _error(col, "reserved_field_unsupported",
                       t("import.err_reserved_field_unsupported", name=dest, col=col))
                continue
            attr_sources.setdefault(dest, []).append(col)
        else:
            if target not in allowed:
                _error(col, "unknown_target", t("import.err_unknown_target", col=col, target=target))
            core_sources.setdefault(target, []).append(col)

    for target in sorted(required_targets):
        if target not in core_sources:
            _error(target, "required_target_missing", t("import.err_required_target", target=_target_label(target)))

    for target, sources in core_sources.items():
        if len(sources) > 1:
            _error(target, "duplicate_target",
                   t("import.err_duplicate_target", cols=_quoted_cols(sources), target=_target_label(target)))
    for name, sources in attr_sources.items():
        if len(sources) > 1:
            _error(name, "duplicate_target", t("import.err_duplicate_attr", cols=_quoted_cols(sources), name=name))

    for group in mutex_groups:
        mapped = [target for target in group if target in core_sources]
        if len(mapped) > 1:
            sources = [col for target in mapped for col in core_sources[target]]
            _error(mapped[0], "price_target_conflict",
                   t("import.err_price_target_conflict", cols=_quoted_cols(sources)))

    return MappingResult(mapping=mapping, errors=errors)


def validate_column_mapping(
    form: dict,
    csv_cols: list[str],
    *,
    core_fields: Collection[str],
    required_targets: Collection[str],
    is_reserved_field: Callable[[str], bool] | None = None,
    allowed_category_attrs: Collection[str] | None = None,
    mutex_groups: Collection[Collection[str]] = (),
) -> list[str]:
    """Check a browser mapping form. Returns the error messages (empty = valid).

    Adapts the submitted form into :func:`normalize_and_validate_mapping`, the
    same check the file import runs: ``core_fields`` are the targets the form
    offers, and every column is submitted, so the form is the whole mapping.
    """
    result = normalize_and_validate_mapping(
        csv_cols, form_mapping(form, csv_cols), None,
        allowed_targets=core_fields,
        required_targets=required_targets,
        allowed_category_attrs=allowed_category_attrs,
        is_reserved_field=is_reserved_field,
        mutex_groups=mutex_groups,
        attr_names=form_attr_names(form, csv_cols),
    )
    return [e["message"] for e in result.errors]


def mapped_field_name(col: str, target: str, attr_name: str | None = None) -> str | None:
    """Destination row key for a mapped column, or ``None`` to drop it.

    The single source of the mapping semantics shared by the browser importer
    (``apply_column_mapping``) and the agent importer: ``MAPPING_SKIP`` drops the
    column; ``MAPPING_ATTRIBUTE`` keeps it as a custom attribute under
    ``attr_name`` (falling back to the original header); ``MAPPING_ATTR_PREFIX``
    uses the category-attribute key after the prefix; anything else is the core
    target field name.
    """
    if target == MAPPING_SKIP:
        return None
    if target == MAPPING_ATTRIBUTE:
        return attr_name or col
    if target.startswith(MAPPING_ATTR_PREFIX):
        return target[len(MAPPING_ATTR_PREFIX):]
    return target


def remap_rows(
    cols: list[str],
    rows: list[dict],
    mapping: dict[str, str],
    attr_names: dict[str, str] | None = None,
) -> tuple[list[str], list[dict]]:
    """Apply a ``{col: target}`` mapping to already-parsed rows.

    Preserves the original column order, drops ``MAPPING_SKIP`` columns, and
    renames the rest via :func:`mapped_field_name`. Returns ``(new_cols, rows)``.

    Raises ``ValueError`` when two columns resolve to the same destination, so
    one column's values can never silently overwrite another's.
    """
    attr_names = attr_names or {}
    new_cols: list[str] = []
    rename: dict[str, str] = {}
    for col in cols:
        dest = mapped_field_name(col, mapping.get(col, MAPPING_ATTRIBUTE), attr_names.get(col))
        if dest is None:
            continue
        if dest in new_cols:
            raise ValueError(f"Columns {_quoted_cols([c for c in rename if rename[c] == dest] + [col])} "
                             f"are all mapped to '{dest}'")
        new_cols.append(dest)
        rename[col] = dest
    remapped = [{rename[c]: row.get(c, "") for c in rename} for row in rows]
    return new_cols, remapped


def form_mapping(form: dict, cols: list[str]) -> dict[str, str]:
    """The ``{column: target}`` mapping a mapping form submitted for ``cols``."""
    return {col: str(form.get(f"map__{col}", MAPPING_ATTRIBUTE) or MAPPING_ATTRIBUTE) for col in cols}


def form_attr_names(form: dict, cols: list[str]) -> dict[str, str]:
    """The custom attribute names a mapping form chose, for the columns that have one."""
    names = {col: str(form.get(f"attr_name__{col}", "") or "").strip() for col in cols}
    return {col: name for col, name in names.items() if name}


def apply_column_mapping(form: dict, csv_text: str) -> tuple[str, list[str]]:
    """Apply user's column mapping to CSV data.

    Reads map__<col>=<target> fields from the form.  Renames CSV headers
    according to the mapping.  Columns mapped to MAPPING_SKIP are dropped.
    Columns mapped to MAPPING_ATTRIBUTE use the custom name from attr_name__<col>
    (falling back to the original header).

    Returns (remapped_csv_text, remapped_cols).
    """
    reader = csv.DictReader(io.StringIO(csv_text))
    original_cols = list(reader.fieldnames or [])
    new_cols, rows = remap_rows(
        original_cols, list(reader),
        form_mapping(form, original_cols), form_attr_names(form, original_cols),
    )
    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=new_cols, extrasaction="ignore")
    writer.writeheader()
    writer.writerows(rows)
    return output.getvalue(), new_cols


def apply_fixes_to_rows(
    form: dict,
    rows: list[dict],
    cols: list[str],
) -> list[dict]:
    """Apply inline-fix form values back into the row dicts.

    Reads ``fixes_json``: a JSON object ``{"row__col": value, ...}`` serialized
    by the fix form's submit handler. One field regardless of error count,
    so Starlette's max_fields limit is never hit.
    """
    import json as _json

    fixes_raw = form.get("fixes_json", "")
    if not fixes_raw:
        return rows
    try:
        fixes: dict = _json.loads(fixes_raw)
    except (ValueError, TypeError):
        return rows

    cols_set = set(cols)
    for key, value in fixes.items():
        if not isinstance(key, str):
            continue
        parts = key.split("__", 1)
        if len(parts) != 2:
            continue
        ri_str, col = parts
        try:
            ri = int(ri_str)
        except ValueError:
            continue
        if 0 <= ri < len(rows) and col in cols_set:
            rows[ri][col] = str(value)
    return rows


def _row_errors(row: dict, cols: list[str], validate: ValidateFn) -> list[str]:
    return [col for col in cols if not validate(col, str(row.get(col, "")), row)]


def error_report_csv(rows: list[dict], cols: list[str], validate: ValidateFn) -> str:
    """Return CSV with original columns + an `_errors` column, containing only invalid rows."""
    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=cols + ["_errors"], extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        bad = _row_errors(row, cols, validate)
        if bad:
            writer.writerow({**{c: row.get(c, "") for c in cols}, "_errors": "; ".join(bad)})
    return output.getvalue()


def _rows_to_csv(rows: list[dict], cols: list[str]) -> str:
    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=cols, extrasaction="ignore")
    writer.writeheader()
    writer.writerows(rows)
    return output.getvalue()


# ---------------------------------------------------------------------------
# File readers
# ---------------------------------------------------------------------------


def _enforce_bounds(n_cols: int, n_rows: int, limits: Limits | None = None) -> None:
    bounds = _limits(limits)
    if n_rows > bounds.rows:
        raise TabularError(catalog_refusal("import.err_too_many_rows", n_rows=n_rows, max=bounds.rows))
    cells = n_rows * max(n_cols, 1)
    if cells > bounds.cells:
        raise TabularError(catalog_refusal("import.err_too_many_cells", cells=cells, max=bounds.cells))


def _filled_width(line: list[str]) -> int:
    """Columns up to the last filled cell of a line: the width it adds to the grid."""
    return max((i + 1 for i, v in enumerate(line) if v), default=0)


async def read_upload_bytes(upload: Any, limit: int = MAX_TABLE_BYTES) -> bytes:
    """Read an uploaded file, refusing it once it passes ``limit`` bytes.

    Reads in chunks, so a file over the limit is never held in memory whole.
    Every table upload reads its bytes here before parsing.
    """
    chunks: list[bytes] = []
    size = 0
    while chunk := await upload.read(1024 * 1024):
        size += len(chunk)
        if size > limit:
            raise TabularError(catalog_refusal("import.err_file_over_limit", mb=limit // (1024 * 1024)))
        chunks.append(chunk)
    return b"".join(chunks)


# The ways a text file that is not Unicode may store its letters, as spreadsheet programs save them.
_ENCODINGS = ("cp1252", "cp1250", "cp1251", "cp1253", "cp1254", "cp1257", "cp1255", "cp1256",
              "cp874", "cp1258", "cp932", "gb18030", "big5", "cp949")
_NOT_TEXT = re.compile(rb"[\x00-\x08\x0e-\x1f]")
_BETWEEN_WORDS = re.compile(rb"[\s,;\"]+")


def _oddities(sample: str) -> int:
    """How many characters of ``sample`` are not letters, marks or digits: a text read in the
    wrong encoding is full of them, so the likelier readings are offered first."""
    return sum(1 for c in sample if unicodedata.category(c)[0] not in "LMNZ")


def decode_text(data: bytes, filename: str, encoding: str | None = None) -> str:
    """The text of an uploaded file. Unicode is recognized for certain; any other text is read
    in ``encoding``, the one chosen, and without a choice raises with a sample of the file's own
    words in every encoding that can read them (``encodings``), never guessed. When all of them
    read the same words there is nothing to choose. Every refusal has code ``encoding``."""
    unreadable = TabularError(catalog_refusal("import.err_decode", file=filename), code="encoding")
    marked = data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE))
    try:
        return data.decode("utf-16" if marked else "utf-8-sig")
    except UnicodeDecodeError:
        if marked or _NOT_TEXT.search(data):
            raise unreadable from None
    words = b"\n".join(dict.fromkeys(w for w in _BETWEEN_WORDS.split(data) if not w.isascii()))
    readings: dict[str, str] = {}  # each different reading of the words, by the first encoding that gives it
    for name in (encoding,) if encoding in _ENCODINGS else _ENCODINGS:
        try:
            readings.setdefault(words.decode(name), name)
        except UnicodeDecodeError:
            continue
    if len(readings) == 1:
        return data.decode(next(iter(readings.values())))
    samples = {name: ", ".join(text.split("\n")[:4])[:60] for text, name in readings.items()}
    unreadable.encodings = dict(sorted(samples.items(), key=lambda s: _oddities(s[1])))
    raise unreadable


def delimiter_of(text: str) -> str:
    """What separates the cells of ``text``: a comma, or the semicolon or tab that gives more of
    the leading lines one width of two cells or more. The first line of that width (the header)
    must hold more cells that way than with commas, and a header under other lines be followed by
    a line of its width, so a comma file whose cells contain semicolons still reads as commas."""
    def leading(delimiter: str) -> list[int]:
        try:
            return [len(line) for line in islice(csv.reader(_text_lines(text), delimiter=delimiter),
                                                 HEADER_SEARCH_LINES)]
        except csv.Error:
            return []  # not how this file is separated; the read itself reports a broken file

    def agreeing(widths: list[int]) -> tuple[int, int]:
        """(lines, cells) of the commonest width."""
        return max(((widths.count(w), w) for w in widths if w > 1), default=(0, 0))

    commas = leading(",")
    best, most = ",", agreeing(commas)[0]
    for delimiter in (";", "\t"):
        widths = leading(delimiter)
        lines, cells = agreeing(widths)
        first = widths.index(cells) if lines else 0
        if lines >= max(most, 2 if first else 1) and (first >= len(commas) or cells > commas[first]):
            best, most = delimiter, lines
    return best


# A figure with a decimal comma: 1,5 or 1.234,50 or 1 234,50. And one grouped by points: 1.234.
_COMMA_FIGURE = re.compile(r"-?(?:[0-9]+|[0-9]{1,3}(?:[.\s'][0-9]{3})+),[0-9]+")
_POINT_GROUPED = re.compile(r"-?[1-9][0-9]{0,2}(?:\.[0-9]{3})+")
_COMMA_GROUPED = re.compile(r"-?[1-9][0-9]{0,2}(?:,[0-9]{3})+")
_POINT_FIGURE = re.compile(r"-?[0-9][0-9,]*\.[0-9]+")
_TEXT_COLS = _IDENTIFIER_COLS | {"barcode", "description", "phone", "tax_id"}


def _read_decimal_commas(cols: list[str], rows: list[dict], notes: list[dict]) -> None:
    """Rewrites the figures of a semicolon file that writes decimals with a comma (1.234,50) as
    the readers take them (1234.50), and says so in ``notes`` naming the columns. Spreadsheets
    separate by semicolons exactly because the comma is the decimal mark there; one figure that
    writes a decimal point contradicts it, and then every cell stays as written. When every such
    figure has three digits after its mark (1,234 or 1.234) nothing says whether it marks decimals
    or thousands: they stay as written too, and ``notes`` asks for them to be checked. Codes, names
    and other text columns stay as written."""
    figures = [c for c in cols
               if _COMMON_ALIASES.get(normalize_header(c), normalize_header(c)) not in _TEXT_COLS]
    cells = [(row, col, row[col].strip()) for row in rows for col in figures]
    if any(_POINT_FIGURE.fullmatch(v) and not _POINT_GROUPED.fullmatch(v) for _, _, v in cells):
        return
    if not any(_COMMA_FIGURE.fullmatch(v) and not _COMMA_GROUPED.fullmatch(v) for _, _, v in cells):
        unclear = {col: v for _, col, v in cells if _COMMA_GROUPED.fullmatch(v) or _POINT_GROUPED.fullmatch(v)}
        if unclear:
            notes.append(catalog_refusal("import.note_unclear_figures", columns=", ".join(unclear),
                                         written=next(iter(unclear.values()))))
        return
    changed: dict[str, tuple[str, str]] = {}
    for row, col, value in cells:
        if _COMMA_FIGURE.fullmatch(value) or _POINT_GROUPED.fullmatch(value):
            row[col] = re.sub(r"[.\s']", "", value).replace(",", ".")
            changed.setdefault(col, (value, row[col]))
    written, read = next(iter(changed.values()))
    notes.append(catalog_refusal("import.note_decimal_comma", columns=", ".join(changed),
                                 written=written, read=read))


def _csv_lines(text: str, delimiter: str = ",") -> list[list[str]]:
    """Every line of CSV text as cells, BOM stripped."""
    if text.startswith("\ufeff"):
        text = text[1:]
    return list(csv.reader(io.StringIO(text), delimiter=delimiter))


def _text_lines(text: str) -> Iterator[str]:
    """The lines of `text`, each with its line end, one at a time and without copying it whole."""
    start = 0
    while start < len(text):
        end = text.find("\n", start)
        end = len(text) if end < 0 else end + 1
        yield text[start:end]
        start = end


def delimited_lines(text: str, delimiter: str, limits: Limits) -> list[list[str]]:
    """Every line of comma or tab separated text as cells, within ``limits``: checked line by
    line as they are parsed, so text past the bounds is refused before its lines are held."""
    if text.startswith("\ufeff"):
        text = text[1:]
    lines: list[list[str]] = []
    width = 0
    for line in csv.reader(_text_lines(text), delimiter=delimiter):
        width = max(width, _filled_width(line))
        lines.append(line)
        _enforce_bounds(width, len(lines), limits)
    return lines


def workbook_lines(data: bytes, limits: Limits) -> list[list[str]]:
    """Every row of a workbook's only filled sheet as cells, within ``limits``."""
    return _xlsx_lines(data, sheet=None, limits=limits)


def _table(lines: list[list[str]], header_row: int, notes: list[dict] | None = None,
           *, separated: bool = False) -> tuple[list[str], list[dict]]:
    """(header, rows) with line ``header_row`` as the header and bounds enforced.

    Lines above the header (a title, a note) are not data. Lines after it with
    no filled cell are skipped, as empty sheet rows are. In ``separated`` text a few
    rows longer than the header hold an extra separator, which moves their values into the
    wrong columns: with ``notes`` those rows are left out and named by their number.
    """
    if header_row < 0 or (lines and header_row >= len(lines)):
        raise TabularError(catalog_refusal("import.err_header_row_missing"), code="header_row")
    header = lines[header_row] if lines else []
    data = [line for line in lines[header_row + 1:] if any(line)]
    _enforce_bounds(max(_filled_width(line) for line in [header, *data]), len(data))
    if separated and notes is not None:
        long = [n for n, line in enumerate(lines[header_row + 1:], header_row + 2) if _filled_width(line) > len(header)]
        # Most rows that long: the header lacks a name, and no value has moved.
        if long and len(long) * 2 <= len(data):
            data = [line for line in data if _filled_width(line) <= len(header)]
            notes.append(catalog_refusal("import.note_long_rows", rows=_some(long)))
    return _grid(header, data, notes)


def read_csv(text: str, *, header_row: int = 0) -> tuple[list[str], list[dict]]:
    """Parse CSV text into (header, rows), BOM stripped and row/cell bounds enforced.

    Rows form the same grid a workbook sheet does (``_grid``). Line
    ``header_row`` (the first by default) is the header, even when blank.
    """
    return _table(_csv_lines(text), header_row)


def _column_letter(index: int) -> str:
    letters = ""
    index += 1
    while index:
        index, rem = divmod(index - 1, 26)
        letters = chr(65 + rem) + letters
    return letters


def _some(names: Iterable[Any], shown: int = 20) -> str:
    """The names as one list, cut after ``shown`` with the number left."""
    names = [str(n) for n in names]
    return ", ".join(names[:shown]) + (f" (+{len(names) - shown})" if len(names) > shown else "")


def _name_columns(header: list[str], lines: list[list[str]], notes: list[dict]) -> tuple[list[str], list[list[str]]]:
    """``header`` and ``lines`` with a name of its own for every column that holds a value: a
    repeated name is numbered and a missing one is the column's letter, said in ``notes``. A
    column without values goes when it has no name or shares it."""
    filled = [any(i < len(line) and line[i] for line in lines) for i in range(len(header))]
    names = [h.strip() for h in header]
    with_values = {n for n, f in zip(names, filled) if f}
    taken, cols, kept, given = set(names), [], [], []
    used: set[str] = set()
    for i, name in enumerate(names):
        if not filled[i] and (not name or name in used or name in with_values):
            continue
        col = header[i]
        if not name or name in used:
            base = name or refusal_text(catalog_refusal("import.unnamed_column", column=_column_letter(i)))
            col = base
            for n in itertools.count(2):
                if col not in taken:
                    break
                col = f"{base} ({n})"
            taken.add(col)
            given.append(col)
        used.add(name)
        cols.append(col)
        kept.append(i)
    if given:
        notes.append(catalog_refusal("import.note_headings", columns=_some(given)))
    return cols, [[line[i] if i < len(line) else "" for i in kept] for line in lines]


def _grid(header: list[str], lines: list[list[str]], notes: list[dict] | None = None) -> tuple[list[str], list[dict]]:
    """(columns, rows) for a header and its data lines, shared by CSV and XLSX.

    The grid ends at the last column holding any value, so trailing columns that
    are empty everywhere (a workbook's formatted but unused cells) are dropped.
    A missing cell is empty.

    Rows are keyed by header text, so every column that holds a value must have
    a header of its own: a filled column with a blank header, or two columns
    with the same header, would lose values when the row is built. Either is
    given a name the user can map or skip when ``notes`` can say so
    (``_name_columns``), and refused before any row exists when not, naming the column.
    """
    width = max((_filled_width(line) for line in [header, *lines]), default=0)
    cols = header[:width] + [""] * (width - len(header))
    if notes is not None:
        cols, lines = _name_columns(cols, lines, notes)
        width = len(cols)
    last_named = max((i for i, c in enumerate(cols) if c.strip()), default=-1)
    seen: dict[str, int] = {}
    for i, col in enumerate(cols):
        name = col.strip()
        if name:
            if name in seen:
                raise TabularError(
                    catalog_refusal("import.err_header_duplicate", first=_column_letter(seen[name]),
                      column=_column_letter(i), header=repr(name)),
                    column=_column_letter(i), code="duplicate_header",
                )
            seen[name] = i
        elif any(i < len(line) and line[i] for line in lines):
            if i > last_named:
                raise TabularError(
                    catalog_refusal("import.err_column_unnamed", column=_column_letter(i)),
                    column=_column_letter(i), code="extra_columns",
                )
            raise TabularError(
                catalog_refusal("import.err_column_unnamed", column=_column_letter(i)),
                column=_column_letter(i), code="no_header",
            )
    rows = [{cols[i]: (line[i] if i < len(line) else "") for i in range(width)} for line in lines]
    return cols, rows


def _stringify(value: Any) -> str:
    """Render an xlsx cell value the way the CSV path sees it: integral numbers
    without a trailing ``.0``, a fraction as its shortest exact digits written out (0.00001,
    never the float's 1e-05, which money's reader refuses as typed text), dates as ISO,
    everything else as its string."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return str(int(value)) if value.is_integer() else figure_text(value)
    if isinstance(value, datetime.datetime):
        if (value.hour, value.minute, value.second, value.microsecond) == (0, 0, 0, 0):
            return value.date().isoformat()
        return value.isoformat()
    if isinstance(value, (datetime.date, datetime.time)):
        return value.isoformat()
    return str(value)


def _sheet_is_empty(ws) -> bool:
    ws.reset_dimensions()
    for row in ws.iter_rows(values_only=True):
        if any(c is not None and str(c).strip() != "" for c in row):
            return False
    return True


def _saved_results(data: bytes, sheet: str, lines: list[list[str]], formulas: dict[int, list[tuple[int, int, str]]],
                   notes: list[dict]) -> None:
    """Fills the formula cells of ``lines`` with the results the spreadsheet program saved, and
    names them in ``notes``. ``formulas`` is, by sheet row, each cell's (line, column, letter). A cell without
    a saved result, or whose result is an error, stays empty and is named by its position."""
    workbook = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    columns: dict[int, str] = {}
    empty: list[str] = []
    try:
        worksheet = workbook[sheet]
        worksheet.reset_dimensions()
        for number, cells in enumerate(worksheet.iter_rows(), 1):
            for line, i, letter in formulas.get(number, ()):
                cell = cells[i] if i < len(cells) else None
                value = "" if cell is None or getattr(cell, "data_type", None) == "e" else _stringify(cell.value)
                lines[line][i] = value
                if value:
                    columns[i] = letter
                else:
                    empty.append(f"{letter}{number}")
    finally:
        workbook.close()
    if columns:
        notes.append(catalog_refusal("import.note_formula", columns=_some(columns[i] for i in sorted(columns))))
    if empty:
        notes.append(catalog_refusal("import.note_formula_empty", cells=_some(empty)))


def _xlsx_lines(data: bytes, *, sheet: str | None, limits: Limits | None = None,
                notes: list[dict] | None = None) -> list[list[str]]:
    """Every row of one workbook sheet as cells.

    A zipfile pre-check bounds the directory, entry count and total uncompressed
    size before openpyxl parses anything, so a zip bomb is rejected up front. Exactly
    one non-empty sheet auto-selects; several with no chosen sheet raise with the
    available names. Formulas and external links are never evaluated: a formula cell
    takes its saved result when ``notes`` can say so (``_saved_results``), and raises with its
    position when not.
    """
    bounds = _limits(limits)
    if len(data) > bounds.file_bytes:
        raise TabularError(catalog_refusal("import.err_file_too_large"))

    file = io.BytesIO(data)
    if not zip_directory_fits(file):
        raise TabularError(catalog_refusal("import.err_xlsx_entries"))
    try:
        archive = zipfile.ZipFile(file)
    except ZIP_ERRORS as exc:
        raise TabularError(catalog_refusal("import.err_not_xlsx"), code="not_workbook") from exc
    infos = archive.infolist()
    if len(infos) > MAX_XLSX_ENTRIES:
        raise TabularError(catalog_refusal("import.err_xlsx_entries"))
    if sum(info.file_size for info in infos) > bounds.uncompressed:
        raise TabularError(catalog_refusal("import.err_xlsx_uncompressed"))
    try:
        for info in infos:  # openpyxl unpacks them itself, so each is checked here first
            check_zip_member(info)
    except ZipMemberRefused as exc:
        raise TabularError(catalog_refusal("import.err_not_xlsx"), code="not_workbook") from exc

    try:
        workbook = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=False)
    except (InvalidFileException, KeyError, *ZIP_ERRORS) as exc:
        raise TabularError(catalog_refusal("import.err_xlsx_open"), code="not_workbook") from exc

    try:
        names = list(workbook.sheetnames)
        if sheet is not None:
            if sheet not in names:
                raise TabularError(catalog_refusal("import.err_no_sheet", sheet=repr(sheet)), sheets=names)
            worksheet = workbook[sheet]
        else:
            non_empty = [name for name in names if not _sheet_is_empty(workbook[name])]
            if not non_empty:
                raise TabularError(catalog_refusal("import.err_workbook_empty"), code="empty")
            if len(non_empty) > 1:
                raise TabularError(catalog_refusal("import.err_sheet_required"), sheets=non_empty)
            worksheet = workbook[non_empty[0]]

        # The stored sheet dimension is written by whatever produced the file;
        # read every cell present rather than trusting it to size the rows.
        worksheet.reset_dimensions()
        lines: list[list[str]] = []
        width = 0
        formulas: dict[int, list[tuple[int, int, str]]] = {}
        for number, cells in enumerate(worksheet.iter_rows(), 1):
            values: list[str] = []
            for i, cell in enumerate(cells):
                value = cell.value
                if getattr(cell, "data_type", None) == "f":
                    if notes is not None:
                        formulas.setdefault(number, []).append((len(lines), i, cell.column_letter))
                        values.append("=")  # replaced by the saved result below
                        continue
                    raise TabularError(
                        catalog_refusal("import.err_formula"),
                        row=cell.row,
                        column=getattr(cell, "column_letter", None),
                        code="formula",
                    )
                values.append(_stringify(value))
            if lines and not any(values):
                continue
            # The same bounds as CSV, counted on the widest row actually read,
            # so a ragged row wider than the header counts in full.
            width = max(width, _filled_width(values))
            _enforce_bounds(width, len(lines), bounds)
            lines.append(values)
        if formulas:
            _saved_results(data, worksheet.title, lines, formulas, notes)
        return lines
    finally:
        workbook.close()


def read_xlsx(data: bytes, *, sheet: str | None, header_row: int = 0) -> tuple[list[str], list[dict]]:
    """Parse an .xlsx workbook into (header, rows), row ``header_row`` as the header."""
    return _table(_xlsx_lines(data, sheet=sheet), header_row)


def is_workbook(filename: str) -> bool:
    return Path(filename).suffix.lower() in (".xlsx", ".xlsm")


def _lines(data: bytes, filename: str, *, sheet: str | None, encoding: str | None = None,
           notes: list[dict] | None = None) -> tuple[list[list[str]], str]:
    """(lines, delimiter) by file suffix, the delimiter empty for a workbook. A workbook's macros
    are never read. .xls and everything else raise."""
    if len(data) > MAX_TABLE_BYTES:
        raise TabularError(catalog_refusal("import.err_file_too_large"))
    if is_workbook(filename):
        return _xlsx_lines(data, sheet=sheet, notes=notes), ""
    suffix = Path(filename).suffix.lower()
    if suffix in (".csv", ".tsv", ".txt"):
        text = decode_text(data, filename, encoding)
        delimiter = delimiter_of(text)
        return _csv_lines(text, delimiter), delimiter
    raise TabularError(catalog_refusal("import.err_unsupported_type", type=suffix or repr(filename)), code="unsupported_type")


def _read_table(lines: list[list[str]], delimiter: str, header_row: int,
                notes: list[dict] | None) -> tuple[list[str], list[dict]]:
    cols, rows = _table(lines, header_row, notes, separated=bool(delimiter))
    if delimiter == ";" and notes is not None:
        _read_decimal_commas(cols, rows, notes)
    return cols, rows


def read_table(
    data: bytes,
    filename: str,
    *,
    sheet: str | None = None,
    header_row: int = 0,
    notes: list[dict] | None = None,
) -> tuple[list[str], list[dict]]:
    """(header, rows) of a CSV, text or workbook file, line ``header_row`` as the header.
    Every format enters the same grid, so a workbook and the same data saved as
    CSV read identically. What was read differently from how the file writes it is
    added to ``notes`` (keyed messages), for the caller to show; without ``notes`` every
    cell reads as written, and a file that cannot be read so is refused."""
    return _read_table(*_lines(data, filename, sheet=sheet, notes=notes), header_row, notes)


# Lines searched for the header row: a title, a note and a blank line above the
# header are common; a header further down is chosen by the user.
HEADER_SEARCH_LINES = 10


def known_headers(target_cols: Collection[str]) -> frozenset[str]:
    """Normalized headers that name one of ``target_cols`` or a common alias of a field."""
    return frozenset({normalize_header(c) for c in target_cols} | set(_COMMON_ALIASES))


def read_table_at_header(
    data: bytes,
    filename: str,
    *,
    sheet: str | None = None,
    header_row: int | None = None,
    known: Collection[str] = (),
    encoding: str | None = None,
    notes: list[dict] | None = None,
) -> tuple[list[str], list[dict], int]:
    """(header, rows, header row) of a CSV, text or workbook file whose header row is
    chosen (``header_row``) or found among its leading lines (``detect_header_row``).

    When no line is clearly the header, raises with code ``header_row`` and the
    leading lines, so the caller can ask which one it is. Every importer that
    reads a file reads it here, so a workbook and a CSV choose their header the
    same way. ``encoding`` is the one chosen for a text (``decode_text``);
    ``notes`` as in ``read_table``.
    """
    lines, delimiter = _lines(data, filename, sheet=sheet, encoding=encoding, notes=notes)
    if not any(any(line) for line in lines):
        raise TabularError(catalog_refusal("import.err_empty", file=filename), code="empty")
    if header_row is None:
        header_row = detect_header_row(lines[:HEADER_SEARCH_LINES], known)
        if header_row is None:
            raise TabularError(
                catalog_refusal("import.err_choose_header_row"), code="header_row",
                header_lines=lines[:HEADER_SEARCH_LINES],
            )
    return (*_read_table(lines, delimiter, header_row, notes), header_row)


def detect_header_row(lines: list[list[str]], known: Collection[str]) -> int | None:
    """The header row among ``lines``, or None when it is not clear.

    A line is a candidate when every filled cell is text (no numbers) and at
    least two cells name a known column (``known`` holds normalized headers).
    The candidate naming the most known columns is the header when it is the
    only one with that count; ties and files where no line qualifies return
    None, except a file whose first line reads as a header (text in two or
    more cells, or in the only column), which is read as one as before.
    """
    def _numeric(cell: str) -> bool:
        return money_number(cell) is not None

    scores: dict[int, int] = {}
    for index, line in enumerate(lines):
        filled = [c.strip() for c in line if c.strip()]
        if len(filled) < 2 or any(_numeric(c) for c in filled):
            continue
        hits = sum(1 for c in filled if normalize_header(c) in known)
        if hits >= 2:
            scores[index] = hits
    if scores:
        best = max(scores.values())
        winners = [i for i, score in scores.items() if score == best]
        return winners[0] if len(winners) == 1 else None
    first = [c.strip() for c in (lines[0] if lines else []) if c.strip()]
    width = max((_filled_width(line) for line in lines), default=0)
    if first and not any(_numeric(c) for c in first) and (len(first) >= 2 or width == 1):
        return 0
    return None
