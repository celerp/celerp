# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""A foreign invoice or bill of a Manager business, paid in parts, clears to the cent after migration."""

from __future__ import annotations

from datetime import date
from decimal import Decimal as D

import pytest

from fixtures.manager_io import specs
from fixtures.manager_io.encoder import write_manager_file
from fixtures.manager_io.specs import AP, AR, PAID_BY_CUSTOMER, PAID_BY_SUPPLIER, k, obj
from migration_support import real_engine  # noqa: F401 - fixture
from test_migration_e2e import _passing, migrate

# EUR 100.00 at 1.215 is USD 121.50; the parts convert to 40.50 + 40.50 + 40.51 = 121.51.
PARTS = ("33.33", "33.33", "33.34")


def _paid_in_parts(rate: str) -> list:
    """An invoice and a bill of EUR 100.00 at 1.215, each settled by three payments at ``rate``."""
    cust, supp, bank = k("ECUST"), k("ESUPP"), k("EBANK")
    out = [
        obj("SalesInvoice", "INVP", {1: date(2026, 2, 1), 2: "INV-P", 3: cust, 64: D("1.215"), 49: [
            {2: k("SALES"), 18: D("1"), 19: D("100")}]}),
        obj("PurchaseInvoice", "BILLP", {1: date(2026, 2, 1), 2: "BILL-P", 3: supp, 61: D("1.215"), 23: [
            {2: k("PURCH"), 18: D("1"), 19: D("100")}]}),
    ]
    for n, part in enumerate(PARTS, 1):
        out += [
            obj("Receipt", f"RP{n}", {1: date(2026, 2, 10 + n), 2: f"R-P{n}", 3: PAID_BY_CUSTOMER, 4: cust, 7: bank,
                                      45: D(rate), 11: [{2: AR, 3: cust, 4: k("INVP"), 18: D(part)}]}),
            obj("Payment", f"PP{n}", {1: date(2026, 2, 20 + n), 2: f"P-P{n}", 3: PAID_BY_SUPPLIER, 5: supp, 7: bank,
                                      46: D(rate), 11: [{2: AP, 7: supp, 8: k("BILLP"), 18: D(part)}]}),
        ]
    # One receipt for two invoices of EUR 10.01, the second on two lines: Celerp records a payment per invoice.
    out += [obj("SalesInvoice", label, {1: date(2026, 2, 2), 2: label, 3: cust, 64: D("1.25"), 49: [
        {2: k("SALES"), 18: D("1"), 19: D("10.01")}]}) for label in ("INVQ", "INVR")]
    out.append(obj("Receipt", "RQR", {
        1: date(2026, 2, 27), 2: "R-QR", 3: PAID_BY_CUSTOMER, 4: cust, 7: bank, 45: D("1.26"), 11: [
            {2: AR, 3: cust, 4: k(label), 18: D(part)}
            for label, part in (("INVQ", "10.01"), ("INVR", "4.99"), ("INVR", "5.02"))]}))
    return out


@pytest.mark.parametrize("decisions", [{"mode": "full_history"}, {"mode": "cutover", "cutover_date": "2026-02-12"}],
                         ids=["full_history", "cutover"])
@pytest.mark.parametrize("rate", ["1.25", "1.215"], ids=["another_rate", "the_same_rate"])
async def test_a_foreign_document_paid_in_parts_reconciles(real_engine, monkeypatch, tmp_path, rate, decisions):
    source = write_manager_file(tmp_path / "parts.manager", specs.fx_objects() + _paid_in_parts(rate))
    run, rejected = await migrate(real_engine, source.read_bytes(), source.name, decisions, monkeypatch, tmp_path)
    assert rejected == []
    _passing(run)
    assert [r for r in run.reconciliation["rows"] if r["result"] != "pass"] == []
