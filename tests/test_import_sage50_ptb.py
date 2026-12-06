# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Sage 50 (Peachtree): the company backup File > Back Up writes, one `.ptb` file, read as the
company's books. Every expected figure is stated by hand from the synthetic backup the
fixture builds (tests/fixtures/sage50_ptb/build.py), never taken from the reader's output."""

from __future__ import annotations

import struct
import zipfile
from datetime import date
from decimal import Decimal

import pytest

from celerp.importers.adapters.base import MigrationDecisions, ScanError
from celerp.importers.schema import CIFMode, CoverageClass
from fixtures.manager_io.support import artifact
from fixtures.sage50_ptb import build
from migration_support import (  # noqa: F401 - fixtures
    assert_rebuilds_from_ledger,
    migration_env,
    multipart,
    real_client,
    real_engine,
    scan_upload,
)
from test_migration_e2e import _passing, migrate
from ui.i18n import refusal_text, t

ETB = MigrationDecisions(mode=CIFMode.FULL_HISTORY, mappings={"currency": "ETB"})
CUTOVER = MigrationDecisions(mode=CIFMode.CUTOVER, cutover_date=date(2025, 1, 11), mappings={"currency": "ETB"})
BLOCKER = CoverageClass.UNSUPPORTED_FINANCIAL_BLOCKER
JAN, FEB = build.PERIOD_ENDS

# Each account's closing balance, as Sage 50 keeps it per period end (zero balances left out).
OPENING = {"10200": Decimal("5000.00"), "12000": Decimal("1000.00"), "39005": Decimal("-6000.00")}
CLOSING = {
    JAN: {"10200": Decimal("5115.00"), "11000": Decimal("230.00"), "12000": Decimal("1300.00"),
          "20000": Decimal("-300.00"), "23100": Decimal("-45.00"), "39005": Decimal("-6000.00"),
          "40000": Decimal("-300.00")},
    FEB: {"10200": Decimal("4815.00"), "11000": Decimal("287.50"), "12000": Decimal("1050.00"),
          "23100": Decimal("-52.50"), "39005": Decimal("-6000.00"), "40000": Decimal("-350.00"),
          "50000": Decimal("250.00")},
}


# ── Helpers ───────────────────────────────────────────────────────────────────

def _artifact(tmp_path, data: bytes, name: str = "Books.ptb"):
    path = tmp_path / name
    path.write_bytes(data)
    return artifact(path)


def _read(tmp_path, data: bytes):
    from celerp.importers.adapters.sage50.book import read_ptb

    return read_ptb(_artifact(tmp_path, data), "ETB")


def _book(tmp_path, tables=None, **kwargs):
    return _read(tmp_path, build.ptb(tables, **kwargs))


def test_ptb_records_holding_past_the_held_limit_refused(tmp_path, monkeypatch):
    """The files fit the held limit, but the records read from them hold more: the read is charged
    by what it builds and refused as too large."""
    import io
    import zipfile

    from celerp.importers import tabular

    data = build.ptb()
    monkeypatch.setattr(tabular, "MAX_HELD", sum(i.file_size for i in zipfile.ZipFile(io.BytesIO(data)).infolist()) + 1)
    with pytest.raises(ScanError) as refused:
        _read(tmp_path, data)
    assert str(refused.value) == t("migration.err_file_too_large")


BOOKKEEPING = 16 << 10  # the reader's own objects, whatever the file's size


def _held_beside(build_once) -> tuple[int, int]:
    """What `build_once()` (returning its Holding) leaves held, measured after a warm-up, and what
    the Holding was charged."""
    import tracemalloc

    build_once()
    tracemalloc.start()
    try:
        kept = build_once()
        held = tracemalloc.get_traced_memory()[0]
    finally:
        tracemalloc.stop()
    return held, kept[-1].held


def _holding():
    from celerp.importers import tabular

    return tabular.Holding(0, ScanError(t("migration.err_file_too_large")))


def test_ptb_page_table_of_a_long_allocation_chain_is_held_within_what_is_charged():
    """A table file whose page allocation tables chain on through many pages, each listing every
    entry in use, keeps its page map (a few hundred bytes per entry, hundreds of entries per page)
    within what the read's Holding was charged: the map is charged as it is built, so a file that
    maps to many times its own bytes is refused at the budget, never held unseen."""
    from celerp.importers.adapters.sage50 import btrieve

    chain = 40
    data = bytearray(build.dat(build.company()["Company"]))
    first = len(data) // build.PAGE
    struct.pack_into("<I", data, build.PAT_PAGES[1] * build.PAGE + 8, first)  # the current PAT goes on
    for n in range(chain):
        entries = [(build.FIRST_DATA, ord("I"))] * build.PAT_ENTRIES
        page = bytearray(build._pat(2, entries))
        struct.pack_into("<I", page, 8, first + n + 1 if n + 1 < chain else 0)
        data += page
    data = bytes(data)

    def build_once():
        holding = _holding()
        return btrieve._File(data, "Company", holding), holding

    held, charged = _held_beside(build_once)
    assert len(build_once()[0].pages) > chain * (build.PAT_ENTRIES - 1)
    assert held <= charged + BOOKKEEPING


