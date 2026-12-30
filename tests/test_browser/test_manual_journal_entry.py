# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary
"""
Browser test: the manual journal entry journey end to end.

Proves:
1. The Journal tab renders with a New entry action.
2. The entry form's balance chip flips to Balanced as amounts are typed.
3. Posting lands back on the Journal tab with the entry visible.
4. A line posted with a party reaches that party's statement.
5. Voiding the entry marks it voided on the journal.
6. Foreign currency is collapsed out of the way until it is asked for.
7. Each line converts at its own rate, and an entry that does not balance in
   the company currency is refused rather than plugged.
8. The selection toolbar counts entries, not the postings under them.
9. Voiding a selection asks first, then voids every entry in it at once.
10. The entry just posted lands on screen and stays there through a real resize, whether its
    table box or the page scrolls, until the reader scrolls themselves.
"""
from __future__ import annotations

import uuid

import pytest
from playwright.sync_api import expect

from .conftest import answer_in_app, answer_confirms, css_class

pytestmark = pytest.mark.browser


@pytest.fixture(scope="module")
def seeded_chart(api):
    r = api.post("/accounting/chart/seed")
    assert r.status_code in (200, 409), f"Chart seed failed: {r.text}"


@pytest.fixture
def own_books(fresh_company):
    """A company of its own with a seeded chart and a contact: the journal opens on its newest
    page, and on the shared company other tests' newer entries would push a journey's own away."""
    r = fresh_company.post("/accounting/chart/seed")
    assert r.status_code in (200, 409), f"Chart seed failed: {r.text}"
    r = fresh_company.post("/crm/contacts", json={"name": "Browser Party Co", "contact_type": "customer"})
    assert r.status_code == 200, r.text
    return r.json()["id"]


@pytest.fixture(scope="module")
def two_posted_entries(api, seeded_chart):
    """Two hand-posted entries, and the search term that isolates them.

    Posted through the API rather than the form: these tests are about selecting
    and voiding, and the form has its own journey above. Both carry a tag of
    their own in the memo, which the tests search on, so what the page holds is
    these two entries and nothing else the suite happened to post that day.
    """
    tag = f"bulkvoid{uuid.uuid4().hex[:8]}"
    ids = []
    for amount in ("11.11", "22.22"):
        r = api.post("/accounting/journal-entries", json={
            "ts": "2026-06-20", "memo": f"Browser bulk void {tag} {amount}",
            "entries": [{"account": "6200", "debit": float(amount), "credit": 0},
                        {"account": "1111", "debit": 0, "credit": float(amount)}],
            "idempotency_token": uuid.uuid4().hex})
        assert r.status_code == 200, r.text
        ids.append(r.json()["je_id"])
    return tag, ids


def _pick_account(page, idx: int, code: str) -> None:
    """Choose the account on journal line `idx`.

    Scoped to that line's own account cell rather than counting comboboxes down
    the page: every line carries a party picker as well, so an index into all of
    them lands on the wrong control.
    """
    cell = page.locator("#je-lines tr").nth(idx).locator("td").first
    box = cell.locator(".combobox-input")
    box.click()
    cell.locator(".combobox-list.open").wait_for(state="visible", timeout=3000)
    box.fill(code)
    opt = cell.locator(f'.combobox-list.open .combobox-option[data-value="{code}"]').first
    opt.wait_for(state="visible", timeout=3000)
    opt.click()


def _pick_party(page, idx: int, contact_id: str, name: str) -> None:
    """Choose the party on journal line `idx`, the cell next to the account."""
    cell = page.locator("#je-lines tr").nth(idx).locator("td").nth(1)
    box = cell.locator(".combobox-input")
    box.click()
    cell.locator(".combobox-list.open").wait_for(state="visible", timeout=3000)
    box.fill(name)
    opt = cell.locator(
        f'.combobox-list.open .combobox-option[data-value="{contact_id}"]').first
    opt.wait_for(state="visible", timeout=5000)
    opt.click()


def _pick_currency(page, idx: int, code: str) -> None:
    """Choose the currency on journal line `idx`, in the cell after the credit."""
    cell = page.locator("#je-lines tr").nth(idx).locator("td").nth(4)
    box = cell.locator(".combobox-input")
    box.click()
    cell.locator(".combobox-list.open").wait_for(state="visible", timeout=3000)
    box.fill(code)
    opt = cell.locator(f'.combobox-list.open .combobox-option[data-value="{code}"]').first
    opt.wait_for(state="visible", timeout=3000)
    opt.click()


