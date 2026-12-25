# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""A QuickBooks Desktop company file (.QBW), or a QuickBooks backup of it (.QBB), read through
openqbw into a Book.

The reader takes the chart, customers, vendors, items and every posting line of every table of
transaction lines (the audit trail's copies aside), one journal per transaction. The file holds
the company's whole history, and states each account's balance over all of it: the books are
read only when every transaction nets to zero and every account's postings come to that
balance, so a record that was missed or misread is refused by name, never imported silently.
"""

from __future__ import annotations

import tempfile
import warnings
from collections import defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

import openqbw

from celerp.importers import tabular
from celerp.importers.adapters.base import Artifact, ScanError
from celerp.importers.adapters.exports.book import Account, Book, Contact, GLJournal, GLLine, Item
from celerp.importers.adapters.exports.files import money
from celerp.importers.adapters.exports.ledger import GENERAL_JOURNAL
from celerp.importers.adapters.qbd import qbb
from celerp.services.money import money_display, money_total
from ui.i18n import t

SOURCE_SYSTEM = "qbd"
SOURCE_NAME = "QuickBooks Desktop"
DAMAGED = "migration.err_qbd_damaged"
# A company file names itself at its superblock.
SUPERBLOCK_AT, SUPERBLOCK_MAGIC = 20, (0xDA7ABA5E).to_bytes(4, "little")

# Coverage label of the transactions that post nothing (estimates, purchase and sales orders).
NON_POSTING = "Non-posting transaction"

ACCOUNTS, BALANCES = "abmc_account_user", "abmc_account_internal"
CUSTOMERS, VENDORS, ITEMS = "abmc_customer_user", "abmc_vendor_user", "abmc_item_user"
LINES, HEADERS, AUDIT = "_lineitem", "_header", "abmc_audit_lineitem"
# A transaction table's stem -> the name QuickBooks gives that kind of transaction; its inventory
# lines share it. Any other table is named by its stem.
RECORD_TYPES = {
    "bill": "Bill", "bill_ccard": "Bill Pmt -CCard", "bill_check": "Bill Pmt -Check", "check": "Check",
    "credit_cardcharge": "Credit Card Charge", "credit_memo": "Credit Memo", "customer_refund": "Refund",
    "deposit": "Deposit", "estimate": "Estimate", "general_journal": "General Journal",
    "inventory_adjust": "Inventory Adjust", "inventory_transfer": "Inventory Transfer", "invoice": "Invoice",
    "item_assembly": "Build Assembly", "purchase_order": "Purchase Order", "received_payment": "Payment",
    "sale_receipt": "Sales Receipt", "sales_receipt": "Sales Receipt", "sales_order": "Sales Order",
    "statement_charge": "Statement Charge", "transfer": "Transfer", "es_liability_adjust": "Liability Adjustment",
    "es_liability_payment": "Liability Check", "es_paycheck": "Paycheck",
}
RETAINED_EARNINGS = 8  # abmc_account_internal.special_type
NOT_POSTING = 15       # abmc_account_user.type of a non-posting account, which the books do not carry
# abmc_account_user.type -> (account type, control)
ACCOUNT_TYPES = {
    0: ("asset", "bank"), 1: ("asset", "receivable"), 2: ("asset", None), 3: ("asset", None), 4: ("asset", None),
    5: ("liability", "payable"), 6: ("liability", None), 7: ("liability", None), 8: ("liability", None),
    9: ("equity", None), 10: ("revenue", None), 11: ("cogs", None), 12: ("expense", None), 13: ("revenue", None),
    14: ("expense", None),
}

Rows = list[dict]


def record_type(table: str) -> str:
    """The kind of record a table holds, as QuickBooks names it."""
    stem = table.removeprefix("abmc_").removesuffix(LINES).removesuffix(HEADERS).removesuffix("_user")
    stem = stem.removesuffix("_inventory")
    return RECORD_TYPES.get(stem) or stem.replace("_", " ").capitalize()


UNREAD_PAGES = "migration.qbd_unread_pages_label"


@dataclass
class QbdBook(Book):
    # table -> records openqbw could not read from it
    rejected: dict[str, int] = field(default_factory=dict)
    # row pages of the file that did not decode: the records they hold, of any table, are not read
    unread_pages: int = 0
    # labels of carried accounts whose balance the file does not state: never read as zero
    unstated: list[str] = field(default_factory=list)

    def unread_history(self) -> dict[str, int | None]:
        """The row pages that did not decode, as well as what the base class names."""
        pages = {UNREAD_PAGES: self.unread_pages} if self.unread_pages else {}
        return super().unread_history() | pages


def matches(artifact: Artifact) -> bool:
    """Whether the file is a company file (.qbw named at its superblock) or a backup (.qbb laid
    out as a compound file)."""
    name = artifact.original_name.lower()
    with open(artifact.path, "rb") as file:
        head = file.read(SUPERBLOCK_AT + len(SUPERBLOCK_MAGIC))
    if name.endswith(".qbw"):
        return head[SUPERBLOCK_AT:] == SUPERBLOCK_MAGIC
    return name.endswith(".qbb") and head.startswith(qbb.SIGNATURE)


def read_qbd(artifact: Artifact, currency: str | None) -> QbdBook:
    """The company's books in `currency` ("" until one is chosen: the file names none Celerp can
    rely on), named as its file is: QuickBooks names a company file after the company. A backup
    is unpacked to its company file first. The read's one Holding is charged the backup before it
    is unpacked, what the unpacking keeps beside it as it keeps it, and the company file before
    openqbw opens it."""
    path = Path(artifact.path)
    holding = tabular.Holding(0, ScanError(t("migration.err_file_too_large")))
    with tempfile.TemporaryDirectory() as scratch:
        if artifact.original_name.lower().endswith(".qbb"):
            holding.hold(path.stat().st_size)  # unpack holds the backup whole
            company = Path(scratch) / "Company.QBW"
            qbb.unpack(path, company, holding)
            path = company
        # openqbw holds the company file's decoded pages, about the file's own size, for the read.
        holding.hold(path.stat().st_size)
        with _refusing():
            reader = openqbw.open_book(str(path), lenient=True)
        return _Reader(reader, holding, Path(artifact.original_name).stem, currency or "").read()


@contextmanager
def _refusing() -> Iterator[None]:
    """Every call into openqbw passes here: its own refusal is shown with its reason, and anything
    else it raises but running out of memory, a Rust panic included (pyo3's PanicException, a BaseException matched by its
    name), refuses the file as a damaged QuickBooks Desktop file."""
    try:
        yield
    except openqbw.OpenQBWError as exc:
        raise ScanError(str(exc)) from exc
    except MemoryError:  # the server ran short of memory: nothing says the file is damaged
        raise
    except Exception as exc:
        raise ScanError(t(DAMAGED, source=SOURCE_NAME)) from exc
    except BaseException as exc:
        if type(exc).__name__ != "PanicException":
            raise
        raise ScanError(t(DAMAGED, source=SOURCE_NAME)) from exc


def _decoded(rows: Iterator[dict]) -> Iterator[dict]:
    """Each row openqbw decodes, as it decodes it, its failures refused as every openqbw call's."""
    while True:
        with _refusing():
            row = next(rows, None)
        if row is None:
            return
        yield row


