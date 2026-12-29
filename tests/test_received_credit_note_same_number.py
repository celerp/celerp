# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""An invoice and a credit note of one supplier that carry the same number are two legal
documents, so receiving the second leaves the first on the received list, still bookable."""
import dataclasses

from l10n_b_support import zz_company
from test_einvoice_category_conservation import _import, _invoice, _received, _written


async def test_a_credit_note_with_an_invoices_number_does_not_replace_the_invoice(client, session):
    auth = await zz_company(client, session, "zzES", "EUR")
    inv = _invoice((("100.00", "S", 21),), number="2026-0001")
    assert (await _import(client, auth, _written("ubl", inv))).status_code == 302
    cn = dataclasses.replace(_invoice((("40.00", "S", 21),), number="2026-0001"), type_code="381")
    assert (await _import(client, auth, _written("ubl", cn))).status_code == 302
    items = await _received(client, auth)
    assert sorted(float(i["total"]) for i in items) == [48.4, 121.0], [(i.get("doc_type"), i.get("total")) for i in items]