def test_ptb_dictionary_of_many_fields_is_held_within_what_is_charged():
    """The dictionary's tables and fields, built from FILE.DDF and FIELD.DDF records, are charged
    as they are kept: a dictionary of many short fields holds more than its records' bytes and is
    never held past what the read was charged."""
    from celerp.importers.adapters.sage50 import ddf

    wide = build.Table("Wide", [build.Field(f"F{n}", build.STRING, 1) for n in range(20_000)])
    files = build.ddf({"Wide": wide})

    def build_once():
        holding = _holding()
        return ddf.dictionary(files["FILE.DDF"], files["FIELD.DDF"], holding), holding

    held, charged = _held_beside(build_once)
    assert held <= charged + BOOKKEEPING


@pytest.mark.parametrize("used", [0, -1])  # the dictionary's first file, and the last table file
def test_ptb_files_of_one_name_in_two_folders_refused_by_that_name(tmp_path, used):
    """The reader finds each file it uses by its name, letter case aside, without its folder: a
    backup holding two files of such a name is refused with the name repeated, never read with one
    of them dropped, and never told it has no dictionary."""
    import io

    data = io.BytesIO(build.ptb())
    with zipfile.ZipFile(data) as archive:
        first = archive.infolist()[used]
        repeat = first.filename.rsplit('/', 1)[-1]
        copy = (f"Other/{repeat.lower()}", archive.read(first))
    with zipfile.ZipFile(data, "a") as archive:
        archive.writestr(*copy)
    with pytest.raises(ScanError) as refused:
        _read(tmp_path, data.getvalue())
    assert str(refused.value) == t("migration.err_ptb_repeated_file", name="Books.ptb", file=repeat)


def test_ptb_unused_file_of_one_name_in_two_folders_is_read(tmp_path):
    """A file the reader never opens may repeat its name across folders (desktop.ini in two of
    them): the backup reads as it would without it."""
    import io

    data = io.BytesIO(build.ptb())
    with zipfile.ZipFile(data, "a") as archive:
        archive.writestr("Letters/desktop.ini", b"[x]")
        archive.writestr("Other/index.ddf", b"[x]")  # INDEX.DDF: the reader never opens it
        archive.writestr("Forms/DESKTOP.INI", b"[x]")
    assert _read(tmp_path, data.getvalue()).accounts == _book(tmp_path).accounts


def _adapter():
    from celerp.importers.adapters.sage50.adapter import Sage50Adapter

    return Sage50Adapter()


def _manifest(tmp_path, data: bytes, decisions: MigrationDecisions = ETB):
    return _adapter().build_manifest([_artifact(tmp_path, data)], decisions)


def _coverage(manifest) -> dict:
    return {r.source_type: r for r in manifest.coverage}


def _refusal(tmp_path, data: bytes) -> str:
    """What reading the backup refuses with: a named refusal, never another error."""
    with pytest.raises(ScanError) as refused:
        _read(tmp_path, data)
    return str(refused.value)


def _nonzero(balances: dict) -> dict:
    return {k: v for k, v in balances.items() if v}


def _moved(book, after: date, upto: date) -> dict:
    """What the journals post to each account after one day, up to and including another."""
    out: dict[str, Decimal] = {}
    for j in book.journals:
        if after < j.date <= upto:
            for ln in j.lines:
                out[ln.account] = out.get(ln.account, Decimal(0)) + ln.amount
    return _nonzero(out)


def _ties(book) -> None:
    """Every account moves from the opening balance to each period's close by what the journals post."""
    opening = book.trial_balances[build.OPENED]
    for end in build.PERIOD_ENDS:
        closing = book.trial_balances[end]
        assert _nonzero({a: closing.get(a, 0) - opening.get(a, 0) for a in {*opening, *closing}}) == _moved(
            book, build.OPENED, end), end


def _journal(book, key: str):
    [found] = [j for j in book.journals if j.key == key]
    return found


def _lines(journal) -> list[tuple[str, Decimal]]:
    return sorted((ln.account, ln.amount) for ln in journal.lines)


def _with_field(raw: bytes, tables, table: str, record: int, field: str):
    """`tables` with one field of one record (1-based) written as the raw bytes given."""
    tables[table].records[record - 1][field] = raw
    return tables


# ── Reading the books ─────────────────────────────────────────────────────────

