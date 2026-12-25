# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Read a source's export set: the files a user downloads from its export menus.

Each upload is a comma or tab separated text file, a workbook, or a plain zip
archive of them. Every file is matched to one of the source's layouts by its
header row and, for a report, the title printed above it; never by its name. A set
that is missing a required file, holds a file no layout matches or a file twice, a file
whose values cannot each be told by their heading (a column headed twice, a value under
none), or a report exported a period at a time whose periods overlap or leave a gap, is
refused with a message naming each file and what to export instead.
"""

from __future__ import annotations

import csv
import re
import sys
import zipfile
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from celerp.importers import tabular
from celerp.importers.adapters.base import CONVERSION_ERRORS, ArtifactSet, ScanError
from celerp.services.money import figure_text, money_number, round_places, to_decimal
from ui.i18n import t

UNREADABLE = "migration.err_export_unreadable"

# A ledger export runs to several hundred thousand rows; the set as a whole is bounded
# by the scan store's upload limit.
LIMITS = tabular.Limits(rows=2_000_000, cells=40_000_000, file_bytes=512 * 1024 * 1024,
                        uncompressed=1024 * 1024 * 1024)
MAX_MEMBERS = 200
HEADER_SEARCH = 20
ZERO = Decimal(0)


@dataclass(frozen=True)
class Layout:
    """One kind of file in a source's export set."""
    kind: str
    label: str                                 # the name the source's export menu gives it
    columns: frozenset[str]                    # normalized header cells the file must carry
    title: str | None = None                   # a report's title, printed above its header
    many: bool = False                         # the source writes it in batches or per year


@dataclass
class Table:
    name: str                                  # the uploaded file, or archive and member
    layout: Layout
    above: list[list[str]]                     # the report lines above the header
    header: list[str]
    rows: list[dict[str, str]] = field(default_factory=list)

    def value(self, row: dict[str, str], column: str) -> str:
        return row.get(column, "").strip()


def normalize(cell: str) -> str:
    return " ".join(cell.strip().lstrip("*").lower().split())


