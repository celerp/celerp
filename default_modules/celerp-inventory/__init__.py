# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: MIT
"""celerp-inventory — Inventory module for Celerp.

Provides:
- Item management and field schemas
- Location tracking and stock transfers
- Bulk operations and barcode scanning
"""

PLUGIN_MANIFEST = {
    "name": "celerp-inventory",
    "version": "1.0.0",
    "display_name": "Inventory",
    "description": "Item management, field schemas, location tracking, bulk operations.",
    "license": "MIT",
    "author": "Celerp",
    "api_routes": "celerp_inventory.routes",
    "ui_routes": "celerp_inventory.ui_routes",
    "depends_on": [],
    "soft_depends": [],
    "slots": {
        "nav": [
            {"group": "Inventory", "key": "inventory", "href": "/inventory", "help": "inventory.add-item", "label": "Inventory", "label_key": "nav.inventory", "order": 30, "settings_href": "/settings/inventory", "settings_help": "inventory.settings", "permission": "view_inventory"},
            {"group": "Inventory", "key": "inventory_sold", "href": "/inventory?status=sold", "help": "inventory.stock-views", "label": "Sold Inventory", "label_key": "nav.sold_inventory", "order": 31, "permission": "view_inventory"},
            {"group": "Inventory", "key": "inventory_archived", "href": "/inventory?status=archived", "help": "inventory.stock-views", "label": "Archived Inventory", "label_key": "nav.archived_inventory", "order": 32, "permission": "view_inventory"},
            {"group": "Inventory", "key": "inventory_disposed", "href": "/inventory?status=disposed", "help": "inventory.stock-views", "label": "Disposed Inventory", "label_key": "nav.disposed_inventory", "order": 33, "permission": "view_inventory"},
            {"group": "Inventory", "key": "audits", "href": "/lists?type=audit", "help": "inventory.stock-views", "label": "Stock Counts", "label_key": "nav.audits", "order": 34, "permission": "view_inventory"},
        ],
        "projection_handler": [
            {"prefix": "item.", "handler": "celerp_inventory.projections:apply_item_event", "permission": "view_inventory"},
        ],
        "on_modules_ready": [
            {"handler": "celerp_inventory.weight_unit_repair:weight_unit_repair_hook"},
        ],
        "on_company_restored": [
            {"handler": "celerp_inventory.weight_unit_repair:repair_restored_company"},
        ],
        "search_provider": {
            "handler": "celerp_inventory.search:global_search",
            "result_key": "items",
            "permission": "view_inventory",
        },
    },
    "migrations": None,
    "help": {"dir": "celerp_inventory/help"},
}
