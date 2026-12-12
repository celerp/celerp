# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Unit tests for the shared doc-line measure rendering."""

from __future__ import annotations

from celerp.services.line_measures import (
    identifier_backfill,
    item_measure_meta,
    line_identifier,
    measure_locks,
    measure_sublines,
    qty_label,
    resolve_line_measures,
)
from celerp.services.units import DEFAULT_UNITS, build_unit_map

UM = build_unit_map(DEFAULT_UNITS)


def test_skip_pieces_for_piece_sold_item():
    # qty IS the pieces → no pieces sub-line; no weight stored → no weight line.
    line = {"unit": "piece", "quantity": 2, "pieces": 2}
    assert measure_sublines(line, unit_map=UM) == []


def test_skip_weight_for_weight_sold_item_but_show_pieces():
    line = {"unit": "carat", "quantity": 4.5, "pieces": 3, "weight": 4.5, "weight_unit": "carat"}
    assert measure_sublines(line, unit_map=UM) == ["- 3 pcs."]


def test_generic_unit_shows_both():
    line = {"unit": "liter", "quantity": 2, "pieces": 3, "weight": 4.5, "weight_unit": "gram"}
    assert measure_sublines(line, unit_map=UM) == ["- 3 pcs.", "- 4.5 gram"]


def test_weight_without_unit_has_no_trailing_space():
    line = {"unit": "liter", "quantity": 2, "weight": 4.5}
    assert measure_sublines(line, unit_map=UM) == ["- 4.5"]


def test_number_formatting_strips_trailing_zeros():
    line = {"unit": "liter", "quantity": 1, "pieces": 3.0, "weight": 4.50, "weight_unit": "gram"}
    assert measure_sublines(line, unit_map=UM) == ["- 3 pcs.", "- 4.5 gram"]


def test_fallback_to_parcel_when_line_lacks_measures():
    # Legacy line with no pieces/weight; the parcel (item_meta) supplies them.
    line = {"unit": "liter", "quantity": 2}
    meta = {"qty_is_pieces": False, "qty_is_weight": False, "pieces": 5,
            "weight": 10.0, "weight_unit": "gram", "quantity": 2, "sell_by": "liter"}
    assert measure_sublines(line, item_meta=meta) == ["- 5 pcs.", "- 10 gram"]


def test_fallback_uses_quantity_for_the_sell_by_measure():
    # Piece-sold legacy line: parcel pieces come from its quantity, then skipped.
    meta = {"qty_is_pieces": True, "qty_is_weight": False, "quantity": 7,
            "pieces": None, "weight": 3.0, "weight_unit": "carat", "sell_by": "piece"}
    line = {"unit": "piece", "quantity": 7}
    # pieces skipped (qty is pieces), weight shown from parcel.
    assert measure_sublines(line, item_meta=meta) == ["- 3 carat"]


def test_a_part_of_a_lot_does_not_show_the_whole_lot_measure():
    # A line for 2 of a 5-stone, 15 ct lot: the lot's weight is not the line's, and what
    # the part weighs is unknown, so it shows nothing rather than 15 ct.
    meta = {"qty_is_pieces": True, "qty_is_weight": False, "quantity": 5,
            "pieces": 5, "weight": 15.0, "weight_unit": "carat", "sell_by": "piece"}
    line = {"unit": "piece", "quantity": 2}
    pieces, weight, _wu, _qip, _qiw = resolve_line_measures(line, item_meta=meta)
    assert pieces == 2 and weight is None
    assert measure_sublines(line, item_meta=meta) == []
    other = {"qty_is_pieces": False, "qty_is_weight": False, "quantity": 5,
             "pieces": 5, "weight": 10.0, "weight_unit": "gram", "sell_by": "liter"}
    assert resolve_line_measures({"unit": "liter", "quantity": 2}, item_meta=other)[:2] == (None, None)


def test_a_line_for_the_whole_lot_shows_the_lot_measure():
    meta = {"qty_is_pieces": True, "qty_is_weight": False, "quantity": 5,
            "pieces": 5, "weight": 15.0, "weight_unit": "carat", "sell_by": "piece"}
    assert measure_sublines({"unit": "piece", "quantity": 5.0}, item_meta=meta) == ["- 15 carat"]


