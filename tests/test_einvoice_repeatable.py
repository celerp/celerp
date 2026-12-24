"""Every repeatable element the two readers read (celerp/exchange/ubl.py and cii.py) is read as
all its occurrences, whatever their number and order. Each cell writes our own valid file with
one element at a cardinality (0, 1 or 2) and in an order (as written, or reversed), counts the
element on the file it generated so an unreached cell fails, then reads and checks it: a valid
file reads at the same figures, an invalid one is refused naming why. The elements are those
EN 16931 lets repeat (cardinality 0..n or 1..n): the lines (BG-25), a line's allowances (BG-27)
and charges (BG-28, refused: their net is not booked), the document allowances (BG-20) and
charges (BG-21), the VAT breakdown (BG-23), the tax totals (BT-110 in the document currency
beside BT-111 in the tax currency), and each party's tax identifiers (BT-31 or BT-48, the VAT
one, beside a tax registration, BT-32)."""
from __future__ import annotations

import copy
from decimal import Decimal as D
from xml.etree.ElementTree import Element, SubElement, fromstring, tostring

import pytest

from celerp.exchange import cii, ubl
from celerp.exchange.en16931 import AllowanceCharge, Invoice, Line, Party, TaxSubtotal, Unreadable, check

VAT, REGISTRATION = "ESB12345678", "REG-998877"


def _line(i: int, rate: int = 21, allowance=None, charge=None) -> Line:
    gross = D("100.00")
    net = gross - (allowance or 0) + (charge or 0)
    return Line(str(i), D(1), net, f"Item {i}", "S", D(rate), gross, allowance=allowance, charge=charge)


def _invoice(lines=(_line(1),), allowances=(), seller_id=VAT, buyer_id="ESA87654321") -> Invoice:
    """A self-consistent invoice in EUR: every total derived from its lines and allowances."""
    groups: dict = {}
    for ln in lines:
        groups[ln.rate] = groups.get(ln.rate, D(0)) + ln.net
    for ac in allowances:
        groups[ac.rate] = groups.get(ac.rate, D(0)) + (ac.amount if ac.charge else -ac.amount)
    subtotals = tuple(TaxSubtotal("S", rate, base, (base * rate / 100).quantize(D("0.01"))) for rate, base in groups.items())
    line_total = sum((ln.net for ln in lines), D(0))
    allowance_total = sum((a.amount for a in allowances if not a.charge), D(0))
    charge_total = sum((a.amount for a in allowances if a.charge), D(0))
    exclusive = line_total - allowance_total + charge_total
    tax = sum((s.tax for s in subtotals), D(0))
    return Invoice("SUP-1", "2026-10-05", "380", "EUR", Party("Proveedor Fixture SL", seller_id),
                   Party("Buyer SA", buyer_id), tuple(lines), subtotals, line_total, exclusive, tax, exclusive + tax,
                   exclusive + tax, due_date="2026-11-04", allowance_total=allowance_total,
                   charge_total=charge_total, allowances=tuple(allowances))


# Where each element sits in each syntax: (parent path from the root, element path in it).

def _ubl(path: str) -> str:
    return path.replace("cbc:", f"{{{ubl._CBC}}}").replace("cac:", f"{{{ubl._CAC}}}")


