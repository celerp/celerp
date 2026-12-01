# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Export-set sources: a set of report and list exports read as one company's books.

The fixture is a fictitious company's three years of trading, written the way the
source's export menus write it."""

from __future__ import annotations

import csv
import io
import zipfile
from datetime import date
from decimal import Decimal
from functools import cache

import openpyxl
import pytest

from celerp.importers.adapters.base import MigrationDecisions, ScanError
from celerp.importers.schema import CIFMode, CoverageClass, ReconciliationMeasure as M
from fixtures.manager_io.support import BASIC, artifact
from fixtures.qbo_export import build as qbo
from fixtures.xero_export import build
from fixtures.xero_export.build import MAPPINGS
from migration_support import maker, real_engine  # noqa: F401
from test_migration_e2e import _maps, _passing, migrate_set
from ui.i18n import t

# The Xero set's answers to the books' and bank currencies it leaves open.
FULL = MigrationDecisions(mode=CIFMode.FULL_HISTORY, mappings=MAPPINGS)
CUTOVER = date(2025, 6, 30)


@cache
def _xero() -> tuple[tuple[str, bytes], ...]:
    return tuple(build.files().items())


@cache
def _qbo() -> tuple[tuple[str, bytes], ...]:
    return tuple(qbo.files().items())


def _set(tmp_path, files) -> list:
    folder = tmp_path / "upload"
    folder.mkdir(exist_ok=True)
    out = []
    for name, data in files:
        (folder / name).write_bytes(data)
        out.append(artifact(folder / name))
    return out


def _adapter():
    from celerp.importers.adapters.exports import XeroAdapter

    return XeroAdapter()


def _qbo_adapter():
    from celerp.importers.adapters.exports import QuickBooksOnlineAdapter

    return QuickBooksOnlineAdapter()


def _without(*names: str) -> list[tuple[str, bytes]]:
    return [(n, d) for n, d in _xero() if n not in names]


def _dated(data: bytes, heading: str) -> bytes:
    book = openpyxl.load_workbook(io.BytesIO(data))
    book.active["A3"] = heading
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


# ── Recognition ───────────────────────────────────────────────────────────────

def test_xero_export_set_is_recognised_by_content_alone(tmp_path):
    from celerp.importers.adapters.registry import detect_adapter

    files = _set(tmp_path, [(f"export-{n}{name[name.rfind('.'):]}", data) for n, (name, data) in enumerate(_xero())])
    assert detect_adapter(files).key == "xero"
    scan = _adapter().inspect(files)
    assert scan.company_name == build.COMPANY
    assert scan.base_currency == "GBP"
    assert scan.currencies == ("GBP", "USD")
    assert (scan.period_start, scan.period_end) == (date(2023, 1, 1), date(2025, 12, 31))
    assert "foreign_currency" in scan.features

    # The Manager adapter does not claim a set, and the export adapter does not claim a Manager file.
    assert _adapter().detect([artifact(BASIC)]).matched is False
    assert detect_adapter([artifact(BASIC)]).key == "manager_io"


def test_xero_export_set_in_one_zip_reads_the_same(tmp_path):
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as z:
        for name, data in _xero():
            z.writestr(f"Harbour/{name}", data)
    zipped = _adapter().inspect(_set(tmp_path, [("xero-export.zip", archive.getvalue())]))
    loose = _adapter().inspect(_set(tmp_path, _xero()))
    assert zipped == loose


def test_a_set_missing_a_file_or_holding_a_stranger_names_each_file(tmp_path):
    files = _set(tmp_path, [*_without("General Ledger.txt"), ("notes.txt", b"call the bank\n")])
    assert _adapter().detect(files).matched is True
    with pytest.raises(ScanError) as caught:
        _adapter().inspect(files)
    message = str(caught.value)
    assert "General Ledger" in message                     # missing
    assert "notes.txt" in message                          # not recognised
    assert "ChartOfAccounts.csv (Chart of accounts)" in message   # what was recognised


def test_an_unreadable_file_is_named_and_not_also_called_missing(tmp_path):
    files = _set(tmp_path, [*_without("Contacts.csv"), ("Contacts.csv", b"\x81\x8d\x8f\x90\x9d" * 20)])
    with pytest.raises(ScanError) as caught:
        _adapter().inspect(files)
    message = str(caught.value)
    assert "Contacts.csv could not be read. Export it again and upload the new file." in message
    assert "? could not be read" not in message
    assert "Contacts is missing" not in message


def _many_files(count: int) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_STORED) as z:
        for k in range(count):
            z.writestr(f"{k:08d}.csv", b"")
    return out.getvalue()


@pytest.mark.asyncio
@pytest.mark.parametrize("source", [None, "xero", "quickbooks_online"])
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
    whole = _set(tmp_path, [("Contacts.csv", dict(_xero())["Contacts.csv"])])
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
            tabular.workbook_lines(data, files.LIMITS)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert str(refused.value) == t("import.err_xlsx_entries")
    assert peak < 16 * 1024 ** 2, f"{peak / 2 ** 20:.0f} MiB peak"


def test_overlapping_batches_are_refused(tmp_path):
    first = dict(_xero())["Invoices 1.csv"]
    with pytest.raises(ScanError, match="Invoices 1.csv.*Invoices 9.csv"):
        _adapter().inspect(_set(tmp_path, [*_xero(), ("Invoices 9.csv", first)]))


def _blank_repeated_currency(name: str, data: bytes) -> bytes:
    """The journal report with the currency cell left blank on every line after a journal's first."""
    if name == "General Ledger.txt":
        rows = list(csv.reader(io.StringIO(data.decode("utf-8")), delimiter="\t"))
        col, seen = rows[0].index("Currency"), set()
        for row in rows[1:]:
            if row[0] in seen:
                row[col] = ""
            seen.add(row[0])
        out = io.StringIO()
        csv.writer(out, delimiter="\t", lineterminator="\r\n").writerows(rows)
        return out.getvalue().encode("utf-8")
    book = openpyxl.load_workbook(io.BytesIO(data))
    sheet = book.active
    header = next(r for r in sheet.iter_rows() if r[0].value == "Date")
    col = [c.value for c in header].index("Currency")
    for row in sheet.iter_rows(min_row=header[0].row + 1):
        if not row[0].value and row[5].value:  # a later line of the journal above it
            row[col].value = None
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


