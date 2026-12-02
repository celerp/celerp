# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: MIT
"""celerp_l10n_zzph - a test-only compliance module for the fixture country zzPH.

It fills the tax_compliance slot with a TIN checker for both identity schemes of the
pack, the pack's legal fields, the quarterly VAT return 2550Q with a JSON exporter and
one invoice profile; for governed issuance a clearance transport for invoices and voids with
scripted authority answers, the fixtures the fiscal gate compares and the submissions the
authority accepts. Never shipped.
"""

PLUGIN_MANIFEST = {
    "name": "celerp_l10n_zzph",
    "version": "0.1.0",
    "display_name": "zzPH compliance",
    "description": "Tax compliance for the fixture country zzPH (test only).",
    "license": "MIT",
    "author": "Celerp",
    "slots": {
        "tax_compliance": [
            {"kind": "id_validator", "key": "ph-tin", "handler": "celerp_l10n_zzph.compliance:check_tin"},
            {"kind": "id_validator", "key": "ph-tin-branch", "handler": "celerp_l10n_zzph.compliance:check_tin"},
            {"kind": "legal_fields", "key": "zzPH", "handler": "celerp_l10n_zzph.compliance:legal_fields"},
            {"kind": "return_mapping", "key": "2550Q", "handler": "celerp_l10n_zzph.compliance:Vat2550Q"},
            {"kind": "return_exporter", "key": "2550Q", "handler": "celerp_l10n_zzph.compliance:export_json"},
            {"kind": "invoice_serializer", "key": "zz-peppol", "handler": "celerp_l10n_zzph.compliance:peppol"},
            {"kind": "authority_transport", "key": "invoice", "handler": "celerp_l10n_zzph.compliance:Clearance"},
            {"kind": "authority_transport", "key": "void", "handler": "celerp_l10n_zzph.compliance:Clearance"},
            {"kind": "authority_transport", "key": "delivery", "handler": "celerp_l10n_zzph.compliance:Clearance"},
            {"kind": "fiscal_fixtures", "key": "zzPH", "handler": "celerp_l10n_zzph.compliance:fixtures"},
            {"kind": "submission_kinds", "key": "zzPH", "handler": "celerp_l10n_zzph.compliance:submissions"},
        ],
    },
}
