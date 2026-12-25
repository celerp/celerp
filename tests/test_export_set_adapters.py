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
from fixtures.xero_snapshot.build import Books, Posting
from migration_support import maker, real_engine, zipped  # noqa: F401
from test_adapter_output_pins import CASES
from test_migration_e2e import _maps, _passing, migrate_set
from ui.i18n import t

# QuickBooks Online's answer to the books' currency; the Xero snapshot asks nothing.
FULL = MigrationDecisions(mode=CIFMode.FULL_HISTORY, mappings=qbo.MAPPINGS)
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

    run, rejected = await migrate_set(real_engine, [("export.zip", zipped(list(_qbo())))],
                                      {**decisions, "mappings": qbo.MAPPINGS}, monkeypatch, tmp_path)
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
async def test_a_bank_migrated_in_another_currency_fails_its_own_currency_check(real_engine, monkeypatch, tmp_path):
    """A migrated USD bank (091) whose persisted account is then held in the books' currency still carries
    the source's base balance, so only the check of its balance in its own currency can see it: that
    check fails, unmeasured, and cannot be accepted on review."""
    from sqlalchemy import update

    from celerp_accounting.models import BankAccount
    from celerp.services import migrations

    run, _ = await migrate_set(real_engine, [("export.zip", zipped(list(_qbo())))],
                               {"mode": "full_history", "mappings": qbo.MAPPINGS}, monkeypatch, tmp_path)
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


def test_a_cutover_opening_carries_each_balance_in_its_own_currency_too(tmp_path):
    """The cutover opening plus the records carried after it hold, per account and contact, what
    full history holds in the books' currency; a foreign bank's opening states its balance in the
    bank's currency."""
    from celerp.importers.adapters.exports.ledger import build_ledger

    cutover = MigrationDecisions(mode=CIFMode.CUTOVER, cutover_date=CUTOVER, mappings=qbo.MAPPINGS)
    book = _qbo_adapter()._book(_qbo_zip(tmp_path, _qbo()), cutover)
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

    book = Book("xero", base="USD", unstated_balance=None)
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

    book = Book("xero", base="USD", unstated_balance=None)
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

    book = Book("xero", base="USD", unstated_balance=None)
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

    def broken(artifact, currency):
        raise error

    adapter.read_in = broken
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
    files = _qbo_cell("Account List.xlsx", "H6", "stray")
    assert t("migration.err_export_value_unheaded", name="Account List.xlsx", value="stray") in _refused(
        tmp_path, files)


def test_an_amount_is_read_exactly_as_printed_and_a_workbooks_binary_fraction_as_meant():
    from celerp.importers.adapters.exports.files import money

    assert money("1.234") == Decimal("1.234") and str(money("1.234")) == "1.234"
    assert money("1,234.5") == Decimal("1234.5")
    assert money("0.30000000000000004") == Decimal("0.3")
    assert str(money("999.9999999999")) == "1000"  # cut to NOISE places, written as places


def test_an_amount_finer_than_its_currency_is_refused_never_rounded(tmp_path):
    """A pound amount of three decimal places cannot be the books' figure in the pounds chosen for them:
    it is refused by name, where reading it at cents would have changed it unseen."""
    files = _qbo_cell("Sales by Customer Detail.xlsx", "M6", "1.675")
    with pytest.raises(ScanError) as refused:
        _qbo_adapter().build_manifest(_qbo_zip(tmp_path, files), FULL)
    assert t("migration.err_export_precision", where="Sales by Customer Detail.xlsx INV-0001", value="10.075",
             currency="GBP", places=2) in str(refused.value)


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
                          "migration.err_export_precision"),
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
    FULL = MigrationDecisions(mode=CIFMode.FULL_HISTORY)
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


def _blank_repeated_currency(data: bytes) -> bytes:
    """The journal report with the currency cell left blank on every line after a journal's first."""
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


def test_a_journal_line_that_leaves_its_currency_blank_is_read_in_its_journals(tmp_path):
    """An export may state the currency once per journal: each line that leaves it blank is read in
    the currency of its journal, exactly as when every line states it, so a foreign journal's lines
    are never taken as the books' own currency."""
    adapter = _qbo_adapter()
    blanked = [(n, _blank_repeated_currency(d) if n == "Journal.xlsx" else d) for n, d in _qbo()]

    def line_currencies(base, upload):
        (tmp_path / base).mkdir()
        book = adapter.read_in(_qbo_zip(tmp_path / base, upload)[0], None)
        return [(j.key, ln.currency) for j in book.journals for ln in j.lines]

    stated = line_currencies("stated", _qbo())
    assert len({c for _, c in stated}) > 1, "the set holds a foreign journal"
    assert line_currencies("blank", blanked) == stated