@pytest.mark.parametrize("source", ["xero", "quickbooks_online"])
def test_a_journal_line_that_leaves_its_currency_blank_is_read_in_its_journals(tmp_path, source):
    """An export may state the currency once per journal: each line that leaves it blank is read in
    the currency of its journal, exactly as when every line states it, so a foreign journal's lines
    are never taken as the books' own currency."""
    adapter, files, journal = ((_adapter(), _xero(), "General Ledger.txt") if source == "xero"
                               else (_qbo_adapter(), _qbo(), "Journal.xlsx"))
    blanked = [(n, _blank_repeated_currency(n, d) if n == journal else d) for n, d in files]

    def line_currencies(base, upload):
        (tmp_path / base).mkdir()
        book = adapter.read(_set(tmp_path / base, upload), None)
        return [(j.key, ln.currency) for j in book.journals for ln in j.lines]

    stated = line_currencies("stated", files)
    assert len({c for _, c in stated}) > 1, "the set holds a foreign journal"
    assert line_currencies("blank", blanked) == stated


def test_a_year_without_its_trial_balance_is_refused(tmp_path):
    with pytest.raises(ScanError, match="Trial Balance.*2024"):
        _adapter().inspect(_set(tmp_path, _without("Trial Balance 2024.xlsx")))


def test_an_aged_report_older_than_the_ledger_is_refused(tmp_path):
    files = dict(_xero())
    files["Aged Receivables Detail.xlsx"] = _dated(files["Aged Receivables Detail.xlsx"], "As at 30 Nov 2025")
    with pytest.raises(ScanError, match="Aged Receivables Detail.*31 Dec 2025"):
        _adapter().inspect(_set(tmp_path, files.items()))


def test_a_ledger_account_missing_from_the_chart_is_refused(tmp_path):
    files = dict(_xero())
    chart = files["ChartOfAccounts.csv"].decode("utf-8-sig").splitlines()
    files["ChartOfAccounts.csv"] = "\r\n".join(ln for ln in chart if not ln.startswith("404,")).encode()
    with pytest.raises(ScanError, match="404 Bank Fees.*archived"):
        _adapter().inspect(_set(tmp_path, files.items()))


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
        _adapter().read_attachment(_set(tmp_path, _xero()), FULL, "attachment:1")


def test_xero_masters_and_documents_carry_into_cif(tmp_path):
    manifest = _adapter().build_manifest(_set(tmp_path, _xero()), FULL)
    bundle = manifest.bundle
    assert bundle.company.name == build.COMPANY and bundle.company.base_currency == "GBP"
    assert [c.code for c in bundle.currencies] == ["GBP", "USD"]

    accounts = {a.code: a for a in bundle.accounts}
    assert set(accounts) == {code for code, *_ in build.CHART}
    assert (accounts["091"].control, accounts["091"].currency) == ("bank", "USD")
    assert (accounts["610"].control, accounts["800"].control, accounts["820"].control) == (
        "receivable", "payable", "tax")
    assert accounts["499"].control == "exchange_difference"
    assert accounts["960"].control == "retained_earnings"
    assert (accounts["310"].account_type, accounts["416"].account_type, accounts["720"].account_type) == (
        "cogs", "expense", "asset")

    taxes = {tc.name: tc.rate_percent for tc in bundle.tax_codes}
    assert taxes["20% (VAT on Income)"] == Decimal(20) and taxes["Zero Rated Income"] == 0

    contacts = {c.name: c for c in bundle.contacts}
    assert set(contacts) >= {name for name, *_ in build.CUSTOMERS} | {name for name, _ in build.SUPPLIERS}
    assert contacts["Keystone Imports Inc"].currency == "USD"
    assert contacts["Keystone Imports Inc"].roles == ["customer"]
    assert contacts["Mill Timber Supply"].roles == ["supplier"]
    assert {i.sku for i in bundle.items} == {code for code, *_ in build.ITEMS}

    docs = {d.source_external_id: d for d in bundle.documents}
    source = {d.number: d for d in build.simulate().documents}
    assert len(docs) == len([d for d in source.values() if d.status != "Deleted"])
    statuses = {d.ref: d.status for d in docs.values()}
    assert [statuses[n] for n, d in source.items() if d.status == "Voided"] == ["void"] * 6
    assert [statuses[n] for n, d in source.items() if d.status == "Draft"] == ["draft"]
    usd = next(d for d in docs.values() if d.currency == "USD" and d.status == "paid")
    assert usd.exchange_rate is not None and usd.line_items[0].taxes[0].tax_code_external_id
    notes = [d for d in docs.values() if d.doc_type == "credit_note"]
    assert len(notes) == 3 and all(n.metadata["applications"] == {f"S:{source[n.ref].reference}": str(n.total)} for n in notes)
    assert docs["S:INV-0001"].line_items[0].item_external_id is not None
    assert [ln.tracking for ln in docs["S:INV-0001"].line_items] == [{"Region": "North", "Project": "Beta"}]

    coverage = {row.source_type: (row.count, row.coverage_class) for row in manifest.coverage}
    assert coverage["Deleted invoice or bill"] == (3, CoverageClass.IGNORED_NON_BUSINESS)
    assert coverage["Tracking category"][1] == CoverageClass.UNSUPPORTED_NONFINANCIAL
    # The report's note is read from the catalogs, so it is shown in the user's language.
    notes = {row.source_type: row.note for row in manifest.coverage}
    assert notes["Tracking category"] == t("migration.coverage_tracking_note") != "migration.coverage_tracking_note"
    assert all(row.coverage_class != CoverageClass.UNSUPPORTED_FINANCIAL_BLOCKER for row in manifest.coverage)


def test_xero_expectations_come_from_the_reports_not_the_conversion(tmp_path):
    expectations = _adapter().source_expectations(_set(tmp_path, _xero()), FULL).expectations
    by = {(e.measure, e.key): e.expected for e in expectations}
    books = build.simulate()
    end = books.balances(build.END)
    accounts = {a: a for a, *_ in build.CHART}
    # The trial balance at the last month end, and at every month end before it.
    assert by[(M.TRIAL_BALANCE, accounts["090"])] == end["090"]
    assert by[(M.BANK_CASH, accounts["091"])] == end["091"]
    june = books.balances(date(2024, 6, 30))
    assert by[(M.TRIAL_BALANCE_AT, "090@2024-06-30")] == june["090"]
    assert len({k for m, k in by if m == M.TRIAL_BALANCE_AT and k.endswith("@2023-01-31")}) > 5
    # Customer balances from the aged receivables report.
    assert by[(M.AR_BY_CUSTOMER, "Lakeshore Trading Co")] == sum(
        (p.amount for j in books.journals if j.contact == "Lakeshore Trading Co" for p in j.postings
         if p.account == "610"), Decimal(0))


