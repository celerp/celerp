# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""A tax code a draft uses cannot be removed from the tax list, wherever the draft holds it: on a
line, as a document tax or as the tax on its shipping. The save answers 409 naming the code, and
the draft keeps it."""
import pytest

from l10n_b_support import zz_company
from l10n_compliance_support import zz_modules  # noqa: F401 (fixture)
from tax_money_support import code, codes, doc, get, line, save_taxes

HOLDERS = {
    "line": lambda stray: ([line(100.0, stray)], {}),
    "document": lambda stray: ([line(100.0)], {"doc_taxes": [{"code": "Stray 12", "rate": 12.0, "code_id": stray}]}),
    "shipping": lambda stray: ([line(100.0)], {"shipping": 10.0, "shipping_taxes": [{"code_id": stray}]}),
}


def _uses(state: dict, code_id: str) -> bool:
    lists = [*(li.get("taxes") for li in state["line_items"]), state.get("doc_taxes"), state.get("shipping_taxes")]
    return any(tax.get("code_id") == code_id for taxes in lists for tax in taxes or ())


@pytest.mark.parametrize("holder", HOLDERS)
async def test_a_tax_code_a_draft_uses_cannot_be_removed(client, session, zz_modules, holder):
    auth = await zz_company(client, session, "zzPH", "USD")
    kept = code("VAT 12", 12, "sales", report_tags=["ph_output_vat"])
    saved = await codes(client, auth, [kept, code("Stray 12", 12, "sales", report_tags=["ph_output_vat"])])
    stray = saved["Stray 12"]["id"]
    lines, fields = HOLDERS[holder](stray)
    draft = await doc(client, auth, "invoice", lines, **fields)
    assert _uses(await get(client, auth, draft), stray)

    r = await save_taxes(client, auth["headers"], [{**kept, "id": saved["VAT 12"]["id"]}], "sales")
    assert r.status_code == 409 and "err_tax_in_use" in r.text and "Stray 12" in r.text, (r.status_code, r.text[:300])
    assert _uses(await get(client, auth, draft), stray)
