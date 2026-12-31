# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: MIT
"""Pure parsers for bank statements (CSV and OFX). No DB access."""

from __future__ import annotations

import re
from decimal import Decimal
from typing import Any, Literal, get_args

from celerp.importers.adapters.exports.files import DateReader, ScanError
from celerp.importers.tabular import known_headers, normalize_header, read_table_at_header
from celerp.services.money import money_number

# Known header aliases → canonical field names
_FIELD_ALIASES: dict[str, str] = {normalize_header(k): v for k, v in {
    # Date
    "date": "date", "transaction date": "date", "txn date": "date",
    "posting date": "date", "value date": "date",
    # Description
    "description": "description", "narrative": "description",
    "details": "description", "particulars": "description",
    "memo": "description", "remarks": "description",
    "transaction": "description", "transaction description": "description",
    # Amount (combined debit/credit sign)
    "amount": "amount", "net amount": "amount", "transaction amount": "amount",
    # Debit
    "debit": "debit", "dr": "debit", "withdrawals": "debit", "withdrawal": "debit",
    "debit amount": "debit", "paid out": "debit",
    # Credit
    "credit": "credit", "cr": "credit", "deposits": "credit", "deposit": "credit",
    "credit amount": "credit", "paid in": "credit",
    # Balance
    "balance": "balance", "running balance": "balance", "closing balance": "balance",
    "available balance": "balance",
    # Reference
    "reference": "reference", "ref": "reference", "cheque no": "reference",
    "check no": "reference", "transaction id": "reference", "txn id": "reference",
    "reference no": "reference",
}.items()}
_KNOWN_HEADERS = known_headers(_FIELD_ALIASES)

_REQUIRED_FIELDS = {"date", "description"}
_AMOUNT_FIELDS = {"amount", "debit", "credit"}


def _detect_column_map(headers: list[str]) -> dict[str, str] | None:
    """Return {canonical_field: header} or None if ambiguous: a field is missing, or the file
    names one of these columns twice (the reader numbers the second)."""
    mapping: dict[str, str] = {}
    for h in headers:
        canonical = _FIELD_ALIASES.get(normalize_header(h))
        if canonical and canonical not in mapping:
            mapping[canonical] = h

    has_required = _REQUIRED_FIELDS.issubset(mapping)
    has_amount = bool(_AMOUNT_FIELDS & set(mapping))
    repeated = any(f"{h} (2)" in headers for h in mapping.values())
    if has_required and has_amount and not repeated:
        return mapping
    return None


def _parse_decimal(raw: str) -> Decimal | None:
    """The figure a statement cell states, or None when it states none (money.money_number):
    currency symbols, a leading plus and parentheses (a negative) are marks, the rest is read
    as typed, so a decimal comma is never read as another number."""
    if not raw:
        return None
    cleaned = raw.strip()
    for sym in ("$", "€", "£", "¥", "฿", "₹"):
        cleaned = cleaned.replace(sym, "")
    cleaned = cleaned.strip()
    if cleaned.startswith("(") and cleaned.endswith(")"):
        cleaned = "-" + cleaned[1:-1]
    elif cleaned.startswith("+"):
        cleaned = cleaned[1:]
    return money_number(cleaned)


