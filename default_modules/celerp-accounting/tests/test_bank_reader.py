# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: MIT
"""The statement reader: OFX, tie-out, sign convention, flagged rows, period, currency,
line identity and the counterparty key a group is built on. Pure functions, no database."""

from __future__ import annotations

from decimal import Decimal

import pytest

from celerp_accounting.csv_parser import parse_bank_csv, parse_ofx, read_dates
from celerp_accounting.statement_reader import counterparty_key, review_statement
from ui.i18n import t



def _line(d, amount, desc="Line", balance=None, reference=None, **kw):
    return {"line_date": d, "description": desc, "amount": amount, "raw_balance": balance, "reference": reference, **kw}


def _held(review: dict, indices=None, statement="2025-12-31") -> list[dict]:
    """The lines of ``review`` at ``indices`` (every line by default) as the bank holds them."""
    picked = range(len(review["lines"])) if indices is None else indices
    return [{**review["lines"][i], "statement": statement} for i in picked]


def _review(header, lines, **kw):
    kw.setdefault("bank_currency", "USD")
    return review_statement({"currency": "USD", **header}, lines, **kw)


_HEADER = {"period_start": "2026-01-01", "period_end": "2026-01-31", "opening_balance": "100.00"}


def test_tie_out_names_first_failing_line():
    lines = [_line("2026-01-02", "-10.00", balance="90.00"), _line("2026-01-03", "-5.00", balance="80.00"),
             _line("2026-01-04", "-5.00", balance="75.00")]
    out = _review({**_HEADER, "closing_balance": "80.00"}, lines)
    assert out["tie"]["ok"] is False
    assert out["tie"]["first_break"] == 1
    assert out["blocking"]


def test_card_statement_sign_flipped_and_stated():
    lines = [_line("2026-01-02", "25.00", "COFFEE"), _line("2026-01-05", "75.00", "HOTEL")]
    out = _review({**_HEADER, "opening_balance": "0.00", "closing_balance": "-100.00"}, lines)
    assert out["tie"]["ok"] is True and out["flipped"] is True
    assert [l["amount"] for l in out["lines"]] == ["-25.00", "-75.00"]
    assert out["notices"] and "reversed" in " ".join(out["notices"]).lower()


def test_row_without_amount_blocks_import_when_the_balances_do_not_tell_it():
    parsed = parse_bank_csv(b"Date,Description,Amount\n2026-01-02,Fee,\n2026-01-03,Wire,50\n")
    assert parsed["lines"][0]["amount"] is None
    assert parsed["lines"][0]["flags"] == ["no_amount"]
    out = _review({**_HEADER, "closing_balance": "175.00"}, parsed["lines"])
    assert any(b["code"] == "no_amount" and b["line"] == 0 for b in out["blocking"])


@pytest.mark.parametrize("cells", ['"12,50",', ',"12,50"', '"12,50","5.00"', '"1.234,56",'])
def test_a_debit_or_credit_that_states_no_figure_leaves_its_row_unread(cells):
    """A decimal comma in a debit or credit cell is no figure (money.money_number): the row is read
    as missing and blocks, never as 1250 nor as the other column alone."""
    parsed = parse_bank_csv(f"Date,Description,Debit,Credit\n2026-01-02,Fee,{cells}\n".encode())
    assert parsed["lines"][0]["amount"] is None and parsed["lines"][0]["flags"] == ["no_amount", "amount_unread"], parsed["lines"]


def test_a_statement_amount_is_read_as_typed_with_its_marks():
    rows = ['"1,234.56"', '"(12.50)"', '"+12.50"', '"$ 1,000"', '"-0.50"', '"$ (12.50)"']
    parsed = parse_bank_csv(("Date,Description,Amount\n" + "".join(f"2026-01-02,X,{r}\n" for r in rows)).encode())
    assert [l["amount"] for l in parsed["lines"]] == ["1234.56", "-12.50", "12.50", "1000", "-0.50", "-12.50"]


@pytest.mark.parametrize("cells, amount", [('"1,250.00",', "-1250.00"), (',"12.50"', "12.50"), ('"5.00","12.50"', "7.50")])
def test_a_debit_and_credit_are_read_as_typed(cells, amount):
    parsed = parse_bank_csv(f"Date,Description,Debit,Credit\n2026-01-02,Fee,{cells}\n".encode())
    assert parsed["lines"][0]["amount"] == amount and parsed["lines"][0]["flags"] == [], parsed["lines"]


def test_line_outside_period_blocks_import():
    out = _review({**_HEADER, "closing_balance": "90.00"}, [_line("2026-02-02", "-10.00", "LATE")])
    assert any(b["code"] == "outside_period" and b["line"] == 0 for b in out["blocking"])


def test_statement_currency_must_match_bank():
    out = _review({**_HEADER, "currency": "THB", "closing_balance": "90.00"}, [_line("2026-01-02", "-10.00")])
    block = next(b for b in out["blocking"] if b["code"] == "currency")
    assert "THB" in block["text"] and "USD" in block["text"]


def test_fingerprints_number_identical_lines_in_a_file():
    lines = [_line("2026-01-02", "-3.00", "ATM FEE"), _line("2026-01-02", "-3.00", "ATM FEE")]
    out = _review({**_HEADER, "closing_balance": "94.00"}, lines)
    a, b = (l["fingerprint"] for l in out["lines"])
    assert a != b and len(a) == 16


