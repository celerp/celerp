# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Read the one zip QuickBooks Online's Settings > Export data downloads into a `Book`.

The zip's members are recognised by their contents, not their names: the Account List,
the Customer and Vendor Contact Lists, the Product/Service List, the Journal report (one
block per transaction), Sales by Customer Detail and Purchases by Vendor Detail (one row
per invoice or bill line), Invoices and Received Payments and Bills and Applied Payments
(each invoice or bill followed by what was applied to it), a Trial Balance for each
financial year's end and the last ledger date, and A/R and A/P Aging Detail as of the last
ledger date. Members no layout matches are reports the import does not read. QuickBooks
Online keeps no drafts and exports no deleted records.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date, timedelta
from decimal import Decimal

from celerp.importers.adapters.base import ArtifactSet, ScanError, SourceRevisionError
from celerp.importers.adapters.exports import steps
from celerp.importers.adapters.exports.book import (
    ZERO, Account, Book, Contact, DocLine, Document, GLJournal, GLLine, Item, TaxCode, one_tax,
)
from celerp.importers.adapters.exports.files import (
    DateReader, Layout, Stranger, Table, amount, as_at, company_name, money, normalize, of, period, read_set,
)
from celerp.importers.adapters.exports.ledger import DOCUMENT_KIND_TYPES, find_document
from celerp.services.money import SIDES, money_total
from ui.i18n import t

SOURCE_SYSTEM = "quickbooks_online"

SOURCE_NAME = "QuickBooks Online"

LOOSE = "migration.err_qbo_loose_report"


def _report(label: str, columns: frozenset[str], many: bool = False) -> Layout:
    """A report as Export data writes it: its title printed above its header."""
    return Layout(label.lower().replace(" ", "_"), label, columns, title=label, many=many)


ACCOUNTS = _report("Account List", frozenset({"account", "type", "detail type"}))
CUSTOMERS = _report("Customer Contact List", frozenset({"customer", "email"}))
VENDORS = _report("Vendor Contact List", frozenset({"vendor", "email"}))
PRODUCTS = _report("Product/Service List", frozenset({"product/service", "type"}))
JOURNAL = _report("Journal", frozenset({"date", "transaction type", "num", "name", "account", "debit", "credit"}))
_LINES = frozenset({"date", "transaction type", "num", "product/service", "qty", "amount", "account"})
SALES = _report("Sales by Customer Detail", _LINES | {"customer"})
PURCHASES = _report("Purchases by Vendor Detail", _LINES | {"vendor"})
RECEIVED = _report("Invoices and Received Payments", frozenset({"date", "transaction type", "num", "customer", "amount"}))
APPLIED = _report("Bills and Applied Payments", frozenset({"date", "transaction type", "num", "vendor", "amount"}))
TRIAL_BALANCE = _report("Trial Balance", frozenset(SIDES), many=True)
AR_AGING = _report("A/R Aging Detail", frozenset({"transaction type", "num", "customer", "open balance"}))
AP_AGING = _report("A/P Aging Detail", frozenset({"transaction type", "num", "vendor", "open balance"}))
LAYOUTS = (ACCOUNTS, CUSTOMERS, VENDORS, PRODUCTS, JOURNAL, SALES, PURCHASES, RECEIVED, APPLIED, TRIAL_BALANCE,
           AR_AGING, AP_AGING)
# A report saved on its own rather than inside the zip, known by columns only QuickBooks
# Online's reports carry.
_LOOSE_LAYOUTS = tuple(Layout("loose", "", frozenset({c})) for c in ("transaction type", "detail type",
                                                                     "product/service"))