# ── QuickBooks Online ─────────────────────────────────────────────────────────

def test_quickbooks_online_export_set_is_recognised_by_content_alone(tmp_path):
    from celerp.importers.adapters.registry import detect_adapter

    files = _set(tmp_path, [(f"report-{n}.xlsx", data) for n, (_, data) in enumerate(_qbo())])
    assert detect_adapter(files).key == "quickbooks_online"
    scan = _qbo_adapter().inspect(files)
    assert scan.company_name == build.COMPANY
    assert scan.base_currency == "GBP"
    assert scan.currencies == ("GBP", "USD")
    assert (scan.period_start, scan.period_end) == (date(2023, 1, 1), date(2025, 12, 31))
    assert "foreign_currency" in scan.features
    # Neither export-set adapter claims the other's set.
    assert _adapter().detect(files).matched is False
    assert _qbo_adapter().detect(_set(tmp_path, _xero())).matched is False


def test_quickbooks_online_export_set_in_one_zip_reads_the_same(tmp_path):
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as z:
        for name, data in _qbo():
            z.writestr(f"Harbour/{name}", data)
    zipped = _qbo_adapter().inspect(_set(tmp_path, [("quickbooks-export.zip", archive.getvalue())]))
    assert zipped == _qbo_adapter().inspect(_set(tmp_path, _qbo()))


def test_a_quickbooks_online_set_missing_its_journal_names_it(tmp_path):
    with pytest.raises(ScanError, match="Journal") as caught:
        _qbo_adapter().inspect(_set(tmp_path, [(n, d) for n, d in _qbo() if n != "Journal.xlsx"]))
    assert "Account List.xlsx (Account List)" in str(caught.value)


def test_a_quickbooks_online_year_without_its_closing_trial_balance_is_refused(tmp_path):
    files = [(n, d) for n, d in _qbo() if n != "Trial Balance 2024-12-31.xlsx"]
    with pytest.raises(ScanError, match="Trial Balance.*31 Dec 2024"):
        _qbo_adapter().inspect(_set(tmp_path, files))


def test_quickbooks_online_masters_and_documents_carry_into_cif(tmp_path):
    manifest = _qbo_adapter().build_manifest(_set(tmp_path, _qbo()), FULL)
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
    bundle = _qbo_adapter().build_manifest(_set(tmp_path, qbo.files(books).items()), FULL).bundle
    settled = {tuple((a.document_external_id, a.amount) for a in s.allocations) for s in bundle.settlements}
    assert ((f"S:{next(iter(first.applied))}", -party), (f"S:{list(first.applied)[1]}", -later)) in settled


def test_quickbooks_online_expectations_come_from_the_reports(tmp_path):
    expectations = _qbo_adapter().source_expectations(_set(tmp_path, _qbo()), FULL).expectations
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
@pytest.mark.parametrize("source", ["quickbooks_online", "xero"])
async def test_quickbooks_and_xero_adapters(real_engine, monkeypatch, tmp_path, decisions, source):
    """An export set migrates through the real runner with nothing rejected and every
    reconciliation check passing, month-end trial balances included; every fallback is
    listed as mapped with loss."""
    from celerp.services import migrations

    files = list(_qbo() if source == "quickbooks_online" else _xero())
    run, rejected = await migrate_set(real_engine, files, {**decisions, "mappings": MAPPINGS if source == "xero"
                                                                   else qbo.MAPPINGS}, monkeypatch, tmp_path)
    assert rejected == []
    _passing(run)
    measures = {r["check"] for r in run.reconciliation["rows"]}
    assert {"trial_balance_at", "ar_by_customer", "ap_by_supplier", "bank_cash", "bank_native"} <= measures
    # Each bank is checked in its own currency too, measured from the persisted bank account.
    native = {r["key"]: r["currency"] for r in run.reconciliation["rows"] if r["check"] == "bank_native"}
    assert "USD" in native.values()
    async with maker(real_engine)() as s:
        report = await migrations.run_view(s, run)
    coverage = {(e["source_type"], e["coverage_class"]) for e in report["coverage"]}
    for m in await _maps(real_engine, run):
        if m.meta.get("representation") == "journal_fallback":
            assert ((m.source_type, "mapped_with_loss") in coverage
                    or (f"{m.source_type} (journal fallback)", "mapped_with_loss") in coverage), m.source_type


@pytest.mark.asyncio
@pytest.mark.timeout(180)
async def test_a_bank_its_export_leaves_open_is_asked_and_kept_in_the_currency_chosen(real_engine, monkeypatch,
                                                                                      tmp_path):
    """Xero's chart states no bank currency. One receipt on the USD bank (091) has its USD amount left
    out: that line is no evidence of the books' currency, so the scan asks 091's currency (the USD its
    other lines show suggested) and an import is refused until it is answered. Answered, the real runner
    keeps the bank in USD; the receipt still states no USD amount, so it is carried as the journal it is
    and the journal boundary refuses it by naming the bank: the run stops before verification, never
    holding that line on the USD bank at zero."""
    from sqlalchemy import select

    from celerp_accounting.models import BankAccount
    from celerp.importers.adapters.exports import steps
    from celerp.importers.adapters.exports.steps import bank_question_key

    files = _xero_edited("General Ledger.txt", "USD Account\tINV-0003\t482.34\t\tUSD\t607.75\t",
                         "USD Account\tINV-0003\t482.34\t\tUSD\t\t")
    adapter, artifacts, key = _adapter(), _set(tmp_path, files), bank_question_key("091")
    asked = {q.key: q for q in adapter.inspect(artifacts).questions}
    assert asked[key].suggested == "USD"
    with pytest.raises(ScanError):
        adapter.build_manifest(artifacts, MigrationDecisions(
            mode=CIFMode.FULL_HISTORY, mappings={k: v for k, v in MAPPINGS.items() if k != key}))
    run, _ = await migrate_set(real_engine, files, {"mode": "full_history", "mappings": {**MAPPINGS, key: "USD"}},
                               monkeypatch, tmp_path)
    async with maker(real_engine)() as s:
        banks = {b.chart_account_code: b.currency for b in (await s.execute(
            select(BankAccount).where(BankAccount.company_id == run.company_id))).scalars()}
    assert banks["091"] == "USD", (banks, run.status)
    assert not run.reconciliation and "091" in str(run.error_summary) and "USD" in str(run.error_summary), \
        run.error_summary