def test_a_line_held_with_its_running_balance_is_a_confirmed_duplicate():
    lines = [_line("2026-01-02", "-10.00", "FEE", "90.00")]
    first = _review({**_HEADER, "closing_balance": "90.00"}, lines)
    line = _review({**_HEADER, "closing_balance": "90.00"}, lines, known=_held(first, statement="2026-01-31"))["lines"][0]
    assert line["duplicate"] == t("acct.recon_duplicate_of", date="2026-01-31")
    assert line["ticked"] is False and line["repeats"] is None


def test_a_second_identical_transaction_without_balance_or_fitid_is_left_for_review_and_importable():
    lines = [_line("2026-01-02", "-10.00", "FEE")]
    first = _review({**_HEADER, "closing_balance": "90.00"}, lines)
    line = _review({**_HEADER, "closing_balance": "90.00"}, lines, known=_held(first, statement="2026-01-31"))["lines"][0]
    assert line["duplicate"] is False and line["probable"] is True and line["repeats"] == "2026-01-31"
    assert line["ticked"] is False and line["fingerprint"] != first["lines"][0]["fingerprint"]


def test_a_statement_read_again_with_running_balances_is_a_duplicate_line_for_line():
    header = {**_HEADER, "closing_balance": "84.00"}
    lines = [_line("2026-01-02", "-3.00", "ATM FEE", "97.00"), _line("2026-01-02", "-3.00", "ATM FEE", "94.00"),
             _line("2026-01-03", "-10.00", "SHOP", "84.00")]
    first = _review(header, lines)
    again = _review(header, lines, known=_held(first))
    assert [bool(l["duplicate"]) for l in again["lines"]] == [True, True, True]
    assert [l["fingerprint"] for l in again["lines"]] == [l["fingerprint"] for l in first["lines"]]


def test_a_fitid_read_again_is_a_duplicate_and_another_fitid_is_a_new_line():
    ofx = [_line("2026-01-02", "-10.00", "FEE", reference="F1", source="ofx"),
           _line("2026-01-02", "-10.00", "FEE", reference="F2", source="ofx")]
    first = _review({**_HEADER, "closing_balance": "80.00"}, ofx[:1] + [_line("2026-01-05", "-10.00", "X")])
    again = _review({**_HEADER, "closing_balance": "80.00"}, ofx, known=_held(first, [0]))
    assert first["lines"][0]["fitid"] == "F1" and first["lines"][0]["reference"] == "F1"
    assert bool(again["lines"][0]["duplicate"]) is True
    assert again["lines"][1]["duplicate"] is False and again["lines"][1]["probable"] is False
    assert again["lines"][1]["ticked"] is True
    sent = _review({**_HEADER, "closing_balance": "90.00"}, [_line("2026-01-02", "-10.00", "FEE", reference="INV 7",
                                                                   fitid="F1")], known=_held(first, [0]))
    assert bool(sent["lines"][0]["duplicate"]) is True and sent["lines"][0]["reference"] == "INV 7"


def test_a_fitid_match_confirms_a_duplicate_even_when_date_amount_and_description_differ():
    held = _held(_review({**_HEADER, "closing_balance": "90.00"}, [_line("2026-01-02", "-10.00", "FEE", fitid="F1")]))
    again = _review({**_HEADER, "closing_balance": "1.00"},
                     [_line("2026-02-15", "-99.00", "CORRECTED", fitid="F1")], known=held)
    assert bool(again["lines"][0]["duplicate"]) is True


def test_two_duplicates_sharing_one_fitid_keep_the_distinct_fingerprints_of_what_they_repeat():
    lines = [_line("2026-01-02", "-3.00", "ATM FEE", fitid="F1"), _line("2026-01-05", "-10.00", "SHOP", fitid="F1")]
    first = _review({**_HEADER, "closing_balance": "87.00"}, lines)
    again = _review({**_HEADER, "closing_balance": "87.00"}, lines, known=_held(first))
    assert [bool(l["duplicate"]) for l in again["lines"]] == [True, True]
    assert [l["fingerprint"] for l in again["lines"]] == [l["fingerprint"] for l in first["lines"]]


def test_two_identical_lines_against_one_held_leave_one_for_review_and_import_the_other():
    lines = [_line("2026-01-02", "-3.00", "ATM FEE"), _line("2026-01-02", "-3.00", "ATM FEE")]
    held = _held(_review({**_HEADER, "closing_balance": "97.00"}, lines[:1]))
    out = _review({**_HEADER, "closing_balance": "94.00"}, lines, known=held)
    assert [(l["duplicate"], l["probable"], l["ticked"]) for l in out["lines"]] == [(False, True, False),
                                                                                  (False, False, True)]
    fps = [l["fingerprint"] for l in out["lines"]]
    assert len(set(fps)) == 2 and held[0]["fingerprint"] not in fps


def test_a_line_another_format_read_with_balances_is_confirmed_only_where_the_evidence_names_it():
    header = {**_HEADER, "closing_balance": "80.00"}
    csv = _review(header, [_line("2026-01-02", "-10.00", "FEE", "90.00"), _line("2026-01-03", "-10.00", "SHOP", "80.00")])
    ofx = _review(header, [_line("2026-01-02", "-10.00", "FEE", reference="F1", source="ofx"),
                           _line("2026-01-03", "-10.00", "SHOP", reference="F2", source="ofx")], known=_held(csv))
    assert [(l["duplicate"], l["repeats"]) for l in ofx["lines"]] == [(False, "2025-12-31"), (False, "2025-12-31")]
    layout = _review(header, [_line("2026-01-02", "-10.00", "fee", "90.00"), _line("2026-01-03", "-10.00", "SHOP", "80.00")],
                     known=_held(csv))
    assert [bool(l["duplicate"]) for l in layout["lines"]] == [True, True]
    other = _review(header, [_line("2026-01-02", "-10.00", "FEE", "91.00")], known=_held(csv))
    assert other["lines"][0]["duplicate"] is False and other["lines"][0]["probable"] is False