def test_ptb_reads_chart_journals_to_book(tmp_path):
    book = _book(tmp_path)
    assert (book.company_name, book.base) == ("Highland Paper Trading", "ETB")
    accounts = book.accounts
    assert set(accounts) == {"10200", "11000", "12000", "20000", "23100", "39005", "40000", "50000", "64000"}
    assert (accounts["10200"].name, accounts["40000"].name) == ("Operating Cash", "Sales")
    assert [code for code, a in accounts.items() if not a.active] == ["64000"]
    assert {code: a.control for code, a in accounts.items() if a.control} == {
        "10200": "bank", "11000": "receivable", "12000": "inventory", "20000": "payable", "23100": "tax"}
    assert {name: tc.account for name, tc in book.tax_codes.items()} == {"Sales tax": "23100"}
    assert set(book.contacts) == {"Abebe Books", "Bole Cafe", "Paper Supply Ltd"}
    assert {code: i.price for code, i in book.items.items()} == {"PAPER-A4": Decimal("5"), "PEN-BLUE": Decimal("1.5")}

    assert sorted(j.key for j in book.journals) == [f"J:{n}" for n in range(1, 8)]
    assert _lines(_journal(book, "J:6")) == [("12000", Decimal("-250.00")), ("50000", Decimal("250.00"))]
    assert _journal(book, "J:6").date == date(2025, 2, 10)
    assert set(_journal(book, "J:3").settles) == {"S:1001"}
    assert set(_journal(book, "J:5").settles) == {"P:B501"}

    docs = book.documents
    assert {k: (d.doc_type, d.contact, d.total, d.tax_total) for k, d in docs.items()} == {
        "S:1001": ("invoice", "Abebe Books", Decimal("115.00"), Decimal("15.00")),
        "S:1002": ("invoice", "Bole Cafe", Decimal("230.00"), Decimal("30.00")),
        "S:1003": ("invoice", "Abebe Books", Decimal("57.50"), Decimal("7.50")),
        "P:B501": ("bill", "Paper Supply Ltd", Decimal("300.00"), Decimal("0.00")),
    }
    second = docs["S:1002"]
    assert (second.date, second.due) == (date(2025, 1, 12), date(2025, 2, 11))
    assert [(ln.item, ln.quantity, ln.net, ln.account) for ln in second.lines] == [
        ("PAPER-A4", Decimal("30"), Decimal("150.00"), "40000"),
        ("PEN-BLUE", Decimal("40"), Decimal("50.00"), "40000")]

    assert _nonzero(book.trial_balances[build.OPENED]) == OPENING
    assert {d: _nonzero(tb) for d, tb in book.trial_balances.items() if d != build.OPENED} == CLOSING
    _ties(book)


def test_ptb_unknown_ddf_type_is_listed_unread_and_the_record_still_read(tmp_path):
    """A field whose DDF type the reader does not know: listed in the coverage as unread, with
    its type, and every record that holds it still read."""
    tables = build.company()
    tables["Chart"].fields.append(build.Field("Rating", 99, 2))
    for r in tables["Chart"].records:
        r["Rating"] = b"\x07\x00"
    manifest = _manifest(tmp_path, build.ptb(tables))
    row = _coverage(manifest)["Chart field Rating (type 99)"]
    assert (row.count, row.coverage_class) == (9, CoverageClass.UNSUPPORTED_NONFINANCIAL)
    assert len(manifest.bundle.accounts) == 9


def test_ptb_bcd_negative_and_decimals(tmp_path):
    """Both negative sign nibbles (0xD, 0xB) and both positive ones (0xC, 0xF) read; decimals
    come from the field's Xe$Dec, kept exactly."""
    tables = build.company()
    rows = [r for r in tables["JrnlRow"].records if r["PostOrder"] == 6]
    rows[0]["Amount"] = build.bcd("250.00", 8, 2, sign=0xF)
    rows[1]["Amount"] = build.bcd("-250.00", 8, 2, sign=0xB)
    tables["LineItem"].records[1]["SalesPrice"] = build.bcd("1.5", 8, 4)
    book = _book(tmp_path, tables)
    assert _lines(_journal(book, "J:6")) == [("12000", Decimal("-250.00")), ("50000", Decimal("250.00"))]
    assert book.items["PEN-BLUE"].price == Decimal("1.5000")


@pytest.mark.parametrize("raw", [
    b"\x00\x00\x00\x00\x00\x0a\x00\x0c",   # a digit nibble of 0xA
    build.bcd("1.5", 8, 4, sign=0x3),       # a sign nibble that is no sign
])
def test_ptb_bcd_bad_nibble_refused_with_field(tmp_path, raw):
    tables = _with_field(raw, build.company(), "LineItem", 2, "SalesPrice")
    assert _refusal(tmp_path, build.ptb(tables)) == t(
        "migration.err_ptb_bcd", table="LineItem", record=2, field="SalesPrice")


def test_ptb_bcd_field_of_no_bytes_refuses_the_backup_as_damaged(tmp_path):
    """A dictionary that gives a packed decimal field no bytes at all describes a backup no Sage 50
    wrote: the backup is refused as damaged, never a server error."""
    from celerp.importers.adapters.base import SourceRevisionError
    from celerp.importers.adapters.sage50 import book as ptb

    tables = build.company()
    tables["Chart"].fields.append(build.Field("Rating", build.BCD, 0))
    for r in tables["Chart"].records:
        r["Rating"] = b""
    with pytest.raises(SourceRevisionError) as refused:
        _adapter().inspect([_artifact(tmp_path, build.ptb(tables))])
    assert str(refused.value) == t(ptb.DAMAGED, source=ptb.SOURCE_NAME)


def test_ddf_zero_date_empty_and_bad_date_refused(tmp_path):
    """All zero: no date (the general journal has no due date, periods 3 to 12 are not in use).
    Any other date that cannot be is refused, naming table, record and field."""
    book = _book(tmp_path)
    assert set(book.trial_balances) == {build.OPENED, JAN, FEB}
    assert "GJ1" not in {d.number for d in book.documents.values()}
    for raw in (b"\x01\x0d\xe9\x07", b"\x00\x01\xe9\x07", b"\x1e\x02\xe9\x07"):   # month 13, day 0, 30 February
        tables = _with_field(raw, build.company(), "JrnlHdr", 2, "TransactionDate")
        assert _refusal(tmp_path, build.ptb(tables)) == t(
            "migration.err_ptb_date", table="JrnlHdr", record=2, field="TransactionDate"), raw