SITES = {
    "ubl": {"BG-25": (".", "cac:InvoiceLine"), "BG-27": ("cac:InvoiceLine", "cac:AllowanceCharge"),
            "BG-28": ("cac:InvoiceLine", "cac:AllowanceCharge"), "BG-20": (".", "cac:AllowanceCharge"),
            "BG-21": (".", "cac:AllowanceCharge"), "BG-23": ("cac:TaxTotal", "cac:TaxSubtotal"),
            "BT-110": (".", "cac:TaxTotal"),
            "BT-31": ("cac:AccountingSupplierParty/cac:Party", "cac:PartyTaxScheme"),
            "BT-48": ("cac:AccountingCustomerParty/cac:Party", "cac:PartyTaxScheme")},
    "cii": {"BG-25": ("rsm:SupplyChainTradeTransaction", "ram:IncludedSupplyChainTradeLineItem"),
            "BG-27": ("rsm:SupplyChainTradeTransaction/ram:IncludedSupplyChainTradeLineItem/"
                      "ram:SpecifiedLineTradeSettlement", "ram:SpecifiedTradeAllowanceCharge"),
            "BG-28": ("rsm:SupplyChainTradeTransaction/ram:IncludedSupplyChainTradeLineItem/"
                      "ram:SpecifiedLineTradeSettlement", "ram:SpecifiedTradeAllowanceCharge"),
            "BG-20": ("rsm:SupplyChainTradeTransaction/ram:ApplicableHeaderTradeSettlement",
                      "ram:SpecifiedTradeAllowanceCharge"),
            "BG-21": ("rsm:SupplyChainTradeTransaction/ram:ApplicableHeaderTradeSettlement",
                      "ram:SpecifiedTradeAllowanceCharge"),
            "BG-23": ("rsm:SupplyChainTradeTransaction/ram:ApplicableHeaderTradeSettlement",
                      "ram:ApplicableTradeTax"),
            "BT-110": ("rsm:SupplyChainTradeTransaction/ram:ApplicableHeaderTradeSettlement/"
                       "ram:SpecifiedTradeSettlementHeaderMonetarySummation", "ram:TaxTotalAmount"),
            "BT-31": ("rsm:SupplyChainTradeTransaction/ram:ApplicableHeaderTradeAgreement/ram:SellerTradeParty",
                      "ram:SpecifiedTaxRegistration"),
            "BT-48": ("rsm:SupplyChainTradeTransaction/ram:ApplicableHeaderTradeAgreement/ram:BuyerTradeParty",
                      "ram:SpecifiedTaxRegistration")},
}
_Q = {"ubl": _ubl, "cii": cii._q}


def _parent(fmt: str, root: Element, element: str) -> Element:
    path = SITES[fmt][element][0]
    return root if path == "." else root.find(_Q[fmt](path))


def _occurrences(fmt: str, root: Element, element: str) -> list[Element]:
    parent = _parent(fmt, root, element)
    found = parent.findall(_Q[fmt](SITES[fmt][element][1])) if parent is not None else []
    if element in ("BG-20", "BG-21", "BG-27", "BG-28"):
        flag = {"ubl": "cbc:ChargeIndicator", "cii": "ram:ChargeIndicator/udt:Indicator"}[fmt]
        found = [e for e in found if (e.find(_Q[fmt](flag)).text == "true") == (element in ("BG-21", "BG-28"))]
    return found


def _amount(fmt: str, el: Element) -> Element:
    return el.find(_Q[fmt]({"ubl": "cbc:Amount", "cii": "ram:ActualAmount"}[fmt]))


def _split(fmt: str, root: Element, element: str, parts: tuple[str, str]) -> None:
    """The one occurrence written stated as two whose amounts add up to it, in ``parts`` order."""
    [one] = _occurrences(fmt, root, element)
    parent = _parent(fmt, root, element)
    second = copy.deepcopy(one)
    _amount(fmt, one).text, _amount(fmt, second).text = parts
    parent.insert(list(parent).index(one) + 1, second)


def _second(fmt: str, root: Element, element: str, before: bool) -> None:
    """The second occurrence EN 16931 tells apart by a qualifier, before or after the one written."""
    [one] = _occurrences(fmt, root, element)
    parent = _parent(fmt, root, element)
    tag = one.tag
    if element == "BT-110" and fmt == "ubl":
        extra = Element(tag)
        SubElement(extra, _ubl("cbc:TaxAmount"), currencyID="GBP").text = "16.00"
    elif element == "BT-110":
        extra = Element(tag, currencyID="GBP")
        extra.text = "16.00"
    elif fmt == "ubl":
        extra = Element(tag)
        SubElement(extra, _ubl("cbc:CompanyID")).text = REGISTRATION
        SubElement(SubElement(extra, _ubl("cac:TaxScheme")), _ubl("cbc:ID")).text = "TAX"
    else:
        extra = Element(tag)
        SubElement(extra, cii._q("ram:ID"), schemeID="FC").text = REGISTRATION
    at = list(parent).index(one)
    parent.insert(at if before else at + 1, extra)


def _remove_all(fmt: str, root: Element, element: str) -> None:
    parent = _parent(fmt, root, element)
    for el in _occurrences(fmt, root, element):
        parent.remove(el)


