# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary
"""GEN-110: the topbar language picker. Typing replaces the shown language instead of
adding to it, and a language is found by its English name as well as its native one."""
import pytest

pytestmark = pytest.mark.browser


def _visible_options(page) -> list[str]:
    return page.evaluate("""() => [...document.querySelectorAll('.lang-switcher-wrap .combobox-option')]
        .filter(o => o.style.display !== 'none' && !o.classList.contains('combobox-option--empty'))
        .map(o => o.dataset.value)""")


def _open_picker(page, ui_server):
    page.goto(f"{ui_server}/dashboard", wait_until="domcontentloaded")
    page.context.clear_cookies(name="celerp_lang")
    page.reload(wait_until="domcontentloaded")
    combo = page.locator(".lang-switcher-wrap .combobox-input")
    from playwright.sync_api import expect
    expect(combo).to_have_value("English")
    return combo


def test_typing_into_the_picker_replaces_the_shown_language(page, ui_server):
    """Clicking the box showing "English" and typing "Thai" searches "Thai", not "EnglishThai",
    and leaving without a pick puts "English" back."""
    from playwright.sync_api import expect
    combo = _open_picker(page, ui_server)
    combo.click()
    page.keyboard.type("Thai")
    expect(combo).to_have_value("Thai")
    page.locator(".global-search-input").click()
    expect(combo).to_have_value("English")
    # Focus by keyboard selects the text the same way.
    combo.focus()
    page.keyboard.type("Deu")
    expect(combo).to_have_value("Deu")
    page.keyboard.press("Escape")


@pytest.mark.parametrize("typed,code", [("Thai", "th"), ("German", "de"), ("ไทย", "th"), ("deutsch", "de")])
def test_the_picker_finds_a_language_by_its_english_or_native_name(page, ui_server, typed, code):
    from playwright.sync_api import expect
    combo = _open_picker(page, ui_server)
    combo.click()
    page.keyboard.type(typed)
    expect(page.locator(f'.lang-switcher-wrap .combobox-option[data-value="{code}"]')).to_be_visible()
    assert _visible_options(page) == [code], _visible_options(page)
    expect(page.locator(".lang-switcher-wrap .combobox-option--empty")).to_be_hidden()
    page.keyboard.press("Escape")
    expect(combo).to_have_value("English")
