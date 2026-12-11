"""A document or list line's quantity sent as text is read by the one money reader (through the
request number type's reader): 12_50, an exponent or a non-finite word is refused naming the line,
never read as another number; 1,250 is 1250."""
from __future__ import annotations

import pytest
from fastapi import HTTPException

from celerp_docs.routes import _check_line_quantity

HOSTILE = ["12_50", "nan", "inf", "-Infinity", "1e3", "12 50", "abc"]


@pytest.mark.parametrize("text", HOSTILE)
def test_a_line_quantity_sent_as_text_that_is_no_number_is_refused(text):
    with pytest.raises(HTTPException) as refused:
        _check_line_quantity(text, None, {}, require_positive=True, label="line 1")
    assert refused.value.status_code == 422


@pytest.mark.parametrize("text", ["1,250", "2.5", 3])
def test_a_line_quantity_is_read_as_written(text):
    _check_line_quantity(text, None, {}, require_positive=True, label="line 1")