def _row_to_line(row: dict[str, str], col_map: dict[str, str], idx: int, *, debits_negative: bool) -> dict[str, Any]:
    """Convert a CSV row dict → normalised line dict using column_map. ``debits_negative``: the
    file prints no debit as a positive figure, so its negative ones are money out."""
    def get(field: str) -> str:
        return row.get(col_map.get(field, ""), "").strip()

    line_date = get("date")
    description = get("description")

    # Amount resolution: prefer combined amount, fall back to debit/credit
    amount = _parse_decimal(get("amount"))
    debit, credit = _parse_decimal(get("debit")), _parse_decimal(get("credit"))
    # A debit or credit cell that states no figure leaves the row unread, never read as zero.
    unread = (debit is None and get("debit")) or (credit is None and get("credit"))
    # Debit = outflow (negative), credit = inflow (positive)
    net = (credit or Decimal("0")) - (debit or Decimal("0")) if not unread and (debit or credit) else None
    flags = []
    if amount is None:
        amount = net
        if amount is None:
            flags = ["no_amount", *(["amount_unread"] if unread or get("amount") else [])]
        elif debit and debit < 0:
            flags = ["debit_negative"]
            if debits_negative:
                amount = (credit or Decimal("0")) + debit
    # A debit printed as a negative figure says the same as the amount beside it.
    elif net is not None and amount != net and not (amount < 0 and amount == debit and not credit):
        flags = ["amount_conflict"]
        # One figure, two directions: the column it stands in says which. Else the amount as stated.
        if abs(amount) == abs(net):
            amount = net

    raw_balance = _parse_decimal(get("balance")) if "balance" in col_map else None
    reference = get("reference") or None

    # A row with no readable amount is flagged, never stored as zero: Import refuses it.
    return {
        "line_date": line_date,
        "description": description,
        "amount": str(amount) if amount is not None else None,
        "raw_balance": str(raw_balance) if raw_balance is not None else None,
        "reference": reference,
        "flags": flags,
        "raw_csv_row": dict(row),
        "_row_idx": idx,
    }


# What a date such as 03/02/2026 starts with.
DateOrder = Literal["day", "month"]
DATE_ORDERS = get_args(DateOrder)
# A time printed after a date, a year-first date in any separator, and a date with its month in letters.
_CLOCK = re.compile(r"(?<=\d)[ T]+\d{1,2}[:.]\d{2}.*$")
_YEAR_FIRST = re.compile(r"(\d{4})[/.-](\d{1,2})[/.-](\d{1,2})")
_NAMED_MONTH = re.compile(r"(\d{1,2})[ /.-]([^\W\d_]+)[ /.-](\d{4})")


def _date_text(raw: str) -> str:
    """A statement date in the forms DateReader takes."""
    text = _CLOCK.sub("", raw.strip())
    if m := _YEAR_FIRST.fullmatch(text):
        return "-".join((m[1], m[2].zfill(2), m[3].zfill(2)))
    if m := _NAMED_MONTH.fullmatch(text):
        return " ".join(m.groups())
    return _ofx_date(text) or text if text.isdigit() else text


def read_dates(lines: list[dict], date_order: DateOrder | None = None) -> dict | None:
    """Write each line's date as YYYY-MM-DD. A date with a day above 12 reads one way only and
    proves the order of the others; when none does, or they disagree, ``date_order`` (which of
    the two comes first) settles it. Without that answer no date is changed and the question is
    returned: a date of the file and what it is each way. A date that cannot be read stays as
    written, for the review to flag."""
    readers = (DateReader([], day_first=True), DateReader([], day_first=False))

    def read(reader: DateReader, raw: str) -> str | None:
        try:
            return reader(_date_text(raw)).isoformat()
        except ScanError:
            return None

    dates = [tuple(read(r, line.get("line_date") or "") for r in readers) for line in lines]
    proven = {bool(day) for day, month in dates if bool(day) != bool(month)}
    if len(proven) == 1:
        (day_first,) = proven
    elif date_order is None:
        for line, both in zip(lines, dates):
            if all(both) and both[0] != both[1]:
                return {"kind": "date_order", "date": line["line_date"], **dict(zip(DATE_ORDERS, both))}
        day_first = True
    else:
        day_first = date_order == DATE_ORDERS[0]
    for line, both in zip(lines, dates):
        first, second = both if day_first else both[::-1]
        line["line_date"] = first or second or line.get("line_date")
    return None


