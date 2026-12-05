# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Browser proofs for two wizard findings of the single-file imports: a chosen file is
listed once on the upload panel, and typing in the prefilled currency box replaces the
default and finds the currency by its name."""
from __future__ import annotations

import re

import pytest

from .test_migration_wizard_browser import _unit_proofs, fake_migration_api  # noqa: F401 - fixture

pytestmark = pytest.mark.browser


def test_upload_lists_each_file_once(page, fresh_company, tmp_path):
    from fixtures.qbo_export import build

    upload = tmp_path / "QuickBooks Online export.zip"
    upload.write_bytes(build.export_zip())
    page.goto("/setup/new-company/migrate")
    page.check('input[name="source"][value="quickbooks_online"]')
    page.set_input_files('input[name="files"]', str(upload))
    page.wait_for_load_state("networkidle")

    text = page.locator("body").inner_text()
    named = {n: text.count(n) for n in (upload.name, *build.files())}
    assert {n: c for n, c in named.items() if c > 1} == {}
    assert page.evaluate("document.querySelector('input[name=\"files\"]').files.length") == 1


def test_currency_combobox_typing_replaces_prefill(page, fake_migration_api):
    from celerp.services.currencies import CURRENCIES

    handle = fake_migration_api.handle

    async def with_currency(request):
        response = await handle(request)
        for entry in fake_migration_api.scans.values():
            entry["scan"]["questions"] = [{
                "key": "currency", "source_type": "Company", "source_external_id": "company",
                "label": "Currency of these books", "options": list(CURRENCIES), "suggested": "USD"}]
        return response

    fake_migration_api.handle = with_currency
    page.goto("/setup/new-company/migrate")
    page.set_input_files('input[name="files"]', __file__)
    page.click('button[type="submit"]:has-text("Analyze")')
    page.wait_for_url(re.compile(r"/migrate/coverage$"))
    page.click('button[type="submit"]:has-text("Continue")')
    page.wait_for_url(re.compile(r"/migrate/mapping$"))

    box = page.locator(".combobox-wrap .combobox-input")
    assert box.input_value() != ""                               # the suggested currency is prefilled
    box.focus()
    page.keyboard.type("Bah")
    assert box.input_value() == "Bah"
    assert page.locator(".combobox-option:visible").filter(has_text="Thai Baht").count() == 1
