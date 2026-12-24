"""Every Stripe field a refusal names has its text in the catalog (doc_service._stripe_int)."""
from datetime import date
from zoneinfo import ZoneInfo

import pytest

from celerp_docs.doc_service import StripeListed, _stripe_day, _stripe_int
from celerp_subscriptions.stripe_link import _ends
from ui.i18n import refusal_text

UTC = ZoneInfo("UTC")


def _refused(call) -> str:
    with pytest.raises(StripeListed) as refused:
        call()
    return refusal_text(refused.value.detail)


def test_a_field_label_the_catalog_does_not_hold_is_refused_even_for_a_good_value():
    with pytest.raises(LookupError):
        _stripe_int(1700000000, "end date")
    with pytest.raises(LookupError):
        _stripe_day(1700000000, UTC, "no_such_field")


@pytest.mark.parametrize("sub, field", [
    ({"status": "canceled", "ended_at": "1700000000"}, "end date"),
    ({"status": "active", "cancel_at": "1700000000"}, "cancel date"),
    ({"status": "active", "cancel_at_period_end": True,
      "items": {"data": [{"current_period_end": "1700000000"}]}}, "period end"),
])
def test_a_subscription_end_stripe_gives_as_no_integer_is_refused_naming_its_field(sub, field):
    assert _refused(lambda: _ends(sub, UTC, date(2026, 1, 1))) == f"Stripe gives no usable {field}"


@pytest.mark.parametrize("what, field", [
    ("amount", "amount"), ("service_period", "service period"), ("finalize_date", "finalize date"),
    ("due_date", "due date"), ("credit_note_date", "credit memo date"), ("end_date", "end date"),
    ("cancel_date", "cancel date"), ("period_start", "period start"), ("period_end", "period end"),
    ("trial_end", "trial end"), ("billing_date", "billing date"),
])
def test_each_stripe_field_reads_by_name_in_its_refusal(what, field):
    assert _refused(lambda: _stripe_day("1700000000", UTC, what)) == f"Stripe gives no usable {field}"