def _text(name: str, data: bytes) -> str:
    for encoding in ("utf-8-sig", "cp1252"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise ScanError(t(UNREADABLE, name=name))


def _lines(name: str, data: bytes, holding: tabular.Holding) -> list[list[str]]:
    """Every line of one file of the set, charged to the set's `holding` (which holds `data`)."""
    try:
        if data[:2] == b"PK":
            return tabular.workbook_lines(data, LIMITS, holding)
        text = _text(name, data)
        holding.hold(sys.getsizeof(text))
        first = text.split("\n", 1)[0]
        return tabular.delimited_lines(text, "\t" if first.count("\t") > first.count(",") else ",", LIMITS, holding)
    except tabular.TabularError as exc:
        raise ScanError(t("migration.err_export_unreadable_because", name=name, reason=str(exc))) from exc
    except (csv.Error, SyntaxError, *CONVERSION_ERRORS) as exc:
        # A cell past the parser's size limit, a workbook part that is not well-formed XML
        # (ElementTree's ParseError is a SyntaxError), or a value its parser cannot hold.
        raise ScanError(t(UNREADABLE, name=name)) from exc


def _is_workbook(archive: zipfile.ZipFile) -> bool:
    return "[Content_Types].xml" in archive.namelist()


def _whole(name: str, path: Path, holding: tabular.Holding) -> list[tuple[str, bytes]]:
    """The upload itself as the one file it holds, charged to `holding` before it is read."""
    holding.hold(path.stat().st_size)
    return [(name, path.read_bytes())]


def _members(name: str, path: Path, holding: tabular.Holding) -> list[tuple[str, bytes]]:
    """The files an upload holds: itself, or each file of a plain zip archive. A zip's directory
    is checked before it is read, and its files are charged to the shared unpack limits
    (tabular.BoundedZip, keeping them on `holding`) before any is read, never the archive whole."""
    with open(path, "rb") as file:
        if file.read(2) != b"PK":
            return _whole(name, path, holding)
        if not tabular.zip_directory_fits(file):
            raise ScanError(t("migration.err_export_archive_too_large", name=name))
        try:
            with zipfile.ZipFile(file) as archive:
                if _is_workbook(archive):
                    return _whole(name, path, holding)
                infos = [i for i in archive.infolist() if not i.is_dir()
                         and not i.filename.split("/")[-1].startswith(".") and "__MACOSX" not in i.filename]
                if len(infos) > MAX_MEMBERS:
                    raise ScanError(t("migration.err_export_archive_too_large", name=name))
                read = tabular.BoundedZip(archive, holding).read_all(infos)
                return [(f"{name}: {i.filename.split('/')[-1]}", read[i.filename]) for i in infos]
        except tabular.MemberTooLarge as exc:
            raise ScanError(t("migration.err_export_archive_too_large", name=name)) from exc
        except tabular.ZIP_ERRORS as exc:
            raise ScanError(t(UNREADABLE, name=name)) from exc


def _match(lines: list[list[str]], layouts: tuple[Layout, ...]) -> tuple[Layout, int] | None:
    """The layout a file's lines carry and the index of its header line. A report layout
    whose title is printed above its header wins over one matched on columns alone."""
    found: list[tuple[int, int, Layout, int]] = []
    for index, line in enumerate(lines[:HEADER_SEARCH]):
        cells = {normalize(c) for c in line if c.strip()}
        titles = {normalize(c) for above in lines[:index] for c in above if c.strip()}
        for layout in layouts:
            if not layout.columns <= cells:
                continue
            if layout.title and normalize(layout.title) not in titles:
                continue
            found.append((bool(layout.title), len(layout.columns), layout, index))
    if not found:
        return None
    _, _, layout, index = max(found, key=lambda f: (f[0], f[1], -f[3]))
    return layout, index


@dataclass(frozen=True)
class Stranger:
    """An uploaded file no layout matches, and why it could not be read ("" when it was read
    and is simply not a file of the set)."""
    name: str
    reason: str = ""


def read_set(artifacts: ArtifactSet, layouts: tuple[Layout, ...]) -> tuple[list[Table], list[Stranger]]:
    """Every file of the set matched to its layout, and the files no layout matches. Everything
    the read holds, across every file of the set, is charged to one Holding: once it passes
    MAX_HELD, the file that crossed it and every later one are refused as too large."""
    tables: list[Table] = []
    strangers: list[Stranger] = []
    holding = tabular.Holding(0, ScanError(t("migration.err_file_too_large")))
    for artifact in artifacts:
        try:
            if artifact.size_bytes > LIMITS.file_bytes:
                raise ScanError(t("migration.err_file_too_large"))
            members = _members(artifact.original_name, artifact.path, holding)
        except ScanError as exc:
            strangers.append(Stranger(artifact.original_name, str(exc)))
            continue
        for name, data in members:
            try:
                lines = _lines(name, data, holding)
            except ScanError as exc:
                strangers.append(Stranger(name, str(exc)))
                continue
            matched = _match(lines, layouts)
            if matched is None:
                strangers.append(Stranger(name))
                continue
            layout, index = matched
            header = [normalize(c) for c in lines[index]]
            try:
                tables.append(_table(name, layout, lines, index, header))
            except ScanError as exc:
                strangers.append(Stranger(name, str(exc)))
    return tables, strangers


def _table(name: str, layout: Layout, lines: list[list[str]], index: int, header: list[str]) -> Table:
    """The file's rows keyed by its header. Every value must sit under a heading of its own, so
    none is lost or read as another: a column headed twice, or a value under no heading, refuses
    the file. A report's first column may have no heading; it is read under ""."""
    seen: set[str] = set()
    for column, h in enumerate(header):
        if h and h in seen:
            raise ScanError(t("migration.err_export_column_twice", name=name, column=lines[index][column].strip()))
        seen.add(h)
    table = Table(name, layout, lines[:index], header)
    for line in lines[index + 1:]:
        if not any(c.strip() for c in line):
            continue
        stray = next((c.strip() for column, c in enumerate(line)
                      if column and c.strip() and (column >= len(header) or not header[column])), "")
        if stray:
            raise ScanError(t("migration.err_export_value_unheaded", name=name, value=stray))
        table.rows.append({h: (line[i] if i < len(line) else "") for i, h in enumerate(header) if h or i == 0})
    return table


def of(tables: list[Table], layout: Layout) -> list[Table]:
    return [tb for tb in tables if tb.layout.kind == layout.kind]


def report_heading(text: str) -> bool:
    return normalize(text).startswith(("as at", "as of", "for the", "from ")) or _PERIOD.match(text.strip()) is not None


def company_name(tables: list[Table]) -> str:
    """The company a report names above its header: the line that is neither its title nor its date."""
    for tb in tables:
        if tb.layout.title:
            for line in tb.above:
                cells = [c.strip() for c in line if c.strip()]
                if cells and normalize(cells[0]) != normalize(tb.layout.title) and not report_heading(cells[0]):
                    return cells[0]
    return ""


def as_at(tb: Table) -> date:
    """The date a report states its balances at: As at 31 Dec 2025, or As of."""
    for line in tb.above:
        for cell in line:
            if normalize(cell).startswith(("as at", "as of")):
                return report_date(cell)
    raise ScanError(t("migration.err_export_date", value=tb.layout.title or tb.name, where=tb.name))


def period(tb: Table) -> tuple[date, date]:
    """The period a report covers, from its heading: 1 January 2024 - 30 June 2024."""
    for line in tb.above:
        for cell in line:
            m = _PERIOD.match(cell.strip())
            if m:
                return report_date(m.group(1)), report_date(m.group(2))
    raise ScanError(t("migration.err_export_date", value=tb.layout.title or tb.name, where=tb.name))


# ── Cell values ───────────────────────────────────────────────────────────────

_ISO = re.compile(r"^(\d{4})-(\d{2})-(\d{2})(?:[ T].*)?$")
_SLASHED = re.compile(r"^(\d{1,2})[/.-](\d{1,2})[/.-](\d{4}|\d{2})$")
# The currency signs and codes a source prints beside an amount.
CURRENCY_SIGNS = ("$", "£", "€", "¥", "ETB", "Br", "ብር")
# The largest amount read, in digits before the point: no book holds a quadrillion, and a
# longer one is a damaged value that would overflow the money arithmetic.
MAX_DIGITS = 15
# The places past which a printed amount is a workbook's binary fraction, not the source's figure.
NOISE = 9
_PERIOD = re.compile(r"^(\d{1,2} \w+ \d{4}|\w+ \d{1,2}, \d{4}) ?[-\u2013] ?(\d{1,2} \w+ \d{4}|\w+ \d{1,2}, \d{4})$")


def _unsigned(text: str) -> str:
    """`text` without a currency sign or code printed before or after it."""
    for sign in CURRENCY_SIGNS:
        if text.startswith(sign):
            return text[len(sign):].strip()
        if text.endswith(sign):
            return text[:-len(sign)].strip()
    return text


def amount(value: str, where: str = "") -> Decimal:
    """A number as the source prints it: thousands separators, a currency sign or code before
    or after it and a negative in brackets are accepted; an empty cell is zero. Anything else,
    or a number of more than MAX_DIGITS digits, is refused by name."""
    text = value.strip()
    if not text:
        return ZERO
    negative = text.startswith("(") and text.endswith(")")
    text = text.strip("()").strip()
    sign = text[0] if text[:1] in "-+" else ""
    text = _unsigned(text[len(sign):].strip())
    # The figure is read through money's one reader (money.money_number): commas or spaces only
    # ever group thousands, so "12,50" or "12_50" is no number, never 1250.
    if not sign and text[:1] in ("-", "+"):  # a sign printed after the currency: "Br -5,000.00"
        sign, text = text[0], text[1:].strip()
    number = None if text.startswith("-") else money_number(text)  # a second sign is no number ("+" never is)
    if number is None:
        raise ScanError(t("migration.err_export_number", value=value, where=where))
    if sign == "-":
        number = -number
    if too_long(number):
        raise ScanError(t("migration.err_export_number", value=value, where=where))
    return -number if negative else number


def too_long(number: Decimal) -> bool:
    """An amount of more than MAX_DIGITS digits before the point: read from a set or worked out
    from one (a foreign amount at its rate), it is a damaged value, never one to carry."""
    return bool(number) and number.adjusted() >= MAX_DIGITS


def money(value: str, where: str = "") -> Decimal:
    """An amount exactly as the file prints it, never rounded to a currency: whether it fits its
    currency's minor units is checked once the currency is known (steps.check_precision). A
    workbook stores money as a binary fraction, 0.1 + 0.2 written 0.30000000000000004; no currency
    keeps more than four places, so a value printed past NOISE places is read at NOISE places."""
    return _noiseless(amount(value, where))


def double_money(number: float, where: str = "") -> Decimal:
    """A double (a JSON number, a DBF B field) as money, from its shortest decimal text: 1e-13 left
    over from a float sum is 0.0000000000001, then read at NOISE places as printed text is, and
    refused as printed text is past MAX_DIGITS digits."""
    figure = to_decimal(number)
    if too_long(figure):
        raise ScanError(t("migration.err_export_number", value=figure_text(figure), where=where))
    return _noiseless(figure)


def _noiseless(number: Decimal) -> Decimal:
    if number.as_tuple().exponent < -NOISE:
        number = round_places(number, NOISE).normalize()
    # Written as places, never as an exponent: a figure cut to NOISE places may normalize to 1E+3.
    return round_places(number, 0) if number.as_tuple().exponent > 0 else number


class DateReader:
    """Reads the set's slashed dates in one order, day first or month first, decided from
    every date the set prints: a part above 12 can only be a day. A source that always writes
    one order states it as `day_first`. A two-digit year is read as Python reads one: 69 to 99
    in the 1900s, 00 to 68 in the 2000s."""

    def __init__(self, samples: list[str], day_first: bool | None = None) -> None:
        if day_first is not None:
            self.day_first = day_first
            return
        day_first = month_first = False
        for text in samples:
            m = _SLASHED.match(text.strip())
            if m:
                a, b = int(m.group(1)), int(m.group(2))
                day_first |= a > 12
                month_first |= b > 12
        if day_first and month_first:
            raise ScanError(t("migration.err_export_dates_mixed"))
        slashed = any(_SLASHED.match(s.strip()) for s in samples)
        if slashed and not (day_first or month_first):
            raise ScanError(t("migration.err_export_dates_ambiguous"))
        self.day_first = day_first

    def __call__(self, value: str, where: str = "") -> date:
        text = value.strip()
        m = _ISO.match(text)
        try:
            if m:
                return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            m = _SLASHED.match(text)
            if m:
                a, b, year = int(m.group(1)), int(m.group(2)), int(m.group(3))
                if len(m.group(3)) == 2:
                    year += 1900 if year >= 69 else 2000
                return date(year, b, a) if self.day_first else date(year, a, b)
            return report_date(text)
        except (ValueError, ScanError) as exc:
            raise ScanError(t("migration.err_export_date", value=value, where=where)) from exc


def report_date(text: str) -> date:
    """A date as a report heading prints it: 31 Dec 2025 or 31 December 2025, after As at or As of."""
    text = text.strip()
    if normalize(text).startswith(("as at", "as of")):
        text = text[5:].strip()
    for pattern in ("%d %b %Y", "%d %B %Y", "%B %d, %Y", "%b %d, %Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, pattern).date()
        except ValueError:
            continue
    m = _ISO.match(text)
    if m:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    raise ScanError(t("migration.err_export_date", value=text, where=""))
