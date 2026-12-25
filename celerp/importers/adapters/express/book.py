# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Express tables read into a Book, and a Book written back as those tables, both through the
one mapping in mapping.py.

The reader takes the chart, customers, suppliers, stock items and their stock at each location,
every general ledger journal, the sales invoices and purchase bills with their stock card lines,
and each account's balance at the start of the year and at every period end in use, as GLBAL
states them. A journal whose voucher is an invoice's or bill's number is the journal that posts
it. Reading is pure: what the tables hold beyond the mapping is counted by coverage_counts.
Writing gives back tables that read into the same books: codes Express keys records by are
made up where the books keep names (contacts, departments, bank accounts).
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
from celerp.importers.adapters.exports.ledger import GENERAL_JOURNAL
from celerp.importers.adapters.express import mapping
from celerp.services.money import money_net, money_total, round_money
from ui.i18n import t

SOURCE_SYSTEM = "express"
# Express keeps one VAT rate, in its company settings; every taxed line is charged it.
VAT_TYPE = "Company VAT rate"
SOURCE_NAME = "Express"
DAMAGED = "migration.err_express_damaged"
BASE = "THB"
KINDS = {"invoice": "receivable invoice", "bill": "payable invoice"}
RECORDS = {doc_type: key for key, (doc_type, _) in mapping.DOC_TYPES.items()}   # document type -> (table, RECTYP)

DOCUMENT_TABLES = ("ARTRN", "APTRN")   # sales and purchase documents
VAT_TYPES = {"ARTRN": "1", "APTRN": "2"}   # the VAT register's kind: output on sales, input on purchases
Tables = dict[str, list[dict]]


def tax_code_name(rate: Decimal) -> str:
    return f"VAT {rate.normalize():f}%"


# A line discount carried as a percentage: Express states it as an amount, so the percentage
# takes the fewest of these places that give the amount back. Twelve reach any line under a
# trillion to the satang, and a percentage to twelve places still stores exactly as a float.
DISCOUNT_PLACES = range(4, 13)


def _figure(value: Decimal) -> str:
    """An amount as a refusal names it: grouped, without trailing zeros."""
    return f"{value.normalize():,f}"


def discount_percent(number: str, card: dict) -> Decimal | None:
    """The percentage of quantity x unit price that a stock card line's discount amount
    (DISCAMT) takes off, which Celerp's line carries: at the fewest places (DISCOUNT_PLACES)
    that give back the same amount to the satang (discount_amount). Only an amount no
    percentage states (off a line of no value, more than the line shows, or negative) is
    refused. A line worth a fraction of a satang less than it shows, given away, is 100
    percent off. A line with no discount has none."""
    amount = card["DISCAMT"] or ZERO
    if not amount:
        return None
    gross = (card["TRNQTY"] or ZERO) * (card["UNITPR"] or ZERO)
    exact = amount * 100 / gross if gross else None
    if exact is not None and exact > 0:
        exact = min(exact, Decimal(100))
        for places in DISCOUNT_PLACES:
            percent = exact.quantize(Decimal(1).scaleb(-places))
            if round_money(gross * percent / 100, BASE) == amount:
                return percent.normalize()
    raise ScanError(t("migration.err_express_line_discount", number=number, line=card["SEQNUM"].strip(),
                      discount=_figure(amount), gross=_figure(gross)))


def discount_amount(line: DocLine) -> Decimal:
    """The amount a line's percentage takes off its quantity x unit price, as Express states it."""
    return round_money(line.quantity * line.unit_price * line.discount / 100, BASE) if line.discount else ZERO


def _agree(number: str, figure: str, stated: Decimal, source: str, computed: Decimal) -> None:
    """Two figures the backup states for one thing of document `number`: equal, or refused."""
    if stated != computed:
        raise ScanError(t("migration.err_express_document_figures", number=number, figure=figure,
                          stated=_figure(stated), source=source, computed=_figure(computed)))


def _sequence(card: dict) -> str:
    """A stock card line's place in its document: SEQNUM in number order, padded or not."""
    return card["SEQNUM"].strip().rjust(3)


