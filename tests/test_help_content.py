"""Every shipped first-party and core help page passes the mechanical content checks."""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from celerp.connectors import all_connectors
from celerp.help import checks

REPO_ROOT = Path(__file__).resolve().parent.parent

# The help viewer's own interface strings; help page prose never lives in a catalog.
_HELP_CHROME_KEYS = {
    "help.title", "help.search_placeholder", "help.no_results", "help.ask_ai",
    "help.answers_in_your_language", "help.pages_in_english", "help.for_this_page", "help.none_for_this_page",
    "help.browse", "help.third_party", "help.related", "help.load_failed", "help.empty_query",
    "help.no_module", "help.core_section",
}


@pytest.fixture(scope="module")
def pages() -> list[checks.PageFile]:
    return checks.shipped_pages()


def test_help_content_schema(pages):
    assert checks.check_schema(pages) == []


def test_help_content_label_keys(pages):
    assert checks.check_label_keys(pages) == []


def test_every_help_page_is_in_the_audit(pages):
    """Every route a page names is a screen of the app, and every page covers at least one
    signed-in screen."""
    assert checks.check_routes(pages) + checks.check_covers_screen(pages) == []


def test_every_screen_has_a_help_page(pages):
    assert checks.check_screen_coverage(pages) == []


def test_every_help_page_checked_matches_its_screens(pages):
    """A page's ``checked`` stamp is the content hash of the handlers of the screens it covers,
    so a change to one of those screens re-opens the page until its steps are re-read and it is
    stamped again (python -m celerp.help.checks stamp <page id>)."""
    assert checks.check_checked(pages) == []


def test_help_content_permissions(pages):
    assert checks.check_permissions(pages) == []


def test_every_module_screen_names_its_help_page(pages):
    assert checks.check_screen_help(pages) == []


def test_help_content_images(pages):
    assert checks.check_images(pages) == []


def test_no_help_text_in_catalogs(pages):
    catalog = json.loads((REPO_ROOT / "ui" / "locales" / "en.json").read_text(encoding="utf-8"))
    assert {k for k in catalog if k.startswith("help.")} <= _HELP_CHROME_KEYS
    values = set(catalog.values())
    prose = [p.path.name for p in pages if isinstance(p.data, dict) and (
        p.data.get("title") in values or p.data.get("summary") in values
        or any(isinstance(s, dict) and s.get("text") in values for s in p.data.get("steps") or []))]
    assert prose == []


def test_help_ledger(pages):
    """Every shipped guide id is in the ledger and every live ledger id is shipped."""
    assert checks.check_ledger(pages) == []


def test_help_translations(pages):
    """Every guide catalog is valid and the bundle built from it passes the bundle rules."""
    assert checks.check_translations(pages) == []


def test_the_migration_guide_follows_the_wizard_in_the_order_it_runs(pages):
    """Each step of the migration guide is reached by going on from the steps before it: no step
    pictures a screen the wizard shows before an earlier step's screen."""
    steps = next(p.data["steps"] for p in pages if p.data.get("id") == "core.imports")
    actions = [s["capture"]["actions"] for s in steps]
    earlier = [(n, m) for n, a in enumerate(actions, 1) for m, b in enumerate(actions[n:], n + 1)
               if len(b) < len(a) and a[:len(b)] == b]
    assert earlier == [], f"(step, later step shown before it in the wizard): {earlier}"


def test_the_connect_store_guide_promises_a_preview_only_where_the_first_sync_is_reviewed(pages):
    """The guide names every connector whose first sync is previewed, and says nothing of a
    preview for one that starts with its first Sync now."""
    page = next(p for p in pages if p.data["id"] == "connectors.connect-store")
    step = next(s["text"] for s in page.data["steps"] if s["capture"]["route"].endswith("/first-sync"))
    preview = " ".join(s for s in re.split(r"(?<=[.!?])\s+", step) if "preview" in s.lower())
    reviewed = {c.display_name for c in all_connectors() if c.reviewed_first_sync}
    named = {c.display_name for c in all_connectors() if c.display_name in preview}
    assert named == reviewed
