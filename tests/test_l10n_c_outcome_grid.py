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
from tax_money_support import code, codes, get, ok, pay, post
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
        filed = ok(await post(client, auth, f"/tax-returns/303/{per}/file", {"idempotency_key": uuid.uuid4().hex, "digest": prepared["digest"]}))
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
    filed = ok(await post(client, auth, f"/tax-returns/303/{per}/file", {"idempotency_key": uuid.uuid4().hex, "digest": prepared["digest"]}))
    sent = _sent(monkeypatch)
    await _run()
    assert sent == [(filed["operation_id"], _submitted(filed["filed"], per, False))]


async def test_a_submission_is_one_operation_under_its_key_forever(client, session, zz_modules, data_dir, _authority):
    """A filing or an amendment is the operation its request key names, however late the
    request is sent again: the filing after it was accepted, amendment A after amendment B (the
    same figures, another reason) was accepted, and an amendment the authority rejected. Each
    answers the operation first opened, with no new event, operation or key for the authority.
    A new key is a new submission; a key sent with another request is refused, and so is a
    request without one."""
    import celerp_l10n_zzes.compliance as zzes
    from sqlalchemy import func, select

    from celerp.compliance import operations
    from celerp.models.ledger import LedgerEntry

    auth, g, loc = await _setup(client, session, "zzES")
    path = "/tax-returns/303/2026-3T"

    async def recorded() -> tuple[int, list[str]]:
        session.expire_all()
        events = await session.scalar(select(func.count()).select_from(LedgerEntry).where(
            LedgerEntry.company_id == auth["company_id"],
            LedgerEntry.event_type.in_(["tax_return.filed", "tax_return.amended"])))
        rows = await operations.for_document(session, auth["company_id"], "tax_return:303:2026-3T")
        assert len({o.idempotency_key for o in rows}) == len(rows)
        return events, [o.operation_id for o in rows]

    prepared = ok(await post(client, auth, f"{path}/prepare"))
    unkeyed = await post(client, auth, f"{path}/file", {"digest": prepared["digest"]})
    assert unkeyed.status_code == 422 and await recorded() == (0, [])
    filing = {"digest": prepared["digest"], "idempotency_key": uuid.uuid4().hex}
    filed = ok(await post(client, auth, f"{path}/file", filing))
    assert await recorded() == (1, [filed["operation_id"]])
    assert ok(await post(client, auth, f"{path}/file", filing))["operation_id"] == filed["operation_id"]  # unanswered
    assert await _run() == 1
    assert ok(await post(client, auth, f"{path}/file", filing))["operation_id"] == filed["operation_id"]  # accepted
    assert await recorded() == (1, [filed["operation_id"]])

    again = ok(await post(client, auth, f"{path}/prepare"))
    a = {"reason": "Corrected", "digest": again["digest"], "idempotency_key": uuid.uuid4().hex}
    b = {"reason": "Corrected again", "digest": again["digest"], "idempotency_key": uuid.uuid4().hex}
    first = ok(await post(client, auth, f"{path}/amend", a))
    assert ok(await post(client, auth, f"{path}/amend", a))["operation_id"] == first["operation_id"]  # unanswered
    assert await _run() == 1
    second = ok(await post(client, auth, f"{path}/amend", b))
    assert await _run() == 1
    assert len({filed["operation_id"], first["operation_id"], second["operation_id"]}) == 3
    settled = await recorded()
    assert settled == (3, [filed["operation_id"], first["operation_id"], second["operation_id"]])

    late = ok(await post(client, auth, f"{path}/amend", a))
    assert late["operation_id"] == first["operation_id"] and len(late["amendments"]) == 2
    assert ok(await post(client, auth, f"{path}/file", filing))["operation_id"] == filed["operation_id"]
    assert await recorded() == settled and await _run() == 0

    reused = await post(client, auth, f"{path}/amend", {**a, "reason": "Something else"})
    assert reused.status_code == 409 and reused.json()["detail"]["message_key"] == "request.key_reused", reused.text
    reused = await post(client, auth, f"{path}/file", {"digest": a["digest"], "idempotency_key": a["idempotency_key"]})
    assert reused.status_code == 409 and reused.json()["detail"]["message_key"] == "request.key_reused", reused.text
    assert await recorded() == settled

    # The authority rejects amendment C: the same key is still C, a new key sends it again.
    zzes.SCRIPT["send"] = "rejected"
    c = {"reason": "Third", "digest": again["digest"], "idempotency_key": uuid.uuid4().hex}
    third = ok(await post(client, auth, f"{path}/amend", c))
    assert await _run() == 1 and await _op_state(session, third["operation_id"]) == "rejected"
    zzes.SCRIPT.clear()
    assert ok(await post(client, auth, f"{path}/amend", c))["operation_id"] == third["operation_id"]
    assert await recorded() == (4, [*settled[1], third["operation_id"]])
    fourth = ok(await post(client, auth, f"{path}/amend", {**c, "idempotency_key": uuid.uuid4().hex}))
    assert fourth["operation_id"] not in (*settled[1], third["operation_id"])
    assert await recorded() == (5, [*settled[1], third["operation_id"], fourth["operation_id"]])