def parse_bank_csv(content: bytes, column_map: dict[str, str] | None = None, *, filename: str = "statement.csv",
                   encoding: str | None = None, sheet: str | None = None, header_row: int | None = None) -> dict:
    """The lines of a text or workbook statement, read by the shared table reader.

    ``column_map`` is {canonical_field: column}; without one the columns are recognised by name.
    ``encoding``, ``sheet`` and ``header_row`` are the answers to a TabularError that asks for one.

    Returns:
        {
            "needs_mapping": bool,
            "headers": list[str],
            "lines": list[dict],   # populated when mapping is known
            "notes": list[dict],   # what was read differently from how the file writes it
        }
    """
    notes: list[dict] = []
    headers, rows, _ = read_table_at_header(content, filename, sheet=sheet, header_row=header_row,
                                            known=_KNOWN_HEADERS, encoding=encoding, notes=notes)
    column_map = column_map or _detect_column_map(headers)
    if column_map is None:
        return {"needs_mapping": True, "headers": headers, "lines": [], "notes": notes}
    # Columns the reader had to name are only of interest where the columns are chosen.
    notes = [n for n in notes if n["message_key"] != "import.note_headings"]
    debits = [_parse_decimal(r.get(column_map.get("debit", ""), "")) for r in rows]
    debits_negative = not any(d and d > 0 for d in debits)
    lines = [_row_to_line(r, column_map, i, debits_negative=debits_negative) for i, r in enumerate(rows)]
    return {"needs_mapping": False, "headers": headers, "lines": lines, "notes": notes}


# OFX: a tag scanner, never an XML parser, so no entity or DTD in an upload is expanded.
# OFX 1.x (SGML, unclosed leaf tags) and 2.x (XML) both put each leaf value right after
# its opening tag, up to the next "<".
def _ofx_date(raw: str) -> str | None:
    digits = raw.strip()[:8]
    return f"{digits[:4]}-{digits[4:6]}-{digits[6:8]}" if len(digits) == 8 and digits.isdigit() else None


def parse_ofx(content: bytes) -> dict:
    """An OFX statement: its period, currency, closing balance and lines, each line with its
    FITID as the reference (the line's identity) and BANKACCTTO as its counterparty account."""
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = content.decode("latin-1")
    out: dict[str, Any] = {"period_start": None, "period_end": None, "closing_balance": None,
                           "currency": None, "lines": []}
    line: dict[str, Any] | None = None
    section: list[str] = []
    for match in re.finditer(r"<(/?)([A-Za-z0-9.]+)>([^<]*)", text):
        closing, tag, value = match.group(1), match.group(2).upper(), match.group(3).strip()
        if closing:
            if tag == "STMTTRN" and line is not None:
                out["lines"].append(line)
                line = None
            if section and section[-1] == tag:
                section.pop()
            continue
        if tag == "STMTTRN":
            line = {"line_date": None, "description": "", "amount": None, "raw_balance": None,
                    "reference": None, "counterparty_account": None, "flags": [], "source": "ofx"}
            continue
        if tag in ("LEDGERBAL", "BANKACCTTO"):
            section.append(tag)
            continue
        if not value:
            continue
        if line is not None:
            if tag == "DTPOSTED":
                line["line_date"] = _ofx_date(value)
            elif tag == "TRNAMT":
                amount = _parse_decimal(value)
                line["amount"] = None if amount is None else str(amount)
                line["flags"] = [] if amount is not None else ["no_amount"]
            elif tag == "FITID":
                line["reference"] = value
            elif tag == "NAME":
                line["description"] = (value + " " + line["description"]).strip()
            elif tag == "MEMO":
                line["description"] = (line["description"] + " " + value).strip()
            elif tag == "ACCTID" and section and section[-1] == "BANKACCTTO":
                line["counterparty_account"] = value
        elif tag == "DTSTART":
            out["period_start"] = _ofx_date(value)
        elif tag == "DTEND":
            out["period_end"] = _ofx_date(value)
        elif tag == "CURDEF":
            out["currency"] = value.upper()
        elif tag == "BALAMT" and section and section[-1] == "LEDGERBAL":
            amount = _parse_decimal(value)
            out["closing_balance"] = None if amount is None else str(amount)
    if line is not None:
        out["lines"].append(line)
    return out