# QuickBooks Online account type -> (account type, control); a detail type can name the control.
ACCOUNT_TYPES = {
    "bank": ("asset", "bank"), "accounts receivable (a/r)": ("asset", "receivable"),
    "accounts receivable": ("asset", "receivable"), "other current assets": ("asset", None),
    "fixed assets": ("asset", None), "other assets": ("asset", None),
    "accounts payable (a/p)": ("liability", "payable"), "accounts payable": ("liability", "payable"),
    "credit card": ("liability", None), "other current liabilities": ("liability", None),
    "long term liabilities": ("liability", None), "equity": ("equity", None), "income": ("revenue", None),
    "other income": ("revenue", None), "cost of goods sold": ("cogs", None), "expenses": ("expense", None),
    "other expense": ("expense", None),
}
DETAIL_CONTROLS = {"retained earnings": "retained_earnings", "exchange gain or loss": "exchange_difference",
                   "sales tax payable": "tax", "vat control": "tax", "global tax payable": "tax",
                   "inventory": "inventory"}
# QuickBooks Online transaction type -> the journal kind the ledger reads.
JOURNAL_KINDS = {
    "invoice": "receivable invoice", "credit memo": "receivable credit note", "bill": "payable invoice",
    "vendor credit": "payable credit note", "payment": "receivable payment", "bill payment (check)": "payable payment",
    "bill payment (credit card)": "payable payment", "transfer": "bank transfer",
}
DOCUMENT_TYPES = {"invoice": "invoice", "credit memo": "credit_note", "bill": "bill", "vendor credit": "debit_note"}
NOTES = ("credit_note", "debit_note")
VOIDED = "voided"


class _Accounts:
    """Reports name an account as its number and name, or its name alone."""

    def __init__(self, book: Book) -> None:
        self.by_label = {}
        for a in book.accounts.values():
            self.by_label.update({normalize(a.code): a.code, normalize(a.name): a.code, normalize(a.label): a.code})

    def __call__(self, text: str) -> str | None:
        return self.by_label.get(normalize(text))


def _required(tables: list[Table]) -> list[Layout]:
    """The reports the zip needs: the account list, journal and trial balances always; the
    contact list, line detail, applied payments and aging report for each side the
    journal posts invoices or bills on."""
    required = [ACCOUNTS, JOURNAL, TRIAL_BALANCE]
    kinds = {JOURNAL_KINDS.get(normalize(tb.value(row, "transaction type")), "")
             for tb in of(tables, JOURNAL) for row in tb.rows}
    if kinds & {"receivable invoice", "receivable credit note"}:
        required += [CUSTOMERS, SALES, RECEIVED, AR_AGING]
    if kinds & {"payable invoice", "payable credit note"}:
        required += [VENDORS, PURCHASES, APPLIED, AP_AGING]
    return required


def _accounts(book: Book, tables: list[Table]) -> None:
    for tb in of(tables, ACCOUNTS):
        for row in tb.rows:
            name, kind = tb.value(row, "account"), normalize(tb.value(row, "type"))
            if not name:
                continue
            code = tb.value(row, "account #") or name
            if kind not in ACCOUNT_TYPES:
                raise ScanError(t("migration.err_export_account_type", account=f"{code} {name}".strip(),
                                  type=tb.value(row, "type")))
            account_type, control = ACCOUNT_TYPES[kind]
            control = control or DETAIL_CONTROLS.get(normalize(tb.value(row, "detail type")))
            # The list states a bank's currency in a multicurrency company (read as contacts' is).
            currency = tb.value(row, "currency").upper() or None if control == "bank" else None
            book.accounts[code] = Account(code, name, account_type, control, currency)


def _contacts(book: Book, tables: list[Table]) -> None:
    for layout, column, address, role in ((CUSTOMERS, "customer", "billing address", "customer"),
                                          (VENDORS, "vendor", "address", "supplier")):
        for tb in of(tables, layout):
            for row in tb.rows:
                name = tb.value(row, column)
                if not name:
                    continue
                contact = book.contacts.setdefault(name, Contact(name))
                contact.email = contact.email or tb.value(row, "email") or None
                contact.phone = contact.phone or tb.value(row, "phone numbers") or None
                contact.address = contact.address or tb.value(row, address) or None
                contact.tax_id = contact.tax_id or tb.value(row, "tax id") or None
                contact.currency = contact.currency or tb.value(row, "currency").upper() or None
                contact.roles.add(role)


