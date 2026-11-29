# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""The fixture company's Xero export set, written from the books in
fixtures.xero_snapshot.build in the layouts Xero's export menus use. The trial balance
carries profit and loss accounts year to date and rolls each finished year's profit
into retained earnings, as Xero's report does.
"""

from __future__ import annotations

import csv
import io
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import openpyxl

from fixtures.xero_snapshot.build import (  # noqa: F401 - the export set's users read the model here too
    BANK_CONTACT, BASE, CHART, COMPANY, CUSTOMERS, END, ITEMS, PROFIT_AND_LOSS, SUPPLIERS, YEARS, ZERO, Books,
    Document, Posting, month_ends, simulate,
)

BATCH = 500
def _date(on: date) -> str:
    return on.strftime("%d/%m/%Y")


def _report_date(on: date) -> str:
    return f"{on.day} {on.strftime('%b %Y')}"


def _csv(header: list[str], rows: list[list]) -> bytes:
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\r\n")
    writer.writerow(header)
    writer.writerows(rows)
    return out.getvalue().encode("utf-8-sig")


def _xlsx(lines: list[list]) -> bytes:
    book = openpyxl.Workbook()
    sheet = book.active
    for line in lines:
        sheet.append(line)
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


def chart() -> bytes:
    rows = [[c, n, k, t, "", "No", "No", "No", ""] for c, n, k, t in CHART]
    return _csv(["*Code", "*Name", "*Type", "*Tax Code", "Description", "Dashboard", "Expense Claims",
                 "Enable Payments", "Balance"], rows)


def contacts() -> bytes:
    header = ["*ContactName", "AccountNumber", "EmailAddress", "FirstName", "LastName", "POAddressLine1", "POCity",
              "POPostalCode", "POCountry", "PhoneNumber", "TaxNumber", "DefaultCurrency", "TrackingName1",
              "SalesTrackingOption1", "TrackingName2", "SalesTrackingOption2"]
    rows = []
    for i, (name, currency, region, project) in enumerate(CUSTOMERS):
        rows.append([name, f"C{i + 1:03d}", f"accounts{i + 1}@example.com", "", "", f"{i + 1} Market Street",
                     "Leeds", "LS1 1AA", "United Kingdom", f"0113 000 {i:04d}", "", currency, "Region", region,
                     "Project", project])
    for i, (name, _) in enumerate(SUPPLIERS):
        rows.append([name, f"S{i + 1:03d}", f"billing{i + 1}@example.com", "", "", f"{i + 1} Dock Road", "Hull",
                     "HU1 1AA", "United Kingdom", "", "", BASE, "", "", "", ""])
    rows.append([BANK_CONTACT, "", "", "", "", "", "", "", "", "", "", BASE, "", "", "", ""])
    rows.append(["Owner A", "", "", "", "", "", "", "", "", "", "", BASE, "", "", "", ""])
    return _csv(header, rows)


def items() -> bytes:
    header = ["*ItemCode", "ItemName", "Quantity", "PurchasesDescription", "PurchasesUnitPrice", "PurchasesAccount",
              "PurchasesTaxRate", "SalesDescription", "SalesUnitPrice", "SalesAccount", "SalesTaxRate",
              "InventoryAssetAccount", "CostOfGoodsSoldAccount", "Status"]
    return _csv(header, [[code, name, "", "", "", "", "", name, str(price), "200", "20% (VAT on Income)", "", "",
                          "Active"] for code, name, price in ITEMS])


DOCUMENT_HEADER = ["*ContactName", "EmailAddress", "POAddressLine1", "POCity", "POPostalCode", "POCountry",
                   "*InvoiceNumber", "Reference", "*InvoiceDate", "*DueDate", "Total", "TaxTotal",
                   "InvoiceAmountPaid", "InvoiceAmountDue", "InventoryItemCode", "*Description", "*Quantity",
                   "*UnitAmount", "Discount", "LineAmount", "*AccountCode", "*TaxType", "TaxAmount", "TrackingName1",
                   "TrackingOption1", "TrackingName2", "TrackingOption2", "Currency", "Type", "Sent", "Status"]


def _document_rows(doc: Document) -> list[list]:
    return [[doc.contact, "", "", "", "", "", doc.number, doc.reference, _date(doc.issued), _date(doc.due),
             str(doc.total), str(doc.tax_total), str(doc.paid), str(doc.total - doc.paid), ln.item or "",
             ln.description, str(ln.quantity), str(ln.unit), "", str(ln.net), ln.account, ln.tax_type, str(ln.tax),
             "Region", ln.region, "Project", ln.project, doc.currency, doc.kind, "Sent", doc.status]
            for ln in doc.lines]


def document_batches(books: Books, sales: bool) -> list[bytes]:
    docs = [d for d in books.documents if d.sales == sales]
    return [_csv(DOCUMENT_HEADER, [row for d in docs[i:i + BATCH] for row in _document_rows(d)])
            for i in range(0, len(docs), BATCH)]


GL_HEADER = ["Journal Number", "Date", "Source", "Reference", "Invoice Number", "Contact", "Account Code",
             "Account Name", "Description", "Debit", "Credit", "Currency", "Foreign Amount", "Tracking Name 1",
             "Tracking Option 1", "Tracking Name 2", "Tracking Option 2"]


def general_ledger(books: Books) -> bytes:
    names = {c: n for c, n, _, _ in CHART}
    out = io.StringIO()
    writer = csv.writer(out, delimiter="\t", lineterminator="\r\n")
    writer.writerow(GL_HEADER)
    for j in books.journals:
        for p in j.postings:
            foreign = "" if j.currency == BASE or p.foreign is None else str(p.foreign)
            writer.writerow([j.number, _date(j.on), j.source, j.reference, j.invoice, j.contact, p.account,
                             names[p.account], p.description, str(max(p.amount, ZERO)) if p.amount > 0 else "",
                             str(-p.amount) if p.amount < 0 else "", j.currency, foreign,
                             "Region" if p.region else "", p.region, "Project" if p.project else "", p.project])
    return out.getvalue().encode("utf-8")


def trial_balance(books: Books, year: int) -> bytes:
    """Xero's trial balance with a column per month end: profit and loss year to date,
    retained earnings carrying every earlier year's profit."""
    ends = month_ends(year)
    start = date(year, 1, 1)
    lines: list[list] = [["Trial Balance"], [COMPANY], [f"As at {_report_date(ends[-1])}"], [],
                         ["Account Code", "Account", *[_report_date(d) for d in ends]]]
    prior = books.balances(start - timedelta(days=1))
    earlier_profit = sum((prior[c] for c in PROFIT_AND_LOSS), ZERO)
    for code, name, _, _ in CHART:
        values = []
        for on in ends:
            balance = books.balances(on)[code]
            if code in PROFIT_AND_LOSS:
                balance -= prior[code]
            elif code == "960":
                balance += earlier_profit
            values.append(float(balance))
        if any(values):
            lines.append([code, name, *values])
    return _xlsx(lines)


