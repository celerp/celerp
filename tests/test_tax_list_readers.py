"""Every reader that decides a document's tax is on a superseded rate version reads every tax
list the document holds (doc_tax_lists): each line, the shipping and the document taxes.

Behavioural grid: holder (line, shipping, document) x side (sales, purchase) x reader (the
pre-issue snapshot refusal and the editor's Use the rate in force notice). Each side holds its own
code, so a reader that takes the other side's codes misses it: the guard is given both lists and
chooses by the document type; the editor is given the side's codes, which its route chooses (the
bill cell of test_tax_codes covers that choice). A tax left on the 7%
version after the date moved past the 8% start is refused before issue and named in the editor
wherever the document holds it; the same tax on a date inside the 7% version is neither (the
control that keeps the grid from passing vacuously).
"""
import datetime as dt

import pytest

_VERSIONS = [{"rate": 7.0, "valid_to": "2026-06-30"}, {"rate": 8.0, "valid_from": "2026-07-01"}]
# Named here, not taken from the implementation, so a list the code leaves out turns the grid red.
HOLDERS = ("line", "shipping_taxes", "doc_taxes")
# side -> (document type, company tax list, that list's code id)
SIDES = {"sales": ("invoice", "taxes", "vat"), "purchase": ("bill", "purchasing_taxes", "input-vat")}
CODES = {SIDES[side][1]: [{"id": SIDES[side][2], "name": "VAT", "tax_type": side, "category": "standard",
                           "versions": _VERSIONS}] for side in SIDES}
# How each reader names a holder that is not a line.
NAMES = {"line": "Service", "shipping_taxes": "Shipping", "doc_taxes": "Document tax"}


def _doc(holder: str, side: str, day: str) -> dict:
    old = {"code_id": SIDES[side][2], "code": "VAT", "rate": 7.0, "version_from": None}
    return {"id": "d1", "entity_id": "d1", "doc_type": SIDES[side][0], "status": "draft", "issue_date": day,
            "shipping": 10.0, "line_items": [{"description": "Service", "quantity": 1, "unit_price": 100.0,
                                              "taxes": [dict(old)] if holder == "line" else []}],
            **{key: [dict(old)] if holder == key else [] for key in HOLDERS[1:]}}


def _guard(doc: dict, side: str, day: str) -> str:
    from celerp.compliance.guard import _snapshot_refusal
    refused = _snapshot_refusal(CODES, doc, dt.date.fromisoformat(day), doc["id"])
    return refused["message"] if refused else ""


def _editor(doc: dict, side: str, day: str) -> str:
    from fasthtml.common import to_xml

    from ui.routes.documents import _tax_version_notice
    notice = _tax_version_notice(doc, CODES[SIDES[side][1]])
    return to_xml(notice) if notice else ""


READERS = {"snapshot_refusal": _guard, "editor_notice": _editor}


@pytest.mark.parametrize("reader", READERS)
@pytest.mark.parametrize("side", SIDES)
@pytest.mark.parametrize("holder", HOLDERS)
def test_superseded_rate_is_caught_wherever_the_document_holds_it(holder, side, reader):
    day = "2026-07-15"
    text = READERS[reader](_doc(holder, side, day), side, day)
    assert text, f"{holder} tax on the superseded 7% version passes {reader}"
    assert NAMES[holder] in text, (holder, text)


@pytest.mark.parametrize("reader", READERS)
@pytest.mark.parametrize("side", SIDES)
@pytest.mark.parametrize("holder", HOLDERS)
def test_rate_in_force_is_not_caught(holder, side, reader):
    day = "2026-06-15"
    assert not READERS[reader](_doc(holder, side, day), side, day)


def test_doc_tax_lists_reads_each_line_then_the_shipping_and_document_taxes():
    from celerp.tax_regimes import doc_tax_lists
    a, b, ship, whole = [{"code": "A"}], [{"code": "B"}], [{"code": "S"}], [{"code": "D"}]
    doc = {"line_items": [{"taxes": a}, {"taxes": b}], "shipping_taxes": ship, "doc_taxes": whole}
    assert doc_tax_lists(doc) == [a, b, ship, whole]


@pytest.mark.parametrize("holder", HOLDERS)
def test_contents_reads_every_holder_through_tax_entries_not_raw(holder):
    """_contents freezes the operation's submission to the tax authority (guard.submission);
    an unreadable shape stored under any holder must come out as no taxes, the same way an
    unreadable line tax already does, not leaked raw into what a module without an
    invoice_serializer sends out."""
    from celerp.compliance.guard import _contents

    garbage = "unreadable"  # a shape tax_entries drops, as an older write could have stored
    doc = {"currency": "EUR", "shipping": 10.0,
           "line_items": [{"description": "x", "quantity": 1, "unit_price": 100.0,
                           "taxes": garbage if holder == "line" else []}],
           **{key: garbage if holder == key else [] for key in HOLDERS[1:]}}
    contents = _contents(doc)
    read = contents["line_items"][0]["taxes"] if holder == "line" else contents[holder]
    assert read == [], f"{holder} leaked {read!r} instead of being read through tax_entries"