def _cited(authority: dict | None) -> dict | None:
    """An earlier submission as a later one cites it, from where the return stood with the authority."""
    return authority and {"operation_id": authority["operation"], "state": authority["state"],
                          "authority_ids": authority["ids"]}


def _submitted(recorded: dict, period: str, amendment: bool, previous: dict | None = None,
               accepted: dict | None = None) -> dict:
    """What the operation of a recorded filing or amendment carries: its figures, type and period
    (the operation names itself, so its id is not among them, and the submission's own key stays
    on the stored record), whether it amends, and the submissions before it that it cites: the
    newest and the newest the authority accepted."""
    return {**{k: v for k, v in recorded.items() if k not in ("operation_id", "submission")}, "type": "303", "period": period,
            "amendment": amendment, "previous": previous, "accepted": accepted}


def _sent(monkeypatch) -> list[tuple[str, dict]]:
    """Every (operation id, document) the zzES fixture authority is sent from here on."""
    import celerp_l10n_zzes.compliance as zzes

    sent, answer = [], zzes._answer

    def _record(method, operation, handle):
        sent.append((operation["operation_id"], operation["document"]))
        return answer(method, operation, handle)

    monkeypatch.setattr(zzes, "_answer", _record)
    return sent


async def test_rejected_return_is_filed_again_and_an_accepted_one_amended(client, session, zz_modules, data_dir,
                                                                          monkeypatch, _authority):
    """A filing the authority rejected was never accepted: it cannot be amended, and it is
    corrected and filed again as an original that cites the rejected submission. Once accepted
    the return is corrected by an amendment, which cites the accepted submission and its
    authority ids. Each opens one new return operation with its own figures."""
    import celerp_l10n_zzes.compliance as zzes

    from celerp.compliance import operations

    auth, g, loc = await _setup(client, session, "zzES")
    iva = (await codes(client, auth, [code("IVA 21", 21, "sales", report_tags=["es_303_03"])]))["IVA 21"]["id"]
    per, sent = "2026-3T", _sent(monkeypatch)
    path = f"/tax-returns/303/{per}"

    async def amended(reason: str) -> dict:
        again = ok(await post(client, auth, f"{path}/prepare"))
        return ok(await post(client, auth, f"{path}/amend", {"idempotency_key": uuid.uuid4().hex, "reason": reason, "digest": again["digest"]}))

    async def opened() -> list[str]:
        session.expire_all()
        rows = await operations.for_document(session, auth["company_id"], f"tax_return:303:{per}")
        return [o.operation_id for o in rows if o.kind == "return"]

    zzes.SCRIPT["send"] = "rejected"
    prepared = ok(await post(client, auth, f"{path}/prepare"))
    filed = ok(await post(client, auth, f"{path}/file", {"idempotency_key": uuid.uuid4().hex, "digest": prepared["digest"]}))
    first = filed["operation_id"]
    assert await _run() == 1 and await _op_state(session, first) == "rejected"
    assert ok(await client.get(path, headers=auth["headers"]))["authority"]["state"] == "rejected"
    zzes.SCRIPT.clear()

    # The correction: tax posted into the period after the filing, classified into box 03.
    ok(await client.post("/accounting/period-lock", headers=auth["headers"], json={"lock_date": None}))
    ok(await client.post("/accounting/journal-entries", headers=auth["headers"], json={
        "ts": "2026-08-10", "memo": "Late output tax", "idempotency_token": uuid.uuid4().hex,
        "entries": [{"account": "1111", "debit": 5.0, "credit": 0.0}, {"account": "2120", "debit": 0.0, "credit": 5.0}]}))
    late = ok(await post(client, auth, f"{path}/prepare"))
    [row] = late["unclassified"]
    ok(await post(client, auth, f"{path}/lines/classify", {
        "doc_id": row["doc_id"], "line_index": row["line_index"], "digest": late["digest"], "code_id": iva}))

    # Rejected, the return was never accepted: there is nothing to amend, and it is filed again.
    rejected = ok(await client.get(path, headers=auth["headers"]))
    assert rejected["fileable"] and rejected["status"] == "filed" and not rejected["submitted"], rejected
    page = (await ui(auth, "GET", f"/reports/tax-returns/303/{per}")).text
    assert f"{path}/file" in page and f"{path}/amend" not in page
    r = await post(client, auth, f"{path}/amend", {"idempotency_key": uuid.uuid4().hex, "reason": "Late output tax", "digest": rejected["digest"]})
    assert r.status_code == 409 and r.json()["detail"]["message_key"] == "tax_return.err_nothing_filed", r.text
    assert await opened() == [first]
    again = ok(await post(client, auth, f"{path}/prepare"))
    corrected = ok(await post(client, auth, f"{path}/file", {"idempotency_key": uuid.uuid4().hex, "digest": again["digest"]}))
    second = corrected["operation_id"]
    assert second and await opened() == [first, second] and corrected["amendments"] == []
    boxes = corrected["filed"]["boxes"]
    assert boxes != filed["filed"]["boxes"] and corrected["filed"]["operation_id"] == second
    assert await _run() == 1
    assert sent[0] == (first, _submitted(filed["filed"], per, False))
    assert sent[-1] == (second, _submitted(corrected["filed"], per, False, _cited(rejected["authority"])))
    assert sent[-1][1]["boxes"] == boxes and sent[0][1]["boxes"] == filed["filed"]["boxes"]
    view = ok(await client.get(path, headers=auth["headers"]))
    assert view["authority"]["operation"] == second and view["authority"]["state"] == "accepted"
    assert view["submitted"] and not view["fileable"] and view["authority"]["ids"], view
    page = (await ui(auth, "GET", f"/reports/tax-returns/303/{per}")).text
    assert "Rejected" not in page and f"{path}/amend" in page and f"{path}/file" not in page

    # Accepted, the return is corrected by an amendment that cites the accepted submission.
    third = (await amended("Second correction"))["operation_id"]
    assert await opened() == [first, second, third]
    cited = _cited(view["authority"])
    assert await _run() == 1 and sent[-1][0] == third
    assert (sent[-1][1]["amendment"], sent[-1][1]["previous"], sent[-1][1]["accepted"]) == (True, cited, cited)
    assert await _op_state(session, third) == "accepted"

    # A rejected amendment is amended again; it still cites the accepted filing.
    zzes.SCRIPT["send"] = "rejected"
    fourth = (await amended("Third correction"))["operation_id"]
    assert await _run() == 1 and await _op_state(session, fourth) == "rejected"
    zzes.SCRIPT.clear()
    refused = ok(await client.get(path, headers=auth["headers"]))
    assert refused["submitted"] and not refused["fileable"]
    fifth = (await amended("Fourth correction"))["operation_id"]
    assert await _run() == 1 and sent[-1][0] == fifth and sent[-1][1]["amendment"] is True
    assert sent[-1][1]["previous"] == _cited(refused["authority"])
    assert sent[-1][1]["accepted"]["operation_id"] == third