@pytest.mark.asyncio
@pytest.mark.timeout(180)
async def test_a_bank_migrated_in_another_currency_fails_its_own_currency_check(real_engine, monkeypatch, tmp_path):
    """A migrated USD bank (091) whose persisted account is then held in the books' currency still carries
    the source's base balance, so only the check of its balance in its own currency can see it: that
    check fails, unmeasured, and cannot be accepted on review."""
    from sqlalchemy import update

    from celerp_accounting.models import BankAccount
    from celerp.services import migrations

    run, _ = await migrate_set(real_engine, list(_xero()), {"mode": "full_history", "mappings": MAPPINGS},
                               monkeypatch, tmp_path)
    _passing(run)
    async with maker(real_engine)() as s:
        await s.execute(update(BankAccount).where(BankAccount.company_id == run.company_id,
                                                  BankAccount.chart_account_code == "091").values(currency=build.BASE))
        report = await migrations._verification(s, run)
    rows = {(r["check"], r["key"]): r for r in report["rows"]}
    assert rows[("bank_cash", "091")]["result"] == "pass"
    assert (rows[("bank_native", "091")]["currency"], rows[("bank_native", "091")]["celerp"],
            rows[("bank_native", "091")]["result"]) == ("USD", None, "fail")
    assert not migrations.reviewable_differences(report)

@pytest.mark.parametrize("source", ["quickbooks_online", "xero"])
def test_a_cutover_opening_carries_each_balance_in_its_own_currency_too(tmp_path, source):
    """The cutover opening plus the records carried after it hold, per account and contact, what
    full history holds in the books' currency; a foreign bank's opening states its balance in the
    bank's currency."""
    from celerp.importers.adapters.exports.ledger import build_ledger

    adapter, files = (_qbo_adapter(), _qbo()) if source == "quickbooks_online" else (_adapter(), _xero())
    cutover = MigrationDecisions(mode=CIFMode.CUTOVER, cutover_date=CUTOVER, mappings=MAPPINGS)
    book = adapter._book(_set(tmp_path, files), cutover)
    held = {code: a.currency for code, a in book.accounts.items() if book.is_foreign(a.currency)}
    assert held

    def position(postings) -> dict:
        out: dict = {}
        for p in postings:
            assert p.account not in held or p.currency == held[p.account], p
            amount, native = out.get((p.account, p.contact), (Decimal(0), Decimal(0)))
            out[(p.account, p.contact)] = (amount + p.amount, native + p.native if p.account in held else native)
        return {key: sums for key, sums in out.items() if any(sums)}

    ledger = build_ledger(book, cutover)
    assert any(p.date > CUTOVER for p in ledger.imported_postings())
    assert any(p.account in held for p in ledger.opening)
    assert position(ledger.opening + ledger.imported_postings()) == position(
        build_ledger(book, MigrationDecisions(mode=CIFMode.FULL_HISTORY)).postings)


def _eur_receipt_book(bank_eur: Decimal | None):
    """USD books, a EUR invoice of 100 at 1.10 and a receipt of it on a EUR bank less a 1.00 fee;
    `bank_eur` is the EUR amount the source states on the bank line. Then a EUR journal whose fee
    line states no EUR amount."""
    from celerp.importers.adapters.exports.book import Account, Book, Document, DocLine, GLJournal, GLLine

    book = Book("xero", base="USD")
    for a in (Account("610", "Receivable", "asset", "receivable"), Account("090", "EUR bank", "bank", "bank", "EUR"),
              Account("200", "Sales", "revenue"), Account("404", "Bank fees", "expense"),
              Account("498", "Exchange", "expense", "exchange_difference")):
        book.accounts[a.code] = a
    book.documents["S:INV-1"] = Document(
        "S:INV-1", "INV-1", "invoice", "Invoice", "Ann", "", date(2025, 1, 5), None, "EUR", "posted",
        [DocLine(None, "Goods", Decimal(1), Decimal(100), None, Decimal(100), [], "200")],
        Decimal(100), Decimal(0), Decimal(100), Decimal(0))
    book.journals = [
        GLJournal("J:1", "1", date(2025, 1, 5), "Invoice", "receivable invoice", "", "INV-1", "Ann", "EUR",
                  [GLLine("610", Decimal("110.00"), Decimal(100), "", currency="EUR"), GLLine("200", Decimal("-110.00"), Decimal(-100), "", currency="EUR")]),
        GLJournal("J:2", "2", date(2025, 1, 9), "Receipt", "receivable payment", "", "INV-1", "Ann", "EUR",
                  [GLLine("090", Decimal("108.90"), bank_eur, "", currency="EUR"), GLLine("404", Decimal("1.10"), Decimal(1), "", currency="EUR"),
                   GLLine("610", Decimal("-110.00"), Decimal(-100), "", currency="EUR")],
                  settles={"S:INV-1": Decimal(100)}, settled_base=Decimal("110.00")),
        GLJournal("J:3", "3", date(2025, 1, 10), "Manual Journal", "manual journal", "", "", "", "EUR",
                  [GLLine("404", Decimal("2.20"), None, "", currency="EUR"), GLLine("200", Decimal("-2.20"), Decimal(-2), "", currency="EUR")]),
    ]
    return book


def test_a_foreign_line_carries_the_amount_the_source_states_in_its_currency_and_never_a_made_up_one():
    """A receipt's remainder on a EUR bank (a fee the source took from it) carries its EUR amount, so the
    journal boundary posts it. A EUR journal's line that states no EUR amount is carried in the books'
    currency alone, never at a rate of 1."""
    from celerp.importers.adapters.exports.bundle import Source, _journals
    from celerp.importers.adapters.exports.ledger import build_ledger

    ledger = build_ledger(_eur_receipt_book(Decimal(99)), MigrationDecisions(mode=CIFMode.FULL_HISTORY))
    entries = _journals(ledger, Source("xero"))
    [bank] = [ln for e in entries if e.fallback for ln in e.lines if ln.account_external_id == "090"]
    assert (bank.debit, bank.credit, bank.fx_currency, bank.fx_debit, bank.fx_credit, bank.fx_rate) == (
        Decimal(0), Decimal("1.10"), "EUR", None, Decimal(1), Decimal("1.1"))
    [manual] = [e for e in entries if not e.fallback and e.lines[0].account_external_id == "404"]
    assert [(ln.account_external_id, ln.fx_currency, ln.fx_rate) for ln in manual.lines] == [
        ("404", None, None), ("200", "EUR", Decimal("1.1"))]


