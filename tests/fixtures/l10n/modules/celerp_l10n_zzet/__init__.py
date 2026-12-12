# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: MIT
"""celerp_l10n_zzet - a test-only compliance module for the fixture country zzET.

It fills the tax_compliance slot with a TIN checker, the pack's legal fields and a
monthly VAT return whose periods are months of the Ethiopian calendar, with a JSON
exporter. Never shipped.
"""

PLUGIN_MANIFEST = {
    "name": "celerp_l10n_zzet",
    "version": "0.1.0",
    "display_name": "zzET compliance",
    "description": "Tax compliance for the fixture country zzET (test only).",
    "license": "MIT",
    "author": "Celerp",
    "slots": {
        "tax_compliance": [
            {"kind": "id_validator", "key": "et-tin", "handler": "celerp_l10n_zzet.compliance:check_tin"},
            {"kind": "legal_fields", "key": "zzET", "handler": "celerp_l10n_zzet.compliance:legal_fields"},
            {"kind": "return_mapping", "key": "et-vat-m", "handler": "celerp_l10n_zzet.compliance:MonthlyVat"},
            {"kind": "return_exporter", "key": "et-vat-m", "handler": "celerp_l10n_zzet.compliance:export_json"},
        ],
    },
}
