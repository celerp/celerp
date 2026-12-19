# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary

import pytest
from bs4 import BeautifulSoup
from fasthtml.common import to_xml

from ui.routes.csv_import import _step_indicator
from ui.routes.settings import _cat_schema_display_cell
from ui.routes.setup import _activating_form


def test_completed_import_step_uses_an_icon_and_keeps_the_step_name():
    soup = BeautifulSoup(to_xml(_step_indicator(2, has_mapping=True)), "html.parser")
    done = soup.select_one(".import-step--done")
    assert done.select_one('.import-step-num svg[aria-hidden="true"]')
    assert "Upload" in done.get_text()


@pytest.mark.parametrize("required", [True, False])
def test_boolean_setting_icon_has_an_accessible_value(required):
    cell = _cat_schema_display_cell("Gem", 0, "required", {"required": required})
    soup = BeautifulSoup(to_xml(cell), "html.parser")
    indicator = soup.select_one('[role="img"][aria-label]')
    assert indicator is not None and indicator.select_one("svg")
    assert indicator["aria-label"] == ("Yes" if required else "No")


def test_setup_progress_has_server_rendered_state_icons():
    soup = BeautifulSoup(to_xml(_activating_form()), "html.parser")
    for state in ("done", "error", "pending"):
        # CSS selectors do not reach into <template> content (soupsieve 4), so look inside it directly.
        template = soup.select_one(f"template#setup-module-{state}")
        assert template is not None and template.find("svg") is not None, state