# ── Currency provenance: metadata or a person's answer, never the transactions ─

def _banks_unstated(files) -> list[tuple[str, bytes]]:
    """The QuickBooks Online set with the Currency cell of every bank in its Account List left blank."""
    files = dict(files)
    book = openpyxl.load_workbook(io.BytesIO(files["Account List.xlsx"]))
    for row in book.active.iter_rows():
        if row[2].value == "Bank":
            row[6].value = None
    saved = io.BytesIO()
    book.save(saved)
    files["Account List.xlsx"] = saved.getvalue()
    return list(files.items())


def test_a_bank_whose_every_line_is_in_one_foreign_currency_is_asked_never_assigned_it(tmp_path):
    """With 091's currency left blank in the account list, every line on 091 is in USD: that is a
    suggestion, never the account's denomination, so 091 is asked (USD suggested) and an import is
    refused without an answer."""
    from celerp.importers.adapters.exports.steps import CURRENCY_QUESTION, bank_question_key

    adapter, artifacts = _qbo_adapter(), _qbo_zip(tmp_path, _qbo_cell("Account List.xlsx", "G7", ""))
    asked = {q.key: q for q in adapter.inspect(artifacts).questions}
    assert asked[bank_question_key("091")].suggested == "USD"
    with pytest.raises(ScanError, match="091"):
        adapter.build_manifest(artifacts, MigrationDecisions(mode=CIFMode.FULL_HISTORY,
                                                             mappings={CURRENCY_QUESTION: qbo.BASE}))


def test_the_books_currency_an_export_does_not_state_is_asked_and_an_import_waits_for_it(tmp_path):
    """The export does not state the currency its books are kept in: the one its journals suggest is
    offered, never applied; an import is refused until a person answers, and is built in the currency
    answered."""
    from celerp.importers.adapters.exports.steps import CURRENCY_QUESTION

    adapter, artifacts = _qbo_adapter(), _qbo_zip(tmp_path, _qbo())
    asked = {q.key: q for q in adapter.inspect(artifacts).questions}
    assert asked[CURRENCY_QUESTION].suggested == qbo.BASE
    with pytest.raises(ScanError, match="Choose the currency"):
        adapter.build_manifest(artifacts, MigrationDecisions(mode=CIFMode.FULL_HISTORY, mappings={}))
    built = adapter.build_manifest(artifacts, MigrationDecisions(
        mode=CIFMode.FULL_HISTORY, mappings={CURRENCY_QUESTION: asked[CURRENCY_QUESTION].suggested}))
    assert built.bundle.company.base_currency == asked[CURRENCY_QUESTION].suggested


@pytest.mark.parametrize("evidence", ["contact", "account"])
def test_a_bank_is_asked_when_only_metadata_names_another_currency(evidence):
    """No journal is foreign, yet the source's lists name another currency (a contact's, another bank's):
    a bank whose currency the account list leaves open is asked, suggested in the one its lines show."""
    from celerp.importers.adapters.exports import steps
    from celerp.importers.adapters.exports.book import Account, Book, Contact, GLJournal, GLLine

    book = Book("quickbooks_online", base="GBP", unstated_balance=None)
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
    """A QuickBooks Online set kept wholly in GBP (no foreign journal, line or contact) whose account
    list leaves every bank's currency open, so no bank is asked while the books stay in GBP and every
    bank is once they are kept in any other currency."""
    books = Books()
    books.post(date(2023, 1, 20), "Receive Money", [Posting("090", Decimal("25000.00"), "Capital"),
                                                     Posting("970", Decimal("-25000.00"), "Capital")],
               reference="Owner capital", contact="Owner A")
    files = dict(_banks_unstated(qbo.files(books).items()))
    sheet = openpyxl.load_workbook(io.BytesIO(files["Customers.xlsx"]))
    for row in sheet.active.iter_rows():
        if row[5].value == "USD":
            row[5].value = build.BASE
    saved = io.BytesIO()
    sheet.save(saved)
    files["Customers.xlsx"] = saved.getvalue()
    return _qbo_zip(tmp_path, list(files.items()))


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

    adapter, artifacts = _qbo_adapter(), _one_currency_set(tmp_path)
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