def _clear_currency(page, idx: int) -> None:
    """Empty the currency on journal line `idx`, making it a company-currency line."""
    cell = page.locator("#je-lines tr").nth(idx).locator("td").nth(4)
    cell.locator(".combobox-input").fill("")
    page.fill(f'#je-lines [name="rate_{idx}"]', "")


def test_manual_je_post_and_void_journey(page, ui_server, own_books):
    party = own_books
    page.goto(f"{ui_server}/accounting/journal/new", wait_until="domcontentloaded")
    page.wait_for_selector("#je-lines", timeout=10000)

    # Foreign currency is a reveal, not a column set everybody carries: an
    # accountant who never posts in another currency sees the form they always
    # saw, and the currency and rate cells are not on it until they ask.
    assert page.locator("#je-lines tr").first.locator("td").nth(4).is_hidden()

    page.fill('input[name="ts"]', "2026-06-15")
    page.fill('input[name="memo"]', "Browser test adjustment")

    # Two rows render by default; fill account + amount on each. Options are
    # targeted by data-value: clicking .first races the filter re-render.
    # Receivables against sales, with the customer named on the receivable line,
    # which is the entry a party picker exists for.
    _pick_account(page, 0, "1120")
    _pick_party(page, 0, party, "Browser Party Co")
    page.fill('#je-lines [name="debit_0"]', "42.50")

    chip = page.locator("#je-balance-chip")
    expect(chip).to_have_class(css_class("val-chip--alert"))

    _pick_account(page, 1, "4100")
    page.fill('#je-lines [name="credit_1"]', "42.50")
    page.wait_for_function(
        "document.getElementById('je-balance-chip').className === 'val-chip'", timeout=3000)

    page.click('button[type="submit"]')
    page.wait_for_url("**/accounting?tab=journal*", timeout=10000)
    page.wait_for_selector("text=Browser test adjustment", timeout=10000)

    # The party chosen on the form is what puts the line on that customer's
    # statement; without it the amount sits in the control account and on
    # nobody's statement.
    page.goto(f"{ui_server}/reports/statement?from=2026-01-01&to=2026-12-31"
              f"&account=c:{party}", wait_until="domcontentloaded")
    page.wait_for_selector("text=Browser test adjustment", timeout=10000)

    page.goto(f"{ui_server}/accounting?tab=journal", wait_until="domcontentloaded")
    page.wait_for_selector("text=Browser test adjustment", timeout=10000)

    # Void: tick this entry's own row and act through the selection toolbar. The
    # journal is newest-first and shared with every other entry the suite has
    # posted, so tick by this entry's memo rather than the first box on the page.
    row = page.locator("tr", has_text="Browser test adjustment").first
    row.locator(".bulk-select").check()
    bar = page.locator(".bulkbar").first
    bar.locator(".bulk-action-select").select_option("void")
    reason = bar.locator(".bulk-field--reason")
    reason.wait_for(state="visible", timeout=3000)
    reason.fill("browser test cleanup")
    # Confirm asks before it strikes: a mis-ticked box is caught here, not after.
    bar.locator(".bulk-apply").click()
    answer_in_app(page)
    page.wait_for_selector("tr.payment-voided .badge--void", timeout=10000)