def test_ddf_zero_terminated_text_ends_at_its_nul_and_floats_read():
    """A zero-terminated string stops at its first NUL, whatever follows it; 4 and 8 byte floats
    read as numbers."""
    from celerp.importers.adapters.sage50 import ddf

    table = ddf.Table("Notes", "NOTES.DAT", [ddf.Field("Memo", build.ZSTRING, 0, 8, 0),
                                             ddf.Field("Rate", build.FLOAT, 8, 8, 0),
                                             ddf.Field("Weight", build.FLOAT, 16, 4, 0)])
    raw = b"ABC\0xyz " + struct.pack("<d", 1.25) + struct.pack("<f", 0.5)
    assert ddf.values(table, raw, 1) == {"Memo": "ABC", "Rate": 1.25, "Weight": 0.5}


def test_ddf_short_dictionary_record_and_field_past_the_record_refused():
    """A FILE.DDF or FIELD.DDF record shorter than its layout, and a field that runs past the end
    of its record, are refused naming the table."""
    from celerp.importers.adapters.sage50 import ddf

    dictionary = build.ddf(build.company())
    short_file = build.Table("X$File", [build.Field("Xf$Id", build.UNSIGNED, 2)], [{"Xf$Id": 1}], "FILE.DDF")
    short_field = build.Table("X$Field", [build.Field("Xe$Id", build.UNSIGNED, 2)], [{"Xe$Id": 1}], "FIELD.DDF")
    for files, fields, table in ((build.dat(short_file), dictionary["FIELD.DDF"], "FILE.DDF"),
                                 (dictionary["FILE.DDF"], build.dat(short_field), "FIELD.DDF")):
        with pytest.raises(ScanError) as err:
            ddf.dictionary(files, fields, _holding())
        assert str(err.value) == t("migration.err_ptb_page", table=table, page=0)
    table = ddf.Table("Notes", "NOTES.DAT", [ddf.Field("Memo", build.STRING, 4, 8, 0)])
    with pytest.raises(ScanError) as err:
        ddf.values(table, b"\0" * 10, 1)
    assert str(err.value) == t("migration.err_ptb_page", table="Notes", page=0)


def test_ptb_trial_balance_reconciles(tmp_path):
    """A transaction whose rows do not balance is refused as damaged, naming it."""
    tables = build.company()
    [first] = [r for r in tables["JrnlRow"].records if r["PostOrder"] == 6 and r["RowNumber"] == 1]
    first["Amount"] = Decimal("251.00")
    refusal = _refusal(tmp_path, build.ptb(tables))
    assert refusal == t("migration.err_ptb_unbalanced", reference="GJ1", date="2025-02-10", difference="1.00")
    assert "https://github.com/celerp/celerp/issues" in refusal, "a transaction Sage 50 shows balanced was misread, not wrong in Sage 50"


@pytest.mark.asyncio
@pytest.mark.parametrize("decisions", [{"mode": "full_history"}, {"mode": "cutover", "cutover_date": "2025-01-31"}])
async def test_ptb_migrates_and_ties_to_every_period_close(real_engine, monkeypatch, tmp_path, decisions):
    """The backup migrates through the real runner with nothing rejected, and the ledger ties
    out against Sage 50's closing balance of every account at each period end in use; replaying
    the ledger gives back the records stored."""
    run, rejected = await migrate(real_engine, build.ptb(), "Books.ptb", {**decisions, "mappings": {"currency": "ETB"}},
                                  monkeypatch, tmp_path)
    assert rejected == []
    _passing(run)
    keys = {r["key"] for r in run.reconciliation["rows"] if r["check"] == "trial_balance_at"}
    assert {"10200@2025-02-28", "50000@2025-02-28", "11000@2025-02-28"} <= keys
    await assert_rebuilds_from_ledger(real_engine, run.company_id)


# ── What each special transaction is, from its own fields ────────────────────

@pytest.mark.parametrize("decisions", [ETB, CUTOVER])
@pytest.mark.parametrize("variant, label, note", [
    (lambda t: build.voided(t, "1002"), "Voided transaction", "migration.sage50_voided_note"),
    (lambda t: build.retained(t, "1002"), "Invoice or purchase with retainage", "migration.sage50_retainage_note"),
])
def test_ptb_voided_or_retained_invoice_is_the_journal_it_posted_and_stops_a_full_history(
        tmp_path, variant, label, note, decisions):
    """Never an active invoice: what it posted is carried, so every account ends at Sage 50's
    balance, and the coverage keeps a full history import from running."""
    data = build.ptb(variant(build.company()))
    book = _read(tmp_path, data)
    assert sorted(k for k, d in book.documents.items() if d.doc_type == "invoice") == ["S:1001", "S:1003"]
    _ties(book)
    row = _coverage(_manifest(tmp_path, data, decisions))[label]
    assert (row.count, row.coverage_class, row.note) == (1, BLOCKER, t(note))


@pytest.mark.parametrize("decisions", [ETB, CUTOVER])
def test_ptb_prepayment_settles_nothing_and_is_listed(tmp_path, decisions):
    """R4 is a 150.00 advance marked Prepayment: the journal it posted on the customer, settling
    nothing, and listed so a full history import does not run."""
    data = build.ptb(build.prepayment(build.company()))
    book = _read(tmp_path, data)
    [advance] = [j for j in book.journals if j.reference == "R4"]
    assert _lines(advance) == [("10200", Decimal("150.00")), ("11000", Decimal("-150.00"))]
    assert advance.contact == "Abebe Books" and not advance.settles
    row = _coverage(_manifest(tmp_path, data, decisions))["Prepayment"]
    assert (row.count, row.coverage_class, row.note) == (1, BLOCKER, t("migration.sage50_prepayment_note"))