async def test_amendment_waits_for_the_answer_to_the_submission_before_it(client, session, zz_modules, data_dir,
                                                                          monkeypatch, _authority):
    """A return whose newest submission the authority has not answered is not amended: the
    amendment is refused with its way out and nothing is written. Once the answer is recorded
    the amendment goes through, and each operation sends its own frozen figures."""
    import celerp_l10n_zzes.compliance as zzes
    from sqlalchemy import func, select

    from celerp.compliance import operations
    from celerp.models.ledger import LedgerEntry

    auth, g, loc = await _setup(client, session, "zzES")
    per, sent, t0 = "2026-3T", _sent(monkeypatch), _now()
    path = f"/tax-returns/303/{per}"
    prepared = ok(await post(client, auth, f"{path}/prepare"))
    filed = ok(await post(client, auth, f"{path}/file", {"idempotency_key": uuid.uuid4().hex, "digest": prepared["digest"]}))
    again = ok(await post(client, auth, f"{path}/prepare"))
    request = {"idempotency_key": uuid.uuid4().hex, "reason": "Corrected", "digest": again["digest"]}

    async def refused() -> None:
        r = await post(client, auth, f"{path}/amend", request)
        assert r.status_code == 409 and r.json()["detail"]["message_key"] == "tax_return.err_unanswered", r.text
        session.expire_all()
        assert await session.scalar(select(func.count()).select_from(LedgerEntry).where(
            LedgerEntry.company_id == auth["company_id"], LedgerEntry.event_type == "tax_return.amended")) == 0
        opened = await operations.for_document(session, auth["company_id"], f"tax_return:303:{per}")
        assert [o.operation_id for o in opened] == [filed["operation_id"]]
        assert ok(await client.get(path, headers=auth["headers"]))["amendments"] == []

    await refused()  # the filing is waiting to be sent
    zzes.SCRIPT.update({"send": "timeout", "query": "timeout"})
    await _run(0, t0)
    await _run(24 * 60 + 1, t0)
    assert await _op_state(session, filed["operation_id"]) == "outcome_unknown"
    await refused()  # sent, and the authority never answered

    ok(await post(client, auth, f"/compliance/operations/{filed['operation_id']}/outcome",
                  {"state": "accepted", "reference": "AEAT-1"}))
    zzes.SCRIPT.clear()
    cited = _cited(ok(await client.get(path, headers=auth["headers"]))["authority"])
    assert cited["state"] == "accepted" and cited["authority_ids"]
    amended = ok(await post(client, auth, f"{path}/amend", request))
    assert amended["operation_id"] not in (None, filed["operation_id"])
    assert await _run(24 * 60 + 2, t0) == 1
    assert sent[-1] == (amended["operation_id"], _submitted(amended["amendments"][-1], per, True, cited, cited))
    assert {s[0] for s in sent[:-1]} == {filed["operation_id"]}
    assert all(s[1] == _submitted(filed["filed"], per, False) for s in sent[:-1])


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


