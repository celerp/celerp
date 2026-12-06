# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""The statutory outcome grid: every operation kind (invoice, void, return, delivery) against
every answer (accepted, rejected, cancelled, a refused cancel, no answer, a refusal after the
answer). Each cell names the operation's final state, the document's state and the page text;
the committed grid file is the script's output, and each cell runs through the scheduler."""
from __future__ import annotations

import uuid

import pytest

from l10n_b_support import ui
from l10n_c_support import data_dir  # noqa: F401 (fixture)
from l10n_compliance_support import zz_modules  # noqa: F401 (fixture)
from tax_money_support import get, ok, pay, post
from test_l10n_c_issuance import _authority, _draft, _issue, _issued, _lock, _now, _op_state, _run, _setup  # noqa: F401

KINDS = ("invoice", "void", "return", "delivery")
ANSWERS = ("accepted", "rejected", "cancelled", "refused_cancel", "outcome_unknown", "tail_refusal")
UNKNOWN = "No answer from the tax authority yet"

# (kind, answer): (operation state, document state, page text). An answer the call does not
# allow (cancelled to a send, accepted to a cancel) raises in the slot call: the operation stays
# sent and is queried. A refused cancel is answered as rejected. Return and delivery have no
# posting step, so a refusal after the answer cannot happen to them.
CELLS = {
    ("invoice", "accepted"): ("accepted", "issued", "Accepted by the tax authority"),
    ("invoice", "rejected"): ("rejected", "draft", "Rejected by the tax authority: Buyer TIN not registered"),
    ("invoice", "cancelled"): ("sent", "draft", "Sending to the tax authority"),
    ("invoice", "refused_cancel"): ("rejected", "draft", "Rejected by the tax authority: The authority refused the cancellation"),
    ("invoice", "outcome_unknown"): ("outcome_unknown", "draft", UNKNOWN),
    ("invoice", "tail_refusal"): ("accepted", "draft", "Accepted by the tax authority; not posted"),
    ("void", "accepted"): ("sent", "issued", "Cancelling with the tax authority"),
    ("void", "rejected"): ("rejected", "issued", "The tax authority refused the cancellation: Buyer TIN not registered"),
    ("void", "cancelled"): ("cancelled", "void", "Cancelled by the tax authority"),
    ("void", "refused_cancel"): ("rejected", "issued", "The tax authority refused the cancellation: The authority refused the cancellation"),
    ("void", "outcome_unknown"): ("outcome_unknown", "issued", UNKNOWN),
    ("void", "tail_refusal"): ("cancelled", "issued", "Cancelled by the tax authority; not voided"),
    ("return", "accepted"): ("accepted", "filed", "Accepted by the tax authority"),
    ("return", "rejected"): ("rejected", "filed", "Rejected by the tax authority: Box 27 does not match the records"),
    ("return", "cancelled"): ("sent", "filed", "Sending to the tax authority"),
    ("return", "refused_cancel"): ("rejected", "filed", "Rejected by the tax authority: Box 27 does not match the records"),
    ("return", "outcome_unknown"): ("outcome_unknown", "filed", UNKNOWN),
    ("return", "tail_refusal"): ("accepted", "filed", "Accepted by the tax authority"),
    ("delivery", "accepted"): ("accepted", "issued", "Delivered through the tax authority network"),
    ("delivery", "rejected"): ("rejected", "issued", "Delivery refused by the tax authority: Buyer TIN not registered"),
    ("delivery", "cancelled"): ("sent", "issued", "Sending to the tax authority"),
    ("delivery", "refused_cancel"): ("rejected", "issued", "Delivery refused by the tax authority: The authority refused the cancellation"),
    ("delivery", "outcome_unknown"): ("outcome_unknown", "issued", UNKNOWN),
    ("delivery", "tail_refusal"): ("accepted", "issued", "Delivered through the tax authority network"),
}

# The fixture authority's scripted answer for each grid answer. A refusal after the answer
# follows the answer its call allows: accepted to a send, cancelled to a void's cancel.
SCRIPTED = {"accepted": "accepted", "rejected": "rejected", "cancelled": "cancelled", "refused_cancel": "refused",
            "outcome_unknown": "timeout", "tail_refusal": "accepted"}


def _scripted(kind: str, answer: str) -> str:
    return "cancelled" if (kind, answer) == ("void", "tail_refusal") else SCRIPTED[answer]


def test_outcome_grid_matches_code():
    """[BC2] The grid in code covers every kind and answer, agrees with this table, names its
    test, and the committed grid file is the script's output."""
    import importlib.util
    from pathlib import Path

    from celerp.compliance.outcomes import GRID

    assert set(GRID) == {(k, a) for k in KINDS for a in ANSWERS}
    for cell, (op_state, doc_state, page) in CELLS.items():
        row = GRID[cell]
        assert (row["operation"], row["document"], row["page"]) == (op_state, doc_state, page), cell
        assert row["t2"] and row["test"] == "test_outcome_grid_cell", cell
    root = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location("build_outcome_grid", root / "scripts" / "build_outcome_grid.py")
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    assert script.main(["--check"]) == 0