def _reverse(fmt: str, root: Element, element: str) -> None:
    found = _occurrences(fmt, root, element)
    parent = _parent(fmt, root, element)
    at = [list(parent).index(e) for e in found]
    for i, el in zip(at, reversed(found)):
        parent.remove(el)
        parent.insert(i, el)


def _two_lines():
    return (_line(1), _line(2, rate=10))


# Each cell: (element, cardinality, order) -> (build the file, expected). Expected is the read
# figures a valid file keeps, or ("refused", reason) for one EN 16931 does not allow or we do not book.
ALLOW = AllowanceCharge(False, D("5.00"), "S", D(21))
ALLOW2 = AllowanceCharge(False, D("3.00"), "S", D(21))
CHARGE = AllowanceCharge(True, D("5.00"), "S", D(21))
CHARGE2 = AllowanceCharge(True, D("3.00"), "S", D(21))
CELLS = {
    ("BG-25", 0, "written"): (lambda f: _invoice(lines=()), None, ("refused", "no_lines")),
    ("BG-25", 1, "written"): (lambda f: _invoice(), None, {"lines": ["1"]}),
    ("BG-25", 2, "written"): (lambda f: _invoice(_two_lines()), None, {"lines": ["1", "2"]}),
    ("BG-25", 2, "reversed"): (lambda f: _invoice(_two_lines()[::-1]), None, {"lines": ["2", "1"]}),
    ("BG-27", 0, "written"): (lambda f: _invoice(), None, {"allowance": None}),
    ("BG-27", 1, "written"): (lambda f: _invoice((_line(1, allowance=D("10.00")),)), None, {"allowance": D("10.00")}),
    ("BG-27", 2, "written"): (lambda f: _invoice((_line(1, allowance=D("10.00")),)),
                              lambda f, r: _split(f, r, "BG-27", ("4.00", "6.00")), {"allowance": D("10.00")}),
    ("BG-27", 2, "reversed"): (lambda f: _invoice((_line(1, allowance=D("10.00")),)),
                               lambda f, r: _split(f, r, "BG-27", ("6.00", "4.00")), {"allowance": D("10.00")}),
    ("BG-28", 0, "written"): (lambda f: _invoice(), None, {"charge": None}),
    ("BG-28", 1, "written"): (lambda f: _invoice((_line(1, charge=D("10.00")),)), None, ("refused", "line_charge")),
    ("BG-28", 2, "written"): (lambda f: _invoice((_line(1, charge=D("10.00")),)),
                              lambda f, r: _split(f, r, "BG-28", ("4.00", "6.00")), ("refused", "line_charge")),
    ("BG-28", 2, "reversed"): (lambda f: _invoice((_line(1, charge=D("10.00")),)),
                               lambda f, r: _split(f, r, "BG-28", ("6.00", "4.00")), ("refused", "line_charge")),
    ("BG-20", 0, "written"): (lambda f: _invoice(), None, {"allowances": []}),
    ("BG-20", 1, "written"): (lambda f: _invoice(allowances=(ALLOW,)), None, {"allowances": [D("5.00")]}),
    ("BG-20", 2, "written"): (lambda f: _invoice(allowances=(ALLOW, ALLOW2)), None,
                              {"allowances": [D("5.00"), D("3.00")]}),
    ("BG-20", 2, "reversed"): (lambda f: _invoice(allowances=(ALLOW2, ALLOW)), None,
                               {"allowances": [D("3.00"), D("5.00")]}),
    ("BG-21", 0, "written"): (lambda f: _invoice(), None, {"charges": []}),
    ("BG-21", 1, "written"): (lambda f: _invoice(allowances=(CHARGE,)), None, {"charges": [D("5.00")]}),
    ("BG-21", 2, "written"): (lambda f: _invoice(allowances=(CHARGE, CHARGE2)), None,
                              {"charges": [D("5.00"), D("3.00")]}),
    ("BG-21", 2, "reversed"): (lambda f: _invoice(allowances=(CHARGE2, CHARGE)), None,
                               {"charges": [D("3.00"), D("5.00")]}),
    ("BG-23", 0, "written"): (lambda f: _invoice(), lambda f, r: _remove_all(f, r, "BG-23"), ("refused", None)),
    ("BG-23", 1, "written"): (lambda f: _invoice(), None, {"groups": [D(21)]}),
    ("BG-23", 2, "written"): (lambda f: _invoice(_two_lines()), None, {"groups": [D(21), D(10)]}),
    ("BG-23", 2, "reversed"): (lambda f: _invoice(_two_lines()), lambda f, r: _reverse(f, r, "BG-23"),
                               {"groups": [D(10), D(21)]}),
    ("BT-110", 0, "written"): (lambda f: _invoice(), lambda f, r: _remove_all(f, r, "BT-110"), ("refused", None)),
    ("BT-110", 1, "written"): (lambda f: _invoice(), None, {"tax_total": D("21.00")}),
    ("BT-110", 2, "written"): (lambda f: _invoice(), lambda f, r: _second(f, r, "BT-110", before=False),
                               {"tax_total": D("21.00")}),
    ("BT-110", 2, "reversed"): (lambda f: _invoice(), lambda f, r: _second(f, r, "BT-110", before=True),
                                {"tax_total": D("21.00")}),
    ("BT-31", 0, "written"): (lambda f: _invoice(seller_id=None), None, {"seller": None}),
    ("BT-31", 1, "written"): (lambda f: _invoice(), None, {"seller": VAT}),
    ("BT-31", 2, "written"): (lambda f: _invoice(), lambda f, r: _second(f, r, "BT-31", before=False), {"seller": VAT}),
    ("BT-31", 2, "reversed"): (lambda f: _invoice(), lambda f, r: _second(f, r, "BT-31", before=True), {"seller": VAT}),
    ("BT-48", 0, "written"): (lambda f: _invoice(buyer_id=None), None, {"buyer": None}),
    ("BT-48", 1, "written"): (lambda f: _invoice(), None, {"buyer": "ESA87654321"}),
    ("BT-48", 2, "written"): (lambda f: _invoice(), lambda f, r: _second(f, r, "BT-48", before=False),
                              {"buyer": "ESA87654321"}),
    ("BT-48", 2, "reversed"): (lambda f: _invoice(), lambda f, r: _second(f, r, "BT-48", before=True),
                               {"buyer": "ESA87654321"}),
}
_FMT = {"ubl": ubl, "cii": cii}