async def _to_file(client, session, auth, loc):
    path = "/tax-returns/303/2026-3T"
    prepared = ok(await post(client, auth, f"{path}/prepare"))
    return "tax_return:303:2026-3T", f"{path}/file", {"idempotency_key": uuid.uuid4().hex, "digest": prepared["digest"]}, "operation_id"


async def _to_amend(client, session, auth, loc):
    document, path, body, _ = await _to_file(client, session, auth, loc)
    filed = ok(await post(client, auth, path, body))
    assert await _run() == 1 and await _op_state(session, filed["operation_id"]) == "accepted"
    again = ok(await post(client, auth, "/tax-returns/303/2026-3T/prepare"))
    return document, "/tax-returns/303/2026-3T/amend", {"idempotency_key": uuid.uuid4().hex, "reason": "Corrected", "digest": again["digest"]}, "operation_id"


async def _to_void(client, session, auth, loc):
    doc_id = await _issued(client, auth, loc)
    return doc_id, f"/docs/{doc_id}/void", {"reason": "Wrong buyer"}, "cancelling"


async def _to_deliver(client, session, auth, loc):
    doc_id = await _issued(client, auth, loc)
    return doc_id, f"/docs/{doc_id}/send", {"sent_via": "einvoice"}, "delivery"


# Every request besides the issue that opens an operation the scheduler sends: the country
# whose fixture module sends that kind, and the request once everything before it is settled.
OPENERS = {"file": ("zzES", _to_file), "amend": ("zzES", _to_amend), "void": ("zzPH", _to_void),
           "delivery": ("zzPH", _to_deliver)}