def _state(document: dict) -> str:
    status = document["status"]
    return status if status in ("draft", "void") else "issued"


async def _drive(answer: str, t0) -> None:
    """Run the scheduler as the answer needs: once, or through every retry to a day later."""
    await _run(0, t0)
    if answer == "outcome_unknown":
        await _run(24 * 60 + 1, t0)


@pytest.mark.parametrize("kind, answer", list(CELLS))
async def test_outcome_grid_cell(client, session, zz_modules, data_dir, _authority, kind, answer):
    """[BC2] One grid cell: the answer reaches the operation's state, the document's state and
    the page text the grid names."""
    import celerp_l10n_zzes.compliance as zzes

    op_state, doc_state, page_text = CELLS[(kind, answer)]
    scripted = _scripted(kind, answer)
    t0 = _now()
    if kind == "return":
        auth, g, loc = await _setup(client, session, "zzES")
        per = "2026-3T"
        prepared = ok(await post(client, auth, f"/tax-returns/303/{per}/prepare"))
        zzes.SCRIPT.update({"send": "rejected" if scripted == "refused" else scripted, "query": "timeout"})
        filed = ok(await post(client, auth, f"/tax-returns/303/{per}/file", {"digest": prepared["digest"]}))
        op = filed["operation_id"]
        await _drive(answer, t0)
        page = await ui(auth, "GET", f"/reports/tax-returns/303/{per}")
        state = ok(await client.get(f"/tax-returns/303/{per}", headers=auth["headers"]))["status"]
    else:
        auth, g, loc = await _setup(client, session)
        method = "cancel" if kind == "void" else "send"
        if kind == "invoice":
            doc_id = await _draft(client, auth, loc)
            op = await _issue(client, auth, doc_id)
        else:
            doc_id = await _issued(client, auth, loc)
            if kind == "void":
                r = await post(client, auth, f"/docs/{doc_id}/void", {"idempotency_key": uuid.uuid4().hex})
            else:
                r = await post(client, auth, f"/docs/{doc_id}/send",
                               {"sent_via": "einvoice", "idempotency_key": uuid.uuid4().hex})
            assert r.status_code == 200, r.text
            op = r.json()["cancelling" if kind == "void" else "delivery"]
        if (kind, answer) == ("void", "tail_refusal"):
            # Nothing stops a payment while the cancellation is out; once paid, the books
            # refuse the void the authority's cancellation asks for.
            ok(await pay(client, auth, doc_id, 1.0))
        elif answer == "tail_refusal":
            await _lock(client, auth, "2026-10-31")
        _authority.SCRIPT.update({method: scripted, "query": "timeout"})
        await _drive(answer, t0)
        page = await ui(auth, "GET", f"/docs/{doc_id}")
        state = _state(await get(client, auth, doc_id))

    assert await _op_state(session, op) == op_state
    assert state == doc_state
    assert page_text in page.text
    assert "Fix it, then Finalize again" not in page.text


async def test_return_operation_sends_the_filed_figures(client, session, zz_modules, data_dir, monkeypatch, _authority):
    """A filed return reaches the authority as its filed figures with the return type and period."""
    import celerp_l10n_zzes.compliance as zzes

    auth, g, loc = await _setup(client, session, "zzES")
    per = "2026-3T"
    prepared = ok(await post(client, auth, f"/tax-returns/303/{per}/prepare"))
    filed = ok(await post(client, auth, f"/tax-returns/303/{per}/file", {"digest": prepared["digest"]}))
    sent, answer = [], zzes._answer

    def _record(method, operation, handle):
        sent.append(operation["document"])
        return answer(method, operation, handle)

    monkeypatch.setattr(zzes, "_answer", _record)
    await _run()
    assert sent == [{**filed["filed"], "type": "303", "period": per}]


@pytest.mark.parametrize("refusal", [{"void_refused": "The period is locked"}, {"cancel_refused": "Refused"}])
def test_a_voided_document_keeps_no_refusal_to_resolve(refusal):
    """Once the document is voided its badge says it was cancelled, never that a void or a
    cancellation was refused: the void clears the refusal, so the badge reads no status."""
    from celerp_docs.doc_projections import apply_documents_event
    from celerp_docs.statutory import badge

    issued = {"doc_type": "invoice", "status": "final", "finalized": True,
              "legal_facts": {"operation": "op-1", "cancelled": "op-2", **refusal}}
    voided = apply_documents_event(issued, "doc.voided", {"reason": "Cancelled"})
    assert not set(refusal) & set(voided["legal_facts"])
    assert str(badge(voided)) == str(badge({"legal_facts": {"operation": "op-1", "cancelled": "op-2"}}))
    assert "Cancelled by the tax authority" in str(badge(voided))