def _again(header, lines, imported: list[int]):
    """``lines`` reviewed again once the lines at ``imported`` were imported by an earlier statement."""
    return _review(header, lines, known=_held(_review(header, lines), imported))


def test_overlap_ties_out_with_the_lines_already_imported():
    header = {**_HEADER, "closing_balance": "130.00"}
    out = _again(header, [_line("2026-01-05", "10.00", "DEPOSIT A", "110.00"),
                          _line("2026-01-06", "20.00", "DEPOSIT B", "130.00")], [0])
    assert out["lines"][0]["duplicate"] and out["lines"][0]["ticked"] is False
    assert out["lines"][1]["ticked"] is True
    assert out["tie"]["ok"] is True and out["blocking"] == []


def test_overlap_never_flips_the_sign_of_a_new_line():
    out = _again({**_HEADER, "closing_balance": "115.00"}, [_line("2026-01-05", "30.00", "DEPOSIT A"),
                                                            _line("2026-01-06", "-15.00", "CARD FEE")], [0])
    assert out["flipped"] is False and out["blocking"] == []
    assert [l["amount"] for l in out["lines"]] == ["30.00", "-15.00"]


def test_a_statement_that_ties_only_without_its_imported_lines_is_blocked():
    # 100 + 10 + 20 is 130, not 120: the header leaves out the line imported before.
    out = _again({**_HEADER, "closing_balance": "120.00"}, [_line("2026-01-05", "10.00", "DEPOSIT A"),
                                                            _line("2026-01-06", "20.00", "DEPOSIT B")], [0])
    assert out["flipped"] is False
    assert [b["code"] for b in out["blocking"]] == ["tie_out"]


def test_overlap_with_repeated_identical_lines_leaves_each_held_one_for_review_once():
    lines = [_line("2026-01-02", "-3.00", "ATM FEE"), _line("2026-01-02", "-3.00", "ATM FEE"),
             _line("2026-01-03", "-3.00", "ATM FEE")]
    out = _again({**_HEADER, "closing_balance": "91.00"}, lines, [0, 1])
    assert [(bool(l["duplicate"]), l["probable"], l["ticked"]) for l in out["lines"]] == [
        (False, True, False), (False, True, False), (False, False, True)]
    assert out["tie"]["ok"] is True and out["blocking"] == []


def test_card_statement_overlap_reverses_every_line_and_keeps_its_fingerprints():
    header = {**_HEADER, "opening_balance": "0.00", "closing_balance": "-100.00"}
    lines = [_line("2026-01-02", "25.00", "COFFEE", "-25.00"), _line("2026-01-05", "75.00", "HOTEL", "-100.00")]
    first = _review(header, lines)
    out = _again(header, lines, [0])
    assert out["flipped"] is True and out["blocking"] == []
    assert [l["amount"] for l in out["lines"]] == ["-25.00", "-75.00"]
    assert [l["fingerprint"] for l in out["lines"]] == [l["fingerprint"] for l in first["lines"]]
    assert out["lines"][0]["duplicate"] and not out["lines"][1]["duplicate"]


def test_pdf_and_csv_overlap_flagged_probable_duplicate():
    lines = [_line("2026-01-02", "-10.00", "Fee charged Jan"), _line("2026-01-04", "-7.00", "Other")]
    out = _review({**_HEADER, "closing_balance": "83.00"}, lines, held_counts={("2026-01-02", "-10.00"): 1})
    assert out["lines"][0]["probable"] is True and out["lines"][0]["ticked"] is False
    assert out["lines"][0]["repeats"] is None
    assert out["lines"][1]["probable"] is False and out["lines"][1]["ticked"] is True


def test_two_identical_lines_against_one_posted_entry_leave_only_one_probable():
    lines = [_line("2026-01-02", "-10.00", "Fee charged Jan"), _line("2026-01-02", "-10.00", "Fee charged Jan")]
    out = _review({**_HEADER, "closing_balance": "80.00"}, lines, held_counts={("2026-01-02", "-10.00"): 1})
    assert out["lines"][0]["probable"] is True and out["lines"][0]["ticked"] is False
    assert out["lines"][1]["probable"] is False and out["lines"][1]["ticked"] is True


_OFX_SGML = b"""OFXHEADER:100
DATA:OFXSGML
<!DOCTYPE x [<!ENTITY boom "EXPANDED">]>
<OFX><BANKMSGSRSV1><STMTTRNRS><STMTRS><CURDEF>USD
<BANKTRANLIST><DTSTART>20260101<DTEND>20260131
<STMTTRN><TRNTYPE>DEBIT<DTPOSTED>20260105<TRNAMT>-12.50<FITID>A1<NAME>&boom;<MEMO>Coffee</STMTTRN>
<STMTTRN><TRNTYPE>CREDIT<DTPOSTED>20260107120000<TRNAMT>200.00<FITID>A2<NAME>ACME LTD</STMTTRN>
</BANKTRANLIST><LEDGERBAL><BALAMT>287.50<DTASOF>20260131</LEDGERBAL></STMTRS></STMTTRNRS></BANKMSGSRSV1></OFX>
"""