@pytest.mark.parametrize("opener", sorted(OPENERS))
@pytest.mark.parametrize("key", ["wrong", "missing"])
async def test_nothing_is_sent_for_while_the_credential_cannot_be_read(client, session, zz_modules, data_dir,
                                                                        _authority, opener, key):
    """Filing or amending a return, voiding a governed document and delivering one are refused
    while the module's stored credential cannot be decrypted (another key in the key file, or
    no key file): the scheduler could never send the operation, so none is opened and nothing
    is recorded, and the refusal names the credential page. With the key back the same request
    goes through and the scheduler sends it."""
    from sqlalchemy import func, select

    from celerp.compliance import operations
    from celerp.compliance.credentials import key_path, readable_handle
    from celerp.models.ledger import LedgerEntry

    country, prepare = OPENERS[opener]
    auth, g, loc = await _setup(client, session, country)
    document, path, body, answered = await prepare(client, session, auth, loc)

    async def recorded() -> tuple:
        session.expire_all()
        lock = ok(await client.get("/accounting/period-lock", headers=auth["headers"])).get("lock_date")
        return (await session.scalar(select(func.count()).select_from(LedgerEntry).where(
            LedgerEntry.company_id == auth["company_id"])), lock,
            [o.operation_id for o in await operations.for_document(session, auth["company_id"], document)])

    before, kept = await recorded(), key_path().read_bytes()
    if key == "wrong":
        key_path().write_bytes(bytes(b ^ 0xFF for b in kept))
    else:
        key_path().unlink()
    assert await readable_handle(session, auth["company_id"], g["module"]) is None

    r = await post(client, auth, path, {**body, "idempotency_key": uuid.uuid4().hex})
    assert r.status_code == 409, f"{opener} accepted with a credential that cannot be read: {r.text[:300]}"
    detail = r.json()["detail"]
    assert detail["message_key"] == "compliance.issue_credential" and "Tax compliance > Credentials" in detail["message"]
    assert await recorded() == before

    key_path().write_bytes(kept)
    key_path().chmod(0o600)
    opened = ok(await post(client, auth, path, {**body, "idempotency_key": uuid.uuid4().hex}))[answered]
    assert (await recorded())[2] == [*before[2], opened]
    assert await _run() == 1 and await _op_state(session, opened) in ("accepted", "cancelled")


@pytest.mark.parametrize("kind", KINDS)
async def test_an_operation_opens_only_with_a_credential_the_scheduler_can_read(client, session, zz_modules,
                                                                               data_dir, kind):
    """The boundary itself: an operation of a kind the module's transport sends is not opened
    for a company with no readable credential of that module, whoever asks; one the transport
    does not send (settled where it is opened) needs none."""
    from celerp.accounting_roles import KeyedRefusal
    from celerp.compliance import credentials, operations

    country = "zzES" if kind == "return" else "zzPH"
    auth, g, loc = await _setup(client, session, country)
    await credentials.end(session, await credentials.get(session, auth["company_id"], g["handle"]))
    await session.commit()
    opening = dict(document_id="doc:probe", kind=kind, series="probe", number="1", module=g["module"],
                   module_version="1", actor=None, submission={})
    with pytest.raises(KeyedRefusal) as refused:
        await operations.open_operation(session, auth["company_id"], **opening)
    assert refused.value.detail["message_key"] == "compliance.issue_credential"
    assert await operations.for_document(session, auth["company_id"], "doc:probe") == []
    unsent = next(k for k in KINDS if not operations.awaits_transport(g["module"], k))
    assert await operations.open_operation(session, auth["company_id"], **{**opening, "kind": unsent})
    await session.rollback()