def _contact(row: dict, name: str, role: str) -> Contact:
    address = "\n".join(v for v in (row.get(f"ADDR0{n}", "") for n in (1, 2, 3)) if v)
    return Contact(name, {role}, phone=row.get("TELNUM") or None, address=address or None,
                   tax_id=row.get("TAXID") or None)


class _Reader:
    def __init__(self, tables: Tables) -> None:
        self.tables = tables
        [info] = tables["ISINFO"]
        self.book = Book(SOURCE_SYSTEM, company_name=info["THINAM"], base=BASE,
                         unstated_balance="migration.err_express_balance_unstated")
        self.rate = info["VATRAT"] or ZERO
        if self.rate:
            self._tax_code()
        self.parties: dict[str, dict[str, str]] = {"ARMAS": {}, "APMAS": {}}

    def rows(self, table: str) -> list[dict]:
        return self.tables.get(table, [])

    def keyed(self, table: str, fields: tuple[str, ...], required: tuple[str, ...] | None = None) -> list[dict]:
        """The records of `table`, refused unless each has its own key: the `fields` together
        unique, and those of them in `required` (all, by default) not blank. A code two records
        share, or that a record lacks, names no one record for the rows that refer to it."""
        seen: set[tuple] = set()
        for r in self.rows(table):
            for f in fields if required is None else required:
                if not r[f]:
                    raise ScanError(t("migration.err_express_key_blank", table=table, field=f))
            key = tuple(r[f] for f in fields)
            if key in seen:
                raise ScanError(t("migration.err_express_key_repeated", table=table,
                                  key=", ".join(f"{f} {r[f]}" for f in fields if r[f])))
            seen.add(key)
        return self.rows(table)

    def _tax_code(self) -> str:
        name = tax_code_name(self.rate)
        self.book.tax_codes.setdefault(name, TaxCode(name, self.rate, source_type=VAT_TYPE))
        return name

    def read_lists(self) -> None:
        book = self.book
        for r in self.keyed("GLACC", ("ACCNUM",)):
            kind = mapping.ACCOUNT_TYPES.get(r["GROUP"])
            if kind is None:
                raise ScanError(t("migration.err_express_account_group", account=r["ACCNUM"], group=r["GROUP"]))
            book.accounts[r["ACCNUM"]] = Account(r["ACCNUM"], r["ACCNAM"], kind,
                                                 active=r["STATUS"] != mapping.INACTIVE)
        for r in self.rows("BKMAS"):
            if r["ACCNUM"] in book.accounts:
                book.accounts[r["ACCNUM"]].control = "bank"
        # Celerp keys a contact by name, so two Express codes of one name are one contact. Only a
        # customer and a supplier that are the same company may share it: two codes on one side, or
        # two whose tax IDs differ, are two parties whose balances one contact would merge.
        named: dict[str, list[tuple[str, str, str]]] = defaultdict(list)   # name -> (table, code, tax ID)
        for table, code, name, role in (("ARMAS", "CUSCOD", "CUSNAM", "customer"),
                                        ("APMAS", "SUPCOD", "SUPNAM", "supplier")):
            for r in self.keyed(table, (code,)):
                label = f"{r['PRENAM']} {r[name]}".strip()
                tax_id = r.get("TAXID") or ""
                for other_table, other_code, other_tax_id in named[label]:
                    if other_table == table or (tax_id and other_tax_id and tax_id != other_tax_id):
                        raise ScanError(t("migration.err_express_contact_name_shared", name=label,
                                          codes=f"{other_code}, {r[code]}"))
                named[label].append((table, r[code], tax_id))
                self.parties[table][r[code]] = label
                if label in book.contacts:
                    book.contacts[label].roles.add(role)
                else:
                    book.contacts[label] = _contact(r, label, role)
        for r in self.keyed("STMAS", ("STKCOD",)):
            book.items[r["STKCOD"]] = Item(r["STKCOD"], r["STKDES"], price=r["SELLPR1"] or None,
                                           active=r["STATUS"] != mapping.INACTIVE)

    def read_stock(self) -> None:
        book = self.book
        rows = [r for r in self.keyed("STLOC", ("STKCOD", "LOCCOD")) if r["STKCOD"] in book.items]
        book.locations = sorted({r["LOCCOD"] for r in rows})
        totals: dict[str, list[Decimal]] = defaultdict(lambda: [ZERO, ZERO])
        for r in rows:
            quantity, value = r["LOCBAL"] or ZERO, r["LOCVAL"] or ZERO
            totals[r["STKCOD"]][0] += quantity
            totals[r["STKCOD"]][1] = money_total((totals[r["STKCOD"]][1], value))
            key = f"{r['STKCOD']}|{r['LOCCOD']}"
            # Stock held away from the main location is kept under this key beside the items' own
            # codes: an item coded the same would have the one's stock taken for the other's.
            if key in book.items:
                raise ScanError(t("migration.err_express_item_code_holding", code=key, item=r["STKCOD"],
                                  location=r["LOCCOD"]))
            if r["LOCCOD"] != book.locations[0] and (quantity or value):
                book.holdings[key] = StockHolding(key, r["STKCOD"], r["LOCCOD"])
                book.stock[key] = (quantity, value)
        for item, (quantity, value) in totals.items():
            book.stock[item] = (quantity, value)

    def read_journals(self) -> dict[str, GLJournal]:
        """Every journal with its lines, by voucher."""
        book = self.book
        departments = {r["TYPCOD"]: r["TYPDES"] for r in self.keyed("ISTAB", ("TABTYP", "TYPCOD"), ())
                       if r["TABTYP"] == mapping.DEPARTMENTS}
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
                                              None, r["DESCRP"], tracking, currency=book.base))
        out = {}
        for r in self.rows("GLJNL"):
            if r["VOUCHER"] in out:
                raise ScanError(t("migration.err_source_record_number_repeated", source=SOURCE_NAME,
                                  number=r["VOUCHER"]))
            j = GLJournal(f"J:{r['VOUCHER']}", r["VOUCHER"], r["VOUDAT"], r["JNLTYP"], GENERAL_JOURNAL, r["DESCRP"], "", "",
                          BASE, lines.get(r["VOUCHER"], []))
            book.journals.append(j)
            out[r["VOUCHER"]] = j
        # A line names its journal by voucher alone: lines whose voucher has no journal would
        # post nothing, and balances that net to the same figure cannot show them gone.
        if orphans := sorted(set(lines) - set(out)):
            raise ScanError(t("migration.err_express_journal_lines_orphan", vouchers=", ".join(orphans)))
        return out

    def read_documents(self, journals: dict[str, GLJournal]) -> None:
        book = self.book
        cards: dict[str, list[dict]] = defaultdict(list)
        for r in self.rows("STCRD"):
            cards[r["DOCNUM"]].append(r)
        # A document's journal (its voucher) and stock card lines name it by number alone, so a
        # number two receivable or payable records share cannot say whose they are.
        numbers = Counter(r["DOCNUM"] for table in DOCUMENT_TABLES for r in self.rows(table))
        # The VAT register's figures for each document, over all its rows.
        registered: dict[str, list[Decimal]] = defaultdict(lambda: [ZERO, ZERO])
        for r in self.rows("ISVAT"):
            held = registered[r["DOCNUM"]]
            held[:] = money_total((held[0], r["AMT01"] or ZERO)), money_total((held[1], r["VAT01"] or ZERO))
        for table, code, letter, parties in (("ARTRN", "CUSCOD", "S", "ARMAS"), ("APTRN", "SUPCOD", "P", "APMAS")):
            for r in self.rows(table):
                found = mapping.DOC_TYPES.get((table, r["RECTYP"]))
                if found is None:
                    # A record of a kind not read (a credit note, a deposit) that carries money would
                    # leave what it credits or still owes out of the import while its journal posts.
                    if any(r[f] for f in ("TOTAL", "VATAMT", "NETAMT", "REMAMT")):
                        raise ScanError(t("migration.err_express_record_kind", number=r["DOCNUM"], table=table,
                                          kind=r["RECTYP"]))
                    continue
                doc_type, source = found
                if numbers[r["DOCNUM"]] > 1:
                    raise ScanError(t("migration.err_source_record_number_repeated", source=SOURCE_NAME,
                                      number=r["DOCNUM"]))
                contact = self.parties[parties].get(r[code]) or r[code]
                book.contact(contact).roles.add("customer" if letter == "S" else "supplier")
                key, number = f"{letter}:{r['DOCNUM']}", r["DOCNUM"]
                total, tax, due = r["NETAMT"] or ZERO, r["VATAMT"] or ZERO, r["REMAMT"] or ZERO
                # Express states the subtotal, the VAT and the total on the document, the VAT again
                # in the register and the lines on the stock cards: each must follow from the others.
                subtotal = r["TOTAL"] or ZERO
                _agree(number, f"{table}.NETAMT", total, f"{table}.TOTAL + {table}.VATAMT", subtotal + tax)
                if number in registered:
                    _agree(number, "ISVAT.AMT01", registered[number][0], f"{table}.TOTAL", subtotal)
                    _agree(number, "ISVAT.VAT01", registered[number][1], f"{table}.VATAMT", tax)
                j = journals.get(number)
                if j is not None:
                    self.controls(j, doc_type, total, tax)
                    j.kind, j.invoice, j.contact, j.document = KINDS[doc_type], number, contact, key
                account = self.line_account(j) if cards.get(number) else ""
                lines = [self.line(number, c, account) for c in sorted(cards.get(number, []), key=_sequence)]
                if lines:
                    _agree(number, f"{table}.TOTAL", subtotal, "STCRD.TRNVAL", money_total(ln.net for ln in lines))
                steps.spread_taxes(lines, {self._tax_code(): tax} if tax else {}, BASE)
                book.documents[key] = Document(
                    key=key, number=number, doc_type=doc_type, source_type=source, contact=contact,
                    reference=r["YOUREF"], date=r["DOCDAT"], due=r["DUEDAT"], currency=BASE, status="posted",
                    lines=lines, total=total, tax_total=tax, paid=total - due, amount_due=due,
                    journal=j.key if j is not None else None)

    def read_settlements(self, journals: dict[str, GLJournal]) -> None:
        """Each receipt or payment journal settling the invoices or bills its lines name, by the
        amount each line received or paid."""
        for table, (letter, field, kind) in mapping.SETTLEMENTS.items():
            # One receipt or payment journal posts to one party: lines naming documents of more
            # than one would leave whose money it was to the order of the rows.
            parties: dict[str, set[str]] = defaultdict(set)
            for r in self.rows(table):
                doc = _paid(self.book, letter, r)
                if doc is not None:
                    parties[r["RCPNUM"]].add(doc.contact)
            for voucher, contacts in sorted(parties.items()):
                if len(contacts) > 1:
                    raise ScanError(t("migration.err_express_receipt_parties", voucher=voucher,
                                      contacts=", ".join(sorted(contacts))))
            for r in self.rows(table):
                doc = _paid(self.book, letter, r)
                j = journals.get(r["RCPNUM"])
                if doc is None or j is None or j.document is not None:
                    continue
                j.kind, j.contact = kind, doc.contact
                j.settles[doc.key] = (j.settles.get(doc.key) or ZERO) + (r[field] or ZERO)

    def read_aged(self) -> None:
        """What each customer and supplier owes, from the open amount Express keeps on each
        invoice and bill, as at the last day the books cover (debit positive)."""
        book = self.book
        on = max(book.trial_balances, default=None) or max((d.date for d in book.documents.values()), default=None)
        if on is None:
            return
        owed: dict[str, dict[str, Decimal]] = {"receivable": defaultdict(lambda: ZERO),
                                               "payable": defaultdict(lambda: ZERO)}
        for doc in book.documents.values():
            side = "receivable" if doc.doc_type in SALES else "payable"
            owed[side][doc.contact] += PARTY_SIGN[doc.doc_type] * doc.amount_due
        for side, values in owed.items():
            book.aged[side] = (on, dict(values))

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

    def line_account(self, j: GLJournal | None) -> str:
        """The account a document's lines are booked on: the one account its journal posts that
        is neither the party's nor the tax's. Express states none per line, so when the journal
        posts several the lines take the one of the greatest amount and the document is counted
        as mapped with loss; the journal itself still carries every account as posted."""
        if j is None:
            return ""
        kept = self.book.controlled("receivable", "payable", "tax")
        posted = [ln for ln in j.lines if ln.account not in kept]
        if len({ln.account for ln in posted}) > 1:
            self.book.skipped[mapping.LINE_ACCOUNT_UNSTATED] += 1
        return max(posted, key=lambda ln: abs(ln.amount)).account if posted else ""

    def line(self, number: str, card: dict, account: str) -> DocLine:
        """Line `card` of document `number`, on `account`, its discount as a percentage. Its
        value (TRNVAL) is what the line shows, quantity x unit price to the satang, less the
        discount."""
        quantity, price, value = card["TRNQTY"] or ZERO, card["UNITPR"] or ZERO, card["TRNVAL"] or ZERO
        discount = discount_percent(number, card)
        computed = money_net(round_money(quantity * price, BASE), card["DISCAMT"] or ZERO)
        if computed != value:
            raise ScanError(t("migration.err_express_line_value", number=number, line=card["SEQNUM"].strip(),
                              stated=_figure(value), computed=_figure(computed)))
        return DocLine(card["STKCOD"] or None, card["STKDES"], quantity, price, discount, value, [], account)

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
        for r in self.keyed("GLBAL", ("ACCNUM", "DEPCOD", "JOBCOD"), ("ACCNUM",)):
            acc = r["ACCNUM"]
            opening[acc] = money_total((opening[acc], r["BEGLY"] or ZERO, money_net(r["DEBITCLS"] or ZERO, r["CREDITCLS"] or ZERO), *(
                money_net(r[f"DEBIT{n}LY"] or ZERO, r[f"CREDIT{n}LY"] or ZERO) for n in mapping.PERIODS)))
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
    if missing := [name for name in mapping.REQUIRED if name not in tables]:
        raise ScanError(t("migration.err_express_tables_missing", tables=", ".join(sorted(missing))))
    reader = _Reader(tables)
    book = reader.book
    reader.read_lists()
    reader.read_stock()
    journals = reader.read_journals()
    reader.read_documents(journals)
    reader.read_settlements(journals)
    reader.read_balances()
    reader.read_aged()
    book.object_counts.update({"Account": len(book.accounts), "Contact": len(book.contacts), "Item": len(book.items),
                               "Invoice or bill": len(book.documents), "Journal": len(book.journals)})
    return book


