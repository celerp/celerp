"""What a migration expects each payment of a foreign document to clear is what Celerp books."""

from decimal import Decimal as D

import pytest

from celerp.importers.adapters.base import OpenBalances


@pytest.mark.parametrize("posted, total, currency, rate, payments, cleared", [
    # 100.00 at 0.785 is 78.50; the parts convert to 26.16 + 26.16 + 26.17 = 78.49.
    ("78.50", "100.00", "USD", "0.785", ["33.33", "33.33", "33.34"], ["26.16", "26.16", "26.18"]),
    # 10.03 at 0.5 is 5.02 and the parts convert to exactly that: nothing to add.
    ("5.02", "10.03", "USD", "0.5", ["5.01", "5.02"], ["2.51", "2.51"]),
    # Still owed: a part converts on its own, nothing is taken ahead.
    ("5.02", "10.03", "USD", "0.5", ["10.00"], ["5.00"]),
    # Further off than rounding can be: booked as converted.
    ("6.00", "10.00", "USD", "0.5", ["10.00"], ["5.00"]),
    # The books' own currency.
    ("10.00", "10.00", "GBP", "1", ["4.00", "6.00"], ["4.00", "6.00"]),
])
def test_the_last_payment_takes_what_is_left(posted, total, currency, rate, payments, cleared):
    balances = OpenBalances("GBP")
    balances.post("doc", D(posted), D(total), currency)
    assert [balances.settle("doc", D(p), D(rate)) for p in payments] == [D(c) for c in cleared]