async def test_return_waits_for_the_answer_to_every_invoice_of_its_period(client, session, zz_modules, data_dir,
                                                                          _authority):
    """A return is refused while a governed invoice of its period is with the tax authority:
    the refusal names the invoice, and once the authority answers the return files with it."""
    auth, _g, loc = await _setup(client, session)
    doc_id = await _draft(client, auth, loc, issue_date="2026-09-10")
    await _issue(client, auth, doc_id)
    path = "/tax-returns/2550Q/2026-Q3"
    prepared = ok(await post(client, auth, f"{path}/prepare"))
    refused = await post(client, auth, f"{path}/file", {"idempotency_key": uuid.uuid4().hex, "digest": prepared["digest"]})
    assert refused.status_code == 409, refused.text
    assert ok(await client.get(path, headers=auth["headers"]))["status"] == "prepared"
    await _run()
    document = await get(client, auth, doc_id)
    assert document["status"] != "draft" and document["ref_id"] in refused.text
    assert refused.json()["detail"]["message_key"] == "tax_return.err_in_flight"
    prepared = ok(await post(client, auth, f"{path}/prepare"))
    assert ok(await post(client, auth, f"{path}/file", {"idempotency_key": uuid.uuid4().hex, "digest": prepared["digest"]}))["status"] == "filed"


async def test_return_waits_for_an_accepted_invoice_the_books_refused(client, session, zz_modules, data_dir,
                                                                      _authority):
    """An invoice the authority accepted while its day was locked is not in the books, so the
    return of its period is refused naming it; once the lock is lifted and the invoice posted,
    the return files."""
    auth, _g, loc = await _setup(client, session)
    doc_id = await _draft(client, auth, loc, issue_date="2026-09-10")
    await _issue(client, auth, doc_id)
    await _lock(client, auth, "2026-09-30")
    await _run()
    document = await get(client, auth, doc_id)
    assert document["status"] == "draft" and document["legal_facts"]["posting_refused"], document
    path = "/tax-returns/2550Q/2026-Q3"
    prepared = ok(await post(client, auth, f"{path}/prepare"))
    refused = await post(client, auth, f"{path}/file", {"idempotency_key": uuid.uuid4().hex, "digest": prepared["digest"]})
    assert refused.status_code == 409, refused.text
    detail = refused.json()["detail"]
    assert detail["message_key"] == "tax_return.err_in_flight" and document["legal_facts"]["number"] in detail["params"]["refs"]
    await _lock(client, auth, None)
    assert (await post(client, auth, f"/docs/{doc_id}/finalize")).status_code == 200
    assert (await get(client, auth, doc_id))["status"] != "draft"
    prepared = ok(await post(client, auth, f"{path}/prepare"))
    assert ok(await post(client, auth, f"{path}/file", {"idempotency_key": uuid.uuid4().hex, "digest": prepared["digest"]}))["status"] == "filed"