def _paid(book: Book, letter: str, r: dict) -> Document | None:
    """The invoice or bill a receipt or payment line names, by its number and its record type:
    a line naming the number as another kind of record pays no document."""
    doc = book.documents.get(f"{letter}:{r['DOCNUM']}")
    return doc if doc is not None and RECORDS[doc.doc_type][1] == r["RECTYP"] else None


def coverage_counts(tables: Tables, book: Book, other_files: int) -> Counter:
    """The records the tables hold that `book` does not carry, by coverage label: each table
    outside the mapping by its name, the files that are not tables, VAT register entries of no
    document, stock of an item not in the stock list, and receivable or payable records of a kind
    the mapping does not read."""
    counts = Counter({stem: len(rows) for stem, rows in tables.items() if stem not in mapping.FIELDS})
    counts[mapping.OTHER_FILE] += other_files
    numbers = {key.partition(":")[2] for key in book.documents}
    counts[mapping.UNMATCHED_VAT] += sum(r["DOCNUM"] not in numbers for r in tables.get("ISVAT", []))
    counts[mapping.UNKNOWN_ITEM_STOCK] += sum(r["STKCOD"] not in book.items for r in tables.get("STLOC", []))
    vouchers = {j.number for j in book.journals if j.document is None}
    for table, (letter, _, _) in mapping.SETTLEMENTS.items():
        counts[mapping.UNMATCHED_SETTLEMENT] += sum(
            _paid(book, letter, r) is None or r["RCPNUM"] not in vouchers for r in tables.get(table, []))
    counts[mapping.OTHER_RECORD] += sum((table, r["RECTYP"]) not in mapping.DOC_TYPES
                                        for table in DOCUMENT_TABLES for r in tables.get(table, []))
    return +counts


