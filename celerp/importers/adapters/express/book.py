# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Express tables read into a Book, and a Book written back as those tables, both through the
one mapping in mapping.py.

The reader takes the chart, customers, suppliers, stock items and their stock at each location,
every general ledger journal, the sales invoices and purchase bills with their stock card lines,
and each account's balance at the start of the year and at every period end in use, as GLBAL
states them. A journal whose voucher is an invoice's or bill's number is the journal that posts
it. Reading is pure: what the tables hold beyond the mapping is counted by coverage_counts.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date, timedelta
from decimal import Decimal

from celerp.importers.adapters.base import ScanError
from celerp.importers.adapters.exports import steps
from celerp.importers.adapters.exports.book import (
    PARTY_SIGN,
    SALES,
    ZERO,
    Account,
    Book,
    Contact,
    DocLine,
    Document,
    GLJournal,
    GLLine,
    Item,
    StockHolding,
    TaxCode,
)
from celerp.importers.adapters.express import mapping
from ui.i18n import t

SOURCE_SYSTEM = "express"
BASE = "THB"
GENERAL = "general journal"
KINDS = {"invoice": "receivable invoice", "bill": "payable invoice"}

Tables = dict[str, list[dict]]


def tax_code_name(rate: Decimal) -> str:
    return f"VAT {rate.normalize():f}%"


def _contact(row: dict, name: str, role: str) -> Contact:
    address = "\n".join(v for v in (row.get(f"ADDR0{n}", "") for n in (1, 2, 3)) if v)
    return Contact(name, {role}, phone=row.get("TELNUM") or None, address=address or None,
                   tax_id=row.get("TAXID") or None)


