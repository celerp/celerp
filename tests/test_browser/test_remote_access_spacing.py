import pytest
from playwright.sync_api import expect

pytestmark = pytest.mark.browser


@pytest.mark.parametrize("width", [390, 1440])
def test_remote_access_reassurance_margin(page, ui_server, width):
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(f"{ui_server}/settings/cloud?tab=status")
    expect(page.locator(".cloud-hero p.settings-cloud-ready")).to_have_css("margin-top", "8px")
