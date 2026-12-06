"""The module update card's text, run in the browser."""
from __future__ import annotations

import pytest

pytestmark = pytest.mark.browser


def test_update_card_text_for_a_held_update(browser):
    """[S8] The update card's failure text, run in the browser with the shell's English strings,
    names the version, the reason, the held taxpayers, the differences and the next step."""
    from ui.components.shell import _NOTIFICATION_JS, _shell_js_i18n

    start = _NOTIFICATION_JS.index("function resultText(r) {")
    depth, end = 0, start
    for end in range(_NOTIFICATION_JS.index("{", start), len(_NOTIFICATION_JS)):
        depth += {"{": 1, "}": -1}.get(_NOTIFICATION_JS[end], 0)
        if depth == 0:
            break
    i18n = _shell_js_i18n("en")
    held = {"ok": False, "outcome": "failed", "to": "9.8.7", "reason": "fiscal_held", "detail": "",
            "taxpayers": ["Taxpayer One"], "differences": ["invoice", "return"]}
    page = browser.new_page()
    try:
        text = page.evaluate(
            "([src, i18n, r]) => { window.__shellI18n = i18n; return new Function('i18n', 'r', src"
            " + '; return resultText(r);')(i18n, r); }",
            [_NOTIFICATION_JS[start:end + 1], i18n, held])
    finally:
        page.close()
    assert text.startswith(i18n["updateResultFailed"].split("{")[0]), text
    for part in ("9.8.7", i18n["updateReasons"]["fiscal_held"], "Taxpayer One", "invoice, return",
                 i18n["updateHeldNext"]):
        assert part in text, (part, text)