class _Reader:
    def __init__(self, tables: Tables) -> None:
        self.tables = tables
        [info] = tables["ISINFO"]
        self.book = Book(SOURCE_SYSTEM, company_name=info["THINAM"], base=BASE)
        self.rate = info["VATRAT"] or ZERO
        if self.rate:
            self._tax_code()
        self.parties: dict[str, dict[str, str]] = {"ARMAS": {}, "APMAS": {}}

    def rows(self, table: str) -> list[dict]:
        return self.tables.get(table, [])

    def _tax_code(self) -> str:
        name = tax_code_name(self.rate)
        self.book.tax_codes.setdefault(name, TaxCode(name, self.rate))
        return name

    def read_lists(self) -> None:
        book = self.book
        for r in self.rows("GLACC"):
            kind = mapping.ACCOUNT_TYPES.get(r["GROUP"])
            if kind is None:
                raise ScanError(t("migration.err_express_account_group", account=r["ACCNUM"], group=r["GROUP"]))
            book.accounts[r["ACCNUM"]] = Account(r["ACCNUM"], r["ACCNAM"], kind,
                                                 active=r["STATUS"] != mapping.INACTIVE)
        for r in self.rows("BKMAS"):
            if r["ACCNUM"] in book.accounts:
                book.accounts[r["ACCNUM"]].control = "bank"
        for table, code, name, role in (("ARMAS", "CUSCOD", "CUSNAM", "customer"),
                                        ("APMAS", "SUPCOD", "SUPNAM", "supplier")):
            for r in self.rows(table):
                label = f"{r['PRENAM']} {r[name]}".strip()
                self.parties[table][r[code]] = label
                if label in book.contacts:
                    book.contacts[label].roles.add(role)
                else:
                    book.contacts[label] = _contact(r, label, role)
        for r in self.rows("STMAS"):
            book.items[r["STKCOD"]] = Item(r["STKCOD"], r["STKDES"], price=r["SELLPR1"] or None,
                                           active=r["STATUS"] != mapping.INACTIVE)

    def read_stock(self) -> None:
        book = self.book
        rows = [r for r in self.rows("STLOC") if r["STKCOD"] in book.items]
        book.locations = sorted({r["LOCCOD"] for r in rows})
        totals: dict[str, list[Decimal]] = defaultdict(lambda: [ZERO, ZERO])
        for r in rows:
            quantity, value = r["LOCBAL"] or ZERO, r["LOCVAL"] or ZERO
            totals[r["STKCOD"]][0] += quantity
            totals[r["STKCOD"]][1] += value
            if r["LOCCOD"] != book.locations[0] and (quantity or value):
                key = f"{r['STKCOD']}|{r['LOCCOD']}"
                book.holdings[key] = StockHolding(key, r["STKCOD"], r["LOCCOD"])
                book.stock[key] = (quantity, value)
        for item, (quantity, value) in totals.items():
            book.stock[item] = (quantity, value)

    def read_journals(self) -> dict[str, GLJournal]:
        """Every journal with its lines, by voucher."""
        book = self.book
        departments = {r["TYPCOD"]: r["TYPDES"] for r in self.rows("ISTAB") if r["TABTYP"] == mapping.DEPARTMENTS}
        lines: dict[str, list[GLLine]] = defaultdict(list)
        for r in self.rows("GLJNLIT"):
            tracking = {}
            if r["DEPCOD"]:
                tracking[mapping.DEPARTMENT] = departments.get(r["DEPCOD"], r["DEPCOD"])
            if r["JOBCOD"]:
                tracking[mapping.JOB] = r["JOBCOD"]
            book.tracking.update(tracking)
            amount = r["AMOUNT"] or ZERO
            lines[r["VOUCHER"]].append(GLLine(r["ACCNUM"], amount if r["TRNTYP"] == mapping.DEBIT else -amount,
                                              None, r["DESCRP"], tracking))
        out = {}
        for r in self.rows("GLJNL"):
            j = GLJournal(f"J:{r['VOUCHER']}", r["VOUCHER"], r["VOUDAT"], r["JNLTYP"], GENERAL, r["DESCRP"], "", "",
                          BASE, lines.get(r["VOUCHER"], []))
            book.journals.append(j)
            out[r["VOUCHER"]] = j
        return out

    def read_documents(self, journals: dict[str, GLJournal]) -> None:
        book = self.book
        cards: dict[str, list[dict]] = defaultdict(list)
        for r in self.rows("STCRD"):
            cards[r["DOCNUM"]].append(r)
        for table, code, letter, parties in (("ARTRN", "CUSCOD", "S", "ARMAS"), ("APTRN", "SUPCOD", "P", "APMAS")):
            for r in self.rows(table):
                found = mapping.DOC_TYPES.get((table, r["RECTYP"]))
                if found is None:
                    continue
                doc_type, source = found
                contact = self.parties[parties].get(r[code]) or r[code]
                book.contact(contact).roles.add("customer" if letter == "S" else "supplier")
                key, number = f"{letter}:{r['DOCNUM']}", r["DOCNUM"]
                total, tax, due = r["NETAMT"] or ZERO, r["VATAMT"] or ZERO, r["REMAMT"] or ZERO
                j = journals.get(number)
                if j is not None:
                    self.controls(j, doc_type, total, tax)
                    j.kind, j.invoice, j.contact, j.document = KINDS[doc_type], number, contact, key
                lines = [self.line(c, j, doc_type) for c in sorted(cards.get(number, []), key=lambda c: c["SEQNUM"])]
                steps.spread_taxes(lines, {self._tax_code(): tax} if tax else {}, BASE)
                book.documents[key] = Document(
                    key=key, number=number, doc_type=doc_type, source_type=source, contact=contact,
                    reference=r["YOUREF"], date=r["DOCDAT"], due=r["DUEDAT"], currency=BASE, status="posted",
                    lines=lines, total=total, tax_total=tax, paid=total - due, amount_due=due,
                    journal=j.key if j is not None else None)

    def controls(self, j: GLJournal, doc_type: str, total: Decimal, tax: Decimal) -> None:
        """The receivable or payable and tax accounts a document's journal posts it on: the line
        moving the document's total on the party and the line moving its tax the other way."""
        sign = PARTY_SIGN[doc_type]
        party = "receivable" if doc_type in SALES else "payable"
        for ln in j.lines:
            account = self.book.accounts.get(ln.account)
            if account is None or account.control is not None:
                continue
            if total and ln.amount == sign * total:
                account.control = party
            elif tax and ln.amount == -sign * tax:
                account.control = "tax"

    def line(self, card: dict, j: GLJournal | None, doc_type: str) -> DocLine:
        """A stock card line, on the account its document's journal books the sale or purchase on:
        the journal's line of the greatest amount that is neither the party's nor the tax's."""
        account = ""
        if j is not None:
            kept = self.book.controlled("receivable", "payable", "tax")
            posted = [ln for ln in j.lines if ln.account not in kept]
            if posted:
                account = max(posted, key=lambda ln: abs(ln.amount)).account
        discount = card["DISCAMT"] or None
        return DocLine(card["STKCOD"] or None, card["STKDES"], card["TRNQTY"] or ZERO, card["UNITPR"] or ZERO,
                       discount, card["TRNVAL"] or ZERO, [], account)

    def read_balances(self) -> None:
        """Each account's balance the day before the first period (the year's opening: last year's
        brought forward, its periods and its closing entries) and at the end of every period up to
        the last that moves, summed over departments and jobs."""
        book = self.book
        [periods] = self.rows("ISPRD") or [{}]
        first = periods.get("BEG1")
        if first is None:
            return
        opened = first - timedelta(days=1)
        opening: dict[str, Decimal] = defaultdict(lambda: ZERO)
        moved: dict[int, dict[str, Decimal]] = defaultdict(lambda: defaultdict(lambda: ZERO))
        for r in self.rows("GLBAL"):
            acc = r["ACCNUM"]
            opening[acc] += (r["BEGLY"] or ZERO) + (r["DEBITCLS"] or ZERO) - (r["CREDITCLS"] or ZERO) + sum(
                ((r[f"DEBIT{n}LY"] or ZERO) - (r[f"CREDIT{n}LY"] or ZERO) for n in mapping.PERIODS), ZERO)
            for n in mapping.PERIODS:
                change = (r[f"DEBIT{n}"] or ZERO) - (r[f"CREDIT{n}"] or ZERO)
                if change:
                    moved[n][acc] += change
        book.trial_balances[opened] = balance = dict(opening)
        for n in range(1, max(moved, default=0) + 1):
            end: date | None = periods.get(f"END{n}")
            if end is None:
                break
            balance = {acc: value + moved[n].get(acc, ZERO) for acc, value in balance.items()}
            balance.update({acc: value for acc, value in moved[n].items() if acc not in balance})
            book.trial_balances[end] = balance


def read_express(tables: Tables) -> Book:
    """The books the Express tables hold, by table name to its live records."""
    reader = _Reader(tables)
    book = reader.book
    reader.read_lists()
    reader.read_stock()
    journals = reader.read_journals()
    reader.read_documents(journals)
    reader.read_balances()
    book.object_counts.update({"Account": len(book.accounts), "Contact": len(book.contacts), "Item": len(book.items),
                               "Invoice or bill": len(book.documents), "Journal": len(book.journals)})
    return book
