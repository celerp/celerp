"""A line's base, taxed or not, is listed in the one return period its document's entries post
in, and a period whose books are locked keeps its figures whatever is done to the document
afterwards.

Grid: operation sequence (issue, void, restore, credit) x the position of the lock (before each
operation; an operation after the lock is dated in the open quarter, as a locked date is refused)
x the line (taxed, exempt, tax that rounds to nothing, all three) x zzPH (the lock is a
filing) and zzES (the lock is the period lock). Oracle: in each of the two quarters, the bases
the boxes list equal what the document's entries moved on income accounts there, the tax they
list what those entries moved on the output tax role, and the locked quarter's figures and
digest are the ones it had when it was locked."""
from __future__ import annotations

import pytest
from celerp.services.journal_accounts import BALANCE_SHEET_TYPES, chart_access
from celerp.services.ledger_rows import journal_rows
from l10n_compliance_support import zz_modules  # noqa: F401
from tax_money_support import code, codes, line, ok, post
from l10n_b_support import zz_company
from test_l10n_tax_returns import _file, _issued, _ph, _prepare, end, period, day

_SEQUENCES = {
    "issue": ("issue",),
    "void": ("issue", "void"),
    "restore": ("issue", "void", "restore"),
    "void-again": ("issue", "void", "restore", "void"),
    "credit": ("issue", "credit"),
    "restore-credit": ("issue", "void", "restore", "credit"),
}
_CELLS = [(name, lock) for name, ops in _SEQUENCES.items() for lock in range(len(ops))]
# The price of each line and the code it takes; "zero" is a taxed code whose tax rounds to 0.00.
_LINES = {"taxed": [("taxed", 100.0)], "exempt": [("exempt", 50.0)], "zero": [("taxed", 0.02)],
          "mixed": [("taxed", 100.0), ("exempt", 50.0), ("taxed", 0.02)]}
_RTYPE = {"zzPH": "2550Q", "zzES": "303"}


@pytest.fixture
def es_exempt_box(monkeypatch):
    """zzES with a box for exempt sales, so an exempt line has somewhere to be listed."""
    from celerp_l10n_zzes.compliance import Modelo303 as cls

    orig = cls.boxes
    monkeypatch.setattr(cls, "boxes", staticmethod(
        lambda rt: [*orig(rt), {"box": "60", "label": "Exempt sales", "tags": ["es_303_60"]}]))


async def _company(client, session, country: str) -> tuple[dict, dict]:
    if country == "zzPH":
        auth, c = await _ph(client, session)
        return auth, {"taxed": c["vat"], "exempt": c["exempt"]}
    auth = await zz_company(client, session, "zzES", "EUR")
    sales = await codes(client, auth, [code("IVA 21", 21, "sales", report_tags=["es_303_03"]),
                                       code("Exento", 0, "sales", "exempt", report_tags=["es_303_60"])])
    return auth, {"taxed": sales["IVA 21"]["id"], "exempt": sales["Exento"]["id"]}


async def _moved(session, auth, ret: dict, doc_ids: set[str]) -> tuple[float, float]:
    """What the documents' own entries moved in the return's period: the base on income accounts
    and the tax on the output tax role, both as credits."""
    session.expire_all()
    types = {row["code"]: row["account_type"] for row in await chart_access().list_accounts(session, auth["company_id"])}
    base = tax = 0.0
    for entity, entry, _ in await journal_rows(session, auth["company_id"], days=(ret["start"], ret["end"])):
        if str(entry.get("record_id") or "") not in doc_ids and not any(entity.startswith(f"je:auto:{d}:") for d in doc_ids):
            continue
        for e in entry.get("entries") or []:
            net = float(e.get("debit") or 0) - float(e.get("credit") or 0)
            kind = types.get(e.get("account"))
            if "tax_output" in (e.get("account_roles") or []):
                tax -= net
            elif kind is not None and kind not in BALANCE_SHEET_TYPES:
                base -= net
    return round(base, 2), round(tax, 2)


def _listed(ret: dict) -> tuple[float, float]:
    return round(sum(b["base"] for b in ret["boxes"]), 2), round(sum(b["tax"] for b in ret["boxes"]), 2)


def _figures(ret: dict) -> tuple:
    return ret["digest"], [(b["box"], b["base"], b["tax"]) for b in ret["boxes"]]


@pytest.mark.parametrize("country", ["zzPH", "zzES"])
@pytest.mark.parametrize("kind", list(_LINES))
@pytest.mark.parametrize("sequence,lock", _CELLS, ids=[f"{s}-lock{n}" for s, n in _CELLS])
async def test_a_base_is_listed_where_its_entries_post(client, session, zz_modules, es_exempt_box,
                                                         sequence, lock, kind, country):
    auth, c = await _company(client, session, country)
    rtype, before, now = _RTYPE[country], period(country), period(country, 0)
    lines = [line(price, c[code_]) for code_, price in _LINES[kind]]
    doc_ids: set[str] = set()
    invoice, locked = None, None
    for n, op in enumerate(_SEQUENCES[sequence]):
        if n == lock:
            locked = await _prepare(client, auth, rtype, before)
            if country == "zzPH":
                ok(await _file(client, auth, rtype, before, locked["digest"]))
            else:
                ok(await client.post("/accounting/period-lock", headers=auth["headers"], json={"lock_date": end(-1)}))
        if op == "issue":
            invoice = await _issued(client, auth, "invoice", lines, day(-1, 10) if lock > n else day(0, 0))
            doc_ids.add(invoice["id"])
        elif op == "void":
            ok(await post(client, auth, f"/docs/{invoice['id']}/void", {"reason": "error"}))
        elif op == "restore":
            ok(await post(client, auth, f"/docs/{invoice['id']}/unvoid", {}))
        else:
            note = await _issued(client, auth, "credit_note", lines, day(-1, 20) if lock > n else day(0, 0),
                                 original_doc_id=invoice["id"])
            doc_ids.add(note["id"])
    old, new = await _prepare(client, auth, rtype, before), await _prepare(client, auth, rtype, now)
    assert _figures(old) == _figures(locked), "the locked quarter's figures moved after its lock"
    for ret in (old, new):
        assert _listed(ret) == await _moved(session, auth, ret, doc_ids), ret["period"]