def test_manual_je_fx_journey_converts_per_line_and_refuses_to_plug(
    page, ui_server, own_books
):
    """The foreign-currency journey.

    Each line converts at its own rate and shows what it will post before it
    posts. When the converted figures do not foot, nothing is written to make
    them foot: the gap is named, the entry is refused, and the difference line
    is the author's own to write.
    """
    page.goto(f"{ui_server}/accounting/journal/new", wait_until="domcontentloaded")
    page.wait_for_selector("#je-lines", timeout=10000)

    page.fill('input[name="ts"]', "2026-06-16")
    page.fill('input[name="memo"]', "Browser test foreign entry")

    # Opening the reveal is what puts the per-line currency and rate cells on
    # the form; this fixture's company is USD, so EUR is a foreign line.
    page.locator("details.je-fx-reveal summary").first.click()
    page.wait_for_selector("#je-lines tr td:nth-child(5):visible", timeout=3000)

    # Three foreign debits against one credit: they foot in EUR but not once
    # each line converts, which is exactly the case that used to be plugged.
    page.click('button:has-text("Add line")')
    page.click('button:has-text("Add line")')
    for idx, (code, amount) in enumerate(
        [("6100", "33.33"), ("6200", "33.33"), ("6300", "33.34")]
    ):
        _pick_account(page, idx, code)
        page.fill(f'#je-lines [name="debit_{idx}"]', amount)
    _pick_account(page, 3, "1111")
    page.fill('#je-lines [name="credit_3"]', "100.00")

    # One currency typed once: the rest of the lines pick it up, so an entry in
    # a single foreign currency is not four identical decisions.
    _pick_currency(page, 0, "EUR")
    page.fill('#je-lines [name="rate_0"]', "3.0025")
    page.wait_for_function(
        "document.querySelector('#je-lines [name=\"rate_3\"]').value === '3.0025'",
        timeout=3000,
    )

    # The book columns show what will actually be posted, before posting.
    page.wait_for_function(
        "Array.from(document.querySelectorAll('.je-base-debit, .je-base-credit'))"
        ".some(function(c) { return c.textContent.indexOf('100.07') !== -1; })",
        timeout=3000,
    )
    # GDR 2d: the gap is named where it can still be fixed, with the side that
    # is short and the amount, in the currency the books are kept in.
    note = page.locator("#je-imbalance-note")
    page.wait_for_function(
        "document.getElementById('je-imbalance-note').textContent.indexOf('0.01') !== -1",
        timeout=3000,
    )
    assert "Debit" in note.text_content()
    assert "6960" not in note.text_content(), "nothing names an account to post to"

    # Posting anyway is refused, and the refusal names the same gap. Nothing is
    # written to the books to make the entry foot.
    page.click('button[type="submit"]')
    page.wait_for_selector("text=doesn't balance in USD", timeout=10000)
    assert page.locator('#je-lines [name="debit_0"]').input_value() == "33.33", \
        "a refused entry comes back with what was typed, not an empty form"

    # The author writes the difference line themselves, in the company currency.
    # A refusal re-renders the whole page, and the script that builds a new row is
    # parsed after the button that calls it, so the refusal text being on screen
    # does not yet mean the button does anything. Wait for the parse to finish.
    page.wait_for_load_state("domcontentloaded")
    page.click('button:has-text("Add line")')
    _pick_account(page, 4, "6960")
    _clear_currency(page, 4)
    page.fill('#je-lines [name="debit_4"]', "0.01")
    page.wait_for_function(
        "document.getElementById('je-balance-chip').className === 'val-chip'", timeout=3000)

    page.click('button[type="submit"]')
    page.wait_for_url("**/accounting?tab=journal*", timeout=10000)
    page.wait_for_selector("text=Browser test foreign entry", timeout=10000)
    # The typed foreign figure and the rate ride the line they were typed on.
    page.wait_for_selector("text=3.0025", timeout=10000)


def test_journal_bulk_toolbar_counts_entries_not_postings(
    page, ui_server, two_posted_entries
):
    """An entry is one thing to void, however many postings it is made of.

    The journal shows an entry row and then a row per posting under it, so a
    toolbar counting rows would offer to void six things where there are two.
    """
    tag, _ = two_posted_entries
    page.goto(f"{ui_server}/accounting?from=2026-06-20&to=2026-06-20&q={tag}",
              wait_until="domcontentloaded")
    page.wait_for_selector("#journal-table", timeout=10000)

    boxes = page.locator("#journal-table .bulk-select")
    rows = page.locator("#journal-table tbody tr")
    assert boxes.count() == 2, f"Expected a box per entry, got {boxes.count()}"
    assert rows.count() > boxes.count(), (
        f"Expected postings to be rows too, got {rows.count()} rows for "
        f"{boxes.count()} entries"
    )

    bar = page.locator("#bulkbar-journal-table")
    # The action list is usable before anything is ticked so its options can be read (GDR 2e).
    assert not bar.locator(".bulk-action-select").is_disabled(), \
        "the action list should be usable with nothing selected"

    page.locator("#journal-table thead .bulk-select-all").click()
    assert bar.locator(".bulk-count").inner_text().strip() == "2 selected"
    assert not bar.locator(".bulk-action-select").is_disabled()


