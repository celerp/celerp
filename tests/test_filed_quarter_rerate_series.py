"""A credit note an earlier release posted at its own rate (1.3) and the legacy settlement later
brings to its invoice's rate (1.1): over the series of quarterly returns the document is listed
once, at the base the standard gives it, whether or not a quarter was filed in between.

Invoice 100 EUR at 1.1 less its credit note's 40 EUR at the invoice's rate: 110.00 - 44.00 = 66.00
of base. The tax is what the output tax account holds: 13.20 less the note's 4.80 EUR at the rate
its entry posted at (6.96 at 1.3; 7.92 once a restore issues it again at 1.1), as the rate true-up
moves only the receivable against exchange gain or loss. With nothing filed, the one quarter lists exactly that. With
the issue quarter filed before the settlement, the filed figures stay as filed (the note at 1.3,
52.00), nothing new is dated inside the filed quarter, and the open quarter lists what the filed
one could not take: the filed and the open quarter add up to the same base and tax.
"""
from __future__ import annotations

import pytest

from l10n_compliance_support import zz_modules  # noqa: F401

_RTYPE, _BOX = "2550Q", "31A"
_BASE = 66.0  # 100 * 1.1 - 40 * 1.1
_AT_OWN, _AT_INVOICE = 6.96, 7.92  # the tax account: 13.20 less the note's 4.80 EUR at 1.3, or at 1.1


async def _note(client, session, auth, c, on: str, own_rate: float) -> tuple[str, str]:
    """An EUR invoice of 100 at 1.1 and its credit note of 40 an earlier release posted at ``own_rate``."""
    from celerp.services import auto_je
    from tax_money_support import doc, finalized, line
    from test_cost_restatement import _state
    from test_legacy_credit_note_edges import _raw

    inv = await finalized(client, auth, await doc(client, auth, "invoice", [line(100.0, c["vat"])], issue_date=on,
                                                  currency="EUR", conversion_rate=1.1))
    cn = await doc(client, auth, "credit_note", [line(40.0, c["vat"])], issue_date=on, original_doc_id=inv["id"],
                   currency="EUR", conversion_rate=1.1)
    if own_rate != 1.1:
        await _raw(session, auth, cn, "doc.updated", {"fields_changed": {"conversion_rate": {"old": 1.1, "new": own_rate}}})
    st = await _state(session, auth, cn)
    await auto_je.create_for_credit_note_finalized(session, company_id=auth["company_id"], user_id=auth["user_id"],
                                                   doc_id=cn, doc={**st, "status": "final"}, base_currency="USD")
    await session.commit()
    await _raw(session, auth, cn, "doc.finalized")
    return inv["id"], cn


async def _settle(session, auth, cn: str, inv: str) -> None:
    from celerp_docs import legacy_credit_notes as L
    from test_cost_restatement import _state

    await L._post(session, auth["company_id"], cn, await _state(session, auth, cn), await _state(session, auth, inv), "s")
    await session.commit()


async def _entries_in(session, auth, docs: tuple[str, ...], start: str, end: str) -> set:
    """Every journal entry row of ``docs`` dated inside [start, end], read from the stored entries."""
    from sqlalchemy import select

    from celerp.models.projections import Projection
    from celerp.services.ledger_rows import entry_rows

    rows = (await session.execute(select(Projection).where(
        Projection.company_id == auth["company_id"], Projection.entity_type == "journal_entry"))).scalars().all()
    return {(rid, d) for r in rows if any(r.entity_id.startswith(f"je:auto:{x}:") for x in docs)
            for rid, _, d in entry_rows(r.entity_id, r.state or {}) if start <= d <= end}


def _box(ret: dict) -> tuple[float, float]:
    row = next(b for b in ret["boxes"] if b["box"] == _BOX)
    return row["base"], row["tax"]


# row: (the credit note's own rate, the step after the issue quarter, invoice back in draft first,
# the tax the output tax account holds for the pair: a restore issues the note again at 1.1)
_ROWS = {
    "control-same-rate": (1.1, "settle", False, _AT_INVOICE),
    "rerate": (1.3, "settle", False, _AT_OWN),
    "rerate-void-restore": (1.3, "settle-restore", False, _AT_INVOICE),
    "rerate-at-invoice-finalize": (1.3, "finalize", True, _AT_OWN),
}


@pytest.mark.parametrize("row", list(_ROWS))
@pytest.mark.parametrize("filed", [False, True], ids=["open", "filed"])
async def test_a_rerated_credit_note_adds_up_over_the_quarters(client, session, zz_modules, row, filed):
    from tax_money_support import ok, patch_doc, post
    from test_cost_restatement import _state
    from test_legacy_credit_note_edges import _back_to_draft, _raw
    from test_l10n_tax_returns import _file, _ph, _prepare, _quarter, _return, day, period

    auth, c = await _ph(client, session)
    own_rate, step, draft, tax = _ROWS[row]
    on = day(-1, 10) if filed else day(0, 0)
    old, now = period("zzPH"), period("zzPH", 0)
    _, s, e, _ = _quarter(-1)
    inv, cn = await _note(client, session, auth, c, on, own_rate)
    if draft:
        st, note = await _state(session, auth, inv), await _state(session, auth, cn)
        await _raw(session, auth, inv, "doc.updated",
                   {"fields_changed": {"amount_outstanding": {"old": st["amount_outstanding"],
                                                              "new": st["amount_outstanding"] - note["total"]}}},
                   source_credit_note=cn)
        await _back_to_draft(session, auth, inv)
    stored = None
    if filed:
        prepared = await _prepare(client, auth, _RTYPE, old)
        ok(await _file(client, auth, _RTYPE, old, prepared["digest"]))
        session.expire_all()
        stored = await _return(client, auth, _RTYPE, old)
        before = await _entries_in(session, auth, (inv, cn), s.isoformat(), e.isoformat())
    if step == "finalize":
        ok(await patch_doc(client, auth, inv, "issue_date", day(0, 0)))
        ok(await post(client, auth, f"/docs/{inv}/finalize"))
    else:
        await _settle(session, auth, cn, inv)
    if step == "settle-restore":
        ok(await post(client, auth, f"/docs/{cn}/void", {"reason": "error"}))
        ok(await post(client, auth, f"/docs/{cn}/unvoid", {}))
    session.expire_all()
    current = await _prepare(client, auth, _RTYPE, now)
    if not filed:
        assert _box(current) == (_BASE, tax), current["boxes"]
        return
    # The filed quarter stands as it was filed, read back as stored and prepared again.
    again, reread = await _prepare(client, auth, _RTYPE, old), await _return(client, auth, _RTYPE, old)
    assert (reread["digest"], reread["boxes"]) == (stored["digest"], stored["boxes"]), "the filed return moved"
    assert (again["digest"], again["boxes"]) == (stored["digest"], stored["boxes"]), "the filed quarter re-prepares otherwise"
    # The lock refuses any entry inside the filed quarter: none was added there.
    assert await _entries_in(session, auth, (inv, cn), s.isoformat(), e.isoformat()) == before
    # Listed once over the series: the filed and the open quarter add up to the document's base and tax.
    (fb, ft), (nb, nt) = _box(stored), _box(current)
    assert (round(fb + nb, 2), round(ft + nt, 2)) == (_BASE, tax), (stored["boxes"], current["boxes"])