# ── Writing ──────────────────────────────────────────────────────────────────

BLANK = {"C": "", "N": ZERO, "B": ZERO, "D": None, "L": None}
GROUPS = {kind: group for group, kind in mapping.ACCOUNT_TYPES.items()}


def _row(table: str, **values) -> dict:
    """A record of `table` holding every mapped field: those given, the rest blank."""
    fields = mapping.FIELDS[table]
    unknown = set(values) - {f.name for f in fields}
    if unknown:
        raise KeyError(f"{table} has no field {sorted(unknown)}")
    return {f.name: values.get(f.name, BLANK[f.type]) for f in fields}


def _codes(names, prefix: str = "") -> dict[str, str]:
    return {name: f"{prefix}{n:0{4 if prefix else 2}d}" for n, name in enumerate(names, 1)}


def _periods(book: Book) -> tuple[list[dict], list[dict]]:
    """ISPRD and GLBAL from the trial balances: the year opens the day after the first, each later
    one ends a period (the rest of the twelve end month by month after them), and each account's
    row holds its opening balance and what moved in each period."""
    dates = sorted(book.trial_balances)
    if not dates:
        return [], []
    opened, ends = dates[0], dates[1:]
    if len(ends) > len(mapping.PERIODS):
        raise ValueError(f"{len(ends)} period ends: an Express year has {len(mapping.PERIODS)}")
    periods, begin = {}, opened + timedelta(days=1)
    for n in mapping.PERIODS:
        end = ends[n - 1] if n <= len(ends) else steps.month_end(begin)
        periods[f"BEG{n}"], periods[f"END{n}"] = begin, end
        begin = end + timedelta(days=1)
    accounts = sorted({acc for tb in book.trial_balances.values() for acc in tb})
    balances = []
    for acc in accounts:
        row = _row("GLBAL", ACCNUM=acc, BEGLY=book.trial_balances[opened].get(acc, ZERO))
        before = row["BEGLY"]
        for n, end in enumerate(ends, 1):
            now = book.trial_balances[end].get(acc, ZERO)
            row[f"DEBIT{n}" if now >= before else f"CREDIT{n}"] = abs(now - before)
            before = now
        balances.append(row)
    return [_row("ISPRD", **periods)], balances


