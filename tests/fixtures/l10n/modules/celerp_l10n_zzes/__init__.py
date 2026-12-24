# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: MIT
"""celerp_l10n_zzes - a test-only compliance module for the fixture country zzES.

It fills the tax_compliance slot with a NIF checker, the pack's legal fields and the
quarterly VAT return modelo 303 with a JSON exporter, a Verifactu-style record chain signed
through the stored credential and a connector that files the return. Never shipped.
"""

PLUGIN_MANIFEST = {
    "name": "celerp_l10n_zzes",
    "version": "0.1.0",
    "display_name": "zzES compliance",
    "description": "Tax compliance for the fixture country zzES (test only).",
    "license": "MIT",
    "author": "Celerp",
    "slots": {
        "tax_compliance": [
            {"kind": "id_validator", "key": "es-nif", "handler": "celerp_l10n_zzes.compliance:check_nif"},
            {"kind": "legal_fields", "key": "zzES", "handler": "celerp_l10n_zzes.compliance:legal_fields"},
            {"kind": "return_mapping", "key": "303", "handler": "celerp_l10n_zzes.compliance:Modelo303"},
            {"kind": "return_exporter", "key": "303", "handler": "celerp_l10n_zzes.compliance:export_json"},
            {"kind": "record_chain", "key": "zzES", "handler": "celerp_l10n_zzes.compliance:Verifactu"},
            {"kind": "authority_transport", "key": "return", "handler": "celerp_l10n_zzes.compliance:ReturnConnector"},
        ],
    },
}