def test_weight_sold_uses_sell_by_as_weight_unit():
    # A weight-sold item has no separate weight_unit; its unit IS the sell_by, and
    # the weight value mirrors the quantity (shown locked in the draft cell).
    line = {"unit": "carat", "quantity": 4.5}
    meta = {"qty_is_weight": True, "qty_is_pieces": False, "weight": None,
            "weight_unit": None, "sell_by": "carat", "quantity": 4.5}
    _p, w, wu, _qip, qiw = resolve_line_measures(line, item_meta=meta)
    assert qiw is True and w == 4.5 and wu == "carat"


def test_qty_label():
    assert qty_label({"quantity": 2, "unit": "carat"}) == "2 carat"
    assert qty_label({"quantity": 4.50, "sell_by": "gram"}) == "4.5 gram"
    assert qty_label({"quantity": 3}) == "3"
    assert qty_label({}) == ""


def test_item_measure_meta():
    item = {"sell_by": "carat", "allow_splitting": True, "quantity": 4.5,
            "weight": 4.5, "weight_unit": "carat", "pieces": 3}
    meta = item_measure_meta(item, UM)
    assert meta["qty_is_weight"] is True
    assert meta["qty_is_pieces"] is False
    assert meta["weight_unit"] == "carat"
    assert meta["pieces"] == 3


def test_line_identifier_sku_mode_is_todays_rendering():
    line = {"sku": "GEM-001", "barcode": "2130060000068"}
    assert line_identifier(line, "sku") == ("GEM-001", None)


def test_line_identifier_barcode_mode():
    assert line_identifier({"sku": "GEM-001", "barcode": "2130060000068"}, "barcode") == ("2130060000068", None)
    # No barcode on the line: fall back to SKU rather than print nothing.
    assert line_identifier({"sku": "GEM-001"}, "barcode") == ("GEM-001", None)


def test_line_identifier_barcode_sku_mode_stacks():
    assert line_identifier({"sku": "GEM-001", "barcode": "2130060000068"}, "barcode_sku") == ("2130060000068", "GEM-001")
    # Collapses to the SKU alone when the line has no barcode.
    assert line_identifier({"sku": "GEM-001"}, "barcode_sku") == ("GEM-001", None)
    # Barcode with no SKU: no empty secondary line.
    assert line_identifier({"barcode": "123"}, "barcode_sku") == ("123", None)


def test_line_identifier_unknown_mode_falls_back_to_sku():
    assert line_identifier({"sku": "A", "barcode": "1"}, "nonsense") == ("A", None)
    assert line_identifier({}, "sku") == ("", None)


def test_identifier_backfill_fills_only_when_missing():
    line: dict = {"sku": "GEM-001"}
    identifier_backfill(line, {"barcode": "999"})
    assert line["barcode"] == "999"
    # Never overwrites the stamped value: a finalized doc keeps what was scanned.
    identifier_backfill(line, {"barcode": "111"})
    assert line["barcode"] == "999"
    # No barcode on the item: leaves the line untouched.
    line2: dict = {"sku": "X"}
    identifier_backfill(line2, {})
    assert "barcode" not in line2


def test_measure_locks():
    # piece-sold, splittable: pcs locked (qty is pieces), no weight, qty editable.
    meta = {"sell_by": "piece", "qty_is_pieces": True, "qty_is_weight": False,
            "pieces": None, "weight": None, "allow_splitting": True}
    locks = measure_locks(meta)
    assert locks["pcs_locked"] is True
    assert locks["weight_locked"] is True   # no weight tracked
    assert locks["qty_locked"] is False
    # non-splittable: everything locked.
    locks2 = measure_locks({**meta, "allow_splitting": False})
    assert locks2 == {"pcs_locked": True, "weight_locked": True, "qty_locked": True}