def test_journal_bulk_void_confirms_then_posts(page, ui_server, api, two_posted_entries):
    """Voiding a selection asks once, then voids the whole selection in place.

    A void cannot be undone, so the count is named before anything is written.
    Afterwards the page swaps the table it posted from rather than reloading, and
    says what happened.
    """
    tag, je_ids = two_posted_entries
    page.goto(f"{ui_server}/accounting?from=2026-06-20&to=2026-06-20&q={tag}",
              wait_until="domcontentloaded")
    page.wait_for_selector("#journal-table", timeout=10000)
    for je_id in je_ids:
        page.locator(f'#journal-table .bulk-select[value="{je_id}"]').check()

    bar = page.locator("#bulkbar-journal-table")

    dialogs = []
    answer_confirms(page, lambda question: dialogs.append(question) or True)

    # The optional reason stays hidden below the bar until void is chosen, then
    # appears with its own confirm rather than firing the instant void is picked.
    reason = bar.locator('.bulk-field[name="reason"]')
    assert not reason.is_visible(), "the reason field showed before void was chosen"
    bar.locator(".bulk-action-select").select_option("void")
    reason.wait_for(state="visible", timeout=3000)
    reason.fill("Duplicate batch")
    bar.locator(".bulk-apply").click()

    page.wait_for_selector(".toast-container .toast", timeout=10000)
    assert len(dialogs) == 1, f"Expected one confirm, got {dialogs}"
    assert "2" in dialogs[0], f"the confirm did not name the count: {dialogs[0]!r}"
    assert "2" in page.locator(".toast-container .toast").inner_text()
    assert "from=2026-06-20" in page.url, "the void reloaded the page instead of swapping"

    # Both entries are voided, with the reason typed in the bar, and both rows say
    # so where they stood.
    assert page.locator("#journal-table tr.payment-voided .badge--void").count() == 2
    entries = api.get("/accounting/journal",
                      params={"date_from": "2026-06-20", "date_to": "2026-06-20",
                              "q": tag}).json()
    voided = {e["je_id"]: e for e in entries["entries"]}
    assert sorted(voided) == sorted(je_ids), f"Expected both entries back, got {list(voided)}"
    for je_id in je_ids:
        assert voided[je_id]["status"] == "void", voided[je_id]
        assert voided[je_id].get("void_reason") == "Duplicate batch", voided[je_id]


def _post_entries(company, ts: str, memo: str, n: int) -> None:
    for i in range(n):
        r = company.post("/accounting/journal-entries", json={
            "ts": ts, "memo": f"{memo} {i}",
            "entries": [{"account": "6200", "debit": 1.0, "credit": 0},
                        {"account": "1111", "debit": 0, "credit": 1.0}],
            "idempotency_token": uuid.uuid4().hex})
        assert r.status_code == 200, r.text


def _post_through_the_form(page, ui_server, ts: str, memo: str) -> None:
    """Post a balanced entry through the form opened directly, and wait for the journal."""
    page.goto(f"{ui_server}/accounting/journal/new", wait_until="domcontentloaded")
    _fill_and_post(page, ts, memo)


def _post_through_new_entry(page, ui_server, d_from: str, d_to: str, ts: str, memo: str) -> None:
    """Post a balanced entry through the journal's New entry button, which carries the range the
    journal shows, and wait for the journal."""
    page.goto(f"{ui_server}/accounting?tab=journal&from={d_from}&to={d_to}", wait_until="domcontentloaded")
    page.get_by_role("link", name="New entry", exact=True).click()
    page.wait_for_url("**/accounting/journal/new?*", timeout=10000)
    _fill_and_post(page, ts, memo)


def _fill_and_post(page, ts: str, memo: str) -> None:
    page.wait_for_selector("#je-lines", timeout=10000)
    page.fill('input[name="ts"]', ts)
    page.fill('input[name="memo"]', memo)
    _pick_account(page, 0, "6200")
    page.fill('#je-lines [name="debit_0"]', "7.00")
    _pick_account(page, 1, "1111")
    page.fill('#je-lines [name="credit_1"]', "7.00")
    page.wait_for_function(
        "document.getElementById('je-balance-chip').className === 'val-chip'", timeout=3000)
    page.click('button[type="submit"]')
    page.wait_for_url("**/accounting?*", timeout=10000)