def _items(book: Book, tables: list[Table]) -> dict[str, str]:
    """Items keyed by SKU, or by name where none is set; returns name -> key."""
    names = {}
    for tb in of(tables, PRODUCTS):
        for row in tb.rows:
            name = tb.value(row, "product/service")
            if not name:
                continue
            code = tb.value(row, "sku") or name
            price = tb.value(row, "price")
            book.items[code] = Item(code, name, tb.value(row, "description") or None,
                                    money(price, name) if price else None,
                                    normalize(tb.value(row, "status") or "active") != "inactive")
            names[name] = code
    return names


def _journal(book: Book, tables: list[Table], read_date: DateReader, account: _Accounts) -> None:
    """One block per transaction: its date, type, number and name on the first row, one
    account per row, then a totals row with no account."""
    missing: set[str] = set()
    current: GLJournal | None = None
    for tb, row in ((tb, row) for tb in sorted(of(tables, JOURNAL), key=period) for row in tb.rows):
        if tb.value(row, "date"):
            where = f"{tb.name} {tb.value(row, 'date')} {tb.value(row, 'num')}".strip()
            source = tb.value(row, "transaction type")
            number = str(len(book.journals) + 1)
            current = GLJournal(f"J:{number}", number, read_date(tb.value(row, "date"), where), source,
                                JOURNAL_KINDS.get(normalize(source), normalize(source)), tb.value(row, "num"),
                                tb.value(row, "num") if normalize(source) in DOCUMENT_TYPES else "",
                                tb.value(row, "name"), tb.value(row, "currency").upper(), [])
            book.journals.append(current)
        label = tb.value(row, "account")
        if current is None or not label:
            continue
        where = f"{tb.name} {current.reference or current.number}"
        code = account(label)
        if code is None:
            missing.add(label)
            continue
        current.currency = current.currency or tb.value(row, "currency").upper()
        base = money(tb.value(row, "debit"), where) - money(tb.value(row, "credit"), where)
        foreign = tb.value(row, "foreign amount")
        fx = abs(money(foreign, where)) * (1 if base >= 0 else -1) if foreign else None
        if base or fx:
            current.lines.append(GLLine(code, base, fx, tb.value(row, "memo/description"), currency=tb.value(row, "currency").upper()))
    if missing:
        raise ScanError(t("migration.err_export_account_missing", accounts=", ".join(sorted(missing))))
    book.journals.sort(key=lambda j: (j.date, int(j.number)))