@pytest.mark.parametrize("bank_base, fee, journal_currency", [
    (Decimal("108.90"), True, "EUR"),    # a fee left on the bank: the remainder would show
    (Decimal("110.00"), False, "EUR"),   # the rebuilt base posting matches the source: nothing would show
    (Decimal("110.00"), False, "USD"),   # a journal kept in USD: its foreign column is not in EUR
])
def test_a_settlement_never_derives_a_foreign_bank_amount_the_source_does_not_state(bank_base, fee, journal_currency):
    """A receipt on a EUR bank whose bank line states no EUR amount is never carried as a settlement
    moving the bank by EUR derived from the invoice allocation and the base amount, even when the base
    posting it rebuilds matches the source. Nor is a line's foreign column read as EUR unless the
    line states EUR. The receipt is carried as the journal it is: its bank line states no EUR,
    so the journal boundary refuses it by name and no unknown EUR becomes money."""
    from celerp.importers.adapters.exports.bundle import Source, _journals
    from celerp.importers.adapters.exports.ledger import build_ledger

    book = _eur_receipt_book(None if journal_currency == "EUR" else Decimal(100))
    receipt = book.journals[1]
    receipt.currency = journal_currency
    for ln in receipt.lines:  # a journal kept in USD states its lines' foreign column in USD
        ln.currency = journal_currency
    receipt.lines[0].amount = bank_base
    if not fee:
        del receipt.lines[1]
    ledger = build_ledger(book, MigrationDecisions(mode=CIFMode.FULL_HISTORY))
    assert "J:2" not in ledger.settlements and "J:2" in ledger.journals
    [entry] = [e for e in _journals(ledger, Source("xero")) if any(
        ln.account_external_id == "610" and ln.credit for ln in e.lines)]
    assert not entry.fallback
    [bank] = [ln for ln in entry.lines if ln.account_external_id == "090"]
    assert (bank.debit, bank.fx_currency, bank.fx_debit) == (bank_base, None, None)


def _eur_bank_book(stated: bool):
    """USD books with a EUR bank 090 and a USD bank 091. Before the cutover: journal A states USD 110 /
    EUR 100 on the EUR bank; journal B USD 220 and journal C (kept in USD) USD 50 on it; a transfer of
    USD 110 from it to the USD bank. With `stated`, B states EUR 200 and the transfer EUR 100, and C is
    left out; without, the source states no EUR amount for B, C or the transfer. After the cutover,
    journal D states USD 11 / EUR 10."""
    from celerp.importers.adapters.exports.book import Account, Book, GLJournal, GLLine

    book = Book("xero", base="USD")
    for a in (Account("090", "EUR bank", "bank", "bank", "EUR"), Account("091", "USD bank", "bank", "bank"),
              Account("300", "Capital", "equity"), Account("404", "Bank fees", "expense")):
        book.accounts[a.code] = a

    def journal(n: str, on: date, currency: str, lines: list, kind: str = "manual journal") -> GLJournal:
        return GLJournal(f"J:{n}", n, on, "Manual Journal", kind, "", n, "", currency,
                         [GLLine(a, D(base), None if fx is None else D(fx), "", currency=currency) for a, base, fx in lines])

    D = Decimal
    book.journals = [
        journal("A", date(2025, 1, 5), "EUR", [("090", "110", "100"), ("300", "-110", "-100")]),
        journal("B", date(2025, 1, 6), "EUR", [("090", "220", "200" if stated else None),
                                               ("300", "-220", "-200")]),
        *([] if stated else [journal("C", date(2025, 1, 7), "USD", [("090", "50", None), ("404", "-50", None)])]),
        journal("T", date(2025, 1, 8), "EUR", [("090", "-110", "-100" if stated else None), ("091", "110", None)],
                "bank transfer"),
        journal("D", date(2025, 2, 1), "EUR", [("090", "11", "10"), ("300", "-11", "-10")]),
    ]
    return book


@pytest.mark.parametrize("stated", [True, False])
@pytest.mark.parametrize("mode", [CIFMode.FULL_HISTORY, CIFMode.CUTOVER])
def test_a_foreign_bank_carries_only_the_amounts_its_source_states_in_its_currency(mode, stated):
    """Every migrated line on a EUR bank carries the EUR amount the source states for it and no
    other: never a base amount labelled EUR, never a sum over lines whose EUR is unknown. A cutover
    opening states the bank's EUR balance only when every line before the cutover states one; else the
    scan refuses by naming the bank, never migrating a balance it does not know. The books' currency
    reconciles: the opening and the records after it hold what full history holds."""
    from celerp.importers.adapters.exports.bundle import Source, _journals, _transfers
    from celerp.importers.adapters.exports.ledger import build_ledger
    from celerp.services.money import money_total

    book = _eur_bank_book(stated)
    decisions = MigrationDecisions(mode=mode, cutover_date=date(2025, 1, 31) if mode == CIFMode.CUTOVER else None)
    if mode == CIFMode.CUTOVER and not stated:
        with pytest.raises(ScanError) as refused:
            build_ledger(book, decisions)
        assert "090 EUR bank" in str(refused.value) and "EUR balance" in str(refused.value)
        return
    ledger = build_ledger(book, decisions)
    entries = _journals(ledger, Source("xero"))
    eur = [(e.source_external_id, ln.debit - ln.credit, ln.fx_currency, (ln.fx_debit or 0) - (ln.fx_credit or 0))
           for e in entries for ln in e.lines if ln.account_external_id == "090"]
    transfers = {t.source_external_id: (t.amount, t.to_amount) for t in _transfers(ledger, Source("xero"))}
    after = ("J:D", Decimal(11), "EUR", Decimal(10))
    if mode == CIFMode.CUTOVER:
        opening = ledger.opening_key
        assert transfers == {}
        assert eur == [(opening, Decimal(220), "EUR", Decimal(200)), after]
        full = build_ledger(book, MigrationDecisions(mode=CIFMode.FULL_HISTORY))
        def balances(postings):
            totals = {a: money_total(p.amount for p in postings if p.account == a) for a in {p.account for p in postings}}
            return {a: v for a, v in totals.items() if v}
        assert balances(ledger.opening + ledger.imported_postings()) == balances(full.postings)
    elif stated:
        assert transfers == {"J:T": (Decimal(100), Decimal(110))}
        assert eur == [("J:A", Decimal(110), "EUR", Decimal(100)), ("J:B", Decimal(220), "EUR", Decimal(200)), after]
    else:
        # The transfer states no EUR amount: it is carried as the journal it is, never moved at USD 110 as EUR.
        assert transfers == {}
        assert eur == [("J:A", Decimal(110), "EUR", Decimal(100)), ("J:B", Decimal(220), None, 0),
                       ("J:C", Decimal(50), None, 0), ("J:T", Decimal(-110), None, 0), after]


