# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Export-set sources: a set of report and list exports read as one company's books.

The fixture is a fictitious company's three years of trading, written the way the
source's export menus write it."""

from __future__ import annotations

import io
import zipfile
from datetime import date
from decimal import Decimal
from functools import cache

import openpyxl
import pytest

from celerp.importers.adapters.base import MigrationDecisions, ScanError
from celerp.importers.adapters.registry import get_adapter
from celerp.importers.schema import CIFMode, CoverageClass, ReconciliationMeasure as M
from fixtures.manager_io.support import BASIC, artifact
from fixtures.qbo_export import build as qbo
from fixtures.xero_snapshot import build
from migration_support import maker, real_engine, zipped  # noqa: F401
from test_adapter_output_pins import CASES
from test_migration_e2e import _maps, _passing, migrate_set
from ui.i18n import t

FULL = MigrationDecisions(mode=CIFMode.FULL_HISTORY)
CUTOVER = date(2025, 6, 30)


@cache
def _qbo() -> tuple[tuple[str, bytes], ...]:
    return tuple(qbo.files().items())


def _holding(content: str | bytes):
    """One read's Holding, charged `content` as a reader charges the text or bytes it holds."""
    import sys

    from celerp.importers import tabular

    return tabular.Holding(sys.getsizeof(content) if isinstance(content, str) else len(content), tabular._too_large())


def _set(tmp_path, files) -> list:
    folder = tmp_path / "upload"
    folder.mkdir(exist_ok=True)
    out = []
    for name, data in files:
        (folder / name).write_bytes(data)
        out.append(artifact(folder / name))
    return out


def _qbo_zip(tmp_path, files, folder: str = "") -> list:
    """QuickBooks Online files as the one Export data zip they arrive in."""
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as z:
        for name, data in files:
            z.writestr(f"{folder}{name}", data)
    return _set(tmp_path, [("export.zip", archive.getvalue())])


def _qbo_adapter():
    from celerp.importers.adapters.exports import QuickBooksOnlineAdapter

    return QuickBooksOnlineAdapter()


# ── Recognition ───────────────────────────────────────────────────────────────


def _many_files(count: int) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_STORED) as z:
        for k in range(count):
            z.writestr(f"{k:08d}.csv", b"")
    return out.getvalue()


@pytest.mark.asyncio
@pytest.mark.parametrize("source", [None, "quickbooks_online"])
async def test_a_zip_listing_more_files_than_the_server_holds_is_refused_without_reading_it(client, monkeypatch,
                                                                                            tmp_path, source):
    """A zip of 300,000 empty files, offered to every reader or to one chosen: each refuses it from
    the size its directory declares, without holding the upload or its directory."""
    from celerp.config import settings
    from migration_support import recognition_peak, scan_upload

    monkeypatch.setattr(settings, "data_dir", tmp_path)
    data = _many_files(300_000)
    peaks = recognition_peak(monkeypatch)
    r = await scan_upload(client, data, name="books.zip", source=source)
    assert r.status_code == 422, r.text
    assert peaks and max(peaks) < 16 * 1024 ** 2, f"{len(data) / 2 ** 20:.0f} MiB upload, peaks {peaks}"


def test_a_file_beyond_what_an_export_set_reads_is_named_without_being_read(tmp_path, monkeypatch):
    from celerp.importers.adapters.exports import files

    many = _set(tmp_path, [("many.zip", _many_files(300_000))])
    _, strangers = files.read_set(many, ())
    assert [s.reason for s in strangers] == [t("migration.err_export_archive_too_large", name="many.zip")]
    whole = _set(tmp_path, [("Customers.xlsx", dict(_qbo())["Customers.xlsx"])])
    monkeypatch.setattr(files, "LIMITS", files.tabular.Limits(files.LIMITS.rows, files.LIMITS.cells,
                                                              whole[0].size_bytes - 1, files.LIMITS.uncompressed))
    monkeypatch.setattr(type(whole[0].path), "read_bytes", lambda self: pytest.fail(f"{self.name} was read"))
    _, strangers = files.read_set(whole, ())
    assert [s.reason for s in strangers] == [t("migration.err_file_too_large")]


def test_a_workbook_listing_more_entries_than_the_server_holds_is_refused_before_it_is_parsed():
    import tracemalloc

    from celerp.importers import tabular
    from celerp.importers.adapters.exports import files

    data = _many_files(300_000)
    tracemalloc.start()
    try:
        with pytest.raises(tabular.TabularError) as refused:
            tabular.workbook_lines(data, files.LIMITS, _holding(data))
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert str(refused.value) == t("import.err_xlsx_entries")
    assert peak < 16 * 1024 ** 2, f"{peak / 2 ** 20:.0f} MiB peak"