def _documents(book: Book, tables: list[Table], read_date: DateReader, account: _Accounts,
               items: dict[str, str]) -> None:
    """Invoices, credit memos, bills and vendor credits, one row per line. Other sales and
    purchases these reports list (sales receipts, expenses, cheques) are journals. A number
    can repeat across types for one contact (an invoice and a credit memo numbered alike);
    it never repeats within the same type and contact, which the Journal report's one block
    per transaction confirms."""
    blocks = Counter((DOCUMENT_KIND_TYPES[j.kind], j.invoice, j.contact) for j in book.journals
                     if j.kind in DOCUMENT_KIND_TYPES)
    for layout, party, price, sales in ((SALES, "customer", "sales price", True),
                                        (PURCHASES, "vendor", "rate", False)):
        groups: dict[tuple[str, str, str], list[tuple[Table, dict[str, str]]]] = defaultdict(list)
        for tb in of(tables, layout):
            for row in tb.rows:
                kind_name = normalize(tb.value(row, "transaction type"))
                if kind_name in DOCUMENT_TYPES and tb.value(row, "num"):
                    groups[(tb.value(row, "num"), tb.value(row, party), DOCUMENT_TYPES[kind_name])].append((tb, row))
        contacts_for_number: dict[str, set[str]] = defaultdict(set)
        types_for_number_contact: dict[tuple[str, str], set[str]] = defaultdict(set)
        for number, contact, doc_type in groups:
            contacts_for_number[number].add(contact)
            types_for_number_contact[(number, contact)].add(doc_type)
        for (number, contact, doc_type), rows in groups.items():
            tb, first = rows[0]
            where = f"{tb.name} {number}"
            if blocks[(doc_type, number, contact)] > 1:
                raise ScanError(t("migration.err_source_document_number_repeated", source=SOURCE_NAME,
                                  number=number, contact=contact))
            sign = -1 if doc_type in NOTES else 1
            currency = tb.value(first, "currency").upper()
            voided = all(normalize(tb.value(r, "memo/description")) == VOIDED for _, r in rows)
            lines = []
            for tb, row in rows:
                tax_code = tb.value(row, "tax code") or None
                if tax_code:
                    book.tax_codes.setdefault(tax_code, TaxCode(tax_code, ZERO))
                line_account = account(tb.value(row, "account"))
                if line_account is None:
                    raise ScanError(t("migration.err_export_account_missing", accounts=tb.value(row, "account")))
                foreign = tb.value(row, "foreign amount")
                net = sign * money(foreign if foreign else tb.value(row, "amount"), where)
                tracking = {k: tb.value(row, c) for k, c in (("Class", "class"), ("Location", "location"))
                            if tb.value(row, c)}
                book.tracking |= set(tracking)
                item = items.get(tb.value(row, "product/service")) or None
                lines.append(DocLine(item, "" if voided else tb.value(row, "memo/description"),
                                     sign * amount(tb.value(row, "qty"), where),
                                     amount(tb.value(row, price), where), None, net,
                                     one_tax(tax_code, sign * money(tb.value(row, "tax amount"), where)),
                                     line_account,
                                     tracking))
            key = f"{'S' if sales else 'P'}:{number}"
            if len(contacts_for_number[number]) > 1:
                key += f"|{contact}"
            if len(types_for_number_contact[(number, contact)]) > 1:
                key += f"|{doc_type}"
            tb = rows[0][0]
            due = tb.value(first, "due date")
            total = money_total(ln.net + ln.tax for ln in lines)
            book.documents[key] = Document(
                key=key, number=number, doc_type=doc_type, source_type=tb.value(first, "transaction type"),
                contact=contact, reference="", date=read_date(tb.value(first, "date"), where),
                due=read_date(due, where) if due else None, currency=currency,
                status="void" if voided else "posted", lines=lines, total=total,
                tax_total=money_total(ln.tax for ln in lines), paid=total, amount_due=ZERO, file=tb.name)
            book.contact(contact).roles.add("customer" if sales else "supplier")


def _settled_amount(book: Book, j: GLJournal) -> Decimal:
    """What a payment journal moved on the customer or supplier balance, in its own currency."""
    parties = book.controlled("receivable", "payable")
    return money_total(abs(ln.foreign if ln.foreign is not None else ln.amount) for ln in j.lines if ln.account in parties)


