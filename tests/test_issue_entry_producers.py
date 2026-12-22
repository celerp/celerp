"""Each producer of an entry in a document's issue namespace (je:auto:<doc>:fin* and :bill*),
driven through the producer itself, leaves the document listed once in the tax return: its issue
entries and their reversals weigh it 1 in all, and an entry that only restates one of them (the
credit note's rate true-up, fin:rate, and its restore) weighs nothing.

Decision table: rows are the producers the namespace holds (a finalize entry fin, a later finalize
cycle fin:<n>, the credit note rate true-up fin:rate, from the settlement run on its own or by
the invoice's finalize, a bill's entry bill, the entry an imported document carries, and the
unvoid restore of each), each with the issue period open, or filed (locked) before the
producer's later entry, which is then dated in the open quarter. A later finalize cycle has no
locked row: a document issued in a locked period cannot go back to draft.
Oracle, from the documents' own amounts: per quarter, the weight issue_postings gives the
subject document, the base box 31A or 45A lists there, and, once filed, the filed quarter's
figures stay what they were when it was filed, the rate true-up included: its entry is dated in
the open quarter, which lists the re-rate's base difference for the weight the filed quarter
listed at the replaced rate (40 EUR at 1.1 less at 1.3, 8.00), so the two quarters add up to what
the open row lists in one."""
from __future__ import annotations

import pytest

from celerp.models.projections import Projection
from celerp.services import auto_je
from l10n_compliance_support import zz_modules  # noqa: F401
from tax_money_support import doc, finalized, line, ok, patch_doc, post
from test_cost_restatement import _state
from test_legacy_credit_note_edges import _back_to_draft, _raw
from test_l10n_tax_returns import _file, _ph, _prepare, _quarter, day, period

_RTYPE = "2550Q"


async def _true_up(session, auth, cn: str, inv: str) -> None:
    """The legacy credit note settlement: the credit note an earlier release posted at its own
    rate (1.3) is brought to its invoice's (1.1) by an entry of its own, fin:rate."""
    from celerp_docs import legacy_credit_notes as L
    await L._post(session, auth["company_id"], cn, await _state(session, auth, cn), await _state(session, auth, inv), "t")
    await session.commit()


async def _rate_note(client, session, auth, c, on: str) -> tuple[str, str]:
    """An EUR invoice of 100 at 1.1 and its credit note of 40 an earlier release posted at 1.3."""
    inv = await finalized(client, auth, await doc(client, auth, "invoice", [line(100.0, c["vat"])], issue_date=on,
                                                  currency="EUR", conversion_rate=1.1))
    cn = await doc(client, auth, "credit_note", [line(40.0, c["vat"])], issue_date=on, original_doc_id=inv["id"],
                   currency="EUR", conversion_rate=1.1)
    await _raw(session, auth, cn, "doc.updated", {"fields_changed": {"conversion_rate": {"old": 1.1, "new": 1.3}}})
    st = await _state(session, auth, cn)
    await auto_je.create_for_credit_note_finalized(session, company_id=auth["company_id"], user_id=auth["user_id"],
                                                   doc_id=cn, doc={**st, "status": "final"}, base_currency="USD")
    await session.commit()
    await _raw(session, auth, cn, "doc.finalized")
    return inv["id"], cn


async def _legacy_note(client, session, auth, c, on: str) -> tuple[str, str]:
    """The rate note an earlier release recorded as reducing its invoice, the invoice then back in
    draft: the settlement waits for the invoice's finalize (celerp_docs.routes, finalize)."""
    inv, cn = await _rate_note(client, session, auth, c, on)
    st, note = await _state(session, auth, inv), await _state(session, auth, cn)
    await _raw(session, auth, inv, "doc.updated",
               {"fields_changed": {"amount_outstanding": {"old": st["amount_outstanding"],
                                                          "new": st["amount_outstanding"] - note["total"]}}},
               source_credit_note=cn)
    await _back_to_draft(session, auth, inv)
    return inv, cn


async def _issue_again(client, auth, doc_id: str) -> None:
    """The invoice issued again in the open quarter, which settles its earlier credit note."""
    ok(await patch_doc(client, auth, doc_id, "issue_date", day(0, 0)))
    ok(await post(client, auth, f"/docs/{doc_id}/finalize"))


async def _restated_on(session, auth, cn: str) -> str:
    """The day the credit note's rate true-up entry is dated on."""
    row = await session.get(Projection, {"company_id": auth["company_id"], "entity_id": f"je:auto:{cn}:fin:rate"})
    assert row is not None, "no rate true-up entry"
    return str(row.state.get("ts"))[:10]


async def _void_restore(client, auth, doc_id: str) -> None:
    ok(await post(client, auth, f"/docs/{doc_id}/void", {"reason": "error"}))
    ok(await post(client, auth, f"/docs/{doc_id}/unvoid", {}))


async def _refinalize(client, auth, doc_id: str, on: str) -> None:
    ok(await post(client, auth, f"/docs/{doc_id}/revert-to-draft", {}))
    ok(await patch_doc(client, auth, doc_id, "issue_date", on))
    ok(await post(client, auth, f"/docs/{doc_id}/finalize"))