def test_ptb_receipt_applied_to_an_invoice_not_in_the_backup_is_counted(tmp_path):
    """R5 pays invoice 9999, which the backup does not hold: it settles nothing and the coverage
    counts it."""
    tables = build.company()
    build.add_journal(tables, dict(TransactionDate=date(2025, 2, 20), JournalEx=build.RECEIPTS, Reference="R5",
                                   CustVendId=1, ApplyToInvoice="9999", Description="Payment"),
                      [("10200", "40.00", build.CASH, 0, "0", "Payment"),
                       ("11000", "-40.00", build.PARTY, 0, "0", "Abebe Books")])
    data = build.ptb(tables)
    [receipt] = [j for j in _read(tmp_path, data).journals if j.reference == "R5"]
    assert not receipt.settles
    assert _coverage(_manifest(tmp_path, data))["Receipt or payment applied to a record not in the backup"].count == 1


def test_ptb_quote_posts_nothing_and_is_counted(tmp_path):
    """Quote Q1 is not a sale: no document, no journal, the closing balances unchanged, and the
    coverage counts it."""
    data = build.ptb(build.quote(build.company()))
    book = _read(tmp_path, data)
    assert not [k for k in book.documents if "Q1" in k] and not [j for j in book.journals if j.reference == "Q1"]
    _ties(book)
    assert _coverage(_manifest(tmp_path, data))["Quote"].count == 1


def test_ptb_credit_memo_settles_the_invoice_it_applies_to(tmp_path):
    """CM1 (23.00) applied to invoice 1002 (230.00): the invoice still owes 207.00, the memo is
    used up, and Bole Cafe owes 207.00."""
    book = _read(tmp_path, build.ptb(build.credit_memo(build.company())))
    invoice, memo = book.documents["S:1002"], book.documents["S:CM1"]
    assert (invoice.paid, invoice.amount_due) == (Decimal("23.00"), Decimal("207.00"))
    assert (memo.doc_type, memo.total, memo.paid, memo.amount_due) == ("credit_note", Decimal("23.00"), Decimal("23.00"), 0)
    assert memo.applied == {"S:1002": Decimal("23.00")}  # the ledger links the memo to the invoice it credits
    assert book.aged["receivable"][1]["Bole Cafe"] == Decimal("207.00")
    _ties(book)


def test_ptb_invoice_numbers_used_twice_are_kept_apart(tmp_path):
    """Invoice number 1002 entered twice more for Bole Cafe: three invoices, none replacing
    another, the second told apart by its customer and the third by its transaction too."""
    tables = build.company()
    orders = [build.add_journal(tables, dict(TransactionDate=date(2025, 2, 3), JournalEx=build.SALES, Reference="1002",
                                             CustVendId=2, DateDue=date(2025, 3, 5), Description="Pens"),
                                [("11000", "11.50", build.PARTY, 0, "0", "Bole Cafe"),
                                 ("40000", "-10.00", build.LINE, 2, "8", "Blue pen"),
                                 ("23100", "-1.50", build.TAX, 0, "0", "Sales tax")])
              for _ in range(2)]
    docs = _read(tmp_path, build.ptb(tables)).documents
    assert {k: (d.contact, d.total) for k, d in docs.items() if d.number == "1002"} == {
        "S:1002": ("Bole Cafe", Decimal("230.00")),
        "S:1002|Bole Cafe": ("Bole Cafe", Decimal("11.50")),
        f"S:1002|Bole Cafe|{orders[1]}": ("Bole Cafe", Decimal("11.50"))}


def test_ptb_credit_memo_applied_to_a_number_repeated_for_one_customer_is_refused(tmp_path):
    """A second invoice numbered 1002 for Bole Cafe, besides the one credit memo CM1 applies to:
    nothing in the backup says which 1002 CM1 settles, so Celerp refuses rather than guessing."""
    tables = build.company()
    build.add_journal(tables, dict(TransactionDate=date(2025, 2, 5), JournalEx=build.SALES, Reference="1002",
                                   CustVendId=2, DateDue=date(2025, 3, 5), Description="More pens"),
                      [("11000", "11.50", build.PARTY, 0, "0", "Bole Cafe"),
                       ("40000", "-10.00", build.LINE, 2, "8", "Blue pen"),
                       ("23100", "-1.50", build.TAX, 0, "0", "Sales tax")])
    data = build.ptb(build.credit_memo(tables))
    with pytest.raises(ScanError) as refused:
        _read(tmp_path, data)
    from celerp.importers.adapters.sage50.book import SOURCE_NAME
    assert str(refused.value) == t("migration.err_source_document_number_repeated", source=SOURCE_NAME,
                                   number="1002", contact="Bole Cafe")