def test_slashed_dates_are_read_in_the_one_order_the_set_allows():
    from celerp.importers.adapters.exports.files import DateReader

    assert DateReader(["13/02/2024", "01/03/2024"])("01/03/2024") == date(2024, 3, 1)
    assert DateReader(["02/13/2024", "01/03/2024"])("01/03/2024") == date(2024, 1, 3)
    assert DateReader(["2024-03-01"])("2024-03-01") == date(2024, 3, 1)
    with pytest.raises(ScanError, match="day or the month"):
        DateReader(["01/02/2024", "03/04/2024"])
    with pytest.raises(ScanError, match="both"):
        DateReader(["13/02/2024", "02/13/2024"])


# ── Masters and documents ─────────────────────────────────────────────────────

def test_an_export_set_holds_no_attachment(tmp_path):
    with pytest.raises(ScanError, match="This attachment is not in the uploaded file."):
        _qbo_adapter().read_attachment(_qbo_zip(tmp_path, _qbo()), FULL, "attachment:1")


# ── QuickBooks Online ─────────────────────────────────────────────────────────

def test_quickbooks_online_export_zip_is_recognised_by_content_alone(tmp_path):
    from celerp.importers.adapters.registry import detect_adapter

    files = _qbo_zip(tmp_path, [(f"report-{n}.xlsx", data) for n, (_, data) in enumerate(_qbo())])
    assert detect_adapter(files).key == "quickbooks_online"
    scan = _qbo_adapter().inspect(files)
    assert scan.company_name == build.COMPANY
    assert scan.base_currency == "GBP"
    assert scan.currencies == ("GBP", "USD")
    assert (scan.period_start, scan.period_end) == (date(2023, 1, 1), date(2025, 12, 31))
    assert "foreign_currency" in scan.features
    # The Manager adapter does not claim the zip, and the export adapter does not claim a Manager file.
    assert detect_adapter([artifact(BASIC)]).key == "manager_io"
    assert _qbo_adapter().detect([artifact(BASIC)]).matched is False


def test_a_quickbooks_online_trial_balance_saved_on_its_own_is_not_taken_for_the_zip(tmp_path):
    """Only the Export data zip is a QuickBooks Online upload. A trial balance saved on its own
    carries none of the columns that name a stray QuickBooks Online report, so it is left for
    another importer rather than read as the zip."""
    alone = [(n, d) for n, d in _qbo() if n == "Trial Balance 2024-12-31.xlsx"]
    assert len(alone) == 1
    assert _qbo_adapter().detect(_set(tmp_path, alone)).matched is False


def test_quickbooks_online_zip_with_its_reports_in_a_folder_reads_the_same(tmp_path):
    in_folder = _qbo_adapter().inspect(_qbo_zip(tmp_path, _qbo(), folder="Harbour/"))
    assert in_folder == _qbo_adapter().inspect(_qbo_zip(tmp_path, _qbo()))


def test_a_quickbooks_online_year_without_its_closing_trial_balance_is_refused(tmp_path):
    files = [(n, d) for n, d in _qbo() if n != "Trial Balance 2024-12-31.xlsx"]
    with pytest.raises(ScanError, match="Trial Balance.*31 Dec 2024"):
        _qbo_adapter().inspect(_qbo_zip(tmp_path, files))


def test_quickbooks_online_masters_and_documents_carry_into_cif(tmp_path):
    manifest = _qbo_adapter().build_manifest(_qbo_zip(tmp_path, _qbo()), FULL)
    bundle = manifest.bundle
    assert bundle.company.name == build.COMPANY and bundle.company.base_currency == "GBP"
    accounts = {a.code: a for a in bundle.accounts}
    assert set(accounts) == {code for code, *_ in build.CHART}
    assert accounts["499"].name == "Exchange Gain or Loss"
    assert (accounts["091"].control, accounts["091"].currency) == ("bank", "USD")
    assert (accounts["610"].control, accounts["800"].control, accounts["820"].control) == (
        "receivable", "payable", "tax")
    assert (accounts["499"].control, accounts["960"].control) == ("exchange_difference", "retained_earnings")
    assert (accounts["270"].account_type, accounts["310"].account_type, accounts["721"].account_type) == (
        "revenue", "cogs", "asset")

    taxes = {tc.name: tc.rate_percent for tc in bundle.tax_codes}
    assert taxes["20.0% S"] == Decimal(20) and taxes["0.0% Z"] == 0

    contacts = {c.name: c for c in bundle.contacts}
    assert contacts["Keystone Imports Inc"].currency == "USD"
    assert contacts["Keystone Imports Inc"].roles == ["customer"]
    assert contacts["Mill Timber Supply"].roles == ["supplier"]
    assert {i.sku for i in bundle.items} == {code for code, *_ in build.ITEMS}

    docs = {d.source_external_id: d for d in bundle.documents}
    source = {d.number: d for d in build.simulate().documents if d.status not in ("Deleted", "Draft")}
    assert set(docs) == {f"{'S' if d.sales else 'P'}:{n}" for n, d in source.items()}
    assert [docs[f"S:{n}"].status for n, d in source.items() if d.status == "Voided"] == ["void"] * 6
    usd = next(d for d in docs.values() if d.currency == "USD" and d.status == "paid")
    assert usd.exchange_rate is not None and usd.line_items[0].taxes[0].tax_code_external_id
    notes = [d for d in docs.values() if d.doc_type == "credit_note"]
    assert len(notes) == 3 and all(n.metadata["applications"] == {f"S:{source[n.ref].reference}": str(n.total)} for n in notes)
    assert docs["S:INV-0001"].line_items[0].item_external_id is not None
    assert [ln.tracking for ln in docs["S:INV-0001"].line_items] == [{"Class": "North", "Location": "Beta"}]

    # Payments are matched to what they settled, so few stay plain journals.
    settled = [s for s in bundle.settlements if s.settlement_type == "receipt"]
    assert len(settled) > 100
    assert all(row.coverage_class != CoverageClass.UNSUPPORTED_FINANCIAL_BLOCKER for row in manifest.coverage)