def _applied(book: Book, tables: list[Table], read_date: DateReader) -> None:
    """Link each payment journal to the invoices or bills it was applied to. A row matches the
    journal of its date, contact and amount; rows left over settle together the one journal
    left on their date and contact whose amount they add up to. A payment matched to none
    stays a journal. A credit memo or vendor credit listed under an invoice or bill applies to it."""
    for layout, party, sales, kind in ((RECEIVED, "customer", True, "receivable payment"),
                                       (APPLIED, "vendor", False, "payable payment")):
        waiting: dict[tuple[date, str, Decimal], list[GLJournal]] = defaultdict(list)
        leftover: dict[tuple[date, str], list[tuple[Document, Decimal]]] = defaultdict(list)
        for j in book.journals:
            if j.kind == kind:
                waiting[(j.date, j.contact, _settled_amount(book, j))].append(j)
        for tb in of(tables, layout):
            target: Document | None = None
            for row in tb.rows:
                where = f"{tb.name} {tb.value(row, 'num')}".strip()
                contact, kind_name = tb.value(row, party), normalize(tb.value(row, "transaction type"))
                doc_type = DOCUMENT_TYPES.get(kind_name)
                if doc_type in ("invoice", "bill"):
                    target = find_document(book, sales, tb.value(row, "num"), contact, frozenset({doc_type}))
                elif doc_type in NOTES:
                    note = find_document(book, sales, tb.value(row, "num"), contact, frozenset({doc_type}))
                    if note is not None and target is not None:
                        note.reference = target.number
                elif JOURNAL_KINDS.get(kind_name) == kind and target is not None and tb.value(row, "date"):
                    key = (read_date(tb.value(row, "date"), where), contact, abs(money(tb.value(row, "amount"), where)))
                    if waiting.get(key):
                        waiting[key].pop(0).settles = {target.key: None}
                    else:
                        leftover[key[:2]].append((target, key[2]))
        for (on, contact), rows in leftover.items():
            left = [j for (d, c, _), js in waiting.items() if (d, c) == (on, contact) for j in js]
            if len(left) == 1 and money_total(a for _, a in rows) == _settled_amount(book, left[0]):
                settles: dict[str, Decimal | None] = defaultdict(lambda: ZERO)
                for doc, amount in rows:
                    settles[doc.key] += amount
                left[0].settles = dict(settles)


def _trial_balances(book: Book, tables: list[Table], account: _Accounts) -> None:
    """One trial balance per file, as of its period's last day, profit and loss from the
    period's first day: the first day of its financial year. Each earlier year needs one as
    of its last day, and the latest must reach the last ledger date."""
    years: dict[date, dict[date, dict[str, Decimal]]] = defaultdict(dict)
    seen: dict[date, str] = {}
    missing: set[str] = set()
    for tb in of(tables, TRIAL_BALANCE):
        start, on = period(tb)
        if on in seen:
            raise ScanError(t("migration.err_export_twice", label=TRIAL_BALANCE.label, files=f"{seen[on]}, {tb.name}"))
        seen[on] = tb.name
        balances: dict[str, Decimal] = {}
        for row in tb.rows:
            label = tb.value(row, "")
            if not label or normalize(label) == "total":
                continue
            code = account(label)
            if code is None:
                missing.add(label)
                continue
            balances[code] = money(tb.value(row, "debit"), tb.name) - money(tb.value(row, "credit"), tb.name)
        years[start][on] = balances
    if missing:
        raise ScanError(t("migration.err_export_account_missing", accounts=", ".join(sorted(missing))))
    starts = sorted(years)
    needed = [following - timedelta(days=1) for following in starts[1:]]
    if book.journals and (not seen or max(seen) < book.journals[-1].date):
        needed.append(book.journals[-1].date)
    absent = [on for on in needed if on not in seen]
    if absent:
        raise ScanError(t("migration.err_export_tb_year_end", label=TRIAL_BALANCE.label,
                          dates=", ".join(steps.show(on) for on in absent)))
    steps.roll_up_trial_balances(book, list(years.values()))


def _aging(book: Book, tables: list[Table]) -> None:
    """Per-contact balances and each open invoice or bill's amount due, as of the report date."""
    for layout, party, side, sales in ((AR_AGING, "customer", "receivable", True),
                                       (AP_AGING, "vendor", "payable", False)):
        for tb in of(tables, layout):
            on = as_at(tb)
            steps.refuse_stale_aged(book, layout.label, on)
            owed: dict[str, Decimal] = defaultdict(lambda: ZERO)
            for row in tb.rows:
                contact = tb.value(row, party)
                if not contact:
                    continue
                home = money(tb.value(row, "open balance"), tb.name)
                owed[contact] = money_total((owed[contact], home if sales else -home))
                doc = find_document(book, sales, tb.value(row, "num"), contact,
                                    frozenset({"invoice" if sales else "bill"})) if tb.value(row, "num") else None
                if doc is not None:
                    foreign = tb.value(row, "foreign open balance")
                    doc.amount_due = abs(money(foreign, tb.name) if foreign and book.is_foreign(doc.currency) else home)
                    doc.paid = doc.total - doc.amount_due
            book.aged[side] = (on, dict(owed))