def _second_1001(tables, credit: bool) -> None:
    """Another sale numbered 1001 for Abebe Books before receipt R1 applies to 1001: a credit
    memo when `credit`, else a second invoice."""
    sign = -1 if credit else 1
    build.add_journal(tables, dict(TransactionDate=date(2025, 1, 3), JournalEx=build.SALES, Reference="1001",
                                   CustVendId=1, CreditMemo=int(credit), DateDue=date(2025, 2, 5),
                                   Description="Returned paper" if credit else "More paper"),
                      [("11000", f"{sign * 11.50:.2f}", build.PARTY, 0, "0", "Abebe Books"),
                       ("40000", f"{-sign * 10.00:.2f}", build.LINE, 1, "1", "A4 paper, ream"),
                       ("23100", f"{-sign * 1.50:.2f}", build.TAX, 0, "0", "Sales tax")])


def test_ptb_receipt_settles_the_invoice_not_a_credit_memo_of_the_same_number(tmp_path):
    """Credit memo 1001 for Abebe Books is listed before invoice 1001: receipt R1 applied to 1001
    still settles the invoice, the only document of that number it can pay."""
    tables = build.company()
    _second_1001(tables, credit=True)
    book = _read(tmp_path, build.ptb(tables))
    [receipt] = [j for j in book.journals if j.reference == "R1"]
    [target] = receipt.settles
    assert book.documents[target].doc_type == "invoice"


def test_ptb_receipt_applied_to_a_number_repeated_for_one_customer_is_refused(tmp_path):
    """Two invoices numbered 1001 for Abebe Books: nothing says which one R1 pays, so Celerp
    refuses rather than settling whichever the backup lists first."""
    tables = build.company()
    _second_1001(tables, credit=False)
    from celerp.importers.adapters.sage50.book import SOURCE_NAME
    with pytest.raises(ScanError) as refused:
        _read(tmp_path, build.ptb(tables))
    assert str(refused.value) == t("migration.err_source_document_number_repeated", source=SOURCE_NAME,
                                   number="1001", contact="Abebe Books")


def test_ptb_beginning_balance_posts_nothing_and_what_pays_it_relieves_the_customer(tmp_path):
    """Sage 50 keeps a customer's beginning balance outside the general ledger, whose beginning
    balances carry it: invoice 1001 posts nothing, and receipt R1 takes 115.00 off the customer."""
    data = build.ptb(build.beginning(build.company(), "1001"))
    book = _read(tmp_path, data)
    assert sorted(k for k, d in book.documents.items() if d.doc_type == "invoice") == ["S:1002", "S:1003"]
    assert "J:1" not in {j.key for j in book.journals}
    assert _lines(_journal(book, "J:3")) == [("10200", Decimal("115.00")), ("11000", Decimal("-115.00"))]
    _ties(book)
    row = _coverage(_manifest(tmp_path, data))["Customer or vendor beginning balance"]
    assert (row.count, row.coverage_class, row.note) == (1, BLOCKER, t("migration.sage50_beginning_note"))


# ── The Btrieve pages ─────────────────────────────────────────────────────────

def _holding():
    from celerp.importers import tabular

    return tabular.Holding(0, AssertionError("held past MAX_HELD"))


def _records(data: bytes, name: str) -> list[bytes]:
    from celerp.importers.adapters.sage50 import btrieve

    return btrieve.records(data, name, _holding())


def test_ptb_owner_key_xor_pages(tmp_path):
    """A table written with an owner key decodes to the same records as without one."""
    tables = build.company()
    key = bytes.fromhex("5a13c7e2009f41b8")
    expected = [build.record(tables["JrnlRow"], r) for r in tables["JrnlRow"].records]
    plain, keyed = build.dat(tables["JrnlRow"]), build.dat(tables["JrnlRow"], owner_key=key)
    assert plain != keyed
    assert _records(plain, "JrnlRow") == _records(keyed, "JrnlRow") == expected
    assert _book(tmp_path, tables, owner_key=key).trial_balances == _book(tmp_path, build.company()).trial_balances


def test_ptb_compressed_records_vrec(tmp_path):
    """Compressed records whose fragment chains cross V pages decode to their full length."""
    tables = build.company()
    chart = tables["Chart"]
    data = build.dat(chart, compressed=True, frag_split=7)
    assert build.page_kinds(data).count("V") > 1
    records = _records(data, "Chart")
    assert {len(r) for r in records} == {chart.length}
    assert records == [build.record(chart, r) for r in chart.records]
    book = _book(tmp_path, tables, compressed=("Chart", "JrnlRow"), frag_split=7)
    assert {d: _nonzero(tb) for d, tb in book.trial_balances.items() if d != build.OPENED} == CLOSING


# ── Refusals ──────────────────────────────────────────────────────────────────

NOT_A_PTB = "This is not a Sage 50 backup (.ptb): it has no FILE.DDF"


@pytest.mark.parametrize("data", [
    build.ptb(omit=("FILE.DDF",)),
    build.ptb(omit=("FILE.DDF", "FIELD.DDF", "INDEX.DDF")),
], ids=["no FILE.DDF", "no dictionary"])
def test_ptb_refuses_missing_ddf(tmp_path, data):
    with pytest.raises(ScanError) as refused:
        _adapter().inspect([_artifact(tmp_path, data)])
    assert NOT_A_PTB in str(refused.value)