def _named(rows: Rows, key: str) -> dict[int, str]:
    """Each row's name under its parents' ("Utilities:Water"), by its id."""
    by_id = {r[key]: r for r in rows}
    names: dict[int, str] = {}

    def name(row_id: int, seen: frozenset[int] = frozenset()) -> str:
        if row_id not in names:
            row = by_id[row_id]
            parent = row.get("parent_id")
            names[row_id] = (f"{name(parent, seen | {row_id})}:{row['name']}"
                             if parent in by_id and parent not in seen | {row_id} else row["name"])
        return names[row_id]

    return {row_id: name(row_id) for row_id in by_id}


def _superseded(lines: list[tuple[str, dict]]) -> set[tuple[int, int]]:
    """The (transaction, target) of each line an edit replaced. A transaction links its lines in
    order (next_target_id) from its source line; an edit leaves the earlier lines in the file,
    still linked to one another but not reached from the source line. Lines are set aside only
    while the transaction has a source line and every link finds its line: otherwise lines are
    missing, not superseded."""
    by_transaction: dict[int, list[dict]] = defaultdict(list)
    for _, r in lines:
        if "transaction_id" in r:
            by_transaction[r["transaction_id"]].append(r)
    superseded: set[tuple[int, int]] = set()
    for transaction_id, rows in by_transaction.items():
        nxt = {r["target_id"]: r.get("next_target_id") for r in rows if "target_id" in r}
        links = set(nxt.values()) - {None, 0}
        reached = {r["target_id"] for r in rows if "target_id" in r and r.get("is_source_bool") == 1}
        if not links or not reached or not links <= nxt.keys():
            continue
        todo = list(reached)
        while todo:
            target = nxt[todo.pop()]
            if target and target not in reached:
                reached.add(target)
                todo.append(target)
        superseded |= {(transaction_id, t) for t in nxt.keys() - reached}
    return superseded