def test_an_opening_keeps_a_foreign_bank_balance_whose_books_amount_nets_to_zero():
    """USD books, a EUR bank: a deposit of EUR 100 / USD 110 and a withdrawal of EUR 110 / USD 110 before
    the cutover leave EUR -10 at USD 0. The opening keeps that EUR balance, never drops the bank because its
    books' amount is zero. Celerp keeps a foreign amount only beside its books' amount, so the scan refuses
    by name rather than migrate the bank at EUR 0; full history carries both journals as they are."""
    from celerp.importers.adapters.exports.book import Account, Book, GLJournal, GLLine
    from celerp.importers.adapters.exports.bundle import Source, _journals
    from celerp.importers.adapters.exports.ledger import build_ledger

    book = Book("xero", base="USD")
    for a in (Account("090", "EUR bank", "bank", "bank", "EUR"), Account("300", "Capital", "equity")):
        book.accounts[a.code] = a
    D = Decimal
    book.journals = [GLJournal(f"J:{n}", n, on, "Manual Journal", "manual journal", "", n, "", "EUR",
                               [GLLine("090", D(b), D(f), "", currency="EUR"), GLLine("300", -D(b), -D(f), "", currency="EUR")])
                     for n, on, b, f in (("A", date(2025, 1, 5), "110", "100"), ("W", date(2025, 1, 6), "-110", "-110"))]
    from celerp.importers.adapters.exports.ledger import _net

    full = build_ledger(book, MigrationDecisions(mode=CIFMode.FULL_HISTORY))
    [bank] = [p for p in _net("open", "opening", date(2025, 1, 31), full.postings, []) if p.account == "090"]
    assert (bank.amount, bank.native, bank.currency) == (D(0), D(-10), "EUR")
    assert len(_journals(full, Source("xero"))) == 2
    with pytest.raises(ScanError) as refused:
        build_ledger(book, MigrationDecisions(mode=CIFMode.CUTOVER, cutover_date=date(2025, 1, 31)))
    assert "090 EUR bank" in str(refused.value) and "10.00" in str(refused.value)


def test_identical_carried_postings_cancel_before_the_net_judges_its_currency():
    """A carried posting that states no currency cancels against itself before the net is judged, so it
    never takes the EUR amount away from a balance every other posting states."""
    from celerp.importers.adapters.exports.ledger import Posting, _net

    on = date(2025, 1, 5)
    stated = Posting("J:A", "journal", on, "090", Decimal(110), native=Decimal(100), currency="EUR")
    unstated = Posting("J:B", "journal", on, "090", Decimal(50))
    [net] = _net("open", "opening", on, [stated, unstated], [unstated])
    assert (net.amount, net.native, net.currency) == (Decimal(110), Decimal(100), "EUR")


def test_a_document_number_is_found_only_on_its_own_contacts_document():
    from celerp.importers.adapters.exports.book import Book, Document
    from celerp.importers.adapters.exports.ledger import find_document

    def doc(key: str, contact: str) -> Document:
        return Document(key, "INV-1", "invoice", "Invoice", contact, "", date(2025, 1, 1), None, "USD", "posted",
                        [], Decimal(0), Decimal(0), Decimal(0), Decimal(0))

    book = Book("xero")
    book.documents = {k: doc(k, c) for k, c in (("S:INV-1", "Ann"), ("S:INV-1|Bob", "Bob"), ("P:INV-1|Cy", "Cy"))}
    assert find_document(book, True, "INV-1", "Ann").key == "S:INV-1"
    assert find_document(book, True, "INV-1", "Bob").key == "S:INV-1|Bob"
    assert find_document(book, True, "INV-1", "Dee") is None          # never another contact's
    assert find_document(book, True, "INV-1", "").key == "S:INV-1"    # a journal naming no contact
    assert find_document(book, False, "INV-1", "Cy").key == "P:INV-1|Cy"
    assert find_document(book, False, "INV-1", "Ann") is None
    # Two of Bob's documents share the number: a reference to it names neither, and is refused.
    book.repeated.add(("S", "INV-1", "Bob"))
    with pytest.raises(ScanError) as refused:
        find_document(book, True, "INV-1", "Bob")
    assert str(refused.value) == t("migration.err_export_reference_ambiguous", number="INV-1", contact="Bob")
    assert find_document(book, True, "INV-1", "Ann").key == "S:INV-1"


# ── Values an export set holds ────────────────────────────────────────────────

@pytest.mark.parametrize("text, expected", [
    ("1,234.50", Decimal("1234.50")), ("$1,234.50", Decimal("1234.50")), ("-$5.00", Decimal("-5.00")),
    ("Br 1,234.50", Decimal("1234.50")), ("1,234.50 Br", Decimal("1234.50")), ("ETB 10", Decimal("10")),
    ("(Br 2.00)", Decimal("-2.00")), ("ብር 3.25", Decimal("3.25")), ("1 234.50", Decimal("1234.50")), ("", Decimal(0)),
])
def test_an_amount_is_read_with_its_currency_sign_and_separators(text, expected):
    from celerp.importers.adapters.exports.files import amount

    assert amount(text) == expected


@pytest.mark.parametrize("text", ["NaN", "Infinity", "-inf", "1e999999", "9" * 40, "=1+1", "12..5", "Br", "1 2",
                                  "12,50", "-12,50", "1.234,56", "Br 12,5", "1,23,456.00",
                                  "12_50", "1_234.56", "1e3", "1e-05", "--5", "12 50"])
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