def test_splitting_allowed_default_unset_true():
    """splitting_allowed treats an unset/None allow_splitting as True (only an explicit
    False blocks), and item_measure_meta reflects that. At merge-base item_measure_meta
    returns allow_splitting False for a None item, and there is no splitting_allowed
    helper to import."""
    from celerp.services.line_measures import splitting_allowed
    assert splitting_allowed({}) is True
    assert splitting_allowed({"allow_splitting": None}) is True
    assert splitting_allowed({"allow_splitting": True}) is True
    assert splitting_allowed({"allow_splitting": False}) is False

    none_item = {"sell_by": "piece", "quantity": 10, "allow_splitting": None}
    assert item_measure_meta(none_item, UM)["allow_splitting"] is True

# A line is classified by its own unit; the lot's unit is only the fallback for a line that
# names none, and a lot's measures are the line's only when it takes the whole lot counted in
# the lot's unit (an equal number in another unit is not the whole lot).
CARAT_LOT = item_measure_meta({"sell_by": "carat", "quantity": 3, "pieces": 4, "weight": 3,
                               "weight_unit": "carat"}, UM)


def test_a_purchase_unit_line_is_not_read_as_the_lots_weight():
    # Bought as 3 boxes of a carat lot of 3 carat: neither a weight nor the whole lot.
    line = {"unit": "box", "quantity": 3}
    assert resolve_line_measures(line, unit_map=UM, item_meta=CARAT_LOT) == (None, None, "", False, False)
    assert measure_sublines(line, unit_map=UM, item_meta=CARAT_LOT) == []


def test_an_alternative_selling_unit_classifies_the_line():
    # 3 piece of a carat lot: the quantity is pieces, no weight is known for them.
    assert resolve_line_measures({"unit": "piece", "quantity": 3}, unit_map=UM, item_meta=CARAT_LOT) == (
        3, None, "", True, False)
    # 3 gram of a 3 carat lot weighs 3 gram, and is not the lot's 4 stones.
    assert resolve_line_measures({"unit": "gram", "quantity": 3}, unit_map=UM, item_meta=CARAT_LOT) == (
        None, 3, "gram", False, True)
    # Without a unit map a line in another unit is not classified by the lot's flags.
    assert resolve_line_measures({"unit": "piece", "quantity": 3}, item_meta=CARAT_LOT)[3:] == (False, False)


def test_a_line_in_the_lots_unit_or_none_reads_the_lot():
    assert resolve_line_measures({"unit": "carat", "quantity": 3}, unit_map=UM, item_meta=CARAT_LOT) == (
        4, 3, "carat", False, True)
    assert resolve_line_measures({"quantity": 3}, unit_map=UM, item_meta=CARAT_LOT) == (4, 3, "carat", False, True)
    # A partial parcel in the lot's unit takes none of the lot's pieces.
    assert resolve_line_measures({"unit": "carat", "quantity": 1}, unit_map=UM, item_meta=CARAT_LOT)[:3] == (
        None, 1, "carat")


def test_an_issued_snapshot_is_read_by_the_line_unit():
    from celerp.services.shipping import item_at_issue
    snap = item_measure_meta(item_at_issue({"sell_by": "carat", "quantity": 5, "weight": 5, "weight_unit": "carat",
                                            "attributes": {"pieces": 5}}), UM)
    assert resolve_line_measures({"unit": "piece", "quantity": 5}, unit_map=UM, item_meta=snap) == (
        5, None, "", True, False)


def test_shipping_gross_weight_needs_the_line_in_the_item_unit():
    from celerp.services.shipping import line_gross_weight
    item = {"sell_by": "piece", "gross_weight": 1.5, "gross_weight_unit": "kg"}
    assert line_gross_weight({"unit": "piece", "quantity": 3}, item, qty_is_weight=False) == (4.5, "kg")
    assert line_gross_weight({"quantity": 3}, item, qty_is_weight=False) == (4.5, "kg")
    # 3 boxes are not 3 pieces: the per-piece packaging is not multiplied by them.
    assert line_gross_weight({"unit": "box", "quantity": 3}, item, qty_is_weight=False) == (None, "")


# A weight-sold item that records its weight in another weight unit (2 gram on an item sold
# by the carat): the document shows that measurement beside the quantity, as recorded.
_OTHER_UNIT_ITEM = {"sell_by": "carat", "quantity": 1.5, "weight": 2, "weight_unit": "gram", "pieces": 1}