def test_a_quickbooks_online_payment_applied_to_two_invoices_settles_each(tmp_path):
    """One receipt applied to two invoices of a customer settles each by what was applied to it."""
    books = build.simulate()
    pays = [j for j in books.journals if j.source == "Receivable Payment" and j.currency == build.BASE]
    first, second = next((a, b) for a in pays for b in pays if a.contact == b.contact and a.invoice < b.invoice)
    party = sum((p.amount for p in first.postings if p.account == "610"), Decimal(0))
    later = sum((p.amount for p in second.postings if p.account == "610"), Decimal(0))
    first.applied = {first.invoice: -party, second.invoice: -later}
    first.on, first.invoice = max(first.on, second.on), ""
    totals: dict[str, Decimal] = {}
    for p in first.postings + second.postings:
        totals[p.account] = totals.get(p.account, Decimal(0)) + p.amount
    first.postings = [build.Posting(account, amount) for account, amount in totals.items()]
    books.journals.remove(second)
    bundle = _qbo_adapter().build_manifest(_qbo_zip(tmp_path, qbo.files(books).items()), FULL).bundle
    settled = {tuple((a.document_external_id, a.amount) for a in s.allocations) for s in bundle.settlements}
    assert ((f"S:{next(iter(first.applied))}", -party), (f"S:{list(first.applied)[1]}", -later)) in settled


def test_quickbooks_online_expectations_come_from_the_reports(tmp_path):
    expectations = _qbo_adapter().source_expectations(_qbo_zip(tmp_path, _qbo()), FULL).expectations
    by = {(e.measure, e.key): e.expected for e in expectations}
    books = build.simulate()
    end = books.balances(build.END)
    assert by[(M.TRIAL_BALANCE, "090")] == end["090"]
    assert by[(M.BANK_CASH, "091")] == end["091"]
    assert by[(M.TRIAL_BALANCE_AT, "090@2024-06-30")] == books.balances(date(2024, 6, 30))["090"]
    assert by[(M.TRIAL_BALANCE_AT, "200@2024-06-30")] == books.balances(date(2024, 6, 30))["200"]
    assert by[(M.AR_BY_CUSTOMER, "Lakeshore Trading Co")] == sum(
        (p.amount for j in books.journals if j.contact == "Lakeshore Trading Co" for p in j.postings
         if p.account == "610"), Decimal(0))


# ── End to end ────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
@pytest.mark.timeout(180)  # three years of trading through the real runner
@pytest.mark.parametrize("decisions", [{"mode": "full_history"},
                                       {"mode": "cutover", "cutover_date": CUTOVER.isoformat()}])
async def test_quickbooks_online_export_migrates(real_engine, monkeypatch, tmp_path, decisions):
    """A QuickBooks Online export migrates through the real runner with nothing rejected and every
    reconciliation check passing, month-end trial balances included; every fallback is
    listed as mapped with loss."""
    from celerp.services import migrations

    run, rejected = await migrate_set(real_engine, [("export.zip", zipped(list(_qbo())))], decisions, monkeypatch,
                                      tmp_path)
    assert rejected == []
    _passing(run)
    measures = {r["check"] for r in run.reconciliation["rows"]}
    assert {"trial_balance_at", "ar_by_customer", "ap_by_supplier", "bank_cash"} <= measures
    async with maker(real_engine)() as s:
        report = await migrations.run_view(s, run)
    coverage = {(e["source_type"], e["coverage_class"]) for e in report["coverage"]}
    for m in await _maps(real_engine, run):
        if m.meta.get("representation") == "journal_fallback":
            assert ((m.source_type, "mapped_with_loss") in coverage
                    or (f"{m.source_type} (journal fallback)", "mapped_with_loss") in coverage), m.source_type