def test_a_delimited_file_is_refused_at_its_row_bound_without_holding_every_row():
    import tracemalloc

    from celerp.importers import tabular

    limits = tabular.Limits(rows=1000, cells=10_000, file_bytes=10 ** 9, uncompressed=10 ** 9)
    # The refusal's message comes from the language catalog, which other tests clear; one
    # refusal first loads it, so the measured window holds only the reader's own memory.
    with pytest.raises(tabular.TabularError):
        tabular.delimited_lines("a,b,c\r\n" * 1001, ",", limits)
    text = "a,b,c\r\n" * 400_000
    tracemalloc.start()
    try:
        with pytest.raises(tabular.TabularError):
            tabular.delimited_lines(text, ",", limits)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 4 * 1024 ** 2, f"{peak / 2 ** 20:.1f} MiB peak"


@pytest.mark.parametrize("error", [ValueError("bad"), KeyError("x"), TypeError("y"), ArithmeticError("z")])
def test_a_value_an_export_set_reader_cannot_convert_refuses_the_set_as_damaged(tmp_path, error):
    from celerp.importers.adapters.base import SourceRevisionError

    adapter = _adapter()

    def broken(artifacts):
        raise error

    adapter.read = broken
    files = _set(tmp_path, _xero())
    for step in (lambda: adapter.inspect(files), lambda: adapter.build_manifest(files, FULL),
                 lambda: adapter.source_expectations(files, FULL)):
        with pytest.raises(SourceRevisionError) as refused:
            step()
        assert str(refused.value) == t("migration.err_export_damaged", source="Xero")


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

def _xero_edited(name: str, old: str, new: str) -> list[tuple[str, bytes]]:
    """The Xero set with `old` written as `new` once in one of its text files."""
    out = []
    for n, data in _xero():
        if n == name:
            text = data.decode("utf-8-sig")
            assert old in text, old
            data = text.replace(old, new, 1).encode("utf-8-sig")
        out.append((n, data))
    return out


def _qbo_cell(name: str, coordinate: str, value: str) -> list[tuple[str, bytes]]:
    """The QuickBooks Online set with one cell of one workbook set to `value`."""
    out = []
    for n, data in _qbo():
        if n == name:
            book = openpyxl.load_workbook(io.BytesIO(data))
            book.active[coordinate] = value
            saved = io.BytesIO()
            book.save(saved)
            data = saved.getvalue()
        out.append((n, data))
    return out


def _refused(adapter, tmp_path, files) -> str:
    with pytest.raises(ScanError) as refused:
        adapter.inspect(_set(tmp_path, files))
    return str(refused.value)


def test_a_column_headed_twice_is_refused_rather_than_one_value_replacing_the_other(tmp_path):
    # "Description" headed "Name" again: *Name and Name are one column to the reader.
    files = _xero_edited("ChartOfAccounts.csv", "*Tax Code,Description,", "*Tax Code,Name,")
    assert t("migration.err_export_column_twice", name="ChartOfAccounts.csv", column="Name") in _refused(
        _adapter(), tmp_path, files)
    files = _qbo_cell("Account List.xlsx", "E5", "Account")
    assert t("migration.err_export_column_twice", name="Account List.xlsx", column="Account") in _refused(
        _qbo_adapter(), tmp_path, files)


def test_a_value_under_no_heading_is_refused_rather_than_dropped(tmp_path):
    files = _xero_edited("ChartOfAccounts.csv", "090,Business Bank Account,Bank,No VAT,,No,No,No,",
                         "090,Business Bank Account,Bank,No VAT,,No,No,No,,stray")
    assert t("migration.err_export_value_unheaded", name="ChartOfAccounts.csv", value="stray") in _refused(
        _adapter(), tmp_path, files)
    files = _qbo_cell("Account List.xlsx", "H6", "stray")
    assert t("migration.err_export_value_unheaded", name="Account List.xlsx", value="stray") in _refused(
        _qbo_adapter(), tmp_path, files)


def test_an_amount_is_read_exactly_as_printed_and_a_workbooks_binary_fraction_as_meant():
    from celerp.importers.adapters.exports.files import money

    assert money("1.234") == Decimal("1.234") and str(money("1.234")) == "1.234"
    assert money("1,234.5") == Decimal("1234.5")
    assert money("0.30000000000000004") == Decimal("0.3")
    assert str(money("999.9999999999")) == "1000"  # cut to NOISE places, written as places


def test_an_amount_finer_than_its_currency_is_refused_never_rounded(tmp_path):
    """A pound amount of three decimal places cannot be the books' figure in the pounds chosen for them:
    it is refused by name, where reading it at cents would have changed it unseen."""
    files = _xero_edited("Invoices 1.csv", "INV-0001,,01/01/2023,31/01/2023,10.08,1.68,10.08,0.00",
                         "INV-0001,,01/01/2023,31/01/2023,10.08,1.68,10.075,0.005")
    with pytest.raises(ScanError) as refused:
        _adapter().build_manifest(_set(tmp_path, files), FULL)
    assert str(refused.value) == t(
        "migration.err_export_precision", where="Invoices 1.csv INV-0001", value="10.075", currency="GBP", places=2)


def test_xero_and_quickbooks_sets_read_the_same_with_amounts_kept_exact(tmp_path):
    """Every amount both fixtures print fits its currency, so reading them exactly changes nothing."""
    for adapter, files in ((_adapter(), _xero()), (_qbo_adapter(), _qbo())):
        manifest = adapter.build_manifest(_set(tmp_path, files), FULL)
        for doc in manifest.bundle.documents:
            assert doc.total == doc.total.quantize(Decimal("0.01")), doc.source_external_id
        for journal in manifest.bundle.journals:
            for line in journal.lines:
                assert line.debit == line.debit.quantize(Decimal("0.01")), journal.source_external_id


# ── Currency provenance: metadata or a person's answer, never the transactions ─