def test_a_weight_recorded_in_another_unit_is_shown_on_a_whole_lot_line():
    meta = item_measure_meta(_OTHER_UNIT_ITEM, UM)
    assert meta["recorded_weight"] == (2, "gram")
    assert (meta["weight"], meta["weight_unit"]) == (1.5, "carat")
    line = {"unit": "carat", "quantity": 1.5}
    assert measure_sublines(line, unit_map=UM, item_meta=meta) == ["- 1 pcs.", "- 2 gram"]
    # The printout backfills the line from resolve_line_measures, then renders it without meta.
    printed = dict(line)
    printed["pieces"], printed["weight"], printed["weight_unit"], _, _ = resolve_line_measures(
        line, unit_map=UM, item_meta=meta)
    assert measure_sublines(printed, unit_map=UM) == ["- 1 pcs.", "- 2 gram"]


def test_a_weight_recorded_in_another_unit_is_not_the_measure_of_part_of_a_lot():
    meta = item_measure_meta(_OTHER_UNIT_ITEM, UM)
    assert measure_sublines({"unit": "carat", "quantity": 1.0}, unit_map=UM, item_meta=meta) == []


def test_an_item_weighed_in_its_sell_unit_records_no_other_weight():
    meta = item_measure_meta({"sell_by": "carat", "quantity": 1.5, "weight": 1.5, "weight_unit": "carat"}, UM)
    assert meta["recorded_weight"] is None
    assert measure_sublines({"unit": "carat", "quantity": 1.5}, unit_map=UM, item_meta=meta) == []


def test_a_line_recording_its_weight_in_another_unit_shows_it():
    line = {"unit": "carat", "quantity": 1.5, "weight": 0.3, "weight_unit": "gram"}
    assert measure_sublines(line, unit_map=UM) == ["- 0.3 gram"]


def test_the_document_shows_the_other_unit_weight_and_the_draft_input_mirrors_the_quantity():
    import re
    from fasthtml.common import to_xml
    from ui.routes.documents import _doc_detail

    eid = "item:other-unit"
    meta = {eid: item_measure_meta(_OTHER_UNIT_ITEM, UM)}
    line = {"item_id": eid, "entity_id": eid, "sku": "OU-1", "name": "Stone", "quantity": 1.5,
            "unit": "carat", "sell_by": "carat", "unit_price": 10.0}

    def page(status):
        doc = {"id": "doc:ou", "entity_id": "doc:ou", "doc_type": "invoice", "status": status,
               "line_items": [dict(line)]}
        return to_xml(_doc_detail(doc, item_meta_map=meta))

    assert "- 2 gram" in page("final")
    draft = page("draft")
    weight_inputs = re.findall(r'<input[^>]*data-name="weight"[^>]*>', draft)
    assert any('value="1.5"' in tag for tag in weight_inputs), weight_inputs
    assert not any('value="2"' in tag for tag in weight_inputs), weight_inputs



import pytest


@pytest.mark.parametrize("item, measure", [
    ({"sell_by": "carat", "quantity": 1.5}, "weight"),
    ({"sell_by": "piece", "quantity": 3}, "pieces"),
    ({"sell_by": "liter", "quantity": 2}, ""),
])
def test_a_draft_line_quantity_names_the_measure_it_is(item, measure):
    """The draft row's quantity says which measure it is, so editing it moves that measure too."""
    import re
    from fasthtml.common import to_xml
    from ui.routes.documents import _doc_detail

    eid = "item:qm"
    doc = {"id": "doc:qm", "entity_id": "doc:qm", "doc_type": "invoice", "status": "draft",
           "line_items": [{"item_id": eid, "entity_id": eid, "sku": "QM-1", "name": "Q", "unit_price": 1.0,
                           "quantity": item["quantity"], "unit": item["sell_by"], "sell_by": item["sell_by"]}]}
    html = to_xml(_doc_detail(doc, item_meta_map={eid: item_measure_meta(item, UM)}))
    qty_inputs = re.findall(r'<input[^>]*data-name="quantity"[^>]*>', html)
    assert any(f'data-qty-measure="{measure}"' in tag and f'value="{item["quantity"]}' in tag
               for tag in qty_inputs), qty_inputs
