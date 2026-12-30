# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""GEN-100: a credit memo's and a vendor credit memo's summary strip has five facts, its reason
fourth and its amount last; a memo with no reason reads Not set."""
from __future__ import annotations

import pytest
from bs4 import BeautifulSoup
from fasthtml.common import Span, to_xml

from ui.i18n import t
from ui.routes.documents import _doc_summary_strip


def _facts(doc: dict) -> list[tuple[str, str]]:
    html = to_xml(_doc_summary_strip(doc, "USD", lambda field, value: Span(value or ""), 5))
    return [(f.select_one(".meta-label").get_text(strip=True), f.select_one(".meta-value").get_text(strip=True))
            for f in BeautifulSoup(html, "html.parser").select(".doc-summary-fact")]


@pytest.mark.parametrize("doc_type", ["credit_note", "debit_note"])
def test_a_credit_memo_strip_gives_its_reason_before_its_amounts(doc_type):
    facts = _facts({"doc_type": doc_type, "issue_date": "2026-12-01", "total": 10, "line_items": []})
    assert len(facts) == 5, facts
    assert facts[2] == (t("label.reason"), t("doc.not_set")), facts
    assert facts[-1][0] == t("doc.unapplied") and facts[-2][0] == t("th.total")


def test_a_stated_reason_is_shown():
    facts = _facts({"doc_type": "credit_note", "issue_date": "2026-12-01", "total": 10, "line_items": [],
                    "reason": "Damaged in transit"})
    assert facts[2] == (t("label.reason"), "Damaged in transit")
