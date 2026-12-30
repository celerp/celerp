"""INV-038 (review): the read-failure fragment of the inventory list names the same view as the
list it replaces, so one failed load does not read as another view and clear the selection."""
from fasthtml.common import to_xml

from ui.routes.inventory import _inventory_content_error, _selection_view


def test_the_error_fragment_names_the_lists_view():
    p = {"q": "ring", "category": "Gems", "page": "2", "sort": "name"}
    view = _selection_view(p)["data-selection-view"]
    assert "ring" in view and "Gems" in view and "page" not in view and "sort" not in view
    assert f'data-selection-view="{view.replace("&", "&amp;")}"' in to_xml(_inventory_content_error(p, "en"))