def aged(books: Books, sales: bool) -> bytes:
    """Aged receivables or payables detail at the last day, one block per contact, base currency."""
    title = "Aged Receivables Detail" if sales else "Aged Payables Detail"
    lines: list[list] = [[title], [COMPANY], [f"As at {_report_date(END)}"], [],
                         ["Date", "Invoice Number", "Due Date", "Current", "< 1 Month", "1 Month", "2 Months",
                          "Older", "Total"]]
    party = "610" if sales else "800"
    owed: dict[str, Decimal] = defaultdict(lambda: ZERO)
    for j in books.journals:
        for p in j.postings:
            if p.account == party:
                owed[j.contact] += p.amount if sales else -p.amount
    for contact in sorted(owed):
        if not owed[contact]:
            continue
        lines.append([contact])
        lines.append([_report_date(END), "", "", float(owed[contact]), 0, 0, 0, 0, float(owed[contact])])
        lines.append([f"Total {contact}", "", "", float(owed[contact]), 0, 0, 0, 0, float(owed[contact])])
    total = sum(owed.values(), ZERO)
    lines.append(["Total", "", "", float(total), 0, 0, 0, 0, float(total)])
    return _xlsx(lines)


def files(books: Books | None = None) -> dict[str, bytes]:
    """Every file of the export set, by the name Xero gives it."""
    books = books or simulate()
    out = {"ChartOfAccounts.csv": chart(), "Contacts.csv": contacts(), "InventoryItems.csv": items(),
           "General Ledger.txt": general_ledger(books),
           "Aged Receivables Detail.xlsx": aged(books, True), "Aged Payables Detail.xlsx": aged(books, False)}
    for n, data in enumerate(document_batches(books, True), 1):
        out[f"Invoices {n}.csv"] = data
    for n, data in enumerate(document_batches(books, False), 1):
        out[f"Bills {n}.csv"] = data
    for year in YEARS:
        out[f"Trial Balance {year}.xlsx"] = trial_balance(books, year)
    return out


def write(folder: Path, books: Books | None = None) -> list[Path]:
    folder.mkdir(parents=True, exist_ok=True)
    paths = []
    for name, data in files(books).items():
        (folder / name).write_bytes(data)
        paths.append(folder / name)
    return paths