def test_a_back_dated_entry_is_on_screen_after_it_is_posted(page, ui_server, own_books, fresh_company):
    """ACC-013: the journal opens on its newest page. With a full page of newer entries, an entry
    posted with an earlier date belongs pages back; posting it lands on the page that holds it,
    with its row marked as the one just posted."""
    _post_entries(fresh_company, "2026-06-20", "Newer entry", 51)
    _post_through_the_form(page, ui_server, "2026-01-05", "Back-dated adjustment")
    row = page.locator("#journal-table tr", has_text="Back-dated adjustment")
    expect(row).to_have_count(1)
    expect(row).to_have_class(css_class("journal-row--posted"))
    expect(row).to_be_in_viewport()
    # It is the older page, not the newest one with the back-dated row added on top.
    expect(page.locator("#journal-table tr", has_text="Newer entry 50")).to_have_count(0)


_ROW_IN_VIEW = """() => {
    const row = document.getElementById('journal-posted-entry');
    const wrap = row && row.closest('.table-scroll-wrap');
    if (!wrap) return false;
    const r = row.getBoundingClientRect(), w = wrap.getBoundingClientRect();
    return r.top >= 0 && r.bottom <= window.innerHeight && r.top >= w.top && r.bottom <= w.bottom;
}"""


@pytest.mark.parametrize("width,height", [(1440, 900), (390, 844)])
def test_a_back_dated_entry_deep_in_its_page_is_scrolled_into_view(page, ui_server, own_books,
                                                                   fresh_company, width, height):
    """ACC-013: the entry just posted can sit deep in its page. On a roomy window only the rows
    scroll, inside the table's own box, which the page's fragment does not scroll: the row is
    brought into that box and the window alike. On a phone the page itself scrolls to it."""
    page.set_viewport_size({"width": width, "height": height})
    _post_entries(fresh_company, "2026-01-01", "Older entry", 25)
    _post_entries(fresh_company, "2026-06-20", "Newer entry", 25)
    _post_through_the_form(page, ui_server, "2026-03-15", "Mid-page adjustment")
    row = page.locator("#journal-posted-entry")
    expect(row).to_contain_text("Mid-page adjustment")
    page.wait_for_function(_ROW_IN_VIEW, timeout=5000)


def _row_in_view_after_settling(page) -> bool:
    """Whether the posted row is inside the window and its scroll box once the page has re-fitted:
    a refit runs on the next animation frame, so a check made at once could pass before it."""
    page.wait_for_timeout(400)
    return page.evaluate(_ROW_IN_VIEW)


def _post_deep_entry(page, ui_server, fresh_company) -> None:
    _post_entries(fresh_company, "2026-01-01", "Older entry", 25)
    _post_entries(fresh_company, "2026-06-20", "Newer entry", 25)
    _post_through_the_form(page, ui_server, "2026-03-15", "Mid-page adjustment")
    page.wait_for_function(_ROW_IN_VIEW, timeout=5000)


def test_the_posted_row_stays_in_view_when_the_window_is_resized(page, ui_server, own_books, fresh_company):
    """ACC-013: a roomy window re-fits the table box on a resize. The box keeps where it was
    scrolled to, so the entry just posted is still on screen."""
    page.set_viewport_size({"width": 1440, "height": 900})
    _post_deep_entry(page, ui_server, fresh_company)
    page.set_viewport_size({"width": 1440, "height": 860})
    assert _row_in_view_after_settling(page)


def test_the_posted_row_stays_in_view_when_the_health_banner_shows(page, ui_server, own_books, fresh_company):
    """ACC-013: the host-health banner opens above the page just after it loads and pushes the
    table box down, and the box is re-fitted after it. The entry just posted stays on screen."""
    page.route("**/health/system", lambda route: route.fulfill(json={
        "overall": "warning", "ram": {"status": "warning", "message": "Low memory"}}))
    page.set_viewport_size({"width": 1440, "height": 900})
    _post_deep_entry(page, ui_server, fresh_company)
    expect(page.locator("#sys-health-banner")).to_be_visible()
    # A later swap or resize re-fits the box under the banner, as on a live page.
    page.evaluate("document.dispatchEvent(new Event('htmx:afterSettle'))")
    assert _row_in_view_after_settling(page)


_ROW_FULLY_VISIBLE = """() => {
    // The posted row's whole box is inside the window and, when only the rows scroll, inside its
    // table box below the header that sticks to the top of it.
    const row = document.getElementById('journal-posted-entry');
    const wrap = row && row.closest('.table-scroll-wrap');
    if (!wrap) return false;
    const r = row.getBoundingClientRect();
    let top = 0, bottom = window.innerHeight;
    if (wrap.classList.contains('rows-scroll')) {
        const w = wrap.getBoundingClientRect(), head = wrap.querySelector('thead');
        top = Math.max(top, w.top + (head ? head.getBoundingClientRect().height : 0));
        bottom = Math.min(bottom, w.bottom);
    }
    return r.top >= top - 0.5 && r.bottom <= bottom + 0.5;
}"""