def _dates(tables: list[Table]) -> DateReader:
    samples = [tb.value(row, c) for layout in (JOURNAL, SALES, PURCHASES) for tb in of(tables, layout)
               for row in tb.rows for c in ("date", "due date")]
    return DateReader([s for s in samples if s])


def _is_zip(artifacts: ArtifactSet) -> bool:
    return len(artifacts) == 1 and artifacts[0].original_name.lower().endswith(".zip")


def _refuse_short(tables: list[Table], strangers: list[Stranger]) -> None:
    """Refuse a zip short of a report the import needs, naming each and why a member that
    might have been it could not be read; a report exported twice is refused naming both."""
    have = {tb.layout.kind for tb in tables}
    missing = [layout.label for layout in _required(tables) if layout.kind not in have]
    if missing:
        reasons = [s.reason for s in strangers if s.reason]
        raise ScanError(" ".join([t("migration.err_qbo_zip_missing", reports=", ".join(missing)), *reasons]))
    seen: dict[str, str] = {}
    for tb in tables:
        if not tb.layout.many and tb.layout.kind in seen:
            raise ScanError(t("migration.err_export_twice", label=tb.layout.label, files=f"{seen[tb.layout.kind]}, {tb.name}"))
        seen[tb.layout.kind] = tb.name


def read_qbo(artifacts: ArtifactSet, currency: str | None) -> Book:
    """The export's books in the currency chosen for them; before one is chosen, in the one the
    export suggests (steps.suggested_base)."""
    if not _is_zip(artifacts):
        raise ScanError(t(LOOSE))
    tables, strangers = read_set(artifacts, LAYOUTS)
    _refuse_short(tables, strangers)
    read_date = _dates(tables)
    book = Book(SOURCE_SYSTEM, unstated_balance="migration.err_export_balance_unstated")
    _accounts(book, tables)
    account = _Accounts(book)
    _contacts(book, tables)
    items = _items(book, tables)
    _journal(book, tables, read_date, account)
    book.base = currency or steps.suggested_base(book)
    for j in book.journals:
        j.currency = j.currency or book.base
        for ln in j.lines:
            ln.currency = ln.currency or j.currency
    _documents(book, tables, read_date, account, items)
    for doc in book.documents.values():
        doc.currency = doc.currency or book.base
    _applied(book, tables, read_date)
    steps.bank_currencies(book)
    _trial_balances(book, tables, account)
    _aging(book, tables)
    steps.roles_from_ledger(book)
    steps.tax_rates(book, "migration.err_qbo_tax_account")
    book.company_name = company_name(tables)
    book.object_counts.update({"Account": len(book.accounts), "Contact": len(book.contacts), "Item": len(book.items),
                               "Invoice or bill": len(book.documents), "Journal": len(book.journals)})
    return book


def matches(artifacts: ArtifactSet) -> bool:
    """Whether the upload is a QuickBooks Online Export data zip: a member laid out as the
    journal, the account list, a line detail report or a trial balance. A QuickBooks Online
    report uploaded on its own is refused with where the zip comes from."""
    if not _is_zip(artifacts):
        if read_set(artifacts, _LOOSE_LAYOUTS)[0]:
            raise SourceRevisionError(t(LOOSE))
        return False
    tables, _ = read_set(artifacts, LAYOUTS)
    return any(tb.layout in (JOURNAL, ACCOUNTS, SALES, PURCHASES, TRIAL_BALANCE) for tb in tables)
