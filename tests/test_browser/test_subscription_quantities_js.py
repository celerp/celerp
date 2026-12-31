"""The Quantities form of a subscription posts only the lines the person typed a quantity for.

A line left empty keeps its quantity and the changes already planned for it, so its box must
never post. A typed quantity posts even when it is today's: that is how a planned change is put
back from a later date."""
import json
from datetime import date

import pytest
from fasthtml.common import to_xml

from ui.routes.subscriptions import _quantities_section

pytestmark = pytest.mark.browser

_CONFIG = """() => {
  const e = new CustomEvent('htmx:configRequest', {bubbles: true, detail: {
    elt: document.querySelector('form[data-quantities]'), parameters: {}}});
  e.detail.elt.dispatchEvent(e);
  return e.detail.parameters.quantities;
}"""


@pytest.mark.parametrize("typed, posted", [
    ({}, {}),
    ({"b": "2"}, {"b": "2"}),
    ({"a": "1"}, {"a": "1"}),
    ({"a": "0", "b": "2.5"}, {"a": "0", "b": "2.5"}),
])
def test_only_the_typed_lines_post(playwright, typed, posted):
    sub = {"line_items": [{"line_id": i, "description": i.upper(), "quantity": 1} for i in ("a", "b")]}
    browser = playwright.chromium.launch()
    try:
        page = browser.new_page()
        page.set_content(to_xml(_quantities_section("doc:SUB-1", sub, date(2026, 4, 5), {})))
        for line, quantity in typed.items():
            page.fill(f'.amend-qty[data-line="{line}"]', quantity)
        assert json.loads(page.evaluate(_CONFIG)) == posted
    finally:
        browser.close()
