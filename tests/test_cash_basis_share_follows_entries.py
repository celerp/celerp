"""A cash-basis tax is listed in each return period by the share of it the document's entries made
due there, its base with it, whatever the document's history and wherever the period lock falls;
a cash-basis code that put nothing pending (0%) is listed where the document's own entries post,
like an accrual line; a locked period keeps its figures.

Grid: operation sequence (issue, void, restore, credit) x the position of the lock (before each
operation; an operation after the lock is dated in the open quarter) x the line (a rated
cash-basis line, a 0% cash-basis line, both beside an accrual line) x payment (none, half the
document paid in the open quarter when it stands issued and uncredited) on zzES, the pack with a
cash-basis cut-off (one without refuses a cash-basis code), locked by the period lock. Oracle, read from the journal: in each quarter the
rated cash-basis rows list the tax the entries moved on the output tax role for that code and the
base that tax is due on at its rate, the rest of the rows list the remaining output tax and the
income the documents' entries moved for their other lines; over both quarters the rated
cash-basis base is what was paid of it; the locked quarter's figures and digest are the ones it
had when it was locked."""
from __future__ import annotations

from decimal import Decimal

import pytest
from celerp.services.journal_accounts import BALANCE_SHEET_TYPES, chart_access
from celerp.services.ledger_rows import journal_rows
from l10n_compliance_support import zz_modules  # noqa: F401
from l10n_b_support import zz_company
from tax_money_support import code, codes, line, ok, pay, post
from test_l10n_tax_returns import _issued, _prepare, _return, day, end, period

_SEQUENCES = {
    "issue": ("issue",),
    "void": ("issue", "void"),
    "restore": ("issue", "void", "restore"),
    "void-again": ("issue", "void", "restore", "void"),
    "credit": ("issue", "credit"),
    "restore-credit": ("issue", "void", "restore", "credit"),
}
_CELLS = [(name, lock) for name, ops in _SEQUENCES.items() for lock in range(len(ops))]
_RATE = Decimal("0.21")
# Each line's code and price: "cash" the rated cash-basis code, "cash0" the 0% cash-basis code,
# "accrual" a rated code without cash basis.
_LINES = {"cash": [("cash", 1000.0)], "cash0": [("cash0", 400.0)],
          "mixed": [("cash", 1000.0), ("accrual", 200.0), ("cash0", 400.0)]}
_TAG = "es_303_03"


async def _company(client, session) -> tuple[dict, dict]:
    auth = await zz_company(client, session, "zzES", "EUR")
    made = await codes(client, auth, [code("Cash 21", 21, "sales", cash_basis=True, report_tags=[_TAG]),
                                      code("Cash 0", 0, "sales", "zero", cash_basis=True, report_tags=[_TAG]),
                                      code("Accrual 21", 21, "sales", report_tags=[_TAG])])
    return auth, {"cash": made["Cash 21"]["id"], "cash0": made["Cash 0"]["id"], "accrual": made["Accrual 21"]["id"]}


def _own(entity: str, entry: dict, doc_id: str) -> bool:
    return str(entry.get("record_id") or "") == doc_id or entity.startswith(f"je:auto:{doc_id}:")


async def _expected(session, auth, ret: dict, docs: dict[str, dict], cash_code: str) -> dict:
    """From the journal of the return's period: the output tax the documents' entries made due for
    the rated cash-basis code, the rest of their output tax, and the income they moved for the
    lines not on that code (each document's income share by its own entries, times those lines)."""
    session.expire_all()
    types = {row["code"]: row["account_type"] for row in await chart_access().list_accounts(session, auth["company_id"])}
    cash_tax = other_tax = other_base = Decimal(0)
    rows = await journal_rows(session, auth["company_id"], days=(ret["start"], ret["end"]))
    for doc_id, spec in docs.items():
        income = Decimal(0)
        for entity, entry, _ in rows:
            if not _own(entity, entry, doc_id):
                continue
            for e in entry.get("entries") or []:
                net = Decimal(str(e.get("credit") or 0)) - Decimal(str(e.get("debit") or 0))
                kind = types.get(e.get("account"))
                if "tax_output" in (e.get("account_roles") or []):
                    if e.get("tax_code") == cash_code:
                        cash_tax += net
                    else:
                        other_tax += net
                elif kind is not None and kind not in BALANCE_SHEET_TYPES:
                    income += net
        whole = Decimal(str(spec["net"]))
        if whole:
            other_base += income * Decimal(str(spec["net"] - spec["cash_net"])) / whole
    q = Decimal("0.01")
    return {"cash_tax": cash_tax.quantize(q), "cash_base": (cash_tax / _RATE).quantize(q),
            "other_tax": other_tax.quantize(q), "other_base": other_base.quantize(q)}