def write_tables(book: Book) -> Tables:
    """The Express tables holding `book`, by table name to its records."""
    rates = [code.rate for code in book.tax_codes.values()]
    out: Tables = {"ISINFO": [_row("ISINFO", THINAM=book.company_name, VATRAT=rates[0] if rates else ZERO)]}
    out["ISPRD"], out["GLBAL"] = _periods(book)
    out["GLACC"] = [_row("GLACC", ACCNUM=a.code, ACCNAM=a.name, LEVEL=Decimal(1), GROUP=GROUPS[a.account_type],
                         ACCTYP="1", NATURE=mapping.DEBIT if a.account_type in ("asset", "expense") else mapping.CREDIT,
                         STATUS="" if a.active else mapping.INACTIVE) for a in book.accounts.values()]
    banks = [a for a in book.accounts.values() if a.control == "bank"]
    out["BKMAS"] = [_row("BKMAS", BNKACC=code, BNKNAM=a.name, ACCNUM=a.code)
                    for a, code in zip(banks, _codes(range(len(banks))).values())]

    listed = [c for c in book.contacts.values() if c.listed]
    parties = {}
    for table, code, name, role, prefix in (("ARMAS", "CUSCOD", "CUSNAM", "customer", "C"),
                                            ("APMAS", "SUPCOD", "SUPNAM", "supplier", "S")):
        codes = parties[role] = _codes([c.name for c in listed if role in c.roles], prefix)
        out[table] = []
        for contact in (book.contacts[n] for n in codes):
            address = (contact.address or "").split("\n") + ["", ""]
            out[table].append(_row(table, **{code: codes[contact.name], name: contact.name},
                                   ADDR01=address[0], ADDR02=address[1], ADDR03=" ".join(address[2:]).strip(),
                                   TELNUM=contact.phone or "", TAXID=contact.tax_id or ""))

    out["STMAS"] = [_row("STMAS", STKCOD=i.code, STKDES=i.name, SELLPR1=i.price or ZERO,
                         STATUS="" if i.active else mapping.INACTIVE) for i in book.items.values()]
    home = book.locations[0] if book.locations else ""
    out["STLOC"] = []
    for item in book.items:
        if item not in book.stock:
            continue
        quantity, value = book.stock[item]
        held = [h for h in book.holdings.values() if h.item == item]
        rows = []
        for h in held:
            q, v = book.stock[h.key]
            quantity, value = quantity - q, (value or ZERO) - (v or ZERO)
            rows.append(_row("STLOC", STKCOD=item, LOCCOD=h.location, LOCBAL=q, LOCVAL=v or ZERO))
        out["STLOC"] += [_row("STLOC", STKCOD=item, LOCCOD=home, LOCBAL=quantity, LOCVAL=value or ZERO), *rows]

    departments = _codes(sorted({ln.tracking[mapping.DEPARTMENT] for j in book.journals for ln in j.lines
                                 if mapping.DEPARTMENT in ln.tracking}))
    out["ISTAB"] = [_row("ISTAB", TABTYP=mapping.DEPARTMENTS, TYPCOD=code, SHORTNAM=name[:15], TYPDES=name)
                    for name, code in departments.items()]
    out["GLJNL"] = [_row("GLJNL", JNLTYP=j.source, VOUDAT=j.date, VOUCHER=j.number, DESCRP=j.reference)
                    for j in book.journals]
    out["GLJNLIT"] = [
        _row("GLJNLIT", VOUCHER=j.number, ACCNUM=ln.account,
             DEPCOD=departments.get(ln.tracking.get(mapping.DEPARTMENT, ""), ""),
             JOBCOD=ln.tracking.get(mapping.JOB, ""), DESCRP=ln.description,
             TRNTYP=mapping.DEBIT if ln.amount > 0 else mapping.CREDIT, AMOUNT=abs(ln.amount))
        for j in book.journals for ln in j.lines]

    out["ARTRN"], out["APTRN"], out["STCRD"] = [], [], []
    for doc in book.documents.values():
        table, rectyp = RECORDS[doc.doc_type]
        role, code = ("customer", "CUSCOD") if table == "ARTRN" else ("supplier", "SUPCOD")
        out[table].append(_row(table, RECTYP=rectyp, DOCNUM=doc.number, DOCDAT=doc.date,
                               **{code: parties[role].get(doc.contact, doc.contact)}, YOUREF=doc.reference,
                               DUEDAT=doc.due, TOTAL=doc.total - doc.tax_total, VATAMT=doc.tax_total,
                               NETAMT=doc.total, REMAMT=doc.amount_due))
        charged = [ln for ln in doc.lines if ln.item is not None or ln.quantity or ln.net]
        out["STCRD"] += [_row("STCRD", STKCOD=ln.item or "", LOCCOD=home, DOCNUM=doc.number, SEQNUM=str(n),
                              TRNQTY=ln.quantity, UNITPR=ln.unit_price, DISCAMT=discount_amount(ln), TRNVAL=ln.net,
                              STKDES=ln.description)
                         for n, ln in enumerate(charged, 1)]
    out["ISVAT"] = [_row("ISVAT", VATTYP=VAT_TYPES[RECORDS[doc.doc_type][0]], DOCDAT=doc.date, DOCNUM=doc.number,
                         AMT01=doc.total - doc.tax_total, VAT01=doc.tax_total)
                    for doc in book.documents.values() if doc.tax_total]
    for table, (letter, field, kind) in mapping.SETTLEMENTS.items():
        out[table] = [_row(table, RCPNUM=j.number, DOCNUM=book.documents[key].number,
                           RECTYP=RECORDS[book.documents[key].doc_type][1], **{field: amount})
                      for j in book.journals if j.kind == kind for key, amount in j.settles.items()
                      if amount is not None and key.startswith(f"{letter}:")]
    return out