def test_a_document_number_is_found_only_on_its_own_contacts_document():
    from celerp.importers.adapters.exports.book import Book, Document
    from celerp.importers.adapters.exports.ledger import find_document

    def doc(key: str, contact: str) -> Document:
        return Document(key, "INV-1", "invoice", "Invoice", contact, "", date(2025, 1, 1), None, "USD", "posted",
                        [], Decimal(0), Decimal(0), Decimal(0), Decimal(0))

    book = Book("xero", unstated_balance=None)
    book.documents = {k: doc(k, c) for k, c in (("S:INV-1", "Ann"), ("S:INV-1|Bob", "Bob"), ("P:INV-1|Cy", "Cy"))}
    assert find_document(book, True, "INV-1", "Ann").key == "S:INV-1"
    assert find_document(book, True, "INV-1", "Bob").key == "S:INV-1|Bob"
    assert find_document(book, True, "INV-1", "Dee") is None          # never another contact's
    assert find_document(book, True, "INV-1", "").key == "S:INV-1"    # a journal naming no contact
    assert find_document(book, False, "INV-1", "Cy").key == "P:INV-1|Cy"
    assert find_document(book, False, "INV-1", "Ann") is None


# ── Values an export set holds ────────────────────────────────────────────────

@pytest.mark.parametrize("text, expected", [
    ("1,234.50", Decimal("1234.50")), ("$1,234.50", Decimal("1234.50")), ("-$5.00", Decimal("-5.00")),
    ("Br 1,234.50", Decimal("1234.50")), ("1,234.50 Br", Decimal("1234.50")), ("ETB 10", Decimal("10")),
    ("(Br 2.00)", Decimal("-2.00")), ("ብር 3.25", Decimal("3.25")), ("1e-05", Decimal("0.00001")), ("", Decimal(0)),
])
def test_an_amount_is_read_with_its_currency_sign_and_separators(text, expected):
    from celerp.importers.adapters.exports.files import amount

    assert amount(text) == expected


@pytest.mark.parametrize("text", ["NaN", "Infinity", "-inf", "1e999999", "9" * 40, "=1+1", "12..5", "Br", "1 2"])
def test_an_amount_that_is_not_a_plain_number_in_range_is_refused_by_name(text):
    from celerp.importers.adapters.exports.files import amount, money

    for read in (amount, money):
        with pytest.raises(ScanError, match="is not a number"):
            read(text, "Sales.csv INV-1")


def test_dates_with_a_two_digit_year_read_in_the_order_the_source_writes():
    from celerp.importers.adapters.exports.files import DateReader

    month_first = DateReader(["03/04/25", "01/02/2025"], day_first=False)
    assert month_first("03/04/25") == date(2025, 3, 4)
    assert month_first("12/31/99") == date(1999, 12, 31)
    with pytest.raises(ScanError, match="day or the month"):
        DateReader(["03/04/25"])
    with pytest.raises(ScanError, match="is not a date"):
        month_first("02/30/25", "General.csv")


def test_a_cell_longer_than_the_reader_takes_names_its_file_as_unreadable(tmp_path):
    from celerp.importers.adapters.exports import files

    huge = b"Code,Name\r\n200,\"" + b"x" * (1024 * 1024) + b"\"\r\n"
    _, strangers = files.read_set(_set(tmp_path, [("Chart.csv", huge)]), ())
    assert [s.name for s in strangers] == ["Chart.csv"]
    assert strangers[0].reason.startswith("Chart.csv could not be read")


@pytest.mark.parametrize("line", ["," * 255 + "\n", "ab," * 40 + "ab\n", "2024-01-31,Sales,INV-0001,1000.00\n"],
                         ids=["empty cells", "two-letter cells", "ledger lines"])
