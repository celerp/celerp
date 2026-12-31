"""One document state reads as one label, and every badge is drawn as a pill."""
import re
from pathlib import Path

import pytest
from fasthtml.common import to_xml

from celerp.output.layout import status_label
from ui.components.table import doc_status_badge


def test_unpaid_issued_invoice_reads_as_awaiting_payment_like_a_bill():
    invoice = to_xml(doc_status_badge({"doc_type": "invoice", "status": "final"}))
    bill = to_xml(doc_status_badge({"doc_type": "bill", "status": "awaiting_payment"}))
    assert invoice == bill
    assert "Awaiting Payment" in invoice and "badge--awaiting-payment" in invoice


def test_final_keeps_its_meaning_on_other_documents():
    assert "badge--final" in to_xml(doc_status_badge({"doc_type": "memo", "status": "final"}))
    assert "badge--partial" in to_xml(doc_status_badge({"doc_type": "invoice", "status": "partial"}))


def test_base_badge_style_is_a_pill_so_no_value_renders_as_bare_text():
    css = (Path(__file__).resolve().parents[1] / "ui" / "static" / "app.css").read_text()
    base = re.search(r"^\.badge \{([^}]*)\}", css, re.M).group(1)
    assert "background" in base and "border" in base


def test_a_draft_invoice_reads_as_pro_forma_in_lists_like_its_card_and_page():
    # The invoice list's Pro Forma card counts drafts and the page calls a draft a pro forma,
    # so the row's badge says the same, drawn as the draft pill.
    badge = to_xml(doc_status_badge({"doc_type": "invoice", "status": "draft"}))
    assert "Pro Forma" in badge and "badge--pro-forma" in badge
    assert "badge--draft" in to_xml(doc_status_badge({"doc_type": "bill", "status": "draft"}))
    css = (Path(__file__).resolve().parents[1] / "ui" / "static" / "app.css").read_text()
    assert re.search(r"\.badge--draft, \.badge--pro-forma \{[^}]*dashed", css)


@pytest.mark.parametrize("doc_type", ["credit_note", "debit_note"])
@pytest.mark.parametrize("doc, label", [
    ({"status": "draft"}, "Draft"),
    ({"status": "final"}, "Open"),
    ({"status": "partial"}, "Partly applied"),
    ({"status": "paid", "payments": [{"method": "applied", "status": "active"}]}, "Applied"),
    ({"status": "paid", "payments": [{"method": "applied", "status": "void"}, {"method": "refund"}]}, "Refunded"),
])
def test_a_credit_memo_reads_as_what_became_of_its_credit_on_screen_and_in_print(doc_type, doc, label):
    doc = {"doc_type": doc_type, **doc}
    assert f">{label}<" in to_xml(doc_status_badge(doc))
    assert status_label(doc) == label
