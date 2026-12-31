# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Two suppliers number their own bills, so two bills with one number are two documents,
in one file or in two; the company's own numbers stay one document each."""
import csv
import io
import uuid

import pytest
from fasthtml.common import to_xml

from test_docs_import_status import _confirm, _screen
from ui.i18n import t

_HEAD = "doc_type,doc_number,date,contact_name,status,total,line_stone_type,line_qty,line_unit_price\n"


def _row(kind: str, number: str, contact: str, amount: str, status: str = "draft") -> str:
    return f"{kind},{number},2026-03-01,{contact},{status},{amount},Service,1,{amount}\n"


async def _held(client, auth, number: str) -> list[tuple[str, float, int]]:
    rows = (await client.get("/docs", headers=auth["headers"], params={"q": number})).json()["items"]
    docs = [(await client.get(f"/docs/{r['id']}", headers=auth["headers"])).json() for r in rows]
    return sorted((d["contact_name"], float(d["total"]), len(d["line_items"])) for d in docs)


@pytest.fixture
def number() -> str:
    return f"SN-{uuid.uuid4().hex[:6]}"


@pytest.fixture
def routes(monkeypatch, client, auth):
    return _screen(monkeypatch, client, auth)


@pytest.mark.parametrize("swapped", [False, True])
async def test_two_suppliers_bills_with_one_number_in_one_file_stay_two(client, auth, routes, number, swapped):
    from ui.routes import docs_import

    acme, beta = _row("bill", number, "Acme Corp", "80"), _row("bill", number, "Beta Ltd", "50")
    note = t("docs_import.number_shared", number=number, n=2, contacts="Acme Corp, Beta Ltd")
    text = _HEAD + acme + beta + _row("bill", number, "", "50") + _row("bill", number, "ACME  corp", "80")
    review = to_xml(await docs_import._review_fields("tok", list(csv.DictReader(io.StringIO(text)))))
    assert review.count(note) == 1, review
    html = await _confirm(routes, text)
    assert html.count(note) == 1 and "flash--error" not in html, html
    expected = [("Acme Corp", 80.0, 2), ("Beta Ltd", 50.0, 2)]
    assert await _held(client, auth, number) == expected
    # The same file again, its rows in either order, adds nothing.
    again = _HEAD + (beta + beta + acme + acme if swapped else acme + acme + beta + beta)
    await _confirm(routes, again)
    assert await _held(client, auth, number) == expected


@pytest.mark.parametrize("upsert", [{}, {"upsert": "1"}])
async def test_another_suppliers_bill_in_a_later_file_is_its_own_document(client, auth, routes, number, upsert):
    acme, beta = (_HEAD + _row("bill", number, *of) for of in (("Acme Corp", "80"), ("Beta Ltd", "50")))
    note = t("docs_import.number_of_another_contact", number=number, contact="Beta Ltd")
    assert note not in await _confirm(routes, acme)
    html = await _confirm(routes, beta, **upsert)
    assert note in html and "flash--error" not in html, html
    expected = [("Acme Corp", 80.0, 1), ("Beta Ltd", 50.0, 1)]
    assert await _held(client, auth, number) == expected
    for text in (beta, acme):
        assert note not in await _confirm(routes, text, **upsert)
        assert await _held(client, auth, number) == expected


async def test_each_bill_keeps_its_own_choice_on_the_review(client, auth, routes, number):
    from ui.routes import docs_import

    text = _HEAD + "".join(_row("bill", number, contact, "80", "awaiting_payment") for contact in ("Acme Corp", "Beta Ltd"))
    rows = list(csv.DictReader(io.StringIO(text)))
    fields = [f"treatment:bill:{number}", f"treatment:bill:{number}:beta ltd"]
    review = to_xml(await docs_import._review_fields("tok", rows))
    assert all(f'name="{field}"' in review for field in fields), review
    html = await _confirm(routes, text, **{fields[0]: "opening_balances", fields[1]: "record_now"})
    assert "flash--error" not in html, html
    rows = (await client.get("/docs", headers=auth["headers"], params={"q": number})).json()["items"]
    docs = [(await client.get(f"/docs/{r['id']}", headers=auth["headers"])).json() for r in rows]
    assert {d["contact_name"]: d["import_treatment"] for d in docs} == {
        "Acme Corp": "opening_balances", "Beta Ltd": "record_now"}


async def test_a_second_invoice_with_one_number_is_refused_by_name_and_never_merged(client, auth, routes, number):
    text = _HEAD + _row("invoice", number, "Acme Corp", "80") + _row("invoice", number, "Beta Ltd", "50")
    html = await _confirm(routes, text)
    assert t("docs_import.number_shared", number=number, n=2, contacts="Acme Corp, Beta Ltd") not in html
    assert t("documents.err_doc_number_taken", number=number) in html, html
    assert await _held(client, auth, number) == [("Acme Corp", 80.0, 1)]


async def test_an_invoice_whose_contact_was_corrected_in_the_file_is_still_updated(client, auth, routes, number):
    await _confirm(routes, _HEAD + _row("invoice", number, "Acme Crop", "80"))
    html = await _confirm(routes, _HEAD + _row("invoice", number, "Acme Corp", "80"), upsert="1")
    assert "flash--error" not in html, html
    assert await _held(client, auth, number) == [("Acme Corp", 80.0, 1)]
