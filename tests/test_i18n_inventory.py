# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

"""Render-time language resolution for the inventory routes.

The inventory page builds its user-facing labels, table headers, JS
configuration values, and dynamic enum labels by calling ``t()`` (and
``display_enum()``) at render time, so a request in a non-English language gets
translated output. These tests register a sentinel language ``xx`` and assert
the sentinel text reaches the rendered output while ``xx`` is active. They are
red against a tree that resolves any of these strings at import time or
hardcodes English.

One test per conversion MECHANISM used in ui/routes/inventory.py:
  - module-dict / tuple label     (_inventory_type_tabs, _labor_kind_labels)
  - table header                  (_workflow_section head row)
  - JS data-attr value            (_workflow_section data-total-label)
  - enum display label            (display_enum / _inventory_type_tabs tabs)
"""

import pytest

from fasthtml.common import to_xml

from ui import i18n
from ui.components.table import display_enum
from ui.routes.inventory import (
    _inventory_column_filters,
    _labor_kind_labels,
    _workflow_section,
    _fmt_minutes,
)

# Sentinel catalog: one unmistakable value per key each mechanism renders.
_XX = {
    # enum display labels (display_enum -> enum.<domain>.<raw>)
    "enum.inventory_type.stocked": "XX_TYPE_STOCKED",
    "enum.labor_kind.hourly": "XX_KIND_HOURLY",
    # module-dict / tuple label
    "inventory.all_types": "XX_ALL_TYPES",
    # table header
    "inventory.th_station": "XX_TH_STATION",
    # JS data-attr value
    "inventory.total_time_label": "XX_TOTAL_TIME",
    # module string (duration helper)
    "inventory.dur_h_min": "XX {h}H {m}M",
}


@pytest.fixture(autouse=True)
def _xx_lang():
    """Register the sentinel language, make it active, and reset both the
    registry and the context language afterwards so nothing leaks between
    tests."""
    i18n.clear_registry()
    i18n._cached_load.cache_clear()
    i18n.register_catalog("xx", _XX)
    i18n.set_lang("xx")
    yield
    i18n.set_lang("en")
    i18n.clear_registry()
    i18n._cached_load.cache_clear()


def test_enum_display_label_translates():
    # enum display label mechanism: raw value stays canonical, only the label is
    # translated through enum.<domain>.<raw>.
    assert display_enum("stocked", domain="inventory_type") == "XX_TYPE_STOCKED"


def test_enum_labels_reach_the_type_funnel():
    # the per-type enum labels render through display_enum at render time.
    funnel = _inventory_column_filters([], [], [], {}, {"inventory_type": "service"})["inventory_type"]
    assert ("stocked", "XX_TYPE_STOCKED") in funnel["options"]
    assert funnel["selected"] == ["service"]


def test_module_dict_label_translates_labor_kinds():
    # module-dict label mechanism: {raw: display_enum(raw, domain="labor_kind")}.
    labels = _labor_kind_labels()
    assert labels["hourly"] == "XX_KIND_HOURLY"


def test_workflow_table_header_translates():
    # table-header mechanism: headers rendered through filter_th(t(...)).
    item = {"workflow": {"steps": [{"id": "s1", "time_minutes": 90}]}, "files": []}
    html = to_xml(_workflow_section("e1", item))
    assert "XX_TH_STATION" in html


def test_workflow_js_data_attr_translates():
    # JS data-attr mechanism: the total-time label is handed to the client via a
    # data-* attribute, never spliced into JS source.
    item = {"workflow": {"steps": [{"id": "s1", "time_minutes": 90}]}, "files": []}
    html = to_xml(_workflow_section("e1", item))
    assert 'data-total-label="XX_TOTAL_TIME"' in html


def test_duration_helper_translates():
    # module string with interpolation reaches output at render time.
    assert _fmt_minutes(90) == "XX 1H 30M"


def test_written_off_badge_shows_number_and_links_to_list():
    """Red statement: a written-off lot's badge printed the list's raw id ("list:...") and
    linked to /docs/, where lists do not live."""
    from ui.routes.inventory import _inventory_cell_renderers
    schema = [{"key": "status", "type": "status", "options": [], "editable": False}]
    render = _inventory_cell_renderers(schema)["status"]
    html = to_xml(render("item:1", {"status": "disposed", "status_doc_id": "list:wo1",
                                    "status_doc_number": "WO-0007"}))
    assert 'href="/lists/list:wo1"' in html and ">WO-0007</a>" in html
    bare = to_xml(render("item:1", {"status": "disposed", "status_doc_id": "list:wo1"}))
    assert "list:wo1" not in bare and "<a" not in bare


def test_doc_href_routes_lists_and_documents():
    from ui.components.table import doc_href
    assert doc_href("list:wo1") == "/lists/list:wo1"
    assert doc_href("doc:INV-1") == "/docs/doc:INV-1"
    # The kind wins when the caller holds it: an imported list keeps the id it came with.
    assert doc_href("PO-77", "list") == "/lists/PO-77"
    assert doc_href("list:wo1", "invoice") == "/docs/list:wo1"
