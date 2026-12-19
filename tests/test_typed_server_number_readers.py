"""Server readers of a number sent as text read it through money's one reader
(money.money_number): "12_50", an exponent, a non-finite word, a full-width digit or a word
is no number, never read as another one."""
from decimal import Decimal

import pytest

from celerp.services.line_measures import stored_sell_qty
from celerp.services.money import to_float
from celerp.services.units import _finer_than, _positive
from celerp_accounting.routes import _parse_amount
from celerp_accounting.statement_reader import _money as statement_money
from celerp_fixed_assets import upkeep

HOSTILE = ["12_50", "1e3", "nan", "inf", "abc", "１２"]


@pytest.mark.parametrize("text", HOSTILE)
def test_hostile_text_is_no_number(text):
    assert to_float(text, tolerant=True) is None
    assert stored_sell_qty(text) is None
    assert _positive(text) is False
    assert _finer_than(text + "5", 0) is False
    assert _parse_amount(text) is None
    assert statement_money(text, "USD") is None
    with pytest.raises(Exception) as refused:
        upkeep._whole(text, 0, 100000, "fixed_assets.err_lead_days_whole")
    assert getattr(refused.value, "status_code", None) == 422


def test_money_text_reads_as_written():
    assert to_float("1,250.5", tolerant=True) == 1250.5
    assert stored_sell_qty("1,250") == Decimal("1250")
    assert _positive("0.5") and _finer_than("0.125", 2)
    assert _parse_amount("1,250") == Decimal("1250")
    assert statement_money("-1,250.50", "USD") == Decimal("-1250.50")
    assert upkeep._whole("12", 1, 120, "fixed_assets.err_repeat_every_months") == 12