async def _import_invoice(client, session, auth, c, on: str) -> str:
    """An issued invoice a migration brought in, with the entry its source books carried posted
    by the importer's own writer (create_for_imported_document) under the document's id."""
    from celerp.accounting_roles import AccountRole as R
    subject = await doc(client, auth, "invoice", [line(100.0, c["vat"])], issue_date=on)
    await _raw(session, auth, subject, "doc.finalized")
    acc = await auto_je.resolve_many(session, auth["company_id"], [R.SALES_REVENUE, R.TAX_OUTPUT, R.RECEIVABLE])
    await auto_je.create_for_imported_document(
        session, company_id=auth["company_id"], user_id=auth["user_id"], doc_id=subject, doc_type="invoice",
        contact_id=None, party_account=acc[R.RECEIVABLE], ts=on,
        entries=[{"account": acc[R.SALES_REVENUE], "debit": 0.0, "credit": 100.0},
                 {"account": acc[R.TAX_OUTPUT], "debit": 0.0, "credit": 12.0}])
    await session.commit()
    return subject


# The issue steps: each returns the subject document.
async def _p_fin(client, session, auth, c, on):
    inv = await finalized(client, auth, await doc(client, auth, "invoice", [line(100.0, c["vat"])], issue_date=on))
    return inv["id"]


async def _p_bill(client, session, auth, c, on):
    bill = await finalized(client, auth, await doc(client, auth, "bill", [line(50.0, c["input"])], issue_date=on))
    return bill["id"]


async def _p_cycle(client, session, auth, c, on):
    subject = await _p_fin(client, session, auth, c, on)
    await _refinalize(client, auth, subject, on)
    return subject


_ROWS = {
    # producer: (issue step, later step, box, base listed with the issue period open, base the open
    # quarter lists once the issue period is filed before the later step)
    "fin": (_p_fin, None, "31A", 100.0, None),
    "fin-restore": (_p_fin, "restore", "31A", 100.0, 0.0),
    "fin-cycle": (_p_cycle, None, "31A", 100.0, None),
    "fin-cycle-restore": (_p_cycle, "restore", "31A", 100.0, 0.0),
    # The invoice's 110.00 less the credit note's 40 EUR at 1.1. Filed first at 1.3 (58.00), the
    # open quarter lists the re-rate's 8.00 where its true-up is dated.
    "fin-rate-trueup": ("rate", "true-up", "31A", 66.0, 8.0),
    # Voided in the open quarter, the credit note's entry comes off as it was posted (40 at 1.3,
    # 52.00) and its restore is issued at the rate the note now carries (1.1, 44.00): the 8.00
    # the open quarter lists is the re-rate's, listed once.
    "fin-rate-restore": ("rate", "true-up-restore", "31A", 66.0, 8.0),
    # The invoice's finalize settles the note. Filed first, the open quarter lists the invoice again
    # (110.00) and the re-rate's 8.00.
    "fin-rate-finalize": ("rate-draft", "finalize", "31A", 66.0, 118.0),
    "bill": (_p_bill, None, "45A", 50.0, None),
    "bill-restore": (_p_bill, "restore", "45A", 50.0, 0.0),
    "imported": ("imported", None, "31A", 100.0, None),
}
_CELLS = [(row, locked) for row, (*_, after_lock) in _ROWS.items() for locked in (False, True)[:1 + (after_lock is not None)]]
_PARAMS = [pytest.param(r, k, id=f"{r}-{'locked' if k else 'open'}") for r, k in _CELLS]
_RATE_STEPS = ("true-up", "true-up-restore", "finalize")


def _weights(postings: dict, doc_id: str, offset: int) -> int:
    _, start, end, _ = _quarter(offset)
    return sum(w for d, w in postings.get(doc_id, []) if start.isoformat() <= d <= end.isoformat())


def _base(ret: dict, box: str) -> float:
    return next(b for b in ret["boxes"] if b["box"] == box)["base"]


def _figures(ret: dict) -> tuple:
    return ret["digest"], [(b["box"], b["base"], b["tax"]) for b in ret["boxes"]]


@pytest.mark.parametrize("producer,locked", _PARAMS)
async def test_every_issue_namespace_producer_lists_the_document_once(client, session, zz_modules, producer, locked):
    auth, c = await _ph(client, session)
    issue, later, box, base, after_lock = _ROWS[producer]
    on = day(-1, 10) if locked else day(0, 0)
    old, now = period("zzPH"), period("zzPH", 0)
    invoice = None
    if issue == "rate":
        invoice, subject = await _rate_note(client, session, auth, c, on)
    elif issue == "rate-draft":
        invoice, subject = await _legacy_note(client, session, auth, c, on)
    elif issue == "imported":
        subject = await _import_invoice(client, session, auth, c, on)
    else:
        subject = await issue(client, session, auth, c, on)
    filed = None
    if locked:
        filed = await _prepare(client, auth, _RTYPE, old)
        ok(await _file(client, auth, _RTYPE, old, filed["digest"]))
    if later in ("true-up", "true-up-restore"):
        await _true_up(session, auth, subject, invoice)
    if later == "finalize":
        await _issue_again(client, auth, invoice)
    if later in ("restore", "true-up-restore"):
        await _void_restore(client, auth, subject)
    session.expire_all()
    postings = await auto_je.issue_postings(session, auth["company_id"])
    before, current = await _prepare(client, auth, _RTYPE, old), await _prepare(client, auth, _RTYPE, now)
    # Listed once in all, in the quarter it was issued in; a filed quarter keeps it and the open
    # quarter nets the later entries to nothing.
    assert (_weights(postings, subject, -1), _weights(postings, subject, 0)) == ((1, 0) if locked else (0, 1)), postings
    if invoice is not None:
        assert sum(w for _, w in postings[invoice]) == 1, postings[invoice]
    if locked:
        assert _figures(before) == _figures(filed), "the filed quarter's figures moved"
    if locked and later in _RATE_STEPS:
        _, start, end, _ = _quarter(0)
        assert start.isoformat() <= await _restated_on(session, auth, subject) <= end.isoformat()
    assert _base(current, box) == (after_lock if locked else base), (producer, current["boxes"])
