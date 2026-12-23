# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Browser test (GEN-097): an empty value in the Customers list and on a customer's page reads
as a muted "Not set", never as two dashes."""
from __future__ import annotations

import uuid

import pytest

from ui.i18n import t

pytestmark = pytest.mark.browser

_SHOWN = """sel => {
  const probe = document.body.appendChild(Object.assign(document.createElement('span'), {style: 'color: var(--c-text2)'}));
  const muted = getComputedStyle(probe).color; probe.remove();
  return [...document.querySelectorAll(sel)].map(e => {
    const after = getComputedStyle(e, '::after');
    return {after: after.content, size: getComputedStyle(e).fontSize, muted: after.color === muted};
  });
}"""


@pytest.fixture
def blank(api):
    name = f"Blank {uuid.uuid4().hex[:6]}"
    r = api.post("/crm/contacts", json={"name": name, "contact_type": "customer"})
    assert r.status_code in (200, 201), r.text
    return name, r.json()["id"]


def test_an_empty_customer_field_reads_not_set(page, ui_server, blank):
    name, contact_id = blank
    page.set_viewport_size({"width": 1470, "height": 900})
    for path, sel in ((f"/contacts/customers?q={name}", "#data-table tr.data-row .cell-empty"),
                      (f"/contacts/{contact_id}", "td.cell--clickable .cell-empty")):
        page.goto(f"{ui_server}{path}", wait_until="load")
        shown = page.evaluate(_SHOWN, sel)
        assert shown, path
        assert all(s["after"] == f'"{t("doc.not_set")}"' and s["size"] == "0px" and s["muted"] for s in shown), (path, shown)