def test_what_a_delimited_file_holds_is_bounded_whatever_the_shape_of_its_lines(monkeypatch, line):
    """The row and cell bounds count filled width; a line of empty or short cells holds many
    times its bytes. The read is charged by what it builds and refused past MAX_HELD."""
    import tracemalloc

    from celerp.importers import tabular
    from celerp.importers.adapters.exports import files

    held = 24 * 1024 ** 2
    monkeypatch.setattr(tabular, "MAX_HELD", held)
    with pytest.raises(tabular.TabularError):  # loads the catalog outside the measured window
        tabular.delimited_lines(line * (held // len(line)), ",", files.LIMITS, _holding(line * (held // len(line))))
    small = line * (held // len(line) // 40)
    assert tabular.delimited_lines(small, ",", files.LIMITS, _holding(small))
    text = line * (held // len(line))
    tracemalloc.start()
    try:
        with pytest.raises(tabular.TabularError) as refused:
            tabular.delimited_lines(text, ",", files.LIMITS, _holding(text))
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert str(refused.value) == t("import.err_file_too_large")
    assert peak <= held * 1.1, f"{peak / 2 ** 20:.1f} MiB peak"


def test_what_a_workbook_holds_is_bounded_by_what_its_rows_build(monkeypatch):
    from celerp.importers import tabular
    from celerp.importers.adapters.exports import files

    book = openpyxl.Workbook()
    for _ in range(4000):
        book.active.append(["ab"] * 60)
    out = io.BytesIO()
    book.save(out)
    data = out.getvalue()
    assert len(tabular.workbook_lines(data, files.LIMITS, _holding(data))) == 4000
    monkeypatch.setattr(tabular, "MAX_HELD", 4 * 1024 ** 2)
    with pytest.raises(tabular.TabularError) as refused:
        tabular.workbook_lines(data, files.LIMITS, _holding(data))
    assert str(refused.value) == t("import.err_file_too_large")


def test_a_delimited_file_is_refused_at_its_row_bound_without_holding_every_row():
    import tracemalloc

    from celerp.importers import tabular

    limits = tabular.Limits(rows=1000, cells=10_000, file_bytes=10 ** 9, uncompressed=10 ** 9)
    # The refusal's message comes from the language catalog, which other tests clear; one
    # refusal first loads it, so the measured window holds only the reader's own memory.
    with pytest.raises(tabular.TabularError):
        tabular.delimited_lines("a,b,c\r\n" * 1001, ",", limits, _holding("a,b,c\r\n" * 1001))
    text = "a,b,c\r\n" * 400_000
    tracemalloc.start()
    try:
        with pytest.raises(tabular.TabularError):
            tabular.delimited_lines(text, ",", limits, _holding(text))
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 4 * 1024 ** 2, f"{peak / 2 ** 20:.1f} MiB peak"


@pytest.mark.parametrize("error", [ValueError("bad"), KeyError("x"), IndexError("i"), TypeError("y"),
                                   ArithmeticError("z")])
def test_a_value_an_export_set_reader_cannot_convert_refuses_the_set_as_damaged(tmp_path, error):
    from celerp.importers.adapters.base import SourceRevisionError

    adapter = _qbo_adapter()

    def broken(artifacts):
        raise error

    adapter.read = broken
    files = _qbo_zip(tmp_path, _qbo())
    for step in (lambda: adapter.inspect(files), lambda: adapter.build_manifest(files, FULL),
                 lambda: adapter.source_expectations(files, FULL)):
        with pytest.raises(SourceRevisionError) as refused:
            step()
        assert str(refused.value) == t("migration.err_export_damaged", source="QuickBooks Online")


def _broken_workbook() -> bytes:
    """A workbook whose sheet is not well-formed XML: a file damaged in copying."""
    book = openpyxl.Workbook()
    book.active.append(["Account", "Debit"])
    saved = io.BytesIO()
    book.save(saved)
    source = zipfile.ZipFile(io.BytesIO(saved.getvalue()))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for info in source.infolist():
            data = source.read(info)
            z.writestr(info, b"<worksheet><sheetData><row><<<" if info.filename == "xl/worksheets/sheet1.xml" else data)
    return out.getvalue()


def test_a_damaged_workbook_is_named_as_unreadable(tmp_path):
    from celerp.importers.adapters.exports import files

    _, strangers = files.read_set(_set(tmp_path, [("Trial Balance.xlsx", _broken_workbook())]), ())
    assert [s.reason for s in strangers] == [t("migration.err_export_unreadable", name="Trial Balance.xlsx")]


# ── Headers and amounts, as every export set reads them ──────────────────────


def _qbo_cell(name: str, coordinate: str, value: str) -> list[tuple[str, bytes]]:
    """The QuickBooks Online set with one cell of one workbook set to `value`."""
    files = dict(_qbo())
    book = openpyxl.load_workbook(io.BytesIO(files[name]))
    book.active[coordinate] = value
    saved = io.BytesIO()
    book.save(saved)
    files[name] = saved.getvalue()
    return list(files.items())


def _refused(tmp_path, files) -> str:
    with pytest.raises(ScanError) as refused:
        _qbo_adapter().inspect(_qbo_zip(tmp_path, files))
    return str(refused.value)


def test_a_column_headed_twice_is_refused_rather_than_one_value_replacing_the_other(tmp_path):
    files = _qbo_cell("Account List.xlsx", "E5", "Account")
    assert t("migration.err_export_column_twice", name="Account List.xlsx", column="Account") in _refused(
        tmp_path, files)


def test_a_value_under_no_heading_is_refused_rather_than_dropped(tmp_path):
    files = _qbo_cell("Account List.xlsx", "G6", "stray")
    assert t("migration.err_export_value_unheaded", name="Account List.xlsx", value="stray") in _refused(
        tmp_path, files)


def test_an_amount_is_read_exactly_as_printed_and_a_workbooks_binary_fraction_as_meant():
    from celerp.importers.adapters.exports.files import money

    assert money("1.234") == Decimal("1.234") and str(money("1.234")) == "1.234"
    assert money("1,234.5") == Decimal("1234.5")
    assert money("0.30000000000000004") == Decimal("0.3")
    assert money("1e3") == Decimal(1000) and str(money("1e3")) == "1000"


def test_an_amount_finer_than_its_currency_is_refused_never_rounded(tmp_path):
    """A pound amount of three decimal places cannot be the books' figure: it is refused by name,
    where reading it at cents would have changed it unseen."""
    files = _qbo_cell("Sales by Customer Detail.xlsx", "M6", "1.675")
    assert t("migration.err_source_precision", where="Sales by Customer Detail.xlsx INV-0001", value="10.075",
             currency="GBP", places=2) in _refused(tmp_path, files)


def test_quickbooks_online_amounts_are_kept_exact(tmp_path):
    """Every amount the fixture prints fits its currency, so reading it exactly changes nothing."""
    manifest = _qbo_adapter().build_manifest(_qbo_zip(tmp_path, _qbo()), FULL)
    for doc in manifest.bundle.documents:
        assert doc.total == doc.total.quantize(Decimal("0.01")), doc.source_external_id
    for journal in manifest.bundle.journals:
        for line in journal.lines:
            assert line.debit == line.debit.quantize(Decimal("0.01")), journal.source_external_id


def test_a_number_shared_by_an_invoice_and_a_credit_memo_for_one_customer_is_two_documents(tmp_path):
    """QuickBooks Online lets an invoice and a credit memo share a number for the same customer;
    the transaction type tells them apart, so both are read as their own document."""
    files = list(qbo.renumbered("CN-0006", "INV-0001").items())
    manifest = _qbo_adapter().build_manifest(_qbo_zip(tmp_path, files), FULL)
    docs = {d.source_external_id: d for d in manifest.bundle.documents if d.source_external_id.startswith("S:INV-0001")}
    assert set(docs) == {"S:INV-0001|invoice", "S:INV-0001|credit_note"}


def test_one_number_on_invoices_for_two_customers_is_two_documents(tmp_path):
    """Two customers' invoices can carry the same number in QuickBooks Online; the customer tells
    them apart, so each stays its own document with its own total."""
    files = []
    for name, data in _qbo():
        book = openpyxl.load_workbook(io.BytesIO(data))
        for row in book.active.iter_rows():
            for cell in row:
                if cell.value == "INV-0002":
                    cell.value = "INV-0001"
        saved = io.BytesIO()
        book.save(saved)
        files.append((name, saved.getvalue()))
    manifest = _qbo_adapter().build_manifest(_qbo_zip(tmp_path, files), FULL)
    docs = {d.source_external_id: d.total for d in manifest.bundle.documents
            if d.source_external_id.startswith("S:INV-0001")}
    assert docs == {"S:INV-0001|Ivy Lane Design": Decimal("10.08"), "S:INV-0001|Juniper Retail": Decimal("173.40")}


def test_two_invoices_for_one_customer_sharing_a_number_are_refused(tmp_path):
    """Nothing in a QuickBooks Online export tells two invoices of the same number and customer
    apart, so Celerp refuses rather than merging their lines, payments and journal into one."""
    files = list(qbo.renumbered("INV-0013", "INV-0001").items())
    with pytest.raises(ScanError) as refused:
        _qbo_adapter().build_manifest(_qbo_zip(tmp_path, files), FULL)
    assert str(refused.value) == t("migration.err_source_document_number_repeated", source="QuickBooks Online",
                                   number="INV-0001", contact="Ivy Lane Design")


def test_books_whose_first_trial_balance_states_nothing_open_with_no_journal():
    """The opening journal carries what the first trial balance states, on its date. Books with
    no trial balance, or whose first one has every account at nothing, open without one rather
    than with an empty journal, whatever a later trial balance states."""
    from celerp.importers.adapters.exports.book import Book
    from celerp.importers.adapters.exports.steps import opening_journal

    zero = {"1200": Decimal("0"), "3000": Decimal("0")}
    stated = {"1200": Decimal("150.00"), "3000": Decimal("-150.00"), "4000": Decimal("0")}
    assert opening_journal(Book("Sage 50", base="GBP", unstated_balance="migration.err_ptb_balance_unstated")) is None
    assert opening_journal(Book("Sage 50", base="GBP", unstated_balance="migration.err_ptb_balance_unstated", trial_balances={date(2024, 1, 1): stated, date(2023, 1, 1): zero})) is None
    journal = opening_journal(Book("Sage 50", base="GBP", unstated_balance="migration.err_ptb_balance_unstated", trial_balances={date(2024, 1, 1): zero, date(2023, 1, 1): stated}))
    assert (journal.date, journal.currency) == (date(2023, 1, 1), "GBP")
    assert {(ln.account, ln.amount) for ln in journal.lines} == {("1200", Decimal("150.00")), ("3000", Decimal("-150.00"))}


def test_a_contact_in_an_unknown_currency_is_refused_by_name():
    """No record of any kind reaches a manifest in a currency Celerp does not know, a contact
    included, though no amount posts in it."""
    from celerp.importers.adapters.base import ScanError
    from celerp.importers.adapters.exports.book import Book, Contact
    from celerp.importers.adapters.exports.steps import check_precision
    book = Book("Xero", base="GBP", unstated_balance=None, contacts={"Acme": Contact("Acme", {"customer"}, currency="GBP")})
    check_precision(book, "migration.err_export_currency", "migration.err_source_precision")
    book.contacts["Zed"] = Contact("Zed", {"supplier"}, currency="ZZZ")
    with pytest.raises(ScanError) as refused:
        check_precision(book, "migration.err_export_currency", "migration.err_source_precision")
    assert str(refused.value) == t("migration.err_export_currency", where="Zed", currency="ZZZ")
    assert "export it again" in str(refused.value) and "https://github.com/celerp/celerp/issues" in str(refused.value), "a real code the source exports gets a way out besides a new export"


def test_a_base_currency_celerp_does_not_know_is_named_as_the_base():
    """When the base currency is the unknown code, the refusal names the base currency, not the
    first record that happens to be in it."""
    from celerp.importers.adapters.base import ScanError
    from celerp.importers.adapters.exports.book import Book, Contact
    from celerp.importers.adapters.exports.steps import check_precision
    book = Book("Xero", base="ZZZ", unstated_balance=None, contacts={"Acme": Contact("Acme", {"customer"}, currency="ZZZ")})
    with pytest.raises(ScanError) as refused:
        check_precision(book, "migration.err_export_currency", "migration.err_source_precision")
    assert str(refused.value) == t("migration.err_export_currency", where=t("migration.base_currency"), currency="ZZZ")


# Each source's way out when its balance evidence leaves out an account the ledger carries.
UNSTATED_REFUSALS = {"express": "migration.err_express_balance_unstated", "sage50": "migration.err_ptb_balance_unstated",
                     "qbd": "migration.err_qbd_balance_unstated", "odoo": "migration.err_odoo_balance_unstated",
                     "quickbooks_online": "migration.err_export_balance_unstated", "xero": None}


def _read_book(key, tmp_path, monkeypatch):
    """The book a source's adapter reads from its pinned fixture, as a copy safe to change."""
    import copy

    from celerp.importers.adapters.odoo import adapter as odoo
    artifacts, decisions = CASES[key](tmp_path, monkeypatch)
    if key == "odoo":
        with odoo._opened(artifacts, decisions) as (books, _):
            return copy.deepcopy(books.book)
    return copy.deepcopy(get_adapter(key)._book(artifacts, decisions))


def test_every_book_source_names_its_own_way_out_for_an_unstated_balance():
    """Every adapter reading a book has a row here; the Manager reader builds no such book."""
    assert set(UNSTATED_REFUSALS) == set(CASES) - {"manager_io"}


# Each book source's refusal for a file that does not convert, a currency Celerp does not know and
# an amount finer than its currency keeps. A source whose currency the user chose is told to check
# that choice; the others, whose file states the currency, are sent to GitHub Issues.
SOURCE_REFUSALS = {
    "quickbooks_online": ("migration.err_export_damaged", "migration.err_export_currency",
                          "migration.err_source_precision"),
    "xero": ("migration.err_xero_damaged", "migration.err_source_currency", "migration.err_source_precision"),
    "express": ("migration.err_express_damaged", "migration.err_source_currency", "migration.err_source_precision"),
    "sage50": ("migration.err_ptb_damaged", "migration.err_source_currency", "migration.err_export_precision"),
    "qbd": ("migration.err_qbd_damaged", "migration.err_source_currency", "migration.err_export_precision"),
}


def test_every_book_source_has_its_own_refusals():
    from celerp.importers.adapters.exports.adapter import BookSourceAdapter
    from celerp.importers.adapters.registry import list_adapters
    assert {a.key for a in list_adapters() if isinstance(a, BookSourceAdapter)} == set(SOURCE_REFUSALS)


@pytest.mark.parametrize("key", sorted(SOURCE_REFUSALS))
def test_a_book_source_refuses_with_its_own_way_out(key, monkeypatch):
    """A refusal shared by every book source names the step that fixes that source's own file:
    a damaged Xero copy is fetched again, a damaged backup is made again in its program, an unknown
    currency or an over-precise amount in a file that states its currency goes to GitHub Issues."""
    from celerp.importers.adapters.base import SourceRevisionError
    from celerp.importers.adapters.exports.book import Book
    from celerp.importers.adapters.exports.steps import check_precision
    damaged, currency, precision = SOURCE_REFUSALS[key]
    adapter = get_adapter(key)

    def unreadable(artifacts):
        raise ValueError("not a value the source writes")

    monkeypatch.setattr(adapter, "matches", unreadable)
    with pytest.raises(SourceRevisionError) as refused:
        adapter.detect([])
    assert str(refused.value) == t(damaged, source=adapter.display_name)
    with pytest.raises(ScanError) as refused:
        check_precision(Book(key, base="ZZZ", unstated_balance=None), adapter.currency_refusal,
                        adapter.precision_refusal)
    assert str(refused.value) == t(currency, where=t("migration.base_currency"), currency="ZZZ")
    book = Book(key, base="GBP", unstated_balance=None, aged={"x": (date(2024, 1, 31), {"Acme": Decimal("1.005")})})
    with pytest.raises(ScanError) as refused:
        check_precision(book, adapter.currency_refusal, adapter.precision_refusal)
    assert str(refused.value) == t(precision, where="Acme, 31 Jan 2024", value="1.005", currency="GBP", places=2)


@pytest.mark.parametrize("key", sorted(UNSTATED_REFUSALS))
def test_balance_evidence_that_leaves_out_a_carried_account_is_refused_with_that_sources_way_out(
        key, tmp_path, monkeypatch):
    """build_ledger, the seam every reader of a book passes, never reads an account the ledger
    carries a balance in as zero when the source's balance evidence leaves it out. Each source
    refuses with the action that fixes its own file, never one shared wording; only Xero, whose
    report lists just the accounts with a balance, keeps the account as a difference to review.
    With no trial balance at all, reconcile states no trial balance expectation."""
    from celerp.importers.adapters.exports import steps
    from celerp.importers.adapters.exports.adapter import FULL
    from celerp.importers.adapters.exports.ledger import build_ledger
    from celerp.importers.adapters.exports.reconcile import expectations_from
    book = _read_book(key, tmp_path, monkeypatch)
    assert book.unstated_balance == UNSTATED_REFUSALS[key]
    last = max(book.trial_balances)
    running = {}
    for j in book.journals:
        if j.date <= last:
            for ln in j.lines:
                running[ln.account] = running.get(ln.account, Decimal(0)) + ln.amount
    code = next(c for c, v in sorted(running.items()) if v)
    book.trial_balances[last].pop(code)
    if key == "xero":
        build_ledger(book, FULL)
        assert book.unstated[last] == {code: running[code]}
    else:
        with pytest.raises(ScanError) as refused:
            build_ledger(book, FULL)
        assert str(refused.value) == t(UNSTATED_REFUSALS[key], date=steps.show(last),
                                       accounts=steps.account_label(book, code))
    book.trial_balances.clear()
    expected = expectations_from(book, build_ledger(book, FULL)).expectations
    assert {e.expected for e in expected if e.measure == M.TRIAL_BALANCE} <= {None}


def test_a_posted_credit_note_without_its_journal_is_refused_as_what_it_is(tmp_path, monkeypatch):
    """build_ledger refuses a posted document no journal posts, for every kind of document the
    shared reader carries. The refusal names the document, never calling a credit note an
    invoice or a bill, so the user looks for the right record in the source."""
    from celerp.importers.adapters.exports.ledger import build_ledger
    book = _read_book("xero", tmp_path, monkeypatch)
    build_ledger(book, FULL)
    note = next(d for d in book.documents.values() if d.doc_type == "credit_note" and d.journal)
    book.journals = [j for j in book.journals if j.key != note.journal]
    with pytest.raises(ScanError) as refused:
        build_ledger(book, FULL)
    message = str(refused.value)
    assert message == t("migration.err_document_unposted", number=note.number)
    assert not any(t(f"enum.doc_type.{kind}").lower() in message.lower().split(note.number)[0]
                   for kind in ("invoice", "bill"))