async def test_return_waits_for_a_cancelled_invoice_the_books_did_not_void(client, session, zz_modules, data_dir,
                                                                           _authority):
    """An invoice the authority cancelled while a payment on it kept the books from voiding it is
    still in the books, so the return of its period is refused naming it, on its page too. Once the
    payment and then the invoice are voided, its 100 and 12 of tax leave the period and the return files."""
    from ui.i18n import t
    auth, _g, loc = await _setup(client, session)
    doc_id = await _issued(client, auth, loc, issue_date="2026-09-10")
    r = await post(client, auth, f"/docs/{doc_id}/void", {"reason": "Wrong buyer"})
    assert r.status_code == 200 and r.json()["cancelling"], r.text
    ok(await pay(client, auth, doc_id, 10.0, date="2026-09-20"))
    await _run()
    document = await get(client, auth, doc_id)
    facts = document["legal_facts"]
    assert document["status"] != "void" and facts["cancelled"] and facts["void_refused"], document
    path = "/tax-returns/2550Q/2026-Q3"
    prepared = ok(await post(client, auth, f"{path}/prepare"))
    assert prepared["fileable"] is False and prepared["in_flight"] == [facts["number"]], prepared
    page = (await ui(auth, "GET", "/reports/tax-returns/2550Q/2026-Q3")).text
    assert t("tax_return.next_in_flight", refs=facts["number"]) in page
    refused = await post(client, auth, f"{path}/file", {"idempotency_key": uuid.uuid4().hex, "digest": prepared["digest"]})
    assert refused.status_code == 409 and refused.json()["detail"]["params"]["refs"] == facts["number"], refused.text
    ok(await post(client, auth, f"/docs/{doc_id}/void-payment", {"payment_index": 0}))
    ok(await post(client, auth, f"/docs/{doc_id}/void", {"reason": "Wrong buyer"}))
    assert (await get(client, auth, doc_id))["status"] == "void"
    prepared = ok(await post(client, auth, f"{path}/prepare"))
    assert prepared["in_flight"] == [] and all((b["base"], b["tax"]) == (0.0, 0.0) for b in prepared["boxes"]), prepared
    assert ok(await post(client, auth, f"{path}/file", {"idempotency_key": uuid.uuid4().hex, "digest": prepared["digest"]}))["status"] == "filed"


@pytest.mark.parametrize("journey", ["unanswered", "posting refused", "amendment"])
async def test_a_return_is_shown_fileable_only_when_its_submission_is_allowed(client, session, zz_modules, data_dir,
                                                                            _authority, journey):
    """What a return shows agrees with what its submission does: while an invoice of the period
    is with the tax authority, or accepted and not in the books, the return is not shown as ready
    to file, its page names the invoice and the way out, and Mark filed (or Amend, once filed) is
    refused naming the same invoice. Once the invoice posts, the page says Mark filed (or Amend)
    and the submission goes through."""
    from ui.i18n import t
    auth, _g, loc = await _setup(client, session)
    path, page_path = "/tax-returns/2550Q/2026-Q3", "/reports/tax-returns/2550Q/2026-Q3"
    action = "amend" if journey == "amendment" else "file"
    body = {"reason": "A late invoice"} if action == "amend" else {}
    if action == "amend":
        prepared = ok(await post(client, auth, f"{path}/prepare"))
        ok(await post(client, auth, f"{path}/file", {"idempotency_key": uuid.uuid4().hex, "digest": prepared["digest"]}))
        await _lock(client, auth, None)
    doc_id = await _draft(client, auth, loc, issue_date="2026-09-10")
    await _issue(client, auth, doc_id)
    if journey == "posting refused":
        await _lock(client, auth, "2026-09-30")
        await _run()
    number = (await get(client, auth, doc_id))["legal_facts"]["number"]
    prepared = ok(await post(client, auth, f"{path}/prepare"))
    page = (await ui(auth, "GET", page_path)).text
    refused = await post(client, auth, f"{path}/{action}", {"idempotency_key": uuid.uuid4().hex, **body,
                                                           "digest": prepared["digest"]})
    assert refused.status_code == 409 and refused.json()["detail"]["message_key"] == "tax_return.err_in_flight", refused.text
    assert prepared["fileable"] is False and number in prepared["in_flight"], prepared
    step = t(f"tax_return.next_in_flight{'_amend' if action == 'amend' else ''}", refs=number)
    assert step in page and t("tax_return.next_file", end="2026-09-30") not in page and t("tax_return.next_amend") not in page
    if journey == "posting refused":
        await _lock(client, auth, None)
        assert (await post(client, auth, f"/docs/{doc_id}/finalize")).status_code == 200
    else:
        await _run()
    prepared = ok(await post(client, auth, f"{path}/prepare"))
    page = (await ui(auth, "GET", page_path)).text
    assert prepared["fileable"] is (action == "file") and prepared["in_flight"] == [], prepared
    assert t("tax_return.next_amend" if action == "amend" else "tax_return.next_file", end="2026-09-30") in page, page
    done = await post(client, auth, f"{path}/{action}", {"idempotency_key": uuid.uuid4().hex, **body,
                                                        "digest": prepared["digest"]})
    assert done.status_code == 200, done.text