def _figures(inv: Invoice) -> dict:
    return {"lines": [ln.id for ln in inv.lines], "allowance": inv.lines[0].allowance, "charge": inv.lines[0].charge,
            "allowances": [a.amount for a in inv.allowances if not a.charge],
            "charges": [a.amount for a in inv.allowances if a.charge],
            "groups": [s.rate for s in inv.tax_subtotals], "tax_total": inv.tax_total,
            "seller": inv.seller.tax_id, "buyer": inv.buyer.tax_id}


def test_every_repeatable_element_has_each_cardinality_and_order():
    """The grid itself: every element at 0, 1 and 2 and, where it can repeat, reversed."""
    for element in {e for e, _, _ in CELLS}:
        assert {(k, o) for e, k, o in CELLS if e == element} == {(0, "written"), (1, "written"), (2, "written"),
                                                                 (2, "reversed")}, element


@pytest.mark.parametrize("fmt", list(_FMT))
@pytest.mark.parametrize("cell", list(CELLS), ids=[f"{e}-x{k}-{o}" for e, k, o in CELLS])
def test_a_valid_file_reads_whatever_its_repetition_and_order(fmt, cell):
    element, cardinality, order = cell
    build, change, expected = CELLS[cell]
    root = fromstring(_FMT[fmt].write(build(fmt)))
    if change:
        change(fmt, root)
    reached = _occurrences(fmt, root, element)
    assert len(reached) == cardinality, f"cell unreached: {len(reached)} occurrences of {element} in the file"
    data = tostring(root)
    if isinstance(expected, tuple):
        with pytest.raises(Unreadable) as refused:
            check(_FMT[fmt].read(data))
        if expected[1]:
            assert refused.value.refusal["message_key"] == f"exchange.unreadable.{expected[1]}", refused.value.refusal
        return
    inv = _FMT[fmt].read(data)
    check(inv)
    figures = _figures(inv)
    assert {k: figures[k] for k in expected} == expected
