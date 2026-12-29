"""F2: a credit note an earlier release posted at its own rate, brought to its invoice's rate by the
legacy settlement (entry fin:rate), is listed once in the tax return: the base in the boxes is the
invoice's less the credit note's, 100 EUR less 40 EUR at 1.1 = 66.00."""
from celerp.services import auto_je
from l10n_compliance_support import zz_modules  # noqa: F401
from tax_money_support import doc, finalized, line, ok
from test_cost_restatement import _state
from test_credit_note_settlement_owned import _backfill
from test_legacy_credit_note_edges import _raw
from test_l10n_tax_returns import _ph, _prepare, day, period


async def test_a_credit_note_brought_to_its_invoice_rate_is_listed_once(client, session, zz_modules):
    auth, c = await _ph(client, session)
    on = day(0, 0)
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
    from celerp_docs import legacy_credit_notes as L
    await L._post(session, auth["company_id"], cn, await _state(session, auth, cn), await _state(session, auth, inv["id"]), "probe")
    await session.commit()
    session.expire_all()
    post = await auto_je.issue_postings(session, auth["company_id"])
    ret = await _prepare(client, auth, "2550Q", period("zzPH", 0))
    box = next(b for b in ret["boxes"] if b["box"] == "31A")
    assert sum(w for _, w in post[cn]) == 1, post[cn]
    assert box["base"] == 66.0, box
