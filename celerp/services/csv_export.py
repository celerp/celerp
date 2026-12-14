"""Shared pieces of the CSV exports: the exported column set and the row stream.

Every export takes the same ``cols`` query parameter the screens send, so a user exports exactly
the columns they see, in the order they see them. The column set is closed per export: an unknown
name is rejected with a message naming it rather than silently dropped."""

from __future__ import annotations

import csv
import io
from collections.abc import AsyncIterator, Iterable

from fastapi import HTTPException
from ui.i18n import t


def resolve_export_cols(cols: str | None, default: list[str], allowed: Iterable[str]) -> list[str]:
    """The columns an export emits: ``cols`` (comma separated, screen order) when given, else
    ``default``. Names outside ``allowed`` raise 422 naming them."""
    if not cols:
        return list(default)
    wanted = [c.strip() for c in cols.split(",") if c.strip()]
    if not wanted:
        return list(default)
    allowed_set = set(allowed)
    unknown = [c for c in wanted if c not in allowed_set]
    if unknown:
        raise HTTPException(
            status_code=422,
            detail=t("import.err_unknown_export_column_s_unknown_choose", unknown=', '.join(unknown), allowed_set=', '.join(sorted(allowed_set))),
        )
    return wanted


# The import form field a user ticks to say the file is a Celerp export (see csv_unquote_rows).
CELERP_EXPORT_FIELD = "celerp_export"

_FORMULA_START = ("=", "+", "-", "@", "\t", "\r")


def _guarded(cell: str) -> bool:
    """Whether csv_safe quotes *cell*: it starts with a formula trigger character, after
    any quotes of its own (so a stored "'=x" is quoted too and reads back as stored)."""
    rest = cell.lstrip("'")
    return bool(rest) and rest[0] in _FORMULA_START


def csv_safe(cell):
    """Neutralize spreadsheet formula injection: user-authored strings (memos, account and
    contact names) must never execute when the export is opened in a spreadsheet, so string
    cells starting with a formula trigger character get a leading single quote."""
    if isinstance(cell, str) and _guarded(cell):
        return "'" + cell
    return cell


def csv_unquote_rows(rows: list[dict]) -> list[dict]:
    """The reverse of `csv_safe` for rows read back from a Celerp export: a cell the export
    protected comes back as the value the user stored, so export then import is identity for
    every value. Only for a file known to be a Celerp export: in any other file a leading
    quote is the user's own data. Rows are changed in place and returned."""
    for row in rows:
        for key, cell in row.items():
            if isinstance(cell, str) and cell[:1] == "'" and _guarded(cell[1:]):
                row[key] = cell[1:]
    return rows


def csv_line(cols: list[str], row: dict | None = None) -> str:
    """One CSV line: the header when ``row`` is None, else ``row`` restricted to ``cols``.
    Every cell goes through `csv_safe`."""
    cells = cols if row is None else ["" if row.get(c) is None else row.get(c) for c in cols]
    buf = io.StringIO()
    csv.writer(buf).writerow([csv_safe(c) for c in cells])
    return buf.getvalue()


async def csv_stream(cols: list[str], rows: Iterable[dict] | AsyncIterator[dict]) -> AsyncIterator[str]:
    """Header then one line per row, never buffering the whole export."""
    yield csv_line(cols)
    if hasattr(rows, "__aiter__"):
        async for row in rows:
            yield csv_line(cols, row)
    else:
        for row in rows:
            yield csv_line(cols, row)