def _crc_damaged(member: str) -> bytes:
    """A backup whose `member` holds one changed byte, so it fails its own check when unpacked."""
    import io

    data = bytearray(build.ptb())
    info = zipfile.ZipFile(io.BytesIO(bytes(data))).getinfo(member)
    start = info.header_offset + 30 + len(info.filename.encode()) + len(info.extra)
    data[start + info.compress_size // 2] ^= 0xFF
    return bytes(data)


@pytest.mark.parametrize("data", [b"not a zip at all", "FILE.DDF", "COMPANY.DAT"],
                         ids=["not a zip", "damaged dictionary", "damaged table file"])
def test_ptb_unreadable_or_damaged_refused_as_such_never_as_missing_its_dictionary(tmp_path, data):
    """A file that is no zip, or a backup one of whose files is damaged, is refused as unreadable:
    a backup that holds FILE.DDF is never told it has none."""
    data = data if isinstance(data, bytes) else _crc_damaged(data)
    with pytest.raises(ScanError) as refused:
        _read(tmp_path, data)
    assert str(refused.value) == t("migration.err_ptb_unreadable", name="Books.ptb")


def test_ptb_amounts_checked_against_the_chosen_currency(tmp_path):
    """Before a currency is chosen the backup reads with its question asked; once one is chosen,
    an amount finer than its minor units (57.50 in yen) refuses the backup by name."""
    data = build.ptb()
    assert [q.key for q in _adapter().inspect([_artifact(tmp_path, data)]).questions] == ["currency"]
    unanswered = MigrationDecisions(mode=CIFMode.FULL_HISTORY)
    for build_step in (_adapter().build_manifest, _adapter().source_expectations):
        with pytest.raises(ScanError) as refused:
            build_step([_artifact(tmp_path, data)], unanswered)
        assert str(refused.value) == t("migration.err_answer_missing", question=t("migration.sage50_currency_question"))
    yen = MigrationDecisions(mode=CIFMode.FULL_HISTORY, mappings={"currency": "JPY"})
    with pytest.raises(ScanError) as refused:
        _manifest(tmp_path, data, yen)
    assert "57.50" in str(refused.value) and "JPY" in str(refused.value)


def test_ptb_refuses_a_missing_table_file(tmp_path):
    """A dictionary naming a table whose file is not in the backup refuses it by the table."""
    tables = build.company()
    data = build.ptb(tables, members={tables["Chart"].location: None})
    assert _refusal(tmp_path, data) == t("migration.err_ptb_page", table="Chart", page=0)


def _put(data: bytes, pages: tuple[int, ...], offset: int, fmt: str, value) -> bytes:
    out = bytearray(data)
    for p in pages:
        struct.pack_into(fmt, out, p * build.PAGE + offset, value)
    return bytes(out)


def test_ptb_newer_copy_without_its_signature_is_passed_over():
    """Of a shadow pair, a copy with the higher usage count but no signature is not a copy."""
    chart = build.company()["Chart"]
    data = build.dat(chart)
    expected = _records(data, "Chart")
    assert expected
    stale = _put(_put(data, (0,), build.FCR_USAGE, "<I", 9), (0,), 0, "2s", b"XX")
    assert _records(stale, "Chart") == expected


@pytest.mark.timeout(10)
def test_ptb_refuses_a_fragment_chain_that_loops():
    """An empty fragment that names itself as the next one is refused, never followed forever."""
    chart = build.company()["Chart"]
    data = bytearray(build.dat(chart, compressed=True))
    first_v = build.FIRST_DATA + build.page_kinds(bytes(data)).index("V")
    logical, = struct.unpack_from("<I", data, first_v * build.PAGE)
    at = first_v * build.PAGE + build.PAGE_HEAD
    start, = struct.unpack_from("<H", data, at)
    struct.pack_into("<H", data, at + 2, start + build.FRAGMENT_HEAD)
    struct.pack_into("<IH", data, first_v * build.PAGE + start, logical, 0)
    with pytest.raises(ScanError) as refused:
        _records(bytes(data), "Chart")
    assert str(refused.value) == t("migration.err_ptb_page", table="Chart", page=logical)


def _damaged(how):
    tables = build.company()
    name, data = build.table_file(tables, "Chart")
    return build.ptb(tables, members={name: how(data)})


@pytest.mark.parametrize("how, page", [
    (lambda d: build.set_slot_count(d, build.FIRST_DATA, 400), 1),                   # more slots than the page holds
    (lambda d: build.set_pat(d, 1, physical=900), 1),                                 # a page past the end of the file
    (lambda d: d[:build.FIRST_DATA * build.PAGE + 100], 1),                           # the file cut inside a page
    (lambda d: build.set_pat(d, 1, kind=ord("Q")), 1),                                # a page type that is no type
    (lambda d: build.set_fcr(d, build.FCR_PHYSICAL, "<H", 163), 0),                   # physical != logical + 10
    (lambda d: build.set_fcr(d, build.FCR_PAGE_SIZE, "<H", 1000), 0),                 # not a Btrieve page size
    (lambda d: build.set_fcr(d, build.FCR_COUNT, "<I", 10), 0),                       # more records than the pages hold
    (lambda d: build.set_fcr(d, build.FCR_COUNT, "<I", 1), 1),                        # a page holds more records than the count
    (lambda d: d[:20], 0),                                                            # shorter than a control record
    (lambda d: d[:3 * build.PAGE + 100], 0),                                          # no room for both PAT copies
    (lambda d: _put(d, (1,), build.FCR_PAGE_SIZE, "<H", 2048), 0),                    # copies disagree on page size
    (lambda d: _put(d, build.FCR_PAGES, 0, "2s", b"XX"), 0),                          # no control record at all
    (lambda d: _put(d, build.PAT_PAGES, 8, "<I", 1), 0),                              # PAT chain into a control page
    (lambda d: _put(d, build.PAT_PAGES, 8, "<I", 900), 0),                            # PAT chain past the end
], ids=["slot count", "page past end", "cut", "page type", "physical length", "page size", "record count",
        "records past the count", "tiny", "no PAT room", "page size copies", "no FCR", "PAT chain back", "PAT chain past end"])
def test_ptb_refuses_truncated_page(tmp_path, how, page):
    assert _refusal(tmp_path, _damaged(how)) == t("migration.err_ptb_page", table="Chart", page=page)


def test_ptb_refuses_undecodable_text(tmp_path):
    """0x81 has no Windows-1252 character: refused naming table, record and field."""
    tables = _with_field(b"Caf\x81".ljust(30, b" "), build.company(), "Chart", 2, "AccountDescription")
    assert _refusal(tmp_path, build.ptb(tables)) == t(
        "migration.err_ptb_text", table="Chart", record=2, field="AccountDescription")


def test_ptb_directory_past_the_budget_refused_unopened(tmp_path, monkeypatch):
    """A backup whose zip directory would take more than opening it may hold is refused by name
    from its end records, before zipfile builds an entry for any member."""
    from celerp.importers import tabular
    from celerp.importers.adapters.sage50 import book as ptb_book

    def unopened(*args, **kwargs):
        raise AssertionError("the zip was opened")

    data = build.ptb()
    monkeypatch.setattr(tabular, "ZIP_METADATA_BUDGET", 100)
    monkeypatch.setattr(ptb_book.zipfile, "ZipFile", unopened)
    assert _refusal(tmp_path, data) == t("migration.err_file_too_large")


# ── Recognition and the scan routes ──────────────────────────────────────────

def test_ptb_detected_as_sage50(tmp_path, monkeypatch):
    from celerp.importers.adapters.registry import detect_adapter

    adapter = detect_adapter([_artifact(tmp_path, build.ptb())])
    assert adapter is not None and adapter.key == "sage50"
    tables_only = build.ptb(omit=("FILE.DDF", "FIELD.DDF", "INDEX.DDF"))
    assert not _adapter().detect([_artifact(tmp_path, tables_only, "Tables.zip")]).matched
    # A backup renamed to .zip is still one; a file that is not a zip, or a zip whose directory
    # is past the opening budget, is not, and the second is never opened.
    data = build.ptb()
    assert _adapter().detect([_artifact(tmp_path, data, "Backup.zip")]).matched
    assert not _adapter().detect([_artifact(tmp_path, b"not a zip at all", "Notes.zip")]).matched
    from celerp.importers import tabular
    from celerp.importers.adapters.sage50 import book as ptb_book

    def unopened(*args, **kwargs):
        raise AssertionError("the zip was opened")

    monkeypatch.setattr(tabular, "ZIP_METADATA_BUDGET", 100)
    monkeypatch.setattr(ptb_book.zipfile, "ZipFile", unopened)
    assert not _adapter().detect([_artifact(tmp_path, data, "Backup.zip")]).matched
    assert [s.extensions for s in _adapter().artifact_specs] == [(".ptb",)]


def _assert_ptb_scan(r) -> None:
    assert r.status_code == 200, r.text
    scan = r.json()["scan"]
    assert (scan["source_system"], scan["file_name"], scan["company_name"]) == (
        "sage50", "Books.ptb", "Highland Paper Trading")
    assert (scan["object_counts"]["Account"], scan["object_counts"]["Journal"]) == (9, 7)


@pytest.mark.asyncio
async def test_ptb_scans_through_bootstrap(client, migration_env, monkeypatch):
    """The backup uploaded to the bootstrap scan returns a Sage 50 scan with the company's
    accounts and journals."""
    from celerp.importers.adapters import registry

    monkeypatch.setattr(registry, "_ADAPTERS", (*registry._ADAPTERS, _adapter()))
    _assert_ptb_scan(await scan_upload(client, build.ptb(), name="Books.ptb"))


@pytest.mark.asyncio
async def test_ptb_scans_through_start_company(real_client, real_engine, migration_env, monkeypatch):
    """The backup uploaded at a login with no company left returns the same Sage 50 scan."""
    from celerp.importers.adapters import registry
    from test_company_reset_migration import _basic, _companyless

    monkeypatch.setattr(registry, "_ADAPTERS", (*registry._ADAPTERS, _adapter()))
    await _companyless(real_client, real_engine)
    _assert_ptb_scan(await real_client.post("/migrations/start-company/scan",
                                            files=multipart(("Books.ptb", build.ptb())), headers=_basic()))


@pytest.mark.asyncio
async def test_ptb_scan_without_dictionary_is_refused_by_name(client, migration_env, monkeypatch):
    """Chosen as Sage 50, a zip with no FILE.DDF is refused with the reason, not as an unknown source."""
    from celerp.importers.adapters import registry

    monkeypatch.setattr(registry, "_ADAPTERS", (*registry._ADAPTERS, _adapter()))
    r = await scan_upload(client, build.ptb(omit=("FILE.DDF",)), name="Books.ptb", source="sage50")
    assert r.status_code == 422, r.text
    assert NOT_A_PTB in refusal_text(r.json()["detail"])