def _settled_view(page) -> dict:
    """Once the page has re-fitted after a resize (on the next animation frame): whether the
    posted row is fully on screen, and whether only the rows scroll."""
    page.wait_for_timeout(400)
    return {"visible": page.evaluate(_ROW_FULLY_VISIBLE),
            "rowsScroll": page.evaluate("document.querySelector('#journal-posted-entry')"
                                        ".closest('.table-scroll-wrap').classList.contains('rows-scroll')")}


@pytest.mark.parametrize("where", ["last", "mid"])
@pytest.mark.parametrize("height,rows_scroll", [(920, True), (750, False)], ids=["shrink-40", "750"])
def test_the_posted_row_stays_anchored_through_a_real_resize(page, ui_server, own_books, fresh_company,
                                                             where, height, rows_scroll):
    """ACC-013: an entry posted from New entry with a date before the journal's range widens the
    range to start at it, so it is the oldest entry there: the last row of the page, at the very
    bottom of the table box. The host-health banner opens above the page once it has loaded and
    pushes the box down. A real resize re-fits the box; the posted row stays fully on screen until
    the reader scrolls, whether the box shrinks (920) or the window gets too short for it and the
    page scrolls instead (750), and back again."""
    page.route("**/health/system", lambda route: route.fulfill(json={
        "overall": "warning", "ram": {"status": "warning", "message": "Low memory"}}))
    # 960 high: with the banner and the trail above the title (GEN-093) the rows keep their own
    # box, and still do 40px shorter.
    page.set_viewport_size({"width": 1440, "height": 960})
    if where == "last":
        _post_entries(fresh_company, "2026-05-15", "In-range entry", 40)
        ts, memo = "2026-03-10", "Oldest adjustment"
    else:
        _post_entries(fresh_company, "2026-04-10", "Older entry", 20)
        _post_entries(fresh_company, "2026-06-20", "Newer entry", 20)
        ts, memo = "2026-05-15", "Mid-page adjustment"
    _post_through_new_entry(page, ui_server, "2026-04-01", "2026-06-30", ts, memo)
    expect(page.locator("#journal-posted-entry")).to_contain_text(memo)
    if where == "last":
        page.wait_for_url("**from=2026-03-10*", timeout=5000)
        # The last entry on the page (its postings follow it, each a row of its own).
        assert page.evaluate("[...document.querySelectorAll('#journal-table tr.data-row')].pop().id") \
            == "journal-posted-entry"
    expect(page.locator("#sys-health-banner")).to_be_visible()
    page.wait_for_function(_ROW_FULLY_VISIBLE, timeout=5000)
    assert _settled_view(page) == {"visible": True, "rowsScroll": True}

    page.set_viewport_size({"width": 1440, "height": height})
    assert _settled_view(page) == {"visible": True, "rowsScroll": rows_scroll}
    # Back to the first size: from page scroll back to the rows' own box.
    page.set_viewport_size({"width": 1440, "height": 960})
    assert _settled_view(page) == {"visible": True, "rowsScroll": True}


def test_the_posted_row_is_let_go_once_the_reader_scrolls(page, ui_server, own_books, fresh_company):
    """ACC-013: the posted row is held on screen only until the reader scrolls. Scrolled away from
    it, a resize keeps them where they went rather than pulling them back to it."""
    page.set_viewport_size({"width": 1440, "height": 900})
    _post_entries(fresh_company, "2026-05-15", "In-range entry", 40)
    _post_through_new_entry(page, ui_server, "2026-04-01", "2026-06-30", "2026-03-10", "Oldest adjustment")
    page.wait_for_function(_ROW_FULLY_VISIBLE, timeout=5000)
    page.locator("#journal-table tbody tr").first.hover()
    page.mouse.wheel(0, -5000)
    page.wait_for_function("document.querySelector('#journal-posted-entry')"
                           ".closest('.table-scroll-wrap').scrollTop === 0", timeout=5000)
    page.set_viewport_size({"width": 1440, "height": 860})
    page.wait_for_timeout(400)
    assert not page.evaluate(_ROW_FULLY_VISIBLE)