_OFX_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<?OFX OFXHEADER="200" VERSION="220"?>
<!DOCTYPE OFX [<!ENTITY boom "EXPANDED">]>
<OFX><BANKMSGSRSV1><STMTTRNRS><STMTRS><CURDEF>USD</CURDEF>
<BANKTRANLIST><DTSTART>20260101</DTSTART><DTEND>20260131</DTEND>
<STMTTRN><TRNTYPE>DEBIT</TRNTYPE><DTPOSTED>20260105</DTPOSTED><TRNAMT>-12.50</TRNAMT><FITID>A1</FITID><NAME>&boom;</NAME></STMTTRN>
<STMTTRN><TRNTYPE>XFER</TRNTYPE><DTPOSTED>20260107</DTPOSTED><TRNAMT>200.00</TRNAMT><FITID>A2</FITID><NAME>ACME LTD</NAME><BANKACCTTO><ACCTID>998877665544</ACCTID></BANKACCTTO></STMTTRN>
</BANKTRANLIST><LEDGERBAL><BALAMT>287.50</BALAMT></LEDGERBAL></STMTRS></STMTTRNRS></BANKMSGSRSV1></OFX>
"""


@pytest.mark.parametrize("content", [_OFX_SGML, _OFX_XML], ids=["sgml", "xml"])
def test_ofx_sgml_and_xml_parse_without_entities(content):
    out = parse_ofx(content)
    assert out["period_start"] == "2026-01-01" and out["period_end"] == "2026-01-31"
    assert out["closing_balance"] == "287.50" and out["currency"] == "USD"
    assert [(l["line_date"], l["amount"], l["reference"]) for l in out["lines"]] == [
        ("2026-01-05", "-12.50", "A1"), ("2026-01-07", "200.00", "A2")]
    assert "EXPANDED" not in repr(out)
    assert out["lines"][0]["description"] == "&boom;" or "boom" in out["lines"][0]["description"]


def test_ofx_fitid_is_the_fingerprint_source():
    lines = parse_ofx(_OFX_XML)["lines"]
    a = _review({**_HEADER, "opening_balance": "100.00", "closing_balance": "287.50"}, lines)
    b = _review({**_HEADER, "opening_balance": "100.00", "closing_balance": "287.50"},
                [{**lines[0], "description": "renamed"}, lines[1]])
    assert [l["fingerprint"] for l in a["lines"]] == [l["fingerprint"] for l in b["lines"]]
    assert lines[1]["counterparty_account"] == "998877665544"


# Description, reference, amount -> (key, account)
_KEYS = [
    ("POS 12/01 STARBUCKS #1234 BANGKOK", None, "-4.50", ("STARBUCKS BANGKOK", None)),
    ("POS 15/01 STARBUCKS #9981 BANGKOK", None, "-6.00", ("STARBUCKS BANGKOK", None)),
    ("TRANSFER TO 1234567890 SOMCHAI", None, "-500", ("ACCT:1234567890", "1234567890")),
    ("TRANSFER FROM 9876543210", None, "800", ("ACCT:9876543210", "9876543210")),
    ("PROMPTPAY 0812345678 NOODLE SHOP", None, "-80", ("ACCT:0812345678", "0812345678")),
    ("ATM WITHDRAWAL 05/01 12:30", None, "-1000", ("SPARSE:ATM:out", None)),
    ("WITHDRAWAL", None, "-200", ("SPARSE:WITHDRAWAL:out", None)),
    ("TRANSFER", None, "300", ("SPARSE:TRANSFER:in", None)),
    ("INV-2026-0042", "INV-2026-0042", "1500", ("SPARSE:REFERENCE:in", None)),
    ("ACME LTD INV-2026-0042", "INV-2026-0042", "1500", ("ACME LTD", None)),
    ("AMAZON WEB SERVICES AWS.AMAZON.CO", None, "-120", ("AMAZON WEB SERVICES", None)),
    ("AMAZON WEB SERVICES 2026-01-03", None, "-99", ("AMAZON WEB SERVICES", None)),
    ("CARD 4111********1111 GRAB *TRIP", None, "-150", ("GRAB TRIP", None)),
    ("CARD 5500********0004 GRAB *TRIP", None, "-90", ("GRAB TRIP", None)),
    ("SALARY JAN 2026 ACME LTD", None, "3000", ("SALARY JAN ACME", None)),
    ("DIRECT DEBIT TRUE MOVE H", None, "-599", ("DIRECT DEBIT TRUE", None)),
    ("BANK FEE", None, "-25", ("BANK FEE", None)),
    ("MONTHLY SERVICE FEE", None, "-10", ("MONTHLY SERVICE FEE", None)),
    ("INTEREST CREDIT", None, "1.25", ("INTEREST CREDIT", None)),
    ("โอนเงิน 1234567890 สมชาย", None, "-700", ("ACCT:1234567890", "1234567890")),
    ("ถอนเงินสด ATM", None, "-2000", ("SPARSE:ATM:out", None)),
    ("ถอนเงิน", None, "-100", ("SPARSE:WITHDRAWAL:out", None)),
    ("ค่าธรรมเนียม", None, "-15", ("ค่าธรรมเนียม", None)),
    ("ชำระเงิน 7-ELEVEN สาขา 1234", None, "-45", ("7-ELEVEN สาขา", None)),
    ("รับโอน 5556667778", None, "900", ("ACCT:5556667778", "5556667778")),
    ("PAYPAL *SPOTIFY 402-935-7733", None, "-11.99", ("PAYPAL SPOTIFY", None)),
    ("CHQ 000123", None, "-400", ("SPARSE:CHEQUE:out", None)),
    ("DEPOSIT", None, "50", ("SPARSE:DEPOSIT:in", None)),
    ("REF 88231 UBER EATS", "88231", "-23", ("UBER EATS", None)),
    ("  uber   eats  ", None, "-17", ("UBER EATS", None)),
]


@pytest.mark.parametrize("desc,ref,amount,expected", _KEYS, ids=[k[0][:24] for k in _KEYS])
def test_counterparty_key_table(desc, ref, amount, expected):
    assert counterparty_key(desc, ref, Decimal(amount)) == expected


@pytest.mark.parametrize("bad", ["NaN", "-NaN", "sNaN", "Infinity", "-Infinity", "1e309"])
def test_a_balance_or_amount_that_is_no_number_is_unread(bad):
    """NaN and infinity parse as decimals; they are no amount, so the review reads them as
    missing, never compares them (a 500 before). A missing opening or closing balance blocks the
    import; a closing balance read as missing falls back to the last running balance, so that
    case carries none. A missing amount is worked out from the balances and marked."""
    lines = [_line("2026-01-02", "-10.00", balance="90.00")]
    for header, body in (({**_HEADER, "opening_balance": bad, "closing_balance": "90.00"}, lines),
                         ({**_HEADER, "closing_balance": bad}, [_line("2026-01-02", "-10.00")])):
        out = _review(header, body)
        assert out["blocking"] and out["tie"]["ok"] is not True, (header, body)
        assert all(l["amount"] is None or Decimal(l["amount"]).is_finite() for l in out["lines"])
    out = _review({**_HEADER, "closing_balance": "90.00"}, [_line("2026-01-02", bad)])
    assert [(l["amount"], l["flags"]) for l in out["lines"]] == [("-10.00", ["amount_derived"])]
    # A running balance is optional: one that is no number reads as none.
    out = _review({**_HEADER, "closing_balance": "90.00"}, [_line("2026-01-02", "-10.00", balance=bad)])
    assert out["lines"][0]["raw_balance"] is None


# The sign convention is decided first, from the opening, the closing and every running balance;
# every line's identity is then read from the amounts in the bank's convention.
_CARD = {**_HEADER, "opening_balance": "0.00", "closing_balance": "-100.00"}


def test_a_reversed_card_statement_with_running_balances_imports_reversed():
    out = _review(_CARD, [_line("2026-01-02", "25.00", "COFFEE", "-25.00"),
                          _line("2026-01-05", "75.00", "HOTEL", "-100.00")])
    assert out["flipped"] is True and out["blocking"] == []
    assert out["tie"] == {"ok": True, "first_break": None}
    assert [l["amount"] for l in out["lines"]] == ["-25.00", "-75.00"]


def test_a_reversed_line_without_a_counterparty_is_keyed_as_spending():
    out = _review(_CARD, [_line("2026-01-02", "100.00", "ATM", "-100.00")])
    assert out["flipped"] is True and out["lines"][0]["counterparty_key"] == "SPARSE:ATM:out"


def test_a_line_imported_from_another_format_is_a_duplicate_on_a_reversed_statement():
    bank = _review(_CARD, [_line("2026-01-05", "-100.00", "HOTEL", "-100.00")])
    card = _review(_CARD, [_line("2026-01-05", "100.00", "HOTEL", "-100.00")], known=_held(bank))
    assert card["flipped"] is True and card["lines"][0]["fingerprint"] == bank["lines"][0]["fingerprint"]
    assert card["lines"][0]["duplicate"] == t("acct.recon_duplicate_of", date="2025-12-31")
    assert card["lines"][0]["ticked"] is False
    held = _review(_CARD, [_line("2026-01-05", "100.00", "HOTEL")],
                   held_counts={("2026-01-05", "-100.00"): 1})
    assert held["lines"][0]["probable"] is True


def test_repeated_identical_lines_of_a_reversed_statement_keep_their_fingerprints_across_imports():
    lines = [_line("2026-01-02", "50.00", "ATM FEE"), _line("2026-01-02", "50.00", "ATM FEE")]
    first, again = _again(_CARD, lines, []), _again(_CARD, lines, [0, 1])
    bank = _review(_CARD, [_line("2026-01-02", "-50.00", "ATM FEE"), _line("2026-01-02", "-50.00", "ATM FEE")])
    fps = [l["fingerprint"] for l in first["lines"]]
    assert fps[0] != fps[1] and fps == [l["fingerprint"] for l in bank["lines"]]
    assert [(l["probable"], l["ticked"]) for l in again["lines"]] == [(True, False), (True, False)]
    assert not set(fps) & {l["fingerprint"] for l in again["lines"]}


def test_a_statement_that_ties_in_neither_convention_blocks_at_the_first_break_as_read():
    out = _review({**_HEADER, "closing_balance": "85.00"}, [_line("2026-01-02", "-10.00", "A", "90.00"),
                                                           _line("2026-01-03", "-5.00", "B", "80.00")])
    assert out["flipped"] is False and [l["amount"] for l in out["lines"]] == ["-10.00", "-5.00"]
    assert [(b["code"], b["line"]) for b in out["blocking"]] == [("tie_break", 1)]


def test_a_refund_is_never_the_duplicate_of_the_charge_it_mirrors():
    charge = _line("2026-01-02", "-100.00", "TRANSFER SHOP")
    first = _review({**_HEADER, "closing_balance": "0.00"}, [charge])
    out = _review({**_HEADER, "closing_balance": "100.00"}, [_line("2026-01-02", "100.00", "TRANSFER SHOP"), charge],
                  known=_held(first))
    assert out["flipped"] is False and [l["probable"] for l in out["lines"]] == [False, True]


# ── A file listed newest first ──────────────────────────────────────────────

_NEWEST_FIRST = [_line("2026-01-04", "30.00", "C", balance="115.00"), _line("2026-01-03", "-5.00", "B", balance="85.00"),
                 _line("2026-01-02", "-10.00", "A", balance="90.00")]


def _descriptions(out: dict) -> list[str]:
    return [line["description"] for line in out["lines"]]


def test_a_newest_first_statement_is_read_oldest_first_and_says_so():
    out = _review(_HEADER, _NEWEST_FIRST)
    assert out["tie"] == {"ok": True, "first_break": None} and out["blocking"] == []
    assert _descriptions(out) == ["A", "B", "C"] and out["newest_first"] is True
    assert out["header"]["closing_balance"] == "115.00" and out["flipped"] is False
    assert t("acct.recon_newest_first") in out["notices"]


def _opening(out: dict) -> tuple:
    return out["header"]["opening_balance"], out["header"]["opening_derived"]


@pytest.mark.parametrize("sign", [1, -1])
@pytest.mark.parametrize("step", [1, -1])
def test_a_missing_opening_balance_is_worked_out_from_the_running_balances_and_marked(step, sign):
    lines = [{**line, "amount": str(sign * Decimal(line["amount"]))} for line in _NEWEST_FIRST[::step]]
    out = _review({**_HEADER, "opening_balance": None}, lines)
    assert out["blocking"] == [] and _opening(out) == ("100.00", True) and out["header"]["closing_balance"] == "115.00"
    assert [(l["description"], l["amount"]) for l in out["lines"]] == [("A", "-10.00"), ("B", "-5.00"), ("C", "30.00")]
    assert t("acct.recon_opening_derived") in out["notices"]
    given = _review({**_HEADER, "opening_balance": "100.00"}, lines)
    assert _opening(given) == ("100.00", False) and t("acct.recon_opening_derived") not in given["notices"]


@pytest.mark.parametrize("header, lines", [
    ({}, [_line("2026-01-02", "100.00", "A", balance="500.00")]),  # a receipt, or card spending
    ({"closing_balance": "120.00"}, _NEWEST_FIRST),  # the closing balance given says otherwise
    ({}, [_line("2026-01-02", "-10.00", "A"), _line("2026-01-03", "-5.00", "B")]),  # no running balance
    ({}, [_line("2026-01-02", "-10.00", "A", balance="90.00"), _line("2026-01-03", "-5.00", "B", balance="80.00")]),
])
def test_an_opening_balance_that_is_not_proven_is_asked_for(header, lines):
    out = _review({**_HEADER, "opening_balance": None, **header}, lines)
    assert out["blocking"] and _opening(out) == (None, False)
    assert t("acct.recon_opening_derived") not in out["notices"]


def test_a_newest_first_card_statement_is_turned_and_its_signs_reversed():
    lines = [{**line, "amount": str(-Decimal(line["amount"]))} for line in _NEWEST_FIRST]
    out = _review(_HEADER, lines)
    assert out["blocking"] == [] and out["flipped"] is True and out["newest_first"] is True
    assert [line["amount"] for line in out["lines"]] == ["-10.00", "-5.00", "30.00"]


def test_equal_amounts_that_read_both_ways_wait_for_the_opening_balance():
    """Two fees of 5.00 with balances 90 then 95: newest first, or a card statement. Only the
    opening balance tells them apart, so nothing is turned until it is given."""
    lines = [_line("2026-01-02", "-5.00", "B", balance="90.00"), _line("2026-01-02", "-5.00", "A", balance="95.00")]
    asked = _review({**_HEADER, "opening_balance": None}, lines)
    assert [b["code"] for b in asked["blocking"]] == ["balances_missing"]
    assert _descriptions(asked) == ["B", "A"] and asked["flipped"] is False and asked["newest_first"] is False
    first = _review({**asked["header"], "opening_balance": "100.00"}, lines)
    assert first["blocking"] == [] and _descriptions(first) == ["A", "B"] and first["flipped"] is False
    card = _review({**asked["header"], "opening_balance": "85.00"}, lines)
    assert card["blocking"] == [] and card["flipped"] is True and card["newest_first"] is False


def test_a_statement_that_ties_as_read_keeps_its_order():
    lines = [_line("2026-01-04", "10.00", "B"), _line("2026-01-02", "5.00", "A")]
    out = _review({**_HEADER, "closing_balance": "115.00"}, lines)
    assert _descriptions(out) == ["B", "A"] and out["newest_first"] is False and out["notices"] == []


def test_a_break_in_every_order_blocks_as_read():
    lines = [_NEWEST_FIRST[0], {**_NEWEST_FIRST[1], "raw_balance": "84.00"}, _NEWEST_FIRST[2]]
    out = _review(_HEADER, lines)
    assert _descriptions(out) == ["C", "B", "A"] and out["newest_first"] is False
    assert [b["code"] for b in out["blocking"]] == ["tie_break"]


def test_a_line_named_by_a_block_is_the_line_shown():
    lines = [_NEWEST_FIRST[0], _NEWEST_FIRST[1], {**_NEWEST_FIRST[2], "description": "A", "reference": "R" * 400}]
    out = _review(_HEADER, lines)
    (block,) = out["blocking"]
    assert out["lines"][block["line"]]["description"] == "A" and block["params"]["n"] == 1


# ── Dates as banks write them ───────────────────────────────────────────────

def _dated(*dates: str) -> list[dict]:
    return parse_bank_csv(("Date,Description,Amount\n" + "".join(f"{d},X,1.00\n" for d in dates)).encode())["lines"]


@pytest.mark.parametrize("written, read", [
    (("28/01/2026", "03/02/2026"), ("2026-01-28", "2026-02-03")),
    (("01/28/2026", "03/02/2026"), ("2026-01-28", "2026-03-02")),
    (("28.01.26", "3.2.26"), ("2026-01-28", "2026-02-03")),
    (("28/01/2026 14:05", "03/02/2026 09:10:11"), ("2026-01-28", "2026-02-03")),
    (("28-Jan-2026", "2026/2/3", "20260204"), ("2026-01-28", "2026-02-03", "2026-02-04")),
    (("02/02/2026",), ("2026-02-02",)),
])
def test_statement_dates_are_read_in_the_order_the_file_proves(written, read):
    lines = _dated(*written)
    assert read_dates(lines) is None
    assert tuple(l["line_date"] for l in lines) == read


def test_dates_that_fit_both_ways_are_asked_and_read_as_answered():
    lines = _dated("03/02/2026", "05/02/2026")
    assert read_dates(lines) == {"kind": "date_order", "date": "03/02/2026", "day": "2026-02-03", "month": "2026-03-02"}
    assert lines[0]["line_date"] == "03/02/2026"
    assert read_dates(lines, "day") is None and [l["line_date"] for l in lines] == ["2026-02-03", "2026-02-05"]


def test_an_answer_never_overrules_a_date_that_reads_one_way():
    lines = _dated("28/01/2026", "03/02/2026")
    assert read_dates(lines, "month") is None and lines[1]["line_date"] == "2026-02-03"
    mixed = _dated("28/01/2026", "01/28/2026", "03/02/2026")
    assert read_dates(mixed)["date"] == "03/02/2026"
    read_dates(mixed, "month")
    assert [l["line_date"] for l in mixed] == ["2026-01-28", "2026-01-28", "2026-03-02"]


def test_a_line_without_a_date_takes_the_one_above_and_is_marked():
    lines = [_line("", "1.00", "A"), _line("2026-01-05", "2.00", "B"), _line("soon", "3.00", "C")]
    out = _review({"opening_balance": "0.00", "closing_balance": "6.00"}, lines)
    assert out["blocking"] == [] and [l["line_date"] for l in out["lines"]] == ["2026-01-05"] * 3
    assert [l["flags"] for l in out["lines"]] == [["date_derived"], [], ["date_derived"]]
    assert t("acct.recon_dates_derived", lines="1, 3") in out["notices"]
    assert (out["header"]["period_start"], out["header"]["period_end"]) == ("2026-01-05", "2026-01-05")


def test_a_statement_without_any_date_asks_for_its_last_day():
    lines, header = [_line("", "1.00", "A")], {"opening_balance": "0.00", "closing_balance": "1.00"}
    assert [b["code"] for b in _review(header, lines)["blocking"]] == ["period_missing"]
    given = _review({**header, "period_end": "2026-01-31"}, lines)
    assert given["blocking"] == [] and given["lines"][0]["line_date"] == "2026-01-31"


def _amounts(out: dict) -> list[tuple]:
    return [(line["amount"], line["flags"], line["ticked"]) for line in out["lines"]]


def test_an_amount_that_cannot_be_read_is_worked_out_from_the_balances_and_marked():
    lines = [_line("2026-01-02", "-10.00", "A", balance="90.00"), _line("2026-01-03", None, "B", balance="70.00"),
             _line("2026-01-04", "5.00", "C", balance="75.00")]
    for order in (lines, lines[::-1]):
        out = _review(_HEADER, order)
        assert out["blocking"] == [] and out["tie"]["ok"] is True
        assert _amounts(out) == [("-10.00", [], True), ("-20.00", ["amount_derived"], True), ("5.00", [], True)]
        assert t("acct.recon_amounts_derived", lines="2") in out["notices"]
    again = _review(out["header"], out["lines"])
    assert _amounts(again) == _amounts(out) and t("acct.recon_amounts_derived", lines="2") in again["notices"]


def test_a_card_statement_works_an_amount_out_in_the_banks_sign():
    lines = [_line("2026-01-02", "10.00", "A", balance="90.00"), _line("2026-01-03", None, "B", balance="70.00")]
    out = _review(_HEADER, lines)
    assert out["flipped"] is True and [line["amount"] for line in out["lines"]] == ["-10.00", "-20.00"]


def test_lines_the_balances_tie_without_are_listed_and_left_out():
    lines = [_line("2026-01-02", None, "Balance brought forward", balance="100.00"),
             _line("2026-01-03", "-50.00", "A", balance="50.00"), _line("2026-01-04", None, "Pending"),
             _line("2026-01-04", None, "Pending")]
    out = _review(_HEADER, lines)
    assert out["blocking"] == [] and out["newest_first"] is False
    assert _amounts(out) == [(None, ["no_amount"], False), ("-50.00", [], True), (None, ["no_amount"], False),
                             (None, ["no_amount"], False)]
    assert t("acct.recon_lines_left_out", lines="1, 3, 4") in out["notices"]


def test_a_balance_brought_forward_is_the_opening_balance():
    lines = [_line("2026-01-02", None, "Balance brought forward", balance="100.00"),
             _line("2026-01-03", "-50.00", "A", balance="50.00")]
    out = _review({**_HEADER, "opening_balance": None}, lines)
    assert out["blocking"] == [] and _opening(out) == ("100.00", True)
    assert _amounts(out) == [(None, ["no_amount"], False), ("-50.00", [], True)]


def test_a_first_line_whose_amount_cannot_be_read_gives_no_opening_balance():
    """It may have moved money: the balance after it is not the opening one."""
    parsed = parse_bank_csv(b"Date,Description,Amount,Balance\n2026-01-02,FEE,1O.00,100.00\n2026-01-03,A,-50.00,50.00\n")
    out = _review({**_HEADER, "opening_balance": None}, parsed["lines"])
    assert [b["code"] for b in out["blocking"]] == ["balances_missing"] and _opening(out) == (None, False)


def _two_columns(*rows: str) -> list[dict]:
    return parse_bank_csv("\n".join(("Date,Description,Amount,Debit,Credit,Balance", *rows)).encode())["lines"]


def test_an_amount_the_debit_or_credit_column_contradicts_is_named():
    lines = _two_columns("2026-01-02,A,10.00,10.00,,", "2026-01-03,B,-5.00,5.00,,", "2026-01-04,C,-3.00,-3.00,,",
                         "2026-01-05,D,7.00,,7.00,", "2026-01-06,E,2.00,0.00,0.00,")
    out = _review({**_HEADER, "closing_balance": "91.00"}, lines)
    assert out["blocking"] == []
    assert _amounts(out) == [("-10.00", ["amount_conflict"], True), ("-5.00", [], True), ("-3.00", [], True),
                             ("7.00", [], True), ("2.00", [], True)]
    assert t("acct.recon_amounts_conflict", lines="1") in out["notices"]


def _debit_only(*rows: str) -> list[dict]:
    return parse_bank_csv("\n".join(("Date,Description,Debit,Credit,Balance", *rows)).encode())["lines"]


@pytest.mark.parametrize("rows, closing, amounts", [
    # Every debit is printed as a negative figure: they are money out.
    (("2026-01-02,A,-10.00,,", "2026-01-03,B,-5.00,,", "2026-01-04,C,,20.00,"), "105.00",
     [("-10.00", ["debit_negative"], True), ("-5.00", ["debit_negative"], True), ("20.00", [], True)]),
    # Among positive debits a negative one takes a debit back.
    (("2026-01-02,A,10.00,,", "2026-01-03,B,-5.00,,"), "95.00",
     [("-10.00", [], True), ("5.00", ["debit_negative"], True)]),
    # The running balances prove the other direction.
    (("2026-01-02,A,10.00,,90.00", "2026-01-03,B,-5.00,,85.00"), "85.00",
     [("-10.00", [], True), ("-5.00", ["amount_derived", "debit_negative"], True)]),
])
def test_a_negative_debit_with_no_amount_beside_it_is_named(rows, closing, amounts):
    out = _review({**_HEADER, "closing_balance": closing}, _debit_only(*rows))
    assert out["blocking"] == [] and _amounts(out) == amounts
    lines = ", ".join(str(i + 1) for i, (_, flags, _) in enumerate(amounts) if "debit_negative" in flags)
    assert t("acct.recon_debits_negative", lines=lines) in out["notices"]


@pytest.mark.parametrize("balance, amount, flags", [
    ("88.00", "-12.00", ["amount_conflict"]),  # the balances agree with the amount column
    ("90.00", "-10.00", ["amount_conflict", "amount_derived"]),  # and here with the debit column
])
def test_of_two_different_amounts_the_one_the_balances_prove_is_taken(balance, amount, flags):
    lines = _two_columns(f"2026-01-02,A,-12.00,10.00,,{balance}")
    out = _review(_HEADER, lines)
    assert out["blocking"] == [] and _amounts(out) == [(amount, flags, True)]
    again = _review(out["header"], out["lines"])
    assert _amounts(again) == _amounts(out) and t("acct.recon_amounts_conflict", lines="1") in again["notices"]


@pytest.mark.parametrize("closing, amounts", [
    ("40.00", ["-10.00", None]),  # reads as a bank or a card statement, each with another amount
    ("40.00", [None, "-10.00", None]),  # two amounts share the difference
])
def test_an_amount_the_balances_do_not_prove_blocks_and_is_not_invented(closing, amounts):
    out = _review({**_HEADER, "closing_balance": closing}, [_line("2026-01-02", a, f"L{i}") for i, a in enumerate(amounts)])
    named = [b["line"] for b in out["blocking"] if b["code"] == "no_amount"]
    assert named == [i for i, a in enumerate(amounts) if a is None]
    assert all(out["lines"][i]["amount"] is None for i in named)