def test_a_bank_whose_every_line_is_in_one_foreign_currency_is_asked_never_assigned_it(tmp_path):
    """Xero's chart states no bank currency. Every line on 091 is in USD: that is a suggestion, never
    the account's denomination, so 091 is asked (USD suggested) and an import is refused without an answer."""
    from celerp.importers.adapters.exports.steps import CURRENCY_QUESTION, bank_question_key

    adapter, artifacts = _adapter(), _set(tmp_path, _xero())
    asked = {q.key: q for q in adapter.inspect(artifacts).questions}
    assert asked[bank_question_key("091")].suggested == "USD"
    answers = {**MAPPINGS, CURRENCY_QUESTION: build.BASE}
    answers.pop(bank_question_key("091"))
    with pytest.raises(ScanError, match="091"):
        adapter.build_manifest(artifacts, MigrationDecisions(mode=CIFMode.FULL_HISTORY, mappings=answers))


@pytest.mark.parametrize("source", ["xero", "quickbooks_online"])
def test_the_books_currency_an_export_does_not_state_is_asked_and_an_import_waits_for_it(tmp_path, source):
    """Neither export states the currency its books are kept in: the one its journals suggest is offered,
    never applied; an import is refused until a person answers, and is built in the currency answered."""
    from celerp.importers.adapters.exports.steps import CURRENCY_QUESTION

    adapter, files = (_adapter(), _xero()) if source == "xero" else (_qbo_adapter(), _qbo())
    artifacts = _set(tmp_path, files)
    asked = {q.key: q for q in adapter.inspect(artifacts).questions}
    assert asked[CURRENCY_QUESTION].suggested == (build.BASE if source == "xero" else qbo.BASE)
    answers = {k: v for k, v in (MAPPINGS if source == "xero" else {}).items() if k != CURRENCY_QUESTION}
    with pytest.raises(ScanError, match="Choose the currency"):
        adapter.build_manifest(artifacts, MigrationDecisions(mode=CIFMode.FULL_HISTORY, mappings=answers))
    built = adapter.build_manifest(artifacts, MigrationDecisions(
        mode=CIFMode.FULL_HISTORY, mappings={**answers, CURRENCY_QUESTION: asked[CURRENCY_QUESTION].suggested}))
    assert built.bundle.company.base_currency == asked[CURRENCY_QUESTION].suggested


@pytest.mark.parametrize("evidence", ["contact", "account"])
def test_a_bank_is_asked_when_only_metadata_names_another_currency(evidence):
    """No journal is foreign, yet the source's lists name another currency (a contact's, another bank's):
    a bank whose currency the account list leaves open is asked, suggested in the one its lines show."""
    from celerp.importers.adapters.exports import steps
    from celerp.importers.adapters.exports.book import Account, Book, Contact, GLJournal, GLLine

    book = Book("xero", base="GBP")
    book.accounts["090"] = Account("090", "Bank", "Bank", control="bank")
    book.accounts["970"] = Account("970", "Funds", "Equity")
    if evidence == "account":
        book.accounts["091"] = Account("091", "Euro bank", "Bank", control="bank", currency="EUR")
    else:
        book.contacts["Owner A"] = Contact("Owner A", currency="USD")
    book.journals.append(GLJournal("J:1", "1", date(2024, 6, 15), "Receive Money", "bank receipt", "", "", "Owner A", "GBP", [
        GLLine("090", Decimal("100"), None, "in", currency="GBP"), GLLine("970", Decimal("-100"), None, "in", currency="GBP")]))
    steps.bank_currencies(book)
    assert book.undecided_banks == {"090": "GBP"}


def _one_currency_set(tmp_path) -> list:
    """A Xero set kept wholly in GBP (no foreign journal, line or contact), so no bank is asked while
    the books stay in GBP and every bank is once they are kept in any other currency."""
    books = build.Books()
    books.post(date(2023, 1, 20), "Receive Money", [build.Posting("090", Decimal("25000.00"), "Capital"),
                                                     build.Posting("970", Decimal("-25000.00"), "Capital")],
               reference="Owner capital", contact="Owner A")
    files = build.files(books)
    files["Contacts.csv"] = files["Contacts.csv"].replace(b",USD,", b",GBP,")
    return _set(tmp_path, tuple(files.items()))


@pytest.mark.parametrize("chosen", ["EUR", "USD", "JPY", "GBP"])
def test_a_books_currency_the_person_changes_asks_every_question_it_opens_and_accepts_the_answers(tmp_path, chosen):
    """The scan's questions depend on the books' currency (steps.bank_currencies): whatever currency the
    person chooses, and whichever way they change it back, the flow asks exactly the questions the
    import then needs, accepts every answer to them, and sets aside answers to questions it no
    longer asks, so a migration never waits on a question it cannot answer."""
    from datetime import datetime, timezone

    from celerp.importers.adapters.base import CURRENCY_QUESTION
    from celerp.importers.adapters.exports import steps
    from celerp.importers.adapters.exports.steps import bank_question_key
    from celerp.services import migration_scan_store as store, migrations

    adapter, artifacts = _adapter(), _one_currency_set(tmp_path)
    session = store.ScanSession("t", ("bootstrap", None), adapter.key, artifacts, adapter.inspect(artifacts), None,
                                datetime.now(timezone.utc))
    assert [q.key for q in session.scan.questions] == [CURRENCY_QUESTION]

    def answered(scan, extra=None):
        mappings = {q.key: q.suggested or q.options[0] for q in scan.scan.questions} | (extra or {})
        return migrations.decide(scan, {"mode": "full_history", "mappings": mappings})

    for currency in (chosen, "GBP", chosen):
        session, decisions = migrations.decide(session, {"mode": "full_history",
                                                         "mappings": {CURRENCY_QUESTION: currency}})
        banks = {q.key for q in session.scan.questions} - {CURRENCY_QUESTION}
        assert banks == (set() if currency == "GBP" else {bank_question_key(c) for c in ("090", "091", "092")})
        assert {q["field"] for q in migrations.unanswered(session, decisions)} == banks
        if banks:  # a run never starts with a question its scan asks left unanswered
            with pytest.raises(migrations.MigrationError):
                migrations.require_answered(session, decisions)
        session, decisions = answered(session)
        assert steps.chosen_currency(decisions) == currency
        migrations.require_answered(session, decisions)
        assert adapter.build_manifest(artifacts, decisions).bundle.company.base_currency == currency
    # An answer to a bank the GBP books no longer ask is set aside, not refused.
    if chosen != "GBP":
        session, decisions = answered(session, {CURRENCY_QUESTION: "GBP"})
        assert decisions.mappings == {CURRENCY_QUESTION: "GBP"}
        migrations.require_answered(session, decisions)