async def _listed(client, auth, rtype: str, ret: dict, docs: dict[str, dict]) -> dict:
    """The rows the return's boxes list for the documents (each line once, in the first box that
    lists it), split into the rated cash-basis line's and the rest."""
    out = dict.fromkeys(("cash_tax", "cash_base", "other_tax", "other_base"), Decimal(0))
    seen: set = set()
    for b in ret["boxes"]:
        for r in (await _return(client, auth, rtype, ret["period"], box=b["box"]))["lines"]:
            spec, key = docs.get(r["doc_id"]), (r["doc_id"], r["line_index"])
            if spec is None or key in seen:
                continue
            seen.add(key)
            part = "cash" if r["line_index"] in spec["cash_index"] else "other"
            out[f"{part}_tax"] += Decimal(str(r["tax"]))
            out[f"{part}_base"] += Decimal(str(r["base"]))
    return {k: v.quantize(Decimal("0.01")) for k, v in out.items()}


def _figures(ret: dict) -> tuple:
    return ret["digest"], [(b["box"], b["base"], b["tax"]) for b in ret["boxes"]]


@pytest.mark.parametrize("paid", ["unpaid", "half-paid"])
@pytest.mark.parametrize("kind", list(_LINES))
@pytest.mark.parametrize("sequence,lock", _CELLS, ids=[f"{s}-lock{n}" for s, n in _CELLS])
async def test_a_cash_basis_share_is_listed_where_the_entries_made_it_due(client, session, zz_modules,
                                                                         sequence, lock, kind, paid):
    rtype = "303"
    auth, c = await _company(client, session)
    before, now = period("zzES"), period("zzES", 0)
    lines = [line(price, c[code_]) for code_, price in _LINES[kind]]
    spec = {"net": sum(p for _, p in _LINES[kind]),
            "cash_net": sum(p for k, p in _LINES[kind] if k == "cash"),
            "cash_index": {n for n, (k, _) in enumerate(_LINES[kind]) if k == "cash"}}
    docs: dict[str, dict] = {}
    invoice, locked, standing, credited = None, None, False, False
    for n, op in enumerate(_SEQUENCES[sequence]):
        if n == lock:
            locked = await _prepare(client, auth, rtype, before)
            ok(await client.post("/accounting/period-lock", headers=auth["headers"], json={"lock_date": end(-1)}))
        if op == "issue":
            invoice = await _issued(client, auth, "invoice", lines, day(-1, 10) if lock > n else day(0, 0))
            docs[invoice["id"]], standing = spec, True
        elif op == "void":
            ok(await post(client, auth, f"/docs/{invoice['id']}/void", {"reason": "error"}))
            standing = False
        elif op == "restore":
            ok(await post(client, auth, f"/docs/{invoice['id']}/unvoid", {}))
            standing = True
        else:
            note = await _issued(client, auth, "credit_note", lines, day(-1, 20) if lock > n else day(0, 0),
                                 original_doc_id=invoice["id"])
            docs[note["id"]], credited = {**spec, "net": -spec["net"], "cash_net": -spec["cash_net"]}, True
    share = Decimal(0)
    if paid == "half-paid" and standing and not credited:
        total = ok(await client.get(f"/docs/{invoice['id']}", headers=auth["headers"]))["total"]
        ok(await pay(client, auth, invoice["id"], round(total / 2, 2), date=day(0, 1)))
        share = Decimal("0.5")
    old, new = await _prepare(client, auth, rtype, before), await _prepare(client, auth, rtype, now)
    assert _figures(old) == _figures(locked), "the locked quarter's figures moved after its lock"
    cash_base = Decimal(0)
    for ret in (old, new):
        listed = await _listed(client, auth, rtype, ret, docs)
        expected = await _expected(session, auth, ret, docs, c["cash"])
        assert abs(listed["cash_base"] - expected["cash_base"]) <= Decimal("0.01"), (ret["period"], listed, expected)
        assert {k: listed[k] for k in ("cash_tax", "other_tax", "other_base")} == {
            k: expected[k] for k in ("cash_tax", "other_tax", "other_base")}, (ret["period"], listed, expected)
        cash_base += listed["cash_base"]
    assert abs(cash_base - Decimal(str(spec["cash_net"])) * share) <= Decimal("0.02"), cash_base