class _Reader:
    def __init__(self, reader, holding: tabular.Holding, company: str, currency: str) -> None:
        self.reader = reader
        self.holding = holding
        with _refusing():
            self.tables, unread = reader.tables, len(reader.unresolved_pages)
        self.book = QbdBook(SOURCE_SYSTEM, company_name=company, base=currency, unread_pages=unread,
                            unstated_balance="migration.err_qbd_balance_unstated")
        self.codes: dict[int, str] = {}          # account id -> code, for the accounts the books carry
        self.labels: dict[int, str] = {}         # account id -> how a refusal names it
        self.listed: dict[int, str] = {}         # account id -> name, for every account the chart lists
        self.customers: dict[int, str] = {}
        self.vendors: dict[int, str] = {}

    def rows(self, table: str) -> Rows:
        """The table's rows, each charged to the read's budget as openqbw decodes it (one row page
        at a time), so a table larger than the budget is refused part way, never held whole."""
        kept: Rows = []
        with warnings.catch_warnings():
            # openqbw also warns of what a lenient read skipped; the rows carry the same facts.
            warnings.simplefilter("ignore", openqbw.OpenQBWWarning)
            with _refusing():
                rows = self.reader.rows(table)
            for row in _decoded(rows):
                self.holding.charge(row)
                # QuickBooks deletes only a record nothing posts to, and keeps its row (with no
                # name, and an account's balance as it was): the books carry no deleted record.
                if not row.get("is_deleted_bool"):
                    kept.append(row)
        if rows.rejected:
            self.book.rejected[table] = len(rows.rejected)
        return kept

    def read(self) -> QbdBook:
        book = self.book
        ending = self.read_chart()
        self.read_lists()
        self.read_journals()
        self.check(ending)
        if book.journals:
            book.trial_balances[max(j.date for j in book.journals)] = {
                code: None if (balance := ending[account_id]) is None else -balance
                for account_id, code in self.codes.items()}
        book.object_counts.update({"Account": len(book.accounts), "Contact": len(book.contacts),
                                   "Item": len(book.items), "Journal": len(book.journals)})
        return book

    def read_chart(self) -> dict[int, Decimal | None]:
        """The chart, and each carried account's balance over all its postings as the file states
        it (credit positive), or None where the file states none."""
        accounts = self.rows(ACCOUNTS)
        internal = {r["account_id"]: r for r in self.rows(BALANCES)}
        self.listed = _named(accounts, "account_id")
        numbers = defaultdict(int)
        for r in accounts:
            if r.get("account_num"):
                numbers[r["account_num"]] += 1
        ending: dict[int, Decimal | None] = {}
        for r in accounts:
            account_id, name, num = r["account_id"], self.listed[r["account_id"]], r.get("account_num")
            label = f"{num} {name}" if num else name
            if r["type"] == NOT_POSTING:
                continue
            if r["type"] not in ACCOUNT_TYPES:
                raise ScanError(t("migration.err_export_account_type", account=label, type=str(r["type"])))
            kind, control = ACCOUNT_TYPES[r["type"]]
            extra = internal.get(account_id, {})
            if extra.get("special_type") == RETAINED_EARNINGS:
                control = "retained_earnings"
            code = num if num and numbers[num] == 1 else name
            if code in self.book.accounts:
                code = f"{code} ({account_id})"
            self.book.accounts[code] = Account(code, name, kind, control,
                                               active=not r.get("is_hidden_bool"))
            self.codes[account_id], self.labels[account_id] = code, label
            balance = extra.get("ending_balance_amt")
            ending[account_id] = None if balance is None else money(str(balance), label)
            if balance is None:
                self.book.unstated.append(label)
        return ending

    def read_lists(self) -> None:
        book = self.book
        for table, key, role, names in ((CUSTOMERS, "customer_id", "customer", self.customers),
                                        (VENDORS, "vendor_id", "supplier", self.vendors)):
            names.update(_named(self.rows(table), key))
            for name in names.values():
                book.contacts.setdefault(name, Contact(name)).roles.add(role)
        items = {r["item_id"]: r for r in self.rows(ITEMS)}
        for item_id, code in _named(items.values(), "item_id").items():
            r = items[item_id]
            price = r.get("sales_price_amt")
            book.items[code] = Item(code, r["name"], r.get("description") or None,
                                    None if price is None else money(str(price), code))

    def read_journals(self) -> None:
        """One journal per transaction, from every table of transaction lines, in date order."""
        book = self.book
        receivable, payable = book.controlled("receivable"), book.controlled("payable")
        journals: dict[int, GLJournal] = {}
        non_posting: set[int] = set()
        lines = [(table, r) for table in self.tables if table.endswith(LINES) and table != AUDIT
                 for r in self.rows(table)]
        superseded = _superseded(lines)
        # A memorized transaction is a saved template; only its header says so.
        posting = {table.removesuffix(LINES) + HEADERS for table, _ in lines}
        memorized = {r["transaction_id"] for table in sorted(posting & set(self.tables))
                     for r in self.rows(table) if r.get("is_memorized_transaction_bool")}
        lines = [(table, r) for table, r in lines if (r.get("transaction_id"), r.get("target_id")) not in superseded]
        # An inventory posting names only the line it values (its target); that line gives its transaction.
        targets = {r["target_id"]: (table, r) for table, r in lines
                   if "transaction_id" in r and r.get("target_id") is not None}
        for table, r in lines:
            if "transaction_id" not in r:
                if r.get("target_id") not in targets:
                    self.book.rejected[table] = self.book.rejected.get(table, 0) + 1
                    continue
                table, line = targets[r["target_id"]]
                r = {**r, "transaction_id": line["transaction_id"], "doc_num": line.get("doc_num"),
                     "transaction_date": line["transaction_date"]}
            source = record_type(table)
            transaction_id, number = r["transaction_id"], r.get("doc_num") or str(r["transaction_id"])
            if r.get("is_no_post_bool") or transaction_id in memorized:
                non_posting.add(transaction_id)
                continue
            if r.get("amount_amt") is None or r.get("account_id") is None:
                continue  # a subtotal line names no account and posts nothing
            amount = money(str(r["amount_amt"]), f"{number} ({r['transaction_date']})")
            if not amount:
                continue
            account_id = r["account_id"]
            if account_id not in self.codes:
                raise ScanError(t("migration.err_qbd_unknown_account",
                                  transaction=f"{number} ({r['transaction_date']})",
                                  account=self.listed.get(account_id) or str(account_id)))
            code = self.codes[account_id]
            j = journals.get(transaction_id)
            if j is None:
                j = journals[transaction_id] = GLJournal(f"J:{transaction_id}", number, r["transaction_date"],
                                                         source, GENERAL_JOURNAL, "", "", "", book.base, [])
            contact = (self.customers.get(r.get("customer_id")) if code in receivable
                       else self.vendors.get(r.get("vendor_id")) if code in payable else None)
            j.lines.append(GLLine(code, -amount, None, r.get("memo") or "", contact=contact,
                                  currency=book.base))
        book.skipped[NON_POSTING] += len(non_posting - journals.keys())
        if not book.skipped[NON_POSTING]:
            del book.skipped[NON_POSTING]
        book.journals = [j for _, j in sorted(journals.items(), key=lambda kv: (kv[1].date, kv[0]))]

    def check(self, ending: dict[int, Decimal | None]) -> None:
        """Refuses the books unless every transaction nets to zero and every account's postings
        come to the balance the file states for it. An account with no stated balance is not
        compared here: the coverage blocks it and its checks fail without the source's figure."""
        unbalanced = [(j, total) for j in self.book.journals if (total := money_total(ln.amount for ln in j.lines))]
        if unbalanced:
            raise ScanError(t("migration.err_qbd_unbalanced", transactions="; ".join(
                f"{j.number} ({j.date.isoformat()}, {money_display(abs(total), self.book.base)})" for j, total in unbalanced)))
        posted: dict[str, Decimal] = defaultdict(Decimal)
        for j in self.book.journals:
            for ln in j.lines:
                posted[ln.account] = money_total((posted[ln.account], ln.amount))
        missed = [(self.labels[account_id], posted[code], -balance)
                  for account_id, code in self.codes.items()
                  if (balance := ending[account_id]) is not None and posted[code] != -balance]
        if missed:
            raise ScanError(t("migration.err_qbd_balance_mismatch", accounts="; ".join(
                f"{label} (posted {money_display(p + 0, self.book.base)}, QuickBooks {money_display(e + 0, self.book.base)})" for label, p, e in missed)))
